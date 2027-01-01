"""v300: Bot Rise SMS activation polling, code delivery, refund.

Mirror of hero_progress for supplier 8 numbers. State lives in
supplier_orders.response_data["sms"]:
{external_id, phone, service, bought_at, state: waiting|delivered|
refunded|cancelled, code}. Poller runs every 20s for waiting
orders: code -> deliver to customer + admins, order completed;
20-min timeout / supplier cancel -> cancelNumber at supplier,
full refund to customer balance, gentle Arabic notice.
Supplier rule (his text): deduction happens after the code
arrives; cancelling before the code is not a completed purchase.
Nothing is bought here: purchase happens only on admin confirm
in supplier_buy_admin.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal

import aiohttp
from sqlalchemy import select

from bot.database.main import Database
from bot.database.models.main import (
    Operations, Supplier, SupplierOrder, SupplierProduct, User,
)

logger = logging.getLogger(__name__)
POLL_SECONDS = 20
WINDOW_SECONDS = 20 * 60
_task = None

_CODE_KEYS = ("code", "sms_code", "otp", "activation_code",
              "smsCode", "verification_code")
_CANCEL_WORDS = ("cancel", "expired", "refund", "failed",
                 "rejected", "timeout")


def _admin_ids():
    try:
        from bot.misc import EnvKeys
        # v310: ADMINS may not exist; OWNER_ID is the admin.
        raw = getattr(EnvKeys, "ADMINS", None) or []
        owner = getattr(EnvKeys, "OWNER_ID", None)
        if owner:
            raw = list(raw) + [owner] if isinstance(
                raw, (list, tuple, set)) else [raw, owner]
        if isinstance(raw, (list, tuple, set)):
            return [int(x) for x in raw
                    if str(x).strip().lstrip("-").isdigit()]
        return [int(x) for x in
                str(raw).replace(",", " ").split()
                if x.strip().lstrip("-").isdigit()]
    except Exception:
        return []


READY_SECTIONS = ("wa-ready", "tg")


def _ready_section(sms: dict) -> str:
    section = str((sms or {}).get("section") or "")
    return section if section in READY_SECTIONS else ""


def _v2_url(supplier_api_url) -> str:
    url = str(supplier_api_url or "").strip()
    if "/Ayma/" in url:
        return url.split("/Ayma/")[0] + "/Ayma/api/v2/index.php"
    return url.split("?")[0]


def _status_params(sms: dict) -> dict:
    section = _ready_section(sms)
    if section == "wa-ready":
        return {"action": "store_order_status",
                "order_id": str(sms["external_id"])}
    if section == "tg":
        return {"action": "tg_account_code",
                "order_id": str(sms["external_id"])}
    return {"action": "getStatus", "id": str(sms["external_id"])}


def _phone_from_status(data) -> str:
    if isinstance(data, dict):
        for key in ("number", "phone", "phoneNumber"):
            value = str(data.get(key) or "").strip()
            if value:
                return value
        for nest_key in ("data", "order", "activation", "result"):
            nested = data.get(nest_key)
            if isinstance(nested, dict):
                value = _phone_from_status(nested)
                if value:
                    return value
    return ""


def _sms_url(supplier_api_url) -> str:
    url = str(supplier_api_url or "").strip()
    if "/Ayma/" in url:
        return url.split("/Ayma/")[0] + "/Ayma/api_sms.php"
    return url.split("?")[0]


def _elapsed(sms: dict) -> float:
    try:
        bought = datetime.fromisoformat(str(sms.get("new_code_after") or sms.get("bought_at")))
        if bought.tzinfo is None:
            bought = bought.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - bought).total_seconds()
    except Exception:
        return 0.0


def parse_sms_status(data):
    """(state, code): waiting|code|cancelled|unknown.

    Defensive: Bot Rise status shape is not documented for us, so
    accept code under several keys (also nested) and cancelled
    wording in status/state/message. Shape keys are logged by the
    caller so the real format can be pinned from Render logs.
    """
    if isinstance(data, str):
        text = data.strip()
        if text.startswith("STATUS_OK") and ":" in text:
            return "code", text.split(":", 1)[1].strip()
        m = re.search(r"(?:code|otp)[:\s]*([0-9]{4,8})", text, re.I)
        if m:
            return "code", m.group(1)
        low = text.lower()
        if any(w in low for w in _CANCEL_WORDS):
            return "cancelled", ""
        return "unknown", ""
    if not isinstance(data, dict):
        return "unknown", ""
    for key in _CODE_KEYS:
        value = data.get(key)
        if value is not None and str(value).strip():
            return "code", str(value).strip()
    for nest_key in ("data", "order", "activation", "result"):
        nested = data.get(nest_key)
        if isinstance(nested, dict):
            state, code = parse_sms_status(nested)
            if state != "unknown":
                return state, code
    status = str(data.get("status") or data.get("state")
                 or "").strip().lower()
    if any(w in status for w in _CANCEL_WORDS):
        return "cancelled", ""
    if status in ("pending", "waiting", "active", "processing",
                  "in_progress", "new", "awaiting_code",
                  "awaiting", "code_pending"):
        return "waiting", ""
    ok = data.get("success")
    if ok is None:
        ok = data.get("ok")
    if ok and not status:
        return "waiting", ""
    return "unknown", ""



async def _edit_admin_message(bot, sms, text, order_id=None) -> None:
    """v307: rewrite the admin purchase message in place and drop
    its buttons, so a cancelled/delivered number never looks
    still actionable (admin pressing get-code after a customer
    cancel). Message ids are saved at purchase time."""
    if bot is None or not isinstance(sms, dict):
        return
    chat_id = sms.get("admin_chat_id")
    message_id = sms.get("admin_message_id")
    if not chat_id or not message_id:
        return
    markup = None
    if order_id is not None:
        # v307: after delivery the get-code button stays, so a
        # wrong/expired code can be requested again.
        from aiogram.types import (
            CopyTextButton, InlineKeyboardButton,
            InlineKeyboardMarkup)
        _row = [InlineKeyboardButton(
            text="📩 جلب الكود مرة أخرى",
            callback_data=f"sb_autobuy_status:{order_id}",
            style="primary")]
        if sms.get("code"):
            _row.insert(0, InlineKeyboardButton(
                text="📋 نسخ الكود",
                copy_text=CopyTextButton(text=str(sms["code"]))))
        markup = InlineKeyboardMarkup(inline_keyboard=[_row])
    try:
        await bot.edit_message_text(
            text, chat_id=int(chat_id), message_id=int(message_id),
            parse_mode="HTML", reply_markup=markup)
    except Exception:
        logger.exception("sms admin message edit failed")


async def _edit_customer_message(bot, sms, text, order_id=None,
                                 keep_code_button=False) -> None:
    """v307: after the code arrives the customer cancel button
    disappears (money already deducted, no cancel anymore) and
    only get-code stays for requesting another code. On refund
    both buttons disappear."""
    if bot is None or not isinstance(sms, dict):
        return
    chat_id = sms.get("customer_chat_id")
    message_id = sms.get("customer_message_id")
    if not chat_id or not message_id:
        return
    markup = None
    if keep_code_button and order_id is not None:
        from aiogram.types import (
            CopyTextButton, InlineKeyboardButton,
            InlineKeyboardMarkup)
        _row = [InlineKeyboardButton(
            text="📩 جلب الكود مرة أخرى",
            callback_data=f"sb_sms_code:{order_id}",
            style="primary")]
        if sms.get("code"):
            _row.insert(0, InlineKeyboardButton(
                text="📋 نسخ الكود",
                copy_text=CopyTextButton(text=str(sms["code"]))))
        if sms.get("phone"):
            _row.insert(0, InlineKeyboardButton(
                text="📋 نسخ الرقم",
                copy_text=CopyTextButton(text=str(sms["phone"]))))
        markup = InlineKeyboardMarkup(inline_keyboard=[_row])
    try:
        await bot.edit_message_text(
            text, chat_id=int(chat_id), message_id=int(message_id),
            parse_mode="HTML", reply_markup=markup)
    except Exception:
        logger.exception("sms customer message edit failed")


async def fetch_code_again(bot, order_id) -> str:
    """Re-request the code after delivery (wrong/expired code).
    Returns the current code, or '' when the supplier has none."""
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return ""
        rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        sms = dict(rd.get("sms") or {})
        if sms.get("state") != "delivered" or not sms.get(
                "external_id"):
            return ""
        supplier = await session.get(Supplier, order.supplier_id)
        user_id = order.user_id
        phone = str(sms.get("phone") or "")
    if supplier is None or not supplier.api_key:
        return ""
    try:
        data = await _supplier_call(
            supplier, "get", ready=bool(_ready_section(sms)),
            params=_status_params(sms))
    except Exception:
        logger.exception("sms code re-request failed %s", order_id)
        return ""
    state, code = parse_sms_status(data)
    logger.info("sms code re-request order=%s state=%s",
                order_id, state)
    if state == "code" and code:
        async with Database().session() as session:
            fresh = await session.get(SupplierOrder, order_id)
            if fresh is not None:
                rd = dict(fresh.response_data) if isinstance(
                    fresh.response_data, dict) else {}
                sms2 = dict(rd.get("sms") or {})
                sms2["code"] = code
                rd["sms"] = sms2
                fresh.response_data = rd
                await session.commit()
        if bot is not None and int(user_id or 0) > 0:
            try:
                await bot.send_message(int(user_id), "\n".join([
                    f"✅ <b>كود التفعيل لطلبك #{order_id}</b>",
                    f"الرقم: <code>{html.escape(phone)}</code>",
                    f"الكود: <code>{html.escape(code)}</code>",
                ]), parse_mode="HTML")
            except Exception:
                pass
        return code
    return ""


async def sms_status_detail(order_id) -> dict:
    """Live supplier status for the customer get-code reply:
    {phone, status, elapsed, expires_in, message} or {}."""
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return {}
        rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        sms = dict(rd.get("sms") or {})
        if not sms.get("external_id"):
            return {}
        supplier = await session.get(Supplier, order.supplier_id)
        phone = str(sms.get("phone") or "")
    if supplier is None or not supplier.api_key:
        return {}
    try:
        data = await _supplier_call(
            supplier, "get", ready=bool(_ready_section(sms)),
            params=_status_params(sms))
    except Exception:
        logger.exception("sms status detail failed %s", order_id)
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "phone": _phone_from_status(data) or phone,
        "status": str(data.get("status") or ""),
        "elapsed": data.get("elapsed"),
        "expires_in": data.get("expires_in"),
        "message": str(data.get("message")
                       or data.get("description") or ""),
    }

async def _refund_order(order_id, reason_ar) -> Decimal:
    """Full refund to balance once; returns amount (0 if already)."""
    refunded = Decimal("0")
    async with Database().session() as session:
        order = (await session.execute(
            select(SupplierOrder).where(SupplierOrder.id == order_id)
            .with_for_update())).scalar_one_or_none()
        if order is None:
            return refunded
        rd = dict(order.response_data) if isinstance(
            order.response_data, dict) else {}
        sms = dict(rd.get("sms") or {})
        if sms.get("state") == "refunded" or rd.get("refunded"):
            return refunded
        amount = Decimal(str(rd.get("total_usd") or "0"))
        if amount > 0:
            user = (await session.execute(
                select(User).where(User.telegram_id == order.user_id)
                .with_for_update())).scalar_one_or_none()
            if user is not None:
                user.balance = Decimal(str(user.balance or 0)) + amount
                session.add(Operations(user_id=order.user_id,
                                       operation_value=amount))
                refunded = amount
        rd["refunded"] = str(amount)
        sms["state"] = "refunded"
        sms["refund_reason"] = reason_ar
        rd["sms"] = sms
        order.response_data = rd
        order.status = "rejected"
        await session.commit()
    return refunded


async def _supplier_call(supplier, method, **kw):
    timeout = aiohttp.ClientTimeout(total=60)
    headers = {"Authorization": f"Bearer {supplier.api_key}",
               "Accept": "application/json"}
    url = (_v2_url(supplier.api_url) if kw.get("ready")
           else _sms_url(supplier.api_url))
    async with aiohttp.ClientSession(timeout=timeout) as http:
        if method == "get":
            async with http.get(url, params=kw.get("params"),
                                headers=headers) as resp:
                return await resp.json(content_type=None)
        headers["Content-Type"] = "application/json"
        async with http.post(url, json=kw.get("payload"),
                             headers=headers) as resp:
            return await resp.json(content_type=None)


async def cancel_sms_at_supplier(supplier, external_id) -> bool:
    """True only when the supplier order itself shows cancelled.

    v302 live lesson (order #49): Bot Rise answered success to
    cancelNumber while its own order stayed "waiting for code"
    with no refund. A success reply alone is not confirmation:
    verify with getStatus twice before believing it.
    """
    data = await _supplier_call(
        supplier, "post",
        payload={"action": "cancelNumber", "id": str(external_id)})
    logger.info(
        "sms cancel ext=%s resp_keys=%s ok=%s status=%s msg=%s",
        external_id,
        list(data.keys()) if isinstance(data, dict)
        else type(data).__name__,
        (data.get("success") if isinstance(data, dict) else data),
        data.get("status") if isinstance(data, dict) else "",
        str(data.get("message") or "")[:120]
        if isinstance(data, dict) else "")
    state, _code = parse_sms_status(data)
    if state == "cancelled":
        return True
    for attempt in (1, 2):
        await asyncio.sleep(5)
        try:
            status_data = await _supplier_call(
                supplier, "get",
                params={"action": "getStatus",
                        "id": str(external_id)})
        except Exception:
            logger.exception(
                "sms cancel verify failed ext=%s", external_id)
            continue
        vstate, _vcode = parse_sms_status(status_data)
        logger.info(
            "sms cancel verify ext=%s attempt=%s state=%s "
            "status=%s keys=%s",
            external_id, attempt, vstate,
            status_data.get("status")
            if isinstance(status_data, dict) else str(status_data)[:80],
            list(status_data.keys())
            if isinstance(status_data, dict)
            else type(status_data).__name__)
        if vstate == "cancelled":
            return True
        if vstate == "code":
            return False
    return False


async def check_sms_order(bot, order_id, by_customer=False) -> str:
    """One poll for one order. Returns decision taken:
    deliver|wait|refund_timeout|refund_cancel|idle|missing."""
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return "missing"
        rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        sms = dict(rd.get("sms") or {})
        if sms.get("state") != "waiting" and not (sms.get("own_ready") and sms.get("want_new_code")):
            return "idle"
        if sms.get("own_ready"):
            from bot.web.shop import _yemenacc_fetch_code
            import asyncio as _aio
            _code, _err = await _aio.to_thread(_yemenacc_fetch_code, sms.get("email") or "", sms.get("bought_at"))
            res = {"code": _code}
            if not res.get("code"):
                return "wait"
            rd2 = dict(order.response_data or {}); sms2 = dict(rd2.get("sms") or {})
            sms2["code"] = res["code"]; sms2["state"] = "delivered"; rd2["sms"] = sms2
            order.response_data = rd2; order.status = "completed"
            from sqlalchemy import text as _text
            await session.execute(_text("UPDATE ready_accounts SET status='sold' WHERE id=:i"), {"i": sms.get("ready_account_id")})
            _prod = await session.get(SupplierProduct, order.product_id)
            if _prod is not None:
                _prod.stock = 0
                _prod.is_visible = False
            await session.commit()
            if bot is not None:
                try:
                    from bot.handlers.user.supplier_buy_admin import _admin_ids as _get_admin_ids
                    for _aid in _get_admin_ids():
                        await bot.send_message(_aid, f"✅ تم تسليم كود الحساب الجاهز بنجاح\nالطلب: #{order_id}\nالعميل: {order.user_id}", parse_mode="HTML")
                except Exception:
                    pass
            if bot is not None and int(order.user_id or 0) > 0:
                try:
                    await bot.send_message(int(order.user_id), f"✅ وصل كود حسابك الجاهز: <code>{res['code']}</code>\nبعد الدخول غيّر البريد وفعّل التحقق بخطوتين.", parse_mode="HTML")
                except Exception:
                    pass
            return "deliver"
        if not sms.get("external_id"):
            return "idle"
        supplier = await session.get(Supplier, order.supplier_id)
        user_id = order.user_id
        phone = str(sms.get("phone") or "")
    if supplier is None or not supplier.api_key:
        return "idle"
    state, code = "unknown", ""
    data = None
    try:
        data = await _supplier_call(
            supplier, "get", ready=bool(_ready_section(sms)),
            params=_status_params(sms))
        logger.info("sms status order=%s keys=%s status=%s",
                    order_id,
                    list(data.keys()) if isinstance(data, dict)
                    else type(data).__name__,
                    data.get("status") if isinstance(data, dict)
                    else str(data)[:80])
        state, code = parse_sms_status(data)
    except Exception:
        logger.exception("sms status failed order=%s", order_id)
        state = "waiting"
    # Ready number whose phone was missing at purchase time:
    # as soon as the supplier shows it, the customer gets the
    # same number+instructions+get-code message as activation.
    if _ready_section(sms) and not phone:
        _found_phone = _phone_from_status(data) \
            if isinstance(data, dict) else ""
        if _found_phone:
            phone = _found_phone
            async with Database().session() as session:
                fresh = await session.get(SupplierOrder, order_id)
                if fresh is not None:
                    rd = dict(fresh.response_data) if isinstance(
                        fresh.response_data, dict) else {}
                    sms2 = dict(rd.get("sms") or {})
                    sms2["phone"] = phone
                    rd["sms"] = sms2
                    fresh.response_data = rd
                    await session.commit()
                    sms = sms2
            if bot is not None and int(user_id or 0) > 0 and \
                    not sms.get("customer_message_id"):
                try:
                    from bot.handlers.user.supplier_buy_admin import (
                        _ready_customer_markup, _sms_customer_text)
                    _sent = await bot.send_message(
                        int(user_id),
                        _sms_customer_text(
                            order_id, phone,
                            sms.get("service"), ready=True),
                        parse_mode="HTML",
                        reply_markup=_ready_customer_markup(
                            order_id, phone))
                    async with Database().session() as session:
                        fresh = await session.get(
                            SupplierOrder, order_id)
                        if fresh is not None:
                            rd = dict(fresh.response_data) \
                                if isinstance(
                                    fresh.response_data,
                                    dict) else {}
                            sms2 = dict(rd.get("sms") or {})
                            sms2["customer_chat_id"] = _sent.chat.id
                            sms2["customer_message_id"] = \
                                _sent.message_id
                            rd["sms"] = sms2
                            fresh.response_data = rd
                            await session.commit()
                            sms = sms2
                except Exception:
                    logger.exception(
                        "ready number late notify failed %s",
                        order_id)
    elapsed = _elapsed(sms)
    if state == "code" and code:
        decision = "deliver"
    elif state == "cancelled":
        decision = "refund_cancel"
    elif elapsed > WINDOW_SECONDS:
        decision = "refund_timeout"
    else:
        return "wait"

    if decision == "deliver":
        async with Database().session() as session:
            fresh = (await session.execute(
                select(SupplierOrder)
                .where(SupplierOrder.id == order_id)
                .with_for_update())).scalar_one_or_none()
            if fresh is None:
                return decision
            rd = dict(fresh.response_data) if isinstance(
                fresh.response_data, dict) else {}
            sms = dict(rd.get("sms") or {})
            if sms.get("state") == "delivered":
                return decision
            sms.update({"state": "delivered", "code": code})
            rd["sms"] = sms
            fresh.response_data = rd
            fresh.delivered_content = f"{phone}\n{code}"
            fresh.status = "completed"
            fresh.completed_at = datetime.now(timezone.utc)
            await session.commit()
        text = "\n".join([
            f"✅ <b>وصل كود التفعيل لطلبك #{order_id}</b>",
            f"الرقم: <code>{html.escape(phone)}</code>",
            f"الكود: <code>{html.escape(code)}</code>",
            "استخدمه الآن، وشكراً لثقتك بمنصة اليمن الإلكترونية 🌟",
        ])
        await _edit_customer_message(
            bot, sms, text + "\n\nاكتمل الشراء بوصول الكود، "
            "فلا إلغاء بعد الآن. إن كان الكود خاطئاً أو انتهى، "
            "اطلبه مرة أخرى من الزر.",
            order_id=order_id, keep_code_button=True)
        if bot is not None and int(user_id or 0) > 0:
            try:
                await bot.send_message(int(user_id), text,
                                       parse_mode="HTML")
            except Exception:
                logger.exception("sms code notify failed %s", order_id)
        await _edit_admin_message(bot, sms, "\n".join([
            f"✅ <b>وصل الكود وسُلّم للعميل - الطلب #{order_id}</b>",
            f"الرقم: <code>{html.escape(phone)}</code>",
            f"الكود: <code>{html.escape(code)}</code>",
            "إن كان الكود خاطئاً أو انتهى، اطلبه مرة أخرى من الزر.",
        ]), order_id=order_id)
        if bot is not None:
            for admin_id in _admin_ids():
                try:
                    await bot.send_message(
                        admin_id,
                        (f"📩 جلب العميل كود رقم الطلب #{order_id} "
                         f"وفُعّل اشتراكه ✅ الكود: "
                         f"<code>{html.escape(code)}</code> "
                         f"(الرقم {html.escape(phone)})"
                         if by_customer else
                         f"📩 كود رقم الطلب #{order_id}: "
                         f"<code>{html.escape(code)}</code> "
                         f"(الرقم {html.escape(phone)}) — سُلّم للعميل."),
                        parse_mode="HTML")
                except Exception:
                    pass
        return decision

    # v309 (user rule): NO refund before the supplier cancel
    # is confirmed, manual or timeout. Unconfirmed: order
    # stays waiting, poller retries the supplier cancel every
    # cycle, refund lands only after confirmation.
    _supplier_cancelled = False
    if _ready_section(sms):
        # Ready orders have no documented supplier cancel call;
        # refund the customer exactly like activation and let the
        # admin recover the supplier cost with the supplier.
        _supplier_cancelled = True
        if bot is not None:
            for admin_id in _admin_ids():
                try:
                    await bot.send_message(
                        admin_id,
                        f"⚠️ رقم جاهز للطلب #{order_id} انتهى دون "
                        "كود وأُعيد مال العميل كاملاً. لا إلغاء "
                        "موثق عند المورد للجاهز، فاسترد تكلفته "
                        "منه يدوياً إن أمكن.",
                        parse_mode="HTML")
                except Exception:
                    pass
    else:
        try:
            _supplier_cancelled = await cancel_sms_at_supplier(
                supplier, sms["external_id"])
        except Exception:
            logger.exception("sms cancel on refund failed %s", order_id)
    reason = ("انتهت مهلة 20 دقيقة دون وصول كود"
              if decision == "refund_timeout"
              else "أُلغي الرقم عند المورد")
    if not _supplier_cancelled:
        _notified = bool(sms.get("cancel_pending_notified"))
        async with Database().session() as session:
            fresh = await session.get(SupplierOrder, order_id)
            if fresh is not None:
                rd = dict(fresh.response_data) if isinstance(
                    fresh.response_data, dict) else {}
                sms2 = dict(rd.get("sms") or {})
                sms2["supplier_cancel_pending"] = True
                sms2["cancel_pending_notified"] = True
                rd["sms"] = sms2
                fresh.response_data = rd
                await session.commit()
        logger.warning(
            "sms supplier cancel pending order=%s ext=%s",
            order_id, sms.get("external_id"))
        if bot is not None and not _notified:
            if int(user_id or 0) > 0:
                try:
                    await bot.send_message(int(user_id), "\n".join([
                        "💙 <b>انتهت مهلة الكود لطلبك "
                        f"#{order_id}.</b>",
                        "طلبنا إلغاء الرقم عند المورد، وبمجرد "
                        "تأكيده يُعاد مبلغك كاملاً إلى رصيدك "
                        "فوراً وسنعلمك هنا.",
                    ]), parse_mode="HTML")
                except Exception:
                    pass
            for admin_id in _admin_ids():
                try:
                    await bot.send_message(
                        admin_id,
                        f"⚠️ انتهت مهلة رقم الطلب #{order_id} "
                        "والمورد لم يؤكد الإلغاء بعد. لم يُعاد "
                        "مال العميل، والمتابعة تعيد المحاولة "
                        "حتى يتأكد الإلغاء عنده.",
                        parse_mode="HTML")
                except Exception:
                    pass
        return "cancel_pending"
    refunded = await _refund_order(order_id, reason)
    if bot is not None and int(user_id or 0) > 0 and refunded > 0:
        try:
            await bot.send_message(int(user_id), "\n".join([
                "💙 <b>عذراً يا غالي، لم يصل كود التفعيل.</b>",
                "تمت إعادة مبلغك كاملاً إلى رصيدك في المتجر فوراً.",
                "يمكنك تجربة دولة أخرى، أو التواصل مع الدعم الفني:",
                "https://yemen-subscriptions-bot.onrender.com/shop/support",
            ]), parse_mode="HTML")
        except Exception:
            pass
    await _edit_customer_message(bot, sms, "\n".join([
        f"↩️ <b>انتهى رقم الطلب #{order_id} دون كود</b>",
        f"الرقم: <code>{html.escape(phone)}</code>",
        "أُعيد مبلغك كاملاً إلى رصيدك، والطلب مغلق.",
    ]))
    await _edit_admin_message(bot, sms, "\n".join([
        f"↩️ <b>انتهى رقم الطلب #{order_id} دون كود</b>",
        f"الرقم: <code>{html.escape(phone)}</code>",
        f"{reason}، وأُعيد ${refunded} لرصيد العميل.",
        "الطلب مغلق، لا إجراء آخر.",
    ]))
    if bot is not None:
        for admin_id in _admin_ids():
            try:
                await bot.send_message(
                    admin_id,
                    f"↩️ رقم طلب #{order_id}: {reason}، "
                    f"أُعيد ${refunded} لرصيد العميل.",
                    parse_mode="HTML")
            except Exception:
                pass
    return decision


async def cancel_sms_order(bot, order_id, by_customer=True) -> str:
    """Customer/admin cancel before code. Returns:
    refunded|cancel_pending|idle|missing. Refund only after the
    supplier confirms cancellation, so a late code cannot charge
    us after the customer was refunded."""
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return "missing"
        rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        sms = dict(rd.get("sms") or {})
        if sms.get("state") != "waiting" or not sms.get("external_id"):
            return "idle"
        supplier = await session.get(Supplier, order.supplier_id)
        user_id = order.user_id
    if supplier is None or not supplier.api_key:
        return "idle"
    if _ready_section(sms) and by_customer:
        # Ready numbers: cancel is the admin's button only.
        return "idle"
    confirmed = False
    if _ready_section(sms):
        # No documented supplier cancel for ready orders; the
        # admin cancel refunds the customer in full (cost
        # recovery with the supplier stays manual, alerted).
        confirmed = True
        if bot is not None:
            for admin_id in _admin_ids():
                try:
                    await bot.send_message(
                        admin_id,
                        f"⚠️ أُلغي الرقم الجاهز للطلب #{order_id} "
                        "وأُعيد مال العميل. استرد تكلفة المورد "
                        "منه يدوياً إن أمكن.",
                        parse_mode="HTML")
                except Exception:
                    pass
    else:
        try:
            confirmed = await cancel_sms_at_supplier(
                supplier, sms["external_id"])
        except Exception:
            logger.exception("sms customer cancel failed %s", order_id)
    if not confirmed:
        if bot is not None:
            for admin_id in _admin_ids():
                try:
                    await bot.send_message(
                        admin_id,
                        f"⚠️ طلب إلغاء رقم الطلب #{order_id} "
                        f"({'العميل' if by_customer else 'المشرف'}) "
                        "لم يؤكده المورد بعد. تحقق من طلباتك عنده، "
                        "ولم يُعاد مال العميل بعد.",
                        parse_mode="HTML")
                except Exception:
                    pass
        return "cancel_pending"
    refunded = await _refund_order(
        order_id, "ألغى العميل الرقم قبل وصول الكود"
        if by_customer else "ألغى المشرف الرقم قبل وصول الكود")
    if bot is not None and int(user_id or 0) > 0 and refunded > 0:
        try:
            await bot.send_message(int(user_id), "\n".join([
                "💙 <b>تم إلغاء رقم التفعيل.</b>",
                "أُعيد مبلغك كاملاً إلى رصيدك في المتجر فوراً.",
            ]), parse_mode="HTML")
        except Exception:
            pass
    await _edit_customer_message(bot, sms, "\n".join([
        f"❌ <b>أُلغي رقم الطلب #{order_id}</b>",
        f"الرقم: <code>{html.escape(str(sms.get('phone') or ''))}</code>",
        "أُعيد مبلغك كاملاً إلى رصيدك، والطلب مغلق.",
    ]))
    await _edit_admin_message(bot, sms, "\n".join([
        f"❌ <b>أُلغي رقم الطلب #{order_id}</b>",
        f"الرقم: <code>{html.escape(str(sms.get('phone') or ''))}</code>",
        ("ألغاه العميل قبل وصول الكود" if by_customer
         else "ألغاه المشرف قبل وصول الكود")
        + f"، وأُعيد ${refunded} لرصيد العميل.",
        "الطلب مغلق، لا إجراء آخر ولا جلب كود.",
    ]))
    if bot is not None:
        for admin_id in _admin_ids():
            try:
                await bot.send_message(
                    admin_id,
                    f"↩️ أُلغي رقم الطلب #{order_id} "
                    f"وأُعيد ${refunded} لرصيد العميل.",
                    parse_mode="HTML")
            except Exception:
                pass
    return "refunded"



async def _retry_supplier_cancel(bot, order_id) -> None:
    """Retry an unconfirmed supplier cancel after timeout refund."""
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return
        rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        sms = dict(rd.get("sms") or {})
        if not sms.get("supplier_cancel_pending") or not sms.get(
                "external_id"):
            return
        supplier = await session.get(Supplier, order.supplier_id)
    if supplier is None or not supplier.api_key:
        return
    confirmed = await cancel_sms_at_supplier(
        supplier, sms["external_id"])
    if not confirmed:
        return
    # Refund only now, after supplier confirmation (v309).
    refunded = await _refund_order(
        order_id, "تأكد إلغاء الرقم عند المورد")
    async with Database().session() as session:
        fresh = await session.get(SupplierOrder, order_id)
        if fresh is not None:
            rd = dict(fresh.response_data) if isinstance(
                fresh.response_data, dict) else {}
            sms2 = dict(rd.get("sms") or {})
            sms2.pop("supplier_cancel_pending", None)
            sms2["supplier_cancelled"] = True
            rd["sms"] = sms2
            fresh.response_data = rd
            await session.commit()
    logger.info("sms supplier cancel confirmed order=%s", order_id)
    if bot is not None:
        for admin_id in _admin_ids():
            try:
                await bot.send_message(
                    admin_id,
                    f"✅ تأكد إلغاء رقم الطلب #{order_id} عند "
                    "المورد بعد إعادة المحاولة.",
                    parse_mode="HTML")
            except Exception:
                pass

async def _poll_once(bot) -> int:
    async with Database().session() as session:
        rows = (await session.execute(
            select(SupplierOrder).where(
                SupplierOrder.status.in_(("pending", "processing")),
            ).order_by(SupplierOrder.id).limit(200))).scalars().all()
        ids = [o.id for o in rows
               if isinstance(o.response_data, dict)
               and ((o.response_data.get("sms") or {}).get("state") == "waiting"
                    or (o.response_data.get("sms") or {}).get("want_new_code"))][:20]
        # v309: refunded orders whose supplier cancel is still
        # unconfirmed keep retrying until it lands there.
        retry_rows = (await session.execute(
            select(SupplierOrder).where(
                SupplierOrder.status == "rejected",
            ).order_by(SupplierOrder.id.desc()).limit(100))
        ).scalars().all()
        retry_ids = [o.id for o in retry_rows
                     if isinstance(o.response_data, dict)
                     and (o.response_data.get("sms") or {}).get(
                         "supplier_cancel_pending")][:10]
    for oid in ids:
        try:
            await check_sms_order(bot, oid)
        except Exception:
            logger.exception("sms poll failed order=%s", oid)
        await asyncio.sleep(1)
    for oid in retry_ids:
        try:
            await _retry_supplier_cancel(bot, oid)
        except Exception:
            logger.exception(
                "sms supplier cancel retry failed order=%s", oid)
        await asyncio.sleep(1)
    return len(ids)


async def _loop(bot):
    await asyncio.sleep(30)
    while True:
        try:
            await _poll_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("sms poll loop error")
        await asyncio.sleep(POLL_SECONDS)


def start_sms_poller(bot) -> None:
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.get_running_loop().create_task(_loop(bot))
    logger.info("Bot Rise SMS poller started (every %ss)",
                POLL_SECONDS)


async def stop_sms_poller() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        _task = None
