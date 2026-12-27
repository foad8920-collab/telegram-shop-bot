"""Bot Rise supplier client (dedicated, like StackVault and Pandora).

Bot Rise (vnvccv.shop) is not a plain product list: it sells four
sections with different endpoints and field shapes, so it gets its own
client instead of the generic one.

Sections sold (and only these):
- Boost services (smm) from the catalog.
- Telegram accounts (one per country) from the catalog.
- Stars / Premium / TON (telegram_store) from the catalog. These have
  no fixed catalog price (quote-based), so the cost price comes from
  the supplier's own quote for a default size (100 stars, Premium
  3 months, 1 TON) and the sync adds the margin on top. Never a
  manual price: a hand-set price could fall below the supplier cost.
- SMS activation numbers from the separate api_sms.php endpoint.

Digital products and games are intentionally excluded.

Every product gets a stable, section-prefixed external id
(smm-<service_id>, tg-<country_code>, store-<kind>, sms-<code>). This
matters: the sync skips any product whose id is empty, and the generic
client left boost and Telegram-account ids empty (their id fields are
service_id / country_code), so those sections were fetched every sync
but never stored and never appeared in the store.
"""
from __future__ import annotations

import asyncio
import gc
import logging
import re
from typing import Any, Optional
from urllib.parse import quote

import aiohttp

logger = logging.getLogger(__name__)


class BotRiseError(RuntimeError):
    """Raised when a Bot Rise API call fails."""


class BotRiseClient:
    """Dedicated client for Bot Rise. Key comes from the supplier record."""

    _timeout = aiohttp.ClientTimeout(total=30)

    def __init__(self, api_url: str, api_key: str = "") -> None:
        self.api_url = (api_url or "").rstrip("/")
        self.api_key = api_key or ""
        self._session: Optional[aiohttp.ClientSession] = None
        origin = self.api_url.split("/Ayma/")[0] if "/Ayma/" in self.api_url else ""
        self._catalog_url = (
            f"{origin}/Ayma/api/v2/index.php?action=catalog" if origin else self.api_url
        )
        self._sms_url = f"{origin}/Ayma/api_sms.php?action=getServices" if origin else ""
        self._sms_countries_url = (
            f"{origin}/Ayma/api_sms.php?action=getCountries" if origin else ""
        )
        self._quote_url = (
            f"{origin}/Ayma/api/v2/index.php?action=telegram_store_quote"
            if origin else ""
        )
        # True when the last SMS catalog stayed partial after retries;
        # the sync then preserves existing sms-* products.
        self.sms_partial = False
        # v73: prefixes of catalog sections that returned empty while
        # the rest of the catalog was large; the sync preserves their
        # existing products instead of hiding them (games, 2026-12-13).
        self.empty_sections: tuple = ()

    async def __aenter__(self) -> "BotRiseClient":
        headers = {"Accept": "application/json"}
        if self.api_key:
            # Token goes in the Authorization header only, never the URL.
            headers["Authorization"] = f"Bearer {self.api_key}"
        self._session = aiohttp.ClientSession(headers=headers, timeout=self._timeout)
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._session:
            await self._session.close()

    async def _get_json(self, url: str) -> Any:
        if not self._session:
            raise BotRiseError("Client not initialized")
        for attempt in range(6):
            try:
                async with self._session.get(url) as resp:
                    if resp.status == 429 and attempt < 5:
                        text = await resp.text()
                        wait = 5 * (attempt + 1)
                        try:
                            import json as _json
                            wait = max(wait, int(_json.loads(text).get("retry_after") or 0))
                        except Exception:
                            pass
                        await asyncio.sleep(min(wait, 60))
                        continue
                    if resp.status != 200:
                        text = await resp.text()
                        raise BotRiseError(f"HTTP {resp.status}: {text[:200]}")
                    return await resp.json()
            except aiohttp.ClientError as e:
                raise BotRiseError(f"Network error: {e}") from e

    async def get_products(self) -> list[dict]:
        """Fetch and normalize the four sold sections."""
        if not self._catalog_url:
            raise BotRiseError("API URL is empty")
        catalog = await self._get_json(self._catalog_url)
        # v73: a whole section returning empty while the catalog is
        # otherwise large is a supplier glitch, not a delisting:
        # preserve that section's existing products this sync.
        self.empty_sections = ()
        if isinstance(catalog, dict):
            _sections = (
                ("games", "game-"),
                ("smm", "smm-"),
                ("telegram_accounts", "tg-"),
                ("digital_products", "digital-"),
                ("telegram_store", "store-"),
            )
            _total = sum(
                len(catalog.get(k) or []) for k, _p in _sections
                if isinstance(catalog.get(k), list)
            )
            if _total >= 100:
                _empty = tuple(
                    prefix for key, prefix in _sections
                    if isinstance(catalog.get(key), list)
                    and len(catalog.get(key)) == 0
                )
                if _empty:
                    self.empty_sections = _empty
                    logger.warning(
                        "Bot Rise empty section(s) %s with catalog "
                        "total %d; preserving existing products",
                        _empty, _total,
                    )
        products = self._from_catalog(catalog)
        del catalog
        gc.collect()
        await self._apply_store_quotes(products)
        sms = await self._sms_products()
        products.extend(sms)
        logger.info(
            "Bot Rise returned %d products (%d catalog + %d SMS)",
            len(products), len(products) - len(sms), len(sms),
        )
        return products

    # SMM platform keywords: the catalog category is an opaque hash
    # (7 values, no names), so each hash's platform is inferred by
    # majority keyword hits across its service names.
    _SMM_PLATFORMS = (
        ("انستا", ("انستا", "انستغرام", "انستجرام", "instagram", "insta")),
        ("واتساب", ("واتساب", "whatsapp")),
        ("فيسبوك", ("فيسبوك", "facebook")),
        ("تيكتوك", ("تيكتوك", "tiktok")),
        ("تويتر", ("تويتر", "twitter")),
        ("تيليجرام", ("تيليجرام", "تليجرام", "تيلجرام", "telegram")),
        ("يوتيوب", ("يوتيوب", "youtube")),
    )

    _DIGITAL_APPS = (
        "ChatGPT", "Claude", "Canva", "CapCut", "Adobe", "Notion",
        "Grok", "Gemini", "Spotify", "YouTube", "Netflix", "Microsoft",
        "Zoom", "Discord", "TikTok", "Telegram",
    )

    # Telegram store variants: kind -> (quote param, values, folder,
    # name template). Prices always come from the supplier quote.
    _STORE_VARIANTS = {
        "stars": ("amount", (50, 100, 250, 500, 1000, 2500),
                  "نجوم", "{v} نجمة"),
        "premium": ("duration", (3, 6, 12),
                    "بريميوم", "بريميوم {v} شهور"),
        "ton": ("amount", (1, 5, 10), "TON", "{v} TON"),
    }

    @staticmethod
    def _image_from_raw(raw) -> str:
        """v73: first http(s) image/icon URL in a raw catalog item."""
        if not isinstance(raw, dict):
            return ""
        for key in ("image_url", "image", "photo", "thumbnail",
                    "picture", "img", "icon_url", "logo_url", "icon"):
            value = raw.get(key)
            if isinstance(value, str) and value.startswith(
                    ("http://", "https://")):
                return value.strip()
        return ""

    @classmethod
    def _make_product(cls, pid, name, price, stock, folder_path,
                      description="", raw=None) -> dict:
        """One normalized product with folder path + quiet flag.

        quiet=False (v64, user decision 2026-12-11): Bot Rise is a
        main supplier now, so its new/price/quantity/out/back events
        post to the updates channel like every other supplier.
        """
        return {
            "id": pid,
            "name": name,
            "price": price,
            "stock": stock,
            "description": description,
            "image_url": cls._image_from_raw(raw),
            "category": " / ".join(folder_path),
            "folder_path": list(folder_path),
            "quiet": False,
            "emoji": "",
            "raw": raw or {},
        }

    @classmethod
    def _smm_platform_by_hash(cls, items: list) -> dict:
        """Map each SMM category hash to its majority platform."""
        votes: dict = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            cat = str(item.get("category") or "")
            name = str(item.get("name") or "").lower()
            bucket = votes.setdefault(cat, {})
            for platform, keywords in cls._SMM_PLATFORMS:
                if any(kw in name for kw in keywords):
                    bucket[platform] = bucket.get(platform, 0) + 1
        out = {}
        for cat, bucket in votes.items():
            # v113: category is often the platform name itself
            # (e.g. "تيلجرام"), not an opaque hash.
            cat_platform = None
            for platform, keywords in cls._SMM_PLATFORMS:
                if any(kw in cat.lower() for kw in keywords):
                    cat_platform = platform
                    break
            if cat_platform:
                out[cat] = cat_platform
            elif bucket:
                out[cat] = max(bucket.items(), key=lambda kv: kv[1])[0]
            else:
                out[cat] = "خدمات أخرى"
        return out

    @staticmethod
    def _clean_folder_name(raw: Any, fallback: str) -> str:
        """Strip emoji/decoration from a supplier folder name."""
        name = re.sub(r"[^\w\s\u0600-\u06FF-]", " ", str(raw or ""))
        name = re.sub(r"\s+", " ", name).strip(" .-")
        return name or fallback

    # Arabic country name -> ISO alpha-2, for flagging Telegram-account
    # products: the supplier sends country_name with NO flag for
    # telegram_accounts (unlike SMS entries, whose name carries one),
    # and its country_code is not guaranteed ISO alpha-2.
    _COUNTRY_AR = {
        "AE": "الإمارات|الامارات|الإمارات العربية المتحدة", "AF": "أفغانستان|افغانستان", "AL": "ألبانيا|البانيا", "AM": "أرمينيا|ارمينيا",
        "AO": "أنغولا|انغولا", "AR": "الأرجنتين|الارجنتين", "AT": "النمسا", "AU": "أستراليا|استراليا",
        "AZ": "أذربيجان|اذربيجان", "BA": "البوسنة والهرسك|البوسنة", "BD": "بنغلاديش|بنجلاديش", "BE": "بلجيكا",
        "BF": "بوركينا فاسو", "BG": "بلغاريا", "BH": "البحرين", "BI": "بوروندي",
        "BJ": "بنين", "BN": "بروناي", "BO": "بوليفيا", "BR": "البرازيل",
        "BT": "بوتان", "BW": "بوتسوانا", "BY": "بيلاروسيا|روسيا البيضاء", "CA": "كندا",
        "CD": "الكونغو الديمقراطية|الكونغو - كينشاسا|كينشاسا", "CF": "أفريقيا الوسطى|افريقيا الوسطى|جمهورية أفريقيا الوسطى", "CG": "الكونغو|الكونغو - برازافيل|برازافيل", "CH": "سويسرا",
        "CI": "ساحل العاج|كوت ديفوار", "CL": "تشيلي", "CM": "الكاميرون", "CN": "الصين",
        "CO": "كولومبيا", "CR": "كوستاريكا", "CU": "كوبا", "CV": "الرأس الأخضر|الراس الاخضر",
        "CY": "قبرص", "CZ": "التشيك|جمهورية التشيك", "DE": "ألمانيا|المانيا", "DJ": "جيبوتي",
        "DK": "الدنمارك", "DO": "جمهورية الدومينيكان|الدومينيكان", "DZ": "الجزائر", "EC": "الإكوادور|الاكوادور",
        "EE": "إستونيا|استونيا", "EG": "مصر", "ER": "إريتريا|اريتريا", "ES": "إسبانيا|اسبانيا",
        "ET": "إثيوبيا|اثيوبيا", "FI": "فنلندا", "FJ": "فيجي", "FM": "ميكرونيزيا",
        "FR": "فرنسا", "GA": "الغابون|الجابون", "GB": "المملكة المتحدة|بريطانيا", "GE": "جورجيا",
        "GH": "غانا", "GM": "غامبيا", "GN": "غينيا", "GQ": "غينيا الاستوائية",
        "GR": "اليونان", "GT": "غواتيمالا", "GW": "غينيا بيساو", "GY": "غيانا",
        "HK": "هونغ كونغ|هونج كونج", "HN": "هندوراس", "HR": "كرواتيا", "HT": "هايتي",
        "HU": "المجر", "ID": "إندونيسيا|اندونيسيا", "IE": "أيرلندا|ايرلندا", "IL": "إسرائيل|اسرائيل",
        "IN": "الهند", "IQ": "العراق", "IR": "إيران|ايران", "IS": "آيسلندا|ايسلندا",
        "IT": "إيطاليا|ايطاليا", "JM": "جامايكا", "JO": "الأردن|الاردن", "JP": "اليابان",
        "KE": "كينيا", "KG": "قيرغيزستان|قرغيزستان", "KH": "كمبوديا", "KI": "كيريباتي",
        "KM": "جزر القمر", "KP": "كوريا الشمالية", "KR": "كوريا الجنوبية|كوريا", "KW": "الكويت",
        "KZ": "كازاخستان", "LA": "لاوس", "LB": "لبنان", "LK": "سريلانكا|سري لانكا",
        "LR": "ليبيريا", "LS": "ليسوتو", "LT": "ليتوانيا", "LU": "لوكسمبورغ",
        "LV": "لاتفيا", "LY": "ليبيا", "MA": "المغرب", "MD": "مولدوفا",
        "ME": "الجبل الأسود|الجبل الاسود", "MG": "مدغشقر", "MH": "جزر مارشال", "MK": "مقدونيا الشمالية|مقدونيا",
        "ML": "مالي", "MM": "ميانمار|بورما", "MN": "منغوليا", "MR": "موريتانيا",
        "MT": "مالطا", "MU": "موريشيوس", "MV": "المالديف", "MW": "مالاوي",
        "MX": "المكسيك", "MY": "ماليزيا", "MZ": "موزمبيق", "NA": "ناميبيا",
        "NE": "النيجر", "NG": "نيجيريا", "NI": "نيكاراغوا", "NL": "هولندا",
        "NO": "النرويج", "NP": "نيبال", "NR": "ناورو", "NZ": "نيوزيلندا",
        "OM": "عمان|سلطنة عمان|عُمان", "PA": "بنما", "PE": "بيرو", "PG": "بابوا غينيا الجديدة",
        "PH": "الفلبين", "PK": "باكستان", "PL": "بولندا", "PS": "فلسطين",
        "PT": "البرتغال", "PW": "بالاو", "PY": "باراغواي|باراجواي", "QA": "قطر",
        "RO": "رومانيا", "RS": "صربيا", "RU": "روسيا", "RW": "رواندا",
        "SA": "السعودية|المملكة العربية السعودية", "SB": "جزر سليمان", "SC": "سيشل", "SD": "السودان",
        "SE": "السويد", "SG": "سنغافورة", "SI": "سلوفينيا", "SK": "سلوفاكيا",
        "SL": "سيراليون", "SN": "السنغال", "SO": "الصومال", "SR": "سورينام",
        "SS": "جنوب السودان", "ST": "ساو تومي وبرينسيب", "SV": "السلفادور", "SY": "سوريا|سورية",
        "SZ": "إسواتيني|سوازيلاند", "TD": "تشاد", "TG": "توغو|توجو", "TH": "تايلاند",
        "TJ": "طاجيكستان", "TL": "تيمور الشرقية", "TM": "تركمانستان", "TN": "تونس",
        "TO": "تونغا", "TR": "تركيا", "TT": "ترينيداد وتوباغو", "TV": "توفالو",
        "TW": "تايوان", "TZ": "تنزانيا", "UA": "أوكرانيا|اوكرانيا", "UG": "أوغندا|اوغندا",
        "US": "الولايات المتحدة|أمريكا|امريكا|الولايات المتحدة الأمريكية", "UY": "أوروغواي|اوروغواي", "UZ": "أوزبكستان|اوزبكستان", "VE": "فنزويلا",
        "VN": "فيتنام", "VU": "فانواتو", "WS": "ساموا", "YE": "اليمن",
        "ZA": "جنوب أفريقيا|جنوب افريقيا", "ZM": "زامبيا", "ZW": "زيمبابوي",
    }

    @classmethod
    def _flag_emoji(cls, code: Any, country: str) -> str:
        """Flag emoji for a country, '' when it cannot be known safely.

        Order: an ISO alpha-2 country_code, then the Arabic country
        name (full, without parenthetical, inside parenthetical, or
        either side of ' - '). A name that already carries a flag, an
        unknown name, and a bare numeric code all return '' rather
        than risk a wrong flag.
        """
        name = str(country or "").strip()
        if any("\U0001F1E6" <= ch <= "\U0001F1FF" for ch in name):
            return ""
        alpha = str(code or "").strip().upper()
        if len(alpha) != 2 or not alpha.isalpha():
            alpha = ""
            candidates = [name]
            if "(" in name:
                candidates.append(name.split("(")[0].strip())
                candidates.append(name.split("(", 1)[1].rstrip(")").strip())
            if " - " in name:
                candidates.extend(p.strip() for p in name.split(" - "))
            by_name = {}
            for iso, variants in cls._COUNTRY_AR.items():
                for variant in variants.split("|"):
                    by_name.setdefault(variant, iso)
            for cand in candidates:
                if cand in by_name:
                    alpha = by_name[cand]
                    break
        if not alpha:
            return ""
        return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in alpha)

    @classmethod
    def _digital_app(cls, name: str) -> Optional[str]:
        low = name.lower()
        for app in cls._DIGITAL_APPS:
            if app.lower() in low:
                return app
        return None

    def _from_catalog(self, catalog: Any) -> list[dict]:
        out: list[dict] = []
        if not isinstance(catalog, dict):
            logger.warning("Bot Rise catalog is not an object: %s", type(catalog).__name__)
            return out

        # --- Boost services: زيادة متابعين ومشاهدات / {platform} ---
        # (v67: customer-facing name; «رشق» was unclear to customers)
        smm_items = [i for i in (catalog.get("smm") or []) if isinstance(i, dict)]
        platform_by_hash = self._smm_platform_by_hash(smm_items)
        for item in smm_items:
            sid = item.get("service_id")
            if sid is None:
                continue
            platform = platform_by_hash.get(
                str(item.get("category") or ""), "خدمات أخرى",
            )
            # v92 (user decision): hide "مجانية" services and the
            # whole no-platform "خدمات أخرى" category completely;
            # skipped here, sync hides existing rows as missing.
            if platform == "خدمات أخرى":
                continue
            if "مجاني" in str(item.get("name") or ""):
                continue
            desc = str(item.get("description") or "").strip()
            limits = []
            if item.get("min") is not None:
                limits.append(f"الحد الأدنى: {item.get('min')}")
            if item.get("max") is not None:
                limits.append(f"الحد الأقصى: {item.get('max')}")
            limits.append("السعر لكل 1000")
            desc = (desc + "\n" if desc else "") + "، ".join(limits)
            out.append(self._make_product(
                f"smm-{sid}",
                str(item.get("name") or f"خدمة زيادة متابعين ومشاهدات {sid}"),
                item.get("price_per_1000_usd") or 0,
                999999,  # service, sold on demand
                ["زيادة متابعين ومشاهدات", platform],
                description=desc,
                raw=dict(item),
            ))

        # --- Telegram accounts: حسابات تيليجرام جاهزة / {country} ---
        for item in catalog.get("telegram_accounts") or []:
            if not isinstance(item, dict):
                continue
            code = item.get("country_code")
            if not code:
                continue
            country = str(item.get("country_name") or code)
            flag = self._flag_emoji(code, country)
            display = f"{flag} {country}" if flag else country
            available = item.get("available")
            out.append(self._make_product(
                f"tg-{code}",
                display,
                item.get("price_usd") or 0,
                available if isinstance(available, int) else 0,
                ["حسابات تيليجرام جاهزة"],
                description=f"حساب تيليجرام جاهز - {display}",
                raw=dict(item),
            ))

        # --- Stars / Premium / TON variants (quote-priced) ---
        for item in catalog.get("telegram_store") or []:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").lower()
            variant = self._STORE_VARIANTS.get(kind)
            if variant is None:
                continue
            param, values, folder, template = variant
            for value in values:
                raw = dict(item)
                raw.update({"kind": kind, "quote_param": param,
                            "quote_value": value})
                out.append(self._make_product(
                    f"store-{kind}-{value}",
                    template.format(v=value),
                    0,  # filled from the supplier quote
                    999999,
                    ["خدمات تيليجرام", folder],
                    raw=raw,
                ))

        # --- Digital products: منتجات رقمية / {app} ---
        for item in catalog.get("digital_products") or []:
            if not isinstance(item, dict):
                continue
            pid = item.get("product_id")
            if pid is None:
                continue
            name = str(item.get("name") or f"منتج رقمي {pid}")
            app = self._digital_app(name)
            folder_path = ["منتجات رقمية"] + ([app] if app else [])
            stock = item.get("stock")
            # Docs: digital_products lists only purchasable items.
            # Live 2026-12-27: 24 of 55 carry stock=None with
            # quantities=[1] and a price (on-demand supply); treating
            # None as 0 hid them as out of stock. Only an explicit
            # integer stock (incl. 0) is a real stock limit.
            out.append(self._make_product(
                f"digital-{pid}",
                name,
                item.get("price_usd") or 0,
                stock if isinstance(stock, int) else 999999,
                folder_path,
                description=str(item.get("description") or ""),
                raw=dict(item),
            ))

        # --- Ready WhatsApp numbers (live 2026-12-27: 9 offers,
        # previously never fetched). Purchase action store_order
        # stays in raw; admin fulfilment until autobuy is wired.
        for item in catalog.get("ready_whatsapp") or []:
            if not isinstance(item, dict):
                continue
            pid = item.get("product_id") or item.get("id")
            if pid is None:
                continue
            country = str(item.get("country") or "").strip()
            name = str(item.get("name") or "رقم واتساب جاهز")
            if country and country not in name:
                name = f"{name} - {country}"
            stock = item.get("stock")
            out.append(self._make_product(
                f"wa-ready-{pid}",
                name,
                item.get("price_usd") or item.get("price") or 0,
                stock if isinstance(stock, int) else 0,
                ["أرقام واتساب جاهزة"],
                description=str(item.get("purchase_terms") or ""),
                raw=dict(item),
            ))

        # --- Games: الألعاب / {game} ---
        for item in catalog.get("games") or []:
            if not isinstance(item, dict):
                continue
            sid = item.get("service_id")
            if sid is None:
                continue
            game = self._clean_folder_name(
                item.get("category_name") or item.get("category"), "ألعاب أخرى",
            )
            required = item.get("required_fields")
            desc = ""
            if isinstance(required, list) and required:
                # v91: fields arrive as dicts {name, label}; show the
                # label, never the raw dict repr, to customers.
                _labels = []
                for r in required:
                    if isinstance(r, dict):
                        _labels.append(str(r.get("label") or r.get("name") or ""))
                    else:
                        _labels.append(str(r))
                desc = "الحقول المطلوبة: " + "، ".join(
                    x for x in _labels if x)
            out.append(self._make_product(
                f"game-{sid}",
                str(item.get("name") or f"خدمة لعبة {sid}"),
                item.get("price_usd") or 0,
                999999,  # charged on demand
                ["الألعاب", game],
                description=desc,
                raw=dict(item),
            ))
        return out

    # Seconds to keep retrying a partial SMS catalog before giving up
    # and preserving the platforms already stored.
    _SMS_RETRY_BUDGET = 120  # v82: was 120; shorter partial retry, existing preserved

    async def _apply_store_quotes(self, products: list[dict]) -> None:
        """Price every Stars/Premium/TON variant from the supplier
        quote. A failed variant keeps price 0 and stays quiet; it
        never breaks the sync. Never a manual price."""
        if not self._quote_url or not self._session:
            return
        for product in products:
            raw = product.get("raw") or {}
            kind = raw.get("kind")
            param = raw.get("quote_param")
            value = raw.get("quote_value")
            if not kind or not param or value is None:
                continue
            url = f"{self._quote_url}&kind={kind}&{param}={value}"
            try:
                data = await self._get_json(url)
            except Exception as e:
                logger.warning("Bot Rise quote failed for %s: %s", product.get("id"), e)
                continue
            price = self._quote_price(data)
            logger.debug(
                "Bot Rise quote %s %s=%s -> price=%s",
                kind, param, value, price,
            )
            if price and price > 0:
                product["price"] = price

    @staticmethod
    def _quote_price(data: Any) -> float:
        """Extract a USD price from a quote response, shape-tolerant."""
        keys = ("price_usd", "total_usd", "amount_usd", "cost_usd",
                "price", "total", "cost")
        candidates = [data]
        if isinstance(data, dict):
            candidates.extend(v for v in data.values() if isinstance(v, dict))
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            for key in keys:
                value = cand.get(key)
                if isinstance(value, (int, float)) and value > 0:
                    return float(value)
        return 0

    async def _sms_products(self) -> list[dict]:
        """SMS activation numbers. Never breaks the main sync."""
        if not self._sms_url or not self._session:
            return []
        # The SMS catalog is chronically partial (live 2026-12-11:
        # 21 of 41 services after the full retry budget), and each
        # partial response carries a different subset. Union every
        # response by service_code (newest wins) instead of keeping
        # only the last one, so coverage climbs toward the full 41.
        # sms_partial stays True unless a response says complete, so
        # the sync keeps preserving platforms we still have not seen.
        merged: dict = {}
        data: Any = None
        try:
            data = await self._get_json(self._sms_url)
            waited = 0
            while True:
                self._sms_merge(merged, data)
                meta = data.get("catalog") if isinstance(data, dict) else None
                partial = isinstance(meta, dict) and meta.get("complete") is False
                self.sms_partial = partial
                if not partial or waited >= self._SMS_RETRY_BUDGET:
                    break
                wait = meta.get("retry_after_seconds") or 5
                try:
                    wait = max(1, min(int(wait), 30))
                except (TypeError, ValueError):
                    wait = 5
                logger.info("Bot Rise SMS catalog partial; retrying in %ss", wait)
                await asyncio.sleep(wait)
                waited += wait
                retry = await self._get_json(self._sms_url)
                if isinstance(retry, (dict, list)):
                    data = retry
            if self.sms_partial:
                logger.warning(
                    "Bot Rise SMS catalog still partial after %ss; "
                    "existing activation numbers will be preserved", waited,
                )
        except Exception as e:
            if not merged:
                logger.warning("Bot Rise SMS fetch failed: %s", e)
                return []
            # Keep whatever the partial responses gave us.
            self.sms_partial = True
            logger.warning(
                "Bot Rise SMS fetch failed mid-retry (%s); "
                "using %d merged services", e, len(merged),
            )

        services = list(merged.values())
        del merged, data
        gc.collect()
        logger.info(
            "Bot Rise SMS returned %d services after union merge",
            len(services),
        )
        # Embedded country lists are truncated too (live: first
        # service carried 6 countries), so fetch each platform's
        # full country list from getCountries, falling back to the
        # embedded list per service on any failure.
        countries_by_code, fetched_n, embedded_n = (
            await self._fetch_sms_countries(services)
        )
        out: list[dict] = []
        for item in services:
            code = (
                item.get("service") or item.get("code")
                or item.get("service_code") or item.get("id")
            )
            if not code:
                continue
            name = str(item.get("name") or item.get("service_name") or code)
            countries = countries_by_code.get(str(code)) or []
            if not countries:
                # No per-country list: keep the legacy platform
                # product so the platform does not vanish.
                price, stock = self._sms_price_stock(item)
                out.append(self._make_product(
                    f"sms-{code}",
                    f"رقم تفعيل {name}",
                    price,
                    stock if isinstance(stock, int) and stock > 0 else 999999,
                    ["أرقام التفعيل"],
                    raw=dict(item),
                ))
                continue
            # One country can carry several price tiers (supplier
            # bot: مصر واتساب = سيرفر 1..4 at different prices).
            # 2026-12-26 (user decision): offers of one country with
            # the same price AND the same description are ONE card
            # for the customer, quantity summed across its servers;
            # the individual servers stay in raw data for manual
            # purchase at the supplier. A real description
            # difference keeps its own card even at the same price.
            # Quantity is never part of the grouping key (it changes
            # every sync). Identity is the group price rank, stable
            # across syncs; the rotating server hash stays in raw
            # data only, never in the id or the name.
            by_country: dict = {}
            for entry in countries:
                by_country.setdefault(entry["code"], []).append(entry)
            for ccode, offers in by_country.items():
                groups: dict = {}
                for entry in offers:
                    key = (
                        round(float(entry["price"] or 0), 6),
                        self._sms_offer_desc_key(entry),
                    )
                    groups.setdefault(key, []).append(entry)
                ordered = sorted(
                    groups.values(),
                    key=lambda g: (
                        float(g[0]["price"] or 0),
                        self._sms_offer_desc_key(g[0]),
                        g[0]["name"],
                    ),
                )
                for rank, group in enumerate(ordered, 1):
                    entry = group[0]
                    stocks = [int(e["stock"] or 0) for e in group]
                    stock = (
                        999999 if any(v >= 999999 for v in stocks)
                        else sum(stocks)
                    )
                    desc_text = self._sms_offer_desc_text(entry)
                    if len(ordered) == 1:
                        pid = f"sms-{code}-{ccode}"
                        card_name = entry["name"]
                        folder = ["أرقام التفعيل", name]
                        description = (
                            f"رقم تفعيل {name} - {entry['name']}"
                        )
                    else:
                        label = f"سيرفر {rank}"
                        pid = f"sms-{code}-{ccode}-srv{rank}"
                        card_name = f"{entry['name']} - {label}"
                        folder = ["أرقام التفعيل", name, entry["name"]]
                        description = (
                            f"رقم تفعيل {name} - {entry['name']}"
                            f" - {label}"
                        )
                    if desc_text:
                        description = f"{description} - {desc_text}"
                    out.append(self._make_product(
                        pid,
                        card_name,
                        entry["price"],
                        stock,
                        folder,
                        description=description,
                        raw={
                            "service_code": code,
                            "service_name": name,
                            "country": entry["raw"],
                            "tier_rank": rank,
                            "merged_servers": len(group),
                            "offers": [
                                {
                                    "server": e.get("server"),
                                    "server_number": e.get(
                                        "server_number"),
                                    "price": e["price"],
                                    "stock": e["stock"],
                                }
                                for e in group
                            ],
                        },
                    ))
        _svc_n = len(services)
        del services, countries_by_code
        gc.collect()
        logger.info(
            "Bot Rise SMS summary: %d services merged, countries via "
            "getCountries=%d embedded=%d, %d SMS products, partial=%s",
            _svc_n, fetched_n, embedded_n, len(out),
            self.sms_partial,
        )
        return out

    @staticmethod
    def _sms_service_code(item: dict) -> Any:
        return (
            item.get("service") or item.get("code")
            or item.get("service_code") or item.get("id")
        )

    # Raw fields that make two same-price offers genuinely
    # different for the customer (duration, success rate, reuse).
    # Server id, stock and country name are deliberately absent:
    # they differ between merged servers by definition.
    _SMS_DESC_FIELDS = (
        "description", "desc", "note", "notes", "terms", "info",
        "details", "success_rate", "rate", "duration", "validity",
        "reuse", "reusable", "quality",
    )

    @classmethod
    def _sms_offer_desc_text(cls, entry: dict) -> str:
        raw = entry.get("raw") if isinstance(entry, dict) else None
        if not isinstance(raw, dict):
            return ""
        parts = []
        for field in cls._SMS_DESC_FIELDS:
            value = raw.get(field)
            if value is None or str(value).strip() == "":
                continue
            parts.append(str(value).strip())
        return " - ".join(parts)

    @classmethod
    def _sms_offer_desc_key(cls, entry: dict) -> str:
        return re.sub(
            r"\s+", " ", cls._sms_offer_desc_text(entry)
        ).strip().lower()

    @classmethod
    def _sms_merge(cls, merged: dict, data: Any) -> None:
        """Union one getServices response into merged (newest wins).

        Country lists are unioned too, so a newer response with a
        shorter embedded list never drops countries an older
        response already gave us.
        """
        for item in cls._sms_services(data):
            code = cls._sms_service_code(item)
            if not code:
                continue
            code = str(code)
            prev = merged.get(code)
            if (
                isinstance(prev, dict)
                and isinstance(prev.get("countries"), list)
                and isinstance(item.get("countries"), list)
            ):
                by_country: dict = {}
                for entry in prev["countries"] + item["countries"]:
                    if not isinstance(entry, dict):
                        continue
                    ckey = (
                        entry.get("country_code") or entry.get("code")
                        or entry.get("country") or entry.get("id")
                    )
                    if ckey is not None:
                        # Key by offer, not country alone: one
                        # country can hold several price tiers
                        # (servers) and none may be dropped.
                        offer = (
                            entry.get("server_id")
                            or entry.get("server")
                            or entry.get("provider_id")
                            or entry.get("provider")
                            or entry.get("offer_id")
                            or entry.get("price_usd")
                            or entry.get("price")
                            or ""
                        )
                        by_country[f"{ckey}|{offer}"] = entry
                item = dict(item)
                item["countries"] = list(by_country.values())
            merged[code] = item

    @staticmethod
    def _sms_country_entries(data: Any) -> list[dict]:
        """Extract raw country entries from a getCountries response.

        Shape-tolerant: a bare list, or a dict wrapping the list
        under countries/data/services/items/result, list- or
        code-keyed, or a service object carrying countries.
        """
        if isinstance(data, list):
            return [i for i in data if isinstance(i, dict)]
        if not isinstance(data, dict):
            return []
        if data.get("country_code") or data.get("code"):
            return [data]
        for key in ("countries", "data", "services", "items", "result"):
            value = data.get(key)
            if isinstance(value, list):
                return [i for i in value if isinstance(i, dict)]
            if isinstance(value, dict):
                out = []
                for ckey, entry in value.items():
                    if isinstance(entry, dict):
                        merged_entry = dict(entry)
                        merged_entry.setdefault("country_code", ckey)
                        out.append(merged_entry)
                if out:
                    return out
        service = data.get("service")
        if isinstance(service, dict):
            return BotRiseClient._sms_country_entries(service)
        return []

    async def _fetch_sms_countries(
        self, services: list[dict]
    ) -> tuple[dict, int, int]:
        """COMPLETE country/offer list per service via getCountries.

        Live-verified 2026-12-27: the default view is a truncated
        summary (tg=10, fb=6 countries) — that truncation is why
        most platforms showed only ~6 cards. The full list needs
        ``view=servers`` AND following ``next_offset`` until null
        (tg: 63 -> +177 -> +98 = 338 offers). Every page is merged
        and deduped; a page failing after retries marks the SMS
        catalog partial so the sync preserves existing products
        instead of deleting what we failed to fetch.
        Requests are paced under the supplier 45/min account limit.
        """
        result: dict = {}
        fetched = 0
        embedded = 0
        if self._sms_countries_url and services:
            semaphore = asyncio.Semaphore(2)
            pace_lock = asyncio.Lock()
            last_start = [0.0]

            async def _paced_get(url: str):
                # >=1.4s between request starts: <=42/min.
                async with pace_lock:
                    now = asyncio.get_event_loop().time()
                    wait = last_start[0] + 1.4 - now
                    if wait > 0:
                        await asyncio.sleep(wait)
                    last_start[0] = asyncio.get_event_loop().time()
                last_err = None
                for attempt in range(3):
                    try:
                        return await self._get_json(url)
                    except Exception as e:  # 429/5xx/network: retry
                        last_err = e
                        if attempt < 2:
                            await asyncio.sleep(5 * (attempt + 1))
                raise last_err

            async def _one(item: dict):
                code = self._sms_service_code(item)
                if not code:
                    return None
                entries: list[dict] = []
                seen: set = set()
                offset: Any = 0
                complete = False
                async with semaphore:
                    for _page in range(40):  # hard loop cap
                        url = (
                            f"{self._sms_countries_url}"
                            f"&service={quote(str(code), safe='')}"
                            f"&view=servers&offset={offset}"
                        )
                        try:
                            payload = await _paced_get(url)
                        except Exception as e:
                            logger.warning(
                                "Bot Rise getCountries %s offset=%s "
                                "failed after retries: %s",
                                code, offset, e,
                            )
                            break
                        for entry in self._sms_country_entries(payload):
                            key = (
                                str(entry.get("country_code")
                                    or entry.get("code") or ""),
                                str(entry.get("server_id")
                                    or entry.get("server") or ""),
                                str(entry.get("price_usd")
                                    or entry.get("price") or ""),
                            )
                            if key not in seen:
                                seen.add(key)
                                entries.append(entry)
                        nxt = (payload.get("next_offset")
                               if isinstance(payload, dict) else None)
                        if nxt is None:
                            complete = True
                            break
                        offset = nxt
                if entries and not complete:
                    # Fetched pages are real but incomplete: use
                    # them, and flag partial so nothing existing
                    # is hidden/deleted for missing pages.
                    self.sms_partial = True
                parsed = self._sms_countries({"countries": entries})
                return (str(code), parsed or None, len(entries))

            outcomes = await asyncio.gather(
                *(_one(item) for item in services),
                return_exceptions=True,
            )
            for outcome in outcomes:
                if isinstance(outcome, Exception) or not outcome:
                    continue
                code, parsed, _n = outcome
                if parsed:
                    result[code] = parsed
                    fetched += 1
        for item in services:
            code = self._sms_service_code(item)
            if code and str(code) not in result:
                result[str(code)] = self._sms_countries(item)
                embedded += 1
                self.sms_partial = True
        return result, fetched, embedded

    @staticmethod
    def _sms_countries(item: dict) -> list[dict]:
        """Parse the per-country list of one SMS platform.

        Field names vary, so parse tolerantly. Entries without a
        country code are dropped. Duplicate country codes are price
        tiers (servers) and are all kept, in response order.
        """
        out: list[dict] = []
        countries = item.get("countries")
        if not isinstance(countries, list):
            return out
        for entry in countries:
            if not isinstance(entry, dict):
                continue
            code = (
                entry.get("code") or entry.get("country_code")
                or entry.get("country") or entry.get("id")
            )
            if code is None or str(code).strip() == "":
                continue
            code = str(code).strip()
            name = str(
                entry.get("name") or entry.get("country_name") or code
            )
            price = 0
            for key in ("price_usd", "price", "cost", "min_price", "amount"):
                value = entry.get(key)
                if isinstance(value, (int, float)) and value > 0:
                    price = float(value)
                    break
            stock = None
            for key in ("count", "stock", "available", "quantity"):
                value = entry.get(key)
                if isinstance(value, int) and value >= 0:
                    stock = value
                    break
            server = None
            for key in (
                "server_id", "server", "provider_id", "provider",
                "offer_id",
            ):
                value = entry.get(key)
                if value is not None and str(value).strip() != "":
                    server = str(value).strip()
                    break
            if server is None:
                # An id distinct from the country code is an offer
                # id; an id equal to it is just the code again.
                raw_id = entry.get("id")
                if (
                    raw_id is not None
                    and str(raw_id).strip() not in ("", code)
                ):
                    server = str(raw_id).strip()
            # v74: supplier server number for display naming;
            # server_id itself is an opaque hash (srv_...) and
            # must never reach the product name.
            server_number = None
            for key in ("server_number", "server_no",
                        "server_index"):
                value = entry.get(key)
                try:
                    num = int(str(value).strip())
                except (TypeError, ValueError):
                    continue
                if num > 0:
                    server_number = num
                    break
            out.append({
                "code": code,
                "name": name,
                "server": server,
                "server_number": server_number,
                "price": price,
                # Unknown availability is not zero availability.
                "stock": stock if stock is not None else 999999,
                "raw": dict(entry),
            })
        return out

    @staticmethod
    def _sms_offer_slug(server: Any) -> str:
        """URL/id-safe slug for a tier server label ('' if none)."""
        if not server:
            return ""
        slug = re.sub(r"[^0-9A-Za-z_-]+", "-", str(server)).strip("-")
        return slug[:40]

    @staticmethod
    def _sms_price_stock(item: dict) -> tuple:
        """Price/stock for one SMS platform.

        The service item has no top-level price; each entry in its
        per-country list carries one. Use the cheapest country price as
        the product price and the summed availability as stock.
        """
        prices: list[float] = []
        total_stock = 0
        countries = item.get("countries")
        if isinstance(countries, list):
            for entry in countries:
                if not isinstance(entry, dict):
                    continue
                for key in ("price_usd", "price", "cost", "min_price", "amount"):
                    value = entry.get(key)
                    if isinstance(value, (int, float)) and value > 0:
                        prices.append(float(value))
                        break
                for key in ("count", "stock", "available", "quantity"):
                    value = entry.get(key)
                    if isinstance(value, int) and value > 0:
                        total_stock += value
                        break
        if prices:
            price = min(prices)
        else:
            price = (
                item.get("price_usd") or item.get("price")
                or item.get("min_price") or 0
            )
        if total_stock > 0:
            stock = total_stock
        else:
            stock = item.get("count") or item.get("stock") or item.get("available")
        return price, stock

    @staticmethod
    def _sms_services(data: Any) -> list[dict]:
        """Extract the service list whether it is a list or code-keyed."""
        if isinstance(data, list):
            return [i for i in data if isinstance(i, dict)]
        if not isinstance(data, dict):
            return []
        services = data.get("services")
        if isinstance(services, list):
            return [i for i in services if isinstance(i, dict)]
        if isinstance(services, dict):
            out = []
            for code, item in services.items():
                if isinstance(item, dict):
                    merged = dict(item)
                    merged.setdefault("service", code)
                    out.append(merged)
            return out
        return []

    @staticmethod
    def _readable_category(item: dict) -> str:
        """Boost category, hiding supplier hash ids behind a label."""
        raw = str(item.get("category_name") or item.get("category") or "").strip()
        if not raw:
            return "زيادة متابعين ومشاهدات"
        # Hash-like ids (long hex, no spaces) are not customer-facing.
        if len(raw) >= 12 and " " not in raw and all(
            ch in "0123456789abcdefABCDEF" for ch in raw
        ):
            return "زيادة متابعين ومشاهدات"
        return raw

    @staticmethod
    def _describe_catalog(catalog: Any) -> str:
        """Structure summary for the folder design (no prices/tokens).

        Per top-level section: count, first-item field names, and the
        distinct folder-ish values (category_name / category / type /
        kind) so the folder tree can be built from real fields.
        """
        if not isinstance(catalog, dict):
            return f"top-level={type(catalog).__name__}"
        parts = []
        for key in sorted(catalog.keys()):
            value = catalog[key]
            if isinstance(value, list):
                sub = ""
                dicts = [i for i in value if isinstance(i, dict)]
                if dicts:
                    sub = f" keys={sorted(dicts[0].keys())}"
                    for field in ("category_name", "category", "type", "kind"):
                        vals = sorted({
                            str(i.get(field)) for i in dicts
                            if i.get(field) not in (None, "")
                        })
                        if vals:
                            shown = vals[:25]
                            sub += f" {field}[{len(vals)}]={shown}"
                parts.append(f"{key}=list len={len(value)}{sub}")
            elif isinstance(value, dict):
                parts.append(f"{key}=dict keys={sorted(value.keys())}")
            else:
                parts.append(f"{key}={type(value).__name__}")
        return "; ".join(parts)

    @staticmethod
    def _describe_sms(data: Any) -> str:
        """Structure summary for the log (keys/counts only, no values)."""
        if isinstance(data, list):
            return f"top-level=list len={len(data)}"
        if not isinstance(data, dict):
            return f"top-level={type(data).__name__}"
        parts = []
        for key in sorted(data.keys()):
            value = data[key]
            if isinstance(value, list):
                sub = ""
                if value and isinstance(value[0], dict):
                    sub = f" first-item keys={sorted(value[0].keys())}"
                    countries = value[0].get("countries")
                    if isinstance(countries, list) and countries and isinstance(countries[0], dict):
                        sub += f" countries len={len(countries)} first keys={sorted(countries[0].keys())}"
                parts.append(f"{key}=list len={len(value)}{sub}")
            elif isinstance(value, dict):
                parts.append(f"{key}=dict keys={sorted(value.keys())}")
            else:
                parts.append(f"{key}={type(value).__name__}")
        return "top-level=dict " + "; ".join(parts)
