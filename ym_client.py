"""Клиент приватного API Яндекс.Музыки: загрузка своих треков в плейлист аккаунта.

Схема загрузки (снята с живого клиента):

    POST /loader/upload-url?uid=&playlist-id=uid:kind&path=имя.mp3
        -> {"poll-result": ..., "post-target": ..., "ugc-track-id": ...}
    POST <post-target>  multipart/form-data, поле "file"
        -> 201 {"result": "CREATED"}

Трек привязывается к плейлисту в момент выдачи upload-url, polling нужен только
ради статуса обработки (порт 8443 у провайдеров часто закрыт — опрос best-effort).

Скачивание треков Яндекс.Музыки (для «пришли ссылку — добавь трек»):

    GET /tracks/{id}/download-info   -> список вариантов (mp3 320/192, flac)
    GET <downloadInfoUrl>            -> XML с host/path/ts/s
    URL = https://{host}/get-mp3/{md5("XGRlBW9FXlekgbPrRHuSiA"+path[1:]+s)}/{ts}{path}
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlparse

import requests

API_BASE = "https://api.music.yandex.ru"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SIGN_SALT = "XGRlBW9FXlekgbPrRHuSiA"

MIME_BY_EXT = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/opus",
    ".webm": "audio/webm",
    ".wma": "audio/x-ms-wma",
}


class YandexMusicError(RuntimeError):
    """Ошибка API или загрузки."""

    def __init__(self, message: str, status: Optional[int] = None, payload: Any = None):
        super().__init__(message)
        self.status = status
        self.payload = payload


# --------------------------------------------------------------------------- cookies


def normalize_cookies(raw: Any) -> list[dict]:
    """Приводит любой формат экспорта cookie к списку {name, value, domain, path}.

    Понимает:
      * список объектов из Cookie-Editor / расширений Chrome (как есть);
      * {"name": "value", ...};
      * {"cookies": [...]};
      * строку "a=b; c=d";
      * строку JSON (любой из вариантов выше);
      * голое значение Session_id ("3:1795...|1581113899...").
    """
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise YandexMusicError("пустой экспорт cookie")
        if text[0] in "[{":
            return normalize_cookies(json.loads(text))
        if "=" in text and (";" in text or text.lower().startswith(("session_id=", "sessionid="))):
            pairs = []
            for chunk in text.replace("\n", ";").split(";"):
                chunk = chunk.strip()
                if not chunk or "=" not in chunk:
                    continue
                name, _, value = chunk.partition("=")
                pairs.append({"name": name.strip(), "value": value.strip()})
            return _fill_defaults(pairs)
        return [{"name": "Session_id", "value": text, "domain": ".yandex.ru", "path": "/"}]

    if isinstance(raw, dict):
        if "cookies" in raw and isinstance(raw["cookies"], (list, dict)):
            return normalize_cookies(raw["cookies"])
        if "name" in raw and "value" in raw:
            return _fill_defaults([raw])
        pairs = [
            {"name": str(k), "value": str(v)}
            for k, v in raw.items()
            if v is not None and not isinstance(v, (dict, list))
        ]
        return _fill_defaults(pairs)

    if isinstance(raw, list):
        if not raw:
            raise YandexMusicError("пустой список cookie")
        items = []
        for c in raw:
            if not isinstance(c, dict) or "name" not in c or "value" not in c:
                raise YandexMusicError(f"непонятный элемент cookie: {c!r}")
            items.append(
                {
                    "name": str(c["name"]),
                    "value": str(c["value"]),
                    "domain": c.get("domain") or ".yandex.ru",
                    "path": c.get("path") or "/",
                }
            )
        return items

    raise YandexMusicError(f"неподдерживаемый формат cookie: {type(raw).__name__}")


def _fill_defaults(items: Iterable[dict]) -> list[dict]:
    out = []
    for c in items:
        out.append(
            {
                "name": str(c["name"]),
                "value": str(c["value"]),
                "domain": c.get("domain") or ".yandex.ru",
                "path": c.get("path") or "/",
            }
        )
    return out


# --------------------------------------------------------------------------- models


@dataclass
class UploadResult:
    track_id: str
    playlist_id: str
    filename: str
    bytes_sent: int
    title: Optional[str] = None
    duration_ms: Optional[int] = None
    matched: bool = False
    cover_uri: Optional[str] = None
    state: Optional[str] = None
    server_status: Optional[str] = None

    @property
    def duration_text(self) -> str:
        if not self.duration_ms:
            return "—"
        total = round(self.duration_ms / 1000)
        return f"{total // 60}:{total % 60:02d}"

    @property
    def has_cover(self) -> bool:
        return bool(self.cover_uri)

    @property
    def cover_text(self) -> str:
        return "с обложкой" if self.has_cover else "без обложки"

    @property
    def status_text(self) -> str:
        if self.state and self.state != "playable":
            return self.state
        return "готов"


@dataclass
class TrackRef:
    """Трек, который надо скачать и залить (из ссылки)."""

    track_id: str
    title: str
    artists: list[str] = field(default_factory=list)
    cover_uri: Optional[str] = None

    @property
    def display_name(self) -> str:
        if self.artists:
            return f"{', '.join(self.artists)} - {self.title}"
        return self.title

    @property
    def cover_url(self) -> Optional[str]:
        if not self.cover_uri:
            return None
        return f"https://{self.cover_uri.lstrip('https://')}"


# --------------------------------------------------------------------------- client


class YandexMusicClient:
    def __init__(
        self,
        cookies: Any,
        *,
        user_agent: str = DEFAULT_UA,
        timeout: int = 30,
        session: Optional[requests.Session] = None,
    ):
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": user_agent, "Accept": "application/json"})
        self.user_agent = user_agent
        self.timeout = timeout
        self._account: Optional[dict] = None
        self._apply_cookies(cookies)

    # --- cookies ---------------------------------------------------------
    @classmethod
    def from_cookie_file(cls, path: str | os.PathLike, **kwargs) -> "YandexMusicClient":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")), **kwargs)

    def _apply_cookies(self, raw: Any) -> None:
        items = normalize_cookies(raw)
        names = {c["name"] for c in items}
        if not ({"Session_id", "session_id", "sessionid"} & names):
            raise YandexMusicError(
                "в cookie нет Session_id — без него аккаунт не авторизуется"
            )
        for c in items:
            self.session.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])

    # --- low level -------------------------------------------------------
    def _url(self, endpoint: str) -> str:
        return endpoint if endpoint.startswith("http") else API_BASE + endpoint

    def _request(self, method: str, endpoint: str, **kwargs) -> requests.Response:
        url = self._url(endpoint)
        kwargs.setdefault("timeout", self.timeout)
        resp = self.session.request(method, url, **kwargs)
        if resp.status_code >= 400:
            raise YandexMusicError(
                f"{method} {urlparse(url).path} -> HTTP {resp.status_code}: {resp.text[:300]}",
                status=resp.status_code,
                payload=_maybe_json(resp),
            )
        return resp

    def _get_json(self, endpoint: str, **params) -> Any:
        return self._request("GET", endpoint, params=params or None).json()

    def _post_form(self, endpoint: str, **params) -> Any:
        return self._request("POST", endpoint, params=params or None).json()

    # --- account ---------------------------------------------------------
    def whoami(self) -> dict:
        data = self._get_json("/account/status")
        account = (data.get("result") or {}).get("account") or {}
        if not account.get("uid"):
            raise YandexMusicError("аккаунт не авторизован (cookie протухли?)", payload=data)
        self._account = account
        return account

    @property
    def uid(self) -> int:
        if not self._account:
            self.whoami()
        return int(self._account["uid"])

    @property
    def login(self) -> str:
        if not self._account:
            self.whoami()
        return self._account.get("login") or str(self.uid)

    # --- playlists -------------------------------------------------------
    def playlists(self) -> list[dict]:
        data = self._get_json(f"/users/{self.uid}/playlists/list")
        return data.get("result") or []

    def playlist(self, kind: str | int) -> dict:
        data = self._get_json(f"/users/{self.uid}/playlists/{kind}")
        return data["result"]

    def find_playlist(self, title: str) -> Optional[dict]:
        wanted = title.strip().casefold()
        for p in self.playlists():
            if str(p.get("title", "")).strip().casefold() == wanted:
                return p
        return None

    def create_playlist(self, title: str, visibility: str = "private") -> dict:
        data = self._post_form(
            f"/users/{self.uid}/playlists/create", title=title, visibility=visibility
        )
        return data["result"]

    def delete_playlist(self, kind: str | int) -> None:
        self._post_form(f"/users/{self.uid}/playlists/{kind}/delete")

    def ensure_playlist(self, title: str, visibility: str = "private") -> dict:
        """Возвращает плейлист с таким названием, создавая его при отсутствии."""
        found = self.find_playlist(title)
        return found if found else self.create_playlist(title, visibility)

    # --- upload ----------------------------------------------------------
    def upload_track(
        self,
        file_path: str | os.PathLike,
        playlist_kind: str | int,
        *,
        title: Optional[str] = None,
        poll_timeout: float = 0.0,
        verify: bool = True,
    ) -> UploadResult:
        """Заливает локальный аудиофайл в плейлист uid:kind.

        title — имя, под которым трек появится в аккаунте (по умолчанию имя файла).
        poll_timeout — сколько секунд опрашивать статус обработки (0 = не опрашивать).
        verify — перечитать плейлист и достать из него title/duration.
        """
        path = Path(file_path)
        if not path.is_file():
            raise YandexMusicError(f"файл не найден: {path}")
        size = path.stat().st_size
        if size == 0:
            raise YandexMusicError(f"файл пустой: {path}")

        display_name = (title or path.name).strip() or path.name
        ext = path.suffix.lower()
        mime = MIME_BY_EXT.get(ext, "application/octet-stream")
        playlist_id = f"{self.uid}:{playlist_kind}"

        info = self._post_form(
            "/loader/upload-url",
            uid=self.uid,
            **{"playlist-id": playlist_id, "path": display_name},
        )
        post_target = info.get("post-target")
        ugc_id = info.get("ugc-track-id")
        if not post_target or not ugc_id:
            raise YandexMusicError(f"неожиданный ответ upload-url: {info}", payload=info)

        data = path.read_bytes()
        resp = None
        for attempt in (1, 2):
            try:
                resp = self.session.post(
                    post_target,
                    files={"file": (display_name, data, mime)},
                    headers={"User-Agent": self.user_agent},
                    timeout=max(self.timeout, 600),
                )
                break
            except requests.RequestException as exc:
                # слот одноразовый: на повтор берём свежий upload-url
                if attempt == 2:
                    raise YandexMusicError(f"не удалось отправить файл: {exc}") from exc
                time.sleep(1)
                info = self._post_form(
                    "/loader/upload-url",
                    uid=self.uid,
                    **{"playlist-id": playlist_id, "path": display_name},
                )
                post_target = info["post-target"]
                ugc_id = info.get("ugc-track-id") or ugc_id
        if resp is None:
            raise YandexMusicError("файл не отправлен")
        if resp.status_code not in (200, 201, 202, 204):
            raise YandexMusicError(
                f"загрузка файла отклонена: HTTP {resp.status_code}: {resp.text[:300]}",
                status=resp.status_code,
                payload=_maybe_json(resp),
            )

        status = self.poll_status(info.get("poll-result"), timeout=poll_timeout)
        result = UploadResult(
            track_id=ugc_id,
            playlist_id=playlist_id,
            filename=display_name,
            bytes_sent=len(data),
            title=display_name,
            server_status=status,
        )
        if verify:
            self._enrich_from_playlist(result, playlist_kind)
        return result

    def _enrich_from_playlist(self, result: UploadResult, kind: str | int, attempts: int = 5) -> None:
        """Трек появляется в плейлисте не мгновенно — дочитываем с паузами ~14 с."""
        for i in range(attempts):
            try:
                data = self.playlist(kind)
            except YandexMusicError:
                return
            for item in data.get("tracks") or []:
                track = item.get("track") or item
                if str(track.get("id")) == result.track_id:
                    result.title = track.get("title") or result.title
                    result.duration_ms = track.get("durationMs") or result.duration_ms
                    result.matched = bool(track.get("matchedTrack"))
                    result.state = track.get("state") or result.state
                    result.cover_uri = track.get("coverUri") or result.cover_uri
                    return
            if i < attempts - 1:
                time.sleep(min(2 + i, 5))

    def refresh_results(self, results: list[UploadResult], kind: str | int, attempts: int = 4) -> None:
        """Дочитывает плейлист и заполняет метаданные сразу для всей пачки загруженных треков."""
        pending = {r.track_id: r for r in results}
        if not pending:
            return
        for attempt in range(attempts):
            try:
                data = self.playlist(kind)
            except YandexMusicError:
                return
            done = 0
            for item in data.get("tracks") or []:
                track = item.get("track") or item
                result = pending.get(str(track.get("id")))
                if not result:
                    continue
                result.title = track.get("title") or result.title
                result.duration_ms = track.get("durationMs") or result.duration_ms
                result.matched = bool(track.get("matchedTrack"))
                result.state = track.get("state") or result.state
                result.cover_uri = track.get("coverUri") or result.cover_uri
                done += 1
            if done >= len(pending):
                return
            if attempt < attempts - 1:
                time.sleep(3)

    def poll_status(self, poll_url: Optional[str], timeout: float = 0.0, interval: float = 2.0) -> Optional[str]:
        """Best-effort опрос статуса обработки. Ошибки сети/порта не считаются фатальными."""
        if not poll_url or timeout <= 0:
            return None
        deadline = time.time() + timeout
        last: Optional[str] = None
        while time.time() < deadline:
            try:
                resp = self.session.get(poll_url, timeout=10)
                if resp.status_code < 400:
                    last = resp.text.strip()[:400]
                    if any(k in last.upper() for k in ("DONE", "READY", "CREATED", "SUCCESS")):
                        return last
            except requests.RequestException:
                return last
            time.sleep(interval)
        return last

    # --- download from Yandex Music --------------------------------------
    def track_meta(self, track_id: str | int) -> dict:
        data = self._get_json(f"/tracks/{track_id}")
        tracks = data.get("result") or []
        if not tracks:
            raise YandexMusicError(f"трек {track_id} не найден")
        return tracks[0]

    def album_tracks(self, album_id: str | int) -> list[dict]:
        data = self._get_json(f"/albums/{album_id}/with-tracks")
        return ((data.get("result") or {}).get("volumes") or [])
        # для совместимости возвращаем "сырой" список томов, см. flatten ниже

    def download_track(
        self,
        track_id: str | int,
        dest: str | os.PathLike,
        codec: str = "mp3",
        progress: Optional[Callable[[int, Optional[int]], None]] = None,
    ) -> Path:
        """Скачивает трек из Яндекс.Музыки (нужен Plus, иначе 402/403)."""
        data = self._get_json(f"/tracks/{track_id}/download-info")
        variants = data.get("result") or []
        if not variants:
            raise YandexMusicError(f"нет вариантов скачивания для трека {track_id} (нет подписки?)")
        chosen = next((v for v in variants if v.get("codec") == codec), variants[0])
        xml = self.session.get(chosen["downloadInfoUrl"], timeout=self.timeout).text
        host = _xml_tag(xml, "host")
        path = _xml_tag(xml, "path")
        ts = _xml_tag(xml, "ts")
        sign_raw = _xml_tag(xml, "s")
        if not (host and path and ts and sign_raw):
            raise YandexMusicError(f"не разобрал download-info: {xml[:200]}")
        sign = hashlib.md5((SIGN_SALT + path[1:] + sign_raw).encode()).hexdigest()
        url = f"https://{host}/get-mp3/{sign}/{ts}{path}"
        out = Path(dest)
        with self.session.get(url, stream=True, timeout=max(self.timeout, 300)) as resp:
            if resp.status_code >= 400:
                raise YandexMusicError(f"скачивание {track_id}: HTTP {resp.status_code}")
            with open(out, "wb") as fh:
                done = 0
                for chunk in resp.iter_content(1 << 16):
                    fh.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, None)
        return out


def _xml_tag(xml: str, tag: str) -> Optional[str]:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", xml, re.S)
    return m.group(1).strip() if m else None


def _maybe_json(resp: requests.Response) -> Any:
    try:
        return resp.json()
    except Exception:
        return resp.text[:1000]


# --------------------------------------------------------------------------- links


YM_TRACK_RE = re.compile(r"music\.yandex\.(?:ru|com|by|kz|uz)/(?:[a-z-]+/)?track/(\d+)", re.I)
YM_ALBUM_RE = re.compile(r"music\.yandex\.(?:ru|com|by|kz|uz)/(?:[a-z-]+/)?album/(\d+)", re.I)
AUDIO_EXT_RE = re.compile(r"\.(mp3|m4a|flac|wav|ogg|oga|opus|aac)(?:$|\?)", re.I)


def parse_yandex_link(url: str) -> Optional[tuple[str, str]]:
    """('track', id) / ('album', id) или None."""
    m = YM_TRACK_RE.search(url)
    if m:
        return "track", m.group(1)
    m = YM_ALBUM_RE.search(url)
    if m:
        return "album", m.group(1)
    return None


def looks_like_direct_audio(url: str) -> bool:
    return bool(AUDIO_EXT_RE.search(urlparse(url).path or url))
