"""Small official Avito API client for account reads and guarded price updates."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from avito_mcp.browser import AvitoError
from avito_mcp.config import Config

API_ORIGIN = "https://api.avito.ru"


class ApiOutcomeUnknown(AvitoError):
    """The request was dispatched, but its outcome must be reconciled before retry."""


class AvitoApi:
    def __init__(self, config: Config):
        self.config = config
        self._token = ""
        self._token_expires = 0.0
        self._user_id: int | str | None = None

    def _open(self, request: urllib.request.Request) -> dict:
        try:
            with urllib.request.urlopen(request, timeout=self.config.api_timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:1000]
            if exc.code >= 500:
                raise ApiOutcomeUnknown(f"Avito HTTP {exc.code}: результат неизвестен: {body}") from exc
            raise AvitoError(f"Avito HTTP {exc.code}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ApiOutcomeUnknown(f"Ответ Avito не получен: {exc}") from exc
        try:
            return json.loads(raw or b"{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiOutcomeUnknown("Avito вернул не JSON после отправки запроса") from exc

    def _get_token(self) -> str:
        if self._token and time.monotonic() < self._token_expires:
            return self._token
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": self.config.api_client_id,
            "client_secret": self.config.api_client_secret,
        }).encode()
        request = urllib.request.Request(
            API_ORIGIN + "/token", data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST",
        )
        data = self._open(request)
        token = data.get("access_token")
        if not token:
            raise AvitoError("Avito не вернул access_token")
        self._token = str(token)
        self._token_expires = time.monotonic() + max(60, int(data.get("expires_in", 3600)) - 120)
        return self._token

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            API_ORIGIN + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self._get_token()}", "Content-Type": "application/json"},
        )
        return self._open(request)

    async def user_id(self) -> int | str:
        if self._user_id is None:
            data = await asyncio.to_thread(self._request, "GET", "/core/v1/accounts/self")
            self._user_id = data.get("id") or data.get("user_id")
            if self._user_id is None:
                raise AvitoError("Не удалось определить user_id аккаунта Avito")
        return self._user_id

    async def get_item(self, item_id: str) -> dict:
        user_id = await self.user_id()
        return await asyncio.to_thread(self._request, "GET", f"/core/v1/accounts/{user_id}/items/{item_id}/")

    async def update_price(self, item_id: str, price: int) -> dict:
        return await asyncio.to_thread(self._request, "POST", f"/core/v1/items/{item_id}/update_price", {"price": price})
