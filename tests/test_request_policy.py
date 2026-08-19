"""Проверки правил обращения к Avito: темп, реакция на защиту, паузы."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from parser.http.client import HttpClient
from parser.http.policy import (
    AvitoBlockedError,
    looks_like_block_page,
    retry_after_seconds,
)
from dto import AvitoConfig
from rent.config import RentConfig


class FakeProxy:
    def get_httpx_proxy(self):
        return None


class FakeResponse:
    def __init__(self, status_code=200, text="{}", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {"content-type": "application/json"}
        self.cookies = {}


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.headers_seen = []

    def request(self, *args, **kwargs):
        self.calls += 1
        self.headers_seen.append(kwargs.get("headers") or {})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def close(self):
        pass


def make_client(responses, retries=5):
    client = HttpClient(
        proxy=FakeProxy(),
        timeout=1,
        max_retries=retries,
        retry_delay=0,
        request_interval=0,
        request_interval_max=0,
    )
    client._client.close()
    client._client = FakeSession(responses)
    return client


def test_http_block_is_not_retried():
    client = make_client([FakeResponse(429)] * 5)
    try:
        client.request("GET", "https://www.avito.ru/api/items?secret=hidden")
    except AvitoBlockedError as error:
        assert error.status_code == 429
    else:
        raise AssertionError("429 must raise AvitoBlockedError")
    assert client._client.calls == 1, "block response was retried"
    print("✓ блокировка не повторяется")


def test_captcha_html_is_a_block():
    assert looks_like_block_page(
        200,
        "<html><title>Доступ временно ограничен</title></html>",
        "text/html",
    )
    assert looks_like_block_page(
        200,
        "<html><title>Доступ ограничен: проблема с IP</title></html>",
        "text/html",
    )
    assert looks_like_block_page(439, "{}", "application/json"), "439 — защита Avito"
    assert not looks_like_block_page(200, '{"items": []}', "application/json")
    print("✓ защитная HTML-страница распознаётся даже с HTTP 200")


def test_working_page_is_not_a_block():
    """Слово captcha живёт в обычных скриптах Avito — это не блокировка."""
    working_page = (
        "<html><head><title>Авито — Объявления на сайте Авито</title></head>"
        "<body><script>window.__captcha_config={provider:'captcha'}</script>"
        "<div data-marker='item'>2-к. квартира</div></body></html>"
    )
    assert not looks_like_block_page(200, working_page, "text/html"), \
        "рабочая выдача принята за блокировку"
    print("✓ рабочая страница не считается блокировкой из-за слова captcha")


def test_retry_after():
    assert retry_after_seconds("120") == 120
    assert retry_after_seconds("garbage") is None
    print("✓ Retry-After учитывается")


def test_navigation_and_xhr_look_different():
    """Переход и фоновый запрос обязаны отличаться, как в браузере."""
    client = make_client([FakeResponse(), FakeResponse()])
    client.navigate("https://www.avito.ru/tyumen/kvartiry")
    client.xhr("https://www.avito.ru/web/1/js/items?page=1")

    navigation, xhr = client._client.headers_seen
    assert navigation["sec-fetch-mode"] == "navigate"
    assert navigation["sec-fetch-dest"] == "document"
    assert "text/html" in navigation["accept"]
    assert "referer" not in navigation, "переход из адресной строки идёт без Referer"

    assert xhr["sec-fetch-mode"] == "cors"
    assert xhr["sec-fetch-dest"] == "empty"
    assert xhr["x-requested-with"] == "XMLHttpRequest"
    assert xhr["referer"] == "https://www.avito.ru/tyumen/kvartiry", \
        "фоновый запрос обязан уходить со страницы, которая открыта"
    print("✓ переход и фоновый запрос различаются, у XHR есть Referer")


def test_block_cooldown_stays_short():
    """После защиты ждём минуты, а не полчаса."""
    import webapp.runner as runner_module

    class FakeParser:
        good_request_count = 0
        bad_request_count = 1
        http = None

        def parse(self):
            raise AvitoBlockedError("https://www.avito.ru/api/items", 439)

    avito = AvitoConfig(
        urls=["https://www.avito.ru/tyumen/kvartiry"],
        use_own_cookies=False,
        block_cooldown=90,
    )
    rent = RentConfig(first_run_silent=False, auto_refresh_cookies=False)
    runner = runner_module.ParserRunner()
    original_load = runner_module.settings.load
    original_uniform = runner_module.random.uniform
    original_builder = runner._build_parser
    original_refresh = runner.refresh_session_from_browser
    runner_module.settings.load = lambda: (avito, rent)
    runner_module.random.uniform = lambda low, high: 1.0
    runner._build_parser = lambda *args, **kwargs: FakeParser()
    runner.refresh_session_from_browser = lambda *args, **kwargs: False
    try:
        first = runner._run_cycle()
        second = runner._run_cycle()
    finally:
        runner_module.settings.load = original_load
        runner_module.random.uniform = original_uniform
        runner._build_parser = original_builder
        runner.refresh_session_from_browser = original_refresh

    assert first == 90 and second == 180, f"получили {first} и {second}"
    assert second <= runner_module.MAX_BLOCK_COOLDOWN
    assert runner.consecutive_blocks == 2 and runner.cycles == 2
    print("✓ пауза после защиты измеряется минутами и не растёт бесконечно")


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"\nВсе проверки пройдены ({len(tests)})")
