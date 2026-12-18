@echo off
setlocal
rem 优先用 vswhere 找到带 x64 C++ 工具链的 Visual Studio（Community / BuildTools 均可）。
set "VCVARS="
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if exist "%VSWHERE%" (
  for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath`) do (
    if exist "%%i\VC\Auxiliary\Build\vcvars64.bat" set "VCVARS=%%i\VC\Auxiliary\Build\vcvars64.bat"
  )
)
if not defined VCVARS set "VCVARS=C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Auxiliary\Build\vcvars64.bat"
if not exist "%VCVARS%" set "VCVARS=C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Auxiliary\Build\vcvars64.bat"
if not exist "%VCVARS%" (
  echo vcvars64.bat not found
  exit /b 1
)
call "%VCVARS%"
if errorlevel 1 exit /b 1
set "ROOT=%~dp0..\.."
set "OUT=%ROOT%\native\bin"
set "BUILD=%ROOT%\build\native\xyjz_bridge"
set "BUILD_ID=2026121901"
if /i "%~1"=="--stamped-only" set "BUILD=%BUILD%_%BUILD_ID%"
if not exist "%OUT%" mkdir "%OUT%"
if not exist "%BUILD%" mkdir "%BUILD%"
set "DIAGNOSTIC_FLAGS="
if /i "%~2"=="--lean-diagnostics" set "DIAGNOSTIC_FLAGS=/DXYJZ_LEAN_DIAGNOSTICS"
cl /nologo /utf-8 /O2 /MT /LD /EHsc /W3 /DWIN32 /D_WINDOWS %DIAGNOSTIC_FLAGS% /Fo:"%BUILD%\\" "%~dp0dllmain.cpp" /Fe:"%BUILD%\xyjz_bridge.dll" /link /DLL kernel32.lib user32.lib ws2_32.lib
if errorlevel 1 exit /b 1
cl /nologo /utf-8 /O2 /MT /EHsc /W3 /DWIN32 /D_WINDOWS /Fo:"%BUILD%\\" "%~dp0injector.cpp" /Fe:"%BUILD%\xyjz_inject.exe" /link kernel32.lib
if errorlevel 1 exit /b 1
copy /Y "%BUILD%\xyjz_bridge.dll" "%OUT%\xyjz_bridge_%BUILD_ID%.dll" >nul
if errorlevel 1 exit /b 1
copy /Y "%BUILD%\xyjz_inject.exe" "%OUT%\xyjz_inject_%BUILD_ID%.exe" >nul
if errorlevel 1 exit /b 1
if /i not "%~1"=="--stamped-only" (
  copy /Y "%BUILD%\xyjz_bridge.dll" "%OUT%\xyjz_bridge.dll" >nul
  if errorlevel 1 echo generic bridge is locked; stamped build remains available
  copy /Y "%BUILD%\xyjz_inject.exe" "%OUT%\xyjz_inject.exe" >nul
  if errorlevel 1 echo generic injector is locked; stamped injector remains available
)
echo BUILD_OK
dir /b "%OUT%\xyjz_bridge_*.dll" "%OUT%\xyjz_inject*.exe"
endlocal
