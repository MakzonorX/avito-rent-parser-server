import json
import re
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from loguru import logger
from pydantic import ValidationError

from db_service import SQLiteDBHandler
from dto import Proxy, AvitoConfig
from filters.ads_filter import AdsFilter
from hide_private_data import log_config
from integrations.notifications.factory import build_notifier
from load_config import load_avito_config
from models import ItemsResponse, Item
from parser.cookies.factory import build_cookies_provider
from parser.export.factory import build_result_storage
from parser.http.client import HttpClient
from parser.http.policy import AvitoBlockedError
from parser.proxies.proxy_factory import build_proxy
from parser.url_converter import AvitoUrlConverter
from utils.parse_phone import ParsePhone
from version import VERSION

DEBUG_MODE = False

logger.add("logs/app.log", rotation="5 MB", retention="5 days", level="DEBUG")


class AvitoParse:
    def __init__(
            self,
            config: AvitoConfig,
            stop_event=None
    ):
        self.config = config
        self.proxy = build_proxy(self.config)
        self.cookies_provider = build_cookies_provider(config=config, proxy=self.proxy)
        self.db_handler = SQLiteDBHandler()
        self.notifier = build_notifier(config=config)
        self.result_storage = None
        self.url_converter = AvitoUrlConverter()
        self.stop_event = stop_event
        self.good_request_count = 0
        self.bad_request_count = 0
        self.http = HttpClient(
            proxy=self.proxy,
            cookies=self.cookies_provider,
            timeout=config.timeout,
            max_retries=self.config.max_count_of_retry,
            retry_delay=config.retry_delay,
            block_threshold=config.block_threshold,
            # человек кликает не по секундомеру: пауза короткая, но всегда разная
            request_interval=max(1.0, config.pause_between_links * 0.4),
            request_interval_max=max(2.0, float(config.pause_between_links or 5)),
            stop_event=stop_event,
        )
        self.ads_filter = AdsFilter(config=config, is_viewed_fn=self.is_viewed)
        log_config(config=self.config, version=VERSION)


    def get_proxy_obj(self) -> Proxy | None:
        if all([self.config.proxy_string, self.config.proxy_change_url]):
            return Proxy(
                proxy_string=self.config.proxy_string,
                change_ip_link=self.config.proxy_change_url
            )
        logger.info("Работаем без прокси")
        return None

    def fetch_data(self, url: str, referer: str = "") -> str | None:
        """Переход по ссылке — как клик в открытой вкладке."""
        if self.stop_event and self.stop_event.is_set():
            return None

        try:
            response = self.http.navigate(url, referer=referer)
            self.good_request_count += 1
            return response.text

        except AvitoBlockedError:
            self.bad_request_count += 1
            raise
        except Exception as err:
            self.bad_request_count += 1
            logger.warning(f"Ошибка при запросе {url}: {err}")
            return None

    @staticmethod
    def _api_url_for_page(api_url: str, page: int) -> str:
        parts = urlsplit(api_url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        page_key = next(
            (key for key, _ in query if key in {"p", "page"}),
            "p",
        )
        query = [(key, value) for key, value in query if key not in {"p", "page"}]
        query.append(("page", str(page)))
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
        )

    def fetch_api_data(self, api_url: str, page: int, referer: str = "") -> dict | None:
        """Фоновый запрос выдачи — тот самый, что делает сама страница поиска."""
        if self.stop_event and self.stop_event.is_set():
            return None

        page_url = self._api_url_for_page(api_url, page)
        try:
            response = self.http.xhr(page_url, referer=referer)
            self.good_request_count += 1
            return response.json()
        except AvitoBlockedError:
            self.bad_request_count += 1
            raise
        except Exception as err:
            self.bad_request_count += 1
            logger.warning(f"Ошибка при запросе API {page_url}: {err}")
            return None

    def fetch_catalog(self, source_url: str, api_url: str | None, page: int) -> dict:
        """Выдача одной страницы поиска.

        Первую страницу открываем переходом по ссылке — ровно как человек,
        который зашёл во вкладку. Если объявления есть прямо в HTML, никакого
        второго запроса не нужно. Дальше листаем так же, как это делает сама
        страница: фоновым запросом с Referer на открытую выдачу.
        """
        if page == 1:
            html = self.fetch_data(url=source_url)
            if html:
                catalog = self._extract_api_catalog(self.find_json_on_page(html))
                if catalog.get("items"):
                    logger.info("Объявления взяты прямо со страницы поиска")
                    return catalog
                logger.debug(
                    "В HTML выдачи объявлений не нашлось — догружаю их так же, "
                    "как это делает сама страница"
                )
            # вкладка открыта, дальше можно уходить фоновым запросом с неё
            if not self.http.read_page():
                return {}

        if not api_url:
            return {}

        payload = self.fetch_api_data(api_url=api_url, page=page, referer=source_url)
        return self._extract_api_catalog(payload or {})

    @staticmethod
    def _extract_api_catalog(payload: dict) -> dict:
        if not isinstance(payload, dict):
            return {}

        result = payload.get("result")
        candidates = [
            payload.get("catalog"),
            result.get("catalog") if isinstance(result, dict) else None,
            result,
            payload,
        ]
        return next(
            (
                candidate
                for candidate in candidates
                if isinstance(candidate, dict)
                and isinstance(candidate.get("items"), list)
            ),
            {},
        )
    def parse(self):
        if not self.config.one_file_for_link:
            self.result_storage = build_result_storage(config=self.config)

        api_urls = {}
        for source_url in self.config.urls:
            if self.stop_event and self.stop_event.is_set():
                return
            try:
                api_urls[source_url] = self.url_converter.convert(source_url)
            except Exception as err:
                # не фатально: первую страницу мы и так открываем как вкладку
                logger.warning(
                    f"Не удалось преобразовать ссылку Avito в API URL "
                    f"{source_url}: {err}. Возьму объявления со страницы поиска"
                )

        for link_index, source_url in enumerate(self.config.urls):
            api_url = api_urls.get(source_url)

            if self.config.one_file_for_link:
                self.result_storage = build_result_storage(
                    config=self.config,
                    link_index=link_index,
                )

            ads_in_link = []
            for page in range(1, self.config.count + 1):
                logger.info(f"page={page}")
                if self.stop_event and self.stop_event.is_set():
                    return

                catalog = self.fetch_catalog(
                    source_url=source_url, api_url=api_url, page=page
                )
                if not catalog:
                    logger.warning(f"Не удалось получить выдачу для {source_url}")
                    break

                try:
                    ads_models = ItemsResponse(**catalog)
                except ValidationError as err:
                    logger.error(
                        f"При валидации объявлений произошла ошибка: {err}"
                    )
                    continue

                ads = self._clean_null_ads(ads=ads_models.items)
                logger.info(f"Объявлений перед фильтрацией {len(ads)}")
                ads = self._add_seller_to_ads(ads=ads)
                ads = self._add_promotion_to_ads(ads=ads)

                if not ads:
                    logger.info(
                        "Объявления закончились, завершаю работу с данной ссылкой"
                    )
                    break

                filtered_ads = self.filter_ads(ads=ads)
                self.notifier.notify_many(ads=filtered_ads)
                filtered_ads = self.parse_views(ads=filtered_ads)
                filtered_ads = self.parse_phone(ads=filtered_ads)

                if filtered_ads:
                    self.__save_viewed(ads=filtered_ads)
                    ads_in_link.extend(filtered_ads)

                # пауза нужна только перед следующей страницей, а не после последней
                if page < self.config.count and not self.http.read_page():
                    return

            if ads_in_link:
                logger.info(f"Сохраняю {len(ads_in_link)} объявлений")
                self.result_storage.save(ads_in_link)
            else:
                logger.info("Сохранять нечего")

            # переход к следующему поиску — как открыть другую вкладку
            if link_index < len(self.config.urls) - 1 and not self.http.read_page():
                return

        logger.info(
            f"Хорошие запросы: {self.good_request_count}шт, "
            f"плохие: {self.bad_request_count}шт"
        )

        if self.config.one_time_start:
            self.notifier.notify(
                message="Парсинг Авито завершён. Все ссылки обработаны"
            )
            self.stop_event = True
    @staticmethod
    def _clean_null_ads(ads: list[Item]) -> list[Item]:
        # В выдаче со страницы, кроме объявлений, лежат баннеры и карусели —
        # у них нет ни id, ни цены. Дальше по цепочке цену читают без проверок.
        return [ad for ad in ads if ad.id and ad.priceDetailed]

    @staticmethod
    def find_json_on_page(html_code, data_type: str = "mime") -> dict:
        import html as html_lib
        html_code = BeautifulSoup(html_code, "html.parser")
        try:
            for _script in html_code.select('script'):

                script_type = _script.get('type')

                if data_type == 'mime':
                    for script in html_code.select('script'):
                        if script.get('type') == 'mime/invalid' and script.get('data-mfe-state') == 'true' and 'sandbox' not in script.text:
                            data = json.loads(html_lib.unescape(script.text))
                            if data.get('i18n', {}).get('hasMessages'):
                                return data.get('loaderData', {}).get("data", {})

        except Exception as err:
            logger.error(f"Ошибка при поиске информации на странице: {err}")
        logger.warning("not found json")
        return {}


    def filter_ads(self, ads: list[Item]) -> list[Item]:
        return self.ads_filter.apply(ads)

    def _wait(self, seconds: float) -> bool:
        """Interruptible pause. False means that the parser was stopped."""
        if seconds <= 0:
            return True
        if self.stop_event and hasattr(self.stop_event, "wait"):
            return not self.stop_event.wait(seconds)
        time.sleep(seconds)
        return True

    def _add_seller_to_ads(self, ads: list[Item]) -> list[Item]:
        for ad in ads:
            if seller_id := self._extract_seller_slug(data=ad):
                ad.sellerId = seller_id
        return ads

    @staticmethod
    def _add_promotion_to_ads(ads: list[Item]) -> list[Item]:
        for ad in ads:
            ad.isPromotion = any(
                v.get("title") == "Продвинуто"
                for step in (ad.iva or {}).get("DateInfoStep", [])
                for v in step.payload.get("vas", [])
            )
        return ads

    def parse_views(self, ads: list[Item]) -> list[Item]:
        if not self.config.parse_views:
            return ads

        logger.info("Начинаю парсинг просмотров")

        # объявления открываются из выдачи — она и остаётся Referer'ом
        search_page = self.http.current_page

        for ad in ads:
            try:
                html_code_full_page = self.fetch_data(
                    url=f"https://www.avito.ru{ad.urlPath}",
                    referer=search_page,
                )
                if not html_code_full_page:
                    continue
                ad.total_views, ad.today_views = self._extract_views(html=html_code_full_page)
                if not self.http.read_page():
                    break
            except AvitoBlockedError:
                raise
            except Exception as err:
                logger.warning(f"Ошибка при парсинге {ad.urlPath}: {err}")
                continue

        return ads

    def parse_phone(self, ads: list[Item]) -> list[Item]:
        if not self.config.parse_phone or self.config.parse_phone:
            # future feat, not ready yet
            return ads

        try:
            return ParsePhone(ads=ads, config=self.config).parse_phones()
        except Exception as err:
            logger.warning(f"Ошибка при парсинге телефонов: {err}")
            return ads

    @staticmethod
    def _extract_views(html: str) -> tuple:
        soup = BeautifulSoup(html, "html.parser")

        def extract_digits(element):
            return int(''.join(filter(str.isdigit, element.get_text()))) if element else None

        total = extract_digits(soup.select_one('[data-marker="item-view/total-views"]'))
        today = extract_digits(soup.select_one('[data-marker="item-view/today-views"]'))

        return total, today

    @staticmethod
    def _extract_seller_slug(data):
        match = re.search(r"/brands/([^/?#]+)", str(data))
        if match:
            return match.group(1)
        return None

    def is_viewed(self, ad: Item) -> bool:
        """Проверяет, смотрели мы это или нет"""
        return self.db_handler.record_exists(record_id=ad.id, price=ad.priceDetailed.value)

    @staticmethod
    def _is_recent(timestamp_ms: int, max_age_seconds: int) -> bool:
        now = datetime.utcnow()
        published_time = datetime.utcfromtimestamp(timestamp_ms / 1000)
        return (now - published_time) <= timedelta(seconds=max_age_seconds)

    def __save_viewed(self, ads: list[Item]) -> None:
        """Сохраняет просмотренные объявления"""
        try:
            self.db_handler.add_record_from_page(ads=ads)
        except Exception as err:
            logger.info(f"При сохранении в БД ошибка {err}")


if __name__ == "__main__":
    try:
        config = load_avito_config("config.toml")
    except Exception as err:
        logger.error(f"Ошибка загрузки конфига: {err}")
        exit(1)

    while True:
        try:
            parser = AvitoParse(config)
            parser.parse()
            if config.one_time_start:
                logger.info("Парсинг завершен т.к. включён one_time_start в настройках")
                break
            logger.info(f"Парсинг завершен. Пауза {config.pause_general} сек")
            time.sleep(config.pause_general)
        except AvitoBlockedError as err:
            cooldown = max(30, int(getattr(config, "block_cooldown", 90)))
            logger.error(f"{err}. Следующая попытка через {cooldown} сек.")
            time.sleep(cooldown)
        except Exception as err:
            logger.exception(err)
            logger.error(f"Произошла ошибка {err}. Будет повторный запуск через 30 сек.")
            time.sleep(30)
