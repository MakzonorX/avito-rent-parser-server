"""Отпечаток браузера, из которого взята сессия Avito.

Avito (как и стоящий перед ним антибот) сверяет между собой три вещи:
TLS-рукопожатие, порядок и состав заголовков, и cookies. Если cookies выданы
Chrome 136 на Linux, а запрос уходит с TLS Chrome 136 и заголовками Windows —
это несоответствие, и оно ловится. Поэтому отпечаток собирается ровно один раз
и в одном месте: и HTTP-клиент, и хранилище cookies берут его отсюда.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Профили, которые curl_cffi умеет воспроизводить на уровне TLS/HTTP2.
# Держим список отсортированным: подбирается ближайший, не новее браузера.
CHROME_IMPERSONATE_VERSIONS = (
    99, 100, 101, 104, 107, 110, 116, 119, 120, 123, 124, 131, 133, 136, 142, 145, 146,
)

DEFAULT_CHROME_VERSION = 136
DEFAULT_USER_AGENT = (
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{DEFAULT_CHROME_VERSION}.0.0.0 Safari/537.36"
)
ACCEPT_LANGUAGE = "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7"

# Chrome шлёт заголовки в стабильном порядке, и порядок тоже является частью
# отпечатка. Значения подставляются ниже, важна именно последовательность.
NAVIGATION_HEADER_ORDER = (
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "upgrade-insecure-requests",
    "user-agent",
    "accept",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-user",
    "sec-fetch-dest",
    "referer",
    "accept-encoding",
    "accept-language",
    "priority",
)

XHR_HEADER_ORDER = (
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "user-agent",
    "accept",
    "x-requested-with",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "referer",
    "accept-encoding",
    "accept-language",
    "priority",
)

NAVIGATION_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,"
    "image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
)
# accept-encoding намеренно не задаём вручную: его выставляет сам curl_cffi
# вместе с профилем браузера, и он же отвечает за распаковку ответа.


def chrome_major(user_agent: str) -> int | None:
    match = re.search(r"(?:Chrome|Chromium|CriOS)/(\d+)", user_agent or "")
    return int(match.group(1)) if match else None


def _platform_for(user_agent: str) -> str:
    """Значение sec-ch-ua-platform ровно под ту ОС, что заявлена в User-Agent."""
    agent = user_agent or ""
    if "Android" in agent:
        return "Android"
    if "Mac OS" in agent or "Macintosh" in agent:
        return "macOS"
    if "CrOS" in agent:
        return "Chrome OS"
    if "Windows" in agent:
        return "Windows"
    if "X11" in agent or "Linux" in agent:
        return "Linux"
    return "Windows"


def _impersonate_for(major: int | None) -> str:
    if not major:
        major = DEFAULT_CHROME_VERSION
    suitable = [v for v in CHROME_IMPERSONATE_VERSIONS if v <= major]
    version = suitable[-1] if suitable else CHROME_IMPERSONATE_VERSIONS[0]
    # в curl_cffi профиль 133 называется chrome133a
    return f"chrome{version}" + ("a" if version == 133 else "")


@dataclass
class BrowserFingerprint:
    """Согласованный набор: TLS-профиль + заголовки одного и того же браузера."""

    user_agent: str = DEFAULT_USER_AGENT
    impersonate: str = _impersonate_for(DEFAULT_CHROME_VERSION)
    platform: str = "Windows"
    major: int = DEFAULT_CHROME_VERSION
    is_mobile: bool = False
    accept_language: str = ACCEPT_LANGUAGE
    client_hints: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        """Формат, в котором отпечаток лежит рядом с cookies на диске."""
        return {
            "impersonate": self.impersonate,
            "user_agent": self.user_agent,
            "platform": self.platform,
            "headers": {
                "user-agent": self.user_agent,
                **self.client_hints,
                "accept-language": self.accept_language,
            },
        }

    def _ordered(self, order: tuple, values: dict) -> dict:
        """Собирает заголовки в том порядке, в каком их шлёт настоящий Chrome."""
        headers = {}
        for name in order:
            value = values.get(name)
            if value:
                headers[name] = value
        # то, что не описано в порядке, дописываем в конец
        for name, value in values.items():
            if name not in headers and value:
                headers[name] = value
        return headers

    def navigation_headers(self, referer: str = "") -> dict:
        """Заголовки перехода по ссылке — как при открытии вкладки."""
        return self._ordered(NAVIGATION_HEADER_ORDER, {
            **self.client_hints,
            "upgrade-insecure-requests": "1",
            "user-agent": self.user_agent,
            "accept": NAVIGATION_ACCEPT,
            # без referer это переход из закладки/адресной строки
            "sec-fetch-site": "same-origin" if referer else "none",
            "sec-fetch-mode": "navigate",
            "sec-fetch-user": "?1",
            "sec-fetch-dest": "document",
            "referer": referer,
            "accept-language": self.accept_language,
            "priority": "u=0, i",
        })

    def xhr_headers(self, referer: str) -> dict:
        """Заголовки фонового запроса, который страница делает сама."""
        return self._ordered(XHR_HEADER_ORDER, {
            **self.client_hints,
            "user-agent": self.user_agent,
            "accept": "*/*",
            "x-requested-with": "XMLHttpRequest",
            "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
            "referer": referer,
            "accept-language": self.accept_language,
            "priority": "u=1, i",
        })


def from_profile(profile: dict | None) -> BrowserFingerprint | None:
    """Готовый отпечаток от поставщика cookies (например, spfa.ru).

    Сервис выдаёт cookies вместе с тем профилем, под которым их получил —
    вплоть до мобильного Chrome. Собирать отпечаток заново по одному User-Agent
    в этом случае неправильно: мы потеряем именно то, к чему привязаны cookies.
    """
    if not isinstance(profile, dict):
        return None

    impersonate = profile.get("impersonate")
    headers = profile.get("headers") if isinstance(profile.get("headers"), dict) else {}
    user_agent = profile.get("user_agent") or headers.get("user-agent") or ""
    if not impersonate or not user_agent:
        return None

    fingerprint = build(user_agent)
    fingerprint.impersonate = impersonate
    # client hints от сервиса важнее наших: они согласованы с его профилем
    hints = {
        name: value
        for name, value in headers.items()
        if name.lower().startswith("sec-ch-ua")
    }
    if hints:
        fingerprint.client_hints = hints
    if headers.get("accept-language"):
        fingerprint.accept_language = headers["accept-language"]
    return fingerprint


def build(user_agent: str = "", accept_language: str = ACCEPT_LANGUAGE) -> BrowserFingerprint:
    """Собирает отпечаток по User-Agent браузера, откуда пришли cookies."""
    user_agent = (user_agent or "").strip() or DEFAULT_USER_AGENT
    major = chrome_major(user_agent) or DEFAULT_CHROME_VERSION
    platform = _platform_for(user_agent)
    is_mobile = "Mobile" in user_agent or "Android" in user_agent

    return BrowserFingerprint(
        user_agent=user_agent,
        impersonate=_impersonate_for(major),
        platform=platform,
        major=major,
        is_mobile=is_mobile,
        accept_language=accept_language,
        client_hints={
            "sec-ch-ua": (
                f'"Chromium";v="{major}", "Google Chrome";v="{major}", '
                f'"Not.A/Brand";v="99"'
            ),
            "sec-ch-ua-mobile": "?1" if is_mobile else "?0",
            "sec-ch-ua-platform": f'"{platform}"',
        },
    )
