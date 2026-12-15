# WSP Map Points

来源：本机 `wsp.dll` 随附的 `Data/*.json` 点位表，原始数据单独保留在本目录。

原始字段顺序为平面 `x/y` 加高度 `z`。游戏内 `HeroUnit.position` 使用
`x/高度-y/平面-z`，适配器加载时明确转换为 `(x, z, y)`，不修改原始 JSON。
