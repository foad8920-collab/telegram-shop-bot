"""User purchases page  unified view across all sources."""
from __future__ import annotations

import logging
from decimal import Decimal

from aiogram import Router, F
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select, func as sa_func, desc

from bot.database.main import Database
from bot.i18n import get_current_locale
from bot.database.models.main import (
    BoughtGoods, SupplierOrder, SupplierProduct, Supplier,
    LocalSubscriptionOrder, LocalSubscription,
)


logger = logging.getLogger(__name__)
router = Router()
NL = chr(10)


async def _safe_answer(call: CallbackQuery):
    try:
        await call.answer()
    except TelegramBadRequest:
        pass


def _fmt(value) -> str:
    try:
        return f"{Decimal(str(value)).quantize(Decimal(chr(39) + chr(48) + chr(46) + chr(48) + chr(49) + chr(39)))}" + chr(36)
    except Exception:
        return f"{value}$"


def _price3(value) -> str:
    try:
        from bot.database.methods.transactions import format_price_compact as _fpc
        return _fpc(value)
    except Exception:
        return f"{value}$"


def _truncate(text: str, length: int = 40) -> str:
    text = str(text or "-")
    return text[:length] + ("..." if len(text) > length else "")


# ============================================================
#  Main purchases page
# ============================================================

@router.callback_query(F.data == "bought_items")
async def my_purchases_handler(call: CallbackQuery, state: FSMContext) -> None:
    """Show purchases menu."""
    await _safe_answer(call)

    user_id = call.from_user.id

    # Count each source
    async with Database().session() as session:
        r1 = await session.execute(
            select(sa_func.count()).select_from(BoughtGoods).where(BoughtGoods.buyer_id == user_id)
        )
        gen_count = int(r1.scalar() or 0)

        r2 = await session.execute(
            select(sa_func.count()).select_from(SupplierOrder).where(SupplierOrder.user_id == user_id)
        )
        sup_count = int(r2.scalar() or 0)

        r3 = await session.execute(
            select(sa_func.count()).select_from(LocalSubscriptionOrder).where(
                LocalSubscriptionOrder.user_id == user_id
            )
        )
        loc_count = int(r3.scalar() or 0)

    text = NL.join([
        ("<b>My purchases</b>" if get_current_locale() == "en" else "<b>مشترياتي</b>"),
        "====================",
        "",
        ("Choose a source:" if get_current_locale() == "en" else "اختر المصدر:"),
    ])

    rows: list[list[InlineKeyboardButton]] = []

    if sup_count > 0:
        rows.append([InlineKeyboardButton(
            text=(chr(0x1F4E6) + f" From suppliers ({sup_count})" if get_current_locale() == "en" else chr(0x1F4E6) + f" من الموردين ({sup_count})"),
            callback_data="my_purchases:suppliers:0",
            style="primary",
        )])

    if loc_count > 0:
        rows.append([InlineKeyboardButton(
            text=(chr(0x1F3C6) + f" From featured subscriptions ({loc_count})" if get_current_locale() == "en" else chr(0x1F3C6) + f" من الاشتراكات المميزة ({loc_count})"),
            callback_data="my_purchases:local:0",
            style="success",
        )])

    if gen_count > 0:
        rows.append([InlineKeyboardButton(
            text=(chr(0x1F6D2) + f" From general store ({gen_count})" if get_current_locale() == "en" else chr(0x1F6D2) + f" من المتجر العام ({gen_count})"),
            callback_data="my_purchases:general:0",
            style="primary",
        )])

    if sup_count == 0 and loc_count == 0 and gen_count == 0:
        text = NL.join([
            ("<b>My purchases</b>" if get_current_locale() == "en" else "<b>مشترياتي</b>"),
            "====================",
            "",
            ("No purchases yet." if get_current_locale() == "en" else "لا توجد مشتريات بعد."),
            "",
            ("Browse the store and start shopping." if get_current_locale() == "en" else "تصفح المتجر وابدأ الشراء."),
        ])

    rows.append([InlineKeyboardButton(text=(chr(0x1F519) + " Back" if get_current_locale() == "en" else chr(0x1F519) + " رجوع"), callback_data="profile", style="primary")])

    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except TelegramBadRequest:
        await call.message.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


# ============================================================
#  Suppliers list
# ============================================================

_PER_PAGE = 10


@router.callback_query(F.data.startswith("my_purchases:suppliers:"))
async def my_purchases_suppliers(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)

    try:
        page = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        page = 0

    user_id = call.from_user.id

    async with Database().session() as session:
        count_r = await session.execute(
            select(sa_func.count()).select_from(SupplierOrder).where(SupplierOrder.user_id == user_id)
        )
        total = int(count_r.scalar() or 0)

        r = await session.execute(
            select(SupplierOrder)
            .where(SupplierOrder.user_id == user_id)
            .order_by(desc(SupplierOrder.id))
            .offset(page * _PER_PAGE)
            .limit(_PER_PAGE)
        )
        orders = list(r.scalars().all())

        # Fetch products
        product_ids = [o.product_id for o in orders if o.product_id]
        products_map = {}
        suppliers_map = {}
        if product_ids:
            pr = await session.execute(
                select(SupplierProduct).where(SupplierProduct.id.in_(product_ids))
            )
            products_map = {p.id: p for p in pr.scalars().all()}

            supplier_ids = list({p.supplier_id for p in products_map.values()})
            if supplier_ids:
                sr = await session.execute(
                    select(Supplier).where(Supplier.id.in_(supplier_ids))
                )
                suppliers_map = {s.id: s for s in sr.scalars().all()}

    if total == 0:
        text = ("No purchases from suppliers." if get_current_locale() == "en" else "لا توجد مشتريات من الموردين.")
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(chr(0x1F519) + " Back" if get_current_locale() == "en" else chr(0x1F519) + " رجوع"), callback_data="bought_items", style="primary")],
        ])
        try:
            await call.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            pass
        return

    total_pages = max(1, (total + _PER_PAGE - 1) // _PER_PAGE)

    rows: list[list[InlineKeyboardButton]] = []
    for order in orders:
        status_icon = {
            "completed": chr(0x2705),
            "pending": chr(0x23F3),
            "processing": chr(0x1F504),
            "failed": chr(0x274C),
        }.get(order.status or "", chr(0x2753))

        style = {
            "completed": "success",
            "pending": "primary",
            "processing": "primary",
            "failed": "danger",
        }.get(order.status or "", "primary")

        prod = products_map.get(order.product_id)
        prod_name = _truncate(prod.name if prod else f"#{order.product_id}", 35)
        price = _fmt(order.selling_price) if order.selling_price else "-"

        rows.append([InlineKeyboardButton(
            text=f"{status_icon} {prod_name} - {price}",
            callback_data=f"my_order:supplier:{order.id}",
            style=style,
        )])

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text=(chr(0x25C0) + " Previous" if get_current_locale() == "en" else chr(0x25C0) + " السابق"), callback_data=f"my_purchases:suppliers:{page - 1}", style="primary"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop", style="primary"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(text=(chr(0x25B6) + " Next" if get_current_locale() == "en" else chr(0x25B6) + " التالي"), callback_data=f"my_purchases:suppliers:{page + 1}", style="primary"))
        rows.append(nav)

    rows.append([InlineKeyboardButton(text=(chr(0x1F519) + " Back" if get_current_locale() == "en" else chr(0x1F519) + " رجوع"), callback_data="bought_items", style="primary")])

    text = NL.join([
        ("<b>My supplier purchases</b>" if get_current_locale() == "en" else "<b>مشترياتي من الموردين</b>"),
        "====================",
        (f"Total: <b>{total}</b>" if get_current_locale() == "en" else f"الاجمالي: <b>{total}</b>"),
    ])

    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except TelegramBadRequest:
        pass


# ============================================================
#  Local subscriptions list
# ============================================================

@router.callback_query(F.data.startswith("my_purchases:local:"))
async def my_purchases_local(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)

    try:
        page = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        page = 0

    user_id = call.from_user.id

    async with Database().session() as session:
        count_r = await session.execute(
            select(sa_func.count()).select_from(LocalSubscriptionOrder).where(
                LocalSubscriptionOrder.user_id == user_id
            )
        )
        total = int(count_r.scalar() or 0)

        r = await session.execute(
            select(LocalSubscriptionOrder)
            .where(LocalSubscriptionOrder.user_id == user_id)
            .order_by(desc(LocalSubscriptionOrder.id))
            .offset(page * _PER_PAGE)
            .limit(_PER_PAGE)
        )
        orders = list(r.scalars().all())

        sub_ids = [o.subscription_id for o in orders if o.subscription_id]
        subs_map = {}
        if sub_ids:
            sr = await session.execute(
                select(LocalSubscription).where(LocalSubscription.id.in_(sub_ids))
            )
            subs_map = {s.id: s for s in sr.scalars().all()}

    if total == 0:
        text = ("No purchases from featured subscriptions." if get_current_locale() == "en" else "لا توجد مشتريات من الاشتراكات المميزة.")
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(chr(0x1F519) + " Back" if get_current_locale() == "en" else chr(0x1F519) + " رجوع"), callback_data="bought_items", style="primary")],
        ])
        try:
            await call.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            pass
        return

    total_pages = max(1, (total + _PER_PAGE - 1) // _PER_PAGE)

    rows: list[list[InlineKeyboardButton]] = []
    for order in orders:
        status_icon = {
            "completed": chr(0x2705),
            "pending": chr(0x23F3),
            "approved": chr(0x1F504),
            "rejected": chr(0x274C),
            "cancelled": chr(0x26D4),
        }.get(order.status or "", chr(0x2753))

        style = {
            "completed": "success",
            "pending": "primary",
            "approved": "primary",
            "rejected": "danger",
            "cancelled": "danger",
        }.get(order.status or "", "primary")

        sub = subs_map.get(order.subscription_id)
        sub_name = _truncate(sub.name if sub else f"#{order.subscription_id}", 35)
        price = _fmt(order.total_price) if order.total_price else "-"

        rows.append([InlineKeyboardButton(
            text=f"{status_icon} {sub_name} - {price}",
            callback_data=f"my_order:local:{order.id}",
            style=style,
        )])

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text=(chr(0x25C0) + " Previous" if get_current_locale() == "en" else chr(0x25C0) + " السابق"), callback_data=f"my_purchases:local:{page - 1}", style="primary"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop", style="primary"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(text=(chr(0x25B6) + " Next" if get_current_locale() == "en" else chr(0x25B6) + " التالي"), callback_data=f"my_purchases:local:{page + 1}", style="primary"))
        rows.append(nav)

    rows.append([InlineKeyboardButton(text=(chr(0x1F519) + " Back" if get_current_locale() == "en" else chr(0x1F519) + " رجوع"), callback_data="bought_items", style="primary")])

    text = NL.join([
        ("<b>My featured subscription purchases</b>" if get_current_locale() == "en" else "<b>مشترياتي من الاشتراكات المميزة</b>"),
        "====================",
        (f"Total: <b>{total}</b>" if get_current_locale() == "en" else f"الاجمالي: <b>{total}</b>"),
    ])

    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except TelegramBadRequest:
        pass


# ============================================================
#  General store list
# ============================================================

@router.callback_query(F.data.startswith("my_purchases:general:"))
async def my_purchases_general(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)

    try:
        page = int(call.data.split(":")[2])
    except (IndexError, ValueError):
        page = 0

    user_id = call.from_user.id

    async with Database().session() as session:
        count_r = await session.execute(
            select(sa_func.count()).select_from(BoughtGoods).where(BoughtGoods.buyer_id == user_id)
        )
        total = int(count_r.scalar() or 0)

        r = await session.execute(
            select(BoughtGoods)
            .where(BoughtGoods.buyer_id == user_id)
            .order_by(desc(BoughtGoods.id))
            .offset(page * _PER_PAGE)
            .limit(_PER_PAGE)
        )
        items = list(r.scalars().all())

    if total == 0:
        text = ("No purchases from the general store." if get_current_locale() == "en" else "لا توجد مشتريات من المتجر العام.")
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(chr(0x1F519) + " Back" if get_current_locale() == "en" else chr(0x1F519) + " رجوع"), callback_data="bought_items", style="primary")],
        ])
        try:
            await call.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            pass
        return

    total_pages = max(1, (total + _PER_PAGE - 1) // _PER_PAGE)

    rows: list[list[InlineKeyboardButton]] = []
    for item in items:
        name = _truncate(item.item_name, 35)
        price = _fmt(item.price) if item.price else "-"
        rows.append([InlineKeyboardButton(
            text=f"{chr(0x2705)} {name} - {price}",
            callback_data=f"my_order:general:{item.id}",
            style="success",
        )])

    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text=(chr(0x25C0) + " Previous" if get_current_locale() == "en" else chr(0x25C0) + " السابق"), callback_data=f"my_purchases:general:{page - 1}", style="primary"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop", style="primary"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(text=(chr(0x25B6) + " Next" if get_current_locale() == "en" else chr(0x25B6) + " التالي"), callback_data=f"my_purchases:general:{page + 1}", style="primary"))
        rows.append(nav)

    rows.append([InlineKeyboardButton(text=(chr(0x1F519) + " Back" if get_current_locale() == "en" else chr(0x1F519) + " رجوع"), callback_data="bought_items", style="primary")])

    text = NL.join([
        ("<b>My general store purchases</b>" if get_current_locale() == "en" else "<b>مشترياتي من المتجر العام</b>"),
        "====================",
        (f"Total: <b>{total}</b>" if get_current_locale() == "en" else f"الاجمالي: <b>{total}</b>"),
    ])

    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except TelegramBadRequest:
        pass


# ============================================================
#  Single order details
# ============================================================

@router.callback_query(F.data.startswith("my_order:"))
async def my_order_details(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)

    try:
        parts = call.data.split(":")
        source = parts[1]
        order_id = int(parts[2])
    except (IndexError, ValueError):
        await call.answer(("Invalid data." if get_current_locale() == "en" else "بيانات غير صالحة."), show_alert=True)
        return

    user_id = call.from_user.id

    if source == "supplier":
        text, back_cb = await _order_details_supplier(order_id, user_id)
    elif source == "local":
        text, back_cb = await _order_details_local(order_id, user_id)
    elif source == "general":
        text, back_cb = await _order_details_general(order_id, user_id)
    else:
        await call.answer(("Unknown source." if get_current_locale() == "en" else "مصدر غير معروف."), show_alert=True)
        return

    if text is None:
        await call.answer(("Order not found." if get_current_locale() == "en" else "الطلب غير موجود."), show_alert=True)
        return

    rows = []
    if source == "supplier" and await _is_smm_order(order_id, user_id):
        rows.append([InlineKeyboardButton(
            text="🔄 تحديث الحالة",
            callback_data=f"smm_refresh:{order_id}", style="success")])
    rows.append([InlineKeyboardButton(text=(chr(0x1F519) + " Back" if get_current_locale() == "en" else chr(0x1F519) + " رجوع"), callback_data=back_cb, style="primary")])
    markup = InlineKeyboardMarkup(inline_keyboard=rows)

    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except TelegramBadRequest:
        pass


async def _is_smm_order(order_id, user_id) -> bool:
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None or order.user_id != user_id or not order.external_order_id:
            return False
        prod = await session.get(SupplierProduct, order.product_id)
        return bool(prod and str(prod.external_id or "").startswith("smm-"))


def _smm_progress_lines(order, prod) -> list:
    if not (prod and str(prod.external_id or "").startswith("smm-")):
        return []
    from bot.misc.services.smm_progress import stored_progress
    prog = stored_progress(order)
    lines = ["", "<b>📊 متابعة التنفيذ</b>"]
    if not order.external_order_id:
        lines.append("طلبك قيد المراجعة، وستبدأ المتابعة بعد بدء التنفيذ.")
        return lines
    if not prog:
        lines.append("التنفيذ بدأ — اضغط «🔄 تحديث الحالة» لعرض التقدم.")
        return lines
    lines += [
        f"الحالة: <b>{prog.get('status_ar') or 'قيد التنفيذ'}</b>",
        f"تم: <b>{prog.get('done', 0)}</b> من <b>{prog.get('quantity', order.quantity)}</b>"
        f" ({prog.get('percent', 0)}٪)",
        f"المتبقي: <b>{prog.get('remains', 0)}</b>",
    ]
    if prog.get("status") == "partial":
        lines.append("اكتمل التنفيذ جزئياً عند المورد — تواصل مع الدعم إن احتجت مساعدة.")
    elif prog.get("status") == "cancelled":
        lines.append("أُلغي التنفيذ عند المورد — تواصل مع الدعم لمتابعة طلبك.")
    return lines


@router.callback_query(F.data.startswith("smm_refresh:"))
async def smm_refresh_handler(call: CallbackQuery, state: FSMContext) -> None:
    try:
        order_id = int(call.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await call.answer("بيانات غير صالحة.", show_alert=True)
        return
    if not await _is_smm_order(order_id, call.from_user.id):
        await call.answer("الطلب غير موجود.", show_alert=True)
        return
    from bot.misc.services.smm_progress import (
        edit_live_progress, refresh_smm_progress)
    _prog, error, limited = await refresh_smm_progress(
        order_id, bot=call.bot)
    if _prog and not limited:
        await edit_live_progress(call.bot, order_id)
    if limited:
        await call.answer("الحالة محدثة قبل قليل، انتظر دقيقة ثم حدّث.",
                          show_alert=True)
    elif error:
        await call.answer(error, show_alert=True)
    else:
        await call.answer("تم تحديث الحالة ✅")
    text, back_cb = await _order_details_supplier(order_id, call.from_user.id)
    if text is None:
        return
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 تحديث الحالة",
                              callback_data=f"smm_refresh:{order_id}",
                              style="success")],
        [InlineKeyboardButton(text=chr(0x1F519) + " رجوع",
                              callback_data=back_cb, style="primary")],
    ])
    try:
        await call.message.edit_text(text, parse_mode="HTML",
                                     reply_markup=markup)
    except TelegramBadRequest:
        pass


async def _order_details_supplier(order_id: int, user_id: int):
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None or order.user_id != user_id:
            return None, ""

        prod = await session.get(SupplierProduct, order.product_id)
        prod_name = prod.name if prod else f"#{order.product_id}"

    lines = [
        f"<b>{prod_name}</b>",
        "====================",
        (f"Price: <b>{_price3(order.selling_price)}</b>" if get_current_locale() == "en" else f"السعر: <b>{_price3(order.selling_price)}</b>"),
        (f"Quantity: <b>{order.quantity}</b>" if get_current_locale() == "en" else f"الكمية: <b>{order.quantity}</b>"),
        (f"Order: <code>#{order.id}</code>" if get_current_locale() == "en" else f"الطلب: <code>#{order.id}</code>"),
        "====================",
    ]

    lines += _smm_progress_lines(order, prod)
    if order.status == "completed":
        lines.append((f"{chr(0x2705)} <b>Delivered</b>" if get_current_locale() == "en" else f"{chr(0x2705)} <b>تم التسليم</b>"))
        content = None
        if isinstance(order.response_data, dict):
            content = order.response_data.get("content")
        if content:
            lines.append("")
            lines.append(("<b>Content:</b>" if get_current_locale() == "en" else "<b>المحتوى:</b>"))
            lines.append(f"<code>{content}</code>")
    elif order.status == "failed":
        lines.append((f"{chr(0x274C)} <b>Rejected</b>" if get_current_locale() == "en" else f"{chr(0x274C)} <b>مرفوض</b>"))
        if order.error_message:
            lines.append("")
            lines.append((f"<b>Reason:</b> {order.error_message}" if get_current_locale() == "en" else f"<b>السبب:</b> {order.error_message}"))
    else:
        lines.append((f"{chr(0x23F3)} <b>Processing...</b>" if get_current_locale() == "en" else f"{chr(0x23F3)} <b>جاري المعالجة...</b>"))

    return NL.join(lines), "my_purchases:suppliers:0"


async def _order_details_local(order_id: int, user_id: int):
    async with Database().session() as session:
        order = await session.get(LocalSubscriptionOrder, order_id)
        if order is None or order.user_id != user_id:
            return None, ""

        sub = await session.get(LocalSubscription, order.subscription_id)
        sub_name = sub.name if sub else f"#{order.subscription_id}"

    lines = [
        f"<b>{sub_name}</b>",
        "====================",
        (f"Price: <b>{_price3(order.total_price)}</b>" if get_current_locale() == "en" else f"السعر: <b>{_price3(order.total_price)}</b>"),
        (f"Quantity: <b>{order.quantity}</b>" if get_current_locale() == "en" else f"الكمية: <b>{order.quantity}</b>"),
        (f"Order: <code>#{order.id}</code>" if get_current_locale() == "en" else f"الطلب: <code>#{order.id}</code>"),
        "====================",
    ]

    if order.status == "completed":
        lines.append((f"{chr(0x2705)} <b>Delivered</b>" if get_current_locale() == "en" else f"{chr(0x2705)} <b>تم التسليم</b>"))
        if order.delivered_content:
            lines.append("")
            lines.append(("<b>Content:</b>" if get_current_locale() == "en" else "<b>المحتوى:</b>"))
            lines.append(f"<code>{order.delivered_content}</code>")
        elif order.admin_note:
            lines.append("")
            lines.append(("<b>Instructions:</b>" if get_current_locale() == "en" else "<b>التعليمات:</b>"))
            lines.append(order.admin_note)
    elif order.status in ("rejected", "cancelled"):
        lines.append((f"{chr(0x274C)} <b>Rejected</b>" if get_current_locale() == "en" else f"{chr(0x274C)} <b>مرفوض</b>"))
        if order.admin_note:
            lines.append("")
            lines.append((f"<b>Reason:</b> {order.admin_note}" if get_current_locale() == "en" else f"<b>السبب:</b> {order.admin_note}"))
    else:
        lines.append((f"{chr(0x23F3)} <b>Processing...</b>" if get_current_locale() == "en" else f"{chr(0x23F3)} <b>جاري المعالجة...</b>"))

    return NL.join(lines), "my_purchases:local:0"


async def _order_details_general(order_id: int, user_id: int):
    async with Database().session() as session:
        item = await session.get(BoughtGoods, order_id)
        if item is None or item.buyer_id != user_id:
            return None, ""

    lines = [
        f"<b>{item.item_name}</b>",
        "====================",
        (f"Price: <b>{_price3(item.price)}</b>" if get_current_locale() == "en" else f"السعر: <b>{_price3(item.price)}</b>"),
        (f"Order: <code>#{item.id}</code>" if get_current_locale() == "en" else f"الطلب: <code>#{item.id}</code>"),
        "====================",
        (f"{chr(0x2705)} <b>Delivered</b>" if get_current_locale() == "en" else f"{chr(0x2705)} <b>تم التسليم</b>"),
    ]

    if item.value:
        lines.append("")
        lines.append(("<b>Content:</b>" if get_current_locale() == "en" else "<b>المحتوى:</b>"))
        lines.append(f"<code>{item.value}</code>")

    return NL.join(lines), "my_purchases:general:0"


@router.callback_query(F.data == "noop")
async def noop_handler(call: CallbackQuery) -> None:
    await _safe_answer(call)

@router.callback_query(F.data.startswith("smm_live_refresh:"))
async def smm_live_refresh_handler(call: CallbackQuery) -> None:
    """«🔄 تحديث الآن» under the live progress message."""
    try:
        order_id = int(call.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await call.answer("بيانات غير صالحة.", show_alert=True)
        return
    if not await _is_smm_order(order_id, call.from_user.id):
        await call.answer("الطلب غير موجود.", show_alert=True)
        return
    from bot.misc.services.smm_progress import (
        LIVE_BUTTON_MIN_SECONDS, edit_live_progress, refresh_smm_progress,
        stored_progress)
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        before = stored_progress(order) if order else None
    prog, error, limited = await refresh_smm_progress(
        order_id, bot=call.bot, min_seconds=LIVE_BUTTON_MIN_SECONDS)
    if prog and not limited:
        await edit_live_progress(call.bot, order_id)
    if limited:
        await call.answer("حدّثنا قبل لحظات، انتظر ثواني ثم جرّب 🔄")
    elif error:
        await call.answer(error, show_alert=True)
    elif prog and prog.get("status") == "completed":
        await call.answer("✅ اكتمل طلبك كاملاً")
    elif prog and before and (prog.get("done"), prog.get("remains")) == \
            (before.get("done"), before.get("remains")):
        await call.answer("لا جديد بعد، التنفيذ جارٍ ⏳")
    else:
        await call.answer("تم التحديث ✅")

