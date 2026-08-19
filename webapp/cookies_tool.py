"""
Хранение сессии Avito, взятой из обычного браузера пользователя.

Avito сверяет cookies с отпечатком клиента, поэтому рядом с ними всегда лежит
User-Agent того браузера, который их получил. Отпечаток собирается в одном
месте — `parser.http.fingerprint`, чтобы HTTP-клиент и хранилище не могли
разойтись во мнениях о том, кем мы представляемся.

Своего браузера здесь больше нет: автоматизированный Chromium видно снаружи, а
его cookies выданы под его собственный отпечаток и портили живую сессию.
"""
import json
import time
from pathlib import Path

from loguru import logger

from parser.cookies import jar as cookie_jar
from parser.http import fingerprint as fingerprint_module

COOKIES_PATH = Path("storage/own_cookies.json")

USER_AGENT = fingerprint_module.DEFAULT_USER_AGENT


def fingerprint(user_agent: str = "") -> dict:
    """Профиль браузера, с которым были получены cookies."""
    return fingerprint_module.build(user_agent).as_dict()


def status() -> dict:
    """Состояние сессии для интерфейса: живая ли, надолго ли, с входом ли."""
    from webapp import session_link

    info = {
        "exists": COOKIES_PATH.exists(),
        "count": 0,
        "saved_at": None,
        "age_hours": None,
        "has_ft": False,
        "ft_hours_left": None,
        "authenticated": False,
        "user_agent": None,
    }
    if not COOKIES_PATH.exists():
        return info
    try:
        data = json.loads(COOKIES_PATH.read_text(encoding="utf-8"))
        cookies = data.get("cookies") or {}
        records = cookie_jar.normalize(
            data.get("cookie_records") or cookie_jar.from_mapping(cookies)
        )
        described = session_link.describe(records)
        info["count"] = described["count"] or len(cookies)
        info["has_ft"] = described["has_ft"]
        # сколько сессии осталось жить — самое важное число на экране
        info["ft_hours_left"] = described["ft_hours_left"]
        info["authenticated"] = described["authenticated"]
        info["user_agent"] = data.get("user_agent")
        saved_at = data.get("saved_at")
        if saved_at:
            info["saved_at"] = saved_at
            info["age_hours"] = round((time.time() - float(saved_at)) / 3600, 1)
    except (OSError, ValueError) as err:
        logger.warning(f"Не удалось прочитать cookies: {err}")
    return info


def save_cookies(
    cookies: dict,
    user_agent: str = "",
    cookie_records: list[dict] | None = None,
) -> int:
    COOKIES_PATH.parent.mkdir(parents=True, exist_ok=True)
    user_agent = (user_agent or "").strip() or USER_AGENT

    records = cookie_jar.normalize(
        cookie_records or cookie_jar.from_mapping(cookies)
    )
    jar = cookie_jar.to_mapping(records) or dict(cookies or {})

    payload = {
        "cookies": jar,
        "cookie_records": records,
        "user_agent": user_agent,
        "fingerprint": fingerprint(user_agent),
        "saved_at": time.time(),
        "cookie_count": len(jar),
    }
    temp_path = COOKIES_PATH.with_suffix(".tmp")
    temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(COOKIES_PATH)
    COOKIES_PATH.chmod(0o600)
    logger.info(f"💾 Сохранена сессия: {len(jar)} cookies (ft: {'да' if 'ft' in jar else 'нет'})")
    return len(jar)


def load_cookies() -> dict:
    """Сохранённая сессия: {'cookies': {...}, 'user_agent': ...} или пусто."""
    if not COOKIES_PATH.exists():
        return {}
    try:
        data = json.loads(COOKIES_PATH.read_text(encoding="utf-8"))
        return data if data.get("cookies") else {}
    except (OSError, ValueError):
        return {}


def merge_cookies(
    new_jar: dict,
    user_agent: str = "",
    cookie_records: list[dict] | None = None,
    replace: bool = False,
) -> int:
    """
    Обновляет сохранённую сессию свежими значениями.

    `replace=True` — полный слепок профиля браузера: он и есть истина, старые
    записи не подмешиваются. Иначе накопится мусор от прошлых сессий, который
    браузер давно забыл, а мы продолжаем отправлять.

    `replace=False` — точечные Set-Cookie из ответов, их надо объединять.

    В обоих случаях записи схлопываются по (имя, домен, путь), протухшие
    выбрасываются: jar должен оставаться похожим на браузерный.
    """
    if not new_jar and not cookie_records:
        return 0

    saved = load_cookies()
    saved_records = saved.get("cookie_records") or cookie_jar.from_mapping(
        saved.get("cookies") or {}
    )
    fresh_records = cookie_records or cookie_jar.from_mapping(new_jar)
    merged = (
        cookie_jar.normalize(fresh_records) if replace
        else cookie_jar.merge(saved_records, fresh_records)
    )

    # ft — ключ ко всей сессии. Если в свежем срезе её нет, а в сохранённом
    # была, оставляем старую: без неё Avito считает нас новым гостем.
    merged_jar = cookie_jar.to_mapping(merged)
    saved_jar = cookie_jar.to_mapping(saved_records)
    if saved_jar.get("ft") and "ft" not in merged_jar:
        merged = cookie_jar.merge(
            merged, [{"name": "ft", "value": saved_jar["ft"], "domain": ".avito.ru", "path": "/"}]
        )
        logger.debug("Сохраняю прежнюю ft — в свежем срезе её нет")

    return save_cookies(
        cookie_jar.to_mapping(merged),
        user_agent=user_agent or saved.get("user_agent", ""),
        cookie_records=merged,
    )


def parse_cookie_string(raw: str) -> dict:
    """Разбирает строку вида 'a=1; b=2' (как в document.cookie / заголовке Cookie)."""
    cookies = {}
    for part in raw.replace("\n", ";").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name:
            cookies[name] = value
    return cookies


def import_from_string(raw: str, user_agent: str = "") -> int:
    cookies = parse_cookie_string(raw)
    if not cookies:
        raise ValueError("Не удалось разобрать строку cookies")
    return save_cookies(cookies, user_agent=user_agent.strip() or USER_AGENT)
