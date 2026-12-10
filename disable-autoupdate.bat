@echo off
chcp 936 >nul
setlocal
title WorkBuddy 自动更新控制器
cd /d "%~dp0"

rem ---- 找一个可用的 Python ----
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY if exist "%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe" set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not defined PY (
  echo.
  echo [x] 没找到 Python。请先安装 Python 3.8+ 并勾选 Add to PATH。
  echo.
  pause
  exit /b 1
)

set "GUARD=%~dp0tools\wb_guard.py"
set "VERIFY=%~dp0tools\wb_verify.py"

:menu
cls
echo ============================================================
echo   WorkBuddy 自动更新控制器  v1.0
echo ------------------------------------------------------------
echo   1  一键屏蔽（关官方开关 + 冻结下载目录，推荐）
echo   2  只关官方开关（最干净，不动任何文件权限）
echo   3  只冻结下载目录（兜底方案）
echo   4  完全还原为官方状态
echo   5  体检（读官方日志，验证是不是真的关了）
echo   0  退出
echo ------------------------------------------------------------
echo   1 做完后请重启一次 WorkBuddy 才生效
echo ============================================================
echo.
choice /c 123450 /n /m "请选择 [1/2/3/4/5/0]: "
if errorlevel 6 goto end
if errorlevel 5 goto check
if errorlevel 4 goto restore
if errorlevel 3 goto freezes
if errorlevel 2 goto switchonly
if errorlevel 1 goto all

:all
echo.
%PY% "%GUARD%" --all
echo.
echo 完成。重启 WorkBuddy 后彻底生效。
pause
goto menu

:switchonly
echo.
%PY% "%GUARD%" --disable
echo.
pause
goto menu

:freezes
echo.
%PY% "%GUARD%" --freeze
echo.
pause
goto menu

:restore
echo.
echo 将撤销冻结、恢复官方开关，并在需要时还原 exe / 快捷方式。
echo 若 WorkBuddy 正在运行，exe 那一步会被占用跳过，先关掉应用再执行更彻底。
echo.
%PY% "%GUARD%" --restore
echo.
pause
goto menu

:check
echo.
echo ==== 状态 ====
%PY% "%GUARD%" --status
echo.
echo ==== 官方日志验证 ====
%PY% "%VERIFY%"
echo.
pause
goto menu

:end
endlocal
exit /b 0
