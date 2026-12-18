# -*- coding: utf-8 -*-
"""背包装备词条只读预览；结果不能作为出售权限或服务端可售判断。"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root

from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr, read_utf16_string
from tools.task_live_reader import _find_game_scene, find_scene_component, layout_from_reflection
from tools.guaji_items import ITEM_BIND_OFFSET, _decode_records, resolve_item_config

class BagSnapshotChanged(RuntimeError):
    """The scene or inventory changed while building a snapshot."""


DEFAULT_KEEP = ('攻击', '攻击百分比', '吸血', '疾风', '防御', '生命', '生命百分比')

# 这两个名称存在前缀关系："会心" 不能把 "会心抵抗" 当成命中。
# 其他保留词条沿用设置里的模糊匹配规则。
EXACT_KEEP_ATTRIBUTES = frozenset(('会心', '会心抵抗'))

_ITEM_CONFIG_NAMES: dict[int, str] | None = None


def item_config_names() -> dict[int, str]:
    """道具配置 ID → 名称；只读本地配置表，不依赖游戏进程。"""
    global _ITEM_CONFIG_NAMES
    if _ITEM_CONFIG_NAMES is None:
        _ITEM_CONFIG_NAMES = {
            r['ints'].get(1): r['strs'].get(5, '')
            for r in _decode_records(resolve_item_config())}
    return _ITEM_CONFIG_NAMES


def match_keep_attributes(attributes: list[dict[str, Any]], keep: tuple[str, ...]) -> list[str]:
    """返回命中的实际词条名称。

    特殊词条必须完整相等；普通词条只要出现在实际词条名称中即可。
    输出去重并排序，保持背包预览原有的稳定结果格式。
    """
    keep_names = tuple(dict.fromkeys(str(name).strip() for name in keep if str(name).strip()))
    matched = set()
    for attribute in attributes:
        actual = str(attribute.get('name') or '').strip()
        if not actual:
            continue
        if any((actual == wanted if wanted in EXACT_KEEP_ATTRIBUTES else wanted in actual)
               for wanted in keep_names):
            matched.add(actual)
    return sorted(matched)


def _list_pointers(pm: Any, address: int, limit: int) -> list[int]:
    if not address:
        raise RuntimeError('列表为空或不可读取')
    array, size = _read_ptr(pm, address + 16), _read_i32(pm, address + 24)
    length = _read_i64(pm, array + 24) if array else None
    if size is None or length is None or not 0 <= size <= length <= limit:
        raise RuntimeError('列表长度无效')
    raw = _read(pm, array + 32, size * 8) if size else b''
    if raw is None or len(raw) != size * 8:
        raise RuntimeError('列表读取不完整')
    return [int.from_bytes(raw[i:i + 8], 'little') for i in range(0, len(raw), 8)]


def _layout(bridge: Any, name: str, expected: dict[str, int]) -> int:
    for attempt in range(3):
        try:
            data = json.loads(bridge.reflect_class(name))
            actual = '.'.join(filter(None, (data.get('namespace'), data.get('class'))))
            if actual != name:
                raise RuntimeError(f'类反射响应不匹配：请求 {name}，收到 {actual}')
            break
        except (RuntimeError, json.JSONDecodeError) as exc:
            if attempt == 2 or (isinstance(exc, RuntimeError) and not (
                'class reflection: class not found' in str(exc) or '类反射响应不匹配' in str(exc)
            )):
                raise
            time.sleep(0.1 * (attempt + 1))
    fields = {row['name']: row['offset'] for row in data['fields'] if not row.get('static')}
    if any(fields.get(key) != value for key, value in expected.items()):
        raise RuntimeError(f'{name} 结构已变化，停止读取')
    return int(data['class_address'], 0)


class BagReader:
    """同一连接复用反射和配置；每次仍重读装备词条及锁定状态。"""
    def __init__(self, pm: Any, bridge: Any, *, reflection: str | None = None) -> None:
        self.pm = pm
        self.bridge = bridge
        self.layout = layout_from_reflection(reflection if reflection is not None else bridge.task_reflect())
        _layout(bridge, 'Sining.Scene', {'SceneEntitiesDict': 96, '<HeroUnit>k__BackingField': 104})
        _layout(bridge, 'Sining.Unit', {'Id': 16, '<IsDisposed>k__BackingField': 32,
                                      'scene': 56, '<UnitName>k__BackingField': 112,
                                      '<IsDead>k__BackingField': 127})
        _layout(bridge, 'Sining.ContainerComponent', {'<IsDisposed>k__BackingField': 32,
                                                      'scene': 56, 'Containers': 88})
        self.classes = (
            _layout(bridge, 'Sining.Item', {'Id': 16, '<IsDisposed>k__BackingField': 32,
                                          'scene': 56, '<ParentContainerType>k__BackingField': 80,
                                          '<ConfigId>k__BackingField': 84, '<Count>k__BackingField': 88,
                                          '<Quality>k__BackingField': 96,
                                          '<Equip>k__BackingField': 104, '<isLock>k__BackingField': 144,
                                          '<Durable>k__BackingField': 148, '<MaxDurable>k__BackingField': 152}),
            _layout(bridge, 'Sining.Equip', {'<ViceProperties>k__BackingField': 152}),
            _layout(bridge, 'Sining.ItemEquipProperItem', {'<Config>k__BackingField': 88}),
            _layout(bridge, 'Sining.NumericConfig', {'<Id>k__BackingField': 16, '<LanguageFlag>k__BackingField': 40}),
        )
        # Equip.UnblockingState 是客户端封印状态；字段名/偏移以当前运行时反射为准。
        # 旧版桥或反射缺字段时保留 None，调用方必须按“状态未知”处理。
        self.equip_seal_offset: int | None = None
        try:
            equip_data = json.loads(bridge.reflect_class('Sining.Equip'))
            for field in equip_data.get('fields') or ():
                name = str(field.get('name') or '').strip()
                if name.startswith('<') and '>k__BackingField' in name:
                    name = name[1:name.index('>')]
                if name == 'UnblockingState' and not field.get('static'):
                    offset = int(field.get('offset') or -1)
                    if 0 <= offset <= 0x400:
                        self.equip_seal_offset = offset
                    break
        except (AttributeError, RuntimeError, ValueError, TypeError, json.JSONDecodeError):
            pass
        self._names: dict[int, str] | None = None
        self._numeric_names: dict[tuple[int, int], str] = {}

    @property
    def names(self) -> dict[int, str]:
        # 角色检查和修理不依赖物品名称配置。
        if self._names is None:
            self._names = item_config_names()
        return self._names

    def numeric_name(self, config: int, numeric_id: int | None) -> str:
        # 配置本身按 ID 缓存；装备词条对象和 ID 每次重新读取，重铸不会沿用旧词条。
        if not numeric_id:
            return ''
        name_ptr = _read_ptr(self.pm, config + 40)
        key = (numeric_id, name_ptr)
        if key not in self._numeric_names:
            name = read_utf16_string(self.pm, name_ptr)
            if name:
                self._numeric_names[key] = name
        return self._numeric_names.get(key, '')

    def inspect(self, scene: int, keep: tuple[str, ...] = DEFAULT_KEEP) -> list[dict[str, Any]]:
        return inspect_bag(self.pm, self.bridge, scene, keep, reader=self)


def inspect_bag(pm: Any, bridge: Any, scene: int, keep: tuple[str, ...] = DEFAULT_KEEP, *, reader: "BagReader | None" = None) -> list[dict[str, Any]]:
    """读取装备附加词条，任何未识别装备均标为待检查。"""
    from tools.mail_object_reader import _read_i64
    import struct
    from tools.task_live_reader import _valid_game_scene
    reader = reader or BagReader(pm, bridge)
    if reader.pm is not pm or reader.bridge is not bridge:
        raise ValueError('读取器与进程连接不匹配')
    layout = reader.layout
    if not _valid_game_scene(pm, scene, layout):
        raise RuntimeError('场景不可用或已切换')
    item_class, equip_class, prop_class, numeric_class = reader.classes
    component = find_scene_component(pm, scene, 'Sining.ContainerComponent')
    dictionary = _read_ptr(pm, component + 88) if component else 0
    entries = _read_ptr(pm, dictionary + 24) if dictionary else 0
    count = _read_i32(pm, dictionary + 32) if dictionary else None
    length = _read_i64(pm, entries + 24) if entries else None
    if count is None or length is None or not 0 <= count <= length <= 4096:
        raise RuntimeError('背包容器不可读取')
    raw = _read(pm, entries + 32, count * 24) if count else b''
    if raw is None or len(raw) != count * 24:
        raise RuntimeError('背包容器读取不完整')
    bags = [struct.unpack_from('<Q', raw, i * 24 + 16)[0] for i in range(count)
            if struct.unpack_from('<i', raw, i * 24)[0] >= 0
            and struct.unpack_from('<q', raw, i * 24 + 8)[0] == 1]
    if len(bags) != 1 or bags[0] < 0x10000:
        raise RuntimeError('背包容器未就绪')
    listing = _read_ptr(pm, bags[0] + 96)
    items = _list_pointers(pm, listing, 600)
    names = reader.names
    result = []
    for slot, item in enumerate(items):
        if not item:
            continue
        if _read_ptr(pm, item) != item_class:
            raise RuntimeError(f'背包第 {slot + 1} 格对象无效')
        equip = _read_ptr(pm, item + 104)
        if not equip:
            continue
        cid, item_id = _read_i32(pm, item + 84), _read_i64(pm, item + 16)
        locked = _read(pm, item + 144, 1)
        quality = _read_i32(pm, item + 96)
        if quality is None or not 1 <= quality <= 10:
            raise RuntimeError(f'背包第 {slot + 1} 格装备品质不可读取')
        if cid is None or item_id is None or item_id <= 0 or locked not in (b'\x00', b'\x01'):
            raise RuntimeError(f'背包第 {slot + 1} 格装备信息不完整')
        attrs = []
        error = ''
        sealed = None
        if reader.equip_seal_offset is not None:
            seal_state = _read_i32(pm, equip + reader.equip_seal_offset)
            if seal_state in (0, 1, 2, 3):
                sealed = seal_state in (1, 2)
        try:
            if _read_ptr(pm, equip) != equip_class:
                raise RuntimeError('装备对象无效')
            for prop in _list_pointers(pm, _read_ptr(pm, equip + 152), 64):
                if not prop or _read_ptr(pm, prop) != prop_class:
                    raise RuntimeError('词条对象无效')
                config = _read_ptr(pm, prop + 88)
                if not config or _read_ptr(pm, config) != numeric_class:
                    raise RuntimeError('词条配置不可读取')
                numeric_id = _read_i32(pm, config + 16)
                name = reader.numeric_name(config, numeric_id)
                if not numeric_id or not name:
                    raise RuntimeError('词条名称不可读取')
                attrs.append({'id': numeric_id, 'name': name})
        except RuntimeError as exc:
            error = str(exc)
        matched = match_keep_attributes(attrs, keep)
        result.append({'slot': slot + 1, 'item_id': item_id, 'item_address': item, 'config_id': cid,
                       'name': names.get(cid) or '', 'quality': quality, 'locked': locked == b'\x01',
                       'sealed': sealed, 'attributes': attrs, 'matched': matched,
                       'decision': '待检查' if error else ('保留' if matched or locked == b'\x01' else '未匹配'),
                       'error': error})
    if (not _valid_game_scene(pm, scene, layout) or _read_ptr(pm, bags[0] + 96) != listing
            or _list_pointers(pm, listing, 600) != items):
        raise BagSnapshotChanged('读取期间场景或背包已变化')
    return result


def read_bag_inventory(pm: Any, bridge: Any, scene: int, *, reader: "BagReader | None" = None) -> list[dict[str, Any]]:
    """读取背包内所有商品的 ID、配置 ID、数量和锁定标记，并验证快照未变化。"""
    import struct
    from tools.task_live_reader import _valid_game_scene

    reader = reader or BagReader(pm, bridge)
    if reader.pm is not pm or reader.bridge is not bridge:
        raise ValueError("读取器与进程连接不匹配")
    if not _valid_game_scene(pm, scene, reader.layout):
        raise RuntimeError("场景不可用或已切换")
    item_class = reader.classes[0]
    component = find_scene_component(pm, scene, "Sining.ContainerComponent")
    dictionary = _read_ptr(pm, component + 88) if component else 0
    entries = _read_ptr(pm, dictionary + 24) if dictionary else 0
    count = _read_i32(pm, dictionary + 32) if dictionary else None
    length = _read_i64(pm, entries + 24) if entries else None
    if count is None or length is None or not 0 <= count <= length <= 4096:
        raise RuntimeError("背包容器不可读取")
    raw = _read(pm, entries + 32, count * 24) if count else b""
    if raw is None or len(raw) != count * 24:
        raise RuntimeError("背包容器读取不完整")
    bags = [struct.unpack_from("<Q", raw, i * 24 + 16)[0] for i in range(count)
            if struct.unpack_from("<i", raw, i * 24)[0] >= 0
            and struct.unpack_from("<q", raw, i * 24 + 8)[0] == 1]
    if len(bags) != 1 or bags[0] < 0x10000:
        raise RuntimeError("背包容器未就绪")
    bag = bags[0]
    listing = _read_ptr(pm, bag + 96)
    items = _list_pointers(pm, listing, 600)
    result = []
    for slot, item in enumerate(items):
        if not item:
            continue
        if _read_ptr(pm, item) != item_class:
            raise RuntimeError(f"背包第 {slot + 1} 格对象无效")
        item_id = _read_i64(pm, item + 16)
        config_id = _read_i32(pm, item + 84)
        item_count = _read_i32(pm, item + 88)
        locked = _read(pm, item + 144, 1)
        bind_flag = _read(pm, item + ITEM_BIND_OFFSET, 1)
        if not item_id or item_id <= 0 or not config_id or config_id <= 0 or not item_count or item_count <= 0:
            raise RuntimeError(f"背包第 {slot + 1} 格商品信息不完整")
        if locked not in (b"\x00", b"\x01"):
            raise RuntimeError(f"背包第 {slot + 1} 格锁定状态不可读取")
        if bind_flag not in (b"\x00", b"\x01"):
            raise RuntimeError(f"背包第 {slot + 1} 格绑定状态不可读取")
        result.append({"slot": slot + 1, "item_id": item_id, "config_id": config_id,
                       "name": reader.names.get(config_id, ""), "count": item_count,
                       "locked": locked == b"\x01", "is_bind": bind_flag == b"\x01"})
    if (not _valid_game_scene(pm, scene, reader.layout) or _read_ptr(pm, bag + 96) != listing
            or _list_pointers(pm, listing, 600) != items):
        raise BagSnapshotChanged("读取期间场景或背包已变化")
    return result


def resolve_scene(pm: Any, layout: Any, cache_path: Path) -> int:
    """优先复用经过实时校验的场景地址；失败后使用原有分片扫描。"""
    from tools.task_live_reader import _valid_game_scene
    try:
        cached = json.loads(cache_path.read_text(encoding='utf-8'))
        scene = int(cached['scene'])
        if int(cached['pid']) == int(pm.process_id) and _valid_game_scene(pm, scene, layout):
            return scene
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        pass
    for _ in range(12):
        scene = _find_game_scene(pm, layout)
        if scene:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps({'pid': int(pm.process_id), 'scene': scene}), encoding='utf-8')
            except OSError:
                pass
            return scene
    raise RuntimeError('未找到游戏场景，请稍后重试')


def main() -> None:
    parser = argparse.ArgumentParser(description='只读预览背包装备词条和锁定状态')
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--keep', nargs='*', default=list(DEFAULT_KEEP))
    args = parser.parse_args()
    import pymem
    from tools._bridge_compat import ensure_bridge_compat
    pm = pymem.Pymem()
    pm.open_process_from_id(args.pid)
    bridge, _ = ensure_bridge_compat(args.pid)
    try:
        reader = BagReader(pm, bridge)
        scene = resolve_scene(pm, reader.layout, local_root(ROOT) / 'runtime' / 'cache' / f'bag_scene_{args.pid}.json')
        print(json.dumps(reader.inspect(scene, tuple(args.keep)), ensure_ascii=False, indent=2))
    finally:
        bridge.close()
        pm.close_process()


if __name__ == '__main__':
    main()
