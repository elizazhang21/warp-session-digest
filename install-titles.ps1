# Install a Windows Scheduled Task that keeps Warp session titles = one-line summaries (runs titles.py every 30s),
# swap Warp's official Claude Code plugin for the fork in claude-plugin/, and install agy-plugin/ for agy.
# Optional: $env:DIGEST_LANG="Japanese"; $env:DIGEST_LLM_CMD="claude-x -p"; .\install-titles.ps1
# Uninstall: .\uninstall-titles.ps1
$ErrorActionPreference = "Stop"

$Repo = $PSScriptRoot
$TaskName = "WarpSessionDigestTitles"
$Lang = if ($env:DIGEST_LANG) { $env:DIGEST_LANG } else { "English" }
$LlmCmd = if ($env:DIGEST_LLM_CMD) { $env:DIGEST_LLM_CMD.Trim() } else { "" }
$TitleMode = if ($env:DIGEST_TITLE_MODE) { $env:DIGEST_TITLE_MODE.Trim().ToLowerInvariant() } else { "" }
if ($TitleMode -and $TitleMode -notin @("auto", "warp", "osc", "ghostty")) {
    throw "Invalid DIGEST_TITLE_MODE '$($env:DIGEST_TITLE_MODE)' (expected: auto, warp, osc, or ghostty)."
}
$CacheDir = Join-Path $env:USERPROFILE ".cache\warp-session-digest"
$LogPath = Join-Path $CacheDir "titles.log"
$PidFile = Join-Path $CacheDir "titles.pid"
$TitlesPy = Join-Path $Repo "titles.py"

New-Item -ItemType Directory -Force -Path $CacheDir | Out-Null

# Resolve pythonw.exe (windowless) with fallback to python.exe
$PyExe = & python3 -c "import os, sys; p = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe'); print(p if os.path.exists(p) else sys.executable)"
if (-not $PyExe -or -not (Test-Path $PyExe)) {
    throw "Python 3.9+ not found in PATH."
}

# Stop any previously running titles.py daemon
if (Test-Path $PidFile) {
    $OldPid = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
    if ($OldPid -match '^\d+$') {
        Stop-Process -Id ([int]$OldPid) -Force -ErrorAction SilentlyContinue
    }
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
}
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue

$Args = "`"$TitlesPy`" --loop 30 --lang `"$Lang`" --log `"$LogPath`""
if ($LlmCmd) {
    $LlmB64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($LlmCmd))
    $Args += " --llm-cmd-b64 $LlmB64"
}
if ($TitleMode) {
    $Args += " --mode $TitleMode"
}
$Action = New-ScheduledTaskAction -Execute $PyExe -Argument $Args -WorkingDirectory $Repo
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
    -Description "Updates Warp terminal session list titles with AI session summaries (warp-session-digest)" -Force | Out-Null

Start-ScheduledTask -TaskName $TaskName

$ClaudeCmd = Get-Command claude -ErrorAction SilentlyContinue
if ($ClaudeCmd) {
    try { & claude plugin marketplace add $Repo 2>&1 | Out-Null } catch {}
    try { & claude plugin marketplace update warp-session-digest 2>&1 | Out-Null } catch {}
    & claude plugin install warp-digest@warp-session-digest
    try { & claude plugin disable warp@claude-code-warp 2>&1 | Out-Null } catch {}
    Write-Host "Claude Code plugin: warp-digest enabled, warp@claude-code-warp disabled (applies to new sessions; /reload-plugins in open ones)"
}

$AgyCmd = Get-Command agy -ErrorAction SilentlyContinue
if ($AgyCmd) {
    try {
        $AgyOut = & agy plugin install (Join-Path $Repo "agy-plugin") 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-Host "agy plugin: warp-digest installed (real-time busy/idle titles)"
        } else {
            $AgyErr = ($AgyOut | Out-String).Trim()
            Write-Warning ("agy plugin install failed (exit code $LASTEXITCODE)" + $(if ($AgyErr) { ": $AgyErr" } else { "" }))
        }
    } catch {
        Write-Warning "agy plugin install failed: $_"
    }
}

Write-Host "installed Scheduled Task '$TaskName' (log: $LogPath)"
