"""Manual visibility overrides («التحكم بالظهور», 2026-12-26).

The owner can switch off a whole supplier/local section, a category
inside it, or one product from /shop/settings/visibility. Choices
live in visibility_overrides and are applied immediately to
supplier_products.is_visible / local_subscriptions.is_active (the
flags every customer path already filters on, bot and site), and
supplier sync consults them so a manual OFF is never revived by a
sync and a manual ON is never hidden by one.

Node keys (path, ``|`` separated):
  sup:<supplier_id>                       whole supplier
  sup:<supplier_id>|<section>             category part 1
  sup:<supplier_id>|<section>|<category>  category part 2+
  prod:<supplier_product_id>              one supplier product
  local / local|<category> / lprod:<id>   local subscriptions

Semantics: any ancestor OFF hides everything under it; turning the
ancestor back ON restores each child's own state (child overrides
are never rewritten). A product override ON explicitly enables a
product that baseline rules hide («خدمات أخرى»/«مجانية»/Netflix stay
hidden by default; only an explicit per-product ON shows one, and
an ancestor OFF still wins over it).
"""
from __future__ import annotations

SEP = "|"

CREATE_SQL = (
    "CREATE TABLE IF NOT EXISTS visibility_overrides "
    "(node_key TEXT PRIMARY KEY, enabled BOOLEAN NOT NULL, "
    "updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"
)


def split_category(category):
    """(section, sub) from a stored category like 'أرقام التفعيل / WhatsApp'."""
    parts = [p.strip() for p in str(category or "").split("/") if p.strip()]
    if not parts:
        return ("بدون قسم", "")
    if len(parts) == 1:
        return (parts[0], "")
    return (parts[0], " / ".join(parts[1:]))


def supplier_node_keys(supplier_id, category):
    section, sub = split_category(category)
    keys = [f"sup:{supplier_id}", f"sup:{supplier_id}{SEP}{section}"]
    if sub:
        keys.append(f"sup:{supplier_id}{SEP}{section}{SEP}{sub}")
    return keys


def local_node_keys(category):
    cat = str(category or "").strip() or "بدون قسم"
    return ["local", f"local{SEP}{cat}"]


def baseline_hidden(name, category):
    """Owner's standing hides: Netflix, «خدمات أخرى», «مجانية»,
    and the v243 permanent blocklist (Israel ban).  A manual
    per-product ON must never revive a blocked product, so
    effective_visible checks the blocklist before the override."""
    n = str(name or "")
    if ("netflix" in n.lower()
            or "خدمات أخرى" in str(category or "")
            or "مجاني" in n):
        return True
    try:
        from bot.misc.services.blocklist import is_blocked
        return is_blocked(name, category)
    except Exception:
        return False


def effective_visible(overrides, node_keys, product_key, name, category,
                      is_available=True):
    """Effective customer visibility for one product.

    overrides: dict node_key -> bool. Ancestor OFF wins over
    everything; product OFF hides; product ON beats baseline hides
    but not an ancestor OFF; otherwise baseline rules decide.
    """
    # v243: permanent blocklist beats every override, including a
    # manual per-product ON.
    try:
        from bot.misc.services.blocklist import is_blocked
        if is_blocked(name, category):
            return False
    except Exception:
        pass
    for key in node_keys:
        if overrides.get(key) is False:
            return False
    prod = overrides.get(product_key)
    if prod is False:
        return False
    if prod is True:
        return bool(is_available)
    if baseline_hidden(name, category):
        return False
    return bool(is_available)


async def load_overrides(session):
    """All overrides as dict; {} when the table does not exist yet."""
    from sqlalchemy import text
    try:
        rows = (await session.execute(text(
            "SELECT node_key, enabled FROM visibility_overrides"))).all()
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        return {}
    return {str(k): bool(v) for k, v in rows}
