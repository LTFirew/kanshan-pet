@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ================================
echo  刘看山桌宠 · 知乎黑客松 S3
echo ================================
echo.
echo  [1] 正常模式（接知乎开放平台，消耗额度）
echo  [2] 路演模式（低阈值 + 离线缓存，不调接口）
echo  [3] 路演模式 + 控制端口 8777（可脚本触发四个场景）
echo.
set /p mode=请选择 [1/2/3]:

if "%mode%"=="2" (
  set ARGS=--demo-preset --offline
) else if "%mode%"=="3" (
  set ARGS=--demo-preset --offline --control-port 8777
) else (
  set ARGS=
)

echo.
echo 启动中... 关闭请用托盘菜单的「退出」
app\node_modules\electron\dist\electron.exe app %ARGS%
pause
