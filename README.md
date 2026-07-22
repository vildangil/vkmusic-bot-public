# VK Music to Telegram Bot

Синхронизирует сохранённые аудиозаписи ВКонтакте в Telegram канал.

## Требования

- Python 3.10+
- [yt-dlp](https://github.com/yt-dlp/yt-dlp)
- Telegram Bot Token (от @BotFather)
- VK аккаунт (cookies для входа)

## Установка зависимостей

```bash
pip install requests aiogram vk-api
```

yt-dlp устанавливается отдельно:

```bash
pip install yt-dlp
# или через пакетный менеджер:
# sudo apt install yt-dlp
```

## Настройка

### 1. Cookies VK

Экспортируйте cookies из браузера в формате JSON (расширение: "Get cookies.txt LOCALLY" — экспорт в JSON). Сохраните как `vk_cookies.json` в папке с ботом.

### 2. Конфиг

Отредактируйте `config.json`:

```json
{
    "token": "YOUR_BOT_TOKEN",
    "channel_id": -1001234567890,
    "interval_minutes": 30,
    "known_tracks": [],
    "channel_msg_ids": {}
}
```

- `token` — токен бота от @BotFather
- `channel_id` — ID канала (отрицательный, можно получить у @getidsbot)
- `interval_minutes` — как часто проверять новые треки

### 3. Прокси (опционально)

По умолчанию SOCKS5 на `127.0.0.1:1080`. Чтобы отключить, в `bot.py`:

```python
SOCKS5_PROXY = None
```

## Запуск

```bash
python3 bot.py
```

Через systemd (рекомендуется):

```bash
cp vkmusic-bot.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now vkmusic-bot
journalctl --user -u vkmusic-bot -f
```

## Как это работает

1. При первом запуске выкладывает **все** сохранённые треки из VK в канал (от старых к новым)
2. Каждые `interval_minutes` минут проверяет новые треки и отправляет их
3. Состояние сохраняется в `config.json` — при перезапуске бот не дублирует треки

## Структура

```
vkmusic-bot/
├── bot.py              # основной код
├── config.json         # настройки
├── vk_cookies.json     # cookies VK (создаётся пользователем)
├── vkmusic-bot.service # systemd юнит
└── README.md           # этот файл
```
