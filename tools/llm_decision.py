# -*- coding: utf-8 -*-
"""本地决策层（llama.cpp llama-server，按需下载、可切换模型）。

运行时：runtime/tools/llama/llama-server.exe（约 30-50MB）
模型：  runtime/models/<模型目录>/<gguf>，见 MODELS 注册表。
模型和运行时在程序安装根目录的 runtime 下，不随程序打包。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from tools import local_llama

from app.core.build_profile import is_source_runtime
from common.paths import MODEL_DIR, local_root

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PATH = local_root(ROOT) / "runtime" / "reports" / "model_settings.json"
BASE_URL = local_llama.BASE_URL
DEFAULT_HF_ENDPOINT = "https://hf-mirror.com"
_SETUP_LOCK = threading.Lock()

MODELS: dict[str, dict] = {
    "qwen2.5-0.5b": {
        "name": "Qwen2.5-0.5B Instruct Q4_0",
        "repo": "Qwen/Qwen2.5-0.5B-Instruct-GGUF",
        "file": "qwen2.5-0.5b-instruct-q4_0.gguf",
        "dir": "Qwen2.5-0.5B-Instruct",
        "size_mb": 428,
        "ctx": 2048,
        "no_think": False,
    },
    "qwen3-0.6b": {
        "name": "Qwen3-0.6B Instruct Q4_K_M",
        "repo": "unsloth/Qwen3-0.6B-GGUF",
        "file": "Qwen3-0.6B-Q4_K_M.gguf",
        "dir": "Qwen3-0.6B-Instruct",
        "size_mb": 460,
        "ctx": 2048,
        "no_think": True,
    },
}
DEFAULT_MODEL_ID = "qwen3-0.6b"

SYSTEM_PROMPT = (
    "你是游戏聊天助手。私聊原文会转发给玩家，只在有实质内容时给出可直接发送的简短回复。"
    "对‘好的’‘嗯’‘收到’等确认、寒暄结束语返回 ignore，reply 留空。"
    "不要把‘消息已确认’这类描述写进 reply。"
    "只输出一个 JSON 对象，不要解释："
    '{"action":"notify|ignore|reply","reason":"简短原因","reply":"可选的中文回复"}'
)


class ModelUnavailable(RuntimeError):
    """运行时、模型或服务尚未就绪。"""


def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(settings: dict) -> None:
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = SETTINGS_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, SETTINGS_PATH)


def enabled() -> bool:
    return bool(load_settings().get("decision_enabled", True))


def active_model_id() -> str:
    model_id = str(load_settings().get("active_model") or "").strip()
    return model_id if model_id in MODELS else DEFAULT_MODEL_ID


def set_active_model(model_id: str) -> bool:
    """切换当前模型；返回是否变化。下次 warm_up 会按新模型重启服务。"""
    if model_id not in MODELS:
        return False
    settings = load_settings()
    if settings.get("active_model") == model_id:
        return False
    settings["active_model"] = model_id
    save_settings(settings)
    return True


def model_path(model_id: str | None = None) -> Path:
    cfg = MODELS[model_id or active_model_id()]
    return MODEL_DIR / cfg["dir"] / cfg["file"]


def models() -> list[dict]:
    """给设置页展示的模型列表（不触发下载）。"""
    active = active_model_id()
    return [{
        "id": model_id,
        "name": cfg["name"],
        "size_mb": cfg["size_mb"],
        "downloaded": model_path(model_id).is_file(),
        "active": model_id == active,
    } for model_id, cfg in MODELS.items()]


def model_downloaded(model_id: str | None = None) -> bool:
    return model_path(model_id).is_file()


def status() -> dict:
    model_id = active_model_id()
    cfg = MODELS[model_id]
    if not local_llama.server_installed():
        return {
            "ready": False,
            "reason": "missing_runtime",
            "model": model_id,
            "model_name": cfg["name"],
            "hint": ("请运行 python tools/install_llama.py 安装 Windows x64 运行时"
                     if is_source_runtime() else "缺少 llama.cpp，点击“补下载模型”自动安装"),
        }
    if not model_downloaded(model_id):
        return {"ready": False, "reason": "not_downloaded", "model": model_id,
                "model_name": cfg["name"], "size_mb": cfg["size_mb"]}
    if not local_llama.ready():
        return {
            "ready": False,
            "reason": "service_stopped",
            "model": model_id,
            "model_name": cfg["name"],
            "hint": "模型已下载，点击“补下载模型”启动 llama-server",
        }
    loaded = local_llama.server_model_path()
    if loaded:
        try:
            same = (os.path.normcase(Path(loaded).resolve())
                    == os.path.normcase(model_path(model_id).resolve()))
        except OSError:
            same = False
        if not same:
            return {"ready": False, "reason": "model_mismatch",
                    "model": model_id, "model_name": cfg["name"],
                    "loaded": loaded,
                    "hint": "当前服务加载的是其它模型，点“补下载模型”会按当前选择重启服务"}
    return {"ready": True, "path": str(model_path(model_id)),
            "model": model_id, "model_name": cfg["name"]}


def _download_direct(cfg: dict, target: Path, on_progress: local_llama.DownloadProgress | None) -> None:
    """Stream to the program directory without a separate download cache."""
    endpoint = (os.environ.get("HF_ENDPOINT") or DEFAULT_HF_ENDPOINT).rstrip("/")
    url = f"{endpoint}/{cfg['repo']}/resolve/main/{cfg['file']}"
    request = urllib.request.Request(url, headers={"User-Agent": "xyjz-helper"})
    temp = None
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            header = response.headers.get("Content-Length", "").strip()
            total = int(header) if header.isascii() and header.isdecimal() else None
            received = 0
            if on_progress:
                on_progress(0, total)
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as output:
                temp = Path(output.name)
                while chunk := response.read(256 * 1024):
                    output.write(chunk)
                    received += len(chunk)
                    if on_progress:
                        on_progress(received, total)
            if not received or (total is not None and received != total):
                raise ValueError("收到的模型文件不完整")
        if not target.is_file():
            os.replace(temp, target)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def download_model(model_id: str | None = None, *,
                   on_progress: local_llama.DownloadProgress | None = None) -> Path:
    """下载 GGUF 模型到 runtime/models；不启动服务。"""
    model_id = model_id or active_model_id()
    cfg = MODELS[model_id]
    target = model_path(model_id)
    if target.is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        _download_direct(cfg, target, on_progress)
    except Exception as exc:  # noqa: BLE001
        raise ModelUnavailable(f"模型下载失败：{exc}") from exc
    return target


def prepare_model(*, on_progress: Callable[[str, int, int | None], None]) -> None:
    """The explicit download button provisions components and starts the selected model."""
    if not _SETUP_LOCK.acquire(blocking=False):
        raise ModelUnavailable("已有模型下载或启动任务正在运行，请稍候")
    try:
        model_id = active_model_id()
        if not is_source_runtime() and not local_llama.server_installed():
            stage = "下载 llama.cpp"
            on_progress(stage, 0, None)
            try:
                local_llama.download_runtime(
                    on_progress=lambda received, total: on_progress(stage, received, total))
            except Exception as exc:
                raise ModelUnavailable(f"llama.cpp 下载或安装失败：{exc}") from exc
        if not model_downloaded(model_id):
            stage = "下载模型"
            on_progress(stage, 0, None)
        target = download_model(model_id, on_progress=lambda received, total: on_progress("下载模型", received, total))
        on_progress("启动模型服务", 0, None)
        try:
            local_llama.ensure_server(target, ctx=MODELS[model_id]["ctx"])
        except Exception as exc:
            raise ModelUnavailable(f"启动模型服务失败：{exc}") from exc
    finally:
        _SETUP_LOCK.release()


def warm_up() -> dict:
    model_id = active_model_id()
    cfg = MODELS[model_id]
    try:
        local_llama.ensure_server(model_path(model_id), ctx=cfg["ctx"])
    except Exception as exc:  # noqa: BLE001
        return {"ready": False, "reason": "error", "error": str(exc)}
    return status()


def _api(path: str, payload: dict | None = None, *, timeout: float = 60.0) -> dict:
    url = f"{BASE_URL}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ModelUnavailable(f"llama-server 未连接：{exc}") from exc
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelUnavailable("llama-server 返回内容不是 JSON") from exc
    if not isinstance(result, dict):
        raise ModelUnavailable("llama-server 返回格式无效")
    return result


def _chat_payload(system: str, user: str, *, temperature: float,
                  max_tokens: int) -> dict:
    """统一的对话请求体；Qwen3 关闭思考并追加 /no_think。"""
    model_id = active_model_id()
    cfg = MODELS[model_id]
    no_think = bool(cfg.get("no_think"))
    payload = {
        "model": model_id,
        "messages": [
            {"role": "system",
             "content": system + ("\n/no_think" if no_think else "")},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    if no_think:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    return payload


def _strip_think(content: str) -> str:
    """去掉模型可能带出的思考段，只留最终回答。"""
    text = str(content or "")
    for marker in ("<｜end▁of▁thinking｜>", "<｜end▁of▁thinking｜>"):
        if marker in text:
            text = text.rsplit(marker, 1)[1]
    return text.strip()


def _parse_action(content: str) -> dict:
    text = _strip_think(content)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return {"action": "ignore", "reason": "模型输出不是 JSON", "reply": ""}
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return {"action": "ignore", "reason": "模型输出不是 JSON", "reply": ""}
    if not isinstance(data, dict):
        return {"action": "ignore", "reason": "模型输出格式无效", "reply": ""}
    action = str(data.get("action") or "ignore").strip().lower()
    if action not in ("notify", "ignore", "reply"):
        action = "ignore"
    return {
        "action": action,
        "reason": str(data.get("reason") or "")[:200],
        "reply": str(data.get("reply") or "")[:200],
    }


CLASSIFY_PROMPT = (
    "判断游戏聊天消息的类型，只输出 JSON："
    '{"category":"anomaly|quiz|chat","notify":true|false,"reason":"简短原因"}。'
    "先看发送者及消息原文，不要凭普通玩家名字或负面语气推测官方身份。"
    "anomaly=明确的审核通知、要求配合巡查、封号处罚或针对账号/人身的实际威胁、诈骗；"
    "普通抱怨、游戏环境评价、转述或讨论封号/巡查而没有具体威胁，一律 chat。"
    "quiz=答题、算术题、选择题、抢答；"
    "chat=普通聊天，以及广告、拉群、加群、充钱、代练等推广消息。"
    "notify 表示是否值得提醒玩家：只有审核/封号/巡查/威胁/答题才设 true，"
    "广告引流一律设 false。"
    "示例："
    '“审核部门3+3”->{"category":"quiz","notify":true,"reason":"审核答题"}；'
    '“3+2=几”->{"category":"quiz","notify":true,"reason":"算术题"}；'
    '“本区最大搬砖V群：cpddr7”->{"category":"chat","notify":false,"reason":"广告引流"}；'
    '“全是让充钱的”->{"category":"chat","notify":false,"reason":"广告引流"}；'
    '“现在环境及其恶劣”-> {"category":"chat","notify":false,"reason":"普通抱怨"}；'
    '“听说最近封号很多”-> {"category":"chat","notify":false,"reason":"普通讨论"}；'
    '“有人一起打副本吗”->{"category":"chat","notify":false,"reason":"普通聊天"}。'
)


def _extract_json(content: str) -> dict:
    text = str(content or "").strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        try:
            data = json.loads(text[start:end + 1]) if start >= 0 and end > start else {}
        except json.JSONDecodeError:
            data = {}
    return data if isinstance(data, dict) else {}


def parse_classify_output(data: dict) -> dict:
    """校验分类结果；类型不合法返回空 dict。"""
    category = str(data.get("category") or "").strip().lower()
    if category not in ("anomaly", "quiz", "chat"):
        return {}
    return {
        "category": category,
        "notify": bool(data.get("notify")),
        "reason": str(data.get("reason") or "").strip()[:80],
    }


def classify_message(text: str, *, role: str = "", channel: str = "",
                     sender: str = "") -> dict:
    """模型判断聊天消息类型；失败返回空 dict，由调用方回退关键词规则。"""
    if not local_llama.ready():
        raise ModelUnavailable("llama-server 尚未启动")
    response = _api("/v1/chat/completions", _chat_payload(
        CLASSIFY_PROMPT,
        f"频道：{channel}\n发送者：{sender}\n内容：{text}",
        temperature=0.0, max_tokens=60))
    choices = response.get("choices") or []
    message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    content = _strip_think(str((message or {}).get("content") or ""))
    return parse_classify_output(_extract_json(content))


def decide(message: str, *, role: str = "", channel: str = "",
           sender: str = "", recent: tuple[str, ...] = (), timeout: float = 60.0) -> dict:
    """返回 {"action": notify|ignore|reply, "reason": ..., "reply": ...}。"""
    if not local_llama.ready():
        raise ModelUnavailable("llama-server 尚未启动")
    lines = [
        f"角色：{role or '未知'}",
        f"频道：{channel}",
        f"发送者：{sender or '未知'}",
        f"消息：{message}",
    ]
    if recent:
        lines.append("最近消息：" + " / ".join(recent[-5:]))
    response = _api("/v1/chat/completions", _chat_payload(
        SYSTEM_PROMPT, "\n".join(lines), temperature=0.2, max_tokens=120), timeout=timeout)
    choices = response.get("choices") or []
    message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else ""
    return _parse_action(str(content or ""))


COMMAND_PROMPT = (
    "把用户的游戏助手指令转换成 JSON。可用工具："
    "status（查本号状态）、status_all（查所有号状态）、"
    "farm（普通挂机）、range_farm（范围挂机）、task（自动任务）、"
    "dungeon（副本）、"
    "toggle_tasks（一次开关多个任务：tasks 取 range_farm/farm/"
    "dungeon/task 的数组，enabled=true 开、false 关；"
    "比如“开挂机和自动任务”“开启挂机和自动任务”都是同时开，"
    "“开/开启/开始/打开”都算开，“关/关闭/关掉”都算关；"
    "这种并列说法是同时开，不要排成 schedule）、"
    "dungeon_stats（本号副本统计）、"
    "instance_stats（多实例统计：kind 取 dungeon=副本统计、"
    "status=状态；targets=角色名或 PID 列表，不填表示所有号）、"
    "send_chat（发聊天：channel 取 near=附近（默认）、area=区域、world=世界、"
    "team=队伍、guild=帮派、horn=喇叭、private=私聊；"
    "text=原话里要发送的内容，必须原样取自用户原话，去掉“帮我/发/在/对/说/喊/发言/说话/一句”"
    "等指令词；私聊时 to=对方角色名；"
    "原话里有“每隔/每 N 秒/分钟/小时”这类循环要求时，必须给 "
    "interval_seconds=间隔（一律换算成整数秒，1分钟=60、1小时=3600），"
    "漏了就等于只发一次；可选 times=总共发几次"
    "（不填就一直重复）；停止循环喊话用 {\"tool\":\"send_chat\",\"stop\":true}）、"
    "bag_items（查背包道具数量：keyword=原话里的物品名，比如“牌子”“铁”；"
    "不说物品名就留空表示全部道具）、"
    "manual_loot（手动背包统计：action=start 表示“开始统计”，拍一份背包镜像；"
    "action=finish 表示“结束统计”，回报这期间的变动，新增在前、减少排最后，"
    "同名绑定/不绑定合并显示，如“生铁 +18（绑 8）”）、"
    "auto_deal（自动交易开关：enabled=true 开启、false 关闭；不带 enabled 表示查看状态）、"
    "deal_history（查看最近的自动交易成交记录）、"
    "loot_stats（统计这轮用微信开启的挂机/副本刷到的道具增量，同名绑定/不绑定合并显示，"
    "如“生铁 +18（绑 8）”，不带参数；"
    "“刷了什么”“掉落统计”“统计给我”都用它）、"
    "schedule（任务调度：steps 是有序步骤数组，每步 task 取 dungeon=副本、"
    "farm=普通挂机（只有明确说“普通挂机”才用）、"
    "range_farm=范围挂机/巡图（用户只说“挂机/打怪/刷怪”就算它）、"
    "task=自动任务；"
    "挂机/巡图和任务都是开关，可以同时开，用 tasks 数组一次给多个（副本不能并排）；"
    "stop 取 no_ticket=没票/没牌子/结束后换下一项、clock=到某个钟点（配 at=HH:MM）、"
    "minutes=跑满几分钟（配 minutes）、manual=一直跑不自动换。"
    "开关类任务没说结束时间就填 manual。"
    "关闭调度用 {\"tool\":\"schedule\",\"enabled\":false}；"
    "继续/恢复上次调度用 {\"tool\":\"schedule\",\"resume\":true}）、"
    "schedule_status（查看调度进度）、"
    "help（帮助）、unknown（无法理解）。"
    "示例："
    '“附近 回答什么”->{"tool":"send_chat","channel":"near","text":"回答什么"}；'
    '“发 大家好”（没说频道就发附近）->{"tool":"send_chat","channel":"near","text":"大家好"}；'
    '“发区域 收人了”->{"tool":"send_chat","channel":"area","text":"收人了"}；'
    '“世界 收人”->{"tool":"send_chat","channel":"world","text":"收人"}；'
    '“每隔 1 分钟在世界发言一次 收人”->{"tool":"send_chat","channel":"world",'
    '"text":"收人","interval_seconds":60}；'
    '“停止发言”->{"tool":"send_chat","stop":true}；'
    '“发私聊 张三 你好”->{"tool":"send_chat","channel":"private","to":"张三",'
    '"text":"你好"}；'
    '“在区域喊一句收人了”->{"tool":"send_chat","channel":"area","text":"收人了"}；'
    '“跟张三说你好”->{"tool":"send_chat","channel":"private","to":"张三","text":"你好"}；'
    '“还有多少牌子”->{"tool":"bag_items","keyword":"牌子"}；'
    '“看看背包”->{"tool":"bag_items","keyword":""}；'
    '“开始统计”->{"tool":"manual_loot","action":"start"}；'
    '“结束统计”->{"tool":"manual_loot","action":"finish"}；'
    '“开启自动交易”->{"tool":"auto_deal","enabled":true}；'
    '“关闭自动交易”->{"tool":"auto_deal","enabled":false}；'
    '“自动交易状态”->{"tool":"auto_deal"}；'
    '“成交记录”->{"tool":"deal_history"}；'
    '“另外一个号呢”->{"tool":"status_all"}；'
    '“看下两个号的副本统计”->{"tool":"instance_stats","kind":"dungeon"}；'
    '“看下张三和李四的副本统计”->'
    '{"tool":"instance_stats","kind":"dungeon","targets":["张三","李四"]}；'
    '“副本刷到没票就开挂机”->{"tool":"schedule","steps":['
    '{"task":"dungeon","stop":"no_ticket"},{"task":"range_farm","stop":"manual"}]}；'
    '“副本刷到没票就开挂机和自动任务”->{"tool":"schedule","steps":['
    '{"task":"dungeon","stop":"no_ticket"},'
    '{"tasks":["range_farm","task"],"stop":"manual"}]}；'
    '“挂机到5点就开始刷本”->{"tool":"schedule","steps":['
    '{"task":"range_farm","stop":"clock","at":"05:00"},'
    '{"task":"dungeon","stop":"natural"}]}；'
    '“帮我把挂机关了”->{"tool":"range_farm","enabled":false}；'
    '“开挂机和自动任务”->{"tool":"toggle_tasks","tasks":["range_farm","task"],'
    '"enabled":true}；'
    '“开启挂机和自动任务”->{"tool":"toggle_tasks","tasks":["range_farm","task"],'
    '"enabled":true}；'
    '“把挂机和自动任务一起打开”->{"tool":"toggle_tasks","tasks":["range_farm","task"],'
    '"enabled":true}；'
    '“关挂机和自动任务”->{"tool":"toggle_tasks","tasks":["range_farm","task"],'
    '"enabled":false}；'
    '“关闭挂机和自动任务”->{"tool":"toggle_tasks","tasks":["range_farm","task"],'
    '"enabled":false}；'
    '“关掉挂机和自动任务”->{"tool":"toggle_tasks","tasks":["range_farm","task"],'
    '"enabled":false}；'
    '“开普通挂机”->{"tool":"farm","enabled":true}。'
    '“刷了什么”->{"tool":"loot_stats"}；'
    '“掉落统计”->{"tool":"loot_stats"}；'
    '“统计给我”->{"tool":"loot_stats"}。'
    "只有用户明确要求发消息时才用 send_chat；提问、抱怨、查状态不要发送。"
    "text 必须来自用户原话，不能改写或编造；"
    "用户只说频道没说内容时，不要把频道名当内容，输出 unknown 并用 clarify 问他要发什么。"
    "如果不确定用户意图，输出 "
    '{"tool":"unknown","clarify":"一句简短的确认问题"}，不要乱猜。'
    "只输出 JSON。"
)


_REMOVED_CAPABILITY_RE = re.compile(
    r"扫货|收购|求购|交易行|转卖|下架|挂单|低吸|高抛|批量提取"
)


def _compact(value: str) -> str:
    """去掉空白和常见标点，用于校验模型输出是否来自用户原话。"""
    return re.sub(r"[\s，。！？、,.!?：:；;～~\"'“”‘’（）()\[\]【】]+", "",
                  str(value or ""))


def _interval_seconds(value) -> int:
    """把模型给的间隔统一换成秒：60、“60”、“1分钟”、“每 2 分钟”都能认。"""
    if value in (None, ""):
        return 0
    text = str(value).strip().lower()
    match = re.search(r"\d+(?:\.\d+)?", text)
    if not match:
        return 0
    seconds = float(match.group(0))
    tail = text[match.end():].lstrip()
    if tail.startswith(("小时", "时", "h")):
        seconds *= 3600
    elif tail.startswith(("分钟", "分", "m")):
        seconds *= 60
    return int(round(seconds))


# 任务 → 原话里必须出现的词，防止模型脑补用户没说的任务。
_TASK_SOURCE_WORDS = {
    "farm": ("普通挂机",),
    "range_farm": ("挂机", "巡图", "打怪", "刷怪", "练级"),
    "dungeon": ("副本", "刷本", "下本"),
    "task": ("任务",),
}
# 调度句里的“刷完挂着机”口语就是普通挂机，校验时放宽，避免把正常计划判成脑补。
_SCHEDULE_TASK_SOURCE_WORDS = {
    **_TASK_SOURCE_WORDS,
    "farm": ("普通挂机", "挂机", "挂着机"),
}
# 真正要排先后才用 schedule；没有这些词说明用户只是想一起开。
_SCHEDULE_SEQ_WORDS = ("就", "再", "然后", "接着", "之后", "以后", "后",
                       "刷完", "做完", "打完", "结束", "没票", "没牌子",
                       "到", "点", "分钟", "小时")


def parse_command_output(text: str, data: dict) -> dict:
    """校验并规范化模型输出的指令 JSON；发送内容必须来自原话。"""
    if _REMOVED_CAPABILITY_RE.search(_compact(text)):
        return {"tool": "unknown"}
    tool = str(data.get("tool") or "unknown") if isinstance(data, dict) else "unknown"
    if tool not in ("status", "status_all", "farm", "range_farm", "task",
                    "dungeon", "dungeon_stats",
                    "instance_stats", "send_chat", "bag_items", "manual_loot",
                    "auto_deal", "deal_history",
                    "loot_stats", "toggle_tasks",
                    "schedule", "schedule_status", "help", "unknown"):
        tool = "unknown"
    clarify = str(data.get("clarify") or "").strip() if isinstance(data, dict) else ""
    if tool == "schedule":
        if isinstance(data, dict) and data.get("enabled") is False:
            return {"tool": "schedule", "enabled": False}
        if isinstance(data, dict) and data.get("resume"):
            return {"tool": "schedule", "resume": True}
        from tools.task_schedule import parse_steps
        steps = parse_steps(data.get("steps") if isinstance(data, dict) else None)
        source = _compact(text)
        # 并列说多个开关是同时开，没有先后词就不排调度。
        if not any(word in source for word in _SCHEDULE_SEQ_WORDS):
            return {"tool": "unknown"}
        # 至少两步、并且原话里确实提到任务，防止模型把普通聊天排成调度。
        if len(steps) < 2 or not any(
                word in source for word in
                ("副本", "刷本", "挂机", "打怪", "任务", "巡图")):
            return {"tool": "unknown"}
        # 每一步的任务都得在原话里出现，别脑补出用户没说的任务。
        for step in steps:
            for task_name in step.tasks:
                words = _SCHEDULE_TASK_SOURCE_WORDS.get(task_name)
                if words and not any(word in source for word in words):
                    return {"tool": "unknown"}
        return {"tool": "schedule", "steps": [step.to_dict() for step in steps]}
    if tool == "toggle_tasks":
        raw_tasks = data.get("tasks") if isinstance(data, dict) else None
        if isinstance(raw_tasks, str):
            raw_tasks = [raw_tasks]
        source = _compact(text)
        selected: list[str] = []
        for item in raw_tasks if isinstance(raw_tasks, list) else []:
            task_name = str(item).strip()
            words = _TASK_SOURCE_WORDS.get(task_name)
            if not words or task_name in selected:
                continue
            if not any(word in source for word in words):
                continue
            selected.append(task_name)
        if len(selected) < 2:
            return {"tool": "unknown"}
        return {"tool": "toggle_tasks", "tasks": selected,
                "enabled": bool(data.get("enabled", True))}
    if tool == "instance_stats":
        source = _compact(text)
        kind = str(data.get("kind") or "status").strip().lower()
        kind_words = {
            "dungeon": ("统计", "副本"),
            "status": ("状态", "情况", "怎么样", "进度", "号"),
        }
        # kind 必须能在原话里找到对应关键词，防止模型把状态问题当成统计。
        if kind not in kind_words or not any(w in source for w in kind_words[kind]):
            return {"tool": "unknown"}
        targets: list[str] = []
        raw_targets = data.get("targets") or []
        if isinstance(raw_targets, str):
            raw_targets = [raw_targets]
        for item in raw_targets if isinstance(raw_targets, list) else []:
            name = str(item).strip()
            if name and _compact(name) in source and name not in targets:
                targets.append(name)
        result = {"tool": "instance_stats", "kind": kind}
        if targets:
            result["targets"] = targets[:8]
        return result
    if tool == "bag_items":
        keyword = str(data.get("keyword") or "").strip() if isinstance(data, dict) else ""
        # 物品名必须来自原话，避免模型编造不存在的道具。
        if keyword and _compact(keyword) not in _compact(text):
            return {"tool": "unknown"}
        return {"tool": "bag_items", "keyword": keyword}
    if tool == "manual_loot":
        action = str(data.get("action") or "").strip().lower() if isinstance(data, dict) else ""
        # 动作词必须能在原话里找到，避免模型把“看看背包”也当成统计。
        source = _compact(text)
        if action == "start" and "开始" in source:
            return {"tool": "manual_loot", "action": "start"}
        if action == "finish" and any(word in source for word in ("结束", "停止")):
            return {"tool": "manual_loot", "action": "finish"}
        return {"tool": "unknown"}
    if tool == "auto_deal":
        source = _compact(text)
        if "自动交易" not in source:
            return {"tool": "unknown"}
        enabled = data.get("enabled") if isinstance(data, dict) else None
        if enabled is None:
            return {"tool": "auto_deal"}
        return {"tool": "auto_deal", "enabled": bool(enabled)}
    if tool == "deal_history":
        if not any(word in _compact(text) for word in
                   ("成交记录", "交易记录", "最近成交", "交易历史")):
            return {"tool": "unknown"}
        return {"tool": "deal_history"}
    if tool == "send_chat":
        if isinstance(data, dict) and data.get("stop"):
            return {"tool": "send_chat", "stop": True}
        alias = {"附近": "near", "周围": "near", "区域": "area", "本区": "area",
                 "世界": "world", "全服": "world", "队伍": "team", "队里": "team",
                 "帮派": "guild", "帮会": "guild", "喇叭": "horn", "私聊": "private"}
        raw_channel = str(data.get("channel") or "").strip() if isinstance(data, dict) else ""
        channel = alias.get(raw_channel, raw_channel.lower())
        text_value = str(data.get("text") or "").strip() if isinstance(data, dict) else ""
        to = str(data.get("to") or "").strip() if isinstance(data, dict) else ""
        source = _compact(text)
        channel_words = {
            "near": ("附近", "周围", "旁边"),
            "area": ("区域", "本区"),
            "world": ("世界", "全服"),
            "team": ("队伍", "队里", "队聊"),
            "guild": ("帮派", "帮会", "门派"),
            "horn": ("喇叭",),
            "private": ("私聊", "密聊", "跟", "对", "给"),
        }
        words = channel_words.get(channel, ())
        # 模型输出必须能在用户原话里找到频道词和发送内容，防止它改写或编造。
        if (not words or not any(word in source for word in words)
                or not text_value or _compact(text_value) not in source):
            return {"tool": "unknown"}
        # 只说了频道没说内容时，模型容易把频道名当内容（会真发出去）。
        if text_value.strip() in ("附近", "周围", "旁边", "区域", "本区", "世界",
                                  "全服", "队伍", "队里", "队聊", "帮派", "帮会",
                                  "门派", "喇叭", "私聊", "密聊"):
            return {"tool": "unknown", "clarify": "要在哪个频道说什么内容？"}
        if channel == "private" and to and _compact(to) not in source:
            return {"tool": "unknown"}
        result = {"tool": "send_chat", "channel": channel, "text": text_value}
        if to:
            result["to"] = to
        interval = data.get("interval_seconds", data.get("interval"))
        seconds = _interval_seconds(interval)
        if seconds:
            if not 5 <= seconds <= 3600:
                return {"tool": "unknown"}
            result["interval_seconds"] = seconds
            try:
                times = int(float(data.get("times") or 0))
            except (TypeError, ValueError):
                times = 0
            if 1 <= times <= 1000:
                result["times"] = times
        return result
    result = {"tool": tool}
    if isinstance(data, dict) and "enabled" in data:
        result["enabled"] = bool(data.get("enabled"))
    if clarify and tool == "unknown":
        result["clarify"] = clarify
    return result


def interpret_command(text: str) -> dict:
    """把自然语言微信指令转成面板工具调用。"""
    if _REMOVED_CAPABILITY_RE.search(_compact(text)):
        return {"tool": "unknown"}
    if not local_llama.ready():
        raise ModelUnavailable("llama-server 尚未启动")
    response = _api("/v1/chat/completions", _chat_payload(
        COMMAND_PROMPT, str(text), temperature=0.1, max_tokens=240))
    choices = response.get("choices") or []
    message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
    content = _strip_think(str((message or {}).get("content") or ""))
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        start, end = content.find("{"), content.rfind("}")
        try:
            data = json.loads(content[start:end + 1]) if start >= 0 and end > start else {}
        except json.JSONDecodeError:
            data = {}
    return parse_command_output(str(text), data if isinstance(data, dict) else {})
