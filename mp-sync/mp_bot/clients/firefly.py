"""Async HTTP client for Firefly III API built on httpx.AsyncClient."""
from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from mp_bot.domain.money import decimal_to_cents

log = logging.getLogger(__name__)

_IDEMPOTENT_METHODS = frozenset({"GET", "PUT", "DELETE"})
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


class FireflyError(RuntimeError):
    """Raised when a Firefly III API call fails."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class AsyncFireflyClient:
    """Async Firefly III client with safe retries (never retries POST) and clean lifecycle."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 20.0,
        retries: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._retries = max(1, retries)
        self._client = httpx.AsyncClient(
            base_url=self.base,
            timeout=httpx.Timeout(timeout),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self, *, content_type: bool = False, accept: str = "application/vnd.api+json") -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": accept,
        }
        if content_type:
            headers["Content-Type"] = "application/json"
        return headers

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        method_upper = method.upper()
        max_attempts = self._retries if method_upper in _IDEMPOTENT_METHODS else 1
        last_exc: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                resp = await self._client.request(method_upper, path, **kwargs)
                if resp.status_code in _RETRYABLE_STATUSES and attempt < max_attempts:
                    delay = min(8.0, 0.8 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.25)
                    log.warning(
                        "Firefly %s %s -> %d (attempt %d/%d), retrying in %.1fs",
                        method_upper,
                        path,
                        resp.status_code,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                return resp
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt >= max_attempts:
                    break
                delay = min(8.0, 0.8 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.25)
                log.warning(
                    "Firefly %s %s network error (attempt %d/%d): %s",
                    method_upper,
                    path,
                    attempt,
                    max_attempts,
                    exc,
                )
                await asyncio.sleep(delay)

        raise FireflyError(f"{method_upper} {path} fallo tras retries: {last_exc}") from last_exc

    async def _get(
        self, path: str, *, params: dict[str, Any] | None = None, accept: str = "application/vnd.api+json"
    ) -> dict[str, Any]:
        r = await self._request("GET", path, headers=self._headers(accept=accept), params=params)
        if r.status_code >= 300:
            raise FireflyError(
                f"GET {path} -> {r.status_code}: {r.text[:300]}", status_code=r.status_code
            )
        return r.json()

    async def _post(
        self,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        params: dict[str, Any] | None = None,
        request_timeout: float | None = None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "headers": self._headers(content_type=payload is not None),
            "params": params,
        }
        if payload is not None:
            kwargs["json"] = payload
        if request_timeout is not None:
            kwargs["timeout"] = httpx.Timeout(request_timeout)
        r = await self._request("POST", path, **kwargs)
        if r.status_code >= 300:
            raise FireflyError(
                f"POST {path} -> {r.status_code}: {r.text[:400]}", status_code=r.status_code
            )
        if not r.content:
            return {}
        return r.json()

    async def _put(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        r = await self._request(
            "PUT", path, headers=self._headers(content_type=True), json=payload
        )
        if r.status_code >= 300:
            raise FireflyError(
                f"PUT {path} -> {r.status_code}: {r.text[:300]}", status_code=r.status_code
            )
        return r.json()

    async def _delete(self, path: str) -> None:
        r = await self._request("DELETE", path, headers=self._headers())
        if r.status_code not in (200, 204):
            raise FireflyError(
                f"DELETE {path} -> {r.status_code}: {r.text[:300]}", status_code=r.status_code
            )

    async def _paginate(self, path: str, *, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        page = 1
        query = dict(params or {})
        items: list[dict[str, Any]] = []
        while True:
            query["page"] = page
            data = await self._get(path, params=query)
            items.extend(data.get("data", []))
            meta = data.get("meta", {}).get("pagination", {})
            if page >= int(meta.get("total_pages", page)):
                break
            page += 1
        return items

    # ---------- accounts ----------
    async def list_asset_accounts(self) -> list[dict[str, Any]]:
        return await self._paginate("/api/v1/accounts", params={"type": "asset"})

    async def get_account(self, account_id: str | int) -> dict[str, Any] | None:
        r = await self._request("GET", f"/api/v1/accounts/{account_id}", headers=self._headers())
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise FireflyError(
                f"GET /api/v1/accounts/{account_id} -> {r.status_code}: {r.text[:300]}",
                status_code=r.status_code,
            )
        return r.json().get("data")

    # ---------- transactions ----------
    async def find_transaction_id_by_external_id(self, external_id: str) -> str | None:
        """Search Firefly by external_id and return the transaction group ID if found."""
        if not external_id:
            return None
        data = await self._get(
            "/api/v1/search/transactions",
            params={"query": f'external_id:"{external_id}"'},
            accept="application/json",
        )
        items = data.get("data", [])
        if not items:
            return None
        tx_id = str(items[0].get("id") or "").strip()
        return tx_id or None

    async def transaction_exists(self, external_id: str) -> bool:
        return (await self.find_transaction_id_by_external_id(external_id)) is not None

    async def find_duplicate(self, date: str, amount_cents: int, description: str) -> bool:
        """Check ±2 day window for matching amount AND compatible description/keywords."""
        date_obj = datetime.strptime(date[:10], "%Y-%m-%d")
        start = (date_obj - timedelta(days=2)).date().isoformat()
        end = (date_obj + timedelta(days=2)).date().isoformat()

        data = await self._get(
            "/api/v1/transactions",
            params={"start": start, "end": end, "limit": 100},
        )
        amount_cents_abs = abs(amount_cents)
        desc_lower = description.lower().strip()
        ignore = {
            "pago",
            "con",
            "qr",
            "transferencia",
            "enviada",
            "recibida",
            "de",
            "a",
            "por",
            "el",
            "la",
            "los",
            "las",
            "un",
            "una",
            "al",
            "del",
            "en",
            "y",
            "o",
            "para",
        }
        mp_words = {w for w in desc_lower.split() if len(w) > 3 and w not in ignore}

        candidates: list[str] = []
        for tx in data.get("data", []):
            for journal in tx.get("attributes", {}).get("transactions", []):
                ext_id = str(journal.get("external_id") or "").strip()
                if ext_id.startswith("mp-"):
                    continue
                try:
                    j_cents = decimal_to_cents(abs(Decimal(str(journal.get("amount", "0")))))
                except (ValueError, TypeError, InvalidOperation):
                    continue
                if j_cents != amount_cents_abs:
                    continue
                candidates.append((journal.get("description") or "").lower().strip())

        for j_desc in candidates:
            if not desc_lower or not j_desc:
                continue
            if desc_lower == j_desc or desc_lower in j_desc or j_desc in desc_lower:
                return True
            firefly_words = {w for w in j_desc.split() if len(w) > 3 and w not in ignore}
            if mp_words and (mp_words & firefly_words):
                return True
        return False

    async def create_transaction(self, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._post("/api/v1/transactions", payload)

    async def delete_transaction(self, group_id: str | int) -> None:
        await self._delete(f"/api/v1/transactions/{group_id}")

    async def search_transactions(self, query: str, limit: int = 200) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            data = await self._get(
                "/api/v1/search/transactions",
                params={"query": query, "page": page},
                accept="application/json",
            )
            out.extend(data.get("data", []))
            meta = data.get("meta", {}).get("pagination", {})
            if page >= int(meta.get("total_pages", page)) or len(out) >= limit:
                break
            page += 1
        return out[:limit]

    async def update_transaction_category(self, group_id: str | int, category_name: str) -> dict[str, Any]:
        data = await self._get(f"/api/v1/transactions/{group_id}")
        journals = data["data"]["attributes"]["transactions"]
        new_txs = [
            {
                "transaction_journal_id": j["transaction_journal_id"],
                "category_name": category_name,
            }
            for j in journals
        ]
        payload = {"apply_rules": False, "fire_webhooks": False, "transactions": new_txs}
        return await self._put(f"/api/v1/transactions/{group_id}", payload)

    async def add_tag(self, group_id: str | int, tag: str) -> None:
        data = await self._get(f"/api/v1/transactions/{group_id}")
        journals = data["data"]["attributes"]["transactions"]
        new_txs = []
        for j in journals:
            existing = list(j.get("tags") or [])
            if tag in existing:
                continue
            new_txs.append(
                {
                    "transaction_journal_id": j["transaction_journal_id"],
                    "tags": [*existing, tag],
                }
            )
        if not new_txs:
            return
        payload = {"apply_rules": False, "fire_webhooks": False, "transactions": new_txs}
        await self._put(f"/api/v1/transactions/{group_id}", payload)

    # ---------- categories ----------
    async def list_categories(self) -> list[dict[str, Any]]:
        return await self._paginate("/api/v1/categories")

    async def get_category_by_name(self, name: str) -> dict[str, Any] | None:
        for c in await self.list_categories():
            if c["attributes"]["name"].lower() == name.lower():
                return c
        return None

    async def get_or_create_category(self, name: str) -> dict[str, Any]:
        existing = await self.get_category_by_name(name)
        if existing:
            return existing
        return (await self._post("/api/v1/categories", {"name": name}))["data"]

    # ---------- rule groups & rules ----------
    async def list_rule_groups(self) -> list[dict[str, Any]]:
        return await self._paginate("/api/v1/rule-groups")

    async def get_or_create_rule_group(self, title: str = "mp-bot") -> dict[str, Any]:
        for g in await self.list_rule_groups():
            if g["attributes"]["title"].lower() == title.lower():
                return g
        return (
            await self._post(
                "/api/v1/rule-groups",
                {"title": title, "description": "Reglas creadas por mp-bot", "active": True},
            )
        )["data"]

    async def list_rules(self, rule_group_id: str | int | None = None) -> list[dict[str, Any]]:
        if rule_group_id is not None:
            return await self._paginate(f"/api/v1/rule-groups/{rule_group_id}/rules")
        return await self._paginate("/api/v1/rules")

    async def delete_rule(self, rule_id: str | int) -> None:
        await self._delete(f"/api/v1/rules/{rule_id}")

    async def create_keyword_to_category_rule(
        self,
        rule_group_id: str | int,
        keyword: str,
        category_name: str,
        title: str | None = None,
    ) -> dict[str, Any]:
        title = title or f"{keyword} -> {category_name}"
        payload = {
            "title": title,
            "rule_group_id": str(rule_group_id),
            "trigger": "store-journal",
            "active": True,
            "strict": False,
            "stop_processing": False,
            "triggers": [
                {
                    "type": "description_contains",
                    "value": keyword,
                    "stop_processing": False,
                    "active": True,
                }
            ],
            "actions": [
                {
                    "type": "set_category",
                    "value": category_name,
                    "stop_processing": False,
                    "active": True,
                }
            ],
        }
        return (await self._post("/api/v1/rules", payload))["data"]

    async def find_rule_by_title(self, rule_group_id: str | int, title: str) -> dict[str, Any] | None:
        for r in await self.list_rules(rule_group_id):
            if r["attributes"]["title"].lower() == title.lower():
                return r
        return None

    async def trigger_rule_group(
        self,
        rule_group_id: str | int,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> None:
        params: dict[str, str] = {}
        if start_date:
            params["start"] = start_date
        if end_date:
            params["end"] = end_date
        await self._post(
            f"/api/v1/rule-groups/{rule_group_id}/trigger",
            params=params,
            request_timeout=max(self.timeout, 120.0),
        )
