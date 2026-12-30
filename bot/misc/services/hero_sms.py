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
MAX_CATALOG_ROWS = 10**9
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


COUNTRY_ISO = {'Russia': 'RU', 'Ukraine': 'UA', 'Kazakhstan': 'KZ', 'China': 'CN', 'Philippines': 'PH', 'Myanmar': 'MM', 'Indonesia': 'ID', 'Malaysia': 'MY', 'Kenya': 'KE', 'Tanzania': 'TZ', 'Vietnam': 'VN', 'Kyrgyzstan': 'KG', 'USA': 'US', 'United States': 'US', 'Israel': 'IL', 'Hong Kong': 'HK', 'Poland': 'PL', 'United Kingdom': 'GB', 'UK': 'GB', 'Madagascar': 'MG', 'Congo': 'CG', 'Nigeria': 'NG', 'Macao': 'MO', 'Macau': 'MO', 'Egypt': 'EG', 'India': 'IN', 'Ireland': 'IE', 'Cambodia': 'KH', 'Laos': 'LA', 'Haiti': 'HT', 'Ivory Coast': 'CI', "Cote d'Ivoire": 'CI', 'Gambia': 'GM', 'Serbia': 'RS', 'Yemen': 'YE', 'South Africa': 'ZA', 'Romania': 'RO', 'Colombia': 'CO', 'Estonia': 'EE', 'Azerbaijan': 'AZ', 'Canada': 'CA', 'Morocco': 'MA', 'Ghana': 'GH', 'Argentina': 'AR', 'Uzbekistan': 'UZ', 'Cameroon': 'CM', 'Chad': 'TD', 'Germany': 'DE', 'Lithuania': 'LT', 'Croatia': 'HR', 'Sweden': 'SE', 'Iraq': 'IQ', 'Netherlands': 'NL', 'Latvia': 'LV', 'Austria': 'AT', 'Belarus': 'BY', 'Thailand': 'TH', 'Saudi Arabia': 'SA', 'Mexico': 'MX', 'Taiwan': 'TW', 'Spain': 'ES', 'Iran': 'IR', 'Algeria': 'DZ', 'Slovenia': 'SI', 'Bangladesh': 'BD', 'Senegal': 'SN', 'Turkey': 'TR', 'Turkiye': 'TR', 'Czech Republic': 'CZ', 'Czechia': 'CZ', 'Sri Lanka': 'LK', 'Peru': 'PE', 'Pakistan': 'PK', 'New Zealand': 'NZ', 'Guinea': 'GN', 'Mali': 'ML', 'Venezuela': 'VE', 'Ethiopia': 'ET', 'Mongolia': 'MN', 'Brazil': 'BR', 'Afghanistan': 'AF', 'Uganda': 'UG', 'Angola': 'AO', 'Cyprus': 'CY', 'France': 'FR', 'Papua New Guinea': 'PG', 'Mozambique': 'MZ', 'Nepal': 'NP', 'Belgium': 'BE', 'Bulgaria': 'BG', 'Hungary': 'HU', 'Moldova': 'MD', 'Italy': 'IT', 'Paraguay': 'PY', 'Honduras': 'HN', 'Tunisia': 'TN', 'Nicaragua': 'NI', 'Timor-Leste': 'TL', 'East Timor': 'TL', 'Bolivia': 'BO', 'Costa Rica': 'CR', 'Guatemala': 'GT', 'United Arab Emirates': 'AE', 'UAE': 'AE', 'Zimbabwe': 'ZW', 'Puerto Rico': 'PR', 'Sudan': 'SD', 'Togo': 'TG', 'Kuwait': 'KW', 'El Salvador': 'SV', 'Libya': 'LY', 'Jamaica': 'JM', 'Trinidad and Tobago': 'TT', 'Ecuador': 'EC', 'Eswatini': 'SZ', 'Swaziland': 'SZ', 'Oman': 'OM', 'Bosnia and Herzegovina': 'BA', 'Dominican Republic': 'DO', 'Syria': 'SY', 'Qatar': 'QA', 'Panama': 'PA', 'Cuba': 'CU', 'Mauritania': 'MR', 'Sierra Leone': 'SL', 'Jordan': 'JO', 'Portugal': 'PT', 'Barbados': 'BB', 'Burundi': 'BI', 'Benin': 'BJ', 'Brunei': 'BN', 'Bahamas': 'BS', 'Botswana': 'BW', 'Belize': 'BZ', 'Central African Republic': 'CF', 'Dominica': 'DM', 'Grenada': 'GD', 'Georgia': 'GE', 'Greece': 'GR', 'Guinea-Bissau': 'GW', 'Guyana': 'GY', 'Iceland': 'IS', 'Comoros': 'KM', 'Saint Kitts and Nevis': 'KN', 'Liberia': 'LR', 'Lesotho': 'LS', 'Malawi': 'MW', 'Namibia': 'NA', 'Niger': 'NE', 'Rwanda': 'RW', 'Slovakia': 'SK', 'Suriname': 'SR', 'Tajikistan': 'TJ', 'French Guiana': 'GF', 'Reunion': 'RE', 'Zambia': 'ZM', 'Armenia': 'AM', 'Somalia': 'SO', 'Burkina Faso': 'BF', 'Lebanon': 'LB', 'Gabon': 'GA', 'Albania': 'AL', 'Uruguay': 'UY', 'Mauritius': 'MU', 'Bhutan': 'BT', 'Maldives': 'MV', 'Andorra': 'AD', 'Gibraltar': 'GI', 'Monaco': 'MC', 'Liechtenstein': 'LI', 'Saint Vincent and the Grenadines': 'VC', 'Equatorial Guinea': 'GQ', 'Djibouti': 'DJ', 'Antigua and Barbuda': 'AG', 'Cayman Islands': 'KY', 'Montenegro': 'ME', 'Turkmenistan': 'TM', 'Finland': 'FI', 'Denmark': 'DK', 'Norway': 'NO', 'Switzerland': 'CH', 'Japan': 'JP', 'South Korea': 'KR', 'Korea': 'KR', 'North Korea': 'KP', 'Australia': 'AU', 'Chile': 'CL', 'Singapore': 'SG', 'Bahrain': 'BH', 'Palestine': 'PS', 'Malta': 'MT', 'Luxembourg': 'LU', 'North Macedonia': 'MK', 'Macedonia': 'MK', 'Kosovo': 'XK', 'San Marino': 'SM', 'Vatican': 'VA', 'Faroe Islands': 'FO', 'Greenland': 'GL', 'Bermuda': 'BM', 'Aruba': 'AW', 'Curacao': 'CW', 'Martinique': 'MQ', 'Guadeloupe': 'GP', 'New Caledonia': 'NC', 'French Polynesia': 'PF', 'Fiji': 'FJ', 'Samoa': 'WS', 'Tonga': 'TO', 'Vanuatu': 'VU', 'Solomon Islands': 'SB', 'Kiribati': 'KI', 'Marshall Islands': 'MH', 'Palau': 'PW', 'Micronesia': 'FM', 'Nauru': 'NR', 'Tuvalu': 'TV', 'American Samoa': 'AS', 'Guam': 'GU', 'Northern Mariana Islands': 'MP', 'Virgin Islands': 'VI', 'British Virgin Islands': 'VG', 'Anguilla': 'AI', 'Montserrat': 'MS', 'Saint Lucia': 'LC', 'Saint Martin': 'MF', 'Sint Maarten': 'SX', 'Bonaire': 'BQ', 'Falkland Islands': 'FK', 'Isle of Man': 'IM', 'Jersey': 'JE', 'Guernsey': 'GG', 'Aland': 'AX', 'Svalbard': 'SJ', 'Mayotte': 'YT', 'Saint Pierre and Miquelon': 'PM', 'Wallis and Futuna': 'WF', 'Cook Islands': 'CK', 'Niue': 'NU', 'Tokelau': 'TK', 'Antarctica': 'AQ', 'Bouvet Island': 'BV', 'Heard Island': 'HM', 'South Georgia': 'GS', 'Cocos Islands': 'CC', 'Christmas Island': 'CX', 'Norfolk Island': 'NF', 'Pitcairn': 'PN', 'Western Sahara': 'EH', 'Eritrea': 'ER', 'South Sudan': 'SS', 'Cabo Verde': 'CV', 'Cape Verde': 'CV', 'Sao Tome and Principe': 'ST'}


COUNTRY_ISO.update({
    "DR Congo": "CD", "Congo, Dem. Rep.": "CD",
    "Congo, Democratic Republic of the": "CD",
    "Democratic Republic of the Congo": "CD",
    "Congo, Rep.": "CG", "Republic of the Congo": "CG",
    "Salvador": "SV", "Korea, South": "KR", "Korea, North": "KP",
    "Korea, Republic of": "KR",
    "Korea, Democratic People's Republic of": "KP",
    "Iran, Islamic Republic of": "IR", "Syrian Arab Republic": "SY",
    "Russian Federation": "RU", "Viet Nam": "VN",
    "Moldova, Republic of": "MD", "Tanzania, United Republic of": "TZ",
    "Venezuela, Bolivarian Republic of": "VE",
    "Bolivia, Plurinational State of": "BO",
    "Lao People's Democratic Republic": "LA",
    "Brunei Darussalam": "BN", "Palestine, State of": "PS",
    "Micronesia, Federated States of": "FM",
    "United States Virgin Islands": "VI",
    "Saint Helena": "SH", "South Georgia": "GS",
    "Heard Island and McDonald Islands": "HM",
    "Svalbard and Jan Mayen": "SJ", "Aland Islands": "AX",
    "Bonaire, Sint Eustatius and Saba": "BQ",
    "Cocos (Keeling) Islands": "CC",
})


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
        if len(iso) != 2:
            iso = COUNTRY_ISO.get(name, "")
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


def _product_row(code, display, cid, country, cost, count):
    cname = str(country.get("name") or f"Country {cid}").strip()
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
    return {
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
    }


def normalize_service_prices(prices, countries, code, display) -> list:
    """Per-service getPrices: {country: {operator: {cost, count}}}.

    Also tolerates {country: {cost, count}} and plain numbers.
    Cheapest operator wins; counts are summed. Israel dropped.
    """
    products = []
    if not isinstance(prices, dict):
        return products
    for cid_raw, per_operator in prices.items():
        cid = _int_or_none(cid_raw)
        if cid is None:
            continue
        country = (countries or {}).get(cid) or {}
        cname = str(country.get("name") or "").strip()
        if "israel" in cname.lower() or "إسرائيل" in cname:
            continue
        best_cost = None
        total_count = None
        entries = []
        if isinstance(per_operator, dict) and (
                "cost" in per_operator or "price" in per_operator):
            entries = [per_operator]
        elif isinstance(per_operator, dict):
            entries = [v for v in per_operator.values()
                       if isinstance(v, dict)]
        elif per_operator is not None:
            entries = [{"cost": per_operator}]
        for info in entries:
            cost = _dec(info.get("cost", info.get("price")))
            if cost is None or cost <= 0:
                continue
            count = _int_or_none(info.get("count",
                                          info.get("physicalCount")))
            if count is not None:
                if count <= 0:
                    continue
                total_count = (total_count or 0) + count
            if best_cost is None or cost < best_cost:
                best_cost = cost
        if best_cost is None:
            continue
        if total_count is not None and total_count <= 0:
            continue
        products.append(_product_row(code, display, cid, country,
                                     best_cost, total_count))
    return products


def _shape_sample(node, depth=0):
    """Key-only structure sample for diagnostics (no values/secrets)."""
    if depth > 4:
        return "..."
    if isinstance(node, dict):
        items = list(node.items())[:4]
        return {str(k): _shape_sample(v, depth + 1) for k, v in items}
    if isinstance(node, list):
        return [_shape_sample(node[0], depth + 1)] if node else []
    return type(node).__name__


def normalize_prices_recursive(prices, countries, code, display) -> list:
    """Walk any nesting; a leaf dict with cost/price is an offer.

    Country is taken from the nearest numeric key/field on the path.
    Cheapest offer per country wins, counts summed. Israel dropped.
    """
    best = {}

    def walk(node, cid_ctx):
        if isinstance(node, dict):
            cid = cid_ctx
            for field in ("country", "country_id", "countryId", "id"):
                v = _int_or_none(node.get(field))
                if v is not None and v in (countries or {}):
                    cid = v
                    break
            cost = _dec(node.get("cost", node.get("price")))
            if cost is not None and cost > 0 and cid is not None:
                count = _int_or_none(
                    node.get("count", node.get("physicalCount",
                                               node.get("quantity"))))
                if count is None or count > 0:
                    cur = best.get(cid)
                    if cur is None:
                        best[cid] = [cost, count]
                    else:
                        if cost < cur[0]:
                            cur[0] = cost
                        if count is not None:
                            cur[1] = (cur[1] or 0) + count
                return
            for k, v in node.items():
                kcid = _int_or_none(k)
                walk(v, kcid if kcid is not None else cid)
        elif isinstance(node, list):
            for v in node:
                walk(v, cid_ctx)

    walk(prices, None)
    products = []
    for cid, (cost, count) in best.items():
        country = (countries or {}).get(cid) or {}
        cname = str(country.get("name") or "").strip()
        if "israel" in cname.lower() or "إسرائيل" in cname:
            continue
        if count is not None and count <= 0:
            continue
        products.append(_product_row(code, display, cid, country,
                                     cost, count))
    return products


def normalize_catalog_reversed(prices, countries, services) -> list:
    """Global getPrices in {service: {country: {cost, count}}} shape."""
    curated = match_curated(services or {})
    products = []
    if not isinstance(prices, dict):
        return products
    for code, per_country in prices.items():
        display = curated.get(str(code))
        if not display or not isinstance(per_country, dict):
            continue
        products.extend(normalize_service_prices(
            per_country, countries, str(code), display))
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
            details = str(data.get("details") or "")[:160]
            base = _ERROR_TEXTS.get(str(err).strip().upper(),
                                    str(err)[:200])
            return base + (f" | {details}" if details else "")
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
                await self._call("getServicesList", lang="en"))
        except HeroSmsError:
            services = {}
        curated = match_curated(services)
        logger.info(
            "HeroSMS catalog: countries=%d services=%d curated=%s",
            len(countries), len(services), sorted(curated))
        # v245: global getPrices returned an unusable/empty shape live
        # (sync success with 0 products, 2026-12-29). Query per
        # curated service instead: {country: {operator: {cost,count}}}.
        products = []
        errors = []
        for code, display in curated.items():
            try:
                prices = await self._call("getPrices", service=code)
            except HeroSmsError as e:
                errors.append(f"{code}: {e}")
                continue
            if isinstance(prices, str):
                errors.append(f"{code}: {prices[:80]}")
                continue
            rows = normalize_service_prices(prices, countries,
                                            code, display)
            if not rows:
                rows = normalize_prices_recursive(prices, countries,
                                                  code, display)
            if not rows and code == "tg":
                logger.warning("HeroSMS tg prices shape: %s err=%s",
                               _shape_sample(prices),
                               _error_of(prices) if isinstance(
                                   prices, dict) else "")
            logger.info("HeroSMS prices service=%s rows=%d",
                        code, len(rows))
            products.extend(rows)
            if len(products) >= MAX_CATALOG_ROWS:
                break
        if not products:
            # Fall back to the global payload, both orientations.
            prices = await self._call("getPrices")
            if isinstance(prices, dict):
                products = normalize_catalog(prices, countries, services)
                if not products:
                    products = normalize_catalog_reversed(
                        prices, countries, services)
            logger.warning(
                "HeroSMS per-service prices empty; errors=%s "
                "fallback_rows=%d global_err=%s", errors[:5],
                len(products),
                _error_of(prices) if isinstance(prices, dict) else "")
        if not products:
            # v247: documented variants — per-country getPrices, then
            # getTopCountriesByService per curated service.
            for cid in list(countries)[:220]:
                try:
                    prices = await self._call("getPrices", country=cid)
                except HeroSmsError:
                    break
                if isinstance(prices, dict) and _error_of(prices):
                    logger.warning("HeroSMS country prices err=%s",
                                   _error_of(prices))
                    break
                rows = normalize_catalog(prices, countries, services) \
                    if isinstance(prices, dict) else []
                if not rows and isinstance(prices, dict):
                    rows = normalize_catalog_reversed(
                        prices, countries, services)
                products.extend(
                    r for r in rows
                    if r["external_id"].split("-")[1] in curated)
                if len(products) >= MAX_CATALOG_ROWS:
                    break
            logger.info("HeroSMS country-strategy rows=%d",
                        len(products))
        if not products:
            for code, display in curated.items():
                try:
                    data = await self._call(
                        "getTopCountriesByService", service=code)
                except HeroSmsError:
                    continue
                if isinstance(data, dict) and _error_of(data):
                    if code == "tg":
                        logger.warning("HeroSMS top-countries err=%s",
                                       _error_of(data))
                    continue
                products.extend(normalize_prices_recursive(
                    data, countries, code, display))
            logger.info("HeroSMS top-strategy rows=%d", len(products))
        if not products:
            raise HeroSmsError(
                "HeroSMS لم يرجع أسعاراً قابلة للقراءة"
                + (f" ({'; '.join(errors[:3])})" if errors else ""))
        # v282: rental numbers, category per duration
        for _days in (1, 3, 7):
         for _country in list(countries)[:220]:
            try:
                _rent = await self._call(
                    "getRentServicesAndCountries",
                    duration=_days * 24, country=_country, operator='any', service='full')
            except HeroSmsError:
                continue
            logger.info("HeroSMS rent days=%s type=%s keys=%s",
                        _days, type(_rent).__name__,
                        list(_rent)[:5] if isinstance(_rent, dict)
                        else str(_rent)[:200])
            if isinstance(_rent, dict) and _rent.get("title"):
                logger.info("HeroSMS rent err %s %s",
                            _rent.get("title"),
                            str(_rent.get("details"))[:200])
            logger.info("HeroSMS rent services=%s sample=%s",
                        len(_rent.get("services") or {})
                        if isinstance(_rent, dict) else -1,
                        str(_rent.get("services"))[:300]
                        if isinstance(_rent, dict) else "")
            if isinstance(_rent, dict) and _rent.get("services"):
                _rent = {_country: _rent["services"]}
            if isinstance(_rent, dict):
                for _cid, _svcs in _rent.items():
                    if not isinstance(_svcs, dict):
                        continue
                    _c = countries.get(str(_cid)) or {}
                    for _code, _info in _svcs.items():
                        if _code not in curated:
                            continue
                        if not isinstance(_info, dict):
                            continue
                        _cost = _dec(_info.get("cost")
                                     or _info.get("price"))
                        if not _cost:
                            continue
                        products.append({
                            "external_id": (
                                f"sms-rent-{_code}-{_cid}-{_days}"),
                            "name": (
                                f"رقم إيجار {_days} يوم - "
                                f"{curated.get(_code, _code)} - "
                                f"{_c.get('name','')}"),
                            "category": f"أرقام إيجار {_days} يوم",
                            "cost_price": float(_cost),
                            "stock": _int_or_none(
                                _info.get("quant")
                                or _info.get("count")
                                or _info.get("quantity")
                                or 999),
                            "raw_data": {"rent_days": _days,
                                         "hero_sms": True,
                                         "service": _code,
                                         "country": _cid},
                        })
        return products[:MAX_CATALOG_ROWS]

    async def rent_number(self, service_code, country_id, days):
        data = await self._call(
            "getRentNumber", service=service_code,
            country=int(country_id), duration=int(days) * 24)
        return parse_buy_response(data)

    async def prolong_rent(self, activation_id, days):
        return await self._call(
            "continueRentNumber", id=str(activation_id),
            duration=int(days) * 24)

    async def buy_number(self, service_code, country_id,
                         operator="any", max_price=None):
        # v321: without operator the API answered NO_NUMBERS for
        # Indonesia while the supplier site sold it at once.
        # v323: with operator it also intermittently answers
        # NO_NUMBERS, so callers retry alternating both forms.
        params = {"service": service_code,
                  "country": int(country_id)}
        if operator:
            params["operator"] = operator
        if max_price:
            params["maxPrice"] = max_price
        data = await self._call("getNumberV2", **params)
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
