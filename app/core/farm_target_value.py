"""Short HP history for ordinary farm targets before the first attack."""
from dataclasses import dataclass
from typing import Callable

HEALTH_INTERVAL = 0.4
OBSERVATION_GAP = 2.5
WOUNDED_STABLE_TIME = 0.7
RECENT_DROP_TIME = 1.8
MAX_OBSERVATIONS = 128


@dataclass(frozen=True)
class TargetValue:
    state: str
    health: tuple[int, int] | None = None
    previous_hp: int | None = None

    @property
    def reason(self) -> str:
        return {
            'dead': '生命已归零',
            'dropping': '出手前已观察到掉血，暂不接战',
            'wounded_far': '残血且超出射程，不专门追击',
            'wounded_new': '残血，先观察血量是否稳定',
            'unconfirmed': '刚才没有确认选中或出手，稍后再看',
        }.get(self.state, '')


@dataclass
class _Observation:
    read_at: float
    health: tuple[int, int] | None
    health_at: float
    wounded_at: float
    drop_at: float | None
    previous_hp: int | None


class FarmTargetValues:
    def __init__(self) -> None:
        self.scene = 0
        self.observations: dict[int, _Observation] = {}
        self.rejected: dict[tuple[int, int], float] = {}

    def reject_attack(self, scene: int, unit_id: int, now: float, *, quick_retry: bool = False) -> None:
        # 首次回读失败可在巡图判空前复查；连续失败仍退避，不能反复锁住同一只。
        self.rejected = {key: until for key, until in self.rejected.items() if until + 1.0 > now}
        delay = 0.25 if quick_retry and (scene, unit_id) not in self.rejected else 1.0
        self.rejected[scene, unit_id] = now + delay

    def evaluate(self, scene: int, unit_id: int, now: float, *, in_range: bool,
                 read_health: Callable[[], tuple[int, int] | None] | None) -> TargetValue:
        if scene != self.scene:
            self.scene = scene
            self.observations.clear()
        if not unit_id:
            return TargetValue('unknown')
        if now < self.rejected.get((scene, unit_id), 0.0):
            return TargetValue('unconfirmed')
        obs = self.observations.get(unit_id)
        if read_health is not None and (obs is None or now - obs.read_at >= HEALTH_INTERVAL):
            health = read_health()
            old = obs if obs and now - obs.health_at <= OBSERVATION_GAP else None
            if health is not None and health[1] > 0 and 0 <= health[0] <= health[1]:
                was_wounded = old and old.health and 0 < old.health[0] < old.health[1]
                drop_at = old.drop_at if old else None
                previous_hp = old.previous_hp if old else None
                if health[0] == health[1]:
                    drop_at = previous_hp = None
                elif old and old.health and old.health[1] == health[1] and health[0] < old.health[0]:
                    drop_at, previous_hp = now, old.health[0]
                obs = _Observation(now, health, now, old.wounded_at if was_wounded else now,
                                   drop_at, previous_hp)
            elif old:
                old.read_at = now
                obs = old
            else:
                obs = _Observation(now, None, now, now, None, None)
            self.observations.pop(unit_id, None)
            self.observations[unit_id] = obs
            if len(self.observations) > MAX_OBSERVATIONS:
                self.observations.pop(next(iter(self.observations)))
        if not obs or not obs.health or now - obs.health_at > OBSERVATION_GAP:
            return TargetValue('unknown')
        hp, max_hp = obs.health
        if hp == 0:
            return TargetValue('dead', obs.health)
        if hp == max_hp:
            return TargetValue('fresh', obs.health)
        if obs.drop_at is not None and now - obs.drop_at < RECENT_DROP_TIME:
            return TargetValue('dropping', obs.health, obs.previous_hp)
        if not in_range:
            return TargetValue('wounded_far', obs.health)
        # A single injured reading cannot tell whether the fight is still active.
        if obs.health_at - obs.wounded_at < WOUNDED_STABLE_TIME or now - obs.health_at >= HEALTH_INTERVAL:
            return TargetValue('wounded_new', obs.health)
        return TargetValue('wounded', obs.health)
