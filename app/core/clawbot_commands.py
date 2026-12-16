# -*- coding: utf-8 -*-
"""ClawBot 微信指令宿主：把用户消息转成面板状态/开关操作。"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

from app.core.build_profile import verbose_diagnostics

HELP = (
    "直接说人话就行，例如：\n"
    "状态 / 开挂机（巡图）/ 关挂机 / 开普通挂机 / 关普通挂机\n"
    "开副本 / 关副本 / 开扫货 / 扫货统计 / 副本统计\n"
    "张三的副本统计 / 所有号状态\n"
    "还有多少牌子 / 铁还剩多少 / 看看背包 / 背包里有什么\n"
    "手动背包统计：开始统计（手动统计）/ 结束统计（手动统计结束）\n"
    "  开始时拍一份背包镜像，结束时只报变动：新增在前、减少排最后，绑定道具名后加“(绑)”\n"
    "自动交易：开启自动交易 / 关闭自动交易 / 自动交易状态\n"
    "成交记录（最近 10 笔：谁给了什么、付了多少通宝）\n"
    "掉落统计：刷了什么 / 打了什么 / 打到啥 / 掉落统计 / 道具统计 / 战利品\n"
    "  （只统计微信开启的挂机、副本刷到的道具）\n"
    "附近 大家好 / 区域 收人了 / 世界 收人 / 私聊 张三 你好\n"
    "发 大家好（不带频道默认附近）/ 发私聊 张三 你好\n"
    "私聊格式：发私聊 对方角色名 消息内容（名字和内容用空格分开）\n"
    "回复私聊 在吗？（回复当前号最近收到的私聊）；发私聊 ？ 也可回复\n"
    "  指定名字需已有游戏私聊记录，也可用对方 unit_id；多开可加角色名前缀\n"
    "多开：张三 状态 / 张三还有多少牌子 / 张三 世界 收人（不带名字=主号）\n"
    "一句话开多个：开挂机和扫货 / 关挂机和扫货\n"
    "每隔1分钟在世界发一次 收人 / 停止发言\n"
    "调度：副本刷到没票就开挂机、扫货；挂机到5点再刷本\n"
    "调度状态 / 继续调度 / 关闭调度\n"
    "恢复挂机 / 解除避让"
)

_LEAD = r"^(?:帮我|给我|麻烦)?"
# 频道别名 → 发送用的频道键（真正的频道号在面板发送时映射）。
_SEND_CHANNEL_WORDS = (
    ("near", r"附近|周围|旁边"),
    ("area", r"区域|本区"),
    ("world", r"世界|全服"),
    ("team", r"队伍|队里|队聊"),
    ("guild", r"帮派|帮会|门派"),
    ("horn", r"喇叭"),
)
_SEND_CHANNEL_PATTERNS = tuple(
    (channel, (
        re.compile(_LEAD + rf"(?:发|在|对)(?:{words})(?:上|里)?"
                   r"(?:发言|说|喊|发|叫)?[\s:：,，]*(?P<text>.+)$"),
        re.compile(_LEAD + rf"(?:{words})(?:上|里)?(?:发言|说|喊|发|叫)"
                   r"[\s:：,，]*(?P<text>.+)$"),
        re.compile(_LEAD + rf"(?:{words})(?:上|里)?[\s:：,，]+(?P<text>.+)$"),
    ))
    for channel, words in _SEND_CHANNEL_WORDS)
_SEND_PRIVATE_GIVE_RE = re.compile(
    _LEAD + r"给(?P<to>.+?)发(?:私聊|密聊|消息)[\s:：,，]*(?P<text>.+)$")
_SEND_PRIVATE_TELL_RE = re.compile(
    _LEAD + r"发?(?:私聊|密聊)(?:给)?[\s:：,，]*(?P<to>.+?)(?:说|发)"
    r"[\s:：,，]*(?P<text>.+)$")
_SEND_PRIVATE_PLAIN_RE = re.compile(
    _LEAD + r"发?(?:私聊|密聊)(?:给)?[\s:：,，]*(?P<to>[^\s:：,，]+)[\s:：,，]+(?P<text>.+)$")
_SEND_PRIVATE_TO_RE = re.compile(
    _LEAD + r"(?:对|跟)(?P<to>[^\s:：,，]+?)(?:说|私聊|讲)[\s:：,，]*(?P<text>.+)$")
# 只说“发/喊/说 内容”没给频道时默认发附近。
_SEND_DEFAULT_RE = re.compile(
    _LEAD + r"(?:发|喊|说)(?:一句|一下|一声|个)?[\s:：,，]*(?P<text>.+)$")
_SEND_ALL_CHANNEL_WORDS = ("附近", "周围", "旁边", "区域", "本区", "私聊", "密聊",
                           "队伍", "帮派", "世界", "喇叭", "公告")
# 循环喊话：每隔 N 秒/分钟在某个频道说一次。
# 「每隔 1 分钟」中间常带空格，数字两边都要容错；「发言一次」也是常见说法。
_SEND_INTERVAL_HEAD_RE = re.compile(
    r"^(?:帮我|给我|麻烦)?(?:每隔|每)\s*(?P<num>\d+)\s*(?P<unit>秒|分钟|分)(?:钟)?"
    r"(?:一次)?(?:在|去|到)?(?P<channel>" + "|".join(
        words for _channel, words in _SEND_CHANNEL_WORDS) + r")"
    r"(?:上|里)?(?:发言|说话|说|喊|发|刷|叫)(?:一次|一句|一条|一下)?[\s:：,，]*(?P<text>.+)$")
_SEND_INTERVAL_TAIL_RE = re.compile(
    r"^(?:帮我|给我|麻烦)?(?:在|去|到)?(?P<channel>" + "|".join(
        words for _channel, words in _SEND_CHANNEL_WORDS) + r")"
    r"(?:上|里)?(?:发言|说话|说|喊|发|刷|叫)(?:一次|一句|一条|一下)?[\s:：,，]*(?P<text>.+?)"
    r"[\s,，。.]*(?:每隔|每)\s*(?P<num>\d+)\s*(?P<unit>秒|分钟|分)(?:钟)?"
    r"(?:一次|发一次|喊一次|说一次)?[。.!！]?$")
_SEND_STOP_RE = re.compile(
    r"^(?:帮我|给我|麻烦)?(?:停止|停|关闭|取消|别|不要)(?:一下|下)?"
    r"(?:发言|喊话|刷屏|循环发言|自动发言|循环喊话)(?:了|啦)?[。.!！]?$"
    r"|^(?:帮我|给我|麻烦)?(?:别|不要)(?:再)?(?:刷|喊|发)了?[。.!！]?$")
_CHANNEL_KEY_BY_WORD = {
    word: channel
    for channel, words in _SEND_CHANNEL_WORDS
    for word in words.split("|")
}


def _send_seconds(num: str, unit: str) -> int:
    """把“1分钟/30秒”换算成秒，限制在 5 秒到 1 小时之间。"""
    try:
        value = int(num) * (60 if unit.startswith("分") else 1)
    except (TypeError, ValueError):
        return 0
    return min(3600, max(5, value))


def _send_repeat_command(raw: str) -> dict | None:
    """解析“每隔1分钟在世界喊一次 收人”这类循环喊话。"""
    for pattern in (_SEND_INTERVAL_HEAD_RE, _SEND_INTERVAL_TAIL_RE):
        match = pattern.match(raw)
        if not match:
            continue
        channel = _CHANNEL_KEY_BY_WORD.get(match.group("channel"))
        seconds = _send_seconds(match.group("num"), match.group("unit"))
        text = _clean_send_text(match.group("text"))
        if channel and seconds and text:
            return {"tool": "send_chat", "channel": channel, "text": text,
                    "interval_seconds": seconds}
    return None


def _clean_send_text(value: str) -> str:
    """去掉“一句/一下/一声”等口语量词，保留真正要发送的内容。"""
    text = str(value or "").strip().lstrip("：:，, ")
    return re.sub(r"^(?:一句|一下|一声|一次)", "", text).strip()


def _send_command(raw: str) -> dict | None:
    """解析发附近/区域/世界/队伍/帮派/喇叭/私聊；尽量覆盖口语说法，保留消息原文。"""
    if _SEND_STOP_RE.match(raw):
        return {"tool": "send_chat", "stop": True}
    repeat = _send_repeat_command(raw)
    if repeat:
        return repeat
    reply = re.fullmatch(_LEAD + r"(?:回复|回)(?:私聊|密聊)[\s:：,，]*(?P<text>.*)", raw)
    if reply:
        return {"tool": "send_chat", "channel": "private", "to": "",
                "text": reply.group("text").strip()}
    for channel, patterns in _SEND_CHANNEL_PATTERNS:
        for pattern in patterns:
            match = pattern.match(raw)
            if match:
                text = _clean_send_text(match.group("text"))
                if text:
                    return {"tool": "send_chat", "channel": channel, "text": text}
    for pattern in (_SEND_PRIVATE_GIVE_RE, _SEND_PRIVATE_PLAIN_RE,
                    _SEND_PRIVATE_TELL_RE, _SEND_PRIVATE_TO_RE):
        match = pattern.match(raw)
        if match:
            to = match.group("to").strip()
            text = _clean_send_text(match.group("text"))
            if to and text:
                return {"tool": "send_chat", "channel": "private",
                        "to": to, "text": text}
    private = re.fullmatch(_LEAD + r"发?(?:私聊|密聊)[\s:：,，]*(?P<text>.*)", raw)
    if private:
        return {"tool": "send_chat", "channel": "private", "to": "",
                "text": private.group("text").strip()}
    match = _SEND_DEFAULT_RE.match(raw)
    if match:
        text = _clean_send_text(match.group("text"))
        # “发队伍 收人”这类没接入的频道别被默认成附近。
        if text and not text.startswith(_SEND_ALL_CHANNEL_WORDS):
            return {"tool": "send_chat", "channel": "near", "text": text}
    return None


_OFF_RE = re.compile(r"关(?:闭|掉|一下|下|了|上)?|停(?:止|用|一下|下)?|别开|不要开")
_ON_RE = re.compile(r"开(?:启|一下|下|了|上)?|打开|开始|启用|启动")


def _category_for(parsed: dict) -> str:
    """instance_stats 的类别取决于 kind。"""
    tool = str(parsed.get("tool") or "")
    if tool == "instance_stats":
        kind = str(parsed.get("kind") or "")
        return {"sweep": "扫货统计", "dungeon": "副本统计",
                "status": "状态"}.get(kind, "统计")
    return CATEGORY_NAMES.get(tool, "提示")


def _switch(plain: str) -> bool | None:
    if _OFF_RE.search(plain):
        return False
    if _ON_RE.search(plain):
        return True
    return None


CATEGORY_NAMES = {
    "status": "状态",
    "status_all": "状态",
    "farm": "挂机",
    "range_farm": "范围挂机",
    "task": "任务",
    "trade_sweep": "扫货",
    "dungeon": "副本",
    "sweep_stats": "扫货统计",
    "dungeon_stats": "副本统计",
    "schedule": "调度",
    "schedule_status": "调度",
    "watch_guard": "避让",
    "send_chat": "发送",
    "bag_items": "库存",
    "manual_loot": "背包统计",
    "auto_deal": "自动交易",
    "deal_history": "成交记录",
    "loot_stats": "统计",
    "toggle_tasks": "挂机",
    "help": "帮助",
    "unknown": "提示",
}

# 手动统计背包：发“开始统计”拍背包镜像，发“结束统计”回报变化和当前背包。
_MANUAL_LOOT_START_WORDS = (
    "开始统计", "统计开始", "开始记录", "开始扫背包", "开始记背包",
    "开始背包镜像", "扫背包镜像", "开始背包统计", "背包统计开始",
)
_MANUAL_LOOT_FINISH_WORDS = (
    "结束统计", "统计结束", "停止统计", "结束记录", "停止记录",
    "结束扫背包", "结束背包统计", "背包统计结束", "看看统计结果",
)


def _manual_loot_command(plain: str) -> dict | None:
    """识别手动背包统计的开关；必须在多实例统计规则之前判。"""
    if plain in ("结束手动统计", "手动统计结束", "手动统计结果"):
        return {"tool": "manual_loot", "action": "finish"}
    if any(word in plain for word in _MANUAL_LOOT_FINISH_WORDS):
        return {"tool": "manual_loot", "action": "finish"}
    if plain in ("手动统计", "手动统计开始", "开始手动统计"):
        return {"tool": "manual_loot", "action": "start"}
    if any(word in plain for word in _MANUAL_LOOT_START_WORDS):
        return {"tool": "manual_loot", "action": "start"}
    return None


# 自动交易（收货模式）：也要在实例统计/状态规则之前判，否则“自动交易状态”会被当角色名。
_DEAL_HISTORY_WORDS = ("成交记录", "交易记录", "最近成交", "最近交易", "交易历史")
_DEAL_ON_WORDS = ("开启自动交易", "开自动交易", "打开自动交易", "自动交易开")
_DEAL_OFF_WORDS = ("关闭自动交易", "关自动交易", "停止自动交易", "自动交易关")
_DEAL_STATUS_WORDS = ("自动交易状态", "自动交易情况", "查看自动交易", "自动交易")


def _auto_deal_command(plain: str) -> dict | None:
    if any(word in plain for word in _DEAL_HISTORY_WORDS):
        return {"tool": "deal_history"}
    if any(word in plain for word in _DEAL_OFF_WORDS):
        return {"tool": "auto_deal", "enabled": False}
    if any(word in plain for word in _DEAL_ON_WORDS):
        return {"tool": "auto_deal", "enabled": True}
    if any(word in plain for word in _DEAL_STATUS_WORDS):
        return {"tool": "auto_deal"}
    return None

# 背包库存查询：只认“还有多少牌子/牌子还剩多少”这类固定说法，
# 避免把“任务还有多少”“扫货统计”误判成查道具。
_INVENTORY_ALL_WORDS = ("库存", "背包", "背包里", "身上", "物品统计", "查背包",
                        "各有多少", "都多少", "总共多少")
_INVENTORY_ALL_KEYWORDS = ("各", "都", "全部", "所有", "总共", "一共", "合计")
# 去掉“背包里/身上”之后就是这些问法的，一律按“看全部道具”处理。
_INVENTORY_ALL_PHRASES = ("有什么", "都有什么", "有什么东西", "有什么道具",
                          "有哪些", "都有哪些", "有啥", "都有啥", "有啥东西",
                          "还有什么", "还有什么东西", "还有啥")
_INVENTORY_PREFIXES = ("帮我", "请", "麻烦", "查一下", "查下", "查询", "查",
                       "看一下", "看看", "看下", "背包里", "背包", "身上")
_INVENTORY_RE = re.compile(
    r"^(?:(?:还有|还剩|剩余|剩)\s*(?:多少|几个|几)\s*个?(?P<after>[\u4e00-\u9fa5A-Za-z0-9]{1,10})"
    r"|(?:多少|几个|几)\s*个?(?P<middle>[\u4e00-\u9fa5A-Za-z0-9]{1,10})"
    r"|(?P<before>[\u4e00-\u9fa5A-Za-z0-9]{1,10}?)\s*(?:还有|还剩|剩余|剩|有)\s*"
    r"(?:多少|几个|几)?\s*个?"
    r"|(?P<only>[\u4e00-\u9fa5A-Za-z0-9]{1,10}?)\s*(?:多少|几个|几)\s*个?)"
    r"[？?]?$")
_INVENTORY_BAN_WORDS = ("任务", "副本", "扫货", "统计", "状态", "挂机", "时间",
                        "经验", "等级", "人", "血", "蓝", "金币", "元宝", "怪")


def _inventory_query(plain: str) -> str | None:
    """解析库存查询；返回物品关键词（空串表示全部道具），不是库存问题返回 None。"""
    if plain in _INVENTORY_ALL_WORDS:
        return ""
    text = plain
    for prefix in _INVENTORY_PREFIXES:
        while text.startswith(prefix):
            text = text[len(prefix):]
    if not text or text in _INVENTORY_ALL_WORDS:
        return ""
    if any(word in text for word in _INVENTORY_BAN_WORDS):
        return None
    if text in _INVENTORY_ALL_PHRASES:
        return ""
    match = _INVENTORY_RE.fullmatch(text)
    if not match:
        return None
    keyword = next((value for value in match.groupdict().values() if value), "").strip()
    if not keyword or keyword in _INVENTORY_BAN_WORDS:
        return None
    if keyword in _INVENTORY_ALL_KEYWORDS:
        return ""
    return keyword


_STATS_TAIL_RE = re.compile(
    r"(?:帮我)?(?:看下|看看|查看|查一下|查下|查询|查|看)?"
    r"(?P<names>.+?)(?:的)?(?:扫货|副本)?(?:统计|状态|情况|进度)"
    r"(?:怎么样|如何)?[呢吗]?$")
_NON_NAME_WORDS = {
    "我", "自己", "这边", "这", "那", "这俩", "俩", "本号", "本角色", "当前",
}
_NAME_REJECT_WORDS = ("号", "实例", "所有", "全部", "各个", "每个", "其他",
                      "另外", "另一", "挂机", "扫货", "副本", "统计", "状态",
                      "情况", "进度", "任务")


def _stats_targets(plain: str) -> list[str] | None:
    """从“张三和李四的副本统计”里取出角色名，供通用实例统计使用。"""
    match = _STATS_TAIL_RE.fullmatch(plain)
    if not match:
        return None
    targets: list[str] = []
    for name in re.split(r"[和与跟、,，/]", match.group("names")):
        name = name.strip()
        if not name or name in _NON_NAME_WORDS:
            return None
        if any(word in name for word in _NAME_REJECT_WORDS):
            return None
        if name not in targets:
            targets.append(name)
    return targets or None


_SCHEDULE_SPLIT_RE = re.compile(
    r"然后|接着|之后|以后|再|就|去|，|,|；|;|。|、|以及|还有|和|跟|与|后")
_SCHEDULE_SEQ_WORDS = ("就", "再", "然后", "接着", "之后", "以后", "刷完", "做完",
                       "结束", "没票", "没牌子", "打完", "后")
_SCHEDULE_CLOCK_RE = re.compile(
    r"(?P<time>(?:凌晨|早上|上午|中午|下午|晚上|傍晚)?\s*\d{1,2}"
    r"\s*(?:[:：]\s*\d{1,2})?\s*(?:点|时))(?P<half>半)?")
_SCHEDULE_MINUTES_RE = re.compile(
    r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>分钟|小时|钟头)")
# 口语里“挂机”就是巡图；只有明确说“普通挂机”才原地挂。
_SCHEDULE_TASKS = (
    ("farm", ("普通挂机",)),
    ("range_farm", ("范围挂机", "巡图", "跑图", "挂机", "打怪", "刷怪", "练级")),
    ("trade_sweep", ("扫货", "收购", "求购")),
    ("dungeon", ("副本", "刷本", "下本")),
    ("task", ("任务",)),
)
# 挂机/巡图/扫货都是开关：可以同时开着；副本要独占操作，不能并排。
_SWITCH_TASKS = ("farm", "range_farm", "trade_sweep", "task")
_TASK_WORD_TO_NAME = {word: name for name, words in _SCHEDULE_TASKS for word in words}
_TASK_WORD_RE = re.compile(
    "|".join(sorted(_TASK_WORD_TO_NAME, key=len, reverse=True)))


def _schedule_tasks(text: str) -> list[str]:
    """按出现顺序取出片段里的任务，例如「挂机、扫货」-> farm + trade_sweep。"""
    tasks: list[str] = []
    for match in _TASK_WORD_RE.finditer(text):
        name = _TASK_WORD_TO_NAME[match.group(0)]
        if name not in tasks:
            tasks.append(name)
    # 「巡图刷怪」是范围挂机，不是普通挂机；范围挂机已经在就不用再排普通挂机。
    if "range_farm" in tasks and "farm" in tasks:
        tasks.remove("farm")
    return tasks


def _stop_condition(text: str) -> tuple[str, dict]:
    """取出片段里的停止条件，返回 ``(stop, 附加字段)``。"""
    from tools.task_schedule import normalize_clock

    clock = _SCHEDULE_CLOCK_RE.search(text)
    minutes_match = _SCHEDULE_MINUTES_RE.search(text)
    if minutes_match and not clock:
        value = float(minutes_match.group("value"))
        if minutes_match.group("unit") in ("小时", "钟头"):
            value *= 60.0
        return "minutes", {"minutes": value}
    if clock:
        at = normalize_clock(clock.group("time") + ("30" if clock.group("half") else ""))
        if at:
            return "clock", {"at": at}
    if any(word in text for word in ("没票", "没牌子", "刷完", "做完", "结束",
                                     "打完", "没了", "用完")):
        return "natural", {}
    return "manual", {}


def _schedule_step(segment: str) -> list[dict]:
    """把「副本刷到没票开挂机」这类片段解析成一到两步调度。"""
    text = segment.strip()
    if not text:
        return []
    tasks = _schedule_tasks(text)
    if not tasks:
        return []
    stop, extra = _stop_condition(text)
    if "dungeon" in tasks:
        switches = [task for task in tasks if task != "dungeon"]
        # 副本会因没票自己结束；挂机等开关没有结束时间，保持运行等指令。
        dungeon_stop = stop if stop in ("clock", "minutes") else "natural"
        steps = [{"tasks": ["dungeon"], "stop": dungeon_stop, **extra}]
        if switches:
            switch_stop = stop if stop in ("clock", "minutes") else "manual"
            steps.append({"tasks": switches, "stop": switch_stop, **extra})
        return steps
    return [{"tasks": tasks, "stop": stop, **extra}]


def _switch_group(step: dict) -> bool:
    tasks = step.get("tasks") or []
    return bool(tasks) and all(task in _SWITCH_TASKS for task in tasks)


def _schedule_command(raw: str) -> dict | None:
    """解析「副本刷到没票就开挂机」这类多步编排；单步指令交给原有规则。"""
    plain = re.sub(r"\s+", "", str(raw or ""))
    if not any(word in plain for word in _SCHEDULE_SEQ_WORDS):
        return None
    segments = [part for part in _SCHEDULE_SPLIT_RE.split(plain) if part]
    if len(segments) < 2:
        return None
    steps: list[dict] = []
    for segment in segments:
        for step in _schedule_step(segment):
            # 一直接着说的两个开关（挂机、扫货）本来就是同时开：
            # 合成一步，否则前一个开关永远等不到结束，后面的步骤不会执行。
            if steps and _switch_group(steps[-1]) and _switch_group(step) \
                    and steps[-1].get("stop") == "manual":
                merged = list(steps[-1]["tasks"])
                merged += [task for task in step["tasks"] if task not in merged]
                steps[-1] = {**step, "tasks": merged}
                continue
            # 同一个任务先说“去挂机”再说“挂机到5点”：以有条件的为准。
            if steps and steps[-1].get("tasks") == step.get("tasks"):
                if (steps[-1].get("stop") in ("natural", "manual")
                        and step.get("stop") in ("clock", "minutes")):
                    steps[-1] = step
                    continue
            steps.append(step)
    if len(steps) < 2:
        return None
    return {"tool": "schedule", "steps": steps}


def parse_command(text: str) -> dict:
    """规则解析固定指令；无法识别时交给模型。"""
    raw = str(text or "").strip()
    plain = re.sub(r"\s+", "", raw)
    if not plain:
        return {"tool": "unknown"}
    if plain.lower() in ("帮助", "help", "指令", "命令", "私聊帮助", "发送帮助", "发消息帮助"):
        return {"tool": "help"}
    send = _send_command(raw)
    if send:
        return send
    # 手动背包统计要在多实例统计之前判，否则「开始统计/结束统计」会被当成角色名。
    manual_loot = _manual_loot_command(plain)
    if manual_loot:
        return manual_loot
    auto_deal = _auto_deal_command(plain)
    if auto_deal:
        return auto_deal
    inventory = _inventory_query(plain)
    if inventory is not None:
        return {"tool": "bag_items", "keyword": inventory}
    if plain in ("状态", "查看状态", "实例状态", "status"):
        return {"tool": "status"}
    if re.search(r"(?:另外|另一|其他|别的|所有|全部|各个).{0,3}(?:号|角色|实例)", plain):
        if any(word in plain for word in ("状态", "怎么样", "情况", "呢", "吗")):
            return {"tool": "status_all"}
    # 「恢复挂机」不能落到单条开关（那里没有开关词，只会提示），单独识别成解除避让。
    if any(word in plain for word in ("解除避让", "恢复挂机", "恢复打怪",
                                      "继续打怪", "别站街", "恢复攻击", "恢复战斗")):
        return {"tool": "watch_guard", "resume": True}
    # 调度相关要在实例统计之前判：「调度状态」会被统计规则当成角色名。
    if "调度" in plain:
        if _switch(plain) is False:
            return {"tool": "schedule", "enabled": False}
        if any(word in plain for word in ("继续", "恢复", "接着", "开启", "开始", "启动")):
            return {"tool": "schedule", "resume": True}
    if plain in ("调度状态", "任务调度", "查看调度", "编排状态", "调度"):
        return {"tool": "schedule_status"}
    # “掉落统计/刷了什么”要在实例统计之前判，否则会被当成多开统计的角色名。
    if _loot_query(plain):
        return {"tool": "loot_stats"}
    multi_account = bool(re.search(
        r"(?:两个|两个号|多个|所有|全部|各个|每个|其他|另外|另一)", plain))
    if multi_account and any(word in plain for word in
                             ("统计", "状态", "情况", "进度")):
        if "副本" in plain:
            return {"tool": "instance_stats", "kind": "dungeon"}
        if "扫货" in plain or "统计" in plain:
            return {"tool": "instance_stats", "kind": "sweep"}
        return {"tool": "instance_stats", "kind": "status"}
    named = _stats_targets(plain)
    if named:
        if "副本" in plain:
            kind = "dungeon"
        elif "扫货" in plain or "统计" in plain:
            kind = "sweep"
        else:
            kind = "status"
        return {"tool": "instance_stats", "kind": kind, "targets": named}
    if "扫货" in plain and any(word in plain for word in
                                ("统计", "状态", "进度", "怎么样", "情况")):
        return {"tool": "sweep_stats"}
    if "副本" in plain and any(word in plain for word in
                                ("统计", "状态", "进度", "怎么样", "情况")):
        return {"tool": "dungeon_stats"}
    schedule = _schedule_command(raw)
    if schedule:
        return schedule
    multi_tasks = _multi_task_command(plain)
    if multi_tasks:
        return multi_tasks
    if "普通挂机" in plain:
        return {"tool": "farm", "enabled": _switch(plain)}
    if any(word in plain for word in ("范围挂机", "巡图", "跑图", "挂机",
                                      "打怪", "刷怪", "练级")):
        return {"tool": "range_farm", "enabled": _switch(plain)}
    if "任务" in plain:
        return {"tool": "task", "enabled": _switch(plain)}
    if "扫货" in plain:
        return {"tool": "trade_sweep", "enabled": _switch(plain)}
    if "副本" in plain:
        return {"tool": "dungeon", "enabled": _switch(plain)}
    return {"tool": "unknown"}


_MUTATING_TOOLS = ("farm", "range_farm", "task", "trade_sweep", "dungeon",
                   "schedule", "send_chat", "toggle_tasks")
# 一句话里同时开/关多个任务：开挂机和扫货。
_TASK_WORDS = (
    ("farm", ("普通挂机",)),
    ("range_farm", ("挂机", "巡图", "打怪", "刷怪", "练级")),
    ("trade_sweep", ("扫货",)),
    ("dungeon", ("副本", "刷本")),
    ("task", ("任务",)),
)


def _multi_task_command(plain: str) -> dict | None:
    """识别“开挂机和扫货”这类一次操作多个任务的说法。"""
    enabled = _switch(plain)
    if enabled is None:
        return None
    tasks: list[str] = []
    for task, words in _TASK_WORDS:
        if any(word in plain for word in words):
            if task not in tasks:
                tasks.append(task)
    if "普通挂机" in plain and "range_farm" in tasks:
        # “普通挂机”里也含“挂机”，不能算成范围挂机。
        tasks.remove("range_farm")
    if len(tasks) < 2:
        return None
    return {"tool": "toggle_tasks", "tasks": tasks, "enabled": enabled}
# 「张三状态」这种名字后面直接接指令的写法，只有这些词才认。
_TARGET_COMMAND_WORDS = (
    "状态", "查看状态", "实例状态", "挂机", "开挂机", "关挂机", "普通挂机",
    "范围挂机", "巡图", "副本", "扫货", "任务", "调度", "背包", "库存", "物品",
    "还有", "还剩", "剩余", "剩", "发", "在", "世界", "区域", "附近", "队伍",
    "帮派", "喇叭", "私聊", "密聊", "停止", "停", "别", "恢复", "解除", "继续",
    "查看", "看下", "看看", "看", "帮助", "开启", "开始", "打开", "关闭", "关掉",
    "结束", "统计", "刷", "掉落", "道具", "收获",
)
# 这些是“多实例统计”的固定说法，不能按角色名路由，否则输出格式变了。
_MULTI_STATS_WORDS = ("副本统计", "扫货统计", "副本状态", "扫货状态",
                      "副本进度", "扫货进度", "副本情况", "扫货情况")
# 微信问“这轮刷了什么”：统计微信开启的挂机、副本里新增的道具。
_LOOT_QUERY_WORDS = (
    "刷了什么", "刷了啥", "刷了些啥", "刷到啥", "刷到什么", "刷了多少",
    "刷了多少东西", "刷怪统计", "刷怪收获", "掉落统计", "掉落情况",
    "打了什么", "打了啥", "打到什么", "打到啥", "打到了什么", "出了什么",
    "爆了什么", "捡了什么",
    "战利品", "收获", "收益统计", "道具统计", "挂机统计", "统计刷",
    "统计给我", "给我统计", "统计一下", "统计下",
)
_LOOT_QUERY_EXACT = ("统计", "统计看看", "看看统计", "统计看看刷了啥")
_LOOT_BAN_WORDS = ("扫货", "购买", "交易行", "副本统计")


def _loot_query(plain: str) -> bool:
    """识别要“这轮刷了什么”的提问；扫货/副本统计仍走原有多实例统计。"""
    if any(word in plain for word in _LOOT_BAN_WORDS):
        return False
    if plain in _LOOT_QUERY_EXACT:
        return True
    return any(word in plain for word in _LOOT_QUERY_WORDS)


def _describe(parsed: dict) -> str:
    """把工具调用描述成一句人话，用于向用户确认。"""
    text = _describe_body(parsed)
    target = str(parsed.get("target") or "").strip()
    return f"{target}：{text}" if target else text


def _describe_body(parsed: dict) -> str:
    tool = str(parsed.get("tool") or "")
    enabled = parsed.get("enabled")
    if tool == "toggle_tasks":
        names = {"farm": "普通挂机", "range_farm": "范围挂机", "task": "自动任务",
                 "trade_sweep": "扫货", "dungeon": "副本"}
        tasks = "、".join(names.get(str(task), str(task))
                          for task in parsed.get("tasks") or [])
        if enabled is None:
            # 开关词没听清时不能说成“关闭”：确认文案会和真正执行的方向相反。
            return f"开关：{tasks}"
        return f"{'开启' if enabled else '关闭'}：{tasks}"
    if tool in ("farm", "range_farm", "task", "trade_sweep", "dungeon"):
        names = {"farm": "普通挂机", "range_farm": "范围挂机", "task": "自动任务",
                 "trade_sweep": "扫货", "dungeon": "副本"}
        if enabled is None:
            return f"开关{names[tool]}"
        return f"{'开启' if enabled else '关闭'}{names[tool]}"
    if tool == "send_chat":
        if parsed.get("stop"):
            return "停止循环发言"
        label = {"near": "附近", "area": "区域", "world": "世界", "team": "队伍",
                 "guild": "帮派", "horn": "喇叭", "private": "私聊"}.get(
            str(parsed.get("channel") or ""), "聊天")
        to = str(parsed.get("to") or "").strip()
        target = f" 给 {to}" if to else ""
        try:
            seconds = float(parsed.get("interval_seconds") or 0)
        except (TypeError, ValueError):
            seconds = 0.0
        if seconds >= 5:
            span = f"每 {seconds:g} 秒" if seconds < 60 else f"每 {seconds / 60:g} 分钟"
            times = int(parsed.get("times") or 0)
            limit = f"，共 {times} 次" if times > 0 else ""
            return f"{span}在{label}{target}发送：{parsed.get('text') or ''}{limit}"
        return f"在{label}{target}发送：{parsed.get('text') or ''}"
    if tool == "watch_guard":
        return "解除监测避让、恢复挂机"
    if tool == "manual_loot":
        return "记录背包镜像" if parsed.get("action") == "start" else "结束背包统计"
    if tool == "auto_deal":
        if parsed.get("enabled") is None:
            return "查看自动交易状态"
        return "开启自动交易" if parsed.get("enabled") else "关闭自动交易"
    if tool == "deal_history":
        return "查看成交记录"
    if tool == "bag_items":
        keyword = str(parsed.get("keyword") or "").strip()
        return f"查背包里的{keyword}" if keyword else "查背包道具"
    if tool == "loot_stats":
        return "查看这轮刷到的道具"
    if tool == "schedule":
        from tools.task_schedule import describe_steps, parse_steps
        if parsed.get("resume"):
            return "继续上次的调度"
        if not parsed.get("enabled", True) or not parsed.get("steps"):
            return "关闭任务调度"
        return "调度：" + describe_steps(parse_steps(parsed), brief=True)
    return tool


def _parse_choice(text: str) -> int | None:
    match = re.fullmatch(r"\s*(\d{1,2})\s*[.。)）]?\s*", str(text or ""))
    return int(match.group(1)) if match else None


_CLARIFY_META_WORDS = ("一句", "简短", "确认问题", "clarify", "json", "提示词")


def _clean_clarify(value) -> str:
    """模型偶尔把提示词原样吐回来（“一句简短的确认问题”），这种直接丢掉。"""
    text = str(value or "").strip().strip("“”\"'")
    if not 4 <= len(text) <= 24:
        return ""
    if any(word in text.lower() for word in _CLARIFY_META_WORDS):
        return ""
    return text


def _clarify_candidates(text: str) -> list[tuple[dict, str]]:
    """按原话提到的东西给最多 3 个选项，再加取消。"""
    plain = re.sub(r"\s+", "", str(text or ""))
    options: list[tuple[dict, str]] = []
    if any(word in plain for word in ("号", "实例", "角色", "另外", "其他",
                                      "所有", "全部", "各个", "每个")):
        options.append(({"tool": "status_all"}, "所有号状态"))
    if any(word in plain for word in ("两个", "多个", "所有", "全部", "各个", "每个")):
        options += [
            ({"tool": "instance_stats", "kind": "sweep"}, "所有号扫货统计"),
            ({"tool": "instance_stats", "kind": "dungeon"}, "所有号副本统计"),
        ]
    if "普通挂机" in plain:
        options += [
            ({"tool": "farm", "enabled": True}, "开普通挂机"),
            ({"tool": "farm", "enabled": False}, "关普通挂机"),
        ]
    elif any(word in plain for word in ("范围", "巡图", "跑图", "挂机",
                                        "打怪", "刷怪", "练级", "砍", "怪")):
        options += [
            ({"tool": "range_farm", "enabled": True}, "开挂机（巡图）"),
            ({"tool": "range_farm", "enabled": False}, "关挂机"),
        ]
    if "扫货" in plain:
        options += [
            ({"tool": "trade_sweep", "enabled": True}, "开扫货"),
            ({"tool": "trade_sweep", "enabled": False}, "关扫货"),
            ({"tool": "sweep_stats"}, "扫货统计"),
        ]
    if any(word in plain for word in ("副本", "刷本", "下本")):
        options += [
            ({"tool": "dungeon", "enabled": True}, "开副本"),
            ({"tool": "dungeon", "enabled": False}, "关副本"),
        ]
    if "任务" in plain:
        options += [
            ({"tool": "task", "enabled": True}, "开任务"),
            ({"tool": "task", "enabled": False}, "关任务"),
        ]
    if not options:
        # 没提到具体能力：给一份常用的全量快捷项，省得再打字。
        options = [
            ({"tool": "status"}, "状态"),
            ({"tool": "range_farm", "enabled": True}, "开挂机（巡图）"),
            ({"tool": "range_farm", "enabled": False}, "关挂机"),
            ({"tool": "farm", "enabled": True}, "开普通挂机"),
            ({"tool": "trade_sweep", "enabled": True}, "开扫货"),
            ({"tool": "trade_sweep", "enabled": False}, "关扫货"),
            ({"tool": "dungeon", "enabled": True}, "开副本"),
            ({"tool": "dungeon", "enabled": False}, "关副本"),
        ]
    else:
        options = options[:3]
    options.append(({"tool": "_cancel"}, "取消"))
    return options


def _options_text(options: list[tuple[dict, str]]) -> str:
    """把选项排成一行到两行，避免一长串难读。"""
    parts = [f"{index} {label}"
             for index, (_parsed, label) in enumerate(options, 1)]
    if len(parts) > 4:
        half = (len(parts) + 1) // 2
        return " · ".join(parts[:half]) + "\n" + " · ".join(parts[half:])
    return " · ".join(parts)


class _SharedPoller:
    """全进程唯一的长轮询线程：多开时所有面板共用，避免同一个游标被抢。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._hosts: list["CommandHost"] = []
        self._thread: threading.Thread | None = None

    def hosts(self) -> list["CommandHost"]:
        with self._lock:
            return list(self._hosts)

    def attach(self, host: "CommandHost") -> None:
        with self._lock:
            if host not in self._hosts:
                self._hosts.append(host)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, daemon=True, name="clawbot-poll")
                self._thread.start()

    def detach(self, host: "CommandHost") -> None:
        with self._lock:
            if host in self._hosts:
                self._hosts.remove(host)

    def primary(self) -> "CommandHost | None":
        with self._lock:
            return self._hosts[0] if self._hosts else None

    def _run(self) -> None:
        from tools import clawbot

        while True:
            if self.primary() is None:
                time.sleep(0.2)
                continue
            try:
                binding = clawbot.fetch_updates(timeout=35)
            except Exception:  # noqa: BLE001
                time.sleep(5)
                continue
            for text in binding.pop("_incoming", []):
                handler = self.primary()
                if handler is None:
                    break
                try:
                    handler.handle_text(text)
                except Exception:  # noqa: BLE001 — 单条指令失败不影响后续
                    pass


_POLLER = _SharedPoller()


def stop_all_command_hosts() -> None:
    """微信指令总开关关闭时，所有面板的拉取一起停。"""
    for host in _POLLER.hosts():
        host.stop()


class CommandHost:
    """常驻长轮询微信指令，执行结果发回同一会话。

    同一个进程里只保留一条拉取线程：多开时每个面板都会建一个 CommandHost，
    如果各自拉取，会用同一个 ``get_updates_buf`` 抢消息 —— 同一句话被执行多次，
    旧消息也会被反复读出来。
    """

    def __init__(self, panel) -> None:
        self.panel = panel
        self._stop = threading.Event()
        self._pending: tuple[float, list[tuple[dict, str]], str] | None = None

    def start(self) -> None:
        _POLLER.attach(self)

    def stop(self) -> None:
        self._stop.set()
        _POLLER.detach(self)

    def handle_text(self, text: str) -> None:
        """执行一条入站消息并把结果发回同一会话（由共享拉取线程调用）。"""
        if self._stop.is_set():
            return
        from tools import clawbot
        reply, category, target = self._execute(text)
        panel = target or self.panel
        try:
            from app.core.logging import disk_operation_log
            head = (reply or "").splitlines()[0] if reply else ""
            disk_operation_log(
                "ClawBot指令",
                f"[{self._panel_owner(panel)}] 收到：{text!r} → 【{category}】{head}")
        except Exception:  # noqa: BLE001
            pass
        if not reply:
            return
        role = ""
        try:
            role = panel.session.snapshot().role_name or ""
        except Exception:  # noqa: BLE001
            pass
        text = clawbot.format_notice(category, role=role, body=reply)
        shot = None
        if category == "状态" and verbose_diagnostics():
            # 源码调试时用对应窗口的截图检查状态回复。
            try:
                from tools import clawbot_shot
                shot = clawbot_shot.capture_shot(panel.session.pid, tag="status")
            except Exception:  # noqa: BLE001
                shot = None
        try:
            if shot is not None:
                clawbot.send_text_and_image(text, shot)
            else:
                clawbot.send_text(text)
        except Exception:  # noqa: BLE001
            pass

    def _execute(self, text: str) -> tuple[str, str, Any]:
        pending = self._pending
        self._pending = None
        if pending is not None:
            started_at, options, origin = pending
            choice = _parse_choice(text)
            if choice is not None and 1 <= choice <= len(options):
                if time.monotonic() - started_at > 120.0:
                    # 过期的选择不执行，把同一批选项再发一次。
                    return self._ask("刚才那组选项超时了，再选一次", options, origin), "确认", None
                parsed = options[choice - 1][0]
                if str(parsed.get("tool")) == "_cancel":
                    return "已取消", "提示", None
                self._log_parsed(text, parsed, "选择")
                category = _category_for(parsed)
                return (self._run_on_ui(parsed, text=origin or text), category,
                        self._target_panel(parsed))
        parsed, from_model = self._interpret(text)
        self._log_parsed(text, parsed, "模型" if from_model else "规则")
        tool = str(parsed.get("tool") or "unknown")
        if tool == "help":
            return HELP, "帮助", None
        if tool == "unknown":
            question = _clean_clarify(parsed.get("clarify"))
            if not question and _parse_choice(text) is not None:
                question = "没在等你选序号了"
            return (self._ask(question or f"没懂「{text[:20]}」",
                              _clarify_candidates(text), text), "确认", None)
        if from_model and tool in _MUTATING_TOOLS:
            # 规则拿不准、由模型清洗出来的开关/发送动作，执行前先确认。
            desc = _describe(parsed)
            self._pending = (time.monotonic(),
                             [(parsed, desc), ({"tool": "_cancel"}, "取消")], text)
            return f"要「{desc}」？回1确认，2取消", "确认", None
        category = _category_for(parsed)
        return self._run_on_ui(parsed, text=text), category, self._target_panel(parsed)

    def _ask(self, question: str, options: list[tuple[dict, str]],
             origin: str = "") -> str:
        """记下这组选项，返回可读的提问。"""
        self._pending = (time.monotonic(), options, origin)
        return f"{question}，回数字：\n{_options_text(options)}"

    def _panel_owner(self, panel: Any) -> str:
        """日志里的实例标识：目标面板自己会带 PID 和角色名。"""
        try:
            return panel._owner_label()
        except Exception:  # noqa: BLE001
            return "未知实例"

    def _log_parsed(self, text: str, parsed: dict, source: str) -> None:
        """把模型/规则给出的指令和调度计划都落到 operation 日志，方便回看。"""
        try:
            from app.core.logging import disk_operation_log
            panel = (self._target_panel(parsed) if parsed.get("target")
                     else getattr(self, "panel", None))
            owner = self._panel_owner(panel) if panel is not None else ""
            prefix = f"[{owner}] " if owner else ""
            detail = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
            disk_operation_log("ClawBot理解", f"{prefix}{source}「{text}」→ {detail}")
            if str(parsed.get("tool")) == "schedule" and parsed.get("steps"):
                from tools.task_schedule import describe_steps, parse_steps
                disk_operation_log(
                    "ClawBot规划", f"{prefix}调度计划：{describe_steps(parse_steps(parsed))}")
        except Exception:  # noqa: BLE001
            pass

    def _interpret(self, text: str) -> tuple[dict, bool]:
        """先拆出“张三 状态”这类角色名前缀，再交给模型/规则理解。"""
        panel, body = self._split_panel_target(text)
        parsed, from_model = self._interpret_body(body)
        if panel is not None:
            tool = str(parsed.get("tool") or "unknown")
            if tool not in ("unknown", "help", "instance_stats", "status_all"):
                parsed = dict(parsed, target=self._panel_role_name(panel))
        return parsed, from_model

    def _panel_role_name(self, panel: Any) -> str:
        try:
            return str(panel.session.snapshot().role_name or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _split_panel_target(self, text: str) -> tuple[Any, str]:
        """把「张三 状态」「张三还有多少牌子」拆成目标实例和真正的指令。

        只有名字后面紧跟空格/的/号，或者直接是已知指令词时才当成目标实例，
        避免把「张三你好吗」这种聊天内容误判成指令。
        """
        raw = str(text or "").strip()
        if not raw:
            return None, raw
        try:
            panels = self.panel._all_panels() or [self.panel]
        except Exception:  # noqa: BLE001
            panels = [self.panel]
        for panel in panels:
            role = self._panel_role_name(panel)
            if len(role) < 2 or not raw.startswith(role) or len(raw) == len(role):
                continue
            rest = raw[len(role):]
            stripped = rest.lstrip()
            separator = rest[:len(rest) - len(stripped)]
            if not separator:
                # “张三也开挂机”里的“也/再/都/去”只是连接词。
                for filler in ("也", "再", "都", "去", "顺便", "一起", "帮", "给我"):
                    if rest.startswith(filler):
                        rest = rest[len(filler):]
                        stripped = rest.lstrip()
                        separator = rest[:len(rest) - len(stripped)]
                        break
            if separator or rest.startswith(("的", "号")):
                body = stripped.lstrip("的号,，:： ")
            elif rest.startswith(_TARGET_COMMAND_WORDS):
                body = rest
            else:
                continue
            body = body.strip()
            if body.startswith(_MULTI_STATS_WORDS):
                # 「张三的副本统计」这类交给多实例统计规则，保持原有输出。
                continue
            if body:
                return panel, body
        return None, raw

    def _target_panel(self, parsed: dict) -> Any:
        """按 parsed["target"] 找目标实例；没指定就用主实例（解析不到返回 None）。"""
        name = str(parsed.get("target") or "").strip()
        if not name:
            return self.panel
        try:
            panels = self.panel._clawbot_pick_panels([name])
        except Exception:  # noqa: BLE001
            panels = []
        return panels[0] if panels else None

    def _interpret_body(self, text: str) -> tuple[dict, bool]:
        """明确聊天句式直接用规则；其它消息由模型理解并与规则校对。"""
        rule = parse_command(text)
        if rule.get("tool") in ("send_chat", "help"):
            # 收件人、频道、原文和循环次数都由明确句式决定，不让模型改写。
            return rule, False
        try:
            from tools import llm_decision
            model_result = llm_decision.interpret_command(text)
        except Exception:  # noqa: BLE001
            model_result = None
        if isinstance(model_result, dict):
            if rule.get("tool") in ("manual_loot", "auto_deal", "deal_history"):
                # 这几条是固定句式，模型容易抢成查背包/掉落统计/实例统计。
                return rule, False
            if (rule.get("tool") in ("bag_items", "loot_stats")
                    and model_result.get("tool") != rule.get("tool")):
                # 模型对“牌子/铁”“刷了什么”这类固定问法不敏感，规则命中时以规则为准。
                return rule, False
            if (model_result.get("tool") == "loot_stats"
                    and rule.get("tool") not in ("unknown", "loot_stats")):
                # 反过来也别让模型把“扫货统计/副本统计”抢成道具增量统计。
                return rule, False
            if rule.get("tool") == "toggle_tasks":
                # “开/关挂机和扫货”是固定句式，模型经常只认一个或把开关词看反。
                return rule, False
            if rule.get("tool") in ("dungeon", "farm", "range_farm", "trade_sweep", "task"):
                # 开关挂机/副本/扫货/任务也是固定句式：模型容易把“开启副本”
                # 当成统计，或者把开关方向弄反，规则命中时以规则为准。
                return rule, False
            if model_result.get("tool") not in (None, "", "unknown"):
                # 规则也独立得出同一个动作：说明是固定句式，直接执行不用二次确认。
                same = (rule.get("tool") == model_result.get("tool")
                        and str(rule.get("enabled")) == str(model_result.get("enabled")))
                return model_result, not same
            if rule.get("tool") != "unknown":
                return rule, False
            return model_result, True
        if rule.get("tool") != "unknown":
            return rule, False
        return {"tool": "unknown"}, True

    def _run_on_ui(self, parsed: dict, timeout: float = 15.0, text: str = "") -> str:
        result: dict = {}
        event = threading.Event()
        panel = self._target_panel(parsed)
        if panel is None:
            return f"没找到角色「{parsed.get('target')}」对应的实例"

        def invoke() -> None:
            try:
                result["text"] = panel._clawbot_execute_command(parsed)
            except Exception as exc:  # noqa: BLE001
                result["text"] = f"执行失败：{exc}"
            else:
                # 只记到真正执行的这个号的面板日志里，其他实例不显示。
                try:
                    panel._clawbot_log_command(text, result["text"])
                except Exception:  # noqa: BLE001
                    pass
            finally:
                event.set()

        # ``tkinter.after`` 在其他线程调用时仍会同步等待 Tcl 主线程；若
        # 主线程正在处理长事件，调用者会卡在 after() 里，下面的 timeout
        # 根本来不及生效。复用宿主的线程安全队列，由 Tk 主循环统一执行。
        host = getattr(panel, "_host", None)
        post_main = getattr(host, "_post_main", None)
        if not callable(post_main):
            return "面板不可用：主线程任务队列未就绪"
        try:
            post_main(invoke)
        except Exception as exc:  # noqa: BLE001
            return f"面板不可用：{exc}"
        event.wait(timeout)
        return result.get("text", "执行超时")
