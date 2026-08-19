"""
Веб-админка парсера Avito. Запуск: python run_web.py  → http://localhost:9999
"""
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from loguru import logger

from integrations.notifications.telegram_rent import RentTelegramNotifier
from integrations.notifications.utils import escape_markdown_v2
from parser.cookies import jar as cookie_jar
from webapp import (
    browser_cookies,
    cookies_tool,
    diagnostics,
    logbuf,
    session_link,
    settings,
    store,
)
from webapp.runner import runner

BASE_DIR = Path(__file__).parent

app = FastAPI(title="Avito Rent Parser", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")


@app.on_event("startup")
def on_startup() -> None:
    store.init()
    logbuf.install()
    logger.info("Веб-интерфейс запущен на http://localhost:9999")


@app.get("/")
def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")


# ---------------------------------------------------------------- статус

@app.get("/api/status")
def api_status():
    return {
        "runner": runner.status(),
        "stats": store.stats(),
        "cookies": cookies_tool.status(),
    }


@app.post("/api/start")
def api_start():
    started = runner.start()
    return {"ok": started, "message": "Парсер запущен" if started else "Парсер уже работает"}


@app.post("/api/stop")
def api_stop():
    stopped = runner.stop()
    return {"ok": stopped, "message": "Останавливаю..." if stopped else "Парсер не запущен"}


@app.post("/api/check-now")
def api_check_now():
    started = runner.run_once()
    return {
        "ok": started,
        "message": "Проверяю..." if started else "Парсер уже работает, разовая проверка не нужна",
    }


# ---------------------------------------------------------------- настройки

@app.get("/api/settings")
def api_get_settings():
    raw = settings.load_raw()
    return {
        "avito": raw["avito"],
        "rent": raw["rent"],
        "app": raw["app"],
        "presets": settings.PRESETS,
    }


@app.post("/api/settings")
async def api_save_settings(request: Request):
    payload = await request.json()
    try:
        settings.save(
            avito=payload.get("avito") or {},
            rent=payload.get("rent") or {},
            app=payload.get("app") or {},
        )
    except Exception as err:
        logger.error(f"Ошибка сохранения настроек: {err}")
        return JSONResponse({"ok": False, "message": str(err)}, status_code=400)
    return {"ok": True, "message": "Настройки сохранены"}


# ---------------------------------------------------------------- объявления

@app.get("/api/ads")
def api_ads(limit: int = 30, offset: int = 0, search: str = ""):
    return {"items": store.list_ads(limit=limit, offset=offset, search=search)}


@app.post("/api/ads/clear")
def api_ads_clear():
    store.clear()
    return {"ok": True, "message": "История очищена"}


# ---------------------------------------------------------------- логи

@app.get("/api/logs")
def api_logs(after: int = 0):
    return {"items": logbuf.tail(after=after), "last_seq": logbuf.last_seq()}


@app.post("/api/logs/clear")
def api_logs_clear():
    logbuf.clear()
    return {"ok": True}


# ---------------------------------------------------------------- telegram

@app.post("/api/telegram/test")
def api_telegram_test():
    avito_config, rent_config = settings.load()
    if not avito_config.tg_token or not avito_config.tg_chat_id:
        return JSONResponse(
            {"ok": False, "message": "Укажите токен бота и chat_id в настройках"},
            status_code=400,
        )

    text = escape_markdown_v2(
        "✅ Проверка связи. Парсер аренды квартир в Тюмени подключён к этому чату."
    )
    errors = []
    for chat_id in avito_config.tg_chat_id:
        notifier = RentTelegramNotifier(
            bot_token=avito_config.tg_token,
            chat_id=chat_id,
            rent_config=rent_config,
            proxy=avito_config.proxy_notifier or None,
        )
        try:
            notifier.notify(message=text)
        except Exception as err:
            errors.append(f"{chat_id}: {err}")

    if errors:
        return JSONResponse(
            {"ok": False, "message": "Не отправилось — " + "; ".join(errors)},
            status_code=400,
        )
    return {"ok": True, "message": f"Отправлено в {len(avito_config.tg_chat_id)} чат(ов)"}


# ---------------------------------------------------------------- cookies

@app.post("/api/cookies/import")
async def api_cookies_import(request: Request):
    payload = await request.json()
    try:
        count = cookies_tool.import_from_string(
            payload.get("cookies", ""), user_agent=payload.get("user_agent", "")
        )
    except ValueError as err:
        return JSONResponse({"ok": False, "message": str(err)}, status_code=400)
    _enable_own_cookies()
    return {"ok": True, "message": f"Импортировано {count} cookies"}


def _enable_own_cookies() -> None:
    """Импортировали cookies — значит их надо использовать."""
    raw = settings.load_raw()
    if not raw["avito"].get("use_own_cookies"):
        settings.save(avito={"use_own_cookies": True}, rent={})
        logger.info("Включено использование сохранённых cookies")


@app.get("/api/cookies/browsers")
def api_cookies_browsers():
    """Список профилей браузеров с числом найденных cookies Avito."""
    try:
        return {"ok": True, "profiles": browser_cookies.scan()}
    except Exception as err:
        logger.error(f"Не удалось просмотреть браузеры: {err}")
        return JSONResponse({"ok": False, "message": str(err), "profiles": []}, status_code=500)


@app.post("/api/cookies/from-browser")
async def api_cookies_from_browser(request: Request):
    """
    Забирает cookies Avito прямо из браузера пользователя.

    Вместе с cookies сохраняется User-Agent того же браузера: Avito сверяет одно
    с другим, и чужой User-Agent превращает живую сессию в 429/439.
    """
    payload = await request.json() if await request.body() else {}
    try:
        result = browser_cookies.import_from(payload.get("profile_key", ""))
    except Exception as err:
        return JSONResponse({"ok": False, "message": str(err)}, status_code=400)

    cookies = result["cookies"]
    # версия из самого профиля точнее, чем UA вкладки с админкой
    user_agent = result.get("user_agent") or payload.get("user_agent", "")
    count = cookies_tool.save_cookies(
        cookies,
        user_agent=user_agent,
        cookie_records=result.get("cookie_records") or [],
    )
    _enable_own_cookies()

    has_ft = "ft" in cookies
    message = (
        f"Взято {count} cookies из «{result['browser']} / {result['profile']}»"
        + (", ключевая ft на месте" if has_ft else ", но ключевой ft нет — открой avito.ru в браузере")
    )
    return {"ok": True, "message": message, "count": count, "has_ft": has_ft}


# ---------------------------------------------------------------- сессия Avito

def _admin_url(request: Request) -> str:
    """Адрес админки глазами браузера — именно его вшиваем в расширение."""
    return str(request.base_url).rstrip("/")


@app.get("/api/session/setup")
def api_session_setup(request: Request):
    """Всё, что нужно показать в интерфейсе для переноса сессии."""
    admin_url = _admin_url(request)
    token = session_link.get_token()
    saved = cookies_tool.load_cookies()
    records = cookie_jar.normalize(saved.get("cookie_records") or [])
    return {
        "admin_url": admin_url,
        "extension_url": f"{admin_url}/api/session/extension.zip",
        "bookmarklet": session_link.bookmarklet(admin_url, token),
        "session": session_link.describe(records) if records else None,
    }


@app.get("/api/session/extension.zip")
def api_session_extension(request: Request):
    """Расширение с уже вшитым адресом админки и токеном."""
    archive = session_link.build_extension_zip(
        _admin_url(request), session_link.get_token()
    )
    return Response(
        content=archive,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="avito-session-sync.zip"'},
    )


def _accept_session(records: list[dict], user_agent: str, source: str) -> dict:
    """Сохраняет принесённую сессию и рассказывает, что именно приняли."""
    records = cookie_jar.normalize(records)
    if not records:
        raise ValueError("В присланных данных нет cookies Avito")

    info = session_link.describe(records)
    cookies_tool.save_cookies(
        cookie_jar.to_mapping(records),
        user_agent=user_agent,
        cookie_records=records,
    )

    raw = settings.load_raw()
    if not raw["avito"].get("use_own_cookies"):
        settings.save(avito={"use_own_cookies": True}, rent={})

    runner.on_session_imported()
    logger.info(
        f"Принята сессия Avito ({source}): {info['count']} cookies, "
        f"{'с входом в аккаунт' if info['authenticated'] else 'без входа в аккаунт'}"
        + (f", ft ещё {info['ft_hours_left']} ч." if info["ft_hours_left"] else "")
    )
    return info


@app.post("/api/session/import")
async def api_session_import(request: Request):
    """Приём сессии: JSON от расширения либо форма от закладки."""
    content_type = request.headers.get("content-type", "")
    from_browser_form = "application/x-www-form-urlencoded" in content_type

    if from_browser_form:
        # Разбираем сами: ради одной формы тянуть python-multipart незачем
        body = (await request.body()).decode("utf-8", errors="replace")
        form = {
            key: values[0]
            for key, values in parse_qs(body, keep_blank_values=True).items()
        }
        payload = {
            "token": form.get("token", ""),
            "cookies": form.get("cookies", ""),
            "user_agent": form.get("user_agent", ""),
            "source": "закладка",
        }
    else:
        payload = await request.json()
        payload.setdefault("source", "расширение")

    if payload.get("token") != session_link.get_token():
        message = "Неверный токен — перекачай расширение или закладку из админки"
        if from_browser_form:
            return HTMLResponse(_session_page(False, message), status_code=403)
        return JSONResponse({"ok": False, "message": message}, status_code=403)

    raw_cookies = payload.get("cookies")
    records = (
        session_link.parse_cookie_string(raw_cookies)
        if isinstance(raw_cookies, str)
        else session_link.parse_extension_cookies(raw_cookies)
    )

    try:
        info = _accept_session(records, payload.get("user_agent", ""), payload["source"])
    except ValueError as err:
        if from_browser_form:
            return HTMLResponse(_session_page(False, str(err)), status_code=400)
        return JSONResponse({"ok": False, "message": str(err)}, status_code=400)

    message = f"Принято {info['count']} cookies"
    if info["ft_hours_left"] is not None:
        message += f", сессия живёт ещё {info['ft_hours_left']} ч."
    if from_browser_form:
        return HTMLResponse(_session_page(True, message, info))
    return {"ok": True, "message": message, "info": info}


def _session_page(ok: bool, message: str, info: dict | None = None) -> str:
    """Страница-ответ на нажатие закладки — её видит пользователь в новой вкладке."""
    note = ""
    if info and not info["authenticated"]:
        note = (
            "<p class=warn>Вход в аккаунт не перенесён: закладка не видит "
            "HttpOnly-cookies. Сессия проживёт около суток. Чтобы переносился "
            "и вход — поставь расширение из админки.</p>"
        )
    return f"""<!doctype html><html lang=ru><head><meta charset=utf-8>
<title>Сессия Avito</title><style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:520px;margin:80px auto;padding:0 20px;color:#1a1a1a}}
.icon{{font-size:44px}} h1{{font-size:21px;margin:14px 0 8px}}
.warn{{background:#fff4e5;border-radius:8px;padding:12px;font-size:14px}}
.hint{{color:#667;font-size:14px}}</style></head><body>
<div class=icon>{'✅' if ok else '⚠️'}</div>
<h1>{'Сессия принята' if ok else 'Не получилось'}</h1>
<p>{message}</p>{note}
<p class=hint>Вкладку можно закрыть — парсер подхватит сессию на следующей проверке.</p>
</body></html>"""


# ---------------------------------------------------------------- мастер настройки

@app.post("/api/check-avito")
async def api_check_avito(request: Request):
    """Проверяет, пускает ли Avito с текущего IP (или через указанный прокси)."""
    payload = await request.json() if await request.body() else {}
    proxy = payload.get("proxy_string")
    if proxy is None:
        avito_config, _ = settings.load()
        proxy = avito_config.proxy_string or ""
    return diagnostics.check_access(proxy_string=proxy)


@app.post("/api/onboarding/complete")
def api_onboarding_complete():
    settings.save(avito={}, rent={}, app={"onboarding_done": True})
    return {"ok": True}


@app.post("/api/onboarding/reset")
def api_onboarding_reset():
    settings.save(avito={}, rent={}, app={"onboarding_done": False})
    return {"ok": True}
