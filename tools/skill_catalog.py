# -*- coding: utf-8 -*-
"""离线技能目录：技能表、单位/Boss、特效资源名之间的对应关系。

数据源：``runtime/reports/version_*/`` 下的 protobuf 明文配置表。

已确认的字段（2026-10-30 版本）：

- ``SkillConfigData``：f1=技能 ID，f3=技能名，f17=冷却(ms)，f20=目标类型。
  技能名里常带模型/动作 token，例如 ``藏六元龟221152``、``“逍遥剑侠”李牧212541``。
- ``EffectResConfigData``：f1=特效资源 ID，f2=特效路径（``FX_221152_attack02``）。
- ``UnitConfigData``：f1=配置 ID，f2=类型，f13/f15=模型/动作 token，
  f16=EditorName，f20=名称，f8/f9=初始 Buff ID。
- ``BuffConfigData``：f1=Buff ID，f6=受击/附着特效路径（``FX_221152_Affected_1``）。

用途：给技能采集探针提供「特效路径 → 可能是哪个 Boss 的哪组技能」的反查。
只读离线表，不接触游戏进程。

@author by zb
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools.collection_points import _decode_msg, _entries, _text
from tools.elite_guard import warning_radius

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
_TOKEN_RE = re.compile(r"\d{4,}")
# 技能表 f21/f22/f23 里混有类型/层数标记（实测为 1、5），真实 Buff ID 都是 6 位以上。
BUFF_ID_MIN = 100000
BOSS_EDITOR_TOKENS = ("boss", "精英", "首领")
# 已经现场确认、但旧单位表可能缺号的首领。只匹配完整名称，不能由技能组推断身份。
VERIFIED_BOSS_NAMES = frozenset({"“铁秤神丐”陆峰", "“夜摘星”范亮极"})


def resolve_config_dir(config_dir: Path | str | None = None) -> Path:
    """返回含技能/单位表的配置目录；未指定时取最新 ``version_*``。"""
    if config_dir is not None:
        path = Path(config_dir)
        if not path.is_dir():
            raise FileNotFoundError(f"配置目录不存在：{path}")
        return path
    candidates = sorted(
        path for path in DEFAULT_REPORT_DIR.glob("version_*") if path.is_dir()
    )
    for directory in reversed(candidates):
        if (directory / "SkillConfigData.bytes").is_file() and (
            directory / "UnitConfigData.bytes"
        ).is_file():
            return directory
    raise FileNotFoundError("未找到 version_* 配置目录（需要 SkillConfigData/UnitConfigData）")


def token_candidates(text: Any) -> list[str]:
    """提取数字 token；7 位以上再补充 6 位前缀。

    例：``2125411`` → ``["2125411", "212541"]``；
    ``FX_221152_attack02`` → ``["221152"]``。
    """
    output: list[str] = []
    for token in _TOKEN_RE.findall(str(text or "")):
        values = [token]
        if len(token) > 6:
            values.extend(token[:length] for length in range(6, len(token)))
        for value in values:
            if value not in output:
                output.append(value)
    return output


@dataclass(frozen=True)
class SkillInfo:
    skill_id: int
    name: str
    cooldown_ms: int
    target_type: int
    description: str = ""
    action_time_raw: int = 0
    hit_time_raw: int = 0
    target_count: int = 0
    shape_params: tuple[int, ...] = ()
    target_buffs: tuple[int, ...] = ()
    self_buffs: tuple[int, ...] = ()

    @property
    def action_seconds(self) -> float:
        """读条/动作时间（f10，按 1/10000 秒换算，仅供研究参考）。"""
        return round(self.action_time_raw * 0.0001, 2)

    @property
    def hit_seconds(self) -> float:
        """命中时间（f11，按 1/10000 秒换算，仅供研究参考）。"""
        return round(self.hit_time_raw * 0.0001, 2)


def skill_details(skill: SkillInfo) -> dict[str, Any]:
    """技能的可读细节，供采集输出与报告复用。"""
    return {
        "description": skill.description,
        "action_seconds": skill.action_seconds,
        "hit_seconds": skill.hit_seconds,
        "target_count": skill.target_count,
        "shape_params": list(skill.shape_params),
        "target_buffs": list(skill.target_buffs),
        "self_buffs": list(skill.self_buffs),
    }


@dataclass(frozen=True)
class UnitInfo:
    config_id: int
    name: str
    editor: str
    unit_type: int
    token: str
    action_token: str
    buff_ids: tuple[int, ...]
    buff_effects: tuple[str, ...]

    @property
    def boss_like(self) -> bool:
        if "召唤挂机怪" in self.editor:
            return False
        text = f"{self.name} {self.editor}".lower()
        return any(keyword in text for keyword in BOSS_EDITOR_TOKENS)


class SkillCatalog:
    """一次性加载的技能/单位/特效目录。"""

    def __init__(
        self,
        *,
        config_dir: Path,
        skills: dict[int, SkillInfo],
        units: dict[int, UnitInfo],
        effect_paths: dict[int, str],
        buff_effects: dict[int, str],
        token_skills: dict[str, tuple[int, ...]],
        buff_paths: dict[str, tuple[int, ...]],
        buff_skills: dict[int, int],
        skill_buffs: dict[int, int],
    ) -> None:
        self.config_dir = config_dir
        self.skills = skills
        self.units = units
        self.effect_paths = effect_paths
        self.effect_ids = {path: res_id for res_id, path in effect_paths.items()}
        self.buff_effects = buff_effects
        self.token_skills = token_skills
        self.buff_paths = buff_paths
        self.buff_skills = buff_skills
        self.skill_buffs = skill_buffs
        # 当前客户端的单位编号会变；技能表仍保留真实名称和动作资源。
        self._skill_source_names = {
            re.sub(r"\d{4,}$", "", skill.name).strip()
            for skill in skills.values()
            if len(skill.shape_params) > 1 and skill.shape_params[1] > 0
        } - {""}

    @classmethod
    def load(cls, config_dir: Path | str | None = None) -> "SkillCatalog":
        directory = resolve_config_dir(config_dir)
        skills = _load_skills(directory / "SkillConfigData.bytes")
        buff_effects = _load_buff_effects(directory / "BuffConfigData.bytes")
        units = _load_units(directory / "UnitConfigData.bytes", buff_effects)
        effect_paths = _load_effect_paths(directory / "EffectResConfigData.bytes")
        token_skills: dict[str, list[int]] = {}
        for skill in skills.values():
            for token in set(token_candidates(skill.name)):
                token_skills.setdefault(token, []).append(skill.skill_id)
        buff_paths: dict[str, list[int]] = {}
        for buff_id, path in buff_effects.items():
            buff_paths.setdefault(path, []).append(buff_id)
        skill_buffs: dict[int, int] = {}
        for skill in skills.values():
            for buff_id in (*skill.target_buffs, *skill.self_buffs):
                skill_buffs.setdefault(buff_id, skill.skill_id)
        return cls(
            config_dir=directory,
            skills=skills,
            units=units,
            effect_paths=effect_paths,
            buff_effects=buff_effects,
            token_skills={key: tuple(sorted(value)) for key, value in token_skills.items()},
            buff_paths={key: tuple(sorted(value)) for key, value in buff_paths.items()},
            buff_skills=_map_buff_skills(buff_effects, skills),
            skill_buffs=skill_buffs,
        )

    def skill(self, skill_id: int) -> SkillInfo | None:
        return self.skills.get(int(skill_id or 0))

    def unit(self, config_id: int) -> UnitInfo | None:
        return self.units.get(int(config_id or 0))

    def family(self, token: str) -> list[SkillInfo]:
        return [
            self.skills[skill_id]
            for skill_id in self.token_skills.get(str(token), ())
            if skill_id in self.skills
        ]

    def buff_skill(self, buff_id: int) -> SkillInfo | None:
        """Buff ID → 可能来源技能。

        优先用 Buff 特效路径校准过的 ``//10`` 映射；其次用技能表里
        直接登记的 ``target_buffs/self_buffs``（部分 Buff 没有特效路径）。
        """
        key = int(buff_id or 0)
        return self.skills.get(
            self.buff_skills.get(key) or self.skill_buffs.get(key, 0)
        )

    def unit_skill_family(self, config_id: int) -> list[SkillInfo]:
        """单位模型 token 对应的技能组（Boss 技能名里通常带同一 token）。"""
        unit = self.unit(config_id)
        if unit is None:
            return []
        found: dict[int, SkillInfo] = {}
        for text in (unit.token, unit.action_token):
            for token in token_candidates(text):
                for skill in self.family(token):
                    found[skill.skill_id] = skill
        return sorted(found.values(), key=lambda item: item.skill_id)

    def is_boss_or_elite(self, config_id: int, *, names: tuple = ()) -> bool:
        """明确的首领/精英身份；普通怪有技能、范围技或共享模型均不算。"""
        unit = self.unit(config_id)
        if unit and "召唤挂机怪" in unit.editor:
            return False
        return bool(unit and unit.boss_like) or any(
            str(name or "").strip() in VERIFIED_BOSS_NAMES for name in names
        )

    def has_scannable_skills(self, config_id: int, *, action_id: Any = None,
                             names: tuple = ()) -> bool:
        """高频技能扫描资格（包含普通怪），不得用作精英身份或避让依据。"""
        if self.is_boss_or_elite(config_id, names=names) or self.unit_skill_family(config_id):
            return True
        if any(str(name or '').strip() in self._skill_source_names for name in names):
            return True
        return any(len(skill.shape_params) > 1 and skill.shape_params[1] > 0
                   for token in token_candidates(action_id) for skill in self.family(token))

    def effect_hint(self, path: str) -> dict[str, Any]:
        """特效路径 → 候选技能组 / 特效资源 ID / 是否红圈预警。"""
        text = str(path or "")
        tokens = token_candidates(text)
        skill_ids: list[int] = []
        for token in tokens:
            for skill_id in self.token_skills.get(token, ()):
                if skill_id not in skill_ids:
                    skill_ids.append(skill_id)
        skills = [self.skills[skill_id] for skill_id in skill_ids if skill_id in self.skills]
        names: list[str] = []
        for skill in skills:
            if skill.name not in names:
                names.append(skill.name)
        # ``FX_221112_attack04`` 的 04 对应技能组里排序后的第 4 个变体。
        # 已用流光炎魔熊实战校准：attack02/04/05 分别命中 Buff 映射的
        # 511132/511134/511135，因此作为“高置信度精确技能”输出。
        ordered = sorted(skills, key=lambda item: item.skill_id)
        variant_match = re.search(r"[ _@]attack(\d+)", text, re.IGNORECASE)
        variant_index = int(variant_match.group(1)) if variant_match else None
        exact = None
        if variant_index is not None and 1 <= variant_index <= len(ordered):
            exact = ordered[variant_index - 1]
        lowered = text.lower()
        warning = "rangebomb" in lowered or "yujing" in lowered
        buff_ids = list(self.buff_paths.get(text, ()))
        buff_skill_ids: list[int] = []
        for buff_id in buff_ids:
            skill_id = self.buff_skills.get(buff_id)
            if skill_id and skill_id not in buff_skill_ids:
                buff_skill_ids.append(skill_id)
        return {
            "path": text,
            "effect_res_id": self.effect_ids.get(text),
            "tokens": tokens,
            "skill_ids": sorted(skill_ids),
            "skill_names": names,
            "skill_family": names[0] if names else "",
            "exact_skill_id": exact.skill_id if exact else None,
            "exact_skill_name": exact.name if exact else "",
            "exact_confidence": "effect-suffix" if exact else "",
            "variant_index": variant_index,
            "warning": warning,
            "warning_radius": warning_radius(text) if warning else None,
            "buff_ids": buff_ids,
            "buff_skill_ids": [] if warning else sorted(buff_skill_ids),
            "buff_skill_count": len(buff_skill_ids),
            "is_buff": text in self.buff_paths,
        }

    def target_summary(self, config_id: int) -> dict[str, Any]:
        unit = self.unit(config_id)
        if unit is None:
            return {"config_id": int(config_id), "known": False}
        family = self.unit_skill_family(config_id)
        buff_skills = []
        for buff_id in unit.buff_ids:
            skill = self.buff_skill(buff_id)
            if skill is not None:
                buff_skills.append(
                    {
                        "buff_id": buff_id,
                        "skill_id": skill.skill_id,
                        "skill_name": skill.name,
                        "description": skill.description,
                    }
                )
        return {
            "config_id": unit.config_id,
            "known": True,
            "name": unit.name,
            "editor": unit.editor,
            "unit_type": unit.unit_type,
            "token": unit.token,
            "action_token": unit.action_token,
            "boss_like": unit.boss_like,
            "buff_ids": list(unit.buff_ids),
            "buff_effects": list(unit.buff_effects),
            "buff_skills": buff_skills,
            "skill_family": [
                {"skill_id": skill.skill_id, "name": skill.name, **skill_details(skill)}
                for skill in family
            ],
        }


def _map_buff_skills(
    buff_effects: dict[int, str], skills: dict[int, SkillInfo]
) -> dict[int, int]:
    """Buff ID → 技能 ID 的启发式映射。

    已用 ``FX_RangeBomb_YuJing_*`` 的 112 个 Buff 全量验证：``buff_id // 10``
    都能命中技能表；``FX_*_Affected_*`` 则需要 ``// 100``。因此按 10/100/1000
    依次尝试，命中即停。
    """
    result: dict[int, int] = {}
    for buff_id in buff_effects:
        for divisor in (10, 100, 1000):
            skill_id = buff_id // divisor
            if skill_id in skills:
                result[buff_id] = skill_id
                break
    return result


def _load_skills(path: Path) -> dict[int, SkillInfo]:
    result: dict[int, SkillInfo] = {}
    for entry in _entries(path.read_bytes()):
        skill_id = 0
        name = ""
        description = ""
        cooldown = 0
        target_type = 0
        action_time = 0
        hit_time = 0
        target_count = 0
        shape_params: list[int] = []
        target_buffs: list[int] = []
        self_buffs: list[int] = []
        for field, wire, value in _decode_msg(entry, 0, len(entry)):
            if field == 1 and wire == 0 and not skill_id:
                skill_id = int(value)
            elif field == 3 and wire == 2 and not name:
                name = _text(value)
            elif field == 4 and wire == 2 and not description:
                description = _text(value)
            elif field == 10 and wire == 0:
                action_time = int(value)
            elif field == 11 and wire == 0:
                hit_time = int(value)
            elif field == 17 and wire == 0:
                cooldown = int(value)
            elif field == 18 and wire == 0:
                target_count = int(value)
            elif field == 19 and wire == 0:
                shape_params.append(int(value))
            elif field == 20 and wire == 0:
                target_type = int(value)
            elif field == 21 and wire == 0 and value >= BUFF_ID_MIN:
                target_buffs.append(int(value))
            elif field in (22, 23) and wire == 0 and value >= BUFF_ID_MIN:
                self_buffs.append(int(value))
        if skill_id:
            result[skill_id] = SkillInfo(
                skill_id=skill_id,
                name=name,
                cooldown_ms=cooldown,
                target_type=target_type,
                description=description,
                action_time_raw=action_time,
                hit_time_raw=hit_time,
                target_count=target_count,
                shape_params=tuple(shape_params),
                target_buffs=tuple(dict.fromkeys(target_buffs)),
                self_buffs=tuple(dict.fromkeys(self_buffs)),
            )
    return result


def _load_units(unit_path: Path, buff_effects: dict[int, str]) -> dict[int, UnitInfo]:
    result: dict[int, UnitInfo] = {}
    for entry in _entries(unit_path.read_bytes()):
        config_id = 0
        unit_type = 0
        token = ""
        action_token = ""
        editor = ""
        name = ""
        buff_ids: list[int] = []
        for field, wire, value in _decode_msg(entry, 0, len(entry)):
            if field == 1 and wire == 0 and not config_id:
                config_id = int(value)
            elif field == 2 and wire == 0 and not unit_type:
                unit_type = int(value)
            elif field == 8 and wire == 0 and value:
                buff_ids.append(int(value))
            elif field == 9 and wire == 0 and value:
                buff_ids.append(int(value))
            elif field == 13 and wire == 2 and not token:
                token = _text(value)
            elif field == 15 and wire == 2 and not action_token:
                action_token = _text(value)
            elif field == 16 and wire == 2 and not editor:
                editor = _text(value)
            elif field == 20 and wire == 2 and not name:
                name = _text(value)
        if not config_id:
            continue
        effects = tuple(
            dict.fromkeys(
                buff_effects[buff_id] for buff_id in buff_ids if buff_id in buff_effects
            )
        )
        result[config_id] = UnitInfo(
            config_id=config_id,
            name=name,
            editor=editor,
            unit_type=unit_type,
            token=token,
            action_token=action_token,
            buff_ids=tuple(buff_ids),
            buff_effects=effects,
        )
    return result


def _load_effect_paths(path: Path) -> dict[int, str]:
    result: dict[int, str] = {}
    for entry in _entries(path.read_bytes()):
        res_id = 0
        effect_path = ""
        for field, wire, value in _decode_msg(entry, 0, len(entry)):
            if field == 1 and wire == 0 and not res_id:
                res_id = int(value)
            elif field == 2 and wire == 2 and not effect_path:
                effect_path = _text(value)
        if res_id and effect_path:
            result[res_id] = effect_path
    return result


def _load_buff_effects(path: Path) -> dict[int, str]:
    result: dict[int, str] = {}
    if not path.is_file():
        return result
    for entry in _entries(path.read_bytes()):
        buff_id = 0
        effect_path = ""
        for field, wire, value in _decode_msg(entry, 0, len(entry)):
            if field == 1 and wire == 0 and not buff_id:
                buff_id = int(value)
            elif field == 6 and wire == 2 and not effect_path:
                effect_path = _text(value)
        if buff_id and effect_path:
            result[buff_id] = effect_path
    return result
