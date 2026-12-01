from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Chat, InaccessibleMessage

from routers.callbacks import request_callback
from routers.commands import about_command, handle_ui_callback, help_command, start_command
from routers.intake import intake_message
from services.catalogue_search import ArtistCatalogue
from services.executor import execute_request
from services.gallery import GalleryProbe
from services.request_store import RequestStore
from services.status import StatusSurface
from services.ytdlp import (
    _auto_video_sort,
    _is_audio_source,
    _pick_downloaded_file,
    download_best_quality,
)
from tests.conftest import (
    make_artist_search_item,
    make_media_cache,
    make_message,
    make_session,
    make_settings,
    record_cached_video,
)
from utils import text
from utils.callbacks import RequestCallback
from utils.models import (
    CachedMedia,
    DownloadArtifact,
    DownloadOption,
    ParsedInput,
    StoredRequest,
)


@pytest.mark.asyncio
async def test_start_help_about_handlers():
    message = make_message()

    await start_command(message)
    await help_command(message)
    await about_command(message)

    assert message.answer.await_count == 3


@pytest.mark.asyncio
async def test_callbacks_acknowledge_inaccessible_messages():
    """Inaccessible callback messages must be acknowledged without edit/delete."""
    query = SimpleNamespace(
        message=InaccessibleMessage(
            chat=Chat(id=1, type="private"),
            message_id=1,
        ),
        answer=AsyncMock(),
    )

    await request_callback(
        query,
        RequestCallback(token="8f8f886ec6", action="direct_primary"),
        SimpleNamespace(),
    )
    await handle_ui_callback(query, "help")

    assert query.answer.await_count == 2


@pytest.mark.asyncio
async def test_intake_message_builds_quick_youtube_keyboard(tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    message = make_message()
    message.text = "https://youtu.be/example"
    status_message = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status_message

    await intake_message(message, make_session(settings, store, make_media_cache(tmp_path)))

    message.reply.assert_awaited_once()
    status_message.edit_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_request_callback_uses_stored_request(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    stored = StoredRequest(
        token="8f8f886ec6",
        request_type="direct_download",
        parsed_input=ParsedInput(source_url="https://example.com/file.mp4"),
        options=[
            DownloadOption(
                option_id="direct_primary",
                label="Send as media",
                send_type="video",
                file_ext="mp4",
            )
        ],
        info={"ext": "mp4"},
    )
    store.save(stored)

    artifact = SimpleNamespace(
        path=tmp_path / "video.mp4",
        file_name="video.mp4",
        send_type="video",
        caption="video",
    )
    artifact.path.write_bytes(b"video")
    download_mock = AsyncMock(return_value=artifact)
    upload_mock = AsyncMock(
        return_value=[
            CachedMedia(file_id="F1", send_type="video", file_name="video.mp4", caption="video")
        ]
    )
    monkeypatch.setattr(
        "services.pipeline.download_direct_file",
        download_mock,
    )
    monkeypatch.setattr(
        "services.executor.ChatDelivery.deliver",
        upload_mock,
    )

    source_message = SimpleNamespace(chat=SimpleNamespace(id=500))
    status_message = SimpleNamespace(
        edit_text=AsyncMock(),
        reply_to_message=source_message,
    )
    query = SimpleNamespace(
        message=status_message,
        from_user=SimpleNamespace(id=99),
        bot=SimpleNamespace(),
        answer=AsyncMock(),
    )

    await request_callback(
        query,
        RequestCallback(token="8f8f886ec6", action="direct_primary"),
        make_session(settings, store, make_media_cache(tmp_path)),
    )

    download_mock.assert_awaited_once()
    upload_mock.assert_awaited_once()


def test_pick_downloaded_file_finds_nested_media(tmp_path):
    work_dir = tmp_path / "work"
    nested = work_dir / "nested"
    nested.mkdir(parents=True)
    media = nested / "clip.mp3"
    media.write_bytes(b"audio")
    (work_dir / "info.json").write_text("{}", encoding="utf-8")

    selected = _pick_downloaded_file(work_dir)

    assert selected == media


@pytest.mark.asyncio
async def test_intake_auto_best_downloads_without_keyboard(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.auto_best_quality = True
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    message = make_message()
    message.text = "https://youtu.be/example"
    message.bot = SimpleNamespace()
    status_message = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status_message

    monkeypatch.setattr(
        "services.pipeline.probe_url",
        AsyncMock(return_value={"title": "T", "formats": [{"vcodec": "avc1.64001f"}]}),
    )
    artifact = SimpleNamespace(
        path=tmp_path / "v.mp4", file_name="v.mp4", send_type="video", caption="c"
    )
    download_mock = AsyncMock(return_value=artifact)
    upload_mock = AsyncMock(
        return_value=[
            CachedMedia(file_id="F1", send_type="video", file_name="v.mp4", caption="c")
        ]
    )
    monkeypatch.setattr("services.pipeline.download_best_quality", download_mock)
    monkeypatch.setattr("services.executor.ChatDelivery.deliver", upload_mock)

    await intake_message(
        message, make_session(settings, store, make_media_cache(tmp_path))
    )

    download_mock.assert_awaited_once()
    upload_mock.assert_awaited_once()
    for call in status_message.edit_text.await_args_list:
        assert "reply_markup" not in call.kwargs


@pytest.mark.asyncio
async def test_intake_auto_best_falls_back_to_direct_download(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.auto_best_quality = True
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    message = make_message()
    message.text = "https://example.com/file.mp4"
    message.bot = SimpleNamespace()
    status_message = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status_message

    monkeypatch.setattr(
        "services.pipeline.probe_gallery",
        AsyncMock(return_value=GalleryProbe([], None, None)),
    )
    monkeypatch.setattr(
        "services.pipeline.probe_url",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    artifact = SimpleNamespace(
        path=tmp_path / "f.mp4", file_name="f.mp4", send_type="document", caption="c"
    )
    direct_mock = AsyncMock(return_value=artifact)
    best_mock = AsyncMock(return_value=artifact)
    upload_mock = AsyncMock(
        return_value=[
            CachedMedia(file_id="F1", send_type="document", file_name="f.mp4", caption="c")
        ]
    )
    monkeypatch.setattr("services.pipeline.download_direct_file", direct_mock)
    monkeypatch.setattr("services.pipeline.download_best_quality", best_mock)
    monkeypatch.setattr("services.executor.ChatDelivery.deliver", upload_mock)

    await intake_message(
        message, make_session(settings, store, make_media_cache(tmp_path))
    )

    upload_mock.assert_awaited_once()



@pytest.mark.asyncio
async def test_intake_direct_file_probe_routes_to_direct_downloader(monkeypatch, tmp_path):
    """yt-dlp direct=True bare files (GitHub release apks) must not go through
    yt-dlp download: it names them from signed-URL garbage, not the filename."""
    settings = make_settings(tmp_path)
    settings.auto_best_quality = True
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    message = make_message()
    message.text = "https://github.com/2dust/v2rayNG/releases/download/2.3.15/v2rayNG_2.3.15-fdroid_universal.apk"
    message.bot = SimpleNamespace()
    status_message = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status_message

    monkeypatch.setattr(
        "services.pipeline.probe_gallery",
        AsyncMock(return_value=GalleryProbe([], None, None)),
    )
    monkeypatch.setattr(
        "services.pipeline.probe_url",
        AsyncMock(return_value={"direct": True, "ext": "unknown_video"}),
    )
    artifact = SimpleNamespace(
        path=tmp_path / "f.apk", file_name="f.apk", send_type="document", caption="c"
    )
    direct_mock = AsyncMock(return_value=artifact)
    best_mock = AsyncMock(return_value=artifact)
    monkeypatch.setattr("services.pipeline.download_direct_file", direct_mock)
    monkeypatch.setattr("services.pipeline.download_best_quality", best_mock)
    monkeypatch.setattr(
        "services.executor.ChatDelivery.deliver",
        AsyncMock(return_value=[]),
    )

    await intake_message(
        message, make_session(settings, store, make_media_cache(tmp_path))
    )

    direct_mock.assert_awaited_once()
    assert direct_mock.await_args.kwargs["option"].file_ext == "apk"
    best_mock.assert_not_awaited()

def test_auto_video_sort_exact_string():
    assert _auto_video_sort(1080) == "res:1080,ext:mp4:m4a"
    assert _auto_video_sort(480) == "res:480,ext:mp4:m4a"


def test_is_audio_source_detection():
    assert _is_audio_source({"formats": [{"vcodec": "none", "acodec": "mp4a"}]}) is True
    assert _is_audio_source({"formats": [{"vcodec": "avc1.64001f"}]}) is False
    assert _is_audio_source({"formats": [{"vcodec": "none"}, {"vcodec": "avc1"}]}) is False
    assert _is_audio_source({"vcodec": "none"}) is True


@pytest.mark.asyncio
async def test_download_best_quality_video_command(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    parsed = ParsedInput(source_url="https://youtu.be/example")
    media = tmp_path / "work" / "Title [id].mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"x")
    run_mock = AsyncMock(return_value=("", ""))
    monkeypatch.setattr("services.ytdlp._run_command", run_mock)

    artifact = await download_best_quality(
        parsed_input=parsed,
        settings=settings,
        work_dir=tmp_path / "work",
        info={"formats": [{"vcodec": "avc1.64001f"}]},
    )

    command = run_mock.await_args.args[0]
    assert command[command.index("-f") + 1] == "bv*+ba/b"
    assert command[command.index("-S") + 1] == "res:1080,ext:mp4:m4a"
    assert "--embed-subs" in command
    assert artifact.send_type == "video"


@pytest.mark.asyncio
async def test_tiktok_auto_download_prefers_telegram_compatible_h264(
    monkeypatch, tmp_path
):
    """TikTok H.265 must not win over the H.264 formats Telegram can play."""
    parsed = ParsedInput(
        source_url="https://www.tiktok.com/@myaffq7/video/7704044130346831105"
    )
    media = tmp_path / "work" / "Title [id].mp4"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"x")
    run_mock = AsyncMock(return_value=("", ""))
    monkeypatch.setattr("services.ytdlp._run_command", run_mock)

    await download_best_quality(
        parsed_input=parsed,
        settings=make_settings(tmp_path),
        work_dir=tmp_path / "work",
        info={"formats": [{"vcodec": "h265", "acodec": "aac"}]},
    )

    command = run_mock.await_args.args[0]
    assert command[command.index("-S") + 1] == "vcodec:h264,res:1080,ext:mp4:m4a"

@pytest.mark.asyncio
async def test_download_best_quality_audio_command(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    parsed = ParsedInput(source_url="https://soundcloud.com/example/track")
    media = tmp_path / "work" / "Track [id].mp3"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"x")
    run_mock = AsyncMock(return_value=("", ""))
    monkeypatch.setattr("services.ytdlp._run_command", run_mock)

    artifact = await download_best_quality(
        parsed_input=parsed,
        settings=settings,
        work_dir=tmp_path / "work",
        info={"formats": [{"vcodec": "none", "acodec": "mp4a"}]},
    )

    command = run_mock.await_args.args[0]
    assert command[command.index("-f") + 1] == "bestaudio"
    assert "--extract-audio" in command
    assert "mp3" in command
    assert "192k" in command
    assert artifact.send_type == "audio"


@pytest.mark.asyncio
async def test_execute_request_gallery_media(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    stored = StoredRequest(
        token="bf06ecb9cc",
        request_type="gallery_media",
        parsed_input=ParsedInput(source_url="https://x.com/a/status/1"),
        options=[
            DownloadOption(
                option_id="gallery_all",
                label="Media",
                send_type="photo",
            )
        ],
    )
    f1 = tmp_path / "a_1.jpg"
    f1.write_bytes(b"j" * 4)
    f2 = tmp_path / "a_2.jpg"
    f2.write_bytes(b"j" * 4)
    artifacts = [
        DownloadArtifact(path=f1, file_name="a_1.jpg", send_type="photo", caption="c"),
        DownloadArtifact(path=f2, file_name="a_2.jpg", send_type="photo", caption="c"),
    ]
    download_mock = AsyncMock(return_value=artifacts)
    upload_mock = AsyncMock(
        return_value=[
            CachedMedia(file_id="A1", send_type="photo", file_name="a_1.jpg", caption="c"),
            CachedMedia(file_id="A2", send_type="photo", file_name="a_2.jpg", caption="c"),
        ]
    )
    monkeypatch.setattr("services.pipeline.download_gallery_media", download_mock)
    monkeypatch.setattr("services.executor.ChatDelivery.deliver", upload_mock)

    status_message = SimpleNamespace(edit_text=AsyncMock())
    source_message = SimpleNamespace(chat=SimpleNamespace(id=500))
    cache = make_media_cache(tmp_path)
    await execute_request(
        make_session(settings, store, cache),
        stored,
        stored.options[0],
        bot=None,
        status=StatusSurface(status_message.edit_text),
        source_message=source_message,
        user_id=99,
    )

    download_mock.assert_awaited_once()
    upload_mock.assert_awaited_once()
    assert upload_mock.await_args.kwargs["artifacts"] == artifacts
    assert cache.get("https://x.com/a/status/1") is not None


@pytest.mark.asyncio
async def test_intake_twitter_routes_to_gallery(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    monkeypatch.setattr(
        "services.pipeline.probe_gallery",
        AsyncMock(
            return_value=GalleryProbe(
                file_dicts=[
                    {
                        "_url": "https://pbs.twimg.com/media/x?format=jpg&name=large",
                        "extension": "jpg",
                        "filename": "x",
                    }
                ],
                content="c",
                error=None,
            )
        ),
    )
    message = make_message()
    message.text = "https://x.com/AlterKyon/status/2103014006747439474"
    message.bot = SimpleNamespace()
    status = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status
    execute_mock = AsyncMock()
    monkeypatch.setattr("routers.intake.execute_request", execute_mock)

    await intake_message(
        message, make_session(settings, store, make_media_cache(tmp_path))
    )

    execute_mock.assert_awaited_once()
    stored = execute_mock.await_args.args[1]
    assert stored.request_type == "gallery_media"


@pytest.mark.asyncio
async def test_intake_twitter_text_post_returns_text(monkeypatch, tmp_path):
    """Text-only tweets are content, not direct-download HTML pages."""
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    monkeypatch.setattr(
        "services.pipeline.probe_gallery",
        AsyncMock(return_value=GalleryProbe([], "text <post>", None)),
    )
    probe_url = AsyncMock(side_effect=AssertionError("yt-dlp must not run"))
    monkeypatch.setattr("services.pipeline.probe_url", probe_url)
    message = make_message()
    message.text = "https://x.com/a/status/1"
    message.bot = SimpleNamespace()
    status = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status

    await intake_message(message, make_session(settings))

    probe_url.assert_not_awaited()
    assert status.edit_text.await_args_list[-1].args[0] == "text &lt;post&gt;"
    message.answer.assert_not_awaited()
    assert not list(settings.requests_dir.iterdir())


@pytest.mark.asyncio
async def test_intake_cache_hit_sends_file_id_without_download(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    cache = make_media_cache(tmp_path)
    await record_cached_video(cache, "https://example.com/file.mp4")

    message = make_message()
    message.text = "https://example.com/file.mp4"
    message.bot = SimpleNamespace(send_video=AsyncMock())
    probe_mock = AsyncMock()
    monkeypatch.setattr("services.pipeline.probe_url", probe_mock)

    await intake_message(message, make_session(settings, store, cache))

    probe_mock.assert_not_awaited()
    message.bot.send_video.assert_awaited_once()
    assert message.bot.send_video.await_args.kwargs["video"] == "BAAC9"
    message.reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_intake_cache_hit_invalid_file_id_falls_back(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.auto_best_quality = True
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    cache = make_media_cache(tmp_path)
    url = "https://example.com/file.mp4"
    await record_cached_video(cache, url)

    message = make_message()
    message.text = url
    message.bot = SimpleNamespace(
        send_video=AsyncMock(
            side_effect=TelegramBadRequest(method=None, message="wrong file_id")
        )
    )
    status_message = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status_message
    monkeypatch.setattr(
        "services.pipeline.probe_gallery",
        AsyncMock(return_value=GalleryProbe([], None, None)),
    )
    monkeypatch.setattr(
        "services.pipeline.probe_url",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    artifact = SimpleNamespace(
        path=tmp_path / "f.mp4", file_name="f.mp4", send_type="document", caption="c"
    )
    direct_mock = AsyncMock(return_value=artifact)
    upload_mock = AsyncMock(
        return_value=[
            CachedMedia(file_id="F1", send_type="document", file_name="f.mp4", caption="c")
        ]
    )
    monkeypatch.setattr("services.pipeline.download_direct_file", direct_mock)
    monkeypatch.setattr("services.executor.ChatDelivery.deliver", upload_mock)

    await intake_message(message, make_session(settings, store, cache))

    upload_mock.assert_awaited_once()
    assert [entry.file_id for entry in cache.get(url)] == ["F1"]


@pytest.mark.asyncio
async def test_intake_gallery_probe_hit_routes_to_gallery(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)

    file_dicts = [
        {"_url": "https://cdn.pawchive/x.jpg", "extension": "jpg", "filename": "x"},
    ]
    monkeypatch.setattr(
        "services.pipeline.probe_gallery",
        AsyncMock(return_value=GalleryProbe(file_dicts=file_dicts, content="c", error=None)),
    )
    execute_mock = AsyncMock()
    monkeypatch.setattr("routers.intake.execute_request", execute_mock)

    message = make_message()
    message.text = "https://pawchive.pw/fanbox/user/1/post/2"
    message.bot = SimpleNamespace()
    status_message = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status_message

    await intake_message(
        message, make_session(settings, store, make_media_cache(tmp_path))
    )

    execute_mock.assert_awaited_once()
    stored = execute_mock.await_args.args[1]
    assert stored.request_type == "gallery_media"
    assert stored.info["url_media"][0]["url"] == "https://cdn.pawchive/x.jpg"


@pytest.mark.asyncio
async def test_intake_direct_image_fast_path_cdn(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    cache = make_media_cache(tmp_path)
    url = "https://img.pawchive.pw/thumbnail/data/x.jpeg"

    monkeypatch.setattr(
        "services.pipeline.probe_gallery",
        AsyncMock(return_value=GalleryProbe([], None, None)),
    )
    message = make_message()
    message.text = url
    message.bot = SimpleNamespace(
        send_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="P1")]))
    )
    status_message = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status_message

    await intake_message(message, make_session(settings, store, cache))

    message.bot.send_photo.assert_awaited_once()
    assert message.bot.send_photo.await_args.kwargs["photo"] == url
    assert cache.get(url) is not None
    assert cache.get(url)[0].file_id == "P1"


@pytest.mark.asyncio
async def test_intake_direct_image_fast_path_falls_back_on_error(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.auto_best_quality = True
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    cache = make_media_cache(tmp_path)
    url = "https://example.com/a.jpg"

    probe_mock = AsyncMock(return_value=GalleryProbe([], None, None))
    monkeypatch.setattr("services.pipeline.probe_gallery", probe_mock)
    monkeypatch.setattr(
        "services.pipeline.probe_url",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    artifact = SimpleNamespace(
        path=tmp_path / "a.jpg", file_name="a.jpg", send_type="photo", caption="c"
    )
    direct_mock = AsyncMock(return_value=artifact)
    monkeypatch.setattr("services.pipeline.download_direct_file", direct_mock)
    monkeypatch.setattr(
        "services.executor.ChatDelivery.deliver",
        AsyncMock(return_value=[CachedMedia(file_id="F1", send_type="photo", file_name="a.jpg", caption="c")]),
    )

    message = make_message()
    message.text = url
    message.bot = SimpleNamespace(
        send_photo=AsyncMock(
            side_effect=TelegramBadRequest(method=None, message="WEBPAGE_CURL_FAILED")
        )
    )
    status_message = SimpleNamespace(edit_text=AsyncMock())
    message.reply.return_value = status_message

    await intake_message(message, make_session(settings, store, cache))

    probe_mock.assert_awaited_once()
    direct_mock.assert_awaited_once()
    assert store.load("31c9647d45") is None


@pytest.mark.asyncio
async def test_execute_request_gallery_media_uses_url_media(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    stored = StoredRequest(
        token="34e00e6cb8",
        request_type="gallery_media",
        parsed_input=ParsedInput(source_url="https://pawchive.pw/post/1"),
        options=[DownloadOption(option_id="gallery_all", label="Media", send_type="photo")],
        info={
            "url_media": [
                {"url": "https://cdn/p1.jpg", "filename": "p1.jpg", "send_type": "photo", "caption": "c"},
                {"url": "https://cdn/p2.jpg", "filename": "p2.jpg", "send_type": "photo", "caption": None},
            ]
        },
    )
    cache = make_media_cache(tmp_path)
    download_mock = AsyncMock()
    monkeypatch.setattr("services.pipeline.download_gallery_media", download_mock)
    monkeypatch.setattr(
        "services.executor.send_url_media",
        AsyncMock(
            return_value=[
                CachedMedia(file_id="A1", send_type="photo", file_name="p1.jpg", caption="c"),
                CachedMedia(file_id="A2", send_type="photo", file_name="p2.jpg", caption=None),
            ]
        ),
    )

    status_message = SimpleNamespace(edit_text=AsyncMock())
    source_message = SimpleNamespace(chat=SimpleNamespace(id=500))
    await execute_request(
        make_session(settings, store, cache),
        stored,
        stored.options[0],
        bot=SimpleNamespace(),
        status=StatusSurface(status_message.edit_text),
        source_message=source_message,
        user_id=99,
    )

    download_mock.assert_not_awaited()
    assert cache.get("https://pawchive.pw/post/1") is not None
    done_text = status_message.edit_text.await_args_list[-1].args[0]
    assert "Downloaded in" in done_text


@pytest.mark.asyncio
async def test_execute_request_gallery_media_falls_back_on_telegram_error(monkeypatch, tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    store = RequestStore(settings.requests_dir, settings.work_dir)
    stored = StoredRequest(
        token="781b6ba71f",
        request_type="gallery_media",
        parsed_input=ParsedInput(source_url="https://pawchive.pw/post/1"),
        options=[DownloadOption(option_id="gallery_all", label="Media", send_type="photo")],
        info={
            "url_media": [
                {"url": "https://cdn/p1.jpg", "filename": "p1.jpg", "send_type": "photo", "caption": None},
            ]
        },
    )
    f1 = tmp_path / "p1.jpg"
    f1.write_bytes(b"j")
    artifacts = [DownloadArtifact(path=f1, file_name="p1.jpg", send_type="photo", caption="")]
    download_mock = AsyncMock(return_value=artifacts)
    monkeypatch.setattr("services.pipeline.download_gallery_media", download_mock)
    monkeypatch.setattr(
        "services.executor.ChatDelivery.deliver",
        AsyncMock(return_value=[CachedMedia(file_id="L1", send_type="photo", file_name="p1.jpg", caption="")]),
    )
    monkeypatch.setattr(
        "services.executor.send_url_media",
        AsyncMock(side_effect=TelegramBadRequest(method="sendPhoto", message="WEBPAGE_CURL_FAILED")),
    )

    status_message = SimpleNamespace(edit_text=AsyncMock())
    source_message = SimpleNamespace(chat=SimpleNamespace(id=500))
    await execute_request(
        make_session(settings, store, make_media_cache(tmp_path)),
        stored,
        stored.options[0],
        bot=SimpleNamespace(),
        status=StatusSurface(status_message.edit_text),
        source_message=source_message,
        user_id=99,
    )

    download_mock.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_text",
    ["Processing your link...", "Processing your link…", "processing your link"],
)
async def test_intake_ignores_inline_processing_placeholder(raw_text, tmp_path):
    """Inline status text must never open the DM catalogue-search menu."""
    message = make_message()
    message.text = raw_text

    await intake_message(message, make_session(make_settings(tmp_path)))

    message.answer.assert_not_awaited()
    message.reply.assert_not_awaited()



@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_text",
    [
        (
            "This link returns a web page, not a media file. "
            "It is not directly downloadable."
        ),
        "Downloading https://example.com/file.mp4",
    ],
)
async def test_intake_ignores_any_own_inline_service_message(raw_text, tmp_path):
    """Inline status or error text in DM must not start another request."""
    message = make_message()
    message.text = raw_text
    message.via_bot = SimpleNamespace(id=123)
    message.bot = SimpleNamespace(id=123)

    await intake_message(message, make_session(make_settings(tmp_path)))

    message.answer.assert_not_awaited()
    message.reply.assert_not_awaited()


@pytest.mark.asyncio
async def test_own_inline_pixiv_profile_link_opens_the_profile(
    monkeypatch, tmp_path
):
    """A Pixiv profile inserted via our own inline search must open the
    profile, not be swallowed by the own-inline feedback gate."""
    message = make_message()
    message.text = "https://www.pixiv.net/users/7918112"
    message.via_bot = SimpleNamespace(id=123)
    message.bot = SimpleNamespace(id=123)
    open_profile = AsyncMock()
    monkeypatch.setattr("routers.intake.pixiv_flow.open_profile", open_profile)

    await intake_message(message, make_session(make_settings(tmp_path)))

    open_profile.assert_awaited_once()

@pytest.mark.asyncio
async def test_pawchive_profile_link_opens_the_profile(monkeypatch, tmp_path):
    """A pawchive creator page (and its own-inline insert) opens the post
    browser instead of enumerating the whole archive."""
    message = make_message()
    message.text = "https://pawchive.pw/patreon/user/30500811"
    message.bot = SimpleNamespace()
    open_profile = AsyncMock()
    monkeypatch.setattr("services.pawchive_flow.open_profile", open_profile)

    await intake_message(message, make_session(make_settings(tmp_path)))

    open_profile.assert_awaited_once()

@pytest.mark.asyncio
async def test_text_search_menu_has_two_columns_and_global_search(tmp_path):
    """The DM search menu keeps Global full-width below its two-column
    filters, with the art sources on their own row."""
    message = make_message()
    message.text = "Radiohead"

    await intake_message(message, make_session(make_settings(tmp_path)))

    keyboard = message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    assert [[button.text for button in row] for row in keyboard] == [
        [text.SEARCH_TRACKS, text.SEARCH_ALBUMS],
        [text.SEARCH_ARTISTS, text.SEARCH_PLAYLISTS],
        [text.SEARCH_GLOBAL],
        [text.SEARCH_PIXIV, text.SEARCH_PAWCHIVE],
    ]
    assert [
        [button.switch_inline_query_current_chat for button in row]
        for row in keyboard
    ] == [
        [".trk Radiohead", ".a Radiohead"],
        [".art Radiohead", ".pla Radiohead"],
        ["Radiohead"],
        [".pxv Radiohead", ".paw Radiohead"],
    ]

@pytest.mark.asyncio
async def test_private_artist_url_gets_normal_bot_card(monkeypatch, tmp_path):
    """An artist URL from inline feedback receives a new bot-authored Artist Card."""
    settings = make_settings(tmp_path)
    settings.ensure_directories()
    session = make_session(settings)
    artist = make_artist_search_item()
    monkeypatch.setattr(
        session.catalogue_search,
        "artist",
        AsyncMock(return_value=ArtistCatalogue(artist=artist)),
    )
    message = make_message()
    message.text = artist.external_url

    await intake_message(message, session)

    kwargs = message.answer_photo.await_args.kwargs
    assert kwargs["photo"] == artist.cover_url
    assert "🎤 Artist:" in kwargs["caption"]
    assert kwargs["reply_markup"] is not None
    message.reply.assert_not_awaited()
    callback = kwargs["reply_markup"].inline_keyboard[0][0].callback_data
    assert session.request_store.load(callback.split(":")[-1]) is not None
