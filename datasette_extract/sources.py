"""Turn files into the text and images that rows can be extracted from."""

from dataclasses import dataclass, field

from datasette.plugins import pm
from datasette.utils import await_me_maybe

TEXT_EXTENSIONS = (
    ".txt .text .md .markdown .rst .csv .tsv .json .jsonl .ndjson .html .htm "
    ".xml .yaml .yml .log"
).split()
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


@dataclass
class Chunk:
    """
    One piece of a file, such as a page.

    ``images`` is a list of ``(content_type, bytes)``. ``page`` and ``url``
    identify the piece to a person checking a row against its source.
    """

    text: str | None = None
    images: list[tuple[str, bytes]] = field(default_factory=list)
    label: str = ""
    page: int | None = None
    url: str | None = None


class ExtractSource:
    """
    Base class for things that can read a kind of file.

    ``file`` is a ``datasette_files.File``. Callers check that the actor is
    allowed to read it before calling ``chunks()``.
    """

    name: str

    async def can_handle(self, file) -> bool:
        raise NotImplementedError

    async def chunks(self, datasette, file, actor) -> list[Chunk]:
        raise NotImplementedError


def _mime(file):
    return (file.content_type or "").partition(";")[0].strip().lower()


def _extension(file):
    name = (file.filename or "").lower()
    return "." + name.rpartition(".")[2] if "." in name else ""


class TextSource(ExtractSource):
    name = "text"
    max_bytes = 5 * 1024 * 1024

    async def can_handle(self, file):
        return _mime(file).startswith("text/") or _extension(file) in TEXT_EXTENSIONS

    async def chunks(self, datasette, file, actor):
        content = await file.read(max_bytes=self.max_bytes + 1)
        if len(content) > self.max_bytes:
            raise ValueError("This text file is larger than 5 MB")
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("latin-1")
        return [Chunk(text=text, url=datasette.urls.path(f"/-/files/{file.id}"))]


class ImageSource(ExtractSource):
    name = "image"
    max_bytes = 20 * 1024 * 1024

    async def can_handle(self, file):
        return self._type(file) is not None

    def _type(self, file):
        mime = _mime(file)
        if mime in IMAGE_TYPES.values():
            return mime
        return IMAGE_TYPES.get(_extension(file))

    async def chunks(self, datasette, file, actor):
        content = await file.read(max_bytes=self.max_bytes + 1)
        if len(content) > self.max_bytes:
            raise ValueError("This image is larger than 20 MB")
        return [
            Chunk(
                images=[(self._type(file), content)],
                url=datasette.urls.path(f"/-/files/{file.id}"),
            )
        ]


async def get_sources(datasette):
    """Sources from plugins, then the built-in ones."""
    sources = []
    for result in pm.hook.register_extract_sources(datasette=datasette):
        sources.extend(await await_me_maybe(result) or [])
    return [*sources, TextSource(), ImageSource()]


async def source_for(datasette, file):
    for source in await get_sources(datasette):
        if await source.can_handle(file):
            return source
