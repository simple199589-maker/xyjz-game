# -*- coding: utf-8 -*-
"""抢尾刀：多人抢同一只怪时，按“伤害落地时刻”预约最后一击。

自己的攻击有前摇（下发 → 结算，``hit_delay``）和后摇（两次出手的最小间隔），
所以不能等血量进入斩杀线才出手 —— 那时前摇还没走完，怪已经被别人打死。
要预测目标进入斩杀线的时刻，让出手后的伤害正好落在窗口里：

    t_in = (hp - damage) / dps              # 还要多久进入“一击可杀”
    now + 冷却剩余 + hit_delay  ≈  t_in     # 这个时刻出手

``dps`` 是别人对这只怪的总输出，实时从血量序列里扣掉自己打进去的伤害得出；
``hit_delay`` 是实测前摇，``lead_bias`` 是抢空/白打后自动修正的提前量，
两者都存盘给下次用（不同角色技能不同，按角色名分开存）。
"""
from __future__ import annotations

import json
import math
import statistics
from collections import deque
from pathlib import Path
from typing import Any, Iterable

from common.paths import local_root

PROFILE_PATH = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "last_hit_profile.json"

DEFAULT_HIT_DELAY = 0.55      # 前摇 + 网络：下发攻击到伤害结算
DEFAULT_COOLDOWN = 1.6        # 后摇：两次出手的最小间隔
DEFAULT_SLACK = 0.15          # 命中时刻允许偏晚的余量（0.2s tick 的量化误差）
HOLD_HP_RATIO = 0.4           # 进入停手区的血量比例
PICK_HP_RATIO = 0.5           # 附近多只残血怪时，只考虑这个血量以下的
PICK_MAX_ETA = 4.0            # 预计 4 秒以后才进斩杀线的怪不专门切过去
WINDOW_SECONDS = 4.0          # 估算别人输出速度的滑动窗口
SAMPLE_TTL = 6.0              # 血量样本保留时长
DELAY_MAX = 1.2               # 出手后这么久还没掉血，算这一刀没赶上
BIAS_MIN, BIAS_MAX = -0.3, 0.8
BIAS_STEP_LOSE = 0.04
BIAS_STEP_WIN = 0.01


class TargetTrack:
    """一只怪的血量序列 + 自己打进去的伤害，用来估算别人的输出速度。"""

    def __init__(self, unit_id: int, max_hp: int = 0) -> None:
        self.unit_id = int(unit_id or 0)
        self.max_hp = int(max_hp or 0)
        self.samples: deque[tuple[float, int]] = deque(maxlen=40)
        self.landed: deque[tuple[float, int]] = deque(maxlen=20)
        self.last_seen = 0.0

    @property
    def last_hp(self) -> int | None:
        return self.samples[-1][1] if self.samples else None

    def observe(self, hp: int, now: float) -> int:
        """记录一次血量采样，返回相对上一次的掉血量。"""
        previous = self.last_hp
        self.samples.append((float(now), int(hp)))
        self.last_seen = float(now)
        if previous is None:
            return 0
        return max(0, int(previous) - int(hp))

    def landed_hit(self, damage: int, now: float) -> None:
        """记录自己这一刀实际打进的血量。"""
        if damage > 0:
            self.landed.append((float(now), int(damage)))

    def prune(self, now: float) -> None:
        while self.samples and now - self.samples[0][0] > SAMPLE_TTL:
            self.samples.popleft()
        while self.landed and now - self.landed[0][0] > SAMPLE_TTL:
            self.landed.popleft()

    def expired(self, now: float) -> bool:
        return bool(self.samples) and now - self.last_seen > SAMPLE_TTL

    def external_dps(self, now: float, window: float = WINDOW_SECONDS) -> float:
        """最近窗口里“别人”对这只怪的总输出速度（扣掉自己打进去的伤害）。"""
        recent = [(t, hp) for t, hp in self.samples if now - t <= window]
        if len(recent) < 2:
            return 0.0
        (start_t, start_hp), (end_t, end_hp) = recent[0], recent[-1]
        elapsed = end_t - start_t
        if elapsed < 0.4:
            return 0.0
        drop = start_hp - end_hp
        if drop <= 0:
            return 0.0
        own = sum(damage for t, damage in self.landed if start_t < t <= end_t)
        external = drop - own
        if external <= 0:
            return 0.0
        return external / elapsed

    def kill_eta(self, damage: int, now: float, *,
                 window: float = WINDOW_SECONDS) -> float:
        """估计还要多久别人把它打到“自己一击能杀”的血量。"""
        hp = self.last_hp
        if hp is None or damage <= 0:
            return math.inf
        if hp <= damage:
            return 0.0
        dps = self.external_dps(now, window)
        if dps <= 0:
            return math.inf
        return (hp - damage) / dps


def should_fire(eta: float, *, hit_delay: float, cooldown_left: float = 0.0,
                slack: float = DEFAULT_SLACK) -> bool:
    """预测的斩杀时刻是否已经进入“现在出手刚好落在窗口里”的范围。"""
    if not math.isfinite(eta):
        return False
    landing = max(0.0, float(cooldown_left)) + max(0.0, float(hit_delay)) + float(slack)
    return eta <= landing


class LastHitProfile:
    """一个角色的抢尾刀参数：实测前摇 + 抢空/白打自动修正的提前量。"""

    def __init__(self, role: str = "", *, delays: Iterable[float] = (),
                 bias: float = 0.0, attempts: int = 0, wins: int = 0) -> None:
        self.role = str(role or "")
        self.delays: deque[float] = deque((float(v) for v in delays), maxlen=30)
        self.bias = min(BIAS_MAX, max(BIAS_MIN, float(bias)))
        self.attempts = max(0, int(attempts))
        self.wins = max(0, int(wins))

    @property
    def hit_delay(self) -> float:
        # 样本太少时用默认值，避免一两刀的网络抖动把节奏带偏。
        if len(self.delays) < 3:
            return DEFAULT_HIT_DELAY
        return float(statistics.median(self.delays))

    @property
    def slack(self) -> float:
        return DEFAULT_SLACK + self.bias

    @property
    def win_rate(self) -> float:
        return self.wins / self.attempts if self.attempts else 0.0

    def record_delay(self, delay: float) -> None:
        """记录一次“下发攻击 → 目标掉自己那份血”的实测延迟。"""
        value = float(delay)
        if 0.05 <= value <= DELAY_MAX:
            self.delays.append(value)

    def record_result(self, won: bool) -> None:
        """抢到尾刀/被别人拿走：抢空就提前一点，抢到就慢慢收回来。"""
        self.attempts += 1
        if won:
            self.wins += 1
            self.bias = max(BIAS_MIN, self.bias - BIAS_STEP_WIN)
        else:
            self.bias = min(BIAS_MAX, self.bias + BIAS_STEP_LOSE)

    def summary(self) -> str:
        rate = f"{self.win_rate:.0%}" if self.attempts else "-"
        return (f"抢尾刀：{self.attempts} 次抢到 {self.wins} 次（{rate}），"
                f"实测前摇 {self.hit_delay:.2f}s（样本 {len(self.delays)}），"
                f"提前量 {self.slack:+.2f}s")

    def to_dict(self) -> dict[str, Any]:
        return {
            "delays": [round(float(v), 3) for v in self.delays],
            "bias": round(self.bias, 3),
            "attempts": self.attempts,
            "wins": self.wins,
        }

    @classmethod
    def from_dict(cls, role: str, data: Any) -> "LastHitProfile":
        if not isinstance(data, dict):
            return cls(role)
        delays = data.get("delays")
        return cls(
            role,
            delays=[float(v) for v in delays if isinstance(v, (int, float))]
            if isinstance(delays, list) else (),
            bias=float(data.get("bias") or 0.0),
            attempts=int(data.get("attempts") or 0),
            wins=int(data.get("wins") or 0),
        )


def load_profile(role: str = "") -> LastHitProfile:
    """读取指定角色上次学到的参数；文件缺失/损坏时返回默认参数。"""
    key = str(role or "").strip() or "_default"
    try:
        data = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return LastHitProfile(key)
    roles = data.get("roles") if isinstance(data, dict) else None
    if not isinstance(roles, dict):
        return LastHitProfile(key)
    return LastHitProfile.from_dict(key, roles.get(key))


def save_profile(profile: LastHitProfile) -> None:
    """按角色写回参数，原子替换，失败不影响挂机。"""
    if profile is None:
        return
    key = str(profile.role or "").strip() or "_default"
    try:
        try:
            data = json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        roles = data.get("roles")
        if not isinstance(roles, dict):
            roles = {}
        roles[key] = profile.to_dict()
        data["roles"] = roles
        PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PROFILE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(PROFILE_PATH)
    except OSError:
        return
