#!/usr/bin/env python3
"""
Suggested Replies 胶囊互动质量与 Stop Guard 误报率聚合审计工具（v3.2.0，Python 3.9+，零外部依赖）。

职责：
- 扫描指定 brain 目录下时间窗内的会话日志（优先 transcript_full.jsonl，回退 transcript.jsonl）；
- 准确区分主用户交互对话、子代理、swarm_worker、suppress-followup-card 派发子对话、
  非 USER_EXPLICIT 会话以及自动化/定时流水线（含 DENY_ALL）会话；
- 聚合输出互动密度、结果分布、单选/多选勾选质量、选项类别偏好、连续纯点卡链、
  Stop Guard 触发与非主会话误报率，以及对照参考基线的健康检查结论；
- 严格遵守隐私脱敏（PII-Free）原则：无论 table 还是 json 输出，均绝不包含任何用户输入原文、
  问题/选项原文、自定义回答原文、路径名、项目名或会话 ID。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

VERSION = "3.2.0"

# 时间戳与回答解析正则（兼容 Python 3.9，无运行时类型并集）
ISO_FRAC_RE = re.compile(r"(\.\d+)([+-]\d{2}:\d{2}|Z)$")
ANSWER_LINE_RE = re.compile(r"^A(\d+):\s*(.*)$")
RECOMMENDED_PREFIX_RE = re.compile(r"^\(Recommended\)\s*", re.IGNORECASE)
USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)

# 非主会话 / 自动化流水线识别特征
AUTOMATION_PROMPT_RE = re.compile(
    r"(全自动流水线|只读审计与提案流水线|\[AUTOMATION\b|scheduled automation|headless mode|\bagy\s+-p\b)",
    re.IGNORECASE,
)
STOP_GUARD_MARKER_RE = re.compile(r"suggested-replies(?:\s+v\d+(?:\.\d+)*)?\s+漏弹兜底")
DENY_ALL_MARKERS = ("AUTO_INTERACTION_BEHAVIOR_DENY_ALL", "suggested-replies 降级护栏")
HEAD_SCAN_LIMIT = 12
DENY_ALL_MAX_SECONDS = 2.0

# 多选卡互斥提示词检测正则（命中表示误把互斥项塞进多选卡）
EXCLUSIVE_HINT_RE = re.compile(
    r"((?<!不)仅|暂不|暂缓|保持现状|跳过|不执行|不修改|先不做|原地保留|只保留|维持原样"
    r"|\bskip\b|keep as is|do nothing|leave unchanged)",
    re.IGNORECASE,
)

# 多选选项语义分类正则（互斥归类优先级：housekeeping -> scope_expand -> close_loop）
HOUSEKEEPING_OPT_RE = re.compile(
    r"(索引|gitnexus|冷归档|归档|worktree|清理分支|删分支|删除旧|清理旧|旧分支|脏文件|清理临时"
    r"|文档同步|更新文档|同步文档|更新记忆|changelog|readme|账单|计费|卸载旧|缓存清理|垃圾回收"
    r"|\barchive\b|\bcleanup\b|clean\s+up|\bprune\b|\bindex\b|\bgc\b|\bstale\b|\bhousekeeping\b)",
    re.IGNORECASE,
)
SCOPE_EXPAND_OPT_RE = re.compile(
    r"(重构|顺便|顺手|另外|额外|扩展|新增功能|新功能|全面审计|全仓|跨项目|派发|迁移|同步升级"
    r"|排查其他|优化性能|改造|扩充|顺带|衍生"
    r"|\brefactor\b|\bexpand\b|\bmigrate\b|\bextra\b|\bbonus\b|\badditional\b|new\s+feature|\brewrite\b|\bupgrade\b)",
    re.IGNORECASE,
)
CLOSE_LOOP_OPT_RE = re.compile(
    r"((?<!暂不)(?<!暂缓)(?<!不)(?:提交|推送|合并|发版|发布|部署|单测|测试|编译|构建|装机|真机|回归|验证|核验|重启|收尾|修复|合入)"
    r"|\bcommit\b|\bpush\b|\bmerge\b|\btest\b|\bbuild\b|\bdeploy\b|\bverify\b|\brelease\b|\blint\b|\bcheck\b|\bpr\b)",
    re.IGNORECASE,
)

# 健康检查参考基线阈值
THRESHOLD_CYCLE_EMISSION_RATE = 0.35
THRESHOLD_MULTI_ALL_SELECTED_RATE = 0.45
THRESHOLD_STOP_GUARD_FP_RATE = 0.0
THRESHOLD_INVALID_CALLS = 0
THRESHOLD_EXCLUSIVE_HINT_VIOLATIONS = 0

OUTCOME_KEYS = (
    "ANSWERED",
    "USER_CANCELED",
    "SKIPPED",
    "DENY_ALL",
    "INVALID",
    "PENDING_OR_END",
)


def _safe_rate(numerator: int, denominator: int) -> float:
    """安全计算比率并保留 4 位小数，分母为 0 时返回 0.0。"""
    if denominator <= 0:
        return 0.0
    return round(float(numerator) / float(denominator), 4)


def parse_iso_timestamp(raw: Any) -> Optional[float]:
    """兼容 Python 3.9 解析带 Z、时区偏移、纯日期及纳秒精度的 ISO-8601 时间戳。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        text = text + "T00:00:00+00:00"
    elif text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    m = ISO_FRAC_RE.search(text)
    if m:
        frac = m.group(1)[1:]
        norm_frac = (frac[:6]).ljust(6, "0")
        text = text[: m.start()] + "." + norm_frac + m.group(2)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def format_utc_iso(ts: float) -> str:
    """将 Unix 时间戳格式化为精确到秒的 UTC ISO-8601 字符串。"""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_default_brain_dir() -> Path:
    """解析默认 brain 目录：优先 $ANTIGRAVITY_APP_DATA_DIR/brain，否则 ~/.gemini/antigravity/brain。"""
    app_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if app_dir:
        return Path(app_dir).expanduser() / "brain"
    return Path.home() / ".gemini" / "antigravity" / "brain"


def resolve_transcript_file(conv_dir: Path) -> Optional[Path]:
    """定位单会话 transcript 文件：优先 transcript_full.jsonl，无则回退 transcript.jsonl。"""
    logs_dir = conv_dir / ".system_generated" / "logs"
    full_path = logs_dir / "transcript_full.jsonl"
    if full_path.is_file():
        return full_path
    compact_path = logs_dir / "transcript.jsonl"
    if compact_path.is_file():
        return compact_path
    return None


def read_jsonl_records(path: Path) -> List[Dict[str, Any]]:
    """流式容错读取 JSONL 文件，跳过损坏行与非对象记录，绝不因异常中断。"""
    records: List[Dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
    except OSError:
        return []
    return records


def _extract_user_request(content: str) -> str:
    """提取 USER_INPUT 中的 <USER_REQUEST> 正文，无标签时返回原文。"""
    m = USER_REQUEST_RE.search(content or "")
    return (m.group(1) if m else (content or "")).strip()


def _strip_recommended(text: str) -> str:
    """剥离选项或答案开头的 (Recommended) 前缀。"""
    return RECOMMENDED_PREFIX_RE.sub("", text.strip()).strip()


def _has_recommended_prefix(text: str) -> bool:
    """判断选项文本是否以 (Recommended) 前缀开头。"""
    return bool(RECOMMENDED_PREFIX_RE.match(text.strip()))


def normalize_questions_arg(raw_questions: Any) -> Tuple[List[Dict[str, Any]], bool]:
    """
    标准化 ask_question 的 questions 参数并返回 (题目列表, schema是否合法)。

    必填契约：questions 须为非空列表，且每题包含非空 question 字段与非空 options 列表。
    """
    parsed = raw_questions
    if isinstance(raw_questions, str):
        text = raw_questions.strip()
        if not text:
            return ([], False)
        try:
            parsed = json.loads(text)
        except Exception:
            return ([], False)
    if not isinstance(parsed, list) or not parsed:
        return ([], False)

    normalized: List[Dict[str, Any]] = []
    schema_valid = True
    for item in parsed:
        if not isinstance(item, dict):
            schema_valid = False
            continue
        q_text = str(item.get("question") or "").strip()
        raw_opts = item.get("options")
        opts: List[str] = []
        if isinstance(raw_opts, list):
            for opt in raw_opts:
                if isinstance(opt, dict):
                    opt_text = str(opt.get("text") or opt.get("label") or "").strip()
                    if opt_text:
                        opts.append(opt_text)
                elif opt is not None:
                    opt_text = str(opt).strip()
                    if opt_text:
                        opts.append(opt_text)
        if not q_text or not opts:
            schema_valid = False
        is_multi = bool(item.get("is_multi_select") or item.get("isMultiSelect"))
        normalized.append(
            {
                "question": q_text,
                "options": opts,
                "is_multi_select": is_multi,
            }
        )
    if not normalized:
        schema_valid = False
    return (normalized, schema_valid)


def parse_answers_from_content(content: str, num_questions: int) -> Dict[int, str]:
    """解析 ask_question 结果步正文：剥离顶部时间戳头，按递增 A1:/A2: 拆题并保留多行文本。"""
    if not content:
        return {}
    lines = content.splitlines()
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


def match_answer_to_options(
    answer: str,
    options: Sequence[str],
    is_multi_select: bool,
) -> Tuple[List[int], str]:
    """
    将 transcript 文本答案映射回选项下标列表与自定义补充输入文本。

    多选采用从左到右贪心最长前缀匹配（绝不简单 split(", ")），
    可准确处理选项文本或自定义文本内部自带 ", " 逗号以及 (Recommended) 前缀剥离的场景。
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

    selected: List[int] = []
    used: Set[int] = set()
    custom_parts: List[str] = []

    def _find_match_at(pos: int) -> Optional[Tuple[int, int]]:
        """在 cleaned[pos:] 处寻找最长的未用已知选项，要求后接串尾或 ', '。"""
        best: Optional[Tuple[int, int]] = None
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
    total_len = len(cleaned)
    while pos < total_len:
        hit = _find_match_at(pos)
        if hit is not None:
            opt_idx, end_pos = hit
            used.add(opt_idx)
            selected.append(opt_idx)
            pos = end_pos + 2 if cleaned.startswith(", ", end_pos) else end_pos
            continue

        # 当前游标未命中剩余选项：向后扫描下一个 ', ' 之后可命中剩余选项的位置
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


def _extract_step_duration_seconds(step: Dict[str, Any]) -> Optional[float]:
    """提取结果步的 Created At 与 Completed At 耗时（秒）。"""
    content = str(step.get("content") or "")
    created_raw: Optional[str] = None
    completed_raw: Optional[str] = None
    for line in content.splitlines()[:8]:
        if line.startswith("Created At:") and created_raw is None:
            created_raw = line[len("Created At:") :].strip()
        elif line.startswith("Completed At:") and completed_raw is None:
            completed_raw = line[len("Completed At:") :].strip()
    if created_raw is None and isinstance(step.get("created_at"), str):
        created_raw = str(step.get("created_at"))
    if completed_raw is None and isinstance(step.get("completed_at"), str):
        completed_raw = str(step.get("completed_at"))
    t0 = parse_iso_timestamp(created_raw)
    t1 = parse_iso_timestamp(completed_raw)
    if t0 is None or t1 is None:
        return None
    return t1 - t0


def _strip_timestamp_header(content: str) -> str:
    """剥离结果步正文顶部的 Created At / Completed At 行并返回剩余文本。"""
    lines = content.splitlines()
    idx = 0
    while idx < len(lines) and lines[idx].startswith(("Created At:", "Completed At:")):
        idx += 1
    return "\n".join(lines[idx:]).strip()


def _find_ask_result_step(
    records: Sequence[Dict[str, Any]],
    pr_index: int,
    num_tool_calls: int,
    consumed: Set[int],
) -> Optional[Tuple[int, Dict[str, Any]]]:
    """在 PLANNER_RESPONSE 之后寻找与当前 ask_question 对应的 GENERIC 结果步。"""
    fallback_candidate: Optional[Tuple[int, Dict[str, Any]]] = None
    for j in range(pr_index + 1, len(records)):
        rec = records[j]
        rtype = rec.get("type")
        if rtype in ("PLANNER_RESPONSE", "USER_INPUT"):
            break
        if rtype != "GENERIC" or j in consumed:
            continue
        status = str(rec.get("status") or "").upper()
        content = str(rec.get("content") or "")
        body = _strip_timestamp_header(content)
        body_lower = body.lower()

        # 高置信匹配：显式 A1: 回答、取消/拒弹错误、非法参数错误
        if re.search(r"(?m)^A1:", body):
            return (j, rec)
        if "user cancelled ask_question" in body_lower or "step was canceled" in body_lower:
            return (j, rec)
        if status == "INVALID" and (
            num_tool_calls == 1
            or "invalid tool call" in body_lower
            or "invalid arguments" in body_lower
            or "ask_question" in body_lower
            or "questions" in body_lower
        ):
            return (j, rec)
        if status in ("ERROR", "CANCELED") and (
            num_tool_calls == 1
            or "ask_question" in body_lower
            or "invalid" in body_lower
            or "questions" in body_lower
            or "required" in body_lower
        ):
            return (j, rec)

        # 单工具调用时保留首个 GENERIC 作为兜底（如 PENDING / RUNNING）
        if num_tool_calls == 1 and fallback_candidate is None:
            fallback_candidate = (j, rec)

    return fallback_candidate


def _classify_multi_option_category(option_text: str) -> Optional[str]:
    """将多选选项归类为 housekeeping / scope_expand / close_loop，未命中返回 None。"""
    cleaned = _strip_recommended(option_text)
    if not cleaned:
        return None
    if HOUSEKEEPING_OPT_RE.search(cleaned):
        return "housekeeping"
    if SCOPE_EXPAND_OPT_RE.search(cleaned):
        return "scope_expand"
    if CLOSE_LOOP_OPT_RE.search(cleaned):
        return "close_loop"
    return None


def _has_exclusive_hint(options: Sequence[str]) -> bool:
    """检测多选题选项中是否存在互斥/跳过/仅执行单一动作等违规提示。"""
    for opt in options:
        if EXCLUSIVE_HINT_RE.search(_strip_recommended(opt)):
            return True
    return False


def _extract_ask_events(records: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """提取会话内全部 ask_question 调用、匹配结果步并解析单题作答结构。"""
    events: List[Dict[str, Any]] = []
    for i, rec in enumerate(records):
        if rec.get("type") != "PLANNER_RESPONSE":
            continue
        raw_tcs = rec.get("tool_calls") or []
        if not isinstance(raw_tcs, list):
            continue
        valid_tcs = [tc for tc in raw_tcs if isinstance(tc, dict)]
        ask_tcs = [tc for tc in valid_tcs if tc.get("name") == "ask_question"]
        if not ask_tcs:
            continue

        consumed: Set[int] = set()
        for tc in ask_tcs:
            args = tc.get("args")
            raw_questions = args.get("questions") if isinstance(args, dict) else None
            questions_spec, schema_valid = normalize_questions_arg(raw_questions)

            found = _find_ask_result_step(records, i, len(valid_tcs), consumed)
            result_step: Optional[Dict[str, Any]] = None
            if found is not None:
                res_idx, result_step = found
                consumed.add(res_idx)

            outcome = "PENDING_OR_END"
            parsed_questions: List[Dict[str, Any]] = []

            if result_step is None:
                # 若无结果步但参数非法且后续已有新轮次，判 INVALID；否则为挂起或结束
                has_following_turn = any(
                    r.get("type") in ("PLANNER_RESPONSE", "USER_INPUT")
                    for r in records[i + 1 :]
                )
                if not schema_valid and has_following_turn:
                    outcome = "INVALID"
                else:
                    outcome = "PENDING_OR_END"
            else:
                status = str(result_step.get("status") or "").upper()
                content = str(result_step.get("content") or "")
                body = _strip_timestamp_header(content)
                body_lower = body.lower()

                if status == "INVALID":
                    outcome = "INVALID"
                elif "user cancelled ask_question" in body_lower:
                    duration = _extract_step_duration_seconds(result_step)
                    if duration is not None and -1.0 <= duration <= DENY_ALL_MAX_SECONDS:
                        outcome = "DENY_ALL"
                    else:
                        outcome = "USER_CANCELED"
                elif status == "CANCELED" or "step was canceled" in body_lower:
                    outcome = "USER_CANCELED"
                elif status == "ERROR":
                    # 非取消类的 ERROR（如参数 schema 校验失败）归为 INVALID
                    outcome = "INVALID"
                elif status == "DONE":
                    if not schema_valid:
                        outcome = "INVALID"
                    else:
                        answers_map = parse_answers_from_content(content, len(questions_spec))
                        if not answers_map:
                            outcome = "PENDING_OR_END"
                        else:
                            for q_idx, q in enumerate(questions_spec, start=1):
                                ans_text = answers_map.get(q_idx, "")
                                sel_indices, custom_text = match_answer_to_options(
                                    ans_text,
                                    q["options"],
                                    bool(q["is_multi_select"]),
                                )
                                skipped = (not sel_indices) and (not custom_text)
                                parsed_questions.append(
                                    {
                                        "options": q["options"],
                                        "is_multi_select": bool(q["is_multi_select"]),
                                        "selected_indices": sel_indices,
                                        "has_custom": bool(custom_text),
                                        "skipped": skipped,
                                    }
                                )
                            if all(pq["skipped"] for pq in parsed_questions):
                                outcome = "SKIPPED"
                            else:
                                outcome = "ANSWERED"
                else:
                    outcome = "PENDING_OR_END"

            events.append(
                {
                    "record_index": i,
                    "outcome": outcome,
                    "schema_valid": schema_valid,
                    "questions_spec": questions_spec,
                    "parsed_questions": parsed_questions,
                }
            )
    return events


def _classify_conversation(
    records: Sequence[Dict[str, Any]],
    ask_events: Sequence[Dict[str, Any]],
) -> str:
    """
    将单场会话分类为互斥角色：
    - 'main': 主用户交互对话
    - 'automation': 自动化/定时流水线或 DENY_ALL 会话
    - 'swarm_worker': swarm 工作节点
    - 'dispatched_suppressed': 含 suppress-followup-card 的派发子对话
    - 'subagent': 子代理会话
    - 'non_explicit': 无 USER_EXPLICIT 或首条输入非 USER_EXPLICIT 的会话
    - 'empty': 空或损坏日志
    """
    if not records:
        return "empty"

    head = records[:HEAD_SCAN_LIMIT]
    for rec in head:
        # 仅检查用户输入与系统注入消息，避免主对话读取插件源码（GENERIC 工具输出）时误判
        if rec.get("type") not in ("USER_INPUT", "SYSTEM_MESSAGE"):
            continue
        content = str(rec.get("content") or "")
        if "<swarm_worker>" in content:
            return "swarm_worker"
        if "suppress-followup-card" in content or "suggested-replies 会话级" in content:
            return "dispatched_suppressed"
        if "<SUBAGENT_TASK>" in content or "parentConversationId=" in content:
            return "subagent"

    first_ui: Optional[Dict[str, Any]] = None
    has_user_explicit = False
    for rec in records:
        if rec.get("type") == "USER_INPUT":
            if first_ui is None:
                first_ui = rec
            if rec.get("source") == "USER_EXPLICIT":
                has_user_explicit = True
                break

    if first_ui is None or first_ui.get("source") != "USER_EXPLICIT" or not has_user_explicit:
        return "non_explicit"

    # 检测自动化/定时流水线或本地 DENY_ALL 特征
    first_prompt = _extract_user_request(str(first_ui.get("content") or ""))
    if AUTOMATION_PROMPT_RE.search(first_prompt):
        return "automation"

    for rec in records:
        if rec.get("type") == "SYSTEM_MESSAGE":
            content = str(rec.get("content") or "")
            if any(marker in content for marker in DENY_ALL_MARKERS):
                return "automation"

    if any(ev["outcome"] == "DENY_ALL" for ev in ask_events):
        return "automation"

    return "main"


def _count_stop_guard_firings(records: Sequence[Dict[str, Any]]) -> int:
    """统计本会话内由 Stop Guard 真实注入的 SYSTEM_MESSAGE 触发次数（忽略普通工具读取源码内容）。"""
    count = 0
    for rec in records:
        if rec.get("type") != "SYSTEM_MESSAGE":
            continue
        content = str(rec.get("content") or "")
        if STOP_GUARD_MARKER_RE.search(content):
            count += 1
    return count


def _compute_click_chain_flags(
    records: Sequence[Dict[str, Any]],
    ask_events: Sequence[Dict[str, Any]],
    user_explicit_turns: int,
) -> Tuple[bool, bool]:
    """
    计算单场主对话的点击链异常标记：
    - has_3plus_pure_clicks: 是否存在连续 >= 3 轮纯点卡（中间无自由 USER_EXPLICIT 且卡片无手打自定义输入）
    - is_u1_only_2plus_clicks: 是否为 U=1 变异（整场仅 1 次 USER_EXPLICIT 且已作答卡片数 >= 2）
    """
    ask_by_idx: Dict[int, List[Dict[str, Any]]] = {}
    answered_asks = 0
    for ev in ask_events:
        if ev["outcome"] == "ANSWERED":
            answered_asks += 1
            ask_by_idx.setdefault(int(ev["record_index"]), []).append(ev)

    pure_streak = 0
    max_pure_streak = 0
    for idx, rec in enumerate(records):
        if rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT":
            pure_streak = 0
        if idx in ask_by_idx:
            for ev in ask_by_idx[idx]:
                pqs = ev["parsed_questions"]
                has_any_custom = any(pq.get("has_custom") for pq in pqs if not pq.get("skipped"))
                if has_any_custom:
                    pure_streak = 0
                else:
                    pure_streak += 1
                    if pure_streak > max_pure_streak:
                        max_pure_streak = pure_streak

    has_3plus_pure = max_pure_streak >= 3
    is_u1_2plus = user_explicit_turns == 1 and answered_asks >= 2
    return (has_3plus_pure, is_u1_2plus)


def audit_brain_dir(
    brain_dir: Path,
    *,
    since_ts: float,
) -> Dict[str, Any]:
    """扫描 brain_dir 中时间窗内的会话并返回严格脱敏的聚合审计报告字典。"""
    brain_exists = brain_dir.is_dir()

    scanned_conversations = 0
    main_conversations = 0
    conversations_with_ask = 0
    automation_conversations = 0

    user_explicit_turns = 0
    main_ask_total = 0
    main_answered_asks = 0

    outcomes: Dict[str, int] = {k: 0 for k in OUTCOME_KEYS}

    single_total = 0
    single_opt0_count = 0
    single_opt0_recommended_count = 0
    single_custom_only_count = 0

    multi_total = 0
    multi_all_selected_count = 0
    multi_options_offered = 0
    multi_options_selected = 0
    multi_with_custom_count = 0
    multi_exclusive_hint_violations = 0

    cat_counts: Dict[str, Dict[str, int]] = {
        "close_loop": {"selected": 0, "offered": 0},
        "scope_expand": {"selected": 0, "offered": 0},
        "housekeeping": {"selected": 0, "offered": 0},
    }

    convs_with_3plus_pure_clicks = 0
    convs_u1_only_2plus_clicks = 0

    stop_guard_total = 0
    stop_guard_fp_non_main = 0

    if brain_exists:
        try:
            entries = sorted(brain_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []

        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
                transcript_path = resolve_transcript_file(entry)
                if transcript_path is None:
                    continue
                if transcript_path.stat().st_mtime < since_ts:
                    continue
            except OSError:
                continue

            scanned_conversations += 1
            records = read_jsonl_records(transcript_path)
            ask_events = _extract_ask_events(records)
            conv_role = _classify_conversation(records, ask_events)

            # 统计全量 Stop Guard 触发与非主会话误报
            sg_count = _count_stop_guard_firings(records)
            stop_guard_total += sg_count
            if conv_role != "main":
                stop_guard_fp_non_main += sg_count

            # 统计全量 outcomes（使自动化会话中的 DENY_ALL 与任何 INVALID 均被完整捕获）
            for ev in ask_events:
                outcomes[ev["outcome"]] += 1

            if conv_role == "automation":
                automation_conversations += 1
                continue

            if conv_role != "main":
                continue

            # 以下仅针对主用户交互对话聚合体验指标
            main_conversations += 1
            if ask_events:
                conversations_with_ask += 1

            conv_user_turns = sum(
                1
                for rec in records
                if rec.get("type") == "USER_INPUT" and rec.get("source") == "USER_EXPLICIT"
            )
            user_explicit_turns += conv_user_turns
            main_ask_total += len(ask_events)

            for ev in ask_events:
                outcome = ev["outcome"]
                # 所有有效多选题均检查互斥违规（即使被取消或跳过也不逃逸审计）
                if outcome != "INVALID":
                    for q_spec in ev["questions_spec"]:
                        if q_spec.get("is_multi_select") and _has_exclusive_hint(q_spec.get("options") or []):
                            multi_exclusive_hint_violations += 1

                if outcome != "ANSWERED":
                    continue
                main_answered_asks += 1

                for pq in ev["parsed_questions"]:
                    if pq["skipped"]:
                        continue
                    opts: List[str] = pq["options"]
                    sel_indices: List[int] = pq["selected_indices"]
                    has_custom: bool = bool(pq["has_custom"])

                    if not pq["is_multi_select"]:
                        single_total += 1
                        if not sel_indices and has_custom:
                            single_custom_only_count += 1
                        elif sel_indices == [0] and not has_custom:
                            single_opt0_count += 1
                            if opts and _has_recommended_prefix(opts[0]):
                                single_opt0_recommended_count += 1
                    else:
                        multi_total += 1
                        num_opts = len(opts)
                        multi_options_offered += num_opts
                        multi_options_selected += len(sel_indices)
                        if num_opts > 0 and len(sel_indices) == num_opts:
                            multi_all_selected_count += 1
                        if has_custom:
                            multi_with_custom_count += 1

                        selected_set = set(sel_indices)
                        for idx_opt, opt_text in enumerate(opts):
                            cat = _classify_multi_option_category(opt_text)
                            if cat is not None:
                                cat_counts[cat]["offered"] += 1
                                if idx_opt in selected_set:
                                    cat_counts[cat]["selected"] += 1

            has_3plus_pure, is_u1_2plus = _compute_click_chain_flags(
                records, ask_events, conv_user_turns
            )
            if has_3plus_pure:
                convs_with_3plus_pure_clicks += 1
            if is_u1_2plus:
                convs_u1_only_2plus_clicks += 1

    interaction_cycles = user_explicit_turns + main_answered_asks
    cycle_emission_rate = _safe_rate(main_ask_total, interaction_cycles)
    ask_per_user_turn = _safe_rate(main_ask_total, user_explicit_turns)

    single_opt0_rate = _safe_rate(single_opt0_count, single_total)
    multi_all_selected_rate = _safe_rate(multi_all_selected_count, multi_total)
    avg_option_checked_rate = _safe_rate(multi_options_selected, multi_options_offered)
    stop_guard_fp_rate = _safe_rate(stop_guard_fp_non_main, stop_guard_total)

    option_categories_multi: Dict[str, Dict[str, Any]] = {}
    for cat_key in ("close_loop", "scope_expand", "housekeeping"):
        sel = cat_counts[cat_key]["selected"]
        off = cat_counts[cat_key]["offered"]
        option_categories_multi[cat_key] = {
            "selected": sel,
            "offered": off,
            "rate": _safe_rate(sel, off),
        }

    health_checks = {
        "cycle_emission_rate": {
            "status": "PASS" if cycle_emission_rate <= THRESHOLD_CYCLE_EMISSION_RATE else "WARN",
            "value": cycle_emission_rate,
            "threshold": f"<= {THRESHOLD_CYCLE_EMISSION_RATE:.2f}",
        },
        "multi_all_selected_rate": {
            "status": "PASS" if multi_all_selected_rate <= THRESHOLD_MULTI_ALL_SELECTED_RATE else "WARN",
            "value": multi_all_selected_rate,
            "threshold": f"<= {THRESHOLD_MULTI_ALL_SELECTED_RATE:.2f}",
        },
        "stop_guard_fp_rate": {
            "status": "PASS" if stop_guard_fp_rate == THRESHOLD_STOP_GUARD_FP_RATE else "WARN",
            "value": stop_guard_fp_rate,
            "threshold": "== 0.0",
        },
        "invalid_calls": {
            "status": "PASS" if outcomes["INVALID"] == THRESHOLD_INVALID_CALLS else "WARN",
            "value": outcomes["INVALID"],
            "threshold": "== 0",
        },
        "exclusive_hint_violations": {
            "status": (
                "PASS"
                if multi_exclusive_hint_violations == THRESHOLD_EXCLUSIVE_HINT_VIOLATIONS
                else "WARN"
            ),
            "value": multi_exclusive_hint_violations,
            "threshold": "== 0",
        },
    }

    return {
        "window": {
            "brain_dir_exists": brain_exists,
            "since": format_utc_iso(since_ts),
            "scanned_conversations": scanned_conversations,
            "main_conversations": main_conversations,
            "conversations_with_ask": conversations_with_ask,
            "automation_conversations": automation_conversations,
        },
        "density": {
            "user_explicit_turns": user_explicit_turns,
            "ask_total": main_ask_total,
            "ask_per_user_turn": ask_per_user_turn,
            "interaction_cycles": interaction_cycles,
            "cycle_emission_rate": cycle_emission_rate,
        },
        "outcomes": outcomes,
        "single_select": {
            "total": single_total,
            "opt0_count": single_opt0_count,
            "opt0_rate": single_opt0_rate,
            "opt0_recommended_count": single_opt0_recommended_count,
            "custom_only_count": single_custom_only_count,
        },
        "multi_select": {
            "total": multi_total,
            "all_selected_count": multi_all_selected_count,
            "all_selected_rate": multi_all_selected_rate,
            "options_offered": multi_options_offered,
            "options_selected": multi_options_selected,
            "avg_option_checked_rate": avg_option_checked_rate,
            "with_custom_count": multi_with_custom_count,
            "exclusive_hint_violations": multi_exclusive_hint_violations,
        },
        "option_categories_multi": option_categories_multi,
        "click_chains": {
            "convs_with_3plus_pure_clicks": convs_with_3plus_pure_clicks,
            "convs_u1_only_2plus_clicks": convs_u1_only_2plus_clicks,
        },
        "stop_guard": {
            "total_firings": stop_guard_total,
            "false_positives_non_main": stop_guard_fp_non_main,
            "false_positive_rate": stop_guard_fp_rate,
        },
        "health_checks": health_checks,
    }


def _fmt_pct(rate: float) -> str:
    """将 0..1 浮点比率格式化为百分比字符串。"""
    return f"{rate * 100.0:.1f}%"


def format_table_report(report: Dict[str, Any]) -> str:
    """将聚合审计报告渲染为严格脱敏的可读文本表格。"""
    w = report["window"]
    d = report["density"]
    o = report["outcomes"]
    ss = report["single_select"]
    ms = report["multi_select"]
    cats = report["option_categories_multi"]
    cc = report["click_chains"]
    sg = report["stop_guard"]
    hc = report["health_checks"]

    lines: List[str] = [
        f"Suggested Replies Capsule Metrics Audit (v{VERSION}, PII-Free)",
        "=" * 64,
        "[Window]",
        f"  brain_dir_exists        : {w['brain_dir_exists']}",
        f"  since                   : {w['since']}",
        f"  scanned_conversations   : {w['scanned_conversations']}",
        f"  main_conversations      : {w['main_conversations']}",
        f"  conversations_with_ask  : {w['conversations_with_ask']}",
        f"  automation_conversations: {w['automation_conversations']}",
        "",
        "[Density (Main Conversations)]",
        f"  user_explicit_turns     : {d['user_explicit_turns']}",
        f"  ask_total               : {d['ask_total']}",
        f"  ask_per_user_turn       : {d['ask_per_user_turn']:.4f}",
        f"  interaction_cycles      : {d['interaction_cycles']}",
        f"  cycle_emission_rate     : {d['cycle_emission_rate']:.4f} ({_fmt_pct(d['cycle_emission_rate'])})",
        "",
        "[Outcomes (All Scanned)]",
        f"  ANSWERED                : {o['ANSWERED']}",
        f"  USER_CANCELED           : {o['USER_CANCELED']}",
        f"  SKIPPED                 : {o['SKIPPED']}",
        f"  DENY_ALL                : {o['DENY_ALL']}",
        f"  INVALID                 : {o['INVALID']}",
        f"  PENDING_OR_END          : {o['PENDING_OR_END']}",
        "",
        "[Single-Select (Answered)]",
        f"  total                   : {ss['total']}",
        f"  opt0_count              : {ss['opt0_count']} ({_fmt_pct(ss['opt0_rate'])})",
        f"  opt0_recommended_count  : {ss['opt0_recommended_count']}",
        f"  custom_only_count       : {ss['custom_only_count']}",
        "",
        "[Multi-Select (Answered / Violations)]",
        f"  total                   : {ms['total']}",
        f"  all_selected_count      : {ms['all_selected_count']} ({_fmt_pct(ms['all_selected_rate'])})",
        f"  options_selected/offered: {ms['options_selected']}/{ms['options_offered']} ({_fmt_pct(ms['avg_option_checked_rate'])})",
        f"  with_custom_count       : {ms['with_custom_count']}",
        f"  exclusive_hint_violation: {ms['exclusive_hint_violations']}",
        "",
        "[Option Categories (Multi-Select Answered)]",
    ]
    for cat_key in ("close_loop", "scope_expand", "housekeeping"):
        item = cats[cat_key]
        lines.append(
            f"  {cat_key:<24}: {item['selected']}/{item['offered']} ({_fmt_pct(item['rate'])})"
        )

    lines.extend(
        [
            "",
            "[Click Chains (Main Conversations)]",
            f"  convs_3plus_pure_clicks : {cc['convs_with_3plus_pure_clicks']}",
            f"  convs_u1_2plus_clicks   : {cc['convs_u1_only_2plus_clicks']}",
            "",
            "[Stop Guard]",
            f"  total_firings           : {sg['total_firings']}",
            f"  false_positives_non_main: {sg['false_positives_non_main']} ({_fmt_pct(sg['false_positive_rate'])})",
            "",
            "[Health Checks]",
        ]
    )
    for key in (
        "cycle_emission_rate",
        "multi_all_selected_rate",
        "stop_guard_fp_rate",
        "invalid_calls",
        "exclusive_hint_violations",
    ):
        chk = hc[key]
        lines.append(
            f"  [{chk['status']}] {key:<26} value={chk['value']} (target {chk['threshold']})"
        )

    return "\n".join(lines)


def _positive_float(raw: str) -> float:
    """argparse 类型校验器：仅允许有限正数。"""
    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive number") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return val


def build_arg_parser() -> argparse.ArgumentParser:
    """构建 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        description="Suggested Replies 胶囊互动指标与 Stop Guard 误报聚合审计工具（PII-Free）",
    )
    parser.add_argument(
        "--brain-dir",
        default="",
        help="覆盖 brain 目录路径（默认 $ANTIGRAVITY_APP_DATA_DIR/brain 或 ~/.gemini/antigravity/brain）",
    )
    parser.add_argument(
        "--days",
        type=_positive_float,
        default=7.0,
        help="统计最近 N 天内更新的会话（支持正数浮点/整数，默认 7）",
    )
    parser.add_argument(
        "--since",
        default="",
        help="可选精确起始 ISO-8601 时间（优先级高于 --days，如 2026-12-01T00:00:00Z）",
    )
    parser.add_argument(
        "--format",
        choices=("table", "json"),
        default="table",
        help="输出格式：table 或 json（默认 table）",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI 主入口。"""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.since:
        parsed_since = parse_iso_timestamp(args.since)
        if parsed_since is None:
            parser.error("invalid ISO-8601 timestamp for --since")
        since_ts = parsed_since
    else:
        since_ts = time.time() - float(args.days) * 86400.0

    brain_dir = (
        Path(args.brain_dir).expanduser()
        if str(args.brain_dir).strip()
        else resolve_default_brain_dir()
    )

    report = audit_brain_dir(brain_dir, since_ts=since_ts)
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_table_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
