# -*- coding: utf-8 -*-
"""Единый справочник городов для калькулятора доставки.

Источники:
  * ПЭК      — https://pecom.ru/ru/calc/towns.php
  * Энергия  — https://nrg-tk.pro/rest/cities
  * ЖДЭ      — https://api.jde.ru/vD/geo/search?mode=1

Справочник собирается в память и кэшируется на диск на 24 часа.
Если один из источников недоступен, используются данные остальных.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".cache")
CACHE_FILE = os.path.join(CACHE_DIR, "cities.json")
CACHE_TTL = 24 * 60 * 60
TIMEOUT = 40
UA = "SemenDeliveryCalculator/1.0 (+https://xn----8sbnabavqmldvufr3co.xn--p1ai)"

POPULAR = [
    "Москва", "Санкт-Петербург", "Владивосток", "Уссурийск", "Хабаровск",
    "Новосибирск", "Екатеринбург", "Краснодар", "Ростов-на-Дону", "Казань",
    "Самара", "Красноярск", "Иркутск", "Чита", "Благовещенск",
]

_lock = threading.Lock()
_cities: list[dict] | None = None
_warnings: list[str] = []


def norm(value: str) -> str:
    """Нормализация названия для поиска и склейки."""
    s = (value or "").lower().replace("ё", "е")
    s = re.sub(r"\bг\.?\s*", " ", s)
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"[^0-9a-zа-я]+", " ", s)
    return " ".join(s.split())


def _get_json(url: str, params: dict | None = None):
    response = requests.get(
        url,
        params=params,
        timeout=TIMEOUT,
        headers={"User-Agent": UA, "Accept": "application/json"},
    )
    response.raise_for_status()
    return response.json()


def _fetch_pecom() -> list[dict]:
    data = _get_json("https://pecom.ru/ru/calc/towns.php")
    result = []
    for _branch, towns in (data or {}).items():
        if not isinstance(towns, dict):
            continue
        for town_id, name in towns.items():
            if not name:
                continue
            # Ключ верхнего уровня у ПЭК — филиал («Москва Восток», «Артем»),
            # а не регион, поэтому регион для склейки не используем.
            result.append({
                "name": str(name).strip(),
                "region": "",
                "source": "pecom",
                "id": str(town_id),
            })
    return result


def _fetch_nrg() -> list[dict]:
    data = _get_json("https://nrg-tk.pro/rest/cities")
    result = []
    for city in (data or {}).get("cityList", []):
        if not city.get("isActive", True):
            continue
        name = (city.get("name") or "").strip()
        if not name:
            continue
        region = ((city.get("cityState") or {}).get("title") or "").strip()
        result.append({
            "name": name,
            "region": region,
            "source": "nrg",
            "id": city.get("id"),
            "regional": bool(city.get("isRegionalDelivery")),
        })
    return result


def _fetch_jde() -> list[dict]:
    data = _get_json("https://api.jde.ru/vD/geo/search?mode=1")
    result = []
    seen = set()
    for branch in data or []:
        name = (branch.get("city") or branch.get("title") or "").strip()
        code = str(branch.get("code") or "").strip()
        if not name or not code:
            continue
        # В справочнике ЖДЭ бывает несколько терминалов в одном городе.
        key = (norm(name), code)
        if key in seen:
            continue
        seen.add(key)
        result.append({
            "name": name,
            "region": "",
            "source": "jde",
            "id": code,
            "title": (branch.get("title") or "").strip(),
        })
    return result


def _merge(rows: list[dict]) -> list[dict]:
    """Склеивает города разных перевозчиков по названию и региону.

    Правила:
      * город с регионом присоединяется к группе с тем же названием, если
        регионы совместимы (пусто, вложены или совпадают);
      * город без региона присоединяется, только если группа с таким
        названием ровно одна — иначе создаётся отдельная «безымянная»
        группа, чтобы не подставить чужой id (например, Советск);
      * названия в скобках («Воздвиженка (Уссурийск)») дают алиас без
        уточнения — по нему тоже работает поиск.
    """
    groups: list[dict] = []

    def compatible(a: str, b: str) -> bool:
        if not a or not b:
            return not a and not b
        return a in b or b in a

    def add(row: dict) -> None:
        name = row["name"].strip()
        region = (row.get("region") or "").strip()
        n_name, n_region = norm(name), norm(region)

        same = [g for g in groups if g["_name"] == n_name]
        target = None

        if n_region:
            for group in same:
                if compatible(group["_region"], n_region):
                    target = group
                    break
        elif len(same) == 1:
            target = same[0]

        if target is None:
            target = {
                "_name": n_name,
                "_region": n_region,
                "name": name,
                "region": region,
                "ids": {},
                "aliases": set(),
            }
            groups.append(target)
        else:
            # Для отображения выбираем более короткое «чистое» название.
            if "(" not in name and (len(name) < len(target["name"]) or "(" in target["name"]):
                target["name"] = name
            if region and (not target["region"] or len(region) < len(target["region"])):
                target["region"] = region

        target["ids"].setdefault(row["source"], row["id"])
        if row["source"] == "nrg":
            target["nrg_regional"] = bool(row.get("regional"))

        # Алиас без уточнения в скобках: «Воздвиженка (Уссурийск)» -> «Воздвиженка».
        base = re.sub(r"\s*\([^)]*\)\s*", " ", name).strip()
        if base and base != name:
            target["aliases"].add(base)

    # Сначала Энергия (у неё есть регионы), затем ПЭК и ЖДЭ (без регионов).
    order = {"nrg": 0, "pecom": 1, "jde": 2}
    for row in sorted(rows, key=lambda r: order.get(r["source"], 3)):
        add(row)

    result = []
    for group in groups:
        name = group["name"]
        region = group["region"]
        if norm(region) == norm(name):
            region = ""
        label = f"{name}, {region}" if region else name
        aliases = sorted({a for a in group["aliases"] if a and norm(a) != norm(name)})
        result.append({
            "name": name,
            "region": region,
            "label": label,
            "aliases": aliases,
            "ids": group["ids"],
            "nrg_regional": bool(group.get("nrg_regional")),
        })
    return result


def _build() -> list[dict]:
    global _warnings
    _warnings = []
    rows: list[dict] = []

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = {
            "pecom": pool.submit(_fetch_pecom),
            "nrg": pool.submit(_fetch_nrg),
            "jde": pool.submit(_fetch_jde),
        }
        for name, future in futures.items():
            try:
                rows.extend(future.result())
            except Exception as exc:  # noqa: BLE001 — источник может быть недоступен
                _warnings.append(f"{name}: {exc}")

    if not rows:
        raise RuntimeError("Не удалось получить справочник городов ни от одного перевозчика")

    merged = _merge(rows)
    merged.sort(key=lambda c: (c["name"], c["region"]))
    return merged


def _load_cache() -> list[dict] | None:
    try:
        with open(CACHE_FILE, encoding="utf-8") as fh:
            payload = json.load(fh)
        if time.time() - float(payload.get("ts", 0)) < CACHE_TTL:
            return payload.get("cities") or []
    except (OSError, ValueError, TypeError):
        pass
    return None


def _save_cache(cities: list[dict]) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"ts": time.time(), "cities": cities}, fh, ensure_ascii=False)
        os.replace(tmp, CACHE_FILE)
    except OSError:
        pass


def all_cities() -> list[dict]:
    global _cities
    if _cities is not None:
        return _cities
    with _lock:
        if _cities is not None:
            return _cities
        cached = _load_cache()
        if cached:
            _cities = cached
            return _cities
        try:
            _cities = _build()
            _save_cache(_cities)
        except Exception:
            # Последний шанс: старый кэш, даже просроченный.
            try:
                with open(CACHE_FILE, encoding="utf-8") as fh:
                    _cities = json.load(fh).get("cities") or []
            except (OSError, ValueError):
                _cities = []
            if not _cities:
                raise
        return _cities


def warm() -> None:
    """Прогрев справочника в фоне при старте сервиса."""
    try:
        all_cities()
    except Exception:
        pass


def warnings() -> list[str]:
    return list(_warnings)


def _public(city: dict) -> dict:
    return {
        "name": city["name"],
        "region": city["region"],
        "label": city["label"],
        "ids": city["ids"],
        "regional": bool(city.get("nrg_regional")),
    }


def search(query: str, limit: int = 12) -> list[dict]:
    cities = all_cities()
    q = norm(query)
    if not q:
        popular = []
        by_name = {norm(c["name"]): c for c in cities}
        for name in POPULAR:
            city = by_name.get(norm(name))
            if city:
                popular.append(_public(city))
        if len(popular) < limit:
            for city in cities:
                if len(popular) >= limit:
                    break
                if city["name"] not in [p["name"] for p in popular]:
                    popular.append(_public(city))
        return popular[:limit]

    scored = []
    for city in cities:
        names = [norm(city["name"])] + [norm(a) for a in city.get("aliases", [])]
        region = norm(city.get("region", ""))
        best = 99
        for name in names:
            if name == q:
                best = min(best, 0)
            elif name.startswith(q):
                best = min(best, 1)
            elif q in name:
                best = min(best, 2)
        if q in region:
            best = min(best, 3)
        if best < 99:
            # Города, которые знают больше перевозчиков, полезнее.
            scored.append((best, -len(city.get("ids", {})), len(city["name"]), city))

    scored.sort(key=lambda item: item[:3])
    return [_public(item[3]) for item in scored[:limit]]


def resolve(city: dict | str | None) -> dict:
    """Возвращает город с ids. Если ids нет — ищет по названию."""
    if not city:
        raise ValueError("Не указан город")
    if isinstance(city, str):
        city = {"name": city}
    if not isinstance(city, dict):
        raise ValueError("Некорректный город")

    if city.get("ids"):
        return city

    name = (city.get("name") or "").strip()
    if not name:
        raise ValueError("Не указано название города")

    candidates = search(name, limit=20)
    exact = [c for c in candidates if norm(c["name"]) == norm(name)]
    if not exact:
        exact = [c for c in candidates if norm(name) in norm(c["name"])]
    if not exact:
        raise ValueError(f"Город «{name}» не найден")
    if len(exact) > 1 and city.get("region"):
        with_region = [c for c in exact if norm(c.get("region", "")) == norm(city["region"])]
        if with_region:
            return with_region[0]
    return exact[0]
