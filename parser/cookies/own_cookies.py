"""Сессия Avito, взятая из обычного браузера пользователя.

Хранится ровно то, что есть в браузере: cookies со своей областью действия и
User-Agent, которым они были выданы. Одно без другого не работает — Avito
сверяет cookies с отпечатком клиента, и чужой User-Agent превращает валидную
сессию в 429/439.
"""
import json
import time
from pathlib import Path

from loguru import logger

from parser.cookies import jar as cookie_jar
from parser.cookies.base import CookiesProvider
from parser.http import fingerprint as fingerprint_module

# Сессия меняется постоянно, но писать файл на каждый запрос незачем.
SAVE_INTERVAL = 30.0


class OwnCookiesProvider(CookiesProvider):
    def __init__(
            self,
            storage_path: str | Path = "storage/own_cookies.json",
            save_on_update: bool = True,
            save_on_exit: bool = True,
    ):
        self.storage_path = Path(storage_path)
        self.save_on_update = save_on_update

        self.records: list[dict] = []
        self.user_agent: str | None = None
        self.fingerprint: dict | None = None

        self._dirty = False
        self._last_saved_at = 0.0

        self._load_from_disk()

        if save_on_exit:
            import atexit
            atexit.register(self._save_on_exit)

    # ---------- чтение ----------

    def get(self) -> dict:
        jar = cookie_jar.to_mapping(self.records)
        if jar:
            return jar
        raise Exception("Нет собственных cookies")

    def get_records(self) -> list[dict]:
        """Cookies вместе с доменом и путём — как их держит браузер."""
        return self.records

    def get_user_agent(self) -> str | None:
        return self.user_agent

    def get_fingerprint(self) -> dict | None:
        if self.fingerprint:
            return self.fingerprint
        return fingerprint_module.build(self.user_agent or "").as_dict()

    @property
    def has_ft(self) -> bool:
        return "ft" in cookie_jar.to_mapping(self.records)

    # ---------- обновление ----------

    def update(self, response):
        """Set-Cookie из ответа. Область действия доберём из самой сессии."""
        if not response:
            return
        try:
            fresh = dict(response.cookies)
        except (TypeError, ValueError):
            return
        if fresh:
            self._merge(cookie_jar.from_mapping(fresh))

    def absorb_session(self, session) -> None:
        """Забирает состояние jar из сессии — с доменами и сроками жизни."""
        harvested = cookie_jar.harvest(session)
        if harvested:
            self._merge(harvested)

    def _merge(self, records: list[dict]) -> None:
        before = cookie_jar.to_mapping(self.records)
        merged = cookie_jar.merge(self.records, records)
        after = cookie_jar.to_mapping(merged)

        changed = [name for name, value in after.items() if before.get(name) != value]
        self.records = merged
        if not changed:
            return

        self._dirty = True
        logger.debug(f"Обновлены cookies: {', '.join(changed[:8])}")
        if self.save_on_update and time.time() - self._last_saved_at >= SAVE_INTERVAL:
            self._save_to_disk()

    def handle_block(self):
        """Решение о паузе принимает вызывающий код, здесь только отметка."""
        logger.warning("Avito ответил защитой на сохранённую сессию")

    # ---------- диск ----------

    def _load_from_disk(self):
        if not self.storage_path.exists():
            logger.info("Нет сохранённой сессии Avito")
            return

        try:
            data = json.loads(self.storage_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            logger.warning(f"Не удалось прочитать сохранённую сессию: {err}")
            return

        records = data.get("cookie_records") or []
        if not records:
            # старый формат — только плоский словарь
            records = cookie_jar.from_mapping(data.get("cookies") or {})
        self.records = cookie_jar.normalize(records)
        self.user_agent = data.get("user_agent")
        self.fingerprint = data.get("fingerprint")

        if self.records:
            source = "с отпечатком браузера" if self.user_agent else "без отпечатка"
            logger.info(
                f"📂 Загружена сессия Avito: {len(self.records)} cookies, {source}"
                f"{', ft на месте' if self.has_ft else ', без ft'}"
            )
        else:
            logger.warning("Файл сессии есть, но живых cookies в нём нет")

    def _save_to_disk(self):
        if not self.records:
            return

        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            jar = cookie_jar.to_mapping(self.records)
            payload = {
                "cookies": jar,
                "cookie_records": self.records,
                "user_agent": self.user_agent,
                "fingerprint": self.fingerprint,
                "saved_at": time.time(),
                "cookie_count": len(jar),
            }

            temp_path = self.storage_path.with_suffix(".tmp")
            temp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp_path.replace(self.storage_path)
            self.storage_path.chmod(0o600)

            self._dirty = False
            self._last_saved_at = time.time()
            logger.debug(f"💾 Сессия сохранена ({len(jar)} cookies)")

        except OSError as err:
            logger.warning(f"Не удалось сохранить сессию: {err}")

    def _save_on_exit(self):
        if self._dirty:
            self._save_to_disk()

    def force_save(self):
        self._save_to_disk()

    def clear(self):
        logger.warning("🧹 Очищаю сохранённую сессию Avito")
        self.records = []
        if self.storage_path.exists():
            self.storage_path.unlink()
