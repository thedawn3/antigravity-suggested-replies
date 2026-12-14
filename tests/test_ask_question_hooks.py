#!/usr/bin/env python3
"""
suggested-replies 问答历史留痕与漏弹自愈 Hook 单元测试套件（零外部依赖，Python 3.9+）。
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOKS_DIR = REPO_ROOT / "hooks"
SCRIPTS_DIR = REPO_ROOT / "scripts"
for _p in (str(HOOKS_DIR), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import ask_question_guard as aqg  # noqa: E402
import ask_question_history as aqh  # noqa: E402


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


class TestAskQuestionHistoryHook(unittest.TestCase):
    """覆盖 ask_question_history.py 的结构化轨迹主通道、transcript 降级通道与安全边界。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.state_dir = self.tmp / "state"
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                aqh.STATE_DIR_ENV: str(self.state_dir),
                aqh.DISABLE_ENV: "",
                "ANTIGRAVITY_CSRF_TOKEN": "",
                "ANTIGRAVITY_LS_ADDRESS": "",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmpdir.cleanup()

    def test_01_single_select_trajectory_with_recommended(self) -> None:
        """单题单选（含 Recommended）：输出完整勾选态 user_markdown 且 systemMessage 为空串。"""
        cid = "conv-single-01"
        questions_arg = [
            {
                "question": "希望采用哪种修复方案？",
                "is_multi_select": False,
                "options": [
                    "(Recommended) 方案 A：Hook 自动留痕",
                    "方案 B：仅改规则层",
                ],
            }
        ]
        self.assertEqual(
            aqh.process_payload(
                {
                    "hookEventName": "PostToolUse",
                    "conversationId": cid,
                    "stepIdx": 10,
                    "toolCall": {
                        "id": "tc-1",
                        "name": "ask_question",
                        "args": {"questions": json.dumps(questions_arg, ensure_ascii=False)},
                    },
                }
            ),
            {},
        )

        fake_traj = {
            "source": "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT",
            "steps": [{}] * 10
            + [
                {
                    "type": "CORTEX_STEP_TYPE_ASK_QUESTION",
                    "status": "CORTEX_STEP_STATUS_DONE",
                    "askQuestion": {
                        "questions": [
                            {
                                "question": "希望采用哪种修复方案？",
                                "options": [
                                    {"id": "1", "text": "(Recommended) 方案 A：Hook 自动留痕"},
                                    {"id": "2", "text": "方案 B：仅改规则层"},
                                ],
                                "selectedOptionIds": ["1"],
                            }
                        ]
                    },
                }
            ],
        }

        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=fake_traj):
            out = aqh.process_payload(
                {
                    "hookEventName": "PostInvocation",
                    "conversationId": cid,
                    "transcriptPath": str(self.tmp / "transcript.jsonl"),
                }
            )

        self.assertIn("injectSteps", out)
        sm = out["injectSteps"][0]["systemMessage"]
        self.assertEqual(sm["systemMessage"], "")
        md = sm["metadata"]["user_markdown"]
        self.assertIn("> **已确认：希望采用哪种修复方案？**", md)
        self.assertIn("> - [x] **(Recommended) 方案 A：Hook 自动留痕**", md)
        self.assertIn("> - [ ] 方案 B：仅改规则层", md)

    def test_02_multi_select_with_commas_and_write_in_both_channels(self) -> None:
        """单题多选 + 选项自身含 ', ' 逗号 + 自定义补充：轨迹主通道与 transcript 降级通道双验证。"""
        opts = [
            "Fix A, B, and C",
            "Run unit tests, verify CI",
            "Skip docs",
        ]
        # A. 轨迹主通道
        cid_traj = "conv-multi-traj"
        aqh.process_payload(
            {
                "hookEventName": "PostToolUse",
                "conversationId": cid_traj,
                "stepIdx": 5,
                "toolCall": {
                    "id": "tc-2",
                    "name": "ask_question",
                    "args": {
                        "questions": [{"question": "Pick tasks", "is_multi_select": True, "options": opts}]
                    },
                },
            }
        )
        fake_traj = {
            "source": "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT",
            "steps": [{}] * 5
            + [
                {
                    "type": "CORTEX_STEP_TYPE_ASK_QUESTION",
                    "status": "CORTEX_STEP_STATUS_DONE",
                    "askQuestion": {
                        "questions": [
                            {
                                "question": "Pick tasks",
                                "isMultiSelect": True,
                                "options": [{"id": str(i + 1), "text": t} for i, t in enumerate(opts)],
                                "selectedOptionIds": ["1", "2"],
                                "writeInResponse": "also check logs, keep clean",
                            }
                        ]
                    },
                }
            ],
        }
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=fake_traj):
            out = aqh.process_payload(
                {
                    "hookEventName": "PostInvocation",
                    "conversationId": cid_traj,
                    "transcriptPath": str(self.tmp / "none.jsonl"),
                }
            )
        md = out["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
        self.assertIn("> - [x] **Fix A, B, and C**", md)
        self.assertIn("> - [x] **Run unit tests, verify CI**", md)
        self.assertIn("> - [ ] Skip docs", md)
        self.assertIn("> - [x] **自定义补充**：also check logs, keep clean", md)

        # B. Transcript 降级通道（倒序勾选 + 选项内逗号 + 自定义内逗号）
        cid_tr = "conv-multi-tr"
        tr_path = _write_jsonl(
            self.tmp / "conv_tr" / "transcript_full.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "start"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {
                            "id": "tc-m",
                            "name": "ask_question",
                            "args": {
                                "questions": json.dumps(
                                    [{"question": "Pick tasks", "is_multi_select": True, "options": opts}]
                                )
                            },
                        }
                    ],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": (
                        "Created At: 2026-12-14T01:00:00+08:00\n"
                        "Completed At: 2026-12-14T01:00:15+08:00\n"
                        "A1: Run unit tests, verify CI, Fix A, B, and C, also check logs, keep clean"
                    ),
                },
            ],
        )
        aqh.process_payload(
            {
                "hookEventName": "PostToolUse",
                "conversationId": cid_tr,
                "stepIdx": 2,
                "toolCall": {
                    "id": "tc-m",
                    "name": "ask_question",
                    "args": {"questions": [{"question": "Pick tasks", "is_multi_select": True, "options": opts}]},
                },
            }
        )
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=None):
            out2 = aqh.process_payload(
                {
                    "hookEventName": "PostInvocation",
                    "conversationId": cid_tr,
                    "transcriptPath": str(tr_path.parent / "transcript.jsonl"),
                }
            )
        md2 = out2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
        self.assertIn("> - [x] **Fix A, B, and C**", md2)
        self.assertIn("> - [x] **Run unit tests, verify CI**", md2)
        self.assertIn("> - [ ] Skip docs", md2)
        self.assertIn("> - [x] **自定义补充**：also check logs, keep clean", md2)

    def test_03_multi_question_partial_skip(self) -> None:
        """多题卡片（Q1 已选、Q2 跳过）：保留 Q1 勾选态与 Q2 跳过标注。"""
        cid = "conv-multi-q"
        qs = [
            {"question": "问题一", "is_multi_select": False, "options": ["选项 A", "选项 B"]},
            {"question": "问题二", "is_multi_select": False, "options": ["粒度一", "粒度二"]},
        ]
        tr_path = _write_jsonl(
            self.tmp / "mq" / "transcript.jsonl",
            [
                {
                    "step_index": 3,
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "Created At: x\nCompleted At: y\nA1: 选项 B\nA2: User Skipped",
                }
            ],
        )
        aqh.process_payload(
            {
                "hookEventName": "PostToolUse",
                "conversationId": cid,
                "stepIdx": 3,
                "toolCall": {"id": "tc-3", "name": "ask_question", "args": {"questions": qs}},
            }
        )
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=None):
            out = aqh.process_payload(
                {
                    "hookEventName": "PostInvocation",
                    "conversationId": cid,
                    "transcriptPath": str(tr_path),
                }
            )
        md = out["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"]
        self.assertIn("> **已确认（2 项选择）**", md)
        self.assertIn("> **1. 问题一**", md)
        self.assertIn("> - [x] **选项 B**", md)
        self.assertIn("> **2. 问题二**", md)
        self.assertIn("> - *（本题已跳过）*", md)

    def test_04_all_skipped_or_real_user_cancel_silent(self) -> None:
        """全题 User Skipped、真实用户取消、CANCELED 均静默返回 {}。"""
        # 1. 全题跳过
        cid_skip = "conv-skip"
        tr_skip = _write_jsonl(
            self.tmp / "skip" / "transcript.jsonl",
            [
                {
                    "step_index": 4,
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "Created At: x\nCompleted At: y\nA1: User Skipped",
                }
            ],
        )
        aqh.process_payload(
            {
                "hookEventName": "PostToolUse",
                "conversationId": cid_skip,
                "stepIdx": 4,
                "toolCall": {
                    "id": "tc-s",
                    "name": "ask_question",
                    "args": {"questions": [{"question": "Q", "options": ["A", "B"]}]},
                },
            }
        )
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=None):
            self.assertEqual(
                aqh.process_payload(
                    {
                        "hookEventName": "PostInvocation",
                        "conversationId": cid_skip,
                        "transcriptPath": str(tr_skip),
                    }
                ),
                {},
            )

        # 2. 真实用户取消（非 DENY_ALL，耗时 5 秒）
        cid_cancel = "conv-real-cancel"
        aqh.process_payload(
            {
                "hookEventName": "PostToolUse",
                "conversationId": cid_cancel,
                "stepIdx": 2,
                "error": "user cancelled ask_question",
                "toolCall": {
                    "id": "tc-c",
                    "name": "ask_question",
                    "args": {"questions": [{"question": "Q", "options": ["A", "B"]}]},
                },
            }
        )
        traj_real_cancel = {
            "source": "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT",
            "steps": [
                {},
                {},
                {
                    "type": "CORTEX_STEP_TYPE_ASK_QUESTION",
                    "status": "CORTEX_STEP_STATUS_ERROR",
                    "metadata": {
                        "startedAt": "2026-12-13T16:27:00.000000Z",
                        "completedAt": "2026-12-13T16:27:05.000000Z",
                    },
                    "error": {"shortError": "user cancelled ask_question"},
                    "askQuestion": {"questions": [{"question": "Q", "options": [{"id": "1", "text": "A"}]}]},
                },
            ],
        }
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=traj_real_cancel):
            self.assertEqual(
                aqh.process_payload(
                    {
                        "hookEventName": "PostInvocation",
                        "conversationId": cid_cancel,
                        "transcriptPath": "",
                    }
                ),
                {},
            )

        # 3. CANCELED 状态
        cid_canceled = "conv-canceled"
        aqh.process_payload(
            {
                "hookEventName": "PostToolUse",
                "conversationId": cid_canceled,
                "stepIdx": 1,
                "toolCall": {
                    "id": "tc-cc",
                    "name": "ask_question",
                    "args": {"questions": [{"question": "Q", "options": ["A"]}]},
                },
            }
        )
        traj_canceled = {
            "source": "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT",
            "steps": [
                {},
                {
                    "type": "CORTEX_STEP_TYPE_ASK_QUESTION",
                    "status": "CORTEX_STEP_STATUS_CANCELED",
                    "askQuestion": {"questions": [{"question": "Q", "options": [{"id": "1", "text": "A"}]}]},
                },
            ],
        }
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=traj_canceled):
            self.assertEqual(
                aqh.process_payload(
                    {
                        "hookEventName": "PostInvocation",
                        "conversationId": cid_canceled,
                        "transcriptPath": "",
                    }
                ),
                {},
            )

    def test_05_deny_all_agent_api_auto_downgrade(self) -> None:
        """定时任务/AGENT_API 76ms 伪取消：触发编号降级 user_markdown + 防误报 systemMessage。"""
        cid = "conv-deny-all"
        aqh.process_payload(
            {
                "hookEventName": "PostToolUse",
                "conversationId": cid,
                "stepIdx": 2,
                "error": "user cancelled ask_question",
                "toolCall": {
                    "id": "tc-d",
                    "name": "ask_question",
                    "args": {
                        "questions": [
                            {"question": "需要推进哪几项？", "is_multi_select": True, "options": ["修复 PR #3", "同步远端"]}
                        ]
                    },
                },
            }
        )
        traj_deny_all = {
            "source": "CORTEX_TRAJECTORY_SOURCE_AGENT_API",
            "executorMetadatas": [
                {
                    "cascadeConfig": {
                        "plannerConfig": {
                            "toolConfig": {
                                "autoInteractionBehavior": "AUTO_INTERACTION_BEHAVIOR_DENY_ALL",
                            }
                        }
                    }
                }
            ],
            "steps": [
                {},
                {},
                {
                    "type": "CORTEX_STEP_TYPE_ASK_QUESTION",
                    "status": "CORTEX_STEP_STATUS_ERROR",
                    "metadata": {
                        "startedAt": "2026-12-13T16:27:04.892915Z",
                        "completedAt": "2026-12-13T16:27:04.969326Z",
                    },
                    "error": {"shortError": "user cancelled ask_question"},
                    "askQuestion": {
                        "questions": [
                            {
                                "question": "需要推进哪几项？",
                                "isMultiSelect": True,
                                "options": [
                                    {"id": "1", "text": "修复 PR #3"},
                                    {"id": "2", "text": "同步远端"},
                                ],
                            }
                        ]
                    },
                },
            ],
        }
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=traj_deny_all):
            out = aqh.process_payload(
                {
                    "hookEventName": "PostInvocation",
                    "conversationId": cid,
                    "transcriptPath": "",
                }
            )
        sm = out["injectSteps"][0]["systemMessage"]
        self.assertIn("AUTO_INTERACTION_BEHAVIOR_DENY_ALL", sm["systemMessage"])
        md = sm["metadata"]["user_markdown"]
        self.assertIn("> **待你选择：需要推进哪几项？**", md)
        self.assertIn("> 1. 修复 PR #3", md)
        self.assertIn("> 2. 同步远端", md)

    def test_06_parallel_tools_preinvocation_relay_and_idempotency(self) -> None:
        """并行工具 [update_steps, ask_question]：PostInvocation 未刷盘 -> PreInvocation 接力，且幂等不重复。"""
        cid = "conv-parallel"
        qs = [{"question": "下一步？", "is_multi_select": False, "options": ["跑测试", "直接提交"]}]
        tr_path = self.tmp / "par" / "transcript.jsonl"
        # 初始只刷入了 update_steps 的 GENERIC（step 97），step 98 尚未刷盘
        _write_jsonl(
            tr_path,
            [
                {"step_index": 95, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "继续"},
                {
                    "step_index": 96,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"id": "c1", "name": "update_steps"},
                        {"id": "c2", "name": "ask_question", "args": {"questions": json.dumps(qs, ensure_ascii=False)}},
                    ],
                },
                {"step_index": 97, "type": "GENERIC", "status": "DONE", "content": "OK"},
            ],
        )
        aqh.process_payload(
            {
                "hookEventName": "PostToolUse",
                "conversationId": cid,
                "stepIdx": 98,
                "toolCall": {"id": "c2", "name": "ask_question", "args": {"questions": qs}},
            }
        )
        # 1) PostInvocation 时 step 98 未刷盘 -> 返回 {} 且保留 pending
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=None):
            out1 = aqh.process_payload(
                {"hookEventName": "PostInvocation", "conversationId": cid, "transcriptPath": str(tr_path)}
            )
        self.assertEqual(out1, {})

        # 2) step 98 刷盘后，PreInvocation 接力成功注入
        with tr_path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "step_index": 98,
                        "type": "GENERIC",
                        "status": "DONE",
                        "content": "Created At: x\nCompleted At: y\nA1: 跑测试",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=None):
            out2 = aqh.process_payload(
                {"hookEventName": "PreInvocation", "conversationId": cid, "transcriptPath": str(tr_path)}
            )
        self.assertIn("injectSteps", out2)
        self.assertIn("> - [x] **跑测试**", out2["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

        # 3) 再次调用 PreInvocation / PostInvocation 幂等不再重复注入
        with mock.patch.object(aqh, "fetch_cascade_trajectory", return_value=None):
            self.assertEqual(
                aqh.process_payload(
                    {"hookEventName": "PreInvocation", "conversationId": cid, "transcriptPath": str(tr_path)}
                ),
                {},
            )
            self.assertEqual(
                aqh.process_payload(
                    {"hookEventName": "PostInvocation", "conversationId": cid, "transcriptPath": str(tr_path)}
                ),
                {},
            )

    def test_07_safety_invalid_cid_disable_env_and_bad_stdin(self) -> None:
        """非法 conversationId、禁用开关、空/畸形 stdin 均静默返回 {} 且退出码 0。"""
        # 路径穿越 ID 被拒绝
        self.assertFalse(aqh.is_safe_conversation_id("../etc/passwd"))
        self.assertFalse(aqh.is_safe_conversation_id("a/b"))
        self.assertEqual(
            aqh.process_payload({"hookEventName": "PostToolUse", "conversationId": "../escape"}),
            {},
        )

        # 环境变量禁用开关
        with mock.patch.dict(os.environ, {aqh.DISABLE_ENV: "1"}):
            self.assertEqual(
                aqh.process_payload({"hookEventName": "PostToolUse", "conversationId": "valid-1"}),
                {},
            )

        # 空 stdin 与损坏 JSON
        for bad_in in ("", "   ", "{bad json", "[]"):
            buf = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(bad_in)), mock.patch.object(sys, "stdout", buf):
                rc = aqh.main()
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), "{}")


class TestAskQuestionGuardStopHook(unittest.TestCase):
    """覆盖 ask_question_guard.py（v3.2.0 Stop Hook）的纯 Tier 1 自愈、头尾扫描与全部静音白名单。"""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                aqg.DISABLE_ENV: "",
                "ANTIGRAVITY_CSRF_TOKEN": "",
                "ANTIGRAVITY_LS_ADDRESS": "",
            },
            clear=False,
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self._tmpdir.cleanup()

    def _base_payload(self, transcript_path: Path, final_output: str, **extra: Any) -> Dict[str, Any]:
        p: Dict[str, Any] = {
            "hookEventName": "Stop",
            "conversationId": "conv-stop-1",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
            "transcriptPath": str(transcript_path),
            "finalModelOutput": final_output,
            "lastUserInput": "帮我处理一下",
        }
        p.update(extra)
        return p

    def test_01_tier1_broken_choice_invitation_triggers_continue(self) -> None:
        """Tier 1：正文结尾写了“可以直接勾选：”或“接下来希望如何收尾？”却漏发 ask_question -> continue；阻塞/审阅等待态静默。"""
        tr = _write_jsonl(
            self.tmp / "t1.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "怎么改进？"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "分析完毕。需要往哪几个方向推进？可以直接勾选："},
            ],
        )
        out = aqg.should_guard_stop(self._base_payload(tr, "分析完毕。需要往哪几个方向推进？可以直接勾选："))
        self.assertEqual(out.get("decision"), "continue")
        self.assertIn("ask_question", out.get("reason", ""))
        self.assertIn("question", out.get("reason", ""))

        out2 = aqg.should_guard_stop(self._base_payload(tr, "全部 3 个子代理已完成验证。\n\n接下来希望如何收尾？"))
        self.assertEqual(out2.get("decision"), "continue")

        # 命中 BLOCKER_TAIL_RE 或 PLAN_REVIEW_WAIT_RE 时即使末尾带勾选引语也静默
        self.assertEqual(
            aqg.should_guard_stop(self._base_payload(tr, "鉴权失效，无法继续。修复后可以直接勾选：")),
            {},
        )
        self.assertEqual(
            aqg.should_guard_stop(self._base_payload(tr, "计划已生成，请审阅并点击 Proceed，确认计划后可直接勾选：")),
            {},
        )

    def test_02_tier2_removed_substantive_delivery_without_prompt_is_silent(self) -> None:
        """Tier 2 已彻底移除：调用 edit_file/write_file/exit_plan_mode 且输出长总结但无勾选引语 -> 静默 {}。"""
        self.assertFalse(hasattr(aqg, "DELIVERY_TOOLS"))
        long_summary = "本次已完成核心模块修复与回归验证：" + ("所有边界用例通过，零竞态零告警。" * 20)
        for tool_name in ("edit_file", "write_file", "exit_plan_mode"):
            tr = _write_jsonl(
                self.tmp / f"t2_{tool_name}.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "修一下 bug"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "e1", "name": tool_name}]},
                    {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "OK"},
                    {"step_index": 3, "type": "PLANNER_RESPONSE", "content": long_summary},
                ],
            )
            self.assertEqual(aqg.should_guard_stop(self._base_payload(tr, long_summary)), {})

    def test_03_pure_factual_qa_remains_silent(self) -> None:
        """纯事实问答（无论短回复还是长解释，无勾选引语、无文件修改）严格静默。"""
        qa_reply = "Go 语言的 GMP 调度模型由 Goroutine、Machine 和 Processor 三部分组成。" * 15
        tr = _write_jsonl(
            self.tmp / "t3.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "解释下 Go GMP"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": qa_reply},
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr, qa_reply)), {})

    def test_04_all_silence_guards_respected(self) -> None:
        """验证防循环、后台未空闲、当前片段已调卡、子代理/派发、DENY_ALL、swarm、Plan 审阅、退避、暂停全部静默。"""
        text = "分析完毕。需要往哪几个方向推进？可以直接勾选："
        tr_basic = _write_jsonl(
            self.tmp / "basic.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "查一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )

        # continuationActive=True / fullyIdle=False / 非 NO_TOOL_CALL
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_basic, text, continuationActive=True)), {})
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_basic, text, fullyIdle=False)), {})
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_basic, text, terminationReason="ERROR")), {})

        # 当前交互片段已调过 ask_question（尚无结果步进入下一片段）
        tr_has_ask = _write_jsonl(
            self.tmp / "has_ask.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "查一下"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "content": text,
                    "tool_calls": [{"id": "q1", "name": "ask_question"}],
                },
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_has_ask, text)), {})

        # /swarm 协同态
        tr_swarm = _write_jsonl(
            self.tmp / "swarm.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "/swarm 跑一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "s1", "name": "swarm"}]},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_swarm, text)), {})

        # Plan Artifact RequestFeedback=True
        tr_plan = _write_jsonl(
            self.tmp / "plan.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "写个计划"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {
                            "id": "w1",
                            "name": "write_file",
                            "args": {"ArtifactMetadata": {"RequestFeedback": True, "UserFacing": True}},
                        }
                    ],
                },
                {"step_index": 2, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_plan, text)), {})

        # 连续 2 轮跳过退避
        tr_backoff = _write_jsonl(
            self.tmp / "backoff.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "轮 1"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q1", "name": "ask_question"}]},
                {"step_index": 2, "type": "GENERIC", "status": "ERROR", "content": "user cancelled ask_question"},
                {"step_index": 3, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "轮 2"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q2", "name": "ask_question"}]},
                {"step_index": 5, "type": "GENERIC", "status": "DONE", "content": "A1: User Skipped"},
                {"step_index": 6, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "轮 3"},
                {"step_index": 7, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_backoff, text)), {})

        # 用户显式暂停建议卡片
        tr_paused = _write_jsonl(
            self.tmp / "paused.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "先暂停建议卡片"},
                {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "继续排查"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_paused, text)), {})

        # LS 元数据校验：子代理 / suppress-followup-card / AGENT_API DENY_ALL
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "tok"}):
            with mock.patch.object(
                aqg, "fetch_conversation_metadata", return_value={"parentConversationId": "parent-1"}
            ):
                self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_basic, text)), {})

            with mock.patch.object(
                aqg, "fetch_conversation_metadata", return_value={"tags": ["suppress-followup-card"]}
            ):
                self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_basic, text)), {})

            with mock.patch.object(aqg, "fetch_conversation_metadata", return_value={}), mock.patch.object(
                aqg,
                "fetch_cascade_trajectory",
                return_value={"source": "CORTEX_TRAJECTORY_SOURCE_AGENT_API"},
            ):
                self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_basic, text)), {})

    def test_05_over_1mb_dispatched_conversation_head_scan_is_silent(self) -> None:
        """回归 ①：超过 1MB（>TRANSCRIPT_SCAN_BYTES）的超长派发子对话通过头部 32KB 扫描静默返回 {}。"""
        text = "全部步骤执行完毕。接下来希望如何收尾？可以直接勾选："
        rows: List[Dict[str, Any]] = [
            {
                "step_index": 0,
                "type": "SYSTEM_MESSAGE",
                "content": "tags: suppress-followup-card (派发子对话静音标记)",
            },
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "执行独立子任务",
            },
        ]
        # 填充超过 1MB 的普通日志记录，确保头部标记严格落在尾部 1MB 窗口之外
        filler = "log-entry-data-" * 200
        for idx in range(2, 400):
            rows.append({"step_index": idx, "type": "GENERIC", "status": "DONE", "content": filler})
        rows.append({"step_index": 400, "type": "PLANNER_RESPONSE", "content": text})

        tr = _write_jsonl(self.tmp / "long_dispatched.jsonl", rows)
        self.assertGreater(tr.stat().st_size, aqg.TRANSCRIPT_SCAN_BYTES)
        tail_recs = aqg._read_tail_records(str(tr))
        self.assertFalse(any("suppress-followup-card" in str(r.get("content") or "") for r in tail_recs))
        head_recs = aqg._read_head_records(str(tr))
        self.assertTrue(any("suppress-followup-card" in str(r.get("content") or "") for r in head_recs))
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr, text)), {})

        # 通用自动化/无头首条输入特征同样判非交互
        for auto_prompt in (
            "[AUTOMATION] 每日只读巡检任务",
            "运行全自动流水线，完成后直接汇报",
            "通过 agy -p 执行无头检查",
        ):
            tr_auto = _write_jsonl(
                self.tmp / f"auto_{abs(hash(auto_prompt))}.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": auto_prompt},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "content": text},
                ],
            )
            self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_auto, text)), {})

    def test_06_system_source_subagent_and_no_explicit_user_are_silent(self) -> None:
        """回归 ②：source='SYSTEM' 子代理、真实无 USER_INPUT 信封子代理（即使 lastUserInput 非空）及无头会话均静默 {}。"""
        text = "子任务检查完成。接下来希望如何收尾？可以直接勾选："
        tr_sys = _write_jsonl(
            self.tmp / "subagent_sys.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "SYSTEM", "content": "执行子代理委派任务"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_sys, text)), {})

        # 真实子代理结构：无 USER_INPUT，首条为 SYSTEM_MESSAGE 含 [Message] sender=<uuid> 信封，随后直接 PLANNER_RESPONSE
        tr_real_subagent = _write_jsonl(
            self.tmp / "subagent_envelope.jsonl",
            [
                {
                    "step_index": 0,
                    "type": "SYSTEM_MESSAGE",
                    "source": "SYSTEM",
                    "content": (
                        "[Message] timestamp=2026-12-14T18:00:00Z "
                        "sender=14577760-3785-4507-9b48-287c82760781 "
                        "priority=MESSAGE_PRIORITY_HIGH content=请执行子任务"
                    ),
                },
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        # 即使 Stop payload 带非空 lastUserInput 也必须判非交互返回 {}
        self.assertEqual(
            aqg.should_guard_stop(self._base_payload(tr_real_subagent, text, lastUserInput="非空用户输入")),
            {},
        )

        # 无 USER_INPUT 且无信封，但头部已直接出现 PLANNER_RESPONSE -> 无论 lastUserInput 是否为空一律判非交互
        tr_no_user_with_pr = _write_jsonl(
            self.tmp / "no_user_direct_pr.jsonl",
            [
                {"step_index": 0, "type": "SYSTEM_MESSAGE", "content": "bootstrapping headless worker"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertEqual(
            aqg.should_guard_stop(self._base_payload(tr_no_user_with_pr, text, lastUserInput="非空用户输入")),
            {},
        )
        self.assertEqual(
            aqg.should_guard_stop(self._base_payload(tr_no_user_with_pr, text, lastUserInput="")),
            {},
        )

    def test_07_local_deny_all_history_fast_filter(self) -> None:
        """回归 ③：本地 transcript 出现 <=2s 伪取消或降级护栏系统消息 -> 零 RPC 静默 {}；真实 5s 取消不误杀。"""
        text = "分析完成。需要往哪几个方向推进？可以直接勾选："

        # 1) <=2.0s 毫秒级 user cancelled ask_question
        tr_fast_cancel = _write_jsonl(
            self.tmp / "deny_fast_cancel.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "跑巡检"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q1", "name": "ask_question"}]},
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "ERROR",
                    "content": (
                        "Created At: 2026-12-13T16:27:04.892915Z\n"
                        "Completed At: 2026-12-13T16:27:04.969326Z\n"
                        "Error: user cancelled ask_question"
                    ),
                },
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_fast_cancel, text)), {})

        # 2) SYSTEM_MESSAGE 含 suggested-replies 降级护栏
        tr_guard_msg = _write_jsonl(
            self.tmp / "deny_guard_msg.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "定时巡检"},
                {
                    "step_index": 1,
                    "type": "SYSTEM_MESSAGE",
                    "content": "【suggested-replies 降级护栏】当前会话禁止弹窗，请勿再次调用 ask_question。",
                },
                {"step_index": 2, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_guard_msg, text)), {})

        # 3) 对照：单次真实用户取消（耗时 5.0 秒 > 2.0 秒）不应触发 DENY_ALL 误杀
        tr_real_cancel = _write_jsonl(
            self.tmp / "real_cancel_5s.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "排查一下"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q1", "name": "ask_question"}]},
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "ERROR",
                    "content": (
                        "Created At: 2026-12-13T16:27:00.000000Z\n"
                        "Completed At: 2026-12-13T16:27:05.000000Z\n"
                        "Error: user cancelled ask_question"
                    ),
                },
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        out = aqg.should_guard_stop(self._base_payload(tr_real_cancel, text))
        self.assertEqual(out.get("decision"), "continue")

    def test_08_click_cooldown_and_segment_isolation(self) -> None:
        """回归 ④：连续 2 轮已作答 ask_question 后第 3 轮触发冷却静默；1 轮后漏弹仍正常自愈；新 USER_EXPLICIT 重置。"""
        text = "阶段交付完成。接下来希望如何收尾？可以直接勾选："

        # A. 1 轮已作答后进入新交互片段并出现 Tier 1 漏弹 -> 正常自愈 continue
        tr_one_click = _write_jsonl(
            self.tmp / "one_click.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "修一下构建脚本"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q1", "name": "ask_question"}]},
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "tool_call_id": "q1",
                    "content": "Created At: 2026-12-14T01:00:00Z\nCompleted At: 2026-12-14T01:00:08Z\nA1: 运行回归测试",
                },
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        out_one = aqg.should_guard_stop(self._base_payload(tr_one_click, text))
        self.assertEqual(out_one.get("decision"), "continue")

        # B. 连续 2 轮已作答后第 3 轮触发 Click Cooldown -> 强制静默 {}
        tr_two_clicks = _write_jsonl(
            self.tmp / "two_clicks.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "修一下构建脚本"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q1", "name": "ask_question"}]},
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "tool_call_id": "q1",
                    "content": "Created At: 2026-12-14T01:00:00Z\nCompleted At: 2026-12-14T01:00:08Z\nA1: 运行回归测试",
                },
                {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q2", "name": "ask_question"}]},
                {
                    "step_index": 4,
                    "type": "GENERIC",
                    "status": "DONE",
                    "tool_call_id": "q2",
                    "content": "Created At: 2026-12-14T01:01:00Z\nCompleted At: 2026-12-14T01:01:06Z\nA1: 提交本地更改",
                },
                {"step_index": 5, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_two_clicks, text)), {})

        # C. 超过 300KB 输出的 2 轮长对话在 1MB 尾部窗口下仍准确触发 Click Cooldown
        self.assertEqual(aqg.TRANSCRIPT_SCAN_BYTES, 1024 * 1024)
        big_output = "build-log-line-" * 12000  # ~180KB/条，两轮合计 >360KB（超旧 256KB 窗口但在 1MB 内）
        tr_large_two_clicks = _write_jsonl(
            self.tmp / "large_two_clicks.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "执行长任务"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q1", "name": "ask_question"}]},
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "tool_call_id": "q1", "content": "A1: 选项 1"},
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": big_output},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q2", "name": "ask_question"}]},
                {"step_index": 5, "type": "GENERIC", "status": "DONE", "tool_call_id": "q2", "content": "A1: 选项 2"},
                {"step_index": 6, "type": "GENERIC", "status": "DONE", "content": big_output},
                {"step_index": 7, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        self.assertGreater(tr_large_two_clicks.stat().st_size, 350 * 1024)
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr_large_two_clicks, text)), {})

        # D. 新的 USER_EXPLICIT 显式输入重置冷却计数 -> 重新允许 Tier 1 自愈
        tr_reset = _write_jsonl(
            self.tmp / "two_clicks_reset.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "修一下构建脚本"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q1", "name": "ask_question"}]},
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "A1: 运行回归测试"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "q2", "name": "ask_question"}]},
                {"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "A1: 提交本地更改"},
                {"step_index": 5, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "再帮我顺便补一份文档"},
                {"step_index": 6, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        out_reset = aqg.should_guard_stop(self._base_payload(tr_reset, text))
        self.assertEqual(out_reset.get("decision"), "continue")

    def test_09_utf8_multibyte_cut_at_32kb_head_boundary_does_not_crash(self) -> None:
        """回归 ⑤：UTF-8 多字节字符恰好被 32KB 头部边界截断时不崩溃，且头部首行完整保留。"""
        tr = self.tmp / "utf8_boundary.jsonl"
        line1 = (
            json.dumps(
                {
                    "step_index": 0,
                    "type": "SYSTEM_MESSAGE",
                    "content": "suppress-followup-card 头部标记",
                },
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")

        # 构造第 2 行，使 32768 字节边界精确落在某个 3 字节中文字符的中间字节（非合法 UTF-8 边界）
        prefix = b'{"step_index":1,"type":"GENERIC","content":"'
        suffix = b'"}\n'
        remaining_to_boundary = aqg.TRANSCRIPT_HEAD_BYTES - len(line1) - len(prefix)
        # 确保第 2 行跨越 32KB 边界且在 32768 处恰好劈开一个 3 字节汉字（'汉' = \xe6\xb1\x89）
        pad_ascii = b"a" * ((remaining_to_boundary - 1) % 3)
        han_count = (remaining_to_boundary - len(pad_ascii)) // 3 + 40
        line2 = prefix + pad_ascii + ("汉".encode("utf-8") * han_count) + suffix

        tail_text = "全部任务完成。接下来希望如何收尾？可以直接勾选："
        line3 = (
            json.dumps(
                {"step_index": 2, "type": "PLANNER_RESPONSE", "content": tail_text},
                ensure_ascii=False,
            )
            + "\n"
        ).encode("utf-8")

        content_bytes = line1 + line2 + line3
        self.assertGreater(len(content_bytes), aqg.TRANSCRIPT_HEAD_BYTES)
        # 确认第 32768 字节确实截断了多字节 UTF-8 序列（直接 decode 会抛 UnicodeDecodeError）
        with self.assertRaises(UnicodeDecodeError):
            content_bytes[: aqg.TRANSCRIPT_HEAD_BYTES].decode("utf-8")

        tr.write_bytes(content_bytes)

        head_records = aqg._read_head_records(str(tr))
        self.assertEqual(len(head_records), 1)
        self.assertIn("suppress-followup-card", head_records[0]["content"])
        self.assertEqual(aqg.should_guard_stop(self._base_payload(tr, tail_text)), {})

    def test_10_generic_tool_output_with_swarm_literals_does_not_false_silence(self) -> None:
        """回归 ⑥：普通主对话读取源码（GENERIC 工具输出含 <swarm_worker> / sidecar://swarm/ 字面量）不误判 has_swarm。"""
        text = "源码审查完毕。需要往哪几个方向推进？可以直接勾选："
        tr = _write_jsonl(
            self.tmp / "generic_swarm_literals.jsonl",
            [
                {"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "帮我看下守卫脚本代码"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "tool_calls": [{"id": "r1", "name": "read_file"}]},
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": (
                        "HEAD_NON_INTERACTIVE_MARKERS = ('<swarm_worker>', 'suppress-followup-card')\n"
                        "if 'sidecar://swarm/' in content: has_swarm = True"
                    ),
                },
                {"step_index": 3, "type": "PLANNER_RESPONSE", "content": text},
            ],
        )
        out = aqg.should_guard_stop(self._base_payload(tr, text))
        self.assertEqual(out.get("decision"), "continue")


if __name__ == "__main__":
    unittest.main()
