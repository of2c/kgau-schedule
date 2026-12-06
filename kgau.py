"""Клиент и парсер расписания КрасГАУ (kgau.ru).

Сайт отдаёт:
  * POST /local/ajax/searchSchedule.php  — автодополнение, при пустом query возвращает
    всех преподавателей (name + link вида /schedule/table/?teacher=8);
  * GET  /schedule/table/?teacher=<id>   — страница преподавателя: обе недели
    («1-я»/«2-я») сразу в HTML, плюс блок «Заочное обучение» с конкретными датами.

Модуль кэширует ответы на диск, чтобы интерфейс открывался мгновенно.
Сертификат сайта не проходит стандартную проверку цепочки, поэтому проверка отключена.
"""
from __future__ import annotations

import gzip
import json
import re
import ssl
import time
import urllib.parse
import urllib.request
import zlib
from datetime import date, datetime, timedelta
from pathlib import Path

from lxml import html as lhtml

BASE = "https://kgau.ru"
TABLE_URL = BASE + "/schedule/table/"
SEARCH_URL = BASE + "/local/ajax/searchSchedule.php"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

DATA_DIR = Path(__file__).resolve().parent / "data"
CACHE_DIR = DATA_DIR / "cache"

DAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
DAY_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
DATE_RE = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})$")

TEACHERS_TTL = 12 * 3600      # список преподавателей обновляем раз в 12 часов
SCHEDULE_TTL = 10 * 60        # расписание преподавателя — раз в 10 минут

_ctx = None


# --------------------------------------------------------------------------- HTTP

def _ssl_ctx() -> ssl.SSLContext:
    global _ctx
    if _ctx is None:
        ctx = ssl.create_default_context()
        # Цепочка сертификатов kgau.ru проверку не проходит — доверяем хосту как есть.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        _ctx = ctx
    return _ctx


def _decode(resp, raw: bytes) -> bytes:
    """Сайт отдаёт gzip — распаковываем, если нужно."""
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc:
        try:
            return gzip.decompress(raw)
        except OSError:
            return raw
    if "deflate" in enc:
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return raw
    return raw


BASE_HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "ru-RU,ru",
    "Accept-Encoding": "gzip, deflate",
}


def http_get(url: str, timeout: int = 40) -> bytes:
    req = urllib.request.Request(url, headers=BASE_HEADERS)
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
                return _decode(r, r.read())
        except Exception as exc:  # сеть может моргать — три попытки
            last = exc
            time.sleep(0.7 * (attempt + 1))
    raise RuntimeError(f"Не удалось загрузить {url}: {last}")


def http_post(url: str, data: dict, timeout: int = 40) -> bytes:
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            **BASE_HEADERS,
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": TABLE_URL,
        },
    )
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
                return _decode(r, r.read())
        except Exception as exc:
            last = exc
            time.sleep(0.7 * (attempt + 1))
    raise RuntimeError(f"Не удалось отправить запрос {url}: {last}")


# ------------------------------------------------------------------------- кэш

def _read_cache(name: str) -> dict | None:
    path = CACHE_DIR / name
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _write_cache(name: str, payload: dict) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CACHE_DIR / (name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(CACHE_DIR / name)


# --------------------------------------------------------------- преподаватели

def fetch_teachers(force: bool = False) -> dict:
    """Возвращает {'teachers': [{'id': int, 'name': str}], 'fetched_at': ts}."""
    cached = _read_cache("teachers.json")
    fresh = cached and (time.time() - cached.get("fetched_at", 0) < TEACHERS_TTL)
    if cached and fresh and not force:
        return cached

    try:
        raw = http_post(SEARCH_URL, {"maxRows": 2000, "query": "", "entity": "teachers", "share": ""})
        arr = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        if cached:          # сайт недоступен — отдаём прошлый список
            cached["stale"] = True
            return cached
        raise

    teachers = []
    for item in arr:
        link = item.get("link") or ""
        m = re.search(r"teacher=(\d+)", link)
        if not m:
            continue
        teachers.append({"id": int(m.group(1)), "name": (item.get("name") or "").strip()})

    teachers.sort(key=lambda t: t["name"])
    payload = {"teachers": teachers, "fetched_at": time.time(), "stale": False}
    _write_cache("teachers.json", payload)
    return payload


# ------------------------------------------------------------------ разбор HTML

def _text(node) -> str:
    if node is None:
        return ""
    return re.sub(r"\s+", " ", node.text_content()).strip()


def _classes(node) -> set[str]:
    return set((node.get("class") or "").split())


def _parse_time(value: str) -> tuple[str, str]:
    m = re.match(r"(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})", value or "")
    return (m.group(1), m.group(2)) if m else ("", "")


def minutes(value: str) -> int:
    """'9:20' -> 560. Для сортировки занятий по реальному времени."""
    m = re.match(r"(\d{1,2}):(\d{2})", value or "")
    return int(m.group(1)) * 60 + int(m.group(2)) if m else 24 * 60


def _split_room(full: str) -> tuple[str, str]:
    """'ауд. Э5-08' -> ('Э5-08', 'Э'); 'Ст10' -> ('Ст10', 'Ст')."""
    clean = re.sub(r"^(ауд\.?|аудитория)\s*", "", (full or "").strip(), flags=re.I)
    m = re.match(r"^([А-Яа-яЁёA-Za-z]{1,4})[\s.-]?(\d.*)$", clean)
    if m:
        return clean, m.group(1)
    return clean, ""


def _one(node, xpath: str):
    found = node.xpath(xpath)
    return found[0] if found else None


def _parse_lesson(node) -> dict | None:
    slot_raw = node.get("data-time-sort") or ""
    try:
        slot = int(slot_raw)
    except ValueError:
        slot = 0

    time_full = _text(_one(node, ".//div[contains(@class,'tab-table-resolution__time')]"))
    start, end = _parse_time(time_full)

    name_node = _one(node, ".//div[contains(@class,'tab-table-resolution__name')]")
    subject = _text(name_node)
    kind = ""
    if name_node is not None:
        span = _one(name_node, ".//span")
        if span is not None:
            raw_span = _text(span)
            kind = raw_span.strip("() ")
            if raw_span and subject.endswith(raw_span):
                subject = subject[: -len(raw_span)].strip()
            subject = re.sub(r"\s*\([^()]*\)\s*$", "", subject).strip()

    room_node = _one(node, ".//div[contains(@class,'tab-table-resolution__type')]//a")
    room_full = _text(room_node)
    room_id = None
    if room_node is not None:
        m = re.search(r"classroom=(\d+)", room_node.get("href") or "")
        room_id = int(m.group(1)) if m else None
    room, building = _split_room(room_full)

    teacher_node = _one(node, ".//a[contains(@class,'tab-table-resolution__teacher')]")
    teacher = _text(teacher_node)
    teacher_id = None
    if teacher_node is not None:
        m = re.search(r"teacher=(\d+)", teacher_node.get("href") or "")
        teacher_id = int(m.group(1)) if m else None

    groups = []
    for g in node.xpath(".//div[contains(@class,'tab-table-resolution__classroom')]//a"):
        name = _text(g)
        if name and name not in groups:
            groups.append(name)

    if not (subject or kind or room or teacher):
        return None

    return {
        "slot": slot,
        "start": start,
        "end": end,
        "time": f"{start}–{end}" if start and end else time_full,
        "subject": subject,
        "kind": kind,
        "room": room,
        "room_full": room_full,
        "room_id": room_id,
        "building": building,
        "groups": groups,
        "teacher": teacher,
        "teacher_id": teacher_id,
    }


def _grid_label(grid) -> str:
    for h in grid.iter("h1"):
        txt = _text(h)
        if txt:
            return txt
    return ""


def _parse_grid(grid) -> dict:
    label = _grid_label(grid)
    items = grid.xpath(".//div[contains(@class,'timetable-carousel__item')]")

    weeks: dict[str, list[dict]] = {}
    lessons_plain: list[dict] = []
    for item in items:
        week = item.get("data-week")
        bucket = []
        for node in item.xpath(".//div[@data-time-sort]"):
            lesson = _parse_lesson(node)
            if lesson:
                bucket.append(lesson)
        bucket.sort(key=lambda l: (l["slot"], minutes(l["start"])))
        if week in ("odd", "even"):
            weeks.setdefault(week, []).extend(bucket)
        else:
            lessons_plain.extend(bucket)

    for wk in weeks.values():
        wk.sort(key=lambda l: (l["slot"], minutes(l["start"])))
    lessons_plain.sort(key=lambda l: (l["slot"], minutes(l["start"])))

    return {"label": label, "weeks": weeks, "lessons": lessons_plain}


def parse_teacher_page(text: str) -> dict:
    doc = lhtml.fromstring(text)

    # «Данные обновлены: 27.11.2026»
    updated = ""
    node = doc.xpath("//span[contains(@class,'schedule-upd-date')]")
    if node:
        updated = _text(node[0])
        m = re.search(r"\d{2}\.\d{2}\.\d{4}", updated)
        updated = m.group(0) if m else updated

    # Какая неделя идёт сейчас (сайт помечает активный переключатель).
    parity_now = None
    for node in doc.xpath("//div[contains(@class,'week-toggle')]"):
        if "active" in _classes(node) and node.get("data-week") in ("odd", "even"):
            parity_now = node.get("data-week")
            break
    if parity_now is None:
        for node in doc.xpath("//div[contains(@class,'timetable-carousel__item')]"):
            if "active-week" in _classes(node) and node.get("data-week"):
                parity_now = node.get("data-week")
                break

    content = doc.xpath("//div[contains(@class,'content-editor')]")
    root = content[0] if content else doc

    weekly: dict[str, dict[str, list[dict]]] = {}
    dated: list[dict] = []
    section = "Очное обучение"

    def walk(el) -> None:
        nonlocal section
        for child in el:
            if not isinstance(child.tag, str):
                continue
            if child.tag == "h1":
                txt = _text(child)
                if txt and txt not in DAYS and not DATE_RE.match(txt):
                    section = txt
            if child.tag == "div" and "timetable-block-grid" in _classes(child):
                info = _parse_grid(child)
                label = info["label"]
                if label in DAYS:
                    bucket = weekly.setdefault(label, {"odd": [], "even": []})
                    for wk, lessons in info["weeks"].items():
                        bucket[wk].extend(lessons)
                elif DATE_RE.match(label):
                    dd, mm, yy = DATE_RE.match(label).groups()
                    d = date(int(yy), int(mm), int(dd))
                    dated.append(
                        {
                            "date": label,
                            "iso": d.isoformat(),
                            "weekday": DAYS[d.weekday()],
                            "section": section,
                            "lessons": info["lessons"],
                        }
                    )
                continue
            walk(child)

    walk(root)

    for bucket in weekly.values():
        for wk in bucket:
            bucket[wk].sort(key=lambda l: (l["slot"], minutes(l["start"])))
    dated.sort(key=lambda d: d["iso"])

    title = ""
    tnode = doc.xpath("//div[contains(@class,'breadcrumb')]//span[contains(@class,'active')]")
    if tnode:
        title = _text(tnode[-1])

    return {
        "updated": updated,
        "parity_now": parity_now,
        "title": title,
        "weekly": weekly,
        "dated": dated,
        "sections": sorted({d["section"] for d in dated}),
    }


# ------------------------------------------------------------- расписание преподавателя

def fetch_teacher_schedule(teacher_id: int, force: bool = False) -> dict:
    name = f"sched_{teacher_id}.json"
    cached = _read_cache(name)
    fresh = cached and (time.time() - cached.get("fetched_at", 0) < SCHEDULE_TTL)
    if cached and fresh and not force:
        return cached

    url = TABLE_URL + "?" + urllib.parse.urlencode({"teacher": teacher_id})
    try:
        raw = http_get(url)
        text = raw.decode("utf-8", "replace")
        parsed = parse_teacher_page(text)
        payload = {"id": teacher_id, "fetched_at": time.time(), **parsed, "stale": False}
        _write_cache(name, payload)
        return payload
    except Exception:
        if cached:
            cached["stale"] = True
            return cached
        raise


def fetch_many(ids: list[int], force: bool = False, workers: int = 4) -> dict[int, dict]:
    """Параллельно забирает расписания. Возвращает {id: data|None}."""
    from concurrent.futures import ThreadPoolExecutor

    out: dict[int, dict | None] = {}
    if not ids:
        return out

    def job(tid: int):
        try:
            return tid, fetch_teacher_schedule(tid, force=force)
        except Exception:
            return tid, None

    with ThreadPoolExecutor(max_workers=min(workers, max(1, len(ids)))) as pool:
        for tid, data in pool.map(job, ids):
            out[tid] = data
    return out


# ------------------------------------------------------------------ недели

def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def parity_for(anchor_monday: date, anchor_parity: str, target: date) -> str:
    """Чётность недели для произвольной даты относительно опорной недели с сайта."""
    target_monday = monday_of(target)
    weeks = (target_monday - anchor_monday).days // 7
    parity = anchor_parity
    if weeks % 2:
        parity = "even" if parity == "odd" else "odd"
    return parity


def week_info(target: date, anchor_monday: date, anchor_parity: str) -> dict:
    mon = monday_of(target)
    sun = mon + timedelta(days=6)
    parity = parity_for(anchor_monday, anchor_parity, target)
    return {
        "monday": mon.isoformat(),
        "sunday": sun.isoformat(),
        "parity": parity,
        "label": "2-я неделя" if parity == "even" else "1-я неделя",
        "subtitle": "чётная" if parity == "even" else "нечётная",
        "days": [
            {"date": (mon + timedelta(days=i)).isoformat(), "name": DAYS[i], "short": DAY_SHORT[i]}
            for i in range(7)
        ],
    }


if __name__ == "__main__":
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    t = fetch_teachers()
    print("преподавателей:", len(t["teachers"]))
    ids = [int(x) for x in sys.argv[1:]] or [8]
    for tid in ids:
        data = fetch_teacher_schedule(tid)
        print("\n===", tid, data.get("title"), "| неделя сейчас:", data.get("parity_now"),
              "| обновлено:", data.get("updated"))
        for day, weeks in data["weekly"].items():
            for parity in ("odd", "even"):
                for l in weeks.get(parity, []):
                    print(f"  {day:12} {parity:5} {l['time']:14} {l['room']:8} "
                          f"{l['subject'][:40]:42} {l['kind']:10} {', '.join(l['groups'])}")
        for d in data["dated"]:
            print("  ЗАОЧНО", d["date"], d["weekday"], d["section"], len(d["lessons"]), "занятий")
