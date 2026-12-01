from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import shutil
from collections.abc import Awaitable, Callable
from pathlib import Path

from config import Settings
from services.parsing import is_probable_youtube_url, is_youtube_music_url
from services.proc import run_command
from services.progress import humanbytes
from services.sources import is_tiktok_url, send_type_for_extension
from services.status import StatusSurface
from utils import text
from utils.logging_config import safe_url_label
from utils.models import DownloadArtifact, DownloadOption, ParsedInput

logger = logging.getLogger(__name__)


def _prepare_cookies_file(settings: Settings) -> Path | None:
    raw = settings.twitter_cookies
    if not raw:
        return None
    if "\n" in raw or "\t" in raw:
        cookies_file = settings.download_location / "twitter-cookies.txt"
        cookies_file.parent.mkdir(parents=True, exist_ok=True)
        cookies_file.write_text(raw, encoding="utf-8")
        cookies_file.chmod(0o600)  # session cookies: owner-only
        return cookies_file.resolve()
    path = Path(raw)
    if not path.is_file():
        logger.warning("Twitter cookies file not found | path=%s", path)
        return None
    return path.resolve()


def _friendly_error(error_text: str) -> str:
    marker = "NSFW tweet requires authentication"
    if marker.lower() not in error_text.lower():
        return error_text
    replacement = (
        "Twitter 18+ post: login cookies required. "
        "Set TWITTER_COOKIES_FILE (path) or TWITTER_COOKIES (file content) "
        "to a logged-in X account's cookies — see "
        "https://github.com/yt-dlp/yt-dlp/wiki/FAQ#how-do-i-pass-cookies-to-yt-dlp"
    )
    return re.sub(re.escape(marker), replacement, error_text, flags=re.IGNORECASE)

def _command_base(parsed_input: ParsedInput, settings: Settings) -> list[str]:
    command = [
        "yt-dlp",
        "--no-warnings",
        # GitHub release pages mirror filenames into the page title, dragging
        # the whole signed-URL query along; 200 keeps the [id]/.ext suffix
        # under NAME_MAX 255 on Linux.
        "--trim-filenames",
        "200",
    ]
    if settings.http_proxy:
        command.extend(["--proxy", settings.http_proxy])
    cookies_file = _prepare_cookies_file(settings)
    if cookies_file:
        command.extend(["--cookies", str(cookies_file)])
    if parsed_input.username:
        command.extend(["--username", parsed_input.username])
    if parsed_input.password:
        command.extend(["--password", parsed_input.password])
    threads = str(settings.download_threads)
    command.extend(["-N", threads, "--http-chunk-size", "10M"])
    if shutil.which("aria2c"):
        command.extend(
            [
                "--downloader",
                "aria2c",
                "--downloader-args",
                f"aria2c:--summary-interval=1 -x{threads} -s{threads}",
            ]
        )
        logger.debug("aria2c external downloader enabled | threads=%s", threads)
    return command

#: TikTok's CDN rejects a burst of segment requests with aria2c exit code 22 /
#: HTTP 403 for a few seconds, then serves the same file again (measured on
#: prod: every immediate retry succeeded). Nothing else in yt-dlp output
#: matches these markers.
_TRANSIENT_ERROR_MARKERS = ("aria2c exited with code 22", "HTTP Error 403:")
_TRANSIENT_RETRY_DELAY_SECONDS = 3.0


def _is_transient_error(error_text: str) -> bool:
    return any(marker in error_text for marker in _TRANSIENT_ERROR_MARKERS)


async def _run_command(
    command: list[str],
    cwd: Path | None = None,
    timeout: float | None = None,
    on_output: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[str, str]:
    """Thin wrapper around proc.run_command for yt-dlp invocations.

    One retry for transient CDN rejections, so a TikTok rate-limit window
    costs three seconds instead of a failed Request.
    """
    try:
        return await run_command(command, cwd=cwd, timeout=timeout, on_output=on_output)
    except RuntimeError as exc:
        if not _is_transient_error(str(exc)):
            raise RuntimeError(_friendly_error(str(exc))) from exc
        logger.warning("Transient download error, retrying once | error=%s", exc)
        await asyncio.sleep(_TRANSIENT_RETRY_DELAY_SECONDS)
        try:
            return await run_command(
                command, cwd=cwd, timeout=timeout, on_output=on_output
            )
        except RuntimeError as retry_exc:
            raise RuntimeError(_friendly_error(str(retry_exc))) from retry_exc


def _is_audio_only(format_note: str | None) -> bool:
    return bool(format_note and "audio only" in format_note.lower())


def _label_for_format(format_data: dict, index: int) -> str:
    format_note = (
        format_data.get("format_note")
        or format_data.get("format")
        or f"Format {index + 1}"
    )
    size = format_data.get("filesize") or format_data.get("filesize_approx") or 0
    ext = format_data.get("ext", "")
    return f"Video {format_note} {ext} {humanbytes(size)}".strip()


def _option_id(prefix: str, index: int) -> str:
    return f"{prefix}{index}"


async def probe_url(parsed_input: ParsedInput, settings: Settings) -> dict:
    command = _command_base(parsed_input, settings)
    command.extend(
        [
            "--no-playlist",
            "--allow-dynamic-mpd",
            "--dump-single-json",
            parsed_input.source_url,
        ]
    )
    logger.info("Probing source with yt-dlp | source=%s", safe_url_label(parsed_input.source_url))
    stdout, _ = await _run_command(command, timeout=settings.process_max_timeout)
    if "\n" in stdout:
        stdout = stdout.splitlines()[0]
    payload = json.loads(stdout)
    logger.info(
        "Probe complete | source=%s title=%s extractor=%s",
        safe_url_label(parsed_input.source_url),
        payload.get("title", "-"),
        payload.get("extractor_key", payload.get("extractor", "-")),
    )
    return payload


def build_quick_youtube_options() -> list[DownloadOption]:
    return [
        DownloadOption(
            option_id="quick_audio",
            label="Audio",
            send_type="audio",
        ),
        DownloadOption(
            option_id="quick_video",
            label="Video",
            send_type="video",
        ),
    ]


def build_ytdlp_options(info: dict) -> list[DownloadOption]:
    options: list[DownloadOption] = []
    formats = info.get("formats") or []
    for index, format_data in enumerate(formats):
        format_note = format_data.get("format_note") or format_data.get("format")
        if format_note and "dash" in format_note.lower():
            continue
        if _is_audio_only(format_note):
            continue
        ext = format_data.get("ext")
        format_id = format_data.get("format_id")
        if not ext or not format_id:
            continue
        options.append(
            DownloadOption(
                option_id=_option_id("fmt", len(options)),
                label=_label_for_format(format_data, index),
                send_type="video",
                format_id=str(format_id),
                file_ext=ext,
            )
        )

    if info.get("duration"):
        for quality in ("64k", "128k", "320k"):
            options.append(
                DownloadOption(
                    option_id=_option_id("audio", len(options)),
                    label=f"MP3 ({quality})",
                    send_type="audio",
                    file_ext="mp3",
                    audio_quality=quality,
                )
            )
    return options


def _pick_downloaded_file(work_dir: Path) -> Path:
    files = [
        path
        for path in work_dir.rglob("*")
        if path.is_file()
        and not path.name.endswith(".part")
        and path.suffix.lower() not in {".json", ".jpg", ".jpeg", ".png", ".webp"}
    ]
    if not files:
        discovered = sorted(
            str(path.relative_to(work_dir))
            for path in work_dir.rglob("*")
            if path.is_file()
        )
        logger.warning(
            "No downloaded media file found | work_dir=%s files=%s",
            work_dir,
            discovered,
        )
        raise RuntimeError("No file was downloaded")
    files.sort(key=lambda item: item.stat().st_mtime, reverse=True)
    return files[0]


def _caption_from_info(info: dict, fallback: str) -> str:
    # Sites truncate `title` (TikTok cuts it at ~80 chars with "..."), so
    # prefer the full description when they match up to the cut.
    title = info.get("title")
    description = info.get("description")
    if (
        isinstance(description, str)
        and title
        and str(title).rstrip("… ").endswith("...")
        and str(description).startswith(str(title).rstrip(".… "))
    ):
        title = description
    webpage = info.get("webpage_url")
    if title and webpage:
        return (
            f'<b><a href="{html.escape(str(webpage), quote=True)}">'
            f"{text.esc(str(title))}</a></b>"
        )
    return text.esc(str(title)) if title else fallback


async def download_quick_youtube(
    parsed_input: ParsedInput,
    option: DownloadOption,
    settings: Settings,
    work_dir: Path,
    status: StatusSurface | None = None,
) -> DownloadArtifact:
    info = await probe_url(parsed_input, settings)
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    command = _command_base(parsed_input, settings)
    output_template = str(work_dir / "%(title)s [%(id)s].%(ext)s")
    command.extend(["--newline", "--progress"])

    if option.option_id == "quick_audio":
        command.extend(
            [
                "-f",
                "bestaudio",
                "--no-playlist",
                "--extract-audio",
                "--audio-format",
                "mp3",
                "-o",
                output_template,
                parsed_input.source_url,
            ]
        )
        send_type = "audio"
    else:
        command.extend(
            [
                "-f",
                "best[ext=mp4]/best",
                "--no-playlist",
                "-o",
                output_template,
                parsed_input.source_url,
            ]
        )
        send_type = "video"

    logger.info(
        "Starting quick YouTube download | source=%s mode=%s work_dir=%s",
        safe_url_label(parsed_input.source_url),
        option.option_id,
        work_dir,
    )
    await _run_command(
        command,
        cwd=work_dir,
        timeout=settings.process_max_timeout,
        on_output=status.feed_line if status else None,
    )
    file_path = _pick_downloaded_file(work_dir)
    logger.info(
        "Quick YouTube download complete | file=%s bytes=%s send_type=%s",
        file_path.name,
        file_path.stat().st_size,
        send_type,
    )
    return DownloadArtifact(
        path=file_path,
        file_name=file_path.name,
        send_type=send_type,
        caption=_caption_from_info(info, file_path.stem),
        duration=int(info.get("duration") or 0) or None,
        width=info.get("width"),
        height=info.get("height"),
    )


def _auto_video_sort(max_height: int) -> str:
    """Sort formats by resolution capped at max_height. Sorting (not
    filtering) keeps portrait video at full quality: TikTok 1080x1920
    has height 1920, so a height<=1080 filter would drop it to 540p,
    while res is the short edge (1080) and sorts it to the top.
    """
    return f"res:{max_height},ext:mp4:m4a"


def _is_audio_source(info: dict) -> bool:
    formats = info.get("formats") or []
    if not formats:
        return info.get("vcodec") == "none"
    return all(format_data.get("vcodec") == "none" for format_data in formats)


async def download_best_quality(
    *,
    parsed_input: ParsedInput,
    settings: Settings,
    work_dir: Path,
    info: dict,
    status: StatusSurface | None = None,
) -> DownloadArtifact:
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    command = _command_base(parsed_input, settings)
    output_template = str(work_dir / "%(title)s [%(id)s].%(ext)s")
    command.extend(["--newline", "--progress"])
    audio_source = _is_audio_source(info) or is_youtube_music_url(
        parsed_input.source_url
    )

    if audio_source:
        command.extend(
            [
                "-f",
                "bestaudio",
                "--no-playlist",
                "--extract-audio",
                "--audio-format",
                "mp3",
                "--audio-quality",
                "192k",
                "-o",
                output_template,
                parsed_input.source_url,
            ]
        )
    else:
        video_sort = _auto_video_sort(settings.max_video_height)
        if is_tiktok_url(parsed_input.source_url):
            video_sort = f"vcodec:h264,{video_sort}"
        command.extend(
            [
                "-f",
                "bv*+ba/b",
                "-S",
                video_sort,
                "--embed-subs",
                "--no-playlist",
                "-o",
                output_template,
                parsed_input.source_url,
            ]
        )

    logger.info(
        "Starting auto best-quality download | source=%s audio=%s max_height=%s work_dir=%s",
        safe_url_label(parsed_input.source_url),
        audio_source,
        settings.max_video_height,
        work_dir,
    )
    await _run_command(
        command,
        cwd=work_dir,
        timeout=settings.process_max_timeout,
        on_output=status.feed_line if status else None,
    )
    file_path = _pick_downloaded_file(work_dir)
    send_type = (
        "audio"
        if audio_source
        else send_type_for_extension(file_path.suffix.lstrip(".").lower())
    )
    logger.info(
        "Auto best-quality download complete | file=%s bytes=%s send_type=%s",
        file_path.name,
        file_path.stat().st_size,
        send_type,
    )
    return DownloadArtifact(
        path=file_path,
        file_name=file_path.name,
        send_type=send_type,
        caption=_caption_from_info(info, file_path.stem),
        duration=int(info.get("duration") or 0) or None,
        width=info.get("width"),
        height=info.get("height"),
    )


async def download_selected_format(
    *,
    parsed_input: ParsedInput,
    option: DownloadOption,
    info: dict,
    settings: Settings,
    work_dir: Path,
    status: StatusSurface | None = None,
) -> DownloadArtifact:
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    command = _command_base(parsed_input, settings)
    output_template = str(work_dir / "%(title)s [%(id)s].%(ext)s")
    command.extend(["--newline", "--progress"])

    if option.audio_quality is not None:
        command.extend(
            [
                "--no-playlist",
                "--extract-audio",
                "--audio-format",
                option.file_ext or "mp3",
                "--audio-quality",
                option.audio_quality or "128k",
                "-o",
                output_template,
                parsed_input.source_url,
            ]
        )
        send_type = "audio"
    else:
        format_selector = option.format_id or "best"
        if is_probable_youtube_url(parsed_input.source_url):
            # YouTube splits video/audio: a video-only format plays silent
            # unless bestaudio is merged in.
            format_selector = f"{format_selector}+bestaudio/{format_selector}"
        else:
            # Progressive formats on other sites refuse merging; try the raw
            # format first, then a merged fallback.
            format_selector = f"{format_selector}/{format_selector}+bestaudio/best"
        command.extend(
            [
                "-f",
                format_selector,
                "--embed-subs",
                "--no-playlist",
                "-o",
                output_template,
                parsed_input.source_url,
            ]
        )
        send_type = option.send_type

    logger.info(
        "Starting yt-dlp format download | source=%s selector=%s send_type=%s work_dir=%s",
        safe_url_label(parsed_input.source_url),
        option.format_id or option.audio_quality or option.file_ext or "-",
        send_type,
        work_dir,
    )
    await _run_command(
        command,
        cwd=work_dir,
        timeout=settings.process_max_timeout,
        on_output=status.feed_line if status else None,
    )
    file_path = _pick_downloaded_file(work_dir)
    logger.info(
        "yt-dlp format download complete | file=%s bytes=%s send_type=%s",
        file_path.name,
        file_path.stat().st_size,
        send_type,
    )
    return DownloadArtifact(
        path=file_path,
        file_name=file_path.name,
        send_type=send_type,
        caption=_caption_from_info(info, file_path.stem),
        duration=int(info.get("duration") or 0) or None,
        width=info.get("width"),
        height=info.get("height"),
    )
