from __future__ import annotations

from typing import Any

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
]

OUTPUT_SETTINGS: dict[str, Any] = {
    "no_sign": True,
    "default_apk_dir": "/storage/emulated/0/MT2/apks",
    "verify_output_hash": True,
}


def list_profiles() -> list[dict[str, Any]]:
    return [dict(item) for item in APP_PROFILES]


def get_profile_by_id(profile_id: str) -> dict[str, Any] | None:
    for item in APP_PROFILES:
        if item.get("id") == profile_id:
            return dict(item)
    return None
