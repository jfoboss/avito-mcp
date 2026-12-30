import pytest

from avito_mcp.browser import AvitoError
from avito_mcp.store import Store


def product_data(title="Товар"):
    return {
        "title": title,
        "description": "Описание",
        "brand": "Бренд",
        "model": "Модель",
        "city": "Москва",
        "category": "Личные вещи",
        "search_query": "Бренд Модель",
        "min_price": 1000,
        "photos": ["one.jpg"],
        "attributes": {"condition": "used"},
        "uncertainties": ["точный выпуск"],
    }


def test_product_crud_preserves_created_and_json_fields(tmp_path):
    store = Store(tmp_path / "state.db")
    created = store.upsert_product(product_data())
    updated = store.upsert_product({"title": "Новое название", "attributes": {"condition": "new"}}, created["id"])
    assert updated["id"] == created["id"]
    assert updated["created_at"] == created["created_at"]
    assert updated["description"] == "Описание"
    assert updated["photos"] == ["one.jpg"]
    assert updated["attributes"] == {"condition": "new"}
    assert store.get_product("missing") is None


def test_observation_review_is_atomic_and_latest_is_per_product(tmp_path):
    store = Store(tmp_path / "state.db")
    first = store.upsert_product(product_data("Первый"))
    second = store.upsert_product(product_data("Второй"))
    old = store.add_observations(first["id"], [{"id": "12345", "url": "https://www.avito.ru/a_12345", "price": 100}], source="test")
    store.add_observations(second["id"], [{"id": "12345", "url": "https://www.avito.ru/a_12345", "price": 200}], source="test")
    new = store.add_observations(first["id"], [{"id": "12345", "url": "https://www.avito.ru/a_12345", "price": 110}], source="test")

    with pytest.raises(AvitoError):
        store.review_observations([new[0]["observation_id"], 999999], include=True, reason="та же модель")
    assert store.observations(first["id"])[0]["review_status"] == "pending"
    assert store.review_observations([new[0]["observation_id"]], include=True, reason="та же модель") == 1
    included = store.observations(first["id"], included_only=True)
    assert [item["price"] for item in included] == [110]
    assert store.observations(second["id"])[0]["price"] == 200
    assert old[0]["observation_id"] != new[0]["observation_id"]


def test_watch_and_price_history(tmp_path):
    store = Store(tmp_path / "state.db")
    store.upsert_watch({
        "item_id": "12345", "url": "https://www.avito.ru/a_12345", "title": "Товар",
        "current_price": 1000, "search_query": "Товар", "min_price": 800,
    })
    store.record_watch_price("12345", 900, kind="own", url="https://www.avito.ru/a_12345")
    store.record_watch_price("67890", 850, kind="competitor", url="https://www.avito.ru/b_67890")
    assert store.get_watch("12345")["current_price"] == 900
    assert [item["price"] for item in store.price_history("12345")] == [900]
    assert len(store.list_watches()) == 1


def test_action_digest_single_claim_and_expiry(tmp_path):
    store = Store(tmp_path / "state.db")
    action = store.create_action("update_price", "12345", {"old_price": 100, "new_price": 90})
    with pytest.raises(AvitoError, match="digest"):
        store.claim_action(action["id"], "0" * 64)
    assert store.get_action(action["id"])["status"] == "pending"
    claimed = store.claim_action(action["id"], action["digest"])
    assert claimed["status"] == "claimed"
    with pytest.raises(AvitoError, match="повторное выполнение запрещено"):
        store.claim_action(action["id"], action["digest"])
    store.set_action(action["id"], "outcome_unknown", result={"evidence": "no response"})
    assert store.get_action(action["id"])["result"]["evidence"] == "no response"

    expired = store.create_action("update_price", "12345", {"old_price": 90, "new_price": 80}, ttl_minutes=-1)
    with pytest.raises(AvitoError, match="истёк"):
        store.claim_action(expired["id"], expired["digest"])
