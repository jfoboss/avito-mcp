import asyncio
from dataclasses import replace

import pytest

from avito_mcp import product as product_module
from avito_mcp.browser import AvitoError
from avito_mcp.config import load_config
from avito_mcp.product import register_product_tools
from avito_mcp.store import Store


class FakeMCP:
    def __init__(self):
        self.tools = {}

    def tool(self):
        def decorate(function):
            self.tools[function.__name__] = function
            return function
        return decorate


class FakeLocator:
    def __init__(self, value="", exists=True):
        self.value = value
        self.exists = exists
        self.assigned = 0

    @property
    def first(self):
        return self

    async def count(self):
        return int(self.exists)

    async def fill(self, value):
        self.value = value

    async def input_value(self):
        return self.value

    async def set_input_files(self, paths):
        self.assigned = len(paths)

    async def evaluate(self, script):
        if "isContentEditable" in script:
            return False
        if "e.files" in script:
            return self.assigned
        return self.value


class FakePage:
    def __init__(self, title="Название", price="1000", description="Описание", upload=True):
        self.fields = {
            "e1": FakeLocator(title),
            "e2": FakeLocator(price),
        }
        self.description = FakeLocator(description)
        self.upload = FakeLocator(exists=upload)
        self.url = "https://www.avito.ru/additem"

    def locator(self, selector):
        if selector == "input[type=file]":
            return self.upload
        if selector.startswith("textarea,"):
            return self.description
        for ref, locator in self.fields.items():
            if selector == f'[data-mcp-ref="{ref}"]':
                return locator
        return FakeLocator(exists=False)

    async def wait_for_timeout(self, timeout):
        return None


class FakeBrowser:
    def __init__(self, page=None):
        self._page = page or FakePage()
        self.lock = asyncio.Lock()

    async def page(self):
        return self._page

    async def goto(self, url):
        return self._page

    async def state(self, page):
        return {"blocked": False, "logged_in": True, "url": page.url}


class FakeApi:
    def __init__(self, detail=None, update_error=None, read_error=None):
        self.detail = detail if detail is not None else {"price": 900}
        self.update_error = update_error
        self.read_error = read_error
        self.updated = []

    async def update_price(self, item_id, price):
        if self.update_error:
            raise self.update_error
        self.updated.append((item_id, price))
        return {}

    async def get_item(self, item_id):
        if self.read_error:
            raise self.read_error
        return self.detail


def make_tools(tmp_path, page=None, api=None):
    store = Store(tmp_path / "state.db")
    browser = FakeBrowser(page)
    config = replace(load_config(), upload_roots=(tmp_path,), download_root=tmp_path / "downloads")
    mcp = FakeMCP()
    register_product_tools(mcp, browser, config, store, api or FakeApi())
    return mcp.tools, store, browser


def publish_payload():
    return {
        "product_id": "p1", "title": "Название", "description": "Описание",
        "price": 1000, "photos": ["photo.jpg"], "city": "Москва",
        "category": "Личные вещи", "attributes": {},
    }


def price_payload(backend="api"):
    return {
        "item_id": "12345", "old_price": 1000, "new_price": 900,
        "url": "https://www.avito.ru/item_12345", "backend": backend,
    }


def test_draft_update_changes_only_explicit_fields(tmp_path):
    tools, store, _ = make_tools(tmp_path)
    created = asyncio.run(tools["avito_product_draft_upsert"](
        title="Первое", description="Описание", brand="Бренд", min_price=500,
    ))["product"]
    updated = asyncio.run(tools["avito_product_draft_upsert"](product_id=created["id"], title="Второе"))["product"]
    assert updated["title"] == "Второе"
    assert updated["description"] == "Описание"
    assert updated["brand"] == "Бренд"
    assert updated["min_price"] == 500
    cleared = asyncio.run(tools["avito_product_draft_upsert"](
        product_id=created["id"], description="", clear_min_price=True,
    ))["product"]
    assert cleared["description"] == ""
    assert cleared["min_price"] is None
    with pytest.raises(AvitoError, match="не найден"):
        asyncio.run(tools["avito_product_draft_upsert"](product_id="missing", title="x"))


def test_fill_does_not_claim_missing_photos_were_uploaded(tmp_path, monkeypatch):
    page = FakePage(upload=False)
    tools, store, _ = make_tools(tmp_path, page=page)

    async def elements(_page):
        return [
            {"ref": "e1", "marker": "title-field/input"},
            {"ref": "e2", "marker": "price"},
        ]

    monkeypatch.setattr(product_module, "_elements", elements)
    action = store.create_action("publish", "p1", publish_payload())
    result = asyncio.run(tools["avito_publication_fill"](action["id"], action["digest"]))
    saved = result["action"]
    assert saved["status"] == "form_filled"
    assert saved["result"]["photos_uploaded"] is False
    assert saved["result"]["missing"] == ["photos"]


def commit_action(store):
    action = store.create_action("publish", "p1", publish_payload())
    store.set_action(action["id"], "form_filled", result={"photos_uploaded": True, "missing": []})
    return store.get_action(action["id"])


def test_commit_rejects_changed_form_before_dispatch(tmp_path, monkeypatch):
    page = FakePage(title="Другое название")
    tools, store, _ = make_tools(tmp_path, page=page)
    action = commit_action(store)
    submitted = False

    async def elements(_page):
        return [{"ref": "e1", "marker": "title-field/input"}, {"ref": "e2", "marker": "price"}]

    async def save(browser, page):
        nonlocal submitted
        submitted = True
        return {"published": True, "url": page.url}

    monkeypatch.setattr(product_module, "_elements", elements)
    monkeypatch.setattr(product_module, "_save_form", save)
    with pytest.raises(AvitoError, match="не совпадает с планом"):
        asyncio.run(tools["avito_publication_commit"](action["id"], action["digest"]))
    assert not submitted
    assert store.get_action(action["id"])["status"] == "form_filled"


def test_commit_verifies_then_applies_only_once(tmp_path, monkeypatch):
    page = FakePage()
    tools, store, _ = make_tools(tmp_path, page=page)
    action = commit_action(store)
    calls = 0

    async def elements(_page):
        return [{"ref": "e1", "marker": "title-field/input"}, {"ref": "e2", "marker": "price"}]

    async def save(browser, page):
        nonlocal calls
        calls += 1
        return {"published": True, "url": "https://www.avito.ru/item_12345", "evidence": "test"}

    monkeypatch.setattr(product_module, "_elements", elements)
    monkeypatch.setattr(product_module, "_save_form", save)
    result = asyncio.run(tools["avito_publication_commit"](action["id"], action["digest"]))
    assert result["action"]["status"] == "applied"
    assert result["action"]["result"]["verification"]["verified"] is True
    assert calls == 1
    with pytest.raises(AvitoError, match="повторное выполнение запрещено"):
        asyncio.run(tools["avito_publication_commit"](action["id"], action["digest"]))
    assert calls == 1


def test_api_readback_failure_is_outcome_unknown(tmp_path):
    api = FakeApi(read_error=AvitoError("read failed"))
    tools, store, _ = make_tools(tmp_path, api=api)
    action = store.create_action("update_price", "12345", price_payload())
    with pytest.raises(AvitoError, match="read failed"):
        asyncio.run(tools["avito_price_plan_execute"](action["id"], action["digest"]))
    assert api.updated == [("12345", 900)]
    assert store.get_action(action["id"])["status"] == "outcome_unknown"


def test_api_definitive_update_failure_is_failed(tmp_path):
    api = FakeApi(update_error=AvitoError("HTTP 400"))
    tools, store, _ = make_tools(tmp_path, api=api)
    action = store.create_action("update_price", "12345", price_payload())
    with pytest.raises(AvitoError, match="HTTP 400"):
        asyncio.run(tools["avito_price_plan_execute"](action["id"], action["digest"]))
    assert store.get_action(action["id"])["status"] == "failed"


def test_api_success_requires_readback_match(tmp_path):
    api = FakeApi(detail={"price": "900 ₽"})
    tools, store, _ = make_tools(tmp_path, api=api)
    action = store.create_action("update_price", "12345", price_payload())
    result = asyncio.run(tools["avito_price_plan_execute"](action["id"], action["digest"]))
    assert result["action"]["status"] == "applied"
    assert result["action"]["result"]["verified_price"] == 900
    assert store.price_history("12345")[0]["price"] == 900


def test_api_mismatched_readback_cannot_be_retried(tmp_path):
    api = FakeApi(detail={"price": 1000})
    tools, store, _ = make_tools(tmp_path, api=api)
    action = store.create_action("update_price", "12345", price_payload())
    result = asyncio.run(tools["avito_price_plan_execute"](action["id"], action["digest"]))
    assert result["action"]["status"] == "outcome_unknown"
    assert result["retryable"] is False
    with pytest.raises(AvitoError, match="повторное выполнение запрещено"):
        asyncio.run(tools["avito_price_plan_execute"](action["id"], action["digest"]))
