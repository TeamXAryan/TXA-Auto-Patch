from __future__ import annotations

import importlib
import os
from pathlib import Path
import shutil
import sys
import time
from typing import Any

import config as _config

APP_NAME = "TXA AUTO PATCH"
APP_TAGLINE = "Bundle Merge • Optimize • DEX Patch"
APP_VERSION = "v1.0"

# Clean 3-line block banner (~46 cols wide) — never wraps on mobile Termux
MINI_BANNER = (
    "╔╦╗═╗ ╦╔═╗  ╔═╗╦ ╦╔╦╗╔═╗  ╔═╗╔═╗╔╦╗╔═╗╦ ╦\n"
    " ║ ╔╩╦╝╠═╣  ╠═╣║ ║ ║ ║ ║  ╠═╝╠═╣ ║ ║  ╠═╣\n"
    " ╩ ╩ ╚═╝ ╩  ╩ ╩╚═╝ ╩ ╚═╝  ╩  ╩ ╩ ╩ ╚═╝╩ ╩"
)


def _term_width() -> int:
    try:
        cols = shutil.get_terminal_size(fallback=(54, 24)).columns
    except Exception:
        cols = 54
    return max(42, min(cols, 76))


def _output_settings() -> dict[str, Any]:
    raw = getattr(_config, "OUTPUT_SETTINGS", None)
    if isinstance(raw, dict):
        return raw
    return {
        "no_sign": True,
        "default_apk_dir": "/storage/emulated/0/MT2/apks",
        "verify_output_hash": True,
    }


def _list_profiles() -> list[dict[str, Any]]:
    fn = getattr(_config, "list_profiles", None)
    if callable(fn):
        items = fn()
        if isinstance(items, (list, tuple)):
            return [dict(x) for x in items if isinstance(x, dict)]
    raw_profiles = getattr(_config, "APP_PROFILES", None)
    if isinstance(raw_profiles, (list, tuple)):
        return [dict(x) for x in raw_profiles if isinstance(x, dict)]
    return []


def _get_profile_by_id(profile_id: str) -> dict[str, Any] | None:
    fn = getattr(_config, "get_profile_by_id", None)
    if callable(fn):
        res = fn(profile_id)
        if isinstance(res, dict):
            return res
    for prof in _list_profiles():
        if prof.get("id") == profile_id:
            return prof
    return None


def _use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


def _c(text: str, code: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def _tool_dirs() -> tuple[Path, ...]:
    prefix = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
    custom = os.environ.get("AUTOPATCH_TOOLS_DIR", "").strip()
    repo_root = Path(__file__).resolve().parent.parent
    cwd = Path.cwd()

    items: list[Path] = []
    if custom:
        items.append(Path(custom))
    items.extend(
        [
            repo_root / "Tools",
            repo_root / "tools",
            cwd / "Tools",
            cwd / "tools",
            prefix / "share/auto-patch/tools",
            prefix / "share/java",
            prefix / "lib",
            Path.home() / ".local/share/auto-patch/tools",
            repo_root,
            cwd,
        ]
    )

    unique: list[Path] = []
    seen: set[str] = set()
    for p in items:
        key = str(p.resolve()) if p.exists() else str(p)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    return tuple(unique)


def _clear_screen() -> None:
    if sys.stdout.isatty():
        print("\033[2J\033[H", end="", flush=True)


def _detect_tools() -> dict[str, str]:
    status: dict[str, str] = {
        "APKEditor": "missing",
        "apktool": "missing",
        "baksmali": "missing",
        "smali": "missing",
        "java": shutil.which("java") or "missing",
        "zipalign": shutil.which("zipalign") or "optional",
    }

    for folder in _tool_dirs():
        if not folder.is_dir():
            continue
        jars = sorted(
            (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".jar"),
            key=lambda p: p.name.lower(),
        )
        for jar in jars:
            name = jar.name.lower()
            full_path = str(jar)
            if "apkeditor" in name and status["APKEditor"] == "missing":
                status["APKEditor"] = full_path
            elif "apktool" in name and status["apktool"] == "missing":
                status["apktool"] = full_path
            elif "baksmali" in name and status["baksmali"] == "missing":
                status["baksmali"] = full_path
            elif (
                name.startswith("smali")
                and "bak" not in name
                and status["smali"] == "missing"
            ):
                status["smali"] = full_path

    return status


def _truncate_middle(text: str, max_len: int) -> str:
    if max_len <= 4 or len(text) <= max_len:
        return text
    keep = (max_len - 1) // 2
    return f"{text[:keep]}…{text[-(max_len - keep - 1):]}"


def _badge(label: str, ok: bool, optional: bool = False) -> str:
    if ok:
        return _c(f"✓ {label}", "92;1")
    if optional:
        return _c(f"~ {label}", "93;1")
    return _c(f"✗ {label}", "91;1")


def _render_header(tools: dict[str, str], default_dir: str) -> None:
    w = _term_width()
    top = _c("╭" + "─" * (w - 2) + "╮", "96;1")
    mid = _c("├" + "─" * (w - 2) + "┤", "90")
    bot = _c("╰" + "─" * (w - 2) + "╯", "96;1")

    print(top)
    if w >= 52:
        for line in MINI_BANNER.splitlines():
            pad = max(0, (w - 2 - len(line)) // 2)
            print(
                _c("│", "96;1")
                + " " * pad
                + _c(line, "96;1")
                + " " * max(0, w - 2 - pad - len(line))
                + _c("│", "96;1")
            )
    else:
        title = f" {APP_NAME} "
        pad = max(0, (w - 2 - len(title)) // 2)
        print(
            _c("│", "96;1")
            + " " * pad
            + _c(title, "97;1")
            + " " * max(0, w - 2 - pad - len(title))
            + _c("│", "96;1")
        )

    tag = _truncate_middle(f"{APP_TAGLINE}  •  {APP_VERSION}", w - 4)
    tpad = max(0, (w - 2 - len(tag)) // 2)
    print(
        _c("│", "96;1")
        + " " * tpad
        + _c(tag, "97")
        + " " * max(0, w - 2 - tpad - len(tag))
        + _c("│", "96;1")
    )
    print(mid)

    java_ok = tools["java"] != "missing"
    editor_ok = tools["APKEditor"] != "missing"
    smali_ok = tools["baksmali"] != "missing" and tools["smali"] != "missing"
    align_ok = tools["zipalign"] not in ("missing", "optional")

    status_line = "  " + "   ".join(
        [
            _badge("Java", java_ok),
            _badge("APKEditor", editor_ok),
            _badge("Smali", smali_ok),
            _badge("zipalign", align_ok, optional=True),
        ]
    )
    print(status_line)

    dir_disp = _truncate_middle(default_dir, max(16, w - 11))
    print(f"  {_c('DIR :', '96;1')} {_c(dir_disp, '97')}")
    print(bot)


def _print_progress(pct: int, stage: str, detail: str) -> None:
    w = _term_width()
    clamped = max(0, min(100, int(pct)))
    bar_len = 14 if w < 58 else 22
    filled = int((clamped / 100) * bar_len)
    bar = _c("━" * filled, "96;1") + _c("┄" * (bar_len - filled), "90")
    ts = _c(time.strftime("%H:%M:%S"), "94")
    pct_str = _c(f"{clamped:3d}%", "93;1")
    msg = _truncate_middle(f"{stage}: {detail}", max(14, w - bar_len - 21))
    print(f"  {ts} [{bar}] {pct_str} {_c(msg, '97')}", flush=True)


def _load_runner(profile_id: str):
    module_map = {
        "remini": "apps.remini",
        "cricz_tv": "apps.cricz_tv",
    }
    mod_name = module_map.get(profile_id, f"apps.{profile_id}")
    module = importlib.import_module(mod_name)
    runner = getattr(module, "run_mod", None)
    if not callable(runner):
        raise AttributeError(f"`{mod_name}.run_mod` পাওয়া যায়নি।")
    return runner


def _resolve_input_path(raw_input: str, default_dir: str) -> str:
    cleaned = raw_input.strip().strip("'\"")
    candidate = Path(cleaned)
    if candidate.is_absolute() or candidate.exists():
        return str(candidate)
    fallback = Path(default_dir) / cleaned
    return str(fallback) if fallback.exists() else str(candidate)


def _print_summary(result: dict[str, Any], out_cfg: dict[str, Any]) -> None:
    w = _term_width()
    inner = w - 4
    print("\n" + _c("╭" + "─" * (w - 2) + "╮", "96;1"))

    if not result.get("ok"):
        print(f"  {_c('✗ BUILD FAILED', '91;1')}")
        print(_c("├" + "─" * (w - 2) + "┤", "90"))
        err = _truncate_middle(
            str(result.get("error", "Unknown error")), max(14, inner - 9)
        )
        print(f"  {_c('Error :', '91;1')} {_c(err, '97')}")
        print(_c("╰" + "─" * (w - 2) + "╯", "96;1"))
        return

    summary = result.get("summary")
    pkg = getattr(summary, "package_name", "") if summary is not None else ""
    no_sign = (
        getattr(summary, "no_sign", out_cfg.get("no_sign", True))
        if summary is not None
        else out_cfg.get("no_sign", True)
    )
    notes = getattr(summary, "notes", "") if summary is not None else ""
    out_apk = str(result.get("output_apk", ""))

    print(f"  {_c('✓ BUILD SUCCEEDED', '92;1')}")
    print(_c("├" + "─" * (w - 2) + "┤", "90"))
    rows = [
        ("Engine", str(result.get("mode", "N/A")), "96;1"),
        ("Patches", f"{result.get('replacements', 0)} replacement(s)", "97"),
        ("Package", pkg, "97"),
        ("Signed", "No (unsigned)" if no_sign else "Yes", "93;1"),
        ("Output", out_apk, "92"),
    ]
    if notes:
        rows.append(("Notes", notes, "97"))

    for label, val, col in rows:
        disp = _truncate_middle(val, max(12, inner - 10))
        print(f"  {_c(f'{label:<8}:', '96')} {_c(disp, col)}")
    print(_c("╰" + "─" * (w - 2) + "╯", "96;1"))


def _print_tools_table(tools: dict[str, str]) -> None:
    w = _term_width()
    print("\n" + _c("╭" + "─" * (w - 2) + "╮", "96;1"))
    print(f"  {_c('TOOL DIAGNOSTICS', '93;1')}")
    print(_c("├" + "─" * (w - 2) + "┤", "90"))
    for name, path in tools.items():
        ok = path not in ("missing", "optional")
        tag = (
            _c("READY", "92;1")
            if ok
            else _c(path.upper(), "93;1" if path == "optional" else "91;1")
        )
        disp = _truncate_middle(path, max(12, w - 24))
        print(f"  {_c(f'{name:<10}', '97;1')} {tag:<14} {_c(disp, '97')}")
    print(_c("╰" + "─" * (w - 2) + "╯", "96;1"))


def run_dashboard() -> None:
    out_cfg = _output_settings()
    default_dir = str(out_cfg.get("default_apk_dir", "/storage/emulated/0/MT2/apks"))

    profiles = _list_profiles()
    if not profiles:
        fallback_remini = _get_profile_by_id("remini")
        profiles = [
            fallback_remini
            or {
                "id": "remini",
                "name": "Remini",
                "package_name": "com.bigwinepot.nwdn.international",
                "output_suffix": "_unsigned_mod.apk",
            }
        ]

    w = _term_width()
    while True:
        _clear_screen()
        tools = _detect_tools()
        _render_header(tools, default_dir)

        print(f"\n  {_c('TARGETS', '93;1')}")
        for idx, prof in enumerate(profiles, start=1):
            num = _c(f"[{idx}]", "96;1")
            name = _c(f"{prof['name']:<11}", "97;1")
            pkg = _c(_truncate_middle(prof["package_name"], max(14, w - 22)), "97")
            print(f"    {num} {name} {pkg}")

        print(f"\n  {_c('ACTIONS', '93;1')}")
        print(f"    {_c('[T]', '96;1')} {_c('Tool diagnostics', '97')}")
        print(f"    {_c('[0]', '91;1')} {_c('Exit', '97')}")

        choice = input(f"\n  {_c('Select ›', '96;1')} ").strip().lower()
        if choice == "0":
            print(_c("\n  Bye — TXA AUTO PATCH closed.", "96;1"))
            return

        if choice == "t":
            _print_tools_table(tools)
            input(f"\n  {_c('Press Enter to return...', '97')}")
            continue

        if not choice.isdigit() or not (1 <= int(choice) <= len(profiles)):
            print(_c("  Invalid selection.", "91;1"))
            time.sleep(1.0)
            continue

        profile = profiles[int(choice) - 1]
        raw_input = input(f"\n  {_c(profile['name'], '96;1')} file/path › ").strip()
        if not raw_input:
            continue

        resolved_path = _resolve_input_path(raw_input, default_dir)
        print("")
        try:
            runner = _load_runner(profile["id"])
            result = runner(resolved_path, progress_callback=_print_progress)
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}

        _print_summary(result, out_cfg)
        input(f"\n  {_c('Press Enter to return...', '97')}")


def main() -> None:
    run_dashboard()


if __name__ == "__main__":
    main()
