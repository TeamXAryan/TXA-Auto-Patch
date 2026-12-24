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
_PATCH_TRIGGERS = (b"isFreeUser", b"SettingsJsonAdapter")

_CHECK_CAST_BOOL_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]*)check-cast\s+(?P<reg>[vp]\d+),\s*Ljava/lang/Boolean;\s*$"
)
_TARGET_CLASS_MARKERS = (
    "Lcom/bendingspoons/oracle/models/SettingsJsonAdapter;",
    "SettingsJsonAdapter",
)

_SIG_EXACT_NAMES = {"META-INF/MANIFEST.MF"}
_SIG_SUFFIXES = (".SF", ".RSA", ".DSA", ".EC")
_SIG_PREFIXES = ("META-INF/SIGN.", "META-INF/ANDROID.")

_MAX_DEX_BYTES = int(os.environ.get("TXA_MAX_DEX_MB", "64")) * 1024 * 1024
_MAX_CANDIDATE_DEX = int(os.environ.get("TXA_MAX_CANDIDATE_DEX", "32"))
_DEX_TIMEOUT_SEC = float(os.environ.get("TXA_DEX_TIMEOUT_SEC", "180"))
_MERGE_TIMEOUT_SEC = float(os.environ.get("TXA_MERGE_TIMEOUT_SEC", "180"))
_FAST_SKIP_ALIGN = os.environ.get("TXA_SKIP_ALIGN", "0").strip().lower() in ("1", "true", "yes")
_FAST_SKIP_HASH = os.environ.get("TXA_SKIP_HASH", "0").strip().lower() in ("1", "true", "yes")
_CACHE_DIR = Path(
    os.environ.get("TXA_CACHE_DIR", "").strip()
    or (Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr")) / "tmp/txa_cache")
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
        cb(max(0, min(100, int(pct))), stage, detail)


def _quick_fingerprint(path: Path) -> str:
    st = path.stat()
    raw = f"{path.resolve()}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8", errors="ignore")
    return hashlib.sha1(raw).hexdigest()[:16]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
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


def _java_cmd(jar_path: Path, args: list[str], heap: str = "768m") -> list[str]:
    java_bin = shutil.which("java") or "java"
    return [
        java_bin,
        "-XX:+UseSerialGC",
        "-XX:TieredStopAtLevel=1",
        "-Xms128m",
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

    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached_apk = _CACHE_DIR / f"{input_path.stem}_{_quick_fingerprint(input_path)}_merged.apk"
    if cached_apk.is_file() and cached_apk.stat().st_size > 0:
        _emit(cb, 25, "Cache", "Using cached merged APK")
        return cached_apk

    _emit(cb, 15, "Bundle", f"Detecting {suffix} bundle format")
    apkeditor_jar = _find_jar(("apkeditor",))
    merged_apk = work_dir / f"{input_path.stem}_merged.apk"

    if java_bin and apkeditor_jar:
        _emit(cb, 25, "Merge", f"Merging with {apkeditor_jar.name}")
        proc = _run_cmd(
            _java_cmd(
                apkeditor_jar,
                ["m", "-i", str(input_path), "-o", str(merged_apk)],
                heap="1g",
            ),
            timeout=_MERGE_TIMEOUT_SEC,
        )
        if proc is not None and proc.returncode == 0 and merged_apk.is_file():
            try:
                shutil.copy2(merged_apk, cached_apk)
            except OSError:
                pass
            return merged_apk

    _emit(cb, 28, "Fallback", "Extracting largest APK from bundle")
    extract_dir = work_dir / "bundle_extract"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(input_path, "r") as zf:
        apk_members = [m for m in zf.infolist() if m.filename.lower().endswith(".apk")]
        if not apk_members:
            raise FileNotFoundError("Bundle archive-এর ভেতরে কোনো .apk পাওয়া যায়নি।")
        best = max(apk_members, key=lambda m: m.file_size)
        zf.extract(best, extract_dir)
        extracted_apk = extract_dir / best.filename
        shutil.copy2(extracted_apk, merged_apk)
    return merged_apk


def _stream_has_triggers(zf: zipfile.ZipFile, name: str) -> bool:
    try:
        with zf.open(name, "r") as fh:
            tail = b""
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                buf = tail + chunk
                if any(tok in buf for tok in _PATCH_TRIGGERS):
                    return True
                tail = buf[-64:]
    except Exception:
        return False
    return False


def _is_target_smali(smali_file: Path, content: str) -> bool:
    path_str = smali_file.as_posix()
    if "SettingsJsonAdapter" in path_str:
        return True
    if any(marker in content for marker in _TARGET_CLASS_MARKERS) and "isFreeUser" in content:
        return True
    return False


def _patch_smali_tree(smali_root: Path) -> int:
    replacements = 0
    for smali_file in smali_root.rglob("*.smali"):
        try:
            content = smali_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "isFreeUser" not in content and "SettingsJsonAdapter" not in smali_file.name:
            continue
        if not _is_target_smali(smali_file, content):
            continue

        # Only patch boolean check-cast blocks inside methods referencing isFreeUser
        def _replace_in_method(match: re.Match[str]) -> str:
            nonlocal replacements
            block = match.group(0)
            if "isFreeUser" not in block:
                return block

            def _sub_cast(m: re.Match[str]) -> str:
                nonlocal replacements
                indent = m.group("indent")
                reg = m.group("reg")
                replacements += 1
                return f"{indent}sget-object {reg}, Ljava/lang/Boolean;->TRUE:Ljava/lang/Boolean;"

            return _CHECK_CAST_BOOL_RE.sub(_sub_cast, block)

        method_re = re.compile(r"(?ms)^\.method\b.*?^\.end method\b")
        updated = method_re.sub(_replace_in_method, content)

        # Fallback: if a SettingsJsonAdapter file has no isFreeUser inside a method block
        # but directly casts Boolean after a field read, patch check-cast Boolean lines.
        if updated == content and "SettingsJsonAdapter" in smali_file.name:
            lines = content.splitlines(keepends=True)
            out_lines: list[str] = []
            saw_free_user_ctx = False
            for line in lines:
                if "isFreeUser" in line:
                    saw_free_user_ctx = True
                m = _CHECK_CAST_BOOL_RE.match(line.rstrip("\r\n"))
                if m and saw_free_user_ctx:
                    indent = m.group("indent")
                    reg = m.group("reg")
                    ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
                    out_lines.append(
                        f"{indent}sget-object {reg}, Ljava/lang/Boolean;->TRUE:Ljava/lang/Boolean;{ending}"
                    )
                    replacements += 1
                    saw_free_user_ctx = False
                    continue
                out_lines.append(line)
            updated = "".join(out_lines)

        if updated != content:
            smali_file.write_text(updated, encoding="utf-8")
    return replacements


def _is_signature_entry(name: str) -> bool:
    if not name.startswith("META-INF/"):
        return False
    if name.startswith("META-INF/services/"):
        return False
    upper = name.upper()
    if upper in _SIG_EXACT_NAMES or upper.startswith(_SIG_PREFIXES):
        return True
    remainder = name[len("META-INF/") :]
    if "/" not in remainder and upper.endswith(_SIG_SUFFIXES):
        return True
    return False


def _repack_apk_fast(
    working_apk: Path,
    patched_dex_map: dict[str, Path],
    dest_apk: Path,
) -> None:
    with zipfile.ZipFile(working_apk, "r") as zin, zipfile.ZipFile(
        dest_apk, "w", allowZip64=True
    ) as zout:
        written: set[str] = set()
        for item in zin.infolist():
            name = item.filename
            if item.is_dir():
                continue
            if _is_signature_entry(name) or name in patched_dex_map:
                continue

            is_stored = item.compress_type == zipfile.ZIP_STORED or name.startswith(
                _STORED_PREFIXES
            )
            compress = zipfile.ZIP_STORED if is_stored else zipfile.ZIP_DEFLATED

            info = zipfile.ZipInfo(filename=name, date_time=item.date_time)
            info.compress_type = compress
            info.external_attr = item.external_attr

            with zin.open(item, "r") as src:
                data = src.read()

            if is_stored:
                zout.writestr(info, data)
            else:
                zout.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
            written.add(name)

        for dex_name, dex_file in sorted(patched_dex_map.items()):
            if dex_name in written or not dex_file.is_file():
                continue
            zout.write(
                dex_file,
                arcname=dex_name,
                compress_type=zipfile.ZIP_DEFLATED,
            )


def _align_to_output(src_apk: Path, dst_apk: Path) -> tuple[Path, bool]:
    dst_apk.parent.mkdir(parents=True, exist_ok=True)
    staged_dst = dst_apk.with_suffix(dst_apk.suffix + ".tmp")
    zipalign_bin = None if _FAST_SKIP_ALIGN else shutil.which("zipalign")

    if zipalign_bin:
        proc = _run_cmd(
            [zipalign_bin, "-p", "-f", "4", str(src_apk), str(staged_dst)],
            timeout=90,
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
    verify_hash = bool(OUTPUT_SETTINGS.get("verify_output_hash", True)) and not _FAST_SKIP_HASH
    out_suffix = str(PROFILE.get("output_suffix", "_unsigned_mod.apk"))
    output_apk = input_path.parent / f"{input_path.stem}{out_suffix}"

    java_bin = shutil.which("java")
    baksmali_jar = _find_jar(("baksmali",))
    smali_jar = _find_jar(("smali",), exclude=("baksmali",))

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

            _emit(progress_callback, 45, "Scan", "Searching DEX for isFreeUser / SettingsJsonAdapter")
            candidates: list[str] = []
            with zipfile.ZipFile(working_apk, "r") as zin:
                dex_infos = sorted(
                    (
                        info
                        for info in zin.infolist()
                        if re.fullmatch(r"classes\d*\.dex", info.filename)
                    ),
                    key=lambda i: i.file_size,
                )
                for info in dex_infos:
                    if info.file_size > _MAX_DEX_BYTES:
                        skipped_dex += 1
                        continue
                    if _stream_has_triggers(zin, info.filename):
                        candidates.append(info.filename)
                        if len(candidates) >= _MAX_CANDIDATE_DEX:
                            break
                for name in candidates:
                    zin.extract(name, dex_dir)

            total = len(candidates)
            if total == 0:
                mode = "archive-passthrough"
                _emit(progress_callback, 82, "Skip", "No isFreeUser DEX matched")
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
                            heap="768m",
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
                            heap="768m",
                        ),
                        timeout=_DEX_TIMEOUT_SEC,
                    )
                    if asm_proc is not None and asm_proc.returncode == 0 and out_dex.is_file():
                        replacements += hits
                        patched_dex_map[dex_name] = out_dex
                    else:
                        skipped_dex += 1

                    shutil.rmtree(target_dir, ignore_errors=True)

            _emit(progress_callback, 86, "Repack", "Fast repacking (META-INF/services kept)")
            _repack_apk_fast(working_apk, patched_dex_map, staged_apk)
        else:
            _emit(progress_callback, 86, "Repack", "Fast passthrough repack")
            _repack_apk_fast(working_apk, {}, staged_apk)

        _emit(progress_callback, 94, "Align", "Aligning APK")
        final_apk, aligned = _align_to_output(staged_apk, output_apk)

        sha = _sha256_file(final_apk) if verify_hash else ""
        elapsed = round(time.monotonic() - start_ts, 2)
        notes = f"Elapsed: {elapsed}s • isFreeUser patch • services kept"
        if aligned:
            notes += " • aligned"
        if skipped_dex:
            notes += f" • skipped {skipped_dex} DEX"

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
