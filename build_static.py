"""Собирает статическую версию сайта в docs/ — её раздаёт GitHub Pages.

Запуск:  python build_static.py [--limit N] [--fresh]

Что делает:
  * забирает список преподавателей и их расписания с kgau.ru (с кэшем в data/cache);
  * складывает всё в docs/data.json;
  * готовит docs/index.html из ui.html (в статическом режиме интерфейс сам
    считает неделю и собирает сводку);
  * создаёт manifest и иконки для «Добавить на главный экран».

Если страница преподавателя не загрузилась, остаются данные из предыдущей сборки.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

import kgau

ROOT = Path(__file__).resolve().parent
UI = ROOT / "ui.html"
MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]

MANIFEST = {
    "name": "Расписание КрасГАУ",
    "short_name": "Расписание",
    "description": "Расписание преподавателей Краснoярского ГАУ: кто, когда и где",
    "start_url": "./",
    "scope": "./",
    "display": "standalone",
    "orientation": "portrait",
    "background_color": "#f4f6f8",
    "theme_color": "#0f6b5c",
    "lang": "ru",
    "icons": [
        {"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}

HEAD_EXTRA = """\
<link rel="manifest" href="manifest.webmanifest">
<link rel="apple-touch-icon" href="icon-180.png">
<meta name="theme-color" content="#0f6b5c">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="Расписание">
"""


def fmt_md(d: date) -> str:
    return f"{d.day} {MONTHS[d.month - 1]}"


def load_previous(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def make_icons(out: Path) -> None:
    """Иконки для «на главный экран». Генерируются один раз и коммитятся в репозиторий."""
    targets = [(192, "icon-192.png"), (512, "icon-512.png"), (180, "icon-180.png")]
    if all((out / name).exists() for _, name in targets):
        return
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        print("  [иконки] Pillow не установлен — пропускаю")
        return

    font_candidates = [
        "C:/Windows/Fonts/arialbd.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]

    for size, name in targets:
        if (out / name).exists():
            continue
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([0, 0, size - 1, size - 1], radius=int(size * 0.22), fill=(15, 107, 92, 255))
        font = None
        for path in font_candidates:
            try:
                font = ImageFont.truetype(path, int(size * 0.6))
                break
            except OSError:
                continue
        if font is None:
            font = ImageFont.load_default()
        text = "К"
        box = draw.textbbox((0, 0), text, font=font)
        draw.text(
            ((size - (box[2] - box[0])) / 2 - box[0], (size - (box[3] - box[1])) / 2 - box[1]),
            text,
            font=font,
            fill="white",
        )
        img.save(out / name)
        print(f"  [иконки] {name}")


def build_index(out: Path) -> None:
    html = UI.read_text(encoding="utf-8")
    html = html.replace("window.KGAU_STATIC = false", "window.KGAU_STATIC = true")
    if "manifest.webmanifest" not in html:
        html = html.replace("</head>", HEAD_EXTRA + "</head>", 1)
    (out / "index.html").write_text(html, encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    (out / "manifest.webmanifest").write_text(
        json.dumps(MANIFEST, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Статическая сборка расписания")
    parser.add_argument("--out", default="docs")
    parser.add_argument("--limit", type=int, default=0, help="только первые N преподавателей (для проверки)")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--fresh", action="store_true", help="не использовать кэш")
    args = parser.parse_args()

    out = ROOT / args.out
    out.mkdir(parents=True, exist_ok=True)
    started = time.time()

    meta = kgau.fetch_teachers(force=args.fresh)
    teachers = meta["teachers"]
    if args.limit:
        teachers = teachers[: args.limit]
    total = len(teachers)
    print(f"Преподавателей: {total}")

    previous = load_previous(out / "data.json")
    prev_schedules = previous.get("schedules") or {}

    schedules: dict[str, dict] = {}
    ok = kept = 0
    failed: list[int] = []
    anchor_parity = None
    anchor_ts = None

    def job(tid: int):
        try:
            return tid, kgau.fetch_teacher_schedule(tid, force=args.fresh)
        except Exception:
            return tid, None

    print(f"Загружаю расписания (потоков {args.workers})…")
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for n, (tid, data) in enumerate(pool.map(job, [t["id"] for t in teachers]), 1):
            if data is not None:
                schedules[str(tid)] = {
                    "updated": data.get("updated") or "",
                    "weekly": data.get("weekly") or {},
                    "dated": data.get("dated") or [],
                }
                ok += 1
                if data.get("parity_now") and data.get("fetched_at") and (anchor_ts or 0) <= data["fetched_at"]:
                    anchor_parity, anchor_ts = data["parity_now"], data["fetched_at"]
            elif str(tid) in prev_schedules:
                schedules[str(tid)] = prev_schedules[str(tid)]      # сохраняем прошлые данные
                kept += 1
            else:
                failed.append(tid)
            if n % 50 == 0 or n == total:
                print(f"  {n}/{total}  успешно {ok}, из прошлой сборки {kept}, ошибок {len(failed)}")

    if anchor_ts:
        week_start = kgau.monday_of(datetime.fromtimestamp(anchor_ts).date())
    else:
        week_start = kgau.monday_of(date.today())
    anchor_parity = anchor_parity or "odd"

    updated_dates = sorted({d.get("updated") for d in schedules.values() if d.get("updated")})
    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "site_updated": ", ".join(updated_dates),
        "anchor": {
            "week_start": week_start.isoformat(),
            "parity_now": anchor_parity,
        },
        "count": len(schedules),
        "teachers": teachers,
        "schedules": schedules,
    }

    tmp = out / "data.json.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(out / "data.json")

    build_index(out)
    make_icons(out)

    size_mb = (out / "data.json").stat().st_size / 1_048_576
    print(
        f"Готово за {time.time() - started:.0f} с: data.json {size_mb:.2f} МБ, "
        f"преподавателей {len(schedules)}, сайт обновлён {payload['site_updated'] or '—'}"
    )
    if failed:
        print(f"Не удалось загрузить: {len(failed)} — {failed[:10]}{'…' if len(failed) > 10 else ''}")


if __name__ == "__main__":
    main()
