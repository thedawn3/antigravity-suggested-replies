# Antigravity Suggested Replies & Cross-Project Dispatcher (v3.2.0)

[简体中文](./README.md) | **English**

[![CI](https://github.com/thedawn3/antigravity-suggested-replies/actions/workflows/ci.yml/badge.svg)](https://github.com/thedawn3/antigravity-suggested-replies/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/thedawn3/antigravity-suggested-replies?label=Release&color=2563eb)](https://github.com/thedawn3/antigravity-suggested-replies/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-16a34a.svg)](./LICENSE)
![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776ab.svg)

A lightweight, official-spec plugin for **Google Antigravity** (zero background MCP daemons, zero unofficial DOM injection, pure Python 3.9+ standard library):

1. **Allowlist-First, Silence-by-Default Native Suggestion Cards**: Actively invokes native `ask_question` cards only in two high-value scenarios—upfront decisions/high-impact confirmations and unclosed mainline delivery gaps (`Delivery Gap First`)—staying silent on read-only lookups and already closed turns. Enforces Goal Anchor titles, 2–3 focused options, strict Anti-Scope-Creep guardrails, Scoped Multi-Select with mutual-exclusivity checks, a 2-turn pure-click Click Cooldown plus 2-turn skip backoff, and the full 9-category silence allowlist (subagents, `/swarm`, dispatched child conversations, `agy -p` / automations / `/goal`, plan review artifacts, upfront clarifications, and clean one-off lookups).
2. **Cross-Project & Worktree Parallel Dispatch + Bidirectional Handoff**: With explicit user authorization, validates and spawns independent conversations directly under target sidebar projects (or the current project) without `path_basename` cross-repo misrouting or silent duplicate-name collisions. Supports structured `file_scope` / `non_goals` / `verify_cmd` / `objective_facts`, unique `ag-wt/<batch_id>-<idx>` Git worktree guardrails, four-state `verdict` (`DONE` / `DONE_WITH_CONCERNS` / `NEEDS_CONTEXT` / `BLOCKED`) parsing, and read-only Git commit verification.
3. **Plugin-Level Lifecycle Guardrails & Inline Q&A History**:
   - `SessionStart` (`hooks/session_start.py`): `spawn` attaches immutable `suppress-followup-card` tags to inject high-priority suppression instructions at session start—preventing dispatched child conversations or subagents/swarm workers from blocking parent collection after long runs or `/compact`.
   - **Inline `ask_question` History & `DENY_ALL` Graceful Downgrade** (`hooks/ask_question_history.py`): Captures every `ask_question` across the app (suggestion cards, `/grill-me`, `/plan`, etc.) and persists a zero-model-token inline Markdown card (`metadata.user_markdown`) showing the original question, all options with checked/unchecked states, and custom write-in input (silent on skip/cancel). When automation-originated (`CORTEX_TRAJECTORY_SOURCE_AGENT_API`) sessions auto-reject `ask_question` via `AUTO_INTERACTION_BEHAVIOR_DENY_ALL`, automatically renders a numbered inline fallback list and stops the model from falsely apologizing for user cancellation.
   - **`Stop` Hook Tier-1-Only Recovery & Zero-False-Positive Guard** (`hooks/ask_question_guard.py`): Removes aggressive Tier 2 forced prompts and recovers only Tier 1 missed calls where the reply tail explicitly invites selecting options; combines 32KB head + tail scanning for long dispatched/subagent transcripts, local `DENY_ALL` history fast-filtering, and a 2-turn pure-click cooldown to prevent false positives on non-main and automated sessions.
4. **Resilient Background `watch` & Full Lifecycle CLI**: Incremental parsing for large `transcript.jsonl` files, strict latest-`USER_INPUT` turn isolation, accurate `ERROR_MESSAGE` and parallel `ask_question` detection, triplet debouncing, startup grace / stall detection, single-conversation 404 & transient network fault isolation, plus `list-projects`, `resolve`, `spawn`, `status`, `watch`, `batches` (`--discover`), `archive`, and `doctor` commands.

---

## Installation

Clone this repository directly into Antigravity's global plugins directory for live hot-reload (no restart required):

```bash
git clone https://github.com/thedawn3/antigravity-suggested-replies.git ~/.gemini/config/plugins/suggested-replies
```

Or symlink your local checkout for active development:

```bash
ln -s /path/to/antigravity-suggested-replies ~/.gemini/config/plugins/suggested-replies
```

Enable or toggle:

- **UI**: Open **Customizations / Plugins** in Antigravity and toggle **建议回复与对话派发 (`suggested-replies`)** live.
- **CLI**:
  ```bash
  agy plugin enable suggested-replies
  agy plugin disable suggested-replies
  ```

---

## Requirements & Surface Boundaries

- **Python**: Requires **Python 3.9+** (zero third-party dependencies).
- **Surface Support**:
  - **Antigravity App / IDE / interactive `agy`**: Full support for native `ask_question` suggestion cards and cross-project conversation dispatching & tracking.
  - **Non-interactive / unattended runs (`agy -p` / `--print`, `/schedule`, `/automation`, `/swarm`)**: Automatically silenced by rules to avoid blocking or polluting output.
- **Cross-Platform Paths**: Supports macOS (APFS case-insensitive fallback + symlink resolution), Linux, and Windows (`file:///C:/...` URIs and `C:/...` forward-slash paths), with `ANTIGRAVITY_APP_DATA_DIR` override support (defaults to `~/.gemini/antigravity`). Note: CI currently runs on Linux and macOS; native Windows behavior is covered via mocked unit tests only.

---

## Repository Layout

- `plugin.json`: Plugin manifest (v3.2.0, strictly adhering to official top-level fields)
- `hooks.json` + `hooks/session_start.py`: Plugin-level `SessionStart` suppression guardrail (5s timeout, fails open to `{}` on error)
- `hooks/ask_question_history.py`: `PostToolUse` + `PostInvocation`/`PreInvocation` hook for inline Q&A history (`metadata.user_markdown`, zero model tokens) and automation `DENY_ALL` numbered fallback (opt-out via `SUGGESTED_REPLIES_DISABLE_ASK_HISTORY=1`)
- `hooks/ask_question_guard.py`: Tier-1-only `Stop` hook for missed-card recovery with head+tail scanning, local `DENY_ALL` fast-filtering, and 2-turn pure-click cooldown (opt-out via `SUGGESTED_REPLIES_DISABLE_STOP_GUARD=1`)
- `rules/AGENTS.md`: Always-on Allowlist-First trigger rules, Goal Anchor & Anti-Scope-Creep standards, Scoped Multi-Select guardrails, 2-turn Click Cooldown / skip backoff, and dispatch authorization gates
- `skills/dispatch-conversations/SKILL.md`: Cross-project dispatch playbook, parallel independence gate, background `watch` handling, and four-state review workflow
- `scripts/ls_transport.py`: Loopback-only HTTP(S) transport for the local Language Server (strict loopback host validation, no proxy, no 30x redirects, direct loopback dialing against DNS rebinding)
- `scripts/dispatch_conversations.py`: Zero-dependency Python 3.9+ CLI (`list-projects`, `resolve`, `spawn`, `status`, `watch`, `batches`, `archive`, `doctor`)
- `scripts/audit_capsule_metrics.py`: Zero-dependency, strictly PII-free local capsule metrics auditor (aggregates emission density, multi-select all-checked rate, exclusive-hint violations, click chains, and Stop Guard false-positive rate)
- `tests/test_dispatch_conversations.py` + `tests/test_ask_question_hooks.py` + `tests/test_audit_capsule_metrics.py`: Zero-dependency `unittest` regression suite

---

## Common Commands

```bash
SCRIPT=~/.gemini/config/plugins/suggested-replies/scripts/dispatch_conversations.py

# Environment & local Language Server health check
python3 "$SCRIPT" doctor --format table

# List registered sidebar projects and their local directories
python3 "$SCRIPT" list-projects --format table

# Inspect latest dispatched batch progress, structured handoff results & worktree Git status
python3 "$SCRIPT" status

# Watch latest dispatched batch until completion (supports --only-incomplete & --exclude)
python3 "$SCRIPT" watch

# Inspect historical batches or rediscover dispatched conversations from local LS tags
python3 "$SCRIPT" batches
python3 "$SCRIPT" batches --discover

# Safely archive completed dispatched conversations (preserves transcripts)
python3 "$SCRIPT" archive --only-completed

# Audit recent capsule health metrics (strictly PII-free; supports --days / --since / --format json)
python3 ~/.gemini/config/plugins/suggested-replies/scripts/audit_capsule_metrics.py --days 14 --format table

# Run zero-dependency regression test suite
python3 -m unittest discover -s ~/.gemini/config/plugins/suggested-replies/tests -v
```

---

## Privacy & Security

- **No telemetry**: This plugin collects or uploads nothing. All Language Server RPCs pass through `scripts/ls_transport.py`, which strictly enforces HTTP(S) loopback targets (`localhost`, `127.x`, `::1`), bypasses system proxies, and disables 30x redirects to prevent `ANTIGRAVITY_CSRF_TOKEN` leakage.
- **Safe tracking persistence**: `tracked/` paths enforce a strict regex allowlist on `parent_cid` / `conversation_id` (blocking `..` traversal) and require an exclusive cross-process file lock before atomic temp-file + `fsync` + `os.replace` writes. Corrupt JSON files are backed up before recovery; if tracking persistence fails after creation, already-created conversation links are still printed with `tracking_error`.
- **Safe routing & Git guards**: Path resolution allows only exact or parent-project matches (no blind `path_basename` fallback to unrelated repos), and `worktree_branch` is strictly validated against illegal Git ref / flag injection patterns.

## License

[MIT](./LICENSE)
