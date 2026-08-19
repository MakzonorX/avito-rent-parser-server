"""
Импорт cookies Avito из установленного браузера.

Avito пускает браузер, в котором уже есть живая сессия: в инкогнито (пустой
профиль) он отдаёт «проблема с IP», в обычном окне — работает. Значит парсеру
нужны те же cookies, что лежат в вашем браузере.

Читаются только cookies с доменов Avito — ничего больше отсюда не берётся.
"""
import os
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

AVITO_DOMAINS = ("avito.ru", ".avito.ru", "www.avito.ru", "m.avito.ru")
CHROMIUM_EPOCH_OFFSET = 11_644_473_600

# Chromium на Linux шифрует значения AES-128-CBC с ключом из этой соли
CHROMIUM_SALT = b"saltysalt"
CHROMIUM_IV = b" " * 16
CHROMIUM_ITERATIONS = 1
# Пароль по умолчанию, когда системная связка ключей недоступна
CHROMIUM_FALLBACK_PASSWORD = b"peanuts"

HOME = Path.home()

# Где искать профили. Chromium-браузеры хранят cookies одинаково.
CHROMIUM_BROWSERS = {
    "Google Chrome": [HOME / ".config/google-chrome"],
    "Chromium": [HOME / ".config/chromium", HOME / "snap/chromium/common/chromium"],
    "Brave": [HOME / ".config/BraveSoftware/Brave-Browser"],
    "Microsoft Edge": [HOME / ".config/microsoft-edge"],
    "Opera": [HOME / ".config/opera", HOME / ".config/opera-stable"],
    "Vivaldi": [HOME / ".config/vivaldi"],
    "Яндекс.Браузер": [HOME / ".config/yandex-browser", HOME / ".config/yandex-browser-beta"],
}
FIREFOX_DIRS = [HOME / ".mozilla/firefox", HOME / "snap/firefox/common/.mozilla/firefox"]

# В контейнере домашнего каталога пользователя нет: профиль браузера
# пробрасывается томом, а сюда попадают пути до него.
# Пример: AVITO_BROWSER_PROFILES=/host-browser/google-chrome:/host-browser/chromium
EXTRA_PROFILES_ENV = "AVITO_BROWSER_PROFILES"


def _extra_roots() -> list[Path]:
    raw = os.environ.get(EXTRA_PROFILES_ENV, "")
    return [Path(item) for item in raw.split(":") if item.strip()]


@dataclass
class BrowserProfile:
    browser: str
    profile: str
    cookies_db: Path
    kind: str  # chromium | firefox
    root: Path | None = None

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.browser}:{self.profile}"

    def as_dict(self) -> dict:
        return {"key": self.key, "browser": self.browser, "profile": self.profile}

    def user_agent(self) -> str:
        """User-Agent этого браузера — cookies без него не работают.

        Версия берётся из самого профиля (файл «Last Version»), платформа —
        Linux, потому что профиль лежит на этой машине.
        """
        if self.kind != "chromium" or not self.root:
            return ""
        try:
            version = (self.root / "Last Version").read_text(encoding="utf-8").strip()
        except OSError:
            return ""
        major = re.match(r"(\d+)", version)
        if not major:
            return ""
        return (
            f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{major.group(1)}.0.0.0 Safari/537.36"
        )


# ──────────────────────────────────────────────────────── поиск профилей

def find_profiles() -> list[BrowserProfile]:
    """Все профили браузеров, где есть база cookies."""
    profiles: list[BrowserProfile] = []

    chromium_roots = [
        (browser, root)
        for browser, roots in CHROMIUM_BROWSERS.items()
        for root in roots
    ]
    chromium_roots += [(root.name or "Браузер", root) for root in _extra_roots()]

    for browser, root in chromium_roots:
        if not root.is_dir():
            continue
        for profile_dir in sorted(root.iterdir()):
            if not profile_dir.is_dir():
                continue
            for candidate in (profile_dir / "Cookies", profile_dir / "Network/Cookies"):
                if candidate.is_file():
                    profiles.append(BrowserProfile(
                        browser=browser, profile=profile_dir.name,
                        cookies_db=candidate, kind="chromium", root=root,
                    ))
                    break

    for root in FIREFOX_DIRS:
        if not root.is_dir():
            continue
        for profile_dir in sorted(root.iterdir()):
            candidate = profile_dir / "cookies.sqlite"
            if candidate.is_file():
                profiles.append(BrowserProfile(
                    browser="Firefox", profile=profile_dir.name,
                    cookies_db=candidate, kind="firefox", root=root,
                ))

    return profiles


# ──────────────────────────────────────────────────────── расшифровка Chromium

def _chromium_keys() -> list[bytes]:
    """Ключи шифрования: из системной связки ключей и запасной 'peanuts'."""
    from hashlib import pbkdf2_hmac

    passwords = [CHROMIUM_FALLBACK_PASSWORD]
    try:
        import secretstorage

        connection = secretstorage.dbus_init()
        collection = secretstorage.get_default_collection(connection)
        if not collection.is_locked():
            for item in collection.get_all_items():
                label = (item.get_label() or "").lower()
                if "safe storage" in label:
                    passwords.insert(0, item.get_secret())
    except Exception as err:
        logger.debug(f"Связка ключей недоступна, использую запасной пароль: {err}")

    return [
        pbkdf2_hmac("sha1", password, CHROMIUM_SALT, CHROMIUM_ITERATIONS, 16)
        for password in passwords
    ]


def _decrypt_chromium(encrypted: bytes, keys: list[bytes]) -> str | None:
    if not encrypted:
        return None

    # незашифрованное значение
    if encrypted[:3] not in (b"v10", b"v11"):
        try:
            return encrypted.decode("utf-8")
        except UnicodeDecodeError:
            return None

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    payload = encrypted[3:]
    for key in keys:
        try:
            decryptor = Cipher(algorithms.AES(key), modes.CBC(CHROMIUM_IV)).decryptor()
            plain = decryptor.update(payload) + decryptor.finalize()
            if not plain:
                continue
            plain = plain[: -plain[-1]] if 0 < plain[-1] <= 16 else plain  # снимаем padding

            for candidate in (plain, plain[32:]):  # Chrome 127+ дописывает 32 байта хэша домена
                if not candidate:
                    continue
                try:
                    value = candidate.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                # пустое или мусорное значение = ключ не тот, пробуем следующий
                if value and value.isprintable():
                    return value
        except Exception:
            continue
    return None


def _is_avito_domain(domain: str) -> bool:
    return (domain or "").lstrip(".").lower().endswith(".avito.ru") or \
        (domain or "").lstrip(".").lower() == "avito.ru"


def _chromium_expires(value) -> float | None:
    try:
        expires = float(value or 0) / 1_000_000 - CHROMIUM_EPOCH_OFFSET
    except (TypeError, ValueError):
        return None
    return expires if expires > time.time() else None


def _read_chromium_records(profile: BrowserProfile) -> list[dict]:
    keys = _chromium_keys()
    records = []

    with tempfile.TemporaryDirectory() as tmp:
        # копируем базу: браузер может быть открыт и держать блокировку
        copy_path = Path(tmp) / "Cookies"
        shutil.copy2(profile.cookies_db, copy_path)
        connection = sqlite3.connect(f"file:{copy_path}?mode=ro", uri=True)
        try:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(cookies)")
            }

            def column(name: str, fallback: str) -> str:
                return name if name in columns else fallback

            rows = connection.execute(
                "SELECT host_key, name, value, encrypted_value, "
                f"{column('path', "'/'")}, {column('expires_utc', '0')}, "
                f"{column('is_secure', '0')}, {column('is_httponly', '0')}, "
                f"{column('samesite', '-1')} FROM cookies "
                "WHERE host_key LIKE '%avito.ru'"
            ).fetchall()
        finally:
            connection.close()

    undecrypted = 0
    for (
        host_key, name, value, encrypted_value, path, expires_utc,
        is_secure, is_httponly, same_site,
    ) in rows:
        if not _is_avito_domain(host_key):
            continue
        resolved = value or _decrypt_chromium(encrypted_value, keys)
        if resolved:
            record = {
                "name": name,
                "value": resolved,
                "domain": host_key,
                "path": path or "/",
                "secure": bool(is_secure),
                "httpOnly": bool(is_httponly),
            }
            if expires := _chromium_expires(expires_utc):
                record["expires"] = expires
            try:
                same_site_code = int(same_site)
            except (TypeError, ValueError):
                same_site_code = -1
            same_site_value = {-1: None, 0: "None", 1: "Lax", 2: "Strict"}.get(
                same_site_code
            )
            if same_site_value:
                record["sameSite"] = same_site_value
            records.append(record)
        else:
            undecrypted += 1

    if undecrypted:
        logger.warning(f"Не удалось расшифровать {undecrypted} cookies — нужен доступ к связке ключей")
    return records


def _read_chromium(profile: BrowserProfile) -> dict:
    return {item["name"]: item["value"] for item in _read_chromium_records(profile)}


def _read_firefox_records(profile: BrowserProfile) -> list[dict]:
    records = []
    with tempfile.TemporaryDirectory() as tmp:
        copy_path = Path(tmp) / "cookies.sqlite"
        shutil.copy2(profile.cookies_db, copy_path)
        connection = sqlite3.connect(f"file:{copy_path}?mode=ro", uri=True)
        try:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(moz_cookies)")
            }

            def column(name: str, fallback: str) -> str:
                return name if name in columns else fallback

            rows = connection.execute(
                "SELECT host, name, value, "
                f"{column('path', "'/'")}, {column('expiry', '0')}, "
                f"{column('isSecure', '0')}, {column('isHttpOnly', '0')}, "
                f"{column('sameSite', '0')} FROM moz_cookies "
                "WHERE host LIKE '%avito.ru'"
            ).fetchall()
        finally:
            connection.close()
    for host, name, value, path, expiry, is_secure, is_httponly, same_site in rows:
        if not value or not _is_avito_domain(host):
            continue
        record = {
            "name": name,
            "value": value,
            "domain": host,
            "path": path or "/",
            "secure": bool(is_secure),
            "httpOnly": bool(is_httponly),
        }
        try:
            if float(expiry or 0) > time.time():
                record["expires"] = float(expiry)
        except (TypeError, ValueError):
            pass
        same_site_value = {1: "Lax", 2: "Strict"}.get(int(same_site or 0))
        if same_site_value:
            record["sameSite"] = same_site_value
        records.append(record)
    return records


def _read_firefox(profile: BrowserProfile) -> dict:
    return {item["name"]: item["value"] for item in _read_firefox_records(profile)}


# ──────────────────────────────────────────────────────── публичный интерфейс

def read_cookies(profile: BrowserProfile) -> dict:
    if profile.kind == "firefox":
        return _read_firefox(profile)
    return _read_chromium(profile)


def read_cookie_records(profile: BrowserProfile) -> list[dict]:
    """Cookies with their original domain/path attributes for Playwright."""
    if profile.kind == "firefox":
        return _read_firefox_records(profile)
    return _read_chromium_records(profile)


def scan() -> list[dict]:
    """Профили браузеров с количеством найденных cookies Avito."""
    result = []
    for profile in find_profiles():
        entry = profile.as_dict()
        try:
            cookies = read_cookies(profile)
            entry["count"] = len(cookies)
            entry["has_ft"] = "ft" in cookies
            entry["error"] = None
        except Exception as err:
            entry["count"] = 0
            entry["has_ft"] = False
            entry["error"] = str(err)
        result.append(entry)
    # профили с ключевой cookie — первыми
    result.sort(key=lambda item: (item["has_ft"], item["count"]), reverse=True)
    return result


def import_from(profile_key: str = "") -> dict:
    """
    Забирает cookies Avito из браузера. Без ключа берёт лучший найденный профиль.
    """
    profiles = {profile.key: profile for profile in find_profiles()}
    if not profiles:
        raise RuntimeError(
            "Не нашёл ни одного браузера с cookies. Поддерживаются Chrome, Chromium, "
            "Brave, Edge, Opera, Vivaldi, Яндекс.Браузер и Firefox."
        )

    if profile_key:
        profile = profiles.get(profile_key)
        if not profile:
            raise RuntimeError("Такой профиль браузера не найден")
        candidates = [profile]
    else:
        # сами выбираем профиль, где есть ft и больше всего cookies
        scored = []
        for profile in profiles.values():
            try:
                records = read_cookie_records(profile)
                cookies = {item["name"]: item["value"] for item in records}
            except Exception:
                continue
            scored.append((("ft" in cookies), len(cookies), profile, cookies, records))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        if not scored or not scored[0][1]:
            raise RuntimeError(
                "В браузерах нет cookies Avito. Открой avito.ru в браузере "
                "(в обычном окне, не в инкогнито) и нажми кнопку ещё раз."
            )
        best = scored[0]
        return {
            "cookies": best[3],
            "cookie_records": best[4],
            "browser": best[2].browser,
            "profile": best[2].profile,
            "user_agent": best[2].user_agent(),
        }

    profile = candidates[0]
    records = read_cookie_records(profile)
    cookies = {item["name"]: item["value"] for item in records}
    if not cookies:
        raise RuntimeError(
            f"В профиле {profile.browser} / {profile.profile} нет cookies Avito. "
            "Открой avito.ru в этом браузере и попробуй снова."
        )
    return {
        "cookies": cookies,
        "cookie_records": records,
        "browser": profile.browser,
        "profile": profile.profile,
        "user_agent": profile.user_agent(),
    }
