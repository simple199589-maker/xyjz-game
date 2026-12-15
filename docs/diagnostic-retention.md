# 诊断记录和空间清理

自动采集仍然有效。程序写诊断记录时会在后台检查保留范围，同一进程最多每 2 分钟启动一次检查。超过天数的记录会清理；达到体积上限时，从最旧的开始清理。最近两分钟仍可能在写入的记录会暂时保留，因此目录体积可能短时高于上限。

| 自动生成内容 | 保留时间 | 目录上限 |
| --- | ---: | ---: |
| 挂机预警截图 `runtime/reports/combat_capture/warnings` | 7 天 | 512 MiB |
| 副本技能截图和记录 `runtime/reports/dungeon_capture` | 7 天 | 256 MiB |
| 挂机和副本的战斗时间线 `runtime/reports/combat_capture` | 7 天 | 384 MiB |
| 自动聊天记录 `runtime/chat` | 7 天 | 64 MiB |
| 聊天监听进程日志 `runtime/reports/chat_listen.log*` | 7 天 | 24 MiB |
| 程序、交易和扫货日志 `logs` | 14 天 | 128 MiB |
| 客户端已下载的更新包 `updates` | 2 天 | 384 MiB |

安装版在 `%LOCALAPPDATA%\XYJZHelper` 下使用这些相对路径，源码运行则使用项目目录。

战斗时间线单文件到 32 MiB 轮转，保留两个备份段（`.1` 和 `.2`）；诊断工具会读取轮转段。聊天和普通日志也会按文件体积轮转。只有符合程序命名规则的生成文件会被清理。手动导出的记录、显式指定 `--save` 路径的聊天记录、模型、点位和设置不在此范围。需要长期保留的现场应另存。

```powershell
# 先预览会清理的数量和体积
python -B -m app.core.log_retention
# 按相同规则立即清理
python -B -m app.core.log_retention --apply
```

日志和截图可能包含真实角色、聊天或本机环境数据，分享前请检查。示例中的「张三」「李四」和编号 `100001` 均为虚构值。
