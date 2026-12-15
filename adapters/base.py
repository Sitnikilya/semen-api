# -*- coding: utf-8 -*-
"""Общие типы и помощники для адаптеров транспортных компаний."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

import requests


class AdapterError(Exception):
    """Ожидаемая ошибка расчёта у конкретного перевозчика."""

    def __init__(self, message: str, code: str = "carrier_error"):
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass
class Quote:
    carrier: str
    name: str
    price: int
    url: str
    days_min: int | None = None
    days_max: int | None = None
    days_text: str = ""
    note: str = ""
    breakdown: list[dict] = field(default_factory=list)
    oversize: bool = False
    tariff: str = ""

    def as_dict(self) -> dict:
        return {
            "carrier": self.carrier,
            "name": self.name,
            "price": self.price,
            "currency": "RUB",
            "url": self.url,
            "days_min": self.days_min,
            "days_max": self.days_max,
            "days_text": self.days_text,
            "note": self.note,
            "breakdown": self.breakdown,
            "oversize": self.oversize,
            "tariff": self.tariff,
        }


def as_int(value, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def parse_days(text: str | None) -> tuple[int | None, int | None, str]:
    """«15 - 18», «12-24 дней», «3–5» -> (15, 18, «15–18»)."""
    raw = (text or "").strip()
    if not raw:
        return None, None, ""
    match = re.search(r"(\d+)\s*[-–—]\s*(\d+)", raw)
    if match:
        low, high = int(match.group(1)), int(match.group(2))
        return low, high, f"{low}–{high}"
    match = re.search(r"(\d+)", raw)
    if match:
        value = int(match.group(1))
        return value, value, str(value)
    return None, None, raw


def cube_side(volume_m3: float) -> float:
    """Подбирает сторону куба под объём — для API, которым нужны габариты."""
    if volume_m3 <= 0:
        return 0.0
    return round(volume_m3 ** (1 / 3), 3)


def door_note(cargo: dict) -> str:
    """Пометка, если забор/доставка до двери не входят в расчёт адаптера."""
    pickup = bool(cargo.get("pickup"))
    delivery = bool(cargo.get("delivery"))
    if pickup and delivery:
        return "Забор и доставка не включены — уточните у ТК"
    if pickup:
        return "Забор не включён — уточните у ТК"
    if delivery:
        return "Доставка не включена — уточните у ТК"
    return ""


RETRY_STATUSES = (429, 500, 502, 503, 504)


def request_with_retry(method: str, url: str, attempts: int = 3, **kwargs) -> requests.Response:
    """Запрос к калькулятору ТК с повторами при 5xx/429 и сетевой ошибке."""
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            response = requests.request(method, url, **kwargs)
            if response.status_code in RETRY_STATUSES and attempt < attempts - 1:
                time.sleep(0.6 * (attempt + 1))
                continue
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            last_error = exc
            if attempt >= attempts - 1:
                raise
            time.sleep(0.6 * (attempt + 1))
    if last_error:
        raise last_error
    raise RuntimeError("Запрос не выполнен")
