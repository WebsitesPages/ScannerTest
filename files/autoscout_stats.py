"""
providers/autoscout_stats.py
Baut AutoScout-Such-URL aus Listing-Daten und scrapt Ø-Preis + Anzahl.
"""

import re
import requests
from typing import Dict, Any
from urllib.parse import urlencode

# ---------------------------------------------------------------------------
# Karosserietyp mapping
# ---------------------------------------------------------------------------
BODY_MAP: Dict[str, int] = {
    "kleinwagen": 1,
    "cabrio":     2,
    "coupe":      3,
    "coupé":      3,
    "suv":        4,
    "kombi":      5,
    "limousine":  6,
}

FUEL_MAP: Dict[str, str] = {
    "benzin":        "B",
    "benziner":      "B",
    "super":         "B",
    "diesel":        "D",
    "elektro":       "E",
    "electric":      "E",
    "bev":           "E",
    "hybrid":        "H",
    "plug-in-hybrid":"H",
    "phev":          "H",
}

GEAR_MAP: Dict[str, str] = {
    "automatik":  "A",
    "schaltung":  "M",
    "manuell":    "M",
    "schaltgetriebe": "M",
}

AS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) "
        "Version/17.3 Safari/605.1.15"
    ),
    "Accept-Language": "de-DE,de;q=0.9",
    "Accept": "text/html,application/xhtml+xml",
    "Referer": "https://www.autoscout24.de/",
}

# ---------------------------------------------------------------------------
# URL builder
# ---------------------------------------------------------------------------
def _slug(v: str) -> str:
    v = (v or "").lower()
    v = re.sub(r"[^a-z0-9]+", "-", v).strip("-")
    return v


def _extract_year(row) -> int | None:
    for field in ("first_reg", "ez_text"):
        try:
            s = row[field] or ""
        except Exception:
            s = ""
        m = re.search(r"(19\d{2}|20\d{2})", s)
        if m:
            return int(m.group(1))
    return None


def build_autoscout_url(row) -> str:
    """
    Baut eine AutoScout24-Suchergebnis-URL (nur Privatanbieter, Deutschland).
    row kann sqlite3.Row oder dict sein.
    """
    def val(k):
        try:
            return row[k]
        except Exception:
            return None

    brand_raw = (val("brand") or "").strip()
    model_raw = (val("model") or "").strip()
    if not brand_raw or not model_raw:
        return ""

    brand = _slug(brand_raw)
    # Modell: Leerzeichen → Bindestrich, Sonderzeichen raus
    model = re.sub(r"\s+", "-", model_raw)
    model = re.sub(r"[^a-zA-Z0-9\-\(\)]", "", model)

    year = _extract_year(row)
    km   = val("km")

    params: Dict[str, Any] = {
        "atype":            "C",
        "cy":               "D",
        "custtype":         "P",          # nur Privat
        "damaged_listing":  "exclude",
        "desc":             "0",
        "sort":             "standard",
        "source":           "detailsearch",
    }

    if year:
        params["fregfrom"] = year - 1
        params["fregto"]   = year + 1

    if km:
        params["kmfrom"] = int(km * 0.85)
        params["kmto"]   = int(km * 1.15)

    fuel_raw = (val("fuel") or "").lower()
    fuel = FUEL_MAP.get(fuel_raw, "")
    if fuel:
        params["fuel"] = fuel

    gear_raw = (val("gearbox") or "").lower()
    for k, v in GEAR_MAP.items():
        if k in gear_raw:
            params["gear"] = v
            break

    body_raw = (val("body_type") or "").lower()
    body = BODY_MAP.get(body_raw)
    if body:
        params["body"] = body

    return f"https://www.autoscout24.de/lst/{brand}/{model}?{urlencode(params)}"


# ---------------------------------------------------------------------------
# Scraping
# ---------------------------------------------------------------------------
_COUNT_RE = re.compile(
    r'<h1[^>]*data-testid=["\']list-header-title["\'][^>]*>\s*([0-9][0-9\.\s]*)\s',
    re.IGNORECASE | re.DOTALL,
)
_PRICE_RE = re.compile(
    r'<span[^>]*data-testid=["\']regular-price["\'][^>]*>\s*€\s*([\d\.\s]+)',
    re.IGNORECASE,
)


def _parse_count(html: str) -> int:
    m = _COUNT_RE.search(html)
    if not m:
        return 0
    raw = m.group(1).replace(".", "").replace(" ", "").replace("\xa0", "")
    try:
        return int(raw)
    except Exception:
        return 0


def _parse_prices(html: str) -> list:
    prices = []
    for m in _PRICE_RE.finditer(html):
        raw = m.group(1).replace(".", "").replace(" ", "").replace("\xa0", "")
        try:
            v = int(raw)
            if 500 <= v <= 500_000:
                prices.append(v)
        except Exception:
            pass
    return prices


def _fetch(url: str, timeout: int = 15) -> str:
    try:
        r = requests.get(url, headers=AS_HEADERS, timeout=timeout)
        return r.text or ""
    except Exception:
        return ""


def fetch_autoscout_stats(url: str) -> Dict:
    if not url:
        return {"ok": False, "error": "no url"}

    html1  = _fetch(url)
    count  = _parse_count(html1)
    prices = _parse_prices(html1)

    # Seite 2 wenn nötig
    if count > len(prices):
        url2   = url + ("&" if "?" in url else "?") + "page=2"
        html2  = _fetch(url2)
        prices += _parse_prices(html2)

    # Auf angekündigte Treffer begrenzen
    if count > 0:
        prices = prices[:count]

    n   = len(prices)
    avg = int(round(sum(prices) / n)) if n else 0

    return {
        "ok":           True,
        "count":        n,
        "avg_price_eur": avg,
        "url":          url,
    }


def get_autoscout_stats_for_row(row) -> Dict:
    url = build_autoscout_url(row)
    if not url:
        return {"ok": True, "count": 0, "avg_price_eur": 0, "url": ""}
    return fetch_autoscout_stats(url)
