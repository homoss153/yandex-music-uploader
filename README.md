# Яндекс.Музыка: заливка своих треков через API + Telegram-бот

Заливает аудиофайлы в «загруженные треки» аккаунта Яндекс.Музыки (та же функция, что
в десктопном клиенте/вебе) — в существующий приватный плейлист или в новый.
Умеет принимать файл, ссылку на трек/альбом Яндекс.Музыки, прямой URL на mp3 и
ссылки YouTube/SoundCloud/Rutube/VK (через yt-dlp).

Проверено на живом аккаунте: файл → `ugc-track-id` → трек в плейлисте, статус `playable`,
длительность определяется сервером, часть загрузок распознаётся как студийные треки.

## Как это работает (снято с живого клиента)

| Шаг | Запрос |
| --- | --- |
| 1. Проверка аккаунта | `GET https://api.music.yandex.ru/account/status` → `result.account.uid` |
| 2. Плейлист | `GET /users/{uid}/playlists/list`, `POST /users/{uid}/playlists/create?title=&visibility=private` |
| 3. Разрешение на загрузку | `POST /loader/upload-url?uid={uid}&playlist-id={uid}:{kind}&path={название трека}` |
| 4. Отдача файла | `POST <post-target>` — **multipart/form-data, поле `file`** → `201 {"result":"CREATED"}` |
| 5. Статус (необязательно) | `GET <poll-result>` (порт **8443**) |
| 6. Скачивание трека ЯМ | `GET /tracks/{id}/download-info` → XML → `https://{host}/get-mp3/{md5("XGRlBW9FXlekgbPrRHuSiA"+path[1:]+s)}/{ts}{path}` |

Ответ на шаге 3:

```json
{
  "poll-result": "https://music-loader-production-...:8443/request-status/...",
  "post-target": "https://music-loader-production-...:443/upload-target/...",
  "ugc-track-id": "bd08daa9-ebab-4f25-8b50-08ac05068ce8"
}
```

Тонкости, которые стоили времени:

* **Тело файла — только multipart с полем `file`.** Сырой `POST --data-binary`, PUT,
  octet-stream и chunked сервер отбивает: `400 Bad Request` (или рвёт соединение на ~80 КБ).
* `path` в `upload-url` = **имя трека как оно появится в аккаунте**; расширение не нужно
  (`path=MedKiddy - мориарти` работает), сервер сам нюхает содержимое.
* Трек привязывается к плейлисту в момент выдачи `upload-url` — polling нужен только ради
  статуса обработки, и его порт 8443 у части провайдеров закрыт (таймаут → не фатально).
* Трек появляется в плейлисте через несколько секунд → клиент дочитывает плейлист,
  чтобы подтянуть `title`/`durationMs`/`matchedTrack`.
* Эндпоинта удаления трека из плейлиста найти не удалось (`/delete-tracks`, `/change`
  с diff отвечают 404 / `Invalid JSON rules`). Удалять — в приложении, либо удалить плейлист
  целиком: `POST /users/{uid}/playlists/{kind}/delete`.

## Обложки

Обложка не загружается отдельным запросом — её **берут из метаданных самого файла** (ID3 `APIC`).
Сервер вырезает картинку при обработке и отдаёт её в треклисте как
`coverUri` = `avatars.yandex.net/get-music-content/<...>/%%` (подстановка размера: `600x600`).
Поле появляется примерно через 3–4 секунды после `201 CREATED`, поэтому клиент дочитывает
плейлист перед ответом — иначе кажется, что обложки нет.

Что делает пайплайн:

* локальный файл — уходит как есть, обложка в нём сохраняется;
* ссылка Яндекс.Музыки — каталожная обложка трека/альбома вшивается в mp3 перед загрузкой;
* YouTube/SoundCloud — yt-dlp скачивает превью и вшивает его (`EmbedThumbnail`);
* конвертация не-mp3 → mp3 — теги и `APIC` переносятся mutagen'ом (ffmpeg их теряет).

Если у файла обложки нет, её не будет и в аккаунте: отдельной ручки «загрузить обложку»
в API нет (`/loader/*` и `/ugc/tracks/{id}/*` её не имеют). Видимый ответ клиента содержит
`с обложкой` / `без обложки`.

## Какие ссылки понимает

* трек Яндекс.Музыки — `music.yandex.ru/track/<id>`;
* альбом — `music.yandex.ru/album/<id>`;
* прямой файл — URL на `.mp3 / .flac / .m4a / .wav`;
* YouTube / SoundCloud / VK / Rutube и прочее, что умеет yt-dlp. SoundCloud-наборы
  (`/sets/...`) качаются **по одному треку и сразу заливаются**, без ожидания всего набора
  (лимит 50 треков на ссылку). Метаданные пачки (длительность, обложка) дочитываются
  одним запросом плейлиста в конце.

Если плейлистов с одинаковым названием несколько, CLI просит указать `kind` числом —
раньше молча брало первый попавшийся.

## Установка

```bash
cd music_yandex
uv venv .venv
uv pip install -r requirements.txt
```

Нужен `ffmpeg` в PATH — для конвертации не-mp3 и для yt-dlp.

## Куки

Нужен **`Session_id`** (`httpOnly`, домен `.yandex.ru`). Как достать:

* расширение **Cookie-Editor** / **EditThisCookie** на `music.yandex.ru` → Export (JSON);
* или Chrome DevTools → Application → Cookies → `https://music.yandex.ru` → `Session_id`
  (значение вида `3:1795...|1581113899...`), можно прислать одну строку `Session_id=...`.

Список куки целиком (как в экспорте) лучше, чем одна строка, но одной строки достаточно.
Файл `cookies.json` и папка `data/` в `.gitignore` — не коммить.

## CLI

```bash
.venv/Scripts/python.exe cli.py me
.venv/Scripts/python.exe cli.py playlists
.venv/Scripts/python.exe cli.py new "Мои загрузки"
.venv/Scripts/python.exe cli.py upload track.mp3 --playlist "Мои загрузки" --create
.venv/Scripts/python.exe cli.py link https://music.yandex.ru/track/120805924 --playlist "Мои загрузки"
```

`--title` переименовывает трек, `--poll 30` включает ожидание статуса обработки,
`--cookies путь` — другой файл куки.

## Telegram-бот

1. Создать бота у [@BotFather](https://t.me/BotFather) → получить токен.
2. Записать токен в `.env` (файл в `.gitignore`) и запустить:

```bash
# .env
TELEGRAM_BOT_TOKEN=123456:AA...
ALLOWED_TELEGRAM_IDS=123456789   # пусто = бот открыт всем, но только со СВОИМИ куками
YTDLP_PROXY=                     # например socks5://127.0.0.1:1080 для YouTube

./start_bot.sh
```

Общие `cookies.json` бот использует **только** для id из `ALLOWED_TELEGRAM_IDS` — чтобы
посторонний не увидел чужую библиотеку.

Команды: `/cookies` (прислать куки) · `/me` · `/playlists` · `/use 1023` · `/new Название` ·
`/target` · `/delete N`. Дальше — просто кидать файлы/голосовые/ссылки.

Каждый телеграм-юзер хранит свои куки в `data/cookies_<tg_id>.json`, цель — в
`data/state_<tg_id>.json`. Если плейлист не выбран, бот льёт в приватный «Мои загрузки»
(создаёт при первом треке).

## Ограничения

* Telegram Bot API отдаёт файлы максимум **20 МБ** — большие треки кидать ссылкой.
* Порт **8443** (`poll-result`) закрыт у ряда провайдеров — опрос статуса тогда молча пропускается,
  на результат это не влияет.
* YouTube и SoundCloud из РФ не открываются (соединение рвётся) — для них нужен прокси:
  `export YTDLP_PROXY=socks5://127.0.0.1:1080`. Ссылки Яндекс.Музыки, прямые mp3 и VK/Rutube
  работают без прокси.
* Скачивание из Яндекс.Музыки требует активную подписку Плюс (иначе `download-info` пустой).

## Файлы

| Файл | Что |
| --- | --- |
| `ym_client.py` | клиент API: куки, плейлисты, загрузка, скачивание из ЯМ |
| `fetcher.py` | ссылка → файлы (ЯМ, прямой URL, yt-dlp), конвертация в mp3 |
| `cli.py` | ручные команды для проверки |
| `bot.py` | Telegram-бот |
| `cookies.json` | куки (`cli.py cookies <файл/строка>` перезапишет каноничным JSON) |
