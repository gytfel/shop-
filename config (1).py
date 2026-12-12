import os

# Секреты в этот файл НЕ вписывайте: он лежит в GitHub, его видят все.
# Токены и настройки хранятся на сервере в файле /etc/shopbot.env
# (или задаются переменными окружения).

# Токен от @BotFather
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

# Ваш числовой ID (бот покажет его по команде /id). Сюда приходят заказы,
# и только вам доступны команды /add, /price, /delete.
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

# https-ссылка на мини-апп (страница index.html)
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://example.com")

# Для команд /add, /price, /delete: бот сам правит products.json в вашем репозитории.
# GITHUB_TOKEN: fine-grained токен с правом Contents: Read and write только на этот репозиторий.
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_REPO = os.getenv("GITHUB_REPO", "gytfel/shop-")
GITHUB_BRANCH = os.getenv("GITHUB_BRANCH", "main")
