@echo off
setlocal DisableDelayedExpansion
set "crt=%SystemRoot%\System32"
if defined PROCESSOR_ARCHITEW6432 set "crt=%SystemRoot%\Sysnative"
if not exist "%crt%\vcruntime140.dll" goto missing
if not exist "%crt%\vcruntime140_1.dll" goto missing
"%~dp0CVD.exe"
exit /b %errorlevel%

:missing
echo CVD needs Microsoft Visual C++ Redistributable v14 for x64.
echo VCRUNTIME140.dll or VCRUNTIME140_1.dll was not found.
echo See README-RU.md / README-EN.md and the Microsoft instructions below.
echo https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist
echo https://aka.ms/vc14/vc_redist.x64.exe
echo No software has been installed.
pause
exit /b 3
