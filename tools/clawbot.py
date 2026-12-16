# -*- coding: utf-8 -*-
"""微信 ClawBot（iLink Bot）扫码绑定与主动消息推送。

扫码绑定流程：get_bot_qrcode -> 微信确认 -> get_qrcode_status 返回 bot_token。
主动推送必须先收到一条入站消息取得 context_token，之后才能 sendmessage。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
BINDING_PATH = local_root(ROOT) / "runtime" / "reports" / "clawbot_binding.json"
DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
CHANNEL_VERSION = "2.0.0"
_TIME_RE = re.compile(r"\d{1,2}:\d{2}(?::\d{2})?")
_LOCK = threading.RLock()
# 同一条消息被重复投递（游标竞争、重试、轮询重启）时最多执行一次。
_RECENT_ID_SECONDS = 120.0
_RECENT_TEXT_SECONDS = 3.0


class ClawBotError(RuntimeError):
    """ClawBot 协议或网络错误。"""


class ClawBotTimeout(ClawBotError):
    """长轮询超时，通常表示本轮没有新消息。"""


class SessionExpired(ClawBotError):
    """bot_token 已失效，需要重新扫码。"""


def _wechat_uin() -> str:
    value = int.from_bytes(os.urandom(4), "big")
    return base64.b64encode(str(value).encode("ascii")).decode("ascii")


def _base(base_url: str | None = None) -> str:
    return (base_url or DEFAULT_BASE_URL).rstrip("/")


def _request(method: str, url: str, *, token: str | None = None,
             payload: dict | None = None, timeout: float = 15.0) -> dict:
    headers = {
        "Content-Type": "application/json",
        "AuthorizationType": "ilink_bot_token",
        "X-WECHAT-UIN": _wechat_uin(),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw.decode("utf-8", errors="replace"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            body = {}
        if isinstance(body, dict) and body.get("errcode") == -14:
            raise SessionExpired("ClawBot 会话已过期，请重新扫码绑定") from exc
        raise ClawBotError(f"ClawBot HTTP {exc.code}: {body or raw[:200]!r}") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise ClawBotTimeout(f"ClawBot 请求超时：{url}") from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            raise ClawBotTimeout(f"ClawBot 请求超时：{url}") from exc
        raise ClawBotError(f"ClawBot 网络错误：{exc.reason}") from exc
    except OSError as exc:
        raise ClawBotError(f"ClawBot 网络错误：{exc}") from exc
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ClawBotError("ClawBot 返回内容不是 JSON") from exc
    if not isinstance(result, dict):
        raise ClawBotError("ClawBot 返回格式无效")
    if result.get("errcode") == -14 or result.get("ret") == -14:
        raise SessionExpired("ClawBot 会话已过期，请重新扫码绑定")
    return result


def start_login(base_url: str | None = None) -> dict:
    """获取登录二维码；返回 qrcode token 和二维码图片内容/URL。"""
    data = _request("GET", f"{_base(base_url)}/ilink/bot/get_bot_qrcode?bot_type=3")
    qrcode = str(data.get("qrcode") or "")
    if not qrcode:
        raise ClawBotError("ClawBot 未返回二维码")
    return {
        "qrcode": qrcode,
        "qrcode_img_content": str(data.get("qrcode_img_content") or ""),
        "base_url": _base(base_url),
    }


def poll_login(qrcode: str, base_url: str | None = None) -> dict:
    """轮询扫码状态：wait / scaned / confirmed / expired。"""
    return _request(
        "GET",
        f"{_base(base_url)}/ilink/bot/get_qrcode_status"
        f"?qrcode={urllib.parse.quote(str(qrcode))}",
    )


def load_binding() -> dict:
    with _LOCK:
        try:
            data = json.loads(BINDING_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}


def save_binding(binding: dict) -> None:
    with _LOCK:
        BINDING_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = BINDING_PATH.with_suffix(".tmp")
        temp.write_text(json.dumps(binding, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, BINDING_PATH)


def clear_binding() -> None:
    with _LOCK:
        try:
            BINDING_PATH.unlink()
        except FileNotFoundError:
            pass


def confirm_binding(status: dict, base_url: str | None = None) -> dict:
    """扫码确认后保存 bot_token 等凭证。"""
    if str(status.get("status") or "") != "confirmed":
        raise ClawBotError("微信尚未确认扫码")
    token = str(status.get("bot_token") or "")
    if not token:
        raise ClawBotError("ClawBot 未返回 bot_token")
    binding = load_binding()
    binding.update({
        "base_url": _base(status.get("baseurl") or base_url),
        "bot_token": token,
        "ilink_bot_id": str(status.get("ilink_bot_id") or ""),
        "ilink_user_id": str(status.get("ilink_user_id") or ""),
        "context_token": "",
        "push_user_id": "",
        "get_updates_buf": "",
        "notify_enabled": bool(binding.get("notify_enabled", True)),
        "bound_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    save_binding(binding)
    return binding


def _message_key(message: dict, user_id: str, text: str) -> tuple[str, float]:
    """消息去重键：优先用服务端消息 ID，没有就退回“发送者+原文”的短窗口。"""
    for field in ("msg_id", "message_id", "msgid", "message_seq", "seq"):
        value = message.get(field)
        if value not in (None, ""):
            return f"id:{value}", _RECENT_ID_SECONDS
    digest = hashlib.md5(f"{user_id}|{text}".encode("utf-8")).hexdigest()
    return f"text:{digest}", _RECENT_TEXT_SECONDS


def fetch_updates(binding: dict | None = None, *, timeout: float = 40.0) -> dict:
    """长轮询入站消息，缓存推送凭证；返回的 binding['_incoming'] 是本轮用户文本。"""
    binding = dict(binding or load_binding())
    token = str(binding.get("bot_token") or "")
    if not token:
        raise ClawBotError("ClawBot 尚未绑定")
    payload: dict[str, Any] = {
        "get_updates_buf": str(binding.get("get_updates_buf") or ""),
        "base_info": {"channel_version": CHANNEL_VERSION},
    }
    try:
        data = _request("POST", f"{_base(binding.get('base_url'))}/ilink/bot/getupdates",
                        token=token, payload=payload, timeout=timeout)
    except ClawBotTimeout:
        binding["_incoming"] = []
        return binding
    incoming: list[str] = []
    now = time.time()
    recent: dict[str, float] = {}
    stored = binding.get("recent_msgs")
    if isinstance(stored, dict):
        for key, value in stored.items():
            try:
                stamp = float(value)
            except (TypeError, ValueError):
                continue
            if now - stamp <= _RECENT_ID_SECONDS:
                recent[str(key)] = stamp
    bot_id = str(binding.get("ilink_bot_id") or "")
    for message in data.get("msgs") or []:
        if not isinstance(message, dict):
            continue
        user_id = str(message.get("from_user_id") or "")
        context = str(message.get("context_token") or "")
        if user_id and context:
            binding["push_user_id"] = user_id
            binding["context_token"] = context
        if bot_id and user_id == bot_id:
            # 机器人自己发出去的消息会被回显，不能当成用户指令再执行一次。
            continue
        if str(message.get("message_type") or "1") == "1":
            for item in message.get("item_list") or []:
                if isinstance(item, dict) and item.get("type") == 1:
                    text_item = item.get("text_item") or {}
                    text = str(text_item.get("text") or "").strip()
                    if not text:
                        continue
                    key, window = _message_key(message, user_id, text)
                    seen = recent.get(key)
                    if seen is not None and now - seen <= window:
                        continue
                    recent[key] = now
                    incoming.append(text)
    binding["recent_msgs"] = dict(
        sorted(recent.items(), key=lambda item: item[1])[-200:])
    cursor = data.get("get_updates_buf")
    if isinstance(cursor, str):
        binding["get_updates_buf"] = cursor
    binding["_incoming"] = incoming
    save_binding({key: value for key, value in binding.items() if key != "_incoming"})
    return binding


def _with_timestamp(text: str) -> str:
    """在【类别】(角色) 后插入时分秒，保证每条推送都带时间。"""
    content = str(text or "")
    stamp = time.strftime("%H:%M:%S")
    first, separator, rest = content.partition("\n")
    if _TIME_RE.search(first):
        # format_notice 已经在首行带了时间，不再重复插入。
        return content
    match = re.match(r"^(?:【[^】]+】|\[[^\]]+\])\([^)]+\)", first)
    if match:
        head = f"{match.group(0)} {stamp} {first[match.end():].strip()}".rstrip()
    else:
        head = f"{stamp} {first}".rstrip()
    return f"{head}{separator}{rest}"


def format_notice(category: str, *, role: str = "", channel: str = "",
                  fields: Any = (), body: str = "", stamp: bool = True) -> str:
    """统一推送模板：首行「【类别】角色｜频道｜HH:MM:SS」，其后每行「字段：值」。

    字段用 ``(名称, 值)`` 的序列传入，空值自动跳过，避免出现只有标题的行。
    """
    head = f"【{category}】{role or '未知'}"
    if channel:
        head += f"｜{channel}"
    if stamp:
        head += f"｜{time.strftime('%H:%M:%S')}"
    lines = [head]
    for key, value in fields or ():
        text = str(value or "").strip()
        if text:
            lines.append(f"{key}：{text}")
    content = str(body or "").strip()
    if content:
        lines.append(content)
    return "\n".join(lines)


def send_text(text: str, binding: dict | None = None) -> dict:
    """向最近一次入站消息的微信会话发送文本。"""
    binding = dict(binding or load_binding())
    token = str(binding.get("bot_token") or "")
    user_id = str(binding.get("push_user_id") or "")
    context = str(binding.get("context_token") or "")
    if not token or not user_id or not context:
        raise ClawBotError("ClawBot 还没有推送凭证：请先在微信给机器人发一条消息")
    content = _with_timestamp(text)
    if not content.strip():
        raise ValueError("推送内容不能为空")
    payload = {
        "msg": {
            "from_user_id": "",
            "to_user_id": user_id,
            "client_id": f"xyjz-{uuid.uuid4().hex}",
            "message_type": 2,
            "message_state": 2,
            "context_token": context,
            "item_list": [{"type": 1, "text_item": {"text": content}}],
        },
        "base_info": {"channel_version": CHANNEL_VERSION},
    }
    data = _request("POST", f"{_base(binding.get('base_url'))}/ilink/bot/sendmessage",
                    token=token, payload=payload)
    ret = data.get("ret")
    if ret not in (0, None):
        # 推送凭证可能失效：拉一次新消息刷新 context_token 后重试一次。
        retry_context = ""
        try:
            refreshed = fetch_updates(dict(binding), timeout=5.0)
            retry_context = str(refreshed.get("context_token") or "")
        except Exception:  # noqa: BLE001
            retry_context = ""
        if retry_context and retry_context != context:
            payload["msg"]["context_token"] = retry_context
            payload["msg"]["client_id"] = f"xyjz-{uuid.uuid4().hex}"
            data = _request("POST", f"{_base(binding.get('base_url'))}/ilink/bot/sendmessage",
                            token=token, payload=payload)
            ret = data.get("ret")
    if ret not in (0, None):
        errmsg = str(data.get("errmsg") or ret)
        hint = "（推送凭证可能已过期：请在微信给机器人发条消息）" if "prepare" in errmsg else ""
        raise ClawBotError(f"ClawBot 推送失败：{errmsg}{hint}")
    return data


def _pkcs7_pad(data: bytes, block: int = 16) -> bytes:
    pad = block - len(data) % block
    return data + bytes([pad]) * pad


def _aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    """微信 CDN 媒体统一用 AES-128-ECB + PKCS7 加密。"""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(_pkcs7_pad(data)) + encryptor.finalize()


def _upload_cdn(url: str, ciphertext: bytes, timeout: float = 30.0) -> str:
    """把密文 POST 到 CDN，返回响应头里的下载参数 x-encrypted-param。"""
    last_error: Exception | None = None
    for attempt in range(3):
        request = urllib.request.Request(
            url, data=ciphertext, method="POST",
            headers={"Content-Type": "application/octet-stream"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                param = response.headers.get("x-encrypted-param")
                if param:
                    return str(param)
                last_error = ClawBotError("图片上传成功但 CDN 没有返回下载参数")
        except urllib.error.HTTPError as exc:
            body = exc.read()[:200]
            last_error = ClawBotError(f"图片上传失败 HTTP {exc.code}: {body!r}")
            if 400 <= exc.code < 500:
                break
        except (urllib.error.URLError, OSError) as exc:
            last_error = ClawBotError(f"图片上传网络错误：{exc}")
        time.sleep(0.5 * (attempt + 1))
    raise last_error or ClawBotError("图片上传失败")


def send_image(path: Path | str, caption: str = "",
               binding: dict | None = None) -> dict:
    """上传图片到微信 CDN 并发送；``caption`` 非空时先发一条文字。"""
    binding = dict(binding or load_binding())
    token = str(binding.get("bot_token") or "")
    user_id = str(binding.get("push_user_id") or "")
    context = str(binding.get("context_token") or "")
    if not token or not user_id or not context:
        raise ClawBotError("ClawBot 还没有推送凭证：请先在微信给机器人发一条消息")
    plaintext = Path(path).read_bytes()
    if not plaintext:
        raise ValueError("图片内容为空")
    raw_size = len(plaintext)
    file_size = (raw_size // 16 + 1) * 16
    file_key = os.urandom(16).hex()
    aes_key = os.urandom(16)
    upload = _request(
        "POST", f"{_base(binding.get('base_url'))}/ilink/bot/getuploadurl", token=token,
        payload={
            "filekey": file_key,
            "media_type": 1,
            "to_user_id": user_id,
            "rawsize": raw_size,
            "rawfilemd5": hashlib.md5(plaintext).hexdigest(),
            "filesize": file_size,
            "no_need_thumb": True,
            "aeskey": aes_key.hex(),
            "base_info": {"channel_version": CHANNEL_VERSION},
        },
    )
    upload_url = str(upload.get("upload_full_url") or "").strip()
    upload_param = str(upload.get("upload_param") or "").strip()
    if not upload_url and upload_param:
        upload_url = (f"{CDN_BASE_URL}/upload?encrypted_query_param="
                      f"{urllib.parse.quote(upload_param)}"
                      f"&filekey={urllib.parse.quote(file_key)}")
    if not upload_url:
        raise ClawBotError("ClawBot 没有返回图片上传地址")
    download_param = _upload_cdn(upload_url, _aes_ecb_encrypt(aes_key, plaintext))
    if caption:
        send_text(caption, binding)
    payload = {
        "msg": {
            "from_user_id": "",
            "to_user_id": user_id,
            "client_id": f"xyjz-{uuid.uuid4().hex}",
            "message_type": 2,
            "message_state": 2,
            "context_token": context,
            "item_list": [{
                "type": 2,
                "image_item": {
                    "media": {
                        "encrypt_query_param": download_param,
                        "aes_key": base64.b64encode(aes_key.hex().encode("ascii")).decode("ascii"),
                        "encrypt_type": 1,
                    },
                    "mid_size": file_size,
                },
            }],
        },
        "base_info": {"channel_version": CHANNEL_VERSION},
    }
    data = _request("POST", f"{_base(binding.get('base_url'))}/ilink/bot/sendmessage",
                    token=token, payload=payload, timeout=30.0)
    ret = data.get("ret")
    if ret not in (0, None):
        raise ClawBotError(f"ClawBot 图片推送失败：{data.get('errmsg') or ret}")
    return data


def send_text_and_image(text: str, path: Path | str,
                        binding: dict | None = None) -> bool:
    """先发文字再发图片；图片失败时只记日志，不让文字推送跟着失败。"""
    binding = dict(binding or load_binding())
    send_text(text, binding)
    try:
        send_image(path, binding=binding)
    except Exception as exc:  # noqa: BLE001 — 图片只是补充，失败不影响文字通知
        try:
            from app.core.logging import disk_log_exception
            disk_log_exception("ClawBot图片", exc)
        except Exception:  # noqa: BLE001
            pass
        return False
    return True
