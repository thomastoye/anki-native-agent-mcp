"""The collection's media folder: store, list and read files.

Files reach AnkiWeb and the person's devices through the background media
sync (sync.py). Two rules come from measured Anki behaviour:

- Never write different bytes under an existing name. Anki's write_data
  would silently store them as `name-<sha1>.ext`, and overwriting the file in
  place is not picked up by media sync (the devices keep the old copy). New
  versions get new names.
- Files used only from templates, CSS or inline SVG (`<image href>`, CSS
  `url()`) are invisible to Anki's media check, which offers to delete them as
  unused, unless their name starts with `_`.
"""

import base64
import binascii
import fnmatch
import hashlib
import os
import re

from anki.collection import Collection, SearchNode
from pydantic import BaseModel, ConfigDict

from .errors import UserError
from .render import contains_script

MAX_FILES = 20
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_CALL_BYTES = 5 * 1024 * 1024
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_NAME = 120
MAX_TEXT_READ = 5 * 1024 * 1024

# Lowercase only: Anki lowercases names on some platforms, and devices with
# case-sensitive file systems would not find "Diagram.png" stored as
# "diagram.png".
_NAME = re.compile(r"[a-z0-9_][a-z0-9._-]*\.[a-z0-9]{1,8}")
# Anki renames these (Windows device names) on write.
_RESERVED = {"con", "prn", "aux", "nul"} | {f"{p}{i}" for p in ("com", "lpt") for i in range(10)}
_JS = {"js", "mjs", "cjs"}
TEXT_TYPES = {"svg", "css", "txt", "html", "htm", "xhtml", "json", "xml", "md", "csv"} | _JS
# MIME subtypes (audio/<subtype>) for MCP audio content.
AUDIO_TYPES = {
    "mp3": "mpeg", "wav": "wav", "ogg": "ogg", "oga": "ogg", "opus": "ogg", "spx": "ogg",
    "m4a": "mp4", "aac": "aac", "flac": "flac",
}  # fmt: skip
MAX_AUDIO_BYTES = 2 * 1024 * 1024
IMAGE_TYPES = {"png": "png", "jpg": "jpeg", "jpeg": "jpeg", "gif": "gif", "webp": "webp"}
# Allowlist: anything else (.xht, .xsl, .shtml, .svgz, …) may be served as a
# document type that runs script without being scanned.
ALLOWED_TYPES = (
    {"png", "apng", "jpg", "jpeg", "jfif", "gif", "webp", "avif", "bmp", "ico", "tif", "tiff"}
    | {"mp3", "ogg", "oga", "opus", "wav", "m4a", "aac", "flac", "spx"}
    | {"mp4", "webm", "mov", "ogv", "ogx", "3gp", "avi", "flv", "mkv", "mpeg", "mpg"}
    | {"woff", "woff2", "ttf", "otf"}
    | TEXT_TYPES
)
# A declared non-UTF-8 encoding (ISO-2022-JP escapes can hide "<script>")
# and control characters other than tab/newline/CR.
_OTHER_ENCODING = re.compile(
    r"""encoding\s*=\s*["']?(?!utf-?8\b)[\w-]+|charset\s*=\s*["']?(?!utf-?8\b)[\w-]+""",
    re.IGNORECASE,
)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class MediaFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str
    text: str | None = None
    data_base64: str | None = None


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _check_new_name(name: str) -> None:
    if (
        len(name) > MAX_NAME
        or not _NAME.fullmatch(name)
        or ".." in name
        or name.split(".", 1)[0] in _RESERVED
    ):
        raise UserError(
            f"File name {name!r} not allowed: use lowercase letters, digits, '.', '_', '-', "
            f"start with a letter, digit or '_', end in an extension, at most {MAX_NAME} "
            "chars (and not a Windows device name such as con or nul)."
        )


def _decode(data: bytes, name: str) -> str:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise UserError(f"{name}: text files must be UTF-8 ({e}).") from e
    if _CONTROL.search(text) or _OTHER_ENCODING.search(text):
        raise UserError(
            f"{name}: text files must be UTF-8, without control characters or a "
            "declared non-UTF-8 encoding/charset."
        )
    return text


def has_script(text: str, ext: str) -> bool:
    """Every text type is scanned: a .txt or .json can still be loaded as a
    document by a browser that sniffs it."""
    if ext in _JS:
        return True
    if ext == "css":
        return contains_script(f"<style>{text}</style>")
    return contains_script(text)


def _data(f: MediaFile) -> bytes:
    if (f.text is None) == (f.data_base64 is None):
        raise UserError("Give exactly one of text or data_base64.")
    if f.text is not None:
        return f.text.encode("utf-8")
    try:
        return base64.b64decode(f.data_base64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise UserError(f"data_base64 is not valid base64: {e}") from e


def store(col: Collection, files: list[MediaFile], allow_script: bool) -> list[dict]:
    if not files:
        raise UserError("No files given.")
    if len(files) > MAX_FILES:
        raise UserError(f"At most {MAX_FILES} files per call; got {len(files)}.")
    results = []
    total = 0
    for f in files:
        res: dict = {"filename": f.filename}
        try:
            _check_new_name(f.filename)
            if _ext(f.filename) not in ALLOWED_TYPES:
                raise UserError(
                    f"File type .{_ext(f.filename)} is not allowed. Allowed: "
                    f"{', '.join(sorted(ALLOWED_TYPES))}."
                )
            data = _data(f)
            if len(data) > MAX_FILE_BYTES:
                raise UserError(f"File is {len(data)} bytes; at most {MAX_FILE_BYTES}.")
            total += len(data)
            if total > MAX_CALL_BYTES:
                raise UserError(f"More than {MAX_CALL_BYTES} bytes in this call; split it.")
            ext = _ext(f.filename)
            text = _decode(data, f.filename) if ext in TEXT_TYPES else None
            if not allow_script and (text is not None and has_script(text, ext)):
                raise UserError(
                    "The file contains JavaScript, which runs on every device the person "
                    "reviews on. Ask the person first; pass allow_script=true only if they agree."
                )
            sha1 = _sha1(data)
            if col.media.have(f.filename):
                existing = _sha1_file(_path(col, f.filename))
                if existing != sha1:
                    raise UserError(
                        f"{f.filename!r} exists with different content (sha1 {existing}). Media "
                        "files are never overwritten (devices would keep the old copy): store "
                        "the new version under a new name, e.g. with a _v2 suffix, and update "
                        "the references with find_replace."
                    )
                results.append(res | {"status": "unchanged", "bytes": len(data), "sha1": sha1})
                continue
            written = col.media.write_data(f.filename, data)
            if written != f.filename:
                # Anki normalised the name; do not leave an orphan to sync.
                col.media.trash_files([written])
                raise UserError(
                    f"Anki would store {f.filename!r} as {written!r}; nothing was stored. "
                    "Choose another name."
                )
            results.append(res | {"status": "created", "bytes": len(data), "sha1": sha1})
        except UserError as e:
            results.append(res | {"error": str(e)})
    return results


def list_files(col: Collection, pattern: str, limit: int, offset: int) -> dict:
    folder = col.media.dir()
    with os.scandir(folder) as it:
        entries = sorted(
            (e for e in it if e.is_file() and fnmatch.fnmatchcase(e.name, pattern or "*")),
            key=lambda e: e.name,
        )
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    page = entries[offset : offset + limit]
    nxt = offset + len(page) if offset + len(page) < len(entries) else None
    return {
        "total": len(entries),
        "offset": offset,
        "returned": len(page),
        "next_offset": nxt,
        "files": [
            {"filename": e.name, "bytes": e.stat().st_size, "mtime": int(e.stat().st_mtime)}
            for e in page
        ],
    }


def _path(col: Collection, name: str) -> str:
    if not name or "/" in name or "\\" in name or name.startswith(".") or "\0" in name:
        raise UserError(f"Not a media file name: {name!r}")
    folder = os.path.realpath(col.media.dir())
    path = os.path.realpath(os.path.join(folder, name))
    # The exact name must be listed: on a case-insensitive file system "A.PNG"
    # would otherwise open "a.png", a reference other devices cannot resolve.
    if (
        os.path.dirname(path) != folder
        or not os.path.isfile(path)
        or name not in os.listdir(folder)
    ):
        raise UserError(f"No media file {name!r}. Use list_media to see the names.")
    return path


def _sha1_file(path: str) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _used_by(col: Collection, name: str) -> int:
    """Notes whose fields reference the file the way Anki tracks it (<img
    src>, [sound:]); a substring search narrows the candidates first."""
    count = 0
    for nid in col.find_notes(col.build_search_string(SearchNode(literal_text=name))):
        note = col.get_note(nid)
        if name in col.media.files_in_str(note.mid, "\x1f".join(note.fields)):
            count += 1
    return count


def get(store, name: str, max_chars: int, include_audio: bool = False) -> dict:
    """Metadata, plus the text of text files; the bytes of raster images go
    under `_image` (and of audio, when asked, under `_audio`) for the tool
    layer to send as MCP image/audio content."""
    col = store.col
    path = _path(col, name)
    size = os.path.getsize(path)
    ext = _ext(name)
    used = _used_by(col, name)
    out: dict = {"filename": name, "bytes": size, "sha1": _sha1_file(path), "used_by_notes": used}
    if ext in TEXT_TYPES and size <= MAX_TEXT_READ:
        with open(path, "rb") as fh:
            text = fh.read().decode("utf-8-sig", "replace")
        limit = max(100, int(max_chars))
        if len(text) > limit:
            out["text"] = f"{text[:limit]}…[+{len(text) - limit} chars]"
            out["truncated"] = True
        else:
            out["text"] = text
        out["contains_script"] = has_script(text, ext)
    elif ext in TEXT_TYPES:
        out["note"] = f"Text file larger than {MAX_TEXT_READ} bytes; not sent."
    elif ext in IMAGE_TYPES:
        if size > MAX_IMAGE_BYTES:
            out["note"] = f"Image larger than {MAX_IMAGE_BYTES} bytes; not sent."
        else:
            with open(path, "rb") as fh:
                out["_image"] = (fh.read(), IMAGE_TYPES[ext])
    elif ext in AUDIO_TYPES and include_audio:
        if size > MAX_AUDIO_BYTES:
            out["note"] = f"Audio larger than {MAX_AUDIO_BYTES} bytes; not sent."
        else:
            with open(path, "rb") as fh:
                out["_audio"] = (fh.read(), AUDIO_TYPES[ext])
    elif ext in AUDIO_TYPES:
        out["note"] = "Audio file; only metadata is returned (include_audio=true sends it)."
    else:
        out["note"] = "Binary file; only metadata is returned."
    if not used and not name.startswith("_"):
        out["unused_warning"] = (
            "No note references this file (as <img src> or [sound:]). Anki's Check Media "
            "would offer to delete it, unless it is used from a template/CSS, in which "
            "case its name should start with '_'."
        )
    return out
