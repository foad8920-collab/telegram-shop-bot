import hmac
import logging
import os
import time
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from sqladmin import Admin, BaseView, ModelView, expose, action
from sqladmin.filters import (
    AllUniqueStringValuesFilter,
    BooleanFilter,
    ForeignKeyFilter,
)
from sqladmin.authentication import AuthenticationBackend
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Route
from sqlalchemy import select, text

from markupsafe import Markup, escape
from wtforms import DecimalField, SelectField
from wtforms.validators import Optional as WtfOptional
from sqlalchemy import select as sa_select
from sqlalchemy.orm import joinedload, selectinload

from bot.misc import EnvKeys
from bot.database.methods.audit import log_audit
from bot.web.supplier_products_view import SupplierProductsBrowserView

logger = logging.getLogger(__name__)


def _client_ip(request: Request) -> str:
    """Resolve the real client IP, trusting X-Forwarded-For only from loopback.

    When a reverse proxy on the same host fronts the panel, request.client.host
    is 127.0.0.1; the original client is then the first hop of X-Forwarded-For.
    That header ONLY when the socket peer is loopback, so an external
    client cannot spoof its IP (which would otherwise defeat the default-cred
    guard and the login rate limiter).
    """
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1"):
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
    return peer


class LoginRateLimiter:
    """In-memory rate limiter for login attempts by IP."""

    def __init__(self, max_attempts: int = 5, lockout_seconds: int = 900):
        self.max_attempts = max_attempts
        self.lockout_seconds = lockout_seconds
        self._attempts: dict[str, list[float]] = {}
        self._last_cleanup: float = time.time()

    def is_blocked(self, ip: str) -> bool:
        if ip not in self._attempts:
            return False
        now = time.time()
        self._attempts[ip] = [t for t in self._attempts[ip] if now - t < self.lockout_seconds]
        return len(self._attempts[ip]) >= self.max_attempts

    def record_failure(self, ip: str) -> None:
        now = time.time()
        if now - self._last_cleanup > 600:
            self._attempts = {
                k: [t for t in v if now - t < self.lockout_seconds]
                for k, v in self._attempts.items()
                if any(now - t < self.lockout_seconds for t in v)
            }
            self._last_cleanup = now
        if ip not in self._attempts:
            self._attempts[ip] = []
        self._attempts[ip].append(now)

    def reset(self, ip: str) -> None:
        self._attempts.pop(ip, None)


_login_limiter = LoginRateLimiter()
from bot.database.main import Database
from bot.database.models.main import (
    Supplier, SupplierProduct, SupplierPricingRule,
    SupplierCategoryMarkup, SupplierPriceOverride,
    SupplierOrder, SupplierSyncLog,
    LocalSubscription, LocalCategory, BlockedTerm, BotButton, PaymentMethod, PaymentAccount,
    LocalSubscriptionOrder, LocalSubscriptionCode,
    
    User, Role, Categories, Goods, ItemValues,
    BoughtGoods, Operations, Payments, ReferralEarnings,
    ReferralSettings, ReferralProductReward, ReferralReward,
    CurrencyRates, UserActivity,
    AuditLog, PromoCodes, CartItems, Reviews, promo_scope_for,
)
from bot.misc.metrics import get_metrics
from bot.web.formatters import fmt_dt_smart, fmt_dt_full
from bot.misc.caching import get_cache_manager
from bot.database.methods.read import (
    invalidate_user_cache, invalidate_item_cache, invalidate_rating_cache, get_item_name_by_id,
)
from bot.database.methods.cache_utils import safe_create_task
from bot.misc.services.restock_notifier import notify_restock
from bot.middleware.security import invalidate_auth_caches, flush_all_role_caches
from bot.database.models.main import StackVaultPricingSettings, StackVaultPriceOverride
from bot.database.models.main import BotRule
from bot.misc.services import StackVaultClient, StackVaultAPIError
from bot.misc.services.stackvault_pricing import prepare_catalog


# ============================================================
#  Local Subscriptions  Admin helpers
# ============================================================
import asyncio as _asyncio
from sqlalchemy import select as _sa_select

_SUB_NAME_CACHE: dict[int, str] = {}


async def _get_subscription_name(sub_id: int) -> str:
    """Fetch subscription name by id (cached in-memory)."""
    if sub_id in _SUB_NAME_CACHE:
        return _SUB_NAME_CACHE[sub_id]
    try:
        async with Database().session() as session:
            result = await session.execute(
                _sa_select(LocalSubscription.name).where(LocalSubscription.id == sub_id)
            )
            row = result.first()
            name = row[0] if row else f"#{sub_id}"
    except Exception:
        name = f"#{sub_id}"
    _SUB_NAME_CACHE[sub_id] = name
    return name


# Authentication
class AdminAuth(AuthenticationBackend):
    async def login(self, request: Request) -> bool:
        ip = _client_ip(request)

        if _login_limiter.is_blocked(ip):
            await log_audit("web_login_blocked", level="WARNING", details=f"ip={ip}", ip_address=ip)
            return False

        form = await request.form()
        username = form.get("username")
        password = form.get("password")

        # Constant-time comparison to avoid leaking credential length/content via
        # response timing. str() guards against a missing form field (None).
        creds_ok = (
            hmac.compare_digest(str(username), str(EnvKeys.ADMIN_USERNAME))
            and hmac.compare_digest(str(password), str(EnvKeys.ADMIN_PASSWORD))
        )
        if creds_ok:
            if (
                username == "admin" and password == "admin"
                and ip not in ("127.0.0.1", "::1", "localhost")
            ):
                await log_audit("web_login_blocked_default_creds", level="WARNING", details=f"ip={ip}", ip_address=ip)
                return False
            request.session.update({"authenticated": True})
            _login_limiter.reset(ip)
            await log_audit("web_login", user_id=None, details=f"user={username}", ip_address=ip)
            return True

        _login_limiter.record_failure(ip)
        await log_audit("web_login_failed", level="WARNING", details=f"user={username}", ip_address=ip)
        return False

    async def logout(self, request: Request) -> bool:
        await log_audit("web_logout", ip_address=_client_ip(request))
        request.session.clear()
        return True

    async def authenticate(self, request: Request) -> bool:
        return request.session.get("authenticated", False)


def _safe_model_repr(model: Any, max_len: int = 500) -> str:
    """Return a truncated repr that excludes sensitive fields."""
    _sensitive = {"balance", "password", "secret", "token", "value"}
    parts = []
    for col in getattr(model, "__table__", None).columns if hasattr(model, "__table__") else ():
        if col.name in _sensitive:
            continue
        val = getattr(model, col.name, None)
        parts.append(f"{col.name}={val!r}")
    result = f"{type(model).__name__}({', '.join(parts)})"
    return result[:max_len]


_notifier_bot: Any = None
_LOCAL_OLD_STATE: dict[int, tuple] = {}


def set_notifier_bot(bot: Any) -> None:
    global _notifier_bot
    _notifier_bot = bot


# Audited base view for mutable models
class AuditModelView(ModelView):

    async def edit(self, request):
        response = await super().edit(request)
        if isinstance(response, RedirectResponse):
            loc = response.headers.get("location", "")
            if "/create" in loc:
                return RedirectResponse(
                    request.url_for("admin:list", identity=self.identity),
                    status_code=303,
                )
        return response

    async def create(self, request):
        if not self.can_create:
            return RedirectResponse(
                request.url_for("admin:list", identity=self.identity),
                status_code=303,
            )
        return await super().create(request)

    async def after_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        action = f"sqladmin_{'create' if is_created else 'update'}"
        await log_audit(
            action,
            resource_type=self.name,
            resource_id=str(getattr(model, 'id', getattr(model, 'name', None))),
            details=_safe_model_repr(model),
            ip_address=_client_ip(request),
        )

    async def after_model_delete(self, model: Any, request: Request) -> None:
        await log_audit(
            "sqladmin_delete",
            resource_type=self.name,
            resource_id=str(getattr(model, 'id', getattr(model, 'name', None))),
            details=_safe_model_repr(model),
            ip_address=_client_ip(request),
        )


# Model Views
class UserAdmin(AuditModelView, model=User):
    column_list = [User.telegram_id, User.balance, User.role_id, User.referral_id,
                   User.registration_date, User.is_blocked]
    column_searchable_list = [User.telegram_id]
    column_sortable_list = [User.telegram_id, User.balance, User.registration_date]
    column_default_sort = (User.registration_date, True)
    form_excluded_columns = [
        User.user_operations, User.user_goods,
        User.referral_earnings_received, User.referral_earnings_generated,
    ]
    name = "مستخدم"
    name_plural = "المستخدمون"
    column_labels = {"telegram_id": "معرّف Telegram", "balance": "الرصيد", "role_id": "الدور", "referral_id": "المعرّف المُحيل", "registration_date": "تاريخ التسجيل", "is_blocked": "محظور"}
    icon = "fa-solid fa-users"

    column_formatters = {
        "registration_date": lambda m, a: fmt_dt_smart(getattr(m, "registration_date", None)),
    }

    async def _invalidate(self, model: Any, *, blocked: bool | None = None) -> None:
        # A web edit of balance/role_id/is_blocked would otherwise be served stale
        # from Redis (user/role, up to 600s) and from the middleware's in-memory
        # role cache + blocked set (until restart). Clear both; the blocked set
        # is authoritative per-update, so pass the new block state explicitly.
        tid = getattr(model, "telegram_id", None)
        if tid is not None:
            safe_create_task(invalidate_user_cache(int(tid)))
            invalidate_auth_caches(int(tid), blocked=blocked)

    async def after_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        await super().after_model_change(data, model, is_created, request)
        await self._invalidate(model, blocked=bool(getattr(model, "is_blocked", False)))

    async def after_model_delete(self, model: Any, request: Request) -> None:
        await super().after_model_delete(model, request)
        await self._invalidate(model, blocked=False)

    async def scaffold_form(self, *args, **kwargs):
        """Add a one-off top-up (amount + currency) to the user form."""
        Form = await super().scaffold_form(*args, **kwargs)

        class UserFormWithTopUp(Form):
            topup_amount = DecimalField(
                "مبلغ الشحن",
                validators=[WtfOptional()],
                description="يضاف الى الرصيد الحالي بعد التحويل الى الدولار. اتركه فارغا اذا لم ترد الشحن.",
            )
            topup_currency = SelectField(
                "عملة الشحن",
                choices=[("YER", "ريال يمني"), ("SAR", "ريال سعودي"), ("USD", "دولار")],
                default="YER",
                validators=[WtfOptional()],
            )

        return UserFormWithTopUp

    async def on_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        """Convert a one-off top-up to USD and add it to the balance."""
        topup = data.pop("topup_amount", None)
        currency = data.pop("topup_currency", None) or "YER"
        if topup is None:
            return
        try:
            topup_dec = Decimal(str(topup))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("مبلغ الشحن غير صالح.")
        if topup_dec <= 0:
            raise ValueError("مبلغ الشحن يجب ان يكون اكبر من صفر.")
        if currency not in ("YER", "SAR", "USD"):
            raise ValueError("عملة الشحن غير صالحة.")
        from bot.database.methods.transactions import convert_to_usd, get_currency_rates
        rates = await get_currency_rates()
        usd = convert_to_usd(topup_dec, currency, rates)
        base = data.get("balance")
        base_dec = Decimal(str(base)) if base is not None else Decimal("0")
        data["balance"] = base_dec + usd


_PERM_FLAGS = [
    (1,   "USE"),
    (2,   "BROADCAST"),
    (4,   "SETTINGS"),
    (8,   "USERS"),
    (16,  "CATALOG"),
    (32,  "ADMINS"),
    (64,  "OWNER"),
    (128, "STATS"),
    (256, "BALANCE"),
    (512, "PROMOS"),
]


def _format_perms_html(model, name):
    perms = getattr(model, name, 0) or 0
    if not perms:
        return Markup('<span style="color:#999">\u2014</span>')
    badges = []
    for bit, label in _PERM_FLAGS:
        if perms & bit:
            badges.append(
                f'<span style="display:inline-block;background:#e2e8f0;padding:1px 6px;'
                f'border-radius:4px;margin:1px;font-size:12px">{label}</span>'
            )
    raw = f'<span style="color:#999;font-size:11px;margin-left:4px">({perms})</span>'
    return Markup(" ".join(badges) + raw)


class RoleAdmin(AuditModelView, model=Role):
    column_list = [Role.id, Role.name, Role.default, Role.permissions]
    column_details_exclude_list = ["users"]
    form_excluded_columns = [Role.users]
    column_sortable_list = [Role.id, Role.name]
    name = "دور"
    name_plural = "الأدوار والصلاحيات"
    column_labels = {"id": "الرقم", "name": "اسم الدور", "default": "افتراضي", "permissions": "الصلاحيات"}
    icon = "fa-solid fa-shield-halved"
    column_formatters = {"permissions": _format_perms_html}
    column_formatters_detail = {"permissions": _format_perms_html}
    form_args = {
        "permissions": {
            "description": (
                "Bitmask value — sum the flags you need: "
                "USE=1, BROADCAST=2, SETTINGS=4, USERS=8, CATALOG=16, ADMINS=32, "
                "OWNER=64, STATS=128, BALANCE=256, PROMOS=512. "
                "Example: 927 = full Admin, 1023 = all (Owner)."
            ),
        },
    }

    @staticmethod
    async def _flush_role_caches() -> None:
        # A Role's permission bitmask affects every user holding that role, so
        # invalidation cannot be scoped to one id: flush all role caches.
        await flush_all_role_caches()

    async def after_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        await super().after_model_change(data, model, is_created, request)
        await self._flush_role_caches()

    async def after_model_delete(self, model: Any, request: Request) -> None:
        await super().after_model_delete(model, request)
        await self._flush_role_caches()


class CategoryAdmin(AuditModelView, model=Categories):
    column_list = [Categories.name]
    column_searchable_list = [Categories.name]
    form_excluded_columns = [Categories.items]
    name = "تصنيف"
    name_plural = "التصنيفات"
    column_labels = {"name": "اسم التصنيف"}
    icon = "fa-solid fa-folder"


class GoodsAdmin(AuditModelView, model=Goods):
    column_list = [Goods.id, Goods.name, Goods.price, Goods.sale_percent,
                   Goods.sale_until, Goods.description, Goods.category_id]
    column_searchable_list = [Goods.name]
    column_sortable_list = [Goods.id, Goods.name, Goods.price]
    form_excluded_columns = [Goods.values]
    name = "المنتج"
    name_plural = "المنتجات"
    icon = "fa-solid fa-box"
    column_labels = {
        "id": "الرقم",
        "name": "اسم المنتج",
        "price": "السعر",
        "description": "الوصف",
        "category_id": "التصنيف",
        "sale_percent": "نسبة الخصم",
        "sale_until": "انتهاء الخصم",
        "stackvault_product_id": "معرّف منتج StackVault",
        "supplier_price": "سعر المورد",
        "supplier_stock": "مخزون المورد",
        "supplier_in_stock": "المنتج متوفر لدى المورد",
        "stackvault_enabled": "تفعيل StackVault",
        "stackvault_pricing_mode": "طريقة التسعير",
        "stackvault_pricing_value": "قيمة التسعير",
        "stock_quantity": "الكمية المحلية",
    }
    form_args = {
        "id": {"label": "الرقم"},
        "name": {"label": "اسم المنتج"},
        "price": {"label": "السعر"},
        "description": {"label": "الوصف"},
        "category_id": {"label": "التصنيف"},
        "stackvault_product_id": {"label": "معرّف منتج StackVault"},
        "supplier_price": {"label": "سعر المورد"},
        "supplier_stock": {"label": "مخزون المورد"},
        "supplier_in_stock": {"label": "المنتج متوفر لدى المورد"},
        "stackvault_enabled": {"label": "تفعيل StackVault"},
        "stackvault_pricing_mode": {"label": "طريقة التسعير"},
        "stackvault_pricing_value": {"label": "قيمة التسعير"},
        "stock_quantity": {"label": "الكمية المحلية"},
        "sale_percent": {
            "label": "نسبة الخصم",
            "description": (
                "نسبة الخصم (0-100) أثناء سريان الخصم. اتركها فارغة لتعطيل الخصم."
            ),
        },
        "sale_until": {
            "label": "انتهاء الخصم",
            "description": (
                "وقت انتهاء الخصم (UTC). يطبّق الخصم ما دام الوقت في المستقبل؛ "
                "والوقت المنقضي أو الفارغ يعني عدم وجود خصم فعّال."
            ),
        },
    }

    async def _invalidate(self, model: Any) -> None:
        name = getattr(model, "name", None)
        if name:
            safe_create_task(invalidate_item_cache(name))

    async def after_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        await super().after_model_change(data, model, is_created, request)
        await self._invalidate(model)

    async def after_model_delete(self, model: Any, request: Request) -> None:
        await super().after_model_delete(model, request)
        await self._invalidate(model)


class ItemValuesAdmin(AuditModelView, model=ItemValues):
    column_list = [ItemValues.id, ItemValues.item_id, ItemValues.value, ItemValues.is_infinity]
    column_searchable_list = [ItemValues.value]
    column_sortable_list = [ItemValues.id, ItemValues.item_id]
    name = "عنصر مخزون"
    name_plural = "عناصر المخزون"
    column_labels = {"id": "الرقم", "item_id": "المنتج", "value": "المحتوى", "is_infinity": "غير محدود"}
    icon = "fa-solid fa-warehouse"

    async def _item_name(self, model: Any) -> str | None:
        item_id = getattr(model, "item_id", None)
        return await get_item_name_by_id(int(item_id)) if item_id is not None else None

    async def _invalidate(self, name: str) -> None:
        safe_create_task(invalidate_item_cache(name))

    async def after_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        await super().after_model_change(data, model, is_created, request)
        name = await self._item_name(model)
        if not name:
            return
        await self._invalidate(name)

        if is_created and _notifier_bot is not None:
            safe_create_task(notify_restock(_notifier_bot, name))

    async def after_model_delete(self, model: Any, request: Request) -> None:
        await super().after_model_delete(model, request)
        name = await self._item_name(model)
        if name:
            await self._invalidate(name)


class BoughtGoodsAdmin(ModelView, model=BoughtGoods):
    column_list = [BoughtGoods.id, BoughtGoods.item_name, BoughtGoods.value,
                   BoughtGoods.price, BoughtGoods.buyer_id, BoughtGoods.bought_datetime,
                   BoughtGoods.unique_id]
    column_searchable_list = [BoughtGoods.item_name, BoughtGoods.buyer_id, BoughtGoods.unique_id]
    column_sortable_list = [BoughtGoods.id, BoughtGoods.bought_datetime, BoughtGoods.price]
    column_default_sort = (BoughtGoods.id, True)
    can_create = False
    can_edit = False
    can_delete = False
    name = "شراء"
    name_plural = "المشتريات"
    column_labels = {"id": "الرقم", "item_name": "اسم المنتج", "value": "المحتوى", "price": "السعر", "buyer_id": "المشتري", "bought_datetime": "تاريخ الشراء", "unique_id": "المعرّف الفريد"}
    icon = "fa-solid fa-cart-shopping"


    column_formatters = {
        "bought_datetime": lambda m, a: fmt_dt_smart(getattr(m, "bought_datetime", None)),
    }


class OperationsAdmin(ModelView, model=Operations):
    column_list = [Operations.id, Operations.user_id, Operations.operation_value,
                   Operations.operation_time]
    column_searchable_list = [Operations.user_id]
    column_sortable_list = [Operations.id, Operations.operation_time, Operations.operation_value]
    column_default_sort = (Operations.id, True)
    can_create = False
    can_edit = False
    can_delete = False
    name = "عملية"
    name_plural = "العمليات"
    column_labels = {"id": "الرقم", "user_id": "المستخدم", "operation_value": "قيمة العملية", "operation_time": "وقت العملية"}
    icon = "fa-solid fa-money-bill-transfer"


    column_formatters = {
        "operation_time": lambda m, a: fmt_dt_smart(getattr(m, "operation_time", None)),
    }


class PaymentsAdmin(ModelView, model=Payments):
    column_list = [Payments.id, Payments.provider, Payments.external_id, Payments.user_id,
                   Payments.amount, Payments.currency, Payments.status, Payments.created_at]
    column_searchable_list = [Payments.user_id, Payments.external_id, Payments.provider]
    column_sortable_list = [Payments.id, Payments.created_at, Payments.amount, Payments.status]
    column_default_sort = (Payments.id, True)
    can_create = False
    can_edit = False
    can_delete = False
    name = "دفعة"
    name_plural = "المدفوعات"
    column_labels = {"id": "الرقم", "provider": "بوابة الدفع", "external_id": "المعرّف الخارجي", "user_id": "المستخدم", "amount": "المبلغ", "currency": "العملة", "status": "الحالة", "created_at": "تاريخ الإنشاء"}
    icon = "fa-solid fa-credit-card"


    column_formatters = {
        "created_at": lambda m, a: fmt_dt_smart(getattr(m, "created_at", None)),
    }


class ReferralEarningsAdmin(ModelView, model=ReferralEarnings):
    column_list = [ReferralEarnings.id, ReferralEarnings.referrer_id,
                   ReferralEarnings.referral_id, ReferralEarnings.amount,
                   ReferralEarnings.original_amount, ReferralEarnings.created_at]
    column_searchable_list = [ReferralEarnings.referrer_id, ReferralEarnings.referral_id]
    column_sortable_list = [ReferralEarnings.id, ReferralEarnings.created_at, ReferralEarnings.amount]
    column_default_sort = (ReferralEarnings.id, True)
    can_create = False
    can_edit = False
    can_delete = False
    name = "أرباح إحالة"
    name_plural = "أرباح الإحالات"
    column_labels = {"id": "الرقم", "referrer_id": "المُحيل", "referral_id": "المُحال", "amount": "المبلغ", "original_amount": "المبلغ الأصلي", "created_at": "تاريخ الإنشاء"}
    icon = "fa-solid fa-handshake"


    column_formatters = {
        "created_at": lambda m, a: fmt_dt_smart(getattr(m, "created_at", None)),
    }


# ============================================================
#  Referral Settings & Rewards (الإعدادات والمكافآت)
# ============================================================
class ReferralSettingsAdmin(AuditModelView, model=ReferralSettings):
    """إعدادات نظام الإحالة - قابلة للتعديل."""
    name = "إعدادات الإحالة"
    name_plural = "إعدادات الإحالة"
    icon = "fa-solid fa-gift"
    
    column_list = [
        ReferralSettings.id,
        ReferralSettings.required_count,
        ReferralSettings.is_active,
        ReferralSettings.updated_at,
        ReferralSettings.updated_by,
        ReferralSettings.notes,
    ]
    column_labels = {
        "id": "الرقم",
        "required_count": "عدد المشترين المطلوب",
        "is_active": "مفعّل",
        "updated_at": "آخر تحديث",
        "updated_by": "آخر من عدّل",
        "notes": "ملاحظات",
    }
    column_sortable_list = [ReferralSettings.id, ReferralSettings.required_count]
    column_default_sort = (ReferralSettings.id, False)
    
    # السماح بالتعديل فقط (لا إنشاء/حذف)
    can_create = True
    can_delete = False
    can_edit = True


    column_formatters = {
        "updated_at": lambda m, a: fmt_dt_smart(getattr(m, "updated_at", None)),
    }


class ReferralProductRewardAdmin(ModelView, model=ReferralProductReward):
    """عدادات الإحالات لكل منتج."""
    name = "عدادات الإحالات"
    name_plural = "عدادات الإحالات"
    icon = "fa-solid fa-list-ol"
    
    column_list = [
        ReferralProductReward.id,
        ReferralProductReward.referrer_id,
        ReferralProductReward.referred_user_id,
        ReferralProductReward.product_name,
        ReferralProductReward.order_id,
        ReferralProductReward.is_counted,
        ReferralProductReward.created_at,
    ]
    column_labels = {
        "id": "الرقم",
        "referrer_id": "صاحب الإحالة",
        "referred_user_id": "العميل",
        "product_name": "المنتج",
        "order_id": "رقم الطلب",
        "is_counted": "محتسب",
        "created_at": "تاريخ الإنشاء",
    }
    column_searchable_list = [
        ReferralProductReward.referrer_id,
        ReferralProductReward.referred_user_id,
        ReferralProductReward.product_name,
    ]
    column_sortable_list = [
        ReferralProductReward.id,
        ReferralProductReward.created_at,
    ]
    column_default_sort = (ReferralProductReward.id, True)
    
    # للقراءة فقط (لا تعديل يدوي)
    can_create = False
    can_edit = False
    can_delete = True  # للسماح بحذف سجلات خاطئة


    column_formatters = {
        "created_at": lambda m, a: fmt_dt_smart(getattr(m, "created_at", None)),
    }


class ReferralRewardAdmin(ModelView, model=ReferralReward):
    """المكافآت المكتسبة."""
    name = "المكافآت"
    name_plural = "المكافآت"
    icon = "fa-solid fa-trophy"
    
    column_list = [
        ReferralReward.id,
        ReferralReward.user_id,
        ReferralReward.product_name,
        ReferralReward.reward_type,
        ReferralReward.status,
        ReferralReward.order_id,
        ReferralReward.delivered_at,
        ReferralReward.created_at,
    ]
    column_labels = {
        "id": "الرقم",
        "user_id": "المستخدم",
        "product_name": "المنتج",
        "reward_type": "نوع المكافأة",
        "status": "الحالة",
        "order_id": "رقم الطلب",
        "delivered_at": "تاريخ التسليم",
        "created_at": "تاريخ الإنشاء",
    }
    column_searchable_list = [
        ReferralReward.user_id,
        ReferralReward.product_name,
        ReferralReward.status,
    ]
    column_sortable_list = [
        ReferralReward.id,
        ReferralReward.status,
        ReferralReward.created_at,
    ]
    column_default_sort = (ReferralReward.id, True)
    
    # للقراءة فقط
    can_create = False
    can_edit = True  # للسماح بتغيير الحالة يدويًا
    can_delete = True


    column_formatters = {
        "delivered_at": lambda m, a: fmt_dt_smart(getattr(m, "delivered_at", None)),
        "created_at": lambda m, a: fmt_dt_smart(getattr(m, "created_at", None)),
    }


# ============================================================
#  Currency Settings (إعدادات أسعار الصرف)
# ============================================================
class CurrencySettingsAdmin(AuditModelView, model=CurrencyRates):
    """إعدادات أسعار الصرف - قابلة للتعديل."""
    name = "إعدادات أسعار الصرف"
    name_plural = "إعدادات أسعار الصرف"
    icon = "fa-solid fa-coins"

    column_list = [
        CurrencyRates.id,
        CurrencyRates.usd_to_yer,
        CurrencyRates.usd_to_sar,
        CurrencyRates.sar_to_yer,
        CurrencyRates.is_active,
        CurrencyRates.updated_at,
        CurrencyRates.updated_by,
        CurrencyRates.notes,
    ]
    column_labels = {
        "id": "الرقم",
        "usd_to_yer": "1 دولار = ؟ ريال يمني",
        "usd_to_sar": "1 دولار = ؟ ريال سعودي",
        "sar_to_yer": "1 سعودي = ؟ ريال يمني",
        "is_active": "مفعّل",
        "updated_at": "آخر تحديث",
        "updated_by": "آخر من عدّل",
        "notes": "ملاحظات",
    }
    column_sortable_list = [CurrencyRates.id]
    column_default_sort = (CurrencyRates.id, False)

    can_create = True
    can_delete = False
    can_edit = True

    async def after_model_change(self, data, model, is_created, request):
        await super().after_model_change(data, model, is_created, request)
        # مسح كاش أسعار الصرف
        try:
            from bot.database.methods.cache_utils import safe_create_task
            # لا نحتاج cache محدد حاليًا  نقرأ مباشرة من DB
            # لكن نضيف هذا السطر للتوافق المستقبلي
            _ = safe_create_task
        except Exception:
            pass

    def __str__(self):
        return f"CurrencyRates(USD-YER={self.usd_to_yer})"


    column_formatters = {
        "updated_at": lambda m, a: fmt_dt_smart(getattr(m, "updated_at", None)),
    }


# ============================================================
#  User Activity Log (سجل نشاط المستخدمين)
# ============================================================
class UserActivityAdmin(ModelView, model=UserActivity):
    """سجل كل نشاط مهم قام به المستخدم في البوت."""
    name = "نشاط مستخدم"
    name_plural = "سجل نشاط المستخدمين"
    icon = "fa-solid fa-user-clock"

    column_list = [
        UserActivity.id,
        UserActivity.user_id,
        UserActivity.first_name,
        UserActivity.username,
        UserActivity.action_ar,
        UserActivity.target,
        UserActivity.target_type,
        UserActivity.created_at,
    ]
    column_labels = {
        "id": "الرقم",
        "user_id": "معرّف المستخدم",
        "first_name": "الاسم",
        "username": "اسم المستخدم",
        "action_ar": "الإجراء",
        "target": "الهدف",
        "target_type": "نوع الهدف",
        "details": "التفاصيل",
        "created_at": "الوقت",
    }
    column_searchable_list = [
        UserActivity.user_id,
        UserActivity.username,
        UserActivity.target,
    ]
    column_sortable_list = [
        UserActivity.id,
        UserActivity.created_at,
    ]
    column_default_sort = (UserActivity.created_at, True)
    column_filters = [
        AllUniqueStringValuesFilter(UserActivity.action_type, title="الإجراء"),
        AllUniqueStringValuesFilter(UserActivity.target_type, title="نوع الهدف"),
    ]

    can_create = False
    can_edit = False
    can_delete = True
    page_size = 50

    column_formatters = {
        "created_at": lambda m, a: fmt_dt_smart(getattr(m, "created_at", None)),
    }


class AuditLogAdmin(ModelView, model=AuditLog):
    column_list = [AuditLog.id, AuditLog.timestamp, AuditLog.level, AuditLog.user_id,
                   AuditLog.action, AuditLog.resource_type, AuditLog.resource_id,
                   AuditLog.details, AuditLog.ip_address]
    column_searchable_list = [AuditLog.action, AuditLog.resource_type, AuditLog.details]
    column_sortable_list = [AuditLog.id, AuditLog.timestamp, AuditLog.level, AuditLog.action]
    column_default_sort = (AuditLog.id, True)
    can_create = False
    can_edit = False
    can_delete = False
    name = "سجل تدقيق"
    name_plural = "سجل التدقيق"
    column_labels = {"id": "الرقم", "timestamp": "الوقت", "level": "المستوى", "user_id": "المستخدم", "action": "الإجراء", "resource_type": "نوع المورد", "resource_id": "معرّف المورد", "details": "التفاصيل", "ip_address": "عنوان IP"}
    icon = "fa-solid fa-clipboard-list"

    column_formatters = {
        "timestamp": lambda m, a: fmt_dt_smart(getattr(m, "timestamp", None)),
    }


def _format_promo_scope_html(model, name):
    """Render scope, flagging a promo whose bound category/item was deleted.
    """
    scope = getattr(model, name, None) or "global"
    dangling = (
        (scope == "category" and getattr(model, "category_id", None) is None)
        or (scope == "item" and getattr(model, "item_id", None) is None)
    )
    if not dangling:
        return Markup(
            f'<span style="display:inline-block;background:#e2e8f0;padding:1px 6px;'
            f'border-radius:4px;font-size:11px">{escape(scope)}</span>'
        )
    return Markup(
        f'<span style="display:inline-block;background:#e2e8f0;padding:1px 6px;'
        f'border-radius:4px;font-size:11px">{escape(scope)}</span> '
        f'<span style="display:inline-block;background:#fed7d7;color:#9b2c2c;'
        f'padding:1px 6px;border-radius:4px;font-size:11px;font-weight:600" '
        f'title="The bound category/item was deleted. This promo now applies to nothing.">'
        f'DANGLING</span>'
    )


class PromoCodeAdmin(AuditModelView, model=PromoCodes):
    column_list = [PromoCodes.id, PromoCodes.code, PromoCodes.discount_type,
                   PromoCodes.discount_value, PromoCodes.scope, PromoCodes.category_id,
                   PromoCodes.item_id, PromoCodes.max_uses, PromoCodes.current_uses,
                   PromoCodes.is_active, PromoCodes.expires_at, PromoCodes.created_at]
    column_searchable_list = [PromoCodes.code]
    column_sortable_list = [PromoCodes.id, PromoCodes.code, PromoCodes.created_at]
    column_default_sort = (PromoCodes.id, True)
    form_columns = [PromoCodes.code, PromoCodes.discount_type, PromoCodes.discount_value,
                    PromoCodes.scope, PromoCodes.max_uses, PromoCodes.expires_at, PromoCodes.is_active]
    form_overrides = {"discount_type": SelectField, "scope": SelectField}
    form_args = {
        "discount_type": {
            "choices": [
                ("percent", "نسبة مئوية (خصم من السعر)"),
                ("fixed", "مبلغ ثابت (خصم من السعر)"),
                ("balance", "شحن الرصيد (إضافة للمستخدم)"),
            ],
            "description": "كيفية تطبيق discount_value.",
        },
        "scope": {
            "choices": [
                ("global", "عام (المتجر بالكامل)"),
                ("category", "تصنيف (اختر تصنيفًا)"),
                ("item", "منتج (اختر منتجًا)"),
            ],
            "description": (
                "Where the promo applies. Must match the binding: 'category' "
                "needs a Category selected, 'item' needs an Item selected, "
                "'global' needs neither. This is what keeps a promo scoped after "
                "its category/item is deleted."
            ),
        },
    }
    column_formatters = {"scope": _format_promo_scope_html}
    column_formatters_detail = {"scope": _format_promo_scope_html}
    name = "كود ترويجي"
    name_plural = "الأكواد الترويجية"
    column_labels = {"id": "الرقم", "code": "الكود", "discount_type": "نوع الخصم", "discount_value": "قيمة الخصم", "scope": "النطاق", "category_id": "التصنيف", "item_id": "المنتج", "max_uses": "الحد الأقصى للاستخدام", "current_uses": "الاستخدامات الحالية", "is_active": "نشط", "expires_at": "تاريخ الانتهاء", "created_at": "تاريخ الإنشاء"}
    icon = "fa-solid fa-tag"

    async def scaffold_form(self, *args, **kwargs):
        """Add Category / Item as dropdowns of real records."""
        Form = await super().scaffold_form(*args, **kwargs)

        async with self.session_maker() as s:
            cats = (await s.execute(
                sa_select(Categories.id, Categories.name).order_by(Categories.name)
            )).all()
            items = (await s.execute(
                sa_select(Goods.id, Goods.name).order_by(Goods.name)
            )).all()

        none_label = "— بلا ربط (عام) —"
        cat_choices = [("", none_label)] + [(str(cid), name) for cid, name in cats]
        item_choices = [("", none_label)] + [(str(gid), name) for gid, name in items]

        def _coerce(v):
            return int(v) if v not in (None, "", "None") else None

        class PromoFormWithBindings(Form):
            category_id = SelectField(
                "التصنيف", choices=cat_choices, coerce=_coerce,
                validators=[WtfOptional()],
                description="Only for scope = category.",
            )
            item_id = SelectField(
                "المنتج", choices=item_choices, coerce=_coerce,
                validators=[WtfOptional()],
                description="Only for scope = item.",
            )

        return PromoFormWithBindings

    async def on_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        """Validate/normalize a promo before persisting."""
        code = (data.get("code") or "").strip().upper()
        if not code:
            raise ValueError("Code is required.")
        data["code"] = code

        dtype = data.get("discount_type")
        if dtype not in ("percent", "fixed", "balance"):
            raise ValueError("discount_type must be one of: percent, fixed, balance.")

        try:
            dval = Decimal(str(data.get("discount_value")))
        except (InvalidOperation, TypeError):
            raise ValueError("discount_value must be a number.")
        if dval < 0:
            raise ValueError("discount_value must be >= 0.")
        if dtype == "percent" and dval > 100:
            raise ValueError("A percent discount_value must be between 0 and 100.")

        # The SelectFields coerce to int or None; normalize anything else too.
        def _as_id(v):
            if v in (None, "", "None"):
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                return None

        category_id = _as_id(data.get("category_id"))
        item_id = _as_id(data.get("item_id"))
        data["category_id"] = category_id
        data["item_id"] = item_id

        if category_id is not None and item_id is not None:
            raise ValueError("A promo cannot bind both a category and an item — choose one.")

        scope = (data.get("scope") or "global").strip()
        expected = promo_scope_for(category_id, item_id)
        if scope != expected:
            raise ValueError(
                f"Scope '{scope}' does not match the binding — select '{expected}' "
                f"(or set/clear the matching Category/Item)."
            )


class CartItemsAdmin(ModelView, model=CartItems):
    column_list = [CartItems.id, CartItems.user_id, CartItems.item_id, CartItems.added_at]
    column_searchable_list = [CartItems.user_id, CartItems.item_id]
    column_sortable_list = [CartItems.id, CartItems.added_at]
    column_default_sort = (CartItems.id, True)
    can_create = False
    can_edit = False
    can_delete = False
    name = "عنصر سلة"
    name_plural = "عناصر السلة"
    column_labels = {"id": "الرقم", "user_id": "المستخدم", "item_id": "المنتج", "added_at": "تاريخ الإضافة"}
    icon = "fa-solid fa-cart-plus"


    column_formatters = {
        "added_at": lambda m, a: fmt_dt_smart(getattr(m, "added_at", None)),
    }



class ReviewsAdmin(AuditModelView, model=Reviews):
    column_list = [Reviews.id, Reviews.user_id, Reviews.item_id,
                   Reviews.rating, Reviews.text, Reviews.created_at]
    column_searchable_list = [Reviews.user_id, Reviews.item_id]
    column_sortable_list = [Reviews.id, Reviews.rating, Reviews.created_at]
    column_default_sort = (Reviews.id, True)
    name = "تقييم"
    name_plural = "التقييمات"
    column_labels = {"id": "الرقم", "user_id": "المستخدم", "item_id": "المنتج", "rating": "التقييم", "text": "النص", "created_at": "تاريخ الإنشاء"}
    icon = "fa-solid fa-star"

    async def _invalidate(self, model: Any) -> None:
        # avg_rating is cached for 600s and keyed by product name, so editing a rating here would otherwise not show up in the bot until it expires.
        item_id = getattr(model, "item_id", None)
        if item_id is None:
            return
        name = await get_item_name_by_id(int(item_id))
        if name:
            safe_create_task(invalidate_rating_cache(name))

    async def after_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        await super().after_model_change(data, model, is_created, request)
        await self._invalidate(model)

    async def after_model_delete(self, model: Any, request: Request) -> None:
        await super().after_model_delete(model, request)
        await self._invalidate(model)


    column_formatters = {
        "created_at": lambda m, a: fmt_dt_smart(getattr(m, "created_at", None)),
    }


# Health & Metrics Endpoints
async def health_check(request: Request) -> JSONResponse:
    db_ok = True
    try:
        async with Database().session() as s:
            await s.execute(text("SELECT 1"))
    except Exception as e:
        logger.error(f"Health check database error: {e}")
        db_ok = False

    status_code = 200 if db_ok else 503
    if not request.session.get("authenticated"):
        return JSONResponse(
            {"status": "healthy" if db_ok else "unhealthy"},
            status_code=status_code,
        )

    # Authenticated operators get the full diagnostic view.
    health_status = {
        "status": "healthy" if db_ok else "unhealthy",
        "checks": {"database": "ok" if db_ok else "error"},
    }

    cache = get_cache_manager()
    if cache:
        health_status["checks"]["redis"] = "ok" if cache._healthy else "degraded"
    else:
        health_status["checks"]["redis"] = "not configured"

    metrics = get_metrics()
    if metrics:
        health_status["checks"]["metrics"] = "ok"
        health_status["uptime"] = metrics.get_metrics_summary()["uptime_seconds"]

    return JSONResponse(health_status, status_code=status_code)


async def prometheus_metrics(request: Request) -> PlainTextResponse:
    if not request.session.get("authenticated"):
        return PlainTextResponse("Unauthorized", status_code=401)
    metrics = get_metrics()
    if not metrics:
        return PlainTextResponse("# Metrics not initialized\n", status_code=503)
    return PlainTextResponse(metrics.export_to_prometheus(), media_type="text/plain")


async def metrics_json(request: Request) -> JSONResponse:
    if not request.session.get("authenticated"):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    metrics = get_metrics()
    if not metrics:
        return JSONResponse({"error": "Metrics not initialized"}, status_code=503)
    return JSONResponse(metrics.get_metrics_summary(), status_code=200)


async def stackvault_pricing_page(request: Request):
    """StackVault catalog and pricing view for administrators."""
    if not request.session.get("authenticated"):
        return RedirectResponse(url="/admin/login", status_code=303)

    templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "templates"))
    products = []
    markup = None
    error = None
    success = None

    if request.method == "POST":
        form = await request.form()
        action = form.get("action")
        if action in ("save_override", "remove_override"):
            try:
                product_id = str(form.get("product_id") or "").strip()
                if not product_id:
                    raise ValueError("معرّف المنتج غير صالح.")
                async with Database().session() as session:
                    override = (await session.execute(
                        select(StackVaultPriceOverride).where(
                            StackVaultPriceOverride.product_id == product_id
                        )
                    )).scalars().first()
                    if action == "remove_override":
                        if override is not None:
                            await session.delete(override)
                        audit_details = f"removed manual_price for product_id={product_id}"
                        audit_action = "stackvault_manual_price_removed"
                    else:
                        try:
                            manual_price = Decimal(str(form.get("manual_price")).strip())
                            if not manual_price.is_finite() or manual_price < 0:
                                raise ValueError
                        except (InvalidOperation, TypeError, ValueError, AttributeError):
                            raise ValueError("السعر اليدوي يجب أن يكون رقمًا صالحًا finite وأكبر من أو يساوي صفرًا.")
                        manual_price = manual_price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                        if override is None:
                            override = StackVaultPriceOverride(
                                product_id=product_id,
                                manual_price=manual_price,
                            )
                            session.add(override)
                            audit_action = "stackvault_manual_price_added"
                        else:
                            override.manual_price = manual_price
                            audit_action = "stackvault_manual_price_updated"
                        audit_details = f"manual_price={manual_price} for product_id={product_id}"
                    await session.commit()
                await log_audit(
                    audit_action,
                    resource_type="StackVaultPriceOverride",
                    resource_id=product_id,
                    details=audit_details,
                    ip_address=_client_ip(request),
                )
                success = "تم تحديث السعر اليدوي بنجاح." if action == "save_override" else "تمت إزالة السعر اليدوي بنجاح."
            except ValueError as exc:
                error = str(exc)
            except Exception:
                logger.exception("Failed to update StackVault manual price")
                error = "تعذر حفظ التغيير. لم يتم تسجيل نجاح العملية."

    try:
        async with StackVaultClient() as client:
            source_products = await client.get_products()
        # Keep incomplete supplier records renderable and compatible with
        # prepare_catalog, which expects an ``id`` key even when it is null.
        catalog_products = [
            {**product, "id": product.get("id")}
            for product in source_products
            if isinstance(product, dict)
        ]
        ids = [str(product["id"]) for product in catalog_products if product.get("id") is not None]
        async with Database().session() as session:
            settings = (await session.execute(select(StackVaultPricingSettings))).scalars().first()
            markup = getattr(settings, "default_markup_percentage", None)
            overrides = (await session.execute(
                select(StackVaultPriceOverride).where(StackVaultPriceOverride.product_id.in_(ids))
            )).scalars().all() if ids else []
        override_map = {str(row.product_id): row.manual_price for row in overrides}
        for product in catalog_products:
            override = override_map.get(str(product.get("id")))
            if override is not None:
                product["manual_price"] = override
        products = await prepare_catalog(catalog_products)
        for product in products:
            product["manual_price"] = override_map.get(str(product.get("id")))
    except StackVaultAPIError as exc:
        error = f"تعذر جلب منتجات StackVault: {exc}"
    except Exception:
        logger.exception("StackVault pricing page failed")
        error = "تعذر الوصول إلى قاعدة البيانات أو تجهيز بيانات التسعير."

    return templates.TemplateResponse(
        request,
        "stackvault_pricing.html",
        {"title": "تسعير StackVault", "products": products, "markup": markup, "error": error, "success": success},
    )


# ============================================================
#  v76: التحكم بقناة التحديثات (updates channel control)
#  One page: per-supplier master switch, per-event-kind switches and
#  per-top-folder switches. Settings table is created by idempotent
#  DDL on first use (same pattern as site_notifications); a missing
#  row means enabled, so nothing changes until the admin toggles.
# ============================================================

_UPDATES_CONTROL_DDL = (
    "CREATE TABLE IF NOT EXISTS updates_channel_control ("
    "supplier_id BIGINT NOT NULL, "
    "folder_path VARCHAR(500) NOT NULL DEFAULT '', "
    "kind VARCHAR(30) NOT NULL DEFAULT '', "
    "enabled BOOLEAN NOT NULL DEFAULT TRUE, "
    "updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
    "PRIMARY KEY (supplier_id, folder_path, kind))",
)
_UPDATES_KIND_LABELS = (
    ("new", "منتج جديد"),
    ("price", "تغير السعر"),
    ("qty_up", "إضافة كمية"),
    ("qty_down", "نقص كمية / قرب النفاد"),
    ("out", "نفاد"),
    ("back", "عودة للمخزون"),
)


async def _updates_control_ensure(session) -> None:
    for stmt in _UPDATES_CONTROL_DDL:
        await session.execute(text(stmt))


def _toggle_form(supplier_id, folder_path, kind, enabled, label) -> str:
    state = "مشغّل ✅" if enabled else "موقوف ⛔"
    color = "#1a7f37" if enabled else "#b42318"
    return (
        '<form method="post" style="display:inline-block;margin:2px">'
        f'<input type="hidden" name="supplier_id" value="{int(supplier_id)}">'
        f'<input type="hidden" name="folder_path" value="{escape(folder_path)}">'
        f'<input type="hidden" name="kind" value="{escape(kind)}">'
        f'<input type="hidden" name="enabled" value="{0 if enabled else 1}">'
        f'<button type="submit" style="min-height:40px;padding:6px 12px;'
        f'border-radius:8px;border:1px solid {color};color:{color};'
        f'background:transparent;cursor:pointer;font-size:14px">'
        f'{escape(label)}: {state}</button></form>'
    )


async def updates_control_page(request: Request):
    """التحكم بقناة التحديثات: supplier / event-kind / folder switches."""
    if not request.session.get("authenticated"):
        return RedirectResponse(url="/admin/login", status_code=303)
    success = None
    error = None
    if request.method == "POST":
        try:
            form = await request.form()
            sid = int(str(form.get("supplier_id") or "0"))
            folder_path = str(form.get("folder_path") or "")[:500]
            kind = str(form.get("kind") or "")[:30]
            enabled = str(form.get("enabled") or "1") == "1"
            async with Database().session() as session:
                await _updates_control_ensure(session)
                await session.execute(text(
                    "INSERT INTO updates_channel_control "
                    "(supplier_id, folder_path, kind, enabled, updated_at) "
                    "VALUES (:sid, :fp, :kind, :en, now()) "
                    "ON CONFLICT (supplier_id, folder_path, kind) "
                    "DO UPDATE SET enabled = EXCLUDED.enabled, updated_at = now()"
                ), {"sid": sid, "fp": folder_path, "kind": kind, "en": enabled})
                await session.commit()
            success = "تم الحفظ. يسري الإعداد من المزامنة القادمة مباشرة بلا إعادة تشغيل."
        except Exception:
            logger.exception("Updates control save failed")
            error = "تعذر حفظ الإعداد."
    suppliers = []
    folders = {}
    settings = {}
    try:
        async with Database().session() as session:
            await _updates_control_ensure(session)
            await session.commit()
            rows = (await session.execute(text(
                "SELECT id, name, display_name FROM suppliers ORDER BY sort_order, id"
            ))).all()
            suppliers = [(int(r[0]), (r[2] or r[1] or "")) for r in rows]
            try:
                frows = (await session.execute(text(
                    "SELECT supplier_id, name, path FROM supplier_folders "
                    "WHERE parent_id IS NULL ORDER BY supplier_id, sort_order, name"
                ))).all()
                for sid, fname, fpath in frows:
                    folders.setdefault(int(sid), []).append((fname, fpath))
            except Exception:
                folders = {}
            srows = (await session.execute(text(
                "SELECT supplier_id, folder_path, kind, enabled "
                "FROM updates_channel_control"
            ))).all()
            for sid, fp, kind, en in srows:
                settings[(int(sid), fp or "", kind or "")] = bool(en)
    except Exception:
        logger.exception("Updates control load failed")
        error = error or "تعذر تحميل الإعدادات."
    parts = [
        '<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>التحكم بقناة التحديثات</title></head>'
        '<body style="font-family:sans-serif;margin:16px;line-height:1.7">'
        '<h2>📣 التحكم بقناة التحديثات</h2>'
        '<p>كل مفتاح يبدّل فوراً عند الضغط عليه. الافتراضي: كل شيء مشغّل. '
        'إيقاف مجلد يوقف منشورات منتجاته فقط، وإيقاف نوع حدث يوقفه عند '
        'هذا المورد فقط. منشورات الشراء وإعلاناتك اليدوية لا تتأثر.</p>'
        '<p><a href="/admin">رجوع للوحة التحكم</a></p>'
    ]
    if success:
        parts.append(f'<p style="color:#1a7f37"><b>{escape(success)}</b></p>')
    if error:
        parts.append(f'<p style="color:#b42318"><b>{escape(error)}</b></p>')
    for sid, sname in suppliers:
        parts.append(
            '<div style="border:1px solid #8884;border-radius:12px;'
            'padding:12px;margin:12px 0">'
            f'<h3 style="margin:4px 0">{escape(sname)} '
            f'<small>(مورد {sid})</small></h3>'
        )
        parts.append(_toggle_form(
            sid, "", "", settings.get((sid, "", ""), True),
            "النشر في القناة"))
        parts.append('<div>أنواع الأحداث:<br>')
        for kind, label in _UPDATES_KIND_LABELS:
            parts.append(_toggle_form(
                sid, "", kind, settings.get((sid, "", kind), True), label))
        parts.append('</div>')
        sup_folders = folders.get(sid) or []
        if sup_folders:
            parts.append('<div>المجلدات الرئيسية:<br>')
            for fname, fpath in sup_folders:
                parts.append(_toggle_form(
                    sid, fpath, "",
                    settings.get((sid, fpath, ""), True), fname))
            parts.append('</div>')
        parts.append('</div>')
    parts.append('</body></html>')
    return HTMLResponse("".join(parts))


_MAINTENANCE_PRESETS = [
    ("health", "ظرف صحي طارئ", "أخوتنا الكرام، نعتذر عن إيقاف الخدمة مؤقتاً لظرف صحي طارئ يمر به صاحب المنصة، ولن نستطيع الرد على الرسائل أو تنفيذ الطلبات خلال هذه الفترة. نسألكم الدعاء له بالشفاء العاجل، ونعود إليكم بإذن الله فور تحسّن حالته. شكراً لتفهّمكم."),
    ("short", "صيانة قصيرة", "المتجر متوقف مؤقتاً لصيانة قصيرة، ونعود خلال ساعات بإذن الله. شكراً لصبركم."),
    ("prices", "تحديث أسعار ومنتجات", "نحدّث الأسعار والمنتجات حالياً، والشراء متوقف مؤقتاً حتى اكتمال التحديث. نعود قريباً بإذن الله."),
    ("vacation", "إجازة مؤقتة", "المنصة في إجازة مؤقتة، والشراء والردود متوقفة حتى عودتنا. شكراً لتفهّمكم."),
    ("custom", "نص مخصص (اكتبه بنفسك)", ""),
]


async def _site_setting_set(session, name, value):
    await session.execute(text(
        "INSERT INTO site_settings (name, value) VALUES (:name, :value) "
        "ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value"),
        {"name": name, "value": value})


async def maintenance_control_page(request: Request):
    """إعدادات المتجر والصيانة: نفس إعدادات /shop/settings من اللوحة."""
    if not request.session.get("authenticated"):
        return RedirectResponse(url="/admin/login", status_code=303)
    success = None
    error = None
    if request.method == "POST":
        try:
            form = await request.form()
            preset = str(form.get("maintenance_preset") or "custom").strip()
            preset_text = {k: t for k, _l, t in _MAINTENANCE_PRESETS if t}
            if preset not in preset_text:
                preset = "custom"
            message = str(form.get("maintenance_message") or "").strip()
            if preset != "custom":
                message = preset_text[preset]
            async with Database().session() as session:
                await session.execute(text(
                    "CREATE TABLE IF NOT EXISTS site_settings "
                    "(name TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')"))
                await _site_setting_set(
                    session, "maintenance_mode",
                    "1" if "maintenance_enabled" in form else "0")
                await _site_setting_set(session, "maintenance_preset", preset)
                await _site_setting_set(session, "maintenance_message", message)
                await _site_setting_set(
                    session, "announcement_text",
                    str(form.get("announcement_text") or "").strip())
                await _site_setting_set(
                    session, "ticker_enabled",
                    "1" if "ticker_enabled" in form else "0")
                await _site_setting_set(
                    session, "visitor_show",
                    "1" if "visitor_show" in form else "0")
                await session.commit()
            success = "تم الحفظ. يسري وضع الصيانة على الموقع والبوت خلال ثوانٍ."
        except Exception:
            logger.exception("Maintenance control save failed")
            error = "تعذر حفظ الإعداد."
    settings = {"maintenance_mode": "0", "maintenance_message": "",
                 "maintenance_preset": "custom", "announcement_text": "",
                 "ticker_enabled": "1", "visitor_show": "0"}
    try:
        async with Database().session() as session:
            await session.execute(text(
                "CREATE TABLE IF NOT EXISTS site_settings "
                "(name TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '')"))
            await session.commit()
            rows = (await session.execute(
                text("SELECT name, value FROM site_settings"))).all()
            for name, value in rows:
                if name in settings:
                    settings[name] = value or ""
    except Exception:
        logger.exception("Maintenance control load failed")
    options = []
    for key, label, ptext in _MAINTENANCE_PRESETS:
        sel = " selected" if settings["maintenance_preset"] == key else ""
        options.append(
            f'<option value="{key}" data-text="{escape(ptext)}"{sel}>'
            f'{escape(label)}</option>')
    def _chk(name):
        return " checked" if settings.get(name) == "1" else ""
    note = ""
    if success:
        note = f'<p style="background:#12351f;color:#b7f0c9;padding:10px;border-radius:8px">{escape(success)}</p>'
    if error:
        note = f'<p style="background:#3a1414;color:#f0b7b7;padding:10px;border-radius:8px">{escape(error)}</p>'
    state = "مفعّل الآن: الشراء والشحن متوقفان في الموقع والبوت" \
        if settings["maintenance_mode"] == "1" else "غير مفعّل: المتجر والبوت يعملان طبيعياً"
    html = f"""<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>إعدادات المتجر والصيانة</title></head>
<body style="font-family:sans-serif;background:#0b1220;color:#e8eef7;padding:16px;max-width:760px;margin:auto">
<h2>إعدادات المتجر والصيانة</h2>
<p>الحالة: <b>{escape(state)}</b></p>{note}
<form method="post">
<label style="display:block;margin:12px 0"><input type="checkbox" name="maintenance_enabled" value="1"{_chk("maintenance_mode")}> إيقاف الموقع والبوت للصيانة ومنع الشراء والشحن</label>
<label>نص جاهز لرسالة الصيانة<br>
<select name="maintenance_preset" onchange="maintPreset(this)" style="width:100%;padding:10px;margin:6px 0">{''.join(options)}</select></label>
<label>رسالة الصيانة (تظهر للعملاء في الموقع والبوت)<br>
<textarea id="maintenance_message" name="maintenance_message" rows="3" style="width:100%;padding:10px;margin:6px 0">{escape(settings["maintenance_message"])}</textarea></label>
<label>نص شريط الإعلان (اتركه فارغاً لإخفائه)<br>
<textarea name="announcement_text" rows="2" style="width:100%;padding:10px;margin:6px 0">{escape(settings["announcement_text"])}</textarea></label>
<label style="display:block;margin:12px 0"><input type="checkbox" name="ticker_enabled" value="1"{_chk("ticker_enabled")}> إظهار شريط الإشعارات</label>
<label style="display:block;margin:12px 0"><input type="checkbox" name="visitor_show" value="1"{_chk("visitor_show")}> إظهار عداد الزوار</label>
<button type="submit" style="padding:12px 28px;font-size:16px">حفظ الإعدادات</button>
</form>
<p><a href="/shop/settings" style="color:#f5c542">صفحة إعدادات المتجر الأصلية</a></p>
<script>
function maintPreset(s){{var t=s.options[s.selectedIndex].dataset.text;if(t){{document.getElementById('maintenance_message').value=t;}}}}
</script>
</body></html>"""
    return HTMLResponse(html)


class MaintenanceControlView(BaseView):
    name = "إعدادات المتجر والصيانة"
    icon = "fa-solid fa-screwdriver-wrench"

    @expose("/maintenance-control", methods=["GET", "POST"])
    async def maintenance_control(self, request: Request):
        return await maintenance_control_page(request)


class UpdatesControlView(BaseView):
    name = "التحكم بقناة التحديثات"
    icon = "fa-solid fa-bullhorn"

    @expose("/updates-control", methods=["GET", "POST"])
    async def updates_control(self, request: Request):
        return await updates_control_page(request)


class StackVaultPricingView(BaseView):
    name = "تسعير StackVault"
    icon = "fa-solid fa-tags"

    @expose("/stackvault-pricing", methods=["GET", "POST"])
    async def pricing(self, request: Request):
        return await stackvault_pricing_page(request)


# App Factory


class BotRuleAdmin(ModelView, model=BotRule):
    name = "قوانين البوت"
    name_plural = "قوانين البوت"
    icon = "fa-solid fa-scroll"

    column_list = [
        BotRule.id,
        BotRule.text,
        BotRule.text_en,
        BotRule.sort_order,
        BotRule.is_active,
        BotRule.created_at,
        BotRule.updated_at,
    ]
    column_sortable_list = [
        BotRule.id,
        BotRule.sort_order,
    ]
    column_labels = {
        "text": "نص القانون",
        "text_en": "النص الإنجليزي",
        "sort_order": "الترتيب",
        "is_active": "مفعل",
        "created_at": "أُنشئ",
        "updated_at": "آخر تحديث",
    }
    column_searchable_list = [BotRule.text, BotRule.text_en]
    form_columns = ["text", "text_en", "sort_order", "is_active"]
    page_size = 50


class SupplierPricingRuleAdmin(ModelView, model=SupplierPricingRule):
    """Pricing rules per supplier (markup percent/fixed)."""
    name = "قواعد التسعير"
    name_plural = "قواعد تسعير الموردين"
    icon = "fa-solid fa-tags"

    column_list = [
        SupplierPricingRule.id,
        SupplierPricingRule.supplier_id,
        SupplierPricingRule.markup_percent,
        SupplierPricingRule.markup_fixed,
        SupplierPricingRule.default_fixed_profit,
        SupplierPricingRule.min_margin_percent,
        SupplierPricingRule.min_selling_price,
        SupplierPricingRule.max_selling_price,
        SupplierPricingRule.round_to,
        SupplierPricingRule.updated_at,
    ]
    column_sortable_list = [
        SupplierPricingRule.id,
        SupplierPricingRule.supplier_id,
        SupplierPricingRule.markup_percent,
    ]
    column_default_sort = [("id", True)]
    column_labels = {
        "supplier_id": "المورد",
        "markup_percent": "نسبة الربح %",
        "markup_fixed": "زيادة ثابتة",
        "default_fixed_profit": "ربح ثابت افتراضي",
        "min_margin_percent": "حد أدنى للربح %",
        "min_selling_price": "أدنى سعر بيع",
        "max_selling_price": "أعلى سعر بيع",
        "round_to": "تقريب إلى",
        "updated_at": "آخر تحديث",
    }
    page_size = 25

    def __str__(self):
        return f"Pricing #{self.id}"


    column_formatters = {
        "updated_at": lambda m, a: fmt_dt_smart(getattr(m, "updated_at", None)),
    }


class SupplierCategoryMarkupAdmin(ModelView, model=SupplierCategoryMarkup):
    """Category-specific markup overrides."""
    name = "تسعير الفئات"
    name_plural = "تسعير فئات الموردين"
    icon = "fa-solid fa-layer-group"

    column_list = [
        SupplierCategoryMarkup.id,
        SupplierCategoryMarkup.supplier_id,
        SupplierCategoryMarkup.category_keyword,
        SupplierCategoryMarkup.markup_percent,
        SupplierCategoryMarkup.fixed_profit,
    ]
    column_searchable_list = [
        SupplierCategoryMarkup.category_keyword,
    ]
    column_default_sort = [("id", True)]
    column_labels = {
        "supplier_id": "المورد",
        "category_keyword": "الفئة",
        "markup_percent": "نسبة الربح %",
        "fixed_profit": "ربح ثابت",
    }
    page_size = 50

    def __str__(self):
        return f"{self.category_keyword} +{self.markup_percent}%"


class SupplierPriceOverrideAdmin(ModelView, model=SupplierPriceOverride):
    """Fixed price overrides for specific products."""
    name = "تجاوزات الأسعار"
    name_plural = "تجاوزات أسعار الموردين"
    icon = "fa-solid fa-lock"

    column_list = [
        SupplierPriceOverride.id,
        SupplierPriceOverride.supplier_id,
        SupplierPriceOverride.external_id,
        SupplierPriceOverride.fixed_price,
        SupplierPriceOverride.reason,
        SupplierPriceOverride.created_at,
    ]
    column_searchable_list = [
        SupplierPriceOverride.external_id,
        SupplierPriceOverride.reason,
    ]
    column_default_sort = [("id", True)]
    column_labels = {
        "supplier_id": "المورد",
        "external_id": "معرّف المنتج",
        "fixed_price": "السعر المثبّت",
        "reason": "السبب",
        "created_at": "تاريخ الإنشاء",
    }
    page_size = 50

    def __str__(self):
        return f"Override {self.external_id} -> {self.fixed_price}"


    column_formatters = {
        "created_at": lambda m, a: fmt_dt_smart(getattr(m, "created_at", None)),
    }


class SupplierOrderAdmin(ModelView, model=SupplierOrder):
    """Purchase orders (reserved for future automation)."""
    name = "طلبات الموردين"
    name_plural = "طلبات الموردين"
    icon = "fa-solid fa-receipt"

    column_list = [
        SupplierOrder.id,
        SupplierOrder.supplier_id,
        SupplierOrder.user_id,
        SupplierOrder.product_id,
        SupplierOrder.quantity,
        SupplierOrder.cost_price,
        SupplierOrder.selling_price,
        SupplierOrder.profit,
        SupplierOrder.status,
        SupplierOrder.created_at,
        SupplierOrder.completed_at,
    ]
    column_sortable_list = [
        SupplierOrder.id,
        SupplierOrder.status,
        SupplierOrder.created_at,
    ]
    column_default_sort = [("created_at", True)]
    column_filters = [
        ForeignKeyFilter(SupplierOrder.supplier_id, Supplier.name, title="المورد"),
        AllUniqueStringValuesFilter(SupplierOrder.status, title="الحالة"),
    ]
    column_labels = {
        "supplier_id": "المورد",
        "user_id": "المستخدم",
        "product_id": "المنتج",
        "quantity": "الكمية",
        "cost_price": "التكلفة",
        "selling_price": "سعر البيع",
        "profit": "الربح",
        "status": "الحالة",
        "created_at": "تاريخ الإنشاء",
        "completed_at": "تاريخ الإكمال",
    }
    page_size = 50

    def status_badge(model, _attr) -> Markup:
        colors = {
            "pending":   "#f0ad4e",
            "completed": "#5cb85c",
            "failed":    "#d9534f",
            "refunded":  "#999999",
        }
        color = colors.get(model.status, "#666666")
        return Markup(
            f'<span style="background:{color};color:#fff;'
            f'padding:2px 8px;border-radius:4px;font-size:12px;">'
            f'{model.status}</span>'
        )

    column_formatters = {
        "status": lambda m, a: SupplierOrderAdmin.status_badge(m, a),
    }

    def __str__(self):
        return f"SupplierOrder#{self.id}"


class SupplierSyncLogAdmin(ModelView, model=SupplierSyncLog):
    """Log of sync operations per supplier (read-only)."""
    name = "سجل المزامنة"
    name_plural = "سجل مزامنة الموردين"
    icon = "fa-solid fa-clock-rotate-left"

    can_create = False
    can_edit = False
    can_delete = True

    column_list = [
        SupplierSyncLog.id,
        SupplierSyncLog.supplier_id,
        SupplierSyncLog.started_at,
        SupplierSyncLog.finished_at,
        SupplierSyncLog.status,
        SupplierSyncLog.products_total,
        SupplierSyncLog.products_added,
        SupplierSyncLog.products_updated,
        SupplierSyncLog.products_removed,
        SupplierSyncLog.price_changes,
    ]
    column_sortable_list = [
        SupplierSyncLog.id,
        SupplierSyncLog.started_at,
        SupplierSyncLog.status,
    ]
    column_default_sort = [("started_at", True)]
    column_filters = [
        ForeignKeyFilter(SupplierSyncLog.supplier_id, Supplier.name, title="المورد"),
        AllUniqueStringValuesFilter(SupplierSyncLog.status, title="الحالة"),
    ]
    column_labels = {
        "supplier_id": "المورد",
        "started_at": "بدأت",
        "finished_at": "انتهت",
        "status": "الحالة",
        "products_total": "الإجمالي",
        "products_added": "مُضاف",
        "products_updated": "مُحدَّث",
        "products_removed": "محذوف",
        "price_changes": "تغيّر السعر",
    }
    page_size = 50

    def status_badge(model, _attr) -> Markup:
        colors = {
            "running": "#5bc0de",
            "success": "#5cb85c",
            "partial": "#f0ad4e",
            "failed":  "#d9534f",
        }
        color = colors.get(model.status, "#666666")
        return Markup(
            f'<span style="background:{color};color:#fff;'
            f'padding:2px 8px;border-radius:4px;font-size:12px;">'
            f'{model.status}</span>'
        )

    column_formatters = {
        "status": lambda m, a: SupplierSyncLogAdmin.status_badge(m, a),
    }

    def __str__(self):
        return f"SyncLog#{self.id}"


def _transfer_link(model, attribute):
    from markupsafe import Markup
    if getattr(model, "is_blocked", False):
        return Markup('<span style="color:#b42318">محظور نهائياً ⛔</span>')
    if getattr(model, "show_in_local", False):
        return Markup(f'<a href="/admin/supplier-product-toggle/{model.id}">إرجاع من المميزة</a>')
    return Markup(f'<a href="/admin/supplier-product-toggle/{model.id}">نقل إلى المميزة</a>')


class SupplierProductAdmin(ModelView, model=SupplierProduct):
    """Products fetched from external suppliers."""
    name = "منتجات الموردين"
    name_plural = "منتجات الموردين"
    icon = "fa-solid fa-boxes-stacked"

    column_list = [
        SupplierProduct.id,
        SupplierProduct.supplier_id,
        SupplierProduct.name,
        SupplierProduct.category,
        SupplierProduct.show_in_local,
        SupplierProduct.is_available,
        SupplierProduct.cost_price,
        SupplierProduct.fixed_profit,
        SupplierProduct.selling_price,
        SupplierProduct.manual_price,
        SupplierProduct.stock,
        SupplierProduct.is_visible,
        SupplierProduct.is_blocked,
        SupplierProduct.last_synced_at,
    ]
    column_searchable_list = [
        SupplierProduct.name,
        SupplierProduct.external_id,
    ]
    column_sortable_list = [
        SupplierProduct.id,
        SupplierProduct.cost_price,
        SupplierProduct.selling_price,
        SupplierProduct.stock,
        SupplierProduct.last_synced_at,
    ]
    column_default_sort = [("id", True)]
    column_filters = [
        ForeignKeyFilter(SupplierProduct.supplier_id, Supplier.name, title="المورد"),
        AllUniqueStringValuesFilter(SupplierProduct.category, title="الفئة"),
        BooleanFilter(SupplierProduct.is_visible, title="ظاهر"),
        BooleanFilter(SupplierProduct.is_available, title="متوفر"),
        BooleanFilter(SupplierProduct.show_in_local, title="في المحلية"),
        BooleanFilter(SupplierProduct.is_blocked, title="محظور نهائياً"),
    ]
    column_labels = {
        "supplier_id": "المورد",
        "external_id": "المعرّف الخارجي",
        "name": "الاسم",
        "category": "الفئة",
        "cost_price": "سعر التكلفة",
        "selling_price": "سعر البيع",
        "manual_price": "سعر يدوي (نهائي)",
        "fixed_profit": "ربح ثابت",
        "stock": "المخزون",
        "is_visible": "ظاهر",
        "show_in_local": "في المحلية",
        "is_blocked": "محظور نهائياً",
        "is_available": "متوفر",
        "last_synced_at": "آخر مزامنة",
    }
    page_size = 50

    def __str__(self):
        return self.name or ""


    column_formatters = {
        "last_synced_at": lambda m, a: fmt_dt_smart(getattr(m, "last_synced_at", None)),
        "show_in_local": _transfer_link,
    }


class SupplierView(ModelView, model=Supplier):
    """External suppliers (StackVault / Pandora / ...)."""
    name = "إدارة الموردين"
    name_plural = "إدارة الموردين"
    icon = "fa-solid fa-truck"

    column_list = [
        Supplier.id,
        Supplier.icon_emoji,
        Supplier.display_name,
        Supplier.name,
        Supplier.api_url,
        Supplier.profit_margin,
        Supplier.currency_diff_percent,
        Supplier.auto_purchase_enabled,
        Supplier.provider_balance,
        Supplier.sync_interval_minutes,
        Supplier.last_sync_at,
        Supplier.last_sync_status,
        Supplier.is_active,
        Supplier.is_hidden,
    ]
    column_searchable_list = [
        Supplier.name,
        Supplier.display_name,
    ]
    column_sortable_list = [
        Supplier.id,
        Supplier.sort_order,
        Supplier.is_active,
        Supplier.last_sync_at,
    ]
    column_default_sort = [("sort_order", False), ("id", False)]
    column_filters = [
        BooleanFilter(Supplier.is_active, title="مفعّل"),
        BooleanFilter(Supplier.is_hidden, title="مخفي (بلا قسم)"),
        AllUniqueStringValuesFilter(Supplier.last_sync_status, title="حالة المزامنة"),
    ]
    column_labels = {
        "icon_emoji": "الأيقونة",
        "display_name": "الاسم المعروض",
        "name": "الاسم الداخلي",
        "api_url": "رابط API",
        "api_key": "مفتاح API",
        "profit_margin": "هامش الربح %",
        "currency_diff_percent": "فارق العملة %",
        "style": "اللون",
        "is_active": "مفعّل",
        "is_hidden": "مخفي (شغال بلا قسم، يظهر منه المنقول للمميزة فقط)",
        "display_name": "الاسم المعروض",
        "icon_emoji": "الأيقونة",
        "sort_order": "الترتيب",
        "sync_enabled": "المزامنة التلقائية",
        "sync_interval_minutes": "فاصل المزامنة (دقيقة)",
        "last_sync_at": "آخر مزامنة",
        "last_sync_status": "حالة المزامنة",
        "last_sync_error": "خطأ المزامنة",
        "last_sync_product_count": "عدد المنتجات",
        "sync_errors_count": "عدد الأخطاء",
        "auto_purchase_enabled": "الشراء التلقائي",
        "auto_purchase_threshold": "حد الشراء التلقائي",
        "provider_balance": "رصيد المورد",
        "last_balance_check": "آخر فحص للرصيد",
        "auto_purchase_error": "خطأ الشراء التلقائي",
        "notes": "ملاحظات",
    }

    page_size = 25

    form_columns = [
        Supplier.name,
        Supplier.display_name,
        Supplier.icon_emoji,
        Supplier.api_url,
        Supplier.api_key,
        Supplier.profit_margin,
        Supplier.currency_diff_percent,
        Supplier.style,
        Supplier.sort_order,
        Supplier.sync_enabled,
        Supplier.sync_interval_minutes,
        Supplier.auto_purchase_enabled,
        Supplier.auto_purchase_threshold,
        Supplier.is_active,
        Supplier.is_hidden,
        Supplier.notes,
    ]

    form_args = {
        "style": {
            "choices": [
                ("success", " أخضر (success)"),
                ("primary", " أزرق (primary)"),
                ("danger", " أحمر (danger)"),
            ],
        },
    }

    form_overrides = {
        "style": SelectField,
    }

    def sync_status_badge(model: Supplier, _attr) -> Markup:
        if not model.last_sync_at:
            return Markup('<span style="color:#999;"> لم يُزامَن</span>')
        colors = {
            "success": "#5cb85c",
            "partial": "#f0ad4e",
            "failed":  "#d9534f",
            "running": "#5bc0de",
        }
        color = colors.get(model.last_sync_status or "", "#666666")
        status = model.last_sync_status or "unknown"
        return Markup(
            f'<span style="background:{color};color:#fff;'
            f'padding:2px 8px;border-radius:4px;font-size:12px;">'
            f'{status}</span>'
        )

    def interval_label(model: Supplier, _attr) -> str:
        mins = int(model.sync_interval_minutes or 0)
        if mins <= 0:
            return "معطّل"
        if mins < 60:
            return f"{mins} دقيقة"
        hours = mins // 60
        if hours < 24:
            return f"{hours} ساعة"
        days = hours // 24
        return f"{days} يوم"

    def auto_purchase_badge(model: Supplier, _attr) -> Markup:
        if model.auto_purchase_enabled:
            return Markup('<span style="background:#5cb85c;color:#fff;padding:2px 8px;border-radius:4px;font-size:12px;"> مفعل</span>')
        return Markup('<span style="background:#999;color:#fff;padding:2px 8px;border-radius:4px;font-size:12px;"> معطّل</span>')

    def balance_badge(model: Supplier, _attr) -> str:
        if model.provider_balance is None:
            return ""
        try:
            return f"{model.provider_balance:.2f}$"
        except Exception:
            return str(model.provider_balance)

    column_formatters = {
        "last_sync_status": lambda m, a: SupplierView.sync_status_badge(m, a),
        "sync_interval_minutes": lambda m, a: SupplierView.interval_label(m, a),
        "auto_purchase_enabled": lambda m, a: SupplierView.auto_purchase_badge(m, a),
        "provider_balance": lambda m, a: SupplierView.balance_badge(m, a),
        "last_sync_at": lambda m, a: fmt_dt_smart(getattr(m, "last_sync_at", None)),
        "last_balance_check": lambda m, a: fmt_dt_smart(getattr(m, "last_balance_check", None)),
    }

    @action(
        name="sync_now",
        label=" مزامنة الآن",
        confirmation_message="هل تريد مزامنة منتجات هذا المورد الآن؟",
        add_in_detail=True,
        add_in_list=True,
    )
    async def sync_now_action(self, request) -> None:
        """Trigger a manual sync for the selected supplier(s)."""
        from starlette.responses import RedirectResponse
        try:
            from bot.misc.services.supplier_sync import sync_supplier
        except Exception as e:
            logger.exception("Cannot import sync service: %s", e)
            return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=303)

        # استخرج IDs من pks
        pks = request.query_params.getlist("pks")
        if not pks:
            # جرب "pk"
            single = request.query_params.get("pk")
            if single:
                pks = [single]

        for pk in pks:
            try:
                sid = int(pk)
            except (ValueError, TypeError):
                continue
            try:
                await sync_supplier(sid, manual=True)
                logger.info("Manual sync triggered for supplier %s", sid)
            except Exception as e:
                logger.exception("Manual sync failed for supplier %s: %s", sid, e)

        return RedirectResponse(request.url_for("admin:list", identity=self.identity), status_code=303)

    def __str__(self):
        return self.display_name or self.name or ""



async def _ensure_local_categories_table(session_maker) -> None:
    """v242: local_categories is created on first use (no migration)."""
    async with session_maker() as _s:
        await _s.execute(text(
            "CREATE TABLE IF NOT EXISTS local_categories "
            "(id SERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
            "icon TEXT NOT NULL DEFAULT '📂', "
            "color TEXT NOT NULL DEFAULT '', "
            "sort_order INTEGER NOT NULL DEFAULT 0, "
            "is_active BOOLEAN NOT NULL DEFAULT TRUE, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
            "updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
        await _s.commit()


class LocalCategoryView(ModelView, model=LocalCategory):
    """v242: folders for the featured subscriptions section."""
    name = "فئات المميزة"
    name_plural = "فئات المميزة"
    icon = "fa-solid fa-folder-open"

    column_list = [
        LocalCategory.id,
        LocalCategory.name,
        LocalCategory.icon,
        LocalCategory.parent,
        LocalCategory.sort_order,
        LocalCategory.is_active,
    ]
    column_searchable_list = [LocalCategory.name]
    column_default_sort = [("sort_order", False), ("id", False)]
    page_size = 25
    column_labels = {
        "name": "اسم الفئة",
        "icon": "الأيقونة (إيموجي)",
        "parent": "الفئة الرئيسية (فارغ = رئيسية)",
        "color": "اللون",
        "sort_order": "الترتيب",
        "is_active": "مفعّلة",
    }
    form_columns = [
        LocalCategory.name,
        LocalCategory.icon,
        LocalCategory.parent,
        LocalCategory.sort_order,
        LocalCategory.is_active,
    ]

    async def scaffold_form(self, *args, **kwargs):
        await _ensure_local_categories_table(self.session_maker)
        Form = await super().scaffold_form(*args, **kwargs)
        async with self.session_maker() as _s:
            _names = [r[0] for r in (await _s.execute(text(
                "SELECT name FROM local_categories "
                "ORDER BY sort_order, name"))).all()]
        _choices = [("", "فئة رئيسية")] + [
            (n, n) for n in _names]

        class _CatForm(Form):
            parent = SelectField(
                "الفئة الرئيسية", choices=_choices,
                validators=[WtfOptional()])

        return _CatForm

    async def on_model_change(self, data: dict, model: Any,
                              is_created: bool, request: Request) -> None:
        data["name"] = (data.get("name") or "").strip()
        if not data["name"]:
            raise ValueError("اسم الفئة مطلوب")
        if data["name"] == "عام":
            raise ValueError("«عام» محجوزة لغير المصنّف، اختر اسماً آخر")
        data["icon"] = (data.get("icon") or "").strip() or "📂"
        # Renaming a folder moves its products with it.
        _old = (getattr(model, "name", "") or "").strip()
        if not is_created and _old and _old != data["name"]:
            async with self.session_maker() as _s:
                await _s.execute(
                    text("UPDATE local_subscriptions SET category = :new "
                         "WHERE category = :old"),
                    {"new": data["name"], "old": _old})
                await _s.commit()


class LocalSubscriptionView(ModelView, model=LocalSubscription):
    name = "الاشتراكات المميزة"
    name_plural = "الاشتراكات المميزة"
    icon = "fa-solid fa-box"

    column_list = [
        LocalSubscription.id,
        LocalSubscription.name,
        LocalSubscription.category,
        "delivery_type_ar",
        "invite_field_type_ar",
        "sellable_qty",
        "codes_available",
        LocalSubscription.codes_per_purchase,
        LocalSubscription.price,
        LocalSubscription.price_yer,
        LocalSubscription.quantity,
        LocalSubscription.style,
        LocalSubscription.is_active,
    ]
    column_searchable_list = [LocalSubscription.name, LocalSubscription.category]
    column_sortable_list = [
        LocalSubscription.id,
        LocalSubscription.name,
        LocalSubscription.price,
        LocalSubscription.quantity,
        LocalSubscription.is_active,
    ]
    column_default_sort = [("id", True)]
    column_filters = [
        AllUniqueStringValuesFilter(LocalSubscription.delivery_type, title="نوع التسليم"),
        AllUniqueStringValuesFilter(LocalSubscription.category, title="الفئة"),
        BooleanFilter(LocalSubscription.is_active, title="مفعّل"),
    ]
    page_size = 25

    column_labels = {
        "delivery_type": "نوع التسليم",
        "delivery_type_ar": "نوع التسليم",
        "invite_field_type": "الحقل المطلوب",
        "invite_field_type_ar": "الحقل المطلوب",
        "codes_per_purchase": "الأكواد لكل شراء",
        "codes_available": "الأكواد المتاحة",
        "sellable_qty": "قابل للبيع",
        "price": "السعر (دولار)",
        "price_yer": "السعر (ريال يمني)",
        "quantity": "الكمية (يدوي)",
        "is_active": "مفعّل",
    }

    form_columns = [
        LocalSubscription.name,
        LocalSubscription.description,
        LocalSubscription.price,
        LocalSubscription.price_yer,
        LocalSubscription.category,
        LocalSubscription.quantity,
        LocalSubscription.style,
        LocalSubscription.delivery_type,
        LocalSubscription.invite_field_type,
        LocalSubscription.codes_per_purchase,
        LocalSubscription.is_active,
    ]

    form_overrides = {
        "delivery_type": SelectField,
        "invite_field_type": SelectField,
        "style": SelectField,
    }

    form_args = {
        "delivery_type": {
            "choices": [
                ("codes", " تلقائي (توزيع أكواد)"),
                ("invite", " دعوة بريد إلكتروني"),
                ("manual", " تسليم يدوي"),
            ],
        },
        "invite_field_type": {
            "choices": [
                ("email", " البريد الإلكتروني"),
                ("phone", " رقم الجوال"),
                ("username", " اسم المستخدم"),
                ("telegram_id", " معرّف تيليجرام"),
                ("text", " نص عام"),
                ("none", " بدون (يدوي كامل)"),
            ],
        },
        "style": {
            "choices": [
                ("success", " أخضر (success)"),
                ("primary", " أزرق (primary)"),
                ("danger", " أحمر (danger)"),
            ],
        },
    }

    def delivery_type_label(model: LocalSubscription, _attr) -> str:
        labels = {
            "codes": " تلقائي",
            "invite": " دعوة",
            "manual": " يدوي",
        }
        return labels.get(model.delivery_type or "codes", model.delivery_type or "")

    def codes_available_label(model: LocalSubscription, _attr) -> str:
        return str(model.free_codes_count)

    def sellable_qty_label(model: LocalSubscription, _attr) -> str:
        return str(model.sellable_quantity)

    def invite_field_type_label(model: LocalSubscription, _attr) -> str:
        labels = {
            "email": " بريد",
            "phone": " جوال",
            "username": " مستخدم",
            "telegram_id": " ID",
            "text": " نص",
            "none": " بدون",
        }
        return labels.get(model.invite_field_type or "email", model.invite_field_type or "")

    column_formatters = {
        "delivery_type_ar": lambda m, a: LocalSubscriptionView.delivery_type_label(m, a),
        "invite_field_type_ar": lambda m, a: LocalSubscriptionView.invite_field_type_label(m, a),
        "codes_available": lambda m, a: LocalSubscriptionView.codes_available_label(m, a),
        "sellable_qty": lambda m, a: LocalSubscriptionView.sellable_qty_label(m, a),
    }

    def list_query(self, request):
        return super().list_query(request).options(selectinload(LocalSubscription.codes))

    def __str__(self):
        return self.name or ""

    async def scaffold_form(self, *args, **kwargs):
        """v242: category becomes a dropdown of managed folders."""
        await _ensure_local_categories_table(self.session_maker)
        Form = await super().scaffold_form(*args, **kwargs)
        async with self.session_maker() as _s:
            _cats = (await _s.execute(
                sa_select(LocalCategory.name)
                .order_by(LocalCategory.sort_order, LocalCategory.id)
            )).scalars().all()
        _choices = [("عام", "عام (بدون فئة)")] + [(c, c) for c in _cats]

        class _LocalSubForm(Form):
            category = SelectField(
                "الفئة", choices=_choices, validators=[WtfOptional()],
                description="أنشئ الفئات من صفحة «فئات المميزة».",
            )

        return _LocalSubForm

    async def on_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        try:
            await super().on_model_change(data, model, is_created, request)
        except Exception:
            pass
        try:
            from decimal import Decimal as _YDec, ROUND_HALF_UP as _YHU, ROUND_CEILING as _YCE
            _yrate = _YDec("535")
            try:
                from bot.database.main import Database as _YDB
                from bot.database.models.main import CurrencyRates as _YCR
                async with _YDB().session() as _ysess:
                    _yrow = await _ysess.get(_YCR, 1)
                    if _yrow is not None and _yrow.usd_to_yer:
                        _yrate = _YDec(str(_yrow.usd_to_yer))
            except Exception:
                pass
            _nprice_raw = data.get("price")
            _nyer_raw = data.get("price_yer")
            _nprice = None if _nprice_raw in (None, "") else _nprice_raw
            _nyer = None if _nyer_raw in (None, "") else _nyer_raw
            _old_price = None
            _old_yer = None
            if not is_created:
                try:
                    _mid0 = int(getattr(model, "id", 0) or 0)
                    if _mid0 > 0:
                        from bot.database.main import Database as _YDB2
                        from bot.database.models.main import LocalSubscription as _YSUB
                        from sqlalchemy import select as _ysel
                        async with _YDB2().session() as _ysess2:
                            _yres = await _ysess2.execute(_ysel(_YSUB).where(_YSUB.id == _mid0))
                            _yrec = _yres.scalar_one_or_none()
                            if _yrec is not None:
                                _old_price = _yrec.price
                                _old_yer = getattr(_yrec, "price_yer", None)
                except Exception:
                    pass
            if is_created:
                _yer_changed = _nyer is not None
                _price_changed = _nprice is not None
            else:
                _yer_changed = _nyer is not None and _nyer != _old_yer
                _price_changed = _nprice is not None and _old_price is not None and _YDec(str(_nprice)) != _YDec(str(_old_price))
            if _yer_changed:
                data["price"] = (_YDec(str(_nyer)) / _yrate).quantize(_YDec("0.01"), rounding=_YCE)
            elif _price_changed:
                data["price_yer"] = int((_YDec(str(_nprice)) * _yrate).quantize(_YDec("1"), rounding=_YCE))
        except Exception:
            pass
        if is_created:
            return
        try:
            _mid = int(getattr(model, "id", 0) or 0)
            if _mid <= 0:
                return
            from bot.database.main import Database as _ODB
            from bot.database.models.main import LocalSubscription as _OSUB
            from sqlalchemy import select as _osel
            from sqlalchemy.orm import selectinload as _oload
            async with _ODB().session() as _osess:
                _ores = await _osess.execute(_osel(_OSUB).options(_oload(_OSUB.codes)).where(_OSUB.id == _mid))
                _old = _ores.scalar_one_or_none()
                if _old is not None:
                    _LOCAL_OLD_STATE[_mid] = (_old.price, int(_old.sellable_quantity or 0), bool(_old.is_active))
        except Exception:
            pass

    async def after_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        await super().after_model_change(data, model, is_created, request)
        try:
            _lid = int(getattr(model, "id", 0) or 0)
            if _lid <= 0:
                return
            from bot.database.main import Database as _NDB
            from bot.database.models.main import LocalSubscription as _NSUB
            from sqlalchemy import select as _nsel
            from sqlalchemy.orm import selectinload as _nload
            async with _NDB().session() as _nsess:
                _nres = await _nsess.execute(_nsel(_NSUB).options(_nload(_NSUB.codes)).where(_NSUB.id == _lid))
                _fresh = _nres.scalar_one_or_none()
                if _fresh is None:
                    _LOCAL_OLD_STATE.pop(_lid, None)
                    return
                _fname = _fresh.name or ""
                _fprice = _fresh.price
                _fyer = getattr(_fresh, "price_yer", None)
                _fstock = int(_fresh.sellable_quantity or 0)
                _factive = bool(_fresh.is_active)
            if not _factive:
                _LOCAL_OLD_STATE.pop(_lid, None)
                return
            if is_created:
                if _fstock <= 0:
                    return
                _kind = "new"
                _old_price = None
            else:
                _old = _LOCAL_OLD_STATE.pop(_lid, None)
                if _old is None:
                    _kind = "update"
                    _old_price = None
                else:
                    _old_price, _old_stock, _old_active = _old
                    if _fstock <= 0 and _old_stock > 0:
                        _kind = "out"
                    elif _fstock > 0 and _old_stock <= 0:
                        _kind = "back"
                    elif _fprice != _old_price:
                        _kind = "price"
                    elif 0 < _fstock <= 5 and _old_stock > 5:
                        _kind = "low_stock"
                    elif _fstock > _old_stock:
                        _kind = "qty_up"
                    elif _fstock < _old_stock:
                        _kind = "qty_down"
                    else:
                        return
            from bot.misc.services.updates_channel import format_local_update as _lfmt, local_updates_keyboard as _lkb, send_update as _lsend
            _ev = {"kind": _kind, "name": _fname, "price_new": _fprice, "price_yer": _fyer, "price_old": _old_price, "stock_new": _fstock}
            _text = await _lfmt(_ev)
            _markup = _lkb(_lid)
            if _notifier_bot is not None:
                safe_create_task(_lsend(_notifier_bot, _text, reply_markup=_markup, notify={**_ev, "local_id": _lid}))
            else:
                async def _send_with_temp_bot():
                    try:
                        from aiogram import Bot as _LBot
                        from bot.misc.env import EnvKeys as _LEnv
                        _tmp = _LBot(token=_LEnv.TOKEN)
                        try:
                            await _lsend(_tmp, _text, reply_markup=_markup, notify={**_ev, "local_id": _lid})
                        finally:
                            await _tmp.session.close()
                    except Exception:
                        pass
                safe_create_task(_send_with_temp_bot())
        except Exception:
            pass
class LocalSubscriptionOrderAdmin(ModelView, model=LocalSubscriptionOrder):
    """Admin view for local subscription purchase orders."""
    name = "طلبات الاشتراكات"
    name_plural = "طلبات الاشتراكات المحلية"
    icon = "fa-solid fa-receipt"

    column_list = [
        LocalSubscriptionOrder.id,
        LocalSubscriptionOrder.user_id,
        "subscription_name",
        LocalSubscriptionOrder.quantity,
        LocalSubscriptionOrder.total_price,
        LocalSubscriptionOrder.payment_type,
        LocalSubscriptionOrder.customer_data,
        LocalSubscriptionOrder.status,
        LocalSubscriptionOrder.created_at,
        LocalSubscriptionOrder.decided_at,
    ]
    column_searchable_list = [
        LocalSubscriptionOrder.user_id,
        LocalSubscriptionOrder.payment_reference,
    ]
    column_sortable_list = [
        LocalSubscriptionOrder.id,
        LocalSubscriptionOrder.status,
        LocalSubscriptionOrder.created_at,
        LocalSubscriptionOrder.decided_at,
    ]
    column_default_sort = [("created_at", True)]
    column_filters = [
        AllUniqueStringValuesFilter(LocalSubscriptionOrder.status, title="الحالة"),
        AllUniqueStringValuesFilter(LocalSubscriptionOrder.payment_type, title="طريقة الدفع"),
    ]
    page_size = 25

    column_labels = {
        "subscription_name": "الاشتراك",
        "payment_type": "طريقة الدفع",
        "customer_data": "بيانات العميل",
        "status": "الحالة",
        "total_price": "الإجمالي",
    }

    def status_badge(model: LocalSubscriptionOrder, _attr) -> Markup:
        colors = {
            "pending":   "#f0ad4e",
            "approved":  "#5bc0de",
            "rejected":  "#d9534f",
            "completed": "#5cb85c",
            "cancelled": "#999999",
        }
        color = colors.get(model.status, "#666666")
        return Markup(
            f'<span style="background:{color};color:#fff;'
            f'padding:2px 8px;border-radius:4px;font-size:12px;">'
            f'{model.status}</span>'
        )

    def subscription_name_label(model: LocalSubscriptionOrder, _attr) -> str:
        sub = getattr(model, "subscription", None)
        if sub is not None:
            return str(sub.name or f"#{model.subscription_id}")
        return f"#{model.subscription_id}"

    def list_query(self, request):
        return super().list_query(request).options(joinedload(LocalSubscriptionOrder.subscription))

    column_formatters = {
        "status": lambda m, a: LocalSubscriptionOrderAdmin.status_badge(m, a),
        "subscription_name": lambda m, a: LocalSubscriptionOrderAdmin.subscription_name_label(m, a),
        "created_at": lambda m, a: fmt_dt_smart(getattr(m, "created_at", None)),
        "decided_at": lambda m, a: fmt_dt_smart(getattr(m, "decided_at", None)),
    }

    def __str__(self):
        return f"Order#{self.id}"


class LocalSubscriptionCodeAdmin(ModelView, model=LocalSubscriptionCode):
    """Admin view for redeemable codes/keys. Filter by subscription for clarity."""
    name = "أكواد الاشتراكات"
    name_plural = "أكواد الاشتراكات المحلية"
    icon = "fa-solid fa-key"

    can_delete = True
    can_create = True
    can_edit = True

    column_list = [
        LocalSubscriptionCode.id,
        "subscription_name",
        LocalSubscriptionCode.content,
        "used_badge_col",
        "used_by_username",
        LocalSubscriptionCode.order_id,
        LocalSubscriptionCode.used_at,
        LocalSubscriptionCode.created_at,
    ]
    column_searchable_list = [
        LocalSubscriptionCode.content,
        LocalSubscriptionCode.used_by,
    ]
    column_sortable_list = [
        LocalSubscriptionCode.id,
        LocalSubscriptionCode.is_used,
        LocalSubscriptionCode.created_at,
    ]
    column_default_sort = [("created_at", True)]
    column_filters = [
        ForeignKeyFilter(LocalSubscriptionCode.subscription_id, LocalSubscription.name, title="الاشتراك"),
        BooleanFilter(LocalSubscriptionCode.is_used, title="مُستخدَم"),
    ]
    page_size = 50

    column_labels = {
        "subscription_name": "الاشتراك",
        "subscription": "الاشتراك",
        "content": "الكود / المحتوى",
        "used_badge_col": "الحالة",
        "used_by_username": "استخدمه",
        "order_id": "الطلب",
        "used_at": "تاريخ الاستخدام",
        "created_at": "تاريخ الإضافة",
    }

    form_columns = [
        LocalSubscriptionCode.subscription_id,
        LocalSubscriptionCode.content,
        LocalSubscriptionCode.is_used,
        LocalSubscriptionCode.used_by,
        LocalSubscriptionCode.order_id,
    ]

    async def scaffold_form(self, *args, **kwargs):
        Form = await super().scaffold_form(*args, **kwargs)

        async with self.session_maker() as s:
            subs = (await s.execute(
                sa_select(LocalSubscription.id, LocalSubscription.name).order_by(LocalSubscription.name)
            )).all()

        choices = [("", "- اختر الاشتراك -")] + [
            (str(sid), name or f"#{sid}") for sid, name in subs
        ]

        def _coerce(v):
            return int(v) if v not in (None, "", "None") else None

        class CodeFormWithSubscription(Form):
            subscription_id = SelectField(
                "الاشتراك", choices=choices, coerce=_coerce,
                validators=[WtfOptional()],
            )

        return CodeFormWithSubscription

    async def on_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        sid = data.get("subscription_id")
        if sid in (None, "", "None"):
            raise ValueError("اختر الاشتراك أولاً، هذا الحقل إلزامي.")
        try:
            data["subscription_id"] = int(sid)
        except (TypeError, ValueError):
            raise ValueError("معرّف الاشتراك غير صالح.")

    def subscription_name_label(model: LocalSubscriptionCode, _attr) -> str:
        sub = getattr(model, "subscription", None)
        if sub is not None:
            return str(sub.name or f"#{model.subscription_id}")
        return f"#{model.subscription_id}"

    def used_badge(model: LocalSubscriptionCode, _attr) -> Markup:
        if model.is_used:
            return Markup('<span style="background:#d9534f;color:#fff;padding:2px 8px;border-radius:4px;font-size:12px;"> مستخدم</span>')
        return Markup('<span style="background:#5cb85c;color:#fff;padding:2px 8px;border-radius:4px;font-size:12px;"> متاح</span>')

    def used_by_username_label(model: LocalSubscriptionCode, _attr) -> str:
        if not model.used_by:
            return ""
        return f"@{model.used_by}"

    def list_query(self, request):
        return super().list_query(request).options(joinedload(LocalSubscriptionCode.subscription))

    column_formatters = {
        "subscription_name": lambda m, a: LocalSubscriptionCodeAdmin.subscription_name_label(m, a),
        "used_badge_col": lambda m, a: LocalSubscriptionCodeAdmin.used_badge(m, a),
        "used_by_username": lambda m, a: LocalSubscriptionCodeAdmin.used_by_username_label(m, a),
    }



class BotButtonView(ModelView, model=BotButton):
    column_list = [BotButton.id, BotButton.menu_name, BotButton.button_text, BotButton.button_text_en, BotButton.callback_data, BotButton.url, BotButton.style, BotButton.sort_order, BotButton.is_active]
    column_searchable_list = [BotButton.button_text, BotButton.menu_name, BotButton.callback_data]
    column_sortable_list = [BotButton.id, BotButton.menu_name, BotButton.sort_order, BotButton.is_active]
    column_labels = {"button_text_en": "Button Text (English)"}
    name = "أزرار البوت"
    name_plural = "إدارة أزرار البوت"
    icon = "fa-solid fa-gamepad"

    async def after_model_change(self, data: dict, model: Any, is_created: bool, request: Request) -> None:
        await super().after_model_change(data, model, is_created, request)
        try:
            from bot.keyboards.dynamic import invalidate_button_cache
            invalidate_button_cache()
        except Exception:
            pass

    async def after_model_delete(self, model: Any, request: Request) -> None:
        await super().after_model_delete(model, request)
        try:
            from bot.keyboards.dynamic import invalidate_button_cache
            invalidate_button_cache()
        except Exception:
            pass


class PaymentAccountView(ModelView, model=PaymentAccount):
    # One row per account, each part its own field (label with flag,
    # number, holder name) instead of one colon-separated text blob.
    # Display data only; purchase/receipt/TxID logic never reads this.
    column_list = [PaymentAccount.id, PaymentAccount.method,
                   PaymentAccount.label, PaymentAccount.number,
                   PaymentAccount.holder_name, PaymentAccount.sort_order,
                   PaymentAccount.is_active]
    column_searchable_list = [PaymentAccount.label, PaymentAccount.number]
    column_sortable_list = [PaymentAccount.sort_order, PaymentAccount.id]
    form_columns = [PaymentAccount.method, PaymentAccount.label,
                    PaymentAccount.number, PaymentAccount.holder_name,
                    PaymentAccount.sort_order, PaymentAccount.is_active]
    column_labels = {
        "id": "الرقم", "method": "طريقة الدفع",
        "label": "التسمية (مع علم الدولة)",
        "number": "رقم الحساب",
        "holder_name": "اسم صاحب الحساب",
        "sort_order": "الترتيب (الأصغر أولاً)",
        "is_active": "نشط",
    }
    name = "حساب دفع"
    name_plural = "حسابات طرق الدفع"
    icon = "fa-solid fa-address-card"


class PaymentMethodView(ModelView, model=PaymentMethod):
    column_list = [PaymentMethod.id, PaymentMethod.name, PaymentMethod.style, PaymentMethod.account_info, PaymentMethod.is_active]
    column_searchable_list = [PaymentMethod.name]
    name = "طرق الدفع"
    name_plural = "إدارة طرق الدفع"
    icon = "fa-solid fa-money-bill-transfer"


# ============================================================
#  v243: نقل المنتجات والفئات بين الموردين + قائمة الحظر الدائمة
#  Generic for any supplier: bulk category transfer, single
#  product transfer/return, permanent blocklist enforcement.
# ============================================================

async def _v243_transfer_rows(session, supplier_id, source_category,
                              product_ids):
    """Candidate rows for a transfer/return action."""
    params = {"sid": int(supplier_id)}
    where = ["supplier_id = :sid"]
    if product_ids:
        marks = []
        for j, pid in enumerate(product_ids[:2000]):
            params[f"p{j}"] = int(pid)
            marks.append(f":p{j}")
        where.append(f"id IN ({', '.join(marks)})")
    elif source_category:
        # Match the stored category or the preserved supplier
        # category (moved products keep the featured name stored).
        where.append(
            "(category = :cat OR raw_data->>'supplier_category' = :cat)")
        params["cat"] = source_category
    rows = (await session.execute(text(
        "SELECT id, name, category, external_id, raw_data, "
        "show_in_local, is_blocked FROM supplier_products WHERE "
        + " AND ".join(where) + " ORDER BY id"), params)).all()
    return rows


async def _v243_apply_transfer(session, supplier_id, rows, featured,
                               action):
    """Transfer rows to featured / return them. Returns counts dict.

    Blocked products are never transferred (permanent ban) and are
    forced hidden; returning a product of a hidden supplier hides
    it again and restores its supplier category.
    """
    from bot.misc.services.blocklist import is_blocked, load_blocked_terms
    terms = await load_blocked_terms(session)
    sup_row = (await session.execute(text(
        "SELECT is_hidden FROM suppliers WHERE id = :sid"),
        {"sid": int(supplier_id)})).first()
    supplier_hidden = bool(sup_row and sup_row[0])
    done = blocked = skipped = 0
    for r in rows:
        pid, name, category, external_id, raw, in_local, is_blk = r
        raw = raw if isinstance(raw, dict) else {}
        if is_blk or is_blocked(name, category, external_id, raw,
                                terms=terms):
            await session.execute(text(
                "UPDATE supplier_products SET is_visible = FALSE, "
                "show_in_local = FALSE, is_blocked = TRUE "
                "WHERE id = :pid"), {"pid": int(pid)})
            blocked += 1
            continue
        if action == "transfer":
            if in_local and category == featured:
                skipped += 1
                continue
            supplier_category = (
                raw.get("supplier_category")
                or (category if not in_local else None))
            await session.execute(text(
                "UPDATE supplier_products SET show_in_local = TRUE, "
                "is_visible = TRUE, category = :feat, "
                "raw_data = COALESCE(raw_data, '{}'::jsonb) || "
                "jsonb_build_object('supplier_category', "
                "CAST(:scat AS TEXT), 'featured_category', "
                "CAST(:feat2 AS TEXT)) WHERE id = :pid"),
                {"feat": featured, "feat2": featured,
                 "scat": supplier_category,
                 "pid": int(pid)})
            done += 1
        else:  # return
            if not in_local:
                skipped += 1
                continue
            restore = raw.get("supplier_category") or category
            await session.execute(text(
                "UPDATE supplier_products SET show_in_local = FALSE, "
                "is_visible = :vis, category = :cat WHERE id = :pid"),
                {"vis": not supplier_hidden, "cat": restore,
                 "pid": int(pid)})
            done += 1
    return {"done": done, "blocked": blocked, "skipped": skipped}


async def supplier_transfer_page(request: Request):
    """نقل فئة كاملة أو منتجات محددة من أي مورد للمميزة وإرجاعها."""
    if not request.session.get("authenticated"):
        return RedirectResponse(url="/admin/login", status_code=303)
    from bot.misc.services.blocklist import (
        ensure_v243_schema, sweep_blocked_products)
    success = error = None
    form_supplier = form_category = form_featured = ""
    if request.method == "POST":
        try:
            form = await request.form()
            supplier_id = int(str(form.get("supplier_id") or "0"))
            source_category = str(form.get("source_category") or "").strip()
            featured = str(form.get("featured_category") or "عام").strip() or "عام"
            target_supplier = int(form.get("target_supplier") or 0)
            whole_category = bool(form.get("whole_category"))
            action = str(form.get("action") or "transfer")
            ids_raw = (str(form.get("single_product") or "")
                       or str(form.get("product_ids") or ""))
            product_ids = [int(x) for x in
                           __import__("re").findall(r"\d+", ids_raw)]
            form_supplier, form_category, form_featured = (
                str(supplier_id), source_category, featured)
            if supplier_id <= 0 or (action != "transfer_all"
                                    and not source_category
                                    and not product_ids):
                error = "اختر المورد وفئة المصدر، أو اكتب أرقام المنتجات."
            elif action == "transfer_all":
                # v263 (owner): move ALL supplier categories under
                # one featured parent, each keeping its own name
                # as a subcategory. No manual per-category work.
                async with Database().session() as session:
                    await ensure_v243_schema(session)
                    await _ensure_local_categories_table(
                        Database().session)
                    await session.execute(text(
                        "ALTER TABLE local_categories ADD COLUMN "
                        "IF NOT EXISTS parent TEXT NOT NULL "
                        "DEFAULT ''"))
                    cats = [str(r[0]) for r in (await session.execute(
                        text(
                            "SELECT DISTINCT COALESCE(NULLIF("
                            "raw_data->>'supplier_category',''),"
                            " category) AS cat FROM supplier_products "
                            "WHERE supplier_id = :sid "
                            "AND NOT is_blocked",
                            ), {"sid": supplier_id})).all() if r[0]]
                    total = {"done": 0, "blocked": 0, "skipped": 0}
                    for cat in cats:
                        await session.execute(text(
                            "INSERT INTO local_categories "
                            "(name, icon, parent) VALUES "
                            "(:n, '📁', :p) ON CONFLICT (name) "
                            "DO UPDATE SET parent = :p, "
                            "is_active = TRUE"),
                            {"n": cat, "p": featured})
                        rows = await _v243_transfer_rows(
                            session, supplier_id, cat, [])
                        counts = await _v243_apply_transfer(
                            session, supplier_id, rows, cat,
                            "transfer")
                        for k in total:
                            total[k] += counts[k]
                    await session.commit()
                success = (f"نُقلت كل الفئات ({len(cats)} فئة) تحت "
                           f"«{featured}»: {total['done']} منتجاً. "
                           f"محظور: {total['blocked']}. "
                           f"تخطي: {total['skipped']}.")
            else:
                async with Database().session() as session:
                    await ensure_v243_schema(session)
                    await _ensure_local_categories_table(
                        Database().session)
                    rows = await _v243_transfer_rows(
                        session, supplier_id, source_category, product_ids)
                    if target_supplier and action == "transfer":
                        await session.execute(text(
                            "UPDATE supplier_products "
                            "SET supplier_id = :t WHERE id = ANY(:ids)"),
                            {"t": target_supplier,
                             "ids": [int(r[0]) for r in rows]})
                    counts = await _v243_apply_transfer(
                        session, supplier_id, rows, featured, action)
                    if whole_category and source_category:
                        await session.execute(text(
                            "INSERT INTO local_categories "
                            "(name, icon, parent) VALUES "
                            "(:n, '📁', :p) ON CONFLICT (name) "
                            "DO UPDATE SET parent = :p, "
                            "is_active = TRUE"),
                            {"n": source_category, "p": featured})
                    await session.commit()
                verb = "نُقل للمميزة" if action == "transfer" else "أُرجع"
                success = (f"{verb}: {counts['done']} منتجاً. "
                           f"محظور نهائياً ولم يُنقل: {counts['blocked']}. "
                           f"تخطي (منقول أصلاً/غير منقول): {counts['skipped']}.")
        except Exception:
            logger.exception("supplier transfer failed")
            error = "تعذر تنفيذ النقل، راجع الاختيارات وحاول ثانية."
    suppliers, categories, featured_cats = [], {}, ["عام"]
    try:
        async with Database().session() as session:
            await ensure_v243_schema(session)
            await sweep_blocked_products(session)
            await session.commit()
            suppliers = [(int(r[0]), (r[2] or r[1] or ""), bool(r[3]))
                         for r in (await session.execute(text(
                             "SELECT id, name, display_name, is_hidden "
                             "FROM suppliers ORDER BY sort_order, id"))).all()]
            for r in (await session.execute(text(
                    "SELECT supplier_id, "
                    "COALESCE(NULLIF(raw_data->>'supplier_category',''),"
                    " category) AS cat, count(*) "
                    "FROM supplier_products "
                    "WHERE NOT is_blocked "
                    "GROUP BY supplier_id, cat "
                    "ORDER BY supplier_id, count(*) DESC"))).all():
                if r[1]:
                    categories.setdefault(int(r[0]), []).append(
                        (str(r[1]), int(r[2])))
            try:
                await _ensure_local_categories_table(Database().session)
                featured_cats += [str(r[0]) for r in (await session.execute(
                    text("SELECT name FROM local_categories "
                         "WHERE is_active ORDER BY sort_order, id"))).all()]
            except Exception:
                pass
    except Exception:
        logger.exception("supplier transfer load failed")
        error = error or "تعذر تحميل البيانات."
    sup_opts = "".join(
        f'<option value="{sid}"{" selected" if str(sid) == form_supplier else ""}>'
        f'{escape(name)}{" (مخفي)" if hidden else ""} — مورد {sid}</option>'
        for sid, name, hidden in suppliers)
    cat_opts = ['<option value="">— اختر فئة المصدر —</option>']
    for sid, _name, _hidden in suppliers:
        for cat, cnt in categories.get(sid, []):
            cat_opts.append(
                f'<option value="{escape(cat)}" data-supplier="{sid}">'
                f'مورد {sid}: {escape(cat)} ({cnt})</option>')
    feat_opts = "".join(
        f'<option value="{escape(c)}"{" selected" if c == form_featured else ""}>'
        f'{escape(c)}</option>' for c in featured_cats)
    parts = [
        '<!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>نقل المنتجات والفئات بين الموردين</title></head>'
        '<body style="font-family:sans-serif;margin:16px;line-height:1.8;'
        'max-width:640px">'
        '<h2>⭐ نقل المنتجات والفئات بين الموردين</h2>'
        '<p>انقل فئة كاملة من أي مورد (مخفي أو ظاهر) إلى فئة من '
        'فئات المميزة، أو اكتب أرقام منتجات محددة. المحظور نهائياً '
        'لا يُنقل أبداً. الإرجاع يعيد المنتج لمورده ويخفيه إن كان '
        'المورد مخفياً.</p>'
        '<p><a href="/admin">رجوع للوحة التحكم</a></p>',
    ]
    if success:
        parts.append(f'<p style="color:#1a7f37"><b>{escape(success)}</b></p>')
    if error:
        parts.append(f'<p style="color:#b42318"><b>{escape(error)}</b></p>')
    parts.append(
        '<form method="post">'
        '<label>المورد الذي سيتم النقل منه<br><select name="supplier_id" id="supSel" '
        'required style="width:100%;min-height:44px;font-size:16px">'
        + sup_opts + '</select></label><br>'
        '<label>فئة المصدر عند المورد<br>'
        '<select name="source_category" id="catSel" '
        'style="width:100%;min-height:44px;font-size:16px">'
        + "".join(cat_opts) + '</select></label><br>'
        '<label>أو أرقام منتجات محددة (تفصلها مسافة أو فاصلة، '
        'وتتقدّم على الفئة)<br>'
        '<textarea name="product_ids" rows="2" '
        'style="width:100%;font-size:16px"></textarea></label><br>'
        '<label>اشتراك معين داخل الفئة<br>'
        '<select name="single_product" id="prodSel" '
        'style="width:100%;min-height:44px;font-size:16px">'
        '<option value="">— كل اشتراكات الفئة —</option>'
        '</select></label><br>'
        '<label>الفئة المقصودة عند المورد الثاني<br>'
        '<select name="featured_category" '
        'style="width:100%;min-height:44px;font-size:16px">'
        + feat_opts + '</select></label><br>'
        '<label>المورد الذي سيتم النقل إليه<br>'
        '<select name="target_supplier" '
        'style="width:100%;min-height:44px;font-size:16px">'
        '<option value="">— بلا نقل لمورد —</option>'
        + sup_opts + '</select></label><br>'
        '<label><input type="checkbox" name="whole_category" '
        'value="1" checked> نقل الفئة كاملة '
        '(بدونها: اشتراكاتها فقط)</label><br>'
        '<button type="submit" name="action" value="transfer" '
        'style="min-height:48px;padding:10px 18px;font-size:16px;'
        'border-radius:10px;margin:4px">⭐ نقل</button>'
        '<button type="submit" name="action" value="transfer_all" '
        'style="min-height:48px;padding:10px 18px;font-size:16px;'
        'border-radius:10px;margin:4px">📂 نقل كل الفئات تحت '
        'فئة المميزة المختارة</button>'
        '<button type="submit" name="action" value="return" '
        'style="min-height:48px;padding:10px 18px;font-size:16px;'
        'border-radius:10px;margin:4px">↩️ إرجاع لمكانه الطبيعي</button>'
        '</form>'
        '<script>(function(){var s=document.getElementById("supSel"),'
        'c=document.getElementById("catSel");function f(){'
        'var v=s.value;for(var i=0;i<c.options.length;i++){'
        'var o=c.options[i],d=o.getAttribute("data-supplier");'
        'o.hidden=!!(d&&d!==v);o.disabled=!!(d&&d!==v);}'
        'if(c.selectedOptions[0]&&c.selectedOptions[0].disabled)'
        'c.value="";}s.addEventListener("change",f);f();})();'
        '</script></body></html>')
    return HTMLResponse("".join(parts))


async def supplier_product_toggle_page(request: Request):
    """Single-product نقل/إرجاع (the link in منتجات الموردين)."""
    if not request.session.get("authenticated"):
        return RedirectResponse(url="/admin/login", status_code=303)
    from bot.misc.services.blocklist import ensure_v243_schema
    try:
        product_id = int(request.path_params["product_id"])
    except (KeyError, TypeError, ValueError):
        return RedirectResponse(url="/admin/supplier-product/list",
                                status_code=303)
    try:
        async with Database().session() as session:
            await ensure_v243_schema(session)
            row = (await session.execute(text(
                "SELECT supplier_id, show_in_local "
                "FROM supplier_products WHERE id = :pid"),
                {"pid": product_id})).first()
            if row is not None:
                rows = await _v243_transfer_rows(
                    session, int(row[0]), "", [product_id])
                await _v243_apply_transfer(
                    session, int(row[0]), rows, "عام",
                    "return" if row[1] else "transfer")
                await session.commit()
    except Exception:
        logger.exception("supplier product toggle failed")
    return RedirectResponse(url="/admin/supplier-product/list",
                            status_code=303)


class SupplierTransferView(BaseView):
    name = "نقل بين الموردين"
    icon = "fa-solid fa-star"

    @expose("/supplier-transfer", methods=["GET", "POST"])
    async def supplier_transfer(self, request: Request):
        return await supplier_transfer_page(request)

    @expose("/supplier-product-toggle/{product_id:int}", methods=["GET"])
    async def supplier_product_toggle(self, request: Request):
        return await supplier_product_toggle_page(request)


class BlockedTermView(ModelView, model=BlockedTerm):
    """قائمة الحظر الدائمة: لا تظهر من أي مورد أبداً."""
    name = "قائمة الحظر الدائمة"
    name_plural = "قائمة الحظر الدائمة"
    icon = "fa-solid fa-ban"
    column_list = [BlockedTerm.id, BlockedTerm.term, BlockedTerm.is_active]
    column_searchable_list = [BlockedTerm.term]
    column_labels = {"term": "المصطلح المحظور", "is_active": "مفعّل"}
    form_columns = [BlockedTerm.term, BlockedTerm.is_active]
    page_size = 25

    async def scaffold_form(self, *args, **kwargs):
        from bot.misc.services.blocklist import ensure_v243_schema
        await ensure_v243_schema()
        return await super().scaffold_form(*args, **kwargs)

    async def after_model_change(self, data, model, is_created, request):
        # New/changed term applies store-wide immediately.
        try:
            from bot.misc.services.blocklist import (
                ensure_v243_schema, sweep_blocked_products)
            async with Database().session() as session:
                await ensure_v243_schema(session)
                await sweep_blocked_products(session)
                await session.commit()
        except Exception:
            logger.exception("blocked-term sweep failed")



def create_admin_app(bot: Any = None) -> Starlette:
    """Build the admin panel app."""
    set_notifier_bot(bot)

    from bot.web.export import export_routes
    from bot.web.shop import set_shop_bot, shop_routes
    set_shop_bot(bot)

    async def root_redirect(request: Request) -> RedirectResponse:
        return RedirectResponse(url="/admin")

    routes = [
        Route("/", root_redirect),
        Route("/health", health_check),
        Route("/metrics", metrics_json),
        Route("/metrics/prometheus", prometheus_metrics),
    ] + export_routes + shop_routes

    app = Starlette(routes=routes)
    app.add_middleware(
        SessionMiddleware,
        secret_key=EnvKeys.SECRET_KEY,
        max_age=1800,
        https_only=EnvKeys.session_cookie_secure(),
        same_site="strict",
    )

    auth_backend = AdminAuth(secret_key=EnvKeys.SECRET_KEY)
    admin = Admin(
        app,
        engine=Database().engine,
        authentication_backend=auth_backend,
        title="لوحة إدارة منصة اليمن الإلكترونية",
        # Override the (blank) SQLAdmin index page with our help/cheat-sheet.
        templates_dir=os.path.join(os.path.dirname(__file__), "templates"),
    )

    admin.add_view(UserAdmin)
    admin.add_view(RoleAdmin)
    admin.add_view(BoughtGoodsAdmin)
    admin.add_view(OperationsAdmin)
    admin.add_view(PaymentsAdmin)
    admin.add_view(ReferralEarningsAdmin)
    admin.add_view(ReferralSettingsAdmin)
    admin.add_view(ReferralProductRewardAdmin)
    admin.add_view(ReferralRewardAdmin)
    admin.add_view(CurrencySettingsAdmin)
    admin.add_view(UserActivityAdmin)
    admin.add_view(AuditLogAdmin)
    admin.add_view(PromoCodeAdmin)
    admin.add_view(SupplierView)
    admin.add_view(UpdatesControlView)
    admin.add_view(MaintenanceControlView)
    admin.add_view(SupplierProductAdmin)
    admin.add_view(SupplierTransferView)
    admin.add_view(BlockedTermView)
    admin.add_view(SupplierProductsBrowserView)
    admin.add_view(SupplierPricingRuleAdmin)
    admin.add_view(BotRuleAdmin)
    admin.add_view(SupplierCategoryMarkupAdmin)
    admin.add_view(SupplierPriceOverrideAdmin)
    admin.add_view(SupplierOrderAdmin)
    admin.add_view(SupplierSyncLogAdmin)
    admin.add_view(LocalCategoryView)
    admin.add_view(LocalSubscriptionView)
    admin.add_view(LocalSubscriptionCodeAdmin)
    admin.add_view(LocalSubscriptionOrderAdmin)
    admin.add_view(BotButtonView)
    admin.add_view(PaymentMethodView)
    admin.add_view(PaymentAccountView)

    # SubWorld panel DISABLED 2026-11-28 (merge into the Yemen bot). Uncomment the block below to re-enable.
#     # SubWorld panel (separate database, same login): served at /subworld
#     # through a small ASGI dispatcher, NOT app.mount(). A plain mount makes
#     # SQLAdmin's url_for("admin:...") resolve to the Yemen panel: both
#     # panels register a route named "admin" and Starlette picks the first
#     # one, so every SubWorld link (login, logout, logo) lands on Yemen.
#     # The dispatcher calls the SubWorld app directly, so its own router
#     # owns the "admin" name and all its links stay inside /subworld.
#     # Only root_path is extended; path/raw_path are left untouched,
#     # exactly like Mount does (stripping the path breaks matching).
#     # Guarded so a SubWorld problem can never break the Yemen panel.
#     try:
#         from subworld.admin import create_subworld_admin_app

#         _subworld_app = create_subworld_admin_app()

#         class _SubWorldDispatcher:
#             """Route /subworld/* to the SubWorld app, everything else through."""

#             def __init__(self, app):
#                 self.app = app

#             async def __call__(self, scope, receive, send):
#                 if scope["type"] == "http" and scope["path"].startswith("/subworld"):
#                     sub_scope = dict(scope)
#                     sub_scope["root_path"] = scope.get("root_path", "") + "/subworld"
#                     await _subworld_app(sub_scope, receive, send)
#                     return
#                 await self.app(scope, receive, send)

#         app = _SubWorldDispatcher(app)
#         logging.info("SubWorld admin panel served at /subworld")
#     except Exception:
#         logging.exception("SubWorld admin panel mount failed - Yemen panel unaffected")

    return app
