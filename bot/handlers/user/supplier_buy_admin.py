"""Supplier order  admin handlers (send content + reject)."""
from __future__ import annotations

import asyncio
import html
import logging

import aiohttp
from datetime import datetime, timezone
from decimal import Decimal

from aiogram import Router, F, Bot
from aiogram.types import (
    CallbackQuery, CopyTextButton, Message, InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select
from sqlalchemy.orm import noload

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
        d = Decimal(str(value))
        if d == d.quantize(Decimal("0.01")):
            return f"{d.quantize(Decimal('0.01'))}$"
        return f"{d.quantize(Decimal('0.000001')).normalize()}$"
    except Exception:
        return f"{value}$"


def _order_refund_amount(order) -> Decimal:
    """Exact amount paid for a supplier order.

    supplier_orders.selling_price is numeric(10,2): an SMM unit price
    like 0.00044 is stored as 0.00, so selling_price*quantity refunds
    nothing. Order creation now stores the exact total in
    response_data.total_usd (6dp); legacy orders fall back to
    selling_price*quantity with NO cent quantization (balance is 10dp).
    """
    rd = order.response_data if isinstance(order.response_data, dict) else {}
    raw = rd.get("total_usd") or rd.get("total")
    if raw not in (None, ""):
        try:
            return Decimal(str(raw))
        except Exception:
            pass
    if order.selling_price and order.quantity:
        return Decimal(str(order.selling_price)) * int(order.quantity)
    return Decimal("0")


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
        # v300: numbers are delivered by the system with get-code /
        # cancel buttons; manual paste marked them delivered early.
        if product is not None and _autobuy_section(
                product.external_id) == "sms":
            await call.answer(
                "طلبات الأرقام تُسلَّم تلقائياً للعميل مع زرّي جلب "
                "الكود والإلغاء، ولا تُرسل يدوياً.", show_alert=True)
            return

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



@router.message(F.text.startswith("/link "))
async def link_site_account(message: Message):
    code = message.text.split(maxsplit=1)[1].strip()
    from sqlalchemy import text as _t
    async with Database().session() as session:
        row = (await session.execute(_t(
            "SELECT email_user_id FROM account_link_codes "
            "WHERE code=:c AND NOT used AND expires_at>now()"), {"c": code})).first()
        if not row:
            await message.answer("❌ الرمز غير صحيح أو منتهٍ. أنشئ رمزاً جديداً من حسابك في الموقع.")
            return
        email_id = int(row[0]); tg_id = message.from_user.id
        try:
            member = await message.bot.get_chat_member("@YemenSubsNews", tg_id)
            if member.status in ("left", "kicked"):
                await message.answer("⚠️ تابع قناة التحديثات أولاً ثم أعد إرسال الرمز.")
                return
        except Exception:
            pass
        await session.execute(_t(
            "UPDATE users SET balance=balance+COALESCE((SELECT balance FROM users WHERE telegram_id=:e),0) WHERE telegram_id=:t"),
            {"e": email_id, "t": tg_id})
        for tbl in ("supplier_orders", "local_subscription_orders", "topup_requests", "operations"):
            try:
                await session.execute(_t(f"UPDATE {tbl} SET user_id=:t WHERE user_id=:e"), {"e": email_id, "t": tg_id})
            except Exception:
                await session.rollback()
        await session.execute(_t("ALTER TABLE users ADD COLUMN IF NOT EXISTS linked_email TEXT"))
        await session.execute(_t(
            "UPDATE users SET linked_email=(SELECT email FROM users WHERE telegram_id=:e) WHERE telegram_id=:t"),
            {"e": email_id, "t": tg_id})
        await session.execute(_t("UPDATE users SET balance=0 WHERE telegram_id=:e"), {"e": email_id})
        await session.execute(_t("UPDATE account_link_codes SET used=TRUE WHERE code=:c"), {"c": code})
        await session.commit()
    await message.answer("✅ تم ربط حساب الموقع بالبوت وتوحيد رصيدك وطلباتك.")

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

            # v14.4: wallet orders never decremented stock at creation (no
            # approve step any more) — decrement it here, at delivery.
            # (Balance/TxID orders already decremented at creation.)
            _rd = order.response_data if isinstance(order.response_data, dict) else {}
            _is_wallet = (_rd.get("payment_method") or "") == "wallet"
            # v26.7: payment name for the purchase post - show how the
            # customer actually paid (wallet/TxID name from response_data),
            # not always "رصيد البوت". Balance orders carry no marker.
            _pm = (_rd.get("payment_method") or "")
            _pay_name = "رصيد البوت"
            if _pm in ("wallet", "txid"):
                _pay_name = str(_rd.get("payment_method_name") or "تحويل يدوي")
            elif _rd.get("payment_method_name"):
                _pay_name = str(_rd.get("payment_method_name"))
            _stock_decremented = bool(_rd.get("stock_decremented"))
            if _is_wallet and not _stock_decremented:
                _product = (await session.execute(
                    select(SupplierProduct).where(SupplierProduct.id == order.product_id).with_for_update()
                )).scalar_one_or_none()
                if _product is not None and not _product.is_unlimited:
                    if int(_product.stock or 0) < int(order.quantity or 1):
                        await message.answer(
                            f"المخزون لا يكفي (المتاح {int(_product.stock or 0)}، المطلوب {int(order.quantity or 1)}). بقي الطلب قيد الانتظار."
                        )
                        await state.clear()
                        return
                    _product.stock = max(0, int(_product.stock or 0) - int(order.quantity or 1))
                    _stock_decremented = True

            order.status = "completed"
            order.completed_at = datetime.now(timezone.utc)
            _new_rd = {**(order.response_data or {}), "content": content, "delivered_by": admin_id}
            if _is_wallet:
                _new_rd["stock_decremented"] = _stock_decremented
            order.response_data = _new_rd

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

    # v14.4: email/Google customers have no Telegram chat — the site orders
    # page is their delivery channel, so there is no DM to send. Delivery
    # is complete via the site; the purchase post below still goes out.
    _is_email_customer = int(buyer_id or 0) < 0
    if not _is_email_customer:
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
            (f"{chr(0x1F4E8)} تم التسليم — سيرى العميل البيانات في صفحة طلباتي في الموقع" if _is_email_customer else f"{chr(0x1F4E8)} تم ارسال المحتوى للعميل"),
        ]),
        parse_mode="HTML",
    )

    try:
        _qty_s = int(quantity or 1)
        _up_s = Decimal(str(_unit_price or 0)) if "_unit_price" in dir() else Decimal("0")
        _total_s = _fmt((_up_s * _qty_s).quantize(Decimal("0.01")))
        await send_purchase_post(message.bot, product_name, _qty_s, _total_s, _pay_name, buyer_id, order_id)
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

            # Exact refund (sub-cent SMM totals included). Balance and
            # TxID orders actually deducted/paid, so credit the balance.
            # Wallet receipt orders never deducted balance and the receipt
            # was never approved here, so do NOT credit (external refund
            # is manual; admin choice design is separate future work).
            _rrd = order.response_data if isinstance(order.response_data, dict) else {}
            _is_wallet = (_rrd.get("payment_method") or "") == "wallet"
            refund_amount = Decimal("0") if _is_wallet else _order_refund_amount(order)

            if refund_amount > 0:
                user = (await session.execute(
                    select(User).where(User.telegram_id == buyer_id).with_for_update()
                )).scalar_one_or_none()

                if user is not None:
                    current = Decimal(str(user.balance or 0))
                    user.balance = current + refund_amount

            # Restore stock — but only if it was decremented. Balance /
            # TxID orders decrement at creation; wallet orders decrement
            # at delivery (v14.4), so a never-delivered wallet order has
            # nothing to restore. SMM quantity is a service count, never
            # stock, so restoring it would inflate stock (999999).
            _restore_stock = True
            if _is_wallet:
                _restore_stock = bool(_rrd.get("stock_decremented"))
            product = (await session.execute(
                select(SupplierProduct).where(SupplierProduct.id == order.product_id).with_for_update()
            )).scalar_one_or_none()

            if product is not None:
                product_name = str(product.name)
                _is_smm = str(getattr(product, "external_id", "") or "").startswith("smm-")
                if _restore_stock and not _is_smm and not product.is_unlimited:
                    product.stock = int(product.stock or 0) + int(order.quantity or 1)

            order.status = "failed"
            order.completed_at = datetime.now(timezone.utc)
            order.error_message = reason[:500]
            _sms = dict(_rrd.get("sms") or {})
            if _sms.get("own_ready"):
                from sqlalchemy import text as _text
                await session.execute(_text("UPDATE ready_accounts SET status='ready' WHERE id=:i AND status='reserved'"), {"i": _sms.get("ready_account_id")})
                _sms["state"] = "rejected"; _sms["reason"] = reason
                _rrd["sms"] = _sms; order.response_data = _rrd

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
    # v15.3: decrement the subscription stock here, at approval — the site
    # photo flow checks stock at creation but never decremented it until now
    # (balance/TxID orders decrement at creation; codes allocate code rows).
    # The pending-review check above makes approval the single decrement
    # point: a second press returns not_pending_review and changes nothing.
    if int(sub.quantity or 0) < qty:
        return {
            "ok": False,
            "reason": "insufficient_stock",
            "status": order.status,
            "required": qty,
            "available": int(sub.quantity or 0),
        }
    sub.quantity = int(sub.quantity or 0) - qty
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


async def _reject_buy_order(session, order, kind, reason, admin_id):
    """Reject a pending-review LOCAL order and refund the paid amount to
    the customer's site balance. Mutates order (+user balance); caller
    commits. v14.4: supplier orders no longer use this helper (they are
    rejected via the standard sb_reject flow); local orders decrement
    stock only at approval, so a pending rejection restores nothing.
    The refund is the order total (the customer paid externally
    and the order is not delivered).
    """
    reason = (reason or "").strip()[:500]
    now = datetime.now(timezone.utc)

    if kind != "local":
        return {"ok": False, "reason": "bad_kind", "status": getattr(order, "status", None)}
    if not _is_pending_review_local(order):
        return {"ok": False, "reason": "not_pending_review", "status": order.status}
    total = Decimal(str(order.total_price or 0)).quantize(Decimal("0.01"))

    refunded = Decimal("0")
    user = await session.get(User, order.user_id)
    if user is not None and total > 0:
        user.balance = (Decimal(str(user.balance or 0)) + total).quantize(Decimal("0.01"))
        refunded = total

    order.status = "failed"
    # LocalSubscriptionOrder has no error_message / completed_at columns.
    order.decided_at = now
    order.admin_id = admin_id
    order.admin_note = reason

    return {
        "ok": True,
        "kind": kind,
        "status": "failed",
        "refunded": refunded,
        "total": total,
        "stock_restored": False,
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


# --- v14-helpers-END ---


# ============================================================
#  BUY APPROVE (site direct purchase)
# ============================================================

@router.callback_query(F.data.startswith("buy_approve:"))
async def buy_approve_start(call: CallbackQuery, state: FSMContext) -> None:
    """Admin approved a site local direct-purchase order (buy_approve:local:{id}).

    v14.4: supplier orders no longer use this review step — they arrive as
    the standard "طلب شراء جديد" notification (sb_send_content / sb_reject),
    exactly like the bot's own wallet flow. A stale supplier button from an
    old message just gets a pointer to that notification.
    Approving a local order confirms the payment AND delivers in one step
    (codes are allocated and sent to the buyer, or the order is marked
    awaiting the customer's data). There is no separate "payment approved"
    message — the buyer gets the delivery/activation message itself.
    """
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

    if kind == "supplier":
        await call.answer("هذا الطلب يُدار من إشعار «طلب شراء جديد» (إرسال الاشتراك / رفض).", show_alert=True)
        return

    admin_id = call.from_user.id

    try:
        async with Database().session() as session:
            order = (await session.execute(
                select(LocalSubscriptionOrder)
                .options(noload(LocalSubscriptionOrder.subscription))
                .where(LocalSubscriptionOrder.id == order_id)
                .with_for_update()
            )).scalar_one_or_none()

            if order is None:
                await call.answer("الطلب غير موجود.", show_alert=True)
                return

            if not _is_pending_review_local(order):
                await call.answer(
                    f"الطلب في حالة: {order.status} — تمت مراجعته من قبل.",
                    show_alert=True,
                )
                return
            result = await _approve_buy_local(session, order, admin_id)

            if not result.get("ok"):
                reason = result.get("reason")
                if reason == "insufficient_codes":
                    await call.answer(
                        f"الأكواد المتاحة لا تكفي (المطلوب {result.get('required')}، المتاح {result.get('available')}). بقي الطلب قيد الانتظار.",
                        show_alert=True,
                    )
                elif reason == "insufficient_stock":
                    await call.answer(
                        f"المخزون لا يكفي (المطلوب {result.get('required')}، المتاح {result.get('available')}). بقي الطلب قيد الانتظار.",
                        show_alert=True,
                    )
                elif reason == "sub_missing":
                    await call.answer("الاشتراك غير موجود.", show_alert=True)
                else:
                    await call.answer(
                        f"الطلب في حالة: {result.get('status')}.", show_alert=True
                    )
                return

            # Capture everything the notifications need before commit.
            buyer_id = result.get("buyer_id")
            notify = {"kind": kind, "result": result, "order_id": order_id}
            if result.get("delivery_type") == "codes":
                notify["delivered_content"] = order.delivered_content

            await session.commit()

    except Exception as e:
        logger.exception("Failed to approve buy order: %s", e)
        await call.answer("حدث خطأ. حاول مجددا.", show_alert=True)
        return

    bot: Bot = call.bot
    result = notify["result"]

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
            f"{chr(0x1F381)} <b>تم تسليم طلبك بنجاح!</b>",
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
            f"{chr(0x2705)} <b>تم تأكيد طلبك!</b>",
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
            f"{chr(0x2705)} <b>تم تأكيد طلبك!</b>",
            "====================",
            f"المنتج: <b>{sub_name}</b>",
            f"الكمية: <b>{qty}</b>",
            f"رقم الطلب: <code>#{order_id}</code>",
            "====================",
            f"{chr(0x23F3)} جاري تفعيل اشتراكك من قبل المشرف — يرجى الانتظار.",
        ])
        await call.answer("تمت الموافقة.")
    notified = await _notify_buyer_best_effort(bot, buyer_id, buyer_text)

    # v15.1: persistent admin feedback — the toast fades, so the review
    # message itself must show the outcome and lose its buttons. Email
    # customers (negative id) have no Telegram chat; the site orders page
    # is their channel, so a failed notify is expected, not an error.
    if result.get("delivery_type") == "codes":
        _status_line = " تم التأكيد — تم التسليم للعميل."
    elif result.get("awaiting_data"):
        _status_line = " تم التأكيد — بانتظار بيانات العميل."
    else:
        _status_line = " تم التأكيد — جاري التفعيل."
    _is_email_buyer = False
    try:
        _is_email_buyer = int(buyer_id or 0) < 0
    except (TypeError, ValueError):
        _is_email_buyer = False
    if _is_email_buyer:
        _site_note = NL + " العميل حساب إيميل — سيرى حالته في صفحة طلباتي في الموقع."
    elif not notified:
        _site_note = NL + " تعذّر إرسال رسالة تليجرام للمشتري — سيرى حالته في صفحة طلباتي في الموقع."
    else:
        _site_note = ""
    try:
        _old_caption = (
            getattr(call.message, "html_caption", None)
            or getattr(call.message, "html_text", None)
            or call.message.caption
            or call.message.text
            or ""
        )
        _new_text = _old_caption + NL + "================" + NL + _status_line + _site_note
        if call.message.text:
            await call.message.edit_text(
                text=_new_text,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
            )
        else:
            await call.message.edit_caption(
                caption=_new_text,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
            )
    except Exception as e:
        logger.warning("Failed to update admin caption after approve: %s", e)
        try:
            await call.message.answer(
                NL.join([
                    f" الطلب: <code>#{order_id}</code>",
                    _status_line + _site_note,
                ]),
                parse_mode="HTML",
            )
        except Exception:
            pass
    return


# ============================================================
#  BUY REJECT (site direct purchase, two-step with reason)
# ============================================================
# v14.4: local orders only. Supplier orders are rejected via the standard
# sb_reject flow (from the "طلب شراء جديد" notification), exactly like the
# bot's own wallet flow. A stale supplier button just gets a pointer there.

@router.callback_query(F.data.startswith("buy_reject:"))
async def buy_reject_start(call: CallbackQuery, state: FSMContext) -> None:
    """Admin clicked reject on a site LOCAL order — ask for the reason."""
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

    if kind == "supplier":
        await call.answer("هذا الطلب يُرفض من إشعار «طلب شراء جديد» (زر رفض الطلب).", show_alert=True)
        return

    async with Database().session() as session:
        order = await session.get(LocalSubscriptionOrder, order_id)
        pending = _is_pending_review_local(order) if order is not None else False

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
            order = (await session.execute(
                select(LocalSubscriptionOrder)
                .options(noload(LocalSubscriptionOrder.subscription))
                .where(LocalSubscriptionOrder.id == order_id)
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

            sub = await session.get(LocalSubscription, order.subscription_id)
            product_name = str(sub.name) if sub else "-"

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
    notified = await _notify_buyer_best_effort(bot, buyer_id, buyer_text)

    # Update admin
    if notified:
        _notify_line = f"تم ارسال الاشعار للعميل وارجاع رصيده: <b>{_fmt(refunded)}</b>"
    else:
        _notify_line = (
            "العميل بلا محادثة تليجرام — سيرى الرفض والسبب في صفحة طلباتي في الموقع. "
            f"تم ارجاع رصيده: <b>{_fmt(refunded)}</b>"
        )
    await message.answer(
        NL.join([
            f"{chr(0x2705)} <b>تم رفض الطلب #{order_id}</b>",
            _notify_line,
        ]),
        parse_mode="HTML",
    )

    await state.clear()


# ============================================================
#  AUTO-PURCHASE FROM SUPPLIER (Bot Rise, all sections)
#  Admin presses «شراء من المورد الآن» -> confirmation with
#  supplier cost -> confirm buys via supplier API (docs:
#  vnvccv.shop/Ayma/api/v2 + api_sms.php). Delivery/code/status
#  shown to admin only; customer delivery stays manual
#  sb_send_content. Failure leaves order pending/manual.
#  Sections: digital, sms, tg, game, store, smm, wa-ready.
# ============================================================

_AUTOBUY_SECTIONS = ("wa-ready", "digital", "sms", "tg", "game", "store", "smm")


class _PanelDone(Exception):
    """Internal: SMM-panel purchase finished inside the shared try."""


def _autobuy_section(external_id) -> str:
    ext = str(external_id or "")
    for section in _AUTOBUY_SECTIONS:
        if ext.startswith(section + "-"):
            return section
    return ""


def _autobuy_digital_id(external_id):
    ext = str(external_id or "")
    if ext.startswith("digital-") and ext[len("digital-"):].isdigit():
        return int(ext[len("digital-"):])
    return None


def _autobuy_api_url(supplier_api_url) -> str:
    url = str(supplier_api_url or "").strip()
    if "/Ayma/" in url:
        return url.split("/Ayma/")[0] + "/Ayma/api/v2/index.php"
    return url.split("?")[0]


def _autobuy_sms_url(supplier_api_url) -> str:
    url = str(supplier_api_url or "").strip()
    if "/Ayma/" in url:
        return url.split("/Ayma/")[0] + "/Ayma/api_sms.php"
    return url.split("?")[0]


def _autobuy_raw(product) -> dict:
    data = getattr(product, "raw_data", None)
    if isinstance(data, dict):
        raw = data.get("raw")
        return raw if isinstance(raw, dict) else data
    return {}


def _autobuy_target(order) -> str:
    data = getattr(order, "response_data", None)
    if isinstance(data, dict):
        for key in ("target_url", "target", "username", "player_id", "link"):
            value = str(data.get(key) or "").strip()
            if value:
                return value
    return ""


def _autobuy_payload(product_id, quantity, unit_cost) -> dict:
    qty = max(1, int(quantity or 1))
    total = (Decimal(str(unit_cost or 0)) * qty).quantize(Decimal("0.000001"))
    return {"action": "digital_product_order", "product_id": int(product_id),
            "quantity": qty, "expected_price_usd": float(total)}


def _autobuy_plan(order, product, supplier=None):
    """(plan, error). Pure purchase-request builder per section.

    plan: section, endpoint ('v2'|'sms'), payload, cost_total
    (Decimal supplier USD), detail_lines for confirmation.
    """
    ext = str(getattr(product, "external_id", "") or "")
    section = _autobuy_section(ext)
    raw = _autobuy_raw(product)
    qty = max(1, int(getattr(order, "quantity", 1) or 1))
    unit_cost = Decimal(str(getattr(product, "cost_price", 0) or 0))
    target = _autobuy_target(order)
    parts = ext.split("-")

    def plan(payload, cost_total, endpoint="v2", detail=()):
        return {"section": section, "endpoint": endpoint,
                "payload": payload, "cost_total": cost_total,
                "detail_lines": list(detail)}, ""

    if section == "digital":
        pid = _autobuy_digital_id(ext)
        if pid is None:
            return None, "معرّف المنتج الرقمي غير رقمي."
        return plan(_autobuy_payload(pid, qty, unit_cost), unit_cost * qty)

    if qty != 1 and section in ("sms", "tg", "game", "store", "wa-ready"):
        return None, ("الشراء التلقائي لهذا القسم لكمية 1 فقط حالياً؛ "
                      "هذا الطلب كميته أكثر، اشترِه يدوياً.")

    if section == "wa-ready":
        # Ready WhatsApp number: store_order (docs ready_whatsapp).
        # No customer target needed; number+code come from supplier
        # status and are shown to admin only.
        pid = str(raw.get("product_id") or raw.get("id")
                  or ext[len("wa-ready-"):]).strip()
        if not pid:
            return None, "معرّف عرض رقم واتساب الجاهز غير موجود."
        total = (unit_cost * qty).quantize(Decimal("0.000001"))
        payload = {"action": "store_order", "product_id": pid,
                   "quantity": qty,
                   "expected_price_usd": float(total),
                   # Same key+payload on any retry after a lost
                   # response, per supplier docs: no double charge.
                   "idempotency_key": f"wa-ready-order-{order.id}"}
        revision = str(raw.get("policy_revision") or "").strip()
        if revision:
            payload["policy_revision"] = revision
        detail = []
        country = str(raw.get("country") or "").strip()
        if country:
            detail.append(f"الدولة: <b>{html.escape(country)}</b>")
        terms = str(raw.get("purchase_terms") or "").strip()
        if terms:
            detail.append(f"شروط العرض: {html.escape(terms[:500])}")
        return plan(payload, total, detail=detail)

    if section == "sms" and len(parts) > 4 and parts[1] == "rent":
        return plan({"action": "getRentNumber",
                     "service": parts[2],
                     "country": int(parts[3]),
                     "rent_days": int(parts[4])},
                    unit_cost, endpoint="hero_sms",
                    detail=[f"إيجار <b>{parts[4]} يوم</b>، "
                            "الكود يصل العميل خلال مدة الإيجار."])
    if section == "sms":
        service = str(raw.get("service_code") or
                      (parts[1] if len(parts) > 1 else "")).strip()
        country = ""
        if isinstance(raw.get("country"), dict):
            country = str(raw["country"].get("country_code") or "").strip()
        if not country and len(parts) > 2:
            country = parts[2]
        if not service or not country:
            return None, "بيانات خدمة/دولة الرقم غير مكتملة عندنا."
        # v244: HeroSMS number (sms-<service>-<country_id>).
        from bot.misc.services.hero_sms import is_hero_sms_url
        if raw.get("hero_sms") or is_hero_sms_url(
                getattr(supplier, "api_url", "")):
            cid = raw.get("country_id") or country
            if not str(cid).isdigit():
                return None, "دولة الرقم غير معروفة عندنا."
            detail = [
                f"الخدمة: <b>{html.escape(str(raw.get('service_name') or service))}</b>",
                f"الدولة: <b>{html.escape(str(raw.get('country') or cid))}</b>",
                "بعد التأكيد يصل الرقم للعميل، والكود يصله هنا خلال 20 دقيقة، وإن لم يصل يُعاد مبلغه كاملاً.",
            ]
            return plan({"action": "getNumberV2", "service": service,
                         "country": int(cid)}, unit_cost,
                        endpoint="hero_sms", detail=detail)
        payload = {"action": "getNumber", "service": service,
                   "country": country}
        detail = [
            f"الخدمة: <b>{html.escape(str(raw.get('service_name') or service))}</b>",
            f"الدولة: <b>{html.escape(country)}</b>"]
        offers = raw.get("offers")
        servers = []
        if isinstance(offers, list):
            for _o in offers:
                if isinstance(_o, dict):
                    _sv = str(_o.get("server") or "").strip()
                    if _sv and _sv not in servers:
                        servers.append(_sv)
        if servers:
            payload["server"] = servers[0]
            detail.append("سيُطلب الرقم من سيرفرات بطاقة السعر المختارة نفسها فقط.")
        _plan, _err = plan(payload, unit_cost, endpoint="sms", detail=detail)
        _plan["sms_servers"] = servers
        return _plan, _err

    if section == "tg":
        country = str(raw.get("country_code") or
                      (parts[1] if len(parts) > 1 else "")).strip()
        if not country:
            return None, "دولة حساب تيليجرام غير معروفة."
        return plan({"action": "tg_account_order", "country": country},
                    unit_cost,
                    detail=[f"الدولة: <b>{html.escape(country)}</b>"])

    if section == "game":
        sid = parts[1] if len(parts) > 1 else ""
        if not sid.isdigit():
            return None, "معرّف خدمة اللعبة غير رقمي."
        names = []
        for field in raw.get("required_fields") or []:
            if isinstance(field, dict) and field.get("name"):
                names.append(str(field["name"]))
            elif isinstance(field, str):
                names.append(field)
        if not names:
            names = ["player_id"]
        data = getattr(order, "response_data", None)
        saved = data.get("fields") if isinstance(data, dict) else None
        fields = {}
        if isinstance(saved, dict):
            fields = {k: str(v) for k, v in saved.items() if str(v).strip()}
        if not fields and target:
            if len(names) == 1:
                fields = {names[0]: target}
            else:
                for chunk in target.replace(",", NL).splitlines():
                    if "=" in chunk:
                        k, v = chunk.split("=", 1)
                        if k.strip() in names and v.strip():
                            fields[k.strip()] = v.strip()
        missing = [n for n in names if not fields.get(n)]
        if missing:
            return None, ("بيانات الشحن ناقصة في الطلب ("
                          + "، ".join(missing)
                          + "). اطلبها من العميل واشترِ يدوياً، أو "
                          "أعد الطلب بها في رابط الهدف بصيغة name=value.")
        detail = [f"{html.escape(k)}: <code>{html.escape(v)}</code>"
                  for k, v in fields.items()]
        return plan({"action": "game_order", "service_id": int(sid),
                     "fields": fields}, unit_cost, detail=detail)

    if section == "store":
        kind = str(raw.get("kind") or
                   (parts[1] if len(parts) > 1 else "")).strip().lower()
        if kind not in ("stars", "premium", "ton"):
            return None, "نوع منتج متجر تيليجرام غير معروف."
        value = raw.get("quote_value")
        if value is None and len(parts) > 2 and parts[2].isdigit():
            value = int(parts[2])
        if value is None:
            value = {"stars": 100, "premium": 3, "ton": 1}[kind]
        username = target.strip()
        if "t.me/" in username:
            username = username.split("t.me/", 1)[1].split("/")[0]
        username = username.lstrip("@").strip()
        if not username:
            return None, ("اسم مستخدم تيليجرام للعميل غير موجود في "
                          "الطلب (رابط الهدف). اطلبه منه واشترِ يدوياً.")
        payload = {"action": "telegram_store_order", "kind": kind,
                   "username": username}
        payload["duration" if kind == "premium" else "amount"] = int(value)
        return plan(payload, unit_cost, detail=[
            f"المستخدم: <code>@{html.escape(username)}</code>",
            f"النوع: <b>{html.escape(kind)} {html.escape(str(value))}</b>"])

    if section == "smm":
        sid = parts[1] if len(parts) > 1 else ""
        if not sid.isdigit():
            return None, "معرّف خدمة الرشق غير رقمي."
        if not target:
            return None, "رابط الهدف غير موجود في الطلب. اطلبه من العميل واشترِ يدوياً."
        try:
            min_qty = int(raw.get("min") or 0)
        except (TypeError, ValueError):
            min_qty = 0
        try:
            max_qty = int(raw.get("max") or 0)
        except (TypeError, ValueError):
            max_qty = 0
        if min_qty and qty < min_qty:
            return None, f"كمية الطلب {qty} أقل من حد المورد الأدنى {min_qty}."
        if max_qty and qty > max_qty:
            return None, f"كمية الطلب {qty} أكثر من حد المورد الأقصى {max_qty}."
        # SMM cost_price is supplier price per 1000.
        cost_total = (unit_cost * qty / Decimal(1000)).quantize(
            Decimal("0.000001"))
        detail = [f"رابط الهدف: <code>{html.escape(target)}</code>",
                  f"الكمية: <b>{qty}</b>"]
        # v243: standard SMM panel (igcpanel API v2) payload.
        from bot.misc.services.smm_panel import is_smm_panel_url
        if raw.get("smm_panel") or is_smm_panel_url(
                getattr(supplier, "api_url", "")):
            return plan({"action": "add", "service": int(sid),
                         "quantity": qty, "link": target}, cost_total,
                        endpoint="smm_panel", detail=detail)
        return plan({"action": "order", "service_id": int(sid),
                     "quantity": qty, "link": target}, cost_total,
                    detail=detail)

    return None, "هذا القسم غير مدعوم في الشراء التلقائي بعد."


def _autobuy_delivery_text(data) -> str:
    if not isinstance(data, dict):
        return ""
    parts = []
    for key in ("delivery", "delivery_data", "activation_link",
                "number", "phone", "code", "codes", "twofa",
                "key", "keys", "content", "data", "purchase",
                "status_check"):
        value = data.get(key)
        if isinstance(value, (list, tuple)):
            parts.extend(str(v).strip() for v in value if str(v).strip())
        elif isinstance(value, dict):
            nested = _autobuy_delivery_text(value)
            if nested:
                parts.append(nested)
        elif value is not None and str(value).strip():
            parts.append(str(value).strip())
    seen, out = set(), []
    for part in parts:
        if part not in seen:
            seen.add(part)
            out.append(part)
    return NL.join(out)


def _autobuy_parse_response(data):
    """(ok, external_order_id, delivery, error). v2: success, SMS: ok."""
    if not isinstance(data, dict):
        return False, "", "", "رد غير مفهوم من المورد"
    ok = data.get("success")
    if ok is None:
        ok = data.get("ok")
    if not ok:
        return False, "", "", str(
            data.get("message") or data.get("description")
            or data.get("error") or "رفض المورد الشراء")
    external_id = str(data.get("activation_id") or data.get("order_id")
                      or data.get("order_number")
                      or data.get("order") or "")
    return True, external_id, _autobuy_delivery_text(data), ""


def _autobuy_state(order) -> str:
    data = getattr(order, "response_data", None)
    if isinstance(data, dict) and data.get("autobuy"):
        return str(data.get("autobuy"))
    if getattr(order, "external_order_id", None):
        return "done"
    return ""


def _autobuy_status_request(section, external_id, supplier_api_url):
    """(url, label) polling this section's order, or ('','')."""
    ext = str(external_id or "").strip()
    if not ext:
        return "", ""
    v2 = _autobuy_api_url(supplier_api_url)
    sms = _autobuy_sms_url(supplier_api_url)
    routes = {
        "sms": (f"{sms}?action=getStatus&id={ext}", "📩 جلب الكود"),
        "tg": (f"{v2}?action=tg_account_code&order_id={ext}", "📩 جلب الكود"),
        "game": (f"{v2}?action=game_status&order_number={ext}", "📊 متابعة الحالة"),
        "store": (f"{v2}?action=telegram_store_status&order_id={ext}", "📊 متابعة الحالة"),
        "smm": (f"{v2}?action=order_status&order_number={ext}", "📊 متابعة الحالة"),
        "digital": (f"{v2}?action=order_status&order_number={ext}", "📊 متابعة الحالة"),
        "wa-ready": (f"{v2}?action=store_order_status&order_id={ext}", "📩 جلب الرقم والكود"),
    }
    return routes.get(section, ("", ""))


def _autobuy_status_text(data) -> str:
    if not isinstance(data, dict):
        return "رد غير مفهوم من المورد."
    lines, seen = [], set()
    for key, label in (
            ("status", "الحالة"), ("number", "الرقم"), ("phone", "الرقم"),
            ("code", "الكود"), ("twofa", "التحقق بخطوتين"),
            ("start_count", "العدد عند البدء"), ("remains", "المتبقي"),
            ("quantity", "الكمية"), ("charge", "التكلفة"),
            ("price_usd", "السعر"), ("expires_in", "ينتهي بعد (ثانية)"),
            ("elapsed", "مرّ (ثانية)"), ("message", "رسالة المورد"),
            ("description", "رسالة المورد")):
        value = data.get(key)
        if value is None or str(value).strip() == "" or label in seen:
            continue
        seen.add(label)
        lines.append(f"{label}: <code>{html.escape(str(value))}</code>")
    delivery = _autobuy_delivery_text(data)
    if delivery:
        lines.append("<b>بيانات التسليم:</b>")
        lines.append(f"<code>{html.escape(delivery)}</code>")
    return NL.join(lines) or "لا تفاصيل بعد من المورد."


async def _autobuy_load(order_id):
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return None, None, None
        product = await session.get(SupplierProduct, order.product_id)
        supplier = await session.get(Supplier, order.supplier_id)
        for obj in (order, product, supplier):
            if obj is not None:
                session.expunge(obj)
        return order, product, supplier


def _autobuy_validate(order, product, supplier=None):
    if order is None:
        return "الطلب غير موجود."
    if int(order.supplier_id or 0) != 8:
        # v243: SMM-panel services fulfill from any supplier.
        from bot.misc.services.smm_panel import is_smm_panel_url
        from bot.misc.services.hero_sms import is_hero_sms_url
        if not (product is not None
                and ((_autobuy_section(product.external_id) == "smm"
                      and is_smm_panel_url(
                          getattr(supplier, "api_url", "")))
                     or (_autobuy_section(product.external_id) == "sms"
                         and is_hero_sms_url(
                             getattr(supplier, "api_url", ""))))):
            return "الشراء التلقائي متاح لمورد Bot Rise وبوابات المشاهدات وأرقام HeroSMS حالياً."
    if order.status not in ("pending", "processing"):
        return f"الطلب في حالة: {order.status}."
    if product is None or not _autobuy_section(product.external_id):
        return "قسم هذا المنتج غير مدعوم في الشراء التلقائي بعد."
    return ""


# v300: customer-facing SMS number message. Supplier rule: the
# deduction happens after the code arrives; cancelling before the
# code is not a completed purchase. The customer gets the number,
# clean instructions and his own get-code / cancel buttons; the
# order stays processing until the code is delivered.
_WA_INSTRUCTIONS = NL.join([
    "أدخل الرقم في واتساب واطلب الكود، ثم اضغط «جلب الكود» "
    "أسفل الرسالة، وغيّر الحماية فوراً بعد التفعيل.",
    "",
    "<b>تعليمات حماية الرقم من السحب أو الحظر:</b>",
    "1️⃣ لا تراسل منه إلا بعد مرور 24 ساعة.",
    "2️⃣ لا تدخل أي مجموعات إلا بعد 8 أيام.",
    "3️⃣ تجنب المراسلة الكثيرة وإرسال الصور والفيديوهات في البداية.",
    "4️⃣ فعّل التحقق بخطوتين في واتساب فور التفعيل.",
    "5️⃣ تجنب وضع صورة شخصية لمدة 5 أيام.",
    "6️⃣ تجنب نقل الرقم إلى واتساب آخر خلال 24 ساعة من التفعيل.",
    "7️⃣ لا ترسل أي رسالة لرقم غير مسجل في هاتفك.",
    "",
    "تنبيه: بمجرد وصول الكود إليك يكتمل الشراء ويُخصم المبلغ، "
    "وأي حظر أو سحب للرقم بعد ذلك خارج ضماننا، لأن سببه شركة "
    "واتساب. اتبع التعليمات لتحافظ على رقمك.",
])

_GENERIC_INSTRUCTIONS = NL.join([
    "أدخل الرقم في التطبيق الآن واطلب الكود، وسيصلك هنا.",
    "بمجرد وصول الكود يكتمل الشراء ويُخصم المبلغ، وأي حظر "
    "للرقم بعد ذلك خارج ضماننا.",
])


def _sms_customer_markup(order_id, phone=""):
    rows = []
    if phone:
        # v315: one-tap copy of the number for the customer.
        rows.append([InlineKeyboardButton(
            text="📋 نسخ الرقم",
            copy_text=CopyTextButton(text=str(phone)))])
    rows.append([
        InlineKeyboardButton(
            text="📩 جلب الكود",
            callback_data=f"sb_sms_code:{order_id}", style="primary"),
        InlineKeyboardButton(
            text="🔄 استبدال الرقم",
            callback_data=f"sb_sms_replace:{order_id}"),
        InlineKeyboardButton(
            text="❌ إلغاء الرقم",
            callback_data=f"sb_sms_cancel:{order_id}", style="danger"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


_TG_INSTRUCTIONS = NL.join([
    "أدخل الرقم في تيليجرام واطلب الكود، ثم اضغط «جلب الكود» "
    "أسفل الرسالة، وغيّر الحماية فوراً بعد التفعيل.",
    "",
    "<b>تعليمات حماية الحساب:</b>",
    "1️⃣ فعّل التحقق بخطوتين في تيليجرام فور التفعيل.",
    "2️⃣ غيّر كلمة سر التحقق بخطوتين والبريد المرتبط إن وجد.",
    "3️⃣ لا تراسل منه بكثافة في البداية حتى لا يُحظر.",
])


def _ready_customer_markup(order_id, phone=""):
    """Ready number: copy + get-code only. No cancel/replace for
    the customer; cancel is the admin's button only."""
    rows = []
    if phone:
        rows.append([InlineKeyboardButton(
            text="📋 نسخ الرقم",
            copy_text=CopyTextButton(text=str(phone)))])
    rows.append([InlineKeyboardButton(
        text="📩 جلب الكود",
        callback_data=f"sb_sms_code:{order_id}", style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _sms_customer_text(order_id, phone, service, ready=False) -> str:
    wa = str(service or "").strip().lower() in (
        "wa", "whatsapp", "واتساب")
    tg = str(service or "").strip().lower() in (
        "tg", "telegram", "تيليجرام")
    instructions = (_WA_INSTRUCTIONS if wa else
                    _TG_INSTRUCTIONS if tg else
                    _GENERIC_INSTRUCTIONS)
    if ready:
        return NL.join([
            f"📱 <b>رقمك الجاهز لطلبك #{order_id}</b>",
            f"الرقم: <code>{html.escape(str(phone))}</code>",
            "",
            instructions,
            "",
            "إن لم يصل الكود خلال 20 دقيقة يُعاد مبلغك كاملاً "
            "لرصيدك تلقائياً 💙",
        ])
    return NL.join([
        f"📱 <b>رقم التفعيل لطلبك #{order_id} جاهز</b>",
        f"الرقم: <code>{html.escape(str(phone))}</code>",
        "",
        instructions,
        "",
        "إن لم يصل الكود خلال 20 دقيقة يُعاد مبلغك كاملاً "
        "لرصيدك تلقائياً 💙 ويمكنك الإلغاء قبل وصول الكود "
        "من الزر أسفل الرسالة.",
        "⚠️ إن قال التطبيق إن الكود أُرسل إلى جهاز آخر، "
        "فالرقم مسجل به حساب من قبل ولن يصل الكود برسالة؛ "
        "اضغط «استبدال الرقم» فوراً بلا أي مبلغ إضافي، "
        "وتبدأ مهلة 20 دقيقة جديدة.",
    ])


def _sms_phone_from(data, delivery) -> str:
    if isinstance(data, dict):
        for key in ("number", "phone", "phoneNumber"):
            value = str(data.get(key) or "").strip()
            if value:
                return value
    for line in str(delivery or "").splitlines():
        line = line.strip()
        if line and all(c in "+0123456789 " for c in line):
            return line.replace(" ", "")
    return str(delivery or "").strip().splitlines()[0] \
        if str(delivery or "").strip() else ""



def _autobuy_result_markup(order_id, section):
    # SMM has no content to send: customer tracks progress himself.
    rows = [] if section in ("smm", "sms", "wa-ready", "tg") else [[InlineKeyboardButton(
        text=chr(0x1F4E4) + " إرسال الاشتراك للعميل",
        callback_data=f"sb_send_content:{order_id}", style="success")]]
    label = ("📩 جلب الرقم والكود" if section == "wa-ready" else
             "📩 جلب الكود" if section in ("sms", "tg") else "📊 متابعة الحالة")
    rows.append([InlineKeyboardButton(
        text=label, callback_data=f"sb_autobuy_status:{order_id}",
        style="primary")])
    if section in ("sms", "wa-ready", "tg"):
        rows.append([InlineKeyboardButton(
            text="❌ إلغاء الرقم عند المورد",
            callback_data=f"sb_autobuy_cancel_number:{order_id}",
            style="danger")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _autobuy_success_text(order_id, external_id, status_line, delivery,
                          section) -> str:
    """Admin success message. SMM has no delivery data: one short tidy
    message, the customer follows the live progress message himself."""
    lines = [
        f"✅ <b>تم الشراء من المورد - الطلب #{order_id}</b>",
        f"رقم طلب المورد: <code>{html.escape(str(external_id or '-'))}</code>",
    ]
    if status_line:
        lines.append(status_line)
    if section != "smm":
        lines += ["", "<b>بيانات التسليم:</b>",
                  f"<code>{html.escape(delivery or 'لم ترجع بيانات بعد، استخدم زر جلب الكود/متابعة الحالة')}</code>"]
    return NL.join(lines)


async def _edit_or_send(call, text, reply_markup=None):
    """Edit the admin message in place; fall back to a new message only
    when editing is impossible (deleted / too old)."""
    try:
        await call.message.edit_text(text, parse_mode="HTML",
                                     reply_markup=reply_markup)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            return
        await call.message.answer(text, parse_mode="HTML",
                                  reply_markup=reply_markup)


def _autobuy_order_id(call):
    try:
        return int((call.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        return None


@router.callback_query(F.data.startswith("sb_autobuy:"))
async def supplier_autobuy_start(call: CallbackQuery) -> None:
    await _safe_answer(call)
    if not _is_admin(call.from_user.id):
        await call.answer("ليس لديك صلاحية.", show_alert=True)
        return
    order_id = _autobuy_order_id(call)
    if order_id is None:
        await call.answer("معرّف غير صالح.", show_alert=True)
        return
    order, product, _supplier = await _autobuy_load(order_id)
    error = _autobuy_validate(order, product, _supplier)
    if error:
        await call.answer(error, show_alert=True)
        return
    section = _autobuy_section(product.external_id)
    state = _autobuy_state(order)
    if state == "done":
        delivery = _autobuy_delivery_text(order.response_data or {})
        if section == "smm":
            text = NL.join([
                f"✅ <b>تم شراء هذا الطلب من المورد مسبقاً (#{order_id})</b>",
                f"رقم طلب المورد: <code>{html.escape(str(order.external_order_id or '-'))}</code>",
            ])
        else:
            text = NL.join([
                f"<b>تم شراء هذا الطلب من المورد مسبقاً (#{order_id})</b>",
                f"رقم طلب المورد: <code>{html.escape(str(order.external_order_id or '-'))}</code>",
                "", "<b>بيانات التسليم:</b>",
                f"<code>{html.escape(delivery or 'لا بيانات محفوظة بعد، اجلب الحالة')}</code>",
            ])
        await _edit_or_send(
            call, text,
            reply_markup=_autobuy_result_markup(order_id, section))
        return
    if state == "started":
        await call.answer(
            "شراء سابق بدأ ولم تُعرف نتيجته. تحقق من طلباتك عند المورد قبل أي محاولة جديدة.",
            show_alert=True)
        return
    plan, plan_error = _autobuy_plan(order, product, _supplier)
    if plan_error:
        await call.answer(plan_error, show_alert=True)
        return
    qty = max(1, int(order.quantity or 1))
    text = NL.join([
        f"{chr(0x1F6D2)} <b>تأكيد الشراء من المورد - الطلب #{order_id}</b>",
        "====================",
        f"المنتج: <b>{html.escape(str(product.name))}</b>",
        f"الكمية: <b>{qty}</b>",
        *plan["detail_lines"],
        f"تكلفة المورد التقريبية: <b>{_fmt(plan['cost_total'])}</b>",
        "",
        f"سيُخصم المبلغ من رصيدك عند {html.escape(str(getattr(_supplier, 'display_name', None) or getattr(_supplier, 'name', None) or 'المورد'))} فور التأكيد.",
        "إن رفض المورد الشراء يبقى الطلب للشراء اليدوي.",
    ])
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ تأكيد الشراء",
                              callback_data=f"sb_autobuy_confirm:{order_id}",
                              style="success")],
        [InlineKeyboardButton(text="إلغاء",
                              callback_data=f"sb_autobuy_cancel:{order_id}")],
    ])
    await call.message.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data.startswith("sb_autobuy_cancel:"))
async def supplier_autobuy_cancel(call: CallbackQuery) -> None:
    await _safe_answer(call)
    if not _is_admin(call.from_user.id):
        await call.answer("ليس لديك صلاحية.", show_alert=True)
        return
    try:
        await call.message.edit_text("تم إلغاء الشراء التلقائي. الطلب باقٍ كما هو.")
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("sb_autobuy_confirm:"))
async def supplier_autobuy_confirm(call: CallbackQuery) -> None:
    await _safe_answer(call)
    if not _is_admin(call.from_user.id):
        await call.answer("ليس لديك صلاحية.", show_alert=True)
        return
    order_id = _autobuy_order_id(call)
    if order_id is None:
        await call.answer("معرّف غير صالح.", show_alert=True)
        return
    order, product, supplier = await _autobuy_load(order_id)
    error = _autobuy_validate(order, product, supplier)
    if error:
        await call.answer(error, show_alert=True)
        return
    if _autobuy_state(order) in ("done", "started"):
        await call.answer("هذا الطلب اشتري أو بدأ شراؤه مسبقاً، لن يُشترى مرة ثانية.",
                          show_alert=True)
        return
    if supplier is None or not supplier.api_key:
        await call.answer("بيانات API المورد غير موجودة.", show_alert=True)
        return
    plan, plan_error = _autobuy_plan(order, product, supplier)
    if plan_error:
        await call.answer(plan_error, show_alert=True)
        return
    section, payload = plan["section"], plan["payload"]
    api_url = (_autobuy_sms_url(supplier.api_url)
               if plan["endpoint"] == "sms"
               else _autobuy_api_url(supplier.api_url))

    # Claim before calling supplier; preserve target_url etc.
    async with Database().session() as session:
        fresh = await session.get(SupplierOrder, order_id)
        if fresh is None or _autobuy_state(fresh) in ("done", "started"):
            await call.answer("هذا الطلب قيد الشراء أو اشتري مسبقاً.", show_alert=True)
            return
        saved = dict(fresh.response_data) if isinstance(
            fresh.response_data, dict) else {}
        saved.update({"autobuy": "started", "section": section,
                      "payload": payload,
                      "started_at": datetime.now(timezone.utc).isoformat()})
        fresh.response_data = saved
        await session.commit()

    try:
        await call.message.edit_text("جارٍ الشراء من المورد…")
    except TelegramBadRequest:
        pass

    data, network_error = None, ""
    try:
        if plan["endpoint"] == "smm_panel":
            # v243: POST key+action=add; claim above already guards
            # double purchase (started/done), exactly like Bot Rise.
            from bot.misc.services.smm_panel import SmmPanelClient
            async with SmmPanelClient(supplier.api_url,
                                      supplier.api_key) as _panel:
                _ok, _ext, _err = await _panel.add_order(
                    payload["service"], payload["link"],
                    payload["quantity"])
            data = ({"success": True, "order": _ext} if _ok
                    else {"success": False, "error": _err})
            raise _PanelDone()
        if plan["endpoint"] == "hero_sms":
            # v244: buy the number; claim above guards double buy.
            from bot.misc.services.hero_sms import HeroSmsClient
            async with HeroSmsClient(supplier.api_url,
                                     supplier.api_key) as _hero:
                for _try in range(8):
                    if payload.get("rent_days"):
                        _ok, _aid, _phone, _cost, _err = \
                            await _hero.rent_number(
                                payload["service"],
                                payload["country"],
                                payload["rent_days"])
                        break
                    _ok, _aid, _phone, _cost, _err = \
                        await _hero.buy_number(
                            payload["service"], payload["country"],
                            operator="any" if _try % 2 == 0 else "",
                            max_price=(float(product.selling_price or 0) or None)
                            if _try >= 2 else None)
                    if _ok or "لا أرقام متوفرة" not in str(_err):
                        break
                    await asyncio.sleep(3)
            data = ({"success": True, "activation_id": _aid,
                     "number": _phone, "cost": _cost} if _ok
                    else {"success": False, "error": _err})
            raise _PanelDone()
        # v300: Bot Rise can take >30s to answer a purchase; a
        # timeout here once refunded a purchase that had executed.
        timeout = aiohttp.ClientTimeout(total=90)
        headers = {"Authorization": f"Bearer {supplier.api_key}",
                   "Content-Type": "application/json",
                   "Accept": "application/json"}
        async with aiohttp.ClientSession(timeout=timeout) as http:
            _attempts = [payload]
            if section == "sms":
                for _sv in (plan.get("sms_servers") or [])[1:]:
                    _attempts.append({**payload, "server": _sv})
            for _payload in _attempts:
                async with http.post(api_url, json=_payload, headers=headers) as resp:
                    data = await resp.json(content_type=None)
                _ok_try, _, _, _ = _autobuy_parse_response(data)
                if _ok_try or (isinstance(data, dict) and str(data.get("status")) == "review"):
                    payload = _payload
                    break
    except _PanelDone:
        pass
    except Exception as e:
        logger.exception("autobuy failed order=%s", order_id)
        # v300: str(TimeoutError()) is "" and used to fall through
        # to a clean-rejection refund. Never leave this empty.
        network_error = str(e) or type(e).__name__

    if network_error:
        await call.message.answer(NL.join([
            f"<b>انقطع الاتصال بالمورد أثناء شراء الطلب #{order_id}</b>",
            "قد يكون الشراء تم والخصم حدث. تحقق من طلباتك عند المورد أولاً.",
            "لن يسمح النظام بمحاولة ثانية حتى تتحقق يدوياً.",
            f"<code>{html.escape(network_error[:300])}</code>",
        ]), parse_mode="HTML")
        return

    if data is None:
        # v300: no supplier answer at all = unknown, never refund.
        await call.message.answer(NL.join([
            f"<b>لم يصل رد من المورد لشراء الطلب #{order_id}</b>",
            "قد يكون الشراء تم والخصم حدث. تحقق من طلباتك عند "
            "المورد أولاً، ولن يسمح النظام بمحاولة ثانية حتى "
            "تتحقق يدوياً.",
        ]), parse_mode="HTML")
        return
    ok, external_id, delivery, error_text = _autobuy_parse_response(data)
    # review = charge may have happened; never mark retryable.
    review = isinstance(data, dict) and str(data.get("status")) == "review"

    async with Database().session() as session:
        fresh = await session.get(SupplierOrder, order_id)
        if fresh is not None:
            saved = dict(fresh.response_data) if isinstance(
                fresh.response_data, dict) else {}
            if ok or review:
                if external_id:
                    fresh.external_order_id = external_id
                saved.update({"autobuy": "done", "section": section,
                              "purchase": data})
                fresh.error_message = None
            else:
                saved.update({"autobuy": "failed", "section": section,
                              "payload": payload, "response": data})
                fresh.error_message = error_text
                if "لا أرقام متوفرة" in str(error_text):
                    # v321: supplier says no numbers although the
                    # catalog shows stock; hide until next sync
                    # brings real stock back.
                    from bot.database.models.main import SupplierProduct as _SP
                    _prod = await session.get(_SP, fresh.product_id)
                    if _prod is not None:
                        _prod.is_visible = False
                        _prod.is_available = False
                        _prod.stock = 0
            fresh.response_data = saved
            await session.commit()

    if not ok and not review:
        # v199: clean supplier failure -> instant exact refund to balance.
        _refunded = Decimal("0")
        try:
            async with Database().session() as session:
                fresh = (await session.execute(
                    select(SupplierOrder).where(SupplierOrder.id == order_id)
                    .with_for_update())).scalar_one_or_none()
                if fresh is not None:
                    _saved = dict(fresh.response_data) if isinstance(fresh.response_data, dict) else {}
                    if _saved.get("payment_method") == "balance" and not _saved.get("refunded"):
                        _refunded = Decimal(str(_saved.get("total_usd") or "0"))
                        if _refunded > 0:
                            _user = (await session.execute(
                                select(User).where(User.telegram_id == fresh.user_id)
                                .with_for_update())).scalar_one_or_none()
                            if _user is not None:
                                from bot.database.models.main import Operations
                                _user.balance = Decimal(str(_user.balance or 0)) + _refunded
                                session.add(Operations(user_id=fresh.user_id, operation_value=_refunded))
                                _saved["refunded"] = str(_refunded)
                                fresh.response_data = _saved
                                fresh.status = "rejected"
                    await session.commit()
        except Exception:
            logger.exception("autobuy refund failed order=%s", order_id)
            _refunded = Decimal("0")
        if _refunded > 0 and int(order.user_id or 0) > 0:
            try:
                await call.bot.send_message(order.user_id, NL.join([
                    "💙 <b>عذراً يا غالي، تعذّر تنفيذ طلبك مؤقتاً عند المورد.</b>",
                    "تمت إعادة مبلغك كاملاً إلى رصيدك في المتجر فوراً.",
                    "يمكنك اختيار بديل آخر، أو التواصل مع الدعم الفني:",
                    "https://yemen-subscriptions-bot.onrender.com/shop/support",
                ]), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="💬 الدعم الفني", url="https://yemen-subscriptions-bot.onrender.com/shop/support"),
                ]]))
            except Exception:
                pass
        await call.message.answer(NL.join([
            f"<b>رفض المورد شراء الطلب #{order_id}</b>",
            f"السبب: {html.escape(error_text)}",
            (f"أُعيد {_fmt(_refunded)} فوراً لرصيد العميل وأُغلق الطلب." if _refunded > 0
             else "لم يُخصم شيء على الأرجح، والطلب باقٍ للشراء اليدوي أو إعادة المحاولة."),
        ]), parse_mode="HTML")
        return

    if section == "smm" and ok:
        try:
            from bot.misc.services.smm_progress import send_live_progress
            await send_live_progress(call.bot, order_id)
        except Exception:
            logger.exception("live progress start failed order=%s", order_id)
    if plan["endpoint"] == "hero_sms" and ok:
        # v244: store activation + send the number to the customer;
        # hero_progress poller delivers the code / auto-refunds.
        _phone = str((data or {}).get("number") or "")
        try:
            async with Database().session() as session:
                fresh = await session.get(SupplierOrder, order_id)
                if fresh is not None:
                    saved = dict(fresh.response_data) if isinstance(
                        fresh.response_data, dict) else {}
                    saved["hero"] = {
                        "activation_id": str(external_id),
                        "phone": _phone,
                        "service": str(payload.get("service") or ""),
                        "rent_days": int(payload.get("rent_days") or 0),
                        "bought_at": datetime.now(
                            timezone.utc).isoformat(),
                        "state": "waiting",
                        # v314: same as supplier 8 (v307).
                        "admin_chat_id": call.message.chat.id,
                        "admin_message_id": call.message.message_id,
                    }
                    fresh.response_data = saved
                    fresh.status = "processing"
                    await session.commit()
        except Exception:
            logger.exception("hero state save failed order=%s", order_id)
        if int(order.user_id or 0) > 0:
            try:
                _sent = await call.bot.send_message(
                    order.user_id,
                    _sms_customer_text(
                        order_id, _phone, payload.get("service")),
                    parse_mode="HTML",
                    reply_markup=_sms_customer_markup(order_id, _phone))
                async with Database().session() as session:
                    fresh = await session.get(SupplierOrder, order_id)
                    if fresh is not None:
                        saved = dict(fresh.response_data) if isinstance(
                            fresh.response_data, dict) else {}
                        hero2 = dict(saved.get("hero") or {})
                        hero2["customer_chat_id"] = _sent.chat.id
                        hero2["customer_message_id"] = _sent.message_id
                        saved["hero"] = hero2
                        fresh.response_data = saved
                        await session.commit()
            except Exception:
                logger.exception("hero number notify failed %s", order_id)
    if plan.get("section") in ("wa-ready", "tg") and ok:
        # Ready = activation flow exactly, except cancel is the
        # admin's button only: state in response_data["sms"] so
        # the same poller delivers the code / refunds on timeout,
        # the customer gets number+instructions+get-code now.
        _section = plan["section"]
        _service = "wa" if _section == "wa-ready" else "tg"
        _phone = _sms_phone_from(data, delivery)
        if not _phone:
            # Number may only appear on the status call.
            try:
                _url, _lbl = _autobuy_status_request(
                    _section, external_id, supplier.api_url)
                if _url and supplier.api_key:
                    _timeout = aiohttp.ClientTimeout(total=30)
                    _headers = {
                        "Authorization":
                            f"Bearer {supplier.api_key}",
                        "Accept": "application/json"}
                    async with aiohttp.ClientSession(
                            timeout=_timeout) as _http:
                        async with _http.get(
                                _url, headers=_headers) as _resp:
                            _sdata = await _resp.json(
                                content_type=None)
                    _phone = _sms_phone_from(
                        _sdata, _autobuy_delivery_text(_sdata))
            except Exception:
                logger.exception(
                    "ready phone status fetch failed %s", order_id)
        try:
            async with Database().session() as session:
                fresh = await session.get(SupplierOrder, order_id)
                if fresh is not None:
                    saved = dict(fresh.response_data) if isinstance(
                        fresh.response_data, dict) else {}
                    saved["sms"] = {
                        "external_id": str(external_id),
                        "phone": _phone,
                        "service": _service,
                        "section": _section,
                        "bought_at": datetime.now(
                            timezone.utc).isoformat(),
                        "state": "waiting",
                        "admin_chat_id": call.message.chat.id,
                        "admin_message_id": call.message.message_id,
                    }
                    fresh.response_data = saved
                    fresh.status = "processing"
                    await session.commit()
        except Exception:
            logger.exception("ready state save failed %s", order_id)
        if int(order.user_id or 0) > 0 and _phone:
            try:
                _cmsg = await call.bot.send_message(
                    order.user_id,
                    _sms_customer_text(
                        order_id, _phone, _service, ready=True),
                    parse_mode="HTML",
                    reply_markup=_ready_customer_markup(
                        order_id, _phone))
                async with Database().session() as session:
                    fresh = await session.get(SupplierOrder, order_id)
                    if fresh is not None:
                        saved = dict(fresh.response_data) \
                            if isinstance(fresh.response_data,
                                          dict) else {}
                        _sms_saved = dict(saved.get("sms") or {})
                        _sms_saved["customer_chat_id"] = _cmsg.chat.id
                        _sms_saved["customer_message_id"] = \
                            _cmsg.message_id
                        saved["sms"] = _sms_saved
                        fresh.response_data = saved
                        await session.commit()
            except Exception:
                logger.exception("ready number notify failed %s",
                                 order_id)
        elif not _phone:
            try:
                await call.message.answer(
                    f"⚠️ الرقم الجاهز للطلب #{order_id} لم يظهر "
                    "عند المورد بعد؛ المتابعة التلقائية سترسله "
                    "للعميل فور ظهوره، والكود يصله تلقائياً.",
                    parse_mode="HTML")
            except Exception:
                pass
    if plan["endpoint"] == "sms" and ok:
        # v300: Bot Rise number -> sms_progress poller delivers the
        # code / auto-refunds; customer gets number + buttons now.
        _phone = _sms_phone_from(data, delivery)
        try:
            async with Database().session() as session:
                fresh = await session.get(SupplierOrder, order_id)
                if fresh is not None:
                    saved = dict(fresh.response_data) if isinstance(
                        fresh.response_data, dict) else {}
                    saved["sms"] = {
                        "external_id": str(external_id),
                        "phone": _phone,
                        "service": str(payload.get("service") or ""),
                        "bought_at": datetime.now(
                            timezone.utc).isoformat(),
                        "state": "waiting",
                        # v307: admin message rewritten on cancel /
                        # code arrival, buttons removed.
                        "admin_chat_id": call.message.chat.id,
                        "admin_message_id": call.message.message_id,
                    }
                    fresh.response_data = saved
                    fresh.status = "processing"
                    await session.commit()
        except Exception:
            logger.exception("sms state save failed order=%s", order_id)
        if int(order.user_id or 0) > 0 and _phone:
            try:
                _cmsg = await call.bot.send_message(
                    order.user_id,
                    _sms_customer_text(
                        order_id, _phone, payload.get("service")),
                    parse_mode="HTML",
                    reply_markup=_sms_customer_markup(order_id, _phone))
                # v307: customer message rewritten on code /
                # cancel so buttons always match the real state.
                async with Database().session() as session:
                    fresh = await session.get(SupplierOrder, order_id)
                    if fresh is not None:
                        saved = dict(fresh.response_data) if isinstance(
                            fresh.response_data, dict) else {}
                        _sms_saved = dict(saved.get("sms") or {})
                        _sms_saved["customer_chat_id"] = _cmsg.chat.id
                        _sms_saved["customer_message_id"] = (
                            _cmsg.message_id)
                        saved["sms"] = _sms_saved
                        fresh.response_data = saved
                        await session.commit()
            except Exception:
                logger.exception("sms number notify failed %s", order_id)
    status_line = ""
    if isinstance(data, dict) and data.get("status"):
        status_line = f"حالة المورد: <b>{html.escape(str(data['status']))}</b>"
    await _edit_or_send(
        call,
        _autobuy_success_text(order_id, external_id, status_line,
                              delivery, section),
        reply_markup=_autobuy_result_markup(order_id, section))


@router.callback_query(F.data.startswith("sb_autobuy_status:"))
async def supplier_autobuy_status(call: CallbackQuery) -> None:
    await _safe_answer(call)
    if not _is_admin(call.from_user.id):
        await call.answer("ليس لديك صلاحية.", show_alert=True)
        return
    order_id = _autobuy_order_id(call)
    if order_id is None:
        await call.answer("معرّف غير صالح.", show_alert=True)
        return
    order, product, supplier = await _autobuy_load(order_id)
    if order is None or product is None or supplier is None:
        await call.answer("الطلب غير موجود.", show_alert=True)
        return
    # v307: a finished SMS order is never queried again.
    _rd = order.response_data if isinstance(
        order.response_data, dict) else {}
    _sms_state = (_rd.get("sms") or {}).get("state")
    if _sms_state in ("refunded", "cancelled"):
        await call.answer(
            "هذا الطلب انتهى: أُلغي وأُعيد مبلغ العميل.",
            show_alert=True)
        return
    # delivered: get-code stays usable to request the code again.
    section = _autobuy_section(product.external_id)
    # v243: SMM panel status via POST action=status + live progress.
    from bot.misc.services.smm_panel import (
        SmmPanelClient, is_smm_panel_url)
    if section == "smm" and is_smm_panel_url(supplier.api_url):
        if not order.external_order_id:
            await call.answer("لا يوجد رقم طلب مورد محفوظ لهذا الطلب بعد.",
                              show_alert=True)
            return
        try:
            from bot.misc.services.smm_progress import (
                edit_live_progress, refresh_smm_progress)
            prog, prog_err, _rl = await refresh_smm_progress(
                order_id, bot=call.bot, force=True)
            await edit_live_progress(call.bot, order_id)
            if prog is None:
                await _edit_or_send(
                    call,
                    f"تعذر جلب الحالة: <code>{html.escape(str(prog_err or ''))}</code>",
                    reply_markup=_autobuy_result_markup(order_id, section))
            else:
                await _edit_or_send(call, NL.join([
                    f"✅ <b>تم الشراء من المورد - الطلب #{order_id}</b>",
                    f"رقم طلب المورد: <code>{html.escape(str(order.external_order_id))}</code>",
                    "",
                    f"<b>حالة الطلب عند المورد:</b> {html.escape(str(prog.get('status_ar') or ''))}",
                    f"تم: <b>{prog.get('done')}</b> من <b>{prog.get('quantity')}</b> — المتبقي: <b>{prog.get('remains')}</b>",
                ]), reply_markup=_autobuy_result_markup(order_id, section))
        except Exception:
            logger.exception("smm panel status failed order=%s", order_id)
            await call.answer("تعذر جلب الحالة من المورد.", show_alert=True)
        return
    # v244: HeroSMS status = one poll (delivers code / refunds).
    from bot.misc.services.hero_sms import is_hero_sms_url as _is_hero
    if section == "sms" and _is_hero(supplier.api_url):
        if not order.external_order_id:
            await call.answer("لا يوجد رقم مشترى لهذا الطلب بعد.",
                              show_alert=True)
            return
        try:
            from bot.misc.services.hero_progress import check_hero_order
            _decision = await check_hero_order(call.bot, order_id)
            _texts = {
                "deliver": "وصل الكود وسُلّم للعميل ✅",
                "wait": "الكود لم يصل بعد، المتابعة التلقائية شغالة.",
                "refund_timeout": "انتهت المهلة وأُعيد مبلغ العميل كاملاً.",
                "refund_cancel": "أُلغي عند المورد وأُعيد مبلغ العميل.",
            }
            await _edit_or_send(call, NL.join([
                f"<b>حالة رقم الطلب #{order_id}</b>",
                _texts.get(_decision, "الحالة غير معروفة بعد."),
            ]), reply_markup=_autobuy_result_markup(order_id, section))
        except Exception:
            logger.exception("hero status failed order=%s", order_id)
            await call.answer("تعذر جلب الحالة من المورد.",
                              show_alert=True)
        return
    url, _label = _autobuy_status_request(
        section, order.external_order_id, supplier.api_url)
    if not url:
        await call.answer("لا يوجد رقم طلب مورد محفوظ لهذا الطلب بعد.",
                          show_alert=True)
        return
    if not supplier.api_key:
        await call.answer("بيانات API المورد غير موجودة.", show_alert=True)
        return
    try:
        timeout = aiohttp.ClientTimeout(total=30)
        headers = {"Authorization": f"Bearer {supplier.api_key}",
                   "Accept": "application/json"}
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.get(url, headers=headers) as resp:
                data = await resp.json(content_type=None)
    except Exception as e:
        logger.exception("Bot Rise autobuy status failed order=%s", order_id)
        await _edit_or_send(
            call,
            f"تعذر جلب الحالة من المورد: <code>{html.escape(str(e)[:300])}</code>",
            reply_markup=_autobuy_result_markup(order_id, section))
        return
    ok, _eid, _delivery, error_text = _autobuy_parse_response(data)
    if not ok:
        await _edit_or_send(call, NL.join([
            f"<b>حالة الطلب #{order_id} عند المورد</b>",
            f"السبب: {html.escape(error_text)}"]),
            reply_markup=_autobuy_result_markup(order_id, section))
        return
    if section in ("wa-ready", "tg"):
        # Legacy ready order (bought before the ready state):
        # backfill it and run one check only. The number is NOT
        # sent to the customer from here (user rule 2026-12-31:
        # old orders like #106/#107 were already refunded by
        # the supplier); a refunded/cancelled supplier status
        # cancels our order and refunds the customer instead.
        _rd1 = order.response_data if isinstance(
            order.response_data, dict) else {}
        _sms1 = dict(_rd1.get("sms") or {})
        _phone1 = (_sms_phone_from(data, _delivery)
                   or str(_sms1.get("phone") or ""))
        if _sms1.get("state") not in ("delivered", "refunded",
                                      "cancelled"):
            async with Database().session() as session:
                fresh = await session.get(SupplierOrder, order_id)
                if fresh is not None:
                    saved = dict(fresh.response_data) if isinstance(
                        fresh.response_data, dict) else {}
                    _cur = dict(saved.get("sms") or {})
                    _cur.update({
                        "external_id": str(order.external_order_id),
                        "phone": _phone1,
                        "service": ("wa" if section == "wa-ready"
                                    else "tg"),
                        "section": section,
                        "state": _cur.get("state") or "waiting",
                    })
                    _cur.setdefault(
                        "bought_at",
                        datetime.now(timezone.utc).isoformat())
                    _cur.setdefault("admin_chat_id",
                                    call.message.chat.id)
                    _cur.setdefault("admin_message_id",
                                    call.message.message_id)
                    saved["sms"] = _cur
                    fresh.response_data = saved
                    if fresh.status == "pending":
                        fresh.status = "processing"
                    await session.commit()
                    _sms1 = _cur
            # One immediate check: refunded at the supplier ->
            # cancel here + refund the customer; code -> deliver.
            try:
                from bot.misc.services.sms_progress import \
                    check_sms_order as _check_ready
                await _check_ready(call.bot, order_id)
            except Exception:
                logger.exception(
                    "legacy ready check failed %s", order_id)
    if section == "smm":
        from bot.misc.services.smm_progress import (
            edit_live_progress, refresh_smm_progress)
        await refresh_smm_progress(order_id, bot=call.bot, force=True)
        await edit_live_progress(call.bot, order_id)
    else:
        async with Database().session() as session:
            fresh = await session.get(SupplierOrder, order_id)
            if fresh is not None:
                saved = dict(fresh.response_data) if isinstance(
                    fresh.response_data, dict) else {}
                saved["status_check"] = data
                saved["status_checked_at"] = datetime.now(timezone.utc).isoformat()
                fresh.response_data = saved
                await session.commit()
    await _edit_or_send(call, NL.join([
        f"✅ <b>تم الشراء من المورد - الطلب #{order_id}</b>",
        f"رقم طلب المورد: <code>{html.escape(str(order.external_order_id or '-'))}</code>",
        "", f"<b>حالة الطلب عند المورد</b>",
        _autobuy_status_text(data)]),
        reply_markup=_autobuy_result_markup(order_id, section))


@router.callback_query(F.data.startswith("sb_autobuy_cancel_number:"))
async def supplier_autobuy_cancel_number(call: CallbackQuery) -> None:
    await _safe_answer(call)
    if not _is_admin(call.from_user.id):
        await call.answer("ليس لديك صلاحية.", show_alert=True)
        return
    order_id = _autobuy_order_id(call)
    if order_id is None:
        await call.answer("معرّف غير صالح.", show_alert=True)
        return
    order, product, supplier = await _autobuy_load(order_id)
    if order is None or product is None or supplier is None:
        await call.answer("الطلب غير موجود.", show_alert=True)
        return
    _section = _autobuy_section(product.external_id)
    if _section not in ("sms", "wa-ready", "tg") or \
            not order.external_order_id:
        await call.answer("لا يوجد رقم مشترى لهذا الطلب.", show_alert=True)
        return
    if _section in ("wa-ready", "tg"):
        # Ready cancel = admin only, same refund path as
        # activation. Legacy orders bought before the ready
        # state existed get it backfilled from the purchase.
        _rd0 = order.response_data if isinstance(
            order.response_data, dict) else {}
        if not (_rd0.get("sms") or {}).get("external_id"):
            _phone0 = _sms_phone_from(
                _rd0.get("purchase") or {},
                _autobuy_delivery_text(_rd0.get("purchase") or {}))
            async with Database().session() as session:
                fresh = await session.get(SupplierOrder, order_id)
                if fresh is not None:
                    saved = dict(fresh.response_data) if isinstance(
                        fresh.response_data, dict) else {}
                    saved["sms"] = {
                        "external_id": str(order.external_order_id),
                        "phone": _phone0,
                        "service": ("wa" if _section == "wa-ready"
                                    else "tg"),
                        "section": _section,
                        "bought_at": datetime.now(
                            timezone.utc).isoformat(),
                        "state": "waiting",
                        "admin_chat_id": call.message.chat.id,
                        "admin_message_id": call.message.message_id,
                    }
                    fresh.response_data = saved
                    if fresh.status == "pending":
                        fresh.status = "processing"
                    await session.commit()
        from bot.misc.services.sms_progress import cancel_sms_order
        _result = await cancel_sms_order(
            call.bot, order_id, by_customer=False)
        await call.message.answer(
            f"إلغاء الرقم الجاهز للطلب #{order_id}: "
            + ("أُلغي وأُعيد مبلغ العميل كاملاً."
               if _result == "refunded" else
               "هذا الطلب انتهى أو لا رقم قيد الانتظار له."),
            parse_mode="HTML")
        return
    # v244: HeroSMS cancel + full customer refund.
    from bot.misc.services.hero_sms import (
        HeroSmsClient, is_hero_sms_url as _is_hero2)
    if _is_hero2(supplier.api_url):
        try:
            async with HeroSmsClient(supplier.api_url,
                                     supplier.api_key) as _hero:
                await _hero.cancel(order.external_order_id)
        except Exception:
            logger.exception("hero cancel failed order=%s", order_id)
        from bot.misc.services.hero_progress import _refund_order
        _refunded = await _refund_order(
            order_id, "ألغى المشرف الرقم قبل وصول الكود")
        if int(order.user_id or 0) > 0 and _refunded > 0:
            try:
                await call.bot.send_message(order.user_id, NL.join([
                    "💙 <b>عذراً يا غالي، أُلغي رقم التفعيل.</b>",
                    "تمت إعادة مبلغك كاملاً إلى رصيدك في المتجر.",
                ]), parse_mode="HTML")
            except Exception:
                pass
        await call.message.answer(
            f"تم إلغاء رقم الطلب #{order_id} عند HeroSMS"
            + (f" وأُعيد {_fmt(_refunded)} لرصيد العميل."
               if _refunded > 0 else "."),
            parse_mode="HTML")
        return
    # v300: orders with sms state cancel + refund in one path.
    _rd = order.response_data if isinstance(
        order.response_data, dict) else {}
    if (_rd.get("sms") or {}).get("state") == "waiting":
        from bot.misc.services.sms_progress import cancel_sms_order
        _result = await cancel_sms_order(
            call.bot, order_id, by_customer=False)
        await call.message.answer(
            f"إلغاء رقم الطلب #{order_id}: "
            + ("أُلغي عند المورد وأُعيد مبلغ العميل كاملاً."
               if _result == "refunded" else
               "لم يؤكد المورد الإلغاء بعد، ولم يُعاد مال العميل. "
               "تحقق من طلباتك عنده."),
            parse_mode="HTML")
        return
    # v307: finished SMS orders never reach the supplier again.
    if (_rd.get("sms") or {}).get("state") in (
            "refunded", "delivered", "cancelled"):
        await call.answer("هذا الطلب انتهى ولا يُلغى من جديد.",
                          show_alert=True)
        return
    # v302: legacy orders use the same verified cancel; the
    # supplier's success reply alone proved false on order #49.
    from bot.misc.services.sms_progress import cancel_sms_at_supplier
    try:
        confirmed = await cancel_sms_at_supplier(
            supplier, order.external_order_id)
    except Exception as e:
        logger.exception("Bot Rise sms cancel failed order=%s", order_id)
        await call.message.answer(
            f"تعذر الإلغاء عند المورد: <code>{html.escape(str(e)[:300])}</code>",
            parse_mode="HTML")
        return
    if confirmed:
        async with Database().session() as session:
            fresh = await session.get(SupplierOrder, order_id)
            if fresh is not None:
                saved = dict(fresh.response_data) if isinstance(
                    fresh.response_data, dict) else {}
                saved.update({"autobuy": "failed",
                              "cancel_verified": True})
                fresh.response_data = saved
                fresh.external_order_id = None
                await session.commit()
        await call.message.answer(
            f"تم إلغاء الرقم عند المورد للطلب #{order_id} "
            "وتأكدنا من حالته عنده. يمكنك إعادة الشراء "
            "التلقائي أو اليدوي.", parse_mode="HTML")
    else:
        await call.message.answer(NL.join([
            f"<b>أُرسل إلغاء رقم الطلب #{order_id} للمورد "
            "ولم يؤكده بعد</b>",
            "الطلب ما زال ظاهراً عنده قيد المعالجة، فلا تعتبر "
            "الرقم ملغياً. تابعه بتذكرة دعم المورد برقم طلبه، "
            "وردّ عميلك أو بدّل له من عندك دون انتظار المورد."]),
            parse_mode="HTML",
            reply_markup=_autobuy_result_markup(order_id, "sms"))

# ============================================================
#  v300: CUSTOMER SMS BUTTONS (get code / cancel number)
# ============================================================

async def _sms_customer_order(call):
    """(order, supplier, is_hero) for the owning customer only."""
    order_id = _autobuy_order_id(call)
    if order_id is None:
        await call.answer("معرّف غير صالح.", show_alert=True)
        return None, None, False
    order, product, supplier = await _autobuy_load(order_id)
    if order is None:
        await call.answer("الطلب غير موجود.", show_alert=True)
        return None, None, False
    if int(order.user_id or 0) != int(call.from_user.id):
        await call.answer("هذا الطلب ليس لك.", show_alert=True)
        return None, None, False
    from bot.misc.services.hero_sms import is_hero_sms_url
    is_hero = bool(supplier is not None
                   and is_hero_sms_url(supplier.api_url))
    return order, supplier, is_hero


@router.callback_query(F.data.startswith("sb_sms_code:"))
async def customer_sms_code(call: CallbackQuery) -> None:
    await _safe_answer(call)
    order, supplier, is_hero = await _sms_customer_order(call)
    if order is None:
        return
    if is_hero:
        _rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        _hero = dict(_rd.get("hero") or {})
        if _hero.get("state") == "delivered":
            # v314: re-request the code, like supplier 8.
            from bot.misc.services.hero_sms import HeroSmsClient
            _code = ""
            try:
                async with HeroSmsClient(
                        supplier.api_url,
                        supplier.api_key) as _h:
                    _st, _code = await _h.status(
                        _hero.get("activation_id"))
            except Exception:
                logger.exception(
                    "hero code again failed %s", order.id)
            _code = _code or str(_hero.get("code") or "")
            await call.message.answer(
                NL.join([
                    f"📩 <b>كود رقم الطلب #{order.id}</b>",
                    f"الرقم: <code>{html.escape(str(_hero.get('phone') or ''))}</code>",
                    f"الكود: <code>{html.escape(_code)}</code>",
                ]) if _code else
                "المورد لم يرجع كوداً جديداً الآن. جرّب بعد "
                "قليل، أو راجع الدعم الفني.",
                parse_mode="HTML")
            return
        from bot.misc.services.hero_progress import check_hero_order
        decision = await check_hero_order(call.bot, order.id)
    else:
        _rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        if (_rd.get("sms") or {}).get("state") == "delivered":
            # v307: code already delivered; re-request it.
            from bot.misc.services.sms_progress import fetch_code_again
            _code = await fetch_code_again(call.bot, order.id)
            await call.message.answer(
                "أرسلنا الكود الحالي من المورد في رسالة جديدة ✅"
                if _code else
                "المورد لم يرجع كوداً جديداً الآن. جرّب بعد قليل، "
                "أو راجع الدعم الفني.")
            return
        from bot.misc.services.sms_progress import check_sms_order
        decision = await check_sms_order(
            call.bot, order.id, by_customer=True)
    if decision == "wait" and not is_hero:
        # v308: customer sees the live order state, like admin.
        from bot.misc.services.sms_progress import sms_status_detail
        _d = await sms_status_detail(order.id)
        if _d:
            _lines = [
                "<b>حالة طلبك عند المورد</b>",
                f"الحالة: {html.escape(_d['status'] or 'pending')}",
                f"الرقم: <code>{html.escape(_d['phone'])}</code>",
            ]
            if _d.get("expires_in") is not None:
                _lines.append(
                    f"ينتهي بعد: {_d['expires_in']} ثانية")
            if _d.get("elapsed") is not None:
                _lines.append(f"مرّ: {_d['elapsed']} ثانية")
            if _d.get("message"):
                _lines.append(
                    f"رسالة المورد: {html.escape(_d['message'])}")
            _lines.append(
                "أدخل الرقم في التطبيق واطلب الكود، وسيصلك هنا "
                "تلقائياً فور وصوله.")
            await call.message.answer(
                NL.join(_lines), parse_mode="HTML")
            return
    texts = {
        "deliver": "وصل الكود، تجده في رسالة جديدة هنا ✅",
        "wait": "الكود لم يصل بعد. أدخل الرقم في التطبيق واطلب "
                "الكود، وسيصلك هنا تلقائياً فور وصوله.",
        "refund_timeout": "انتهت المهلة وأُعيد مبلغك كاملاً لرصيدك.",
        "refund_cancel": "أُلغي الرقم وأُعيد مبلغك كاملاً لرصيدك.",
        "cancel_pending": "طلبنا إلغاء الرقم عند المورد، وبمجرد "
                          "تأكيده يُعاد مبلغك كاملاً فوراً.",
        "idle": "لا يوجد رقم قيد الانتظار لهذا الطلب.",
        "missing": "الطلب غير موجود.",
    }
    await call.message.answer(
        texts.get(decision, "الحالة غير معروفة بعد، حاول بعد قليل."))


@router.callback_query(F.data.startswith("sb_sms_replace:"))
async def customer_sms_replace(call: CallbackQuery) -> None:
    await _safe_answer(call)
    order, supplier, is_hero = await _sms_customer_order(call)
    if order is None:
        return
    if not is_hero:
        await call.message.answer(
            "الاستبدال متاح لأرقام HeroSMS فقط حالياً. "
            "يمكنك الإلغاء واسترداد مبلغك كاملاً.")
        return
    from bot.misc.services.hero_progress import replace_hero_number
    result, phone = await replace_hero_number(call.bot, order.id)
    texts = {
        "replaced": "تم استبدال الرقم ✅ تجد الرقم الجديد "
                    "في رسالة جديدة هنا.",
        "refund": "تعذر الاستبدال، فأُعيد مبلغك كاملاً لرصيدك.",
        "idle": "لا يوجد رقم قيد الانتظار لهذا الطلب.",
        "failed": "تعذر الاستبدال الآن، حاول بعد قليل أو ألغِ "
                  "الرقم واسترد مبلغك.",
        "cooldown": "الاستبدال متاح بعد دقيقتين من شراء الرقم. "
                    "انتظر قليلاً ثم حاول مرة أخرى.",
    }
    await call.message.answer(texts.get(result, texts["failed"]))


@router.callback_query(F.data.startswith("sb_sms_cancel:"))
async def customer_sms_cancel(call: CallbackQuery) -> None:
    await _safe_answer(call)
    order, supplier, is_hero = await _sms_customer_order(call)
    if order is None:
        return
    _rd = order.response_data if isinstance(order.response_data, dict) else {}
    _sms = dict(_rd.get("sms") or {})
    if _sms.get("own_ready"):
        try:
            _bought = datetime.fromisoformat(str(_sms.get("last_code_at") or _sms.get("bought_at") or "").replace("Z", "+00:00"))
            if _bought.tzinfo is None: _bought = _bought.replace(tzinfo=timezone.utc)
            _elapsed = (datetime.now(timezone.utc) - _bought).total_seconds()
        except Exception:
            _elapsed = 9999
        if _sms.get("code") or _sms.get("state") != "waiting":
            await call.message.answer("وصل الكود أو أُغلق الطلب، فلا يمكن الإلغاء.")
            return
        if _elapsed < 120:
            await call.message.answer(f"الإلغاء متاح بعد {int(120-_elapsed)} ثانية.")
            return
        from sqlalchemy import text as _text
        async with Database().session() as session:
            o = await session.get(SupplierOrder, order.id)
            total = Decimal(str((o.response_data or {}).get("total_usd") or o.selling_price or 0))
            u = (await session.execute(select(User).where(User.telegram_id == o.user_id).with_for_update())).scalar_one_or_none()
            if u is not None:
                u.balance = Decimal(str(u.balance or 0)) + total
            await session.execute(_text("UPDATE ready_accounts SET status='ready' WHERE id=:i AND status='reserved'"), {"i": _sms.get("ready_account_id")})
            prod = await session.get(SupplierProduct, o.product_id)
            if prod is not None: prod.stock = int(prod.stock or 0) + 1
            o.status = "cancelled"
            rd2 = dict(o.response_data or {}); st2 = dict(rd2.get("sms") or {}); st2["state"] = "cancelled"; rd2["sms"] = st2; o.response_data = rd2
            await session.commit()
        await call.message.answer("💙 أُلغي الشراء وعاد مبلغك كاملاً إلى رصيدك في المحفظة.")
        return
    if is_hero:
        from bot.misc.services.hero_sms import HeroSmsClient
        from bot.misc.services.hero_progress import _refund_order
        rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        hero = dict(rd.get("hero") or {})
        if hero.get("state") != "waiting":
            await call.message.answer(
                "لا يوجد رقم قيد الانتظار لهذا الطلب.")
            return
        # v325: supplier refuses cancel before two minutes.
        try:
            _bought = datetime.fromisoformat(
                str(hero.get("bought_at") or "").replace(
                    "Z", "+00:00"))
            if _bought.tzinfo is None:
                _bought = _bought.replace(tzinfo=timezone.utc)
            _elapsed = (datetime.now(timezone.utc)
                        - _bought).total_seconds()
        except Exception:
            _elapsed = 999
        if _elapsed < 120:
            await call.message.answer(
                "الإلغاء متاح بعد دقيقتين من شراء الرقم أو "
                "استبداله. انتظر قليلاً ثم حاول مرة أخرى.")
            return
        confirmed = False
        try:
            async with HeroSmsClient(supplier.api_url,
                                     supplier.api_key) as _hero:
                confirmed = await _hero.cancel(
                    hero.get("activation_id"))
        except Exception:
            logger.exception("hero customer cancel failed %s",
                             order.id)
        if not confirmed:
            await call.message.answer(
                "طلبنا الإلغاء من المورد ولم يؤكده بعد. "
                "إن لم يصل كود خلال المهلة يُعاد مبلغك تلقائياً.")
            return
        refunded = await _refund_order(
            order.id, "ألغى العميل الرقم قبل وصول الكود")
        await call.message.answer(
            "💙 تم إلغاء الرقم وأُعيد مبلغك كاملاً إلى رصيدك."
            if refunded > 0 else "تم إلغاء الرقم.")
        from bot.misc.services.hero_progress import _edit_messages
        await _edit_messages(
            call.bot, hero,
            NL.join([
                f"❌ <b>أُلغي رقم الطلب #{order.id}</b>",
                f"الرقم: <code>{html.escape(str(hero.get('phone') or ''))}</code>",
                "أُعيد مبلغك كاملاً إلى رصيدك، والطلب مغلق.",
            ]),
            NL.join([
                f"❌ <b>أُلغي رقم الطلب #{order.id} من العميل</b>",
                f"الرقم: <code>{html.escape(str(hero.get('phone') or ''))}</code>",
                f"أُعيد ${refunded} لرصيد العميل. الطلب مغلق، "
                "لا إجراء آخر ولا جلب كود.",
            ]))
        return
    from bot.misc.services.sms_progress import cancel_sms_order
    result = await cancel_sms_order(
        call.bot, order.id, by_customer=True)
    texts = {
        "refunded": "💙 تم إلغاء الرقم وأُعيد مبلغك كاملاً إلى رصيدك.",
        "cancel_pending": "طلبنا الإلغاء من المورد ولم يؤكده بعد. "
                          "سنعلمك فور تأكيده، وإن لم يصل كود خلال "
                          "المهلة يُعاد مبلغك تلقائياً.",
        "idle": "لا يوجد رقم قيد الانتظار لهذا الطلب.",
        "missing": "الطلب غير موجود.",
    }
    await call.message.answer(
        texts.get(result, "تعذر الإلغاء الآن، حاول بعد قليل."))
