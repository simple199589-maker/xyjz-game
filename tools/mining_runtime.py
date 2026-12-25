"""采矿客户端只读状态和经验证的点击入口；读取失败保持未知。"""
import json
import struct
import time

from tools.bag_preview import _layout, BagReader, item_config_names
from tools.bag_capacity import read_bag_capacity
from tools.mail_object_reader import _read, _read_i32, _read_i64, _read_ptr
from tools.guaji_items import bag_item_counts_strict

ORE_OWNER_BUFF = 100022
COLLECTING_BUFF = 100023


def buff_active(expire_time: int, now_ms: int) -> bool:
    """Return whether a buff with an epoch-millisecond expiry is active.

    A zero expiry is used by non-expiring buffs.  A stale dictionary entry
    whose expiry has passed must not leave the mining state machine paused.
    """
    return expire_time <= 0 or expire_time > int(now_ms)


def strict_entries(pm, dictionary):
    if not dictionary:
        raise RuntimeError("采集字典不可读取")
    header = _read(pm, dictionary + 24, 16)
    if header is None or len(header) != 16:
        raise RuntimeError("采集字典头不可读取")
    array, count = struct.unpack_from('<Qi', header)
    if not 0 <= count <= 4096:
        raise RuntimeError("采集字典长度不可读取")
    length = _read_i64(pm, array + 24) if array else 0
    raw = _read(pm, array + 32, count * 24) if count and array else b''
    if length is None or not count <= length <= 4096 or raw is None or len(raw) != count * 24:
        raise RuntimeError("采集字典读取不完整")
    result = []
    for offset in range(0, len(raw), 24):
        if struct.unpack_from("<i", raw, offset)[0] >= 0:
            key, value = struct.unpack_from("<qQ", raw, offset + 8)
            if not value:
                raise RuntimeError("采集字典存在不可读取的对象")
            result.append((key, value))
    if _read(pm, dictionary + 24, 16) != header:
        raise RuntimeError("采集字典读取时变化")
    return result


class CollectionReader:
    """共享采集交互和状态回读；宝箱无需初始化矿物背包统计。"""

    def __init__(self, pm, bridge):
        self.pm, self.bridge = pm, bridge
        self.unit_class = _layout(bridge, "Sining.Unit", {"Id": 16, "scene": 56,
            "Tree": 64, "<IsDead>k__BackingField": 127, "configData": 192})
        self.buff_component = _layout(bridge, "Sining.UBuffDataComponent", {
            "<Unit>k__BackingField": 80, "<m_buffDataDic>k__BackingField": 88})
        self.buff_class = _layout(bridge, "Sining.UBuffData", {
            "<m_configId>k__BackingField": 88, "<ExpireTime>k__BackingField": 136})
        self.helper_class = _layout(bridge, "Sining.UCollectionHelperComponent", {
            "<Unit>k__BackingField": 80, "<CollectionUnitId>k__BackingField": 96})

    def component(self, unit, klass, *, optional=False):
        tree = _read_ptr(self.pm, unit + 64)
        entries = strict_entries(self.pm, tree)
        matches = set()
        for _, address in entries:
            component_class = _read_ptr(self.pm, address)
            if not component_class:
                raise RuntimeError("采集组件列表读取不完整")
            if component_class == klass:
                matches.add(address)
        if (_read_ptr(self.pm, unit + 64) != tree
                or strict_entries(self.pm, tree) != entries):
            raise RuntimeError("采集组件列表读取时变化")
        if not matches and optional:
            return 0
        if len(matches) != 1:
            raise RuntimeError("采集组件缺失或不唯一")
        component = next(iter(matches))
        if (_read_ptr(self.pm, component + 80) != unit or
                _read_ptr(self.pm, component + 56) != _read_ptr(self.pm, unit + 56) or
                _read(self.pm, component + 32, 1) != b"\x00"):
            raise RuntimeError("采集组件已失效")
        return component

    def buff_records(self, unit, scene, *, now_ms=None, optional=False):
        if (_read_ptr(self.pm, unit) != self.unit_class or
                _read_ptr(self.pm, unit + 56) != scene):
            raise RuntimeError("采集单位不属于当前场景")
        component = self.component(unit, self.buff_component, optional=optional)
        # 未加过 Buff 的矿可以没有 UBuffDataComponent。只有完整读取并复核
        # 组件树后确认缺失才表示没有占用 Buff；读失败仍保持 unknown。
        if not component:
            return []
        now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        result = []
        for _, buff in strict_entries(self.pm, _read_ptr(self.pm, component + 88)):
            if _read_ptr(self.pm, buff) != self.buff_class:
                raise RuntimeError("采集 Buff 对象不可确认")
            disposed = _read(self.pm, buff + 32, 1)
            if disposed not in (b"\x00", b"\x01"):
                raise RuntimeError("采集 Buff 状态不可读取")
            if disposed == b"\x00":
                cid = _read_i32(self.pm, buff + 88)
                expire = _read_i64(self.pm, buff + 136)
                owner = _read_i64(self.pm, buff + 112)
                if cid is None or expire is None or owner is None:
                    raise RuntimeError("采集 Buff 状态不可读取")
                if buff_active(expire, now_ms):
                    result.append(dict(config_id=cid, expire_time=expire, unit_id=owner))
        return result

    def buffs(self, unit, scene):
        return {record["config_id"] for record in self.buff_records(unit, scene, optional=True)}

    def hero_state(self, scene, hero):
        if _read_ptr(self.pm, scene + 104) != hero:
            raise RuntimeError("采集角色已变化")
        helper = self.component(hero, self.helper_class)
        target = _read_i64(self.pm, helper + 96)
        if target is None:
            raise RuntimeError("采集目标不可读取")
        hero_id = _read_i64(self.pm, hero + 16)
        if hero_id is None:
            raise RuntimeError("采集角色编号不可读取")
        collecting = target > 0 and any(
            record["config_id"] == COLLECTING_BUFF
            and (record["unit_id"] <= 0 or record["unit_id"] == hero_id)
            for record in self.buff_records(hero, scene)
        )
        return collecting, target

    def status(self, scene, hero, mine):
        self.last_error = ""
        checking = "角色采集状态"
        try:
            collecting, target = self.hero_state(scene, hero)
            if not mine:
                return "missing", collecting
            checking = "矿物占用状态"
            address = int(str(mine["unit_address"]), 0)
            buffs = self.buffs(address, scene)
            if collecting and target == int(mine["unit_id"]):
                return "self", True
            return ("other" if ORE_OWNER_BUFF in buffs else "free"), collecting
        except (RuntimeError, ValueError, TypeError, KeyError) as exc:
            self.last_error = f"{checking}：{exc}"
            return "unknown", False

    def start(self, scene, hero, mine, *, may_dispatch=None):
        state, collecting = self.status(scene, hero, mine)
        if state != "free" or collecting:
            return {"dispatched": False, "occupied": state == "other",
                    "reason": self.last_error or ("角色正在采集" if collecting else f"矿物状态={state}")}
        return json.loads(self.bridge.mining_action(scene_address=scene,
                          unit_address=int(str(mine["unit_address"]), 0), may_dispatch=may_dispatch))

    def confirm(self, scene, mine, *, may_dispatch=None):
        # 原始点矿对象交给主线程复核场景、距离、占用和弹窗 UnitId。
        return json.loads(self.bridge.mining_action(scene_address=scene,
                          unit_address=int(str(mine["unit_address"]), 0),
                          confirm=True, may_dispatch=may_dispatch))


class MiningReader(CollectionReader):
    def __init__(self, pm, bridge):
        super().__init__(pm, bridge)
        self.bag_reader = BagReader(pm, bridge)
        self.mineral_items = {cid for cid, name in item_config_names().items() if "矿" in name}

    def probe(self, scene, hero):
        self.hero_state(scene, hero)
        event = json.loads(self.bridge.reflect_class("OnCollectionOption"))
        handler = json.loads(self.bridge.reflect_class("Sining.OnCollectionOptionHandler"))
        event_methods = {(m.get("name"), tuple(m.get("params", []))) for m in event.get("methods", [])}
        handler_methods = handler.get("methods", [])
        if ((".ctor", ()) not in event_methods
                or not any(m.get("name") == "Handler" and len(m.get("params", [])) == 1
                           and m["params"][0].endswith("OnCollectionOption") for m in handler_methods)):
            raise RuntimeError("客户端附近采集入口已变化，未开启野矿")
        if json.loads(self.bridge.mining_action(scene_address=scene, probe=True)).get("available") is not True:
            raise RuntimeError("当前客户端缺少有效采矿交互入口")
        self.bag_state(scene)

    def bag_state(self, scene):
        capacity = read_bag_capacity(self.bag_reader, scene)
        counts = bag_item_counts_strict(self.pm, scene)
        return capacity["free"], sum(n for cid, n in counts.items() if cid in self.mineral_items)
