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


async def refresh_smm_progress(order_id, *, bot=None, force=False):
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
                and _seconds_since(current.get("checked_at")) < REFRESH_MIN_SECONDS):
            return current, None, True
        if current and current.get("status") in ("completed", "partial", "cancelled") and not force:
            return current, None, True
        if supplier is None or not supplier.api_key:
            return current, "تعذر جلب الحالة الآن، حاول لاحقاً.", False
        url = (f"{_api_url(supplier.api_url)}?action=order_status"
               f"&order_number={order.external_order_id}")
        api_key = supplier.api_key
        order_qty, user_id = order.quantity, order.user_id
        product_name = product.name if product else "خدمة متابعين ومشاهدات"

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
                notify = True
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
