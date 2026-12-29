"""v243: global permanent blocklist + hidden-supplier schema.

Owner decision 2026-12-29: Israel is banned completely from the
whole store -- every supplier, bot and shop, sections, search,
featured, detail and purchase.  Sync must never show or transfer a
blocked product, even when a supplier re-lists it.

Two layers:
  1. Code-level terms (``CODE_TERMS``) that always apply, even if
     the admin table is empty or unreachable.
  2. An admin-editable ``blocked_terms`` table (auto-created and
     seeded with the Israel variants) so the owner can add more
     countries/services from the panel without a code change.

Matching is careful: whole-token matching on normalized text (no
bare ``il`` substring, so "Brazil"/"Chile"/"profile" never match),
plus the +972 dialing prefix in name/external_id/raw phone fields,
plus raw country fields compared as whole values.

This module also owns the v243 auto-DDL (no manual migration):
``suppliers.is_hidden``, ``supplier_products.is_blocked`` and the
``blocked_terms`` table, following the local_categories /
currency_diff ensure patterns.
"""
from __future__ import annotations

import logging
import re
import unicodedata

logger = logging.getLogger(__name__)

# Always-on terms.  Normalized before matching (see _normalize).
CODE_TERMS = (
    "israel",
    "israeli",
    "إسرائيل",
    "اسرائيل",
    "ישראל",
    "+972",
)

# Seeded into blocked_terms so the owner sees (and can extend) them.
SEED_TERMS = CODE_TERMS

_DDL = (
    "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS "
    "is_hidden BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE supplier_products ADD COLUMN IF NOT EXISTS "
    "is_blocked BOOLEAN NOT NULL DEFAULT FALSE",
    "CREATE TABLE IF NOT EXISTS blocked_terms ("
    "id BIGSERIAL PRIMARY KEY, "
    "term TEXT NOT NULL UNIQUE, "
    "is_active BOOLEAN NOT NULL DEFAULT TRUE, "
    "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
    "updated_at TIMESTAMPTZ NOT NULL DEFAULT now())",
)

_SCHEMA_READY = False


async def ensure_v243_schema(session=None) -> bool:
    """Create v243 columns/table once per process. Never raises.

    Pass an open session to run inside the caller's transaction
    (caller commits); otherwise opens its own session and commits.
    """
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return True
    try:
        from sqlalchemy import text
        if session is not None:
            for stmt in _DDL:
                await session.execute(text(stmt))
            for term in SEED_TERMS:
                await session.execute(text(
                    "INSERT INTO blocked_terms (term) VALUES (:t) "
                    "ON CONFLICT (term) DO NOTHING"), {"t": term})
        else:
            from bot.database.main import Database
            async with Database().session() as _s:
                await ensure_v243_schema(_s)
                await _s.commit()
                return True
    except Exception as e:  # pragma: no cover - live DB guard
        logger.warning("v243 schema ensure failed (will retry): %s", e)
        return False
    _SCHEMA_READY = True
    return True


async def load_blocked_terms(session) -> tuple:
    """Code terms + active admin terms (normalized, de-duplicated)."""
    terms = list(CODE_TERMS)
    try:
        from sqlalchemy import text
        rows = (await session.execute(text(
            "SELECT term FROM blocked_terms WHERE is_active"))).all()
        for (term,) in rows:
            if term and str(term).strip():
                terms.append(str(term).strip())
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
    seen, out = set(), []
    for term in terms:
        key = _normalize(term)
        if key and key not in seen:
            seen.add(key)
            out.append(term)
    return tuple(out)


# ---------------------------------------------------------------------------
# Matching (pure, unit-tested)
# ---------------------------------------------------------------------------

_AR_DIACRITICS = re.compile(r"[ً-ٰٟ]")
_AR_FOLD = str.maketrans({
    "إ": "ا", "أ": "ا", "آ": "ا", "ٱ": "ا",
    "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي",
})


def _normalize(value) -> str:
    """Lowercase + Arabic folding so إسرائيل/اسرائيل match one term."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = _AR_DIACRITICS.sub("", text)
    text = text.translate(_AR_FOLD)
    return text.lower().strip()


def _term_pattern(term: str):
    """Whole-token regex for one term, or None for the +972 prefix.

    Token boundaries are non-letter/non-digit, so "israel" matches
    "Israel - Telegram" and "sms-telegram-israel" but never
    "israeli" (its own term) or a longer word containing it.
    """
    norm = _normalize(term)
    if not norm:
        return None
    if norm == "+972":
        return None  # handled by _has_972
    return re.compile(
        r"(?<![^\W\d_])" + re.escape(norm) + r"(?![^\W\d_])",
        re.UNICODE)


_PATTERN_CACHE: dict = {}


def _patterns(terms):
    key = tuple(terms or ())
    cached = _PATTERN_CACHE.get(key)
    if cached is None:
        cached = [p for p in (_term_pattern(t) for t in key) if p]
        if len(_PATTERN_CACHE) > 8:
            _PATTERN_CACHE.clear()
        _PATTERN_CACHE[key] = cached
    return cached


def _has_972(value) -> bool:
    """+972 dialing prefix as a phone prefix, not a random digit run."""
    text = str(value or "")
    return bool(re.search(r"(?<![\d])\+?972(?=[\s\-]?\d)", text)
                and ("+972" in text or re.search(
                    r"(?<![\d])972[\s\-]\d", text)))


_COUNTRY_KEYS = (
    "country", "country_name", "country_code", "country_id",
    "dial_code", "phone_code", "prefix",
)


def _raw_country_values(raw) -> list:
    values = []
    if isinstance(raw, dict):
        for key in _COUNTRY_KEYS:
            value = raw.get(key)
            if isinstance(value, dict):
                for sub in ("name", "code", "country_code", "dial_code"):
                    if value.get(sub) is not None:
                        values.append(str(value[sub]))
            elif value is not None:
                values.append(str(value))
        for key in ("raw", "service", "item", "offers"):
            nested = raw.get(key)
            if isinstance(nested, dict):
                values.extend(_raw_country_values(nested))
            elif isinstance(nested, list):
                for item in nested[:20]:
                    values.extend(_raw_country_values(item))
    return values


def is_blocked(name=None, category=None, external_id=None, raw=None,
               terms=None) -> bool:
    """True when a product matches the permanent blocklist.

    Checks name, category and external_id as whole tokens, the
    +972 prefix in name/external_id, and raw country fields as
    whole values (so a country_code of "IL" alone does not match:
    only explicit Israel terms / +972 do).
    """
    terms = tuple(terms) if terms else CODE_TERMS
    patterns = _patterns(terms)
    for value in (name, category, external_id):
        norm = _normalize(value)
        if norm and any(p.search(norm) for p in patterns):
            return True
    if _has_972(name) or _has_972(external_id):
        return True
    for value in _raw_country_values(raw):
        norm = _normalize(value)
        if norm and any(p.fullmatch(norm) for p in patterns):
            return True
        if _has_972(value) or norm in ("+972", "972"):
            return True
    return False


def product_is_blocked(product, terms=None) -> bool:
    """Blocklist check for an ORM row / namespace product."""
    if getattr(product, "is_blocked", False):
        return True
    return is_blocked(
        getattr(product, "name", None),
        getattr(product, "category", None),
        getattr(product, "external_id", None),
        getattr(product, "raw_data", None),
        terms=terms,
    )


async def sweep_blocked_products(session, terms=None) -> int:
    """Hide every currently visible/moved blocked product.

    Runs at startup and after admin term edits.  Bounded scan of
    visible-or-featured rows only (name/category/external_id/raw);
    returns how many rows were hidden.  Caller commits.
    """
    from sqlalchemy import select, text
    await ensure_v243_schema(session)
    if terms is None:
        terms = await load_blocked_terms(session)
    rows = (await session.execute(text(
        "SELECT id, name, category, external_id, raw_data "
        "FROM supplier_products "
        "WHERE is_visible OR show_in_local"))).all()
    blocked_ids = [
        int(r[0]) for r in rows
        if is_blocked(r[1], r[2], r[3], r[4], terms=terms)
    ]
    # Local (featured) subscriptions are owner-created; the ban is
    # store-wide, so a matching local row is deactivated too.
    try:
        local_rows = (await session.execute(text(
            "SELECT id, name, category FROM local_subscriptions "
            "WHERE is_active"))).all()
        local_ids = [
            int(r[0]) for r in local_rows
            if is_blocked(r[1], r[2], None, None, terms=terms)
        ]
    except Exception:
        local_ids = []
    for i in range(0, len(blocked_ids), 500):
        chunk = blocked_ids[i:i + 500]
        params = {f"i{j}": pid for j, pid in enumerate(chunk)}
        marks = ", ".join(f":i{j}" for j in range(len(chunk)))
        await session.execute(text(
            "UPDATE supplier_products SET is_visible = FALSE, "
            "show_in_local = FALSE, is_blocked = TRUE "
            f"WHERE id IN ({marks})"), params)
    for i in range(0, len(local_ids), 500):
        chunk = local_ids[i:i + 500]
        params = {f"i{j}": pid for j, pid in enumerate(chunk)}
        marks = ", ".join(f":i{j}" for j in range(len(chunk)))
        await session.execute(text(
            "UPDATE local_subscriptions SET is_active = FALSE "
            f"WHERE id IN ({marks})"), params)
    if blocked_ids or local_ids:
        logger.info("v243 blocklist sweep hid %d supplier + %d local rows",
                    len(blocked_ids), len(local_ids))
    return len(blocked_ids) + len(local_ids)


async def hidden_supplier_ids(session) -> set:
    """Ids of active-but-hidden suppliers ({} before DDL exists)."""
    try:
        from sqlalchemy import text
        rows = (await session.execute(text(
            "SELECT id FROM suppliers WHERE is_hidden"))).all()
        return {int(r[0]) for r in rows}
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        return set()
