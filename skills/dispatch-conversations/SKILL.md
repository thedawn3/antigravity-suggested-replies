---
name: dispatch-conversations
description: 经用户授权后，从当前对话批量拉起一个或多个独立对话（目标为其他项目/文件夹时直接在左侧对应项目下创建，目标为当前项目时拉起独立对话并可选带 git worktree 隔离修复），在当前对话展示可点击的 conversation:// 跳转链接，并通过高容错后台 watch 持续监听完成状态、四态回收验收与自动唤醒推进。
---

# 跨项目与子对话批量派发及持续追踪指南（v3.0）

本技能配合本插件自带的零依赖脚本 `dispatch_conversations.py` 使用，实现**「并行独立性门禁 → 卡片授权 → 双向 Handoff / Worktree 隔离拉起 → 可点击跳转 → 高容错后台 `watch` 监听 → 四态回收验收与续监」**完整闭环。

## 0. 脚本定位与沙箱说明

- **脚本定位（避免硬编码路径失效）**：优先从本技能目录相对定位 `../../scripts/dispatch_conversations.py`（全局安装默认路径为 `~/.gemini/config/plugins/suggested-replies/scripts/dispatch_conversations.py`；若通过工作区 `.agents/plugins/` 或 Marketplace 数字目录安装，以本技能文件所在目录向上两级的 `scripts/dispatch_conversations.py` 为准）。下文用 `SCRIPT` 代指该路径。
- **首次排查 / 环境自检**：如遇连接或权限异常，先跑一次自检：
  ```bash
  python3 "$SCRIPT" doctor --format table
  ```
- **终端沙箱 HTTP 403 处置**：脚本所有 RPC 均直连本机 `ANTIGRAVITY_LS_ADDRESS`（绕过系统代理）。若终端沙箱拦截了本地端口访问（报错含 `HTTP 403` / `Port ... not allowed for HTTP` / `sandbox_blocked: true`），**仅对该命令退出沙箱重试**（可能需要用户确认批准沙箱外执行）。

## 1. 选型与并行独立性门禁

| 场景 | 推荐方式 | 效果 |
| :--- | :--- | :--- |
| 目标在**其他项目 / 其他文件夹**，需在左侧对应项目栏出现、可点击跳转并由本对话追踪完成 | `spawn` + 后台 `watch` | 直接在目标项目下拉起独立对话；未注册目录自动归入外部会话并在首句注入指定工作目录（绝不按 basename 跨错仓库） |
| 目标在**当前项目**，需作为独立并行修复对话留在左侧本项目栏并隔离修改 | `spawn`（`target: "current"`, `worktree: true`）+ 后台 `watch` | 自动分配唯一 `ag-wt/<batch_id>-<idx>` 分支并注入 Worktree 安全护栏 |
| 仅需本对话内轻量临时子代理、无需在左侧栏留痕 | `invoke_subagent(Workspace="share", ...)` | 作为内置子代理运行 |

**并行独立性门禁（派发前必查）**：
- **不适用并行派发**：多个问题共享同一根因（修 A 会改变 B）、强依赖全局单一状态，或会修改同一组文件且未启用独立 worktree。
- **强制隔离规则**：同仓库多个写代码任务并行时，**必须开启 `worktree: true`**（脚本会为每个任务自动分配唯一分支名 `ag-wt/<batch_id>-<idx>`，防主工作区并发竞态）；否则改为串行。

## 2. 派发与持续追踪标准流程（四步闭环）

### 步骤 1：确认用户授权并构造双向 Handoff 规格
- **严格授权门禁**：严禁未经用户点选卡片或明确口头指示擅自拉起外部对话。
- **模型选择**：`model` 缺省对齐官方默认 `"flash"`；可选 `"flash_lite"`、`"flash"`、`"pro"` 或具体模型 ID（重型深度排障/重构再按需显式指定 `"pro"`）。
- **去程 Handoff 结构化字段**（均可选，强烈建议在代码修复任务中填全）：
  - `prompt`（必填，非空）：核心目标、精确文件路径/符号/行号与上下文；
  - `objective_facts`（string / string[]）：客观观察到的报错或事实（与待验证假设分离，避免子对话确认偏误）；
  - `file_scope`（string / string[]）：允许修改的文件/模块边界；
  - `non_goals`（string / string[]）：明确禁止触碰的范围；
  - `verify_cmd`（string / string[]）：子对话完成后必跑的验收命令；
  - `worktree`（bool）与可选 `worktree_branch`（string）：开启后会注入 Submodule 排除、`.gitignore` 校验及**严禁删除含新增 commit 分支**红线。
- **双重防误触抑制**：`spawn` 默认注入不可变 `tags`（`["dispatched", "suppress-followup-card", "parent:<parent_cid>", "batch:<batch_id>"]`），配合插件根目录 `hooks.json` 的 `SessionStart` 护栏 + 首句收尾约束，长对话或 `/compact` 后也不会误弹 `ask_question` 建议卡片。

### 步骤 2：两阶段批量拉起对话（自动原子落盘）
```bash
python3 "$SCRIPT" spawn <<'JSON'
{
  "tasks": [
    {
      "target": "/abs/path/to/repo-a",
      "title": "深度排查结账重试逻辑",
      "model": "pro",
      "worktree": true,
      "objective_facts": ["checkout.py:142 在超时后重试未携带 idempotency_key"],
      "file_scope": ["src/checkout.py", "tests/test_checkout.py"],
      "non_goals": ["不改动支付网关 SDK 版本"],
      "verify_cmd": "pytest tests/test_checkout.py -q",
      "prompt": "请排查并修复结账超时重试缺失幂等键的问题，补齐边界单测。"
    },
    {
      "target": "current",
      "title": "巡检权限边界与错误码映射",
      "model": "flash",
      "worktree": true,
      "prompt": "请核查当前项目权限中间件的错误码映射，如有遗漏在独立 worktree 中修复并跑单测。"
    }
  ]
}
JSON
```
- `spawn` 先做全量前置校验（空 `prompt`、同名项目冲突在创建前即拦截），再逐任务异常隔离创建；即使中途部分失败，已创建会话也必落盘到 `tracked/<parent_cid>.json` 并输出 `shlex.quote` 转义后的安全 `watch_command`。

### 步骤 3：启动后台 `watch` 监听并立即输出可点击跳转表
1. **立刻用后台 `run_command` 启动监听**（`WaitMsBeforeAsync: 1000`，`NotificationTimeoutSeconds: 300`，**不要**设置 `IsDaemon: true`）：
   ```bash
   python3 "$SCRIPT" watch --batch-id <batch_id>
   ```
   （或直接执行 `spawn` 返回的 `watch_command`；默认 `--interval 3 --timeout 1800 --start-grace 60 --stall-timeout 180 --settle-checks 2`。）
2. **立即在当前对话输出可点击跳转表格**，列出所有 `[标题](conversation://<id>)`、归属项目、分支/隔离模式，并告知「已启动后台追踪监听，全部完成后将自动唤醒继续推进」，随后**结束本轮等待反应式唤醒**（严禁手动 `sleep` 或轮询）。

### 步骤 4：收到通知或自动唤醒后的处置规范

#### 情况 A：收到 `NotificationTimeoutSeconds: 300`「后台任务仍在运行」通知（进程尚未退出）
- **正确做法**：调用一次 `python3 "$SCRIPT" status --batch-id <batch_id>`，向用户简明汇报各子对话当前 `phase`、`step_count` 与跳转链接。
- **红线**：只要子对话仍在正常推进，**严禁 `kill` 原后台 `watch`，也严禁再拉起第二个 `watch` 进程**；简要汇报后直接结束本轮，继续等待原 `watch` 进程退出！

#### 情况 B：后台 `watch` 进程退出并返回汇总 JSON
按 `exit_reason` 与每个子对话的 `structured_result.verdict` 分流处理：
- **`all_completed`**：所有子对话正常完成。按四步验收：
  1. 审阅各子对话 `structured_result`（`verdict`、`summary`、`changed_files`、`verification`）及 `worktree_git`（`ahead_commits`、`dirty_count`），如需完整细节再读取 `transcript_path`；
  2. 检查跨子对话文件冲突；
  3. 按四态分流：`DONE` 进入合并/整体验证；`DONE_WITH_CONCERNS` 重点复核疑虑点；`NEEDS_CONTEXT` 补充上下文；`BLOCKED` **严禁原样重试**，向用户呈现变更策略选项；
  4. 自动推进本对话原本的收尾或验收步骤，最后按 `rules/AGENTS.md` 给出下一轮决策卡片（如合并通过单测的 worktree 分支 / 逐个审 diff / 归档已完成子对话）。
- **`completed_with_errors` / `all_errored`**：先汇总已完成子对话成果，再列出出错项（`errored` / `not_found` / `cancelled`）的 `last_error` 与链接，交由用户决定重试或跳过。
- **`waiting_user` / `stalled`**：
  - **防止队头阻塞**：同步带回同批已完成子对话的成果！
  - 明确列出阻塞/停滞项的 `[标题](conversation://<id>)`、`waiting_reason` 与 `pending_approval_tools`（例如哪条 `run_command` 疑似待批），请用户点链接处理；
  - 用户处理或决定先跳过阻塞项后，直接使用 JSON 返回的 `resume_watch_command` 或 `resume_excluding_blocked_command` 续监：
    ```bash
    # 仅续监未完成项
    python3 "$SCRIPT" watch --batch-id <batch_id> --only-incomplete
    # 排除某个阻塞子对话，继续监听其余未完成项
    python3 "$SCRIPT" watch --batch-id <batch_id> --only-incomplete --exclude <blocked_cid>
    ```
- **`timeout` / `rpc_error`**：展示当前各子对话状态表与错误诊断，询问用户继续延长监听还是先就已完成部分推进。

## 3. 日常运维与生命周期子命令

```bash
# 查看当前对话最近批次实时进度、structured_result 与 worktree Git 核验
python3 "$SCRIPT" status

# 查看当前父对话所有历史派发批次及完成率
python3 "$SCRIPT" batches

# 若本地追踪文件丢失，通过 ListConversations(tags) 从本机 LS 反向找回派发子对话
python3 "$SCRIPT" batches --discover

# 安全归档已完成的派发批次（非破坏性，保留 transcript，清理左侧栏）
python3 "$SCRIPT" archive --batch-id <batch_id> --only-completed

# 一键环境与连通性自检
python3 "$SCRIPT" doctor --format table
```
