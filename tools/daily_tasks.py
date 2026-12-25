# -*- coding: utf-8 -*-
"""每日聚合任务调度。游戏交互必须由实机验证后的适配器提供。"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from common.paths import local_root

TASKS = {"guild": "每日帮会任务", "battle": "战令使者购买",
         "privilege_claim": "特权卡每日领取及邮件", "privilege": "积分券兑换"}
DEFAULT_SELECTED = {key: key != "battle" for key in TASKS}
GUILD_TYPES = ("收集资源", "拜访名士")
SETTINGS_PATH = local_root(Path(__file__).resolve().parents[1]) / "runtime" / "reports" / "daily_task_settings.json"
CITY_ID = 108


class WaitForCity(Exception):
    pass


def load_settings(path: Path = SETTINGS_PATH) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    selected = data.get("selected")
    selected = selected if isinstance(selected, dict) else {}
    guild = data.get("guild_type")
    battle = data.get("battle_items")
    battle = battle if isinstance(battle, dict) else {}
    privilege = data.get("privilege_items")
    privilege = privilege if isinstance(privilege, dict) else {}
    return {"selected": {key: selected.get(key) if isinstance(selected.get(key), bool) else DEFAULT_SELECTED[key]
                         for key in TASKS},
            "guild_type": guild if guild in GUILD_TYPES else GUILD_TYPES[0],
            "battle_items": {str(k): v for k, v in battle.items() if str(k).isdigit()
                             and isinstance(v, int) and not isinstance(v, bool) and 0 < v <= 10000},
            "privilege_items": {str(k): v for k, v in privilege.items() if str(k).isdigit()
                                and isinstance(v, int) and not isinstance(v, bool) and 0 < v <= 10000}}


def save_settings(settings: dict[str, Any], path: Path = SETTINGS_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


class UnverifiedActions:
    """禁用尚未验证的交互，绝不发送猜测的购买或领取请求。"""

    def guild(self, category: str) -> None:
        raise RuntimeError("收集资源接取结果和进行中状态的回读尚未验证；请手动处理帮会任务")

    def battle(self) -> None:
        raise RuntimeError("自动兑换接口和结果回读尚未验证，暂不执行兑换")

    def privilege(self) -> None:
        raise RuntimeError("特权卡领取接口尚未实机验证；积分兑换商品列表尚未验证")

    def privilege_claim(self) -> None:
        raise RuntimeError("特权卡领取及邮件一键领取尚未完成实机验证，请手动领取")


class DailyGameActions(UnverifiedActions):
    """每日任务的游戏交互。"""

    def __init__(self, *, pm: Any, bridge: Any, scene_provider: Callable[[], int],
                 stop: threading.Event, log: Callable[[str], None],
                 battle_items: dict[str, int] | None = None,
                 privilege_items: dict[str, int] | None = None,
                 history: Any = None, identity: Callable[[], str] | None = None,
                 map_id: Callable[[], int] | None = None) -> None:
        self.pm, self.bridge, self.scene_provider = pm, bridge, scene_provider
        self.stop, self.log = stop, log
        self.battle_items, self.map_id = dict(battle_items or {}), map_id or (lambda: 0)
        self._battle_dispatched: set[str] = set()
        self._battle_uncertain = False
        self.privilege_items = dict(privilege_items or {})
        self._privilege_dispatched: set[str] = set()
        self._privilege_uncertain = False
        self._privilege_claim_attempted: set[int] = set()
        self._reader: Any = None
        self.history, self.identity = history, identity

    def privilege_claim(self) -> str:
        from tools.mail_daily import read_mail_states, claim_all
        from tools.privilege_daily import load_privilege_cards, PrivilegeStateReader
        scene = int(self.scene_provider() or 0)
        if not scene:
            raise RuntimeError("游戏场景未就绪")
        cards = load_privilege_cards()
        reader = PrivilegeStateReader(self.pm, self.bridge, scene)

        def read_card():
            if self.stop.is_set():
                raise RuntimeError("已停止")
            if int(self.scene_provider() or 0) != scene:
                raise RuntimeError("场景已变化，请重新执行")
            return reader.read()

        def read():
            if int(self.scene_provider() or 0) != scene:
                raise RuntimeError("场景已变化，请重新执行")
            return read_mail_states(self.pm, self.bridge, scene)
        new_mail_ids = set()
        claimed = []
        for card in cards:
            active, gotten = read_card()
            if active != card.config_id:
                self.log(f"{card.name}：未生效，跳过每日领取")
                continue
            if gotten[card.slot]:
                self.log(f"{card.name}：今日已领取")
                continue
            config = card.config_id
            if config in self._privilege_claim_attempted:
                raise RuntimeError(f"上次{card.name}领取结果不明，请检查游戏；不会自动重试")
            before = read()
            self._privilege_claim_attempted.add(config)
            try:
                response = json.loads(self.bridge.privilege_claim_once(scene_address=scene, config_id=config))
                if response.get('state') != 'dispatched':
                    raise ValueError('请求未确认派发')
            except Exception as exc:
                raise RuntimeError(f"特权领取结果不明，请检查游戏后再操作：{exc}") from exc
            self.log(f"{card.name}：已发送每日领取请求，等待状态及奖励邮件")
            for _ in range(100):
                if self.stop.wait(0.2):
                    raise RuntimeError("已停止；请检查特权领取和邮件状态")
                current = read()
                new_ids = set(current) - set(before)
                active, gotten = read_card()
                if active != config:
                    raise RuntimeError("特权卡生效状态已变化，请检查游戏；不会自动重试")
                if gotten[card.slot] and new_ids:
                    new_mail_ids.update(mail_id for mail_id in new_ids if current[mail_id] in (1, 3))
                    claimed.append(card.name)
                    self.log(f"{card.name}：每日领取已确认")
                    break
            else:
                raise RuntimeError(f"{card.name}领取或奖励邮件未确认，请检查游戏；不会自动重试")
        read_card()
        self.log("两处特权每日领取已检查，开始领取邮箱附件")
        count = claim_all(read=read,
                          claim=lambda mail_id: self.bridge.claim_mail(scene_address=scene, mail_id=mail_id, concurrency=1),
                          wait=self.stop.wait, log=self.log)
        if any(read().get(mail_id) != 4 for mail_id in new_mail_ids):
            raise RuntimeError("新邮件附件领取状态未确认，请检查邮箱")
        detail = f"已领取{'、'.join(claimed)}" if claimed else "两处特权每日领取已检查"
        return f"{detail}；邮箱附件领取 {count} 封"

    def _prepare_exchange(self, shop: str, key: str, qty: int) -> tuple[int, str | None, int]:
        if self.history is None:
            return qty, None, 0
        role = self.identity()
        sent, pending = self.history.get(role, shop, key)
        if pending:
            if self.pm is not None and self.bridge is not None:
                # 背包可读时不再用“待核实”永久卡住：本轮按实际到账重新核对。
                self.log(f"上次兑换结果未确认，本次重新核对：{shop}/{key}")
                self.history.set(role, shop, key, sent=sent, pending=False)
            else:
                raise RuntimeError("上次兑换结果不明，请检查游戏；不会自动重试")
        remaining = max(0, qty - sent)
        if remaining:
            self.history.set(role, shop, key, sent=sent, pending=True)
        return remaining, role, sent

    def _finish_exchange(self, role: str | None, shop: str, key: str, sent: int, qty: int) -> None:
        if role is not None:
            self.history.set(role, shop, key, sent=sent + qty, pending=False)

    def _bag_reader(self) -> Any:
        if self._reader is None:
            from tools.bag_preview import BagReader
            self._reader = BagReader(self.pm, self.bridge)
        return self._reader

    def _item_count(self, scene: int, item_id: Any) -> int | None:
        """读背包里该道具的总数量；背包不可读时返回 None。"""
        if self.pm is None or self.bridge is None or not scene or not item_id:
            return None
        try:
            from tools.bag_preview import read_bag_inventory
            rows = read_bag_inventory(self.pm, self.bridge, int(scene), reader=self._bag_reader())
            return sum(int(row.get("count") or 0) for row in rows
                       if int(row.get("config_id") or 0) == int(item_id))
        except Exception:  # noqa: BLE001 — 背包不可读时退回旧逻辑
            self._reader = None
            return None

    def _confirm_delta(self, scene: int, item_id: Any, baseline: int | None, expected: int,
                       item_count: Any = 1, timeout: float = 4.0) -> int | None:
        """等待并读出背包实际到账的兑换次数；读不到背包时返回 None。"""
        if baseline is None:
            return None
        per_exchange = max(1, int(item_count or 1))
        deadline = time.monotonic() + timeout
        delta, changed_at = 0, time.monotonic()
        while True:
            current = self._item_count(scene, item_id)
            now = time.monotonic()
            if current is not None:
                latest = max(0, (current - baseline) // per_exchange)
                if latest != delta:
                    delta, changed_at = latest, now
                if delta >= expected:
                    return delta
            # 到账数量已经稳定一小段时间仍不足，说明服务端只发了这么多或已到限购。
            if self.stop.is_set() or now >= deadline or (delta > 0 and now - changed_at >= 0.6):
                return delta
            self.stop.wait(0.2)

    def privilege(self) -> str:
        from tools.privilege_catalog import load_privilege_catalog
        if self._privilege_uncertain:
            raise RuntimeError("上次积分券兑换结果不明，请检查游戏；不会自动重试")
        if not self.privilege_items:
            raise RuntimeError("尚未配置积分券兑换商品和数量")
        catalog = {str(row['id']): row for row in load_privilege_catalog()}
        for key, qty in self.privilege_items.items():
            row = catalog.get(str(key))
            if not row or isinstance(qty, bool) or not isinstance(qty, int) or not 1 <= qty <= row['limit']:
                raise RuntimeError(f"积分券商品配置无效：{key}")
        for row in catalog.values():
            key = str(row['id'])
            if key not in self.privilege_items or key in self._privilege_dispatched:
                continue
            if self.stop.is_set():
                raise RuntimeError("已停止")
            scene = int(self.scene_provider() or 0)
            if not scene:
                raise RuntimeError("游戏场景未就绪")
            qty = self.privilege_items[key]
            qty, role, sent = self._prepare_exchange("privilege", key, qty)
            if not qty:
                self.log(f"积分券兑换：{row['name']} 今日已发送 {sent} 次，跳过")
                continue
            self._privilege_dispatched.add(key)
            remaining, deliverable, verified, last_error = qty, 0, False, ""
            for _attempt in range(3):
                if self.stop.is_set():
                    raise RuntimeError("已停止")
                scene = int(self.scene_provider() or 0)
                if not scene:
                    raise RuntimeError("游戏场景未就绪")
                item_id = row.get('item_id')
                baseline = self._item_count(scene, item_id)
                if role is not None:
                    self.history.set(role, "privilege", key, sent=sent, pending=True)
                error = None
                try:
                    result = json.loads(self.bridge.privilege_synthesis(scene_address=scene,
                                                config_id=row['id'], count=remaining))
                    if result.get('state') != 'dispatched':
                        error = f"请求未确认派发（{result.get('state')}）"
                except Exception as exc:  # noqa: BLE001 — 先核对背包，确认是否已经到账
                    error = str(exc)
                delta = self._confirm_delta(scene, item_id, baseline, remaining, row.get('item_count', 1))
                if delta is None:
                    # 背包不可读：沿用保守策略，结果不明时保留待核实、不重发。
                    if error is None:
                        if role is not None:
                            self.history.set(role, "privilege", key, sent=sent + remaining, pending=False)
                        sent += remaining
                        deliverable += remaining
                        remaining = 0
                        break
                    self._privilege_uncertain = True
                    raise RuntimeError(f"{row['name']} 请求结果不明，请检查游戏后再操作：{error}")
                verified = True
                if role is not None:
                    self.history.set(role, "privilege", key, sent=sent + delta, pending=False)
                if delta:
                    sent += delta
                    deliverable += delta
                    remaining -= delta
                if remaining <= 0:
                    break
                if not delta:
                    last_error = error or "背包未检测到到账（可能已到限购或积分券不足）"
                    break
            if remaining > 0:
                if deliverable:
                    self.log(f"积分券兑换：{row['name']} 实际到账 {deliverable} 个，"
                             f"剩余 {remaining} 个未到账：{last_error}")
                else:
                    raise RuntimeError(f"{row['name']} 兑换未生效：{last_error}")
            elif verified:
                self.log(f"积分券兑换：{row['name']} 已到账 {deliverable} 个，消耗绑定积分券")
            else:
                self.log(f"积分券兑换：已发送 {row['name']} × {deliverable}，消耗绑定积分券；结果请查看游戏")
        return "兑换请求已发送，结果请查看游戏"

    def battle(self) -> str:
        from tools.battle_catalog import load_battle_catalog
        if self._battle_uncertain:
            raise RuntimeError("上次兑换结果不明，请先检查游戏；不会自动重试")
        if not self.battle_items:
            raise RuntimeError("尚未配置战令兑换商品和数量")
        catalog = {str(row['id']): row for row in load_battle_catalog()}
        for key, qty in self.battle_items.items():
            row = catalog.get(str(key))
            if not row or isinstance(qty, bool) or not isinstance(qty, int) or not 1 <= qty <= row['limit']:
                raise RuntimeError(f"战令商品配置无效：{key}")
        for row in catalog.values():
            key = str(row['id'])
            if key not in self.battle_items or key in self._battle_dispatched:
                continue
            if self.stop.is_set():
                raise RuntimeError("已停止")
            scene = int(self.scene_provider() or 0)
            if not scene:
                raise RuntimeError("游戏场景未就绪")
            qty = self.battle_items[key]
            qty, role, sent = self._prepare_exchange("battle", key, qty)
            if not qty:
                self.log(f"战令兑换：{row['name']} 今日已发送 {sent} 次，跳过")
                continue
            # Mark before invoking: timeouts and exceptions can occur after sending.
            self._battle_dispatched.add(key)
            try:
                result = json.loads(self.bridge.battle_synthesis(scene_address=scene,
                                            config_id=row['id'], count=qty))
            except Exception as exc:
                self._battle_uncertain = True
                raise RuntimeError(f"{row['name']} 请求结果不明，请检查游戏后再操作：{exc}") from exc
            if result.get('state') != 'dispatched':
                self._battle_uncertain = True
                raise RuntimeError(f"{row['name']} 请求结果不明，请检查游戏后再操作")
            self._finish_exchange(role, "battle", key, sent, qty)
            self.log(f"战令兑换：已发送 {row['name']} × {qty}，消耗绑定战令券；结果请查看游戏")
        return "兑换请求已发送，结果请查看游戏"

    def guild(self, category: str) -> str | None:
        if category == "拜访名士":
            from tools.gang_visit_runner import run_visit_tasks
            return run_visit_tasks(pm=self.pm, bridge=self.bridge,
                                   scene_provider=self.scene_provider, map_id=self.map_id,
                                   stop=self.stop, log=self.log)
        if category != "收集资源":
            raise ValueError(f"不支持的帮会任务类型：{category}")
        from tools.gang_resource_runner import run_resource_tasks
        from tools.gang_task_state import read_gang_task_state, refresh_gang_task_state
        from tools.task_live_reader import layout_from_reflection
        layout = layout_from_reflection(self.bridge.task_reflect())
        reflection = self.bridge.reflect_class("Sining.TaskDataComponent")
        component = 0
        scene = int(self.scene_provider() or 0)
        if not scene:
            raise RuntimeError("游戏场景未就绪，无法读取帮会任务")

        def read() -> dict[str, int]:
            nonlocal component
            if int(self.scene_provider() or 0) != scene:
                raise RuntimeError("游戏场景发生变化，请重新启动每日任务")
            result = read_gang_task_state(self.pm, scene, layout, reflection, component)
            component = result["component"]
            return result

        def receive() -> Any:
            return json.loads(self.bridge.gang_resource_receive(scene_address=scene))

        self.log("正在后台刷新帮会任务信息")
        refresh_gang_task_state(bridge=self.bridge, scene=scene, read_state=read, wait=self.stop.wait)
        run_resource_tasks(read_state=read, receive=receive, wait=self.stop.wait, log=self.log)


class DailyTaskRunner:
    def __init__(self, settings: dict[str, Any], map_id: Callable[[], int],
                 publish: Callable[[dict[str, Any]], None], *, actions: Any = None,
                 interval: float = 2.0) -> None:
        self.settings = settings
        self.map_id = map_id
        self.publish = publish
        self.actions = actions or UnverifiedActions()
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="daily-tasks", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=3)

    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def _run(self) -> None:
        from tools.gang_task_state import GangCaptureBusy
        pending = [key for key in TASKS if self.settings["selected"].get(key)]
        try:
            while pending and not self.stop_event.is_set():
                for key in pending[:]:
                    if self.stop_event.is_set():
                        break
                    self.publish({"key": key, "status": "运行中", "detail": ""})
                    try:
                        detail = ""
                        if key == "guild":
                            detail = self.actions.guild(self.settings["guild_type"]) or ""
                        else:
                            detail = getattr(self.actions, key)()
                    except WaitForCity:
                        detail = ("等待进入拜访任务地图" if key == "guild"
                                  and self.settings.get("guild_type") == "拜访名士"
                                  else "等待返回无双城")
                        self.publish({"key": key, "status": "挂起", "detail": detail})
                        continue
                    except GangCaptureBusy as exc:
                        self.publish({"key": key, "status": "跳过", "detail": str(exc)})
                    except Exception as exc:
                        self.publish({"key": key, "status": "失败", "detail": str(exc)})
                    else:
                        self.publish({"key": key, "status": "完成", "detail": detail or ""})
                    pending.remove(key)
                if pending:
                    self.stop_event.wait(self.interval)
        finally:
            for key in pending:
                self.publish({"key": key, "status": "已停止", "detail": ""})
            self.publish({"finished": True})
