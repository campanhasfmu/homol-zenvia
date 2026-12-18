
from __future__ import annotations
from datetime import date, datetime
from typing import Any
import requests

BASE_URL = "https://api.zenvia.com/v2"

class NCAError(RuntimeError):
    pass

def _as_list(data: Any, label: str) -> list[dict]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("data", "items", "results", label):
            if isinstance(data.get(key), list):
                return data[key]
    raise NCAError(f"Formato inesperado na resposta de {label}: {type(data).__name__}")

def _parse_dt(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo:
            from zoneinfo import ZoneInfo
            dt = dt.astimezone(ZoneInfo("America/Sao_Paulo")).replace(tzinfo=None)
        return dt
    except (ValueError, TypeError):
        return None

class NCAClient:
    def __init__(self, token: str, timeout: int = 45):
        if not token or not token.strip():
            raise ValueError("Informe o X-API-TOKEN.")
        self.session = requests.Session()
        self.session.headers.update({
            "X-API-TOKEN": token.strip(),
            "Accept": "application/json",
        })
        self.timeout = timeout

    def get(self, path: str, params: dict | None = None):
        try:
            response = self.session.get(BASE_URL + path, params=params or {}, timeout=self.timeout)
        except requests.RequestException as exc:
            raise NCAError(f"Falha de conexão com a Zenvia: {exc}") from exc
        if not response.ok:
            body = response.text[:1200]
            if response.status_code in (401, 403):
                raise NCAError(
                    f"HTTP {response.status_code}: acesso negado. Confirme se o token possui "
                    "permissão para a API Conversations/NCA. A referência dessa seção pode "
                    f"exigir JWT para algumas operações. Detalhe: {body}"
                )
            raise NCAError(f"HTTP {response.status_code} em {path}: {body}")
        if not response.content:
            return []
        try:
            return response.json()
        except ValueError as exc:
            raise NCAError(f"Resposta não JSON em {path}.") from exc

    def groups(self):
        return _as_list(self.get("/groups"), "groups")

    def agents(self, group_id):
        return _as_list(self.get(f"/groups/{group_id}/agents"), "agents")

    def closing_reasons(self, group_id):
        return _as_list(self.get(f"/groups/{group_id}/closing-reasons"), "closingReasons")

    def conversations(self, start: date, end: date, group_ids=None):
        """Paginação por createdAt desc. O filtro de data é aplicado localmente."""
        rows = []
        page = 1
        group_ids = group_ids or []
        while page <= 1000:
            params = {"page": page, "size": 100, "sort": "createdAt,desc"}
            if group_ids:
                params["groupId"] = group_ids
            batch = _as_list(self.get("/conversations", params), "conversations")
            if not batch:
                break
            older_than_start = False
            for row in batch:
                created = _parse_dt(row.get("createdAt"))
                if created is None:
                    continue
                if created.date() < start:
                    older_than_start = True
                    continue
                if start <= created.date() <= end:
                    rows.append(row)
            if older_than_start or len(batch) < 100:
                break
            page += 1
        return rows

    def close(self):
        self.session.close()
