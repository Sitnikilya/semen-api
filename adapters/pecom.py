# -*- coding: utf-8 -*-
"""ПЭК — публичный калькулятор без ключа и регистрации.

Документация: https://pecom.ru/business/developers/api_public/
GET http://calc.pecom.ru/bitrix/components/pecom/calc/ajax.php
"""
from __future__ import annotations

from .base import AdapterError, Quote, as_int, parse_days, request_with_retry

URL = "http://calc.pecom.ru/bitrix/components/pecom/calc/ajax.php"
SITE = "https://pecom.ru/services-are/shipping-request/"
UA = "SemenDeliveryCalculator/1.0"

MAX_LENGTH = 13.4
MAX_WIDTH = 2.42
MAX_HEIGHT = 2.45
MAX_WEIGHT = 20000
MAX_VOLUME = 80


def _request(city_from: dict, city_to: dict, cargo: dict, oversize: int) -> dict:
    places = int(cargo["places"])
    weight_place = float(cargo["weight"]) / places
    volume_place = float(cargo["volume"]) / places
    length = float(cargo.get("length") or 0)
    width = float(cargo.get("width") or 0)
    height = float(cargo.get("height") or 0)

    params: list[tuple[str, str]] = []
    for index in range(places):
        params.extend([
            (f"places[{index}][]", f"{width:.3f}"),
            (f"places[{index}][]", f"{length:.3f}"),
            (f"places[{index}][]", f"{height:.3f}"),
            (f"places[{index}][]", f"{volume_place:.3f}"),
            (f"places[{index}][]", f"{weight_place:.3f}"),
            (f"places[{index}][]", str(oversize)),
            (f"places[{index}][]", "0"),
        ])

    params.extend([
        ("take[town]", str(city_from["ids"]["pecom"])),
        ("deliver[town]", str(city_to["ids"]["pecom"])),
    ])

    response = request_with_retry(
        "GET",
        URL,
        params=params,
        timeout=45,
        headers={"User-Agent": UA, "Accept": "application/json"},
    )
    try:
        return response.json()
    except ValueError as exc:
        raise AdapterError("ПЭК вернул некорректный ответ", "bad_response") from exc


def _error_text(data: dict) -> str:
    errors = data.get("error") or []
    if isinstance(errors, str):
        errors = [errors]
    text = " ".join(str(e) for e in errors)
    if "Размеры груза не должны превышать" in text:
        return (
            "ПЭК не принимает такие габариты: максимум "
            f"{MAX_LENGTH:g} × {MAX_WIDTH:g} × {MAX_HEIGHT:g} м, "
            f"{MAX_WEIGHT:,} кг, {MAX_VOLUME} м³".replace(",", " ")
        )
    if "Автопервозка по данному маршруту не осуществляется" in text or "Автоперевозка по данному маршруту не осуществляется" in text:
        return "ПЭК не выполняет автоперевозку по этому маршруту"
    if "Авиаперевозка по данному маршруту не осуществляется" in text:
        return "ПЭК не выполняет авиаперевозку по этому маршруту"
    return text or "ПЭК не рассчитал стоимость"


def quote(city_from: dict, city_to: dict, cargo: dict) -> list[Quote]:
    if not city_from.get("ids", {}).get("pecom"):
        raise AdapterError("ПЭК не работает в городе отправления", "no_terminal")
    if not city_to.get("ids", {}).get("pecom"):
        raise AdapterError("ПЭК не работает в городе назначения", "no_terminal")

    forced_oversize = 1 if cargo.get("oversize") else 0
    data = _request(city_from, city_to, cargo, forced_oversize)
    line = data.get("autonegabarit") or data.get("auto")

    # Если габариты не прошли, пробуем с признаком негабарита.
    if not line and not forced_oversize:
        data = _request(city_from, city_to, cargo, 1)
        line = data.get("autonegabarit") or data.get("auto")

    if not line:
        raise AdapterError(_error_text(data), "calc_failed")

    line_price = as_int(line[2])
    take = as_int(data["take"][2]) if data.get("take") else 0
    deliver = as_int(data["deliver"][2]) if data.get("deliver") else 0
    pickup = bool(cargo.get("pickup"))
    delivery = bool(cargo.get("delivery"))

    total = line_price + (take if pickup else 0) + (deliver if delivery else 0)
    days_min, days_max, days_text = parse_days(data.get("periods_days"))

    breakdown = [{"label": "Перевозка", "price": line_price}]
    if pickup:
        breakdown.append({"label": "Забор груза", "price": take})
    if delivery:
        breakdown.append({"label": "Доставка до двери", "price": deliver})

    oversize_used = bool(data.get("autonegabarit"))
    note = "Тариф с надбавкой за негабарит" if oversize_used else ""
    if data.get("error"):
        # Расчёт есть, но перевозчик вернул предупреждение — показываем его мягко.
        extra = _error_text(data)
        if extra and "не осуществляется" not in extra:
            note = (note + " · " + extra).strip(" ·")

    return [Quote(
        carrier="pecom",
        name="ПЭК",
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
