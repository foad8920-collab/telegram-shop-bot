"""Bot Rise supplier client (dedicated, like StackVault and Pandora).

Bot Rise (vnvccv.shop) is not a plain product list: it sells four
sections with different endpoints and field shapes, so it gets its own
client instead of the generic one.

Sections sold (and only these):
- Boost services (smm) from the catalog.
- Telegram accounts (one per country) from the catalog.
- Stars / Premium / TON (telegram_store) from the catalog. These have
  no fixed catalog price (quote-based), so price is 0 here and the
  selling price is set manually in the admin panel, where the sync
  preserves a manual price.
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
        products = self._from_catalog(catalog)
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
                "category": str(
                    item.get("category") or item.get("category_name") or "خدمات الرشق"
                ),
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

    async def _sms_products(self) -> list[dict]:
        """SMS activation numbers. Never breaks the main sync."""
        if not self._sms_url or not self._session:
            return []
        try:
            data = await self._get_json(self._sms_url)
            # The SMS catalog can be partial while it refreshes; the docs
            # say to retry after retry_after_seconds for the full list.
            meta = data.get("catalog") if isinstance(data, dict) else None
            if isinstance(meta, dict) and meta.get("complete") is False:
                wait = meta.get("retry_after_seconds") or 5
                try:
                    wait = max(1, min(int(wait), 30))
                except (TypeError, ValueError):
                    wait = 5
                logger.info("Bot Rise SMS catalog partial; retrying in %ss", wait)
                await asyncio.sleep(wait)
                retry = await self._get_json(self._sms_url)
                if isinstance(retry, dict):
                    data = retry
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
            price = (
                item.get("price_usd") or item.get("price")
                or item.get("min_price") or 0
            )
            stock = item.get("count") or item.get("stock") or item.get("available")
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
                parts.append(f"{key}=list len={len(value)}{sub}")
            elif isinstance(value, dict):
                parts.append(f"{key}=dict keys={sorted(value.keys())}")
            else:
                parts.append(f"{key}={type(value).__name__}")
        return "top-level=dict " + "; ".join(parts)
