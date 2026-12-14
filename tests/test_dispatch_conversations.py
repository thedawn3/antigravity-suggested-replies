#!/usr/bin/env python3
"""
suggested-replies v3.2.0 零第三方依赖自动化回归单元测试套件。

运行方式：
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import argparse
import concurrent.futures
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
HOOKS_DIR = PLUGIN_ROOT / "hooks"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import dispatch_conversations as dc  # noqa: E402
import ls_transport  # noqa: E402
import session_start  # noqa: E402

def _write_transcript(app_data_dir: Path, cid: str, lines: list[dict | str], trailing_raw: str = "") -> Path:
    """在临时目录中写入指定 cid 的 transcript.jsonl。"""
    p = app_data_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as f:
        for item in lines:
            if isinstance(item, str):
                f.write(item + "\n")
            else:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
        if trailing_raw:
            f.write(trailing_raw)
    return p

def _make_conv_response(
    cid: str,
    run_state: str = "RUN_STATE_IDLE",
    *,
    title: str = "测试子对话",
    project_id: str = "proj-1",
    update_time: str = "2026-12-01T00:00:00Z",
    tags: list[str] | None = None,
    parent_cid: str = "",
) -> dict:
    return {
        "id": cid,
        "metadata": {
            "projectId": project_id,
            "tags": tags or [],
            "parentConversationId": parent_cid,
        },
        "annotations": {"title": title},
        "state": {
            "summary": title,
            "runState": run_state,
            "updateTime": update_time,
        },
    }

class TestTranscriptSummary(unittest.TestCase):
    """覆盖 audit-report 5.1（用例 1~12）及双向 handoff-result 解析。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.app_dir = Path(self.tmp.name)
        self.env_patch = mock.patch.dict(os.environ, {"ANTIGRAVITY_APP_DATA_DIR": str(self.app_dir)})
        self.env_patch.start()
        dc.clear_transcript_cache()

    def tearDown(self) -> None:
        self.env_patch.stop()
        dc.clear_transcript_cache()
        self.tmp.cleanup()

    def test_01_single_turn_normal_complete_and_truncate(self) -> None:
        cid = "cid-01"
        long_text = "完成修复：" + ("A" * 120)
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "请修复 bug"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "中间规划文本不应残留",
                    "tool_calls": [{"id": "t1", "name": "read_file"}],
                },
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "tool_call_id": "t1"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": long_text},
            ],
        )
        tr = dc.read_transcript_summary(cid, max_chars=30)
        self.assertTrue(tr["has_final_response"])
        self.assertEqual(tr["response_source"], "final_planner_response")
        self.assertTrue(tr["final_response"].endswith("…"))
        self.assertEqual(len(tr["final_response"]), 31)
        self.assertNotIn("中间规划文本", tr["final_response"])

    def test_02_multi_turn_no_stale_response_leak(self) -> None:
        """P0-3：第 2 轮 USER_INPUT 之后无新回复时，绝不提取第 1 轮陈旧 final_response。"""
        cid = "cid-02"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "第1轮"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "第1轮输出"},
                {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "content": "第2轮追问"},
            ],
        )
        tr = dc.read_transcript_summary(cid)
        self.assertFalse(tr["has_final_response"])
        self.assertEqual(tr["final_response"], "")
        self.assertFalse(tr["turn_has_planner_response"])

    def test_03_multi_turn_second_turn_only(self) -> None:
        """P0-3：第 2 轮完成后仅返回第 2 轮 final_response。"""
        cid = "cid-03"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "第1轮"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "第1轮输出"},
                {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "content": "第2轮"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "第2轮最新结论"},
            ],
        )
        tr = dc.read_transcript_summary(cid)
        self.assertTrue(tr["has_final_response"])
        self.assertEqual(tr["final_response"], "第2轮最新结论")

    def test_04_error_message_done_status_detected(self) -> None:
        """P0-2：ERROR_MESSAGE (status='DONE', error='...') 且前轮有回复 -> 必须判 errored。"""
        cid = "cid-04"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "第1轮"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "旧回复"},
                {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "content": "第2轮"},
                {"step_index": 3, "type": "ERROR_MESSAGE", "status": "DONE", "error": "API error: quota exceeded"},
            ],
        )
        tr = dc.read_transcript_summary(cid)
        self.assertTrue(tr["is_error"])
        self.assertIn("quota exceeded", tr["last_error"])

        with mock.patch.object(dc, "conversation_rpc", return_value=_make_conv_response(cid, "RUN_STATE_IDLE")):
            snap = dc.inspect_conversation(cid, {"proj-1": "demo"})
        self.assertEqual(snap["phase"], "errored")
        self.assertIn("quota exceeded", snap["last_error"])

    def test_05_generic_error_extracts_error_field(self) -> None:
        """P0-2：GENERIC (status='ERROR', error='...', content='') 正确提取 error 并判 errored。"""
        cid = "cid-05"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "执行"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"id": "t1", "name": "run_command"}],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "status": "ERROR",
                    "error": "hook failed: blocked",
                    "content": "",
                },
            ],
        )
        tr = dc.read_transcript_summary(cid)
        self.assertTrue(tr["is_error"])
        self.assertIn("hook failed", tr["last_error"])
        with mock.patch.object(dc, "conversation_rpc", return_value=_make_conv_response(cid, "RUN_STATE_IDLE")):
            snap = dc.inspect_conversation(cid, {"proj-1": "demo"})
        self.assertEqual(snap["phase"], "errored")

    def test_06_ask_question_single_unanswered(self) -> None:
        cid = "cid-06"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "排查"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {
                            "id": "q1",
                            "name": "ask_question",
                            "args": {"questions": [{"question": "是否执行迁移？"}]},
                        }
                    ],
                },
            ],
        )
        tr = dc.read_transcript_summary(cid)
        self.assertTrue(tr["waiting_for_user"])
        self.assertIn("是否执行迁移", tr["waiting_reason"])

    def test_07_ask_question_parallel_tools_partial_return(self) -> None:
        """P0-4：并行 [update_steps, ask_question] 仅返回 1 个 GENERIC，仍识别 waiting_for_user=True。"""
        cid = "cid-07"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "执行"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {"id": "c1", "name": "update_steps"},
                        {"id": "c2", "name": "ask_question"},
                    ],
                },
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "tool_call_id": "c1"},
            ],
        )
        tr = dc.read_transcript_summary(cid)
        self.assertTrue(tr["waiting_for_user"])
        self.assertEqual(tr["pending_tools"], ["ask_question"])

    def test_08_ask_question_followed_by_checkpoint_and_system_message(self) -> None:
        """P0-4：ask_question 后跟 CHECKPOINT / SYSTEM_MESSAGE 不掩盖 waiting_for_user。"""
        cid = "cid-08"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "执行"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"id": "q1", "name": "ask_question"}],
                },
                {"step_index": 2, "type": "CHECKPOINT", "status": "DONE"},
                {"step_index": 3, "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "notice"},
            ],
        )
        tr = dc.read_transcript_summary(cid)
        self.assertTrue(tr["waiting_for_user"])

    def test_09_ask_question_answered(self) -> None:
        cid = "cid-09"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "执行"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"id": "q1", "name": "ask_question"}],
                },
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "tool_call_id": "q1"},
            ],
        )
        tr = dc.read_transcript_summary(cid)
        self.assertFalse(tr["waiting_for_user"])

    def test_09b_ask_question_followed_by_injected_user_markdown_system_message(self) -> None:
        """问答留痕 Hook 注入空正文/user_markdown SYSTEM_MESSAGE 不干扰 waiting_for_user 与 final_response。"""
        cid = "cid-09b"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "执行"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"id": "q1", "name": "ask_question"}],
                },
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "tool_call_id": "q1", "content": "A1: 方案 A"},
                {
                    "step_index": 3,
                    "type": "SYSTEM_MESSAGE",
                    "status": "DONE",
                    "content": "",
                    "metadata": {"user_markdown": "> **已确认：方案选择**\n> - [x] **方案 A**"},
                },
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "已按方案 A 完成全部修改。",
                },
            ],
        )
        tr = dc.read_transcript_summary(cid)
        self.assertFalse(tr["waiting_for_user"])
        self.assertTrue(tr["has_final_response"])
        self.assertEqual(tr["final_response"], "已按方案 A 完成全部修改。")

    def test_10_ask_question_with_content_fallback_preserved(self) -> None:
        """P0-4：带正文调用 ask_question 后处于 IDLE 时，回退保留正文并标 response_source='with_ask_question'。"""
        cid = "cid-10"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "分析"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "已完成全量分析，结论如下：无内存泄漏。",
                    "tool_calls": [{"id": "q1", "name": "ask_question"}],
                },
            ],
        )
        with mock.patch.object(dc, "conversation_rpc", return_value=_make_conv_response(cid, "RUN_STATE_IDLE")):
            snap = dc.inspect_conversation(cid, {"proj-1": "demo"})
        self.assertEqual(snap["phase"], "waiting_user")
        self.assertEqual(snap["response_source"], "with_ask_question")
        self.assertIn("无内存泄漏", snap["final_response"])

        # 若用户跳过 ask_question（返回 GENERIC DONE）后会话停在 idle，同样保留回退正文
        cid_idle = "cid-10-idle"
        _write_transcript(
            self.app_dir,
            cid_idle,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "分析"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "已完成分析并附带卡片，用户跳过后仍需保留本正文。",
                    "tool_calls": [{"id": "q1", "name": "ask_question"}],
                },
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "tool_call_id": "q1"},
            ],
        )
        with mock.patch.object(dc, "conversation_rpc", return_value=_make_conv_response(cid_idle, "RUN_STATE_IDLE")):
            snap_idle = dc.inspect_conversation(cid_idle, {"proj-1": "demo"})
        self.assertEqual(snap_idle["phase"], "idle")
        self.assertEqual(snap_idle["response_source"], "with_ask_question")
        self.assertIn("保留本正文", snap_idle["final_response"])

    def test_11_truncated_tail_json_resilient_and_recovers(self) -> None:
        """尾行半截未换行 JSON 不抛异常，补全换行后可增量解析成功。"""
        cid = "cid-11"
        p = _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "开始"},
            ],
            trailing_raw='{"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DO',
        )
        tr1 = dc.read_transcript_summary(cid)
        self.assertEqual(tr1["step_count"], 1)
        self.assertFalse(tr1["has_final_response"])

        # 补全该尾行
        with p.open("a", encoding="utf-8") as f:
            f.write('NE", "content": "尾行补全成功"}\n')
        tr2 = dc.read_transcript_summary(cid)
        self.assertEqual(tr2["step_count"], 2)
        self.assertTrue(tr2["has_final_response"])
        self.assertEqual(tr2["final_response"], "尾行补全成功")

    def test_12_large_5mb_incremental_cache_performance(self) -> None:
        """P1-4：5 MB transcript 文件未变与追加 1 行均走增量偏移，不重读历史且耗时极低。"""
        cid = "cid-12-big"
        p = self.app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        pad = "X" * 4000
        with p.open("w", encoding="utf-8") as f:
            f.write(json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "go"}) + "\n")
            for i in range(1, 1300):  # ~5.3 MB
                f.write(json.dumps({"step_index": i, "type": "GENERIC", "status": "DONE", "content": pad}) + "\n")

        self.assertGreater(p.stat().st_size, 5 * 1024 * 1024)
        # 首次冷读
        tr0 = dc.read_transcript_summary(cid)
        self.assertEqual(tr0["step_count"], 1300)

        # 未变二次调用（零 I/O 缓存命中）
        t0 = time.perf_counter()
        tr1 = dc.read_transcript_summary(cid)
        dt_cached = (time.perf_counter() - t0) * 1000
        self.assertEqual(tr1["step_count"], 1300)
        self.assertLess(dt_cached, 10.0, f"缓存命中耗时过长: {dt_cached:.2f}ms")

        # 追加 1 行（增量字节偏移解析）
        with p.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {"step_index": 1300, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "增量终态结论"}
                )
                + "\n"
            )
        t1 = time.perf_counter()
        tr2 = dc.read_transcript_summary(cid)
        dt_inc = (time.perf_counter() - t1) * 1000
        self.assertEqual(tr2["step_count"], 1301)
        self.assertEqual(tr2["final_response"], "增量终态结论")
        self.assertLess(dt_inc, 20.0, f"增量解析耗时过长: {dt_inc:.2f}ms")

    def test_handoff_result_json_parsed_from_tail(self) -> None:
        cid = "cid-handoff"
        reply = (
            "已完成修复并通过测试。\n\n"
            "```handoff-result\n"
            '{"verdict": "DONE", "summary": "修复幂等键缺失", "changed_files": ["src/a.py"], '
            '"verification": "pytest pass", "worktree_branch": "ag-wt/b1-1", "blockers": []}\n'
            "```"
        )
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "修"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": reply},
            ],
        )
        tr = dc.read_transcript_summary(cid, max_chars=20)
        self.assertIsNotNone(tr["structured_result"])
        self.assertEqual(tr["structured_result"]["verdict"], "DONE")
        self.assertEqual(tr["structured_result"]["worktree_branch"], "ag-wt/b1-1")

class TestInspectAndWatch(unittest.TestCase):
    """覆盖 audit-report 5.2（用例 13~22）以及停滞检测与续监能力。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.app_dir = Path(self.tmp.name)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_dir),
                "ANTIGRAVITY_CONVERSATION_ID": "parent-001",
                "ANTIGRAVITY_CSRF_TOKEN": "tok-secret-test",
            },
        )
        self.env_patch.start()
        dc.clear_transcript_cache()

    def tearDown(self) -> None:
        self.env_patch.stop()
        dc.clear_transcript_cache()
        self.tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", out_buf), mock.patch.object(sys, "stderr", err_buf):
            rc = dc.main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_13_cold_start_step_ge_2_is_starting_not_terminal_idle(self) -> None:
        """P0-1：冷启动 CHECKPOINT + USER_INPUT (step_count=2) 在无回复前判 starting，watch 继续等直至完成。"""
        cid = "cid-cold"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "CHECKPOINT", "status": "DONE"},
                {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "content": "任务"},
                {"step_index": 2, "type": "SYSTEM_MESSAGE", "status": "DONE", "content": "guard"},
            ],
        )
        calls = {"n": 0}

        def fake_conv_rpc(method: str, payload: dict, **kwargs: object) -> dict:
            calls["n"] += 1
            if calls["n"] >= 3:
                _write_transcript(
                    self.app_dir,
                    cid,
                    [
                        {"step_index": 0, "type": "CHECKPOINT", "status": "DONE"},
                        {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "content": "任务"},
                        {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "最终结果"},
                    ],
                )
            return _make_conv_response(cid, "RUN_STATE_IDLE", update_time="2026-12-01T00:01:00Z")

        with (
            mock.patch.object(dc, "fetch_projects", return_value=[]),
            mock.patch.object(dc, "conversation_rpc", side_effect=fake_conv_rpc),
            mock.patch.object(dc.time, "sleep", return_value=None),
        ):
            rc, out, _ = self._run_cli(["watch", cid, "--interval", "0.01", "--settle-checks", "2"])

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["exit_reason"], "all_completed")
        self.assertEqual(data["conversations"][0]["final_response"], "最终结果")
        self.assertGreaterEqual(calls["n"], 4)

    def test_14_debounce_triplet_prevents_mid_step_false_exit(self) -> None:
        """P0-1：序列 RUNNING -> IDLE(step=4) -> RUNNING(step=5) -> IDLE(step=6) x2，严格三元组防抖。"""
        cid = "cid-debounce"
        seq = [
            {"phase": "running", "step_count": 3, "update_time": "t1"},
            {"phase": "completed", "step_count": 4, "update_time": "t2"},
            {"phase": "running", "step_count": 5, "update_time": "t3"},
            {"phase": "completed", "step_count": 6, "update_time": "t4"},
            {"phase": "completed", "step_count": 6, "update_time": "t4"},
        ]
        idx = {"i": 0}

        def fake_inspect(c: str, pmap: dict, **kwargs: object) -> dict:
            cur = seq[min(idx["i"], len(seq) - 1)]
            idx["i"] += 1
            return {
                "conversation_id": c,
                "title": "t",
                "link": f"[t](conversation://{c})",
                "project_id": "p",
                "project_name": "p",
                "run_state": "RUN_STATE_IDLE" if cur["phase"] == "completed" else "RUN_STATE_RUNNING",
                "phase": cur["phase"],
                "update_time": cur["update_time"],
                "step_count": cur["step_count"],
                "waiting_reason": "",
                "pending_approval_tools": [],
                "last_error": "",
                "final_response": "ok",
                "response_source": "final_planner_response",
                "structured_result": None,
                "transcript_path": "",
            }

        with (
            mock.patch.object(dc, "fetch_projects", return_value=[]),
            mock.patch.object(dc, "inspect_conversation", side_effect=fake_inspect),
            mock.patch.object(dc.time, "sleep", return_value=None),
        ):
            rc, out, _ = self._run_cli(["watch", cid, "--interval", "0.01", "--settle-checks", "2"])

        self.assertEqual(rc, 0)
        self.assertEqual(idx["i"], 5)
        self.assertEqual(json.loads(out)["conversations"][0]["step_count"], 6)

    def test_15_cancelling_outranks_waiting_user_and_running_ignores_retry_error(self) -> None:
        """P0-4 & P0-2：RUN_STATE_CANCELLING > waiting_user；RUN_STATE_RUNNING 下历史错误不误判终态。"""
        cid = "cid-cancel"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "x"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"id": "q1", "name": "ask_question"}],
                },
            ],
        )
        with mock.patch.object(dc, "conversation_rpc", return_value=_make_conv_response(cid, "RUN_STATE_CANCELLING")):
            snap = dc.inspect_conversation(cid, {})
        self.assertEqual(snap["phase"], "cancelling")

        # RUN_STATE_RUNNING + ERROR_MESSAGE（自动重试中）-> 保持 running 而非 errored
        cid2 = "cid-retry-err"
        _write_transcript(
            self.app_dir,
            cid2,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "x"},
                {"step_index": 1, "type": "ERROR_MESSAGE", "status": "DONE", "error": "transient 503"},
            ],
        )
        with mock.patch.object(dc, "conversation_rpc", return_value=_make_conv_response(cid2, "RUN_STATE_RUNNING")):
            snap2 = dc.inspect_conversation(cid2, {})
        self.assertEqual(snap2["phase"], "running")

    def test_16_single_404_isolated_does_not_crash_watch(self) -> None:
        """P0-5：cid1 返回 HTTP 404 记 not_found，cid2 正常 completed，watch 完整回收。"""
        cid1, cid2 = "cid-gone", "cid-ok"
        _write_transcript(
            self.app_dir,
            cid2,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "ok"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "done"},
            ],
        )

        def fake_rpc(method: str, payload: dict, **kwargs: object) -> dict:
            if payload.get("conversationId") == cid1:
                raise dc.RpcError("not found", status_code=404, is_not_found=True)
            return _make_conv_response(cid2, "RUN_STATE_IDLE")

        with (
            mock.patch.object(dc, "fetch_projects", return_value=[]),
            mock.patch.object(dc, "conversation_rpc", side_effect=fake_rpc),
            mock.patch.object(dc.time, "sleep", return_value=None),
        ):
            rc, out, _ = self._run_cli(["watch", cid1, cid2, "--interval", "0.01", "--settle-checks", "2"])

        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["exit_reason"], "completed_with_errors")
        phases = {c["conversation_id"]: c["phase"] for c in data["conversations"]}
        self.assertEqual(phases[cid1], "not_found")
        self.assertEqual(phases[cid2], "completed")

    def test_17_transient_network_and_503_retry_in_post_json(self) -> None:
        """P0-5：post_json 对 503 与 URLError 自动退避重试，第 3 次成功。"""
        attempts = {"n": 0}

        class FakeResp:
            def __enter__(self) -> "FakeResp":
                return self

            def __exit__(self, *a: object) -> None:
                return None

            def read(self) -> bytes:
                return b'{"ok": true}'

        class FakeOpener:
            def open(self, req: object, timeout: float = 15.0) -> FakeResp:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise urllib.error.URLError("temporary reset")
                if attempts["n"] == 2:
                    raise urllib.error.HTTPError(
                        "http://localhost:5387/x", 503, "Service Unavailable", {}, io.BytesIO(b"busy")
                    )
                return FakeResp()

        with mock.patch.object(dc.urllib.request, "build_opener", return_value=FakeOpener()):
            res = dc.post_json(
                "http://localhost:5387/x",
                {},
                {"x-antigravity-csrf-token": "t"},
                max_retries=3,
                retry_delays=(0.0, 0.0, 0.0),
            )
        self.assertEqual(res, {"ok": True})
        self.assertEqual(attempts["n"], 3)

    def test_18_fetch_projects_failure_degrades_gracefully(self) -> None:
        """P0-5：ListProjects 抛错时 watch/status 降级使用 project_id 继续运行。"""
        cid = "cid-degrade"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "hi"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "ok"},
            ],
        )
        with (
            mock.patch.object(dc, "fetch_projects", side_effect=RuntimeError("LS projects down")),
            mock.patch.object(
                dc, "conversation_rpc", return_value=_make_conv_response(cid, "RUN_STATE_IDLE", project_id="p-raw")
            ),
        ):
            rc, out, _ = self._run_cli(["status", cid])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["conversations"][0]["project_name"], "p-raw")

    def test_19_duplicate_cids_deduped_cannot_bypass_debounce(self) -> None:
        """P2-1：重复传入 cid1 cid1 --settle-checks 2 仍需至少 2 轮轮询。"""
        cid = "cid-dup"
        _write_transcript(
            self.app_dir,
            cid,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "go"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "ok"},
            ],
        )
        calls = {"n": 0}

        def fake_rpc(method: str, payload: dict, **kwargs: object) -> dict:
            calls["n"] += 1
            return _make_conv_response(cid, "RUN_STATE_IDLE")

        with (
            mock.patch.object(dc, "fetch_projects", return_value=[]),
            mock.patch.object(dc, "conversation_rpc", side_effect=fake_rpc),
            mock.patch.object(dc.time, "sleep", return_value=None),
        ):
            rc, out, _ = self._run_cli(["watch", cid, cid, "--interval", "0.01", "--settle-checks", "2"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(json.loads(out)["total"], 1)

    def test_20_empty_batch_raises_error_nonzero(self) -> None:
        """P2-1：空批次必须报错返回非零退出码，绝不返回 all_completed。"""
        dc.append_tracked_batch("parent-empty", [], batch_id="b-empty")
        rc, _, err = self._run_cli(["watch", "--parent-id", "parent-empty", "--batch-id", "b-empty"])
        self.assertNotEqual(rc, 0)
        self.assertIn("error", json.loads(err))

    def test_21_invalid_numeric_args_rejected(self) -> None:
        """P2-1：拦截 --interval 0 / --settle-checks 0 / --max-chars 0。"""
        for bad_argv in [
            ["watch", "cid-1", "--interval", "0"],
            ["watch", "cid-1", "--settle-checks", "0"],
            ["watch", "cid-1", "--max-chars", "0"],
            ["status", "cid-1", "--max-chars", "0"],
        ]:
            rc, _, err = self._run_cli(bad_argv)
            self.assertNotEqual(rc, 0, f"应拦截非法参数: {bad_argv}")
            self.assertIn("error", json.loads(err))

    def test_22_exit_reason_and_phase_counts_conservation(self) -> None:
        """P2-2：1 completed + 1 errored + 1 not_found -> exit_reason='completed_with_errors' 且计数之和 == total。"""
        c_ok, c_err, c_404 = "c-ok", "c-err", "c-404"
        _write_transcript(
            self.app_dir,
            c_ok,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "a"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "done"},
            ],
        )
        _write_transcript(
            self.app_dir,
            c_err,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "b"},
                {"step_index": 1, "type": "ERROR_MESSAGE", "status": "DONE", "error": "boom"},
            ],
        )

        def fake_rpc(method: str, payload: dict, **kwargs: object) -> dict:
            cid = payload.get("conversationId")
            if cid == c_404:
                raise dc.RpcError("missing", status_code=404, is_not_found=True)
            return _make_conv_response(str(cid), "RUN_STATE_IDLE")

        with (
            mock.patch.object(dc, "fetch_projects", return_value=[]),
            mock.patch.object(dc, "conversation_rpc", side_effect=fake_rpc),
            mock.patch.object(dc.time, "sleep", return_value=None),
        ):
            rc, out, _ = self._run_cli(
                ["watch", c_ok, c_err, c_404, "--interval", "0.01", "--settle-checks", "1"]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["exit_reason"], "completed_with_errors")
        total_sum = sum(
            data[k]
            for k in (
                "completed",
                "errored",
                "not_found",
                "cancelled",
                "waiting_user",
                "stalled",
                "still_running",
                "idle",
                "rpc_error",
                "unknown",
            )
        )
        self.assertEqual(total_sum, data["total"])
        self.assertEqual(data["total"], 3)

    def test_stall_detection_with_pending_run_command_and_resume_watch(self) -> None:
        """P0-4 & P2-2：run_command 长时间未返回 -> 触发 stalled 并带出待批工具提示与 resume_watch_command。"""
        cid_run = "c-stuck-cmd"
        _write_transcript(
            self.app_dir,
            cid_run,
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "跑命令"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {"id": "cmd1", "name": "run_command", "args": {"CommandLine": "npm test"}}
                    ],
                },
            ],
        )
        # 模拟单调时钟跳变超过 stall_timeout
        ticks = iter([100.0, 100.0, 300.0, 300.0, 301.0])
        with (
            mock.patch.object(dc, "fetch_projects", return_value=[]),
            mock.patch.object(dc, "conversation_rpc", return_value=_make_conv_response(cid_run, "RUN_STATE_RUNNING")),
            mock.patch.object(dc.time, "monotonic", side_effect=lambda: next(ticks, 305.0)),
            mock.patch.object(dc.time, "sleep", return_value=None),
        ):
            rc, out, _ = self._run_cli(
                ["watch", cid_run, "--interval", "0.01", "--stall-timeout", "10", "--timeout", "600"]
            )
        self.assertEqual(rc, 0)
        data = json.loads(out)
        self.assertEqual(data["exit_reason"], "stalled")
        self.assertIn("run_command(npm test)", data["conversations"][0]["waiting_reason"])
        self.assertIn("--only-incomplete", data["resume_watch_command"])

    def test_watch_writes_back_snapshots_and_only_incomplete_filters(self) -> None:
        """P1-3 & P2-2：watch 退出回写快照，后续 --only-incomplete 与 --exclude 生效。"""
        dc.append_tracked_batch(
            "parent-001",
            [
                {"conversation_id": "c-done", "title": "已完成"},
                {"conversation_id": "c-wait", "title": "等待中"},
            ],
            batch_id="b-res",
        )
        _write_transcript(
            self.app_dir,
            "c-done",
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "a"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "done"},
            ],
        )
        _write_transcript(
            self.app_dir,
            "c-wait",
            [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "b"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"id": "q1", "name": "ask_question"}],
                },
            ],
        )
        with (
            mock.patch.object(dc, "fetch_projects", return_value=[]),
            mock.patch.object(
                dc, "conversation_rpc", side_effect=lambda m, p, **k: _make_conv_response(p["conversationId"], "RUN_STATE_IDLE")
            ),
            mock.patch.object(dc.time, "sleep", return_value=None),
        ):
            rc, out, _ = self._run_cli(["watch", "--batch-id", "b-res", "--interval", "0.01", "--settle-checks", "1"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["exit_reason"], "waiting_user")

        # 确认快照已回写，--only-incomplete 仅收集 c-wait
        ns = argparse.Namespace(
            conversation_ids=[],
            parent_id="parent-001",
            batch_id="b-res",
            all_batches=False,
            only_incomplete=True,
            exclude=[],
        )
        self.assertEqual(dc.collect_target_cids(ns), ["c-wait"])

class TestResolveProjectAndPaths(unittest.TestCase):
    """覆盖 audit-report 5.3（用例 23~28）。"""

    def test_23_no_path_basename_blind_match_and_always_inject_target_dir(self) -> None:
        """P0-6：彻底禁止 path_basename 误匹配跨仓库，且必注入指定工作目录。"""
        projects = [
            {"id": "p-a", "name": "app", "paths": ["/work/A/app"], "folders": []},
        ]
        res = dc.resolve_project("/work/B/app", projects)
        self.assertFalse(res["matched"])
        self.assertEqual(res["matched_by"], "outside-of-project")
        self.assertIsNone(res["project"])
        self.assertTrue(res["target_path"].endswith("/work/B/app"))

        prompt = dc.build_handoff_prompt({"prompt": "修复登录"}, res)
        self.assertIn("- 指定工作目录：", prompt)
        self.assertIn("/work/B/app", prompt)

    def test_24_duplicate_project_name_conflict_detected(self) -> None:
        """P1-8：同名项目冲突绝不静默选第一个，返回 conflict=True 与候选列表。"""
        projects = [
            {"id": "p-1", "name": "api", "paths": ["/work/clientA/api"], "folders": []},
            {"id": "p-2", "name": "api", "paths": ["/work/clientB/api"], "folders": []},
        ]
        res = dc.resolve_project("api", projects)
        self.assertFalse(res["matched"])
        self.assertEqual(res["matched_by"], "ambiguous_name")
        self.assertTrue(res.get("conflict"))
        self.assertEqual(len(res["candidates"]), 2)

    def test_25_uri_decoding_spaces_unicode_and_uppercase_scheme(self) -> None:
        """P1-8：FILE:// 大写协议头 + 空格与中文 URI 编码正确解码。"""
        uri = "FILE:///Users/me/My%20Project/%E4%B8%AD%E6%96%87"
        with mock.patch.object(dc, "_is_windows_mode", return_value=False):
            path = dc.uri_to_path(uri)
        self.assertTrue(path.endswith("/Users/me/My Project/中文"))

    def test_26_windows_uri_and_forward_slash_path(self) -> None:
        """P1-8：mock os.name='nt' 解析 file:///C:/Users/dev/repo 与 C:/Users/dev/repo。"""
        with mock.patch.object(os, "name", "nt"):
            p1 = dc.uri_to_path("file:///C:/Users/dev/repo")
            self.assertEqual(p1, r"C:\Users\dev\repo")
            self.assertFalse(p1.startswith("/"))
            self.assertTrue(dc.looks_like_path("C:/Users/dev/repo"))
            projects = [{"id": "win-1", "name": "repo", "paths": [r"C:\Users\dev\repo"], "folders": []}]
            res = dc.resolve_project("C:/Users/dev/repo/sub", projects)
            self.assertTrue(res["matched"])
            self.assertEqual(res["matched_by"], "parent_project_path")

    def test_27_macos_symlink_and_case_insensitive_matching(self) -> None:
        """P1-8：真实临时目录 + symlink + 大小写变体正确命中 exact_path / parent_project_path。"""
        with tempfile.TemporaryDirectory() as td:
            real_dir = Path(td) / "MyRepo"
            real_dir.mkdir()
            link_dir = Path(td) / "repo-link"
            link_dir.symlink_to(real_dir)

            norm_real = dc.uri_to_path(str(real_dir))
            projects = [{"id": "p-mac", "name": "MyRepo", "paths": [norm_real], "folders": []}]

            res_link = dc.resolve_project(str(link_dir), projects)
            self.assertTrue(res_link["matched"])
            self.assertEqual(res_link["matched_by"], "exact_path")

            # 大小写变体子目录（不存在的新目录）
            variant = str(Path(td) / "myrepo" / "NewSubDir")
            with mock.patch.object(dc, "_is_case_insensitive_fs", return_value=True):
                res_ci = dc.resolve_project(variant, projects)
            self.assertTrue(res_ci["matched"])
            self.assertEqual(res_ci["matched_by"], "parent_project_path")

    def test_28_null_project_name_defended(self) -> None:
        """P1-8：ReadProjects 返回 name: None 时 fetch_projects 不崩溃。"""
        with mock.patch.object(
            dc,
            "ls_rpc",
            side_effect=[
                {"projectIds": ["p1"]},
                {"projects": [{"id": "p1", "name": None, "projectResources": {"resources": []}}]},
            ],
        ):
            projs = dc.fetch_projects()
        self.assertEqual(len(projs), 1)
        self.assertEqual(projs[0]["name"], "")

class TestSpawnPersistenceAndSecurity(unittest.TestCase):
    """覆盖 audit-report 5.4（用例 29~32）+ 双向 Handoff / Worktree Git 只读核验。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.app_dir = Path(self.tmp.name)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_dir),
                "ANTIGRAVITY_CONVERSATION_ID": "parent-main",
                "ANTIGRAVITY_PROJECT_ID": "proj-cur",
                "ANTIGRAVITY_CSRF_TOKEN": "tok-123",
            },
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_29_empty_prompt_rejected_before_any_rpc(self) -> None:
        """P1-1：空白 prompt 必须在任何 CreateConversation 调用前拒绝。"""
        spec = json.dumps({"tasks": [{"target": "current", "prompt": "   "}]})
        create_mock = mock.Mock()
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO(spec)),
            mock.patch.object(sys, "stdout", out_buf),
            mock.patch.object(sys, "stderr", err_buf),
            mock.patch.object(dc, "fetch_projects", return_value=[]),
            mock.patch.object(dc, "conversation_rpc", create_mock),
        ):
            rc = dc.main(["spawn"])
        self.assertNotEqual(rc, 0)
        create_mock.assert_not_called()
        self.assertIn("prompt", err_buf.getvalue())

    def test_30_partial_failure_persists_created_and_tags_and_handoff(self) -> None:
        """P1-2 / P1-5 / P1-10：3 任务第 2 个失败 -> 第 1/3 落盘、退出码 2、默认 flash、注入不可变 tags 与 worktree 分支。"""
        spec = json.dumps(
            {
                "tasks": [
                    {
                        "target": "current",
                        "title": "[P0] 任务一",
                        "worktree": True,
                        "file_scope": ["a.py"],
                        "non_goals": ["不改 b.py"],
                        "verify_cmd": "pytest -q",
                        "objective_facts": ["a.py:10 抛出 KeyError"],
                        "prompt": "修复 a.py",
                    },
                    {"target": "current", "title": "任务二", "prompt": "会失败的任务"},
                    {"target": "current", "title": "任务三", "prompt": "正常任务三"},
                ]
            }
        )
        captured_bodies: list[dict] = []

        def fake_create(method: str, body: dict, **kwargs: object) -> dict:
            captured_bodies.append(body)
            if len(captured_bodies) == 2:
                raise dc.RpcError("rpc fail", status_code=500)
            return {"conversation": {"id": f"child-{len(captured_bodies)}"}}

        out_buf, err_buf = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO(spec)),
            mock.patch.object(sys, "stdout", out_buf),
            mock.patch.object(sys, "stderr", err_buf),
            mock.patch.object(dc, "fetch_projects", return_value=[]),
            mock.patch.object(dc, "conversation_rpc", side_effect=fake_create),
        ):
            rc = dc.main(["spawn", "--parent-id", "parent-main"])

        self.assertEqual(rc, 2)
        data = json.loads(out_buf.getvalue())
        self.assertEqual(data["created_count"], 2)
        self.assertEqual(data["failed_count"], 1)
        self.assertIn("watch_command", data)

        # 检查落盘仅包含已创建的 2 条
        tracked = dc.load_tracked_records("parent-main")
        self.assertEqual(len(tracked["batches"]), 1)
        self.assertEqual(len(tracked["batches"][0]["conversations"]), 2)

        # 检查第 1 个请求体：默认 model="flash"、不可变 tags、双向 handoff、worktree 护栏
        b1 = captured_bodies[0]
        self.assertEqual(b1["model"], "flash")
        self.assertIn("dispatched", b1["tags"])
        self.assertIn("suppress-followup-card", b1["tags"])
        self.assertIn("parent:parent-main", b1["tags"])
        self.assertTrue(any(t.startswith("batch:") for t in b1["tags"]))
        p1 = b1["prompt"][0]["text"]
        self.assertIn("a.py", p1)
        self.assertIn("git rev-parse --show-superproject-working-tree", p1)
        self.assertIn("git check-ignore -q .worktrees", p1)
        self.assertIn("handoff-result", p1)

    def test_31_concurrent_atomic_append_corrupt_backup_and_path_traversal(self) -> None:
        """P1-3：并发 10 次 append 零丢失且 batch_id 全唯一；损坏文件备份 .corrupt；拦截 ../../evil。"""
        # 路径穿越拦截
        with self.assertRaises(ValueError):
            dc.get_tracking_file("../../evil")
        with self.assertRaises(ValueError):
            dc.validate_safe_id("a..b", "parent_id")

        # 并发 10 线程写同一 parent_cid
        def worker(i: int) -> str:
            return dc.append_tracked_batch("parent-conc", [{"conversation_id": f"c-{i}"}])

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            batch_ids = list(ex.map(worker, range(10)))

        self.assertEqual(len(set(batch_ids)), 10)
        tracked = dc.load_tracked_records("parent-conc")
        self.assertEqual(len(tracked["batches"]), 10)

        # 损坏文件自动备份 .corrupt.<ts>
        tf = dc.get_tracking_file("parent-corrupt")
        tf.parent.mkdir(parents=True, exist_ok=True)
        tf.write_text("{broken json!!!", encoding="utf-8")
        dc.append_tracked_batch("parent-corrupt", [{"conversation_id": "c-new"}])
        backups = list(tf.parent.glob("parent-corrupt.json.corrupt.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(len(dc.load_tracked_records("parent-corrupt")["batches"]), 1)
        win_lock = mock.Mock(LK_NBLCK=2, LK_UNLCK=0)
        win_lock.locking.side_effect = OSError("lock busy")
        with (
            mock.patch.object(dc, "fcntl", None),
            mock.patch.object(dc, "msvcrt", win_lock),
            mock.patch.object(dc.time, "sleep") as sleep,
            self.assertRaisesRegex(OSError, "已取消写入"),
        ):
            with dc._tracked_file_lock(tf):
                self.fail("must not enter the write section without the lock")
        self.assertEqual(win_lock.locking.call_count, 5)
        self.assertTrue(all(call.args[1:] == (win_lock.LK_NBLCK, 1) for call in win_lock.locking.call_args_list))
        self.assertEqual(sleep.call_count, 4)

    def test_32_ls_address_sanitize_sandbox_403_markdown_escape_and_parent_id_hint(self) -> None:
        """P1-9 & P2-1：清洗 http:// 前缀、HTTP 403 沙箱诊断、Markdown 链接转义、--parent-id 文案。"""
        self.assertEqual(dc.sanitize_ls_address("http://localhost:5387/"), "localhost:5387")
        self.assertEqual(dc.sanitize_ls_address("HTTPS://127.0.0.1:9999"), "127.0.0.1:9999")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "https://[::1]:9999"}):
            with mock.patch.object(dc, "post_json") as post:
                dc.conversation_rpc("GetConversation", {})
                self.assertTrue(post.call_args.args[0].startswith("https://[::1]:9999/"))
        for address in ("example.test:5387", "https://localhost@example.test", "ftp://localhost", "https://localhost/rpc"):
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": address}):
                with mock.patch.object(dc.urllib.request, "build_opener") as build_opener:
                    with self.assertRaises(ValueError):
                        dc.conversation_rpc("GetConversation", {})
                    with self.assertRaises(ValueError):
                        session_start.fetch_conversation_metadata("cid", address=address, token="fixture")
                    build_opener.assert_not_called()
        opener = ls_transport.ls_opener("http://localhost:5387/healthz")
        handler = next(h for h in opener.handlers if isinstance(h, dc.urllib.request.HTTPRedirectHandler))
        self.assertIsNone(handler.redirect_request(None, None, 302, "redirect", {}, "https://example.test"))
        with mock.patch.object(ls_transport.socket, "create_connection") as dial:
            ls_transport._connect_loopback(("localhost", 5387))
            dial.assert_called_once_with(("127.0.0.1", 5387))

        err = dc._diagnose_http_error(403, "Port 5387 not allowed for HTTP", "http://localhost:5387/x", True)
        self.assertTrue(err.is_sandbox_blocked)
        self.assertIn("沙箱", str(err))

        link = dc.format_conversation_link("[P0] Fix (v2)\nLine2", "cid-x")
        self.assertEqual(link, r"[\[P0\] Fix (v2) Line2](conversation://cid-x)")

        # 无 cid 且无 parent 环境变量时，报错提示 --parent-id（不再提不存在的 --from-parent）
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": ""}):
            ns = argparse.Namespace(conversation_ids=[], parent_id=None, exclude=[], only_incomplete=False)
            with self.assertRaises(ValueError) as ctx:
                dc.collect_target_cids(ns)
            self.assertIn("--parent-id", str(ctx.exception))
            self.assertNotIn("--from-parent", str(ctx.exception))

    def test_worktree_git_readonly_inspection(self) -> None:
        """P1-10：真实临时 Git 仓库 + linked worktree 下核验 ahead_commits 与 dirty_count。"""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "t@example.com",
            }
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True, env=env)
            (repo / "README.md").write_text("init\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True, env=env)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, env=env)

            wt_dir = Path(td) / "wt-branch"
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "add", "-b", "ag-wt/b1-1", str(wt_dir)],
                check=True,
                capture_output=True,
                env=env,
            )
            (wt_dir / "fix.py").write_text("print(1)\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wt_dir), "add", "fix.py"], check=True, capture_output=True, env=env)
            subprocess.run(["git", "-C", str(wt_dir), "commit", "-m", "fix"], check=True, capture_output=True, env=env)
            (wt_dir / "dirty.txt").write_text("untracked\n", encoding="utf-8")

            info = dc.inspect_worktree_git(str(repo), "ag-wt/b1-1", "main")
            self.assertIsNotNone(info)
            assert info is not None
            self.assertTrue(info["branch_exists"])
            self.assertEqual(info["ahead_commits"], 1)
            self.assertEqual(info["dirty_count"], 1)

            # 非法分支名拦截（防 Git 参数注入）
            for bad_br in ["-evil", "feat..bar", "has space", "bad@{1}"]:
                with self.assertRaises(ValueError):
                    dc.validate_git_branch_name(bad_br)
                self.assertIsNone(dc.inspect_worktree_git(str(repo), bad_br, "main"))

class TestLifecycleCommands(unittest.TestCase):
    """覆盖 batches（含 --discover）、archive、doctor 子命令。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.app_dir = Path(self.tmp.name)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "ANTIGRAVITY_APP_DATA_DIR": str(self.app_dir),
                "ANTIGRAVITY_CONVERSATION_ID": "parent-ops",
                "ANTIGRAVITY_CSRF_TOKEN": "super-secret-token-value",
            },
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", out_buf), mock.patch.object(sys, "stderr", err_buf):
            rc = dc.main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_batches_local_and_discover(self) -> None:
        dc.append_tracked_batch("parent-ops", [{"conversation_id": "c1", "title": "T1"}], batch_id="b1")
        rc1, out1, _ = self._run_cli(["batches"])
        self.assertEqual(rc1, 0)
        d1 = json.loads(out1)
        self.assertEqual(d1["batch_count"], 1)

        fake_list = {
            "conversations": [
                _make_conv_response(
                    "c-remote",
                    "RUN_STATE_IDLE",
                    title="远端找回",
                    tags=["dispatched", "parent:parent-ops", "batch:b-lost"],
                )
            ]
        }
        with mock.patch.object(dc, "conversation_rpc", return_value=fake_list) as m_rpc:
            rc2, out2, _ = self._run_cli(["batches", "--discover"])
        self.assertEqual(rc2, 0)
        d2 = json.loads(out2)
        self.assertEqual(d2["count"], 1)
        self.assertEqual(d2["conversations"][0]["batch_id"], "b-lost")
        self.assertIn("parent:parent-ops", m_rpc.call_args[0][1]["tags"])

    def test_archive_only_completed_and_update_rpc(self) -> None:
        dc.append_tracked_batch(
            "parent-ops",
            [
                {"conversation_id": "c-done", "title": "Done", "last_phase": "completed"},
                {"conversation_id": "c-run", "title": "Run", "last_phase": "running"},
            ],
            batch_id="b-arch",
        )
        with mock.patch.object(dc, "conversation_rpc", return_value={}) as m_rpc:
            rc, out, _ = self._run_cli(["archive", "--batch-id", "b-arch", "--only-completed"])
        self.assertEqual(rc, 0)
        data = json.loads(out)
        statuses = {r["conversation_id"]: r["status"] for r in data["results"]}
        self.assertEqual(statuses["c-done"], "archived")
        self.assertEqual(statuses["c-run"], "skipped")
        m_rpc.assert_called_once_with(
            "UpdateConversation",
            {"conversationId": "c-done", "annotations": {"archived": True}},
        )

    def test_doctor_never_leaks_csrf_token(self) -> None:
        with (
            mock.patch.object(dc, "check_healthz", return_value={"ok": True, "status_code": 200}),
            mock.patch.object(dc, "fetch_projects", return_value=[{"id": "p1"}]),
            mock.patch.object(dc, "conversation_rpc", return_value={"conversations": []}),
        ):
            rc, out, _ = self._run_cli(["doctor"])
        self.assertEqual(rc, 0)
        self.assertNotIn("super-secret-token-value", out)
        rep = json.loads(out)
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["env"]["csrf_token_present"])

class TestSessionStartHook(unittest.TestCase):
    """覆盖插件根目录 hooks.json 驱动的 hooks/session_start.py。"""

    def test_inject_guard_when_suppress_tag_present(self) -> None:
        out = session_start.build_hook_output({"tags": ["dispatched", "suppress-followup-card"]})
        self.assertIn("injectSteps", out)
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("ask_question", msg)
        self.assertIn("suppress-followup-card", msg)
        self.assertIn("handoff-result", msg)

    def test_inject_guard_when_parent_conversation_id_present(self) -> None:
        out = session_start.build_hook_output({"tags": [], "parentConversationId": "parent-xyz"})
        self.assertIn("injectSteps", out)
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("parent-xyz", msg)
        self.assertIn("ask_question", msg)
        # 普通子代理 / swarm worker 绝不可被误注入 handoff-result 或“立即结束本轮”
        self.assertNotIn("handoff-result", msg)
        self.assertNotIn("立即结束本轮", msg)

    def test_noop_for_normal_top_level_conversation(self) -> None:
        out = session_start.build_hook_output({"tags": ["normal"], "parentConversationId": ""})
        self.assertEqual(out, {})

    def test_silent_empty_json_on_network_or_invalid_stdin_errors(self) -> None:
        # 网络异常静默返回 {} 且退出码 0
        out_buf = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO('{"conversationId": "cid-net-err"}')),
            mock.patch.object(sys, "stdout", out_buf),
            mock.patch.object(session_start, "fetch_conversation_metadata", side_effect=TimeoutError("timeout")),
        ):
            rc = session_start.main()
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out_buf.getvalue()), {})

        # 非法 stdin 静默返回 {} 且退出码 0
        out_buf2 = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", io.StringIO("not-json")),
            mock.patch.object(sys, "stdout", out_buf2),
        ):
            rc2 = session_start.main()
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(out_buf2.getvalue()), {})

class TestPluginManifestAndDocsContract(unittest.TestCase):
    """校验 plugin.json、hooks.json、rules/AGENTS.md 与 SKILL.md 符合官方规范与 v3.2.0 契约。"""

    OFFICIAL_PLUGIN_FIELDS = {
        "name",
        "description",
        "logo",
        "suggestedPrompts",
        "displayName",
        "version",
        "author",
        "homepage",
        "repository",
        "disabled",
    }

    def test_plugin_json_whitelist_and_version(self) -> None:
        manifest = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        unknown = set(manifest.keys()) - self.OFFICIAL_PLUGIN_FIELDS
        self.assertEqual(unknown, set(), f"plugin.json 包含非法顶层字段: {unknown}")
        self.assertEqual(manifest["name"], "suggested-replies")
        self.assertEqual(manifest["version"], "3.2.0")
        self.assertEqual(dc.VERSION, "3.2.0")
        self.assertEqual(len(manifest["suggestedPrompts"]), 3)
        self.assertTrue(all(isinstance(s, str) and s.strip() for s in manifest["suggestedPrompts"]))
        self.assertTrue((PLUGIN_ROOT / manifest["logo"]).is_file())

    def test_hooks_json_at_plugin_root_and_flat_session_start(self) -> None:
        hooks_path = PLUGIN_ROOT / "hooks.json"
        self.assertTrue(hooks_path.is_file())
        hooks_cfg = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("suggested-replies-session-guard", hooks_cfg)
        ss = hooks_cfg["suggested-replies-session-guard"]["SessionStart"]
        self.assertIsInstance(ss, list)
        self.assertEqual(len(ss), 1)
        handler = ss[0]
        self.assertEqual(handler["type"], "command")
        self.assertNotIn("matcher", handler)  # SessionStart 必须为 Flat 结构
        self.assertLessEqual(handler["timeout"], 5)
        self.assertTrue((PLUGIN_ROOT / "hooks" / "session_start.py").is_file())

    def test_rules_agents_md_key_clauses(self) -> None:
        text = (PLUGIN_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        for keyword in [
            "Allowlist-First",
            "Delivery Gap First",
            "Anti-Scope-Creep",
            "Goal Anchor",
            "Scoped Multi-Select",
            "Click Cooldown",
            "question",
            "is_multi_select: true",
            "/swarm",
            "agy -p",
            "RequestFeedback: true",
            "suppress-followup-card",
            "shouldFilterSuggestion",
            "Steering",
            "禁止给选项强加误导性的 `(Recommended) `",
        ]:
            self.assertIn(keyword, text, f"rules/AGENTS.md 缺少关键条款: {keyword}")
        for removed in [
            "Composable-First",
            "优先使用多选卡片",
        ]:
            self.assertNotIn(removed, text, f"rules/AGENTS.md 仍残留已废除条款: {removed}")

    def test_skill_md_key_clauses(self) -> None:
        text = (PLUGIN_ROOT / "skills" / "dispatch-conversations" / "SKILL.md").read_text(encoding="utf-8")
        for keyword in [
            "../../scripts/dispatch_conversations.py",
            "NotificationTimeoutSeconds: 300",
            "严禁 `kill` 原后台 `watch`",
            "HTTP 403",
            "DONE_WITH_CONCERNS",
            "NEEDS_CONTEXT",
            "BLOCKED",
            "--only-incomplete",
            "--exclude",
            "batches --discover",
            "archive",
            "doctor",
        ]:
            self.assertIn(keyword, text, f"SKILL.md 缺少关键条款: {keyword}")

if __name__ == "__main__":
    unittest.main()
