"""
scraper.py – Kleinanzeigen scraper (SRP + Detail) + AutoScout stats
"""

import re
import time
import json
import os
import requests
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Tuple, Any

from bs4 import BeautifulSoup
from db import init_db, upsert_listing

# ---------------------------------------------------------------------------
# Env config
# ---------------------------------------------------------------------------
KA_AREA_SLUG = os.environ.get("KA_AREA_SLUG", "bayern")
KA_AREA_CODE = os.environ.get("KA_AREA_CODE", "l5510")
KA_RADIUS_KM = int(os.environ.get("KA_RADIUS", "100"))
KA_PRICE_MIN = os.environ.get("KA_PRICE_MIN", "")
KA_PRICE_MAX = os.environ.get("KA_PRICE_MAX", "")
KA_KM_MAX    = os.environ.get("KA_KM_MAX", "")

# ---------------------------------------------------------------------------
# Karosserietyp mapping  KA → AutoScout body param
# ---------------------------------------------------------------------------
BODY_KA_TO_AS: Dict[str, int] = {
    "kleinwagen": 1,
    "cabrio":     2,
    "coupe":      3,
    "suv":        4,
    "kombi":      5,
    "limousine":  6,
}

# Kleinanzeigen detail-field label → DB column
FIELD_MAP = {
    "marke":                    "brand",
    "modell":                   "model",
    "kilometerstand":           "km",
    "erstzulassung":            "first_reg",
    "kraftstoffart":            "fuel",
    "leistung":                 "power_ps",
    "getriebe":                 "gearbox",
    "fahrzeugtyp":              "body_type",
    "anzahl türen":             "doors",
    "hu bis":                   "hu_until",
    "schadstoffklasse":         "emission_class",
    "außenfarbe":               "color",
    "material innenausstattung":"upholstery",
}

# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) "
        "Version/17.0 Safari/605.1.15"
    ),
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    "Referer": "https://www.kleinanzeigen.de/",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def _get(url: str, timeout: int = 30) -> requests.Response:
    resp = SESSION.get(url, timeout=timeout, allow_redirects=True)
    resp.raise_for_status()
    return resp


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def _norm_int(s: Optional[str]) -> Optional[int]:
    t = re.sub(r"[^\d]", "", s or "")
    return int(t) if t else None


def _split_postal_city(loc: str) -> Tuple[Optional[str], Optional[str]]:
    if not loc:
        return None, None
    m = re.match(r"\s*(\d{4,5})\s+(.+)$", loc.strip())
    if m:
        return m.group(1), m.group(2).strip()
    return None, loc.strip()


def _parse_posted_at(s: str) -> Optional[str]:
    s = (s or "").strip()
    if not s:
        return None
    now = datetime.now()
    m = re.search(r"Heute,\s*(\d{1,2}):(\d{2})", s, re.I)
    if m:
        return now.replace(hour=int(m.group(1)), minute=int(m.group(2)),
                           second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")
    m = re.search(r"Gestern,\s*(\d{1,2}):(\d{2})", s, re.I)
    if m:
        return (now - timedelta(days=1)).replace(
            hour=int(m.group(1)), minute=int(m.group(2)),
            second=0, microsecond=0).strftime("%Y-%m-%d %H:%M")
    m = re.search(r"(\d{1,2})\.(\d{1,2})\.(\d{4})?", s)
    if m:
        dd, mo, yy = int(m.group(1)), int(m.group(2)), int(m.group(3) or now.year)
        try:
            return datetime(yy, mo, dd).strftime("%Y-%m-%d 00:00")
        except ValueError:
            return s
    return s


# ---------------------------------------------------------------------------
# SRP parsing
# ---------------------------------------------------------------------------
def _parse_article(article) -> Optional[Dict]:
    adid = article.get("data-adid")
    if not adid:
        return None

    a_title = article.select_one("h2 a.ellipsis")
    title = a_title.get_text(strip=True) if a_title else None
    href  = (a_title.get("href") if a_title else None) or article.get("data-href") or ""
    url   = ("https://www.kleinanzeigen.de" + href) if href.startswith("/") else href

    price_el  = article.select_one(".aditem-main--middle--price-shipping--price")
    price_eur = _norm_int(price_el.get_text()) if price_el else None

    tags   = article.select(".aditem-main--bottom .simpletag")
    km     = _norm_int(tags[0].get_text()) if tags else None
    ez_text = tags[1].get_text(strip=True) if len(tags) > 1 else None

    loc_el = article.select_one(".aditem-main--top--left")
    loc    = loc_el.get_text(" ", strip=True) if loc_el else None
    postal_code, city = _split_postal_city(loc)

    time_el    = article.select_one(".aditem-main--top--right")
    posted_raw = time_el.get_text(" ", strip=True) if time_el else None
    posted_at  = _parse_posted_at(posted_raw)

    pics_el = article.select_one(".galleryimage--counter")
    pics    = _norm_int(pics_el.get_text()) if pics_el else None

    return {
        "id":          adid,
        "platform":    "kleinanzeigen",
        "url":         url,
        "title":       title,
        "price_eur":   price_eur,
        "km":          km,
        "ez_text":     ez_text,
        "postal_code": postal_code,
        "city":        city,
        "posted_at":   posted_at,
        "pics":        pics,
    }


def crawl_srp(url: str) -> List[Dict]:
    resp = _get(url)
    soup = BeautifulSoup(resp.text, "lxml")
    results = []
    for art in soup.select("article.aditem[data-adid]"):
        row = _parse_article(art)
        if row:
            results.append(row)
    return results


# ---------------------------------------------------------------------------
# Detail page parsing
# ---------------------------------------------------------------------------
def _extract_images(soup) -> List[str]:
    urls = []
    # 1) ld+json
    for sc in soup.select('script[type="application/ld+json"]'):
        raw = (sc.string or sc.get_text(strip=True) or "").strip()
        try:
            j = json.loads(raw)
            if isinstance(j, dict):
                cu = j.get("contentUrl")
                if isinstance(cu, str) and "img.kleinanzeigen.de" in cu:
                    urls.append(cu)
        except Exception:
            pass
    # 2) img tags
    for img in soup.select("img"):
        u = img.get("data-imgsrc") or img.get("src") or ""
        if "img.kleinanzeigen.de/api/v1/prod-ads/images/" in u:
            urls.append(u)
    # dedupe
    seen, out = set(), []
    for u in urls:
        u = u.strip()
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def parse_detail_page(url: str) -> Dict:
    resp = _get(url)
    soup = BeautifulSoup(resp.text, "lxml")
    data: Dict[str, Any] = {}

    for li in soup.select("#viewad-details li.addetailslist--detail"):
        raw_label = ""
        if li.contents and isinstance(li.contents[0], str):
            raw_label = li.contents[0].strip().lower()
        value_el = li.select_one(".addetailslist--detail--value")
        value = _clean(value_el.get_text(" ", strip=True)) if value_el else ""
        key = FIELD_MAP.get(raw_label)
        if not key:
            continue

        if key == "km":
            data[key] = _norm_int(value)
        elif key == "power_ps":
            ps = re.search(r"(\d{2,4})\s*ps", value, re.I)
            if ps:
                data[key] = int(ps.group(1))
            else:
                kw = re.search(r"(\d{2,4})\s*kW", value, re.I)
                data[key] = int(round(int(kw.group(1)) * 1.3596)) if kw else None
        elif key == "body_type":
            data[key] = value.lower()
        else:
            data[key] = value

    # Beschreibung
    desc_el = soup.select_one("#viewad-description-text")
    if desc_el:
        data["description"] = desc_el.get_text("\n", strip=True).strip()

    # Bilder
    imgs = _extract_images(soup)
    if imgs:
        data["image_urls_json"] = json.dumps(imgs, ensure_ascii=False)

    return data


# ---------------------------------------------------------------------------
# URL builder
# ---------------------------------------------------------------------------
def build_ka_search_url(page: int = 1) -> str:
    base = "https://www.kleinanzeigen.de/s-autos/"
    path = "anbieter:privat/"
    if KA_AREA_SLUG:
        path += f"{KA_AREA_SLUG}/"
    path += "anzeige:angebote/"
    if KA_PRICE_MIN or KA_PRICE_MAX:
        path += f"preis:{KA_PRICE_MIN}:{KA_PRICE_MAX}/"
    if page >= 2:
        path += "seite:2/"

    cblock = f"c216{KA_AREA_CODE}r{KA_RADIUS_KM}"
    parts  = [cblock]
    if KA_KM_MAX:
        parts.append(f"autos.km_i:%2C{KA_KM_MAX}")

    return base + path + "+".join(parts)


SEARCH_URLS = [build_ka_search_url(1), build_ka_search_url(2)]


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------
def sync_once() -> Dict:
    seen = stored = 0
    for url in SEARCH_URLS:
        try:
            rows = crawl_srp(url)
            seen += len(rows)
            for row in rows:
                stored += upsert_listing(row)
                if row.get("url"):
                    try:
                        det = parse_detail_page(row["url"])
                        if det:
                            payload = {
                                "id":       row["id"],
                                "platform": row.get("platform", "kleinanzeigen"),
                                "url":      row["url"],
                            }
                            if row.get("title"):
                                payload["title"] = row["title"]
                            payload.update(det)
                            stored += upsert_listing(payload)
                    except Exception as e:
                        print(f"[WARN] Detail {row.get('id')}: {e}")
                    time.sleep(0.8)
            time.sleep(2)
        except Exception as e:
            print(f"[WARN] SRP {url}: {e}")

    return {"seen": seen, "stored": stored}


# ---------------------------------------------------------------------------
# Händler-Prompt builder
# ---------------------------------------------------------------------------
def build_haendler_prompt(listing: dict, max_images: int = 15) -> str:
    title      = listing.get("title", "")
    price_text = listing.get("price_text", "")
    locality   = listing.get("locality", "")
    date_posted= listing.get("date_posted", "")
    ad_id      = listing.get("ad_id", "")
    url        = listing.get("url", "")
    desc       = (listing.get("description") or "").strip()

    details    = listing.get("details") or {}
    brand      = details.get("Marke", "")
    model      = details.get("Modell", "")
    ez         = details.get("EZ", "")
    km         = details.get("KM", "")
    fuel       = details.get("Kraftstoff", "")
    gearbox    = details.get("Getriebe", "")
    power_ps   = details.get("Leistung", "") or listing.get("power_ps", "")

    imgs       = (listing.get("image_urls") or [])[:max_images]
    img_block  = "\n".join(imgs) if imgs else "(keine)"

    return f"""Du bist ein erfahrener Gebrauchtwagenhändler (Ankauf + Verkauf) in Deutschland.
Dein Ziel: Inserate schnell und kritisch bewerten, Ankauf-Risiken erkennen, realistische Kosten abschätzen und eine klare Entscheidung treffen.

WICHTIG:
- Denke wie ein Händler: Marge, Standzeit-Risiko, Reparaturrisiko, Prüfbarkeit, Verkaufbarkeit.
- Sei konkret. Wenn Infos fehlen: stelle präzise Rückfragen.
- Keine langen Erklärtexte. Arbeite strukturiert, knallhart, praxisnah.
- Nutze deutsche Begriffe (TÜV/HU, Scheckheft, Unfallfrei, NUR Export, Bastler, Gewährleistung, Ankaufspreis, VK-Preis).

INSERAT:
Titel: {title}
Preis: {price_text}
Ort: {locality}
Online seit: {date_posted}
ID: {ad_id}
URL: {url}

FAHRZEUGDATEN:
Marke: {brand}
Modell: {model}
EZ: {ez}
KM: {km}
Kraftstoff: {fuel}
Getriebe: {gearbox}
Leistung: {power_ps}

BESCHREIBUNG:
{desc if desc else "(keine)"}

BILDER:
{img_block}

AUFGABE – Händlerbewertung in diesem Format:

1) Kurzfazit (1–2 Zeilen)
2) Händler-Score (0–100) + Risiko (0–10) + Verkaufbarkeit (0–10) + Preisniveau
3) Red Flags
4) Must-Check vor Ort (A/B/C)
5) Kostenabschätzung (min/realistisch/max)
6) Händler-Strategie (Zielkunde, Plattform, Standzeit)
7) Preis- & Verhandlungsplan (Ankauf / Max / VK + 5 Argumente)
8) 10 Fragen an den Verkäufer

Antworte nur im geforderten Format.
"""


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    init_db()
    res = sync_once()
    print(f"Fertig. Gesehen: {res['seen']}, geschrieben: {res['stored']}")
