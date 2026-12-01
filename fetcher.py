"""Скачивание аудио по ссылке: Яндекс.Музыка, прямой URL, всё остальное — yt-dlp."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

import requests

from ym_client import (
    DEFAULT_UA,
    TrackRef,
    YandexMusicClient,
    YandexMusicError,
    looks_like_direct_audio,
    parse_yandex_link,
)

FFMPEG = shutil.which("ffmpeg")
AUDIO_SUFFIXES = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg", ".oga", ".opus", ".webm", ".wma"}
ProgressCb = Callable[[int, Optional[int]], None]


@dataclass
class Source:
    """Готовый к загрузке файл + имя, под которым он появится в аккаунте."""

    path: Path
    title: str


def human_size(num: Optional[int]) -> str:
    if not num:
        return "?"
    mb = num / (1024 * 1024)
    return f"{mb:.1f} МБ"


def ffmpeg_to_mp3(src: Path, dst: Optional[Path] = None, bitrate: str = "320k") -> Path:
    if not FFMPEG:
        raise YandexMusicError("нужен ffmpeg в PATH, чтобы конвертировать не-mp3 файлы")
    dst = dst or src.with_suffix(".mp3")
    cmd = [FFMPEG, "-y", "-loglevel", "error", "-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", bitrate, str(dst)]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise YandexMusicError(f"ffmpeg не смог конвертировать {src.name}: {proc.stderr[-300:]}")
    return dst


def ensure_mp3(src: Path, workdir: Path) -> Path:
    """Возвращает mp3: конвертирует, если формат другой, сохраняя теги и обложку."""
    if src.suffix.lower() == ".mp3":
        return src
    dst = ffmpeg_to_mp3(src, workdir / (src.stem + ".mp3"))
    copy_id3(src, dst)
    return dst


ID3_KEEP = ("TIT2", "TPE1", "TALB", "TDRC", "TYER", "APIC", "TCON", "TRCK")


def copy_id3(src: Path, dst: Path) -> None:
    """Переносит текстовые теги и обложку из исходника в готовый mp3 (ffmpeg их теряет)."""
    try:
        from mutagen import File as MutagenFile
        from mutagen.id3 import ID3, ID3NoHeaderError
    except ImportError:
        return
    try:
        source = MutagenFile(src)
        frames = getattr(source, "tags", None)
        if not frames:
            return
        try:
            target = ID3(dst)
        except ID3NoHeaderError:
            target = ID3()
        copied = 0
        for key in frames.keys():
            if key.split(":")[0] in ID3_KEEP:
                target.add(frames[key])
                copied += 1
        if copied:
            target.save(dst)
    except Exception:  # битые/нестандартные теги не должны ломать загрузку
        return


def has_cover(path: Path) -> bool:
    try:
        from mutagen.id3 import ID3
        return bool(ID3(path).getall("APIC"))
    except Exception:
        return False


def download_direct(url: str, dest: Path, progress: Optional[ProgressCb] = None) -> Path:
    headers = {"User-Agent": DEFAULT_UA}
    with requests.get(url, stream=True, timeout=60, headers=headers) as resp:
        if resp.status_code >= 400:
            raise YandexMusicError(f"HTTP {resp.status_code} при скачивании {url}")
        total = int(resp.headers.get("content-length") or 0) or None
        done = 0
        with open(dest, "wb") as fh:
            for chunk in resp.iter_content(1 << 16):
                fh.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    return dest


def ytdlp_download(url: str, workdir: Path, progress: Optional[ProgressCb] = None) -> Path:
    try:
        from yt_dlp import YoutubeDL
    except ImportError as exc:  # pragma: no cover
        raise YandexMusicError("yt-dlp не установлен: uv pip install yt-dlp") from exc

    hook = None
    if progress:
        def hook(d):  # noqa: ANN001
            if d.get("status") == "downloading":
                progress(d.get("downloaded_bytes") or 0, d.get("total_bytes") or d.get("total_bytes_estimate"))

    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(workdir / "%(title).150B.%(ext)s"),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "windowsfilenames": True,
        "progress_hooks": [hook] if hook else [],
        "writethumbnail": True,
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "320"},
            {"key": "FFmpegMetadata"},
            {"key": "EmbedThumbnail", "already_have_thumbnail": False},
        ],
    }
    proxy = os.getenv("YTDLP_PROXY", "").strip()
    if proxy:
        opts["proxy"] = proxy
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        base = Path(ydl.prepare_filename(info))
    candidate = base.with_suffix(".mp3")
    for path in (candidate, base):
        if path.exists():
            return path
    raise YandexMusicError(f"yt-dlp не оставил файла для {url}")


def sources_from_yandex(client: YandexMusicClient, kind: str, ident: str, workdir: Path,
                        progress: Optional[ProgressCb] = None) -> list[Source]:
    refs: list[TrackRef] = []
    if kind == "track":
        meta = client.track_meta(ident)
        refs = [_ref_from_track(meta)]
    elif kind == "album":
        data = client._get_json(f"/albums/{ident}/with-tracks")  # noqa: SLF001
        album = data.get("result") or {}
        for volume in album.get("volumes") or []:
            for track in volume or []:
                if track:
                    refs.append(_ref_from_track(track))
    if not refs:
        raise YandexMusicError("не нашёл треков по ссылке")

    out: list[Source] = []
    for ref in refs:
        dest = workdir / f"{_safe(ref.display_name)}.mp3"
        client.download_track(ref.track_id, dest, progress=progress)
        cover_url = getattr(ref, "cover_url", None)
        if cover_url:
            embed_cover(dest, cover_url)
        out.append(Source(path=dest, title=ref.display_name))
    return out


def embed_cover(mp3: Path, url: str) -> bool:
    """Скачивает картинку и вшивает её в mp3 как APIC (обложка в метаданных)."""
    try:
        from mutagen.id3 import APIC, ID3, ID3NoHeaderError
    except ImportError:
        return False
    try:
        resp = requests.get(url.replace("%%", "600x600"), timeout=30)
        if resp.status_code >= 400 or not resp.content:
            return False
        mime = "image/png" if url.lower().endswith(".png") or b"PNG" in resp.content[:8] else "image/jpeg"
        try:
            tags = ID3(mp3)
        except ID3NoHeaderError:
            tags = ID3()
        tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=resp.content))
        tags.save(mp3)
        return True
    except Exception:
        return False


def _ref_from_track(track: dict) -> TrackRef:
    artists = [a.get("name", "") for a in (track.get("artists") or []) if a.get("name")]
    cover = track.get("coverUri")
    if not cover:
        album = (track.get("albums") or [{}])[0]
        cover = album.get("coverUri")
    if not cover:
        matched = track.get("matchedTrack") or {}
        cover = matched.get("coverUri")
    return TrackRef(
        track_id=str(track["id"]),
        title=track.get("title") or "Без названия",
        artists=artists,
        cover_uri=cover,
    )


def _safe(name: str) -> str:
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in bad else ch for ch in name).strip().strip(".")
    return (cleaned or "track")[:150]


def prepare_url(client: YandexMusicClient, url: str, workdir: Path,
                progress: Optional[ProgressCb] = None) -> list[Source]:
    """Ссылка -> список файлов, готовых к загрузке в аккаунт."""
    ym = parse_yandex_link(url)
    if ym:
        return sources_from_yandex(client, ym[0], ym[1], workdir, progress)

    if looks_like_direct_audio(url):
        name = _safe(Path(urlparse(url).path).stem or "track")
        dest = download_direct(url, workdir / f"{name}{Path(urlparse(url).path).suffix}", progress)
        return [Source(path=ensure_mp3(dest, workdir), title=name)]

    path = ytdlp_download(url, workdir, progress)
    return [Source(path=ensure_mp3(path, workdir), title=path.stem)]
