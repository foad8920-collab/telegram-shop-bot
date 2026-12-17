"""Supplier folder browser for the bot (v59, Bot Rise first).

Dedicated handler so the flat category browser and the purchase flow
stay untouched: folder buttons walk the tree, and choosing a product
goes to the existing sv_prod:{sid}:{id} detail/buy handler as-is.

Callbacks (short, well under Telegram's 64-byte limit):
    svf:{sid}:{folder_id}:{folder_page}:{product_page}
folder_id 0 is the supplier root (its main sections).
Registered on the supplier_products router from that module, so no
extra router registration file is needed.
"""
from __future__ import annotations

import html
import logging
from decimal import Decimal

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from bot.database.main import Database
from bot.database.models.main import Supplier
from bot.i18n import get_current_locale
from bot.misc.services.supplier_folders import (
    ancestors_of,
    children_of,
    folder_products,
    load_tree,
    paginate,
)

logger = logging.getLogger(__name__)
NL = chr(10)
_FOLDERS_PER_PAGE = 16
_PRODS_PER_PAGE = 10


def folder_cb(supplier_id: int, folder_id: int,
              folder_page: int = 0, product_page: int = 0) -> str:
    return f"svf:{supplier_id}:{folder_id}:{folder_page}:{product_page}"


def parse_folder_cb(data: str) -> tuple:
    """(supplier_id, folder_id, folder_page, product_page)."""
    parts = (data or "").split(":")
    if len(parts) != 5 or parts[0] != "svf":
        raise ValueError("bad folder callback")
    return int(parts[1]), int(parts[2]), int(parts[3]), int(parts[4])


def fmt_price(value) -> str:
    """Price label keeping sub-cent precision (SMM/SMS) readable."""
    try:
        price = Decimal(str(value))
    except Exception:
        return f"{value}$"
    if price <= 0:
        return "?"
    if price >= Decimal("0.01"):
        return f"{price.quantize(Decimal('0.01'))}$"
    text = f"{price.quantize(Decimal('0.000001')):.6f}".rstrip("0").rstrip(".")
    return f"{text}$"


def _en() -> bool:
    return get_current_locale() == "en"


async def build_folder_view(supplier_id: int, folder_id: int = 0,
                            folder_page: int = 0,
                            product_page: int = 0) -> tuple:
    """(text, keyboard) for one folder (0 = supplier root sections)."""
    async with Database().session() as session:
        supplier = await session.get(Supplier, supplier_id)
        if supplier is None:
            return (
                " Supplier not found." if _en() else " المورد غير موجود.",
                InlineKeyboardMarkup(inline_keyboard=[]),
            )
        folders, totals, _direct = await load_tree(session, supplier_id)
        by_id = {f.id: f for f in folders}
        current = by_id.get(folder_id) if folder_id else None
        if folder_id and current is None:
            # Folder hidden/deleted since the button was sent: root.
            folder_id = 0
            folder_page = product_page = 0

        children = children_of(folders, folder_id or None)
        # Hide empty branches (no visible products anywhere below).
        children = [c for c in children if totals.get(c.id, 0) > 0]
        page_children, folder_page, folder_pages = paginate(
            children, folder_page, _FOLDERS_PER_PAGE)

        # v63 fix: capture the requested page BEFORE the defaults line
        # below resets product_page to 0. That reset overwrote the
        # Next-button page, so folder_products always queried page 0
        # and Telegram rejected the identical edit (not modified).
        _requested_page = product_page
        products, product_page, product_pages, product_total = [], 0, 1, 0
        if folder_id:
            products, product_page, product_pages, product_total = \
                await folder_products(
                    session, supplier_id, folder_id,
                    _requested_page, _PRODS_PER_PAGE)
            logger.info(
                "Folder page diag: supplier=%s folder=%s "
                "requested_page=%s returned_page=%s total_pages=%s "
                "total=%s first_ids=%s",
                supplier_id, folder_id, _requested_page, product_page,
                product_pages, product_total,
                [p.id for p in products[:2]])

    rows: list = []

    # Sub-folders, 2 per row, with subtree product counts.
    row: list = []
    for child in page_children:
        icon = child.icon or chr(0x1F4C1)
        label = f"{icon} {child.name} ({totals.get(child.id, 0)})"
        row.append(InlineKeyboardButton(
            text=label[:60],
            callback_data=folder_cb(supplier_id, child.id),
            style="primary",
        ))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)

    if folder_pages > 1:
        rows.append(_nav_row(
            supplier_id, folder_id, folder_page, folder_pages,
            product_page, folders_nav=True))

    # Products directly in this folder, 1 per row.
    for prod in products:
        stock = int(prod.stock or 0)
        available = prod.is_available and (prod.is_unlimited or stock > 0)
        if available:
            suffix = "" if prod.is_unlimited else f" ({stock})"
            style = "success"
        else:
            suffix = " (Out of stock)" if _en() else " (نفدت)"
            style = "danger"
        rows.append([InlineKeyboardButton(
            text=f"{prod.name or ''}  {fmt_price(prod.selling_price)}{suffix}"[:80],
            callback_data=f"sv_prod:{supplier_id}:{prod.id}",
            style=style,
        )])

    if product_pages > 1:
        rows.append(_nav_row(
            supplier_id, folder_id, product_page, product_pages,
            folder_page, folders_nav=False))

    rows.append([InlineKeyboardButton(
        text=chr(0x1F50D) + (" Search products" if _en() else " البحث في المنتجات"),
        callback_data=f"sv_search:{supplier_id}",
        style="primary",
    )])

    if folder_id and current is not None:
        parent_id = current.parent_id or 0
        rows.append([InlineKeyboardButton(
            text=chr(0x1F519) + (" Back" if _en() else " رجوع"),
            callback_data=folder_cb(supplier_id, parent_id),
            style="primary",
        )])
    else:
        rows.append([InlineKeyboardButton(
            text=chr(0x1F519) + (" Back" if _en() else " رجوع"),
            callback_data="shop",
            style="primary",
        )])

    # ---- Text ----
    if folder_id and current is not None:
        chain = ancestors_of(folders, folder_id)
        title = " / ".join(html.escape(str(f.name or "")) for f in chain)
        lines = [f"{chr(0x1F4C1)} <b>{title}</b>", ""]
        if children:
            lines.append(
                f" {len(children)} sections" if _en()
                else f" {len(children)} قسم")
        if product_total:
            lines.append(
                f" {product_total} products  Page {product_page + 1}/{product_pages}"
                if _en() else
                f" {product_total} منتج  الصفحة {product_page + 1}/{product_pages}")
        if not children and not product_total:
            lines.append(
                " No products here yet." if _en()
                else " لا توجد منتجات هنا بعد.")
    else:
        icon = supplier.icon_emoji or ""
        name = supplier.display_name or supplier.name
        lines = [
            f"{icon} <b>{html.escape(str(name or ''))}</b>",
            "",
            (" Choose a section:" if _en() else " اختر القسم:"),
        ]

    return NL.join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _nav_row(supplier_id, folder_id, page, total_pages, other_page,
             folders_nav: bool) -> list:
    def cb(target_page):
        if folders_nav:
            return folder_cb(supplier_id, folder_id, target_page, other_page)
        return folder_cb(supplier_id, folder_id, other_page, target_page)

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(
            text=chr(0x25C0) + (" Previous" if _en() else " السابق"),
            callback_data=cb(page - 1), style="primary"))
    nav.append(InlineKeyboardButton(
        text=f" {page + 1}/{total_pages}",
        callback_data="noop", style="primary"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton(
            text=chr(0x25B6) + ("Next " if _en() else "التالي "),
            callback_data=cb(page + 1), style="primary"))
    return nav


def register_folder_handlers(router) -> None:
    """Attach the folder callback to the supplier_products router."""

    @router.callback_query(F.data.startswith("svf:"))
    async def supplier_folder_handler(call: CallbackQuery) -> None:
        # v62 diagnostics: the Next button appeared dead with nothing in
        # the log, because edit failures were swallowed silently below.
        # Log every step so one press tells us where it stops.
        logger.info("Folder callback received: data=%r", call.data)
        try:
            await call.answer()
        except TelegramBadRequest as exc:
            logger.warning(
                "Folder callback answer failed: data=%r error=%s",
                call.data, exc)
        try:
            supplier_id, folder_id, folder_page, product_page = \
                parse_folder_cb(call.data or "")
        except (ValueError, AttributeError) as exc:
            logger.warning(
                "Folder callback parse failed: data=%r error=%s",
                call.data, exc)
            return
        logger.info(
            "Folder callback parsed: supplier=%s folder=%s "
            "folder_page=%s product_page=%s",
            supplier_id, folder_id, folder_page, product_page)
        try:
            text, kb = await build_folder_view(
                supplier_id, folder_id, folder_page, product_page)
        except Exception:
            logger.exception(
                "Folder view build failed: supplier=%s folder=%s "
                "folder_page=%s product_page=%s",
                supplier_id, folder_id, folder_page, product_page)
            return
        try:
            await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
            logger.info(
                "Folder view edited OK: supplier=%s folder=%s "
                "folder_page=%s product_page=%s text_len=%s rows=%s",
                supplier_id, folder_id, folder_page, product_page,
                len(text), len(kb.inline_keyboard))
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                # Same view re-pressed: expected, stay quiet (v81).
                logger.debug("Folder view unchanged: supplier=%s folder=%s",
                             supplier_id, folder_id)
                return
            logger.warning(
                "Folder view edit failed: supplier=%s folder=%s "
                "folder_page=%s product_page=%s text_len=%s rows=%s "
                "error=%s",
                supplier_id, folder_id, folder_page, product_page,
                len(text), len(kb.inline_keyboard), exc)
