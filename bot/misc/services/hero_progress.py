"""v244: HeroSMS activation polling, code delivery, auto-refund.

State lives in supplier_orders.response_data["hero"]:
{activation_id, phone, bought_at, state: waiting|delivered|
refunded, code}.  Poller runs every 20s for waiting orders:
code -> deliver to customer + admins, finishActivation, order
completed; 20-min timeout / supplier cancel -> cancelActivation,
full refund to customer balance, gentle Arabic notice.
Nothing is bought here: purchase happens only on admin confirm
in supplier_buy_admin.
"""
from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from bot.database.main import Database
from bot.database.models.main import (
    Operations, Supplier, SupplierOrder, User,
)
from bot.misc.services.hero_sms import (
    ACTIVATION_WINDOW_SECONDS, HeroSmsClient, purchase_decision,
)

logger = logging.getLogger(__name__)
POLL_SECONDS = 20
_task = None


def _admin_ids():
    try:
        from bot.misc import EnvKeys
        # v310: ADMINS may not exist; OWNER_ID is the admin.
        raw = getattr(EnvKeys, "ADMINS", None) or []
        owner = getattr(EnvKeys, "OWNER_ID", None)
        if owner:
            raw = list(raw) + [owner] if isinstance(
                raw, (list, tuple, set)) else [raw, owner]
        if isinstance(raw, (list, tuple, set)):
            return [int(x) for x in raw if str(x).strip().lstrip("-").isdigit()]
        return [int(x) for x in str(raw).replace(",", " ").split()
                if x.strip().lstrip("-").isdigit()]
    except Exception:
        return []


def _elapsed(hero: dict) -> float:
    try:
        bought = datetime.fromisoformat(str(hero.get("bought_at")))
        if bought.tzinfo is None:
            bought = bought.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - bought).total_seconds()
    except Exception:
        return 0.0



async def _edit_messages(bot, hero, customer_text, admin_text,
                         order_id=None):
    """v314: hero messages follow state like supplier 8."""
    from bot.misc.services.sms_progress import (
        _edit_admin_message, _edit_customer_message)
    await _edit_customer_message(
        bot, hero, customer_text, order_id=order_id,
        keep_code_button=order_id is not None)
    await _edit_admin_message(
        bot, hero, admin_text, order_id=order_id)

async def _refund_order(order_id, reason_ar) -> Decimal:
    """Full refund to balance once; returns amount (0 if already)."""
    refunded = Decimal("0")
    async with Database().session() as session:
        order = (await session.execute(
            select(SupplierOrder).where(SupplierOrder.id == order_id)
            .with_for_update())).scalar_one_or_none()
        if order is None:
            return refunded
        rd = dict(order.response_data) if isinstance(
            order.response_data, dict) else {}
        hero = dict(rd.get("hero") or {})
        if hero.get("state") == "refunded" or rd.get("refunded"):
            # v328: close the order even when money already
            # returned, or the poller repeats the notice forever.
            hero["state"] = "refunded"
            rd["hero"] = hero
            order.response_data = rd
            order.status = "rejected"
            await session.commit()
            return refunded
        amount = Decimal(str(rd.get("total_usd") or "0"))
        if amount > 0:
            user = (await session.execute(
                select(User).where(User.telegram_id == order.user_id)
                .with_for_update())).scalar_one_or_none()
            if user is not None:
                user.balance = Decimal(str(user.balance or 0)) + amount
                session.add(Operations(user_id=order.user_id,
                                       operation_value=amount))
                refunded = amount
        rd["refunded"] = str(amount)
        hero["state"] = "refunded"
        hero["refund_reason"] = reason_ar
        rd["hero"] = hero
        order.response_data = rd
        order.status = "rejected"
        await session.commit()
    return refunded


async def check_hero_order(bot, order_id) -> str:
    """One poll for one order. Returns decision taken."""
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return "missing"
        rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        hero = dict(rd.get("hero") or {})
        if hero.get("state") != "waiting" or not hero.get("activation_id"):
            return "idle"
        supplier = await session.get(Supplier, order.supplier_id)
        user_id = order.user_id
        phone = str(hero.get("phone") or "")
    if supplier is None or not supplier.api_key:
        return "idle"
    state, code = "unknown", ""
    try:
        async with HeroSmsClient(supplier.api_url,
                                 supplier.api_key) as client:
            state, code = await client.status(hero["activation_id"])
            decision = purchase_decision(state, code, _elapsed(hero))
            if decision == "deliver":
                try:
                    await client.finish(hero["activation_id"])
                except Exception:
                    pass
            elif decision in ("refund_timeout", "refund_cancel"):
                # v314 user rule: no refund before the supplier
                # cancel is confirmed; poller retries.
                _confirmed = False
                try:
                    _confirmed = await client.cancel(
                        hero["activation_id"])
                except Exception:
                    pass
                if not _confirmed and decision == "refund_timeout":
                    return "cancel_pending"
    except Exception:
        logger.exception("hero status failed order=%s", order_id)
        return "wait"

    logger.info("hero check order=%s state=%s decision=%s",
                order_id, state, decision)
    if decision == "wait":
        return decision
    if decision == "deliver":
        async with Database().session() as session:
            fresh = (await session.execute(
                select(SupplierOrder)
                .where(SupplierOrder.id == order_id)
                .with_for_update())).scalar_one_or_none()
            if fresh is None:
                return decision
            rd = dict(fresh.response_data) if isinstance(
                fresh.response_data, dict) else {}
            hero = dict(rd.get("hero") or {})
            if hero.get("state") == "delivered":
                return decision
            hero.update({"state": "delivered", "code": code})
            rd["hero"] = hero
            fresh.response_data = rd
            fresh.delivered_content = f"{phone}\n{code}"
            fresh.status = "completed"
            fresh.completed_at = datetime.now(timezone.utc)
            await session.commit()
        text = "\n".join([
            f"✅ <b>وصل كود التفعيل لطلبك #{order_id}</b>",
            f"الرقم: <code>{html.escape(phone)}</code>",
            f"الكود: <code>{html.escape(code)}</code>",
            "استخدمه الآن، وشكراً لثقتك بمنصة اليمن الإلكترونية 🌟",
        ])
        if bot is not None and int(user_id or 0) > 0:
            try:
                await bot.send_message(int(user_id), text,
                                       parse_mode="HTML")
            except Exception:
                logger.exception("hero code notify failed %s", order_id)
        if bot is not None:
            for admin_id in _admin_ids():
                try:
                    await bot.send_message(
                        admin_id,
                        f"📩 كود HeroSMS للطلب #{order_id}: "
                        f"<code>{html.escape(code)}</code> "
                        f"(الرقم {html.escape(phone)}) — سُلّم للعميل.",
                        parse_mode="HTML")
                except Exception:
                    pass
        hero = {**hero, "code": code, "phone": phone}
        await _edit_messages(
            bot, hero,
            "\n".join([
                f"✅ <b>وصل كود رقم الطلب #{order_id}</b>",
                f"الرقم: <code>{html.escape(phone)}</code>",
                f"الكود: <code>{html.escape(code)}</code>",
                "اكتمل الشراء بوصول الكود، فلا إلغاء بعد الآن. "
                "إن احتجت كوداً آخر اضغط الزر.",
            ]),
            "\n".join([
                f"✅ <b>وصل كود رقم الطلب #{order_id} وسُلّم للعميل</b>",
                f"الرقم: <code>{html.escape(phone)}</code>",
                f"الكود: <code>{html.escape(code)}</code>",
            ]),
            order_id=order_id)
        return decision

    reason = ("انتهت مهلة 20 دقيقة دون وصول كود"
              if decision == "refund_timeout"
              else "أُلغي التفعيل عند المورد")
    refunded = await _refund_order(order_id, reason)
    if bot is not None and int(user_id or 0) > 0 and refunded > 0:
        try:
            await bot.send_message(int(user_id), "\n".join([
                "💙 <b>عذراً يا غالي، لم يصل كود التفعيل.</b>",
                "تمت إعادة مبلغك كاملاً إلى رصيدك في المتجر فوراً.",
                "يمكنك تجربة دولة أخرى، أو التواصل مع الدعم الفني:",
                "https://yemen-subscriptions-bot.onrender.com/shop/support",
            ]), parse_mode="HTML")
        except Exception:
            pass
    if bot is not None:
        for admin_id in _admin_ids():
            try:
                await bot.send_message(
                    admin_id,
                    f"↩️ HeroSMS طلب #{order_id}: {reason}، "
                    f"أُعيد ${refunded} لرصيد العميل.",
                    parse_mode="HTML")
            except Exception:
                pass
    await _edit_messages(
        bot, hero,
        "\n".join([
            f"↩️ <b>انتهى رقم الطلب #{order_id} دون كود</b>",
            f"الرقم: <code>{html.escape(phone)}</code>",
            "أُعيد مبلغك كاملاً إلى رصيدك، والطلب مغلق.",
        ]),
        "\n".join([
            f"↩️ <b>انتهى رقم الطلب #{order_id} دون كود</b>",
            f"الرقم: <code>{html.escape(phone)}</code>",
            f"{reason}، وأُعيد ${refunded} لرصيد العميل.",
            "الطلب مغلق، لا إجراء آخر.",
        ]))
    return decision




async def _clear_replacing(order_id) -> None:
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return
        rd = dict(order.response_data) if isinstance(
            order.response_data, dict) else {}
        hero = dict(rd.get("hero") or {})
        hero["replacing"] = False
        rd["hero"] = hero
        order.response_data = rd
        await session.commit()

async def replace_hero_number(bot, order_id):
    """v316: replace the number inside the same operation.

    Cancel the old activation (confirmed), buy a new number for
    the same service/country, fresh 20-minute window, no extra
    charge to the customer. If the new buy fails, refund fully.
    Returns (result, phone): replaced|refund|idle|failed.
    """
    async with Database().session() as session:
        order = await session.get(SupplierOrder, order_id)
        if order is None:
            return "idle", ""
        rd = order.response_data if isinstance(
            order.response_data, dict) else {}
        hero = dict(rd.get("hero") or {})
        if hero.get("state") != "waiting" or not hero.get(
                "activation_id"):
            return "idle", ""
        # v317: supplier allows replacement only after 2 minutes
        # from purchase; also block double-clicks.
        if hero.get("replacing"):
            return "cooldown", ""
        _elapsed_s = _elapsed(hero)
        if _elapsed_s < 120:
            return "cooldown", str(int(120 - _elapsed_s))
        hero["replacing"] = True
        rd["hero"] = hero
        order.response_data = rd
        await session.commit()
        supplier = await session.get(Supplier, order.supplier_id)
        from bot.database.models.main import SupplierProduct
        product = await session.get(SupplierProduct, order.product_id)
        user_id = order.user_id
    if supplier is None or not supplier.api_key or product is None:
        await _clear_replacing(order_id)
        return "failed", ""
    parts = str(product.external_id or "").split("-")
    service = hero.get("service") or (parts[1] if len(parts) > 2 else "")
    country = parts[2] if len(parts) > 2 else ""
    if not service or not country:
        await _clear_replacing(order_id)
        return "failed", ""
    try:
        async with HeroSmsClient(supplier.api_url,
                                 supplier.api_key) as client:
            confirmed = await client.cancel(hero["activation_id"])
            logger.info(
                "hero replace cancel order=%s confirmed=%s",
                order_id, confirmed)
            if not confirmed:
                # v320: cancel may have worked at the supplier
                # while its reply format was not recognised;
                # verify by status before giving up, otherwise
                # the poller refunds and the purchase is lost.
                state, _code = await client.status(
                    hero["activation_id"])
                logger.info(
                    "hero replace verify order=%s state=%s",
                    order_id, state)
                if state != "cancelled":
                    await _clear_replacing(order_id)
                    return "failed", ""
            ok, aid, phone, cost, err = False, "", "", "", ""
            for _try in range(4):
                ok, aid, phone, cost, err = await client.buy_number(
                    service, country,
                    operator="any" if _try % 2 == 0 else "",
                    max_price=(float(product.selling_price or 0) or None)
                    if _try >= 2 else None)
                logger.info(
                    "hero replace buy order=%s try=%s ok=%s err=%s",
                    order_id, _try + 1, ok, err)
                if ok and phone:
                    break
                await asyncio.sleep(3)
    except Exception:
        logger.exception("hero replace failed order=%s", order_id)
        await _clear_replacing(order_id)
        return "failed", ""
    if not ok or not phone:
        refunded = await _refund_order(
            order_id, "تعذر استبدال الرقم عند المورد")
        await _edit_messages(
            bot, hero,
            "\n".join([
                f"↩️ <b>تعذر استبدال رقم الطلب #{order_id}</b>",
                "أُعيد مبلغك كاملاً إلى رصيدك، والطلب مغلق.",
            ]),
            "\n".join([
                f"↩️ <b>تعذر استبدال رقم الطلب #{order_id}</b>",
                f"أُعيد ${refunded} لرصيد العميل. الطلب مغلق.",
            ]))
        return "refund", ""
    async with Database().session() as session:
        fresh = (await session.execute(
            select(SupplierOrder).where(
                SupplierOrder.id == order_id)
            .with_for_update())).scalar_one_or_none()
        if fresh is None:
            return "failed", ""
        rd = dict(fresh.response_data) if isinstance(
            fresh.response_data, dict) else {}
        hero = dict(rd.get("hero") or {})
        hero.update({
            "activation_id": str(aid), "phone": phone,
            "service": service, "state": "waiting", "code": "",
            "bought_at": datetime.now(timezone.utc).isoformat(),
            "replacements": int(hero.get("replacements") or 0) + 1,
            "replacing": False,
        })
        rd["hero"] = hero
        rd.pop("refunded", None)
        fresh.response_data = rd
        fresh.status = "processing"
        await session.commit()
    logger.info("hero replaced order=%s phone=%s", order_id, phone)
    if bot is not None and int(user_id or 0) > 0:
        try:
            from aiogram.types import (
                CopyTextButton, InlineKeyboardButton,
                InlineKeyboardMarkup)
            await bot.send_message(int(user_id), "\n".join([
                f"🔄 <b>تم استبدال رقم طلبك #{order_id}</b>",
                f"الرقم الجديد: <code>{html.escape(phone)}</code>",
                "أدخله في التطبيق الآن واطلب الكود، ومهلة "
                "20 دقيقة جديدة بدأت من الآن.",
            ]), parse_mode="HTML", reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(
                        text="📋 نسخ الرقم",
                        copy_text=CopyTextButton(text=phone))],
                    [InlineKeyboardButton(
                        text="📩 جلب الكود",
                        callback_data=f"sb_sms_code:{order_id}",
                        style="primary"),
                     InlineKeyboardButton(
                        text="🔄 استبدال الرقم",
                        callback_data=f"sb_sms_replace:{order_id}"),
                     InlineKeyboardButton(
                        text="❌ إلغاء الرقم",
                        callback_data=f"sb_sms_cancel:{order_id}",
                        style="danger")]]))
        except Exception:
            logger.exception("hero replace notify failed %s", order_id)
    if bot is not None:
        for admin_id in _admin_ids():
            try:
                await bot.send_message(
                    admin_id,
                    f"🔄 استُبدل رقم الطلب #{order_id}: "
                    f"<code>{html.escape(phone)}</code> "
                    "(مهلة 20 دقيقة جديدة).",
                    parse_mode="HTML")
            except Exception:
                pass
    return "replaced", phone

async def _poll_once(bot) -> int:
    async with Database().session() as session:
        rows = (await session.execute(
            select(SupplierOrder).where(
                SupplierOrder.external_order_id.isnot(None),
                SupplierOrder.status.in_(("pending", "processing")),
            ).order_by(SupplierOrder.id).limit(200))).scalars().all()
        ids = [o.id for o in rows
               if isinstance(o.response_data, dict)
               and (o.response_data.get("hero") or {}).get("state")
               == "waiting"][:20]
    for oid in ids:
        try:
            await check_hero_order(bot, oid)
        except Exception:
            logger.exception("hero poll failed order=%s", oid)
        await asyncio.sleep(1)
    return len(ids)


async def _loop(bot):
    await asyncio.sleep(30)
    while True:
        try:
            await _poll_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("hero poll loop error")
        await asyncio.sleep(POLL_SECONDS)


def start_hero_poller(bot) -> None:
    global _task
    if _task is not None and not _task.done():
        return
    _task = asyncio.get_running_loop().create_task(_loop(bot))
    logger.info("HeroSMS activation poller started (every %ss)",
                POLL_SECONDS)


async def stop_hero_poller() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        _task = None
