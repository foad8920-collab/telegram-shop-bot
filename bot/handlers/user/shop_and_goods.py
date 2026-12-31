import logging

logger = logging.getLogger(__name__)

from bot.database.main import Database
from bot.database.models.main import Supplier, LocalSubscription
from bot.database.models.main import SupplierProduct
from sqlalchemy import select
from sqlalchemy.orm import selectinload

import asyncio
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import partial

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramBadRequest
from pydantic import ValidationError

from bot.database.methods import (
    get_bought_item_info, query_user_bought_items, get_item_info_cached,
    select_item_values_amount_cached, effective_price
)
from bot.database.methods.read import (
    get_item_avg_rating, has_purchased_item, validate_promo_for_item,
    get_user_review, invalidate_rating_cache, is_subscribed_to_stock,
    check_value_cached,
)
from bot.database.methods.pricing import apply_promo_discount
from bot.database.methods.create import create_review, subscribe_to_stock
from bot.database.methods.delete import unsubscribe_from_stock
from bot.database.methods.lazy_queries import query_item_reviews
from bot.database.methods.transactions import redeem_balance_promo, get_currency_rates, convert_price
from bot.database.methods.audit import log_audit_bg
from bot.database.models import Permission
from bot.keyboards import item_info, back, lazy_paginated_keyboard
from bot.keyboards.inline import (
    simple_buttons, rating_keyboard, shop_source_keyboard,
    pandora_products_keyboard, pandora_product_keyboard,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from bot.i18n import localize, esc, get_current_locale
from bot.misc import EnvKeys, LazyPaginator, ReviewRequest
from bot.misc.metrics import get_metrics
from bot.misc.services import StackVaultAPIError, StackVaultClient
from bot.misc.services.pandora import PandoraAPIError, PandoraClient, calculate_selling_price
from bot.misc.services.stackvault_pricing import prepare_catalog
from bot.states import ShopStates
from bot.states.review_state import ReviewFSM
from bot.states.promo_state import PromoFSM

router = Router()
NL = chr(10)

_STACKVAULT_CACHE_TTL = 60
_stackvault_cache = {"expires": 0.0, "products": []}

async def _get_stackvault_products(force: bool = False) -> list[dict]:
    now = time.monotonic()
    if not force and now < _stackvault_cache["expires"]:
        return list(_stackvault_cache["products"])
    try:
        async with StackVaultClient() as client:
            products = await client.get_products()
    except StackVaultAPIError:
        return []
    normalized = []
    for product in await prepare_catalog(products):
        item = dict(product)
        item["id"] = str(item.get("id")) if item.get("id") is not None else ""
        normalized.append(item)
    _stackvault_cache.update(expires=now + _STACKVAULT_CACHE_TTL, products=normalized)
    return list(normalized)

def _stackvault_available(product: dict) -> bool:
    try:
        return product.get("in_stock") is True and int(product.get("stock", 0)) > 0
    except (TypeError, ValueError):
        return False


async def _stackvault_search_query(query, offset=0, limit=10, count_only=False):
    products = await _get_stackvault_products()
    needle = str(query or "").casefold()
    products = [p for p in products if needle in str(p.get("name") or "").casefold()]
    if count_only:
        return len(products)
    return products[offset:offset + limit]


async def _local_search_query(query, offset=0, limit=10, count_only=False):
    return await _stackvault_search_query(query, offset, limit, count_only)


async def _local_categories_query(offset=0, limit=10, count_only=False):
    categories = list(dict.fromkeys(
        p.get("category") for p in await _get_stackvault_products()
        if p.get("category") is not None
    ))
    return len(categories) if count_only else categories[offset:offset + limit]


async def _local_category_items_query(category_name, offset=0, limit=10, count_only=False):
    products = [p for p in await _get_stackvault_products() if p.get("category") == category_name]
    return len(products) if count_only else products[offset:offset + limit]


_CATEGORY_EMOJIS = {
    "chatgpt": "🤖", "canva": "🎨", "apple": "🍎", "adobe": "🖌️",
    "microsoft": "🪟", "google": "🔎", "netflix": "🎬", "spotify": "🎵",
    "gaming": "🎮", "games": "🎮", "vpn": "🛡️",
}


def _pretty_category(name: str, count: int) -> str:
    clean = str(name or "").strip()
    emoji = _CATEGORY_EMOJIS.get(clean.casefold(), "")
    return f"« {clean.capitalize()} - {count} Plans ({count}) {emoji}".strip()




# ============================================================
#  Emoji Mapping (لتحويل أسماء الأيقونات إلى رموز)
# ============================================================
EMOJI_MAP: dict[str, str] = {
    # الأيقونات الشائعة من VenteBot/Mوردين
    "bolt": "⚡",
    "fire": "🔥",
    "star": "⭐",
    "robot": "🤖",
    "gem": "💎",
    "diamond": "💎",
    "rocket": "🚀",
    "crown": "👑",
    "shield": "🛡️",
    "heart": "❤️",
    "check": "✅",
    "gift": "🎁",
    "lock": "🔒",
    "key": "🔑",
    "globe": "🌍",
    "phone": "📱",
    "computer": "💻",
    "laptop": "💻",
    "gamepad": "🎮",
    "game": "🎮",
    "music": "🎵",
    "video": "🎬",
    "movie": "🎬",
    "camera": "📷",
    "book": "📚",
    "email": "📧",
    "mail": "📧",
    "cloud": "☁️",
    "sun": "☀️",
    "moon": "🌙",
    "sparkles": "✨",
    "zap": "⚡",
    "flash": "⚡",
    "warning": "⚠️",
    "info": "ℹ",
    "question": "❓",
    "exclamation": "❗",
    "cart": "🛒",
    "shopping": "🛒",
    "money": "💰",
    "dollar": "💵",
    "credit": "💳",
    "card": "💳",
    "trophy": "🏆",
    "medal": "🏅",
    "target": "🎯",
    "package": "📦",
    "box": "📦",
    "thumbsup": "👍",
    "like": "👍",
    "handshake": "🤝",
    "link": "🔗",
    "chart": "📊",
    "graph": "📊",
    "clock": "🕐",
    "time": "⏰",
    "calendar": "📅",
    "flag": "🚩",
    "pin": "📌",
}




def _shorten(text: str, max_len: int = 45) -> str:
    """اختصار ذكي للنص مع إضافة ... في النهاية."""
    text = str(text or "").strip()
    if len(text) <= max_len:
        return text
    return text[:max_len - 3].rstrip() + "..."



def _extract_emoji(product: dict) -> str:
    """استخراج الأيقونة (emoji) من بيانات المنتج.

    الأولويات:
    1. الحقل المباشر emoji (إذا كان رمزًا)
    2. من raw_data (JSONB من المورد)
    3. من raw (dict من GenericSupplierClient)
    4. الترجمة من EMOJI_MAP
    """
    # قائمة المصادر المحتملة
    sources = [
        product.get("emoji"),
        (product.get("raw") or {}).get("_bot_emoji") if isinstance(product.get("raw"), dict) else None,
        (product.get("raw") or {}).get("emoji") if isinstance(product.get("raw"), dict) else None,
        (product.get("raw_data") or {}).get("emoji") if isinstance(product.get("raw_data"), dict) else None,
    ]

    for emoji in sources:
        if not emoji:
            continue
        emoji_str = str(emoji).strip()
        if not emoji_str:
            continue

        # إذا كان رمزًا فعليًا (1-2 حرف), أعده كما هو
        if len(emoji_str) <= 2:
            return emoji_str + " "

        # إذا كان اسمًا (مثل "bolt"), ابحث في القاموس
        mapped = EMOJI_MAP.get(emoji_str.lower())
        if mapped:
            return mapped + " "

    return ""


async def _pretty_product(name: str) -> str:
    return f"{name.get('name') or 'StackVault'} | ${name.get('selling_price') or '?'} | {name.get('stock', 0)} 📦"


def _browsing_state_for(back_data: str):
    """The FSM state the item card's Back button needs, or None if it needs none."""
    if back_data.startswith('gp_'):
        return ShopStates.viewing_goods
    if back_data.startswith('sp_'):
        return ShopStates.viewing_search_results
    return None


def _page_arg(raw: str) -> int | None:
    """Parse a page number out of callback_data. None if it is not a valid page."""
    try:
        page = int(raw)
    except (TypeError, ValueError):
        return None
    return page if page >= 0 else None


# --- Shared helper: render item page ---

async def _render_item_page(target, state: FSMContext, item_name: str, back_data: str = None, user_id: int = None):
    """
    Render the item detail page with optional promo discount.
    `target` can be CallbackQuery or Message.
    """
    data = await state.get_data()
    if not back_data:
        back_data = data.get('item_back_data', 'gp_0')

    item_info_data = await get_item_info_cached(item_name)
    if not item_info_data:
        if isinstance(target, CallbackQuery):
            await target.answer(localize("shop.item.not_found"), show_alert=True)
        else:
            await target.answer(localize("shop.item.not_found"))
        return

    required_state = _browsing_state_for(back_data)
    if required_state is not None:
        await state.set_state(required_state)

    reviews_enabled = EnvKeys.REVIEWS_ENABLED == "1"

    is_stackvault = bool(
        item_info_data.get("stackvault_product_id")
        and item_info_data.get("stackvault_enabled")
    )
    if is_stackvault:
        reads = []
    else:
        reads = [select_item_values_amount_cached(item_name), check_value_cached(item_name)]
    if reviews_enabled:
        reads.append(get_item_avg_rating(item_name))
        reads.append(query_item_reviews(item_name, count_only=True))
        if user_id:
            reads.append(has_purchased_item(user_id, item_name))
    results = await asyncio.gather(*reads)

    if is_stackvault:
        quantity = item_info_data.get("supplier_stock")
        is_infinite = False
        result_offset = 0
    else:
        quantity, is_infinite = results[0], results[1]
        result_offset = 2
    avg_rating = results[result_offset] if reviews_enabled else None
    review_count_val = results[result_offset + 1] if reviews_enabled else 0
    purchased = results[result_offset + 2] if (reviews_enabled and user_id) else False

    quantity_line = (
        localize("shop.item.quantity_unlimited")
        if is_infinite
        else localize("shop.item.quantity_left", count=quantity)
    )

    if is_stackvault:
        try:
            out_of_stock = not item_info_data.get("supplier_in_stock") or int(quantity or 0) <= 0
        except (TypeError, ValueError):
            out_of_stock = not item_info_data.get("supplier_in_stock")
    else:
        out_of_stock = (not is_infinite) and quantity == 0
    subscribed = bool(
        out_of_stock and user_id and await is_subscribed_to_stock(user_id, item_name)
    )

    # Build price line. Sale price (if any) is the base; a promo stacks on top.
    if is_stackvault:
        stackvault_price = item_info_data.get("selling_price")
        sale_price = Decimal(str(stackvault_price)) if stackvault_price is not None else None
        on_sale, original_price = False, sale_price
    else:
        sale_price, on_sale, original_price = effective_price(item_info_data)
    price = sale_price

    applied_promo = data.get('applied_promo')
    discounted = None
    if applied_promo and user_id:
        valid, _err, promo = await validate_promo_for_item(applied_promo, item_name, user_id)
        if valid:
            discounted = apply_promo_discount(
                price, promo['discount_type'], promo['discount_value'], 1
            )
        else:
            applied_promo = None
            await state.update_data(applied_promo=None)

    if price is None:
        price_line = localize("shop.item.price", amount="?", currency=EnvKeys.PAY_CURRENCY)
    elif discounted is not None:
        price_line = localize(
            "shop.item.price_discounted",
            original=original_price, discounted=discounted,
            currency=EnvKeys.PAY_CURRENCY, code=esc(applied_promo),
        )
    elif on_sale:
        percent = (Decimal(str(item_info_data.get("sale_percent") or 0))).quantize(Decimal("1"))
        price_line = localize(
            "shop.item.price_sale",
            original=original_price, sale=sale_price,
            currency=EnvKeys.PAY_CURRENCY, percent=percent,
        )
    else:
        price_line = localize("shop.item.price", amount=price, currency=EnvKeys.PAY_CURRENCY)

    markup = item_info(
        back_data,
        avg_rating=avg_rating, review_count=review_count_val,
        has_purchased=purchased, applied_promo=applied_promo,
        reviews_enabled=reviews_enabled,
        out_of_stock=out_of_stock, subscribed=subscribed,
    )

    text_lines = [
        localize("shop.item.title", name=esc(item_name)),
        localize("shop.item.description", description=esc(item_info_data["description"])),
        price_line,
        quantity_line,
    ]
    if reviews_enabled and avg_rating is not None:
        text_lines.append(localize("review.avg_rating", rating=avg_rating, count=review_count_val))

    text = "\n".join(text_lines)

    try:
        if hasattr(target, 'message') and hasattr(target.message, 'edit_text'):
            await target.message.edit_text(text, reply_markup=markup)
        else:
            await target.answer(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            raise


# --- Shop / categories / items ---

async def _show_categories_page(call: CallbackQuery, state: FSMContext, page: int):
    paginator = LazyPaginator(_local_categories_query, per_page=10)
    categories = await paginator.get_page(page)
    markup = await lazy_paginated_keyboard(
        paginator=paginator,
        item_text=lambda category: _pretty_category(category, sum(
            1 for product in _stackvault_cache["products"] if product.get("category") == category
        )),
        item_callback=lambda category: f"cat:{categories.index(category)}:{page}",
        item_style="primary",
        page=page, back_cb="back_to_menu", nav_cb_prefix="categories-page_",
    )
    await call.message.edit_text(localize("shop.goods.choose"), reply_markup=markup)
    await state.update_data(category_page_items=categories, category_page_num=page)


async def _show_stackvault_page(call: CallbackQuery, state: FSMContext, page: int = 0):
    products = await _get_stackvault_products()
    page_products = products[page * 10:(page + 1) * 10]
    async def _query(offset=0, limit=10, count_only=False):
        if count_only:
            return len(products)
        return products[offset:offset + limit]
    markup = await lazy_paginated_keyboard(
        paginator=LazyPaginator(_query, per_page=10),
        item_text=lambda product: (

            f"{'' if _stackvault_available(product) else ''} "

            f"{_extract_emoji(product)}"

            f"{product.get('name') or 'StackVault'}"

            f"  ${product.get('selling_price') or '?'} ({product.get('stock', 0)})"

        ),
        item_callback=lambda product: f"svitm:{page_products.index(product)}:{page}",
        item_style=lambda product: "success" if int(product.get("stock", 0) or 0) > 0 else "danger",
        page=page, back_cb="shop", nav_cb_prefix="svpg_",
    )
    await call.message.edit_text("StackVault", reply_markup=markup)
    await state.update_data(stackvault_page_products=page_products, stackvault_page_num=page)
    await state.set_state(ShopStates.viewing_goods)

@router.callback_query(F.data.startswith("svcat:"))
async def stackvault_category_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await _show_stackvault_page(call, state)

@router.callback_query(F.data.startswith("svpg_"), ShopStates.viewing_goods)
async def stackvault_page_handler(call: CallbackQuery, state: FSMContext):
    page = _page_arg(call.data[5:])
    if page is None:
        await call.answer(localize("errors.pagination_invalid"), show_alert=True)
        return
    await call.answer()
    await _show_stackvault_page(call, state, page)

@router.callback_query(F.data.startswith("svitm:"))
async def stackvault_item_handler(call: CallbackQuery, state: FSMContext):
    try:
        _, index, page = call.data.split(":")
        index, page = int(index), int(page)
    except (ValueError, IndexError):
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return
    data = await state.get_data()
    products = data.get("stackvault_page_products", [])
    if data.get("stackvault_page_num") != page or not 0 <= index < len(products):
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return
    await call.answer()
    product = products[index]
    name = str(product.get("name") or "StackVault product")
    await state.update_data(csrf_item=name, stackvault_product_id=str(product.get("id", "")))
    status = "متاح" if _stackvault_available(product) else "غير متاح"
    await call.message.edit_text(
        f"{name}\n{product.get('description') or ''}\nالسعر: {product.get('selling_price') or '?'} {EnvKeys.PAY_CURRENCY}\nالمخزون: {product.get('stock', 0)}\nالتصنيف: {product.get('category')}\nالحالة: {status}",
        reply_markup=back(f"svcat:{page}"),
    )

@router.callback_query(F.data == "shop")
async def shop_callback_handler(call: CallbackQuery, state: FSMContext):
    """Show subscription source choices."""
    await call.answer()
    metrics = get_metrics()
    if metrics:
        metrics.track_conversion("purchase_funnel", "view_shop", call.from_user.id)
    async with Database().session() as session:
        # v243: hidden suppliers have no bot section either
        res = await session.execute(select(Supplier).filter_by(is_active=True, is_hidden=False).order_by(Supplier.sort_order, Supplier.id))
        suppliers = res.scalars().all()
    await call.message.edit_text("Choose subscription source:" if get_current_locale() == "en" else "اختر مصدر الاشتراك:", reply_markup=shop_source_keyboard(suppliers))


@router.callback_query(F.data == "shop_stackvault")
async def shop_stackvault_handler(call: CallbackQuery, state: FSMContext):
    """Enter the existing StackVault category flow."""
    await call.answer()
    await _show_categories_page(call, state, 0)
    await state.set_state(ShopStates.viewing_categories)


@router.callback_query(F.data == "shop_pandora")
async def shop_pandora_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    try:
        async with PandoraClient() as client:
            products = await client.get_products()
    except PandoraAPIError:
        await call.message.edit_text(
            "🟣 اشتراكات Pandora\n\nتعذر جلب المنتجات حاليًا.",
            reply_markup=back("shop"),
        )
        return
    await state.update_data(pandora_products=products)
    await _show_pandora_page(call, state, 0)
    await state.set_state(ShopStates.viewing_goods)


async def _show_pandora_page(call: CallbackQuery, state: FSMContext, page: int):
    products = (await state.get_data()).get("pandora_products", [])
    per_page = 10
    total_pages = max(1, (len(products) + per_page - 1) // per_page)
    if page < 0 or page >= total_pages:
        await call.answer("صفحة غير صالحة.", show_alert=True)
        return
    page_products = products[page * per_page:(page + 1) * per_page]
    await state.update_data(pandora_page_products=page_products, pandora_page_num=page)
    display_products = []
    for product in page_products:
        item = dict(product)
        name = str(item.get("name") or item.get("title") or "Pandora subscription")
        selling_price = calculate_selling_price(item.get("unit_price"))
        price_text = f"{selling_price:.2f} USD" if selling_price is not None else ("Unavailable" if get_current_locale() == "en" else "غير متاح")
        stock = item.get("available_stock")
        stock_text = str(stock) if stock is not None else ("Not specified" if get_current_locale() == "en" else "غير محدد")
        item["name"] = f"\u2066{name} • 💰 {price_text} • 📦 {stock_text}\u2069"
        display_products.append(item)
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    keyboard = InlineKeyboardBuilder()
    for index, product in enumerate(display_products):
        keyboard.row(InlineKeyboardButton(
            text=product["name"],
            callback_data=f"pditm:{index}:{page}",
            style=("success" if int(product.get("available_stock", 0) or 0) > 0 else "danger")
            if product.get("available_stock") is not None else None,
        ))
    if total_pages > 1:
        nav_buttons = []
        if page > 0:
            nav_buttons.append(InlineKeyboardButton(
                text="◀️", callback_data=f"pdpg_{page - 1}"
            ))
        nav_buttons.append(InlineKeyboardButton(
            text=f"{page + 1}/{total_pages}", callback_data="dummy_button"
        ))
        if page < total_pages - 1:
            nav_buttons.append(InlineKeyboardButton(
                text="▶️", callback_data=f"pdpg_{page + 1}"
            ))
        keyboard.row(*nav_buttons)
    keyboard.row(InlineKeyboardButton(text=localize("btn.back"), callback_data="shop"))
    markup = keyboard.as_markup()
    title = f"🟣 اشتراكات Pandora\n\nالمنتجات المتاحة: {len(products)}"
    await call.message.edit_text(title, reply_markup=markup)


@router.callback_query(F.data.startswith("pdpg_"), ShopStates.viewing_goods)
async def pandora_page_handler(call: CallbackQuery, state: FSMContext):
    page = _page_arg(call.data[5:])
    if page is None:
        await call.answer("صفحة غير صالحة.", show_alert=True)
        return
    await call.answer()
    await _show_pandora_page(call, state, page)


@router.callback_query(F.data.startswith("pditm:"), ShopStates.viewing_goods)
async def pandora_item_handler(call: CallbackQuery, state: FSMContext):
    try:
        _, index, page = call.data.split(":")
        index, page = int(index), int(page)
    except (ValueError, IndexError):
        await call.answer("المنتج غير موجود.", show_alert=True)
        return
    data = await state.get_data()
    products = data.get("pandora_page_products", [])
    if data.get("pandora_page_num") != page or not 0 <= index < len(products):
        await call.answer("المنتج غير موجود.", show_alert=True)
        return
    product = products[index]
    name = str(product.get("name") or product.get("title") or "Pandora subscription")
    selling_price = calculate_selling_price(product.get("unit_price"))
    variant_id = product.get("variant_id")
    stock = product.get("available_stock")
    lines = [f"🟣 {name}"]
    if product.get("description"):
        lines.append((f"Description: {product['description']}" if get_current_locale() == "en" else f"الوصف: {product['description']}"))
    lines.append((f"💰 Price: {f'{selling_price:.2f}' if selling_price is not None else '?'} USD" if get_current_locale() == "en" else f"💰 السعر: {f'{selling_price:.2f}' if selling_price is not None else '?'} USD"))
    lines.append((f"📦 Stock: {stock if stock is not None else 'Not specified'}" if get_current_locale() == "en" else f"📦 المخزون: {stock if stock is not None else 'غير محدد'}"))
    if variant_id is not None:
        lines.append(f"variant_id: {variant_id}")
    await state.update_data(pandora_selected_product=product, pandora_variant_id=variant_id)
    await call.answer()
    await call.message.edit_text("\n".join(lines), reply_markup=pandora_product_keyboard(page))


@router.callback_query(F.data == "pd_buy_soon")
async def pandora_buy_soon_handler(call: CallbackQuery):
    await call.answer("الشراء عبر Pandora سيكون متاحًا قريبًا.", show_alert=True)


# ============================================================
#  الاشتراكات المحلية (local_subscriptions)
# ============================================================

def _local_subscriptions_keyboard(items: list, supplier_items: list | None = None) -> InlineKeyboardMarkup:
    """Build the inline keyboard for local subscriptions with stock-aware styles."""
    rows: list[list[InlineKeyboardButton]] = []
    for sub in items:
        # استخدم sellable_quantity المحسوبة (codes: من الأكواد | invite/manual: يدوي)
        qty = int(getattr(sub, "sellable_quantity", None) or sub.quantity or 0)
        available = qty > 0
        if available:
            text = (f" {sub.name}  {sub.price}$ (Available: {qty})" if get_current_locale() == "en" else f" {sub.name}  {sub.price}$ (متوفر: {qty})")
            cb = f"local_sub:{sub.id}"
            style = (sub.style or "success").lower()
            if style not in {"success", "primary", "danger"}:
                style = "success"
        else:
            text = (f" {sub.name}  Out of stock" if get_current_locale() == "en" else f" {sub.name}  نفدت الكمية")
            cb = "local_sub_out_of_stock"
            style = "danger"
        rows.append([InlineKeyboardButton(text=text, callback_data=cb, style=style)])
    for prod in (supplier_items or []):
        stock = int(prod.stock or 0)
        available = prod.is_available and (prod.is_unlimited or stock > 0)
        price_text = f"{prod.selling_price}$" if prod.selling_price is not None else "?"
        stock_text = ("Unlimited" if get_current_locale() == "en" else "غير محدود") if prod.is_unlimited else str(stock)
        if available:
            text = (f" {prod.name}  {price_text} (Available: {stock_text})" if get_current_locale() == "en" else f" {prod.name}  {price_text} (متوفر: {stock_text})")
            style = "success"
        else:
            text = (f" {prod.name}  Out of stock" if get_current_locale() == "en" else f" {prod.name}  نفدت الكمية")
            style = "danger"
        cb = f"sv_prod:{prod.supplier_id}:{prod.id}"
        rows.append([InlineKeyboardButton(text=text, callback_data=cb, style=style)])
    rows.append([InlineKeyboardButton(text=(" Search Featured Subscriptions" if get_current_locale() == "en" else " البحث في الاشتراكات المميزة"), callback_data="local_search", style="primary")])
    rows.append([InlineKeyboardButton(text=(" Back" if get_current_locale() == "en" else " رجوع"), callback_data="back_to_menu", style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)



_FEATURED_CACHE = {"at": 0.0, "data": None}


async def _load_featured():
    import time as _time
    if (_FEATURED_CACHE["data"] is not None
            and _time.time() - _FEATURED_CACHE["at"] < 60):
        return _FEATURED_CACHE["data"]
    async with Database().session() as session:
        result = await session.execute(
            select(LocalSubscription)
            .options(selectinload(LocalSubscription.codes))
            .where(LocalSubscription.is_active == True)  # noqa: E712
            .order_by(LocalSubscription.id))
        items = result.scalars().all()
        sup_result = await session.execute(
            select(SupplierProduct)
            .where(SupplierProduct.show_in_local == True,  # noqa: E712
                   SupplierProduct.is_visible == True,  # noqa: E712
                   SupplierProduct.is_blocked == False)  # noqa: E712
            .order_by(SupplierProduct.selling_price,
                      SupplierProduct.id))
        supplier_items = sup_result.scalars().all()
    _FEATURED_CACHE["at"] = _time.time()
    _FEATURED_CACHE["data"] = (items, supplier_items)
    return items, supplier_items


def _featured_main(items, supplier_items):
    # v330: same shape as the site - main sections first.
    mains = {"عام": [], "أرقام التفعيل": {},
             "المشاهدات والمتابعين": {}}
    for sub in items:
        mains["عام"].append(("local", sub))
    for prod in supplier_items:
        if prod.supplier_id == 9 or (
                prod.supplier_id == 8 and (
                    "جاهز" in (prod.category or "")
                    or str(prod.external_id or "").startswith(
                        "sms-"))):
            _grp = ("أرقام حسابات جاهزة | "
                    if "جاهز" in (prod.category or "")
                    else "أرقام تفعيل متنوعة | ")
            mains["أرقام التفعيل"].setdefault(
                _grp + (prod.category or "عام"), []).append(
                ("supplier", prod))
        elif prod.supplier_id == 10:
            mains["المشاهدات والمتابعين"].setdefault(
                prod.category or "عام", []).append(
                ("supplier", prod))
        else:
            mains["عام"].append(("supplier", prod))
    return mains


def _main_keyboard(mains):
    rows = []
    for key, name in (("general", "عام"),
                      ("views", "المشاهدات والمتابعين")):
        value = mains[name]
        count = (len(value) if isinstance(value, list)
                 else sum(len(v) for v in value.values()))
        if count:
            rows.append([InlineKeyboardButton(
                text=f"📁 {name} ({count})",
                callback_data=f"local_main:{key}:0",
                style="primary")])
    rows.append([InlineKeyboardButton(
        text="🔎 البحث في الاشتراكات المميزة",
        callback_data="local_search", style="primary")])
    rows.append([InlineKeyboardButton(
        text="🔙 رجوع", callback_data="back_to_menu",
        style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _subcats_keyboard(key, cats, page=0):
    rows = []
    names = list(cats)
    per = 20
    pages = max(1, (len(names) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    for idx in range(page * per,
                     min(len(names), (page + 1) * per)):
        name = names[idx]
        label = name if len(name) <= 45 else name[:44] + "…"
        rows.append([InlineKeyboardButton(
            text=f"📁 {label} ({len(cats[name])})",
            callback_data=f"local_sub:{key}:{idx}:0",
            style="primary")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            text="⬅️ السابق",
            callback_data=f"local_main:{key}:{page - 1}",
            style="primary"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(
            text="التالي ➡️",
            callback_data=f"local_main:{key}:{page + 1}",
            style="primary"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(
        text="🔙 رجوع",
        callback_data="local_main:sms:0" if key.startswith("sms") else "shop_local",
        style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _entries_keyboard(entries, back_cb, page_cb, page=0):
    per = 20
    pages = max(1, (len(entries) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    chunk = entries[page * per:(page + 1) * per]
    local_chunk = [e for kind, e in chunk if kind == "local"]
    sup_chunk = [e for kind, e in chunk if kind == "supplier"]
    kb = _local_subscriptions_keyboard(local_chunk, sup_chunk)
    rows = list(kb.inline_keyboard[:-2])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            text="⬅️ السابق",
            callback_data=page_cb(page - 1), style="primary"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(
            text="التالي ➡️",
            callback_data=page_cb(page + 1), style="primary"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(
        text="🔙 رجوع", callback_data=back_cb,
        style="primary")])
    return InlineKeyboardMarkup(inline_keyboard=rows), page, pages


@router.callback_query(F.data == "shop_local")
async def shop_local_handler(call: CallbackQuery, state: FSMContext):
    """Display active local subscriptions from the database."""
    try:
        await call.answer()
    except TelegramBadRequest:
        pass

    try:
        items, supplier_items = await _load_featured()
    except Exception as e:
        logger.exception("Failed to load local subscriptions: %s", e)
        await call.message.edit_text(
            ("Could not load Featured Subscriptions. Please try again later." if get_current_locale() == "en" else " تعذّر تحميل الاشتراكات المميزة. حاول لاحقًا."),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=(" Back" if get_current_locale() == "en" else " رجوع"), callback_data="back_to_menu", style="danger")
            ]])
        )
        return

    if not items and not supplier_items:
        await call.message.edit_text(
            ("No featured subscriptions available right now." if get_current_locale() == "en" else " لا توجد اشتراكات مميزة متاحة حاليًا."),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=(" Back" if get_current_locale() == "en" else " رجوع"), callback_data="back_to_menu", style="primary")
            ]])
        )
        return

    # v326: thousands of featured rows in one keyboard exceeded
    # Telegram's request size; show categories first.
    mains = _featured_main(items, supplier_items)
    await call.message.edit_text(
        "<b>الاشتراكات المميزة:</b>\nاختر القسم الرئيسي:",
        parse_mode="HTML",
        reply_markup=_main_keyboard(mains))


@router.callback_query(F.data.startswith("local_main:"))
async def local_main_handler(call: CallbackQuery):
    try:
        await call.answer()
    except TelegramBadRequest:
        pass
    try:
        _tag, key, page_s = call.data.split(":")
        page = int(page_s)
    except Exception:
        return
    items, supplier_items = await _load_featured()
    mains = _featured_main(items, supplier_items)
    if key == "general":
        kb, page, pages = _entries_keyboard(
            mains["عام"], "shop_local",
            lambda p: f"local_main:general:{p}", page)
        await call.message.edit_text(
            f"<b>عام</b>\nصفحة {page + 1} من {pages} — "
            "اختر الاشتراك:",
            parse_mode="HTML", reply_markup=kb)
        return
    name = ("أرقام التفعيل" if key.startswith("sms")
            else "المشاهدات والمتابعين")
    cats = mains[name]
    if key == "sms":
        rows = []
        for _k, _label in (("sms1", "أرقام تفعيل متنوعة"),
                           ("sms2", "أرقام حسابات جاهزة")):
            _n = sum(len(v) for kk, v in cats.items()
                     if kk.startswith(_label))
            if _n:
                rows.append([InlineKeyboardButton(
                    text=f"📁 {_label} ({_n})",
                    callback_data=f"local_main:{_k}:0",
                    style="primary")])
        rows.append([InlineKeyboardButton(
            text="🔙 رجوع", callback_data="shop",
            style="primary")])
        await call.message.edit_text(
            "<b>أرقام تفعيل لجميع التطبيقات</b>\nاختر الفئة:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=rows))
        return
    if key in ("sms1", "sms2"):
        _label = ("أرقام تفعيل متنوعة" if key == "sms1"
                  else "أرقام حسابات جاهزة")
        cats = {kk[len(_label) + 3:]: vv
                for kk, vv in cats.items()
                if kk.startswith(_label)}
        name = _label
    await call.message.edit_text(
        f"<b>{name}</b>\nاختر الفئة:",
        parse_mode="HTML",
        reply_markup=_subcats_keyboard(key, cats, page))


@router.callback_query(F.data.startswith("local_sub:"))
async def local_sub_handler(call: CallbackQuery):
    try:
        await call.answer()
    except TelegramBadRequest:
        pass
    try:
        _tag, key, idx_s, page_s = call.data.split(":")
        idx, page = int(idx_s), int(page_s)
    except Exception:
        return
    items, supplier_items = await _load_featured()
    mains = _featured_main(items, supplier_items)
    name = ("أرقام التفعيل" if key.startswith("sms")
            else "المشاهدات والمتابعين")
    cats = mains[name]
    if key in ("sms1", "sms2"):
        _label = ("أرقام تفعيل متنوعة" if key == "sms1"
                  else "أرقام حسابات جاهزة")
        cats = {kk[len(_label) + 3:]: vv
                for kk, vv in cats.items()
                if kk.startswith(_label)}
    names = list(cats)
    if idx < 0 or idx >= len(names):
        return
    sub_name = names[idx]
    kb, page, pages = _entries_keyboard(
        cats[sub_name], f"local_main:{key}:0",
        lambda p: f"local_sub:{key}:{idx}:{p}", page)
    await call.message.edit_text(
        f"<b>{sub_name}</b>\nصفحة {page + 1} من {pages} — "
        "اختر الاشتراك:",
        parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "local_sub_out_of_stock")
async def local_sub_out_of_stock_handler(call: CallbackQuery):
    await call.answer((" This subscription is out of stock." if get_current_locale() == "en" else " نفدت الكمية من هذا الاشتراك."), show_alert=True)


@router.callback_query(F.data.startswith("local_sub:"))
async def local_sub_details_handler(call: CallbackQuery, state: FSMContext):
    try:
        sub_id = int(call.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await call.answer("معرّف غير صالح.", show_alert=True)
        return

    async with Database().session() as session:
        result = await session.execute(
            select(LocalSubscription)
            .options(selectinload(LocalSubscription.codes))
            .where(LocalSubscription.id == sub_id)
        )
        sub = result.scalar_one_or_none()
        if sub is None or not sub.is_active:
            await call.answer(("This subscription is no longer available." if get_current_locale() == "en" else "هذا الاشتراك لم يعد متوفرًا."), show_alert=True)
            return
        available_qty = int(getattr(sub, "sellable_quantity", None) or 0)
        if available_qty <= 0:
            await call.answer((" This subscription is out of stock." if get_current_locale() == "en" else " نفدت الكمية من هذا الاشتراك."), show_alert=True)
            return

        # حساب الأسعار بثلاث عملات
        try:
            rates = await get_currency_rates()
            prices = convert_price(sub.price, rates)
            usd_str = f"${prices['usd']}"
            sar_str = f"{prices['sar']} ريال سعودي"
            yer_str = f"{prices['yer']} ريال يمني"
            if getattr(sub, "price_yer", None) is not None:
                yer_str = f"{int(sub.price_yer)} ريال يمني"
                from decimal import Decimal as _SDec, ROUND_CEILING as _SCE
                _sar_v = (_SDec(str(int(sub.price_yer))) / _SDec(str(rates["sar_to_yer"]))).quantize(_SDec("0.01"), rounding=_SCE)
                sar_str = f"{_sar_v} ريال سعودي"
        except Exception:
            usd_str = f"${sub.price}"
            sar_str = None
            yer_str = None

        price_lines = (f" Price: <b>{usd_str}</b>" if get_current_locale() == "en" else f" السعر: <b>{usd_str}</b>") + NL
        if sar_str:
            price_lines += (f" Price: <b>{sar_str}</b>" if get_current_locale() == "en" else f" السعر: <b>{sar_str}</b>") + NL
        if yer_str:
            price_lines += (f" Price: <b>{yer_str}</b>" if get_current_locale() == "en" else f" السعر: <b>{yer_str}</b>") + NL

        text = (
            f" <b>{sub.name}</b>" + NL + NL
            + (f" {sub.description or 'No description.'}" if get_current_locale() == "en" else f" {sub.description or 'لا يوجد وصف.'}") + NL + NL
            + price_lines
            + (f" Available: <b>{available_qty}</b>" if get_current_locale() == "en" else f" المتوفر: <b>{available_qty}</b>") + NL
        )
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(" Buy now" if get_current_locale() == "en" else " شراء الآن"), callback_data=f"local_buy:{sub.id}", style="success")],
            [InlineKeyboardButton(text=(" Back" if get_current_locale() == "en" else " رجوع"), callback_data="shop_local", style="primary")],
        ])
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)


@router.callback_query(F.data.startswith("local_buy:"))
async def local_buy_handler(call: CallbackQuery, state: FSMContext):
    """Redirect to the purchase flow module."""
    from bot.handlers.user.local_buy import start_buy_flow
    await start_buy_flow(call, state)


@router.callback_query(F.data.startswith('categories-page_'))
async def navigate_categories(call: CallbackQuery, state: FSMContext):
    """Pagination across shop categories with cache."""
    parts = call.data.split('_', 1)
    page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    await call.answer()
    await _show_categories_page(call, state, page)


async def _show_goods_page(call: CallbackQuery, state: FSMContext,
                           category_name: str, cat_page: int, page: int):
    """Render one page of goods inside a category (shared by category-open + paginate)."""
    paginator = LazyPaginator(partial(_local_category_items_query, category_name), per_page=10)

    page_items = await paginator.get_page(page)
    markup = await lazy_paginated_keyboard(
        paginator=paginator,
        item_text=lambda item: (

            f"{'' if _stackvault_available(item) else ''} "

            f"{_extract_emoji(item)}"

            f"{item.get('name') or 'StackVault'}"

            f"  ${item.get('selling_price') or '?'} ({item.get('stock', 0)})"

        ),
        item_callback=lambda item: f"itm:{item['id']}:{page}",
        item_style=lambda item: "success" if int(item.get("stock", 0) or 0) > 0 else "danger",
        page=page,
        back_cb=f"categories-page_{cat_page}",
        nav_cb_prefix="gp_",
    )

    await call.message.edit_text(localize("shop.goods.choose"), reply_markup=markup)
    await state.update_data(
        current_category=category_name,
        goods_page_items=list(page_items),
        goods_page_num=page,
        categories_last_viewed_page=cat_page,
    )
    await state.set_state(ShopStates.viewing_goods)


@router.callback_query(F.data.startswith('cat:'))
async def items_list_callback_handler(call: CallbackQuery, state: FSMContext):
    """
    Show items of selected category.
    Parse index and page from cat:{index}:{page}, look up category name from state.
    """
    try:
        parts = call.data.split(':')
        idx = int(parts[1])
        cat_page = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, IndexError):
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return

    category = await _page_item_from_state(state, 'category_page_items', 'category_page_num', cat_page, idx)
    if category is None:
        category = await _page_item_at(_local_categories_query, cat_page, idx)
    if category is None:
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return

    await call.answer()
    await _show_goods_page(call, state, category, cat_page, 0)


@router.callback_query(F.data.startswith('gp_'), ShopStates.viewing_goods)
async def navigate_goods(call: CallbackQuery, state: FSMContext):
    """
    Pagination for items inside selected category.
    Format: gp_{page}
    """
    page = _page_arg(call.data[3:])
    if page is None:
        await call.answer(localize("errors.pagination_invalid"), show_alert=True)
        return
    data = await state.get_data()
    await call.answer()
    await _show_goods_page(
        call, state,
        data.get('current_category', ''),
        data.get('categories_last_viewed_page', 0),
        page,
    )


async def _page_item_at(query_func, page: int, idx: int):
    """Return the item at ``idx`` on ``page`` of ``query_func``, or None."""
    paginator = LazyPaginator(query_func, per_page=10)
    page_items = await paginator.get_page(page)
    if idx < 0 or idx >= len(page_items):
        return None
    return page_items[idx]


async def _page_item_from_state(state: FSMContext, list_key: str, page_key: str,
                                page: int, idx: int):
    """Resolve idx->name from the page list saved by the last render.

    Avoids re-running the list query the user just saw. Returns None when the
    state doesn't cover this page (restart, stale keyboard) — the caller then
    falls back to _page_item_at.
    """
    data = await state.get_data()
    if data.get(page_key) != page:
        return None
    items = data.get(list_key)
    if not items or idx < 0 or idx >= len(items):
        return None
    return items[idx]


async def _open_item(call: CallbackQuery, state: FSMContext, item_name: str, back_data: str):
    """Open an item card and record it for the on-screen (csrf) item context."""
    metrics = get_metrics()
    if metrics:
        metrics.track_conversion("purchase_funnel", "view_item", call.from_user.id)

    # Save item name and back_data in state
    updates = {"csrf_item": item_name, "item_back_data": back_data}
    if (await state.get_data()).get('csrf_item') != item_name:
        updates["applied_promo"] = None
    await state.update_data(**updates)

    await _render_item_page(call, state, item_name, back_data, user_id=call.from_user.id)


@router.callback_query(F.data.startswith('itm:'))
async def item_info_callback_handler(call: CallbackQuery, state: FSMContext):
    """
    Show detailed information about the item.
    Format: itm:{product_id}:{page}
    """
    try:
        parts = call.data.split(':')
        product_id = parts[1]
        goods_page = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, IndexError):
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return

    data = await state.get_data()
    item_name = next((item for item in data.get('goods_page_items', [])
                      if isinstance(item, dict) and str(item.get('id')) == product_id), None)
    if not item_name or data.get('goods_page_num') != goods_page:
        category = (await state.get_data()).get('current_category', '')
        page_items = await LazyPaginator(partial(_local_category_items_query, category), per_page=10).get_page(goods_page)
        item_name = next((item for item in page_items
                          if isinstance(item, dict) and str(item.get('id')) == product_id), None)
    if not item_name:
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return
    if isinstance(item_name, dict):
        await call.answer()
        product = item_name
        await state.update_data(csrf_item=str(product.get("name") or "StackVault product"))
        status = "متاح" if _stackvault_available(product) else "غير متاح"
        await call.message.edit_text(
            f"{product.get('name') or 'StackVault product'}\n{product.get('description') or ''}\n"
            f"السعر: {product.get('selling_price') or '?'} {EnvKeys.PAY_CURRENCY}\n"
            f"المخزون: {product.get('stock', 0)}\nالتصنيف: {product.get('category')}\nالحالة: {status}",
            reply_markup=back(f"gp_{goods_page}"),
        )
    else:
        await call.answer()
        await _open_item(call, state, item_name, f"gp_{goods_page}")


# --- Catalog search ---

async def _show_search_page(target, state: FSMContext, query: str, page: int):
    """Render one page of search results. `target` is a CallbackQuery or Message."""
    paginator = LazyPaginator(
        partial(_local_search_query, query), per_page=10,
    )

    page_items = await paginator.get_page(page)
    safe_query = esc(query)

    async def _render(text, markup):
        if isinstance(target, CallbackQuery):
            await target.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
        else:
            await target.answer(text, reply_markup=markup, parse_mode="HTML")

    if not page_items and page == 0:
        await _render(localize("shop.search.empty", query=safe_query), back("shop"))
        await state.set_state(None)
        return

    items_index = {item: i for i, item in enumerate(page_items)}
    labels = await asyncio.gather(*(_pretty_product(item) for item in page_items))
    markup = await lazy_paginated_keyboard(
        paginator=paginator,
        item_text=lambda item: labels[items_index[id(item)]],
        item_callback=lambda item: f"svitm:{items_index[id(item)]}:{page}",
        page=page,
        back_cb="shop",
        nav_cb_prefix="sp_",
    )

    total = await paginator.get_total_count()
    await _render(localize("shop.search.results", query=safe_query, count=total), markup)

    await state.update_data(
        search_query=query,
        search_page_items=list(page_items),
        search_page_num=page,
        stackvault_page_products=list(page_items),
        stackvault_page_num=page,
    )
    await state.set_state(ShopStates.viewing_search_results)


@router.callback_query(F.data.startswith('sp_'), ShopStates.viewing_search_results)
async def navigate_search(call: CallbackQuery, state: FSMContext):
    """Pagination across search results. Format: sp_{page}"""
    page = _page_arg(call.data[3:])
    if page is None:
        await call.answer(localize("errors.pagination_invalid"), show_alert=True)
        return
    data = await state.get_data()
    await call.answer()
    await _show_search_page(call, state, data.get('search_query', ''), page)


@router.callback_query(F.data.startswith('sitm:'))
async def search_item_info_handler(call: CallbackQuery, state: FSMContext):
    """
    Open an item from the search results.
    Format: sitm:{index}:{page}

    A separate namespace from itm:/gp_ because navigate_goods re-derives its page
    from current_category, which search results do not have.
    """
    try:
        parts = call.data.split(':')
        idx = int(parts[1])
        page = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, IndexError):
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return

    item_name = await _page_item_from_state(state, 'search_page_items', 'search_page_num', page, idx)
    if not item_name:
        query = (await state.get_data()).get('search_query', '')
        item_name = await _page_item_at(partial(_local_search_query, query), page, idx)
    if not item_name:
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return
    await call.answer()
    await _open_item(call, state, item_name, f"sp_{page}")


# --- Restock notifications ---

@router.callback_query(F.data == "sub_stock")
async def subscribe_stock_handler(call: CallbackQuery, state: FSMContext):
    """Subscribe to the restock notification for the item on screen."""
    item_name = (await state.get_data()).get('csrf_item')
    if not item_name:
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return

    await call.answer()
    ok, _code = await subscribe_to_stock(call.from_user.id, item_name)
    await _render_item_page(call, state, item_name, user_id=call.from_user.id)


@router.callback_query(F.data == "unsub_stock")
async def unsubscribe_stock_handler(call: CallbackQuery, state: FSMContext):
    """Cancel the restock notification for the item on screen."""
    item_name = (await state.get_data()).get('csrf_item')
    if not item_name:
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return

    await call.answer()
    await unsubscribe_from_stock(call.from_user.id, item_name)
    await _render_item_page(call, state, item_name, user_id=call.from_user.id)


# --- Promo Code Application ---

async def _leave_promo_input(state: FSMContext) -> None:
    """Put back the browsing state that the promo prompt replaced."""
    pre_state = (await state.get_data()).get('pre_promo_state')
    if not pre_state:
        return
    await state.update_data(pre_promo_state=None)
    await state.set_state(pre_state)


@router.callback_query(F.data == "apply_promo")
async def apply_promo_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await call.message.edit_text(localize("promo.enter_code"), reply_markup=back("back_to_item"))
    await state.update_data(pre_promo_state=await state.get_state())
    await state.set_state(PromoFSM.waiting_item_code)


@router.message(PromoFSM.waiting_item_code, F.text)
async def promo_code_text_handler(message: Message, state: FSMContext):
    """Apply a promo code typed on an item page."""
    data = await state.get_data()
    item_name = data.get('csrf_item')

    await _leave_promo_input(state)

    if not item_name:
        await message.answer(localize("shop.item.not_found"), reply_markup=back("back_to_menu"))
        return

    code = (message.text or "").strip().upper()
    valid, error_key, promo_data = await validate_promo_for_item(code, item_name, message.from_user.id)

    if not valid:
        await message.answer(localize(error_key), reply_markup=back("back_to_item"))
        return

    # Only the code is kept. The discount itself is re-derived on every render from the live promo row, so a code that stops applying stops showing.
    await state.update_data(applied_promo=code)

    # Re-render item page with discounted price
    await _render_item_page(message, state, item_name, user_id=message.from_user.id)


@router.callback_query(F.data == "remove_promo")
async def remove_promo_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await state.update_data(applied_promo=None)
    data = await state.get_data()
    item_name = data.get('csrf_item')
    if item_name:
        await _render_item_page(call, state, item_name, user_id=call.from_user.id)


@router.callback_query(F.data == "back_to_item")
async def back_to_item_handler(call: CallbackQuery, state: FSMContext):
    """Return to item page, preserving promo state."""
    await call.answer()
    data = await state.get_data()
    item_name = data.get('csrf_item')
    if not item_name:
        # Fallback
        await call.message.edit_text(
            localize("shop.item.not_found"),
            reply_markup=back("back_to_menu"),
        )
        return
    await _leave_promo_input(state)
    await _render_item_page(call, state, item_name, user_id=call.from_user.id)


# --- Balance Promo Redemption (from profile) ---

@router.callback_query(F.data == "redeem_promo")
async def redeem_promo_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await call.message.edit_text(localize("promo.enter_redeem_code"), reply_markup=back("profile"))
    await state.set_state(PromoFSM.waiting_redeem_code)


@router.message(PromoFSM.waiting_redeem_code, F.text)
async def redeem_promo_code_handler(message: Message, state: FSMContext):
    code = (message.text or "").strip().upper()
    success, error_key, amount = await redeem_balance_promo(code, message.from_user.id)

    if success:
        await message.answer(
            localize("promo.balance_redeemed", code=code, amount=amount, currency=EnvKeys.PAY_CURRENCY),
            reply_markup=back("profile"),
        )
        log_audit_bg(
            "promo_redeem", user_id=message.from_user.id,
            resource_type="PromoCode", resource_id=code,
        )
    else:
        await message.answer(localize(error_key), reply_markup=back("profile"))

    await state.clear()


# --- Review Handlers ---

@router.callback_query(F.data == "review")
async def start_review_handler(call: CallbackQuery, state: FSMContext):
    if EnvKeys.REVIEWS_ENABLED != "1":
        await call.answer(localize("review.disabled"), show_alert=True)
        return

    item_name = (await state.get_data()).get('csrf_item')
    if not item_name:
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return

    # Check if user purchased the item
    purchased = await has_purchased_item(call.from_user.id, item_name)
    if not purchased:
        await call.answer(localize("review.not_purchased"), show_alert=True)
        return

    # Check if already reviewed
    existing = await get_user_review(call.from_user.id, item_name)
    if existing:
        await call.answer(localize("review.already_exists"), show_alert=True)
        return

    await state.update_data(review_item_name=item_name)
    await call.message.edit_text(
        localize("review.prompt_rating", name=esc(item_name)),
        reply_markup=rating_keyboard(),
    )
    await state.set_state(ReviewFSM.waiting_rating)


@router.callback_query(F.data.startswith("rating:"), ReviewFSM.waiting_rating)
async def receive_rating_handler(call: CallbackQuery, state: FSMContext):
    try:
        rating = ReviewRequest(rating=int(call.data.split(":")[1])).rating
    except (ValueError, IndexError, ValidationError):
        await call.answer(localize("errors.invalid_data"), show_alert=True)
        return

    await state.update_data(review_rating=rating)

    buttons = [
        (localize("btn.skip_review_text"), "skip_review_text"),
        (localize("btn.back"), "back_to_menu"),
    ]
    await call.message.edit_text(
        localize("review.prompt_text"),
        reply_markup=simple_buttons(buttons),
    )
    await state.set_state(ReviewFSM.waiting_text)


async def _submit_review(user_id: int, state: FSMContext, text: str | None) -> bool:
    """Persist the review accumulated in the FSM. False if it could not be saved.

    The item name and rating come out of state, which an expired session can
    leave empty — create_review also re-validates, so a bad pair is refused
    rather than raised.
    """
    data = await state.get_data()
    item_name = data.get('review_item_name')
    rating = data.get('review_rating')
    if not item_name or rating is None:
        return False

    if await create_review(user_id, item_name, rating, text) is None:
        return False

    await invalidate_rating_cache(item_name)
    return True


@router.callback_query(F.data == "skip_review_text", ReviewFSM.waiting_text)
async def skip_review_text_handler(call: CallbackQuery, state: FSMContext):
    await call.answer()
    ok = await _submit_review(call.from_user.id, state, None)
    await call.message.edit_text(
        localize("review.created" if ok else "errors.something_wrong"),
        reply_markup=back("back_to_menu"),
    )
    await state.clear()


@router.message(ReviewFSM.waiting_text, F.text)
async def receive_review_text_handler(message: Message, state: FSMContext):
    text = (message.text or "")[:500].strip()

    ok = await _submit_review(message.from_user.id, state, text)
    await message.answer(
        localize("review.created" if ok else "errors.something_wrong"),
        reply_markup=back("back_to_menu"),
    )
    await state.clear()


# --- View Reviews ---

@router.callback_query(F.data.startswith("reviews:"))
async def view_reviews_handler(call: CallbackQuery, state: FSMContext):
    """List an item's reviews. Format: reviews:{page}"""
    if EnvKeys.REVIEWS_ENABLED != "1":
        await call.answer(localize("review.disabled"), show_alert=True)
        return

    try:
        page = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        page = 0

    item_name = (await state.get_data()).get('csrf_item')
    if not item_name:
        await call.answer(localize("shop.item.not_found"), show_alert=True)
        return

    await call.answer()
    paginator = LazyPaginator(partial(query_item_reviews, item_name), per_page=5)

    reviews = await paginator.get_page(page)
    total_pages = await paginator.get_total_pages()

    if not reviews:
        await call.message.edit_text(
            localize("review.list_empty"),
            reply_markup=back("back_to_item"),
        )
        return

    lines = [localize("review.list_title", name=esc(item_name)), ""]
    for r in reviews:
        if r.get('text'):
            lines.append(localize(
                "review.item", rating=r['rating'],
                text=esc(r['text'][:100]),
            ))
        else:
            lines.append(localize("review.item_no_text", rating=r['rating']))

    # Navigation
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    from aiogram.types import InlineKeyboardButton
    kb = InlineKeyboardBuilder()
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton(text="◀️", callback_data=f"reviews:{page - 1}"))
    if total_pages > 1:
        nav_buttons.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="dummy_button"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton(text="▶️", callback_data=f"reviews:{page + 1}"))
    if nav_buttons:
        kb.row(*nav_buttons)
    kb.row(InlineKeyboardButton(text=localize("btn.back"), callback_data="back_to_item"))

    await call.message.edit_text("\n".join(lines), reply_markup=kb.as_markup())


# --- Bought items ---


@router.callback_query(F.data.startswith('bought-item:'))
async def bought_item_info_callback_handler(call: CallbackQuery):
    """
    Show details for a purchased item.

    Scoped to the caller's own purchases; an admin with USERS_MANAGE may view
    any buyer's row (falls back to an unscoped lookup only after the permission
    check).
    """
    try:
        _prefix, item_id_str, back_data = call.data.split(':', 2)
        item_id = int(item_id_str)
    except ValueError:
        await call.answer(localize("errors.invalid_data"), show_alert=True)
        return

    await call.answer()
    item = await get_bought_item_info(item_id, buyer_id=call.from_user.id)
    if not item:
        from bot.database.methods import check_role_cached
        caller_perms = await check_role_cached(call.from_user.id) or 0
        if Permission.granted(caller_perms, Permission.USERS_MANAGE):
            item = await get_bought_item_info(item_id)
    if not item:
        return

    text = "\n".join([
        localize("purchases.item.name", name=esc(item["item_name"])),
        localize("purchases.item.price", amount=item["price"], currency=EnvKeys.PAY_CURRENCY),
        localize("purchases.item.datetime", dt=item["bought_datetime"]),
        localize("purchases.item.unique_id", uid=item["unique_id"]),
        localize("purchases.item.value", value=esc(item["value"])),
    ])
    await call.message.edit_text(text, parse_mode='HTML', reply_markup=back(back_data))
