# -*- coding: utf-8 -*-
"""Точка входа для gunicorn/uWSGI/Passenger: `wsgi:application`.

Зависимости (Flask, requests и пр.) лежат в `vendor/` рядом с этим файлом,
поэтому pip на сервере не нужен: путь добавляется в sys.path до импорта app.

Если приложение не поднялось, вместо пустого 502 отдаётся короткий текст
с причиной — по нему сразу видно, чего не хватает.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_VENDOR = os.path.join(_HERE, "vendor")

for _path in (_VENDOR, _HERE):
    if os.path.isdir(_path) and _path not in sys.path:
        sys.path.insert(0, _path)

try:
    try:
        from .app import app as application
    except ImportError:  # запуск не из пакета api/
        from app import app as application
except Exception as _exc:  # noqa: BLE001 — нужен любой сбой импорта
    import traceback

    traceback.print_exc()
    _reason = "%s: %s" % (type(_exc).__name__, _exc)
    _body = ("WSGI start failed\n" + _reason + "\n").encode("utf-8")

    def application(environ, start_response):  # noqa: F811
        start_response(
            "500 Internal Server Error",
            [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Content-Length", str(len(_body))),
            ],
        )
        return [_body]

__all__ = ["application"]
