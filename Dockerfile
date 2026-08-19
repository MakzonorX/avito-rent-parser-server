FROM python:3.12-slim

# Браузер в образе больше не нужен: парсер ходит к Avito обычными запросами,
# но с сессией и отпечатком браузера пользователя. Автоматизированный Chromium
# видно снаружи, и он же портил сохранённую сессию своими cookies.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir -r requirements.txt

COPY . /app

# Всё, что приложение записывает (config.toml, cookies, базы, логи), лежит в /app/data.
# Рабочая директория = /app/data, поэтому относительные пути пишутся именно туда.
ENV PYTHONPATH=/app \
    PYTHONUNBUFFERED=1
RUN mkdir -p /app/data
WORKDIR /app/data

EXPOSE 9999
CMD ["python", "/app/run_web.py", "--public"]
