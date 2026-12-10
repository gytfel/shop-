# Telegram-магазин с мини-аппом

Каталог по категориям, корзина, форма заказа. Заказ приходит вам в Telegram, покупатель получает подтверждение. Онлайн-оплаты нет.

## Как всё устроено

Весь проект лежит в одном **публичном** репозитории на GitHub:
- GitHub Pages показывает `index.html` и `products.json` как мини-апп;
- сервер (VPS) скачивает репозиторий командой `git clone` и запускает `bot.py`.

Товары лежат в одном файле, `products.json`. Вы правите его на GitHub, и он обновляется и в мини-аппе, и у бота.

**Токен в репозиторий не кладите.** Он хранится только на сервере, в `/etc/shopbot.env`. Если токен всё же попал на GitHub, откройте @BotFather, отправьте `/revoke` и получите новый.

## Установка

**1. Бот.** @BotFather → `/newbot`, скопируйте токен.

**2. Репозиторий.** На GitHub создайте публичный репозиторий `shop`, загрузите в него все файлы из архива (Add file → Upload files). Затем Settings → Pages → Deploy from a branch → main → Save. Ссылка мини-аппа: `https://ВАШ-ЛОГИН.github.io/shop/`.

**3. Сервер** (Ubuntu 24.04, не в России). Подключитесь по `ssh root@IP_СЕРВЕРА` и выполните:

```
apt update && apt install -y git python3-venv
git clone https://github.com/ВАШ-ЛОГИН/shop.git /opt/shop
cd /opt/shop
python3 -m venv venv
venv/bin/pip install -r requirements.txt
```

**4. Секреты.** `nano /etc/shopbot.env` и впишите (без кавычек и пробелов вокруг `=`):

```
BOT_TOKEN=токен_от_BotFather
ADMIN_ID=0
WEBAPP_URL=https://ВАШ-ЛОГИН.github.io/shop/
```

Затем `chmod 600 /etc/shopbot.env`.

**5. Служба.**

```
useradd --system --home /opt/shop --shell /usr/sbin/nologin shopbot
nano /etc/systemd/system/shopbot.service
```

В файл вставьте:

```
[Unit]
Description=Telegram shop bot
After=network-online.target
Wants=network-online.target

[Service]
User=shopbot
WorkingDirectory=/opt/shop
EnvironmentFile=/etc/shopbot.env
ExecStart=/opt/shop/venv/bin/python bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Запуск:

```
systemctl daemon-reload
systemctl enable --now shopbot
systemctl status shopbot
```

**6. Заказы.** Напишите боту `/id`, впишите число в `ADMIN_ID` в `/etc/shopbot.env` и выполните `systemctl restart shopbot`. Потом `/start` и тестовый заказ.

## Как менять товары

1. На GitHub откройте `products.json` → значок карандаша → правки → Commit changes. Фото: Add file → Upload files.
2. На сервере: `cd /opt/shop && git pull`. Перезапускать бота не нужно.

Мини-апп обновится через 1-10 минут.

## Если изменили код бота

```
cd /opt/shop && git pull && systemctl restart shopbot
```

## Если что-то не так

- Логи: `journalctl -u shopbot -n 50 --no-pager`
- `Repository not found` при `git clone`: репозиторий приватный или опечатка в логине.
- `TelegramConflictError`: этот же токен использует другой запущенный бот.
