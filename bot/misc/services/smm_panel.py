"""v243: standard SMM-panel API v2 adapter (igcpanel and peers).

Any supplier whose api_url contains ``igcpanel`` or ends with
``/api/v2`` is treated as an SMM panel: POST form ``key`` +
``action=services|add|status|balance``.  Services normalize into
the existing boost shape (external_id ``smm-<service>``, cost =
rate per 1000 at 6dp, unlimited stock) so the current quantity /
target-link / admin-confirm / live-tracking flow works unchanged.
"""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

logger = logging.getLogger(__name__)


class SmmPanelError(RuntimeError):
    pass


def is_smm_panel_url(api_url) -> bool:
    url = str(api_url or "").strip().lower().split("?")[0].rstrip("/")
    return "igcpanel" in url or url.endswith("/api/v2")


def _int_or_none(value):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes")


def normalize_services(payload) -> list:
    """Panel ``services`` list -> sync product dicts (pure).

    Skips malformed rows and non-positive rates (a 0-price service
    must never reach the catalog).  raw_data carries everything the
    purchase flow needs: smm flag, service id, min/max, type,
    refill/cancel, plus the original category.
    """
    if isinstance(payload, dict):
        # Panels answer {"error": "..."} on a bad key/action.
        raise SmmPanelError(str(payload.get("error") or payload)[:300])
    if not isinstance(payload, list):
        raise SmmPanelError("رد غير مفهوم من بوابة الخدمات")
    products = []
    for svc in payload:
        if not isinstance(svc, dict):
            continue
        service_id = _int_or_none(svc.get("service"))
        if service_id is None:
            continue
        try:
            rate = Decimal(str(svc.get("rate")))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if rate <= 0 or rate > 1000:
            # v262: absurd per-1000 rates overflow the price
            # column and kill the whole sync; skip them.
            continue
        name = str(svc.get("name") or "").strip() or f"Service {service_id}"
        category = str(svc.get("category") or "").strip() or None
        min_qty = _int_or_none(svc.get("min")) or 1
        max_qty = _int_or_none(svc.get("max")) or 10000000
        raw = {
            "smm": True,
            "smm_panel": True,
            "service": service_id,
            "service_id": service_id,
            "min": min_qty,
            "max": max_qty,
            "type": str(svc.get("type") or "Default"),
            "refill": _bool(svc.get("refill")),
            "cancel": _bool(svc.get("cancel")),
            "rate": str(rate),
            "supplier_category": category,
            "raw": {
                "service": service_id,
                "min": min_qty,
                "max": max_qty,
                "type": str(svc.get("type") or "Default"),
                "refill": _bool(svc.get("refill")),
                "cancel": _bool(svc.get("cancel")),
                "category": category,
            },
        }
        products.append({
            "id": f"smm-{service_id}",
            "external_id": f"smm-{service_id}",
            "name": name[:255],
            # v269: use the panel description when sent, else
            # build one so the shop page is never empty.
            "description": (
                str(svc.get("description") or svc.get("desc")
                    or svc.get("details") or "").strip()
                or (
                f"{name}\n"
                + (f"القسم: {category}\n" if category else "")
                + f"الحد الأدنى للطلب: {min_qty}، "
                f"والحد الأقصى: {max_qty}.\n"
                "السعر لكل 1000، والكمية التي تدخلها هي العدد "
                "الفعلي المطلوب.\n"
                "أدخل رابط المنشور أو الصفحة المطلوب تنفيذ "
                "الخدمة عليها، وتأكد أنه عام.\n"
                + ("الخدمة قابلة لإعادة التعبئة عند النقص.\n"
                   if _bool(svc.get("refill")) else "")
                + "يبدأ التنفيذ عادة خلال دقائق وقد يستغرق "
                "الاكتمال حسب ضغط الطلبات، وتابع التقدم من "
                "صفحة طلباتي."
            )),
            "category": category,
            # _extract_cost_price reads "price" first; rate is the
            # per-1000 cost, kept at 6dp by the pricing pipeline.
            "price": str(rate),
            "cost_price": str(rate),
            "stock": 999999,
            "is_unlimited": True,
            "in_stock": True,
            "raw": raw,
            "raw_data": raw,
        })
    return products


def parse_add_response(data):
    """(ok, external_order_id, error) for action=add: {"order": id}."""
    if not isinstance(data, dict):
        return False, "", "رد غير مفهوم من المورد"
    if data.get("error"):
        return False, "", str(data["error"])[:300]
    order_id = data.get("order") or data.get("order_id") or ""
    if not str(order_id).strip():
        return False, "", "لم يرجع المورد رقم طلب"
    return True, str(order_id), ""


def parse_status_response(data):
    """(ok, payload, error) for action=status.

    Panel status payloads already carry status/charge/start_count/
    remains, which smm_progress.progress_from consumes directly.
    """
    if not isinstance(data, dict):
        return False, {}, "رد غير مفهوم من المورد"
    if data.get("error"):
        return False, {}, str(data["error"])[:300]
    if not data.get("status"):
        return False, {}, "لا حالة في رد المورد"
    return True, data, ""


class SmmPanelClient:
    """Thin async client; the key travels in the POST form only."""

    def __init__(self, api_url: str, api_key: str = "") -> None:
        self.api_url = str(api_url or "").strip().split("?")[0]
        self.api_key = api_key or ""
        self._http = None

    async def __aenter__(self):
        import aiohttp
        self._http = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=60))
        return self

    async def __aexit__(self, *args):
        if self._http is not None:
            await self._http.close()
            self._http = None

    async def _post(self, fields: dict):
        if not self.api_url:
            raise SmmPanelError("رابط API المورد فارغ")
        if not self.api_key:
            raise SmmPanelError("مفتاح API المورد غير موجود")
        data = {"key": self.api_key, **fields}
        try:
            async with self._http.post(self.api_url, data=data) as resp:
                return await resp.json(content_type=None)
        except SmmPanelError:
            raise
        except Exception as e:
            raise SmmPanelError(f"تعذر الاتصال ببوابة الخدمات: {e}") from e

    async def get_products(self) -> list:
        return normalize_services(await self._post({"action": "services"}))

    async def add_order(self, service_id, link, quantity):
        return parse_add_response(await self._post({
            "action": "add",
            "service": int(service_id),
            "link": str(link),
            "quantity": int(quantity),
        }))

    async def order_status(self, order_id):
        return parse_status_response(await self._post({
            "action": "status",
            "order": str(order_id),
        }))

    async def balance(self):
        data = await self._post({"action": "balance"})
        if isinstance(data, dict) and data.get("error"):
            raise SmmPanelError(str(data["error"])[:300])
        return data
