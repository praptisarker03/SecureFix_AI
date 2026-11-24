"""
Safe .zip extraction for uploaded projects.

An uploaded zip is untrusted. This module blocks the usual attacks:
  * zip slip    - entries like "../../app/main.py" that escape the target folder
  * zip bombs   - tiny archives that unpack to gigabytes
  * symlinks    - links pointing at files outside the folder
and keeps only source files for the chosen language.
"""

import stat
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import List

LANGUAGE_EXTENSIONS = {
    "python": {".py"},
    "javascript": {".js", ".jsx", ".mjs", ".cjs"},
    "typescript": {".ts", ".tsx", ".js", ".jsx"},
    "php": {".php"},
    "java": {".java"},
}

# Folders that hold dependencies or build output, not the user's own code
SKIPPED_DIRS = {
    "node_modules", "vendor", "venv", ".venv", "env", "__pycache__",
    ".git", "dist", "build", "target", ".next", ".idea", ".vscode",
}

MAX_SINGLE_FILE_BYTES = 2 * 1024 * 1024  # 2 MB; larger "source" files are usually generated


class ArchiveError(Exception):
    """The upload is not a usable, safe zip archive. The message is shown to the user."""


@dataclass
class ExtractResult:
    files: List[str] = field(default_factory=list)  # relative paths kept
    skipped: int = 0                                 # entries ignored (other types, deps, too big)
    total_bytes: int = 0


def _safe_relative_path(name: str) -> PurePosixPath:
    """Return the entry's path if it stays inside the target folder, else raise."""
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts or (path.parts and ":" in path.parts[0]):
        raise ArchiveError(f"Unsafe path in archive: {name}")
    return path


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


def safe_extract(
    zip_path: Path,
    dest: Path,
    language: str,
    max_total_bytes: int,
    max_files: int,
) -> ExtractResult:
    if language not in LANGUAGE_EXTENSIONS:
        raise ArchiveError(f"Unsupported language: {language}")
    extensions = LANGUAGE_EXTENSIONS[language]

    try:
        archive = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise ArchiveError("The file is not a valid .zip archive") from exc

    result = ExtractResult()
    dest = dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)

    with archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            if info.flag_bits & 0x1:
                raise ArchiveError("Password-protected archives are not supported")

            rel = _safe_relative_path(info.filename)

            if (
                _is_symlink(info)
                or any(part in SKIPPED_DIRS for part in rel.parts[:-1])
                or rel.suffix.lower() not in extensions
                or info.file_size > MAX_SINGLE_FILE_BYTES
            ):
                result.skipped += 1
                continue

            if len(result.files) >= max_files:
                raise ArchiveError(f"Too many source files (limit {max_files})")

            target = (dest / rel).resolve()
            if not target.is_relative_to(dest):  # second line of defence against zip slip
                raise ArchiveError(f"Unsafe path in archive: {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)

            # Count real bytes while copying; the size in the zip header can lie.
            written = 0
            with archive.open(info) as src, open(target, "wb") as out:
                while chunk := src.read(64 * 1024):
                    written += len(chunk)
                    result.total_bytes += len(chunk)
                    if written > MAX_SINGLE_FILE_BYTES or result.total_bytes > max_total_bytes:
                        raise ArchiveError(
                            f"Archive is too large when unpacked (limit {max_total_bytes // (1024 * 1024)} MB)"
                        )
                    out.write(chunk)

            result.files.append(rel.as_posix())

    if not result.files:
        raise ArchiveError(f"No {language} source files found in the archive")
    return result
