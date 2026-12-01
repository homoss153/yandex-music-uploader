"""Telegram-бот: заливает треки в Яндекс.Музыку аккаунта, чьи куки ему прислали.

Запуск:
    set TELEGRAM_BOT_TOKEN=123:ABC        (Windows, bash: export ...)
    .venv/Scripts/python.exe bot.py

Логика:
    /cookies  -> прислать JSON куки (или файл .json, или строку Session_id)
    /playlists /use <N> /new <название>  -> выбрать, куда лить
    файл/аудио/голосовое  -> залить как есть
    ссылка (трек/альбом Яндекс.Музыки, прямой mp3, YouTube/SoundCloud) -> скачать и залить
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Optional

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from fetcher import AUDIO_SUFFIXES, human_size, iter_sources
from ym_client import YandexMusicClient, YandexMusicError, normalize_cookies

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
COOKIES_FILE = HERE / "cookies.json"          # общие куки (кто запустил бота)
STATE_FILE = HERE / "state.json"

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("ymbot")

HELP = (
    "<b>Загрузка треков в Яндекс.Музыку</b>\n\n"
    "1. Пришли свои куки: /cookies и дальше JSON-экспорт или строка <code>Session_id=...</code>.\n"
    "2. Выбери плейлист: /playlists, затем /use 1023. Или создай новый: /new Мои загрузки.\n"
    "3. Кидай файлы (mp3/m4a/flac/wav), голосовые или ссылки — трек появится в плейлисте.\n\n"
    "<b>Ссылки, которые понимаю:</b>\n"
    "• трек Яндекс.Музыки — <code>music.yandex.ru/track/123</code>\n"
    "• альбом — <code>music.yandex.ru/album/123</code>\n"
    "• прямой файл — любой URL на .mp3/.flac/.m4a\n"
    "• YouTube / SoundCloud / VK / прочее — качает yt-dlp\n"
    "• набор SoundCloud (<code>/sets/...</code>) — качает и заливает по одному треку\n\n"
    "<b>Команды:</b>\n"
    "/me — чей аккаунт привязан\n"
    "/playlists — список плейлистов\n"
    "/use N — куда заливать\n"
    "/new Название — создать приватный плейлист и выбрать его\n"
    "/target — текущий плейлист\n"
    "/delete N — удалить свой плейлист (осторожно)"
)


# --------------------------------------------------------------------------- state


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def cookie_path(tg_id: int) -> Path:
    return DATA / f"cookies_{tg_id}.json"


def state_path(tg_id: int) -> Path:
    return DATA / f"state_{tg_id}.json"


def _listed_ids() -> set[str]:
    raw = os.getenv("ALLOWED_TELEGRAM_IDS", "").strip()
    return {x.strip() for x in raw.split(",") if x.strip()}


def allowed(user_id: int) -> bool:
    """Пустой список = бот открыт (каждый со своими куками)."""
    ids = _listed_ids()
    return True if not ids else str(user_id) in ids


def may_use_shared_cookies(user_id: int) -> bool:
    """Общие куки владельца отдаём только явно перечисленным id."""
    return str(user_id) in _listed_ids()


# --------------------------------------------------------------------------- clients


def get_client(tg_id: int) -> YandexMusicClient:
    """Клиент для телеграм-юзера: его куки, иначе общие (только для ALLOWED_TELEGRAM_IDS)."""
    path = cookie_path(tg_id)
    if not path.exists():
        if COOKIES_FILE.exists() and may_use_shared_cookies(tg_id):
            path = COOKIES_FILE
    if not path.exists():
        raise YandexMusicError("куки не заданы — пришли /cookies и JSON-экспорт куки")
    client = YandexMusicClient.from_cookie_file(path)
    client.whoami()
    return client


def get_state(tg_id: int) -> dict:
    return load_json(state_path(tg_id), {})


def set_state(tg_id: int, **kwargs) -> dict:
    state = get_state(tg_id)
    state.update(kwargs)
    save_json(state_path(tg_id), state)
    return state


def resolve_target(client: YandexMusicClient, tg_id: int) -> dict:
    """Плейлист, куда льём: из state, иначе «Мои загрузки» (создаём при необходимости)."""
    state = get_state(tg_id)
    kind = state.get("target_kind")
    if kind:
        try:
            return client.playlist(kind)
        except YandexMusicError:
            pass
    pl = client.ensure_playlist("Мои загрузки", visibility="private")
    set_state(tg_id, target_kind=pl["kind"])
    return pl


# --------------------------------------------------------------------------- ui helpers


async def reply(update: Update, text: str) -> None:
    await update.effective_message.reply_text(text, parse_mode="HTML", disable_web_page_preview=True)


def _dur(res) -> str:
    """Длительность, состояние обработки и наличие обложки."""
    parts = [res.duration_text]
    if res.status_text != "готов":
        parts.append(res.status_text)
    parts.append(res.cover_text)
    return ", ".join(parts)


class Progress:
    """Одно редактируемое сообщение вместо потока статусов."""

    def __init__(self, update: Update, text: str, min_interval: float = 3.0):
        self.update = update
        self.message = None
        self.text = text
        self.min_interval = min_interval
        self.last = 0.0

    async def start(self) -> None:
        self.message = await self.update.effective_message.reply_text(self.text)

    async def set(self, text: str, force: bool = False) -> None:
        self.text = text
        now = time.monotonic()
        if not force and now - self.last < self.min_interval:
            return
        self.last = now
        if not self.message:
            self.message = await self.update.effective_message.reply_text(text)
            return
        try:
            await self.message.edit_text(text, disable_web_page_preview=True)
        except TelegramError:
            pass


# --------------------------------------------------------------------------- commands


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.info(
        "start: tg_id=%s @%s name=%s",
        update.effective_user.id,
        update.effective_user.username,
        update.effective_user.first_name,
    )
    if not allowed(update.effective_user.id):
        await reply(update, "Бот приватный.")
        return
    await reply(update, HELP)


async def cmd_cookies(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    if not allowed(tg_id):
        return
    ctx.user_data["await_cookies"] = True
    await reply(
        update,
        "Пришли куки Яндекс.Музыки одним из способов:\n\n"
        "• JSON-экспорт из Cookie-Editor / расширения браузера (текстом или файлом .json)\n"
        "• строку вида <code>Session_id=3:1795...&amp;...; sessionid2=...</code>\n"
        "• только значение Session_id\n\n"
        "Нужен именно <b>Session_id</b> — остальные куки необязательны.\n"
        "Сообщение с куками удалю после сохранения.",
    )


async def save_cookies(update: Update, raw: str) -> None:
    tg_id = update.effective_user.id
    items = normalize_cookies(raw)
    client = YandexMusicClient(items)
    acc = client.whoami()
    save_json(cookie_path(tg_id), items)
    set_state(tg_id, target_kind=None, ym_uid=acc.get("uid"), ym_login=acc.get("login"))
    await reply(update, f"Куки сохранены. Аккаунт: <b>{acc.get('login')}</b> (uid {acc.get('uid')})")


async def cmd_me(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update.effective_user.id):
        return
    try:
        client = await asyncio.to_thread(get_client, update.effective_user.id)
    except YandexMusicError as exc:
        await reply(update, f"Нет доступа к аккаунту: {exc}\nПришли /cookies")
        return
    acc = client._account or {}
    await reply(
        update,
        f"Аккаунт: <b>{acc.get('login')}</b>\nuid: <code>{client.uid}</code>\n"
        f"имя: {acc.get('fullName') or acc.get('displayName') or '—'}",
    )


async def cmd_playlists(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    if not allowed(tg_id):
        return
    try:
        client = await asyncio.to_thread(get_client, tg_id)
        playlists = await asyncio.to_thread(client.playlists)
    except YandexMusicError as exc:
        await reply(update, f"Ошибка: {exc}")
        return
    state = get_state(tg_id)
    current = state.get("target_kind")
    lines = ["<b>Плейлисты</b> (✓ — куда льём):"]
    for i, pl in enumerate(playlists, 1):
        mark = "✓ " if str(pl["kind"]) == str(current) else ""
        vis = "публ." if pl.get("visibility") == "public" else "приватн."
        lines.append(f"{mark}<code>{i:>2}</code>. {pl.get('title')} — {vis}, {pl.get('trackCount') or 0} тр.")
    lines.append("\nВыбрать: <code>/use N</code> или <code>/use kind</code>")
    await reply(update, "\n".join(lines))


async def cmd_use(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    if not allowed(tg_id):
        return
    if not ctx.args:
        await reply(update, "Использование: /use 3 (номер из /playlists) или /use 1023")
        return
    spec = ctx.args[0].strip()
    try:
        client = await asyncio.to_thread(get_client, tg_id)
        playlists = await asyncio.to_thread(client.playlists)
        if spec.isdigit() and int(spec) <= len(playlists):
            chosen = playlists[int(spec) - 1]
        else:
            chosen = next((p for p in playlists if str(p["kind"]) == spec), None)
            if not chosen:
                same_title = [p for p in playlists
                              if str(p.get("title", "")).strip().casefold() == spec.casefold()]
                if len(same_title) > 1:
                    kinds = ", ".join(f"«{p['title']}» = {p['kind']}" for p in same_title)
                    await reply(update, f"Таких плейлистов несколько: {kinds} — выбери через /use <номер>")
                    return
                chosen = same_title[0] if same_title else None
        if not chosen:
            await reply(update, "Не нашёл такой плейлист. Глянь /playlists")
            return
    except YandexMusicError as exc:
        await reply(update, f"Ошибка: {exc}")
        return
    set_state(tg_id, target_kind=chosen["kind"])
    await reply(update, f"Заливаем в «{chosen['title']}» (<code>{client.uid}:{chosen['kind']}</code>)")


async def cmd_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    if not allowed(tg_id):
        return
    title = " ".join(ctx.args).strip()
    if not title:
        await reply(update, "Использование: /new Мои загрузки")
        return
    try:
        client = await asyncio.to_thread(get_client, tg_id)
        pl = await asyncio.to_thread(client.create_playlist, title, "private")
    except YandexMusicError as exc:
        await reply(update, f"Ошибка: {exc}")
        return
    set_state(tg_id, target_kind=pl["kind"])
    await reply(update, f"Создал приватный плейлист «{pl['title']}» (<code>{client.uid}:{pl['kind']}</code>)")


async def cmd_delete(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    if not allowed(tg_id):
        return
    if not ctx.args or not ctx.args[0].isdigit():
        await reply(update, "Использование: /delete 1025 — удаляет плейлист целиком")
        return
    try:
        client = await asyncio.to_thread(get_client, tg_id)
        playlists = await asyncio.to_thread(client.playlists)
        idx = int(ctx.args[0])
        if idx > len(playlists):
            await reply(update, "Нет такого номера")
            return
        pl = playlists[idx - 1]
        await asyncio.to_thread(client.delete_playlist, pl["kind"])
    except YandexMusicError as exc:
        await reply(update, f"Ошибка: {exc}")
        return
    await reply(update, f"Плейлист «{pl['title']}» удалён")


async def cmd_target(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    try:
        client = await asyncio.to_thread(get_client, tg_id)
        pl = await asyncio.to_thread(resolve_target, client, tg_id)
    except YandexMusicError as exc:
        await reply(update, f"Ошибка: {exc}")
        return
    await reply(update, f"Текущий плейлист: «{pl['title']}» (<code>{client.uid}:{pl['kind']}</code>)")


# --------------------------------------------------------------------------- uploads


def upload_local(client, tg_id, files: list[tuple[Path, Optional[str]]]) -> list[str]:
    pl = resolve_target(client, tg_id)
    log_lines = []
    for path, title in files:
        try:
            res = client.upload_track(path, pl["kind"], title=title)
            log_lines.append(f"✅ «{res.title}» — {_dur(res)}")
            log.info("uploaded %s -> %s", res.title, res.track_id)
        except YandexMusicError as exc:
            log_lines.append(f"❌ {path.name}: {exc}")
    return log_lines


async def cmd_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    if not allowed(tg_id):
        return
    text = (update.effective_message.text or "").strip()

    if ctx.user_data.pop("await_cookies", False):
        try:
            await save_cookies(update, text)
        except Exception as exc:
            await reply(update, f"Не принял куки: {exc}")
            ctx.user_data["await_cookies"] = True
            return
        try:
            await update.effective_message.delete()
        except TelegramError:
            pass
        return

    links = [w.strip() for w in text.replace("\n", " ").split() if w.startswith(("http://", "https://"))]
    if not links:
        await reply(update, "Не понял. Пришли файл, ссылку на трек или /help")
        return
    await process_links(update, ctx, links)


async def process_links(update: Update, ctx: ContextTypes.DEFAULT_TYPE, links: list[str]) -> None:
    tg_id = update.effective_user.id
    prog = Progress(update, f"Разбираю ссылок: {len(links)}…")
    await prog.start()
    try:
        client = await asyncio.to_thread(get_client, tg_id)
        pl = await asyncio.to_thread(resolve_target, client, tg_id)
    except YandexMusicError as exc:
        await prog.set(f"Ошибка: {exc}", force=True)
        return

    report: list[str] = []
    for url in links:
        await prog.set(f"Ссылка: {url}", force=True)
        with tempfile.TemporaryDirectory(prefix="ymbot_") as tmp:
            await _run_link(prog, client, url, Path(tmp), pl, report)

    try:
        fresh = await asyncio.to_thread(client.playlist, pl["kind"])
        count = fresh.get("trackCount") or 0
    except YandexMusicError:
        count = pl.get("trackCount") or 0
    text = (
        "<b>Готово</b>\n"
        + "\n".join(report)
        + f"\n\nПлейлист: «{pl['title']}» — {count} тр."
    )
    if prog.message:
        try:
            await prog.message.edit_text(text, disable_web_page_preview=True)
        except TelegramError:
            await reply(update, text)
    else:
        await reply(update, text)


async def _run_link(prog: "Progress", client, url: str, workdir: Path, pl: dict, report: list[str]) -> None:
    """Качает треки по ссылке по одному и сразу заливает — наборы не ждут целиком."""
    state = {"text": f"Скачиваю: {url}", "done": False}

    def status(text: str) -> None:
        state["text"] = text

    def work() -> None:
        uploaded: list = []
        try:
            for src in iter_sources(client, url, workdir):
                size = human_size(src.path.stat().st_size if src.path.exists() else 0)
                status(f"Заливаю: {src.title} ({size})")
                try:
                    uploaded.append(client.upload_track(src.path, pl["kind"], title=src.title, verify=False))
                    status(f"✅ {src.title}")
                except YandexMusicError as exc:
                    report.append(f"❌ {src.title}: {exc}")
                    status(f"❌ {src.title}")
            if uploaded:
                status("Дочитываю метаданные…")
                client.refresh_results(uploaded, pl["kind"])
                report.extend(f"✅ «{res.title}» — {_dur(res)}" for res in uploaded)
            elif not report:
                report.append(f"❌ {url}: ничего не залилось")
        except Exception as exc:  # сеть, yt-dlp, разбор ссылки
            report.append(f"❌ {url}: {exc}")
        finally:
            state["done"] = True

    task = asyncio.to_thread(work)
    while not state["done"]:
        await prog.set(state["text"])
        await asyncio.sleep(2)
    await prog.set(state["text"], force=True)
    await task


async def cmd_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    tg_id = update.effective_user.id
    if not allowed(tg_id):
        return
    msg = update.effective_message
    doc = msg.document or msg.audio or msg.voice
    if not doc:
        return

    name = getattr(doc, "file_name", None) or f"voice_{msg.message_id}.oga"
    suffix = Path(name).suffix.lower()
    if suffix == ".json":
        raw = await (await doc.get_file()).download_as_bytearray()
        try:
            await save_cookies(update, bytes(raw).decode("utf-8"))
        except Exception as exc:
            await reply(update, f"Не принял куки: {exc}")
        return
    if suffix not in AUDIO_SUFFIXES:
        await reply(update, f"Не аудио: {name}. Поддерживаю {', '.join(sorted(AUDIO_SUFFIXES))}")
        return
    if doc.file_size and doc.file_size > 20 * 1024 * 1024:
        await reply(update, "Файл больше 20 МБ — Bot API такие не отдаёт. Скинь ссылкой.")
        return

    title = None
    if msg.audio:
        perf = msg.audio.performer or ""
        ttl = msg.audio.title or ""
        if ttl:
            title = f"{perf} - {ttl}" if perf else ttl
    await msg.chat.send_action(ChatAction.UPLOAD_DOCUMENT)

    prog = Progress(update, f"Качаю из Telegram: {name}")
    await prog.start()
    try:
        client = await asyncio.to_thread(get_client, tg_id)
        pl = await asyncio.to_thread(resolve_target, client, tg_id)
    except YandexMusicError as exc:
        await prog.set(f"Ошибка: {exc}", force=True)
        return

    with tempfile.TemporaryDirectory(prefix="ymbot_") as tmp:
        local = Path(tmp) / Path(name).name
        await (await doc.get_file()).download_to_drive(custom_path=str(local))
        await prog.set(f"Заливаю в «{pl['title']}»: {human_size(local.stat().st_size)}", force=True)
        try:
            res = await asyncio.to_thread(
                client.upload_track, local, pl["kind"], title=title or Path(name).stem
            )
            text = f"✅ «{res.title}» — {_dur(res)}\nПлейлист: «{pl['title']}»"
        except YandexMusicError as exc:
            text = f"❌ {name}: {exc}"
    if prog.message:
        try:
            await prog.message.edit_text(text)
        except TelegramError:
            await reply(update, text)
    else:
        await reply(update, text)


# --------------------------------------------------------------------------- main


def load_dotenv(path: Path = HERE / ".env") -> None:
    """Читает .env без внешних зависимостей (уже заданные переменные не трогает)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("ошибка при обработке апдейта", exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(f"⚠️ Ошибка: {ctx.error}")
        except TelegramError:
            pass


def main() -> None:
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit(
            "Нет TELEGRAM_BOT_TOKEN. Создай бота у @BotFather и запусти:\n"
            "  export TELEGRAM_BOT_TOKEN=123456:AA...\n"
            "  .venv/Scripts/python.exe bot.py"
        )

    app = Application.builder().token(token).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("cookies", cmd_cookies))
    app.add_handler(CommandHandler("me", cmd_me))
    app.add_handler(CommandHandler("playlists", cmd_playlists))
    app.add_handler(CommandHandler("use", cmd_use))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("target", cmd_target))
    app.add_handler(MessageHandler(filters.Document.ALL | filters.AUDIO | filters.VOICE, cmd_file))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, cmd_text))
    app.add_error_handler(on_error)

    log.info("бот запущен, куки: %s", cookie_path(0).parent)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
