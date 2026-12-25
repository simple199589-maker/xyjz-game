"""巡图与野矿共用的异步换线确认；每个运行实例独立保存状态。"""
import random
from dataclasses import dataclass, field
from typing import Callable

DEFAULT_LINE_MIN = 1
DEFAULT_LINE_MAX = 37
MAX_ATTEMPTS = 3
CONFIRM_TIMEOUT = 40.0
RETRY_DELAY = 8.0


@dataclass
class LineSwitch:
    target: int = 0
    deadline: float = 0.0
    attempts: int = 0
    retry_at: float = 0.0
    check_at: float = 0.0
    line_min: int = DEFAULT_LINE_MIN
    line_max: int = DEFAULT_LINE_MAX
    tried: set[int] = field(default_factory=set)
    exhausted: bool = False

    def _candidates(self, line: int) -> list[int]:
        low, high = sorted((int(self.line_min), int(self.line_max)))
        return [n for n in range(high, low - 1, -1)
                if n != line and n not in self.tried]

    def reset(self) -> None:
        self.target = 0
        self.deadline = 0.0
        self.attempts = 0
        self.retry_at = 0.0
        self.tried.clear()
        self.exhausted = False

    def start(self, now: float, line: int, send: Callable[[int], None], log: Callable[[str], None]) -> bool:
        if self.target or now < self.retry_at:
            return False
        if self.exhausted:
            self.exhausted = False
            self.attempts = 0
            self.tried.clear()
            self.retry_at = 0.0
        candidates = self._candidates(line)
        if not candidates:
            self.exhausted = True
            self.retry_at = 0.0
            log(f"自动切线跳过：线路范围 {self.line_min}~{self.line_max} 内没有可切换的候选线路")
            return False
        target = random.choice(candidates)
        try:
            send(target)
        except Exception as exc:
            self.retry_at = now + RETRY_DELAY
            log(f"自动切线失败：{exc}")
            return False
        self.target, self.deadline = target, now + CONFIRM_TIMEOUT
        self.retry_at = 0.0
        self.attempts += 1
        log(f"已发起切线 {line or 1} → {target} 线（第 {self.attempts} 次，等待游戏确认）")
        return True

    def check(self, now: float, line: int, log: Callable[[str], None]) -> str:
        if not self.target or now < self.check_at:
            return ""
        self.check_at = now + 1.0
        if line and line == self.target:
            self.target = self.attempts = 0
            self.deadline = 0.0
            self.retry_at = 0.0
            self.tried.clear()
            self.exhausted = False
            log(f"切线已确认：当前 {line} 线")
            return "confirmed"
        if now < self.deadline:
            return "pending"
        failed = self.target
        self.target = 0
        self.deadline = 0.0
        self.tried.add(failed)
        if self.attempts < MAX_ATTEMPTS:
            self.retry_at = now + RETRY_DELAY
            log(f"切线未确认（目标 {failed} 线，最后读取 {line or '未知'} 线），"
                f"{RETRY_DELAY:g} 秒后重试（第 {self.attempts}/{MAX_ATTEMPTS} 次）")
            return "retry"
        self.exhausted = True
        self.retry_at = 0.0
        log(f"切线连续 {self.attempts} 次未确认（最后读取 {line or '未知'} 线），停止本轮重试")
        return "exhausted"
