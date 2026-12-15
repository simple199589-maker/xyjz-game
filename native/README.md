# 原生组件

`xyjz_bridge` 是九州研究面板的 x64 注入/握手组件。它建立共享内存 bridge、响应
`PING`、返回进程元数据，并可在显式开启后对目标进程做只读 Winsock IAT 观测。
观测调用原函数后记录已经实际提交/收到的字节，不修改参数、返回值，不发送或重放封包。

构建：在 Visual Studio 2022 环境下运行 `native\xyjz_bridge\build_x64.bat`。
输出为 `native\bin\xyjz_bridge_<build>.dll`、`native\bin\xyjz_inject_<build>.exe`，并尽量更新通用文件。
运行中的游戏会锁定旧 DLL；bridge 版本不匹配时必须重启游戏，禁止叠加注入。

九州目标为 x64，不能使用 `game-get` 中的 x86 `xajh_bridge`。

## 被动封包记录

```powershell
python tools\packet_capture.py --pid <PID>
```

默认持续记录到 `runtime\captures\packet_YYYYMMDD_HHMMSS\`：

- `packets.jsonl`：按 bridge sequence 排序的事件；
- `raw\`：每个事件对应的原始 payload；
- `session.json`：状态、计数和丢包统计。

当前只支持观测，不支持发包、改包、重放。每条记录的 `direction` 为 `send`、`recv` 或 `meta`；超过 8192 字节的 payload 会保留前缀并标记 `TRUNCATED`。环形区被覆盖时会写入 `kind=gap` 记录。
