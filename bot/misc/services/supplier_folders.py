"""Supplier folder tree queries (v59, Bot Rise first).

Shared by the bot folder browser now and the shop folder pages later,
so both surfaces walk the same tree. Logical separation only:
products stay in supplier_products, isolated by supplier_id, and each
product points at its folder through folder_id. Suppliers without
folders are untouched: has_folders() is False and callers keep their
flat category view.

Visibility rules mirror the flat browser: a folder shows only when
is_visible, and counts/products include only visible products that
are not transferred to the local list (show_in_local is False).
"""
from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import func, or_, select

logger = logging.getLogger(__name__)

from bot.database.models.main import SupplierFolder, SupplierProduct


# ============================================================
#  Pure tree helpers (unit-tested by the patch sim)
# ============================================================

def subtree_counts(folders: list, direct_counts: dict) -> dict:
    """folder_id -> visible product count in its whole subtree.

    folders: objects/dicts with id and parent_id. direct_counts:
    folder_id -> products directly in that folder.
    """
    children: dict = {}
    ids = []
    for f in folders:
        fid = f["id"] if isinstance(f, dict) else f.id
        pid = f["parent_id"] if isinstance(f, dict) else f.parent_id
        ids.append(fid)
        children.setdefault(pid, []).append(fid)

    totals: dict = {}

    def walk(fid, seen):
        if fid in totals:
            return totals[fid]
        if fid in seen:  # corrupt cycle guard: count direct only
            return int(direct_counts.get(fid, 0))
        seen = seen | {fid}
        total = int(direct_counts.get(fid, 0))
        for child in children.get(fid, []):
            total += walk(child, seen)
        totals[fid] = total
        return total

    for fid in ids:
        walk(fid, frozenset())
    return totals


def children_of(folders: list, parent_id: Optional[int]) -> list:
    """Direct children of parent_id (None = root sections), sorted."""
    out = [
        f for f in folders
        if (f["parent_id"] if isinstance(f, dict) else f.parent_id) == parent_id
    ]
    out.sort(key=lambda f: (
        (f["sort_order"] if isinstance(f, dict) else f.sort_order) or 0,
        str(f["name"] if isinstance(f, dict) else f.name or ""),
    ))
    return out


def ancestors_of(folders: list, folder_id: int) -> list:
    """Chain from root section down to folder_id (inclusive)."""
    by_id = {}
    for f in folders:
        fid = f["id"] if isinstance(f, dict) else f.id
        by_id[fid] = f
    chain = []
    seen = set()
    current = by_id.get(folder_id)
    while current is not None:
        cid = current["id"] if isinstance(current, dict) else current.id
        if cid in seen:
            break
        seen.add(cid)
        chain.append(current)
        pid = current["parent_id"] if isinstance(current, dict) else current.parent_id
        current = by_id.get(pid) if pid is not None else None
    chain.reverse()
    return chain


def paginate(items: list, page: int, per_page: int) -> tuple:
    """(page_items, page, total_pages) with page clamped in range."""
    total_pages = max(1, (len(items) + per_page - 1) // per_page)
    page = min(max(0, page), total_pages - 1)
    start = page * per_page
    return items[start:start + per_page], page, total_pages


# ============================================================
#  Queries
# ============================================================

async def has_folders(session, supplier_id: int) -> bool:
    row = (await session.execute(
        select(SupplierFolder.id)
        .where(
            SupplierFolder.supplier_id == supplier_id,
            SupplierFolder.is_visible == True,  # noqa: E712
        )
        .limit(1)
    )).first()
    return row is not None


async def load_tree(session, supplier_id: int) -> tuple:
    """(visible folders, subtree counts, direct counts) in 2 queries."""
    folders = list((await session.execute(
        select(SupplierFolder)
        .where(
            SupplierFolder.supplier_id == supplier_id,
            SupplierFolder.is_visible == True,  # noqa: E712
        )
        .order_by(SupplierFolder.sort_order, SupplierFolder.name)
    )).scalars().all())

    direct: dict = {}
    if folders:
        rows = (await session.execute(
            select(SupplierProduct.folder_id, func.count(SupplierProduct.id))
            .where(
                SupplierProduct.supplier_id == supplier_id,
                SupplierProduct.is_visible == True,  # noqa: E712
                SupplierProduct.show_in_local == False,  # noqa: E712
                # v304: count only sellable offers, matching
                # folder_products, so a country folder with no
                # real offer hides instead of opening empty, and
                # returns by itself when offers come back.
                SupplierProduct.selling_price > 0,
                SupplierProduct.is_available == True,  # noqa: E712 v421
                or_(SupplierProduct.is_unlimited == True,  # noqa: E712
                    SupplierProduct.stock > 0),
                SupplierProduct.folder_id.isnot(None),
            )
            .group_by(SupplierProduct.folder_id)
        )).all()
        direct = {int(fid): int(cnt) for fid, cnt in rows if fid is not None}
        if supplier_id == 8 and direct:
            from bot.misc.services.supplier8_catalog import (
                is_enabled, ping_catalog)
            if await is_enabled(session) and not await ping_catalog():
                direct = {}

    return folders, subtree_counts(folders, direct), direct


async def folder_products(session, supplier_id: int, folder_id,
                          page: int, per_page: int,
                          q: str = "") -> tuple:
    """(products page, page, total_pages, total) for one folder.

    v74: folder_id may be one id or a list of ids (same-name
    duplicate folders merged in display), and q filters product
    names inside the folder. Counts stay exact for both.
    """
    folder_ids = (
        list(folder_id)
        if isinstance(folder_id, (list, tuple, set))
        else [folder_id]
    )
    base_where = [
        SupplierProduct.supplier_id == supplier_id,
        SupplierProduct.folder_id.in_(folder_ids),
        SupplierProduct.is_visible == True,  # noqa: E712
        SupplierProduct.show_in_local == False,  # noqa: E712
        # v73: zero-price products are hidden on the site (v71), so
        # they must not inflate the folder pagination total either.
        SupplierProduct.selling_price > 0,
        SupplierProduct.is_available == True,  # noqa: E712 v421
        or_(SupplierProduct.is_unlimited == True,  # noqa: E712
            SupplierProduct.stock > 0),
    ]
    q = (q or "").strip()
    if q:
        like = "%" + q.replace("\\", "\\\\").replace(
            "%", "\\%").replace("_", "\\_") + "%"
        base_where.append(
            SupplierProduct.name.ilike(like, escape="\\"))
    total = int((await session.execute(
        select(func.count(SupplierProduct.id)).where(*base_where)
    )).scalar() or 0)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(0, page), total_pages - 1)
    products = list((await session.execute(
        select(SupplierProduct)
        .where(*base_where)
        .order_by(
            SupplierProduct.is_available.desc(),
            SupplierProduct.selling_price.asc(),
            SupplierProduct.id.asc(),
        )
        .offset(page * per_page)
        .limit(per_page)
    )).scalars().all())
    # v63 diagnostics: see handler Folder page diag. Log the clamped
    # page/offset actually queried and the first product ids returned.
    logger.info(
        "Folder products diag: supplier=%s folder=%s page=%s "
        "per_page=%s offset=%s total_pages=%s total=%s first_ids=%s",
        supplier_id, folder_id, page, per_page, page * per_page,
        total_pages, total, [p.id for p in products[:2]])
    # v232: supplier-8 values from its catalog DB when enabled;
    # catalog down hides supplier 8 alone (empty page, no error).
    from bot.misc.services.supplier8_catalog import overlay_products
    products = [p for p in await overlay_products(products, session)
                if p.is_available
                and (p.is_unlimited or (p.stock or 0) > 0)]  # v421
    if supplier_id == 8 and total and not products:
        total, total_pages, page = 0, 1, 0
    return products, page, total_pages, total
