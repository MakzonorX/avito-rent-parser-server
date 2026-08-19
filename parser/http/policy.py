"""Правила обращения к Avito: темп запросов и реакция на защитный ответ.

Темп подобран под то, как ведёт себя человек с открытой вкладкой: пара секунд
между действиями, чуть дольше — пока читает выдачу. Это не «тормоз ради
тормоза»: одинаковые интервалы секунда-в-секунду видны в логах Avito лучше, чем
сама частота, поэтому паузы короткие, но всегда разные.

Защитный ответ (429/439/403 или страница проверки) не повторяется сразу: это не
сетевая ошибка, повтор её только усугубляет. Но и получасовой сон здесь не
нужен — достаточно короткой паузы и обновления сессии.
"""
from __future__ import annotations

import random
import re
import time
from email.utils import parsedate_to_datetime

# 439 — фирменный код Avito «подтверди, что ты человек»
BLOCK_STATUS_CODES = frozenset({403, 429, 439})

# Ищем только в <title>: на нормальных страницах Avito слово «captcha»
# встречается в собственных скриптах, и поиск по всему HTML принимал рабочую
# выдачу за блокировку.
BLOCK_TITLE_MARKERS = (
    "проблема с ip",
    "доступ ограничен",
    "доступ временно ограничен",
    "подтвердите, что вы не робот",
    "слишком много запросов",
    "ошибка 429",
)

# Фразы, которые на рабочей странице не встречаются ни при каких условиях.
BLOCK_BODY_MARKERS = (
    "мы заметили подозрительную активность",
    "ваш ip-адрес заблокирован",
    "доступ с вашего ip-адреса ограничен",
)

TITLE_PATTERN = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

# Между запросами внутри одного «визита». Человек с открытой вкладкой
# кликает именно в таком темпе.
DEFAULT_MIN_INTERVAL = 2.0
DEFAULT_MAX_INTERVAL = 6.0

# Пауза после открытия страницы — пока глазами прошёлся по выдаче.
READING_PAUSE = (2.5, 7.0)


class AvitoBlockedError(RuntimeError):
    """Avito показал защиту. Повторять запрос прямо сейчас нельзя."""

    def __init__(
        self,
        url: str,
        status_code: int = 0,
        retry_after: int | None = None,
    ):
        self.url = url
        self.status_code = status_code
        self.retry_after = retry_after
        status = f"HTTP {status_code}" if status_code else "страница проверки"
        super().__init__(
            f"Avito ответил защитой ({status}). Обновляю сессию и пробую позже"
        )


def retry_after_seconds(value: str | None, now: float | None = None) -> int | None:
    """Разбирает Retry-After и в секундах, и в виде HTTP-даты."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return max(0, int(value))
    try:
        target = parsedate_to_datetime(value).timestamp()
        return max(0, int(target - (time.time() if now is None else now)))
    except (TypeError, ValueError, OverflowError):
        return None


def looks_like_block_page(
    status_code: int,
    body: str = "",
    content_type: str = "",
) -> bool:
    """Ловит и HTTP-коды блокировки, и страницу проверки, отданную с 200."""
    if status_code in BLOCK_STATUS_CODES:
        return True

    sample = (body or "")[:250_000]
    lowered = sample.lower()
    if "html" not in (content_type or "").lower() and "<html" not in lowered:
        return False

    title = TITLE_PATTERN.search(sample)
    if title and any(
        marker in title.group(1).lower() for marker in BLOCK_TITLE_MARKERS
    ):
        return True

    return any(marker in lowered for marker in BLOCK_BODY_MARKERS)


class RequestPacer:
    """Держит короткую, но всегда разную паузу между запросами."""

    def __init__(
        self,
        minimum: float = DEFAULT_MIN_INTERVAL,
        maximum: float = DEFAULT_MAX_INTERVAL,
        stop_event=None,
        initial_minimum: float = 0.0,
        initial_maximum: float = 0.0,
    ):
        self.minimum = max(0.0, float(minimum))
        self.maximum = max(self.minimum, float(maximum))
        self.initial_minimum = max(0.0, float(initial_minimum))
        self.initial_maximum = max(self.initial_minimum, float(initial_maximum))
        self.stop_event = stop_event
        self._last_started_at: float | None = None
        self._next_interval = 0.0

    def sleep(self, seconds: float) -> bool:
        """Прерываемая пауза. False — попросили остановиться."""
        if seconds <= 0:
            return True
        if self.stop_event is not None:
            return not self.stop_event.wait(seconds)
        time.sleep(seconds)
        return True

    def wait(self) -> bool:
        """Ждёт до следующего «клика». False — попросили остановиться."""
        now = time.monotonic()
        if self._last_started_at is None:
            delay = random.uniform(self.initial_minimum, self.initial_maximum)
        else:
            delay = max(0.0, self._last_started_at + self._next_interval - now)

        if not self.sleep(delay):
            return False

        self._last_started_at = time.monotonic()
        self._next_interval = random.uniform(self.minimum, self.maximum)
        return True

    def read_page(self) -> bool:
        """Пауза «человек смотрит на открытую страницу»."""
        return self.sleep(random.uniform(*READING_PAUSE))


def retry_delay(base: float, attempt: int, cap: float = 30.0) -> float:
    """Отступ для настоящих сетевых сбоев — с джиттером и низким потолком."""
    value = min(float(cap), max(0.0, float(base)) * (2 ** max(0, attempt - 1)))
    return value * random.uniform(0.85, 1.15)
