@echo off
rem listen_writing launcher body for Windows.
rem
rem This file is loaded by start-windows.bat. It is safe for the web page to
rem replace on update: the new version is dropped as run-windows.bat.new and
rem swapped in by start-windows.bat BEFORE this file is opened.
rem
rem IMPORTANT: this file must stay pure ASCII with CRLF line endings.
rem cmd.exe reads batch files byte by byte; any non-ASCII character makes its
rem file offset drift and the file starts executing from the middle of lines.
rem The web page explains every step in Chinese, so users are not left guessing.
rem
rem No system Python is required: on first run this downloads a private portable
rem CPython into .runtime\ and installs dependencies into it.
rem
rem Downloads go through several sources (GitHub official first, then domestic
rem proxies) because github.com release downloads are often slow or unreachable
rem in mainland China. Every attempt is verified against the official SHA256,
rem so a broken or tampered mirror is rejected instead of executed.

setlocal
cd /d "%~dp0"
set "LWDIR=%~dp0"
set "APPURL=https://nikki-su.github.io/listen_writing/"
rem Keep pip cache inside the app folder: uninstall then leaves no cache in %LOCALAPPDATA%.
set "PIP_CACHE_DIR=%LWDIR%.runtime\pip-cache"

rem Silent startup: old and new launchers both work. Old start-windows.bat does not
rem forward %*, so the startup shortcut also sets LW_SILENT=1 in its command line.
set "SILENT=0"
if /I "%~1"=="--silent" set "SILENT=1"
if /I "%LW_SILENT%"=="1" set "SILENT=1"

rem --remove-shortcuts: delete the desktop / startup shortcuts and exit.
if /I "%~1"=="--remove-shortcuts" goto remove_shortcuts

rem If the backend is already running, just open the page and leave it alone.
powershell -NoProfile -Command "try { if ((Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 'http://127.0.0.1:7850/api/health').StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }"
if not errorlevel 1 goto already_running

set "PYTAG=20261026"
set "PYVER=3.12.16"
set "GHBASE=https://github.com/astral-sh/python-build-standalone/releases/download/%PYTAG%"
rem Domestic mirrors of the GitHub release: no user proxy and no third-party gh-proxy.
rem Both return exactly the official file (SHA256 verified against SHA256SUMS).
set "NJU=https://mirror.nju.edu.cn/github-release/astral-sh/python-build-standalone/%PYTAG%"
set "HW=https://mirrors.huaweicloud.com/github-release/astral-sh/python-build-standalone/%PYTAG%"
set "PKG=cpython-%PYVER%+%PYTAG%-x86_64-pc-windows-msvc-install_only.tar.gz"
set "SHA=590dfcbe3a34c07301e6332e13e2188b98655cd072b08afa45a7998dc4c22bc5"
rem Exact Content-Length of the runtime package (from the NJU mirror HEAD response).
set "PYSIZE=47113364"
set "PY=.runtime\python.exe"

:preflight
rem Warnings only, not fatal: later steps show clearer errors for low disk / 32-bit.
if "%PROCESSOR_ARCHITECTURE%"=="x86" if not defined PROCESSOR_ARCHITEW6432 echo [WARN] 32-bit Windows is not supported. Please use 64-bit Windows 10/11.
for /f "usebackq delims=" %%F in (`powershell -NoProfile -Command "[int]((Get-PSDrive %SystemDrive:~0,1%).Free/1GB)"`) do set "FREE_GB=%%F"
if not defined FREE_GB goto skip_disk
if %FREE_GB% LSS 20 echo [WARN] Only %FREE_GB% GB free. First run needs about 20 GB (runtime + all allowed models + PDF component).
:skip_disk

if exist "%PY%" goto have_runtime

echo.
echo [1/4] Preparing a private Python runtime (one time, about 50 MB)
echo        You do NOT need to install Python on this computer.
if not exist ".runtime" mkdir ".runtime"

rem Domestic mirrors first (no user proxy), then third-party proxies, official GitHub last.
rem NJU mirror verified at ~14 MB/s; HW/ghproxy may return error pages.
rem Every source is SHA256-verified, so a bad mirror falls through safely.
call :try_download "%NJU%/%PKG%"
if not errorlevel 1 goto unpack
call :try_download "%HW%/%PKG%"
if not errorlevel 1 goto unpack
call :try_download "https://ghproxy.net/%GHBASE%/%PKG%"
if not errorlevel 1 goto unpack
call :try_download "%GHBASE%/%PKG%"
if not errorlevel 1 goto unpack
goto download_failed

:unpack
echo [2/4] Unpacking runtime ...
where tar >nul 2>nul
if errorlevel 1 goto unpack_ps
tar -xzf "python-runtime.tar.gz" -C ".runtime" --strip-components=1
if errorlevel 1 goto unpack_failed
del /q "python-runtime.tar.gz"
goto have_runtime

:unpack_ps
rem No tar.exe (older Windows): extract with the PowerShell script we ship.
rem Every supported Windows has PowerShell 5.1 with .NET GZipStream, so a clean
rem machine with nothing preinstalled still completes the guided install.
if not exist "unpack-runtime.ps1" goto no_tar
echo        tar.exe missing, using the bundled PowerShell extractor ...
powershell -NoProfile -ExecutionPolicy Bypass -File "unpack-runtime.ps1" -Archive "python-runtime.tar.gz" -TargetDir ".runtime" -StripComponents 1
if errorlevel 1 goto unpack_failed
del /q "python-runtime.tar.gz"

:have_runtime
if not exist "%PY%" goto runtime_missing

rem Create desktop + startup shortcuts once. Startup uses cmd.exe with LW_SILENT=1
rem (environment variable, not an argument) so it works even with old launchers that
rem do not forward %*. Running this again upgrades shortcuts from older versions.
if exist ".runtime\shortcuts_v3" goto install_deps
if exist ".runtime\no_shortcuts" goto install_deps
echo [2.5/4] Creating desktop and startup shortcuts ...
if exist "app-icon.b64" powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $b=[Convert]::FromBase64String(((Get-Content -Raw -LiteralPath 'app-icon.b64').Trim())); [IO.File]::WriteAllBytes((Join-Path $env:LWDIR 'app-icon.ico'),$b) } catch { }"
echo [2.6/4] Creating desktop and startup shortcuts ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws=New-Object -ComObject WScript.Shell; $d=[Environment]::GetFolderPath('Desktop'); $s=[Environment]::GetFolderPath('Startup'); $t=Join-Path $env:LWDIR 'start-windows.bat'; $ic=Join-Path $env:LWDIR 'app-icon.ico'; $q=[char]34; $a=$ws.CreateShortcut((Join-Path $d 'Listen Writing.lnk')); $a.TargetPath=($env:SystemRoot+'\\System32\\cmd.exe'); $a.WorkingDirectory=$env:LWDIR; $a.Arguments=('/c call '+$q+$t+$q); if (Test-Path -LiteralPath $ic) { $a.IconLocation=($ic+',0') }; $a.Save(); $b=$ws.CreateShortcut((Join-Path $s 'Listen Writing Backend.lnk')); $b.TargetPath=($env:SystemRoot+'\\System32\\cmd.exe'); $b.WorkingDirectory=$env:LWDIR; $b.Arguments=('/c set '+$q+'LW_SILENT=1'+$q+' & call '+$q+$t+$q); $b.WindowStyle=7; if (Test-Path -LiteralPath $ic) { $b.IconLocation=($ic+',0') }; $b.Save()"
if errorlevel 1 goto shortcuts_failed
type nul > ".runtime\shortcuts_v3"
goto install_deps

:shortcuts_failed
echo        [WARN] Could not create shortcuts. You can still run start-windows.bat manually.

:install_deps
echo [3/4] Installing components (first run only, about 600 MB, needs internet)
if exist ".runtime\install.log" del /q ".runtime\install.log"
rem Domestic PyPI mirrors first (fast in mainland China), official index last.
rem pip install -r is atomic, so a failed mirror rolls back cleanly before the
rem next one is tried. At least one domestic mirror is confirmed reachable.
for %%M in (
  https://mirrors.huaweicloud.com/repository/pypi/simple
  https://mirrors.aliyun.com/pypi/simple
  https://pypi.tuna.tsinghua.edu.cn/simple
  https://pypi.mirrors.ustc.edu.cn/simple
) do (
  echo        Trying PyPI mirror: %%M
  "%PY%" -m pip install --disable-pip-version-check --no-warn-script-location --timeout 20 --retries 2 -r requirements.txt -i %%M
  if not errorlevel 1 goto check_native
)
echo        All domestic mirrors failed, retrying with the official index ...
"%PY%" -m pip install --disable-pip-version-check --no-warn-script-location --timeout 20 --retries 2 -r requirements.txt
if errorlevel 1 goto pip_failed
goto check_native

:ai_runtime
rem AI correction runtime: PyPI only ships sources. Install the CPU wheel from the
rem project wheel index. Failure is not fatal - transcription still works and the
rem web page reports that the AI runtime is missing.
"%PY%" -c "import llama_cpp" >nul 2>nul
if not errorlevel 1 goto torch_runtime
echo        Installing the optional local AI runtime (about 30 MB) ...
echo        Details are written to .runtime\install.log
rem No PyPI mirror carries the Windows wheel (0.3.36 is source-only there),
rem so go straight to the domestic GitHub accelerators, official as last resort.
call :fetch_ai_wheel
if not errorlevel 1 goto ai_runtime_check
goto ai_runtime_failed

:ai_runtime_check
"%PY%" -c "import llama_cpp" >nul 2>nul
if not errorlevel 1 goto torch_runtime
echo        [WARN] Local AI runtime installed but cannot be loaded (missing DLL?).
echo               See .runtime\install.log for details.
goto torch_runtime

:ai_runtime_failed
echo        [WARN] Local AI runtime not installed (transcription is unaffected).
echo               See .runtime\install.log ; it is retried on every launch.
goto torch_runtime

:torch_runtime
rem Qwen3-ASR needs torch. The PyPI Windows wheel is CPU-only, so no CUDA deps.
rem Failure is not fatal: Whisper / SenseVoice still work and the settings page
rem reports this option as unavailable on this machine.
"%PY%" -c "import torch" >nul 2>nul
if not errorlevel 1 goto preload
echo        Installing the Qwen3-ASR runtime (optional, about 200 MB) ...
echo        Trying domestic PyPI mirrors first, official index last ...
for %%M in (
  https://mirrors.huaweicloud.com/repository/pypi/simple
  https://mirrors.aliyun.com/pypi/simple
  https://pypi.tuna.tsinghua.edu.cn/simple
  https://pypi.mirrors.ustc.edu.cn/simple
) do (
  "%PY%" -m pip install --disable-pip-version-check --no-warn-script-location --timeout 30 --retries 2 torch==2.15.0 -i %%M
  if not errorlevel 1 goto preload
)
"%PY%" -m pip install --disable-pip-version-check --no-warn-script-location --timeout 30 --retries 2 torch==2.15.0
if not errorlevel 1 goto preload
echo        [WARN] Qwen3-ASR runtime not installed (Whisper / SenseVoice are unaffected;
echo               see .runtime\install.log ; retried next run).
goto preload

:check_native
rem ctranslate2 / av dlls need MSVCP140.dll, which the portable Python does not ship.
rem A clean Windows would fail with "DLL load failed", so check and install the
rem official Microsoft runtime library when missing.
"%PY%" -c "import av, ctranslate2" >nul 2>nul
if not errorlevel 1 goto ai_runtime

echo.
echo [3.5/4] Missing Microsoft runtime library (MSVCP140.dll).
echo          Installing it now. A Windows permission window will pop up,
echo          please click "Yes" to allow the installation.
set "VCREDIST=%TEMP%\vc_redist.x64.exe"
if exist "%VCREDIST%" del /q "%VCREDIST%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Invoke-WebRequest -Uri 'https://aka.ms/vs/17/release/vc_redist.x64.exe' -OutFile $env:VCREDIST -UseBasicParsing } catch { exit 1 }"
if errorlevel 1 goto vc_manual
start "" /wait "%VCREDIST%" /install /quiet /norestart
"%PY%" -c "import av, ctranslate2" >nul 2>nul
if not errorlevel 1 goto ai_runtime

:vc_manual
echo.
echo [ERROR] The Microsoft runtime library is still missing.
echo         Install it manually, then double-click this file again:
echo         https://aka.ms/vs/17/release/vc_redist.x64.exe
pause
exit /b 1

:preload
echo [4/4] Models and components are ready to download in the background.
echo        Models and components will download in the web page with a progress bar.
echo        You do NOT need to watch this window while they download.
if /I "%LW_PRELOAD_SYNC%"=="1" "%PY%" backend\preload.py

echo.
echo ============================================================
echo  Interview Recorder backend is starting:
echo      http://127.0.0.1:7850
echo  Keep this window open while you use the web page.
echo ============================================================
echo.
if "%SILENT%"=="0" (
  echo [INFO] Opening the workbench page in your browser...
  start "" "%APPURL%"
) else (
  echo [INFO] Silent startup: open the page when you need it.
)
"%PY%" backend\main.py
rem Exit code 86 means the web page wrote updated files and asked for a restart.
rem Start a FRESH process through start-windows.bat, so a replaced run file is
rem re-read from disk instead of continuing inside the old one.
if errorlevel 86 goto restart

echo.
echo Backend stopped. Press any key to close this window.
pause >nul
exit /b 0

:restart
echo.
echo [INFO] Local files were updated. Reinstalling components and restarting ...
start "" "%~dp0start-windows.bat" %*
exit /b 0

:already_running
rem Backend is already up: this is the "click the icon / page again" path.
if "%SILENT%"=="0" start "" "%APPURL%"
exit /b 0

:remove_shortcuts
echo Removing desktop and startup shortcuts ...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws=New-Object -ComObject WScript.Shell; $d=[Environment]::GetFolderPath('Desktop'); $s=[Environment]::GetFolderPath('Startup'); Remove-Item (Join-Path $d 'Listen Writing.lnk') -ErrorAction SilentlyContinue; Remove-Item (Join-Path $s 'Listen Writing Backend.lnk') -ErrorAction SilentlyContinue"
if exist ".runtime\shortcuts_v2" del /q ".runtime\shortcuts_v2"
if exist ".runtime\shortcuts_v3" del /q ".runtime\shortcuts_v3"
if exist ".runtime\shortcuts_created" del /q ".runtime\shortcuts_created"
type nul > ".runtime\no_shortcuts"
echo Done. The app will no longer auto-start at login.
pause >nul
exit /b 0

rem ---------------------------------------------------------------
rem The llama-cpp wheel lives on GitHub Releases, not on any domestic PyPI
rem mirror. pip's default master index (pypi.org) makes it fall back to GitHub
rem at ~15 kB/s in mainland China. Download through a domestic accelerator,
rem verify against the official SHA256, then install from the local file.
rem ---------------------------------------------------------------
:fetch_ai_wheel
set "AIWHEEL=%TEMP%\llama_cpp_python-0.3.36-py3-none-win_amd64.whl"
set "AISHA=ae5e88a2cf464e5a2dde7c8898c2d5c71cc24d03cac6396bf7509456bde0b9fb"
set "AISIZE=7767370"
set "AIBASE=https://github.com/abetlen/llama-cpp-python/releases/download/v0.3.36/llama_cpp_python-0.3.36-py3-none-win_amd64.whl"
set "AISRC1=https://ghfast.top/%AIBASE%"
set "AISRC2=https://ghproxy.net/%AIBASE%"
set "AISRC3=%AIBASE%"
set /a AIIDX=1

rem Do NOT put labels inside a "for ... do (" block: cmd rejects them with
rem ") was unexpected at this time." Use a goto-driven loop with top-level labels.
:ai_wheel_loop
if "%AIIDX%"=="1" set "AISRC=%AISRC1%"
if "%AIIDX%"=="2" set "AISRC=%AISRC2%"
if "%AIIDX%"=="3" set "AISRC=%AISRC3%"
if "%AIIDX%"=="4" goto ai_wheel_fail
echo        Trying %AISRC%
rem Resume a partial wheel from a previous run (-C -); do NOT delete it first.
where curl >nul 2>nul
if errorlevel 1 goto ai_wheel_ps
curl -L --fail -C - --connect-timeout 10 --speed-limit 1024 --speed-time 20 --retry 2 --retry-delay 2 -o "%AIWHEEL%" "%AISRC%"
if errorlevel 1 goto ai_wheel_next
goto ai_wheel_verify

:ai_wheel_ps
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Invoke-WebRequest -Uri '%AISRC%' -OutFile $env:AIWHEEL -UseBasicParsing } catch { exit 1 }"
if errorlevel 1 goto ai_wheel_next

:ai_wheel_verify
rem Size check first: a slow proxy may feed an HTML error page that curl -f
rem still accepts. Reject it before hashing (verified wheel is 7,767,370 B).
for %%F in ("%AIWHEEL%") do if %%~zF NEQ %AISIZE% goto ai_wheel_next
powershell -NoProfile -ExecutionPolicy Bypass -Command "$h=(Get-FileHash -Algorithm SHA256 -Path $env:AIWHEEL).Hash.ToLower(); if ($h -ne '%AISHA%') { exit 1 }"
if errorlevel 1 goto ai_wheel_next
"%PY%" -m pip install --disable-pip-version-check --no-warn-script-location --timeout 30 --retries 2 "%AIWHEEL%" -i https://mirrors.huaweicloud.com/repository/pypi/simple >>".runtime\install.log" 2>&1
if not errorlevel 1 exit /b 0

:ai_wheel_next
rem Keep a shorter-than-expected partial file for the next resume; any file
rem that reached or exceeded the expected size is suspect (HTML error page or
rem bad mirror) - discard it so a bad prefix is never resumed.
for %%F in ("%AIWHEEL%") do if %%~zF GEQ %AISIZE% del /q "%AIWHEEL%" 2>nul
set /a AIIDX+=1
goto ai_wheel_loop

:ai_wheel_fail
echo        [WARN] Could not fetch the AI wheel from any accelerator.
exit /b 1

rem ---------------------------------------------------------------
rem Download one source into python-runtime.tar.gz and verify it.
rem Returns 0 only when the file downloaded AND matched the official hash.
rem ---------------------------------------------------------------
:try_download
rem Resume any partial download from a previous run (-C -); do NOT delete it first.
echo        Downloading runtime from: %~1
where curl >nul 2>nul
if errorlevel 1 goto try_download_ps
curl -L --fail -C - --connect-timeout 10 --speed-limit 1024 --speed-time 20 --retry 2 --retry-delay 2 -o "python-runtime.tar.gz" "%~1"
if errorlevel 1 goto try_download_ps
goto verify_download

:try_download_ps
rem curl does not use the Windows system proxy; PowerShell Invoke-WebRequest does.
rem So when curl fails (including corporate proxy networks), retry the same source with PowerShell.
rem We deliberately keep any partial file: PowerShell retries use a fresh Get/Invoke-WebRequest
rem (no built-in resume), but the curl resume above is the normal resumable path.
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { Invoke-WebRequest -Uri '%~1' -OutFile 'python-runtime.tar.gz' -UseBasicParsing } catch { exit 1 }"
if errorlevel 1 exit /b 1

:verify_download
rem A complete file from a prior attempt is a valid resume starting point too:
rem curl -C - on an already-complete file succeeds without changing it.
rem Check exact size BEFORE the hash, so a truncated file is not hashed.
for %%F in ("python-runtime.tar.gz") do if %%~zF NEQ %PYSIZE% goto size_mismatch
powershell -NoProfile -ExecutionPolicy Bypass -Command "$h=(Get-FileHash -Algorithm SHA256 -Path 'python-runtime.tar.gz').Hash.ToLower(); if ($h -ne '%SHA%') { exit 1 }"
if errorlevel 1 goto checksum_bad
if not exist "python-runtime.tar.gz" exit /b 1
exit /b 0

:size_mismatch
rem A short file is a resumable partial: keep it for the next launch.
rem A complete file with a wrong hash is deleted in :checksum_bad.
echo        Incomplete runtime file (expected %PYSIZE% bytes), keeping it to resume next time.
exit /b 1

:checksum_bad
echo        Checksum mismatch, discarding this download and trying next source.
del /q "python-runtime.tar.gz"
exit /b 1

:download_failed
echo.
echo [ERROR] Could not download the runtime package from any source.
echo         Your network may block github.com. Options:
echo         1. Connect to another network (for example a phone hotspot) and run this file again.
echo         2. Download this file on another computer, put it next to this file:
echo            %PKG%
pause
exit /b 1

:no_tar
echo.
echo [ERROR] Cannot unpack the runtime: unpack-runtime.ps1 is missing.
echo         Re-run the web page's "write startup files" step to restore it.
pause
exit /b 1

:unpack_failed
echo.
echo [ERROR] Could not unpack the runtime package.
echo         Delete the folder .runtime and double-click this file again.
pause
exit /b 1

:runtime_missing
echo.
echo [ERROR] Python runtime is not ready.
echo         Delete the folder .runtime and double-click this file again.
pause
exit /b 1

:pip_failed
echo.
echo [ERROR] Could not install the components.
echo         Check your internet connection, then double-click this file again.
pause
exit /b 1
