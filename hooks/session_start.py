#!/usr/bin/env python3
"""
suggested-replies 插件级 SessionStart Hook（v3.0.0）。

职责：
- 仅在会话启动时运行一次（低开销，超时 5s，内部 HTTP 超时 2s，绕过代理）；
- 读取 stdin JSON 中的 conversationId，向本机 ConversationService/GetConversation 查询元数据；
- 仅当 metadata.tags 包含 "suppress-followup-card" 或 metadata.parentConversationId 非空时，
  通过 injectSteps 注入高优先级 systemMessage，防止派发子对话或子代理上下文误弹 ask_question 建议卡片；
- 任何环境缺失、网络超时或解析异常均静默输出 {} 并返回退出码 0，绝不阻断会话启动。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from typing import Any

SUPPRESS_TAG = "suppress-followup-card"
DEFAULT_LS_ADDRESS = "localhost:5387"
RPC_TIMEOUT_SECONDS = 2.0


def sanitize_ls_address(raw: str) -> str:
    """剥离协议前缀与尾随斜杠，避免拼出双重协议头。"""
    addr = (raw or "").strip()
    if not addr:
        return DEFAULT_LS_ADDRESS
    low = addr.lower()
    if low.startswith("http://"):
        addr = addr[7:]
    elif low.startswith("https://"):
        addr = addr[8:]
    addr = addr.strip().rstrip("/")
    return addr or DEFAULT_LS_ADDRESS


def fetch_conversation_metadata(
    conversation_id: str,
    *,
    address: str,
    token: str,
    timeout: float = RPC_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """绕过代理调用本机 ConversationService/GetConversation 获取元数据。"""
    url = f"http://{address}/product.v1.ConversationService/GetConversation"
    payload = json.dumps({"conversationId": conversation_id}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": token,
    }
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        meta = data.get("metadata")
        return meta if isinstance(meta, dict) else {}


def build_hook_output(metadata: dict[str, Any]) -> dict[str, Any]:
    """
    根据 metadata.tags 与 metadata.parentConversationId 严格分流注入护栏：
    - 含 suppress-followup-card 标签（dispatch_conversations.py 派发子对话）：
      注入完整派发收尾护栏（含 handoff-result 要求与禁止建议卡片）；
    - 仅 parentConversationId 非空（普通 invoke_subagent 或 /swarm worker）：
      仅注入极简静音护栏禁止触发 suggested-replies 建议卡片，绝不注入 handoff-result
      或“立即结束本轮”，避免污染子代理及 swarm 协作契约。
    """
    raw_tags = metadata.get("tags") or []
    tags = [str(t).strip() for t in raw_tags if t is not None] if isinstance(raw_tags, list) else []
    parent_cid = str(metadata.get("parentConversationId") or "").strip()

    has_suppress_tag = SUPPRESS_TAG in tags
    has_parent = bool(parent_cid)

    if not (has_suppress_tag or has_parent):
        return {}

    if has_suppress_tag:
        reasons = [f"metadata.tags 含 `{SUPPRESS_TAG}`"]
        if has_parent:
            reasons.append(f"metadata.parentConversationId={parent_cid}")
        guard_message = (
            "【suggested-replies 会话级护栏】当前会话为受父对话监听的派发子对话"
            f"（{'；'.join(reasons)}）。"
            "请直接完成任务并输出清晰结论、精确证据及末尾 fenced `handoff-result` JSON 摘要块后立即结束本轮；"
            "除非遇到不可逆高风险操作或无法自主推进的关键阻塞项，否则严禁调用 `ask_question` 弹出建议回复卡片，"
            "以免阻塞父对话自动回收。"
        )
    else:
        guard_message = (
            "【suggested-replies 会话级静音护栏】当前处于子代理或子会话上下文"
            f"（metadata.parentConversationId={parent_cid}）。"
            "请勿触发 suggested-replies 的 `ask_question` 建议回复卡片，按本会话原有职责与协作协议执行即可。"
        )

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": guard_message,
                }
            }
        ]
    }


def process_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """处理单次 SessionStart 输入 JSON；所有异常均由调用方兜底静默返回 {}。"""
    cid = str(payload.get("conversationId") or "").strip()
    if not cid:
        return {}
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    address = sanitize_ls_address(os.environ.get("ANTIGRAVITY_LS_ADDRESS", ""))
    metadata = fetch_conversation_metadata(
        cid,
        address=address,
        token=token,
        timeout=RPC_TIMEOUT_SECONDS,
    )
    return build_hook_output(metadata)


def main() -> int:
    try:
        raw_stdin = sys.stdin.read()
        if not raw_stdin.strip():
            print("{}")
            return 0
        payload = json.loads(raw_stdin)
        if not isinstance(payload, dict):
            print("{}")
            return 0
        output = process_payload(payload)
        print(json.dumps(output, ensure_ascii=False))
        return 0
    except Exception:
        # 任何网络、超时、权限或解析异常均静默返回 {}，绝不阻断会话启动
        print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
