#!/usr/bin/env python3
"""
suggested-replies 问答历史内联留痕与定时会话 DENY_ALL 自动降级 Hook（Python 3.9+）。

职责：
- PostToolUse（matcher: ask_question）：记录刚执行的 ask_question 原始问题参数、stepIdx 与错误态到隔离状态文件；
- PostInvocation / PreInvocation：
  1. 优先通过本机安全回环 RPC（GetCascadeTrajectory）获取精确结构化选中态（selectedOptionIds + writeInResponse），
     无 RPC 时无缝降级至 transcript_full.jsonl / transcript.jsonl + 贪心前缀选项匹配；
  2. 用户正常回答后，注入 systemMessage="" + metadata.user_markdown 内联 Markdown 卡片（零模型 Token、持久化留痕）；
  3. 用户主动全题跳过或取消时静默返回 {} 不刷屏；
  4. 识别定时任务/Agent API 会话的 AUTO_INTERACTION_BEHAVIOR_DENY_ALL 毫秒级自动拒弹，
     立即内联渲染带编号的备选清单，并注入极简 systemMessage 防止模型误回“已取消选项”；
- 全链路异常静默降级返回 {} 且退出码 0，绝不阻断任何会话。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from ls_transport import ls_base_url, ls_opener

DISABLE_ENV = "SUGGESTED_REPLIES_DISABLE_ASK_HISTORY"
STATE_DIR_ENV = "SUGGESTED_REPLIES_STATE_DIR"
RPC_TIMEOUT_SECONDS = 2.0
MAX_EMITTED_STEPS = 200
STALE_STATE_TTL_SECONDS = 14 * 24 * 3600
TAIL_SCAN_BYTES = 64 * 1024
QUICK_TAIL_BYTES = 32 * 1024

SAFE_CID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
ISO_FRAC_RE = re.compile(r"(\.\d+)([+-]\d{2}:\d{2}|Z)$")
ANSWER_LINE_RE = re.compile(r"^A(\d+):\s*(.*)$")
RECOMMENDED_PREFIX_RE = re.compile(r"^\(Recommended\)\s*", re.IGNORECASE)

DENY_ALL_GUARD_MESSAGE = (
    "【suggested-replies 降级护栏】当前会话因源自定时任务/Agent API 被客户端锁定 "
    "AUTO_INTERACTION_BEHAVIOR_DENY_ALL，刚才的 ask_question 是被系统瞬间自动拒绝的，"
    "并非用户手动取消。插件已将完整问题与编号选项直接内联展示给用户，请勿回复“已取消选项”"
    "也勿再次调用 ask_question，直接简短提示用户回复序号或暂停等待用户回复即可。"
)


def is_safe_conversation_id(cid: str) -> bool:
    """严格校验 conversationId，拒绝路径穿越与非法文件名字符。"""
    if not cid or cid in (".", "..") or ".." in cid:
        return False
    return bool(SAFE_CID_RE.match(cid))


def resolve_state_dir() -> Path:
    """解析 Hook 状态文件存储目录（优先显式覆盖，其次 PLUGIN_DATA，最后默认全局目录）。"""
    override = os.environ.get(STATE_DIR_ENV, "").strip()
    if override:
        return Path(override)
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return Path(plugin_data) / "ask_history"
    app_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    base = Path(app_dir) if app_dir else (Path.home() / ".gemini" / "antigravity")
    return base / "plugin_data" / "suggested-replies" / "ask_history"


def _state_path(state_dir: Path, cid: str) -> Path:
    if not is_safe_conversation_id(cid):
        raise ValueError(f"非法 conversationId: {cid!r}")
    return state_dir / f"{cid}.json"


def _default_state() -> Dict[str, Any]:
    return {"pending": [], "emittedSteps": [], "lastTranscriptSize": 0}


def load_state(state_dir: Path, cid: str) -> Dict[str, Any]:
    """读取单会话状态文件；不存在或损坏时安全回退默认空状态。"""
    path = _state_path(state_dir, cid)
    if not path.is_file():
        return _default_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return _default_state()
        pending = data.get("pending")
        emitted = data.get("emittedSteps")
        last_size = data.get("lastTranscriptSize")
        return {
            "pending": pending if isinstance(pending, list) else [],
            "emittedSteps": [int(x) for x in emitted if isinstance(x, int)][-MAX_EMITTED_STEPS:]
            if isinstance(emitted, list)
            else [],
            "lastTranscriptSize": int(last_size) if isinstance(last_size, int) and last_size >= 0 else 0,
        }
    except Exception:
        return _default_state()


def _cleanup_stale_states(state_dir: Path, now_ts: float) -> None:
    """尽力清理超过 14 天的陈旧状态文件，绝不抛出异常。"""
    try:
        cutoff = now_ts - STALE_STATE_TTL_SECONDS
        for entry in state_dir.iterdir():
            if not entry.is_file() or entry.suffix != ".json":
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                continue
    except Exception:
        return


def save_state(state_dir: Path, cid: str, state: Dict[str, Any]) -> None:
    """同目录临时文件 + fsync + os.replace 原子落盘状态。"""
    path = _state_path(state_dir, cid)
    state_dir.mkdir(parents=True, exist_ok=True)
    emitted_raw = state.get("emittedSteps") or []
    dedup_emitted: List[int] = []
    seen: Set[int] = set()
    for item in emitted_raw:
        if isinstance(item, int) and item not in seen:
            seen.add(item)
            dedup_emitted.append(item)
    payload = {
        "pending": state.get("pending") if isinstance(state.get("pending"), list) else [],
        "emittedSteps": dedup_emitted[-MAX_EMITTED_STEPS:],
        "lastTranscriptSize": int(state.get("lastTranscriptSize") or 0),
    }
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(state_dir),
            prefix=f".{cid}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, str(path))
        tmp_path = None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    _cleanup_stale_states(state_dir, time.time())


def _parse_iso_timestamp(raw: Any) -> Optional[float]:
    """兼容 Python 3.9 解析带 Z 与纳秒精度的 ISO-8601 时间戳。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    m = ISO_FRAC_RE.search(text)
    if m:
        frac = m.group(1)[1:]
        norm_frac = (frac[:6]).ljust(6, "0")
        text = text[: m.start()] + "." + norm_frac + m.group(2)
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def normalize_questions_arg(raw_questions: Any) -> List[Dict[str, Any]]:
    """标准化 toolCall.args.questions（兼容 JSON 字符串或已解析列表）。"""
    parsed = raw_questions
    if isinstance(raw_questions, str):
        text = raw_questions.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except Exception:
            return []
    if not isinstance(parsed, list):
        return []
    normalized: List[Dict[str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        q_text = str(item.get("question") or "").strip()
        raw_opts = item.get("options") or []
        opts: List[str] = []
        if isinstance(raw_opts, list):
            for opt in raw_opts:
                if isinstance(opt, dict):
                    t = str(opt.get("text") or opt.get("label") or "").strip()
                    if t:
                        opts.append(t)
                elif opt is not None:
                    t = str(opt).strip()
                    if t:
                        opts.append(t)
        is_multi = bool(item.get("is_multi_select") or item.get("isMultiSelect"))
        normalized.append(
            {
                "question": q_text,
                "options": opts,
                "isMultiSelect": is_multi,
            }
        )
    return normalized


def fetch_cascade_trajectory(
    conversation_id: str,
    *,
    address: str,
    token: str,
    timeout: float = RPC_TIMEOUT_SECONDS,
) -> Optional[Dict[str, Any]]:
    """通过安全回环传输获取本机 LS 的结构化 GetCascadeTrajectory 数据。"""
    if not conversation_id or not token:
        return None
    try:
        url = f"{ls_base_url(address)}/exa.language_server_pb.LanguageServerService/GetCascadeTrajectory"
        body = json.dumps({"cascadeId": conversation_id}, ensure_ascii=False).encode("utf-8")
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
                return None
            data = json.loads(raw)
            if not isinstance(data, dict):
                return None
            traj = data.get("trajectory")
            return traj if isinstance(traj, dict) else None
    except Exception:
        return None


def detect_deny_all_session(trajectory: Dict[str, Any]) -> bool:
    """判定会话是否处于定时任务/Agent API 锁定的 AUTO_INTERACTION_BEHAVIOR_DENY_ALL 状态。"""
    if not isinstance(trajectory, dict):
        return False
    if trajectory.get("source") == "CORTEX_TRAJECTORY_SOURCE_AGENT_API":
        return True
    exec_metas = trajectory.get("executorMetadatas")
    if isinstance(exec_metas, list):
        for meta in reversed(exec_metas):
            if not isinstance(meta, dict):
                continue
            tool_cfg = (
                meta.get("cascadeConfig", {})
                .get("plannerConfig", {})
                .get("toolConfig", {})
            )
            if isinstance(tool_cfg, dict):
                behavior = tool_cfg.get("autoInteractionBehavior")
                if behavior == "AUTO_INTERACTION_BEHAVIOR_DENY_ALL":
                    return True
                if behavior is not None:
                    return False
    return False


def _extract_questions_from_proto_step(step: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从 CORTEX_STEP_TYPE_ASK_QUESTION 的结构化 proto 字段提取完整题目、选项与选择态。"""
    aq = step.get("askQuestion")
    if not isinstance(aq, dict):
        return []
    raw_qs = aq.get("questions")
    if not isinstance(raw_qs, list):
        return []
    parsed: List[Dict[str, Any]] = []
    for item in raw_qs:
        if not isinstance(item, dict):
            continue
        q_text = str(item.get("question") or "").strip()
        is_multi = bool(item.get("isMultiSelect") or item.get("is_multi_select"))
        raw_opts = item.get("options") or []
        opt_texts: List[str] = []
        id_to_idx: Dict[str, int] = {}
        if isinstance(raw_opts, list):
            for idx, opt in enumerate(raw_opts):
                if isinstance(opt, dict):
                    text = str(opt.get("text") or "").strip()
                    opt_id = str(opt.get("id") or str(idx + 1))
                else:
                    text = str(opt).strip()
                    opt_id = str(idx + 1)
                if text:
                    id_to_idx[opt_id] = len(opt_texts)
                    opt_texts.append(text)
        raw_sel_ids = item.get("selectedOptionIds") or []
        selected_indices: List[int] = []
        if isinstance(raw_sel_ids, list):
            for sid in raw_sel_ids:
                key = str(sid)
                if key in id_to_idx:
                    idx_val = id_to_idx[key]
                    if idx_val not in selected_indices:
                        selected_indices.append(idx_val)
        write_in = str(item.get("writeInResponse") or "").strip()
        skipped = (not selected_indices) and (not write_in)
        parsed.append(
            {
                "question": q_text,
                "options": opt_texts,
                "isMultiSelect": is_multi,
                "selectedIndices": selected_indices,
                "writeIn": write_in,
                "skipped": skipped,
            }
        )
    return parsed


def extract_from_trajectory_step(
    step: Dict[str, Any],
    step_idx: int,
    trajectory: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """解析 GetCascadeTrajectory 中指定 ask_question 步骤的最终状态与结构化答案。"""
    if not isinstance(step, dict) or step.get("type") != "CORTEX_STEP_TYPE_ASK_QUESTION":
        return None
    status = str(step.get("status") or "")
    questions = _extract_questions_from_proto_step(step)

    if status == "CORTEX_STEP_STATUS_DONE":
        if not questions or all(q.get("skipped") for q in questions):
            return {"kind": "skipped", "stepIdx": step_idx, "questions": questions}
        return {"kind": "answered", "stepIdx": step_idx, "questions": questions}

    if status == "CORTEX_STEP_STATUS_ERROR":
        err_obj = step.get("error") or {}
        err_msg = ""
        if isinstance(err_obj, dict):
            err_msg = f"{err_obj.get('shortError') or ''} {err_obj.get('fullError') or ''}"
        else:
            err_msg = str(err_obj)
        if "user cancelled ask_question" in err_msg.lower():
            meta = step.get("metadata") or {}
            t0 = _parse_iso_timestamp(meta.get("startedAt") or meta.get("createdAt"))
            t1 = _parse_iso_timestamp(meta.get("completedAt"))
            duration_ms: Optional[float] = None
            if t0 is not None and t1 is not None:
                duration_ms = max(0.0, (t1 - t0) * 1000.0)
            is_deny_all = detect_deny_all_session(trajectory)
            is_fast_agent_api = (
                trajectory.get("source") == "CORTEX_TRAJECTORY_SOURCE_AGENT_API"
                and duration_ms is not None
                and duration_ms < 1000.0
            )
            if (is_deny_all or is_fast_agent_api) and questions:
                return {
                    "kind": "deny_all_rejected",
                    "stepIdx": step_idx,
                    "questions": questions,
                    "durationMs": duration_ms,
                }
        return {"kind": "cancelled", "stepIdx": step_idx, "questions": questions}

    if status == "CORTEX_STEP_STATUS_CANCELED":
        return {"kind": "cancelled", "stepIdx": step_idx, "questions": questions}

    # RUNNING / WAITING / PENDING 等尚未结束态返回 None，待下次事件处理
    return None


def resolve_transcript_candidates(transcript_path: str) -> List[Path]:
    """返回候选 transcript 路径列表：优先 transcript_full.jsonl，其次原 transcriptPath。"""
    if not transcript_path:
        return []
    p = Path(transcript_path)
    candidates: List[Path] = []
    full_p = p.parent / "transcript_full.jsonl"
    if full_p != p and full_p.is_file():
        candidates.append(full_p)
    if p.is_file():
        candidates.append(p)
    return candidates


def parse_answers_from_content(content: str, num_questions: int) -> Dict[int, str]:
    """
    解析 transcript 中 ask_question 结果步的正文（剥离时间戳头，按递增 A1:/A2: 拆题）。
    保留自定义回答中的多行换行文本。
    """
    if not content:
        return {}
    lines = content.splitlines()
    # 剥离顶部 Created At / Completed At 元数据行
    start_idx = 0
    while start_idx < len(lines) and lines[start_idx].startswith(("Created At:", "Completed At:")):
        start_idx += 1
    body_lines = lines[start_idx:]

    answers: Dict[int, List[str]] = {}
    current_q: Optional[int] = None
    last_matched_q = 0
    max_q = max(1, num_questions)

    for line in body_lines:
        m = ANSWER_LINE_RE.match(line)
        if m:
            q_num = int(m.group(1))
            if last_matched_q < q_num <= max_q:
                current_q = q_num
                last_matched_q = q_num
                answers[q_num] = [m.group(2)]
                continue
        if current_q is not None:
            answers[current_q].append(line)

    return {k: "\n".join(v).strip() for k, v in answers.items()}


def _strip_recommended(text: str) -> str:
    return RECOMMENDED_PREFIX_RE.sub("", text.strip()).strip()


def match_answer_to_options(
    answer: str,
    options: Sequence[str],
    is_multi_select: bool,
) -> Tuple[List[int], str]:
    """
    将 transcript 文本答案精确映射回选项下标列表与自定义输入（write_in）。

    多选采用从左到右贪心最长前缀匹配（严禁简单 split(", ")），
    可准确处理选项正文或自定义文本内部自带 ", " 逗号的场景。
    """
    cleaned = answer.strip()
    if not cleaned or cleaned.lower() == "user skipped":
        return ([], "")

    norm_opts = [str(o).strip() for o in options]

    if not is_multi_select:
        for idx, opt in enumerate(norm_opts):
            if cleaned == opt:
                return ([idx], "")
        stripped_ans = _strip_recommended(cleaned)
        if stripped_ans:
            for idx, opt in enumerate(norm_opts):
                if stripped_ans == _strip_recommended(opt):
                    return ([idx], "")
        return ([], cleaned)

    # 多选：从左到右贪心最长前缀匹配
    selected: List[int] = []
    used: Set[int] = set()
    custom_parts: List[str] = []

    def _find_match_at(pos: int) -> Optional[Tuple[int, int]]:
        """在 cleaned[pos:] 处寻找最长的未用已知选项，要求后接串尾或 ', '。"""
        best: Optional[Tuple[int, int]] = None  # (opt_idx, end_pos)
        for idx, opt in enumerate(norm_opts):
            if idx in used or not opt:
                continue
            candidates = [opt]
            alt = _strip_recommended(opt)
            if alt and alt != opt:
                candidates.append(alt)
            for cand in candidates:
                if cleaned.startswith(cand, pos):
                    end_pos = pos + len(cand)
                    if end_pos == len(cleaned) or cleaned.startswith(", ", end_pos):
                        if best is None or (end_pos - pos) > (best[1] - pos):
                            best = (idx, end_pos)
        return best

    pos = 0
    n = len(cleaned)
    while pos < n:
        hit = _find_match_at(pos)
        if hit is not None:
            opt_idx, end_pos = hit
            used.add(opt_idx)
            selected.append(opt_idx)
            pos = end_pos + 2 if cleaned.startswith(", ", end_pos) else end_pos
            continue

        # 当前游标未命中任何剩余选项：向后扫描直到下一个 ', ' 之后能命中剩余选项，否则直至串尾
        search_from = pos
        next_match_sep = -1
        while True:
            sep = cleaned.find(", ", search_from)
            if sep == -1:
                break
            if _find_match_at(sep + 2) is not None:
                next_match_sep = sep
                break
            search_from = sep + 2

        if next_match_sep == -1:
            part = cleaned[pos:].strip()
            if part:
                custom_parts.append(part)
            break
        part = cleaned[pos:next_match_sep].strip()
        if part:
            custom_parts.append(part)
        pos = next_match_sep + 2

    return (selected, ", ".join(custom_parts))


def _read_tail_records(path: Path, max_bytes: int = TAIL_SCAN_BYTES) -> List[Dict[str, Any]]:
    """增量读取 JSONL 文件末尾 max_bytes 并安全解析为对象列表。"""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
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


def _build_transcript_result(
    result_step: Dict[str, Any],
    step_idx: int,
    questions_spec: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """根据 transcript 中的结果步与题目定义构造统一解析结果。"""
    status = str(result_step.get("status") or "")
    content = str(result_step.get("content") or "")

    if status in ("ERROR", "CANCELED"):
        return {"kind": "cancelled", "stepIdx": step_idx, "questions": questions_spec}
    if "user cancelled ask_question" in content.lower() or "step was canceled" in content.lower():
        return {"kind": "cancelled", "stepIdx": step_idx, "questions": questions_spec}
    if status != "DONE":
        return None
    if not questions_spec:
        return None

    answers_map = parse_answers_from_content(content, len(questions_spec))
    if not answers_map:
        return None

    parsed_qs: List[Dict[str, Any]] = []
    for idx, q in enumerate(questions_spec, start=1):
        ans_text = answers_map.get(idx, "")
        sel_indices, write_in = match_answer_to_options(
            ans_text,
            q.get("options") or [],
            bool(q.get("isMultiSelect")),
        )
        skipped = (not sel_indices) and (not write_in)
        parsed_qs.append(
            {
                "question": q.get("question") or "",
                "options": list(q.get("options") or []),
                "isMultiSelect": bool(q.get("isMultiSelect")),
                "selectedIndices": sel_indices,
                "writeIn": write_in,
                "skipped": skipped,
            }
        )

    if all(q.get("skipped") for q in parsed_qs):
        return {"kind": "skipped", "stepIdx": step_idx, "questions": parsed_qs}
    return {"kind": "answered", "stepIdx": step_idx, "questions": parsed_qs}


def extract_from_transcript(
    transcript_path: str,
    step_idx: Optional[int],
    pending_questions: Optional[List[Dict[str, Any]]],
    emitted_steps: Set[int],
) -> Optional[Dict[str, Any]]:
    """降级解析通道：从 transcript_full.jsonl / transcript.jsonl 提取已完成 ask_question。"""
    for cand in resolve_transcript_candidates(transcript_path):
        records = _read_tail_records(cand, TAIL_SCAN_BYTES)
        if not records:
            continue

        # 精确路径：已知 step_idx（来自 PostToolUse）
        if step_idx is not None:
            target_pos: Optional[int] = None
            for i in range(len(records) - 1, -1, -1):
                if records[i].get("step_index") == step_idx:
                    target_pos = i
                    break
            if target_pos is None:
                continue
            q_spec = list(pending_questions) if pending_questions else []
            if not q_spec:
                for j in range(target_pos - 1, -1, -1):
                    rec = records[j]
                    if rec.get("type") == "PLANNER_RESPONSE":
                        for tc in rec.get("tool_calls") or []:
                            if isinstance(tc, dict) and tc.get("name") == "ask_question":
                                q_spec = normalize_questions_arg((tc.get("args") or {}).get("questions"))
                                break
                        break
            res = _build_transcript_result(records[target_pos], step_idx, q_spec)
            if res is not None:
                return res
            continue

        # 兜底路径：无 pending 时，从最近 USER_INPUT 之后查找最新已完成且未留痕的 ask_question
        turn_start = 0
        for i in range(len(records) - 1, -1, -1):
            if records[i].get("type") == "USER_INPUT" and records[i].get("source") == "USER_EXPLICIT":
                turn_start = i
                break

        for i in range(len(records) - 1, turn_start - 1, -1):
            rec = records[i]
            if rec.get("type") != "PLANNER_RESPONSE":
                continue
            tcs = rec.get("tool_calls") or []
            ask_positions = [
                (pos, tc)
                for pos, tc in enumerate(tcs)
                if isinstance(tc, dict) and tc.get("name") == "ask_question"
            ]
            if not ask_positions:
                continue
            # 收集该 PLANNER_RESPONSE 之后、下一个 PLANNER_RESPONSE / USER_INPUT 之前的 GENERIC 步骤
            generics: List[Dict[str, Any]] = []
            for k in range(i + 1, len(records)):
                nxt_type = records[k].get("type")
                if nxt_type in ("PLANNER_RESPONSE", "USER_INPUT"):
                    break
                if nxt_type == "GENERIC":
                    generics.append(records[k])
            if not generics:
                continue

            for tc_pos, tc in reversed(ask_positions):
                tc_id = str(tc.get("id") or "")
                q_spec = normalize_questions_arg((tc.get("args") or {}).get("questions"))
                matched_step: Optional[Dict[str, Any]] = None
                # 1) 优先按 tool_call_id 匹配
                if tc_id:
                    for g in generics:
                        if str(g.get("tool_call_id") or "") == tc_id:
                            matched_step = g
                            break
                # 2) 按内容特征匹配（A1: / cancelled）
                if matched_step is None:
                    for g in generics:
                        gc = str(g.get("content") or "")
                        if (
                            "\nA1:" in gc
                            or gc.startswith("A1:")
                            or "user cancelled ask_question" in gc.lower()
                            or "step was canceled" in gc.lower()
                        ):
                            matched_step = g
                            break
                # 3) 按并行工具调用槽位索引兜底
                if matched_step is None and tc_pos < len(generics):
                    matched_step = generics[tc_pos]

                if matched_step is None:
                    continue
                m_step_idx = matched_step.get("step_index")
                if not isinstance(m_step_idx, int) or m_step_idx in emitted_steps:
                    continue
                res = _build_transcript_result(matched_step, m_step_idx, q_spec)
                if res is not None:
                    return res
    return None


def _indent_blockquote_multiline(text: str) -> str:
    """将多行内容安全缩进到 Markdown blockquote 内，防止断块。"""
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\n>   ")


def format_option_line(text: str, checked: bool) -> str:
    """格式化单条选项勾选行；选中项在单行且不含 ** 时加粗强调。"""
    safe = _indent_blockquote_multiline(text.strip())
    if checked:
        if "\n" not in safe and "**" not in safe:
            return f"> - [x] **{safe}**"
        return f"> - [x] {safe}"
    return f"> - [ ] {safe}"


def render_answered_markdown(questions: Sequence[Dict[str, Any]]) -> str:
    """渲染用户已回答的完整留痕 Markdown（原问题 + 全部选项勾选态 + 自定义输入）。"""
    if not questions:
        return ""
    lines: List[str] = []
    multi_q = len(questions) >= 2
    if multi_q:
        lines.append(f"> **已确认（{len(questions)} 项选择）**")

    for q_idx, q in enumerate(questions, start=1):
        q_title = _indent_blockquote_multiline(str(q.get("question") or f"问题 {q_idx}").strip())
        if multi_q:
            lines.append(">")
            lines.append(f"> **{q_idx}. {q_title}**")
        else:
            lines.append(f"> **已确认：{q_title}**")

        options = q.get("options") or []
        selected_set = set(q.get("selectedIndices") or [])
        write_in = str(q.get("writeIn") or "").strip()
        skipped = bool(q.get("skipped"))

        for opt_idx, opt_text in enumerate(options):
            lines.append(format_option_line(str(opt_text), opt_idx in selected_set))

        if write_in:
            label = "自定义补充" if selected_set else "自定义回答"
            safe_write_in = _indent_blockquote_multiline(write_in)
            lines.append(f"> - [x] **{label}**：{safe_write_in}")
        elif skipped and multi_q:
            lines.append("> - *（本题已跳过）*")

    return "\n".join(lines)


def render_deny_all_markdown(questions: Sequence[Dict[str, Any]]) -> str:
    """渲染定时任务/Agent API 会话 DENY_ALL 自动拒弹时的内联编号备选卡片。"""
    if not questions:
        return ""
    lines: List[str] = []
    note = "（当前会话由定时任务创建，客户端已禁用原生弹窗，可直接回复序号，如 `1` 或 `1, 3`）"
    multi_q = len(questions) >= 2

    if multi_q:
        lines.append(f"> **待你选择（{len(questions)} 项）**{note}")
        for q_idx, q in enumerate(questions, start=1):
            q_title = _indent_blockquote_multiline(str(q.get("question") or f"问题 {q_idx}").strip())
            lines.append(">")
            lines.append(f"> **Q{q_idx}. {q_title}**")
            for opt_idx, opt_text in enumerate(q.get("options") or [], start=1):
                safe_opt = _indent_blockquote_multiline(str(opt_text).strip())
                lines.append(f"> {opt_idx}. {safe_opt}")
    else:
        q = questions[0]
        q_title = _indent_blockquote_multiline(str(q.get("question") or "请选择").strip())
        lines.append(f"> **待你选择：{q_title}**{note}")
        for opt_idx, opt_text in enumerate(q.get("options") or [], start=1):
            safe_opt = _indent_blockquote_multiline(str(opt_text).strip())
            lines.append(f"> {opt_idx}. {safe_opt}")

    return "\n".join(lines)


def _find_latest_unemitted_in_trajectory(
    trajectory: Dict[str, Any],
    emitted_steps: Set[int],
) -> Optional[Dict[str, Any]]:
    """从轨迹最新一轮（最后一个 USER_INPUT 之后）查找尚未留痕的已完成 ask_question。"""
    steps = trajectory.get("steps")
    if not isinstance(steps, list) or not steps:
        return None
    turn_start = 0
    for i in range(len(steps) - 1, -1, -1):
        st = steps[i]
        if isinstance(st, dict) and st.get("type") == "CORTEX_STEP_TYPE_USER_INPUT":
            turn_start = i
            break
    for idx in range(len(steps) - 1, turn_start - 1, -1):
        if idx in emitted_steps:
            continue
        st = steps[idx]
        if isinstance(st, dict) and st.get("type") == "CORTEX_STEP_TYPE_ASK_QUESTION":
            res = extract_from_trajectory_step(st, idx, trajectory)
            if res is not None:
                return res
    return None


def _quick_transcript_might_have_ask(
    transcript_path: str,
    last_size: int,
) -> Tuple[bool, int]:
    """零 RPC 快速检测 transcript 是否增长且尾部出现 ask_question 关键字。"""
    candidates = resolve_transcript_candidates(transcript_path)
    if not candidates:
        return (False, last_size)
    target = candidates[0]
    try:
        size = target.stat().st_size
    except OSError:
        return (False, last_size)
    if size <= last_size and last_size > 0:
        return (False, size)
    try:
        with target.open("rb") as fh:
            if size > QUICK_TAIL_BYTES:
                fh.seek(size - QUICK_TAIL_BYTES)
            chunk = fh.read()
        return (b"ask_question" in chunk, size)
    except OSError:
        return (False, last_size)


def _build_inject_output(system_message: str, user_markdown: str) -> Dict[str, Any]:
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": system_message,
                    "metadata": {
                        "user_markdown": user_markdown,
                    },
                }
            }
        ]
    }


def _handle_post_tool_use(payload: Dict[str, Any], state_dir: Path, cid: str) -> Dict[str, Any]:
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict) or tool_call.get("name") != "ask_question":
        return {}
    raw_step = payload.get("stepIdx")
    step_idx = int(raw_step) if isinstance(raw_step, int) else None
    args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
    questions = normalize_questions_arg(args.get("questions"))
    entry = {
        "stepIdx": step_idx,
        "toolCallId": str(tool_call.get("id") or ""),
        "questions": questions,
        "error": str(payload.get("error") or ""),
        "ts": time.time(),
    }

    state = load_state(state_dir, cid)
    emitted_set = set(state.get("emittedSteps") or [])
    if step_idx is not None and step_idx in emitted_set:
        return {}

    pending = [
        p
        for p in (state.get("pending") or [])
        if isinstance(p, dict) and (step_idx is None or p.get("stepIdx") != step_idx)
    ]
    pending.append(entry)
    # 防止 pending 异常堆积
    state["pending"] = pending[-10:]
    save_state(state_dir, cid, state)
    return {}


def _resolve_pending_or_fallback(
    payload: Dict[str, Any],
    state_dir: Path,
    cid: str,
    event_name: str,
) -> Dict[str, Any]:
    state = load_state(state_dir, cid)
    pending: List[Dict[str, Any]] = [p for p in (state.get("pending") or []) if isinstance(p, dict)]
    emitted_list: List[int] = [int(x) for x in (state.get("emittedSteps") or []) if isinstance(x, int)]
    emitted_set: Set[int] = set(emitted_list)
    transcript_path = str(payload.get("transcriptPath") or "")

    # PreInvocation 仅作为 PostInvocation 未刷盘时的轻量兜底：无 pending 直接零开销返回
    if event_name == "PreInvocation" and not pending:
        return {}

    # PostInvocation 无 pending 时的兜底：仅当 transcript 增长且尾部出现 ask_question 才深入检查
    new_size = int(state.get("lastTranscriptSize") or 0)
    if not pending:
        might_have, new_size = _quick_transcript_might_have_ask(transcript_path, new_size)
        if not might_have:
            if new_size != state.get("lastTranscriptSize"):
                state["lastTranscriptSize"] = new_size
                save_state(state_dir, cid, state)
            return {}

    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
    trajectory = fetch_cascade_trajectory(
        cid,
        address=address,
        token=token,
        timeout=RPC_TIMEOUT_SECONDS,
    )

    injected_steps: List[Dict[str, Any]] = []
    remaining_pending: List[Dict[str, Any]] = []
    state_dirty = False

    if pending:
        steps_list = trajectory.get("steps") if isinstance(trajectory, dict) else None
        for item in pending:
            s_idx = item.get("stepIdx")
            step_idx = int(s_idx) if isinstance(s_idx, int) else None
            if step_idx is not None and step_idx in emitted_set:
                state_dirty = True
                continue

            resolved: Optional[Dict[str, Any]] = None
            # 1) 优先从 GetCascadeTrajectory 结构化读取
            if isinstance(steps_list, list) and step_idx is not None and 0 <= step_idx < len(steps_list):
                resolved = extract_from_trajectory_step(steps_list[step_idx], step_idx, trajectory)
            # 若 stepIdx 缺失，在轨迹最新一轮搜寻
            if resolved is None and isinstance(trajectory, dict) and step_idx is None:
                resolved = _find_latest_unemitted_in_trajectory(trajectory, emitted_set)

            # 2) 降级至 transcript_full.jsonl / transcript.jsonl
            if resolved is None:
                resolved = extract_from_transcript(
                    transcript_path,
                    step_idx,
                    item.get("questions"),
                    emitted_set,
                )

            if resolved is None:
                # 尚未刷盘或步骤未完成：保留 pending（超过 120s 的过期待办自动丢弃）
                if time.time() - float(item.get("ts") or 0) < 120.0:
                    remaining_pending.append(item)
                else:
                    state_dirty = True
                continue

            res_idx = resolved.get("stepIdx")
            if isinstance(res_idx, int):
                if res_idx in emitted_set:
                    state_dirty = True
                    continue
                emitted_set.add(res_idx)
                emitted_list.append(res_idx)
            state_dirty = True

            kind = resolved.get("kind")
            if kind == "answered":
                md = render_answered_markdown(resolved.get("questions") or [])
                if md:
                    injected_steps.append(
                        {"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": md}}}
                    )
            elif kind == "deny_all_rejected":
                md = render_deny_all_markdown(resolved.get("questions") or [])
                if md:
                    injected_steps.append(
                        {
                            "systemMessage": {
                                "systemMessage": DENY_ALL_GUARD_MESSAGE,
                                "metadata": {"user_markdown": md},
                            }
                        }
                    )
            # skipped / cancelled -> 静默不刷屏
    else:
        # 无 pending 兜底路径（防某些版本未触发 PostToolUse）
        resolved = None
        if isinstance(trajectory, dict):
            resolved = _find_latest_unemitted_in_trajectory(trajectory, emitted_set)
        if resolved is None:
            resolved = extract_from_transcript(transcript_path, None, None, emitted_set)
        if resolved is not None:
            res_idx = resolved.get("stepIdx")
            if isinstance(res_idx, int) and res_idx not in emitted_set:
                emitted_set.add(res_idx)
                emitted_list.append(res_idx)
                state_dirty = True
                kind = resolved.get("kind")
                if kind == "answered":
                    md = render_answered_markdown(resolved.get("questions") or [])
                    if md:
                        injected_steps.append(
                            {"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": md}}}
                        )
                elif kind == "deny_all_rejected":
                    md = render_deny_all_markdown(resolved.get("questions") or [])
                    if md:
                        injected_steps.append(
                            {
                                "systemMessage": {
                                    "systemMessage": DENY_ALL_GUARD_MESSAGE,
                                    "metadata": {"user_markdown": md},
                                }
                            }
                        )
        if new_size != state.get("lastTranscriptSize"):
            state["lastTranscriptSize"] = new_size
            state_dirty = True

    if state_dirty or len(remaining_pending) != len(pending):
        state["pending"] = remaining_pending
        state["emittedSteps"] = emitted_list[-MAX_EMITTED_STEPS:]
        save_state(state_dir, cid, state)

    if not injected_steps:
        return {}
    return {"injectSteps": injected_steps}


def process_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """根据 hookEventName 分发处理；所有外层异常由 main 兜底静默返回 {}。"""
    if os.environ.get(DISABLE_ENV, "").strip() == "1":
        return {}
    cid = str(payload.get("conversationId") or "").strip()
    if not is_safe_conversation_id(cid):
        return {}
    event_name = str(payload.get("hookEventName") or "").strip()
    state_dir = resolve_state_dir()

    if event_name == "PostToolUse":
        return _handle_post_tool_use(payload, state_dir, cid)
    if event_name in ("PostInvocation", "PreInvocation"):
        return _resolve_pending_or_fallback(payload, state_dir, cid, event_name)
    return {}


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
        print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
