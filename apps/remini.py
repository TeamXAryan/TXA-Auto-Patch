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
_PATCH_TRIGGERS = (b"isPro", b"isSubscribed")
_METHOD_PATTERNS = (
    (
        re.compile(
            r"(\.method[^\n]*(?:isPro|isSubscribed)[^\n]*\n(?:[^\n]*\n){0,8}?\s*)const/4\s+(v\d+),\s*0x0"
        ),
        r"\1const/4 \2, 0x1",
    ),
)
_MAX_DEX_BYTES = int(os.environ.get("TXA_MAX_DEX_MB", "24")) * 1024 * 1024
_DEX_TIMEOUT_SEC = float(os.environ.get("TXA_DEX_TIMEOUT_SEC", "180"))
_MERGE_TIMEOUT_SEC = float(os.environ.get("TXA_MERGE_TIMEOUT_SEC", "300"))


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
        cb(max(0, min(100, int(pct))), stage, detail)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
    for folder in dirs:
        key = str(folder.resolve()) if folder.exists() else str(folder)
        if key not in seen:
            seen.add(key)
            unique.append(folder)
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


def _run_cmd(
    cmd: list[str],
    cwd: Path | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None


def _java_cmd(jar_path: Path, args: list[str], heap: str = "512m") -> list[str]:
    java_bin = shutil.which("java") or "java"
    return [
        java_bin,
        "-XX:+UseSerialGC",
        "-XX:TieredStopAtLevel=1",
        f"-Xmx{heap}",
        "-jar",
        str(jar_path),
        *args,
    ]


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
            _java_cmd(
                apkeditor_jar,
                ["m", "-i", str(input_path), "-o", str(merged_apk)],
                heap="768m",
            ),
            timeout=_MERGE_TIMEOUT_SEC,
        )
        if proc is not None and proc.returncode == 0 and merged_apk.is_file():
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
    if not dex_path.is_file() or dex_path.stat().st_size > _MAX_DEX_BYTES:
        return False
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


def _align_to_output(src_apk: Path, dst_apk: Path) -> tuple[Path, bool]:
    dst_apk.parent.mkdir(parents=True, exist_ok=True)
    zipalign_bin = shutil.which("zipalign")
    staged_dst = dst_apk.with_suffix(dst_apk.suffix + ".tmp")

    if zipalign_bin:
        proc = _run_cmd(
            [zipalign_bin, "-p", "-f", "4", str(src_apk), str(staged_dst)],
            timeout=120,
        )
        if proc is not None and proc.returncode == 0 and staged_dst.is_file():
            os.replace(staged_dst, dst_apk)
            return dst_apk, True
        staged_dst.unlink(missing_ok=True)

    shutil.copy2(src_apk, staged_dst)
    os.replace(staged_dst, dst_apk)
    return dst_apk, False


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
        working_apk = _merge_bundle_if_needed(
            input_path, tmp_root, java_bin, progress_callback
        )

        replacements = 0
        skipped_dex = 0
        mode = "archive-passthrough"
        patched_dex_map: dict[str, Path] = {}
        staged_apk = tmp_root / "repacked.apk"

        if java_bin and baksmali_jar and smali_jar:
            mode = "dex-smali-patch"
            dex_dir = tmp_root / "dex_src"
            smali_out = tmp_root / "smali_out"
            dex_dir.mkdir(parents=True, exist_ok=True)
            smali_out.mkdir(parents=True, exist_ok=True)

            _emit(progress_callback, 45, "Extract", "Scanning DEX entries")
            with zipfile.ZipFile(working_apk, "r") as zin:
                dex_names = sorted(
                    n for n in zin.namelist() if re.fullmatch(r"classes\d*\.dex", n)
                )
                candidates: list[str] = []
                for name in dex_names:
                    info = zin.getinfo(name)
                    if info.file_size > _MAX_DEX_BYTES:
                        skipped_dex += 1
                        continue
                    extracted = Path(zin.extract(name, dex_dir))
                    if _dex_has_candidate(extracted):
                        candidates.append(name)
                    else:
                        extracted.unlink(missing_ok=True)

            total = len(candidates)
            if total == 0:
                mode = "archive-passthrough"
                _emit(progress_callback, 82, "Skip", "No candidate DEX matched")
            else:
                for idx, dex_name in enumerate(candidates, start=1):
                    pct = 50 + int(((idx - 1) / total) * 32)
                    _emit(
                        progress_callback,
                        pct,
                        "Baksmali",
                        f"[{idx}/{total}] {dex_name}",
                    )
                    dex_path = dex_dir / dex_name
                    target_dir = smali_out / dex_path.stem

                    dis_proc = _run_cmd(
                        _java_cmd(
                            baksmali_jar,
                            ["d", str(dex_path), "-o", str(target_dir)],
                            heap="512m",
                        ),
                        timeout=_DEX_TIMEOUT_SEC,
                    )
                    if dis_proc is None or dis_proc.returncode != 0:
                        skipped_dex += 1
                        shutil.rmtree(target_dir, ignore_errors=True)
                        continue

                    hits = _patch_smali_tree(target_dir)
                    if hits <= 0:
                        shutil.rmtree(target_dir, ignore_errors=True)
                        continue

                    _emit(
                        progress_callback,
                        min(83, pct + 1),
                        "Smali",
                        f"[{idx}/{total}] {dex_name} ({hits} hit)",
                    )
                    out_dex = dex_dir / f"{target_dir.name}_patched.dex"
                    asm_proc = _run_cmd(
                        _java_cmd(
                            smali_jar,
                            ["a", str(target_dir), "-o", str(out_dex)],
                            heap="512m",
                        ),
                        timeout=_DEX_TIMEOUT_SEC,
                    )
                    if asm_proc is not None and asm_proc.returncode == 0 and out_dex.is_file():
                        replacements += hits
                        patched_dex_map[dex_name] = out_dex
                    else:
                        skipped_dex += 1

                    shutil.rmtree(target_dir, ignore_errors=True)

            _emit(progress_callback, 86, "Repack", "Stripping META-INF & repacking")
            _repack_apk_clean(working_apk, patched_dex_map, staged_apk)
        else:
            _emit(progress_callback, 86, "Repack", "Stripping META-INF")
            _repack_apk_clean(working_apk, {}, staged_apk)

        _emit(progress_callback, 94, "Align", "Aligning APK")
        final_apk, aligned = _align_to_output(staged_apk, output_apk)

        sha = _sha256_file(final_apk) if verify_hash else ""
        elapsed = round(time.monotonic() - start_ts, 2)
        notes = f"Elapsed: {elapsed}s • META-INF stripped"
        if aligned:
            notes += " • aligned"
        if skipped_dex:
            notes += f" • skipped {skipped_dex} DEX"
        if apktool_jar and mode == "archive-passthrough":
            notes += " • apktool ready"

        summary = BuildSummary(
            app_name=str(PROFILE.get("name", "Remini")),
            package_name=str(
                PROFILE.get("package_name", "com.bigwinepot.nwdn.international")
            ),
            source_path=str(input_path),
            output_path=str(final_apk),
            mode=mode,
            replacements=replacements,
            no_sign=no_sign,
            sha256=sha,
            notes=notes,
        )
        _emit(progress_callback, 100, "Done", f"Saved {final_apk.name}")
        return {
            "ok": True,
            "mode": mode,
            "replacements": replacements,
            "output_apk": str(final_apk),
            "sha256": sha,
            "summary": summary,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
