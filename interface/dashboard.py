from __future__ import annotations

import importlib
import inspect
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    import config as _config
except Exception:
    _config = None  # type: ignore[assignment]


APP_NAME = "TXA AUTO PATCH"
APP_TAGLINE = "Bundle Merge • Optimize • DEX Patch"
APP_VERSION = "v1.0"

MINI_BANNER = (
    "╔╦╗═╗ ╦╔═╗  ╔═╗╦ ╦╔╦╗╔═╗  ╔═╗╔═╗╔╦╗╔═╗╦ ╦\n"
    " ║ ╔╩╦╝╠═╣  ╠═╣║ ║ ║ ║ ║  ╠═╝╠═╣ ║ ║  ╠═╣\n"
    " ╩ ╩ ╚═╝ ╩  ╩ ╩╚═╝ ╩ ╚═╝  ╩  ╩ ╩ ╩ ╚═╝╩ ╩"
)

FALLBACK_PROFILES: list[dict[str, Any]] = [
    {
        "id": "remini",
        "name": "Remini",
        "package_name": "com.bigwinepot.nwdn.international",
        "output_suffix": "_unsigned_mod.apk",
    },
    {
        "id": "inshot",
        "name": "InShot",
        "package_name": "com.camerasideas.instashot",
        "output_suffix": "_unsigned_mod.apk",
    },
    {
        "id": "cricz_tv",
        "name": "CricZ TV",
        "package_name": "com.cricztv.app",
        "output_suffix": "_unsigned_mod.apk",
    },
    {
        "id": "pixellab",
        "name": "PixelLab",
        "package_name": "com.imaginstudio.imagetools.pixellab",
        "output_suffix": "_unsigned_mod.apk",
    },
]

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _visible_len(text: str) -> int:
    return len(_ANSI_RE.sub("", text))


def _use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return sys.stdout.isatty()
    except Exception:
        return False


def _c(text: str, code: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def _box_row(content: str, width: int, border_code: str = "96;1") -> str:
    inner = max(1, width - 2)
    pad = max(0, inner - _visible_len(content))
    return _c("│", border_code) + content + (" " * pad) + _c("│", border_code)


def _txa_show_inshot_box() -> None:
    """Show the InShot patch guide when the InShot profile is selected."""
    w = min(_term_width(), 72)
    inner = max(36, w - 4)

    msg = (
        "Convert InShot from APKS to APK using MT Manager with Auto Sign OFF, "
        "Then select the target app, open Function -> Kill Signature, and keep Enhanced Version ON."
    )
    words = msg.split()
    lines: list[str] = []
    cur = ""
    for word in words:
        cand = word if not cur else f"{cur} {word}"
        if len(cand) <= inner:
            cur = cand
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)

    b = "38;5;45"
    title = _c("✦  INSHOT PROFILE NOTICE  ✦".center(inner), "1;38;5;220")
    out = [
        _c("╭" + ("─" * (inner + 2)) + "╮", b),
        _box_row(" " + title + " ", inner + 4, b),
        _c("├" + ("─" * (inner + 2)) + "┤", b),
    ]
    for line in lines:
        out.append(_box_row(" " + _c(line.center(inner), "38;5;255") + " ", inner + 4, b))
    out.append(_c("╰" + ("─" * (inner + 2)) + "╯", b))
    print("\n" + "\n".join(out), flush=True)


def _term_width() -> int:
    try:
        cols = shutil.get_terminal_size(fallback=(54, 24)).columns
    except Exception:
        cols = 54
    return max(42, min(cols, 76))


def _default_output_dir() -> str:
    env_out = os.environ.get("TXA_OUT_DIR", "").strip()
    if env_out:
        return str(Path(env_out).expanduser())

    mt2_dir = Path("/storage/emulated/0/MT2/apks")
    if mt2_dir.parent.exists():
        return str(mt2_dir)

    downloads = Path.home() / "storage" / "downloads"
    if downloads.exists():
        return str(downloads / "TXA-Auto-Patch-Output")

    return str(REPO_ROOT / "output")


def _output_settings() -> dict[str, Any]:
    raw = getattr(_config, "OUTPUT_SETTINGS", None) if _config is not None else None
    if isinstance(raw, dict):
        cfg = dict(raw)
        cfg.setdefault("no_sign", True)
        cfg.setdefault("default_apk_dir", _default_output_dir())
        cfg.setdefault("verify_output_hash", True)
        return cfg

    return {
        "no_sign": True,
        "default_apk_dir": _default_output_dir(),
        "verify_output_hash": True,
    }


def _list_profiles() -> list[dict[str, Any]]:
    if _config is None:
        return []

    fn = getattr(_config, "list_profiles", None)
    if callable(fn):
        try:
            items = fn()
            if isinstance(items, (list, tuple)):
                parsed = [dict(x) for x in items if isinstance(x, dict)]
                if parsed:
                    return parsed
        except Exception:
            pass

    raw_profiles = getattr(_config, "APP_PROFILES", None)
    if isinstance(raw_profiles, (list, tuple)):
        parsed = [dict(x) for x in raw_profiles if isinstance(x, dict)]
        if parsed:
            return parsed

    return []


def _get_profile_by_id(profile_id: str) -> dict[str, Any] | None:
    target = str(profile_id).strip().lower()
    if _config is not None:
        fn = getattr(_config, "get_profile_by_id", None)
        if callable(fn):
            try:
                res = fn(target)
                if isinstance(res, dict):
                    return dict(res)
            except Exception:
                pass

    for prof in _list_profiles():
        if str(prof.get("id", "")).strip().lower() == target:
            return prof

    for prof in FALLBACK_PROFILES:
        if str(prof.get("id", "")).strip().lower() == target:
            return dict(prof)

    return None


def _tool_dirs() -> tuple[Path, ...]:
    prefix = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
    custom = os.environ.get("AUTOPATCH_TOOLS_DIR", "").strip()

    items: list[Path] = []
    if custom:
        items.append(Path(custom))

    items.extend([
        REPO_ROOT / "Tools",
        REPO_ROOT / "tools",
        REPO_ROOT,
        prefix / "share/auto-patch/tools",
        prefix / "share/java",
        prefix / "lib",
        Path.home() / ".local/share/auto-patch/tools",
        Path.cwd() / "Tools",
        Path.cwd() / "tools",
        Path.cwd(),
    ])

    deduped: list[Path] = []
    seen: set[str] = set()
    for p in items:
        key = str(p.resolve()) if p.exists() else str(p)
        if key not in seen:
            seen.add(key)
            deduped.append(p)

    return tuple(deduped)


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
        try:
            jars = sorted(
                (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".jar"),
                key=lambda p: p.name.lower(),
            )
        except OSError:
            continue

        for jar in jars:
            name = jar.name.lower()
            full_path = str(jar)
            if "apkeditor" in name and status["APKEditor"] == "missing":
                status["APKEditor"] = full_path
            elif "apktool" in name and status["apktool"] == "missing":
                status["apktool"] = full_path
            elif "baksmali" in name and status["baksmali"] == "missing":
                status["baksmali"] = full_path
            elif name.startswith("smali") and "bak" not in name and status["smali"] == "missing":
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
    inner = w - 2

    print(_c("╭" + "─" * inner + "╮", "96;1"))

    if w >= 52:
        for line in MINI_BANNER.splitlines():
            pad = max(0, (inner - len(line)) // 2)
            content = (" " * pad) + _c(line, "96;1")
            print(_box_row(content, w))
    else:
        title = f" {APP_NAME} "
        pad = max(0, (inner - len(title)) // 2)
        print(_box_row((" " * pad) + _c(title, "97;1"), w))

    tag = _truncate_middle(f"{APP_TAGLINE}  •  {APP_VERSION}", max(10, inner - 2))
    tpad = max(0, (inner - len(tag)) // 2)
    print(_box_row((" " * tpad) + _c(tag, "97"), w))

    print(_c("├" + "─" * inner + "┤", "90"))

    status_line = "  " + "   ".join([
        _badge("Java", tools["java"] != "missing"),
        _badge("APKEditor", tools["APKEditor"] != "missing"),
        _badge("Smali", tools["baksmali"] != "missing" and tools["smali"] != "missing"),
        _badge("zipalign", tools["zipalign"] not in ("missing", "optional"), optional=True),
    ])
    print(_box_row(status_line, w))

    dir_disp = _truncate_middle(default_dir, max(16, w - 10))
    dir_line = f"  {_c('DIR :', '96;1')} {_c(dir_disp, '97')}"
    print(_box_row(dir_line, w))

    print(_c("╰" + "─" * inner + "╯", "96;1"))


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
    pid = str(profile_id).strip().lower()
    module_map = {
        "remini": "apps.remini",
        "inshot": "apps.inshot",
        "cricz_tv": "apps.cricz_tv",
        "pixellab": "apps.pixellab",
    }
    mod_name = module_map.get(pid, f"apps.{pid}")
    module = importlib.import_module(mod_name)
    runner = getattr(module, "run_mod", None)
    if not callable(runner):
        raise AttributeError(f"`{mod_name}.run_mod` not found.")
    return runner


def _call_runner(runner, resolved_path: str, out_dir: str) -> dict[str, Any]:
    sig = inspect.signature(runner)
    params = sig.parameters
    kwargs: dict[str, Any] = {}

    if "out_dir" in params:
        kwargs["out_dir"] = out_dir
    if "progress_callback" in params:
        kwargs["progress_callback"] = _print_progress
    elif "progress_cb" in params:
        kwargs["progress_cb"] = _print_progress

    result = runner(resolved_path, **kwargs)
    if isinstance(result, dict):
        if "ok" not in result and "output_apk" in result:
            result["ok"] = True
            result.setdefault("replacements", result.get("total_hits", 0))
        return result

    return {"ok": False, "error": "Runner returned an invalid result."}


def _resolve_input_path(raw_input: str, default_dir: str) -> str:
    cleaned = raw_input.strip().strip("'\"")
    if not cleaned:
        return ""

    candidate = Path(cleaned).expanduser()
    if candidate.is_absolute() or candidate.exists():
        return str(candidate)

    for base in (Path(default_dir), REPO_ROOT):
        fallback = base / cleaned
        if fallback.exists():
            return str(fallback)

    return str(candidate)


def _print_summary(result: dict[str, Any], out_cfg: dict[str, Any]) -> None:
    w = _term_width()
    inner = w - 2

    print("\n" + _c("╭" + "─" * inner + "╮", "96;1"))

    if not result.get("ok"):
        print(_box_row(f"  {_c('✗ BUILD FAILED', '91;1')}", w))
        print(_c("├" + "─" * inner + "┤", "90"))
        err_raw = result.get("message") or result.get("error") or "Unknown error"
        err = _truncate_middle(str(err_raw), max(14, w - 12))
        print(_box_row(f"  {_c('Error :', '91;1')} {_c(err, '97')}", w))
        print(_c("╰" + "─" * inner + "╯", "96;1"))
        return

    summary = result.get("summary")
    pkg = getattr(summary, "package_name", "") if summary is not None else str(result.get("package_name", ""))
    no_sign = (
        getattr(summary, "no_sign", out_cfg.get("no_sign", True))
        if summary is not None
        else out_cfg.get("no_sign", True)
    )
    notes = getattr(summary, "notes", "") if summary is not None else ""
    out_apk = str(result.get("output_apk", ""))
    replacements = result.get("replacements", result.get("total_hits", 0))

    print(_box_row(f"  {_c('✓ BUILD SUCCEEDED', '92;1')}", w))
    print(_c("├" + "─" * inner + "┤", "90"))

    rows = [
        ("Engine", str(result.get("mode", "N/A")), "96;1"),
        ("Patches", f"{replacements} replacement(s)", "97"),
        ("Package", str(pkg), "97"),
        ("Signed", "No (unsigned)" if no_sign else "Yes", "93;1"),
        ("Output", out_apk, "92"),
    ]
    if notes:
        rows.append(("Notes", str(notes), "97"))

    for label, val, col in rows:
        disp = _truncate_middle(val, max(12, w - 14))
        print(_box_row(f"  {_c(f'{label:<8}:', '96')} {_c(disp, col)}", w))

    print(_c("╰" + "─" * inner + "╯", "96;1"))


def _print_tools_table(tools: dict[str, str]) -> None:
    w = _term_width()
    inner = w - 2

    print("\n" + _c("╭" + "─" * inner + "╮", "96;1"))
    print(_box_row(f"  {_c('TOOL DIAGNOSTICS', '93;1')}", w))
    print(_c("├" + "─" * inner + "┤", "90"))

    for name, path in tools.items():
        ok = path not in ("missing", "optional")
        if ok:
            tag = _c("READY", "92;1")
        elif path == "optional":
            tag = _c("OPTIONAL", "93;1")
        else:
            tag = _c("MISSING", "91;1")

        disp = _truncate_middle(path, max(12, w - 24))
        line = f"  {_c(f'{name:<10}', '97;1')} {tag:<14} {_c(disp, '97')}"
        print(_box_row(line, w))

    print(_c("╰" + "─" * inner + "╯", "96;1"))


def _ensure_inshot_profile(profiles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ids = {str(p.get("id", "")).strip().lower() for p in profiles}
    if "inshot" in ids:
        return profiles

    inshot_prof = _get_profile_by_id("inshot") or {
        "id": "inshot",
        "name": "InShot",
        "package_name": "com.camerasideas.instashot",
        "output_suffix": "_unsigned_mod.apk",
    }
    return [*profiles, inshot_prof]


def run_dashboard() -> None:
    out_cfg = _output_settings()
    default_dir = str(out_cfg.get("default_apk_dir", _default_output_dir()))
    Path(default_dir).mkdir(parents=True, exist_ok=True)

    profiles = _ensure_inshot_profile(_list_profiles() or [dict(p) for p in FALLBACK_PROFILES])

    while True:
        _clear_screen()
        tools = _detect_tools()
        _render_header(tools, default_dir)

        print(f"\n  {_c('TARGETS', '93;1')}")
        for idx, prof in enumerate(profiles, start=1):
            num = _c(f"[{idx}]", "96;1")
            name = _c(f"{str(prof.get('name', 'Unknown')):<11}", "97;1")
            pkg = _c(_truncate_middle(str(prof.get("package_name", "N/A")), max(14, _term_width() - 22)), "97")
            print(f"    {num} {name} {pkg}")

        print(f"\n  {_c('ACTIONS', '93;1')}")
        print(f"    {_c('[T]', '96;1')} {_c('Tool diagnostics', '97')}")
        print(f"    {_c('[0]', '91;1')} {_c('Exit', '97')}")

        try:
            choice = input(f"\n  {_c('Select ›', '96;1')} ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print(_c("\n  Bye — TXA AUTO PATCH closed.", "96;1"))
            return

        if choice == "0":
            print(_c("\n  Bye — TXA AUTO PATCH closed.", "96;1"))
            return

        if choice == "t":
            _print_tools_table(tools)
            try:
                input(f"\n  {_c('Press Enter to return...', '97')}")
            except (KeyboardInterrupt, EOFError):
                return
            continue

        if not choice.isdigit() or not (1 <= int(choice) <= len(profiles)):
            print(_c("  Invalid selection.", "91;1"))
            time.sleep(1.0)
            continue

        profile = profiles[int(choice) - 1]
        profile_id = str(profile.get("id", "")).strip().lower()
        profile_name = str(profile.get("name", "Unknown"))

        if profile_id == "inshot":
            _txa_show_inshot_box()

        try:
            raw_input = input(f"\n  {_c(profile_name, '96;1')} file/path › ").strip()
        except (KeyboardInterrupt, EOFError):
            continue

        if not raw_input:
            continue

        resolved_path = _resolve_input_path(raw_input, default_dir)
        if not resolved_path:
            continue

        print("")
        try:
            runner = _load_runner(profile_id)
            result = _call_runner(runner, resolved_path, default_dir)
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}

        _print_summary(result, out_cfg)
        try:
            input(f"\n  {_c('Press Enter to return...', '97')}")
        except (KeyboardInterrupt, EOFError):
            return


def main() -> None:
    run_dashboard()


if __name__ == "__main__":
    main()
