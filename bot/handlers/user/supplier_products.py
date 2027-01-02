"""Supplier products browser  dynamic categories from DB."""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Optional

from aiogram import Router, F
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select, distinct, or_

from bot.handlers.user.shop_and_goods import _shorten
from bot.database.main import Database
from bot.database.models.main import Supplier, SupplierProduct
from bot.database.methods.transactions import format_price_arabic_async
from bot.i18n import get_current_locale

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


logger = logging.getLogger(__name__)
router = Router()

# v59: folder browser callbacks (svf:...) on this same router.
from bot.handlers.user.supplier_folders import (
    build_folder_view as _build_folder_view,
    register_folder_handlers as _register_folder_handlers,
)
_register_folder_handlers(router)
NL = chr(10)

# v232: supplier 8 reads may be overlaid from the second catalog DB
# (bot.misc.services.supplier8_catalog). Flag off = rows as-is; flag on
# and second DB down = supplier 8 rows hidden (overlay_one -> None).
_SUPPLIER8_ID = 8


async def _overlay_rows(session, rows):
    """Overlay rows from the second catalog without touching primary.

    Rows are expunged BEFORE overlaying so any field the overlay sets
    can never be autoflushed/committed back into the primary DB.
    show_in_local/folder_id are primary-owned (admin toggle / folder
    tree), so their primary values are restored after overlaying.
    """
    rows = list(rows)
    saved = {id(r): (getattr(r, "show_in_local", None),
                      getattr(r, "folder_id", None)) for r in rows}
    for row in rows:  # rows were just fetched from this session
        session.expunge(row)
    from bot.misc.services.supplier8_catalog import overlay_products
    result = [r for r in await overlay_products(rows, session)
              if r.is_available and (r.is_unlimited or (r.stock or 0) > 0)]  # v421
    for row in result:
        if id(row) in saved:
            row.show_in_local, row.folder_id = saved[id(row)]
    return result


async def _overlay_single(session, prod):
    """overlay_one with the same detach/primary-owned guards."""
    saved = (getattr(prod, "show_in_local", None),
             getattr(prod, "folder_id", None))
    session.expunge(prod)  # just fetched from this session
    from bot.misc.services.supplier8_catalog import overlay_one
    result = await overlay_one(prod, session)
    if result is not None and result is prod:
        result.show_in_local, result.folder_id = saved
    return result


def _price_sort_key(prod):
    price = prod.selling_price
    return (price is None, price if price is not None else Decimal(0))


class SupplierSearch(StatesGroup):
    waiting_query = State()

_CATS_PER_PAGE = 12
_PRODS_PER_PAGE = 10


async def _safe_answer(call: CallbackQuery):
    try:
        await call.answer()
    except TelegramBadRequest:
        pass


def _fmt(value) -> str:
    try:
        return f"{Decimal(str(value)).quantize(Decimal('0.01'))}" + chr(36)
    except Exception:
        return f"{value}$"


def _has_emoji(text: str) -> bool:
    """True if the text already contains an emoji (so we do not add ours)."""
    for ch in text or "":
        o = ord(ch)
        if (0x1F000 <= o <= 0x1FAFF) or (0x2600 <= o <= 0x27BF) or (0x2B00 <= o <= 0x2BFF) or o in (0xFE0F, 0x200D):
            return True
    return False


def _product_icon(name: str, category: str = "") -> str:
    """Emoji icon for a supplier product, by name/category keywords."""
    if _has_emoji(name) or _has_emoji(category):
        return ""
    text = f"{name or ''} {category or ''}".lower()
    if any(k in text for k in ("gemini", "chatgpt", "gpt", "claude", "copilot", "perplexity", "grok", "cursor", "midjourney", "deepseek")):
        return chr(0x1F916)
    if any(k in text for k in ("netflix", "disney", "prime video", "youtube", "shahid", "hbo", "apple tv")):
        return chr(0x1F4FA)
    if any(k in text for k in ("spotify", "music", "anghami", "deezer")):
        return chr(0x1F3B5)
    if any(k in text for k in ("capcut", "canva", "photoshop", "premiere", "figma", "design")):
        return chr(0x1F3A8)
    if any(k in text for k in ("vpn", "proton", "surfshark", "nord")):
        return chr(0x1F6E1)
    if any(k in text for k in ("zoom", "meet", "teams")):
        return chr(0x1F4F9)
    if any(k in text for k in ("office", "microsoft", "onedrive", "google drive", "dropbox", "icloud", "storage")):
        return chr(0x1F4BC)
    if any(k in text for k in ("game", "playstation", "xbox", "steam", "nintendo")):
        return chr(0x1F3AE)
    if any(k in text for k in ("coursera", "udemy", "course", "learn", "education")):
        return chr(0x1F4DA)
    if any(k in text for k in ("telegram", "whatsapp", "instagram", "tiktok", "facebook", "snapchat", "twitter")):
        return chr(0x1F4AC)
    return chr(0x1F4E6)


# ============================================================
#  Category list
# ============================================================

async def _sql_category_counts(session, supplier_id, sa_func, sa_or):
    """Primary-DB category counts (non-supplier-8 path, unchanged)."""
    total_cats_result = await session.execute(
        select(sa_func.count(sa_func.distinct(SupplierProduct.category)))
        .where(
            SupplierProduct.supplier_id == supplier_id,
            SupplierProduct.is_visible == True, SupplierProduct.show_in_local == False, SupplierProduct.is_blocked == False,
                    SupplierProduct.is_available == True, or_(SupplierProduct.is_unlimited == True, SupplierProduct.stock > 0),  # v421 hide unavailable/zero-stock
            SupplierProduct.category.isnot(None),
            SupplierProduct.category != "",
        )
    )
    total_cats = int(total_cats_result.scalar() or 0)

    uncat_count_result = await session.execute(
        select(sa_func.count(SupplierProduct.id))
        .where(
            SupplierProduct.supplier_id == supplier_id,
            SupplierProduct.is_visible == True, SupplierProduct.show_in_local == False, SupplierProduct.is_blocked == False,
                    SupplierProduct.is_available == True, or_(SupplierProduct.is_unlimited == True, SupplierProduct.stock > 0),  # v421 hide unavailable/zero-stock
            sa_or(
                SupplierProduct.category.is_(None),
                SupplierProduct.category == "",
            ),
        )
    )
    uncat_total = int(uncat_count_result.scalar() or 0)
    # Fetch all categories (for pagination)
    all_cats: list[tuple[str, int]] = []
    if total_cats > 0:
        cat_result = await session.execute(
            select(
                SupplierProduct.category,
                sa_func.count(SupplierProduct.id).label("cnt"),
            )
            .where(
                SupplierProduct.supplier_id == supplier_id,
                SupplierProduct.is_visible == True, SupplierProduct.show_in_local == False, SupplierProduct.is_blocked == False,
                    SupplierProduct.is_available == True, or_(SupplierProduct.is_unlimited == True, SupplierProduct.stock > 0),  # v421 hide unavailable/zero-stock
                SupplierProduct.category.isnot(None),
                SupplierProduct.category != "",
            )
            .group_by(SupplierProduct.category)
            .order_by(sa_func.count(SupplierProduct.id).desc())
        )
        all_cats = [(r[0], r[1]) for r in cat_result if r[0]]
    return total_cats, uncat_total, all_cats


async def _build_categories_kb(
    supplier_id: int,
    cat_page: int = 0,
    uncat_page: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
    """Dynamic mix + dual pagination (categories + uncategorized)."""
    from sqlalchemy import func as sa_func, or_ as sa_or

    async with Database().session() as session:
        supplier = await session.get(Supplier, supplier_id)
        if supplier is not None and getattr(supplier, "is_hidden", False):
            supplier = None  # v243: hidden supplier has no bot section
        if supplier is None:
            return (" Supplier not found." if get_current_locale() == "en" else " المورد غير موجود."), InlineKeyboardMarkup(inline_keyboard=[])

        # v232: for supplier 8 fetch all candidates and aggregate AFTER
        # overlay, so categories/counts come from the second catalog
        # (and vanish entirely while it is down). Others keep SQL counts.
        uncat_all = None
        if supplier_id == _SUPPLIER8_ID:
            _all_result = await session.execute(
                select(SupplierProduct).where(
                    SupplierProduct.supplier_id == supplier_id,
                    SupplierProduct.is_visible == True, SupplierProduct.show_in_local == False, SupplierProduct.is_blocked == False,
                    SupplierProduct.is_available == True, or_(SupplierProduct.is_unlimited == True, SupplierProduct.stock > 0),  # v421 hide unavailable/zero-stock
                )
            )
            _overlaid = await _overlay_rows(session, _all_result.scalars().all())
            _overlaid = [pr for pr in _overlaid
                         if pr.is_visible and not pr.show_in_local]
            _counts: dict[str, int] = {}
            uncat_all = []
            for pr in _overlaid:
                if pr.category:
                    _counts[pr.category] = _counts.get(pr.category, 0) + 1
                else:
                    uncat_all.append(pr)
            all_cats = sorted(_counts.items(), key=lambda kv: kv[1], reverse=True)
            total_cats = len(all_cats)
            uncat_total = len(uncat_all)
            uncat_all.sort(
                key=lambda pr: (bool(pr.is_available), int(pr.stock or 0), pr.id),
                reverse=True,
            )
        else:
            total_cats, uncat_total, all_cats = await _sql_category_counts(session, supplier_id, sa_func, sa_or)

        # Dynamic limits
        if total_cats == 0:
            CATS_PER_PAGE = 0
            UNCAT_PER_PAGE = 40
        elif total_cats <= 10:
            CATS_PER_PAGE = 10
            UNCAT_PER_PAGE = 30
        elif total_cats <= 30:
            CATS_PER_PAGE = 15
            UNCAT_PER_PAGE = 20
        else:
            CATS_PER_PAGE = 30
            UNCAT_PER_PAGE = 15

        # Paginate categories
        total_cat_pages = max(1, (len(all_cats) + CATS_PER_PAGE - 1) // CATS_PER_PAGE) if CATS_PER_PAGE > 0 else 1
        if cat_page < 0:
            cat_page = 0
        if cat_page >= total_cat_pages:
            cat_page = total_cat_pages - 1

        if CATS_PER_PAGE > 0:
            cat_start = cat_page * CATS_PER_PAGE
            page_cats = all_cats[cat_start:cat_start + CATS_PER_PAGE]
        else:
            page_cats = []

        # Paginate uncategorized
        total_uncat_pages = max(1, (uncat_total + UNCAT_PER_PAGE - 1) // UNCAT_PER_PAGE) if uncat_total > 0 else 1
        if uncat_page < 0:
            uncat_page = 0
        if uncat_page >= total_uncat_pages:
            uncat_page = total_uncat_pages - 1

        uncat_offset = uncat_page * UNCAT_PER_PAGE
        if uncat_all is not None:
            uncat_products = uncat_all[uncat_offset:uncat_offset + UNCAT_PER_PAGE]
        else:
            uncat_result = await session.execute(
                select(SupplierProduct)
                .where(
                    SupplierProduct.supplier_id == supplier_id,
                    SupplierProduct.is_visible == True, SupplierProduct.show_in_local == False, SupplierProduct.is_blocked == False,
                    SupplierProduct.is_available == True, or_(SupplierProduct.is_unlimited == True, SupplierProduct.stock > 0),  # v421 hide unavailable/zero-stock
                    sa_or(
                        SupplierProduct.category.is_(None),
                        SupplierProduct.category == "",
                    ),
                )
                .order_by(
                    SupplierProduct.is_available.desc(),
                    SupplierProduct.stock.desc(),
                    SupplierProduct.id.desc(),
                )
                .offset(uncat_offset)
                .limit(UNCAT_PER_PAGE)
            )
            uncat_products = await _overlay_rows(session, uncat_result.scalars().all())

    # ---- Build keyboard ----
    rows: list[list[InlineKeyboardButton]] = []

    # Categories (2 per row)
    if page_cats:
        current_row: list[InlineKeyboardButton] = []
        for cat, cnt in page_cats:
            label = f"{_product_icon(cat, '')} {cat[:20]} ({cnt})"
            current_row.append(InlineKeyboardButton(
                text=label,
                callback_data=f"sv_cat:{supplier_id}:{cat}",
                style="primary",
            ))
            if len(current_row) == 2:
                rows.append(current_row)
                current_row = []
        if current_row:
            rows.append(current_row)

    # Categories pagination (always show if more than 1 page)
    if total_cat_pages > 1:
        nav: list[InlineKeyboardButton] = []

        # Previous
        if cat_page > 0:
            nav.append(InlineKeyboardButton(
                text=(chr(0x25C0) + (" Previous" if get_current_locale() == "en" else " السابق")),
                callback_data=f"sv_cats_page:{supplier_id}:{cat_page - 1}:{uncat_page}",
                style="primary",
            ))
        else:
            nav.append(InlineKeyboardButton(
                text=(chr(0x25C0) + (" Previous" if get_current_locale() == "en" else " السابق")),
                callback_data="noop",
                style="primary",
            ))

        # Page indicator
        nav.append(InlineKeyboardButton(
            text=f" {cat_page + 1}/{total_cat_pages}",
            callback_data="noop",
            style="primary",
        ))

        # Next
        if cat_page < total_cat_pages - 1:
            nav.append(InlineKeyboardButton(
                text=(chr(0x25B6) + ("Next " if get_current_locale() == "en" else "التالي ")),
                callback_data=f"sv_cats_page:{supplier_id}:{cat_page + 1}:{uncat_page}",
                style="primary",
            ))
        else:
            nav.append(InlineKeyboardButton(
                text=(chr(0x25B6) + ("Next " if get_current_locale() == "en" else "التالي ")),
                callback_data="noop",
                style="primary",
            ))

        rows.append(nav)

    # Uncategorized products (1 per row)
    for prod in uncat_products:
        stock = int(prod.stock or 0)
        available = prod.is_available and (prod.is_unlimited or stock > 0)

        if available:
            icon = _product_icon(prod.name or "", getattr(prod, "category", "") or "")
            stock_text = "" if prod.is_unlimited else str(stock)
            style = "success"
            suffix = f" ({stock_text})"
        else:
            icon = _product_icon(prod.name or "", getattr(prod, "category", "") or "")
            style = "danger"
            suffix = (" (Out of stock)" if get_current_locale() == "en" else " (نفدت)")

        name = prod.name or ""
        price = _fmt(prod.selling_price) if prod.selling_price else "?"

        rows.append([InlineKeyboardButton(
            text=f"{icon} {name}  {price}{suffix}",
            callback_data=f"sv_prod:{supplier_id}:{prod.id}",
            style=style,
        )])

    # Uncategorized pagination
    if total_uncat_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if uncat_page > 0:
            nav.append(InlineKeyboardButton(
                text=(chr(0x25C0) + (" Previous" if get_current_locale() == "en" else " السابق")),
                callback_data=f"sv_uncat_page:{supplier_id}:{cat_page}:{uncat_page - 1}",
                style="primary",
            ))
        nav.append(InlineKeyboardButton(
            text=f" {uncat_page + 1}/{total_uncat_pages}",
            callback_data="noop",
            style="primary",
        ))
        if uncat_page < total_uncat_pages - 1:
            nav.append(InlineKeyboardButton(
                text=(chr(0x25B6) + ("Next " if get_current_locale() == "en" else "التالي ")),
                callback_data=f"sv_uncat_page:{supplier_id}:{cat_page}:{uncat_page + 1}",
                style="primary",
            ))
        rows.append(nav)

    rows.append([InlineKeyboardButton(
        text=(chr(0x1F50D) + (" Search products" if get_current_locale() == "en" else " البحث في المنتجات")),
        callback_data=f"sv_search:{supplier_id}",
        style="primary",
    )])
    rows.append([InlineKeyboardButton(text=(chr(0x1F519) + (" Back" if get_current_locale() == "en" else " رجوع")), callback_data="shop", style="primary")])

    # ---- Text ----
    icon = supplier.icon_emoji or ""
    name = supplier.display_name or supplier.name
    if get_current_locale() == "en":
        name = _translate_source(name)

    lines = [f"{icon} <b>{name}</b>", ""]

    if page_cats:
        if total_cats > len(all_cats):
            lines.append((f" Categories ({len(all_cats)}  Page {cat_page + 1}/{total_cat_pages}):" if get_current_locale() == "en" else f" الفئات ({len(all_cats)}  صفحة {cat_page + 1}/{total_cat_pages}):"))
        else:
            lines.append((f" Categories ({len(all_cats)}):" if get_current_locale() == "en" else f" الفئات ({len(all_cats)}):"))

    if uncat_products:
        lines.append("")
        if total_uncat_pages > 1:
            lines.append((f" Uncategorized ({uncat_total})  Page {uncat_page + 1}/{total_uncat_pages}:" if get_current_locale() == "en" else f" بدون تصنيف ({uncat_total})  صفحة {uncat_page + 1}/{total_uncat_pages}:"))
        else:
            lines.append((f" Uncategorized ({uncat_total}):" if get_current_locale() == "en" else f" بدون تصنيف ({uncat_total}):"))

    text = NL.join(lines)
    return text, InlineKeyboardMarkup(inline_keyboard=rows)

@router.callback_query(F.data.startswith("shop_supplier_"))
async def supplier_categories_handler(call: CallbackQuery, state: FSMContext) -> None:
    """Show categories for a supplier (when callback is shop_supplier_<id>)."""
    await _safe_answer(call)

    # Ignore if this is a shop_supplier_<id> handled elsewhere
    parts = (call.data or "").split("_")
    if len(parts) < 3 or not parts[2].isdigit():
        return

    supplier_id = int(parts[2])
    # v59: suppliers with a folder tree open its root sections;
    # everyone else keeps the flat category list as before.
    from bot.misc.services.supplier_folders import has_folders as _has_folders
    async with Database().session() as _session:
        _foldered = await _has_folders(_session, supplier_id)
    if _foldered:
        text, kb = await _build_folder_view(supplier_id, 0, 0, 0)
    else:
        text, kb = await _build_categories_kb(supplier_id, cat_page=0, uncat_page=0)
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        await call.message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("sv_cats_page:"))
async def supplier_categories_page_handler(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)
    # Format: sv_cats_page:{sid}:{cat_page}:{uncat_page}
    try:
        parts = call.data.split(":")
        supplier_id = int(parts[1])
        cat_page = int(parts[2])
        uncat_page = int(parts[3]) if len(parts) > 3 else 0
    except (ValueError, IndexError, AttributeError):
        return
    text, kb = await _build_categories_kb(supplier_id, cat_page=cat_page, uncat_page=uncat_page)
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("sv_uncat_page:"))
async def supplier_uncat_page_handler(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)
    # Format: sv_uncat_page:{sid}:{cat_page}:{uncat_page}
    try:
        parts = call.data.split(":")
        supplier_id = int(parts[1])
        cat_page = int(parts[2])
        uncat_page = int(parts[3])
    except (ValueError, IndexError, AttributeError):
        return
    text, kb = await _build_categories_kb(supplier_id, cat_page=cat_page, uncat_page=uncat_page)
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        pass


# ============================================================
#  Products in a category
# ============================================================

async def _build_products_kb(supplier_id: int, category: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    async with Database().session() as session:
        supplier = await session.get(Supplier, supplier_id)
        if supplier is not None and getattr(supplier, "is_hidden", False):
            supplier = None  # v243: hidden supplier has no bot section
        if supplier is None:
            return (" Supplier not found." if get_current_locale() == "en" else " المورد غير موجود."), InlineKeyboardMarkup(inline_keyboard=[])

        # v232: supplier 8 fetches all candidates so a category change
        # in the second catalog moves products in/out correctly (and a
        # down second DB yields an empty category); others as before.
        if supplier_id == _SUPPLIER8_ID:
            result = await session.execute(
                select(SupplierProduct).where(
                    SupplierProduct.supplier_id == supplier_id,
                    SupplierProduct.is_visible == True, SupplierProduct.show_in_local == False, SupplierProduct.is_blocked == False,
                    SupplierProduct.is_available == True, or_(SupplierProduct.is_unlimited == True, SupplierProduct.stock > 0),  # v421 hide unavailable/zero-stock
                )
            )
        else:
            result = await session.execute(
                select(SupplierProduct)
                .where(
                    SupplierProduct.supplier_id == supplier_id,
                    SupplierProduct.category == category,
                    SupplierProduct.is_visible == True, SupplierProduct.show_in_local == False, SupplierProduct.is_blocked == False,
                    SupplierProduct.is_available == True, or_(SupplierProduct.is_unlimited == True, SupplierProduct.stock > 0),  # v421 hide unavailable/zero-stock
                )
                .order_by(SupplierProduct.is_available.desc(), SupplierProduct.selling_price.asc())
            )
        products = await _overlay_rows(session, result.scalars().all())
        products = [pr for pr in products
                    if pr.is_visible and not pr.show_in_local
                    and pr.category == category]
        products.sort(key=lambda pr: (not pr.is_available, _price_sort_key(pr)))

    if not products:
        text = NL.join([
            f" <b>{category}</b>",
            "",
            (" No products in this category." if get_current_locale() == "en" else " لا توجد منتجات في هذه الفئة."),
        ])
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(chr(0x1F519) + (" Back to categories" if get_current_locale() == "en" else " رجوع للفئات")), callback_data=f"shop_supplier_{supplier_id}", style="primary")],
        ])
        return text, kb

    total_pages = max(1, (len(products) + _PRODS_PER_PAGE - 1) // _PRODS_PER_PAGE)
    if page < 0:
        page = 0
    if page >= total_pages:
        page = total_pages - 1

    start = page * _PRODS_PER_PAGE
    page_prods = products[start:start + _PRODS_PER_PAGE]

    rows: list[list[InlineKeyboardButton]] = []
    for prod in page_prods:
        stock = int(prod.stock or 0)
        available = prod.is_available and (prod.is_unlimited or stock > 0)

        if available:
            icon = _product_icon(prod.name or "", getattr(prod, "category", "") or "")
            if prod.is_unlimited:
                stock_text = ""
            else:
                stock_text = f"{stock}"
            style = "success"
            suffix = f" ({stock_text})"
        else:
            icon = _product_icon(prod.name or "", getattr(prod, "category", "") or "")
            style = "danger"
            suffix = (" (Out of stock)" if get_current_locale() == "en" else " (نفدت)")

        name = prod.name or ""[:35]
        price = _fmt(prod.selling_price) if prod.selling_price else "?"
        text = f"{icon} {name}  {price}{suffix}"

        rows.append([InlineKeyboardButton(
            text=text,
            callback_data=f"sv_prod:{supplier_id}:{prod.id}",
            style=style,
        )])

    # Pagination (only if more than one page)
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(
                text=(chr(0x25C0) + (" Previous" if get_current_locale() == "en" else " السابق")),
                callback_data=f"sv_prods_page:{supplier_id}:{category}:{page - 1}",
                style="primary",
            ))
        nav.append(InlineKeyboardButton(
            text=f" {page + 1}/{total_pages}",
            callback_data="noop",
            style="primary",
        ))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(
                text=(chr(0x25B6) + ("Next " if get_current_locale() == "en" else "التالي ")),
                callback_data=f"sv_prods_page:{supplier_id}:{category}:{page + 1}",
                style="primary",
            ))
        rows.append(nav)

    rows.append([InlineKeyboardButton(text=(chr(0x1F519) + (" Back to categories" if get_current_locale() == "en" else " رجوع للفئات")), callback_data=f"shop_supplier_{supplier_id}", style="primary")])

    text = NL.join([
        f" <b>{category}</b>",
        "",
        (f" {len(products)} products  Page {page + 1}/{total_pages}" if get_current_locale() == "en" else f" {len(products)} منتج  الصفحة {page + 1}/{total_pages}"),
    ])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("sv_cat:"))
async def supplier_category_products_handler(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)
    # Format: sv_cat:{sid}:{category}
    try:
        parts = call.data.split(":", 2)
        supplier_id = int(parts[1])
        category = parts[2]
    except (ValueError, IndexError, AttributeError):
        return
    text, kb = await _build_products_kb(supplier_id, category, page=0)
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("sv_prods_page:"))
async def supplier_products_page_handler(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)
    # Format: sv_prods_page:{sid}:{category}:{page}
    try:
        parts = call.data.split(":", 3)
        supplier_id = int(parts[1])
        category = parts[2]
        page = int(parts[3])
    except (ValueError, IndexError, AttributeError):
        return
    text, kb = await _build_products_kb(supplier_id, category, page=page)
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest:
        pass


# ============================================================
#  Product details
# ============================================================

@router.callback_query(F.data.startswith("sv_prod:"))
async def supplier_product_detail_handler(call: CallbackQuery, state: FSMContext) -> None:
    await _safe_answer(call)
    # Format: sv_prod:{sid}:{product_id}
    try:
        _, sid_s, pid_s = call.data.split(":")
        supplier_id = int(sid_s)
        product_id = int(pid_s)
    except (ValueError, AttributeError):
        return

    async with Database().session() as session:
        prod = await session.get(SupplierProduct, product_id)
        if prod is None or prod.supplier_id != supplier_id:
            await call.answer(" Product not found." if get_current_locale() == "en" else " المنتج غير موجود.", show_alert=True)
            return
        # v232: display fields from the second catalog for supplier 8;
        # None (hidden / second DB down) reads as not found.
        prod = await _overlay_single(session, prod)
        if prod is None:
            await call.answer(" Product not found." if get_current_locale() == "en" else " المنتج غير موجود.", show_alert=True)
            return
        # v243: blocked, or hidden-supplier product not moved to
        # featured, never opens in the bot.
        _sup = await session.get(Supplier, supplier_id)
        try:
            from bot.misc.services.blocklist import product_is_blocked
            _blocked = product_is_blocked(prod)
        except Exception:
            _blocked = bool(getattr(prod, "is_blocked", False))
        if _blocked or (_sup is not None
                        and getattr(_sup, "is_hidden", False)
                        and not getattr(prod, "show_in_local", False)):
            await call.answer(" Product not found." if get_current_locale() == "en" else " المنتج غير موجود.", show_alert=True)
            return

    name = prod.name or ""
    price = _fmt(prod.selling_price) if prod.selling_price else "?"
    available = prod.is_available and (prod.is_unlimited or (prod.stock or 0) > 0)

    if available:
        stock_text = ("Unlimited" if get_current_locale() == "en" else "غير محدود") if prod.is_unlimited else str(prod.stock or 0)
        status = (f" <b>Available</b> (Stock: {stock_text})" if get_current_locale() == "en" else f" <b>متوفر</b> (المخزون: {stock_text})")
    else:
        status = (" <b>Out of stock</b>" if get_current_locale() == "en" else " <b>نفدت الكمية</b>")

    desc = (prod.description or "").strip()
    if len(desc) > 500:
        desc = desc[:500] + "..."
    # v69: boost services may take minutes to 24h; say so in the bot
    # detail only (site description stays as synced).
    if str(getattr(prod, "external_id", "") or "").startswith("smm-"):
        notice = (
            "⏳ Important: your order usually starts within minutes, "
            "but completion may take up to 24 hours depending on load. "
            "Please do not repeat the order for the same link while it "
            "is being processed."
            if get_current_locale() == "en" else
            "⏳ ملاحظة مهمة: يبدأ تنفيذ الطلب عادة خلال دقائق، وقد "
            "يستغرق اكتماله حتى 24 ساعة حسب ضغط الطلبات وحالة "
            "الخدمة. يرجى عدم تكرار الطلب على نفس الرابط أثناء التنفيذ."
        )
        desc = (desc + "\n\n" if desc else "") + notice

    lines = [
        f" <b>{name}</b>",
        "",
    ]
    if desc:
        lines.append(f" {desc}")
        lines.append("")
    price_block = await format_price_arabic_async(prod.selling_price or 0)
    if get_current_locale() == "en":
        price_block = price_block.replace("السعر:", "Price:").replace("ريال سعودي", "Saudi riyals").replace("ريال يمني", "Yemeni riyals")
    lines.append(price_block)
    lines.append(f" {status}")

    text = NL.join(lines)

    # Back destination: local list if transferred, else supplier category/main
    if getattr(prod, "show_in_local", False) and (
            "جاهز" in (prod.category or "")
            or str(prod.external_id or "").startswith("sms-")):
        back_cb = ("local_main:sms2:0"
                   if "جاهز" in (prod.category or "")
                   else "local_main:sms1:0")
    elif getattr(prod, "show_in_local", False):
        back_cb = "shop_local"
    elif getattr(prod, "folder_id", None):
        back_cb = f"svf:{supplier_id}:{prod.folder_id}:0:0"
    elif prod.category and prod.category.strip():
        back_cb = f"sv_cat:{supplier_id}:{prod.category}"
    else:
        back_cb = f"shop_supplier_{supplier_id}"

    if available:
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(" Buy now" if get_current_locale() == "en" else " شراء الآن"), callback_data=f"sv_buy:{supplier_id}:{product_id}", style="success")],
            [InlineKeyboardButton(text=(chr(0x1F519) + (" Back" if get_current_locale() == "en" else " رجوع")), callback_data=back_cb, style="primary")],
        ])
    else:
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(chr(0x1F519) + (" Back" if get_current_locale() == "en" else " رجوع")), callback_data=back_cb, style="primary")],
        ])

    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "noop")
async def noop_handler(call: CallbackQuery) -> None:
    await _safe_answer(call)




@router.callback_query(F.data.startswith("sv_search:"))
async def supplier_search_start_handler(call: CallbackQuery, state: FSMContext) -> None:
    """Start search  ask for query."""
    await _safe_answer(call)

    try:
        supplier_id = int(call.data.split(":")[1])
    except (ValueError, IndexError, AttributeError):
        return

    async with Database().session() as session:
        supplier = await session.get(Supplier, supplier_id)
        if supplier is not None and getattr(supplier, "is_hidden", False):
            supplier = None  # v243: hidden supplier has no bot section
        if supplier is None:
            await call.answer(" Supplier not found." if get_current_locale() == "en" else " المورد غير موجود.", show_alert=True)
            return

    name = supplier.display_name or supplier.name
    display_name = _translate_source(name) if get_current_locale() == "en" else name

    await state.update_data(search_supplier_id=supplier_id)
    await state.set_state(SupplierSearch.waiting_query)

    text = NL.join([
        (f" <b>Search in {display_name}</b>" if get_current_locale() == "en" else f" <b>البحث في {name}</b>"),
        "",
        (" <b>Send a word to search for:</b>" if get_current_locale() == "en" else " <b>أرسل كلمة للبحث عنها:</b>"),
        "",
        "<i>مثال: Netflix, ChatGPT, Adobe, VPN...</i>",
        "",
        (" To cancel, send: <code>/cancel</code>" if get_current_locale() == "en" else " للإلغاء أرسل: <code>/cancel</code>"),
    ])

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=(" Cancel" if get_current_locale() == "en" else " إلغاء"),
            callback_data=f"shop_supplier_{supplier_id}",
            style="danger",
        )],
    ])

    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=markup)
    except TelegramBadRequest:
        await call.message.answer(text, parse_mode="HTML", reply_markup=markup)


@router.message(SupplierSearch.waiting_query, F.text)
async def supplier_search_message_handler(message: Message, state: FSMContext) -> None:
    """Receive query, show results."""
    query = (message.text or "").strip()

    if query == "/cancel":
        await state.clear()
        await message.answer(" Cancelled." if get_current_locale() == "en" else " تم الإلغاء.")
        return

    if len(query) < 2:
        await message.answer(" The word is too short. Send a longer word." if get_current_locale() == "en" else " الكلمة قصيرة جداً. أرسل كلمة أطول.")
        return

    if len(query) > 50:
        await message.answer(" The word is too long (max 50 characters)." if get_current_locale() == "en" else " الكلمة طويلة جداً (الحد 50 حرف).")
        return

    data = await state.get_data()
    supplier_id = data.get("search_supplier_id")

    if not supplier_id:
        await message.answer(" Session expired." if get_current_locale() == "en" else " انتهت الجلسة.")
        await state.clear()
        return

    await state.clear()

    from sqlalchemy import func as sa_func

    async with Database().session() as session:
        # v232: supplier 8 searches the overlaid (second-catalog) names;
        # others keep the SQL name search, then overlay for display.
        if supplier_id == _SUPPLIER8_ID:
            result = await session.execute(
                select(SupplierProduct).where(
                    SupplierProduct.supplier_id == supplier_id,
                    SupplierProduct.is_visible == True, SupplierProduct.show_in_local == False, SupplierProduct.is_blocked == False,
                    SupplierProduct.is_available == True, or_(SupplierProduct.is_unlimited == True, SupplierProduct.stock > 0),  # v421 hide unavailable/zero-stock
                )
            )
            products = await _overlay_rows(session, result.scalars().all())
            _q = query.lower()
            products = [pr for pr in products
                        if pr.is_visible and not pr.show_in_local
                        and _q in (pr.name or "").lower()]
            products.sort(key=lambda pr: (not pr.is_available,
                                          -int(pr.stock or 0),
                                          _price_sort_key(pr)))
            products = products[:30]
        else:
            result = await session.execute(
                select(SupplierProduct)
                .where(
                    SupplierProduct.supplier_id == supplier_id,
                    SupplierProduct.is_visible == True, SupplierProduct.show_in_local == False, SupplierProduct.is_blocked == False,
                    SupplierProduct.is_available == True, or_(SupplierProduct.is_unlimited == True, SupplierProduct.stock > 0),  # v421 hide unavailable/zero-stock
                    sa_func.lower(SupplierProduct.name).like(f"%{query.lower()}%"),
                )
                .order_by(
                    SupplierProduct.is_available.desc(),
                    SupplierProduct.stock.desc(),
                    SupplierProduct.selling_price.asc(),
                )
                .limit(30)
            )
            products = await _overlay_rows(session, result.scalars().all())
            products = [pr for pr in products
                        if pr.is_visible and not pr.show_in_local]

    if not products:
        text = NL.join([
            (f" <b>Search for: {query}</b>" if get_current_locale() == "en" else f" <b>البحث عن: {query}</b>"),
            "",
            (" No results found." if get_current_locale() == "en" else " لا توجد نتائج."),
            (" Try another word." if get_current_locale() == "en" else " جرّب كلمة أخرى."),
        ])
        markup = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=(chr(0x1F50D) + (" New search" if get_current_locale() == "en" else " بحث جديد")), callback_data=f"sv_search:{supplier_id}", style="primary")],
            [InlineKeyboardButton(text=(chr(0x1F519) + (" Back" if get_current_locale() == "en" else " رجوع")), callback_data=f"shop_supplier_{supplier_id}", style="primary")],
        ])
        await message.answer(text, parse_mode="HTML", reply_markup=markup)
        return

    rows: list[list[InlineKeyboardButton]] = []
    for prod in products:
        stock = int(prod.stock or 0)
        available = prod.is_available and (prod.is_unlimited or stock > 0)

        if available:
            icon = _product_icon(prod.name or "", getattr(prod, "category", "") or "")
            stock_text = "" if prod.is_unlimited else str(stock)
            style = "success"
            suffix = f" ({stock_text})"
        else:
            icon = _product_icon(prod.name or "", getattr(prod, "category", "") or "")
            style = "danger"
            suffix = (" (Out of stock)" if get_current_locale() == "en" else " (نفدت)")

        name = prod.name or ""[:35]
        price = _fmt(prod.selling_price) if prod.selling_price else "?"

        rows.append([InlineKeyboardButton(
            text=f"{icon} {name}  {price}{suffix}",
            callback_data=f"sv_prod:{supplier_id}:{prod.id}",
            style=style,
        )])

    rows.append([InlineKeyboardButton(
        text=(chr(0x1F50D) + (" New search" if get_current_locale() == "en" else " بحث جديد")),
        callback_data=f"sv_search:{supplier_id}",
        style="primary",
    )])
    rows.append([InlineKeyboardButton(
        text=(chr(0x1F519) + (" Back" if get_current_locale() == "en" else " رجوع")),
        callback_data=f"shop_supplier_{supplier_id}",
        style="primary",
    )])

    text = NL.join([
        (f" <b>Search for: {query}</b>" if get_current_locale() == "en" else f" <b>البحث عن: {query}</b>"),
        "",
        (f" Found <b>{len(products)}</b> result(s):" if get_current_locale() == "en" else f" تم إيجاد <b>{len(products)}</b> نتيجة:"),
    ])

    await message.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.message(SupplierSearch.waiting_query)
async def supplier_search_wrong_type_handler(message: Message, state: FSMContext) -> None:
    """Handle non-text during search."""
    await message.answer(" Please send a text search word." if get_current_locale() == "en" else " الرجاء إرسال كلمة بحث نصية.")

