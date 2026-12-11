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
import logging
from typing import Any, Optional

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
        self._quote_url = (
            f"{origin}/Ayma/api/v2/index.php?action=telegram_store_quote"
            if origin else ""
        )
        # True when the last SMS catalog stayed partial after retries;
        # the sync then preserves existing sms-* products.
        self.sms_partial = False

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
        try:
            async with self._session.get(url) as resp:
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
        logger.info(
            "Bot Rise catalog structure: %s",
            self._describe_catalog(catalog),
        )
        products = self._from_catalog(catalog)
        await self._apply_store_quotes(products)
        sms = await self._sms_products()
        products.extend(sms)
        logger.info(
            "Bot Rise returned %d products (%d catalog + %d SMS)",
            len(products), len(products) - len(sms), len(sms),
        )
        return products

    def _from_catalog(self, catalog: Any) -> list[dict]:
        out: list[dict] = []
        if not isinstance(catalog, dict):
            logger.warning("Bot Rise catalog is not an object: %s", type(catalog).__name__)
            return out

        # --- Boost services ---
        for item in catalog.get("smm") or []:
            if not isinstance(item, dict):
                continue
            sid = item.get("service_id")
            if sid is None:
                continue
            out.append({
                "id": f"smm-{sid}",
                "name": str(item.get("name") or f"خدمة رشق {sid}"),
                "price": item.get("price_per_1000_usd") or 0,
                "stock": 999999,  # service, sold on demand
                "description": str(item.get("description") or ""),
                "image_url": "",
                "category": self._readable_category(item),
                "emoji": "",
                "raw": dict(item),
            })

        # --- Telegram accounts (one per country) ---
        for item in catalog.get("telegram_accounts") or []:
            if not isinstance(item, dict):
                continue
            code = item.get("country_code")
            if not code:
                continue
            country = str(item.get("country_name") or code)
            available = item.get("available")
            out.append({
                "id": f"tg-{code}",
                "name": f"حساب تليجرام - {country}",
                "price": item.get("price_usd") or 0,
                "stock": available if isinstance(available, int) else 0,
                "description": "",
                "image_url": "",
                "category": "حسابات تليجرام",
                "emoji": "",
                "raw": dict(item),
            })

        # --- Stars / Premium / TON (quote-based, no catalog price) ---
        for item in catalog.get("telegram_store") or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind") or item.get("product_id")
            if kind is None:
                continue
            out.append({
                "id": f"store-{kind}",
                "name": str(item.get("name") or f"Telegram {kind}"),
                "price": 0,
                "stock": 999999,
                "description": "",
                "image_url": "",
                "category": "نجوم وبريميوم",
                "emoji": "",
                "raw": dict(item),
            })
        return out

    # Seconds to keep retrying a partial SMS catalog before giving up
    # and preserving the platforms already stored.
    _SMS_RETRY_BUDGET = 120

    # Default sizes quoted for Stars/Premium/TON: kind -> (param, value, label)
    _STORE_DEFAULTS = {
        "stars": ("amount", 100, "100 نجمة"),
        "premium": ("duration", 3, "3 شهور"),
        "ton": ("amount", 1, "1 TON"),
    }

    async def _apply_store_quotes(self, products: list[dict]) -> None:
        """Price Stars/Premium/TON from the supplier quote. Never breaks sync."""
        if not self._quote_url or not self._session:
            return
        for product in products:
            pid = str(product.get("id") or "")
            if not pid.startswith("store-"):
                continue
            kind = pid[len("store-"):]
            default = self._STORE_DEFAULTS.get(kind.lower())
            if not default:
                continue
            param, value, label = default
            url = f"{self._quote_url}&kind={kind.lower()}&{param}={value}"
            try:
                data = await self._get_json(url)
            except Exception as e:
                logger.warning("Bot Rise quote failed for %s: %s", kind, e)
                continue
            price = self._quote_price(data)
            logger.info(
                "Bot Rise quote %s %s=%s -> price=%s (structure: %s)",
                kind, param, value, price, self._describe_sms(data),
            )
            if price and price > 0:
                product["price"] = price
                if label not in product["name"]:
                    product["name"] = f"{product['name']} - {label}"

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
        try:
            data = await self._get_json(self._sms_url)
            # The SMS catalog can be partial while it refreshes; the docs
            # say to retry after retry_after_seconds for the full list
            # and to merge only after a complete catalog. Retry within a
            # time budget so the platform list completes instead of
            # flapping between syncs (platforms appearing and vanishing).
            waited = 0
            while True:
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
                if isinstance(retry, dict):
                    data = retry
            if self.sms_partial:
                logger.warning(
                    "Bot Rise SMS catalog still partial after %ss; "
                    "existing activation numbers will be preserved", waited,
                )
        except Exception as e:
            logger.warning("Bot Rise SMS fetch failed: %s", e)
            return []

        services = self._sms_services(data)
        logger.info(
            "Bot Rise SMS returned %d services (structure: %s)",
            len(services), self._describe_sms(data),
        )
        out: list[dict] = []
        for item in services:
            code = (
                item.get("service") or item.get("code")
                or item.get("service_code") or item.get("id")
            )
            if not code:
                continue
            name = item.get("name") or item.get("service_name") or code
            price, stock = self._sms_price_stock(item)
            out.append({
                "id": f"sms-{code}",
                "name": f"رقم تفعيل {name}",
                "price": price,
                "stock": stock if isinstance(stock, int) and stock > 0 else 999999,
                "description": "",
                "image_url": "",
                "category": "أرقام التفعيل",
                "emoji": "",
                "raw": dict(item),
            })
        return out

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
            return "خدمات الرشق"
        # Hash-like ids (long hex, no spaces) are not customer-facing.
        if len(raw) >= 12 and " " not in raw and all(
            ch in "0123456789abcdefABCDEF" for ch in raw
        ):
            return "خدمات الرشق"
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
