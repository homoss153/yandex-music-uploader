"""CLI: проверка клиента и ручная загрузка треков.

    python cli.py me
    python cli.py playlists
    python cli.py new "Мои загрузки"
    python cli.py upload "C:/music/track.mp3" --playlist "Мои загрузки"
    python cli.py link "https://music.yandex.ru/track/120805924" --playlist "Мои загрузки"

Куки по умолчанию берутся из cookies.json рядом со скриптом (можно --cookies путь).
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from fetcher import human_size, iter_sources
from ym_client import YandexMusicClient, YandexMusicError, normalize_cookies

HERE = Path(__file__).resolve().parent


def load_client(args) -> YandexMusicClient:
    path = Path(args.cookies)
    if not path.exists():
        sys.exit(f"нет файла с куками: {path}")
    client = YandexMusicClient.from_cookie_file(path)
    client.whoami()
    return client


def resolve_playlist(client: YandexMusicClient, spec: str, create: bool) -> dict:
    if spec.isdigit():
        return client.playlist(spec)
    matches = [p for p in client.playlists() if str(p.get("title", "")).strip().casefold() == spec.strip().casefold()]
    if len(matches) > 1:
        kinds = ", ".join(str(p["kind"]) for p in matches)
        sys.exit(f"плейлистов с названием «{spec}» несколько ({kinds}) — укажи kind числом")
    if matches:
        return matches[0]
    if create:
        return client.create_playlist(spec)
    sys.exit(f"плейлист «{spec}» не найден (добавь --create, чтобы создать)")


def print_playlist(pl: dict) -> None:
    vis = "публичный" if pl.get("visibility") == "public" else "приватный"
    print(f"  {pl['kind']:>5}  {pl.get('title')}  ({vis}, треков: {pl.get('trackCount')})")


def cmd_me(args) -> None:
    client = load_client(args)
    acc = client._account or {}
    print(f"uid:   {client.uid}")
    print(f"login: {acc.get('login')}")
    print(f"имя:   {acc.get('fullName') or acc.get('displayName')}")


def cmd_playlists(args) -> None:
    client = load_client(args)
    for pl in client.playlists():
        print_playlist(pl)


def cmd_new(args) -> None:
    client = load_client(args)
    pl = client.create_playlist(args.title, args.visibility)
    print(f"создан плейлист {pl['kind']}: {pl['title']} ({pl.get('visibility')})")


def cmd_upload(args) -> None:
    client = load_client(args)
    pl = resolve_playlist(client, args.playlist, args.create)
    print(f"плейлист: {pl['title']} ({client.uid}:{pl['kind']})")
    for raw in args.files:
        path = Path(raw)
        print(f"\n→ {path.name} ({human_size(path.stat().st_size if path.is_file() else 0)})")
        try:
            res = client.upload_track(
                path,
                pl["kind"],
                title=args.title,
                poll_timeout=args.poll,
            )
        except YandexMusicError as exc:
            print(f"  ОШИБКА: {exc}")
            continue
        print(f"  ok: «{res.title}» {res.duration_text} ({res.status_text}, {res.cover_text}), ugc-track-id {res.track_id}")
        if res.server_status:
            print(f"  статус обработки: {res.server_status}")


def cmd_link(args) -> None:
    client = load_client(args)
    pl = resolve_playlist(client, args.playlist, args.create)
    print(f"плейлист: {pl['title']} ({client.uid}:{pl['kind']})")
    with tempfile.TemporaryDirectory(prefix="ym_upload_") as tmp:
        for url in args.urls:
            print(f"\n→ {url}")
            uploaded = []
            for src in iter_sources(client, url, Path(tmp)):
                print(f"  скачано: {src.path.name} ({human_size(src.path.stat().st_size)})")
                try:
                    res = client.upload_track(src.path, pl["kind"], title=src.title,
                                              poll_timeout=args.poll, verify=False)
                    uploaded.append(res)
                    print(f"  залито: «{res.title}», ugc-track-id {res.track_id}")
                except YandexMusicError as exc:
                    print(f"  ОШИБКА: {exc}")
            if uploaded:
                client.refresh_results(uploaded, pl["kind"])
                for res in uploaded:
                    print(f"  ok: «{res.title}» {res.duration_text} ({res.status_text}, {res.cover_text})")


def cmd_cookies(args) -> None:
    """Сохраняет куки из файла/строки в cookies.json и проверяет их."""
    path = Path(args.source)
    raw = path.read_text(encoding="utf-8") if path.exists() else args.source
    items = normalize_cookies(raw)
    client = YandexMusicClient(items)
    acc = client.whoami()
    (HERE / "cookies.json").write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"ок: {acc.get('login')} ({acc.get('uid')}) — куки сохранены в {HERE / 'cookies.json'}")


def main() -> None:
    ap = argparse.ArgumentParser(description="Загрузка своих треков в Яндекс.Музыку")
    ap.add_argument("--cookies", default=str(HERE / "cookies.json"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("me").set_defaults(func=cmd_me)
    sub.add_parser("playlists").set_defaults(func=cmd_playlists)

    p = sub.add_parser("new")
    p.add_argument("title")
    p.add_argument("--visibility", default="private", choices=["private", "public"])
    p.set_defaults(func=cmd_new)

    p = sub.add_parser("upload")
    p.add_argument("files", nargs="+")
    p.add_argument("--playlist", required=True, help="название, kind или uid:kind")
    p.add_argument("--create", action="store_true", help="создать плейлист, если нет")
    p.add_argument("--title", help="переименовать трек (только для одного файла)")
    p.add_argument("--poll", type=float, default=0.0, help="секунды опроса статуса (0 = не опрашивать)")
    p.set_defaults(func=cmd_upload)

    p = sub.add_parser("link")
    p.add_argument("urls", nargs="+")
    p.add_argument("--playlist", required=True)
    p.add_argument("--create", action="store_true")
    p.add_argument("--poll", type=float, default=0.0)
    p.set_defaults(func=cmd_link)

    p = sub.add_parser("cookies")
    p.add_argument("source", help="путь к json или строка с куками")
    p.set_defaults(func=cmd_cookies)

    args = ap.parse_args()
    try:
        args.func(args)
    except YandexMusicError as exc:
        sys.exit(f"ошибка Яндекс.Музыки: {exc}")


if __name__ == "__main__":
    main()
