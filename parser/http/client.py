"""Клиент, который ходит к Avito так же, как открытая вкладка браузера.

Два вида запросов, и они устроены по-разному — именно так, как в браузере:

* `navigate()` — переход по ссылке. Заголовки перехода (`sec-fetch-mode:
  navigate`, `Accept: text/html`), в ответ приходит HTML страницы.
* `xhr()` — фоновый запрос, который страница делает сама. Обязателен `Referer`
  на страницу, с которой он ушёл, и `sec-fetch-site: same-origin`.

Раньше парсер сразу дёргал внутренний `/web/1/js/items` без единого перехода —
в браузере такого не бывает никогда, и Avito отвечал 439.
"""
from urllib.parse import urlsplit

from curl_cffi import requests
from loguru import logger

from parser.cookies import jar as cookie_jar
from parser.cookies.base import CookiesProvider
from parser.http import fingerprint as fingerprint_module
from parser.http.policy import (
    AvitoBlockedError,
    RequestPacer,
    looks_like_block_page,
    retry_after_seconds,
    retry_delay,
)
from parser.proxies.proxy import Proxy

AVITO_HOME = "https://www.avito.ru/"


class HttpClient:
    def __init__(
        self,
        proxy: Proxy,
        cookies: CookiesProvider | None = None,
        timeout: int = 30,
        max_retries: int = 3,
        retry_delay: int = 5,
        block_threshold: int = 3,
        request_interval: float = 2.0,
        request_interval_max: float = 6.0,
        stop_event=None,
    ):
        self.proxy = proxy
        self.cookies = cookies
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        # Оставлен ради совместимости со старым config.toml: порог блокировок
        # больше не набирается, защитный ответ обрабатывается сразу.
        self.block_threshold = block_threshold
        self._stop_event = stop_event
        self._pacer = RequestPacer(
            minimum=request_interval,
            maximum=request_interval_max,
            stop_event=stop_event,
        )
        # Страница, на которой «стоит» наша вкладка: с неё уходят XHR.
        self.current_page = AVITO_HOME
        self.fingerprint = self._build_fingerprint()
        self._client = self._build_client()

    # ---------- сборка сессии ----------

    def _build_fingerprint(self):
        if not self.cookies:
            return fingerprint_module.build("")

        # Поставщик cookies может отдать готовый профиль (spfa.ru отдаёт тот,
        # под которым выпустил сессию) — он точнее, чем угаданный по User-Agent.
        supplied = fingerprint_module.from_profile(self.cookies.get_fingerprint())
        if supplied:
            return supplied
        return fingerprint_module.build(self.cookies.get_user_agent() or "")

    def _build_client(self) -> requests.Session:
        session = requests.Session(impersonate=self.fingerprint.impersonate)
        # Значения, общие для всех запросов. Остальное подставляется на каждый
        # запрос отдельно, потому что переход и XHR шлют разные наборы.
        session.headers.update({
            "user-agent": self.fingerprint.user_agent,
            "accept-language": self.fingerprint.accept_language,
            **self.fingerprint.client_hints,
        })

        if self.cookies:
            records = self._provider_records()
            loaded = cookie_jar.apply_to_session(session, records)
            logger.info(
                f"Сессия браузера: {loaded} cookies, "
                f"{self.fingerprint.impersonate} / {self.fingerprint.platform}"
                f"{' · ft на месте' if 'ft' in cookie_jar.to_mapping(records) else ' · без ft'}"
            )

        proxy = self.proxy.get_httpx_proxy() if self.proxy else None
        if proxy:
            session.proxies = {"http": proxy, "https": proxy}

        return session

    def _provider_records(self) -> list[dict]:
        """Cookies с их областью действия — или подъём старого плоского формата."""
        getter = getattr(self.cookies, "get_records", None)
        if callable(getter):
            records = getter()
            if records:
                return records
        try:
            return cookie_jar.from_mapping(self.cookies.get())
        except Exception:
            return []

    def refresh_session(self) -> None:
        """Пересобирает сессию под текущие cookies (после их обновления)."""
        try:
            self._client.close()
        except Exception:
            pass
        self.fingerprint = self._build_fingerprint()
        self.current_page = AVITO_HOME
        self._client = self._build_client()

    @staticmethod
    def _safe_url(url: str) -> str:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}{parts.path}"

    def _wait(self, delay: float) -> bool:
        return self._pacer.sleep(delay)

    def _absorb_cookies(self, response) -> None:
        if not self.cookies:
            return
        try:
            self.cookies.update(response)
            absorb = getattr(self.cookies, "absorb_session", None)
            if callable(absorb):
                absorb(self._client)
        except Exception as err:
            logger.debug(f"Не удалось сохранить обновлённые cookies: {err}")

    # ---------- запросы ----------

    def navigate(self, url: str, referer: str = ""):
        """Переход по ссылке — как открытая вкладка. Возвращает ответ с HTML."""
        response = self._send(
            "GET",
            url,
            headers=self.fingerprint.navigation_headers(referer=referer),
        )
        self.current_page = url
        return response

    def xhr(self, url: str, referer: str = ""):
        """Фоновый запрос страницы. Referer обязателен — иначе это не браузер."""
        return self._send(
            "GET",
            url,
            headers=self.fingerprint.xhr_headers(referer or self.current_page),
        )

    def read_page(self) -> bool:
        """Пауза «человек смотрит выдачу» перед следующим действием."""
        return self._pacer.read_page()

    def request(self, method: str, url: str, **kwargs):
        """Совместимость со старым кодом: обычный переход по ссылке."""
        return self.navigate(url) if method.upper() == "GET" else self._send(
            method, url, **kwargs
        )

    def _send(self, method: str, url: str, headers: dict | None = None, **kwargs):
        last_exc = None

        for attempt in range(1, self.max_retries + 1):
            if not self._pacer.wait():
                raise RuntimeError("Запрос отменён: парсер останавливается")
            try:
                response = self._client.request(
                    method,
                    url,
                    timeout=self.timeout,
                    headers=headers,
                    **kwargs,
                )

                self._absorb_cookies(response)

                content_type = response.headers.get("content-type", "")
                if looks_like_block_page(
                    response.status_code,
                    response.text,
                    content_type,
                ):
                    logger.warning(
                        f"Avito ответил защитой ({response.status_code}) на "
                        f"{self._safe_url(url)}"
                    )
                    raise AvitoBlockedError(
                        url=url,
                        status_code=response.status_code,
                        retry_after=retry_after_seconds(
                            response.headers.get("retry-after")
                        ),
                    )

                if response.status_code >= 400:
                    if response.status_code not in {408, 425, 500, 502, 503, 504}:
                        raise RuntimeError(
                            f"Avito вернул HTTP {response.status_code} для "
                            f"{self._safe_url(url)}"
                        )
                    last_exc = RuntimeError(
                        f"Временная ошибка Avito: HTTP {response.status_code}"
                    )
                    if attempt < self.max_retries:
                        delay = retry_delay(self.retry_delay, attempt)
                        logger.warning(
                            f"Временная ошибка HTTP {response.status_code}; "
                            f"повтор {attempt + 1}/{self.max_retries} через {delay:.1f} сек."
                        )
                        if not self._wait(delay):
                            raise RuntimeError("Повтор отменён: парсер останавливается")
                        continue
                    break

                return response

            except AvitoBlockedError:
                raise
            except requests.RequestsError as e:
                last_exc = e
                if attempt >= self.max_retries:
                    break
                delay = retry_delay(self.retry_delay, attempt)
                logger.warning(
                    f"Сетевая ошибка, повтор {attempt + 1}/{self.max_retries} "
                    f"через {delay:.1f} сек.: {e}"
                )
                if not self._wait(delay):
                    raise RuntimeError("Повтор отменён: парсер останавливается")

        raise RuntimeError("HTTP запросы были неуспешными") from last_exc

    def close(self) -> None:
        self._client.close()
