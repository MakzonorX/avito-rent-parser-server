"""
Переносит живую сессию Avito из вашего браузера в парсер.

Зачем отдельный скрипт: Chromium шифрует cookies ключом из связки ключей
рабочего стола. Внутри docker-контейнера связки нет, поэтому расшифровать
профиль он не может — это нужно делать на самой машине. Скрипт читает профиль
здесь и кладёт готовую сессию в `data/storage/own_cookies.json`, откуда её
подхватывает контейнер (папка `data/` смонтирована внутрь).

    .venv/bin/python scripts/sync_session.py              # разово
    .venv/bin/python scripts/sync_session.py --watch 300  # каждые 5 минут

Если парсер запущен без docker (./start.sh), скрипт не нужен: приложение читает
профиль браузера само.
"""
import argparse
import shlex
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from loguru import logger

from webapp import browser_cookies, cookies_tool


def default_target() -> Path:
    """data/storage — если рядом есть том docker, иначе обычный storage."""
    if (ROOT / "data").is_dir():
        return ROOT / "data/storage/own_cookies.json"
    return ROOT / "storage/own_cookies.json"


def push_to_server(session_file: Path, destination: str) -> bool:
    """Кладёт сессию на сервер по ssh.

    На сервере браузера нет, а `ft` живёт меньше суток — значит сессию туда
    надо регулярно доставлять отсюда, с машины, где стоит Chrome.
    `destination` — это `user@host:/путь/до/проекта` (или сразу до файла).
    """
    if ":" not in destination:
        logger.error("Формат: user@server:/путь/до/avito-rent-parser")
        return False

    host, path = destination.split(":", 1)
    path = path.rstrip("/")
    if not path.endswith(".json"):
        path = f"{path}/data/storage/own_cookies.json"

    remote_dir = path.rsplit("/", 1)[0]
    try:
        subprocess.run(
            ["ssh", host, f"mkdir -p {shlex.quote(remote_dir)}"],
            check=True, capture_output=True, timeout=60,
        )
        subprocess.run(
            ["scp", "-q", str(session_file), f"{host}:{path}"],
            check=True, capture_output=True, timeout=120,
        )
        # cookies — секрет: на сервере файл тоже только для владельца
        subprocess.run(
            ["ssh", host, f"chmod 600 {shlex.quote(path)}"],
            check=True, capture_output=True, timeout=60,
        )
    except subprocess.CalledProcessError as err:
        detail = (err.stderr or b"").decode(errors="replace").strip()
        logger.error(f"Не удалось отправить сессию на {host}: {detail or err}")
        return False
    except (subprocess.TimeoutExpired, FileNotFoundError) as err:
        logger.error(f"Ошибка ssh/scp: {err}")
        return False

    logger.info(f"Сессия отправлена на {host}:{path}")
    return True


def sync_once(target: Path, profile_key: str = "", push: str = "") -> bool:
    cookies_tool.COOKIES_PATH = target
    target.parent.mkdir(parents=True, exist_ok=True)

    try:
        result = browser_cookies.import_from(profile_key)
    except Exception as err:
        logger.error(f"Не удалось прочитать профиль браузера: {err}")
        return False

    cookies = result.get("cookies") or {}
    if not cookies:
        logger.error("В профиле нет cookies Avito — открой avito.ru в браузере")
        return False

    count = cookies_tool.merge_cookies(
        cookies,
        user_agent=result.get("user_agent", ""),
        cookie_records=result.get("cookie_records") or [],
        replace=True,   # профиль браузера — источник истины
    )
    logger.info(
        f"Сессия перенесена из «{result['browser']} / {result['profile']}»: "
        f"{count} cookies, ft: {'да' if 'ft' in cookies else 'НЕТ'} → {target}"
    )
    if "ft" not in cookies:
        logger.warning(
            "Ключевой cookie ft нет. Открой avito.ru в обычном окне браузера "
            "(не инкогнито), пройди проверку и запусти скрипт снова."
        )

    if push:
        return push_to_server(target, push)
    return True


def main():
    parser = argparse.ArgumentParser(
        description="Перенос сессии Avito из браузера в парсер",
    )
    parser.add_argument(
        "--target", type=Path, default=None,
        help="куда писать (по умолчанию data/storage/own_cookies.json)",
    )
    parser.add_argument(
        "--profile", default="",
        help="ключ профиля браузера; по умолчанию берётся лучший найденный",
    )
    parser.add_argument(
        "--watch", type=int, metavar="СЕК", default=0,
        help="повторять с этим интервалом, пока скрипт не остановят",
    )
    parser.add_argument(
        "--push", default="", metavar="USER@HOST:ПУТЬ",
        help="дополнительно отправить сессию на сервер по ssh, например "
             "user@1.2.3.4:/home/user/avito-rent-parser",
    )
    parser.add_argument(
        "--list", action="store_true", help="показать найденные профили и выйти",
    )
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="INFO", format="{time:HH:mm:ss} | {message}")

    if args.list:
        for entry in browser_cookies.scan():
            mark = "ft ✓" if entry["has_ft"] else "без ft"
            print(f"  {entry['key']}  —  {entry['count']} cookies, {mark}")
        return

    target = args.target or default_target()

    if not args.watch:
        sys.exit(0 if sync_once(target, args.profile, args.push) else 1)

    logger.info(f"Обновляю сессию каждые {args.watch} сек. Остановить — Ctrl+C")
    while True:
        sync_once(target, args.profile, args.push)
        try:
            time.sleep(args.watch)
        except KeyboardInterrupt:
            logger.info("Остановлено")
            return


if __name__ == "__main__":
    main()
