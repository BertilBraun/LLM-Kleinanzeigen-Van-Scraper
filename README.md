## Van Listing Scraper

### Documentation: Example of Usability
Below is a minimal example preview and links to example artifacts:

![Example screenshot](documentation/example.png)

- View the interactive example map: [`documentation/map.html`](documentation/map.html)
- Inspect the example CSV: [`documentation/data.csv`](documentation/data.csv)

Note: Some code hosts (like GitHub) do not render HTML inline. Download and open `map.html` locally in a browser if it doesn’t preview.

Small, stateful scraper for German vehicle classifieds (e.g., `kleinanzeigen`, `mobile.de`).

It:
- Converts listing pages to markdown, extracts structured data with an LLM, and normalizes fields
- Geocodes locations via Nominatim (OpenStreetMap)
- Exports CSV/JSON and generates an interactive `folium` map

### Requirements
- Python 3.10+
- `pip install -r requirements.txt`
- Environment variable `GEMINI_API_KEY` set to a valid API key

Set the environment variable (examples):
- Windows (cmd): `set GEMINI_API_KEY=your_api_key`
- Windows (PowerShell): `$env:GEMINI_API_KEY="your_api_key"`
- macOS/Linux (bash/zsh): `export GEMINI_API_KEY=your_api_key`

### Install
```bash
pip install -r requirements.txt
```

### CLI Usage
Add one or more listing URLs (scrapes immediately and writes outputs):
```bash
python van_listing_scraper.py add https://www.kleinanzeigen.de/s-anzeige/12345 https://suchen.mobile.de/fahrzeuge/details.html?id=67890
```

Refresh all tracked listings (re-fetch pages, update outputs):
```bash
python van_listing_scraper.py refresh
```

List tracked URLs and status timestamps:
```bash
python van_listing_scraper.py list
```

Remove a URL from the registry (active or sold):
```bash
python van_listing_scraper.py remove https://www.kleinanzeigen.de/s-anzeige/12345
```

### Outputs (in `out/`)
- `data.csv`: Active listings (flat table)
- `data.json`: Active listings (JSON array)
- `sold.csv`: Listings marked sold/offline
- `map.html`: Interactive map with markers (blue = active, red = sold/offline)
- `pages/`: Cached raw HTML pages
- `state.json`: Internal registry and last-parse metadata

Map popups include title, price, KM, power, HU/TÜV, and a link to the original listing. If a precise coordinate is known, the popup includes a direct Google Maps directions link; otherwise a search link is used.

### CSV Fields
The CSV columns are derived from the internal `Listing` model and may include:
`url, title, brand, model, variant, power_ps, fuel, euro_norm, first_registration, mileage_km, price_eur, hu_tuev_until, repairs_notes, extras, cruise_control, published_date, raw_location_text, address_for_geocoding, source, lat, lon, phone, image_url, status`.

### Tips & Fair Use
- Be polite: the script has built-in delays; don’t reduce them excessively.
- Respect site terms of service; only scrape pages you’re allowed to.
- Nominatim has usage policies and rate limits; keep requests reasonable.

### Troubleshooting
- If the script exits about missing credentials, ensure `GEMINI_API_KEY` is set in your shell.
- If no markers show on the map, listings may lack geocodable addresses; check `raw_location_text`/`address_for_geocoding` in `data.csv`.


