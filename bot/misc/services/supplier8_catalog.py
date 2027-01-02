"""Supplier-8 catalog in a second database (v232, stage: link).

The Bot Rise (supplier 8) catalog was copied to its own Supabase
project so the main database stops carrying its ~4.3k rows. This
module is the only bridge between the two databases:

* Flag: ``site_settings.supplier8_catalog_enabled`` (default ``0``).
  While it is off, every function here is a no-op for readers: rows
  come back exactly as they were and selling continues from the
  main database, whatever the second database is doing.
* Second database address: env ``SUPPLIER8_CATALOG_DATABASE_URL``
  only (never in code, never logged). Unset = not configured.
* ``overlay_products(rows, session)`` / ``overlay_one(prod, session)``
  read path. With the flag ON, supplier-8 rows are replaced by
  detached copies carrying the second database's values (matched by
  ``external_id``, the stable identity across databases; the main
  row's ``id``/``supplier_id``/``external_id``/``folder_id`` are
  kept so orders and the main folder tree stay coherent). If the
  flag is ON and the second database is unconfigured, unreachable,
  slow, or simply has no counterpart for a product, that product is
  REMOVED from the result (hidden) -- never an exception, and never
  stale main-database values sold as if they were current.
  Products that exist only in the second database are not added:
  this is an overlay of the caller's query, not a union.
* ``mirror_supplier8()`` write path. Copies supplier 8 (without
  ``api_key``/``api_url`` -- blanked, never mirrored), its folders
  and its products from the main database to the second one, upsert
  in batches. Nothing is ever deleted on either side. Called by
  supplier sync after a successful supplier-8 sync; its failure is
  reported, never raised, and never breaks sync or selling.

The column lists below mirror ``bot/database/models/main.py``
(Supplier / SupplierFolder / SupplierProduct). They are duplicated
here on purpose so this module stays importable without the bot
environment, and every read/write intersects them with the columns
that actually exist in each database, so schema drift degrades to
"that column is not copied" instead of an error. If a column is
added to those models and must reach the second database, add it
here too.
"""
from __future__ import annotations

import asyncio
import copy as _copy
import json
import logging
import os
import re
import time
from typing import Any, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import (
    BigInteger, Boolean, DateTime, Integer, MetaData, Numeric, Table,
    Column, Text, inspect, select, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import (
    AsyncEngine, async_sessionmaker, create_async_engine,
)
from sqlalchemy.types import JSON

logger = logging.getLogger(__name__)

__all__ = [
    "SUPPLIER8_ID", "FLAG_NAME", "ENV_NAME",
    "is_configured", "is_enabled", "ensure_flag", "set_enabled",
    "overlay_products", "overlay_one",
    "mirror_supplier8", "ping_catalog", "dispose_catalog_engines",
]

SUPPLIER8_ID = 8
FLAG_NAME = "supplier8_catalog_enabled"
ENV_NAME = "SUPPLIER8_CATALOG_DATABASE_URL"

# Identity fields stay from the main row during overlay: orders,
# carts and the folder tree reference main-database ids.
_IDENTITY_FIELDS = ("id", "supplier_id", "external_id", "folder_id",
                    "show_in_local")  # main-owned visibility toggle
# Never copied to the second database; blanked there instead, which
# also scrubs a secret if an earlier full copy carried one over.
_SECRET_SUPPLIER_FIELDS = ("api_key", "api_url")

_READ_TIMEOUT = 5.0        # whole overlay fetch, seconds
_PING_TIMEOUT = 3.0
_MIRROR_TIMEOUT = 180.0    # whole mirror, seconds
_WARN_EVERY = 60.0         # throttle repeated overlay warnings

# ------------------------------------------------------------------
# Table shapes (see module docstring: keep in sync with the models)
# ------------------------------------------------------------------
_metadata = MetaData()
_DT = DateTime(timezone=True)
_JSON = JSONB().with_variant(JSON(), "sqlite")


def _table(name, spec):
    return Table(name, _metadata, *[Column(n, t) for n, t in spec])


_SUPPLIERS = _table("suppliers", [
    ("id", BigInteger), ("name", Text), ("api_url", Text),
    ("api_key", Text), ("profit_margin", Numeric),
    ("currency_diff_percent", Numeric), ("style", Text),
    ("is_active", Boolean), ("display_name", Text),
    ("icon_emoji", Text), ("sort_order", Integer),
    ("sync_enabled", Boolean), ("sync_interval_minutes", Integer),
    ("last_sync_at", _DT), ("last_sync_status", Text),
    ("last_sync_error", Text), ("last_sync_product_count", Integer),
    ("sync_errors_count", Integer), ("auto_purchase_enabled", Boolean),
    ("auto_purchase_threshold", Numeric), ("provider_balance", Numeric),
    ("last_balance_check", _DT), ("auto_purchase_error", Text),
    ("notes", Text), ("created_at", _DT), ("updated_at", _DT),
])
_FOLDERS = _table("supplier_folders", [
    ("id", BigInteger), ("supplier_id", BigInteger),
    ("parent_id", BigInteger), ("name", Text), ("slug", Text),
    ("path", Text), ("sort_order", Integer), ("icon", Text),
    ("is_visible", Boolean), ("created_at", _DT), ("updated_at", _DT),
])
_PRODUCTS = _table("supplier_products", [
    ("id", BigInteger), ("supplier_id", BigInteger),
    ("external_id", Text), ("name", Text), ("description", Text),
    ("image_url", Text), ("category", Text), ("folder_id", BigInteger),
    ("cost_price", Numeric), ("selling_price", Numeric),
    ("manual_price", Numeric), ("fixed_profit", Numeric),
    ("currency", Text), ("stock", Integer), ("is_unlimited", Boolean),
    ("is_available", Boolean), ("is_visible", Boolean),
    ("show_in_local", Boolean), ("raw_data", _JSON),
    ("last_synced_at", _DT), ("description_synced_at", _DT),
    ("created_at", _DT), ("updated_at", _DT),
])
_TABLES = (_SUPPLIERS, _FOLDERS, _PRODUCTS)


# ------------------------------------------------------------------
# Configuration / engines
# ------------------------------------------------------------------

def _catalog_url() -> str:
    return (os.getenv(ENV_NAME) or "").strip()


def is_configured() -> bool:
    """True when the second database address is set (value never shown)."""
    return bool(_catalog_url())


def _safe_error(exc: BaseException) -> str:
    """Error text with any credential-bearing URL scrubbed out."""
    msg = str(exc) or exc.__class__.__name__
    url = _catalog_url()
    if url:
        msg = msg.replace(url, "***")
    msg = re.sub(r"://[^/@\s]+@", "://***@", msg)
    return msg[:500]


def _normalize_url(url: str):
    """(async_url, extra_connect_args) from a plain database URL."""
    extra = {}
    scheme, sep, rest = url.partition("://")
    if not sep:
        return url, extra
    scheme = scheme.lower()
    scheme = {
        "postgres": "postgresql+asyncpg",
        "postgresql": "postgresql+asyncpg",
        "sqlite": "sqlite+aiosqlite",
        "mysql": "mysql+asyncmy",
    }.get(scheme, scheme)
    url = f"{scheme}://{rest}"
    if scheme.endswith("+asyncpg"):
        # asyncpg rejects libpq-style sslmode; translate it.
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        sslmode = query.pop("sslmode", None)
        query.pop("channel_binding", None)
        if sslmode and sslmode.lower() not in ("disable", "allow", "prefer"):
            extra["ssl"] = True
        url = urlunsplit(parts._replace(query=urlencode(query)))
    return url, extra


_ENGINES: dict = {}
_COLUMNS_CACHE: dict = {}
_WARNED_AT: dict = {}
_MIRROR_LOCK = asyncio.Lock()


def _get_engine(kind: str):
    """Small second-database engine; ``kind`` is 'read' or 'mirror'.

    Read engine: tiny pool, short timeouts, so a dead second
    database hides supplier 8 fast instead of hanging pages.
    Mirror engine: same small pool, longer command timeout for
    batch upserts. Cached per URL, so an env change is picked up
    without a restart of the module.
    """
    url = _catalog_url()
    if not url:
        return None
    key = (url, kind)
    engine = _ENGINES.get(key)
    if engine is not None:
        return engine
    async_url, extra = _normalize_url(url)
    read = kind == "read"
    connect_args = dict(extra)
    if "+asyncpg" in async_url:
        connect_args.update(
            timeout=3 if read else 5,
            command_timeout=5 if read else 30,
            # Safe behind a transaction pooler; catalog is small.
            # v304: SQLAlchemy's own prepared-statement cache must
            # be off too, else asyncpg raises "prepared statement
            # does not exist" through PgBouncer and supplier-8
            # folders render empty while counts still show.
            statement_cache_size=0,
            prepared_statement_cache_size=0,
            server_settings={"lc_messages": "C"},
        )
    elif "+aiosqlite" in async_url:
        connect_args.setdefault("timeout", 3 if read else 10)
    kwargs: dict[str, Any] = {"connect_args": connect_args}
    if ":memory:" not in async_url:
        kwargs.update(
            pool_size=2,
            max_overflow=0,
            pool_timeout=2 if read else 5,
            pool_recycle=300,
            pool_pre_ping=True,
        )
    engine = create_async_engine(async_url, **kwargs)
    _ENGINES[key] = engine
    return engine


def _session_factory(kind: str):
    engine = _get_engine(kind)
    if engine is None:
        return None
    return async_sessionmaker(
        bind=engine, autoflush=False, expire_on_commit=False)


async def dispose_catalog_engines() -> None:
    """Dispose cached engines (shutdown / tests)."""
    engines = list(_ENGINES.values())
    _ENGINES.clear()
    _COLUMNS_CACHE.clear()
    for engine in engines:
        try:
            await engine.dispose()
        except Exception:
            pass


def _warn_throttled(key: str, message: str, *args) -> None:
    now = time.monotonic()
    if now - _WARNED_AT.get(key, 0.0) >= _WARN_EVERY:
        _WARNED_AT[key] = now
        logger.warning(message, *args)


async def _existing_columns(engine, table_name: str) -> list:
    """Column names that really exist in that database (cached)."""
    cache_key = (str(engine.url), table_name)
    cached = _COLUMNS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    def _load(sync_conn):
        from sqlalchemy.exc import NoSuchTableError
        try:
            return [c["name"]
                    for c in inspect(sync_conn).get_columns(table_name)]
        except NoSuchTableError:  # sqlite raises, postgres returns []
            return []

    if isinstance(engine, AsyncEngine):
        async with engine.connect() as conn:
            columns = await conn.run_sync(_load)
    else:  # plain sync engine (injected factories in tests/tools)
        def _load_sync():
            with engine.connect() as conn:
                return _load(conn)
        columns = await asyncio.to_thread(_load_sync)
    if columns:  # missing table: do not cache, it may be created later
        _COLUMNS_CACHE[cache_key] = columns
    return columns


def _invalidate_columns() -> None:
    _COLUMNS_CACHE.clear()


# ------------------------------------------------------------------
# Flag in site_settings (default 0)
# ------------------------------------------------------------------
_TRUTHY = frozenset({"1", "true", "yes", "on"})


async def is_enabled(session) -> bool:
    """Flag value from the main database; missing/error means OFF.

    Read inside a savepoint so a missing site_settings table cannot
    poison the caller's transaction. No caching: one primary-key
    lookup per overlay call, toggles apply immediately.
    """
    if session is None:
        return False
    try:
        async with session.begin_nested():
            row = (await session.execute(text(
                "SELECT value FROM site_settings WHERE name = :name"),
                {"name": FLAG_NAME})).first()
    except Exception as exc:
        logger.warning("supplier8 catalog flag read failed, "
                       "treating as OFF: %s", _safe_error(exc))
        return False
    return bool(row and str(row[0]).strip().lower() in _TRUTHY)


async def ensure_flag(session) -> bool:
    """Create site_settings + the flag row (default '0') if absent.

    Caller owns the transaction and commits. Returns the flag value.
    """
    await session.execute(text(
        "CREATE TABLE IF NOT EXISTS site_settings "
        "(name TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')"))
    await session.execute(text(
        "INSERT INTO site_settings (name, value) VALUES (:name, '0') "
        "ON CONFLICT (name) DO NOTHING"), {"name": FLAG_NAME})
    return await is_enabled(session)


async def set_enabled(session, enabled: bool) -> bool:
    """Set the flag ('1'/'0'). Caller owns the transaction/commits."""
    await session.execute(text(
        "CREATE TABLE IF NOT EXISTS site_settings "
        "(name TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')"))
    await session.execute(text(
        "INSERT INTO site_settings (name, value) VALUES (:name, :value) "
        "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value"),
        {"name": FLAG_NAME, "value": "1" if enabled else "0"})
    return bool(enabled)


# ------------------------------------------------------------------
# Overlay (read path)
# ------------------------------------------------------------------

def _field(row, name):
    if isinstance(row, Mapping):
        return row.get(name)
    return getattr(row, name, None)


def _supplier_id(row) -> Optional[int]:
    try:
        return int(_field(row, "supplier_id"))
    except (TypeError, ValueError):
        return None


def _detached_copy(row, overrides: Mapping):
    """Copy of ``row`` carrying ``overrides``; original untouched.

    ORM rows become a new transient instance of the same class with
    column values copied (mutable values deep-copied), never added
    to any session, so flushing the caller's session cannot write
    second-database values back into the main database. Mappings
    become plain dicts. Relationship attributes are not copied
    (SupplierProduct has none).
    """
    if isinstance(row, Mapping):
        out = {k: _copy.deepcopy(v) for k, v in row.items()}
        for key, value in overrides.items():
            if key not in _IDENTITY_FIELDS:
                out[key] = _copy.deepcopy(value)
        return out
    try:
        out = row.__class__()
    except Exception:
        out = object.__new__(row.__class__)
    table = getattr(row, "__table__", None)
    if table is not None:
        names = [c.key for c in table.columns]
    else:
        names = [k for k in vars(row) if not k.startswith("_")]
    for name in names:
        try:
            setattr(out, name, _copy.deepcopy(getattr(row, name, None)))
        except Exception:
            pass
    for key, value in overrides.items():
        if key not in _IDENTITY_FIELDS:
            try:
                setattr(out, key, _copy.deepcopy(value))
            except Exception:
                pass
    return out


async def _fetch_catalog_products(external_ids: list) -> dict:
    """{external_id: row-dict} from the second database. Raises."""
    factory = _session_factory("read")
    engine = _get_engine("read")
    if factory is None or engine is None:
        raise RuntimeError("second database is not configured")
    existing = await _existing_columns(engine, _PRODUCTS.name)
    columns = [c.name for c in _PRODUCTS.columns if c.name in existing]
    if "external_id" not in columns or "supplier_id" not in columns:
        raise RuntimeError("supplier_products missing in second database")
    found: dict = {}
    async with factory() as session:
        for start in range(0, len(external_ids), 500):
            chunk = external_ids[start:start + 500]
            order = [_PRODUCTS.c.id.desc()]
            if "updated_at" in columns:
                order.insert(0, _PRODUCTS.c.updated_at.desc().nulls_last())
            stmt = (
                select(*[_PRODUCTS.c[c] for c in columns])
                .where(_PRODUCTS.c.supplier_id == SUPPLIER8_ID)
                .where(_PRODUCTS.c.external_id.in_(chunk))
                .order_by(*order)
            )
            rows = (await session.execute(stmt)).mappings().all()
            for row in rows:
                # Newest row wins if duplicates ever appear there.
                found.setdefault(str(row["external_id"]), dict(row))
    return found


async def overlay_products(rows, session) -> list:
    """Overlay supplier-8 rows with second-database values.

    Flag OFF (or no supplier-8 rows): ``rows`` returned exactly as
    given, same list, same objects. Flag ON: new list, same order;
    non-supplier-8 rows are the same objects, supplier-8 rows are
    detached copies with second-database values, and supplier-8
    rows with no usable second-database counterpart (unconfigured /
    down / slow / absent there) are removed. Never raises for
    second-database problems.
    """
    if not rows:
        return rows
    targets = [r for r in rows if _supplier_id(r) == SUPPLIER8_ID]
    if not targets:
        return rows
    if not await is_enabled(session):
        return rows
    if not is_configured():
        _warn_throttled(
            "unconfigured",
            "supplier8 catalog flag is ON but %s is not set; "
            "hiding supplier-8 products", ENV_NAME)
        return [r for r in rows if _supplier_id(r) != SUPPLIER8_ID]
    external_ids = []
    for row in targets:
        ext = _field(row, "external_id")
        if ext is not None and str(ext) != "":
            external_ids.append(str(ext))
    try:
        catalog = await asyncio.wait_for(
            _fetch_catalog_products(sorted(set(external_ids))),
            timeout=_READ_TIMEOUT)
    except Exception as exc:
        _invalidate_columns()
        _warn_throttled(
            "unreachable",
            "supplier8 catalog second database unavailable (%s); "
            "hiding supplier-8 products", _safe_error(exc))
        return [r for r in rows if _supplier_id(r) != SUPPLIER8_ID]
    out = []
    hidden = 0
    for row in rows:
        if _supplier_id(row) != SUPPLIER8_ID:
            out.append(row)
            continue
        ext = _field(row, "external_id")
        counterpart = catalog.get(str(ext)) if ext is not None else None
        if counterpart is None:
            hidden += 1
            continue
        out.append(_detached_copy(row, counterpart))
    if hidden:
        _warn_throttled(
            "missing",
            "supplier8 catalog: %d product(s) absent from the "
            "second database were hidden", hidden)
    return out


async def overlay_one(prod, session):
    """Single-product overlay; ``None`` means "hide this product".

    Flag OFF or non-supplier-8: ``prod`` itself. Flag ON: detached
    copy with second-database values, or ``None`` when the second
    database cannot supply it.
    """
    if prod is None or _supplier_id(prod) != SUPPLIER8_ID:
        return prod
    result = await overlay_products([prod], session)
    return result[0] if result else None


async def fetch_catalog_external_ids() -> set:
    """All supplier-8 external_ids in the catalog DB (ids only).

    v421: the sync circuit breaker counts existing products from
    BOTH databases; the catalog holds rows the main DB no longer
    lists, and counting main alone stopped every normal sync.
    Streams in chunks; only the id set is held. Raises on failure
    so the caller can fall back to main-only counting (safe stop).
    """
    factory = _session_factory("read")
    if factory is None:
        raise RuntimeError("second database is not configured")
    ids: set = set()
    async with factory() as session:
        result = await session.stream(
            select(_PRODUCTS.c.external_id).where(
                _PRODUCTS.c.supplier_id == SUPPLIER8_ID))
        async for row in result:
            if row[0]:
                ids.add(str(row[0]))
    return ids


async def ping_catalog() -> bool:
    """True when the second database answers a trivial query."""
    factory = _session_factory("read")
    if factory is None:
        return False

    async def _ping():
        async with factory() as session:
            await session.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_ping(), timeout=_PING_TIMEOUT)
        return True
    except Exception:
        return False


# ------------------------------------------------------------------
# Mirror (write path): main -> second, upsert only, never delete
# ------------------------------------------------------------------

def _upsert_stmt(table, rows: list, write_columns: list, dialect: str):
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as _insert
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        raise RuntimeError(f"unsupported second-database dialect: {dialect}")
    stmt = _insert(table).values(rows)
    updates = {c: stmt.excluded[c] for c in write_columns if c != "id"}
    return stmt.on_conflict_do_update(index_elements=["id"], set_=updates)


def _normalize_value(name, value):
    if name == "raw_data" and isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            return value
        return parsed if isinstance(parsed, (dict, list)) else value
    return value


async def _mirror_inner(report: dict, batch_size: int,
                        main_session_factory, catalog_session_factory):
    if main_session_factory is None:
        from bot.database.main import Database
        main_session_factory = Database().session
    if catalog_session_factory is None:
        catalog_session_factory = _session_factory("mirror")

    async with main_session_factory() as main:
        # session.bind is the AsyncEngine; get_bind() would return
        # its sync twin, whose connect() cannot be awaited.
        main_engine = getattr(main, "bind", None) or main.get_bind()
        # Learn the second database's shape from a probe session so
        # injected factories (tests) work the same as the real one.
        async with catalog_session_factory() as probe:
            catalog_engine = getattr(probe, "bind", None) or probe.get_bind()
            dialect = catalog_engine.dialect.name
        plan = {}
        for table in _TABLES:
            main_cols = await _existing_columns(main_engine, table.name)
            catalog_cols = await _existing_columns(catalog_engine, table.name)
            if not main_cols or not catalog_cols:
                raise RuntimeError(
                    f"table {table.name} missing in "
                    f"{'main' if not main_cols else 'second'} database")
            read_cols = [c.name for c in table.columns
                         if c.name in main_cols and c.name in catalog_cols]
            if "id" not in read_cols:
                raise RuntimeError(f"table {table.name} has no usable id")
            plan[table.name] = (table, read_cols, catalog_cols)

        # Identity guard: the initial copy preserved ids, and the
        # mirror upserts by id. If the second database ever holds
        # the same external_id/path under a DIFFERENT id, upserting
        # by id would silently duplicate the catalog (or die on a
        # unique index with a cryptic error). Fail loudly instead;
        # overlay keeps reading the second database meanwhile.
        async def catalog_identity(table, key_column):
            _, _, catalog_cols = plan[table.name]
            if key_column not in catalog_cols or "supplier_id" not in catalog_cols:
                return {}
            async with catalog_session_factory() as catalog:
                rows = (await catalog.execute(
                    select(table.c.id, table.c[key_column])
                    .where(table.c.supplier_id == SUPPLIER8_ID))).all()
            identity: dict = {}
            for row_id, key in rows:
                if key is not None:
                    identity.setdefault(str(key), set()).add(row_id)
            return identity

        folder_identity = await catalog_identity(_FOLDERS, "path")
        product_identity = await catalog_identity(_PRODUCTS, "external_id")

        def check_identity(identity, key, row_id, what):
            known = identity.get(str(key)) if key is not None else None
            return not (known and row_id not in known)

        async def upsert(table, rows, write_columns):
            if not rows:
                return
            stmt = _upsert_stmt(table, rows, write_columns, dialect)
            async with catalog_session_factory() as catalog:
                await catalog.execute(stmt)
                await catalog.commit()
            report["batches"] += 1

        # --- supplier row (secrets blanked, never mirrored) ---
        table, read_cols, catalog_cols = plan[_SUPPLIERS.name]
        read_cols = [c for c in read_cols
                     if c not in _SECRET_SUPPLIER_FIELDS]
        row = (await main.execute(
            select(*[_SUPPLIERS.c[c] for c in read_cols])
            .where(_SUPPLIERS.c.id == SUPPLIER8_ID))).mappings().first()
        if row is None:
            raise RuntimeError("supplier 8 not found in main database")
        supplier_row = {c: _normalize_value(c, row[c]) for c in read_cols}
        write_cols = list(read_cols)
        for secret in _SECRET_SUPPLIER_FIELDS:
            if secret in catalog_cols:
                supplier_row[secret] = ""
                write_cols.append(secret)
        await upsert(table, [supplier_row], write_cols)
        report["supplier_rows"] = 1

        # --- folders, parents before children (self FK) ---
        table, read_cols, _ = plan[_FOLDERS.name]
        folder_rows = [dict(r) for r in (await main.execute(
            select(*[_FOLDERS.c[c] for c in read_cols])
            .where(_FOLDERS.c.supplier_id == SUPPLIER8_ID)
            .order_by(_FOLDERS.c.id))).mappings().all()]
        ordered, emitted, pending = [], set(), list(folder_rows)
        known_ids = {r["id"] for r in folder_rows}
        while pending:
            ready = [r for r in pending
                     if r.get("parent_id") is None
                     or r.get("parent_id") not in known_ids
                     or r.get("parent_id") in emitted]
            if not ready:  # cycle in source data: keep id order
                ready = pending[:1]
            for r in ready:
                ordered.append(r)
                emitted.add(r["id"])
                pending.remove(r)
        ordered = [r for r in ordered if check_identity(
            folder_identity, r.get("path"), r["id"], "folder")]
        for start in range(0, len(ordered), batch_size):
            chunk = [{c: _normalize_value(c, r.get(c)) for c in read_cols}
                     for r in ordered[start:start + batch_size]]
            await upsert(table, chunk, read_cols)
            report["folder_rows"] += len(chunk)

        # --- products, keyset batches (bounded memory) ---
        table, read_cols, _ = plan[_PRODUCTS.name]
        last_id = 0
        while True:
            rows = (await main.execute(
                select(*[_PRODUCTS.c[c] for c in read_cols])
                .where(_PRODUCTS.c.supplier_id == SUPPLIER8_ID)
                .where(_PRODUCTS.c.id > last_id)
                .order_by(_PRODUCTS.c.id)
                .limit(batch_size))).mappings().all()
            if not rows:
                break
            rows = [r for r in rows if check_identity(
                product_identity, r.get("external_id"),
                r["id"], "product")]
            chunk = [{c: _normalize_value(c, r[c]) for c in read_cols}
                     for r in rows]
            await upsert(table, chunk, read_cols)
            report["product_rows"] += len(chunk)
            last_id = max(r["id"] for r in rows)
            if len(rows) < batch_size:
                break
        # Read-only use of the main session; leave no transaction
        # holding a snapshot on the main database.
        await main.rollback()


async def mirror_supplier8(*, batch_size: int = 500,
                           main_session_factory=None,
                           catalog_session_factory=None) -> dict:
    """Mirror supplier 8 from the main database to the second one.

    Upsert only, batched, nothing deleted on either side; supplier
    ``api_key``/``api_url`` are blanked in the second database.
    Never raises. Returns a report dict::

        {"status": "success"|"skipped"|"failed",
         "configured": bool, "reason": str|None,
         "supplier_rows": int, "folder_rows": int,
         "product_rows": int, "batches": int,
         "error": str|None}   # sanitized, no credentials

    ``skipped`` = second database not configured, or a mirror is
    already running. A failed mirror may have copied some batches;
    the next mirror re-upserts everything idempotently.
    """
    report = {
        "status": "failed",
        "configured": bool(catalog_session_factory) or is_configured(),
        "reason": None,
        "supplier_rows": 0,
        "folder_rows": 0,
        "product_rows": 0,
        "batches": 0,
        "error": None,
    }
    if catalog_session_factory is None and not is_configured():
        report.update(status="skipped", reason="not_configured")
        return report
    if _MIRROR_LOCK.locked():
        report.update(status="skipped", reason="already_running")
        return report
    async with _MIRROR_LOCK:
        try:
            await asyncio.wait_for(
                _mirror_inner(report, max(1, int(batch_size)),
                              main_session_factory,
                              catalog_session_factory),
                timeout=_MIRROR_TIMEOUT)
            report["status"] = "success"
            logger.info(
                "supplier8 catalog mirror done: supplier=%d "
                "folders=%d products=%d batches=%d",
                report["supplier_rows"], report["folder_rows"],
                report["product_rows"], report["batches"])
        except Exception as exc:
            _invalidate_columns()
            report["status"] = "failed"
            report["error"] = _safe_error(exc)
            logger.warning("supplier8 catalog mirror failed: %s",
                           report["error"])
    return report
