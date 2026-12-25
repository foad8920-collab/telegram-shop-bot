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
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
from urllib.parse import parse_qs, quote, urlencode

from sqlalchemy import func as sa_func
from sqlalchemy import desc, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import noload, selectinload
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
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

_DELIVERY_LABELS = {"codes": "أكواد", "invite": "دعوة", "manual": "يدوي"}

# Smart Arabic search normalization: alef forms -> ا, teh-marbuta -> ه,
# alef-maksura -> ي; diacritics (064B-0652, 0670) and tatweel (0640) stripped.
_AR_TRANSLATE = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"})
_DIACRITICS_RE = re.compile(r"[\u064b-\u0652\u0670\u0640]")


def _normalize_ar(text):
    """Normalize Arabic (and lowercase Latin) for search matching."""
    text = _DIACRITICS_RE.sub("", str(text or ""))
    text = text.translate(_AR_TRANSLATE)
    return " ".join(text.split()).lower()


# v91: search synonyms both ways (Arabic query finds Latin product
# names and vice versa).
_SEARCH_SYNONYMS = {
    "ببجي": ("pubg",), "pubg": ("ببجي",),
    "شدات": ("pubg", "uc"), "جواهر": ("freefire", "free fire"),
    "فري": ("freefire",), "روبلوكس": ("roblox",), "roblox": ("روبلوكس",),
    "فورتنايت": ("fortnite",), "fortnite": ("فورتنايت",),
    "كلاش": ("clash",), "جينشين": ("genshin",),
    "شات": ("chatgpt",), "جيميني": ("gemini",), "كلود": ("claude",),
    "كانفا": ("canva",), "كاب": ("capcut",), "سبوتيفاي": ("spotify",),
    "يوتيوب": ("youtube",), "تيك": ("tiktok",), "انستا": ("instagram",),
    "انستجرام": ("instagram",), "فيسبوك": ("facebook",),
    "واتساب": ("whatsapp",), "تيليجرام": ("telegram",),
    "تليجرام": ("telegram",), "نجوم": ("stars",), "بريميوم": ("premium",),
    "متابعين": ("followers",), "مشاهدات": ("views",),
    "ألعاب": ("games", "game"), "العاب": ("games", "game"),
    "شحن": ("topup", "recharge", "charge"),
}


def _matches_query(name, description_full, tokens):
    hay = _normalize_ar((name or "") + " " + (description_full or ""))
    for t in tokens:
        if t in hay:
            continue
        if any(_normalize_ar(syn) in hay
               for syn in _SEARCH_SYNONYMS.get(t, ())):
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
    """Plain 'YYYY-MM-DD HH:MM' or None. Stored datetimes are tz-aware."""
    if not dt:
        return None
    try:
        return dt.strftime("%Y-%m-%d %H:%M")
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


def _supplier_prices(selling_price, rates):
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
        return {
            "usd": f"${prices['usd']}",
            "sar": f"{prices['sar']} ريال سعودي",
            "yer": f"{prices['yer']} ريال يمني",
        }
    except Exception:
        return {"usd": f"${selling_price}", "sar": None, "yer": None}


def _supplier_stock(prod):
    """Mirror supplier_products.py:511,514-517 (available + stock text)."""
    stock = int(prod.stock or 0)
    available = bool(prod.is_available) and (bool(prod.is_unlimited) or stock > 0)
    if not available:
        return {"state": "out", "badge": "غير متوفر", "ribbon": None,
                "stock_text": "نفدت الكمية"}
    if prod.is_unlimited:
        return {"state": "ok", "badge": "غير محدود", "ribbon": None,
                "stock_text": "غير محدود"}
    ribbon = "مخزون قليل" if stock <= LOW_STOCK_MAX else None
    return {"state": "low" if ribbon else "ok", "badge": f"المتوفر {stock}",
            "ribbon": ribbon, "stock_text": f"المتوفر {stock}"}


def _local_stock(qty):
    """Mirror shop_and_goods.py:620-631 (sellable_quantity > 0 = available)."""
    qty = int(qty or 0)
    if qty <= 0:
        return {"state": "out", "badge": "غير متوفر", "ribbon": None,
                "stock_text": "نفدت الكمية"}
    ribbon = "مخزون قليل" if qty <= LOW_STOCK_MAX else None
    return {"state": "low" if ribbon else "ok", "badge": f"المتوفر {qty}",
            "ribbon": ribbon, "stock_text": f"المتوفر {qty}"}


# v73: brand logo fallback by product name when the supplier has no
# image. Logos live in bot/web/static/brands/<slug>.png and are served
# by _brand_img; a missing file 404s and templates hide the img,
# leaving the letter badge. No external fetching.
_BRANDS = (
    (("gemini", "جيميني"), "gemini"),
    (("chatgpt", "openai", "شات جي بي تي"), "chatgpt"),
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
    (("google", "جوجل", "gmail", "جيميل"), "google"),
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
    rows = (await session.execute(
        select(SupplierProduct)
        .where(
            SupplierProduct.supplier_id.in_(supplier_ids),
            SupplierProduct.is_visible == True,  # noqa: E712
            SupplierProduct.selling_price > 0,
            SupplierProduct.external_id.like("sms-%"),
        )
        .order_by(SupplierProduct.selling_price.asc(),
                  SupplierProduct.id.asc())
    )).scalars().all()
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


def _supplier_card(prod, rates, supplier_name):
    return {
        "kind": "supplier",
        "id": prod.id,
        "supplier_id": prod.supplier_id,
        "supplier_name": supplier_name,
        "name": _display_product_name(prod.name),
        "_external_id": getattr(prod, "external_id", "") or "",
        "category": prod.category or "",
        "description": _shorten(_clean_description(_display_product_name(prod.description)), 160),
        "description_full": _clean_description(_display_product_name(prod.description or "")),
        "image_url": (
            prod.image_url
            if isinstance(prod.image_url, str) and prod.image_url.startswith("http")
            else _brand_img_url(prod.name)
        ),
        "prices": _supplier_prices(prod.selling_price, rates),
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
    """v92: مجانية services + خدمات أخرى category hidden fully."""
    return ("مجاني" in str(card.get("name") or "")
            or "خدمات أخرى" in str(card.get("category") or ""))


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
        if name.startswith(query):
            return 0
        if any(w.startswith(t)
               for w in name.split() for t in tokens):
            return 1
        if all(t in name for t in tokens):
            return 2
        return 3

    def key(card):
        # v77: name relevance outranks availability, so a
        # description-only match never sits above a name match.
        out = card.get("stock", {}).get("state") == "out"
        return (rel_of(card), 1 if out else 0)

    ranked = sorted(cards, key=key)
    # v77: with enough name matches, description-only results are
    # noise (Gemini search pulling Coursera/APPLE TV); drop them.
    if sum(1 for c in ranked if rel_of(c) < 3) >= 3:
        ranked = [c for c in ranked if rel_of(c) < 3]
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


async def shop_catalog(request: Request):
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
    tokens = _normalize_ar(q).split() if q else []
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
    if section != "local":
        section = ""
    try:
        page = int(request.query_params.get("page") or "1")
    except ValueError:
        page = 1
    page = max(1, page)

    # Any search/filter/sort -> flat paginated list; otherwise grouped view.
    flat = bool(q or supplier_id is not None or category_filter or sort
                or available_only or section)

    rates = await get_currency_rates()
    local_items, moved_items, supplier_groups, suppliers, categories = [], [], [], [], []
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
            sup_res = await session.execute(
                select(Supplier)
                .where(Supplier.is_active == True)  # noqa: E712
                .order_by(Supplier.sort_order, Supplier.id)
            )
            suppliers = [
                {"id": s.id, "name": s.display_name or s.name,
                 "is_local": (s.api_url or "").startswith("local://")}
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

            # Distinct categories actually present (for the filter dropdown).
            cat_local = await session.execute(
                select(LocalSubscription.category)
                .where(LocalSubscription.is_active == True)  # noqa: E712
                .distinct()
            )
            cat_sup = await session.execute(
                select(SupplierProduct.category)
                .where(
                    SupplierProduct.is_visible == True,  # noqa: E712
                    SupplierProduct.category.is_not(None),
                )
                .distinct()
            )
            categories = sorted(
                {c for (c,) in cat_local.all() if c}
                | {c for (c,) in cat_sup.all() if c}
            )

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
                    for sub in (await session.execute(local_q)).scalars().all():
                        cards.append(_local_card(sub, rates))

                    # --- Supplier products moved to local (shop_and_goods.py:668-673).
                    moved_q = (
                        select(SupplierProduct)
                        .where(
                            SupplierProduct.show_in_local == True,  # noqa: E712
                            SupplierProduct.is_visible == True,  # noqa: E712
                            SupplierProduct.selling_price > 0,
                        )
                        .order_by(SupplierProduct.id)
                        .limit(_SEARCH_LIMIT)
                    )
                    if category_filter:
                        moved_q = moved_q.where(
                            SupplierProduct.category == category_filter)
                    for prod in (await session.execute(moved_q)).scalars().all():
                        cards.append(_supplier_card(
                            prod, rates, supplier_names.get(prod.supplier_id)))

                if section != "local":
                    # --- Supplier store (one query, all suppliers or one).
                    sup_q = (
                        select(SupplierProduct)
                        .where(
                            SupplierProduct.is_visible == True,  # noqa: E712
                            SupplierProduct.show_in_local == False,  # noqa: E712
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
                        sup_q = sup_q.where(
                            SupplierProduct.supplier_id == supplier_id)
                    if category_filter:
                        sup_q = sup_q.where(
                            SupplierProduct.category == category_filter)
                    for prod in (await session.execute(sup_q)).scalars().all():
                        cards.append(_supplier_card(
                            prod, rates, supplier_names.get(prod.supplier_id)))

                cards = [c for c in cards if not _is_hidden_card(c)]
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
                    select(SupplierProduct)
                    .where(
                        SupplierProduct.show_in_local == True,  # noqa: E712
                        SupplierProduct.is_visible == True,  # noqa: E712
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
                    for p in (await session.execute(moved_q)).scalars().all()
                ]
                await _renumber_server_cards(session, combined)
                combined = _available_first(
                    [c for c in combined if not _is_hidden_card(c)])
                has_more_local = len(combined) > PAGE_SIZE
                local_items = combined[:PAGE_SIZE]

                for sup in suppliers:
                    prod_q = (
                        select(SupplierProduct)
                        .where(
                            SupplierProduct.supplier_id == sup["id"],
                            SupplierProduct.is_visible == True,  # noqa: E712
                            SupplierProduct.show_in_local == False,  # noqa: E712
                            SupplierProduct.selling_price > 0,
                        )
                        .order_by(
                            SupplierProduct.is_available.desc(),
                            SupplierProduct.selling_price.asc(),
                        )
                        .limit(_GROUP_LIMIT)
                    )
                    prods = (await session.execute(prod_q)).scalars().all()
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
             "local_items": [], "moved_items": [], "supplier_groups": [],
             "suppliers": [], "categories": [], "q": q,
             "supplier_filter": supplier_id, "category_filter": "",
             "sort": "", "section": "", "available_only": available_only,
             "search_error": search_error, "flat": flat, "flat_items": [],
             "pagination": None, "has_more_local": False, "auth": _shop_auth(request), **ui,
             "service_buttons": service_buttons, "hero_slides": [],
             "hero_interval": 5},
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
         "local_items": local_items, "moved_items": moved_items,
         "supplier_groups": supplier_groups, "suppliers": suppliers,
         "categories": categories, "q": q, "supplier_filter": supplier_id,
         "category_filter": category_filter, "sort": sort, "section": section,
         "available_only": available_only, "search_error": search_error,
         "flat": flat, "flat_items": flat_items, "pagination": pagination,
         "has_more_local": has_more_local, "auth": auth, "ticker_items": ticker_items, **ui,
         "service_buttons": service_buttons, "hero_slides": hero_slides,
         "hero_interval": hero_interval},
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
    rates = await get_currency_rates()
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
            description = (sub.description or "لا يوجد وصف.").strip()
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
        request, "shop/detail.html", {"title": title, "item": item, "error": _buy_error_text(request), "auth": auth, **ui},
    )


async def shop_supplier_detail(request: Request):
    try:
        supplier_id = int(request.path_params["supplier_id"])
        product_id = int(request.path_params["product_id"])
    except (KeyError, TypeError, ValueError):
        return _not_found(request, "المنتج غير موجود.")
    rates = await get_currency_rates()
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
            sup = await session.get(Supplier, supplier_id)
            supplier_name = (sup.display_name or sup.name) if sup is not None else ""
            description = _clean_description((prod.description or "").strip())
            # v70: same delivery-time notice as the bot (v69), site detail.
            if str(getattr(prod, "external_id", "") or "").startswith("smm-"):
                _notice = (
                    "⏳ ملاحظة مهمة: يبدأ تنفيذ الطلب عادة خلال دقائق، وقد "
                    "يستغرق اكتماله حتى 24 ساعة حسب ضغط الطلبات وحالة "
                    "الخدمة. يرجى عدم تكرار الطلب على نفس الرابط أثناء التنفيذ."
                )
                description = (description + "\n\n" if description else "") + _notice
            is_visible = bool(prod.is_visible)
            item = _supplier_card(prod, rates, supplier_name)
            item["description"] = (
                _display_product_name(description) or "لا يوجد وصف.")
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
        {"title": item["name"], "item": item, "error": _buy_error_text(request), "auth": auth, **ui},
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
            if sup is None or not sup.is_active:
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
    except Exception:
        logger.exception("shop telegram login failed")
        return _not_found(request, "تعذّر تسجيل الدخول. حاول لاحقاً.")
    resp = RedirectResponse(url="/shop", status_code=302)
    token = _auth_signer().dumps({"tid": tid, "name": verified["name"]})
    resp.set_cookie(
        _AUTH_COOKIE, token, max_age=_AUTH_MAX_AGE, path="/",
        httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax",
    )
    _monitor_site({"telegram_id": tid, "name": verified["name"]}, "سجّل دخول للموقع عبر تليجرام" + _guest_suffix(request), username=request.query_params.get("username"))
    return resp


async def shop_auth_logout(request: Request):
    auth = _shop_auth(request)
    _monitor_site(auth, "سجّل خروج من الموقع")
    resp = RedirectResponse(url="/shop", status_code=302)
    resp.delete_cookie(_AUTH_COOKIE, path="/")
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


def _login_redirect(tid, name):
    resp = RedirectResponse(url="/shop", status_code=302)
    resp.set_cookie(
        _AUTH_COOKIE, _issue_auth_cookie(tid, name), max_age=_AUTH_MAX_AGE, path="/",
        httponly=True, secure=EnvKeys.session_cookie_secure(), samesite="lax",
    )
    return resp


async def _find_or_create_email_user(session, email):
    """Find the users row for an email, or create one (negative telegram_id)."""
    email = (email or "").strip().lower()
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


async def _site_settings_dict(session):
    await _ensure_site_tables(session)
    rows = (await session.execute(
        text("SELECT name, value FROM site_settings"))).all()
    d = {"maintenance_mode": "0", "maintenance_message": "",
         "maintenance_preset": "custom",
         "announcement_text": "", "ticker_enabled": "1",
         "visitor_total": "0", "visitor_today": "0",
         "visitor_today_date": "", "visitor_show": "0", "hero_interval": "5"}
    for name, value in rows:
        if name in d:
            d[name] = value if value is not None else ""
    return d


async def _set_site_setting(session, name, value):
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
    settings = await _site_settings_dict(session)
    total = _safe_int(settings.get("visitor_total"))
    today_count = _safe_int(settings.get("visitor_today"))
    if settings.get("visitor_today_date") != today:
        today_count = 0
    await _set_site_setting(session, "visitor_total", str(total + 1))
    await _set_site_setting(session, "visitor_today", str(today_count + 1))
    await _set_site_setting(session, "visitor_today_date", today)


async def _service_buttons(session):
    await _ensure_site_tables(session)
    rows = (await session.execute(
        text("SELECT label, query FROM site_service_buttons "
             "WHERE is_active = 1 ORDER BY sort_order, id"))).all()
    return [{"label": r[0], "query": r[1]} for r in rows]


async def _replace_service_buttons(session, pairs):
    await session.execute(text("DELETE FROM site_service_buttons"))
    for i, (label, query) in enumerate(pairs):
        await session.execute(
            text("INSERT INTO site_service_buttons (label, query, sort_order, is_active) "
                 "VALUES (:label, :query, :so, 1)"),
            {"label": label, "query": query, "so": i})


# --- Hero ad slider (v87): up to 6 images on the shop front page. ---
HERO_MAX_SLIDES = 6
HERO_MAX_IMAGE_BYTES = 3 * 1024 * 1024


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
    rows = (await session.execute(text(
        "SELECT id, title, link_url, duration_sec, is_active "
        "FROM site_hero_slides " + where +
        "ORDER BY sort_order, id LIMIT 6"))).all()
    return [{"id": r[0], "title": r[1] or "", "link_url": r[2] or "",
             "duration_sec": _clamp_hero_duration(r[3]),
             "is_active": r[4]} for r in rows]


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
    try:
        settings = await _site_settings_dict(session)
    except Exception:
        return None  # fail-open: a settings read error never stops the shop
    if settings.get("maintenance_mode") == "1" and not _is_shop_admin(request):
        return templates.TemplateResponse(request, "shop/maintenance.html", {
            "message": _maintenance_text(settings),
        })
    return None


async def _maintenance_block(request):
    """v86: hard block for buy/topup POSTs during maintenance (fail-open)."""
    if _is_shop_admin(request):
        return None
    try:
        async with Database().session() as session:
            settings = await _site_settings_dict(session)
    except Exception:
        return None
    if settings.get("maintenance_mode") != "1":
        return None
    msg = _maintenance_text(settings)
    if "/photo" in request.url.path or "topup" in request.url.path:
        return JSONResponse({"ok": False, "error": msg}, status_code=503)
    return templates.TemplateResponse(request, "shop/maintenance.html",
                                      {"message": msg}, status_code=503)


async def shop_settings(request: Request):
    if not _is_shop_admin(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    async with Database().session() as session:
        settings = await _site_settings_dict(session)
        rows = (await session.execute(
            text("SELECT label, query, is_active FROM site_service_buttons "
                 "ORDER BY sort_order, id"))).all()
        buttons = [{"label": r[0], "query": r[1], "is_active": r[2]} for r in rows]
        hero_slides = await _hero_slides(session, active_only=False)
    _hero_errors = {
        "full": "وصلت للحد الأقصى: 5 صور. احذف صورة أولاً.",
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
    if _is_shop_admin(request):
        return RedirectResponse("/shop/settings", status_code=303)
    return templates.TemplateResponse(request, "shop/settings_login.html", {
        "auth": _shop_auth(request),
        "error": "",
        "next": request.query_params.get("next") or "",
    })


async def shop_settings_login_post(request: Request):
    form = await request.form()
    username = (form.get("username") or "").strip()
    password = form.get("password") or ""
    pw = _shop_admin_password()
    ok = bool(pw) and hmac.compare_digest(
        username.encode("utf-8"), _shop_admin_user().encode("utf-8")) \
        and hmac.compare_digest(password.encode("utf-8"), pw.encode("utf-8"))
    if ok:
        dest = (form.get("next") or "").strip()
        if not dest.startswith("/shop/settings"):
            dest = "/shop/settings"
        resp = RedirectResponse(dest, status_code=303)
        resp.set_cookie("shop_admin", _shop_admin_cookie_value(),
                        max_age=30 * 24 * 3600, httponly=True,
                        secure=EnvKeys.session_cookie_secure(),
                        samesite="lax", path="/shop")
        return resp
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
    if not _is_shop_admin(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form = await request.form()
    maintenance_mode = "1" if "maintenance_enabled" in form else "0"
    ticker_enabled = "1" if "ticker_enabled" in form else "0"
    visitor_show = "1" if "visitor_show" in form else "0"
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
        await _replace_service_buttons(session, pairs)
        await session.commit()
    return RedirectResponse("/shop/settings?saved=1", status_code=303)


def _hero_redirect(error=""):
    url = "/shop/settings?tab=hero&saved=1"
    if error:
        url = "/shop/settings?tab=hero&hero_error=" + error
    return RedirectResponse(url, status_code=303)


async def shop_hero_add(request: Request):
    if not _is_shop_admin(request):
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
    async with Database().session() as session:
        await _ensure_site_tables(session)
        count = (await session.execute(
            text("SELECT COUNT(*) FROM site_hero_slides"))).scalar() or 0
        if count >= HERO_MAX_SLIDES:
            return _hero_redirect("full")
        next_order = (await session.execute(text(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM site_hero_slides"
        ))).scalar() or 0
        await session.execute(text(
            "INSERT INTO site_hero_slides "
            "(image, mime, title, link_url, duration_sec, sort_order, is_active) "
            "VALUES (:image, :mime, :title, :link, :dur, :so, 1)"),
            {"image": data, "mime": mime,
             "title": (form.get("title") or "").strip()[:120],
             "link": _clean_hero_link(form.get("link_url")),
             "dur": _clamp_hero_duration(form.get("duration_sec")),
             "so": next_order})
        await session.commit()
    return _hero_redirect()


async def shop_hero_update(request: Request):
    if not _is_shop_admin(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form = await request.form()
    async with Database().session() as session:
        await _ensure_site_tables(session)
        await session.execute(text(
            "UPDATE site_hero_slides SET title = :title, link_url = :link, "
            "duration_sec = :dur, is_active = :active WHERE id = :id"),
            {"title": (form.get("title") or "").strip()[:120],
             "link": _clean_hero_link(form.get("link_url")),
             "dur": _clamp_hero_duration(form.get("duration_sec")),
             "active": 1 if "is_active" in form else 0,
             "id": request.path_params["slide_id"]})
        await session.commit()
    return _hero_redirect()


async def shop_hero_delete(request: Request):
    if not _is_shop_admin(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        await session.execute(
            text("DELETE FROM site_hero_slides WHERE id = :id"),
            {"id": request.path_params["slide_id"]})
        await session.commit()
    return _hero_redirect()


async def shop_hero_move(request: Request):
    if not _is_shop_admin(request):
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
    if not _is_shop_admin(request):
        return RedirectResponse("/shop/settings/login", status_code=303)
    form = await request.form()
    interval = _clamp_hero_duration(form.get("hero_interval"), allow_zero=False)
    async with Database().session() as session:
        await _ensure_site_tables(session)
        await _set_site_setting(session, "hero_interval", str(interval))
        await session.commit()
    return _hero_redirect()


async def shop_hero_img(request: Request):
    try:
        async with Database().session() as session:
            await _ensure_site_tables(session)
            row = (await session.execute(text(
                "SELECT image, mime FROM site_hero_slides WHERE id = :id"),
                {"id": request.path_params["slide_id"]})).first()
    except Exception:
        logger.debug("hero image failed", exc_info=True)
        row = None
    if not row:
        return Response(status_code=404)
    return Response(content=bytes(row[0]), media_type=row[1] or "image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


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
    except Exception:
        logger.exception("shop magic-link login failed")
        return _login_page(request, error="تعذّر تسجيل الدخول. حاول لاحقاً.")
    _monitor_site({"telegram_id": user.telegram_id, "name": email.split("@")[0]}, "سجّل دخول للموقع عبر الإيميل" + _guest_suffix(request))
    return _login_redirect(user.telegram_id, email.split("@")[0])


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
    except Exception:
        logger.exception("shop google login failed")
        return _login_page(request, error="تعذّر تسجيل الدخول. حاول لاحقاً.")
    _monitor_site({"telegram_id": user.telegram_id, "name": name}, "سجّل دخول للموقع عبر جوجل" + _guest_suffix(request))
    return _login_redirect(user.telegram_id, name)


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
        if value:
            _rows.append({"label": "", "value": value})
            _seen.add(value)
        for _line in _rest:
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
        out.append({
            "id": m.id,
            "name": m.name,
            "kind": kind,
            "copyable": value,
            "rest_lines": _rest,
            "copy_rows": _rows,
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
    return templates.TemplateResponse(request, "shop/wallet.html", ctx)


async def shop_wallet_topup_txid(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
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
    if _shop_bot is None:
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
_SUPPLIER_TELEGRAM_BOTS = {1: "stackvault_bot", 2: "Pandora_Digital_bot", 6: "storeBatmanBot"}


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


def _clean_target_url(value):
    """SMM target link from the buy form; plain text, capped (v75)."""
    return str(value or "").strip()[:500]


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
            "زمن التسليم: يبدأ التنفيذ عادة خلال دقائق، وقد يستغرق اكتماله حتى 24 ساعة.",
            "ما نحتاجه منك: رابط الحساب أو المنشور المستهدف، وكمية لا تقل عن الحد الأدنى للخدمة.",
            "الضمان: يُنفَّذ الطلب على الرابط المدخل؛ تأكد من صحة الرابط وأنه عام قبل الشراء، ولا تكرر الطلب على نفس الرابط أثناء التنفيذ.",
        ]
    else:
        summary["lines"] = [
            "ماذا تستلم: " + (f"اشتراكاً بطريقة التسليم: {delivery_label}." if delivery_label else "المنتج كما هو موصوف في عرض المنتج أسفل هذا الملخص."),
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


def _supplier_unit_price(prod):
    """Per-single-unit selling price (v77).

    SMM selling_price is stored PER 1000 (bot_rise price_per_1000_usd
    with margin applied in sync), so one follower/view costs
    selling_price / 1000. Every other product sells per piece.
    """
    price = Decimal(str(prod.selling_price))
    return price / Decimal(1000) if _is_smm_product(prod) else price


def _supplier_cost_unit(prod):
    """Per-single-unit cost price; SMM cost is also stored per 1000."""
    cost = Decimal(str(getattr(prod, "cost_price", None) or 0))
    return cost / Decimal(1000) if _is_smm_product(prod) else cost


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
    "انستجرام": "instagram",
    "فيسبوك": "facebook",
    "تيك توك": "tiktok",
    "يوتيوب": "youtube",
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
    _div = Decimal(1000) if _is_smm else Decimal(1)
    return {
        "url": f"/shop/buy/supplier/{prod.supplier_id}/{prod.id}",
        "max_qty": 999999 if _is_smm else (999 if prod.is_unlimited else stock),
        "min_qty": _min_qty,
        "default_qty": _min_qty,
        "is_smm": _is_smm,
        "unit_usd": str(Decimal(str(prod.selling_price)) / _div),
        "unit_sar": str(Decimal(str(prices["sar"])) / _div),
        "unit_yer": str(Decimal(int(prices["yer"])) / _div),
        "delivery_type": None,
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

def _buy_redirect(url):
    """POST-redirect-GET: 303 so the browser re-issues the redirect as GET.

    A 307 keeps the POST and /shop/orders (and /shop/login, detail pages)
    only accept GET, so the browser gets 405 Method Not Allowed even
    though the purchase itself succeeded.
    """
    return RedirectResponse(url, status_code=303)

async def shop_buy_local(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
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
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {sub_name} ×{qty} — ${total:.2f} (رصيد)")
    return _buy_redirect(f"/shop/orders?bought=local:{order_id}")

async def shop_buy_supplier(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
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
            if not _sellable_price(product.selling_price):
                return _fail("not_found")
            unit, total = _supplier_order_total(product, qty)
            balance = Decimal(str(user.balance or 0))
            if balance < total:
                return _fail("insufficient")
            if not product.is_unlimited and int(product.stock or 0) < qty:
                return _fail("out_of_stock")
            user.balance = balance - total
            session.add(Operations(user_id=tid, operation_value=-total))
            if not product.is_unlimited:
                product.stock = max(0, int(product.stock or 0) - qty)
            order = SupplierOrder(
                supplier_id=product.supplier_id,
                user_id=tid,
                product_id=product_id,
                quantity=qty,
                cost_price=product.cost_price,
                selling_price=unit,
                profit=(unit - _supplier_cost_unit(product)) * qty,
                status="pending",
                response_data={
                    "payment_method": "balance",
                    "target_url": target_url,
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
        bot_handle = _SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
        if bot_handle:
            rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=f"https://t.me/{bot_handle}")])
        rows.append([InlineKeyboardButton(text="📤 إرسال الاشتراك للعميل", callback_data=f"sb_send_content:{order_id}")])
        rows.append([InlineKeyboardButton(text="❌ رفض الطلب", callback_data=f"sb_reject:{order_id}")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    except Exception:
        logger.warning("shop buy supplier: keyboard build failed", exc_info=True)
    await _notify_buy_admins(admin_text, keyboard)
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
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {sub_name} ×{qty} — ${total:.2f} ({pm_name})")
    return _buy_redirect(f"/shop/orders?bought=local:{order_id}")


async def shop_buy_supplier_txid(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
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
        product_id = int(request.path_params["product_id"])
    except (KeyError, TypeError, ValueError):
        return _buy_redirect("/shop")
    try:
        body = await request.body()
        data = parse_qs(body.decode("utf-8", "replace"))
        qty = int((data.get("qty") or ["1"])[0])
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
            if not _sellable_price(product.selling_price):
                return _fail("not_found")
            pm = await session.get(PaymentMethod, method_id)
            if pm is None or not pm.is_active:
                return _fail("failed")
            kind = classify_txid_method(pm.name or "")
            if not kind:
                return _fail("failed")
            unit, total = _supplier_order_total(product, qty)
            if not product.is_unlimited and int(product.stock or 0) < qty:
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
            if product is None or product.supplier_id != supplier_id:
                return _fail("not_found")
            if not product.is_unlimited and int(product.stock or 0) < qty:
                return _fail("out_of_stock")
            session.add(VerifiedTransaction(
                txid=txid, method=kind, user_id=tid,
                amount_usd=received_2dp, used_for="supplier_buy",
            ))
            if not product.is_unlimited:
                product.stock = max(0, int(product.stock or 0) - qty)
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
        bot_handle = _SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
        if bot_handle:
            rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=f"https://t.me/{bot_handle}")])
        rows.append([InlineKeyboardButton(text="📤 إرسال الاشتراك للعميل", callback_data=f"sb_send_content:{order_id}")])
        rows.append([InlineKeyboardButton(text="❌ رفض الطلب", callback_data=f"sb_reject:{order_id}")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    except Exception:
        logger.warning("shop buy supplier txid: keyboard build failed", exc_info=True)
    await _notify_buy_admins(admin_text, keyboard)
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {product_name} ×{qty} — ${total:.2f} ({pm_name})")
    return _buy_redirect(f"/shop/orders?bought=supplier:{order_id}")


async def shop_buy_local_photo(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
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
    except Exception:
        logger.exception("shop buy local photo pre-check failed")
        return JSONResponse({"ok": False, "error": "حدث خطأ غير متوقع — حاول لاحقاً."}, status_code=500)
    if _shop_bot is None:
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
    _monitor_site(auth, "أنشأ طلب شراء في الموقع", target=f"طلب #{order_id} — {sub_name} ×{qty} — ${total:.2f} ({pm_name})")
    return JSONResponse({"ok": True, "order_id": order_id, "kind": "local"})


async def shop_buy_supplier_photo(request: Request):
    _maint = await _maintenance_block(request)
    if _maint is not None:
        return _maint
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
        product_id = int(request.path_params["product_id"])
    except (KeyError, TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "المنتج غير موجود."}, status_code=400)
    try:
        payload = await request.json()
        method_id = int(payload.get("method_id") or 0)
        qty = int(payload.get("qty") or 1)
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
            if not _sellable_price(product.selling_price):
                return JSONResponse({"ok": False, "error": "المنتج غير موجود."}, status_code=400)
            pm = await session.get(PaymentMethod, method_id)
            if pm is None or not pm.is_active:
                return JSONResponse({"ok": False, "error": "طريقة الدفع غير موجودة."}, status_code=400)
            if classify_txid_method(pm.name or ""):
                return JSONResponse({"ok": False, "error": "هذه الطريقة تُدفع برقم العملية (TxID) لا بصورة."}, status_code=400)
            unit, total = _supplier_order_total(product, qty)
            if not product.is_unlimited and int(product.stock or 0) < qty:
                return JSONResponse({"ok": False, "error": "الكمية المطلوبة لم تعد متوفرة."}, status_code=400)
            prices = convert_price(product.selling_price, rates)
            _div = Decimal(1000) if _is_smm_product(product) else Decimal(1)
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
    except Exception:
        logger.exception("shop buy supplier photo pre-check failed")
        return JSONResponse({"ok": False, "error": "حدث خطأ غير متوقع — حاول لاحقاً."}, status_code=500)
    if _shop_bot is None:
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
                    "target_url": target_url,
                },
            )
            session.add(order)
            await session.commit()
            await session.refresh(order)
            order_id = order.id
    except Exception:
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
        bot_handle = _SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
        if bot_handle:
            rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=f"https://t.me/{bot_handle}", style="primary")])
        rows.append([InlineKeyboardButton(text="📤 إرسال الاشتراك للعميل", callback_data=f"sb_send_content:{order_id}", style="success")])
        rows.append([InlineKeyboardButton(text="❌ رفض الطلب", callback_data=f"sb_reject:{order_id}", style="danger")])
        keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    except Exception:
        logger.warning("shop buy supplier photo: keyboard build failed", exc_info=True)
        try:
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            rows = []
            bot_handle = _SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
            if bot_handle:
                rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=f"https://t.me/{bot_handle}")])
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


async def shop_orders(request: Request):
    """Real orders page: local + supplier orders, newest first."""
    auth = _shop_auth(request)
    if auth is None:
        return RedirectResponse("/shop")
    tid = auth["telegram_id"]
    rates = await get_currency_rates()
    bought = (request.query_params.get("bought") or "").strip()
    bought_id = bought.split(":", 1)[1] if ":" in bought else None
    error = _BUY_ERROR_AR.get("data") if request.query_params.get("err") == "data" else None
    async with Database().session() as session:
        auth = await _auth_with_balance(session, auth, rates)
        resp = await _maintenance_response(request, session)
        if resp is not None:
            return resp
        ui = await _site_ui_ctx(session)
        local_rows = (await session.execute(
            select(LocalSubscriptionOrder).where(LocalSubscriptionOrder.user_id == tid)
            .order_by(desc(LocalSubscriptionOrder.created_at)).limit(20)
        )).scalars().all()
        sup_rows = (await session.execute(
            select(SupplierOrder).where(SupplierOrder.user_id == tid)
            .order_by(desc(SupplierOrder.created_at)).limit(20)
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
            total = (Decimal(str(o.selling_price or 0)) * int(o.quantity or 0)).quantize(Decimal("0.01"))
            _sup_st = o.status or "pending"
            _sup_rd = o.response_data if isinstance(o.response_data, dict) else {}
            _sup_pm = _sup_rd.get("payment_method") or "balance"
            if _sup_pm == "txid":
                _sup_kind = classify_txid_method(_sup_rd.get("payment_method_name") or "")
                _sup_pm = "binance" if _sup_kind == "binance_pay" else "crypto" if _sup_kind == "tron_usdt" else "txid"
            _sup_status_ar = _SUPPLIER_STATUS_AR.get(_sup_st, _sup_st)
            if _sup_st == "pending" and _sup_pm == "wallet":
                _sup_status_ar = "قيد المراجعة"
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
                "total": f"${total:.2f}",
                "status": o.status or "pending",
                "status_ar": _sup_status_ar,
                "needs_data": False, "field_label": None, "field_type": None,
                "waiting": (o.status or "pending") == "pending",
                "status_class": _sup_cls,
                "payment_method": _sup_pm,
                "payment_label": _PAYMENT_METHOD_AR.get(_sup_pm, _sup_pm),
                "delivered": content,
                "product_url": (f"/shop/product/supplier/{o.supplier_id}/{o.product_id}"
                                if p is not None else None),
                "track_url": _track_url("supplier", o.id),
                "expiry": (_expiry_estimate(p.name, o.created_at)
                           if p is not None and content else None),
                "customer_data": None,
                "error": o.error_message,
                "time": _fmt_dt(o.created_at),
                "ts": o.created_at,
            })
        orders.sort(key=lambda r: r["ts"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        orders = orders[:40]
        bought_waiting = False
        if bought_id:
            try:
                _bid = int(bought_id)
            except (TypeError, ValueError):
                _bid = None
            if _bid is not None:
                bought_waiting = any(o["id"] == _bid and o.get("waiting") for o in orders)
    if request.query_params.get("auto") != "1":
        _monitor_site(auth, "فتح طلباتي")
    return templates.TemplateResponse(request, "shop/orders.html", {
        "auth": auth, "title": "طلباتي", "orders": orders,
        "bought_id": bought_id, "bought_waiting": bought_waiting, "error": error,
        **ui,
    })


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
        {"src": "/shop/pwa-icon/192.jpg", "sizes": "192x192",
         "type": "image/jpeg", "purpose": "any maskable"},
        {"src": "/shop/pwa-icon/512.jpg", "sizes": "512x512",
         "type": "image/jpeg", "purpose": "any maskable"},
    ],
}

_PWA_SW = """
const CACHE = 'yemen-shop-v94';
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
    e.respondWith(fetch(e.request).then(r => {
      const copy = r.clone();
      caches.open(CACHE).then(c => c.put('/shop', copy));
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
"""


_PWA_ICON_B64 = {192: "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", 512: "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"}

async def shop_pwa_manifest(request: Request):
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
                    media_type="image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"})
    return Response(_pwa_icon_png(size), media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"})


shop_routes = [
    Route("/shop", shop_catalog, methods=["GET", "HEAD"]),
    Route("/shop/manifest.webmanifest", shop_pwa_manifest, methods=["GET"]),
    Route("/shop/sw.js", shop_pwa_sw, methods=["GET"]),
    Route("/shop/pwa-icon/{size:int}.jpg", shop_pwa_icon, methods=["GET"]),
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
    Route("/shop/track/{token}", shop_track, methods=["GET", "HEAD"]),
    Route("/shop/buy/local/{sub_id:int}", shop_buy_local, methods=["POST"]),
    Route("/shop/buy/supplier/{supplier_id:int}/{product_id:int}", shop_buy_supplier, methods=["POST"]),
    Route("/shop/orders/local/{order_id:int}/data", shop_order_local_data, methods=["POST"]),
    Route("/shop/buy/local/{sub_id:int}/txid", shop_buy_local_txid, methods=["POST"]),
    Route("/shop/buy/supplier/{supplier_id:int}/{product_id:int}/txid", shop_buy_supplier_txid, methods=["POST"]),
    Route("/shop/buy/local/{sub_id:int}/photo", shop_buy_local_photo, methods=["POST"]),
    Route("/shop/buy/supplier/{supplier_id:int}/{product_id:int}/photo", shop_buy_supplier_photo, methods=["POST"]),
    Route("/shop/account", shop_account, methods=["GET", "HEAD"]),
    Route("/shop/rules", shop_rules, methods=["GET", "HEAD"]),
    Route("/shop/help", shop_help, methods=["GET", "HEAD"]),
    Route("/shop/settings", shop_settings, methods=["GET"]),
    Route("/shop/settings/login", shop_settings_login, methods=["GET"]),
    Route("/shop/settings/login", shop_settings_login_post, methods=["POST"]),
    Route("/shop/settings/logout", shop_settings_logout, methods=["POST"]),
    Route("/shop/settings/save", shop_settings_save, methods=["POST"]),
    Route("/shop/settings/hero/add", shop_hero_add, methods=["POST"]),
    Route("/shop/settings/hero/interval", shop_hero_interval, methods=["POST"]),
    Route("/shop/settings/hero/{slide_id:int}/update", shop_hero_update, methods=["POST"]),
    Route("/shop/settings/hero/{slide_id:int}/delete", shop_hero_delete, methods=["POST"]),
    Route("/shop/settings/hero/{slide_id:int}/move", shop_hero_move, methods=["POST"]),
    Route("/shop/hero-img/{slide_id:int}", shop_hero_img, methods=["GET", "HEAD"]),
]