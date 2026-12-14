# Antigravity Suggested Replies（建议回复与跨项目对话派发 v3.2.0）

**简体中文** | [English](./README_EN.md)

[![CI](https://github.com/thedawn3/antigravity-suggested-replies/actions/workflows/ci.yml/badge.svg)](https://github.com/thedawn3/antigravity-suggested-replies/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/thedawn3/antigravity-suggested-replies?label=Release&color=2563eb)](https://github.com/thedawn3/antigravity-suggested-replies/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-16a34a.svg)](./LICENSE)
![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776ab.svg)

基于 **Google Antigravity** 官方插件体系的轻量原生插件（零常驻 MCP 进程、零非官方 DOM 注入、仅依赖 Python 3.9+ 标准库）：

1. **白名单触发、默认静默的原生建议卡片**：仅在前置决策/风险拍板与主线未闭环直接交付缺口（`Delivery Gap First`）两类高价值场景触发原生 `ask_question` 建议卡，纯只读问答与主线闭环后默认静默；内置目标锚定（`Goal Anchor`）、默认 2~3 项与反“顺手扩权”（`Anti-Scope-Creep`）、收紧多选（`Scoped Multi-Select`）与互斥红线、连续 2 轮纯点卡冷却（`Click Cooldown`）及 2 轮跳过退避，并保留完整 9 类静音白名单（子代理、`/swarm`、派发子对话、`agy -p`/自动化/`/goal`、计划审阅态、前置澄清、一次性问答完结等）。
2. **跨项目 / 本项目子对话并行派发 + 双向 Handoff & Worktree 护栏**：经用户授权后两阶段校验并批量拉起独立对话，杜绝 `path_basename` 跨错仓库与同名项目静默误选；支持 `file_scope` / `non_goals` / `verify_cmd` / `objective_facts`、自动分配唯一 `ag-wt/<batch_id>-<idx>` 分支与四态 `verdict`（`DONE` / `DONE_WITH_CONCERNS` / `NEEDS_CONTEXT` / `BLOCKED`）结构化回传，并做本地只读 Git 提交核验。
3. **插件级生命周期护栏与全站问答留痕**：
   - `SessionStart`（`hooks/session_start.py`）：`spawn` 写入不可变标签 `suppress-followup-card`，子对话/子代理启动时自动注入高优先级静音护栏，防止长上下文或 `/compact` 后误弹卡片阻塞回收。
   - **问答历史内联留痕 + 定时会话 `DENY_ALL` 自动降级**（`hooks/ask_question_history.py`）：全站捕获 `ask_question`（覆盖建议卡片、`/grill-me`、`/plan` 等），回答后自动注入零模型 Token 的内联 Markdown 卡片（完整展示原问题、全部选项勾选态与自定义输入，跳过/取消静默不刷屏）；当检测到定时任务/Agent API 会话因 `AUTO_INTERACTION_BEHAVIOR_DENY_ALL` 毫秒级拒弹时，自动降级为内联编号选项清单并阻止模型误报“已取消”。
   - **`Stop` Hook 纯 Tier 1 漏弹自愈与零误报防线**（`hooks/ask_question_guard.py`）：已彻底移除 Tier 2 强推逻辑，仅拦截正文末尾明确写出勾选引语却漏调 `ask_question` 的 Tier 1 场景；采用 32KB 头部 + 尾部双段扫描识别超长派发子对话与非 `USER_EXPLICIT` 子代理，结合本地 `DENY_ALL` 历史记忆快筛与连续 2 轮纯点卡冷却阀，杜绝非主会话与自动化误报。
4. **高容错后台 `watch` 与全生命周期运维**：增量解析大 `transcript.jsonl`、严格按最新 `USER_INPUT` 防跨轮串味、完整识别 `ERROR_MESSAGE` 与并行 `ask_question`、三元组防抖 + 启动宽限/停滞检测 + 404/瞬时网络故障隔离，提供 `status` / `watch` / `batches`（含 `--discover`） / `archive` / `doctor` 全套子命令。

---

## 安装方式

将本仓库克隆到 Antigravity 全局插件目录即可自动热加载，无需重启客户端：

```bash
git clone https://github.com/thedawn3/antigravity-suggested-replies.git ~/.gemini/config/plugins/suggested-replies
```

如需本地源码开发调试，也可采用软链接方式安装：

```bash
ln -s /path/to/antigravity-suggested-replies ~/.gemini/config/plugins/suggested-replies
```

启用与开关：

- **UI 管理页**：在 Antigravity **Customizations / Plugins** 中确认启用 **建议回复与对话派发（suggested-replies）**，支持随时实时开关或卸载。
- **CLI 快捷命令**：
  ```bash
  agy plugin enable suggested-replies
  agy plugin disable suggested-replies
  ```

---

## 运行要求与跨端边界

- **Python 版本**：需要 **Python 3.9+**（零第三方依赖）。
- **交互能力边界**：
  - **Antigravity App / IDE / 交互式 `agy`**：完整支持原生 `ask_question` 卡片与子对话派发监听。
  - **非交互与自动化环境（`agy -p` / `--print`、`/schedule`、`/automation`、`/swarm`）**：规则自动静默不弹卡片，避免阻塞或污染输出。
- **跨平台路径**：支持 macOS（APFS 大小写回退 + symlink 解析）、Linux 与 Windows（`file:///C:/...` URI 与 `C:/...` 正斜杠路径）；支持通过 `ANTIGRAVITY_APP_DATA_DIR` 指定数据目录（缺省回退 `~/.gemini/antigravity`）。
  当前 CI 仅在 Linux 和 macOS 上运行，尚未验证 Windows 原生行为。

---

## 目录结构

- `plugin.json`：插件清单（v3.2.0，严格遵循官方白名单字段）
- `hooks.json` + `hooks/session_start.py`：插件级 `SessionStart` 防误触护栏（超时 5s，异常静默降级 `{}`）
- `hooks/ask_question_history.py`：`PostToolUse` + `PostInvocation`/`PreInvocation` 问答历史内联留痕（`metadata.user_markdown` 零模型 Token）与定时会话 `DENY_ALL` 编号降级 Hook（支持 `SUGGESTED_REPLIES_DISABLE_ASK_HISTORY=1` 禁用）
- `hooks/ask_question_guard.py`：`Stop` Hook 纯 Tier 1 漏弹自愈守卫（头尾双段扫描 + 本地 `DENY_ALL` 快筛 + 2 轮纯点卡冷却，支持 `SUGGESTED_REPLIES_DISABLE_STOP_GUARD=1` 禁用）
- `rules/AGENTS.md`：始终生效的白名单触发、默认静默、目标锚定、反“顺手扩权”、收紧多选、2 轮冷却/退避与派发授权规则
- `skills/dispatch-conversations/SKILL.md`：跨项目派发、并行独立性门禁、后台 `watch` 唤醒与四态验收手册
- `scripts/ls_transport.py`：本机 Language Server 专用回环传输层（强制 HTTP(S) 回环地址校验、禁用代理与 30x 重定向、直拨回环防 DNS Rebinding）
- `scripts/dispatch_conversations.py`：零依赖 Python 3.9+ 工具（`list-projects`、`resolve`、`spawn`、`status`、`watch`、`batches`、`archive`、`doctor`）
- `scripts/audit_capsule_metrics.py`：零依赖、严格 PII-Free 的本地胶囊健康度与指标审计 CLI（聚合统计弹卡密度、多选全选率、互斥违规、连续点卡链与 Stop Guard 误报率）
- `tests/test_dispatch_conversations.py` + `tests/test_ask_question_hooks.py` + `tests/test_audit_capsule_metrics.py`：零依赖 `unittest` 自动化回归测试套件

---

## 常用命令

```bash
SCRIPT=~/.gemini/config/plugins/suggested-replies/scripts/dispatch_conversations.py

# 一键环境与本机 LS 连通性自检
python3 "$SCRIPT" doctor --format table

# 查看左侧已注册项目与本地路径映射
python3 "$SCRIPT" list-projects --format table

# 查看本对话最近派发批次的实时进度、结构化回传与 Worktree Git 核验
python3 "$SCRIPT" status

# 后台监听本对话最近派发批次（支持 --only-incomplete 与 --exclude 续监）
python3 "$SCRIPT" watch

# 查看历史派发批次，或从本机 LS 反向找回丢失追踪记录的派发子对话
python3 "$SCRIPT" batches
python3 "$SCRIPT" batches --discover

# 安全归档已完成的派发子对话（保留 transcript）
python3 "$SCRIPT" archive --only-completed

# 审计近期胶囊健康度指标（默认 7 天，严格零 PII，支持 --days / --since / --format json）
python3 ~/.gemini/config/plugins/suggested-replies/scripts/audit_capsule_metrics.py --days 14 --format table

# 运行零依赖自动化单元测试套件
python3 -m unittest discover -s ~/.gemini/config/plugins/suggested-replies/tests -v
```

---

## 隐私与安全说明

- 本插件**不收集、不上传任何遥测数据**，所有会话和项目读写 RPC 均经 `scripts/ls_transport.py` 强制校验为本机 HTTP(S) 回环地址（`localhost` / `127.x` / `::1`），显式禁用系统代理与 30x 重定向，防止环境变量篡改导致 `ANTIGRAVITY_CSRF_TOKEN` 泄露。
- `tracked/` 追踪文件对 `parent_cid` / `conversation_id` 实施严格正则白名单校验（拒绝 `..` 路径穿越），并通过跨进程互斥锁（取不到锁时拒绝无锁写入）+ 临时文件 `fsync` + `os.replace` 原子写落盘，遇到损坏 JSON 先备份再重建，不静默清空历史记录；追踪写入失败时仍完整输出已创建子对话链接与 `tracking_error`。
- 路径路由仅接受精确路径与父项目路径匹配，已彻底移除高危的 `path_basename` 盲匹配，防止跨错同名仓库修改代码；`worktree_branch` 严格校验合法 Git 分支名以防参数注入。

## License

[MIT](./LICENSE)
