"""行进中复查搜索点；加载快照优先于历史导航点。"""
import math

# 搜索策略的保守前视距离，不宣称是客户端 AOI 的精确边界。
SEARCH_LOOKAHEAD = 30.0
CONFIRM_SECONDS = 0.6


class SceneSearch:
    def __init__(self):
        self.key = None
        self.since = self.sample = None

    def reset(self):
        self.key = self.since = self.sample = None

    def missing(self, key, positions, player, snapshot, now, *, present=False):
        """仅完整、新鲜的连续快照可判空；整个候选区域必须进入前视范围。"""
        stamp = getattr(snapshot, "observed_at", 0.0)
        if (present or not getattr(snapshot, "observation_complete", False)
                or not stamp or not math.isfinite(stamp) or abs(now - stamp) > 1.0
                or not positions or any(math.dist(player, p) > SEARCH_LOOKAHEAD for p in positions)):
            self.reset()
            return False
        context = (snapshot.scene_address, getattr(snapshot, "unit_component_address", 0),
                   getattr(snapshot, "observer_address", 0), key)
        if self.key != context or stamp - self.sample > 1.0:
            self.key, self.since, self.sample = context, stamp, stamp
            return False
        if stamp <= self.sample:
            return False
        self.sample = stamp
        return stamp - self.since >= CONFIRM_SECONDS
