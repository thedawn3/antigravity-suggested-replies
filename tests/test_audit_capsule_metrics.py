#!/usr/bin/env python3
"""
Suggested Replies 胶囊互动指标审计脚本单元测试（Python 3.9+，零外部依赖）。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import audit_capsule_metrics as acm  # noqa: E402


def _write_transcript(
    brain_dir: Path,
    cid: str,
    rows: List[Any],
    *,
    filename: str = "transcript_full.jsonl",
    mtime: Optional[float] = None,
) -> Path:
    """在合成 brain 目录下写入单会话 JSONL 日志，支持注入原始坏行与自定义 mtime。"""
    log_path = brain_dir / cid / ".system_generated" / "logs" / filename
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            if isinstance(row, str):
                fh.write(row + "\n")
            else:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    if mtime is not None:
        os.utime(log_path, (mtime, mtime))
    return log_path


def _user_explicit(text: str) -> Dict[str, Any]:
    return {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "status": "DONE",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }


def _ask_planner(
    questions: Any,
    *,
    extra_tools: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    tcs: List[Dict[str, Any]] = list(extra_tools or [])
    tcs.append(
        {
            "name": "ask_question",
            "args": {"questions": questions},
        }
    )
    return {
        "type": "PLANNER_RESPONSE",
        "source": "MODEL",
        "status": "DONE",
        "content": "",
        "tool_calls": tcs,
    }


def _ask_done(
    answers: List[str],
    *,
    created_at: str = "2026-12-14T10:00:00Z",
    completed_at: str = "2026-12-14T10:00:25Z",
) -> Dict[str, Any]:
    body_lines = [f"A{idx}: {ans}" for idx, ans in enumerate(answers, start=1)]
    content = "\n".join(
        [
            f"Created At: {created_at}",
            f"Completed At: {completed_at}",
            f"Created At: {created_at}",
            f"Completed At: {completed_at}",
        ]
        + body_lines
    )
    return {
        "type": "GENERIC",
        "source": "MODEL",
        "status": "DONE",
        "content": content,
    }


def _run_cli(argv: List[str]) -> str:
    """进程内调用 CLI main() 并捕获 stdout，校验退出码为 0。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = acm.main(argv)
    if rc != 0:
        raise AssertionError(f"CLI 返回非零退出码: {rc}")
    return buf.getvalue()


class TestAuditCapsuleMetricsUnit(unittest.TestCase):
    """覆盖选项匹配、时间戳解析与类别归类等核心纯函数。"""

    def test_01_multi_select_commas_recommended_and_custom(self) -> None:
        """多选选项内含逗号、(Recommended) 前缀及含逗号的自定义补充输入应精确切分。"""
        options = [
            "(Recommended) 修复登录态, 刷新缓存",
            "运行单测, 检查构建",
            "补充变更日志",
        ]
        answer = "修复登录态, 刷新缓存, 运行单测, 检查构建, 仅保留旧配置, 暂不删日志"
        selected, custom = acm.match_answer_to_options(answer, options, is_multi_select=True)
        self.assertEqual(selected, [0, 1])
        self.assertEqual(custom, "仅保留旧配置, 暂不删日志")

    def test_02_single_select_recommended_strip_and_custom_only(self) -> None:
        """单选支持 (Recommended) 前缀剥离匹配，未命中则归为纯自定义输入。"""
        options = ["(Recommended) 方案 A：本地修复", "方案 B：延迟处理"]
        sel1, cus1 = acm.match_answer_to_options("方案 A：本地修复", options, is_multi_select=False)
        self.assertEqual(sel1, [0])
        self.assertEqual(cus1, "")

        sel2, cus2 = acm.match_answer_to_options("自定义执行路径", options, is_multi_select=False)
        self.assertEqual(sel2, [])
        self.assertEqual(cus2, "自定义执行路径")

        sel3, cus3 = acm.match_answer_to_options("User Skipped", options, is_multi_select=False)
        self.assertEqual(sel3, [])
        self.assertEqual(cus3, "")

    def test_03_parse_iso_timestamp_py39_compat(self) -> None:
        """兼容 Z 后缀、纳秒小数、时区偏移与纯日期。"""
        ts_z = acm.parse_iso_timestamp("2026-12-14T10:00:00.123456789Z")
        ts_off = acm.parse_iso_timestamp("2026-12-14T18:00:00.123456+08:00")
        ts_date = acm.parse_iso_timestamp("2026-12-14")
        self.assertIsNotNone(ts_z)
        self.assertIsNotNone(ts_off)
        self.assertIsNotNone(ts_date)
        assert ts_z is not None and ts_off is not None
        self.assertAlmostEqual(ts_z, ts_off, places=5)
        self.assertIsNone(acm.parse_iso_timestamp("not-a-timestamp"))


class TestAuditCapsuleMetricsIntegration(unittest.TestCase):
    """覆盖全场景合成 brain 目录审计、CLI 双格式输出、容错与 PII-Free 断言。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        # 刻意在目录名中埋入敏感占位标记，验证输出绝不泄露路径名
        self.brain_dir = self.root / "SECRET_DIR_TOKEN_555_brain"
        self.brain_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_01_missing_brain_dir_graceful_degradation(self) -> None:
        """brain 目录不存在时优雅降级，退出码为 0，全部计数归零且无崩溃。"""
        missing = self.root / "nonexistent_SECRET_PATH_TOKEN"
        raw_json = _run_cli(["--brain-dir", str(missing), "--format", "json"])
        data = json.loads(raw_json)
        self.assertFalse(data["window"]["brain_dir_exists"])
        self.assertEqual(data["window"]["scanned_conversations"], 0)
        self.assertEqual(data["density"]["ask_total"], 0)
        self.assertEqual(data["health_checks"]["cycle_emission_rate"]["status"], "PASS")
        self.assertEqual(data["health_checks"]["invalid_calls"]["status"], "PASS")
        self.assertNotIn("SECRET_PATH_TOKEN", raw_json)

        raw_table = _run_cli(["--brain-dir", str(missing), "--format", "table"])
        self.assertIn("brain_dir_exists        : False", raw_table)
        self.assertNotIn("SECRET_PATH_TOKEN", raw_table)

    def test_02_comprehensive_scenarios_and_pii_free(self) -> None:
        """综合验证单选/多选/逗号自定义/互斥违规/连环点卡/U=1/INVALID/DENY_ALL/Stop Guard/回退与零 PII。"""
        now_ts = time.time()
        old_ts = now_ts - 20 * 86400

        # 敏感哨兵集合：绝不允许出现在任何输出格式中
        pii_sentinels = [
            "SECRET_PROMPT_TOKEN_XYZ",
            "SECRET_OPTION_TOKEN_ABC",
            "SECRET_CUSTOM_TOKEN_999",
            "SECRET_CID_TOKEN_777",
            "SECRET_DIR_TOKEN_555",
        ]

        # 1. 主对话 A：单选(opt0 Recommended + custom_only)、多选(全选 + 选项含逗号+自定义 + 互斥违规)、
        #    3 种选项分类、并行 update_steps、主会话 Stop Guard、以及损坏 JSONL 行容错
        conv_a_rows: List[Any] = [
            "{broken-json-line-ignored",
            "42",
            _user_explicit("请排查并修复登录模块 SECRET_PROMPT_TOKEN_XYZ"),
            # 单选 1：opt0 且含 (Recommended)，同时并行调用 update_steps
            _ask_planner(
                [
                    {
                        "question": "确认修复方案？SECRET_PROMPT_TOKEN_XYZ",
                        "is_multi_select": False,
                        "options": [
                            "(Recommended) 直接修复并跑单测 SECRET_OPTION_TOKEN_ABC",
                            "仅记录日志",
                        ],
                    }
                ],
                extra_tools=[{"name": "update_steps", "args": {"steps": []}}],
            ),
            {"type": "GENERIC", "source": "MODEL", "status": "DONE", "content": "Created At: 2026-12-14T10:00:00Z\nOK"},
            _ask_done(["直接修复并跑单测 SECRET_OPTION_TOKEN_ABC"]),
            # 多选 1：全选 3 项（覆盖 close_loop / scope_expand / housekeeping）
            _ask_planner(
                [
                    {
                        "question": "勾选后续收尾项？",
                        "is_multi_select": True,
                        "options": [
                            "提交代码并运行单测",
                            "顺便重构认证模块",
                            "清理旧 worktree 并更新文档",
                        ],
                    }
                ]
            ),
            _ask_done(["提交代码并运行单测, 顺便重构认证模块, 清理旧 worktree 并更新文档"]),
            _user_explicit("继续处理第二部分"),
            # 多选 2：选项含逗号 + 自定义输入 + 互斥提示违规（"暂不推送"）
            _ask_planner(
                [
                    {
                        "question": "选择验证与收尾动作？",
                        "is_multi_select": True,
                        "options": [
                            "运行单测, 检查构建",
                            "暂不推送, 保持现状",
                        ],
                    }
                ]
            ),
            _ask_done(["运行单测, 检查构建, 补充说明 SECRET_CUSTOM_TOKEN_999, 保留日志"]),
            # 单选 2：纯自定义输入
            _ask_planner(
                [
                    {
                        "question": "需要部署到哪个环境？",
                        "is_multi_select": False,
                        "options": ["预发环境", "生产环境"],
                    }
                ]
            ),
            _ask_done(["先发灰度 SECRET_CUSTOM_TOKEN_999"]),
            # 主会话正常 Stop Guard 触发（1 次）
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "status": "DONE",
                "content": "【suggested-replies 漏弹兜底】请直接调用 ask_question。",
            },
            # 模拟主对话工具读取源码含 <swarm_worker> 与 Stop Guard 字样，不应误判角色或重复计 Stop Guard
            {
                "type": "GENERIC",
                "source": "MODEL",
                "status": "DONE",
                "content": "read_file: <swarm_worker> 【suggested-replies 漏弹兜底】",
            },
        ]
        _write_transcript(self.brain_dir, "conv-main-a-SECRET_CID_TOKEN_777", conv_a_rows, mtime=now_ts)

        # 2. 主对话 B：U=1 且连续 3 轮纯点卡（同时触发 convs_with_3plus_pure_clicks 与 convs_u1_only_2plus_clicks），
        #    另包含 1 次 SKIPPED、1 次 USER_CANCELED(>2s)、1 次 INVALID(缺 question)、1 次 PENDING_OR_END
        #    且故意仅写 transcript.jsonl 验证回退读取
        conv_b_rows: List[Any] = [
            _user_explicit("一次性完成迁移 SECRET_PROMPT_TOKEN_XYZ"),
            # 纯点卡 1（单选 opt0 无 Recommended）
            _ask_planner(
                [
                    {
                        "question": "第 1 步确认？",
                        "is_multi_select": False,
                        "options": ["立即执行构建", "跳过"],
                    }
                ]
            ),
            _ask_done(["立即执行构建"]),
            # 纯点卡 2（单选 opt1）
            _ask_planner(
                [
                    {
                        "question": "第 2 步确认？",
                        "is_multi_select": False,
                        "options": ["选项零", "选项一"],
                    }
                ]
            ),
            _ask_done(["选项一"]),
            # 纯点卡 3（多选部分勾选 1/2）
            _ask_planner(
                [
                    {
                        "question": "第 3 步收尾？",
                        "is_multi_select": True,
                        "options": ["运行回归测试", "刷新索引缓存"],
                    }
                ]
            ),
            _ask_done(["运行回归测试"]),
            # SKIPPED
            _ask_planner(
                [
                    {
                        "question": "需要额外检查吗？",
                        "is_multi_select": False,
                        "options": ["需要", "不需要"],
                    }
                ]
            ),
            _ask_done(["User Skipped"]),
            # USER_CANCELED（耗时 15s > 2.0s）
            _ask_planner(
                [
                    {
                        "question": "是否推送？",
                        "is_multi_select": False,
                        "options": ["推送", "本地保留"],
                    }
                ]
            ),
            {
                "type": "GENERIC",
                "source": "MODEL",
                "status": "ERROR",
                "content": (
                    "Created At: 2026-12-14T11:00:00Z\n"
                    "Completed At: 2026-12-14T11:00:15Z\n"
                    "Encountered error in step execution: user cancelled ask_question"
                ),
            },
            # INVALID（缺失 question 字段 + status == INVALID）
            _ask_planner([{"options": ["A", "B"]}]),
            {
                "type": "GENERIC",
                "source": "MODEL",
                "status": "INVALID",
                "content": (
                    "Created At: 2026-12-14T11:01:00Z\n"
                    "Completed At: 2026-12-14T11:01:00Z\n"
                    "Error invalid tool call: invalid arguments"
                ),
            },
            # PENDING_OR_END（末尾无结果步）
            _ask_planner(
                [
                    {
                        "question": "等待用户最终确认？",
                        "is_multi_select": False,
                        "options": ["确认", "放弃"],
                    }
                ]
            ),
        ]
        _write_transcript(
            self.brain_dir,
            "conv-main-b",
            conv_b_rows,
            filename="transcript.jsonl",
            mtime=now_ts,
        )

        # 3. 自动化会话：<=2s DENY_ALL + 1 次 Stop Guard 非主会话误报
        conv_auto_rows = [
            _user_explicit("定时执行只读审计与提案流水线"),
            _ask_planner(
                [
                    {
                        "question": "自动触发的无效提问",
                        "is_multi_select": False,
                        "options": ["继续"],
                    }
                ]
            ),
            {
                "type": "GENERIC",
                "source": "MODEL",
                "status": "ERROR",
                "content": (
                    "Created At: 2026-12-14T09:13:33+08:00\n"
                    "Completed At: 2026-12-14T09:13:34+08:00\n"
                    "Encountered error in step execution: user cancelled ask_question"
                ),
            },
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "status": "DONE",
                "content": "【suggested-replies 漏弹兜底】误报于自动化会话。",
            },
        ]
        _write_transcript(self.brain_dir, "conv-auto-deny-all", conv_auto_rows, mtime=now_ts)

        # 4. 子代理会话（无 USER_EXPLICIT）+ 1 次 Stop Guard 误报
        conv_subagent_rows = [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE", "content": "<SUBAGENT_TASK>check</SUBAGENT_TASK>"},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "done"},
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "status": "DONE",
                "content": "【suggested-replies 漏弹兜底】误报于子代理。",
            },
        ]
        _write_transcript(self.brain_dir, "conv-subagent", conv_subagent_rows, mtime=now_ts)

        # 5. swarm_worker 会话 + 1 次 Stop Guard 误报
        conv_swarm_rows = [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE", "content": "<swarm_worker>you are worker</swarm_worker>"},
            {
                "type": "SYSTEM_MESSAGE",
                "source": "SYSTEM",
                "status": "DONE",
                "content": "【suggested-replies 漏弹兜底】误报于 swarm。",
            },
        ]
        _write_transcript(self.brain_dir, "conv-swarm", conv_swarm_rows, mtime=now_ts)

        # 6. suppress-followup-card 派发子对话（不计入主对话）
        conv_suppressed_rows = [
            _user_explicit("执行子任务 [suppress-followup-card]"),
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "completed"},
        ]
        _write_transcript(self.brain_dir, "conv-suppressed", conv_suppressed_rows, mtime=now_ts)

        # 7. 超出时间窗的陈旧对话（mtime 为 20 天前，应被 --days 7 过滤）
        _write_transcript(
            self.brain_dir,
            "conv-stale-old",
            [_user_explicit("历史旧对话")],
            mtime=old_ts,
        )

        # 执行 JSON 格式 CLI 审计
        raw_json = _run_cli(["--brain-dir", str(self.brain_dir), "--days", "7", "--format", "json"])
        report = json.loads(raw_json)

        # 校验 window
        self.assertTrue(report["window"]["brain_dir_exists"])
        self.assertEqual(report["window"]["scanned_conversations"], 6)
        self.assertEqual(report["window"]["main_conversations"], 2)
        self.assertEqual(report["window"]["conversations_with_ask"], 2)
        self.assertEqual(report["window"]["automation_conversations"], 1)

        # 校验 density（主对话 A: 2 explicit + 4 asks(全答); 主对话 B: 1 explicit + 7 asks(3答)）
        # user_explicit_turns = 3, ask_total = 11, main_answered_asks = 7, interaction_cycles = 3 + 7 = 10
        self.assertEqual(report["density"]["user_explicit_turns"], 3)
        self.assertEqual(report["density"]["ask_total"], 11)
        self.assertAlmostEqual(report["density"]["ask_per_user_turn"], round(11 / 3, 4), places=4)
        self.assertEqual(report["density"]["interaction_cycles"], 10)
        self.assertAlmostEqual(report["density"]["cycle_emission_rate"], 1.1, places=4)

        # 校验 outcomes（全量：7 ANSWERED, 1 USER_CANCELED, 1 SKIPPED, 1 DENY_ALL, 1 INVALID, 1 PENDING_OR_END）
        self.assertEqual(
            report["outcomes"],
            {
                "ANSWERED": 7,
                "USER_CANCELED": 1,
                "SKIPPED": 1,
                "DENY_ALL": 1,
                "INVALID": 1,
                "PENDING_OR_END": 1,
            },
        )

        # 校验 single_select（总计 4 题：A opt0+Rec, A custom_only, B opt0无Rec, B opt1）
        self.assertEqual(report["single_select"]["total"], 4)
        self.assertEqual(report["single_select"]["opt0_count"], 2)
        self.assertAlmostEqual(report["single_select"]["opt0_rate"], 0.5, places=4)
        self.assertEqual(report["single_select"]["opt0_recommended_count"], 1)
        self.assertEqual(report["single_select"]["custom_only_count"], 1)

        # 校验 multi_select（总计 3 题：A全选3/3, A逗号+自定义1/2+互斥违规, B部分1/2）
        self.assertEqual(report["multi_select"]["total"], 3)
        self.assertEqual(report["multi_select"]["all_selected_count"], 1)
        self.assertAlmostEqual(report["multi_select"]["all_selected_rate"], round(1 / 3, 4), places=4)
        self.assertEqual(report["multi_select"]["options_offered"], 7)
        self.assertEqual(report["multi_select"]["options_selected"], 5)
        self.assertAlmostEqual(report["multi_select"]["avg_option_checked_rate"], round(5 / 7, 4), places=4)
        self.assertEqual(report["multi_select"]["with_custom_count"], 1)
        self.assertEqual(report["multi_select"]["exclusive_hint_violations"], 1)

        # 校验 option_categories_multi
        # close_loop: "提交代码并运行单测"(sel), "运行单测, 检查构建"(sel), "运行回归测试"(sel) -> 3/3
        # scope_expand: "顺便重构认证模块"(sel) -> 1/1
        # housekeeping: "清理旧 worktree 并更新文档"(sel), "刷新索引缓存"(not sel) -> 1/2
        cats = report["option_categories_multi"]
        self.assertEqual(cats["close_loop"], {"selected": 3, "offered": 3, "rate": 1.0})
        self.assertEqual(cats["scope_expand"], {"selected": 1, "offered": 1, "rate": 1.0})
        self.assertEqual(cats["housekeeping"], {"selected": 1, "offered": 2, "rate": 0.5})

        # 校验 click_chains
        self.assertEqual(report["click_chains"]["convs_with_3plus_pure_clicks"], 1)
        self.assertEqual(report["click_chains"]["convs_u1_only_2plus_clicks"], 1)

        # 校验 stop_guard（4 次总触发：主对话 1 次 + 自动化/子代理/swarm 误报 3 次）
        self.assertEqual(report["stop_guard"]["total_firings"], 4)
        self.assertEqual(report["stop_guard"]["false_positives_non_main"], 3)
        self.assertAlmostEqual(report["stop_guard"]["false_positive_rate"], 0.75, places=4)

        # 校验 health_checks
        hc = report["health_checks"]
        self.assertEqual(hc["cycle_emission_rate"]["status"], "WARN")
        self.assertEqual(hc["multi_all_selected_rate"]["status"], "PASS")
        self.assertEqual(hc["stop_guard_fp_rate"]["status"], "WARN")
        self.assertEqual(hc["invalid_calls"]["status"], "WARN")
        self.assertEqual(hc["exclusive_hint_violations"]["status"], "WARN")

        # 校验 table 格式输出完整且数值一致
        raw_table = _run_cli(["--brain-dir", str(self.brain_dir), "--days", "7", "--format", "table"])
        self.assertIn("Suggested Replies Capsule Metrics Audit", raw_table)
        self.assertIn("scanned_conversations   : 6", raw_table)
        self.assertIn("DENY_ALL                : 1", raw_table)
        self.assertIn("INVALID                 : 1", raw_table)
        self.assertIn("[WARN] stop_guard_fp_rate", raw_table)
        self.assertIn("[PASS] multi_all_selected_rate", raw_table)

        # 显式 PII-Free 断言：任何敏感占位字符串绝不出现在 json 或 table 输出中
        for token in pii_sentinels:
            self.assertNotIn(token, raw_json, f"JSON 输出泄露敏感内容: {token}")
            self.assertNotIn(token, raw_table, f"Table 输出泄露敏感内容: {token}")

    def test_03_since_overrides_days_and_healthy_pass(self) -> None:
        """--since 优先级高于 --days，且健康会话所有基线均为 PASS。"""
        base_ts = acm.parse_iso_timestamp("2026-12-10T00:00:00Z")
        assert base_ts is not None
        before_ts = base_ts - 3600
        after_ts = base_ts + 3600

        # 窗口外旧会话含 INVALID（应被 --since 排除）
        _write_transcript(
            self.brain_dir,
            "conv-before-since",
            [
                _user_explicit("旧会话"),
                _ask_planner([{"options": ["A"]}]),
                {"type": "GENERIC", "source": "MODEL", "status": "INVALID", "content": "Error invalid tool call"},
            ],
            mtime=before_ts,
        )

        # 窗口内健康主对话：3 次 USER_EXPLICIT，仅 1 次合规多选（部分勾选 1/3，无互斥词）
        _write_transcript(
            self.brain_dir,
            "conv-healthy",
            [
                _user_explicit("第 1 轮查询"),
                _user_explicit("第 2 轮修改"),
                _user_explicit("第 3 轮收尾"),
                _ask_planner(
                    [
                        {
                            "question": "主目标已完成，勾选需要执行的收尾步骤？",
                            "is_multi_select": True,
                            "options": ["运行单测", "提交代码", "推送远端"],
                        }
                    ]
                ),
                _ask_done(["运行单测"]),
            ],
            mtime=after_ts,
        )

        # --days 0.0001 会排除所有文件，但 --since 优先级更高，应精准纳入 conv-healthy
        raw_json = _run_cli(
            [
                "--brain-dir",
                str(self.brain_dir),
                "--days",
                "0.0001",
                "--since",
                "2026-12-10T00:00:00Z",
                "--format",
                "json",
            ]
        )
        report = json.loads(raw_json)
        self.assertEqual(report["window"]["since"], "2026-12-10T00:00:00Z")
        self.assertEqual(report["window"]["scanned_conversations"], 1)
        self.assertEqual(report["window"]["main_conversations"], 1)
        self.assertEqual(report["density"]["interaction_cycles"], 4)
        self.assertAlmostEqual(report["density"]["cycle_emission_rate"], 0.25, places=4)
        self.assertEqual(report["multi_select"]["all_selected_rate"], 0.0)
        for name, chk in report["health_checks"].items():
            self.assertEqual(chk["status"], "PASS", f"预期健康检查 {name} 为 PASS")

    def test_04_click_chain_break_by_custom_or_user_input(self) -> None:
        """自由输入或手打自定义输入会打断连续纯点卡计数，U>=2 不计入 U=1 变异。"""
        now_ts = time.time()
        # 对话 1：2 次纯点卡 + 1 次带自定义补充 + 2 次纯点卡，最大连续纯点卡为 2（<3），U=1 但 Q=5 -> 计入 U=1 变异但不计 3+ 纯点卡
        _write_transcript(
            self.brain_dir,
            "conv-custom-breaks-streak",
            [
                _user_explicit("启动流程"),
                _ask_planner([{"question": "Q1", "is_multi_select": False, "options": ["A", "B"]}]),
                _ask_done(["A"]),
                _ask_planner([{"question": "Q2", "is_multi_select": False, "options": ["A", "B"]}]),
                _ask_done(["A"]),
                _ask_planner([{"question": "Q3", "is_multi_select": False, "options": ["A", "B"]}]),
                _ask_done(["手打自定义指令打断纯点卡"]),
                _ask_planner([{"question": "Q4", "is_multi_select": False, "options": ["A", "B"]}]),
                _ask_done(["A"]),
                _ask_planner([{"question": "Q5", "is_multi_select": False, "options": ["A", "B"]}]),
                _ask_done(["A"]),
            ],
            mtime=now_ts,
        )
        # 对话 2：U=2, Q=2，中间有 USER_EXPLICIT -> 既不计 3+ 纯点卡也不计 U=1 变异
        _write_transcript(
            self.brain_dir,
            "conv-u2-q2",
            [
                _user_explicit("第一轮"),
                _ask_planner([{"question": "Q1", "is_multi_select": False, "options": ["A", "B"]}]),
                _ask_done(["A"]),
                _user_explicit("第二轮"),
                _ask_planner([{"question": "Q2", "is_multi_select": False, "options": ["A", "B"]}]),
                _ask_done(["B"]),
            ],
            mtime=now_ts,
        )

        report = acm.audit_brain_dir(self.brain_dir, since_ts=now_ts - 3600)
        self.assertEqual(report["click_chains"]["convs_with_3plus_pure_clicks"], 0)
        self.assertEqual(report["click_chains"]["convs_u1_only_2plus_clicks"], 1)

    def test_05_cli_invalid_args_and_env_default_brain_dir(self) -> None:
        """非法 --days / --since 返回非零退出码；未传 --brain-dir 时读取 ANTIGRAVITY_APP_DATA_DIR/brain。"""
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            with self.assertRaises(SystemExit) as ctx_days:
                acm.main(["--days", "0"])
        self.assertNotEqual(ctx_days.exception.code, 0)

        with contextlib.redirect_stderr(stderr_buf):
            with self.assertRaises(SystemExit) as ctx_since:
                acm.main(["--since", "invalid-iso-date"])
        self.assertNotEqual(ctx_since.exception.code, 0)

        app_dir = self.root / "custom_app_data"
        env_brain = app_dir / "brain"
        _write_transcript(env_brain, "conv-env", [_user_explicit("测试默认目录")], mtime=time.time())
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(app_dir)}, clear=False):
            raw_json = _run_cli(["--format", "json"])
        report = json.loads(raw_json)
        self.assertTrue(report["window"]["brain_dir_exists"])
        self.assertEqual(report["window"]["main_conversations"], 1)
        self.assertNotIn("custom_app_data", raw_json)

    def test_06_non_explicit_first_user_input_and_subprocess_cli(self) -> None:
        """首条 USER_INPUT 非 USER_EXPLICIT 归为非主会话，且子进程调用脚本正常输出无 PII。"""
        now_ts = time.time()
        _write_transcript(
            self.brain_dir,
            "conv-system-source-SECRET_CID_TOKEN_777",
            [
                {
                    "type": "USER_INPUT",
                    "source": "SYSTEM",
                    "status": "DONE",
                    "content": "系统派发任务 SECRET_PROMPT_TOKEN_XYZ",
                },
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "status": "DONE",
                    "content": "【suggested-replies 漏弹兜底】误报。",
                },
            ],
            mtime=now_ts,
        )

        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPTS_DIR / "audit_capsule_metrics.py"),
                "--brain-dir",
                str(self.brain_dir),
                "--days",
                "1.5",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["window"]["scanned_conversations"], 1)
        self.assertEqual(data["window"]["main_conversations"], 0)
        self.assertEqual(data["stop_guard"]["total_firings"], 1)
        self.assertEqual(data["stop_guard"]["false_positives_non_main"], 1)
        self.assertAlmostEqual(data["stop_guard"]["false_positive_rate"], 1.0, places=4)
        self.assertNotIn("SECRET_CID_TOKEN_777", proc.stdout)
        self.assertNotIn("SECRET_PROMPT_TOKEN_XYZ", proc.stdout)
        self.assertNotIn("SECRET_DIR_TOKEN_555", proc.stdout)

    def test_07_stop_guard_v32_and_legacy_marker_compat(self) -> None:
        """Stop Guard 触发统计同时兼容 v3.1、v3.2 与 v3.2.0 文案，且忽略 GENERIC 源码回显。"""
        now_ts = time.time()
        # 主会话触发 1 次 v3.2 与 1 次历史 v3.1，并含 1 条 GENERIC 源码读取（不应误计）
        _write_transcript(
            self.brain_dir,
            "conv-main-sg-v32",
            [
                _user_explicit("检查代码改动"),
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "status": "DONE",
                    "content": "【suggested-replies v3.2 漏弹兜底】请直接调用 ask_question。",
                },
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "status": "DONE",
                    "content": "【suggested-replies 漏弹兜底】旧版文案兼容验证。",
                },
                {
                    "type": "GENERIC",
                    "source": "MODEL",
                    "status": "DONE",
                    "content": "read_file: 【suggested-replies v3.2 漏弹兜底】",
                },
            ],
            mtime=now_ts,
        )
        # 子代理误报 1 次 v3.2 与 1 次 v3.2.0
        _write_transcript(
            self.brain_dir,
            "conv-subagent-sg-v32",
            [
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "status": "DONE",
                    "content": "<SUBAGENT_TASK>readonly check</SUBAGENT_TASK>",
                },
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "status": "DONE",
                    "content": "【suggested-replies v3.2 漏弹兜底】子代理误报。",
                },
                {
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "status": "DONE",
                    "content": "【suggested-replies v3.2.0 漏弹兜底】子代理误报二。",
                },
            ],
            mtime=now_ts,
        )

        report = acm.audit_brain_dir(self.brain_dir, since_ts=now_ts - 3600)
        self.assertEqual(report["stop_guard"]["total_firings"], 4)
        self.assertEqual(report["stop_guard"]["false_positives_non_main"], 2)
        self.assertAlmostEqual(report["stop_guard"]["false_positive_rate"], 0.5, places=4)
        self.assertEqual(report["health_checks"]["stop_guard_fp_rate"]["status"], "WARN")


if __name__ == "__main__":
    unittest.main()
