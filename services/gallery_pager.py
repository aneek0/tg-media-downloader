"""Gallery Pager: the swipeable inline result for one post's media.

Owns everything about pager pages except the Telegram query/callback
adapters in routers/inline.py: page building from the gallery probe
(:func:`pager_pages`), the first-page result (:func:`gallery_result`),
the page edit entry (:func:`page_input_media`), the upload fallback for
pages Telegram cannot fetch by URL (:func:`upload_gallery_page`), the
proactive big-video download (:func:`prefetch_pager_videos`), and the
downloaded artifact a page addresses (:func:`artifact_for_page`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
from datetime import datetime

import aiohttp
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    FSInputFile,
    InlineQueryResultMpeg4Gif,
    InlineQueryResultPhoto,
    InputMediaPhoto,
    InputMediaVideo,
)

from config import Settings
from services.delivery import DirectDelivery
from services.direct_downloads import download_http_file
from services.gallery import download_gallery_media, small_thumbnail_url, tweet_media_name
from services.parsing import is_twitter_status_url
from services.session import Session
from services.sources import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS
from services.status import StatusSurface
from services.ytdlp import probe_url
from utils.keyboards import gallery_keyboard
from utils.models import (
    DownloadArtifact,
    InlineGalleryPayload,
    ParsedInput,
    StoredRequest,
)

logger = logging.getLogger(__name__)

_INLINE_VIDEO_MAX_BYTES = INLINE_VIDEO_MAX_BYTES = 16 * 1024 * 1024  # Telegram's URL-fetcher limit (~20MB, keep margin)


async def content_length(url: str, proxy: str | None = None) -> int | None:
    """Content-Length of a media URL, or None when unreachable."""
    try:
        async with aiohttp.ClientSession() as session, session.head(
            url,
            allow_redirects=True,
            proxy=proxy,
            timeout=aiohttp.ClientTimeout(total=5),
        ) as response:
            if response.status != 200:
                return None
            return response.content_length
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None


async def video_poster_url(parsed: ParsedInput, settings: Settings) -> str | None:
    """Poster/thumbnail image URL for a video page (yt-dlp probe), or None.
    Telegram fetches pbs.twimg.com posters itself, so the inline result
    can be a real photo message that later edits into the video."""
    if not is_twitter_status_url(parsed.source_url):
        return None
    try:
        info = await probe_url(parsed, settings)
    except (RuntimeError, ValueError):
        return None
    poster = info.get("thumbnail")
    return poster if isinstance(poster, str) and poster.startswith("http") else None


async def pager_pages(
    file_dicts: list[dict], parsed: ParsedInput, session: Session
) -> tuple[list[str], list[int]]:
    """Pager pages in tweet order (probe order) plus the probe index each
    page addresses: photos as CDN URLs, small videos as ``video:`` URL
    pages, big videos as poster pages until the proactive download swaps
    them. A big video with no poster is dropped from the pager (its
    individual poster result remains)."""
    pages: list[str] = []
    media_indices: list[int] = []
    for index, media in enumerate(file_dicts):
        extension = (media.get("extension") or "").lower()
        url = media.get("_url")
        if extension in AUDIO_EXTENSIONS or not url:
            continue
        if extension in VIDEO_EXTENSIONS:
            size = await content_length(url, session.settings.http_proxy or None)
            # None = the HEAD probe itself failed (blocked/unreachable);
            # still make it a video page - Telegram Fetch decides at edit
            # time, and the poster fallback covers a failed edit.
            if size is None or size <= _INLINE_VIDEO_MAX_BYTES:
                pages.append(f"video:{url}")
            else:
                poster = await video_poster_url(parsed, session.settings)
                if not poster:
                    continue
                pages.append(f"poster:{poster}")
        else:
            pages.append(url)
        media_indices.append(index)
    return pages, media_indices


def gallery_result(token: str, pages: list[str], caption: str | None):
    """Gallery Pager: first page + a 'prev/next' keyboard. The keyboard
    forces Telegram to include inline_message_id, which the navigation
    callback needs to edit the message media.

    A video first page must ship as an mpeg4-gif result: a photo result
    built from an mp4 URL renders as a still, and the video only appears
    after the first ◀/▶ flip (a media edit). mpeg4-gif autoplays."""
    first = pages[0].removeprefix("video:").removeprefix("poster:")
    if pages[0].startswith("video:"):
        return InlineQueryResultMpeg4Gif(
            id=f"gallery:{token}",
            mpeg4_url=first,
            thumbnail_url=small_thumbnail_url(first) or first,
            caption=caption,
            reply_markup=gallery_keyboard(
                token=token, count=len(pages), index=0, video_page=True
            ),
        )
    return InlineQueryResultPhoto(
        id=f"gallery:{token}",
        photo_url=first,
        thumbnail_url=small_thumbnail_url(first) or first,
        caption=caption,
        reply_markup=gallery_keyboard(
            token=token,
            count=len(pages),
            index=0,
            video_page=pages[0].startswith(("video:", "poster:")),
        ),
    )


def page_input_media(
    payload: InlineGalleryPayload,
    index: int,
    caption: str | None,
    *,
    media: str | None = None,
) -> InputMediaPhoto | InputMediaVideo:
    """The edit_message_media entry for one pager page: photo or video.
    ``media`` overrides the payload URL (an uploaded file_id fallback)."""
    url = media if media is not None else payload.page_media(index)
    if payload.page_send_type(index) == "video":
        return InputMediaVideo(
            media=url, caption=caption, parse_mode=None, supports_streaming=True
        )
    return InputMediaPhoto(media=url, caption=caption, parse_mode=None)


async def prefetch_pager_videos(
    session: Session, bot: Bot, token: str, user_id: int
) -> None:
    """Chosen Gallery Pager: download the tweet's big videos proactively.

    A big video's pager page is only a ``poster:`` page; the bot downloads
    the video, delivers it to the user's DM (the copy stays — it is real
    delivery), and swaps the page to the returned file_id so navigation
    shows the video instantly. Small videos are ``video:`` URL pages and
    photos Telegram fetches itself; both are skipped."""
    stored = session.request_store.load(token)
    if stored is None or not isinstance(stored.payload, InlineGalleryPayload):
        return
    payload = stored.payload
    big = [
        index
        for index, page in enumerate(payload.photos)
        if page.startswith("poster:")
    ]
    for index in big:
        file_id = await _pager_video_file_id(session, bot, user_id, stored, index)
        if file_id is None:
            return  # DM refused (user never started the bot): nothing to swap
        payload.set_page_file_id(index, file_id, as_video=True)
        session.request_store.update_payload(stored, payload)


def artifact_for_page(
    artifacts: list[DownloadArtifact],
    payload: InlineGalleryPayload,
    index: int,
) -> DownloadArtifact | None:
    """The downloaded artifact a pager page addresses: by the twitter
    download name gallery-dl will produce (probe order != artifact order in
    mixed albums), falling back to the probe-order position."""
    media = payload.page_media_dict(index)
    if media:
        expected = tweet_media_name(media)
        if expected:
            for artifact in artifacts:
                if artifact.file_name == expected:
                    return artifact
    media_index = (
        payload.page_media_index[index]
        if index < len(payload.page_media_index)
        else 0
    )
    return artifacts[media_index] if media_index < len(artifacts) else None


async def _pager_video_file_id(
    session: Session,
    bot: Bot,
    user_id: int,
    stored: StoredRequest,
    index: int,
) -> str | None:
    """Download one pager video and deliver it to the user's DM, keeping the
    copy; returns its file_id, or None when delivery is impossible."""
    payload = stored.payload
    if not isinstance(payload, InlineGalleryPayload):
        return None
    work_dir = session.request_store.work_directory(stored.token)
    status = StatusSurface(lambda message: _async_none(), name="")
    try:
        artifacts = await download_gallery_media(
            parsed_input=stored.parsed_input,
            settings=session.settings,
            work_dir=work_dir,
            status=status,
            download_limiter=session.gallery_download_limiter,
            file_dicts=payload.file_dicts,
        )
        artifact = artifact_for_page(artifacts, payload, index)
        if artifact is None:
            return None
        sent = await DirectDelivery(bot, user_id).deliver(
            [artifact], started_at=datetime.now()
        )
        if not sent:
            return None
    except (TelegramAPIError, RuntimeError, OSError) as exc:
        logger.warning(
            "Pager video prefetch failed | user=%s token=%s page=%s error=%s",
            user_id,
            stored.token,
            index,
            exc,
        )
        return None
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    return sent[0].file_id


async def upload_gallery_page(
    session: Session,
    bot: Bot,
    user_id: int,
    stored: StoredRequest,
    index: int,
) -> str | None:
    """Telegram file_id for one gallery page, uploading it when needed.

    The URL edit failed, so the file must come from the bot itself: download
    it through the bot's proxy, upload it into the tapper's DM, delete the
    copy, and cache the returned file_id in the payload (an inline edit
    cannot upload, and every later page must not re-download)."""
    payload = stored.payload
    if not isinstance(payload, InlineGalleryPayload):
        return None
    if index >= len(payload.photos):
        return None
    url = payload.page_media(index)
    if url.startswith("file_id:"):
        return url.removeprefix("file_id:")
    if not url.startswith("http"):
        return url  # already a Telegram file_id from the cached path
    settings = session.settings
    work_dir = session.request_store.work_directory(stored.token)
    status = StatusSurface(lambda message: _async_none(), name="")
    try:
        timeout = aiohttp.ClientTimeout(total=settings.process_max_timeout)
        async with aiohttp.ClientSession(timeout=timeout) as client:
            path = await download_http_file(
                session=client,
                url=url,
                headers=None,
                proxy=settings.http_proxy or None,
                work_dir=work_dir,
                file_name=f"page-{index}",
                file_ext=None,
                send_type=payload.page_send_type(index),
                status=status,
                settings=settings,
            )
        if payload.page_send_type(index) == "video":
            sent = await bot.send_video(chat_id=user_id, video=FSInputFile(path))
        else:
            sent = await bot.send_photo(chat_id=user_id, photo=FSInputFile(path))
    except (TelegramAPIError, aiohttp.ClientError, OSError, RuntimeError) as exc:
        logger.warning(
            "Gallery page upload failed | user=%s token=%s error=%s",
            user_id,
            stored.token,
            exc,
        )
        return None
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    file_id = (
        sent.video.file_id
        if payload.page_send_type(index) == "video" and sent.video
        else (sent.photo[-1].file_id if sent.photo else None)
    )
    if not file_id:
        return None
    with contextlib.suppress(TelegramAPIError):
        await bot.delete_message(chat_id=user_id, message_id=sent.message_id)
    payload.set_page_file_id(
        index, file_id, as_video=payload.page_send_type(index) == "video"
    )
    session.request_store.update_payload(stored, payload)
    return file_id


async def _async_none() -> None:
    return None
