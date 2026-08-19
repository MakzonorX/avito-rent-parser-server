"""
Перенос сессии из браузера и предупреждение о протухших cookies.

Запуск: python tests/test_session_link.py
"""
import sys
import time
import zipfile
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dto import AvitoConfig
from parser.http.policy import AvitoBlockedError
from rent.config import RentConfig
from webapp import session_link


def test_bookmarklet_cookies_are_parsed():
    records = session_link.parse_cookie_string("ft=ABC; _avisc=xyz;  selected_locale=ru ")
    names = {r["name"]: r["value"] for r in records}
    assert names == {"ft": "ABC", "_avisc": "xyz", "selected_locale": "ru"}
    assert all(r["domain"] == ".avito.ru" for r in records)
    assert session_link.parse_cookie_string("") == []
    print("✓ строка document.cookie разбирается")


def test_extension_cookies_keep_scope_and_httponly():
    """Ради HttpOnly расширение и нужно — без них не переносится вход в аккаунт."""
    records = session_link.parse_extension_cookies([
        {"name": "u", "value": "1", "domain": ".avito.ru", "path": "/",
         "httpOnly": True, "secure": True, "expirationDate": time.time() + 3600,
         "sameSite": "no_restriction"},
        {"name": "ft", "value": "2", "domain": ".avito.ru", "path": "/"},
        {"name": "", "value": "мусор"},
    ])
    assert len(records) == 2, "пустое имя должно отсеиваться"
    u = records[0]
    assert u["httpOnly"] is True and u["secure"] is True
    assert u["sameSite"] == "None"
    assert u["expires"] > time.time()
    print("✓ формат chrome.cookies переводится с сохранением HttpOnly и области")


def test_describe_detects_authenticated_session():
    anonymous = session_link.parse_cookie_string("ft=A; _avisc=B")
    assert session_link.describe(anonymous)["authenticated"] is False

    logged_in = session_link.parse_extension_cookies([
        {"name": "ft", "value": "A", "expirationDate": time.time() + 7200},
        {"name": "u", "value": "B", "httpOnly": True},
        {"name": "h_u", "value": "C", "httpOnly": True},
    ])
    info = session_link.describe(logged_in)
    assert info["authenticated"] is True, "вход в аккаунт не распознан"
    assert info["has_ft"] is True
    assert 1.9 < info["ft_hours_left"] < 2.1, info["ft_hours_left"]
    assert info["httponly_count"] == 2
    print("✓ вход в аккаунт и остаток жизни сессии определяются")


TOKEN = "8Kd_TestToken-42"


def test_extension_zip_has_baked_config():
    archive = session_link.build_extension_zip("http://localhost:9999", TOKEN)
    with zipfile.ZipFile(BytesIO(archive)) as zf:
        names = {Path(n).name for n in zf.namelist()}
        assert {"manifest.json", "background.js", "popup.html", "config.js"} <= names
        config = zf.read("avito-session-sync/config.js").decode()
        manifest = zf.read("avito-session-sync/manifest.json").decode()

    assert TOKEN in config and "http://localhost:9999" in config
    assert "__ADMIN_ORIGIN__" not in manifest, "адрес админки не подставлен в манифест"
    assert "http://localhost:9999/*" in manifest
    print("✓ расширение собирается с вшитым адресом и токеном")


def test_bookmarklet_carries_token():
    code = session_link.bookmarklet("http://localhost:9999", TOKEN)
    assert code.startswith("javascript:")
    assert TOKEN in code and "document.cookie" in code
    assert "navigator.userAgent" in code, "без User-Agent сессия не подойдёт"
    print("✓ закладка несёт токен, cookies и User-Agent")


def test_telegram_alert_after_twenty_minutes():
    """Пока парсер выкарабкивается сам — молчим. Не смог за 20 минут — зовём."""
    import webapp.runner as runner_module

    class FakeParser:
        good_request_count = 0
        bad_request_count = 1
        http = None

        def parse(self):
            raise AvitoBlockedError("https://www.avito.ru/tyumen", 429)

    avito = AvitoConfig(
        urls=["https://www.avito.ru/tyumen/kvartiry"],
        tg_token="123:abc", tg_chat_id=["111", "222"], block_cooldown=90,
    )
    rent = RentConfig(first_run_silent=False, auto_refresh_cookies=False)

    sent = []
    original = {
        "load": runner_module.settings.load,
        "notifier": runner_module.RentTelegramNotifier,
        "uniform": runner_module.random.uniform,
    }

    class FakeNotifier:
        def __init__(self, bot_token, chat_id, **kwargs):
            self.chat_id = chat_id

        def notify(self, message=None):
            sent.append((self.chat_id, message))

    runner_module.settings.load = lambda: (avito, rent)
    runner_module.random.uniform = lambda a, b: 1.0
    runner_module.RentTelegramNotifier = FakeNotifier

    runner = runner_module.ParserRunner()
    runner._build_parser = lambda *a, **kw: FakeParser()
    runner.refresh_session_from_browser = lambda *a, **kw: False
    try:
        runner._run_cycle()
        assert not sent, "предупреждение ушло слишком рано"
        assert runner.session_broken_since is not None

        # отматываем поломку на 21 минуту назад
        runner.session_broken_since = time.time() - 21 * 60
        runner._run_cycle()
        assert len(sent) == 2, f"ждали два получателя, ушло {len(sent)}"
        assert {chat for chat, _ in sent} == {"111", "222"}
        assert "протухла" in sent[0][1]

        # второй раз тем же людям не пишем
        runner._run_cycle()
        assert len(sent) == 2, "предупреждение продублировалось"

        # сессию принесли — состояние сбрасывается, ждём немедленной проверки
        runner.on_session_imported()
        assert runner.session_broken_since is None
        assert runner._wake_event.is_set()
    finally:
        runner_module.settings.load = original["load"]
        runner_module.RentTelegramNotifier = original["notifier"]
        runner_module.random.uniform = original["uniform"]

    print("✓ через 20 минут уходит одно предупреждение всем получателям")


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"\nВсе проверки пройдены ({len(tests)})")
