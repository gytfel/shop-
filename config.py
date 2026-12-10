import os

# Секреты в этот файл НЕ вписывайте: он лежит в GitHub, его видят все.
# Токен и остальные настройки хранятся на сервере в файле /etc/shopbot.env
# (или задаются переменными окружения BOT_TOKEN, ADMIN_ID, WEBAPP_URL).

# Токен от @BotFather
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# Ваш числовой ID (бот покажет его по команде /id). Сюда приходят заказы.
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

# https-ссылка на мини-апп (страница index.html)
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://example.com")
