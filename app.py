# -*- coding: utf-8 -*-
"""Сервис расчёта доставки для сайта «Семён».

Запуск локально:
    cd api
    py -m pip install -r requirements.txt
    py app.py

API:
    GET  /api/health
    GET  /api/cities?q=Моск
    POST /api/calc
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed

from flask import Flask, jsonify, request

# При запуске как api.app:app из корня сайта (uWSGI/Passenger) модули
# adapters/ и services/ лежат рядом с этим файлом, а не в sys.path.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from adapters import baikalsr, dg, edost, jde, kit, nrg, pecom
from adapters.base import AdapterError
from services import cities

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("delivery")

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024

CORS_ORIGIN = os.getenv("CORS_ORIGIN", "*")
RATE_LIMIT = int(os.getenv("RATE_LIMIT_PER_MIN", "30"))


@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = CORS_ORIGIN
    response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/<path:_path>", methods=["OPTIONS"])
def options(_path):
    return ("", 204)


def _bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "да")


_hits: dict[str, deque] = {}
_hits_lock = threading.Lock()


def _allow_request() -> bool:
    """Простое ограничение частоты: RATE_LIMIT запросов в минуту с одного IP."""
    if RATE_LIMIT <= 0:
        return True
    ip = request.remote_addr or "unknown"
    now = time.time()
    with _hits_lock:
        queue = _hits.setdefault(ip, deque())
        while queue and now - queue[0] > 60:
            queue.popleft()
        if len(queue) >= RATE_LIMIT:
            return False
        queue.append(now)
        if len(_hits) > 5000:
            for key in [key for key, value in _hits.items() if not value]:
                _hits.pop(key, None)
    return True


def _number(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _cargo(payload: dict) -> dict:
    places = int(_number(payload.get("places"), 1))
    places = max(1, min(places, 50))

    # Поддерживаем оба варианта: суммарные вес/объём либо на одно место.
    if payload.get("weight_place") is not None:
        weight = _number(payload.get("weight_place"), 0) * places
    else:
        weight = _number(payload.get("weight"), 0)

    if payload.get("volume_place") is not None:
        volume = _number(payload.get("volume_place"), 0) * places
    else:
        volume = _number(payload.get("volume"), 0)

    length = max(0.0, _number(payload.get("length"), 0))
    width = max(0.0, _number(payload.get("width"), 0))
    height = max(0.0, _number(payload.get("height"), 0))

    # Габариты передаются для одного места. Если заполнены все три —
    # объём считаем по ним, но не меньше указанного вручную.
    if length and width and height:
        volume = max(volume, length * width * height * places)
    else:
        length = width = height = 0.0

    if weight <= 0:
        raise ValueError("Укажите вес груза")
    if places > 1 and weight < 0.1:
        raise ValueError("Укажите вес одного места")
    if volume < 0:
        raise ValueError("Объём не может быть отрицательным")

    declared = max(0.0, _number(payload.get("declared_value"), 0))
    oversize = payload.get("oversize")
    if oversize is not None:
        oversize = _bool(oversize)
    else:
        oversize = None

    return {
        "places": places,
        "weight": weight,
        "volume": volume,
        "length": length,
        "width": width,
        "height": height,
        "declared_value": declared,
        "oversize": oversize,
        "pickup": _bool(payload.get("pickup"), False),
        "delivery": _bool(payload.get("delivery"), False),
    }


def _run_adapter(key: str, fn, city_from: dict, city_to: dict, cargo: dict):
    try:
        quotes = fn(city_from, city_to, cargo)
        return key, quotes, None
    except AdapterError as exc:
        return key, [], {"carrier": key, "message": exc.message, "code": exc.code}
    except Exception as exc:  # noqa: BLE001 — один перевозчик не должен ломать весь расчёт
        log.exception("Adapter %s failed", key)
        return key, [], {"carrier": key, "message": "Сервис перевозчика временно недоступен", "code": "unavailable"}


CARRIER_NAMES = {
    "pecom": "ПЭК",
    "nrg": "ТК Энергия",
    "jde": "ЖелДорЭкспедиция",
    "kit": "КИТ",
    "baikalsr": "Байкал Сервис",
    "dg": "DeliveryGoods",
    "edost": "eDost",
}


@app.get("/api/health")
def health():
    try:
        count = len(cities.all_cities())
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(exc)}), 500
    return jsonify({
        "ok": True,
        "cities": count,
        "carriers": {
            "pecom": True,
            "nrg": True,
            "jde": True,
            "kit": True,
            "baikalsr": True,
            "dg": True,
            "edost": edost.enabled(),
        },
        "warnings": cities.warnings(),
    })


@app.get("/api/cities")
def city_search():
    query = request.args.get("q", "").strip()
    try:
        limit = max(1, min(int(request.args.get("limit", 12)), 30))
    except ValueError:
        limit = 12
    try:
        return jsonify({"ok": True, "cities": cities.search(query, limit)})
    except Exception as exc:  # noqa: BLE001
        log.exception("City search failed")
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.post("/api/calc")
def calc():
    if not _allow_request():
        return jsonify({"ok": False, "error": "Слишком много запросов. Подождите минуту."}), 429

    started = time.time()
    payload = request.get_json(silent=True) or {}

    try:
        city_from = cities.resolve(payload.get("from"))
        city_to = cities.resolve(payload.get("to"))
        cargo = _cargo(payload.get("cargo") or payload)
    except (ValueError, TypeError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001 — справочник городов может быть недоступен
        log.exception("City resolution failed")
        return jsonify({"ok": False, "error": "Справочник городов временно недоступен"}), 503

    tasks = [
        ("pecom", pecom.quote),
        ("nrg", nrg.quote),
        ("jde", jde.quote),
        ("kit", kit.quote),
        ("baikalsr", baikalsr.quote),
        ("dg", dg.quote),
    ]
    if edost.enabled():
        tasks.append(("edost", edost.quote))

    results = []
    errors = []
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = [
            pool.submit(_run_adapter, key, fn, city_from, city_to, cargo)
            for key, fn in tasks
        ]
        for future in as_completed(futures):
            key, quotes, error = future.result()
            if error:
                error["name"] = CARRIER_NAMES.get(key, key)
                errors.append(error)
            for quote in quotes:
                results.append(quote.as_dict())

    results.sort(key=lambda item: (item["price"], item.get("days_min") or 999))
    if results:
        results[0]["best"] = True
        best_price = results[0]["price"]
        for item in results[1:]:
            item["best"] = False
            item["diff"] = max(0, item["price"] - best_price)

    errors.sort(key=lambda item: CARRIER_NAMES.get(item["carrier"], item["carrier"]).lower())

    elapsed = int((time.time() - started) * 1000)
    return jsonify({
        "ok": True,
        "query": {
            "from": {"name": city_from["name"], "region": city_from.get("region", ""), "label": city_from.get("label") or city_from["name"]},
            "to": {"name": city_to["name"], "region": city_to.get("region", ""), "label": city_to.get("label") or city_to["name"]},
            "cargo": {
                "places": cargo["places"],
                "weight": cargo["weight"],
                "volume": cargo["volume"],
                "length": cargo["length"],
                "width": cargo["width"],
                "height": cargo["height"],
                "declared_value": cargo["declared_value"],
                "oversize": cargo["oversize"],
                "pickup": cargo["pickup"],
                "delivery": cargo["delivery"],
            },
        },
        "results": results,
        "errors": errors,
        "meta": {
            "duration_ms": elapsed,
            "carriers_requested": len(tasks),
            "carriers_answered": len(results),
            "currency": "RUB",
        },
    })


@app.get("/")
def index():
    return jsonify({
        "ok": True,
        "service": "Семён · калькулятор доставки",
        "endpoints": ["/api/health", "/api/cities?q=Москва", "/api/calc"],
    })


if __name__ == "__main__":
    threading.Thread(target=cities.warm, daemon=True).start()
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8787"))
    debug = _bool(os.getenv("FLASK_DEBUG"), False)
    app.run(host=host, port=port, debug=debug)
