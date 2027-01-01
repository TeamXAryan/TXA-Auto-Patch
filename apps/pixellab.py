from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable


def _resolve_repo_root() -> Path:
    env_root = os.environ.get("TXA_REPO_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser()
    here = Path(__file__).resolve()
    if here.parent.name.lower() == "apps":
        return here.parent.parent
    return Path.cwd()


def _resolve_tools_dir(repo_root: Path) -> Path:
    env_tools = os.environ.get("TXA_TOOLS_DIR", "").strip()
    if env_tools:
        return Path(env_tools).expanduser()
    for candidate in (
        repo_root / "Tools",
        repo_root / "tools",
        Path.cwd() / "Tools",
        Path.cwd() / "tools",
    ):
        if candidate.is_dir():
            return candidate
    return repo_root / "Tools"


def _resolve_default_out_dir(repo_root: Path) -> Path:
    env_out = os.environ.get("TXA_OUT_DIR", "").strip()
    if env_out:
        return Path(env_out).expanduser()
    mt2_dir = Path("/storage/emulated/0/MT2/apks")
    if mt2_dir.parent.exists():
        return mt2_dir
    downloads = Path.home() / "storage" / "downloads"
    if downloads.exists():
        return downloads / "TXA-Auto-Patch-Output"
    return repo_root / "output"


def _resolve_tmp_base() -> Path:
    base = Path(tempfile.gettempdir()) / "txa_auto_patch"
    base.mkdir(parents=True, exist_ok=True)
    return base


REPO_ROOT = _resolve_repo_root()
TOOLS_DIR = _resolve_tools_dir(REPO_ROOT)
DEFAULT_OUT_DIR = _resolve_default_out_dir(REPO_ROOT)
PACKAGE_NAME = "com.imaginstudio.imagetools.pixellab"

PIXELLAB_APK_ONLY_MESSAGE = "Apks not supported. Please Inter Apk path."

_JAVA_HEAP = os.environ.get("TXA_JAVA_HEAP", "-Xms128m -Xmx1024m").split()
_DEX_TIMEOUT_SEC = float(os.environ.get("TXA_DEX_TIMEOUT_SEC", "600"))
_WORKERS = max(1, min(int(os.environ.get("TXA_DEX_WORKERS", "2")), 4))

_SPINNER = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_PULSE = ("✦", "❖", "◈", "◆")
_TICK = 0
_START = 0.0

_RE_DEX_NAME = re.compile(r"^classes\d*\.dex$")

_RE_METHOD_BLOCK = re.compile(
    r"(?m)^(\.method\b[^\r\n]*\n[\s\S]*?^\.end method)"
)
_RE_HANDLE_PURCHASES_SIG = re.compile(
    r"\.method\b[^\r\n]*(?:\bhandlePurchases\b[^\r\n]*\)Z|[^\r\n]*billing[^\r\n]*\(Ljava/util/List;\)Z)"
)
_RE_ON_CREATE_SIG = re.compile(
    r"\.method\b[^\r\n]*\bonCreate\(Landroid/os/Bundle;\)V"
)

_STAGE_COLORS = {
    "PREP": "\x1b[38;5;39m",
    "DEX": "\x1b[38;5;45m",
    "PACK": "\x1b[38;5;213m",
    "ALIGN": "\x1b[38;5;220m",
    "DONE": "\x1b[38;5;84m",
}


def _tty_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return bool(os.isatty(1))
    except Exception:
        return False


def _fmt_time(sec: float) -> str:
    s = max(0, int(sec))
    m, s = divmod(s, 60)
    return f"{m:02d}:{s:02d}"


def _gradient_bar(pct: int, cols: int = 30, color: bool = True) -> str:
    p = max(0, min(100, pct))
    exact = (p / 100.0) * cols
    full = int(exact)
    frac = exact - full
    blocks = (" ", "▏", "▎", "▍", "▌", "▋", "▊", "▉")
    head = blocks[min(7, int(frac * 8))] if full < cols else ""

    if not color:
        pad = max(0, cols - full - (1 if head else 0))
        return ("█" * full) + head + ("·" * pad)

    palette = (
        "\x1b[38;5;33m",
        "\x1b[38;5;39m",
        "\x1b[38;5;45m",
        "\x1b[38;5;50m",
        "\x1b[38;5;49m",
        "\x1b[38;5;84m",
        "\x1b[38;5;155m",
        "\x1b[38;5;220m",
    )
    rst = "\x1b[0m"
    out: list[str] = []
    for i in range(full):
        c = palette[min(len(palette) - 1, (i * len(palette)) // max(1, cols))]
        out.append(f"{c}━{rst}")
    if head:
        c = palette[min(len(palette) - 1, (full * len(palette)) // max(1, cols))]
        out.append(f"{c}{head}{rst}")
    rem = cols - full - (1 if head else 0)
    if rem > 0:
        out.append(f"\x1b[38;5;238m{'╌' * rem}{rst}")
    return "".join(out)


def _anim(cb, pct: int, tag: str, done: bool = False) -> None:
    global _TICK
    color = _tty_color()
    spin = _PULSE[_TICK % len(_PULSE)] if done else _SPINNER[_TICK % len(_SPINNER)]
    _TICK += 1
    elapsed = _fmt_time(time.monotonic() - _START)
    bar = _gradient_bar(pct, cols=30, color=color)

    stage_key = tag.split()[0].upper() if tag else "PREP"
    stage_col = _STAGE_COLORS.get(stage_key, "\x1b[38;5;45m")

    if callable(cb):
        try:
            cb(pct, tag, elapsed)
            return
        except TypeError:
            try:
                cb(f"{spin} {pct:3d}% {elapsed} {tag}")
                return
            except Exception:
                pass
        except Exception:
            pass

    if color:
        rst = "\x1b[0m"
        line = (
            f"\r\x1b[2K  {stage_col}{spin}{rst} {bar} "
            f"\x1b[1;97m{pct:3d}%{rst} "
            f"\x1b[38;5;245m⏱ {elapsed}{rst} "
            f"{stage_col}▸ {tag}{rst}"
        )
        print(line, end="\n" if done else "", flush=True)
    else:
        print(f"  {spin} {pct:3d}% {elapsed} {tag}", flush=True)


def format_apks_rejected_box(apks_path: Path | None = None, width: int = 56) -> str:
    msg = PIXELLAB_APK_ONLY_MESSAGE
    inner = max(len(msg), width - 4)
    b, t, rst = "\x1b[38;5;45m", "\x1b[1;38;5;220m", "\x1b[0m"
    top = f"{b}╭{'─' * (inner + 2)}╮{rst}"
    mid = f"{b}│{rst} {t}{msg.center(inner)}{rst} {b}│{rst}"
    bot = f"{b}╰{'─' * (inner + 2)}╯{rst}"
    return "\n".join([top, mid, bot])


def print_apks_rejected_box(apks_path: Path | None = None, stream=None) -> str:
    box = format_apks_rejected_box(apks_path)
    if stream:
        stream(box)
    else:
        print(box, flush=True)
    return box


def _find_java_bin() -> str:
    env_java = os.environ.get("JAVA_HOME", "").strip()
    if env_java:
        cand = Path(env_java) / "bin" / "java"
        if cand.is_file():
            return str(cand)
    which_java = shutil.which("java")
    if which_java:
        return which_java
    termux_java = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr")) / "bin" / "java"
    if termux_java.is_file():
        return str(termux_java)
    raise FileNotFoundError("Java runtime not found.")


def _java_cmd(jar_path: Path, args: list[str], heap: list[str] | None = None) -> list[str]:
    java_bin = _find_java_bin()
    opts = heap if heap is not None else _JAVA_HEAP
    return [java_bin, "-XX:+UseSerialGC", "-XX:TieredStopAtLevel=1", *opts, "-jar", str(jar_path), *args]


def _find_jar(keywords: tuple[str, ...]) -> Path:
    prefix = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
    search_dirs = [
        TOOLS_DIR,
        REPO_ROOT / "tools",
        REPO_ROOT,
        prefix / "share/auto-patch/tools",
        prefix / "share/android-sdk/cmdline-tools/latest/lib",
        prefix / "share/java",
        Path.home() / ".local/share/auto-patch/tools",
    ]
    kw_low = [k.lower() for k in keywords]

    for base in search_dirs:
        if not base.is_dir():
            continue
        try:
            for jar in sorted(base.iterdir(), key=lambda p: p.name.lower()):
                if jar.is_file() and jar.suffix.lower() == ".jar":
                    name = jar.name.lower()
                    if all(k in name for k in kw_low):
                        return jar
        except OSError:
            continue

    raise FileNotFoundError(f"Jar not found for keywords: {keywords} in {TOOLS_DIR}")


def _disassemble_dex(baksmali_jar: Path, dex_path: Path, out_dir: Path) -> subprocess.CompletedProcess[str] | None:
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    cmd = _java_cmd(baksmali_jar, ["d", str(dex_path), "-o", str(out_dir)])
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=_DEX_TIMEOUT_SEC)
    except Exception:
        return None


def _patch_handle_purchases_body(body: str, stats: dict[str, int]) -> tuple[str, int]:
    lines = body.splitlines(keepends=True)
    hits = 0

    for i, line in enumerate(lines):
        m = re.match(r"^([ \t]*const(?:/4|/16)?\s+)([vp]\d+),\s*(?:0x0|0)(\s*(?:#.*)?\r?\n?)$", line)
        if not m:
            continue
        prev_ctx = "".join(lines[max(0, i - 6) : i])
        next_ctx = "".join(lines[i + 1 : min(len(lines), i + 12)])
        if ":cond_" in next_ctx or "iterator" in prev_ctx or "BillingClient" in prev_ctx:
            lines[i] = f"{m.group(1)}{m.group(2)}, 0x1{m.group(3)}"
            stats["handle_init_1"] = stats.get("handle_init_1", 0) + 1
            hits += 1
            break

    for i, line in enumerate(lines):
        if "Lcom/android/billingclient/api/Purchase;->isAcknowledged()Z" in line:
            for j in range(i + 1, min(len(lines), i + 8)):
                m_res = re.match(r"^[ \t]*move-result\s+([vp]\d+)\s*$", lines[j])
                reg_hint = m_res.group(1) if m_res else None
                m_if = re.match(r"^([ \t]*)if-(nez|eqz)\s+([vp]\d+),\s*(:[A-Za-z0-9_]+)(.*)$", lines[j])
                if m_if:
                    indent, cond_op, reg, label, tail = m_if.groups()
                    forced_val = "0x1" if cond_op == "nez" else "0x0"
                    lines[j] = f"{indent}const/4 {reg}, {forced_val}\n{indent}if-{cond_op} {reg}, {label}{tail}"
                    stats["handle_ack_bypass"] = stats.get("handle_ack_bypass", 0) + 1
                    hits += 1
                    break
                if reg_hint and j + 1 < len(lines):
                    m_if2 = re.match(r"^([ \t]*)if-(nez|eqz)\s+([vp]\d+),\s*(:[A-Za-z0-9_]+)(.*)$", lines[j + 1])
                    if m_if2:
                        indent, cond_op, reg, label, tail = m_if2.groups()
                        forced_val = "0x1" if cond_op == "nez" else "0x0"
                        lines[j + 1] = f"{indent}const/4 {reg}, {forced_val}\n{indent}if-{cond_op} {reg}, {label}{tail}"
                        stats["handle_ack_bypass"] = stats.get("handle_ack_bypass", 0) + 1
                        hits += 1
                        break
            break

    if hits:
        stats["handle_purchases"] = stats.get("handle_purchases", 0) + 1
    return "".join(lines), hits


def _patch_on_create_body(body: str, stats: dict[str, int]) -> tuple[str, int]:
    lines = body.splitlines(keepends=True)
    hits = 0

    for i, line in enumerate(lines):
        if '"Ax3Rf3"' not in line:
            continue
        for j in range(i + 1, min(len(lines), i + 10)):
            m_res = re.match(r"^[ \t]*move-result(?:-object)?\s+([vp]\d+)\s*$", lines[j])
            if not m_res:
                continue
            reg = m_res.group(1)
            patched_branch = False
            for k in range(j + 1, min(len(lines), j + 6)):
                m_if = re.match(r"^([ \t]*)if-(eqz|nez)\s+([vp]\d+),\s*(:[A-Za-z0-9_]+)(.*)$", lines[k])
                if m_if:
                    indent, cond_op, cond_reg, label, tail = m_if.groups()
                    forced_val = "0x1" if cond_op == "eqz" else "0x0"
                    lines[k] = f"{indent}const/4 {cond_reg}, {forced_val}\n{indent}if-{cond_op} {cond_reg}, {label}{tail}"
                    stats["ax3rf3_force"] = stats.get("ax3rf3_force", 0) + 1
                    stats["on_create"] = stats.get("on_create", 0) + 1
                    hits += 1
                    patched_branch = True
                    break
            if not patched_branch:
                indent = re.match(r"^([ \t]*)", lines[j]).group(1)
                lines.insert(j + 1, f"{indent}const/4 {reg}, 0x1\n")
                stats["ax3rf3_force"] = stats.get("ax3rf3_force", 0) + 1
                stats["on_create"] = stats.get("on_create", 0) + 1
                hits += 1
            return "".join(lines), hits

    return body, hits


def _patch_smali_file(smali_file: Path, stats: dict[str, int]) -> int:
    raw = smali_file.read_text(encoding="utf-8", errors="ignore")
    text = raw.replace("\r\n", "\n")
    has_hp = "handlePurchases" in text or "isAcknowledged()Z" in text
    has_ax = "Ax3Rf3" in text
    if not (has_hp or has_ax):
        return 0

    stats["candidate_files"] = stats.get("candidate_files", 0) + 1
    hits = 0

    def _repl_method(m: re.Match[str]) -> str:
        nonlocal hits
        block = m.group(1)
        first_line = block.splitlines()[0] if block else ""
        out_block = block

        if has_hp and (_RE_HANDLE_PURCHASES_SIG.search(first_line) or "isAcknowledged()Z" in block):
            out_block, h1 = _patch_handle_purchases_body(out_block, stats)
            hits += h1

        if has_ax and (_RE_ON_CREATE_SIG.search(first_line) or '"Ax3Rf3"' in block):
            out_block, h2 = _patch_on_create_body(out_block, stats)
            hits += h2

        return out_block

    patched = _RE_METHOD_BLOCK.sub(_repl_method, text)
    if hits:
        smali_file.write_text(patched, encoding="utf-8")
        stats["files"] = stats.get("files", 0) + 1
        stats["patched_files"] = stats.get("patched_files", 0) + 1
    return hits


def _patch_smali_tree_complete(smali_dir: Path) -> tuple[int, dict[str, int]]:
    stats: dict[str, int] = {
        "files": 0,
        "candidate_files": 0,
        "patched_files": 0,
        "handle_purchases": 0,
        "handle_init_1": 0,
        "handle_ack_bypass": 0,
        "on_create": 0,
        "ax3rf3_force": 0,
    }
    total_hits = 0
    for root, _, files in os.walk(smali_dir):
        for fn in files:
            if not fn.endswith(".smali"):
                continue
            fp = Path(root) / fn
            try:
                head = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "handlePurchases" in head or "isAcknowledged()Z" in head or "Ax3Rf3" in head:
                total_hits += _patch_smali_file(fp, stats)
    return total_hits, stats


def _assemble_dex(smali_jar: Path, smali_dir: Path, out_dex: Path) -> subprocess.CompletedProcess[str] | None:
    if out_dex.exists():
        out_dex.unlink()
    cmd = _java_cmd(smali_jar, ["a", str(smali_dir), "-o", str(out_dex)])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_DEX_TIMEOUT_SEC)
    except Exception:
        return None
    stderr = proc.stderr or ""
    if (
        proc.returncode == 0
        and out_dex.is_file()
        and out_dex.stat().st_size > 0
        and "Error for input" not in stderr
        and "mismatched input" not in stderr
    ):
        return proc
    if out_dex.is_file():
        out_dex.unlink(missing_ok=True)
    return proc


def _optimize_apk(src_apk: Path, dst_apk: Path, tmp_dir: Path) -> tuple[bool, str]:
    zipalign_bin = shutil.which("zipalign")
    if zipalign_bin:
        staged = tmp_dir / "aligned_stage.apk"
        try:
            proc = subprocess.run(
                [zipalign_bin, "-p", "-f", "4", str(src_apk), str(staged)],
                capture_output=True,
                text=True,
                timeout=180,
            )
            if proc.returncode == 0 and staged.is_file() and staged.stat().st_size > 0:
                shutil.copy2(staged, dst_apk)
                return True, "zipalign-4"
        except Exception:
            pass

    shutil.copy2(src_apk, dst_apk)
    return True, "direct-preserve"


def _txa_dump_smali_err(name: str, stage: str, proc) -> None:
    try:
        lp = _resolve_tmp_base() / "txa_pixellab_smali.log"
        rc = getattr(proc, "returncode", None)
        out = getattr(proc, "stdout", "") or ""
        err = getattr(proc, "stderr", "") or ""
        with lp.open("a", encoding="utf-8") as fh:
            fh.write(f"=== {name} [{stage}] rc={rc} ===\nSTDERR:\n{err}\nSTDOUT:\n{out}\n")
    except Exception:
        pass


def _dex_has_targets(dex_bytes: bytes) -> bool:
    return (
        b"handlePurchases" in dex_bytes
        or b"isAcknowledged" in dex_bytes
        or b"Ax3Rf3" in dex_bytes
        or b"imaginstudio/imagetools/pixellab" in dex_bytes
    )


def _process_single_dex(
    name: str,
    dex_bytes: bytes,
    baksmali_jar: Path,
    smali_jar: Path,
    tmp: Path,
) -> tuple[str, Path | None, int, dict[str, int], str | None]:
    if not _dex_has_targets(dex_bytes):
        return name, None, 0, {}, None

    dp = tmp / name
    dp.write_bytes(dex_bytes)
    sd = tmp / f"s_{dp.stem}"
    dis = _disassemble_dex(baksmali_jar, dp, sd)
    if dis is None or dis.returncode != 0:
        _txa_dump_smali_err(name, "baksmali", dis)
        shutil.rmtree(sd, ignore_errors=True)
        return name, None, 0, {}, name

    hits, st = _patch_smali_tree_complete(sd)
    if hits == 0:
        shutil.rmtree(sd, ignore_errors=True)
        return name, None, 0, st, None

    out_dex = tmp / f"{dp.stem}_patched.dex"
    asm = _assemble_dex(smali_jar, sd, out_dex)
    shutil.rmtree(sd, ignore_errors=True)
    if asm is not None and asm.returncode == 0 and out_dex.is_file():
        return name, out_dex, hits, st, None

    _txa_dump_smali_err(name, "smali", asm)
    return name, None, 0, st, name


def run_mod(
    apk_path: Path | str,
    out_dir: Path | str = DEFAULT_OUT_DIR,
    extra_libs: dict[str, Path | str] | None = None,
    inject_sigkill_libs: bool = False,
    show_guide: bool = False,
    progress_cb: Callable[[str], None] | None = None,
    progress_callback=None,
) -> dict[str, object]:
    global _START
    _START = time.monotonic()
    cb = progress_callback or progress_cb

    src = Path(apk_path).expanduser()
    dst_dir = Path(out_dir).expanduser()
    dst_dir.mkdir(parents=True, exist_ok=True)

    if src.suffix.lower() == ".apks":
        box = print_apks_rejected_box(src)
        if callable(cb):
            try:
                cb(box)
            except Exception:
                pass
        return {
            "ok": False,
            "error": "apks_not_supported",
            "package_name": PACKAGE_NAME,
            "message": PIXELLAB_APK_ONLY_MESSAGE,
        }

    if src.suffix.lower() != ".apk" or not src.is_file():
        return {
            "ok": False,
            "error": "invalid_apk_path",
            "package_name": PACKAGE_NAME,
            "message": f"Valid .apk file not found: {src}",
        }

    _anim(cb, 5, "PREP · loading jars")
    baksmali_jar = _find_jar(("baksmali",))
    smali_jar = TOOLS_DIR / "smali.jar"
    if not smali_jar.is_file():
        smali_jar = _find_jar(("smali",))

    tmp = Path(tempfile.mkdtemp(prefix="txa_pixellab_", dir=str(_resolve_tmp_base())))
    patched_dex: dict[str, Path] = {}
    total_hits = 0
    stats_total: dict[str, int] = {
        "files": 0,
        "candidate_files": 0,
        "patched_files": 0,
        "handle_purchases": 0,
        "handle_init_1": 0,
        "handle_ack_bypass": 0,
        "on_create": 0,
        "ax3rf3_force": 0,
    }
    skipped: list[str] = []
    dex_entries: list[tuple[str, bytes]] = []

    try:
        with zipfile.ZipFile(src, "r") as zin:
            dex_names = sorted(
                (n for n in zin.namelist() if _RE_DEX_NAME.match(n)),
                key=lambda x: int(re.findall(r"\d+", x)[0]) if re.findall(r"\d+", x) else 0,
            )
            for name in dex_names:
                dex_entries.append((name, zin.read(name)))

        total_dex = max(1, len(dex_entries))
        completed = 0

        with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
            futures = [
                pool.submit(_process_single_dex, name, data, baksmali_jar, smali_jar, tmp)
                for name, data in dex_entries
            ]
            for fut in as_completed(futures):
                name, out_dex, hits, st, skip_name = fut.result()
                completed += 1
                if skip_name:
                    skipped.append(skip_name)
                elif out_dex is not None:
                    patched_dex[name] = out_dex
                    total_hits += hits
                    for k, v in st.items():
                        stats_total[k] = stats_total.get(k, 0) + v
                pct = 10 + int(76 * completed / total_dex)
                _anim(cb, pct, f"DEX {completed}/{total_dex} · {total_hits} hits")

        _anim(cb, 88, "PACK · writing apk")
        out_apk = dst_dir / f"{src.stem}_unsigned_mod.apk"
        stage_apk = tmp / "stage_unsigned_mod.apk"

        with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(stage_apk, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            seen_entries: set[str] = set()

            def _write_once(name: str, data: bytes) -> None:
                if name.endswith("/") or name in seen_entries:
                    return
                seen_entries.add(name)
                if name == "resources.arsc" or (name.startswith("lib/") and name.endswith(".so")):
                    zout.writestr(name, data, compress_type=zipfile.ZIP_STORED)
                else:
                    zout.writestr(name, data, compress_type=zipfile.ZIP_DEFLATED)

            for item in zin.infolist():
                fn = item.filename
                if fn.endswith("/"):
                    continue
                if "origin.apk" in fn.lower() or fn.endswith((".SF", ".RSA", ".DSA", ".EC")):
                    continue
                if fn == "META-INF/MANIFEST.MF":
                    continue
                if fn in patched_dex:
                    _write_once(fn, patched_dex[fn].read_bytes())
                else:
                    _write_once(fn, zin.read(fn))

        _anim(cb, 95, "ALIGN · zipalign 4")
        opt_ok, opt_mode = _optimize_apk(stage_apk, out_apk, tmp)
        sha256 = hashlib.sha256(out_apk.read_bytes()).hexdigest()
        _anim(cb, 100, f"DONE · {total_hits} hits", done=True)

        return {
            "ok": True,
            "package_name": PACKAGE_NAME,
            "output_apk": str(out_apk),
            "size": out_apk.stat().st_size,
            "sha256": sha256,
            "mode": "apk-smali-only-universal",
            "optimized": opt_ok,
            "optimize_mode": opt_mode,
            "dex_patched": len(patched_dex),
            "dex_total": len(dex_entries),
            "skipped": skipped,
            "total_hits": total_hits,
            "replacements": total_hits,
            "stats": stats_total,
            "injected_libs": [],
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
