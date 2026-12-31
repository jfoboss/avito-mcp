"""Pure product, pricing and action helpers. No browser or network dependencies."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, datetime
from typing import Any, Iterable

from avito_mcp.browser import AvitoError

PRICE_RE = re.compile(r"(?<!\d)(\d[\d\s\u00a0\u202f]*\d|\d)(?:[.,](\d{1,2}))?\s*(?:₽|руб\.?|р\.)?", re.I)
SENSITIVE_INPUT_RE = re.compile(
    r"password|passwd|passcode|otp|sms|code|token|secret|cvv|cvc|card.?number|"
    r"парол|код|смс|токен|карт",
    re.I,
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def canonical_digest(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_price(value: Any) -> int | None:
    """Parse an integer RUB asking price, rejecting ranges and 'price on request'."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) if math.isfinite(value) and value >= 0 and float(value).is_integer() else None
    text = str(value).strip().lower()
    if not text or any(marker in text for marker in ("договор", "бесплатно", "от ")):
        return None
    if any(sep in text for sep in ("—", "–", " до ")):
        return None
    match = PRICE_RE.search(text)
    if not match:
        return None
    whole = re.sub(r"[\s\u00a0\u202f]", "", match.group(1))
    if not whole.isdigit():
        return None
    fraction = match.group(2)
    if fraction and int(fraction) != 0:
        return None
    return int(whole)


def quantile(values: Iterable[float], q: float) -> float:
    ordered = sorted(values)
    if not ordered:
        raise ValueError("quantile of empty sample")
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _round(value: float, step: int, mode: str) -> int:
    if step <= 0:
        raise ValueError("rounding step must be positive")
    if mode == "up":
        return math.ceil(value / step - 1e-9) * step
    if mode == "down":
        return max(step, math.floor(value / step + 1e-9) * step)
    return max(step, round(value / step) * step)


def analyze_prices(
    observations: list[dict[str, Any]],
    *,
    strategy: str = "market",
    premium_percent: float = 5.0,
    rounding_step: int = 100,
    minimum_price: int | None = None,
) -> dict[str, Any]:
    """Calculate an explainable asking-price recommendation from reviewed comparables.

    The input must already be homogeneous and human/agent reviewed. Asking prices are
    not represented as completed-sale prices. IQR outliers are reported and excluded
    only for samples of five or more.
    """
    points = []
    for item in observations:
        price = parse_price(item.get("price"))
        if price is not None:
            points.append((price, item))
    if not points:
        raise AvitoError("Нет подтверждённых ценовых наблюдений. Сначала выберите сопоставимые объявления.")
    if strategy not in {"quick", "market", "premium"}:
        raise AvitoError("strategy: quick, market или premium")
    if not 0 <= premium_percent <= 50:
        raise AvitoError("premium_percent: от 0 до 50")

    dropped: list[dict[str, Any]] = []
    kept = points
    if len(points) >= 5:
        prices = [price for price, _ in points]
        q1, q3 = quantile(prices, 0.25), quantile(prices, 0.75)
        iqr = q3 - q1
        low, high = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        kept = [(price, item) for price, item in points if low <= price <= high]
        dropped = [
            {"price": price, "url": item.get("url"), "reason": "IQR-выброс"}
            for price, item in points if not low <= price <= high
        ]
    prices = [price for price, _ in kept]
    median = quantile(prices, 0.5)
    q1, q3 = quantile(prices, 0.25), quantile(prices, 0.75)
    if strategy == "quick":
        raw, mode = q1, "down"
    elif strategy == "premium":
        raw, mode = median * (1 + premium_percent / 100), "up"
    else:
        raw, mode = median, "nearest"
    suggested = _round(raw, rounding_step, mode)
    warnings: list[str] = []
    if minimum_price is not None and suggested < minimum_price:
        suggested = minimum_price
        warnings.append("Рекомендация поднята до заданного вами минимума.")
    if len(prices) < 5:
        warnings.append("Меньше пяти аналогов: оценка ориентировочная, выборку стоит расширить.")
    if median and (q3 - q1) / median > 0.5:
        warnings.append("Большой разброс цен: проверьте модель, состояние, комплект и географию аналогов.")
    if dropped:
        warnings.append(f"IQR отбросил {len(dropped)} наблюдений; проверьте их вручную перед выводами.")
    return {
        "sample_size": len(prices),
        "market_median": round(median),
        "middle_low": round(q1),
        "middle_high": round(q3),
        "strategy": strategy,
        "suggested_price": suggested,
        "confidence": "high" if len(prices) >= 8 else "medium" if len(prices) >= 5 else "low",
        "dropped": dropped,
        "warnings": warnings,
        "prices_are": "Цены активных предложений, а не подтверждённые цены сделок.",
        "used_observation_ids": [item["id"] for _, item in kept],
    }


def validate_product(data: dict[str, Any], *, for_publication: bool = False) -> dict[str, Any]:
    required = {
        "title": "Короткое название с брендом, моделью и ключевой характеристикой",
        "description": "Честное описание состояния, комплекта и дефектов",
        "city": "Город",
        "category": "Категория Авито",
        "search_query": "Поисковый запрос для аналогов",
    }
    cleaned = dict(data)
    for field, hint in required.items():
        value = str(cleaned.get(field) or "").strip()
        if for_publication and not value:
            raise AvitoError(f"Поле {field} обязательно: {hint}")
        cleaned[field] = value
    if cleaned["title"] and len(cleaned["title"]) > 50:
        raise AvitoError("title: максимум 50 символов")
    if cleaned["description"] and len(cleaned["description"]) > 3000:
        raise AvitoError("description: максимум 3000 символов")
    minimum = cleaned.get("min_price")
    if minimum is not None:
        if isinstance(minimum, bool) or not isinstance(minimum, int) or minimum < 0:
            raise AvitoError("min_price должен быть неотрицательным целым числом рублей")
    photos = cleaned.get("photos") or []
    if not isinstance(photos, list) or any(not isinstance(path, str) for path in photos):
        raise AvitoError("photos должен быть списком локальных путей")
    if len(photos) > 10:
        raise AvitoError("Максимум 10 фотографий")
    if for_publication and not photos:
        raise AvitoError("Для публикации нужна хотя бы одна фотография")
    attributes = cleaned.get("attributes") or {}
    if not isinstance(attributes, dict):
        raise AvitoError("attributes должен быть объектом")
    cleaned["attributes"] = attributes
    return cleaned


def sensitive_input(attributes: dict[str, Any]) -> bool:
    input_type = str(attributes.get("type") or "").lower()
    if input_type in {"password", "hidden"}:
        return True
    probe = " ".join(str(attributes.get(key) or "") for key in ("name", "id", "autocomplete", "data-marker"))
    return bool(SENSITIVE_INPUT_RE.search(probe))
