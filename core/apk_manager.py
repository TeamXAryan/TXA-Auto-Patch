from __future__ import annotations

import hashlib
from pathlib import Path
import zipfile


def validate_apk(path_text: str, allow_bundle: bool = False) -> tuple[bool, str, Path | None]:
    raw = str(path_text).strip().strip('"').strip("'")
    if not raw:
        return False, "No path was provided.", None

    path = Path(raw).expanduser()
    suffix = path.suffix.lower()
    valid_exts = {".apk", ".apks", ".xapk", ".zip"} if allow_bundle else {".apk"}

    try:
        if not path.is_file() or suffix not in valid_exts:
            expected = "APK or bundle (.apks/.xapk/.zip)" if allow_bundle else ".apk file"
            return False, f"Enter an existing {expected}.", None

        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if suffix == ".apk" and "AndroidManifest.xml" not in names:
                return False, "AndroidManifest.xml was not found.", None
    except (OSError, zipfile.BadZipFile) as exc:
        return False, f"Cannot read archive: {exc}", None

    return True, "Archive opened successfully.", path


def inspect_apk(apk_path: str | Path) -> dict[str, object]:
    path = Path(apk_path).expanduser()
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)

    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()

    return {
        "file_name": path.name,
        "size_bytes": path.stat().st_size,
        "archive_entries": len(names),
        "dex_files": [n for n in names if n.endswith(".dex")],
        "native_libraries": [n for n in names if n.startswith("lib/") and n.endswith(".so")],
        "smali_files": sum(n.endswith(".smali") for n in names),
        "sha256": digest.hexdigest(),
    }
