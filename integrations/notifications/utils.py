import re

import requests
from loguru import logger

from models import Item

# Avito отдаёт картинки в WebP, а Telegram в sendPhoto его не принимает и
# отвечает 400. Тот же адрес с этим Accept возвращает нормальный JPEG.
JPEG_ACCEPT = "image/jpeg,image/png,*/*;q=0.5"
MAX_PHOTO_BYTES = 10 * 1024 * 1024   # ограничение Telegram на upload фото


def download_photo(url: str, timeout: int = 15) -> bytes | None:
    """Скачивает одну фотографию объявления в формате, понятном Telegram.

    Забираем сами, а не даём Telegram сходить по ссылке: по ссылке он получает
    WebP и отказывается его принимать.
    """
    if not url:
        return None
    try:
        # без прокси: прокси в настройках — зарубежный выход для Telegram,
        # а картинки лежат на CDN Avito и берутся напрямую
        response = requests.get(url, headers={"accept": JPEG_ACCEPT}, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as err:
        logger.warning(f"[notify] не удалось скачать фото: {err}")
        return None

    content = response.content
    if not content:
        return None
    if len(content) > MAX_PHOTO_BYTES:
        logger.warning(f"[notify] фото слишком большое ({len(content)} байт), шлю текстом")
        return None
    return content


def normalize_text(text: str) -> str:
    if not text:
        return ""
    return str(text).replace("\xa0", " ")


def escape_markdown_v2(text: str) -> str:
    text = normalize_text(text)
    return re.sub(r'([_\[\]()~`>#+\-=|{}.!])', r'\\\1', text)


def get_price(ad: Item) -> str:
    price = getattr(ad, "priceDetailed", None)

    if isinstance(price, dict):
        return normalize_text(price.get("value", ""))

    return normalize_text(
        getattr(price, "value", price)
    )


def get_first_image(ad: Item) -> str | None:
    if not getattr(ad, "images", None):
        return None

    def largest(img):
        return max(
            img.root.keys(),
            key=lambda k: int(k.split("x")[0]) * int(k.split("x")[1])
        )

    img = ad.images[0]
    return str(img.root[largest(img)])
