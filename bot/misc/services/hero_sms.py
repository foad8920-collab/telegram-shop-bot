"""v244: HeroSMS adapter (temporary activation numbers).

Owner adds the supplier manually in the panel as a HIDDEN supplier
(api_url https://hero-sms.com, his key/margin/currency-diff), syncs,
then bulk-transfers e.g. the whole Telegram category to featured.

Catalog: one product per curated service+country,
external_id ``sms-<service>-<country_id>``, category = service name
(so «نقل للمميزة» whole-category transfer works), cost = USD price.
Netflix is excluded permanently; PayPal excluded (financial).
Israel rows are dropped here AND blocked store-wide by v243.

API: SMS-Activate-compatible handler (verified 2026-12-29):
GET https://hero-sms.com/stubs/handler_api.php?api_key=..&action=..
getCountries / getServicesList / getPrices / getNumberV2 /
getStatusV2 / setStatus / cancelActivation / finishActivation /
reactivate / getBalance.  Parsers are defensive: shapes vary.
"""
from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

logger = logging.getLogger(__name__)

# Curated services: (name keywords matched against getServicesList,
# known SMS-Activate-style codes, display category).
# Edit freely; Netflix/PayPal must never be added.
CURATED_SERVICES = (
    (("telegram",), ("tg",), "Telegram"),
    (("whatsapp",), ("wa",), "WhatsApp"),
    (("google", "gmail", "youtube"), ("go", "yt"), "Google"),
    (("facebook",), ("fb",), "Facebook"),
    (("instagram",), ("ig",), "Instagram"),
    (("tiktok",), ("lf", "tk", "tt"), "TikTok"),
    (("openai", "chatgpt"), ("dr", "op"), "OpenAI"),
    (("twitter",), ("tw",), "Twitter/X"),
    (("discord",), ("ds", "dt"), "Discord"),
    (("snapchat",), ("sn", "sc"), "Snapchat"),
    (("viber",), ("vi",), "Viber"),
    (("signal",), ("sg",), "Signal"),
    (("microsoft", "outlook"), ("mm",), "Microsoft"),
    (("apple",), ("ap",), "Apple"),
    (("amazon",), ("am",), "Amazon"),
)
EXCLUDED_KEYWORDS = ("netflix", "paypal")
MAX_CATALOG_ROWS = 4000
ACTIVATION_WINDOW_SECONDS = 20 * 60


class HeroSmsError(RuntimeError):
    pass


def is_hero_sms_url(api_url) -> bool:
    return "hero-sms" in str(api_url or "").strip().lower()


def _dec(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _int_or_none(value):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def flag_emoji(iso) -> str:
    code = str(iso or "").strip().upper()
    if len(code) == 2 and code.isalpha():
        return "".join(chr(0x1F1E6 + ord(c) - 65) for c in code)
    return "📱"


def parse_countries(payload) -> dict:
    """{country_id: {name, iso}} from getCountries shapes."""
    out = {}
    items = []
    if isinstance(payload, dict):
        items = [(k, v) for k, v in payload.items()]
    elif isinstance(payload, list):
        items = [(v.get("id"), v) for v in payload if isinstance(v, dict)]
    for cid, row in items:
        if not isinstance(row, dict):
            continue
        cid = _int_or_none(row.get("id", cid))
        if cid is None:
            continue
        name = str(row.get("eng") or row.get("name")
                   or row.get("rus") or "").strip()
        if not name:
            continue
        iso = str(row.get("iso") or row.get("code")
                  or row.get("country_code") or "").strip()
        out[cid] = {"name": name, "iso": iso}
    return out


def parse_services(payload) -> dict:
    """{service_code: service_name} from getServicesList shapes."""
    out = {}
    rows = payload
    if isinstance(payload, dict):
        rows = payload.get("services") or payload.get("data") or []
        if isinstance(rows, dict):
            rows = [{"code": k, "name": v} for k, v in rows.items()]
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or row.get("service")
                   or row.get("id") or "").strip()
        name = str(row.get("name") or row.get("eng") or "").strip()
        if code:
            out[code] = name or code
    return out


def match_curated(services: dict) -> dict:
    """{service_code: display_category} for curated, non-excluded."""
    matched = {}
    for code, name in services.items():
        low_name = str(name or "").lower()
        if any(k in low_name for k in EXCLUDED_KEYWORDS):
            continue
        for keywords, codes, display in CURATED_SERVICES:
            if code in codes or any(k in low_name for k in keywords):
                matched.setdefault(code, display)
                break
    if not matched:
        # Services list unavailable/empty: fall back to known codes.
        for _kw, codes, display in CURATED_SERVICES:
            matched[codes[0]] = display
    return matched


def normalize_catalog(prices, countries: dict, services: dict) -> list:
    """getPrices payload -> sync product dicts (pure).

    Prices shape: {country_id: {service: {cost, count}}} (values may
    be plain numbers).  Israel (+972 / name match) is dropped here;
    v243 blocklist also enforces it store-wide.
    """
    curated = match_curated(services or {})
    if not isinstance(prices, dict):
        raise HeroSmsError("رد أسعار غير مفهوم من HeroSMS")
    products = []
    for cid_raw, per_service in prices.items():
        cid = _int_or_none(cid_raw)
        if cid is None or not isinstance(per_service, dict):
            continue
        country = (countries or {}).get(cid) or {}
        cname = str(country.get("name") or f"Country {cid}").strip()
        if "israel" in cname.lower() or "إسرائيل" in cname:
            continue
        for code, info in per_service.items():
            display = curated.get(str(code))
            if not display:
                continue
            if isinstance(info, dict):
                cost = _dec(info.get("cost", info.get("price")))
                count = _int_or_none(info.get("count",
                                              info.get("physicalCount")))
            else:
                cost, count = _dec(info), None
            if cost is None or cost <= 0:
                continue
            if count is not None and count <= 0:
                continue
            ext = f"sms-{code}-{cid}"
            raw = {
                "hero_sms": True,
                "service_code": str(code),
                "service_name": display,
                "country_id": cid,
                "country": cname,
                "country_name": cname,
                "iso": country.get("iso") or "",
                "supplier_category": display,
                "raw": {"service_code": str(code),
                        "country_id": cid, "country": cname},
            }
            products.append({
                "id": ext,
                "external_id": ext,
                "name": f"{flag_emoji(country.get('iso'))} "
                        f"{display} — {cname}"[:255],
                "description": (
                    f"رقم مؤقت لتفعيل {display} ({cname}). "
                    "بعد تأكيد المشرف يصلك الرقم، وتصلك رسالة "
                    "الكود هنا خلال 20 دقيقة. إن لم يصل الكود "
                    "يُعاد مبلغك كاملاً لرصيدك."),
                "category": display,
                "price": str(cost),
                "cost_price": str(cost),
                "stock": count if count is not None else 999999,
                "is_unlimited": count is None,
                "in_stock": True,
                "raw": raw,
                "raw_data": raw,
            })
            if len(products) >= MAX_CATALOG_ROWS:
                logger.warning("HeroSMS catalog capped at %d rows",
                               MAX_CATALOG_ROWS)
                return products
    return products


# ---------------------------------------------------------------------------
# Purchase response parsers (pure)
# ---------------------------------------------------------------------------

_ERROR_TEXTS = {
    "NO_BALANCE": "رصيدك عند HeroSMS غير كافٍ",
    "NO_NUMBERS": "لا أرقام متوفرة لهذه الدولة حالياً",
    "BAD_KEY": "مفتاح API غير صحيح",
    "BAD_ACTION": "إجراء غير معروف عند المورد",
    "NO_ACTIVATION": "التفعيل غير موجود عند المورد",
    "EARLY_CANCEL_DENIED": "لا يمكن الإلغاء بعد، حاول بعد قليل",
    "BAD_SERVICE": "خدمة غير معروفة عند المورد",
    "BAD_COUNTRY": "دولة غير معروفة عند المورد",
}


def _error_of(data) -> str:
    if isinstance(data, str):
        token = data.strip().upper()
        return _ERROR_TEXTS.get(token, data.strip()[:200])
    if isinstance(data, dict):
        err = data.get("error") or data.get("message") or data.get("title")
        if err:
            return _ERROR_TEXTS.get(str(err).strip().upper(),
                                    str(err)[:200])
    return ""


def parse_buy_response(data):
    """(ok, activation_id, phone, cost, error) for getNumberV2."""
    if isinstance(data, str) and data.startswith("ACCESS_NUMBER"):
        parts = data.split(":")
        if len(parts) >= 3:
            return True, parts[1], parts[2], "", ""
    if isinstance(data, dict):
        aid = data.get("activationId") or data.get("activation_id") \
            or data.get("id")
        phone = data.get("phoneNumber") or data.get("phone") \
            or data.get("number")
        if aid and phone:
            cost = str(data.get("activationCost")
                       or data.get("cost") or "")
            return True, str(aid), str(phone), cost, ""
    return False, "", "", "", _error_of(data) or "رفض المورد الشراء"


def parse_status_response(data):
    """(state, code) state: waiting|code|cancelled|unknown.

    getStatusV2: {sms:{code,text}, ...}; getStatus text:
    STATUS_WAIT_CODE / STATUS_OK:<code> / STATUS_CANCEL.
    """
    if isinstance(data, str):
        text = data.strip()
        if text.startswith("STATUS_OK"):
            return "code", text.split(":", 1)[1].strip() \
                if ":" in text else ""
        if text.startswith("STATUS_CANCEL"):
            return "cancelled", ""
        if text.startswith("STATUS_WAIT"):
            return "waiting", ""
        return "unknown", ""
    if isinstance(data, dict):
        sms = data.get("sms") if isinstance(data.get("sms"), dict) else {}
        code = str(sms.get("code") or data.get("code") or "").strip()
        if code:
            return "code", code
        status = str(data.get("status") or "").upper()
        if "CANCEL" in status:
            return "cancelled", ""
        if status or sms is not None:
            return "waiting", ""
    return "unknown", ""


def purchase_decision(state, code, elapsed_seconds,
                      window=ACTIVATION_WINDOW_SECONDS) -> str:
    """Pure state machine: deliver|wait|refund_timeout|refund_cancel."""
    if state == "code" and str(code or "").strip():
        return "deliver"
    if state == "cancelled":
        return "refund_cancel"
    if elapsed_seconds >= window:
        return "refund_timeout"
    return "wait"


class HeroSmsClient:
    """Thin async client over the compatible handler endpoint."""

    def __init__(self, api_url: str, api_key: str = "") -> None:
        base = str(api_url or "").strip().split("?")[0].rstrip("/")
        if "handler_api" in base:
            self.endpoint = base
        else:
            # https://hero-sms.com[/api/v1] -> handler endpoint
            root = base.split("/api")[0] or "https://hero-sms.com"
            self.endpoint = root + "/stubs/handler_api.php"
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

    async def _call(self, action: str, **params):
        if not self.api_key:
            raise HeroSmsError("مفتاح API المورد غير موجود")
        query = {"api_key": self.api_key, "action": action, **params}
        try:
            async with self._http.get(self.endpoint,
                                      params=query) as resp:
                text = await resp.text()
        except HeroSmsError:
            raise
        except Exception as e:
            raise HeroSmsError(f"تعذر الاتصال بـ HeroSMS: {e}") from e
        text = (text or "").strip()
        if text.startswith("{") or text.startswith("["):
            import json
            try:
                return json.loads(text)
            except ValueError:
                return text
        return text

    async def get_products(self) -> list:
        countries = parse_countries(await self._call("getCountries"))
        try:
            services = parse_services(
                await self._call("getServicesList"))
        except HeroSmsError:
            services = {}
        prices = await self._call("getPrices")
        if isinstance(prices, str):
            raise HeroSmsError(_error_of(prices)
                               or "تعذر جلب أسعار HeroSMS")
        return normalize_catalog(prices, countries, services)

    async def buy_number(self, service_code, country_id):
        data = await self._call("getNumberV2", service=service_code,
                                country=int(country_id))
        return parse_buy_response(data)

    async def status(self, activation_id):
        data = await self._call("getStatusV2", id=str(activation_id))
        return parse_status_response(data)

    async def cancel(self, activation_id) -> bool:
        data = await self._call("cancelActivation",
                                id=str(activation_id))
        return "CANCEL" in str(data).upper() or \
            (isinstance(data, dict) and not _error_of(data))

    async def finish(self, activation_id) -> bool:
        data = await self._call("finishActivation",
                                id=str(activation_id))
        return "ACCESS" in str(data).upper() or \
            (isinstance(data, dict) and not _error_of(data))

    async def balance(self):
        data = await self._call("getBalance")
        if isinstance(data, str) and ":" in data:
            return data.split(":", 1)[1].strip()
        return data
