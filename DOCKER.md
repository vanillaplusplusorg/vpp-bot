# Запуск бота в Docker (Linux)

Нужны Docker и плагин Compose (`docker compose version` должен работать).

## 1. Скопировать проект на сервер

```bash
git clone <адрес репозитория> vpp-bot
cd vpp-bot
```

`python-bot/config.yml` в git не хранится — положи его вручную (например, через `scp`)
или создай из примера:

```bash
cp python-bot/config.example.yml python-bot/config.yml
nano python-bot/config.yml
```

## 2. Настроить пути в `config.yml`

База и логи должны лежать в `/data` — это Docker-том, он переживает пересборку контейнера:

```yml
DATABASE:
  PATH: "/data/applications.db"   # бэкапы попадут в /data/backups

LOGGING:
  FILE: "/data/logs/bot.log"
```

Адрес моста Minecraft оставь локальным:

```yml
BRIDGE:
  BASE_URL: "http://127.0.0.1:8088"
```

Контейнер запускается в сети хоста (`network_mode: host`), поэтому `127.0.0.1` —
это сам сервер, где работает Paper. Плагин при этом может слушать только `127.0.0.1`,
наружу порт открывать не нужно.

## 3. Запустить

```bash
docker compose up -d --build
```

## Полезные команды

| Что | Команда |
| --- | --- |
| Логи в реальном времени | `docker compose logs -f` |
| Последние 200 строк | `docker compose logs --tail 200` |
| Перезапуск (после правки `config.yml`) | `docker compose restart` |
| Обновить код | `git pull && docker compose up -d --build` |
| Остановить | `docker compose down` |
| Файл логов | `docker compose exec bot tail -f /data/logs/bot.log` |

`docker compose down` не удаляет базу. Её удалит только `docker compose down -v` — так не делай.

## Если Minecraft-сервер тоже в Docker

Тогда `127.0.0.1` хоста до него не достаёт. Убери `network_mode: host`, подключи бота
к той же Docker-сети, что и сервер, в `BASE_URL` укажи имя контейнера сервера
(например, `http://mc:8088`), а в `plugins/VanillaPlusPlus/config.yml` поставь `host: "0.0.0.0"`.
Порт 8088 при этом наружу не публикуй.
