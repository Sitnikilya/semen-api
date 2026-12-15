# -*- coding: utf-8 -*-
"""Необязательный адаптер eDost.

eDost — платный агрегатор, который сам считает ПЭК, Деловые Линии,
Энергию, ЖелДорЭкспедицию, КИТ, GTD и другие ТК.
Документация: https://edost.ru/kln/help.html

Включается переменными окружения:
    EDOST_ID=...
    EDOST_PASSWORD=...
    EDOST_FROM_CITY=Уссурийск   # город, указанный в кабинете eDost

Важно: в eDost город отправления задаётся в личном кабинете, в запросе
передаётся только город назначения.
"""
from __future__ import annotations

import os
import xml.etree.ElementTree as ET

from .base import AdapterError, Quote, as_int, cube_side, parse_days, request_with_retry

URL = "http://api.edost.ru/api2.php"
SITE = "https://www.edost.ru/"
UA = "SemenDeliveryCalculator/1.0"


def enabled() -> bool:
    return bool(os.getenv("EDOST_ID") and os.getenv("EDOST_PASSWORD"))


def _from_city() -> str:
    return (os.getenv("EDOST_FROM_CITY") or "Уссурийск").strip()


def _norm(value: str) -> str:
    return "".join(ch for ch in (value or "").lower().replace("ё", "е") if ch.isalnum())


def quote(city_from: dict, city_to: dict, cargo: dict) -> list[Quote]:
    if not enabled():
        raise AdapterError("eDost не подключён", "disabled")
    if _norm(city_from.get("name", "")) != _norm(_from_city()):
        raise AdapterError(
            f"eDost настроен на отправку из «{_from_city()}»",
            "wrong_origin",
        )

    places = int(cargo["places"])
    weight = float(cargo["weight"]) / places
    length = float(cargo.get("length") or 0)
    width = float(cargo.get("width") or 0)
    height = float(cargo.get("height") or 0)
    if not (length and width and height):
        side = cube_side(float(cargo.get("volume") or 0) / places)
        length = width = height = side

    data = {
        "id": os.environ["EDOST_ID"],
        "p": os.environ["EDOST_PASSWORD"],
        "to_city": city_to.get("name", "").encode("cp1251", errors="replace"),
        "weight": f"{weight:.3f}",
        "ln": f"{length:.3f}",
        "wd": f"{width:.3f}",
        "hg": f"{height:.3f}",
    }
    declared = as_int(cargo.get("declared_value"))
    if declared > 0:
        data["strah"] = str(declared)

    response = request_with_retry(
        "POST",
        URL,
        data=data,
        timeout=50,
        headers={"User-Agent": UA, "Accept": "text/xml"},
    )

    try:
        root = ET.fromstring(response.content)
    except ET.ParseError as exc:
        raise AdapterError("eDost вернул некорректный ответ", "bad_response") from exc

    stat = (root.findtext("stat") or "").strip()
    if stat not in ("1", "2"):
        message = root.findtext("error") or root.findtext("message") or "eDost не рассчитал доставку"
        raise AdapterError(str(message), "calc_failed")

    results: list[Quote] = []
    for tarif in root.findall("tarif"):
        price = as_int(tarif.findtext("price"))
        if price <= 0:
            continue
        company = (tarif.findtext("company") or "ТК").strip()
        name = (tarif.findtext("name") or "").strip()
        day = (tarif.findtext("day") or "").strip()
        days_min, days_max, days_text = parse_days(day)
        results.append(Quote(
            carrier="edost",
            name=company,
            price=price,
            url=SITE,
            days_min=days_min,
            days_max=days_max,
            days_text=days_text,
            note=f"через eDost · {name}" if name else "через eDost",
            breakdown=[{"label": name or "Доставка", "price": price}],
            tariff=name,
        ))

    if not results:
        raise AdapterError("eDost не вернул ни одного тарифа", "empty")
    return results
