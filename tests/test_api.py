import asyncio
import io
import urllib.error
import urllib.request

import pytest

from avito_mcp.api import API_ORIGIN, ApiOutcomeUnknown, AvitoApi
from avito_mcp.browser import AvitoError
from avito_mcp.config import load_config


@pytest.mark.parametrize("status", [500, 502, 503])
def test_server_errors_have_unknown_outcome(status, monkeypatch):
    api = AvitoApi(load_config())
    error = urllib.error.HTTPError(API_ORIGIN, status, "server", {}, io.BytesIO(b"temporary"))

    def fail(request, timeout):
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(ApiOutcomeUnknown):
        api._open(urllib.request.Request(API_ORIGIN + "/core/v1/items/123/update_price", data=b"{}", method="POST"))


def test_client_error_is_definitive_failure(monkeypatch):
    api = AvitoApi(load_config())
    error = urllib.error.HTTPError(API_ORIGIN, 400, "bad request", {}, io.BytesIO(b"invalid price"))

    def fail(request, timeout):
        raise error

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(AvitoError, match="invalid price") as caught:
        api._open(urllib.request.Request(API_ORIGIN, data=b"{}", method="POST"))
    assert not isinstance(caught.value, ApiOutcomeUnknown)


def test_network_and_invalid_json_are_unknown(monkeypatch):
    api = AvitoApi(load_config())

    def fail(request, timeout):
        raise urllib.error.URLError("timeout")

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    with pytest.raises(ApiOutcomeUnknown):
        api._open(urllib.request.Request(API_ORIGIN))

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self):
            return b"not-json"

    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout: Response())
    with pytest.raises(ApiOutcomeUnknown):
        api._open(urllib.request.Request(API_ORIGIN))


def test_official_endpoints_and_cached_user_id(monkeypatch):
    api = AvitoApi(load_config())
    calls = []

    def request(method, path, body=None):
        calls.append((method, path, body))
        if path == "/core/v1/accounts/self":
            return {"id": 42}
        if path.endswith("/update_price"):
            return {}
        return {"price": 900}

    monkeypatch.setattr(api, "_request", request)
    assert asyncio.run(api.user_id()) == 42
    assert asyncio.run(api.user_id()) == 42
    assert asyncio.run(api.update_price("12345", 900)) == {}
    assert asyncio.run(api.get_item("12345")) == {"price": 900}
    assert calls == [
        ("GET", "/core/v1/accounts/self", None),
        ("POST", "/core/v1/items/12345/update_price", {"price": 900}),
        ("GET", "/core/v1/accounts/42/items/12345/", None),
    ]


def test_secrets_are_not_in_config_repr(monkeypatch):
    monkeypatch.setenv("AVITO_CLIENT_ID", "visible-id")
    monkeypatch.setenv("AVITO_CLIENT_SECRET", "very-secret")
    config = load_config()
    assert config.api_configured
    assert "very-secret" not in repr(config)
