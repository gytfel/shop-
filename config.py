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

# ---- Оплата. Каждый способ включается, только если заданы его ключи. ----
# Platega: MerchantId и секретный ключ из личного кабинета Platega.
PLATEGA_MERCHANT_ID = os.getenv("PLATEGA_MERCHANT_ID", "")
PLATEGA_SECRET = os.getenv("PLATEGA_SECRET", "")
# Какие способы Platega показывать, формат «код:название» через запятую.
# Коды: 2 СБП, 11 банковские карты, 12 международные карты, 13 криптовалюта, 14 SberPay.
# Доступность зависит от подключения вашего магазина в Platega.
PLATEGA_METHODS = os.getenv("PLATEGA_METHODS", "2:СБП,11:Карта")

# CryptoBot (Crypto Pay): токен приложения из @CryptoBot -> Crypto Pay -> Create App.
CRYPTOPAY_TOKEN = os.getenv("CRYPTOPAY_TOKEN", "")
# Для тестов в @CryptoTestnetBot укажите https://testnet-pay.crypt.bot/api
CRYPTOPAY_API = os.getenv("CRYPTOPAY_API", "https://pay.crypt.bot/api")

# Папка, где бот хранит заказы (вне репозитория), нужна для отслеживания оплат.
DATA_DIR = os.getenv("DATA_DIR", "/var/lib/shopbot")

# Локальный порт API для мини-аппа (наружу его открывает Caddy по HTTPS, см. инструкцию).
API_PORT = int(os.getenv("API_PORT", "8080"))

# Секрет для мгновенного подтверждения оплаты (вебхуки Platega и CryptoBot).
# Любая длинная случайная строка из букв и цифр, например: openssl rand -hex 24
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

# Telegram Stars: включены по умолчанию как один из способов оплаты при оформлении заказа.
# Чтобы отключить Stars, задайте STARS_ON=0 (или командой /starsrate off в боте).
STARS_ON = os.getenv("STARS_ON", "1").lower() not in ("0", "false", "no", "off")
# Сколько рублей в 1 Star при автоматическом пересчёте суммы заказа (можно менять командой /starsrate).
STARS_RUB_RATE = float(os.getenv("STARS_RUB_RATE", "2.0"))

# Порог предупреждения админу о малом остатке ключей/аккаунтов (0 = отключить; можно менять через /lowstock).
LOW_STOCK_THRESHOLD = max(0, int(os.getenv("LOW_STOCK_THRESHOLD", "3")))

# Через сколько минут напоминать покупателю о неоплаченном заказе (0 = отключить; можно менять через /remind).
REMIND_AFTER_MIN = max(0, int(os.getenv("REMIND_AFTER_MIN", "12")))

# Максимум одновременно активных неоплаченных заказов на одного покупателя (защита от блокировки склада).
MAX_PENDING_PER_USER = max(1, int(os.getenv("MAX_PENDING_PER_USER", "3")))

