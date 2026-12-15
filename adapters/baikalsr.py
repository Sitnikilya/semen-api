# -*- coding: utf-8 -*-
"""Байкал Сервис — публичный калькулятор на request.baikalsr.ru.

Сайт: https://request.baikalsr.ru/calculator/
Схема:
    GET  /calculator/            -> CSRF-токен и cookie сессии
    GET  /json/fias-cities?text=...
    POST /json/fias-station-data  guid=<guid>
    POST /json/calculator         multipart/form-data
"""
from __future__ import annotations

import re
import uuid
from datetime import date

import requests

from .base import AdapterError, Quote, as_int, door_note, parse_days

BASE = "https://request.baikalsr.ru"
SITE = BASE + "/calculator/"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"


def _norm(value: str) -> str:
    s = (value or "").lower().replace("ё", "е")
    s = re.sub(r"\bг\.?\s*", " ", s)
    s = re.sub(r"\s*\([^)]*\)\s*", " ", s)
    s = re.sub(r"[^0-9a-zа-я]+", " ", s)
    return " ".join(s.split())


def _session() -> tuple[requests.Session, dict]:
    session = requests.Session()
    session.headers.update({"User-Agent": UA})
    try:
        page = session.get(SITE, timeout=40)
        page.raise_for_status()
    except requests.RequestException as exc:
        raise AdapterError("Байкал Сервис временно недоступен", "unavailable") from exc

    match = re.search(r'name=["\']csrf-token["\']\s+content=["\']([^"\']+)"', page.text)
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json, text/plain, */*",
        "Referer": SITE,
        "Origin": BASE,
    }
    if match:
        headers["X-CSRF-Token"] = match.group(1)
    return session, headers


def _find_city(session: requests.Session, headers: dict, city: dict) -> dict:
    name = (city.get("name") or "").strip()
    if not name:
        raise AdapterError("Байкал Сервис: не указан город", "no_city")

    try:
        response = session.get(
            BASE + "/json/fias-cities",
            params={"text": name},
            headers=headers,
            timeout=40,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AdapterError("Байкал Сервис временно недоступен", "unavailable") from exc

    if not isinstance(data, list) or not data:
        raise AdapterError(f"Байкал Сервис не работает в городе «{name}»", "no_terminal")

    wanted = _norm(name)
    exact = [item for item in data if _norm(item.get("name")) == wanted]
    # Город (type=3) приоритетнее района/посёлка (type=4).
    exact.sort(key=lambda item: 0 if item.get("type") == 3 else 1)
    if exact:
        return exact[0]

    starts = [item for item in data if _norm(item.get("name")).startswith(wanted)]
    starts.sort(key=lambda item: 0 if item.get("type") == 3 else 1)
    if starts:
        return starts[0]

    raise AdapterError(f"Байкал Сервис не работает в городе «{name}»", "no_terminal")


def _station(session: requests.Session, headers: dict, city: dict) -> dict:
    try:
        response = session.post(
            BASE + "/json/fias-station-data",
            data={"guid": city["guid"]},
            headers=headers,
            timeout=40,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AdapterError("Байкал Сервис временно недоступен", "unavailable") from exc

    affiliate = data.get("affiliate") or {}
    terminals = affiliate.get("terminals") or data.get("terminals") or []
    if not terminals:
        raise AdapterError(
            f"Байкал Сервис не работает в городе «{city.get('name', '')}»",
            "no_terminal",
        )

    station = dict(([item for item in terminals if item.get("base") == 1] or terminals)[0])
    calendar = data.get("calendar") or []
    station["calendar"] = calendar
    return station


def _pick_date(station: dict) -> str:
    calendar = station.get("calendar") or []
    if calendar and calendar[0].get("date"):
        return calendar[0]["date"]
    # Если календарь приёма пуст, отправляем сегодняшнюю дату.
    return date.today().strftime("%Y-%m-%d")


def quote(city_from: dict, city_to: dict, cargo: dict) -> list[Quote]:
    session, headers = _session()

    source_city = _find_city(session, headers, city_from)
    target_city = _find_city(session, headers, city_to)
    source_station = _station(session, headers, source_city)
    target_station = _station(session, headers, target_city)

    places = int(cargo["places"])
    weight = float(cargo["weight"])
    volume = float(cargo["volume"])
    length = float(cargo.get("length") or 0)
    width = float(cargo.get("width") or 0)
    height = float(cargo.get("height") or 0)
    declared = max(1, as_int(cargo.get("declared_value")))

    # «Макс. вес» на сайте — ограничение веса одного места, по умолчанию 1000 кг.
    max_weight = max(1000.0, weight / max(1, places))

    form = {
        "currency": "RUB",
        "departure[cityguid]": source_city["guid"],
        "departure[terminal]": source_station.get("id"),
        "departure[date]": _pick_date(source_station),
        "destination[cityguid]": target_city["guid"],
        "destination[terminal]": target_station.get("id"),
        "transport[]": ["auto", "avia", "mgg"],
        "cargo[summarycargo][length]": round(length, 3) if length else "",
        "cargo[summarycargo][width]": round(width, 3) if width else "",
        "cargo[summarycargo][height]": round(height, 3) if height else "",
        "cargo[summarycargo][maxweight]": round(max_weight, 3),
        "cargo[summarycargo][volume]": round(volume, 3),
        "cargo[summarycargo][weight]": round(weight, 3),
        "cargo[summarycargo][units]": places,
        "cargo[summarycargo][type]": "",
        "cargo[summarycargo][typename]": "Оборудование",
        "cargo[summarycargo][oversized]": 1 if cargo.get("oversize") else 0,
        "cargo[summarycargo][estimatedcost]": declared,
        "id": uuid.uuid4().hex,
    }

    try:
        response = session.post(
            BASE + "/json/calculator",
            data=form,
            headers=headers,
            timeout=90,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise AdapterError("Байкал Сервис временно недоступен", "unavailable") from exc

    auto = (data.get("transport") or {}).get("auto") or {}
    total = as_int(auto.get("total"))
    if total <= 0:
        messages = []
        for block in (auto.get("departure"), auto.get("cargo"), auto.get("destination")):
            for service in (block or {}).get("services") or []:
                text = service.get("description") or service.get("name")
                if text:
                    messages.append(str(text))
        raise AdapterError(
            "; ".join(messages) or "Байкал Сервис не рассчитал этот груз",
            "calc_failed",
        )

    breakdown: list[dict] = []
    for block in (auto.get("departure"), auto.get("cargo"), auto.get("destination")):
        for service in (block or {}).get("services") or []:
            cost = as_int(service.get("cost"))
            if cost:
                breakdown.append({"label": str(service.get("name") or "Услуга"), "price": cost})
    if not breakdown:
        breakdown = [{"label": "Перевозка", "price": total}]

    transit = auto.get("transit") or {}
    days_min = as_int(transit.get("int")) or as_int(transit.get("min")) or None
    days_max = as_int(transit.get("max")) or days_min
    days_text = ""
    if days_min:
        days_text = f"{days_min}–{days_max}" if days_max and days_max != days_min else str(days_min)
    else:
        days_min, days_max, days_text = parse_days(auto.get("term"))

    oversize = as_int((auto.get("cargo") or {}).get("oversized")) > 0
    note = "Тариф с надбавкой за негабарит" if oversize else ""
    extra = door_note(cargo)
    if extra:
        note = f"{note} · {extra}" if note else extra

    return [Quote(
        carrier="baikalsr",
        name="Байкал Сервис",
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
