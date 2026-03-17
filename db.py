import sqlite3
import os

DB_PATH = os.environ.get("AUTOS_DB", "autos.db")


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS listings (
            id              TEXT PRIMARY KEY,
            platform        TEXT,
            url             TEXT,
            title           TEXT,
            price_eur       INTEGER,
            km              INTEGER,
            ez_text         TEXT,
            first_reg       TEXT,
            postal_code     TEXT,
            city            TEXT,
            posted_at       TEXT,
            pics            INTEGER,
            brand           TEXT,
            model           TEXT,
            fuel            TEXT,
            gearbox         TEXT,
            body_type       TEXT,
            power_ps        INTEGER,
            doors           TEXT,
            hu_until        TEXT,
            emission_class  TEXT,
            color           TEXT,
            upholstery      TEXT,
            description     TEXT,
            image_urls_json TEXT,
            first_seen      TEXT DEFAULT (datetime('now')),
            last_seen       TEXT DEFAULT (datetime('now')),
            status          TEXT DEFAULT 'active'
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS listing_prices (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            listing_id  TEXT NOT NULL,
            price_eur   INTEGER,
            seen_at     TEXT DEFAULT (datetime('now')),
            FOREIGN KEY(listing_id) REFERENCES listings(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id         INTEGER PRIMARY KEY,
            endpoint   TEXT UNIQUE,
            p256dh     TEXT,
            auth       TEXT,
            filters    TEXT,
            max_price  INTEGER,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS push_sent (
            endpoint   TEXT NOT NULL,
            listing_id TEXT NOT NULL,
            sent_at    DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (endpoint, listing_id)
        )
    """)

    # Indizes
    for idx, col in [
        ("idx_listings_price",   "price_eur"),
        ("idx_listings_km",      "km"),
        ("idx_listings_postal",  "postal_code"),
        ("idx_listings_city",    "city"),
        ("idx_listings_posted",  "posted_at"),
        ("idx_listings_brand",   "brand"),
        ("idx_listings_body",    "body_type"),
    ]:
        cur.execute(f"CREATE INDEX IF NOT EXISTS {idx} ON listings({col})")

    # Migrations – idempotent
    _ensure_column(cur, "listings", "body_type",       "TEXT")
    _ensure_column(cur, "listings", "description",     "TEXT")
    _ensure_column(cur, "listings", "image_urls_json", "TEXT")
    _ensure_column(cur, "listings", "first_reg",       "TEXT")

    conn.commit()
    conn.close()


def _ensure_column(cur, table, col, type_sql):
    cur.execute(f"PRAGMA table_info({table})")
    existing = {r[1] for r in cur.fetchall()}
    if col not in existing:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {type_sql}")


def upsert_listing(row: dict) -> int:
    """
    Insert or update. Returns 1 if a real change happened, else 0.
    'id' is mandatory.
    """
    assert "id" in row, "upsert_listing: 'id' is required"

    cols = list(row.keys())
    placeholders = ", ".join(":" + c for c in cols)

    def diff_expr(c):
        if c in ("price_eur", "km", "pics", "power_ps"):
            return f"COALESCE(listings.{c}, -1) <> COALESCE(excluded.{c}, -1)"
        return f"COALESCE(listings.{c}, '') <> COALESCE(excluded.{c}, '')"

    diff_clauses = " OR ".join(diff_expr(c) for c in cols if c != "id")
    set_list = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "id")
    if set_list:
        set_list += ", "

    sql = f"""
        INSERT INTO listings ({", ".join(cols)})
        VALUES ({placeholders})
        ON CONFLICT(id) DO UPDATE SET
            {set_list}last_seen = datetime('now')
        WHERE {diff_clauses}
    """

    conn = get_conn()
    cur = conn.cursor()
    cur.execute(sql, row)
    changed = cur.rowcount

    # Preisverlauf
    if changed and "price_eur" in row and row["price_eur"] is not None:
        cur.execute(
            "INSERT INTO listing_prices(listing_id, price_eur) VALUES (?, ?)",
            (row["id"], row["price_eur"])
        )

    conn.commit()
    conn.close()
    return 1 if changed else 0
