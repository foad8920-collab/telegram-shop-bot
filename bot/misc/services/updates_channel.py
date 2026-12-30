"""Post product updates to the dedicated updates channel, never to support.

The sender never raises: a failed post is logged and returns False, so a
sync or an admin action can never crash because the channel is unavailable.
"""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlparse

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from sqlalchemy import text as _sa_text

from bot.misc import EnvKeys

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# v76: updates-channel control (per supplier / event kind / folder).
# Settings live in one small table created by idempotent DDL on first use
# (same pattern as site_notifications above). No row = enabled, so the
# default behaviour is exactly as before until the admin toggles a switch
# on the "التحكم بقناة التحديثات" panel page. Purchase posts and manual
# admin announcements never pass through this gate.
# ---------------------------------------------------------------------------

_CONTROL_DDL = [
    "CREATE TABLE IF NOT EXISTS updates_channel_control ("
    "supplier_id BIGINT NOT NULL, "
    "folder_path VARCHAR(500) NOT NULL DEFAULT '', "
    "kind VARCHAR(30) NOT NULL DEFAULT '', "
    "enabled BOOLEAN NOT NULL DEFAULT TRUE, "
    "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
    "PRIMARY KEY (supplier_id, folder_path, kind))",
]
_CONTROL_ENSURED = False
_CONTROL_CACHE = {"at": 0.0, "settings": {}}
_CONTROL_KINDS = ("new", "price", "qty_up", "qty_down", "out", "back", "low_stock")


def _control_allows(settings, supplier_id, kind, category) -> bool:
    """Pure decision helper (no I/O) so it can be unit-tested on its own.

    settings maps (supplier_id, folder_path, kind) -> enabled bool.
    '' folder_path + '' kind is the supplier master switch; '' folder_path
    + kind is an event-kind switch; folder_path + '' kind is a folder
    switch matching that folder or any folder under it. Missing = enabled.
    """
    try:
        sid = int(supplier_id)
    except (TypeError, ValueError):
        return True
    if settings.get((sid, "", ""), True) is False:
        return False
    kind = str(kind or "")
    if kind == "low_stock":
        kind = "qty_down"
    if kind and settings.get((sid, "", kind), True) is False:
        return False
    parts = [p.strip() for p in str(category or "").split("/") if p.strip()]
    for i in range(1, len(parts) + 1):
        if settings.get((sid, " / ".join(parts[:i]), ""), True) is False:
            return False
    return True


async def _load_control_settings() -> dict:
    """Load control settings with a short cache. Fails open ({})."""
    global _CONTROL_ENSURED
    import time as _time
    now = _time.monotonic()
    if now - _CONTROL_CACHE["at"] < 20:
        return _CONTROL_CACHE["settings"]
    settings = {}
    try:
        from bot.database.main import Database as _DB
        async with _DB().session() as session:
            if not _CONTROL_ENSURED:
                for _stmt in _CONTROL_DDL:
                    await session.execute(_sa_text(_stmt))
                await session.commit()
                _CONTROL_ENSURED = True
            rows = (await session.execute(_sa_text(
                "SELECT supplier_id, folder_path, kind, enabled "
                "FROM updates_channel_control"
            ))).all()
        for sid, folder_path, kind, enabled in rows:
            settings[(int(sid), folder_path or "", kind or "")] = bool(enabled)
    except Exception as e:
        logger.warning("Updates control load failed (publishing as before): %s", e)
        return {}
    _CONTROL_CACHE["at"] = now
    _CONTROL_CACHE["settings"] = settings
    return settings


async def should_publish_supplier_event(ev) -> bool:
    """True unless the admin disabled this supplier/kind/folder. Never raises."""
    try:
        if not isinstance(ev, dict) or ev.get("supplier_id") is None:
            return True
        settings = await _load_control_settings()
        return _control_allows(
            settings, ev.get("supplier_id"), ev.get("kind"), ev.get("category"))
    except Exception:
        return True


def _event_title(name, category):
    """(arabic, english) product title including the folder path.

    «امريكا - سيرفر 2» under «أرقام التفعيل / WhatsApp / امريكا» becomes
    «أرقام التفعيل / WhatsApp - امريكا - سيرفر 2» instead of the bare,
    meaningless product name alone.
    """
    raw_name = str(name or "منتج").strip()
    parts = [p.strip() for p in str(category or "").split("/") if p.strip()]
    if parts and parts[-1] and parts[-1] in raw_name:
        parts = parts[:-1]
    if not parts:
        return raw_name, raw_name
    title_ar = " / ".join(parts) + " - " + raw_name
    _en_map = {
        "أرقام التفعيل": "Activation numbers",
        "زيادة متابعين ومشاهدات": "Followers & views",
        "الألعاب": "Games",
        "حسابات تيليجرام جاهزة": "Ready Telegram accounts",
        "منتجات رقمية": "Digital products",
        "نجوم وبريميوم": "Stars & Premium",
    }
    title_en = " / ".join(_en_map.get(p, p) for p in parts) + " - " + raw_name
    return title_ar, title_en



def parse_updates_channel_username() -> str | None:
    """Extract the updates channel username from UPDATES_CHANNEL_URL."""
    channel_url = EnvKeys.UPDATES_CHANNEL_URL or ""
    parsed = urlparse(channel_url)
    return (
        parsed.path.lstrip("/")
        if parsed.path
        else channel_url.replace("https://t.me/", "").replace("t.me/", "").lstrip("@")
    ) or None


def updates_chat_id() -> int | str | None:
    """Resolve the updates channel address for sending.

    UPDATES_CHANNEL_ID wins when set (private channels have no username),
    otherwise fall back to @username for a public channel.
    """
    raw = EnvKeys.UPDATES_CHANNEL_ID
    if raw:
        try:
            return int(raw)
        except (TypeError, ValueError):
            logger.warning("UPDATES_CHANNEL_ID is not a valid chat id; falling back to username")
    username = parse_updates_channel_username()
    return f"@{username}" if username else None


async def send_update(bot, text: str, reply_markup=None, notify=None) -> bool:
    """Send one update post to the updates channel. Returns False on any failure.

    When ``notify`` is given, the post is also recorded for the site ticker.
    """
    if isinstance(notify, dict) and notify.get("supplier_id") is not None:
        if not await should_publish_supplier_event(notify):
            logger.info("Updates post suppressed by channel control: %s", notify.get("kind"))
            return False
    chat_id = updates_chat_id()
    if chat_id is None:
        logger.warning("Updates channel is not configured; skipping post")
        return False
    try:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=reply_markup)
        await _record_site_notification(notify)
        return True
    except TelegramRetryAfter as e:
        # Flood control: wait the seconds Telegram asks for, then retry once only.
        wait = int(getattr(e, "retry_after", 0) or 0)
        logger.warning("Updates channel flood control, retry after %ss", wait)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            await bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=reply_markup)
            logger.info("Updates channel post succeeded on retry")
            await _record_site_notification(notify)
            return True
        except Exception as e2:
            logger.warning("Failed to post to updates channel on retry: %s", e2)
            return False
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        logger.warning("Failed to post to updates channel: %s", e)
        return False
    except Exception as e:
        logger.warning("Failed to post to updates channel: %s", e)
        return False

def _fmt_price(value) -> str:
    if value is None:
        return ""
    try:
        return f"${value:.2f}"
    except Exception:
        return f"${value}"


def product_updates_keyboard(supplier_id=None, product_id=None):
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    from aiogram.types import InlineKeyboardButton
    if supplier_id is not None and product_id is not None:
        url = f"https://t.me/YemenSubscriptionsBot?start=sv_{supplier_id}_{product_id}"
    else:
        url = "https://t.me/YemenSubscriptionsBot"
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="\U0001F6D2 اشترِ الآن | Buy Now", url=url, style="success"))
    return kb.as_markup()


def _translate_source(display: str) -> str:
    d = display or ""
    if "المميزة" in d:
        return "Featured Subscriptions"
    if "عبر الفئات المتنوعة والجديدة" in d:
        return "Across diverse and new categories"
    if "متنوعه ومختلفة وحديثة" in d or "متنوعة ومختلفة وحديثة" in d:
        return "Diverse, varied and modern"
    if "جديدة ومتنوعة" in d:
        return "New and diverse"
    if d.startswith("اشتراكات"):
        return "Subscriptions"
    return d


async def format_supplier_update(ev: dict) -> str:
    import html as _html
    from bot.database.methods.transactions import format_price_arabic_async as _fpa
    name = _html.escape(str(ev.get("name") or "منتج"), quote=False)
    kind = ev.get("kind")
    price_new = ev.get("price_new")
    stock_new = ev.get("stock_new")
    if kind == "new":
        header_ar = "\U0001F195 <b>منتج جديد</b>"
        header_en = "\U0001F195 <b>New Product</b>"
    elif kind == "out":
        header_ar = "\U0000274C <b>نفد من المخزون</b>"
        header_en = "\U0000274C <b>Out of Stock</b>"
    elif kind == "back":
        header_ar = "\U00002705 <b>عاد للمخزون</b>"
        header_en = "\U00002705 <b>Back in Stock</b>"
    elif kind == "low_stock":
        header_ar = "\U000026A0\U0000FE0F <b>على وشك النفاذ</b>"
        header_en = "\U000026A0\U0000FE0F <b>Almost Out of Stock</b>"
    elif kind == "qty_up":
        header_ar = "\U00002795 <b>تمت إضافة كمية</b>"
        header_en = "\U00002795 <b>Quantity Added</b>"
    elif kind == "qty_down":
        header_ar = "\U00002796 <b>نقصت الكمية</b>"
        header_en = "\U00002796 <b>Quantity Decreased</b>"
    else:
        price_old = ev.get("price_old")
        if price_old is not None and price_new is not None and price_new > price_old:
            header_ar = "\U0001F4C8 <b>ارتفع السعر</b>"
            header_en = "\U0001F4C8 <b>Price Increased</b>"
        elif price_old is not None and price_new is not None and price_new < price_old:
            header_ar = "\U0001F4C9 <b>انخفض السعر</b>"
            header_en = "\U0001F4C9 <b>Price Decreased</b>"
        else:
            header_ar = "\U0001F504 <b>تعديل في المنتج</b>"
            header_en = "\U0001F504 <b>Product Updated</b>"
    _title_ar, _title_en = _event_title(ev.get("name"), ev.get("category"))
    lines_ar = [header_ar, f"\U0001F3F7\U0000FE0F <b>{_html.escape(_title_ar, quote=False)}</b>"]
    lines_en = [header_en, f"\U0001F3F7\U0000FE0F <b>{_html.escape(_title_en, quote=False)}</b>"]
    _cat = str(ev.get("category") or "").strip()
    if _cat:
        lines_ar.append(f"\U0001F4C2 الفئة: <b>{_html.escape(_cat, quote=False)}</b>")
        lines_en.append(f"\U0001F4C2 Category: <b>{_html.escape(_cat, quote=False)}</b>")
    _display = ""
    try:
        _sid = ev.get("supplier_id")
        if _sid is not None:
            from bot.database.main import Database as _DB
            from bot.database.models.main import Supplier as _SUP
            async with _DB().session() as _sess:
                _sup = await _sess.get(_SUP, int(_sid))
                if _sup is not None:
                    _display = (_sup.display_name or _sup.name or "").strip()
    except Exception:
        _display = ""
    if _display:
        _en_display = _translate_source(_display)
        lines_ar.append(f"\U0001F3EA المصدر: <b>{_html.escape(_display, quote=False)}</b>")
        lines_en.append(f"\U0001F3EA Source: <b>{_html.escape(_en_display, quote=False)}</b>")
    if price_new is not None:
        try:
            _price_block = await _fpa(price_new or 0)
            for _pl in _price_block.split(chr(10)):
                if _pl.strip():
                    lines_ar.append(f"\U0001F4B0 {_pl.strip()}")
                    _en = _pl.strip().replace("السعر:", "Price:").replace("ريال سعودي", "Saudi riyals").replace("ريال يمني", "Yemeni riyals")
                    lines_en.append(f"\U0001F4B0 {_en}")
        except Exception:
            lines_ar.append(f"\U0001F4B0 السعر: <b>{price_new}</b>")
            lines_en.append(f"\U0001F4B0 Price: <b>{price_new}</b>")
    if stock_new is not None:
        lines_ar.append(f"\U0001F4E6 الكمية المتبقية: <b>{stock_new}</b>")
        lines_en.append(f"\U0001F4E6 Remaining quantity: <b>{stock_new}</b>")
    if stock_new is not None and 0 < stock_new <= 5 and kind != "out":
        lines_ar.append(f"\U000026A0\U0000FE0F على وشك النفاذ! تبقى <b>{stock_new}</b> فقط")
        lines_en.append(f"\U000026A0\U0000FE0F Almost out! Only <b>{stock_new}</b> left")
    return chr(10).join(lines_ar) + chr(10) + "==============" + chr(10) + chr(10).join(lines_en)
def local_updates_keyboard(local_id=None):
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    from aiogram.types import InlineKeyboardButton
    if local_id is not None:
        url = f"https://t.me/YemenSubscriptionsBot?start=local_{local_id}"
    else:
        url = "https://t.me/YemenSubscriptionsBot"
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="\U0001F6D2 اشترِ الآن | Buy Now", url=url, style="success"))
    return kb.as_markup()


async def format_local_update(ev: dict) -> str:
    import html as _html
    from bot.database.methods.transactions import format_price_arabic_async as _fpa
    name = _html.escape(str(ev.get("name") or "منتج"), quote=False)
    kind = ev.get("kind")
    price_new = ev.get("price_new")
    stock_new = ev.get("stock_new")
    if kind == "new":
        header_ar = "\U0001F195 <b>منتج جديد</b>"
        header_en = "\U0001F195 <b>New Product</b>"
    elif kind == "out":
        header_ar = "\U0000274C <b>نفد من المخزون</b>"
        header_en = "\U0000274C <b>Out of Stock</b>"
    elif kind == "back":
        header_ar = "\U00002705 <b>عاد للمخزون</b>"
        header_en = "\U00002705 <b>Back in Stock</b>"
    elif kind == "low_stock":
        header_ar = "\U000026A0\U0000FE0F <b>على وشك النفاذ</b>"
        header_en = "\U000026A0\U0000FE0F <b>Almost Out of Stock</b>"
    elif kind == "qty_up":
        header_ar = "\U00002795 <b>تمت إضافة كمية</b>"
        header_en = "\U00002795 <b>Quantity Added</b>"
    elif kind == "qty_down":
        header_ar = "\U00002796 <b>نقصت الكمية</b>"
        header_en = "\U00002796 <b>Quantity Decreased</b>"
    else:
        price_old = ev.get("price_old")
        if price_old is not None and price_new is not None and price_new > price_old:
            header_ar = "\U0001F4C8 <b>ارتفع السعر</b>"
            header_en = "\U0001F4C8 <b>Price Increased</b>"
        elif price_old is not None and price_new is not None and price_new < price_old:
            header_ar = "\U0001F4C9 <b>انخفض السعر</b>"
            header_en = "\U0001F4C9 <b>Price Decreased</b>"
        else:
            header_ar = "\U0001F504 <b>تعديل في المنتج</b>"
            header_en = "\U0001F504 <b>Product Updated</b>"
    lines_ar = [header_ar, f"\U0001F3F7\U0000FE0F <b>{name}</b>"]
    lines_en = [header_en, f"\U0001F3F7\U0000FE0F <b>{name}</b>"]
    _cat = str(ev.get("category") or "").strip()
    if _cat:
        lines_ar.append(f"\U0001F4C2 الفئة: <b>{_html.escape(_cat, quote=False)}</b>")
        lines_en.append(f"\U0001F4C2 Category: <b>{_html.escape(_cat, quote=False)}</b>")
    lines_ar.append(f"\U0001F3EA المصدر: <b>الاشتراكات المميزة</b>")
    lines_en.append(f"\U0001F3EA Source: <b>Featured Subscriptions</b>")
    if price_new is not None:
        try:
            _price_block = await _fpa(price_new or 0)
            _yer_ov = ev.get("price_yer")
            if _yer_ov is not None:
                import re as _re
                _price_block = _re.sub(r"\d+ ريال يمني", f"{int(_yer_ov)} ريال يمني", _price_block, count=1)
                try:
                    from bot.database.methods.transactions import get_currency_rates as _gcr
                    from decimal import Decimal as _SDec2, ROUND_CEILING as _SCE2
                    _rates2 = await _gcr()
                    _sar_rate = _rates2.get("sar_to_yer") if isinstance(_rates2, dict) else None
                    if _sar_rate:
                        _sar_v2 = (_SDec2(str(int(_yer_ov))) / _SDec2(str(_sar_rate))).quantize(_SDec2("0.01"), rounding=_SCE2)
                        _price_block = _re.sub(r"[\d.]+ ريال سعودي", f"{_sar_v2} ريال سعودي", _price_block, count=1)
                except Exception:
                    pass
            for _pl in _price_block.split(chr(10)):
                if _pl.strip():
                    lines_ar.append(f"\U0001F4B0 {_pl.strip()}")
                    _en = _pl.strip().replace("السعر:", "Price:").replace("ريال سعودي", "Saudi riyals").replace("ريال يمني", "Yemeni riyals")
                    lines_en.append(f"\U0001F4B0 {_en}")
        except Exception:
            lines_ar.append(f"\U0001F4B0 السعر: <b>{price_new}</b>")
            lines_en.append(f"\U0001F4B0 Price: <b>{price_new}</b>")
    if stock_new is not None:
        lines_ar.append(f"\U0001F4E6 الكمية المتبقية: <b>{stock_new}</b>")
        lines_en.append(f"\U0001F4E6 Remaining quantity: <b>{stock_new}</b>")
    if stock_new is not None and 0 < stock_new <= 5 and kind != "out":
        lines_ar.append(f"\U000026A0\U0000FE0F على وشك النفاذ! تبقى <b>{stock_new}</b> فقط")
        lines_en.append(f"\U000026A0\U0000FE0F Almost out! Only <b>{stock_new}</b> left")
    return chr(10).join(lines_ar) + chr(10) + "==============" + chr(10) + chr(10).join(lines_en)
def _mask_user_id(user_id) -> str:
    s = str(user_id or "")
    if len(s) <= 5:
        return s[:2] + "****" if len(s) > 2 else "****"
    return s[:3] + "****" + s[-2:]


def format_purchase_post(product_name, qty, total_str, payment_name, buyer_id, order_id) -> str:
    import html as _html
    from datetime import datetime, timezone, timedelta
    name = _html.escape(str(product_name or "-"), quote=False)
    pay = _html.escape(str(payment_name or "-"), quote=False)
    masked = _mask_user_id(buyer_id)
    now = datetime.now(timezone.utc) + timedelta(hours=3)
    when = now.strftime("%Y-%m-%d %H:%M")
    lines_ar = [
        "\U0001F6D2 <b>عملية شراء جديدة!</b>",
        "",
        f"\U0001F4E6 المنتج: <b>{name}</b>",
        f"\U0001F522 الكمية: <b>{qty}</b>",
        f"\U0001F4B0 الإجمالي: <b>{_html.escape(str(total_str), quote=False)}</b>",
        f"\U0001F4B3 طريقة الدفع: <b>{pay}</b>",
        f"\U0001F552 الوقت: <b>{when}</b>",
        f"\U0001F464 المشتري: <code>{masked}</code>",
        f"\U0001F522 رقم الطلب: <code>#{order_id}</code>",
        "",
        "\U00002705 <b>تم التوصيل بنجاح</b>",
    ]
    lines_en = [
        "\U0001F6D2 <b>New purchase!</b>",
        "",
        f"\U0001F4E6 Product: <b>{name}</b>",
        f"\U0001F522 Quantity: <b>{qty}</b>",
        f"\U0001F4B0 Total: <b>{_html.escape(str(total_str), quote=False)}</b>",
        f"\U0001F4B3 Payment method: <b>{pay}</b>",
        f"\U0001F552 Time: <b>{when}</b>",
        f"\U0001F464 Buyer: <code>{masked}</code>",
        f"\U0001F522 Order #: <code>#{order_id}</code>",
        "",
        "\U00002705 <b>Delivered successfully</b>",
    ]
    return chr(10).join(lines_ar) + chr(10) + "==============" + chr(10) + chr(10).join(lines_en)
async def send_purchase_post(bot, product_name, qty, total_str, payment_name, buyer_id, order_id) -> bool:
    try:
        text = format_purchase_post(product_name, qty, total_str, payment_name, buyer_id, order_id)
        return await send_update(bot, text)
    except Exception as e:
        logger.warning("Failed to post purchase: %s", e)
        return False

# ---------------------------------------------------------------------------
# Site ticker: mirror channel posts into the shop news bar (v26)
# ---------------------------------------------------------------------------

_SITE_NOTIF_DDL = [
    "CREATE TABLE IF NOT EXISTS site_notifications (id BIGSERIAL PRIMARY KEY, kind VARCHAR(20) NOT NULL, supplier_id BIGINT, product_id BIGINT, is_local BOOLEAN NOT NULL DEFAULT FALSE, title VARCHAR(300) NOT NULL, stock_old BIGINT, stock_new BIGINT, created_at TIMESTAMPTZ NOT NULL DEFAULT now())",
    "ALTER TABLE site_notifications ADD COLUMN IF NOT EXISTS stock_old BIGINT",
    "ALTER TABLE site_notifications ADD COLUMN IF NOT EXISTS stock_new BIGINT",
    "CREATE INDEX IF NOT EXISTS ix_site_notifications_kind ON site_notifications (kind)",
    "CREATE INDEX IF NOT EXISTS ix_site_notifications_created_at ON site_notifications (created_at)",
]

_SITE_NOTIF_TABLE_ENSURED = False

_SITE_NOTIF_SKIP_KINDS = ("out", "purchase")


def _int_or_none(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _normalize_site_notify(notify):
    """Turn a channel-post description into a site_notifications row dict.

    Pure helper (no I/O) so it can be unit-tested on its own. Returns None
    for kinds the bar never shows.
    """
    if not isinstance(notify, dict):
        return None
    kind = str(notify.get("kind") or "").strip()
    if kind in _SITE_NOTIF_SKIP_KINDS:
        return None
    if kind == "update":
        kind = "new"
    name = str(notify.get("name") or "منتج").strip()[:200]
    if kind == "price":
        try:
            _old = notify.get("price_old")
            _new = notify.get("price_new")
            if _old is not None and _new is not None and _old != _new:
                kind = "price_up" if _new > _old else "price_down"
        except Exception:
            pass
    _so = _int_or_none(notify.get("stock_old"))
    _sn = _int_or_none(notify.get("stock_new"))
    if kind == "text":
        return {"kind": "text", "supplier_id": None, "product_id": None, "is_local": False, "title": name, "stock_old": None, "stock_new": None}
    _local_id = notify.get("local_id")
    if _local_id is not None:
        try:
            return {"kind": kind, "supplier_id": None, "product_id": int(_local_id), "is_local": True, "title": name, "stock_old": _so, "stock_new": _sn}
        except (TypeError, ValueError):
            return None
    _sup_id = notify.get("supplier_id")
    _prod_id = notify.get("product_id")
    if _sup_id is None or _prod_id is None:
        return None
    try:
        return {"kind": kind, "supplier_id": int(_sup_id), "product_id": int(_prod_id), "is_local": False, "title": name, "stock_old": _so, "stock_new": _sn}
    except (TypeError, ValueError):
        return None


async def _record_site_notification(notify) -> None:
    """Persist one ticker row for a channel post. Never raises."""
    global _SITE_NOTIF_TABLE_ENSURED
    try:
        row = _normalize_site_notify(notify)
        if row is None:
            return
        from bot.database.main import Database as _DB
        from bot.database.models.main import SiteNotification as _SN
        async with _DB().session() as session:
            if not _SITE_NOTIF_TABLE_ENSURED:
                for _stmt in _SITE_NOTIF_DDL:
                    await session.execute(_sa_text(_stmt))
                _SITE_NOTIF_TABLE_ENSURED = True
            session.add(_SN(**row))
            await session.commit()
    except Exception as e:
        logger.warning("Failed to record site notification: %s", e)


_BOT_CHANNEL_POST_PREFIXES = (
    "\U0001F195 منتج جديد",
    "\U0000274C نفد من المخزون",
    "\U0001F504 عاد للمخزون",
    "\U000026A0\U0000FE0F على وشك النفاذ",
    "\U00002795 تمت إضافة كمية",
    "\U00002796 نقصت الكمية",
    "\U0001F4C8 ارتفع السعر",
    "\U0001F4C9 انخفض السعر",
    "\U0001F504 تعديل في المنتج",
    "\U0001F6D2 عملية شراء جديدة!",
    "تم ربط قناة التحديثات بنجاح",
)


def _is_bot_channel_post(text: str) -> bool:
    """True when a channel post was sent by this bot (skip it: already recorded)."""
    if not text:
        return False
    return any(text.startswith(_p) for _p in _BOT_CHANNEL_POST_PREFIXES)


async def handle_updates_channel_post(post) -> None:
    """Record a manual updates-channel post into the site ticker. Never raises."""
    try:
        target = updates_chat_id()
        if target is None:
            return
        if isinstance(target, int):
            if post.chat.id != target:
                return
        elif str(getattr(post.chat, "username", "") or "") != str(target).lstrip("@"):
            return
        text = (getattr(post, "text", None) or getattr(post, "caption", None) or "").strip()
        if not text:
            return
        if _is_bot_channel_post(text):
            return
        await _record_site_notification({"kind": "text", "name": text[:200]})
    except Exception as e:
        logger.warning("Channel post handler failed: %s", e)

