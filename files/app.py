"""
app.py – Autoscan Flask Web-App
"""

import os
import sys
import json
import threading
import logging
import traceback
from time import monotonic
from datetime import datetime, timedelta

from flask import Flask, request, url_for, render_template_string, make_response, send_from_directory
from pywebpush import webpush, WebPushException

from db import get_conn, init_db
from providers.autoscout_stats import build_autoscout_url, fetch_autoscout_stats

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
APP_TITLE        = "Autoscan"
DB_PATH          = os.environ.get("AUTOS_DB", "autos.db")
PER_PAGE_DEFAULT = 50
VAPID_PUBLIC     = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE    = os.environ.get("VAPID_PRIVATE_KEY_PEM", "")
PUSH_SUBJECT     = os.environ.get("PUSH_SUBJECT", "mailto:noreply@example.com")

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = Flask(__name__)
logging.basicConfig(level=logging.INFO, stream=sys.stderr)


@app.errorhandler(Exception)
def handle_exception(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    app.logger.error(traceback.format_exc())
    return "Internal Server Error", 500


@app.after_request
def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"]        = "no-cache"
    resp.headers["Expires"]       = "0"
    return resp


@app.route("/manifest.webmanifest")
def manifest():
    resp = make_response(send_from_directory("static", "manifest.webmanifest"))
    resp.headers["Content-Type"] = "application/manifest+json"
    return resp


@app.route("/sw.js")
def sw():
    resp = make_response(send_from_directory("static", "sw.js"))
    resp.headers["Cache-Control"]        = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


# ---------------------------------------------------------------------------
# DB init
# ---------------------------------------------------------------------------
init_db()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def parse_int(v, default=None):
    try:
        return int(v) if v not in (None, "") else default
    except Exception:
        return default


def build_query(params):
    where, args = [], []

    if params.get("q"):
        where.append("title LIKE ?")
        args.append(f"%{params['q']}%")

    pmin = parse_int(params.get("price_min"))
    pmax = parse_int(params.get("price_max"))
    if pmin is not None:
        where.append("price_eur >= ?"); args.append(pmin)
    if pmax is not None:
        where.append("price_eur <= ?"); args.append(pmax)

    ez_min = parse_int(params.get("ez_min"))
    ez_max = parse_int(params.get("ez_max"))
    ez_year_sql = """
        CASE
            WHEN first_reg IS NOT NULL AND length(first_reg) >= 4 THEN
                CASE WHEN substr(first_reg,5,1)='-'
                     THEN CAST(substr(first_reg,1,4) AS INTEGER)
                     ELSE CAST(substr(first_reg,length(first_reg)-3,4) AS INTEGER)
                END
            WHEN ez_text IS NOT NULL AND length(ez_text) >= 4 THEN
                CAST(substr(ez_text,length(ez_text)-3,4) AS INTEGER)
            ELSE NULL
        END
    """
    if ez_min is not None:
        where.append(f"({ez_year_sql}) >= ?"); args.append(ez_min)
    if ez_max is not None:
        where.append(f"({ez_year_sql}) <= ?"); args.append(ez_max)

    km_max = parse_int(params.get("km_max"))
    if km_max is not None:
        where.append("km <= ?"); args.append(km_max)

    if params.get("postal_prefix"):
        where.append("postal_code LIKE ?")
        args.append(params["postal_prefix"].rstrip("%") + "%")

    if params.get("city"):
        where.append("city LIKE ?")
        args.append(f"%{params['city']}%")

    if params.get("body_type"):
        where.append("body_type = ?")
        args.append(params["body_type"].lower())

    if params.get("fuel"):
        where.append("fuel LIKE ?")
        args.append(f"%{params['fuel']}%")

    pics_min = parse_int(params.get("pics_min"))
    if pics_min is not None:
        where.append("IFNULL(pics,0) >= ?"); args.append(pics_min)

    posted_days = parse_int(params.get("posted_days"))
    if posted_days is not None and posted_days >= 0:
        where.append("posted_at IS NOT NULL AND posted_at >= date('now',?)")
        args.append(f"-{posted_days} day")

    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    sort = params.get("sort", "posted_desc")
    order_map = {
        "price_asc":   "ORDER BY (price_eur IS NULL), price_eur ASC,  last_seen DESC",
        "price_desc":  "ORDER BY (price_eur IS NULL), price_eur DESC, last_seen DESC",
        "km_asc":      "ORDER BY (km IS NULL),        km ASC,         last_seen DESC",
        "km_desc":     "ORDER BY (km IS NULL),        km DESC,        last_seen DESC",
        "posted_desc": "ORDER BY (posted_at IS NULL), posted_at DESC, last_seen DESC",
        "seen_desc":   "ORDER BY last_seen DESC",
        "title_asc":   "ORDER BY title COLLATE NOCASE ASC",
    }
    order_sql = order_map.get(sort, order_map["posted_desc"])

    return where_sql, args, order_sql


# ---------------------------------------------------------------------------
# Sync machinery
# ---------------------------------------------------------------------------
_sync_lock   = threading.Lock()
_last_sync   = 0.0
SYNC_COOLDOWN = 30  # seconds


def _notify_matches(new_rows):
    conn = get_conn()
    cur  = conn.cursor()
    subs = list(cur.execute(
        "SELECT endpoint, p256dh, auth, filters, max_price FROM push_subscriptions"
    ))
    for r in new_rows:
        rid   = str(r["id"])
        price = r["price_eur"]
        for (endpoint, p256dh, auth, filters, max_price) in subs:
            if cur.execute(
                "SELECT 1 FROM push_sent WHERE endpoint=? AND listing_id=?",
                (endpoint, rid)
            ).fetchone():
                continue

            params = {}
            if filters:
                from urllib.parse import parse_qs
                for k, v in parse_qs(filters).items():
                    params[k] = v[0] if v else ""

            ok = True
            if params.get("price_max") and price is not None:
                try:
                    if int(price) > int(params["price_max"]): ok = False
                except Exception: pass
            if max_price and price is not None:
                try:
                    if int(price) > int(max_price): ok = False
                except Exception: pass
            if params.get("km_max") and r["km"] is not None:
                try:
                    if int(r["km"]) > int(params["km_max"]): ok = False
                except Exception: pass
            if not ok:
                continue

            payload = {
                "title": "Neues Angebot",
                "body":  f"{r['title']} — {r['price_eur'] or '—'} € • {r['city'] or ''}",
                "url":   r["url"],
            }
            try:
                webpush(
                    subscription_info={"endpoint": endpoint, "keys": {"p256dh": p256dh, "auth": auth}},
                    data=json.dumps(payload),
                    vapid_private_key=VAPID_PRIVATE,
                    vapid_claims={"sub": PUSH_SUBJECT},
                )
                cur.execute(
                    "INSERT OR IGNORE INTO push_sent(endpoint, listing_id) VALUES(?,?)",
                    (endpoint, rid)
                )
                conn.commit()
            except WebPushException:
                cur.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))
                conn.commit()
    conn.close()


@app.get("/api/sync")
def api_sync():
    global _last_sync
    if monotonic() - _last_sync < SYNC_COOLDOWN:
        return {"ok": True, "seen": 0, "stored": 0, "changed": False}
    if not _sync_lock.acquire(blocking=False):
        return {"ok": True, "seen": 0, "stored": 0, "changed": False}
    try:
        from scraper import sync_once
        res     = sync_once()
        _last_sync = monotonic()
        changed = res.get("stored", 0) > 0
        if changed:
            conn = get_conn(); cur = conn.cursor()
            cur.execute("""
                SELECT id, title, price_eur, km, city, url, posted_at,
                       postal_code, ez_text, first_reg, pics
                FROM listings ORDER BY last_seen DESC LIMIT 50
            """)
            new_rows = cur.fetchall()
            conn.close()
            _notify_matches(new_rows)
        return {"ok": True, **res, "changed": changed}
    finally:
        _sync_lock.release()


# ---------------------------------------------------------------------------
# AutoScout stats API
# ---------------------------------------------------------------------------
@app.get("/api/autoscout_stats")
def api_autoscout_stats():
    lid = (request.args.get("id") or "").strip()
    if not lid:
        return {"ok": False, "error": "missing id"}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        SELECT id, km, ez_text, first_reg, brand, model, fuel, gearbox, body_type
        FROM listings WHERE id=?
    """, (lid,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return {"ok": False, "error": "not found"}, 404
    if not (row["brand"] or "").strip() or not (row["model"] or "").strip():
        return {"ok": True, "count": 0, "avg_price_eur": 0, "url": ""}
    url = build_autoscout_url(row)
    if not url:
        return {"ok": True, "count": 0, "avg_price_eur": 0, "url": ""}
    return fetch_autoscout_stats(url), 200


# ---------------------------------------------------------------------------
# Prompt API
# ---------------------------------------------------------------------------
@app.get("/api/prompt")
def api_prompt():
    lid = (request.args.get("id") or "").strip()
    if not lid:
        return {"ok": False, "error": "missing id"}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        SELECT id, title, price_eur, km, city, posted_at, url, ez_text,
               brand, model, fuel, gearbox, first_reg, description, image_urls_json
        FROM listings WHERE id=?
    """, (lid,))
    r = cur.fetchone()
    conn.close()
    if not r:
        return {"ok": False, "error": "not found"}, 404

    imgs = []
    try:
        if r["image_urls_json"]:
            imgs = json.loads(r["image_urls_json"])
    except Exception:
        pass

    from scraper import build_haendler_prompt
    listing = {
        "title":      r["title"] or "",
        "price_text": f"{r['price_eur']} €" if r["price_eur"] else "k.A.",
        "locality":   r["city"] or "k.A.",
        "date_posted":r["posted_at"] or "k.A.",
        "ad_id":      r["id"],
        "url":        r["url"] or "",
        "details": {
            "Marke":     r["brand"] or "",
            "Modell":    r["model"] or "",
            "EZ":        r["first_reg"] or r["ez_text"] or "",
            "KM":        str(r["km"]) if r["km"] else "",
            "Kraftstoff":r["fuel"] or "",
            "Getriebe":  r["gearbox"] or "",
        },
        "description": r["description"] or "",
        "image_urls":  imgs,
    }
    prompt = build_haendler_prompt(listing)
    return {"ok": True, "prompt": prompt}, 200


# ---------------------------------------------------------------------------
# Push APIs
# ---------------------------------------------------------------------------
@app.post("/api/push/subscribe")
def api_push_subscribe():
    data = request.get_json(force=True, silent=True) or {}
    sub  = data.get("subscription") or {}
    if not (sub.get("endpoint") and sub.get("keys", {}).get("p256dh") and sub["keys"].get("auth")):
        return {"ok": False, "error": "bad subscription"}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO push_subscriptions(endpoint, p256dh, auth, filters, max_price)
        VALUES(?,?,?,?,?)
        ON CONFLICT(endpoint) DO UPDATE SET
            p256dh=excluded.p256dh, auth=excluded.auth,
            filters=excluded.filters, max_price=excluded.max_price
    """, (sub["endpoint"], sub["keys"]["p256dh"], sub["keys"]["auth"],
          data.get("filters", ""), data.get("max_price")))
    conn.commit(); conn.close()
    return {"ok": True}


@app.post("/api/push/unsubscribe")
def api_push_unsubscribe():
    data = request.get_json(force=True, silent=True) or {}
    ep   = (data.get("endpoint") or "").strip()
    if not ep:
        return {"ok": False}, 400
    conn = get_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (ep,))
    cur.execute("DELETE FROM push_sent WHERE endpoint=?", (ep,))
    conn.commit(); conn.close()
    return {"ok": True}


@app.get("/api/push/list")
def api_push_list():
    conn = get_conn(); cur = conn.cursor()
    rows = cur.execute("""
        SELECT endpoint, filters, max_price, created_at
        FROM push_subscriptions ORDER BY created_at DESC
    """).fetchall()
    conn.close()
    return {"ok": True, "subs": [dict(r) for r in rows]}


# ---------------------------------------------------------------------------
# Main index
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    params = {
        "q":             request.args.get("q", ""),
        "price_min":     request.args.get("price_min", "2000"),
        "price_max":     request.args.get("price_max", "9000"),
        "ez_min":        request.args.get("ez_min", "2012"),
        "ez_max":        request.args.get("ez_max", ""),
        "km_max":        request.args.get("km_max", "120000"),
        "postal_prefix": request.args.get("postal_prefix", ""),
        "city":          request.args.get("city", ""),
        "body_type":     request.args.get("body_type", ""),
        "fuel":          request.args.get("fuel", ""),
        "pics_min":      request.args.get("pics_min", ""),
        "posted_days":   request.args.get("posted_days", ""),
        "sort":          request.args.get("sort", "posted_desc"),
    }

    page     = max(parse_int(request.args.get("page"), 1), 1)
    per_page = max(parse_int(request.args.get("per_page"), PER_PAGE_DEFAULT), 1)
    offset   = (page - 1) * per_page

    where_sql, args, order_sql = build_query(params)

    conn = get_conn(); cur = conn.cursor()
    cur.execute(f"SELECT COUNT(*) FROM listings {where_sql}", args)
    total = cur.fetchone()[0]

    cur.execute(f"""
        SELECT id, title, price_eur, km, postal_code, city, posted_at,
               pics, url, platform, last_seen, ez_text,
               brand, model, fuel, gearbox, first_reg, body_type
        FROM listings {where_sql} {order_sql} LIMIT ? OFFSET ?
    """, args + [per_page, offset])
    rows = cur.fetchall()
    conn.close()

    def page_url(p):
        qs = request.args.to_dict(flat=True)
        qs["page"] = str(max(p, 1))
        return url_for("index", **qs)

    return render_template_string(
        TPL,
        app_title=APP_TITLE,
        rows=rows,
        total=total,
        page=page,
        per_page=per_page,
        has_prev=(page > 1),
        has_next=(offset + len(rows)) < total,
        prev_url=page_url(page - 1),
        next_url=page_url(page + 1),
        params=params,
        VAPID_PUBLIC=VAPID_PUBLIC,
        build_autoscout_url=build_autoscout_url,
    )


# ---------------------------------------------------------------------------
# HTML Template
# ---------------------------------------------------------------------------
TPL = r"""<!doctype html>
<html lang="de">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <link rel="manifest" href="/manifest.webmanifest">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="theme-color" content="#0f172a">
  <title>{{ app_title }}</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=DM+Mono:wght@400;500&family=DM+Sans:wght@400;500;600;700&display=swap" rel="stylesheet">
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    * { font-family: 'DM Sans', sans-serif; }
    .mono { font-family: 'DM Mono', monospace; }
    :root {
      --bg: #0f172a; --surface: #1e293b; --border: #334155;
      --accent: #38bdf8; --accent2: #818cf8;
      --green: #4ade80; --red: #f87171; --text: #e2e8f0; --muted: #64748b;
    }
    body { background: var(--bg); color: var(--text); min-height: 100vh; }
    ::-webkit-scrollbar { height:6px; width:6px; }
    ::-webkit-scrollbar-thumb { background: var(--border); border-radius:4px; }
    ::-webkit-scrollbar-track { background: var(--bg); }
    input, select { background: var(--surface) !important; color: var(--text) !important;
                    border-color: var(--border) !important; border-radius: 8px !important; }
    input::placeholder { color: var(--muted) !important; }
    input:focus, select:focus { outline: 2px solid var(--accent) !important; border-color: transparent !important; }
    .badge-green { background: rgba(74,222,128,.15); color: var(--green); border: 1px solid rgba(74,222,128,.3); }
    .badge-red   { background: rgba(248,113,113,.15); color: var(--red);   border: 1px solid rgba(248,113,113,.3); }
    .badge-blue  { background: rgba(56,189,248,.12); color: var(--accent); border: 1px solid rgba(56,189,248,.25); }
    .row-green td { background: rgba(74,222,128,.06) !important; }
    .row-red   td { background: rgba(248,113,113,.07) !important; }
    .btn-primary { background: var(--accent); color: #0f172a; font-weight:600; border-radius:8px; padding: 8px 16px; transition: opacity .15s; }
    .btn-primary:hover { opacity:.85; }
    .btn-ghost { border: 1px solid var(--border); color: var(--text); border-radius:8px; padding:8px 16px; transition: background .15s; }
    .btn-ghost:hover { background: var(--surface); }
    table { border-collapse: separate; border-spacing: 0; }
    thead th { background: var(--surface); position: sticky; top:0; z-index:10; border-bottom: 1px solid var(--border); padding: 10px 12px; font-size:.75rem; font-weight:600; letter-spacing:.04em; text-transform:uppercase; color: var(--muted); white-space:nowrap; }
    tbody tr { border-bottom: 1px solid rgba(51,65,85,.5); transition: background .1s; }
    tbody tr:hover td { background: rgba(56,189,248,.05); }
    tbody td { padding: 10px 12px; font-size:.82rem; vertical-align: middle; }
    .modal-bg { background: rgba(0,0,0,.7); backdrop-filter: blur(4px); }
    .modal-box { background: var(--surface); border: 1px solid var(--border); border-radius:16px; }
    textarea { background: var(--bg) !important; color: var(--text) !important; border-color: var(--border) !important; border-radius:8px !important; }
    .pill { display:inline-flex; align-items:center; gap:4px; padding:2px 8px; border-radius:99px; font-size:.7rem; font-weight:500; }
    .tag-platform { background:rgba(129,140,248,.15); color:var(--accent2); border:1px solid rgba(129,140,248,.25); }
  </style>
</head>
<body>

<!-- Header -->
<header style="border-bottom:1px solid var(--border); background:rgba(15,23,42,.95); backdrop-filter:blur(12px);" class="sticky top-0 z-40 px-4 py-3">
  <div class="max-w-screen-2xl mx-auto flex items-center justify-between">
    <div class="flex items-center gap-3">
      <div style="background:var(--accent); color:#0f172a; font-weight:700; font-size:.9rem; border-radius:10px; width:36px; height:36px; display:grid; place-items:center;" class="mono">AS</div>
      <div>
        <div style="font-weight:700; font-size:1.05rem; letter-spacing:-.02em;">{{ app_title }}</div>
        <div style="color:var(--muted); font-size:.7rem;" class="mono">kleinanzeigen → autoscout vergleich</div>
      </div>
    </div>
    <div class="flex items-center gap-2">
      <button id="pushBtn" class="btn-ghost text-sm">🔔 Push</button>
      <button id="pushManageBtn" class="btn-ghost text-sm">Abos</button>
      <a href="{{ url_for('index') }}" class="btn-ghost text-sm">Reset</a>
    </div>
  </div>
</header>

<main class="max-w-screen-2xl mx-auto px-4 py-5 space-y-4">

  <!-- Filter -->
  <form method="get" style="background:var(--surface); border:1px solid var(--border); border-radius:16px;" class="p-4">
    <div class="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-6 gap-3">

      <label class="space-y-1 col-span-2 md:col-span-2">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">Titel</span>
        <input name="q" value="{{ params.q }}" placeholder="BMW, Golf, Polo…" class="w-full px-3 py-2 text-sm border"/>
      </label>

      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">Preis min €</span>
        <input type="number" name="price_min" value="{{ params.price_min }}" class="w-full px-3 py-2 text-sm border"/>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">Preis max €</span>
        <input type="number" name="price_max" value="{{ params.price_max }}" class="w-full px-3 py-2 text-sm border"/>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">EZ min</span>
        <input type="number" name="ez_min" value="{{ params.ez_min }}" placeholder="2013" class="w-full px-3 py-2 text-sm border"/>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">EZ max</span>
        <input type="number" name="ez_max" value="{{ params.ez_max }}" placeholder="2025" class="w-full px-3 py-2 text-sm border"/>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">KM max</span>
        <input type="number" name="km_max" value="{{ params.km_max }}" class="w-full px-3 py-2 text-sm border"/>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">PLZ Prefix</span>
        <input name="postal_prefix" value="{{ params.postal_prefix }}" placeholder="80, 85…" class="w-full px-3 py-2 text-sm border"/>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">Stadt</span>
        <input name="city" value="{{ params.city }}" placeholder="München…" class="w-full px-3 py-2 text-sm border"/>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">Karosserie</span>
        <select name="body_type" class="w-full px-3 py-2 text-sm border">
          <option value="">Alle</option>
          {% for bt in [('kleinwagen','Kleinwagen'),('cabrio','Cabrio'),('coupe','Coupé'),('suv','SUV'),('kombi','Kombi'),('limousine','Limousine')] %}
          <option value="{{ bt[0] }}" {% if params.body_type==bt[0] %}selected{% endif %}>{{ bt[1] }}</option>
          {% endfor %}
        </select>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">Kraftstoff</span>
        <select name="fuel" class="w-full px-3 py-2 text-sm border">
          <option value="">Alle</option>
          {% for f in ['Benzin','Diesel','Elektro','Hybrid'] %}
          <option value="{{ f }}" {% if params.fuel==f %}selected{% endif %}>{{ f }}</option>
          {% endfor %}
        </select>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">Min. Bilder</span>
        <input type="number" name="pics_min" value="{{ params.pics_min }}" placeholder="0" class="w-full px-3 py-2 text-sm border"/>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">Neu (Tage)</span>
        <input type="number" name="posted_days" value="{{ params.posted_days }}" placeholder="7" class="w-full px-3 py-2 text-sm border"/>
      </label>
      <label class="space-y-1">
        <span style="font-size:.7rem; color:var(--muted); text-transform:uppercase; letter-spacing:.05em; font-weight:600;">Sortierung</span>
        <select name="sort" class="w-full px-3 py-2 text-sm border">
          {% for s,l in [('posted_desc','Neueste'),('price_asc','Preis ↑'),('price_desc','Preis ↓'),('km_asc','KM ↑'),('km_desc','KM ↓'),('seen_desc','Zuletzt gesehen'),('title_asc','Titel A–Z')] %}
          <option value="{{ s }}" {% if params.sort==s %}selected{% endif %}>{{ l }}</option>
          {% endfor %}
        </select>
      </label>
    </div>
    <div class="flex items-center justify-end gap-2 mt-3">
      <button type="submit" class="btn-primary">Filtern</button>
    </div>
  </form>

  <!-- Stats bar -->
  <div class="flex items-center justify-between">
    <div style="color:var(--muted); font-size:.8rem;" class="mono">
      <span style="color:var(--accent); font-weight:600;">{{ total }}</span> Treffer
    </div>
    <nav class="flex items-center gap-2">
      {% if has_prev %}<a href="{{ prev_url }}" class="btn-ghost text-sm py-1 px-3">← Zurück</a>{% endif %}
      <span style="color:var(--muted); font-size:.8rem;" class="mono">Seite {{ page }}</span>
      {% if has_next %}<a href="{{ next_url }}" class="btn-ghost text-sm py-1 px-3">Weiter →</a>{% endif %}
    </nav>
  </div>

  <!-- Table -->
  <div style="background:var(--surface); border:1px solid var(--border); border-radius:16px;" class="overflow-hidden">
    <div class="overflow-auto">
      <table class="min-w-full">
        <thead>
          <tr>
            <th>Titel</th>
            <th class="text-right">Preis</th>
            <th class="text-right">KM</th>
            <th>EZ</th>
            <th>Karosserie</th>
            <th>Kraftstoff</th>
            <th>PLZ / Stadt</th>
            <th class="text-center">Bilder</th>
            <th>Datum</th>
            <th>AutoScout Ø</th>
            <th class="text-center">Aktionen</th>
          </tr>
        </thead>
        <tbody id="tableBody">
          {% for r in rows %}
          <tr data-id="{{ r['id'] }}" data-price="{{ r['price_eur'] or '' }}">
            <td>
              <div style="font-weight:600; font-size:.83rem; max-width:260px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">{{ r['title'] or '—' }}</div>
              <div style="color:var(--muted); font-size:.68rem;" class="mono">{{ r['id'] }}</div>
            </td>
            <td class="text-right mono" style="font-weight:600; color:var(--accent);">
              {% if r['price_eur'] %}{{ '{:,.0f}'.format(r['price_eur']).replace(',','.') }} €{% else %}—{% endif %}
            </td>
            <td class="text-right mono" style="color:var(--muted);">
              {% if r['km'] %}{{ '{:,.0f}'.format(r['km']).replace(',','.') }}{% else %}—{% endif %}
            </td>
            <td class="mono" style="font-size:.78rem;">{{ r['ez_text'] or '—' }}</td>
            <td>
              {% if r['body_type'] %}
              <span class="pill tag-platform">{{ r['body_type'] }}</span>
              {% else %}—{% endif %}
            </td>
            <td style="font-size:.78rem;">{{ r['fuel'] or '—' }}</td>
            <td style="font-size:.78rem; color:var(--muted);">{{ r['postal_code'] or '' }} {{ r['city'] or '—' }}</td>
            <td class="text-center">
              {% if r['pics'] is not none %}
              <span class="pill badge-blue">{{ r['pics'] }}</span>
              {% else %}—{% endif %}
            </td>
            <td style="font-size:.75rem; color:var(--muted);" class="mono">{{ (r['posted_at'] or '—')[:10] }}</td>
            <td>
              {% if r['brand'] and r['model'] %}
              <span class="mono text-xs" style="color:var(--muted);" data-as-id="{{ r['id'] }}">lädt…</span>
              {% else %}—{% endif %}
            </td>
            <td class="text-center">
              <div class="flex items-center gap-1 justify-center">
                <a href="{{ r['url'] }}" target="_blank" rel="noopener"
                   style="font-size:.72rem; color:var(--accent);" class="btn-ghost py-1 px-2">↗</a>
                {% if r['brand'] and r['model'] %}
                <a href="{{ build_autoscout_url(r) }}" target="_blank" rel="noopener"
                   style="font-size:.72rem;" class="btn-ghost py-1 px-2">AS</a>
                {% endif %}
                <button data-prompt-btn data-row-id="{{ r['id'] }}"
                        data-title="{{ (r['title'] or '')|e }}"
                        data-price="{{ r['price_eur'] or '' }}"
                        data-km="{{ r['km'] or '' }}"
                        data-city="{{ (r['city'] or '')|e }}"
                        style="font-size:.72rem;" class="btn-ghost py-1 px-2">GPT</button>
              </div>
            </td>
          </tr>
          {% endfor %}
          {% if not rows %}
          <tr><td colspan="11" style="text-align:center; color:var(--muted); padding:40px;" class="mono">Keine Treffer.</td></tr>
          {% endif %}
        </tbody>
      </table>
    </div>
  </div>

  <div style="color:var(--muted); font-size:.7rem; text-align:center;" class="mono pt-2">
    autoscan · kleinanzeigen scraper + autoscout vergleich
  </div>
</main>

<!-- Prompt Modal -->
<div id="promptModal" class="fixed inset-0 z-50 hidden" aria-hidden="true">
  <div id="promptBackdrop" class="modal-bg absolute inset-0"></div>
  <div class="relative mx-auto mt-16 w-[92vw] max-w-2xl">
    <div class="modal-box overflow-hidden">
      <div style="border-bottom:1px solid var(--border);" class="flex items-center justify-between px-4 py-3">
        <div>
          <div style="font-weight:600; font-size:.85rem;">Händler-Prompt</div>
          <div id="promptMeta" style="color:var(--muted); font-size:.7rem;" class="mono"></div>
        </div>
        <button id="promptClose" class="btn-ghost py-1 px-3 text-sm">✕</button>
      </div>
      <div class="p-4 space-y-3">
        <textarea id="promptText" class="w-full h-64 px-3 py-2 text-sm border" style="resize:vertical;"></textarea>
        <div class="flex items-center justify-end gap-2">
          <span id="promptCopyMsg" style="color:var(--muted); font-size:.75rem;" class="mr-auto mono"></span>
          <button id="promptCopyBtn" class="btn-primary text-sm">⧉ Kopieren</button>
          <button id="promptDoneBtn" class="btn-ghost text-sm">Schließen</button>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- Push Modal -->
<div id="pushModal" class="fixed inset-0 z-50 hidden" aria-hidden="true">
  <div id="pushBackdrop" class="modal-bg absolute inset-0"></div>
  <div class="relative mx-auto mt-16 w-[92vw] max-w-xl">
    <div class="modal-box overflow-hidden">
      <div style="border-bottom:1px solid var(--border);" class="flex items-center justify-between px-4 py-3">
        <div style="font-weight:600; font-size:.85rem;">Push-Abonnements</div>
        <button id="pushClose" class="btn-ghost py-1 px-3 text-sm">✕</button>
      </div>
      <div class="p-4 space-y-3">
        <div id="pushList" style="color:var(--muted); font-size:.82rem;"></div>
        <div class="flex justify-end gap-2 pt-2">
          <button id="pushReloadBtn" class="btn-ghost text-sm">Aktualisieren</button>
          <button id="pushDoneBtn" class="btn-primary text-sm">Schließen</button>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
const VAPID_PUBLIC = {{ VAPID_PUBLIC|tojson }};
const REFRESH_MS   = 30000;

// ---- AutoScout badges ----
async function loadASBadges() {
  const els = document.querySelectorAll('[data-as-id]');
  for (const el of els) {
    const id  = el.getAttribute('data-as-id');
    const row = el.closest('tr');
    const itemPrice = Number(row?.dataset?.price || 0);
    try {
      const r = await fetch('/api/autoscout_stats?id=' + encodeURIComponent(id), {cache:'no-store'});
      const j = await r.json();
      if (!j.ok || j.count === 0) { el.textContent = '—'; continue; }
      const avg = j.avg_price_eur || 0;
      const avgFmt = avg.toLocaleString('de-DE');
      el.innerHTML = `<span style="color:var(--accent);font-weight:600;">${avgFmt} €</span> <span style="color:var(--muted);">(${j.count})</span>`;
      // Zeile färben
      if (row && avg > 0 && itemPrice > 0) {
        row.classList.remove('row-green','row-red');
        row.classList.add(avg > itemPrice ? 'row-green' : 'row-red');
      }
    } catch { el.textContent = '—'; }
  }
}

// ---- Autosync ----
async function autosync() {
  try {
    const r = await fetch('/api/sync', {cache:'no-store'});
    const d = await r.json();
    if (d.changed) {
      const flash = document.createElement('div');
      flash.textContent = '✦ Neue Angebote';
      Object.assign(flash.style, {
        position:'fixed', top:'16px', right:'16px',
        background:'var(--green)', color:'#0f172a',
        padding:'8px 16px', borderRadius:'8px',
        fontWeight:'700', fontSize:'.82rem', zIndex:'9999'
      });
      document.body.appendChild(flash);
      setTimeout(() => flash.remove(), 3000);
    }
  } catch {}
}

// ---- Push ----
function urlBase64ToUint8Array(b64) {
  const padding = '='.repeat((4 - b64.length % 4) % 4);
  const base64  = (b64 + padding).replace(/-/g,'+').replace(/_/g,'/');
  const raw     = atob(base64);
  return Uint8Array.from([...raw].map(c => c.charCodeAt(0)));
}

async function subscribePush() {
  if (!('serviceWorker' in navigator) || !('PushManager' in window)) {
    alert('Push nicht verfügbar'); return;
  }
  try {
    const reg  = await navigator.serviceWorker.register('/sw.js', {scope:'/'});
    await navigator.serviceWorker.ready;
    const perm = await Notification.requestPermission();
    if (perm !== 'granted') { alert('Berechtigung verweigert'); return; }
    const sub  = await reg.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(VAPID_PUBLIC)
    });
    const form    = document.querySelector('form[method="get"]');
    const filters = new URLSearchParams(new FormData(form)).toString();
    const r = await fetch('/api/push/subscribe', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({subscription: sub.toJSON(), filters})
    });
    const j = await r.json();
    if (j.ok) {
      await reg.showNotification('Autoscan', {body: 'Push aktiv.'});
      alert('Push aktiviert.');
    }
  } catch(e) { alert('Fehler: ' + e.message); }
}

async function loadPushSubs() {
  const list = document.getElementById('pushList');
  list.textContent = 'Lade…';
  const r = await fetch('/api/push/list', {cache:'no-store'});
  const j = await r.json();
  if (!j.ok || !j.subs.length) { list.textContent = 'Keine Abos.'; return; }
  list.innerHTML = j.subs.map(s => `
    <div style="border:1px solid var(--border); border-radius:8px; padding:10px; margin-bottom:8px; display:flex; justify-content:space-between; align-items:center;">
      <div>
        <div style="font-size:.7rem; color:var(--muted);" class="mono">${(s.endpoint||'').slice(0,50)}…</div>
        <div style="font-size:.72rem; margin-top:4px;">${s.filters || 'alle Filter'}</div>
      </div>
      <button data-del="${btoa(unescape(encodeURIComponent(s.endpoint||'')))}"
              style="color:var(--red); font-size:.75rem; border:1px solid rgba(248,113,113,.3); padding:4px 10px; border-radius:6px;">Löschen</button>
    </div>
  `).join('');
  list.querySelectorAll('[data-del]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const ep = decodeURIComponent(escape(atob(btn.dataset.del)));
      await fetch('/api/push/unsubscribe', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({endpoint: ep})
      });
      loadPushSubs();
    });
  });
}

// ---- Prompt modal ----
function openModal(id) {
  document.getElementById(id).classList.remove('hidden');
  document.getElementById(id).setAttribute('aria-hidden','false');
}
function closeModal(id) {
  document.getElementById(id).classList.add('hidden');
  document.getElementById(id).setAttribute('aria-hidden','true');
}

document.addEventListener('DOMContentLoaded', () => {
  // Prompt buttons
  function bindPromptBtns(root) {
    (root || document).querySelectorAll('[data-prompt-btn]').forEach(btn => {
      if (btn.dataset.bound) return;
      btn.dataset.bound = '1';
      btn.addEventListener('click', async () => {
        const id    = btn.dataset.rowId;
        const title = btn.dataset.title;
        document.getElementById('promptMeta').textContent = title;
        document.getElementById('promptText').value = 'Lade…';
        openModal('promptModal');
        try {
          const r = await fetch('/api/prompt?id=' + encodeURIComponent(id), {cache:'no-store'});
          const j = await r.json();
          document.getElementById('promptText').value = j.ok ? j.prompt : 'Fehler beim Laden.';
        } catch { document.getElementById('promptText').value = 'Netzwerkfehler.'; }
      });
    });
  }
  bindPromptBtns(document);

  // Modal close
  ['promptBackdrop','promptClose','promptDoneBtn'].forEach(id =>
    document.getElementById(id)?.addEventListener('click', () => closeModal('promptModal'))
  );
  ['pushBackdrop','pushClose','pushDoneBtn'].forEach(id =>
    document.getElementById(id)?.addEventListener('click', () => closeModal('pushModal'))
  );
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') { closeModal('promptModal'); closeModal('pushModal'); }
  });

  // Copy
  document.getElementById('promptCopyBtn')?.addEventListener('click', async () => {
    const txt = document.getElementById('promptText').value;
    await navigator.clipboard.writeText(txt);
    const msg = document.getElementById('promptCopyMsg');
    msg.textContent = 'Kopiert!';
    setTimeout(() => msg.textContent = '', 1500);
  });

  // Push
  document.getElementById('pushBtn')?.addEventListener('click', subscribePush);
  document.getElementById('pushManageBtn')?.addEventListener('click', () => {
    openModal('pushModal'); loadPushSubs();
  });
  document.getElementById('pushReloadBtn')?.addEventListener('click', loadPushSubs);

  // Init
  loadASBadges();
  autosync();
  setInterval(autosync, REFRESH_MS);
});
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"[i] DB: {DB_PATH}")
    print(f"[i] http://0.0.0.0:{port}")
    app.run(host="0.0.0.0", port=port, debug=False)
