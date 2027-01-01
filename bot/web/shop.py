"""Customer catalog (v1, read-only) for the Yemen Subscriptions web store.

Catalog is read-only; Telegram login (shop_auth_telegram) verifies the widget hash, creates the User row on first login, and stores a signed 30-day cookie. Wallet (/shop/wallet) adds TxID top-ups: Binance Pay / USDT TRC20 are verified with the bot's txid_verify and credited via admin_balance_change; Yemeni wallets are photo-based: since v10 the receipt can be uploaded on the wallet page and is forwarded to the admins through the bot (real Telegram file_id).
Mounted by create_admin_app() in bot/web/admin.py via ``shop_routes``
(imported inside create_admin_app, same pattern as ``export_routes``).

URL scheme (mirrors the bot's callback namespaces, because IDs collide
across tables -- LocalSubscription and SupplierProduct both start at 1):
  GET /shop                                        catalog (Arabic, RTL)
  GET /shop/product/local/{sub_id}                 LocalSubscription detail
  GET /shop/product/supplier/{supplier_id}/{product_id}  SupplierProduct detail

Features (v1):
  - Grouped default view: local section + one section per active supplier,
    24 cards per section with a "show more" link to a flat view.
  - Flat mode (any search / filter / sort active): one list, 24 per page.
  - Smart Arabic search: alef/hamza variants, teh-marbuta, diacritics and
    tatweel normalized in Python (SQL LIKE cannot do this), searched in
    name AND description.
  - Category filter (?category=), sort (?sort=price_asc|price_desc|name).
  - "New" badge (created_at within 7 days), delivery-type tag for local
    products, last-sync line for supplier products.
  - Favorites in the browser (localStorage) -- no account needed.
  - Light/dark theme toggle (localStorage) and light CSS motion
    (hover zoom/lift, staggered fade-in, shine on the "new" badge),
    disabled under prefers-reduced-motion.
  - Prices: LocalSubscription follows shop_and_goods.local_sub_details_handler
    (shop_and_goods.py:729-744) exactly; SupplierProduct follows
    supplier_products.supplier_product_detail_handler. No pricing logic is
    changed here -- get_currency_rates / convert_price from
    bot.database.methods.transactions are reused as-is.
"""
import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import string
import time
import urllib.request
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
from urllib.parse import parse_qs, quote, urlencode

from sqlalchemy import func as sa_func
from sqlalchemy import desc, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import noload, selectinload
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, PlainTextResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.templating import Jinja2Templates

from bot.database.main import Database
from bot.database.methods.transactions import (
    admin_balance_change,
    convert_price,
    convert_to_usd,
    get_currency_rates,
)
from bot.misc import EnvKeys
from bot.database.models.main import (
    BotRule,
    LocalCategory,
    LocalSubscription,
    LocalSubscriptionCode,
    LocalSubscriptionOrder,
    Operations,
    PaymentMethod,
    SiteNotification,
    Supplier,
    SupplierOrder,
    SupplierProduct,
    TopUpRequest,
    User,
    VerifiedTransaction,
)
from bot.misc.services.txid_verify import (
    account_info_rest_lines,
    classify_txid_method,
    copyable_account_value,
    payment_method_order_key,
    normalize_binance_txid,
    validate_txid_format,
    verify_binance_pay_txid,
    verify_tron_usdt_txid,
)
from bot.misc.services.supplier8_catalog import (
    overlay_one as _s8_overlay_one,
    overlay_products as _s8_overlay_products,
)
from bot.misc.services.monitoring_channel import (
    format_monitoring_post,
    send_monitoring_bg,
)

logger = logging.getLogger(__name__)

# Same templates dir the admin panel already uses (admin.py:1107, 2264).
templates = Jinja2Templates(
    directory=os.path.join(os.path.dirname(__file__), "templates")
)

# Bot's own low-stock threshold: admin.py:1996 low_stock event (0 < stock <= 5).
LOW_STOCK_MAX = 5
MIN_SEARCH_LEN = 2
MAX_SEARCH_LEN = 50
PAGE_SIZE = 24
_GROUP_LIMIT = 25  # fetch one extra to know if a "show more" link is needed
_SEARCH_LIMIT = 3000  # v87: catalog passed 1000; a lower cap hid products from search
NEW_DAYS = 7

# --- Audit 2026-12-27 smaller items (in-process guards, fail-open) ---
# Receipt-photo dedupe: an identical PENDING wallet order (same user +
# product + qty + amount) created within this window is the same request
# re-sent (double tap / retry), not a new purchase.
_RECEIPT_DEDUPE_WINDOW = 600  # seconds
_RECEIPT_INFLIGHT_TTL = 180   # seconds a claim blocks a concurrent twin
_receipt_inflight = {}


def _receipt_claim(key):
    """True if this exact receipt request may proceed (not in flight)."""
    now = time.monotonic()
    for k in [k for k, exp in _receipt_inflight.items() if exp <= now]:
        _receipt_inflight.pop(k, None)
    if key in _receipt_inflight:
        return False
    _receipt_inflight[key] = now + _RECEIPT_INFLIGHT_TTL
    return True


def _receipt_release(key):
    _receipt_inflight.pop(key, None)


def _receipt_inflight_response():
    return JSONResponse(
        {"ok": False,
         "error": "طلبك قيد الإرسال الآن — انتظر لحظات ثم افتح «طلباتي» "
                  "للتأكد، ولا تعيد إرسال السند."},
        status_code=409)


def _client_ip(request):
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if fwd:
        return fwd[:64]
    try:
        return str(request.client.host)[:64] if request.client else "?"
    except Exception:
        return "?"


# Support send rate limit: 10 messages/minute per customer (text+image).
_SUPPORT_RATE_LIMIT = 10
_SUPPORT_RATE_WINDOW = 60
_support_send_times = {}


def _support_rate_ok(user_id):
    now = time.monotonic()
    times = [t for t in _support_send_times.get(user_id, [])
             if now - t < _SUPPORT_RATE_WINDOW]
    if len(times) >= _SUPPORT_RATE_LIMIT:
        _support_send_times[user_id] = times
        return False
    times.append(now)
    _support_send_times[user_id] = times
    if len(_support_send_times) > 5000:  # bound memory
        for k in [k for k, v in _support_send_times.items()
                  if not v or now - v[-1] >= _SUPPORT_RATE_WINDOW]:
            _support_send_times.pop(k, None)
    return True


def _support_rate_response():
    return JSONResponse(
        {"ok": False,
         "error": "أرسلت رسائل كثيرة بسرعة — انتظر دقيقة ثم تابع."},
        status_code=429)


# Settings login: per-IP backoff after repeated failures. The lock always
# expires (max 15 min), so the correct password is never locked out for
# good; a successful login clears the counter.
_LOGIN_FAILS_BEFORE_LOCK = 5
_LOGIN_LOCK_MAX = 900
_login_attempts = {}


def _login_locked_seconds(ip):
    rec = _login_attempts.get(ip)
    if not rec:
        return 0
    left = rec.get("locked_until", 0) - time.monotonic()
    return int(left) + 1 if left > 0 else 0


def _login_record_fail(ip):
    now = time.monotonic()
    rec = _login_attempts.get(ip) or {"fails": 0, "locked_until": 0, "last": now}
    if now - rec.get("last", now) > 3600:
        rec = {"fails": 0, "locked_until": 0, "last": now}
    rec["fails"] = int(rec.get("fails") or 0) + 1
    rec["last"] = now
    if rec["fails"] >= _LOGIN_FAILS_BEFORE_LOCK:
        rec["locked_until"] = now + min(
            60 * (2 ** (rec["fails"] - _LOGIN_FAILS_BEFORE_LOCK)),
            _LOGIN_LOCK_MAX)
    _login_attempts[ip] = rec
    if len(_login_attempts) > 5000:  # bound memory
        for k in [k for k, v in _login_attempts.items()
                  if now - v.get("last", now) > 3600]:
            _login_attempts.pop(k, None)


def _login_record_success(ip):
    _login_attempts.pop(ip, None)


def _fmt_total_usd(value):
    """Exact USD total text: sub-cent SMM totals keep their precision
    (e.g. $0.123456), ordinary totals keep two decimals ($2.50)."""
    try:
        d = Decimal(str(value))
    except Exception:
        return "$0.00"
    text = format(d.normalize(), "f") if d else "0"
    if "." not in text:
        text += ".00"
    elif len(text.split(".", 1)[1]) == 1:
        text += "0"
    return "$" + text


async def _read_upload_capped(upload, max_bytes):
    """Read an UploadFile in chunks; None as soon as it exceeds the cap,
    so an oversized image is never held whole in memory."""
    chunks, total = [], 0
    while True:
        chunk = await upload.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _body_too_big(request, cap):
    try:
        return int(request.headers.get("content-length") or 0) > cap
    except (TypeError, ValueError):
        return False

_DELIVERY_LABELS = {"codes": "أكواد", "invite": "دعوة", "manual": "يدوي"}

# Smart Arabic search normalization: alef forms -> ا, teh-marbuta -> ه,
# alef-maksura -> ي; diacritics (064B-0652, 0670) and tatweel (0640) stripped.
_AR_TRANSLATE = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي",
                              "ؤ": "و", "ئ": "ي"})
_DIACRITICS_RE = re.compile(r"[\u064b-\u0652\u0670\u0640]")


def _normalize_ar(text):
    """Normalize Arabic (and lowercase Latin) for search matching."""
    text = _DIACRITICS_RE.sub("", str(text or ""))
    text = text.translate(_AR_TRANSLATE)
    return " ".join(text.split()).lower()


# v91/v238: search synonyms both ways (Arabic query finds Latin product
# names and vice versa). Keys are stored already normalized
# (_normalize_ar form: ة->ه, ى->ي, hamza forms -> ا).
_SEARCH_SYNONYMS = {
    # AI
    "جيمناي": ("gemini",), "جيميناي": ("gemini",), "جيميني": ("gemini",),
    "جمناي": ("gemini",), "جيمينى": ("gemini",), "شات": ("chatgpt",),
    "تشات": ("chatgpt",), "شاتجيبيتي": ("chatgpt",),
    "كلود": ("claude",), "كلاود": ("claude",), "بيربلكسيتي": ("perplexity",),
    "ميدجورني": ("midjourney",), "كوبايلوت": ("copilot",),
    "ديبسيك": ("deepseek",), "جروك": ("grok",),
    # Social / messaging
    "تيليجرام": ("telegram",), "تليجرام": ("telegram",),
    "تلجرام": ("telegram",), "واتساب": ("whatsapp",), "واتس": ("whatsapp",),
    "انستقرام": ("instagram",), "انستغرام": ("instagram",),
    "انستجرام": ("instagram",), "انستا": ("instagram",),
    "يوتيوب": ("youtube",), "تيك": ("tiktok",), "تيكتوك": ("tiktok",),
    "فيسبوك": ("facebook",), "فيس": ("facebook",), "سناب": ("snapchat",),
    "سنابشات": ("snapchat",), "تويتر": ("twitter",), "ديسكورد": ("discord",),
    "ريديت": ("reddit",), "لينكدين": ("linkedin",),
    "بنترست": ("pinterest",), "ثريدز": ("threads",),
    # Music / video / learning
    "سبوتيفاي": ("spotify",), "سبوتيفي": ("spotify",),
    "ديزر": ("deezer",), "انغامي": ("anghami",), "شاهد": ("shahid",),
    "ديزني": ("disney",), "امازون": ("amazon",), "برايم": ("prime",),
    "كورسيرا": ("coursera",), "يوديمي": ("udemy",),
    "دولينجو": ("duolingo",),
    # Tools / accounts
    "كانفا": ("canva",), "كاب": ("capcut",), "كابكات": ("capcut",),
    "نوشن": ("notion",), "اوفيس": ("office", "microsoft"),
    "مايكروسوفت": ("microsoft", "office"), "ويندوز": ("windows",),
    "ادوبي": ("adobe",), "فوتوشوب": ("photoshop",),
    "بريمير": ("premiere",), "اوتوكاد": ("autocad",),
    "جوجل": ("google",), "ابل": ("apple",), "ايتونز": ("itunes",),
    "ايكلاود": ("icloud",), "جيميل": ("gmail",), "ايميل": ("email", "gmail"),
    "اوتلوك": ("outlook",), "هوتميل": ("hotmail",), "ياهو": ("yahoo",),
    "دروبوكس": ("dropbox",), "كاسبرسكي": ("kaspersky",),
    "نورد": ("nordvpn", "nord"), "بروكسي": ("proxy",),
    # Games
    "ببجي": ("pubg",), "pubg": ("ببجي",), "شدات": ("pubg", "uc"),
    "جواهر": ("freefire", "free fire"), "فري": ("freefire", "free fire"),
    "freefire": ("free fire",),
    "روبلوكس": ("roblox",), "roblox": ("روبلوكس",),
    "فورتنايت": ("fortnite",), "fortnite": ("فورتنايت",),
    "كلاش": ("clash",), "جينشين": ("genshin",),
    "بلايستيشن": ("playstation",), "ستيم": ("steam",),
    "ايبيك": ("epic",), "ماينكرافت": ("minecraft",),
    "فيفا": ("fifa", "fc"), "فالورانت": ("valorant",),
    "دوتا": ("dota",), "لودو": ("ludo",), "قراند": ("gta",),
    "جاتا": ("gta",), "الماس": ("diamonds", "diamond"),
    "كوينز": ("coins",), "نقاط": ("points",),
    "العاب": ("games", "game"), "لعبه": ("game",),
    # Store vocabulary
    "نجوم": ("stars",), "بريميوم": ("premium",), "مميز": ("premium",),
    "متابعين": ("followers",), "مشاهدات": ("views",),
    "لايكات": ("likes",), "اعجاب": ("likes",),
    "تعليقات": ("comments",), "مشاركات": ("shares",),
    "اعضاء": ("members",), "مشتركين": ("subscribers",),
    "قناه": ("channel",), "قنوات": ("channels", "channel"),
    "مجموعه": ("group",), "مجموعات": ("groups", "group"),
    "ارقام": ("number", "numbers"), "رقم": ("number",),
    "تفعيل": ("activation",), "حسابات": ("accounts", "account"),
    "حساب": ("account",), "اشتراك": ("subscription",),
    "اشتراكات": ("subscriptions", "subscription", "اشتراك"),
    "شهر": ("month", "months"), "شهور": ("months",),
    "سنه": ("year",), "سنوات": ("years",), "يوم": ("days", "day"),
    "برو": ("pro",), "بلاس": ("plus",), "ماكس": ("max",),
    "الترا": ("ultra",), "شحن": ("topup", "recharge", "charge"),
    "خدمات": ("services", "service"), "زياده": ("boost",),
    # English query -> Arabic names (reverse)
    "telegram": ("تيليجرام",), "whatsapp": ("واتساب",),
    "instagram": ("انستقرام",), "youtube": ("يوتيوب",),
    "gemini": ("جيمناي",), "chatgpt": ("شات",), "claude": ("كلود",),
    "stars": ("نجوم",), "premium": ("بريميوم",),
    "followers": ("متابعين",), "views": ("مشاهدات",),
    "likes": ("لايكات",),
}

# v239: common spelling/pronunciation variants customers actually type
# (جيمني/جمني/تلقرام/وتساب/بوبجي/برميوم...), keys already normalized.
_SEARCH_SYNONYMS.update({
    "جيمني": ("gemini",), "جمني": ("gemini",), "جميناي": ("gemini",),
    "جيمن": ("gemini",), "جيمين": ("gemini",), "جمن": ("gemini",),
    "جبتي": ("chatgpt",), "جيبتي": ("chatgpt",), "شاتجبتي": ("chatgpt",),
    "تشاتجيبيتي": ("chatgpt",), "كلودي": ("claude",),
    "كلاودي": ("claude",), "بيربلكستي": ("perplexity",),
    "بربلكسيتي": ("perplexity",), "ميدجورنيي": ("midjourney",),
    "كوبايلت": ("copilot",), "ديبسيكي": ("deepseek",),
    "غروك": ("grok",), "جروكي": ("grok",),
    "تلقرام": ("telegram",), "تليقرام": ("telegram",),
    "تيليقرام": ("telegram",), "تلغرام": ("telegram",),
    "تليغرام": ("telegram",), "وتساب": ("whatsapp",),
    "واتسابب": ("whatsapp",), "انستاقرام": ("instagram",),
    "انستقرامي": ("instagram",), "انستاا": ("instagram",),
    "يوتيب": ("youtube",), "يوتوب": ("youtube",),
    "يوتيوبي": ("youtube",), "تكتوك": ("tiktok",),
    "تيكتوكي": ("tiktok",), "فيسبوكي": ("facebook",),
    "سنابشاتي": ("snapchat",), "دسكورد": ("discord",),
    "ديسكوردي": ("discord",), "رديت": ("reddit",),
    "لينكد": ("linkedin",), "بنتريست": ("pinterest",),
    "ثريد": ("threads",), "تويتري": ("twitter",),
    "اسبيوتيفاي": ("spotify",), "سبوتيفايي": ("spotify",),
    "سبوتفاي": ("spotify",), "ديزير": ("deezer",),
    "انغامى": ("anghami",), "شاهدي": ("shahid",),
    "امزون": ("amazon",), "برايمي": ("prime",),
    "كورسيره": ("coursera",), "يودمي": ("udemy",),
    "دولينغو": ("duolingo",), "كانفه": ("canva",),
    "كانفي": ("canva",), "كابكوت": ("capcut",),
    "نوشني": ("notion",), "اوفس": ("office", "microsoft"),
    "مايكروسوفتي": ("microsoft", "office"), "وندوز": ("windows",),
    "ادوب": ("adobe",), "فوتشوب": ("photoshop",),
    "بريمر": ("premiere",), "اوتوكادي": ("autocad",),
    "قوقل": ("google",), "غوغل": ("google",), "جوجلي": ("google",),
    "ابلي": ("apple",), "ايتونزي": ("itunes",),
    "ايكلاودي": ("icloud",), "جمايل": ("gmail",),
    "اوتلوكي": ("outlook",), "هوتميلي": ("hotmail",),
    "ياهوي": ("yahoo",), "دروبوكسي": ("dropbox",),
    "كاسبر": ("kaspersky",), "نوردي": ("nordvpn", "nord"),
    "بوبجي": ("pubg",), "ببجيي": ("pubg",), "شداتي": ("pubg", "uc"),
    "جواهري": ("freefire", "free fire"), "روبلو": ("roblox",),
    "روبلوكسي": ("roblox",), "فورتنات": ("fortnite",),
    "كلاشي": ("clash",), "قينشين": ("genshin",),
    "بلاستيشن": ("playstation",), "ستيمي": ("steam",),
    "ايبيكي": ("epic",), "مينكرافت": ("minecraft",),
    "ماينكرافتي": ("minecraft",), "فيفاي": ("fifa", "fc"),
    "فالورنت": ("valorant",), "دوتاي": ("dota",),
    "لودوي": ("ludo",), "قراندي": ("gta",),
    "الماسي": ("diamonds", "diamond"), "كوينزي": ("coins",),
    "نقاطي": ("points",),
    "نجمات": ("stars",), "نجمه": ("stars",), "نجما": ("stars",),
    "نجومي": ("stars",), "برميوم": ("premium",),
    "بريموم": ("premium",), "بريميومي": ("premium",),
    "متابع": ("followers",), "متابعون": ("followers",),
    "متابعيني": ("followers",), "مشاهده": ("views",),
    "مشاهداتي": ("views",), "لايك": ("likes",),
    "اعجابات": ("likes",), "تعليقي": ("comments",),
    "مشاركه": ("shares",), "اعضاي": ("members",),
    "مشترك": ("subscribers",), "قناتي": ("channel",),
    "مجموعتي": ("group",), "ارقامي": ("number", "numbers"),
    "تفعيلي": ("activation",), "حساباتي": ("accounts", "account"),
    "اشتراكي": ("subscription",), "شهري": ("month", "months"),
    "سنوي": ("year",), "يومي": ("days", "day"),
    "بلاسي": ("plus",), "ماكسي": ("max",), "التراي": ("ultra",),
    "شحني": ("topup", "recharge", "charge"),
    "خدماتي": ("services", "service"), "زيادتي": ("boost",),
    # English canonical keys so Latin typos fuzzy-match them too
    "perplexity": ("بيربلكسيتي",), "midjourney": ("ميدجورني",),
    "copilot": ("كوبايلوت",), "deepseek": ("ديبسيك",),
    "grok": ("جروك",), "snapchat": ("سناب",), "tiktok": ("تيكتوك",),
    "facebook": ("فيسبوك",), "discord": ("ديسكورد",),
    "spotify": ("سبوتيفاي",), "canva": ("كانفا",),
    "whatsapp": ("واتساب",), "instagram": ("انستقرام",),
    "youtube": ("يوتيوب",), "capcut": ("كابكات",),
    "notion": ("نوشن",), "windows": ("ويندوز",),
    "adobe": ("ادوبي",), "photoshop": ("فوتوشوب",),
    "google": ("جوجل",), "apple": ("ابل",), "gmail": ("جيميل",),
    "minecraft": ("ماينكرافت",), "valorant": ("فالورانت",),
    "playstation": ("بلايستيشن",), "steam": ("ستيم",),
})

# v238: multi-word Arabic phrases folded to one token before splitting,
# longest first so "شات جي بي تي" wins over "جي بي تي".
_SEARCH_PHRASES = (
    ("شات جي بي تي", "chatgpt"), ("شات جبتي", "chatgpt"),
    ("شات جيبتي", "chatgpt"), ("جي بي تي", "chatgpt"),
    ("فري فاير", "freefire"), ("تيك توك", "tiktok"),
    ("اكس بوكس", "xbox"), ("موبايل ليجند", "mobile legends"),
    ("ارقام تفعيل", "activation number"),
    ("ارقام التفعيل", "activation number"),
    ("رقم تفعيل", "activation number"),
    ("رقم التفعيل", "activation number"),
    ("ذكاء اصطناعي", "ai"), ("في بي ان", "vpn"),
    ("انتي فايروس", "antivirus"), ("يلا لودو", "ludo"),
    ("واتس اب", "whatsapp"), ("فيس بوك", "facebook"),
    ("سناب شات", "snapchat"), ("ديب سيك", "deepseek"),
    ("ميد جورني", "midjourney"), ("اي كلاود", "icloud"),
    ("اوت لوك", "outlook"), ("هوت ميل", "hotmail"),
    ("دروب بوكس", "dropbox"), ("لينكد ان", "linkedin"),
    ("ديزني بلس", "disney"), ("كلاش اوف كلانس", "clash"),
    ("شدات ببجي", "pubg"), ("جواهر فري فاير", "freefire"),
)


def _search_tokens(query):
    """Normalized query tokens with phrases folded and the definite
    article stripped (النجوم -> نجوم) so synonym lookup hits."""
    text = " " + _normalize_ar(query) + " "
    for phrase, repl in _SEARCH_PHRASES:
        text = text.replace(" " + phrase + " ", " " + repl + " ")
    tokens = []
    for t in text.split():
        if t.startswith("ال") and len(t) > 4:
            t = t[2:]
        tokens.append(t)
    return tokens


def _token_exact_alternatives(token):
    """The token plus its exact synonyms, normalized and de-duplicated."""
    out = [token]
    for syn in _SEARCH_SYNONYMS.get(token, ()):
        syn = _normalize_ar(syn)
        if syn and syn not in out:
            out.append(syn)
    return out


# v239: safe fuzzy expansion. Customers drop/swap letters (جيمني، جمني،
# تلقرام، وتساب، بوبجي، برميوم), so a token that is not an exact key is
# matched against known keys by consonant skeleton (vowels ا/و/ي and
# Latin aeiou removed, dialect swaps ق->ج ص->س ط->ت ذ->ز ض->د ث->س),
# by prefix, and by small edit distance on long words only. Expansion
# adds the near key itself plus its synonyms, so the SQL prefilter and
# the Python matcher stay in agreement and no row is dropped early.
_SEARCH_SKELETON_SWAPS = str.maketrans(
    {"ق": "ج", "غ": "ج", "ص": "س", "ط": "ت", "ذ": "ز", "ض": "د",
     "ث": "س", "ظ": "ز"})
_SEARCH_VOWELS = set("اويaeiou")


def _search_skeleton(word):
    word = _normalize_ar(word).translate(_SEARCH_SKELETON_SWAPS)
    skel = "".join(ch for ch in word if ch not in _SEARCH_VOWELS)
    return skel[:-1] if skel.endswith("ه") and len(skel) > 3 else skel


def _edit_distance_at_most(a, b, limit):
    """Levenshtein distance, early-exiting above limit."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        best = i
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
            best = min(best, cur[-1])
        if best > limit:
            return limit + 1
        prev = cur
    return prev[-1]


def _near_search_keys(token):
    """Known synonym keys this token is a plausible misspelling of."""
    if token in _SEARCH_SYNONYMS or len(token) < 4:
        return []
    skel = _search_skeleton(token)
    near = []
    for key in _SEARCH_SYNONYMS:
        if abs(len(key) - len(token)) > 3:
            continue
        if len(skel) >= 3 and skel == _search_skeleton(key):
            near.append(key)
        elif (min(len(key), len(token)) >= 4
              and (token.startswith(key) or key.startswith(token))):
            near.append(key)
        elif max(len(key), len(token)) >= 7 and _edit_distance_at_most(
                token, key, 1 if max(len(key), len(token)) < 8 else 2) <= (
                1 if max(len(key), len(token)) < 8 else 2):
            near.append(key)
    return near


_TOKEN_ALT_CACHE = {}


def _token_alternatives(token):
    """Exact alternatives plus fuzzy expansion to near known keys."""
    cached = _TOKEN_ALT_CACHE.get(token)
    if cached is not None:
        return cached
    out = _token_exact_alternatives(token)
    for key in _near_search_keys(token):
        for alt in [key] + list(_SEARCH_SYNONYMS.get(key, ())):
            alt = _normalize_ar(alt)
            if alt and alt not in out:
                out.append(alt)
    _TOKEN_ALT_CACHE[token] = out
    return out


def _matches_query(name, description_full, tokens):
    hay = _normalize_ar((name or "") + " " + (description_full or ""))
    for t in tokens:
        if any(alt in hay for alt in _token_alternatives(t)):
            continue
        return False
    return True


_DICT_REPR_RE = re.compile(
    r"\{\s*['\"]name['\"]\s*:\s*['\"]([^'\"]+)['\"]"
    r"(?:\s*,\s*['\"]label['\"]\s*:\s*['\"]([^'\"]+)['\"])?[^}]*\}")


def _clean_description(text):
    """v91: stored game descriptions carry raw dict reprs like
    {'name': 'player_id', 'label': 'معرف اللاعب'}; show the label."""
    text = str(text or "")

    def _sub(m):
        return m.group(2) or m.group(1)

    return _DICT_REPR_RE.sub(_sub, text)


def _is_new(created_at):
    """True if created within the last NEW_DAYS days (both models have it)."""
    if not created_at:
        return False
    try:
        dt = created_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - dt <= timedelta(days=NEW_DAYS)
    except Exception:
        return False


def _fmt_dt(dt):
    """Riyadh time, 12-hour with صباحاً/مساءً."""
    if not dt:
        return None
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(timezone(timedelta(hours=3)))
        suffix = "صباحاً" if local.hour < 12 else "مساءً"
        return local.strftime("%Y-%m-%d %I:%M") + " " + suffix
    except Exception:
        return None


def _shorten(text, max_len=160):
    """Card excerpt. Same idea as shop_and_goods._shorten (default 45 there)."""
    text = str(text or "").strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 3].rstrip() + "..."


def _local_prices(sub, rates):
    """Mirror shop_and_goods.py:729-744 exactly. Values are display strings."""
    if getattr(sub, "price", None) is None:
        return {"usd": None, "sar": None, "yer": None}
    try:
        prices = convert_price(sub.price, rates)
        usd = f"${prices['usd']}"
        sar = f"{prices['sar']} ريال سعودي"
        yer = f"{prices['yer']} ريال يمني"
        if getattr(sub, "price_yer", None) is not None:
            yer = f"{int(sub.price_yer)} ريال يمني"
            sar_value = (
                Decimal(str(int(sub.price_yer))) / Decimal(str(rates["sar_to_yer"]))
            ).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
            sar = f"{sar_value} ريال سعودي"
        return {"usd": usd, "sar": sar, "yer": yer}
    except Exception:
        # Same fallback as the bot handler: USD only.
        return {"usd": f"${sub.price}", "sar": None, "yer": None}


def _sellable_price(value):
    """v71: True only for a real positive selling price.

    Zero/None/negative supplier prices are data gaps, not offers: they
    must not display as $0.00 nor be buyable from the site.
    """
    if value is None:
        return False
    try:
        return Decimal(str(value)) > 0
    except (InvalidOperation, ValueError):
        return False


def _supplier_prices(selling_price, rates, per_1000=False):
    """Mirror supplier_products.py:510,530. None selling_price -> unavailable.

    The bot detail shows $0 for None (format_price_arabic_async(... or 0));
    the catalog shows 'unavailable' instead -- $0 would mislead a buyer.
    """
    if not _sellable_price(selling_price):
        return {"usd": None, "sar": None, "yer": None}
    try:
        # v72: sub-cent unit prices (SMM per-1000 services) would
        # display as $0.00; show the per-1000 price instead.
        if Decimal(str(selling_price)) < Decimal("0.01"):
            prices = convert_price(
                Decimal(str(selling_price)) * 1000, rates)
            return {
                "usd": f"${prices['usd']} لكل 1000",
                "sar": f"{prices['sar']} ريال سعودي لكل 1000",
                "yer": f"{prices['yer']} ريال يمني لكل 1000",
            }
        prices = convert_price(selling_price, rates)
        _sfx = " لكل 1000" if per_1000 else ""
        return {
            "usd": f"${prices['usd']}{_sfx}",
            "sar": f"{prices['sar']} ريال سعودي{_sfx}",
            "yer": f"{prices['yer']} ريال يمني{_sfx}",
        }
    except Exception:
        return {"usd": f"${selling_price}", "sar": None, "yer": None}


def _supplier_stock(prod):
    """Mirror supplier_products.py:511,514-517 (available + stock text)."""
    stock = int(prod.stock or 0)
    available = bool(prod.is_available) and (bool(prod.is_unlimited) or stock > 0)
    if not available:
        return {"state": "out", "badge": "غير متوفر", "ribbon": None,
                "stock_text": "نفدت الكمية", "qty": stock,
                "unlimited": bool(prod.is_unlimited)}
    if prod.is_unlimited:
        return {"state": "ok", "badge": "غير محدود", "ribbon": None,
                "stock_text": "غير محدود", "qty": None,
                "unlimited": True}
    if str(getattr(prod, "external_id", "") or "").startswith("sms-"):
        # v321: supplier number counts are inflated fiction
        # (183611 shown, none actually buyable); show plain
        # availability, never the fake count.
        return {"state": "ok", "badge": "متوفر", "ribbon": None,
                "stock_text": "متوفر", "qty": stock,
                "unlimited": False}
    ribbon = "مخزون قليل" if stock <= LOW_STOCK_MAX else None
    return {"state": "low" if ribbon else "ok", "badge": f"المتوفر {stock}",
            "ribbon": ribbon, "stock_text": f"المتوفر {stock}",
            "qty": stock, "unlimited": False}


def _local_stock(qty):
    """Mirror shop_and_goods.py:620-631 (sellable_quantity > 0 = available)."""
    qty = int(qty or 0)
    if qty <= 0:
        return {"state": "out", "badge": "غير متوفر", "ribbon": None,
                "stock_text": "نفدت الكمية", "qty": qty,
                "unlimited": False}
    ribbon = "مخزون قليل" if qty <= LOW_STOCK_MAX else None
    return {"state": "low" if ribbon else "ok", "badge": f"المتوفر {qty}",
            "ribbon": ribbon, "stock_text": f"المتوفر {qty}",
            "qty": qty, "unlimited": False}


# v73: brand logo fallback by product name when the supplier has no
# image. Logos live in bot/web/static/brands/<slug>.png and are served
# by _brand_img; a missing file 404s and templates hide the img,
# leaving the letter badge. No external fetching.
_BRANDS = (
    (("gemini", "جيميني"), "gemini"),
    (("chatgpt", "openai", "شات جي بي تي", "اوبن آي", "أوبن"), "chatgpt"),
    (("claude", "كلود"), "claude"),
    (("capcut", "كاب كات", "كابكت"), "capcut"),
    (("canva", "كانفا"), "canva"),
    (("spotify", "سبوتيفاي"), "spotify"),
    (("youtube", "يوتيوب"), "youtube"),
    (("telegram", "تيليجرام", "تليجرام"), "telegram"),
    (("tiktok", "تيك توك", "تيكتوك"), "tiktok"),
    (("whatsapp", "واتساب"), "whatsapp"),
    (("pubg", "ببجي"), "pubg"),
    (("free fire", "freefire", "فري فاير"), "freefire"),
    (("adobe", "أدوبي"), "adobe"),
    (("microsoft", "مايكروسوفت", "office", "أوفيس"), "microsoft"),
    (("discord", "ديسكورد"), "discord"),
    (("zoom", "زووم"), "zoom"),
    (("instagram", "انستجرام", "انستغرام", "انستا"), "instagram"),
    (("facebook", "فيسبوك", "فيس بوك"), "facebook"),
    (("google", "جوجل", "قوقل", "gmail", "جيميل"), "google"),
    (("apple", "آبل", "ابل", "iphone", "آيفون"), "apple"),
    (("amazon", "أمازون", "امازون"), "amazon"),
    (("steam", "ستيم"), "steam"),
    (("playstation", "بلايستيشن", "ps5", "ps4"), "playstation"),
    (("xbox", "إكس بوكس", "اكس بوكس"), "xbox"),
    (("roblox", "روبلوكس"), "roblox"),
    (("fortnite", "فورتنايت"), "fortnite"),
    (("clash", "كلاش"), "clash"),
    (("brawl", "براول"), "brawl"),
    (("genshin", "جينشين"), "genshin"),
    (("mobile legends", "موبايل ليجندز"), "mobilelegends"),
    (("lords mobile", "لوردز"), "lords"),
    (("snapchat", "سناب"), "snapchat"),
    (("proton", "بروتون"), "proton"),
    (("notion", "نوشن"), "notion"),
    (("coursera", "كورسيرا"), "coursera"),
    (("udemy", "يوديمي"), "udemy"),
    (("scribd", "سكريد"), "scribd"),
    (("surfshark",), "surfshark"),
    (("nordvpn", "nord vpn"), "nordvpn"),
    (("outlook", "أوتلوك"), "outlook"),
    (("hotmail", "هوتميل"), "hotmail"),
    (("twitter", "تويتر"), "twitter"),
    (("viber", "فايبر"), "viber"),
    (("signal", "سيغنال", "سيقنال"), "signal"),
)


def _brand_img_url(name):
    """Local brand logo URL for a product name, or None.

    v74: only return the URL when the logo file actually exists
    in bot/web/static/brands/. Before, a missing logo 404ed and
    cards showed a broken-image icon instead of the letter
    badge. No file -> None -> letter badge, as before v73; a
    supplier image arriving later by sync still shows at once.
    """
    low = (name or "").lower()
    for keys, slug in _BRANDS:
        if any(k in low for k in keys):
            path = os.path.join(
                os.path.dirname(__file__), "static", "brands",
                slug + ".svg")
            return f"/brand-img/{slug}.svg" if os.path.exists(path) else None
    return None


_SRV_HASH_RE = re.compile(r"\s*\bsrv_[0-9a-fA-F]{8,}\b")
_SRV_LABEL_RE = re.compile(
    r"^(.*?)\s*-\s*سيرفر(?:\s+(?:\d+|srv_[0-9a-fA-F]{8,}))?\s*$")
_SRV_TOKEN_RE = re.compile(r"سيرفر(?:\s+(?:\d+|srv_[0-9a-fA-F]{8,}))")


def _display_product_name(name):
    """Display name with any legacy srv_<hash> server id removed.

    v79: old activation-number rows still carry names like
    'SA السعودية - سيرفر srv_a0e27647...' until a full SMS sync
    rewrites them, and SMS syncs are chronically partial. Used
    where no sibling context exists (ticker, orders, wallet);
    cards/detail get a real unique number from
    _renumber_server_cards instead. A name without the hash
    pattern is returned exactly as-is.
    """
    text = str(name or "")
    if not _SRV_HASH_RE.search(text):
        return text
    cleaned = _SRV_HASH_RE.sub("", text)
    cleaned = re.sub(r"(\s*-\s*){2,}", " - ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = cleaned.strip().strip("-").strip()
    return cleaned or text.strip()


def _sms_group_key(external_id, category, prefix):
    """Group key for one platform+country server family.

    external_id is sms-<service>-<country>-<server slug>, so its
    first three parts identify the family even when duplicate
    same-name folders split the products. Category+prefix is the
    fallback for unexpected id shapes.
    """
    parts = str(external_id or "").split("-")
    if len(parts) >= 3 and parts[0] == "sms" and parts[1] and parts[2]:
        return ("sms", parts[1], parts[2])
    return ("cat", str(category or ""), str(prefix or ""))


async def _renumber_server_cards(session, cards):
    """Give activation-number cards unique server numbers.

    v79: inside each platform+country group, servers are numbered
    1, 2, 3... by selling price ascending (id breaks ties),
    overriding both the supplier server_number (which repeats
    across offers, hence several 'سيرفر 1' in Saudi Arabia at
    different prices) and legacy hash names. The rank is computed
    over every visible sellable sibling in the DB, not just the
    current page, so folder pagination, search results and the
    single-product page all show the same number. Stored names,
    ids and the purchase flow are untouched; non-SMS cards and
    SMS cards without a server label pass through unchanged.
    """
    targets = []
    for card in cards or []:
        ext = str(card.get("_external_id") or "")
        if not ext.startswith("sms-"):
            continue
        match = _SRV_LABEL_RE.match(str(card.get("name") or ""))
        if match:
            targets.append((card, match.group(1).strip()))
    if not targets:
        return cards
    supplier_ids = sorted({c.get("supplier_id") for c, _p in targets
                           if c.get("supplier_id") is not None})
    if not supplier_ids:
        return cards
    # Column select only: runs on every catalog/search page showing SMS
    # cards; must not hydrate every sibling row in full.
    rows = (await session.execute(
        select(SupplierProduct.id, SupplierProduct.supplier_id,
               SupplierProduct.external_id, SupplierProduct.category,
               SupplierProduct.name)
        .where(
            SupplierProduct.supplier_id.in_(supplier_ids),
            SupplierProduct.is_visible == True, SupplierProduct.is_available == True, (SupplierProduct.stock > 0) | (SupplierProduct.is_unlimited == True),  # noqa: E712
            SupplierProduct.selling_price > 0,
            SupplierProduct.external_id.like("sms-%"),
        )
        .order_by(SupplierProduct.selling_price.asc(),
                  SupplierProduct.id.asc())
    )).all()
    ranks = {}
    counters = {}
    for row in rows:
        match = _SRV_LABEL_RE.match(str(row.name or ""))
        if not match:
            continue
        key = (row.supplier_id,) + _sms_group_key(
            row.external_id, row.category, match.group(1).strip())
        counters[key] = counters.get(key, 0) + 1
        ranks[row.id] = counters[key]
    for card, prefix in targets:
        rank = ranks.get(card.get("id"))
        if not rank:
            card["name"] = _display_product_name(card.get("name"))
            continue
        card["name"] = f"{prefix} - سيرفر {rank}"
        for field in ("description", "description_full"):
            text = card.get(field)
            if isinstance(text, str) and text:
                card[field] = _SRV_TOKEN_RE.sub(
                    f"سيرفر {rank}", text, count=1)
    return cards


_SUPPLIER_CARD_COLS = (
    "id", "supplier_id", "name", "external_id", "category", "description",
    "image_url", "selling_price", "stock", "is_available", "is_unlimited",
    "created_at", "last_synced_at", "is_blocked", "show_in_local",
)


def _supplier_card_query():
    """Catalog supplier query selecting only card columns instead of
    hydrating ~3000 full ORM rows; _card_rows namespaces read exactly
    like ORM objects in _supplier_card."""
    return select(*[getattr(SupplierProduct, c)
                    for c in _SUPPLIER_CARD_COLS])


def _card_rows(result):
    return [SimpleNamespace(**dict(zip(_SUPPLIER_CARD_COLS, row)))
            for row in result.all()]


_SEARCH_RX_CLASSES = {"ا": "[اأإآٱ]", "ه": "[هة]", "ي": "[يى]"}


def _search_token_regex(token):
    """Postgres regex for one normalized token also matching the
    alef/teh-marbuta/alef-maksura spellings _normalize_ar folds, so the
    SQL prefilter never drops a row the Python matcher would keep."""
    return "".join(_SEARCH_RX_CLASSES.get(ch, re.escape(ch))
                   for ch in token)


def _apply_search_prefilter(query, model, tokens):
    """AND across tokens, each in name OR description: same semantics
    as _matches_query, pushed into SQL so search (incl. no-match) stops
    loading the whole catalog. Python matcher still decides after."""
    for token in tokens:
        # v238: OR across the token AND its synonyms. Before this the
        # prefilter searched the Arabic word alone, so "جيمناي" rows
        # (named Gemini) were dropped in SQL before the Python
        # synonym matcher ever saw them.
        conds = []
        for alt in _token_alternatives(token):
            pattern = _search_token_regex(alt)
            conds.append(model.name.op("~*")(pattern))
            conds.append(model.description.op("~*")(pattern))
        query = query.where(or_(*conds))
    return query


# Short-TTL in-process caches for display-only data. Purchase paths keep
# reading fresh rates/settings; only catalog/detail display uses these.
_RATES_CACHE = {"at": 0.0, "value": None}
_CATEGORIES_CACHE = {"at": 0.0, "value": None}


async def _cached_rates(ttl=60):
    now = time.monotonic()
    if _RATES_CACHE["value"] is not None and now - _RATES_CACHE["at"] < ttl:
        return _RATES_CACHE["value"]
    rates = await get_currency_rates()
    _RATES_CACHE.update(at=now, value=rates)
    return rates


def _supplier_card(prod, rates, supplier_name):
    return {
        "kind": "supplier",
        "id": prod.id,
        "supplier_id": prod.supplier_id,
        "supplier_name": supplier_name,
        "name": _display_product_name(prod.name),
        "_external_id": getattr(prod, "external_id", "") or "",
        "_blocked": bool(getattr(prod, "is_blocked", False)),
        "category": prod.category or "",
        "description": _shorten(_clean_description(_display_product_name(prod.description)), 160),
        "description_full": _clean_description(_display_product_name(prod.description or "")),
        "image_url": (
            prod.image_url
            if isinstance(prod.image_url, str) and prod.image_url.startswith("http")
            else _brand_img_url(prod.name)
        ),
        "prices": _supplier_prices(prod.selling_price, rates, _smm_per_1000(prod)),
        "usd_value": prod.selling_price,
        "stock": _supplier_stock(prod),
        "is_new": _is_new(getattr(prod, "created_at", None)),
        "last_synced": _fmt_dt(getattr(prod, "last_synced_at", None)),
        "delivery": "تسليم بعد تأكيد الدفع",
        "fav_key": f"supplier:{prod.id}",
        "url": f"/shop/product/supplier/{prod.supplier_id}/{prod.id}",
    }


def _local_card(sub, rates):
    qty = int(getattr(sub, "sellable_quantity", None) or 0)
    return {
        "kind": "local",
        "id": sub.id,
        "name": sub.name,
        "category": sub.category or "عام",
        "description": _shorten(sub.description, 160),
        "description_full": sub.description or "",
        "image_url": _brand_img_url(sub.name),
        "supplier_name": None,
        "prices": _local_prices(sub, rates),
        "usd_value": sub.price,
        "stock": _local_stock(qty),
        "is_new": _is_new(getattr(sub, "created_at", None)),
        "last_synced": None,
        "delivery": _DELIVERY_LABELS.get(
            (sub.delivery_type or "codes").lower(), "أكواد"),
        "fav_key": f"local:{sub.id}",
        "url": f"/shop/product/local/{sub.id}",
    }


def _is_hidden_card(card):
    """v92: مجانية + خدمات أخرى hidden; v243: permanent blocklist."""
    if card.get("_blocked"):
        return True
    if ("netflix" in str(card.get("name") or "").lower()
            or "مجاني" in str(card.get("name") or "")
            or "خدمات أخرى" in str(card.get("category") or "")):
        return True
    try:
        from bot.misc.services.blocklist import is_blocked
        return is_blocked(card.get("name"), card.get("category"),
                          card.get("_external_id"))
    except Exception:
        return False


def _v243_product_guard(product, supplier) -> bool:
    """True when a supplier product must not open/be bought (v243):
    blocked, or from a hidden supplier and not moved to featured."""
    if product is None:
        return True
    if getattr(product, "is_blocked", False):
        return True
    try:
        from bot.misc.services.blocklist import is_blocked
        if is_blocked(getattr(product, "name", None),
                      getattr(product, "category", None),
                      getattr(product, "external_id", None),
                      getattr(product, "raw_data", None)):
            return True
    except Exception:
        pass
    if (supplier is not None and getattr(supplier, "is_hidden", False)
            and not getattr(product, "show_in_local", False)):
        return True
    return False


def _available_first(cards):
    """v91: stable partition, available cards before out-of-stock."""
    return ([c for c in cards if c.get("stock", {}).get("state") != "out"]
            + [c for c in cards if c.get("stock", {}).get("state") == "out"])


def _sort_cards(cards, sort):
    """Sort flat results. Available first; priceless cards go last."""
    if sort == "name":
        return _available_first(
            sorted(cards, key=lambda c: _normalize_ar(c["name"])))
    if sort in ("price_asc", "price_desc"):
        priced = [c for c in cards if c["usd_value"] is not None]
        unpriced = [c for c in cards if c["usd_value"] is None]
        priced.sort(key=lambda c: c["usd_value"],
                    reverse=(sort == "price_desc"))
        return _available_first(priced + unpriced)
    return _available_first(cards)


def _rank_search_cards(cards, tokens):
    """v74: search order = available first, then name relevance.

    Relevance: name starts with the query, then a name word starts
    with a token, then the name contains all tokens, then a
    description-only match. Stable, so the previous order breaks
    ties. Explicit user sort never reaches here.
    """
    query = " ".join(tokens)

    def rel_of(card):
        name = _normalize_ar(card.get("name"))
        # v238: a synonym hit in the name (جيمناي -> Gemini Pro) is a
        # name match, not a description-only match. v239: exact hits
        # outrank fuzzy-only name hits, which outrank description-only.
        exact = [alt for t in tokens
                 for alt in _token_exact_alternatives(t)]
        if name.startswith(query) or any(
                name.startswith(alt) for alt in exact):
            return 0
        if any(w.startswith(alt)
               for w in name.split() for alt in exact):
            return 1
        if all(any(alt in name for alt in _token_exact_alternatives(t))
               for t in tokens):
            return 2
        if all(any(alt in name for alt in _token_alternatives(t))
               for t in tokens):
            return 3
        return 4

    def key(card):
        # v77: name relevance outranks availability, so a
        # description-only match never sits above a name match.
        out = card.get("stock", {}).get("state") == "out"
        return (rel_of(card), 1 if out else 0)

    ranked = sorted(cards, key=key)
    # v77: with enough name matches, description-only results are
    # noise (Gemini search pulling Coursera/APPLE TV); drop them.
    # v239: fuzzy name matches (rel 3) are kept, description-only is 4.
    if sum(1 for c in ranked if rel_of(c) < 4) >= 3:
        ranked = [c for c in ranked if rel_of(c) < 4]
    return ranked


def _not_found(request, message):
    return templates.TemplateResponse(
        request, "shop/detail.html",
        {"title": "غير موجود", "item": None, "error": message, "auth": _shop_auth(request)},
        status_code=404,
    )


_TICKER_LIMIT = 100
_TICKER_KINDS = {
    "new": ('<svg viewBox="0 0 24 24" fill="currentColor"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>', "منتج جديد", "tick-ico-new"),
    "qty_up": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>', "تمت إضافة كمية", "tick-ico-qtyup"),
    "qty_down": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"><line x1="5" y1="12" x2="19" y2="12"/></svg>', "نقصت الكمية", "tick-ico-qtydown"),
    "back": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>', "عاد للمخزون", "tick-ico-back"),
    "price_up": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg>', "ارتفع السعر", "tick-ico-price"),
    "price_down": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><line x1="12" y1="5" x2="12" y2="19"/><polyline points="19 12 12 19 5 12"/></svg>', "انخفض السعر", "tick-ico-price"),
    "price": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><line x1="7" y1="7" x2="7.01" y2="7"/></svg>', "تغير السعر", "tick-ico-price"),
    "low_stock": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>', "كمية قليلة", "tick-ico-low"),
    "purchase": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="21" r="1"/><circle cx="20" cy="21" r="1"/><path d="M1 1h4l2.68 13.39a2 2 0 0 0 2 1.61h9.72a2 2 0 0 0 2-1.61L23 6H6"/></svg>', "عملية شراء", "tick-ico-purchase"),
    "text": ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/><path d="M19.07 4.93a10 10 0 0 1 0 14.14"/></svg>', "إعلان من الإدارة", "tick-ico-text"),
}


def _ago_ar(dt):
    """Arabic relative time, e.g. 'قبل 9 ساعات'. Pure helper."""
    try:
        if dt is None:
            return ""
        now = datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        secs = max(0, int((now - dt).total_seconds()))
        if secs < 60:
            return "الآن"
        mins = secs // 60
        if mins < 60:
            n = mins
            return "قبل دقيقة" if n == 1 else "قبل دقيقتين" if n == 2 else f"قبل {n} دقائق" if n <= 10 else f"قبل {n} دقيقة"
        hours = mins // 60
        if hours < 24:
            n = hours
            return "قبل ساعة" if n == 1 else "قبل ساعتين" if n == 2 else f"قبل {n} ساعات" if n <= 10 else f"قبل {n} ساعة"
        days = hours // 24
        if days < 30:
            n = days
            return "قبل يوم" if n == 1 else "قبل يومين" if n == 2 else f"قبل {n} أيام" if n <= 10 else f"قبل {n} يوماً"
        months = days // 30
        if months < 12:
            n = months
            return "قبل شهر" if n == 1 else "قبل شهرين" if n == 2 else f"قبل {n} أشهر" if n <= 10 else f"قبل {n} شهراً"
        years = months // 12
        n = years
        return "قبل سنة" if n == 1 else "قبل سنتين" if n == 2 else f"قبل {n} سنوات" if n <= 10 else f"قبل {n} سنة"
    except Exception:
        return ""


def _ticker_item_from_row(kind, title, supplier_id, product_id, is_local, created_at=None, stock_old=None, stock_new=None, current_stock=None, nid=None):
    """One ticker item from a SiteNotification row. Pure helper.

    stock_new is the stock recorded when the event happened (v26.4 rows).
    current_stock is the product's stock right now, looked up for older rows
    that were recorded before stock was stored; it feeds the 'المتوفر N'
    badge only, never the 'تمت إضافة N' badge (the added amount is only
    known from stock_new). A stock of 0 or less shows no badge.
    nid is the SiteNotification id and kind the event kind; the rotator
    uses them for the VIP fast lane (new products and admin announcements
    jump the queue).
    """
    kind = str(kind or "text")
    if kind == "out":
        return None
    if kind not in _TICKER_KINDS:
        kind = "text"
    svg, label, ico_class = _TICKER_KINDS[kind]
    title = _display_product_name(str(title or "منتج").strip()) or "منتج"
    ago = _ago_ar(created_at)
    if kind == "text":
        sub = f"إعلان من الإدارة • {ago}" if ago else "إعلان من الإدارة"
        return {"id": nid, "kind": kind, "svg": svg, "ico_class": ico_class, "title": title, "sub": sub, "added": None, "stock": None, "low": False, "url": None}
    if is_local and product_id:
        url = f"/shop/product/local/{product_id}"
    elif supplier_id and product_id:
        url = f"/shop/product/supplier/{supplier_id}/{product_id}"
    else:
        url = None
    stock = None
    try:
        if stock_new is not None:
            stock = int(stock_new)
        elif current_stock is not None:
            stock = int(current_stock)
    except (TypeError, ValueError):
        stock = None
    if stock is not None and stock <= 0:
        stock = None
    added = None
    try:
        if kind == "new":
            if stock_new is not None and int(stock_new) > 0:
                added = int(stock_new)
        elif kind in ("qty_up", "back"):
            if stock_new is not None and stock_old is not None:
                _d = int(stock_new) - int(stock_old)
                if _d > 0:
                    added = _d
    except (TypeError, ValueError):
        added = None
    low = kind == "low_stock" or (stock is not None and 0 < stock <= LOW_STOCK_MAX)
    sub = f"{label} • {ago}" if ago else label
    return {"id": nid, "kind": kind, "svg": svg, "ico_class": ico_class, "title": title, "sub": sub, "added": added, "stock": stock, "low": low, "url": url}


_TICKER_COLUMNS_ENSURED = False

async def _ticker_current_stocks(session, local_ids, supplier_keys):
    """Current stock for ticker rows recorded before v26.4 (stock_new NULL).

    One batched query per table. Returns (local_map, supplier_map):
    local_map: {local_id: sellable_quantity}; supplier_map:
    {(supplier_id, product_id): stock}. Unlimited supplier products map
    to None (no number to show). Never raises; on failure empty maps.
    """
    local_map = {}
    supplier_map = {}
    try:
        local_ids = [int(i) for i in (local_ids or []) if i]
        if local_ids:
            try:
                rows = (await session.execute(
                    select(LocalSubscription)
                    .options(selectinload(LocalSubscription.codes))
                    .where(LocalSubscription.id.in_(local_ids))
                )).scalars().all()
                for sub in rows:
                    local_map[int(sub.id)] = int(getattr(sub, "sellable_quantity", None) or 0)
            except Exception as e:
                logger.debug("ticker local stock lookup failed: %s", e)
        keys = [(int(s), int(p)) for (s, p) in (supplier_keys or []) if s and p]
        if keys:
            try:
                pids = sorted({p for (_s, p) in keys})
                rows = (await session.execute(
                    select(SupplierProduct).where(SupplierProduct.id.in_(pids))
                )).scalars().all()
                for prod in rows:
                    key = (int(prod.supplier_id), int(prod.id))
                    if key in keys:
                        supplier_map[key] = None if prod.is_unlimited else int(prod.stock or 0)
            except Exception as e:
                logger.debug("ticker supplier stock lookup failed: %s", e)
    except Exception as e:
        logger.debug("ticker stock lookup failed: %s", e)
    return local_map, supplier_map


async def _site_ticker_items() -> list:
    """Latest channel-mirrored news for the catalog ticker. Never raises."""
    global _TICKER_COLUMNS_ENSURED
    try:
        items = []
        async with Database().session() as session:
            if not _TICKER_COLUMNS_ENSURED:
                try:
                    await session.execute(text("ALTER TABLE site_notifications ADD COLUMN IF NOT EXISTS stock_old BIGINT"))
                    await session.execute(text("ALTER TABLE site_notifications ADD COLUMN IF NOT EXISTS stock_new BIGINT"))
                    await session.commit()
                    _TICKER_COLUMNS_ENSURED = True
                except Exception:
                    await session.rollback()
            rows = (await session.execute(
                select(SiteNotification)
                .order_by(SiteNotification.created_at.desc(), SiteNotification.id.desc())
                .limit(_TICKER_LIMIT)
            )).scalars().all()
            local_ids = [int(r.product_id) for r in rows if r.is_local and r.product_id and r.stock_new is None]
            supplier_keys = [(int(r.supplier_id), int(r.product_id)) for r in rows if not r.is_local and r.supplier_id and r.product_id and r.stock_new is None]
            local_map, supplier_map = await _ticker_current_stocks(session, local_ids, supplier_keys)
        for r in rows:
            if r.stock_new is not None:
                current = None
            elif r.is_local:
                current = local_map.get(int(r.product_id)) if r.product_id else None
            else:
                current = supplier_map.get((int(r.supplier_id), int(r.product_id))) if r.supplier_id and r.product_id else None
            item = _ticker_item_from_row(r.kind, r.title, r.supplier_id, r.product_id, r.is_local, r.created_at, r.stock_old, r.stock_new, current, r.id)
            if item is not None:
                items.append(item)
        return items
    except Exception as e:
        logger.debug("ticker items failed: %s", e)
        return []


async def shop_ticker_feed(request: Request):
    """Live ticker feed for the catalog bar: latest items as JSON."""
    return JSONResponse({"items": await _site_ticker_items()})


# --- SEO / sharing (audit item 8): meta description + Open Graph per
# page, robots.txt, sitemap.xml of public visible products only. ---
_SEO_HOME_DESC = (
    "منصة اليمن الإلكترونية: اشتراكات رقمية وأرقام تفعيل وخدمات "
    "تيليجرام وزيادة متابعين ومشاهدات، بأسعار بالريال اليمني "
    "والسعودي والدولار ودفع بالمحافظ اليمنية.")
_SITEMAP_CACHE = {"at": 0.0, "xml": None}


def _seo_ctx(request, title, description, image_url=None, path=None):
    base = str(request.base_url).rstrip("/")
    desc = re.sub(r"\s+", " ", html.unescape(
        re.sub(r"<[^>]+>", " ", str(description or "")))).strip()
    desc = _shorten(desc, 160) or _SEO_HOME_DESC
    image = str(image_url or "")
    if image.startswith("/"):
        image = base + image
    if not image.startswith("http"):
        image = base + "/shop/pwa-icon/512.png"
    return {"title": str(title or "منصة اليمن الإلكترونية")[:120],
            "description": desc, "image": image,
            "url": base + (path or request.url.path)}


async def shop_robots(request: Request):
    base = str(request.base_url).rstrip("/")
    body = (
        "User-agent: *\n"
        "Allow: /shop\n"
        "Disallow: /shop/settings\n"
        "Disallow: /shop/wallet\n"
        "Disallow: /shop/orders\n"
        "Disallow: /shop/support\n"
        "Disallow: /shop/login\n"
        "Disallow: /shop/auth/\n"
        "Disallow: /shop/buy/\n"
        "Disallow: /shop/track/\n"
        "Disallow: /shop/account\n"
        f"Sitemap: {base}/sitemap.xml\n")
    return Response(body, media_type="text/plain",
                    headers={"Cache-Control": "public, max-age=86400"})


async def shop_sitemap(request: Request):
    """Public visible products only: active local + visible supplier
    products of active suppliers with a real price, minus the cards
    the catalog itself hides (Netflix / free / خدمات أخرى). Stopped
    sections (e.g. games) are not visible, so they never appear."""
    now = time.monotonic()
    if (_SITEMAP_CACHE["xml"] is not None
            and now - _SITEMAP_CACHE["at"] < 3600):
        return Response(_SITEMAP_CACHE["xml"],
                        media_type="application/xml",
                        headers={"Cache-Control": "public, max-age=3600"})
    base = str(request.base_url).rstrip("/")
    urls = ["/shop", "/shop/rules", "/shop/help"]
    try:
        async with Database().session() as session:
            local_rows = (await session.execute(
                select(LocalSubscription.id, LocalSubscription.name,
                       LocalSubscription.category)
                .where(LocalSubscription.is_active == True)  # noqa: E712
                .order_by(LocalSubscription.id).limit(2000))).all()
            for r in local_rows:
                if not _is_hidden_card(
                        {"name": r[1], "category": r[2]}):
                    urls.append(f"/shop/product/local/{r[0]}")
            sup_rows = (await session.execute(
                select(SupplierProduct.id, SupplierProduct.supplier_id,
                       SupplierProduct.name, SupplierProduct.category)
                .join(Supplier,
                      Supplier.id == SupplierProduct.supplier_id)
                .where(Supplier.is_active == True,  # noqa: E712
                       SupplierProduct.is_visible == True, SupplierProduct.is_available == True, (SupplierProduct.stock > 0) | (SupplierProduct.is_unlimited == True),  # noqa: E712
                       SupplierProduct.is_blocked == False,  # noqa: E712
                       # v243: hidden supplier only via featured
                       ((Supplier.is_hidden == False)  # noqa: E712
                        | (SupplierProduct.show_in_local == True)),  # noqa: E712
                       SupplierProduct.selling_price > 0)
                .order_by(SupplierProduct.supplier_id,
                          SupplierProduct.id).limit(5000))).all()
            for r in sup_rows:
                if not _is_hidden_card(
                        {"name": r[2], "category": r[3]}):
                    urls.append(
                        f"/shop/product/supplier/{r[1]}/{r[0]}")
    except Exception:
        logger.exception("sitemap failed")
    items = "".join(
        f"<url><loc>{html.escape(base + u)}</loc></url>" for u in urls)
    xml = ('<?xml version="1.0" encoding="UTF-8"?>'
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           + items + "</urlset>")
    _SITEMAP_CACHE.update(at=now, xml=xml)
    return Response(xml, media_type="application/xml",
                    headers={"Cache-Control": "public, max-age=3600"})


_BOT_UA = ("bot", "crawler", "spider", "scraper", "curl", "wget", "python-requests", "headless")
_BOT_HITS = {}

async def shop_honeypot(request: Request):
    resp = PlainTextResponse("Forbidden", status_code=403)
    resp.set_cookie("hp_ban", "1", max_age=30*24*3600, path="/")
    return resp

async def shop_catalog(request: Request):
    if request.cookies.get("hp_ban") == "1":
        return PlainTextResponse("Forbidden", status_code=403)
    _ua = (request.headers.get("user-agent") or "").lower()
    if any(_b in _ua for _b in _BOT_UA):
        return PlainTextResponse("Forbidden", status_code=403)
    q_raw = (request.query_params.get("q") or "").strip()
    supplier_filter = request.query_params.get("supplier") or ""
    category_filter = (request.query_params.get("category") or "").strip()
    sort = request.query_params.get("sort") or ""
    section = request.query_params.get("section") or ""
    available_only = request.query_params.get("available") == "1"
    search_error = None
    q = q_raw
    if q and (len(q) < MIN_SEARCH_LEN or len(q) > MAX_SEARCH_LEN):
        search_error = "كلمة البحث يجب أن تكون بين حرفين و50 حرفاً."
        q = ""
    tokens = _search_tokens(q) if q else []
    auth = _shop_auth(request)
    _guest_id = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
    _guest_new = _guest_id is None
    if _guest_new:
        _guest_id = "g-" + os.urandom(4).hex()
    _mon_visit = not request.cookies.get(_MON_COOKIE)
    if _mon_visit:
        if auth:
            _monitor_site(auth, "دخل الموقع")
        else:
            _monitor_guest(_guest_id, "دخل الموقع")
    _mon_ctx_parts = []
    if q:
        _mon_ctx_parts.append(f"بحث: {q}")
    if category_filter:
        _mon_ctx_parts.append(f"الفئة: {category_filter}")
    if supplier_filter:
        _mon_ctx_parts.append(f"المورد: {supplier_filter}")
    if section:
        _mon_ctx_parts.append(f"القسم: {section}")
    if sort:
        _mon_ctx_parts.append(f"ترتيب: {sort}")
    if available_only:
        _mon_ctx_parts.append("المتوفر فقط")
    _mon_pg = request.query_params.get("page")
    if _mon_pg and _mon_pg != "1":
        _mon_ctx_parts.append(f"صفحة {_mon_pg}")
    _mon_ctx = " | ".join(_mon_ctx_parts) or None
    if auth:
        _monitor_site(auth, "تصفح المتجر", target=_mon_ctx)
    else:
        _monitor_guest(_guest_id, "تصفح المتجر", target=_mon_ctx)
    try:
        supplier_id = int(supplier_filter) if supplier_filter else None
    except ValueError:
        supplier_id = None
    if sort not in ("price_asc", "price_desc", "name"):
        sort = ""
    if section == "numbers":
        section = "local"
        if not category_filter:
            category_filter = "أرقام تفعيل لجميع التطبيقات"
    elif section != "local":
        section = ""
    try:
        page = int(request.query_params.get("page") or "1")
    except ValueError:
        page = 1
    page = max(1, page)

    # Any search/filter/sort -> flat paginated list; otherwise grouped view.
    # Invalid-length search stays flat: it must not fall through to the
    # full grouped home page just to show the error.
    flat = bool(q or search_error or supplier_id is not None
                or category_filter or sort or available_only or section)

    rates = await _cached_rates()
    local_items, moved_items, supplier_groups, suppliers, categories = [], [], [], [], []
    local_categories = []
    flat_items, pagination = [], None
    has_more_local = False
    ui = {}
    service_buttons = []
    hero_slides, hero_interval = [], 5
    try:
        async with Database().session() as session:
            # Active suppliers, bot shop-menu order (shop_and_goods.py:488).
            resp = await _maintenance_response(request, session)
            if resp is not None:
                return resp
            ui = await _site_ui_ctx(session)
            service_buttons = await _service_buttons(session)
            if not flat:
                hero_slides, hero_interval = await _hero_ctx(session)
            # v243: hidden suppliers get no chip/section; their
            # featured-moved products still appear in المميزة.
            try:
                from bot.misc.services.blocklist import (
                    ensure_v243_schema as _ensure_v243)
                await _ensure_v243()
            except Exception:
                pass
            sup_res = await session.execute(
                select(Supplier)
                .where(Supplier.is_active == True,  # noqa: E712
                       Supplier.is_hidden == False)  # noqa: E712
                .order_by(Supplier.sort_order, Supplier.id)
            )
            suppliers = [
                {"id": s.id, "name": s.display_name or s.name,
                 "is_local": (s.api_url or "") == "local://subscriptions",
                 "is_numbers": (s.api_url or "") == "local://numbers"}
                for s in sup_res.scalars().all()
            ]
            supplier_names = {s["id"]: s["name"] for s in suppliers}
            # The "local entry" supplier (api_url local://...) is not a real
            # store: its chip opens the featured/local list instead of an
            # empty page.
            if supplier_id is not None:
                for _s in suppliers:
                    if _s["id"] == supplier_id and _s.get("is_local"):
                        supplier_id = None
                        section = "local"
                        break
                    if _s["id"] == supplier_id and _s.get("is_numbers"):
                        supplier_id = None
                        section = "local"
                        category_filter = (
                            "أرقام تفعيل لجميع التطبيقات")
                        break

            # v61: a plain supplier filter opens its folder cards page
            # when the supplier has folders (Bot Rise). Search, category,
            # sort and available-only keep the flat list untouched.
            if (supplier_id is not None and not q and not category_filter
                    and not sort and not available_only and not section
                    and page == 1):
                try:
                    from bot.misc.services.supplier_folders import (
                        has_folders as _has_folders,
                    )
                    if await _has_folders(session, supplier_id):
                        return RedirectResponse(
                            url=f"/shop/folders/{supplier_id}",
                            status_code=302)
                except Exception:
                    logger.debug("folder entry check failed", exc_info=True)

            # Distinct categories (filter dropdown), cached 120s: two
            # DISTINCT scans on every catalog hit for near-static data.
            if (_CATEGORIES_CACHE["value"] is not None
                    and time.monotonic() - _CATEGORIES_CACHE["at"] < 120):
                categories = _CATEGORIES_CACHE["value"]
            else:
                cat_local = await session.execute(
                    select(LocalSubscription.category)
                    .where(LocalSubscription.is_active == True)  # noqa: E712
                    .distinct()
                )
                cat_sup = await session.execute(
                    select(SupplierProduct.category)
                    .where(
                        SupplierProduct.is_visible == True, SupplierProduct.is_available == True, (SupplierProduct.stock > 0) | (SupplierProduct.is_unlimited == True),  # noqa: E712
                        SupplierProduct.category.is_not(None),
                    )
                    .distinct()
                )
                categories = sorted(
                    {c for (c,) in cat_local.all() if c}
                    | {c for (c,) in cat_sup.all() if c}
                )
                _CATEGORIES_CACHE.update(
                    at=time.monotonic(), value=categories)
            if flat:
                cards = []
                if supplier_id is None:
                    # --- Local subscriptions (shop_and_goods.py:660-667).
                    local_q = (
                        select(LocalSubscription)
                        .options(selectinload(LocalSubscription.codes))
                        .where(LocalSubscription.is_active == True)  # noqa: E712
                        .order_by(LocalSubscription.id)
                        .limit(_SEARCH_LIMIT)
                    )
                    if category_filter:
                        local_q = local_q.where(
                            LocalSubscription.category == category_filter)
                    if tokens:
                        local_q = _apply_search_prefilter(
                            local_q, LocalSubscription, tokens)
                    for sub in (await session.execute(local_q)).scalars().all():
                        cards.append(_local_card(sub, rates))

                    # --- Supplier products moved to local (shop_and_goods.py:668-673).
                    moved_q = (
                        _supplier_card_query()
                        .where(
                            SupplierProduct.show_in_local == True,  # noqa: E712
                            SupplierProduct.is_visible == True, SupplierProduct.is_available == True, (SupplierProduct.stock > 0) | (SupplierProduct.is_unlimited == True),  # noqa: E712
                            SupplierProduct.is_blocked == False,  # noqa: E712
                            SupplierProduct.selling_price > 0,
                        )
                        .order_by(SupplierProduct.id)
                        .limit(_SEARCH_LIMIT)
                    )
                    if category_filter:
                        moved_q = moved_q.where(
                            SupplierProduct.category == category_filter)
                    if tokens:
                        moved_q = _apply_search_prefilter(
                            moved_q, SupplierProduct, tokens)
                    for prod in await _s8_overlay_products(
                            _card_rows(await session.execute(moved_q)),
                            session):
                        cards.append(_supplier_card(
                            prod, rates, supplier_names.get(prod.supplier_id)))

                if section != "local":
                    # --- Supplier store (one query, all suppliers or one).
                    sup_q = (
                        _supplier_card_query()
                        .where(
                            SupplierProduct.is_visible == True, SupplierProduct.is_available == True, (SupplierProduct.stock > 0) | (SupplierProduct.is_unlimited == True),  # noqa: E712
                            SupplierProduct.show_in_local == False,  # noqa: E712
                            SupplierProduct.is_blocked == False,  # noqa: E712
                            # v243: hidden supplier products never
                            # list outside featured
                            SupplierProduct.supplier_id.notin_(
                                select(Supplier.id).where(
                                    Supplier.is_hidden == True)),  # noqa: E712
                            SupplierProduct.selling_price > 0,
                        )
                        .order_by(
                            SupplierProduct.supplier_id,
                            SupplierProduct.is_available.desc(),
                            SupplierProduct.selling_price.asc(),
                        )
                        .limit(_SEARCH_LIMIT)
                    )
                    if supplier_id is not None:
                        sup_q = sup_q.where(text(
                            "COALESCE(display_supplier_id, supplier_id) "
                            "= :disp_sup").bindparams(disp_sup=supplier_id))
                    if category_filter:
                        sup_q = sup_q.where(
                            SupplierProduct.category == category_filter)
                    if tokens:
                        sup_q = _apply_search_prefilter(
                            sup_q, SupplierProduct, tokens)
                    for prod in await _s8_overlay_products(
                            _card_rows(await session.execute(sup_q)),
                            session):
                        cards.append(_supplier_card(
                            prod, rates, supplier_names.get(prod.supplier_id)))

                cards = [c for c in cards if not _is_hidden_card(c) and c.get("stock", {}).get("state") != "out"]
                # v242: plain featured page shows category folders plus
                # uncategorized products; categorized ones live inside
                # their folder. Search/sort/category views stay flat.
                if (section == "local" and category_filter
                        and not tokens and sort in ("", "name")
                        and not available_only):
                    local_categories = await _local_category_cards(
                        session, parent=category_filter)
                if sort == "name" and local_categories:
                    local_categories = sorted(
                        local_categories,
                        key=lambda c: _normalize_ar(
                            str(c.get("name") or "")))
                if (section == "local" and not category_filter
                        and not tokens and sort in ("", "name")
                        and not available_only):
                    local_categories = await _local_category_cards(session)
                    if local_categories:
                        # v260 (owner): featured page = folders
                        # only, عام is a folder too, no products
                        # listed under the folders.
                        _general = [c for c in cards
                                    if (c.get("category") or "عام")
                                    in ("عام", "")]
                        if _general:
                            local_categories = local_categories + [{
                                "name": "عام", "icon": "📦",
                                "count": len(_general),
                                "url": "/shop?section=local&category=%D8%B9%D8%A7%D9%85",
                            }]
                        cards = []
                # v258 (owner): EVERY supplier section opens like
                # supplier 9 / featured: category folders only,
                # products inside their category. Uncategorized
                # (عام/empty) products stay listed below folders.
                if (supplier_id is not None and section != "local"
                        and not category_filter and not tokens
                        and not sort and not available_only):
                    from urllib.parse import quote as _quote
                    _counts = {}
                    for _c in cards:
                        _cat = (_c.get("category") or "").strip()
                        if _cat and _cat != "عام":
                            _counts[_cat] = _counts.get(_cat, 0) + 1
                    if len(_counts) > 1:
                        local_categories = [{
                            "name": _cat, "icon": "📁",
                            "icon_url": _brand_img_url(_cat),
                            "count": _n,
                            "url": (f"/shop?supplier={supplier_id}"
                                    f"&category={_quote(_cat)}"),
                        } for _cat, _n in sorted(
                            _counts.items(), key=lambda kv: -kv[1])]
                        cards = [c for c in cards
                                 if not (c.get("category") or "").strip()
                                 or (c.get("category") or "").strip()
                                 == "عام"]
                # v79: unique server numbers before search/sort so
                # names match what folder and detail pages show.
                await _renumber_server_cards(session, cards)
                # Smart Arabic search runs in Python (SQL LIKE cannot
                # normalize alef/hamza/teh-marbuta/diacritics).
                if tokens:
                    cards = [
                        c for c in cards
                        if _matches_query(c["name"], c["description_full"], tokens)
                    ]
                if available_only:
                    cards = [c for c in cards if c["stock"]["state"] != "out"]
                if tokens and not sort:
                    cards = _rank_search_cards(cards, tokens)
                cards = _sort_cards(cards, sort)
                total = len(cards)
                pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
                page = min(page, pages)
                flat_items = cards[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
                if total > 0:
                    def _page_url(p):
                        params = dict(request.query_params)
                        params["page"] = str(p)
                        return "/shop?" + urlencode(params)

                    pagination = {
                        "page": page, "pages": pages, "total": total,
                        "prev_url": _page_url(page - 1) if page > 1 else None,
                        "next_url": _page_url(page + 1) if page < pages else None,
                    }
            else:
                # --- Grouped default view: 24 cards per section.
                local_q = (
                    select(LocalSubscription)
                    .options(selectinload(LocalSubscription.codes))
                    .where(LocalSubscription.is_active == True)  # noqa: E712
                    .order_by(LocalSubscription.id)
                    .limit(_GROUP_LIMIT)
                )
                moved_q = (
                    _supplier_card_query()
                    .where(
                        SupplierProduct.show_in_local == True,  # noqa: E712
                        SupplierProduct.is_visible == True, SupplierProduct.is_available == True, (SupplierProduct.stock > 0) | (SupplierProduct.is_unlimited == True),  # noqa: E712
                        SupplierProduct.is_blocked == False,  # noqa: E712
                        SupplierProduct.selling_price > 0,
                    )
                    .order_by(SupplierProduct.id)
                    .limit(_GROUP_LIMIT)
                )
                combined = [
                    _local_card(s, rates)
                    for s in (await session.execute(local_q)).scalars().all()
                ]
                combined += [
                    _supplier_card(p, rates, supplier_names.get(p.supplier_id))
                    for p in await _s8_overlay_products(
                        _card_rows(await session.execute(moved_q)), session)
                ]
                await _renumber_server_cards(session, combined)
                combined = _available_first(
                    [c for c in combined if not _is_hidden_card(c)])
                # v254 (owner): homepage shows ONE product per
                # featured category; category folders live only
                # inside the featured section page.
                local_categories = []
                _seen_cat = set()
                _deduped = []
                for _c in combined:
                    _cat = (_c.get("category") or "عام").strip()
                    # v255 (owner): every عام product shows on the
                    # homepage; other categories one product each.
                    if _cat != "عام" and _cat in _seen_cat:
                        continue
                    _seen_cat.add(_cat)
                    _deduped.append(_c)
                combined = _deduped
                has_more_local = True
                local_items = combined[:PAGE_SIZE]

                for sup in suppliers:
                    prod_q = (
                        _supplier_card_query()
                        .where(
                            SupplierProduct.supplier_id == sup["id"],
                            SupplierProduct.is_visible == True, SupplierProduct.is_available == True, (SupplierProduct.stock > 0) | (SupplierProduct.is_unlimited == True),  # noqa: E712
                            SupplierProduct.show_in_local == False,  # noqa: E712
                            SupplierProduct.selling_price > 0,
                        )
                        .order_by(
                            SupplierProduct.is_available.desc(),
                            SupplierProduct.id.desc(),
                        )
                        .limit(400)
                    )
                    prods = await _s8_overlay_products(
                        _card_rows(await session.execute(prod_q)), session)
                    # v153: front page shows a diverse mix, not the
                    # cheapest activation numbers. Round-robin by
                    # category, sms-* excluded from the front group.
                    _by_cat = {}
                    for _p in prods:
                        if str(_p.external_id or "").startswith("sms-"):
                            continue
                        _by_cat.setdefault(_p.category or "", []).append(_p)
                    # v254 (owner): homepage = one product per
                    # category for EVERY supplier, no category
                    # folders on the homepage.
                    # v255: suppliers with no real categories
                    # (one/empty category) show a diverse mix
                    # instead of a single product.
                    _real_cats = [c for c in _by_cat
                                  if c.strip() and c.strip() != "عام"]
                    if len(_real_cats) <= 1:
                        _picked = prods[:PAGE_SIZE]
                    else:
                        _picked = [_by_cat[_cat][0] for _cat in _by_cat
                                   if _by_cat[_cat]][:PAGE_SIZE]
                    prods = _picked or prods[:PAGE_SIZE]
                    if prods:
                        _group_cards = [
                            c for c in (
                                _supplier_card(p, rates, sup["name"])
                                for p in prods[:PAGE_SIZE])
                            if not _is_hidden_card(c)
                        ]
                        await _renumber_server_cards(
                            session, _group_cards)
                        supplier_groups.append({
                            "supplier": sup,
                            "products": _group_cards,
                            "has_more": len(prods) > PAGE_SIZE,
                        })
            auth = await _auth_with_balance(session, auth, rates)
    except Exception:
        logger.exception("shop catalog failed")
        return templates.TemplateResponse(
            request, "shop/catalog.html",
            {"title": "منصة اليمن الإلكترونية", "error": "تعذّر تحميل الكتالوج. حاول لاحقاً.",
             "local_items": [], "local_categories": [], "moved_items": [], "supplier_groups": [],
             "suppliers": [], "categories": [], "q": q,
             "supplier_filter": supplier_id, "category_filter": "",
             "sort": "", "section": "", "available_only": available_only,
             "search_error": search_error, "flat": flat, "flat_items": [],
             "pagination": None, "has_more_local": False, "auth": _shop_auth(request), **ui,
             "service_buttons": service_buttons, "hero_slides": [],
             "hero_interval": 5,
             "seo": _seo_ctx(request, "منصة اليمن الإلكترونية",
                             _SEO_HOME_DESC, path="/shop")},
        )

    ticker_items = await _site_ticker_items()

    visitor_new = False
    if not request.cookies.get(_VISIT_COOKIE):
        try:
            async with Database().session() as _vs:
                await _visitor_bump(_vs)
                await _vs.commit()
            visitor_new = True
        except Exception:
            logger.exception("visitor counter bump failed")

    resp = templates.TemplateResponse(
        request, "shop/catalog.html",
        {"title": "منصة اليمن الإلكترونية", "error": None,
         "local_items": local_items, "local_categories": local_categories,
         "moved_items": moved_items,
         "supplier_groups": supplier_groups, "suppliers": suppliers,
         "categories": categories, "q": q, "supplier_filter": supplier_id,
         "category_filter": category_filter, "sort": sort, "section": section,
         "available_only": available_only, "search_error": search_error,
         "flat": flat, "flat_items": flat_items, "pagination": pagination,
         "has_more_local": has_more_local, "auth": auth, "ticker_items": ticker_items, **ui,
         "service_buttons": service_buttons, "hero_slides": hero_slides,
         "hero_interval": hero_interval,
         "seo": _seo_ctx(
             request, "منصة اليمن الإلكترونية", _SEO_HOME_DESC,
             (f"/shop/hero-img/{hero_slides[0]['id']}?v={hero_slides[0]['ver']}"
              if hero_slides else None), path="/shop")},
    )
    if _mon_visit:
        resp.set_cookie(_MON_COOKIE, str(int(time.time())), max_age=_MON_VISIT_TTL, path="/", httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax")
    if _guest_new:
        resp.set_cookie(_GUEST_COOKIE, _guest_id, max_age=_GUEST_MAX_AGE, path="/", httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax")
    if visitor_new:
        resp.set_cookie(_VISIT_COOKIE, "1", max_age=_VISIT_COOKIE_MAX_AGE, path="/", httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax")
    return resp


async def shop_local_detail(request: Request):
    try:
        sub_id = int(request.path_params["sub_id"])
    except (KeyError, TypeError, ValueError):
        return _not_found(request, "المنتج غير موجود.")
    rates = await _cached_rates()
    auth = _shop_auth(request)
    try:
        async with Database().session() as session:
            resp = await _maintenance_response(request, session)
            if resp is not None:
                return resp
            ui = await _site_ui_ctx(session)
            result = await session.execute(
                select(LocalSubscription)
                .options(selectinload(LocalSubscription.codes))
                .where(LocalSubscription.id == sub_id)
            )
            sub = result.scalar_one_or_none()
            if sub is None:
                return _not_found(request, "هذا الاشتراك غير موجود.")
            qty = int(getattr(sub, "sellable_quantity", None) or 0)
            title = sub.name
            is_active = bool(sub.is_active)
            description = (sub.description or "").strip()
            item = {
                "kind": "local", "id": sub.id, "name": sub.name,
                "category": sub.category or "عام", "description": description,
                "description_html": _linkify_html(description),
                "supplier_name": None, "image_url": _brand_img_url(sub.name),
                "delivery_type": sub.delivery_type,
                "delivery": _DELIVERY_LABELS.get(
                    (sub.delivery_type or "codes").lower(), "أكواد"),
                "prices": _local_prices(sub, rates),
                "usd_value": sub.price,
                "stock": _local_stock(qty),
                "is_new": _is_new(getattr(sub, "created_at", None)),
                "last_synced": None,
                "fav_key": f"local:{sub.id}",
                "share_url": str(request.url),
            }
            item["summary"] = _product_summary(
                "", description, delivery_label=item["delivery"])
            item["buy"] = _local_buy_info(sub, rates, qty)
            item["methods"] = await _wallet_methods(session)
            auth = await _auth_with_balance(session, auth, rates)
    except Exception:
        logger.exception("shop local detail failed")
        return _not_found(request, "تعذّر تحميل المنتج. حاول لاحقاً.")
    if not is_active:
        return _not_found(request, "هذا الاشتراك لم يعد متوفراً.")
    _monitor_site(auth, "عرض منتج في الموقع", target=title)
    return templates.TemplateResponse(
        request, "shop/detail.html",
        {"title": title, "item": item, "error": _buy_error_text(request),
         "auth": auth, "seo": _seo_ctx(
             request, title,
             f"{title} — {item['description']} السعر: "
             f"{item['prices'].get('yer') or item['prices'].get('usd') or ''} "
             "عبر منصة اليمن الإلكترونية.",
             item.get("image_url")), **ui},
    )


async def shop_supplier_detail(request: Request):
    try:
        supplier_id = int(request.path_params["supplier_id"])
        product_id = int(request.path_params["product_id"])
    except (KeyError, TypeError, ValueError):
        return _not_found(request, "المنتج غير موجود.")
    rates = await _cached_rates()
    auth = _shop_auth(request)
    try:
        async with Database().session() as session:
            prod = await session.get(SupplierProduct, product_id)
            resp = await _maintenance_response(request, session)
            if resp is not None:
                return resp
            ui = await _site_ui_ctx(session)
            # Same check as supplier_products.py:505.
            if prod is None or prod.supplier_id != supplier_id:
                return _not_found(request, "المنتج غير موجود.")
            prod = await _s8_overlay_one(prod, session)
            if prod is None:
                return _not_found(request, "المنتج غير موجود.")
            sup = await session.get(Supplier, supplier_id)
            _disp_id = (await session.execute(text(
                "SELECT display_supplier_id FROM supplier_products WHERE id=:i"),
                {"i": product_id})).scalar()
            _disp = await session.get(Supplier, _disp_id) if _disp_id else None
            if (sup is None or not sup.is_active) and not (
                    _disp is not None and _disp.is_active):
                return _not_found(request, "هذا الاشتراك غير متوفر حالياً.")
            if _v243_product_guard(prod, sup):
                return _not_found(request, "المنتج غير موجود.")
            supplier_name = (sup.display_name or sup.name) if sup is not None else ""
            description = _clean_description((prod.description or "").strip())
            # v278: digital items get a clean description, never
            # the per-1000 boost text.
            if (str(getattr(prod, "external_id", "") or "").startswith("smm-")
                    and not _smm_per_1000(prod)):
                description = (
                    f"{prod.name}\n"
                    "اشتراك رقمي يُسلَّم بعد تأكيد الدفع ومراجعة الطلب.\n"
                    "الضمان حسب المدة المذكورة في اسم المنتج.\n"
                    "بعد الشراء تابع حالة طلبك من صفحة طلباتي، "
                    "وسيتواصل معك الدعم عند الحاجة لأي بيانات تفعيل.")
            # v70: same delivery-time notice as the bot (v69), site detail.
            if (str(getattr(prod, "external_id", "") or "").startswith("smm-")
                    and "يبدأ التنفيذ" not in description):
                _notice = (
                    "⏳ ملاحظة مهمة: يبدأ تنفيذ الطلب عادة خلال دقائق، وقد "
                    "يستغرق اكتماله حتى 24 ساعة حسب ضغط الطلبات وحالة "
                    "الخدمة. يرجى عدم تكرار الطلب على نفس الرابط أثناء التنفيذ."
                )
                description = (description + "\n\n" if description else "") + _notice
            # v360: fixed VPN notice for number products, same text
            # the sync stores for the bot description.
            if (str(getattr(prod, "external_id", "") or "").startswith(
                    ("sms-", "wa-ready-", "tg-"))
                    and "سجّل من تطبيق تيليجرام" not in description):
                _vpn_note = (
                    "📱 لتيليجرام: سجّل من تطبيق تيليجرام في الجوال "
                    "نفسه، لا من المتصفح.\n"
                    "🚫 ممنوع استعمال الأرقام في البنوك أو الاشتراكات "
                    "المدفوعة أو أي غرض غير قانوني، والحساب على "
                    "مسؤولية صاحبه.")
                if "شغّل VPN على دولة الرقم" not in description:
                    _vpn_note = (
                        "⚠️ ملاحظة مهمة قبل التفعيل: شغّل VPN على دولة "
                        "الرقم نفسها أولاً، ثم أدخل الرقم واطلب الكود. "
                        "بدون ذلك قد يرفض التطبيق إرسال الكود أو يظهر "
                        "«تسجيل الدخول غير متوفر».\n" + _vpn_note)
                description = (
                    (description + "\n\n" if description else "")
                    + _vpn_note)
            is_visible = bool(prod.is_visible)
            item = _supplier_card(prod, rates, supplier_name)
            item["description"] = (
                _display_product_name(description) or "")
            item["description_full"] = item["description"]
            # v79: same unique server number as the folder page,
            # ranked among all siblings in the DB.
            await _renumber_server_cards(session, [item])
            item["description_html"] = _linkify_html(item["description"])
            item["share_url"] = str(request.url)
            _fid = getattr(prod, "folder_id", None)
            item["back_url"] = (
                f"/shop/folders/{supplier_id}/{_fid}" if _fid else None)
            item["summary"] = _product_summary(
                getattr(prod, "external_id", ""), description)
            item["buy"] = _supplier_buy_info(prod, rates)
            item["methods"] = await _wallet_methods(session)
            auth = await _auth_with_balance(session, auth, rates)
    except Exception:
        logger.exception("shop supplier detail failed")
        return _not_found(request, "تعذّر تحميل المنتج. حاول لاحقاً.")
    if not is_visible:
        # Hidden products are never linked from the catalog; a direct URL
        # must not open them either (unlike out-of-stock, which stays visible).
        return _not_found(request, "المنتج غير موجود.")
    _monitor_site(auth, "عرض منتج في الموقع", target=item["name"])
    return templates.TemplateResponse(
        request, "shop/detail.html",
        {"title": item["name"], "item": item,
         "error": _buy_error_text(request), "auth": auth,
         "seo": _seo_ctx(
             request, item["name"],
             f"{item['name']} — {item.get('description') or ''} السعر: "
             f"{item['prices'].get('yer') or item['prices'].get('usd') or ''} "
             "عبر منصة اليمن الإلكترونية.",
             item.get("image_url")), **ui},
    )


# ============================================================
# v61: supplier folder cards on the site (Bot Rise first).
# Folders render as navigation cards, products as product cards,
# same tree the bot walks (supplier_folders service, v59).
# Suppliers without folders never reach here: the catalog entry
# check redirects only when has_folders() is True.
# ============================================================

_FOLDER_ICONS = (
    ("واتساب", "💬"), ("whatsapp", "💬"),
    ("تيليجرام", "✈️"), ("telegram", "✈️"), ("نجوم", "⭐"),
    ("متابعين", "🚀"), ("رشق", "🚀"), ("smm", "🚀"),
    ("ألعاب", "🎮"), ("العاب", "🎮"), ("game", "🎮"),
    ("تفعيل", "📲"), ("أرقام", "📱"), ("ارقام", "📱"), ("sms", "📲"),
    ("حسابات", "👤"), ("رقمية", "💎"), ("اشتراكات", "🤖"),
    ("ذكاء", "🤖"), ("ai", "🤖"),
)


def _folder_icon(name):
    low = str(name or "").lower()
    for key, icon in _FOLDER_ICONS:
        if key in low:
            return icon
    return "📁"


def _fmt_usd_price(value):
    """USD display that never collapses a sub-cent price to $0.00."""
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return f"${value}"
    if amount == 0:
        return "$0.00"
    if abs(amount) < Decimal("0.01"):
        text = format(amount.normalize(), "f")
        return f"${text}"
    return f"${amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}"


def _folder_card(folder, count, supplier_id):
    return {
        "kind": "folder",
        "id": folder.id,
        "name": folder.name,
        "icon": getattr(folder, "icon", None) or _folder_icon(folder.name),
        "count": int(count or 0),
        "url": f"/shop/folders/{supplier_id}/{folder.id}",
    }


def _folder_product_card(prod, rates, supplier_name):
    """Product card for folder pages; sub-cent USD stays readable."""
    card = _supplier_card(prod, rates, supplier_name)
    usd = _fmt_usd_price(prod.selling_price)
    if usd is not None:
        card["prices"] = dict(card["prices"], usd=usd)
    return card


def _folder_breadcrumb(chain, supplier_id):
    return [
        {"name": f.name, "url": f"/shop/folders/{supplier_id}/{f.id}"}
        for f in chain
    ]


def _merged_folder_cards(child_folders, subtree, supplier_id):
    """v74: one card per folder name among siblings.

    Same-name duplicate folders (e.g. السعودية twice under
    WhatsApp) merge into one card: counts add up and the card
    opens the largest duplicate, whose page unions the products
    and children of every same-name sibling. No data is deleted.
    """
    groups = {}
    order = []
    for f in child_folders:
        key = _normalize_ar(f.name)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(f)
    cards = []
    for key in order:
        group = groups[key]
        rep = max(group, key=lambda f: subtree.get(f.id, 0))
        total = sum(subtree.get(f.id, 0) for f in group)
        cards.append(_folder_card(rep, total, supplier_id))
    return cards


async def shop_folders(request: Request):
    """Folder navigation cards + product cards for one supplier."""
    try:
        supplier_id = int(request.path_params["supplier_id"])
        folder_id = int(request.path_params.get("folder_id") or 0)
    except (KeyError, TypeError, ValueError):
        return RedirectResponse(url="/shop", status_code=302)
    try:
        page = max(1, int(request.query_params.get("page") or "1"))
    except ValueError:
        page = 1
    folder_q = (request.query_params.get("q") or "").strip()[:50]
    rates = await get_currency_rates()
    auth = _shop_auth(request)
    root_url = f"/shop/folders/{supplier_id}"
    all_products_url = f"/shop?supplier={supplier_id}&sort=name"
    try:
        from bot.misc.services.supplier_folders import (
            ancestors_of, children_of, folder_products, load_tree,
        )
        async with Database().session() as session:
            resp = await _maintenance_response(request, session)
            if resp is not None:
                return resp
            ui = await _site_ui_ctx(session)
            sup = await session.get(Supplier, supplier_id)
            if (sup is None or not sup.is_active
                    or getattr(sup, "is_hidden", False)):
                return RedirectResponse(url="/shop", status_code=302)
            supplier_name = sup.display_name or sup.name
            folders, subtree, _direct = await load_tree(session, supplier_id)
            if not folders:
                # No folders: the flat catalog is the right page.
                return RedirectResponse(
                    url=all_products_url, status_code=302)
            by_id = {f.id: f for f in folders}
            current = by_id.get(folder_id) if folder_id else None
            if folder_id and current is None:
                return RedirectResponse(url=root_url, status_code=302)
            # v74: same-name sibling folders are one logical
            # folder: children and products union across all of
            # them, and the card list shows the name once.
            if current is not None:
                sibling_ids = [
                    f.id for f in folders
                    if f.parent_id == current.parent_id
                    and _normalize_ar(f.name)
                    == _normalize_ar(current.name)
                ] or [folder_id]
            else:
                sibling_ids = []
            child_folders = []
            _seen_child = set()
            for _pid in (sibling_ids or [None]):
                for f in children_of(folders, _pid):
                    if (f.id not in _seen_child
                            and subtree.get(f.id, 0) > 0):
                        _seen_child.add(f.id)
                        child_folders.append(f)
            if folder_q:
                _qn = _normalize_ar(folder_q)
                child_folders = [
                    f for f in child_folders
                    if _qn in _normalize_ar(f.name)
                ]
            folder_cards = _merged_folder_cards(
                child_folders, subtree, supplier_id)
            # v93: خدمات أخرى folder hidden completely (user decision);
            # its products are already skipped by sync (v92).
            folder_cards = [
                c for c in folder_cards
                if "خدمات أخرى" not in str(c.get("name") or "")]
            # v281: sort folders by name, ignoring repeated
            # leading words (مشاهدات/متابعين...) so the
            # distinguishing part decides.
            _fsort = request.query_params.get("sort") or ""
            if _fsort == "name":
                def _fkey(c):
                    _n = _normalize_ar(str(c.get("name") or ""))
                    for _p in ("مشاهدات", "متابعين", "لايكات",
                               "اعضاء", "خدمات"):
                        if _n.startswith(_p):
                            _n = _n[len(_p):].strip(" -|")
                            break
                    return _n
                folder_cards = sorted(folder_cards, key=_fkey)
            product_cards, pagination = [], None
            # v77: search covers the whole subtree (root search covers
            # every folder, and a folder-name match like واتساب pulls
            # that folder's products); plain browsing stays direct.
            _name_matched = False
            if folder_q:
                _search_ids, _name_matched = _folder_search_ids(
                    folders, folder_q,
                    sibling_ids if current is not None else [])
            elif current is not None:
                _search_ids = sibling_ids or folder_id
            else:
                _search_ids = None
            if _search_ids:
                prods, p0, pages, total = await folder_products(
                    session, supplier_id, _search_ids,
                    page - 1, PAGE_SIZE,
                    q="" if _name_matched else folder_q)
                prods = await _s8_overlay_products(prods, session)
                product_cards = [
                    c for c in (
                        _folder_product_card(p, rates, supplier_name)
                        for p in prods
                        if _sellable_price(p.selling_price))
                    if not _is_hidden_card(c)
                ]
                # v79: unique server numbers across the whole
                # country group, stable across folder pages.
                await _renumber_server_cards(session, product_cards)
                if total > 0:
                    base = root_url + (
                        f"/{folder_id}" if folder_id else "")
                    _qs = f"&q={quote(folder_q)}" if folder_q else ""
                    pagination = {
                        "page": p0 + 1, "pages": pages, "total": total,
                        "prev_url": (
                            f"{base}?page={p0}{_qs}" if p0 > 0 else None),
                        "next_url": (
                            f"{base}?page={p0 + 2}{_qs}"
                            if p0 + 1 < pages else None),
                    }
            chain = ancestors_of(folders, folder_id) if current else []
            auth = await _auth_with_balance(session, auth, rates)
    except Exception:
        logger.exception("shop folders failed")
        return RedirectResponse(
            url=all_products_url, status_code=302)
    heading = current.name if current is not None else supplier_name
    if current is not None:
        parent_url = (
            f"/shop/folders/{supplier_id}/{current.parent_id}"
            if current.parent_id else root_url)
        subheading = "اختر قسماً فرعياً أو منتجاً"
    else:
        parent_url = None
        subheading = "اختر قسماً لتصفح منتجاته"
    if auth:
        _monitor_site(auth, "تصفح أقسام المورد", target=heading)
    return templates.TemplateResponse(
        request, "shop/folders.html",
        {"title": heading, "heading": heading, "subheading": subheading,
         "supplier_id": supplier_id, "supplier_name": supplier_name,
         "folder_cards": folder_cards, "product_cards": product_cards,
         "breadcrumb": _folder_breadcrumb(chain, supplier_id),
         "parent_url": parent_url, "root_url": root_url,
         "folder_q": folder_q,
         "search_url": root_url + (
             f"/{folder_id}" if folder_id else ""),
         "all_products_url": all_products_url,
         "pagination": pagination, "auth": auth, **ui},
    )


async def _shop_slash_redirect(request: Request):
    qs = ("?" + request.url.query) if request.url.query else ""
    return RedirectResponse(url=f"/shop{qs}", status_code=301)


async def _favicon(request: Request):
    """Serve the platform icon from bot/web/static/favicon.png."""
    path = os.path.join(os.path.dirname(__file__), "static", "favicon.png")
    if os.path.exists(path):
        return FileResponse(path, media_type="image/png")
    return Response(status_code=404)

async def _help_img(request: Request):
    """Serve a help-page screenshot from bot/web/static/help/. Only the
    exact screenshot names are served; anything that tries to leave the
    folder (or is not an image) is a 404."""
    name = request.path_params.get("name") or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    media = {"png": "image/png", "jpg": "image/jpeg",
             "jpeg": "image/jpeg", "webp": "image/webp",
             "svg": "image/svg+xml"}
    if (
        not name
        or "/" in name
        or "\\" in name
        or name.startswith(".")
        or ext not in media
    ):
        return Response(status_code=404)
    base_dir = os.path.realpath(os.path.join(os.path.dirname(__file__), "static", "help"))
    path = os.path.realpath(os.path.join(base_dir, name))
    if not path.startswith(base_dir + os.sep) or not os.path.exists(path):
        return Response(status_code=404)
    return FileResponse(path, media_type=media[ext])

async def _wallet_img(request: Request):
    """Serve a wallet logo from bot/web/static/wallets/<slug>.png.

    v72 visual recognition in pay panels. Only exact image names are
    served; a missing logo is a 404 and the template hides the img,
    leaving the colored name badge.
    """
    name = request.path_params.get("name") or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    media = {"png": "image/png", "jpg": "image/jpeg",
             "jpeg": "image/jpeg", "webp": "image/webp",
             "svg": "image/svg+xml"}
    if (
        not name
        or "/" in name
        or "\\" in name
        or name.startswith(".")
        or ext not in media
    ):
        return Response(status_code=404)
    base_dir = os.path.realpath(
        os.path.join(os.path.dirname(__file__), "static", "wallets"))
    path = os.path.realpath(os.path.join(base_dir, name))
    if not path.startswith(base_dir + os.sep) or not os.path.exists(path):
        return Response(status_code=404)
    return FileResponse(path, media_type=media[ext])


async def _flag_img(request: Request):
    """Serve a self-hosted flag from bot/web/static/flags/<cc>.png
    (v257: flagcdn is blocked for the owner, so flags ship with
    the site itself)."""
    name = (request.path_params.get("name") or "").lower()
    if len(name) != 6 or not name[:2].isalpha() \
            or not name.endswith(".png"):
        return Response(status_code=404)
    from bot.web.flags_data import FLAGS
    import base64 as _b64
    data = FLAGS.get(name[:2])
    if not data:
        return Response(status_code=404)
    return Response(content=_b64.b64decode(data),
                    media_type="image/png",
                    headers={"Cache-Control":
                             "public, max-age=604800"})


async def _brand_img(request: Request):
    """Serve a brand logo from bot/web/static/brands/<slug>.png.

    v73 fallback product image by brand name. A missing logo is a
    404 and the template hides the img, leaving the letter badge.
    """
    name = request.path_params.get("name") or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    media = {"png": "image/png", "jpg": "image/jpeg",
             "jpeg": "image/jpeg", "webp": "image/webp",
             "svg": "image/svg+xml"}
    if (
        not name
        or "/" in name
        or "\\" in name
        or name.startswith(".")
        or ext not in media
    ):
        return Response(status_code=404)
    base_dir = os.path.realpath(
        os.path.join(os.path.dirname(__file__), "static", "brands"))
    path = os.path.realpath(os.path.join(base_dir, name))
    if not path.startswith(base_dir + os.sep) or not os.path.exists(path):
        return Response(status_code=404)
    return FileResponse(path, media_type=media[ext])


# --- Shop login (Telegram Login Widget) -------------------------------------
# The widget (base.html) redirects here with the Telegram user data.
# Verification follows core.telegram.org/widgets/login: the data-check-string
# is all fields except hash, sorted by key, joined with newlines; the key is
# SHA256(bot token); the digest is HMAC-SHA256. The login state lives in a
# separate signed cookie (30 days) so it does not touch the admin panel
# session (30 minutes) or the bot handlers.
_AUTH_COOKIE = "shop_auth"
_AUTH_MAX_AGE = 30 * 24 * 3600
_AUTH_SALT = "shop-auth"


def _auth_signer():
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(EnvKeys.SECRET_KEY, salt=_AUTH_SALT)


def _shop_auth(request):
    """Read the signed shop cookie: {"tid": telegram_id, "name": ...}."""
    raw = request.cookies.get(_AUTH_COOKIE)
    if not raw:
        return None
    try:
        data = _auth_signer().loads(raw, max_age=_AUTH_MAX_AGE)
    except Exception:
        return None
    try:
        tid = int(data.get("tid"))
    except (TypeError, ValueError, AttributeError):
        return None
    name = (data.get("name") or "").strip()
    if not name:
        name = f"user {tid}"
    return {"telegram_id": tid, "name": name, "balance": None}


def _profile_balance(usd_value, rates):
    """Balance display exactly like the bot's profile.

    The bot's profile rounds YER half-up (not ceiling) and derives SAR from
    the YER value (/ sar_to_yer) — not USD x usd_to_sar. convert_price does
    the opposite (SAR from USD, YER ceiling), which is why the site showed
    540003 / 3855.72 while the bot showed 540002 / 3857.16 for the same
    $1009.35. Product prices keep using convert_price; only the balance
    display changes. The balance itself is stored to 10dp, so YER/SAR are
    computed from the full value (a 10dp balance is NOT pre-rounded to 2dp);
    only the USD figure shown is rounded to 2dp.
    """
    usd_full = Decimal(str(usd_value)).quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
    usd = usd_full.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    usd_to_yer = Decimal(str(rates.get("usd_to_yer") or 535))
    sar_to_yer = Decimal(str(rates.get("sar_to_yer") or 140))
    yer = int((usd_full * usd_to_yer).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    sar = (Decimal(yer) / sar_to_yer).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {"usd": usd, "sar": sar, "yer": yer}


async def _auth_with_balance(session, auth, rates):
    """Attach the bot balance (same users table) to the auth dict."""
    if auth is None:
        return None
    try:
        user = await session.get(User, auth["telegram_id"])
    except Exception:
        return auth
    if user is None:
        return auth
    prices = _profile_balance(user.balance or 0, rates)
    auth["balance"] = {
        "usd": "$" + str(prices["usd"]),
        "sar": str(prices["sar"]) + " ريال سعودي",
        "yer": str(prices["yer"]) + " ريال يمني",
        "raw_usd": str(user.balance or 0),
        "raw_sar": str(prices["sar"]),
        "raw_yer": str(prices["yer"]),
    }
    return auth


def _verify_telegram_login(params):
    """Verify Telegram Login Widget data. Returns {"telegram_id", "name"}."""
    data = dict(params)
    received_hash = data.pop("hash", None)
    if not received_hash:
        return None
    try:
        auth_date = int(data.get("auth_date") or 0)
        tid = int(data.get("id"))
    except (TypeError, ValueError):
        return None
    if time.time() - auth_date > 86400:
        return None
    check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret = hashlib.sha256(EnvKeys.TOKEN.encode()).digest()
    digest = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(digest, received_hash):
        return None
    first = (data.get("first_name") or "").strip()
    last = (data.get("last_name") or "").strip()
    username = (data.get("username") or "").strip()
    name = (first + " " + last).strip() or username or f"user {tid}"
    return {"telegram_id": tid, "name": name}


async def shop_auth_telegram(request: Request):
    verified = _verify_telegram_login(request.query_params)
    if verified is None:
        logger.warning("shop telegram login failed: bad hash or stale auth_date")
        return _not_found(request, "تعذّر تسجيل الدخول. حاول مجدداً.")
    tid = verified["telegram_id"]
    try:
        async with Database().session() as session:
            user = await session.get(User, tid)
            if user is None:
                session.add(User(telegram_id=tid, language_code="ar"))
                await session.commit()
            if await _site_blocked(session, tid):
                return _not_found(request, _SITE_BLOCK_MESSAGE)
    except Exception:
        logger.exception("shop telegram login failed")
        return _not_found(request, "تعذّر تسجيل الدخول. حاول لاحقاً.")
    resp = RedirectResponse(
        url=_safe_next_path(request.cookies.get("shop_next")) or "/shop",
        status_code=302)
    resp.delete_cookie("shop_next", path="/")
    token = _auth_signer().dumps({"tid": tid, "name": verified["name"]})
    resp.set_cookie(
        _AUTH_COOKIE, token, max_age=_AUTH_MAX_AGE, path="/",
        httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax",
    )
    resp.delete_cookie("shop_admin", path="/shop")
    resp.delete_cookie("shop_admin", path="/")
    _monitor_site({"telegram_id": tid, "name": verified["name"]}, "سجّل دخول للموقع عبر تليجرام" + _guest_suffix(request), username=request.query_params.get("username"))
    return resp


async def shop_auth_logout(request: Request):
    auth = _shop_auth(request)
    _monitor_site(auth, "سجّل خروج من الموقع")
    resp = RedirectResponse(url="/shop", status_code=302)
    resp.delete_cookie(_AUTH_COOKIE, path="/")
    # v217: customer logout also ends the separate settings-admin session,
    # so admin tools (e.g. offers composer) never stay visible to a guest.
    resp.delete_cookie("shop_admin", path="/shop")
    resp.delete_cookie("shop_admin", path="/")
    return resp

# --- Shop login (email magic link + Google) -----------------------------------
# v12: customers without Telegram can log in with an email magic link (no
# password) or with Google (one tap). Their accounts are rows in the SAME
# users table with a negative telegram_id (real Telegram ids are positive,
# so they can never collide) + the email column; every money path
# (balance, Operations, TopUpRequest, orders) keys off telegram_id, so it
# works unchanged for them. Linking to a Telegram account later is possible
# (same email), but not built yet.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_MAGIC_MAX_AGE = 1800
_GOOGLE_STATE_MAX_AGE = 600
_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
_GOOGLE_SCOPES = "openid email profile"


def _env_str(key):
    return (os.environ.get(key) or "").strip()


def _google_configured():
    return bool(_env_str("GOOGLE_CLIENT_ID") and _env_str("GOOGLE_CLIENT_SECRET"))


def _mail_configured():
    return bool(_env_str("BREVO_API_KEY") and _env_str("SHOP_MAIL_USER"))


def _magic_signer():
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(EnvKeys.SECRET_KEY, salt="shop-magic-link")


def _google_state_signer():
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(EnvKeys.SECRET_KEY, salt="shop-google-state")


def _issue_auth_cookie(tid, name):
    return _auth_signer().dumps({"tid": tid, "name": name})


_NEXT_COOKIE = "shop_next"


def _safe_next_path(raw):
    """Only same-site shop paths may be a post-login destination."""
    path = str(raw or "").strip()
    if (path.startswith("/shop/") and "\\" not in path
            and "://" not in path and len(path) <= 300):
        return path
    return ""


def _login_redirect(tid, name, request=None):
    dest = "/shop"
    if request is not None:
        dest = _safe_next_path(
            request.cookies.get(_NEXT_COOKIE)) or "/shop"
    resp = RedirectResponse(url=dest, status_code=302)
    resp.set_cookie(
        _AUTH_COOKIE, _issue_auth_cookie(tid, name), max_age=_AUTH_MAX_AGE, path="/",
        httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax",
    )
    resp.delete_cookie("shop_admin", path="/shop")
    resp.delete_cookie("shop_admin", path="/")
    if request is not None:
        resp.delete_cookie(_NEXT_COOKIE, path="/")
    return resp


async def _find_or_create_email_user(session, email):
    """Find the users row for an email, or create one (negative telegram_id)."""
    email = (email or "").strip().lower()
    try:
        _linked = (await session.execute(text(
            "SELECT telegram_id FROM users WHERE linked_email=:e"), {"e": email})).scalar()
    except Exception:
        _linked = None
    if _linked:
        row = (await session.execute(
            select(User).where(User.telegram_id == _linked))).scalars().first()
        if row is not None:
            return row
    row = (await session.execute(
        select(User).where(User.email == email)
    )).scalars().first()
    if row is not None:
        return row
    for _attempt in range(2):
        lowest = (await session.execute(
            select(sa_func.min(User.telegram_id))
        )).scalar()
        new_id = (lowest - 1) if (lowest is not None and lowest <= 0) else -1
        row = User(telegram_id=new_id, email=email, language_code="ar")
        session.add(row)
        try:
            await session.commit()
            return row
        except IntegrityError:
            await session.rollback()
            row = (await session.execute(
                select(User).where(User.email == email)
            )).scalars().first()
            if row is not None:
                return row
    raise RuntimeError("could not create email user")


def _send_magic_link(to_email, link):
    """Send the magic-link email via Brevo's HTTPS API. Returns True on success.

    Render's free plan blocks outbound SMTP (ports 25/465/587), so Gmail
    SMTP can never work from the service — this API goes over HTTPS (443).
    The sender is the store's Gmail (SHOP_MAIL_USER), verified once in Brevo.
    """
    api_key = _env_str("BREVO_API_KEY")
    sender = _env_str("SHOP_MAIL_USER")
    if not api_key or not sender:
        return False
    body = (
        "مرحباً،\n\n"
        "للدخول إلى متجر منصة اليمن الإلكترونية اضغط الرابط التالي (صالح 30 دقيقة):\n"
        f"{link}\n\n"
        "إن لم تطلب هذا الرابط فتجاهل هذه الرسالة.\n\n"
        "====================\n\n"
        "Hello,\n\n"
        "To sign in to Yemen Subscriptions store, click the link below (valid for 30 minutes):\n"
        f"{link}\n\n"
        "If you did not request this link, ignore this email.\n"
    )
    payload = json.dumps({
        "sender": {"name": "منصة اليمن الإلكترونية", "email": sender},
        "to": [{"email": to_email}],
        "subject": "رابط الدخول إلى منصة اليمن الإلكترونية",
        "textContent": body,
    }).encode("utf-8")
    req = urllib.request.Request("https://api.brevo.com/v3/smtp/email", data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    req.add_header("api-key", api_key)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.status
    except Exception:
        logger.exception("shop magic-link email failed")
        return False
    if 200 <= status < 300:
        return True
    logger.warning("shop magic-link email failed: Brevo status %s", status)
    return False


def _google_exchange_code(code, redirect_uri):
    """Exchange an auth code for tokens. Returns the access token or None."""
    body = urlencode({
        "code": code,
        "client_id": _env_str("GOOGLE_CLIENT_ID"),
        "client_secret": _env_str("GOOGLE_CLIENT_SECRET"),
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }).encode()
    req = urllib.request.Request(_GOOGLE_TOKEN_URL, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        logger.exception("shop google token exchange failed")
        return None
    return (data.get("access_token") or None) if isinstance(data, dict) else None


def _google_userinfo(access_token):
    """Fetch the Google profile. Returns (email, name, verified) or None."""
    req = urllib.request.Request(_GOOGLE_USERINFO_URL, method="GET")
    req.add_header("Authorization", "Bearer " + access_token)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        logger.exception("shop google userinfo failed")
        return None
    if not isinstance(data, dict):
        return None
    email = (data.get("email") or "").strip().lower()
    if not email or not _EMAIL_RE.match(email):
        return None
    if data.get("email_verified") is not True:
        return None
    name = (data.get("name") or "").strip() or email.split("@")[0]
    return (email, name, True)


def _login_page(request, error=None, sent=False, ui=None):
    return templates.TemplateResponse(request, "shop/login.html", {
        "auth": _shop_auth(request),
        "google_ok": _google_configured(),
        "mail_ok": _mail_configured(),
        "error": error,
        "sent": sent,
        **(ui or {}),
    })


# --- Shop settings page (v29): private /shop/settings, username+password.
# Credentials come from env vars; the password is never stored in code.
# SHOP_ADMIN_USER (default "foad8920"), SHOP_ADMIN_PASSWORD (required).
def _shop_admin_password():
    return os.environ.get("SHOP_ADMIN_PASSWORD") or ""


def _shop_admin_user():
    return os.environ.get("SHOP_ADMIN_USER") or "foad8920"


def _shop_admin_cookie_value():
    pw = _shop_admin_password()
    if not pw:
        return ""
    user = _shop_admin_user()
    sig = hmac.new(pw.encode(), user.encode(), hashlib.sha256).hexdigest()
    return user + ":" + sig


def _is_shop_admin(request):
    # v218: the owner signed in as a customer with his own Telegram
    # account IS the admin — no second settings password. Customer
    # logout (v217) clears both cookies, so signing back in with
    # Telegram must restore admin on its own. Ordinary customers,
    # guests and email customers (negative id) are never admins.
    # _topup_admin_ids is defined later in this module; the name is
    # resolved at call time, after the module has fully loaded.
    try:
        auth = _shop_auth(request)
    except Exception:
        auth = None
    if auth:
        try:
            tid = int(auth.get("telegram_id"))
        except (TypeError, ValueError, AttributeError):
            tid = 0
        if tid > 0:
            try:
                if tid in _topup_admin_ids():
                    return True
            except Exception:
                pass
    # v242: a signed-in customer who is not an admin never inherits
    # admin tools from a leftover settings cookie on the same browser
    # (offers composer appeared for a test customer account). The
    # settings cookie only counts with no customer identity; the
    # owner signs in with his own Telegram account for admin.
    if auth:
        return False
    # Second path, unchanged: the settings username/password cookie.
    pw = _shop_admin_password()
    if not pw:
        return False
    cookie = request.cookies.get("shop_admin") or ""
    if ":" not in cookie:
        return False
    user, sig = cookie.split(":", 1)
    if user != _shop_admin_user():
        return False
    expected = hmac.new(pw.encode(), user.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.encode("utf-8"), expected.encode("utf-8"))


async def _is_shop_admin_async(request):
    """Sync fast paths (env admin ids, settings cookie) plus the panel
    role: a Telegram-signed-in user whose DB role (users.role_id ->
    roles.permissions, managed in the control panel under
    "الأدوار والصلاحيات") carries any admin permission beyond USE is a
    shop admin, mirroring the bot's own has_any_admin_perm. Role reads
    go through the bot middleware cache (5 min TTL; panel edits call
    invalidate_auth_caches/flush_all_role_caches, so appointing or
    revoking a role in the panel takes effect at once in-process and
    within the cache TTL at worst). All call sites are async handlers.
    """
    if _is_shop_admin(request):
        return True
    try:
        auth = _shop_auth(request)
        tid = int(auth.get("telegram_id")) if auth else 0
    except Exception:
        return False
    if tid <= 0:
        return False
    try:
        from bot.middleware.security import get_role_cached
        from bot.database.models.main import Permission
        perms = await get_role_cached(tid)
        return Permission.has_any_admin_perm(int(perms or 0))
    except Exception:
        return False


_SITE_TABLES_ENSURED = False
_SITE_TABLES_LOCK = asyncio.Lock()


async def _ensure_site_tables(session):
    global _SITE_TABLES_ENSURED
    if _SITE_TABLES_ENSURED:
        return
    async with _SITE_TABLES_LOCK:
        if _SITE_TABLES_ENSURED:
            return
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_settings "
            "(name TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')"))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_hero_slides "
            "(id SERIAL PRIMARY KEY, image BYTEA NOT NULL, mime TEXT NOT NULL, "
            "title TEXT NOT NULL DEFAULT '', link_url TEXT NOT NULL DEFAULT '', "
            "duration_sec INTEGER NOT NULL DEFAULT 0, "
            "sort_order INTEGER NOT NULL DEFAULT 0, "
            "is_active INTEGER NOT NULL DEFAULT 1)"))
        await session.execute(text(
            "ALTER TABLE site_hero_slides "
            "ADD COLUMN IF NOT EXISTS mobile_image BYTEA"))
        await session.execute(text(
            "ALTER TABLE site_hero_slides "
            "ADD COLUMN IF NOT EXISTS mobile_mime TEXT NOT NULL DEFAULT ''"))
        await session.execute(text(
            "ALTER TABLE site_hero_slides "
            "ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT now()"))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS local_categories "
            "(id SERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
            "icon TEXT NOT NULL DEFAULT '📂', "
            "color TEXT NOT NULL DEFAULT '', "
            "sort_order INTEGER NOT NULL DEFAULT 0, "
            "is_active BOOLEAN NOT NULL DEFAULT TRUE, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        await session.execute(text(
            "ALTER TABLE local_categories "
            "ADD COLUMN IF NOT EXISTS parent TEXT NOT NULL DEFAULT ''"))
        await session.execute(text(
            "ALTER TABLE local_categories "
            "ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT ''"))
        await session.execute(text(
            "ALTER TABLE supplier_products ADD COLUMN IF NOT EXISTS "
            "display_supplier_id INTEGER"))
        await session.execute(text(
            "UPDATE supplier_products SET category="
            "'أرقام التفعيل / WhatsApp / 🇨🇦 كندا' "
            "WHERE category='أرقام التفعيل / WhatsApp/كندا'"))
        await session.execute(text(
            "UPDATE local_categories SET name='🇨🇦 كندا' "
            "WHERE name='كندا' AND parent='أرقام التفعيل / WhatsApp'"))
        # v250: known activation subcategories under أرقام تفعيل
        # (owner adds any others himself from the panel).
        for _i, (_n, _ic) in enumerate((
                ("تيليجرام", "✈️"), ("واتساب", "💬"), ("قوقل", "🔍"),
                ("فيسبوك", "📘"), ("إنستغرام", "📸"),
                ("تيك توك", "🎵"), ("ChatGPT", "🤖"),
                ("تويتر/X", "🐦"), ("ديسكورد", "🎮"),
                ("سناب شات", "👻"), ("فايبر", "📞"),
                ("سيغنال", "🔒"), ("مايكروسوفت", "🪟"),
                ("آبل", "🍎"), ("أمازون", "📦"))):
            await session.execute(text(
                "INSERT INTO local_categories "
                "(name, icon, parent, sort_order) "
                "SELECT :n, :ic, 'أرقام تفعيل', :i "
                "WHERE EXISTS (SELECT 1 FROM local_categories "
                "WHERE name = 'أرقام تفعيل') "
                "ON CONFLICT (name) DO NOTHING"),
                {"n": _n, "ic": _ic, "i": _i})
        # v270: group boost subcategories by platform under
        # المشاهدات والمتابعين (فيسبوك/تيليجرام/...), idempotent.
        _plats = (
            ("خدمات فيسبوك", "📘", ("فيسبوك", "facebook")),
            ("خدمات تيليجرام", "✈️", ("تيليجرام", "تلجرام", "تليجرام", "تلغرام", "تيليغرام", "telegram")),
            ("خدمات إنستغرام", "📸", ("انستجرام", "إنستجرام", "انستغرام", "إنستغرام", "انستقرام", "إنستقرام", "انستا", "إنستا", "instagram", "insta")),
            ("خدمات تيك توك", "🎵", ("تيك توك", "تيكتوك", "tiktok")),
            ("خدمات يوتيوب", "▶️", ("يوتيوب", "youtube")),
            ("خدمات تويتر/X", "🐦", ("تويتر", "twitter")),
            ("خدمات واتساب", "💬", ("واتساب", "whatsapp")),
            ("خدمات سناب شات", "👻", ("سناب", "snapchat")),
            ("خدمات ديسكورد", "🎮", ("ديسكورد", "discord")),
            ("خدمات تويتش", "🎮", ("تويتش", "twitch")),
            ("خدمات لينكدإن", "💼", ("لينكد", "linkedin")),
            ("خدمات سبوتيفاي", "🎧", ("سبوتيفاي", "spotify")),
            ("شحن ألعاب", "🎮", ("بوبجي", "ببجي", "فري فاير", "فريفاير", "pubg", "free fire", "freefire")),
        )
        _rows = (await session.execute(text(
            "SELECT name FROM local_categories "
            "WHERE parent LIKE '%مشاهدات%' "
            "OR parent = 'خدمات أخرى متنوعة'"))).fetchall()
        for _i, (_pn, _pic, _keys) in enumerate(_plats):
            _match = [r[0] for r in _rows
                      if r[0] != _pn and any(
                          k in r[0].lower() for k in _keys)]
            if not _match:
                continue
            await session.execute(text(
                "INSERT INTO local_categories "
                "(name, icon, parent, sort_order) "
                "VALUES (:n, :ic, (SELECT name FROM local_categories WHERE name LIKE '%مشاهدات%' ORDER BY id LIMIT 1), :i) "
                "ON CONFLICT (name) DO NOTHING"),
                {"n": _pn, "ic": _pic, "i": _i})
            for _cn in _match:
                await session.execute(text(
                    "UPDATE local_categories SET parent = :p "
                    "WHERE name = :n "
                    "AND (parent LIKE '%مشاهدات%' "
                    "OR parent = 'خدمات أخرى متنوعة')"),
                    {"p": _pn, "n": _cn})
        # v270b: everything else -> خدمات أخرى متنوعة
        _left = (await session.execute(text(
            "SELECT name FROM local_categories "
            "WHERE parent LIKE '%مشاهدات%' "
            "AND name NOT LIKE 'خدمات %' "
            "AND name != 'شحن ألعاب'"))).fetchall()
        if _left:
            await session.execute(text(
                "INSERT INTO local_categories "
                "(name, icon, parent, sort_order) "
                "VALUES ('خدمات أخرى متنوعة', '🧩', "
                "(SELECT name FROM local_categories WHERE name LIKE '%مشاهدات%' ORDER BY id LIMIT 1), 99) "
                "ON CONFLICT (name) DO NOTHING"))
            for _r in _left:
                await session.execute(text(
                    "UPDATE local_categories "
                    "SET parent = 'خدمات أخرى متنوعة' "
                    "WHERE name = :n "
                    "AND (parent LIKE '%مشاهدات%' "
                    "OR parent = 'خدمات أخرى متنوعة')"),
                    {"n": _r[0]})
        # v274: hide absurd-price separator services already synced
        await session.execute(text(
            "UPDATE supplier_products SET is_visible = FALSE, "
            "is_available = FALSE "
            "WHERE external_id LIKE 'smm-%' "
            "AND (cost_price > 1000 "
            "OR selling_price > 1000)"))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_messages "
            "(id SERIAL PRIMARY KEY, user_id BIGINT NOT NULL, "
            "user_name TEXT NOT NULL DEFAULT '', "
            "sender TEXT NOT NULL DEFAULT 'customer', "
            "body TEXT NOT NULL, is_read INTEGER NOT NULL DEFAULT 0, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        await session.execute(text(
            "ALTER TABLE site_support_messages "
            "ADD COLUMN IF NOT EXISTS image BYTEA"))
        await session.execute(text(
            "ALTER TABLE site_support_messages "
            "ADD COLUMN IF NOT EXISTS image_mime TEXT NOT NULL DEFAULT ''"))
        await session.execute(text(
            "ALTER TABLE site_support_messages "
            "ADD COLUMN IF NOT EXISTS reaction TEXT NOT NULL DEFAULT ''"))
        # v208 ticks: is_delivered defaults to 1 so every pre-existing
        # row keeps its old state (unread = grey double tick, read =
        # blue); new inserts set 0 explicitly = single grey tick
        # until the other side's page actually receives the message.
        await session.execute(text(
            "ALTER TABLE site_support_messages "
            "ADD COLUMN IF NOT EXISTS is_delivered "
            "INTEGER NOT NULL DEFAULT 1"))
        # v207: WhatsApp-style support (labels, two-level block, pins).
        # Additive only; created automatically like the rest of the
        # site tables, nothing existing is altered or deleted.
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_labels "
            "(id SERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
            "icon TEXT NOT NULL DEFAULT '📌', "
            "color TEXT NOT NULL DEFAULT '#0f766e', "
            "sort_order INTEGER NOT NULL DEFAULT 0, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_user_labels "
            "(user_id BIGINT NOT NULL, label_id INTEGER NOT NULL, "
            "PRIMARY KEY (user_id, label_id))"))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_blocks "
            "(user_id BIGINT PRIMARY KEY, kind TEXT NOT NULL, "
            "reason TEXT NOT NULL DEFAULT '', until TIMESTAMPTZ, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_pins "
            "(user_id BIGINT PRIMARY KEY, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        # v208: real presence/typing, one light row per
        # actor+conversation. Additive only.
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_presence "
            "(actor TEXT NOT NULL, user_id BIGINT NOT NULL, "
            "last_seen TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "typing_until TIMESTAMPTZ, "
            "is_online INTEGER NOT NULL DEFAULT 1, "
            "PRIMARY KEY (actor, user_id))"))
        await session.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_support_msg_user "
            "ON site_support_messages (user_id, id DESC)"))
        # v209 audit fix: client idempotency key so a double tap /
        # network retry can never create two messages or two alerts.
        # Additive only; legacy rows keep '' and are never deduped.
        await session.execute(text(
            "ALTER TABLE site_support_messages "
            "ADD COLUMN IF NOT EXISTS client_key "
            "TEXT NOT NULL DEFAULT ''"))
        await session.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "idx_support_msg_client_key "
            "ON site_support_messages (user_id, sender, client_key) "
            "WHERE client_key <> ''"))
        # v214: product shortcuts + auto replies. Additive only:
        # product_ref/mode point at the live product (prices are
        # resolved at render time), auto_kind marks auto replies
        # ('welcome:3' = kind:rule id). Legacy rows keep ''.
        for _col_sql in (
            "ALTER TABLE site_support_messages "
            "ADD COLUMN IF NOT EXISTS product_ref "
            "TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE site_support_messages "
            "ADD COLUMN IF NOT EXISTS product_mode "
            "TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE site_support_messages "
            "ADD COLUMN IF NOT EXISTS auto_kind "
            "TEXT NOT NULL DEFAULT ''",
        ):
            await session.execute(text(_col_sql))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_autoreplies "
            "(id SERIAL PRIMARY KEY, kind TEXT NOT NULL, "
            "body TEXT NOT NULL, "
            "is_active INTEGER NOT NULL DEFAULT 1, "
            "delay_minutes INTEGER NOT NULL DEFAULT 10, "
            "start_time TEXT NOT NULL DEFAULT '23:30', "
            "end_time TEXT NOT NULL DEFAULT '08:30', "
            "sort_order INTEGER NOT NULL DEFAULT 0, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        # v237: admin canned replies (ready-made answers the admin
        # inserts into the composer and edits before sending).
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_canned "
            "(id SERIAL PRIMARY KEY, title TEXT NOT NULL, "
            "body TEXT NOT NULL, "
            "sort_order INTEGER NOT NULL DEFAULT 0, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        _canned_seeded = (await session.execute(text(
            "SELECT value FROM site_settings "
            "WHERE name = 'support_canned_seeded'"))).first()
        if not _canned_seeded:
            for _i, (_t, _b) in enumerate([
                    ("ترحيب",
                     "أهلاً {name} 🌹 كيف أقدر أخدمك اليوم؟"),
                    ("اطلب صورة السند",
                     "تمام {name}، ارفع صورة السند هنا عشان نراجع "
                     "التحويل ونكمل طلبك 🌹"),
                    ("جارٍ التفعيل",
                     "طلبك قيد التفعيل الآن {name}، بنرسل لك "
                     "البيانات فور ما تجهز إن شاء الله ⏳"),
                    ("تم التسليم",
                     "تم تسليم طلبك {name} ✅ جرّبه وقل لنا إذا "
                     "واجهت أي مشكلة، شكراً لثقتك 🌹"),
                    ("اعتذار عن التأخير",
                     "نعتذر عن التأخير {name} 🙏 رسالتك عندنا "
                     "وبنرد عليك فور توفر المشرف.")]):
                await session.execute(text(
                    "INSERT INTO site_support_canned "
                    "(title, body, sort_order) VALUES (:t, :b, :so)"),
                    {"t": _t, "b": _b, "so": _i})
            await session.execute(text(
                "INSERT INTO site_settings (name, value) "
                "VALUES ('support_canned_seeded', '1') "
                "ON CONFLICT (name) DO NOTHING"))
        # v240: admin balance-edit idempotency claims. One row per
        # confirmed edit; a double tap / retry with the same
        # client_key collapses to a single balance movement.
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_admin_balance_ops "
            "(client_key TEXT PRIMARY KEY, user_id BIGINT NOT NULL, "
            "delta_usd NUMERIC(20, 10) NOT NULL, "
            "reason TEXT NOT NULL DEFAULT '', "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        # v215: customer reply notifications. Additive only:
        # push subscriptions per customer device + one throttle
        # row per customer. VAPID keys live in site_settings
        # (generated once at runtime, never in code).
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_push_subs "
            "(id SERIAL PRIMARY KEY, user_id BIGINT NOT NULL, "
            "endpoint TEXT NOT NULL UNIQUE, "
            "p256dh TEXT NOT NULL, auth TEXT NOT NULL, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "last_seen TIMESTAMPTZ NOT NULL DEFAULT now())"))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_support_notify_state "
            "(user_id BIGINT PRIMARY KEY, "
            "last_notified_at TIMESTAMPTZ, "
            "last_msg_id BIGINT NOT NULL DEFAULT 0)"))
        # v216: offers channel (public, admin posts only).
        # Additive only; images follow the support-image mechanism
        # (compressed on the sender device, stored as BYTEA).
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_offers "
            "(id SERIAL PRIMARY KEY, "
            "body TEXT NOT NULL DEFAULT '', "
            "image BYTEA, image_mime TEXT NOT NULL DEFAULT '', "
            "product_ref TEXT NOT NULL DEFAULT '', "
            "coupon TEXT NOT NULL DEFAULT '', "
            "coupon_enabled INTEGER NOT NULL DEFAULT 1, "
            "status TEXT NOT NULL DEFAULT 'published', "
            "is_pinned INTEGER NOT NULL DEFAULT 0, "
            "publish_at TIMESTAMPTZ, expires_at TIMESTAMPTZ, "
            "views BIGINT NOT NULL DEFAULT 0, "
            "buy_clicks BIGINT NOT NULL DEFAULT 0, "
            "soldout_since TIMESTAMPTZ, "
            "duration_hours INTEGER, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        await session.execute(text(
            "ALTER TABLE site_offers ADD COLUMN IF NOT EXISTS "
            "coupon_enabled INTEGER NOT NULL DEFAULT 1"))
        # v230: when a live offer's product stock hit zero; the
        # offer hides from customers and is deleted after 24h
        # unless stock returns (see _offers_soldout_sweep).
        await session.execute(text(
            "ALTER TABLE site_offers ADD COLUMN IF NOT EXISTS "
            "soldout_since TIMESTAMPTZ"))
        # v230: quick offer duration (24/48/168h from publish
        # moment; NULL = manual/no expiry as before).
        await session.execute(text(
            "ALTER TABLE site_offers ADD COLUMN IF NOT EXISTS "
            "duration_hours INTEGER"))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_offer_reactions "
            "(offer_id BIGINT NOT NULL, visitor_key TEXT NOT NULL, "
            "kind TEXT NOT NULL, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "PRIMARY KEY (offer_id, visitor_key, kind))"))
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_offer_views "
            "(offer_id BIGINT NOT NULL, visitor_key TEXT NOT NULL, "
            "day TEXT NOT NULL, "
            "PRIMARY KEY (offer_id, visitor_key, day))"))
        _ar_seeded = (await session.execute(text(
            "SELECT value FROM site_settings "
            "WHERE name = 'support_autoreplies_seeded'"))).first()
        if not _ar_seeded:
            for _i, (_k, _b, _dm, _st, _en) in enumerate([
                    ("welcome",
                     "أهلاً بك في منصة اليمن الإلكترونية 🌹 وصلتنا "
                     "رسالتك، وسيرد عليك المشرف قريباً إن شاء الله. "
                     "اكتب طلبك كاملاً عشان نخدمك بسرعة.",
                     10, "23:30", "08:30"),
                    ("delay",
                     "نعتذر عن التأخير 🙏 رسالتك عند المشرف وسيرد "
                     "عليك فور توفره.",
                     10, "23:30", "08:30"),
                    ("offhours",
                     "انتهى دوام اليوم 🌙 رسالتك محفوظة عندنا، "
                     "وسنرد عليك مع بدء الدوام صباحاً إن شاء الله. "
                     "شكراً لثقتك.",
                     10, "23:30", "08:30")]):
                await session.execute(text(
                    "INSERT INTO site_support_autoreplies "
                    "(kind, body, delay_minutes, start_time, "
                    "end_time, sort_order) "
                    "VALUES (:k, :b, :dm, :st, :en, :so)"),
                    {"k": _k, "b": _b, "dm": _dm, "st": _st,
                     "en": _en, "so": _i})
            await session.execute(text(
                "INSERT INTO site_settings (name, value) "
                "VALUES ('support_autoreplies_seeded', '1') "
                "ON CONFLICT (name) DO NOTHING"))
        _seeded = (await session.execute(text(
            "SELECT value FROM site_settings "
            "WHERE name = 'support_labels_seeded'"))).first()
        if not _seeded:
            for _i, (_n, _ic, _c) in enumerate([
                    ("عميل مميز", "⭐", "#b8860b"),
                    ("عميل دائم", "🔁", "#5b8c5a"),
                    ("مشكوك فيه", "⚠️", "#d92d20"),
                    ("لا يدفع", "💸", "#b54708"),
                    ("عميل جديد", "🌱", "#1d7fb8"),
                    ("جملة", "📦", "#1d3557")]):
                await session.execute(text(
                    "INSERT INTO site_support_labels "
                    "(name, icon, color, sort_order) "
                    "VALUES (:n, :i, :c, :so) "
                    "ON CONFLICT (name) DO NOTHING"),
                    {"n": _n, "i": _ic, "c": _c, "so": _i})
            await session.execute(text(
                "INSERT INTO site_settings (name, value) "
                "VALUES ('support_labels_seeded', '1') "
                "ON CONFLICT (name) DO NOTHING"))
        # Catalog/search indexes; savepoint so a schema surprise can
        # never break site-table setup or the shop.
        for _idx_sql in (
            "CREATE INDEX IF NOT EXISTS idx_sp_catalog "
            "ON supplier_products (is_visible, show_in_local, supplier_id)",
            "CREATE INDEX IF NOT EXISTS idx_sp_sms_siblings "
            "ON supplier_products (supplier_id, external_id) "
            "WHERE external_id LIKE 'sms-%'",
            "CREATE INDEX IF NOT EXISTS idx_sp_category "
            "ON supplier_products (category) WHERE is_visible",
        ):
            try:
                async with session.begin_nested():
                    await session.execute(text(_idx_sql))
            except Exception:
                logger.debug("catalog index skipped: %s", _idx_sql,
                             exc_info=True)
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS site_service_buttons "
            "(id SERIAL PRIMARY KEY, label TEXT NOT NULL, query TEXT NOT NULL, "
            "sort_order INTEGER NOT NULL DEFAULT 0, is_active INTEGER NOT NULL DEFAULT 1)"))
        await session.commit()
        count = (await session.execute(
            text("SELECT COUNT(*) FROM site_service_buttons"))).scalar() or 0
        if count == 0:
            seeds = ["ChatGPT", "Gemini", "Claude", "CapCut", "Canva", "Spotify",
                     "YouTube Premium", "Telegram", "TikTok", "Zoom", "Adobe",
                     "Discord", "Microsoft"]
            for i, name in enumerate(seeds):
                await session.execute(
                    text("INSERT INTO site_service_buttons (label, query, sort_order, is_active) "
                         "VALUES (:label, :query, :so, 1)"),
                    {"label": name, "query": name, "so": i})
            await session.commit()
        _SITE_TABLES_ENSURED = True


_SETTINGS_CACHE = {"at": 0.0, "value": None}
_BUTTONS_CACHE = {"at": 0.0, "value": None}


async def _site_settings_dict(session, fresh=False):
    # 30s display cache: this ran on every page (maintenance + UI ctx +
    # hero ctx each re-read it). Writes invalidate immediately below,
    # so admin saves/maintenance toggles apply at once in-process.
    if (not fresh and _SETTINGS_CACHE["value"] is not None
            and time.monotonic() - _SETTINGS_CACHE["at"] < 30):
        return dict(_SETTINGS_CACHE["value"])
    await _ensure_site_tables(session)
    rows = (await session.execute(
        text("SELECT name, value FROM site_settings"))).all()
    d = {"maintenance_mode": "0", "maintenance_message": "",
         "maintenance_preset": "custom",
         "announcement_text": "", "ticker_enabled": "1",
         "visitor_total": "0", "visitor_today": "0",
         "visitor_today_date": "", "visitor_show": "0", "hero_interval": "5",
         "support_alert_bot_token": "", "support_alert_admin_id": "", "render_api_key": "",
         "supplier8_catalog_enabled": "0"}
    for name, value in rows:
        if name in d:
            d[name] = value if value is not None else ""
    _SETTINGS_CACHE.update(at=time.monotonic(), value=dict(d))
    return d


async def _set_site_setting(session, name, value):
    _SETTINGS_CACHE["value"] = None
    await session.execute(
        text("INSERT INTO site_settings (name, value) VALUES (:name, :value) "
             "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value"),
        {"name": name, "value": value})


_VISIT_COOKIE = "shop_counted"
_VISIT_COOKIE_MAX_AGE = 86400  # 1 day: count a browser once per day


def _safe_int(value):
    try:
        return int(value or "0")
    except (TypeError, ValueError):
        return 0


async def _visitor_bump(session):
    """Count one new visitor (once per browser per day, via cookie)."""
    today = datetime.now(timezone.utc).date().isoformat()
    settings = await _site_settings_dict(session, fresh=True)
    total = _safe_int(settings.get("visitor_total"))
    today_count = _safe_int(settings.get("visitor_today"))
    if settings.get("visitor_today_date") != today:
        today_count = 0
    await _set_site_setting(session, "visitor_total", str(total + 1))
    await _set_site_setting(session, "visitor_today", str(today_count + 1))
    await _set_site_setting(session, "visitor_today_date", today)


async def _service_buttons(session):
    if (_BUTTONS_CACHE["value"] is not None
            and time.monotonic() - _BUTTONS_CACHE["at"] < 60):
        return list(_BUTTONS_CACHE["value"])
    await _ensure_site_tables(session)
    rows = (await session.execute(
        text("SELECT label, query FROM site_service_buttons "
             "WHERE is_active = 1 ORDER BY sort_order, id"))).all()
    buttons = [{"label": r[0], "query": r[1]} for r in rows]
    _BUTTONS_CACHE.update(at=time.monotonic(), value=list(buttons))
    return buttons


async def _replace_service_buttons(session, pairs):
    _BUTTONS_CACHE["value"] = None
    await session.execute(text("DELETE FROM site_service_buttons"))
    for i, (label, query) in enumerate(pairs):
        await session.execute(
            text("INSERT INTO site_service_buttons (label, query, sort_order, is_active) "
                 "VALUES (:label, :query, :so, 1)"),
            {"label": label, "query": query, "so": i})


# --- Hero ad slider (v87): up to 6 images on the shop front page. ---
HERO_MAX_SLIDES = 15          # stored slides (active + inactive)
HERO_MAX_ACTIVE = 15           # shown on the front page, hard cap
HERO_MAX_IMAGE_BYTES = 3 * 1024 * 1024   # upload ceiling (pre-compress)
HERO_TARGET_BYTES = 200 * 1024           # stored/served target
HERO_MAX_PX = 1200                       # desktop long edge
HERO_MOBILE_MAX_PX = 800                 # mobile-variant long edge
_HERO_SERVE_CACHE = {}        # (id, mobile, ver) -> (bytes, mime)


def _compress_hero_image(data, mime, max_px=HERO_MAX_PX):
    """Resize/re-encode a hero image toward <=200KB (WebP, JPEG
    fallback). Pillow is optional: without it, or for GIF (animation),
    or on any error, the original bytes return unchanged -- upload and
    serving never break because of compression. Never returns bytes
    larger than the original."""
    if not data or mime == "image/gif":
        return data, mime
    try:
        from PIL import Image, ImageOps
        import io
        img = Image.open(io.BytesIO(data))
        img.load()
        img = ImageOps.exif_transpose(img)
        if (len(data) <= HERO_TARGET_BYTES
                and max(img.size) <= max_px):
            return data, mime
        if max(img.size) > max_px:
            img.thumbnail((max_px, max_px), Image.LANCZOS)
        has_alpha = img.mode in ("RGBA", "LA") or (
            img.mode == "P" and "transparency" in img.info)
        best = None
        for quality in (82, 72, 62, 52, 42):
            buf = io.BytesIO()
            try:
                img.save(buf, "WEBP", quality=quality, method=4)
                cand = (buf.getvalue(), "image/webp")
            except Exception:
                cand = None
            if cand and (best is None or len(cand[0]) < len(best[0])):
                best = cand
            if best and len(best[0]) <= HERO_TARGET_BYTES:
                break
        if best is None or len(best[0]) > HERO_TARGET_BYTES:
            # JPEG fallback (flatten alpha on the shop's dark bg).
            flat = img.convert("RGBA") if has_alpha else img.convert("RGB")
            if has_alpha:
                bg = Image.new("RGB", flat.size, (10, 16, 28))
                bg.paste(flat, mask=flat.split()[-1])
                flat = bg
            for quality in (82, 72, 62, 52, 42):
                buf = io.BytesIO()
                flat.save(buf, "JPEG", quality=quality, optimize=True)
                cand = (buf.getvalue(), "image/jpeg")
                if best is None or len(cand[0]) < len(best[0]):
                    best = cand
                if len(best[0]) <= HERO_TARGET_BYTES:
                    break
        if best and len(best[0]) > HERO_TARGET_BYTES:
            # Last resort for pathological noise: shrink dimensions.
            smaller = img.copy()
            smaller.thumbnail((max_px * 2 // 3, max_px * 2 // 3),
                              Image.LANCZOS)
            buf = io.BytesIO()
            try:
                smaller.save(buf, "WEBP", quality=55, method=4)
                cand = (buf.getvalue(), "image/webp")
            except Exception:
                cand = None
            if cand and len(cand[0]) < len(best[0]):
                best = cand
        if best and len(best[0]) < len(data):
            return best
        return data, mime
    except Exception:
        logger.debug("hero compress skipped", exc_info=True)
        return data, mime


async def _compress_hero_async(data, mime, max_px=HERO_MAX_PX):
    return await asyncio.to_thread(
        _compress_hero_image, data, mime, max_px)


async def _hero_active_count(session, exclude_id=None):
    sql = "SELECT COUNT(*) FROM site_hero_slides WHERE is_active = 1"
    params = {}
    if exclude_id is not None:
        sql += " AND id != :id"
        params["id"] = exclude_id
    return (await session.execute(text(sql), params)).scalar() or 0


def _clamp_hero_duration(value, allow_zero=True):
    try:
        n = int(str(value or "0").strip())
    except (TypeError, ValueError):
        n = 0
    if allow_zero and n <= 0:
        return 0
    return max(2, min(60, n))


def _clean_hero_link(value):
    link = (value or "").strip()[:500]
    if link.startswith("/shop") or link.startswith("https://") or link.startswith("http://"):
        return link
    return ""


def _hero_image_mime(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def _hero_slides(session, active_only=True):
    await _ensure_site_tables(session)
    where = "WHERE is_active = 1 " if active_only else ""
    limit = HERO_MAX_ACTIVE if active_only else HERO_MAX_SLIDES
    rows = (await session.execute(text(
        "SELECT id, title, link_url, duration_sec, is_active, EXTRACT(EPOCH FROM updated_at)::bigint "
        "FROM site_hero_slides " + where +
        f"ORDER BY sort_order, id LIMIT {int(limit)}"))).all()
    return [{"id": r[0], "title": r[1] or "", "link_url": r[2] or "",
             "duration_sec": _clamp_hero_duration(r[3]),
             "is_active": r[4], "ver": int(r[5] or 0)} for r in rows]


async def _local_category_cards(session, parent=None):
    """v242: active featured-category folders with live product counts.

    Counts cover local subscriptions plus supplier products moved to
    local (the two halves of the featured section). Empty folders are
    hidden from customers. Any failure returns [] so the catalog keeps
    working exactly as before categories existed.
    """
    try:
        await _ensure_site_tables(session)
        cats = (await session.execute(
            select(LocalCategory)
            .where(LocalCategory.is_active == True)  # noqa: E712
            .order_by(LocalCategory.sort_order, LocalCategory.id)
        )).scalars().all()
        if not cats:
            return []
        from sqlalchemy import func as _f
        counts = {}
        for name, n in (await session.execute(
                select(LocalSubscription.category, _f.count())
                .where(LocalSubscription.is_active == True)  # noqa: E712
                .group_by(LocalSubscription.category))).all():
            counts[name or ""] = counts.get(name or "", 0) + int(n)
        _rows = _card_rows(await session.execute(
            _supplier_card_query().where(
                SupplierProduct.show_in_local == True,  # noqa: E712
                SupplierProduct.is_visible == True, SupplierProduct.is_available == True, (SupplierProduct.stock > 0) | (SupplierProduct.is_unlimited == True),  # noqa: E712
                SupplierProduct.is_blocked == False,  # noqa: E712
                SupplierProduct.selling_price > 0)))
        for _prod in await _s8_overlay_products(_rows, session):
            if _supplier_stock(_prod)["state"] != "out":
                counts[_prod.category or ""] = counts.get(_prod.category or "", 0) + 1
        children = {}
        for c in cats:
            if (getattr(c, "parent", "") or "").strip():
                children.setdefault(c.parent.strip(), []).append(c)
        cards = []
        for c in cats:
            cparent = (getattr(c, "parent", "") or "").strip()
            if parent is None and cparent:
                continue
            if parent is not None and cparent != parent:
                continue
            _cn = re.sub(r"\s*/\s*", " / ", c.name.strip())
            n = sum(v for k, v in counts.items()
                    if re.sub(r"\s*/\s*", " / ", (k or "").strip()) == _cn
                    or re.sub(r"\s*/\s*", " / ", (k or "").strip()).startswith(_cn + " / "))
            n += sum(counts.get(ch.name, 0) for ch in children.get(c.name, []))
            if n > 0:
                cards.append({
                    "full": _cn,
                    "name": _cn.rsplit(" / ", 1)[-1],
                    "description": getattr(c, "description", "") or "",
                    "icon": c.icon or "📂",
                    "icon_url": _brand_img_url(c.name),
                    "count": n,
                    "url": "/shop?section=local&category="
                           + quote(c.name),
                })
        # Derived tree: any product path under this parent shows its
        # next level even without a stored card (transfer-safe).
        _have = {c.get("full") for c in cards}
        _derived = {}
        for _path, _n in counts.items():
            _norm = re.sub(r"\s*/\s*", " / ", (_path or "").strip())
            if parent:
                if not _norm.startswith(parent + " / "):
                    continue
                _rest = _norm[len(parent) + 3:]
            else:
                _rest = _norm
            if not _rest:
                continue
            _leaf = _rest.split(" / ")[0]
            _full = (parent + " / " + _leaf) if parent else _leaf
            _derived[_full] = _derived.get(_full, 0) + int(_n)
        for _full, _n in sorted(_derived.items()):
            if _full in _have or _n <= 0:
                continue
            cards.append({
                "name": _full.rsplit(" / ", 1)[-1],
                "description": "", "icon": "📂", "icon_url": "",
                "count": _n,
                "url": "/shop?section=local&category=" + quote(_full),
            })
        return cards
    except Exception:
        logger.exception("local category cards failed")
        return []


async def _hero_ctx(session):
    """Slides + general interval for the catalog. Never breaks the shop."""
    try:
        settings = await _site_settings_dict(session)
        interval = _clamp_hero_duration(
            settings.get("hero_interval") or "5", allow_zero=False)
        return await _hero_slides(session), interval
    except Exception:
        logger.debug("hero slides failed", exc_info=True)
        return [], 5


async def _site_ui_ctx(session):
    settings = await _site_settings_dict(session)
    return {"site_banner": settings.get("announcement_text", ""),
            "ticker_enabled": settings.get("ticker_enabled", "1") == "1",
            "visitor_show": settings.get("visitor_show", "0") == "1",
            "visitor_total": settings.get("visitor_total", "0")}


MAINTENANCE_PRESETS = [
    ("health", "ظرف صحي طارئ", "أخوتنا الكرام، نعتذر عن إيقاف الخدمة مؤقتاً لظرف صحي طارئ يمر به صاحب المنصة، ولن نستطيع الرد على الرسائل أو تنفيذ الطلبات خلال هذه الفترة. نسألكم الدعاء له بالشفاء العاجل، ونعود إليكم بإذن الله فور تحسّن حالته. شكراً لتفهّمكم."),
    ("short", "صيانة قصيرة", "المتجر متوقف مؤقتاً لصيانة قصيرة، ونعود خلال ساعات بإذن الله. شكراً لصبركم."),
    ("prices", "تحديث أسعار ومنتجات", "نحدّث الأسعار والمنتجات حالياً، والشراء متوقف مؤقتاً حتى اكتمال التحديث. نعود قريباً بإذن الله."),
    ("vacation", "إجازة مؤقتة", "المنصة في إجازة مؤقتة، والشراء والردود متوقفة حتى عودتنا. شكراً لتفهّمكم."),
    ("custom", "نص مخصص (اكتبه بنفسك)", ""),
]
_MAINTENANCE_PRESET_TEXT = {k: t for k, _label, t in MAINTENANCE_PRESETS if t}
_MAINTENANCE_DEFAULT = "الموقع متوقف مؤقتاً للصيانة — نعود قريباً."


def _maintenance_text(settings):
    preset = (settings.get("maintenance_preset") or "custom").strip()
    if preset in _MAINTENANCE_PRESET_TEXT:
        return _MAINTENANCE_PRESET_TEXT[preset]
    return (settings.get("maintenance_message") or "").strip() or _MAINTENANCE_DEFAULT


async def _maintenance_response(request, session):
    # v207: a site-blocked customer cannot enter the site pages.
    # Balance and paid orders stay untouched in the database.
    if not await _is_shop_admin_async(request):
        _auth = _shop_auth(request)
        if _auth is not None:
            try:
                if await _site_blocked(session, _auth["telegram_id"]):
                    return templates.TemplateResponse(
                        request, "shop/maintenance.html",
                        {"message": _SITE_BLOCK_MESSAGE}, status_code=403)
            except Exception:
                logger.exception("site block page guard failed; allowing")
    try:
        settings = await _site_settings_dict(session)
    except Exception:
        return None  # fail-open: a settings read error never stops the shop
    if settings.get("maintenance_mode") == "1" and not await _is_shop_admin_async(request):
        return templates.TemplateResponse(request, "shop/maintenance.html", {
            "message": _maintenance_text(settings),
        })
    return None


async def _maintenance_block(request):
    """v86: hard block for buy/topup POSTs during maintenance (fail-open)."""
    if await _is_shop_admin_async(request):
        return None
    try:
        async with Database().session() as session:
            settings = await _site_settings_dict(session)
    except Exception:
        return None
    if settings.get("maintenance_mode") != "1":
        return None
    msg = _maintenance_text(settings)
    if ("/photo" in request.url.path or "topup" in request.url.path
            or "/support" in request.url.path):
        return JSONResponse({"ok": False, "error": msg}, status_code=503)
    return templates.TemplateResponse(request, "shop/maintenance.html",
                                      {"message": msg}, status_code=503)


async def shop_settings(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    async with Database().session() as session:
        settings = await _site_settings_dict(session)
        rows = (await session.execute(
            text("SELECT label, query, is_active FROM site_service_buttons "
                 "ORDER BY sort_order, id"))).all()
        buttons = [{"label": r[0], "query": r[1], "is_active": r[2]} for r in rows]
        hero_slides = await _hero_slides(session, active_only=False)
    _hero_errors = {
        "full": "وصلت للحد الأقصى: 15 صورة محفوظة. احذف صورة أولاً.",
        "cap6": "الواجهة تعرض 6 صور كحد أقصى وهي ممتلئة الآن — الصورة محفوظة لكنها غير مفعّلة. أوقف صورة أخرى أولاً ثم فعّلها.",
        "noimage": "اختر صورة أولاً.",
        "badimage": "الملف ليس صورة مدعومة (PNG أو JPG أو WEBP أو GIF).",
        "big": "الصورة أكبر من 3 ميغابايت — صغّرها أولاً.",
    }
    return templates.TemplateResponse(request, "shop/settings.html", {
        "auth": _shop_auth(request),
        "settings": settings,
        "maintenance_presets": MAINTENANCE_PRESETS,
        "buttons": buttons,
        "hero_slides": hero_slides,
        "hero_interval": _clamp_hero_duration(
            settings.get("hero_interval") or "5", allow_zero=False),
        "active_tab": "hero" if request.query_params.get("tab") == "hero" else "general",
        "hero_error": _hero_errors.get(request.query_params.get("hero_error") or "", ""),
        "saved": request.query_params.get("saved") == "1",
    })


async def shop_settings_login(request: Request):
    if await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings", status_code=303)
    return templates.TemplateResponse(request, "shop/settings_login.html", {
        "auth": _shop_auth(request),
        "error": "",
        "next": request.query_params.get("next") or "",
    })


async def shop_settings_login_post(request: Request):
    _ip = _client_ip(request)
    _locked = _login_locked_seconds(_ip)
    if _locked:
        _mins = max(1, (_locked + 59) // 60)
        return templates.TemplateResponse(request, "shop/settings_login.html", {
            "auth": _shop_auth(request),
            "error": f"محاولات دخول كثيرة — انتظر {_mins} دقيقة ثم حاول مجدداً.",
            "next": request.query_params.get("next") or "",
        }, status_code=429)
    form = await request.form()
    username = (form.get("username") or "").strip()
    password = form.get("password") or ""
    pw = _shop_admin_password()
    ok = bool(pw) and hmac.compare_digest(
        username.encode("utf-8"), _shop_admin_user().encode("utf-8")) \
        and hmac.compare_digest(password.encode("utf-8"), pw.encode("utf-8"))
    if ok:
        _login_record_success(_ip)
        dest = (form.get("next") or "").strip()
        if not dest.startswith("/shop/settings"):
            dest = "/shop/settings"
        resp = RedirectResponse(dest, status_code=303)
        resp.set_cookie("shop_admin", _shop_admin_cookie_value(),
                        max_age=30 * 24 * 3600, httponly=True,
                        secure=EnvKeys.session_cookie_secure(),
                        samesite="lax", path="/shop")
        return resp
    _login_record_fail(_ip)
    return templates.TemplateResponse(request, "shop/settings_login.html", {
        "auth": _shop_auth(request),
        "error": "اسم المستخدم أو كلمة السر غير صحيحة",
        "next": request.query_params.get("next") or "",
    })


async def shop_settings_logout(request: Request):
    resp = RedirectResponse("/shop/settings/login", status_code=303)
    resp.delete_cookie("shop_admin", path="/shop")
    return resp


async def shop_settings_save(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form = await request.form()
    maintenance_mode = "1" if "maintenance_enabled" in form else "0"
    ticker_enabled = "1" if "ticker_enabled" in form else "0"
    visitor_show = "1" if "visitor_show" in form else "0"
    # v232: one-press rollback for supplier-8 catalog DB.
    supplier8_catalog_enabled = (
        "1" if "supplier8_catalog_enabled" in form else "0")
    maintenance_preset = (form.get("maintenance_preset") or "custom").strip()
    if maintenance_preset not in _MAINTENANCE_PRESET_TEXT:
        maintenance_preset = "custom"
    maintenance_message = (form.get("maintenance_message") or "").strip()
    if maintenance_preset != "custom":
        maintenance_message = _MAINTENANCE_PRESET_TEXT[maintenance_preset]
    announcement_text = (form.get("announcement_text") or "").strip()
    labels = form.getlist("btn_label")
    queries = form.getlist("btn_query")
    pairs = []
    for label, query in zip(labels, queries):
        label = (label or "").strip()
        query = (query or "").strip()
        if label:
            pairs.append((label, query or label))
    async with Database().session() as session:
        await _ensure_site_tables(session)
        await _set_site_setting(session, "maintenance_mode", maintenance_mode)
        await _set_site_setting(session, "maintenance_message", maintenance_message)
        await _set_site_setting(session, "maintenance_preset", maintenance_preset)
        await _set_site_setting(session, "announcement_text", announcement_text)
        await _set_site_setting(session, "ticker_enabled", ticker_enabled)
        await _set_site_setting(session, "visitor_show", visitor_show)
        await _set_site_setting(
            session, "supplier8_catalog_enabled",
            supplier8_catalog_enabled)
        _sbt = (form.get("support_alert_bot_token") or "").strip()
        if _sbt:
            await _set_site_setting(session, "support_alert_bot_token", _sbt)
        _sai = (form.get("support_alert_admin_id") or "").strip()
        if _sai:
            await _set_site_setting(session, "support_alert_admin_id", _sai)
        _rak = (form.get("render_api_key") or "").strip()
        if _rak:
            await _set_site_setting(session, "render_api_key", _rak)
        await _replace_service_buttons(session, pairs)
        await session.commit()
    return RedirectResponse("/shop/settings?saved=1", status_code=303)


def _hero_redirect(error=""):
    url = "/shop/settings?tab=hero&saved=1"
    if error:
        url = "/shop/settings?tab=hero&hero_error=" + error
    return RedirectResponse(url, status_code=303)


async def shop_hero_add(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form = await request.form()
    upload = form.get("image")
    if upload is None or not getattr(upload, "filename", ""):
        return _hero_redirect("noimage")
    data = await upload.read()
    if len(data) > HERO_MAX_IMAGE_BYTES:
        return _hero_redirect("big")
    mime = _hero_image_mime(data)
    if not mime:
        return _hero_redirect("badimage")
    m_data, m_mime = None, ""
    m_upload = form.get("mobile_image")
    if m_upload is not None and getattr(m_upload, "filename", ""):
        m_data = await m_upload.read()
        if len(m_data) > HERO_MAX_IMAGE_BYTES:
            return _hero_redirect("big")
        m_mime = _hero_image_mime(m_data) or ""
        if not m_mime:
            return _hero_redirect("badimage")
    data, mime = await _compress_hero_async(data, mime)
    if m_data:
        m_data, m_mime = await _compress_hero_async(
            m_data, m_mime, HERO_MOBILE_MAX_PX)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        count = (await session.execute(
            text("SELECT COUNT(*) FROM site_hero_slides"))).scalar() or 0
        if count >= HERO_MAX_SLIDES:
            return _hero_redirect("full")
        _activate = 1
        if await _hero_active_count(session) >= HERO_MAX_ACTIVE:
            _activate = 0
        next_order = (await session.execute(text(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM site_hero_slides"
        ))).scalar() or 0
        await session.execute(text(
            "INSERT INTO site_hero_slides "
            "(image, mime, mobile_image, mobile_mime, title, link_url, duration_sec, sort_order, is_active) "
            "VALUES (:image, :mime, :mimage, :mmime, :title, :link, :dur, :so, :active)"),
            {"image": data, "mime": mime, "mimage": m_data, "mmime": m_mime,
             "title": (form.get("title") or "").strip()[:120],
             "link": _clean_hero_link(form.get("link_url")),
             "dur": _clamp_hero_duration(form.get("duration_sec")),
             "so": next_order, "active": _activate})
        await session.commit()
    return _hero_redirect() if _activate else _hero_redirect("cap6")


async def shop_hero_update(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form = await request.form()
    m_upload = form.get("image")
    m_data = None
    if m_upload is not None and getattr(m_upload, "filename", ""):
        m_data = await m_upload.read()
        if len(m_data) > HERO_MAX_IMAGE_BYTES or not _hero_image_mime(m_data):
            return _hero_redirect("badimage")
    if m_data:
        m_data, _m_mime = await _compress_hero_async(
            m_data, _hero_image_mime(m_data))
    _capped = False
    async with Database().session() as session:
        await _ensure_site_tables(session)
        if m_data:
            await session.execute(text(
                "UPDATE site_hero_slides SET image = :mi, mime = :mm, updated_at = now() "
                "WHERE id = :id"),
                {"mi": m_data, "mm": _m_mime,
                 "id": request.path_params["slide_id"]})
        _want_active = 1 if "is_active" in form else 0
        if _want_active and await _hero_active_count(
                session, request.path_params["slide_id"]) >= HERO_MAX_ACTIVE:
            _want_active = 0
            _capped = True
        await session.execute(text(
            "UPDATE site_hero_slides SET title = :title, link_url = :link, "
            "duration_sec = :dur, is_active = :active WHERE id = :id"),
            {"title": (form.get("title") or "").strip()[:120],
             "link": _clean_hero_link(form.get("link_url")),
             "dur": _clamp_hero_duration(form.get("duration_sec")),
             "active": _want_active,
             "id": request.path_params["slide_id"]})
        await session.commit()
    return _hero_redirect("cap6") if _capped else _hero_redirect()


async def shop_hero_delete(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        await session.execute(
            text("DELETE FROM site_hero_slides WHERE id = :id"),
            {"id": request.path_params["slide_id"]})
        await session.commit()
    return _hero_redirect()


async def shop_hero_toggle(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        _row = (await session.execute(text(
            "SELECT is_active FROM site_hero_slides WHERE id = :id"),
            {"id": request.path_params["slide_id"]})).first()
        if (_row and not _row[0] and await _hero_active_count(
                session) >= HERO_MAX_ACTIVE):
            return _hero_redirect("cap6")
        await session.execute(
            text("UPDATE site_hero_slides SET is_active = 1 - is_active, "
                 "updated_at = now() WHERE id = :id"),
            {"id": request.path_params["slide_id"]})
        await session.commit()
    return _hero_redirect()


async def shop_hero_move(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form = await request.form()
    direction = -1 if (form.get("dir") or "") == "up" else 1
    async with Database().session() as session:
        await _ensure_site_tables(session)
        rows = (await session.execute(text(
            "SELECT id FROM site_hero_slides ORDER BY sort_order, id"))).all()
        ids = [r[0] for r in rows]
        sid = request.path_params["slide_id"]
        if sid in ids:
            i = ids.index(sid)
            j = i + direction
            if 0 <= j < len(ids):
                ids[i], ids[j] = ids[j], ids[i]
                for order, slide_id in enumerate(ids):
                    await session.execute(text(
                        "UPDATE site_hero_slides SET sort_order = :so "
                        "WHERE id = :id"), {"so": order, "id": slide_id})
                await session.commit()
    return _hero_redirect()


async def shop_hero_interval(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form = await request.form()
    interval = _clamp_hero_duration(form.get("hero_interval"), allow_zero=False)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        await _set_site_setting(session, "hero_interval", str(interval))
        await session.commit()
    return _hero_redirect()


async def shop_hero_img(request: Request):
    _m = request.query_params.get("m") == "1"
    _sid = request.path_params["slide_id"]
    try:
        async with Database().session() as session:
            await _ensure_site_tables(session)
            row = (await session.execute(text(
                "SELECT mobile_image, mobile_mime, "
                "EXTRACT(EPOCH FROM updated_at)::bigint "
                "FROM site_hero_slides WHERE id = :id"
                if _m else
                "SELECT image, mime, "
                "EXTRACT(EPOCH FROM updated_at)::bigint "
                "FROM site_hero_slides WHERE id = :id"),
                {"id": _sid})).first()
    except Exception:
        logger.debug("hero image failed", exc_info=True)
        row = None
    if not row or not row[0]:
        return Response(status_code=404)
    data, mime = bytes(row[0]), row[1] or "image/png"
    if len(data) > HERO_TARGET_BYTES:
        # Existing heavy slides (pre-compression uploads): recompress
        # on serve, cached in-process by slide+version. DB originals
        # are never modified or deleted here.
        _key = (_sid, _m, int(row[2] or 0))
        _hit = _HERO_SERVE_CACHE.get(_key)
        if _hit is None:
            _hit = await _compress_hero_async(
                data, mime,
                HERO_MOBILE_MAX_PX if _m else HERO_MAX_PX)
            if len(_HERO_SERVE_CACHE) >= 32:
                _HERO_SERVE_CACHE.clear()
            _HERO_SERVE_CACHE[_key] = _hit
        data, mime = _hit
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


async def shop_login(request: Request):
    if _shop_auth(request) is not None:
        return RedirectResponse(url="/shop", status_code=302)
    _guest_id = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
    _guest_new = _guest_id is None
    if _guest_new:
        _guest_id = "g-" + os.urandom(4).hex()
    _monitor_guest(_guest_id, "فتح صفحة الدخول")
    async with Database().session() as session:
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        ui = await _site_ui_ctx(session)
    resp = _login_page(request, ui=ui)
    _next = _safe_next_path(request.query_params.get("next"))
    if _next:
        resp.set_cookie(_NEXT_COOKIE, _next, max_age=1800, path="/",
                        httponly=True,
                        secure=EnvKeys.session_cookie_secure(),
                        samesite="lax")
    if _guest_new:
        resp.set_cookie(_GUEST_COOKIE, _guest_id, max_age=_GUEST_MAX_AGE, path="/", httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax")
    return resp


async def shop_auth_email(request: Request):
    """POST /shop/auth/email — send the magic link."""
    if not _mail_configured():
        return _login_page(request, error="الدخول بالإيميل غير مفعّل بعد — استخدم تليجرام أو Google.")
    body = await request.body()
    data = parse_qs(body.decode("utf-8", "replace"))
    email = (data.get("email", [""])[0] or "").strip().lower()
    if not _EMAIL_RE.match(email):
        return _login_page(request, error="اكتب بريداً إلكترونياً صحيحاً.")
    _email_gid = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
    if _email_gid:
        _monitor_guest(_email_gid, "طلب رابط دخول بالإيميل", target=email)
    token = _magic_signer().dumps({"email": email})
    link = f"{request.base_url}shop/auth/email/callback?token={token}"
    ok = await asyncio.to_thread(_send_magic_link, email, link)
    if not ok:
        return _login_page(request, error="تعذّر إرسال البريد الآن — حاول مجدداً بعد قليل.")
    return _login_page(request, sent=True)


async def shop_auth_email_callback(request: Request):
    """GET /shop/auth/email/callback?token=... — verify and log in."""
    token = request.query_params.get("token") or ""
    try:
        payload = _magic_signer().loads(token, max_age=_MAGIC_MAX_AGE)
        email = (payload.get("email") or "").strip().lower()
    except Exception:
        return _login_page(request, error="انتهت صلاحية الرابط أو أنه غير صحيح — اطلب رابطاً جديداً.")
    if not _EMAIL_RE.match(email):
        return _login_page(request, error="الرابط غير صحيح — اطلب رابطاً جديداً.")
    try:
        async with Database().session() as session:
            user = await _find_or_create_email_user(session, email)
            if await _site_blocked(session, user.telegram_id):
                return _login_page(request, error=_SITE_BLOCK_MESSAGE)
    except Exception:
        logger.exception("shop magic-link login failed")
        return _login_page(request, error="تعذّر تسجيل الدخول. حاول لاحقاً.")
    _monitor_site({"telegram_id": user.telegram_id, "name": email.split("@")[0]}, "سجّل دخول للموقع عبر الإيميل" + _guest_suffix(request))
    return _login_redirect(user.telegram_id, email.split("@")[0], request)


async def shop_auth_google(request: Request):
    """GET /shop/auth/google — redirect to Google's consent screen."""
    if not _google_configured():
        return _login_page(request, error="الدخول عبر Google غير مفعّل بعد — استخدم تليجرام أو الإيميل.")
    redirect_uri = f"{request.base_url}shop/auth/google/callback"
    state = _google_state_signer().dumps({"t": int(time.time())})
    params = urlencode({
        "client_id": _env_str("GOOGLE_CLIENT_ID"),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": _GOOGLE_SCOPES,
        "state": state,
        "prompt": "select_account",
    })
    _google_auth = _shop_auth(request)
    if _google_auth:
        _monitor_site(_google_auth, "ضغط الدخول عبر جوجل")
    else:
        _google_gid = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
        if _google_gid:
            _monitor_guest(_google_gid, "ضغط الدخول عبر جوجل")
    return RedirectResponse(url=f"{_GOOGLE_AUTH_URL}?{params}", status_code=302)


async def shop_auth_google_callback(request: Request):
    """GET /shop/auth/google/callback?code=...&state=... — verify and log in."""
    if not _google_configured():
        return _login_page(request, error="الدخول عبر Google غير مفعّل بعد.")
    code = request.query_params.get("code") or ""
    state = request.query_params.get("state") or ""
    try:
        _google_state_signer().loads(state, max_age=_GOOGLE_STATE_MAX_AGE)
    except Exception:
        return _login_page(request, error="انتهت صلاحية جلسة الدخول — حاول مجدداً.")
    if not code:
        return _login_page(request, error="ألغيت عملية الدخول عبر Google — حاول مجدداً.")
    redirect_uri = f"{request.base_url}shop/auth/google/callback"
    access_token = await asyncio.to_thread(_google_exchange_code, code, redirect_uri)
    if not access_token:
        return _login_page(request, error="تعذّر التواصل مع Google الآن — حاول مجدداً.")
    info = await asyncio.to_thread(_google_userinfo, access_token)
    if info is None:
        return _login_page(request, error="تعذّر تأكيد بريد Google — حاول مجدداً.")
    email, name, _verified = info
    try:
        async with Database().session() as session:
            user = await _find_or_create_email_user(session, email)
            if await _site_blocked(session, user.telegram_id):
                return _login_page(request, error=_SITE_BLOCK_MESSAGE)
    except Exception:
        logger.exception("shop google login failed")
        return _login_page(request, error="تعذّر تسجيل الدخول. حاول لاحقاً.")
    _monitor_site({"telegram_id": user.telegram_id, "name": name}, "سجّل دخول للموقع عبر جوجل" + _guest_suffix(request))
    return _login_redirect(user.telegram_id, name, request)


TOPUP_MAX_USD = Decimal("10000")
TOPUP_STATUS_AR = {"pending": "قيد المراجعة", "approved": "تم الشحن", "rejected": "مرفوض"}
_TXID_ERROR_AR = {
    "not_found": "لم أجد هذه العملية بعد — تأكد من نسخ الايدي كاملاً، وإن كنت حوّلت للتو انتظر دقيقة ثم أعد إرساله.",
    "wrong_receiver": "هذه العملية لم تصل إلى حساب المتجر — تأكد أنك حوّلت إلى الرقم/العنوان الصحيح.",
    "wrong_type": "هذه العملية ليست تحويل Binance Pay بين مستخدمين — تأكد من الايدي.",
    "tx_failed": "هذه العملية موجودة لكنها فاشلة على الشبكة — تحقق من محفظتك.",
    "not_configured": "التحقق التلقائي غير مفعّل بعد — أرسل صورة السند في البوت.",
}


def _dt_seconds(a, b):
    """Seconds between two datetimes; naive values are read as UTC."""
    if a is None or b is None:
        return None
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return abs((a - b).total_seconds())


def _operation_note(op, local_orders, supplier_orders, prod_names, topups, verified, method_names):
    """One-line reason for a balance movement, or None when unknown.

    Operations rows carry no description, so a movement is matched to
    the record created with it: a deduction to the balance purchase
    made in the same transaction (same user, same total, seconds
    apart), a credit to its approved top-up request or its verified
    TxID. Anything unmatched (e.g. a manual admin adjustment) stays
    plain — no guessing.
    """
    value = Decimal(str(op.operation_value))
    op_time = op.operation_time
    best = None
    best_dt = None
    if value < 0:
        total = -value
        for o in local_orders:
            if o.payment_type != "balance":
                continue
            if Decimal(str(o.total_price)) != total:
                continue
            d = _dt_seconds(o.created_at, op_time)
            if d is None or d > 300:
                continue
            if best_dt is None or d < best_dt:
                best_dt = d
                name = o.subscription.name if o.subscription is not None else "اشتراك"
                best = "تم شراء " + str(name) + " \u00d7" + str(o.quantity)
        for o in supplier_orders:
            total_o = Decimal(str(o.selling_price or 0)) * int(o.quantity or 1)
            if total_o != total:
                continue
            d = _dt_seconds(o.created_at, op_time)
            if d is None or d > 300:
                continue
            if best_dt is None or d < best_dt:
                best_dt = d
                name = prod_names.get(o.product_id) or "منتج"
                best = "تم شراء " + str(name) + " \u00d7" + str(o.quantity or 1)
        return best
    if value > 0:
        for t in topups:
            if t.status != "approved":
                continue
            amt = t.amount_received if t.amount_received is not None else t.amount_requested
            if Decimal(str(amt)) != value:
                continue
            d = _dt_seconds(t.reviewed_at, op_time)
            if d is None or d > 300:
                continue
            if best_dt is None or d < best_dt:
                best_dt = d
                best = "شحن رصيد: " + str(method_names.get(t.payment_method_id) or "غير محدد")
        for v in verified:
            if Decimal(str(v.amount_usd)) != value:
                continue
            d = _dt_seconds(v.verified_at, op_time)
            if d is None or d > 300:
                continue
            if best_dt is None or d < best_dt:
                best_dt = d
                best = "شحن رصيد: " + ("بايننس" if v.method == "binance_pay" else "كريبتو USDT (TRC20)")
        return best
    return None

# Reason for each balance movement (see _operation_note).
async def _wallet_methods(session):
    """Active payment methods, bot order, with copyable account + kind."""
    rows = (await session.execute(
        select(PaymentMethod).where(PaymentMethod.is_active == True)  # noqa: E712
    )).scalars().all()
    rows = sorted(rows, key=payment_method_order_key)
    from bot.misc.services.txid_verify import apply_structured_accounts
    await apply_structured_accounts(session, rows)
    out = []
    for m in rows:
        kind = classify_txid_method(m.name or "") or "photo"
        value = copyable_account_value(m.name or "", m.account_info or "")
        if not value:
            # v71 display-only fallback: if the extractor found nothing,
            # surface the wallet ID / address from the account text so
            # the copy button still appears. Payment logic untouched.
            _info = m.account_info or ""
            _m = re.search(r"T[1-9A-HJ-NP-Za-km-z]{33}", _info)
            if _m is None:
                _m = re.search(r"\d{6,}", _info)
            value = _m.group(0) if _m else value
        hint = ""
        if kind == "binance_pay":
            hint = "الصق ايدي عملية بينانس (رقم طويل من تفاصيل التحويل)"
        elif kind == "tron_usdt":
            hint = "الصق رقم عملية ترون (64 حرفاً)"
        # v72: a copy row for EVERY account number in the panel
        # (e.g. Kuraimi has 3 accounts), label kept from its line.
        _rest = account_info_rest_lines(m.account_info or "", value)
        _rows = []
        _seen = set()
        if value and kind != "photo":
            _rows.append({"label": "", "value": value})
            _seen.add(value)
        for _line in ((m.account_info or "").splitlines() if kind == "photo" else _rest):
            _nums = re.findall(
                r"T[1-9A-HJ-NP-Za-km-z]{33}|\d{6,}", _line)
            if not _nums:
                _rows.append({"label": _line, "value": ""})
                continue
            _label = re.sub(
                r"T[1-9A-HJ-NP-Za-km-z]{33}|\d{6,}", "", _line)
            _label = _label.strip(" :：-–—")
            for _num in _nums:
                if _num in _seen:
                    continue
                _seen.add(_num)
                _rows.append({"label": _label, "value": _num})
        # v72: wallet logo slug for visual recognition in the panel.
        _nm = (m.name or "").lower()
        _slug = "wallet"
        for _keys, _s in (
            (("جيب", "jeeb"), "jeeb"),
            (("كريمي", "kuraimi"), "kuraimi"),
            (("فلوسك", "floosak"), "floosak"),
            (("ون كاش", "ونكاش", "onecash", "one cash"), "onecash"),
            (("موبايل موني", "mobile money", "mobilemoney"),
             "mobilemoney"),
            (("بينانس", "بايننس", "binance"), "binance"),
            (("usdt", "ترون", "tron"), "usdt"),
        ):
            if any(_k in _nm for _k in _keys):
                _slug = _s
                break
        # Account cards: structured accounts first; else group legacy
        # copy_rows (label -> number -> holder) into cards. Binance/
        # crypto keep flat rows untouched (account_cards empty).
        _cards = []
        if kind == "photo":
            for _a in getattr(m, "structured_accounts", None) or []:
                _cards.append({"label": _a["label"], "value": _a["number"],
                               "holder": _a.get("holder") or ""})
            if not _cards:
                _pending = ""
                for _row in _rows:
                    if _row["value"]:
                        _cards.append({"label": _pending or _row["label"],
                                       "value": _row["value"], "holder": ""})
                        _pending = ""
                    elif _cards and ("الاسم" in _row["label"]
                                     or "👤" in _row["label"]):
                        _cards[-1]["holder"] = _row["label"]
                    elif _row["label"].strip():
                        _pending = _row["label"]
                # Every wallet renders account cards, even a single
                # account (Jeeb/Floosak/OneCash/Mobile Money and any
                # future method added in admin): no minimum count.
        out.append({
            "id": m.id,
            "name": m.name,
            "kind": kind,
            "copyable": value,
            "rest_lines": _rest,
            "copy_rows": _rows,
            "account_cards": _cards,
            "slug": _slug,
            "initial": (m.name or "؟").strip()[:1] or "؟",
            "txid_hint": hint,
        })
    return out


async def _wallet_context(request, message=None, error=None):
    """Shared wallet page data. Returns None when not logged in."""
    auth = _shop_auth(request)
    if auth is None:
        return None
    tid = auth["telegram_id"]
    rates = await get_currency_rates()
    async with Database().session() as session:
        auth = await _auth_with_balance(session, auth, rates)
        balance = auth.get("balance")
        if not balance:
            prices = convert_price(0, rates)
            balance = {
                "usd": "$" + str(prices["usd"]),
                "sar": str(prices["sar"]) + " ريال سعودي",
                "yer": str(prices["yer"]) + " ريال يمني",
            }
        methods = await _wallet_methods(session)
        ops = (await session.execute(
            select(Operations).where(Operations.user_id == tid)
            .order_by(desc(Operations.operation_time)).limit(20)
        )).scalars().all()
        topups = (await session.execute(
            select(TopUpRequest).where(TopUpRequest.user_id == tid)
            .order_by(desc(TopUpRequest.created_at)).limit(10)
        )).scalars().all()
        names = {m["id"]: m["name"] for m in methods}
        local_orders = (await session.execute(
            select(LocalSubscriptionOrder).where(
                LocalSubscriptionOrder.user_id == tid)
            .order_by(desc(LocalSubscriptionOrder.created_at)).limit(20)
        )).scalars().all()
        supplier_orders = (await session.execute(
            select(SupplierOrder).where(SupplierOrder.user_id == tid)
            .order_by(desc(SupplierOrder.created_at)).limit(20)
        )).scalars().all()
        prod_names = {}
        if supplier_orders:
            prows = (await session.execute(
                select(SupplierProduct).where(
                    SupplierProduct.id.in_([o.product_id for o in supplier_orders]))
            )).scalars().all()
            prod_names = {p.id: _display_product_name(p.name)
                          for p in prows}
        verified = (await session.execute(
            select(VerifiedTransaction).where(
                VerifiedTransaction.user_id == tid,
                VerifiedTransaction.used_for == "topup")
            .order_by(desc(VerifiedTransaction.verified_at)).limit(20)
        )).scalars().all()
        op_notes = {o.id: _operation_note(
            o, local_orders, supplier_orders, prod_names, topups, verified, names,
        ) for o in ops}
        operations = [{
            "text": ("+$" if o.operation_value > 0 else "-$") + f"{abs(o.operation_value):.2f}",
            "is_credit": o.operation_value > 0,
            "time": _fmt_dt(o.operation_time),
            "note": op_notes.get(o.id),
        } for o in ops]
        topup_rows = [{
            "id": t.id,
            "amount": f"${t.amount_requested:.2f}",
            "method": names.get(t.payment_method_id) or "غير محدد",
            "status": t.status,
            "status_ar": TOPUP_STATUS_AR.get(t.status, t.status),
            "time": _fmt_dt(t.created_at),
        } for t in topups]
    return {
        "auth": auth,
        "balance": balance,
        "methods": methods,
        "operations": operations,
        "topups": topup_rows,
        "message": message,
        "error": error,
    }


async def shop_wallet(request: Request):
    async with Database().session() as session:
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        ui = await _site_ui_ctx(session)
    ctx = await _wallet_context(request)
    if ctx is None:
        return RedirectResponse("/shop")
    _monitor_site(ctx["auth"], "فتح المحفظة")
    ctx.update(ui)
    ctx["balance_only_notice"] = request.query_params.get("err") == "balance_only"
    return templates.TemplateResponse(request, "shop/wallet.html", ctx)


async def shop_wallet_topup_txid(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    _blocked = await _guard_site_block(request)
    if _blocked is not None:
        return _blocked
    """Verify a pasted TxID (Binance Pay / USDT TRC20) and auto-credit.

    Mirrors bot pay_manual_txid exactly: format check, replay protection,
    API verification, VerifiedTransaction record, admin_balance_change.
    NOTE: no admin Telegram notification on the web path — the credit is
    recorded in VerifiedTransaction + Operations, same as the bot's records.
    """
    ctx = await _wallet_context(request)
    if ctx is None:
        return RedirectResponse("/shop")
    tid = ctx["auth"]["telegram_id"]

    def _render(msg=None, err=None):
        ctx["message"] = msg
        ctx["error"] = err
        return templates.TemplateResponse(request, "shop/wallet.html", ctx)

    try:
        body = await request.body()
        data = parse_qs(body.decode("utf-8", "replace"))

        def _f(name, default=""):
            vals = data.get(name)
            return vals[0] if vals else default

        method_id = int(_f("method_id", "0") or 0)
        amount_raw = _f("amount").strip()
        currency = (_f("currency", "YER").strip().upper() or "YER")
        txid = _f("txid").strip()
    except Exception:
        return _render(err="بيانات غير صحيحة — أعد المحاولة.")

    rates = await get_currency_rates()
    async with Database().session() as session:
        pm = (await session.execute(
            select(PaymentMethod).where(PaymentMethod.id == method_id)
        )).scalar_one_or_none()
    if pm is None or not pm.is_active:
        return _render(err="طريقة الدفع غير موجودة.")
    kind = classify_txid_method(pm.name or "")
    if not kind:
        return _render(err="هذه الطريقة تحتاج صورة سند الحوالة — أرسل الصورة في البوت.")
    try:
        entered = Decimal(amount_raw)
    except (InvalidOperation, ValueError):
        return _render(err="المبلغ غير صحيح.")
    if entered <= 0:
        return _render(err="المبلغ يجب أن يكون أكبر من صفر.")
    try:
        expected = convert_to_usd(entered, currency, rates)
    except Exception:
        return _render(err="تعذر تحويل المبلغ — أعد المحاولة.")
    if expected <= 0 or expected > TOPUP_MAX_USD:
        return _render(err="المبلغ خارج الحدود المسموحة (حتى 10000$).")
    if kind == "binance_pay":
        txid = normalize_binance_txid(txid)
    if not validate_txid_format(kind, txid):
        hint = ("ايدي عملية بينانس رقم طويل — انسخه من تفاصيل التحويل في تطبيق بينانس (معرف الطلب)."
                if kind == "binance_pay" else
                "رقم عملية ترون 64 حرفاً (أرقام وحروف a-f) — انسخه من محفظتك.")
        return _render(err=f"رقم العملية غير صحيح. {hint}")

    async with Database().session() as session:
        await session.run_sync(
            lambda s: VerifiedTransaction.__table__.create(s.bind, checkfirst=True))
        await session.commit()
    async with Database().session() as session:
        used = (await session.execute(
            select(VerifiedTransaction).where(VerifiedTransaction.txid == txid)
        )).scalar_one_or_none()
        if used is not None:
            return _render(err="هذا الايدي مستخدم من قبل — لا يمكن شحن الرصيد به مرة أخرى.")
    try:
        if kind == "binance_pay":
            ok, received, reason = await verify_binance_pay_txid(txid, expected)
        else:
            ok, received, reason = await verify_tron_usdt_txid(txid, expected)
    except Exception:
        return _render(err="تعذر التحقق الآن — حاول بعد دقيقة، أو أرسل صورة السند في البوت.")
    if not ok:
        if reason == "amount_low":
            arrived = f"${received}" if received is not None else "مبلغ أقل"
            return _render(err=f"المبلغ المحوَّل ({arrived}) أقل من المطلوب (${expected}) — أكمل الفرق بعملية جديدة أو أرسل صورة السند في البوت.")
        return _render(err=_TXID_ERROR_AR.get(reason, "تعذر التحقق الآن — حاول بعد دقيقة، أو أرسل صورة السند في البوت."))
    try:
        async with Database().session() as session:
            session.add(VerifiedTransaction(
                txid=txid, method=kind, user_id=tid,
                amount_usd=received, used_for="topup",
            ))
            await session.commit()
    except IntegrityError:
        return _render(err="هذا الايدي مستخدم من قبل — لا يمكن شحن الرصيد به مرة أخرى.")
    except Exception:
        return _render(err="تم التحقق لكن تعذر تسجيل العملية — تواصل مع الدعم.")
    credited, _msg = await admin_balance_change(tid, received)
    if not credited:
        return _render(err="تم التحقق من العملية وسُجلت، لكن تعذر شحن الرصيد — تواصل مع الدعم وسيتم الشحن يدوياً.")
    # Fresh balance for the confirmation (same pattern as the bot).
    ctx = await _wallet_context(request)
    _monitor_site(ctx["auth"], "شحن رصيد في الموقع عبر TxID", target=f"${received} عبر {pm.name}")
    return _render(msg=f"تم التحقق من العملية! شُحن رصيدك بـ ${received}.")

# --- Website receipt upload (v10) ---
# A website customer uploads the receipt photo; the site forwards it to the
# admins through the bot itself, so the admin reviews the same Telegram photo
# + approve/edit/reject buttons as a bot-submitted receipt. The keyboard and
# admin list mirror bot.handlers.user.balance_and_payment._admin_topup_keyboard
# and _get_admin_ids_topup (same callback data), so the bot's existing
# topup_approve / topup_edit / topup_reject handlers process the tap.
# Delivery after approval needs no Telegram message to the customer: the
# balance is credited in the shared DB and the site shows it (wallet page +
# sidebar card + request status).

_shop_bot = None


def set_shop_bot(bot):
    """Called once by create_admin_app (same pattern as set_notifier_bot)."""
    global _shop_bot
    _shop_bot = bot


# --- Site monitoring (v20) ---------------------------------------------------
# Same post format as the bot (format_monitoring_post + send_monitoring_bg):
# the action text says "الموقع" so website activity is told apart from bot
# activity. Guests get a browser id (shop_guest cookie, g-xxxxxxxx) so their
# pre-login browsing links to their account when they log in. Nothing here
# ever raises or blocks a request.

_MON_COOKIE = "shop_mon_visit"
_MON_VISIT_TTL = 1800  # 30 minutes between "entered the site" posts
_GUEST_COOKIE = "shop_guest"
_GUEST_MAX_AGE = 31536000  # 1 year: a browser id, not a person
_GUEST_RE = re.compile(r"^g-[0-9a-f]{8}$")


def _valid_guest_id(raw):
    raw = (raw or "").strip()
    return raw if _GUEST_RE.match(raw) else None


def _guest_suffix(request):
    """Return the guest suffix for a login post, or empty."""
    gid = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
    return f" (زائر {gid})" if gid else ""


def _monitor_send(user_id, first_name, action_ar, target=None, username=None):
    if _shop_bot is None:
        return
    try:
        text = format_monitoring_post(
            user_id=user_id, username=username, first_name=first_name,
            action_ar=action_ar, target=target,
        )
    except Exception:
        logger.exception("site monitoring format failed")
        return
    send_monitoring_bg(_shop_bot, text)


def _monitor_site(auth, action_ar, target=None, username=None):
    """Log a logged-in site user action. No-op for guests / no bot."""
    if not auth:
        return
    _monitor_send(auth["telegram_id"], auth.get("name"), action_ar, target, username)


def _monitor_guest(guest_id, action_ar, target=None):
    """Log a guest-browser action under its guest id."""
    _monitor_send(guest_id, "زائر", action_ar, target)


# --- Client-side beacon (v21) ------------------------------------------------
# Buttons that never reach the server (favorites, copy, theme,
# pay-method tabs, support link) report themselves with one POST to
# /shop/_mon. Only allowlisted actions are logged; the same action
# from the same browser is logged at most once per 30 seconds.
_MON_BEACON_ACTIONS = frozenset([
    "أضاف للمفضلة", "أزال من المفضلة", "عرض المفضلة فقط",
    "عرض كل المنتجات", "نسخ الوصف", "نسخ رابط المنتج",
    "نسخ حساب الدفع", "نسخ حساب الشحن", "نسخ بيانات التسليم",
    "اختيار طريقة دفع", "اختيار طريقة شحن", "تغيير المظهر", "فتح الدعم في تليجرام",
    "شراء عبر بوت التليجرام",
    "ترجمة الوصف",
])
_MON_BEACON_LAST = {}


async def shop_monitor_beacon(request: Request):
    """POST /shop/_mon — log one client-side-only click. Never raises."""
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False})
    action = str(data.get("a") or "").strip()
    target = str(data.get("t") or "").strip() or None
    if action not in _MON_BEACON_ACTIONS:
        return JSONResponse({"ok": False})
    if target and len(target) > 120:
        target = target[:120]
    auth = _shop_auth(request)
    new_guest = False
    if auth:
        who = auth["telegram_id"]
    else:
        who = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
        if who is None:
            who = "g-" + os.urandom(4).hex()
            new_guest = True
    now = time.time()
    if _MON_BEACON_LAST.get((who, action), 0) > now - 30:
        return JSONResponse({"ok": True, "dup": True})
    if len(_MON_BEACON_LAST) > 5000:
        _MON_BEACON_LAST.clear()
    _MON_BEACON_LAST[(who, action)] = now
    if auth:
        _monitor_site(auth, action, target=target)
    else:
        _monitor_guest(who, action, target=target)
    resp = JSONResponse({"ok": True})
    if new_guest:
        resp.set_cookie(_GUEST_COOKIE, who, max_age=_GUEST_MAX_AGE, path="/", httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax")
    return resp


# --- Description translation (v22) -------------------------------------------
# POST /shop/translate: translate a product description with Google
# Translate a description. Order: DeepL (official API, needs the
# DEEPL_API_KEY env var; free tier, no card) first when a key is set,
# then Google's free gtx endpoint (retried: it rate-limits and blocks
# data-centre IPs), then MyMemory. The description is public text, so
# no login is needed. Results are cached in memory by (text hash,
# target) so a product is translated once per process.
_AR_RE = re.compile(r"[\u0600-\u06FF]")
_TRANSLATE_CACHE = {}


_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def _linkify_html(text: str) -> str:
    """Escape text, then wrap http(s) URLs in clickable links."""
    if not text:
        return ""
    safe = html.escape(text)

    def _repl(m):
        url = m.group(0)
        trail = ""
        while url and url[-1] in ".,;:!?)]":
            trail = url[-1] + trail
            url = url[:-1]
        if not url:
            return m.group(0)
        return f'<a href="{url}" target="_blank" rel="noopener nofollow">{url}</a>{trail}'

    return _URL_RE.sub(_repl, safe)


def _split_url_segments(text):
    """Split text into (is_url, part) segments, URLs in original order."""
    if not text:
        return []
    segments = []
    pos = 0
    for m in _URL_RE.finditer(text):
        if m.start() > pos:
            segments.append((False, text[pos:m.start()]))
        segments.append((True, m.group(0)))
        pos = m.end()
    if pos < len(text):
        segments.append((False, text[pos:]))
    return segments


async def _translate_segments(segments, source, target):
    """Translate only the text segments; URLs pass through untouched. Translators strip leading/trailing whitespace, so it is kept aside and restored. Otherwise line breaks around links are lost."""
    out = []
    any_text = False
    any_ok = False
    for is_url, part in segments:
        if is_url or not part.strip():
            out.append(part)
            continue
        any_text = True
        lead = part[: len(part) - len(part.lstrip())]
        core = part.strip()
        trail = part[len(part.rstrip()):]
        translated = await asyncio.to_thread(_translate_deepl, core, source, target)
        if not translated:
            translated = await asyncio.to_thread(_translate_google, core, source, target)
        if not translated:
            translated = await asyncio.to_thread(_translate_mymemory, core, source, target)
        if translated and translated.strip():
            out.append(lead + translated.strip() + trail)
            any_ok = True
        else:
            out.append(part)
    if any_text and not any_ok:
        return None
    return "".join(out)


def _deepl_key():
    """DeepL API Free key from the environment (empty = not configured)."""
    return (os.environ.get("DEEPL_API_KEY") or "").strip()


def _translate_deepl(text, source, target):
    """DeepL API Free (official, keyed). Free tier: 500k chars/month, no
    card. Free keys must use the api-free host (pro keys use api.deepl.com)."""
    key = _deepl_key()
    if not key:
        return None
    try:
        body = urlencode({
            "text": text,
            "source_lang": source.upper(),
            "target_lang": target.upper(),
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api-free.deepl.com/v2/translate",
            data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Authorization": "DeepL-Auth-Key " + key,
                     "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        items = data.get("translations") or []
        if not items:
            return None
        out = (items[0].get("text") or "").strip()
        return out or None
    except Exception:
        return None

def _translate_google(text, source, target):
    """Google Translate via its free gtx endpoint (POST avoids long URLs).
    Retried with back-off: the endpoint rate-limits (429) and blocks
    data-centre IPs with a 'Sorry' page, so a single attempt often fails."""
    for attempt in (0, 1, 2):
        try:
            body = urlencode({"q": text}).encode("utf-8")
            req = urllib.request.Request(
                "https://translate.googleapis.com/translate_a/single"
                "?client=gtx&sl=%s&tl=%s&dt=t" % (source, target),
                data=body, method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded",
                         "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            # A block page is HTML, not the expected JSON list; treat a
            # wrong shape as failure so the retry / fallback can run.
            if not isinstance(data, list) or not data or not isinstance(data[0], list):
                raise ValueError("unexpected google response")
            parts = [seg[0] for seg in data[0] if seg and seg[0]]
            out = "".join(parts).strip()
            if out:
                return out
            raise ValueError("empty google translation")
        except Exception:
            if attempt < 2:
                time.sleep(1 + 2 * attempt)
    return None



def _translate_mymemory(text, source, target):
    """MyMemory fallback, in <=450-char chunks (anonymous limit).
    A quota-exhausted reply is a warning string, not a translation, so
    it is detected and treated as failure. Retried once on 429."""
    for attempt in (0, 1):
        try:
            chunks, rest = [], text
            while len(rest) > 450:
                cut = rest.rfind("\n", 0, 450)
                if cut < 100:
                    cut = rest.rfind(". ", 0, 450)
                if cut < 100:
                    cut = 449
                chunks.append(rest[:cut + 1])
                rest = rest[cut + 1:].lstrip()
            if rest:
                chunks.append(rest)
            outs = []
            for chunk in chunks:
                url = ("https://api.mymemory.translated.net/get?q=%s&langpair=%s|%s"
                       % (quote(chunk), source, target))
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=12) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                out = ((data.get("responseData") or {}).get("translatedText") or "").strip()
                if (not out or "QUERY LENGTH LIMIT" in out.upper()
                        or "MYMEMORY WARNING" in out.upper()
                        or "USED ALL AVAILABLE FREE TRANSLATIONS" in out.upper()):
                    return None
                outs.append(out)
            result = "".join(outs).strip()
            return result or None
        except Exception:
            if attempt < 1:
                time.sleep(2)
    return None



async def shop_translate(request: Request):
    """POST /shop/translate — translate one description. Never raises."""
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "طلب غير صحيح."})
    text = str(data.get("text") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "لا يوجد نص للترجمة."})
    if len(text) > 5000:
        text = text[:5000]
    has_ar = bool(_AR_RE.search(text))
    source, target = ("ar", "en") if has_ar else ("en", "ar")
    key = (hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], target)
    if key in _TRANSLATE_CACHE:
        _cached = _TRANSLATE_CACHE[key]
        return JSONResponse({"ok": True, "text": _cached, "html": _linkify_html(_cached), "target": target})
    translated = await _translate_segments(_split_url_segments(text), source, target)
    if not translated:
        return JSONResponse({"ok": False, "error": "تعذّرت الترجمة الآن — أعد المحاولة."})
    if len(_TRANSLATE_CACHE) > 200:
        _TRANSLATE_CACHE.clear()
    _TRANSLATE_CACHE[key] = translated
    return JSONResponse({"ok": True, "text": translated, "html": _linkify_html(translated), "target": target})


def _topup_admin_ids():
    """Admin ids, same sources as the bot's _get_admin_ids_topup."""
    result = []
    for attr in ("ADMINS", "ADMIN_ID", "OWNER_ID"):
        raw = getattr(EnvKeys, attr, None)
        if not raw:
            continue
        items = raw if isinstance(raw, (list, tuple, set)) else str(raw).split(",")
        for x in items:
            try:
                result.append(int(str(x).strip()))
            except (ValueError, TypeError):
                pass
    return list(dict.fromkeys(result))


def _topup_admin_keyboard(req_id):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=" تأكيد", callback_data=f"topup_approve:{req_id}"),
        InlineKeyboardButton(text=" تعديل", callback_data=f"topup_edit:{req_id}"),
        InlineKeyboardButton(text=" رفض", callback_data=f"topup_reject:{req_id}"),
    ]])


TOPUP_PHOTO_MAX_BYTES = 5 * 1024 * 1024
_TOPUP_PHOTO_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")


def _is_receipt_image(data):
    return isinstance(data, (bytes, bytearray)) and any(
        data.startswith(m) for m in _TOPUP_PHOTO_MAGIC)


async def shop_wallet_topup_photo(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    _blocked = await _guard_site_block(request)
    if _blocked is not None:
        return _blocked
    """POST /shop/wallet/topup-photo — JSON {method_id, amount, currency, image, filename}.

    image: base64 of a JPG/PNG receipt (no multipart dependency).
    Returns JSON {ok, req_id} or {ok: False, error}.
    """
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False, "error": "سجّل الدخول أولاً."}, status_code=401)
    tid = auth["telegram_id"]
    try:
        payload = await request.json()
        method_id = int(payload.get("method_id") or 0)
        amount_raw = str(payload.get("amount") or "").strip()
        currency = str(payload.get("currency") or "YER").strip().upper() or "YER"
        image_b64 = str(payload.get("image") or "")
        filename = str(payload.get("filename") or "receipt.jpg")[:80]
    except Exception:
        return JSONResponse({"ok": False, "error": "بيانات غير صحيحة — أعد المحاولة."}, status_code=400)
    try:
        image = base64.b64decode(image_b64, validate=True)
    except Exception:
        return JSONResponse({"ok": False, "error": "الصورة غير صالحة."}, status_code=400)
    if not _is_receipt_image(image) or len(image) > TOPUP_PHOTO_MAX_BYTES:
        return JSONResponse({"ok": False, "error": "أرسل صورة JPG أو PNG حتى 5 ميجا."}, status_code=400)
    rates = await get_currency_rates()
    async with Database().session() as session:
        pm = (await session.execute(
            select(PaymentMethod).where(PaymentMethod.id == method_id)
        )).scalar_one_or_none()
    if pm is None or not pm.is_active:
        return JSONResponse({"ok": False, "error": "طريقة الدفع غير موجودة."}, status_code=400)
    if classify_txid_method(pm.name or ""):
        return JSONResponse({"ok": False, "error": "هذه الطريقة تُشحن برقم العملية (TxID) لا بصورة."}, status_code=400)
    try:
        entered = Decimal(amount_raw)
    except (InvalidOperation, ValueError):
        return JSONResponse({"ok": False, "error": "المبلغ غير صحيح."}, status_code=400)
    if entered <= 0:
        return JSONResponse({"ok": False, "error": "المبلغ يجب أن يكون أكبر من صفر."}, status_code=400)
    try:
        usd = convert_to_usd(entered, currency, rates)
    except Exception:
        return JSONResponse({"ok": False, "error": "تعذر تحويل المبلغ — أعد المحاولة."}, status_code=400)
    if usd <= 0 or usd > TOPUP_MAX_USD:
        return JSONResponse({"ok": False, "error": "المبلغ خارج الحدود المسموحة (حتى 10000$)."}, status_code=400)
    # Dedupe: same user + method + amount still pending from moments ago
    # is a re-sent receipt, not a second top-up.
    _dup_cutoff = datetime.now(timezone.utc) - timedelta(
        seconds=_RECEIPT_DEDUPE_WINDOW)
    async with Database().session() as session:
        _dup = (await session.execute(
            select(TopUpRequest).where(
                TopUpRequest.user_id == tid,
                TopUpRequest.payment_method_id == pm.id,
                TopUpRequest.amount_requested == usd,
                TopUpRequest.status == "pending",
                TopUpRequest.created_at >= _dup_cutoff,
            ).order_by(desc(TopUpRequest.created_at)).limit(1)
        )).scalar_one_or_none()
    if _dup is not None:
        return JSONResponse(
            {"ok": True, "req_id": _dup.id, "duplicate": True,
             "message": f"طلب الشحن #{_dup.id} بنفس المبلغ قيد المراجعة "
                        "أصلاً — لا حاجة لإعادة إرسال السند."})
    _claim_key = ("topup", tid, pm.id, str(usd))
    if not _receipt_claim(_claim_key):
        return _receipt_inflight_response()
    if _shop_bot is None:
        _receipt_release(_claim_key)
        return JSONResponse({"ok": False, "error": "إرسال السند من الموقع غير مفعّل بعد — أرسل الصورة في البوت."}, status_code=503)
    filename = re.sub(r"[^A-Za-z0-9_.\-]", "_", filename) or "receipt.jpg"
    # Forward the photo to the admins through the bot; Telegram returns a
    # real file_id, which is what TopUpRequest + the admin flow expect.
    from aiogram.types import BufferedInputFile
    file_id = None
    for admin_id in _topup_admin_ids():
        try:
            msg = await _shop_bot.send_photo(
                chat_id=admin_id, photo=BufferedInputFile(image, filename=filename))
            if msg.photo:
                file_id = msg.photo[-1].file_id
        except Exception:
            continue
    if not file_id:
        _receipt_release(_claim_key)
        return JSONResponse({"ok": False, "error": "تعذّر إرسال الصورة للمشرف — أعد المحاولة."}, status_code=502)
    async with Database().session() as session:
        req = TopUpRequest(
            user_id=tid,
            payment_method_id=pm.id,
            amount_requested=usd,
            receipt_photo_id=file_id,
            status="pending",
        )
        session.add(req)
        await session.commit()
        await session.refresh(req)
        req_id = req.id
    username = auth.get("name") or str(tid)
    summary = (
        f" <b>طلب شحن جديد (من الموقع)</b>\n\n"
        f" الطلب: <code>#{req_id}</code>\n"
        f" المستخدم: <a href=\"tg://user?id={tid}\">{username}</a>\n"
        f" <code>{tid}</code>\n"
        f" المبلغ المطلوب: <b>{entered} {currency} (${usd})</b>\n"
        f" طريقة الدفع: <b>{pm.name}</b>\n\n"
        f" راجع السند واختر الإجراء:"
    )
    for admin_id in _topup_admin_ids():
        try:
            await _shop_bot.send_message(
                chat_id=admin_id, text=summary, parse_mode="HTML",
                reply_markup=_topup_admin_keyboard(req_id),
            )
        except Exception:
            continue
    _monitor_site(auth, "طلب شحن رصيد في الموقع", target=f"طلب #{req_id} — ${usd} عبر {pm.name}")
    return JSONResponse({"ok": True, "req_id": req_id,
                         "message": f"تم إرسال طلبك #{req_id} بنجاح — سيتم مراجعة السند والتأكيد خلال دقائق."})


# --- Shop purchase by balance (v13) ---------------------------------------
# Buy endpoints + real orders page + invite-data collection.
# Mirrors the bot handlers (local_buy.payment_balance_handler and
# supplier_buy.supplier_buy_balance): same tables, same row locks, same
# single-commit shape. Deliberate differences: the deduction is exact
# (10dp, no 2dp quantize) and writes an Operations row (so the purchase
# shows in wallet history); invite orders set awaiting_data from the DB
# delivery_type (the bot's dir() check makes that branch dead code there).
# Supplier fulfillment stays manual like the bot: there is no supplier
# order API (auto_purchase is a future-feature flag nothing reads), so the
# admin gets the same message + buttons as the bot (sb_send_content /
# sb_reject) and delivers through the existing flow.

_BUY_ERROR_AR = {
    "invalid_qty": "الكمية غير صالحة.",
    "not_found": "المنتج غير موجود.",
    "out_of_stock": "الكمية المطلوبة لم تعد متوفرة.",
    "insufficient": "رصيدك غير كافٍ لإتمام الشراء — اشحن رصيدك من المحفظة.",
    "no_codes": "الأكواد المتاحة لا تكفي حالياً — حاول بكمية أقل.",
    "failed": "حدث خطأ غير متوقع. لم يتم الخصم. حاول لاحقاً.",
    "data": "أرسل البيانات المطلوبة (نص غير فارغ حتى 500 حرف).",
    "target_required": "أدخل رابط الحساب أو المنشور المستهدف أولاً — لم يتم الخصم.",
    "unavailable": "هذا الاشتراك غير متوفر حالياً — لم يتم الخصم.",
    "txid_invalid": "رقم العملية غير صحيح — انسخ الايدي كاملاً من تفاصيل التحويل في تطبيق بينانس أو محفظتك.",
    "txid_used": "هذا الايدي مستخدم من قبل — لا يمكن الشراء به مرة أخرى.",
    "txid_amount_low": "المبلغ المحوَّل أقل من المطلوب — أكمل الفرق بعملية جديدة أو أرسل صورة السند.",
    "txid_error": "تعذر التحقق الآن — حاول بعد دقيقة، أو أرسل صورة السند.",
}

_BUY_INVITE_LABELS = {
    "email": "البريد الإلكتروني",
    "phone": "رقم الجوال",
    "username": "اسم المستخدم",
    "telegram_id": "معرّف تيليجرام",
    "text": "النص المطلوب",
}

_SUPPLIER_STATUS_AR = {
    "pending": "قيد الانتظار",
    "processing": "قيد المعالجة",
    "completed": "تم التسليم",
    "failed": "مرفوض",
    "cancelled": "ملغي",
}

# Same hardcoded map as the bot (supplier_buy.py): the admin buys from the
# supplier Telegram bot as a normal user, then pastes the content.
_SUPPLIER_TELEGRAM_BOTS = {1: "stackvault_bot", 2: "Pandora_Digital_bot", 6: "storeBatmanBot", 8: "YEMENONlNEBOT"}


def _supplier_start_param(supplier_id, external_id):
    """Deep-link start param for the supplier bot button.

    Bot Rise (8) opens a service by its own numeric service id
    (verified live 2026-12-26: ?start=store-stars-100 answered
    "service not found, service id: store-stars-100"). Our external
    ids carry an invented section prefix, so strip it for the
    numeric sections (smm/digital/game). Other Bot Rise sections
    (sms/store/tg) have no known service id: plain bot link.
    """
    ext = str(external_id or "")
    if int(supplier_id or 0) == 8:
        for prefix in ("smm-", "digital-", "game-"):
            if ext.startswith(prefix) and ext[len(prefix):].isdigit():
                return ext[len(prefix):]
        return ""
    return ext



def _is_botrise_autobuy(supplier_id, external_id) -> bool:
    """Auto-purchase: all Bot Rise sections."""
    ext = str(external_id or "")
    if ext.startswith(("smm-", "sms-")):
        # v314: activation numbers auto-buy from any supplier
        # (Bot Rise 8 and HeroSMS 9 alike), featured or not.
        return True
    return (
        int(supplier_id or 0) == 8
        and ext.split("-", 1)[0] in
        ("digital", "sms", "tg", "game", "store", "smm", "wa")
        and "-" in ext
    )

def _buy_error_text(request):
    err = (request.query_params.get("err") or "").strip()
    if err.startswith("txid_"):
        reason = err[5:]
        if reason in _TXID_ERROR_AR:
            return _TXID_ERROR_AR[reason]
        return _BUY_ERROR_AR.get(err)
    return _BUY_ERROR_AR.get(err)


def _local_unit_usd(sub, rates):
    """Exact USD charge for one local unit: the displayed YER sticker price

    (price_yer) converted exactly to USD, else the stored USD price.
    """
    if getattr(sub, "price_yer", None) is not None:
        return convert_to_usd(int(sub.price_yer), "YER", rates)
    return Decimal(str(sub.price))


def _local_buy_info(sub, rates, qty):
    """Buy-card data for a local product, or None when not purchasable."""
    if sub.price is None or qty <= 0:
        return None
    unit_usd = _local_unit_usd(sub, rates)
    if getattr(sub, "price_yer", None) is not None:
        unit_yer = int(sub.price_yer)
        unit_sar = (
            Decimal(unit_yer) / Decimal(str(rates["sar_to_yer"]))
        ).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    else:
        prices = convert_price(sub.price, rates)
        unit_yer = int(prices["yer"])
        unit_sar = prices["sar"]
    return {
        "url": f"/shop/buy/local/{sub.id}",
        "max_qty": qty,
        "min_qty": 1,
        "default_qty": 1,
        "is_smm": False,
        "unit_usd": str(unit_usd),
        "unit_sar": str(unit_sar),
        "unit_yer": str(unit_yer),
        "delivery_type": (sub.delivery_type or "codes").lower(),
    }


def _smm_min_qty(prod):
    """Minimum order quantity for an SMM service from raw_data (v75)."""
    raw = getattr(prod, "raw_data", None)
    seen = [raw]
    if isinstance(raw, dict):
        seen += [raw.get("raw"), raw.get("service"), raw.get("item")]
    for src in seen:
        if not isinstance(src, dict):
            continue
        for key in ("min", "min_quantity", "minimum", "min_qty"):
            try:
                value = int(float(str(src.get(key)).strip()))
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
    return 10


def _smm_max_qty(prod):
    """Maximum order quantity for an SMM service from raw_data."""
    raw = getattr(prod, "raw_data", None)
    seen = [raw]
    if isinstance(raw, dict):
        seen += [raw.get("raw"), raw.get("service"), raw.get("item")]
    for src in seen:
        if not isinstance(src, dict):
            continue
        for key in ("max", "max_quantity", "maximum", "max_qty"):
            try:
                value = int(float(str(src.get(key)).strip()))
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
    return 10000000


def _smm_qty_ok(prod, qty):
    """SMM quantity = actual count, must sit within raw min/max."""
    if not _is_smm_product(prod):
        return True
    return _smm_min_qty(prod) <= qty <= _smm_max_qty(prod)


def _clean_target_url(value):
    """SMM target link from the buy form; plain text, capped (v75)."""
    return str(value or "").strip()[:500]


def _target_kind(prod):
    """Bot Rise sections unfulfillable without a target (mirrors bot)."""
    ext = str(getattr(prod, "external_id", "") or "")
    # v266: SMM services need a target from ANY supplier
    # (igcpanel supplier 10 included), like Bot Rise.
    if ext.startswith("smm-"):
        _t = (str(getattr(prod, "category", "") or "") + " "
              + str(getattr(prod, "name", "") or "")).lower()
        if any(k in _t for k in ("شحن", "بوبجي", "ببجي", "فري فاير",
                                 "pubg", "free fire")):
            return "game"
        if any(k in _t for k in ("اشتراك", "رقمي", "بطاقة", "كود")):
            return ""
        return "smm"
    if int(getattr(prod, "supplier_id", 0) or 0) != 8:
        return ""
    for prefix, kind in (("game-", "game"), ("store-", "store")):
        if ext.startswith(prefix):
            return kind
    return ""


def _target_ok(prod, target_url):
    """Server-side target validation; returns cleaned target or None."""
    kind = _target_kind(prod)
    value = _clean_target_url(target_url)
    if not kind:
        return value
    if not value or value == "/cancel":
        return None
    if kind == "smm":
        return value if "." in value and " " not in value else None
    if kind == "store":
        value = value.replace("https://t.me/", "").replace("http://t.me/", "")
        value = value.replace("t.me/", "").lstrip("@").strip()
        return value if value and " " not in value else None
    return value


def _target_admin_lines(target_url):
    if not target_url:
        return []
    return [f"رابط الهدف: <code>{html.escape(target_url)}</code>"]


_SMS_SAFETY_LINES = (
    "لا تراسل من الرقم إلا بعد مرور 24 ساعة على تفعيله.",
    "لا تدخل أي مجموعات إلا بعد 8 أيام.",
    "تجنب الإرسال بكثرة وإرسال الصور والفيديوهات في البداية.",
    "فعّل التحقق بخطوتين وضع رقماً سرياً خاصاً بك.",
    "تجنب وضع صورة شخصية لمدة 5 أيام.",
    "لا تنقل الرقم إلى واتساب آخر خلال أول 24 ساعة.",
    "لا ترسل لأي رقم غير مسجل في هاتفك.",
)


def _product_summary(external_id, description, delivery_label=None):
    """Arabic buy summary shown above the buy card (v75).

    Warranty wording for activation numbers is the user's approved
    clause: warranty covers activation/code delivery only.
    """
    ext = str(external_id or "")
    desc_low = str(description or "").lower()
    summary = {"lines": [], "warning": None, "instructions": []}
    if ext.startswith("sms-"):
        summary["lines"] = [
            "ماذا تستلم: رقماً وكود تفعيل لمرة واحدة.",
            "زمن التسليم: بعد تأكيد الدفع ومراجعة الطلب.",
            "ما نحتاجه منك: لا شيء قبل الشراء؛ استخدم الرقم بعد التفعيل حسب التعليمات أسفل هذا الملخص.",
            "الضمان: الضمان فقط لتفعيل الرقم واستلام الكود؛ بمجرد وصول الكود إليك يُحتسب الرقم مُسلَّماً وتُخصم قيمته، ولا يشمل الضمان بقاء الرقم أو حمايته من الحظر أو السحب لاحقاً.",
        ]
        summary["instructions"] = list(_SMS_SAFETY_LINES) + [
            "إخلاء المسؤولية: دورنا وسيط بين المورد والمشتري، ولا نستطيع استرداد الرقم أو رفع شكوى عنه إن حُظر أو سُحب لاحقاً، لأن ذلك من شركة واتساب نفسها. اتباع التعليمات أعلاه يحافظ على رقمك بشكل صحيح.",
        ]
    elif ext.startswith("smm-"):
        summary["lines"] = [
            "ماذا تستلم: تنفيذ خدمة الزيادة على الرابط الذي تدخله عند الشراء.",
            "زمن التسليم: التنفيذ تدريجي، وقد يستغرق من ساعات إلى أيام حسب الخدمة والكمية.",
            "ما نحتاجه منك: رابط صحيح وعام، وكمية لا تقل عن الحد الأدنى.",
            "الضمان: يُنفَّذ الطلب على الرابط المدخل؛ تأكد من صحة الرابط وأنه عام قبل الشراء، ولا تكرر الطلب على نفس الرابط أثناء التنفيذ.",
        ]
    elif ext.startswith("store-"):
        summary["lines"] = [
            "ماذا تستلم: يُسلَّم على معرّف حساب تيليجرام الذي تكتبه قبل الشراء.",
            "زمن التسليم: بعد تأكيد الدفع ومراجعة الطلب.",
            "ما نحتاجه منك: تأكد من صحة المعرّف قبل الشراء.",
            "الضمان: على التسليم للمعرّف المكتوب؛ الخطأ في المعرّف لا يمكن استرجاعه.",
        ]
    elif ext.startswith("game-"):
        summary["lines"] = [
            "ماذا تستلم: شحناً على معرّف اللاعب الذي تكتبه قبل الشراء.",
            "زمن التسليم: بعد تأكيد الدفع ومراجعة الطلب.",
            "ما نحتاجه منك: تأكد من صحة المعرّف قبل الشراء.",
            "الضمان: على الشحن للمعرّف المكتوب؛ الشحن لا يُسترجع بعد تنفيذه.",
        ]
    elif ext.startswith(("tg-", "wa-ready-")):
        summary["lines"] = [
            "ماذا تستلم: رقماً وكود تفعيل لمرة واحدة.",
            "زمن التسليم: بعد تأكيد الدفع ومراجعة الطلب.",
            "ما نحتاجه منك: لا شيء قبل الشراء؛ استخدم الرقم فور استلامه.",
            "الضمان: الضمان فقط لتفعيل الرقم واستلام الكود، ولا يشمل بقاء الرقم أو حمايته من الحظر لاحقاً.",
        ]
    elif ext.startswith("digital-"):
        summary["lines"] = [
            "ماذا تستلم: بيانات التفعيل بعد مراجعة الطلب.",
            "زمن التسليم: بعد تأكيد الدفع ومراجعة الطلب.",
            "ما نحتاجه منك: أي بيانات يطلبها منك المشرف بعد الشراء لإتمام التفعيل.",
            "الضمان: على التفعيل الأول ما لم يُذكر غير ذلك في وصف المنتج.",
        ]
    else:
        summary["lines"] = [
            "ماذا تستلم: " + (f"اشتراكاً بطريقة التسليم: {delivery_label}." if delivery_label else "المنتج كما هو موصوف في وصف المنتج."),
            "زمن التسليم: بعد تأكيد الدفع ومراجعة الطلب.",
            "ما نحتاجه منك: أي بيانات يطلبها منك المشرف بعد الشراء لإتمام التفعيل.",
            "الضمان: حسب مدة الضمان وشروط التفعيل المذكورة في وصف المنتج.",
        ]
        if any(k in desc_low for k in ("warranty", "guarantee", "ضمان", "card required", "requires card", "momo", "بطاقة")):
            summary["warning"] = "⚠️ راجع مدة الضمان وشروط التفعيل في الوصف قبل الشراء؛ قد يكون الضمان قصيراً أو التفعيل مشروطاً ببطاقة أو وسيلة دفع."
    return summary


def _is_smm_product(prod):
    """True for Bot Rise boost services (external_id smm-*)."""
    return str(getattr(prod, "external_id", "") or "").startswith("smm-")


def _smm_per_1000(prod):
    """v277: panel digital items (max qty 1 / subscriptions) are
    priced per piece, not per 1000."""
    if not _is_smm_product(prod):
        return False
    _t = (str(getattr(prod, "category", "") or "") + " "
          + str(getattr(prod, "name", "") or "")).lower()
    if any(k in _t for k in ("اشتراك", "رقمي", "بطاقة", "كود",
                             "شحن", "بوبجي", "فري فاير")):
        return False
    return _smm_max_qty(prod) > 1


def _supplier_unit_price(prod):
    """Per-single-unit selling price (v77).

    SMM selling_price is stored PER 1000 (bot_rise price_per_1000_usd
    with margin applied in sync), so one follower/view costs
    selling_price / 1000. Every other product sells per piece.
    """
    price = Decimal(str(prod.selling_price))
    return price / Decimal(1000) if _smm_per_1000(prod) else price


def _supplier_cost_unit(prod):
    """Per-single-unit cost price; SMM cost is also stored per 1000."""
    cost = Decimal(str(getattr(prod, "cost_price", None) or 0))
    return cost / Decimal(1000) if _smm_per_1000(prod) else cost


def _supplier_order_total(prod, qty):
    """(unit_price, total) for a supplier order (v77).

    SMM totals keep sub-cent precision ($0.42/1000 x 100 = $0.042);
    other products keep the historical cent rounding.
    """
    unit = _supplier_unit_price(prod)
    quantum = (
        Decimal("0.000001") if _is_smm_product(prod) else Decimal("0.01"))
    total = (unit * qty).quantize(quantum, rounding=ROUND_HALF_UP)
    return unit, total


_FOLDER_SEARCH_ALIASES = {
    "واتساب": "whatsapp",
    "تيليجرام": "telegram",
    "تليجرام": "telegram",
    "انستجرام": "instagram",
    "انستقرام": "instagram",
    "انستغرام": "instagram",
    "فيسبوك": "facebook",
    "تيك توك": "tiktok",
    "تيكتوك": "tiktok",
    "يوتيوب": "youtube",
    "سناب": "snapchat",
    "تويتر": "twitter",
    "ديسكورد": "discord",
    # v239 spelling variants
    "وتساب": "whatsapp", "تلقرام": "telegram",
    "تليقرام": "telegram", "انستا": "instagram",
    "يوتيب": "youtube", "تكتوك": "tiktok", "دسكورد": "discord",
}


def _subtree_folder_ids(folders, root_ids):
    """root_ids plus every descendant folder id (v77)."""
    children = {}
    for f in folders:
        children.setdefault(f.parent_id, []).append(f.id)
    out, seen, stack = [], set(), list(root_ids)
    while stack:
        fid = stack.pop()
        if fid in seen:
            continue
        seen.add(fid)
        out.append(fid)
        stack.extend(children.get(fid, []))
    return out


def _folder_search_ids(folders, query, current_ids):
    """(folder ids, folder_name_matched) for a folder search (v77).

    Searching inside a folder covers its whole subtree; searching
    at the supplier root covers every folder. A query matching a
    folder name (واتساب -> WhatsApp folder) narrows to that
    folder's subtree and the caller must drop the product-name
    filter, since product names rarely repeat the platform name.
    """
    if current_ids:
        scope = _subtree_folder_ids(folders, current_ids)
    else:
        scope = [f.id for f in folders]
    q = _normalize_ar(query)
    alias = _FOLDER_SEARCH_ALIASES.get(q)
    matched = [
        f.id for f in folders
        if q and (q in _normalize_ar(f.name)
                  or (alias and alias in _normalize_ar(f.name)))
    ]
    if matched:
        keep = set(_subtree_folder_ids(folders, matched))
        return [fid for fid in scope if fid in keep], True
    return scope, False


def _supplier_buy_info(prod, rates):
    """Buy-card data for a supplier product, or None when not purchasable."""
    if not _sellable_price(prod.selling_price):
        return None
    stock = int(prod.stock or 0)
    if not prod.is_available or (not prod.is_unlimited and stock <= 0):
        return None
    prices = convert_price(prod.selling_price, rates)
    _is_smm = _is_smm_product(prod)
    _min_qty = _smm_min_qty(prod) if _is_smm else 1
    # v77: SMM selling_price is per 1000; the buy card multiplies the
    # unit price by qty, so hand it the per-single-unit price in all
    # three currencies (divide the per-1000 conversion, never convert
    # the sub-cent unit, which would round to $0.00).
    _div = Decimal(1000) if _smm_per_1000(prod) else Decimal(1)
    return {
        "url": f"/shop/buy/supplier/{prod.supplier_id}/{prod.id}",
        "max_qty": _smm_max_qty(prod) if _is_smm else (999 if prod.is_unlimited else stock),
        "min_qty": _min_qty,
        "default_qty": _min_qty,
        "is_smm": _is_smm,
        "target_kind": _target_kind(prod),
        "target_label": {"smm": "رابط المنشور أو الصفحة المطلوب تنفيذ الخدمة عليها", "game": "معرّف اللاعب داخل اللعبة (Player ID)", "store": "معرّف حساب تيليجرام الذي سيستلم الاشتراك"}.get(_target_kind(prod), ""),
        "target_example": {"smm": "مثال: https://www.facebook.com/share/p/xxxx — وتأكد أن المنشور عام", "game": "مثال: 512345678 — تجده في ملفك داخل اللعبة", "store": "مثال: @username"}.get(_target_kind(prod), ""),
        "target_placeholder": {"smm": "الصق رابط الحساب أو المنشور هنا", "game": "اكتب معرف اللاعب هنا", "store": "اكتب اسم المستخدم هنا"}.get(_target_kind(prod), ""),
        "unit_usd": str(Decimal(str(prod.selling_price)) / _div),
        "unit_sar": str(Decimal(str(prices["sar"])) / _div),
        "unit_yer": str(Decimal(int(prices["yer"])) / _div),
        "delivery_type": None,
        "balance_only": int(prod.supplier_id or 0) == 8 or _is_smm,
    }


def _local_order_display(order, delivery_type):
    """(status_ar, needs_data, field_label) for a local order row."""
    if order.delivered_content:
        return "تم التسليم", False, None
    status = (order.status or "")
    # v14.6: terminal statuses win over the delivery-type fallback below —
    # a rejected invite/manual order must read "مرفوض", not "قيد التفعيل".
    if status in ("failed", "rejected"):
        return "مرفوض", False, None
    if status == "cancelled":
        return "ملغي", False, None
    # v15: awaiting_data wins over "completed" — an approved invite/manual
    # order is not complete until the customer data arrives and the admin
    # activates it; the data form must stay visible (needs_data=True).
    if getattr(order, "awaiting_data", False):
        return ("بانتظار بياناتك", True,
                _BUY_INVITE_LABELS.get(order.awaiting_field_type or "email", "البيانات المطلوبة"))
    # v15: an approved invite/manual order with nothing delivered yet is
    # "قيد التفعيل", not "مكتمل" — activation is still pending.
    if status == "completed" and delivery_type in ("invite", "manual"):
        return "قيد التفعيل", False, None
    if status == "completed":
        return "مكتمل", False, None
    if status == "pending" and (getattr(order, "payment_type", "") or "") == "wallet":
        return "قيد المراجعة", False, None
    if delivery_type == "invite":
        return "قيد التفعيل", False, None
    if delivery_type == "manual":
        return "قيد التفعيل", False, None
    return {
        "pending": "قيد الانتظار",
        "approved": "تمت الموافقة",
        "rejected": "مرفوض",
        "completed": "مكتمل",
        "cancelled": "ملغي",
    }.get(status, status), False, None


def _instr_keyboard(order_id):
    """Inline button opening the bot admin-instructions flow for an order.

    The site bot is the bot itself (set_shop_bot), so this callback is
    handled by local_buy_admin.admin_order_instr_handler.
    """
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=" إرسال التعليمات للعميل",
            callback_data=f"admin_order_instr:{order_id}",
            style="success",
        ),
    ]])


async def _notify_buy_admins(text, keyboard=None):
    """Send a Telegram message to all admins via the site bot handle.

    Never fails a purchase: a missing bot or a failed send is only logged.
    """
    if _shop_bot is None:
        logger.warning("shop buy: no shop bot configured, admin notification skipped")
        return
    for admin_id in _topup_admin_ids():
        try:
            await _shop_bot.send_message(admin_id, text, parse_mode="HTML", reply_markup=keyboard)
        except Exception:
            logger.warning("shop buy: failed to notify admin %s", admin_id, exc_info=True)

async def _post_site_local_purchase(sub_name, qty, total, pay_name, buyer_id, order_id):
    """Purchase post to updates channel for instant codes delivery on site.
    Invite/manual site orders post later, when admin sends instructions
    (local_buy_admin, once-only guard on delivered_content)."""
    if _shop_bot is None:
        return
    try:
        from bot.misc.services.updates_channel import send_purchase_post
        await send_purchase_post(_shop_bot, sub_name, qty, f"${float(total):.2f}", pay_name, buyer_id, order_id)
    except Exception:
        logger.warning("shop local purchase post failed", exc_info=True)



def _buy_redirect(url):
    """POST-redirect-GET: 303 so the browser re-issues the redirect as GET.

    A 307 keeps the POST and /shop/orders (and /shop/login, detail pages)
    only accept GET, so the browser gets 405 Method Not Allowed even
    though the purchase itself succeeded.
    """
    return RedirectResponse(url, status_code=303)

async def _record_buy_agreement(kind, order_id, tid, product_name):
    """v234: internal snapshot that the buyer confirmed the light buy
    popup (description + warranty as written + store rules) on the site.
    Fail-open: never breaks a completed purchase."""
    try:
        async with Database().session() as session:
            await session.execute(text(
                "CREATE TABLE IF NOT EXISTS site_order_agreements ("
                "id BIGSERIAL PRIMARY KEY, kind TEXT NOT NULL, "
                "order_id BIGINT NOT NULL, user_id BIGINT NOT NULL, "
                "product_name TEXT NOT NULL DEFAULT '', "
                "agreed_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
            await session.execute(text(
                "INSERT INTO site_order_agreements (kind, order_id, user_id, product_name) "
                "VALUES (:k, :o, :u, :n)"),
                {"k": str(kind), "o": int(order_id), "u": int(tid),
                 "n": str(product_name or "")[:300]})
            await session.commit()
    except Exception:
        logger.warning("record buy agreement failed", exc_info=True)


async def shop_buy_local(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    _blocked = await _guard_site_block(request)
    if _blocked is not None:
        return _blocked
    """Buy a local subscription from balance. Mirrors bot payment_balance_handler."""
    auth = _shop_auth(request)
    if auth is None:
        return _buy_redirect("/shop/login")
    tid = auth["telegram_id"]
    try:
        sub_id = int(request.path_params["sub_id"])
    except (KeyError, TypeError, ValueError):
        return _buy_redirect("/shop")
    try:
        body = await request.body()
        data = parse_qs(body.decode("utf-8", "replace"))
        qty = int((data.get("qty") or ["1"])[0])
        agreed = (data.get("agreed") or [""])[0] == "1"
    except (TypeError, ValueError):
        qty = 0
    rates = await get_currency_rates()
    detail_url = f"/shop/product/local/{sub_id}"

    def _fail(code):
        return _buy_redirect(f"{detail_url}?err={code}")

    if qty < 1:
        return _fail("invalid_qty")
    try:
        async with Database().session() as session:
            user = (await session.execute(
                select(User).where(User.telegram_id == tid).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                return _fail("failed")
            sub = (await session.execute(
                select(LocalSubscription).where(LocalSubscription.id == sub_id).with_for_update()
            )).scalar_one_or_none()
            if sub is None or not sub.is_active:
                return _fail("not_found")
            delivery_type = (sub.delivery_type or "codes").lower()
            cpp = max(1, int(sub.codes_per_purchase or 1))
            unit_usd = _local_unit_usd(sub, rates)
            total = unit_usd * qty
            balance = Decimal(str(user.balance or 0))
            if balance < total:
                return _fail("insufficient")
            if delivery_type == "codes":
                required_codes = qty * cpp
                free_count = (await session.execute(
                    select(sa_func.count()).select_from(LocalSubscriptionCode).where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,  # noqa: E712
                    )
                )).scalar() or 0
                if int(free_count) < required_codes:
                    return _fail("no_codes")
            else:
                if int(sub.quantity or 0) < qty:
                    return _fail("out_of_stock")
                required_codes = 0
            codes = []
            if required_codes > 0:
                result = await session.execute(
                    select(LocalSubscriptionCode).where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,  # noqa: E712
                    ).options(noload(LocalSubscriptionCode.subscription)).order_by(LocalSubscriptionCode.id).limit(required_codes).with_for_update()
                )
                codes = list(result.scalars().all())
                if len(codes) < required_codes:
                    return _fail("no_codes")
            # Exact deduction (10dp) + Operations row, inside the same transaction.
            user.balance = balance - total
            session.add(Operations(user_id=tid, operation_value=-total))
            if delivery_type != "codes":
                sub.quantity = int(sub.quantity or 0) - qty
            invite_field = (sub.invite_field_type or "email").lower()
            now = datetime.now(timezone.utc)
            order = LocalSubscriptionOrder(
                user_id=tid,
                subscription_id=sub_id,
                quantity=qty,
                unit_price=unit_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                total_price=total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                payment_method_id=None,
                payment_type="balance",
                status="completed",
                decided_at=now,
                awaiting_data=(delivery_type == "invite" and invite_field not in ("none", "text")),
                awaiting_field_type=(invite_field if delivery_type == "invite" else None),
            )
            session.add(order)
            await session.flush()
            for code in codes:
                code.is_used = True
                code.used_by = tid
                code.order_id = order.id
                code.used_at = now
            if codes:
                order.delivered_content = "\n".join(" " + c.content for c in codes)
            await session.commit()
            order_id = order.id
            sub_name = str(sub.name)
    except Exception:
        logger.exception("shop buy local failed")
        return _fail("failed")
    if delivery_type in ("invite", "manual"):
        field_line = ""
        if delivery_type == "invite":
            field_line = ("التسليم: نص عام (أرسل التعليمات للعميل)." if invite_field == "text" else f"البيانات المطلوبة: {_BUY_INVITE_LABELS.get(invite_field, 'البيانات المطلوبة')} (سيُرسلها العميل من صفحة طلباتي)")
        await _notify_buy_admins("\n".join([
            "🛒 <b>طلب شراء جديد من الموقع (محلي)</b>",
            "====================",
            f"رقم الطلب: <code>#{order_id}</code>",
            f"العميل: <code>{tid}</code>",
            f"المنتج: <b>{sub_name}</b>",
            f"الكمية: <b>{qty}</b>",
            f"الإجمالي: <b>${total:.2f}</b>",
            "طريقة الدفع: <b>رصيد الموقع</b>",
            f"نوع التسليم: <b>{_DELIVERY_LABELS.get(delivery_type, delivery_type)}</b>",
            field_line,
            "====================",
            "فعّل الاشتراك للعميل كما تفعل في البوت.",
        ]), keyboard=_instr_keyboard(order_id) if (delivery_type == "manual" or invite_field == "text") else None)
    if delivery_type == "codes":
        await _post_site_local_purchase(sub_name, qty, total, "رصيد الموقع", tid, order_id)
    if agreed:
        await _record_buy_agreement("local", order_id, tid, sub_name)
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {sub_name} ×{qty} — ${total:.2f} (رصيد)")
    return _buy_redirect(f"/shop/orders?bought=local:{order_id}")

async def shop_buy_supplier(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    _blocked = await _guard_site_block(request)
    if _blocked is not None:
        return _blocked
    """Buy a supplier product from balance. Mirrors bot supplier_buy_balance:

    same tables, same locks, same manual fulfillment (no supplier order API).
    The admin gets the same message + buttons as the bot, so the admin
    workflow (sb_send_content / sb_reject) is unchanged.
    """
    auth = _shop_auth(request)
    if auth is None:
        return _buy_redirect("/shop/login")
    tid = auth["telegram_id"]
    try:
        supplier_id = int(request.path_params["supplier_id"])
        product_id = int(request.path_params["product_id"])
    except (KeyError, TypeError, ValueError):
        return _buy_redirect("/shop")
    try:
        body = await request.body()
        data = parse_qs(body.decode("utf-8", "replace"))
        qty = int((data.get("qty") or ["1"])[0])
        agreed = (data.get("agreed") or [""])[0] == "1"
        target_url = _clean_target_url((data.get("target_url") or [""])[0])
    except (TypeError, ValueError):
        qty = 0
        target_url = ""
    rates = await get_currency_rates()
    detail_url = f"/shop/product/supplier/{supplier_id}/{product_id}"

    def _fail(code):
        return _buy_redirect(f"{detail_url}?err={code}")

    if qty < 1:
        return _fail("invalid_qty")
    try:
        async with Database().session() as session:
            user = (await session.execute(
                select(User).where(User.telegram_id == tid).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                return _fail("failed")
            product = (await session.execute(
                select(SupplierProduct).where(SupplierProduct.id == product_id).with_for_update()
            )).scalar_one_or_none()
            if product is None or product.supplier_id != supplier_id or not product.is_visible:
                return _fail("not_found")
            _primary_product = product
            product = await _s8_overlay_one(product, session)
            if product is None or not product.is_visible:
                return _fail("not_found")
            _sup = await session.get(Supplier, supplier_id)
            if _sup is None or not _sup.is_active:
                return _fail("unavailable")
            if _v243_product_guard(product, _sup):
                return _fail("not_found")
            target_url = _target_ok(product, target_url)
            if target_url is None:
                return _fail("target_required")
            if not _sellable_price(product.selling_price):
                return _fail("not_found")
            if not _smm_qty_ok(product, qty):
                return _fail("invalid_qty")
            unit, total = _supplier_order_total(product, qty)
            # v317: double-click must not buy twice. Same user,
            # product and quantity within 15 seconds returns the
            # existing order instead of charging again.
            from datetime import datetime as _dt, timezone as _tz, timedelta as _td
            _recent = (await session.execute(
                select(SupplierOrder).where(
                    SupplierOrder.user_id == tid,
                    SupplierOrder.product_id == product_id,
                    SupplierOrder.quantity == qty,
                    SupplierOrder.status.in_(("pending", "processing")),
                    SupplierOrder.created_at >= _dt.now(_tz.utc) - _td(seconds=15),
                ).order_by(SupplierOrder.id.desc()).limit(1)
            )).scalar_one_or_none()
            if _recent is not None:
                return _buy_redirect(
                    f"/shop/orders?bought=supplier:{_recent.id}")
            balance = Decimal(str(user.balance or 0))
            if balance < total:
                return _fail("insufficient")
            if not _is_smm_product(product) and not product.is_unlimited and int(product.stock or 0) < qty:
                return _fail("out_of_stock")
            _own_ready = None
            if str(product.external_id or "").startswith("own-ready-"):
                if qty != 1:
                    return _fail("invalid_qty")
                _cc = str(product.external_id).rsplit("-", 1)[-1]
                _rows = (await session.execute(text(
                    "SELECT id,phone,email FROM ready_accounts "
                    "WHERE status='ready' ORDER BY id FOR UPDATE"))).all()
                for _r in _rows:
                    if _ready_country(_r[1] or "")[2] == _cc:
                        _own_ready = _r
                        break
                if _own_ready is None:
                    return _fail("out_of_stock")
                await session.execute(text(
                    "UPDATE ready_accounts SET status='reserved' WHERE id=:i"),
                    {"i": _own_ready[0]})
            user.balance = balance - total
            session.add(Operations(user_id=tid, operation_value=-total))
            if not _is_smm_product(product) and not product.is_unlimited:
                _primary_product.stock = max(
                    0, int(_primary_product.stock or 0) - qty)
            order = SupplierOrder(
                supplier_id=product.supplier_id,
                user_id=tid,
                product_id=product_id,
                quantity=qty,
                cost_price=product.cost_price,
                selling_price=unit,
                profit=(unit - _supplier_cost_unit(product)) * qty,
                status="processing" if _own_ready else "pending",
                response_data={
                    **({"sms": {"state": "waiting", "phone": _own_ready[1],
                                 "email": _own_ready[2],
                                 "ready_account_id": _own_ready[0],
                                 "own_ready": True, "service": "whatsapp",
                                 "bought_at": __import__("datetime").datetime.now(
                                     __import__("datetime").timezone.utc).isoformat()}}
                       if _own_ready else {}),
                    "payment_method": "balance",
                    "target_url": target_url,
                    "total_usd": str(total.quantize(Decimal("0.000001"))),
                    "unit_price_usd": str(unit.quantize(Decimal("0.000001"))),
                },
            )
            session.add(order)
            await session.commit()
            await session.refresh(order)
            order_id = order.id
            product_name = str(product.name)
            product_external_id = str(getattr(product, "external_id", "") or "")
            product_in_local = bool(getattr(product, "show_in_local", False))
    except Exception:
        logger.exception("shop buy supplier failed")
        return _fail("failed")
    supplier_name = "-"
    supplier_internal_name = "-"
    supplier_icon = ""
    try:
        async with Database().session() as session:
            supplier = await session.get(Supplier, supplier_id)
            if supplier is not None:
                supplier_name = supplier.display_name or supplier.name or "-"
                supplier_internal_name = supplier.name or "-"
                supplier_icon = supplier.icon_emoji or ""
    except Exception:
        logger.warning("shop buy supplier: supplier lookup failed", exc_info=True)
    if product_in_local:
        supplier_note = "<b>ملاحظة: هذا المنتج منقول إلى الاشتراكات المميزة، لذلك لن يظهر في قسم الموردين في البوت. اشترِه من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"
    else:
        supplier_note = "<b>اشترِ المنتج من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"
    if str(product_external_id or "").startswith("sms-"):
        supplier_note = "<b>رقم تفعيل: اضغط شراء من المورد الآن، فيصل الرقم للعميل مع زرّي جلب الكود والإلغاء تلقائياً.</b>"
    if str(product_external_id or "").startswith(("wa-ready-", "tg-")):
        supplier_note = "<b>رقم جاهز: اضغط شراء من المورد الآن، فيصل الرقم للعميل مباشرة مع التعليمات وزر جلب الكود، وزر الإلغاء عندك أنت فقط.</b>"
    if str(product_external_id or "").startswith("own-ready-"):
        supplier_note = "<b>حسابنا الجاهز: حُجز حساب للعميل ووصل الرقم وزر جلب الكود في طلباته، لا شراء من مورد.</b>"
    admin_text = "\n".join([
        f"{supplier_icon} <b>طلب شراء جديد من {supplier_name}</b>",
        "====================",
        f"رقم الطلب: <code>#{order_id}</code>",
        f"العميل: <code>{tid}</code>",
        f"المنتج: <b>{product_name}</b>",
        f"المورد: <b>{supplier_name}</b>",
        f"اسم المورد الداخلي: <b>{supplier_internal_name}</b> (ID: {supplier_id})",
        f"المعرّف الخارجي: <code>{product_external_id or '-'}</code>",
        f"الكمية: <b>{qty}</b>",
        f"الاجمالي: <b>${total:.2f}</b>",
        *_target_admin_lines(target_url),
        "طريقة الدفع: <b>رصيد الموقع</b>",
        "====================",
        supplier_note,
    ])
    keyboard = None
    try:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        rows = []
        if _is_botrise_autobuy(supplier_id, product_external_id):
            rows.append([InlineKeyboardButton(text="🛒 شراء من المورد الآن", callback_data=f"sb_autobuy:{order_id}", style="primary")])
        bot_handle = _SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
        if str(product_external_id or "").startswith(("sms-", "wa-ready-", "tg-")):
            bot_handle = ""
        if bot_handle:
            rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=(f"https://t.me/{bot_handle}?start={_supplier_start_param(supplier_id, product_external_id)}" if _supplier_start_param(supplier_id, product_external_id) else f"https://t.me/{bot_handle}"))])
        if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
            if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
                rows.append([InlineKeyboardButton(text="📤 إرسال الاشتراك للعميل", callback_data=f"sb_send_content:{order_id}")])
        rows.append([InlineKeyboardButton(text="❌ رفض الطلب", callback_data=f"sb_reject:{order_id}")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    except Exception:
        logger.warning("shop buy supplier: keyboard build failed", exc_info=True)
    await _notify_buy_admins(admin_text, keyboard)
    if agreed:
        await _record_buy_agreement("supplier", order_id, tid, product_name)
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {product_name} ×{qty} — ${total:.2f} (رصيد)")
    return _buy_redirect(f"/shop/orders?bought=supplier:{order_id}")


# --- Shop direct purchase (v14) -------------------------------------------
# Direct purchase alongside balance: Binance Pay / USDT TRC20 via TxID
# (auto-verified, same txid_verify as the wallet top-up) and Yemeni wallets
# via receipt photo (admin review, same base64-JSON pattern as
# shop_wallet_topup_photo). The v13 balance handlers are untouched.
# TxID orders are verified BEFORE any order row is created, and the
# VerifiedTransaction row is inserted in the same commit as the order, so a
# TxID can never pay twice and a failed availability check never burns one.

_PAYMENT_METHOD_AR = {
    "balance": "رصيد",
    "binance": "بايننس",
    "crypto": "كريبتو",
    "wallet": "محفظة",
    "txid": "بايننس/كريبتو",
}


def _buy_photo_keyboard(kind, order_id):
    """Admin review keyboard for a wallet-photo purchase order.

    Handled in the bot (buy_approve / buy_reject), not on the site.
    """
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="تأكيد", callback_data=f"buy_approve:{kind}:{order_id}", style="success"),
        InlineKeyboardButton(text="رفض", callback_data=f"buy_reject:{kind}:{order_id}", style="danger"),
    ]])


async def _verify_purchase_txid(kind, txid, total):
    """Verify a purchase TxID; returns (ok, received, reason)."""
    try:
        if kind == "binance_pay":
            return await verify_binance_pay_txid(txid, total)
        return await verify_tron_usdt_txid(txid, total)
    except Exception:
        logger.exception("shop buy txid verify failed")
        return False, None, "error"


async def shop_buy_local_txid(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    _blocked = await _guard_site_block(request)
    if _blocked is not None:
        return _blocked
    """Buy a local subscription with Binance Pay / USDT TRC20 (TxID).

    Mirrors bot local_buy.binance_code_receive: same verification, same
    order shape (payment_type binance/crypto, payment_reference=txid,
    status completed, codes allocated). No balance is touched.
    Availability (codes / stock) is checked BEFORE verification so a
    failed check never burns the customer's TxID.
    """
    auth = _shop_auth(request)
    if auth is None:
        return _buy_redirect("/shop/login")
    tid = auth["telegram_id"]
    try:
        sub_id = int(request.path_params["sub_id"])
    except (KeyError, TypeError, ValueError):
        return _buy_redirect("/shop")
    try:
        body = await request.body()
        data = parse_qs(body.decode("utf-8", "replace"))
        qty = int((data.get("qty") or ["1"])[0])
        agreed = (data.get("agreed") or [""])[0] == "1"
        method_id = int((data.get("method_id") or ["0"])[0])
        txid = (data.get("txid") or [""])[0].strip()
    except (TypeError, ValueError):
        return _buy_redirect(f"/shop/product/local/{sub_id}?err=invalid_qty")
    rates = await get_currency_rates()
    detail_url = f"/shop/product/local/{sub_id}"

    def _fail(code):
        return _buy_redirect(f"{detail_url}?err={code}")

    if qty < 1:
        return _fail("invalid_qty")
    # --- pre-checks: product, method, availability (no TxID spent yet) ---
    try:
        async with Database().session() as session:
            user = (await session.execute(
                select(User).where(User.telegram_id == tid).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                return _fail("failed")
            sub = (await session.execute(
                select(LocalSubscription).where(LocalSubscription.id == sub_id).with_for_update()
            )).scalar_one_or_none()
            if sub is None or not sub.is_active:
                return _fail("not_found")
            pm = await session.get(PaymentMethod, method_id)
            if pm is None or not pm.is_active:
                return _fail("failed")
            kind = classify_txid_method(pm.name or "")
            if not kind:
                return _fail("failed")
            delivery_type = (sub.delivery_type or "codes").lower()
            cpp = max(1, int(sub.codes_per_purchase or 1))
            unit_usd = _local_unit_usd(sub, rates)
            total = (unit_usd * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if delivery_type == "codes":
                required_codes = qty * cpp
                free_count = (await session.execute(
                    select(sa_func.count()).select_from(LocalSubscriptionCode).where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,  # noqa: E712
                    )
                )).scalar() or 0
                if int(free_count) < required_codes:
                    return _fail("no_codes")
            else:
                if int(sub.quantity or 0) < qty:
                    return _fail("out_of_stock")
                required_codes = 0
            pm_name = str(pm.name)
            sub_name = str(sub.name)
            invite_field = (sub.invite_field_type or "email").lower()
    except Exception:
        logger.exception("shop buy local txid pre-check failed")
        return _fail("failed")
    if kind == "binance_pay":
        txid = normalize_binance_txid(txid)
    if not txid or not validate_txid_format(kind, txid):
        return _fail("txid_invalid")
    # --- replay protection (same shape as the top-up handler) ---
    try:
        async with Database().session() as session:
            await session.run_sync(
                lambda s: VerifiedTransaction.__table__.create(s.bind, checkfirst=True))
            await session.commit()
        async with Database().session() as session:
            used = (await session.execute(
                select(VerifiedTransaction).where(VerifiedTransaction.txid == txid)
            )).scalar_one_or_none()
            if used is not None:
                return _fail("txid_used")
    except Exception:
        logger.exception("shop buy local txid replay check failed")
        return _fail("failed")
    ok, received, reason = await _verify_purchase_txid(kind, txid, total)
    if not ok:
        return _fail(f"txid_{reason or 'error'}")
    received_2dp = Decimal(str(received)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    payment_type = "binance" if kind == "binance_pay" else "crypto"
    # --- VerifiedTransaction + order in one commit ---
    try:
        async with Database().session() as session:
            user = (await session.execute(
                select(User).where(User.telegram_id == tid).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                return _fail("failed")
            sub = (await session.execute(
                select(LocalSubscription).where(LocalSubscription.id == sub_id).with_for_update()
            )).scalar_one_or_none()
            if sub is None or not sub.is_active:
                return _fail("not_found")
            if delivery_type == "codes":
                free_count = (await session.execute(
                    select(sa_func.count()).select_from(LocalSubscriptionCode).where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,  # noqa: E712
                    )
                )).scalar() or 0
                if int(free_count) < required_codes:
                    return _fail("no_codes")
            elif int(sub.quantity or 0) < qty:
                return _fail("out_of_stock")
            codes = []
            if required_codes > 0:
                result = await session.execute(
                    select(LocalSubscriptionCode).where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,  # noqa: E712
                    ).options(noload(LocalSubscriptionCode.subscription)).order_by(LocalSubscriptionCode.id).limit(required_codes).with_for_update()
                )
                codes = list(result.scalars().all())
                if len(codes) < required_codes:
                    return _fail("no_codes")
            session.add(VerifiedTransaction(
                txid=txid, method=kind, user_id=tid,
                amount_usd=received_2dp, used_for="local_buy",
            ))
            now = datetime.now(timezone.utc)
            order = LocalSubscriptionOrder(
                user_id=tid,
                subscription_id=sub_id,
                quantity=qty,
                unit_price=unit_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                total_price=total,
                payment_method_id=method_id,
                payment_type=payment_type,
                status="completed",
                decided_at=now,
                payment_reference=txid,
                awaiting_data=(delivery_type == "invite" and invite_field not in ("none", "text")),
                awaiting_field_type=(invite_field if delivery_type == "invite" else None),
            )
            session.add(order)
            await session.flush()
            for code in codes:
                code.is_used = True
                code.used_by = tid
                code.order_id = order.id
                code.used_at = now
            if codes:
                order.delivered_content = "\n".join(" " + c.content for c in codes)
            if delivery_type != "codes":
                sub.quantity = int(sub.quantity or 0) - qty
            await session.commit()
            order_id = order.id
    except IntegrityError:
        return _fail("txid_used")
    except Exception:
        logger.exception("shop buy local txid failed")
        return _fail("failed")
    if delivery_type in ("invite", "manual"):
        field_line = ""
        if delivery_type == "invite":
            field_line = ("التسليم: نص عام (أرسل التعليمات للعميل)." if invite_field == "text" else f"البيانات المطلوبة: {_BUY_INVITE_LABELS.get(invite_field, 'البيانات المطلوبة')} (سيُرسلها العميل من صفحة طلباتي)")
        await _notify_buy_admins("\n".join([
            "🛒 <b>طلب شراء جديد من الموقع (محلي)</b>",
            "====================",
            f"رقم الطلب: <code>#{order_id}</code>",
            f"العميل: <code>{tid}</code>",
            f"المنتج: <b>{sub_name}</b>",
            f"الكمية: <b>{qty}</b>",
            f"الإجمالي: <b>${total:.2f}</b>",
            f"طريقة الدفع: <b>{pm_name}</b> (تحقق تلقائي - TxID: <code>{txid}</code>)",
            f"نوع التسليم: <b>{_DELIVERY_LABELS.get(delivery_type, delivery_type)}</b>",
            field_line,
            "====================",
            "فعّل الاشتراك للعميل كما تفعل في البوت.",
        ]), keyboard=_instr_keyboard(order_id) if (delivery_type == "manual" or invite_field == "text") else None)
    if delivery_type == "codes":
        await _post_site_local_purchase(sub_name, qty, total, pm_name, tid, order_id)
    if agreed:
        await _record_buy_agreement("local", order_id, tid, sub_name)
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {sub_name} ×{qty} — ${total:.2f} ({pm_name})")
    return _buy_redirect(f"/shop/orders?bought=local:{order_id}")


async def shop_buy_supplier_txid(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    _blocked = await _guard_site_block(request)
    if _blocked is not None:
        return _blocked
    """Buy a supplier product with Binance Pay / USDT TRC20 (TxID).

    Mirrors bot supplier_buy.supplier_txid_handler: same verification,
    same pending SupplierOrder with the TxID in response_data, same admin
    message + sb_send_content / sb_reject buttons. Stock is checked
    before verification and decremented in the same commit as the order.
    """
    auth = _shop_auth(request)
    if auth is None:
        return _buy_redirect("/shop/login")
    tid = auth["telegram_id"]
    try:
        supplier_id = int(request.path_params["supplier_id"])
        if supplier_id == 8:
            return _buy_redirect("/shop/wallet?err=balance_only")
        product_id = int(request.path_params["product_id"])
    except (KeyError, TypeError, ValueError):
        return _buy_redirect("/shop")
    try:
        body = await request.body()
        data = parse_qs(body.decode("utf-8", "replace"))
        qty = int((data.get("qty") or ["1"])[0])
        agreed = (data.get("agreed") or [""])[0] == "1"
        method_id = int((data.get("method_id") or ["0"])[0])
        txid = (data.get("txid") or [""])[0].strip()
        target_url = _clean_target_url((data.get("target_url") or [""])[0])
    except (TypeError, ValueError):
        return _buy_redirect(f"/shop/product/supplier/{supplier_id}/{product_id}?err=invalid_qty")
    rates = await get_currency_rates()
    detail_url = f"/shop/product/supplier/{supplier_id}/{product_id}"

    def _fail(code):
        return _buy_redirect(f"{detail_url}?err={code}")

    if qty < 1:
        return _fail("invalid_qty")
    # --- pre-checks: product, method, stock (no TxID spent yet) ---
    try:
        async with Database().session() as session:
            user = (await session.execute(
                select(User).where(User.telegram_id == tid).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                return _fail("failed")
            product = (await session.execute(
                select(SupplierProduct).where(SupplierProduct.id == product_id).with_for_update()
            )).scalar_one_or_none()
            if product is None or product.supplier_id != supplier_id or not product.is_visible:
                return _fail("not_found")
            _primary_product = product
            product = await _s8_overlay_one(product, session)
            if product is None or not product.is_visible:
                return _fail("not_found")
            _sup = await session.get(Supplier, supplier_id)
            if _sup is None or not _sup.is_active:
                return _fail("unavailable")
            if _v243_product_guard(product, _sup):
                return _fail("not_found")
            target_url = _target_ok(product, target_url)
            if target_url is None:
                return _fail("target_required")
            if not _sellable_price(product.selling_price):
                return _fail("not_found")
            pm = await session.get(PaymentMethod, method_id)
            if pm is None or not pm.is_active:
                return _fail("failed")
            kind = classify_txid_method(pm.name or "")
            if not kind:
                return _fail("failed")
            if not _smm_qty_ok(product, qty):
                return _fail("invalid_qty")
            unit, total = _supplier_order_total(product, qty)
            if not _is_smm_product(product) and not product.is_unlimited and int(product.stock or 0) < qty:
                return _fail("out_of_stock")
            pm_name = str(pm.name)
            product_name = str(product.name)
            cost_price = product.cost_price
            product_external_id = str(getattr(product, "external_id", "") or "")
            product_in_local = bool(getattr(product, "show_in_local", False))
            is_unlimited = bool(product.is_unlimited)
    except Exception:
        logger.exception("shop buy supplier txid pre-check failed")
        return _fail("failed")
    if kind == "binance_pay":
        txid = normalize_binance_txid(txid)
    if not txid or not validate_txid_format(kind, txid):
        return _fail("txid_invalid")
    # --- replay protection (same shape as the top-up handler) ---
    try:
        async with Database().session() as session:
            await session.run_sync(
                lambda s: VerifiedTransaction.__table__.create(s.bind, checkfirst=True))
            await session.commit()
        async with Database().session() as session:
            used = (await session.execute(
                select(VerifiedTransaction).where(VerifiedTransaction.txid == txid)
            )).scalar_one_or_none()
            if used is not None:
                return _fail("txid_used")
    except Exception:
        logger.exception("shop buy supplier txid replay check failed")
        return _fail("failed")
    ok, received, reason = await _verify_purchase_txid(kind, txid, total)
    if not ok:
        return _fail(f"txid_{reason or 'error'}")
    received_2dp = Decimal(str(received)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    # --- VerifiedTransaction + order + stock in one commit ---
    try:
        async with Database().session() as session:
            product = (await session.execute(
                select(SupplierProduct).where(SupplierProduct.id == product_id).with_for_update()
            )).scalar_one_or_none()
            if product is None or product.supplier_id != supplier_id or not product.is_visible:
                return _fail("not_found")
            _primary_product = product
            product = await _s8_overlay_one(product, session)
            if product is None or not product.is_visible:
                return _fail("not_found")
            _sup = await session.get(Supplier, supplier_id)
            if _sup is None or not _sup.is_active:
                return _fail("unavailable")
            if _v243_product_guard(product, _sup):
                return _fail("not_found")
            if not _is_smm_product(product) and not product.is_unlimited and int(product.stock or 0) < qty:
                return _fail("out_of_stock")
            session.add(VerifiedTransaction(
                txid=txid, method=kind, user_id=tid,
                amount_usd=received_2dp, used_for="supplier_buy",
            ))
            if not _is_smm_product(product) and not product.is_unlimited:
                _primary_product.stock = max(
                    0, int(_primary_product.stock or 0) - qty)
            order = SupplierOrder(
                supplier_id=product.supplier_id,
                user_id=tid,
                product_id=product_id,
                quantity=qty,
                cost_price=cost_price,
                selling_price=unit,
                profit=(unit - Decimal(str(cost_price or 0))
                        / (Decimal(1000)
                           if product_external_id.startswith("smm-")
                           else Decimal(1))) * qty,
                status="pending",
                response_data={
                    "payment_method": "txid",
                    "payment_method_id": method_id,
                    "payment_method_name": pm_name,
                    "txid": txid,
                    "verified_amount": str(received_2dp),
                    "total": str(total),
                    "total_usd": str(total.quantize(Decimal("0.000001"))),
                    "unit_price_usd": str(unit.quantize(Decimal("0.000001"))),
                    "target_url": target_url,
                },
            )
            session.add(order)
            await session.commit()
            await session.refresh(order)
            order_id = order.id
    except IntegrityError:
        return _fail("txid_used")
    except Exception:
        logger.exception("shop buy supplier txid failed")
        return _fail("failed")
    supplier_name = "-"
    supplier_internal_name = "-"
    supplier_icon = ""
    try:
        async with Database().session() as session:
            supplier = await session.get(Supplier, supplier_id)
            if supplier is not None:
                supplier_name = supplier.display_name or supplier.name or "-"
                supplier_internal_name = supplier.name or "-"
                supplier_icon = supplier.icon_emoji or ""
    except Exception:
        logger.warning("shop buy supplier txid: supplier lookup failed", exc_info=True)
    if product_in_local:
        supplier_note = "<b>ملاحظة: هذا المنتج منقول إلى الاشتراكات المميزة، لذلك لن يظهر في قسم الموردين في البوت. اشترِه من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"
    else:
        supplier_note = "<b>اشترِ المنتج من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"
    if str(product_external_id or "").startswith("sms-"):
        supplier_note = "<b>رقم تفعيل: اضغط شراء من المورد الآن، فيصل الرقم للعميل مع زرّي جلب الكود والإلغاء تلقائياً.</b>"
    if str(product_external_id or "").startswith(("wa-ready-", "tg-")):
        supplier_note = "<b>رقم جاهز: اضغط شراء من المورد الآن، فيصل الرقم للعميل مباشرة مع التعليمات وزر جلب الكود، وزر الإلغاء عندك أنت فقط.</b>"
    admin_text = "\n".join([
        f"{supplier_icon} <b>طلب شراء جديد من {supplier_name}</b>",
        "====================",
        f"رقم الطلب: <code>#{order_id}</code>",
        f"العميل: <code>{tid}</code>",
        f"المنتج: <b>{product_name}</b>",
        f"المورد: <b>{supplier_name}</b>",
        f"اسم المورد الداخلي: <b>{supplier_internal_name}</b> (ID: {supplier_id})",
        f"المعرّف الخارجي: <code>{product_external_id or '-'}</code>",
        f"الكمية: <b>{qty}</b>",
        f"الاجمالي: <b>${total:.2f}</b>",
        *_target_admin_lines(target_url),
        f"طريقة الدفع: <b>{pm_name}</b> (تحقق تلقائي - TxID: <code>{txid}</code>)",
        "====================",
        supplier_note,
    ])
    keyboard = None
    try:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        rows = []
        if _is_botrise_autobuy(supplier_id, product_external_id):
            rows.append([InlineKeyboardButton(text="🛒 شراء من المورد الآن", callback_data=f"sb_autobuy:{order_id}", style="primary")])
        bot_handle = _SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
        if str(product_external_id or "").startswith(("sms-", "wa-ready-", "tg-")):
            bot_handle = ""
        if bot_handle:
            rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=(f"https://t.me/{bot_handle}?start={_supplier_start_param(supplier_id, product_external_id)}" if _supplier_start_param(supplier_id, product_external_id) else f"https://t.me/{bot_handle}"))])
        if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
            if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
                rows.append([InlineKeyboardButton(text="📤 إرسال الاشتراك للعميل", callback_data=f"sb_send_content:{order_id}")])
        rows.append([InlineKeyboardButton(text="❌ رفض الطلب", callback_data=f"sb_reject:{order_id}")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    except Exception:
        logger.warning("shop buy supplier txid: keyboard build failed", exc_info=True)
    await _notify_buy_admins(admin_text, keyboard)
    if agreed:
        await _record_buy_agreement("supplier", order_id, tid, product_name)
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {product_name} ×{qty} — ${total:.2f} ({pm_name})")
    return _buy_redirect(f"/shop/orders?bought=supplier:{order_id}")


async def shop_buy_local_photo(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    _blocked = await _guard_site_block(request)
    if _blocked is not None:
        return _blocked
    """Buy a local subscription with a Yemeni-wallet receipt photo.

    JSON {method_id, qty, image, filename} — same base64 pattern as
    shop_wallet_topup_photo. The order is created PENDING REVIEW
    (status "pending" + payment_type "wallet", the exact predicate the
    bot's buy_approve / buy_reject handlers enforce); the admin approves
    or rejects it from the bot. Stock is checked but NOT decremented
    until approval, and no stock_decremented flag is set here.
    """
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False, "error": "سجّل الدخول أولاً."}, status_code=401)
    tid = auth["telegram_id"]
    try:
        sub_id = int(request.path_params["sub_id"])
    except (KeyError, TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "المنتج غير موجود."}, status_code=400)
    try:
        payload = await request.json()
        method_id = int(payload.get("method_id") or 0)
        qty = int(payload.get("qty") or 1)
        agreed = payload.get("agreed") in (1, True, "1")
        image_b64 = str(payload.get("image") or "")
        filename = str(payload.get("filename") or "receipt.jpg")[:80]
    except Exception:
        return JSONResponse({"ok": False, "error": "بيانات غير صحيحة — أعد المحاولة."}, status_code=400)
    try:
        image = base64.b64decode(image_b64, validate=True)
    except Exception:
        return JSONResponse({"ok": False, "error": "الصورة غير صالحة."}, status_code=400)
    if not _is_receipt_image(image) or len(image) > TOPUP_PHOTO_MAX_BYTES:
        return JSONResponse({"ok": False, "error": "أرسل صورة JPG أو PNG حتى 5 ميجا."}, status_code=400)
    if qty < 1:
        return JSONResponse({"ok": False, "error": "الكمية غير صالحة."}, status_code=400)
    rates = await get_currency_rates()
    try:
        async with Database().session() as session:
            user = (await session.execute(
                select(User).where(User.telegram_id == tid).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                return JSONResponse({"ok": False, "error": "تعذّر العثور على حسابك."}, status_code=400)
            sub = (await session.execute(
                select(LocalSubscription).where(LocalSubscription.id == sub_id).with_for_update()
            )).scalar_one_or_none()
            if sub is None or not sub.is_active:
                return JSONResponse({"ok": False, "error": "المنتج غير موجود."}, status_code=400)
            pm = await session.get(PaymentMethod, method_id)
            if pm is None or not pm.is_active:
                return JSONResponse({"ok": False, "error": "طريقة الدفع غير موجودة."}, status_code=400)
            if classify_txid_method(pm.name or ""):
                return JSONResponse({"ok": False, "error": "هذه الطريقة تُدفع برقم العملية (TxID) لا بصورة."}, status_code=400)
            delivery_type = (sub.delivery_type or "codes").lower()
            cpp = max(1, int(sub.codes_per_purchase or 1))
            unit_usd = _local_unit_usd(sub, rates)
            total = (unit_usd * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            buy_info = _local_buy_info(sub, rates, qty)
            if buy_info is None:
                return JSONResponse({"ok": False, "error": "المنتج غير متوفر حالياً."}, status_code=400)
            total_yer = int(buy_info["unit_yer"]) * qty
            if delivery_type == "codes":
                required_codes = qty * cpp
                free_count = (await session.execute(
                    select(sa_func.count()).select_from(LocalSubscriptionCode).where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,  # noqa: E712
                    )
                )).scalar() or 0
                if int(free_count) < required_codes:
                    return JSONResponse({"ok": False, "error": "الأكواد المتاحة لا تكفي حالياً — حاول بكمية أقل."}, status_code=400)
            elif int(sub.quantity or 0) < qty:
                return JSONResponse({"ok": False, "error": "الكمية المطلوبة لم تعد متوفرة."}, status_code=400)
            pm_name = str(pm.name)
            sub_name = str(sub.name)
            _dup_cutoff = datetime.now(timezone.utc) - timedelta(
                seconds=_RECEIPT_DEDUPE_WINDOW)
            _dup = (await session.execute(
                select(LocalSubscriptionOrder).where(
                    LocalSubscriptionOrder.user_id == tid,
                    LocalSubscriptionOrder.subscription_id == sub_id,
                    LocalSubscriptionOrder.quantity == qty,
                    LocalSubscriptionOrder.total_price == total,
                    LocalSubscriptionOrder.payment_type == "wallet",
                    LocalSubscriptionOrder.status == "pending",
                    LocalSubscriptionOrder.created_at >= _dup_cutoff,
                ).order_by(desc(LocalSubscriptionOrder.created_at)).limit(1)
            )).scalar_one_or_none()
            dup_order_id = _dup.id if _dup is not None else None
    except Exception:
        logger.exception("shop buy local photo pre-check failed")
        return JSONResponse({"ok": False, "error": "حدث خطأ غير متوقع — حاول لاحقاً."}, status_code=500)
    if dup_order_id is not None:
        return JSONResponse(
            {"ok": True, "order_id": dup_order_id, "kind": "local",
             "duplicate": True,
             "message": "طلبك السابق لنفس المنتج قيد المراجعة أصلاً — "
                        "لا حاجة لإعادة إرسال السند."})
    _claim_key = ("local", tid, sub_id, qty, method_id)
    if not _receipt_claim(_claim_key):
        return _receipt_inflight_response()
    if _shop_bot is None:
        _receipt_release(_claim_key)
        return JSONResponse({"ok": False, "error": "إرسال السند من الموقع غير مفعّل بعد — أرسل الصورة في البوت."}, status_code=503)
    filename = re.sub(r"[^A-Za-z0-9_.\-]", "_", filename) or "receipt.jpg"
    # Forward the photo to the admins through the bot; Telegram returns a
    # real file_id, which is what the order + the admin flow expect.
    from aiogram.types import BufferedInputFile
    file_id = None
    for admin_id in _topup_admin_ids():
        try:
            msg = await _shop_bot.send_photo(
                chat_id=admin_id, photo=BufferedInputFile(image, filename=filename))
            if msg.photo:
                file_id = msg.photo[-1].file_id
        except Exception:
            continue
    if not file_id:
        _receipt_release(_claim_key)
        return JSONResponse({"ok": False, "error": "تعذّر إرسال الصورة للمشرف — أعد المحاولة."}, status_code=502)
    try:
        async with Database().session() as session:
            order = LocalSubscriptionOrder(
                user_id=tid,
                subscription_id=sub_id,
                quantity=qty,
                unit_price=unit_usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                total_price=total,
                payment_method_id=method_id,
                payment_type="wallet",
                status="pending",
                decided_at=None,
                payment_proof_file_id=file_id,
                awaiting_data=False,
                awaiting_field_type=None,
            )
            session.add(order)
            await session.commit()
            await session.refresh(order)
            order_id = order.id
    except Exception:
        _receipt_release(_claim_key)
        logger.exception("shop buy local photo failed")
        return JSONResponse({"ok": False, "error": "تعذّر إنشاء الطلب — حاول لاحقاً."}, status_code=500)
    # v14.7: the local (المميزة) notification is the LOCAL message — the
    # simple format from the admin's reference (order #23). No supplier
    # fields and no bot button: المميزة subscriptions are already bought
    # and ready for direct delivery, so there is no supplier bot to open.
    username = auth.get("name") or str(tid)
    summary = "\n".join([
        "<b>طلب شراء جديد</b>",
        f"الطلب: <code>#{order_id}</code>",
        f"المستخدم: <a href=\"tg://user?id={tid}\">{username}</a>",
        f"<code>{tid}</code>",
        f"المنتج: <b>{sub_name}</b>",
        f"الكمية: <b>{qty}</b>",
        f"الإجمالي: <b>${total:.2f}</b>",
        f"الدفع: <b>{pm_name}</b>",
    ])
    await _notify_buy_admins(summary, _buy_photo_keyboard("local", order_id))
    if agreed:
        await _record_buy_agreement("local", order_id, tid, sub_name)
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {sub_name} ×{qty} — ${total:.2f} ({pm_name})")
    return JSONResponse({"ok": True, "order_id": order_id, "kind": "local"})


async def shop_buy_supplier_photo(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    _blocked = await _guard_site_block(request)
    if _blocked is not None:
        return _blocked
    """Buy a supplier product with a Yemeni-wallet receipt photo.

    JSON {method_id, qty, image, filename} — same base64 pattern as
    shop_wallet_topup_photo. The order is created PENDING REVIEW
    (status "pending" + response_data payment_method "wallet", the exact
    predicate the bot's buy_approve / buy_reject handlers enforce).
    Stock is checked but NOT decremented until approval.
    """
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False, "error": "سجّل الدخول أولاً."}, status_code=401)
    tid = auth["telegram_id"]
    try:
        supplier_id = int(request.path_params["supplier_id"])
        if supplier_id == 8:
            return _buy_redirect("/shop/wallet?err=balance_only")
        product_id = int(request.path_params["product_id"])
    except (KeyError, TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "المنتج غير موجود."}, status_code=400)
    try:
        payload = await request.json()
        method_id = int(payload.get("method_id") or 0)
        qty = int(payload.get("qty") or 1)
        agreed = payload.get("agreed") in (1, True, "1")
        target_url = _clean_target_url(payload.get("target_url"))
        image_b64 = str(payload.get("image") or "")
        filename = str(payload.get("filename") or "receipt.jpg")[:80]
    except Exception:
        return JSONResponse({"ok": False, "error": "بيانات غير صحيحة — أعد المحاولة."}, status_code=400)
    try:
        image = base64.b64decode(image_b64, validate=True)
    except Exception:
        return JSONResponse({"ok": False, "error": "الصورة غير صالحة."}, status_code=400)
    if not _is_receipt_image(image) or len(image) > TOPUP_PHOTO_MAX_BYTES:
        return JSONResponse({"ok": False, "error": "أرسل صورة JPG أو PNG حتى 5 ميجا."}, status_code=400)
    if qty < 1:
        return JSONResponse({"ok": False, "error": "الكمية غير صالحة."}, status_code=400)
    rates = await get_currency_rates()
    try:
        async with Database().session() as session:
            user = (await session.execute(
                select(User).where(User.telegram_id == tid).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                return JSONResponse({"ok": False, "error": "تعذّر العثور على حسابك."}, status_code=400)
            product = (await session.execute(
                select(SupplierProduct).where(SupplierProduct.id == product_id).with_for_update()
            )).scalar_one_or_none()
            if product is None or product.supplier_id != supplier_id or not product.is_visible:
                return JSONResponse({"ok": False, "error": "المنتج غير موجود."}, status_code=400)
            product = await _s8_overlay_one(product, session)
            if product is None or not product.is_visible:
                return JSONResponse({"ok": False, "error": "المنتج غير موجود."}, status_code=400)
            _sup = await session.get(Supplier, supplier_id)
            if _sup is None or not _sup.is_active:
                return JSONResponse({"ok": False, "error": "هذا الاشتراك غير متوفر حالياً — لم يتم الخصم."}, status_code=400)
            if _v243_product_guard(product, _sup):
                return JSONResponse({"ok": False, "error": "المنتج غير موجود."}, status_code=400)
            target_url = _target_ok(product, target_url)
            if target_url is None:
                return JSONResponse({"ok": False, "error": "أدخل رابط الحساب أو المنشور المستهدف أولاً — لم يتم الخصم."}, status_code=400)
            if not _sellable_price(product.selling_price):
                return JSONResponse({"ok": False, "error": "المنتج غير موجود."}, status_code=400)
            pm = await session.get(PaymentMethod, method_id)
            if pm is None or not pm.is_active:
                return JSONResponse({"ok": False, "error": "طريقة الدفع غير موجودة."}, status_code=400)
            if classify_txid_method(pm.name or ""):
                return JSONResponse({"ok": False, "error": "هذه الطريقة تُدفع برقم العملية (TxID) لا بصورة."}, status_code=400)
            if not _smm_qty_ok(product, qty):
                return JSONResponse({"ok": False, "error": f"الكمية يجب أن تكون بين {_smm_min_qty(product)} و {_smm_max_qty(product)}."}, status_code=400)
            unit, total = _supplier_order_total(product, qty)
            if not _is_smm_product(product) and not product.is_unlimited and int(product.stock or 0) < qty:
                return JSONResponse({"ok": False, "error": "الكمية المطلوبة لم تعد متوفرة."}, status_code=400)
            prices = convert_price(product.selling_price, rates)
            _div = Decimal(1000) if _smm_per_1000(product) else Decimal(1)
            total_yer = int(
                (Decimal(int(prices["yer"])) * qty / _div).quantize(
                    Decimal("1"), rounding=ROUND_CEILING))
            pm_name = str(pm.name)
            product_name = str(product.name)
            product_external_id = str(getattr(product, "external_id", "") or "")
            product_in_local = bool(getattr(product, "show_in_local", False))
            cost_price = product.cost_price
            sup = await session.get(Supplier, supplier_id)
            supplier_name = (sup.display_name or sup.name) if sup is not None else ""
            supplier_internal_name = str(sup.name) if sup is not None else ""
            supplier_icon = str(getattr(sup, "icon_emoji", "") or "") if sup is not None else ""
            _dup_cutoff = datetime.now(timezone.utc) - timedelta(
                seconds=_RECEIPT_DEDUPE_WINDOW)
            _dup_rows = (await session.execute(
                select(SupplierOrder).where(
                    SupplierOrder.user_id == tid,
                    SupplierOrder.product_id == product_id,
                    SupplierOrder.quantity == qty,
                    SupplierOrder.status == "pending",
                    SupplierOrder.created_at >= _dup_cutoff,
                ).order_by(desc(SupplierOrder.created_at)).limit(5)
            )).scalars().all()
            dup_order_id = None
            for _cand in _dup_rows:
                _rd = _cand.response_data if isinstance(
                    _cand.response_data, dict) else {}
                if _rd.get("payment_method") != "wallet":
                    continue
                _cand_total = _rd.get("total_usd") or _rd.get("total")
                try:
                    _same_amount = (
                        Decimal(str(_cand_total)) == total
                        if _cand_total not in (None, "")
                        else (Decimal(str(_cand.selling_price or 0)) * qty
                              ).quantize(Decimal("0.01"))
                        == total.quantize(Decimal("0.01")))
                except Exception:
                    _same_amount = False
                if _same_amount:
                    dup_order_id = _cand.id
                    break
    except Exception:
        logger.exception("shop buy supplier photo pre-check failed")
        return JSONResponse({"ok": False, "error": "حدث خطأ غير متوقع — حاول لاحقاً."}, status_code=500)
    if dup_order_id is not None:
        return JSONResponse(
            {"ok": True, "order_id": dup_order_id, "kind": "supplier",
             "duplicate": True,
             "message": "طلبك السابق لنفس المنتج قيد المراجعة أصلاً — "
                        "لا حاجة لإعادة إرسال السند."})
    _claim_key = ("supplier", tid, supplier_id, product_id, qty, method_id)
    if not _receipt_claim(_claim_key):
        return _receipt_inflight_response()
    if _shop_bot is None:
        _receipt_release(_claim_key)
        return JSONResponse({"ok": False, "error": "إرسال السند من الموقع غير مفعّل بعد — أرسل الصورة في البوت."}, status_code=503)
    filename = re.sub(r"[^A-Za-z0-9_.\-]", "_", filename) or "receipt.jpg"
    from aiogram.types import BufferedInputFile
    file_id = None
    for admin_id in _topup_admin_ids():
        try:
            msg = await _shop_bot.send_photo(
                chat_id=admin_id, photo=BufferedInputFile(image, filename=filename))
            if msg.photo:
                file_id = msg.photo[-1].file_id
        except Exception:
            continue
    if not file_id:
        _receipt_release(_claim_key)
        return JSONResponse({"ok": False, "error": "تعذّر إرسال الصورة للمشرف — أعد المحاولة."}, status_code=502)
    try:
        async with Database().session() as session:
            order = SupplierOrder(
                supplier_id=supplier_id,
                user_id=tid,
                product_id=product_id,
                quantity=qty,
                cost_price=cost_price,
                selling_price=unit,
                profit=(unit - Decimal(str(cost_price or 0))
                        / (Decimal(1000)
                           if product_external_id.startswith("smm-")
                           else Decimal(1))) * qty,
                status="pending",
                response_data={
                    "payment_method": "wallet",
                    "payment_method_id": method_id,
                    "payment_method_name": pm_name,
                    "payment_proof_file_id": file_id,
                    "total": str(total),
                    "total_usd": str(total.quantize(Decimal("0.000001"))),
                    "unit_price_usd": str(unit.quantize(Decimal("0.000001"))),
                    "target_url": target_url,
                },
            )
            session.add(order)
            await session.commit()
            await session.refresh(order)
            order_id = order.id
    except Exception:
        _receipt_release(_claim_key)
        logger.exception("shop buy supplier photo failed")
        return JSONResponse({"ok": False, "error": "تعذّر إنشاء الطلب — حاول لاحقاً."}, status_code=500)
    # v14.4: the site now sends the STANDARD supplier notification — the
    # exact text/buttons the bot's own wallet flow sends ("طلب شراء جديد
    # من {المورد}" + sb_send_content / sb_reject). No separate review
    # step, no buy_approve/buy_reject, no "تمت الموافقة على دفعتك!".
    if product_in_local:
        supplier_note = "<b>ملاحظة: هذا المنتج منقول إلى الاشتراكات المميزة، لذلك لن يظهر في قسم الموردين في البوت. اشترِه من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"
    else:
        supplier_note = "<b>اشترِ المنتج من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"
    if str(product_external_id or "").startswith("sms-"):
        supplier_note = "<b>رقم تفعيل: اضغط شراء من المورد الآن، فيصل الرقم للعميل مع زرّي جلب الكود والإلغاء تلقائياً.</b>"
    if str(product_external_id or "").startswith(("wa-ready-", "tg-")):
        supplier_note = "<b>رقم جاهز: اضغط شراء من المورد الآن، فيصل الرقم للعميل مباشرة مع التعليمات وزر جلب الكود، وزر الإلغاء عندك أنت فقط.</b>"
    admin_text = "\n".join([
        f"{supplier_icon} <b>طلب شراء جديد من {supplier_name}</b>",
        "====================",
        f"رقم الطلب: <code>#{order_id}</code>",
        f"العميل: <code>{tid}</code>",
        f"المنتج: <b>{product_name}</b>",
        f"المورد: <b>{supplier_name}</b>",
        f"اسم المورد الداخلي: <b>{supplier_internal_name}</b> (ID: {supplier_id})",
        f"المعرف الخارجي: <code>{product_external_id or '-'}</code>",
        f"الكمية: <b>{qty}</b>",
        f"الاجمالي: <b>{total:.2f}$</b>",
        *_target_admin_lines(target_url),
        f"طريقة الدفع: <b>{pm_name}</b> (تحويل يدوي - بانتظار مراجعة السند)",
        "====================",
        supplier_note,
    ])
    keyboard = None
    try:
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        rows = []
        if _is_botrise_autobuy(supplier_id, product_external_id):
            rows.append([InlineKeyboardButton(text="🛒 شراء من المورد الآن", callback_data=f"sb_autobuy:{order_id}", style="primary")])
        bot_handle = _SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
        if str(product_external_id or "").startswith(("sms-", "wa-ready-", "tg-")):
            bot_handle = ""
        if bot_handle:
            rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=(f"https://t.me/{bot_handle}?start={_supplier_start_param(supplier_id, product_external_id)}" if _supplier_start_param(supplier_id, product_external_id) else f"https://t.me/{bot_handle}"), style="primary")])
        if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
            if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
                rows.append([InlineKeyboardButton(text="📤 إرسال الاشتراك للعميل", callback_data=f"sb_send_content:{order_id}", style="success")])
        rows.append([InlineKeyboardButton(text="❌ رفض الطلب", callback_data=f"sb_reject:{order_id}", style="danger")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    except Exception:
        logger.warning("shop buy supplier photo: keyboard build failed", exc_info=True)
        try:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            rows = []
            if _is_botrise_autobuy(supplier_id, product_external_id):
                rows.append([InlineKeyboardButton(text="🛒 شراء من المورد الآن", callback_data=f"sb_autobuy:{order_id}", style="primary")])
            bot_handle = _SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
            if str(product_external_id or "").startswith(("sms-", "wa-ready-", "tg-")):
                bot_handle = ""
            if bot_handle:
                rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=(f"https://t.me/{bot_handle}?start={_supplier_start_param(supplier_id, product_external_id)}" if _supplier_start_param(supplier_id, product_external_id) else f"https://t.me/{bot_handle}"))])
            if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
                rows.append([InlineKeyboardButton(text="📤 إرسال الاشتراك للعميل", callback_data=f"sb_send_content:{order_id}")])
            rows.append([InlineKeyboardButton(text="❌ رفض الطلب", callback_data=f"sb_reject:{order_id}")])
            keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
        except Exception:
            keyboard = None
            logger.warning("shop buy supplier photo: keyboard build failed twice", exc_info=True)
    await _notify_buy_admins(admin_text, keyboard)
    # v14.4: confirm to the buyer exactly as the bot does for its own
    # wallet orders (Arabic, best-effort, Telegram customers only — an
    # email/Google customer has no Telegram chat; the site orders page
    # shows them the waiting message instead).
    if int(tid or 0) > 0:
        try:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            buyer_text = "\n".join([
                " <b>تم إرسال طلبك بنجاح!</b>",
                "",
                f" المنتج: <b>{product_name}</b>",
                f" الكمية: <b>{qty}</b>",
                f" الاجمالي: <b>{total:.2f}$</b>",
                f" رقم الطلب: <code>#{order_id}</code>",
                "",
                " <i>سيتم مراجعة الحوالة ثم ارسال تفاصيل المنتج اليك قريبا.</i>",
            ])
            await _shop_bot.send_message(
                tid, buyer_text, parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="🔙 رجوع للمتجر", callback_data="shop", style="primary"),
                ]]),
            )
        except Exception:
            logger.warning("shop buy supplier photo: buyer confirmation failed", exc_info=True)
    if agreed:
        await _record_buy_agreement("supplier", order_id, tid, product_name)
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {product_name} ×{qty} — ${total:.2f} ({pm_name})")
    return JSONResponse({"ok": True, "order_id": order_id, "kind": "supplier"})


async def shop_order_local_data(request: Request):
    """Customer submits the invite data for a local order (from /shop/orders).

    Stores customer_data, clears awaiting_data, and notifies the admins with
    the data so they can activate the subscription.
    """
    auth = _shop_auth(request)
    if auth is None:
        return _buy_redirect("/shop/login")
    tid = auth["telegram_id"]
    try:
        order_id = int(request.path_params["order_id"])
    except (KeyError, TypeError, ValueError):
        return _buy_redirect("/shop/orders")
    try:
        body = await request.body()
        data = parse_qs(body.decode("utf-8", "replace"))
        value = (data.get("value") or [""])[0].strip()
    except Exception:
        value = ""
    if not value or len(value) > 500:
        return _buy_redirect("/shop/orders?err=data")
    try:
        async with Database().session() as session:
            order = (await session.execute(
                select(LocalSubscriptionOrder)
                .options(noload(LocalSubscriptionOrder.subscription))
                .where(LocalSubscriptionOrder.id == order_id)
                .with_for_update()
            )).scalar_one_or_none()
            if order is None or order.user_id != tid or not order.awaiting_data:
                return _buy_redirect("/shop/orders")
            sub = await session.get(LocalSubscription, order.subscription_id)
            sub_name = sub.name if sub is not None else "اشتراك محلي"
            field_type = order.awaiting_field_type or "email"
            order.customer_data = value[:500]
            order.awaiting_data = False
            await session.commit()
    except Exception:
        logger.exception("shop order data failed")
        return _buy_redirect("/shop/orders?err=data")
    await _notify_buy_admins("\n".join([
        "📩 <b>وصلت بيانات عميل من الموقع (دعوة)</b>",
        "====================",
        f"رقم الطلب: <code>#{order_id}</code>",
        f"العميل: <code>{tid}</code>",
        f"المنتج: <b>{sub_name}</b>",
        f"{_BUY_INVITE_LABELS.get(field_type, 'البيانات المطلوبة')}: <code>{value}</code>",
        "====================",
        "فعّل الاشتراك للعميل كما تفعل في البوت.",
    ]), keyboard=_instr_keyboard(order_id))
    _monitor_site(auth, "أرسل بيانات التفعيل في الموقع", target=f"طلب #{order_id} — {sub_name}")
    return _buy_redirect(f"/shop/orders?bought=local:{order_id}")
async def _soon(request, title, text):
    """Placeholder page for sidebar sections not built yet."""
    auth = _shop_auth(request)
    if auth is None:
        return RedirectResponse("/shop")
    async with Database().session() as session:
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        ui = await _site_ui_ctx(session)
    return templates.TemplateResponse(request, "shop/soon.html", {
        "auth": auth, "title": title, "text": text,
        **ui,
    })


def _track_signer():
    from itsdangerous import URLSafeTimedSerializer

    return URLSafeTimedSerializer(EnvKeys.SECRET_KEY, salt="shop-track-v91")


def _track_url(kind, order_id):
    """v91: signed guest tracking link (status only, no delivered data)."""
    try:
        token = _track_signer().dumps({"k": kind, "id": int(order_id)})
    except Exception:
        return None
    return f"/shop/track/{token}"


_DURATION_RE = re.compile(
    r"(\d+)\s*(month|months|شهر|أشهر|اشهر|year|years|سنة|سنوات|day|days|يوم|أيام|ايام)",
    re.IGNORECASE)


def _expiry_estimate(name, created_at):
    """v91: rough expiry from a duration in the product name."""
    if not created_at:
        return None
    m = _DURATION_RE.search(str(name or ""))
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    if unit.startswith(("month", "شهر", "أشهر", "اشهر")):
        days = n * 30
    elif unit.startswith(("year", "سنة", "سنوات")):
        days = n * 365
    else:
        days = n
    if days <= 0 or days > 3650:
        return None
    try:
        return (created_at + timedelta(days=days)).strftime("%Y-%m-%d")
    except Exception:
        return None


def _smm_order_progress(order, product, rates=None):
    """Customer SMM rich card dict for orders page, or None.

    Mirrors the bot live message: service, quantity, customer total in
    USD/SAR/YER, order id, target link, progress numbers + percent,
    status, last update in Saudi time. Never supplier cost.
    """
    if not (product is not None
            and str(getattr(product, "external_id", "") or "").startswith("smm-")):
        return None
    from bot.misc.services.smm_progress import stored_progress, _saudi_time_text
    prog = stored_progress(order)
    if prog and prog.get("checked_at"):
        prog = dict(prog, checked_ar=_saudi_time_text(prog["checked_at"]))
    rd = order.response_data if isinstance(order.response_data, dict) else {}
    total_text = ""
    raw_total = rd.get("total_usd") or rd.get("total")
    if raw_total not in (None, "") and rates:
        try:
            prices = convert_price(Decimal(str(raw_total)), rates)
            total_text = (f"${prices['usd']} — {prices['sar']} ريال سعودي"
                          f" — {prices['yer']} ريال يمني")
        except Exception:
            total_text = ""
    return {
        "started": bool(order.external_order_id),
        "progress": prog,
        "service": _display_product_name(product.name),
        "quantity": int(order.quantity or 0),
        "total_text": total_text,
        "target": str(rd.get("target_url") or ""),
    }


async def shop_order_smm_refresh(request: Request):
    """POST /shop/orders/supplier/{id}/smm-refresh — own orders only."""
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False, "error": "سجل الدخول أولاً."},
                            status_code=401)
    try:
        order_id = int(request.path_params["order_id"])
    except (KeyError, TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "طلب غير صالح."},
                            status_code=400)
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None or order.user_id != auth["telegram_id"]:
            return JSONResponse({"ok": False, "error": "الطلب غير موجود."},
                                status_code=404)
        product = await session.get(SupplierProduct, order.product_id)
        if not (product is not None
                and str(product.external_id or "").startswith("smm-")):
            return JSONResponse({"ok": False, "error": "لا توجد متابعة لهذا الطلب."},
                                status_code=400)
    from bot.misc.services.smm_progress import refresh_smm_progress
    prog, error, limited = await refresh_smm_progress(
        order_id, bot=_shop_bot, min_seconds=20)
    if error and not prog:
        return JSONResponse({"ok": False, "error": error}, status_code=502)
    if prog and prog.get("checked_at"):
        from bot.misc.services.smm_progress import _saudi_time_text
        prog = dict(prog, checked_ar=_saudi_time_text(prog["checked_at"]))
    return JSONResponse({"ok": True, "progress": prog, "limited": limited,
                         "error": error})


def _sms_order_info(order, product):
    """v301: customer SMS number state for the orders page.
    Ready numbers (wa-ready/tg) show the same box, code only."""
    _ext = str(getattr(product, "external_id", "") or "") \
        if product is not None else ""
    if product is None or not _ext.startswith(
            ("sms-", "wa-ready-", "tg-", "own-ready-")):
        return None
    _ready = _ext.startswith(("wa-ready-", "tg-", "own-ready-"))
    rd = order.response_data if isinstance(
        order.response_data, dict) else {}
    state = dict(rd.get("sms") or rd.get("hero") or {})
    if not state:
        return {"state": "pending", "phone": "", "code": "",
                "wa": _ext.startswith(("wa-ready-", "own-ready-")),
                "ready": _ready,
                "own_ready": _ext.startswith("own-ready-")}
    service = str(state.get("service") or "").strip().lower()
    if not service:
        parts = str(product.external_id or "").split("-")
        service = parts[1] if len(parts) > 1 else ""
    wait = 0
    try:
        from datetime import datetime as _dt, timezone as _tz
        bought = _dt.fromisoformat(
            str(state.get("last_code_at") or state.get("bought_at") or "").replace("Z", "+00:00"))
        if bought.tzinfo is None:
            bought = bought.replace(tzinfo=_tz.utc)
        elapsed = (_dt.now(_tz.utc) - bought).total_seconds()
        wait = max(0, int(120 - elapsed))
    except Exception:
        wait = 0
    return {
        "state": str(state.get("state") or "waiting"),
        "phone": str(state.get("phone") or ""),
        "code": str(state.get("code") or ""),
        "wa": service in ("wa", "whatsapp")
        or _ext.startswith(("wa-ready-", "own-ready-")),
        "ready": _ready,
        "own_ready": _ext.startswith("own-ready-"),
        "reason": str(state.get("reason") or getattr(order, "error_message", "") or ""),
        "replace_wait": wait,
        "code_left": max(0, 1200 - int(elapsed)) if state.get("delivered_at") else 1200,
    }


async def _sms_order_action(request, action):
    """POST sms-code / sms-cancel — own orders only (v301)."""
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False, "error": "سجل الدخول أولاً."},
                            status_code=401)
    try:
        order_id = int(request.path_params["order_id"])
    except (KeyError, TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "طلب غير صالح."},
                            status_code=400)
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None or order.user_id != auth["telegram_id"]:
            return JSONResponse(
                {"ok": False, "error": "الطلب غير موجود."},
                status_code=404)
        product = await session.get(SupplierProduct, order.product_id)
        supplier = await session.get(Supplier, order.supplier_id)
        _ext = str(getattr(product, "external_id", "") or "") \
            if product is not None else ""
        if not (product is not None and _ext.startswith(
                ("sms-", "wa-ready-", "tg-", "own-ready-"))):
            return JSONResponse(
                {"ok": False, "error": "لا يوجد رقم لهذا الطلب."},
                status_code=400)

        if _ext.startswith("own-ready-"):
            rd = order.response_data if isinstance(order.response_data, dict) else {}
            state = dict(rd.get("sms") or {})
            from datetime import datetime as _dt, timezone as _tz
            try:
                _bought = _dt.fromisoformat(str(state.get("bought_at") or "").replace("Z", "+00:00"))
                if _bought.tzinfo is None: _bought = _bought.replace(tzinfo=_tz.utc)
                _elapsed = (_dt.now(_tz.utc) - _bought).total_seconds()
            except Exception:
                _elapsed = 9999
            async def _own_refund(reason):
                async with Database().session() as ss:
                    o = await ss.get(SupplierOrder, order_id)
                    if o is None or o.status in ("completed", "cancelled", "rejected"):
                        return False
                    total = Decimal(str((o.response_data or {}).get("total_usd") or o.selling_price or 0))
                    u = (await ss.execute(select(User).where(User.telegram_id == o.user_id).with_for_update())).scalar_one_or_none()
                    if u is not None:
                        u.balance = Decimal(str(u.balance or 0)) + total
                        ss.add(Operations(user_id=o.user_id, operation_value=total))
                    await ss.execute(text("UPDATE ready_accounts SET status='ready' WHERE id=:i AND status='reserved'"), {"i": state.get("ready_account_id")})
                    prod = await ss.get(SupplierProduct, o.product_id)
                    if prod is not None:
                        prod.stock = int(prod.stock or 0) + 1
                    o.status = "cancelled"
                    rd2 = dict(o.response_data or {}); st2 = dict(rd2.get("sms") or {}); st2["state"] = reason; rd2["sms"] = st2; o.response_data = rd2
                    await ss.commit()
                    return True
            if action == "cancel":
                if state.get("code"):
                    return JSONResponse({"ok": True, "result": "idle", "message": "وصل الكود، فلا يمكن الإلغاء."})
                _last = state.get("bought_at")
                try:
                    _lb = _dt.fromisoformat(str(_last).replace("Z", "+00:00"))
                    if _lb.tzinfo is None: _lb = _lb.replace(tzinfo=_tz.utc)
                    _since = (_dt.now(_tz.utc) - _lb).total_seconds()
                except Exception:
                    _since = 9999
                if _since < 120:
                    return JSONResponse({"ok": True, "result": "cooldown", "message": f"الإلغاء متاح بعد {int(120-_since)} ثانية."})
                ok = await _own_refund("cancelled")
                return JSONResponse({"ok": True, "result": "refund" if ok else "idle", "message": "أُلغي الشراء وعاد مبلغك كاملاً إلى رصيدك في المحفظة ✅" if ok else "لا يوجد شراء قيد الانتظار.", "reload": ok})
            if action == "code":
                if state.get("code") and not state.get("want_new_code"):
                    async with Database().session() as ss:
                        o = await ss.get(SupplierOrder, order_id)
                        rd2 = dict(o.response_data or {}); st2 = dict(rd2.get("sms") or {})
                        _now=_dt.now(_tz.utc)
                        _first=st2.get("delivered_at") or st2.get("bought_at")
                        try:
                            _elapsed=(_now-_dt.fromisoformat(str(_first).replace("Z","+00:00"))).total_seconds()
                        except Exception:
                            _elapsed=0
                        if _elapsed>1200 or int(st2.get("code_count") or 1)>=2:
                            _times=st2.get("code_times") or [_first]
                            _body=("طلب كود إضافي لحساب واتساب جاهز\n"
                                   f"رقم الطلب: #{order_id}\nالرقم: {st2.get('phone') or ''}\n"
                                   f"وقت الشراء: {st2.get('bought_at') or ''}\n"
                                   + "\n".join(f"الكود {i+1}: أُرسل {t}" for i,t in enumerate(_times))
                                   + f"\nعدد الأكواد المرسلة: {len(_times)}")
                            await _support_insert_text(ss, o.user_id, "", "user", _body, f"ready-code-{order_id}-{int(_now.timestamp())}")
                            await ss.commit()
                            return JSONResponse({"ok": True, "decision": "support", "message": "أُرسلت بيانات طلبك إلى الدعم الفني.", "redirect": "/shop/support"})
                        st2["want_new_code"] = True; st2["new_code_after"] = _now.isoformat()
                        rd2["sms"] = st2; o.response_data = rd2; await ss.commit()
                    return JSONResponse({"ok": True, "decision": "wait", "message": "اطلب كوداً جديداً من واتساب، وسيصلك تلقائياً أو اضغط جلب كود آخر.", "reload": True})
                if _elapsed > 1200:
                    ok = await _own_refund("timeout")
                    return JSONResponse({"ok": True, "decision": "refund_timeout", "message": "انتهت 20 دقيقة دون كود، أُلغي الشراء وعاد مبلغك لرصيدك.", "reload": ok})
                import asyncio as _aio
                async with Database().session() as ss:
                    o = await ss.get(SupplierOrder, order_id)
                    rd2 = dict(o.response_data or {}); st2 = dict(rd2.get("sms") or {})
                    st2["last_code_at"] = _dt.now(_tz.utc).isoformat(); rd2["sms"] = st2
                    o.response_data = rd2; await ss.commit()
                _code, _err = await _aio.to_thread(_yemenacc_fetch_code, state.get("email") or "", state.get("new_code_after") or state.get("bought_at"))
                res = {"code": _code}
                if res.get("code"):
                    async with Database().session() as ss:
                        o = await ss.get(SupplierOrder, order_id)
                        rd2 = dict(o.response_data or {}); st2 = dict(rd2.get("sms") or {})
                        st2["code"] = res["code"]; st2["state"] = "delivered"; rd2["sms"] = st2
                        o.response_data = rd2; o.status = "completed"
                        await ss.execute(text("UPDATE ready_accounts SET status='sold' WHERE id=:i"), {"i": state.get("ready_account_id")})
                        _prod = await ss.get(SupplierProduct, o.product_id)
                        if _prod is not None:
                            _prod.stock = 0
                            _prod.is_visible = False
                        await ss.commit()
                        try:
                            from bot.handlers.user.supplier_buy_admin import _admin_ids as _get_admin_ids
                            for _aid in _get_admin_ids():
                                await _shop_bot.send_message(_aid, f"✅ تم تسليم كود الحساب الجاهز بنجاح\nالطلب: #{order_id}\nالعميل: {o.user_id}", parse_mode="HTML")
                        except Exception:
                            pass
                    return JSONResponse({"ok": True, "decision": "deliver", "message": "وصل الكود ✅ تجده في بطاقة الطلب.", "reload": True})
                return JSONResponse({"ok": True, "decision": "wait", "message": "الكود لم يصل بعد. أدخل الرقم في واتساب، وسيظهر طلب الكود عبر البريد تلقائياً، ثم اضغط جلب الكود هنا."})
            return JSONResponse({"ok": True, "result": "idle", "message": "الاستبدال غير متاح للحساب الجاهز."})
        if action in ("cancel", "replace") and _ext.startswith(
                ("wa-ready-", "tg-")):
            # Ready numbers: cancel is the admin's button only.
            return JSONResponse({
                "ok": True, "result": "idle",
                "message": "إلغاء الرقم الجاهز عند المشرف فقط، "
                           "تواصل مع الدعم الفني."})
        rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        hero = dict(rd.get("hero") or {})
    from bot.misc.services.hero_sms import is_hero_sms_url
    is_hero = bool(supplier is not None
                   and is_hero_sms_url(supplier.api_url))
    if action == "code":
        if is_hero:
            from bot.misc.services.hero_progress import check_hero_order
            decision = await check_hero_order(_shop_bot, order_id)
        else:
            from bot.misc.services.sms_progress import check_sms_order
            decision = await check_sms_order(
                _shop_bot, order_id, by_customer=True)
        messages = {
            "deliver": "وصل الكود ✅ تجده في بطاقة الطلب.",
            "wait": "الكود لم يصل بعد. أدخل الرقم في التطبيق واطلب "
                    "الكود، وسيظهر هنا تلقائياً فور وصوله.",
            "refund_timeout": "انتهت المهلة وأُعيد مبلغك كاملاً لرصيدك.",
            "refund_cancel": "أُلغي الرقم وأُعيد مبلغك كاملاً لرصيدك.",
            "idle": "لا يوجد رقم قيد الانتظار لهذا الطلب.",
        }
        return JSONResponse({
            "ok": True, "decision": decision,
            "message": messages.get(decision, "الحالة غير معروفة بعد."),
            "reload": decision in ("deliver", "refund_timeout",
                                   "refund_cancel")})
    if action == "replace":
        if not is_hero:
            return JSONResponse({
                "ok": True, "result": "idle",
                "message": "الاستبدال متاح لأرقام HeroSMS فقط "
                           "حالياً."})
        from bot.misc.services.hero_progress import replace_hero_number
        result, phone = await replace_hero_number(_shop_bot, order_id)
        messages = {
            "replaced": "تم استبدال الرقم ✅ الرقم الجديد في "
                        "بطاقة الطلب، ومهلة 20 دقيقة جديدة بدأت.",
            "refund": "تعذر الاستبدال، فأُعيد مبلغك كاملاً لرصيدك.",
            "idle": "لا يوجد رقم قيد الانتظار لهذا الطلب.",
            "failed": "تعذر الاستبدال الآن، حاول بعد قليل.",
            "cooldown": "الاستبدال متاح بعد دقيقتين من شراء "
                        "الرقم. انتظر قليلاً ثم حاول مرة أخرى.",
        }
        return JSONResponse({
            "ok": True, "result": result,
            "message": messages.get(result, messages["failed"]),
            "reload": result in ("replaced", "refund")})
    # cancel
    if is_hero:
        # v325: supplier refuses cancel before two minutes.
        try:
            from datetime import datetime as _dt, timezone as _tz
            _bought = _dt.fromisoformat(
                str(hero.get("bought_at") or "").replace(
                    "Z", "+00:00"))
            if _bought.tzinfo is None:
                _bought = _bought.replace(tzinfo=_tz.utc)
            _elapsed = (_dt.now(_tz.utc) - _bought).total_seconds()
        except Exception:
            _elapsed = 999
        if _elapsed < 120:
            return JSONResponse({
                "ok": True, "result": "cooldown",
                "message": "الإلغاء متاح بعد دقيقتين من شراء "
                           "الرقم أو استبداله. انتظر قليلاً ثم "
                           "حاول مرة أخرى."})
        if hero.get("state") != "waiting":
            return JSONResponse({
                "ok": True, "result": "idle",
                "message": "لا يوجد رقم قيد الانتظار لهذا الطلب."})
        from bot.misc.services.hero_sms import HeroSmsClient
        from bot.misc.services.hero_progress import _refund_order
        confirmed = False
        try:
            async with HeroSmsClient(supplier.api_url,
                                     supplier.api_key) as _hero:
                confirmed = await _hero.cancel(
                    hero.get("activation_id"))
        except Exception:
            logger.exception("site hero cancel failed %s", order_id)
        if not confirmed:
            return JSONResponse({
                "ok": True, "result": "cancel_pending",
                "message": "طلبنا الإلغاء من المورد ولم يؤكده بعد. "
                           "إن لم يصل كود خلال المهلة يُعاد مبلغك "
                           "تلقائياً."})
        await _refund_order(order_id, "ألغى العميل الرقم قبل وصول الكود")
        return JSONResponse({
            "ok": True, "result": "refunded", "reload": True,
            "message": "تم إلغاء الرقم وأُعيد مبلغك كاملاً إلى رصيدك."})
    from bot.misc.services.sms_progress import cancel_sms_order
    result = await cancel_sms_order(_shop_bot, order_id,
                                    by_customer=True)
    messages = {
        "refunded": "تم إلغاء الرقم وأُعيد مبلغك كاملاً إلى رصيدك.",
        "cancel_pending": "طلبنا الإلغاء من المورد ولم يؤكده بعد. "
                          "إن لم يصل كود خلال المهلة يُعاد مبلغك "
                          "تلقائياً.",
        "idle": "لا يوجد رقم قيد الانتظار لهذا الطلب.",
    }
    return JSONResponse({
        "ok": True, "result": result,
        "message": messages.get(result, "تعذر الإلغاء الآن."),
        "reload": result == "refunded"})


async def shop_order_sms_code(request: Request):
    return await _sms_order_action(request, "code")


async def shop_order_sms_cancel(request: Request):
    return await _sms_order_action(request, "cancel")


async def shop_order_sms_replace(request: Request):
    return await _sms_order_action(request, "replace")


async def shop_orders(request: Request):
    """Real orders page: local + supplier orders, newest first."""
    auth = _shop_auth(request)
    if auth is None:
        return RedirectResponse("/shop")
    tid = auth["telegram_id"]
    rates = await get_currency_rates()
    bought = (request.query_params.get("bought") or "").strip()
    bought_kind = bought.split(":", 1)[0] if ":" in bought else None
    bought_id = bought.split(":", 1)[1] if ":" in bought else None
    try:
        page = int(request.query_params.get("page") or 1)
    except (TypeError, ValueError):
        page = 1
    page = min(max(page, 1), 100)
    _page_size = 40
    _fetch = page * _page_size + 1  # one extra merged row => has_next
    error = _BUY_ERROR_AR.get("data") if request.query_params.get("err") == "data" else None
    async with Database().session() as session:
        auth = await _auth_with_balance(session, auth, rates)
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        ui = await _site_ui_ctx(session)
        local_rows = (await session.execute(
            select(LocalSubscriptionOrder).where(LocalSubscriptionOrder.user_id == tid)
            .order_by(desc(LocalSubscriptionOrder.created_at)).limit(_fetch)
        )).scalars().all()
        sup_rows = (await session.execute(
            select(SupplierOrder).where(SupplierOrder.user_id == tid)
            .order_by(desc(SupplierOrder.created_at)).limit(_fetch)
        )).scalars().all()
        orders = []
        for o in local_rows:
            sub = o.subscription
            delivery_type = (sub.delivery_type or "codes").lower() if sub is not None else "codes"
            status_ar, needs_data, field_label = _local_order_display(o, delivery_type)
            if o.delivered_content:
                _local_cls = "delivered"
            elif (o.status or "") in ("failed", "rejected", "cancelled"):
                _local_cls = "failed"
            elif needs_data or status_ar == "قيد التفعيل":
                _local_cls = "waiting"
            else:
                _local_cls = "waiting"
            orders.append({
                "kind": "local", "id": o.id,
                "name": sub.name if sub is not None else "اشتراك محلي",
                "supplier_name": None,
                "quantity": o.quantity,
                "total": f"${o.total_price:.2f}",
                "status": o.status, "status_ar": status_ar,
                "needs_data": needs_data, "field_label": field_label,
                "field_type": o.awaiting_field_type,
                "waiting": status_ar in ("قيد التفعيل", "قيد المراجعة"),
                "status_class": _local_cls,
                "payment_method": o.payment_type or "balance",
                "payment_label": _PAYMENT_METHOD_AR.get(o.payment_type or "balance", o.payment_type or "balance"),
                "delivered": o.delivered_content,
                "product_url": (f"/shop/product/local/{sub.id}"
                                if sub is not None else None),
                "track_url": _track_url("local", o.id),
                "expiry": (_expiry_estimate(sub.name, o.created_at)
                           if sub is not None and o.delivered_content
                           else None),
                "customer_data": o.customer_data,
                "error": o.admin_note,
                "time": _fmt_dt(o.created_at),
                "ts": o.created_at,
            })
        prod_ids = [o.product_id for o in sup_rows]
        prods = {}
        if prod_ids:
            for p in (await session.execute(
                select(SupplierProduct).where(SupplierProduct.id.in_(prod_ids))
            )).scalars().all():
                prods[p.id] = p
        sup_ids = [o.supplier_id for o in sup_rows]
        sups = {}
        if sup_ids:
            for s in (await session.execute(
                select(Supplier).where(Supplier.id.in_(sup_ids))
            )).scalars().all():
                sups[s.id] = s
        for o in sup_rows:
            p = prods.get(o.product_id)
            s = sups.get(o.supplier_id)
            content = None
            if isinstance(o.response_data, dict):
                content = o.response_data.get("content")
            _exact_total = None
            if isinstance(o.response_data, dict):
                _exact_total = (o.response_data.get("total_usd")
                                or o.response_data.get("total"))
            total = (Decimal(str(_exact_total)) if _exact_total not in (None, "")
                     else (Decimal(str(o.selling_price or 0))
                           * int(o.quantity or 0)).quantize(Decimal("0.01")))
            _sup_st = o.status or "pending"
            _sup_rd = o.response_data if isinstance(o.response_data, dict) else {}
            _sup_pm = _sup_rd.get("payment_method") or "balance"
            if _sup_pm == "txid":
                _sup_kind = classify_txid_method(_sup_rd.get("payment_method_name") or "")
                _sup_pm = "binance" if _sup_kind == "binance_pay" else "crypto" if _sup_kind == "tron_usdt" else "txid"
            _sup_status_ar = _SUPPLIER_STATUS_AR.get(_sup_st, _sup_st)
            if _sup_st == "pending" and _sup_pm == "wallet":
                _sup_status_ar = "قيد المراجعة"
            _sms = _sms_order_info(o, p)
            if _sms and _sms["state"] == "waiting":
                _sup_status_ar = "قيد التفعيل — بانتظار الكود"
            elif _sms and _sms["state"] == "refunded":
                _sup_status_ar = "أُلغي وأُعيد مبلغك"
            if _sup_st == "completed":
                _sup_cls = "delivered"
            elif _sup_st in ("pending", "processing"):
                _sup_cls = "waiting"
            elif _sup_st in ("failed", "cancelled"):
                _sup_cls = "failed"
            else:
                _sup_cls = "waiting"
            orders.append({
                "kind": "supplier", "id": o.id,
                "name": (_display_product_name(p.name)
                         if p is not None else "منتج مورد"),
                "supplier_name": (s.display_name or s.name) if s is not None else "",
                "quantity": o.quantity,
                "total": _fmt_total_usd(total),
                "status": o.status or "pending",
                "status_ar": _sup_status_ar,
                "needs_data": False, "field_label": None, "field_type": None,
                "waiting": ((o.status or "pending") == "pending"
                            or bool(_sms and _sms["state"] == "waiting")),
                "status_class": _sup_cls,
                "payment_method": _sup_pm,
                "payment_label": _PAYMENT_METHOD_AR.get(_sup_pm, _sup_pm),
                # v306: SupplierOrder has no delivered_content
                # column; v301 crashed /shop/orders for every
                # supplier order without response content.
                "delivered": content or (
                    f"{_sms['phone']}\n{_sms['code']}"
                    if _sms and _sms.get("code") else None),
                "sms": _sms,
                "product_url": (f"/shop/product/supplier/{o.supplier_id}/{o.product_id}"
                                if p is not None else None),
                "track_url": _track_url("supplier", o.id),
                "expiry": (_expiry_estimate(p.name, o.created_at)
                           if p is not None and content else None),
                "customer_data": None,
                "smm": _smm_order_progress(o, p, rates),
                "error": o.error_message,
                "time": _fmt_dt(o.created_at),
                "ts": o.created_at,
            })
        orders.sort(key=lambda r: r["ts"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        has_next = len(orders) > page * _page_size
        orders = orders[(page - 1) * _page_size: page * _page_size]
        bought_waiting = False
        bought_smm = False
        if bought_id:
            try:
                _bid = int(bought_id)
            except (TypeError, ValueError):
                _bid = None
            if _bid is not None:
                # Match kind too: local and supplier ids collide, and the
                # SMM note must only show for a supplier order.
                bought_waiting = any(
                    o["id"] == _bid and o.get("kind") == bought_kind
                    and o.get("waiting") for o in orders)
                bought_smm = bought_kind == "supplier" and any(
                    o["id"] == _bid and o.get("kind") == "supplier"
                    and o.get("smm") for o in orders)
    if request.query_params.get("auto") != "1":
        _monitor_site(auth, "فتح طلباتي")
    return templates.TemplateResponse(request, "shop/orders.html", {
        "auth": auth, "title": "طلباتي", "orders": orders,
        "bought_id": bought_id, "bought_waiting": bought_waiting,
        "bought_smm": bought_smm, "error": error,
        "page": page, "has_next": has_next, "has_prev": page > 1,
        "next_page": page + 1, "prev_page": page - 1,
        **ui,
    })



async def shop_link_bot(request: Request):
    auth = _shop_auth(request)
    if auth is None:
        return RedirectResponse("/shop")
    tid = auth["telegram_id"]
    if tid > 0:
        return HTMLResponse("<h2>حسابك مرتبط بالبوت أصلاً ✅</h2><p><a href='/shop/account'>عودة لحسابي</a></p>")
    import secrets as _sec
    code = f"{_sec.randbelow(900000)+100000}"
    async with Database().session() as session:
        await session.execute(text(
            "CREATE TABLE IF NOT EXISTS account_link_codes "
            "(code TEXT PRIMARY KEY, email_user_id BIGINT NOT NULL, "
            "expires_at TIMESTAMPTZ NOT NULL, used BOOLEAN NOT NULL DEFAULT FALSE)"))
        await session.execute(text(
            "DELETE FROM account_link_codes WHERE email_user_id=:u"), {"u": tid})
        await session.execute(text(
            "INSERT INTO account_link_codes(code,email_user_id,expires_at) "
            "VALUES(:c,:u,now()+interval '10 minutes')"), {"c": code, "u": tid})
        await session.commit()
    return HTMLResponse(
        "<div style='font-family:sans-serif;text-align:center;padding:30px'>"
        "<h2>🔗 ربط حساب البوت</h2>"
        "<p>افتح البوت بعد متابعة قناة التحديثات والتسجيل فيه، ثم أرسل:</p>"
        f"<h1 dir='ltr'>/link {code}</h1>"
        "<p>الرمز صالح 10 دقائق. بعد الربط سيتوحد رصيدك وطلباتك في البوت والموقع.</p>"
        "<p><a href='https://t.me/YemenSubscriptionsBot'>فتح البوت</a> · "
        "<a href='/shop/account'>عودة لحسابي</a></p></div>")

async def shop_account(request: Request):
    _acc_auth = _shop_auth(request)
    if _acc_auth:
        _monitor_site(_acc_auth, "فتح حسابي")
    else:
        _acc_gid = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
        if _acc_gid:
            _monitor_guest(_acc_gid, "فتح حسابي")
    auth = _shop_auth(request)
    if auth is None:
        return RedirectResponse("/shop")
    tid = auth["telegram_id"]
    rates = await get_currency_rates()
    async with Database().session() as session:
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        ui = await _site_ui_ctx(session)
        auth = await _auth_with_balance(session, auth, rates)
        balance = auth.get("balance")
        if not balance:
            prices = convert_price(0, rates)
            balance = {
                "usd": "$" + str(prices["usd"]),
                "sar": str(prices["sar"]) + " ريال سعودي",
                "yer": str(prices["yer"]) + " ريال يمني",
            }
        user = (await session.execute(
            select(User).where(User.telegram_id == tid)
        )).scalar_one_or_none()
        local_n, local_sum = (await session.execute(
            select(sa_func.count(LocalSubscriptionOrder.id),
                   sa_func.coalesce(sa_func.sum(LocalSubscriptionOrder.total_price), 0))
            .where(LocalSubscriptionOrder.user_id == tid,
                   LocalSubscriptionOrder.status.notin_(["rejected", "cancelled"]))
        )).one()
        sup_n, sup_sum = (await session.execute(
            select(sa_func.count(SupplierOrder.id),
                   sa_func.coalesce(sa_func.sum(SupplierOrder.selling_price * SupplierOrder.quantity), 0))
            .where(SupplierOrder.user_id == tid,
                   SupplierOrder.status.notin_(["failed", "rejected", "cancelled"]))
        )).one()
        topup_n = (await session.execute(
            select(sa_func.count(TopUpRequest.id)).where(
                TopUpRequest.user_id == tid, TopUpRequest.status == "approved")
        )).scalar_one()
        vtx_n = (await session.execute(
            select(sa_func.count(VerifiedTransaction.id)).where(
                VerifiedTransaction.user_id == tid,
                VerifiedTransaction.used_for == "topup")
        )).scalar_one()
    name = auth.get("name") or "عميل"
    joined = _fmt_dt(user.registration_date) if user is not None else None
    email = user.email if user is not None else None
    spent = Decimal(str(local_sum or 0)) + Decimal(str(sup_sum or 0))
    return templates.TemplateResponse(request, "shop/account.html", {
        "auth": auth,
        "balance": balance,
        "account": {
            "name": name,
            "initial": (name or "?")[:1],
            "method": "تليجرام" if tid > 0 else "البريد الإلكتروني",
            "number": tid if tid > 0 else None,
            "email": email,
            "joined": joined or "—",
        },
        "stats": {
            "orders": int(local_n or 0) + int(sup_n or 0),
            "spent": f"${spent:.2f}",
            "topups": int(topup_n or 0) + int(vtx_n or 0),
        },
        **ui,
    })


async def shop_rules(request: Request):
    """Public rules page: the same bilingual rules as the bot, each in its
    own card. No login required — rules apply to everyone."""
    async with Database().session() as session:
        rows = (await session.execute(
            select(BotRule)
            .where(BotRule.is_active == True)  # noqa: E712
            .order_by(BotRule.sort_order, BotRule.id)
        )).scalars().all()
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        ui = await _site_ui_ctx(session)
    rules = [
        {
            "n": i + 1,
            "text": (r.text or "").strip(),
            "text_en": (r.text_en or "").strip(),
        }
        for i, r in enumerate(rows)
    ]
    _rules_auth = _shop_auth(request)
    _rules_gid = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
    _rules_new = _rules_gid is None
    if _rules_new:
        _rules_gid = "g-" + os.urandom(4).hex()
    if _rules_auth:
        _monitor_site(_rules_auth, "فتح القوانين")
    else:
        _monitor_guest(_rules_gid, "فتح القوانين")
    resp = templates.TemplateResponse(request, "shop/rules.html", {
        "title": "القوانين", "rules": rules, "auth": _rules_auth,
        **ui,
    })
    if _rules_new:
        resp.set_cookie(_GUEST_COOKIE, _rules_gid, max_age=_GUEST_MAX_AGE, path="/", httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax")
    return resp

async def shop_help(request: Request):
    """Public help page: three tabs (support, wallet top-up, buying a
    product) with bilingual step-by-step guides and screenshots. No login
    required — the guides are for everyone."""
    _help_auth = _shop_auth(request)
    _help_gid = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
    _help_new = _help_gid is None
    if _help_new:
        _help_gid = "g-" + os.urandom(4).hex()
    if _help_auth:
        _monitor_site(_help_auth, "فتح المساعدة")
    else:
        _monitor_guest(_help_gid, "فتح المساعدة")
    resp = templates.TemplateResponse(request, "shop/help.html", {
        "title": "المساعدة", "auth": _help_auth,
    })
    if _help_new:
        resp.set_cookie(_GUEST_COOKIE, _help_gid, max_age=_GUEST_MAX_AGE, path="/", httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax")
    return resp


async def shop_track(request: Request):
    """v91: guest order tracking by signed link; status only."""
    token = request.path_params.get("token") or ""
    try:
        data = _track_signer().loads(token, max_age=60 * 60 * 24 * 180)
        kind, oid = data.get("k"), int(data.get("id"))
    except Exception:
        return _not_found(request, "رابط التتبع غير صالح أو منتهٍ.")
    async with Database().session() as session:
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        ui = await _site_ui_ctx(session)
        order = None
        if kind == "local":
            o = (await session.execute(
                select(LocalSubscriptionOrder)
                .where(LocalSubscriptionOrder.id == oid)
            )).scalars().first()
            if o is not None:
                sub = o.subscription
                delivery_type = ((sub.delivery_type or "codes").lower()
                                 if sub is not None else "codes")
                status_ar, _nd, _fl = _local_order_display(o, delivery_type)
                order = {
                    "kind": "local", "id": o.id,
                    "name": sub.name if sub is not None else "اشتراك محلي",
                    "supplier_name": None, "quantity": o.quantity,
                    "total": f"${o.total_price:.2f}",
                    "status_ar": status_ar, "status_class": "waiting",
                    "delivered": None, "needs_data": False,
                    "waiting": status_ar in ("قيد التفعيل", "قيد المراجعة"),
                    "error": None, "time": _fmt_dt(o.created_at),
                    "product_url": (f"/shop/product/local/{sub.id}"
                                    if sub is not None else None),
                    "track_url": None, "expiry": None,
                }
        elif kind == "supplier":
            o = (await session.execute(
                select(SupplierOrder).where(SupplierOrder.id == oid)
            )).scalars().first()
            if o is not None:
                p = (await session.execute(
                    select(SupplierProduct)
                    .where(SupplierProduct.id == o.product_id)
                )).scalars().first()
                total = (Decimal(str(o.selling_price or 0))
                         * int(o.quantity or 0)).quantize(Decimal("0.01"))
                order = {
                    "kind": "supplier", "id": o.id,
                    "name": (_display_product_name(p.name)
                             if p is not None else "منتج مورد"),
                    "supplier_name": "", "quantity": o.quantity,
                    "total": f"${total:.2f}",
                    "status_ar": _SUPPLIER_STATUS_AR.get(o.status, o.status),
                    "status_class": "waiting", "delivered": None,
                    "needs_data": False,
                    "waiting": (o.status or "pending") == "pending",
                    "error": None, "time": _fmt_dt(o.created_at),
                    "product_url": (f"/shop/product/supplier/{o.supplier_id}/{o.product_id}"
                                    if p is not None else None),
                    "track_url": None, "expiry": None,
                }
    if order is None:
        return _not_found(request, "الطلب غير موجود.")
    return templates.TemplateResponse(request, "shop/orders.html", {
        "title": "تتبع الطلب", "orders": [order], "bought_id": None,
        "bought_waiting": False, "error": None,
        "auth": _shop_auth(request), **ui,
    })




# --- v94: PWA (installable app on phones) ------------------------------
_PWA_MANIFEST = {
    "name": "منصة اليمن الإلكترونية",
    "short_name": "منصة اليمن",
    "description": "اشتراكات رقمية وأرقام تفعيل وشحن ألعاب",
    "lang": "ar", "dir": "rtl",
    "start_url": "/shop", "scope": "/shop/",
    "display": "standalone",
    "background_color": "#0a0f1a", "theme_color": "#0a0f1a",
    "icons": [
        {"src": "/shop/pwa-icon/192.png", "sizes": "192x192",
         "type": "image/png", "purpose": "any maskable"},
        {"src": "/shop/pwa-icon/512.png", "sizes": "512x512",
         "type": "image/png", "purpose": "any maskable"},
    ],
}

_PWA_SW = """
const CACHE = 'yemen-shop-v215';
self.addEventListener('install', e => { self.skipWaiting(); });
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(
    ks.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  // Pages: network first, cache fallback (offline shell).
  if (e.request.mode === 'navigate') {
    if (url.pathname.startsWith('/shop/settings')) return;
    e.respondWith(fetch(e.request).then(r => {
      if (url.pathname === '/shop') {
        const copy = r.clone();
        caches.open(CACHE).then(c => c.put('/shop', copy));
      }
      return r;
    }).catch(() => caches.match('/shop')));
    return;
  }
  // Static-ish assets: cache first.
  if (/\\.(png|jpg|jpeg|svg|webp|ico)$/.test(url.pathname)) {
    e.respondWith(caches.match(e.request).then(hit => hit ||
      fetch(e.request).then(r => {
        const copy = r.clone();
        caches.open(CACHE).then(c => c.put(e.request, copy));
        return r;
      })));
  }
});
// v215: support reply push. Payload is JSON {title, body, url};
// a click focuses an open shop tab or opens the support chat.
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) {}
  const title = d.title || 'منصة اليمن الإلكترونية';
  e.waitUntil(self.registration.showNotification(title, {
    body: d.body || '💬 رد عليك الدعم الفني',
    icon: '/shop/pwa-icon/192.png',
    badge: '/shop/pwa-icon/192.png',
    tag: 'yemen-support-reply',
    renotify: true,
    dir: 'rtl', lang: 'ar',
    data: {url: d.url || '/shop/support'}
  }));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url)
    || '/shop/support';
  e.waitUntil(clients.matchAll({type: 'window', includeUncontrolled: true})
    .then(list => {
      for (const c of list) {
        if (c.url.indexOf('/shop') > -1 && 'focus' in c) {
          if ('navigate' in c) c.navigate(url);
          return c.focus();
        }
      }
      return clients.openWindow(url);
    }));
});
"""

_PWA_ICON_B64 = {192: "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", 512: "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"}

async def shop_pwa_manifest(request: Request):
    if request.query_params.get("app") == "settings":
        m = dict(_PWA_MANIFEST)
        m.update({"name": "إعدادات منصة اليمن", "short_name": "الإعدادات",
                  "start_url": "/shop/settings", "id": "/shop/settings"})
        return JSONResponse(m, media_type="application/manifest+json")
    return JSONResponse(_PWA_MANIFEST,
                        media_type="application/manifest+json")


async def shop_pwa_sw(request: Request):
    return Response(_PWA_SW, media_type="application/javascript",
                    headers={"Service-Worker-Allowed": "/shop/"})


def _pwa_icon_png(size: int) -> bytes:
    """Gold Y on navy, drawn with stdlib only (no binary assets)."""
    import struct
    import zlib

    bg = (10, 15, 26)
    gold = (245, 197, 66)
    # 5x7 pixel font for Y
    glyph = ["10001", "10001", "01010", "00100",
             "00100", "00100", "00100"]
    scale = max(1, size // 12)
    gw, gh = 5 * scale, 7 * scale
    ox, oy = (size - gw) // 2, (size - gh) // 2
    ring = max(2, size // 48)
    margin = size // 16
    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            on_ring = (margin <= x < size - margin
                       and margin <= y < size - margin
                       and (x < margin + ring or x >= size - margin - ring
                            or y < margin + ring
                            or y >= size - margin - ring))
            gx, gy = (x - ox) // scale, (y - oy) // scale
            on_glyph = (0 <= gx < 5 and 0 <= gy < 7
                        and glyph[gy][gx] == "1")
            row += bytes(gold if (on_ring or on_glyph) else bg)
        rows.append(b"\x00" + bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


async def shop_pwa_icon(request: Request):
    size = request.path_params.get("size") or 192
    if size not in (192, 512):
        return Response(status_code=404)
    import base64 as _b64

    return Response(_b64.b64decode(_PWA_ICON_B64[size]),
                    media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})
    return Response(_pwa_icon_png(size), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})



# --- v101/v207: in-site support chat (WhatsApp style) -------------------
_SUPPORT_LABEL_COLORS = frozenset([
    "#b8860b", "#5b8c5a", "#1d7fb8", "#1d3557", "#0f766e",
    "#d92d20", "#b54708", "#7a4a21", "#667781", "#6d28d9",
])
_SUPPORT_LABEL_ICONS = frozenset([
    "📌", "⭐", "🔁", "⚠️", "💸", "🌱", "📦", "❤️", "🔥",
    "👑", "💎", "🧲", "✅", "⏰", "🎯",
])
_SUPPORT_BLOCK_DURATIONS = {"day": 1, "week": 7, "month": 30, "forever": None}
_SUPPORT_BLOCK_REASONS = frozenset(
    ["إزعاج", "سب وإساءة", "احتيال", "تهديد", "أخرى"])
_SITE_BLOCK_MESSAGE = (
    "حسابك محظور من موقع منصة اليمن الإلكترونية. "
    "رصيدك وطلباتك المدفوعة محفوظة ولم تُحذف.")
_CHAT_BLOCK_MESSAGE = "لا يمكنك مراسلة الدعم حالياً."


def _support_block_active(kind, until, now=None):
    """Pure block check: site blocks never expire; chat blocks expire
    at `until` (None = permanent). Naive datetimes are read as UTC."""
    if kind not in ("chat", "site"):
        return False
    if kind == "site" or until is None:
        return True
    now = now or datetime.now(timezone.utc)
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return until > now


def _support_block_until(duration, now=None):
    """Chat-block expiry for a duration key; None = permanent/unknown."""
    days = _SUPPORT_BLOCK_DURATIONS.get(str(duration or ""))
    if not days:
        return None
    return (now or datetime.now(timezone.utc)) + timedelta(days=days)



# --- v208: real presence / typing (WhatsApp-style) ---
# One light row per actor+conversation: actor 'customer' is that
# customer in their own chat; actor 'admin' is the admin inside that
# customer's chat only, so a customer never sees a fake "online".
_PRESENCE_ONLINE_WINDOW = 45
_PRESENCE_TYPING_SECONDS = 4
_PRESENCE_WRITE_MIN_INTERVAL = 2.0
_presence_last_write = {}


def _parse_support_uid(raw):
    """Strict support user id: optional minus + digits, never zero.

    Email customers have negative ids, and Starlette's {user_id:int}
    convertor rejects negatives (the v207 "Not Found" on old chats),
    so the chat route takes a plain segment and validates it here.
    """
    s = str(raw if raw is not None else "").strip()
    if not re.fullmatch(r"-?\d{1,19}", s):
        return None
    uid = int(s)
    return uid or None


_AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
              "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر",
              "ديسمبر"]


def _presence_when_text(dt, now, prefix):
    """'آخر ظهور/نشاط اليوم 10:35 مساءً' in Riyadh 12-hour time;
    أمس for yesterday, full Arabic date (with clock) when older.
    Empty string when there is no real timestamp to claim."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    riyadh = timezone(timedelta(hours=3))
    local = dt.astimezone(riyadh)
    today = now.astimezone(riyadh).date()
    suffix = "صباحاً" if local.hour < 12 else "مساءً"
    clock = f"{local.hour % 12 or 12}:{local.minute:02d} {suffix}"
    if local.date() == today:
        return f"{prefix} اليوم {clock}"
    if local.date() == today - timedelta(days=1):
        return f"{prefix} أمس {clock}"
    # Older than yesterday: date only, so the line fits a phone
    # header on one line without truncation.
    return f"{prefix} {local.day} {_AR_MONTHS[local.month - 1]} {local.year}"


def _presence_state(last_seen=None, typing_until=None, is_online=0,
                    now=None, fallback_activity=None):
    """Pure presence state: online / typing / Arabic status text.

    No presence row (customer never opened the chat since v208, or
    an old chat): fall back to the last real activity (their last
    message) as honest 'آخر نشاط ...', never the user id. With no
    activity either, text stays empty and the page shows a neutral
    label instead of inventing a last-seen."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    def _aware(dt):
        if dt is None:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    last_seen = _aware(last_seen)
    typing_until = _aware(typing_until)
    age = None
    if last_seen is not None:
        age = max(0.0, (now - last_seen).total_seconds())
    online = bool(is_online) and age is not None and \
        age <= _PRESENCE_ONLINE_WINDOW
    typing = bool(is_online) and typing_until is not None and \
        typing_until > now
    if typing:
        online = True
    if online:
        text = "متصل الآن"
    elif last_seen is not None:
        text = _presence_when_text(last_seen, now, "آخر ظهور")
    else:
        text = _presence_when_text(_aware(fallback_activity), now,
                                   "آخر نشاط")
    return {"online": online, "typing": typing, "text": text}


def _presence_offline(fallback_activity=None, now=None):
    return _presence_state(now=now,
                           fallback_activity=fallback_activity)


async def _support_last_activity(session, user_id, sender):
    """Last real message time from that sender, or None."""
    await _ensure_site_tables(session)
    row = (await session.execute(text(
        "SELECT MAX(created_at) FROM site_support_messages "
        "WHERE user_id = :u AND sender = :s "
        "AND COALESCE(auto_kind, '') = ''"),
        {"u": int(user_id), "s": sender})).first()
    return row[0] if row else None


async def _support_last_customer_activity_map(session):
    await _ensure_site_tables(session)
    rows = (await session.execute(text(
        "SELECT user_id, MAX(created_at) FROM site_support_messages "
        "WHERE sender = 'customer' GROUP BY user_id"))).all()
    return {int(r[0]): r[1] for r in rows}


async def _presence_row(session, actor, user_id,
                        fallback_activity=None):
    await _ensure_site_tables(session)
    row = (await session.execute(text(
        "SELECT last_seen, typing_until, is_online "
        "FROM site_support_presence "
        "WHERE actor = :a AND user_id = :u"),
        {"a": actor, "u": int(user_id)})).first()
    if row is None:
        return _presence_offline(fallback_activity)
    return _presence_state(row[0], row[1], row[2],
                           fallback_activity=fallback_activity)


async def _presence_touch(session, actor, user_id, typing=None,
                          offline=False):
    """Heartbeat / typing write, rate-limited to protect the small
    Render instance. typing=None keeps the typing flag untouched."""
    key = (actor, int(user_id))
    now_ts = time.time()
    if not offline and typing is not False:
        if now_ts - _presence_last_write.get(key, 0) < \
                _PRESENCE_WRITE_MIN_INTERVAL:
            return False
    if len(_presence_last_write) > 5000:
        _presence_last_write.clear()
    _presence_last_write[key] = now_ts
    await _ensure_site_tables(session)
    typing_until = None
    if typing:
        typing_until = datetime.now(timezone.utc) + timedelta(
            seconds=_PRESENCE_TYPING_SECONDS)
    await session.execute(text(
        "INSERT INTO site_support_presence "
        "(actor, user_id, last_seen, typing_until, is_online) "
        "VALUES (:a, :u, now(), :tu, :on) "
        "ON CONFLICT (actor, user_id) DO UPDATE SET "
        "last_seen = now(), is_online = EXCLUDED.is_online, "
        "typing_until = CASE WHEN :tset THEN EXCLUDED.typing_until "
        "ELSE site_support_presence.typing_until END"),
        {"a": actor, "u": int(user_id), "tu": typing_until,
         "on": 0 if offline else 1, "tset": typing is not None})
    await session.commit()
    return True


async def _presence_clear_typing(session, actor, user_id):
    await session.execute(text(
        "UPDATE site_support_presence SET typing_until = NULL "
        "WHERE actor = :a AND user_id = :u"),
        {"a": actor, "u": int(user_id)})


async def _presence_customer_map(session, fallback_map=None):
    """{user_id: state}; customers with no presence row fall back
    to their last message as 'آخر نشاط ...' (never the user id)."""
    await _ensure_site_tables(session)
    rows = (await session.execute(text(
        "SELECT user_id, last_seen, typing_until, is_online "
        "FROM site_support_presence WHERE actor = 'customer'"))).all()
    states = {int(r[0]): _presence_state(r[1], r[2], r[3])
              for r in rows}
    for uid, activity in (fallback_map or {}).items():
        if int(uid) not in states:
            states[int(uid)] = _presence_offline(activity)
    return states

def _support_label_clean(name, icon, color):
    """Validate an admin label; returns (name, icon, color) or None.
    Colours are an allowlist with no pink, per the owner's rule."""
    name = str(name or "").strip()[:28]
    icon = str(icon or "📌").strip()
    color = str(color or "").strip().lower()
    if not name or icon not in _SUPPORT_LABEL_ICONS:
        return None
    if color not in _SUPPORT_LABEL_COLORS:
        return None
    return name, icon, color


async def _support_block_row(session, user_id):
    """Active block dict for a user, or None (expired chat = None)."""
    await _ensure_site_tables(session)
    row = (await session.execute(text(
        "SELECT kind, reason, until, created_at "
        "FROM site_support_blocks WHERE user_id = :u"),
        {"u": int(user_id)})).first()
    if row is None or not _support_block_active(row[0], row[2]):
        return None
    return {"kind": row[0], "reason": row[1] or "",
            "until": _fmt_dt(row[2]) if row[2] else "",
            "since": _fmt_dt(row[3]) or ""}


async def _site_blocked(session, user_id):
    block = await _support_block_row(session, user_id)
    return bool(block and block["kind"] == "site")


async def _guard_site_block(request):
    """v207: hard block for buy/topup POSTs for site-blocked users.
    Balance and paid orders are never touched. Fail-open on a DB
    surprise, exactly like the maintenance guard, so the shop and
    the purchase path can never break because of this check."""
    if await _is_shop_admin_async(request):
        return None
    auth = _shop_auth(request)
    if auth is None:
        return None
    try:
        async with Database().session() as session:
            blocked = await _site_blocked(session, auth["telegram_id"])
    except Exception:
        logger.exception("site block guard failed; allowing request")
        return None
    if not blocked:
        return None
    return JSONResponse({"ok": False, "error": _SITE_BLOCK_MESSAGE},
                        status_code=403)


def _support_day_clock(dt):
    """(day label, clock) in Riyadh time for WhatsApp-style bubbles."""
    if not dt:
        return "", ""
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(timezone(timedelta(hours=3)))
        today = datetime.now(timezone(timedelta(hours=3))).date()
        if local.date() == today:
            day = "اليوم"
        elif local.date() == today - timedelta(days=1):
            day = "أمس"
        else:
            day = local.strftime("%Y-%m-%d")
        suffix = "صباحاً" if local.hour < 12 else "مساءً"
        return day, local.strftime("%I:%M") + " " + suffix
    except Exception:
        return "", ""


def _support_tick_state(is_read, is_delivered):
    """WhatsApp tick state: sent (single grey) / delivered (double
    grey) / read (double blue). Read always wins, so a legacy read
    row can never regress."""
    if is_read:
        return "read"
    return "delivered" if is_delivered else "sent"


def _support_client_key(raw):
    """Idempotency key from the client, strict shape or '' (legacy
    clients without a key keep the old behaviour, never deduped)."""
    key = str(raw or "").strip()
    return key if re.fullmatch(r"[A-Za-z0-9_-]{8,64}", key) else ""


async def _support_existing_id(session, user_id, sender, client_key):
    """Message id already stored for this client key, or None."""
    if not client_key:
        return None
    await _ensure_site_tables(session)
    row = (await session.execute(text(
        "SELECT id FROM site_support_messages "
        "WHERE user_id = :u AND sender = :s AND client_key = :k"),
        {"u": int(user_id), "s": sender, "k": client_key})).first()
    return row[0] if row else None


async def _support_insert_text(session, user_id, user_name, sender,
                               body, client_key, product_ref="",
                               product_mode="", auto_kind=""):
    """Insert one text message; returns (id, duplicate). The partial
    unique index makes concurrent retries collapse to one row."""
    row = (await session.execute(text(
        "INSERT INTO site_support_messages "
        "(user_id, user_name, sender, body, is_read, is_delivered, "
        "client_key, product_ref, product_mode, auto_kind) "
        "VALUES (:u, :n, :s, :b, 0, 0, :k, :pr, :pm, :ak) "
        "ON CONFLICT (user_id, sender, client_key) "
        "WHERE client_key <> '' DO NOTHING RETURNING id"),
        {"u": int(user_id), "n": str(user_name or "")[:100],
         "s": sender, "b": body, "k": client_key,
         "pr": product_ref or "", "pm": product_mode or "",
         "ak": auto_kind or ""})).first()
    if row:
        return row[0], False
    existing = await _support_existing_id(session, user_id, sender,
                                          client_key)
    return existing, True


async def _support_mark_received(session, user_id, reader, read=False):
    """Mark the OTHER side's messages delivered (their page received
    them) and, only when read=True (chat open and visible), read.
    Callers must skip this entirely for blocked conversations, so a
    blocked customer never generates fake delivered/read ticks."""
    other = "admin" if reader == "customer" else "customer"
    if read:
        sql = ("UPDATE site_support_messages "
               "SET is_delivered = 1, is_read = 1 "
               "WHERE user_id = :u AND sender = :s "
               "AND (is_delivered = 0 OR is_read = 0)")
    else:
        sql = ("UPDATE site_support_messages SET is_delivered = 1 "
               "WHERE user_id = :u AND sender = :s "
               "AND is_delivered = 0")
    await session.execute(text(sql),
                          {"u": int(user_id), "s": other})
    await session.commit()


async def _support_mark_list_delivered(session):
    """Admin inbox received the list: customer messages count as
    delivered (double grey), never read, and never for a customer
    with an active block."""
    await _ensure_site_tables(session)
    await session.execute(text(
        "UPDATE site_support_messages m SET is_delivered = 1 "
        "WHERE m.sender = 'customer' AND m.is_delivered = 0 "
        "AND NOT EXISTS (SELECT 1 FROM site_support_blocks b "
        "WHERE b.user_id = m.user_id AND (b.kind = 'site' "
        "OR b.until IS NULL OR b.until > now()))"))
    await session.commit()


async def _support_tick_map(session, user_id, sender, limit=200):
    """{msg_id: tick_state} for the sender's own messages, piggybacked
    on the 3s presence poll so ticks update without a page reload."""
    await _ensure_site_tables(session)
    rows = (await session.execute(text(
        "SELECT id, is_read, is_delivered FROM site_support_messages "
        "WHERE user_id = :u AND sender = :s "
        "ORDER BY id DESC LIMIT :n"),
        {"u": int(user_id), "s": sender, "n": limit})).all()
    return {str(r[0]): _support_tick_state(r[1], r[2]) for r in rows}


async def _support_last_tick_map(session):
    """{user_id: tick_state} of each conversation's last admin
    message, for the inbox list row."""
    await _ensure_site_tables(session)
    rows = (await session.execute(text(
        "SELECT DISTINCT ON (user_id) user_id, is_read, is_delivered "
        "FROM site_support_messages WHERE sender = 'admin' "
        "ORDER BY user_id, id DESC"))).all()
    return {str(int(r[0])): _support_tick_state(r[1], r[2])
            for r in rows}


async def _support_rows(session, user_id, limit=200):
    await _ensure_site_tables(session)
    rows = (await session.execute(text(
        "SELECT id, sender, body, created_at, "
        "(image IS NOT NULL), reaction, is_read, is_delivered, "
        "COALESCE(product_ref, ''), COALESCE(product_mode, ''), "
        "COALESCE(auto_kind, '') "
        "FROM site_support_messages "
        "WHERE user_id = :u ORDER BY id DESC LIMIT :n"),
        {"u": int(user_id), "n": limit})).all()
    # v214: resolve product cards live (current price/availability
    # with the site rates), one lookup per distinct ref.
    cards = {}
    refs = sorted({r[8] for r in rows if r[8]})
    if refs:
        try:
            rates = await _cached_rates()
            for ref in refs:
                cards[ref] = await _support_product_card(
                    session, ref, rates)
        except Exception:
            logger.exception("support product card resolve failed")
            cards = {}
    out = []
    for r in reversed(rows):
        day, clock = _support_day_clock(r[3])
        out.append({"id": r[0], "sender": r[1], "body": r[2],
                    "time": _fmt_dt(r[3]), "day": day, "clock": clock,
                    "has_image": bool(r[4]), "reaction": r[5] or "",
                    "is_read": bool(r[6]),
                    "is_delivered": bool(r[7]),
                    "tick_state": _support_tick_state(r[6], r[7]),
                    "product_ref": r[8], "product_mode": r[9],
                    "auto_kind": (r[10] or "").split(":")[0],
                    "product": cards.get(r[8]) if r[8] else None})
    return out


async def _support_labels(session):
    """All admin labels with customer counts (admin-only data)."""
    await _ensure_site_tables(session)
    rows = (await session.execute(text(
        "SELECT l.id, l.name, l.icon, l.color, COUNT(u.user_id) "
        "FROM site_support_labels l "
        "LEFT JOIN site_support_user_labels u ON u.label_id = l.id "
        "GROUP BY l.id, l.name, l.icon, l.color, l.sort_order "
        "ORDER BY l.sort_order, l.id"))).all()
    return [{"id": r[0], "name": r[1], "icon": r[2] or "📌",
             "color": r[3] or "#0f766e", "count": int(r[4] or 0)}
            for r in rows]


async def _support_user_label_ids(session, user_id):
    await _ensure_site_tables(session)
    rows = (await session.execute(text(
        "SELECT label_id FROM site_support_user_labels "
        "WHERE user_id = :u"), {"u": int(user_id)})).all()
    return [r[0] for r in rows]


async def _support_conversations(session, limit=200):
    """Admin inbox rows: last message, unread, labels, block, pin."""
    await _ensure_site_tables(session)
    rows = (await session.execute(text(
        "SELECT m.user_id, m.user_name, m.sender, m.body, "
        "(m.image IS NOT NULL), m.created_at, agg.unread, agg.name, "
        "m.is_read, m.is_delivered, agg.last_customer_at, agg.total "
        "FROM (SELECT DISTINCT ON (user_id) * "
        "      FROM site_support_messages "
        "      ORDER BY user_id, id DESC) m "
        "JOIN (SELECT user_id, MAX(user_name) AS name, "
        "      SUM(CASE WHEN sender = 'customer' AND is_read = 0 "
        "          THEN 1 ELSE 0 END) AS unread, "
        "      MAX(CASE WHEN sender = 'customer' "
        "          THEN created_at END) AS last_customer_at, "
        "      COUNT(*) AS total "
        "      FROM site_support_messages GROUP BY user_id) agg "
        "  ON agg.user_id = m.user_id "
        "ORDER BY m.created_at DESC LIMIT :n"), {"n": limit})).all()
    label_rows = (await session.execute(text(
        "SELECT user_id, label_id FROM site_support_user_labels"))).all()
    labels_by_user = {}
    for uid, lid in label_rows:
        labels_by_user.setdefault(int(uid), []).append(lid)
    block_rows = (await session.execute(text(
        "SELECT user_id, kind, reason, until FROM site_support_blocks"
    ))).all()
    blocks = {}
    for uid, kind, reason, until in block_rows:
        if _support_block_active(kind, until):
            blocks[int(uid)] = {"kind": kind, "reason": reason or "",
                                "until": _fmt_dt(until) if until else ""}
    pin_rows = (await session.execute(text(
        "SELECT user_id FROM site_support_pins"))).all()
    presence_map = await _presence_customer_map(session)
    pins = {int(r[0]) for r in pin_rows}
    convs = []
    for r in rows:
        uid = int(r[0])
        day, clock = _support_day_clock(r[5])
        convs.append({
            "user_id": uid, "name": r[7] or r[1] or str(uid),
            "last_sender": r[2], "last_body": (r[3] or "")[:160],
            "last_image": bool(r[4]), "time": _fmt_dt(r[5]),
            "day": day, "clock": clock, "unread": int(r[6] or 0),
            "last_tick_state": _support_tick_state(r[8], r[9]),
            "message_count": int(r[11] or 0),
            "label_ids": labels_by_user.get(uid, []),
            "block": blocks.get(uid), "pinned": uid in pins,
            "presence": (_presence_offline() if uid in blocks
                         else presence_map.get(
                             uid, _presence_offline(r[10]))),
        })
    convs.sort(key=lambda c: (not c["pinned"],))
    return convs


# --- v214: product shortcuts (admin) + auto replies ------------------
# Shortcuts: the admin searches the live catalog from inside a chat
# and sends a product card / link as a real support message. Only a
# reference is stored (product_ref/product_mode); name, image,
# description and the three-currency price are resolved live at
# render time with the site's own rates, so a card can never show a
# stale price. A product that later becomes unavailable/hidden
# renders with a «غير متوفر حالياً» notice and a disabled buy button.
# Auto replies: welcome (first customer message of the Riyadh day),
# delay (no real admin reply within N minutes), off-hours
# (23:30-08:30 Riyadh by default). Each kind fires at most once per
# conversation per Riyadh day; off-hours replaces delay; a real
# admin reply cancels delay; blocked customers generate nothing.
# No background task: delay is checked on the existing message
# polls and page opens, so it lands within one poll (~10s) of the
# deadline while either side has the chat open, or on next open.
_RIYADH_TZ = timezone(timedelta(hours=3))
_AUTOREPLY_KINDS = ("welcome", "delay", "offhours")
_AUTOREPLY_KIND_AR = {"welcome": "ترحيب فوري",
                      "delay": "تأخر الرد",
                      "offhours": "انتهى الدوام"}


def _parse_product_ref(ref):
    """'local:5' / 'supplier:8:123' -> (kind, supplier_id, id)."""
    parts = str(ref or "").strip().split(":")
    try:
        if len(parts) == 2 and parts[0] == "local":
            pid = int(parts[1])
            return ("local", None, pid) if pid > 0 else None
        if len(parts) == 3 and parts[0] == "supplier":
            sid, pid = int(parts[1]), int(parts[2])
            if sid > 0 and pid > 0:
                return ("supplier", sid, pid)
    except (TypeError, ValueError):
        return None
    return None


def _stock_label(available, qty, unlimited):
    """v230: smart quantity badge for offer cards. Exact remaining
    count only when it is a real limited stock and small enough to
    matter (<=100); <=10 gets urgency. Unlimited/unknown/huge stock
    shows plain available -- never an invented number."""
    if not available:
        return "⛔ نفدت الكمية" if qty == 0 else "⛔ غير متوفر حالياً"
    if unlimited or qty is None:
        return "✅ متوفر"
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        return "✅ متوفر"
    if qty <= 0:
        return "⛔ نفدت الكمية"
    if qty <= 10:
        return f"🔥 باقي {qty} فقط"
    if qty <= 100:
        return f"✅ متوفر · باقي {qty}"
    return "✅ متوفر"


def _support_card_payload(card, available):
    stock = card.get("stock") or {}
    qty = stock.get("qty")
    unlimited = bool(stock.get("unlimited"))
    return {
        "ref": (f"local:{card['id']}" if card["kind"] == "local"
                else f"supplier:{card['supplier_id']}:{card['id']}"),
        "kind": card["kind"], "id": card["id"],
        "supplier_id": card.get("supplier_id"),
        "name": card["name"], "category": card.get("category") or "",
        "supplier_name": card.get("supplier_name") or "",
        "description": _shorten(card.get("description_full") or "", 700),
        # v226: admin offer preview shows the full description the
        # moment a product is picked, unshortened.
        "description_full": card.get("description_full") or "",
        "image_url": card.get("image_url"),
        "prices": card["prices"], "url": card["url"],
        "available": bool(available),
        # v230: live quantity for the offers badge (real stock only).
        "stock_qty": qty, "stock_unlimited": unlimited,
        "stock_low": bool(available and not unlimited
                          and isinstance(qty, int) and 0 < qty <= 10),
        "stock_label": _stock_label(bool(available), qty, unlimited),
    }


async def _support_product_card(session, ref, rates):
    """Live card for one product ref, or None when it no longer
    exists. available=False for hidden/stopped/out-of-stock, so old
    cards degrade to a notice instead of breaking."""
    parsed = _parse_product_ref(ref)
    if parsed is None:
        return None
    kind, supplier_id, pid = parsed
    if kind == "local":
        sub = (await session.execute(
            select(LocalSubscription)
            .options(selectinload(LocalSubscription.codes))
            .where(LocalSubscription.id == pid))).scalars().first()
        if sub is None:
            return None
        card = _local_card(sub, rates)
        available = (bool(sub.is_active)
                     and card["stock"]["state"] != "out"
                     and bool(card["prices"].get("usd"))
                     and not _is_hidden_card(card))
        return _support_card_payload(card, available)
    prod = await session.get(SupplierProduct, pid)
    if prod is None or prod.supplier_id != supplier_id:
        return None
    prod = await _s8_overlay_one(prod, session)
    if prod is None:
        return None
    sup = await session.get(Supplier, supplier_id)
    card = _supplier_card(
        prod, rates,
        (sup.display_name or sup.name) if sup else None)
    available = (bool(prod.is_visible)
                 and bool(sup and sup.is_active)
                 and _sellable_price(prod.selling_price)
                 and card["stock"]["state"] != "out"
                 and not _is_hidden_card(card))
    return _support_card_payload(card, available)


async def _support_product_search(session, query, limit=20):
    """Admin shortcut search: visible + available + sellable only,
    hidden-by-owner (Netflix/free/خدمات أخرى) never included, same
    Arabic matching and ranking as the catalog search."""
    rates = await _cached_rates()
    tokens = _search_tokens(query) if query else []
    cards = []
    local_q = (select(LocalSubscription)
               .options(selectinload(LocalSubscription.codes))
               .where(LocalSubscription.is_active == True)  # noqa: E712
               .order_by(LocalSubscription.id).limit(300))
    if tokens:
        local_q = _apply_search_prefilter(
            local_q, LocalSubscription, tokens)
    for sub in (await session.execute(local_q)).scalars().all():
        cards.append(_local_card(sub, rates))
    sup_q = (_supplier_card_query()
             .join(Supplier,
                   Supplier.id == SupplierProduct.supplier_id)
             .where(Supplier.is_active == True,  # noqa: E712
                    SupplierProduct.is_visible == True, SupplierProduct.is_available == True, (SupplierProduct.stock > 0) | (SupplierProduct.is_unlimited == True),  # noqa: E712
                    SupplierProduct.is_blocked == False,  # noqa: E712
                    ((Supplier.is_hidden == False)  # noqa: E712
                     | (SupplierProduct.show_in_local == True)),  # noqa: E712
                    SupplierProduct.selling_price > 0)
             .order_by(SupplierProduct.supplier_id,
                       SupplierProduct.selling_price.asc())
             .limit(600))
    if tokens:
        sup_q = _apply_search_prefilter(sup_q, SupplierProduct, tokens)
    sup_names = {}
    for srow in (await session.execute(
            select(Supplier.id, Supplier.display_name, Supplier.name)
            .where(Supplier.is_active == True))).all():  # noqa: E712
        sup_names[srow[0]] = srow[1] or srow[2]
    for prod in await _s8_overlay_products(
            _card_rows(await session.execute(sup_q)), session):
        cards.append(_supplier_card(
            prod, rates, sup_names.get(prod.supplier_id)))
    cards = [c for c in cards
             if not _is_hidden_card(c)
             and c["stock"]["state"] != "out"
             and c["prices"].get("usd")]
    await _renumber_server_cards(session, cards)
    if tokens:
        cards = [c for c in cards
                 if _matches_query(c["name"],
                                   c["description_full"], tokens)]
        cards = _rank_search_cards(cards, tokens)
    return [_support_card_payload(c, True) for c in cards[:limit]]


async def shop_settings_support_products(request: Request):
    """GET admin-only product search for the ⚡ shortcut panel."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    query = (request.query_params.get("q") or "").strip()[:50]
    async with Database().session() as session:
        await _ensure_site_tables(session)
        products = await _support_product_search(session, query)
    return JSONResponse({"ok": True, "products": products})


async def shop_settings_support_send_product(request: Request):
    """POST admin-only: send a product card/link into a chat as a
    real admin message (time + ticks like any admin message)."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    uid = _admin_uid(data)
    ref = str(data.get("ref") or "").strip()[:40]
    mode = str(data.get("mode") or "card")
    if not uid or _parse_product_ref(ref) is None \
            or mode not in ("card", "link"):
        return JSONResponse({"ok": False, "error": "بيانات ناقصة."},
                            status_code=400)
    client_key = _support_client_key(data.get("client_key"))
    async with Database().session() as session:
        await _ensure_site_tables(session)
        if await _support_block_row(session, uid) is not None:
            return JSONResponse(
                {"ok": False,
                 "error": "هذا العميل محظور، ألغِ الحظر أولاً."},
                status_code=409)
        card = await _support_product_card(
            session, ref, await _cached_rates())
        if card is None or not card["available"]:
            return JSONResponse(
                {"ok": False,
                 "error": "هذا المنتج غير متوفر حالياً، اختر غيره."},
                status_code=409)
        body = ("🛒 " + card["name"] if mode == "card"
                else card["name"] + "\n" + card["url"])
        msg_id, duplicate = await _support_insert_text(
            session, uid, "", "admin", body[:2000], client_key,
            product_ref=ref, product_mode=mode)
        await _presence_clear_typing(session, "admin", uid)
        await session.commit()
    if not duplicate:
        _support_notify_bg(uid, msg_id)
    return JSONResponse({"ok": True, "duplicate": duplicate,
                         "id": msg_id})


def _parse_hm(raw):
    """'23:30' -> minutes since midnight, or None."""
    m = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)",
                     str(raw or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _in_time_window(now_local, start_raw, end_raw):
    """True when Riyadh local time is inside [start, end), wrapping
    midnight (23:30-08:30). Equal start/end = never (disabled)."""
    start, end = _parse_hm(start_raw), _parse_hm(end_raw)
    if start is None or end is None or start == end:
        return False
    cur = now_local.hour * 60 + now_local.minute
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def _autoreply_decide(rules, now_utc, event, first_today=False,
                      last_customer_at=None, last_admin_at=None,
                      sent_kinds_today=(),
                      offhours_sent_after_customer=False):
    """Pure decision: which single auto reply (if any) fires now.

    event='message' is a fresh customer message; event='poll' is a
    chat open / message poll checking the delay deadline. At most
    one reply per call and one per kind per Riyadh day (the caller
    passes kinds already sent today). Off-hours beats welcome on a
    first night message and beats/suppresses delay entirely."""
    sent = set(sent_kinds_today or ())
    active = [r for r in (rules or []) if r.get("is_active")]
    now_local = now_utc.astimezone(_RIYADH_TZ)
    off = [r for r in active if r["kind"] == "offhours"
           and _in_time_window(now_local, r.get("start_time"),
                               r.get("end_time"))]
    if event == "message":
        if off:
            return [off[0]] if "offhours" not in sent else []
        welcome = [r for r in active if r["kind"] == "welcome"]
        if first_today and welcome and "welcome" not in sent:
            return [welcome[0]]
        return []
    # poll: only while a customer message is still unanswered by a
    # real admin reply (auto replies never count as that reply).
    if last_customer_at is None:
        return []
    if last_admin_at is not None and last_admin_at >= last_customer_at:
        return []
    if off:
        return [off[0]] if "offhours" not in sent else []
    if offhours_sent_after_customer:
        return []
    if "delay" in sent:
        return []
    age_min = (now_utc - last_customer_at).total_seconds() / 60.0
    for rule in active:
        if rule["kind"] != "delay":
            continue
        try:
            wait = int(rule.get("delay_minutes") or 10)
        except (TypeError, ValueError):
            wait = 10
        if age_min >= max(1, wait):
            return [rule]
    return []


async def _autoreplies(session):
    await _ensure_site_tables(session)
    rows = (await session.execute(text(
        "SELECT id, kind, body, is_active, delay_minutes, "
        "start_time, end_time FROM site_support_autoreplies "
        "ORDER BY sort_order, id"))).all()
    return [{"id": r[0], "kind": r[1],
             "kind_ar": _AUTOREPLY_KIND_AR.get(r[1], r[1]),
             "body": r[2], "is_active": bool(r[3]),
             "delay_minutes": int(r[4] or 10),
             "start_time": r[5] or "23:30",
             "end_time": r[6] or "08:30"} for r in rows]


async def _support_customer_today_count(session, user_id):
    """Customer messages today (Riyadh day), for the welcome rule."""
    await _ensure_site_tables(session)
    row = (await session.execute(text(
        "SELECT COUNT(*) FROM site_support_messages "
        "WHERE user_id = :u AND sender = 'customer' "
        "AND (created_at AT TIME ZONE 'Asia/Riyadh')::date = "
        "(now() AT TIME ZONE 'Asia/Riyadh')::date"),
        {"u": int(user_id)})).first()
    return int(row[0] or 0) if row else 0


async def _autoreply_maybe(session, user_id, customer_name="",
                           event="poll", first_today=False):
    """Fire at most one due auto reply. Fail-open: an auto-reply
    surprise must never break sending, polling or the shop. The
    deterministic client_key (auto-<uid>-<rule>-<Riyadh date>) on
    the partial unique index makes concurrent polls collapse to
    one row, so no duplicate can slip through a race."""
    try:
        uid = int(user_id)
        if await _support_block_row(session, uid) is not None:
            return None
        rules = await _autoreplies(session)
        if not any(r["is_active"] for r in rules):
            return None
        sent_rows = (await session.execute(text(
            "SELECT COALESCE(auto_kind, ''), created_at "
            "FROM site_support_messages "
            "WHERE user_id = :u AND sender = 'admin' "
            "AND COALESCE(auto_kind, '') <> '' "
            "AND (created_at AT TIME ZONE 'Asia/Riyadh')::date = "
            "(now() AT TIME ZONE 'Asia/Riyadh')::date"),
            {"u": uid})).all()
        sent_kinds = {(r[0] or "").split(":")[0] for r in sent_rows}
        last_customer = await _support_last_activity(
            session, uid, "customer")
        last_admin = await _support_last_activity(session, uid, "admin")

        def _aware(dt):
            if dt is None:
                return None
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

        last_customer, last_admin = _aware(last_customer), _aware(last_admin)
        off_after = bool(
            last_customer and any(
                (r[0] or "").split(":")[0] == "offhours"
                and _aware(r[1]) and _aware(r[1]) >= last_customer
                for r in sent_rows))
        due = _autoreply_decide(
            rules, datetime.now(timezone.utc), event,
            first_today=first_today,
            last_customer_at=last_customer,
            last_admin_at=last_admin,
            sent_kinds_today=sent_kinds,
            offhours_sent_after_customer=off_after)
        if not due:
            return None
        rule = due[0]
        name = str(customer_name or "").strip()
        if not name:
            name_row = (await session.execute(text(
                "SELECT MAX(user_name) FROM site_support_messages "
                "WHERE user_id = :u AND sender = 'customer'"),
                {"u": uid})).first()
            name = (name_row[0] if name_row else "") or ""
        body = str(rule["body"] or "").replace(
            "{name}", name).strip()[:2000]
        if not body:
            return None
        day = datetime.now(_RIYADH_TZ).strftime("%Y%m%d")
        msg_id, _dup = await _support_insert_text(
            session, uid, "", "admin", body,
            f"auto-{uid}-{rule['id']}-{day}",
            auto_kind=f"{rule['kind']}:{rule['id']}")
        await session.commit()
        return msg_id
    except Exception:
        logger.exception("support auto reply failed; continuing")
        try:
            await session.rollback()
        except Exception:
            pass
        return None


def _autoreply_clean(data):
    """Validate one auto-reply payload; dict or None."""
    kind = str((data or {}).get("kind") or "")
    body = str((data or {}).get("body") or "").strip()[:1000]
    if kind not in _AUTOREPLY_KINDS or not body:
        return None
    try:
        delay = int((data or {}).get("delay_minutes") or 10)
    except (TypeError, ValueError):
        return None
    delay = min(1440, max(1, delay))
    start = str((data or {}).get("start_time") or "23:30").strip()
    end = str((data or {}).get("end_time") or "08:30").strip()
    if _parse_hm(start) is None or _parse_hm(end) is None:
        return None
    return {"kind": kind, "body": body, "delay_minutes": delay,
            "start_time": start, "end_time": end,
            "is_active": 1 if (data or {}).get("is_active", True) else 0}


async def shop_settings_support_autoreplies(request: Request):
    """POST admin-only auto-reply settings: create / edit / toggle /
    delete, always returning the fresh list for the settings sheet."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    action = str(data.get("action") or "")
    try:
        rule_id = int(data.get("id") or 0)
    except (TypeError, ValueError):
        rule_id = 0
    async with Database().session() as session:
        await _ensure_site_tables(session)
        if action == "create":
            clean = _autoreply_clean(data)
            if clean is None:
                return JSONResponse(
                    {"ok": False,
                     "error": "نوع الرد أو نصه أو وقته غير صالح."},
                    status_code=400)
            await session.execute(text(
                "INSERT INTO site_support_autoreplies "
                "(kind, body, is_active, delay_minutes, start_time, "
                "end_time, sort_order) VALUES (:k, :b, :a, :dm, "
                ":st, :en, (SELECT COALESCE(MAX(sort_order), -1) + 1 "
                "FROM site_support_autoreplies))"),
                {"k": clean["kind"], "b": clean["body"],
                 "a": clean["is_active"],
                 "dm": clean["delay_minutes"],
                 "st": clean["start_time"], "en": clean["end_time"]})
        elif action == "edit":
            clean = _autoreply_clean(data)
            if not rule_id or clean is None:
                return JSONResponse(
                    {"ok": False,
                     "error": "نوع الرد أو نصه أو وقته غير صالح."},
                    status_code=400)
            row = (await session.execute(text(
                "UPDATE site_support_autoreplies SET kind = :k, "
                "body = :b, is_active = :a, delay_minutes = :dm, "
                "start_time = :st, end_time = :en "
                "WHERE id = :i RETURNING id"),
                {"k": clean["kind"], "b": clean["body"],
                 "a": clean["is_active"],
                 "dm": clean["delay_minutes"],
                 "st": clean["start_time"], "en": clean["end_time"],
                 "i": rule_id})).first()
            if row is None:
                return JSONResponse({"ok": False}, status_code=404)
        elif action == "toggle":
            if not rule_id:
                return JSONResponse({"ok": False}, status_code=400)
            row = (await session.execute(text(
                "UPDATE site_support_autoreplies "
                "SET is_active = :a WHERE id = :i RETURNING id"),
                {"a": 1 if data.get("is_active") else 0,
                 "i": rule_id})).first()
            if row is None:
                return JSONResponse({"ok": False}, status_code=404)
        elif action == "delete":
            if not rule_id:
                return JSONResponse({"ok": False}, status_code=400)
            await session.execute(text(
                "DELETE FROM site_support_autoreplies WHERE id = :i"),
                {"i": rule_id})
        else:
            return JSONResponse({"ok": False}, status_code=400)
        await session.commit()
        rules = await _autoreplies(session)
    return JSONResponse({"ok": True, "autoreplies": rules})



async def _canned_replies(session):
    rows = (await session.execute(text(
        "SELECT id, title, body FROM site_support_canned "
        "ORDER BY sort_order, id"))).all()
    return [{"id": r[0], "title": r[1], "body": r[2]} for r in rows]


async def shop_settings_support_canned(request: Request):
    """POST admin-only canned replies: list / create / edit / delete.

    Inserting one only fills the admin composer (client side); the
    admin edits and sends it as a normal reply, so nothing here can
    message a customer by itself. Customers never see the list.
    """
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    action = str(data.get("action") or "list")
    try:
        reply_id = int(data.get("id") or 0)
    except (TypeError, ValueError):
        reply_id = 0
    title = str(data.get("title") or "").strip()[:60]
    body = str(data.get("body") or "").strip()[:1000]
    async with Database().session() as session:
        await _ensure_site_tables(session)
        if action == "create":
            if not title or not body:
                return JSONResponse(
                    {"ok": False, "error": "اكتب عنوان الرد ونصه."},
                    status_code=400)
            await session.execute(text(
                "INSERT INTO site_support_canned "
                "(title, body, sort_order) VALUES (:t, :b, "
                "(SELECT COALESCE(MAX(sort_order), -1) + 1 "
                "FROM site_support_canned))"),
                {"t": title, "b": body})
        elif action == "edit":
            if not reply_id or not title or not body:
                return JSONResponse(
                    {"ok": False, "error": "اكتب عنوان الرد ونصه."},
                    status_code=400)
            row = (await session.execute(text(
                "UPDATE site_support_canned SET title = :t, "
                "body = :b WHERE id = :i RETURNING id"),
                {"t": title, "b": body, "i": reply_id})).first()
            if row is None:
                return JSONResponse({"ok": False}, status_code=404)
        elif action == "delete":
            if not reply_id:
                return JSONResponse({"ok": False}, status_code=400)
            await session.execute(text(
                "DELETE FROM site_support_canned WHERE id = :i"),
                {"i": reply_id})
        elif action != "list":
            return JSONResponse({"ok": False}, status_code=400)
        await session.commit()
        replies = await _canned_replies(session)
    return JSONResponse({"ok": True, "canned": replies})


async def _support_customer_context(session, uid, labels,
                                    user_label_ids):
    """Admin-only context card data for one customer (v237).

    Balance in the three currencies, order count, latest order and
    the customer's labels. Fail-open: any surprise returns None so
    the chat itself never breaks. Never sent to the customer.
    """
    try:
        rates = await get_currency_rates()
        user = await session.get(User, uid)
        prices = _profile_balance(
            (user.balance if user is not None else 0) or 0, rates)
        balance = {
            "usd": "$" + str(prices["usd"]),
            "yer": f"{prices['yer']:,} ريال يمني",
            "sar": str(prices["sar"]) + " ريال سعودي",
        }
        local_count = int((await session.execute(
            select(sa_func.count()).select_from(LocalSubscriptionOrder)
            .where(LocalSubscriptionOrder.user_id == uid))).scalar() or 0)
        sup_count = int((await session.execute(
            select(sa_func.count()).select_from(SupplierOrder)
            .where(SupplierOrder.user_id == uid))).scalar() or 0)
        latest = None
        lo = (await session.execute(
            select(LocalSubscriptionOrder)
            .where(LocalSubscriptionOrder.user_id == uid)
            .order_by(desc(LocalSubscriptionOrder.created_at))
            .limit(1))).scalars().first()
        if lo is not None:
            sub = await session.get(LocalSubscription,
                                    lo.subscription_id)
            status_ar, _nd, _fl = _local_order_display(
                lo, ((sub.delivery_type or "codes").lower()
                     if sub is not None else "codes"))
            latest = {
                "name": sub.name if sub is not None else "اشتراك محلي",
                "status_ar": status_ar,
                "total": f"${lo.total_price:.2f}",
                "time": _fmt_dt(lo.created_at),
                "ts": lo.created_at,
            }
        so = (await session.execute(
            select(SupplierOrder).where(SupplierOrder.user_id == uid)
            .order_by(desc(SupplierOrder.created_at))
            .limit(1))).scalars().first()
        if so is not None and (latest is None or (
                so.created_at and latest["ts"]
                and so.created_at > latest["ts"])):
            prod = await session.get(SupplierProduct, so.product_id)
            latest = {
                "name": (_display_product_name(prod.name)
                         if prod is not None else "منتج مورد"),
                "status_ar": _SUPPLIER_STATUS_AR.get(
                    so.status or "pending", so.status or "pending"),
                "total": f"${(so.selling_price or 0) * (so.quantity or 1):.2f}",
                "time": _fmt_dt(so.created_at),
                "ts": so.created_at,
            }
        if latest is not None:
            latest.pop("ts", None)
        my_labels = [lb for lb in labels
                     if lb.get("id") in set(user_label_ids or [])]
        return {"balance": balance,
                "orders_count": local_count + sup_count,
                "latest_order": latest, "labels": my_labels}
    except Exception:
        logger.exception("support customer context failed")
        return None


# --- v240: customers page in settings (admin only) ---------------------
# Registered customers as cards: login method, balance in the three
# currencies, last activity, order count, purchase total and support
# labels, with search / sort / has-balance filter. The admin can add,
# subtract or zero a balance (amount + currency + reason, confirmed
# before/after in the UI) through the bot's own admin_balance_change,
# so the Operations record and the insufficient-funds guard are the
# exact same ones every other money path uses; nothing in the payment
# logic changes. A client_key claim row makes a double tap / retry
# collapse to one movement. Stop / unstop reuses the v207 site-wide
# block (site_support_blocks kind='site'); balance and paid orders
# are never touched by a block. Every movement and block is logged
# to the monitoring channel with its reason. Customers and guests
# never see any of this: every handler re-checks _is_shop_admin_async.
_CUSTOMERS_SORTS = {
    "recent": "last_activity DESC NULLS LAST, telegram_id DESC",
    "balance": "balance DESC, telegram_id DESC",
    "purchases": "purchases_usd DESC, orders_count DESC, telegram_id DESC",
}
_CUSTOMER_BALANCE_CAP_USD = Decimal("100000")


def _customer_login_method(user_id, email):
    """How the account signs in, from what the DB actually knows.

    Positive id = Telegram. Negative id + email = an email account
    (magic link or Google; both land on the same email row, so the
    two cannot be told apart and are labelled together honestly).
    """
    if int(user_id or 0) > 0:
        return "✈️ تيليجرام"
    if email:
        return "✉️ بريد / Google"
    return "حساب موقع"


def _customer_balance_view(usd_value, rates):
    prices = _profile_balance(usd_value or 0, rates)
    return {
        "usd": "$" + str(prices["usd"]),
        "yer": f"{prices['yer']:,} ريال يمني",
        "sar": str(prices["sar"]) + " ريال سعودي",
        "raw_usd": str(Decimal(str(usd_value or 0)).quantize(
            Decimal("0.0000000001"), rounding=ROUND_HALF_UP)),
    }


def _customer_balance_delta(action, amount_raw, currency, rates,
                            current_usd):
    """Pure balance-edit math: (signed USD delta, error or None).

    add/subtract convert the entered amount with convert_to_usd (the
    same conversion top-ups use, exact to 10dp); zero ignores the
    amount and removes the whole current balance. Never negative:
    subtracting more than the balance, or zeroing an empty balance,
    is refused here and again atomically by admin_balance_change.
    """
    current = Decimal(str(current_usd or 0)).quantize(
        Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
    if action == "zero":
        if current <= 0:
            return None, "رصيد العميل صفر أصلاً."
        return -current, None
    if action not in ("add", "subtract"):
        return None, "اختر إضافة أو إنقاص أو تصفير."
    cur = str(currency or "").strip().upper()
    if cur not in ("USD", "SAR", "YER"):
        return None, "اختر عملة صحيحة."
    try:
        amount = Decimal(str(amount_raw).strip().replace(",", ""))
    except (InvalidOperation, AttributeError, ValueError):
        return None, "اكتب مبلغاً صحيحاً أكبر من صفر."
    if not amount.is_finite() or amount <= 0:
        return None, "اكتب مبلغاً صحيحاً أكبر من صفر."
    if amount > Decimal("10000000"):
        return None, "المبلغ كبير جداً — راجعه قبل التنفيذ."
    usd = convert_to_usd(amount, cur, rates)
    if usd <= 0:
        return None, "المبلغ صغير جداً بعد التحويل."
    if usd > _CUSTOMER_BALANCE_CAP_USD:
        return None, "المبلغ كبير جداً — راجعه قبل التنفيذ."
    if action == "subtract" and usd > current:
        return None, "لا يمكن إنقاص أكثر من رصيد العميل الحالي."
    return (usd if action == "add" else -usd), None


async def _customers_rows(session, rates, query="", sort="recent",
                          only_balance=False, limit=200):
    """Customer cards + overall totals (admin-only data).

    Name comes from the customer's own support messages (the users
    table stores no name), else the email prefix, else the id.
    Last activity is the newest real signal: support message,
    presence heartbeat, latest order, or registration.
    """
    await _ensure_site_tables(session)
    order_sql = _CUSTOMERS_SORTS.get(sort) or _CUSTOMERS_SORTS["recent"]
    rows = (await session.execute(text(
        "WITH base AS ("
        " SELECT u.telegram_id, u.email, u.balance, "
        " u.registration_date, "
        " (SELECT MAX(m.user_name) FROM site_support_messages m "
        "   WHERE m.user_id = u.telegram_id "
        "   AND m.sender = 'customer' AND m.user_name <> '') "
        "   AS support_name, "
        " (SELECT MAX(m.created_at) FROM site_support_messages m "
        "   WHERE m.user_id = u.telegram_id "
        "   AND m.sender = 'customer') AS last_msg_at, "
        " (SELECT MAX(p.last_seen) FROM site_support_presence p "
        "   WHERE p.user_id = u.telegram_id "
        "   AND p.actor = 'customer') AS last_seen_at, "
        " (SELECT COUNT(*) FROM local_subscription_orders o "
        "   WHERE o.user_id = u.telegram_id) "
        " + (SELECT COUNT(*) FROM supplier_orders o "
        "   WHERE o.user_id = u.telegram_id) AS orders_count, "
        " COALESCE((SELECT SUM(o.total_price) "
        "   FROM local_subscription_orders o "
        "   WHERE o.user_id = u.telegram_id "
        "   AND o.status NOT IN ('rejected', 'failed', 'cancelled')), 0) "
        " + COALESCE((SELECT SUM(COALESCE(o.selling_price, 0) "
        "   * COALESCE(o.quantity, 1)) FROM supplier_orders o "
        "   WHERE o.user_id = u.telegram_id "
        "   AND COALESCE(o.status, 'pending') "
        "   NOT IN ('failed', 'cancelled')), 0) AS purchases_usd, "
        " GREATEST(u.registration_date, "
        "   (SELECT MAX(o.created_at) "
        "    FROM local_subscription_orders o "
        "    WHERE o.user_id = u.telegram_id), "
        "   (SELECT MAX(o.created_at) FROM supplier_orders o "
        "    WHERE o.user_id = u.telegram_id)) AS last_order_at "
        " FROM users u) "
        "SELECT telegram_id, email, balance, registration_date, "
        "support_name, orders_count, purchases_usd, "
        "GREATEST(last_msg_at, last_seen_at, last_order_at) "
        "AS last_activity "
        "FROM base "
        "WHERE (:only_balance = 0 OR balance > 0) "
        "AND (:q = '' OR support_name ILIKE :like "
        " OR email ILIKE :like "
        " OR CAST(telegram_id AS TEXT) LIKE :like) "
        f"ORDER BY {order_sql} LIMIT :n"),
        {"only_balance": 1 if only_balance else 0,
         "q": query, "like": "%" + query + "%",
         "n": int(limit)})).all()
    totals = (await session.execute(text(
        "SELECT COUNT(*), COALESCE(SUM(balance), 0), "
        "SUM(CASE WHEN balance > 0 THEN 1 ELSE 0 END) FROM users"))).first()
    labels = await _support_labels(session)
    label_by_id = {lb["id"]: lb for lb in labels}
    label_rows = (await session.execute(text(
        "SELECT user_id, label_id FROM site_support_user_labels"))).all()
    labels_by_user = {}
    for uid, lid in label_rows:
        if lid in label_by_id:
            labels_by_user.setdefault(int(uid), []).append(label_by_id[lid])
    block_rows = (await session.execute(text(
        "SELECT user_id, kind, reason, until "
        "FROM site_support_blocks"))).all()
    blocks = {}
    for uid, kind, reason, until in block_rows:
        if _support_block_active(kind, until):
            blocks[int(uid)] = {"kind": kind, "reason": reason or ""}
    customers = []
    for r in rows:
        uid = int(r[0])
        email = r[1] or ""
        name = (r[4] or "").strip() or (
            email.split("@")[0] if email else str(uid))
        customers.append({
            "user_id": uid,
            "name": name,
            "email": email,
            "method": _customer_login_method(uid, email),
            "balance": _customer_balance_view(r[2], rates),
            "registered": _fmt_dt(r[3]) or "",
            "orders_count": int(r[5] or 0),
            "purchases_usd": f"${Decimal(str(r[6] or 0)):.2f}",
            "last_activity": _fmt_dt(r[7]) or "لا نشاط مسجل",
            "labels": labels_by_user.get(uid, []),
            "block": blocks.get(uid),
            "stopped": bool(blocks.get(uid)
                            and blocks[uid]["kind"] == "site"),
        })
    summary = {
        "count": int(totals[0] or 0) if totals else 0,
        "with_balance": int(totals[2] or 0) if totals else 0,
        "balance": _customer_balance_view(
            totals[1] if totals else 0, rates),
        "shown": len(customers),
    }
    return customers, summary


async def shop_settings_customers(request: Request):
    """Admin customers page: balances, orders, labels, block state."""
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=302)
    query = (request.query_params.get("q") or "").strip()[:80]
    sort = request.query_params.get("sort") or "recent"
    if sort not in _CUSTOMERS_SORTS:
        sort = "recent"
    only_balance = request.query_params.get("balance") == "1"
    async with Database().session() as session:
        ui = await _site_ui_ctx(session)
        rates = await get_currency_rates()
        customers, summary = await _customers_rows(
            session, rates, query=query, sort=sort,
            only_balance=only_balance)
    return templates.TemplateResponse(request, "shop/customers.html", {
        "title": "العملاء", "auth": _shop_auth(request),
        "customers": customers, "summary": summary,
        "q": query, "sort": sort, "only_balance": only_balance,
        "rates": {
            "usd_to_yer": str(rates.get("usd_to_yer") or 535),
            "sar_to_yer": str(rates.get("sar_to_yer") or 140),
        }, **ui})


async def _customer_name(session, uid, user=None):
    row = (await session.execute(text(
        "SELECT MAX(user_name) FROM site_support_messages "
        "WHERE user_id = :u AND sender = 'customer' "
        "AND user_name <> ''"), {"u": int(uid)})).first()
    name = (row[0] if row else "") or ""
    if name.strip():
        return name.strip()
    email = (getattr(user, "email", None) or "") if user else ""
    return email.split("@")[0] if email else str(uid)


async def shop_settings_customers_balance(request: Request):
    """POST admin-only balance edit: add / subtract / zero.

    Confirmed in the UI with before/after in the three currencies;
    re-validated here (reason required, expected balance must still
    match, never negative). The client_key claim row collapses a
    double tap or network retry to exactly one movement, and the
    movement itself goes through admin_balance_change, which locks
    the user row, refuses an overdraft and records the Operation.
    """
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    uid = _admin_uid(data)
    action = str(data.get("action") or "")
    reason = str(data.get("reason") or "").strip()[:200]
    client_key = _support_client_key(data.get("client_key"))
    if not uid or action not in ("add", "subtract", "zero"):
        return JSONResponse(
            {"ok": False, "error": "بيانات ناقصة."}, status_code=400)
    if not reason:
        return JSONResponse(
            {"ok": False, "error": "اكتب سبب التعديل أولاً."},
            status_code=400)
    if not client_key:
        return JSONResponse(
            {"ok": False, "error": "حدّث الصفحة وحاول مجدداً."},
            status_code=400)
    rates = await get_currency_rates()
    async with Database().session() as session:
        await _ensure_site_tables(session)
        user = await session.get(User, uid)
        if user is None:
            return JSONResponse(
                {"ok": False, "error": "العميل غير موجود."},
                status_code=404)
        current = Decimal(str(user.balance or 0)).quantize(
            Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
        # Idempotency first: a retry of an already-applied edit
        # succeeds quietly with the current balance, even though
        # its expected_balance is now stale.
        existing = (await session.execute(text(
            "SELECT user_id, delta_usd FROM site_admin_balance_ops "
            "WHERE client_key = :k"), {"k": client_key})).first()
        if existing is not None:
            if int(existing[0]) != uid:
                return JSONResponse(
                    {"ok": False,
                     "error": "حدّث الصفحة وحاول مجدداً."},
                    status_code=409)
            return JSONResponse({
                "ok": True, "duplicate": True,
                "balance": _customer_balance_view(current, rates)})
        try:
            expected = Decimal(str(data.get("expected_balance"))).quantize(
                Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, ValueError):
            expected = None
        if expected is None or expected != current:
            return JSONResponse({
                "ok": False,
                "error": "تغيّر رصيد العميل قبل التنفيذ — "
                         "حدّث الصفحة وراجع الرقم الجديد.",
                "balance": _customer_balance_view(current, rates)},
                status_code=409)
        delta, error = _customer_balance_delta(
            action, data.get("amount"), data.get("currency"),
            rates, current)
        if error:
            return JSONResponse({"ok": False, "error": error},
                                status_code=400)
        claim = (await session.execute(text(
            "INSERT INTO site_admin_balance_ops "
            "(client_key, user_id, delta_usd, reason) "
            "VALUES (:k, :u, :d, :r) "
            "ON CONFLICT (client_key) DO NOTHING RETURNING client_key"),
            {"k": client_key, "u": uid, "d": delta,
             "r": reason})).first()
        await session.commit()
        if claim is None:
            # A concurrent twin claimed it first; never apply twice.
            return JSONResponse({
                "ok": True, "duplicate": True,
                "balance": _customer_balance_view(current, rates)})
        name = await _customer_name(session, uid, user)
    ok, code = await admin_balance_change(uid, delta)
    if not ok:
        # Release the claim so the admin can fix and retry; nothing
        # was applied (admin_balance_change is atomic).
        try:
            async with Database().session() as session:
                await session.execute(text(
                    "DELETE FROM site_admin_balance_ops "
                    "WHERE client_key = :k"), {"k": client_key})
                await session.commit()
        except Exception:
            logger.exception("balance op claim release failed")
        errors = {
            "insufficient_funds":
                "لا يمكن إنقاص أكثر من رصيد العميل الحالي.",
            "user_not_found": "العميل غير موجود.",
        }
        return JSONResponse(
            {"ok": False,
             "error": errors.get(code, "تعذّر تعديل الرصيد — حاول مجدداً.")},
            status_code=409 if code == "insufficient_funds" else 400)
    async with Database().session() as session:
        user = await session.get(User, uid)
        new_balance = Decimal(str(
            (user.balance if user is not None else 0) or 0))
    before = _customer_balance_view(current, rates)
    after = _customer_balance_view(new_balance, rates)
    action_ar = {"add": "➕ إضافة رصيد لعميل من الإعدادات",
                 "subtract": "➖ إنقاص رصيد عميل من الإعدادات",
                 "zero": "🧹 تصفير رصيد عميل من الإعدادات"}[action]
    if action == "zero":
        amount_ar = "تصفير كامل"
    else:
        amount_ar = (f"{data.get('amount')} "
                     f"{str(data.get('currency') or '').upper()}")
    _monitor_send(
        uid, name, action_ar,
        target=(f"{amount_ar} (${delta:+.2f}) · السبب: {reason} · "
                f"قبل: {before['usd']} / {before['yer']} / "
                f"{before['sar']} · بعد: {after['usd']} / "
                f"{after['yer']} / {after['sar']}"))
    return JSONResponse({"ok": True, "duplicate": False,
                         "balance": after})



async def shop_settings_customers_movements(request: Request):
    """GET admin-only: every movement of one customer (v318).

    Operations (top-ups, refunds, admin edits), supplier orders
    and local orders merged newest first, so a balance question
    is answered from one list instead of guessing.
    """
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    try:
        uid = int(request.query_params.get("user_id") or 0)
    except (TypeError, ValueError):
        uid = 0
    if not uid:
        return JSONResponse(
            {"ok": False, "error": "عميل غير صالح."}, status_code=400)
    items = []
    async with Database().session() as session:
        user = await session.get(User, uid)
        if user is None:
            return JSONResponse(
                {"ok": False, "error": "العميل غير موجود."},
                status_code=404)
        rates = await get_currency_rates()
        balance = _customer_balance_view(user.balance, rates)
        name = await _customer_name(session, uid, user)
        rows = (await session.execute(text(
            "SELECT id, operation_value, operation_time "
            "FROM operations WHERE user_id = :u "
            "ORDER BY id DESC LIMIT 200"), {"u": uid})).all()
        for oid, value, when in rows:
            v = Decimal(str(value or 0))
            items.append({
                "when": when, "kind": "حركة رصيد",
                "title": ("إضافة للرصيد" if v > 0
                          else "خصم من الرصيد"),
                "amount": f"{v:+.2f}$", "status": ""})
        rows = (await session.execute(text(
            "SELECT o.id, o.status, o.quantity, o.created_at, "
            "p.name, o.response_data->>'total_usd', "
            "o.response_data->>'payment_method', "
            "o.response_data->>'refunded' "
            "FROM supplier_orders o "
            "LEFT JOIN supplier_products p ON p.id = o.product_id "
            "WHERE o.user_id = :u ORDER BY o.id DESC LIMIT 200"),
            {"u": uid})).all()
        for oid, status, qty, when, pname, total, method, refunded in rows:
            items.append({
                "when": when, "kind": "طلب مورد",
                "title": f"#{oid} {pname or ''} ×{qty or 1}",
                "amount": f"-{Decimal(str(total or 0)):.2f}$"
                          if total else "",
                "status": str(status or "")
                          + (" · رُدّ " + str(refunded) + "$"
                             if refunded else "")
                          + (f" · {method}" if method else "")})
        rows = (await session.execute(text(
            "SELECT o.id, o.status, o.quantity, o.created_at, "
            "o.total_price, s.name "
            "FROM local_subscription_orders o "
            "LEFT JOIN local_subscriptions s "
            "ON s.id = o.subscription_id "
            "WHERE o.user_id = :u ORDER BY o.id DESC LIMIT 200"),
            {"u": uid})).all()
        for oid, status, qty, when, total, sname in rows:
            items.append({
                "when": when, "kind": "طلب مميزة",
                "title": f"#{oid} {sname or ''} ×{qty or 1}",
                "amount": f"-{Decimal(str(total or 0)):.2f}$",
                "status": str(status or "")})
        rows = (await session.execute(text(
            "SELECT id, status, amount_requested, amount_received, "
            "created_at, admin_notes FROM top_up_requests "
            "WHERE user_id = :u ORDER BY id DESC LIMIT 200"),
            {"u": uid})).all()
        for oid, status, requested, received, when, notes in rows:
            amount = received if received is not None else requested
            items.append({
                "when": when, "kind": "طلب شحن",
                "title": f"شحن رصيد #{oid}",
                "amount": f"+{Decimal(str(amount or 0)):.2f}$",
                "status": str(status or "")
                          + (f" · {notes}" if notes else "")})
        rows = (await session.execute(text(
            "SELECT id, method, amount_usd, used_for, verified_at "
            "FROM verified_transactions WHERE user_id = :u "
            "ORDER BY id DESC LIMIT 200"), {"u": uid})).all()
        for oid, method, amount, used_for, when in rows:
            items.append({
                "when": when, "kind": "شحن تلقائي",
                "title": f"شحن {method or ''}",
                "amount": f"+{Decimal(str(amount or 0)):.2f}$",
                "status": str(used_for or "")})
    items.sort(key=lambda x: x["when"] or 0, reverse=True)
    out = [{
        "when": _fmt_dt(x["when"]) or "",
        "kind": x["kind"], "title": x["title"],
        "amount": x["amount"], "status": x["status"],
    } for x in items[:300]]
    return JSONResponse({
        "ok": True, "name": name, "user_id": uid,
        "balance": balance, "items": out})

async def shop_settings_customers_block(request: Request):
    """POST admin-only stop / unstop = the v207 site-wide block.

    Stopping never touches balance or paid orders; unstopping
    deletes the block row. Admin accounts can never be stopped
    from here, so the owner cannot lock himself out by mistake.
    """
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    uid = _admin_uid(data)
    action = str(data.get("action") or "")
    reason = str(data.get("reason") or "").strip()[:200] or "أخرى"
    if not uid or action not in ("stop", "unstop"):
        return JSONResponse(
            {"ok": False, "error": "بيانات ناقصة."}, status_code=400)
    try:
        if uid in _topup_admin_ids():
            return JSONResponse(
                {"ok": False,
                 "error": "لا يمكن إيقاف حساب مشرف من هنا."},
                status_code=400)
    except Exception:
        pass
    async with Database().session() as session:
        await _ensure_site_tables(session)
        user = await session.get(User, uid)
        if user is None:
            return JSONResponse(
                {"ok": False, "error": "العميل غير موجود."},
                status_code=404)
        name = await _customer_name(session, uid, user)
        if action == "stop":
            await session.execute(text(
                "INSERT INTO site_support_blocks "
                "(user_id, kind, reason, until) "
                "VALUES (:u, 'site', :r, NULL) "
                "ON CONFLICT (user_id) DO UPDATE SET "
                "kind = 'site', reason = EXCLUDED.reason, "
                "until = NULL, updated_at = now()"),
                {"u": uid, "r": reason})
            await session.execute(text(
                "DELETE FROM site_support_presence "
                "WHERE user_id = :u"), {"u": uid})
        else:
            await session.execute(text(
                "DELETE FROM site_support_blocks "
                "WHERE user_id = :u AND kind = 'site'"),
                {"u": uid})
        await session.commit()
    if action == "stop":
        _monitor_send(uid, name, "🚫 إيقاف العميل من الموقع كاملاً",
                      target=f"السبب: {reason} · الرصيد والطلبات "
                             "المدفوعة محفوظة")
    else:
        _monitor_send(uid, name, "✅ إلغاء إيقاف العميل من الموقع")
    return JSONResponse({"ok": True, "stopped": action == "stop"})


async def shop_settings_support_delete_conversation(request: Request):
    """POST admin-only: delete one support conversation for good.

    Deletes only that conversation's messages (with their images
    and reactions), its label links, presence and pin. The
    customer's account, balance, orders and block are never
    touched; if they write again a clean new conversation starts.
    Logged to the monitoring channel (nothing there is deleted)."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    uid = _admin_uid(data)
    if not uid:
        return JSONResponse({"ok": False}, status_code=400)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        row = (await session.execute(text(
            "SELECT COUNT(*), MAX(user_name) "
            "FROM site_support_messages WHERE user_id = :u"),
            {"u": uid})).first()
        count = int(row[0] or 0) if row else 0
        name = (row[1] if row else "") or str(uid)
        if not count:
            return JSONResponse({"ok": False}, status_code=404)
        await session.execute(text(
            "DELETE FROM site_support_messages WHERE user_id = :u"),
            {"u": uid})
        await session.execute(text(
            "DELETE FROM site_support_user_labels WHERE user_id = :u"),
            {"u": uid})
        await session.execute(text(
            "DELETE FROM site_support_presence WHERE user_id = :u"),
            {"u": uid})
        await session.execute(text(
            "DELETE FROM site_support_pins WHERE user_id = :u"),
            {"u": uid})
        await session.execute(text(
            "DELETE FROM site_support_notify_state "
            "WHERE user_id = :u"), {"u": uid})
        await session.commit()
    _monitor_send(uid, name, "🗑️ حذف محادثة الدعم",
                  target=f"عدد الرسائل المحذوفة: {count}")
    return JSONResponse({"ok": True, "deleted": count})


async def shop_support(request: Request):
    """Customer support chat inside the site (login required)."""
    auth = _shop_auth(request)
    if auth is None:
        return RedirectResponse("/shop/login", status_code=302)
    async with Database().session() as session:
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        ui = await _site_ui_ctx(session)
        block = await _support_block_row(session, auth["telegram_id"])
        presence = (_presence_offline() if block else
                    await _presence_row(
                        session, "admin", auth["telegram_id"],
                        await _support_last_activity(
                            session, auth["telegram_id"], "admin")))
        # No read marking here: a bare page load may be a hidden
        # background tab. The page JS acks delivered/read through
        # the messages + presence polls with its real visibility.
        if block is None:
            await _autoreply_maybe(session, auth["telegram_id"],
                                   auth.get("name") or "",
                                   event="poll")
        messages = await _support_rows(session, auth["telegram_id"])
    chat_blocked = bool(block and block["kind"] == "chat")
    return templates.TemplateResponse(request, "shop/support.html", {
        "title": "الدعم الفني", "auth": auth, "messages": messages,
        "admin_mode": False, "open_uid": None, "customer_name": "",
        "customer_ctx": None, "chat_blocked": chat_blocked, "block": None,
        "presence": presence,
        "labels": [], "user_label_ids": [], "pinned": False, **ui})


async def _customer_blocked_response(session, auth):
    """Generic refusal for a blocked customer (no reason/duration)."""
    block = await _support_block_row(session, auth["telegram_id"])
    if block is None:
        return None
    return JSONResponse({"ok": False, "error": _CHAT_BLOCK_MESSAGE},
                        status_code=403)


async def shop_support_send(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False, "error": "سجّل الدخول أولاً."},
                            status_code=401)
    try:
        data = await request.json()
    except Exception:
        data = {}
    body = str((data or {}).get("body") or "").strip()[:2000]
    if not body:
        return JSONResponse({"ok": False, "error": "اكتب رسالتك أولاً."},
                            status_code=400)
    client_key = _support_client_key((data or {}).get("client_key"))
    async with Database().session() as session:
        blocked = await _customer_blocked_response(session, auth)
        if blocked is not None:
            return blocked
        # A retry of an already-stored message succeeds quietly:
        # no second row, no second alert, no rate-limit charge.
        existing = await _support_existing_id(
            session, auth["telegram_id"], "customer", client_key)
        if existing:
            return JSONResponse({"ok": True, "duplicate": True,
                                 "id": existing})
        if not _support_rate_ok(int(auth["telegram_id"])):
            return _support_rate_response()
        _first_today = await _support_customer_today_count(
            session, auth["telegram_id"]) == 0
        msg_id, duplicate = await _support_insert_text(
            session, auth["telegram_id"], auth.get("name"),
            "customer", body, client_key)
        await _presence_clear_typing(session, "customer",
                                     auth["telegram_id"])
        await session.commit()
        if not duplicate:
            await _autoreply_maybe(
                session, auth["telegram_id"], auth.get("name") or "",
                event="message", first_today=_first_today)
    if not duplicate:
        _support_alert(auth, body[:300])
    return JSONResponse({"ok": True, "duplicate": duplicate,
                         "id": msg_id})


async def shop_support_messages(request: Request):
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False}, status_code=401)
    visible = request.query_params.get("visible") == "1"
    async with Database().session() as session:
        block = await _support_block_row(session, auth["telegram_id"])
        if block is None:
            await _support_mark_received(
                session, auth["telegram_id"], "customer",
                read=visible)
            await _autoreply_maybe(session, auth["telegram_id"],
                                   auth.get("name") or "",
                                   event="poll")
        messages = await _support_rows(session, auth["telegram_id"])
        presence = (_presence_offline() if block else
                    await _presence_row(
                        session, "admin", auth["telegram_id"],
                        await _support_last_activity(
                            session, auth["telegram_id"], "admin")))
    return JSONResponse({"ok": True, "messages": messages,
                         "chat_blocked": bool(block),
                         "presence": presence})


async def shop_settings_support(request: Request):
    """Admin inbox: standalone conversation list page (v207).

    Legacy ?u=<id> links (old support alerts) redirect to the
    standalone chat page for that customer.
    """
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=302)
    legacy_uid = _parse_support_uid(request.query_params.get("u"))
    if legacy_uid:
        return RedirectResponse(
            f"/shop/settings/support/chat/{legacy_uid}", status_code=302)
    async with Database().session() as session:
        ui = await _site_ui_ctx(session)
        await _support_mark_list_delivered(session)
        conversations = await _support_conversations(session)
        labels = await _support_labels(session)
        autoreplies = await _autoreplies(session)
    return templates.TemplateResponse(request, "shop/support_list.html", {
        "title": "محادثات الدعم", "auth": _shop_auth(request),
        "conversations": conversations, "labels": labels,
        "autoreplies": autoreplies, **ui})


async def shop_settings_support_chat(request: Request):
    """Admin standalone full-page chat with one customer (v207)."""
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=302)
    open_uid = _parse_support_uid(request.path_params.get("user_id"))
    if open_uid is None:
        return RedirectResponse("/shop/settings/support", status_code=302)
    async with Database().session() as session:
        ui = await _site_ui_ctx(session)
        # Read marking happens in the JS polls with real visibility,
        # never on a bare (possibly hidden-tab) page load.
        await _autoreply_maybe(session, open_uid, "", event="poll")
        messages = await _support_rows(session, open_uid)
        name_row = (await session.execute(text(
            "SELECT MAX(user_name) FROM site_support_messages "
            "WHERE user_id = :u"), {"u": open_uid})).first()
        labels = await _support_labels(session)
        user_label_ids = await _support_user_label_ids(session, open_uid)
        block = await _support_block_row(session, open_uid)
        pin_row = (await session.execute(text(
            "SELECT 1 FROM site_support_pins WHERE user_id = :u"),
            {"u": open_uid})).first()
        presence = (_presence_offline() if block else
                    await _presence_row(
                        session, "customer", open_uid,
                        await _support_last_activity(
                            session, open_uid, "customer")))
        customer_ctx = await _support_customer_context(
            session, open_uid, labels, user_label_ids)
    return templates.TemplateResponse(request, "shop/support.html", {
        "title": "محادثة الدعم", "auth": _shop_auth(request),
        "messages": messages, "admin_mode": True, "open_uid": open_uid,
        "customer_name": (name_row[0] if name_row else "") or str(open_uid),
        "chat_blocked": False, "block": block, "labels": labels,
        "user_label_ids": user_label_ids, "pinned": bool(pin_row),
        "presence": presence, "customer_ctx": customer_ctx, **ui})


async def shop_settings_support_reply(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        data = {}
    body = str((data or {}).get("body") or "").strip()[:2000]
    try:
        uid = int((data or {}).get("user_id") or 0)
    except (TypeError, ValueError):
        uid = 0
    if not body or not uid:
        return JSONResponse({"ok": False, "error": "بيانات ناقصة."},
                            status_code=400)
    client_key = _support_client_key((data or {}).get("client_key"))
    async with Database().session() as session:
        if await _support_block_row(session, uid) is not None:
            return JSONResponse(
                {"ok": False,
                 "error": "هذا العميل محظور، ألغِ الحظر أولاً."},
                status_code=409)
        msg_id, duplicate = await _support_insert_text(
            session, uid, "", "admin", body, client_key)
        await _presence_clear_typing(session, "admin", uid)
        await session.commit()
    if not duplicate:
        _support_notify_bg(uid, msg_id)
    return JSONResponse({"ok": True, "duplicate": duplicate,
                         "id": msg_id})


async def shop_settings_support_messages(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    uid = _parse_support_uid(request.query_params.get("u"))
    if uid is None:
        return JSONResponse({"ok": False}, status_code=400)
    visible = request.query_params.get("visible") == "1"
    async with Database().session() as session:
        block = await _support_block_row(session, uid)
        if block is None:
            await _support_mark_received(session, uid, "admin",
                                         read=visible)
            await _autoreply_maybe(session, uid, "", event="poll")
        messages = await _support_rows(session, uid)
        presence = (_presence_offline() if block else
                    await _presence_row(
                        session, "customer", uid,
                        await _support_last_activity(
                            session, uid, "customer")))
    return JSONResponse({"ok": True, "messages": messages,
                         "presence": presence})


async def _admin_json_body(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    return data or {}


def _admin_uid(data):
    try:
        return int((data or {}).get("user_id") or 0)
    except (TypeError, ValueError):
        return 0



async def shop_support_presence(request: Request):
    """v208 customer presence: POST heartbeat/typing, GET admin state.

    The customer only ever sees the admin presence scoped to their
    own conversation. Blocked customers write nothing and see
    nothing.
    """
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False}, status_code=401)
    uid = int(auth["telegram_id"])
    async with Database().session() as session:
        block = await _support_block_row(session, uid)
        if block is not None:
            return JSONResponse({"ok": True,
                                 "presence": _presence_offline(),
                                 "ticks": await _support_tick_map(
                                     session, uid, "customer")})
        if request.method == "POST":
            data = await _admin_json_body(request)
            typing = data.get("typing")
            await _presence_touch(
                session, "customer", uid,
                typing=bool(typing) if typing is not None else None,
                offline=bool(data.get("offline")))
            return JSONResponse({"ok": True})
        # The JS only polls presence while the chat is visible, and
        # says so explicitly: that is the honest read ack.
        if request.query_params.get("visible") == "1":
            await _support_mark_received(session, uid, "customer",
                                         read=True)
        presence = await _presence_row(
            session, "admin", uid,
            await _support_last_activity(session, uid, "admin"))
        ticks = await _support_tick_map(session, uid, "customer")
    return JSONResponse({"ok": True, "presence": presence,
                         "ticks": ticks})


async def shop_settings_support_presence(request: Request):
    """v208 admin presence for one chat: POST heartbeat/typing
    (scoped to that customer), GET that customer's state."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    if request.method == "POST":
        data = await _admin_json_body(request)
        uid = _parse_support_uid(data.get("user_id"))
    else:
        data = {}
        uid = _parse_support_uid(request.query_params.get("u"))
    if uid is None:
        return JSONResponse({"ok": False}, status_code=400)
    async with Database().session() as session:
        block = await _support_block_row(session, uid)
        if block is not None:
            return JSONResponse({"ok": True,
                                 "presence": _presence_offline(),
                                 "ticks": await _support_tick_map(
                                     session, uid, "admin")})
        if request.method == "POST":
            typing = data.get("typing")
            await _presence_touch(
                session, "admin", uid,
                typing=bool(typing) if typing is not None else None,
                offline=bool(data.get("offline")))
            return JSONResponse({"ok": True})
        if request.query_params.get("visible") == "1":
            await _support_mark_received(session, uid, "admin",
                                         read=True)
        presence = await _presence_row(
            session, "customer", uid,
            await _support_last_activity(session, uid, "customer"))
        ticks = await _support_tick_map(session, uid, "admin")
    return JSONResponse({"ok": True, "presence": presence,
                         "ticks": ticks})


async def shop_settings_support_presence_list(request: Request):
    """v208 lightweight presence map for the admin inbox poll.
    Blocked customers are always reported offline."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    # v209 audit fix: ?full=1 also returns the inbox rows so a new
    # customer / message / unread badge appears without a manual
    # refresh. The page asks for full only every ~12s (and on
    # becoming visible); the 4s poll stays presence+ticks only.
    full = request.query_params.get("full") == "1"
    async with Database().session() as session:
        # The inbox page received the list: delivered, never read.
        await _support_mark_list_delivered(session)
        pmap = await _presence_customer_map(
            session,
            await _support_last_customer_activity_map(session))
        ticks = await _support_last_tick_map(session)
        block_rows = (await session.execute(text(
            "SELECT user_id, kind, until FROM site_support_blocks"
        ))).all()
        conversations = (await _support_conversations(session)
                         if full else None)
        labels = await _support_labels(session) if full else None
    for uid, kind, until in block_rows:
        if _support_block_active(kind, until):
            pmap[int(uid)] = _presence_offline()
    payload = {"ok": True, "presence": {
        str(uid): state for uid, state in pmap.items()},
        "ticks": ticks}
    if full:
        payload["conversations"] = conversations
        payload["labels"] = labels
    return JSONResponse(payload)


async def shop_settings_support_block(request: Request):
    """Block a customer: chat-only (reason + duration) or site-wide."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    uid = _admin_uid(data)
    kind = str(data.get("kind") or "")
    reason = str(data.get("reason") or "أخرى").strip()[:60]
    duration = str(data.get("duration") or "forever")
    if not uid or kind not in ("chat", "site"):
        return JSONResponse({"ok": False, "error": "بيانات ناقصة."},
                            status_code=400)
    if reason not in _SUPPORT_BLOCK_REASONS:
        reason = "أخرى"
    if kind == "chat" and duration not in _SUPPORT_BLOCK_DURATIONS:
        duration = "forever"
    until = _support_block_until(duration) if kind == "chat" else None
    async with Database().session() as session:
        await _ensure_site_tables(session)
        name_row = (await session.execute(text(
            "SELECT MAX(user_name) FROM site_support_messages "
            "WHERE user_id = :u"), {"u": uid})).first()
        await session.execute(text(
            "INSERT INTO site_support_blocks "
            "(user_id, kind, reason, until) VALUES (:u, :k, :r, :until) "
            "ON CONFLICT (user_id) DO UPDATE SET kind = EXCLUDED.kind, "
            "reason = EXCLUDED.reason, until = EXCLUDED.until, "
            "updated_at = now()"),
            {"u": uid, "k": kind, "r": reason, "until": until})
        await session.execute(text(
            "DELETE FROM site_support_presence WHERE user_id = :u"),
            {"u": uid})
        await session.commit()
    name = (name_row[0] if name_row else "") or str(uid)
    kind_ar = "من الموقع كاملاً" if kind == "site" else "من محادثة الدعم"
    dur_ar = {"day": "يوم", "week": "أسبوع", "month": "شهر",
              "forever": "دائم"}.get(duration, "دائم")
    _monitor_send(uid, name, f"🚫 حظر العميل {kind_ar}",
                  target=f"السبب: {reason}"
                         + (f" · المدة: {dur_ar}" if kind == "chat" else ""))
    return JSONResponse({"ok": True, "kind": kind, "reason": reason,
                         "until": _fmt_dt(until) if until else ""})


async def shop_settings_support_unblock(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    uid = _admin_uid(data)
    if not uid:
        return JSONResponse({"ok": False}, status_code=400)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        name_row = (await session.execute(text(
            "SELECT MAX(user_name) FROM site_support_messages "
            "WHERE user_id = :u"), {"u": uid})).first()
        await session.execute(text(
            "DELETE FROM site_support_blocks WHERE user_id = :u"),
            {"u": uid})
        await session.commit()
    name = (name_row[0] if name_row else "") or str(uid)
    _monitor_send(uid, name, "✅ إلغاء حظر العميل")
    return JSONResponse({"ok": True})


async def shop_settings_support_pin(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    uid = _admin_uid(data)
    if not uid:
        return JSONResponse({"ok": False}, status_code=400)
    pinned = bool(data.get("pinned"))
    async with Database().session() as session:
        await _ensure_site_tables(session)
        if pinned:
            await session.execute(text(
                "INSERT INTO site_support_pins (user_id) VALUES (:u) "
                "ON CONFLICT (user_id) DO NOTHING"), {"u": uid})
        else:
            await session.execute(text(
                "DELETE FROM site_support_pins WHERE user_id = :u"),
                {"u": uid})
        await session.commit()
    return JSONResponse({"ok": True, "pinned": pinned})


async def shop_settings_support_label_create(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    clean = _support_label_clean(data.get("name"), data.get("icon"),
                                 data.get("color"))
    if clean is None:
        return JSONResponse(
            {"ok": False, "error": "اسم التصنيف أو أيقونته أو لونه غير صالح."},
            status_code=400)
    name, icon, color = clean
    async with Database().session() as session:
        await _ensure_site_tables(session)
        try:
            row = (await session.execute(text(
                "INSERT INTO site_support_labels (name, icon, color) "
                "VALUES (:n, :i, :c) RETURNING id"),
                {"n": name, "i": icon, "c": color})).first()
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return JSONResponse(
                {"ok": False, "error": "هذا التصنيف موجود أصلاً."},
                status_code=409)
        labels = await _support_labels(session)
    return JSONResponse({"ok": True, "label_id": row[0] if row else None,
                         "labels": labels})



async def shop_settings_support_label_edit(request: Request):
    """v208: edit a label name/icon/colour (admin only, same
    validation as create: allowlisted colours, never pink)."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    try:
        label_id = int(data.get("label_id") or 0)
    except (TypeError, ValueError):
        label_id = 0
    clean = _support_label_clean(data.get("name"), data.get("icon"),
                                 data.get("color"))
    if not label_id or clean is None:
        return JSONResponse(
            {"ok": False, "error": "اسم التصنيف أو أيقونته أو لونه غير صالح."},
            status_code=400)
    name, icon, color = clean
    async with Database().session() as session:
        await _ensure_site_tables(session)
        try:
            row = (await session.execute(text(
                "UPDATE site_support_labels "
                "SET name = :n, icon = :i, color = :c "
                "WHERE id = :l RETURNING id"),
                {"n": name, "i": icon, "c": color, "l": label_id})).first()
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return JSONResponse(
                {"ok": False, "error": "هذا التصنيف موجود أصلاً."},
                status_code=409)
        if row is None:
            return JSONResponse(
                {"ok": False, "error": "التصنيف غير موجود."},
                status_code=404)
        labels = await _support_labels(session)
    return JSONResponse({"ok": True, "label_id": label_id,
                         "labels": labels})


async def shop_settings_support_label_delete(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    try:
        label_id = int(data.get("label_id") or 0)
    except (TypeError, ValueError):
        label_id = 0
    if not label_id:
        return JSONResponse({"ok": False}, status_code=400)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        await session.execute(text(
            "DELETE FROM site_support_user_labels WHERE label_id = :l"),
            {"l": label_id})
        await session.execute(text(
            "DELETE FROM site_support_labels WHERE id = :l"),
            {"l": label_id})
        await session.commit()
        labels = await _support_labels(session)
    return JSONResponse({"ok": True, "labels": labels})


async def shop_settings_support_label_toggle(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    uid = _admin_uid(data)
    try:
        label_id = int(data.get("label_id") or 0)
    except (TypeError, ValueError):
        label_id = 0
    if not uid or not label_id:
        return JSONResponse({"ok": False}, status_code=400)
    on = bool(data.get("on"))
    async with Database().session() as session:
        await _ensure_site_tables(session)
        exists = (await session.execute(text(
            "SELECT 1 FROM site_support_labels WHERE id = :l"),
            {"l": label_id})).first()
        if exists is None:
            return JSONResponse({"ok": False}, status_code=404)
        if on:
            await session.execute(text(
                "INSERT INTO site_support_user_labels (user_id, label_id) "
                "VALUES (:u, :l) ON CONFLICT DO NOTHING"),
                {"u": uid, "l": label_id})
        else:
            await session.execute(text(
                "DELETE FROM site_support_user_labels "
                "WHERE user_id = :u AND label_id = :l"),
                {"u": uid, "l": label_id})
        await session.commit()
        user_label_ids = await _support_user_label_ids(session, uid)
    return JSONResponse({"ok": True, "user_label_ids": user_label_ids})


_SUPPORT_IMG_MAX = 5 * 1024 * 1024


def _support_image_mime(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


async def _read_upload_limited(upload, limit=_SUPPORT_IMG_MAX):
    """Read an upload in chunks, refusing as soon as it passes the
    limit, so an oversized file is never loaded whole into the
    512MB instance memory. Returns bytes, or None when too big."""
    size = getattr(upload, "size", None)
    if size is not None and size > limit:
        return None
    chunks, total = [], 0
    while True:
        chunk = await upload.read(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _support_upload_too_big(request):
    """Early refusal from Content-Length, before form parsing."""
    try:
        length = int(request.headers.get("content-length") or 0)
    except (TypeError, ValueError):
        return False
    return length > _SUPPORT_IMG_MAX + 65536


async def _support_store_image(session, user_id, user_name, sender,
                               body, data, client_key=""):
    """Returns (error, duplicate, msg_id)."""
    mime = _support_image_mime(data)
    if mime is None:
        return ("الصورة غير صالحة، أرسل PNG أو JPG أو GIF أو WebP.",
                False, None)
    if len(data) > _SUPPORT_IMG_MAX:
        return "الصورة أكبر من 5 ميغابايت.", False, None
    await _ensure_site_tables(session)
    row = (await session.execute(text(
        "INSERT INTO site_support_messages "
        "(user_id, user_name, sender, body, image, image_mime, "
        "is_delivered, client_key) "
        "VALUES (:u, :n, :s, :b, :img, :mime, 0, :k) "
        "ON CONFLICT (user_id, sender, client_key) "
        "WHERE client_key <> '' DO NOTHING RETURNING id"),
        {"u": int(user_id), "n": str(user_name or "")[:100],
         "s": sender, "b": body[:2000], "img": data, "mime": mime,
         "k": client_key})).first()
    await session.commit()
    if row:
        return None, False, row[0]
    existing = await _support_existing_id(session, user_id, sender,
                                          client_key)
    return None, True, existing


async def shop_support_send_image(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False, "error": "سجّل الدخول أولاً."},
                            status_code=401)
    if _support_upload_too_big(request):
        return JSONResponse(
            {"ok": False, "error": "الصورة أكبر من 5 ميغابايت."},
            status_code=413)
    form = await request.form()
    upload = form.get("image")
    body = str(form.get("body") or "").strip()
    client_key = _support_client_key(form.get("client_key"))
    if upload is None or not hasattr(upload, "read"):
        return JSONResponse({"ok": False, "error": "اختر صورة أولاً."},
                            status_code=400)
    async with Database().session() as session:
        blocked = await _customer_blocked_response(session, auth)
        if blocked is not None:
            return blocked
        existing = await _support_existing_id(
            session, auth["telegram_id"], "customer", client_key)
        if existing:
            return JSONResponse({"ok": True, "duplicate": True,
                                 "id": existing})
        if not _support_rate_ok(int(auth["telegram_id"])):
            return _support_rate_response()
        data = await _read_upload_limited(upload)
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "الصورة أكبر من 5 ميغابايت."},
                status_code=413)
        _first_today = await _support_customer_today_count(
            session, auth["telegram_id"]) == 0
        err, duplicate, msg_id = await _support_store_image(
            session, auth["telegram_id"], auth.get("name"),
            "customer", body, data, client_key)
        if not err and not duplicate:
            await _autoreply_maybe(
                session, auth["telegram_id"], auth.get("name") or "",
                event="message", first_today=_first_today)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    if not duplicate:
        _support_alert(auth, "🖼️ صورة مرفقة"
                       + (": " + body[:300] if body else ""))
    return JSONResponse({"ok": True, "duplicate": duplicate,
                         "id": msg_id})


async def shop_settings_support_reply_image(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    if _support_upload_too_big(request):
        return JSONResponse(
            {"ok": False, "error": "الصورة أكبر من 5 ميغابايت."},
            status_code=413)
    form = await request.form()
    upload = form.get("image")
    body = str(form.get("body") or "").strip()
    client_key = _support_client_key(form.get("client_key"))
    try:
        uid = int(form.get("user_id") or 0)
    except (TypeError, ValueError):
        uid = 0
    if not uid or upload is None or not hasattr(upload, "read"):
        return JSONResponse({"ok": False, "error": "بيانات ناقصة."},
                            status_code=400)
    async with Database().session() as session:
        if await _support_block_row(session, uid) is not None:
            return JSONResponse(
                {"ok": False,
                 "error": "هذا العميل محظور، ألغِ الحظر أولاً."},
                status_code=409)
        existing = await _support_existing_id(session, uid, "admin",
                                              client_key)
        if existing:
            return JSONResponse({"ok": True, "duplicate": True,
                                 "id": existing})
        # Same image rate limit as the customer side, keyed apart so
        # admin replies never eat the customer's allowance.
        if not _support_rate_ok("admin-img:%s" % uid):
            return _support_rate_response()
        data = await _read_upload_limited(upload)
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "الصورة أكبر من 5 ميغابايت."},
                status_code=413)
        err, duplicate, msg_id = await _support_store_image(
            session, uid, "", "admin", body, data, client_key)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)
    if not duplicate:
        _support_notify_bg(uid, msg_id)
    return JSONResponse({"ok": True, "duplicate": duplicate,
                         "id": msg_id})


async def shop_support_image(request: Request):
    """Serve a support image to its owner customer or the shop admin."""
    msg_id = request.path_params["msg_id"]
    async with Database().session() as session:
        await _ensure_site_tables(session)
        row = (await session.execute(text(
            "SELECT user_id, image, image_mime "
            "FROM site_support_messages WHERE id = :i"),
            {"i": int(msg_id)})).first()
    if row is None or row[1] is None:
        return Response("Not found", status_code=404)
    auth = _shop_auth(request)
    owner = auth is not None and int(auth["telegram_id"]) == int(row[0])
    if not owner and not await _is_shop_admin_async(request):
        return Response("Forbidden", status_code=403)
    return Response(bytes(row[1]),
                    media_type=row[2] or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})


def _support_alert(auth, text_body):
    """Alert a dedicated support channel (SUPPORT_ALERT_CHAT_ID env);
    falls back to the monitoring channel until it is configured."""
    chat_id = (os.environ.get("SUPPORT_ALERT_CHAT_ID")
               or "-1005757645093").strip()
    if not chat_id or _shop_bot is None:
        _monitor_site(auth, "💬 رسالة دعم جديدة في الموقع",
                      target=text_body)
        return
    name = str(auth.get("name") or auth["telegram_id"])
    text = (f"💬 رسالة دعم جديدة في الموقع\n"
            f"👤 {name} ({auth['telegram_id']})\n\n{text_body}\n\n"
            f"الرد: https://yemen-subscriptions-bot.onrender.com"
            f"/shop/settings/support/chat/{auth['telegram_id']}")

    async def _send():
        try:
            async with Database().session() as session:
                await _ensure_site_tables(session)
                _cfg = await _site_settings_dict(session)
                token = _cfg.get("support_alert_bot_token", "")
                admin_id = _cfg.get("support_alert_admin_id", "")
            if token and admin_id:
                from aiogram import Bot as _AiogramBot
                alert_bot = _AiogramBot(token=token)
                try:
                    await alert_bot.send_message(int(admin_id), text)
                finally:
                    await alert_bot.session.close()
                return
            await _shop_bot.send_message(chat_id, text)
        except Exception:
            logger.exception("support alert send failed")

    try:
        asyncio.get_running_loop().create_task(_send())
    except RuntimeError:
        pass



# --- v215: notify the customer when the admin really replies -------
# Three layers share one throttle: in-site badge/toast (base.html
# polls /shop/support/unread), a Telegram message via the shop bot
# (positive ids only) and Web Push to subscribed devices. Auto
# replies never notify: hooks sit only on real admin sends (text,
# product card/link, image). Blocked customers get nothing. A
# customer whose support page is open+visible (fresh presence)
# gets nothing either -- they already see the reply.
_SUPPORT_NOTIFY_COOLDOWN = 600  # seconds between external alerts
_SUPPORT_SITE_URL = "https://yemen-subscriptions-bot.onrender.com"


def _support_notify_decide(blocked, presence_fresh, unread_count,
                           last_age_sec):
    """Pure throttle decision -> (send, reason). unread_count counts
    unread real admin messages incl. the one just sent: 1 means a
    fresh batch (previous replies were read), so notify at once;
    a growing unread pile notifies at most once per cooldown."""
    if blocked:
        return False, "blocked"
    if presence_fresh:
        return False, "in-chat"
    if unread_count <= 1:
        return True, "new-batch"
    if last_age_sec is None or last_age_sec >= _SUPPORT_NOTIFY_COOLDOWN:
        return True, "cooldown-passed"
    return False, "throttled"


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64url_decode(value):
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + pad)


async def _vapid_keys(session):
    """(private_pem, public_b64url); generated once, stored in
    site_settings (never in code, never logged)."""
    rows = (await session.execute(text(
        "SELECT name, value FROM site_settings WHERE name IN "
        "('vapid_private_pem', 'vapid_public_b64')"))).all()
    have = {r[0]: r[1] for r in rows}
    if have.get("vapid_private_pem") and have.get("vapid_public_b64"):
        return have["vapid_private_pem"], have["vapid_public_b64"]
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    pub = key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    for name, value in (("vapid_private_pem", pem),
                        ("vapid_public_b64", _b64url(pub))):
        await session.execute(text(
            "INSERT INTO site_settings (name, value) "
            "VALUES (:n, :v) ON CONFLICT (name) DO NOTHING"),
            {"n": name, "v": value})
    await session.commit()
    rows = (await session.execute(text(
        "SELECT name, value FROM site_settings WHERE name IN "
        "('vapid_private_pem', 'vapid_public_b64')"))).all()
    have = {r[0]: r[1] for r in rows}
    return have["vapid_private_pem"], have["vapid_public_b64"]


def _vapid_jwt(private_pem, endpoint):
    """ES256 VAPID JWT for one push endpoint origin."""
    from urllib.parse import urlsplit
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils
    parts = urlsplit(endpoint)
    claims = {"aud": f"{parts.scheme}://{parts.netloc}",
              "exp": int(time.time()) + 12 * 3600,
              "sub": _SUPPORT_SITE_URL}
    head = _b64url(json.dumps(
        {"typ": "JWT", "alg": "ES256"},
        separators=(",", ":")).encode())
    body = _b64url(json.dumps(
        claims, separators=(",", ":")).encode())
    signing = f"{head}.{body}".encode()
    key = serialization.load_pem_private_key(
        private_pem.encode(), password=None)
    der = key.sign(signing, ec.ECDSA(hashes.SHA256()))
    r, s_ = utils.decode_dss_signature(der)
    raw = r.to_bytes(32, "big") + s_.to_bytes(32, "big")
    return f"{head}.{body}.{_b64url(raw)}"


def _webpush_encrypt(payload, p256dh_b64, auth_b64):
    """RFC 8291 aes128gcm single-record encryption, built on the
    already-pinned cryptography package (no new dependency)."""
    import secrets as _secrets
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    def hkdf(salt, ikm, info, length):
        return HKDF(algorithm=hashes.SHA256(), length=length,
                    salt=salt, info=info).derive(ikm)

    ua_pub = _b64url_decode(p256dh_b64)
    auth = _b64url_decode(auth_b64)
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    as_pub = ephemeral.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), ua_pub)
    shared = ephemeral.exchange(ec.ECDH(), ua_key)
    ikm = hkdf(auth, shared,
               b"WebPush: info\x00" + ua_pub + as_pub, 32)
    salt = _secrets.token_bytes(16)
    cek = hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + (4096).to_bytes(4, "big") + bytes([len(as_pub)]) \
        + as_pub
    return header + ciphertext


async def _support_push_send(session, uid):
    """Web Push to every subscribed device of the customer.
    Dead subscriptions (404/410) are pruned; failures never raise."""
    subs = (await session.execute(text(
        "SELECT id, endpoint, p256dh, auth "
        "FROM site_support_push_subs WHERE user_id = :u"),
        {"u": int(uid)})).all()
    if not subs:
        return
    private_pem, public_b64 = await _vapid_keys(session)
    payload = json.dumps(
        {"title": "منصة اليمن الإلكترونية",
         "body": "💬 رد عليك الدعم الفني — اضغط لفتح المحادثة",
         "url": "/shop/support"},
        ensure_ascii=False).encode()
    import aiohttp
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        for sub_id, endpoint, p256dh, auth in subs:
            try:
                body = _webpush_encrypt(payload, p256dh, auth)
                headers = {
                    "Authorization": "vapid t=%s, k=%s" % (
                        _vapid_jwt(private_pem, endpoint),
                        public_b64),
                    "Content-Encoding": "aes128gcm",
                    "Content-Type": "application/octet-stream",
                    "TTL": "86400", "Urgency": "normal",
                }
                async with http.post(endpoint, data=body,
                                     headers=headers) as resp:
                    if resp.status in (404, 410):
                        await session.execute(text(
                            "DELETE FROM site_support_push_subs "
                            "WHERE id = :i"), {"i": sub_id})
                        await session.commit()
            except Exception:
                logger.exception("support web push failed")


async def _support_notify_customer(uid, msg_id):
    """Telegram + Web Push alert for one real admin reply.
    Fire-and-forget: any failure is logged, never surfaced."""
    try:
        uid = int(uid)
        async with Database().session() as session:
            await _ensure_site_tables(session)
            if await _support_block_row(session, uid) is not None:
                return
            presence = (await session.execute(text(
                "SELECT EXTRACT(EPOCH FROM (now() - last_seen)) "
                "FROM site_support_presence "
                "WHERE actor = 'customer' AND user_id = :u"),
                {"u": uid})).first()
            presence_fresh = bool(
                presence and presence[0] is not None
                and float(presence[0]) <= 45)
            unread = (await session.execute(text(
                "SELECT COUNT(*) FROM site_support_messages "
                "WHERE user_id = :u AND sender = 'admin' "
                "AND is_read = 0 AND auto_kind = ''"),
                {"u": uid})).first()
            state = (await session.execute(text(
                "SELECT EXTRACT(EPOCH FROM "
                "(now() - last_notified_at)) "
                "FROM site_support_notify_state WHERE user_id = :u"),
                {"u": uid})).first()
            last_age = (float(state[0]) if state
                        and state[0] is not None else None)
            send, _reason = _support_notify_decide(
                False, presence_fresh, int(unread[0] or 0), last_age)
            if not send:
                return
            # Claim the slot before sending so concurrent replies
            # collapse into one alert.
            await session.execute(text(
                "INSERT INTO site_support_notify_state "
                "(user_id, last_notified_at, last_msg_id) "
                "VALUES (:u, now(), :m) "
                "ON CONFLICT (user_id) DO UPDATE SET "
                "last_notified_at = now(), "
                "last_msg_id = EXCLUDED.last_msg_id"),
                {"u": uid, "m": int(msg_id or 0)})
            await session.commit()
            if uid > 0 and _shop_bot is not None:
                try:
                    from aiogram.types import (
                        InlineKeyboardButton, InlineKeyboardMarkup)
                    keyboard = InlineKeyboardMarkup(
                        inline_keyboard=[[InlineKeyboardButton(
                            text="💬 فتح محادثة الدعم",
                            url=_SUPPORT_SITE_URL + "/shop/support")]])
                    await _shop_bot.send_message(
                        uid,
                        "💬 رد عليك الدعم الفني في منصة اليمن "
                        "الإلكترونية\nاضغط الزر لفتح المحادثة 👇",
                        reply_markup=keyboard)
                except Exception:
                    logger.exception(
                        "support telegram notify failed")
            await _support_push_send(session, uid)
    except Exception:
        logger.exception("support customer notify failed")


def _support_notify_bg(uid, msg_id):
    try:
        asyncio.get_running_loop().create_task(
            _support_notify_customer(uid, msg_id))
    except RuntimeError:
        pass


async def shop_support_unread(request: Request):
    """GET: unread real-admin reply count for the badge/toast.
    Guests and blocked customers always read zero."""
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": True, "unread": 0, "latest": 0})
    uid = int(auth["telegram_id"])
    async with Database().session() as session:
        await _ensure_site_tables(session)
        if await _support_block_row(session, uid) is not None:
            return JSONResponse(
                {"ok": True, "unread": 0, "latest": 0})
        row = (await session.execute(text(
            "SELECT COUNT(*), COALESCE(MAX(id), 0) "
            "FROM site_support_messages WHERE user_id = :u "
            "AND sender = 'admin' AND is_read = 0 "
            "AND auto_kind = ''"), {"u": uid})).first()
    return JSONResponse({"ok": True, "unread": int(row[0] or 0),
                         "latest": int(row[1] or 0)})


async def shop_support_push_key(request: Request):
    """GET: VAPID public key for the subscribe call (login only)."""
    if _shop_auth(request) is None:
        return JSONResponse({"ok": False}, status_code=401)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        _pem, public_b64 = await _vapid_keys(session)
    return JSONResponse({"ok": True, "key": public_b64})


async def shop_support_push_subscribe(request: Request):
    """POST: store/refresh this device's push subscription."""
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        data = {}
    endpoint = str((data or {}).get("endpoint") or "").strip()
    keys = (data or {}).get("keys") or {}
    p256dh = str(keys.get("p256dh") or "").strip()
    auth_key = str(keys.get("auth") or "").strip()
    try:
        valid = (endpoint.startswith("https://")
                 and len(endpoint) <= 1000
                 and len(_b64url_decode(p256dh)) == 65
                 and len(_b64url_decode(auth_key)) == 16)
    except Exception:
        valid = False
    if not valid:
        return JSONResponse({"ok": False}, status_code=400)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        await session.execute(text(
            "INSERT INTO site_support_push_subs "
            "(user_id, endpoint, p256dh, auth) "
            "VALUES (:u, :e, :p, :a) "
            "ON CONFLICT (endpoint) DO UPDATE SET "
            "user_id = EXCLUDED.user_id, "
            "p256dh = EXCLUDED.p256dh, auth = EXCLUDED.auth, "
            "last_seen = now()"),
            {"u": int(auth["telegram_id"]), "e": endpoint,
             "p": p256dh, "a": auth_key})
        await session.commit()
    return JSONResponse({"ok": True})


async def shop_support_push_unsubscribe(request: Request):
    """POST: drop this device's push subscription."""
    auth = _shop_auth(request)
    if auth is None:
        return JSONResponse({"ok": False}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        data = {}
    endpoint = str((data or {}).get("endpoint") or "").strip()[:1000]
    async with Database().session() as session:
        await _ensure_site_tables(session)
        await session.execute(text(
            "DELETE FROM site_support_push_subs "
            "WHERE endpoint = :e AND user_id = :u"),
            {"e": endpoint, "u": int(auth["telegram_id"])})
        await session.commit()
    return JSONResponse({"ok": True})


_SUPPORT_REACTIONS = frozenset(
    ["❤️", "👍", "😂", "😮", "😢", "🙏", "🔥", "✅"])


async def shop_support_react(request: Request):
    """React to a chat bubble (customer own chat, or admin any chat)."""
    _maint = await _maintenance_block(request)
    if _maint is not None and not await _is_shop_admin_async(request):
        return _maint
    try:
        data = await request.json()
    except Exception:
        data = {}
    emoji = str((data or {}).get("emoji") or "")
    try:
        msg_id = int((data or {}).get("msg_id") or 0)
    except (TypeError, ValueError):
        msg_id = 0
    if emoji and emoji not in _SUPPORT_REACTIONS:
        return JSONResponse({"ok": False}, status_code=400)
    if not msg_id:
        return JSONResponse({"ok": False}, status_code=400)
    auth = _shop_auth(request)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        row = (await session.execute(text(
            "SELECT user_id FROM site_support_messages WHERE id = :i"),
            {"i": msg_id})).first()
        if row is None:
            return JSONResponse({"ok": False}, status_code=404)
        owner = auth is not None and int(auth["telegram_id"]) == int(row[0])
        if not owner and not await _is_shop_admin_async(request):
            return JSONResponse({"ok": False}, status_code=403)
        if owner and not await _is_shop_admin_async(request):
            blocked = await _customer_blocked_response(session, auth)
            if blocked is not None:
                return blocked
        await session.execute(text(
            "UPDATE site_support_messages SET reaction = :e WHERE id = :i"),
            {"e": emoji, "i": msg_id})
        await session.commit()
    return JSONResponse({"ok": True, "reaction": emoji})



async def _visibility_tree(session):
    """Section/category tree with counts + override states (no products)."""
    from bot.misc.services.visibility import (
        CREATE_SQL, load_overrides, split_category)
    await session.execute(text(CREATE_SQL))
    await session.commit()
    overrides = await load_overrides(session)
    tree = []

    def node(key, label):
        return {"key": key, "label": label,
                "enabled": overrides.get(key, True),
                "total": 0, "visible": 0, "children": {}}

    sups = (await session.execute(text(
        "SELECT id, name FROM suppliers ORDER BY id"))).all()
    rows = (await session.execute(text(
        "SELECT supplier_id, category, count(*), "
        "count(*) FILTER (WHERE is_visible) FROM supplier_products "
        "GROUP BY supplier_id, category"))).all()
    by_sup = {}
    for sid, sname in sups:
        by_sup[sid] = node(f"sup:{sid}", sname or f"مورد {sid}")
    for sid, category, total, visible in rows:
        root = by_sup.get(sid)
        if root is None:
            root = by_sup[sid] = node(f"sup:{sid}", f"مورد {sid}")
        section, sub = split_category(category)
        sec = root["children"].setdefault(
            section, node(f"sup:{sid}|{section}", section))
        for nd in (root, sec):
            nd["total"] += total or 0
            nd["visible"] += visible or 0
        if sub:
            cat = sec["children"].setdefault(
                sub, node(f"sup:{sid}|{section}|{sub}", sub))
            cat["total"] += total or 0
            cat["visible"] += visible or 0
    tree.extend(by_sup[sid] for sid in sorted(by_sup))

    local = node("local", "الاشتراكات المحلية (المميزة)")
    try:
        lrows = (await session.execute(text(
            "SELECT category, count(*), "
            "count(*) FILTER (WHERE is_active) FROM local_subscriptions "
            "GROUP BY category"))).all()
    except Exception:
        await session.rollback()
        lrows = []
    for category, total, visible in lrows:
        cat_name = str(category or "").strip() or "بدون قسم"
        cat = local["children"].setdefault(
            cat_name, node(f"local|{cat_name}", cat_name))
        for nd in (local, cat):
            nd["total"] += total or 0
            nd["visible"] += visible or 0
    tree.insert(0, local)

    def clean(nd):
        nd = dict(nd)
        nd["children"] = [clean(c) for c in nd["children"].values()]
        return nd

    return [clean(n) for n in tree if n["total"]]


async def _visibility_apply(session, overrides, node_key):
    """Recompute is_visible/is_active for the toggled subtree at once."""
    from bot.misc.services.visibility import (
        effective_visible, local_node_keys, supplier_node_keys)
    changed = 0
    if node_key.startswith("prod:") or node_key.startswith("sup:"):
        if node_key.startswith("prod:"):
            where, params = "id = :pid", {"pid": int(node_key[5:])}
        else:
            sid = int(node_key.split("|")[0][4:])
            where, params = "supplier_id = :sid", {"sid": sid}
        rows = (await session.execute(text(
            "SELECT id, supplier_id, name, category, is_available, "
            "is_visible, show_in_local, is_blocked "
            f"FROM supplier_products WHERE {where}"),
            params)).all()
        # v243: hidden-supplier / blocked products stay invisible
        # whatever the visibility toggles say (featured-moved exempt).
        try:
            from bot.misc.services.blocklist import hidden_supplier_ids
            _hidden_ids = await hidden_supplier_ids(session)
        except Exception:
            _hidden_ids = set()
        for pid, sid, name, category, avail, vis, in_local, blk in rows:
            keys = supplier_node_keys(sid, category)
            if not node_key.startswith("prod:") and node_key not in keys:
                continue
            eff = effective_visible(overrides, keys, f"prod:{pid}",
                                    name, category, bool(avail))
            if blk or (sid in _hidden_ids and not in_local):
                eff = False
            if bool(vis) != eff:
                await session.execute(text(
                    "UPDATE supplier_products SET is_visible = :v "
                    "WHERE id = :pid"), {"v": eff, "pid": pid})
                changed += 1
    if node_key.startswith("lprod:") or node_key.startswith("local"):
        if node_key.startswith("lprod:"):
            where, params = "id = :pid", {"pid": int(node_key[6:])}
        else:
            where, params = "1=1", {}
        try:
            rows = (await session.execute(text(
                "SELECT id, name, category, is_active "
                f"FROM local_subscriptions WHERE {where}"), params)).all()
        except Exception:
            await session.rollback()
            rows = []
        for pid, name, category, active in rows:
            keys = local_node_keys(category)
            if not node_key.startswith("lprod:") and node_key not in keys:
                continue
            eff = effective_visible(overrides, keys, f"lprod:{pid}",
                                    name, category, True)
            if bool(active) != eff:
                await session.execute(text(
                    "UPDATE local_subscriptions SET is_active = :v "
                    "WHERE id = :pid"), {"v": eff, "pid": pid})
                changed += 1
    await session.commit()
    return changed


async def shop_settings_transfer(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    message = ""
    async with Database().session() as session:
        try:
            await session.execute(text(
                "CREATE TABLE IF NOT EXISTS supplier_categories "
                "(id SERIAL PRIMARY KEY, supplier_id INTEGER NOT NULL, "
                "parent_path TEXT NOT NULL DEFAULT '', "
                "name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "UNIQUE(supplier_id, parent_path, name))"))
            await session.execute(text(
                "ALTER TABLE supplier_products ADD COLUMN IF NOT EXISTS "
                "display_supplier_id INTEGER"))
            num_id = (await session.execute(text(
                "SELECT id FROM suppliers WHERE api_url='local://numbers' "
                "ORDER BY id LIMIT 1"))).scalar()
            if num_id:
                rows = (await session.execute(text(
                    "SELECT name, COALESCE(parent,'') FROM local_categories "
                    "WHERE is_active = TRUE"))).all()
                parent_of = {n: (par or "").strip() for n, par in rows}
                root = "أرقام تفعيل لجميع التطبيقات"
                for name in parent_of:
                    chain, cur, seen = [], name, set()
                    while cur and cur not in seen:
                        seen.add(cur); chain.append(cur)
                        cur = parent_of.get(cur, "")
                    chain = list(reversed(chain))
                    if root in chain:
                        rel = chain[chain.index(root) + 1:]
                        if rel:
                            await session.execute(text(
                                "INSERT INTO supplier_categories"
                                "(supplier_id,parent_path,name) "
                                "VALUES(:s,:p,:n) ON CONFLICT DO NOTHING"),
                                {"s": num_id,
                                 "p": "/".join(rel[:-1]), "n": rel[-1]})
                await session.execute(text(
                    "UPDATE supplier_products SET display_supplier_id=:s "
                    "WHERE show_in_local = TRUE AND category IN "
                    "(SELECT name FROM local_categories WHERE parent=:root "
                    "OR parent IN (SELECT name FROM local_categories "
                    "WHERE parent=:root))"),
                    {"s": num_id, "root": root})
                await session.execute(text(
                    "INSERT INTO local_categories"
                    "(name,parent,icon,sort_order,is_active) "
                    "SELECT sc.name, sc.parent_path, '📁', 0, TRUE "
                    "FROM supplier_categories sc "
                    "WHERE sc.parent_path <> '' AND NOT EXISTS "
                    "(SELECT 1 FROM local_categories lc "
                    "WHERE lc.name=sc.name "
                    "AND COALESCE(lc.parent,'')=sc.parent_path)"))
                await session.commit()
        except Exception:
            await session.rollback()
        suppliers = [{"id": r[0], "name": r[1]} for r in (
            await session.execute(text(
                "SELECT id, COALESCE(display_name, name) "
                "FROM suppliers ORDER BY sort_order, id"))).all()]
        categories = [r[0] for r in (await session.execute(text(
            "SELECT DISTINCT category FROM supplier_products "
            "WHERE category <> '' ORDER BY category"))).all()]
        if request.method == "POST":
            form = await request.form()
            action = str(form.get("action") or "")
            from_sup = int(form.get("from_supplier") or 0)
            to_sup = int(form.get("to_supplier") or 0)
            from_cat = str(form.get("from_category") or "")
            to_cat = str(form.get("to_category") or "")
            _leaf = from_cat.rsplit("/", 1)[-1].strip() if from_cat else ""
            _country = _leaf.rsplit(" ", 1)[-1] if _leaf else ""
            _app = ""
            for _seg in from_cat.split("/"):
                for _tok in _seg.split():
                    if _tok.isascii() and _tok.isalpha() and len(_tok) > 2:
                        _app = _tok
            _norm = lambda v: re.sub(r"\s*/\s*", " / ", (v or "").strip()).strip(" /")
            _from_n = _norm(from_cat)
            _to_n = _norm(to_cat)
            _leaf_full = _from_n.rsplit(" / ", 1)[-1] if _from_n else ""
            _new_path = ((_to_n + " / " + _leaf_full) if _to_n and _leaf_full else (_leaf_full or _to_n))
            _match = ("regexp_replace(category, '\\s*/\\s*', ' / ', 'g') = :c "
                      "OR regexp_replace(category, '\\s*/\\s*', ' / ', 'g') LIKE :like")
            if action == "preview":
                count = (await session.execute(text(
                    "SELECT count(*) FROM supplier_products WHERE " + _match),
                    {"c": _from_n, "like": _from_n + " / %"})).scalar() if _from_n else 0
                message = (f"المعاينة: سيُنقل {count} منتجاً من «{_from_n}» "
                           f"إلى «{_new_path}»."
                           + (" لم يُعثر على منتجات بهذه الفئة بالضبط." if not count else ""))
            elif action == "transfer" and to_sup and _from_n:
                await session.execute(text(
                    "ALTER TABLE supplier_products ADD COLUMN IF NOT EXISTS "
                    "display_supplier_id INTEGER"))
                to_api = (await session.execute(text(
                    "SELECT COALESCE(api_url,'') FROM suppliers WHERE id=:t"),
                    {"t": to_sup})).scalar() or ""
                res = await session.execute(text(
                    "UPDATE supplier_products SET display_supplier_id=:t, "
                    "show_in_local=:local, category=:np || substring("
                    "regexp_replace(category, '\\s*/\\s*', ' / ', 'g') "
                    "from CAST(:pos AS INTEGER)) WHERE " + _match),
                    {"t": to_sup, "np": _new_path, "pos": len(_from_n) + 1,
                     "local": to_api.startswith("local://"),
                     "c": _from_n, "like": _from_n + " / %"})
                moved = res.rowcount or 0
                if moved and _leaf_full:
                    await session.execute(text(
                        "DELETE FROM local_categories WHERE name=:n "
                        "AND COALESCE(parent,'')<>:p"),
                        {"n": _leaf_full, "p": _to_n})
                    await session.execute(text(
                        "INSERT INTO local_categories"
                        "(name,parent,icon,sort_order,is_active) "
                        "SELECT :n,:p,'📁',0,TRUE WHERE NOT EXISTS "
                        "(SELECT 1 FROM local_categories "
                        "WHERE name=:n AND COALESCE(parent,'')=:p)"),
                        {"n": _leaf_full, "p": _to_n})
                await session.commit()
                message = (f"تم نقل {moved} منتجاً ✅ إلى «{_new_path}»"
                           if moved else
                           f"لم يُنقل شيء: لا منتجات بفئة «{_from_n}» بالضبط.")
            elif action == "add_category":
                sup_id = int(form.get("cat_supplier") or 0)
                parent_path = str(form.get("cat_parent") or "").strip()
                cat_name = str(form.get("cat_name") or "").strip().strip("/")
                cat_desc = str(form.get("cat_desc") or "").strip()
                if not sup_id or not cat_name:
                    message = "اختر المورد واكتب اسم الفئة."
                else:
                    await session.execute(text(
                        "CREATE TABLE IF NOT EXISTS supplier_categories "
                        "(id SERIAL PRIMARY KEY, supplier_id INTEGER NOT NULL, "
                        "parent_path TEXT NOT NULL DEFAULT '', "
                        "name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                        "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                        "UNIQUE(supplier_id, parent_path, name))"))
                    dup = (await session.execute(text(
                        "SELECT id FROM supplier_categories WHERE supplier_id=:s "
                        "AND parent_path=:p AND name=:n"),
                        {"s": sup_id, "p": parent_path, "n": cat_name})).first()
                    full = (parent_path + "/" + cat_name) if parent_path else cat_name
                    prod_dup = (await session.execute(text(
                        "SELECT id FROM supplier_products WHERE supplier_id=:s "
                        "AND category=:c LIMIT 1"),
                        {"s": sup_id, "c": full})).first()
                    if dup or prod_dup:
                        message = "هذه الفئة موجودة أصلاً في هذا المكان."
                    else:
                        await session.execute(text(
                            "INSERT INTO supplier_categories"
                            "(supplier_id,parent_path,name,description) "
                            "VALUES(:s,:p,:n,:d)"),
                            {"s": sup_id, "p": parent_path,
                             "n": cat_name, "d": cat_desc})
                        try:
                            await session.execute(text(
                                "UPDATE local_categories SET description=:d "
                                "WHERE name=:n"), {"d": cat_desc, "n": cat_name})
                        except Exception:
                            await session.rollback()
                        await session.commit()
                        message = f"أُضيفت الفئة ✅ {full}"

            elif action in ("rename_category", "delete_category",
                            "unblock_category"):
                sup_id = int(form.get("edit_supplier") or 0)
                path = str(form.get("edit_path") or "").strip().strip("/")
                await session.execute(text(
                    "CREATE TABLE IF NOT EXISTS blocked_categories "
                    "(id SERIAL PRIMARY KEY, supplier_id INTEGER NOT NULL, "
                    "path TEXT NOT NULL, "
                    "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                    "UNIQUE(supplier_id, path))"))
                await session.execute(text(
                    "CREATE TABLE IF NOT EXISTS supplier_categories "
                    "(id SERIAL PRIMARY KEY, supplier_id INTEGER NOT NULL, "
                    "parent_path TEXT NOT NULL DEFAULT '', "
                    "name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', "
                    "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                    "UNIQUE(supplier_id, parent_path, name))"))
                if action == "unblock_category":
                    await session.execute(text(
                        "DELETE FROM blocked_categories "
                        "WHERE supplier_id=:s AND path=:p"),
                        {"s": sup_id, "p": path})
                    await session.commit()
                    message = "أُلغي منع الجلب ✅ ستعود الفئة في المزامنة التالية."
                elif not sup_id or not path:
                    message = "اختر المورد والفئة أولاً."
                elif action == "rename_category":
                    new_name = str(form.get("new_name") or "").strip().strip("/")
                    if not new_name:
                        message = "اكتب الاسم الجديد."
                    else:
                        parent = path.rsplit("/", 1)[0] if "/" in path else ""
                        new_path = (parent + "/" + new_name) if parent else new_name
                        await session.execute(text(
                            "UPDATE supplier_products SET category = "
                            ":np || substring(category from :olen) "
                            "WHERE supplier_id=:s AND (category=:p "
                            "OR category LIKE :like)"),
                            {"np": new_path, "olen": len(path) + 1,
                             "s": sup_id, "p": path, "like": path + "/%"})
                        await session.execute(text(
                            "UPDATE supplier_categories SET name=:n "
                            "WHERE supplier_id=:s AND parent_path=:par "
                            "AND name=:old"),
                            {"n": new_name, "s": sup_id, "par": parent,
                             "old": path.rsplit("/", 1)[-1]})
                        await session.execute(text(
                            "UPDATE supplier_categories SET parent_path = "
                            ":np || substring(parent_path from :olen) "
                            "WHERE supplier_id=:s AND (parent_path=:p "
                            "OR parent_path LIKE :like)"),
                            {"np": new_path, "olen": len(path) + 1,
                             "s": sup_id, "p": path, "like": path + "/%"})
                        await session.commit()
                        message = f"غُيّر اسم الفئة ✅ {new_path}"
                else:
                    count = (await session.execute(text(
                        "SELECT count(*) FROM supplier_products "
                        "WHERE supplier_id=:s AND (category=:p "
                        "OR category LIKE :like)"),
                        {"s": sup_id, "p": path,
                         "like": path + "/%"})).scalar()
                    await session.execute(text(
                        "DELETE FROM supplier_products "
                        "WHERE supplier_id=:s AND (category=:p "
                        "OR category LIKE :like)"),
                        {"s": sup_id, "p": path, "like": path + "/%"})
                    await session.execute(text(
                        "DELETE FROM supplier_categories "
                        "WHERE supplier_id=:s AND ((parent_path=:par "
                        "AND name=:old) OR parent_path=:p "
                        "OR parent_path LIKE :like)"),
                        {"s": sup_id,
                         "par": path.rsplit("/", 1)[0] if "/" in path else "",
                         "old": path.rsplit("/", 1)[-1],
                         "p": path, "like": path + "/%"})
                    if form.get("block_sync"):
                        await session.execute(text(
                            "INSERT INTO blocked_categories(supplier_id,path) "
                            "VALUES(:s,:p) ON CONFLICT DO NOTHING"),
                            {"s": sup_id, "p": path})
                    await session.commit()
                    message = (f"حُذفت الفئة و{count} منتجاً ✅"
                               + (" ولن تُجلب في المزامنة." if form.get("block_sync")
                                  else " وستعود في المزامنة التالية."))
            elif action == "return":
                message = "الإعادة تتم من نفس الصفحة باختيار المورد والفئة."
    blocked = []
    try:
        async with Database().session() as session:
            blocked = [{"supplier_id": r[0], "path": r[1],
                        "supplier_name": next((x["name"] for x in suppliers
                                               if x["id"] == r[0]), "")}
                       for r in (await session.execute(text(
                           "SELECT supplier_id, path FROM blocked_categories "
                           "ORDER BY supplier_id, path"))).all()]
    except Exception:
        blocked = []
    return templates.TemplateResponse(request, "shop/transfer.html", {
        "auth": _shop_auth(request), "suppliers": suppliers,
        "categories": categories, "message": message,
        "blocked": blocked})


async def shop_settings_transfer_data(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=403)
    supplier = int(request.query_params.get("supplier") or 0)
    category = request.query_params.get("category") or ""
    _all = request.query_params.get("all") == "1"
    async with Database().session() as session:
        await session.execute(text(
            "ALTER TABLE supplier_products ADD COLUMN IF NOT EXISTS "
            "display_supplier_id INTEGER"))
        _counts = {r[0]: int(r[1]) for r in (await session.execute(text(
            "SELECT category, count(*) FROM supplier_products "
            "WHERE COALESCE(display_supplier_id, supplier_id) = :s "
            "AND category <> '' " + ("" if _all else "AND is_visible AND is_available AND (stock > 0 OR is_unlimited) ") + "GROUP BY category"),
            {"s": supplier})).all()}
        categories = [r[0] for r in (await session.execute(text(
            "SELECT DISTINCT category FROM supplier_products "
            "WHERE COALESCE(display_supplier_id, supplier_id) = :s "
            "AND category <> '' " + ("" if _all else "AND is_visible AND is_available AND (stock > 0 OR is_unlimited) ") + "ORDER BY category"),
            {"s": supplier})).all()]
        products = [{"id": r[0], "name": r[1]} for r in (
            await session.execute(text(
                "SELECT id, name FROM supplier_products "
                "WHERE COALESCE(display_supplier_id, supplier_id) = :s "
                "AND category = :c AND is_visible AND is_available "
                "AND (stock > 0 OR is_unlimited) "
                "ORDER BY name LIMIT 500"),
                {"s": supplier, "c": category})).all()] \
            if category else []
    paths = set(categories)
    if False:
        pass
    try:
        async with Database().session() as session2:
            for pp, nn in (await session2.execute(text(
                    "SELECT parent_path, name FROM supplier_categories "
                    "WHERE supplier_id = :s"), {"s": supplier})).all():
                _full = (pp + "/" + nn) if pp else nn
                if any(c == _full or c.startswith(_full + " /") or c.startswith(_full + "/") for c in categories):
                    paths.add(_full)
    except Exception:
        pass
    _norm = set(paths)
    for _p in list(paths):
        if "/" in _p:
            _rest = _p.split("/", 1)[1]
            if _rest in paths:
                _norm.discard(_p)
    paths = _norm
    return JSONResponse({"ok": True, "categories": sorted(paths),
                         "paths": sorted(paths), "counts": _counts,
                         "products": products})


async def shop_settings_visibility(request: Request):
    """«التحكم بالظهور»: section/category/product on-off switches."""
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    return templates.TemplateResponse(request, "shop/visibility.html", {
        "auth": _shop_auth(request)})


async def shop_settings_visibility_tree(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=403)
    async with Database().session() as session:
        tree = await _visibility_tree(session)
        try:
            last = (await session.execute(text(
                "SELECT max(updated_at) FROM visibility_overrides"))).scalar()
        except Exception:
            await session.rollback(); last = None
    return JSONResponse({"ok": True, "tree": tree,
                         "last_change": last.isoformat() if last else None})


async def shop_settings_visibility_products(request: Request):
    """Lazy product list for one node, or name search (capped)."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=403)
    from bot.misc.services.visibility import (
        load_overrides, local_node_keys, split_category,
        supplier_node_keys)
    node_key = request.query_params.get("node") or ""
    q = (request.query_params.get("q") or "").strip()
    limit = 100
    out = []
    async with Database().session() as session:
        overrides = await load_overrides(session)
        if (q and not node_key.startswith("local")) or node_key.startswith("sup:"):
            where, params = "1=1", {}
            if node_key.startswith("sup:"):
                where = "supplier_id = :sid"
                params["sid"] = int(node_key.split("|")[0][4:])
            if q:
                where += " AND name ILIKE :q"
                params["q"] = f"%{q}%"
            rows = (await session.execute(text(
                "SELECT id, supplier_id, name, category, is_visible, "
                "is_available, selling_price, stock, "
                "(created_at > now() - interval '24 hours') AS is_new "
                "FROM supplier_products "
                f"WHERE {where} ORDER BY is_visible DESC, name "
                f"LIMIT {limit * 4}"), params)).all()
            _vis_rows = await _s8_overlay_products([
                SimpleNamespace(
                    id=r[0], supplier_id=r[1], name=r[2], category=r[3],
                    is_visible=r[4], is_available=r[5],
                    selling_price=r[6], stock=r[7], is_new=r[8])
                for r in rows], session)
            for _vr in _vis_rows:
                pid, sid, name, category = (
                    _vr.id, _vr.supplier_id, _vr.name, _vr.category)
                vis, avail = _vr.is_visible, _vr.is_available
                price, stock, is_new = (
                    _vr.selling_price, _vr.stock, _vr.is_new)
                keys = supplier_node_keys(sid, category)
                if node_key and not q and node_key not in keys:
                    continue
                section, sub = split_category(category)
                out.append({
                    "key": f"prod:{pid}", "name": name or "",
                    "path": " / ".join(x for x in (section, sub) if x),
                    "visible": bool(vis), "available": bool(avail),
                    "price": float(price or 0), "stock": int(stock or 0),
                    "is_new": bool(is_new),
                    "enabled": overrides.get(f"prod:{pid}", True),
                    "blocked": any(overrides.get(k) is False
                                   for k in keys)})
                if len(out) >= limit:
                    break
        if (q and not node_key.startswith("sup:")) or node_key.startswith("local"):
            where, params = "1=1", {}
            if q:
                where += " AND name ILIKE :q"
                params["q"] = f"%{q}%"
            try:
                rows = (await session.execute(text(
                    "SELECT id, name, category, is_active, price "
                    f"FROM local_subscriptions WHERE {where} "
                    f"ORDER BY is_active DESC, name LIMIT {limit}"),
                    params)).all()
            except Exception:
                await session.rollback()
                rows = []
            for pid, name, category, active, price in rows:
                keys = local_node_keys(category)
                if node_key and not q and node_key not in keys:
                    continue
                out.append({
                    "key": f"lprod:{pid}", "name": name or "",
                    "path": str(category or ""),
                    "visible": bool(active), "available": True,
                    "price": float(price or 0), "stock": 999999,
                    "is_new": False,
                    "enabled": overrides.get(f"lprod:{pid}", True),
                    "blocked": any(overrides.get(k) is False
                                   for k in keys)})
                if len(out) >= limit:
                    break
    return JSONResponse({"ok": True, "products": out})



async def shop_settings_visibility_bulk(request: Request):
    """Set every product override under a node on/off at once."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=403)
    from bot.misc.services.visibility import (
        CREATE_SQL, load_overrides, local_node_keys, supplier_node_keys)
    try:
        data = await request.json()
    except Exception:
        data = {}
    node_key = str(data.get("node") or "")
    enabled = bool(data.get("enabled"))
    if not node_key:
        return JSONResponse({"ok": False}, status_code=400)
    async with Database().session() as session:
        await session.execute(text(CREATE_SQL))
        keys = []
        if node_key.startswith("sup:"):
            sid = int(node_key.split("|")[0][4:])
            rows = (await session.execute(text(
                "SELECT id, category FROM supplier_products "
                "WHERE supplier_id = :sid"), {"sid": sid})).all()
            keys = [f"prod:{pid}" for pid, cat in rows
                    if node_key in supplier_node_keys(sid, cat)]
        elif node_key.startswith("local"):
            rows = (await session.execute(text(
                "SELECT id, category FROM local_subscriptions"))).all()
            keys = [f"lprod:{pid}" for pid, cat in rows
                    if node_key in local_node_keys(cat)]
        for k in keys:
            await session.execute(text(
                "INSERT INTO visibility_overrides (node_key, enabled) "
                "VALUES (:k, :e) ON CONFLICT (node_key) "
                "DO UPDATE SET enabled = EXCLUDED.enabled, "
                "updated_at = now()"), {"k": k, "e": enabled})
        await session.commit()
        overrides = await load_overrides(session)
        changed = await _visibility_apply(session, overrides, node_key)
    return JSONResponse({"ok": True, "changed": changed,
                         "products": len(keys)})


async def shop_settings_visibility_toggle(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=403)
    from bot.misc.services.visibility import CREATE_SQL, load_overrides
    try:
        data = await request.json()
    except Exception:
        data = {}
    node_key = str(data.get("key") or "").strip()
    enabled = bool(data.get("enabled"))
    if not node_key or len(node_key) > 300 or not (
            node_key.startswith(("sup:", "prod:", "local", "lprod:"))):
        return JSONResponse({"ok": False, "error": "bad key"},
                            status_code=400)
    async with Database().session() as session:
        await session.execute(text(CREATE_SQL))
        await session.execute(text(
            "INSERT INTO visibility_overrides (node_key, enabled) "
            "VALUES (:k, :v) ON CONFLICT (node_key) DO UPDATE SET "
            "enabled = EXCLUDED.enabled, updated_at = now()"),
            {"k": node_key, "v": enabled})
        await session.commit()
        overrides = await load_overrides(session)
        changed = await _visibility_apply(session, overrides, node_key)
    return JSONResponse({"ok": True, "changed": changed})


async def shop_settings_sync_supplier(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    sid = request.path_params["supplier_id"]
    import asyncio as _aio
    from bot.misc.services.supplier_sync import sync_supplier
    _aio.create_task(sync_supplier(sid, manual=True))
    return RedirectResponse("/shop/settings/sms-diag", status_code=303)


async def shop_settings_render_log(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    import html as _html
    body = ""
    async with Database().session() as session:
        settings = await _site_settings_dict(session)
    key = settings.get("render_api_key") or ""
    if not key:
        body = "<p>الصق مفتاح Render API في الإعدادات العامة أولاً.</p>"
    else:
        try:
            import aiohttp as _aio
            headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
            async with _aio.ClientSession(headers=headers, timeout=_aio.ClientTimeout(total=25)) as _s:
                async with _s.get("https://api.render.com/v1/services?limit=5") as _r:
                    _svcs = await _r.json()
                _svc = _svcs[0]["service"] if _svcs else {}
                _sid = _svc.get("id", "")
                _oid = (_svc.get("ownerId") or "")
                _url = (f"https://api.render.com/v1/logs?ownerId={_oid}"
                        f"&resource={_sid}&limit=100&direction=backward")
                async with _s.get(_url) as _r:
                    _data = await _r.json()
            _lines = []
            for _l in _data.get("logs", []):
                _ts = str(_l.get("timestamp") or "")[:19].replace("T", " ")
                try:
                    _dt = datetime.fromisoformat(_ts.replace(" ", "T")).replace(tzinfo=timezone.utc)
                    _ts = _fmt_dt(_dt)
                except Exception:
                    pass
                _msg = _html.escape(str(_l.get("message") or ""))[:300]
                _cls = "bad" if ("Error" in _msg or "Traceback" in _msg) else ""
                _lines.append(f"<div class='{_cls}'><small>{_ts}</small><br>{_msg}</div>")
            body = "".join(reversed(_lines)) or "<p>لا سجلات.</p>"
        except Exception as _e:
            body = f"<p class='bad'>تعذر جلب السجل: {_html.escape(str(_e))}</p>"
    page = ("<!doctype html><html lang='ar' dir='rtl'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>سجل Render</title><style>body{background:#0a0f1a;color:#eee;"
            "font-family:system-ui;padding:14px;line-height:1.7}div{background:#111a2e;"
            "border:1px solid #334;border-radius:10px;padding:8px 10px;margin:0 0 8px;"
            "word-break:break-word;font-size:14px}small{color:#9fb0cc}.bad{color:#f87171}"
            "a{color:#e8c15a}</style></head><body>"
            "<p><a href='/shop/settings'>← الإعدادات</a></p><h3>📜 سجل Render</h3>"
            + body + "</body></html>")
    return HTMLResponse(page)


async def shop_settings_sms_diag(request: Request):
    """Admin-only light sync diagnostic (no key exposure)."""
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    from sqlalchemy import text as _text
    out = {"db_supplier8": {}}
    async with Database().session() as session:
        row = (await session.execute(_text(
            "SELECT api_url, api_key FROM suppliers WHERE id = 8"
        ))).first()
        counts = (await session.execute(_text(
            "SELECT split_part(external_id, '-', 1) AS prefix, "
            "count(*), count(*) FILTER (WHERE is_visible) "
            "FROM supplier_products WHERE supplier_id = 8 "
            "GROUP BY prefix ORDER BY prefix"
        ))).all()
        for prefix, total, visible in counts:
            if total > 1 or visible:
                out["db_supplier8"][prefix] = {"total": total, "visible": visible}
        sups = (await session.execute(_text(
            "SELECT s.id, s.name, s.is_active, count(p.id), "
            "count(p.id) FILTER (WHERE p.is_visible), "
            "count(p.id) FILTER (WHERE p.is_available), max(p.updated_at) "
            "FROM suppliers s LEFT JOIN supplier_products p ON p.supplier_id = s.id "
            "GROUP BY s.id, s.name, s.is_active ORDER BY s.id"
        ))).all()
        out["suppliers"] = [
            {"id": r[0], "name": r[1], "active": bool(r[2]), "total": r[3],
             "visible": r[4], "available": r[5], "updated": _fmt_dt(r[6]) or ""}
            for r in sups]
        det = (await session.execute(_text(
            "SELECT supplier_id, split_part(external_id, '-', 1) AS prefix, "
            "count(*), count(*) FILTER (WHERE is_visible), "
            "count(*) FILTER (WHERE is_available), "
            "min(selling_price), max(selling_price), "
            "(array_agg(name ORDER BY is_visible DESC))[1] "
            "FROM supplier_products GROUP BY supplier_id, prefix "
            "ORDER BY supplier_id, prefix"
        ))).all()
        prods = (await session.execute(_text(
            "SELECT supplier_id, name, category, is_visible, is_available, "
            "selling_price, stock, updated_at, cost_price FROM supplier_products "
            "WHERE supplier_id != 5 ORDER BY supplier_id, is_visible DESC, name"
        ))).all()
        out["products"] = {}
        for r in prods:
            out["products"].setdefault(str(r[0]), []).append(
                {"name": r[1] or "", "category": r[2] or "",
                 "visible": bool(r[3]), "available": bool(r[4]),
                 "price": float(r[5] or 0), "stock": r[6],
                 "updated": _fmt_dt(r[7]) or "",
                 "cost": float(r[8] or 0)})
        try:
            loc = (await session.execute(_text(
                "SELECT count(*) FROM local_subscriptions"))).scalar()
        except Exception:
            loc = None
        out["local_subscriptions"] = loc
        out["supplier_detail"] = {}
        for r in det:
            if r[2] > 1 or r[3]:
                out["supplier_detail"].setdefault(str(r[0]), []).append(
                    {"section": r[1], "total": r[2], "visible": r[3],
                     "available": r[4], "min_price": str(r[5] or ""),
                     "max_price": str(r[6] or ""), "sample": r[7] or ""})
    if not row:
        return JSONResponse({**out, "error": "supplier 8 not found"})
    from bot.misc.services.bot_rise import BotRiseClient
    async with BotRiseClient(row[0] or "", row[1] or "") as client:
        try:
            catalog = await client._get_json(client._catalog_url)
        except Exception as _e:
            catalog = {}
            out["catalog_error"] = str(_e)[:300]
        sections = {}
        if isinstance(catalog, dict):
            for _k, _v in catalog.items():
                sections[_k] = len(_v) if isinstance(_v, list) else type(_v).__name__
            smm_items = [i for i in (catalog.get("smm") or []) if isinstance(i, dict)]
            by_cat = {}
            for _i in smm_items:
                _c = str(_i.get("category") or "")
                _b = by_cat.setdefault(_c, {"count": 0, "sample": []})
                _b["count"] += 1
                if len(_b["sample"]) < 6:
                    _b["sample"].append(str(_i.get("name") or "")[:70])
            out["catalog_sections"] = sections
            out["smm_categories"] = by_cat
            out["smm_platform_map"] = client._smm_platform_by_hash(smm_items)
        try:
            data = await client._get_json(client._sms_url)
        except Exception as _e:
            data = {}
            out["sms_error"] = str(_e)[:300]
        services = client._sms_services(data)
        out["sms_first_call"] = {
            "meta": data.get("catalog") if isinstance(data, dict) else None,
            "services": [
                {"code": client._sms_service_code(s),
                 "name": s.get("name") or s.get("service_name"),
                 "countries": len(s.get("countries") or [])}
                for s in services
            ],
        }
    if request.query_params.get("format") == "json":
        return JSONResponse(out)
    rows = "".join(
        f"<tr><td>{k}</td><td>{v['total']}</td><td>{v['visible']}</td></tr>"
        for k, v in out["db_supplier8"].items())
    cats = "".join(
        f"<tr><td>{k or 'واتساب'}</td><td>{v['count']}</td>"
        f"<td>{out.get('smm_platform_map', {}).get(k, '')}</td></tr>"
        for k, v in out.get("smm_categories", {}).items())
    sec_labels = {"smm": "زيادة متابعين ومشاهدات", "telegram_accounts": "حسابات تيليجرام",
                  "ready_whatsapp": "واتساب جاهز", "local_ai": "ذكاء اصطناعي محلي",
                  "telegram_store": "متجر تيليجرام", "ai_products": "منتجات ذكاء اصطناعي",
                  "digital_products": "منتجات رقمية", "games": "شحن ألعاب",
                  "proxies": "بروكسي", "manual_accounts": "حسابات يدوية",
                  "telegram_ready_inventory": "مخزون تيليجرام جاهز"}
    secs = "".join(
        f"<tr><td>{sec_labels.get(k, k)}</td><td>{v}</td></tr>"
        for k, v in out.get("catalog_sections", {}).items()
        if k not in ("success", "sms"))
    sms = out.get("sms_first_call", {})
    svcs = "".join(
        f"<tr><td>{s['name']}</td><td>{s['countries']}</td></tr>"
        for s in sms.get("services", []))
    names = {str(s["id"]): s["name"] for s in out.get("suppliers", [])}
    detail_html = ""
    tab_btns = '<button class="tab active" onclick="showTab(\'all\',this)">كل الموردين</button>'
    for s in out.get("suppliers", []):
        if s["id"] == 5:
            continue
        tab_btns += (f'<button class="tab" onclick="showTab(\'s{s["id"]}\',this)">'
                     f'{s["id"]} - {s["name"]}</button>')
    extras = (
        "<h3>أقسام كتالوج Bot Rise عند المورد</h3><table>" + secs + "</table>"
        "<h3>فئات زيادة المتابعين وتصنيفنا لها</h3><table>" + cats + "</table>"
        "<h3>أرقام التفعيل — أول استدعاء</h3><p>حالة الكتالوج: "
        + ("غير مكتمل، التحديث معلّق، خدمات معلّقة: "
           + str((sms.get("meta") or {}).get("pending_services", ""))
           if sms.get("meta") else "") + "</p><table>" + svcs + "</table>")
    sup_map = {str(s["id"]): s for s in out.get("suppliers", [])}
    for sid, plist in out.get("products", {}).items():
        s = sup_map.get(sid, {})
        hidden = sum(1 for x in plist if not x["visible"])
        out_stock = sum(1 for x in plist if x["visible"] and not x["available"])
        zero = sum(1 for x in plist if x["price"] <= 0)
        loss = sum(1 for x in plist if x["cost"] > 0 and x["price"] < x["cost"])
        prows = ""
        for x in plist:
            if not x["visible"]:
                st, cls = "مخفي", "bad"
            elif not x["available"]:
                st, cls = "نافد", "warn"
            else:
                st, cls = "ظاهر ومتوفر", "ok"
            prows += (
                f'<tr class="prow" data-st="{cls}">'
                f"<td>{x['name']}</td><td>{x['category']}</td>"
                f'<td class="{cls}">{st}</td><td>{x["cost"]:.2f}$</td>'
                f"<td>{x['price']:.2f}$</td><td>{x['stock']}</td>"
                f"<td>{x['updated']}</td></tr>")
        cat_map = {}
        for x in plist:
            c = cat_map.setdefault(x["category"] or "بلا فئة", [0, 0, 0, 0])
            c[0] += 1
            c[1] += 1 if x["visible"] else 0
            c[2] += 0 if x["visible"] else 1
            c[3] += 1 if x["available"] else 0
        crows = "".join(
            f"<tr><td>{k}</td><td>{v[0]}</td><td>{v[1]}</td>"
            f"<td>{v[2]}</td><td>{v[3]}</td></tr>"
            for k, v in sorted(cat_map.items()))
        cats_html = (
            '<table class="ctable" hidden><tr><th>الفئة</th><th>منتجات</th>'
            "<th>ظاهر</th><th>مخفي</th><th>متوفر</th></tr>" + crows + "</table>")
        detail_html += (
            f'<section class="panel" id="tab-s{sid}" hidden>'
            f"<h3>المورد {sid} - {names.get(sid, '')}</h3>"
            '<div class="cards">'
            f"<div>إجمالي<b>{s.get('total', len(plist))}</b></div>"
            f"<div>ظاهر<b>{s.get('visible', '')}</b></div>"
            f"<div>مخفي<b>{hidden}</b></div>"
            f"<div>نافد<b>{out_stock}</b></div>"
            f"<div>سعر صفر<b>{zero}</b></div>"
            f"<div>بيع بخسارة<b>{loss}</b></div>"
            f"<div>آخر تحديث<b>{s.get('updated', '')}</b></div></div>"
            f'<form method="post" action="/shop/settings/sync/{sid}" '
            'onsubmit="return confirm(\'مزامنة هذا المورد الآن؟\')">'
            '<button class="syncbtn">🔄 زامن هذا المورد الآن</button></form>'
            '<input class="psearch" placeholder="🔍 ابحث باسم المنتج..." '
            'oninput="filterRows(this)">'
            '<div class="filters">'
            '<button onclick="filterSt(this,\'all\')">الكل</button>'
            '<button onclick="filterSt(this,\'bad\')">المخفية فقط</button>'
            '<button onclick="filterSt(this,\'warn\')">النافدة فقط</button></div>'
            '<div class="filters">'
            '<button onclick="showView(this,\'products\')">📦 المنتجات</button>'
            '<button onclick="showView(this,\'cats\')">🗂️ الفئات فقط</button></div>'
            + cats_html +
            "<table class=\"ptable\"><tr><th>اسم المنتج</th><th>الفئة</th><th>الحالة</th>"
            "<th>سعر المورد</th><th>سعر بيعنا</th><th>المخزون</th><th>آخر تحديث</th></tr>"
            + prows + "</table>"
            + (extras if sid == "8" else "") + "</section>")
    sup_rows = "".join(
        f"<tr><td>{s['id']} - {s['name']}</td>"
        f"<td>{'مفعّل' if s['active'] else 'متوقف'}</td><td>{s['total']}</td>"
        f"<td>{s['visible']}</td><td>{s['available']}</td><td>{s['updated']}</td></tr>"
        for s in out.get("suppliers", []))
    html = f"""<!DOCTYPE html><html lang="ar" dir="rtl"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>تشخيص المزامنة</title><style>
body{{font-family:sans-serif;background:#0a0f1a;color:#eee;padding:16px;margin:0}}
h2{{color:#e8c15a}}table{{width:100%;border-collapse:collapse;margin:8px 0 20px}}
td,th{{border:1px solid #334;padding:8px;text-align:right}}
a{{color:#e8c15a}}nav{{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:16px}}nav a{{background:#16213a;padding:12px 16px;border-radius:12px;text-decoration:none;min-height:24px}}.wrap{{max-width:1000px;margin:auto}}.tabs{{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}}.tab{{background:#16213a;color:#eee;border:1px solid #334;padding:12px 16px;border-radius:12px;cursor:pointer;min-height:44px}}.tab.active{{background:#e8c15a;color:#111;font-weight:bold}}.cards{{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}}.cards div{{background:#16213a;border-radius:12px;padding:10px 14px;text-align:center}}.cards b{{display:block;font-size:20px;color:#e8c15a}}.ok{{color:#4ade80}}.warn{{color:#facc15}}.bad{{color:#f87171}}.psearch{{width:100%;box-sizing:border-box;padding:12px;border-radius:12px;border:1px solid #334;background:#16213a;color:#eee;font-size:16px}}.filters{{display:flex;gap:8px;margin:10px 0;flex-wrap:wrap}}.syncbtn{{background:#e8c15a;color:#111;border:0;padding:12px 18px;border-radius:12px;min-height:44px;font-weight:bold;cursor:pointer;margin:8px 0}}.filters button{{background:#16213a;color:#eee;border:1px solid #334;padding:10px 14px;border-radius:12px;min-height:44px;cursor:pointer}}@media(max-width:700px){{body{{padding:10px}}table,thead,tbody,tr,td,th{{display:block;width:100%;box-sizing:border-box}}tr{{background:#111a2e;border:1px solid #334;border-radius:14px;margin:0 0 10px;padding:8px}}th{{display:none}}td{{border:0;padding:5px 6px;word-break:break-word}}td:first-child{{font-weight:bold;color:#e8c15a;font-size:16px}}td[data-l]::before{{content:attr(data-l) ': ';color:#9fb0cc;font-size:13px}}nav a,.tab,.filters button{{flex:1 1 42%;text-align:center}}.cards div{{flex:1 1 28%}}}}</style></head><body><div class=wrap>
<nav><a href="#" onclick="history.back();return false">← رجوع للصفحة السابقة</a><a href="/shop">🏠 المتجر</a><a href="/shop/settings">⚙️ الإعدادات</a><a href="/shop/settings/support">💬 محادثات الدعم</a><a href="/shop/settings">📸 إعلانات الواجهة</a><a href="/shop/settings/sms-diag">🩺 تشخيص المزامنة</a></nav>
<h2>🩺 تشخيص مزامنة الموردين</h2>
<div class="tabs">{tab_btns}</div><section class="panel" id="tab-all"><h3>كل الموردين عندنا</h3><table>
<tr><th>المورد</th><th>الحالة</th><th>إجمالي</th><th>ظاهر</th><th>متوفر</th><th>آخر تحديث</th></tr>
{sup_rows}</table>
</section>{detail_html}
</div><button id="toTop" onclick="window.scrollTo({{top:0,behavior:'smooth'}})"
style="position:fixed;bottom:18px;left:18px;width:52px;height:52px;border-radius:50%;
border:0;background:#e8c15a;color:#111;font-size:22px;cursor:pointer;z-index:99">↑</button>
<script>
function showTab(id,btn){{document.querySelectorAll('.panel').forEach(function(e){{e.hidden=true}});
var el=document.getElementById('tab-'+id);if(el)el.hidden=false;
document.querySelectorAll('.tab').forEach(function(e){{e.classList.remove('active')}});
btn.classList.add('active');}}
function filterRows(inp){{var q=inp.value.toLowerCase();
inp.closest('.panel').querySelectorAll('.prow').forEach(function(r){{
r.style.display=r.textContent.toLowerCase().includes(q)?'':'none'}});}}
function showView(btn,v){{var p=btn.closest('.panel');
p.querySelector('.ptable').hidden=(v!='products');
p.querySelector('.ctable').hidden=(v!='cats');}}
function filterSt(btn,st){{btn.closest('.panel').querySelectorAll('.prow')
.forEach(function(r){{r.style.display=(st=='all'||r.dataset.st==st)?'':'none'}});}}
document.querySelectorAll('table').forEach(function(tb){{var hs=[].map.call(tb.querySelectorAll('th'),function(h){{return h.textContent.trim()}});tb.querySelectorAll('tr').forEach(function(tr){{[].forEach.call(tr.children,function(td,i){{if(td.tagName==='TD'&&hs[i]&&i>0)td.setAttribute('data-l',hs[i])}})}})}});
</script></body></html>"""
    return HTMLResponse(html)

def _with_security_headers(handler):
    """Add conservative security headers to a shop response. No CSP
    (inline scripts/styles would break); HSTS only over HTTPS."""
    async def _wrapped(request):
        resp = await handler(request)
        try:
            resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
            resp.headers.setdefault("X-Content-Type-Options", "nosniff")
            resp.headers.setdefault(
                "Referrer-Policy", "strict-origin-when-cross-origin")
            _proto = (request.headers.get("x-forwarded-proto")
                      or request.url.scheme or "").split(",")[0].strip()
            if _proto == "https":
                resp.headers.setdefault(
                    "Strict-Transport-Security", "max-age=31536000")
        except Exception:
            pass
        return resp
    _wrapped.__name__ = getattr(handler, "__name__", "shop_handler")
    return _wrapped



# --- v216: offers channel -------------------------------------------
# Public one-way channel: guests read without login, only the shop
# admin posts, nobody replies. A product reference renders as the
# same live card as support shortcuts (three-currency price at
# render time, unavailable -> notice + disabled buy). Guests keep
# the view button; buy becomes a login button that returns to the
# product page after login (safe internal next cookie).
_OFFER_REACTION_KINDS = ("heart", "fire")
_offer_rate_times = {}


def _offer_rate_ok(key, limit=30, window=60):
    now = time.time()
    times = [t for t in _offer_rate_times.get(key, [])
             if now - t < window]
    if len(times) >= limit:
        _offer_rate_times[key] = times
        return False
    times.append(now)
    _offer_rate_times[key] = times
    if len(_offer_rate_times) > 5000:
        for k in [k for k, v in _offer_rate_times.items()
                  if not v or now - v[-1] > window]:
            _offer_rate_times.pop(k, None)
    return True


def _offer_ref_from_url(raw):
    """Store product URL -> product_ref, else ''. Only our own
    product paths convert; external links never become cards."""
    text_in = str(raw or "").strip()
    m = re.search(r"/shop/product/local/(\d+)", text_in)
    if m:
        return "local:%s" % int(m.group(1))
    m = re.search(r"/shop/product/supplier/(\d+)/(\d+)", text_in)
    if m:
        return "supplier:%s:%s" % (int(m.group(1)), int(m.group(2)))
    return ""


def _offer_auto_body(card):
    """v226: ad text generated from the picked product, so choosing
    a product is enough to publish; manual text is only for a
    special ad with no product. No price repeat: the card shows
    the three currencies itself."""
    name = str(card.get("name") or "").strip()
    if name.startswith("🔥"):
        name = name[1:].strip()
    text = "🔥 " + name
    for raw in str(card.get("description") or "").splitlines():
        line = raw.strip()
        if len(line) <= 2:
            continue
        if line != name and "$" not in line \
                and "دولار" not in line and "ريال" not in line:
            text += "\n" + _shorten(line, 140)
        break
    return text


def _offer_strip_product_urls(body):
    """A pasted store product link becomes the card, so it is not
    shown again as a raw link inside the offer text."""
    out = re.sub(r"https?://[^\s]+/shop/product/(?:local/\d+|"
                 r"supplier/\d+/\d+)[^\s]*", "", str(body or ""))
    out = re.sub(r"/shop/product/(?:local/\d+|supplier/\d+/\d+)",
                 "", out)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def _offer_parse_dt(raw):
    """Admin datetime-local value (Riyadh) -> aware UTC, or None."""
    text_in = str(raw or "").strip()
    if not text_in:
        return None
    try:
        dt = datetime.fromisoformat(text_in.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_RIYADH_TZ)
    return dt.astimezone(timezone.utc)


_OFFER_DURATIONS = (0, 24, 48, 168)


def _offer_duration_expiry(duration_hours, publish_at, status,
                           now=None):
    """Expiry for a quick duration, counted from the publish
    moment: scheduled -> its publish time, immediate -> now.
    A draft with no schedule gets no expiry yet; publishing it
    later starts the clock then. 0/None = no expiry."""
    if not duration_hours:
        return None
    now = now or datetime.now(timezone.utc)
    if publish_at is not None and publish_at > now:
        base = publish_at
    elif status == "draft":
        return None
    else:
        base = now
    return base + timedelta(hours=int(duration_hours))


def _offer_visible(status, publish_at, expires_at, now=None):
    now = now or datetime.now(timezone.utc)
    if status != "published":
        return False
    if publish_at is not None:
        pub = publish_at
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        if pub > now:
            return False
    if expires_at is not None:
        exp = expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= now:
            return False
    return True


_SOLDOUT_GRACE = timedelta(hours=24)


def _card_sold_out(card):
    """True only for a real zero stock (not unlimited, not a
    product merely hidden/stopped with stock left)."""
    return bool(card and not card.get("stock_unlimited")
                and card.get("stock_qty") == 0)


def _soldout_decision(sold_out, soldout_since, now):
    """Pure grace-clock decision for one live offer.

    Returns (action, since, hours_left): action is 'clear' (stock
    back / not sold out), 'start' (first seen sold out now),
    'wait' (inside the 24h grace) or 'delete' (grace over)."""
    if not sold_out:
        return ("clear", None, None)
    since = soldout_since
    if since is None:
        return ("start", now, 24)
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    left = (_SOLDOUT_GRACE - (now - since)).total_seconds()
    if left <= 0:
        return ("delete", since, 0)
    return ("wait", since, int(-(-left // 3600)))


def _soldout_badge(hours_left):
    return ("⛔ نفدت الكمية — يُحذف خلال %d ساعة "
            "إن لم يُضف مخزون" % int(hours_left or 0))


async def _offers_soldout_sweep(session, rates, cards, now=None):
    """v230: a live offer whose product stock is zero stops
    working at once -- hidden from customers/guests, admin sees
    it with a countdown badge. Stock back within 24h revives it
    automatically; still zero after 24h deletes the offer for
    real. Runs on the offers page open and on the badge poll
    (every minute from any page), so no background task; with
    zero traffic the delete lands on the first check after the
    grace. Draft/scheduled/expired/product-less offers never
    start (or keep) the clock. Returns {offer_id: hours_left}
    for offers currently sold out inside the grace."""
    now = now or datetime.now(timezone.utc)
    rows = (await session.execute(text(
        "SELECT id, product_ref, status, publish_at, expires_at, "
        "soldout_since FROM site_offers "
        "WHERE product_ref <> '' OR soldout_since IS NOT NULL"
    ))).all()
    sold_out = {}
    changed = False
    for r in rows:
        oid, ref = int(r[0]), r[1] or ""
        live = bool(ref) and _offer_visible(r[2], r[3], r[4], now)
        card = None
        if live:
            if ref not in cards:
                cards[ref] = await _support_product_card(
                    session, ref, rates)
            card = cards.get(ref)
        action, since, hours = _soldout_decision(
            live and _card_sold_out(card), r[5], now)
        if action == "delete":
            for tbl in ("site_offer_reactions",
                        "site_offer_views", "site_offers"):
                col = "id" if tbl == "site_offers" else "offer_id"
                await session.execute(text(
                    "DELETE FROM %s WHERE %s = :i" % (tbl, col)),
                    {"i": oid})
            changed = True
        elif action == "start":
            await session.execute(text(
                "UPDATE site_offers SET soldout_since = :t "
                "WHERE id = :i"), {"t": since, "i": oid})
            sold_out[oid] = hours
            changed = True
        elif action == "wait":
            sold_out[oid] = hours
        elif r[5] is not None:  # clear: stock back / not live
            await session.execute(text(
                "UPDATE site_offers SET soldout_since = NULL "
                "WHERE id = :i"), {"i": oid})
            changed = True
    if changed:
        await session.commit()
    return sold_out


def _offer_visitor_key(request, auth):
    if auth is not None:
        return "u:%s" % int(auth["telegram_id"])
    gid = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
    if gid:
        return "g:%s" % gid
    raw = "%s|%s" % (_client_ip(request),
                     request.headers.get("user-agent") or "")
    return "h:" + hashlib.sha256(raw.encode()).hexdigest()[:24]


async def _offers_rows(session, admin, visitor_key):
    rates = await _cached_rates()
    cards = {}
    # v230: sold-out offers hide from customers immediately and
    # are deleted after the 24h grace (admin keeps seeing them).
    sold_out = await _offers_soldout_sweep(session, rates, cards)
    rows = (await session.execute(text(
        "SELECT id, body, image_mime, product_ref, coupon, status, "
        "is_pinned, publish_at, expires_at, views, buy_clicks, "
        "created_at, (image IS NOT NULL), coupon_enabled, "
        "duration_hours "
        "FROM site_offers "
        "ORDER BY is_pinned DESC, "
        "COALESCE(publish_at, created_at) ASC, id ASC "
        "LIMIT 200"))).all()
    now = datetime.now(timezone.utc)
    react = {}
    mine = set()
    for r in (await session.execute(text(
            "SELECT offer_id, kind, COUNT(*) FROM "
            "site_offer_reactions GROUP BY offer_id, kind"))).all():
        react.setdefault(int(r[0]), {})[r[1]] = int(r[2])
    for r in (await session.execute(text(
            "SELECT offer_id, kind FROM site_offer_reactions "
            "WHERE visitor_key = :v"), {"v": visitor_key})).all():
        mine.add((int(r[0]), r[1]))
    offers = []
    for r in rows:
        is_sold_out = int(r[0]) in sold_out
        visible = (_offer_visible(r[5], r[7], r[8], now)
                   and not is_sold_out)
        if not visible and not admin:
            continue
        ref = r[3] or ""
        if ref and ref not in cards:
            cards[ref] = await _support_product_card(
                session, ref, rates)
        counts = react.get(int(r[0]), {})
        offers.append({
            "id": int(r[0]), "body": r[1] or "",
            "has_image": bool(r[12]),
            "product_ref": ref, "product": cards.get(ref),
            "product_name": (cards.get(ref) or {}).get("name") or "",
            "product_supplier": (cards.get(ref) or {}).get(
                "supplier_name") or "",
            "product_category": (cards.get(ref) or {}).get(
                "category") or "",
            "product_price": ((cards.get(ref) or {}).get(
                "prices") or {}).get("usd") or "",
            "product_available": bool(
                (cards.get(ref) or {}).get("available")),
            "coupon": (r[4] or "") if (admin or r[13]) else "",
            "coupon_enabled": bool(r[13]), "status": r[5],
            "is_pinned": bool(r[6]),
            "publish_at": r[7], "expires_at": r[8],
            "publish_local": (r[7].astimezone(_RIYADH_TZ)
                              .strftime("%Y-%m-%dT%H:%M")
                              if r[7] else ""),
            "expires_local": (r[8].astimezone(_RIYADH_TZ)
                              .strftime("%Y-%m-%dT%H:%M")
                              if r[8] else ""),
            "expires_epoch": (int(r[8].timestamp()) if r[8] else 0),
            "duration_hours": (int(r[14]) if r[14] else 0),
            "views": int(r[9] or 0), "buy_clicks": int(r[10] or 0),
            "created_at": r[11], "time": _fmt_dt(r[11]),
            "visible": visible,
            "scheduled": bool(r[5] == "published" and r[7]
                              and not visible
                              and (r[8] is None or r[8] > now)),
            "expired": bool(r[8] and r[8] <= now),
            "sold_out": is_sold_out,
            "soldout_hours_left": sold_out.get(int(r[0])),
            "soldout_badge": (_soldout_badge(sold_out[int(r[0])])
                              if is_sold_out else ""),
            "hearts": counts.get("heart", 0),
            "fires": counts.get("fire", 0),
            "my_heart": (int(r[0]), "heart") in mine,
            "my_fire": (int(r[0]), "fire") in mine,
        })
    return offers


async def shop_offers(request: Request):
    """GET /shop/offers — public offers channel, guest friendly."""
    auth = _shop_auth(request)
    admin = await _is_shop_admin_async(request)
    visitor = _offer_visitor_key(request, auth)
    guest_id = _valid_guest_id(request.cookies.get(_GUEST_COOKIE))
    guest_new = guest_id is None and auth is None
    if guest_new:
        guest_id = "g-" + os.urandom(4).hex()
        visitor = "g:%s" % guest_id
    try:
        highlight = int(request.query_params.get("offer") or 0)
    except (TypeError, ValueError):
        highlight = 0
    async with Database().session() as session:
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        await _ensure_site_tables(session)
        ui = await _site_ui_ctx(session)
        offers = await _offers_rows(session, admin, visitor)
        # Unique view per visitor per Riyadh day per visible offer.
        day = datetime.now(_RIYADH_TZ).strftime("%Y-%m-%d")
        changed = False
        for offer in offers:
            if not offer["visible"] or admin:
                continue
            row = (await session.execute(text(
                "INSERT INTO site_offer_views "
                "(offer_id, visitor_key, day) VALUES (:o, :v, :d) "
                "ON CONFLICT DO NOTHING RETURNING offer_id"),
                {"o": offer["id"], "v": visitor, "d": day})).first()
            if row:
                await session.execute(text(
                    "UPDATE site_offers SET views = views + 1 "
                    "WHERE id = :o"), {"o": offer["id"]})
                offer["views"] += 1
                changed = True
        if changed:
            await session.commit()
    latest = max([o["id"] for o in offers if o["visible"]] or [0])
    resp = templates.TemplateResponse(request, "shop/offers.html", {
        "title": "عروض منصة اليمن", "auth": auth,
        "admin_mode": admin, "offers": offers,
        "highlight": highlight, "latest_offer": latest, **ui})
    if admin:
        # v226: the admin composer must never come back from a stale
        # cached page (picked product from an older session).
        resp.headers["Cache-Control"] = "no-store"
    if guest_new:
        resp.set_cookie(_GUEST_COOKIE, guest_id,
                        max_age=_GUEST_MAX_AGE, path="/",
                        httponly=True,
                        secure=EnvKeys.session_cookie_secure(),
                        samesite="lax")
    return resp


async def shop_offer_share(request: Request):
    """GET /shop/offers/{id} — direct share link, opens the
    channel with that offer highlighted."""
    return RedirectResponse(
        "/shop/offers?offer=%s" % int(request.path_params["offer_id"]),
        status_code=302)


async def shop_offers_badge(request: Request):
    """GET v221 badge count: live offers effectively published in
    the last 24 hours. Stays after visiting the offers page; an
    offer drops out only when stopped/deleted/expired or a day
    passes since its effective publish time (schedule time when
    set, else creation time). Full number, no cap."""
    async with Database().session() as session:
        await _ensure_site_tables(session)
        # v230: the badge poll is also the sold-out clock check;
        # a sold-out offer never counts toward the badge number.
        await _offers_soldout_sweep(
            session, await _cached_rates(), {})
        row = (await session.execute(text(
            "SELECT COUNT(*) FROM site_offers "
            "WHERE status = 'published' "
            "AND soldout_since IS NULL "
            "AND (publish_at IS NULL OR publish_at <= now()) "
            "AND (expires_at IS NULL OR expires_at > now()) "
            "AND COALESCE(publish_at, created_at) "
            ">= now() - interval '24 hours'"))).first()
    count = int(row[0] or 0)
    return JSONResponse({"ok": True, "count": count, "new": count})


async def shop_offer_image(request: Request):
    offer_id = int(request.path_params["offer_id"])
    async with Database().session() as session:
        await _ensure_site_tables(session)
        row = (await session.execute(text(
            "SELECT image, image_mime, status, publish_at, "
            "expires_at, soldout_since FROM site_offers "
            "WHERE id = :i"),
            {"i": offer_id})).first()
    if row is None or row[0] is None:
        return Response("Not found", status_code=404)
    if (not _offer_visible(row[2], row[3], row[4])
            or row[5] is not None) \
            and not await _is_shop_admin_async(request):
        return Response("Not found", status_code=404)
    return Response(bytes(row[0]),
                    media_type=row[1] or "image/jpeg",
                    headers={"Cache-Control":
                             "public, max-age=86400"})


async def shop_offer_react(request: Request):
    """POST toggle ❤️/🔥 — guests allowed, one per browser."""
    auth = _shop_auth(request)
    visitor = _offer_visitor_key(request, auth)
    if not _offer_rate_ok("react:" + visitor):
        return JSONResponse({"ok": False,
                             "error": "على مهلك شوية 🙏"},
                            status_code=429)
    data = await _admin_json_body(request)
    try:
        offer_id = int(data.get("id") or 0)
    except (TypeError, ValueError):
        offer_id = 0
    kind = str(data.get("kind") or "")
    if not offer_id or kind not in _OFFER_REACTION_KINDS:
        return JSONResponse({"ok": False}, status_code=400)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        row = (await session.execute(text(
            "SELECT status, publish_at, expires_at, soldout_since "
            "FROM site_offers WHERE id = :i"),
            {"i": offer_id})).first()
        if row is None or row[3] is not None \
                or not _offer_visible(row[0], row[1], row[2]):
            return JSONResponse({"ok": False}, status_code=404)
        deleted = (await session.execute(text(
            "DELETE FROM site_offer_reactions WHERE offer_id = :o "
            "AND visitor_key = :v AND kind = :k RETURNING offer_id"),
            {"o": offer_id, "v": visitor, "k": kind})).first()
        active = False
        if not deleted:
            await session.execute(text(
                "INSERT INTO site_offer_reactions "
                "(offer_id, visitor_key, kind) VALUES (:o, :v, :k) "
                "ON CONFLICT DO NOTHING"),
                {"o": offer_id, "v": visitor, "k": kind})
            active = True
        await session.commit()
        count = (await session.execute(text(
            "SELECT COUNT(*) FROM site_offer_reactions "
            "WHERE offer_id = :o AND kind = :k"),
            {"o": offer_id, "k": kind})).scalar() or 0
    return JSONResponse({"ok": True, "active": active,
                         "count": int(count)})


async def shop_offer_click(request: Request):
    """POST count a buy-button click (admin statistic)."""
    auth = _shop_auth(request)
    visitor = _offer_visitor_key(request, auth)
    if not _offer_rate_ok("click:" + visitor, limit=20):
        return JSONResponse({"ok": True})
    data = await _admin_json_body(request)
    try:
        offer_id = int(data.get("id") or 0)
    except (TypeError, ValueError):
        offer_id = 0
    if offer_id:
        async with Database().session() as session:
            await _ensure_site_tables(session)
            await session.execute(text(
                "UPDATE site_offers SET buy_clicks = buy_clicks + 1 "
                "WHERE id = :o AND status = 'published' "
                "AND soldout_since IS NULL"),
                {"o": offer_id})
            await session.commit()
    return JSONResponse({"ok": True})


async def shop_offers_admin_product(request: Request):
    """GET admin-only: one product card by ref, so pasting a store
    product link into the offer form fills the pick + auto text."""
    if not await _is_shop_admin_async(request):
        return JSONResponse(
            {"ok": False, "error": "انتهت جلسة المشرف أو لا صلاحية، "
                                   "سجّل دخولك من جديد."},
            status_code=401)
    ref = str(request.query_params.get("ref") or "").strip()
    if _parse_product_ref(ref) is None:
        return JSONResponse(
            {"ok": False, "error": "مرجع المنتج غير صالح."},
            status_code=400)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        card = await _support_product_card(
            session, ref, await _cached_rates())
    if card is None:
        return JSONResponse(
            {"ok": False, "error": "المنتج لم يعد موجوداً في المتجر."},
            status_code=404)
    return JSONResponse({"ok": True, "product": card})


async def shop_offers_admin_save(request: Request):
    """POST admin-only create/edit offer (multipart, image ok)."""
    if not await _is_shop_admin_async(request):
        return JSONResponse(
            {"ok": False,
             "error": "انتهت جلسة المشرف أو لا صلاحية للنشر، "
                      "سجّل دخولك من جديد ثم أعد المحاولة."},
            status_code=401)
    if _support_upload_too_big(request):
        return JSONResponse(
            {"ok": False, "error": "الصورة أكبر من 5 ميغابايت."},
            status_code=413)
    try:
        form = await request.form()
    except Exception:
        return JSONResponse(
            {"ok": False,
             "error": "تعذّرت قراءة بيانات العرض المرسلة، "
                      "أعد فتح النموذج وحاول من جديد."},
            status_code=400)
    try:
        offer_id = int(form.get("id") or 0)
    except (TypeError, ValueError):
        return JSONResponse(
            {"ok": False,
             "error": "رقم العرض المراد تعديله غير صالح، "
                      "أغلق النموذج وافتح التعديل من جديد."},
            status_code=400)
    if offer_id < 0:
        return JSONResponse(
            {"ok": False,
             "error": "رقم العرض المراد تعديله غير صالح، "
                      "أغلق النموذج وافتح التعديل من جديد."},
            status_code=400)
    body = _offer_strip_product_urls(
        str(form.get("body") or "").strip())
    if len(body) > 3000:
        return JSONResponse(
            {"ok": False,
             "error": "نص العرض أطول من 3000 حرف "
                      "(%d حرفاً)، اختصره ثم انشر." % len(body)},
            status_code=400)
    ref = str(form.get("product_ref") or "").strip()
    product_url = str(form.get("product_url") or "").strip()
    if ref and _parse_product_ref(ref) is None:
        return JSONResponse(
            {"ok": False,
             "error": "المنتج المختار مرجعه غير صالح، ألغِ "
                      "الاختيار واختر المنتج من ⚡ من جديد."},
            status_code=400)
    if not ref and product_url:
        ref = _offer_ref_from_url(product_url)
        if not ref:
            return JSONResponse(
                {"ok": False,
                 "error": "رابط المنتج الملصوق ليس رابط منتج من "
                          "متجرنا، الصق رابط صفحة المنتج أو "
                          "اختره من ⚡."},
                status_code=400)
    if not ref:
        ref = _offer_ref_from_url(form.get("body") or "")
    coupon = str(form.get("coupon") or "").strip()
    if len(coupon) > 60:
        return JSONResponse(
            {"ok": False,
             "error": "الكوبون أطول من 60 حرفاً، اختصره ثم انشر."},
            status_code=400)
    coupon_enabled = 0 if str(
        form.get("coupon_enabled") or "1") == "0" else 1
    status = str(form.get("status") or "published")
    if status not in ("published", "draft"):
        return JSONResponse(
            {"ok": False,
             "error": "حالة العرض غير صالحة، اختر «منشور» "
                      "أو «مسودة» ثم انشر."},
            status_code=400)
    is_pinned = 1 if str(form.get("is_pinned") or "") == "1" else 0
    publish_raw = str(form.get("publish_at") or "").strip()
    expires_raw = str(form.get("expires_at") or "").strip()
    duration_raw = str(form.get("duration_hours") or "").strip()
    publish_at = _offer_parse_dt(publish_raw)
    expires_at = _offer_parse_dt(expires_raw)
    duration_hours = None
    if duration_raw:
        try:
            duration_hours = int(duration_raw)
        except ValueError:
            duration_hours = -1
        if duration_hours not in _OFFER_DURATIONS:
            return JSONResponse(
                {"ok": False,
                 "error": "مدة العرض غير صالحة، اختر 24 أو 48 "
                          "ساعة أو أسبوعاً أو بدون انتهاء."},
                status_code=400)
        # Quick duration wins over the manual field and counts
        # from the actual publish moment (scheduled time if set).
        expires_at = _offer_duration_expiry(
            duration_hours, publish_at, status)
    if publish_raw and publish_at is None:
        return JSONResponse(
            {"ok": False,
             "error": "وقت جدولة النشر غير صالح، عدّله أو "
                      "اتركه فارغاً للنشر الآن."},
            status_code=400)
    if expires_raw and expires_at is None:
        return JSONResponse(
            {"ok": False,
             "error": "وقت انتهاء العرض غير صالح، عدّله أو "
                      "اتركه فارغاً بلا انتهاء."},
            status_code=400)
    if publish_at and expires_at and expires_at <= publish_at:
        return JSONResponse(
            {"ok": False,
             "error": "وقت الانتهاء قبل وقت النشر أو مساوٍ له، "
                      "اجعل الانتهاء بعد النشر."},
            status_code=400)
    if expires_at and expires_at <= datetime.now(timezone.utc):
        return JSONResponse(
            {"ok": False,
             "error": "وقت انتهاء العرض مضى فعلاً، فلو نُشر "
                      "لاختفى فوراً. اختر وقتاً قادماً أو اتركه "
                      "فارغاً."},
            status_code=400)
    upload = form.get("image")
    image_data, image_mime = None, ""
    if upload is not None and hasattr(upload, "read") \
            and getattr(upload, "filename", ""):
        image_data = await _read_upload_limited(upload)
        if image_data is None:
            return JSONResponse(
                {"ok": False,
                 "error": "الصورة «%s» أكبر من 5 ميغابايت، "
                          "اختر صورة أصغر." % (
                              getattr(upload, "filename", "")
                              or "المرفقة")},
                status_code=413)
        image_mime = _support_image_mime(image_data) or ""
        if not image_mime:
            return JSONResponse(
                {"ok": False,
                 "error": "الصورة «%s» غير صالحة، أرسل PNG أو "
                          "JPG أو GIF أو WebP." % (
                              getattr(upload, "filename", "")
                              or "المرفقة")}, status_code=400)
    remove_image = str(form.get("remove_image") or "") == "1"
    if not body and not ref and image_data is None and not offer_id:
        return JSONResponse(
            {"ok": False,
             "error": "اختر منتجاً فيطلع نص الإعلان أوتوماتيك، "
                      "أو اكتب نص إعلان خاص بلا منتج، أو أضف صورة."},
            status_code=400)
    params = {"b": body, "ref": ref, "c": coupon,
              "ce": coupon_enabled, "st": status,
              "pin": is_pinned, "pub": publish_at, "exp": expires_at,
              "dur": duration_hours}
    async with Database().session() as session:
        await _ensure_site_tables(session)
        if ref:
            card = await _support_product_card(
                session, ref, await _cached_rates())
            if card is None:
                return JSONResponse(
                    {"ok": False,
                     "error": "المنتج المختار لم يعد موجوداً في "
                              "المتجر، ألغِ الاختيار واختر منتجاً "
                              "آخر من ⚡."},
                    status_code=400)
            if not card.get("available"):
                return JSONResponse(
                    {"ok": False,
                     "error": "المنتج «%s» غير متوفر حالياً "
                              "(مخفي أو موقوف أو نفدت كميته)، "
                              "اختر منتجاً آخر أو ألغِ الاختيار."
                              % (card.get("name") or ref)},
                    status_code=400)
            if not body:
                # Product picked (or link pasted) with no manual
                # text: the ad text comes from the product itself.
                body = _offer_auto_body(card)
                params["b"] = body
        if offer_id:
            exists = (await session.execute(text(
                "SELECT id, (image IS NOT NULL) FROM site_offers "
                "WHERE id = :i"),
                {"i": offer_id})).first()
            if not exists:
                return JSONResponse(
                    {"ok": False,
                     "error": "العرض #%d لم يعد موجوداً، ربما "
                              "حُذف. أغلق النموذج وحدّث الصفحة."
                              % offer_id},
                    status_code=404)
            if not body and not ref and image_data is None \
                    and (remove_image or not exists[1]):
                return JSONResponse(
                    {"ok": False,
                     "error": "العرض صار فارغاً: اكتب نصاً أو "
                              "اختر منتجاً أو أبقِ الصورة."},
                    status_code=400)
            params["i"] = offer_id
            await session.execute(text(
                "UPDATE site_offers SET body = :b, "
                "product_ref = :ref, coupon = :c, "
                "coupon_enabled = :ce, status = :st, "
                "is_pinned = :pin, publish_at = :pub, "
                "expires_at = :exp, duration_hours = :dur, "
                "soldout_since = NULL, "
                "updated_at = now() WHERE id = :i"), params)
            if image_data is not None:
                await session.execute(text(
                    "UPDATE site_offers SET image = :img, "
                    "image_mime = :mime WHERE id = :i"),
                    {"img": image_data, "mime": image_mime,
                     "i": offer_id})
            elif remove_image:
                await session.execute(text(
                    "UPDATE site_offers SET image = NULL, "
                    "image_mime = '' WHERE id = :i"),
                    {"i": offer_id})
            await session.commit()
            return JSONResponse({"ok": True, "id": offer_id})
        row = (await session.execute(text(
            "INSERT INTO site_offers (body, image, image_mime, "
            "product_ref, coupon, coupon_enabled, status, "
            "is_pinned, publish_at, expires_at, duration_hours) "
            "VALUES (:b, :img, :mime, :ref, :c, :ce, :st, "
            ":pin, :pub, :exp, :dur) RETURNING id"),
            {**params, "img": image_data,
             "mime": image_mime})).first()
        await session.commit()
    return JSONResponse({"ok": True, "id": int(row[0])})


async def shop_offers_admin_action(request: Request):
    """POST admin-only delete/pin/duplicate/publish/draft/coupon."""
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok": False}, status_code=401)
    data = await _admin_json_body(request)
    action = str(data.get("action") or "")
    try:
        offer_id = int(data.get("id") or 0)
    except (TypeError, ValueError):
        offer_id = 0
    if not offer_id or action not in (
            "delete", "pin", "unpin", "duplicate",
            "publish", "draft", "coupon_on", "coupon_off"):
        return JSONResponse({"ok": False}, status_code=400)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        if action == "delete":
            await session.execute(text(
                "DELETE FROM site_offer_reactions "
                "WHERE offer_id = :i"), {"i": offer_id})
            await session.execute(text(
                "DELETE FROM site_offer_views WHERE offer_id = :i"),
                {"i": offer_id})
            await session.execute(text(
                "DELETE FROM site_offers WHERE id = :i"),
                {"i": offer_id})
        elif action == "duplicate":
            row = (await session.execute(text(
                "INSERT INTO site_offers (body, image, image_mime, "
                "product_ref, coupon, coupon_enabled, status, "
                "is_pinned, publish_at, expires_at, "
                "duration_hours) "
                "SELECT body, image, image_mime, product_ref, "
                "coupon, coupon_enabled, 'draft', 0, NULL, NULL, "
                "duration_hours "
                "FROM site_offers "
                "WHERE id = :i RETURNING id"),
                {"i": offer_id})).first()
            if not row:
                return JSONResponse({"ok": False}, status_code=404)
            await session.commit()
            return JSONResponse({"ok": True, "id": int(row[0])})
        elif action in ("coupon_on", "coupon_off"):
            await session.execute(text(
                "UPDATE site_offers SET coupon_enabled = :ce, "
                "updated_at = now() WHERE id = :i"),
                {"ce": 1 if action == "coupon_on" else 0,
                 "i": offer_id})
        elif action in ("pin", "unpin"):
            await session.execute(text(
                "UPDATE site_offers SET is_pinned = :p, "
                "updated_at = now() WHERE id = :i"),
                {"p": 1 if action == "pin" else 0, "i": offer_id})
        else:
            await session.execute(text(
                "UPDATE site_offers SET status = :st, "
                "publish_at = CASE WHEN :st = 'published' "
                "THEN NULL ELSE publish_at END, "
                "expires_at = CASE WHEN :st = 'published' "
                "AND duration_hours > 0 THEN now() + "
                "(duration_hours || ' hours')::interval "
                "ELSE expires_at END, "
                "soldout_since = NULL, updated_at = now() "
                "WHERE id = :i"),
                {"st": "published" if action == "publish"
                 else "draft", "i": offer_id})
        await session.commit()
    return JSONResponse({"ok": True})


# --- Ready accounts (v362): settings page, generated email+PIN per number.
_READY_APPS={"whatsapp":("واتساب","wa"),"telegram":("تيليجرام","tg"),
 "signal":("سيجنال","sg"),"viber":("فايبر","vb"),"other":("تطبيق آخر","ac")}
_READY_STATUS={"preparing":"قيد التجهيز","ready":"جاهز للبيع","sold":"مباع"}
def _ready_pin():
    return ("".join(secrets.choice(string.ascii_lowercase) for _ in range(8))
            +"".join(secrets.choice(string.digits) for _ in range(4)))
async def _ready_table(session):
    await session.execute(text(
        "CREATE TABLE IF NOT EXISTS ready_accounts ("
        "id SERIAL PRIMARY KEY, app TEXT NOT NULL, phone TEXT NOT NULL, "
        "email TEXT NOT NULL UNIQUE, pin TEXT NOT NULL, "
        "status TEXT NOT NULL DEFAULT 'preparing', price TEXT, cost TEXT, note TEXT, "
        "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
        "UNIQUE(app, phone))"))
    await session.execute(text(
        "ALTER TABLE ready_accounts ADD COLUMN IF NOT EXISTS cost TEXT"))
async def shop_settings_ready_accounts(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    async with Database().session() as session:
        await _ready_table(session)
        rows=(await session.execute(text(
            "SELECT id,app,phone,email,pin,status,price,note,cost FROM ready_accounts "
            "ORDER BY id DESC"))).all()
        await session.commit()
    _codes={"62":"id","967":"ye","966":"sa","20":"eg","212":"ma","216":"tn","213":"dz","218":"ly","249":"sd","964":"iq","963":"sy","962":"jo","961":"lb","970":"ps","971":"ae","974":"qa","965":"kw","968":"om","973":"bh","1":"us","44":"gb","49":"de","33":"fr","90":"tr","91":"in","92":"pk","880":"bd","63":"ph","60":"my","65":"sg","66":"th","84":"vn","86":"cn","81":"jp","82":"kr","7":"ru","380":"ua","234":"ng","254":"ke","251":"et","27":"za","55":"br","52":"mx","57":"co","51":"pe","54":"ar","34":"es","39":"it","31":"nl","46":"se","47":"no","45":"dk","358":"fi","48":"pl","420":"cz","30":"gr","351":"pt","353":"ie","41":"ch","43":"at","32":"be","36":"hu","40":"ro","359":"bg","385":"hr","381":"rs","992":"tj","998":"uz","996":"kg","994":"az","995":"ge","374":"am","93":"af","98":"ir","977":"np","94":"lk","95":"mm","855":"kh","856":"la","976":"mn","61":"au","64":"nz"}
    _yer=float((await get_currency_rates()).get("usd_to_yer") or 535)
    def _cc(phone):
        d=re.sub(r"[^0-9]","",phone or "")
        for ln in (3,2,1):
            if d[:ln] in _codes:
                return _codes[d[:ln]]
        return ""
    def _yer_of(v):
        try:
            return f"{round(float(v)*_yer):,}"
        except Exception:
            return ""
    accounts=[{"id":r[0],"app_label":_READY_APPS.get(r[1],(r[1],))[0],
               "phone":r[2],"email":r[3],"pin":r[4],
               "status_label":_READY_STATUS.get(r[5],r[5]),
               "price":r[6],"note":r[7],"cost":r[8],
               "flag":_cc(r[2]),"price_yer":_yer_of(r[6]),
               "cost_yer":_yer_of(r[8])} for r in rows]
    return templates.TemplateResponse(request,
        "shop/settings_ready_accounts.html",
        {"auth":_shop_auth(request),"accounts":accounts,"pin":_ready_pin(),
         "yer_rate":str(_yer),
         "saved":request.query_params.get("saved")=="1",
         "error":request.query_params.get("error","")})
async def shop_settings_ready_pin(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok":False},status_code=403)
    return JSONResponse({"ok":True,"pin":_ready_pin()})

def _yemenacc_fetch_code(email_addr, after=None):
    import imaplib, os, email as _email
    user=os.environ.get("YEMENACC_MAIL_USER","")
    pw=os.environ.get("YEMENACC_MAIL_PASS","")
    host=os.environ.get("YEMENACC_MAIL_HOST","outlook.office365.com")
    if not user or not pw:
        return None, "متغيرات بريد الأكواد غير موجودة في Render"
    try:
        box=imaplib.IMAP4_SSL(host,993,timeout=20)
        box.login(user,pw)
        box.select("INBOX")
        typ,data=box.search(None,"TO",email_addr)
        ids=data[0].split() if data and data[0] else []
        code=None
        for mid in reversed(ids[-10:]):
            typ,raw=box.fetch(mid,"(RFC822)")
            if not raw or not raw[0]:
                continue
            msg=_email.message_from_bytes(raw[0][1])
            if after:
                try:
                    from email.utils import parsedate_to_datetime
                    from datetime import datetime, timezone
                    _md=parsedate_to_datetime(msg.get("Date"))
                    _after=datetime.fromisoformat(str(after).replace("Z","+00:00"))
                    if _after.tzinfo is None: _after=_after.replace(tzinfo=timezone.utc)
                    if _md and _md < _after:
                        continue
                except Exception:
                    pass
            body=""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type()=="text/plain":
                        body+=part.get_payload(decode=True).decode(errors="ignore")
            else:
                payload=msg.get_payload(decode=True)
                body=payload.decode(errors="ignore") if payload else str(msg.get_payload())
            m=re.search(r"\b(\d{3}[- ]?\d{3}|\d{6})\b",body)
            if m:
                code=m.group(1).replace("-","").replace(" ","")
                break
        box.logout()
        return code, None
    except Exception as exc:
        return None, str(exc)[:200]
async def shop_settings_ready_mail_test(request: Request):
    if not await _is_shop_admin_async(request):
        return JSONResponse({"ok":False},status_code=403)
    addr=request.query_params.get("email") or "wa001@yemenacc.bbroot.com"
    code,err=_yemenacc_fetch_code(addr)
    import os as _os
    return JSONResponse({"ok":err is None,"email":addr,"code_found":bool(code),"error":err,"host":_os.environ.get("YEMENACC_MAIL_HOST","")})

_READY_COUNTRIES={"+62":("🇮🇩","إندونيسيا","id"),"+1":("🇺🇸","أمريكا","us"),"+20":("🇪🇬","مصر","eg"),"+967":("🇾🇪","اليمن","ye"),"+966":("🇸🇦","السعودية","sa"),"+44":("🇬🇧","بريطانيا","gb"),"+49":("🇩🇪","ألمانيا","de"),"+33":("🇫🇷","فرنسا","fr"),"+91":("🇮🇳","الهند","in"),"+92":("🇵🇰","باكستان","pk"),"+880":("🇧🇩","بنغلاديش","bd"),"+234":("🇳🇬","نيجيريا","ng"),"+254":("🇰🇪","كينيا","ke"),"+212":("🇲🇦","المغرب","ma"),"+213":("🇩🇿","الجزائر","dz"),"+216":("🇹🇳","تونس","tn"),"+964":("🇮🇶","العراق","iq"),"+963":("🇸🇾","سوريا","sy"),"+962":("🇯🇴","الأردن","jo"),"+971":("🇦🇪","الإمارات","ae"),"+974":("🇶🇦","قطر","qa"),"+965":("🇰🇼","الكويت","kw"),"+968":("🇴🇲","عُمان","om"),"+973":("🇧🇭","البحرين","bh"),"+90":("🇹🇷","تركيا","tr"),"+7":("🇷🇺","روسيا","ru"),"+380":("🇺🇦","أوكرانيا","ua"),"+84":("🇻🇳","فيتنام","vn"),"+63":("🇵🇭","الفلبين","ph"),"+66":("🇹🇭","تايلاند","th"),"+60":("🇲🇾","ماليزيا","my"),"+65":("🇸🇬","سنغافورة","sg"),"+55":("🇧🇷","البرازيل","br"),"+52":("🇲🇽","المكسيك","mx"),"+54":("🇦🇷","الأرجنتين","ar"),"+56":("🇨🇱","تشيلي","cl"),"+57":("🇨🇴","كولومبيا","co"),"+27":("🇿🇦","جنوب أفريقيا","za")}
def _ready_country(phone):
    for code in sorted(_READY_COUNTRIES,key=len,reverse=True):
        if phone.startswith(code):
            return _READY_COUNTRIES[code]
    return ("🌍","دولة أخرى","xx")
async def _sync_ready_products():
    async with Database().session() as session:
        await _ready_table(session)
        rows=(await session.execute(text(
            "SELECT app,phone,price,cost FROM ready_accounts WHERE status='ready'"))).all()
        groups={}
        for app,phone,price,cost in rows:
            flag,country,cc=_ready_country(phone or "")
            key=(app,cc)
            groups.setdefault(key,{"flag":flag,"country":country,"n":0,"price":price,"cost":cost})
            groups[key]["n"]+=1
            if price: groups[key]["price"]=price
        num_id=(await session.execute(text(
            "SELECT id FROM suppliers WHERE api_url='local://numbers' ORDER BY id LIMIT 1"))).scalar()
        for (app,cc),g in groups.items():
            ext=f"own-ready-{app}-{cc}"
            name=f"{g['flag']} حساب واتساب جاهز - {g['country']}" if app=="whatsapp" else f"{g['flag']} حساب {app} جاهز - {g['country']}"
            desc="✅ حساب واتساب جاهز ومفعّل ومجرّب من عندنا قبل عرضه للبيع، بلا VPN وبلا تعقيد.\n\n📱 بعد الشراء يصلك الرقم مباشرة، أدخله في واتساب وسيظهر لك تلقائياً طلب كود التحقق عبر البريد، ثم ارجع إلى المتجر واضغط زر «جلب الكود» وسيظهر لك الكود.\n\n🔐 بعد التفعيل بنجاح ودخولك إلى واتساب، غيّر البريد وفعّل التحقق بخطوتين برمز خاص بك، ويصبح الحساب لك وحدك.\n\n⚠️ قواعد مهمة للمحافظة على الحساب:\n• لا تراسل من الرقم إلا بعد مرور 24 ساعة على تفعيله.\n• لا تدخل أي مجموعات إلا بعد 8 أيام.\n• تجنب الإرسال بكثرة وإرسال الصور والفيديوهات في البداية.\n• تجنب وضع صورة شخصية لمدة 5 أيام.\n• لا تنقل الرقم إلى واتساب آخر خلال أول 24 ساعة.\n• لا ترسل لأي رقم غير مسجل في هاتفك.\n• ممنوع استعمال الرقم للبنوك أو الاشتراكات المدفوعة أو أي استعمال غير قانوني، والحساب على مسؤولية صاحبه.\n\n⏱️ إذا لم يصلك كود التفعيل سيتم إلغاء الشراء بعد مرور 20 دقيقة وإعادة مبلغ الشراء إلى رصيدك في المحفظة، وعند وصول الكود يعتبر الشراء تم بنجاح."
            exists=(await session.execute(text(
                "SELECT id FROM supplier_products WHERE external_id=:e"),{"e":ext})).scalar()
            if exists:
                await session.execute(text(
                    "UPDATE supplier_products SET name=:n,description=:d,category=:c,"
                    "selling_price=:p,cost_price=:cost,stock=:stock,is_visible=TRUE,"
                    "is_available=TRUE,is_blocked=FALSE,show_in_local=TRUE,"
                    "display_supplier_id=:sup WHERE id=:i"),
                    {"n":name,"d":desc,"c":"حسابات واتساب جاهزة ومجربة",
                     "p":g["price"] or 0,"cost":g["cost"] or 0,"stock":g["n"],
                     "sup":num_id,"i":exists})
            else:
                await session.execute(text(
                    "INSERT INTO supplier_products(supplier_id,external_id,name,description,"
                    "category,cost_price,selling_price,currency,stock,is_unlimited,"
                    "is_available,is_visible,show_in_local,display_supplier_id) "
                    "VALUES(CAST(:sup AS INTEGER),:e,:n,:d,:c,:cost,:p,'USD',:stock,FALSE,TRUE,TRUE,TRUE,CAST(:sup AS INTEGER))"),
                    {"sup":num_id,"e":ext,"n":name,"d":desc,
                     "c":"حسابات واتساب جاهزة ومجربة","cost":g["cost"] or 0,
                     "p":g["price"] or 0,"stock":g["n"]})
        await session.execute(text(
            "INSERT INTO local_categories(name,parent,is_active,description) "
            "VALUES('حسابات واتساب جاهزة ومجربة','أرقام تفعيل لجميع التطبيقات',TRUE,"
            "'حسابات واتساب مفعّلة ومجرّبة من عندنا قبل عرضها، تدخل برقمك ويصلك كود التحقق على البريد بضغطة زر، بلا VPN وبلا تعقيد.') "
            "ON CONFLICT(name) DO UPDATE SET parent=EXCLUDED.parent,is_active=TRUE"))
        _exts = [f"own-ready-{a}-{c}" for (a, c) in groups]
        if _exts:
            await session.execute(text(
                "UPDATE supplier_products SET stock=0,is_visible=FALSE "
                "WHERE external_id LIKE 'own-ready-%' AND external_id <> ALL(:exts)"),
                {"exts": _exts})
        else:
            await session.execute(text(
                "UPDATE supplier_products SET stock=0,is_visible=FALSE "
                "WHERE external_id LIKE 'own-ready-%'"))
        await session.commit()
async def shop_settings_ready_sync_products(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    await _sync_ready_products()
    return RedirectResponse("/shop/settings/ready-accounts?saved=1", status_code=303)
async def shop_settings_ready_create(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form=await request.form()
    app=(form.get("app") or "whatsapp").strip()
    phone=re.sub(r"[^0-9+]","",(form.get("phone") or "").strip())
    pin=(form.get("pin") or "").strip() or _ready_pin()
    price=(form.get("price") or "").strip() or None
    cost=(form.get("cost") or "").strip() or None
    given_email=(form.get("email") or "").strip().lower() or None
    note=(form.get("note") or "").strip() or None
    if app not in _READY_APPS or len(phone)<8:
        return RedirectResponse(
            "/shop/settings/ready-accounts?error="+quote("اختر التطبيق وأدخل رقماً صحيحاً"),
            status_code=303)
    prefix=_READY_APPS[app][1]
    async with Database().session() as session:
        await _ready_table(session)
        dup=(await session.execute(text(
            "SELECT id FROM ready_accounts WHERE app=:a AND phone=:p"),
            {"a":app,"p":phone})).first()
        if dup:
            return RedirectResponse(
                "/shop/settings/ready-accounts?error="+quote("هذا الرقم موجود مسبقاً لهذا التطبيق"),
                status_code=303)
        if given_email:
            if "@" not in given_email:
                return RedirectResponse(
                    "/shop/settings/ready-accounts?error="+quote("البريد الاختياري غير صحيح"),
                    status_code=303)
            taken=(await session.execute(text(
                "SELECT id FROM ready_accounts WHERE email=:e"),
                {"e":given_email})).first()
            if taken:
                return RedirectResponse(
                    "/shop/settings/ready-accounts?error="+quote("هذا البريد مستخدم لحساب آخر"),
                    status_code=303)
            email=given_email
        else:
            emails=[r[0] for r in (await session.execute(text(
                "SELECT email FROM ready_accounts WHERE email LIKE :pat"),
                {"pat":prefix+"%@yemenacc.bbroot.com"})).all()]
            nums=[int(m.group(1)) for e in emails
                  if (m:=re.match(prefix+r"(\d+)@",e))]
            # wa001 is Fuad's first manually prepared account.
            nxt=max(nums+[1 if prefix=="wa" else 0])+1
            email=f"{prefix}{nxt:03d}@yemenacc.bbroot.com"
        await session.execute(text(
            "INSERT INTO ready_accounts(app,phone,email,pin,price,cost,note) "
            "VALUES(:a,:p,:e,:pin,:price,:cost,:note)"),
            {"a":app,"p":phone,"e":email,"pin":pin,"price":price,
             "cost":cost,"note":note})
        await session.commit()
    return RedirectResponse("/shop/settings/ready-accounts?saved=1",status_code=303)
async def shop_settings_ready_status(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form=await request.form()
    status=(form.get("status") or "").strip()
    if status in _READY_STATUS:
        async with Database().session() as session:
            await _ready_table(session)
            await session.execute(text(
                "UPDATE ready_accounts SET status=:s WHERE id=:i"),
                {"s":status,"i":request.path_params["acc_id"]})
            await session.commit()
        await _sync_ready_products()
    return RedirectResponse("/shop/settings/ready-accounts?saved=1",status_code=303)
async def shop_settings_ready_delete(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    async with Database().session() as session:
        await _ready_table(session)
        await session.execute(text(
            "DELETE FROM ready_accounts WHERE id=:i"),
            {"i":request.path_params["acc_id"]})
        await session.commit()
    await _sync_ready_products()
    return RedirectResponse("/shop/settings/ready-accounts?saved=1",status_code=303)



async def shop_settings_ready_edit(request: Request):
    if not await _is_shop_admin_async(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    acc_id=request.path_params["acc_id"]
    async with Database().session() as session:
        await _ready_table(session)
        if request.method=="POST":
            form=await request.form()
            await session.execute(text(
                "UPDATE ready_accounts SET phone=:p,pin=:pin,price=:price,"
                "cost=:cost,note=:note WHERE id=:i"),
                {"p":re.sub(r"[^0-9+]","",(form.get("phone") or "").strip()),
                 "pin":(form.get("pin") or "").strip(),
                 "price":(form.get("price") or "").strip() or None,
                 "cost":(form.get("cost") or "").strip() or None,
                 "note":(form.get("note") or "").strip() or None,"i":acc_id})
            await session.commit()
            await _sync_ready_products()
            return RedirectResponse("/shop/settings/ready-accounts?saved=1",status_code=303)
        r=(await session.execute(text(
            "SELECT id,app,phone,email,pin,status,price,note,cost "
            "FROM ready_accounts WHERE id=:i"),{"i":acc_id})).first()
        await session.commit()
    if not r:
        return RedirectResponse("/shop/settings/ready-accounts",status_code=303)
    account={"id":r[0],"app_label":_READY_APPS.get(r[1],(r[1],))[0],
             "phone":r[2],"email":r[3],"pin":r[4],"price":r[6] or "",
             "note":r[7] or "","cost":r[8] or ""}
    return templates.TemplateResponse(request,
        "shop/settings_ready_account_edit.html",
        {"auth":_shop_auth(request),"a":account,
         "yer_rate":str((await get_currency_rates()).get("usd_to_yer") or 535)})

shop_routes = [
    Route("/shop", shop_catalog, methods=["GET", "HEAD"]),
    Route("/robots.txt", shop_robots, methods=["GET", "HEAD"]),
    Route("/sitemap.xml", shop_sitemap, methods=["GET", "HEAD"]),
    Route("/shop/manifest.webmanifest", shop_pwa_manifest, methods=["GET"]),
    Route("/shop/sw.js", shop_pwa_sw, methods=["GET"]),
    Route("/shop/pwa-icon/{size:int}.png", shop_pwa_icon, methods=["GET"]),
    Route("/shop/_mon", shop_monitor_beacon, methods=["POST"]),
    Route("/shop/_ticker", shop_ticker_feed, methods=["GET"]),
    Route("/shop/translate", shop_translate, methods=["POST"]),
    Route("/shop/", _shop_slash_redirect, methods=["GET", "HEAD"]),
    Route("/shop/product/local/{sub_id:int}", shop_local_detail,
          methods=["GET", "HEAD"]),
    Route("/shop/product/supplier/{supplier_id:int}/{product_id:int}",
          shop_supplier_detail, methods=["GET", "HEAD"]),
    Route("/shop/folders/{supplier_id:int}", shop_folders,
          methods=["GET", "HEAD"]),
    Route("/shop/folders/{supplier_id:int}/{folder_id:int}", shop_folders,
          methods=["GET", "HEAD"]),
    Route("/favicon.ico", _favicon, methods=["GET", "HEAD"]),
    Route("/help-img/{name}", _help_img, methods=["GET", "HEAD"]),
    Route("/wallet-img/{name}", _wallet_img, methods=["GET", "HEAD"]),
    Route("/brand-img/{name}", _brand_img, methods=["GET", "HEAD"]),
    Route("/flags/{name}", _flag_img, methods=["GET", "HEAD"]),
    Route("/shop/auth/telegram", shop_auth_telegram, methods=["GET"]),
    Route("/shop/auth/logout", shop_auth_logout, methods=["GET"]),
    Route("/shop/login", shop_login, methods=["GET", "HEAD"]),
    Route("/shop/auth/email", shop_auth_email, methods=["POST"]),
    Route("/shop/auth/email/callback", shop_auth_email_callback, methods=["GET"]),
    Route("/shop/auth/google", shop_auth_google, methods=["GET"]),
    Route("/shop/auth/google/callback", shop_auth_google_callback, methods=["GET"]),
    Route("/shop/wallet", shop_wallet, methods=["GET", "HEAD"]),
    Route("/shop/wallet/topup-txid", shop_wallet_topup_txid, methods=["POST"]),
    Route("/shop/wallet/topup-photo", shop_wallet_topup_photo, methods=["POST"]),
    Route("/shop/orders", shop_orders, methods=["GET", "HEAD"]),
    Route("/shop/orders/supplier/{order_id:int}/smm-refresh", shop_order_smm_refresh, methods=["POST"]),
    Route("/shop/orders/supplier/{order_id:int}/sms-code", shop_order_sms_code, methods=["POST"]),
    Route("/shop/orders/supplier/{order_id:int}/sms-cancel", shop_order_sms_cancel, methods=["POST"]),
    Route("/shop/orders/supplier/{order_id:int}/sms-replace", shop_order_sms_replace, methods=["POST"]),
    Route("/shop/support", shop_support, methods=["GET", "HEAD"]),
    Route("/shop/offers", shop_offers, methods=["GET", "HEAD"]),
    Route("/shop/offers/badge", shop_offers_badge, methods=["GET"]),
    Route("/shop/offers/react", shop_offer_react, methods=["POST"]),
    Route("/shop/offers/click", shop_offer_click, methods=["POST"]),
    Route("/shop/offers/admin/product", shop_offers_admin_product,
          methods=["GET"]),
    Route("/shop/offers/admin/save", shop_offers_admin_save,
          methods=["POST"]),
    Route("/shop/offers/admin/action", shop_offers_admin_action,
          methods=["POST"]),
    Route("/shop/offers/img/{offer_id:int}", shop_offer_image,
          methods=["GET", "HEAD"]),
    Route("/shop/offers/{offer_id:int}", shop_offer_share,
          methods=["GET", "HEAD"]),
    Route("/shop/support/send", shop_support_send, methods=["POST"]),
    Route("/shop/support/send-image", shop_support_send_image, methods=["POST"]),
    Route("/shop/support/img/{msg_id:int}", shop_support_image, methods=["GET"]),
    Route("/shop/settings/support/reply-image", shop_settings_support_reply_image, methods=["POST"]),
    Route("/shop/support/messages", shop_support_messages, methods=["GET"]),
    Route("/shop/support/presence", shop_support_presence,
          methods=["GET", "POST"]),
    Route("/shop/support/react", shop_support_react, methods=["POST"]),
    Route("/shop/support/unread", shop_support_unread, methods=["GET"]),
    Route("/shop/support/push-key", shop_support_push_key,
          methods=["GET"]),
    Route("/shop/support/push-subscribe",
          shop_support_push_subscribe, methods=["POST"]),
    Route("/shop/support/push-unsubscribe",
          shop_support_push_unsubscribe, methods=["POST"]),
    Route("/shop/settings/support", shop_settings_support, methods=["GET"]),
    # Plain segment on purpose: {user_id:int} rejects the negative
    # ids of email customers (v207 Not Found); the handler validates
    # strictly with _parse_support_uid and stays admin-only.
    Route("/shop/settings/support/chat/{user_id}", shop_settings_support_chat, methods=["GET"]),
    Route("/shop/settings/support/presence", shop_settings_support_presence,
          methods=["GET", "POST"]),
    Route("/shop/settings/support/presence-list",
          shop_settings_support_presence_list, methods=["GET"]),
    Route("/shop/settings/support/reply", shop_settings_support_reply, methods=["POST"]),
    Route("/shop/settings/support/messages", shop_settings_support_messages, methods=["GET"]),
    Route("/shop/settings/support/block", shop_settings_support_block, methods=["POST"]),
    Route("/shop/settings/support/unblock", shop_settings_support_unblock, methods=["POST"]),
    Route("/shop/settings/support/pin", shop_settings_support_pin, methods=["POST"]),
    Route("/shop/settings/support/labels/create", shop_settings_support_label_create, methods=["POST"]),
    Route("/shop/settings/support/labels/delete", shop_settings_support_label_delete, methods=["POST"]),
    Route("/shop/settings/support/labels/edit", shop_settings_support_label_edit, methods=["POST"]),
    Route("/shop/settings/support/labels/toggle", shop_settings_support_label_toggle, methods=["POST"]),
    Route("/shop/settings/support/products", shop_settings_support_products, methods=["GET"]),
    Route("/shop/settings/support/send-product", shop_settings_support_send_product, methods=["POST"]),
    Route("/shop/settings/support/autoreplies", shop_settings_support_autoreplies, methods=["POST"]),
    Route("/shop/settings/support/canned", shop_settings_support_canned, methods=["POST"]),
    Route("/shop/settings/customers", shop_settings_customers, methods=["GET"]),
    Route("/shop/settings/customers/balance", shop_settings_customers_balance, methods=["POST"]),
    Route("/shop/settings/customers/block", shop_settings_customers_block, methods=["POST"]),
    Route("/shop/settings/customers/movements", shop_settings_customers_movements, methods=["GET"]),
    Route("/shop/settings/support/delete-conversation", shop_settings_support_delete_conversation, methods=["POST"]),
    Route("/shop/track/{token}", shop_track, methods=["GET", "HEAD"]),
    Route("/shop/buy/local/{sub_id:int}", shop_buy_local, methods=["POST"]),
    Route("/shop/buy/supplier/{supplier_id:int}/{product_id:int}", shop_buy_supplier, methods=["POST"]),
    Route("/shop/orders/local/{order_id:int}/data", shop_order_local_data, methods=["POST"]),
    Route("/shop/buy/local/{sub_id:int}/txid", shop_buy_local_txid, methods=["POST"]),
    Route("/shop/buy/supplier/{supplier_id:int}/{product_id:int}/txid", shop_buy_supplier_txid, methods=["POST"]),
    Route("/shop/buy/local/{sub_id:int}/photo", shop_buy_local_photo, methods=["POST"]),
    Route("/shop/buy/supplier/{supplier_id:int}/{product_id:int}/photo", shop_buy_supplier_photo, methods=["POST"]),
    Route("/shop/account", shop_account, methods=["GET", "HEAD"]),
    Route("/shop/link-bot", shop_link_bot, methods=["GET"]),
    Route("/shop/honeypot", shop_honeypot, methods=["GET"]),
    Route("/shop/rules", shop_rules, methods=["GET", "HEAD"]),
    Route("/shop/help", shop_help, methods=["GET", "HEAD"]),
    Route("/shop/settings", shop_settings, methods=["GET"]),
    Route("/shop/settings/login", shop_settings_login, methods=["GET"]),
    Route("/shop/settings/login", shop_settings_login_post, methods=["POST"]),
    Route("/shop/settings/logout", shop_settings_logout, methods=["POST"]),
    Route("/shop/settings/save", shop_settings_save, methods=["POST"]),
    Route("/shop/settings/sms-diag", shop_settings_sms_diag, methods=["GET"]),
    Route("/shop/settings/visibility", shop_settings_visibility, methods=["GET"]),
    Route("/shop/settings/transfer", shop_settings_transfer, methods=["GET", "POST"]),
    Route("/shop/settings/ready-accounts", shop_settings_ready_accounts, methods=["GET"]),
    Route("/shop/settings/ready-accounts/pin", shop_settings_ready_pin, methods=["GET"]),
    Route("/shop/settings/ready-accounts/mail-test", shop_settings_ready_mail_test, methods=["GET"]),
    Route("/shop/settings/ready-accounts/sync-products", shop_settings_ready_sync_products, methods=["POST"]),
    Route("/shop/settings/ready-accounts/create", shop_settings_ready_create, methods=["POST"]),
    Route("/shop/settings/ready-accounts/{acc_id:int}/status", shop_settings_ready_status, methods=["POST"]),
    Route("/shop/settings/ready-accounts/{acc_id:int}/delete", shop_settings_ready_delete, methods=["POST"]),
    Route("/shop/settings/ready-accounts/{acc_id:int}/edit", shop_settings_ready_edit, methods=["GET", "POST"]),
    Route("/shop/settings/transfer/data", shop_settings_transfer_data, methods=["GET"]),
    Route("/shop/settings/visibility/tree", shop_settings_visibility_tree, methods=["GET"]),
    Route("/shop/settings/visibility/products", shop_settings_visibility_products, methods=["GET"]),
    Route("/shop/settings/visibility/toggle", shop_settings_visibility_toggle, methods=["POST"]),
    Route("/shop/settings/visibility/bulk", shop_settings_visibility_bulk, methods=["POST"]),
    Route("/shop/settings/render-log", shop_settings_render_log, methods=["GET"]),
    Route("/shop/settings/sync/{supplier_id:int}", shop_settings_sync_supplier, methods=["POST"]),
    Route("/shop/settings/hero/add", shop_hero_add, methods=["POST"]),
    Route("/shop/settings/hero/interval", shop_hero_interval, methods=["POST"]),
    Route("/shop/settings/hero/{slide_id:int}/update", shop_hero_update, methods=["POST"]),
    Route("/shop/settings/hero/{slide_id:int}/delete", shop_hero_delete, methods=["POST"]),
    Route("/shop/settings/hero/{slide_id:int}/toggle", shop_hero_toggle, methods=["POST"]),
    Route("/shop/settings/hero/{slide_id:int}/move", shop_hero_move, methods=["POST"]),
    Route("/shop/hero-img/{slide_id:int}", shop_hero_img, methods=["GET", "HEAD"]),
]

# Apply the security headers to every shop route (fail-open: if route
# rebuilding ever fails, the shop keeps serving without them).
try:
    shop_routes = [
        Route(_r.path, _with_security_headers(_r.endpoint),
              methods=list(_r.methods))
        for _r in shop_routes
    ]
except Exception:
    logger.exception("security headers wrap failed; serving without")
