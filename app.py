"""Локальный сервер «Расписание КрасГАУ».

Запуск:  python app.py  [--port 8765] [--no-open]

Поднимает веб-интерфейс на 127.0.0.1 и проксирует данные с kgau.ru
(чтобы не упираться в CORS и не светить запросы из браузера).
"""
from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import urllib.parse
import webbrowser
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    import kgau
except ModuleNotFoundError as exc:                 # понятная подсказка вместо трейсбека
    if exc.name == "lxml":
        sys.exit("Не найдена библиотека lxml. Установите её командой:  python -m pip install lxml")
    raise

ROOT = Path(__file__).resolve().parent
UI_FILE = ROOT / "ui.html"


def iso_now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _fmt_md(d: date) -> str:
    months = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
    return f"{d.day} {months[d.month - 1]}"


def build_view(ids: list[int], target: date, parity_override: str | None, force: bool) -> dict:
    meta = kgau.fetch_teachers(force=force)
    names = {t["id"]: t["name"] for t in meta["teachers"]}

    # Сайт на неизвестный id отдаёт пустую страницу — такие id сразу считаем отсутствующими.
    unknown_ids = [tid for tid in ids if tid not in names]
    ids = [tid for tid in ids if tid in names]

    schedules = kgau.fetch_many(ids, force=force)

    # Опорная неделя — по свежайшей странице: сайт сам сообщает, какая неделя идёт.
    anchor_monday = None
    anchor_parity = None
    freshest = 0.0
    for data in schedules.values():
        if not data or not data.get("parity_now"):
            continue
        ts = float(data.get("fetched_at") or 0)
        if ts >= freshest:
            freshest = ts
            anchor_parity = data["parity_now"]
            anchor_monday = kgau.monday_of(datetime.fromtimestamp(ts).date())

    if anchor_monday is None:                      # сайт недоступен, но кэш есть
        anchor_monday = kgau.monday_of(date.today())
        anchor_parity = "odd"

    week = kgau.week_info(target, anchor_monday, anchor_parity)
    if parity_override in ("odd", "even"):
        week["parity"] = parity_override
        week["label"] = "2-я неделя" if parity_override == "even" else "1-я неделя"
        week["subtitle"] = "чётная" if parity_override == "even" else "нечётная"

    mon = date.fromisoformat(week["monday"])
    sun = date.fromisoformat(week["sunday"])

    day_columns = [
        {"name": kgau.DAYS[i], "short": kgau.DAY_SHORT[i], "date": (mon + timedelta(days=i)).isoformat(), "lessons": []}
        for i in range(7)
    ]
    day_by_name = {d["name"]: d for d in day_columns}

    teachers_out = []
    missing = list(unknown_ids)
    updated_dates = set()
    fetched_stamps = []

    for tid in ids:
        data = schedules.get(tid)
        if not data:
            missing.append(tid)
            continue
        name = names.get(tid) or data.get("title") or f"Преподаватель {tid}"
        updated_dates.add(data.get("updated") or "")
        if data.get("fetched_at"):
            fetched_stamps.append(float(data["fetched_at"]))

        own_lessons = []
        for day_name, weeks in (data.get("weekly") or {}).items():
            for lesson in weeks.get(week["parity"], []):
                item = dict(lesson)
                item.update({"teacher_id": tid, "teacher": name, "session": False})
                own_lessons.append((day_name, item))

        # Заочное/сессия: подключаем занятия, которые попадают в выбранную неделю.
        for block in data.get("dated") or []:
            try:
                d = date.fromisoformat(block["iso"])
            except (KeyError, ValueError):
                continue
            if not (mon <= d <= sun):
                continue
            for lesson in block["lessons"]:
                item = dict(lesson)
                item.update(
                    {
                        "teacher_id": tid,
                        "teacher": name,
                        "session": True,
                        "session_date": block["date"],
                        "session_section": block.get("section") or "Заочное обучение",
                    }
                )
                own_lessons.append((block["weekday"], item))

        for day_name, item in own_lessons:
            col = day_by_name.get(day_name)
            if col is not None:
                col["lessons"].append(item)

        # Сводка «когда будет»
        presence = []
        for col in day_columns:
            mine = [l for l in col["lessons"] if l["teacher_id"] == tid]
            if not mine:
                continue
            starts = [l["start"] for l in mine if l.get("start")]
            ends = [l["end"] for l in mine if l.get("end")]
            rooms = []
            for l in mine:
                if l.get("room") and l["room"] not in rooms:
                    rooms.append(l["room"])
            presence.append(
                {
                    "day": col["name"],
                    "short": col["short"],
                    "date": col["date"],
                    "from": min(starts, key=kgau.minutes) if starts else "",
                    "to": max(ends, key=kgau.minutes) if ends else "",
                    "count": len(mine),
                    "rooms": rooms,
                    "has_session": any(l.get("session") for l in mine),
                }
            )

        teachers_out.append(
            {
                "id": tid,
                "name": name,
                "stale": bool(data.get("stale")),
                "updated": data.get("updated") or "",
                "total": len(own_lessons),
                "presence": presence,
                "days": [p["short"] for p in presence],
            }
        )

    for col in day_columns:
        col["lessons"].sort(
            key=lambda l: (kgau.minutes(l.get("start") or ""), kgau.minutes(l.get("end") or ""),
                           (l.get("teacher") or "").lower(), l.get("slot", 0))
        )

    teachers_out.sort(key=lambda t: t["name"].lower())

    payload = {
        "ok": True,
        "checked_at": iso_now(),
        "data_fetched_at": datetime.fromtimestamp(max(fetched_stamps)).strftime("%Y-%m-%dT%H:%M:%S")
        if fetched_stamps
        else "",
        "site_updated": ", ".join(sorted(x for x in updated_dates if x)),
        "anchor": {"week_start": anchor_monday.isoformat(), "parity_now": anchor_parity},
        "week": {
            **week,
            "range": f"{_fmt_md(mon)} — {_fmt_md(sun)} {sun.year}",
            "is_current": mon == kgau.monday_of(date.today()),
        },
        "teachers": teachers_out,
        "days": day_columns,
        "missing": missing,
        "site_teachers_count": len(meta["teachers"]),
        "teachers_stale": bool(meta.get("stale")),
    }
    return payload


class Handler(BaseHTTPRequestHandler):
    server_version = "KgauSchedule/1.0"

    # ------------------------------------------------------------------ utils
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload: dict, code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def log_message(self, fmt: str, *args) -> None:  # тише в консоли
        if "/api/" in (self.path or ""):
            return
        super().log_message(fmt, *args)

    # ------------------------------------------------------------------ routes
    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html", "/ui.html"):
                return self._serve_ui()
            if path == "/api/teachers":
                return self._api_teachers(query)
            if path == "/api/view":
                return self._api_view(query)
            if path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:                    # noqa: BLE001 — не роняем сервер
            return self._json({"ok": False, "error": str(exc)}, 500)

    def _serve_ui(self) -> None:
        try:
            body = UI_FILE.read_bytes()
        except OSError:
            return self._json({"ok": False, "error": "ui.html не найден рядом с app.py"}, 500)
        return self._send(200, body, "text/html; charset=utf-8")

    def _api_teachers(self, query: dict) -> None:
        force = query.get("force", ["0"])[0] == "1"
        meta = kgau.fetch_teachers(force=force)
        self._json(
            {
                "ok": True,
                "count": len(meta["teachers"]),
                "stale": bool(meta.get("stale")),
                "fetched_at": datetime.fromtimestamp(meta["fetched_at"]).strftime("%Y-%m-%dT%H:%M:%S")
                if meta.get("fetched_at")
                else "",
                "teachers": meta["teachers"],
            }
        )

    def _api_view(self, query: dict) -> None:
        raw_ids = query.get("teachers", [""])[0]
        ids = [int(x) for x in raw_ids.replace(" ", "").split(",") if x.isdigit()][:60]

        date_raw = query.get("date", [""])[0]
        try:
            target = date.fromisoformat(date_raw) if date_raw else date.today()
        except ValueError:
            target = date.today()

        parity = query.get("parity", [""])[0]
        parity = parity if parity in ("odd", "even") else None
        force = query.get("force", ["0"])[0] == "1"

        if not ids:
            meta = kgau.fetch_teachers(force=False)
            week = kgau.week_info(target, kgau.monday_of(date.today()), "odd")
            return self._json(
                {
                    "ok": True,
                    "empty_selection": True,
                    "week": {**week, "range": "", "is_current": True},
                    "teachers": [],
                    "days": [{"name": kgau.DAYS[i], "short": kgau.DAY_SHORT[i], "date": "", "lessons": []} for i in range(7)],
                    "missing": [],
                    "site_teachers_count": len(meta["teachers"]),
                }
            )

        return self._json(build_view(ids, target, parity, force))


def find_port(preferred: int) -> int:
    for port in [preferred] + list(range(preferred + 1, preferred + 20)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("Не нашёл свободный порт")


class Server(ThreadingHTTPServer):
    # На Windows SO_REUSEADDR позволяет второму процессу занять тот же порт —
    # поэтому не разрешаем переиспользование, а честно выбираем свободный порт.
    allow_reuse_address = False
    daemon_threads = True


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Локальное расписание КрасГАУ")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-open", action="store_true")
    args = parser.parse_args()

    port = find_port(args.port)
    url = f"http://127.0.0.1:{port}/"
    httpd = Server(("127.0.0.1", port), Handler)

    print("=" * 56)
    print("  Расписание КрасГАУ — локальный сервер")
    print(f"  Откройте: {url}")
    print("  Данные берутся с kgau.ru и кэшируются на 30 минут.")
    print("  Остановить: Ctrl+C")
    print("=" * 56)

    if not args.no_open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановлено.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
