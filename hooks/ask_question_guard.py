#!/usr/bin/env python3
"""
suggested-replies v3.2.0 Stop Hook 漏弹自愈守卫（Python 3.9+）。

职责：
- 在主会话正常结束（terminationReason == NO_TOOL_CALL、fullyIdle == True、continuationActive == False）时运行；
- 纯本地零 RPC 头尾双段快筛（头部 32KB + 尾部 1MB），仅保留 Tier 1 显式漏弹自愈
  （正文末尾 260 字明确出现勾选/选择引语却漏调 ask_question，且未命中阻塞态或计划审阅等待态），
  不再对长交付总结强推补弹；
- 严格遵守全部静音白名单：非交互/子代理/无头自动化会话、/swarm 协同态、suppress-followup-card
  派发子对话、本地与 RPC DENY_ALL 定时会话、Plan RequestFeedback 审阅态、连续 2 轮跳过退避、
  连续 2 轮纯点卡冷却阀（Click Cooldown）及用户显式暂停；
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
    _parse_iso_timestamp,
    detect_deny_all_session,
    fetch_cascade_trajectory,
    is_safe_conversation_id,
    resolve_transcript_candidates,
)
from ls_transport import ls_base_url, ls_opener  # noqa: E402

DISABLE_ENV = "SUGGESTED_REPLIES_DISABLE_STOP_GUARD"
RPC_TIMEOUT_SECONDS = 2.0
TRANSCRIPT_HEAD_BYTES = 32 * 1024
TRANSCRIPT_SCAN_BYTES = 1024 * 1024
CLICK_COOLDOWN_THRESHOLD = 2
DENY_ALL_MAX_DURATION_SECONDS = 2.0
SUPPRESS_TAGS = {"suppress-followup-card", "dispatched"}

HEAD_NON_INTERACTIVE_MARKERS = (
    "<swarm_worker>",
    "suppress-followup-card",
    "suggested-replies 会话级",
    "parentConversationId=",
    "<SUBAGENT_TASK>",
)

SUBAGENT_ENVELOPE_RE = re.compile(
    r"\[Message\]\s+timestamp=\S+\s+sender=[0-9a-f-]{8,}",
    re.IGNORECASE,
)

AUTOMATION_HEAD_RE = re.compile(
    r"(全自动流水线|只读审计与提案流水线|\[AUTOMATION|scheduled automation|headless mode|\bagy\s+-p\b)",
    re.IGNORECASE,
)
CREATED_AT_LINE_RE = re.compile(r"^Created At:\s*(.+)$", re.MULTILINE)
COMPLETED_AT_LINE_RE = re.compile(r"^Completed At:\s*(.+)$", re.MULTILINE)
ANSWER_PREFIX_RE = re.compile(r"^A\d+:\s*(.*)$")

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
    "【suggested-replies v3.2 漏弹兜底】检测到正文末尾已邀请用户勾选或选择下一步，"
    "但尚未调用 `ask_question` 工具。请勿重复输出刚才的长正文：若本轮实际无需继续推进"
    "（或属于静音白名单），直接用一句话收尾即可；否则请立即直接调用一次 `ask_question`"
    "（正文留空或仅 1 句极简提示）：每个问题项必须填写非空 `question` 字段，"
    "仅限本轮主线收尾提供最多 2~3 个具体选项，严禁混入顺手杂务、超范围扩张或互斥项"
    "（多选卡禁止含“仅/暂不/暂缓/保持现状/跳过”等冲突表述）。"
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

def _parse_jsonl_bytes(raw: bytes) -> List[Dict[str, Any]]:
    """安全解码 UTF-8 字节流（多字节截断使用 replace）并解析 JSONL 对象列表。"""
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


def _read_head_records(transcript_path: str) -> List[Dict[str, Any]]:
    """从 byte 0 读取最多 TRANSCRIPT_HEAD_BYTES（32KB），大文件丢弃末尾不完整残行。"""
    candidates = resolve_transcript_candidates(transcript_path)
    if not candidates:
        return []
    path = candidates[0]
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            raw = fh.read(TRANSCRIPT_HEAD_BYTES)
    except OSError:
        return []

    if size > TRANSCRIPT_HEAD_BYTES:
        last_nl = raw.rfind(b"\n")
        if last_nl != -1:
            raw = raw[:last_nl]
        else:
            return []

    return _parse_jsonl_bytes(raw)


def _read_tail_records(transcript_path: str) -> List[Dict[str, Any]]:
    """从文件末尾读取最多 TRANSCRIPT_SCAN_BYTES（1MB），大文件丢弃开头不完整残行。"""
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
                    return []
            else:
                raw = fh.read()
    except OSError:
        return []

    return _parse_jsonl_bytes(raw)


def _extract_user_request(content: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content or "", re.S)
    return (m.group(1) if m else (content or "")).strip()


def _is_non_interactive_head(
    head_records: List[Dict[str, Any]],
    tail_records: List[Dict[str, Any]],
    last_user_input: str,
) -> bool:
    """
    基于头部 32KB 扫描识别非交互/子代理/派发/自动化无头会话。
    即使超长对话（>1MB）头部超出尾部窗口，也能零 RPC 准确拦截。
    """
    for rec in head_records[:12]:
        rec_type = rec.get("type")
        if rec_type not in ("SYSTEM_MESSAGE", "USER_INPUT"):
            continue
        content = str(rec.get("content") or "")
        for marker in HEAD_NON_INTERACTIVE_MARKERS:
            if marker in content:
                return True
        if rec_type == "SYSTEM_MESSAGE" and SUBAGENT_ENVELOPE_RE.search(content):
            return True

    first_user_input: Optional[Dict[str, Any]] = None
    for rec in head_records:
        if rec.get("type") == "USER_INPUT":
            first_user_input = rec
            break

    if first_user_input is not None:
        if first_user_input.get("source") != "USER_EXPLICIT":
            return True
        raw_content = str(first_user_input.get("content") or "")
        extracted = _extract_user_request(raw_content)
        if AUTOMATION_HEAD_RE.search(raw_content) or AUTOMATION_HEAD_RE.search(extracted):
            return True
    elif head_records:
        # 无任何 USER_INPUT 即已出现 PLANNER_RESPONSE（如子代理/系统唤醒会话），无论 last_user_input 是否为空一律判非交互
        if any(rec.get("type") == "PLANNER_RESPONSE" for rec in head_records):
            return True
        has_explicit = any(
            rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT"
            for rec in head_records
        ) or any(
            rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT"
            for rec in tail_records
        )
        if not has_explicit and not last_user_input.strip():
            return True

    return False


def _extract_step_duration_seconds(rec: Dict[str, Any]) -> Optional[float]:
    """从 GENERIC 步骤正文或元数据中解析 Created At / Completed At 耗时（秒）。"""
    content = str(rec.get("content") or "")
    created_raw: Any = None
    completed_raw: Any = None

    m_created = CREATED_AT_LINE_RE.search(content)
    if m_created:
        created_raw = m_created.group(1)
    m_completed = COMPLETED_AT_LINE_RE.search(content)
    if m_completed:
        completed_raw = m_completed.group(1)

    if created_raw is None:
        created_raw = rec.get("created_at") or rec.get("createdAt")
    if completed_raw is None:
        completed_raw = rec.get("completed_at") or rec.get("completedAt")

    meta = rec.get("metadata")
    if isinstance(meta, dict):
        if created_raw is None:
            created_raw = meta.get("startedAt") or meta.get("createdAt")
        if completed_raw is None:
            completed_raw = meta.get("completedAt")

    t0 = _parse_iso_timestamp(created_raw)
    t1 = _parse_iso_timestamp(completed_raw)
    if t0 is None or t1 is None:
        return None
    return max(0.0, t1 - t0)


def _has_local_deny_all_history(records: List[Dict[str, Any]]) -> bool:
    """
    本地零 RPC 快筛 DENY_ALL 历史记忆：
    1) 任意 SYSTEM_MESSAGE 含 AUTO_INTERACTION_BEHAVIOR_DENY_ALL 或 suggested-replies 降级护栏；
    2) 任意 GENERIC 含 user cancelled ask_question（不区分大小写）且耗时 <= 2.0 秒。
    """
    for rec in records:
        rec_type = rec.get("type")
        content = str(rec.get("content") or "")
        if rec_type == "SYSTEM_MESSAGE":
            if (
                "AUTO_INTERACTION_BEHAVIOR_DENY_ALL" in content
                or "suggested-replies 降级护栏" in content
            ):
                return True
        elif rec_type == "GENERIC":
            if "user cancelled ask_question" in content.lower():
                duration = _extract_step_duration_seconds(rec)
                if duration is not None and duration <= DENY_ALL_MAX_DURATION_SECONDS:
                    return True
    return False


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


def _find_ask_question_result_index(
    records: List[Dict[str, Any]],
    planner_idx: int,
    tc_id: str = "",
) -> Optional[int]:
    """定位某次 PLANNER_RESPONSE 调用 ask_question 对应的 GENERIC 结果步索引。"""
    generics: List[Tuple[int, Dict[str, Any]]] = []
    upper = min(len(records), planner_idx + 12)
    for j in range(planner_idx + 1, upper):
        nxt = records[j]
        nt = nxt.get("type")
        if nt in ("PLANNER_RESPONSE", "USER_INPUT"):
            break
        if nt == "GENERIC":
            generics.append((j, nxt))

    if tc_id:
        for j, nxt in generics:
            if str(nxt.get("tool_call_id") or "") == tc_id:
                return j

    for j, nxt in generics:
        nc = str(nxt.get("content") or "")
        nc_lower = nc.lower()
        if (
            nxt.get("status") in ("ERROR", "CANCELED")
            or "\nA1:" in nc
            or nc.startswith("A1:")
            or "ask_question" in nc_lower
            or "step was canceled" in nc_lower
        ):
            return j
    return None


def _classify_ask_result(result_step: Dict[str, Any]) -> str:
    """
    判定 ask_question 结果步类别：
    - 'answered'：至少有一题获得非 User Skipped 回答；
    - 'skipped_or_cancelled'：用户全部跳过或取消/报错；
    - 'unknown'：无法归类。
    """
    st = str(result_step.get("status") or "")
    nc = str(result_step.get("content") or "")
    nc_lower = nc.lower()
    if (
        st in ("ERROR", "CANCELED")
        or "user cancelled ask_question" in nc_lower
        or "step was canceled" in nc_lower
    ):
        return "skipped_or_cancelled"

    body_lines = [
        ln.strip()
        for ln in nc.splitlines()
        if ln.strip() and not ln.startswith(("Created At:", "Completed At:"))
    ]
    ans_lines = [ln for ln in body_lines if ANSWER_PREFIX_RE.match(ln)]
    if not ans_lines:
        return "unknown"
    if all(ln.lower().endswith("user skipped") for ln in ans_lines):
        return "skipped_or_cancelled"
    return "answered"


def _is_backoff_active(records: List[Dict[str, Any]]) -> bool:
    """检查会话末尾是否连续 2 次 ask_question 均被用户跳过/取消（Session Backoff 退避态）。"""
    outcomes: List[bool] = []  # True 表示跳过或取消，False 表示正常回答
    for idx, rec in enumerate(records):
        if rec.get("type") != "PLANNER_RESPONSE":
            continue
        tcs = rec.get("tool_calls") or []
        ask_tc = next(
            (tc for tc in tcs if isinstance(tc, dict) and tc.get("name") == "ask_question"),
            None,
        )
        if ask_tc is None:
            continue
        res_idx = _find_ask_question_result_index(records, idx, str(ask_tc.get("id") or ""))
        if res_idx is None:
            continue
        kind = _classify_ask_result(records[res_idx])
        if kind == "skipped_or_cancelled":
            outcomes.append(True)
        elif kind == "answered":
            outcomes.append(False)

    return len(outcomes) >= 2 and outcomes[-1] is True and outcomes[-2] is True


def _analyze_current_turn(
    records: List[Dict[str, Any]],
    payload_final_output: str,
    last_user_input: str,
) -> Tuple[str, Dict[str, Any]]:
    """
    按交互片段分析当前轮次并提取最终回复文本与门禁标记：
    1) 定位最近一条 USER_EXPLICIT USER_INPUT 为 user_turn_start，统计其后已作答 ask_question 次数；
    2) 取 user_turn_start 与最近一次 ask_question 对应结果步中更靠后者为 segment_start；
    3) 仅在 segment_start 之后判断当前交互片段的 has_ask_question、has_request_feedback 与最终回复文本。
    返回 (final_text, info)。
    """
    user_turn_start = 0
    user_req = last_user_input.strip()
    for i in range(len(records) - 1, -1, -1):
        rec = records[i]
        if rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT":
            user_turn_start = i
            extracted = _extract_user_request(str(rec.get("content") or ""))
            if extracted:
                user_req = extracted
            break

    answered_clicks_since_user_input = 0
    last_ask_result_idx: Optional[int] = None
    has_swarm = False

    # 兼容直接单测调用：仅检查前 10 条 SYSTEM_MESSAGE/USER_INPUT 是否存在子对话/swarm 护栏痕迹（不扫描 GENERIC 工具输出）
    for rec in records[:10]:
        if rec.get("type") not in ("SYSTEM_MESSAGE", "USER_INPUT"):
            continue
        c = str(rec.get("content") or "")
        if "<swarm_worker>" in c or "suppress-followup-card" in c or "suggested-replies 会话级" in c:
            has_swarm = True
            break

    # 在最近 USER_EXPLICIT 之后扫描：统计已作答点卡次数、定位最近一次卡片结果步，并检查 /swarm 态
    for idx in range(user_turn_start, len(records)):
        rec = records[idx]
        rec_type = rec.get("type")
        if rec_type in ("SYSTEM_MESSAGE", "USER_INPUT"):
            content = str(rec.get("content") or "")
            if "<swarm_worker>" in content or "sidecar://swarm/" in content:
                has_swarm = True
            continue
        if rec_type != "PLANNER_RESPONSE":
            continue
        tcs = rec.get("tool_calls") or []
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            name = str(tc.get("name") or "")
            if name == "swarm":
                has_swarm = True
            elif name == "ask_question":
                res_idx = _find_ask_question_result_index(records, idx, str(tc.get("id") or ""))
                if res_idx is not None:
                    if last_ask_result_idx is None or res_idx > last_ask_result_idx:
                        last_ask_result_idx = res_idx
                    if _classify_ask_result(records[res_idx]) == "answered":
                        answered_clicks_since_user_input += 1

    segment_start = user_turn_start
    if last_ask_result_idx is not None and last_ask_result_idx > segment_start:
        segment_start = last_ask_result_idx

    segment_records = records[segment_start:] if records else []
    has_ask_question = False
    has_request_feedback = False
    last_pr_text = ""

    for rec in segment_records:
        if rec.get("type") == "PLANNER_RESPONSE":
            content = str(rec.get("content") or "")
            if content.strip():
                last_pr_text = content.strip()
            for tc in rec.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                name = str(tc.get("name") or "")
                if name == "ask_question":
                    has_ask_question = True
                elif _tool_has_request_feedback(tc):
                    has_request_feedback = True

    final_text = payload_final_output.strip() or last_pr_text
    info = {
        "user_req": user_req,
        "has_ask_question": has_ask_question,
        "has_swarm": has_swarm,
        "has_request_feedback": has_request_feedback,
        "answered_clicks_since_user_input": answered_clicks_since_user_input,
    }
    return (final_text, info)


def _trajectory_turn_has_ask_question(trajectory: Dict[str, Any]) -> bool:
    """在 GetCascadeTrajectory 当前交互片段二次确认是否已出现 CORTEX_STEP_TYPE_ASK_QUESTION。"""
    steps = trajectory.get("steps")
    if not isinstance(steps, list) or not steps:
        return False
    turn_start = 0
    for i in range(len(steps) - 1, -1, -1):
        st = steps[i]
        if isinstance(st, dict) and st.get("type") == "CORTEX_STEP_TYPE_USER_INPUT":
            turn_start = i
            break
    last_aq_idx = -1
    last_pr_idx = -1
    for i in range(turn_start, len(steps)):
        st = steps[i]
        if not isinstance(st, dict):
            continue
        st_type = st.get("type")
        if st_type == "CORTEX_STEP_TYPE_ASK_QUESTION":
            last_aq_idx = i
        elif st_type == "CORTEX_STEP_TYPE_PLANNER_RESPONSE":
            last_pr_idx = i
    return last_aq_idx != -1 and last_aq_idx > last_pr_idx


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

    # 2. 头尾双段扫描 + 本地零 RPC 非交互与 DENY_ALL 快筛
    head_records = _read_head_records(transcript_path)
    tail_records = _read_tail_records(transcript_path)

    if _is_non_interactive_head(head_records, tail_records, last_user_input):
        return {}
    if _has_local_deny_all_history(head_records) or _has_local_deny_all_history(tail_records):
        return {}

    final_text, turn_info = _analyze_current_turn(tail_records, payload_final, last_user_input)
    if not final_text:
        return {}

    # 3. 本地零 RPC 静音白名单与冷却阀检查
    if turn_info["has_ask_question"]:
        return {}
    if turn_info["has_swarm"]:
        return {}
    if turn_info["has_request_feedback"]:
        return {}
    if turn_info["answered_clicks_since_user_input"] >= CLICK_COOLDOWN_THRESHOLD:
        return {}
    if _is_session_paused(head_records + tail_records, last_user_input):
        return {}
    if _is_backoff_active(tail_records):
        return {}

    # 4. 纯 Tier 1 显式漏弹判定（正文末尾 260 字明确勾选/选择引语，且非阻塞/审阅等待态）
    tail = final_text[-260:]
    if BLOCKER_TAIL_RE.search(tail) or PLAN_REVIEW_WAIT_RE.search(tail):
        return {}
    if not TIER1_TAIL_RE.search(tail):
        return {}

    # 5. 仅命中高置信漏弹后，执行低开销 LS 元数据与轨迹二次校验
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
