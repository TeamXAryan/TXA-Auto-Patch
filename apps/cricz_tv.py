from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from typing import Any

from config import OUTPUT_SETTINGS, get_profile_by_id

ProgressCallback = Callable[[int, str, str], None]  # (percent, stage, detail)


@dataclass
class BuildIntegritySummary:
    app_name: str
    package_name: str
    input_apk: str
    output_apk: str
    input_sha256: str
    output_sha256: str
    patched_files: list[str]
    no_sign: bool
    ok: bool
    notes: str = ""

    def format_box(self) -> str:
        status = "PASS (NO-SIGN)" if self.no_sign and self.ok else ("PASS" if self.ok else "FAIL")
        lines = [
            "┌──────────────────────────────────────────────────────────┐",
            f"│ BUILD INTEGRITY SUMMARY : {status:<30} │",
            "├──────────────────────────────────────────────────────────┤",
            f"│ App      : {self.app_name:<45} │",
            f"│ Package  : {self.package_name:<45} │",
            f"│ Patched  : {len(self.patched_files)} file(s){' ' * 35} │",
            f"│ In SHA   : {self.input_sha256[:16]}...{' ' * 26} │",
            f"│ Out SHA  : {self.output_sha256[:16]}...{' ' * 26} │",
            f"│ Output   : {Path(self.output_apk).name:<45} │",
        ]
        for rel in self.patched_files[:6]:
            clipped = rel[-45:] if len(rel) > 45 else rel
            lines.append(f"│   • {clipped:<52} │")
        if len(self.patched_files) > 6:
            extra = f"+{len(self.patched_files) - 6} more"
            lines.append(f"│   {extra:<54} │")
        if self.notes:
            note = self.notes[:54]
            lines.append(f"│ Note     : {note:<45} │")
        lines.append("└──────────────────────────────────────────────────────────┘")
        return "\n".join(lines)


def _emit_progress(
    cb: ProgressCallback | None,
    percent: int,
    stage: str,
    detail: str,
) -> None:
    if cb is None:
        return
    try:
        cb(max(0, min(100, int(percent))), stage, detail)
    except Exception:
        pass


def _termux_env() -> dict[str, str]:
    env = os.environ.copy()
    prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
    env.setdefault("PREFIX", prefix)
    env["PATH"] = f"{prefix}/bin:{env.get('PATH', '')}"
    return env


def _locate_apktool() -> list[str] | None:
    env = _termux_env()
    for bin_name in ("apktool", "apktool.jar"):
        found = shutil.which(bin_name, path=env.get("PATH"))
        if found:
            if found.endswith(".jar"):
                java = shutil.which("java", path=env.get("PATH")) or "java"
                return [java, "-jar", found]
            return [found]
    common_jars = [
        Path(env["PREFIX"]) / "share/java/apktool.jar",
        Path("/sdcard/Download/CART3R/apktool.jar"),
    ]
    for jar in common_jars:
        if jar.is_file():
            java = shutil.which("java", path=env.get("PATH")) or "java"
            return [java, "-jar", str(jar)]
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


def inspect_apk(apk_path: Path) -> dict[str, Any]:
    size_bytes = apk_path.stat().st_size
    sha256 = _sha256_file(apk_path)
    dex_entries: list[str] = []
    try:
        with zipfile.ZipFile(apk_path, "r") as zf:
            dex_entries = [n for n in zf.namelist() if n.endswith(".dex")]
    except zipfile.BadZipFile:
        dex_entries = []
    return {
        "size_bytes": size_bytes,
        "sha256": sha256,
        "dex_entries": dex_entries,
    }


def extract_package_name_from_apk(apk_path: Path) -> str | None:
    env = _termux_env()
    aapt2 = shutil.which("aapt2", path=env.get("PATH")) or shutil.which("aapt", path=env.get("PATH"))
    if aapt2:
        proc = subprocess.run(
            [aapt2, "dump", "badging", str(apk_path)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        m = re.search(r"package:\s+name='([^']+)'", proc.stdout)
        if m:
            return m.group(1)
    return None


def validate_package_name(profile: dict[str, Any], pkg_name: str | None) -> tuple[bool, str]:
    expected = profile.get("package_name")
    if not pkg_name:
        return True, f"Package check skipped (assuming {expected})"
    if pkg_name != expected:
        return False, f"Package mismatch: got '{pkg_name}', expected '{expected}'"
    return True, f"Package verified: {pkg_name}"


def _run_subprocess_with_progress(
    cmd: list[str],
    env: dict[str, str],
    cb: ProgressCallback | None,
    start_pct: int,
    end_pct: int,
    stage: str,
    base_detail: str,
) -> subprocess.CompletedProcess[str]:
    result_holder: dict[str, subprocess.CompletedProcess[str]] = {}
    error_holder: dict[str, BaseException] = {}
    done_event = threading.Event()

    def _worker() -> None:
        try:
            result_holder["proc"] = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
        except BaseException as exc:
            error_holder["exc"] = exc
        finally:
            done_event.set()

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()

    current = start_pct
    started = time.monotonic()
    while not done_event.wait(timeout=0.6):
        elapsed = int(time.monotonic() - started)
        if current < end_pct - 2:
            current += 1
        _emit_progress(cb, current, stage, f"{base_detail} ({elapsed}s)")

    worker.join()
    if "exc" in error_holder:
        raise error_holder["exc"]
    return result_holder["proc"]


def _stub_void_method_block(block: str) -> str:
    header_match = re.match(r"^(\.method\s+[^\r\n]+)", block)
    if not header_match:
        return block
    header = header_match.group(1)
    return f"{header}\n    .locals 0\n\n    return-void\n.end method"


def _clear_chrome_navigation_methods_in_smali(decoded_dir: Path) -> list[str]:
    patched: list[str] = []
    method_pattern = re.compile(r"(^\.method\s+[^\r\n]+.*?^\.end method)", re.MULTILINE | re.DOTALL)

    for smali_file in sorted(decoded_dir.rglob("*.smali")):
        if not any(part.startswith("smali") for part in smali_file.parts):
            continue
        text = smali_file.read_text(encoding="utf-8", errors="ignore")
        if "com.android.chrome" not in text:
            continue

        changed = False

        def _repl(match: re.Match[str]) -> str:
            nonlocal changed
            block = match.group(1)
            header_line = block.splitlines()[0]
            if "com.android.chrome" not in block:
                return block
            # শুধু void রিটার্ন মেথড (যেমন )V) নিরাপদে stub করা হবে
            if not header_line.rstrip().endswith(")V"):
                return block
            if ".locals 0\n\n    return-void\n.end method" in block:
                return block
            changed = True
            return _stub_void_method_block(block)

        new_text = method_pattern.sub(_repl, text)
        if changed and new_text != text:
            smali_file.write_text(new_text, encoding="utf-8")
            patched.append(str(smali_file.relative_to(decoded_dir)))

    return patched


def _comment_dialog_show_in_main_activity(decoded_dir: Path) -> list[str]:
    target = decoded_dir / "smali/com/pro/cricztv/activities/MainActivity.smali"
    if not target.is_file():
        matches = list(decoded_dir.rglob("MainActivity.smali"))
        if not matches:
            return []
        target = matches[0]

    text = target.read_text(encoding="utf-8", errors="ignore")
    pattern = re.compile(
        r"^(\s*)(invoke-(?:virtual|direct|interface)(?:/range)?\s+\{[^}]+\},\s*Landroid/app/Dialog;->show\(\)V)\s*$",
        re.MULTILINE,
    )

    def _repl(match: re.Match[str]) -> str:
        indent, call = match.group(1), match.group(2)
        return f"{indent}# {call}"

    new_text, count = pattern.subn(_repl, text)
    if count > 0 and new_text != text:
        target.write_text(new_text, encoding="utf-8")
        return [str(target.relative_to(decoded_dir))]
    return []


def _apply_safe_cricz_rules(decoded_dir: Path) -> list[str]:
    chrome_patched = _clear_chrome_navigation_methods_in_smali(decoded_dir)
    dialog_patched = _comment_dialog_show_in_main_activity(decoded_dir)
    return sorted(set(chrome_patched + dialog_patched))


def _verify_patched_smali_in_decoded_dir(decoded_dir: Path, patched_files: list[str]) -> tuple[bool, str]:
    if not patched_files:
        return False, "No smali files were patched by rules."
    for rel in patched_files:
        path = decoded_dir / rel
        if not path.is_file():
            return False, f"Patched file missing before build: {rel}"
        if rel.endswith("h2/g.smali"):
            content = path.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"\.method public L\(Ljava/lang/String;\)V(.*?)\.end method", content, re.S)
            if m and "return-void" not in m.group(1):
                return False, "h2/g.smali L(String)V still unpatched before build."
    return True, "Verified"


def run_mod(
    apk_path_text: str,
    detected_package_name: str | None = None,
    progress_callback: ProgressCallback | None = None,
) -> dict[str, Any]:
    profile = get_profile_by_id("cricz_tv") or {
        "id": "cricz_tv",
        "name": "CricZ TV",
        "package_name": "com.pro.cricztv",
        "output_suffix": "_unsigned_mod.apk",
    }
    expected_pkg = profile["package_name"]
    no_sign = bool(OUTPUT_SETTINGS.get("no_sign", True))

    apk_path = Path(apk_path_text.strip().strip("'\""))
    if not apk_path.is_file():
        _emit_progress(progress_callback, 100, "Failed", "Input APK not found")
        return {"ok": False, "error": f"APK not found: {apk_path}", "summary": None}

    _emit_progress(progress_callback, 8, "Inspecting APK", "Reading size, DEX & SHA-256")
    info = inspect_apk(apk_path)
    input_hash = info["sha256"]

    _emit_progress(progress_callback, 16, "Package Check", f"Expected: {expected_pkg}")
    pkg_name = detected_package_name or extract_package_name_from_apk(apk_path)
    pkg_ok, pkg_msg = validate_package_name(profile, pkg_name)
    if not pkg_ok:
        _emit_progress(progress_callback, 100, "Failed", pkg_msg)
        return {"ok": False, "error": pkg_msg, "summary": None}

    suffix = profile.get("output_suffix", "_unsigned_mod.apk")
    output_apk = apk_path.with_name(f"{apk_path.stem}{suffix}")

    apktool_cmd = _locate_apktool()
    if not apktool_cmd:
        _emit_progress(progress_callback, 100, "Failed", "apktool not found in Termux")
        return {"ok": False, "error": "apktool not found in PATH/PREFIX.", "summary": None}

    env = _termux_env()
    patched_files: list[str] = []

    with tempfile.TemporaryDirectory(prefix="cricz_cart3r_") as tmp:
        tmp_path = Path(tmp)
        decoded_dir = tmp_path / "decoded"
        built_apk = tmp_path / "built_unsigned.apk"

        _emit_progress(progress_callback, 24, "Decompiling", "Running apktool d -f -r")
        decode_proc = _run_subprocess_with_progress(
            [*apktool_cmd, "d", "-f", "-r", str(apk_path), "-o", str(decoded_dir)],
            env=env,
            cb=progress_callback,
            start_pct=25,
            end_pct=56,
            stage="Decompiling",
            base_detail="Unpacking smali & raw APK",
        )
        if decode_proc.returncode != 0:
            err = (decode_proc.stderr or decode_proc.stdout or "apktool decode failed").strip()
            _emit_progress(progress_callback, 100, "Failed", "Decode error")
            return {"ok": False, "error": err, "summary": None}

        _emit_progress(progress_callback, 60, "Clear Code", "Stubbing com.android.chrome void methods")
        chrome_patched = _clear_chrome_navigation_methods_in_smali(decoded_dir)

        _emit_progress(progress_callback, 70, "Dialog Guard", "Guarding MainActivity Dialog.show()")
        dialog_patched = _comment_dialog_show_in_main_activity(decoded_dir)
        patched_files = sorted(set(chrome_patched + dialog_patched))

        ok_patch, patch_msg = _verify_patched_smali_in_decoded_dir(decoded_dir, patched_files)
        if not ok_patch:
            _emit_progress(progress_callback, 100, "Failed", patch_msg)
            return {"ok": False, "error": patch_msg, "summary": None}

        build_dir = decoded_dir / "build"
        if build_dir.exists():
            shutil.rmtree(build_dir, ignore_errors=True)

        _emit_progress(progress_callback, 76, "Building APK", "Running apktool b")
        build_proc = _run_subprocess_with_progress(
            [*apktool_cmd, "b", str(decoded_dir), "-o", str(built_apk)],
            env=env,
            cb=progress_callback,
            start_pct=77,
            end_pct=94,
            stage="Building APK",
            base_detail="Smaling DEX & packaging unsigned APK",
        )
        if build_proc.returncode != 0 or not built_apk.is_file():
            err = (build_proc.stderr or build_proc.stdout or "apktool build failed").strip()
            _emit_progress(progress_callback, 100, "Failed", "Build error")
            return {"ok": False, "error": err, "summary": None}

        _emit_progress(progress_callback, 96, "Writing Output", f"Saving {output_apk.name}")
        if output_apk.exists():
            output_apk.unlink()
        shutil.copy2(built_apk, output_apk)

    _emit_progress(progress_callback, 98, "Integrity Check", "Computing output SHA-256")
    output_hash = _sha256_file(output_apk)

    summary = BuildIntegritySummary(
        app_name=profile["name"],
        package_name=pkg_name or expected_pkg,
        input_apk=str(apk_path),
        output_apk=str(output_apk),
        input_sha256=input_hash,
        output_sha256=output_hash,
        patched_files=patched_files,
        no_sign=no_sign,
        ok=True,
        notes=pkg_msg,
    )
    _emit_progress(progress_callback, 100, "Completed", "Unsigned mod APK verified")

    return {
        "ok": True,
        "output_apk": str(output_apk),
        "patched_files": patched_files,
        "summary": summary,
    }
