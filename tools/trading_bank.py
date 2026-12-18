# -*- coding: utf-8 -*-
"""交易行查询和购买：通过共享监听器按 RPC 编号关联服务端结果。"""
from __future__ import annotations

import json
import time
import threading
from functools import lru_cache
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from tools.trading_timeout import BidDispatchExpired, dispatch_lock
from tools.mail_object_reader import (
    _class_instances,
    _read_i32,
    _read_i64,
    _read_ptr,
    scan_in_progress,
)

DATA_COMPONENT_CLASS = "Sining.TradingBankDataComponent"
BUY_ITEM_CLASS = "Sining.TradingBankBuyItemDataComponent"
SELL_ITEM_CLASS = "Sining.TradingBankSellItemDataComponent"
ITEM_CLASS = "Sining.Item"
ITEM_CONFIG_CLASS = "Sining.ItemConfig"
ENTITY_CLASS = "Sining.Entity"
MESSAGE_CLASS = "Sining.TradingBankMessage"

QUALITY_NAMES = {
    0: "全部",
    1: "灰色",
    2: "白色",
    3: "绿色",
    4: "蓝色",
    5: "紫色",
    6: "金色",
    7: "橙色",
    8: "粉色",
    9: "红色",
    10: "彩色",
}
SORT_TYPES = {
    "默认": 0,
    "时间降序": 1,
    "时间升序": 2,
    "价格降序": 3,
    "价格升序": 4,
}
MAX_ALL_PAGES = 50
MAX_PAGE_ITEMS = 200
SEARCH_SETTLE_SECONDS = 0.15
SEARCH_TIMEOUT_SECONDS = 5.0

# 道具交易行一级菜单，按游戏界面顺序排列。
TRADING_ITEM_CATEGORIES = ("书籍", "活动药品", "材料", "门票", "镇魔令", "宝箱", "套装碎片", "灵兽道具")
TRADING_EQUIPMENT_CATEGORIES = ("武器", "防具", "首饰")


def trading_category_names(is_equip: bool) -> tuple[str, ...]:
    return TRADING_EQUIPMENT_CATEGORIES if is_equip else TRADING_ITEM_CATEGORIES


@lru_cache(maxsize=1)
def trading_categories() -> dict[str, tuple[str, ...]]:
    """从游戏物品表读取原生分类标签，允许面板手动输入未列出的标签。"""
    from tools.collection_points import _decode_msg, _entries
    from tools.guaji_items import _resolve_config_dir

    result: dict[str, set[str]] = {}
    try:
        data = (_resolve_config_dir() / "ItemConfigData.bytes").read_bytes()
        for entry in _entries(data):
            fields = {field: value.decode("utf-8", errors="replace")
                      for field, wire, value in _decode_msg(entry, 0, len(entry))
                      if wire == 2 and field in (31, 32)}
            category = fields.get(31, "").strip()
            subcategory = fields.get(32, "").strip()
            if category:
                result.setdefault(category, set())
                if subcategory:
                    result[category].add(subcategory)
    except (OSError, ValueError):
        return {}
    return {key: tuple(sorted(values)) for key, values in result.items()}


@lru_cache(maxsize=1)
def trading_config_categories() -> dict[int, tuple[str, str]]:
    """返回商品配置 ID 对应的交易行分类和职业/子类。"""
    from tools.collection_points import _decode_msg, _entries
    from tools.guaji_items import _resolve_config_dir
    result: dict[int, tuple[str, str]] = {}
    try:
        data = (_resolve_config_dir() / "ItemConfigData.bytes").read_bytes()
        for entry in _entries(data):
            fields = list(_decode_msg(entry, 0, len(entry)))
            values = {field: value for field, wire, value in fields if wire == 0 and field == 1}
            config_id = next(iter(values.values()), 0)
            if not config_id:
                continue
            text = {field: value.decode("utf-8", errors="replace").strip()
                    for field, wire, value in fields if wire == 2 and field in (31, 32)}
            result[int(config_id)] = (text.get(31, ""), text.get(32, ""))
    except (OSError, ValueError, UnicodeError):
        return {}
    return result


@dataclass(frozen=True)
class ClassLayout:
    """运行时类布局：类地址 + 字段偏移（继承字段已合并）。"""

    name: str
    address: int
    offsets: dict[str, int]

    @classmethod
    def from_json(cls, text: str) -> "ClassLayout":
        data = json.loads(text)
        offsets: dict[str, int] = {}
        for row in data.get("fields") or ():
            raw = str(row.get("name") or "")
            offsets[_normalize_field_name(raw)] = int(row.get("offset") or 0)
        return cls(
            name=f"{data.get('namespace') or ''}.{data.get('class') or ''}".strip("."),
            address=int(str(data.get("class_address") or "0"), 0),
            offsets=offsets,
        )

    def field(self, name: str) -> int:
        key = _normalize_field_name(name)
        if key not in self.offsets:
            raise RuntimeError(f"{self.name} 缺少字段 {name}")
        return self.offsets[key]

    def try_field(self, name: str) -> int | None:
        return self.offsets.get(_normalize_field_name(name))


def _read_utf16_string(pm: Any, pointer: int) -> str:
    """直读 IL2CPP managed string；不做 GB18030 修复，避免短物品名被误判。"""
    if pointer < 0x10000:
        return ""
    length = _read_i32(pm, pointer + 0x10)
    if length is None or not 0 <= length <= 256:
        return ""
    try:
        raw = bytes(pm.read_bytes(int(pointer + 0x14), length * 2))
    except Exception:
        return ""
    if len(raw) != length * 2:
        return ""
    value = raw.decode("utf-16le", errors="replace").strip()
    if any(ord(char) < 0x20 and char not in "\t\n\r" for char in value):
        return ""
    return value


def _normalize_field_name(name: str) -> str:
    text = str(name).strip()
    if text.startswith("<"):
        text = text[1:]
    if ">" in text:
        text = text.split(">", 1)[0]
    if text.endswith("k__BackingField"):
        text = text[: -len("k__BackingField")]
    return text


@dataclass(frozen=True)
class TradingListing:
    """交易行一条在售记录。"""

    config_id: int
    name: str
    quality: int
    price: int
    count: int
    total_count: int
    record_id: int
    state: int
    expire_time: int
    average_price: int
    address: int
    max_price: int = 0
    max_remain_time: int = 0
    attributes: tuple[str, ...] = ()
    attributes_readable: bool = False
    version: int | None = None
    price_type: int | None = None
    name_resolved: bool = True
    category: str = ""
    subcategory: str = ""
    # None 表示回包提供了无法识别的封印状态；协议省略默认值 0 时按未封处理。
    sealed: bool | None = None

    @property
    def total_price(self) -> int:
        return int(self.price) * max(1, int(self.count))

    @property
    def quality_name(self) -> str:
        return QUALITY_NAMES.get(int(self.quality), str(self.quality))


@dataclass(frozen=True)
class TradingSellItem:
    """本人交易行挂单（含在售、公示中、下架中）。"""

    record_id: int
    state: int
    pre_put_on_time: int
    price: int
    total_count: int
    config_id: int
    name: str
    address: int

    @property
    def is_delisting(self) -> bool:
        # 下架后游戏将 State 置为 2 且 PrePutOnTime<=0（见 XiaJiaSuccess/RefreshItemState）。
        return self.state == 2 and self.pre_put_on_time <= 0


@dataclass(frozen=True)
class TradingPurchaseReceipt:
    """已关联到单次请求的游戏购买回执；派发结果不能作为回执。"""

    config_id: int
    record_id: int
    requested_count: int
    bought_count: int


class TradingPurchaseRejected(RuntimeError):
    """关联的购买回执明确报告服务端拒绝。"""

    def __init__(self, error_code: int):
        self.error_code = int(error_code)
        super().__init__(f"购买失败，错误码 {self.error_code}")


def correlate_purchase_response(*, request_rpc_id: int, response_rpc_id: int,
                                error_code: int, config_id: int, record_id: int,
                                requested_count: int, buy_count: int) -> TradingPurchaseReceipt:
    """验证捕获到的 RPC 响应；ID 和数量必须来自同一次请求及其响应。"""
    request_rpc_id, response_rpc_id = int(request_rpc_id), int(response_rpc_id)
    config_id, record_id = int(config_id), int(record_id)
    requested_count, buy_count, error_code = int(requested_count), int(buy_count), int(error_code)
    if request_rpc_id <= 0 or response_rpc_id != request_rpc_id:
        raise ValueError("购买回执请求编号不匹配")
    if config_id <= 0 or record_id <= 0 or requested_count <= 0:
        raise ValueError("购买请求信息无效")
    if error_code != 0:
        raise TradingPurchaseRejected(error_code)
    if not 0 <= buy_count <= requested_count:
        raise ValueError("购买回执的成功数量无效")
    return TradingPurchaseReceipt(config_id, record_id, requested_count, buy_count)


@dataclass(frozen=True)
class TradingPurchaseResultView:
    """游戏结果窗口快照；本身不证明与某个后台请求相关。"""

    scene: int
    record_id: int
    name: str
    success: bool
    requested_count: int
    bought_count: int


class TradingReceiptTimeout(TimeoutError):
    """等待购买派发确认或关联回执超时；不代表确认成交。"""


def is_trading_timeout(error: BaseException) -> bool:
    """Include bridge/listener wrappers without guessing from error text."""
    seen = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, TimeoutError):
            return True
        seen.add(id(error))
        error = error.__cause__ or (error.__context__ if not error.__suppress_context__ else None)
    return False


@dataclass(frozen=True)
class TradingPurchasePlan:
    """购买前的金额和商品信息；不发送交易请求。"""

    config_id: int
    record_id: int
    price_type: int
    version: int
    is_equip: bool
    count: int
    price_limit: int
    max_total: int


def prepare_purchase(listing: TradingListing, *, is_equip: bool,
                     count: int, price_limit: int) -> TradingPurchasePlan:
    """将用户输入转为明确的单价上限，检查完整的原生交易标识。"""
    if not listing.name_resolved:
        raise ValueError("商品名称未识别，无法购买")
    count, price_limit = int(count), int(price_limit)
    if not 1 <= count <= 0x7fffffff:
        raise ValueError("购买数量必须在 1 到 2147483647 之间")
    if is_equip and count != 1:
        raise ValueError("装备只能购买单件")
    if not 1 <= price_limit <= 0x7fffffff:
        raise ValueError("价格上限必须在 1 到 2147483647 之间")
    if listing.config_id <= 0 or listing.price_type is None or listing.version is None:
        raise ValueError("商品交易信息不完整，请重新查询")
    if listing.record_id <= 0:
        raise ValueError("商品交易记录无效，请重新查询")
    if is_equip and (listing.price <= 0 or listing.price > price_limit):
        raise ValueError("装备价格高于上限或尚不可用")
    return TradingPurchasePlan(
        config_id=listing.config_id, record_id=listing.record_id,
        price_type=listing.price_type, version=listing.version, is_equip=bool(is_equip),
        count=count, price_limit=price_limit, max_total=count * price_limit,
    )


@dataclass(frozen=True)
class TradingPage:
    page: int
    total_page: int
    listings: tuple[TradingListing, ...]
    component_address: int
    list_address: int = 0
    list_version: int = 0

    @property
    def signature(self) -> tuple[int, int, int, int, int, int]:
        # 使用列表版本检测原地清空/重填，也覆盖空结果；对象地址辅助检测替换。
        first = self.listings[0].address if self.listings else 0
        return (int(self.page), int(self.total_page), first, len(self.listings),
                int(self.list_address), int(self.list_version))


@dataclass(frozen=True)
class TradingAggregate:
    total_page: int
    pages_read: int
    listings: tuple[TradingListing, ...]


class TradingBankReader:
    """读取交易行数据组件；类布局通过 bridge 运行时反射获得。"""

    def __init__(self, pm: Any, bridge: Any) -> None:
        self.pm = pm
        self.bridge = bridge
        self._layouts: dict[str, ClassLayout] = {}
        self._component: int = 0
        self._component_layout: ClassLayout | None = None
        self._buy_layout: ClassLayout | None = None
        self._sell_layout: ClassLayout | None = None
        self._item_layout: ClassLayout | None = None

    # ── 类布局 ────────────────────────────────────────────────

    def layout(self, name: str, *, refresh: bool = False) -> ClassLayout:
        if not refresh and name in self._layouts:
            return self._layouts[name]
        raw = self.bridge.reflect_class(name)
        layout = ClassLayout.from_json(raw)
        if layout.address < 0x10000:
            raise RuntimeError(f"{name} 反射结果没有有效类地址")
        self._layouts[name] = layout
        return layout

    def _data_layout(self) -> ClassLayout:
        return self.layout(DATA_COMPONENT_CLASS)

    def _buy_layout_cached(self) -> ClassLayout:
        if self._buy_layout is None:
            self._buy_layout = self.layout(BUY_ITEM_CLASS)
        return self._buy_layout

    def _sell_layout_cached(self) -> ClassLayout:
        if self._sell_layout is None:
            self._sell_layout = self.layout(SELL_ITEM_CLASS)
        return self._sell_layout

    def _item_layout_cached(self) -> ClassLayout:
        if self._item_layout is None:
            self._item_layout = self.layout(ITEM_CLASS)
        return self._item_layout

    # ── 数据组件定位 ──────────────────────────────────────────

    def component_address(self, *, refresh: bool = False, scene: int = 0) -> int:
        """返回拥有交易行结果的数据组件地址；未找到时返回 0。"""
        layout = self.layout(DATA_COMPONENT_CLASS)
        if (
            not refresh
            and self._component
            and _read_ptr(self.pm, self._component) == layout.address
            and self._component_score(layout, self._component) >= 0
        ):
            return self._component
        if scene:
            try:
                from tools.task_live_reader import find_scene_component
                found = find_scene_component(self.pm, int(scene), DATA_COMPONENT_CLASS)
            except Exception:
                found = 0
            if found and _read_ptr(self.pm, found) == layout.address:
                self._component = int(found)
                self._component_layout = layout
                return self._component
        best = 0
        best_score = -1
        deadline = time.monotonic() + 15.0
        # 先检查热区，之后跳过热区继续推进分片，避免反复命中同一假对象。
        hot = True
        while True:
            hits = _class_instances(self.pm, layout.address, hot_only=True) if hot else _class_instances(
                self.pm, layout.address, skip_hot=True
            )
            for address in hits:
                if _read_ptr(self.pm, address) != layout.address:
                    continue
                score = self._component_score(layout, address)
                if score > best_score:
                    best, best_score = int(address), score
            # 有数据的有效组件优先；空组件需继续搜索其他分片。
            if best_score > 0:
                break
            if not hot and not scan_in_progress(self.pm, layout.address):
                break
            hot = False
            if time.monotonic() >= deadline:
                break
        self._component = best
        self._component_layout = layout if best else None
        return best

    def _component_score(self, layout: ClassLayout, address: int) -> int:
        try:
            page = _read_i32(self.pm, address + layout.field("m_canBuyCurPageIndex"))
            total = _read_i32(self.pm, address + layout.field("m_canBuyTotalPage"))
            container = _read_ptr(self.pm, address + layout.field("m_canBuyItemDataList"))
            size = _read_i32(self.pm, container + 0x18) if container >= 0x10000 else None
            items = _read_ptr(self.pm, container + 0x10) if container >= 0x10000 else 0
            length = _read_i64(self.pm, items + 0x18) if items >= 0x10000 else None
        except Exception:
            return -1
        if (page is None or not 0 <= page <= 9999 or total is None or not 0 <= total <= 9999
                or size is None or not 0 <= size <= MAX_PAGE_ITEMS
                or length is None or not size <= length <= MAX_PAGE_ITEMS):
            return -1
        return int(size)

    # ── 页面读取 ──────────────────────────────────────────────

    def read_page(self, component: int | None = None) -> TradingPage | None:
        address = int(component or self.component_address())
        if not address:
            return None
        layout = self._component_layout or self.layout(DATA_COMPONENT_CLASS)
        if _read_ptr(self.pm, address) != layout.address:
            self._component = 0
            return None
        page = _read_i32(self.pm, address + layout.field("m_canBuyCurPageIndex")) or 0
        total = _read_i32(self.pm, address + layout.field("m_canBuyTotalPage")) or 0
        container = _read_ptr(self.pm, address + layout.field("m_canBuyItemDataList"))
        listings = self._read_list(container)
        return TradingPage(
            page=int(page),
            total_page=int(total),
            listings=tuple(listings),
            component_address=address,
            list_address=int(container),
            list_version=int(_read_i32(self.pm, container + 0x1C) or 0) if container >= 0x10000 else 0,
        )

    def read_item_detail_page(self, component: int | None = None) -> TradingPage | None:
        """读取游戏当前的单商品明细缓存；不代表已发起查询或缓存属于指定商品。"""
        address = int(component or self.component_address())
        if not address:
            return None
        layout = self._component_layout or self.layout(DATA_COMPONENT_CLASS)
        if _read_ptr(self.pm, address) != layout.address:
            self._component = 0
            return None
        page = _read_i32(self.pm, address + layout.field("m_singleBuyItemCurPageIndex")) or 0
        total = _read_i32(self.pm, address + layout.field("m_singleBuyItemTotalPage")) or 0
        container = _read_ptr(self.pm, address + layout.field("m_singleBuyItemInfoList"))
        return TradingPage(
            page=int(page), total_page=int(total), listings=tuple(self._read_list(container)),
            component_address=address, list_address=int(container),
            list_version=int(_read_i32(self.pm, container + 0x1C) or 0) if container >= 0x10000 else 0,
        )

    def read_purchase_result_view(self, address: int) -> TradingPurchaseResultView | None:
        """读取指定购买结果窗口；调用者负责定位窗口及关联请求。"""
        layout = self.layout("Sining.UITradingBankBuyItemResultMainScene")
        if address < 0x10000 or _read_ptr(self.pm, address) != layout.address:
            return None
        try:
            disposed = bytes(self.pm.read_bytes(address + layout.field("IsDisposed"), 1))
        except Exception:
            return None
        if disposed != b"\x00":
            return None
        scene = _read_ptr(self.pm, address + layout.field("scene"))
        record = _read_i64(self.pm, address + layout.field("RecordId"))
        bought = _read_i32(self.pm, address + layout.field("BuySuccessCount"))
        requested = _read_i32(self.pm, address + layout.field("BuyTotalCount"))
        config = _read_ptr(self.pm, address + layout.field("ItemConfig"))
        try:
            result = int.from_bytes(bytes(self.pm.read_bytes(address + layout.field("BuyResult"), 1)), "little")
        except Exception:
            return None
        name = self._read_config_name(config) if config else ""
        if (scene < 0x10000 or record is None or record <= 0 or not name or result not in (0, 1)
                or bought is None or requested is None or not 0 <= bought <= requested or requested <= 0):
            return None
        return TradingPurchaseResultView(scene, record, name, bool(result), requested, bought)

    def _read_list(self, container: int) -> list[TradingListing]:
        if container < 0x10000:
            return []
        items = _read_ptr(self.pm, container + 0x10)
        size = _read_i32(self.pm, container + 0x18)
        if items < 0x10000 or size is None or not 0 <= size <= MAX_PAGE_ITEMS:
            return []
        length = _read_i64(self.pm, items + 0x18)
        if length is None or not 0 <= length <= MAX_PAGE_ITEMS:
            return []
        buy_layout = self._buy_layout_cached()
        rows: list[TradingListing] = []
        for index in range(min(size, length)):
            address = _read_ptr(self.pm, items + 0x20 + index * 8)
            if address < 0x10000 or _read_ptr(self.pm, address) != buy_layout.address:
                continue
            row = self._read_listing(address, buy_layout)
            if row is not None:
                rows.append(row)
        return rows

    def read_own_sell_items(self, *, scene: int = 0) -> list[TradingSellItem]:
        """读取本人挂单列表；需先请求 TradingBankRequestMyselfSellData 刷新。"""
        address = self.component_address(scene=scene)
        if not address:
            return []
        layout = self._component_layout or self.layout(DATA_COMPONENT_CLASS)
        if _read_ptr(self.pm, address) != layout.address:
            self._component = 0
            return []
        container = _read_ptr(self.pm, address + layout.field("m_myselfSellItemDataList"))
        if container < 0x10000:
            return []
        items = _read_ptr(self.pm, container + 0x10)
        size = _read_i32(self.pm, container + 0x18)
        if items < 0x10000 or size is None or not 0 <= size <= MAX_PAGE_ITEMS:
            return []
        length = _read_i64(self.pm, items + 0x18)
        if length is None or not 0 <= length <= MAX_PAGE_ITEMS:
            return []
        sell_layout = self._sell_layout_cached()
        rows: list[TradingSellItem] = []
        for index in range(min(size, length)):
            item_address = _read_ptr(self.pm, items + 0x20 + index * 8)
            if item_address < 0x10000 or _read_ptr(self.pm, item_address) != sell_layout.address:
                continue
            record_id = _read_i64(self.pm, item_address + sell_layout.field("RecordId"))
            if record_id is None or record_id <= 0:
                continue
            state = _read_i32(self.pm, item_address + sell_layout.field("State")) or 0
            pre_put_on_time = self._read_optional_i64(item_address, sell_layout, "PrePutOnTime")
            price = self._read_optional_i32(item_address, sell_layout, "Price")
            total_count = self._read_optional_i32(item_address, sell_layout, "TotalCount")
            config_id, name = 0, ""
            try:
                item = _read_ptr(self.pm, item_address + sell_layout.field("Item"))
                if item >= 0x10000:
                    item_layout = self._item_layout_cached()
                    if _read_ptr(self.pm, item) == item_layout.address:
                        config_id = _read_i32(self.pm, item + item_layout.field("ConfigId")) or 0
                        config = _read_ptr(self.pm, item + item_layout.field("ItemConfig"))
                        if config >= 0x10000:
                            config_layout = self.layout(ITEM_CONFIG_CLASS)
                            if (_read_ptr(self.pm, config) == config_layout.address
                                    and _read_i32(self.pm, config + config_layout.field("Id")) == config_id):
                                name = self._read_config_name(config)
            except (RuntimeError, ValueError, KeyError):
                pass
            rows.append(TradingSellItem(
                record_id=int(record_id), state=int(state),
                pre_put_on_time=int(pre_put_on_time), price=int(price),
                total_count=int(total_count), config_id=int(config_id), name=name,
                address=item_address,
            ))
        return rows

    def _read_optional_i32(self, base: int, layout: ClassLayout, name: str) -> int:
        offset = layout.try_field(name)
        if offset is None:
            return 0
        return int(_read_i32(self.pm, base + offset) or 0)

    def _read_optional_i64(self, base: int, layout: ClassLayout, name: str) -> int:
        offset = layout.try_field(name)
        if offset is None:
            return 0
        return int(_read_i64(self.pm, base + offset) or 0)

    def _read_listing(self, address: int, layout: ClassLayout) -> TradingListing | None:
        item = _read_ptr(self.pm, address + layout.field("Item"))
        price = self._read_optional_i32(address, layout, "Price")
        min_price = self._read_optional_i32(address, layout, "MinPrice")
        max_price = self._read_optional_i32(address, layout, "MaxPrice")
        if price <= 0:
            # 道具页由 SycItem 只写 MinPrice/MaxPrice，Price 保持 0。
            price = min_price
        count = _read_i32(self.pm, address + layout.field("TotalCount"))
        record_id = _read_i64(self.pm, address + layout.field("RecordId"))
        state = _read_i32(self.pm, address + layout.field("State"))
        expire = self._read_optional_i64(address, layout, "ExpireTime")
        max_remain = self._read_optional_i64(address, layout, "MaxRemainTime")
        if expire <= 0:
            expire = self._read_optional_i64(address, layout, "MinRemainTime")
        average = _read_i64(self.pm, address + layout.field("AveragePrice"))
        version_offset = layout.try_field("Version")
        price_type_offset = layout.try_field("PriceType")
        version = _read_i32(self.pm, address + version_offset) if version_offset is not None else None
        price_type = _read_i32(self.pm, address + price_type_offset) if price_type_offset is not None else None
        if count is None or record_id is None:
            return None
        config_id = 0
        quality = 0
        item_count = 0
        name = ""
        if item >= 0x10000:
            item_layout = self._item_layout_cached()
            if _read_ptr(self.pm, item) == item_layout.address:
                config_id = _read_i32(self.pm, item + item_layout.field("ConfigId")) or 0
                quality = _read_i32(self.pm, item + item_layout.field("Quality")) or 0
                item_count = _read_i32(self.pm, item + item_layout.field("Count")) or 0
                config = _read_ptr(self.pm, item + item_layout.field("ItemConfig"))
                if config >= 0x10000:
                    config_layout = self.layout(ITEM_CONFIG_CLASS)
                    if (_read_ptr(self.pm, config) == config_layout.address
                            and _read_i32(self.pm, config + config_layout.field("Id")) == config_id):
                        name = self._read_config_name(config)
        attributes, attributes_readable = self._read_attributes(item) if item >= 0x10000 else ((), False)
        category, subcategory = trading_config_categories().get(int(config_id), ("", ""))
        return TradingListing(
            config_id=int(config_id),
            name=name,
            quality=int(quality),
            price=int(price),
            count=int(item_count or count),
            total_count=int(count),
            record_id=int(record_id),
            state=int(state or 0),
            expire_time=int(expire),
            average_price=int(average or 0),
            address=address, category=category, subcategory=subcategory,
            max_price=int(max_price),
            max_remain_time=int(max_remain),
            attributes=attributes,
            attributes_readable=attributes_readable,
            version=version,
            price_type=price_type,
        )

    def _read_attributes(self, item: int) -> tuple[tuple[str, ...], bool]:
        try:
            item_layout = self._item_layout_cached()
            equip_offset = item_layout.try_field("Equip")
            if equip_offset is None:
                return (), False
            equip = _read_ptr(self.pm, item + equip_offset)
            if equip < 0x10000:
                return (), False
            equip_layout = self.layout("Sining.Equip")
            prop_layout = self.layout("Sining.ItemEquipProperItem")
            config_layout = self.layout("Sining.NumericConfig")
            if _read_ptr(self.pm, equip) != equip_layout.address:
                return (), False
            from tools.bag_preview import _list_pointers
            props = _list_pointers(self.pm, _read_ptr(self.pm, equip + equip_layout.field("ViceProperties")), 64)
            names = []
            for prop in props:
                if _read_ptr(self.pm, prop) != prop_layout.address:
                    return (), False
                config = _read_ptr(self.pm, prop + prop_layout.field("Config"))
                if _read_ptr(self.pm, config) != config_layout.address:
                    return (), False
                name = _read_utf16_string(self.pm, _read_ptr(self.pm, config + config_layout.field("LanguageFlag")))
                if not name:
                    return (), False
                names.append(name)
            return tuple(names), True
        except (RuntimeError, ValueError, KeyError):
            return (), False

    def resolve_config_names(self, wanted: set[int]) -> dict[int, str]:
        """按配置对象的类和 ID 查名称，不依赖会被并发查询覆盖的列表。"""
        wanted = {int(value) for value in wanted if int(value) > 0}
        if not wanted:
            return {}
        # 配置表是游戏自身的完整物品目录，独立于交易行共享查询缓存。
        # 静态字段地址由当前进程反射得到，不能沿用其他进程的地址。
        try:
            from tools.bag_preview import _list_pointers
            data = json.loads(self.bridge.reflect_class("Sining.ItemConfigData"))
            data_class = int(str(data.get("class_address") or "0"), 0)
            fields = data.get("fields") or []
            list_offset = next(int(f["offset"]) for f in fields
                               if _normalize_field_name(f.get("name", "")) == "List" and not f.get("static"))
            layout = self.layout(ITEM_CONFIG_CLASS)
            found, conflicts = {}, set()
            for field in fields:
                if not field.get("static") or field.get("type") != "Sining.ItemConfigData":
                    continue
                static = int(str(field.get("static_address") or "0"), 0)
                instance = _read_ptr(self.pm, static) if static >= 0x10000 else 0
                if instance < 0x10000 or _read_ptr(self.pm, instance) != data_class:
                    continue
                container = _read_ptr(self.pm, instance + list_offset)
                for address in _list_pointers(self.pm, container, 100000):
                    if _read_ptr(self.pm, address) != layout.address:
                        continue
                    config_id = _read_i32(self.pm, address + layout.field("Id"))
                    if config_id not in wanted:
                        continue
                    name = self._read_config_name(address)
                    if not name or _read_ptr(self.pm, address) != layout.address or _read_i32(self.pm, address + layout.field("Id")) != config_id:
                        continue
                    if config_id in found and found[config_id] != name:
                        conflicts.add(config_id)
                    found[config_id] = name
            if wanted.issubset(found) and not conflicts:
                return found
        except Exception:
            # 配置表尚未加载或游戏版本字段变化时，保留原有安全兜底。
            found, conflicts = {}, set()
        # 优先复用游戏已经构造好的列表对象；只按已校验的配置 ID 取名称。
        try:
            page = self.read_page(self._component) if self._component else None
            for row in page.listings if page else ():
                if row.config_id not in wanted or not row.name:
                    continue
                if row.config_id in found and found[row.config_id] != row.name:
                    conflicts.add(row.config_id)
                found[row.config_id] = row.name
        except Exception:
            pass
        if wanted.issubset(found):
            return {key: value for key, value in found.items() if key not in conflicts}
        layout = self.layout(ITEM_CONFIG_CLASS)
        id_offset = layout.field("Id")
        deadline = time.monotonic() + 6.0
        for attempt in range(5):
            # 热区即使命中其他对象，也必须继续扫描其余区域。
            for address in _class_instances(self.pm, layout.address, hot_only=attempt == 0, skip_hot=attempt > 0):
                if _read_ptr(self.pm, address) != layout.address:
                    continue
                config_id = _read_i32(self.pm, address + id_offset)
                if config_id not in wanted:
                    continue
                name = self._read_config_name(address)
                if (not name or _read_ptr(self.pm, address) != layout.address
                        or _read_i32(self.pm, address + id_offset) != config_id):
                    continue
                if config_id in found and found[config_id] != name:
                    conflicts.add(config_id)
                found[config_id] = name
            if wanted.issubset(found) or (attempt > 0 and (time.monotonic() >= deadline
                    or not scan_in_progress(self.pm, layout.address))):
                break
        return {key: value for key, value in found.items() if key not in conflicts}

    def _read_config_name(self, config: int) -> str:
        try:
            layout = self.layout(ITEM_CONFIG_CLASS)
        except Exception:
            return ""
        if _read_ptr(self.pm, config) != layout.address:
            return ""
        pointer = _read_ptr(self.pm, config + layout.field("Name"))
        return _read_utf16_string(self.pm, pointer)


class TradingBankClient:
    """交易行查询封装：搜索、翻页、聚合与选价辅助。"""

    def __init__(
        self,
        pm: Any,
        bridge: Any,
        *,
        scene_provider: Callable[[], int],
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.reader = TradingBankReader(pm, bridge)
        self.pm = pm
        self.bridge = bridge
        self._scene_provider = scene_provider
        self._log = log or (lambda _message: None)
        from tools.trading_rpc_router import TradingRpcRouter
        self._rpc = TradingRpcRouter(bridge)
        self._query_locks = {2_000_186: threading.Lock(), 2_000_187: threading.Lock()}
        # Different tasks may discover a target at the same time.  RPC response
        # correlation stays concurrent, while actual purchase submissions are
        # serialized to avoid conflicting game component writes.
        self._write_lock = threading.Lock()
        self._runtime_names: dict[int, str] = {}
        self._runtime_names_lock = threading.Lock()
        self._item_records: dict[tuple[int, int, str], TradingListing] = {}
        self._item_records_lock = threading.Lock()
        self._item_details: dict[tuple[int, int, str], tuple[tuple[Any, ...], float]] = {}
        self._item_details_lock = threading.Lock()

    def cached_item(self, *, config_id: int, money_type: int, name: str) -> TradingListing | None:
        """同一会话的汇总记录，供已选定商品的扫货复用。"""
        key = (int(config_id), int(money_type), str(name).strip())
        with self._item_records_lock:
            return self._item_records.get(key)

    def cached_item_details(self, *, config_id: int, money_type: int, name: str,
                            max_age: float = 10.0) -> tuple[Any, ...] | None:
        """复用近期明细响应，供转卖取明细基准价；超时则返回 None。"""
        key = (int(config_id), int(money_type), str(name).strip())
        with self._item_details_lock:
            entry = self._item_details.get(key)
        if entry is None or time.monotonic() - entry[1] > max(0.0, float(max_age)):
            return None
        return entry[0]

    def prepare_sweep_capture(self) -> bool:
        return self._rpc.restart_for_sweep()

    def release_sweep_capture(self) -> None:
        self._rpc.release_for_sweep()

    def write_guard(self):
        """Lock only game-side write submission; RPC waits remain concurrent."""
        return self._write_lock

    def close(self):
        self._rpc.close()

    # ── 查询 ──────────────────────────────────────────────────

    def _call_query(self, request_opcode, *args, should_stop=None, **kwargs):
        """同类查询共用一个通道，列表和明细可以各等待一笔回包。"""
        query_lock = self._query_locks[request_opcode]
        while not query_lock.acquire(timeout=0.05):
            if should_stop and should_stop():
                raise InterruptedError("交易行请求已停止")
        try:
            if should_stop and should_stop():
                raise InterruptedError("交易行请求已停止")
            return self._rpc.call(request_opcode, *args, should_stop=should_stop, **kwargs)
        finally:
            query_lock.release()

    def search_item_details_batch(self, requests, *, should_stop=None, raise_managed=False, on_game_thread=True):
        """主线程创建请求，逐笔按 RpcId 读取明细，共享同一个监听器。"""
        from tools.trading_rpc_query import _scalar, parse_detail_response
        scene = int(self._scene_provider() or 0)
        if not scene:
            raise RuntimeError("当前场景地址未就绪")
        if not requests or len(requests) > 16:
            raise ValueError("商品明细批量查询数量无效")
        def query(entry):
            (config, currency), name = entry
            def matches(fields):
                return (_scalar(fields, 1), _scalar(fields, 2), _scalar(fields, 3), _scalar(fields, 4)) == (config, currency, 4, 1)
            try:
                _, body = self._call_query(2_000_187, 10_000_187, matches,
                    lambda: self.bridge.trading_item_detail(scene_address=scene, config_id=config,
                        money_type=currency, sort_type=4, page=1,
                        on_game_thread=on_game_thread), should_stop=should_stop)
            except RuntimeError as exc:
                if raise_managed or "trading detail raised managed exception" not in str(exc):
                    raise
                return (config, currency), None
            return (config, currency), parse_detail_response(body, config_id=config, name=name, money_type=currency)
        results = {}
        for entry in requests.items():
            response_key, rows = query(entry)
            results[response_key] = rows
            if rows is not None:
                (config, currency), name = entry
                cache_key = (int(config), int(currency), str(name).strip())
                with self._item_details_lock:
                    self._item_details[cache_key] = (rows, time.monotonic())
        return results

    def search_item_details(self, *, config_id: int, money_type: int, page: int = 1,
                            timeout: float = SEARCH_TIMEOUT_SECONDS) -> TradingPage:
        """请求单商品明细，等待列表更新；调用方需持有交易行操作锁。"""
        component = self.reader.component_address()
        if not component:
            raise RuntimeError("未找到交易行数据组件；请先打开交易行购买界面")
        scene = int(self._scene_provider() or 0)
        if not scene:
            raise RuntimeError("当前场景地址未就绪")
        before = self.reader.read_item_detail_page(component)
        self.bridge.trading_item_detail(scene_address=scene, config_id=config_id,
                                        money_type=money_type, sort_type=4, page=page, on_game_thread=True)
        started = time.monotonic()
        signature = None
        stable_since = 0.0
        while time.monotonic() - started < max(0.5, float(timeout)):
            time.sleep(0.05)
            current = self.reader.read_item_detail_page(component)
            if current is None or current.page != page:
                continue
            if before is not None and current.signature == before.signature:
                signature = None
                continue
            if current.signature != signature:
                signature, stable_since = current.signature, time.monotonic()
                continue
            if time.monotonic() - stable_since >= SEARCH_SETTLE_SECONDS:
                if any(row.config_id != int(config_id) or row.price_type != int(money_type)
                       for row in current.listings):
                    raise RuntimeError("商品明细与查询条件不一致，请重新查询")
                return current
        raise TimeoutError("等待商品明细响应超时；请确认交易行已初始化")

    def buy(self, listing: TradingListing, *, is_equip: bool, count: int,
            price_limit: int, dispatch_deadline: float | None = None) -> TradingPurchasePlan:
        plan = prepare_purchase(listing, is_equip=is_equip, count=count, price_limit=price_limit)
        scene = int(self._scene_provider() or 0)
        if not scene:
            raise RuntimeError("场景未就绪")
        try:
            with dispatch_lock(self._write_lock, dispatch_deadline):
                self.bridge.trading_buy(scene_address=scene, record_id=plan.record_id,
                                        config_id=plan.config_id, count=plan.count,
                                        version=plan.version,
                                        price=listing.price if is_equip else plan.price_limit,
                                        money_type=plan.price_type, remain_time=0,
                                        is_equip=is_equip,
                                        **({'dispatch_deadline': dispatch_deadline} if dispatch_deadline is not None else {}))
        except BidDispatchExpired:
            raise
        except TimeoutError as exc:
            raise RuntimeError("购买请求状态未知，请先到游戏内核对，勿重复提交") from exc
        return plan

    def buy_confirmed(self, listing: TradingListing, *, is_equip: bool, count: int,
                      price_limit: int, timeout: float = 5.0,
                      dispatch_deadline: float | None = None) -> TradingPurchaseReceipt:
        """通过共享监听器把购买请求与对应回执关联。"""
        return self._buy_confirmed(
            listing, is_equip=is_equip, count=count,
            price_limit=price_limit, timeout=timeout, dispatch_deadline=dispatch_deadline)

    def _buy_confirmed(self, listing: TradingListing, *, is_equip: bool, count: int,
                       price_limit: int, timeout: float, dispatch_deadline: float | None = None) -> TradingPurchaseReceipt:
        from tools.trading_rpc_query import _decode, _scalar
        plan = prepare_purchase(listing, is_equip=is_equip, count=count, price_limit=price_limit)
        price = listing.price if is_equip else plan.price_limit
        def matches(fields):
            return tuple(_scalar(fields, i) for i in range(1, 7)) == (
                plan.record_id, plan.config_id, plan.count, plan.version, price, plan.price_type)
        try:
            key, body = self._rpc.call(2_000_185, 10_000_185, matches,
                lambda: self.buy(listing, is_equip=is_equip, count=count, price_limit=price_limit,
                                 dispatch_deadline=dispatch_deadline),
                timeout=timeout, dispatch_deadline=dispatch_deadline)
        except BidDispatchExpired:
            raise
        except Exception as exc:
            if is_trading_timeout(exc):
                raise TradingReceiptTimeout(str(exc)) from exc
            raise
        fields = _decode(body)
        return correlate_purchase_response(
            request_rpc_id=key[2], response_rpc_id=_scalar(fields, 91),
            error_code=_scalar(fields, 92), config_id=plan.config_id,
            record_id=plan.record_id, requested_count=plan.count, buy_count=_scalar(fields, 2))

    def search(
        self,
        *,
        keyword: str = "",
        attribute: str = "",
        labels: tuple[str, str, str] = ("全部", "全部", "全部"),
        is_equip: bool = False,
        quality: int = 0,
        page: int = 1,
        sort_type: int = 0,
        timeout: float = SEARCH_TIMEOUT_SECONDS,
        should_stop: Callable[[], bool] | None = None,
        on_game_thread: bool = True,
    ) -> TradingPage:
        from tools.trading_rpc_query import _scalar, parse_search_response, trading_catalog
        scene = int(self._scene_provider() or 0)
        if not scene:
            raise RuntimeError("当前场景地址未就绪")
        labels = tuple(str(v or "全部") for v in labels)
        def string(fields, index):
            values = fields.get(index, [])
            if not values:
                return ""
            if len(values) != 1 or values[0][0] != 2:
                raise ValueError("交易行查询字段无效")
            return values[0][1].decode("utf-8")
        def matches(fields):
            return (string(fields, 1), string(fields, 2),
                    tuple(string(fields, n) for n in (3, 4, 5)),
                    _scalar(fields, 6), _scalar(fields, 7), _scalar(fields, 8), bool(_scalar(fields, 9))) == (
                        keyword, attribute, labels, quality, page, sort_type, bool(is_equip))
        _, body = self._call_query(2_000_186, 10_000_186, matches,
            lambda: self.bridge.trading_search(scene_address=scene, keyword=keyword,
                attribute=attribute, labels=labels, quality=quality, page=page,
                sort_type=sort_type, is_equip=is_equip,
                on_game_thread=on_game_thread), timeout=timeout, should_stop=should_stop)
        names, properties = trading_catalog()
        with self._runtime_names_lock:
            available_names = {**names, **self._runtime_names}
        result = parse_search_response(body, page=page, names=available_names, properties=properties)
        missing = {row.config_id for row in result.listings if not row.name_resolved}
        if missing:
            try:
                with self._runtime_names_lock:
                    missing.difference_update(self._runtime_names)
                    if missing:
                        self._runtime_names.update(self.reader.resolve_config_names(missing))
                    available_names = {**names, **self._runtime_names}
                result = parse_search_response(body, page=page,
                    names=available_names, properties=properties)
            except Exception as exc:
                self._log(f"商品名称读取失败：{type(exc).__name__}: {exc}")
                # 配置未加载或不可读时保留不可交易的未知占位。
        if not is_equip:
            rows = {}
            for row in result.listings:
                if not row.name_resolved or row.record_id <= 0 or row.version is None or row.price_type is None:
                    continue
                key = (row.config_id, row.price_type, row.name.strip())
                if key in rows:
                    rows[key] = None
                else:
                    rows[key] = row
            with self._item_records_lock:
                for key, row in rows.items():
                    if row is None:
                        self._item_records.pop(key, None)
                    else:
                        self._item_records[key] = row
        return result

    def search_all(
        self,
        *,
        keyword: str = "",
        attribute: str = "",
        labels: tuple[str, str, str] = ("全部", "全部", "全部"),
        is_equip: bool = False,
        quality: int = 0,
        sort_type: int = 0,
        max_pages: int = MAX_ALL_PAGES,
        on_page: Callable[[int, int, TradingPage], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> TradingAggregate:
        first = self.search(
            keyword=keyword,
            attribute=attribute,
            labels=labels,
            is_equip=is_equip,
            quality=quality,
            page=1,
            sort_type=sort_type,
            should_stop=should_stop,
        )
        total = max(1, int(first.total_page))
        limit = max(1, min(total, int(max_pages)))
        pages: list[TradingPage] = [first]
        if on_page is not None:
            on_page(1, limit, first)
        for index in range(2, limit + 1):
            if should_stop is not None and should_stop():
                break
            page = self.search(
                keyword=keyword,
                attribute=attribute,
                labels=labels,
                is_equip=is_equip,
                quality=quality,
                page=index,
                sort_type=sort_type,
                should_stop=should_stop,
            )
            pages.append(page)
            if on_page is not None:
                on_page(index, limit, page)
        merged: dict[int, TradingListing] = {}
        for page in pages:
            for row in page.listings:
                merged.setdefault(int(row.record_id), row)
        return TradingAggregate(
            total_page=total,
            pages_read=len(pages),
            listings=tuple(merged.values()),
        )


# ── 选价辅助 ─────────────────────────────────────────────────


def cheapest(listings: Iterable[TradingListing]) -> TradingListing | None:
    rows = [row for row in listings if int(row.price) > 0]
    if not rows:
        return None
    return min(rows, key=lambda row: (int(row.price), -int(row.count), int(row.record_id)))


def filter_listings(
    listings: Iterable[TradingListing],
    *,
    max_price: int | None = None,
    below_average: bool = False,
) -> list[TradingListing]:
    rows = list(listings)
    if max_price is not None:
        rows = [row for row in rows if int(row.price) <= int(max_price)]
    if below_average:
        rows = [
            row
            for row in rows
            if int(row.average_price) > 0 and int(row.price) <= int(row.average_price)
        ]
    return rows


def summarize(listings: Iterable[TradingListing]) -> dict[str, Any]:
    rows = [row for row in listings if int(row.price) > 0]
    prices = [int(row.price) for row in rows]
    if not prices:
        return {"count": 0, "min_price": None, "max_price": None, "average_price": None}
    return {
        "count": len(prices),
        "min_price": min(prices),
        "max_price": max(prices),
        "average_price": sum(prices) / len(prices),
    }


def format_remaining(expire_time: int, *, now_ms: int | None = None) -> str:
    """把服务端毫秒时间戳格式化成“x天x时”剩余时间。"""
    if int(expire_time) <= 0:
        return "--"
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    remain = int(expire_time) - now
    if remain <= 0:
        return "已到期"
    minutes = remain // 60000
    days, rest = divmod(minutes, 1440)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days}天{hours}时"
    if hours:
        return f"{hours}时{minutes}分"
    return f"{minutes}分"
