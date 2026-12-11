"""Generic supplier client - works with any REST API.

Supports common response shapes:
- Direct list: [ {...}, {...} ]
- Wrapped: {"data": [...]}, {"products": [...]}, {"items": [...]}, {"result": [...]}
- Nested: {"data": {"products": [...]}}

And common field names for products.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

import aiohttp

logger = logging.getLogger(__name__)


class GenericSupplierError(RuntimeError):
    """Raised when a generic supplier API call fails."""


class GenericSupplierClient:
    """Universal client for suppliers without a dedicated class."""

    # Possible response keys containing the product list
    PRODUCTS_KEYS = ("products", "data", "items", "result", "list", "goods", "catalog", "services")

    # Possible field names for product attributes
    ID_KEYS = ("id", "product_id", "external_id", "sku", "code")
    NAME_KEYS = ("name", "title", "product_name", "label", "service", "service_name", "country_name")
    PRICE_KEYS = ("price_usd", "price", "cost", "cost_price", "unit_price", "base_price", "supplier_price", "price_per_1000_usd")
    STOCK_KEYS = ("stock", "quantity", "available_stock", "available", "count", "remaining", "qty", "inventory")
    DESC_KEYS = ("description", "desc", "details", "info", "summary")
    IMAGE_KEYS = ("image", "image_url", "photo", "thumbnail", "picture", "img")
    CATEGORY_KEYS = ("category", "category_name", "group", "type", "section")
    EMOJI_KEYS = ("emoji", "icon", "symbol", "badge")

    _timeout = aiohttp.ClientTimeout(total=30)

    def __init__(self, api_url: str, api_key: str = "") -> None:
        self.api_url = (api_url or "").rstrip("/")
        self.api_key = api_key or ""
        self._session: Optional[aiohttp.ClientSession] = None

    async def __aenter__(self) -> "GenericSupplierClient":
        headers = {"Accept": "application/json"}
        if self.api_key:
            # Provide common auth header variants for various APIs
            headers["Authorization"] = f"Bearer {self.api_key}"
            headers["X-API-Key"] = self.api_key
            headers["X-Reseller-Key"] = self.api_key
            headers["api-key"] = self.api_key
            headers["apikey"] = self.api_key
        self._session = aiohttp.ClientSession(headers=headers, timeout=self._timeout)
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._session:
            await self._session.close()

    async def get_products(self) -> list[dict]:
        """Fetch and normalize products from the supplier API."""
        if not self.api_url:
            raise GenericSupplierError("API URL is empty")
        if not self._session:
            raise GenericSupplierError("Client not initialized")

        url = self.api_url
        if not url.endswith("/products") and "?" not in url:
            url = f"{url}/products"

        try:
            async with self._session.get(url) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise GenericSupplierError(
                        f"HTTP {resp.status}: {text[:200]}"
                    )
                payload = await resp.json()
        except aiohttp.ClientError as e:
            raise GenericSupplierError(f"Network error: {e}") from e
        except Exception as e:
            raise GenericSupplierError(f"Unexpected error: {e}") from e

        products = self._extract_products(payload)
        normalized = [self._normalize(p) for p in products if isinstance(p, dict)]
        # Bot Rise SMS numbers are not listed in the catalog itself; only
        # the endpoint is advertised. Fetch it (same auth) and merge.
        if isinstance(payload, dict):
            sms_extra = await self._fetch_sms_services(payload.get("sms"))
            if sms_extra:
                normalized.extend(
                    self._normalize(p) for p in sms_extra if isinstance(p, dict)
                )
        if not normalized:
            logger.warning("Generic supplier empty result from %s: %s", url, self._describe_payload(payload))
        logger.info("Generic supplier returned %d products from %s", len(normalized), url)
        return normalized

    async def _fetch_sms_services(self, sms: Any) -> list[dict]:
        """Fetch the SMS activation-number list advertised by a catalog.
        Returns [] on any failure (never breaks the main sync)."""
        if not isinstance(sms, dict) or not self._session:
            return []
        endpoint = (sms.get("endpoint") or "").strip()
        list_action = (sms.get("list_action") or "").strip() or "getServices"
        # The catalog's endpoint value 404s; use the documented SMS path
        # on the same host as the configured api_url.
        origin = self.api_url.split("/Ayma/")[0] if "/Ayma/" in self.api_url else ""
        if origin:
            url = f"{origin}/Ayma/api_sms.php"
        elif endpoint.startswith("http"):
            url = endpoint
        else:
            return []
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}action={list_action}"
        try:
            async with self._session.get(url) as resp:
                if resp.status != 200:
                    logger.warning("SMS list fetch failed: HTTP %s from %s", resp.status, url)
                    return []
                data = await resp.json()
        except Exception as e:
            logger.warning("SMS list fetch failed: %s", e)
            return []
        services = self._extract_products(data)
        logger.info("SMS list returned %d services from %s", len(services), url)
        return services

    @staticmethod
    def _describe_payload(payload: Any) -> str:
        """Summarise a response's structure (keys/counts only, no values)."""
        if isinstance(payload, list):
            head = ""
            if payload and isinstance(payload[0], dict):
                head = f" first-item keys={sorted(payload[0].keys())}"
            return f"top-level=list len={len(payload)}{head}"
        if not isinstance(payload, dict):
            return f"top-level={type(payload).__name__}"
        parts = []
        for key in sorted(payload.keys()):
            value = payload[key]
            if isinstance(value, dict):
                parts.append(f"{key}=dict keys={sorted(value.keys())}")
            elif isinstance(value, list):
                sub = ""
                if value and isinstance(value[0], dict):
                    sub = f" first-item keys={sorted(value[0].keys())}"
                parts.append(f"{key}=list len={len(value)}{sub}")
            else:
                parts.append(f"{key}={type(value).__name__}")
        return "top-level=dict " + "; ".join(parts)

    # --- Helpers ---

    @staticmethod
    def _flatten_section_lists(mapping: dict) -> list[dict]:
        """Collect every dict item from list values of a mapping (one
        level deep, plus lists nested inside a dict value). Used for a
        catalog that groups its sections as one list per section. Any
        section whose key contains "digital" is skipped: the store does
        not sell the supplier's digital-products subscriptions, only the
        other sections (activation numbers, Telegram accounts, stars,
        premium/TON, boost services, games, ...)."""
        out: list[dict] = []
        for key, value in mapping.items():
            if "digital" in str(key).lower():
                continue
            if isinstance(value, list):
                out.extend(item for item in value if isinstance(item, dict))
            elif isinstance(value, dict):
                for inner_key, inner in value.items():
                    if "digital" in str(inner_key).lower():
                        continue
                    if isinstance(inner, list):
                        out.extend(item for item in inner if isinstance(item, dict))
        return out

    def _extract_products(self, payload: Any) -> list[dict]:
        """Find the product list inside any common response shape."""
        if isinstance(payload, list):
            return payload
        if not isinstance(payload, dict):
            return []

        # Try each known key
        for key in self.PRODUCTS_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                for nested_key in self.PRODUCTS_KEYS:
                    nested = value.get(nested_key)
                    if isinstance(nested, list):
                        return nested

        # Bot Rise catalog: top-level sections. Flatten only the sections
        # the store sells (smm, telegram_accounts, telegram_store); skip
        # digital_products, games and ai_products.
        wanted = ("smm", "telegram_accounts", "telegram_store")
        out: list[dict] = []
        for key in wanted:
            value = payload.get(key)
            if isinstance(value, list):
                out.extend(item for item in value if isinstance(item, dict))
        if out:
            return out

        # Generic catalog shape: a dict of sections, each a list (or a dict
        # holding a list) of services/products. Flatten every list found one
        # level down so all sections become one product list.
        for value in payload.values():
            if isinstance(value, dict):
                flat = self._flatten_section_lists(value)
                if flat:
                    return flat
        return self._flatten_section_lists(payload)

    @staticmethod
    def _first(d: dict, keys: tuple) -> Any:
        for k in keys:
            if k in d and d[k] is not None:
                return d[k]
        return None

    def _normalize(self, product: dict) -> dict:
        """Normalize field names to match the bot's expected schema."""
        price = self._first(product, self.PRICE_KEYS) or 0
        stock = self._first(product, self.STOCK_KEYS)
        if stock is None:
            # Service-type items (SMM, telegram_store) carry no stock
            # field; they are sold on demand, not from inventory.
            stock = 999999 if ("service_id" in product or "purchase_action" in product) else 0
        stock = stock or 0
        # نسخة من البيانات الخام لإضافة معلومات إضافية
        raw_copy = dict(product)

        emoji = self._first(product, self.EMOJI_KEYS)
        if emoji:
            raw_copy["_bot_emoji"] = str(emoji)

        return {
            "id": str(self._first(product, self.ID_KEYS) or ""),
            "name": str(self._first(product, self.NAME_KEYS) or "Unknown"),
            "price": price,
            "stock": stock,
            "description": str(self._first(product, self.DESC_KEYS) or ""),
            "image_url": str(self._first(product, self.IMAGE_KEYS) or ""),
            "category": str(self._first(product, self.CATEGORY_KEYS) or ""),
            "emoji": str(emoji or ""),
            "raw": raw_copy,
        }
