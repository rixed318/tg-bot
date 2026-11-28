"""Directive parsing and local media tool runners (image gen, cutout, stickers, montage, yt-dlp)."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import html as html_lib
import ipaddress
import logging
from pathlib import Path
import random
import re
import shutil
import socket
import subprocess
import time
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlsplit

from tg_bot.config import (
    AGY_BIN,
    ANYA_MATERIALS_DIR,
    CUTOUT_SCRIPT,
    DRIVE_ROOT,
    MAX_PHOTO_BYTES,
    MEDIA_CACHE_ROOT,
    MONTAGE_SCRIPT,
    PHOTO_SUFFIXES,
    RCLONE_BIN,
    REMOTE_SSH_HOST,
    REPLY_MODEL,
    RIXED_MUSIC_VENV_PY,
    STICKER_GIF_SCRIPT,
    VIDEO_SUFFIXES,
    WORK_DIR,
    YT_DLP_BIN,
    YTDLP_VIA_VPS,
)

LOGGER = logging.getLogger("tg_bot.media")

PHOTO_DIRECTIVE = re.compile(r"^\[\[telegram-photo:(?P<path>[^\]]+)\]\]$")
IMAGE_PROMPT_DIRECTIVE = re.compile(r"^\[\[image-prompt:(?P<prompt>.+)\]\]$")
IMAGE_SEARCH_DIRECTIVE = re.compile(r"^\[\[image-search:(?P<spec>.+)\]\]$")
DOWNLOAD_DIRECTIVE = re.compile(r"^\[\[download-url:(?P<url>https?://[^\]]+)\]\]$")
DOWNLOAD_TO_GROUP_DIRECTIVE = re.compile(
    r"^\[\[download-url-to-group:(?P<url>https?://[^\]]+)\]\]$"
)
COPY_TO_GROUP_DIRECTIVE = re.compile(r"^\[\[copy-current-message-to-group\]\]$")
SEND_TO_GROUP_DIRECTIVE = re.compile(r"^\[\[send-to-group\]\]$")
CUTOUT_DIRECTIVE = re.compile(r"^\[\[cutout-photo\]\]$")
MONTAGE_DIRECTIVE = re.compile(r"^\[\[montage-video(?::(?P<params>.*))?\]\]$")
DELETE_PREVIOUS_DIRECTIVE = re.compile(r"^\[\[delete-previous-message\]\]$")
DELETE_ALL_DIRECTIVE = re.compile(r"^\[\[delete-(?:all-)?bot-messages(?::(?P<count>\d+|all))?\]\]$")
STICKER_DIRECTIVE = re.compile(
    r"^\[\[(?:make-)?sticker(?::(?P<range>\d{1,2}:\d{2}-\d{1,2}:\d{2}|\d+(?:\.\d+)?-\d+(?:\.\d+)?))?\]\]$"
)
EMOJI_DIRECTIVE = re.compile(
    r"^\[\[(?:make-)?emoji(?::(?P<range>\d{1,2}:\d{2}-\d{1,2}:\d{2}|\d+(?:\.\d+)?-\d+(?:\.\d+)?))?\]\]$"
)
STICKER_PACK_DIRECTIVE = re.compile(r"^\[\[sticker-pack:(?P<title>.+)\]\]$")
EMOJI_PACK_DIRECTIVE = re.compile(r"^\[\[emoji-pack:(?P<title>.+)\]\]$")
GIF_DIRECTIVE = re.compile(r"^\[\[(?:make-)?gif\]\]$")
EMOTION_DIRECTIVE = re.compile(r"^\[\[emotion:(?P<emotion>[a-zA-Z_-]+)\]\]$")
SINGING_COVER_DIRECTIVE = re.compile(r"^\[\[singing-cover(?::(?P<mid>\d+))?\]\]$")
RICH_TEXT_DIRECTIVE = re.compile(r"^\[\[rich-text\]\]$")
CAMERA_DIRECTIVE = re.compile(r"^\[\[camera:(?P<camera>[a-zA-Z0-9_-]+)\]\]$")

MEDIA_CATALOG: dict[str, dict[str, Any]] = {
    "anya_tiktok": {
        "keywords": ["аня", "ане", "ани", "анну", "annimoor", "любв", "признани", "романтик"],
        "default_style": "romantic",
        "default_hook": "ДЛЯ ТЕБЯ ❤️",
        "local_paths": [
            Path("/home/rus/.cache/rixed-joke-bot/media/group-1003800116774/8f0c7751fb5252aa.mp4"),
            Path("/home/rus/Монтаж/Девушки/1.mp4"),
        ],
        "remote_path": "group-1003800116774/2026-10/downloads/8f0c7751fb5252aa.mp4",
    },
    "girls_library": {
        "keywords": ["альтушк", "девушк", "тян", "вайб", "красотк"],
        "default_style": "romantic",
        "default_hook": "ВАЙБ ДНЯ ✨",
        "local_paths": [
            Path("/home/rus/Монтаж/Девушки/Альтушки/video_2025-01-08_21-51-15.mp4"),
            Path("/home/rus/Монтаж/Девушки/1.mp4"),
        ],
        "remote_path": None,
    },
    "phonk_action": {
        "keywords": ["фонк", "экшн", "драк", "боев", "бас", "дрифт", "блендер", "сигм", "кринж", "тау"],
        "default_style": "phonk",
        "default_hook": "BLENDER MOMENT 🔥",
        "local_paths": [
            Path("/home/rus/Монтаж/Фоны/Ретро неон 1.mp4"),
            Path("/home/rus/Монтаж/Фоны/Ретро неон 2.mp4"),
        ],
        "remote_path": None,
    },
}


@dataclass(frozen=True)
class AgentResponse:
    text: str
    photos: tuple[Path, ...]
    image_prompt: str | None = None
    download_url: str | None = None
    download_to_group: bool = False
    copy_current_to_group: bool = False
    cutout_photo: bool = False
    montage_video: bool = False
    montage_target: str | None = None
    montage_style: str | None = None
    montage_hook: str | None = None
    delete_previous: bool = False
    delete_all_bot_messages: bool = False
    make_sticker: bool = False
    make_emoji: bool = False
    sticker_range: str | None = None
    make_gif: bool = False
    emotion: str = "neutral"
    singing_cover: bool = False
    singing_cover_message_id: int | None = None
    rich_text: bool = False
    camera: str = "auto"
    sticker_pack_title: str | None = None
    emoji_pack_title: str | None = None
    image_search_query: str | None = None
    image_search_count: int = 5
    image_search_pinterest: bool = False


def _parse_image_search_spec(raw: str) -> tuple[str, int, bool]:
    parts = [part.strip() for part in raw.split("|") if part.strip()]
    count = 5
    pinterest = False
    query_parts: list[str] = []
    for part in parts:
        lowered = part.lower()
        if part.isdigit():
            count = max(1, min(1000, int(part)))
        elif lowered in {"pinterest", "пинтерест", "site:pinterest.com"}:
            pinterest = True
        else:
            query_parts.append(part)
    query = " ".join(query_parts).strip()
    if "pinterest" in query.lower() or "пинтерест" in query.lower():
        pinterest = True
    return query[:300], count, pinterest


def parse_agent_response(response: str, work_dir: Path) -> AgentResponse:
    """Separate spoken reply text from internal action/media directives."""
    outbox = (work_dir / "outbox").resolve()
    text_lines: list[str] = []
    photos: list[Path] = []
    image_prompt: str | None = None
    download_url: str | None = None
    download_to_group = False
    copy_current_to_group = False
    cutout_photo = False
    montage_video = False
    montage_target: str | None = None
    montage_style: str | None = None
    montage_hook: str | None = None
    delete_previous = False
    delete_all_bot_messages = False
    make_sticker = False
    make_emoji = False
    sticker_range: str | None = None
    make_gif = False
    emotion = "neutral"
    singing_cover = False
    singing_cover_message_id: int | None = None
    rich_text = False
    camera = "auto"
    sticker_pack_title: str | None = None
    emoji_pack_title: str | None = None
    image_search_query: str | None = None
    image_search_count: int = 5
    image_search_pinterest: bool = False

    for line in response.splitlines():
        stripped = line.strip()
        if RICH_TEXT_DIRECTIVE.fullmatch(stripped):
            rich_text = True
            continue
        camera_match = CAMERA_DIRECTIVE.fullmatch(stripped)
        if camera_match:
            camera = camera_match.group("camera").strip().lower()
            continue
        cover_match = SINGING_COVER_DIRECTIVE.fullmatch(stripped)
        if cover_match:
            singing_cover = True
            raw_mid = cover_match.group("mid")
            if raw_mid:
                singing_cover_message_id = int(raw_mid)
            continue
        emotion_match = EMOTION_DIRECTIVE.fullmatch(stripped)
        if emotion_match:
            emotion = emotion_match.group("emotion").strip().lower()
            continue
        if DELETE_ALL_DIRECTIVE.fullmatch(stripped):
            delete_all_bot_messages = True
            continue
        if DELETE_PREVIOUS_DIRECTIVE.fullmatch(stripped):
            delete_previous = True
            continue
        sp_match = STICKER_PACK_DIRECTIVE.fullmatch(stripped)
        if sp_match:
            sticker_pack_title = sp_match.group("title").strip()[:64]
            make_sticker = True
            continue
        ep_match = EMOJI_PACK_DIRECTIVE.fullmatch(stripped)
        if ep_match:
            emoji_pack_title = ep_match.group("title").strip()[:64]
            make_sticker = True
            make_emoji = True
            continue
        st_match = STICKER_DIRECTIVE.fullmatch(stripped)
        if st_match:
            make_sticker = True
            cutout_photo = True
            if st_match.group("range"):
                sticker_range = st_match.group("range")
            continue
        em_match = EMOJI_DIRECTIVE.fullmatch(stripped)
        if em_match:
            make_emoji = True
            cutout_photo = True
            if em_match.group("range"):
                sticker_range = em_match.group("range")
            continue
        if GIF_DIRECTIVE.fullmatch(stripped):
            make_gif = True
            continue
        if COPY_TO_GROUP_DIRECTIVE.fullmatch(stripped):
            copy_current_to_group = True
            continue
        if SEND_TO_GROUP_DIRECTIVE.fullmatch(stripped):
            download_to_group = True
            continue
        if CUTOUT_DIRECTIVE.fullmatch(stripped):
            cutout_photo = True
            continue
        montage_match = MONTAGE_DIRECTIVE.fullmatch(stripped)
        if montage_match:
            montage_video = True
            raw_params = (montage_match.group("params") or "").strip()
            if "=" in raw_params:
                for part in (p.strip() for p in raw_params.split("|")):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        k, v = k.strip().lower(), v.strip()
                        if k == "target":
                            montage_target = v[:100]
                        elif k == "style":
                            montage_style = v[:50]
                        elif k == "hook":
                            montage_hook = v[:200]
            elif raw_params:
                montage_hook = raw_params[:200]
            continue
        group_download_match = DOWNLOAD_TO_GROUP_DIRECTIVE.fullmatch(stripped)
        if group_download_match:
            download_url = group_download_match.group("url").strip()[:2048]
            download_to_group = True
            continue
        download_match = DOWNLOAD_DIRECTIVE.fullmatch(stripped)
        if download_match:
            download_url = download_match.group("url").strip()[:2048]
            continue
        image_search_match = IMAGE_SEARCH_DIRECTIVE.fullmatch(stripped)
        if image_search_match:
            q, cnt, pin = _parse_image_search_spec(image_search_match.group("spec"))
            if q:
                image_search_query = q
                image_search_count = cnt
                image_search_pinterest = pin
            continue
        image_match = IMAGE_PROMPT_DIRECTIVE.fullmatch(stripped)
        if image_match:
            candidate = image_match.group("prompt").strip()
            if candidate:
                image_prompt = candidate[:1200]
            continue
        photo_match = PHOTO_DIRECTIVE.fullmatch(stripped)
        if not photo_match:
            text_lines.append(line)
            continue
        path = (work_dir / photo_match.group("path")).resolve()
        if not path.is_relative_to(outbox):
            raise ValueError("Outgoing image must be inside outbox")
        if path.suffix.lower() not in PHOTO_SUFFIXES or not path.is_file():
            raise ValueError("Outgoing image is missing or unsupported")
        if path.stat().st_size > MAX_PHOTO_BYTES:
            raise ValueError("Outgoing image exceeds 10 MB")
        photos.append(path)

    text = "\n".join(text_lines).strip()
    if photos and not text:
        text = "Лови картинку, сделал как просили."
    if delete_all_bot_messages and not text:
        text = "Вычистил все свои сообщения за собой."
    if (make_sticker or make_gif) and not text:
        text = "Лови готовый стикер." if make_sticker else "Лови гифку."
    if (
        image_prompt
        or image_search_query
        or download_url
        or copy_current_to_group
        or cutout_photo
        or montage_video
        or delete_previous
    ) and not text:
        text = "Принял, всё готово."

    return AgentResponse(
        text=text[:3900],
        photos=tuple(photos),
        image_prompt=image_prompt,
        download_url=download_url,
        download_to_group=download_to_group,
        copy_current_to_group=copy_current_to_group,
        cutout_photo=cutout_photo,
        montage_video=montage_video,
        montage_target=montage_target,
        montage_style=montage_style,
        montage_hook=montage_hook,
        delete_previous=delete_previous,
        delete_all_bot_messages=delete_all_bot_messages,
        make_sticker=make_sticker,
        make_emoji=make_emoji,
        sticker_range=sticker_range,
        make_gif=make_gif,
        emotion=emotion,
        singing_cover=singing_cover,
        singing_cover_message_id=singing_cover_message_id,
        rich_text=rich_text,
        camera=camera,
        sticker_pack_title=sticker_pack_title,
        emoji_pack_title=emoji_pack_title,
        image_search_query=image_search_query,
        image_search_count=image_search_count,
        image_search_pinterest=image_search_pinterest,
    )


def validate_download_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Нужна публичная HTTP(S)-ссылка")
    if parsed.username or parsed.password or parsed.port not in {None, 80, 443}:
        raise ValueError("Ссылка содержит запрещённые параметры доступа")
    for item in socket.getaddrinfo(parsed.hostname, parsed.port or 443):
        address = ipaddress.ip_address(item[4][0].split("%", 1)[0])
        if not address.is_global:
            raise ValueError("Локальные и служебные адреса запрещены")


@contextmanager
def _vps_socks_proxy(*, enabled: bool = True, force: bool = False) -> Iterator[str | None]:
    """Open an ephemeral SSH SOCKS5 tunnel to the VPS."""
    if not enabled or (not force and not YTDLP_VIA_VPS) or not REMOTE_SSH_HOST:
        yield None
        return
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    proc = subprocess.Popen(
        [
            "ssh",
            "-N",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "ExitOnForwardFailure=yes",
            "-D",
            f"127.0.0.1:{port}",
            REMOTE_SSH_HOST,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proxy_url: str | None = None
    deadline = time.monotonic() + 4.0
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    proxy_url = f"socks5h://127.0.0.1:{port}"
                    break
            except OSError:
                time.sleep(0.1)
        if proxy_url is None:
            LOGGER.warning("VPS SOCKS proxy failed to start; falling back to direct network")
        yield proxy_url
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def _run_yt_dlp(
    command: list[str],
    target: Path,
    timeout_seconds: int,
    progress_callback: Callable[[str], None] | None,
) -> tuple[Path, ...]:
    if progress_callback is None:
        result = subprocess.run(
            command, check=True, capture_output=True, text=True, timeout=timeout_seconds
        )
        stdout_lines = result.stdout.splitlines()
    else:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        stdout_lines = []
        deadline = time.monotonic() + timeout_seconds
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if time.monotonic() > deadline:
                proc.kill()
                raise subprocess.TimeoutExpired(command, timeout_seconds)
            stripped = raw_line.strip()
            if stripped.startswith("YTDLP_PROG "):
                parts = [p.strip() for p in stripped[11:].split("|")]
                pct = parts[0] if len(parts) > 0 else ""
                spd = parts[1] if len(parts) > 1 else ""
                eta = parts[2] if len(parts) > 2 else ""
                if pct and pct != "NA":
                    detail = f"📥 {pct}"
                    if spd and spd != "NA":
                        detail += f" · {spd}"
                    if eta and eta != "NA":
                        detail += f" · ETA {eta}"
                    progress_callback(detail)
                continue
            stdout_lines.append(stripped)
        stderr_out = proc.stderr.read() if proc.stderr is not None else ""
        ret = proc.wait()
        if ret != 0:
            raise subprocess.CalledProcessError(
                ret, command, output="\n".join(stdout_lines), stderr=stderr_out
            )
    paths = tuple(
        Path(line.strip()).resolve()
        for line in stdout_lines
        if line.strip() and Path(line.strip()).is_file()
    )
    if not paths or any(not path.is_relative_to(target.resolve()) for path in paths):
        raise RuntimeError("Загрузчик не вернул безопасный файл")
    return paths


def download_public_media(
    url: str,
    work_dir: Path,
    *,
    max_filesize: str = "4G",
    timeout_seconds: int = 1200,
    prefer_mp4: bool = True,
    progress_callback: Callable[[str], None] | None = None,
) -> tuple[Path, ...]:
    validate_download_url(url)
    target = work_dir / "downloads"
    target.mkdir(mode=0o700, exist_ok=True)
    yt_dlp = str(YT_DLP_BIN if YT_DLP_BIN.is_file() else "yt-dlp")

    def _build_cmd(proxy_url: str | None) -> list[str]:
        return [
            yt_dlp,
            "--no-playlist",
            "--restrict-filenames",
            "--max-filesize",
            max_filesize,
            *(["--proxy", proxy_url] if proxy_url else []),
            *(["--merge-output-format", "mp4", "--remux-video", "mp4"] if prefer_mp4 else []),
            *(
                [
                    "--newline",
                    "--progress-template",
                    "download:YTDLP_PROG %(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
                ]
                if progress_callback is not None
                else []
            ),
            "--paths",
            str(target),
            "--print",
            "after_move:filepath",
            url,
        ]

    with _vps_socks_proxy() as proxy_url:
        try:
            return _run_yt_dlp(
                _build_cmd(proxy_url), target, timeout_seconds, progress_callback
            )
        except subprocess.CalledProcessError as exc:
            if not proxy_url:
                raise
            LOGGER.warning(
                "yt-dlp via VPS proxy failed (%s); retrying direct connection",
                (exc.stderr or str(exc)).strip().splitlines()[-1][:200],
            )
            if progress_callback is not None:
                progress_callback("📥 переключаюсь на прямое соединение...")
    return _run_yt_dlp(_build_cmd(None), target, timeout_seconds, progress_callback)


def _detect_image_suffix(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    return None


def search_and_download_images(
    query: str,
    work_dir: Path,
    count: int = 5,
    *,
    pinterest_only: bool = False,
    progress_callback: Callable[[int, int], None] | None = None,
) -> tuple[Path, ...]:
    """Search public web/Pinterest images via VPS tunnel and save valid photos to outbox."""
    clamped = max(1, min(1000, int(count)))
    search_query = query.strip()
    if pinterest_only and "site:pinterest" not in search_query.lower():
        search_query = f"{search_query} site:pinterest.com"
    outbox = work_dir / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    ua = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
    saved: list[Path] = []
    seen: set[str] = set()
    page_size = 35
    query_variants = [search_query]
    if clamped > 35:
        for suffix in ("картинки", "мемы", "подборка", "приколы", "арт", "фото", "memes", "funny"):
            if suffix.lower() not in search_query.lower():
                query_variants.append(f"{search_query} {suffix}")
    max_pages_per_variant = max(4, min(15, (clamped // 20) + 3))
    with _vps_socks_proxy(force=True) as proxy_url:
        curl_base = ["curl", "-fsSL", "--max-time", "15", "-A", ua]
        if proxy_url:
            curl_base.extend(["--proxy", proxy_url])

        def _fetch_image(candidate: str) -> tuple[str, bytes] | None:
            dl = subprocess.run(
                [*curl_base, "--max-filesize", str(MAX_PHOTO_BYTES), candidate],
                capture_output=True,
                timeout=20,
            )
            if dl.returncode != 0 or len(dl.stdout) < 1024 or len(dl.stdout) > MAX_PHOTO_BYTES:
                return None
            suffix = _detect_image_suffix(dl.stdout)
            if not suffix:
                return None
            return suffix, dl.stdout

        def _extract_candidates(html_text: str) -> list[str]:
            found: list[str] = []
            raw_urls = re.findall(r"murl&quot;:&quot;((?:(?!&quot;).)+?)&quot;", html_text)
            raw_urls.extend(re.findall(r'"murl":"(https?://[^"]+)"', html_text))
            for raw in raw_urls:
                candidate = html_lib.unescape(raw).strip()
                if candidate in seen:
                    continue
                seen.add(candidate)
                try:
                    validate_download_url(candidate)
                except Exception:
                    continue
                found.append(candidate)
            return found

        from concurrent.futures import ThreadPoolExecutor

        for q_variant in query_variants:
            if len(saved) >= clamped:
                break
            empty_pages = 0
            for page in range(max_pages_per_variant):
                if len(saved) >= clamped:
                    break
                first = 1 + page * page_size
                candidates: list[str] = []
                for endpoint in (
                    f"https://www.bing.com/images/async?q={quote(q_variant)}&first={first}&count={page_size}&adlt=moderate",
                    f"https://www.bing.com/images/search?q={quote(q_variant)}&first={first}&form=HDRSC2",
                ):
                    html_proc = subprocess.run(
                        [*curl_base, endpoint],
                        capture_output=True,
                        text=True,
                        timeout=25,
                    )
                    if html_proc.returncode == 0 and html_proc.stdout:
                        candidates.extend(_extract_candidates(html_proc.stdout))
                    if candidates:
                        break
                    time.sleep(0.5)
                if not candidates:
                    empty_pages += 1
                    if empty_pages >= 2:
                        break
                    continue
                empty_pages = 0
                with ThreadPoolExecutor(max_workers=6) as pool:
                    for fetched in pool.map(_fetch_image, candidates):
                        if len(saved) >= clamped:
                            break
                        if fetched is None:
                            continue
                        suffix, payload = fetched
                        out_path = outbox / f"search_{len(saved) + 1:04d}{suffix}"
                        out_path.write_bytes(payload)
                        saved.append(out_path)
                        if progress_callback is not None:
                            progress_callback(len(saved), clamped)
    return tuple(saved)


def generate_image(image_prompt: str, work_dir: Path) -> Path:
    outbox = work_dir / "outbox"
    outbox.mkdir(parents=True, exist_ok=True)
    output = outbox / "generated.png"
    brief = re.sub(r"[\x00-\x1f\x7f]", " ", image_prompt).strip()
    prompt_text = (
        "Use the image-generator subagent to generate an image based on this description: "
        f"{brief}\n"
        "Save or copy the resulting image to outbox/generated.png in the current working directory. Do not do anything else."
    )
    subprocess.run(
        [
            str(AGY_BIN),
            "--model",
            REPLY_MODEL,
            "--output-format",
            "json",
            "--dangerously-skip-permissions",
            "--print-timeout",
            "180s",
            f"--print={prompt_text}",
        ],
        cwd=work_dir,
        check=True,
        capture_output=True,
        text=True,
        timeout=240,
    )
    if not output.is_file():
        candidates = sorted(outbox.glob("*.png")) + sorted(outbox.glob("*.jpg"))
        if candidates:
            return candidates[0]
        raise RuntimeError("Gemini не создал файл outbox/generated.png")
    if output.stat().st_size > MAX_PHOTO_BYTES:
        raise ValueError("Generated image exceeds 10 MB")
    return output


def save_chat_video(task: dict[str, Any], path: Path) -> None:
    scope = (
        f"private-{task['sender_id']}"
        if int(task["chat_id"]) > 0
        else f"group-{abs(int(task['chat_id']))}"
    )
    chat_cache = MEDIA_CACHE_ROOT / scope
    chat_cache.mkdir(parents=True, exist_ok=True)
    target = chat_cache / path.name
    if path.resolve() != target.resolve():
        try:
            shutil.copy2(path, target)
        except Exception:
            pass


def find_source_video(
    task: dict[str, Any], target: str | None, work_dir: Path
) -> tuple[Path | None, str, str]:
    target_key = (target or "").lower().strip()
    user_text = str(task.get("text") or "").lower()

    is_anya = (target_key == "anya_tiktok") or any(
        kw in user_text for kw in MEDIA_CATALOG["anya_tiktok"]["keywords"]
    )
    if is_anya and ANYA_MATERIALS_DIR.is_dir():
        clips = sorted(p for p in ANYA_MATERIALS_DIR.glob("*.mp4") if p.stat().st_size > 150_000)
        if clips:
            return random.choice(clips), "romantic", "ДЛЯ ТЕБЯ ❤️"

    for cat_id, entry in MEDIA_CATALOG.items():
        if target_key == cat_id or any(kw in user_text for kw in entry.get("keywords", [])):
            for p in entry.get("local_paths", []):
                if p.is_file():
                    return p, entry.get("default_style", "auto"), entry.get("default_hook", "")
            remote = entry.get("remote_path")
            if remote:
                target_local = work_dir / Path(remote).name
                try:
                    subprocess.run(
                        [str(RCLONE_BIN), "copyto", f"{DRIVE_ROOT}/{remote}", str(target_local)],
                        check=True,
                        timeout=45,
                    )
                    if target_local.is_file():
                        return (
                            target_local,
                            entry.get("default_style", "auto"),
                            entry.get("default_hook", ""),
                        )
                except Exception:
                    pass

    scopes: list[str] = []
    if int(task["chat_id"]) > 0:
        scopes.append(f"private-{task['sender_id']}")
        if task.get("configured_group_id"):
            scopes.append(f"group-{abs(int(task['configured_group_id']))}")
    else:
        scopes.append(f"group-{abs(int(task['chat_id']))}")
        if task.get("sender_id"):
            scopes.append(f"private-{task['sender_id']}")

    for scope in scopes:
        chat_cache = MEDIA_CACHE_ROOT / scope
        if chat_cache.is_dir():
            local_videos = sorted(
                (p for p in chat_cache.glob("*") if p.suffix.lower() in VIDEO_SUFFIXES),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if local_videos:
                return local_videos[0], "auto", "ТАУ БАО ЭДИТ 🔥"
    return None, "", ""


def run_sticker_or_gif(source_media: Path, output_path: Path, mode: str) -> Path:
    if mode == "sticker" and source_media.suffix.lower() not in VIDEO_SUFFIXES:
        return make_clean_sticker_webp(source_media, output_path)
    py = str(RIXED_MUSIC_VENV_PY if RIXED_MUSIC_VENV_PY.is_file() else "python3")
    script = str(STICKER_GIF_SCRIPT)
    subprocess.run(
        [py, script, str(source_media), str(output_path), "--mode", mode],
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    return output_path


def make_clean_sticker_webp(
    source_media: Path,
    output_path: Path,
    *,
    max_dim: int = 512,
    margin: int = 20,
    cutout: bool = False,
) -> Path:
    """Convert any image into a crisp centered Telegram WebP (512px sticker or 100px emoji).

    Preserves the original image by default (with soft rounded corners) so non-portrait/meme
    images are never erased; only runs background cutout when ``cutout=True`` and falls back
    to the original if cutout removes >96% of the image.
    """
    from PIL import Image, ImageDraw, ImageFilter, ImageOps

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cutout_tmp = output_path.with_name(f"{output_path.stem}_cutout.png")
    work_src = source_media
    if cutout and cleanup_cutout_helper_available():
        try:
            subprocess.run(
                [
                    str(RIXED_MUSIC_VENV_PY),
                    str(CUTOUT_SCRIPT),
                    str(source_media),
                    str(cutout_tmp),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=90,
            )
            if cutout_tmp.is_file() and cutout_tmp.stat().st_size > 0:
                with Image.open(cutout_tmp) as chk:
                    alpha = chk.convert("RGBA").getchannel("A")
                    non_empty = sum(1 for v in alpha.getdata() if v > 20)
                    if non_empty >= max(64, int(alpha.width * alpha.height * 0.04)):
                        work_src = cutout_tmp
        except Exception:
            LOGGER.warning("Cutout helper failed for %s, using original image", source_media.name)

    with Image.open(work_src) as im:
        im = ImageOps.exif_transpose(im).convert("RGBA")
        alpha = im.getchannel("A")
        bbox = alpha.getbbox()
        if bbox:
            im = im.crop(bbox)
        inner = max(32, max_dim - margin * 2)
        im.thumbnail((inner, inner), Image.Resampling.LANCZOS)
        canvas = Image.new("RGBA", (max_dim, max_dim), (0, 0, 0, 0))
        ox = (max_dim - im.width) // 2
        oy = (max_dim - im.height) // 2
        a_ch = im.getchannel("A")
        if a_ch.getextrema()[0] < 250:
            k = 9 if max_dim >= 256 else 3
            dilated = a_ch.filter(ImageFilter.MaxFilter(k))
            outline = Image.new("RGBA", im.size, (255, 255, 255, 235))
            outline.putalpha(dilated)
            canvas.paste(outline, (ox, oy), outline)
        else:
            radius = max(6, min(28, min(im.size) // 12))
            mask = Image.new("L", im.size, 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, im.width - 1, im.height - 1), radius=radius, fill=255)
            im.putalpha(mask)
        canvas.paste(im, (ox, oy), im)
        canvas.save(output_path, format="WEBP", quality=92, method=6)
    if cutout_tmp.is_file():
        cutout_tmp.unlink(missing_ok=True)
    return output_path


def make_video_sticker_or_emoji_webm(
    source_video: Path,
    output_path: Path,
    *,
    is_emoji: bool = False,
    time_range: str | None = None,
) -> Path:
    """Cut <=3s VP9 WebM (512x512 for sticker or 100x100 for custom emoji) from a video."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    dim = 100 if is_emoji else 512
    cmd = ["ffmpeg", "-y"]
    if time_range and "-" in time_range:
        start, end = [p.strip() for p in time_range.split("-", 1)]
        cmd.extend(["-ss", start, "-to", end])
    else:
        cmd.extend(["-t", "3"])
    cmd.extend(
        [
            "-i",
            str(source_video),
            "-t",
            "3",
            "-an",
            "-vf",
            f"fps=30,scale={dim}:{dim}:force_original_aspect_ratio=decrease,pad={dim}:{dim}:(ow-iw)/2:(oh-ih)/2:color=0x00000000",
            "-c:v",
            "libvpx-vp9",
            "-pix_fmt",
            "yuva420p",
            "-b:v",
            "260k" if not is_emoji else "120k",
            str(output_path),
        ]
    )
    subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120)
    return output_path


def run_montage(source_video: Path, output_path: Path, hook: str, style: str) -> Path:
    py = str(RIXED_MUSIC_VENV_PY if RIXED_MUSIC_VENV_PY.is_file() else "python3")
    subprocess.run(
        [py, str(MONTAGE_SCRIPT), str(source_video), str(output_path), hook, "--style", style],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    return output_path


def cleanup_cutout_helper_available() -> bool:
    return CUTOUT_SCRIPT.is_file() and RIXED_MUSIC_VENV_PY.is_file()
