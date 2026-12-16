# Windows 打包、发布与自动更新

客户端支持 Windows 10/11 x64。首次从 GitHub 的 **Releases** 下载 `XYJZHelper-x.y.z-win-x64-setup.exe` 安装。功能面板的「设置」和托盘菜单都显示当前版本，并提供「检查更新」入口；登录时不会连接 GitHub 检查更新。确认后，助手会显示「更新助手」窗口，列出已下载大小、总量和百分比。关闭窗口不会中断下载，可再次从设置或托盘点「检查更新」查看。助手会下载并校验安装包，停止当前任务并完成退出清理后安装、打开新版。退出清理失败时会取消安装。GitHub 连接超时时，也可在 Releases 手动下载安装包，退出助手后安装。未发布的草稿、预发行版、更旧的版本以及签名或哈希不符的文件不会被安装。

首次安装可选择安装目录，例如 `D:\Apps\XYJZHelper`；未更改时安装到系统盘根目录下的 `XYJZHelper`。自动更新沿用原安装位置。各版本的程序部署在安装目录下的 `versions`，所以即使运行中的游戏锁住了旧组件，也能装新版。若游戏还在使用旧原生组件，退出并重开游戏后再连接。卸载会清理已安装的程序版本，保留配置和自己下载的模型。

托盘「打开数据目录」会打开 `%LOCALAPPDATA%\XYJZHelper`。设置文件在 `config`、`runtime\reports` 和 `runtime\task_schedule.json` 中，登录使用的游戏目录记录在根目录的 `login.json`。更新和卸载不写这些文件；源码运行仍用项目目录保存运行数据。建议安装、启动和更新都使用同一个 Windows 账户。

旧便携版可在新版托盘选「导入旧版配置…」，选择旧 EXE 所在的文件夹。导入会查找已保存的快捷键、挂机、扫货、采集设置和点位，以及程序使用的离线配置表、地图/NPC/怪物点位和碰撞网格。扫货所需的两份表从同一个 `version_*` 目录迁移。导入只补缺失文件，保留新版已保存的配置；完成后从托盘退出并重开助手。之前导入过的客户也可以重新选择原目录，补齐之前遗漏的数据。安装包不含旧包的数据，也不迁移聊天记录、日志、截图或模型。没有旧包的全新安装可以启动，但使用依赖离线数据的功能前需要先准备相应数据。

模型权重保存在 `<安装目录>\runtime\models`，llama.cpp 的 `llama-server.exe` 和随附的 DLL 放在 `<安装目录>\runtime\tools\llama`。两个目录独立于 `versions`，安装包、更新和卸载不会写入它们；下载时产生的临时文件也在模型目录里。模型目录位于程序安装目录的 `runtime` 中，可手动打开该位置下载模型。从旧便携版或之前的本地构建迁移时，把旧版的 `runtime\models` 和 `runtime\tools\llama` 移到这里；如果曾按原方案复制到 `%LOCALAPPDATA%\XYJZHelper`，从那个位置移过来即可，无需重下。移动前先退出助手和 llama-server。

## GitHub 仓库配置

适用于客户端可以匿名访问的 GitHub Releases。私有仓库上传的 Actions 构建产物可由有权限的人员手动下载，当前客户端不持有 GitHub 凭证，不能对私有 Release 自动更新。

首次发布前，在有依赖的开发环境运行以下命令。私钥文件必须保存在工作区外，文件已存在时命令会拒绝覆盖：

```powershell
python packaging/release.py keygen --private-path "$env:USERPROFILE\xyjz-release-private.key"
```

将命令打印的公钥加入 GitHub 仓库 **Settings → Secrets and variables → Actions → Variables**，名称为 `XYJZ_UPDATE_PUBLIC_KEY`。将私钥文件中的值加到 **Actions → Secrets**，名称为 `XYJZ_UPDATE_PRIVATE_KEY`。不要把私钥交给客户端或提交到仓库；同一个更新渠道需继续使用这一对密钥。丢失或更换密钥时，老客户端需要通过可信渠道手动重装新版。签名针对更新清单；这不是 Windows Authenticode 代码签名，手动安装时仍可能出现 SmartScreen 提示。

## 发版

1. 推送 `main` 后可先从 Actions 手动运行 **Windows build and release**，查看其安装包产物。它是无签名的验证构建，不参与客户端更新。
2. 从发版提交打并推送递增的稳定标签，例如 `v1.0.0`。GitHub Actions 使用仓库名和标签编译程序，验证冻结版、安装、重装和卸载，再签名并创建包含安装包和 `xyjz-update.json` 的 Release 草稿。
3. 检查草稿附件，核对版本并点击 **Publish release**，设为最新正式版本。不要直接替换已发布的同版本安装包；需要修复时使用新标签。首发安装客户端，下一版发布后可用托盘检查验证真实的 GitHub 下载链路。

本地验收（需要 VS 2022 C++ x64 和 Inno Setup 6，`--iscc` 可选）：

```powershell
python -m pip install -r requirements.txt -r packaging/requirements-build.txt
python packaging/release.py build --version 0.0.0 --repository example/xyjz-helper
```

产物只写到 `build/github-release/` 和 `dist/github-release/`。`--verify-install` 会在临时目录真实安装、重装并卸载，只可在没有已安装版本的 Windows 账户运行。只验证冻结 EXE 可用 `--bundle-only`。不会从既有 `dist/` 或本机 `runtime/` 获取打包输入。
