# -*- coding: utf-8 -*-
"""КИТ — калькулятор на tk-kit.ru.

Сайт: https://tk-kit.ru/order
Схема (без ключа и без авторизации):
    GET  /order                                                -> CSRF и cookie сессии
    GET  /site/autocomplete-city-to?is_active=1&term=...       -> код города
    GET  /brandNewOrderModule/brand-new-order/update-direction-data
         ?cityCode=...&direction=from|to&frType=cargo           -> терминалы
    POST /brandNewOrderModule/brand-new-order/calculate-new-test
         multipart/form-data с CSRF                               -> тарифы
"""
from __future__ import annotations

import re
import threading
from datetime import date, timedelta

import requests

from .base import AdapterError, Quote, as_int, door_note, parse_days

BASE = "https://tk-kit.ru"
SITE = BASE + "/order"
PAGE_URL = BASE + "/order"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"

_HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "ru-RU,ru;q=0.9",
}

_city_lock = threading.Lock()
_city_cache: dict[str, dict] = {}

_terminal_lock = threading.Lock()
_terminal_cache: dict[tuple[str, str], list[dict]] = {}


def _norm(value: str) -> str:
    s = (value or "").lower().replace("ё", "е")
    s = re.sub(r"\bг\.?\s*", " ", s)
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[^0-9a-zа-я]+", " ", s)
    return " ".join(s.split())


def _session() -> tuple[requests.Session, str]:
    session = requests.Session()
    session.headers.update(_HEADERS)
    try:
        page = session.get(PAGE_URL, timeout=40)
        page.raise_for_status()
    except requests.RequestException as exc:
        raise AdapterError("КИТ временно недоступен", "unavailable") from exc
    match = re.search(r'name=["\']_csrf["\']\s+value=["\']([^"\']+)"', page.text)
    if not match:
        match = re.search(r'name=["\']csrf-token["\']\s+content=["\']([^"\']+)"', page.text)
    if not match:
        raise AdapterError("КИТ не выдал токен расчёта", "unavailable")
    return session, match.group(1)


def _ajax_headers(csrf: str) -> dict:
    return {
        "X-Requested-With": "XMLHttpRequest",
        "X-CSRF-Token": csrf,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Referer": SITE,
        "Origin": BASE,
    }


def _find_city(session: requests.Session, csrf: str, city: dict) -> dict:
    name = (city.get("name") or "").strip()
    if not name:
        raise AdapterError("КИТ: не указан город", "no_city")

    key = _norm(name)
    with _city_lock:
        cached = _city_cache.get(key)
    if cached:
        return cached

    try:
        response = session.get(
            BASE + "/site/autocomplete-city-to",
            params={"is_active": 1, "term": name},
            headers=_ajax_headers(csrf),
            timeout=40,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AdapterError("КИТ временно недоступен", "unavailable") from exc

    if not isinstance(data, list) or not data:
        raise AdapterError(f"КИТ не работает в городе «{name}»", "no_terminal")

    exact = [item for item in data if _norm(item.get("value")) == key]
    chosen = (exact or data)[0]
    if not chosen.get("id"):
        raise AdapterError(f"КИТ не работает в городе «{name}»", "no_terminal")

    with _city_lock:
        _city_cache[key] = chosen
    return chosen


def _terminals(session: requests.Session, csrf: str, city_code: str, direction: str) -> list[dict]:
    key = (city_code, direction)
    with _terminal_lock:
        cached = _terminal_cache.get(key)
    if cached:
        return cached

    try:
        response = session.get(
            BASE + "/brandNewOrderModule/brand-new-order/update-direction-data",
            params={"cityCode": city_code, "direction": direction, "frType": "cargo"},
            headers=_ajax_headers(csrf),
            timeout=40,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AdapterError("КИТ временно недоступен", "unavailable") from exc

    raw = (data.get("terminals") if isinstance(data, dict) else None) or []
    terminals: list[dict] = []
    for item in raw:
        if isinstance(item, dict):
            if item.get("id") not in (None, ""):
                terminals.append(item)
        elif isinstance(item, (str, int)) and str(item).isdigit():
            # Иногда КИТ отдаёт просто список кодов терминалов.
            terminals.append({"id": str(item), "text": ""})
    if not terminals:
        raise AdapterError("У КИТ нет терминала в этом городе", "no_terminal")

    with _terminal_lock:
        _terminal_cache[key] = terminals
    return terminals


def _pick_terminal(terminals: list[dict]) -> dict:
    main = [
        item for item in terminals
        if str(item.get("isMain") or item.get("main") or item.get("base") or "") in ("1", "True", "true")
    ]
    return (main or terminals)[0]


def _breakdown(data: dict, total: int) -> list[dict]:
    groups = data.get("detailGroups") or {}
    result: list[dict] = []
    for name in ("main", "insurance", "docs", "additional", "other"):
        for item in groups.get(name) or []:
            price = as_int(item.get("cost"))
            if price:
                result.append({"label": str(item.get("name") or "Услуга"), "price": price})
    if not result:
        for item in data.get("detail") or []:
            price = as_int(item.get("cost"))
            if price:
                result.append({"label": str(item.get("name") or "Услуга"), "price": price})
    return result or [{"label": "Перевозка", "price": total}]


def quote(city_from: dict, city_to: dict, cargo: dict) -> list[Quote]:
    session, csrf = _session()

    source = _find_city(session, csrf, city_from)
    target = _find_city(session, csrf, city_to)

    from_terminals = _terminals(session, csrf, str(source["id"]), "from")
    to_terminals = _terminals(session, csrf, str(target["id"]), "to")

    places = int(cargo["places"])
    weight = float(cargo["weight"])
    volume = float(cargo["volume"])
    # КИТ не считает без объявленной стоимости; минимум, который принимает
    # калькулятор, — 100 ₽.
    declared = max(100, as_int(cargo.get("declared_value")))

    send_date = (date.today() + timedelta(days=1)).strftime("%d/%m/%Y")

    form = {
        "_csrf": csrf,
        "BrandNewOrderKitForm[orderStep]": "calculate",
        "BrandNewOrderKitForm[frType]": "cargo",
        "BrandNewOrderKitForm[clientHostName]": "tk-kit.ru",
        "BrandNewOrderKitForm[cityFromName]": source.get("value") or city_from.get("name"),
        "BrandNewOrderKitForm[cityFromCode]": source["id"],
        "BrandNewOrderKitForm[cityToName]": target.get("value") or city_to.get("name"),
        "BrandNewOrderKitForm[cityToCode]": target["id"],
        "BrandNewOrderKitForm[sendingType]": "pills-terminal-tab",
        "BrandNewOrderKitForm[sendingTerminal]": _pick_terminal(from_terminals)["id"],
        "BrandNewOrderKitForm[sendingTerminalDate]": send_date,
        "BrandNewOrderKitForm[sendingTerminalTime]": "10:00",
        "BrandNewOrderKitForm[receivingType]": "pills-terminal-tab",
        "BrandNewOrderKitForm[receivingTerminal]": _pick_terminal(to_terminals)["id"],
        "BrandNewOrderKitForm[receivingPvz]": "0",
        "BrandNewOrderKitForm[cargoType]": "pills-total-tab",
        "BrandNewOrderKitForm[cargoTypes]": "Z01",
        "BrandNewOrderKitForm[weight]": round(weight, 3),
        "BrandNewOrderKitForm[volume]": round(volume, 3),
        "BrandNewOrderKitForm[parametersSwitch]": "on",
        "BrandNewOrderKitForm[unit]": "cm",
        "BrandNewOrderKitForm[dimensionType]": "pills-volume-tab",
        "BrandNewOrderKitForm[shipmentTrackingInfo]": "on",
        "BrandNewOrderKitForm[places]": places,
        "BrandNewOrderKitForm[declaredValue]": declared,
        "BrandNewOrderKitForm[calculateStatus]": "0",
        "BrandNewOrderKitForm[cargoMethods]": "01",
        "BrandNewOrderKitForm[orderCurrency]": "RUB",
        "BrandNewOrderKitForm[payer]": "SE",
        "BrandNewOrderKitForm[testGroup]": "A",
    }

    try:
        response = session.post(
            BASE + "/brandNewOrderModule/brand-new-order/calculate-new-test",
            data=form,
            headers=_ajax_headers(csrf),
            timeout=90,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AdapterError("КИТ временно недоступен", "unavailable") from exc

    if not isinstance(data, dict) or not data.get("success"):
        message = data.get("message") if isinstance(data, dict) else None
        if message is None and isinstance(data, dict):
            message = data.get("error")
        if isinstance(message, dict):
            message = "; ".join(str(value) for value in message.values() if value)
        raise AdapterError(str(message or "КИТ не рассчитал этот груз"), "calc_failed")

    quotes: list[Quote] = []
    for item in data.get("data") or []:
        if not isinstance(item, dict):
            continue
        # В ответе бывают служебные строки без графика перевозки
        # (например, авиатариф с ценой за килограмм).
        if not item.get("transportationSchedule") or not item.get("sendingType"):
            continue
        total = as_int(item.get("amount"))
        if total <= 0:
            continue
        days_min, days_max, days_text = parse_days(item.get("term"))
        tariff = str(item.get("type") or "сборный груз")
        note = door_note(cargo)
        if item.get("arrivalDate"):
            arrival = f"прибытие {item['arrivalDate']}"
            note = f"{note} · {arrival}" if note else arrival
        quotes.append(Quote(
            carrier="kit",
            name="КИТ",
            price=total,
            url=SITE,
            days_min=days_min,
            days_max=days_max,
            days_text=days_text,
            note=note,
            breakdown=_breakdown(item, total),
            oversize=bool(cargo.get("oversize")),
            tariff=tariff.lower(),
        ))

    if not quotes:
        raise AdapterError("КИТ не рассчитал этот груз", "calc_failed")
    return quotes
