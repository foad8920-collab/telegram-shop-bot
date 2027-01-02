"""Supplier sync service  fetch products from external APIs."""
from __future__ import annotations

import asyncio
import gc
import logging
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import and_, or_, select, text, update

from bot.database.main import Database
from bot.database.models.main import (
    Supplier, SupplierProduct, SupplierPricingRule,
    SupplierCategoryMarkup, SupplierPriceOverride,
    SupplierSyncLog,
)


logger = logging.getLogger(__name__)

# v82: one supplier sync at a time process-wide; overlapping heavy
# syncs OOM the 512MB Render instance (live 2026-12-17).
_SYNC_LOCK = asyncio.Lock()

# v231 supplier-8 isolation hardening (stage 1-2): structural
# duplicate prevention + sync jump cap + circuit breaker.
# The catalog itself is NOT moved yet and nothing is deleted;
# a breached cap stops only this sync and keeps the saved
# catalog selling, so the shop never opens broken.
_V231_MAX_INCOMING = 10000
_V231_MAX_NEW_PER_SYNC = 5000
_V231_ROW_ALERT_THRESHOLD = 6000


def _v231_jump_decision(existing_total: int, incoming_distinct: int,
                        new_ids: int) -> tuple:
    """(allow, reason) for one supplier-8 sync fetch."""
    if incoming_distinct > _V231_MAX_INCOMING:
        return False, (
            f"incoming {incoming_distinct} exceeds cap "
            f"{_V231_MAX_INCOMING}")
    if new_ids > _V231_MAX_NEW_PER_SYNC:
        return False, (
            f"{new_ids} new products in one sync exceeds cap "
            f"{_V231_MAX_NEW_PER_SYNC} (existing {existing_total})")
    return True, ""


async def _v231_ensure_unique_index(bot=None) -> bool:
    """Unique (supplier_id, external_id) index, created once.

    Verified live 2026-12-28: zero duplicate groups across all
    suppliers, so creation cannot break on current data. If it
    ever fails (duplicates appeared), alert monitoring and let
    the sync continue under the jump cap instead of breaking
    the shop.
    """
    try:
        async with Database().session() as session:
            await session.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "uq_supplier_products_supplier_external "
                "ON supplier_products (supplier_id, external_id) "
                "WHERE external_id IS NOT NULL AND external_id <> ''"))
            await session.commit()
        return True
    except Exception as e:
        logger.warning("v231 unique index ensure failed: %s", e)
        await _send_supplier_monitoring_alert(bot, (
            "⚠️ v231: تعذر إنشاء فهرس منع مكررات منتجات الموردين "
            f"({e}). المزامنة مستمرة تحت سقف القفزة، راجع المكررات."))
        return False


# ============================================================
#  Helpers
# ============================================================

def _to_decimal(value: Any, default: Decimal = Decimal("0")) -> Decimal:
    """Best-effort convert any value to Decimal."""
    if value is None:
        return default
    try:
        return Decimal(str(value))
    except Exception:
        return default


def _extract_image_url(product: dict) -> Optional[str]:
    """v73: supplier product image URL, or None.

    Checks the normalized dict then its raw payload. Only http(s)
    URLs count; anything else (emoji, icon names, relative paths)
    is ignored so a bad value never replaces a good stored image.
    """
    if not isinstance(product, dict):
        return None
    sources = [product]
    raw = product.get("raw") or product.get("raw_data")
    if isinstance(raw, dict):
        sources.append(raw)
    for src in sources:
        for key in ("image_url", "image", "photo", "thumbnail",
                    "picture", "img", "icon_url", "logo_url"):
            value = src.get(key)
            if isinstance(value, str) and value.startswith(
                    ("http://", "https://")):
                return value.strip()[:500]
    return None


def _extract_category(product: dict) -> Optional[str]:
    """Extract a category name from various formats."""
    cat = product.get("category")
    if isinstance(cat, dict):
        return str(cat.get("name") or cat.get("id") or "").strip() or None
    if isinstance(cat, str) and cat.strip():
        return cat.strip()
    name = product.get("category_name")
    if name:
        return str(name).strip()
    cid = product.get("category_id")
    if cid is not None:
        return str(cid)
    return None


def _extract_cost_price(product: dict) -> Decimal:
    """Extract cost price from various field names (supports Pandora's unit_price)."""
    for key in ("price", "supplier_price", "cost_price", "cost", "unit_price", "base_price"):
        if key in product and product[key] is not None:
            return _to_decimal(product[key])
    return Decimal("0")


def _extract_stock(product: dict) -> int:
    """Extract stock from various field names (Pandora uses available_stock)."""
    for key in ("stock", "available_stock", "quantity", "count", "remaining"):
        if key in product and product[key] is not None:
            try:
                return int(product[key])
            except (ValueError, TypeError):
                continue
    return 0


def _is_unlimited_stock(product: dict) -> bool:
    """Best-effort check for unlimited stock."""
    if product.get("is_unlimited") or product.get("unlimited"):
        return True
    stock = _extract_stock(product)
    # Pandora: very large stock  treat as unlimited
    if stock >= 999999:
        return True
    return False


_CURRENCY_DIFF_COLUMN_ENSURED = False


async def ensure_supplier_currency_diff_column() -> None:
    """Create suppliers.currency_diff_percent if missing (v26.8).

    Idempotent (ADD COLUMN IF NOT EXISTS); runs once per process.
    The admin panel and the sync both read this column, so it must exist
    before either touches Supplier.
    """
    global _CURRENCY_DIFF_COLUMN_ENSURED
    if _CURRENCY_DIFF_COLUMN_ENSURED:
        return
    from sqlalchemy import text as _sa_text
    try:
        async with Database().session() as _session:
            await _session.execute(_sa_text(
                "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS "
                "currency_diff_percent NUMERIC(5, 2) DEFAULT 10"
            ))
            await _session.commit()
    except Exception as _e:
        logger.warning(
            "currency_diff column ensure failed (will retry next sync): %s", _e
        )
        return
    _CURRENCY_DIFF_COLUMN_ENSURED = True


_UNAVAILABLE_SINCE_ENSURED = False
# v421 (owner 2027-01-02): a supplier product unavailable with no
# stock continuously for 7 days is deleted by sync cleanup.
_UNAVAILABLE_DELETE_DAYS = 7
_UNAVAILABLE_SQL = (
    "(NOT COALESCE(is_available, FALSE) "
    "OR (NOT COALESCE(is_unlimited, FALSE) "
    "AND COALESCE(stock, 0) <= 0))")
_AVAILABLE_SQL = (
    "(COALESCE(is_available, FALSE) "
    "AND (COALESCE(is_unlimited, FALSE) "
    "OR COALESCE(stock, 0) > 0))")


async def ensure_unavailable_since_column() -> bool:
    """supplier_products.unavailable_since (v421, auto-DDL)."""
    global _UNAVAILABLE_SINCE_ENSURED
    if _UNAVAILABLE_SINCE_ENSURED:
        return True
    try:
        async with Database().session() as _session:
            await _session.execute(text(
                "ALTER TABLE supplier_products ADD COLUMN "
                "IF NOT EXISTS unavailable_since TIMESTAMPTZ"))
            await _session.commit()
    except Exception as _e:
        logger.warning(
            "unavailable_since ensure failed (retry next sync): %s", _e)
        return False
    _UNAVAILABLE_SINCE_ENSURED = True
    return True


async def _unavailable_sweep(session, supplier_id: int, now) -> int:
    """Stamp/clear unavailable_since; delete 7-day unavailable.

    Runs inside the sync transaction for the synced supplier.
    Never touches own-ready-* (owner's ready accounts), manual
    rows (no external_id), or any product an order references
    (supplier_orders.product_id FK has no ON DELETE, so those
    are skipped, never force-deleted). First run stamps
    currently-unavailable rows with now, so nothing deletes
    until 7 days after this patch deploys. Returns deleted.
    """
    # Column ensured at sync start (DDL must not run inside the
    # write transaction); if it failed, SQL below raises and the
    # caller's savepoint skips the sweep safely.
    _guard = (
        "supplier_id = :sid AND external_id IS NOT NULL "
        "AND external_id <> '' "
        "AND external_id NOT LIKE 'own-ready-%' ")
    await session.execute(text(
        "UPDATE supplier_products SET unavailable_since = "
        "COALESCE(unavailable_since, :now) WHERE " + _guard
        + "AND " + _UNAVAILABLE_SQL),
        {"sid": supplier_id, "now": now})
    await session.execute(text(
        "UPDATE supplier_products SET unavailable_since = NULL "
        "WHERE " + _guard + "AND " + _AVAILABLE_SQL
        + " AND unavailable_since IS NOT NULL"),
        {"sid": supplier_id})
    _res = await session.execute(text(
        "DELETE FROM supplier_products p WHERE "
        "p.supplier_id = :sid AND p.external_id IS NOT NULL "
        "AND p.external_id <> '' "
        "AND p.external_id NOT LIKE 'own-ready-%' "
        "AND p.unavailable_since IS NOT NULL "
        "AND p.unavailable_since < :now - "
        "make_interval(days => :days) "
        "AND (NOT COALESCE(p.is_available, FALSE) "
        "OR (NOT COALESCE(p.is_unlimited, FALSE) "
        "AND COALESCE(p.stock, 0) <= 0)) "
        "AND NOT EXISTS (SELECT 1 FROM supplier_orders o "
        "WHERE o.product_id = p.id)"),
        {"sid": supplier_id, "now": now,
         "days": _UNAVAILABLE_DELETE_DAYS})
    return _res.rowcount or 0


def _compute_selling_price(
    cost_price: Decimal,
    category: Optional[str],
    rule: Optional[SupplierPricingRule],
    category_markups: dict[str, Decimal],
    manual_price: Optional[Decimal] = None,
    fixed_profit: Optional[Decimal] = None,
    category_fixed_profits: Optional[dict[str, Decimal]] = None,
    supplier_margin: Optional[Decimal] = None,
    currency_diff_percent: Optional[Decimal] = None,
) -> Decimal:
    """Compute selling price from cost + pricing rules.

    Priority:
      1. manual_price (if > 0)               absolute final price
      2. fixed_profit (if > 0)               cost + fixed profit
      3. category fixed_profit (if > 0)      cost + category fixed profit
      4. markup_percent (rule/category)      cost * (1 + percent/100) + markup_fixed
    """
    # Priority 1: manual final price
    if manual_price is not None and manual_price > 0:
        return manual_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Defaults
    # Supplier margin is the base percent; a pricing rule overrides it.
    base_percent = supplier_margin if (supplier_margin is not None and supplier_margin > 0) else Decimal("30")
    percent = base_percent
    fixed = Decimal("0")
    min_margin = Decimal("5")
    round_to = Decimal("0.01")
    min_price: Optional[Decimal] = None
    max_price: Optional[Decimal] = None

    if rule is not None:
        percent = _to_decimal(rule.markup_percent, base_percent)
        fixed = _to_decimal(rule.markup_fixed, Decimal("0"))
        min_margin = _to_decimal(rule.min_margin_percent, Decimal("5"))
        round_to = _to_decimal(rule.round_to, Decimal("0.01")) or Decimal("0.01")
        min_price = _to_decimal(rule.min_selling_price) if rule.min_selling_price else None
        max_price = _to_decimal(rule.max_selling_price) if rule.max_selling_price else None

    # Category overrides
    cat_percent_override: Optional[Decimal] = None
    cat_fixed_override: Optional[Decimal] = None

    if category:
        cat_key = category.strip().lower()
        for key, cat_percent in category_markups.items():
            if key in cat_key or cat_key in key:
                cat_percent_override = cat_percent
                break
        if category_fixed_profits:
            for key, cat_fp in category_fixed_profits.items():
                if key in cat_key or cat_key in key:
                    cat_fixed_override = cat_fp
                    break

    # Priority 2: per-product fixed_profit
    if fixed_profit is not None and fixed_profit > 0:
        selling = cost_price + fixed_profit
    # Priority 3: category fixed_profit
    elif cat_fixed_override is not None and cat_fixed_override > 0:
        selling = cost_price + cat_fixed_override
    # Priority 4: percent-based
    else:
        if cat_percent_override is not None:
            percent = cat_percent_override
        selling = cost_price * (Decimal("1") + percent / Decimal("100")) + fixed

    # Min margin guard
    min_allowed = cost_price * (Decimal("1") + min_margin / Decimal("100"))
    if selling < min_allowed:
        selling = min_allowed

    # Min/Max bounds
    if min_price is not None and selling < min_price:
        selling = min_price
    if max_price is not None and selling > max_price:
        selling = max_price

    # Sub-cent costs (SMM price-per-1000, SMS country prices) keep
    # 6 decimals end to end: any cent rounding made them 0.00 / 0.01.
    # The currency-difference markup still applies to them (they are
    # under $5), just without the cent rounding.
    _sub_cent = Decimal("0") < cost_price < Decimal("0.01")

    if not _sub_cent:
        # Round
        if round_to > 0:
            steps = (selling / round_to).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
            selling = (steps * round_to)

        selling = selling.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    # Currency-difference markup (v26.8): for items under $5, add the
    # supplier's currency-difference percent to the official price itself,
    # so the displayed price is the price paid (no surprise at checkout).
    _diff = _to_decimal(currency_diff_percent, Decimal("0"))
    if _diff > 0 and selling < Decimal("5"):
        selling = selling * (Decimal("1") + _diff / Decimal("100"))
        if not _sub_cent:
            selling = selling.quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )

    if _sub_cent:
        return selling.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return selling


# ============================================================
#  Folder schema (v57: logical separation for folder suppliers)
# ============================================================

_FOLDER_SCHEMA_READY = False

_FOLDER_DDL = (
    """
    CREATE TABLE IF NOT EXISTS supplier_folders (
        id BIGSERIAL PRIMARY KEY,
        supplier_id BIGINT NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
        parent_id BIGINT REFERENCES supplier_folders(id) ON DELETE CASCADE,
        name VARCHAR(255) NOT NULL,
        slug VARCHAR(255) NOT NULL,
        path VARCHAR(500) NOT NULL,
        sort_order INTEGER NOT NULL DEFAULT 0,
        icon VARCHAR(50),
        is_visible BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT uq_supplier_folders_supplier_path UNIQUE (supplier_id, path)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_supplier_folders_supplier_parent "
    "ON supplier_folders (supplier_id, parent_id)",
    "ALTER TABLE supplier_products ADD COLUMN IF NOT EXISTS folder_id "
    "BIGINT REFERENCES supplier_folders(id) ON DELETE SET NULL",
    "ALTER TABLE supplier_products ALTER COLUMN category TYPE VARCHAR(255)",
    "ALTER TABLE supplier_products ALTER COLUMN cost_price TYPE NUMERIC(12,6)",
    "ALTER TABLE supplier_products ALTER COLUMN selling_price TYPE NUMERIC(12,6)",
    "ALTER TABLE supplier_products ALTER COLUMN manual_price TYPE NUMERIC(12,6)",
    "CREATE INDEX IF NOT EXISTS idx_sp_folder ON supplier_products (folder_id)",
    "CREATE INDEX IF NOT EXISTS idx_sp_supplier_folder "
    "ON supplier_products (supplier_id, folder_id)",
    # v67: rename the stored SMM section «خدمات الرشق» to the
    # customer-facing «زيادة متابعين ومشاهدات» before folder matching.
    "UPDATE supplier_folders SET "
    "name = replace(name, 'خدمات الرشق', 'زيادة متابعين ومشاهدات'), "
    "path = replace(path, 'خدمات الرشق', 'زيادة متابعين ومشاهدات'), "
    "slug = replace(slug, 'خدمات الرشق', 'زيادة متابعين ومشاهدات') "
    "WHERE path LIKE '%خدمات الرشق%'",
    "UPDATE supplier_products SET "
    "category = replace(category, 'خدمات الرشق', 'زيادة متابعين ومشاهدات') "
    "WHERE category LIKE '%خدمات الرشق%'",
)


async def _ensure_folder_schema() -> bool:
    """Create/extend folder schema once per process. Never breaks sync.

    Idempotent DDL with its own commit, run before products are
    processed. Returns False (folders skipped, sync continues) if
    the DDL fails for any reason.
    """
    global _FOLDER_SCHEMA_READY
    if _FOLDER_SCHEMA_READY:
        return True
    try:
        async with Database().session() as session:
            for stmt in _FOLDER_DDL:
                await session.execute(text(stmt))
            await session.commit()
    except Exception as e:
        logger.warning("Folder schema ensure failed, folders skipped: %s", e)
        return False
    _FOLDER_SCHEMA_READY = True
    logger.info("Folder schema ready (supplier_folders + folder_id)")
    return True


async def _ensure_folder_path(session, supplier_id, folder_path, cache):
    """Upsert the folder chain for one product; return leaf folder id."""
    if not isinstance(folder_path, (list, tuple)):
        return None
    names = [str(n).strip() for n in folder_path if str(n).strip()]
    if not names:
        return None
    parent_id = None
    parts = []
    for name in names:
        parts.append(name)
        path = " / ".join(parts)
        key = (supplier_id, path)
        if key in cache:
            parent_id = cache[key]
            continue
        row = await session.execute(
            text(
                "INSERT INTO supplier_folders "
                "(supplier_id, parent_id, name, slug, path) "
                "VALUES (:sid, :pid, :name, :slug, :path) "
                "ON CONFLICT (supplier_id, path) DO UPDATE SET "
                "name = EXCLUDED.name, parent_id = EXCLUDED.parent_id, "
                "updated_at = now() "
                "RETURNING id"
            ),
            {"sid": supplier_id, "pid": parent_id, "name": name,
             "slug": path[:255], "path": path[:500]},
        )
        parent_id = row.scalar_one()
        cache[key] = parent_id
    return parent_id


async def _assign_folder(session, product_id, folder_id) -> None:
    """Write folder_id with raw SQL (not an ORM column yet)."""
    if product_id is None or folder_id is None:
        return
    await session.execute(
        text("UPDATE supplier_products SET folder_id = :fid WHERE id = :pid"),
        {"fid": folder_id, "pid": product_id},
    )


def _is_quiet_raw(prod) -> bool:
    """True when a stored product was synced with quiet=True."""
    raw = getattr(prod, "raw_data", None)
    return isinstance(raw, dict) and bool(raw.get("quiet"))


# ============================================================
#  Main sync
# ============================================================

# ============================================================
#  Partial SMS fetch guard (site audit 2026-12-27, item 3)
# ============================================================
# Live 2026-12-27: the Bot Rise SMS catalog stayed partial
# after the 120s retry budget (fetched sms=335 against 751
# saved visible), yet every partial sync still removed 31/32
# rows and the visible count fell 751 -> 723. Cause: the
# end-of-sync stale cleanup hid, at once and with no grace,
# every visible sms-* card whose service+country group was
# seen in the fetch but whose own id was not — in a partial
# fetch that is exactly the legitimate sibling servers the
# subset happened to omit. The 24h grace only covered cards
# whose whole group was absent. The hidden-row purge had the
# same flaw one step later (hidden >7 days = deleted).
#
# Guard: a fetch is partial when the client flags it
# (sms_partial / timeout) OR when the fetched available SMS
# count is under 70% of the saved visible SMS count. While
# partial, stale-hide and purge are skipped entirely — saved
# products are never hidden or deleted on partial evidence;
# the next full fetch cleans genuinely stopped rows as
# before (group-seen at once, absent group after 24h).
# Exact-duplicate hiding (same external_id, newest kept)
# still runs: the product itself stays visible.

_SMS_PARTIAL_RATIO = 0.70


def _sms_fetch_is_partial(fetched_available: int,
                          saved_visible: int,
                          flagged: bool) -> bool:
    """True when this SMS fetch must not drive hide/purge."""
    if flagged:
        return True
    if saved_visible >= 100:
        return fetched_available < _SMS_PARTIAL_RATIO * saved_visible
    return False


def _sms_cleanup_plan(partial: bool, seen_sms: int) -> tuple:
    """(run_stale_hide, run_purge) for this sync.

    v305 (user decision 2026-12-30): stale-hide runs on every
    sync with no seen floor, partial fetch included, even if
    one subscription remains. Customer trust in every offer
    beats catalog size; this supplier is secondary until a
    trusted one replaces it. Purge of hidden duplicates only
    runs on a full fetch.
    """
    if partial:
        return (True, False)
    return (True, True)


def _sms_stale_ids(rows, seen_sms, now, protected_ids=(),
                   partial=False) -> list:
    """Visible sms-* ids this sync hides: everything not seen.

    v305 (user decision 2026-12-30): the store mirrors the
    supplier every sync, partial fetch included. A server or
    country absent from the fetch hides at once, even when the
    fetch collapsed, because a customer buying a stopped offer
    and being rejected costs more trust than a smaller honest
    catalog. Hiding is reversible: the next sync that sees the
    product shows it again. No exception: manual-ON overrides
    do not keep a number the supplier no longer offers.
    """
    stale = []
    for row_id, ext, last in rows:
        ext = str(ext or "")
        if ext in seen_sms:
            continue
        stale.append(row_id)
    return stale

async def _sms_partial_alert(supplier_id: int, partial: bool,
                             fetched: int, saved: int, bot) -> None:
    """Monitoring note once per partial episode (and on recovery).

    Episode state lives in site_settings like the section
    counts, so a chronically partial catalog does not post
    every sync; nothing is ever dropped, only de-duplicated
    by episode. Failure never breaks the sync (a failed state
    write may re-note next sync, never hide anything).
    """
    key = f"sms_partial_alert:{supplier_id}"
    try:
        async with Database().session() as session:
            await session.execute(text(
                "CREATE TABLE IF NOT EXISTS site_settings "
                "(name TEXT PRIMARY KEY, value TEXT)"))
            row = (await session.execute(text(
                "SELECT value FROM site_settings WHERE name = :k"),
                {"k": key})).first()
            was = bool(row and str(row[0]) == "1")
            if was == partial:
                return
            await session.execute(text(
                "INSERT INTO site_settings (name, value) "
                "VALUES (:k, :v) ON CONFLICT (name) "
                "DO UPDATE SET value = EXCLUDED.value"),
                {"k": key, "v": "1" if partial else "0"})
            await session.commit()
    except Exception:
        logger.exception("sms partial alert state failed")
        return
    if partial:
        await _send_supplier_monitoring_alert(bot, (
            "⚠️ كتالوج أرقام التفعيل عند Bot Rise جزئي "
            f"(جُلب {fetched} متوفراً من {saved} محفوظة ظاهرة). "
            "لن تُخفى أو تُحذف أي أرقام محفوظة بسبب هذا الجلب "
            "الجزئي؛ التنظيف يعود مع أول جلب كامل."))
    else:
        await _send_supplier_monitoring_alert(bot, (
            "✅ عاد كتالوج أرقام التفعيل عند Bot Rise كاملاً "
            f"(جُلب {fetched} متوفراً، المحفوظة الظاهرة {saved})؛ "
            "استؤنف تنظيف المتوقف فعلاً."))


async def _dedupe_sms_first(supplier_id: int) -> int:
    """Hide true sms-* duplicates BEFORE the sync.

    2026-12-26: the old version kept only 12 rows per
    service+country, but legitimate countries carry up to 63
    server offers, so every sync hid ~600 real products, the
    purge deleted them, and the sync re-added them (added ~608 /
    removed ~611 every 30 minutes all night, sections looking
    incomplete mid-sync). Identity is stable now
    (sms-<code>-<country>-srv<group rank>), so a duplicate is
    only another row with the SAME external_id: keep the newest
    one, hide the rest. Rows with an active order are protected;
    failure never breaks the sync.
    """
    _sql = (
        "WITH ranked AS ("
        "SELECT id, ROW_NUMBER() OVER (PARTITION BY external_id "
        "ORDER BY last_synced_at DESC NULLS LAST, id DESC) AS rn "
        "FROM supplier_products "
        "WHERE supplier_id = :sid "
        "AND external_id LIKE 'sms-%' AND is_visible) "
        "UPDATE supplier_products p "
        "SET is_visible = false, is_available = false "
        "FROM ranked r WHERE p.id = r.id AND r.rn > 1 "
        "AND NOT EXISTS ("
        "SELECT 1 FROM supplier_orders o "
        "WHERE o.product_id = p.id AND lower("
        "coalesce(o.status, 'pending')) NOT IN "
        "('completed', 'rejected', 'cancelled', "
        "'canceled', 'failed', 'delivered', 'refunded'))"
    )
    try:
        async with Database().session() as _s:
            _res = await _s.execute(text(_sql), {"sid": supplier_id})
            await _s.commit()
        _hid = _res.rowcount or 0
        if _hid:
            logger.info(
                "SMS dedupe-first: hid %d exact-duplicate "
                "activation-number rows before sync", _hid)
        gc.collect()
        return _hid
    except Exception as _e:
        logger.warning("SMS dedupe-first skipped: %s", _e)
        return 0


async def _purge_hidden_sms(supplier_id: int) -> int:
    """v85: permanently delete hidden sms-* duplicates, batched.

    v83/v84 hid the accumulated duplicates (folder counter fell
    33680 -> 323 live on 2026-12-17), but the rows still exist,
    so the admin product list still shows ~34489 items. Deleting
    the hidden rows outright is safe: they are invisible to
    customers, and any row with ANY linked order (any status)
    is kept forever. Visible rows and non-SMS sections are
    never touched. One bounded batch per sync (2000 rows) in
    its own committed transaction keeps memory and lock time
    tiny on the 512MB instance; the admin count falls each
    sync until only real products remain. Failure never
    breaks the sync.
    """
    _sql = (
        "DELETE FROM supplier_products WHERE id IN ("
        "SELECT p.id FROM supplier_products p "
        "WHERE p.supplier_id = :sid "
        "AND p.external_id LIKE 'sms-%' "
        "AND p.is_visible = false "
        "AND (EXISTS ("
        "SELECT 1 FROM supplier_products q "
        "WHERE q.supplier_id = p.supplier_id "
        "AND q.external_id = p.external_id AND q.id <> p.id) "
        "OR p.last_synced_at < now() - interval '7 days' "
        "OR p.last_synced_at IS NULL) "
        "AND NOT EXISTS ("
        "SELECT 1 FROM supplier_orders o "
        "WHERE o.product_id = p.id) "
        "ORDER BY p.id LIMIT 2000)"
    )
    try:
        async with Database().session() as _s:
            _res = await _s.execute(text(_sql), {"sid": supplier_id})
            await _s.commit()
        _deleted = _res.rowcount or 0
        if _deleted:
            logger.info(
                "v85 SMS purge: deleted %d hidden duplicate "
                "activation-number rows", _deleted)
        gc.collect()
        return _deleted
    except Exception as _e:
        logger.warning("v85 SMS purge skipped: %s", _e)
        return 0


_last_cleanup = 0.0


async def _cleanup_old_logs() -> None:
    """Daily retention: sync logs 7d, notifications/activities 30d, audit 90d.
    Orders, codes and payments are never touched."""
    global _last_cleanup
    import time as _time
    if _time.time() - _last_cleanup < 86400:
        return
    _last_cleanup = _time.time()
    try:
        from sqlalchemy import text as _text
        async with Database().session() as session:
            await session.execute(_text(
                "DELETE FROM supplier_sync_logs WHERE started_at < now() - interval '7 days'"))
            await session.execute(_text(
                "DELETE FROM site_notifications WHERE created_at < now() - interval '30 days'"))
            await session.execute(_text(
                "DELETE FROM user_activities WHERE created_at < now() - interval '30 days'"))
            await session.execute(_text(
                "DELETE FROM audit_log WHERE timestamp < now() - interval '90 days'"))
            await session.commit()
    except Exception as e:
        logger.warning("log cleanup skipped: %s", e)


_SECTION_NAMES = {
    "game-": "🎮 الألعاب", "smm-": "📈 زيادة متابعين ومشاهدات",
    "tg-": "📱 حسابات تيليجرام", "digital-": "💎 المنتجات الرقمية",
    "store-": "⭐ النجوم وبريميوم", "sms-": "🔢 أرقام التفعيل",
}


async def _section_status_alerts(supplier, products, bot) -> None:
    """Alert when a supplier section stops or returns (empty<->filled).

    Counts fetched products per known prefix, compares with the last
    sync stored in site_settings, and posts to the monitoring channel
    on a transition — e.g. games returning after supplier maintenance
    while the owner has it manually stopped in visibility control.
    """
    if supplier.id != 8:
        return
    import json as _json
    counts = {pfx: 0 for pfx in _SECTION_NAMES}
    for prod in products:
        ext = str(prod.get("id") or prod.get("external_id") or "")
        for pfx in counts:
            if ext.startswith(pfx):
                counts[pfx] += 1
                break
    key = "supplier_section_counts:8"
    try:
        async with Database().session() as session:
            await session.execute(text(
                "CREATE TABLE IF NOT EXISTS site_settings "
                "(name TEXT PRIMARY KEY, value TEXT)"))
            row = (await session.execute(text(
                "SELECT value FROM site_settings WHERE name = :k"),
                {"k": key})).first()
            prev = {}
            if row and row[0]:
                try:
                    prev = _json.loads(row[0])
                except Exception:
                    prev = {}
            await session.execute(text(
                "INSERT INTO site_settings (name, value) VALUES (:k, :v) "
                "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value"),
                {"k": key, "v": _json.dumps(counts)})
            await session.commit()
    except Exception:
        logger.exception("section status store failed")
        return
    if not prev:
        return
    for pfx, name in _SECTION_NAMES.items():
        before, now = int(prev.get(pfx) or 0), counts[pfx]
        if before == 0 and now > 0:
            await _send_supplier_monitoring_alert(bot, (
                f"✅ رجع قسم {name} للعمل عند المورد Bot Rise "
                f"({now} منتجاً في آخر مزامنة). إن كنت موقفه يدوياً "
                f"في «التحكم بالظهور» فعّله من هناك."))
        elif before > 0 and now == 0:
            await _send_supplier_monitoring_alert(bot, (
                f"⚠️ توقف قسم {name} عند المورد Bot Rise "
                f"(رجع فارغاً في آخر مزامنة، كان {before}). "
                f"منتجاته المحفوظة باقية كما هي."))

async def _mirror_supplier8_after_sync(bot) -> Optional[dict]:
    """v232: mirror supplier 8 to its second database after a
    successful sync, when that database is configured.

    Failure alerts monitoring and returns the report; it never
    breaks the sync or selling from the main database. (With the
    second-database flag ON a failed mirror can mean stale values
    there, or supplier 8 hidden while it is unreachable -- the
    alert says so.) Returns None when not configured.
    """
    try:
        from bot.misc.services.supplier8_catalog import (
            is_configured as _s8_configured,
            mirror_supplier8 as _s8_mirror,
        )
        if not _s8_configured():
            return None
        result = await _s8_mirror()
    except Exception as e:  # mirror_supplier8 itself never raises
        logger.warning("supplier8 catalog mirror raised: %s", e)
        result = {"status": "failed", "error": e.__class__.__name__}
    if result.get("status") == "failed":
        await _send_supplier_monitoring_alert(bot, (
            "⚠️ v232: فشلت مرآة كتالوج المورد 8 (Bot Rise) إلى "
            f"القاعدة الثانية ({result.get('error')}). المزامنة "
            "والبيع من القاعدة الرئيسية لم يتأثرا؛ إن كان علم "
            "القاعدة الثانية مفعّلاً فقد تُعرض بيانات قديمة أو "
            "تُخفى منتجات المورد 8 حتى تنجح المرآة."))
    return result


async def sync_supplier(supplier_id: int, *, manual: bool = False, bot=None) -> dict:
    async with _SYNC_LOCK:
        try:
            await _cleanup_old_logs()
            return await _sync_supplier_locked(
                supplier_id, manual=manual, bot=bot)
        finally:
            gc.collect()


async def _sync_supplier_locked(supplier_id: int, *, manual: bool = False, bot=None) -> dict:
    """Sync all products of a supplier from its external API.

    Returns a report dict with keys:
        status, added, updated, removed, total, error
    """
    report = {
        "status": "unknown",
        "added": 0,
        "updated": 0,
        "removed": 0,
        "total": 0,
        "error": None,
    }

    # v231: structural duplicate prevention for every supplier.
    await _v231_ensure_unique_index(bot)

    # v84: clean sms-* duplicates first (supplier 8), in
    # its own committed transaction, so the accumulation
    # is hidden even if this sync later dies on memory.
    if supplier_id == 8:
        report["removed"] += await _dedupe_sms_first(supplier_id)
        # The v85 hidden-row purge moved to after the fetch:
        # it must not delete saved rows on a partial SMS
        # catalog (audit 2026-12-27 item 3), and partial-ness
        # is only known once the fetch returns. Exact-
        # duplicate hiding above is safe either way.

    # ---- Load supplier ----
    await ensure_supplier_currency_diff_column()
    await ensure_unavailable_since_column()  # v421
    # v243: hidden-supplier + blocklist schema (auto-DDL, no migration)
    from bot.misc.services.blocklist import (
        ensure_v243_schema as _ensure_v243,
        load_blocked_terms as _load_blocked_terms,
    )
    await _ensure_v243()
    async with Database().session() as session:
        supplier = await session.get(Supplier, supplier_id)
        if supplier is None:
            report["status"] = "failed"
            report["error"] = f"Supplier {supplier_id} not found"
            return report
        is_stackvault = "stackvault" in (supplier.name or "").lower()
        supplier_is_hidden = bool(getattr(supplier, "is_hidden", False))
        supplier_margin = _to_decimal(getattr(supplier, "profit_margin", None))
        currency_diff_percent = _to_decimal(getattr(supplier, "currency_diff_percent", None), Decimal("10"))

        api_url = (supplier.api_url or "").strip()

        # Skip local suppliers
        if api_url.startswith("local://"):
            report["status"] = "skipped"
            report["error"] = "Local supplier (no API)"
            return report

    # ---- Fetch products ----
    try:
        products, preserve_prefixes = await _fetch_products(supplier)
    except Exception as e:
        logger.exception("Failed to fetch products for supplier %s: %s", supplier_id, e)
        report["status"] = "failed"
        report["error"] = str(e)
        # Record failed sync
        await _record_sync_failure(supplier_id, e)
        # Auto-hide: after 2 consecutive list-fetch failures, hide products + alert.
        await _hide_supplier_products(supplier_id, bot, str(e))
        return report

    if not products:
        # Empty list: outage if the supplier previously had products.
        _had_products = False
        try:
            async with Database().session() as _s:
                _row = (await _s.execute(
                    select(SupplierProduct.id).where(
                        SupplierProduct.supplier_id == supplier_id
                    ).limit(1)
                )).first()
                _had_products = _row is not None
        except Exception:
            _had_products = False
        if _had_products:
            _empty_err = ValueError("API returned no products while supplier had products")
            logger.warning("Empty product list for supplier %s while it had products", supplier_id)
            report["status"] = "failed"
            report["error"] = str(_empty_err)
            await _record_sync_failure(supplier_id, _empty_err)
            await _hide_supplier_products(supplier_id, bot, str(_empty_err))
            return report
        report["status"] = "success"
        report["error"] = "No products returned"
        await _record_sync_success(supplier_id, report)
        if supplier_id == 8:
            _mirror = await _mirror_supplier8_after_sync(bot)
            if _mirror is not None:
                report["supplier8_mirror"] = _mirror
        return report

    report["total"] = len(products)

    # v231 circuit breaker (supplier 8 only): a pathological
    # fetch (duplicate explosion / runaway catalog) stops this
    # sync alone. Saved products keep selling untouched, no
    # purge/hide runs, and monitoring is alerted. Normal syncs
    # (a few hundred new at most) pass unchanged.
    if supplier_id == 8:
        _incoming_distinct = {
            str(p.get("id") or p.get("external_id"))
            for p in products
            if isinstance(p, dict) and (p.get("id") or p.get("external_id"))
        }
        _existing_total = 0
        _new_ids = 0
        try:
            async with Database().session() as _s:
                _rows = (await _s.execute(text(
                    "SELECT external_id FROM supplier_products "
                    "WHERE supplier_id = :sid"), {"sid": supplier_id})).all()
            _existing_ext = {str(r[0]) for r in _rows if r[0]}
            # v421: supplier 8 also lives in its catalog DB
            # (4415 rows vs 1563 main, live 2027-01-02); count
            # the union or every normal sync looks like a
            # 3757-product explosion and the breaker stops it.
            try:
                from bot.misc.services.supplier8_catalog import (
                    fetch_catalog_external_ids as _s8_ids,
                    is_configured as _s8_configured,
                )
                if _s8_configured():
                    _existing_ext |= await _s8_ids()
            except Exception as _cat_error:
                logger.warning(
                    "v421 catalog id count failed, main-only: %s",
                    _cat_error)
            _existing_total = len(_existing_ext)
            _new_ids = len(_incoming_distinct - _existing_ext)
        except Exception as _cap_error:
            logger.warning("v231 cap count failed: %s", _cap_error)
        _allow, _reason = _v231_jump_decision(
            _existing_total, len(_incoming_distinct), _new_ids)
        report["v231_existing_total"] = _existing_total
        report["v231_new_ids"] = _new_ids
        if _existing_total > _V231_ROW_ALERT_THRESHOLD:
            await _send_supplier_monitoring_alert(bot, (
                "⚠️ v231: صفوف المورد 8 تجاوزت عتبة المراقبة: "
                f"{_existing_total} صف (العتبة "
                f"{_V231_ROW_ALERT_THRESHOLD})."))
        if not _allow:
            logger.warning(
                "v231 circuit breaker stopped supplier 8 sync: %s",
                _reason)
            await _send_supplier_monitoring_alert(bot, (
                "⛔ v231: أُوقفت مزامنة المورد 8 وحده بقاطع "
                f"الحماية ({_reason}). المنتجات المحفوظة باقية "
                "تُباع كما هي والمتجر شغال، راجع المورد."))
            report["status"] = "failed"
            report["error"] = f"v231 circuit breaker: {_reason}"
            await _record_sync_failure(
                supplier_id, ValueError(report["error"]))
            return report

    await _section_status_alerts(supplier, products, bot)

    # Partial SMS guard (audit 2026-12-27 item 3): compare
    # the fetched available SMS count with the saved visible
    # count; the client flag (partial meta / timeout) also
    # counts. While partial, stale-hide and purge are skipped
    # below so legitimate saved numbers never disappear on
    # partial evidence. Missing-marking already preserves
    # sms-* via preserve_prefixes, and visible sms-* rows are
    # not preloaded, so it cannot hide them either way.
    _sms_partial_fetch = False
    _sms_fetched_available = 0
    _sms_saved_visible = 0
    if supplier_id == 8:
        _sms_fetched_available = len({
            str(_p.get("id") or _p.get("external_id"))
            for _p in products
            if isinstance(_p, dict)
            and str(_p.get("id") or _p.get("external_id") or "")
            .startswith("sms-")
            and _extract_stock(_p) > 0
        })
        try:
            async with Database().session() as _s:
                _row = (await _s.execute(text(
                    "SELECT count(*) FROM supplier_products "
                    "WHERE supplier_id = :sid "
                    "AND external_id LIKE 'sms-%' AND is_visible"),
                    {"sid": supplier_id})).first()
                _sms_saved_visible = int(_row[0] or 0) if _row else 0
        except Exception as _count_error:
            logger.warning(
                "SMS saved-visible count failed: %s", _count_error)
        _sms_partial_fetch = _sms_fetch_is_partial(
            _sms_fetched_available, _sms_saved_visible,
            "sms-" in (preserve_prefixes or ()))
        report["sms_partial"] = _sms_partial_fetch
        report["sms_fetched_available"] = _sms_fetched_available
        report["sms_saved_visible"] = _sms_saved_visible
        if _sms_partial_fetch:
            logger.warning(
                "SMS fetch partial (fetched available=%d, saved "
                "visible=%d, flagged=%s): dead-server hide only, "
                "purge skipped this sync",
                _sms_fetched_available, _sms_saved_visible,
                "sms-" in (preserve_prefixes or ()))
        await _sms_partial_alert(
            supplier_id, _sms_partial_fetch,
            _sms_fetched_available, _sms_saved_visible, bot)
        _run_stale, _run_purge = _sms_cleanup_plan(
            _sms_partial_fetch, _sms_fetched_available)
        if _run_purge:
            # v85: permanently purge one bounded batch of the
            # hidden sms-* duplicates (no linked order), so
            # the admin list shrinks to real products only.
            # Full fetch only (see guard above).
            await _purge_hidden_sms(supplier_id)

    # ---- Load pricing rules ----
    async with Database().session() as session:
        rule = (await session.execute(
            select(SupplierPricingRule).where(SupplierPricingRule.supplier_id == supplier_id)
        )).scalar_one_or_none()

        cat_rows = (await session.execute(
            select(SupplierCategoryMarkup).where(SupplierCategoryMarkup.supplier_id == supplier_id)
        )).scalars().all()
        category_markups = {
            str(r.category_keyword).strip().lower(): _to_decimal(r.markup_percent)
            for r in cat_rows
        }

        override_rows = (await session.execute(
            select(SupplierPriceOverride).where(SupplierPriceOverride.supplier_id == supplier_id)
        )).scalars().all()
        overrides = {str(r.external_id): _to_decimal(r.fixed_price) for r in override_rows}

        # Category fixed profits
        cat_fp_rows = (await session.execute(
            select(SupplierCategoryMarkup).where(SupplierCategoryMarkup.supplier_id == supplier_id)
        )).scalars().all()
        category_fixed_profits = {
            str(r.category_keyword).strip().lower(): _to_decimal(r.fixed_profit)
            for r in cat_fp_rows
            if getattr(r, "fixed_profit", None) is not None
        }

    # ---- Process products ----
    _folder_schema_ok = await _ensure_folder_schema()
    _sync_has_quiet = any(
        isinstance(p, dict) and p.get("quiet") for p in products
    )
    now = datetime.now(timezone.utc)
    was_failing = False
    detail_fetched_count = 0
    detail_rate_limited = False
    seen_external_ids: set[str] = set()

    async with Database().session() as session:
        # «التحكم بالظهور»: manual visibility overrides; sync must
        # never revive a manual OFF or hide a manual ON.
        from bot.misc.services.visibility import (
            effective_visible as _eff_visible,
            load_overrides as _load_vis_overrides,
            supplier_node_keys as _vis_keys,
        )
        _vis_overrides = await _load_vis_overrides(session)
        # v243: permanent blocklist terms (code + admin table)
        from bot.misc.services.blocklist import (
            is_blocked as _is_blocked,
            load_blocked_terms as _load_terms,
        )
        _blocked_terms = await _load_terms(session)
        _blocked_cats = []
        try:
            from sqlalchemy import text as _sql_text
            _blocked_cats = [r[0] for r in (await session.execute(_sql_text(
                "SELECT path FROM blocked_categories "
                "WHERE supplier_id = :s"), {"s": supplier_id})).all()]
        except Exception:
            await session.rollback()
        # Preload existing products for this supplier.
        # v84: visible sms-* rows are NOT preloaded either -
        # live 2026-12-17 that was all 33680 accumulated rows
        # with raw_data, and the write phase OOM-died on the
        # 512MB instance before v83's end-of-sync dedupe ran.
        # Only incoming ids (update/revive path) and visible
        # non-SMS rows (missing-marking below) are loaded;
        # stale sms-* rows are hidden by dedupe-first and by
        # the end-of-sync dedupe, never by this loop.
        _incoming_ids = {
            str(p.get("id") or p.get("external_id"))
            for p in products
            if isinstance(p, dict) and (p.get("id") or p.get("external_id"))
        }
        existing_rows = (await session.execute(
            select(SupplierProduct).where(
                SupplierProduct.supplier_id == supplier_id,
                or_(
                    SupplierProduct.external_id.in_(_incoming_ids),
                    and_(
                        SupplierProduct.is_visible == True,  # noqa: E712
                        ~SupplierProduct.external_id.like("sms-%"),
                    ),
                    # v244: featured-moved sms rows (HeroSMS) must
                    # preload so a delisted moved number hides.
                    SupplierProduct.show_in_local == True,  # noqa: E712
                ),
            )
        )).scalars().all()
        existing_by_ext: dict[str, SupplierProduct] = {
            str(p.external_id): p for p in existing_rows
        }

        events = []
        # v84: processed ORM rows are flushed and expunged
        # in batches of 200 so the identity map (with each
        # row's raw_data) does not grow for the whole sync.
        _processed_objs: list = []
        _folder_cache: dict = {}
        for product in products:
            if len(_processed_objs) >= 200:
                await session.flush()
                for _done_obj in _processed_objs:
                    session.expunge(_done_obj)
                _processed_objs.clear()
                gc.collect()
            ext_id_raw = product.get("id") or product.get("external_id")
            if ext_id_raw is None:
                continue
            ext_id = str(ext_id_raw)
            if not ext_id or ext_id in seen_external_ids:
                continue
            seen_external_ids.add(ext_id)

            name = str(product.get("name") or "").strip() or f"Product {ext_id}"
            description = product.get("description") or product.get("short_description")
            # v360: fixed VPN notice in every number product's
            # description (bot + site read the same stored text).
            # Proven live 2026-12-31: WhatsApp rejects the number
            # unless the VPN country matches the number's country.
            if ext_id.startswith(("sms-", "wa-ready-", "tg-")):
                _vpn_note = (
                    "⚠️ ملاحظة مهمة قبل التفعيل: شغّل VPN على دولة "
                    "الرقم نفسها أولاً، ثم أدخل الرقم واطلب الكود. "
                    "بدون ذلك قد يرفض التطبيق إرسال الكود أو يظهر "
                    "«تسجيل الدخول غير متوفر».\n"
                    "📱 لتيليجرام: سجّل من تطبيق تيليجرام في الجوال "
                    "نفسه، لا من المتصفح.\n"
                    "🚫 ممنوع استعمال الأرقام في البنوك أو الاشتراكات "
                    "المدفوعة أو أي غرض غير قانوني، والحساب على "
                    "مسؤولية صاحبه.")
                _desc_text = str(description or "").strip()
                if "شغّل VPN على دولة الرقم" not in _desc_text:
                    description = (
                        (_desc_text + "\n\n" if _desc_text else "")
                        + _vpn_note)
            category = _extract_category(product)
            if _blocked_cats and category and any(
                    category == _bp or category.startswith(_bp + "/")
                    for _bp in _blocked_cats):
                continue
            cost_price = _extract_cost_price(product)

            stock = _extract_stock(product)
            is_unlimited = _is_unlimited_stock(product)
            in_stock = product.get("in_stock")
            if in_stock is None:
                # Fallback: if no in_stock field, infer from stock
                is_available = stock > 0 or is_unlimited
            else:
                is_available = bool(in_stock)

            # Lookup existing product FIRST
            existing = existing_by_ext.get(ext_id)
            _old_price = existing.selling_price if existing is not None else None
            _old_stock = existing.stock if existing is not None else None
            _old_available = existing.is_available if existing is not None else None
            _old_visible = existing.is_visible if existing is not None else True
            _quiet = bool(product.get("quiet"))
            # v243: permanent blocklist + featured-move preservation.
            _blocked = _is_blocked(name, category, ext_id, product,
                                   terms=_blocked_terms)
            _moved = bool(existing is not None
                          and getattr(existing, "show_in_local", False))
            _folder_id = None
            if _folder_schema_ok and product.get("folder_path"):
                _folder_id = await _ensure_folder_path(
                    session, supplier_id, product.get("folder_path"), _folder_cache,
                )

            # ---- Manual price ----
            # Priority:
            #   1. Fixed override from DB (SupplierPriceOverride) - applies to all
            #   2. manual_price from existing DB product - user-set
            #   3. None
            if ext_id in overrides:
                manual_price = overrides[ext_id]
            elif existing is not None and existing.manual_price is not None and existing.manual_price > 0:
                manual_price = _to_decimal(existing.manual_price)
            else:
                manual_price = None

            # ---- Fixed profit ----
            # Priority:
            #   1. existing.fixed_profit (user-set) - preserved across syncs
            #   2. default_fixed_profit from rule (if any)
            #   3. 0
            if existing is not None and existing.fixed_profit is not None and existing.fixed_profit > 0:
                product_fixed_profit = _to_decimal(existing.fixed_profit)
            else:
                # Fall back to rule's default (if any)
                product_fixed_profit = Decimal("0")
                if rule is not None:
                    dfp = getattr(rule, "default_fixed_profit", None)
                    if dfp is not None:
                        try:
                            product_fixed_profit = _to_decimal(dfp)
                        except Exception:
                            pass

            # ---- Selling price ----
            selling_price = _compute_selling_price(
                cost_price,
                category,
                rule,
                category_markups,
                manual_price=manual_price,
                fixed_profit=product_fixed_profit,
                category_fixed_profits=category_fixed_profits,
                supplier_margin=supplier_margin,
                currency_diff_percent=currency_diff_percent,
            )

            # ---- StackVault description detail refresh (every 6h) ----
            desc_synced_at_new = existing.description_synced_at if existing is not None else None
            if is_stackvault:
                _existing_dt = desc_synced_at_new
                _need_detail = False
                if existing is None:
                    _need_detail = True
                elif _existing_dt is None:
                    _need_detail = True
                else:
                    _dt = _existing_dt
                    if _dt.tzinfo is None:
                        _dt = _dt.replace(tzinfo=timezone.utc)
                    if (now - _dt).total_seconds() >= 6 * 3600:
                        _need_detail = True
                if _need_detail and not detail_rate_limited and detail_fetched_count < 10:
                    try:
                        from bot.misc.services.stackvault import StackVaultClient
                        async with StackVaultClient() as _detail_client:
                            _detail = await _detail_client.get_product_detail(ext_id)
                        _detail_desc = _detail.get("description") or _detail.get("desc") or _detail.get("details")
                        if _detail_desc:
                            description = str(_detail_desc)
                            desc_synced_at_new = now
                        detail_fetched_count += 1
                        await asyncio.sleep(1)
                    except Exception as _detail_error:
                        logger.warning("StackVault detail fetch failed for %s: %s", ext_id, _detail_error)
                        if "429" in str(_detail_error) or "Rate limit" in str(_detail_error):
                            detail_rate_limited = True
                            logger.warning("StackVault detail fetching stopped for this sync due to rate limit")
            if existing is not None:
                # Update
                # v73: keep the supplier image; never erase a stored
                # image when a later sync omits it.
                _img = _extract_image_url(product)
                if _img:
                    existing.image_url = _img
                existing.name = name
                if description:
                    existing.description = str(description)
                existing.description_synced_at = desc_synced_at_new
                # v243: a product moved to featured keeps its chosen
                # featured category; the supplier category is kept
                # in raw_data instead of overwriting the folder.
                if not _moved:
                    existing.category = category
                existing.cost_price = cost_price
                existing.selling_price = selling_price
                existing.manual_price = manual_price
                existing.fixed_profit = product_fixed_profit
                existing.stock = stock
                existing.is_unlimited = is_unlimited
                existing.is_available = is_available
                # A delisted product that returns and is available again
                # is shown again (it was hidden when it disappeared).
                if _blocked:
                    # v243: blocked forever -- never visible/featured,
                    # even if it was moved before the ban/term existed.
                    existing.is_blocked = True
                    existing.is_visible = False
                    existing.show_in_local = False
                    _moved = False
                elif "netflix" in str(name or "").lower() and (
                        _vis_overrides.get(f"prod:{existing.id}")
                        is not True):
                    existing.is_visible = False
                    existing.is_available = False
                elif supplier_is_hidden and not _moved:
                    # v243: hidden supplier -- only featured-moved
                    # products may show; the rest stay invisible.
                    existing.is_visible = False
                else:
                    # v162 revive + manual overrides: anything the
                    # supplier lists again and is available shows,
                    # unless the owner switched its section /
                    # category / product OFF in «التحكم بالظهور»;
                    # a manual product ON beats baseline hides.
                    existing.is_visible = _eff_visible(
                        _vis_overrides,
                        _vis_keys(supplier_id, category),
                        f"prod:{existing.id}", name, category,
                        bool(is_available))
                # v243: merge raw_data so featured-move markers and
                # the original supplier category survive every sync.
                _new_raw = dict(product) if isinstance(product, dict) else {}
                _old_raw = existing.raw_data if isinstance(
                    existing.raw_data, dict) else {}
                for _keep in ("supplier_category", "featured_category",
                              "moved_to_featured_at"):
                    if _old_raw.get(_keep) is not None:
                        _new_raw.setdefault(_keep, _old_raw[_keep])
                if category:
                    _new_raw["supplier_category"] = category
                if _moved and existing.category:
                    _new_raw["featured_category"] = existing.category
                existing.raw_data = _new_raw
                existing.is_blocked = bool(_blocked)
                existing.last_synced_at = now
                if _old_visible is not False and not _blocked and (
                        not supplier_is_hidden or _moved):
                    _price_changed = _old_price is not None and _old_price != selling_price
                    _stock_out = _old_stock is not None and _old_stock > 0 and stock is not None and stock <= 0
                    _stock_back = _old_stock is not None and _old_stock <= 0 and stock is not None and stock > 0
                    _stock_crossed_low = _old_stock is not None and _old_stock > 5 and stock is not None and 0 < stock <= 5
                    _stock_up = _old_stock is not None and stock is not None and stock > _old_stock
                    _stock_down = _old_stock is not None and stock is not None and stock < _old_stock
                    if _price_changed or _stock_out or _stock_back or _stock_crossed_low or _stock_up or _stock_down:
                        _kind = "out" if _stock_out else "back" if _stock_back else "price" if _price_changed else "low_stock" if _stock_crossed_low else "qty_up" if _stock_up else "qty_down"
                        events.append({"kind": _kind, "name": name, "category": category, "price_old": _old_price, "price_new": selling_price, "stock_old": _old_stock, "stock_new": stock, "available_old": _old_available, "available_new": is_available, "supplier_id": supplier_id, "product_id": existing.id})
                await _assign_folder(session, existing.id, _folder_id)
                report["updated"] += 1
                _processed_objs.append(existing)
                existing_by_ext.pop(ext_id, None)
            else:
                # Insert
                sp = SupplierProduct(
                    supplier_id=supplier_id,
                    external_id=ext_id,
                    name=name,
                    description=str(description) if description else None,
                    image_url=_extract_image_url(product),
                    category=category,
                    cost_price=cost_price,
                    selling_price=selling_price,
                    manual_price=manual_price,
                    fixed_profit=product_fixed_profit,
                    stock=stock,
                    is_unlimited=is_unlimited,
                    is_available=is_available,
                    # v243: new products of a hidden supplier (and
                    # blocked products of any supplier) sync invisible.
                    is_visible=(False if (_blocked or supplier_is_hidden)
                                else _eff_visible(
                                    _vis_overrides,
                                    _vis_keys(supplier_id, category),
                                    "prod:0", name, category,
                                    bool(is_available))),
                    is_blocked=bool(_blocked),
                    raw_data=({**product,
                               "supplier_category": category}
                              if isinstance(product, dict) else product),
                    last_synced_at=now,
                    description_synced_at=desc_synced_at_new,
                )
                session.add(sp)
                await session.flush()
                # Only announce a new product when it can actually be
                # bought; a 0-price / unavailable item is not a launch.
                if (selling_price is not None and selling_price > 0
                        and is_available and not _blocked
                        and not supplier_is_hidden):
                    events.append({"kind": "new", "name": name, "category": category, "price_old": None, "price_new": selling_price, "stock_old": None, "stock_new": stock, "available_old": False, "available_new": is_available, "supplier_id": supplier_id, "product_id": sp.id})
                await _assign_folder(session, sp.id, _folder_id)
                report["added"] += 1
                _processed_objs.append(sp)

        if _processed_objs:
            await session.flush()
            for _done_obj in _processed_objs:
                session.expunge(_done_obj)
            _processed_objs.clear()
        del products
        gc.collect()
        # Mark missing products as unavailable and hide them: a product
        # the supplier no longer lists must disappear, not linger as
        # out-of-stock forever. Products still listed with zero stock
        # keep showing as out-of-stock. When the fetch was partial for
        # a section (preserve_prefixes), its missing products are kept.
        for ext_id, prod in existing_by_ext.items():
            if ext_id not in seen_external_ids:
                if preserve_prefixes and ext_id.startswith(preserve_prefixes):
                    # v90: games are charged on demand (stock 999999 in
                    # the Bot Rise client), but a pre-v73 sync zeroed
                    # them when the games section first returned empty
                    # and preservation kept that zero forever. Restore
                    # availability for preserved game-* products.
                    if ext_id.startswith("game-"):
                        # Preserved games stay sellable and visible
                        # while the supplier section returns empty;
                        # hidden-but-available games never revived
                        # under the old condition (91 hidden).
                        # Manual OFF in «التحكم بالظهور» still wins.
                        prod.is_available = True
                        if (prod.stock or 0) <= 0:
                            prod.stock = 999999
                        prod.is_visible = _eff_visible(
                            _vis_overrides,
                            _vis_keys(supplier_id, prod.category),
                            f"prod:{prod.id}", prod.name,
                            prod.category, True)
                    continue
                if prod.is_available:
                    _removed_old_stock = prod.stock
                    prod.is_available = False
                    prod.stock = 0
                    if prod.is_visible is not False:
                        events.append({"kind": "out", "name": prod.name, "category": prod.category, "price_old": prod.selling_price, "price_new": prod.selling_price, "stock_old": _removed_old_stock, "stock_new": 0, "available_old": True, "available_new": False, "supplier_id": prod.supplier_id, "product_id": prod.id})
                    report["removed"] += 1
                prod.is_visible = False

        # 2026-12-26: end-of-sync SMS cleanup, two safe rules.
        # (a) Exact duplicates only: same external_id, keep the
        # newest row. The old per-group keep-count SQL failed
        # every sync (COALESCE text/integer) and, had it run,
        # would have hidden legitimate servers above the count
        # seen in a partial fetch.
        # (b) Stale rows: a visible sms-* card whose
        # service+country group WAS fetched this sync but whose
        # own id was not is merged away or delisted, so it is
        # hidden at once; a card whose whole group was absent
        # (partial fetch, missing platform) is kept until it has
        # not refreshed for over 24 hours. Only when this sync
        # fetched a substantial SMS catalog (>=100), so an SMS
        # outage can never hide the section. Hidden, never
        # deleted here; a card that returns revives on its next
        # sync. Rows with an active order are protected.
        if supplier_id == 8:
            _seen_sms = {
                _ext for _ext in seen_external_ids
                if _ext.startswith("sms-")
            }
            try:
                async with session.begin_nested():
                    _res = await session.execute(text(
                        "WITH ranked AS ("
                        "SELECT id, ROW_NUMBER() OVER ("
                        "PARTITION BY external_id "
                        "ORDER BY last_synced_at DESC NULLS LAST, "
                        "id DESC) AS rn FROM supplier_products "
                        "WHERE supplier_id = :sid "
                        "AND external_id LIKE 'sms-%' "
                        "AND is_visible) "
                        "UPDATE supplier_products p "
                        "SET is_visible = false, "
                        "is_available = false "
                        "FROM ranked r WHERE p.id = r.id "
                        "AND r.rn > 1 "
                        "AND NOT EXISTS ("
                        "SELECT 1 FROM supplier_orders o "
                        "WHERE o.product_id = p.id AND lower("
                        "coalesce(o.status, 'pending')) NOT IN "
                        "('completed', 'rejected', 'cancelled', "
                        "'canceled', 'failed', 'delivered', "
                        "'refunded'))"
                    ), {"sid": supplier_id})
                if _res.rowcount:
                    logger.info(
                        "SMS exact-duplicate cleanup: hid %d rows",
                        _res.rowcount,
                    )
                    report["removed"] += _res.rowcount
            except Exception as _cleanup_error:
                logger.warning(
                    "SMS exact-duplicate cleanup skipped: %s",
                    _cleanup_error,
                )
            _run_stale, _run_purge = _sms_cleanup_plan(
                _sms_partial_fetch, len(_seen_sms))
            if _sms_partial_fetch:
                logger.warning(
                    "SMS partial fetch (seen=%d, saved visible=%d); "
                    "hiding every number absent from this fetch, "
                    "fetched groups, purge skipped",
                    len(_seen_sms), _sms_saved_visible)
            if _run_stale:
                try:
                    _rows = (await session.execute(text(
                        "SELECT id, external_id, last_synced_at "
                        "FROM supplier_products "
                        "WHERE supplier_id = :sid "
                        "AND external_id LIKE 'sms-%' "
                        "AND is_visible"
                    ), {"sid": supplier_id})).all()
                    # Manual-ON products are never hidden by a
                    # sync («التحكم بالظهور» invariant).
                    _protected_ids = {
                        int(_k.split(":", 1)[1])
                        for _k, _v in (_vis_overrides or {}).items()
                        if _v is True and _k.startswith("prod:")
                        and _k.split(":", 1)[1].isdigit()
                    }
                    _stale_ids = _sms_stale_ids(
                        [(_r.id, _r.external_id, _r.last_synced_at)
                         for _r in _rows],
                        _seen_sms, now, _protected_ids,
                        partial=_sms_partial_fetch)
                    _hid_total = 0
                    for _i in range(0, len(_stale_ids), 500):
                        _chunk = _stale_ids[_i:_i + 500]
                        _params = {"sid": supplier_id}
                        _marks = []
                        for _j, _pid in enumerate(_chunk):
                            _params[f"i{_j}"] = _pid
                            _marks.append(f":i{_j}")
                        async with session.begin_nested():
                            _res = await session.execute(text(
                                "UPDATE supplier_products p "
                                "SET is_visible = false, "
                                "is_available = false, stock = 0 "
                                "WHERE p.supplier_id = :sid "
                                "AND p.id IN ("
                                + ", ".join(_marks) + ") "
                                "AND NOT EXISTS ("
                                "SELECT 1 FROM supplier_orders o "
                                "WHERE o.product_id = p.id "
                                "AND lower(coalesce(o.status, "
                                "'pending')) NOT IN "
                                "('completed', 'rejected', "
                                "'cancelled', 'canceled', "
                                "'failed', 'delivered', "
                                "'refunded'))"
                            ), _params)
                        _hid_total += _res.rowcount or 0
                    if _hid_total:
                        logger.info(
                            "SMS stale cleanup: hid %d rows",
                            _hid_total,
                        )
                        report["removed"] += _hid_total
                except Exception as _cleanup_error:
                    logger.warning(
                        "SMS stale cleanup skipped: %s",
                        _cleanup_error,
                    )

        # Update supplier.last_sync_*
        supplier = await session.get(Supplier, supplier_id)
        if supplier is not None:
            supplier.last_sync_at = now
            supplier.last_sync_status = "success"
            supplier.last_sync_error = None
            supplier.last_sync_product_count = report["total"]
            was_failing = (supplier.sync_errors_count or 0) >= 2
            supplier.sync_errors_count = 0

        # v421: 7-day unavailable cleanup for this supplier.
        try:
            async with session.begin_nested():
                _deleted_unavail = await _unavailable_sweep(
                    session, supplier_id, now)
            if _deleted_unavail:
                logger.info(
                    "v421 deleted %d products unavailable >= %d "
                    "days (supplier %s)", _deleted_unavail,
                    _UNAVAILABLE_DELETE_DAYS, supplier_id)
                report["removed"] += _deleted_unavail
        except Exception as _sweep_error:
            logger.warning(
                "v421 unavailable sweep skipped: %s", _sweep_error)

        await session.commit()

    if was_failing:
        await _restore_supplier_products(supplier_id, bot)

    # v232: sync data is committed above, so mirror supplier 8 to
    # its second database now -- before the slow channel-events
    # posting below (up to 400 posts). Failure alerts monitoring
    # inside the helper and never breaks this sync or selling
    # from the main database.
    if supplier_id == 8:
        _mirror = await _mirror_supplier8_after_sync(bot)
        if _mirror is not None:
            report["supplier8_mirror"] = _mirror

    # v84: cap channel events; a backlog sync must not post
    # (or hold) thousands of update messages.
    if len(events) > 400:
        logger.info(
            "v84: capping supplier %s channel events "
            "%d -> 400", supplier_id, len(events))
        events = events[:400]
    if events:
        try:
            from bot.misc.services.updates_channel import send_update as _send_update, format_supplier_update as _format_update, product_updates_keyboard as _buy_keyboard, should_publish_supplier_event as _should_publish
            if bot is not None:
                for _ev in events:
                    if not await _should_publish(_ev):
                        continue
                    try:
                        await _send_update(bot, await _format_update(_ev), reply_markup=_buy_keyboard(_ev.get("supplier_id"), _ev.get("product_id")), notify=_ev)
                        await asyncio.sleep(3 if supplier_id == 8 else 5)
                    except Exception as _pe:
                        logger.warning("Updates post failed: %s", _pe)
            else:
                from aiogram import Bot as _Bot
                from bot.misc import EnvKeys as _EnvKeys
                async with _Bot(token=_EnvKeys.TOKEN) as _tmp_bot:
                    for _ev in events:
                        if not await _should_publish(_ev):
                            continue
                        try:
                            await _send_update(_tmp_bot, await _format_update(_ev), reply_markup=_buy_keyboard(_ev.get("supplier_id"), _ev.get("product_id")), notify=_ev)
                            await asyncio.sleep(3 if supplier_id == 8 else 5)
                        except Exception as _pe:
                            logger.warning("Updates post failed: %s", _pe)
        except Exception as _e:
            logger.warning("Updates posting failed: %s", _e)
    del events
    gc.collect()
    report["status"] = "success"
    await _record_sync_success(supplier_id, report)
    logger.info("Supplier %s sync done: %s", supplier_id, report)
    return report


# ============================================================
#  Fetch products (by supplier type)
# ============================================================

async def _fetch_products(supplier: Supplier) -> list[dict]:
    """Fetch products using the appropriate client.

    StackVault and Pandora keep their dedicated clients (env-based keys).
    Any other supplier falls back to the generic client (DB-based key).
    """
    name_lower = (supplier.name or "").lower()
    api_url = (supplier.api_url or "").strip()
    api_key = (supplier.api_key or "").strip()

    # --- Known suppliers ---
    if "stackvault" in name_lower:
        from bot.misc.services import StackVaultClient
        async with StackVaultClient() as client:
            return await client.get_products(), ()

    if "pandora" in name_lower:
        from bot.misc.services.pandora import PandoraClient
        async with PandoraClient() as client:
            return await client.get_products(), ()

    # --- Bot Rise (dedicated client, DB-based key) ---
    if "vnvccv.shop" in api_url or "bot rise" in name_lower:
        from bot.misc.services.bot_rise import BotRiseClient, BotRiseError
        try:
            async with BotRiseClient(api_url, api_key) as client:
                products = await client.get_products()
                # Partial SMS catalog: keep the activation numbers we
                # already have instead of deleting the missing ones.
                # v73: preserve sms-* on a partial SMS catalog, plus
                # any whole catalog section that suddenly returned
                # empty (e.g. games len=0 on 2026-12-13) so its
                # products are not hidden by a supplier glitch.
                preserve = tuple(
                    (("sms-",) if getattr(client, "sms_partial", False)
                     else ())
                    + tuple(getattr(client, "empty_sections", ()) or ())
                )
                return products, preserve
        except BotRiseError as e:
            raise ValueError(f"Bot Rise supplier failed: {e}") from e

    # --- HeroSMS (temporary activation numbers, v244) ---
    from bot.misc.services.hero_sms import (
        HeroSmsClient, HeroSmsError, is_hero_sms_url,
    )
    if is_hero_sms_url(api_url):
        try:
            async with HeroSmsClient(api_url, api_key) as client:
                return await client.get_products(), ()
        except HeroSmsError as e:
            raise ValueError(f"HeroSMS supplier failed: {e}") from e

    # --- SMM panel (standard API v2: igcpanel and peers) ---
    from bot.misc.services.smm_panel import (
        SmmPanelClient, SmmPanelError, is_smm_panel_url,
    )
    if is_smm_panel_url(api_url):
        try:
            async with SmmPanelClient(api_url, api_key) as client:
                return await client.get_products(), ()
        except SmmPanelError as e:
            raise ValueError(f"SMM panel supplier failed: {e}") from e

    # --- Generic fallback ---
    from bot.misc.services.generic_supplier import (
        GenericSupplierClient,
        GenericSupplierError,
    )
    try:
        async with GenericSupplierClient(api_url, api_key) as client:
            return await client.get_products(), ()
    except GenericSupplierError as e:
        raise ValueError(f"Generic supplier failed: {e}") from e


# ============================================================
#  Sync logging
def _supplier_yemen_time() -> tuple:
    """Return (time, date) strings in Yemen time (UTC+3, 12-hour)."""
    from datetime import timedelta as _td
    now = datetime.now(timezone.utc) + _td(hours=3)
    hour12 = now.hour % 12 or 12
    suffix = "صباحا" if now.hour < 12 else "مساء"
    time_s = f"{hour12}:{now.minute:02d}:{now.second:02d} {suffix}"
    date_s = now.strftime("%d/%m/%Y")
    return time_s, date_s


async def _send_supplier_monitoring_alert(bot, text: str) -> bool:
    """Send a supplier alert to the private monitoring channel. Never raises."""
    try:
        from bot.misc.services.monitoring_channel import send_monitoring as _send_mon
        if bot is not None:
            return await _send_mon(bot, text)
        from aiogram import Bot as _Bot
        from bot.misc import EnvKeys as _EnvKeys
        async with _Bot(token=_EnvKeys.TOKEN) as _tmp_bot:
            return await _send_mon(_tmp_bot, text)
    except Exception as e:
        logger.warning("Supplier monitoring alert failed: %s", e)
        return False


async def _hide_supplier_products(supplier_id: int, bot, error_text: str) -> int:
    """Auto-deactivate a stopped supplier after 2 consecutive failures.

    Only the supplier switch (is_active) is turned off; products are never
    touched, so recovery restores the exact previous state. A marker in
    last_sync_error distinguishes auto-off from manual deactivation.
    """
    try:
        async with Database().session() as session:
            supplier = await session.get(Supplier, supplier_id)
            if supplier is None:
                return 0
            err_count = supplier.sync_errors_count or 0
            if err_count < 2:
                return 0
            name = supplier.name or f"Supplier {supplier_id}"
            was_active = bool(supplier.is_active)
            supplier.is_active = False
            supplier.last_sync_error = f"AUTO_OFF:{error_text}"[:500]
            await session.commit()
    except Exception as e:
        logger.warning("Failed to deactivate supplier %s: %s", supplier_id, e)
        return 0
    if was_active or err_count == 2:
        time_s, date_s = _supplier_yemen_time()
        text = chr(10).join([
            "\U000026A0\uFE0F توقف مورد عن العمل",
            f"المورد: {name} (ID {supplier_id})",
            "الحالة: فشلت المزامنة مرتين متتاليتين وتم إيقاف تفعيل المورد تلقائيا (المنتجات لم تُمس)",
            f"آخر خطأ: {error_text}",
            f"\U0001F550 الوقت: {time_s}",
            f"\U0001F4C5 التاريخ: {date_s}",
        ])
        await _send_supplier_monitoring_alert(bot, text)
    return 1 if was_active else 0


async def _restore_supplier_products(supplier_id: int, bot) -> int:
    """Re-activate an auto-deactivated supplier after a successful sync.

    Manual deactivation (no AUTO_OFF marker) is never overridden.
    """
    try:
        async with Database().session() as session:
            supplier = await session.get(Supplier, supplier_id)
            if supplier is None:
                return 0
            name = supplier.name or f"Supplier {supplier_id}"
            if supplier.is_active:
                return 0
            supplier.is_active = True
            supplier.last_sync_error = None
            await session.commit()
    except Exception as e:
        logger.warning("Failed to re-activate supplier %s: %s", supplier_id, e)
        return 0
    time_s, date_s = _supplier_yemen_time()
    text = chr(10).join([
        "\U00002705 عاد مورد للعمل",
        f"المورد: {name} (ID {supplier_id})",
        "الحالة: نجحت المزامنة وتمت إعادة تفعيل المورد تلقائيا",
        f"\U0001F550 الوقت: {time_s}",
        f"\U0001F4C5 التاريخ: {date_s}",
    ])
    await _send_supplier_monitoring_alert(bot, text)
    return 1


async def _record_sync_success(supplier_id: int, report: dict) -> None:
    """Insert a supplier_sync_logs row (success)."""
    try:
        async with Database().session() as session:
            log = SupplierSyncLog(
                supplier_id=supplier_id,
                finished_at=datetime.now(timezone.utc),
                status="success",
                products_total=report.get("total", 0),
                products_added=report.get("added", 0),
                products_updated=report.get("updated", 0),
                products_removed=report.get("removed", 0),
                price_changes=0,
                details={
                    "manual": report.get("manual", False),
                    "error": report.get("error"),
                },
            )
            session.add(log)
            await session.commit()
    except Exception as e:
        logger.warning("Failed to record sync log: %s", e)


async def _record_sync_failure(supplier_id: int, error: Exception) -> None:
    """Insert a supplier_sync_logs row (failure) + update supplier."""
    try:
        async with Database().session() as session:
            log = SupplierSyncLog(
                supplier_id=supplier_id,
                finished_at=datetime.now(timezone.utc),
                status="failed",
                error_message=str(error)[:1000],
            )
            session.add(log)

            supplier = await session.get(Supplier, supplier_id)
            if supplier is not None:
                supplier.last_sync_at = datetime.now(timezone.utc)
                supplier.last_sync_status = "failed"
                supplier.last_sync_error = str(error)[:1000]
                supplier.sync_errors_count = (supplier.sync_errors_count or 0) + 1

            await session.commit()
    except Exception as e:
        logger.warning("Failed to record sync failure: %s", e)
