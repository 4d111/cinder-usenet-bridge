"""Shared media rules and path-safe completed-file inspection."""

from pathlib import Path
import re

FORMAT_BY_EXTENSION = {
    ".epub": ("epub", "application/epub+zip"),
    ".pdf": ("pdf", "application/pdf"),
    ".mobi": ("mobi", "application/x-mobipocket-ebook"),
    ".azw3": ("azw3", "application/octet-stream"),
    ".cbz": ("cbz", "application/vnd.comicbook+zip"),
    ".cbr": ("cbr", "application/vnd.comicbook-rar"),
    ".m4b": ("m4b", "audio/mp4"),
    ".mp3": ("mp3", "audio/mpeg"),
    ".m4a": ("m4a", "audio/mp4"),
    ".flac": ("flac", "audio/flac"),
    ".ogg": ("ogg", "audio/ogg"),
    ".opus": ("opus", "audio/ogg"),
    ".aac": ("aac", "audio/aac"),
    ".wav": ("wav", "audio/x-wav"),
    ".zip": ("zip", "application/zip"),
    ".rar": ("rar", "application/vnd.rar"),
}
AUDIO_EXTENSIONS = {".m4b", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wav"}
READING_EXTENSIONS = {".epub", ".pdf", ".mobi", ".azw3", ".cbz", ".cbr"}
ARCHIVE_EXTENSIONS = {".zip", ".rar"}
KIND_EXTENSIONS = {
    "audiobook": AUDIO_EXTENSIONS,
    "ebook": {".epub", ".pdf", ".mobi", ".azw3"},
    "magazine": {".epub", ".pdf"},
    "comic": READING_EXTENSIONS,
    "manga": READING_EXTENSIONS,
}
MEDIA_PREFERENCE = {
    "audiobook": [".m4b", ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wav"],
    "ebook": [".epub", ".pdf", ".mobi", ".azw3"],
    "magazine": [".pdf", ".epub"],
    "comic": [".cbz", ".cbr", ".epub", ".pdf"],
    "manga": [".cbz", ".cbr", ".epub", ".pdf"],
}
MAX_FILES = 5000


def natural_key(value):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", value)]


def detect_release_format(title, kind):
    """Infer expected media from a release title, never label the NZB as media."""
    matches = []
    for extension in FORMAT_BY_EXTENSION:
        if re.search(r"(?<![a-z0-9])" + re.escape(extension[1:]) + r"(?![a-z0-9])", title, re.I):
            matches.append(FORMAT_BY_EXTENSION[extension][0])
    matches = list(dict.fromkeys(matches))
    return matches[0] if len(matches) == 1 else kind


def inspect_completed_folder(folder, kind, root=None):
    """Return safe, naturally sorted files under one completed job folder."""
    folder = Path(folder).resolve(strict=True)
    root = Path(root).resolve(strict=True) if root is not None else folder
    folder.relative_to(root)
    if folder == root and root.name.lower() == "cinder":
        raise ValueError("Expected a completed job folder, not the category root")
    if not folder.is_dir():
        raise ValueError("Completed job folder does not exist")
    files = []
    for candidate in folder.rglob("*"):
        try:
            resolved = candidate.resolve(strict=True)
            if not resolved.is_file():
                continue
            resolved.relative_to(folder)
        except (OSError, ValueError):
            continue
        extension = resolved.suffix.lower()
        if extension not in FORMAT_BY_EXTENSION or extension not in KIND_EXTENSIONS[kind] | ARCHIVE_EXTENSIONS:
            continue
        files.append({
            "path": str(resolved),
            "relativePath": resolved.relative_to(folder).as_posix(),
            "name": resolved.name,
            "format": FORMAT_BY_EXTENSION[extension][0],
            "mime": FORMAT_BY_EXTENSION[extension][1],
            "size": resolved.stat().st_size,
        })
    files.sort(key=lambda item: natural_key(item["relativePath"]))
    if not files:
        raise ValueError("No supported ebook, comic, magazine, archive or audio files")
    if len(files) > MAX_FILES:
        raise ValueError("Release contains too many files to import safely")
    return files


def choose_file_index(files, kind, requested=None):
    """Prefer a reader-supported media file over an incidental archive."""
    if requested is not None and requested != "":
        try:
            index = int(requested)
        except (TypeError, ValueError) as exc:
            raise ValueError("File index must be a nonnegative integer") from exc
        if index < 0 or index >= len(files):
            raise ValueError("File index is outside the completed file list")
        return index
    extensions = [str(record["path"]).lower().rsplit(".", 1)[-1] for record in files]
    supported = KIND_EXTENSIONS[kind]
    for preferred in MEDIA_PREFERENCE[kind]:
        for index, extension in enumerate(extensions):
            if extension == preferred[1:] and preferred in supported:
                return index
    for index, extension in enumerate(extensions):
        if "." + extension in supported:
            return index
    return 0
