from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
import zipfile
from typing import Any, Callable

from apps.cricz_tv import (
    BuildIntegritySummary,
    ProgressCallback,
    _emit_progress,
    _locate_apktool,
    _run_subprocess_with_progress,
    _sha256_file,
    _termux_env,
    extract_package_name_from_apk,
    inspect_apk,
    validate_package_name,
)
from config import OUTPUT_SETTINGS, get_profile_by_id

_CHECK_CAST_BOOL_RE = re.compile(
    r"^(\s*)check-cast\s+([vp]\d+),\s*Ljava/lang/Boolean;\s*$"
)
_BOOL_TRUE_STMT = "sget-object {reg}, Ljava/lang/Boolean;->TRUE:Ljava/lang/Boolean;"
_DEFAULT_NEEDLES = (b"isFreeUser",)
_SIG_EXTS = (".SF", ".RSA", ".DSA", ".EC")
_STORED_EXTS = (".arsc", ".png", ".jpg", ".jpeg", ".webp", ".ogg", ".mp3", ".mp4")


def _tool_search_dirs(env: dict[str, str]) -> list[Path]:
    prefix = Path(env.get("PREFIX", "/data/data/com.termux/files/usr"))
    custom = env.get("AUTOPATCH_TOOLS_DIR", "").strip()
    dirs: list[Path] = []
    if custom:
        dirs.append(Path(custom))
    dirs.extend(
        [
            prefix / "share/auto-patch/tools",
            prefix / "share/java",
            prefix / "lib",
            Path.home() / ".local/share/auto-patch/tools",
            Path.cwd() / "tools",
            Path.cwd(),
        ]
    )
    return dirs


def _get_needles(env: dict[str, str]) -> tuple[bytes, ...]:
    raw = env.get("AUTOPATCH_REMINI_NEEDLES", "").strip()
    if not raw:
        return _DEFAULT_NEEDLES
    parts = tuple(p.strip().encode("utf-8") for p in raw.split(",") if p.strip())
    return parts or _DEFAULT_NEEDLES


def _java_env() -> dict[str, str]:
    env = _termux_env()
    heap = env.get("AUTOPATCH_JAVA_HEAP", "1024m")
    opts = (
        f"-Xmx{heap} -Xms256m -XX:+UseSerialGC "
        f"-XX:MaxMetaspaceSize=192m -XX:TieredStopAtLevel=1"
    )
    existing = env.get("_JAVA_OPTIONS", "").strip()
    if "-Xmx" not in existing:
        env["_JAVA_OPTIONS"] = f"{existing} {opts}".strip()
    return env


def _locate_smali_tools(env: dict[str, str]) -> tuple[list[str] | None, list[str] | None]:
    java = shutil.which("java", path=env.get("PATH")) or "java"

    baksmali_bin = shutil.which("baksmali", path=env.get("PATH"))
    smali_bin = shutil.which("smali", path=env.get("PATH"))
    if baksmali_bin and smali_bin:
        return [baksmali_bin], [smali_bin]

    bak_jar: Path | None = None
    sma_jar: Path | None = None
    for d in _tool_search_dirs(env):
        if not d.is_dir():
            continue
        for f in d.iterdir():
            if not f.is_file() or f.suffix.lower() != ".jar":
                continue
            name = f.name.lower()
            if "baksmali" in name and bak_jar is None:
                bak_jar = f
            elif "smali" in name and "bak" not in name and sma_jar is None:
                sma_jar = f

    if bak_jar and sma_jar:
        return [java, "-jar", str(bak_jar)], [java, "-jar", str(sma_jar)]
    return None, None


def _find_apkeditor_jar(env: dict[str, str]) -> Path | None:
    env_jar = env.get("AUTOPATCH_APKEDITOR_JAR", "").strip()
    if env_jar:
        p = Path(env_jar)
        if p.is_file():
            return p

    for d in _tool_search_dirs(env):
        if not d.is_dir():
            continue
        exact = d / "APKEditor.jar"
        if exact.is_file():
            return exact
        match = next(
            (
                p
                for p in d.iterdir()
                if p.is_file()
                and "apkeditor" in p.name.lower()
                and p.suffix.lower() == ".jar"
            ),
            None,
        )
        if match:
            return match
    return None


def _find_zipalign(env: dict[str, str]) -> str | None:
    found = shutil.which("zipalign", path=env.get("PATH"))
    if found:
        return found
    prefix = Path(env.get("PREFIX", "/data/data/com.termux/files/usr"))
    for p in (
        prefix / "bin/zipalign",
        Path.home() / ".local/share/auto-patch/tools/zipalign",
    ):
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def _strip_meta_sig(name: str) -> bool:
    if not name.startswith("META-INF/"):
        return False
    if name == "META-INF/MANIFEST.MF":
        return True
    return any(name.endswith(ext) for ext in _SIG_EXTS)


def _run_hard_timeout(
    cmd: list[str],
    env: dict[str, str],
    cb: ProgressCallback | None,
    pct: int,
    stage: str,
    detail: str,
    timeout_sec: int,
) -> tuple[bool, str]:
    t0 = time.monotonic()
    _emit_progress(cb, pct, stage, f"{detail} (max {timeout_sec}s)")

    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = t0 + timeout_sec
    try:
        while proc.poll() is None:
            now = time.monotonic()
            if now >= deadline:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
                proc.wait(timeout=5)
                return False, f"{stage} killed after {timeout_sec}s timeout"
            elapsed = now - t0
            _emit_progress(cb, pct, stage, f"{detail} ({elapsed:.0f}s)")
            time.sleep(1.5)
    except Exception:
        proc.kill()
        raise

    out, err = proc.communicate(timeout=5)
    elapsed = time.monotonic() - t0
    if proc.returncode != 0:
        msg = (err or out or f"{stage} failed").strip()
        return False, f"{msg} ({elapsed:.1f}s)"
    return True, f"ok ({elapsed:.1f}s)"


def _optimize_apk_archive(
    src_apk: Path,
    dst_apk: Path,
    env: dict[str, str],
    tmp_path: Path,
    progress_callback: ProgressCallback | None = None,
) -> Path:
    repacked = tmp_path / "optimized_repacked.apk"
    seen: set[str] = set()

    with zipfile.ZipFile(src_apk, "r") as zin, zipfile.ZipFile(repacked, "w") as zout:
        for item in zin.infolist():
            name = item.filename
            if item.is_dir() or _strip_meta_sig(name) or name in seen:
                continue
            seen.add(name)

            lower = name.lower()
            is_stored = (
                name == "resources.arsc"
                or lower.endswith(".so")
                or any(lower.endswith(ext) for ext in _STORED_EXTS)
            )
            info = zipfile.ZipInfo(name)
            info.date_time = (1980, 1, 1, 0, 0, 0)
            info.external_attr = item.external_attr
            info.create_system = item.create_system
            info.compress_type = zipfile.ZIP_STORED if is_stored else zipfile.ZIP_DEFLATED

            with zin.open(name, "r") as in_fh, zout.open(info, "w", force_zip64=False) as out_fh:
                shutil.copyfileobj(in_fh, out_fh, length=262144)

    zipalign = _find_zipalign(env)
    if zipalign:
        aligned = tmp_path / "optimized_aligned.apk"
        ok, _ = _run_hard_timeout(
            cmd=[zipalign, "-f", "-p", "4", str(repacked), str(aligned)],
            env=env,
            cb=progress_callback,
            pct=97,
            stage="Optimize APK",
            detail="zipalign -p 4",
            timeout_sec=120,
        )
        if ok and aligned.is_file() and aligned.stat().st_size > 0:
            repacked = aligned

    if dst_apk.exists():
        dst_apk.unlink()
    shutil.move(str(repacked), str(dst_apk))
    return dst_apk


def _merge_bundle_to_single_apk(
    bundle_path: Path,
    output_apk_path: Path,
    env: dict[str, str],
    progress_callback: ProgressCallback | None = None,
) -> Path:
    jar_path = _find_apkeditor_jar(env)
    if not jar_path:
        raise RuntimeError(
            "APKEditor.jar পাওয়া যায়নি। install.sh চালান বা AUTOPATCH_APKEDITOR_JAR সেট করুন।"
        )

    output_apk_path.parent.mkdir(parents=True, exist_ok=True)
    java = shutil.which("java", path=env.get("PATH")) or "java"
    timeout_sec = int(env.get("AUTOPATCH_APKEDITOR_TIMEOUT", "240"))

    ok, msg = _run_hard_timeout(
        cmd=[
            java,
            "-jar",
            str(jar_path),
            "m",
            "-i",
            str(bundle_path),
            "-o",
            str(output_apk_path),
            "-f",
        ],
        env=env,
        cb=progress_callback,
        pct=8,
        stage="Bundle Merge",
        detail=f"APKEditor ({jar_path.name})",
        timeout_sec=timeout_sec,
    )
    if not ok or not output_apk_path.is_file() or output_apk_path.stat().st_size == 0:
        raise RuntimeError(f"APKEditor merge failed: {msg}")
    return output_apk_path


def _extract_apks_bundle(
    input_path: Path,
    work_dir: Path,
    env: dict[str, str] | None = None,
    progress_callback: ProgressCallback | None = None,
) -> tuple[Path, list[Path], bool]:
    if input_path.suffix.lower() == ".apk":
        return input_path, [], False
    if input_path.suffix.lower() not in {".apks", ".xapk", ".zip"} and not zipfile.is_zipfile(
        input_path
    ):
        return input_path, [], False

    effective_env = env or _java_env()
    merged_apk = work_dir / f"{input_path.stem}_merged.apk"
    _merge_bundle_to_single_apk(
        bundle_path=input_path,
        output_apk_path=merged_apk,
        env=effective_env,
        progress_callback=progress_callback,
    )
    return merged_apk, [], True


def _stream_contains_any(
    zf: zipfile.ZipFile, name: str, needles: tuple[bytes, ...]
) -> bool:
    max_needle = max(len(n) for n in needles)
    tail = b""
    with zf.open(name, "r") as fh:
        while True:
            chunk = fh.read(262144)
            if not chunk:
                return False
            buf = tail + chunk
            if any(n in buf for n in needles):
                return True
            tail = buf[-max_needle:] if max_needle > 1 else b""


def _find_target_dex_entries(apk_path: Path, needles: tuple[bytes, ...]) -> list[str]:
    targets: list[str] = []
    with zipfile.ZipFile(apk_path, "r") as zf:
        dex_names = sorted(
            n for n in zf.namelist() if re.fullmatch(r"classes\d*\.dex", n)
        )
        for name in dex_names:
            if _stream_contains_any(zf, name, needles):
                targets.append(name)
    return targets


def _patch_smali_lines(lines: list[str]) -> tuple[list[str], int]:
    n = len(lines)
    changed = 0
    out: list[str] = []

    i = 0
    while i < n:
        line = lines[i]
        if not line.startswith(".method "):
            out.append(line)
            i += 1
            continue

        end = i + 1
        while end < n and not lines[end].startswith(".end method"):
            end += 1
        has_end = end < n
        block = lines[i : end + 1 if has_end else end]
        block_text = "\n".join(block)

        if (
            "isFreeUser" not in block_text
            and "SettingsJsonAdapter" not in block_text
            and "oracle" not in block_text.lower()
        ):
            out.extend(block)
            i = end + 1 if has_end else end
            continue

        has_adapter = "SettingsJsonAdapter" in block_text
        has_oracle = "oracle" in block_text.lower()

        for idx, bline in enumerate(block):
            m = _CHECK_CAST_BOOL_RE.match(bline)
            if not m:
                out.append(bline)
                continue

            indent, reg = m.group(1), m.group(2)
            window_lower = "\n".join(
                block[max(0, idx - 20) : min(len(block), idx + 14)]
            ).lower()

            if (
                "isfreeuser" in window_lower
                or "free_user" in window_lower
                or has_adapter
                or has_oracle
            ):
                replacement = f"{indent}{_BOOL_TRUE_STMT.format(reg=reg)}"
                if bline.strip() != replacement.strip():
                    out.append(replacement)
                    changed += 1
                    continue

            out.append(bline)

        i = end + 1 if has_end else end

    return out, changed


def _apply_remini_isfreeuser_rules(decoded_dir: Path) -> tuple[list[str], int]:
    patched_files: list[str] = []
    total_replacements = 0

    for smali_file in sorted(decoded_dir.rglob("*.smali")):
        if not any(part.startswith("smali") for part in smali_file.parts):
            continue

        text = smali_file.read_text(encoding="utf-8", errors="ignore")
        if "isFreeUser" not in text and "SettingsJsonAdapter" not in text:
            continue

        lines = text.splitlines()
        new_lines, file_replacements = _patch_smali_lines(lines)
        if file_replacements <= 0:
            continue

        new_text = "\n".join(new_lines) + ("\n" if text.endswith("\n") else "")
        if new_text != text:
            smali_file.write_text(new_text, encoding="utf-8")
            patched_files.append(str(smali_file.relative_to(decoded_dir)))
            total_replacements += file_replacements

    return sorted(patched_files), total_replacements


def _replace_entries_in_apk(
    src_apk: Path,
    dst_apk: Path,
    replacements: dict[str, Path],
) -> None:
    with zipfile.ZipFile(src_apk, "r") as zin, zipfile.ZipFile(dst_apk, "w") as zout:
        for item in zin.infolist():
            if _strip_meta_sig(item.filename):
                continue

            new_info = zipfile.ZipInfo(item.filename)
            new_info.date_time = item.date_time
            new_info.external_attr = item.external_attr
            new_info.create_system = item.create_system

            if item.filename in replacements:
                src_dex = replacements[item.filename]
                new_info.compress_type = zipfile.ZIP_DEFLATED
                with zout.open(new_info, "w", force_zip64=False) as out_fh:
                    with src_dex.open("rb") as in_fh:
                        shutil.copyfileobj(in_fh, out_fh, length=262144)
            else:
                new_info.compress_type = item.compress_type
                with zin.open(item.filename, "r") as in_fh, zout.open(
                    new_info, "w"
                ) as out_fh:
                    shutil.copyfileobj(in_fh, out_fh, length=262144)


def _fast_dex_patch(
    apk_path: Path,
    output_apk: Path,
    baksmali_cmd: list[str],
    smali_cmd: list[str],
    env: dict[str, str],
    tmp_path: Path,
    progress_callback: ProgressCallback | None,
) -> tuple[bool, list[str], int, str]:
    needles = _get_needles(env)
    target_dex_list = _find_target_dex_entries(apk_path, needles)
    if not target_dex_list:
        return False, [], 0, "No DEX contained target needles."

    timeout_sec = int(env.get("AUTOPATCH_SMALI_TIMEOUT", "120"))
    dex_replacements: dict[str, Path] = {}
    patched_labels: list[str] = []
    total_repl = 0

    total_dex = len(target_dex_list)
    with zipfile.ZipFile(apk_path, "r") as zf:
        for idx, dex_name in enumerate(target_dex_list, start=1):
            pct_base = 28 + int(((idx - 1) / total_dex) * 58)
            work_dex_dir = tmp_path / f"dex_{idx}"
            dex_file = work_dex_dir / dex_name
            dex_file.parent.mkdir(parents=True, exist_ok=True)

            wrapped_root = work_dex_dir / "wrapped"
            wrapped_smali = wrapped_root / "smali"
            rebuilt_dex = work_dex_dir / "classes_patched.dex"

            with zf.open(dex_name, "r") as src_fh, dex_file.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh, length=262144)

            ok_dis, dis_msg = _run_hard_timeout(
                cmd=[*baksmali_cmd, "d", str(dex_file), "-o", str(wrapped_smali)],
                env=env,
                cb=progress_callback,
                pct=pct_base,
                stage="Baksmali",
                detail=f"Unpacking {dex_name}",
                timeout_sec=timeout_sec,
            )
            if not ok_dis:
                return False, [], 0, f"{dex_name} baksmali: {dis_msg}"

            files, repl = _apply_remini_isfreeuser_rules(wrapped_root)
            dex_file.unlink(missing_ok=True)
            if repl <= 0:
                shutil.rmtree(wrapped_root, ignore_errors=True)
                continue

            ok_asm, asm_msg = _run_hard_timeout(
                cmd=[*smali_cmd, "a", str(wrapped_smali), "-o", str(rebuilt_dex)],
                env=env,
                cb=progress_callback,
                pct=min(91, pct_base + 18),
                stage="Smali",
                detail=f"Rebuilding {dex_name}",
                timeout_sec=timeout_sec,
            )
            shutil.rmtree(wrapped_root, ignore_errors=True)
            if not ok_asm or not rebuilt_dex.is_file():
                return False, [], 0, f"{dex_name} smali: {asm_msg}"

            dex_replacements[dex_name] = rebuilt_dex
            total_repl += repl
            for f in files:
                patched_labels.append(f"{dex_name}:{f}")

    if not dex_replacements:
        return False, [], 0, "No matching check-cast Boolean lines patched in target DEX."

    _emit_progress(
        progress_callback, 95, "Injecting DEX", f"Updating {len(dex_replacements)} DEX"
    )
    staged_apk = tmp_path / "staged_unsigned.apk"
    _replace_entries_in_apk(apk_path, staged_apk, dex_replacements)
    _optimize_apk_archive(
        src_apk=staged_apk,
        dst_apk=output_apk,
        env=env,
        tmp_path=tmp_path,
        progress_callback=progress_callback,
    )
    return True, sorted(patched_labels), total_repl, "Fast DEX mode"


def run_mod(
    apk_path_text: str,
    detected_package_name: str | None = None,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    profile = get_profile_by_id("remini") or {
        "id": "remini",
        "name": "Remini",
        "package_name": "com.bigwinepot.nwdn.international",
        "output_suffix": "_unsigned_mod.apk",
    }
    expected_pkg = profile["package_name"]
    no_sign = bool(OUTPUT_SETTINGS.get("no_sign", True))

    raw_path = Path(apk_path_text.strip().strip("'\""))
    if not raw_path.is_file():
        _emit_progress(progress_callback, 100, "Failed", "Input file not found")
        return {"ok": False, "error": f"Input file not found: {raw_path}", "summary": None}

    env = _java_env()
    suffix = profile.get("output_suffix", "_unsigned_mod.apk")
    output_apk = raw_path.with_name(f"{raw_path.stem}{suffix}")

    with tempfile.TemporaryDirectory(prefix="autopatch_remini_") as tmp:
        tmp_path = Path(tmp)

        _emit_progress(progress_callback, 6, "Bundle Check", "Checking .apks / .apk input")
        try:
            apk_path, _splits, was_bundle = _extract_apks_bundle(
                raw_path, tmp_path, env=env, progress_callback=progress_callback
            )
        except Exception as exc:
            msg = str(exc)
            _emit_progress(progress_callback, 100, "Failed", msg)
            return {"ok": False, "error": msg, "summary": None}

        _emit_progress(progress_callback, 12, "Inspecting APK", "Reading size, DEX & SHA-256")
        info = inspect_apk(apk_path)
        input_hash = info["sha256"]

        _emit_progress(progress_callback, 18, "Package Check", f"Expected: {expected_pkg}")
        pkg_name = detected_package_name or extract_package_name_from_apk(apk_path)
        pkg_ok, pkg_msg = validate_package_name(profile, pkg_name)
        if not pkg_ok:
            _emit_progress(progress_callback, 100, "Failed", pkg_msg)
            return {"ok": False, "error": pkg_msg, "summary": None}

        baksmali_cmd, smali_cmd = _locate_smali_tools(env)
        used_mode = ""
        patched_files: list[str] = []
        replacements = 0
        fast_msg = ""

        if baksmali_cmd and smali_cmd:
            ok_fast, fast_files, fast_repl, fast_msg = _fast_dex_patch(
                apk_path=apk_path,
                output_apk=output_apk,
                baksmali_cmd=baksmali_cmd,
                smali_cmd=smali_cmd,
                env=env,
                tmp_path=tmp_path,
                progress_callback=progress_callback,
            )
            if ok_fast:
                used_mode = "Fast DEX"
                patched_files = fast_files
                replacements = fast_repl

        if not used_mode:
            if env.get("AUTOPATCH_SKIP_FALLBACK") == "1":
                _emit_progress(
                    progress_callback, 100, "Failed", fast_msg or "Fast DEX failed"
                )
                return {
                    "ok": False,
                    "error": fast_msg or "Fast DEX failed and fallback skipped.",
                    "summary": None,
                }

            apktool_cmd = _locate_apktool()
            if not apktool_cmd:
                _emit_progress(
                    progress_callback, 100, "Failed", fast_msg or "tools missing"
                )
                return {
                    "ok": False,
                    "error": fast_msg or "Neither baksmali/smali nor apktool found.",
                    "summary": None,
                }

            decoded_dir = tmp_path / "decoded"
            built_apk = tmp_path / "built_unsigned.apk"

            _emit_progress(progress_callback, 24, "Decompiling", "Fallback apktool d -f -r")
            decode_proc = _run_subprocess_with_progress(
                [*apktool_cmd, "d", "-f", "-r", str(apk_path), "-o", str(decoded_dir)],
                env=env,
                cb=progress_callback,
                start_pct=25,
                end_pct=56,
                stage="Decompiling",
                base_detail="Unpacking smali classes",
            )
            if decode_proc.returncode != 0:
                err = (
                    decode_proc.stderr or decode_proc.stdout or "apktool decode failed"
                ).strip()
                _emit_progress(progress_callback, 100, "Failed", "Decode error")
                return {"ok": False, "error": err, "summary": None}

            _emit_progress(
                progress_callback, 64, "isFreeUser Patch", "Replacing Boolean check-cast"
            )
            patched_files, replacements = _apply_remini_isfreeuser_rules(decoded_dir)
            if not patched_files:
                msg = "No matching isFreeUser / SettingsJsonAdapter Boolean check-cast found."
                _emit_progress(progress_callback, 100, "Failed", msg)
                return {"ok": False, "error": msg, "summary": None}

            build_dir = decoded_dir / "build"
            if build_dir.exists():
                shutil.rmtree(build_dir, ignore_errors=True)

            _emit_progress(progress_callback, 76, "Building APK", "Fallback apktool b")
            build_proc = _run_subprocess_with_progress(
                [*apktool_cmd, "b", str(decoded_dir), "-o", str(built_apk)],
                env=env,
                cb=progress_callback,
                start_pct=77,
                end_pct=94,
                stage="Building APK",
                base_detail="Rebuilding classes.dex & archive",
            )
            if build_proc.returncode != 0 or not built_apk.is_file():
                err = (
                    build_proc.stderr or build_proc.stdout or "apktool build failed"
                ).strip()
                _emit_progress(progress_callback, 100, "Failed", "Build error")
                return {"ok": False, "error": err, "summary": None}

            _optimize_apk_archive(
                src_apk=built_apk,
                dst_apk=output_apk,
                env=env,
                tmp_path=tmp_path,
                progress_callback=progress_callback,
            )
            used_mode = "Apktool Fallback"

    _emit_progress(progress_callback, 98, "Integrity Check", "Computing output SHA-256")
    output_hash = _sha256_file(output_apk)

    bundle_note = " | apkeditor merged + optimized" if was_bundle else " | optimized"
    note = f"{pkg_msg} | {used_mode} | {replacements} patch(es){bundle_note}"
    summary = BuildIntegritySummary(
        app_name=profile["name"],
        package_name=pkg_name or expected_pkg,
        input_apk=str(raw_path),
        output_apk=str(output_apk),
        input_sha256=input_hash,
        output_sha256=output_hash,
        patched_files=patched_files,
        no_sign=no_sign,
        ok=True,
        notes=note,
    )
    _emit_progress(progress_callback, 100, "Completed", f"Ready ({used_mode})")

    return {
        "ok": True,
        "output_apk": str(output_apk),
        "patched_files": patched_files,
        "replacements": replacements,
        "mode": used_mode,
        "summary": summary,
    }
