@echo off
rem ============================================================
rem  Launch new Codex (0.173) with the local responses-to-chat proxy
rem  Usage:  start_codex_new.cmd
rem          start_codex_new.cmd exec "your task"
rem ============================================================
setlocal

set "CODEX_HOME=%USERPROFILE%\.codex-new"
set "CODEX_EXE=C:\Users\ZQJ\AppData\Local\Programs\codex-new\codex.cmd"
set "PATH=%SystemRoot%\System32;C:\Users\ZQJ\AppData\Local\Programs\codex-new;C:\Users\ZQJ\AppData\Local\Programs\nodejs;%PATH%"
set "PY=C:\Users\ZQJ\AppData\Local\Programs\Python\Python313\python.exe"
set "PWSH=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"

rem ---- make sure the proxy is up ----
"%PWSH%" -NoProfile -Command "try { Invoke-WebRequest http://127.0.0.1:8787/v1/health -UseBasicParsing -TimeoutSec 2 | Out-Null; exit 0 } catch { exit 1 }"
if errorlevel 1 (
    echo [starting proxy in background...]
    start "codex-proxy" /min "%PY%" "%~dp0proxy.py"
    "%PWSH%" -NoProfile -Command "Start-Sleep -Seconds 3"
)

rem ---- hand over to codex (absolute path, no PATH lookup) ----
call "%CODEX_EXE%" %*
