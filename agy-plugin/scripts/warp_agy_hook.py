#!/usr/bin/env python3
"""Cross-platform Antigravity CLI hook for real-time Warp session titles and notifications.

Runs on PreInvocation and Stop (see hooks.json):
  PreInvocation -> records status="busy", immediately sets terminal title (OSC 0) to `● <summary or prompt>`.
  Stop          -> when fullyIdle is true, records status="idle", sets terminal title to `○ <summary or prompt>`,
                   and emits a standard OSC 777 Warp completion notification (without masquerading as Claude Code).
"""
import ctypes
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time

IS_WIN = sys.platform == "win32"
HOME = os.path.expanduser("~")
STATE_FILE = os.environ.get("WARP_DIGEST_STATE") or os.path.join(
    HOME, ".cache", "warp-session-digest", "titles.json"
)
STATUS_DIR = os.environ.get("WARP_DIGEST_AGY_STATUS_DIR") or os.path.join(
    os.path.dirname(STATE_FILE), "agy-status"
)
AGY_PRESENCE = os.path.join(HOME, ".gemini", "antigravity-cli", "presence")
TITLE_MAX = 48
NOTIFY_MAX = 120
NO_TTY = ("??", "?", "-", "")
AGY_BIN = r"(?:agy|antigravity)"
AGY_EXE_RE = re.compile(rf"^(?:\S*[/\\])?{AGY_BIN}(?:\.exe)?(?:\s|$)", re.I)
AGY_HEADLESS_RE = re.compile(
    rf"(?:^(?:\S*[/\\])?{AGY_BIN}(?:\.exe)?(?:\s+-\S+(?:\s+(?!acp(?:\s|$))[^-\s]\S*)?)*\s+acp(?:\s|$)|\s(?:-p|--print|--prompt)(?:=|\s|$))",
    re.I,
)


def parse_ts(s):
    if not s:
        return 0.0
    s = s.replace("Z", "+00:00")
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
    try:
        return dt.datetime.fromisoformat(s).astimezone().timestamp()
    except ValueError:
        return 0.0


def strip_tags(s):
    for tag in ("system-reminder", "ADDITIONAL_METADATA", "USER_SETTINGS_CHANGE", "LEARN", "PLAN", "SUBAGENT"):
        s = re.sub(rf"<{tag}>.*?</{tag}>", "", s or "", flags=re.S)
    return re.sub(r"</?USER_REQUEST>", "", s or "").strip()


def clean_osc(text, limit=TITLE_MAX):
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", text or "")
    text = re.sub(r"\s+", " ", text).replace(";", ",").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def cached_summary(conversation_id, newer_than=0.0):
    if not conversation_id or not os.path.isfile(STATE_FILE):
        return ""
    try:
        with open(STATE_FILE, encoding="utf-8", errors="replace") as fh:
            state = json.load(fh)
        if isinstance(state, dict):
            entry = state.get(f"agy:{conversation_id}")
            if isinstance(entry, dict):
                at = float(entry.get("at") or 0)
                if newer_than and at <= newer_than:
                    return ""
                return (entry.get("title") or "").strip()
    except (OSError, ValueError, TypeError):
        pass
    return ""


def inspect_transcript(transcript_path, tail_bytes=256 * 1024, head_bytes=64 * 1024):
    """Return (is_human_conv, last_prompt_ts, last_prompt_text).

    Subagent transcripts have no USER_INPUT with source == USER_EXPLICIT.
    """
    if not transcript_path or not os.path.isfile(transcript_path):
        return True, time.time(), ""
    try:
        size = os.path.getsize(transcript_path)
        if size == 0:
            return True, time.time(), ""
        with open(transcript_path, "rb") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
                tail_lines = fh.read().decode("utf-8", "replace").splitlines()[1:]
            else:
                tail_lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return True, 0.0, ""

    found_human, human_ts = False, 0.0
    for line in reversed(tail_lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("type") == "USER_INPUT" and entry.get("source") == "USER_EXPLICIT":
            ts = parse_ts(entry.get("created_at"))
            if not found_human:
                found_human, human_ts = True, ts
            txt = strip_tags(entry.get("content") or "")
            if txt:
                return True, ts, txt
    if found_human:
        return True, human_ts, ""

    if size > tail_bytes:
        try:
            with open(transcript_path, "rb") as fh:
                head_lines = fh.read(head_bytes).decode("utf-8", "replace").splitlines()
        except OSError:
            return True, 0.0, ""
        for line in head_lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and entry.get("type") == "USER_INPUT" and entry.get("source") == "USER_EXPLICIT":
                return True, 0.0, ""

    return False, 0.0, ""


def project_name(data):
    cwd = data.get("cwd") or ""
    if not cwd:
        ws = data.get("workspacePaths")
        if isinstance(ws, list) and ws:
            cwd = str(ws[0] or "")
    return os.path.basename(os.path.normpath(cwd)) if cwd else ""


def resolve_text(data, conversation_id, last_prompt_ts=0.0, fallback_prompt=""):
    summary = cached_summary(conversation_id, newer_than=last_prompt_ts)
    if summary:
        return summary
    prompt = strip_tags(data.get("lastUserInput") or "") or fallback_prompt
    if prompt:
        return prompt
    return project_name(data) or "agy"


def _win_proc_snapshot():
    import ctypes.wintypes as w

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", w.DWORD),
            ("cntUsage", w.DWORD),
            ("th32ProcessID", w.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", w.DWORD),
            ("cntThreads", w.DWORD),
            ("th32ParentProcessID", w.DWORD),
            ("pcPriClassBase", w.LONG),
            ("dwFlags", w.DWORD),
            ("szExeFile", w.WCHAR * 260),
        ]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap == w.HANDLE(-1).value:
        return {}
    rows = {}
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if k32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                rows[int(pe.th32ProcessID)] = (int(pe.th32ParentProcessID), pe.szExeFile)
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)
    return rows


def _win_write_console_inproc(pid, seq):
    import ctypes.wintypes as w

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.FreeConsole()
    if not k32.AttachConsole(w.DWORD(pid)):
        return False
    try:
        h = k32.CreateFileW("CONOUT$", 0xC0000000, 3, None, 3, 0, None)
        if h == w.HANDLE(-1).value:
            return False
        try:
            mode = w.DWORD()
            if k32.GetConsoleMode(h, ctypes.byref(mode)) and not (mode.value & 0x0004):
                k32.SetConsoleMode(h, mode.value | 0x0004)
            written = w.DWORD()
            ok = k32.WriteConsoleW(h, ctypes.c_wchar_p(seq), len(seq), ctypes.byref(written), None)
            return bool(ok)
        finally:
            k32.CloseHandle(h)
    finally:
        k32.FreeConsole()


def _win_has_console():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    return bool(k32.GetConsoleWindow())


def find_cli_target(conversation_id):
    """Return (agy_pid, tty_spec) for an interactive Antigravity CLI session, else None."""
    if IS_WIN:
        if not os.path.exists(os.path.join(AGY_PRESENCE, f"{conversation_id}.lock")):
            return None
        snap = _win_proc_snapshot()
        pid, seen = os.getppid(), set()
        for _ in range(12):
            if pid <= 1 or pid in seen or pid not in snap:
                break
            seen.add(pid)
            ppid, exe = snap[pid]
            if re.match(rf"^{AGY_BIN}(?:\.exe)?$", exe or "", re.I):
                return pid, f"pid:{pid}"
            pid = ppid
        return None

    pid, seen = os.getppid(), set()
    env = {**os.environ, "LC_ALL": "C"}
    for _ in range(12):
        if pid <= 1 or pid in seen:
            break
        seen.add(pid)
        out = subprocess.run(
            ["ps", "-o", "ppid=,tty=,command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            env=env,
        ).stdout.strip()
        if not out:
            break
        parts = out.split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit():
            break
        ppid, tty, cmd = int(parts[0]), parts[1], parts[2].strip()
        if AGY_EXE_RE.match(cmd):
            if AGY_HEADLESS_RE.search(cmd) or tty in NO_TTY:
                return None
            return pid, tty
        pid = ppid
    return None


def emit_tty(tty_spec, seq):
    if not seq or not tty_spec:
        return False
    if IS_WIN:
        if not tty_spec.startswith("pid:"):
            return False
        pid = int(tty_spec.split(":", 1)[1])
        if _win_has_console():
            flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
                subprocess, "CREATE_NO_WINDOW", 0x08000000
            )
            r = subprocess.run(
                [sys.executable, os.path.abspath(__file__), "--win-write-pid", str(pid)],
                input=seq,
                text=True,
                encoding="utf-8",
                capture_output=True,
                creationflags=flags,
                timeout=3,
            )
            return r.returncode == 0
        return _win_write_console_inproc(pid, seq)
    for dev in (f"/dev/{tty_spec}", "/dev/tty"):
        try:
            with open(dev, "w", encoding="utf-8", errors="ignore") as fh:
                fh.write(seq)
            return True
        except OSError:
            continue
    return False


def write_status(conversation_id, status, pid):
    os.makedirs(STATUS_DIR, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=STATUS_DIR, prefix=f".{conversation_id}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"status": status, "pid": pid, "updatedAt": time.time()}, fh)
        os.replace(tmp, os.path.join(STATUS_DIR, f"{conversation_id}.json"))
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def is_warp_terminal():
    if os.environ.get("WARP_DIGEST_NO_NOTIFY", "").strip().lower() in ("1", "true", "yes"):
        return False
    return bool(
        os.environ.get("TERM_PROGRAM") == "WarpTerminal"
        or os.environ.get("WARP_IS_LOCAL_SHELL_SESSION")
        or os.environ.get("WARP_CLIENT_VERSION")
        or os.environ.get("WARP_TERMINAL_SESSION_UUID")
    )


def handle_event(event, data):
    cid = (data.get("conversationId") or "").strip()
    transcript_path = data.get("transcriptPath") or ""
    norm_tp = transcript_path.replace("\\", "/")
    # Only act on main Antigravity CLI conversations (skip Desktop/IDE and subagent transcripts).
    if not cid or f"/antigravity-cli/brain/{cid}/" not in norm_tp:
        return
    is_human, last_prompt_ts, fallback_prompt = inspect_transcript(transcript_path)
    if not is_human:
        return

    target = find_cli_target(cid)
    if not target:
        return
    agy_pid, tty_spec = target

    if event == "PreInvocation":
        write_status(cid, "busy", agy_pid)
        text = resolve_text(data, cid, last_prompt_ts, fallback_prompt)
        emit_tty(tty_spec, f"\033]0;● {clean_osc(text, TITLE_MAX)}\007")
    elif event == "Stop":
        if data.get("fullyIdle") is False:
            return
        write_status(cid, "idle", agy_pid)
        text = resolve_text(data, cid, last_prompt_ts, fallback_prompt)
        seq = f"\033]0;○ {clean_osc(text, TITLE_MAX)}\007"
        if is_warp_terminal() and data.get("terminationReason") != "USER_CANCELED":
            proj = clean_osc(project_name(data), 32)
            notif_title = f"agy · {proj}" if proj else "agy"
            notif_body = clean_osc(text, NOTIFY_MAX)
            seq += f"\033]777;notify;{notif_title};{notif_body}\007"
        emit_tty(tty_spec, seq)


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--win-write-pid":
        seq = sys.stdin.read()
        sys.exit(0 if _win_write_console_inproc(int(sys.argv[2]), seq) else 1)

    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    raw = sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    event = data.get("hookEventName") or (sys.argv[1] if len(sys.argv) > 1 else "")
    out = {"decision": ""} if event == "Stop" else {}
    try:
        handle_event(event, data)
    except Exception:
        pass
    finally:
        print(json.dumps(out))


if __name__ == "__main__":
    main()
