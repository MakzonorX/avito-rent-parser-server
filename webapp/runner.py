"""
Управление фоновым процессом парсера: старт, стоп, статус, разовая проверка.

Парсер ходит к Avito обычными HTTP-запросами, но с сессией и отпечатком того
браузера, в котором Avito у вас нормально открывается. Свой Chromium здесь не
запускается: автоматизированный браузер видно снаружи, и он же портил
сохранённую сессию, подмешивая в неё cookies со своим отпечатком.
"""
import sqlite3
import random
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger

from integrations.notifications.base import Notifier
from integrations.notifications.composite import CompositeNotifier, NullNotifier
from integrations.notifications.telegram_rent import RentTelegramNotifier
from integrations.notifications.utils import escape_markdown_v2
from models import Item
from parser.http.policy import AvitoBlockedError
from parser_cls import AvitoParse
from rent.filter import RentAdsFilter
from webapp import browser_cookies, cookies_tool, settings, store

# Пауза после защитного ответа. Не «пересидеть блокировку», а дать сессии
# обновиться: сразу ломиться обратно бессмысленно, но и полчаса ждать незачем.
DEFAULT_BLOCK_COOLDOWN = 90
MAX_BLOCK_COOLDOWN = 15 * 60

# Сколько парсер выкарабкивается сам, прежде чем звать человека в Telegram.
SESSION_ALERT_AFTER = 20 * 60


class StoreNotifier(Notifier):
    """Складывает найденные объявления в базу веб-интерфейса."""

    def __init__(self, on_new=None):
        self.on_new = on_new

    def notify(self, ad: Item = None, message: str = None):
        if ad is None:
            return
        store.save_ad(ad)
        if self.on_new:
            self.on_new(ad)


class ParserRunner:
    """Один фоновый поток, крутящий циклы парсинга."""

    def __init__(self):
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # Будит поток раньше срока: например, когда принесли свежую сессию
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self.state = "stopped"          # stopped | running | error
        self.started_at: datetime | None = None
        self.cycles = 0
        self.last_cycle_at: datetime | None = None
        self.next_cycle_at: datetime | None = None
        self.last_error: str | None = None
        self.found_in_session = 0
        self.good_requests = 0
        self.bad_requests = 0
        self.consecutive_blocks = 0
        self.session_refreshed_at: datetime | None = None
        # С какого момента сессия не работает и звали ли уже человека
        self.session_broken_since: float | None = None
        self._session_alert_sent = False

    # ---------- статус ----------

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def status(self) -> dict:
        return {
            "state": "running" if self.is_running else self.state,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "cycles": self.cycles,
            "last_cycle_at": self.last_cycle_at.isoformat() if self.last_cycle_at else None,
            "next_cycle_at": self.next_cycle_at.isoformat() if self.next_cycle_at else None,
            "last_error": self.last_error,
            "found_in_session": self.found_in_session,
            "good_requests": self.good_requests,
            "bad_requests": self.bad_requests,
            "consecutive_blocks": self.consecutive_blocks,
            "session_refreshed_at": (
                self.session_refreshed_at.isoformat() if self.session_refreshed_at else None
            ),
            "session_broken_minutes": (
                round((time.time() - self.session_broken_since) / 60)
                if self.session_broken_since else None
            ),
        }

    # ---------- сессия Avito ----------

    def on_session_imported(self) -> None:
        """Принесли свежую сессию — не ждём конца паузы, пробуем сразу."""
        self.session_refreshed_at = datetime.now(timezone.utc)
        self.session_broken_since = None
        self._session_alert_sent = False
        self.consecutive_blocks = 0
        self.last_error = None
        self._wake_event.set()

    def _alert_session_expired(self, avito_config) -> None:
        """Зовёт человека в Telegram: сам парсер выкарабкаться уже не смог."""
        if self._session_alert_sent:
            return
        minutes = round((time.time() - (self.session_broken_since or time.time())) / 60)
        if not avito_config.tg_token or not avito_config.tg_chat_id:
            logger.error(
                f"Сессия не работает уже {minutes} мин., а Telegram не настроен — "
                "предупредить некого"
            )
            self._session_alert_sent = True
            return

        text = escape_markdown_v2(
            f"🔑 Сессия Avito протухла — парсер стоит уже {minutes} мин. "
            "и сам восстановиться не смог.\n\n"
            "Что сделать: подключись к серверу по VPN, открой avito.ru, "
            "пройди проверку (капчу) и войди в аккаунт. Расширение перенесёт "
            "сессию само — или нажми в нём «Синхронизировать сейчас».\n\n"
            "Пока сессии нет, новые объявления не приходят."
        )
        for chat_id in avito_config.tg_chat_id:
            try:
                RentTelegramNotifier(
                    bot_token=avito_config.tg_token,
                    chat_id=chat_id,
                    proxy=avito_config.proxy_notifier or None,
                ).notify(message=text)
            except Exception as err:
                logger.warning(f"Не удалось предупредить {chat_id}: {err}")

        self._session_alert_sent = True
        logger.error(f"Отправлено предупреждение: сессия не работает {minutes} мин.")

    def _note_session_broken(self, avito_config) -> None:
        """Отмечает поломку и, если она затянулась, зовёт человека."""
        if self.session_broken_since is None:
            self.session_broken_since = time.time()
            return
        if time.time() - self.session_broken_since >= SESSION_ALERT_AFTER:
            self._alert_session_expired(avito_config)

    def _note_session_alive(self) -> None:
        if self.session_broken_since is not None:
            logger.info("Сессия снова работает")
        self.session_broken_since = None
        self._session_alert_sent = False

    def refresh_session_from_browser(self, quiet: bool = True) -> bool:
        """Подтягивает свежие cookies из обычного браузера пользователя.

        Это главный способ держать сессию живой: пока вы сами иногда заходите
        на Avito, в профиле браузера лежат актуальные cookies, и парсер живёт
        на них же. Сеть здесь не используется — только чтение файла профиля.
        """
        try:
            result = browser_cookies.import_from("")
        except Exception as err:
            if not quiet:
                logger.warning(f"Не удалось обновить сессию из браузера: {err}")
            else:
                logger.debug(f"Сессия из браузера недоступна: {err}")
            return False

        cookies = result.get("cookies") or {}
        if not cookies:
            return False

        try:
            cookies_tool.merge_cookies(
                cookies,
                user_agent=result.get("user_agent", ""),
                cookie_records=result.get("cookie_records") or [],
                replace=True,   # профиль браузера — источник истины
            )
        except Exception as err:
            logger.warning(f"Не удалось сохранить обновлённую сессию: {err}")
            return False

        self.session_refreshed_at = datetime.now(timezone.utc)
        logger.info(
            f"Сессия Avito обновлена из «{result.get('browser')} / "
            f"{result.get('profile')}»: {len(cookies)} cookies"
            f"{', ft на месте' if 'ft' in cookies else ', без ft'}"
        )
        return True

    # ---------- сборка парсера ----------

    @staticmethod
    def build_notifier(avito_config, rent_config, on_new=None) -> Notifier:
        notifiers: list[Notifier] = []
        if avito_config.tg_token and avito_config.tg_chat_id:
            for chat_id in avito_config.tg_chat_id:
                notifiers.append(
                    RentTelegramNotifier(
                        bot_token=avito_config.tg_token,
                        chat_id=chat_id,
                        rent_config=rent_config,
                        proxy=avito_config.proxy_notifier or None,
                        only_text=avito_config.tg_only_text,
                    )
                )
        else:
            logger.warning("Telegram не настроен — уведомления отправляться не будут")

        notifiers.append(StoreNotifier(on_new=on_new))
        return CompositeNotifier(notifiers) if notifiers else NullNotifier()

    def _build_parser(self, avito_config, rent_config, silent: bool = False) -> AvitoParse:
        parser = AvitoParse(config=avito_config, stop_event=self._stop_event)
        parser.ads_filter = RentAdsFilter(
            config=avito_config,
            rent_config=rent_config,
            is_viewed_fn=parser.is_viewed,
        )
        if silent:
            # тёплый старт: объявления попадают в базу, но в Telegram не уходят
            parser.notifier = CompositeNotifier([StoreNotifier(on_new=self._count_found)])
        else:
            parser.notifier = self.build_notifier(
                avito_config, rent_config, on_new=self._count_found
            )
        return parser

    @staticmethod
    def _is_first_run() -> bool:
        """True, если парсер ещё ни разу не видел объявлений (база пуста)."""
        try:
            with sqlite3.connect("database.db", timeout=10) as conn:
                cursor = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='viewed'"
                )
                if not cursor.fetchone():
                    return True
                return conn.execute("SELECT COUNT(*) FROM viewed").fetchone()[0] == 0
        except sqlite3.Error:
            return False

    @staticmethod
    def _check_cookies(avito_config) -> None:
        """Не даём парсеру упасть, если включены cookies, но файла нет."""
        if not avito_config.use_own_cookies:
            return
        if not Path("storage/own_cookies.json").exists():
            logger.warning(
                "Включена сохранённая сессия, но файла storage/own_cookies.json нет. "
                "Работаю без неё — забери сессию в разделе «Доступ к Avito»"
            )
            avito_config.use_own_cookies = False

    def _count_found(self, ad: Item) -> None:
        self.found_in_session += 1

    @staticmethod
    def _close_http(parser) -> None:
        client = getattr(parser, "http", None)
        if hasattr(client, "close"):
            try:
                client.close()
            except Exception as err:
                logger.debug(f"Ошибка при закрытии HTTP-клиента: {err}")

    # ---------- жизненный цикл ----------

    def start(self) -> bool:
        with self._lock:
            if self.is_running:
                return False
            self._stop_event.clear()
            self._wake_event.clear()
            self.state = "running"
            self.started_at = datetime.now(timezone.utc)
            self.last_error = None
            self.found_in_session = 0
            self.cycles = 0
            self.consecutive_blocks = 0
            self._thread = threading.Thread(target=self._loop, name="avito-parser", daemon=True)
            self._thread.start()
            logger.info("▶ Парсер запущен")
            return True

    def stop(self) -> bool:
        with self._lock:
            if not self.is_running:
                return False
            logger.info("⏹ Останавливаю парсер...")
            self._stop_event.set()
            self._wake_event.set()   # прерывает паузу между проверками
            self.state = "stopped"
            self.next_cycle_at = None
            return True

    def run_once(self) -> bool:
        """Разовая проверка (кнопка «Проверить сейчас»)."""
        with self._lock:
            if self.is_running:
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._single_cycle_thread, name="avito-parser-once", daemon=True
            )
            self._thread.start()
            return True

    def _single_cycle_thread(self) -> None:
        self.state = "running"
        try:
            self._run_cycle()
        finally:
            self.state = "stopped"
            self.next_cycle_at = None

    def _loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                cooldown = self._run_cycle()
                if self._stop_event.is_set():
                    break

                avito_config, _ = settings.load()
                base_pause = max(60, int(avito_config.pause_general or 300))
                # Проверки не ложатся ровно на секундную сетку: человек тоже не
                # обновляет вкладку по таймеру. Средняя частота остаётся вашей.
                pause = max(30, round(base_pause * random.uniform(0.85, 1.15)))
                if cooldown:
                    pause = max(cooldown, 30)
                self.next_cycle_at = datetime.fromtimestamp(
                    time.time() + pause,
                    tz=timezone.utc,
                )
                logger.info(f"Следующая проверка через {pause} сек.")
                # просыпаемся раньше, если принесли свежую сессию или нас останавливают
                if self._wake_event.wait(pause):
                    self._wake_event.clear()
                    if self._stop_event.is_set():
                        break
                    logger.info("Появилась свежая сессия — проверяю сразу")
        finally:
            self.state = "stopped"
            self.next_cycle_at = None
            logger.info("⏹ Парсер остановлен")

    def _run_cycle(self) -> int:
        """Один цикл. Возвращает паузу в секундах, если Avito попросил притормозить."""
        parser = None
        avito_config = None
        try:
            avito_config, rent_config = settings.load()
            if not avito_config.urls:
                logger.warning("Не задано ни одной ссылки для отслеживания")
                return 0

            # one_time_start ломает наш цикл — управление паузами на нашей стороне
            avito_config.one_time_start = False

            # Сессия должна быть свежей до того, как парсер соберёт клиента
            if rent_config.auto_refresh_cookies:
                self.refresh_session_from_browser()
            self._check_cookies(avito_config)

            silent = rent_config.first_run_silent and self._is_first_run()
            if silent:
                logger.info(
                    "Первый запуск: запоминаю текущие объявления без уведомлений. "
                    "В Telegram пойдут только те, что появятся дальше"
                )

            parser = self._build_parser(avito_config, rent_config, silent=silent)
            parser.parse()

            self.consecutive_blocks = 0
            self.last_error = None
            self.state = "running"
            self._note_session_alive()
            return 0

        except AvitoBlockedError as err:
            self.consecutive_blocks += 1
            base = max(30, int(getattr(avito_config, "block_cooldown", DEFAULT_BLOCK_COOLDOWN)))
            # Растёт только если блокировки идут подряд, и упирается в 15 минут.
            cooldown = min(MAX_BLOCK_COOLDOWN, base * min(self.consecutive_blocks, 4))
            if err.retry_after is not None:
                cooldown = max(cooldown, min(err.retry_after, MAX_BLOCK_COOLDOWN))
            cooldown = round(cooldown * random.uniform(1.0, 1.15))

            # Защитный ответ почти всегда означает, что сессия устарела —
            # пробуем сразу подобрать свежую из браузера, а не просто ждать.
            refreshed = self.refresh_session_from_browser(quiet=False)
            hint = (
                "сессия обновлена из браузера"
                if refreshed else
                "нужна свежая сессия — открой avito.ru через VPN сервера "
                "и синхронизируй расширением"
            )
            self.last_error = (
                f"Avito ответил защитой: {hint}. "
                f"Следующая попытка через {cooldown} сек."
            )
            logger.error(self.last_error)

            # Если не выкарабкались за отведённое время — зовём человека
            self._note_session_broken(avito_config)
            return cooldown

        except Exception as err:
            self.last_error = f"{type(err).__name__}: {err}"
            self.state = "error"
            logger.error(f"Ошибка в цикле парсинга: {err}")
            logger.debug(traceback.format_exc())
            return 0
        finally:
            if parser is not None:
                self.good_requests = parser.good_request_count
                self.bad_requests = parser.bad_request_count
                self.cycles += 1
                self.last_cycle_at = datetime.now(timezone.utc)
                self._close_http(parser)


runner = ParserRunner()
