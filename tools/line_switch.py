"""巡图与野矿共用的异步换线确认；每个运行实例独立保存状态。"""
from dataclasses import dataclass
from typing import Callable


@dataclass
class LineSwitch:
    target: int = 0
    deadline: float = 0.0
    attempts: int = 0
    retry_at: float = 0.0
    wrap_next: bool = False
    check_at: float = 0.0

    def start(self, now: float, line: int, send: Callable[[int], None], log: Callable[[str], None]) -> bool:
        if self.target or now < self.retry_at:
            return False
        target = 1 if self.wrap_next and line > 1 else line + 1 if line > 0 else 1
        try:
            send(target)
        except Exception as exc:
            self.retry_at = now + 8.0
            log(f"自动切线失败：{exc}")
            return False
        self.wrap_next = False
        self.target, self.deadline = target, now + 40.0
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
            self.retry_at = 0.0
            log(f"切线已确认：当前 {line} 线")
            return "confirmed"
        if now < self.deadline:
            return "pending"
        self.target = 0
        if self.attempts < 3:
            self.retry_at = now + 8.0
            log(f"切线未确认（最后读取 {line or '未知'} 线），8 秒后重试（第 {self.attempts}/3 次）")
            return "retry"
        self.attempts = 0
        self.wrap_next = True
        self.retry_at = now + 8.0
        log(f"切线连续 3 次未确认（最后读取 {line or '未知'} 线），停止重试；下次改切 1 线")
        return "wrap"
