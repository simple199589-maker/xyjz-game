# -*- coding: utf-8 -*-
"""任务调度：按顺序自动切换副本、挂机、扫货等能力。

只负责「哪一步该开始、什么时候结束、下一项是什么」，真正的启停由面板
适配器执行；因此可以离线测试，也不依赖 tkinter。

调度由微信指令编排，例如「副本刷到没票就开挂机」「挂机到5点就开始刷本」。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = local_root(ROOT) / "runtime" / "task_schedule.json"

TASK_NAMES = {
    "dungeon": "副本",
    "farm": "普通挂机",
    "range_farm": "范围挂机",
    "trade_sweep": "扫货",
    "task": "自动任务",
}
# 模型可能直接给中文任务名，统一归一化。
TASK_ALIASES = {
    "副本": "dungeon", "刷本": "dungeon", "下本": "dungeon",
    "挂机": "farm", "打怪": "farm", "刷怪": "farm", "普通挂机": "farm",
    "范围挂机": "range_farm", "巡图": "range_farm",
    "扫货": "trade_sweep", "收购": "trade_sweep",
    "任务": "task", "自动任务": "task",
}

STOP_NATURAL = "natural"   # 任务自己结束（副本没票、扫货跑完）
STOP_CLOCK = "clock"       # 到某个钟点（HH:MM）
STOP_MINUTES = "minutes"   # 跑满 N 分钟
STOP_MANUAL = "manual"     # 一直跑，等指令
STOP_ALIASES = {
    "natural": STOP_NATURAL, "no_ticket": STOP_NATURAL, "tickets_out": STOP_NATURAL,
    "end": STOP_NATURAL, "empty": STOP_NATURAL, "没票": STOP_NATURAL,
    "clock": STOP_CLOCK, "time": STOP_CLOCK, "at": STOP_CLOCK, "到点": STOP_CLOCK,
    "minutes": STOP_MINUTES, "duration": STOP_MINUTES, "分钟": STOP_MINUTES,
    "manual": STOP_MANUAL, "keep": STOP_MANUAL, "手动": STOP_MANUAL,
}
# 触发后迟迟没有真正跑起来（副本进门、客户端连接等）：不能一直卡在这一步。
START_TIMEOUT = 30.0


def normalize_task(value: Any) -> str:
    task = str(value or "").strip().lower()
    return TASK_ALIASES.get(task, task)


def normalize_stop(value: Any) -> str:
    return STOP_ALIASES.get(str(value or "").strip().lower(), STOP_MANUAL)


def normalize_clock(value: Any) -> str:
    """把 ``5``、``5点``、``05:30``、``下午5点`` 统一成 ``HH:MM``。"""
    text = str(value or "").strip()
    if not text:
        return ""
    text = text.replace("：", ":")
    text = text.replace("点", ":").replace("时", ":")
    hour_text, _, rest = text.partition(":")
    digits = "".join(char for char in hour_text if char.isdigit())
    if not digits:
        return ""
    hour = int(digits)
    minute = 0
    minute_digits = "".join(char for char in rest if char.isdigit())
    if minute_digits:
        minute = int(minute_digits)
    if any(word in str(value) for word in ("下午", "晚上", "傍晚")) and hour < 12:
        hour += 12
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return ""
    return f"{hour:02d}:{minute:02d}"


def clock_deadline(at: str, now: float) -> float:
    """``HH:MM`` 对应的下一次时间戳；已经过点就是明天。"""
    normalized = normalize_clock(at)
    if not normalized:
        return 0.0
    hour, minute = (int(part) for part in normalized.split(":"))
    moment = datetime.fromtimestamp(now).replace(
        hour=hour, minute=minute, second=0, microsecond=0)
    deadline = moment.timestamp()
    if deadline <= now:
        deadline = (moment + timedelta(days=1)).timestamp()
    return deadline


@dataclass
class Step:
    task: str
    stop: str = STOP_MANUAL
    at: str = ""
    minutes: float = 0.0
    also: tuple[str, ...] = ()

    @property
    def tasks(self) -> tuple[str, ...]:
        """一步可以同时开多个开关型任务，例如「挂机+扫货」。"""
        return (self.task, *self.also)

    def name(self) -> str:
        return "+".join(TASK_NAMES.get(task, task) for task in self.tasks)

    def describe(self, brief: bool = False) -> str:
        name = self.name()
        if self.stop == STOP_CLOCK and self.at:
            return f"{name}（到 {self.at}）"
        if self.stop == STOP_MINUTES and self.minutes > 0:
            if brief:
                return f"{name}（{self.minutes:g} 分钟）"
            return f"{name}（跑满 {self.minutes:g} 分钟）"
        if brief:
            return name
        if self.stop == STOP_NATURAL:
            return f"{name}（结束/没票就换下一项）"
        return f"{name}（一直跑）"

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"tasks": list(self.tasks), "stop": self.stop}
        if self.at:
            data["at"] = self.at
        if self.minutes:
            data["minutes"] = self.minutes
        return data


def _step_tasks(item: dict) -> list[str]:
    """取一步里的任务：兼容 ``task`` 单值和 ``tasks`` 多值。"""
    raw = item.get("tasks")
    if not isinstance(raw, list):
        raw = [item.get("task")]
    tasks: list[str] = []
    for value in raw:
        task = normalize_task(value)
        if task in TASK_NAMES and task not in tasks:
            tasks.append(task)
    # 副本会独占操作，不能和挂机/扫货同时开。
    if "dungeon" in tasks:
        return ["dungeon"]
    return tasks


def parse_steps(raw: Any) -> list[Step]:
    """校验模型/规则给出的步骤；不认识的步骤直接丢掉。"""
    if isinstance(raw, dict):
        raw = raw.get("steps")
    if not isinstance(raw, list):
        return []
    steps: list[Step] = []
    for item in raw[:10]:
        if not isinstance(item, dict):
            continue
        tasks = _step_tasks(item)
        if not tasks:
            continue
        stop = normalize_stop(item.get("stop"))
        at = normalize_clock(item.get("at") or item.get("time") or "")
        try:
            minutes = float(item.get("minutes") or 0.0)
        except (TypeError, ValueError):
            minutes = 0.0
        if stop == STOP_CLOCK and not at:
            stop = STOP_MANUAL
        if stop == STOP_MINUTES and minutes <= 0:
            stop = STOP_MANUAL
        steps.append(Step(tasks[0], stop, at, minutes, tuple(tasks[1:])))
    return steps


def describe_steps(steps: list[Step], brief: bool = False) -> str:
    return (" → ".join(step.describe(brief) for step in steps)
            if steps else "无")


@dataclass
class TaskSchedule:
    steps: list[Step] = field(default_factory=list)
    index: int = 0
    enabled: bool = False
    running_seen: bool = False
    start_issued: bool = False
    start_issued_at: float = 0.0
    started_at: float = 0.0
    deadline: float = 0.0
    last_reason: str = ""

    def start(self, now: float) -> None:
        self.index = 0
        self.enabled = bool(self.steps)
        self.running_seen = False
        self.start_issued = False
        self.start_issued_at = 0.0
        self.started_at = 0.0
        self.deadline = 0.0
        self.last_reason = ""

    def stop(self) -> None:
        self.enabled = False
        self.running_seen = False
        self.start_issued = False
        self.started_at = 0.0
        self.deadline = 0.0

    def current(self) -> Step | None:
        if 0 <= self.index < len(self.steps):
            return self.steps[self.index]
        return None

    def tick(self, now: float, running: dict[str, bool]) -> tuple | None:
        """返回动作：("start", 任务) / ("stop", 任务, 原因) / ("finish", 原因)。"""
        if not self.enabled or not self.steps:
            return None
        if self.index >= len(self.steps):
            self.enabled = False
            return ("finish", "全部任务已完成")
        step = self.steps[self.index]
        active = any(running.get(task) for task in step.tasks)
        if active:
            if not self.running_seen:
                self.running_seen = True
                self.started_at = now
                self.deadline = (clock_deadline(step.at, now)
                                 if step.stop == STOP_CLOCK else 0.0)
            if step.stop == STOP_CLOCK and self.deadline and now >= self.deadline:
                return self._advance(now, f"{step.name()}到 {step.at} 了")
            if (step.stop == STOP_MINUTES and step.minutes > 0
                    and now - self.started_at >= step.minutes * 60.0):
                return self._advance(now, f"{step.name()}跑满 {step.minutes:g} 分钟")
            return None
        if self.running_seen:
            # 观察到跑过又停了：除了“一直跑”都说明本步结束。
            if step.stop == STOP_MANUAL:
                return None
            return self._advance(now, f"{step.name()}已结束")
        if not self.start_issued:
            self.start_issued = True
            self.start_issued_at = now
            return ("start", step.tasks)
        if now - self.start_issued_at >= START_TIMEOUT:
            return self._advance(now, f"{step.name()}没有启动成功")
        return None

    def _advance(self, now: float, reason: str) -> tuple:
        finished = self.steps[self.index]
        self.index += 1
        self.running_seen = False
        self.start_issued = False
        self.start_issued_at = 0.0
        self.started_at = 0.0
        self.deadline = 0.0
        self.last_reason = reason
        if self.index >= len(self.steps):
            self.enabled = False
            return ("finish", f"{reason}；全部步骤已完成")
        return ("stop", finished.tasks, reason)

    def status(self) -> str:
        if not self.steps:
            return "没有任务调度"
        if not self.enabled:
            return ("任务调度已暂停：" + " → ".join(
                step.describe() for step in self.steps) + "\n发「继续调度」恢复")
        if self.index >= len(self.steps):
            return "任务调度已完成"
        lines = [f"任务调度进行中：第 {self.index + 1}/{len(self.steps)} 步"
                 f" {self.current().describe()}"]
        for offset, step in enumerate(self.steps[self.index + 1:], 1):
            lines.append(f"  之后 {self.index + 1 + offset}. {step.describe()}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "enabled": self.enabled,
            "index": self.index,
            "steps": [step.to_dict() for step in self.steps],
        }

    @classmethod
    def from_dict(cls, data: Any) -> "TaskSchedule":
        if not isinstance(data, dict):
            return cls()
        steps = parse_steps(data.get("steps"))
        try:
            index = int(data.get("index") or 0)
        except (TypeError, ValueError):
            index = 0
        schedule = cls(steps=steps, index=max(0, min(index, len(steps))),
                       enabled=bool(data.get("enabled")) and bool(steps))
        return schedule


def load(path: Path | str = DEFAULT_PATH) -> TaskSchedule:
    try:
        return TaskSchedule.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return TaskSchedule()


def save(schedule: TaskSchedule, path: Path | str = DEFAULT_PATH) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(schedule.to_dict(), ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(target)
