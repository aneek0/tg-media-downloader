"""Gallery Pager tests: navigation, page upload fallback, video prefetch,
and the video page download button. The pager machinery lives in
services/gallery_pager.py; the Telegram adapters stay in routers/inline.py."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InputMediaPhoto, InputMediaVideo

from routers.inline import (
    gallery_download_callback,
    gallery_nav_callback,
    inline_chosen_handler,
)
from services.request_store import RequestStore
from tests.conftest import make_session, make_settings
from utils.callbacks import GalleryDownloadCallback, GalleryNavCallback
from utils.models import CachedMedia, DownloadArtifact, ParsedInput, StoredRequest


@pytest.mark.asyncio
async def test_gallery_nav_callback_edits_media(tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    stored = StoredRequest(
        token="bf06ecb9cc",
        request_type="inline_gallery",
        parsed_input=ParsedInput(source_url="https://x.com/a/status/1"),
        options=[],
        info={
            "photos": [
                "https://video.example/1.jpg",
                "https://video.example/2.jpg",
                "https://video.example/3.jpg",
            ],
            "caption": "cap",
        },
    )
    store.save(stored)

    query = SimpleNamespace(
        inline_message_id="im1",
        from_user=SimpleNamespace(id=99),
        bot=SimpleNamespace(edit_message_media=AsyncMock()),
        answer=AsyncMock(),
    )

    await gallery_nav_callback(
        query, GalleryNavCallback(token="bf06ecb9cc", index=1),
        make_session(settings, store),
    )

    edit = query.bot.edit_message_media
    edit.assert_awaited_once()
    kwargs = edit.await_args.kwargs
    assert kwargs["inline_message_id"] == "im1"
    media = kwargs["media"]
    assert isinstance(media, InputMediaPhoto)
    assert media.media == "https://video.example/2.jpg"
    assert media.caption == "cap"
    assert media.parse_mode is None
    row = kwargs["reply_markup"].inline_keyboard[0]
    assert [button.callback_data for button in row] == ["gnav:bf06ecb9cc:0", "gnav:bf06ecb9cc:2"]
    query.answer.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_gallery_nav_callback_expired_token_answers_toast(tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    query = SimpleNamespace(
        inline_message_id="im1",
        from_user=SimpleNamespace(id=99),
        bot=SimpleNamespace(edit_message_media=AsyncMock()),
        answer=AsyncMock(),
    )

    await gallery_nav_callback(
        query, GalleryNavCallback(token="0123456789", index=1),
        make_session(settings, store),
    )

    query.bot.edit_message_media.assert_not_awaited()
    query.answer.assert_awaited_once()
    assert "expired" in query.answer.await_args.args[0].lower()


@pytest.mark.asyncio
async def test_gallery_nav_callback_url_failure_uploads_and_edits_by_file_id(
    monkeypatch, tmp_path
):
    """Regression: a local Bot API server that cannot download CDN URLs
    (editMessageMedia by URL fails with 'failed to get HTTP URL content')
    must not silently eat the pager tap. The bot downloads the page itself,
    uploads it, and edits the inline message by file_id."""
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    stored = StoredRequest(
        token="bf06ecb9cc",
        request_type="inline_gallery",
        parsed_input=ParsedInput(source_url="https://x.com/a/status/1"),
        options=[],
        info={
            "photos": [
                "https://video.example/1.jpg",
                "https://video.example/2.jpg",
            ],
            "caption": "cap",
        },
    )
    store.save(stored)

    sent_photo = SimpleNamespace(
        message_id=77,
        photo=[SimpleNamespace(file_id="AGAC1")],
    )
    bot = SimpleNamespace(
        edit_message_media=AsyncMock(
            side_effect=[
                TelegramBadRequest(
                    method="editMessageMedia",
                    message="Bad Request: failed to get HTTP URL content",
                ),
                None,
            ]
        ),
        send_photo=AsyncMock(return_value=sent_photo),
        delete_message=AsyncMock(),
    )
    query = SimpleNamespace(
        inline_message_id="im1",
        from_user=SimpleNamespace(id=99),
        bot=bot,
        answer=AsyncMock(),
    )

    downloaded = tmp_path / "page.jpg"
    downloaded.write_bytes(b"jpeg")

    async def fake_download(**_kwargs):
        return downloaded

    monkeypatch.setattr("services.gallery_pager.download_http_file", fake_download)

    await gallery_nav_callback(
        query, GalleryNavCallback(token="bf06ecb9cc", index=1),
        make_session(settings, store),
    )

    # second edit (the fallback) used the uploaded file_id
    fallback_edit = bot.edit_message_media.await_args_list[1]
    assert fallback_edit.kwargs["media"].media == "AGAC1"
    assert fallback_edit.kwargs["media"].caption == "cap"
    assert bot.delete_message.await_args.kwargs["message_id"] == 77
    # the payload now caches the file_id, so page 1 never re-downloads
    assert store.load("bf06ecb9cc").info["photos"] == [
        "https://video.example/1.jpg",
        "file_id:AGAC1",
    ]
    query.answer.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_gallery_nav_callback_url_failure_without_dm_answers_toast(
    monkeypatch, tmp_path
):
    """When the fallback upload is refused too (no DM with the bot), the
    tapper gets a toast instead of a silent no-op."""
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    stored = StoredRequest(
        token="bf06ecb9cc",
        request_type="inline_gallery",
        parsed_input=ParsedInput(source_url="https://x.com/a/status/1"),
        options=[],
        info={
            "photos": ["https://video.example/1.jpg", "https://video.example/2.jpg"],
            "caption": "cap",
        },
    )
    store.save(stored)

    bot = SimpleNamespace(
        edit_message_media=AsyncMock(
            side_effect=TelegramBadRequest(
                method="editMessageMedia",
                message="Bad Request: failed to get HTTP URL content",
            )
        ),
        send_photo=AsyncMock(
            side_effect=TelegramBadRequest(method="sendPhoto", message="bot blocked")
        ),
        delete_message=AsyncMock(),
    )
    query = SimpleNamespace(
        inline_message_id="im1",
        from_user=SimpleNamespace(id=99),
        bot=bot,
        answer=AsyncMock(),
    )

    downloaded = tmp_path / "page.jpg"
    downloaded.write_bytes(b"jpeg")

    async def fake_download(**_kwargs):
        return downloaded

    monkeypatch.setattr("services.gallery_pager.download_http_file", fake_download)

    await gallery_nav_callback(
        query, GalleryNavCallback(token="bf06ecb9cc", index=1),
        make_session(settings, store),
    )

    assert bot.edit_message_media.await_count == 1  # only the failed URL edit
    query.answer.assert_awaited_once()
    assert query.answer.await_args.args[0] == "Failed to update the gallery."


def _video_pager_stored(token: str, photos: list[str]) -> StoredRequest:
    """A mixed pager. ``page_media_index`` derives from the page URLs so
    each video/poster page maps to its probe file_dict regardless of which
    pages a test keeps."""
    page_urls = [
        photo.removeprefix("video:").removeprefix("poster:") for photo in photos
    ]
    file_dicts = [
        {"_url": "https://pbs.twimg.com/media/1.jpg", "extension": "jpg"},
        {"_url": "https://video.twimg.com/vid/small.mp4", "extension": "mp4",
         "tweet_id": 999, "num": 2},
        {"_url": "https://video.twimg.com/vid/big.mp4", "extension": "mp4",
         "tweet_id": 999, "num": 3},
    ]
    page_media_index = [
        next(
            i
            for i, fd in enumerate(file_dicts)
            if fd["_url"] == url
            or (url.endswith("_poster.jpg") and fd["_url"].endswith("big.mp4"))
        )
        for url in page_urls
    ]
    return StoredRequest(
        token=token,
        request_type="inline_gallery",
        parsed_input=ParsedInput(source_url="https://x.com/a/status/1"),
        options=[],
        info={
            "photos": photos,
            "caption": "cap",
            "file_dicts": file_dicts,
            "page_media_index": page_media_index,
        },
    )


@pytest.mark.asyncio
async def test_gallery_nav_video_page_shows_download_and_edit_media(tmp_path):
    """A video: page edits as InputMediaVideo and carries the Download
    button; a photo page carries neither."""
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    store.save(
        _video_pager_stored(
            "bf06ecb9cc",
            [
                "https://pbs.twimg.com/media/1.jpg",
                "video:https://video.twimg.com/vid/small.mp4",
                "poster:https://video.twimg.com/vid/big_poster.jpg",
            ],
        )
    )

    async def nav(index: int) -> SimpleNamespace:
        query = SimpleNamespace(
            inline_message_id="im1",
            from_user=SimpleNamespace(id=99),
            bot=SimpleNamespace(edit_message_media=AsyncMock()),
            answer=AsyncMock(),
        )
        await gallery_nav_callback(
            query, GalleryNavCallback(token="bf06ecb9cc", index=index),
            make_session(settings, store),
        )
        return query

    photo = await nav(0)
    media = photo.bot.edit_message_media.await_args.kwargs["media"]
    assert isinstance(media, InputMediaPhoto)
    buttons = photo.bot.edit_message_media.await_args.kwargs["reply_markup"]
    assert not any("Download" in b.text for row in buttons.inline_keyboard for b in row)

    video = await nav(1)
    edit = video.bot.edit_message_media.await_args.kwargs
    media = edit["media"]
    assert isinstance(media, InputMediaVideo)
    assert media.media == "https://video.twimg.com/vid/small.mp4"
    row = edit["reply_markup"].inline_keyboard[1]
    assert row[0].text == "⬇️ Download"
    assert row[0].callback_data == "gdl:bf06ecb9cc:1"

    # the poster page also carries Download (its video is not swapped yet)
    poster = await nav(2)
    assert isinstance(poster.bot.edit_message_media.await_args.kwargs["media"], InputMediaPhoto)
    poster_rows = poster.bot.edit_message_media.await_args.kwargs["reply_markup"].inline_keyboard
    assert poster_rows[1][0].text == "⬇️ Download"


@pytest.mark.asyncio
async def test_gallery_download_button_opens_inline_media_request(tmp_path):
    """Pressing Download on a video page starts the full inline download
    with that page's media as the tapped item."""
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    store.save(
        _video_pager_stored(
            "bf06ecb9cc",
            [
                "https://pbs.twimg.com/media/1.jpg",
                "video:https://video.twimg.com/vid/small.mp4",
            ],
        )
    )


    query = SimpleNamespace(
        inline_message_id="im1",
        from_user=SimpleNamespace(id=99),
        bot=SimpleNamespace(),
        answer=AsyncMock(),
    )
    session = make_session(settings, store)

    async def fake_run_inline_download(_session, **kwargs):
        assert kwargs["inline_message_id"] == "im1"
        assert kwargs["user_id"] == 99
        assert kwargs["stored"].payload.preferred_name == "999_2.mp4"

    import routers.inline as inline_module

    original = inline_module.run_inline_download
    inline_module.run_inline_download = fake_run_inline_download
    try:
        task = asyncio.create_task(
            gallery_download_callback(
                query, GalleryDownloadCallback(token="bf06ecb9cc", index=1), session
            )
        )
        await asyncio.wait_for(task, timeout=2)
    finally:
        inline_module.run_inline_download = original

    query.answer.assert_awaited_once_with()
    opened = [
        path.name
        for path in settings.requests_dir.iterdir()
        if path.name != "bf06ecb9cc.json"
    ]
    assert opened, "download button must open a new inline_media request"
    new_stored = store.load(opened[0].removesuffix(".json"))
    assert new_stored is not None
    assert new_stored.request_type == "inline_media"
    assert new_stored.payload.file_dicts  # gallery probe result reused


@pytest.mark.asyncio
async def test_prefetch_swaps_poster_pages_by_file_id(tmp_path, monkeypatch):
    """Chosen Gallery Pager downloads the big video, DMs it (copy stays),
    and rewrites the poster page into a video file_id page."""
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    stored = _video_pager_stored(
        "bf06ecb9cc",
        [
            "https://pbs.twimg.com/media/1.jpg",
            "poster:https://video.twimg.com/vid/big_poster.jpg",
        ],
    )
    store.save(stored)

    artifact = DownloadArtifact(
        path=tmp_path / "999_3.mp4",
        file_name="999_3.mp4",
        send_type="video",
        caption="cap",
    )
    sent = CachedMedia(
        file_id="vid-file-id", send_type="video", file_name="999_3.mp4"
    )
    monkeypatch.setattr(
        "services.gallery_pager.download_gallery_media",
        AsyncMock(return_value=[artifact]),
    )
    monkeypatch.setattr(
        "services.gallery_pager.DirectDelivery",
        lambda bot, chat_id: SimpleNamespace(
            deliver=AsyncMock(return_value=[sent])
        ),
    )

    chosen = SimpleNamespace(
        result_id="gallery:bf06ecb9cc",
        inline_message_id=None,
        from_user=SimpleNamespace(id=99),
        bot=SimpleNamespace(),
    )
    await inline_chosen_handler(chosen, make_session(settings, store))
    # the prefetch runs as a background task; give the loop a turn
    await asyncio.sleep(0.05)

    payload = store.load("bf06ecb9cc").payload
    assert payload.photos == [
        "https://pbs.twimg.com/media/1.jpg",
        "video:vid-file-id",
    ]


@pytest.mark.asyncio
async def test_prefetch_stops_when_dm_refused(tmp_path, monkeypatch):
    """The user never started the bot: no page swap, the poster stays."""
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    stored = _video_pager_stored(
        "bf06ecb9cc",
        ["poster:https://video.twimg.com/vid/big_poster.jpg"],
    )
    store.save(stored)

    artifact = DownloadArtifact(
        path=tmp_path / "999_2.mp4",
        file_name="999_2.mp4",
        send_type="video",
        caption="cap",
    )
    monkeypatch.setattr(
        "services.gallery_pager.download_gallery_media",
        AsyncMock(return_value=[artifact]),
    )
    monkeypatch.setattr(
        "services.gallery_pager.DirectDelivery",
        lambda bot, chat_id: SimpleNamespace(deliver=AsyncMock(return_value=[])),
    )

    chosen = SimpleNamespace(
        result_id="gallery:bf06ecb9cc",
        inline_message_id=None,
        from_user=SimpleNamespace(id=99),
        bot=SimpleNamespace(),
    )
    await inline_chosen_handler(chosen, make_session(settings, store))

    payload = store.load("bf06ecb9cc").payload
    assert payload.photos == ["poster:https://video.twimg.com/vid/big_poster.jpg"]
