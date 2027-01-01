"""Supplier product purchase flow."""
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
from sqlalchemy.exc import IntegrityError

from bot.database.main import Database
from bot.database.models.main import (
    SupplierProduct, Supplier, PaymentMethod,
    SupplierOrder, User, VerifiedTransaction,
)
from bot.states import SupplierBuy
from bot.i18n import get_current_locale
from bot.misc.services.txid_verify import classify_txid_method, validate_txid_format, normalize_binance_txid, verify_binance_pay_txid, verify_tron_usdt_txid, copyable_account_value, account_info_rest_lines, payment_method_order_key, TxVerifyError, account_info_display_lines, apply_structured_accounts
from bot.misc import EnvKeys
from bot.database.methods.transactions import format_price_arabic_async


logger = logging.getLogger(__name__)
router = Router()
NL = chr(10)


def _is_botrise_autobuy(supplier_id, external_id) -> bool:
    """Auto-purchase: all Bot Rise sections + SMM-panel services
    from any supplier (v243, igcpanel-style API v2)."""
    ext = str(external_id or "")
    if ext.startswith(("smm-", "sms-")):
        # v314: activation numbers auto-buy from any supplier
        # (Bot Rise 8 and HeroSMS 9 alike), featured or not.
        return True
    return (
        int(supplier_id or 0) == 8
        and ext.split("-", 1)[0] in
        ("digital", "sms", "tg", "game", "store", "smm", "wa")
        and "-" in ext
    )


def _v243_buy_blocked(product, supplier) -> bool:
    """Blocked, or hidden-supplier product not in featured."""
    if product is None:
        return True
    try:
        from bot.misc.services.blocklist import product_is_blocked
        if product_is_blocked(product):
            return True
    except Exception:
        if getattr(product, "is_blocked", False):
            return True
    return bool(supplier is not None
                and getattr(supplier, "is_hidden", False)
                and not getattr(product, "show_in_local", False))


def _supplier_start_param(supplier_id, external_id):
    """Deep-link start param for the supplier bot button.

    Bot Rise (8) opens a service by its own numeric service id
    (verified live 2026-12-26: ?start=store-stars-100 answered
    "service not found, service id: store-stars-100"). Our external
    ids carry an invented section prefix, so strip it for the
    numeric sections (smm/digital/game). Other Bot Rise sections
    (sms/store/tg) have no known service id: plain bot link.
    """
    ext = str(external_id or "")
    if int(supplier_id or 0) == 8:
        for prefix in ("smm-", "digital-", "game-"):
            if ext.startswith(prefix) and ext[len(prefix):].isdigit():
                return ext[len(prefix):]
        return ""
    return ext


class _TargetBuy(StatesGroup):
    waiting_target = State()


def _target_kind(supplier_id, external_id):
    """Bot Rise sections that cannot be fulfilled without a target."""
    ext = str(external_id or "")
    if ext.startswith("smm-"):
        return "smm"
    if int(supplier_id or 0) != 8:
        return ""
    for prefix, kind in (("game-", "game"), ("store-", "store")):
        if ext.startswith(prefix):
            return kind
    return ""


def _clean_target(kind, raw):
    value = str(raw or "").strip()
    if not value or value == "/cancel":
        return ""
    if kind == "smm":
        # Accept any link-ish value with a dot (post/reel/page/profile).
        return value if "." in value and " " not in value else ""
    if kind == "store":
        value = value.replace("https://t.me/", "").replace("http://t.me/", "")
        value = value.replace("t.me/", "").lstrip("@").strip()
        return value if value and " " not in value else ""
    return value  # game: player id / required fields as typed


def _target_prompt(kind):
    en = get_current_locale() == "en"
    if kind == "smm":
        body = ("Send the link of the post, reel, page or account to boost:"
                if en else "رابط المنشور أو الصفحة المطلوب تنفيذ الخدمة عليها:\nمثال: https://www.facebook.com/share/p/xxxx — وتأكد أن المنشور عام")
    elif kind == "game":
        body = ("Send your player ID (and any required fields, one per line):"
                if en else "معرّف اللاعب داخل اللعبة (Player ID):\nمثال: 512345678 — تجده في ملفك داخل اللعبة")
    else:
        body = ("Send the Telegram username to receive it:"
                if en else "معرّف حساب تيليجرام الذي سيستلم الاشتراك:\nمثال: @username")
    cancel = "To cancel: /cancel" if en else "للإلغاء: /cancel"
    return NL.join(["<b>" + body + "</b>", "", cancel])


async def _payment_screen(state, user_id, data, qty, total):
    """Build payment-method screen; shared after quantity/target."""
    balance = await _get_user_balance(user_id)
    async with Database().session() as session:
        r = await session.execute(
            select(PaymentMethod).where(PaymentMethod.is_active == True).order_by(PaymentMethod.id)  # noqa: E712
        )
        methods = sorted(list(r.scalars().all()), key=payment_method_order_key)
        await apply_structured_accounts(session, methods)
    await state.set_state(SupplierBuy.choosing_payment)
    en = get_current_locale() == "en"
    product_name = data.get("sb_product_name", "-")
    product_id = data.get("sb_product_id")
    supplier_id = int(data.get("sb_supplier_id", 0))
    _botrise = int(supplier_id or 0) == 8
    warning = (NL + ("Your balance is insufficient - choose another payment method." if en else "رصيدك غير كاف - اختر طريقة دفع اخرى.")) if balance < total and not _botrise else ""
    _br_note = ""
    if _botrise:
        # v199: Bot Rise via balance only, min top-up 100 YER (friendly, no scare)
        try:
            from bot.database.methods.transactions import get_currency_rates as _gr, convert_from_usd as _cf
            _rates = await _gr()
            _need_yer = _cf(max(Decimal("0"), total - balance), "YER", _rates, ceiling=True)
            _min_top = max(Decimal("100"), _need_yer)
        except Exception:
            _min_top = Decimal("100")
        if balance < total:
            _br_note = NL + ("💙 Hello dear\nPurchases in this section are made from your store balance, and the minimum top-up is 100 YER.\nTop up your balance and buy right away - any leftover stays in your account for your next orders 🌹"
                             if en else "💙 أهلاً بك يا غالي\nالشراء في هذا القسم يكون عبر رصيدك في المتجر، وأقل مبلغ للشحن 100 ريال يمني.\nاشحن رصيدك واشترِ مباشرة، وأي مبلغ باقٍ يظل في حسابك لطلباتك القادمة 🌹")
    text = NL.join([
        ("<b>Choose payment method</b>" if en else "<b>اختر طريقة الدفع</b>"),
        "====================",
        (f"Product: <b>{product_name}</b>" if en else f"المنتج: <b>{product_name}</b>"),
        (f"Quantity: <b>{qty}</b>" if en else f"الكمية: <b>{qty}</b>"),
        *([f"رابط الهدف: <code>{html.escape(str(data.get('sb_target')))}</code>"] if data.get("sb_target") else []),
        (await format_price_arabic_async(total)).replace("السعر:", "الاجمالي:") if not en else f"Total: <b>{_fmt_cust(total)}</b>",
        (f"Your balance: <b>{_fmt(balance)}</b>" if en else f"رصيدك: <b>{_fmt(balance)}</b>") + warning + _br_note,
        "====================",
        ("<b>Available methods:</b>" if en else "<b>الطرق المتاحة:</b>"),
    ])
    return text, _payment_keyboard(product_id, qty, total, balance, methods, supplier_id)


async def _after_quantity(state, user_id, data, qty, total, send):
    """Ask target first when needed, else payment screen. send(text, markup)."""
    kind = _target_kind(data.get("sb_supplier_id"), data.get("sb_external_id"))
    if kind and not data.get("sb_target"):
        await state.set_state(_TargetBuy.waiting_target)
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=("🔙 Back" if get_current_locale() == "en" else "🔙 رجوع"),
                                 callback_data=f"sv_prod:{data.get('sb_supplier_id')}:{data.get('sb_product_id')}", style="primary"),
        ]])
        await send(_target_prompt(kind), markup)
        return
    text, markup = await _payment_screen(state, user_id, data, qty, total)
    await send(text, markup)


async def _safe_answer(call: CallbackQuery):
    try:
        await call.answer()
    except TelegramBadRequest:
        pass


def _fmt(value) -> str:
    try:
        from bot.database.methods.transactions import format_price_compact as _fpc
        return _fpc(value)
    except Exception:
        return f"{value}$"


async def _get_user_balance(user_id: int) -> Decimal:
    async with Database().session() as session:
        r = await session.execute(select(User.balance).where(User.telegram_id == user_id))
        row = r.first()
    if row is None:
        return Decimal("0.00")
    return Decimal(str(row[0] or 0))



# --- SMM per-1000 pricing (2026-12-26) -------------------------------
# Bot Rise boost services (external_id smm-*) store selling_price and
# cost_price PER 1000 units; quantity is the actual count
# (likes/views/followers), so total = price_per_1000 * qty / 1000.
# Mirrors shop.py _supplier_order_total (v77). Other sections unchanged.

def _is_smm_ext(external_id) -> bool:
    return str(external_id or "").startswith("smm-")


def _smm_limits(product):
    """(min_qty, max_qty) from raw_data.raw, fallback 10 / 10000000."""
    raw = getattr(product, "raw_data", None)
    seen = [raw]
    if isinstance(raw, dict):
        seen += [raw.get("raw"), raw.get("service"), raw.get("item")]
    lo = hi = None
    for src in seen:
        if not isinstance(src, dict):
            continue
        for key in ("min", "min_quantity", "minimum", "min_qty"):
            try:
                v = int(float(str(src.get(key)).strip()))
            except (TypeError, ValueError):
                continue
            if v > 0 and lo is None:
                lo = v
        for key in ("max", "max_quantity", "maximum", "max_qty"):
            try:
                v = int(float(str(src.get(key)).strip()))
            except (TypeError, ValueError):
                continue
            if v > 0 and hi is None:
                hi = v
    return (lo or 10), (hi or 10000000)


def _unit_price(product) -> Decimal:
    """Per-single-unit selling price (SMM: per-1000 price / 1000)."""
    price = Decimal(str(getattr(product, "selling_price", None) or 0))
    return price / Decimal(1000) if _is_smm_ext(
        getattr(product, "external_id", "")) else price


def _cost_unit(product) -> Decimal:
    cost = Decimal(str(getattr(product, "cost_price", None) or 0))
    return cost / Decimal(1000) if _is_smm_ext(
        getattr(product, "external_id", "")) else cost


def _order_total(unit_price: Decimal, qty: int, is_smm: bool) -> Decimal:
    """SMM keeps sub-cent precision ($0.63/1000 x 100 = $0.063000)."""
    quantum = Decimal("0.000001") if is_smm else Decimal("0.01")
    return (Decimal(str(unit_price)) * int(qty)).quantize(quantum)


def _fmt_money(value) -> str:
    """Display: cents normally, up to 4dp for sub-cent SMM totals."""
    d = Decimal(str(value))
    if d == d.quantize(Decimal("0.01")):
        return f"{d.quantize(Decimal('0.01'))}$"
    return f"{d.quantize(Decimal('0.0001')).normalize()}$"

def _fmt_cust(value) -> str:
    """Customer-facing compact 3-currency total."""
    try:
        from bot.database.methods.transactions import format_price_compact as _fpc
        return _fpc(value)
    except Exception:
        return f"{value}$"


def _get_admin_ids() -> list[int]:
    result: list[int] = []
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


# ============================================================
#  Quantity keyboard (smart presets)
# ============================================================

def _quantity_keyboard(product_id: int, max_qty: int, supplier_id: int = 0,
                       is_smm: bool = False, min_qty: int = 1) -> InlineKeyboardMarkup:
    """Smart quantity picker (presets + manual)."""
    rows: list[list[InlineKeyboardButton]] = []

    PRESETS = ([100, 500, 1000, 5000, 10000] if is_smm
               else [1, 2, 3, 5, 10, 25, 50, 100])
    avail = [n for n in PRESETS if min_qty <= n <= max_qty]

    current_row: list[InlineKeyboardButton] = []
    for n in avail:
        current_row.append(InlineKeyboardButton(
            text=str(n),
            callback_data=f"sb_qty:{product_id}:{n}",
            style="primary",
        ))
        if len(current_row) == 5:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)

    if not is_smm and max_qty > 100:
        rows.append([InlineKeyboardButton(
            text=(f" All quantity ({max_qty})" if get_current_locale() == "en" else f" كل الكمية ({max_qty})"),
            callback_data=f"sb_qty:{product_id}:{max_qty}",
            style="success",
        )])

    rows.append([InlineKeyboardButton(
        text=(" Enter custom number" if get_current_locale() == "en" else " ادخال رقم مخصص"),
        callback_data=f"sb_qty_manual:{product_id}",
        style="primary",
    )])
    rows.append([InlineKeyboardButton(
        text=("🔙 Back" if get_current_locale() == "en" else "🔙 رجوع"),
        callback_data=f"sv_prod:{supplier_id}:{product_id}",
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


def _payment_keyboard(product_id: int, qty: int, total: Decimal,
                      balance: Decimal, methods: list, supplier_id: int = 0) -> InlineKeyboardMarkup:
    """Payment method picker."""
    rows: list[list[InlineKeyboardButton]] = []

    if balance >= total:
        rows.append([InlineKeyboardButton(
            text=(" Bot balance (instant)" if get_current_locale() == "en" else " رصيد البوت (فوري)"),
            callback_data=f"sb_pay_balance:{product_id}:{qty}",
            style="success",
        )])
    else:
        rows.append([InlineKeyboardButton(
            text=(" Bot balance (insufficient)" if get_current_locale() == "en" else " رصيد البوت (غير كاف)"),
            callback_data="sb_insufficient",
            style="danger",
        )])

    if int(supplier_id or 0) == 8:
        if balance < total:
            rows.append([InlineKeyboardButton(
                text=("💙 Top up balance (from 100 YER)" if get_current_locale() == "en" else "💙 شحن الرصيد (من 100 ريال)"),
                callback_data="replenish_balance", style="primary")])
    for pm in ([] if int(supplier_id or 0) == 8 else methods):
        style = (pm.style or "primary").lower()
        if style not in {"success", "primary", "danger"}:
            style = "primary"
        rows.append([InlineKeyboardButton(
            text=_pm_display_name(pm),
            callback_data=f"sb_pay:{product_id}:{qty}:{pm.id}",
            style=style,
        )])

    rows.append([InlineKeyboardButton(
        text=("🔙 Back" if get_current_locale() == "en" else "🔙 رجوع"),
        callback_data=f"sv_prod:{supplier_id}:{product_id}",
        style="primary",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ============================================================
#  Step 1: Enter quantity
# ============================================================

@router.callback_query(F.data.startswith("sv_buy:"))
async def supplier_buy_start(call: CallbackQuery, state: FSMContext) -> None:
    """Enter quantity picker."""
    await _safe_answer(call)

    try:
        _, sid_s, pid_s = call.data.split(":")
        supplier_id = int(sid_s)
        product_id = int(pid_s)
    except (ValueError, AttributeError):
        return

    async with Database().session() as session:
        product = await session.get(SupplierProduct, product_id)
        if product is None or product.supplier_id != supplier_id:
            await call.answer("المنتج غير موجود.", show_alert=True)
            return
        _sup = await session.get(Supplier, supplier_id)
        if _v243_buy_blocked(product, _sup):
            await call.answer("المنتج غير موجود.", show_alert=True)
            return

        is_smm = _is_smm_ext(getattr(product, "external_id", ""))
        if is_smm:
            min_qty, max_qty = _smm_limits(product)
        else:
            min_qty = 1
            max_qty = int(product.stock or 0)
            if product.is_unlimited:
                max_qty = 999

        if max_qty <= 0:
            await call.answer("نفدت الكمية.", show_alert=True)
            return

        price = Decimal(str(product.selling_price or 0))
        unit_price = _unit_price(product)
        name = str(product.name or "منتج")

    await state.update_data(
        sb_supplier_id=supplier_id,
        sb_product_id=product_id,
        sb_product_name=name,
        sb_unit_price=str(unit_price),
        sb_max_qty=max_qty,
        sb_min_qty=min_qty,
        sb_is_smm=is_smm,
        sb_external_id=str(getattr(product, 'external_id', '') or ''),
        sb_target='',
    )
    await state.set_state(SupplierBuy.choosing_quantity)

    price_block = await format_price_arabic_async(price)
    if get_current_locale() == "en":
        price_block = price_block.replace("السعر:", "Price:").replace("ريال سعودي", "Saudi riyals").replace("ريال يمني", "Yemeni riyals")
    text = NL.join([
        f"<b>{name}</b>",
        "====================",
        price_block,
        ((f"Price per 1000, quantity = actual count ({min_qty}-{max_qty})"
          if get_current_locale() == "en" else
          f"السعر لكل 1000، والكمية هي العدد الفعلي (من {min_qty} إلى {max_qty})")
         if is_smm else
         (f"Available: <b>{max_qty}</b>" if get_current_locale() == "en" else f"المتوفر: <b>{max_qty}</b>")),
        "",
        ("<b>Choose the required quantity:</b>" if get_current_locale() == "en" else "<b>اختر الكمية المطلوبة:</b>"),
    ])

    try:
        await call.message.edit_text(text, parse_mode="HTML",
                                     reply_markup=_quantity_keyboard(product_id, max_qty, supplier_id, is_smm, min_qty))
    except TelegramBadRequest:
        await call.message.answer(text, parse_mode="HTML",
                                  reply_markup=_quantity_keyboard(product_id, max_qty, supplier_id, is_smm, min_qty))


@router.callback_query(F.data.startswith("sb_qty:"), SupplierBuy.choosing_quantity)
async def supplier_buy_qty_selected(call: CallbackQuery, state: FSMContext) -> None:
    """Process quantity selection."""
    await _safe_answer(call)

    try:
        _, pid_s, qty_s = call.data.split(":")
        product_id = int(pid_s)
        qty = int(qty_s)
    except (ValueError, AttributeError):
        return

    data = await state.get_data()
    if data.get("sb_product_id") != product_id:
        await call.answer("انتهت الجلسة.", show_alert=True)
        return

    max_qty = int(data.get("sb_max_qty", 0))
    min_qty = int(data.get("sb_min_qty", 1) or 1)
    supplier_id = int(data.get("sb_supplier_id", 0))
    if qty < min_qty or qty > max_qty:
        await call.answer(
            f"الكمية يجب أن تكون بين {min_qty} و {max_qty}.",
            show_alert=True)
        return

    unit_price = Decimal(str(data.get("sb_unit_price", "0")))
    total = _order_total(unit_price, qty, bool(data.get("sb_is_smm")))

    await state.update_data(sb_qty=qty, sb_total=str(total))
    data = await state.get_data()

    async def _send(text, markup):
        try:
            await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
        except TelegramBadRequest:
            await call.message.answer(text, parse_mode="HTML", reply_markup=markup)

    await _after_quantity(state, call.from_user.id, data, qty, total, _send)


@router.callback_query(F.data.startswith("sb_qty_manual:"))
async def supplier_buy_qty_manual(call: CallbackQuery, state: FSMContext) -> None:
    """Ask user to type custom quantity."""
    await _safe_answer(call)

    try:
        product_id = int(call.data.split(":")[1])
    except (ValueError, AttributeError):
        return

    data = await state.get_data()
    if data.get("sb_product_id") != product_id:
        await call.answer("انتهت الجلسة.", show_alert=True)
        return

    max_qty = int(data.get("sb_max_qty", 0))
    min_qty = int(data.get("sb_min_qty", 1) or 1)
    supplier_id = int(data.get("sb_supplier_id", 0))

    await state.set_state(SupplierBuy.waiting_manual_quantity)

    text = NL.join([
        ("<b>Enter custom quantity</b>" if get_current_locale() == "en" else "<b>ادخال كمية مخصصة</b>"),
        "====================",
        (f"Between <b>{min_qty}</b> and <b>{max_qty}</b>" if get_current_locale() == "en" else f"بين <b>{min_qty}</b> و <b>{max_qty}</b>"),
        "",
        ("Send the required number:" if get_current_locale() == "en" else "ارسل الرقم المطلوب:"),
        "",
        ("To cancel: /cancel" if get_current_locale() == "en" else "للالغاء: /cancel"),
    ])

    try:
        await call.message.edit_text(text, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=("🔙 Back" if get_current_locale() == "en" else "🔙 رجوع"), callback_data=f"sv_prod:{supplier_id}:{product_id}", style="primary"),
            ]]))
    except TelegramBadRequest:
        pass


@router.message(SupplierBuy.waiting_manual_quantity, F.text)
async def supplier_buy_qty_manual_receive(message: Message, state: FSMContext) -> None:
    """Process custom quantity."""
    raw = (message.text or "").strip()

    if raw == "/cancel":
        await state.clear()
        await message.answer("❌ Cancelled." if get_current_locale() == "en" else "تم الالغاء.")
        return

    try:
        qty = int(raw)
    except ValueError:
        await message.answer("الرجاء ادخال رقم صحيح.")
        return

    data = await state.get_data()
    product_id = data.get("sb_product_id")
    supplier_id = int(data.get("sb_supplier_id", 0))
    max_qty = int(data.get("sb_max_qty", 0))
    min_qty = int(data.get("sb_min_qty", 1) or 1)

    if not product_id:
        await state.clear()
        return

    if qty < min_qty or qty > max_qty:
        await message.answer(
            f"الكمية يجب أن تكون بين <b>{min_qty}</b> و <b>{max_qty}</b>.",
            parse_mode="HTML")
        return

    unit_price = Decimal(str(data.get("sb_unit_price", "0")))
    total = _order_total(unit_price, qty, bool(data.get("sb_is_smm")))

    await state.update_data(sb_qty=qty, sb_total=str(total))
    data = await state.get_data()

    async def _send(text, markup):
        await message.answer(text, parse_mode="HTML", reply_markup=markup)

    await _after_quantity(state, message.from_user.id, data, qty, total, _send)


@router.message(_TargetBuy.waiting_target, F.text)
async def supplier_buy_target_receive(message: Message, state: FSMContext) -> None:
    """Receive target link / player id / username, then payment screen."""
    raw = (message.text or "").strip()
    if raw == "/cancel":
        await state.clear()
        await message.answer("❌ Cancelled." if get_current_locale() == "en" else "تم الالغاء.")
        return
    data = await state.get_data()
    kind = _target_kind(data.get("sb_supplier_id"), data.get("sb_external_id"))
    target = _clean_target(kind, raw)
    if not target:
        await message.answer(
            "Please send a valid link." if get_current_locale() == "en"
            else "الرجاء إرسال رابط صحيح للمنشور أو الريلز أو الصفحة.")
        return
    await state.update_data(sb_target=target)
    data = await state.get_data()
    qty = int(data.get("sb_qty") or 0)
    total = Decimal(str(data.get("sb_total") or "0"))
    text, markup = await _payment_screen(state, message.from_user.id, data, qty, total)
    await message.answer(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data == "sb_insufficient")
async def supplier_buy_insufficient(call: CallbackQuery) -> None:
    await call.answer("Your balance is insufficient." if get_current_locale() == "en" else "رصيدك غير كاف.", show_alert=True)


# ============================================================
#  Step 3: Balance payment (instant)
# ============================================================

@router.callback_query(F.data.startswith("sb_pay_balance:"), SupplierBuy.choosing_payment)
async def supplier_buy_balance(call: CallbackQuery, state: FSMContext) -> None:
    """Pay instantly from user balance."""
    await _safe_answer(call)

    try:
        _, pid_s, qty_s = call.data.split(":")
        product_id = int(pid_s)
        qty = int(qty_s)
    except (ValueError, AttributeError):
        return

    data = await state.get_data()
    if data.get("sb_product_id") != product_id or data.get("sb_qty") != qty:
        await call.answer("انتهت الجلسة.", show_alert=True)
        return

    unit_price = Decimal(str(data.get("sb_unit_price", "0")))
    total = _order_total(unit_price, qty, bool(data.get("sb_is_smm")))
    user_id = call.from_user.id

    try:
        async with Database().session() as session:
            # Lock user
            user = (await session.execute(
                select(User).where(User.telegram_id == user_id).with_for_update()
            )).scalar_one_or_none()
            if user is None:
                await call.answer("الحساب غير موجود.", show_alert=True)
                return

            user_balance = Decimal(str(user.balance or 0))
            if user_balance < total:
                await call.answer(f"Your balance is insufficient." if get_current_locale() == "en" else f"رصيدك غير كاف.", show_alert=True)
                return

            # Lock product
            product = (await session.execute(
                select(SupplierProduct).where(SupplierProduct.id == product_id).with_for_update()
            )).scalar_one_or_none()
            if product is None:
                await call.answer("المنتج غير موجود.", show_alert=True)
                return
            _sup = await session.get(Supplier, product.supplier_id)
            if _v243_buy_blocked(product, _sup):
                await call.answer("المنتج غير موجود.", show_alert=True)
                return

            _smm = _is_smm_ext(getattr(product, "external_id", ""))
            if not _smm and not product.is_unlimited and int(product.stock or 0) < qty:
                await call.answer("الكمية لم تعد متوفرة.", show_alert=True)
                return

            _own_ready = None
            if str(product.external_id or "").startswith("own-ready-"):
                from sqlalchemy import text as _text
                _cc = str(product.external_id).rsplit("-", 1)[-1]
                _codes = {"id": "+62", "us": "+1", "eg": "+20", "ye": "+967", "sa": "+966", "gb": "+44", "de": "+49", "fr": "+33", "in": "+91", "pk": "+92", "bd": "+880", "ng": "+234", "ke": "+254", "ma": "+212", "dz": "+213", "tn": "+216", "iq": "+964", "sy": "+963", "jo": "+962", "ae": "+971", "qa": "+974", "kw": "+965", "om": "+968", "bh": "+973", "tr": "+90", "ru": "+7", "ua": "+380", "vn": "+84", "ph": "+63", "th": "+66", "my": "+60", "sg": "+65", "br": "+55", "mx": "+52", "ar": "+54", "cl": "+56", "co": "+57", "za": "+27"}
                _prefix = _codes.get(_cc, "")
                _rows = (await session.execute(_text("SELECT id,phone,email FROM ready_accounts WHERE status='ready' ORDER BY id FOR UPDATE"))).all()
                for _r in _rows:
                    if _prefix and str(_r[1] or "").startswith(_prefix):
                        _own_ready = _r; break
                if _own_ready is None or qty != 1:
                    await call.answer("الكمية لم تعد متوفرة.", show_alert=True)
                    return
                await session.execute(_text("UPDATE ready_accounts SET status='reserved' WHERE id=:i"), {"i": _own_ready[0]})
            # Deduct balance (sub-cent kept for SMM totals)
            user.balance = user_balance - total

            # Deduct stock (SMM quantity is a service count, not stock)
            if not _smm and not product.is_unlimited:
                product.stock = max(0, int(product.stock or 0) - qty)

            # Create order
            order = SupplierOrder(
                supplier_id=product.supplier_id,
                user_id=user_id,
                product_id=product_id,
                quantity=qty,
                cost_price=product.cost_price,
                selling_price=unit_price,
                profit=(unit_price - _cost_unit(product)) * qty,
                status="processing" if _own_ready else "pending",
                response_data={
                    **({"sms": {"state": "waiting", "phone": _own_ready[1], "email": _own_ready[2], "ready_account_id": _own_ready[0], "own_ready": True, "service": "whatsapp", "bought_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()}} if _own_ready else {}),
                    "payment_method": "balance",
                    "target_url": data.get("sb_target") or "",
                    "total_usd": str(total.quantize(Decimal("0.000001"))),
                    "unit_price_usd": str(unit_price.quantize(Decimal("0.000001"))),
                },
            )
            session.add(order)
            await session.commit()
            await session.refresh(order)

            order_id = order.id
            product_name = str(product.name)
            supplier_id = product.supplier_id
            product_external_id = str(getattr(product, "external_id", "") or "")
            product_in_local = bool(getattr(product, "show_in_local", False))
            own_phone = _own_ready[1] if _own_ready else ""
            new_balance = user.balance

    except Exception as e:
        logger.exception("Supplier balance purchase failed: %s", e)
        await call.answer("حدث خطا. لم يتم الخصم.", show_alert=True)
        return

    await state.clear()

    # Fetch supplier info for admin notification
    async with Database().session() as session:
        supplier = await session.get(Supplier, supplier_id)
        supplier_name = supplier.display_name or supplier.name if supplier else "-"
        supplier_internal_name = supplier.name if supplier else "-"
        supplier_icon = supplier.icon_emoji if supplier else ""
        supplier_url = supplier.api_url if supplier else ""

    # Notify admins
    bot: Bot = call.bot
    if product_in_local:
        supplier_note = "<b>ملاحظة: هذا المنتج منقول إلى الاشتراكات المميزة، لذلك لن يظهر في قسم الموردين في البوت. اشترِه من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"
    else:
        supplier_note = "<b>اشترِ المنتج من بوت المورد في تيليجرام كمستخدم عادي، ثم أرسل الاشتراك للعميل من هنا.</b>"
    if str(product_external_id or "").startswith("sms-"):
        supplier_note = "<b>رقم تفعيل: اضغط شراء من المورد الآن، فيصل الرقم للعميل مع زرّي جلب الكود والإلغاء تلقائياً.</b>"
    if str(product_external_id or "").startswith(("wa-ready-", "tg-")):
        supplier_note = "<b>رقم جاهز: اضغط شراء من المورد الآن، فيصل الرقم للعميل مباشرة مع التعليمات وزر جلب الكود، وزر الإلغاء عندك أنت فقط.</b>"
    if str(product_external_id or "").startswith("own-ready-"):
        supplier_note = "<b>حسابنا الجاهز: حُجز حساب ووصل الرقم وزر جلب الكود للعميل، لا شراء من مورد.</b>"
    admin_text = NL.join([
        f"{supplier_icon} <b>طلب شراء جديد من {supplier_name}</b>",
        "====================",
        f"رقم الطلب: <code>#{order_id}</code>",
        f"العميل: <code>{user_id}</code>",
        f"المنتج: <code>{product_name}</code>",
        f"المورد: <b>{supplier_name}</b>",
        f"اسم المورد الداخلي: <b>{supplier_internal_name}</b> (ID: {supplier_id})",
        f"المعرّف الخارجي: <code>{product_external_id or '-'}</code>",
        f"الكمية: <b>{qty}</b>",
        *([f"رابط الهدف: <code>{html.escape(str(data.get('sb_target')))}</code>"] if data.get("sb_target") else []),
        f"الاجمالي: <b>{_fmt_cust(total)}</b>",
        f"طريقة الدفع: <b>رصيد البوت</b>",
        "====================",
        supplier_note,
    ])

    SUPPLIER_TELEGRAM_BOTS = {1: "stackvault_bot", 2: "Pandora_Digital_bot", 6: "storeBatmanBot", 8: "YEMENONlNEBOT"}
    supplier_telegram_bot = SUPPLIER_TELEGRAM_BOTS.get(supplier_id, "")
    admin_kb_rows: list[list[InlineKeyboardButton]] = []
    if _is_botrise_autobuy(supplier_id, product_external_id):
        admin_kb_rows.append([InlineKeyboardButton(text=chr(0x1F6D2) + " شراء من المورد الآن", callback_data=f"sb_autobuy:{order_id}", style="primary")])
    if supplier_telegram_bot and not str(product_external_id or "").startswith(("sms-", "wa-ready-", "tg-")):
        admin_kb_rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=(f"https://t.me/{supplier_telegram_bot}?start={_supplier_start_param(supplier_id, product_external_id)}" if _supplier_start_param(supplier_id, product_external_id) else f"https://t.me/{supplier_telegram_bot}"), style="primary")])
    if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
        admin_kb_rows.append([
            InlineKeyboardButton(
                text=chr(0x1F4E4) + " إرسال الاشتراك للعميل",
                callback_data=f"sb_send_content:{order_id}",
                style="success",
            ),
        ])
    admin_kb_rows.append([
        InlineKeyboardButton(
            text=chr(0x274C) + " رفض الطلب",
            callback_data=f"sb_reject:{order_id}",
            style="danger",
        ),
    ])

    admin_markup = InlineKeyboardMarkup(inline_keyboard=admin_kb_rows)

    for admin_id in _get_admin_ids():
        try:
            await bot.send_message(admin_id, admin_text, parse_mode="HTML", reply_markup=admin_markup)
        except Exception as e:
            logger.warning("Failed to notify admin %s: %s", admin_id, e)

    if own_phone:
        try:
            await bot.send_message(user_id, NL.join([
                "✅ حسابك الجاهز محجوز لك",
                f"رقمك: <code>{own_phone}</code>",
                "أدخل الرقم في واتساب، وسيظهر طلب كود التحقق عبر البريد تلقائياً، ثم اضغط زر جلب الكود هنا.",
                "يمكنك إلغاء الشراء خلال دقيقتين إن لم تجلب الكود، وإن لم يصل كود خلال 20 دقيقة يعود مبلغك لرصيدك.",
            ]), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="📩 جلب الكود", callback_data=f"sb_sms_code:{order_id}", style="primary"),
                InlineKeyboardButton(text="❌ إلغاء الشراء", callback_data=f"sb_sms_cancel:{order_id}", style="danger"),
            ]]))
        except Exception:
            logger.exception("own ready customer message failed")
    # Notify user
    user_text = NL.join([
        "تم إتمام طلبك بنجاح!",
        "====================",
        f"المنتج: <b>{product_name}</b>",
        f"الكمية: <b>{qty}</b>",
        *([f"رابط الهدف: <code>{html.escape(str(data.get('sb_target')))}</code>"] if data.get("sb_target") else []),
        f"الاجمالي: <b>{_fmt_cust(total)}</b>",
        f"رقم الطلب: <code>#{order_id}</code>",
        f"رصيدك الجديد: <b>{_fmt(new_balance)}</b>",
        "====================",
        "سيتم ارسال تفاصيل المنتج اليك قريبا.",
    ])

    try:
        await call.message.edit_text(user_text, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=(chr(0x1F519) + " Back to store" if get_current_locale() == "en" else chr(0x1F519) + " رجوع للمتجر"), callback_data="shop", style="primary"),
            ]]))
    except TelegramBadRequest:
        await call.message.answer(user_text, parse_mode="HTML")


# ============================================================
#  Step 4: Wallet payment (pending + notify admin)
# ============================================================

@router.callback_query(F.data.startswith("sb_pay:"), SupplierBuy.choosing_payment)
async def supplier_buy_wallet(call: CallbackQuery, state: FSMContext) -> None:
    """Show wallet info + ask for receipt photo."""
    await _safe_answer(call)

    try:
        parts = call.data.split(":")
        product_id = int(parts[1])
        qty = int(parts[2])
        method_id = int(parts[3])
    except (ValueError, AttributeError, IndexError):
        return

    data = await state.get_data()
    if data.get("sb_product_id") != product_id or data.get("sb_qty") != qty:
        await call.answer("انتهت الجلسة.", show_alert=True)
        return

    async with Database().session() as session:
        pm = await session.get(PaymentMethod, method_id)
        if pm is None or not pm.is_active:
            await call.answer("Payment method not available." if get_current_locale() == "en" else "طريقة الدفع غير متاحة.", show_alert=True)
            return
        await apply_structured_accounts(session, [pm])

    unit_price = Decimal(str(data.get("sb_unit_price", "0")))
    total = _order_total(unit_price, qty, bool(data.get("sb_is_smm")))

    supplier_id = int(data.get("sb_supplier_id", 0))
    await state.update_data(sb_payment_method_id=pm.id, sb_payment_method_name=pm.name)
    await state.set_state(SupplierBuy.waiting_wallet_proof)
    _txid_kind = classify_txid_method(pm.name or "")
    _account_lines = account_info_display_lines(pm.name, pm.account_info)
    if _txid_kind:
        _steps = [
            ("1) Transfer the amount to the account above." if get_current_locale() == "en" else "1) حوّل المبلغ للحساب اعلاه."),
            ("2) Send the <b>transaction ID (TxID)</b> here — copy it from your Binance app/wallet." if get_current_locale() == "en" else "2) أرسل <b>ايدي العملية (TxID)</b> هنا — انسخه من تطبيق بينانس/محفظتك."),
            "",
            (" <i>Send the ID only, without any extra text. It will be verified automatically.</i>" if get_current_locale() == "en" else " <i>أرسل الايدي فقط بدون أي نص إضافي. سيتم التحقق تلقائيا.</i>"),
        ]
    else:
        _steps = [
            ("1) Transfer the amount to the account above." if get_current_locale() == "en" else "1) حوّل المبلغ للحساب اعلاه."),
            ("2) Send a <b>photo of the transfer receipt</b> here." if get_current_locale() == "en" else "2) ارسل <b>صورة سند الحوالة</b> هنا."),
            "",
            ("It will be verified by the administration." if get_current_locale() == "en" else "سيتم التحقق بواسطة الادارة."),
        ]

    _notice_lines = []
    text = NL.join([
        f"<b>{_pm_display_name(pm)}</b>",
        "====================",
        (f"Amount due: <b>{_fmt_cust(total)}</b>" if get_current_locale() == "en" else f"المبلغ المطلوب: <b>{_fmt_cust(total)}</b>"),
        "",
        *_notice_lines,
        ("<b>Account details:</b>" if get_current_locale() == "en" else "<b>بيانات الحساب:</b>"),
        *_account_lines,
        "",
        "====================",
        *_steps,
    ])

    try:
        await call.message.edit_text(text, parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=("❌ Cancel" if get_current_locale() == "en" else "❌ إلغاء"), callback_data=f"sv_prod:{supplier_id}:{product_id}", style="danger"),
            ]]))
    except TelegramBadRequest:
        pass

# ============================================================
#  Step 5: Wallet receipt photo handler (pending + notify admin)
# ============================================================

@router.message(SupplierBuy.waiting_wallet_proof, F.photo)
async def supplier_wallet_proof_handler(message: Message, state: FSMContext) -> None:
    """User sent a receipt photo -> create pending order and notify admins."""
    data = await state.get_data()
    supplier_id = data.get("sb_supplier_id")
    product_id = data.get("sb_product_id")
    qty = data.get("sb_qty")
    payment_method_id = data.get("sb_payment_method_id")
    payment_method_name = data.get("sb_payment_method_name") or "-"

    if not supplier_id or not product_id or not qty or not payment_method_id:
        await message.answer(" انتهت الجلسة. أعد العملية من البداية.")
        await state.clear()
        return

    file_id = message.photo[-1].file_id
    user_id = message.from_user.id

    try:
        async with Database().session() as session:
            product = await session.get(SupplierProduct, int(product_id))
            if product is None or int(product.supplier_id) != int(supplier_id):
                await message.answer(" بيانات غير صحيحة.")
                await state.clear()
                return
            supplier = await session.get(Supplier, int(supplier_id))
            if _v243_buy_blocked(product, supplier):
                await message.answer(" المنتج غير موجود.")
                await state.clear()
                return

            unit_price = _unit_price(product)
            total = _order_total(
                unit_price, int(qty),
                _is_smm_ext(getattr(product, "external_id", "")))

            order = SupplierOrder(
                supplier_id=int(supplier_id),
                user_id=user_id,
                product_id=int(product_id),
                quantity=int(qty),
                cost_price=product.cost_price,
                selling_price=unit_price,
                profit=(unit_price - _cost_unit(product)) * int(qty),
                status="pending",
                response_data={
                    "target_url": data.get("sb_target") or "",
                    "payment_method": "wallet",
                    "payment_method_id": int(payment_method_id),
                    "payment_method_name": str(payment_method_name),
                    "payment_proof_file_id": file_id,
                    "total": str(total),
                    "total_usd": str(total.quantize(Decimal("0.000001"))),
                    "unit_price_usd": str(unit_price.quantize(Decimal("0.000001"))),
                },
            )
            session.add(order)
            await session.commit()
            await session.refresh(order)

            order_id = order.id
            product_name = str(product.name)
            product_external_id = str(getattr(product, "external_id", "") or "")
            product_in_local = bool(getattr(product, "show_in_local", False))
            supplier_name = (supplier.display_name or supplier.name) if supplier else "-"
            supplier_internal_name = supplier.name if supplier else "-"
            supplier_icon = supplier.icon_emoji if supplier else ""
    except Exception as e:
        logger.exception("Failed to create supplier wallet order: %s", e)
        await message.answer(" حدث خطأ أثناء إنشاء الطلب. حاول لاحقا.")
        await state.clear()
        return

    # Notify admins (same buttons as the balance flow)
    if product_in_local:
        supplier_note = "<b>ملاحظة: هذا المنتج منقول الى الاشتراكات المميزة لذلك لن يظهر في قسم الموردين في البوت. اشتره من بوت المورد في تيليجرام كمستخدم عادي ثم ارسل الاشتراك للعميل من هنا.</b>"
    else:
        supplier_note = "<b>اشتر المنتج من بوت المورد في تيليجرام كمستخدم عادي ثم ارسل الاشتراك للعميل من هنا.</b>"
    if str(product_external_id or "").startswith("sms-"):
        supplier_note = "<b>رقم تفعيل: اضغط شراء من المورد الآن، فيصل الرقم للعميل مع زرّي جلب الكود والإلغاء تلقائياً.</b>"
    if str(product_external_id or "").startswith(("wa-ready-", "tg-")):
        supplier_note = "<b>رقم جاهز: اضغط شراء من المورد الآن، فيصل الرقم للعميل مباشرة مع التعليمات وزر جلب الكود، وزر الإلغاء عندك أنت فقط.</b>"
    admin_text = NL.join([
        f"{supplier_icon} <b>طلب شراء جديد من {supplier_name}</b>",
        "====================",
        f"رقم الطلب: <code>#{order_id}</code>",
        f"العميل: <code>{user_id}</code>",
        f"المنتج: <code>{product_name}</code>",
        f"المورد: <b>{supplier_name}</b>",
        f"اسم المورد الداخلي: <b>{supplier_internal_name}</b> (ID: {supplier_id})",
        f"المعرف الخارجي: <code>{product_external_id or '-'}</code>",
        f"الكمية: <b>{qty}</b>",
        *([f"رابط الهدف: <code>{html.escape(str(data.get('sb_target')))}</code>"] if data.get("sb_target") else []),
        f"الاجمالي: <b>{_fmt_cust(total)}</b>",
        f"طريقة الدفع: <b>{payment_method_name}</b> (تحويل يدوي - بانتظار مراجعة السند)",
        "====================",
        supplier_note,
    ])

    SUPPLIER_TELEGRAM_BOTS = {1: "stackvault_bot", 2: "Pandora_Digital_bot", 6: "storeBatmanBot", 8: "YEMENONlNEBOT"}
    supplier_telegram_bot = SUPPLIER_TELEGRAM_BOTS.get(int(supplier_id), "")
    if str(product_external_id or "").startswith(("sms-", "wa-ready-", "tg-")):
        supplier_telegram_bot = ""
    admin_kb_rows: list[list[InlineKeyboardButton]] = []
    if _is_botrise_autobuy(supplier_id, product_external_id):
        admin_kb_rows.append([InlineKeyboardButton(text=chr(0x1F6D2) + " شراء من المورد الآن", callback_data=f"sb_autobuy:{order_id}", style="primary")])
    if supplier_telegram_bot:
        admin_kb_rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=(f"https://t.me/{supplier_telegram_bot}?start={_supplier_start_param(supplier_id, product_external_id)}" if _supplier_start_param(supplier_id, product_external_id) else f"https://t.me/{supplier_telegram_bot}"), style="primary")])
    if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
        admin_kb_rows.append([
            InlineKeyboardButton(
                text=chr(0x1F4E4) + " إرسال الاشتراك للعميل",
                callback_data=f"sb_send_content:{order_id}",
                style="success",
            ),
        ])
    admin_kb_rows.append([
        InlineKeyboardButton(
            text=chr(0x274C) + " رفض الطلب",
            callback_data=f"sb_reject:{order_id}",
            style="danger",
        ),
    ])
    admin_markup = InlineKeyboardMarkup(inline_keyboard=admin_kb_rows)

    bot: Bot = message.bot
    for admin_id in _get_admin_ids():
        try:
            await bot.send_photo(
                chat_id=admin_id,
                photo=file_id,
                caption=admin_text,
                parse_mode="HTML",
                reply_markup=admin_markup,
            )
        except Exception as e:
            logger.warning("Failed to notify admin %s: %s", admin_id, e)

    # Confirm to user
    await message.answer(
        NL.join([
            (" <b>Your order has been sent successfully!</b>" if get_current_locale() == "en" else " <b>تم إرسال طلبك بنجاح!</b>"),
            "",
            (f" Product: <b>{product_name}</b>" if get_current_locale() == "en" else f" المنتج: <b>{product_name}</b>"),
            (f" Quantity: <b>{qty}</b>" if get_current_locale() == "en" else f" الكمية: <b>{qty}</b>"),
            (f" Total: <b>{_fmt_cust(total)}</b>" if get_current_locale() == "en" else f" الاجمالي: <b>{_fmt_cust(total)}</b>"),
            (f" Order number: <code>#{order_id}</code>" if get_current_locale() == "en" else f" رقم الطلب: <code>#{order_id}</code>"),
            "",
            (" <i>The transfer will be reviewed, then the product details will be sent to you soon.</i>" if get_current_locale() == "en" else " <i>سيتم مراجعة الحوالة ثم ارسال تفاصيل المنتج اليك قريبا.</i>"),
        ]),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(chr(0x1F519) + " Back to store" if get_current_locale() == "en" else chr(0x1F519) + " رجوع للمتجر"), callback_data="shop", style="primary")],
        ]),
    )
    await state.clear()


@router.message(SupplierBuy.waiting_wallet_proof, F.text)
async def supplier_txid_handler(message: Message, state: FSMContext) -> None:
    """Verify a Binance Pay / USDT TRC20 TxID and create the supplier order."""
    raw = (message.text or "").strip()
    if raw.startswith("/"):
        return
    data = await state.get_data()
    supplier_id = data.get("sb_supplier_id")
    product_id = data.get("sb_product_id")
    qty = data.get("sb_qty")
    payment_method_id = data.get("sb_payment_method_id")
    payment_method_name = data.get("sb_payment_method_name") or "-"
    if not supplier_id or not product_id or not qty or not payment_method_id:
        await message.answer(" انتهت الجلسة. أعد العملية من البداية.")
        await state.clear()
        return
    kind = classify_txid_method(payment_method_name or "")
    if kind is None:
        await message.answer(" الرجاء إرسال <b>صورة سند الحوالة</b> (وليس نصا).", parse_mode="HTML")
        return
    txid = normalize_binance_txid(raw) if kind == "binance_pay" else raw.strip()
    if not validate_txid_format(kind, txid):
        hint = ("A Binance Pay ID is a long number - copy it from the transfer details in the Binance app (Order ID)." if kind == "binance_pay" else "A Tron TxID is 64 characters (digits and letters a-f) - copy it from your wallet.") if get_current_locale() == "en" else ("ايدي عملية بينانس رقم طويل - انسخه من تفاصيل التحويل في تطبيق بينانس (معرف الطلب)." if kind == "binance_pay" else "رقم عملية ترون 64 حرفا (أرقام وحروف a-f) - انسخه من محفظتك.")
        await message.answer(
            f" رقم العملية غير صحيح. {hint}\n\nأرسل الايدي فقط بدون أي نص إضافي.",
            parse_mode="HTML",
        )
        return
    unit_price = Decimal(str(data.get("sb_unit_price", "0")))
    total = _order_total(unit_price, int(qty), bool(data.get("sb_is_smm")))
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
            ok, received, reason = await verify_binance_pay_txid(txid, total)
        else:
            ok, received, reason = await verify_tron_usdt_txid(txid, total)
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
                txid=txid, method=kind, user_id=message.from_user.id,
                amount_usd=Decimal(str(received)).quantize(Decimal("0.01")),
                used_for="supplier_buy",
            ))
            await session.commit()
    except IntegrityError:
        await message.answer(" هذا الايدي مستخدم من قبل. تأكد من الرقم أو أرسل ايدي عملية جديدة.")
        return
    except Exception as e:
        logger.exception("TxID record failed: %s", e)
        await message.answer(" حدث خطأ. حاول لاحقاً.")
        return
    user_id = message.from_user.id
    try:
        async with Database().session() as session:
            product = await session.get(SupplierProduct, int(product_id))
            if product is None or int(product.supplier_id) != int(supplier_id):
                await message.answer(" بيانات غير صحيحة.")
                await state.clear()
                return
            supplier = await session.get(Supplier, int(supplier_id))
            if _v243_buy_blocked(product, supplier):
                await message.answer(" المنتج غير موجود.")
                await state.clear()
                return
            unit_price = _unit_price(product)
            total = _order_total(
                unit_price, int(qty),
                _is_smm_ext(getattr(product, "external_id", "")))
            order = SupplierOrder(
                supplier_id=int(supplier_id),
                user_id=user_id,
                product_id=int(product_id),
                quantity=int(qty),
                cost_price=product.cost_price,
                selling_price=unit_price,
                profit=(unit_price - _cost_unit(product)) * int(qty),
                status="pending",
                response_data={
                    "target_url": data.get("sb_target") or "",
                    "payment_method": "txid",
                    "payment_method_id": int(payment_method_id),
                    "payment_method_name": str(payment_method_name),
                    "txid": txid,
                    "verified_amount": str(received),
                    "total": str(total),
                    "total_usd": str(total.quantize(Decimal("0.000001"))),
                    "unit_price_usd": str(unit_price.quantize(Decimal("0.000001"))),
                },
            )
            session.add(order)
            await session.commit()
            await session.refresh(order)
            order_id = order.id
            product_name = str(product.name)
            product_external_id = str(getattr(product, "external_id", "") or "")
            product_in_local = bool(getattr(product, "show_in_local", False))
            supplier_name = (supplier.display_name or supplier.name) if supplier else "-"
            supplier_internal_name = supplier.name if supplier else "-"
            supplier_icon = supplier.icon_emoji if supplier else ""
    except Exception as e:
        logger.exception("Failed to create supplier TxID order: %s", e)
        await message.answer(" تم التحقق من العملية، لكن حدث خطأ أثناء إنشاء الطلب. تواصل مع المشرف (رقم العملية محفوظ).")
        await state.clear()
        return
    if product_in_local:
        supplier_note = "<b>ملاحظة: هذا المنتج منقول الى الاشتراكات المميزة لذلك لن يظهر في قسم الموردين في البوت. اشتره من بوت المورد في تيليجرام كمستخدم عادي ثم ارسل الاشتراك للعميل من هنا.</b>"
    else:
        supplier_note = "<b>اشتر المنتج من بوت المورد في تيليجرام كمستخدم عادي ثم ارسل الاشتراك للعميل من هنا.</b>"
    if str(product_external_id or "").startswith("sms-"):
        supplier_note = "<b>رقم تفعيل: اضغط شراء من المورد الآن، فيصل الرقم للعميل مع زرّي جلب الكود والإلغاء تلقائياً.</b>"
    if str(product_external_id or "").startswith(("wa-ready-", "tg-")):
        supplier_note = "<b>رقم جاهز: اضغط شراء من المورد الآن، فيصل الرقم للعميل مباشرة مع التعليمات وزر جلب الكود، وزر الإلغاء عندك أنت فقط.</b>"
    admin_text = NL.join([
        f"{supplier_icon} <b>طلب شراء جديد من {supplier_name}</b>",
        "====================",
        f"رقم الطلب: <code>#{order_id}</code>",
        f"العميل: <code>{user_id}</code>",
        f"المنتج: <code>{product_name}</code>",
        f"المورد: <b>{supplier_name}</b>",
        f"اسم المورد الداخلي: <b>{supplier_internal_name}</b> (ID: {supplier_id})",
        f"المعرف الخارجي: <code>{product_external_id or '-'}</code>",
        f"الكمية: <b>{qty}</b>",
        f"الاجمالي: <b>{_fmt_cust(total)}</b>",
        f"طريقة الدفع: <b>{payment_method_name}</b> (تحقق تلقائي - TxID: <code>{txid}</code>)",
        "====================",
        supplier_note,
    ])
    SUPPLIER_TELEGRAM_BOTS = {1: "stackvault_bot", 2: "Pandora_Digital_bot", 6: "storeBatmanBot", 8: "YEMENONlNEBOT"}
    supplier_telegram_bot = SUPPLIER_TELEGRAM_BOTS.get(int(supplier_id), "")
    if str(product_external_id or "").startswith(("sms-", "wa-ready-", "tg-")):
        supplier_telegram_bot = ""
    admin_kb_rows: list[list[InlineKeyboardButton]] = []
    if _is_botrise_autobuy(supplier_id, product_external_id):
        admin_kb_rows.append([InlineKeyboardButton(text=chr(0x1F6D2) + " شراء من المورد الآن", callback_data=f"sb_autobuy:{order_id}", style="primary")])
    if supplier_telegram_bot:
        admin_kb_rows.append([InlineKeyboardButton(text=f"فتح بوت {supplier_internal_name} في تيليجرام", url=(f"https://t.me/{supplier_telegram_bot}?start={_supplier_start_param(supplier_id, product_external_id)}" if _supplier_start_param(supplier_id, product_external_id) else f"https://t.me/{supplier_telegram_bot}"), style="primary")])
    if not str(product_external_id or "").startswith(("smm-", "sms-", "wa-ready-", "tg-")):
        admin_kb_rows.append([
            InlineKeyboardButton(
                text=chr(0x1F4E4) + " إرسال الاشتراك للعميل",
                callback_data=f"sb_send_content:{order_id}",
                style="success",
            ),
        ])
    admin_kb_rows.append([
        InlineKeyboardButton(
            text=chr(0x274C) + " رفض الطلب",
            callback_data=f"sb_reject:{order_id}",
            style="danger",
        ),
    ])
    admin_markup = InlineKeyboardMarkup(inline_keyboard=admin_kb_rows)
    bot: Bot = message.bot
    for admin_id in _get_admin_ids():
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=admin_text,
                parse_mode="HTML",
                reply_markup=admin_markup,
            )
        except Exception as e:
            logger.warning("Failed to notify admin %s: %s", admin_id, e)
    await message.answer(
        NL.join([
            " <b>تم التحقق من العملية وإرسال طلبك بنجاح!</b>",
            "",
            (f" Product: <b>{product_name}</b>" if get_current_locale() == "en" else f" المنتج: <b>{product_name}</b>"),
            (f" Quantity: <b>{qty}</b>" if get_current_locale() == "en" else f" الكمية: <b>{qty}</b>"),
            (f" Total: <b>{_fmt_cust(total)}</b>" if get_current_locale() == "en" else f" الاجمالي: <b>{_fmt_cust(total)}</b>"),
            (f" Order number: <code>#{order_id}</code>" if get_current_locale() == "en" else f" رقم الطلب: <code>#{order_id}</code>"),
            "",
            " <i>تم تأكيد الدفع تلقائيا. سيتم ارسال تفاصيل المنتج اليك قريبا.</i>",
        ]),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(chr(0x1F519) + " Back to store" if get_current_locale() == "en" else chr(0x1F519) + " رجوع للمتجر"), callback_data="shop", style="primary")],
        ]),
    )
    await state.clear()

@router.message(SupplierBuy.waiting_wallet_proof)
async def supplier_wallet_proof_wrong_type(message: Message, state: FSMContext) -> None:
    """User sent text instead of photo."""
    await message.answer(" الرجاء إرسال <b>صورة سند الحوالة</b> (وليس نصا).", parse_mode="HTML")