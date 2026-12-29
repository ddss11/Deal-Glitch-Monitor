#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Мониторинг глитчей и сильных дилов для 34771 (St. Cloud / Lake Nona, FL).

Запускается по расписанию (около 9:00 и 21:00 America/New_York), смотрит посты
за последние 12 часов, отбирает два потока (перепродажа и для дома) и пишет
отчёт только если что-то прошло фильтр. Ничего не покупает и никому не пишет.

Зависимостей нет, только стандартная библиотека Python 3.
"""

import hashlib
import html
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("America/New_York")
except Exception:  # на всякий случай, если в системе нет tzdata
    TZ = timezone(timedelta(hours=-5))

# --------------------------------------------------------------------------
# Настройки
# --------------------------------------------------------------------------

ZIP = "34771"
LAT, LON = 28.2586, -81.2861  # St. Cloud, FL (центр ZIP 34771)

WINDOW_HOURS = 3           # смотрим посты за последние ~3 часа (проверка каждые 2 часа)
RESALE_MIN_PCT = 35.0      # минимальная скидка для перепродажи
HOME_MIN_PCT = 40.0        # минимальная скидка для дома/себя
APPAREL_MIN_PCT = 60.0     # минимальная скидка для одежды (отдельный блок)
RESALE_MIN_PROFIT = 50.0   # ожидаемая чистая прибыль, $
HOME_MIN_SAVING = 30.0     # минимальная экономия для дома/себя, $
FREE_MAX_PRICE = 5.0       # бесплатное / почти бесплатное

EBAY_FEE = 0.13            # комиссия eBay
RESALE_RATIO = 0.75        # консервативная оценка перепродажи от обычной цены
LOCAL_RATIO = 0.92         # локальная продажа (Facebook, без комиссии)
TAX_RATE = 0.075           # налог с продаж во Флориде, округление

MAX_RESALE = 5
MAX_HOME = 3
MAX_CLOTHES = 3

STORE_RADIUS_M = 24140     # 15 миль
STORES_TTL_DAYS = 30
SEEN_TTL_DAYS = 30
PRICE_DROP_REPEAT = 0.95   # повторно присылаем, только если цена упала > 5%

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "state", "state.json")
REPORT_DIR = os.path.join(BASE_DIR, "reports")

# Города рядом с 34771 — запасной вариант, если карта магазинов недоступна
FALLBACK_CITIES = [
    "kissimmee", "st. cloud", "st cloud", "saint cloud", "harmony", "narcoossee",
    "lake nona", "orlando", "buenaventura lakes", "poinciana", "davenport",
    "celebration", "saint cloud", "kenansville", "holopaw",
]

# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

UA = "Mozilla/5.0 (compatible; DealGlitchMonitor/1.0)"


def http_get(url, timeout=30, retries=2, headers=None):
    last = None
    for attempt in range(retries + 1):
        try:
            hdrs = {
                "User-Agent": UA,
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "identity",
            }
            if headers:
                hdrs.update(headers)
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as exc:  # сеть, 403, таймаут — просто пробуем ещё
            last = exc
            time.sleep(2 + attempt * 3)
    print(f"[warn] не удалось получить {url}: {last}", flush=True)
    return None


def http_post_form(url, data, timeout=40):
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"User-Agent": UA, "Content-Type": "application/x-www-form-urlencoded"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def http_post_json(url, payload, headers=None, timeout=40):
    body = json.dumps(payload).encode("utf-8")
    hdrs = {"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/vnd.github+json"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# --------------------------------------------------------------------------
# Разбор текста, цен и времени
# --------------------------------------------------------------------------

MONEY_RE = re.compile(r"(?<![\d.])\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)")


def strip_html(text):
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", text or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_dt(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def to_num(value):
    try:
        return float(str(value).replace(",", "").replace("$", "").strip())
    except Exception:
        return None


def money_all(text):
    return [float(x.replace(",", "")) for x in MONEY_RE.findall(text or "")]


def extract_prices(title, text):
    """Возвращает (цена, обычная цена, скидка в %). Чего нет — None."""
    low = f"{title}. {text}".lower()
    price = orig = pct = saving = None
    double_hint = bool(re.search(r"you'?d\s+pay\s+(?:double|triple)", low))

    def first(pattern):
        match = re.search(pattern, low)
        return match.group(1) if match else None

    val = first(r"discount\s+price[:\s]+\$?\s*([\d.,]+)")
    if val:
        price = to_num(val)
    val = first(r"original\s+price[:\s]+\$?\s*([\d.,]+)")
    if val:
        orig = to_num(val)
    val = first(r"current\s+price[:\s]*\$?\s*([\d.,]+)")
    if val and price is None:
        price = to_num(val)
    val = first(r"list\s+price[:\s]*\$?\s*([\d.,]+)")
    if val and orig is None:
        orig = to_num(val)
    if orig is None:
        val = first(
            r"(?:was|down\s+from|regular(?:ly)?(?:\s+price)?|reg\.?(?:\s+price)?|msrp|original(?:ly)?)"
            r"[:\s]*\$\s*([\d,]+(?:\.\d+)?)"
        )
        if val:
            orig = to_num(val)
    if orig is None:
        val = first(r"most\s+merchants\s+charge(?:\s+at\s+least)?[:\s]*\$\s*([\d,]+(?:\.\d+)?)")
        if val:
            orig = to_num(val)
    for pattern in (
        r"that'?s\s+a\s+\$([\d,.]+)\s+savings",
        r"\$([\d,.]+)\s+savings",
        r"save\s+\$([\d,.]+)",
        r"\$([\d,.]+)\s+off",
    ):
        val = first(pattern)
        if val:
            saving = to_num(val)
            break
    val = first(r"(\d{1,2})(?:\.\d+)?%\s*off")
    if val:
        pct = float(val)

    if price is None:
        title_prices = money_all(title)
        if title_prices:
            price = title_prices[-1]
    if price is None:
        for pattern in (
            r"(?:for|at|=)\s*\$\s?([\d,.]+)",
            r"\$\s?([\d,.]+)\s*with\s+(?:promo\s+)?coupon",
            r"drops?\s+to\s+\$\s?([\d,.]+)",
            r"priced?\s+at\s+\$\s?([\d,.]+)",
        ):
            val = first(pattern)
            if val:
                price = to_num(val)
                break

    if orig is None and saving and price is not None:
        orig = price + saving
    if orig is None and double_hint and price:
        orig = price * 2
    if orig is None and pct and price and 0 < pct < 100:
        orig = price / (1 - pct / 100.0)
    if orig is not None and price is not None:
        if orig <= price * 1.02:
            orig = None
        elif pct is None:
            pct = (orig - price) / orig * 100.0
    return price, orig, pct


def find_promo_code(text):
    for pattern in (
        r"(?:promo\s+code|coupon\s+code|code)\s*[:\"]?\s*\*?\s*\"?([A-Z0-9]{4,15})\b",
        r"\b([A-Z0-9]{5,12})\b\s*(?:at\s+checkout|code)",
    ):
        match = re.search(pattern, text or "")
        if match:
            code = match.group(1)
            if not code.isdigit() and code.upper() not in {"AMAZON", "CHECKOUT", "COUPON", "SHIPPING"}:
                return code.upper()
    return None


# --------------------------------------------------------------------------
# Классификация
# --------------------------------------------------------------------------

GLITCH_RE = re.compile(
    r"\bglitch|price\s*error|pricing\s*(?:error|mistake)|\bpenny\b|\b1\s*cent\b|\$0\.01\b|"
    r"free\s+after|free\s+with|freebie|stack(?:ing|ed)?\s+coupon|bogo\s+free",
    re.I,
)
PENNY_RE = re.compile(r"\bpenny\b|\b1\s*cent\b|\$0\.01", re.I)
STORE_RE = re.compile(r"in[- ]store|ymmv|clearance|store\s+pickup|pickup\s+only|select\s+stores", re.I)
FREE_RE = re.compile(r"\bfree\b(?!\s+s(?:&h|hipping|hip|/h))", re.I)

RESALE_KW = [
    "apple", "iphone", "ipad", "macbook", "imac", "airpods", "airtag", "apple watch", "watch ultra",
    "samsung", "galaxy", "pixel", "surface", "laptop", "chromebook", "monitor", "4k", "oled", "qled",
    "ps5", "playstation", "xbox", "nintendo", "switch", "console", "controller", "gaming", "steam deck",
    "camera", "lens", "canon", "nikon", "sony", "fujifilm", "gopro", "dji", "drone", "gimbal",
    "gpu", "rtx", "radeon", "ryzen", "intel", "ssd", "nvme", "ddr5", "hard drive", "router", "mesh",
    "modem", "dewalt", "milwaukee", "makita", "bosch", "fluke", "klein", "dyson", "shark", "roomba",
    "ninja", "instant pot", "air fryer", "espresso", "breville", "kitchenaid", "headphones", "earbuds",
    "bose", "sonos", "jbl", "sennheiser", "speaker", "soundbar", "projector", "tablet", "fire tv",
    "roku", "chromecast", "garmin", "fitbit", "vacuum", "generator", "pressure washer", "welder",
    "drill", "impact driver", "impact wrench", "tool kit", "table saw", "miter saw", "leaf blower",
    "tire", "tv ", "  tv", "television", "smartwatch", "laptop", "computer", "printer",
]

APPAREL_KW = [
    "shirt", "tee ", "t-shirt", "pants", "hoodie", "boots", "shoes", "sneakers", "dress", "jacket",
    "jeans", "socks", "apparel", "clothing", "women's", "men's", "hat", "backpack", "handbag", "bag",
    "sweater", "polo", "shorts", "leggings", "sandals", "slippers", "underwear", "swimsuit",
]

FOOD_KW = [
    "chocolate", "snack", "candy", "cookies", "cereal", "soda", "juice", "coffee pod", "k-cup",
    "protein", "pasta", "sauce", "olive oil", "tea", "pop-tarts", "fruit", "chips", "granola",
    "peanut butter", "ice cream", "sausage", "bacon", "cheese", "water bottle?pack", "food",
]

HOME_KW = [
    "kitchen", "cookware", "pan", "pot ", "furniture", "chair", "desk", "mattress", "bedding",
    "sheet", "towel", "lamp", "light", "led", "vacuum", "robot", "grill", "smoker", "air fryer",
    "instant pot", "coffee", "espresso", "blender", "mixer", "toaster", "microwave", "refrigerator",
    "dishwasher", "washer", "dryer", "tv", "monitor", "soundbar", "speaker", "headphones", "earbuds",
    "smart", "ring", "nest", "eufy", "camera", "doorbell", "lock", "thermostat", "router", "wifi",
    "mesh", "charger", "power bank", "drill", "tool", "saw", "ladder", "hose", "pressure washer",
    "shed", "storage", "shelving", "sofa", "ottoman", "rug", "dyson", "shark", "nike", "adidas",
    "puma", "new balance", "under armour", "columbia", "skechers", "asics", "brooks", "saucony",
    "treadmill", "bike", "yoga", "dumbbell", "kettlebell", "tent", "cooler", "camping", "car ",
    "dashcam", "tire inflator", "jump starter", "wiper", "seat cover", "car seat", "hitch",
    "generator", "fan", "heater", "air purifier", "humidifier", "dehumidifier", "mattress",
    "curtain", "blinds", "paint", "patio", "garden", "lawn", "mulch", "hammock", "grill",
]

RETAILERS = [
    ("The Home Depot", r"home\s*depot"),
    ("Walmart", r"\bwalmart\b"),
    ("Lowe's", r"\blowe'?s\b"),
    ("Target", r"\btarget\b"),
    ("Best Buy", r"best\s*buy"),
    ("Amazon", r"\bamazon\b"),
    ("eBay", r"\bebay\b"),
    ("Woot", r"\bwoot\b"),
    ("Newegg", r"newegg"),
    ("Costco", r"costco"),
    ("Sam's Club", r"sam'?s\s*club"),
    ("Staples", r"staples"),
    ("Office Depot", r"office\s*depot"),
    ("Dick's", r"dick'?s\s*sporting"),
    ("Zappos", r"zappos"),
    ("Kohl's", r"kohl'?s"),
    ("Micro Center", r"micro\s*center"),
    ("B&H", r"\bb&h\b"),
    ("GameStop", r"gamestop"),
    ("AliExpress", r"aliexpress"),
]

STORE_CHAINS = ["The Home Depot", "Walmart", "Lowe's", "Target"]


def guess_retailer(text):
    low = (text or "").lower()
    for name, pattern in RETAILERS:
        if re.search(pattern, low):
            return name
    return ""


def clean_title(title):
    title = strip_html(title)
    title = re.sub(r"\s*\+\s*free\s*(?:s&h|s/h|shipping|ship|s&amp;h).*$", "", title, flags=re.I)
    title = re.sub(r"\s*\+\s*free\s+shipping.*$", "", title, flags=re.I)
    return title.strip(" -–|")


# --------------------------------------------------------------------------
# Источники
# --------------------------------------------------------------------------

def parse_rss_items(xml_text):
    """RSS 2.0 -> список dict(title, link, text, published, extra)."""
    out = []
    if not xml_text:
        return out
    try:
        root = ET.fromstring(xml_text.encode("utf-8", "replace"))
    except Exception as exc:
        print(f"[warn] RSS не разобрался: {exc}", flush=True)
        return out
    for item in root.findall(".//item"):
        title = item.findtext("title") or ""
        link = item.findtext("link") or ""
        desc = item.findtext("description") or ""
        content = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or ""
        pub = parse_dt(item.findtext("pubDate"))
        extra = {}
        dn = "{https://www.dealnews.com/ns/rss/1.1.htm}"
        if item.find(dn + "retailer") is not None:
            extra["retailer"] = (item.findtext(dn + "retailer") or "").strip()
        if item.find(dn + "category") is not None:
            extra["category"] = (item.findtext(dn + "category") or "").strip()
        if item.find(dn + "expires") is not None:
            extra["expires"] = parse_dt(item.findtext(dn + "expires"))
        if item.find(dn + "price") is not None:
            extra["price"] = to_num(item.findtext(dn + "price"))
        if "retailer" not in extra and item.find("vendorname") is not None:
            extra["retailer"] = (item.findtext("vendorname") or "").strip()
        if "category" not in extra and item.find("category") is not None:
            extra["category"] = (item.findtext("category") or "").strip()
        out.append(
            {
                "title": strip_html(title),
                "link": link.strip(),
                "text": strip_html(desc + " " + content),
                "published": pub,
                "extra": extra,
            }
        )
    return out


def parse_atom_items(xml_text):
    """Atom (Reddit RSS) -> тот же формат."""
    out = []
    if not xml_text:
        return out
    try:
        root = ET.fromstring(xml_text.encode("utf-8", "replace"))
    except Exception:
        return out
    ns = "{http://www.w3.org/2005/Atom}"
    for entry in root.findall(f".//{ns}entry"):
        title = entry.findtext(f"{ns}title") or ""
        content = entry.findtext(f"{ns}content") or ""
        link = ""
        node = entry.find(f"{ns}link")
        if node is not None:
            link = node.get("href") or ""
        pub = parse_dt(entry.findtext(f"{ns}updated") or entry.findtext(f"{ns}published"))
        out.append(
            {
                "title": strip_html(title),
                "link": link.strip(),
                "text": strip_html(content),
                "published": pub,
                "extra": {},
            }
        )
    return out


def fetch_slickdeals():
    url = "https://slickdeals.net/newsearch.php?mode=frontpage&searcharea=deals&searchin=first&rss=1"
    return parse_rss_items(http_get(url))


def fetch_dealnews():
    url = "https://www.dealnews.com/?rss=1&sort=time"
    return parse_rss_items(http_get(url))


def fetch_reddit(sub):
    for url in (
        f"https://www.reddit.com/r/{sub}/new/.rss",
        f"https://www.reddit.com/r/{sub}/.rss",
        f"https://old.reddit.com/r/{sub}/new/.rss",
    ):
        xml_text = http_get(url, retries=0)
        if xml_text and "<entry" in xml_text:
            items = parse_atom_items(xml_text)
            if items:
                return items
    return []


def fetch_kcl():
    xml_text = http_get("https://thekrazycouponlady.com/feed", retries=1)
    if xml_text and "<rss" in xml_text.lower():
        return parse_rss_items(xml_text)
    return []


def fetch_techbargains():
    """TechBargains: RSS 0.91, в заголовке — цена и магазин в теге vendorname."""
    xml_text = http_get("https://www.techbargains.com/rss.xml", retries=1)
    return parse_rss_items(xml_text)


def fetch_dealsfinders():
    """Deals Finders: обычный WordPress RSS, цены и «Reg $X» прямо в заголовке."""
    xml_text = http_get("https://dealsfinders.com/feed/", retries=1)
    return parse_rss_items(xml_text)


def fetch_clearancefinds():
    """ClearanceFinds: открытый JSON API (Lowe's clearance: цена, старая цена, магазины)."""
    text = http_get(
        "https://api.clearancefinds.com/api/deals/filter?limit=60&sortBy=recently_updated",
        timeout=60,
        retries=1,
    )
    if not text:
        return []
    try:
        data = json.loads(text)
    except Exception as exc:
        print(f"[warn] clearancefinds json: {exc}", flush=True)
        return []
    out = []
    for deal in data.get("deals") or []:
        if deal.get("isPremiumOnly"):
            continue
        title = strip_html(deal.get("title") or "")
        url = deal.get("affiliateLink") or ""
        if not title or not url:
            continue
        category = deal.get("category") if isinstance(deal.get("category"), dict) else {}
        platform = deal.get("platformType") if isinstance(deal.get("platformType"), dict) else {}
        summary = deal.get("locationSummary") if isinstance(deal.get("locationSummary"), dict) else {}
        note = " ".join(x for x in [category.get("name") or "", summary.get("availabilityLabel") or ""] if x)
        out.append(
            {
                "title": title,
                "link": url,
                "text": f"{strip_html(deal.get('description') or '')} {note}".strip(),
                "published": parse_dt(deal.get("updatedAt") or deal.get("createdAt")),
                "extra": {
                    "price": to_num(deal.get("discountedPrice")),
                    "orig": to_num(deal.get("originalPrice")),
                    "retailer": platform.get("name") or "Lowe's",
                    "category": category.get("name") or "",
                },
            }
        )
    return out


def fetch_hiddenclearances():
    """Hidden Clearances: открытый JSON API; нужен заголовок X-Anon-Id со случайным UUID."""
    headers = {
        "X-Anon-Id": str(uuid.uuid4()),
        "Origin": "https://www.hiddenclearances.com",
        "Referer": "https://www.hiddenclearances.com/",
    }
    text = http_get(
        "https://api.hiddenclearances.com/api/v2/feed/for-you/guest?limit=50&posts=true",
        timeout=60,
        retries=1,
        headers=headers,
    )
    if not text:
        return []
    try:
        data = json.loads(text)
    except Exception as exc:
        print(f"[warn] hiddenclearances json: {exc}", flush=True)
        return []
    out = []
    for item in (data.get("data") or {}).get("items") or []:
        if item.get("isExpired") or item.get("locked") or item.get("premium"):
            continue
        title = strip_html(item.get("title") or item.get("headline") or "")
        slug = item.get("slug") or ""
        if not title or not slug:
            continue
        body = strip_html(item.get("body") or "")
        retailer = str(item.get("retailer") or "").replace("_", " ").title()
        if retailer.lower() in ("", "other", "mavelylife"):
            retailer = guess_retailer(f"{title} {body}")
        out.append(
            {
                "title": title,
                "link": f"https://www.hiddenclearances.com/deals/{slug}",
                "text": body,
                "published": parse_dt(item.get("createdAt")),
                "extra": {
                    "price": to_num(item.get("price")),
                    "orig": to_num(item.get("originalPrice")),
                    "retailer": retailer,
                    "category": ", ".join(t.get("label") or "" for t in (item.get("tags") or [])),
                },
            }
        )
    return out


def fetch_highdealradar():
    """HighDealRadar: открытый JSON /api/deals с oldPrice/currentPrice/discount."""
    text = http_get("https://highdealradar.bot.nu/api/deals", timeout=90, retries=1)
    if not text:
        return []
    try:
        data = json.loads(text)
    except Exception as exc:
        print(f"[warn] highdealradar json: {exc}", flush=True)
        return []
    out = []
    for deal in data if isinstance(data, list) else []:
        if (deal.get("status") or "ACTIVE").upper() != "ACTIVE":
            continue
        url = deal.get("productUrl") or ""
        title = strip_html(deal.get("title") or "")
        if not url or not title:
            continue
        pub = parse_dt(deal.get("updatedAt") or deal.get("createdAt"))
        out.append(
            {
                "title": title,
                "link": url,
                "text": strip_html(deal.get("description") or ""),
                "published": pub,
                "extra": {
                    "price": to_num(deal.get("currentPrice")),
                    "orig": to_num(deal.get("oldPrice")),
                    "retailer": ((deal.get("store") or {}).get("name") or "").strip(),
                    "category": ((deal.get("category") or {}).get("name") or "").strip(),
                },
            }
        )
    return out


X_ACCOUNTS = [
    "glitchaddicts", "glitchtoriches", "PriceErrors",
    "spieltimes", "dropperdeals", "hiddenclearance",
]


def fetch_x():
    """X (Twitter) через Apify: нужен секрет APIFY_TOKEN, без него источник молча пропускается."""
    token = os.environ.get("APIFY_TOKEN")
    if not token:
        return []
    payload = {"twitterHandles": X_ACCOUNTS, "maxItems": 20, "sort": "Latest"}
    try:
        text = http_post_json(
            f"https://api.apify.com/v2/acts/apify~twitter-scraper/run-sync-get-dataset-items?token={token}",
            payload,
            timeout=280,
        )
        data = json.loads(text)
    except Exception as exc:
        print(f"[warn] X (apify): {exc}", flush=True)
        return []
    out = []
    for tw in data if isinstance(data, list) else []:
        body = (tw.get("text") or tw.get("fullText") or "").strip()
        url = tw.get("twitterUrl") or tw.get("url") or ""
        pub = parse_dt(tw.get("createdAt") or tw.get("created_at"))
        if not body or not url or pub is None:
            continue
        out.append(
            {
                "title": body[:140],
                "link": url,
                "text": body,
                "published": pub,
                "extra": {"retailer": guess_retailer(body)},
            }
        )
    return out


def write_summary(text):
    """Пишет строку в сводку запуска GitHub Actions (видно на странице run)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text.rstrip() + "\n")
    except Exception:
        pass


def collect_raw():
    raw = []
    for source, fetcher in (
        ("Slickdeals", fetch_slickdeals),
        ("DealNews", fetch_dealnews),
        ("Reddit r/deals", lambda: fetch_reddit("deals")),
        ("Reddit r/Frugal", lambda: fetch_reddit("Frugal")),
        ("Krazy Coupon Lady", fetch_kcl),
        ("TechBargains", fetch_techbargains),
        ("Deals Finders", fetch_dealsfinders),
        ("HighDealRadar", fetch_highdealradar),
        ("ClearanceFinds", fetch_clearancefinds),
        ("Hidden Clearances", fetch_hiddenclearances),
        ("X (Twitter)", fetch_x),
    ):
        try:
            got = fetcher()
        except Exception as exc:
            print(f"[warn] источник {source} упал: {exc}", flush=True)
            got = []
        print(f"[info] {source}: {len(got)} постов", flush=True)
        write_summary(f"- {source}: {len(got)} постов")
        for row in got:
            row["source"] = source
            raw.append(row)
    return raw


# --------------------------------------------------------------------------
# Магазины рядом с ZIP (OpenStreetMap / Overpass)
# --------------------------------------------------------------------------

def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def overpass_stores():
    query = f"""[out:json][timeout:25];
(
  nwr["brand"~"Home Depot|Walmart|Lowe's|Target",i](around:{STORE_RADIUS_M},{LAT},{LON});
  nwr["name"~"Home Depot|Walmart|Lowe's|Target",i](around:{STORE_RADIUS_M},{LAT},{LON});
);
out center tags;"""
    for endpoint in (
        "https://overpass-api.de/api/interpreter",
        "https://overpass.kumi.systems/api/interpreter",
    ):
        try:
            text = http_post_form(endpoint, {"data": query})
            data = json.loads(text)
            break
        except Exception as exc:
            print(f"[warn] overpass {endpoint}: {exc}", flush=True)
            data = None
    if not data:
        return []
    stores = []
    seen = set()
    for el in data.get("elements", []):
        tags = el.get("tags") or {}
        label = f"{tags.get('brand', '')} {tags.get('name', '')} {tags.get('operator', '')}"
        chain = ""
        for candidate in STORE_CHAINS:
            key = candidate.lower().replace("the ", "").replace("'", "")
            if key in label.lower().replace("'", ""):
                chain = candidate
                break
        if not chain:
            continue
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if lat is None or lon is None:
            continue
        dist = haversine_m(LAT, LON, float(lat), float(lon))
        if dist > STORE_RADIUS_M:
            continue
        city = tags.get("addr:city") or ""
        dedupe = (chain, round(float(lat), 3), round(float(lon), 3))
        if dedupe in seen:
            continue
        seen.add(dedupe)
        stores.append(
            {
                "chain": chain,
                "name": tags.get("name") or chain,
                "city": city,
                "address": " ".join(
                    x for x in [tags.get("addr:housenumber"), tags.get("addr:street")] if x
                ),
                "distance_mi": round(dist / 1609.34, 1),
            }
        )
    stores.sort(key=lambda s: s["distance_mi"])
    return stores


def get_stores(state):
    cached = state.get("stores") or {}
    fetched = parse_dt(cached.get("fetched"))
    fresh = fetched and (datetime.now(timezone.utc) - fetched).days < STORES_TTL_DAYS
    if fresh and cached.get("list"):
        return cached["list"]
    stores = overpass_stores()
    if stores:
        state["stores"] = {"fetched": datetime.now(timezone.utc).isoformat(), "list": stores}
        return stores
    return cached.get("list") or []


def store_mention(text, stores):
    """Ищет в тексте город рядом с 34771 или уже известный магазин."""
    low = (text or "").lower()
    for store in stores:
        city = (store.get("city") or "").lower()
        if city and city in low:
            return store
    for city in FALLBACK_CITIES:
        if city in low:
            for store in stores:
                if (store.get("city") or "").lower() == city:
                    return store
            return {"chain": "", "name": "", "city": city.title(), "distance_mi": None}
    return None


def store_line(chain, stores, mention):
    nearby = [s for s in stores if (not chain or s["chain"] == chain)]
    parts = []
    if mention and mention.get("distance_mi") is not None:
        label = f"{mention['chain'] or chain} — {mention['city'] or 'рядом'}"
        parts.append(f"{label} (~{mention['distance_mi']} миль)")
    elif nearby:
        best = nearby[:2]
        parts.append(
            "; ".join(f"{s['chain']} {s['city'] or ''} (~{s['distance_mi']} миль)".strip() for s in best)
        )
    if not parts:
        return "Наличие рядом (34771): не проверено"
    return f"Наличие рядом (34771): {parts[0]} · остаток не проверен"


# --------------------------------------------------------------------------
# Оценка и отбор
# --------------------------------------------------------------------------

def looks_like(text, keywords):
    low = (text or "").lower()
    return any(k in low for k in keywords)


def evaluate(row, stores, now):
    title = clean_title(row.get("title") or "")
    text = row.get("text") or ""
    blob = f"{title} {text}"
    extra = row.get("extra") or {}
    published = row.get("published")

    if not title or not row.get("link"):
        return None
    if published is None or published > now + timedelta(hours=1):
        return None
    if now - published > timedelta(hours=WINDOW_HOURS):
        return None
    if extra.get("expires") and extra["expires"] < now:
        return None  # истёкший дил

    price, orig, pct = extract_prices(title, text)
    if price is None and extra.get("price"):
        price = extra["price"]
    if orig is None and extra.get("orig"):
        orig = extra["orig"]
    if price is None:
        return None  # без цены — engagement-bait или не дил
    if orig and price and pct is None and orig > price:
        pct = (orig - price) / orig * 100.0

    flags = set()
    if GLITCH_RE.search(blob):
        flags.add("glitch")
    if PENNY_RE.search(blob):
        flags.add("penny")
    if STORE_RE.search(blob):
        flags.add("store")
    if price <= FREE_MAX_PRICE or FREE_RE.search(title):
        flags.add("free")

    retailer = extra.get("retailer") or guess_retailer(blob)
    bypass = bool(flags & {"glitch", "penny", "free"})
    category = extra.get("category") or ""
    cat_blob = f"{category} {title} {text}".lower()
    is_apparel = looks_like(cat_blob, APPAREL_KW)
    is_food = looks_like(cat_blob, FOOD_KW)
    is_resale_cat = looks_like(cat_blob, RESALE_KW) and not is_apparel and not is_food
    is_home_cat = looks_like(cat_blob, HOME_KW)

    return {
        "source": row.get("source") or "",
        "title": title,
        "url": row.get("link"),
        "text": text,
        "published": published,
        "price": price,
        "orig": orig,
        "pct": round(pct, 0) if pct else None,
        "flags": flags,
        "bypass": bypass,
        "retailer": retailer,
        "category": category,
        "is_apparel": is_apparel,
        "is_food": is_food,
        "is_resale_cat": is_resale_cat,
        "is_home_cat": is_home_cat,
        "promo": find_promo_code(blob),
        "chain": next((c for c in STORE_CHAINS if retailer == c), ""),
    }


def resale_math(price, orig):
    resale = orig * RESALE_RATIO
    profit = resale * (1 - EBAY_FEE) - price * (1 + TAX_RATE)
    local = resale * LOCAL_RATIO - price * (1 + TAX_RATE)
    return resale, profit, local


SKIP_WORDS = {
    "the", "and", "with", "for", "from", "free", "new", "sale", "deal", "deals", "off", "at", "in",
    "on", "to", "of", "w", "only", "was", "now", "reg", "regular", "price", "shipping", "ship",
    "amazon", "walmart", "lowes", "lowe's", "target", "costco", "ebay", "woot", "best", "buy",
    "homedepot", "depot", "staples", "newegg", "sam's", "club", "select", "stores", "store",
}


def _title_tokens(title):
    text = re.sub(r"\$\s?[\d,.]+", " ", (title or "").lower())
    return {w for w in re.findall(r"[a-z0-9]+", text) if len(w) > 1 and w not in SKIP_WORDS}


def norm_key(title):
    words = sorted(_title_tokens(title))
    return hashlib.sha1(" ".join(words[:12]).encode("utf-8")).hexdigest()[:16]


def similar_titles(a, b):
    """Считаем один товар одним дилом, даже если источники назвали его по-разному."""
    ta, tb = _title_tokens(a), _title_tokens(b)
    if not ta or not tb:
        return False
    common = len(ta & tb)
    return common >= 5 and common / min(len(ta), len(tb)) >= 0.8


def _close_price(a, b):
    return abs(a - b) <= max(5.0, 0.15 * max(a, b))


def is_duplicate(item, selected, seen):
    price = item["price"] or 0.0
    for other in selected:
        if similar_titles(item["title"], other["title"]) and _close_price(price, other["price"] or 0.0):
            return True
    for record in seen.values():
        old_price = record.get("price")
        if old_price is None:
            continue
        old_price = float(old_price)
        # уже присылали этот товар; повторяем, только если цена заметно упала
        if price >= old_price * PRICE_DROP_REPEAT and similar_titles(item["title"], record.get("title") or ""):
            return True
    return False


def select(items, stores, state, now):
    seen = state.get("seen") or {}
    resale, home, clothes = [], [], []
    selected = []
    used_keys = set()
    for item in items:
        key = norm_key(item["title"])
        if key in used_keys:
            continue
        record = seen.get(key)
        if record:
            old = record.get("price")
            first = parse_dt(record.get("first"))
            if old is not None and item["price"] >= old * PRICE_DROP_REPEAT:
                continue  # уже присылали по той же или почти той же цене
            if first and (now - first).days > SEEN_TTL_DAYS:
                pass  # старое, можно прислать снова
        item["key"] = key

        # магазинные и пенни-дилы: нужна привязка к магазину рядом
        store_mention_ = None
        if item["flags"] & {"penny", "store"} and item["chain"]:
            store_mention_ = store_mention(item["title"] + " " + item["text"], stores)
            if "penny" in item["flags"] and not store_mention_:
                continue  # penny без магазина рядом не присылаем
        item["store_mention"] = store_mention_

        if is_duplicate(item, selected, seen):
            continue

        if item["is_resale_cat"] and (item["orig"] or item["bypass"]):
            if item["pct"] is None and not item["bypass"]:
                continue
            if (item["pct"] or 0) >= RESALE_MIN_PCT or item["bypass"]:
                if item["orig"]:
                    resale_est, profit, local = resale_math(item["price"], item["orig"])
                    if profit >= RESALE_MIN_PROFIT:
                        item["resale_est"] = resale_est
                        item["profit"] = profit
                        item["local_profit"] = local
                        resale.append(item)
                        selected.append(item)
                        used_keys.add(key)
                        continue

        if item["is_apparel"]:
            # одежда — отдельный блок: порог 60%, перепродажа по одежде не считается
            passes_pct = (item["pct"] or 0) >= APPAREL_MIN_PCT or item["bypass"] or item["price"] <= FREE_MAX_PRICE
            if not passes_pct:
                continue
            saving = (item["orig"] - item["price"]) if item["orig"] else None
            if saving is None and item["price"] > FREE_MAX_PRICE:
                continue
            if saving is not None and saving < HOME_MIN_SAVING and item["price"] > FREE_MAX_PRICE:
                continue
            item["saving"] = saving
            clothes.append(item)
            selected.append(item)
            used_keys.add(key)
            continue

        if item["is_home_cat"]:
            if item["is_food"] and item["price"] > FREE_MAX_PRICE:
                continue
            passes_pct = (item["pct"] or 0) >= HOME_MIN_PCT or item["bypass"] or item["price"] <= FREE_MAX_PRICE
            if not passes_pct:
                continue
            saving = (item["orig"] - item["price"]) if item["orig"] else None
            if saving is not None and saving < HOME_MIN_SAVING and item["price"] > FREE_MAX_PRICE:
                continue
            if saving is None and item["price"] > FREE_MAX_PRICE:
                continue
            item["saving"] = saving
            home.append(item)
            selected.append(item)
            used_keys.add(key)

    resale.sort(key=lambda x: x.get("profit", 0), reverse=True)
    home.sort(key=lambda x: (x.get("saving") or 0), reverse=True)
    clothes.sort(key=lambda x: (x.get("saving") or 0), reverse=True)
    return resale[:MAX_RESALE], home[:MAX_HOME], clothes[:MAX_CLOTHES]


# --------------------------------------------------------------------------
# Отчёт
# --------------------------------------------------------------------------

def money(value):
    if value is None:
        return "—"
    if abs(value - round(value)) < 0.005:
        return f"${value:,.0f}"
    return f"${value:,.2f}"


def describe(item, stores, stream, index):
    price = money(item["price"])
    orig = money(item["orig"]) if item["orig"] else None
    pct = f"−{int(item['pct'])}%" if item["pct"] else ""
    price_line = f"{price} вместо {orig} ({pct})" if orig else price
    if not orig and item["bypass"]:
        price_line += " · проходит как глитч/бесплатное"

    retailer = item["retailer"] or "ритейлер не указан"
    lines = [f"{index}. {item['title']} — {price_line}"]
    lines.append(f"   {item['source']} → {retailer} · {item['url']}")

    if stream == "resale":
        lines.append(
            f"   Перепродажа ≈ {money(item['resale_est'])} → после 13% eBay и налога 7.5%: "
            f"чистая ≈ {money(item['profit'])} (локально без комиссии ≈ {money(item['local_profit'])})"
        )
    else:
        saving = item.get("saving")
        saving_txt = f"экономия {money(saving)}" if saving else "бесплатно/почти бесплатно"
        label = "Одежда" if stream == "clothes" else "Для дома/себя"
        lines.append(f"   {label} · {saving_txt}")

    if item["chain"]:
        lines.append(f"   {store_line(item['chain'], stores, item['store_mention'])}")
    elif item.get("flags", set()) & {"store"}:
        lines.append("   Наличие рядом (34771): не проверено")
    else:
        lines.append("   Наличие по 34771: онлайн — проверить перед покупкой (не проверено)")

    checks = ["цену и наличие по 34771"]
    if stream == "resale":
        checks.append("проданные лоты на eBay (comps)")
    if item["chain"]:
        checks.append("остаток в магазине (онлайн не виден)")
    if item.get("promo"):
        checks.append(f"промокод {item['promo']}")
    lines.append("   Проверить: " + ", ".join(checks))
    return "\n".join(lines)


def build_report(resale, home, clothes, stores, local_now):
    stamp = local_now.strftime("%d.%m %H:%M")
    parts = [f"Глитчи и сильные дилы · {stamp} America/New_York · ZIP {ZIP}"]
    if resale:
        parts.append("")
        parts.append("ПЕРЕПРОДАЖА")
        for i, item in enumerate(resale, 1):
            parts.append(describe(item, stores, "resale", i))
    if clothes:
        parts.append("")
        parts.append("ОДЕЖДА (скидка от 60%)")
        for i, item in enumerate(clothes, 1):
            parts.append(describe(item, stores, "clothes", i))
    if home:
        parts.append("")
        parts.append("ДЛЯ ДОМА / ДЛЯ СЕБЯ")
        for i, item in enumerate(home, 1):
            parts.append(describe(item, stores, "home", i))
    parts.append("")
    parts.append("Цены и остатки не проверены на сайте ритейлера, если не сказано иное.")
    return "\n".join(parts)


# --------------------------------------------------------------------------
# Состояние, доставка
# --------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                data.setdefault("seen", {})
                return data
    except Exception:
        pass
    return {"seen": {}, "last_run": None, "stores": {}}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, STATE_PATH)


def write_report(report, local_now):
    os.makedirs(REPORT_DIR, exist_ok=True)
    name = local_now.strftime("%Y-%m-%d-%H%M") + ".md"
    for path in (os.path.join(REPORT_DIR, name), os.path.join(REPORT_DIR, "latest.md")):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(report + "\n")


def telegram_chat_id(token, state):
    """chat_id из секрета, из state или из последнего сообщения боту (getUpdates)."""
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if chat:
        return chat
    cached = str(state.get("telegram_chat_id") or "").strip()
    if cached:
        return cached
    try:
        data = json.loads(http_get(f"https://api.telegram.org/bot{token}/getUpdates?timeout=0", retries=0) or "{}")
        for update in reversed(data.get("result") or []):
            message = update.get("message") or update.get("channel_post") or {}
            chat_obj = message.get("chat") or {}
            if chat_obj.get("id"):
                found = str(chat_obj["id"])
                state["telegram_chat_id"] = found
                print(f"[info] telegram chat_id найден: {found}", flush=True)
                return found
    except Exception as exc:
        print(f"[warn] telegram getUpdates: {exc}", flush=True)
    return ""


def send_telegram(text, state):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        return False
    chat = telegram_chat_id(token, state)
    if not chat:
        print("[warn] telegram: нет chat_id — напиши боту /start и запусти ещё раз", flush=True)
        return False
    chunks = [text[i : i + 3900] for i in range(0, len(text), 3900)]
    try:
        for chunk in chunks:
            http_post_json(
                f"https://api.telegram.org/bot{token}/sendMessage",
                {"chat_id": chat, "text": chunk, "disable_web_page_preview": True},
                headers={"Accept": "application/json"},
            )
        return True
    except Exception as exc:
        print(f"[warn] telegram: {exc}", flush=True)
        return False


def create_github_issue(report, local_now):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        return False
    if os.environ.get("REPORT_ISSUE", "1") != "1":
        return False
    try:
        http_post_json(
            f"https://api.github.com/repos/{repo}/issues",
            {
                "title": f"Дили {local_now.strftime('%d.%m %H:%M')} (ZIP {ZIP})",
                "body": report,
            },
            headers={
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        return True
    except Exception as exc:
        print(f"[warn] issue: {exc}", flush=True)
        return False


# --------------------------------------------------------------------------
# Главный сценарий
# --------------------------------------------------------------------------

def time_to_run(local_now, state):
    """Расписание — каждые 2 часа; запускаем, если с прошлой проверки прошло не меньше 90 минут.

    GitHub запускает cron с задержкой, поэтому 90-минутная пауза не даёт
    задвоить проверку, а пропущенный слот догоняется следующим запуском.
    """
    if os.environ.get("FORCE_RUN") == "1":
        return True
    last = parse_dt(state.get("last_run") or "")
    if last:
        gap = (datetime.now(timezone.utc) - last).total_seconds()
        if gap < 90 * 60:
            return False
    return True


def main():
    now = datetime.now(timezone.utc)
    local_now = now.astimezone(TZ)
    state = load_state()

    if os.environ.get("TEST_NOTIFY") == "1":
        report = (
            f"Тест уведомления · {local_now.strftime('%d.%m %H:%M')} America/New_York · ZIP {ZIP}\n"
            "Если видишь это сообщение — бот подключён, и отчёты о дилах будут приходить сюда."
        )
        delivered = send_telegram(report, state)
        save_state(state)
        write_summary(
            "Тест уведомления: " + ("Telegram — отправлено" if delivered else "Telegram не сработал, причина в логе выше")
        )
        print("[info] тест уведомления:", "ok" if delivered else "fail", flush=True)
        return 0

    if not time_to_run(local_now, state):
        print(f"[info] не окно запуска ({local_now.strftime('%H:%M %Z')})", flush=True)
        write_summary(f"Не окно запуска ({local_now.strftime('%H:%M %Z')}) — пропуск.")
        return 0

    raw = collect_raw()
    stores = get_stores(state)
    write_summary(
        "Telegram: токен " + ("есть" if os.environ.get("TELEGRAM_BOT_TOKEN") else "НЕ задан (секрет TELEGRAM_BOT_TOKEN)")
    )

    items = []
    for row in raw:
        item = evaluate(row, stores, now)
        if item:
            items.append(item)

    resale, home, clothes = select(items, stores, state, now)
    print(f"[info] прошло фильтр: перепродажа {len(resale)}, дом {len(home)}, одежда {len(clothes)}", flush=True)
    write_summary(f"\nПрошло фильтр: перепродажа {len(resale)}, для дома {len(home)}, одежда {len(clothes)}")

    state["last_run"] = now.isoformat()
    if not resale and not home and not clothes:
        save_state(state)
        print("[info] ничего не прошло — молчим", flush=True)
        if os.environ.get("MANUAL_RUN") == "1":
            text = (
                f"Проверка вручную · {local_now.strftime('%d.%m %H:%M')} America/New_York · ZIP {ZIP}\n"
                "Новых дилов нет: всё, что нашлось, уже присылали раньше или не прошло фильтр."
            )
            delivered = send_telegram(text, state)
            save_state(state)
            write_summary("Ручная проверка: новых дилов нет, Telegram " + ("— отправлено" if delivered else "— не сработал"))
        else:
            write_summary("Отчёт не отправлен: за последние 3 часа ничего не прошло фильтр.")
        return 0

    report = build_report(resale, home, clothes, stores, local_now)
    write_report(report, local_now)

    delivered = send_telegram(report, state)
    write_summary("Доставка: " + ("Telegram" if delivered else "issue в GitHub (Telegram не сработал или не настроен)"))
    if not delivered:
        create_github_issue(report, local_now)

    seen = state.setdefault("seen", {})
    for item in resale + home + clothes:
        old = seen.get(item["key"])
        seen[item["key"]] = {
            "first": (old or {}).get("first") or now.isoformat(),
            "notified": now.isoformat(),
            "price": item["price"],
            "title": item["title"][:120],
        }

    # чистим старые записи
    for key in list(seen.keys()):
        first = parse_dt(seen[key].get("first") or "")
        if first and (now - first).days > SEEN_TTL_DAYS * 3:
            seen.pop(key, None)

    save_state(state)
    write_summary("\n---\n\n" + report)
    print(report, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
