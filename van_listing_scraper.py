#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, re, json, time, html, csv, hashlib, argparse, datetime
import importlib
import atexit
from pathlib import Path
from typing import Optional, List, Dict, Any
import requests
from markdownify import markdownify as md
from pydantic import BaseModel, Field, field_validator
from dateutil import parser as dtp
from tenacity import retry, wait_exponential, stop_after_attempt
import folium
from openai import OpenAI  # Google Gemini via OpenAI-compatible API
from bs4 import BeautifulSoup
import urllib.parse
from dotenv import load_dotenv

load_dotenv()

# ---------------- Config ----------------
USER_AGENT = 'ListingsLLM-Geocoder/0.2 (contact: you@example.com)'
COUNTRY_BIAS = 'de'
OUT = Path('out')
OUT.mkdir(exist_ok=True)
STATE_PATH = OUT / 'state.json'
PAGES_DIR = OUT / 'pages'
PAGES_DIR.mkdir(exist_ok=True)
RATE_S = 1.0  # be polite to sites + Nominatim
MAP_PATH = OUT / 'map.html'
DATA_JSON = OUT / 'data.json'
DATA_CSV = OUT / 'data.csv'
SOLD_CSV = OUT / 'sold.csv'

# ---------------- HTTP ----------------
S = requests.Session()
S.headers.update({'User-Agent': USER_AGENT, 'Accept-Language': 'de,de-DE;q=0.9,en;q=0.8'})


@retry(wait=wait_exponential(1, 2, 8), stop=stop_after_attempt(3))
def http_get(url: str) -> requests.Response:
    r = S.get(url, timeout=25)
    r.raise_for_status()
    return r


# ---------------- Selenium (Headless Browser) ----------------
DRIVER = None  # lazy-initialized global driver


def _quit_driver() -> None:
    global DRIVER
    try:
        if DRIVER is not None:
            DRIVER.quit()
    except Exception:
        pass
    finally:
        DRIVER = None


def get_driver() -> Any:
    global DRIVER
    if DRIVER is not None:
        return DRIVER
    # Import Selenium lazily to avoid linter errors when not installed
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from webdriver_manager.chrome import ChromeDriverManager

    opts = Options()
    # Use Chrome's new headless mode for better rendering parity
    opts.add_argument('--headless=new')
    opts.add_argument('--disable-gpu')
    opts.add_argument('--no-sandbox')
    opts.add_argument('--window-size=1280,2200')
    opts.add_argument(f'--user-agent={USER_AGENT}')
    opts.add_argument('--lang=de-DE,de')
    service = Service(ChromeDriverManager().install())
    DRIVER = webdriver.Chrome(service=service, options=opts)
    DRIVER.set_page_load_timeout(40)
    DRIVER.set_script_timeout(40)
    atexit.register(_quit_driver)
    return DRIVER


@retry(wait=wait_exponential(1, 2, 8), stop=stop_after_attempt(3))
def selenium_fetch_html(url: str) -> str:
    # Import Selenium lazily inside function
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support.ui import WebDriverWait
    from selenium.webdriver.support import expected_conditions as EC

    drv = get_driver()
    drv.get(url)
    source = guess_source(url)
    if source == 'kleinanzeigen':
        WebDriverWait(drv, 20).until(EC.presence_of_element_located((By.CSS_SELECTOR, '#viewad-product')))
    elif source == 'mobile.de':
        WebDriverWait(drv, 25).until(EC.presence_of_element_located((By.CSS_SELECTOR, '[data-testid="vip-desktop"]')))
    else:
        raise ValueError(f'Unknown source: {source}')
        WebDriverWait(drv, 15).until(EC.presence_of_element_located((By.TAG_NAME, 'body')))
    # Small, polite pause to allow late JS to settle
    time.sleep(0.5)
    html_text = drv.page_source
    time.sleep(RATE_S)
    return html_text


# ---------------- LLM (Gemini via OpenAI-compatible API) ----------------
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
if not GEMINI_API_KEY:
    raise SystemExit('Set GEMINI_API_KEY env var')

client = OpenAI(
    api_key=GEMINI_API_KEY,
    base_url='https://generativelanguage.googleapis.com/v1beta/openai/',
)

SYSTEM = (
    'Extract German vehicle classifieds into STRICT JSON. '
    'Prefer null over guessing. Normalize dates to ISO (YYYY-MM or YYYY-MM-DD). '
    'Output keys exactly as the schema; do not add extra keys. '
    'If the listing is marked as unavailable / removed, set all fields to null except url and source, '
    'and include a raw_location_text like "UNAVAILABLE".'
)


# ---------------- Model ----------------
class Listing(BaseModel):
    url: str
    title: Optional[str] = None
    brand: Optional[str] = None
    model: Optional[str] = None
    variant: Optional[str] = None
    power_ps: Optional[int] = None
    fuel: Optional[str] = None
    euro_norm: Optional[str] = None
    first_registration: Optional[str] = None  # YYYY-MM
    mileage_km: Optional[int] = None
    price_eur: Optional[int] = None
    hu_tuev_until: Optional[str] = None  # YYYY-MM
    repairs_notes: Optional[str] = None
    extras: List[str] = Field(default_factory=list)
    cruise_control: Optional[bool] = None
    published_date: Optional[str] = None  # YYYY-MM-DD
    raw_location_text: Optional[str] = None
    address_for_geocoding: Optional[str] = None
    source: Optional[str] = None
    lat: Optional[float] = None
    lon: Optional[float] = None
    phone: Optional[str] = None  # NEW
    image_url: Optional[str] = None  # NEW
    status: str = 'active'  # 'active' | 'sold' | 'error'

    @field_validator('price_eur', mode='before')
    def normalize_price(cls, v):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return int(v)
        digits = re.sub(r'[^\d]', '', str(v))
        return int(digits) if digits else None

    @field_validator('mileage_km', mode='before')
    def normalize_km(cls, v):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return int(v)
        digits = re.sub(r'[^\d]', '', str(v))
        return int(digits) if digits else None

    @field_validator('first_registration', 'hu_tuev_until', 'published_date', mode='before')
    def normalize_dates(cls, v, info):
        if not v:
            return None
        s = str(v).strip().replace('HU', '').replace('TÜV', '')
        try:
            dt = dtp.parse(s, dayfirst=True, default=dtp.parse('2000-01-01'))
            if info.field_name == 'published_date':
                return dt.date().isoformat()
            return f'{dt.year:04d}-{dt.month:02d}'
        except Exception:
            return None


# ---------------- State ----------------
def load_state() -> Dict[str, Any]:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding='utf-8'))
    return {'active': {}, 'sold': {}}


def save_state(state: Dict[str, Any]) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')


def now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec='seconds')


# ---------------- Helpers ----------------
def guess_source(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc.lower()
    if 'kleinanzeigen' in host:
        return 'kleinanzeigen'
    if 'mobile.de' in host:
        return 'mobile.de'
    return host


def page_path(url: str) -> Path:
    h = hashlib.sha256(url.encode()).hexdigest()[:24]
    return PAGES_DIR / f'{h}.html'


def save_page(url: str, text: str) -> None:
    page_path(url).write_text(text, encoding='utf-8')


def load_page(url: str) -> Optional[str]:
    p = page_path(url)
    return p.read_text(encoding='utf-8') if p.exists() else None


def markdown_core(html_text: str, source: str) -> str:
    """HTML → markdown, then strip obvious recommendation/boilerplate sections."""
    # select id="viewad-product" and only extract the content from the inner html
    html = BeautifulSoup(html_text, 'html.parser')
    if source == 'kleinanzeigen':
        html = html.select_one('#viewad-product')
    elif source == 'mobile.de':
        html = html.select_one('[data-testid="vip-desktop"]')
    else:
        raise ValueError(f'Unknown source: {source}')
    if html is None:
        return 'No Product on this page'
    html_text = html.text
    m = md(html_text, heading_style='ATX')
    return m


def hash_sig(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def is_gone(html_text: str) -> bool:
    text = html_text.lower()
    phrases = [
        'anzeige existiert nicht mehr',
        'anzeige wurde gelöscht',
        'nicht mehr verfügbar',
        'dieses inserat ist nicht mehr verfügbar',
        'seite wurde nicht gefunden',
    ]
    return any(p in text for p in phrases)


def extract_first_image_url(html_text: str, source: str) -> Optional[str]:
    if source == 'kleinanzeigen':
        # "img.kleinanzeigen.de/api/v1/..."
        m = re.search(r'img\.kleinanzeigen\.de/api/v1/([^"\']+)["\']', html_text, re.I)
        if m:
            return 'https://img.kleinanzeigen.de/api/v1/' + m.group(1)
    elif source == 'mobile.de':
        html = BeautifulSoup(html_text, 'html.parser')
        img = html.select_one('[data-testid="image-0"]')
        if img:
            return img['src']
    else:
        raise ValueError(f'Unknown source: {source}')

    return None


# ---------------- LLM parsing ----------------
def llm_parse(url: str, markdown: str) -> Listing:
    system = SYSTEM
    prompt = (
        f'SOURCE_URL: {url}\n'
        'Extract these fields:\n'
        'url, title, brand, model, variant, power_ps, fuel, euro_norm, '
        'first_registration, mileage_km, price_eur, hu_tuev_until, repairs_notes, '
        'extras (list), cruise_control (bool), published_date, raw_location_text, '
        'address_for_geocoding, source, phone, image_url.\n\n'  # NEW fields
        'TEXT (markdown):\n```markdown\n' + markdown + '\n```'
    )
    comp = client.beta.chat.completions.parse(
        model='gemini-2.0-flash',
        messages=[
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': prompt},
        ],
        response_format=Listing,
        temperature=0,
    )
    item = comp.choices[0].message.parsed
    assert item is not None, 'LLM parsing failed'
    item.source = item.source or guess_source(url)
    item.url = url
    return item


# ---------------- Geocoding ----------------
@retry(wait=wait_exponential(1, 2, 8), stop=stop_after_attempt(3))
def geocode(addr: Optional[str]) -> Optional[dict]:
    if not addr:
        return None
    params = {'q': addr, 'format': 'json', 'limit': 1, 'countrycodes': COUNTRY_BIAS}
    r = S.get('https://nominatim.openstreetmap.org/search', params=params, timeout=20)
    r.raise_for_status()
    data = r.json()
    time.sleep(RATE_S)
    if not data:
        return None
    return {'lat': float(data[0]['lat']), 'lon': float(data[0]['lon'])}


# ---------------- Core ETL ----------------
def extract_or_reuse(url: str, state: Dict[str, Any]) -> Listing:
    """Fetch page; re-run LLM only if core signature changed."""
    try:
        html_text = selenium_fetch_html(url)
        save_page(url, html_text)
    except Exception as e:
        print(f'Error fetching {url}: {e}')
        prev = state['active'].get(url, {}).get('last_parsed')
        if prev:
            lp = Listing(**prev)
            lp.status = 'error'
            return lp
        return Listing(url=url, source=guess_source(url), status='error', repairs_notes=f'FETCH_ERROR: {e}')

    markdown = markdown_core(html_text, guess_source(url))

    if markdown == 'No Product on this page' or is_gone(html_text):
        prev = state['active'].get(url, {}).get('last_parsed')
        if prev:
            lp = Listing(**prev)
            lp.status = 'sold'
            return lp
        return Listing(url=url, source=guess_source(url), status='sold', raw_location_text='UNAVAILABLE')

    sig_hash = hash_sig(markdown)

    prev_meta = state['active'].get(url, {})
    prev_hash = prev_meta.get('last_sig_hash')

    if prev_hash == sig_hash and 'last_parsed' in prev_meta:
        return Listing(**prev_meta['last_parsed'])

    # signature changed (or first time) → re-run LLM
    item = llm_parse(url, markdown)

    item.image_url = extract_first_image_url(html_text, guess_source(url))

    # geocode
    geo = geocode(item.address_for_geocoding or item.raw_location_text)
    if geo:
        item.lat, item.lon = geo['lat'], geo['lon']

    # store signature + parsed in state
    state['active'].setdefault(url, {})
    state['active'][url]['last_sig_hash'] = sig_hash
    state['active'][url]['last_parsed'] = item.model_dump()
    state['active'][url]['updated_at'] = now_iso()
    state['active'][url]['created_at'] = state['active'][url].get('created_at') or now_iso()
    return item


def refresh(state: Dict[str, Any]) -> List[Listing]:
    active_urls = list(state['active'].keys())
    items: List[Listing] = []
    for url in active_urls:
        item = extract_or_reuse(url, state)
        if item.status == 'sold':
            meta = state['active'].pop(url)
            state['sold'][url] = {'moved_at': now_iso(), 'last_parsed': (meta.get('last_parsed') or item.model_dump())}
        else:
            items.append(item)
        time.sleep(RATE_S)
    items = [Listing(**v['last_parsed']) for v in state['active'].values() if 'last_parsed' in v]
    return items


# ---------------- Registry ops ----------------
def add_urls(state: Dict[str, Any], urls: List[str]) -> None:
    added = 0
    for u in urls:
        if u in state['active'] or u in state['sold']:
            print(f'URL {u} already in state')
            continue
        state['active'][u] = {'created_at': now_iso()}
        added += 1
    save_state(state)
    print(f'Added {added} URL(s).')


def remove_url(state: Dict[str, Any], url: str) -> None:
    removed = False
    if url in state['active']:
        state['active'].pop(url)
        removed = True
    if url in state['sold']:
        state['sold'].pop(url)
        removed = True
    save_state(state)
    print('Removed.' if removed else 'URL not found.')


def list_urls(state: Dict[str, Any]) -> None:
    print('Active:')
    for u, meta in state['active'].items():
        print('  -', u, meta.get('updated_at', ''))
    print('Sold:')
    for u, meta in state['sold'].items():
        print('  -', u, meta.get('moved_at', ''))


# ---------------- Outputs ----------------
def write_outputs(state: Dict[str, Any]) -> None:
    active_items = [Listing(**v['last_parsed']) for v in state['active'].values() if 'last_parsed' in v]
    sold_items = []
    for v in state['sold'].values():
        try:
            sold_items.append(Listing(**v['last_parsed'], status='sold'))
        except Exception:
            pass

    # JSON (active only)
    DATA_JSON.write_text(
        json.dumps([i.model_dump() for i in active_items], ensure_ascii=False, indent=2), encoding='utf-8'
    )

    # CSVs
    fields = list(Listing.model_fields.keys())
    with DATA_CSV.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for it in active_items:
            w.writerow(it.model_dump())

    with SOLD_CSV.open('w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for it in sold_items:
            w.writerow(it.model_dump())

    # Map: active (blue) + sold (red)
    pts_active = [i for i in active_items if i.lat and i.lon]
    pts_sold = [i for i in sold_items if i.lat and i.lon]
    if pts_active or pts_sold:
        all_pts = pts_active + pts_sold
        lats = [p.lat for p in all_pts if p.lat is not None]
        lons = [p.lon for p in all_pts if p.lon is not None]
        m = folium.Map(
            location=[sum(lats) / len(lats), sum(lons) / len(lons)],
            zoom_start=6,
        )

        def add_group(points, name, color):
            fg = folium.FeatureGroup(name=name)
            for it in points:
                # --- Build Google Maps link (dir if coords, else search) ---
                addr_text = (it.address_for_geocoding or it.raw_location_text or '').strip()
                if it.lat is not None and it.lon is not None:
                    gmaps_url = f'https://www.google.com/maps/dir/?api=1&destination={it.lat},{it.lon}'
                elif addr_text:
                    gmaps_url = 'https://www.google.com/maps/search/?api=1&query=' + urllib.parse.quote_plus(addr_text)
                else:
                    gmaps_url = None
                loc_html = (
                    f"<a href='{gmaps_url}' target='_blank' rel='noopener'>{html.escape(addr_text)}</a>"
                    if gmaps_url and addr_text
                    else html.escape(addr_text)
                )
                img_html = (
                    f"<img src='{html.escape(it.image_url)}' style='width:240px;max-height:160px;object-fit:cover;display:block;margin-top:6px;'/>"
                    if it.image_url
                    else ''
                )
                phone_html = (
                    f"<div><b>Telefon:</b> <a href='tel:{html.escape(it.phone)}'>{html.escape(it.phone)}</a></div>"
                    if it.phone
                    else ''
                )
                popup = f"""
                <div style='font-size:14px'>
                  <b>{html.escape(it.title or it.model or 'Listing')}</b><br/>
                  {loc_html}<br/>
                  <b>Preis:</b> {it.price_eur or '–'} € &nbsp; <b>KM:</b> {it.mileage_km or '–'} &nbsp; <b>PS:</b> {it.power_ps or '–'}<br/>
                  <b>HU/TÜV:</b> {it.hu_tuev_until or '–'} &nbsp; <b>EZ:</b> {it.first_registration or '–'}<br/>
                  <b>Tempomat:</b> {('Ja' if it.cruise_control else 'Nein') if it.cruise_control is not None else '–'}
                  {phone_html}
                  <div><a href="{html.escape(it.url)}" target="_blank" rel="noopener">Zur Anzeige</a></div>
                  {img_html}
                </div>
                """
                folium.Marker(
                    [it.lat, it.lon],
                    tooltip=it.title or it.model or 'Listing',
                    popup=folium.Popup(popup, max_width=360),
                    icon=folium.Icon(color=color, icon='info-sign'),
                ).add_to(fg)
            fg.add_to(m)

        if pts_active:
            add_group(pts_active, 'Aktiv', 'blue')
        if pts_sold:
            add_group(pts_sold, 'Verkauft/Offline', 'red')
        try:
            from folium import LayerControl

            LayerControl().add_to(m)
        except Exception:
            pass

        m.fit_bounds([[p.lat, p.lon] for p in all_pts if p.lat is not None and p.lon is not None], padding=(20, 20))
        m.save(str(MAP_PATH))


# ---------------- CLI ----------------
def main():
    state = load_state()
    parser = argparse.ArgumentParser(description='Stateful classifieds ETL (Gemini + markdownify + geocode)')
    sub = parser.add_subparsers(dest='cmd')

    sub_add = sub.add_parser('add', help='Add URL(s) to registry')
    sub_add.add_argument('urls', nargs='+', help='Listing URLs')

    sub_remove = sub.add_parser('remove', help='Remove a URL from registry (active or sold)')
    sub_remove.add_argument('url')

    sub_list = sub.add_parser('list', help='List URLs and status')

    sub_refresh = sub.add_parser('refresh', help='Fetch & update all active URLs')

    args = parser.parse_args()

    if args.cmd == 'add':
        add_urls(state, args.urls)
        for u in args.urls:
            state['active'].setdefault(u, {'created_at': now_iso()})
        for u in args.urls:
            _ = extract_or_reuse(u, state)
            time.sleep(RATE_S)
        save_state(state)
        write_outputs(state)
        print('Added & refreshed new URLs.')
        return

    if args.cmd == 'remove':
        remove_url(state, args.url)
        write_outputs(state)
        return

    if args.cmd == 'list':
        list_urls(state)
        return

    # default or 'refresh'
    if args.cmd in (None, 'refresh'):
        items = refresh(state)
        save_state(state)
        write_outputs(state)
        print(f'Refreshed {len(items)} active listing(s).')
        return


if __name__ == '__main__':
    main()
