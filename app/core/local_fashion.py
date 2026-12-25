"""本地时装/坐骑设置：只影响自己客户端模型，不发送服务器协议。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from common.paths import local_root

SETTINGS_PATH = local_root(Path(__file__).resolve().parents[2]) / "runtime" / "reports" / "local_fashion_settings.json"

FASHION_PRESETS: tuple[dict[str, Any], ...] = (
    {"label": "关闭（恢复原外观）", "head_id": 0, "body_id": 0},
    {"label": "玄帝·御天（男）", "head_id": 811010010, "body_id": 811010020},
    {"label": "玄帝·御天（女）", "head_id": 821010010, "body_id": 821010020},
    {"label": "圣祖·镇世（男）", "head_id": 811010210, "body_id": 811010220},
    {"label": "圣祖·镇世（女）", "head_id": 821010210, "body_id": 821010220},
    {"label": "辉羽·玄莲（男）", "head_id": 811010610, "body_id": 811010620},
    {"label": "辉羽·玉莲（女）", "head_id": 821010610, "body_id": 821010620},
    {"label": "黑龙战甲（男）", "head_id": 810913010, "body_id": 810913020},
    {"label": "黑龙战裙（女）", "head_id": 820913010, "body_id": 820913020},
    {"label": "九龙皇袍（男）", "head_id": 810912010, "body_id": 810912020},
    {"label": "九凤霞披（女）", "head_id": 820912010, "body_id": 820912020},
    {"label": "天工·玄穹（男）", "head_id": 811010110, "body_id": 811010120},
    {"label": "天工·青丘（女）", "head_id": 821010110, "body_id": 821010120},
)

def _config_rows(name: str):
    from tools.collection_points import _decode_msg, _entries
    from tools.npc_dialog_config import _resolve_config

    config_path = _resolve_config(None, name)
    if not config_path:
        return
    for entry in _entries(config_path.read_bytes()):
        fields = list(_decode_msg(entry, 0, len(entry)))
        vals = {field: int(value) for field, wire, value in fields if wire == 0}
        strs = {field: value.decode("utf-8", errors="ignore") for field, wire, value in fields if wire == 2}
        yield vals, strs


def _effect_suffix(effect: str) -> str:
    if not effect:
        return ""
    return "★循环" if "_loop" in effect.lower() else "★"


def _discover_fashion_presets() -> tuple[dict[str, Any], ...]:
    """从当前 ItemConfigData 读取全部时装套装（按新到旧），带光效的标记 ★。"""
    try:
        import re

        groups: dict[tuple[str, int], dict[str, Any]] = {}
        for vals, strs in _config_rows("ItemConfigData.bytes"):
            name = strs.get(5, "")
            item_id = vals.get(1, 0)
            category = vals.get(4, 0)
            match = re.search(r"[\(（](男|女)(头|衣)[\)）]$", name)
            if not match or not 11000000 <= category < 12000000:
                continue
            sex, part = match.group(1), match.group(2)
            group = groups.setdefault((sex, item_id // 100), {"sex": sex})
            group["head" if part == "头" else "body"] = (
                item_id,
                name,
                strs.get(65, ""),
            )
        presets: list[dict[str, Any]] = []
        labels: set[str] = set()
        for group in groups.values():
            head = group.get("head")
            body = group.get("body")
            if not head or not body:
                continue
            base = re.sub(r"[\(（](男|女)(头|衣)[\)）]$", "", body[1]).strip()
            label = f"{base}（{group['sex']}）" + _effect_suffix(body[2])
            if label in labels:
                label = f"{label}[{head[0]}]"
            labels.add(label)
            presets.append({
                "label": label,
                "head_id": int(head[0]),
                "body_id": int(body[0]),
            })
        presets.sort(key=lambda item: -item["head_id"])
        return tuple(presets)
    except Exception:  # noqa: BLE001
        return ()


def _discover_weapon_presets() -> tuple[dict[str, Any], ...]:
    """从当前 ItemConfigData 读取全部武器外观（按新到旧），带光效的标记 ★。"""
    try:
        import re

        part_re = re.compile(r"[\(（](拳套|剑|刀|枪棍|双兵|弓|暗器)[\)）]$")
        presets: list[dict[str, Any]] = []
        labels: set[str] = set()
        for vals, strs in _config_rows("ItemConfigData.bytes"):
            category = vals.get(4, 0)
            if not 11300000 <= category < 11400000:
                continue
            name = strs.get(5, "").strip()
            match = part_re.search(name)
            if not match:
                continue
            base = name[:match.start()].strip()
            label = f"{base}（{match.group(1)}）" + _effect_suffix(strs.get(65, ""))
            if label in labels:
                label = f"{label}[{vals.get(1, 0)}]"
            labels.add(label)
            presets.append({
                "label": label,
                "weapon_id": int(vals.get(1, 0)),
            })
        presets.sort(key=lambda item: -item["weapon_id"])
        return tuple(presets)
    except Exception:  # noqa: BLE001
        return ()


def _discover_mount_presets() -> tuple[dict[str, Any], ...]:
    """从当前 UnitConfigData 读取全部坐骑外观（按新到旧），带光效的标记 ★。"""
    try:
        presets: list[dict[str, Any]] = []
        labels: set[str] = set()
        for vals, strs in _config_rows("UnitConfigData.bytes"):
            if vals.get(2, 0) != 2000:
                continue
            mount_id = int(vals.get(1, 0))
            name = strs.get(20, "").strip()
            # 排除限时/重复的租用坐骑条目（如“黑龙【10天】”）。
            if not mount_id or not name or "【" in name:
                continue
            label = name + _effect_suffix(strs.get(38, ""))
            if label in labels:
                label = f"{label}[{mount_id}]"
            labels.add(label)
            presets.append({
                "label": label,
                "mount_id": mount_id,
            })
        presets.sort(key=lambda item: -item["mount_id"])
        return tuple(presets)
    except Exception:  # noqa: BLE001
        return ()


_DISCOVERED_FASHION = _discover_fashion_presets()
if _DISCOVERED_FASHION:
    FASHION_PRESETS = (FASHION_PRESETS[0],) + _DISCOVERED_FASHION

WEAPON_PRESETS: tuple[dict[str, Any], ...] = (
    {"label": "关闭（恢复原武器）", "weapon_id": 0},
    {"label": "邃渊·鲛凌剑（剑）", "weapon_id": 831000230},
    {"label": "紫霄·斩星（剑）", "weapon_id": 831005130},
    {"label": "玄天·龙霆（剑）", "weapon_id": 830900130},
    {"label": "万象·昭（剑）", "weapon_id": 831000130},
    {"label": "邃渊·星波刃（刀）", "weapon_id": 831000240},
    {"label": "紫霄·开天（刀）", "weapon_id": 831005140},
    {"label": "玄天·鸾影（刀）", "weapon_id": 830900240},
    {"label": "邃渊·风蛟怒（枪棍）", "weapon_id": 831000250},
    {"label": "紫霄·八荒（枪棍）", "weapon_id": 831005150},
    {"label": "玄天·赤霄（枪棍）", "weapon_id": 830900150},
    {"label": "邃渊·冰冥斧（双兵）", "weapon_id": 831000260},
    {"label": "紫霄·惊澜（双兵）", "weapon_id": 831005160},
    {"label": "玄天·蛇喑（双兵）", "weapon_id": 830900160},
    {"label": "邃渊·碧晶弓（弓）", "weapon_id": 831000280},
    {"label": "紫霄·裂风（弓）", "weapon_id": 831005180},
    {"label": "邃渊·古幽钉（暗器）", "weapon_id": 831000290},
    {"label": "紫霄·逐电（暗器）", "weapon_id": 831005190},
    {"label": "万象·宸（拳套）", "weapon_id": 831000110},
    {"label": "紫霄·奔雷（拳套）", "weapon_id": 831005110},
)

# 坐骑使用 UnitConfig（UintType=2000）的 Id，而不是模型编号。
MOUNT_PRESETS: tuple[dict[str, Any], ...] = (
    {"label": "关闭（取消本地坐骑）", "mount_id": 0},
    {"label": "青邙飞剑·圣", "mount_id": 1052073},
    {"label": "青邙飞剑·极", "mount_id": 1052072},
    {"label": "青邙飞剑·凡", "mount_id": 1052071},
    {"label": "五龙璇玑轮·圣", "mount_id": 1052083},
    {"label": "九霄苍龙", "mount_id": 1052036},
    {"label": "炎霜流虹", "mount_id": 1052060},
    {"label": "煌劫·巡界使", "mount_id": 1052019},
    {"label": "星潮巨鲸", "mount_id": 1052042},
    {"label": "琉璃七彩马", "mount_id": 1052029},
    {"label": "紫霄御龙驹", "mount_id": 1052056},
    {"label": "青藤紫金葫", "mount_id": 1052059},
    {"label": "墨羽灵鹤", "mount_id": 1052045},
    {"label": "凛空魔龙", "mount_id": 1052048},
    {"label": "鎏金赤羽兽", "mount_id": 1052054},
    {"label": "烈焰皇辇", "mount_id": 1052043},
    {"label": "赤霄火麒麟", "mount_id": 1052003},
    {"label": "黑羽马", "mount_id": 1052005},
    {"label": "玄宸九曜", "mount_id": 1052057},
)

_DISCOVERED_WEAPONS = _discover_weapon_presets()
if _DISCOVERED_WEAPONS:
    WEAPON_PRESETS = (WEAPON_PRESETS[0],) + _DISCOVERED_WEAPONS
_DISCOVERED_MOUNTS = _discover_mount_presets()
if _DISCOVERED_MOUNTS:
    MOUNT_PRESETS = (MOUNT_PRESETS[0],) + _DISCOVERED_MOUNTS

_FASHION_BY_LABEL = {item["label"]: item for item in FASHION_PRESETS}
_FASHION_BY_IDS = {
    (int(item["head_id"]), int(item["body_id"])): item
    for item in FASHION_PRESETS
    if int(item.get("head_id") or 0) > 0 and int(item.get("body_id") or 0) > 0
}
_WEAPON_BY_LABEL = {item["label"]: item for item in WEAPON_PRESETS}
_WEAPON_BY_ID = {
    int(item["weapon_id"]): item
    for item in WEAPON_PRESETS
    if int(item.get("weapon_id") or 0) > 0 and item["label"] in _WEAPON_BY_LABEL
}
_MOUNT_BY_LABEL = {item["label"]: item for item in MOUNT_PRESETS}
_MOUNT_BY_ID = {
    int(item["mount_id"]): item
    for item in MOUNT_PRESETS
    if int(item.get("mount_id") or 0) > 0 and item["label"] in _MOUNT_BY_LABEL
}
DEFAULT_FASHION_LABEL = FASHION_PRESETS[0]["label"]
DEFAULT_WEAPON_LABEL = WEAPON_PRESETS[0]["label"]
DEFAULT_MOUNT_LABEL = MOUNT_PRESETS[0]["label"]


def default_settings() -> dict[str, Any]:
    return {
        "enabled": False,
        "fashion_label": DEFAULT_FASHION_LABEL,
        "head_id": 0,
        "body_id": 0,
        "weapon_label": DEFAULT_WEAPON_LABEL,
        "weapon_id": 0,
        "mount_label": DEFAULT_MOUNT_LABEL,
        "mount_id": 0,
    }


def load_settings() -> dict[str, Any]:
    settings = default_settings()
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return settings
    if not isinstance(raw, dict):
        return settings
    settings["enabled"] = bool(raw.get("enabled", False))
    fashion_label = str(raw.get("fashion_label") or "").strip()
    item = _FASHION_BY_LABEL.get(fashion_label)
    if item is None:
        try:
            old_ids = (int(raw.get("head_id") or 0), int(raw.get("body_id") or 0))
        except (TypeError, ValueError):
            old_ids = (0, 0)
        item = _FASHION_BY_IDS.get(old_ids)
    if item is not None:
        settings["fashion_label"] = item["label"]
        settings["head_id"] = int(item["head_id"])
        settings["body_id"] = int(item["body_id"])
    weapon_label = str(raw.get("weapon_label") or "").strip()
    weapon = _WEAPON_BY_LABEL.get(weapon_label)
    if weapon is None:
        try:
            weapon = _WEAPON_BY_ID.get(int(raw.get("weapon_id") or 0))
        except (TypeError, ValueError):
            weapon = None
    if weapon is not None:
        settings["weapon_label"] = weapon["label"]
        settings["weapon_id"] = int(weapon["weapon_id"])
    mount_label = str(raw.get("mount_label") or "").strip()
    mount = _MOUNT_BY_LABEL.get(mount_label)
    if mount is None:
        try:
            mount = _MOUNT_BY_ID.get(int(raw.get("mount_id") or 0))
        except (TypeError, ValueError):
            mount = None
    if mount is not None:
        settings["mount_label"] = mount["label"]
        settings["mount_id"] = int(mount["mount_id"])
    return settings


def normalize_settings(
    *,
    enabled: bool,
    fashion_label: str,
    weapon_label: str,
    mount_label: str,
) -> dict[str, Any]:
    fashion = _FASHION_BY_LABEL.get(str(fashion_label or "").strip()) or _FASHION_BY_LABEL[DEFAULT_FASHION_LABEL]
    weapon = _WEAPON_BY_LABEL.get(str(weapon_label or "").strip()) or _WEAPON_BY_LABEL[DEFAULT_WEAPON_LABEL]
    mount = _MOUNT_BY_LABEL.get(str(mount_label or "").strip()) or _MOUNT_BY_LABEL[DEFAULT_MOUNT_LABEL]
    return {
        "enabled": bool(enabled),
        "fashion_label": fashion["label"],
        "head_id": int(fashion["head_id"]),
        "body_id": int(fashion["body_id"]),
        "weapon_label": weapon["label"],
        "weapon_id": int(weapon["weapon_id"]),
        "mount_label": mount["label"],
        "mount_id": int(mount["mount_id"]),
    }


def save_settings(settings: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_settings(
        enabled=bool(settings.get("enabled", False)),
        fashion_label=str(settings.get("fashion_label") or ""),
        weapon_label=str(settings.get("weapon_label") or ""),
        mount_label=str(settings.get("mount_label") or ""),
    )
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_PATH)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return normalized
