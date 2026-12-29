"""Customer-facing SMM progress: mapping, storage, live refresh.

Shared by bot «مشترياتي», site «طلباتي» and the admin status button.
Progress lives in supplier_orders.response_data["smm_progress"]:
{status, status_ar, remains, start_count, quantity, done, percent,
 checked_at} plus response_data["customer_notified"] once completed.
Completion is detected on a status check (customer/admin refresh);
there is no background poller.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import aiohttp
from sqlalchemy import select

from bot.database.main import Database
from bot.database.models.main import Supplier, SupplierOrder, SupplierProduct

logger = logging.getLogger(__name__)

REFRESH_MIN_SECONDS = 60

_STATUS_AR = {
    "completed": "اكتمل",
    "complete": "اكتمل",
    "partial": "اكتمل جزئياً",
    "cancelled": "ملغي عند المورد",
    "canceled": "ملغي عند المورد",
    "refunded": "ملغي عند المورد",
    "pending": "قيد التنفيذ",
    "processing": "قيد التنفيذ",
    "in progress": "قيد التنفيذ",
    "inprogress": "قيد التنفيذ",
    "running": "قيد التنفيذ",
    "queued": "قيد التنفيذ",
}


def normalize_status(raw) -> str:
    s = str(raw or "").strip().lower()
    if s in ("completed", "complete"):
        return "completed"
    if s == "partial":
        return "partial"
    if s in ("cancelled", "canceled", "refunded"):
        return "cancelled"
    return "processing"


def status_ar(raw) -> str:
    return _STATUS_AR.get(str(raw or "").strip().lower(), "قيد التنفيذ")


def _int_or_none(value):
    try:
        return int(float(str(value)))
    except (TypeError, ValueError):
        return None


def progress_from(order_qty, data) -> dict:
    """Pure mapping from a supplier order_status payload."""
    data = data if isinstance(data, dict) else {}
    qty = _int_or_none(data.get("quantity")) or int(order_qty or 0)
    remains = _int_or_none(data.get("remains"))
    status = normalize_status(data.get("status"))
    if remains is None:
        remains = 0 if status == "completed" else qty
    remains = max(0, min(remains, qty)) if qty else max(0, remains)
    done = max(0, qty - remains)
    percent = round(done * 100 / qty) if qty else (100 if status == "completed" else 0)
    if status == "completed":
        remains, done, percent = 0, qty, 100
    elif qty and done >= qty:
        # v268: some panels report remains=0 while still
        # "in progress" (likes not yet visible). Never show
        # 100% before the supplier says completed.
        done, percent = qty - 1, min(99, round((qty - 1) * 100 / qty))
        remains = 1
    return {
        "status": status,
        "status_ar": status_ar(data.get("status")),
        "quantity": qty,
        "remains": remains,
        "done": done,
        "percent": percent,
        "start_count": _int_or_none(data.get("start_count")),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


def stored_progress(order) -> dict | None:
    rd = order.response_data if isinstance(order.response_data, dict) else {}
    prog = rd.get("smm_progress")
    if isinstance(prog, dict) and prog.get("status"):
        return prog
    # Legacy: admin status check saved raw payload.
    raw = rd.get("status_check")
    if isinstance(raw, dict) and raw.get("status"):
        return progress_from(order.quantity, raw)
    return None


def is_smm_product(product) -> bool:
    return str(getattr(product, "external_id", "") or "").startswith("smm-")


def _api_url(supplier_api_url) -> str:
    url = str(supplier_api_url or "").strip()
    if "/Ayma/" in url:
        return url.split("/Ayma/")[0] + "/Ayma/api/v2/index.php"
    return url.split("?")[0]


def _seconds_since(iso) -> float:
    try:
        then = datetime.fromisoformat(str(iso))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - then).total_seconds()
    except (TypeError, ValueError):
        return 10 ** 9


async def refresh_smm_progress(order_id, *, bot=None, force=False, min_seconds=None):
    """Fetch live status, store progress, notify customer once.

    Returns (progress_dict_or_None, error_ar_or_None, rate_limited_bool).
    Caller must have verified ownership/admin rights.
    """
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return None, "الطلب غير موجود.", False
        product = await session.get(SupplierProduct, order.product_id)
        supplier = await session.get(Supplier, order.supplier_id)
        if not is_smm_product(product) or not order.external_order_id:
            return None, "لا توجد متابعة لهذا الطلب بعد.", False
        current = stored_progress(order)
        if (not force and current and current.get("status") == "processing"
                and _seconds_since(current.get("checked_at")) < (REFRESH_MIN_SECONDS if min_seconds is None else min_seconds)):
            return current, None, True
        if current and current.get("status") in ("completed", "partial", "cancelled") and not force:
            return current, None, True
        if supplier is None or not supplier.api_key:
            return current, "تعذر جلب الحالة الآن، حاول لاحقاً.", False
        order_qty, user_id = order.quantity, order.user_id
        product_name = product.name if product else "خدمة متابعين ومشاهدات"
        # v243: standard SMM panel status (POST action=status);
        # its payload feeds progress_from unchanged.
        from bot.misc.services.smm_panel import (
            SmmPanelClient, is_smm_panel_url)
        if is_smm_panel_url(supplier.api_url):
            try:
                async with SmmPanelClient(
                        supplier.api_url, supplier.api_key) as _panel:
                    _ok, data, _err = await _panel.order_status(
                        order.external_order_id)
            except Exception:
                logger.exception(
                    "SMM panel progress fetch failed order=%s", order_id)
                return current, "تعذر جلب الحالة من المورد، حاول بعد قليل.", False
            if not _ok:
                return current, _err or "تعذر جلب الحالة من المورد.", False
            return await _store_progress(
                order_id, order_qty, user_id, product_name, data, bot)
        url = (f"{_api_url(supplier.api_url)}?action=order_status"
               f"&order_number={order.external_order_id}")
        api_key = supplier.api_key
    try:
        timeout = aiohttp.ClientTimeout(total=30)
        headers = {"Authorization": f"Bearer {api_key}",
                   "Accept": "application/json"}
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.get(url, headers=headers) as resp:
                data = await resp.json(content_type=None)
    except Exception:
        logger.exception("SMM progress fetch failed order=%s", order_id)
        return current, "تعذر جلب الحالة من المورد، حاول بعد قليل.", False

    if not isinstance(data, dict) or not (data.get("success") or data.get("ok")):
        msg = ""
        if isinstance(data, dict):
            msg = str(data.get("message") or data.get("error") or "")
        return current, msg or "تعذر جلب الحالة من المورد.", False

    return await _store_progress(
        order_id, order_qty, user_id, product_name, data, bot)


async def _store_progress(order_id, order_qty, user_id, product_name,
                          data, bot):
    prog = progress_from(order_qty, data)
    notify = False
    async with Database().session() as session:
        fresh = (await session.execute(
            select(SupplierOrder).where(SupplierOrder.id == order_id)
            .with_for_update())).scalar_one_or_none()
        if fresh is None:
            return prog, None, False
        rd = dict(fresh.response_data) if isinstance(fresh.response_data, dict) else {}
        rd["smm_progress"] = prog
        rd["status_check"] = data
        rd["status_checked_at"] = prog["checked_at"]
        if prog["status"] == "completed":
            if fresh.status in ("pending", "processing"):
                fresh.status = "completed"
                fresh.completed_at = datetime.now(timezone.utc)
            if not rd.get("customer_notified"):
                rd["customer_notified"] = True
                # Live message final edit already says completed.
                notify = not (rd.get("live_progress") or {}).get("message_id")
        fresh.response_data = rd
        await session.commit()

    if notify and bot is not None and user_id and int(user_id) > 0:
        try:
            await bot.send_message(
                int(user_id),
                f"✅ <b>اكتمل طلبك #{order_id}</b>\n"
                f"{product_name}\n"
                f"الكمية: <b>{prog['quantity']}</b> — تم تنفيذها كاملة. "
                f"شكراً لثقتك بمنصة اليمن الإلكترونية 🌟",
                parse_mode="HTML")
        except Exception:
            logger.exception("SMM completion notify failed order=%s", order_id)
    return prog, None, False


# ---------------------------------------------------------------------------
# Live progress message in the customer's chat (v173)
# ---------------------------------------------------------------------------
import asyncio
import html as _html

LIVE_POLL_SECONDS = 60           # every minute - customers have no patience
LIVE_BATCH_LIMIT = 20            # orders per poll cycle
LIVE_PER_ORDER_DELAY = 2         # seconds between supplier calls
_live_task = None


def progress_bar(percent, width=10) -> str:
    pct = max(0, min(100, int(percent or 0)))
    filled = round(pct * width / 100)
    return "▓" * filled + "░" * (width - filled)


_AR_DAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
_AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
              "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


def _saudi_time_text(iso) -> str:
    """Checked-at in Saudi time (UTC+3), 12-hour, Arabic."""
    from datetime import timedelta
    try:
        dt = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc) + timedelta(hours=3)
    hour12 = dt.hour % 12 or 12
    ampm = "ص" if dt.hour < 12 else "م"
    return (f"{_AR_DAYS[dt.weekday()]}، {dt.day} {_AR_MONTHS[dt.month - 1]} "
            f"{hour12}:{dt.minute:02d} {ampm}")


def live_text(order_id, product_name, prog, target="", total_text="") -> str:
    prog = prog or {}
    qty = int(prog.get("quantity") or 0)
    done = int(prog.get("done") or 0)
    remains = int(prog.get("remains") or 0)
    pct = int(prog.get("percent") or 0)
    start = prog.get("start_count")
    status = prog.get("status") or "processing"
    status_ar_text = str(prog.get("status_ar") or "قيد التنفيذ")
    if status == "completed":
        status_ar_text = "مكتمل ✔️"
    lines = [
        "✨ <b>تحديث طلبك</b>",
        "─" * 21,
        f"♻️ الخدمة: <b>{_html.escape(str(product_name or 'خدمة متابعين ومشاهدات'))}</b>",
        f"🧾 الكمية: <b>{qty}</b>",
    ]
    if total_text:
        lines.append(f"💵 {total_text}")
    lines.append(f"📅 رقم الطلب: <b>#{order_id}</b>")
    if target:
        lines.append(f"🔗 الرابط: {_html.escape(str(target))}")
    lines += [
        "─" * 21,
        "📊 <b>تقدّم الطلب</b>",
        f"🚩 العدد المطلوب: <b>{qty}</b>",
        f"📈 عدد البداية: <b>{start if start is not None else '—'}</b>",
        f"📈 العدد المكتمل: <b>{done}</b>",
        f"🚩 العدد المتبقي: <b>{remains}</b>",
        f"{progress_bar(pct)} {pct}%",
        f"🔴 الحالة: <b>{_html.escape(status_ar_text)}</b>",
        f"🛡️ آخر تحديث: {_saudi_time_text(prog.get('checked_at'))}",
    ]
    if status == "completed":
        lines += ["", "✅ <b>اكتمل طلبك كاملاً 🎉</b>",
                  "شكراً لثقتك بمنصة اليمن الإلكترونية 🌟"]
    elif status in ("partial", "cancelled"):
        lines += ["", "توقف التنفيذ عند هذا الحد، تواصل مع الدعم من داخل البوت وسنراجع طلبك."]
    else:
        lines += ["", "🔄 تُحدَّث هذه الرسالة تلقائياً، لا حاجة لمراسلتنا."]
    return "\n".join(lines)


async def _customer_total_text(rd) -> str:
    """Customer total in USD/SAR/YER; never supplier cost. '' if unknown."""
    raw = (rd or {}).get("total_usd") or (rd or {}).get("total")
    if raw in (None, ""):
        return ""
    try:
        from bot.database.methods.transactions import format_price_arabic_async
        block = await format_price_arabic_async(raw)
        return block.replace("السعر:", "السعر الكلي:")
    except Exception:
        return ""


LIVE_BUTTON_MIN_SECONDS = 20  # impatient taps, supplier limit 45/min


def live_keyboard(order_id, prog):
    """Refresh button while processing; None (removed) when final."""
    if (prog or {}).get("status") != "processing":
        return None
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🔄 تحديث الآن",
        callback_data=f"smm_live_refresh:{order_id}", style="success")]])


def _live_signature(prog) -> str:
    prog = prog or {}
    # Include displayed last-update minute: every successful fetch must
    # visibly refresh «آخر تحديث» even when progress itself is unchanged.
    return "|".join([str(prog.get(k)) for k in
                     ("status", "done", "remains", "percent", "quantity")]
                    + [_saudi_time_text(prog.get("checked_at"))])


async def _save_live(order_id, live: dict) -> None:
    async with Database().session() as session:
        order = (await session.execute(
            select(SupplierOrder).where(SupplierOrder.id == order_id)
            .with_for_update())).scalar_one_or_none()
        if order is None:
            return
        rd = dict(order.response_data) if isinstance(order.response_data, dict) else {}
        rd["live_progress"] = live
        order.response_data = rd
        await session.commit()


async def send_live_progress(bot, order_id) -> bool:
    """Send the live message once after supplier purchase succeeds."""
    if bot is None:
        return False
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None or not order.user_id or int(order.user_id) <= 0:
            return False
        rd = order.response_data if isinstance(order.response_data, dict) else {}
        if (rd.get("live_progress") or {}).get("message_id"):
            return False
        product = await session.get(SupplierProduct, order.product_id)
        if not is_smm_product(product) or not order.external_order_id:
            return False
        user_id, qty = int(order.user_id), int(order.quantity or 0)
        name = product.name if product else "خدمة متابعين ومشاهدات"
        prog = stored_progress(order) or progress_from(qty, {"status": "pending"})
        target = str(rd.get("target_url") or "")
    total_text = await _customer_total_text(rd)
    try:
        msg = await bot.send_message(
            user_id, live_text(order_id, name, prog, target, total_text), parse_mode="HTML",
            reply_markup=live_keyboard(order_id, prog))
    except Exception:
        logger.exception("live progress send failed order=%s", order_id)
        return False
    await _save_live(order_id, {
        "chat_id": user_id, "message_id": msg.message_id,
        "signature": _live_signature(prog),
        "dead": False, "done_tracking": prog.get("status") != "processing",
    })
    return True


async def _edit_live(bot, order_id) -> None:
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return
        rd = order.response_data if isinstance(order.response_data, dict) else {}
        live = dict(rd.get("live_progress") or {})
        product = await session.get(SupplierProduct, order.product_id)
        name = product.name if product else "خدمة متابعين ومشاهدات"
        prog = stored_progress(order)
        target = str(rd.get("target_url") or "")
    total_text = await _customer_total_text(rd)
    if not live.get("message_id") or live.get("dead") or not prog:
        return
    sig = _live_signature(prog)
    if sig == live.get("signature") and prog.get("status") == "processing":
        return
    try:
        await bot.edit_message_text(
            live_text(order_id, name, prog, target, total_text),
            chat_id=int(live["chat_id"]), message_id=int(live["message_id"]),
            parse_mode="HTML", reply_markup=live_keyboard(order_id, prog))
    except Exception as e:
        if "message is not modified" in str(e).lower():
            pass
        else:
            logger.warning("live progress edit dead order=%s: %s", order_id, e)
            live["dead"] = True
    live["signature"] = sig
    if prog.get("status") != "processing":
        live["done_tracking"] = True
    await _save_live(order_id, live)


async def edit_live_progress(bot, order_id) -> None:
    await _edit_live(bot, order_id)


async def _poll_once(bot) -> int:
    async with Database().session() as session:
        rows = (await session.execute(
            select(SupplierOrder).where(
                SupplierOrder.external_order_id.isnot(None),
                SupplierOrder.status.in_(("pending", "processing")),
            ).order_by(SupplierOrder.id).limit(200))).scalars().all()
        ids = []
        for order in rows:
            rd = order.response_data if isinstance(order.response_data, dict) else {}
            live = rd.get("live_progress") or {}
            if live.get("message_id") and not live.get("dead") \
                    and not live.get("done_tracking"):
                ids.append(order.id)
            if len(ids) >= LIVE_BATCH_LIMIT:
                break
    for oid in ids:
        try:
            prog, _err, _rl = await refresh_smm_progress(oid, bot=bot, force=True)
            if prog:
                await _edit_live(bot, oid)
        except Exception:
            logger.exception("live progress poll failed order=%s", oid)
        await asyncio.sleep(LIVE_PER_ORDER_DELAY)
    return len(ids)


async def _live_loop(bot) -> None:
    await asyncio.sleep(30)  # let startup settle; also restart recovery
    while True:
        try:
            await _poll_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("live progress loop error")
        await asyncio.sleep(LIVE_POLL_SECONDS)


def start_live_progress_poller(bot) -> None:
    global _live_task
    if _live_task is not None and not _live_task.done():
        return
    _live_task = asyncio.get_running_loop().create_task(_live_loop(bot))
    logger.info("SMM live progress poller started (every %ss)", LIVE_POLL_SECONDS)


async def stop_live_progress_poller() -> None:
    global _live_task
    if _live_task is not None:
        _live_task.cancel()
        try:
            await _live_task
        except asyncio.CancelledError:
            pass
        _live_task = None
