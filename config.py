from __future__ import annotations

import os
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent


def _default_apk_dir() -> str:
    env_dir = os.environ.get("TXA_OUT_DIR", "").strip()
    if env_dir:
        return str(Path(env_dir).expanduser())

    mt2_dir = Path("/storage/emulated/0/MT2/apks")
    if mt2_dir.parent.exists():
        return str(mt2_dir)

    downloads = Path.home() / "storage" / "downloads"
    if downloads.exists():
        return str(downloads / "TXA-Auto-Patch-Output")

    return str(REPO_ROOT / "output")


APP_PROFILES: list[dict[str, Any]] = [
    {
        "id": "cricz_tv",
        "name": "CricZ TV",
        "package_name": "com.pro.cricztv",
        "output_suffix": "_unsigned_mod.apk",
    },
    {
        "id": "remini",
        "name": "Remini",
        "package_name": "com.bigwinepot.nwdn.international",
        "output_suffix": "_unsigned_mod.apk",
    },
    {
        "id": "inshot",
        "name": "InShot - Video Editor & Maker",
        "package_name": "com.camerasideas.instashot",
        "output_suffix": "_unsigned_mod.apk",
    },
    {
        "id": "pixellab",
        "name": "PixelLab",
        "package_name": "com.imaginstudio.imagetools.pixellab",
        "output_suffix": "_unsigned_mod.apk",
    },
]

OUTPUT_SETTINGS: dict[str, Any] = {
    "no_sign": True,
    "default_apk_dir": _default_apk_dir(),
    "verify_output_hash": True,
}


def list_profiles() -> list[dict[str, Any]]:
    return [dict(item) for item in APP_PROFILES]


def get_profile_by_id(profile_id: str | None) -> dict[str, Any] | None:
    if not profile_id:
        return None
    target = str(profile_id).strip().lower()
    for item in APP_PROFILES:
        if str(item.get("id", "")).strip().lower() == target:
            return dict(item)
    return None


def get_output_settings() -> dict[str, Any]:
    cfg = dict(OUTPUT_SETTINGS)
    cfg["default_apk_dir"] = _default_apk_dir()
    return cfg
