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



shop_routes = [
    Route("/shop", shop_catalog, methods=["GET", "HEAD"]),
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