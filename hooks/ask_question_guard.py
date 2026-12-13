#!/usr/bin/env python3
"""
suggested-replies Stop Hook 漏弹自愈守卫（Python 3.9+）。

职责：
- 在主会话正常结束（terminationReason == NO_TOOL_CALL、fullyIdle == True、continuationActive == False）时运行；
- 纯本地零 RPC 快筛，仅当命中高置信漏弹信号（Tier 1 显式勾选/收尾引语未调卡，或 Tier 2 实质代码/执行交付未调卡）
  且严格通过全部静音白名单（非子代理/派发子对话、非 /swarm、非 Plan 审阅门禁、非 DENY_ALL 定时会话、
  非连续 2 轮跳过退避、非用户显式暂停）时，触发单次续跑提示模型直接补发 ask_question；
- 全链路异常静默返回 {} 并以退出码 0 结束，绝不阻断或制造循环。
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HOOKS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = HOOKS_DIR.parent / "scripts"
for _p in (str(HOOKS_DIR), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ask_question_history import (  # noqa: E402
    detect_deny_all_session,
    fetch_cascade_trajectory,
    is_safe_conversation_id,
    resolve_transcript_candidates,
)
from ls_transport import ls_base_url, ls_opener  # noqa: E402

DISABLE_ENV = "SUGGESTED_REPLIES_DISABLE_STOP_GUARD"
RPC_TIMEOUT_SECONDS = 2.0
TRANSCRIPT_SCAN_BYTES = 256 * 1024
SUPPRESS_TAGS = {"suppress-followup-card", "dispatched"}
DELIVERY_TOOLS = {"edit_file", "write_file", "exit_plan_mode"}

TIER1_TAIL_RE = re.compile(
    r"(可以直接勾选|勾选你希望|直接勾选|勾选需要|请勾选|点选以下|选择以下"
    r"|接下来希望如何|接下来想怎么|接下来怎么推进|希望如何收尾"
    r"|需要往哪几个方向推进|下一步希望|下一步想先|希望优先推进哪"
    r"|勾选[^\n。！？!?]{0,20}即可[：:]?\s*$)"
)
PAUSE_CARD_RE = re.compile(r"(暂停建议卡片|关闭建议卡片|停用建议卡片|不要弹建议卡片|关闭弹窗建议|暂停弹窗建议)")
RESUME_CARD_RE = re.compile(r"(恢复建议卡片|开启建议卡片|启用建议卡片|恢复弹窗建议)")
PLAN_REVIEW_WAIT_RE = re.compile(r"(请审阅|等待确认|点击\s*Proceed|按\s*Proceed|是否同意该计划|确认计划后)")
BLOCKER_TAIL_RE = re.compile(r"(无法继续|已中止|等待你完成支付|请先登录|鉴权失效|已暂停并回滚)")

CONTINUE_REASON = (
    "【suggested-replies 漏弹兜底】检测到本轮已完成实质交付或正文末尾已邀请用户选择下一步，"
    "但尚未调用 `ask_question` 工具。请勿重复输出刚才的长正文：若本轮确属静音白名单"
    "（一次性问答已完整闭环/无需后续动作），直接用一句话结束即可；否则请立即直接调用一次 "
    "`ask_question`（正文留空或仅 1 句极简提示），按单选/多选互斥规则给出 2~4 个紧扣上下文的具体选项。"
)

def fetch_conversation_metadata(
    conversation_id: str,
    *,
    address: str,
    token: str,
    timeout: float = RPC_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """通过安全回环传输查询 ConversationService/GetConversation 元数据。"""
    if not conversation_id or not token:
        return {}
    try:
        url = f"{ls_base_url(address)}/product.v1.ConversationService/GetConversation"
        body = json.dumps({"conversationId": conversation_id}, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        }
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        opener = ls_opener(url)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return {}
            data = json.loads(raw)
            if not isinstance(data, dict):
                return {}
            meta = data.get("metadata")
            return meta if isinstance(meta, dict) else {}
    except Exception:
        return {}

def _read_tail_records(transcript_path: str) -> List[Dict[str, Any]]:
    candidates = resolve_transcript_candidates(transcript_path)
    if not candidates:
        return []
    path = candidates[0]
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > TRANSCRIPT_SCAN_BYTES:
                fh.seek(size - TRANSCRIPT_SCAN_BYTES)
                raw = fh.read()
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
    except OSError:
        return []

    records: List[Dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                records.append(obj)
        except Exception:
            continue
    return records

def _extract_user_request(content: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content or "", re.S)
    return (m.group(1) if m else (content or "")).strip()

def _tool_has_request_feedback(tc: Dict[str, Any]) -> bool:
    """检查 write_file / edit_file 工具调用是否提交了带 RequestFeedback: true 的计划审阅工件。"""
    name = tc.get("name")
    if name not in ("write_file", "edit_file"):
        return False
    args = tc.get("args")
    if not isinstance(args, dict):
        return False
    meta = args.get("ArtifactMetadata")
    if isinstance(meta, dict) and meta.get("RequestFeedback") is True:
        return True
    if isinstance(meta, str) and '"RequestFeedback": true' in meta:
        return True
    return False

def _is_session_paused(records: List[Dict[str, Any]], last_user_input: str) -> bool:
    """按时间顺序追踪用户是否在本会话显式要求暂停建议卡片且之后未恢复。"""
    paused = False
    for rec in records:
        if rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT":
            req = _extract_user_request(str(rec.get("content") or ""))
            if PAUSE_CARD_RE.search(req):
                paused = True
            elif RESUME_CARD_RE.search(req):
                paused = False
    if last_user_input:
        if PAUSE_CARD_RE.search(last_user_input):
            paused = True
        elif RESUME_CARD_RE.search(last_user_input):
            paused = False
    return paused

def _is_backoff_active(records: List[Dict[str, Any]]) -> bool:
    """检查会话末尾是否连续 2 次 ask_question 均被用户跳过/取消（Session Backoff 退避态）。"""
    outcomes: List[bool] = []  # True 表示跳过或取消，False 表示正常回答
    for idx, rec in enumerate(records):
        if rec.get("type") != "PLANNER_RESPONSE":
            continue
        tcs = rec.get("tool_calls") or []
        if not any(isinstance(tc, dict) and tc.get("name") == "ask_question" for tc in tcs):
            continue
        # 查找该次 ask_question 对应的结果步
        result_step: Optional[Dict[str, Any]] = None
        for nxt in records[idx + 1 : idx + 6]:
            nt = nxt.get("type")
            if nt in ("PLANNER_RESPONSE", "USER_INPUT"):
                break
            if nt == "GENERIC":
                nc = str(nxt.get("content") or "")
                if (
                    nxt.get("status") in ("ERROR", "CANCELED")
                    or "\nA1:" in nc
                    or nc.startswith("A1:")
                    or "ask_question" in nc.lower()
                ):
                    result_step = nxt
                    break
        if result_step is None:
            continue
        st = str(result_step.get("status") or "")
        nc = str(result_step.get("content") or "")
        if st in ("ERROR", "CANCELED") or "user cancelled ask_question" in nc.lower() or "step was canceled" in nc.lower():
            outcomes.append(True)
        else:
            # 检查是否全部问题均为 User Skipped
            body_lines = [
                ln.strip()
                for ln in nc.splitlines()
                if ln.strip() and not ln.startswith(("Created At:", "Completed At:"))
            ]
            ans_lines = [ln for ln in body_lines if re.match(r"^A\d+:", ln)]
            if ans_lines and all(ln.lower().endswith("user skipped") for ln in ans_lines):
                outcomes.append(True)
            elif ans_lines:
                outcomes.append(False)

    return len(outcomes) >= 2 and outcomes[-1] is True and outcomes[-2] is True

def _analyze_current_turn(
    records: List[Dict[str, Any]],
    payload_final_output: str,
    last_user_input: str,
) -> Tuple[str, Dict[str, Any]]:
    """
    分析当前轮次（自最近 USER_EXPLICIT USER_INPUT 以来）并提取最终回复文本与门禁标记。
    返回 (final_text, info)。
    """
    turn_start = 0
    user_req = last_user_input.strip()
    for i in range(len(records) - 1, -1, -1):
        rec = records[i]
        if rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT":
            turn_start = i
            extracted = _extract_user_request(str(rec.get("content") or ""))
            if extracted:
                user_req = extracted
            break

    turn_records = records[turn_start:] if records else []
    has_ask_question = False
    has_swarm = False
    has_request_feedback = False
    has_delivery_tool = False
    last_pr_text = ""

    # 同时检查整段历史前 10 条是否存在子对话/swarm 护栏痕迹
    for rec in records[:10]:
        c = str(rec.get("content") or "")
        if "<swarm_worker>" in c or "suppress-followup-card" in c or "suggested-replies 会话级" in c:
            has_swarm = True
            break

    for rec in turn_records:
        content = str(rec.get("content") or "")
        if "<swarm_worker>" in content or "sidecar://swarm/" in content:
            has_swarm = True
        if rec.get("type") == "PLANNER_RESPONSE":
            if content.strip():
                last_pr_text = content.strip()
            for tc in rec.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                if name == "ask_question":
                    has_ask_question = True
                elif name == "swarm":
                    has_swarm = True
                elif name in DELIVERY_TOOLS:
                    has_delivery_tool = True
                    if _tool_has_request_feedback(tc):
                        has_request_feedback = True

    final_text = payload_final_output.strip() or last_pr_text
    info = {
        "user_req": user_req,
        "has_ask_question": has_ask_question,
        "has_swarm": has_swarm,
        "has_request_feedback": has_request_feedback,
        "has_delivery_tool": has_delivery_tool,
    }
    return (final_text, info)

def _trajectory_turn_has_ask_question(trajectory: Dict[str, Any]) -> bool:
    """在 GetCascadeTrajectory 最新一轮二次确认尚未出现 CORTEX_STEP_TYPE_ASK_QUESTION。"""
    steps = trajectory.get("steps")
    if not isinstance(steps, list) or not steps:
        return False
    turn_start = 0
    for i in range(len(steps) - 1, -1, -1):
        st = steps[i]
        if isinstance(st, dict) and st.get("type") == "CORTEX_STEP_TYPE_USER_INPUT":
            turn_start = i
            break
    for st in steps[turn_start:]:
        if isinstance(st, dict) and st.get("type") == "CORTEX_STEP_TYPE_ASK_QUESTION":
            return True
    return False

def should_guard_stop(payload: Dict[str, Any]) -> Dict[str, Any]:
    """判定当前 Stop 事件是否需要单次续跑补弹 ask_question。"""
    if os.environ.get(DISABLE_ENV, "").strip() == "1":
        return {}

    # 1. 严格前置防循环与正常结束门禁
    if str(payload.get("terminationReason") or "") != "NO_TOOL_CALL":
        return {}
    if payload.get("fullyIdle") is not True:
        return {}
    if bool(payload.get("continuationActive")):
        return {}

    cid = str(payload.get("conversationId") or "").strip()
    if cid and not is_safe_conversation_id(cid):
        return {}

    transcript_path = str(payload.get("transcriptPath") or "")
    payload_final = str(payload.get("finalModelOutput") or "")
    last_user_input = str(payload.get("lastUserInput") or "")

    records = _read_tail_records(transcript_path)
    final_text, turn_info = _analyze_current_turn(records, payload_final, last_user_input)

    if not final_text:
        return {}

    # 2. 本地零 RPC 静音白名单检查
    if turn_info["has_ask_question"]:
        return {}
    if turn_info["has_swarm"]:
        return {}
    if turn_info["has_request_feedback"]:
        return {}
    if _is_session_paused(records, last_user_input):
        return {}
    if _is_backoff_active(records):
        return {}

    user_req = turn_info["user_req"]
    tail = final_text[-260:]

    # /plan 或 /grill-me 审阅等待态不打扰
    if ("/plan" in user_req or "/grill-me" in user_req) and PLAN_REVIEW_WAIT_RE.search(tail):
        return {}

    # 3. 精准双层命中判定（Tier 1 显式漏弹承诺 / Tier 2 实质交付遗漏）
    tier1_hit = bool(TIER1_TAIL_RE.search(tail))
    tier2_hit = (
        turn_info["has_delivery_tool"]
        and len(final_text) >= 250
        and not BLOCKER_TAIL_RE.search(tail)
    )

    if not tier1_hit and len(final_text) < 60:
        return {}
    if not (tier1_hit or tier2_hit):
        return {}

    # 4. 仅命中高置信漏弹后，执行低开销 LS 元数据校验
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
    if cid and token:
        meta = fetch_conversation_metadata(
            cid,
            address=address,
            token=token,
            timeout=RPC_TIMEOUT_SECONDS,
        )
        if str(meta.get("parentConversationId") or "").strip():
            return {}
        raw_tags = meta.get("tags") or []
        if isinstance(raw_tags, list):
            tag_set = {str(t).strip() for t in raw_tags if t is not None}
            if tag_set & SUPPRESS_TAGS:
                return {}

        trajectory = fetch_cascade_trajectory(
            cid,
            address=address,
            token=token,
            timeout=RPC_TIMEOUT_SECONDS,
        )
        if isinstance(trajectory, dict):
            if detect_deny_all_session(trajectory):
                return {}
            if _trajectory_turn_has_ask_question(trajectory):
                return {}

    return {
        "decision": "continue",
        "reason": CONTINUE_REASON,
    }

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
        output = should_guard_stop(payload)
        print(json.dumps(output, ensure_ascii=False))
        return 0
    except Exception:
        print("{}")
        return 0

if __name__ == "__main__":
    raise SystemExit(main())
