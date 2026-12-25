# 侠义九州 Helper

Windows 上的 Python/Tkinter 研究工具，包含界面、会话诊断、地图数据和 x64 原生组件源码。发布版可在 GitHub Releases 下载 Windows x64 安装包。

## 安装与更新

首次安装可以选择盘符和目录，例如 `D:\Apps\XYJZHelper`。可在设置或托盘手动检查更新；登录时不会检查。确认安装后新版会重启助手，保留原有设置、点位和模型。配置保存在 `%LOCALAPPDATA%\XYJZHelper`；旧便携版可通过托盘的「导入旧版配置」迁移。

本地模型文件和 llama.cpp 运行时放在安装目录下，分别为 `runtime\models` 和 `runtime\tools\llama`。模型文件可手动放在程序安装目录的 `runtime\models` 中。在设置中点击「补下载模型」会按需下载所选模型；安装版缺少 llama.cpp 时也会一并下载。界面会分别显示运行时和模型的下载进度。

## 范围挂机快捷键

游戏窗口处于前台且对应功能面板已初始化时，按 `Shift+G` 可开启或关闭范围挂机。切换时会停止正在运行的普通（原地）挂机，不会自动恢复。也可在「常用」页点击范围挂机按钮，或在「设置 → 快捷键设置」中修改按键。

## 本地开发

需要 Windows 10/11 x64、Python 3.12（项目使用 `.python-version` 中的版本）、以及用于编译原生组件的 Visual Studio 2022 C++ x64 工具链。

```powershell
python -m pip install -r requirements.txt
python -B dev_panel.py --self-test
python -B main.py --XYJZ-chat_listen --startup-check
```

`main.py` 启动主界面，`dev_panel.py` 启动开发面板。完整功能需要本机安装匹配的游戏客户端；可以设置 `XYJZ_GAME_ROOT` 指定其目录。本地决策模型需要单独准备 Windows 版 llama.cpp 运行时；模型文件可在界面下载，或手动放入对应目录。

## 原生组件

```powershell
cmd /c native\xyjz_bridge\build_x64.bat
```

编译产物写到 `native/bin/` 和 `build/`。Python 端与原生端的构建号和协议布局需要一致。

`data/` 保存应用附带的静态点位和副本目录。学习点位、模型、客户端导出的配置表、个人设置和诊断记录保存在本机。全新的检出目录可以运行以上离线检查。源码运行时，挂机出售等只依赖道具表的功能优先读取 `runtime/reports/version_*/ItemConfigData.bytes`；如果没有，就读取游戏客户端在 Windows 用户 `AppData/LocalLow` 下的道具表缓存。需要其他配置表的功能仍需准备对应数据。

## 发布与维护

- [诊断记录和空间清理](docs/diagnostic-retention.md)：日志轮转、截图保留范围和清理命令。
- [GitHub 打包、发布与自动更新](docs/github-release-update-plan.md)：Windows 打包、更新签名、配置迁移和发版步骤。

仓库包含运行和打包所需源码、构建脚本及静态默认资源。本地测试、独立研究脚本、预编译产物、原始采集、账号绑定和用户设置不提交。
