# -*- coding: utf-8 -*-
"""ЖелДорЭкспедиция — публичный калькулятор без ключа.

Документация: https://api.jde.ru/dev/api/calculator/calculate-service-cost.html
GET https://api.jde.ru/vD/calculator/price
"""
from __future__ import annotations

from .base import AdapterError, Quote, as_int, cube_side, request_with_retry

URL = "https://api.jde.ru/vD/calculator/price"
SITE = "https://www.jde.ru/online/calculator.html"
UA = "SemenDeliveryCalculator/1.0"


def _request(city_from: dict, city_to: dict, cargo: dict, oversize: bool) -> dict:
    places = int(cargo["places"])
    length = float(cargo.get("length") or 0)
    width = float(cargo.get("width") or 0)
    height = float(cargo.get("height") or 0)
    volume = float(cargo.get("volume") or 0)
    weight = float(cargo.get("weight") or 0)

    params = {
        "from": str(city_from["ids"]["jde"]),
        "to": str(city_to["ids"]["jde"]),
        "weight": round(weight, 3),
        "quantity": places,
        "type": 1,
        "pickup": 1 if cargo.get("pickup") else 0,
        "delivery": 1 if cargo.get("delivery") else 0,
        "pr_ins": 1 if cargo.get("declared_value") else 0,
        "pr_mark": 0,
    }
    if length and width and height:
        params.update({
            "length": round(length, 3),
            "width": round(width, 3),
            "height": round(height, 3),
        })
    else:
        # ЖДЭ принимает либо объём, либо габариты. На volume-only запрос
        # публичный калькулятор иногда отвечает 503, поэтому подставляем
        # эквивалентный куб на одно место.
        side = cube_side(volume / places) if volume > 0 and places else 0.0
        if side:
            params.update({"length": side, "width": side, "height": side})

    if oversize:
        params.update({
            "services": "OVERS",
            "oversizeWeight": round(weight, 3),
            "oversizeVolume": round(volume, 3),
        })
    if cargo.get("declared_value"):
        params["insValue"] = as_int(cargo["declared_value"])

    response = request_with_retry(
        "GET",
        URL,
        params=params,
        timeout=50,
        headers={"User-Agent": UA, "Accept": "application/json"},
    )
    try:
        return response.json()
    except ValueError as exc:
        raise AdapterError("ЖелДорЭкспедиция вернула некорректный ответ", "bad_response") from exc


def _error_text(data: dict) -> str:
    if data.get("error"):
        return str(data["error"])
    services = data.get("services") or []
    for service in services:
        if isinstance(service, dict) and service.get("error"):
            return str(service["error"])
    return "ЖелДорЭкспедиция не рассчитала стоимость"


def quote(city_from: dict, city_to: dict, cargo: dict) -> list[Quote]:
    if not city_from.get("ids", {}).get("jde"):
        raise AdapterError("ЖелДорЭкспедиция не работает в городе отправления", "no_terminal")
    if not city_to.get("ids", {}).get("jde"):
        raise AdapterError("ЖелДорЭкспедиция не работает в городе назначения", "no_terminal")

    oversize = bool(cargo.get("oversize"))
    data = _request(city_from, city_to, cargo, oversize)

    if str(data.get("result")) != "1":
        if not oversize:
            retry = _request(city_from, city_to, cargo, True)
            if str(retry.get("result")) == "1":
                data = retry
                oversize = True
            else:
                raise AdapterError(_error_text(data), "calc_failed")
        else:
            raise AdapterError(_error_text(data), "calc_failed")

    price = as_int(data.get("price"))
    doc = as_int(data.get("price_doc"))
    insurance = as_int(data.get("price_cargins"))
    total = price + doc + insurance

    days_min = as_int(data.get("mindays")) or None
    days_max = as_int(data.get("maxdays")) or None
    days_text = ""
    if days_min and days_max:
        days_text = f"{days_min}–{days_max}"
    elif days_min:
        days_text = str(days_min)

    breakdown = []
    for service in data.get("services") or []:
        if not isinstance(service, dict):
            continue
        item = service.get("item")
        value = service.get("price")
        if item == "terminal":
            label = "Перевозка"
        elif item == "delivery":
            label = "Доставка до двери"
        elif item == "pickup":
            label = "Забор груза"
        else:
            label = str(item)
        breakdown.append({"label": label, "price": as_int(value)})
    if not breakdown:
        breakdown = [{"label": "Перевозка", "price": price}]
    if doc:
        breakdown.append({"label": "Оформление документов", "price": doc})
    if insurance:
        breakdown.append({"label": "Страхование", "price": insurance})

    note = "Тариф с надбавкой за негабарит" if oversize else ""
    return [Quote(
        carrier="jde",
        name="ЖелДорЭкспедиция",
        price=total,
        url=SITE,
        days_min=days_min,
        days_max=days_max,
        days_text=days_text,
        note=note,
        breakdown=breakdown,
        oversize=oversize,
        tariff="сборный груз",
    )]
