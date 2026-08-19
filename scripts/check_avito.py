"""
Проверяет, пускает ли Avito именно так, как ходит парсер.

    .venv/bin/python scripts/check_avito.py [прокси]

Порядок проверки повторяет боевой путь: внешний IP → голый запрос без сессии →
сессия из браузера → переход на страницу поиска → фоновый запрос выдачи.
Делается не больше четырёх запросов к Avito, с паузами между ними.
"""
import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

logger.remove()
logger.add(sys.stderr, level="WARNING", format="<dim>{message}</dim>")

SEARCH_URL = (
    "https://www.avito.ru/tyumen/kvartiry/sdam/na_dlitelnyy_srok-"
    "ASgBAgICAkSSA8gQ8AeQUg?cd=1&s=104"
)
API_URL = (
    "https://www.avito.ru/web/1/js/items?categoryId=24&localPriority=0"
    "&locationId=659020&params%5B201%5D=1060&params%5B504%5D=5256"
    "&presentationType=serp&sort=date&page=1"
)

OK, FAIL, WARN = "\033[92m✓\033[0m", "\033[91m✗\033[0m", "\033[93m!\033[0m"


def head(text):
    print(f"\n\033[1m{text}\033[0m")


def items_count(payload: dict) -> int:
    for candidate in (payload.get("catalog"), payload.get("result"), payload):
        if isinstance(candidate, dict) and isinstance(candidate.get("items"), list):
            return len(candidate["items"])
    return 0


def page_title(html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    return match.group(1).strip()[:90] if match else "—"


def main():
    parser = argparse.ArgumentParser(
        description="Проверка доступа к Avito тем же путём, каким ходит парсер",
    )
    parser.add_argument("proxy", nargs="?", default="", help="прокси, если нужен")
    parser.add_argument(
        "--saved", action="store_true",
        help="взять сохранённую сессию как есть, не перечитывая браузер "
             "(так проверяют, переживёт ли сессия переезд на другой IP)",
    )
    args = parser.parse_args()

    proxy = args.proxy
    if proxy:
        print(f"Через прокси: {proxy}")

    # ── 1. Кто мы снаружи ────────────────────────────────────────────────────
    head("1. Внешний IP")
    from webapp.diagnostics import external_ip

    info = external_ip(proxy)
    country = (info.get("country") or "?").upper()
    print(f"   {info.get('ip')} · {info.get('city')}, {country} · {info.get('org')}")
    if country != "RU":
        print(f"   {WARN} IP не российский — Avito почти наверняка откажет. Отключи VPN.")

    # ── 2. Голый запрос без сессии ───────────────────────────────────────────
    head("2. Запрос без сессии (так ходить нельзя)")
    from curl_cffi import requests as cffi
    from proxy_utils import proxy_url

    proxies = {"http": proxy_url(proxy), "https": proxy_url(proxy)} if proxy else None
    plain_ok = False
    try:
        response = cffi.get(API_URL, proxies=proxies, timeout=25, impersonate="chrome136")
        print(f"   код {response.status_code}")
        plain_ok = response.status_code == 200
        print(f"   {OK if plain_ok else FAIL} "
              + (f"объявлений: {items_count(response.json())}" if plain_ok
                 else "ожидаемо: у запроса нет ни сессии, ни истории переходов"))
    except Exception as err:
        print(f"   {FAIL} {type(err).__name__}: {err}")

    # ── 3. Сессия из браузера ────────────────────────────────────────────────
    head("3. Сессия из вашего браузера")
    from webapp import browser_cookies, cookies_tool
    from parser.cookies import jar as cookie_jar
    from parser.http import fingerprint as fingerprint_module

    records, user_agent = [], ""
    if args.saved:
        # режим сервера: браузера нет, работаем ровно тем, что лежит на диске
        saved = cookies_tool.load_cookies()
        records = cookie_jar.normalize(saved.get("cookie_records") or [])
        user_agent = saved.get("user_agent") or ""
        age = (time.time() - float(saved.get("saved_at") or 0)) / 3600
        print(f"   сохранённая сессия как есть: {len(records)} cookies, "
              f"обновлена {age:.1f} ч. назад")
        ft = next((r for r in records if r["name"] == "ft"), None)
        if ft and ft.get("expires"):
            left = (float(ft["expires"]) - time.time()) / 3600
            print(f"   ft истекает через {left:.1f} ч.")
        elif not ft:
            print(f"   {WARN} ключевой cookie ft нет")
    else:
        try:
            result = browser_cookies.import_from("")
            records = cookie_jar.normalize(result.get("cookie_records") or [])
            user_agent = result.get("user_agent") or ""
            jar = cookie_jar.to_mapping(records)
            print(f"   {OK} «{result['browser']} / {result['profile']}»: "
                  f"{len(jar)} cookies, ft: {'да' if 'ft' in jar else 'нет'}")
            cookies_tool.merge_cookies(
                jar, user_agent=user_agent, cookie_records=records, replace=True
            )
        except Exception as err:
            print(f"   {WARN} профиль браузера недоступен ({err})")
            saved = cookies_tool.load_cookies()
            records = cookie_jar.normalize(saved.get("cookie_records") or [])
            user_agent = saved.get("user_agent") or ""
            if records:
                print(f"   беру сохранённую сессию: {len(records)} cookies")

    if not records:
        print(f"   {FAIL} сессии нет — открой avito.ru в браузере и повтори")
        return

    fingerprint = fingerprint_module.build(user_agent)
    print(f"   отпечаток: {fingerprint.impersonate} · {fingerprint.platform} · "
          f"Chrome {fingerprint.major}")

    session = cffi.Session(impersonate=fingerprint.impersonate)
    session.headers.update({
        "user-agent": fingerprint.user_agent,
        "accept-language": fingerprint.accept_language,
        **fingerprint.client_hints,
    })
    cookie_jar.apply_to_session(session, records)
    if proxies:
        session.proxies = proxies

    # ── 4. Переход на страницу поиска ────────────────────────────────────────
    head("4. Переход на страницу поиска (как открытая вкладка)")
    from parser.http.policy import looks_like_block_page
    from parser_cls import AvitoParse

    page_ok = embedded_ok = False
    try:
        response = session.get(
            SEARCH_URL, headers=fingerprint.navigation_headers(), timeout=30
        )
        blocked = looks_like_block_page(
            response.status_code, response.text, response.headers.get("content-type", "")
        )
        print(f"   код {response.status_code} · {page_title(response.text)!r}")
        page_ok = response.status_code == 200 and not blocked
        if page_ok:
            catalog = AvitoParse._extract_api_catalog(
                AvitoParse.find_json_on_page(response.text)
            )
            embedded_ok = bool(catalog.get("items"))
            print(f"   {OK} страница открылась"
                  + (f", объявлений прямо в HTML: {len(catalog['items'])}"
                     if embedded_ok else ", но объявлений в HTML нет"))
        else:
            print(f"   {FAIL} Avito показал защиту")
    except Exception as err:
        print(f"   {FAIL} {type(err).__name__}: {err}")

    # ── 5. Фоновый запрос выдачи ─────────────────────────────────────────────
    head("5. Фоновый запрос выдачи (Referer = открытая страница)")
    xhr_ok = False
    if page_ok:
        time.sleep(5)
        try:
            response = session.get(
                API_URL, headers=fingerprint.xhr_headers(SEARCH_URL), timeout=30
            )
            print(f"   код {response.status_code}")
            xhr_ok = response.status_code == 200
            if xhr_ok:
                print(f"   {OK} объявлений: {items_count(response.json())}")
            else:
                print(f"   {FAIL} {response.text[:120]}")
        except Exception as err:
            print(f"   {FAIL} {type(err).__name__}: {err}")
    else:
        print("   пропускаю — страница поиска не открылась")

    # ── Итог ─────────────────────────────────────────────────────────────────
    head("Итог")
    print(f"   без сессии                {OK if plain_ok else FAIL}")
    print(f"   страница поиска           {OK if page_ok else FAIL}")
    print(f"   объявления прямо в HTML   {OK if embedded_ok else FAIL}")
    print(f"   фоновый запрос выдачи     {OK if xhr_ok else FAIL}")
    print()
    if embedded_ok or xhr_ok:
        print(f"   {OK} Парсер работать будет — сессия и отпечаток приняты.")
    elif page_ok:
        print(f"   {WARN} Страница открывается, но выдачу получить не вышло.")
        print("     Проверь ссылку в настройках и загляни в data/storage/avito_api_urls.json.")
    else:
        print(f"   {FAIL} Avito не пускает. Открой avito.ru в своём браузере,")
        print("     пройди проверку и запусти этот скрипт снова.")
    print()


if __name__ == "__main__":
    main()
