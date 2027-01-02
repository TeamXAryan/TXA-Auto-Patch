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
    for candidate in (repo_root / "Tools", repo_root / "tools", Path.cwd() / "Tools"):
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
    return repo_root / "output"


def _resolve_log_path() -> Path:
    env_log = os.environ.get("TXA_SMALI_LOG", "").strip()
    if env_log:
        return Path(env_log).expanduser()
    return Path(tempfile.gettempdir()) / "txa_auto_patch" / "txa_inshot_smali.log"


REPO_ROOT = _resolve_repo_root()
TOOLS_DIR = _resolve_tools_dir(REPO_ROOT)
DEFAULT_OUT_DIR = _resolve_default_out_dir(REPO_ROOT)
PACKAGE_NAME = "com.camerasideas.instashot"

INSHOT_APK_ONLY_MESSAGE = "Apks not supported. Please enter an .apk file path."

_JAVA_HEAP = os.environ.get("TXA_JAVA_HEAP", "-Xms128m -Xmx1024m").split()
_DEX_TIMEOUT_SEC = float(os.environ.get("TXA_DEX_TIMEOUT_SEC", "600"))
_WORKERS = max(1, min(int(os.environ.get("TXA_DEX_WORKERS", "2")), 4))
_COMMENT_ARTIFACT_RE = re.compile(r"/\*[^*\n]*\*/")

_BRAILLE = ("⣾", "⣽", "⣻", "⢿", "⡿", "⣟", "⣯", "⣷")
_TICK = 0
_START = 0.0

_RE_DEX_NAME = re.compile(r"^classes\d*\.dex$")
_RE_REG_NUM = re.compile(r"^([vp])(\d+)$")
_RE_IS_VIP_IPUT = re.compile(
    r"(?m)^([ \t]*)(iput-boolean\s+([pv]\d+),\s*[pv]\d+,\s*L[\w/$]+;->\w+:Z[\s\S]*?\",\s*isVip=)"
)
_RE_IS_VIP_FALLBACK = re.compile(
    r"(?m)^([ \t]*)(iput-boolean\s+([pv]\d+),\s*[pv]\d+,\s*L[\w/$]+;->\w+:Z)(?=(?:[^\r\n]*\r?\n){0,8}[^\r\n]*isVip=)"
)
_RE_VIP_TYPE_IPUT = re.compile(
    r"(?m)^([ \t]*)(iput\s+([pv]\d+),\s*([pv]\d+),[^\r\n]*->vipType:I)"
)
_RE_INTEGRITY_BIND = re.compile(
    r"com(?:\\?/|\.|/)google(?:\\?/|\.|/)android(?:\\?/|\.|/)play(?:\\?/|\.|/)core(?:\\?/|\.|/)"
    r"\(?(?:expressintegrityservice(?:\\?\.|\.)BIND_EXPRESS_INTEGRITY_SERVICE"
    r"|integrityservice(?:\\?\.|\.)BIND_INTEGRITY_SERVICE)\)?"
)
_RE_VENDING_CONST = re.compile(
    r'(const-string(?:/jumbo)?\s+[pv]\d+,\s*)"com\.android\.vending"',
    re.IGNORECASE,
)
_RE_METHOD_U = re.compile(
    r"(?m)^(\.method\s+[^\r\n]*\bu\(Ljava/lang/String;\)Z[\s\S]*?^\.end method)"
)
_RE_GET_BOOL_MOVE = re.compile(
    r"(invoke-interface\s+\{[^}]+\},\s*Landroid/content/SharedPreferences;->getBoolean\([^\r\n]*\)Z"
    r"(?:\s*\r?\n\s*\.line\s+\d+|\s*\r?\n)*\s*move-result(?:-object)?\s+)([pv]\d+)"
)
_RE_IAP_B = re.compile(
    r"(?m)^(\.method\s+[^\r\n]*\bb\(Landroid/content/Context;\)Ljava/lang/String;[\s\S]*?^\.end method)"
)
_RE_IAP_E = re.compile(
    r"(?m)^(\.method\s+[^\r\n]*\be\(Landroid/content/Context;\)Z[\s\S]*?^\.end method)"
)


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


def _smooth_bar(pct: int, cols: int = 28, color: bool = True) -> str:
    p = max(0, min(100, pct))
    exact = (p / 100.0) * cols
    full = int(exact)
    frac = exact - full
    blocks = (" ", "▏", "▎", "▍", "▌", "▋", "▊", "▉")
    head = blocks[min(7, int(frac * 8))] if full < cols else ""

    if not color:
        pad = max(0, cols - full - (1 if head else 0))
        return ("█" * full) + head + ("·" * pad)

    stops = ("\x1b[38;5;33m", "\x1b[38;5;39m", "\x1b[38;5;45m", "\x1b[38;5;49m", "\x1b[38;5;84m")
    rst = "\x1b[0m"
    out = []
    for i in range(full):
        c = stops[min(len(stops) - 1, (i * len(stops)) // max(1, cols))]
        out.append(f"{c}━{rst}")
    if head:
        c = stops[min(len(stops) - 1, (full * len(stops)) // max(1, cols))]
        out.append(f"{c}{head}{rst}")
    rem = cols - full - (1 if head else 0)
    if rem > 0:
        out.append(f"\x1b[38;5;237m{'─' * rem}{rst}")
    return "".join(out)


def _anim(cb, pct: int, tag: str, done: bool = False) -> None:
    global _TICK
    color = _tty_color()
    glyph = "●" if done else _BRAILLE[_TICK % len(_BRAILLE)]
    _TICK += 1
    elapsed = _fmt_time(time.monotonic() - _START)
    bar = _smooth_bar(pct, cols=28, color=color)

    if callable(cb):
        try:
            cb(pct, tag, elapsed)
            return
        except TypeError:
            try:
                cb(f"{glyph} {pct:3d}% {elapsed} {tag}")
                return
            except Exception:
                pass
        except Exception:
            pass

    if color:
        line = (
            f"\r\x1b[2K  \x1b[38;5;45m{glyph}\x1b[0m {bar} "
            f"\x1b[97;1m{pct:3d}%\x1b[0m \x1b[38;5;244m{elapsed}\x1b[0m \x1b[38;5;84m{tag}\x1b[0m"
        )
        print(line, end="\n" if done else "", flush=True)
    else:
        print(f"  {glyph} {pct:3d}% {elapsed} {tag}", flush=True)


def format_apks_rejected_box(apks_path: Path | None = None, width: int = 56) -> str:
    msg = INSHOT_APK_ONLY_MESSAGE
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


def _java_cmd(jar_path: Path, args: list[str], heap: list[str] | None = None) -> list[str]:
    env_java = os.environ.get("JAVA_HOME", "").strip()
    if env_java:
        cand = Path(env_java) / "bin" / "java"
        if cand.is_file():
            java_bin = str(cand)
        else:
            java_bin = shutil.which("java") or "java"
    else:
        java_bin = shutil.which("java") or "java"
    opts = heap if heap is not None else _JAVA_HEAP
    return [java_bin, "-XX:+UseSerialGC", "-XX:TieredStopAtLevel=1", *opts, "-jar", str(jar_path), *args]


def _find_jar(keywords: tuple[str, ...]) -> Path:
    prefix = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
    search_dirs = [
        TOOLS_DIR,
        REPO_ROOT,
        prefix / "share/android-sdk/cmdline-tools/latest/lib",
        prefix / "share/java",
    ]
    for base in search_dirs:
        if not base.exists():
            continue
        for jar in base.rglob("*.jar"):
            name = jar.name.lower()
            if all(k.lower() in name for k in keywords):
                return jar
    raise FileNotFoundError(f"Jar not found for keywords: {keywords}")


def _disassemble_dex(baksmali_jar: Path, dex_path: Path, out_dir: Path) -> subprocess.CompletedProcess[str] | None:
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    cmd = _java_cmd(baksmali_jar, ["d", str(dex_path), "-o", str(out_dir)])
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=_DEX_TIMEOUT_SEC)
    except Exception:
        return None


def _sanitize_smali_line(line: str) -> str:
    if "/*" not in line and "*/" not in line:
        return line
    return _COMMENT_ARTIFACT_RE.sub("", line).replace("/* TXA_VIP */", "").replace("/* VIP */", "")


def _const_for_reg(indent: str, reg: str, value: str) -> str | None:
    m = _RE_REG_NUM.match(reg.strip())
    if not m:
        return None
    kind, num_s = m.group(1), m.group(2)
    num = int(num_s)
    if kind == "v" and num <= 15:
        return f"{indent}const/4 {reg}, {value}"
    if num <= 255:
        return f"{indent}const/16 {reg}, {value}"
    return None


def _const_zero_for_reg(indent: str, reg: str) -> str | None:
    return _const_for_reg(indent, reg, "0x0")


def _const_one_for_reg(indent: str, reg: str) -> str | None:
    return _const_for_reg(indent, reg, "0x1")


def _patch_method_u(text: str, stats: dict[str, int]) -> str:
    def _repl_method(m: re.Match[str]) -> str:
        body = m.group(1)
        changed = False

        def _repl_call(cm: re.Match[str]) -> str:
            nonlocal changed
            reg = cm.group(2)
            stmt = _const_one_for_reg("", reg)
            if not stmt:
                return cm.group(0)
            changed = True
            prefix = cm.group(1).rsplit("move-result", 1)[0]
            return f"{prefix}{stmt}"

        new_body = _RE_GET_BOOL_MOVE.sub(_repl_call, body)
        if changed:
            stats["u"] = stats.get("u", 0) + 1
            return new_body
        return body

    return _RE_METHOD_U.sub(_repl_method, text)


def _patch_iap_bind_class(text: str, stats: dict[str, int]) -> str:
    def _repl_b(m: re.Match[str]) -> str:
        body = m.group(1)
        new_body, n = re.subn(
            r'(const-string(?:/jumbo)?\s+[vp]\d+,\s*)""',
            r'\1"Team X Aryan - Owner: Mr. Aryan Sheikh Nayem"',
            body,
        )
        if n:
            stats["b"] = stats.get("b", 0) + n
            return new_body
        return body

    def _repl_e(m: re.Match[str]) -> str:
        body = m.group(1)
        lines = body.splitlines(keepends=True)
        changed = 0
        for idx, ln in enumerate(lines):
            m_const = re.match(r"^([ \t]*)const(?:/4|/16)?\s+([pv]\d+),\s*(?:0x0|0)\b([^\r\n]*?)(\r?\n?)$", ln)
            if not m_const:
                continue
            indent, reg, _rest, nl = m_const.groups()
            window = "".join(lines[idx:min(len(lines), idx + 5)])
            if re.search(rf"\breturn\s+{re.escape(reg)}\b", window):
                stmt = _const_one_for_reg(indent, reg)
                if stmt:
                    lines[idx] = f"{stmt}{nl}"
                    changed += 1
        if changed:
            stats["e"] = stats.get("e", 0) + changed
            return "".join(lines)
        return body

    text = _RE_IAP_B.sub(_repl_b, text)
    text = _RE_IAP_E.sub(_repl_e, text)
    return text


def _patch_smali_file(smali_file: Path, stats: dict[str, int]) -> int:
    raw = smali_file.read_text(encoding="utf-8", errors="ignore")
    normalized = raw.replace("\r\n", "\n")
    text = "\n".join(_sanitize_smali_line(ln) for ln in normalized.splitlines())
    if normalized.endswith("\n"):
        text += "\n"
    orig = text
    hits = 0

    if "SubscribeProOfHw" in text or "UnlockPreferences" in text:
        before = text
        text = _patch_method_u(text, stats)
        if text != before:
            hits += 1

    if "com/shantanu/iap/bind/" in text or "IAPBindPreferences" in text:
        before = text
        text = _patch_iap_bind_class(text, stats)
        if text != before:
            hits += 1

    if "com.android.vending" in text:
        text, n = _RE_VENDING_CONST.subn(r'\1""', text)
        if n:
            stats["vending"] = stats.get("vending", 0) + n
            hits += n

    if "isVip=" in text:
        def _vip_repl(m: re.Match[str]) -> str:
            indent, matched, reg = m.group(1), m.group(2), m.group(3)
            const_ln = _const_zero_for_reg(indent, reg)
            if not const_ln:
                return matched
            return f"{const_ln}\n\n{indent}{matched}"

        text, n = _RE_IS_VIP_IPUT.subn(_vip_repl, text)
        if n == 0:
            text, n = _RE_IS_VIP_FALLBACK.subn(_vip_repl, text)
        if n:
            stats["vip"] = stats.get("vip", 0) + n
            hits += n

    if "vipType:I" in text:
        def _viptype_repl(m: re.Match[str]) -> str:
            indent, matched, reg = m.group(1), m.group(2), m.group(3)
            const_ln = _const_zero_for_reg(indent, reg)
            if not const_ln:
                return matched
            return f"{const_ln}\n\n{indent}{matched}"

        text, n = _RE_VIP_TYPE_IPUT.subn(_viptype_repl, text)
        if n:
            stats["viptype"] = stats.get("viptype", 0) + n
            hits += n

    if "INTEGRITY_SERVICE" in text:
        text, n = _RE_INTEGRITY_BIND.subn("", text)
        if n:
            stats["pi"] = stats.get("pi", 0) + n
            hits += n

    if text != orig:
        smali_file.write_text(text, encoding="utf-8")
        stats["files"] = stats.get("files", 0) + 1
    return hits


def _patch_smali_tree_complete(smali_dir: Path) -> tuple[int, dict[str, int]]:
    stats = {"u": 0, "b": 0, "e": 0, "vip": 0, "viptype": 0, "vending": 0, "pi": 0, "files": 0}
    total_hits = 0
    for smali_file in smali_dir.rglob("*.smali"):
        total_hits += _patch_smali_file(smali_file, stats)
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
        lp = _resolve_log_path()
        lp.parent.mkdir(parents=True, exist_ok=True)
        rc = getattr(proc, "returncode", None)
        out = getattr(proc, "stdout", "") or ""
        err = getattr(proc, "stderr", "") or ""
        with lp.open("a", encoding="utf-8") as fh:
            fh.write(f"=== {name} [{stage}] rc={rc} ===\nSTDERR:\n{err}\nSTDOUT:\n{out}\n")
    except Exception:
        pass


def _process_single_dex(
    name: str,
    dex_bytes: bytes,
    baksmali_jar: Path,
    smali_jar: Path,
    tmp: Path,
) -> tuple[str, Path | None, int, dict[str, int], str | None]:
    dp = tmp / name
    dp.write_bytes(dex_bytes)
    sd = tmp / f"s_{dp.stem}"
    dis = _disassemble_dex(baksmali_jar, dp, sd)
    if dis is None or dis.returncode != 0:
        _txa_dump_smali_err(name, "baksmali", dis)
        shutil.rmtree(sd, ignore_errors=True)
        return name, None, 0, {}, name

    hits, st = _patch_smali_tree_complete(sd)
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
            "message": INSHOT_APK_ONLY_MESSAGE,
        }

    if src.suffix.lower() != ".apk" or not src.is_file():
        return {
            "ok": False,
            "error": "invalid_apk_path",
            "package_name": PACKAGE_NAME,
            "message": f"Valid .apk file not found: {src}",
        }

    _anim(cb, 5, "PREP")
    baksmali_jar = _find_jar(("baksmali",))
    smali_jar = TOOLS_DIR / "smali.jar"
    if not smali_jar.is_file():
        smali_jar = _find_jar(("smali",))

    tmp = Path(tempfile.mkdtemp(prefix="txa_inshot_fast_"))
    patched_dex: dict[str, Path] = {}
    total_hits = 0
    stats_total = {"u": 0, "b": 0, "e": 0, "vip": 0, "viptype": 0, "vending": 0, "pi": 0, "files": 0}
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
                _anim(cb, pct, f"DEX {completed}/{total_dex} · hits {total_hits}")

        _anim(cb, 88, "PACK")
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

        _anim(cb, 95, "ALIGN")
        opt_ok, opt_mode = _optimize_apk(stage_apk, out_apk, tmp)
        sha256 = hashlib.sha256(out_apk.read_bytes()).hexdigest()
        _anim(cb, 100, f"DONE · {total_hits} hits", done=True)

        return {
            "ok": True,
            "package_name": PACKAGE_NAME,
            "output_apk": str(out_apk),
            "size": out_apk.stat().st_size,
            "sha256": sha256,
            "mode": "apk-smali-only-fast-strict",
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
