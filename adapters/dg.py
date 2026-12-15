# -*- coding: utf-8 -*-
"""DeliveryGoods — онлайн-калькулятор отдельной машины (FTL).

Сайт: https://deliverygoods.ru/calculator
Методы:
    POST https://deliverygoods.ru/api/location-suggestions  {"query": "...", "type": "city"}
    POST https://deliverygoods.ru/api/calculate
"""
from __future__ import annotations

import math
import re
import uuid

from .base import AdapterError, Quote, as_int, door_note, request_with_retry

API_CITIES = "https://deliverygoods.ru/api/location-suggestions"
API_CALC = "https://deliverygoods.ru/api/calculate"
SITE = "https://deliverygoods.ru/calculator"
UA = "SemenDeliveryCalculator/1.0"

# Коды типов кузова из leaflet-calculator.js DeliveryGoods.
CAR_TYPES = {
    "tent": "1",
    "ref": "4",
    "isoterm": "7",
    "tral": "536870912",
}


def _norm(value: str) -> str:
    s = (value or "").lower().replace("ё", "е")
    s = re.sub(r"\bг\.?\s*", " ", s)
    s = re.sub(r"[^0-9a-zа-я]+", " ", s)
    return " ".join(s.split())


def _headers() -> dict:
    return {
        "User-Agent": UA,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Origin": "https://deliverygoods.ru",
        "Referer": SITE,
    }


def _find_city(city: dict) -> dict:
    name = (city.get("name") or "").strip()
    if not name:
        raise AdapterError("DeliveryGoods: не указан город", "no_city")

    response = request_with_retry(
        "POST",
        API_CITIES,
        json={"query": name, "type": "city"},
        timeout=40,
        headers=_headers(),
    )
    try:
        data = response.json()
    except ValueError as exc:
        raise AdapterError("DeliveryGoods вернул некорректный ответ", "bad_response") from exc

    suggestions = data.get("suggestions") or []
    if not suggestions:
        raise AdapterError(f"DeliveryGoods не работает в городе «{name}»", "no_terminal")

    wanted = _norm(name)
    exact = [item for item in suggestions if _norm(item.get("name")) == wanted]
    if exact:
        return exact[0]

    # Названия у DeliveryGoods могут быть с префиксом «г ».
    starts = [item for item in suggestions if _norm(item.get("name")).startswith(wanted)]
    if starts:
        return starts[0]
    return suggestions[0]


def _distance_days(km: float) -> tuple[int | None, int | None, str]:
    if not km or km <= 0:
        return None, None, ""
    low = max(1, int(round(km / 650)))
    high = max(low, int(math.ceil(km / 500)))
    return low, high, f"{low}–{high}" if low != high else str(low)


def quote(city_from: dict, city_to: dict, cargo: dict) -> list[Quote]:
    source = _find_city(city_from)
    target = _find_city(city_to)

    weight = float(cargo["weight"])
    volume = float(cargo["volume"])
    length = float(cargo.get("length") or 0)
    width = float(cargo.get("width") or 0)
    height = float(cargo.get("height") or 0)

    # Для тяжёлых и негабаритных грузов берём трал, иначе тент.
    car = "tral" if (weight > 20000 or volume > 82 or cargo.get("oversize")) else "tent"

    payload = {
        "loadingPoint": source.get("full_address") or source.get("name"),
        "unloadingPoint": target.get("full_address") or target.get("name"),
        "weight": round(weight, 3),
        "volume": round(volume, 3),
        "carType": CAR_TYPES[car],
        "loadingLocationId": source.get("id"),
        "loadingLat": source.get("lat"),
        "loadingLon": source.get("lon"),
        "unloadingLocationId": target.get("id"),
        "unloadingLat": target.get("lat"),
        "unloadingLon": target.get("lon"),
        "calc_id": uuid.uuid4().hex,
        "leg_index": 0,
        "leg_count": 1,
        "calculator_surface": "leaflet",
    }
    for key, value in (("length", length), ("width", width), ("height", height)):
        if value > 0:
            payload[key] = round(value, 3)

    response = request_with_retry(
        "POST",
        API_CALC,
        json=payload,
        timeout=60,
        headers=_headers(),
    )
    try:
        data = response.json()
    except ValueError as exc:
        raise AdapterError("DeliveryGoods вернул некорректный ответ", "bad_response") from exc

    if not data.get("success"):
        message = data.get("error") or data.get("message") or "DeliveryGoods не рассчитал маршрут"
        raise AdapterError(str(message), "calc_failed")

    price = as_int(data.get("cost") or data.get("baseCost"))
    if price <= 0:
        raise AdapterError("DeliveryGoods не вернул стоимость", "calc_failed")

    distance = float(data.get("distance") or 0)
    days_min, days_max, days_text = _distance_days(distance)

    breakdown = [{"label": "Перевозка отдельной машиной", "price": price}]
    note = "Отдельная машина (FTL), цена «под ключ» по рынку"
    extra = door_note(cargo)
    if extra:
        note = f"{note} · {extra}"
    if distance:
        note += f" · {distance:,.0f} км".replace(",", " ")

    return [Quote(
        carrier="dg",
        name="DeliveryGoods",
        price=price,
        url=SITE,
        days_min=days_min,
        days_max=days_max,
        days_text=days_text,
        note=note,
        breakdown=breakdown,
        oversize=car == "tral",
        tariff="отдельная машина",
    )]
