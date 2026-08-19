"""
Перенос сессии Avito из браузера в парсер, который живёт на сервере.

Зачем это нужно. Cookies Avito привязаны к IP, а ключевая `ft` выдаётся только
после JS-проверки в настоящем браузере и живёт около суток. На сервере браузера
нет, поэтому сессию приносит браузер пользователя — подключённый к тому же
серверу по VPN, чтобы IP совпадал.

Два способа доставки:

* **расширение** — умеет читать HttpOnly-cookies (`u`, `h_u`, `sx`), а без них
  авторизация не переносится, остаётся анонимная сессия. Ещё оно умеет
  синхронизироваться само по таймеру;
* **закладка (букмарклет)** — ничего ставить не нужно, но `document.cookie`
  отдаёт только не-HttpOnly записи, то есть вход в аккаунт так не перенести.
"""
import io
import json
import secrets
import zipfile
from pathlib import Path

from loguru import logger

TOKEN_PATH = Path("storage/session_token.txt")
EXTENSION_DIR = Path(__file__).parent / "extension"

# Cookies, по которым видно, что в браузере выполнен вход в аккаунт.
# Все они HttpOnly — то есть доступны только расширению.
AUTH_COOKIES = ("u", "h_u", "sx")


def get_token() -> str:
    """Секрет, без которого сессию в парсер не положить.

    Админка открыта без пароля на localhost, и приём cookies — единственная
    ручка, куда может постучаться посторонняя страница из браузера.
    """
    if TOKEN_PATH.exists():
        token = TOKEN_PATH.read_text(encoding="utf-8").strip()
        if token:
            return token

    token = secrets.token_urlsafe(24)
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(token, encoding="utf-8")
    TOKEN_PATH.chmod(0o600)
    logger.info("Создан токен для переноса сессии")
    return token


def parse_cookie_string(raw: str) -> list[dict]:
    """Разбирает `document.cookie` — строку вида 'a=1; b=2'."""
    records = []
    for part in (raw or "").replace("\n", ";").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            records.append({
                "name": name,
                "value": value.strip(),
                "domain": ".avito.ru",
                "path": "/",
            })
    return records


def parse_extension_cookies(payload) -> list[dict]:
    """Переводит формат chrome.cookies в наш.

    Расширение отдаёт всё, включая HttpOnly и настоящие домены с путями.
    """
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    if not isinstance(payload, list):
        return []

    records = []
    for item in payload:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        record = {
            "name": item["name"],
            "value": item.get("value", ""),
            "domain": item.get("domain") or ".avito.ru",
            "path": item.get("path") or "/",
            "secure": bool(item.get("secure")),
            "httpOnly": bool(item.get("httpOnly")),
        }
        expires = item.get("expirationDate")
        if expires:
            try:
                record["expires"] = float(expires)
            except (TypeError, ValueError):
                pass
        same_site = (item.get("sameSite") or "").lower()
        record["sameSite"] = {
            "no_restriction": "None", "lax": "Lax", "strict": "Strict",
        }.get(same_site) or None
        if not record["sameSite"]:
            record.pop("sameSite")
        records.append(record)
    return records


def describe(records: list[dict]) -> dict:
    """Что именно нам принесли: работает ли, авторизовано ли, надолго ли."""
    import time

    names = {r["name"] for r in records}
    ft = next((r for r in records if r["name"] == "ft"), None)
    hours_left = None
    if ft and ft.get("expires"):
        try:
            hours_left = round((float(ft["expires"]) - time.time()) / 3600, 1)
        except (TypeError, ValueError):
            hours_left = None

    present = [name for name in AUTH_COOKIES if name in names]
    return {
        "count": len(records),
        "has_ft": "ft" in names,
        "ft_hours_left": hours_left,
        "authenticated": len(present) >= 2,
        "auth_cookies": present,
        "httponly_count": sum(1 for r in records if r.get("httpOnly")),
    }


# ──────────────────────────────────────────── расширение для браузера

def bookmarklet(admin_url: str, token: str) -> str:
    """Однострочник для панели закладок."""
    return (
        "javascript:(function(){"
        "var f=document.createElement('form');"
        "f.method='POST';"
        f"f.action='{admin_url}/api/session/import';"
        "f.target='_blank';"
        "function a(n,v){var i=document.createElement('input');"
        "i.type='hidden';i.name=n;i.value=v;f.appendChild(i);}"
        f"a('token','{token}');"
        "a('cookies',document.cookie);"
        "a('user_agent',navigator.userAgent);"
        "document.body.appendChild(f);f.submit();})()"
    )


def build_extension_zip(admin_url: str, token: str) -> bytes:
    """Собирает расширение с уже вшитым адресом админки и токеном.

    Пользователю не надо ничего настраивать внутри расширения: скачал,
    распаковал, загрузил в chrome://extensions — оно уже знает, куда слать.
    """
    admin_url = admin_url.rstrip("/")
    config = (
        "// Собрано админкой парсера — править не нужно\n"
        f"export const ADMIN_URL = {json.dumps(admin_url)};\n"
        f"export const TOKEN = {json.dumps(token)};\n"
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(EXTENSION_DIR.rglob("*")):
            if path.is_file():
                data = path.read_text(encoding="utf-8")
                if path.name == "manifest.json":
                    # доступ нужен и к avito.ru, и к самой админке
                    data = data.replace("__ADMIN_ORIGIN__", f"{admin_url}/*")
                archive.writestr(f"avito-session-sync/{path.name}", data)
        archive.writestr("avito-session-sync/config.js", config)

    return buffer.getvalue()
