"""
Запуск веб-админки парсера аренды: python run_web.py
Интерфейс: http://localhost:9999

    --public        слушать все интерфейсы (при доступе через ssh-туннель не нужно)
    --port 9998     другой порт
"""
import sys

import uvicorn
from loguru import logger

HOST = "127.0.0.1"
PORT = 9999


def _port_from_argv(default: int) -> int:
    if "--port" not in sys.argv:
        return default
    index = sys.argv.index("--port") + 1
    if index >= len(sys.argv):
        return default
    try:
        return int(sys.argv[index])
    except ValueError:
        logger.warning(f"Не понял --port {sys.argv[index]!r}, беру {default}")
        return default


if __name__ == "__main__":
    host = HOST
    # --public открывает доступ из сети (для сервера)
    if "--public" in sys.argv:
        host = "0.0.0.0"
    port = _port_from_argv(PORT)

    logger.info(f"Открой в браузере: http://localhost:{port}")
    uvicorn.run("webapp.main:app", host=host, port=port, log_level="warning")
