# Autoscan

Kleinanzeigen-Scraper mit AutoScout24-Preisvergleich. Flask PWA mit Push-Benachrichtigungen (iOS-kompatibel).

## Projektstruktur

```
autoscan/
├── app.py                   # Flask Web-App
├── scraper.py               # Kleinanzeigen Scraper
├── db.py                    # SQLite Datenbankschicht
├── providers/
│   ├── __init__.py
│   └── autoscout_stats.py   # AutoScout Preisscraper
├── static/
│   ├── sw.js                # Service Worker (Push)
│   └── manifest.webmanifest # PWA Manifest
├── requirements.txt
└── .replit
```

## Setup auf Replit

1. **Neues Replit** → "Import from GitHub" oder Dateien hochladen

2. **Secrets setzen** (Replit → Tools → Secrets):
   ```
   KA_AREA_SLUG    = bayern
   KA_AREA_CODE    = l5510
   KA_RADIUS       = 100
   KA_PRICE_MIN    = 2000
   KA_PRICE_MAX    = 9000
   KA_KM_MAX       = 120000
   VAPID_PUBLIC_KEY     = <dein VAPID public key>
   VAPID_PRIVATE_KEY_PEM = <dein VAPID private key>
   PUSH_SUBJECT    = mailto:deine@email.de
   ```

3. **VAPID Keys generieren** (einmalig, lokal):
   ```bash
   pip install pywebpush
   python -c "from py_vapid import Vapid; v=Vapid(); v.generate_keys(); print('Public:', v.public_key); print('Private PEM:', v.private_pem().decode())"
   ```

4. **Icons** – lege folgende Dateien in `static/icons/` ab:
   - `icon-192.png` (192×192)
   - `icon-512.png` (512×512)
   - `apple-touch-icon.png` (180×180)

5. **Run** → Replit startet automatisch via gunicorn auf Port 8080

## Umgebungsvariablen

| Variable | Beschreibung | Default |
|---|---|---|
| `KA_AREA_SLUG` | Bundesland/Region Slug | `bayern` |
| `KA_AREA_CODE` | Kleinanzeigen Regionscode | `l5510` |
| `KA_RADIUS` | Suchradius km | `100` |
| `KA_PRICE_MIN` | Mindestpreis Filter | leer |
| `KA_PRICE_MAX` | Höchstpreis Filter | leer |
| `KA_KM_MAX` | Max Kilometerstand | leer |
| `AUTOS_DB` | Pfad zur SQLite DB | `autos.db` |
| `VAPID_PUBLIC_KEY` | VAPID Public Key (Push) | leer |
| `VAPID_PRIVATE_KEY_PEM` | VAPID Private Key PEM | leer |
| `PUSH_SUBJECT` | Push mailto | `mailto:noreply@example.com` |
| `PORT` | Port (lokal) | `5000` |

## Features

- **Scraping**: Kleinanzeigen Seite 1+2, nur Privatanbieter, mit Detailseiten-Anreicherung
- **Vergleich**: AutoScout24 Ø-Preis pro Listing (Marke, Modell, Baujahr ±1, KM ±15%, Kraftstoff, Karosserie)
- **Färbung**: Zeile grün = günstiger als Markt, rot = teurer
- **Filter**: Preis, EZ, KM, PLZ, Stadt, Karosserie, Kraftstoff, Bilder, Datum
- **Push**: Web Push Benachrichtigungen (iOS als PWA, Android Chrome)
- **Prompt**: GPT-Händlerbewertungs-Prompt pro Listing kopieren

## iOS PWA Setup

1. Safari → Teilen → "Zum Home-Bildschirm"
2. App öffnen → "Push" Button → Erlauben
3. Benachrichtigungen kommen auch bei geschlossener App

## Karosserietyp Mapping

| Kleinanzeigen | AutoScout body |
|---|---|
| kleinwagen | 1 |
| cabrio | 2 |
| coupe | 3 |
| suv | 4 |
| kombi | 5 |
| limousine | 6 |
