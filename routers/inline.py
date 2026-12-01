from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import cast

from aiogram import Bot, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    CallbackQuery,
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InlineQueryResultPhoto,
    InlineQueryResultUnion,
    InlineQueryResultVideo,
    InputRichMessage,
    InputRichMessageContent,
    InputTextMessageContent,
)

from config import Settings
from services import gallery_pager, pixiv, pixiv_flow
from services.delivery import inline_cached_results, rich_post_html
from services.gallery import (
    GalleryProbe,
    _gallery_friendly_error,
    plain_caption,
    probe_gallery,
    small_thumbnail_url,
    split_tweet_media,
    tweet_media_name,
)
from services.inline_flow import InlineTaskRegistry, run_inline_download
from services.mornye import audio_cache_key
from services.netguard import areject_private_target
from services.parsing import first_url_in, is_twitter_status_url, parse_user_input
from services.session import Session
from services.sources import VIDEO_EXTENSIONS, SourceKind, classify
from utils import text
from utils.callbacks import (
    GalleryDownloadCallback,
    GalleryNavCallback,
    InlineCancelCallback,
)
from utils.keyboards import gallery_keyboard, pixiv_page_keyboard
from utils.logging_config import safe_url_label
from utils.models import (
    InlineGalleryPayload,
    InlineMediaPayload,
    ParsedInput,
    PixivProfilePayload,
    RequestType,
)

router = Router(name="inline")
logger = logging.getLogger(__name__)

_inline_tasks = InlineTaskRegistry()





def _description_for() -> str:
    return "Download this link and send the media here."


#: Rejections that kill the whole answer because one result carries a URL
#: Telegram cannot fetch or render as that result type (e.g. an mp3 in a
#: photo result). Retrying the same list is hopeless; fall back to a
#: tappable article instead of leaving the client spinning.
_FALLBACK_ANSWER_ERRORS = ("EXTERNAL_MEDIA_NOT_SUPPORTED",)


async def _answer_results(
    query: InlineQuery, results: list, session: Session, parsed: ParsedInput
) -> None:
    """Answer with results, falling back to a single download article when
    Telegram rejects the whole list with an unsupported-external-media
    error; the article re-runs the probe ladder at tap time."""
    try:
        await query.answer(results, cache_time=0, is_personal=True)
    except TelegramAPIError as exc:
        if not any(marker in str(exc) for marker in _FALLBACK_ANSWER_ERRORS):
            raise
        logger.warning(
            "Inline results rejected by Telegram | user=%s error=%s",
            query.from_user.id,
            exc,
        )
        stored = session.request_store.open(
            RequestType.INLINE_MEDIA, parsed, payload=InlineMediaPayload(plan="url")
        )
        await query.answer(
            [
                InlineQueryResultArticle(
                    id=stored.token,
                    title=text.INLINE_TITLE,
                    description=_description_for(),
                    input_message_content=InputTextMessageContent(
                        message_text=text.PROCESSING
                    ),
                    reply_markup=_cancel_keyboard(stored.token),
                )
            ],
            cache_time=0,
            is_personal=True,
        )


def _probe_caption(file_dicts: list[dict], content: str | None, source_url: str) -> str:
    """Caption in the classic inline-bot format: source URL, then
    'author_nick : post content'. Uses plain_caption() so HTML-tagged
    content (pawchive <p>...</p>) is stripped; falls back to the
    extractor's 'username' (pawchive puts the author there)."""
    lines = [source_url]
    author = file_dicts[0].get("author") or {} if file_dicts else {}
    nick = (
        author.get("nick")
        or author.get("name")
        or author.get("nickname")
        or (file_dicts[0].get("username") if file_dicts else None)
    )
    nick = (nick or "").strip()
    body = plain_caption(content) or ""
    if nick and body:
        lines.append(f"{nick} : {body}")
    elif nick:
        lines.append(nick)
    elif body:
        lines.append(body)
    return "\n".join(lines)


def _cancel_keyboard(token: str) -> InlineKeyboardMarkup:
    """Keyboard with a single Cancel button. A keyboard is REQUIRED for
    Telegram to include inline_message_id in the chosen_inline_result
    update - without it the sent message cannot be edited into the
    media later."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Cancel",
                    callback_data=InlineCancelCallback(token=token).pack(),
                )
            ]
        ]
    )


def _inline_photo_results(file_dicts: list[dict], caption: str) -> list:
    """Photo results straight from gallery-dl probe data: Telegram itself
    fetches the twitter CDN images, so photos need no download step."""
    results: list = []
    photos, _ = split_tweet_media(file_dicts)
    for index, media in enumerate(photos, start=1):
        media_url = media.get("_url")
        if not media_url:
            continue
        results.append(
            InlineQueryResultPhoto(
                id=f"photo{index}",
                photo_url=media_url,
                thumbnail_url=small_thumbnail_url(media_url) or media_url,
                caption=caption if index == 1 else None,
            )
        )
    return results






def _poster_photo_result(
    token: str, poster_url: str, caption: str | None
) -> InlineQueryResultPhoto:
    """Inline result for a big video: its poster photo. A media message can
    be edited into the video later (editMessageMedia), unlike a text
    article - that edit is what used to fail silently."""
    return InlineQueryResultPhoto(
        id=token,
        photo_url=poster_url,
        thumbnail_url=small_thumbnail_url(poster_url) or poster_url,
        caption=(caption or None),
        reply_markup=_cancel_keyboard(token),
    )
async def _inline_video_results(
    file_dicts: list[dict],
    *,
    parsed: ParsedInput,
    session: Session,
    description: str,
    caption: str | None,
) -> list:
    """Small videos become real InlineQueryResultVideo results: Telegram's
    own fetcher pulls the CDN URL (works again since Oct 2026; verified by
    a live sendVideo-by-URL), so tapping posts the video instantly - no
    bot download, no edit, no DM. The URL fetcher caps around 20MB, so
    anything above the limit falls back to the poster-photo
    flow: the result is the video's poster image (a real media message),
    the background download swaps it for the video via editMessageMedia
    (media -> media edits are allowed; text -> media are NOT - that was
    the silent 'invalid message content specified' hang)."""
    results: list = []
    for media in file_dicts:
        if (media.get("extension") or "").lower() not in VIDEO_EXTENSIONS:
            continue
        url = media.get("_url")
        if not url:
            continue
        size = await gallery_pager.content_length(url, session.settings.http_proxy or None)
        if size is None or size <= gallery_pager.INLINE_VIDEO_MAX_BYTES:
            extension = (media.get("extension") or "mp4").lower()
            mime_type = "video/mp4" if extension != "webm" else "video/webm"
            results.append(
                InlineQueryResultVideo(
                    id=f"video{len(results) + 1}",
                    video_url=url,
                    mime_type=mime_type,
                    title="Video",  # required by the Bot API schema
                    thumbnail_url=url,
                    caption=(caption or None) if len(results) == 0 else None,
                )
            )
            continue
        # gallery-dl names twitter downloads per GALLERY_FILENAME_FORMAT;
        # that name identifies the tapped item among the downloaded
        # artifacts (probe order alone does not).
        preferred_name = tweet_media_name(media)
        poster = await gallery_pager.video_poster_url(parsed, session.settings)
        stored = session.request_store.open(
            RequestType.INLINE_MEDIA,
            parsed,
            payload=InlineMediaPayload(
                plan="gallery",
                preferred_name=preferred_name,
                poster_url=poster,
                file_dicts=file_dicts,
            ),
        )
        token = stored.token
        results.append(
            _poster_photo_result(
                token,
                poster,
                caption if len(results) == 0 else None,
            )
            if poster
            else InlineQueryResultArticle(
                id=token,
                title=f"Video {len(results) + 1}",
                description=description[:120],
                input_message_content=InputTextMessageContent(
                    message_text=text.PROCESSING
                ),
                reply_markup=_cancel_keyboard(token),
            )
        )
    return results


def _rich_results(
    full_caption: str, photo_urls: list[str]
) -> list[InlineQueryResultArticle]:
    """Rich results for posts that overflow the 1024-character caption limit
    of photo results: one message with the images and the complete text."""
    if not photo_urls or len(full_caption) <= text.CAPTION_LIMIT:
        return []
    return [
        InlineQueryResultArticle(
            id="rich",
            title="Full post",
            description=full_caption[:120],
            input_message_content=InputRichMessageContent(
                rich_message=InputRichMessage(
                    html=rich_post_html(photo_urls, text.esc(full_caption))
                )
            ),
        )
    ]



async def _error_article(message: str) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id="error",
        title="Cannot download",
        description=message[:120],
        # Bot parse mode is HTML; error strings carry raw text (PIXIV
        # "artworks/<id>", gallery-dl messages) that once killed the answer.
        input_message_content=InputTextMessageContent(
            message_text=text.esc(message)
        ),
    )



def _pixiv_work_result(store, work: pixiv.PixivWork) -> InlineQueryResultArticle:
    """One Work as a tap-to-download article: Telegram cannot fetch its cover
    (i.pximg.net answers 403 without a Referer), so no photo result."""
    stored = store.open(
        RequestType.INLINE_MEDIA,
        ParsedInput(source_url=work.url),
        payload=InlineMediaPayload(plan="gallery"),
    )
    return InlineQueryResultArticle(
        id=stored.token,
        title=(work.title or work.work_id)[:64],
        description=f"{work.artist} · {work.pages} p."[:120],
        input_message_content=InputTextMessageContent(message_text=text.PROCESSING),
        reply_markup=_cancel_keyboard(stored.token),
    )


async def _pixiv_profile_results(
    store, settings: Settings, parsed: ParsedInput
) -> list[InlineQueryResultUnion]:
    user_id = await pixiv.resolve_profile_user_id(parsed.source_url, settings)
    works, next_offset = await pixiv.user_works(settings, user_id, 0)
    taken = pixiv.page_works(works)
    if not taken:
        raise pixiv.PixivError(text.PIXIV_NO_WORKS)
    payload = PixivProfilePayload(
        user_id=user_id,
        user_name=taken[0].artist,
        offsets=[0, len(taken)],
        more=[next_offset is not None or len(taken) < len(works), True],
    )
    stored = store.open(RequestType.PIXIV_PROFILE, parsed, payload=payload)
    results: list[InlineQueryResultUnion] = [
        _pixiv_work_result(store, work) for work in taken
    ]
    results.append(
        InlineQueryResultArticle(
            id=f"pxv:{stored.token}",
            title=text.PIXIV_INLINE_NEXT,
            description=f"{len(taken)} work(s) on this page",
            input_message_content=InputTextMessageContent(
                message_text=pixiv_flow.page_text(payload, 0, taken, escape=False),
                parse_mode=None,
            ),
            reply_markup=pixiv_page_keyboard(
                token=stored.token,
                page=0,
                download_label=text.PIXIV_DOWNLOAD_PAGE_SHORT,
                has_next=payload.more[0],
                works=pixiv_flow.work_labels(0, taken),
            ),
        )
    )
    return results


async def _answer_pixiv(
    query: InlineQuery, parsed: ParsedInput, session: Session
) -> bool:
    """Pixiv results: tap-to-download articles, never URL photos."""
    settings = session.settings
    kind = pixiv.pixiv_kind(parsed.source_url)
    if kind is None:
        return False
    if kind == "work" and not pixiv.credentials_available(settings):
        await query.answer(
            [await _error_article(text.PIXIV_NOT_CONFIGURED)],
            cache_time=0,
            is_personal=True,
        )
        return True
    if kind == "unsupported":
        await query.answer(
            [await _error_article(text.PIXIV_UNSUPPORTED)],
            cache_time=0,
            is_personal=True,
        )
        return True
    try:
        if kind == "work":
            identifier = pixiv.work_id(parsed.source_url)
            if not identifier:
                raise pixiv.PixivError(text.PIXIV_UNSUPPORTED)
            results: list[InlineQueryResultUnion] = [
                _pixiv_work_result(
                    session.request_store,
                    await pixiv.work(settings, identifier),
                )
            ]
        else:
            results = await _pixiv_profile_results(
                session.request_store, settings, parsed
            )
    except Exception as exc:  # noqa: BLE001 - user-facing boundary
        logger.info(
            "Pixiv inline lookup failed | user=%s source=%s error=%s",
            query.from_user.id,
            safe_url_label(parsed.source_url),
            exc,
        )
        await query.answer(
            [await _error_article(pixiv.friendly_error(exc))],
            cache_time=0,
            is_personal=True,
        )
        return True
    await query.answer(results, cache_time=0, is_personal=True)
    return True


async def _reject_private(query: InlineQuery, parsed: ParsedInput) -> bool:
    """SSRF gate: answer with an error article when the target is private.
    Returns True when the caller must stop (the query is answered)."""
    try:
        await areject_private_target(parsed.source_url)
    except ValueError:
        await query.answer(
            [await _error_article("This link points at a private network address.")],
            cache_time=1,
        )
        return True
    return False


async def _answer_twitter_media(
    query: InlineQuery,
    parsed: ParsedInput,
    session: Session,
    probe: GalleryProbe,
    photos: list[dict],
) -> bool:
    """Twitter status: photos stay instant CDN results (Telegram fetches
    pbs.twimg.com itself); with >=2 media of any kind the first result is
    a mixed Gallery Pager (photos and videos in tweet order). Small videos
    are ``video:`` pages (Telegram's URL fetcher takes video.twimg.com up
    to ~20 MB), big ones poster pages the proactive download swaps for the
    real video by file_id."""
    request_store = session.request_store
    full_caption = _probe_caption(
        probe.file_dicts, probe.content, parsed.source_url
    )
    # InlineQueryResult captions follow the bot's HTML parse mode (a raw
    # "<" in tweet text once killed the whole answerInlineQuery); pager
    # payloads keep the raw text (nav edits send parse_mode=None).
    caption = text.esc_caption(full_caption)
    raw_caption = full_caption[: text.CAPTION_LIMIT]
    body = plain_caption(probe.content) or ""
    results: list = []
    gallery_photos = [m["_url"] for m in photos if m.get("_url")]
    pages, media_indices = await gallery_pager.pager_pages(probe.file_dicts, parsed, session)
    results.extend(_rich_results(full_caption, gallery_photos))
    if len(pages) >= 2:
        stored = request_store.open(
            RequestType.INLINE_GALLERY,
            parsed,
            payload=InlineGalleryPayload(
                photos=pages,
                caption=raw_caption,
                file_dicts=probe.file_dicts,
                page_media_index=media_indices,
            ),
        )
        token = stored.token
        results.append(gallery_pager.gallery_result(token, pages, caption))
    results.extend(_inline_photo_results(probe.file_dicts, caption))
    results.extend(
        await _inline_video_results(
            probe.file_dicts,
            parsed=parsed,
            session=session,
            description=body or _description_for(),
            caption=caption,
        )
    )
    if results:
        await _answer_results(query, results, session, parsed)
        return True
    await query.answer(
        [await _error_article("No media found in this tweet")],
        cache_time=0,
        is_personal=True,
    )
    return True



async def _answer_gallery_media(
    query: InlineQuery,
    parsed: ParsedInput,
    session: Session,
) -> bool:
    """Answer with gallery-dl CDN results. Returns False when the caller
    should fall through to the generic token-article path."""
    if await _reject_private(query, parsed):
        return True
    settings = session.settings
    request_store = session.request_store
    probe = await probe_gallery(parsed, settings)
    logger.info(
        "Inline gallery probe | user=%s source=%s files=%s error=%s",
        query.from_user.id,
        safe_url_label(parsed.source_url),
        len(probe.file_dicts),
        (probe.error or "-")[:120],
    )
    twitter = is_twitter_status_url(parsed.source_url)
    body = plain_caption(probe.content)
    if twitter and not probe.error and not probe.file_dicts and body:
        chunks = text.split_message(body)
        await query.answer(
            [
                InlineQueryResultArticle(
                    id=f"text:{index}",
                    title="Post text" if len(chunks) == 1 else f"Post text {index + 1}/{len(chunks)}",
                    description=chunk[:120],
                    input_message_content=InputTextMessageContent(
                        message_text=chunk,
                        parse_mode=None,
                    ),
                )
                for index, chunk in enumerate(chunks)
            ],
            cache_time=0,
            is_personal=True,
        )
        return True
    if probe.error or not probe.file_dicts:
        if twitter and probe.error and "Unsupported URL" not in probe.error:
            friendly = _gallery_friendly_error(probe.error, bool(settings.twitter_cookies))
            await query.answer(
                [await _error_article(friendly)], cache_time=0, is_personal=True
            )
            return True
        return False
    photos, _ = split_tweet_media(probe.file_dicts)
    if twitter:
        return await _answer_twitter_media(query, parsed, session, probe, photos)
    preview_urls = [
        (small_thumbnail_url(m["_url"]) or m["_url"])
        for m in photos
        if m.get("_url")
    ]
    if not preview_urls:
        return False  # videos/attachments only - generic article path
    full_caption = _probe_caption(probe.file_dicts, probe.content, parsed.source_url)
    # Result captions follow the bot's HTML parse mode; the pager payload
    # keeps the raw text (nav edits send parse_mode=None).
    caption = text.esc_caption(full_caption)
    raw_caption = full_caption[: text.CAPTION_LIMIT]
    results: list = []
    results.extend(_rich_results(full_caption, preview_urls))
    if len(preview_urls) >= 2:
        # Preview pager over thumbnails (Telegram CAN fetch the thumbnail
        # CDN even when the full files sit behind DDoS-Guard).
        stored = request_store.open(
            RequestType.INLINE_GALLERY,
            parsed,
            payload=InlineGalleryPayload(
                photos=preview_urls,
                caption=raw_caption,
                file_dicts=probe.file_dicts,
            ),
        )
        token = stored.token
        results.append(gallery_pager.gallery_result(token, preview_urls, caption))
    for index, preview in enumerate(preview_urls):
        # result_id = token -> chosen_inline_result starts the background
        # download that swaps the small preview for the full-size file.
        # preferred_index puts the tapped photo into the message, the
        # remaining files go to the DM spillover.
        stored = request_store.open(
            RequestType.INLINE_MEDIA,
            parsed,
            payload=InlineMediaPayload(
                plan="gallery",
                preferred_index=index,
                file_dicts=probe.file_dicts,
            ),
        )
        token = stored.token
        results.append(
            InlineQueryResultPhoto(
                id=token,
                photo_url=preview,
                thumbnail_url=preview,
                caption=caption if index == 0 else None,
                reply_markup=_cancel_keyboard(token),
            )
        )
    await _answer_results(query, results, session, parsed)
    return True


@router.inline_query()
async def inline_query_handler(  # noqa: C901
    query: InlineQuery,
    session: Session,
) -> None:
    request_store = session.request_store
    media_cache = session.media_cache
    mornye = session.mornye
    raw = (query.query or "").strip()
    if not raw:
        await query.answer(
            [
                InlineQueryResultArticle(
                    id="help",
                    title="Send me a link",
                    description="Type a URL after the bot name to download it.",
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            "Send me a direct link, a Twitter/X status URL, "
                            "or any supported media URL — I will download it "
                            "and send the media back."
                        ),
                    ),
                )
            ],
            cache_time=0,
            is_personal=True,
        )
        return

    if "http://" not in raw and "https://" not in raw:
        # Text queries: a bare return leaves the client spinner running.
        await query.answer([], cache_time=1)
        return

    # Users often paste a whole message (URL + caption text); extract the
    # first URL from it instead of treating everything as one URL.
    raw = first_url_in(raw) or raw
    try:
        parsed = parse_user_input(raw)
    except ValueError:
        logger.info("Inline query ignored (no URL) | user=%s", query.from_user.id)
        return
    source = classify(parsed)

    preferences = session.preferences(query.from_user.id)
    cache_key = audio_cache_key(
        parsed.source_url, preferences.audio_quality, preferences.audio_format
    )
    cached = media_cache.get(cache_key)
    if cached:
        results = inline_cached_results(cached)
        if results:
            cached_photos = [entry for entry in cached if entry.send_type == "photo"]
            if len(cached_photos) >= 2:
                # Same pager as the fresh-probe path, but over cached
                # file_ids (edit_message_media accepts file_id media).
                raw_caption = (cached_photos[0].caption or "")[: text.CAPTION_LIMIT]
                caption = (
                    raw_caption
                    if parsed.source_url in raw_caption
                    else (f"{parsed.source_url}\n{raw_caption}" if raw_caption else parsed.source_url)
                )[: text.CAPTION_LIMIT]
                stored = request_store.open(
                    RequestType.INLINE_GALLERY,
                    parsed,
                    payload=InlineGalleryPayload(
                        photos=[entry.file_id for entry in cached_photos],
                        caption=caption,
                    ),
                )
                token = stored.token
                results.insert(
                    0,
                    InlineQueryResultCachedPhoto(
                        id=f"gallery:{token}",
                        photo_file_id=cached_photos[0].file_id,
                        caption=caption,
                        reply_markup=gallery_keyboard(
                            token=token, count=len(cached_photos), index=0
                        ),
                    ),
                )
            await query.answer(results, cache_time=0, is_personal=True)
            return

    if (
        source.kind is SourceKind.IMAGE
        and not source.is_twitter
        and not pixiv.is_pixiv_image_url(parsed.source_url)
    ):
        await query.answer(
            [
                InlineQueryResultPhoto(
                    id="photo",
                    photo_url=parsed.source_url,
                    thumbnail_url=parsed.source_url,
                )
            ],
            cache_time=300,
        )
        return

    if mornye and mornye.enabled and source.kind is SourceKind.MUSIC:
        try:
            target = await mornye.resolve_url(parsed.source_url)
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "Inline spotify resolve failed | user=%s source=%s error=%s",
                query.from_user.id,
                safe_url_label(parsed.source_url),
                exc,
            )
            await query.answer(
                [await _error_article(text.INLINE_FAILED)], cache_time=0
            )
            return
        title = target.name
        description = (
            "Music track — tap to download"
            if target.kind == "track"
            else f"Music {target.kind} — {len(target.tracks)} track(s), tap to download"
        )
        stored = request_store.open(
            RequestType.INLINE_MEDIA,
            parsed,
            payload=InlineMediaPayload(plan="music"),
        )
        token = stored.token
        await query.answer(
            [
                InlineQueryResultArticle(
                    id=token,
                    title=title,
                    description=description,
                    thumbnail_url=target.cover_url or None,
                    input_message_content=InputTextMessageContent(
                        message_text=text.PROCESSING,
                    ),
                    reply_markup=_cancel_keyboard(token),
                )
            ],
            cache_time=0,
            is_personal=True,
        )
        return

    if await _answer_pixiv(query, parsed, session):
        return

    if await _answer_gallery_media(query, parsed, session):
        return

    # result_id doubles as the request token: ChosenInlineResult carries it back
    stored = request_store.open(
        RequestType.INLINE_MEDIA,
        parsed,
        payload=InlineMediaPayload(plan="url"),
    )
    token = stored.token
    logger.info(
        "Prepared inline request | user=%s token=%s source=%s",
        query.from_user.id,
        token,
        safe_url_label(parsed.source_url),
    )
    await query.answer(
        [
            InlineQueryResultArticle(
                id=token,
                title=text.INLINE_TITLE,
                description=_description_for(),
                input_message_content=InputTextMessageContent(
                    message_text=text.PROCESSING,
                ),
                reply_markup=_cancel_keyboard(token),
            )
        ],
        cache_time=0,
        is_personal=True,
    )


def _result_needs_no_download(token: str) -> bool:
    """True for ready results that must never start a background download."""
    return token in {"help", "rich"} or token.startswith(
        ("cached", "gallery:", "video", "text:", "pxv:")
    )


@router.chosen_inline_result()
async def inline_chosen_handler(
    chosen: ChosenInlineResult,
    session: Session,
) -> None:
    token = chosen.result_id
    inline_message_id = chosen.inline_message_id
    if not inline_message_id or _result_needs_no_download(token):
        if token.startswith("gallery:"):
            # aiogram binds a bot to every dispatched update. The prefetch
            # downloads big videos and delivers them to the user's DM while
            # the chosen-result update returns immediately.
            asyncio.create_task(
                gallery_pager.prefetch_pager_videos(
                    session,
                    cast(Bot, chosen.bot),
                    token.removeprefix("gallery:"),
                    chosen.from_user.id,
                )
            )
        return

    # aiogram binds a bot to every dispatched update.
    bot = cast(Bot, chosen.bot)
    try:
        stored = session.request_store.load(token)
    except ValueError:
        stored = None  # forged callback data
    if not stored:
        logger.warning(
            "Expired inline request | user=%s token=%s", chosen.from_user.id, token
        )
        with contextlib.suppress(TelegramAPIError):
            await bot.edit_message_text(
                inline_message_id=inline_message_id,
                text=text.REQUEST_EXPIRED,
            )
        return

    task = asyncio.create_task(
        run_inline_download(
            session,
            bot=bot,
            user_id=chosen.from_user.id,
            inline_message_id=inline_message_id,
            stored=stored,
        )
    )
    _inline_tasks.start(token, task)


@router.callback_query(InlineCancelCallback.filter())
async def inline_cancel_callback(
    query: CallbackQuery,
    callback_data: InlineCancelCallback,
    session: Session,
) -> None:
    request_store = session.request_store
    token = callback_data.token
    task = _inline_tasks.cancel(token)
    if task:
        logger.info("Inline request cancelled | user=%s token=%s", query.from_user.id, token)
        message_text = "Cancelled."
    else:
        message_text = "Nothing to cancel."

    if query.inline_message_id:
        # aiogram binds a bot to every dispatched update.
        bot = cast(Bot, query.bot)
        with contextlib.suppress(TelegramAPIError):
            await bot.edit_message_text(
                inline_message_id=query.inline_message_id,
                text=message_text,
            )
    request_store.delete(token)
    await query.answer()


@router.callback_query(GalleryDownloadCallback.filter())
async def gallery_download_callback(
    query: CallbackQuery,
    callback_data: GalleryDownloadCallback,
    session: Session,
) -> None:
    """Download button on a video pager page: the full inline download with
    that page's media as the tapped item; the rest goes to Overflow DM."""
    if not query.inline_message_id:
        await query.answer("This gallery is expired. Send the link again.")
        return
    try:
        pager = session.request_store.load(callback_data.token)
    except ValueError:
        pager = None  # forged callback data
    if pager is None or not isinstance(pager.payload, InlineGalleryPayload):
        await query.answer("This gallery is expired. Send the link again.")
        return
    preferred_name = None
    media = pager.payload.page_media_dict(callback_data.index)
    if media:
        preferred_name = tweet_media_name(media)
    stored = session.request_store.open(
        RequestType.INLINE_MEDIA,
        pager.parsed_input,
        payload=InlineMediaPayload(
            plan="gallery",
            preferred_name=preferred_name,
            file_dicts=pager.payload.file_dicts,
        ),
    )
    task = asyncio.create_task(
        run_inline_download(
            session,
            bot=cast(Bot, query.bot),
            user_id=query.from_user.id,
            inline_message_id=query.inline_message_id,
            stored=stored,
            caption_status=True,
        )
    )
    _inline_tasks.start(stored.token, task)
    await query.answer()





@router.callback_query(GalleryNavCallback.filter())
async def gallery_nav_callback(
    query: CallbackQuery,
    callback_data: GalleryNavCallback,
    session: Session,
) -> None:
    request_store = session.request_store
    try:
        stored = request_store.load(callback_data.token)
    except ValueError:
        stored = None  # forged callback data
    payload = (
        stored.payload
        if stored is not None
        and isinstance(stored.payload, InlineGalleryPayload)
        else None
    )
    if stored is None or payload is None or not query.inline_message_id:
        await query.answer("This gallery is expired. Send the link again.")
        return
    photos = payload.photos
    index = callback_data.index % len(photos)
    # aiogram binds a bot to every dispatched update.
    bot = cast(Bot, query.bot)
    caption = payload.caption
    try:
        await bot.edit_message_media(
            inline_message_id=query.inline_message_id,
            media=gallery_pager.page_input_media(payload, index, caption),
            reply_markup=gallery_keyboard(
                token=callback_data.token,
                count=len(photos),
                index=index,
                video_page=payload.page_has_download(index),
            ),
        )
        await query.answer()
        return
    except TelegramAPIError as exc:
        # The URL edit needs the Bot API server itself to download the CDN
        # file; a local Bot API server behind a restricted network cannot.
        # Fallback: the bot downloads the page itself (its proxy works),
        # uploads it, and every later page edit reuses the Telegram file_id.
        logger.warning(
            "Gallery page URL edit failed | user=%s token=%s error=%s",
            query.from_user.id,
            callback_data.token,
            exc,
        )
    file_id = await gallery_pager.upload_gallery_page(
        session, bot, query.from_user.id, stored, index
    )
    if file_id is None:
        await query.answer("Failed to update the gallery.")
        return
    with contextlib.suppress(TelegramAPIError):
        await bot.edit_message_media(
            inline_message_id=query.inline_message_id,
            media=gallery_pager.page_input_media(payload, index, caption, media=file_id),
            reply_markup=gallery_keyboard(
                token=callback_data.token,
                count=len(photos),
                index=index,
                video_page=payload.page_has_download(index),
            ),
        )
    await query.answer()


