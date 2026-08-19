"""Отпечаток браузера и хранение cookies — то, на чём парсер палился.

Запуск: python tests/test_session.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from parser.cookies import jar as cookie_jar
from parser.http import fingerprint as fingerprint_module

LINUX_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36")
WINDOWS_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
MAC_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36")


def test_platform_matches_user_agent():
    """Заявленная ОС обязана совпадать с User-Agent — иначе это сразу видно."""
    assert fingerprint_module.build(LINUX_UA).client_hints["sec-ch-ua-platform"] == '"Linux"'
    assert fingerprint_module.build(WINDOWS_UA).client_hints["sec-ch-ua-platform"] == '"Windows"'
    assert fingerprint_module.build(MAC_UA).client_hints["sec-ch-ua-platform"] == '"macOS"'
    print("✓ sec-ch-ua-platform совпадает с ОС из User-Agent")


def test_impersonate_matches_browser_version():
    """TLS-профиль не должен быть новее самого браузера."""
    assert fingerprint_module.build(LINUX_UA).impersonate == "chrome136"
    # 140-го профиля в curl_cffi нет — берём ближайший снизу, а не сверху
    assert fingerprint_module.build(WINDOWS_UA).impersonate == "chrome136"
    assert fingerprint_module.build("").impersonate.startswith("chrome")
    print("✓ профиль curl_cffi подбирается под версию браузера")


def test_headers_keep_browser_order():
    """Порядок заголовков — тоже часть отпечатка."""
    headers = list(fingerprint_module.build(LINUX_UA).navigation_headers())
    assert headers.index("sec-ch-ua") < headers.index("user-agent")
    assert headers.index("user-agent") < headers.index("accept")
    assert headers.index("accept") < headers.index("accept-language")
    assert "accept-encoding" not in headers, "его ставит сам curl_cffi"
    print("✓ заголовки идут в порядке настоящего Chrome")


def test_supplied_profile_wins_over_guessing():
    """Сервис отдаёт cookies вместе со своим профилем — его и надо использовать."""
    mobile_ua = ("Mozilla/5.0 (Linux; Android 13; SM-A536B) AppleWebKit/537.36 "
                 "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36")
    supplied = fingerprint_module.from_profile({
        "impersonate": "chrome99_android",
        "headers": {
            "user-agent": mobile_ua,
            "sec-ch-ua-mobile": "?1",
            "sec-ch-ua-platform": '"Android"',
            "accept-language": "ru-RU,ru;q=0.9",
        },
    })
    assert supplied.impersonate == "chrome99_android", "потеряли профиль сервиса"
    assert supplied.user_agent == mobile_ua
    assert supplied.client_hints["sec-ch-ua-platform"] == '"Android"'
    assert supplied.accept_language == "ru-RU,ru;q=0.9"

    assert fingerprint_module.from_profile(None) is None
    assert fingerprint_module.from_profile({"headers": {}}) is None, "без impersonate — не профиль"
    print("✓ готовый отпечаток поставщика cookies не перезаписывается своим")


def test_jar_drops_expired_and_duplicates():
    """Именно из-за дублей jar раздувался со 172 записей до 348."""
    past, future = time.time() - 60, time.time() + 3600
    records = [
        {"name": "ft", "value": "old", "domain": ".avito.ru", "path": "/"},
        {"name": "ft", "value": "new", "domain": ".avito.ru", "path": "/"},
        {"name": "dead", "value": "x", "domain": ".avito.ru", "path": "/", "expires": past},
        {"name": "alive", "value": "y", "domain": ".avito.ru", "path": "/", "expires": future},
        {"name": "alien", "value": "z", "domain": ".google.com", "path": "/"},
        {"name": "scoped", "value": "a", "domain": "www.avito.ru", "path": "/profile"},
    ]
    result = cookie_jar.normalize(records)
    jar = cookie_jar.to_mapping(result)

    assert jar["ft"] == "new", "свежее значение должно вытеснять старое"
    assert "dead" not in jar, "протухшая cookie осталась в jar"
    assert "alive" in jar and "scoped" in jar
    assert "alien" not in jar, "в jar попал чужой домен"
    assert len(result) == 3
    print("✓ протухшие, чужие и дублирующиеся cookies выбрасываются")


def test_jar_does_not_grow_without_limit():
    """Повторные слияния не должны множить записи."""
    records = [
        {"name": f"c{i}", "value": "v", "domain": ".avito.ru", "path": "/"}
        for i in range(50)
    ]
    merged = records
    for _ in range(10):
        merged = cookie_jar.merge(merged, records)
    assert len(merged) == 50, f"jar разросся до {len(merged)} записей"

    overflow = [
        {"name": f"x{i}", "value": "v", "domain": ".avito.ru", "path": "/"}
        for i in range(cookie_jar.MAX_RECORDS + 100)
    ]
    assert len(cookie_jar.normalize(overflow)) == cookie_jar.MAX_RECORDS
    print("✓ jar не разрастается при повторных слияниях")


def test_scope_survives_round_trip():
    records = cookie_jar.normalize([
        {"name": "scoped", "value": "v", "domain": "www.avito.ru", "path": "/profile",
         "secure": True, "httpOnly": True},
    ])
    assert records[0]["domain"] == "www.avito.ru"
    assert records[0]["path"] == "/profile"
    assert records[0]["secure"] is True
    print("✓ домен и путь cookies не теряются")


def test_full_profile_read_replaces_stale_session():
    """Слепок браузера — истина: мусор прошлых сессий не должен выживать."""
    import tempfile
    from webapp import cookies_tool

    original = cookies_tool.COOKIES_PATH
    with tempfile.TemporaryDirectory() as tmp:
        cookies_tool.COOKIES_PATH = Path(tmp) / "own_cookies.json"
        try:
            stale = [
                {"name": n, "value": "old", "domain": ".avito.ru", "path": "/"}
                for n in ("ft", "junk1", "junk2", "junk3")
            ]
            cookies_tool.save_cookies(cookie_jar.to_mapping(stale), cookie_records=stale)

            fresh = [
                {"name": "ft", "value": "new", "domain": ".avito.ru", "path": "/"},
                {"name": "real", "value": "v", "domain": ".avito.ru", "path": "/"},
            ]
            cookies_tool.merge_cookies(
                cookie_jar.to_mapping(fresh), cookie_records=fresh, replace=True
            )
            saved = cookies_tool.load_cookies()["cookies"]
            assert set(saved) == {"ft", "real"}, f"осталось лишнее: {set(saved)}"
            assert saved["ft"] == "new"

            # точечные Set-Cookie, наоборот, должны объединяться
            cookies_tool.merge_cookies({"extra": "e"})
            saved = cookies_tool.load_cookies()["cookies"]
            assert set(saved) == {"ft", "real", "extra"}
        finally:
            cookies_tool.COOKIES_PATH = original
    print("✓ полный слепок браузера вытесняет старую сессию, Set-Cookie — дополняет")


def test_ft_survives_when_snapshot_lacks_it():
    import tempfile
    from webapp import cookies_tool

    original = cookies_tool.COOKIES_PATH
    with tempfile.TemporaryDirectory() as tmp:
        cookies_tool.COOKIES_PATH = Path(tmp) / "own_cookies.json"
        try:
            cookies_tool.save_cookies({"ft": "keep-me", "other": "x"})
            cookies_tool.merge_cookies({"other": "y"}, replace=True)
            saved = cookies_tool.load_cookies()["cookies"]
            assert saved.get("ft") == "keep-me", "потеряли ключевую ft"
        finally:
            cookies_tool.COOKIES_PATH = original
    print("✓ ft не теряется, если её нет в свежем слепке")


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"\nВсе проверки пройдены ({len(tests)})")
