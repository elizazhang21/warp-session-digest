#!/usr/bin/env python3
"""Make Warp's session list or Ghostty/OSC-0 terminal tabs show a one-line summary of each live Claude Code / agy session.

Run periodically (launchd, see install-titles.sh). Each run finds live sessions, re-summarizes the ones that
changed (one batched call per tool: `claude -p` for Claude Code, `agy acp` for agy), and pushes the summary:
  agy          -> terminal title (OSC 0); works in Warp, Ghostty, and other OSC-0 terminals. When agy-plugin/ is
                  installed, PreInvocation/Stop hooks flip ●/○ in real time.
  Claude Code  -> in Warp: `warp://cli-agent` `prompt_submit` while busy, plus the forked plugin's Stop hook when idle.
                  in Ghostty / non-Warp terminals (or `--mode osc`): standard OSC 0 title (`●/○ label`).
"""
import argparse
import ctypes
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import digest  # noqa: E402

IS_WIN = sys.platform == "win32"
STATE = os.environ.get("WARP_DIGEST_STATE") or os.path.join(os.path.expanduser("~"), ".cache", "warp-session-digest", "titles.json")
AGY_STATUS_DIR = os.environ.get("WARP_DIGEST_AGY_STATUS_DIR") or os.path.join(os.path.dirname(STATE), "agy-status")
PIDFILE = os.path.join(os.path.dirname(STATE), "titles.pid")
REFRESH_S = 180          # min seconds between re-summaries of one session (a new prompt bypasses this)
BUSY_WINDOW_S = 60       # fallback when agy-plugin is not installed: busy = transcript written within this window
SETTLE_S = 5             # don't relabel a Claude session whose busy/idle status flipped this recently
TITLE_MAX = 48
LLM_TIMEOUT_S = 120
TITLE_MODE = os.environ.get("DIGEST_TITLE_MODE", "auto")  # auto | warp | osc (alias: ghostty)
WARP_PROC_RE = re.compile(
    r"^(?:(?:/[^/\s]+)+/warp(?:\s*preview|\s*dev|preview|dev)?\.app/contents/macos/\S+"
    r"|(?:\S*[/\\])?warp(?:-terminal)?(?:\.exe)?)(?:\s|$)",
    re.I,
)

PROMPT = """Write a label for each AI coding session below: **what** code, feature, or change it is working on, plus its current state.
Rules: in {lang}, at most 6 words / 40 characters, "<substantive work> · <state>", e.g. "OAuth refresh fix · testing",
"Grafana lag note · waiting on scan".
Name the actual code change, feature, or bug — never make generic follow-ups ("yes", "ship to GitHub", "commit",
"push", "retry", "fix it") the topic. If the latest prompt is a follow-up or git/ship command, take the underlying work
from earlier prompts and edited files as the topic and put the current step in the state. No repo name, no trailing punctuation.
Output only a JSON object {{"<key>": "<label>", ...}} using the key at the top of each section.

{body}
"""


def load_state():
    try:
        with open(STATE, encoding="utf-8", errors="replace") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STATE), prefix=".titles.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def live_sessions():
    """[{key, path, tty, d, target}] for every live session on a terminal, one per tty."""
    procs = digest.ps_table()
    since = digest.now() - dt.timedelta(hours=24)
    out = []
    for t in digest.cc_targets(since, True, procs):
        out.append({"key": "cc:" + t["session_id"], "path": t["path"], "tty": t["tty"], "d": digest.cc_digest(t, since), "t": t})
    for t in digest.agy_targets(since, True, procs):
        out.append({"key": "agy:" + t["id"], "path": digest.AGY_TRANSCRIPT.format(t["id"]), "tty": t["tty"], "d": digest.agy_digest(t, since), "t": t})
    # an agy process can hold several conversations; keep the most recently active one per tty
    by_tty, epoch = {}, digest.now() - dt.timedelta(days=365)
    for s in out:
        if s["d"]["prompts"] and not digest.is_summarizer(s["d"]) and (s["tty"] not in by_tty or (s["d"]["last"] or epoch) > (by_tty[s["tty"]]["d"]["last"] or epoch)):
            by_tty[s["tty"]] = s
    return list(by_tty.values())


def last_prompt_epoch(d):
    ts = d["prompts"][-1][0] if d["prompts"] else None
    return ts.timestamp() if ts else 0


def summarize(items, backend, model, llm_cmd=None):
    """items: [(key, digest)] -> {key: title}. One batched call; {} on failure."""
    body = "\n\n".join(f"key: {k}\n" + digest.render(d, max_prompts=6) for k, d in items)
    ok, out = digest.llm(PROMPT.format(body=body, lang=digest.SUMMARY_LANG), backend, model, LLM_TIMEOUT_S, llm_cmd=llm_cmd)
    m = re.search(r"\{.*\}", out, re.S) if ok else None
    if not m:
        print(f"{time.ctime()} {out[:300] if not ok else backend + ' returned no JSON: ' + out[:300]}", file=sys.stderr)
        return {}
    try:
        res = json.loads(m.group(0))
    except ValueError:
        return {}
    return {k: v for k, v in res.items() if isinstance(v, str) and v.strip()} if isinstance(res, dict) else {}


def clean(title):
    title = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", title).replace(";", ",").strip()
    return title if len(title) <= TITLE_MAX else title[: TITLE_MAX - 1] + "…"


def _win_write_console_inproc(pid, seq):
    """Attach to target process console on Windows and write an OSC sequence to CONOUT$."""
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
    if k32.GetConsoleWindow():
        return True
    try:
        return bool((sys.stdout and sys.stdout.isatty()) or (sys.stderr and sys.stderr.isatty()))
    except Exception:
        return False


def write_tty(tty, seq):
    if IS_WIN:
        if not tty.startswith("pid:"):
            return False
        pid = int(tty.split(":", 1)[1])
        if _win_has_console():
            # Avoid detaching the user's interactive terminal when run manually.
            flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            r = subprocess.run([sys.executable, os.path.abspath(__file__), "--win-write-pid", str(pid)],
                               input=seq, text=True, encoding="utf-8", capture_output=True, creationflags=flags)
            return r.returncode == 0
        ok = _win_write_console_inproc(pid, seq)
        if not ok:
            print(f"{time.ctime()} write console {tty} failed", file=sys.stderr)
        return ok
    try:
        with open(f"/dev/{tty}", "w") as f:
            f.write(seq)
        return True
    except OSError as e:
        print(f"{time.ctime()} write /dev/{tty} failed: {e}", file=sys.stderr)
        return False


def normalize_mode(mode):
    m = (mode or "auto").strip().lower()
    if m == "ghostty":
        return "osc"
    return m if m in ("auto", "warp", "osc") else "auto"


def proc_tree():
    """pid -> (ppid, command) for detecting which terminal hosts each session."""
    if IS_WIN:
        return digest._win_proc_snapshot()
    out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="], capture_output=True, text=True).stdout
    tree = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            tree[int(parts[0])] = (int(parts[1]), parts[2])
        except ValueError:
            continue
    return tree


def is_warp_session(pid, tree):
    """True if an ancestor of pid is a Warp terminal process."""
    if pid not in tree:
        return False
    seen, cur = {pid}, tree[pid][0]
    while cur in tree and cur > 1 and cur not in seen:
        seen.add(cur)
        ppid, cmd = tree[cur]
        if WARP_PROC_RE.match((cmd or "").strip()):
            return True
        cur = ppid
    return False


def warp_prompt_submit(tty, session_id, cwd, query):
    """Same payload Warp's Claude Code plugin sends on UserPromptSubmit (protocol v1)."""
    body = json.dumps({"v": 1, "agent": "claude", "event": "prompt_submit", "session_id": session_id, "cwd": cwd or "",
                       "project": os.path.basename(cwd or ""), "query": query}, ensure_ascii=False)
    return write_tty(tty, f"\033]777;notify;warp://cli-agent;{body}\007")


def cc_tail(path, nbytes=512 * 1024):
    """(epoch of the latest real user prompt, whether the latest assistant turn ended) from the transcript tail."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - nbytes))
            lines = f.read().decode("utf-8", "replace").splitlines()[1:]
    except OSError:
        return 0.0, False
    prompt_ts, ended, local = 0.0, False, False
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        prompt, local = digest.cc_prompt(e, local)
        if prompt:
            ts = digest.parse_ts((e.get("attachment") or {}).get("timestamp") or e.get("timestamp"))
            prompt_ts, ended = (ts.timestamp() if ts else prompt_ts), False
        elif e.get("type") == "assistant" and not e.get("isSidechain"):
            ended = (e.get("message") or {}).get("stop_reason") == "end_turn"
    return prompt_ts, ended


def cc_status_now(pid):
    """(status, seconds since it last changed) re-read right before sending, to avoid relabelling a session that just stopped."""
    try:
        with open(os.path.join(digest.CC_SESSIONS, f"{pid}.json"), encoding="utf-8", errors="replace") as f:
            m = json.load(f)
        return m.get("status"), time.time() - (m.get("statusUpdatedAt") or 0) / 1000
    except (OSError, ValueError):
        return None, 0


def agy_busy(s, now=None):
    """Prefer real-time status from agy-plugin hooks; fall back to transcript mtime when absent or superseded."""
    now = time.time() if now is None else now
    mtime = os.path.getmtime(s["path"]) if os.path.exists(s["path"]) else 0.0
    st_path = os.path.join(AGY_STATUS_DIR, f"{s['t']['id']}.json")
    try:
        with open(st_path, encoding="utf-8", errors="replace") as f:
            st = json.load(f)
        if isinstance(st, dict):
            status = st.get("status")
            updated_at = float(st.get("updatedAt") or 0)
            pid = st.get("pid")
            same_pid = not pid or not s["t"].get("pid") or pid == s["t"]["pid"]
            if same_pid and status == "busy" and now - max(updated_at, mtime) < 600:
                return True
            if status == "idle" and mtime <= updated_at + 5 and last_prompt_epoch(s["d"]) <= updated_at + 2:
                return False
    except (OSError, ValueError, TypeError):
        pass
    return (now - mtime < BUSY_WINDOW_S) if mtime else False


def _prune_agy_status(live_agy_ids, now):
    if not os.path.isdir(AGY_STATUS_DIR):
        return
    try:
        names = os.listdir(AGY_STATUS_DIR)
    except OSError:
        return
    for name in names:
        if not name.endswith(".json") or name[:-5] in live_agy_ids:
            continue
        p = os.path.join(AGY_STATUS_DIR, name)
        try:
            if now - os.path.getmtime(p) >= 86400:
                os.remove(p)
        except OSError:
            pass


def run_once(model, agy_model, dry_run, llm_cmd="", mode="auto"):
    mode = normalize_mode(mode)
    state, now = load_state(), time.time()
    sessions = live_sessions()

    stale = []
    for s in sessions:
        st = state.get(s["key"], {})
        size = os.path.getsize(s["path"]) if os.path.exists(s["path"]) else 0
        new_prompt = last_prompt_epoch(s["d"]) > st.get("at", 0)
        grew = size != st.get("size") and now - st.get("at", 0) >= REFRESH_S
        if not st.get("title") or new_prompt or grew:
            stale.append((s, size))
    if stale:
        titles = {}
        custom_cmd = llm_cmd.strip() or digest.LLM_CMD
        if custom_cmd:
            titles.update(summarize([(s["key"], s["d"]) for s, _ in stale], "custom", model, llm_cmd=custom_cmd))
        else:
            for tool in ("cc", "agy"):  # each tool's sessions are summarized by that tool's own CLI
                items = [(s["key"], s["d"]) for s, _ in stale if s["key"].split(":")[0] == tool]
                if items:
                    backend = digest.pick_backend("claude" if tool == "cc" else "agy")
                    titles.update(summarize(items, backend, model if backend == "claude" else agy_model))
        for s, size in stale:
            if s["key"] in titles:
                # stamp with the snapshot time, not completion time: a prompt sent during the call must make this stale
                state[s["key"]] = {**state.get(s["key"], {}), "title": clean(titles[s["key"]]), "size": size, "at": now}

    tree = proc_tree() if mode == "auto" and any(s["key"].startswith("cc:") for s in sessions) else {}

    for s in sessions:
        st = state.get(s["key"], {})
        title = st.get("title")
        if not title:
            continue
        if s["key"].startswith("agy:"):
            busy = agy_busy(s)
            label = f"{'●' if busy else '○'} {title}"
            if dry_run:
                print(f"{s['tty']}\ttitle\t{label}")
            else:
                write_tty(s["tty"], f"\033]0;{label}\007")  # rewrite every run; harmless, survives title resets
            continue
        use_warp = mode == "warp" or (mode == "auto" and is_warp_session(s["t"]["pid"], tree))
        status, since_change = cc_status_now(s["t"]["pid"])
        if not use_warp:
            if status is not None:
                busy = status == "busy"
            else:
                busy = time.time() - os.path.getmtime(s["path"]) < BUSY_WINDOW_S if os.path.exists(s["path"]) else False
            label = f"{'●' if busy else '○'} {title}"
            if dry_run:
                print(f"{s['tty']}\ttitle\t{label}")
            else:
                write_tty(s["tty"], f"\033]0;{label}\007")  # Ghostty / standard OSC-0 terminals
            continue
        # Claude Code in Warp: only while busy, only if the summary is newer than the latest prompt, only when it changed.
        prompt_ts, turn_ended = cc_tail(s["path"])
        fresh = st.get("at", 0) > max(prompt_ts, last_prompt_epoch(s["d"]))
        if status != "busy" or since_change < SETTLE_S or not fresh or turn_ended:
            if status != "busy":
                st.pop("sent", None)  # next busy period starts with the plugin's own prompt label
            continue
        if dry_run:
            print(f"{s['tty']}\tprompt_submit\t{title}")
        elif title != st.get("sent"):
            warp_prompt_submit(s["tty"], s["t"]["session_id"], s["t"].get("session_cwd"), title) and st.update(sent=title)

    live_keys = {s["key"] for s in sessions}
    state = {k: v for k, v in state.items() if k in live_keys or now - v.get("at", 0) < 86400}
    if not dry_run:
        save_state(state)
        _prune_agy_status({s["t"]["id"] for s in sessions if s["key"].startswith("agy:")}, now)


def _claim_pidfile():
    os.makedirs(os.path.dirname(PIDFILE), exist_ok=True)
    with open(PIDFILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", default="haiku", help="claude model for Claude Code sessions (and {model} placeholder in --llm-cmd)")
    ap.add_argument("--agy-model", default="auto", help="agy model for agy sessions ('auto' picks the lightest available model; see `agy models`)")
    ap.add_argument("--llm-cmd", default="", help="custom summarizer command reading prompt on stdin (overrides DIGEST_LLM_CMD), e.g. 'claude-x -p'")
    ap.add_argument("--llm-cmd-b64", default="", help=argparse.SUPPRESS)
    ap.add_argument("--dry-run", action="store_true", help="print what would be sent, don't write to ttys")
    ap.add_argument("--lang", default="", help="override DIGEST_LANG")
    ap.add_argument("--mode", default="", type=str.lower, choices=("", "auto", "warp", "osc", "ghostty"), help="Claude Code title protocol: auto (default; Warp vs OSC-0), warp, or osc/ghostty (overrides DIGEST_TITLE_MODE)")
    ap.add_argument("--loop", type=float, default=0, help="run continuously every N seconds (used by Windows Scheduled Task)")
    ap.add_argument("--log", default="", help="append stdout/stderr to this log file")
    ap.add_argument("--win-write-pid", type=int, default=0, help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.win_write_pid:
        seq = sys.stdin.read()
        sys.exit(0 if _win_write_console_inproc(args.win_write_pid, seq) else 1)

    if args.log:
        os.makedirs(os.path.dirname(args.log), exist_ok=True)
        logf = open(args.log, "a", encoding="utf-8", buffering=1)
        sys.stdout = logf
        sys.stderr = logf

    if args.lang:
        digest.SUMMARY_LANG = args.lang

    llm_cmd = digest.decode_llm_cmd(args.llm_cmd, args.llm_cmd_b64)
    mode = normalize_mode(args.mode or TITLE_MODE)
    if args.loop > 0:
        _claim_pidfile()
        while True:
            try:
                run_once(args.model, args.agy_model, args.dry_run, llm_cmd, mode=mode)
            except Exception as e:
                print(f"{time.ctime()} error: {e}", file=sys.stderr)
            time.sleep(args.loop)
    else:
        run_once(args.model, args.agy_model, args.dry_run, llm_cmd, mode=mode)


if __name__ == "__main__":
    main()
