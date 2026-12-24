from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable
import zipfile

try:
    from config import OUTPUT_SETTINGS, get_profile_by_id
except Exception:
    OUTPUT_SETTINGS = {
        "no_sign": True,
        "default_apk_dir": "/storage/emulated/0/MT2/apks",
        "verify_output_hash": True,
    }

    def get_profile_by_id(profile_id: str) -> dict[str, Any] | None:
        if profile_id == "remini":
            return {
                "id": "remini",
                "name": "Remini",
                "package_name": "com.bigwinepot.nwdn.international",
                "output_suffix": "_unsigned_mod.apk",
            }
        return None


ProgressCallback = Callable[[int, str, str], None]

PROFILE = get_profile_by_id("remini") or {
    "id": "remini",
    "name": "Remini",
    "package_name": "com.bigwinepot.nwdn.international",
    "output_suffix": "_unsigned_mod.apk",
}

_STORED_PREFIXES = ("resources.arsc", "lib/", "assets/dexopt/")
_PATCH_TRIGGERS = (b"isPro", b"isSubscribed", b"billing", b"subscription")
_METHOD_PATTERNS = (
    (
        re.compile(r'(\.method[^\n]*(?:isPro|isSubscribed)[^\n]*\n(?:[^\n]*\n){0,8}?\s*)const/4\s+(v\d+),\s*0x0'),
        r"\1const/4 \2, 0x1",
    ),
)


@dataclass
class BuildSummary:
    app_name: str
    package_name: str
    source_path: str
    output_path: str
    mode: str
    replacements: int
    no_sign: bool
    sha256: str
    notes: str = ""


def _emit(cb: ProgressCallback | None, pct: int, stage: str, detail: str) -> None:
    if callable(cb):
        cb(pct, stage, detail)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _tool_search_dirs() -> list[Path]:
    prefix = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
    custom = os.environ.get("AUTOPATCH_TOOLS_DIR", "").strip()
    repo_root = Path(__file__).resolve().parent.parent
    cwd = Path.cwd()

    dirs: list[Path] = []
    if custom:
        dirs.append(Path(custom))
    dirs.extend(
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
    for d in dirs:
        key = str(d.resolve()) if d.exists() else str(d)
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique


def _find_jar(keywords: tuple[str, ...], exclude: tuple[str, ...] = ()) -> Path | None:
    for folder in _tool_search_dirs():
        if not folder.is_dir():
            continue
        jars = sorted(
            (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".jar"),
            key=lambda p: p.name.lower(),
        )
        for jar in jars:
            name = jar.name.lower()
            if any(ex in name for ex in exclude):
                continue
            if any(kw in name for kw in keywords):
                return jar
    return None


def _run_cmd(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=False,
    )


def _merge_bundle_if_needed(
    input_path: Path,
    work_dir: Path,
    java_bin: str | None,
    cb: ProgressCallback | None,
) -> Path:
    suffix = input_path.suffix.lower()
    if suffix == ".apk":
        return input_path

    _emit(cb, 15, "Bundle", f"Detecting {suffix} bundle format")
    apkeditor_jar = _find_jar(("apkeditor",))
    merged_apk = work_dir / f"{input_path.stem}_merged.apk"

    if java_bin and apkeditor_jar:
        _emit(cb, 25, "Merge", f"Merging with {apkeditor_jar.name}")
        proc = _run_cmd(
            [
                java_bin,
                "-XX:+UseSerialGC",
                "-Xmx1g",
                "-jar",
                str(apkeditor_jar),
                "m",
                "-i",
                str(input_path),
                "-o",
                str(merged_apk),
            ]
        )
        if proc.returncode == 0 and merged_apk.is_file():
            return merged_apk

    _emit(cb, 28, "Fallback", "Extracting base APK from bundle archive")
    extract_dir = work_dir / "bundle_extract"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(input_path, "r") as zf:
        zf.extractall(extract_dir)

    apks = sorted(
        extract_dir.rglob("*.apk"),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not apks:
        raise FileNotFoundError("Bundle archive-এর ভেতরে কোনো .apk পাওয়া যায়নি।")
    shutil.copy2(apks[0], merged_apk)
    return merged_apk


def _dex_has_candidate(dex_path: Path) -> bool:
    try:
        data = dex_path.read_bytes()
    except OSError:
        return False
    return any(tok in data for tok in _PATCH_TRIGGERS)


def _patch_smali_tree(smali_root: Path) -> int:
    replacements = 0
    for smali_file in smali_root.rglob("*.smali"):
        try:
            content = smali_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "isPro" not in content and "isSubscribed" not in content:
            continue
        updated = content
        for regex, repl in _METHOD_PATTERNS:
            updated, count = regex.subn(repl, updated)
            replacements += count
        if updated != content:
            smali_file.write_text(updated, encoding="utf-8")
    return replacements


def _repack_apk_clean(
    working_apk: Path,
    patched_dex_map: dict[str, Path],
    dest_apk: Path,
) -> None:
    with zipfile.ZipFile(working_apk, "r") as zin, zipfile.ZipFile(
        dest_apk, "w"
    ) as zout:
        written: set[str] = set()
        for item in zin.infolist():
            name = item.filename
            if name.startswith("META-INF/"):
                continue
            if name in patched_dex_map:
                continue
            compress = (
                zipfile.ZIP_STORED
                if name.startswith(_STORED_PREFIXES)
                else zipfile.ZIP_DEFLATED
            )
            data = zin.read(name)
            info = zipfile.ZipInfo(filename=name, date_time=item.date_time)
            info.compress_type = compress
            info.external_attr = item.external_attr
            zout.writestr(info, data)
            written.add(name)

        for dex_name, dex_file in sorted(patched_dex_map.items()):
            if dex_name in written or not dex_file.is_file():
                continue
            zout.write(dex_file, arcname=dex_name, compress_type=zipfile.ZIP_DEFLATED)


def _align_if_available(src_apk: Path, dst_apk: Path) -> Path:
    zipalign_bin = shutil.which("zipalign")
    if not zipalign_bin:
        shutil.copy2(src_apk, dst_apk)
        return dst_apk
    proc = _run_cmd([zipalign_bin, "-p", "-f", "4", str(src_apk), str(dst_apk)])
    if proc.returncode == 0 and dst_apk.is_file():
        return dst_apk
    shutil.copy2(src_apk, dst_apk)
    return dst_apk


def run_mod(
    input_path_str: str,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    start_ts = time.monotonic()
    input_path = Path(input_path_str).expanduser()
    if not input_path.is_file():
        return {"ok": False, "error": f"Input file not found: {input_path}"}

    no_sign = bool(OUTPUT_SETTINGS.get("no_sign", True))
    verify_hash = bool(OUTPUT_SETTINGS.get("verify_output_hash", True))
    out_suffix = str(PROFILE.get("output_suffix", "_unsigned_mod.apk"))
    output_apk = input_path.parent / f"{input_path.stem}{out_suffix}"

    java_bin = shutil.which("java")
    baksmali_jar = _find_jar(("baksmali",))
    smali_jar = _find_jar(("smali",), exclude=("baksmali",))
    apktool_jar = _find_jar(("apktool",))

    tmp_root = Path(tempfile.mkdtemp(prefix="txa_remini_"))
    try:
        _emit(progress_callback, 5, "Init", "Preparing workspace")
        working_apk = _merge_bundle_if_needed(input_path, tmp_root, java_bin, progress_callback)

        replacements = 0
        mode = "archive-passthrough"
        patched_dex_map: dict[str, Path] = {}
        staged_apk = tmp_root / "repacked.apk"

        if java_bin and baksmali_jar and smali_jar:
            mode = "dex-smali-patch"
            dex_dir = tmp_root / "dex_src"
            smali_out = tmp_root / "smali_out"
            dex_dir.mkdir(parents=True, exist_ok=True)
            smali_out.mkdir(parents=True, exist_ok=True)

            _emit(progress_callback, 45, "Extract", "Extracting DEX files")
            with zipfile.ZipFile(working_apk, "r") as zin:
                dex_names = sorted(
                    n for n in zin.namelist() if re.fullmatch(r"classes\d*\.dex", n)
                )
                for name in dex_names:
                    zin.extract(name, dex_dir)

            candidates = [n for n in dex_names if _dex_has_candidate(dex_dir / n)]
            _emit(
                progress_callback,
                60,
                "Baksmali",
                f"Patching {len(candidates)}/{len(dex_names)} candidate DEX",
            )

            for dex_name in candidates:
                dex_path = dex_dir / dex_name
                target_dir = smali_out / dex_path.stem
                proc = _run_cmd(
                    [
                        java_bin,
                        "-XX:+UseSerialGC",
                        "-Xmx768m",
                        "-jar",
                        str(baksmali_jar),
                        "d",
                        str(dex_path),
                        "-o",
                        str(target_dir),
                    ]
                )
                if proc.returncode != 0:
                    continue
                hits = _patch_smali_tree(target_dir)
                if hits <= 0:
                    continue
                replacements += hits
                out_dex = dex_dir / f"{target_dir.name}_patched.dex"
                asm_proc = _run_cmd(
                    [
                        java_bin,
                        "-XX:+UseSerialGC",
                        "-Xmx768m",
                        "-jar",
                        str(smali_jar),
                        "a",
                        str(target_dir),
                        "-o",
                        str(out_dex),
                    ]
                )
                if asm_proc.returncode == 0 and out_dex.is_file():
                    patched_dex_map[dex_name] = out_dex

            _emit(progress_callback, 85, "Repack", "Stripping old META-INF & repacking")
            _repack_apk_clean(working_apk, patched_dex_map, staged_apk)
        else:
            _emit(progress_callback, 85, "Repack", "Stripping old META-INF")
            _repack_apk_clean(working_apk, {}, staged_apk)

        _emit(progress_callback, 94, "Align", "Aligning APK for V2/V3 signing")
        _align_if_available(staged_apk, output_apk)

        sha = _sha256_file(output_apk) if verify_hash else ""
        elapsed = round(time.monotonic() - start_ts, 2)
        notes = f"Elapsed: {elapsed}s • META-INF stripped"
        if shutil.which("zipalign"):
            notes += " • aligned"
        if apktool_jar and mode == "archive-passthrough":
            notes += " • apktool ready"

        summary = BuildSummary(
            app_name=str(PROFILE.get("name", "Remini")),
            package_name=str(
                PROFILE.get("package_name", "com.bigwinepot.nwdn.international")
            ),
            source_path=str(input_path),
            output_path=str(output_apk),
            mode=mode,
            replacements=replacements,
            no_sign=no_sign,
            sha256=sha,
            notes=notes,
        )
        _emit(progress_callback, 100, "Done", f"Saved {output_apk.name}")
        return {
            "ok": True,
            "mode": mode,
            "replacements": replacements,
            "output_apk": str(output_apk),
            "sha256": sha,
            "summary": summary,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
