# warp-session-digest

Make Warp's session list — or Ghostty / OSC-0 terminal tabs — say what each AI coding session (Claude Code, agy / Antigravity CLI) is actually doing, instead of its last prompt. Also includes an on-demand report across all sessions.

## Install

### macOS

```sh
git clone https://github.com/elizazhang21/warp-session-digest
cd warp-session-digest
./install-titles.sh   # session-list labels (launchd agent + Claude Code / agy plugins)
./install.sh          # optional: on-demand report as a Warp workflow
```

### Windows (PowerShell)

```powershell
git clone https://github.com/elizazhang21/warp-session-digest
cd warp-session-digest
.\install-titles.ps1  # session-list labels (Scheduled Task + Claude Code / agy plugins)
.\install.ps1         # optional: on-demand report as a Warp workflow
```

Requires macOS or Windows, Python 3.9+, and the CLI of each tool you use: Claude Code sessions are summarized with `claude -p`, agy sessions with `agy acp` (if only one CLI is installed, it summarizes both). On macOS, `ps` and `lsof` are used for live session discovery; on Windows, Win32 Toolhelp, Restart Manager, and ConPTY `AttachConsole` are used natively (no extra tools required).

Summaries are in English by default. For another language, run `DIGEST_LANG=Japanese ./install-titles.sh` and `DIGEST_LANG=Japanese ./install.sh` (or `$env:DIGEST_LANG="Japanese"` before `.\install-titles.ps1` / `.\install.ps1` on Windows), or pass `--lang Japanese` per run. Then remove `~/.cache/warp-session-digest/titles.json` so existing labels are regenerated.

To use a custom summarizer CLI (any command that reads a prompt on stdin and prints the reply on stdout — e.g. a wrapper like `claude-x -p`), set `DIGEST_LLM_CMD` (optional `{model}` placeholder is filled with `--model`; use an absolute path if the binary isn't in `~/.local/bin`, `~/homebrew/bin`, `/opt/homebrew/bin`, or `/usr/local/bin`):

```sh
DIGEST_LLM_CMD="claude-x -p" ./install-titles.sh   # baked into the launchd agent (or $env:DIGEST_LLM_CMD on Windows)
DIGEST_LLM_CMD="claude-x -p" ./install.sh          # baked into the Warp workflow
python3 digest.py --llm-cmd "claude-x -p"          # or pass per run
```

## Session-list labels

`install-titles.sh` installs a launchd agent that runs `titles.py` every 30s. Each run finds live sessions, re-summarizes the ones that changed (one batched call per tool: `claude -p --model haiku` for Claude Code, `agy acp` auto-picking the lightest available model for agy; change with `--model` / `--agy-model`) and caches the labels in `~/.cache/warp-session-digest/titles.json`.

How the label reaches the terminal depends on the tool and terminal:

| Session | Terminal shows | How it's set |
|---|---|---|
| agy (Warp or Ghostty) | the terminal / tab title | `agy-plugin/` (`PreInvocation` / `Stop` hooks) flips OSC 0 between `● label` (busy) and `○ label` (idle) immediately; `titles.py` refreshes the summary every 30s (falling back to transcript mtime if the plugin isn't installed) |
| Claude Code in Ghostty (or non-Warp OSC-0 terminals) | the tab / window title | `titles.py` auto-detects non-Warp terminals and writes OSC 0 (`● label` / `○ label`); the plugin updates the title immediately on prompt/stop |
| Claude Code in Warp, busy | the `query` of its latest `warp://cli-agent` event | `titles.py` sends a `prompt_submit` event with the label (no notification, status stays "working") |
| Claude Code in Warp, idle | same | the forked Warp plugin's Stop hook puts the label in the completion notification, if the label is newer than the last prompt |

### Ghostty tips

- **Keep Claude Code from overwriting tab titles**: add `export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1` to your shell config (`~/.zshrc` / `~/.bashrc`).
- **Override terminal detection**: `titles.py` auto-detects Warp vs Ghostty / OSC-0 terminals via the process tree (`--mode auto`). Pass `--mode osc` (or set `DIGEST_TITLE_MODE=osc` before `./install-titles.sh`) to force OSC 0 titles everywhere (useful for tmux or remote SSH sessions). For non-Ghostty OSC-0 terminals (iTerm2, WezTerm, tmux), also add `export DIGEST_TITLE_MODE=osc` to your shell config so the Claude Code plugin hooks emit OSC 0 titles immediately.

The plugin in `claude-plugin/` is a fork of [warpdotdev/claude-code-warp](https://github.com/warpdotdev/claude-code-warp) 2.4.0 (MIT); only `scripts/on-stop.sh` is changed. The installer replaces the official `warp@claude-code-warp` plugin with `warp-digest@warp-session-digest` (already-open Claude Code sessions need `/reload-plugins`) and, when `agy` is installed, installs `agy-plugin/` as `warp-digest` via `agy plugin install` (uses standard `OSC 0` rather than `warp://cli-agent`, so agy sessions keep their native appearance instead of showing a Claude icon).

In Warp's Claude Code list (and on a brand-new agy session's first turn), a new prompt shows as-is first and the label replaces it once a fresh summary is ready (usually within a minute); follow-up agy turns keep the cached summary while flipping `●`/`○` until refreshed.

Uninstall (macOS):

```sh
launchctl bootout gui/$(id -u)/com.user.warp-session-titles
rm ~/Library/LaunchAgents/com.user.warp-session-titles.plist
claude plugin uninstall warp-digest@warp-session-digest
claude plugin enable warp@claude-code-warp
agy plugin uninstall warp-digest
```

Uninstall (Windows):

```powershell
.\uninstall-titles.ps1
```

## On-demand report

After `./install.sh`, open Warp's Command Search (`Ctrl+R`) and search for "Summarize AI sessions" (also in the Command Palette, `Cmd+P`; restart Warp if it doesn't show up). Or run it directly:

```sh
python3 digest.py                  # sessions attached to a terminal right now (default scope: live)
python3 digest.py --scope today    # everything active since 06:00
python3 digest.py --scope 8h       # last 8 hours
python3 digest.py --raw            # print the extracted digest only, no LLM call
python3 digest.py --tool agy       # only agy (or: claude, all)
python3 digest.py --backend agy    # who writes the report: auto (default; DIGEST_LLM_CMD if set, else agy if every session is agy, else claude), claude, agy
python3 digest.py --llm-cmd "claude-x -p"  # custom summarizer command (stdin -> stdout; overrides DIGEST_LLM_CMD)
python3 digest.py --model haiku    # model when claude writes the report (default sonnet); --agy-model for agy (default: agy's configured model)
DIGEST_EXTRA_CMDS="mycli deploy" python3 digest.py   # extra commands to surface (regex); ./install.sh bakes it into the workflow
```

The report covers, per session: goal, progress, status, plus a final "Needs me" list.

## How it works

Reads local session files only:

| Tool | Live session mapping | Transcript |
|---|---|---|
| Claude Code | `~/.claude/sessions/<pid>.json` (pid → sessionId, status) | `~/.claude/projects/*/<sessionId>.jsonl` |
| agy | `lsof` on the agy process → open `brain/<conversationId>` dirs | `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl` |

For each session it extracts user prompts, edited files, notable commands (git / PR / deploy) and the last replies, then asks `claude -p`, `agy acp`, or your `DIGEST_LLM_CMD` for a summary. `claude -p` runs in light-load mode (minimal system prompt, no session persistence, no tools/MCP/plugins/skills, isolated cwd). `agy acp` runs with a minimal no-tools `summarizer` agent in an isolated `--gemini-dir` / `--app-data-dir` under `~/.cache/warp-session-digest/agy` that is deleted after the call, so summarizer turns never touch `~/.gemini/antigravity-cli` or show up in agy's conversation history.

Skipped: the session that launched the script, headless SDK sessions, subagents, sessions with a single short prompt and no edits or commands (health-check probes), and, in `today` / `Nh` scope, Claude Code sessions whose cwd is under `/private/tmp` or `/private/var` (scratch worktrees).
