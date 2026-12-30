import pytest

from avito_mcp.browser import AvitoError
from avito_mcp.domain import (
    analyze_prices,
    canonical_digest,
    parse_price,
    sensitive_input,
    validate_product,
)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("12 500 ₽", 12500),
        ("1\u00a0234,00 руб.", 1234),
        ("Цена: 7 890 ₽", 7890),
        (12500, 12500),
        (12500.0, 12500),
        (12500.5, None),
        (True, None),
        ("1 234,50 ₽", None),
        ("от 100 ₽", None),
        ("100—200 ₽", None),
        ("100 – 200 ₽", None),
        ("100 до 200 ₽", None),
        ("договорная", None),
        ("бесплатно", None),
        (None, None),
    ],
)
def test_parse_price(value, expected):
    assert parse_price(value) == expected


def observations(*prices):
    return [{"id": index, "price": price, "url": f"https://www.avito.ru/item_{index}"} for index, price in enumerate(prices, 1)]


def test_pricing_strategies_and_formatted_prices():
    items = observations("10 000 ₽", "11 000 ₽", "12 000 ₽", "13 000 ₽", "14 000 ₽")
    assert analyze_prices(items, strategy="quick")["suggested_price"] == 11000
    assert analyze_prices(items, strategy="market")["suggested_price"] == 12000
    assert analyze_prices(items, strategy="premium", premium_percent=5)["suggested_price"] == 12600


def test_iqr_outlier_is_explained_and_excluded():
    result = analyze_prices(observations(100, 101, 102, 103, 1000), rounding_step=1)
    assert result["sample_size"] == 4
    assert result["used_observation_ids"] == [1, 2, 3, 4]
    assert result["dropped"] == [{"price": 1000, "url": "https://www.avito.ru/item_5", "reason": "IQR-выброс"}]
    assert result["prices_are"].startswith("Цены активных предложений")


def test_small_sample_keeps_outlier_and_has_low_confidence():
    result = analyze_prices(observations(100, 110, 120, 5000), rounding_step=1)
    assert result["sample_size"] == 4
    assert result["confidence"] == "low"
    assert not result["dropped"]
    assert any("Меньше пяти" in warning for warning in result["warnings"])


def test_user_minimum_is_never_crossed():
    result = analyze_prices(observations(1000, 1100, 1200), minimum_price=1500)
    assert result["suggested_price"] == 1500
    assert any("минимума" in warning for warning in result["warnings"])


def test_pricing_rejects_empty_and_bad_options():
    with pytest.raises(AvitoError):
        analyze_prices([])
    with pytest.raises(AvitoError):
        analyze_prices(observations(100), strategy="unknown")
    with pytest.raises(ValueError):
        analyze_prices(observations(100), rounding_step=0)


def test_product_validation_and_publication_requirements():
    data = {
        "title": "Бренд Модель 100 мл",
        "description": "Состояние и комплект указаны честно",
        "city": "Москва",
        "category": "Личные вещи",
        "search_query": "Бренд Модель 100 мл",
        "photos": ["photo.jpg"],
        "min_price": 1000,
    }
    assert validate_product(data, for_publication=True)["title"] == data["title"]
    with pytest.raises(AvitoError):
        validate_product({**data, "photos": []}, for_publication=True)
    with pytest.raises(AvitoError):
        validate_product({**data, "title": "x" * 51})
    with pytest.raises(AvitoError):
        validate_product({**data, "min_price": True})


@pytest.mark.parametrize(
    "attributes, expected",
    [
        ({"type": "password"}, True),
        ({"type": "hidden"}, True),
        ({"name": "sms_code"}, True),
        ({"autocomplete": "one-time-code"}, True),
        ({"data-marker": "price"}, False),
        ({"name": "title"}, False),
    ],
)
def test_sensitive_input(attributes, expected):
    assert sensitive_input(attributes) is expected


def test_digest_is_stable_and_key_order_independent():
    assert canonical_digest({"b": 2, "a": "ё"}) == canonical_digest({"a": "ё", "b": 2})
    assert canonical_digest({"a": 1}) != canonical_digest({"a": 2})
