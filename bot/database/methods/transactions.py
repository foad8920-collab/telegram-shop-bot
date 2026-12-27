from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select, exists, delete as sa_delete, update as sa_update
from sqlalchemy.exc import IntegrityError, OperationalError, DBAPIError

from bot.database.models import User, ItemValues, Goods, Categories, BoughtGoods, Payments, Operations
from bot.database.models.main import PromoCodes, PromoCodeUsages, CartItems, ReferralEarnings
from bot.database import Database
from bot.misc import EnvKeys
from bot.database.methods.read import (
    invalidate_user_cache, invalidate_stats_cache, invalidate_item_cache,
    invalidate_category_cache, promo_rule_error,
)
from bot.database.methods.cache_utils import safe_create_task
from bot.database.methods.pricing import effective_price, apply_promo_discount
from bot.database.methods.audit import log_audit
from typing import Optional, List, Dict, Any

# Canonical promo error code (from promo_rule_error) -> user-facing key per call site.
_BUY_PROMO_ERRORS = {
    "not_found": "promo_invalid",
    "inactive": "promo_invalid",
    "wrong_type": "promo_invalid",
    "expired": "promo_expired",
    "max_uses": "promo_max_uses",
    "already_used": "promo_already_used",
    "wrong_item": "promo_wrong_item",
    "wrong_category": "promo_wrong_category",
}
_REDEEM_PROMO_ERRORS = {
    "not_found": "promo.not_found",
    "inactive": "promo.inactive",
    "wrong_type": "promo.not_balance_type",
    "expired": "promo.expired",
    "max_uses": "promo.max_uses_reached",
    "already_used": "promo.already_used",
}


class _Abort(Exception):
    """Abort the current transaction with a user-facing failure code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _split_amount(total: Decimal, n: int) -> list[Decimal]:
    """Split `total` into `n` amounts that sum back to it exactly.

    A cart line is priced as a whole (a fixed promo comes off the line once),
    but each delivered unit gets its own BoughtGoods row. Dividing the line by
    n and rounding each share would drift, so the remainder cents are handed
    out one per row: sum(result) == total, always.
    """
    if n <= 0:
        return []
    cents = int((total * 100).to_integral_value())
    base, extra = divmod(cents, n)
    return [
        Decimal(base + (1 if i < extra else 0)) / 100
        for i in range(n)
    ]


async def buy_item_transaction(telegram_id: int, item_name: str, promo_code: str = None) -> tuple[
    bool, str, dict | None]:
    """
    Complete transactional purchase of goods with checks and locks.
    Returns: (success, message, purchase_data)
    """
    max_retries = 3
    for attempt in range(max_retries):
        try:
            async with Database().session() as s:
                # 1. Lock the user to check the balance
                user = (await s.execute(
                    select(User).where(User.telegram_id == telegram_id).with_for_update()
                )).scalars().one_or_none()

                if not user:
                    raise _Abort("user_not_found")

                # 2. Get information about the product
                goods = (await s.execute(
                    select(Goods).where(Goods.name == item_name).with_for_update()
                )).scalars().one_or_none()

                if not goods:
                    raise _Abort("item_not_found")

                # Sale price (if an active sale exists) is the authoritative base;
                # a promo code then stacks on top of it. Computed server-side so a client cannot influence the charged amount.
                price, _on_sale, _original_price = effective_price(goods)
                final_price = price
                discount_info = None

                # 2.5. Apply promo code if provided
                if promo_code:
                    promo = (await s.execute(
                        select(PromoCodes).where(PromoCodes.code == promo_code.upper()).with_for_update()
                    )).scalars().first()

                    err = await promo_rule_error(s, promo, telegram_id, goods=goods)
                    if err:
                        raise _Abort(_BUY_PROMO_ERRORS[err])

                    # Apply discount (clamped: percent in [0,100], result >= 0).
                    final_price = apply_promo_discount(
                        price, promo.discount_type, promo.discount_value, 1
                    )

                    # Record usage
                    promo.current_uses += 1
                    s.add(PromoCodeUsages(promo_id=promo.id, user_id=telegram_id))
                    discount_info = {
                        "code": promo.code,
                        "original_price": float(price),
                        "discount": float(price - final_price),
                    }

                # 3. Checking the balance
                if user.balance < final_price:
                    raise _Abort("insufficient_funds")

                # 4. Receive and lock the goods for purchase (blocking wait for row lock).
                # Prefer an infinite value (never consumed) over finite stock
                # LIMIT 1: only one row is consumed, and without it Postgres locks every stock row of the position for the whole transaction.
                if goods.stock_quantity is not None and goods.stock_quantity > 0:
                    goods.stock_quantity -= 1
                    delivered_value = ""
                else:
                    item_value = (await s.execute(
                        select(ItemValues).where(ItemValues.item_id == goods.id)
                        .order_by(ItemValues.is_infinity.desc(), ItemValues.id)
                        .limit(1)
                        .with_for_update()
                    )).scalars().first()

                    if item_value:
                        delivered_value = item_value.value
                        if not item_value.is_infinity:
                            await s.delete(item_value)
                    else:
                        raise _Abort("out_of_stock")

                # 6. Write off the balance
                user.balance -= final_price

                # 7. Create a purchase record
                bought_item = BoughtGoods(
                    item_name=item_name,
                    value=delivered_value,
                    price=final_price,
                    buyer_id=telegram_id,
                    bought_datetime=datetime.now(timezone.utc),
                    unique_id=uuid4().int >> 65
                )
                s.add(bought_item)
                await s.flush()

                # Build the result before the session block commits on exit.
                result_data = {
                    "item_name": item_name,
                    "value": delivered_value,
                    "price": float(final_price),
                    "new_balance": float(user.balance),
                    "unique_id": bought_item.unique_id,
                    "bought_id": bought_item.id,
                    "bought_datetime": bought_item.bought_datetime.isoformat(),
                }
                if discount_info:
                    result_data["discount"] = discount_info

        except _Abort as e:
            return False, e.code, None

        except IntegrityError as e:
            if "unique_id" in str(e).lower() and attempt < max_retries - 1:
                continue  # Retry with a new unique_id
            await log_audit(
                "purchase_failed",
                level="WARNING",
                user_id=telegram_id,
                resource_type="Item",
                resource_id=item_name,
                details=str(e),
            )
            return False, "transaction_error", None

        except Exception as e:
            await log_audit(
                "purchase_failed",
                level="WARNING",
                user_id=telegram_id,
                resource_type="Item",
                resource_id=item_name,
                details=str(e),
            )
            return False, "transaction_error", None

        # Invalidate caches only after the commit succeeded.
        safe_create_task(invalidate_user_cache(telegram_id))
        safe_create_task(invalidate_stats_cache())
        safe_create_task(invalidate_item_cache(item_name))
        return True, "success", result_data

    return False, "transaction_error", None


async def prepare_stackvault_purchase(telegram_id: int, item_name: str, promo_code: str = None):
    """Read-only validation for the external StackVault purchase."""
    async with Database().session() as s:
        user = (await s.execute(select(User).where(User.telegram_id == telegram_id))).scalars().one_or_none()
        goods = (await s.execute(select(Goods).where(Goods.name == item_name))).scalars().one_or_none()
        if not user:
            return False, "user_not_found", None
        if not goods:
            return False, "item_not_found", None
        if not goods.stackvault_product_id:
            return False, "not_stackvault", None
        price, _, _ = effective_price(goods)
        final_price = price
        if promo_code:
            promo = (await s.execute(select(PromoCodes).where(PromoCodes.code == promo_code.upper()))).scalars().first()
            err = await promo_rule_error(s, promo, telegram_id, goods=goods)
            if err:
                return False, _BUY_PROMO_ERRORS[err], None
            final_price = apply_promo_discount(price, promo.discount_type, promo.discount_value, 1)
        if user.balance < final_price:
            return False, "insufficient_funds", None
        return True, "success", {"product_id": goods.stackvault_product_id, "price": final_price}


async def finalize_stackvault_purchase(telegram_id: int, item_name: str, price: Decimal, delivery, promo_code: str = None):
    """Lock, revalidate, charge, and record a completed StackVault order."""
    try:
        async with Database().session() as s:
            user = (await s.execute(select(User).where(User.telegram_id == telegram_id).with_for_update())).scalars().one_or_none()
            goods = (await s.execute(select(Goods).where(Goods.name == item_name))).scalars().one_or_none()
            if not user or not goods:
                raise _Abort("item_not_found" if not goods else "user_not_found")
            final_price = price
            if promo_code:
                promo = (await s.execute(select(PromoCodes).where(PromoCodes.code == promo_code.upper()).with_for_update())).scalars().first()
                err = await promo_rule_error(s, promo, telegram_id, goods=goods)
                if err:
                    raise _Abort(_BUY_PROMO_ERRORS[err])
                final_price = apply_promo_discount(effective_price(goods)[0], promo.discount_type, promo.discount_value, 1)
                promo.current_uses += 1
                s.add(PromoCodeUsages(promo_id=promo.id, user_id=telegram_id))
            if user.balance < final_price:
                raise _Abort("insufficient_funds_after_stackvault")
            user.balance -= final_price
            bought_item = BoughtGoods(item_name=item_name, value=delivery, price=final_price, buyer_id=telegram_id,
                                      bought_datetime=datetime.now(timezone.utc), unique_id=uuid4().int >> 65)
            s.add(bought_item)
            await s.flush()
            
            #  احتساب الإحالة (إذا كان المستخدم جاء عبر رابط إحالة)
            try:
                await _process_referral_reward_in_session(
                    s, telegram_id, item_name, bought_item.id
                )
            except Exception as e:
                logger.exception("Referral processing failed: %s", e)
            
            result = {"item_name": item_name, "value": delivery, "price": float(final_price),
                      "unique_id": bought_item.unique_id, "bought_id": bought_item.id,
                      "bought_datetime": bought_item.bought_datetime.isoformat()}
    except _Abort as e:
        return False, e.code, None
    except Exception as e:
        await log_audit("stackvault_purchase_failed", level="ERROR", user_id=telegram_id, resource_type="Item", resource_id=item_name, details=str(e))
        return False, "transaction_error", None
    safe_create_task(invalidate_user_cache(telegram_id))
    safe_create_task(invalidate_stats_cache())
    return True, "success", result


async def process_payment_with_referral(
        user_id: int,
        amount: Decimal,
        provider: str,
        external_id: str,
        referral_percent: int = 0
) -> tuple[bool, str]:
    """
    Processing a payment with a referral bonus in one transaction.
    Returns (success, message)
    """

    try:
        async with Database().session() as s:
            # 1. Check the idempotency of the payment
            existing_payment = (await s.execute(
                select(Payments).where(
                    Payments.provider == provider,
                    Payments.external_id == external_id
                ).with_for_update()
            )).scalars().first()

            if existing_payment:
                if existing_payment.status == "succeeded":
                    raise _Abort("already_processed")
                existing_payment.status = "succeeded"
                amount = existing_payment.amount
            else:
                payment = Payments(
                    provider=provider,
                    external_id=external_id,
                    user_id=user_id,
                    amount=amount,
                    currency=EnvKeys.PAY_CURRENCY,
                    status="succeeded"
                )
                s.add(payment)

            # 2. Update the user's balance
            user = (await s.execute(
                select(User).where(User.telegram_id == user_id).with_for_update()
            )).scalars().one()

            user.balance += amount

            # 3. Create a transaction record
            operation = Operations(
                user_id=user_id,
                operation_value=amount,
                operation_time=datetime.now(timezone.utc)
            )
            s.add(operation)

            # 4. Process the referral bonus
            clamped_percent = min(max(referral_percent, 0), 99)
            if clamped_percent > 0 and user.referral_id and user.referral_id != user_id:
                # Quantize to 2 dp to round on write
                referral_amount = (
                        (Decimal(clamped_percent) / Decimal(100)) * amount
                ).quantize(Decimal("0.01"))

                if referral_amount > 0:
                    referrer = (await s.execute(
                        select(User).where(User.telegram_id == user.referral_id).with_for_update()
                    )).scalars().one_or_none()

                    if referrer:
                        referrer.balance += referral_amount
                        await log_audit(
                            "referral_bonus",
                            user_id=user.referral_id,
                            resource_type="User",
                            resource_id=str(user_id),
                            details=f"paid={amount}, bonus={referral_amount}",
                            session=s,
                        )

                        earning = ReferralEarnings(
                            referrer_id=user.referral_id,
                            referral_id=user_id,
                            amount=referral_amount,
                            original_amount=amount
                        )
                        s.add(earning)

            referrer_id = user.referral_id if clamped_percent > 0 else None

    except _Abort as e:
        return False, e.code

    except IntegrityError:
        # Lost the unique(provider, external_id) race — already credited once.
        return False, "already_processed"

    except Exception as e:
        await log_audit(
            "payment_failed",
            level="WARNING",
            user_id=user_id,
            resource_type="Payment",
            details=f"provider={provider}, amount={amount}, error={e}",
        )
        return False, "payment_error"

    safe_create_task(invalidate_user_cache(user_id))
    safe_create_task(invalidate_stats_cache())
    if referrer_id:
        safe_create_task(invalidate_user_cache(referrer_id))

    return True, "success"


async def checkout_cart_transaction(
        user_id: int, expected_total: Decimal | None = None
) -> tuple[bool, str, list | None]:
    """
    Atomic cart checkout — purchase all items from user's cart in one transaction.
    Promo codes are read from cart_items.promo_code and validated at checkout time.

    A promo code is a single redemption, so it discounts a single line — the most
    expensive one it validly applies to. A code that applies to no line at all
    (expired, used up, bound to a different product) is simply dropped from that
    line; the cart view renders the same rule, so the two totals agree and the
    ``expected_total`` guard below catches any drift.

    ``expected_total`` is the total shown to the user on the confirmation dialog.
    If the price/sale changed in between, the recomputed total won't match and the
    checkout aborts with ``price_changed`` instead of silently charging a
    different amount.

    Returns: (success, message, list[purchase_data])
    """
    max_retries = 3
    for attempt in range(max_retries):
        outcome: tuple[bool, str, list | None] | None = None
        try:
            async with Database().session() as s:
                # 1. Lock user
                user = (await s.execute(
                    select(User).where(User.telegram_id == user_id).with_for_update()
                )).scalars().one_or_none()
                if not user:
                    raise _Abort("user_not_found")

                # 2. Get cart items
                cart_items = (await s.execute(
                    select(CartItems).where(CartItems.user_id == user_id)
                )).scalars().all()

                if not cart_items:
                    raise _Abort("cart_empty")

                # Lock all distinct goods up front in a deterministic order (by id)
                # so two concurrent checkouts with overlapping carts acquire the row
                # locks in the same order and cannot form an AB/BA deadlock cycle.
                item_ids = list({ci.item_id for ci in cart_items})
                goods_by_id = {
                    g.id: g for g in (await s.execute(
                        select(Goods).where(Goods.id.in_(item_ids))
                        .order_by(Goods.id).with_for_update()
                    )).scalars().all()
                }

                # 3. Resolve items, validate promos, calculate total
                purchases = []
                items_to_remove = []
                # code -> promo row, fetched and locked once per checkout even when
                # the same code sits on several cart lines.
                promos_by_code: dict[str, PromoCodes | None] = {}
                # promo id -> "this user has already redeemed it", resolved once.
                promo_used: dict[int, bool] = {}

                for ci in cart_items:
                    goods = goods_by_id.get(ci.item_id)

                    if not goods:
                        items_to_remove.append(ci.id)
                        continue

                    qty = ci.quantity

                    # An infinite value satisfies any quantity from a single row and
                    # is never consumed, so check it first and short-circuit: never
                    # mix infinite and limited rows to fill one line.

                    if goods.stock_quantity is not None and goods.stock_quantity >= qty:
                        goods.stock_quantity -= qty
                        delivered = [""] * qty
                        values_to_delete = []
                    else:
                        # No FOR UPDATE needed — the goods row lock taken above already
                        # excludes concurrent stock mutation for this position, and
                        # ix_item_values_item_inf serves this predicate exactly.
                        inf_value = (await s.execute(
                            select(ItemValues)
                            .where(ItemValues.item_id == goods.id, ItemValues.is_infinity.is_(True))
                            .limit(1)
                        )).scalars().first()

                        if inf_value:
                            delivered = [inf_value.value] * qty
                            values_to_delete = []
                            
                        else:
                            # Claim qty rows. Safe under the goods lock: no other checkout
                            # can be selecting or deleting this position's values, so the
                            # FOR UPDATE ... LIMIT cannot be re-evaluated short by a peer.
                            rows = (await s.execute(
                                select(ItemValues)
                                .where(ItemValues.item_id == goods.id)
                                .order_by(ItemValues.id)
                                .limit(qty)
                                .with_for_update()
                            )).scalars().all()

                            if not rows:
                                items_to_remove.append(ci.id)
                                continue

                            elif len(rows) < qty:
                                # Partial stock. Also catches the admin delete path, which
                                # does not take the goods lock: a concurrently removed row
                                # shows up as a short read here rather than a phantom.
                                raise _Abort("out_of_stock")

                            else:
                                delivered = [r.value for r in rows]
                                values_to_delete = rows

                    # Sale price is the authoritative base; promo stacks on top.
                    price, _on_sale, _original_price = effective_price(goods)
                    line_price = (price * qty).quantize(Decimal("0.01"))

                    # Resolve the promo for this line. A code that does not apply
                    # (expired, used up, bound to another product) is dropped from the line
                    promo = None
                    if ci.promo_code:
                        code = ci.promo_code.upper()
                        if code not in promos_by_code:
                            promos_by_code[code] = (await s.execute(
                                select(PromoCodes).where(PromoCodes.code == code).with_for_update()
                            )).scalars().first()
                        candidate = promos_by_code[code]
                        if candidate is not None:
                            if candidate.id not in promo_used:
                                promo_used[candidate.id] = bool((await s.execute(
                                    select(exists().where(
                                        PromoCodeUsages.promo_id == candidate.id,
                                        PromoCodeUsages.user_id == user_id,
                                    ))
                                )).scalar())
                            if not await promo_rule_error(
                                s, candidate, user_id, goods=goods,
                                used=promo_used[candidate.id],
                            ):
                                promo = candidate

                    purchases.append({
                        'cart_id': ci.id,
                        'goods': goods,
                        'qty': qty,
                        'unit_price': price,
                        'line_price': line_price,
                        'promo': promo,
                        'delivered': delivered,
                        'values_to_delete': values_to_delete,
                    })

                promos_to_record: dict[int, PromoCodes] = {}
                for promo in {
                    p['promo'].id: p['promo'] for p in purchases if p['promo'] is not None
                }.values():
                    eligible = [p for p in purchases if p['promo'] is not None and p['promo'].id == promo.id]
                    best = max(eligible, key=lambda p: (p['line_price'], -p['cart_id']))
                    for p in eligible:
                        if p is not best:
                            p['promo'] = None
                    # Percent scales with quantity; fixed comes off the line once. Clamped so a bad discount can't go negative.
                    best['line_price'] = apply_promo_discount(
                        best['unit_price'], promo.discount_type, promo.discount_value, best['qty']
                    )
                    promos_to_record[promo.id] = promo

                for p in purchases:
                    # The line total is authoritative; per-unit prices are derived from it so the BoughtGoods rows sum back to what is charged.
                    p['unit_prices'] = _split_amount(p['line_price'], p['qty'])

                total_price = sum((p['line_price'] for p in purchases), Decimal(0))

                # Remove invalid cart items
                if items_to_remove:
                    await s.execute(
                        sa_delete(CartItems).where(CartItems.id.in_(items_to_remove))
                    )

                if not purchases:
                    # Commit the invalid-item cleanup above, but report failure.
                    outcome = (False, "cart_items_unavailable", None)
                else:
                    # Guard: the sale/price (or a promo) may have changed between the confirmation dialog and this commit.
                    # Refuse to charge a total the user did not agree to.
                    if expected_total is not None and total_price != expected_total:
                        raise _Abort("price_changed")

                    # 4. Check balance
                    if user.balance < total_price:
                        raise _Abort("insufficient_funds")

                    # 5. Process each purchase — one BoughtGoods row per delivered
                    #    unit, each carrying its own value.
                    results = []
                    for p in purchases:
                        for v in p['values_to_delete']:
                            await s.delete(v)

                        for value, unit_price in zip(p['delivered'], p['unit_prices']):
                            bought_item = BoughtGoods(
                                item_name=p['goods'].name,
                                value=value,
                                price=unit_price,
                                buyer_id=user_id,
                                bought_datetime=datetime.now(timezone.utc),
                                unique_id=uuid4().int >> 65
                            )
                            s.add(bought_item)
                            await s.flush()
                            results.append({
                                "item_name": p['goods'].name,
                                "value": value,
                                "price": float(unit_price),
                                "bought_id": bought_item.id,
                                "unique_id": bought_item.unique_id,
                                "bought_datetime": bought_item.bought_datetime.isoformat(),
                            })

                    # 6. Record promo usage (once per distinct promo)
                    for promo in promos_to_record.values():
                        promo.current_uses += 1
                        s.add(PromoCodeUsages(promo_id=promo.id, user_id=user_id))

                    # 7. Deduct total
                    user.balance -= total_price

                    # 8. Clear cart
                    await s.execute(
                        sa_delete(CartItems).where(CartItems.user_id == user_id)
                    )

                    outcome = (True, "success", results)

        except _Abort as e:
            return False, e.code, None

        except IntegrityError as e:
            if "unique_id" in str(e).lower() and attempt < max_retries - 1:
                continue  # Retry with new unique_ids
            await log_audit(
                "cart_checkout_failed",
                level="WARNING",
                user_id=user_id,
                details=str(e),
            )
            return False, "transaction_error", None

        except (OperationalError, DBAPIError) as e:
            msg = str(e).lower()
            # Postgres aborts one transaction in a deadlock/serialization cycle;
            # the victim is safe to retry (lock goods deterministically now).
            if (("deadlock" in msg or "could not serialize" in msg)
                    and attempt < max_retries - 1):
                continue
            await log_audit(
                "cart_checkout_failed",
                level="WARNING",
                user_id=user_id,
                details=str(e),
            )
            return False, "transaction_error", None

        except Exception as e:
            await log_audit(
                "cart_checkout_failed",
                level="WARNING",
                user_id=user_id,
                details=str(e),
            )
            return False, "transaction_error", None

        # Clean commit. Invalidate caches only on a successful checkout.
        if outcome[0]:
            safe_create_task(invalidate_user_cache(user_id))
            safe_create_task(invalidate_stats_cache())
            for name in {r["item_name"] for r in outcome[2]}:
                safe_create_task(invalidate_item_cache(name))
        return outcome

    return False, "transaction_error", None


async def replace_item_stock_and_meta(
        old_name: str,
        new_name: str,
        description: str,
        price,
        category_name: str,
        values: list[str],
        is_infinity: bool,
        stock_quantity: int | None = None,
) -> tuple[bool, str | None, int]:
    """Swap a position's whole stock and its metadata in one transaction.

    Returns ``(success, error_code, values_added)``
    """
    from bot.database.methods.create import normalize_values
    normalized, _skipped_dup, _skipped_invalid = normalize_values(values)

    try:
        async with Database().session() as s:
            goods = (await s.execute(
                select(Goods).where(Goods.name == old_name).with_for_update()
            )).scalars().one_or_none()
            if not goods:
                raise _Abort("position_invalid")

            category_id = (await s.execute(
                select(Categories.id).where(Categories.name == category_name)
            )).scalar()
            if not category_id:
                raise _Abort("position_invalid")

            if new_name != old_name:
                clash = (await s.execute(
                    select(Goods.id).where(Goods.name == new_name)
                )).scalar()
                if clash:
                    raise _Abort("position_exists")

            # Resolve the old category's name before mutating: if the position moves, that category's cached item list/count is now stale too.
            old_category_name = (await s.execute(
                select(Categories.name).where(Categories.id == goods.category_id)
            )).scalar()

            # 1. Purge the current stock.
            await s.execute(sa_delete(ItemValues).where(ItemValues.item_id == goods.id))

            # 2. Insert the replacement stock. An infinite position holds exactly one row that is never consumed, so only the first value counts.
            to_insert = normalized[:1] if is_infinity else normalized
            for v in to_insert:
                s.add(ItemValues(item_id=goods.id, value=v, is_infinity=is_infinity))

            # 3. Update the metadata.
            goods.name = new_name
            goods.description = description
            goods.price = price
            goods.category_id = category_id
            goods.stock_quantity = stock_quantity

            if new_name != old_name:
                # Purchase history denormalizes the name, so carry the rename over.
                await s.execute(
                    sa_update(BoughtGoods).where(BoughtGoods.item_name == old_name)
                    .values(item_name=new_name)
                )

            added = len(to_insert)

    except _Abort as e:
        return False, e.code, 0

    except Exception as e:
        await log_audit(
            "replace_item_stock_failed",
            level="WARNING",
            resource_type="Item",
            resource_id=old_name,
            details=str(e),
        )
        return False, "db_error", 0

    # Only after the commit: both names, and both categories when the position moved.
    for name in {old_name, new_name}:
        safe_create_task(invalidate_item_cache(name))
    for cat in {category_name, old_category_name} - {None}:
        safe_create_task(invalidate_category_cache(cat))
    safe_create_task(invalidate_stats_cache())

    return True, None, added


async def admin_balance_change(telegram_id: int, amount: Decimal) -> tuple[bool, str]:
    """
    Atomic admin balance change (top-up or deduction) with operation record.
    amount > 0 for top-up, amount < 0 for deduction.
    Returns (success, message).
    """
    try:
        async with Database().session() as s:
            user = (await s.execute(
                select(User).where(User.telegram_id == telegram_id).with_for_update()
            )).scalars().one_or_none()

            if not user:
                raise _Abort("user_not_found")

            if amount < 0 and user.balance < abs(amount):
                raise _Abort("insufficient_funds")

            user.balance += amount

            operation = Operations(
                user_id=telegram_id,
                operation_value=amount,
                operation_time=datetime.now(timezone.utc)
            )
            s.add(operation)

    except _Abort as e:
        return False, e.code

    except Exception as e:
        await log_audit(
            "admin_balance_change_failed",
            level="WARNING",
            user_id=telegram_id,
            resource_type="User",
            details=f"amount={amount}, error={e}",
        )
        return False, "balance_change_error"

    safe_create_task(invalidate_user_cache(telegram_id))
    safe_create_task(invalidate_stats_cache())

    return True, "success"


async def redeem_balance_promo(code: str, user_id: int) -> tuple[bool, str, Decimal | None]:
    """
    Redeem a balance-type promo code: add discount_value to user balance.
    Returns (success, error_key_or_empty, amount_added).
    """
    try:
        async with Database().session() as s:
            user = (await s.execute(
                select(User).where(User.telegram_id == user_id).with_for_update()
            )).scalars().one_or_none()
            if not user:
                raise _Abort("promo.not_found")

            promo = (await s.execute(
                select(PromoCodes).where(PromoCodes.code == code.upper()).with_for_update()
            )).scalars().first()

            err = await promo_rule_error(s, promo, user_id, require_balance=True)
            if err:
                raise _Abort(_REDEEM_PROMO_ERRORS[err])

            amount = Decimal(str(promo.discount_value))
            user.balance += amount
            promo.current_uses += 1
            s.add(PromoCodeUsages(promo_id=promo.id, user_id=user_id))
            s.add(Operations(
                user_id=user_id,
                operation_value=amount,
                operation_time=datetime.now(timezone.utc),
            ))

    except _Abort as e:
        return False, e.code, None

    except Exception as e:
        await log_audit(
            "promo_redeem_failed",
            level="WARNING",
            user_id=user_id,
            resource_type="PromoCode",
            resource_id=code,
            details=str(e),
        )
        return False, "errors.something_wrong", None

    safe_create_task(invalidate_user_cache(user_id))
    safe_create_task(invalidate_stats_cache())
    return True, "", amount

# ============================================================
#  Referral Product Rewards (نظام الإحالة بالمكافآت)
# ============================================================


async def get_referral_settings() -> dict:
    """
    قراءة إعدادات نظام الإحالة من قاعدة البيانات.
    
    Returns:
        {"required_count": 3, "is_active": True}
    """
    from bot.database.models.main import ReferralSettings
    
    try:
        async with Database().session() as session:
            settings = await session.get(ReferralSettings, 1)
            if settings:
                return {
                    "required_count": settings.required_count,
                    "is_active": settings.is_active,
                }
    except Exception as e:
        logger.exception("get_referral_settings failed: %s", e)
    
    # افتراضي
    return {"required_count": 3, "is_active": True}


REFERRAL_REQUIRED_COUNT = 3  # عدد المشترين المطلوب للمكافأة


async def _process_referral_reward_in_session(
    session,
    buyer_id: int,
    product_name: str,
    order_id: Optional[int] = None,
) -> Optional[dict]:
    """
    معالجة الإحالة بعد شراء ناجح.
    تُنفّذ داخل نفس transaction الشراء.
    
    Returns:
        dict إذا تمت المكافأة، None إذا لا إحالة
    """
    from bot.database.models.main import (
        User, ReferralProductReward, ReferralReward
    )
    
    try:
        # 0. قراءة الإعدادات
        settings = await get_referral_settings()
        if not settings["is_active"]:
            logger.info("Referral system is disabled")
            return None
        
        required_count = settings["required_count"]
        
        # 1. جلب referrer_id
        user = (await session.execute(
            select(User).where(User.telegram_id == buyer_id)
        )).scalars().one_or_none()
        
        if not user or not user.referral_id:
            return None  # لا يوجد referrer
        
        referrer_id = user.referral_id
        
        # 2. التحقق: هل سبق احتساب هذا العميل لهذا المنتج؟
        existing = (await session.execute(
            select(ReferralProductReward).where(
                ReferralProductReward.referred_user_id == buyer_id,
                ReferralProductReward.product_name == product_name,
            )
        )).scalars().first()
        
        if existing:
            logger.info(
                "Referral already counted: buyer=%s product=%s",
                buyer_id, product_name
            )
            return None  # محتسب مسبقًا
        
        # 3. إضافة سجل الاحتساب
        reward_count = ReferralProductReward(
            referrer_id=referrer_id,
            referred_user_id=buyer_id,
            product_name=product_name,
            order_id=order_id,
            is_counted=True,
        )
        session.add(reward_count)
        await session.flush()
        
        # 4. عدد الإحالات لهذا المنتج
        count_result = await session.execute(
            select(func.count()).select_from(ReferralProductReward).where(
                ReferralProductReward.referrer_id == referrer_id,
                ReferralProductReward.product_name == product_name,
                ReferralProductReward.is_counted == True,  # noqa: E712
            )
        )
        current_count = count_result.scalar() or 0
        
        logger.info(
            "Referral progress: referrer=%s product=%s count=%s/%s",
            referrer_id, product_name, current_count, required_count
        )
        
        # 5. إذا وصل 3  منح مكافأة
        if current_count >= required_count:
            # التحقق: هل حصل على المكافأة سابقًا؟
            existing_reward = (await session.execute(
                select(ReferralReward).where(
                    ReferralReward.user_id == referrer_id,
                    ReferralReward.product_name == product_name,
                    ReferralReward.status == "pending",
                )
            )).scalars().first()
            
            if not existing_reward:
                reward = ReferralReward(
                    user_id=referrer_id,
                    product_name=product_name,
                    reward_type="free_item",
                    status="pending",
                )
                session.add(reward)
                await session.flush()
                
                logger.info(
                    "REFERRAL REWARD GRANTED: user=%s product=%s",
                    referrer_id, product_name
                )
                
                return {
                    "referrer_id": referrer_id,
                    "product_name": product_name,
                    "reward_id": reward.id,
                }
        
        return {
            "referrer_id": referrer_id,
            "product_name": product_name,
            "count": current_count,
            "required": required_count,
        }
        
    except Exception as e:
        logger.exception("Referral reward processing failed: %s", e)
        return None


async def get_referral_progress(user_id: int) -> list[dict]:
    """
    جلب تقدم الإحالات لكل منتج.
    Returns:
        [
            {"product_name": "...", "count": 2, "required": 3},
            ...
        ]
    """
    from bot.database.models.main import ReferralProductReward
    
    try:
        async with Database().session() as session:
            result = await session.execute(
                select(
                    ReferralProductReward.product_name,
                    func.count().label("count"),
                )
                .where(
                    ReferralProductReward.referrer_id == user_id,
                    ReferralProductReward.is_counted == True,  # noqa: E712
                )
                .group_by(ReferralProductReward.product_name)
                .order_by(func.count().desc())
            )
            
            #  قراءة required_count من الإعدادات
            settings = await get_referral_settings()
            required_count = settings["required_count"]
            
            progress = []
            for row in result:
                progress.append({
                    "product_name": row[0],
                    "count": row[1],
                    "required": required_count,
                })
            return progress
            
    except Exception as e:
        logger.exception("get_referral_progress failed: %s", e)
        return []


async def get_user_rewards(user_id: int) -> list[dict]:
    """
    جلب المكافآت المكتسبة.
    Returns:
        [
            {"product_name": "...", "status": "pending", ...},
            ...
        ]
    """
    from bot.database.models.main import ReferralReward
    
    try:
        async with Database().session() as session:
            result = await session.execute(
                select(ReferralReward)
                .where(ReferralReward.user_id == user_id)
                .order_by(ReferralReward.created_at.desc())
            )
            
            rewards = []
            for r in result.scalars().all():
                rewards.append({
                    "id": r.id,
                    "product_name": r.product_name,
                    "status": r.status,
                    "reward_type": r.reward_type,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                })
            return rewards
            
    except Exception as e:
        logger.exception("get_user_rewards failed: %s", e)
        return []


async def claim_referral_reward(user_id: int, reward_id: int) -> tuple[bool, str]:
    """
    استلام المكافأة (إضافة المنتج للمشتريات).
    Returns:
        (success, message)
    """
    from bot.database.models.main import ReferralReward, BoughtGoods
    from datetime import datetime, timezone
    from uuid import uuid4
    
    try:
        async with Database().session() as s:
            reward = (await s.execute(
                select(ReferralReward).where(
                    ReferralReward.id == reward_id,
                    ReferralReward.user_id == user_id,
                    ReferralReward.status == "pending",
                ).with_for_update()
            )).scalars().first()
            
            if not reward:
                return False, "reward_not_found"
            
            # أضف المنتج للمشتريات
            bought_item = BoughtGoods(
                item_name=reward.product_name,
                value="مكافأة إحالة  مجانًا",
                price=0,
                buyer_id=user_id,
                bought_datetime=datetime.now(timezone.utc),
                unique_id=uuid4().int >> 65,
            )
            s.add(bought_item)
            
            reward.status = "delivered"
            reward.order_id = bought_item.id
            reward.delivered_at = datetime.now(timezone.utc)
            
            await s.flush()
            
            safe_create_task(invalidate_user_cache(user_id))
            
            return True, "success"
            
    except Exception as e:
        logger.exception("claim_referral_reward failed: %s", e)
        return False, "transaction_error"

# ============================================================
#  Currency Rates (أسعار الصرف)
# ============================================================
_RATES_CACHE: dict = {}


async def get_currency_rates() -> dict:
    """
    قراءة أسعار الصرف من قاعدة البيانات.
    
    Returns:
        {"usd_to_yer": Decimal, "usd_to_sar": Decimal, "sar_to_yer": Decimal, "is_active": bool}
    """
    from bot.database.models.main import CurrencyRates
    from decimal import Decimal

    try:
        async with Database().session() as session:
            rates = await session.get(CurrencyRates, 1)
            if rates:
                result = {
                    "usd_to_yer": rates.usd_to_yer,
                    "usd_to_sar": rates.usd_to_sar,
                    "sar_to_yer": rates.sar_to_yer,
                    "is_active": rates.is_active,
                }
                _RATES_CACHE.update(result)
                return result
    except Exception as e:
        logger.exception("get_currency_rates failed: %s", e)

    # القيم الافتراضية
    return {
        "usd_to_yer": Decimal("533.00"),
        "usd_to_sar": Decimal("3.70"),
        "sar_to_yer": Decimal("140.00"),
        "is_active": True,
    }


def calculate_prices(usd_price) -> dict:
    """
    حساب السعر بثلاث عملات بناءً على السعر بالدولار.
    
    Args:
        usd_price: السعر بالدولار (Decimal, float, int, str)
    
    Returns:
        {
            "usd": Decimal,
            "sar": Decimal,
            "yer": int,  # تقريب للأعلى دائمًا
        }
    
    ملاحظة: يجب استدعاء get_currency_rates() أولًا وتمرير النتيجة.
    """
    # هذا placeholder - الدالة الفعلية تحتاج rates كـ argument
    pass


def convert_price(usd_price, rates: dict) -> dict:
    """
    حساب السعر بثلاث عملات بناءً على السعر بالدولار وأسعار الصرف.
    
    Args:
        usd_price: السعر بالدولار (Decimal, float, int, str)
        rates: dict من get_currency_rates()
    
    Returns:
        {"usd": Decimal, "sar": Decimal, "yer": int}
    """
    from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING

    usd = Decimal(str(usd_price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sar = (usd * rates["usd_to_sar"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    yer = int((usd * rates["usd_to_yer"]).quantize(Decimal("1"), rounding=ROUND_CEILING))

    return {"usd": usd, "sar": sar, "yer": yer}



def format_price_arabic(usd_price, rates: dict = None) -> str:
    """
    يبني نص عرض السعر بثلاث عملات (USD / SAR / YER) بأسلوب عربي موحّد.

    Args:
        usd_price: السعر بالدولار (Decimal, float, int, str)
        rates: dict اختياري من get_currency_rates().

    Returns:
        نص HTML جاهز للعرض.
    """
    from decimal import Decimal as _D
    if rates is None:
        rates = {
            "usd_to_yer": _D("533.00"),
            "usd_to_sar": _D("3.70"),
        }
    prices = convert_price(usd_price, rates)
    return (
        f" السعر: <b>${prices['usd']}</b>\n"
        f" السعر: <b>{prices['sar']} ريال سعودي</b>\n"
        f" السعر: <b>{prices['yer']} ريال يمني</b>"
    )


def format_price_compact(usd_price, rates: dict = None) -> str:
    """Compact 3-currency price for descriptions/messages: $2.50 · 9.25 ر.س · 1333 ر.ي.
    Sub-cent USD precision preserved (SMM per-1000). Display only."""
    from decimal import Decimal as _D, ROUND_CEILING as _CE, ROUND_HALF_UP as _HU
    if rates is None:
        rates = _RATES_CACHE or {"usd_to_yer": _D("533.00"), "usd_to_sar": _D("3.70")}
    try:
        usd = _D(str(usd_price))
    except Exception:
        return f"{usd_price}$"
    if usd == usd.quantize(_D("0.01")):
        usd_s = str(usd.quantize(_D("0.01"), rounding=_HU))
    else:
        usd_s = f"{usd.quantize(_D('0.000001')):.6f}".rstrip("0").rstrip(".")
    sar = (usd * _D(str(rates.get("usd_to_sar") or "3.70"))).quantize(_D("0.01"), rounding=_HU)
    yer = int((usd * _D(str(rates.get("usd_to_yer") or "533"))).quantize(_D("1"), rounding=_CE))
    return f"${usd_s} · {sar} ر.س · {yer} ر.ي"


async def format_price_compact_async(usd_price) -> str:
    return format_price_compact(usd_price, await get_currency_rates())


async def format_price_arabic_async(usd_price) -> str:
    """نسخة async تجلب أسعار الصرف من DB تلقائيًا."""
    rates = await get_currency_rates()
    return format_price_arabic(usd_price, rates)

def parse_amount_with_currency(text) -> tuple:
    """Parse an admin-entered amount with an optional currency.

    Bare number = YER (the store default). Accepts YER/USD/SAR in Arabic
    or Latin, e.g. '1000', '1000 YER', '1000 ريال يمني', '10 USD',
    '10 دولار', '50 SAR', '50 سعودي', '$10'. Arabic-Indic digits are
    accepted. Returns (Decimal amount, 'YER' | 'USD' | 'SAR').
    Raises ValueError on invalid input.
    """
    import re
    from decimal import Decimal, InvalidOperation

    s = (text or "").strip()
    s = s.translate(str.maketrans("\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669", "0123456789"))
    s = s.replace("\u066b", ".")
    if not s:
        raise ValueError("empty amount")
    if s.startswith("$"):
        cur = "USD"
        num_part = s[1:].strip()
        rest = ""
    else:
        m = re.match(r"^([0-9][0-9,]*(\.[0-9]+)?)\s*(.*)$", s)
        if not m:
            raise ValueError("bad amount")
        num_part, rest = m.group(1), (m.group(3) or "").strip().lower()
        if not rest:
            cur = "YER"
        else:
            r = rest.replace(" ", "")
            if r in ("yer", "يمني", "رياليمني", "ريال", "ر.ي"):
                cur = "YER"
            elif r in ("usd", "دولار", "دولارأمريكي", "$"):
                cur = "USD"
            elif r in ("sar", "سعودي", "ريالسعودي", "ر.س"):
                cur = "SAR"
            else:
                raise ValueError("unknown currency")
    if "," in num_part and "." in num_part:
        num_part = num_part.replace(",", "")
    elif num_part.count(",") > 1:
        num_part = num_part.replace(",", "")
    elif "," in num_part:
        num_part = num_part.replace(",", ".")
    try:
        amount = Decimal(num_part)
    except InvalidOperation:
        raise ValueError("bad amount")
    if amount <= 0:
        raise ValueError("bad amount")
    return amount, cur


def convert_to_usd(amount, currency, rates: dict) -> Decimal:
    """Convert an amount in YER/USD/SAR to USD (the stored unit).

    Exact to 10dp (ROUND_HALF_UP): no 2dp ceiling, so a top-up stores the
    true value (5000 YER -> 9.3457943925 USD). USD passes through (10dp).
    SAR -> USD: via YER (x sar_to_yer, then / usd_to_yer).
    """
    from decimal import Decimal, ROUND_HALF_UP

    amt = Decimal(str(amount))
    cur = (currency or "YER").upper()
    usd_to_yer = Decimal(str(rates.get("usd_to_yer") or 535))
    sar_to_yer = Decimal(str(rates.get("sar_to_yer") or 140))
    if cur == "USD":
        return amt.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
    if cur == "SAR":
        amt = amt * sar_to_yer
    return (amt / usd_to_yer).quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)


def format_amount_ar(amount, currency) -> str:
    """Arabic label for an entered amount, e.g. '1000 ريال يمني'."""
    from decimal import Decimal

    cur = (currency or "YER").upper()
    n = Decimal(str(amount)).normalize()
    ns = format(n, "f")
    if cur == "USD":
        return f"{ns} دولار"
    if cur == "SAR":
        return f"{ns} ريال سعودي"
    return f"{ns} ريال يمني"
def convert_from_usd(usd_amount, currency, rates: dict, *, ceiling: bool = True) -> Decimal:
    """Convert a USD amount to YER/SAR/USD for display.

    YER: USD x usd_to_yer, rounded to integer. SAR: derived from the YER
    value ( / sar_to_yer, 2dp), like subscriptions. USD: as-is (2dp).
    The input keeps its full precision (a 10dp balance is NOT pre-rounded
    to 2dp), so YER/SAR are computed from the exact value.
    `ceiling` picks the rounding direction: True for a minimum (so the
    displayed minimum is valid), False for a maximum.
    """
    from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

    rnd = ROUND_CEILING if ceiling else ROUND_FLOOR
    usd = Decimal(str(usd_amount)).quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)
    cur = (currency or "YER").upper()
    usd_to_yer = Decimal(str(rates.get("usd_to_yer") or 535))
    sar_to_yer = Decimal(str(rates.get("sar_to_yer") or 140))
    if cur == "SAR":
        yer = (usd * usd_to_yer).quantize(Decimal("1"), rounding=rnd)
        return (yer / sar_to_yer).quantize(Decimal("0.01"), rounding=rnd)
    if cur == "USD":
        return usd.quantize(Decimal("0.01"), rounding=rnd)
    return (usd * usd_to_yer).quantize(Decimal("1"), rounding=rnd)
