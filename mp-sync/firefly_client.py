"""Cliente HTTP para la API de Firefly III. Usado por el importador y el bot."""
from __future__ import annotations

import decimal
import logging
import threading
from datetime import datetime, timedelta
from typing import Iterable

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


log = logging.getLogger(__name__)


class FireflyError(RuntimeError):
    pass


class FireflyClient:
    def __init__(self, base_url: str, token: str, timeout: int = 20, retries: int = 3):
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._retries = retries
        self._local = threading.local()

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        retry = Retry(
            total=self._retries,
            connect=self._retries,
            read=self._retries,
            status=self._retries,
            backoff_factor=0.8,
            status_forcelist=(429, 500, 502, 503, 504),
            # Do not retry POST automatically: a timeout after Firefly accepted a
            # transaction could duplicate money movement.
            allowed_methods=frozenset({"GET", "PUT", "DELETE"}),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    @property
    def session(self) -> requests.Session:
        """Devuelve una requests.Session dedicada al hilo actual (thread-safe)."""
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = self._build_session()
            self._local.session = sess
        return sess

    # ---------- helpers ----------
    def _h(self, content_type: bool = False) -> dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.api+json",
        }
        if content_type:
            h["Content-Type"] = "application/json"
        return h

    def _request(self, method: str, path: str, **kwargs) -> requests.Response:
        timeout = kwargs.pop("timeout", self.timeout)
        try:
            return self.session.request(method, f"{self.base}{path}", timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            raise FireflyError(f"{method.upper()} {path} fallo tras retries: {exc}") from exc

    def _get(self, path: str, params: dict | None = None) -> dict:
        r = self._request("GET", path, headers=self._h(), params=params)
        if r.status_code >= 300:
            raise FireflyError(f"GET {path} -> {r.status_code}: {r.text[:300]}")
        return r.json()

    def _post(self, path: str, payload: dict) -> dict:
        r = self._request("POST", path, headers=self._h(content_type=True), json=payload)
        if r.status_code >= 300:
            raise FireflyError(f"POST {path} -> {r.status_code}: {r.text[:400]}")
        return r.json()

    def _delete(self, path: str) -> None:
        r = self._request("DELETE", path, headers=self._h())
        if r.status_code not in (200, 204):
            raise FireflyError(f"DELETE {path} -> {r.status_code}: {r.text[:300]}")

    def _paginate(self, path: str, params: dict | None = None) -> Iterable[dict]:
        page = 1
        params = dict(params or {})
        while True:
            params["page"] = page
            data = self._get(path, params=params)
            for item in data.get("data", []):
                yield item
            meta = data.get("meta", {}).get("pagination", {})
            if page >= meta.get("total_pages", page):
                return
            page += 1

    # ---------- accounts ----------
    def list_asset_accounts(self) -> list[dict]:
        """Lista todas las cuentas tipo asset en Firefly III (con saldo actual)."""
        return list(self._paginate("/api/v1/accounts", params={"type": "asset"}))

    def get_account(self, account_id: str | int) -> dict | None:
        r = self._request("GET", f"/api/v1/accounts/{account_id}", headers=self._h())
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise FireflyError(f"GET /api/v1/accounts/{account_id} -> {r.status_code}: {r.text[:300]}")
        return r.json().get("data")

    # ---------- transactions ----------
    def transaction_exists(self, external_id: str) -> bool:
        # /api/v1/search/transactions usa accept: application/json (no api+json)
        r = self._request(
            "GET",
            "/api/v1/search/transactions",
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
            params={"query": f'external_id:"{external_id}"'},
        )
        if r.status_code != 200:
            raise FireflyError(
                f"search external_id:{external_id} -> {r.status_code}: {r.text[:300]}"
            )
        return len(r.json().get("data", [])) > 0

    def find_duplicate(self, date: str, amount_cents: int, description: str) -> bool:
        """Busca transacciones en una ventana de ±2 dias con mismo monto (abs).
        Usa keywords extraidas de la descripcion para desambiguar.
        
        Args:
            date: Fecha en formato YYYY-MM-DD
            amount_cents: Monto en centavos (ej: 15050 = $150.50)
            description: Descripcion a comparar
        """
        date_obj = datetime.strptime(date, "%Y-%m-%d")
        start = (date_obj - timedelta(days=2)).date().isoformat()
        end = (date_obj + timedelta(days=2)).date().isoformat()

        r = self._request(
            "GET",
            "/api/v1/transactions",
            headers=self._h(),
            params={"start": start, "end": end, "limit": 100},
        )
        if r.status_code != 200:
            raise FireflyError(f"GET transactions -> {r.status_code}: {r.text[:300]}")

        # Compare using integer cents to avoid float precision issues
        amount_cents_abs = abs(amount_cents)
        desc_lower = description.lower().strip()

        # Keywords significativas de la descripcion de MP (ignora palabras genericas)
        ignore = {
            "pago", "con", "qr", "transferencia", "enviada", "recibida",
            "de", "a", "por", "el", "la", "los", "las", "un", "una",
            "al", "del", "en", "y", "o", "para",
        }
        mp_words = {
            w for w in desc_lower.split()
            if len(w) > 3 and w not in ignore
        }

        from decimal import Decimal, ROUND_HALF_UP
        
        candidates = []
        for tx in r.json().get("data", []):
            for journal in tx.get("attributes", {}).get("transactions", []):
                # Ignorar movimientos ya identificados por operation_id de Mercado Pago
                ext_id = str(journal.get("external_id") or "").strip()
                if ext_id.startswith("mp-"):
                    continue
                # Convert Firefly amount to cents using Decimal for exact comparison
                try:
                    j_amount = Decimal(str(journal.get("amount", "0")))
                    j_amount_cents = int((j_amount * Decimal(100)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
                except (ValueError, TypeError, decimal.InvalidOperation):
                    continue
                if j_amount_cents != amount_cents_abs:
                    continue
                j_desc = (journal.get("description") or "").lower().strip()
                candidates.append(j_desc)

        if not candidates:
            return False
        if len(candidates) == 1:
            return True

        # Si hay varias, busca overlap en descripciones o keywords
        for j_desc in candidates:
            if desc_lower in j_desc or j_desc in desc_lower:
                return True
            firefly_words = {w for w in j_desc.split() if len(w) > 3}
            if mp_words & firefly_words:
                return True
        return False

    def create_transaction(self, payload: dict) -> dict:
        return self._post("/api/v1/transactions", payload)

    def delete_transaction(self, group_id: str | int) -> None:
        self._delete(f"/api/v1/transactions/{group_id}")

    def search_transactions(self, query: str, limit: int = 200) -> list[dict]:
        """Devuelve transacciones que matcheen la query de busqueda."""
        out: list[dict] = []
        page = 1
        while True:
            r = self._request(
                "GET",
                "/api/v1/search/transactions",
                headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
                params={"query": query, "page": page},
            )
            if r.status_code != 200:
                raise FireflyError(f"search -> {r.status_code}: {r.text[:300]}")
            data = r.json()
            out.extend(data.get("data", []))
            meta = data.get("meta", {}).get("pagination", {})
            if page >= meta.get("total_pages", page) or len(out) >= limit:
                break
            page += 1
        return out[:limit]

    def update_transaction_category(self, group_id: str | int, category_name: str) -> dict:
        """Setea category_name en TODOS los journals (splits) del grupo."""
        data = self._get(f"/api/v1/transactions/{group_id}")
        journals = data["data"]["attributes"]["transactions"]
        new_txs = []
        for j in journals:
            new_txs.append({
                "transaction_journal_id": j["transaction_journal_id"],
                "category_name": category_name,
            })
        payload = {"apply_rules": False, "fire_webhooks": False, "transactions": new_txs}
        r = self._request(
            "PUT",
            f"/api/v1/transactions/{group_id}",
            headers=self._h(content_type=True),
            json=payload,
        )
        if r.status_code >= 300:
            raise FireflyError(f"PUT tx/{group_id} -> {r.status_code}: {r.text[:300]}")
        return r.json()

    # ---------- categories ----------
    def list_categories(self) -> list[dict]:
        return list(self._paginate("/api/v1/categories"))

    def get_category_by_name(self, name: str) -> dict | None:
        for c in self.list_categories():
            if c["attributes"]["name"].lower() == name.lower():
                return c
        return None

    def get_or_create_category(self, name: str) -> dict:
        existing = self.get_category_by_name(name)
        if existing:
            return existing
        return self._post("/api/v1/categories", {"name": name})["data"]

    # ---------- rule groups ----------
    def list_rule_groups(self) -> list[dict]:
        return list(self._paginate("/api/v1/rule-groups"))

    def get_or_create_rule_group(self, title: str = "mp-bot") -> dict:
        for g in self.list_rule_groups():
            if g["attributes"]["title"].lower() == title.lower():
                return g
        return self._post(
            "/api/v1/rule-groups",
            {"title": title, "description": "Reglas creadas por mp-bot", "active": True},
        )["data"]

    # ---------- rules ----------
    def list_rules(self, rule_group_id: str | int | None = None) -> list[dict]:
        if rule_group_id is not None:
            return list(self._paginate(f"/api/v1/rule-groups/{rule_group_id}/rules"))
        return list(self._paginate("/api/v1/rules"))

    def delete_rule(self, rule_id: str | int) -> None:
        self._delete(f"/api/v1/rules/{rule_id}")

    def create_keyword_to_category_rule(
        self,
        rule_group_id: str | int,
        keyword: str,
        category_name: str,
        title: str | None = None,
    ) -> dict:
        """Crea una rule: si description contiene <keyword> -> set category <category_name>."""
        title = title or f"{keyword} -> {category_name}"
        payload = {
            "title": title,
            "rule_group_id": str(rule_group_id),
            "trigger": "store-journal",
            "active": True,
            "strict": False,
            "stop_processing": False,
            "triggers": [
                {"type": "description_contains", "value": keyword, "stop_processing": False, "active": True},
            ],
            "actions": [
                {"type": "set_category", "value": category_name, "stop_processing": False, "active": True},
            ],
        }
        return self._post("/api/v1/rules", payload)["data"]

    def find_rule_by_title(self, rule_group_id: str | int, title: str) -> dict | None:
        for r in self.list_rules(rule_group_id):
            if r["attributes"]["title"].lower() == title.lower():
                return r
        return None

    def trigger_rule_group(
        self,
        rule_group_id: str | int,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> None:
        """Aplica todas las reglas del grupo sobre transacciones existentes.
        Equivalente a "Execute group" en la UI de Firefly."""
        params: dict[str, str] = {}
        if start_date:
            params["start"] = start_date
        if end_date:
            params["end"] = end_date
        r = self._request(
            "POST",
            f"/api/v1/rule-groups/{rule_group_id}/trigger",
            headers=self._h(),
            params=params,
            timeout=max(self.timeout, 120),
        )
        if r.status_code >= 300:
            raise FireflyError(
                f"trigger rule group {rule_group_id} -> {r.status_code}: {r.text[:300]}"
            )
