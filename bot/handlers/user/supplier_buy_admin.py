"""Supplier order  admin handlers (send content + reject)."""
from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from decimal import Decimal

from aiogram import Router, F, Bot
from aiogram.types import (
    CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select

from bot.database.main import Database
from bot.database.models.main import (
    LocalSubscription,
    LocalSubscriptionCode,
    LocalSubscriptionOrder,
    SupplierOrder, SupplierProduct, Supplier, User,
)
from bot.states import SupplierBuy
from bot.i18n import get_user_locale
from bot.misc.services.updates_channel import send_purchase_post
from bot.misc import EnvKeys


logger = logging.getLogger(__name__)
router = Router()
NL = chr(10)


def _fmt(value) -> str:
    try:
        return f"{Decimal(str(value)).quantize(Decimal(chr(39) + chr(48) + chr(46) + chr(48) + chr(49) + chr(39)))}" + chr(36)
    except Exception:
        return f"{value}$"


async def _safe_answer(call: CallbackQuery):
    try:
        await call.answer()
    except TelegramBadRequest:
        pass


def _admin_ids() -> list[int]:
    result = []
    admins_raw = getattr(EnvKeys, "ADMINS", None)
    if admins_raw:
        if isinstance(admins_raw, (list, tuple, set)):
            for x in admins_raw:
                try:
                    result.append(int(x))
                except (ValueError, TypeError):
                    pass
        else:
            for p in str(admins_raw).split(","):
                p = p.strip()
                if p:
                    try:
                        result.append(int(p))
                    except ValueError:
                        pass
    owner = getattr(EnvKeys, "OWNER_ID", None)
    if owner:
        try:
            result.append(int(owner))
        except (ValueError, TypeError):
            pass
    return list(dict.fromkeys(result))


def _is_admin(user_id: int) -> bool:
    return user_id in _admin_ids()


async def _replace_caption_or_text(call: CallbackQuery, new_caption: str, new_markup=None):
    try:
        await call.message.edit_caption(caption=new_caption, parse_mode="HTML", reply_markup=new_markup)
        return
    except TelegramBadRequest:
        pass
    try:
        await call.message.edit_text(new_caption, parse_mode="HTML", reply_markup=new_markup)
    except TelegramBadRequest:
        pass


# ============================================================
#  SEND CONTENT (deliver subscription)
# ============================================================

@router.callback_query(F.data.startswith("sb_send_content:"))
async def supplier_send_content_start(call: CallbackQuery, state: FSMContext) -> None:
    """Admin clicked "send subscription"  enter FSM to type content."""
    await _safe_answer(call)

    if not _is_admin(call.from_user.id):
        await call.answer("ليس لديك صلاحية.", show_alert=True)
        return

    try:
        order_id = int((call.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await call.answer("معرّف غير صالح.", show_alert=True)
        return

    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            await call.answer("الطلب غير موجود.", show_alert=True)
            return

        if order.status not in ("pending", "processing"):
            await call.answer(f"الطلب في حالة: {order.status}.", show_alert=True)
            return

        buyer_id = order.user_id
        quantity = order.quantity

        product = await session.get(SupplierProduct, order.product_id)
        product_name = str(product.name) if product else ""

    await state.update_data(admin_order_id=order_id, admin_buyer_id=buyer_id)
    await state.set_state(SupplierBuy.waiting_delivery_content)

    text = NL.join([
        f"{chr(0x1F4E4)} <b>إرسال الاشتراك - الطلب #{order_id}</b>",
        "====================",
        f"العميل: <code>{buyer_id}</code>",
        f"المنتج: <b>{product_name}</b>",
        f"الكمية: <b>{quantity}</b>",
        "",
        f"<b>{chr(0x270D)} الصق الكود / الرابط / التعليمات:</b>",
        "",
        "للالغاء: <code>/cancel</code>",
    ])

    try:
        await call.message.answer(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass


@router.message(SupplierBuy.waiting_delivery_content, F.text)
async def supplier_send_content_receive(message: Message, state: FSMContext) -> None:
    """Admin sent the content  deliver to buyer."""
    if not _is_admin(message.from_user.id):
        await message.answer("ليس لديك صلاحية.")
        await state.clear()
        return

    content = (message.text or "").strip()

    if content == "/cancel":
        await state.clear()
        await message.answer("تم الالغاء.")
        return

    if len(content) < 2:
        await message.answer("النص قصير جدا.")
        return

    if len(content) > 4000:
        await message.answer("النص طويل جدا (الحد 4000 حرف).")
        return

    data = await state.get_data()
    order_id = data.get("admin_order_id")
    buyer_id = data.get("admin_buyer_id")

    if not order_id or not buyer_id:
        await message.answer("انتهت الجلسة.")
        await state.clear()
        return

    admin_id = message.from_user.id

    # Save to DB
    try:
        async with Database().session() as session:
            order = (await session.execute(
                select(SupplierOrder).where(SupplierOrder.id == order_id).with_for_update()
            )).scalar_one_or_none()

            if order is None:
                await message.answer("الطلب غير موجود.")
                await state.clear()
                return

            if order.status not in ("pending", "processing"):
                await message.answer(f"الطلب في حالة: {order.status}.")
                await state.clear()
                return

            order.status = "completed"
            order.completed_at = datetime.now(timezone.utc)
            order.response_data = {**(order.response_data or {}), "content": content, "delivered_by": admin_id}

            await session.commit()

            quantity = order.quantity
            total = _fmt(order.selling_price) if order.selling_price else "-"
            _unit_price = order.selling_price

            product = await session.get(SupplierProduct, order.product_id)
            product_name = str(product.name) if product else "-"

    except Exception as e:
        logger.exception("Failed to save delivery: %s", e)
        await message.answer("حدث خطأ. حاول مجددا.")
        return

    # Send to buyer
    bot: Bot = message.bot
    buyer_text = NL.join([
        (f"{chr(0x1F381)} <b>Your order has been delivered successfully!</b>" if get_user_locale(buyer_id) == "en" else f"{chr(0x1F381)} <b>تم تسليم طلبك بنجاح!</b>"),
        "====================",
        (f"Product: <b>{product_name}</b>" if get_user_locale(buyer_id) == "en" else f"المنتج: <b>{product_name}</b>"),
        (f"Quantity: <b>{quantity}</b>" if get_user_locale(buyer_id) == "en" else f"الكمية: <b>{quantity}</b>"),
        (f"Order number: <code>#{order_id}</code>" if get_user_locale(buyer_id) == "en" else f"رقم الطلب: <code>#{order_id}</code>"),
        "====================",
        (f"<b>{chr(0x1F4CB)} Details:</b>" if get_user_locale(buyer_id) == "en" else f"<b>{chr(0x1F4CB)} التفاصيل:</b>"),
        "",
        content,
        "",
        "====================",
        (f"{chr(0x1F4A1)} Keep this message." if get_user_locale(buyer_id) == "en" else f"{chr(0x1F4A1)} احتفظ بهذه الرسالة."),
    ])

    try:
        await bot.send_message(
            chat_id=buyer_id,
            text=buyer_text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=(chr(0x1F519) + " Back to store" if get_user_locale(buyer_id) == "en" else chr(0x1F519) + " رجوع للمتجر"), callback_data="shop", style="primary"),
            ]]),
        )
    except Exception as e:
        logger.warning("Failed to send content to buyer %s: %s", buyer_id, e)
        await message.answer(f"تم الحفظ لكن فشل الارسال للعميل: {e}")
        await state.clear()
        return

    # Update admin
    await message.answer(
        NL.join([
            f"{chr(0x2705)} <b>تم التسليم - الطلب #{order_id}</b>",
            "====================",
            f"العميل: <code>{buyer_id}</code>",
            f"المنتج: <b>{product_name}</b>",
            f"الكمية: <b>{quantity}</b>",
            "====================",
            f"{chr(0x1F4E8)} تم ارسال المحتوى للعميل",
        ]),
        parse_mode="HTML",
    )

    try:
        _qty_s = int(quantity or 1)
        _up_s = Decimal(str(_unit_price or 0)) if "_unit_price" in dir() else Decimal("0")
        _total_s = _fmt((_up_s * _qty_s).quantize(Decimal("0.01")))
        await send_purchase_post(message.bot, product_name, _qty_s, _total_s, "رصيد البوت", buyer_id, order_id)
    except Exception as _e:
        logger.warning("Failed to post purchase: %s", _e)
    await state.clear()


# ============================================================
#  REJECT (with reason + auto refund)
# ============================================================

@router.callback_query(F.data.startswith("sb_reject:"))
async def supplier_reject_start(call: CallbackQuery, state: FSMContext) -> None:
    """Admin clicked reject  ask for reason."""
    await _safe_answer(call)

    if not _is_admin(call.from_user.id):
        await call.answer("ليس لديك صلاحية.", show_alert=True)
        return

    try:
        order_id = int((call.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await call.answer("معرّف غير صالح.", show_alert=True)
        return

    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            await call.answer("الطلب غير موجود.", show_alert=True)
            return

        if order.status not in ("pending", "processing"):
            await call.answer(f"الطلب في حالة: {order.status}.", show_alert=True)
            return

        buyer_id = order.user_id

    await state.update_data(reject_order_id=order_id, reject_buyer_id=buyer_id)
    await state.set_state(SupplierBuy.waiting_reject_reason)

    text = NL.join([
        f"{chr(0x274C)} <b>رفض الطلب #{order_id}</b>",
        "====================",
        f"العميل: <code>{buyer_id}</code>",
        "",
        "<b>اكتب سبب الرفض:</b>",
        "(سيتم ارساله للعميل وارجاع رصيده)",
        "",
        "للالغاء: <code>/cancel</code>",
    ])

    try:
        await call.message.answer(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass


@router.message(SupplierBuy.waiting_reject_reason, F.text)
async def supplier_reject_reason_receive(message: Message, state: FSMContext) -> None:
    """Admin sent the reject reason  notify buyer + refund."""
    if not _is_admin(message.from_user.id):
        await message.answer("ليس لديك صلاحية.")
        await state.clear()
        return

    reason = (message.text or "").strip()

    if reason == "/cancel":
        await state.clear()
        await message.answer("تم الالغاء.")
        return

    if len(reason) < 2:
        await message.answer("اكتب سبب اوضح.")
        return

    data = await state.get_data()
    order_id = data.get("reject_order_id")
    buyer_id = data.get("reject_buyer_id")

    if not order_id or not buyer_id:
        await message.answer("انتهت الجلسة.")
        await state.clear()
        return

    refund_amount = Decimal("0")
    product_name = "-"

    try:
        async with Database().session() as session:
            order = (await session.execute(
                select(SupplierOrder).where(SupplierOrder.id == order_id).with_for_update()
            )).scalar_one_or_none()

            if order is None:
                await message.answer("الطلب غير موجود.")
                await state.clear()
                return

            if order.status not in ("pending", "processing"):
                await message.answer(f"الطلب في حالة: {order.status}.")
                await state.clear()
                return

            # Refund only if paid via balance
            if order.selling_price and order.quantity:
                refund_amount = (Decimal(str(order.selling_price)) * order.quantity).quantize(Decimal("0.01"))

                user = (await session.execute(
                    select(User).where(User.telegram_id == buyer_id).with_for_update()
                )).scalar_one_or_none()

                if user is not None:
                    current = Decimal(str(user.balance or 0))
                    user.balance = (current + refund_amount).quantize(Decimal("0.01"))

                # Restore stock
                product = (await session.execute(
                    select(SupplierProduct).where(SupplierProduct.id == order.product_id).with_for_update()
                )).scalar_one_or_none()

                if product is not None and not product.is_unlimited:
                    product.stock = int(product.stock or 0) + int(order.quantity or 1)
                    product_name = str(product.name)

            order.status = "failed"
            order.completed_at = datetime.now(timezone.utc)
            order.error_message = reason[:500]

            await session.commit()

    except Exception as e:
        logger.exception("Failed to reject order: %s", e)
        await message.answer("حدث خطأ. حاول مجددا.")
        return

    # Send to buyer
    bot: Bot = message.bot
    buyer_text = NL.join([
        (f"{chr(0x274C)} <b>Sorry, your order could not be delivered.</b>" if get_user_locale(buyer_id) == "en" else f"{chr(0x274C)} <b>ناسف، لم يتم تسليم طلبك.</b>"),
        "====================",
        (f"Product: <b>{product_name}</b>" if get_user_locale(buyer_id) == "en" else f"المنتج: <b>{product_name}</b>"),
        (f"Order number: <code>#{order_id}</code>" if get_user_locale(buyer_id) == "en" else f"رقم الطلب: <code>#{order_id}</code>"),
        "====================",
        (f"<b>Reason:</b>" if get_user_locale(buyer_id) == "en" else f"<b>السبب:</b>"),
        "",
        reason,
        "",
        "====================",
    ])

    if refund_amount > 0:
        buyer_text += NL + (f"{chr(0x1F4B0)} <b>{_fmt(refund_amount)}</b> has been refunded to your balance." if get_user_locale(buyer_id) == "en" else f"{chr(0x1F4B0)} تم ارجاع <b>{_fmt(refund_amount)}</b> الى رصيدك.")

    try:
        await bot.send_message(
            chat_id=buyer_id,
            text=buyer_text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=(chr(0x1F519) + " Back to store" if get_user_locale(buyer_id) == "en" else chr(0x1F519) + " رجوع للمتجر"), callback_data="shop", style="primary"),
            ]]),
        )
    except Exception as e:
        logger.warning("Failed to notify buyer: %s", e)

    # Update admin
    await message.answer(
        NL.join([
            f"{chr(0x2705)} <b>تم رفض الطلب #{order_id}</b>",
            f"تم ارسال الاشعار للعميل وارجاع رصيده: <b>{_fmt(refund_amount)}</b>",
        ]),
        parse_mode="HTML",
    )

    await state.clear()

# ============================================================
#  v14 — DIRECT PURCHASE REVIEW (site orders: buy_approve / buy_reject)
# ============================================================
# Site-created direct-purchase orders (wallet photo / TxID) arrive here
# for admin review. Approve confirms the payment; reject fails the order
# and refunds the paid amount to the customer's site balance.
# NOTE: LocalSubscriptionOrder has no error_message / completed_at columns,
# so a local reject reason goes to admin_note and the decision time to
# decided_at. SupplierOrder uses error_message + completed_at.
# NOTE: the site orders page is the delivery channel for email/Google
# customers (negative telegram ids); Telegram buyer messages below are
# best-effort and must never fail the review itself.


class BuyReview(StatesGroup):
    """FSM for the v14 site direct-purchase review (reject reason only)."""

    waiting_reject_reason = State()


# --- v14-helpers-BEGIN ---
def _is_pending_review_local(order) -> bool:
    """True when a local order is still awaiting payment review."""
    return (getattr(order, "status", "") or "") == "pending" and (
        getattr(order, "payment_type", "") or ""
    ) == "wallet"


def _is_pending_review_supplier(order) -> bool:
    """True when a supplier order is still awaiting payment review."""
    rd = getattr(order, "response_data", None) or {}
    return (getattr(order, "status", "") or "") == "pending" and (
        (rd.get("payment_method") or "") == "wallet"
    )


async def _approve_buy_local(session, order, admin_id):
    """Approve a pending-review local order. Mutates order/codes; caller commits.

    Returns a result dict: {"ok": bool, "reason": str, ...}.
    Idempotent: a second call returns ok=False ("not_pending_review") and
    changes nothing. Balance is NEVER touched here (nothing was deducted:
    the customer paid externally) and no Operations row is written.
    """
    if not _is_pending_review_local(order):
        return {"ok": False, "reason": "not_pending_review", "status": order.status}

    sub = await session.get(LocalSubscription, order.subscription_id)
    if sub is None:
        return {"ok": False, "reason": "sub_missing", "status": order.status}

    delivery_type = (sub.delivery_type or "codes").lower()
    qty = int(order.quantity or 1)
    now = datetime.now(timezone.utc)

    if delivery_type == "codes":
        cpp = max(1, int(sub.codes_per_purchase or 1))
        required = qty * cpp
        result = await session.execute(
            select(LocalSubscriptionCode)
            .where(
                LocalSubscriptionCode.subscription_id == sub.id,
                LocalSubscriptionCode.is_used == False,  # noqa: E712
            )
            .order_by(LocalSubscriptionCode.id)
            .limit(required)
            .with_for_update()
        )
        codes = list(result.scalars().all())
        if len(codes) < required:
            return {
                "ok": False,
                "reason": "insufficient_codes",
                "status": order.status,
                "required": required,
                "available": len(codes),
            }
        for code in codes:
            code.is_used = True
            code.used_by = order.user_id
            code.order_id = order.id
            code.used_at = now
        order.delivered_content = NL.join(f" {c.content}" for c in codes)
        order.status = "completed"
        order.decided_at = now
        order.admin_id = admin_id
        return {
            "ok": True,
            "kind": "local",
            "delivery_type": "codes",
            "status": "completed",
            "codes": [c.content for c in codes],
            "buyer_id": order.user_id,
            "subscription_name": str(sub.name),
            "quantity": qty,
        }

    # invite / manual: the purchase is confirmed; the customer data (if any)
    # is collected on the SITE orders page, not in this bot.
    field_type = (sub.invite_field_type or "email").lower()
    needs_data = delivery_type == "invite" and field_type != "none"
    order.awaiting_data = bool(needs_data)
    order.awaiting_field_type = field_type if needs_data else None
    order.status = "completed"
    order.decided_at = now
    order.admin_id = admin_id
    return {
        "ok": True,
        "kind": "local",
        "delivery_type": delivery_type,
        "status": "completed",
        "awaiting_data": bool(needs_data),
        "awaiting_field_type": field_type if needs_data else None,
        "buyer_id": order.user_id,
        "subscription_name": str(sub.name),
        "quantity": qty,
    }


async def _approve_buy_supplier(session, order, admin_id):
    """Approve a pending-review supplier order. Mutates order/product; caller commits.

    Stock is decremented here (site photo orders do NOT decrement stock at
    creation) and the order stays "pending" so the admin can then deliver
    via sb_send_content or reject via sb_reject. The approval is recorded
    in response_data WITHOUT wiping the payment proof. Idempotent: a second
    call returns ok=False ("not_pending_review") and changes nothing.
    """
    if not _is_pending_review_supplier(order):
        return {"ok": False, "reason": "not_pending_review", "status": order.status}

    product = await session.get(SupplierProduct, order.product_id)
    if product is None:
        return {"ok": False, "reason": "product_missing", "status": order.status}

    qty = int(order.quantity or 1)
    decremented = False
    if not product.is_unlimited:
        if int(product.stock or 0) < qty:
            return {
                "ok": False,
                "reason": "insufficient_stock",
                "status": order.status,
                "stock": int(product.stock or 0),
                "required": qty,
            }
        product.stock = max(0, int(product.stock or 0) - qty)
        decremented = True

    rd = order.response_data or {}
    order.response_data = {**rd, "approved_by": admin_id, "stock_decremented": decremented}
    # status stays "pending": delivery still awaits the admin.
    return {
        "ok": True,
        "kind": "supplier",
        "status": "pending",
        "stock_decremented": decremented,
        "buyer_id": order.user_id,
        "product_id": order.product_id,
        "supplier_id": order.supplier_id,
        "product_name": str(product.name),
        "quantity": qty,
        "total": (Decimal(str(order.selling_price or 0)) * qty).quantize(Decimal("0.01")),
        "payment_method_name": str(rd.get("payment_method_name") or "-"),
    }


async def _reject_buy_order(session, order, kind, reason, admin_id):
    """Reject a pending-review order and refund the paid amount to the
    customer's site balance. Mutates order (+user balance, +product stock
    when applicable); caller commits.

    STOCK RULE (explicit): stock is restored ONLY when it was decremented
    at approval, i.e. response_data["stock_decremented"] is True. Site
    photo orders do NOT decrement stock at creation, so rejecting a
    pending-review supplier order restores NOTHING. If an approved order
    (stock already decremented) is rejected afterwards, the stock IS
    restored here. Local orders never touch stock in this function.
    """
    reason = (reason or "").strip()[:500]
    now = datetime.now(timezone.utc)

    if kind == "local":
        if not _is_pending_review_local(order):
            return {"ok": False, "reason": "not_pending_review", "status": order.status}
        total = Decimal(str(order.total_price or 0)).quantize(Decimal("0.01"))
    elif kind == "supplier":
        if not _is_pending_review_supplier(order):
            return {"ok": False, "reason": "not_pending_review", "status": order.status}
        total = (
            Decimal(str(order.selling_price or 0)) * int(order.quantity or 1)
        ).quantize(Decimal("0.01"))
    else:
        return {"ok": False, "reason": "bad_kind", "status": getattr(order, "status", None)}

    refunded = Decimal("0")
    user = await session.get(User, order.user_id)
    if user is not None and total > 0:
        user.balance = (Decimal(str(user.balance or 0)) + total).quantize(Decimal("0.01"))
        refunded = total

    stock_restored = False
    if kind == "supplier":
        rd = dict(order.response_data or {})
        if rd.get("stock_decremented"):
            product = await session.get(SupplierProduct, order.product_id)
            if product is not None and not product.is_unlimited:
                product.stock = int(product.stock or 0) + int(order.quantity or 1)
                stock_restored = True
            rd["stock_decremented"] = False
        rd["rejected_by"] = admin_id
        order.response_data = rd

    order.status = "failed"
    if kind == "local":
        # LocalSubscriptionOrder has no error_message / completed_at columns.
        order.decided_at = now
        order.admin_id = admin_id
        order.admin_note = reason
    else:
        order.completed_at = now
        order.error_message = reason

    return {
        "ok": True,
        "kind": kind,
        "status": "failed",
        "refunded": refunded,
        "total": total,
        "stock_restored": stock_restored,
        "buyer_id": order.user_id,
    }


async def _notify_buyer_best_effort(bot, buyer_id, text):
    """Send a Telegram message to the buyer; never raises. Returns True on
    success. Email/Google customers have negative ids, so the send fails
    and only a warning is logged — the site orders page is their channel."""
    try:
        await bot.send_message(chat_id=buyer_id, text=text, parse_mode="HTML")
    except Exception as e:
        logger.warning("Failed to notify buyer %s: %s", buyer_id, e)
        return False
    return True


def _supplier_admin_notification(order_id, buyer_id, product, supplier, qty, total, payment_method_name):
    """Standard supplier admin notification (same text/buttons as the
    balance path): sb_send_content / sb_reject, plus the supplier bot link.
    Returns (text, markup)."""
    product_name = str(getattr(product, "name", "-") or "-")
    product_external_id = str(getattr(product, "external_id", "") or "")
    product_in_local = bool(getattr(product, "show_in_local", False))
    supplier_id = int(getattr(product, "supplier_id", 0) or 0)
    supplier_name = "-"
    supplier_internal_name = "-"
    supplier_icon = ""
    if supplier is not None:
        supplier_name = str(
            getattr(supplier, "display_name", None) or getattr(supplier, "name", "-") or "-"
        )
        supplier_internal_name = str(getattr(supplier, "name", "-") or "-")
        supplier_icon = str(getattr(supplier, "icon_emoji", "") or "")

    if product_in_local:
        supplier_note = "<b>ملاحظة: هذا المنتج منقول إلى الاشتراكات المميزة، لذلك لن يظهر في قسم الموردين في البوت. اشترِه من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"
    else:
        supplier_note = "<b>اشترِ المنتج من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"

    text = NL.join([
        f"{supplier_icon} <b>طلب شراء جديد من {supplier_name}</b>",
        "====================",
        f"رقم الطلب: <code>#{order_id}</code>",
        f"العميل: <code>{buyer_id}</code>",
        f"المنتج: <b>{product_name}</b>",
        f"المورد: <b>{supplier_name}</b>",
        f"اسم المورد الداخلي: <b>{supplier_internal_name}</b> (ID: {supplier_id})",
        f"المعرّف الخارجي: <code>{product_external_id or '-'}</code>",
        f"الكمية: <b>{qty}</b>",
        f"الاجمالي: <b>{_fmt(total)}</b>",
        f"طريقة الدفع: <b>{payment_method_name}</b> (تحويل يدوي - تمت الموافقة على السند)",
        "====================",
        supplier_note,
    ])

    SUPPLIER_TELEGRAM_BOTS = {1: "stackvault_bot", 2: "Pandora_Digital_bot", 6: "storeBatmanBot"}
    supplier_telegram_bot = SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
    rows: list[list[InlineKeyboardButton]] = []
    if supplier_telegram_bot:
        rows.append([InlineKeyboardButton(
            text=f"فتح بوت {supplier_internal_name} في تيليجرام",
            url=f"https://t.me/{supplier_telegram_bot}",
            style="primary",
        )])
    rows.append([InlineKeyboardButton(
        text=chr(0x1F4E4) + " إرسال الاشتراك للعميل",
        callback_data=f"sb_send_content:{order_id}",
        style="success",
    )])
    rows.append([InlineKeyboardButton(
        text=chr(0x274C) + " رفض الطلب",
        callback_data=f"sb_reject:{order_id}",
        style="danger",
    )])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


# --- v14-helpers-END ---


# ============================================================
#  BUY APPROVE (site direct purchase)
# ============================================================

@router.callback_query(F.data.startswith("buy_approve:"))
async def buy_approve_start(call: CallbackQuery, state: FSMContext) -> None:
    """Admin approved a site direct-purchase order (buy_approve:{kind}:{id})."""
    await _safe_answer(call)

    if not _is_admin(call.from_user.id):
        await call.answer("ليس لديك صلاحية.", show_alert=True)
        return

    try:
        _, kind, order_id_s = (call.data or "").split(":")
        order_id = int(order_id_s)
        if kind not in ("local", "supplier"):
            raise ValueError("bad kind")
    except (ValueError, AttributeError):
        await call.answer("معرّف غير صالح.", show_alert=True)
        return

    admin_id = call.from_user.id

    try:
        async with Database().session() as session:
            if kind == "local":
                order = (await session.execute(
                    select(LocalSubscriptionOrder)
                    .where(LocalSubscriptionOrder.id == order_id)
                    .with_for_update()
                )).scalar_one_or_none()
            else:
                order = (await session.execute(
                    select(SupplierOrder)
                    .where(SupplierOrder.id == order_id)
                    .with_for_update()
                )).scalar_one_or_none()

            if order is None:
                await call.answer("الطلب غير موجود.", show_alert=True)
                return

            if kind == "local":
                if not _is_pending_review_local(order):
                    await call.answer(
                        f"الطلب في حالة: {order.status} — تمت مراجعته من قبل.",
                        show_alert=True,
                    )
                    return
                result = await _approve_buy_local(session, order, admin_id)
            else:
                if not _is_pending_review_supplier(order):
                    await call.answer(
                        f"الطلب في حالة: {order.status} — تمت مراجعته من قبل.",
                        show_alert=True,
                    )
                    return
                result = await _approve_buy_supplier(session, order, admin_id)

            if not result.get("ok"):
                reason = result.get("reason")
                if reason == "insufficient_codes":
                    await call.answer(
                        f"الأكواد المتاحة لا تكفي (المطلوب {result.get('required')}، المتاح {result.get('available')}). بقي الطلب قيد الانتظار.",
                        show_alert=True,
                    )
                elif reason == "insufficient_stock":
                    await call.answer(
                        f"المخزون لا يكفي (المطلوب {result.get('required')}، المتاح {result.get('stock')}). بقي الطلب قيد الانتظار.",
                        show_alert=True,
                    )
                elif reason in ("sub_missing", "product_missing"):
                    await call.answer("الاشتراك / المنتج غير موجود.", show_alert=True)
                else:
                    await call.answer(
                        f"الطلب في حالة: {result.get('status')}.", show_alert=True
                    )
                return

            # Capture everything the notifications need before commit.
            buyer_id = result.get("buyer_id")
            notify = {"kind": kind, "result": result, "order_id": order_id}
            if kind == "local" and result.get("delivery_type") == "codes":
                notify["delivered_content"] = order.delivered_content
            if kind == "supplier":
                notify["product_id"] = result.get("product_id")
                notify["supplier_id"] = result.get("supplier_id")

            await session.commit()

    except Exception as e:
        logger.exception("Failed to approve buy order: %s", e)
        await call.answer("حدث خطأ. حاول مجددا.", show_alert=True)
        return

    bot: Bot = call.bot
    result = notify["result"]

    if kind == "local":
        sub_name = result.get("subscription_name", "-")
        qty = result.get("quantity", 1)
        if result.get("delivery_type") == "codes":
            codes_lines = []
            for c in result.get("codes", []):
                for _line in str(c).splitlines():
                    _line = _line.strip()
                    if not _line:
                        continue
                    if ": " in _line:
                        _label, _value = _line.split(": ", 1)
                        _value = _value.strip()
                        if _value:
                            codes_lines.append(f"{html.escape(_label.strip(), quote=False)}: <code>{html.escape(_value, quote=False)}</code>")
                        else:
                            codes_lines.append(f"<code>{html.escape(_line, quote=False)}</code>")
                    else:
                        codes_lines.append(f"<code>{html.escape(_line, quote=False)}</code>")
            buyer_text = NL.join([
                f"{chr(0x2705)} <b>تمت الموافقة على دفعتك!</b>",
                "====================",
                f"المنتج: <b>{sub_name}</b>",
                f"الكمية: <b>{qty}</b>",
                f"رقم الطلب: <code>#{order_id}</code>",
                "====================",
                f"<b>{chr(0x1F4CB)} الأكواد / المفاتيح الخاصة بك:</b>",
                "",
                *codes_lines,
                "",
                "====================",
                f"{chr(0x1F4A1)} احتفظ بهذه الأكواد — لن تُعرض مرة أخرى.",
            ])
            await call.answer("تمت الموافقة وإرسال الأكواد للعميل.")
        elif result.get("awaiting_data"):
            field_titles = {
                "email": "البريد الإلكتروني",
                "phone": "رقم الجوال",
                "username": "اسم المستخدم",
                "telegram_id": "معرّف تيليجرام",
                "text": "النص المطلوب",
            }
            field_label = field_titles.get(result.get("awaiting_field_type") or "", "البيانات المطلوبة")
            buyer_text = NL.join([
                f"{chr(0x2705)} <b>تمت الموافقة على دفعتك!</b>",
                "====================",
                f"المنتج: <b>{sub_name}</b>",
                f"الكمية: <b>{qty}</b>",
                f"رقم الطلب: <code>#{order_id}</code>",
                "====================",
                f"يرجى إدخال <b>{field_label}</b> من صفحة طلباتي في الموقع ليتم تفعيل اشتراكك.",
                "",
                f"{chr(0x23F3)} جاري تفعيل اشتراكك من قبل المشرف — يرجى الانتظار.",
            ])
            await call.answer("تمت الموافقة. سيُطلب من العميل إدخال بياناته في الموقع.")
        else:
            buyer_text = NL.join([
                f"{chr(0x2705)} <b>تمت الموافقة على دفعتك!</b>",
                "====================",
                f"المنتج: <b>{sub_name}</b>",
                f"الكمية: <b>{qty}</b>",
                f"رقم الطلب: <code>#{order_id}</code>",
                "====================",
                f"{chr(0x23F3)} جاري تفعيل اشتراكك من قبل المشرف — يرجى الانتظار.",
            ])
            await call.answer("تمت الموافقة.")
        await _notify_buyer_best_effort(bot, buyer_id, buyer_text)
        return

    # supplier: order stays pending — send the STANDARD admin notification
    # (sb_send_content / sb_reject) so the admin can deliver or reject.
    try:
        async with Database().session() as session:
            product = await session.get(SupplierProduct, notify["product_id"])
            supplier = await session.get(Supplier, notify["supplier_id"])
    except Exception as e:
        logger.exception("Failed to load supplier info for approval notice: %s", e)
        product = None
        supplier = None

    admin_text, admin_markup = _supplier_admin_notification(
        order_id,
        buyer_id,
        product,
        supplier,
        result.get("quantity", 1),
        result.get("total", Decimal("0")),
        result.get("payment_method_name", "-"),
    )
    for _admin_id in _admin_ids():
        try:
            await bot.send_message(
                _admin_id, admin_text, parse_mode="HTML", reply_markup=admin_markup
            )
        except Exception as e:
            logger.warning("Failed to notify admin %s: %s", _admin_id, e)

    buyer_text = NL.join([
        f"{chr(0x2705)} <b>تمت الموافقة على دفعتك!</b>",
        "====================",
        f"المنتج: <b>{result.get('product_name', '-')}</b>",
        f"الكمية: <b>{result.get('quantity', 1)}</b>",
        f"رقم الطلب: <code>#{order_id}</code>",
        "====================",
        "سيتم ارسال تفاصيل المنتج اليك قريبا.",
    ])
    await _notify_buyer_best_effort(bot, buyer_id, buyer_text)
    await call.answer("تمت الموافقة. أُرسل إشعار التسليم للمشرفين.")


# ============================================================
#  BUY REJECT (site direct purchase, two-step with reason)
# ============================================================

@router.callback_query(F.data.startswith("buy_reject:"))
async def buy_reject_start(call: CallbackQuery, state: FSMContext) -> None:
    """Admin clicked reject on a site order — ask for the reason."""
    await _safe_answer(call)

    if not _is_admin(call.from_user.id):
        await call.answer("ليس لديك صلاحية.", show_alert=True)
        return

    try:
        _, kind, order_id_s = (call.data or "").split(":")
        order_id = int(order_id_s)
        if kind not in ("local", "supplier"):
            raise ValueError("bad kind")
    except (ValueError, AttributeError):
        await call.answer("معرّف غير صالح.", show_alert=True)
        return

    async with Database().session() as session:
        if kind == "local":
            order = await session.get(LocalSubscriptionOrder, order_id)
            pending = _is_pending_review_local(order) if order is not None else False
        else:
            order = await session.get(SupplierOrder, order_id)
            pending = _is_pending_review_supplier(order) if order is not None else False

        if order is None:
            await call.answer("الطلب غير موجود.", show_alert=True)
            return

        if not pending:
            await call.answer(
                f"الطلب في حالة: {order.status} — تمت مراجعته من قبل.",
                show_alert=True,
            )
            return

        buyer_id = order.user_id

    await state.update_data(
        buy_reject_kind=kind,
        buy_reject_order_id=order_id,
        buy_reject_buyer_id=buyer_id,
    )
    await state.set_state(BuyReview.waiting_reject_reason)

    text = NL.join([
        f"{chr(0x274C)} <b>رفض الطلب #{order_id}</b>",
        "====================",
        f"العميل: <code>{buyer_id}</code>",
        "",
        "<b>اكتب سبب الرفض:</b>",
        "(سيتم ارساله للعميل وارجاع المبلغ المدفوع الى رصيده في الموقع)",
        "",
        "للالغاء: <code>/cancel</code>",
    ])

    try:
        await call.message.answer(text, parse_mode="HTML")
    except TelegramBadRequest:
        pass


@router.message(BuyReview.waiting_reject_reason, F.text)
async def buy_reject_reason_receive(message: Message, state: FSMContext) -> None:
    """Admin sent the reject reason — fail the order + refund + notify buyer."""
    if not _is_admin(message.from_user.id):
        await message.answer("ليس لديك صلاحية.")
        await state.clear()
        return

    reason = (message.text or "").strip()

    if reason == "/cancel":
        await state.clear()
        await message.answer("تم الالغاء.")
        return

    if len(reason) < 2:
        await message.answer("اكتب سبب اوضح.")
        return

    data = await state.get_data()
    kind = data.get("buy_reject_kind")
    order_id = data.get("buy_reject_order_id")
    buyer_id = data.get("buy_reject_buyer_id")

    if not kind or not order_id or not buyer_id:
        await message.answer("انتهت الجلسة.")
        await state.clear()
        return

    admin_id = message.from_user.id
    refunded = Decimal("0")
    product_name = "-"

    try:
        async with Database().session() as session:
            if kind == "local":
                order = (await session.execute(
                    select(LocalSubscriptionOrder)
                    .where(LocalSubscriptionOrder.id == order_id)
                    .with_for_update()
                )).scalar_one_or_none()
            else:
                order = (await session.execute(
                    select(SupplierOrder)
                    .where(SupplierOrder.id == order_id)
                    .with_for_update()
                )).scalar_one_or_none()

            if order is None:
                await message.answer("الطلب غير موجود.")
                await state.clear()
                return

            result = await _reject_buy_order(session, order, kind, reason, admin_id)
            if not result.get("ok"):
                await message.answer(
                    f"الطلب في حالة: {order.status} — تمت مراجعته من قبل."
                )
                await state.clear()
                return

            if kind == "local":
                sub = await session.get(LocalSubscription, order.subscription_id)
                product_name = str(sub.name) if sub else "-"
            else:
                product = await session.get(SupplierProduct, order.product_id)
                product_name = str(product.name) if product else "-"

            refunded = result.get("refunded", Decimal("0"))

            await session.commit()

    except Exception as e:
        logger.exception("Failed to reject buy order: %s", e)
        await message.answer("حدث خطأ. حاول مجددا.")
        return

    # Notify buyer (best effort — email/Google customers have no Telegram id).
    bot: Bot = message.bot
    buyer_text = NL.join([
        f"{chr(0x274C)} <b>ناسف، لم يتم تسليم طلبك.</b>",
        "====================",
        f"المنتج: <b>{product_name}</b>",
        f"رقم الطلب: <code>#{order_id}</code>",
        "====================",
        "<b>السبب:</b>",
        "",
        reason,
        "",
        "====================",
    ])
    if refunded > 0:
        buyer_text += NL + f"{chr(0x1F4B0)} تم ارجاع <b>{_fmt(refunded)}</b> الى رصيدك في الموقع."
    await _notify_buyer_best_effort(bot, buyer_id, buyer_text)

    # Update admin
    await message.answer(
        NL.join([
            f"{chr(0x2705)} <b>تم رفض الطلب #{order_id}</b>",
            f"تم ارسال الاشعار للعميل وارجاع رصيده: <b>{_fmt(refunded)}</b>",
        ]),
        parse_mode="HTML",
    )

    await state.clear()

