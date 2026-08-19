"""Хранение cookies Avito так, как их держит настоящий браузер.

Раньше cookies складывались в плоский словарь `{имя: значение}` и просто
дописывались друг в друга. Из-за этого:

* терялась область действия (домен/путь), и в запрос уходило всё подряд;
* записи накапливались бесконечно — после нескольких циклов их было втрое
  больше, чем в браузере, включая протухшие и дублирующиеся;
* один и тот же `ft` мог оказаться в jar дважды с разными значениями.

Браузер так себя не ведёт, и именно это отличие хорошо видно снаружи. Здесь
cookies нормализуются: протухшие выбрасываются, дубликаты схлопываются,
область действия сохраняется.
"""
from __future__ import annotations

import time

# Больше, чем реально бывает у Avito в одном профиле (там ~150-250 записей),
# но достаточно мало, чтобы поймать разрастание jar.
MAX_RECORDS = 400

ALLOWED_FIELDS = (
    "name", "value", "domain", "path", "expires", "secure", "httpOnly", "sameSite",
)


def _is_avito(domain: str) -> bool:
    domain = (domain or "").lstrip(".").lower()
    return domain == "avito.ru" or domain.endswith(".avito.ru")


def _key(record: dict) -> tuple:
    return (
        record.get("name"),
        (record.get("domain") or ".avito.ru").lower(),
        record.get("path") or "/",
    )


def _alive(record: dict, now: float) -> bool:
    expires = record.get("expires")
    if expires in (None, "", 0, -1):
        return True  # сессионная cookie
    try:
        return float(expires) > now
    except (TypeError, ValueError):
        return True


def normalize(records: list[dict] | None, now: float | None = None) -> list[dict]:
    """Чистит список записей: только живые cookies Avito, без дубликатов."""
    now = time.time() if now is None else now
    result: dict[tuple, dict] = {}

    for record in records or []:
        if not isinstance(record, dict):
            continue
        name, value = record.get("name"), record.get("value")
        if not name or value is None:
            continue
        domain = record.get("domain") or ".avito.ru"
        if not _is_avito(domain):
            continue
        if not _alive(record, now):
            continue

        clean = {key: record[key] for key in ALLOWED_FIELDS if key in record}
        clean["name"] = name
        clean["value"] = value
        clean["domain"] = domain
        clean["path"] = record.get("path") or "/"
        # более поздняя запись вытесняет раннюю — как Set-Cookie в браузере
        result[_key(clean)] = clean

    ordered = list(result.values())
    if len(ordered) > MAX_RECORDS:
        ordered = ordered[-MAX_RECORDS:]
    return ordered


def merge(old: list[dict] | None, new: list[dict] | None) -> list[dict]:
    """Свежие записи поверх сохранённых, с той же нормализацией."""
    return normalize(list(old or []) + list(new or []))


def to_mapping(records: list[dict] | None) -> dict:
    """Плоский вид `{имя: значение}` — для совместимости и для статуса в UI."""
    return {
        record["name"]: record["value"]
        for record in records or []
        if record.get("name") and record.get("value") is not None
    }


def from_mapping(jar: dict | None, domain: str = ".avito.ru") -> list[dict]:
    """Поднимает старый плоский формат до записей с областью действия."""
    return [
        {"name": name, "value": value, "domain": domain, "path": "/"}
        for name, value in (jar or {}).items()
        if name and value is not None
    ]


def apply_to_session(session, records: list[dict] | None) -> int:
    """Кладёт cookies в curl_cffi-сессию с сохранением домена и пути."""
    count = 0
    for record in normalize(records):
        try:
            session.cookies.set(
                record["name"],
                record["value"],
                domain=record.get("domain") or ".avito.ru",
                path=record.get("path") or "/",
            )
            count += 1
        except Exception:  # одна кривая запись не должна ронять сессию
            continue
    return count


def harvest(session) -> list[dict]:
    """Забирает текущее состояние jar из сессии обратно в записи."""
    records = []
    try:
        jar = session.cookies.jar
    except AttributeError:
        return records

    for cookie in jar:
        if not _is_avito(cookie.domain):
            continue
        record = {
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "path": cookie.path or "/",
            "secure": bool(cookie.secure),
        }
        if cookie.expires:
            record["expires"] = float(cookie.expires)
        records.append(record)
    return records
