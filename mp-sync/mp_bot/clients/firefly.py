"""Async HTTP client for Firefly III API built on httpx.AsyncClient."""
from __future__ import annotations

import asyncio
import logging
import random
import time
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

    @property
    def is_retryable(self) -> bool:
        """True for network errors, 429, or 5xx; False for permanent 4xx validation/auth errors."""
        if self.status_code is None:
            return True
        return self.status_code in _RETRYABLE_STATUSES or self.status_code >= 500


class AsyncFireflyClient:
    """Async Firefly III client with safe retries (never retries POST) and clean lifecycle."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 20.0,
        retries: int = 3,
        categories_ttl_s: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._retries = max(1, retries)
        self._categories_ttl_s = max(0.0, categories_ttl_s)
        self._categories_cache: list[dict[str, Any]] | None = None
        self._categories_cached_at: float = 0.0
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

    @staticmethod
    def _retry_delay(attempt: int, resp: httpx.Response | None = None) -> float:
        if resp is not None and resp.status_code == 429:
            retry_after = (resp.headers.get("Retry-After") or "").strip()
            if retry_after:
                try:
                    return max(0.1, min(30.0, float(retry_after)))
                except ValueError:
                    pass
        return float(min(8.0, 0.8 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.25))

    @staticmethod
    def _parse_json(resp: httpx.Response, context: str) -> dict[str, Any]:
        try:
            parsed = resp.json()
        except ValueError as exc:
            raise FireflyError(
                f"{context}: respuesta no-JSON (HTTP {resp.status_code}): {resp.text[:200]}",
                status_code=resp.status_code,
            ) from exc
        if not isinstance(parsed, dict):
            raise FireflyError(
                f"{context}: JSON inesperado ({type(parsed).__name__})",
                status_code=resp.status_code,
            )
        return parsed

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        method_upper = method.upper()
        max_attempts = self._retries if method_upper in _IDEMPOTENT_METHODS else 1
        last_exc: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                resp = await self._client.request(method_upper, path, **kwargs)
                if resp.status_code in _RETRYABLE_STATUSES and attempt < max_attempts:
                    delay = self._retry_delay(attempt, resp)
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
                delay = self._retry_delay(attempt)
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
        return self._parse_json(r, f"GET {path}")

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
        return self._parse_json(r, f"POST {path}")

    async def _put(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        r = await self._request(
            "PUT", path, headers=self._headers(content_type=True), json=payload
        )
        if r.status_code >= 300:
            raise FireflyError(
                f"PUT {path} -> {r.status_code}: {r.text[:300]}", status_code=r.status_code
            )
        return self._parse_json(r, f"PUT {path}")

    async def _delete(self, path: str) -> None:
        r = await self._request("DELETE", path, headers=self._headers())
        if r.status_code not in (200, 204):
            raise FireflyError(
                f"DELETE {path} -> {r.status_code}: {r.text[:300]}", status_code=r.status_code
            )

    async def _paginate(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_pages: int = 100,
    ) -> list[dict[str, Any]]:
        page = 1
        query = dict(params or {})
        items: list[dict[str, Any]] = []
        while page <= max_pages:
            query["page"] = page
            data = await self._get(path, params=query)
            batch = data.get("data") or []
            if not batch:
                break
            items.extend(batch)
            meta = data.get("meta", {}).get("pagination", {})
            total_pages = int(meta.get("total_pages") or page)
            if page >= total_pages:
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
        return self._parse_json(r, f"GET /api/v1/accounts/{account_id}").get("data")

    # ---------- transactions ----------
    async def find_transaction_id_by_external_id(self, external_id: str) -> str | None:
        """Search Firefly by external_id and return the transaction group ID on exact match."""
        target = (external_id or "").strip()
        if not target:
            return None
        escaped = target.replace("\\", "\\\\").replace('"', '\\"')
        data = await self._get(
            "/api/v1/search/transactions",
            params={"query": f'external_id:"{escaped}"'},
            accept="application/json",
        )
        items = data.get("data", [])
        for item in items:
            journals = item.get("attributes", {}).get("transactions", [])
            if any(str(j.get("external_id") or "").strip() == target for j in journals):
                tx_id = str(item.get("id") or "").strip()
                if tx_id:
                    return tx_id
        return None

    async def transaction_exists(self, external_id: str) -> bool:
        return (await self.find_transaction_id_by_external_id(external_id)) is not None

    async def list_transactions(
        self,
        start: str,
        end: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List Firefly transactions in [start, end] (YYYY-MM-DD) across all pages."""
        return await self._paginate(
            "/api/v1/transactions",
            params={"start": start, "end": end, "limit": limit},
        )

    async def find_duplicate(self, date: str, amount_cents: int, description: str) -> bool:
        """Check ±2 day window for matching amount, direction, AND compatible description/keywords."""
        date_obj = datetime.strptime(date[:10], "%Y-%m-%d")
        start = (date_obj - timedelta(days=2)).date().isoformat()
        end = (date_obj + timedelta(days=2)).date().isoformat()

        items = await self.list_transactions(start, end)
        amount_cents_abs = abs(amount_cents)
        expected_type = "withdrawal" if amount_cents < 0 else "deposit"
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
        for tx in items:
            for journal in tx.get("attributes", {}).get("transactions", []):
                j_type = str(journal.get("type") or "").strip().lower()
                if j_type in {"withdrawal", "deposit"} and j_type != expected_type:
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

    async def search_transactions(
        self, query: str, limit: int = 200, *, max_pages: int = 100
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        while page <= max_pages:
            data = await self._get(
                "/api/v1/search/transactions",
                params={"query": query, "page": page},
                accept="application/json",
            )
            batch = data.get("data") or []
            if not batch:
                break
            out.extend(batch)
            meta = data.get("meta", {}).get("pagination", {})
            total_pages = int(meta.get("total_pages") or page)
            if page >= total_pages or len(out) >= limit:
                break
            page += 1
        return out[:limit]

    async def update_transaction_metadata(
        self,
        group_id: str | int,
        *,
        category_name: str | None = None,
        add_tags: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Update category and/or append tags in a single GET + PUT roundtrip."""
        if not category_name and not add_tags:
            return {}
        data = await self._get(f"/api/v1/transactions/{group_id}")
        journals = data["data"]["attributes"]["transactions"]
        new_txs: list[dict[str, Any]] = []
        for j in journals:
            entry: dict[str, Any] = {"transaction_journal_id": j["transaction_journal_id"]}
            changed = False
            if category_name:
                entry["category_name"] = category_name
                changed = True
            if add_tags:
                existing = list(j.get("tags") or [])
                merged = list(existing)
                for tag in add_tags:
                    if tag and tag not in merged:
                        merged.append(tag)
                if merged != existing:
                    entry["tags"] = merged
                    changed = True
            if changed:
                new_txs.append(entry)
        if not new_txs:
            return {}
        payload = {"apply_rules": False, "fire_webhooks": False, "transactions": new_txs}
        return await self._put(f"/api/v1/transactions/{group_id}", payload)

    async def update_transaction_category(self, group_id: str | int, category_name: str) -> dict[str, Any]:
        return await self.update_transaction_metadata(group_id, category_name=category_name)

    async def add_tag(self, group_id: str | int, tag: str) -> None:
        await self.update_transaction_metadata(group_id, add_tags=(tag,))

    # ---------- categories ----------
    def invalidate_categories_cache(self) -> None:
        self._categories_cache = None
        self._categories_cached_at = 0.0

    async def list_categories(self, *, force_refresh: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._categories_ttl_s > 0
            and self._categories_cache is not None
            and (now - self._categories_cached_at) < self._categories_ttl_s
        ):
            return list(self._categories_cache)
        try:
            cats = await self._paginate("/api/v1/categories")
        except FireflyError:
            if self._categories_cache is not None:
                log.warning("Firefly fallo en list_categories; usando cache en memoria.")
                return list(self._categories_cache)
            raise
        self._categories_cache = list(cats)
        self._categories_cached_at = now
        return cats

    async def get_category_by_name(self, name: str) -> dict[str, Any] | None:
        for c in await self.list_categories():
            if c["attributes"]["name"].lower() == name.lower():
                return c
        return None

    async def get_or_create_category(self, name: str) -> dict[str, Any]:
        existing = await self.get_category_by_name(name)
        if existing:
            return existing
        try:
            created = (await self._post("/api/v1/categories", {"name": name}))["data"]
        except FireflyError as exc:
            if exc.status_code == 422:
                self.invalidate_categories_cache()
                existing_retry = await self.get_category_by_name(name)
                if existing_retry:
                    return existing_retry
            raise
        self.invalidate_categories_cache()
        return dict(created)

    # ---------- rule groups & rules ----------
    async def list_rule_groups(self) -> list[dict[str, Any]]:
        return await self._paginate("/api/v1/rule-groups")

    async def get_or_create_rule_group(self, title: str = "mp-bot") -> dict[str, Any]:
        for g in await self.list_rule_groups():
            if g["attributes"]["title"].lower() == title.lower():
                return g
        created = (
            await self._post(
                "/api/v1/rule-groups",
                {"title": title, "description": "Reglas creadas por mp-bot", "active": True},
            )
        )["data"]
        return dict(created)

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
        created = (await self._post("/api/v1/rules", payload))["data"]
        return dict(created)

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
