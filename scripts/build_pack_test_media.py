#!/usr/bin/env python3
"""Build a 100-file Telegram sticker/emoji pack test corpus from Commons media."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any

from PIL import Image, ImageOps
import requests


COMMONS_API = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "RixedTelegramBotPackTest/1.0 (personal interoperability test)"
FFMPEG = "/home/rus/.local/bin/ffmpeg"
FFPROBE = "/home/rus/.local/opt/kdenlive/current/usr/bin/ffprobe"


def api_search(session: requests.Session, query: str, limit: int, *, thumb_width: int | None = None) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "action": "query",
        "generator": "search",
        "gsrsearch": query,
        "gsrnamespace": 6,
        "gsrlimit": min(limit, 100),
        "prop": "imageinfo",
        "iiprop": "url|mime|size|mediatype|extmetadata",
        "format": "json",
        "formatversion": 2,
        "origin": "*",
    }
    if thumb_width:
        params["iiurlwidth"] = thumb_width
    response = session.get(COMMONS_API, params=params, timeout=60)
    response.raise_for_status()
    return list(response.json().get("query", {}).get("pages", []))


def download(session: requests.Session, url: str, target: Path) -> None:
    for attempt in range(4):
        try:
            with session.get(url, stream=True, timeout=(30, 180)) as response:
                response.raise_for_status()
                with target.open("wb") as output:
                    for chunk in response.iter_content(1024 * 1024):
                        if chunk:
                            output.write(chunk)
            return
        except requests.RequestException:
            target.unlink(missing_ok=True)
            if attempt == 3:
                raise
            time.sleep(2**attempt)


def probe_duration(path: Path) -> float:
    result = subprocess.run(
        [FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return float(json.loads(result.stdout)["format"]["duration"])


def commons_meta(page: dict[str, Any]) -> dict[str, str]:
    info = page.get("imageinfo", [{}])[0]
    ext = info.get("extmetadata") or {}
    return {
        "source_title": str(page.get("title") or ""),
        "source_url": str(info.get("descriptionurl") or info.get("url") or ""),
        "license": str((ext.get("LicenseShortName") or {}).get("value") or "See source page"),
        "artist": str((ext.get("Artist") or {}).get("value") or "Wikimedia Commons contributor"),
    }


def build_photos(session: requests.Session, output: Path, manifest: list[dict[str, Any]]) -> None:
    pages: list[dict[str, Any]] = []
    queries = [
        'filetype:bitmap incategory:"Featured pictures on Wikimedia Commons" nature',
        'filetype:bitmap incategory:"Featured pictures on Wikimedia Commons" animal',
        'filetype:bitmap incategory:"Featured pictures on Wikimedia Commons" city',
        'filetype:bitmap incategory:"Featured pictures on Wikimedia Commons" people',
    ]
    seen: set[str] = set()
    for query in queries:
        for page in api_search(session, query, 60, thumb_width=1280):
            title = str(page.get("title") or "")
            if title not in seen and page.get("imageinfo"):
                seen.add(title)
                pages.append(page)
    if len(pages) < 60:
        raise RuntimeError(f"Commons returned only {len(pages)} unique photos")

    for index, page in enumerate(pages[:60], start=1):
        info = page["imageinfo"][0]
        url = str(info.get("thumburl") or info["url"])
        target = output / f"{index:03d}_photo.jpg"
        if not target.is_file():
            with tempfile.NamedTemporaryFile(suffix=Path(url.split("?", 1)[0]).suffix or ".img") as temp:
                download(session, url, Path(temp.name))
                with Image.open(temp.name) as image:
                    image = ImageOps.exif_transpose(image).convert("RGB")
                    image.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
                    image.save(target, "JPEG", quality=88, optimize=True)
        manifest.append(
            {
                "number": index,
                "file": target.name,
                "kind": "photo",
                "duration_seconds": "",
                **commons_meta(page),
            }
        )
        print(f"photo {index:03d}/060 {target.name}", flush=True)


def collect_video_sources(session: requests.Session, temp_dir: Path) -> list[tuple[Path, float, dict[str, str]]]:
    pages: list[dict[str, Any]] = []
    seen: set[str] = set()
    for query in ("filetype:video nature", "filetype:video animal", "filetype:video landscape", "filetype:video animation"):
        for page in api_search(session, query, 40):
            title = str(page.get("title") or "")
            info = page.get("imageinfo", [{}])[0]
            size = int(info.get("size") or 10**12)
            if title in seen or size > 20 * 1024 * 1024:
                continue
            seen.add(title)
            pages.append(page)

    sources: list[tuple[Path, float, dict[str, str]]] = []
    for page in pages:
        if len(sources) >= 8:
            break
        info = page["imageinfo"][0]
        suffix = Path(str(info["url"]).split("?", 1)[0]).suffix or ".webm"
        target = temp_dir / f"source_{len(sources):02d}{suffix}"
        try:
            download(session, str(info["url"]), target)
            duration = probe_duration(target)
            if duration < 10:
                target.unlink(missing_ok=True)
                continue
            sources.append((target, duration, commons_meta(page)))
            print(f"video source {len(sources)}/8 duration={duration:.1f}s", flush=True)
        except Exception as error:
            target.unlink(missing_ok=True)
            print(f"skip video source: {error}", flush=True)
    if len(sources) < 3:
        raise RuntimeError(f"Only {len(sources)} usable Commons video sources downloaded")
    return sources


def render_clip(source: Path, target: Path, *, start: float, duration: float) -> None:
    subprocess.run(
        [
            FFMPEG,
            "-y",
            "-ss",
            f"{start:.3f}",
            "-i",
            str(source),
            "-t",
            f"{duration:.3f}",
            "-an",
            "-vf",
            "scale=640:640:force_original_aspect_ratio=decrease,pad=640:640:(ow-iw)/2:(oh-ih)/2:color=black,fps=24",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "27",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(target),
        ],
        check=True,
        capture_output=True,
        timeout=180,
    )


def build_videos(session: requests.Session, output: Path, manifest: list[dict[str, Any]]) -> None:
    with tempfile.TemporaryDirectory(prefix="tg-pack-video-") as temp_name:
        cached = sorted((output / ".source_cache").glob("source_*"))
        if cached:
            sources = [
                (
                    path,
                    probe_duration(path),
                    {
                        "source_title": "Wikimedia Commons test video",
                        "source_url": "https://commons.wikimedia.org/wiki/Category:Videos",
                        "license": "See Wikimedia Commons source category",
                        "artist": "Wikimedia Commons contributor",
                    },
                )
                for path in cached
            ]
        else:
            sources = collect_video_sources(session, Path(temp_name))
        specs = [(2.0 + (index % 3) * 0.35, "short") for index in range(20)]
        specs += [(4.5 + (index % 6) * 0.65, "long") for index in range(20)]
        for offset, (duration, label) in enumerate(specs, start=61):
            source, source_duration, meta = sources[(offset - 61) % len(sources)]
            usable = max(0.0, source_duration - duration - 0.25)
            start = ((offset - 61) * 3.17) % usable if usable > 0 else 0.0
            target = output / f"{offset:03d}_video_{label}_{duration:.2f}s.mp4"
            render_clip(source, target, start=start, duration=duration)
            actual = probe_duration(target)
            manifest.append(
                {
                    "number": offset,
                    "file": target.name,
                    "kind": f"video_{label}",
                    "duration_seconds": f"{actual:.3f}",
                    **meta,
                }
            )
            print(f"video {offset:03d}/100 {actual:.2f}s {target.name}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--socks-proxy", default="")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=args.resume)

    session = requests.Session()
    # The desktop may have a transient HTTP(S)_PROXY configured for browser
    # traffic; Commons downloads are more reliable over the direct connection.
    session.trust_env = False
    if args.socks_proxy:
        session.proxies.update({"http": args.socks_proxy, "https": args.socks_proxy})
    session.headers.update({"User-Agent": USER_AGENT})
    manifest: list[dict[str, Any]] = []
    build_photos(session, output, manifest)
    build_videos(session, output, manifest)
    if len(manifest) != 100:
        raise RuntimeError(f"Expected 100 files, got {len(manifest)}")

    fields = ["number", "file", "kind", "duration_seconds", "source_title", "source_url", "license", "artist"]
    with (output / "MANIFEST.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(manifest)
    (output / "README.txt").write_text(
        "100 файлов для теста Telegram-паков:\n"
        "001–060 — фотографии\n061–080 — видео <= 3 секунд\n081–100 — видео > 3 секунд\n\n"
        "Источники и лицензии перечислены в MANIFEST.csv.\n",
        encoding="utf-8",
    )
    print(f"READY {output} files={len(list(output.glob('[0-9][0-9][0-9]_*')))}", flush=True)


if __name__ == "__main__":
    main()
