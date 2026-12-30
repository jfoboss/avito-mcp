"""Seller workflow: product drafts, comparables, guarded publication and price plans."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote

from avito_mcp import extract
from avito_mcp.api import ApiOutcomeUnknown, AvitoApi
from avito_mcp.browser import AvitoBrowser, AvitoError
from avito_mcp.config import Config
from avito_mcp.domain import analyze_prices, parse_price, utc_now, validate_product
from avito_mcp.files import validate_images
from avito_mcp.store import Store


def _item_id(url: str) -> str | None:
    match = re.search(r"_(\d{5,})(?:[?#]|$)", url) or re.search(r"/items/(\d{5,})(?:[?#]|$)", url)
    return match.group(1) if match else None


async def _listing(browser: AvitoBrowser, url: str) -> dict[str, Any]:
    page = await browser.goto(url)
    state = await browser.state(page)
    if state["blocked"]:
        raise AvitoError(f"Авито показал проверку: {state['action_needed']}")
    data = await page.evaluate(extract.LISTING_JS)
    text = await page.evaluate(extract.PAGE_TEXT_JS, None) or ""
    if not data.get("price"):
        match = re.search(r"\d[\d\s\u00a0]*\s?₽", text)
        data["price"] = match.group(0) if match else ""
    data["price_value"] = parse_price(data.get("price"))
    data["state"] = state
    data["page_text"] = text[:12000]
    data["id"] = data.get("id") or _item_id(page.url)
    data["url"] = page.url.split("?")[0]
    return data


async def _elements(page) -> list[dict]:
    return await page.evaluate(extract.SNAPSHOT_JS, {"maxItems": 400, "viewportOnly": False})


def _ref(elements: list[dict], *markers: str) -> str | None:
    for marker in markers:
        for element in elements:
            value = element.get("marker") or ""
            if value == marker or value.startswith(marker + "/") or value.startswith(marker + "-"):
                return element["ref"]
    return None


def _description_locator(page):
    return page.locator('textarea, [role="textbox"], [contenteditable="true"], [contenteditable=""]').first


def _clean_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


async def _fill_fields(page, payload: dict[str, Any], *, photos: bool) -> dict[str, Any]:
    missing: list[str] = []
    photos_uploaded = False
    if photos:
        upload = page.locator("input[type=file]").first
        if await upload.count():
            await upload.set_input_files(payload["photos"])
            assigned = await upload.evaluate("e => e.files ? e.files.length : 0")
            if assigned == len(payload["photos"]):
                photos_uploaded = True
                await page.wait_for_timeout(1500 + 1500 * len(payload["photos"]))
            else:
                missing.append("photos")
        else:
            missing.append("photos")
    elements = await _elements(page)
    values = (("title", payload["title"]), ("price", str(payload["price"])))
    for field, value in values:
        ref = _ref(elements, "title-field" if field == "title" else "price")
        if ref:
            locator = page.locator(f'[data-mcp-ref="{ref}"]').first
            await locator.fill(value)
        else:
            missing.append(field)
    description = _description_locator(page)
    if await description.count():
        if await description.evaluate("e => e.isContentEditable"):
            await description.click()
            await page.keyboard.press("ControlOrMeta+A")
            await page.keyboard.insert_text(payload["description"])
        else:
            await description.fill(payload["description"])
    else:
        missing.append("description")
    return {"missing": missing, "photos_uploaded": photos_uploaded, "elements": "\n".join(
        " ".join(filter(None, [e.get("ref"), e.get("role") or e.get("tag"), repr(e.get("name") or ""), e.get("marker")]))
        for e in await _elements(page)
    )}


async def _verify_fields(page, payload: dict[str, Any]) -> dict[str, Any]:
    """Read back immutable plan fields before the irreversible form submission."""
    elements = await _elements(page)
    observed: dict[str, Any] = {}
    problems: list[str] = []
    for field in ("title", "price"):
        ref = _ref(elements, "title-field" if field == "title" else "price")
        if not ref:
            problems.append(f"{field}: поле не найдено")
            continue
        value = await page.locator(f'[data-mcp-ref="{ref}"]').first.input_value()
        observed[field] = value
        matches = parse_price(value) == payload["price"] if field == "price" else _clean_text(value) == _clean_text(payload["title"])
        if not matches:
            problems.append(f"{field}: значение не совпадает с планом")
    description = _description_locator(page)
    if await description.count():
        value = await description.evaluate("e => e.value ?? e.innerText ?? e.textContent ?? ''")
        observed["description"] = value
        if _clean_text(value) != _clean_text(payload["description"]):
            problems.append("description: значение не совпадает с планом")
    else:
        problems.append("description: поле не найдено")
    return {"verified": not problems, "problems": problems, "observed": observed}


async def _save_form(browser: AvitoBrowser, page) -> dict[str, Any]:
    button = page.locator('[data-marker="item-edit/button-next"]').first
    if not await button.count():
        raise AvitoError("Кнопка сохранения/публикации не найдена. Проверьте обязательные поля формы.")
    await button.scroll_into_view_if_needed(timeout=5000)
    await button.click(timeout=10000)
    await browser.settle(page, timeout_ms=8000)
    text = await page.evaluate(extract.PAGE_TEXT_JS, None) or ""
    url = page.url
    if "performance" in url or "cpxpromo" in url or re.search(r"_\d{5,}", url) and "/edit" not in url:
        return {"published": True, "url": url, "evidence": "post_submit_url"}
    if any(marker in text for marker in ("Изменения сохранены", "Объявление опубликовано", "Объявление размещено")):
        return {"published": True, "url": url, "evidence": "success_text"}
    return {"published": False, "url": url, "page_excerpt": text[:2000]}


def register_product_tools(mcp, browser: AvitoBrowser, config: Config, store: Store, api: AvitoApi) -> None:
    @mcp.tool()
    async def avito_product_draft_upsert(
        product_id: str | None = None,
        title: str | None = None,
        description: str | None = None,
        brand: str | None = None,
        model: str | None = None,
        variant: str | None = None,
        condition: str | None = None,
        city: str | None = None,
        category: str | None = None,
        search_query: str | None = None,
        min_price: int | None = None,
        clear_min_price: bool = False,
        photos: list[str] | None = None,
        attributes: dict[str, Any] | None = None,
        uncertainties: list[str] | None = None,
    ) -> dict:
        """Сохраняет распознанный по фото товар. При обновлении меняет только явно переданные поля."""
        existing = store.get_product(product_id) if product_id else None
        if product_id and not existing:
            raise AvitoError("Товар не найден")
        supplied = {
            key: value for key, value in {
                "title": title, "description": description, "brand": brand, "model": model,
                "variant": variant, "condition": condition, "city": city, "category": category,
                "search_query": search_query, "min_price": min_price, "photos": photos,
                "attributes": attributes, "uncertainties": uncertainties,
            }.items() if value is not None
        }
        if clear_min_price:
            if min_price is not None:
                raise AvitoError("clear_min_price нельзя сочетать с min_price")
            supplied["min_price"] = None
        data = validate_product({**(existing or {}), **supplied})
        if data.get("photos"):
            data["photos"] = [str(path) for path in validate_images(data["photos"], list(config.upload_roots))]
        return {"product": store.upsert_product(data, product_id), "next": "avito_market_scan"}

    @mcp.tool()
    async def avito_product_draft_get(product_id: str) -> dict:
        """Возвращает карточку товара и последние наблюдения аналогов."""
        product = store.get_product(product_id)
        if not product:
            raise AvitoError("Товар не найден")
        return {"product": product, "observations": store.observations(product_id)}

    @mcp.tool()
    async def avito_market_scan(
        product_id: str,
        query: str | None = None,
        city: str | None = None,
        category: str | None = None,
        max_items: int = 12,
        enrich: int = 8,
    ) -> dict:
        """Собирает свежие цены. Все аналоги сначала pending: включайте в расчёт через avito_comparable_review."""
        product = store.get_product(product_id)
        if not product:
            raise AvitoError("Товар не найден")
        query = (query or product["search_query"]).strip()
        if not query:
            raise AvitoError("Нужен поисковый запрос")
        city_slug = (city or product["city"] or "rossiya").strip("/")
        path = f"/{city_slug}" + (f"/{category.strip('/')}" if category else "")
        max_items = max(1, min(max_items, 25))
        enrich = max(0, min(enrich, max_items))
        async with browser.lock:
            page = await browser.goto(path + "?q=" + quote(query) + "&s=104")
            state = await browser.state(page)
            if state["blocked"]:
                return state
            cards = await page.evaluate(extract.SEARCH_CARDS_JS)
            selected = []
            for card in cards:
                price = parse_price(card.get("price"))
                if price is not None and card.get("id") and card.get("url"):
                    selected.append({**card, "price": price})
                if len(selected) >= max_items:
                    break
            for index, card in enumerate(selected[:enrich]):
                try:
                    detail = await _listing(browser, card["url"])
                    if detail["price_value"] is not None:
                        selected[index] = {
                            **card, **detail, "id": card["id"], "price": detail["price_value"],
                            "evidence": "agent_verified_listing",
                        }
                except AvitoError:
                    selected[index]["enrichment_failed"] = True
            observations = store.add_observations(product_id, selected, source="market_scan")
        return {
            "count": len(observations), "observations": observations,
            "review_required": "Проверьте модель, версию, состояние, комплект, город и доступность. "
                               "Затем вызовите avito_comparable_review с причиной для каждого включения/исключения.",
        }

    @mcp.tool()
    async def avito_comparable_review(observation_ids: list[int], include: bool, reason: str) -> dict:
        """Отмечает однородные аналоги. reason обязателен: чем совпадают или почему исключены."""
        updated = store.review_observations(observation_ids, include=include, reason=reason)
        return {"updated": updated, "review_status": "included" if include else "excluded"}

    @mcp.tool()
    async def avito_price_recommend(
        product_id: str,
        strategy: Literal["quick", "market", "premium"] = "market",
        premium_percent: float = 5,
        rounding_step: int = 100,
        max_age_hours: int = 72,
    ) -> dict:
        """Считает цену только по включённым свежим аналогам. Не изменяет объявления."""
        product = store.get_product(product_id)
        if not product:
            raise AvitoError("Товар не найден")
        cutoff = datetime.now(UTC) - timedelta(hours=max(1, min(max_age_hours, 24 * 30)))
        observations = [
            item for item in store.observations(product_id, included_only=True)
            if datetime.fromisoformat(item["observed_at"]) >= cutoff
        ]
        result = analyze_prices(
            observations, strategy=strategy, premium_percent=premium_percent,
            rounding_step=rounding_step, minimum_price=product.get("min_price"),
        )
        result["comparables"] = [
            {"id": item["id"], "url": item["url"], "price": item["price"],
             "observed_at": item["observed_at"], "reason": item["review_reason"]}
            for item in observations if item["id"] in result["used_observation_ids"]
        ]
        return result


    @mcp.tool()
    async def avito_publication_plan_create(product_id: str, final_price: int) -> dict:
        """Создаёт локальный план публикации. Ничего не отправляет в Авито."""
        product = store.get_product(product_id)
        if not product:
            raise AvitoError("Товар не найден")
        product = validate_product(product, for_publication=True)
        product["photos"] = [str(path) for path in validate_images(product["photos"], list(config.upload_roots))]
        if isinstance(final_price, bool) or not isinstance(final_price, int) or final_price <= 0:
            raise AvitoError("final_price: положительное целое число рублей")
        if product.get("min_price") is not None and final_price < product["min_price"]:
            raise AvitoError("final_price ниже заданного вами min_price")
        payload = {
            "product_id": product_id, "title": product["title"], "description": product["description"],
            "price": final_price, "photos": product["photos"], "city": product["city"],
            "category": product["category"], "attributes": product["attributes"],
        }
        action = store.create_action("publish", product_id, payload)
        return {
            "action": action,
            "approval_required": "Покажите пользователю название, цену, описание, категорию и фото. "
                                 "После явного согласия — avito_publication_fill, затем avito_publication_commit.",
        }

    @mcp.tool()
    async def avito_publication_fill(action_id: str, digest: str) -> dict:
        """Заполняет форму, но НЕ нажимает публикацию. Категорийные поля Hermes проверяет по snapshot."""
        existing = store.get_action(action_id)
        if not existing or existing["kind"] != "publish":
            raise AvitoError("План не является публикацией")
        action = store.claim_action(action_id, digest, expected=("pending", "form_filled", "form_filling"))
        payload = action["payload"]
        try:
            async with browser.lock:
                page = await browser.goto("/additem")
                state = await browser.state(page)
                if state["blocked"]:
                    return {**state, "action": store.set_action(action_id, "form_filled", error="waiting_for_user")}
                already_uploaded = bool(action["result"].get("photos_uploaded"))
                result = await _fill_fields(page, payload, photos=not already_uploaded)
                result["photos_uploaded"] = already_uploaded or result["photos_uploaded"]
                saved = store.set_action(action_id, "form_filled", result=result)
            return {
                "action": saved, "published": False,
                "next": "Дозаполните категорию и обязательные характеристики через avito_click/type. "
                        "Проверьте форму и только после согласия пользователя вызовите avito_publication_commit.",
            }
        except Exception as exc:
            store.set_action(action_id, "form_filled", error=str(exc)[:1000])
            raise

    @mcp.tool()
    async def avito_publication_commit(action_id: str, digest: str) -> dict:
        """Один раз отправляет подготовленную форму. При неясном результате запрещает автоматический повтор."""
        existing = store.get_action(action_id)
        if not existing or existing["kind"] != "publish":
            raise AvitoError("План не является публикацией")
        action = store.claim_action(action_id, digest, expected=("form_filled",))
        payload = action["payload"]
        try:
            async with browser.lock:
                page = await browser.page()
                verification = await _verify_fields(page, payload)
                problems = list(verification["problems"])
                if not action["result"].get("photos_uploaded"):
                    problems.append("photos: файлы не подтверждены при заполнении формы")
                if problems:
                    raise AvitoError("Форма не совпадает с планом: " + "; ".join(problems))
                store.set_action(action_id, "dispatched")
                result = await _save_form(browser, page)
            result["verification"] = verification
            if result["published"]:
                return {"action": store.set_action(action_id, "applied", result=result)}
            return {
                "action": store.set_action(action_id, "outcome_unknown", result=result),
                "retryable": False,
                "next": "Проверьте кабинет вручную. Не публикуйте повторно; затем avito_action_reconcile.",
            }
        except Exception as exc:
            current = store.get_action(action_id)
            status = "outcome_unknown" if current and current["status"] == "dispatched" else "form_filled"
            store.set_action(action_id, status, error=str(exc)[:1000])
            raise

    @mcp.tool()
    async def avito_watch_upsert(
        url: str,
        search_query: str = "",
        city: str = "",
        min_price: int | None = None,
    ) -> dict:
        """Добавляет ваше объявление в наблюдение и запоминает текущую цену."""
        async with browser.lock:
            detail = await _listing(browser, url)
        if not detail.get("id") or detail["price_value"] is None:
            raise AvitoError("Не удалось определить ID и цену объявления")
        existing = store.get_watch(str(detail["id"])) or {}
        watch = store.upsert_watch({
            "item_id": str(detail["id"]), "url": detail["url"], "title": detail.get("title") or "",
            "current_price": detail["price_value"],
            "search_query": search_query or existing.get("search_query") or detail.get("title") or "",
            "city": city or existing.get("city") or detail.get("address") or "",
            "min_price": min_price if min_price is not None else existing.get("min_price"),
            "metadata": {"category": detail.get("params") or ""},
        })
        store.record_watch_price(watch["item_id"], watch["current_price"], kind="own", title=watch["title"], url=watch["url"])
        return {"watch": watch}

    @mcp.tool()
    async def avito_watch_list() -> dict:
        """Список наблюдаемых объявлений."""
        return {"items": store.list_watches()}

    @mcp.tool()
    async def avito_watch_scan(item_id: str, max_competitors: int = 10) -> dict:
        """Обновляет свою цену и собирает свежие предложения. Не меняет цену автоматически."""
        watch = store.get_watch(item_id)
        if not watch:
            raise AvitoError("Объявление не наблюдается")
        async with browser.lock:
            own = await _listing(browser, watch["url"])
            if own["price_value"] is None:
                raise AvitoError("Не удалось прочитать текущую цену")
            store.record_watch_price(item_id, own["price_value"], kind="own", title=own.get("title") or "", url=watch["url"])
            competitors = []
            if watch["search_query"]:
                city = (watch["city"] or "rossiya").strip("/")
                page = await browser.goto(f"/{city}?q={quote(watch['search_query'])}&s=104")
                state = await browser.state(page)
                if not state["blocked"]:
                    cards = await page.evaluate(extract.SEARCH_CARDS_JS)
                    for card in cards:
                        price = parse_price(card.get("price"))
                        if price is None or not card.get("id") or str(card["id"]) == item_id:
                            continue
                        store.record_watch_price(str(card["id"]), price, kind="competitor", title=card.get("title") or "", url=card["url"])
                        competitors.append({"id": card["id"], "url": card["url"], "title": card.get("title"), "price": price})
                        if len(competitors) >= max(1, min(max_competitors, 25)):
                            break
        return {
            "item_id": item_id, "previous_price": watch["current_price"], "current_price": own["price_value"],
            "competitors_unreviewed": competitors, "history": store.price_history(item_id),
            "next": "Проверьте сопоставимость предложений и создайте план только с осмысленной новой ценой.",
        }

    @mcp.tool()
    async def avito_price_plan_create(item_id: str, new_price: int) -> dict:
        """Фиксирует старую и новую цену в одноразовом плане. Ничего не меняет."""
        watch = store.get_watch(item_id)
        if not watch:
            raise AvitoError("Сначала добавьте объявление через avito_watch_upsert")
        if isinstance(new_price, bool) or not isinstance(new_price, int) or new_price <= 0:
            raise AvitoError("new_price: положительное целое число рублей")
        if watch.get("min_price") is not None and new_price < watch["min_price"]:
            raise AvitoError("new_price ниже заданного вами min_price")
        backend = "api" if config.api_configured else "browser"
        action = store.create_action("update_price", item_id, {
            "item_id": item_id, "old_price": watch["current_price"], "new_price": new_price,
            "url": watch["url"], "backend": backend,
        })
        return {
            "action": action,
            "approval_required": "Покажите пользователю старую/новую цену и обоснование. "
                                 "Выполняйте avito_price_plan_execute только после явного согласия.",
        }


    @mcp.tool()
    async def avito_price_plan_execute(action_id: str, digest: str) -> dict:
        """Применяет одноразовый план через официальный API или браузер, затем проверяет результат."""
        existing = store.get_action(action_id)
        if not existing or existing["kind"] != "update_price":
            raise AvitoError("План не является изменением цены")
        action = store.claim_action(action_id, digest)
        payload = action["payload"]
        item_id, new_price = payload["item_id"], payload["new_price"]
        if payload["backend"] == "api":
            store.set_action(action_id, "dispatched")
            try:
                await api.update_price(item_id, new_price)
            except ApiOutcomeUnknown as exc:
                store.set_action(action_id, "outcome_unknown", error=str(exc)[:1000])
                raise
            except Exception as exc:
                store.set_action(action_id, "failed", error=str(exc)[:1000])
                raise
            try:
                detail = await api.get_item(item_id)
            except Exception as exc:
                # The mutation already succeeded at the transport boundary. A failed
                # read-back says nothing about its outcome and must never enable a retry.
                store.set_action(action_id, "outcome_unknown", error=f"Цена отправлена, проверка результата не удалась: {exc}"[:1000])
                raise
            observed = parse_price(detail.get("price") or detail.get("priceValue"))
            if observed == new_price:
                result = {"backend": "api", "item_id": item_id, "verified_price": observed}
                store.record_watch_price(item_id, new_price, kind="own", url=payload["url"])
                return {"action": store.set_action(action_id, "applied", result=result)}
            return {
                "action": store.set_action(action_id, "outcome_unknown", result={"backend": "api", "response": detail}),
                "retryable": False,
            }
        try:
            async with browser.lock:
                page = await browser.goto(f"/items/edit/{item_id}")
                elements = await _elements(page)
                ref = _ref(elements, "price")
                if not ref:
                    raise AvitoError("Поле цены не найдено")
                locator = page.locator(f'[data-mcp-ref="{ref}"]').first
                current = parse_price(await locator.input_value())
                if current != payload["old_price"]:
                    store.set_action(action_id, "failed", error=f"Конфликт: на форме {current}, ожидалось {payload['old_price']}")
                    raise AvitoError("Цена изменилась с момента плана. Создайте новый план на свежих данных")
                await locator.fill(str(new_price))
                if parse_price(await locator.input_value()) != new_price:
                    raise AvitoError("Не удалось проверить значение поля цены")
                store.set_action(action_id, "dispatched")
                result = await _save_form(browser, page)
            if result["published"]:
                store.record_watch_price(item_id, new_price, kind="own", url=payload["url"])
                return {"action": store.set_action(action_id, "applied", result={**result, "backend": "browser"})}
            return {
                "action": store.set_action(action_id, "outcome_unknown", result=result),
                "retryable": False,
                "next": "Проверьте цену в кабинете. Не повторяйте сохранение до reconcile.",
            }
        except Exception as exc:
            current = store.get_action(action_id)
            if current and current["status"] not in {"failed"}:
                store.set_action(action_id, "outcome_unknown" if current["status"] == "dispatched" else "failed", error=str(exc)[:1000])
            raise

    @mcp.tool()
    async def avito_action_get(action_id: str) -> dict:
        """Возвращает план, его payload, digest и текущий результат."""
        action = store.get_action(action_id)
        if not action:
            raise AvitoError("План не найден")
        return {"action": action}

    @mcp.tool()
    async def avito_action_list(limit: int = 20) -> dict:
        """Последние планы публикаций и изменений цены."""
        return {"actions": store.list_actions(limit)}

    @mcp.tool()
    async def avito_action_cancel(action_id: str) -> dict:
        """Отменяет ещё не отправленный план."""
        action = store.get_action(action_id)
        if not action:
            raise AvitoError("План не найден")
        if action["status"] not in {"pending", "form_filled", "failed"}:
            raise AvitoError(f"Отмена в статусе {action['status']} запрещена")
        return {"action": store.set_action(action_id, "cancelled")}

    @mcp.tool()
    async def avito_action_reconcile(action_id: str, outcome: Literal["applied", "failed"], evidence: str) -> dict:
        """Завершает outcome_unknown только после проверки реального состояния объявления."""
        action = store.get_action(action_id)
        if not action:
            raise AvitoError("План не найден")
        if action["status"] not in {"outcome_unknown", "dispatched", "claimed"}:
            raise AvitoError(f"Reconcile не требуется в статусе {action['status']}")
        if len(evidence.strip()) < 10:
            raise AvitoError("Укажите проверяемое доказательство: URL, цену и где вы её увидели")
        return {"action": store.set_action(action_id, outcome, result={"evidence": evidence.strip(), "reconciled_at": utc_now()})}
