"""Local subscription purchase flow.

Steps:
    1. start_buy_flow()        user clicked "Buy Now" on a subscription
    2. choose_quantity()       render quantity picker
    3. quantity_selected()     store quantity, go to payment
    4. choose_payment()        render payment method picker
    5. payment_selected()      dispatch to specific payment handler
"""
from __future__ import annotations

import html
import logging
from datetime import datetime, timezone
from decimal import Decimal

from aiogram import Router, F
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import noload

from bot.database.main import Database
from bot.database.models.main import (
    LocalSubscription, PaymentMethod, User,
    LocalSubscriptionOrder, LocalSubscriptionCode, VerifiedTransaction,
)
from bot.states import LocalBuy
from bot.i18n import get_current_locale
from bot.misc.services.txid_verify import classify_txid_method, validate_txid_format, normalize_binance_txid, verify_binance_pay_txid, verify_tron_usdt_txid, copyable_account_value, account_info_rest_lines, payment_method_order_key, TxVerifyError, account_info_display_lines, apply_structured_accounts
from bot.misc.services.updates_channel import send_purchase_post
from bot.misc import EnvKeys


logger = logging.getLogger(__name__)


def _get_admin_ids() -> list[int]:
    """Return a list of admin telegram ids (same resolution as the wallet flow).

    Priority:
      1. EnvKeys.ADMINS (comma-separated) if present
      2. EnvKeys.ADMIN_ID (single) if present
      3. EnvKeys.OWNER_ID (single, guaranteed)
    """
    result: list[int] = []
    admins_raw = getattr(EnvKeys, "ADMINS", None)
    if admins_raw:
        if isinstance(admins_raw, (list, tuple, set)):
            for x in admins_raw:
                try:
                    result.append(int(x))
                except (ValueError, TypeError):
                    continue
        else:
            for p in str(admins_raw).split(","):
                p = p.strip()
                if not p:
                    continue
                try:
                    result.append(int(p))
                except ValueError:
                    continue
    single_raw = getattr(EnvKeys, "ADMIN_ID", None)
    if single_raw:
        try:
            result.append(int(single_raw))
        except (ValueError, TypeError):
            pass
    owner_raw = getattr(EnvKeys, "OWNER_ID", None)
    if owner_raw:
        try:
            owner = int(owner_raw)
            if owner not in result:
                result.append(owner)
        except (ValueError, TypeError):
            pass
    return list(dict.fromkeys(result))
router = Router()
NL = chr(10)


async def _safe_answer(call: CallbackQuery):
    try:
        await call.answer()
    except TelegramBadRequest:
        pass


async def _get_user_balance(user_id: int) -> Decimal:
    """Return current balance of the given telegram user (0 if missing)."""
    async with Database().session() as session:
        result = await session.execute(
            select(User.balance).where(User.telegram_id == user_id)
        )
        row = result.first()
    if row is None:
        return Decimal("0.00")
    return Decimal(str(row[0] or 0)).quantize(Decimal("0.01"))


def _fmt(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'))}" + chr(36)


def _quantity_keyboard(sub_id: int, max_qty: int) -> InlineKeyboardMarkup:
    """Smart quantity picker with preset values + manual input."""
    rows: list[list[InlineKeyboardButton]] = []

    # Preset values (only those <= max_qty)
    PRESETS = [1, 2, 3, 5, 10, 25, 50, 100]
    available_presets = [n for n in PRESETS if n <= max_qty]

    # Build preset grid (up to 5 per row)
    current_row: list[InlineKeyboardButton] = []
    for n in available_presets:
        current_row.append(InlineKeyboardButton(
            text=str(n),
            callback_data=f"lb_qty:{sub_id}:{n}",
            style="primary",
        ))
        if len(current_row) == 5:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)

    # "All quantity" button if max > 100
    if max_qty > 100:
        rows.append([InlineKeyboardButton(
            text=(f" All quantity ({max_qty})" if get_current_locale() == "en" else f" كل الكمية ({max_qty})"),
            callback_data=f"lb_qty:{sub_id}:{max_qty}",
            style="success",
        )])

    # Manual input button
    rows.append([InlineKeyboardButton(
        text=(" Enter custom number" if get_current_locale() == "en" else " إدخال رقم مخصص"),
        callback_data=f"lb_qty_manual:{sub_id}",
        style="primary",
    )])

    # Back
    rows.append([InlineKeyboardButton(
        text=("🔙 Back" if get_current_locale() == "en" else "🔙 رجوع"),
        callback_data=f"local_sub:{sub_id}",
        style="primary",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _pm_display_name(pm):
    """Display name for a payment method: English/Arabic + icon (display only)."""
    _name = (getattr(pm, "name", "") or "")
    if "بايننس" in _name or "Binance" in _name:
        return "🟡 Binance" if get_current_locale() == "en" else "🟡 بايننس (Binance)"
    if "كريبتو" in _name or "USDT" in _name or "TRC20" in _name:
        return "💰 Crypto USDT (TRC20)" if get_current_locale() == "en" else "💰 كريبتو USDT (TRC20)"
    if "الكريمي" in _name:
        return "🏦 Al-Kuraimi Bank" if get_current_locale() == "en" else "🏦 بنك الكريمي"
    if "جيب" in _name:
        return "👛 Jeeb Wallet" if get_current_locale() == "en" else "👛 محفظة جيب"
    if "موبايل موني" in _name:
        return "📱 Mobile Money Wallet" if get_current_locale() == "en" else "📱 محفظة موبايل موني"
    return _name


def _payment_keyboard(sub_id: int, qty: int, total: Decimal,
                      balance: Decimal, methods: list) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if balance >= total:
        balance_text = (" Bot balance (instant)" if get_current_locale() == "en" else " رصيد البوت (فوري)")
        balance_cb = f"lb_pay_balance:{sub_id}:{qty}"
        balance_style = "success"
    else:
        balance_text = (" Bot balance (insufficient)" if get_current_locale() == "en" else " رصيد البوت (غير كافٍ)")
        balance_cb = "lb_insufficient_balance"
        balance_style = "danger"
    rows.append([InlineKeyboardButton(
        text=balance_text,
        callback_data=balance_cb,
        style=balance_style,
    )])
    for pm in methods:
        style = (pm.style or "primary").lower()
        if style not in {"success", "primary", "danger"}:
            style = "primary"
        rows.append([InlineKeyboardButton(
            text=_pm_display_name(pm),
            callback_data=f"lb_pay:{sub_id}:{qty}:{pm.id}",
            style=style,
        )])
    rows.append([InlineKeyboardButton(
        text=("🔙 Back" if get_current_locale() == "en" else "🔙 رجوع"),
        callback_data=f"local_buy:{sub_id}",
        style="primary",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def start_buy_flow(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)
    try:
        sub_id = int((call.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await call.answer("معرّف الاشتراك غير صالح.", show_alert=True)
        return
    async with Database().session() as session:
        sub = await session.get(LocalSubscription, sub_id)
        if sub is None or not sub.is_active:
            await call.answer("هذا الاشتراك لم يعد متوفرًا.", show_alert=True)
            return
        delivery_type = (sub.delivery_type or "codes").lower()

        if delivery_type == "codes":
            cpp = int(sub.codes_per_purchase or 1)
            if cpp < 1:
                cpp = 1
            free_count = (await session.execute(
                select(func.count()).select_from(LocalSubscriptionCode).where(
                    LocalSubscriptionCode.subscription_id == sub_id,
                    LocalSubscriptionCode.is_used == False,  # noqa: E712
                )
            )).scalar() or 0
            available_qty = int(free_count) // cpp
        else:
            available_qty = int(sub.quantity or 0)

        if available_qty <= 0:
            await call.answer(" نفدت الكمية من هذا الاشتراك.", show_alert=True)
            return
    balance = await _get_user_balance(call.from_user.id)
    await state.update_data(
        sub_id=sub_id,
        sub_name=str(sub.name),
        sub_price=str(sub.price),
        sub_delivery=sub.delivery_type or "codes",
        sub_max_qty=available_qty,
    )
    await state.set_state(LocalBuy.choosing_quantity)
    text = NL.join([
        f" <b>{sub.name}</b>",
        "",
        f" السعر للوحدة: <b>{sub.price}$</b>",
        f" المتوفر: <b>{available_qty}</b>",
        f" رصيدك: <b>{_fmt(balance)}</b>",
        "",
        ("<b>Choose the required quantity:</b>" if get_current_locale() == "en" else "<b>اختر الكمية المطلوبة:</b>"),
    ])
    await call.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=_quantity_keyboard(sub_id, available_qty),
    )


@router.callback_query(F.data.startswith("lb_qty:"), LocalBuy.choosing_quantity)
async def quantity_selected(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)
    try:
        _, sub_id_s, qty_s = call.data.split(":")
        sub_id = int(sub_id_s)
        qty = int(qty_s)
    except (ValueError, AttributeError):
        await call.answer("بيانات غير صالحة.", show_alert=True)
        return
    data = await state.get_data()
    if data.get("sub_id") != sub_id:
        await call.answer("انتهت الجلسة. أعد المحاولة.", show_alert=True)
        return
    max_qty = int(data.get("sub_max_qty", 0))
    if qty < 1 or qty > max_qty:
        await call.answer("الكمية غير صالحة.", show_alert=True)
        return
    unit_price = Decimal(str(data.get("sub_price", "0")))
    total = (unit_price * qty).quantize(Decimal("0.01"))
    await state.update_data(qty=qty, total_price=str(total))
    balance = await _get_user_balance(call.from_user.id)
    async with Database().session() as session:
        result = await session.execute(
            select(PaymentMethod).where(PaymentMethod.is_active == True).order_by(PaymentMethod.id)
        )
        methods = result.scalars().all()
        methods = sorted(methods, key=payment_method_order_key)
        await apply_structured_accounts(session, methods)
    await state.set_state(LocalBuy.choosing_payment)
    sub_name = data.get("sub_name", "")
    insufficient = balance < total
    warning = (NL + (" <b>Your balance is insufficient - choose another payment method.</b>" if get_current_locale() == "en" else " <b>رصيدك غير كافٍ  اختر طريقة دفع أخرى.</b>")) if insufficient else ""
    text = NL.join([
        (" <b>Choose payment method</b>" if get_current_locale() == "en" else " <b>اختر طريقة الدفع</b>"),
        "",
        (f" Product: <b>{sub_name}</b>" if get_current_locale() == "en" else f" المنتج: <b>{sub_name}</b>"),
        (f" Quantity: <b>{qty}</b>" if get_current_locale() == "en" else f" الكمية: <b>{qty}</b>"),
        (f" Total: <b>{_fmt(total)}</b>" if get_current_locale() == "en" else f" الإجمالي: <b>{_fmt(total)}</b>"),
        (f" Your balance: <b>{_fmt(balance)}</b>" if get_current_locale() == "en" else f" رصيدك: <b>{_fmt(balance)}</b>") + warning,
        "",
        ("<b>Available methods:</b>" if get_current_locale() == "en" else "<b>الطرق المتاحة:</b>"),
    ])
    await call.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=_payment_keyboard(sub_id, qty, total, balance, methods),
    )


@router.callback_query(F.data == "lb_insufficient_balance", LocalBuy.choosing_payment)
async def insufficient_balance_handler(call: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    total = Decimal(str(data.get("total_price", "0"))).quantize(Decimal("0.01"))
    balance = await _get_user_balance(call.from_user.id)
    await call.answer(
        f" رصيدك {_fmt(balance)} أقل من المطلوب {_fmt(total)}.",
        show_alert=True,
    )


async def _notify_admins_local_balance(call, order_id, sub_name, qty, total, user_id, delivery_type, invite_field):
    """Notify admins about a balance-paid local invite/manual order.

    Payment is already deducted; admin must activate/deliver. Invite
    orders wait for customer data first; manual/text get the
    instructions button (same callback as the site path).
    """
    try:
        _au = call.from_user
        _aname = html.escape(_au.username or _au.full_name or str(user_id)) if _au else str(user_id)
        _wait = ""
        if delivery_type == "invite" and invite_field not in ("none", "text"):
            _wait = NL + " <b>بانتظار بيانات العميل</b> — ستصلك فور إرسالها."
        _atext = NL.join([
            " <b>طلب شراء جديد</b>",
            "",
            f" الطلب: <code>#{order_id}</code>",
            f" المستخدم: <a href=\"tg://user?id={user_id}\">{_aname}</a>",
            f" <code>{user_id}</code>",
            f" المنتج: <b>{html.escape(str(sub_name))}</b>",
            f" الكمية: <b>{qty}</b>",
            f" الإجمالي: <b>{_fmt(total)}</b>",
            " الدفع: <b>رصيد البوت</b>",
            "",
            " <b>فعّل الاشتراك للعميل.</b>" + _wait,
        ])
        _markup = None
        if delivery_type == "manual" or invite_field == "text":
            _markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=" إرسال التعليمات للعميل",
                    callback_data=f"admin_order_instr:{order_id}",
                    style="success",
                ),
            ]])
        for _aid in _get_admin_ids():
            try:
                await call.bot.send_message(_aid, _atext, parse_mode="HTML", reply_markup=_markup)
            except Exception as _e2:
                logger.warning("Failed to notify admin %s about balance order #%s: %s", _aid, order_id, _e2)
    except Exception as _e:
        logger.warning("Balance admin notify failed: %s", _e)

@router.callback_query(F.data.startswith("lb_pay_balance:"), LocalBuy.choosing_payment)
async def payment_balance_handler(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)
    try:
        _, sub_id_s, qty_s = call.data.split(":")
        sub_id = int(sub_id_s)
        qty = int(qty_s)
    except (ValueError, AttributeError):
        await call.answer("بيانات غير صالحة.", show_alert=True)
        return
    data = await state.get_data()
    if data.get("sub_id") != sub_id or data.get("qty") != qty:
        await call.answer("انتهت الجلسة. أعد المحاولة.", show_alert=True)
        return
    unit_price = Decimal(str(data.get("sub_price", "0")))
    total = (unit_price * qty).quantize(Decimal("0.01"))
    user_id = call.from_user.id
    try:
        async with Database().session() as session:
            user = (await session.execute(
                select(User).where(User.telegram_id == user_id).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                await call.answer("تعذّر العثور على حسابك.", show_alert=True)
                return
            user_balance = Decimal(str(user.balance or 0)).quantize(Decimal("0.01"))
            if user_balance < total:
                await call.answer(
                    f" رصيدك {_fmt(user_balance)} أقل من المطلوب {_fmt(total)}.",
                    show_alert=True,
                )
                return
            sub = (await session.execute(
                select(LocalSubscription).where(LocalSubscription.id == sub_id).with_for_update()
            )).scalar_one_or_none()
            if sub is None or not sub.is_active:
                await call.answer("هذا الاشتراك لم يعد متوفرًا.", show_alert=True)
                return
            codes_per_purchase = int(sub.codes_per_purchase or 1)
            if codes_per_purchase < 1:
                codes_per_purchase = 1

            delivery_type = (sub.delivery_type or "codes").lower()

            if delivery_type == "codes":
                required_codes = qty * codes_per_purchase
                free_count = (await session.execute(
                    select(func.count()).select_from(LocalSubscriptionCode).where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,  # noqa: E712
                    )
                )).scalar() or 0
                if int(free_count) < required_codes:
                    await call.answer(
                        f" الأكواد المتاحة لا تكفي (المطلوب {required_codes}).",
                        show_alert=True,
                    )
                    return
            else:
                if int(sub.quantity or 0) < qty:
                    await call.answer(" الكمية المطلوبة لم تعد متوفرة.", show_alert=True)
                    return
                required_codes = 0
            codes = []
            if required_codes > 0:
                result = await session.execute(
                    select(LocalSubscriptionCode)
                    .where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,
                    )
                    .options(noload(LocalSubscriptionCode.subscription))
                    .order_by(LocalSubscriptionCode.id)
                    .limit(required_codes)
                    .with_for_update()
                )
                codes = list(result.scalars().all())
                if len(codes) < required_codes:
                    await call.answer(
                        f" الأكواد المتاحة لا تكفي (المطلوب {required_codes}).",
                        show_alert=True,
                    )
                    return
            user.balance = (user_balance - total).quantize(Decimal("0.01"))
            if delivery_type != "codes":
                sub.quantity = int(sub.quantity or 0) - qty
            order = LocalSubscriptionOrder(
                user_id=user_id,
                subscription_id=sub_id,
                quantity=qty,
                unit_price=unit_price,
                total_price=total,
                payment_method_id=None,
                payment_type="balance",
                status="completed",
                decided_at=datetime.now(timezone.utc),
                awaiting_data=(delivery_type == "invite" and (sub.invite_field_type or "email").lower() not in ("none", "text")),
                awaiting_field_type=((sub.invite_field_type or "email").lower() if delivery_type == "invite" else None),
            )
            session.add(order)
            await session.flush()
            for code in codes:
                code.is_used = True
                code.used_by = user_id
                code.order_id = order.id
                code.used_at = datetime.now(timezone.utc)
            if codes:
                content = NL.join(f" {c.content}" for c in codes)
                order.delivered_content = content
            await session.commit()
            order_id = order.id
            codes_content = [c.content for c in codes]
            new_balance = user.balance
            sub_name = str(sub.name)
            sub_delivery = delivery_type
            sub_invite_field = (sub.invite_field_type or "email").lower()
            if codes_content:
                try:
                    await send_purchase_post(call.bot, sub_name, qty, _fmt(total), "رصيد البوت", user_id, order_id)
                except Exception as _e:
                    logger.warning("Failed to post purchase: %s", _e)
    except Exception as e:
        logger.exception("Balance purchase failed: %s", e)
        await call.answer(
            " حدث خطأ غير متوقع. لم يتم الخصم. حاول لاحقًا.",
            show_alert=True,
        )
        return
    await state.clear()
    lines = [
        " <b>تم إتمام الشراء بنجاح!</b>",
        "",
        f" المنتج: <b>{sub_name}</b>",
        f" الكمية: <b>{qty}</b>",
        f" الإجمالي: <b>{_fmt(total)}</b>",
        f" رقم الطلب: <code>#{order_id}</code>",
        f" رصيدك الجديد: <b>{_fmt(new_balance)}</b>",
        "",
    ]
    # ---- نحدد السلوك حسب نوع التسليم ----
    delivery_type_after = (sub_delivery or "codes").lower()

    # a) codes: تسليم فوري (كما هو)
    if codes_content:
        lines.append(" <b>الأكواد / المفاتيح الخاصة بك:</b>")
        lines.append("")
        for idx, c in enumerate(codes_content, 1):
            lines.append(f"<b>{idx}.</b>")
            for _line in str(c).splitlines():
                _line = _line.strip()
                if not _line:
                    continue
                if ": " in _line:
                    _label, _value = _line.split(": ", 1)
                    _value = _value.strip()
                    if _value:
                        lines.append(f"{html.escape(_label.strip(), quote=False)}: <code>{html.escape(_value, quote=False)}</code>")
                    else:
                        lines.append(f"<code>{html.escape(_line, quote=False)}</code>")
                else:
                    lines.append(f"<code>{html.escape(_line, quote=False)}</code>")
        lines.append("")
        lines.append(" <i>احتفظ بهذه الأكواد  لن تُعرض مرة أخرى.</i>")
        text = NL.join(lines)
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=("🔙 Back to shop" if get_current_locale() == "en" else "🔙 رجوع للمتجر"), callback_data="shop", style="primary")],
        ])
        try:
            await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except TelegramBadRequest:
            await call.message.answer(text, parse_mode="HTML", reply_markup=markup)
    else:
        # b) invite: نحن بحاجة لبيانات العميل
        # c) manual: نحن بحاجة لتواصل يدوي
        # نقرأ الاشتراك لمعرفة نوع الحقل
        invite_field = sub_invite_field

        if delivery_type_after == "invite" and invite_field not in ("none", "text"):
            # نطلب من العميل إرسال البريد + نضع awaiting_data في DB (fallback)
            try:
                async with Database().session() as _sess4:
                    _o4 = (await _sess4.execute(
                        select(LocalSubscriptionOrder)
                        .options(noload(LocalSubscriptionOrder.subscription))
                        .where(LocalSubscriptionOrder.id == order_id)
                    )).scalar_one_or_none()
                    if _o4 is not None:
                        _o4.awaiting_data = True
                        _o4.awaiting_field_type = invite_field
                        await _sess4.commit()
            except Exception as e:
                logger.warning("Failed to set awaiting_data: %s", e)

            field_titles = {
                "email": " البريد الإلكتروني",
                "phone": " رقم الجوال",
                "username": " اسم المستخدم",
                "telegram_id": " معرّف تيليجرام",
                "text": " النص المطلوب",
            }
            field_label = field_titles.get(invite_field, " البيانات المطلوبة")

            prompt_text = NL.join([
                " <b>تم إتمام الشراء بنجاح!</b>",
                "",
                f" المنتج: <b>{sub_name}</b>",
                f" الكمية: <b>{qty}</b>",
                f" الإجمالي: <b>{_fmt(total)}</b>",
                f" رقم الطلب: <code>#{order_id}</code>",
                "",
                f"{field_label}:",
                "<i>مثال: user@gmail.com</i>",
                "",
                " <i>جاري تفعيل اشتراكك من قبل المشرف  يرجى الانتظار.</i>",
            ])
            markup = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=("🔙 Back to shop" if get_current_locale() == "en" else "🔙 رجوع للمتجر"), callback_data="shop", style="primary")],
            ])
            try:
                await call.message.edit_text(prompt_text, parse_mode="HTML", reply_markup=markup)
            except TelegramBadRequest:
                await call.message.answer(prompt_text, parse_mode="HTML", reply_markup=markup)

            # FSM للمشتري لاستقبال البيانات (نفس مسار بايننس)
            try:
                await state.set_state(LocalBuy.waiting_customer_data)
                await state.update_data(
                    awaiting_order_id=order_id,
                    awaiting_field_type=invite_field,
                )
            except Exception as e:
                logger.warning("FSM not set for balance invite: %s", e)
            await _notify_admins_local_balance(call, order_id, sub_name, qty, total, user_id, delivery_type_after, invite_field)
        else:
            # manual
            manual_text = NL.join([
                " <b>تم إتمام الشراء بنجاح!</b>",
                "",
                f" المنتج: <b>{sub_name}</b>",
                f" الكمية: <b>{qty}</b>",
                f" الإجمالي: <b>{_fmt(total)}</b>",
                f" رقم الطلب: <code>#{order_id}</code>",
                "",
                " <i>جاري تفعيل اشتراكك من قبل المشرف  يرجى الانتظار.</i>",
            ])
            markup = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=("🔙 Back to shop" if get_current_locale() == "en" else "🔙 رجوع للمتجر"), callback_data="shop", style="primary")],
            ])
            try:
                await call.message.edit_text(manual_text, parse_mode="HTML", reply_markup=markup)
            except TelegramBadRequest:
                await call.message.answer(manual_text, parse_mode="HTML", reply_markup=markup)
            await _notify_admins_local_balance(call, order_id, sub_name, qty, total, user_id, delivery_type_after, invite_field)


@router.callback_query(F.data.startswith("lb_pay:"), LocalBuy.choosing_payment)
async def payment_method_handler(call: CallbackQuery, state: FSMContext) -> None:
    """User selected a payment method (not balance)."""
    await _safe_answer(call)

    # Format: lb_pay:{sub_id}:{qty}:{method_id}
    try:
        parts = call.data.split(":")
        if len(parts) != 4:
            raise ValueError("bad parts count")
        _, sub_id_s, qty_s, method_id_s = parts
        sub_id = int(sub_id_s)
        qty = int(qty_s)
        method_id = int(method_id_s)
    except (ValueError, AttributeError, IndexError):
        await call.answer("بيانات غير صالحة.", show_alert=True)
        return

    data = await state.get_data()
    if data.get("sub_id") != sub_id or data.get("qty") != qty:
        await call.answer("انتهت الجلسة. أعد المحاولة.", show_alert=True)
        return

    # Fetch payment method
    async with Database().session() as session:
        pm = await session.get(PaymentMethod, method_id)
        if pm is None or not pm.is_active:
            await call.answer("This payment method is no longer available." if get_current_locale() == "en" else "طريقة الدفع هذه لم تعد متاحة.", show_alert=True)
            return
        await apply_structured_accounts(session, [pm])

    _txid_kind = classify_txid_method(pm.name or "")
    if _txid_kind is None and pm.id == 1:
        _txid_kind = "binance_pay"
    is_verifiable = _txid_kind is not None

    await state.update_data(payment_method_id=pm.id, payment_method_name=pm.name)

    total = Decimal(str(data.get("total_price", "0"))).quantize(Decimal("0.01"))

    if is_verifiable:
        # الطريقة الآلية: التحقق من ايدي العملية (TxID) عبر API
        await state.set_state(LocalBuy.waiting_binance_code)
        _account_lines = account_info_display_lines(pm.name, pm.account_info)
        _hint = ("A Binance Pay ID is a long number." if _txid_kind == "binance_pay" else "A Tron TxID is 64 characters (digits and letters).") if get_current_locale() == "en" else ("ايدي عملية بينانس رقم طويل." if _txid_kind == "binance_pay" else "ايدي عملية ترون مكوّن من 64 حرفا ورقما.")
        text = NL.join([
            (f" <b>Pay via {_pm_display_name(pm)}</b>" if get_current_locale() == "en" else f" <b>الدفع عبر {_pm_display_name(pm)}</b>"),
            "",
            (f" Amount due: <b>{_fmt(total)}</b>" if get_current_locale() == "en" else f" المبلغ المطلوب: <b>{_fmt(total)}</b>"),
            "",
            (" <b>Account details:</b>" if get_current_locale() == "en" else " <b>بيانات الحساب:</b>"),
            *_account_lines,
            "",
            "",
            (" Transfer the amount to the account above." if get_current_locale() == "en" else " حوّل المبلغ إلى الحساب أعلاه."),
            (" Then send the <b>transaction ID (TxID)</b> here — copy it from your Binance app/wallet." if get_current_locale() == "en" else " ثم أرسل <b>ايدي العملية (TxID)</b> هنا — انسخه من تطبيق بينانس/محفظتك."),
            "",
            (f" <i>{_hint} Send the ID only, without any extra text.</i>" if get_current_locale() == "en" else f" <i>{_hint} أرسل الايدي فقط بدون أي نص إضافي.</i>"),
        ])
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=("❌ Cancel" if get_current_locale() == "en" else "❌ إلغاء"), callback_data=f"local_sub:{sub_id}", style="danger")],
        ])
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        return

    # الطريقة اليدوية (محافظ)
    await state.set_state(LocalBuy.waiting_wallet_proof)

    text = NL.join([
        (f" <b>Pay via {_pm_display_name(pm)}</b>" if get_current_locale() == "en" else f" <b>الدفع عبر {_pm_display_name(pm)}</b>"),
        "",
        (f" Amount due: <b>{_fmt(total)}</b>" if get_current_locale() == "en" else f" المبلغ المطلوب: <b>{_fmt(total)}</b>"),
        "",
        "الدفع بالريال اليمني عبر المحفظة كون المحافظ تحسب الدولار بسعر 530 ريال للدولار الواحد",
        "",
        (" <b>Account details:</b>" if get_current_locale() == "en" else " <b>بيانات الحساب:</b>"),
        *account_info_display_lines(pm.name, pm.account_info),
        "",
        "",
        (" Transfer the amount to the account above." if get_current_locale() == "en" else " حوّل المبلغ إلى الحساب أعلاه."),
        (" Then send a <b>photo of the transfer receipt</b> here." if get_current_locale() == "en" else " ثم أرسل <b>صورة سند الحوالة</b> هنا."),
        "",
        (" <i>The transfer will be verified by the administration.</i>" if get_current_locale() == "en" else " <i>سيتم التحقق من الحوالة بواسطة الإدارة.</i>"),
    ])
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("❌ Cancel" if get_current_locale() == "en" else "❌ إلغاء"), callback_data=f"local_sub:{sub_id}", style="danger")],
    ])
    await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)

@router.message(LocalBuy.waiting_binance_code, F.text)
async def binance_code_receive(message: Message, state: FSMContext) -> None:
    """Verify a Binance Pay / USDT TRC20 TxID and complete the local purchase."""
    raw = (message.text or "").strip()
    if raw.startswith("/"):
        return
    data = await state.get_data()
    sub_id = data.get("sub_id")
    qty = data.get("qty")
    total = data.get("total_price")
    pm_id = data.get("payment_method_id")
    pm_name = data.get("payment_method_name", "")
    if not sub_id or not qty or not total or not pm_id:
        await message.answer(" انتهت الجلسة. أعد العملية من البداية.")
        await state.clear()
        return
    qty = int(qty)
    sub_id = int(sub_id)
    pm_id = int(pm_id)
    kind = classify_txid_method(pm_name or "")
    if kind is None and pm_id == 1:
        kind = "binance_pay"
    if kind is None:
        await message.answer(" هذه الطريقة لا تدعم التحقق التلقائي. أرسل صورة السند.")
        return
    txid = normalize_binance_txid(raw) if kind == "binance_pay" else raw.strip()
    if not validate_txid_format(kind, txid):
        hint = ("A Binance Pay ID is a long number - copy it from the transfer details in the Binance app (Order ID)." if kind == "binance_pay" else "A Tron TxID is 64 characters (digits and letters a-f) - copy it from your wallet.") if get_current_locale() == "en" else ("ايدي عملية بينانس رقم طويل - انسخه من تفاصيل التحويل في تطبيق بينانس (معرف الطلب)." if kind == "binance_pay" else "رقم عملية ترون 64 حرفا (أرقام وحروف a-f) - انسخه من محفظتك.")
        await message.answer(
            f" رقم العملية غير صحيح. {hint}\n\nأرسل الايدي فقط بدون أي نص إضافي.",
            parse_mode="HTML",
        )
        return
    total_dec = Decimal(str(total)).quantize(Decimal("0.01"))
    unit_price = Decimal(str(data.get("sub_price", "0")))
    user_id = message.from_user.id
    try:
        async with Database().session() as session:
            await session.run_sync(
                lambda sync_session: VerifiedTransaction.__table__.create(sync_session.bind, checkfirst=True)
            )
            exists = (await session.execute(
                select(VerifiedTransaction.id).where(VerifiedTransaction.txid == txid)
            )).scalar_one_or_none()
            if exists is not None:
                await message.answer(" هذا الايدي مستخدم من قبل. تأكد من الرقم أو أرسل ايدي عملية جديدة.")
                return
    except Exception as e:
        logger.exception("TxID table check failed: %s", e)
        await message.answer(" حدث خطأ. حاول لاحقاً.")
        return
    try:
        if kind == "binance_pay":
            ok, received, reason = await verify_binance_pay_txid(txid, total_dec)
        else:
            ok, received, reason = await verify_tron_usdt_txid(txid, total_dec)
    except TxVerifyError as e:
        await message.answer(f" تعذر التحقق الآن: {e}\n\nحاول لاحقاً أو أرسل صورة السند للمشرف.")
        return
    if not ok:
        reasons = {
            "not_found": " لم نجد هذه العملية. تأكد من الرقم وأنه لنفس المبلغ.",
            "wrong_receiver": " هذه العملية لم تصل إلى حسابنا. تأكد من رقم الحساب.",
            "amount_low": " المبلغ المحوّل أقل من المطلوب.",
            "wrong_type": " هذه العملية ليست تحويلا مباشرا.",
            "tx_failed": " هذه العملية فاشلة على الشبكة.",
            "not_configured": " التحقق التلقائي غير مهيأ بعد. أرسل صورة السند وسيؤكدها المشرف.",
        }
        await message.answer(
            (reasons.get(reason) or " تعذر التحقق من العملية.")
            + "\n\nأرسل ايدي عملية أخرى أو صورة السند.",
            parse_mode="HTML",
        )
        return
    try:
        async with Database().session() as session:
            session.add(VerifiedTransaction(
                txid=txid, method=kind, user_id=user_id,
                amount_usd=Decimal(str(received)).quantize(Decimal("0.01")),
                used_for="local_buy",
            ))
            await session.commit()
    except IntegrityError:
        await message.answer(" هذا الايدي مستخدم من قبل. تأكد من الرقم أو أرسل ايدي عملية جديدة.")
        return
    except Exception as e:
        logger.exception("TxID record failed: %s", e)
        await message.answer(" حدث خطأ. حاول لاحقاً.")
        return
    payment_type = "binance" if kind == "binance_pay" else "crypto"
    try:
        async with Database().session() as session:
            user = (await session.execute(
                select(User).where(User.telegram_id == user_id).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                await message.answer("تعذّر العثور على حسابك.")
                await state.clear()
                return
            sub = (await session.execute(
                select(LocalSubscription).where(LocalSubscription.id == sub_id).with_for_update()
            )).scalar_one_or_none()
            if sub is None or not sub.is_active:
                await message.answer("هذا الاشتراك لم يعد متوفرًا.")
                await state.clear()
                return
            codes_per_purchase = int(sub.codes_per_purchase or 1)
            if codes_per_purchase < 1:
                codes_per_purchase = 1
            delivery_type = (sub.delivery_type or "codes").lower()
            required_codes = 0
            order_status = "completed"
            if delivery_type == "codes":
                required_codes = qty * codes_per_purchase
                free_count = (await session.execute(
                    select(func.count()).select_from(LocalSubscriptionCode).where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,
                    )
                )).scalar() or 0
                if int(free_count) < required_codes:
                    order_status = "pending"
            else:
                if int(sub.quantity or 0) < qty:
                    order_status = "pending"
            codes = []
            if order_status == "completed" and required_codes > 0:
                result = await session.execute(
                    select(LocalSubscriptionCode)
                    .where(
                        LocalSubscriptionCode.subscription_id == sub_id,
                        LocalSubscriptionCode.is_used == False,
                    )
                    .options(noload(LocalSubscriptionCode.subscription))
                    .order_by(LocalSubscriptionCode.id)
                    .limit(required_codes)
                    .with_for_update()
                )
                codes = list(result.scalars().all())
                if len(codes) < required_codes:
                    order_status = "pending"
                    codes = []
            if order_status == "completed" and delivery_type != "codes":
                sub.quantity = int(sub.quantity or 0) - qty
            order = LocalSubscriptionOrder(
                user_id=user_id, subscription_id=sub_id, quantity=qty,
                unit_price=unit_price, total_price=total_dec,
                payment_method_id=pm_id, payment_type=payment_type,
                payment_reference=txid, status=order_status,
                decided_at=datetime.now(timezone.utc),
            )
            session.add(order)
            await session.flush()
            for code in codes:
                code.is_used = True
                code.used_by = user_id
                code.order_id = order.id
                code.used_at = datetime.now(timezone.utc)
            if codes:
                content = NL.join(f" {c.content}" for c in codes)
                order.delivered_content = content
            await session.commit()
            order_id = order.id
            codes_content = [c.content for c in codes]
            sub_name = str(sub.name)
            if codes_content:
                try:
                    await send_purchase_post(message.bot, sub_name, qty, _fmt(total_dec), pm_name, user_id, order_id)
                except Exception as _e:
                    logger.warning("Failed to post purchase: %s", _e)
    except Exception as e:
        logger.exception("TxID purchase completion failed: %s", e)
        await message.answer(" تم التحقق من العملية، لكن حدث خطأ أثناء إتمام الشراء. تواصل مع المشرف (رقم العملية محفوظ).")
        await state.clear()
        return
    await state.clear()
    # ---- v46: notify admin about the auto-verified Binance purchase ----
    # Mirrors the Yemeni-wallet admin message (same summary fields) but
    # with the Binance TxID instead of a receipt photo, so the admin can
    # verify the transfer happened. Payment is already confirmed by the
    # Binance API, so this is a confirmation, not a review request.
    try:
        _admin_ids = _get_admin_ids()
        _au = message.from_user
        _aname = html.escape(_au.username or _au.full_name or str(user_id)) if _au else str(user_id)
        _atext = NL.join([
            " <b>طلب شراء جديد — بايننس (مؤكد تلقائياً)</b>",
            "",
            f" الطلب: <code>#{order_id}</code>",
            f" المستخدم: <a href=\"tg://user?id={user_id}\">{_aname}</a>",
            f" <code>{user_id}</code>",
            f" المنتج: <b>{html.escape(sub_name)}</b>",
            f" الكمية: <b>{qty}</b>",
            f" الإجمالي: <b>{_fmt(total_dec)}</b>",
            f" الدفع: <b>{html.escape(pm_name)}</b>",
            f" معرف العملية: <code>{txid}</code>",
            f" المبلغ المستلم: <b>{_fmt(received)}</b>",
            "",
        ])
        for _aid in _admin_ids:
            try:
                await message.bot.send_message(_aid, _atext, parse_mode="HTML")
            except Exception as _e2:
                logger.warning("Failed to notify admin %s about Binance order #%s: %s", _aid, order_id, _e2)
    except Exception as _e:
        logger.warning("Binance admin notify failed: %s", _e)
    if order_status == "pending":
        await message.answer(
            NL.join([
                " <b>تم التحقق من العملية بنجاح!</b>",
                "",
                f" المنتج: <b>{sub_name}</b>",
                f" الكمية: <b>{qty}</b>",
                f" الإجمالي: <b>{_fmt(total_dec)}</b>",
                f" رقم الطلب: <code>#{order_id}</code>",
                "",
                " <i>المنتج غير متوفر حاليا — تم تسجيل طلبك وسيتواصل معك المشرف.</i>",
            ]),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=("🔙 Back to shop" if get_current_locale() == "en" else "🔙 رجوع للمتجر"), callback_data="shop", style="primary")],
            ]),
        )
        return
    if codes_content:
        lines = [
            " <b>تم إتمام الشراء بنجاح!</b>",
            "",
            f" المنتج: <b>{sub_name}</b>",
            f" الكمية: <b>{qty}</b>",
            f" الإجمالي: <b>{_fmt(total_dec)}</b>",
            f" رقم الطلب: <code>#{order_id}</code>",
            "",
            " <b>الأكواد / المفاتيح الخاصة بك:</b>",
            "",
        ]
        for idx, c in enumerate(codes_content, 1):
            lines.append(f"<b>{idx}.</b>")
            for _line in str(c).splitlines():
                _line = _line.strip()
                if not _line:
                    continue
                if ": " in _line:
                    _label, _value = _line.split(": ", 1)
                    _value = _value.strip()
                    if _value:
                        lines.append(f"{html.escape(_label.strip(), quote=False)}: <code>{html.escape(_value, quote=False)}</code>")
                    else:
                        lines.append(f"<code>{html.escape(_line, quote=False)}</code>")
                else:
                    lines.append(f"<code>{html.escape(_line, quote=False)}</code>")
        lines.append("")
        lines.append(" <i>احتفظ بهذه الأكواد  لن تُعرض مرة أخرى.</i>")
        await message.answer(
            NL.join(lines), parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=("🔙 Back to shop" if get_current_locale() == "en" else "🔙 رجوع للمتجر"), callback_data="shop", style="primary")],
            ]),
        )
        return
    invite_field = "email"
    try:
        async with Database().session() as _sess3:
            _sub3 = (await _sess3.execute(
                select(LocalSubscription).where(LocalSubscription.id == sub_id)
            )).scalar_one_or_none()
            if _sub3 is not None:
                invite_field = (_sub3.invite_field_type or "email").lower()
    except Exception as e:
        logger.warning("Failed to reload sub in txid: %s", e)
    if delivery_type == "invite" and invite_field not in ("none", "text"):
        try:
            async with Database().session() as _sess4:
                _o4 = (await _sess4.execute(
                    select(LocalSubscriptionOrder)
                    .options(noload(LocalSubscriptionOrder.subscription))
                    .where(LocalSubscriptionOrder.id == order_id)
                )).scalar_one_or_none()
                if _o4 is not None:
                    _o4.awaiting_data = True
                    _o4.awaiting_field_type = invite_field
                    await _sess4.commit()
        except Exception as e:
            logger.warning("Failed to set awaiting_data: %s", e)
        # Put the buyer into the data-entry state so their reply with the
        # email is captured and the admin is notified (same as the
        # admin-approve path). Without this the state was cleared above
        # and the reply is lost.
        await state.set_state(LocalBuy.waiting_customer_data)
        await state.update_data(
            awaiting_order_id=order_id,
            awaiting_field_type=invite_field,
        )
        field_titles = {
            "email": " البريد الإلكتروني",
            "phone": " رقم الجوال",
            "username": " اسم المستخدم",
            "telegram_id": " معرّف تيليجرام",
            "text": " النص المطلوب",
        }
        field_label = field_titles.get(invite_field, " البيانات المطلوبة")
        prompt_text = NL.join([
            " <b>تم إتمام الشراء بنجاح!</b>",
            "",
            f" المنتج: <b>{sub_name}</b>",
            f" الكمية: <b>{qty}</b>",
            f" الإجمالي: <b>{_fmt(total_dec)}</b>",
            f" رقم الطلب: <code>#{order_id}</code>",
            "",
            f"يرجى إرسال {field_label}:",
            "<i>مثال: user@gmail.com</i>",
            "",
            " <i>جاري تفعيل اشتراكك من قبل المشرف  يرجى الانتظار.</i>",
        ])
        await message.answer(
            prompt_text, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=("🔙 Back to shop" if get_current_locale() == "en" else "🔙 رجوع للمتجر"), callback_data="shop", style="primary")],
            ]),
        )
    else:
        manual_text = NL.join([
            " <b>تم إتمام الشراء بنجاح!</b>",
            "",
            f" المنتج: <b>{sub_name}</b>",
            f" الكمية: <b>{qty}</b>",
            f" الإجمالي: <b>{_fmt(total_dec)}</b>",
            f" رقم الطلب: <code>#{order_id}</code>",
            "",
            " <i>جاري تفعيل اشتراكك من قبل المشرف  يرجى الانتظار.</i>",
        ])
        await message.answer(
            manual_text, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=("🔙 Back to shop" if get_current_locale() == "en" else "🔙 رجوع للمتجر"), callback_data="shop", style="primary")],
            ]),
        )

# ============================================================
#  Manual quantity input
# ============================================================

@router.callback_query(F.data.startswith("lb_qty_manual:"))
async def quantity_manual_start(call: CallbackQuery, state: FSMContext) -> None:
    """Ask user to type quantity."""
    await _safe_answer(call)

    try:
        sub_id = int(call.data.split(":")[1])
    except (IndexError, ValueError, AttributeError):
        await call.answer("بيانات غير صالحة.", show_alert=True)
        return

    data = await state.get_data()
    if data.get("sub_id") != sub_id:
        await call.answer("انتهت الجلسة. اعد المحاولة.", show_alert=True)
        return

    max_qty = int(data.get("sub_max_qty", 0))
    if max_qty <= 0:
        await call.answer("لا توجد كمية متاحة.", show_alert=True)
        return

    await state.update_data(manual_qty_sub_id=sub_id)
    await state.set_state(LocalBuy.waiting_manual_quantity)

    text = NL.join([
        " <b>إدخال كمية مخصصة</b>",
        "",
        f" الحد الأقصى المتاح: <b>{max_qty}</b>",
        "",
        " <b>أرسل الرقم المطلوب:</b>",
        "",
        f"<i>مثال: 7 (رقم بين 1 و {max_qty})</i>",
        "",
        (" To cancel: <code>/cancel</code>" if get_current_locale() == "en" else " للإلغاء: <code>/cancel</code>"),
    ])

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=("🔙 Back" if get_current_locale() == "en" else "🔙 رجوع"),
            callback_data=f"local_buy:{sub_id}",
            style="primary",
        )],
    ])

    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except TelegramBadRequest:
        await call.message.answer(text, parse_mode="HTML", reply_markup=markup)


@router.message(LocalBuy.waiting_manual_quantity, F.text)
async def quantity_manual_receive(message: Message, state: FSMContext) -> None:
    """Validate and process manual quantity."""
    raw = (message.text or "").strip()

    if raw == "/cancel":
        await state.clear()
        await message.answer("❌ Cancelled." if get_current_locale() == "en" else "تم الإلغاء.")
        return

    # Parse number
    try:
        qty = int(raw)
    except ValueError:
        await message.answer("الرجاء ادخال رقم صحيح (بلا حروف).")
        return

    data = await state.get_data()
    sub_id = data.get("manual_qty_sub_id") or data.get("sub_id")
    max_qty = int(data.get("sub_max_qty", 0))

    if not sub_id:
        await message.answer("انتهت الجلسة.")
        await state.clear()
        return

    if qty < 1:
        await message.answer("الكمية يجب ان تكون 1 على الاقل.")
        return

    if qty > max_qty:
        await message.answer(
            (f"The requested quantity is not available. Maximum: <b>{max_qty}</b>" if get_current_locale() == "en" else f"الكمية المطلوبة غير متوفرة. الحد الاقصى: <b>{max_qty}</b>"),
            parse_mode="HTML",
        )
        return

    # Valid  compute total
    unit_price = Decimal(str(data.get("sub_price", "0")))
    total = (unit_price * qty).quantize(Decimal("0.01"))

    await state.update_data(qty=qty, total_price=str(total))
    await state.set_state(LocalBuy.choosing_payment)

    # Fetch payment methods
    async with Database().session() as session:
        result = await session.execute(
            select(PaymentMethod)
            .where(PaymentMethod.is_active == True)  # noqa: E712
            .order_by(PaymentMethod.id)
        )
        methods = result.scalars().all()
        methods = sorted(methods, key=payment_method_order_key)
        await apply_structured_accounts(session, methods)

    balance = await _get_user_balance(message.from_user.id)
    sub_name = data.get("sub_name", "-")

    insufficient = balance < total
    warning = (NL + (" <b>Your balance is insufficient - choose another payment method.</b>" if get_current_locale() == "en" else " <b>رصيدك غير كافٍ - اختر طريقة دفع أخرى.</b>")) if insufficient else ""

    text = NL.join([
        (" <b>Choose payment method</b>" if get_current_locale() == "en" else " <b>اختر طريقة الدفع</b>"),
        "",
        (f" Product: <b>{sub_name}</b>" if get_current_locale() == "en" else f" المنتج: <b>{sub_name}</b>"),
        (f" Quantity: <b>{qty}</b>" if get_current_locale() == "en" else f" الكمية: <b>{qty}</b>"),
        (f" Total: <b>{_fmt(total)}</b>" if get_current_locale() == "en" else f" الإجمالي: <b>{_fmt(total)}</b>"),
        (f" Your balance: <b>{_fmt(balance)}</b>" if get_current_locale() == "en" else f" رصيدك: <b>{_fmt(balance)}</b>") + warning,
        "",
        ("<b>Available methods:</b>" if get_current_locale() == "en" else "<b>الطرق المتاحة:</b>"),
    ])

    try:
        await message.answer(
            text,
            parse_mode="HTML",
            reply_markup=_payment_keyboard(sub_id, qty, total, balance, methods),
        )
    except TelegramBadRequest:
        pass
