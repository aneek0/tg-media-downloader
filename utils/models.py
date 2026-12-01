from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Union

#: Catalogue providers a Music Request can search. The registry behind them
#: is the owner's mornye extensions (GLOSSARY: Provider).
CATALOGUE_PROVIDERS = frozenset({"deezer", "spotify-web", "tidal-web"})
#: Art sources the text search can use besides the music catalogues. Both
#: reuse the same inline-search surface; their results are gallery requests.
ART_PROVIDERS = frozenset({"pixiv", "pawchive"})
#: Everything a user may pick as their text-search provider.
SEARCH_PROVIDERS = CATALOGUE_PROVIDERS | ART_PROVIDERS


def validate_user_id(user_id: Any) -> int:
    """Telegram user ids are ints; a bool is an int in Python but never an id."""
    if isinstance(user_id, bool) or not isinstance(user_id, int):
        raise ValueError(f"user_id must be an int, got {user_id!r}")
    return user_id


class RequestType(StrEnum):
    GALLERY_MEDIA = "gallery_media"
    MORNYE = "mornye"
    YOUTUBE_QUICK = "youtube_quick"
    YTDLP_SELECTION = "ytdlp_selection"
    YTDLP_AUTO = "ytdlp_auto"
    DIRECT_DOWNLOAD = "direct_download"
    INLINE_MEDIA = "inline_media"
    INLINE_GALLERY = "inline_gallery"
    CATALOGUE_BROWSE = "catalogue_browse"
    PIXIV_PROFILE = "pixiv_profile"
    PAWCHIVE_PROFILE = "pawchive_profile"


@dataclass(slots=True)
class GalleryPayload:
    """Telegram-CDN media list, the body of a text-only post, and the probe
    result so the downloader never has to probe the source twice."""

    url_media: list[dict[str, Any]] = field(default_factory=list)
    content: str | None = None
    file_dicts: list[dict[str, Any]] = field(default_factory=list)

    def to_info(self) -> dict[str, Any]:
        return {
            "url_media": self.url_media,
            "content": self.content,
            "file_dicts": self.file_dicts,
        }


@dataclass(slots=True)
class InlineGalleryPayload:
    """Pages of one inline Gallery Pager. Each entry is a page media
    descriptor: ``https://…`` (Telegram fetches it itself), ``file_id:…``
    (an uploaded page reused across edits), ``video:…`` (a video URL the
    URL-fetcher accepts), or ``poster:…`` (a big video's poster photo until
    its proactive download swaps the page by file_id). Photos and videos
    keep the post's order; ``page_media_index`` maps each page to its probe
    file_dict (same order), so Download knows which media it addresses.
    """

    photos: list[str] = field(default_factory=list)
    caption: str | None = None
    file_dicts: list[dict[str, Any]] = field(default_factory=list)
    page_media_index: list[int] = field(default_factory=list)

    def to_info(self) -> dict[str, Any]:
        return {
            "photos": self.photos,
            "caption": self.caption,
            "file_dicts": self.file_dicts,
            "page_media_index": self.page_media_index,
        }

    def page_has_download(self, index: int) -> bool:
        """A video page (small: URL, big: poster until prefetch swaps it)
        carries the Download button; photo pages need none."""
        return self.photos[index].startswith(("video:", "poster:"))

    def page_send_type(self, index: int) -> str:
        return "video" if self.photos[index].startswith("video:") else "photo"

    def page_media(self, index: int) -> str:
        return self.photos[index].removeprefix("video:").removeprefix("poster:")

    def set_page_file_id(
        self, index: int, file_id: str, *, as_video: bool | None = None
    ) -> None:
        """Swap a page to an uploaded file_id. ``as_video`` decides the new
        page kind: the prefetch swap turns a poster page into a video page
        (True); the navigation fallback keeps the page's current kind
        (None derives it from the prefix)."""
        is_video = (
            self.photos[index].startswith(("video:", "poster:"))
            if as_video is None
            else as_video
        )
        self.photos[index] = ("video:" if is_video else "file_id:") + file_id

    def page_media_dict(self, index: int) -> dict[str, Any] | None:
        """The probe media the page was built from, when mapped."""
        if index >= len(self.page_media_index):
            return None
        media_index = self.page_media_index[index]
        if 0 <= media_index < len(self.file_dicts):
            return self.file_dicts[media_index]
        return None


@dataclass(slots=True)
class PixivProfilePayload:
    """Persisted Pixiv profile browsing state: the App API offset each visited
    Profile Page starts at, whether another page follows it, and the preview
    messages to replace on navigation."""

    user_id: str = ""
    user_name: str = ""
    offsets: list[int] = field(default_factory=list)
    more: list[bool] = field(default_factory=list)
    preview_ids: list[int] = field(default_factory=list)

    def to_info(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "user_name": self.user_name,
            "offsets": self.offsets,
            "more": self.more,
            "preview_ids": self.preview_ids,
        }


@dataclass(slots=True)
class PawchiveProfilePayload:
    """Persisted Pawchive creator profile browsing state: the creator's
    service/id, the offset each visited page starts at, whether another page
    follows, the post ids and their thumbnail URLs, and the preview message
    ids to replace on navigation."""

    service: str = ""
    user_id: str = ""
    user_name: str = ""
    offsets: list[int] = field(default_factory=list)
    more: list[bool] = field(default_factory=list)
    post_ids: list[list[str]] = field(default_factory=list)
    post_thumbs: list[list[str]] = field(default_factory=list)
    preview_ids: list[int] = field(default_factory=list)

    def to_info(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "offsets": self.offsets,
            "more": self.more,
            "post_ids": self.post_ids,
            "post_thumbs": self.post_thumbs,
            "preview_ids": self.preview_ids,
        }


@dataclass(slots=True)
class InlineMediaPayload:
    #: Which downloader the inline query already decided on: "gallery" (the
    #: probe found media), "music" (a Music Request), or "" (probe at tap time).
    plan: str = ""
    preferred_name: str | None = None
    preferred_index: int | None = None
    poster_url: str | None = None
    file_dicts: list[dict[str, Any]] = field(default_factory=list)

    def to_info(self) -> dict[str, Any]:
        return {
            "plan": self.plan,
            "preferred_name": self.preferred_name,
            "preferred_index": self.preferred_index,
            "poster_url": self.poster_url,
            "file_dicts": self.file_dicts,
        }


@dataclass(slots=True)
class MusicPayload:
    kind: str
    name: str
    count: int

    def to_info(self) -> dict[str, Any]:
        return {"kind": self.kind, "name": self.name, "count": self.count}

@dataclass(slots=True)
class CataloguePayload:
    """Persisted Artist Card and album browsing state."""

    provider: str = ""
    artist_id: str = ""
    name: str = ""
    cover_url: str = ""
    artist_url: str = ""
    listeners: int = 0
    top_tracks: list[dict[str, Any]] = field(default_factory=list)
    albums: list[dict[str, Any]] = field(default_factory=list)
    album: dict[str, Any] = field(default_factory=dict)
    album_tracks: list[dict[str, Any]] = field(default_factory=list)
    parent_token: str = ""

    def to_info(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class ProbePayload:
    """Raw yt-dlp probe metadata for the format/auto routes."""

    info: dict[str, Any] = field(default_factory=dict)

    def to_info(self) -> dict[str, Any]:
        return self.info


@dataclass(slots=True)
class DirectPayload:
    """Direct-download hints; may carry yt-dlp metadata when the probe ran."""

    info: dict[str, Any] = field(default_factory=dict)

    @property
    def ext(self) -> str | None:
        # yt-dlp "unknown_video" is a fallback marker, not a real extension.
        ext = str(self.info.get("ext") or "").lower()
        return ext if ext and not ext.startswith("unknown") else None
    def to_info(self) -> dict[str, Any]:
        return self.info


RequestPayload = Union[
    GalleryPayload,
    InlineGalleryPayload,
    PixivProfilePayload,
    PawchiveProfilePayload,
    InlineMediaPayload,
    MusicPayload,
    CataloguePayload,
    ProbePayload,
    DirectPayload,
]


def request_payload(request_type: RequestType, info: dict[str, Any]) -> RequestPayload:
    """Decode the legacy ``info`` dict into the variant's payload. Unknown
    keys are ignored so stale request files keep resolving."""
    if request_type is RequestType.GALLERY_MEDIA:
        return GalleryPayload(
            url_media=list(info.get("url_media") or []),
            content=info.get("content"),
            file_dicts=list(info.get("file_dicts") or []),
        )
    if request_type is RequestType.INLINE_GALLERY:
        return InlineGalleryPayload(
            photos=list(info.get("photos") or []),
            caption=info.get("caption"),
            file_dicts=list(info.get("file_dicts") or []),
            page_media_index=list(info.get("page_media_index") or []),
        )
    if request_type is RequestType.INLINE_MEDIA:
        return InlineMediaPayload(
            plan=str(info.get("plan") or ""),
            preferred_name=info.get("preferred_name"),
            preferred_index=info.get("preferred_index"),
            poster_url=info.get("poster_url"),
            file_dicts=list(info.get("file_dicts") or []),
        )
    if request_type is RequestType.MORNYE:
        return MusicPayload(
            kind=info.get("kind", ""),
            name=info.get("name", ""),
            count=int(info.get("count") or 0),
        )
    if request_type is RequestType.CATALOGUE_BROWSE:
        return CataloguePayload(
            provider=info.get("provider", ""),
            artist_id=info.get("artist_id", ""),
            name=info.get("name", ""),
            cover_url=info.get("cover_url", ""),
            artist_url=info.get("artist_url", ""),
            listeners=int(info.get("listeners") or 0),
            top_tracks=list(info.get("top_tracks") or []),
            albums=list(info.get("albums") or []),
            album=dict(info.get("album") or {}),
            album_tracks=list(info.get("album_tracks") or []),
            parent_token=info.get("parent_token", ""),
        )
    if request_type is RequestType.DIRECT_DOWNLOAD:
        return DirectPayload(dict(info))
    if request_type is RequestType.PIXIV_PROFILE:
        return PixivProfilePayload(
            user_id=str(info.get("user_id") or ""),
            user_name=str(info.get("user_name") or ""),
            offsets=[int(item) for item in info.get("offsets") or []],
            more=[bool(item) for item in info.get("more") or []],
            preview_ids=[int(item) for item in info.get("preview_ids") or []],
        )
    if request_type is RequestType.PAWCHIVE_PROFILE:
        return PawchiveProfilePayload(
            service=str(info.get("service") or ""),
            user_id=str(info.get("user_id") or ""),
            user_name=str(info.get("user_name") or ""),
            offsets=[int(item) for item in info.get("offsets") or []],
            more=[bool(item) for item in info.get("more") or []],
            post_ids=[
                [str(item) for item in page] for page in info.get("post_ids") or []
            ],
            post_thumbs=[
                [str(item) for item in page] for page in info.get("post_thumbs") or []
            ],
            preview_ids=[int(item) for item in info.get("preview_ids") or []],
        )
    return ProbePayload(dict(info))


@dataclass(slots=True)
class ParsedInput:
    source_url: str
    custom_file_name: str | None = None
    username: str | None = None
    password: str | None = None


@dataclass(slots=True)
class DownloadOption:
    option_id: str
    label: str
    send_type: str
    format_id: str | None = None
    file_ext: str | None = None
    audio_quality: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "DownloadOption":
        # Request files on disk may predate the removal of `mode`; unknown
        # keys are dropped so a stale token resolves instead of raising.
        known = {"option_id", "label", "send_type", "format_id", "file_ext", "audio_quality"}
        return cls(**{key: payload[key] for key in known if key in payload})


@dataclass(slots=True)
class StoredRequest:
    token: str
    request_type: RequestType | str
    parsed_input: ParsedInput
    options: list[DownloadOption] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.request_type = RequestType(self.request_type)

    @property
    def payload(self) -> RequestPayload:
        request_type = self.request_type
        if not isinstance(request_type, RequestType):
            request_type = RequestType(request_type)
        return request_payload(request_type, self.info)

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "request_type": str(self.request_type),
            "parsed_input": asdict(self.parsed_input),
            "options": [option.to_dict() for option in self.options],
            "info": self.payload.to_info(),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "StoredRequest":
        return cls(
            token=payload["token"],
            request_type=RequestType(payload["request_type"]),
            parsed_input=ParsedInput(**payload["parsed_input"]),
            options=[DownloadOption.from_dict(item) for item in payload["options"]],
            info=payload.get("info", {}),
        )


@dataclass(slots=True)
class DownloadArtifact:
    path: Path
    file_name: str
    send_type: str
    caption: str
    duration: int | None = None
    width: int | None = None
    height: int | None = None
    # Audio (FLAC/MP3) display metadata for Telegram's player, plus an
    # embedded-cover extract used as the audio thumbnail.
    audio_title: str | None = None
    audio_performer: str | None = None
    cover_path: Path | None = None


@dataclass(slots=True)
class CachedMedia:
    file_id: str
    send_type: str
    file_name: str
    caption: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CachedMedia":
        return cls(**payload)


class FileTooLargeError(RuntimeError):
    """Raised when a download exceeds Telegram's upload size limit."""
