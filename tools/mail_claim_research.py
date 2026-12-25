# -*- coding: utf-8 -*-
"""邮件领取并发研究的可复现执行器。

此模块不猜测九州的邮件内存布局或协议。它只接受从真实抓包/解码流程导出的
邮件快照，并原样重放其中已经验证过的 UDP 领取请求。发送结果只表示本地
socket 已将请求交给网络栈，不能被误认为服务器已经发奖；执行后应重新导入
邮件快照确认附件状态。
"""

from __future__ import annotations

import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable


MAX_CONCURRENCY = 64


@dataclass(frozen=True)
class ClaimRequest:
    """一份经抓包确认可用于单次领取的完整 UDP 数据报。"""

    host: str
    port: int
    payload: bytes


@dataclass(frozen=True)
class MailItem:
    mail_id: str
    title: str
    state: str
    attachments: int
    claim: ClaimRequest | None = None

    @property
    def claimable(self) -> bool:
        return self.claim is not None and self.state not in {"claimed", "已领取"}


@dataclass(frozen=True)
class ClaimAttempt:
    worker: int
    started_at: float
    finished_at: float
    bytes_sent: int
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["latency_ms"] = round((self.finished_at - self.started_at) * 1000, 3)
        return data


def _decode_claim(value: Any, *, mail_id: str) -> ClaimRequest | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"邮件 {mail_id}: claim 必须是对象")
    host = str(value.get("host") or "").strip()
    port = value.get("port")
    payload_hex = str(value.get("payload_hex") or "").strip().replace(" ", "")
    if not host or not isinstance(port, int) or not 1 <= port <= 65535 or not payload_hex:
        raise ValueError(f"邮件 {mail_id}: claim 需要 host、port、payload_hex")
    try:
        payload = bytes.fromhex(payload_hex)
    except ValueError as exc:
        raise ValueError(f"邮件 {mail_id}: payload_hex 不是十六进制") from exc
    if not payload:
        raise ValueError(f"邮件 {mail_id}: payload_hex 不能为空")
    return ClaimRequest(host=host, port=port, payload=payload)


def load_mail_snapshot(path: str | Path) -> list[MailItem]:
    """加载抓包/解析器导出的邮件列表，不接受推测的字段。"""
    snapshot_path = Path(path)
    try:
        raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuntimeError(f"无法读取邮件快照 {snapshot_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"邮件快照不是有效 JSON: {exc}") from exc
    rows = raw.get("mails") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError("邮件快照顶层必须是数组，或包含 mails 数组")

    mails: list[MailItem] = []
    ids: set[str] = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"第 {index + 1} 条邮件必须是对象")
        mail_id = str(row.get("mail_id") or row.get("id") or "").strip()
        if not mail_id:
            raise ValueError(f"第 {index + 1} 条邮件缺少 mail_id")
        if mail_id in ids:
            raise ValueError(f"邮件快照含重复 mail_id: {mail_id}")
        ids.add(mail_id)
        attachments = row.get("attachments", 0)
        if not isinstance(attachments, int) or attachments < 0:
            raise ValueError(f"邮件 {mail_id}: attachments 必须为非负整数")
        mails.append(
            MailItem(
                mail_id=mail_id,
                title=str(row.get("title") or "(无标题)"),
                state=str(row.get("state") or "unknown"),
                attachments=attachments,
                claim=_decode_claim(row.get("claim"), mail_id=mail_id),
            )
        )
    return mails


def send_udp_claim(request: ClaimRequest) -> int:
    """发送一次完整抓包数据报，返回内核接受的字节数。"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        return sock.sendto(request.payload, (request.host, request.port))


def run_concurrent_claim_test(
    mail: MailItem,
    concurrency: int,
    *,
    sender: Callable[[ClaimRequest], int] = send_udp_claim,
    log: Callable[[str], None] | None = None,
) -> list[ClaimAttempt]:
    """在同一个释放屏障后并发发送同一邮件的领取请求。

    ``sender`` 可注入测试替身；生产默认只发送已验证的 UDP 数据报。
    """
    if mail.claim is None:
        raise ValueError("所选邮件没有经验证的 claim 请求模板，已阻断发送")
    if not 1 <= int(concurrency) <= MAX_CONCURRENCY:
        raise ValueError(f"并发数必须在 1 到 {MAX_CONCURRENCY} 之间")
    count = int(concurrency)
    barrier = threading.Barrier(count)

    def run_one(worker: int) -> ClaimAttempt:
        started_at = time.time()
        try:
            barrier.wait(timeout=10)
            sent = sender(mail.claim)
            result = ClaimAttempt(worker, started_at, time.time(), int(sent))
        except Exception as exc:
            result = ClaimAttempt(worker, started_at, time.time(), 0, f"{type(exc).__name__}: {exc}")
        if log is not None:
            status = f"sent={result.bytes_sent}" if not result.error else result.error
            log(f"邮件领取并发 worker={worker}: {status}")
        return result

    attempts: list[ClaimAttempt] = []
    with ThreadPoolExecutor(max_workers=count, thread_name_prefix="xyjz-mail-claim") as pool:
        futures = [pool.submit(run_one, worker) for worker in range(1, count + 1)]
        for future in as_completed(futures):
            attempts.append(future.result())
    return sorted(attempts, key=lambda item: item.worker)


def write_claim_report(
    path: str | Path,
    *,
    mail: MailItem,
    attempts: list[ClaimAttempt],
) -> Path:
    """写入不含 payload 的结果报告，保留重现实验所需统计。"""
    report_path = Path(path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "mail_id": mail.mail_id,
        "title": mail.title,
        "endpoint": f"{mail.claim.host}:{mail.claim.port}" if mail.claim else "",
        "requested": len(attempts),
        "sent": sum(1 for item in attempts if not item.error),
        "failed": sum(1 for item in attempts if item.error),
        "attempts": [item.to_dict() for item in attempts],
        "note": "sent 仅表示本地 UDP socket 已接受数据；需重新拉取邮件快照确认服务端领取状态。",
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report_path
