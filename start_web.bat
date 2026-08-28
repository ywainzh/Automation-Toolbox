@echo off
setlocal
cd /d "%~dp0"

set "PYTHON=%~dp0venv\Scripts\python.exe"
if not exist "%PYTHON%" (
  echo 未找到虚拟环境：%PYTHON%
  echo 请先创建 venv 并安装 requirements.txt、requirements-web.txt
  pause
  exit /b 1
)

rem 已有服务时只打开浏览器，避免重复占用 8000 端口。
powershell -NoProfile -ExecutionPolicy Bypass -Command "try { $client = New-Object Net.Sockets.TcpClient; $client.Connect('127.0.0.1',8000); $client.Close(); exit 0 } catch { exit 1 }"
if %errorlevel%==0 (
  start "" "http://127.0.0.1:8000"
  exit /b 0
)

rem 后台等待服务就绪后打开浏览器；主窗口保留给 Web 日志。
start "" /b powershell -NoProfile -ExecutionPolicy Bypass -Command "for ($i=0; $i -lt 40; $i++) { try { $client = New-Object Net.Sockets.TcpClient; $client.Connect('127.0.0.1',8000); $client.Close(); Start-Process 'http://127.0.0.1:8000'; exit 0 } catch {} Start-Sleep -Milliseconds 500 }; Start-Process 'http://127.0.0.1:8000'"
"%PYTHON%" run_web.py

if errorlevel 1 (
  echo Web 控制台启动失败。
  pause
)
endlocal
