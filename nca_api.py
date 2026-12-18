"""Cliente somente leitura para a API Conversations (NCA) da Zenvia."""
from __future__ import annotations
import requests
from typing import Any

BASE_URL = "https://api.zenvia.com/v2"

class NCAError(RuntimeError):
    pass

class NCAClient:
    def __init__(self, token: str, timeout: int = 45):
        if not token:
            raise ValueError("Token não configurado")
        self.session = requests.Session()
        # A referência NCA marca JWT TOKEN nas operações de conversas; a referência
        # geral da API também documenta X-API-TOKEN. Enviamos ambos com o mesmo
        # segredo para permitir validação no ambiente do cliente sem expor credenciais.
        self.session.headers.update({
            "Accept": "application/json",
            "X-API-TOKEN": token,
            "Authorization": f"Bearer {token}",
        })
        self.timeout = timeout

    def get(self, path: str, params: dict | None = None):
        url = BASE_URL + path
        r = self.session.get(url, params=params or {}, timeout=self.timeout)
        if not r.ok:
            body = r.text[:600]
            if r.status_code in (401, 403):
                raise NCAError(f"Autenticação/permissão recusada (HTTP {r.status_code}). Confirme se o token possui acesso ao NCA. Detalhe: {body}")
            raise NCAError(f"Erro HTTP {r.status_code} em {path}: {body}")
        return r.json() if r.content else []

    def conversations(self, start, end, group_id: str = "") -> list[dict[str, Any]]:
        """Lista páginas NCA e filtra createdAt localmente; API não documenta filtro por data."""
        all_rows: list[dict[str, Any]] = []
        page, size = 1, 100
        while page <= 1000:
            params = {"page": page, "size": size, "sort": "createdAt,desc"}
            if group_id:
                params["groupId"] = group_id
            rows = self.get("/conversations", params)
            if not isinstance(rows, list) or not rows:
                break
            all_rows.extend(x for x in rows if isinstance(x, dict))
            if len(rows) < size:
                break
            page += 1
        # A ordenação desc permite encerrar quando as páginas ultrapassam a data inicial.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Sao_Paulo")
        out = []
        for row in all_rows:
            raw = row.get("createdAt")
            if not raw:
                continue
            try:
                dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=tz)
                local = dt.astimezone(tz).date()
                if start <= local <= end:
                    row["_created_local"] = dt.astimezone(tz)
                    out.append(row)
            except (ValueError, TypeError):
                continue
        return out

    def groups(self):
        return self.get("/groups") or []

    def agents(self, group_id: str):
        return self.get(f"/groups/{group_id}/agents") or []

    def closing_reasons(self, group_id: str):
        return self.get(f"/groups/{group_id}/closing-reasons") or []
