# -*- coding: utf-8 -*-
"""ТК «Энергия» — публичный REST-калькулятор.

Калькулятор: https://nrg-tk.pro/client/calculator/iframe/
Метод: POST https://nrg-tk.pro/rest/prices
"""
from __future__ import annotations

from .base import AdapterError, Quote, as_int, cube_side, parse_days, request_with_retry

URL = "https://nrg-tk.pro/rest/prices"
SITE = "https://nrg-tk.pro/client/calculator/iframe/"
UA = "SemenDeliveryCalculator/1.0"


def quote(city_from: dict, city_to: dict, cargo: dict) -> list[Quote]:
    if not city_from.get("ids", {}).get("nrg"):
        raise AdapterError("ТК Энергия не работает в городе отправления", "no_terminal")
    if not city_to.get("ids", {}).get("nrg"):
        raise AdapterError("ТК Энергия не работает в городе назначения", "no_terminal")

    places = int(cargo["places"])
    weight_total = float(cargo["weight"])
    volume_total = float(cargo["volume"])
    length = float(cargo.get("length") or 0)
    width = float(cargo.get("width") or 0)
    height = float(cargo.get("height") or 0)

    if not (length and width and height) and volume_total > 0:
        side = cube_side(volume_total / places)
        length = width = height = side

    items = []
    for _ in range(places):
        items.append({
            "weight": round(weight_total / places, 3),
            "width": round(width, 3),
            "length": round(length, 3),
            "height": round(height, 3),
        })

    payload = {
        "cover": False,
        "idCurrency": 1,
        "idCityFrom": city_from["ids"]["nrg"],
        "idCityTo": city_to["ids"]["nrg"],
        "declaredCargoPrice": max(1, as_int(cargo.get("declared_value"))),
        "items": items,
        "cityFromServices": [],
    }

    response = request_with_retry(
        "POST",
        URL,
        json=payload,
        timeout=50,
        headers={"User-Agent": UA, "Accept": "application/json", "Origin": "https://nrg-tk.pro"},
    )
    try:
        data = response.json()
    except ValueError as exc:
        raise AdapterError("ТК Энергия вернула некорректный ответ", "bad_response") from exc

    transfers = data.get("transfer") or []
    if not transfers:
        message = data.get("error") or data.get("message") or "ТК Энергия не рассчитала маршрут"
        raise AdapterError(str(message), "calc_failed")

    transfer = transfers[0]
    price = as_int(transfer.get("price"))
    oversize = transfer.get("oversize")
    oversize_used = False

    # Если API сам отметил причины негабарита — применяем негабаритный тариф.
    if oversize and oversize.get("price") and (cargo.get("oversize") or oversize.get("places")):
        price = as_int(oversize.get("price"))
        oversize_used = True
    elif cargo.get("oversize") and oversize and oversize.get("price"):
        price = as_int(oversize.get("price"))
        oversize_used = True

    request_price = as_int((data.get("request") or {}).get("price")) if city_from.get("regional") else 0
    delivery_price = as_int((data.get("delivery") or {}).get("price")) if city_to.get("regional") else 0
    service_from = as_int(data.get("priceServiceFrom"))
    insurance = as_int(data.get("priceInsurance"))

    # request/delivery в ответе Энергии — доплата за «региональную доставку»
    # (город-спутник без терминала), а не забор/доставка до двери.
    total = price + request_price + delivery_price + service_from + insurance
    days_min, days_max, days_text = parse_days(
        transfer.get("interval") or f"{transfer.get('minTransferTimeDays')}-{transfer.get('maxTransferTimeDays')}"
    )

    breakdown = [{"label": "Перевозка", "price": price}]
    if request_price:
        breakdown.append({"label": "Подвоз до терминала (регион)", "price": request_price})
    if delivery_price:
        breakdown.append({"label": "Доставка из терминала (регион)", "price": delivery_price})
    if service_from:
        breakdown.append({"label": "Услуги на складе отправления", "price": service_from})
    if insurance:
        breakdown.append({"label": "Страхование", "price": insurance})

    note = "Тариф с надбавкой за негабарит" if oversize_used else ""
    if data.get("priceType") == "express":
        note = (note + " · экспресс-тариф").strip(" ·")
    if cargo.get("delivery") and not city_to.get("regional"):
        note = (note + " · доставку до двери уточните у ТК").strip(" ·")

    return [Quote(
        carrier="nrg",
        name="ТК Энергия",
        price=total,
        url=SITE,
        days_min=days_min,
        days_max=days_max,
        days_text=days_text,
        note=note,
        breakdown=breakdown,
        oversize=oversize_used,
        tariff="авто",
    )]
