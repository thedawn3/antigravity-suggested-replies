#!/usr/bin/env python3
"""
Antigravity 跨项目 / 同项目对话批量派发与追踪监听工具（v3.1.0）。

功能：
1. list-projects：列出左侧栏已注册的非 sidecar 项目（id、name、目录路径）。
2. resolve：根据项目 ID、项目名或本地文件夹路径，自动匹配对应的左侧 projectId。
3. spawn：两阶段校验并批量调用 ConversationService/CreateConversation，
   在目标项目（或当前项目）下拉起独立对话，注入不可变 tags 与双向 Handoff / Worktree 护栏，
   原子落盘追踪记录并输出可点击的 conversation:// 链接。
4. status：一次性查询指定 conversationId（或本对话已派发会话）的实时状态、跳转链接、
   结构化 handoff-result 与 Worktree 本地只读 Git 核验信息。
5. watch：持续监听一批子对话直至全部进入终态（或出现需人工审批阻塞 / 停滞 / 超时），
   退出前回写快照并输出完整汇总 JSON 与续监命令，配合 Antigravity 后台任务反应式唤醒父对话。
6. batches：查看本对话历史派发批次，支持 --discover 通过 ListConversations 反向找回。
7. archive：通过 UpdateConversation 批量安全归档派发子对话（保留 transcript）。
8. doctor：一键自检运行环境、本机 LS /healthz、RPC 连通性、沙箱限制与插件文件健康状态。

所有网络调用均指向本机 ANTIGRAVITY_LS_ADDRESS（绕过代理），仅使用 Python 3.9+ 标准库。
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import ntpath
import nturl2path
import os
import posixpath
import re
import secrets
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ls_transport import ls_base_url, ls_opener

try:
    import fcntl
except ImportError:  # pragma: no cover - 非 POSIX 平台降级
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX 平台
    msvcrt = None  # type: ignore[assignment]


VERSION = "3.1.0"

# 严格 ID 白名单：仅允许字母数字开头，字符集 [A-Za-z0-9._-]，长度 1..128，且拒绝 ".."
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
WIN_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
INTERRUPTED_STREAM_RE = re.compile(r"^Error:\s*The stream was interrupted", re.IGNORECASE)
HANDOFF_BLOCK_RE = re.compile(
    r"```handoff-result\s*\r?\n(.*?)\r?\n```",
    re.DOTALL | re.IGNORECASE,
)

# 仅瞬时 HTTP 状态码允许指数退避重试
RETRYABLE_HTTP_STATUSES = {408, 429, 500, 502, 503, 504, 520, 522, 524, 529}
DEFAULT_RETRY_DELAYS = (0.5, 1.0, 2.0)

# 仅这 4 个相态为真正终态（严格移出 idle）
TERMINAL_PHASES = {"completed", "errored", "not_found", "cancelled"}

# 可能需要人工审批或易长时间阻塞的敏感工具名
APPROVAL_SENSITIVE_TOOLS = {
    "run_command",
    "write_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
}

# 允许的子任务四态结论
VALID_VERDICTS = {"DONE", "DONE_WITH_CONCERNS", "NEEDS_CONTEXT", "BLOCKED"}

# 缺省模型对齐官方 CreateConversation 默认值
DEFAULT_MODEL = "flash"


class RpcError(RuntimeError):
    """封装本机 Language Server / ConversationService RPC 错误与中文诊断信息。"""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        is_not_found: bool = False,
        is_sandbox_blocked: bool = False,
        is_auth_error: bool = False,
        diagnosis: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable
        self.is_not_found = is_not_found
        self.is_sandbox_blocked = is_sandbox_blocked
        self.is_auth_error = is_auth_error
        self.diagnosis = diagnosis or message


def sanitize_ls_address(raw: str) -> str:
    """返回已校验的主机与端口，供 doctor 展示。"""
    return urllib.parse.urlsplit(ls_base_url(raw)).netloc


def get_ls_config(require_token: bool = False) -> tuple[str, str]:
    """读取本机 Antigravity Language Server 地址与 CSRF Token。"""
    address = ls_base_url(os.environ.get("ANTIGRAVITY_LS_ADDRESS", ""))
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if require_token and not token:
        raise RpcError(
            "缺少环境变量 ANTIGRAVITY_CSRF_TOKEN，无法通过本机 Language Server 鉴权。"
            "请在 Antigravity 会话终端内运行，或先导出有效的 ANTIGRAVITY_CSRF_TOKEN。",
            is_auth_error=True,
            diagnosis="缺失 ANTIGRAVITY_CSRF_TOKEN",
        )
    return address, token


def get_app_data_dir() -> Path:
    """读取 Antigravity 数据根目录（含 brain/ 与 plugin_data/）。"""
    env_dir = os.environ.get("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".gemini" / "antigravity"


def validate_safe_id(raw_id: str, field_name: str = "id") -> str:
    """严格校验会话 ID / 批次 ID，防止路径穿越与非法文件名。"""
    val = (raw_id or "").strip()
    if not val or ".." in val or not SAFE_ID_RE.match(val):
        raise ValueError(
            f"非法的 {field_name}：{raw_id!r}（仅允许字母/数字开头，字符集 [A-Za-z0-9._-]，长度 1~128，且禁止 '..'）。"
        )
    return val


def get_tracking_dir() -> Path:
    """返回派发追踪记录存储目录。"""
    return get_app_data_dir() / "plugin_data" / "suggested-replies" / "tracked"


def get_tracking_file(parent_cid: str) -> Path:
    """返回指定父对话对应的追踪记录 JSON 路径（带路径穿越校验）。"""
    safe_id = validate_safe_id(parent_cid, "parent_id")
    tracked_dir = get_tracking_dir()
    candidate = tracked_dir / f"{safe_id}.json"
    # 二次防越界校验：解析后必须严格位于 tracked 目录之下
    resolved_dir = tracked_dir.resolve()
    resolved_file = candidate.resolve()
    try:
        resolved_file.relative_to(resolved_dir)
    except ValueError as exc:
        raise ValueError(f"非法的追踪文件路径（越界访问）: {parent_cid!r}") from exc
    return candidate


def escape_markdown_link_text(title: str) -> str:
    """转义 Markdown 链接文本中的方括号与换行符，避免破坏 [title](conversation://cid) 渲染。"""
    cleaned = re.sub(r"[\r\n]+", " ", (title or "").strip())
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = cleaned.replace("[", r"\[").replace("]", r"\]")
    return cleaned or "未命名对话"


def format_conversation_link(title: str, cid: str) -> str:
    """安全格式化可点击的 conversation:// Markdown 链接。"""
    safe_title = escape_markdown_link_text(title or cid)
    if not cid:
        return safe_title
    return f"[{safe_title}](conversation://{cid})"


def _diagnose_http_error(code: int, body: str, url: str, has_token: bool) -> RpcError:
    """将 HTTPError 转换为结构化 RpcError，区分 404 / 沙箱 403 / 缺失 Token / 可重试 5xx。"""
    body_clean = (body or "").strip()
    body_low = body_clean.lower()

    if code == 404:
        return RpcError(
            f"HTTP 404 未找到资源 ({url}): {body_clean[:300]}",
            status_code=404,
            retryable=False,
            is_not_found=True,
            diagnosis="目标会话或资源不存在（可能已被删除）",
        )

    if code == 403 and (
        "not allowed for http" in body_low
        or "port" in body_low and "not allowed" in body_low
        or "sandbox" in body_low
    ):
        return RpcError(
            f"HTTP 403 终端沙箱拦截了本机 Language Server 调用 ({url}): {body_clean[:300]}。"
            "请在终端沙箱外重新执行该命令（可能需要用户审批沙箱外运行）。",
            status_code=403,
            retryable=False,
            is_sandbox_blocked=True,
            diagnosis="终端沙箱拦截本机 LS HTTP 端口访问（HTTP 403），需在沙箱外重试",
        )

    if code in {401, 403} and not has_token:
        return RpcError(
            f"HTTP {code} 鉴权失败 ({url})：环境变量 ANTIGRAVITY_CSRF_TOKEN 为空。"
            "请在 Antigravity 会话终端内运行，或正确导出 ANTIGRAVITY_CSRF_TOKEN。",
            status_code=code,
            retryable=False,
            is_auth_error=True,
            diagnosis="缺失 ANTIGRAVITY_CSRF_TOKEN 导致鉴权失败",
        )

    retryable = code in RETRYABLE_HTTP_STATUSES
    return RpcError(
        f"HTTP {code} 调用 {url} 失败: {body_clean[:400]}",
        status_code=code,
        retryable=retryable,
        diagnosis=f"本机 LS 返回 HTTP {code}",
    )


def post_json(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    *,
    timeout: float = 15.0,
    max_retries: int = 3,
    retry_delays: tuple[float, ...] = DEFAULT_RETRY_DELAYS,
) -> dict[str, Any]:
    """发送 JSON POST 请求并解析响应（绕过系统代理，对瞬时故障做指数退避重试）。"""
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    opener = ls_opener(url)
    has_token = bool(
        headers.get("x-antigravity-csrf-token") or headers.get("x-codeium-csrf-token")
    )

    attempts = max(1, int(max_retries) + 1)
    last_exc: RpcError | None = None

    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                if not raw.strip():
                    return {}
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise RpcError(
                        f"本机 Language Server 返回了非法 JSON ({url}): {exc}",
                        retryable=True,
                        diagnosis="响应 JSON 解析失败（瞬时截断）",
                    ) from exc
                if isinstance(parsed, dict):
                    return parsed
                return {"data": parsed}
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except OSError:
                body = ""
            err = _diagnose_http_error(exc.code, body, url, has_token)
            last_exc = err
            if not err.retryable or attempt >= attempts - 1:
                raise err from exc
        except urllib.error.URLError as exc:
            reason_str = str(exc.reason or exc)
            refused = isinstance(exc.reason, ConnectionRefusedError) or "connection refused" in reason_str.lower()
            diag = (
                "本机 Language Server 未运行或端口不可达（Connection refused），"
                "请确认 Antigravity 正在运行并检查 http://<ANTIGRAVITY_LS_ADDRESS>/healthz"
                if refused
                else f"本机 Language Server 网络连接异常: {reason_str}"
            )
            err = RpcError(
                f"无法连接本机 Language Server ({url}): {reason_str}。{diag}",
                retryable=True,
                diagnosis=diag,
            )
            last_exc = err
            if attempt >= attempts - 1:
                raise err from exc
        except (
            TimeoutError,
            http.client.HTTPException,
            ConnectionError,
            OSError,
        ) as exc:
            err = RpcError(
                f"调用本机 Language Server 超时或连接中断 ({url}): {exc}",
                retryable=True,
                diagnosis=f"连接中断或超时: {exc}",
            )
            last_exc = err
            if attempt >= attempts - 1:
                raise err from exc
        except RpcError as exc:
            last_exc = exc
            if not exc.retryable or attempt >= attempts - 1:
                raise

        delay = retry_delays[min(attempt, len(retry_delays) - 1)] if retry_delays else 0.5
        if delay > 0:
            time.sleep(delay)

    assert last_exc is not None
    raise last_exc


def check_healthz(timeout: float = 3.0) -> dict[str, Any]:
    """探测本机 Language Server 的 /healthz 端点（绕过代理）。"""
    try:
        address, _ = get_ls_config(require_token=False)
    except ValueError:
        return {"ok": False, "error": "Language Server 地址必须是 HTTP(S) 回环地址。"}
    url = f"{address}/healthz"
    opener = ls_opener(url)
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace").strip()
            return {"ok": True, "url": url, "status_code": resp.status, "body": body[:200]}
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except OSError:
            body = ""
        err = _diagnose_http_error(exc.code, body, url, has_token=True)
        return {
            "ok": False,
            "url": url,
            "status_code": exc.code,
            "sandbox_blocked": err.is_sandbox_blocked,
            "error": str(err),
        }
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"ok": False, "url": url, "error": f"无法访问 /healthz: {exc}"}


def ls_rpc(method: str, payload: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
    """调用 exa.language_server_pb.LanguageServerService 的方法。"""
    address, token = get_ls_config(require_token=False)
    url = f"{address}/exa.language_server_pb.LanguageServerService/{method}"
    headers = {
        "Content-Type": "application/json",
        "x-codeium-csrf-token": token,
    }
    return post_json(url, payload, headers, timeout=timeout)


def conversation_rpc(
    method: str,
    payload: dict[str, Any],
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """调用 product.v1.ConversationService 的方法。"""
    address, token = get_ls_config(require_token=False)
    url = f"{address}/product.v1.ConversationService/{method}"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": token,
    }
    return post_json(url, payload, headers, timeout=timeout)


def _is_windows_mode() -> bool:
    """判断当前是否处于 Windows 路径语义（支持测试中 mock os.name='nt'）。"""
    return os.name == "nt"


def _is_case_insensitive_fs() -> bool:
    """判断当前平台是否默认使用大小写不敏感文件系统（macOS / Windows）。"""
    return _is_windows_mode() or sys.platform == "darwin"


def uri_to_path(uri: str) -> str:
    """将 file:// URI（不区分 scheme 大小写）或本地路径转为跨平台规范化绝对路径。"""
    raw = (uri or "").strip()
    if not raw:
        return ""

    win_mode = _is_windows_mode()

    if raw[:7].lower() == "file://":
        parsed = urllib.parse.urlparse(raw)
        # 兼容 Windows UNC 路径 file://server/share/...
        if win_mode:
            raw_path = parsed.path or ""
            if parsed.netloc and parsed.netloc.lower() != "localhost":
                unc_tail = urllib.parse.unquote(raw_path).replace("/", "\\")
                path_str = f"\\\\{parsed.netloc}{unc_tail}"
            else:
                path_str = nturl2path.url2pathname(raw_path)
            return ntpath.normpath(path_str)
        else:
            raw_path = parsed.path or ""
            # 某些跨端数据在 POSIX 下也可能出现 file://localhost/Users/...
            path_str = urllib.parse.unquote(raw_path)
    else:
        path_str = raw

    if win_mode:
        # 兼容 Windows 正斜杠输入，如 C:/Users/dev/repo
        expanded = os.path.expanduser(path_str)
        return ntpath.normpath(expanded.replace("/", "\\"))

    # POSIX（macOS / Linux）：先展开 ~，再尽量解析已存在的祖先 symlink
    expanded_path = Path(path_str).expanduser()
    try:
        if expanded_path.exists():
            return str(expanded_path.resolve())
        # 目标尚未创建时，向上寻找最近存在的祖先目录做 realpath，避免 /var -> /private/var 失配
        tail_parts: list[str] = []
        probe = expanded_path
        while not probe.exists() and probe != probe.parent:
            tail_parts.append(probe.name)
            probe = probe.parent
        base_resolved = probe.resolve()
        for part in reversed(tail_parts):
            base_resolved = base_resolved / part
        return str(base_resolved)
    except OSError:
        return posixpath.normpath(os.path.expanduser(path_str))


def normalize_path(path_str: str) -> str:
    """规范化用户输入的路径字符串或 file:// URI。"""
    if not path_str:
        return ""
    return uri_to_path(path_str)


def looks_like_path(raw_target: str) -> bool:
    """判断 target 字符串是否表示本地路径或 file:// URI（兼容 Windows 正斜杠与盘符）。"""
    s = (raw_target or "").strip()
    if not s:
        return False
    if s[:7].lower() == "file://":
        return True
    if s.startswith(("/", "~", "\\")):
        return True
    if WIN_DRIVE_PATH_RE.match(s):
        return True
    if "/" in s or "\\" in s or os.path.sep in s:
        return True
    return False


def _path_parts(path_str: str, *, case_insensitive: bool = False) -> tuple[str, ...]:
    """将路径切分为可比较的标准化段落，防止 /app 误匹配 /app2。"""
    if _is_windows_mode():
        norm = ntpath.normpath(path_str.replace("/", "\\"))
        drive, rest = ntpath.splitdrive(norm)
        parts = [p for p in rest.split("\\") if p]
        all_parts = ([drive] if drive else []) + parts
    else:
        norm = posixpath.normpath(path_str)
        parts = [p for p in norm.split("/") if p]
        all_parts = (["/"] if norm.startswith("/") else []) + parts
    if case_insensitive:
        return tuple(p.casefold() for p in all_parts)
    return tuple(all_parts)


def paths_equal(a: str, b: str, *, case_insensitive: bool = False) -> bool:
    """比较两个规范化路径是否等价。"""
    if not a or not b:
        return False
    return _path_parts(a, case_insensitive=case_insensitive) == _path_parts(
        b, case_insensitive=case_insensitive
    )


def is_subpath(child: str, parent: str, *, case_insensitive: bool = False) -> bool:
    """判断 child 是否等于或位于 parent 目录之下（支持大小写不敏感回退）。"""
    if not child or not parent:
        return False
    c_parts = _path_parts(child, case_insensitive=case_insensitive)
    p_parts = _path_parts(parent, case_insensitive=case_insensitive)
    if not p_parts or len(c_parts) < len(p_parts):
        return False
    return c_parts[: len(p_parts)] == p_parts


def fetch_projects(include_sidecars: bool = False) -> list[dict[str, Any]]:
    """拉取左侧所有已注册项目，并提取名称、路径列表及是否为 Git 项目。"""
    listed = ls_rpc("ListProjects", {})
    project_ids = listed.get("projectIds") or []
    if not project_ids:
        return []

    read_res = ls_rpc("ReadProjects", {"ids": project_ids})
    raw_projects = read_res.get("projects") or []

    results: list[dict[str, Any]] = []
    for proj in raw_projects:
        if not isinstance(proj, dict):
            continue
        pid = str(proj.get("id") or "").strip()
        if not pid:
            continue
        is_sidecar = bool(proj.get("sidecar"))
        if is_sidecar and not include_sidecars:
            continue
        if pid == "default-cli-project" and not include_sidecars:
            continue

        # 防御 name: null 导致 .lower() 空指针崩溃
        name = str(proj.get("name") or "").strip()

        resources = (proj.get("projectResources") or {}).get("resources") or []
        folders: list[dict[str, Any]] = []
        for res in resources:
            if not isinstance(res, dict):
                continue
            if "gitFolder" in res and isinstance(res["gitFolder"], dict):
                f_uri = str(res["gitFolder"].get("folderUri") or "")
                folders.append(
                    {
                        "path": uri_to_path(f_uri),
                        "uri": f_uri,
                        "is_git": True,
                        "default_branch": str(res["gitFolder"].get("defaultBranch") or ""),
                    }
                )
            elif "folderUri" in res:
                f_uri = str(res.get("folderUri") or "")
                folders.append(
                    {
                        "path": uri_to_path(f_uri),
                        "uri": f_uri,
                        "is_git": False,
                        "default_branch": "",
                    }
                )

        results.append(
            {
                "id": pid,
                "name": name,
                "folders": folders,
                "paths": [f["path"] for f in folders if f["path"]],
                "is_sidecar": is_sidecar,
            }
        )

    results.sort(key=lambda item: (item["name"].lower(), item["id"]))
    return results


def fetch_projects_safe(include_sidecars: bool = True) -> dict[str, str]:
    """容错拉取 projectId -> name 映射，失败时降级为空映射而不阻断 status/watch。"""
    try:
        projects = fetch_projects(include_sidecars=include_sidecars)
        return {p["id"]: (p["name"] or p["id"]) for p in projects}
    except Exception:
        return {}


def resolve_project(
    target: str,
    projects: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    将 target（'current' / projectId / 本地路径 / 项目名）解析为目标项目信息。

    安全红线：
    - 彻底禁止 path_basename 盲匹配：明确路径输入仅认 exact_path 或 parent_project_path，
      否则回落 outside-of-project 并在首句显式注入 target_path，避免跨仓误改代码；
    - exact_name 与 partial_name 均要求唯一命中；多项同名时返回 conflict=True 与候选列表。
    """
    raw_target = (target or "").strip()
    current_pid = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

    # 1. 当前项目
    if not raw_target or raw_target.lower() in {"current", "self", "."}:
        if current_pid and current_pid != "outside-of-project":
            for proj in projects:
                if proj["id"] == current_pid:
                    return {
                        "matched": True,
                        "matched_by": "current_project_env",
                        "project": proj,
                        "target_path": proj["paths"][0] if proj.get("paths") else "",
                    }
            return {
                "matched": True,
                "matched_by": "current_project_env_raw",
                "project": {"id": current_pid, "name": current_pid, "paths": [], "folders": []},
                "target_path": "",
            }
        return {
            "matched": False,
            "matched_by": "outside-of-project",
            "project": None,
            "target_path": "",
            "note": "当前会话不属于任何左侧项目，将作为独立对话创建。",
        }

    # 2. 精确匹配 projectId
    for proj in projects:
        if proj["id"] == raw_target:
            return {
                "matched": True,
                "matched_by": "project_id",
                "project": proj,
                "target_path": proj["paths"][0] if proj.get("paths") else "",
            }

    # 3. 路径匹配（识别绝对路径、~ 路径、Windows 盘符/正斜杠路径或 file:// URI）
    if looks_like_path(raw_target):
        norm = normalize_path(raw_target)
        allow_ci = _is_case_insensitive_fs()

        # 3a. 精确路径匹配（先区分大小写，再在 macOS/Windows 回退大小写不敏感）
        for ci in ([False, True] if allow_ci else [False]):
            for proj in projects:
                for p in proj.get("paths") or []:
                    if paths_equal(norm, p, case_insensitive=ci):
                        return {
                            "matched": True,
                            "matched_by": "exact_path",
                            "project": proj,
                            "target_path": norm,
                        }

        # 3b. 最近父项目匹配（路径深度最深者优先）
        for ci in ([False, True] if allow_ci else [False]):
            best_proj: dict[str, Any] | None = None
            best_len = -1
            for proj in projects:
                for p in proj.get("paths") or []:
                    if is_subpath(norm, p, case_insensitive=ci) and len(p) > best_len:
                        best_proj = proj
                        best_len = len(p)
            if best_proj is not None:
                return {
                    "matched": True,
                    "matched_by": "parent_project_path",
                    "project": best_proj,
                    "target_path": norm,
                    "note": f"目录 {norm} 未单独建项目，已归属至最近父项目「{best_proj['name'] or best_proj['id']}」。",
                }

        # 3c. 严禁 path_basename 盲匹配，直接安全降级为 outside-of-project
        return {
            "matched": False,
            "matched_by": "outside-of-project",
            "project": None,
            "target_path": norm,
            "note": f"目录 {norm} 尚未注册为左侧项目，将在外部会话区创建并在首句中显式指定该目录。",
        }

    # 4. 项目名匹配（严格校验唯一性，不静默选第一个）
    lower_target = raw_target.lower()
    exact = [p for p in projects if (p.get("name") or "").lower() == lower_target]
    if len(exact) == 1:
        proj = exact[0]
        return {
            "matched": True,
            "matched_by": "exact_name",
            "project": proj,
            "target_path": proj["paths"][0] if proj.get("paths") else "",
        }
    if len(exact) > 1:
        return {
            "matched": False,
            "matched_by": "ambiguous_name",
            "conflict": True,
            "project": None,
            "target_path": "",
            "candidates": [
                {"id": p["id"], "name": p.get("name") or "", "paths": p.get("paths") or []}
                for p in exact
            ],
            "note": (
                f"存在 {len(exact)} 个同名项目「{raw_target}」，为防派发到错误仓库请改用精确本地路径或 projectId。"
            ),
        }

    partial = [p for p in projects if lower_target in (p.get("name") or "").lower()]
    if len(partial) == 1:
        proj = partial[0]
        return {
            "matched": True,
            "matched_by": "partial_name",
            "project": proj,
            "target_path": proj["paths"][0] if proj.get("paths") else "",
        }
    if len(partial) > 1:
        return {
            "matched": False,
            "matched_by": "ambiguous_name",
            "conflict": True,
            "project": None,
            "target_path": "",
            "candidates": [
                {"id": p["id"], "name": p.get("name") or "", "paths": p.get("paths") or []}
                for p in partial
            ],
            "note": (
                f"关键词「{raw_target}」命中 {len(partial)} 个候选项目，请改用精确本地路径或 projectId 消歧。"
            ),
        }

    return {
        "matched": False,
        "matched_by": "outside-of-project",
        "project": None,
        "target_path": "",
        "note": f"未找到名为「{raw_target}」的左侧项目，将作为独立对话创建。",
    }


def _normalize_str_list(val: Any) -> list[str]:
    """将字符串或字符串列表统一规范为非空去空白列表。"""
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x or "").strip()]
    return []


def build_handoff_prompt(
    task: dict[str, Any],
    resolved: dict[str, Any],
    *,
    parent_cid: str = "",
    batch_id: str = "",
    task_index: int = 1,
    worktree_branch: str = "",
) -> str:
    """
    组装首句 Handoff Prompt：
    - 核心任务置顶；
    - 可选结构化边界（file_scope / non_goals / verify_cmd / objective_facts）；
    - 凡 target_path 与匹配项目主路径不一致，无条件注入指定工作目录；
    - worktree: true 时注入确定分支名与安全护栏（排除 submodule、校验 .gitignore、严禁误删含 commit 分支）；
    - 要求回传四态 verdict 与轻量 handoff-result JSON 块。
    """
    source_cid = (parent_cid or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")).strip()
    base_prompt = str(task.get("prompt") or "").strip()
    worktree = bool(task.get("worktree", False))
    branch = (worktree_branch or str(task.get("worktree_branch") or "")).strip()
    if worktree and not branch:
        suffix = f"{batch_id}-{task_index}" if batch_id else f"task-{task_index}"
        branch = f"ag-wt/{suffix}"
    suppress_followup_card = bool(task.get("suppress_followup_card", True))

    target_path = str(resolved.get("target_path") or "").strip()
    proj = resolved.get("project") or {}
    proj_paths = proj.get("paths") or []
    primary_path = str(proj_paths[0]).strip() if proj_paths else ""

    sections: list[str] = [base_prompt]

    # 结构化边界分节（双向 Handoff 去程）
    file_scope = _normalize_str_list(task.get("file_scope"))
    non_goals = _normalize_str_list(task.get("non_goals"))
    verify_cmds = _normalize_str_list(task.get("verify_cmd"))
    objective_facts = _normalize_str_list(task.get("objective_facts"))

    handoff_lines: list[str] = []
    if objective_facts:
        handoff_lines.append("- 客观观察事实（勿盲从推测，请自行独立验证假设）：")
        for fact in objective_facts:
            handoff_lines.append(f"  - {fact}")
    if file_scope:
        handoff_lines.append("- 允许修改范围（File Scope）：" + "、".join(f"`{f}`" for f in file_scope))
    if non_goals:
        handoff_lines.append("- 禁止触碰项（Non-Goals / Do Not Touch）：" + "；".join(non_goals))
    if verify_cmds:
        handoff_lines.append("- 必跑验收命令（Verification）：" + " && ".join(f"`{c}`" for c in verify_cmds))

    if handoff_lines:
        sections.append("### 任务边界与验收要求\n" + "\n".join(handoff_lines))

    # 派发上下文与安全护栏
    meta_lines: list[str] = []
    if source_cid:
        meta_lines.append(f"- 派发来源父对话：`conversation://{source_cid}`")
    if batch_id:
        meta_lines.append(f"- 派发批次 ID：`{batch_id}`")

    # P0-6：凡目标路径非空且与匹配项目主路径不一致（含无项目），无条件注入指定工作目录
    allow_ci = _is_case_insensitive_fs()
    need_inject_dir = bool(target_path) and (
        not primary_path or not paths_equal(target_path, primary_path, case_insensitive=allow_ci)
    )
    if need_inject_dir:
        meta_lines.append(f"- 指定工作目录：`{target_path}`")

    if worktree:
        safe_wt_dir = re.sub(r"[^A-Za-z0-9._-]+", "-", branch).strip("-") or f"wt-{task_index}"
        meta_lines.append(
            f"- Git Worktree 隔离护栏（分支 `{branch}`）：\n"
            "  1. 修改任何文件前，先对比 `git rev-parse --git-dir` 与 `git rev-parse --git-common-dir` 判断是否已在 linked worktree，"
            "并执行 `git rev-parse --show-superproject-working-tree` 排除 Git Submodule 误判；\n"
            f"  2. 若尚未处于独立 worktree，先创建独立 worktree（如 `.worktrees/{safe_wt_dir}`，分支 `{branch}`）；"
            "若使用项目内 `.worktrees/`，创建前必须运行 `git check-ignore -q .worktrees` 确认已被 `.gitignore` 忽略；\n"
            "  3. 严禁在主工作区执行 `git checkout` 或直接改代码；若遇沙箱权限无法建 worktree，请在结论中明示并标为 `BLOCKED`；\n"
            "  4. 严禁自动删除包含新增 commit 的 worktree 或分支，完成后保留分支与提交并在回传块中上报 `worktree_branch` 与 `worktree_path`。"
        )

    meta_lines.append(
        "- 结构化回传约定：完成任务后，请在答复末尾附带一个 fenced `handoff-result` JSON 块，"
        "`verdict` 必须为 `DONE` / `DONE_WITH_CONCERNS` / `NEEDS_CONTEXT` / `BLOCKED` 之一：\n"
        "  ```handoff-result\n"
        '  {"verdict": "DONE", "summary": "一句话核心结论", "changed_files": [], '
        '"verification": "已运行的验证命令与结果", "worktree_branch": "", "worktree_path": "", "blockers": []}\n'
        "  ```"
    )

    if suppress_followup_card:
        meta_lines.append(
            "- 完成收尾约定：本对话由父对话自动监听完成状态（已打 `suppress-followup-card` 标签）。"
            "完成任务后请直接给出清晰结论、精确证据与 `handoff-result` 块并结束本轮，"
            "非遇不可逆风险或关键阻塞项时，不要弹出 `ask_question` 建议卡片以免阻塞父对话自动回收。"
        )

    if meta_lines:
        sections.append("---\n### 派发上下文约束\n" + "\n".join(meta_lines))

    return "\n\n".join(s for s in sections if s)


def generate_batch_id() -> str:
    """生成带 UTC 时间戳与 4 位随机十六进制后缀的唯一 batch_id。"""
    return f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(2)}"


@contextlib.contextmanager
def _tracked_file_lock(tracking_path: Path) -> Iterator[None]:
    """只有成功取得跨进程互斥锁后才允许写追踪文件。"""
    tracking_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = tracking_path.parent / f".{tracking_path.stem}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif msvcrt is not None:
            for attempt in range(5):
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if attempt == 4:
                        raise OSError("无法锁定追踪文件，已取消写入") from exc
                    time.sleep(0.05)
        else:
            raise OSError("当前平台不支持追踪文件互斥锁")
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            else:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def write_atomic_json(path: Path, data: dict[str, Any]) -> None:
    """同目录 O_CREAT|O_EXCL 临时文件 + flush + fsync + os.replace 原子写入 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _backup_corrupt_file(path: Path) -> Path:
    """备份损坏的追踪 JSON 为 .corrupt.<ts>，绝不静默清库丢失现场。"""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.parent / f"{path.name}.corrupt.{ts}.{secrets.token_hex(2)}"
    try:
        os.replace(path, backup)
    except OSError:
        pass
    return backup


def _read_tracked_unlocked(path: Path, parent_cid: str, *, backup_on_corrupt: bool) -> dict[str, Any]:
    """在已持锁或只读场景下加载追踪文件，发现损坏时按需备份。"""
    if not path.exists():
        return {"parent_conversation_id": parent_cid, "batches": []}
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict) or not isinstance(data.get("batches"), list):
            raise json.JSONDecodeError("追踪文件根结构不是含 batches 列表的对象", raw, 0)
        return data
    except (OSError, json.JSONDecodeError):
        if backup_on_corrupt and path.exists():
            _backup_corrupt_file(path)
        return {"parent_conversation_id": parent_cid, "batches": []}


def load_tracked_records(parent_cid: str) -> dict[str, Any]:
    """读取当前父对话持久化的派发追踪清单（安全校验 parent_cid，绝不静默改写）。"""
    safe_id = validate_safe_id(parent_cid, "parent_id")
    path = get_tracking_file(safe_id)
    if not path.exists():
        return {"parent_conversation_id": safe_id, "batches": []}
    with _tracked_file_lock(path):
        return _read_tracked_unlocked(path, safe_id, backup_on_corrupt=False)


def append_tracked_batch(
    parent_cid: str,
    items: list[dict[str, Any]],
    *,
    batch_id: str | None = None,
) -> str:
    """持锁原子追加派发批次至 tracked/<parent_cid>.json；若原文件损坏先备份 .corrupt.<ts>。"""
    safe_id = validate_safe_id(parent_cid, "parent_id")
    bid = batch_id or generate_batch_id()
    path = get_tracking_file(safe_id)

    with _tracked_file_lock(path):
        data = _read_tracked_unlocked(path, safe_id, backup_on_corrupt=True)
        data["parent_conversation_id"] = safe_id
        data.setdefault("batches", []).append(
            {
                "batch_id": bid,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "conversations": items,
            }
        )
        write_atomic_json(path, data)
    return bid


def update_tracked_snapshots(
    parent_cid: str,
    snapshots: list[dict[str, Any]],
) -> bool:
    """将 watch/status 最新快照回写追踪文件中对应的子对话记录，支持 --only-incomplete 续监。"""
    if not parent_cid or not snapshots:
        return False
    try:
        safe_id = validate_safe_id(parent_cid, "parent_id")
        path = get_tracking_file(safe_id)
    except ValueError:
        return False
    if not path.exists():
        return False

    snap_map = {
        str(s.get("conversation_id") or ""): s
        for s in snapshots
        if s.get("conversation_id")
    }
    if not snap_map:
        return False

    now_iso = datetime.now(timezone.utc).isoformat()
    changed = False
    with _tracked_file_lock(path):
        if not path.exists():
            return False
        data = _read_tracked_unlocked(path, safe_id, backup_on_corrupt=True)
        for batch in data.get("batches") or []:
            for item in batch.get("conversations") or []:
                cid = str(item.get("conversation_id") or "")
                snap = snap_map.get(cid)
                if not snap:
                    continue
                item["last_phase"] = snap.get("phase", "")
                item["last_run_state"] = snap.get("run_state", "")
                item["last_step_count"] = snap.get("step_count", 0)
                item["last_update_time"] = snap.get("update_time", "")
                item["last_checked_at"] = now_iso
                sr = snap.get("structured_result")
                if isinstance(sr, dict) and sr.get("verdict"):
                    item["last_verdict"] = sr.get("verdict")
                if snap.get("waiting_reason"):
                    item["last_waiting_reason"] = snap["waiting_reason"]
                elif "last_waiting_reason" in item:
                    item["last_waiting_reason"] = ""
                changed = True
        if changed:
            write_atomic_json(path, data)
    return changed


def _extract_step_error(step: dict[str, Any]) -> str:
    """优先从 error 字段提取错误详情，为空时回退 content，兼容 dict 与 str。"""
    raw_err = step.get("error")
    if isinstance(raw_err, dict):
        msg = (
            raw_err.get("message")
            or raw_err.get("detail")
            or raw_err.get("error")
            or json.dumps(raw_err, ensure_ascii=False)
        )
        text = str(msg or "").strip()
    elif raw_err is not None:
        text = str(raw_err).strip()
    else:
        text = ""

    if not text:
        content = step.get("content")
        if isinstance(content, dict):
            text = json.dumps(content, ensure_ascii=False).strip()
        elif content is not None:
            text = str(content).strip()
    return text[:500]


def parse_handoff_result(text: str) -> dict[str, Any] | None:
    """从答复末尾提取最后一个合法的 fenced `handoff-result` JSON 块。"""
    if not text:
        return None
    matches = list(HANDOFF_BLOCK_RE.finditer(text))
    for match in reversed(matches):
        raw_json = match.group(1).strip()
        if not raw_json:
            continue
        try:
            obj = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            verdict = str(obj.get("verdict") or "").strip().upper()
            if verdict in VALID_VERDICTS:
                obj["verdict"] = verdict
            return obj
    return None


def _extract_ask_question_hint(tool_call: dict[str, Any]) -> str:
    """从 ask_question 的 tool_call 参数中提取问题标题，方便父对话精准告知用户。"""
    args = tool_call.get("args") or tool_call.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    if isinstance(args, dict):
        questions = args.get("questions") or []
        if isinstance(questions, list) and questions and isinstance(questions[0], dict):
            q = str(questions[0].get("question") or "").strip()
            if q:
                return f"子对话弹出了 ask_question（“{q[:80]}”），等待用户点击选择"
    return "子对话弹出了 ask_question，等待用户点击选择"


def _extract_tool_hint(tool_call: dict[str, Any]) -> str:
    """提取待审批工具的简短可读标识（如 run_command 的命令片段）。"""
    name = str(tool_call.get("name") or "unknown_tool")
    args = tool_call.get("args") or tool_call.get("arguments") or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    if name == "run_command" and isinstance(args, dict):
        cmd = str(args.get("CommandLine") or args.get("command") or "").strip()
        if cmd:
            return f"run_command({cmd[:60]})"
    return name


@dataclass
class _TranscriptIncrementalState:
    """
    单个 transcript.jsonl 的增量状态机缓存条目。
    热路径缓存约束：
    - 缓存范围：按规范化文件路径索引，单进程内常驻；
    - 失效条件：若文件不存在、st_size < byte_offset（截断/轮转）则立即重置全量重读；
      若 (st_size, st_mtime_ns) 均未变则零 I/O 直接复用；
    - 并发约束：仅在单线程 CLI 轮询内使用；半截未换行 JSON 尾行不推进 byte_offset，确保下轮完整解析。
    """

    path: str
    st_ino: int = 0
    st_size: int = 0
    st_mtime_ns: int = 0
    byte_offset: int = 0
    tail_anchor: bytes = b""

    step_count: int = 0
    last_step_type: str = ""
    last_step_status: str = ""
    last_step_index: Any = None

    # 当前轮（最近有效 USER_INPUT 之后）的状态
    turn_has_planner_response: bool = False
    trailing_texts: list[str] = field(default_factory=list)
    fallback_ask_question_text: str = ""
    pending_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    pending_tool_done_count: int = 0
    pending_tool_done_ids: set[str] = field(default_factory=set)
    pending_tool_done_names: list[str] = field(default_factory=list)
    turn_is_error: bool = False
    turn_last_error: str = ""
    turn_step_waiting: bool = False
    turn_step_waiting_reason: str = ""

    def reset_turn(self) -> None:
        """遇到新的有效 USER_INPUT 时重置当前轮状态，彻底杜绝跨轮泄露旧回复。"""
        self.turn_has_planner_response = False
        self.trailing_texts = []
        self.fallback_ask_question_text = ""
        self.pending_tool_calls = []
        self.pending_tool_done_count = 0
        self.pending_tool_done_ids = set()
        self.pending_tool_done_names = []
        self.turn_is_error = False
        self.turn_last_error = ""
        self.turn_step_waiting = False
        self.turn_step_waiting_reason = ""

    def apply_step(self, step: dict[str, Any]) -> None:
        """增量消费单条 transcript 步骤，维护当前轮精确语义状态。"""
        self.step_count += 1
        step_type = str(step.get("type") or "")
        step_status = str(step.get("status") or "")
        step_idx = step.get("step_index")
        self.last_step_type = step_type
        self.last_step_status = step_status
        self.last_step_index = step_idx

        # 1. 轮次边界：有效 USER_INPUT（跳过流中断伪输入）
        if step_type == "USER_INPUT":
            raw_content = str(step.get("content") or "").strip()
            if INTERRUPTED_STREAM_RE.match(raw_content):
                return
            self.reset_turn()
            return

        # 2. 元数据步（CHECKPOINT / SYSTEM_MESSAGE）：不打断未决 tool_calls / ask_question 与错误态
        if step_type in {"CHECKPOINT", "SYSTEM_MESSAGE"}:
            return

        # 更新 WAITING 步级兜底标记
        if step_status in {"WAITING", "WAITING_FOR_USER"}:
            self.turn_step_waiting = True
            self.turn_step_waiting_reason = (
                f"步骤 {step_idx} 处于 {step_status}（等待人工确认或交互）"
            )
        else:
            self.turn_step_waiting = False
            self.turn_step_waiting_reason = ""

        # 3. 致命错误步：ERROR_MESSAGE（即使 status == "DONE" 也是错误！）
        if step_type == "ERROR_MESSAGE":
            self.turn_is_error = True
            self.turn_last_error = _extract_step_error(step)
            self.trailing_texts = []
            self.fallback_ask_question_text = ""
            self.pending_tool_calls = []
            self.pending_tool_done_count = 0
            self.pending_tool_done_ids = set()
            self.pending_tool_done_names = []
            return

        # 4. 模型响应步：PLANNER_RESPONSE
        if step_type == "PLANNER_RESPONSE":
            self.turn_has_planner_response = True
            content = str(step.get("content") or "").strip()
            raw_calls = step.get("tool_calls") or []
            tool_calls = [tc for tc in raw_calls if isinstance(tc, dict)]

            if step_status == "ERROR":
                self.turn_is_error = True
                self.turn_last_error = _extract_step_error(step)
                self.trailing_texts = []
                self.fallback_ask_question_text = ""
                self.pending_tool_calls = []
                self.pending_tool_done_count = 0
                self.pending_tool_done_ids = set()
                self.pending_tool_done_names = []
                return

            # 新一轮模型推进覆盖先前的瞬时重试错误
            self.turn_is_error = False
            self.turn_last_error = ""

            if tool_calls:
                # agy-powertools 策略：只要出现带 tool_calls 的步，立即清空 trailing
                self.trailing_texts = []
                self.pending_tool_calls = tool_calls
                self.pending_tool_done_count = 0
                self.pending_tool_done_ids = set()
                self.pending_tool_done_names = []
                has_ask = any(tc.get("name") == "ask_question" for tc in tool_calls)
                self.fallback_ask_question_text = content if (has_ask and content) else ""
            else:
                self.pending_tool_calls = []
                self.pending_tool_done_count = 0
                self.pending_tool_done_ids = set()
                self.pending_tool_done_names = []
                if content and step_status == "DONE":
                    self.trailing_texts.append(content)
                    self.fallback_ask_question_text = ""
            return

        # 5. 工具执行结果步：GENERIC
        if step_type == "GENERIC":
            # 中间工具结果步清空 trailing，防止中间正文被误判为最终回复
            self.trailing_texts = []
            if self.pending_tool_calls:
                self.pending_tool_done_count += 1
                tc_id = str(step.get("tool_call_id") or step.get("id") or "").strip()
                if tc_id:
                    self.pending_tool_done_ids.add(tc_id)
                tc_name = str(step.get("tool_name") or step.get("name") or "").strip()
                if tc_name:
                    self.pending_tool_done_names.append(tc_name)
                if self.pending_tool_done_count >= len(self.pending_tool_calls):
                    # 本批所有工具均已返回
                    self.pending_tool_calls = []
                    self.pending_tool_done_count = 0
                    self.pending_tool_done_ids = set()
                    self.pending_tool_done_names = []

            if step_status == "ERROR":
                self.turn_is_error = True
                self.turn_last_error = _extract_step_error(step)
            elif step_status == "DONE":
                self.turn_is_error = False
                self.turn_last_error = ""
            return

        # 6. 其他未知步骤类型：若标记为 ERROR 则记录
        if step_status == "ERROR":
            self.turn_is_error = True
            self.turn_last_error = _extract_step_error(step)
            self.trailing_texts = []

    def unresolved_tool_calls(self) -> list[dict[str, Any]]:
        """计算当前轮仍未返回的待决工具调用列表（精准适配并行工具返回）。"""
        if not self.pending_tool_calls:
            return []
        if self.pending_tool_done_count >= len(self.pending_tool_calls):
            return []

        remaining = list(self.pending_tool_calls)
        # 若 GENERIC 步携带 tool_call_id，优先精确剔除
        if self.pending_tool_done_ids:
            remaining = [
                tc
                for tc in remaining
                if str(tc.get("id") or "") not in self.pending_tool_done_ids
            ]
        # 若 GENERIC 步携带 tool_name，按次数逐一扣除
        elif self.pending_tool_done_names:
            names_left = list(self.pending_tool_done_names)
            filtered: list[dict[str, Any]] = []
            for tc in remaining:
                nm = str(tc.get("name") or "")
                if nm and nm in names_left:
                    names_left.remove(nm)
                else:
                    filtered.append(tc)
            remaining = filtered
        # 若 GENERIC 步无元数据，保留全部 pending 候选（此时 done_count < len(calls) 说明至少还有 1 个未决）
        return remaining


# 进程内 transcript 增量缓存：key 为规范化路径字符串
_TRANSCRIPT_CACHE: dict[str, _TranscriptIncrementalState] = {}


def clear_transcript_cache() -> None:
    """清空 transcript 增量缓存（供测试或显式重置调用）。"""
    _TRANSCRIPT_CACHE.clear()


def _load_or_advance_transcript(transcript_path: Path) -> _TranscriptIncrementalState | None:
    """按 (st_size, st_mtime_ns) 与 byte_offset 增量读取 transcript.jsonl。"""
    try:
        st = transcript_path.stat()
    except OSError:
        _TRANSCRIPT_CACHE.pop(str(transcript_path), None)
        return None

    key = str(transcript_path)
    state = _TRANSCRIPT_CACHE.get(key)

    # 文件完全未变化：零 I/O 直接复用缓存
    if (
        state is not None
        and state.st_ino == st.st_ino
        and state.st_size == st.st_size
        and state.st_mtime_ns == st.st_mtime_ns
    ):
        return state

    # 文件被替换(inode变化)、截断、轮转或首次读取：从头初始化状态机
    if state is None or state.st_ino != st.st_ino or st.st_size < state.byte_offset:
        state = _TranscriptIncrementalState(path=key, st_ino=st.st_ino)

    try:
        with transcript_path.open("rb") as f:
            # 校验增量锚点（尾部 64 字节）：若原文件被原地覆写导致前文变化，立即安全重置从头解析
            if state.byte_offset > 0 and state.tail_anchor:
                anchor_len = len(state.tail_anchor)
                f.seek(state.byte_offset - anchor_len)
                if f.read(anchor_len) != state.tail_anchor:
                    state = _TranscriptIncrementalState(path=key, st_ino=st.st_ino)
                    f.seek(0)
            else:
                f.seek(state.byte_offset)

            while True:
                line_start = f.tell()
                raw_line = f.readline()
                if not raw_line:
                    break

                # 判断末尾是否无换行符：若无换行符且 JSON 不完整，则视为写入中的半截尾行，保留偏移下次重读
                has_newline = raw_line.endswith(b"\n")
                text_line = raw_line.decode("utf-8", errors="replace").strip()
                if not text_line:
                    if has_newline:
                        state.byte_offset = f.tell()
                    else:
                        state.byte_offset = line_start
                        break
                    continue

                try:
                    step_obj = json.loads(text_line)
                except json.JSONDecodeError:
                    if not has_newline:
                        # 尾行半截 JSON：回退到本行起点，待下次补全后再解析
                        state.byte_offset = line_start
                        break
                    # 中间已换行的损坏行：容错跳过并推进偏移
                    state.byte_offset = f.tell()
                    continue

                if isinstance(step_obj, dict):
                    state.apply_step(step_obj)
                state.byte_offset = f.tell()

            # 记录当前已解析终点的尾部 64 字节作为下次增量校验锚点
            if state.byte_offset > 0:
                anchor_len = min(64, state.byte_offset)
                f.seek(state.byte_offset - anchor_len)
                state.tail_anchor = f.read(anchor_len)
            else:
                state.tail_anchor = b""
    except OSError:
        return state if state.step_count > 0 else None

    state.st_ino = st.st_ino
    state.st_size = st.st_size
    state.st_mtime_ns = st.st_mtime_ns
    _TRANSCRIPT_CACHE[key] = state
    return state


def _truncate_text(text: str, max_chars: int) -> str:
    """安全截断文本摘录。"""
    if max_chars <= 0:
        return ""
    if len(text) > max_chars:
        return text[:max_chars] + "…"
    return text


def read_transcript_summary(cid: str, max_chars: int = 800) -> dict[str, Any]:
    """
    增量解析子对话的 transcript.jsonl，提取当前轮（严格不跨轮）语义摘要：
    - step_count / last_step_type / last_step_status
    - is_error / last_error（完整识别 ERROR_MESSAGE 与 GENERIC ERROR 的 error 字段）
    - waiting_for_user / waiting_reason / pending_tools / pending_approval_tools
    - has_final_response / final_response / response_source / structured_result
    - fallback_response（带正文 ask_question 被跳过时保留的正文）
    """
    safe_cid = validate_safe_id(cid, "conversation_id")
    transcript_path = (
        get_app_data_dir() / "brain" / safe_cid / ".system_generated" / "logs" / "transcript.jsonl"
    )
    info: dict[str, Any] = {
        "exists": transcript_path.exists(),
        "transcript_path": str(transcript_path),
        "step_count": 0,
        "last_step_type": "",
        "last_step_status": "",
        "turn_has_planner_response": False,
        "waiting_for_user": False,
        "waiting_reason": "",
        "pending_tools": [],
        "pending_approval_tools": [],
        "is_error": False,
        "last_error": "",
        "has_final_response": False,
        "final_response": "",
        "response_source": "",
        "fallback_response": "",
        "structured_result": None,
    }
    if not info["exists"]:
        _TRANSCRIPT_CACHE.pop(str(transcript_path), None)
        return info

    state = _load_or_advance_transcript(transcript_path)
    if state is None or state.step_count == 0:
        return info

    info["step_count"] = state.step_count
    info["last_step_type"] = state.last_step_type
    info["last_step_status"] = state.last_step_status
    info["turn_has_planner_response"] = state.turn_has_planner_response
    info["is_error"] = state.turn_is_error
    info["last_error"] = state.turn_last_error

    unresolved = state.unresolved_tool_calls()
    info["pending_tools"] = [str(tc.get("name") or "") for tc in unresolved if tc.get("name")]
    info["pending_approval_tools"] = [
        _extract_tool_hint(tc)
        for tc in unresolved
        if str(tc.get("name") or "") in APPROVAL_SENSITIVE_TOOLS
    ]

    # 判定是否处于等待用户交互阻塞态（支持并行工具调用与后续 CHECKPOINT/SYSTEM_MESSAGE）
    if state.turn_step_waiting:
        info["waiting_for_user"] = True
        info["waiting_reason"] = state.turn_step_waiting_reason
    else:
        for tc in unresolved:
            if tc.get("name") == "ask_question":
                info["waiting_for_user"] = True
                info["waiting_reason"] = _extract_ask_question_hint(tc)
                break

    # 当前轮最终纯文本答复（采用 agy-powertools 的 trailing 连续正文策略）
    if state.trailing_texts:
        full_text = "\n\n".join(state.trailing_texts).strip()
        info["has_final_response"] = True
        info["response_source"] = "final_planner_response"
        info["structured_result"] = parse_handoff_result(full_text)
        info["final_response"] = _truncate_text(full_text, max_chars)
    elif state.fallback_ask_question_text:
        # 保留带正文 ask_question 的文本，防止用户跳过卡片后丢失正文
        fb = state.fallback_ask_question_text
        info["fallback_response"] = _truncate_text(fb, max_chars)
        info["structured_result"] = parse_handoff_result(fb)

    return info


def validate_git_branch_name(branch: str, field_name: str = "worktree_branch") -> str:
    """校验 Git 分支名合法性，拦截 '-' 开头、空白、'..'、控制字符等潜在参数注入。"""
    val = (branch or "").strip()
    if (
        not val
        or val.startswith(("-", "/", "."))
        or val.endswith(("/", "."))
        or ".." in val
        or "@{" in val
        or any(ch.isspace() or ord(ch) < 32 for ch in val)
        or any(ch in val for ch in ("~", "^", ":", "?", "*", "[", "\\"))
    ):
        raise ValueError(
            f"非法的 {field_name}：{branch!r}（禁止 '-' 开头、空白、'..' 及 Git ref 非法字符）。"
        )
    return val


def inspect_worktree_git(
    repo_path: str,
    branch: str,
    base_branch: str = "",
) -> dict[str, Any] | None:
    """对带 worktree_branch 的本地 Git 目录执行安全只读核验（ahead_commits / dirty_count）。"""
    if not repo_path or not branch:
        return None
    try:
        branch = validate_git_branch_name(branch, "worktree_branch")
    except ValueError:
        return None
    root = Path(repo_path)
    if not root.exists():
        return None

    def _run_git(cwd: Path, *git_args: str) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                ["git", "-C", str(cwd), *git_args],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return proc.returncode, (proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            return 1, ""

    rc, is_wt = _run_git(root, "rev-parse", "--is-inside-work-tree")
    if rc != 0 or is_wt != "true":
        return None

    rc_br, _ = _run_git(root, "rev-parse", "--verify", f"refs/heads/{branch}")
    branch_exists = rc_br == 0

    # 查找关联该分支的 worktree 路径
    wt_path = ""
    rc_list, porcelain = _run_git(root, "worktree", "list", "--porcelain")
    if rc_list == 0 and porcelain:
        cur_wt = ""
        for line in porcelain.splitlines():
            if line.startswith("worktree "):
                cur_wt = line[len("worktree ") :].strip()
            elif line.startswith("branch "):
                ref = line[len("branch ") :].strip()
                if ref == f"refs/heads/{branch}":
                    wt_path = cur_wt
                    break

    ahead_commits: int | None = None
    if branch_exists:
        base_ref = base_branch.strip()
        if base_ref:
            try:
                base_ref = validate_git_branch_name(base_ref, "base_branch")
            except ValueError:
                base_ref = ""
        if not base_ref:
            rc_head, head_br = _run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
            if rc_head == 0 and head_br and head_br != "HEAD":
                base_ref = head_br
        if base_ref and base_ref != branch:
            rc_cnt, cnt_str = _run_git(root, "rev-list", "--count", f"{base_ref}..{branch}", "--")
            if rc_cnt == 0 and cnt_str.isdigit():
                ahead_commits = int(cnt_str)
        elif base_ref == branch:
            ahead_commits = 0

    dirty_count: int | None = None
    if wt_path and Path(wt_path).exists():
        rc_st, st_out = _run_git(Path(wt_path), "status", "--porcelain")
        if rc_st == 0:
            dirty_count = len([ln for ln in st_out.splitlines() if ln.strip()])

    return {
        "branch": branch,
        "branch_exists": branch_exists,
        "worktree_path": wt_path,
        "ahead_commits": ahead_commits,
        "dirty_count": dirty_count,
    }


def _detect_git_base_branch(repo_path: str) -> str:
    """只读探测目标目录当前 Git 分支名（非 Git 仓库或失败返回空串）。"""
    if not repo_path or not Path(repo_path).exists():
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", repo_path, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            out = (proc.stdout or "").strip()
            return "" if out == "HEAD" else out
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _build_tracked_meta_map(parent_cid: str) -> dict[str, dict[str, Any]]:
    """从本地追踪记录构建 cid -> 元数据映射（含 worktree_branch、target_path、base_branch）。"""
    if not parent_cid:
        return {}
    try:
        tracked = load_tracked_records(parent_cid)
    except ValueError:
        return {}
    mapping: dict[str, dict[str, Any]] = {}
    for batch in tracked.get("batches") or []:
        for item in batch.get("conversations") or []:
            cid = str(item.get("conversation_id") or "")
            if cid:
                mapping[cid] = item
    return mapping


def inspect_conversation(
    cid: str,
    project_map: dict[str, str],
    max_chars: int = 800,
    *,
    tracked_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    综合 GetConversation 与 transcript.jsonl 判断单个子对话的语义状态。

    严格优先级：
    RUN_STATE_CANCELLING > errored > waiting_user > running > completed
    （且 RUN_STATE_RUNNING 下历史重试错误不误判为终态；idle 不再视为终态）。
    """
    safe_cid = validate_safe_id(cid, "conversation_id")
    conv = conversation_rpc("GetConversation", {"conversationId": safe_cid})
    meta = conv.get("metadata") or {}
    ann = conv.get("annotations") or {}
    state = conv.get("state") or {}

    title = str(ann.get("title") or state.get("summary") or safe_cid).strip()
    project_id = str(meta.get("projectId") or "outside-of-project")
    project_name = project_map.get(project_id, project_id)
    run_state = str(state.get("runState") or "RUN_STATE_UNSPECIFIED")

    tr = read_transcript_summary(safe_cid, max_chars=max_chars)

    final_response = tr["final_response"]
    response_source = tr["response_source"]
    waiting_reason = tr["waiting_reason"]

    # 语义状态判定（按严格优先级）
    if run_state == "RUN_STATE_CANCELLING":
        phase = "cancelling"
    elif run_state == "RUN_STATE_RUNNING":
        # 运行态：若存在未决 ask_question / WAITING 则优先标为 waiting_user；
        # 历史重试错误不误判为终态 errored
        if tr["waiting_for_user"]:
            phase = "waiting_user"
            if not final_response and tr["fallback_response"]:
                final_response = tr["fallback_response"]
                response_source = "with_ask_question"
        else:
            phase = "running"
    elif run_state == "RUN_STATE_IDLE":
        if tr["is_error"]:
            phase = "errored"
        elif tr["waiting_for_user"]:
            # 带正文 ask_question 时保留回退正文并标注 response_source
            if not final_response and tr["fallback_response"]:
                final_response = tr["fallback_response"]
                response_source = "with_ask_question"
            # 若最后步明确标记 INVALID（如用户取消），不锁死在 waiting_user
            if tr["last_step_status"] == "INVALID":
                phase = "cancelled"
            else:
                phase = "waiting_user"
        elif tr["has_final_response"]:
            phase = "completed"
        elif tr["pending_tools"]:
            # 仍有未决非 ask_question 工具调用（如工具间隙或待批命令），保持 running 等待后续推进或停滞检测
            phase = "running"
        elif not tr["turn_has_planner_response"]:
            # 即使 step_count >= 2（如 CHECKPOINT + USER_INPUT + SYSTEM_MESSAGE），无模型回复前保持 starting
            phase = "starting"
        else:
            phase = "idle"
            if not final_response and tr["fallback_response"]:
                final_response = tr["fallback_response"]
                response_source = "with_ask_question"
    else:
        phase = "unknown"

    # 若追踪记录或结构化结果带有 worktree_branch，执行只读 Git 核验
    sr = tr.get("structured_result")
    wt_branch = ""
    wt_repo_path = ""
    wt_base_branch = ""
    if tracked_meta:
        wt_branch = str(tracked_meta.get("worktree_branch") or "").strip()
        wt_repo_path = str(tracked_meta.get("target_path") or "").strip()
        wt_base_branch = str(tracked_meta.get("base_branch") or "").strip()
    if isinstance(sr, dict) and sr.get("worktree_branch"):
        wt_branch = str(sr.get("worktree_branch") or "").strip()
    if isinstance(sr, dict) and sr.get("worktree_path") and not wt_repo_path:
        wt_repo_path = str(sr.get("worktree_path") or "").strip()

    worktree_git = (
        inspect_worktree_git(wt_repo_path, wt_branch, wt_base_branch)
        if (wt_branch and wt_repo_path)
        else None
    )

    result: dict[str, Any] = {
        "conversation_id": safe_cid,
        "title": title,
        "link": format_conversation_link(title, safe_cid),
        "project_id": project_id,
        "project_name": project_name,
        "run_state": run_state,
        "phase": phase,
        "update_time": str(state.get("updateTime") or ""),
        "step_count": tr["step_count"],
        "waiting_reason": waiting_reason,
        "pending_approval_tools": tr["pending_approval_tools"],
        "last_error": tr["last_error"],
        "final_response": final_response,
        "response_source": response_source,
        "structured_result": sr,
        "transcript_path": tr["transcript_path"],
    }
    if worktree_git is not None:
        result["worktree_git"] = worktree_git
    return result


def _make_error_snapshot(
    cid: str,
    phase: str,
    error_text: str,
    *,
    tracked_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """为 404 / rpc_error 等单会话异常构造结构化快照，隔离不影响同批其他会话。"""
    title = str((tracked_meta or {}).get("title") or cid).strip()
    project_id = str((tracked_meta or {}).get("project_id") or "outside-of-project")
    project_name = str((tracked_meta or {}).get("project_name") or project_id)
    return {
        "conversation_id": cid,
        "title": title,
        "link": format_conversation_link(title, cid),
        "project_id": project_id,
        "project_name": project_name,
        "run_state": "RUN_STATE_UNSPECIFIED",
        "phase": phase,
        "update_time": "",
        "step_count": 0,
        "waiting_reason": "",
        "pending_approval_tools": [],
        "last_error": error_text[:500],
        "final_response": "",
        "response_source": "",
        "structured_result": None,
        "transcript_path": "",
    }


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    """保序去重并校验合法 conversation_id。"""
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        cid = validate_safe_id(raw, "conversation_id")
        if cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def _parse_exclude_set(raw_excludes: list[str] | None) -> set[str]:
    """解析 --exclude 参数（支持重复传参或逗号分隔）。"""
    excluded: set[str] = set()
    for entry in raw_excludes or []:
        for part in str(entry).split(","):
            s = part.strip()
            if s:
                excluded.add(validate_safe_id(s, "exclude"))
    return excluded


def collect_target_cids(args: argparse.Namespace) -> list[str]:
    """从命令行参数或父对话追踪清单中收集待查询/监听的去重 conversationId 列表。"""
    excluded = _parse_exclude_set(getattr(args, "exclude", None))
    only_incomplete = bool(getattr(args, "only_incomplete", False))
    parent_cid = (
        getattr(args, "parent_id", None) or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ).strip()

    explicit_cids: list[str] = list(getattr(args, "conversation_ids", None) or [])
    if explicit_cids:
        cids = _dedupe_preserve_order(explicit_cids)
        if only_incomplete and parent_cid:
            meta_map = _build_tracked_meta_map(parent_cid)
            cids = [
                c
                for c in cids
                if (meta_map.get(c) or {}).get("last_phase") not in {"completed"}
            ]
        cids = [c for c in cids if c not in excluded]
        if not cids:
            raise ValueError("过滤后的目标 conversation_id 列表为空，无待处理子对话。")
        return cids

    if not parent_cid:
        raise ValueError("请显式传入 conversation_id，或在 Antigravity 会话中使用 --parent-id。")

    tracked = load_tracked_records(parent_cid)
    batches = tracked.get("batches") or []
    if not batches:
        raise ValueError(
            f"未找到父对话 {parent_cid} 的派发追踪记录（可尝试 batches --discover 从本机 LS 反向找回）。"
        )

    target_batch_id = getattr(args, "batch_id", None)
    selected_items: list[dict[str, Any]] = []
    if target_batch_id:
        matched_batches = [b for b in batches if b.get("batch_id") == target_batch_id]
        if not matched_batches:
            raise ValueError(f"未找到批次 {target_batch_id}。")
        selected_items = list(matched_batches[-1].get("conversations") or [])
    elif getattr(args, "all_batches", False):
        for b in batches:
            selected_items.extend(b.get("conversations") or [])
    else:
        selected_items = list(batches[-1].get("conversations") or [])

    raw_cids: list[str] = []
    for item in selected_items:
        cid = str(item.get("conversation_id") or "").strip()
        if not cid:
            continue
        if only_incomplete and item.get("last_phase") in {"completed"}:
            continue
        raw_cids.append(cid)

    cids = [c for c in _dedupe_preserve_order(raw_cids) if c not in excluded]
    if not cids:
        raise ValueError("目标批次中没有待查询/监听的子对话（可能批次为空或已全部完成/排除）。")
    return cids


def _validate_positive_int(value: int, name: str, minimum: int = 1) -> int:
    if value < minimum:
        raise ValueError(f"参数 {name} 必须 >= {minimum}，当前值为 {value}。")
    return value


def _validate_positive_float(value: float, name: str, minimum: float = 0.0, allow_zero: bool = False) -> float:
    if allow_zero:
        if value < minimum:
            raise ValueError(f"参数 {name} 必须 >= {minimum}，当前值为 {value}。")
    else:
        if value <= minimum:
            raise ValueError(f"参数 {name} 必须 > {minimum}，当前值为 {value}。")
    return value


def _build_watch_command(
    cids: list[str],
    *,
    parent_cid: str = "",
    batch_id: str = "",
    only_incomplete: bool = False,
    exclude: list[str] | None = None,
) -> str:
    """使用 shlex.quote 构造安全可复制的 watch / 续监命令。"""
    script = shlex.quote(str(Path(__file__).resolve()))
    parts = ["python3", script, "watch"]
    if batch_id:
        parts.extend(["--batch-id", shlex.quote(batch_id)])
        if parent_cid:
            parts.extend(["--parent-id", shlex.quote(parent_cid)])
    else:
        parts.extend(shlex.quote(c) for c in cids)
    if only_incomplete:
        parts.append("--only-incomplete")
    for ex in exclude or []:
        parts.extend(["--exclude", shlex.quote(ex)])
    return " ".join(parts)


def cmd_list_projects(args: argparse.Namespace) -> int:
    projects = fetch_projects(include_sidecars=args.all)
    if args.format == "table":
        for p in projects:
            paths = ", ".join(p["paths"]) if p["paths"] else "(无本地目录)"
            print(f"- {p['name']} [{p['id']}] -> {paths}")
    else:
        print(json.dumps({"projects": projects}, ensure_ascii=False, indent=2))
    return 0


def cmd_resolve(args: argparse.Namespace) -> int:
    projects = fetch_projects(include_sidecars=False)
    resolved = resolve_project(args.target, projects)
    print(json.dumps(resolved, ensure_ascii=False, indent=2))
    return 0


def cmd_spawn(args: argparse.Namespace) -> int:
    """
    两阶段批量拉起对话：
    - 阶段一：全量校验输入 schema、非空 prompt、目标项目唯一解析、生成批次 ID 与唯一 worktree 分支；
    - 阶段二：逐任务异常隔离调用 CreateConversation，已创建会话必落盘追踪并输出安全 watch_command。
    """
    if args.spec_file:
        raw_spec = Path(args.spec_file).read_text(encoding="utf-8")
    else:
        raw_spec = sys.stdin.read()

    if not raw_spec.strip():
        raise ValueError("输入 JSON 为空。")

    try:
        parsed = json.loads(raw_spec)
    except json.JSONDecodeError as exc:
        raise ValueError(f"输入 JSON 解析失败: {exc}") from exc

    if isinstance(parsed, list):
        tasks = parsed
    elif isinstance(parsed, dict):
        tasks = parsed.get("tasks")
    else:
        raise ValueError("输入 JSON 必须为非空数组或包含非空 tasks 数组的对象。")

    if not isinstance(tasks, list) or not tasks:
        raise ValueError("输入 JSON 必须为非空数组或包含非空 tasks 数组的对象。")

    parent_cid = (
        getattr(args, "parent_id", None) or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ).strip()
    if parent_cid:
        parent_cid = validate_safe_id(parent_cid, "parent_id")

    batch_id = generate_batch_id()
    projects = fetch_projects(include_sidecars=False)

    # 阶段一：全量前置校验（零外部副作用）
    prepared: list[dict[str, Any]] = []
    for idx, task in enumerate(tasks, start=1):
        if not isinstance(task, dict):
            raise ValueError(f"第 {idx} 个任务必须为 JSON 对象。")

        # P1-1：先于 build_handoff_prompt 校验原始 prompt 非空
        raw_prompt = str(task.get("prompt") or "").strip()
        if not raw_prompt:
            raise ValueError(f"第 {idx} 个任务缺少非空 prompt 内容。")

        target = task.get("target") or task.get("project") or task.get("path") or "current"
        title = str(task.get("title") or f"派发任务 {idx}").strip()
        model = str(task.get("model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        worktree = bool(task.get("worktree", False))
        suppress_followup = bool(task.get("suppress_followup_card", True))

        resolved = resolve_project(str(target), projects)
        if resolved.get("conflict"):
            candidates_desc = "; ".join(
                f"{c['name']} [{c['id']}] ({', '.join(c.get('paths') or [])})"
                for c in (resolved.get("candidates") or [])
            )
            raise ValueError(
                f"第 {idx} 个任务目标 {target!r} 存在同名项目冲突：{resolved.get('note')} 候选：{candidates_desc}"
            )

        worktree_branch = str(task.get("worktree_branch") or "").strip()
        if worktree_branch:
            worktree_branch = validate_git_branch_name(worktree_branch, "worktree_branch")
        elif worktree:
            worktree_branch = f"ag-wt/{batch_id}-{idx}"

        base_branch = ""
        if worktree and resolved.get("target_path"):
            base_branch = _detect_git_base_branch(str(resolved["target_path"]))

        # P1-5：注入不可变 tags
        raw_tags = task.get("tags") or []
        if not isinstance(raw_tags, list):
            raise ValueError(f"第 {idx} 个任务的 tags 必须为字符串数组。")
        tags: list[str] = []
        for t in raw_tags:
            ts = str(t or "").strip()
            if ts and ts not in tags:
                tags.append(ts)
        required_tags = ["dispatched", f"batch:{batch_id}"]
        if suppress_followup:
            required_tags.append("suppress-followup-card")
        if parent_cid:
            required_tags.append(f"parent:{parent_cid}")
        if worktree:
            required_tags.append("worktree")
        for rt in required_tags:
            if rt not in tags:
                tags.append(rt)

        prompt_text = build_handoff_prompt(
            task,
            resolved,
            parent_cid=parent_cid,
            batch_id=batch_id,
            task_index=idx,
            worktree_branch=worktree_branch,
        )

        req_body: dict[str, Any] = {
            "title": title,
            "model": model,
            "tags": tags,
            "prompt": [{"text": prompt_text}],
        }
        if resolved.get("project") and resolved["project"].get("id"):
            req_body["projectId"] = resolved["project"]["id"]

        prepared.append(
            {
                "index": idx,
                "title": title,
                "target": str(target),
                "model": model,
                "worktree": worktree,
                "worktree_branch": worktree_branch,
                "base_branch": base_branch,
                "resolved": resolved,
                "req_body": req_body,
            }
        )

    # 阶段二：逐任务异常隔离执行
    results: list[dict[str, Any]] = []
    created_items: list[dict[str, Any]] = []
    failed_count = 0

    for item in prepared:
        resolved = item["resolved"]
        req_body = item["req_body"]
        title = item["title"]

        if args.dry_run:
            results.append(
                {
                    "status": "dry_run",
                    "title": title,
                    "target": item["target"],
                    "model": item["model"],
                    "worktree": item["worktree"],
                    "worktree_branch": item["worktree_branch"],
                    "resolved_project": resolved.get("project"),
                    "matched_by": resolved.get("matched_by"),
                    "target_path": resolved.get("target_path", ""),
                    "note": resolved.get("note", ""),
                    "request": req_body,
                }
            )
            continue

        try:
            resp = conversation_rpc("CreateConversation", req_body)
            conv = resp.get("conversation") or {}
            cid = str(conv.get("id") or "").strip()
            if not cid:
                raise RuntimeError("CreateConversation 响应中缺少有效的 conversation.id。")
            validate_safe_id(cid, "conversation_id")
            proj_info = resolved.get("project") or {}
            record = {
                "status": "created",
                "conversation_id": cid,
                "link": format_conversation_link(title, cid),
                "title": title,
                "model": item["model"],
                "project_id": proj_info.get("id", "outside-of-project"),
                "project_name": proj_info.get("name") or "独立对话",
                "matched_by": resolved.get("matched_by"),
                "target_path": resolved.get("target_path", ""),
                "note": resolved.get("note", ""),
                "worktree": item["worktree"],
                "worktree_branch": item["worktree_branch"],
                "base_branch": item["base_branch"],
            }
            results.append(record)
            created_items.append(record)
        except Exception as exc:
            failed_count += 1
            results.append(
                {
                    "status": "failed",
                    "title": title,
                    "target": item["target"],
                    "error": str(exc),
                }
            )
            if getattr(args, "fail_fast", False):
                break

    persisted_batch_id = ""
    tracking_error = ""
    if not args.dry_run and created_items and parent_cid:
        try:
            persisted_batch_id = append_tracked_batch(parent_cid, created_items, batch_id=batch_id)
        except OSError as exc:
            # 对话已经创建，追踪写入失败不能把它们连同链接一起丢掉：
            # 照常输出结果并标记追踪缺失，由调用方决定是否重新登记。
            tracking_error = str(exc)

    created_cids = [r["conversation_id"] for r in created_items if r.get("conversation_id")]
    out: dict[str, Any] = {
        "batch_id": persisted_batch_id or batch_id,
        "created_count": len(created_items),
        "failed_count": failed_count,
        "results": results,
    }
    if tracking_error:
        out["tracking_error"] = tracking_error
    if not args.dry_run and created_cids:
        out["watch_command"] = _build_watch_command(
            created_cids,
            parent_cid=parent_cid if persisted_batch_id else "",
            batch_id=persisted_batch_id,
        )

    print(json.dumps(out, ensure_ascii=False, indent=2))
    if not args.dry_run and failed_count > 0:
        return 2 if created_items else 1
    if tracking_error:
        return 2
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    _validate_positive_int(args.max_chars, "--max-chars", 1)
    cids = collect_target_cids(args)
    project_map = fetch_projects_safe(include_sidecars=True)
    parent_cid = (
        getattr(args, "parent_id", None) or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ).strip()
    tracked_map = _build_tracked_meta_map(parent_cid)

    items: list[dict[str, Any]] = []
    for cid in cids:
        meta = tracked_map.get(cid)
        try:
            snap = inspect_conversation(cid, project_map, max_chars=args.max_chars, tracked_meta=meta)
        except RpcError as exc:
            phase = "not_found" if exc.is_not_found else "rpc_error"
            snap = _make_error_snapshot(cid, phase, str(exc), tracked_meta=meta)
        except Exception as exc:
            snap = _make_error_snapshot(cid, "rpc_error", str(exc), tracked_meta=meta)
        items.append(snap)

    if parent_cid:
        update_tracked_snapshots(parent_cid, items)

    print(json.dumps({"conversations": items}, ensure_ascii=False, indent=2))
    return 0


def _compute_phase_summary(snapshots: list[dict[str, Any]]) -> dict[str, int]:
    """统计所有相态计数，保证各互斥分项之和严格等于 total。"""
    counts = {
        "completed": 0,
        "errored": 0,
        "not_found": 0,
        "cancelled": 0,
        "waiting_user": 0,
        "stalled": 0,
        "still_running": 0,
        "idle": 0,
        "rpc_error": 0,
        "unknown": 0,
    }
    for s in snapshots:
        phase = str(s.get("phase") or "unknown")
        if phase in {"running", "starting", "cancelling"}:
            counts["still_running"] += 1
        elif phase in counts:
            counts[phase] += 1
        else:
            counts["unknown"] += 1
    return counts


def _classify_terminal_exit_reason(counts: dict[str, int], total: int) -> str:
    """根据终态分布细分退出原因，避免全部失败却误报 all_completed。"""
    if total == 0:
        return "all_completed"
    if counts["completed"] == total:
        return "all_completed"
    if counts["completed"] == 0 and (counts["errored"] > 0 or counts["rpc_error"] > 0):
        return "all_errored"
    return "completed_with_errors"


def cmd_watch(args: argparse.Namespace) -> int:
    """
    持续监听一批子对话直至全部进入终态（completed / errored / not_found / cancelled）
    或出现 waiting_user / stalled / rpc_error / timeout。

    核心防线：
    - 移出 idle 出终态；
    - 防抖校验 (phase, step_count, update_time) 三元组连续稳定 settle_checks 次；
    - 启动宽限期 --start-grace 与停滞检测 --stall-timeout；
    - 单 CID 异常隔离（404 记 not_found 终态，瞬时故障连续达 max_rpc_failures 才退为 rpc_error）；
    - 退出前回写快照并输出 resume_watch_command。
    """
    _validate_positive_float(args.interval, "--interval", 0.0, allow_zero=False)
    _validate_positive_float(args.timeout, "--timeout", 0.0, allow_zero=False)
    _validate_positive_int(args.settle_checks, "--settle-checks", 1)
    _validate_positive_int(args.max_chars, "--max-chars", 1)
    _validate_positive_float(args.start_grace, "--start-grace", 0.0, allow_zero=True)
    _validate_positive_float(args.stall_timeout, "--stall-timeout", 0.0, allow_zero=False)
    _validate_positive_int(args.max_rpc_failures, "--max-rpc-failures", 1)

    cids = collect_target_cids(args)
    project_map = fetch_projects_safe(include_sidecars=True)
    parent_cid = (
        getattr(args, "parent_id", None) or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ).strip()
    tracked_map = _build_tracked_meta_map(parent_cid)

    start_ts = time.monotonic()
    deadline = start_ts + args.timeout

    stable_terminal_hits: dict[str, int] = {cid: 0 for cid in cids}
    last_terminal_sig: dict[str, tuple[str, int, str] | None] = {cid: None for cid in cids}
    waiting_hits: dict[str, int] = {cid: 0 for cid in cids}
    rpc_fail_streaks: dict[str, int] = {cid: 0 for cid in cids}
    last_good_snap: dict[str, dict[str, Any]] = {}

    # 心跳推进追踪：用于启动宽限期与停滞检测
    first_seen_ts: dict[str, float] = {cid: start_ts for cid in cids}
    last_progress_ts: dict[str, float] = {cid: start_ts for cid in cids}
    last_progress_sig: dict[str, tuple[int, str, str] | None] = {cid: None for cid in cids}

    last_snapshots: list[dict[str, Any]] = []
    exit_reason = "all_completed"

    while True:
        now = time.monotonic()
        snapshots: list[dict[str, Any]] = []
        all_done = True
        any_waiting_stuck = False
        any_stalled = False
        any_fatal_rpc = False

        for cid in cids:
            meta = tracked_map.get(cid)
            try:
                snap = inspect_conversation(
                    cid, project_map, max_chars=args.max_chars, tracked_meta=meta
                )
                rpc_fail_streaks[cid] = 0
                last_good_snap[cid] = snap
            except RpcError as exc:
                if exc.is_not_found:
                    rpc_fail_streaks[cid] = 0
                    snap = _make_error_snapshot(cid, "not_found", str(exc), tracked_meta=meta)
                    last_good_snap[cid] = snap
                elif exc.is_sandbox_blocked or exc.is_auth_error:
                    rpc_fail_streaks[cid] = args.max_rpc_failures
                    snap = _make_error_snapshot(cid, "rpc_error", str(exc), tracked_meta=meta)
                    any_fatal_rpc = True
                else:
                    rpc_fail_streaks[cid] += 1
                    if rpc_fail_streaks[cid] >= args.max_rpc_failures:
                        snap = _make_error_snapshot(cid, "rpc_error", str(exc), tracked_meta=meta)
                        any_fatal_rpc = True
                    else:
                        # 瞬时抖动：保留上次快照并继续等待，不中断整批
                        prev = last_good_snap.get(cid)
                        snap = (
                            dict(prev)
                            if prev is not None
                            else _make_error_snapshot(cid, "running", str(exc), tracked_meta=meta)
                        )
                        snap["last_error"] = f"瞬时 RPC 抖动（第 {rpc_fail_streaks[cid]} 次）: {exc}"
                        snapshots.append(snap)
                        stable_terminal_hits[cid] = 0
                        last_terminal_sig[cid] = None
                        waiting_hits[cid] = 0
                        all_done = False
                        continue
            except Exception as exc:
                rpc_fail_streaks[cid] += 1
                if rpc_fail_streaks[cid] >= args.max_rpc_failures:
                    snap = _make_error_snapshot(cid, "rpc_error", str(exc), tracked_meta=meta)
                    any_fatal_rpc = True
                else:
                    prev = last_good_snap.get(cid)
                    snap = (
                        dict(prev)
                        if prev is not None
                        else _make_error_snapshot(cid, "running", str(exc), tracked_meta=meta)
                    )
                    snap["last_error"] = f"瞬时检测异常（第 {rpc_fail_streaks[cid]} 次）: {exc}"
                    snapshots.append(snap)
                    stable_terminal_hits[cid] = 0
                    last_terminal_sig[cid] = None
                    waiting_hits[cid] = 0
                    all_done = False
                    continue

            phase = snap["phase"]
            step_count = int(snap.get("step_count") or 0)
            update_time = str(snap.get("update_time") or "")

            # 心跳推进检测
            progress_sig = (step_count, update_time, phase)
            if last_progress_sig[cid] is None:
                last_progress_sig[cid] = progress_sig
                last_progress_ts[cid] = now
            elif (
                progress_sig[0] != last_progress_sig[cid][0]
                or progress_sig[1] != last_progress_sig[cid][1]
                or (last_progress_sig[cid][2] == "starting" and phase != "starting")
            ):
                last_progress_sig[cid] = progress_sig
                last_progress_ts[cid] = now

            # 启动宽限期与停滞检测（P0-1, P0-4）
            if phase == "starting" and (now - first_seen_ts[cid]) >= args.start_grace:
                phase = "stalled"
                snap["phase"] = "stalled"
                snap["waiting_reason"] = (
                    f"启动超过 {int(args.start_grace)}s 仍未开始执行（无模型回复且未进入运行态）"
                )
                any_stalled = True
            elif phase in {"running", "idle"} and (now - last_progress_ts[cid]) >= args.stall_timeout:
                phase = "stalled"
                snap["phase"] = "stalled"
                pending_appr = snap.get("pending_approval_tools") or []
                if pending_appr:
                    snap["waiting_reason"] = (
                        f"待决敏感工具 {', '.join(pending_appr)} 已超过 {int(args.stall_timeout)}s 未返回，"
                        "疑似等待人工终端审批或命令卡死"
                    )
                else:
                    snap["waiting_reason"] = (
                        f"已超过 {int(args.stall_timeout)}s 无步数或时间戳推进（停滞前状态：{last_progress_sig[cid][2]}）"
                    )
                any_stalled = True

            snapshots.append(snap)

            # 终态防抖：必须 (phase, step_count, update_time) 三元组连续一致 settle_checks 次
            if phase in TERMINAL_PHASES:
                sig = (phase, step_count, update_time)
                if last_terminal_sig[cid] == sig:
                    stable_terminal_hits[cid] += 1
                else:
                    last_terminal_sig[cid] = sig
                    stable_terminal_hits[cid] = 1
                waiting_hits[cid] = 0
                if stable_terminal_hits[cid] < args.settle_checks:
                    all_done = False
            elif phase == "waiting_user":
                stable_terminal_hits[cid] = 0
                last_terminal_sig[cid] = None
                waiting_hits[cid] += 1
                all_done = False
                if args.exit_on_waiting and waiting_hits[cid] >= args.settle_checks:
                    any_waiting_stuck = True
            elif phase in {"stalled", "rpc_error"}:
                stable_terminal_hits[cid] = 0
                last_terminal_sig[cid] = None
                waiting_hits[cid] = 0
                all_done = False
            else:
                stable_terminal_hits[cid] = 0
                last_terminal_sig[cid] = None
                waiting_hits[cid] = 0
                all_done = False

        last_snapshots = snapshots

        if all_done:
            counts = _compute_phase_summary(last_snapshots)
            exit_reason = _classify_terminal_exit_reason(counts, len(last_snapshots))
            break
        if any_fatal_rpc:
            exit_reason = "rpc_error"
            break
        if any_waiting_stuck:
            exit_reason = "waiting_user"
            break
        if any_stalled and getattr(args, "exit_on_stalled", True):
            exit_reason = "stalled"
            break
        if time.monotonic() >= deadline:
            exit_reason = "timeout"
            break

        time.sleep(args.interval)

    if parent_cid:
        update_tracked_snapshots(parent_cid, last_snapshots)

    counts = _compute_phase_summary(last_snapshots)
    elapsed = round(time.monotonic() - start_ts, 2)

    # 若存在未完成项，输出一键续监命令（支持 --only-incomplete 与排除阻塞项建议）
    incomplete_cids = [
        s["conversation_id"]
        for s in last_snapshots
        if s["phase"] not in TERMINAL_PHASES
    ]
    blocked_cids = [
        s["conversation_id"]
        for s in last_snapshots
        if s["phase"] in {"waiting_user", "stalled"}
    ]

    summary: dict[str, Any] = {
        "exit_reason": exit_reason,
        "elapsed_seconds": elapsed,
        "total": len(last_snapshots),
        **counts,
        "conversations": last_snapshots,
    }
    if incomplete_cids:
        summary["resume_watch_command"] = _build_watch_command(
            incomplete_cids,
            parent_cid=parent_cid if not args.conversation_ids else "",
            batch_id=getattr(args, "batch_id", None) or "",
            only_incomplete=True,
        )
        if blocked_cids and len(incomplete_cids) > len(blocked_cids):
            summary["resume_excluding_blocked_command"] = _build_watch_command(
                incomplete_cids,
                parent_cid=parent_cid if not args.conversation_ids else "",
                batch_id=getattr(args, "batch_id", None) or "",
                only_incomplete=True,
                exclude=blocked_cids,
            )

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if exit_reason == "rpc_error" else 0


def cmd_batches(args: argparse.Namespace) -> int:
    """查看父对话历史派发批次，支持 --discover 通过 ListConversations 从本机 LS 反向找回。"""
    parent_cid = (
        getattr(args, "parent_id", None) or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ).strip()

    if args.discover:
        req: dict[str, Any] = {
            "pageSize": min(100, max(1, int(args.limit))),
            "includeArchived": bool(args.include_archived),
            "tags": ["dispatched"] + ([f"parent:{validate_safe_id(parent_cid, 'parent_id')}"] if parent_cid else []),
        }
        resp = conversation_rpc("ListConversations", req)
        raw_convs = resp.get("conversations") or []
        discovered: list[dict[str, Any]] = []
        for conv in raw_convs:
            if not isinstance(conv, dict):
                continue
            cid = str(conv.get("id") or "")
            meta = conv.get("metadata") or {}
            ann = conv.get("annotations") or {}
            state = conv.get("state") or {}
            title = str(ann.get("title") or state.get("summary") or cid).strip()
            tags = meta.get("tags") or []
            batch_tag = next((t[len("batch:") :] for t in tags if str(t).startswith("batch:")), "")
            discovered.append(
                {
                    "conversation_id": cid,
                    "title": title,
                    "link": format_conversation_link(title, cid),
                    "project_id": meta.get("projectId") or "outside-of-project",
                    "batch_id": batch_tag,
                    "tags": tags,
                    "run_state": state.get("runState") or "RUN_STATE_UNSPECIFIED",
                    "update_time": state.get("updateTime") or "",
                    "archived": bool(ann.get("archived", False)),
                }
            )
        print(
            json.dumps(
                {
                    "source": "ls_discover",
                    "parent_conversation_id": parent_cid,
                    "count": len(discovered),
                    "conversations": discovered,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not parent_cid:
        raise ValueError("请指定 --parent-id 或在 Antigravity 会话内运行（或使用 --discover 搜索全部派发会话）。")

    tracked = load_tracked_records(parent_cid)
    batches = tracked.get("batches") or []
    summaries: list[dict[str, Any]] = []
    for b in batches:
        convs = b.get("conversations") or []
        completed = sum(1 for c in convs if c.get("last_phase") == "completed")
        summaries.append(
            {
                "batch_id": b.get("batch_id", ""),
                "created_at": b.get("created_at", ""),
                "total": len(convs),
                "completed_cached": completed,
                "conversations": [
                    {
                        "conversation_id": c.get("conversation_id", ""),
                        "title": c.get("title", ""),
                        "link": format_conversation_link(
                            str(c.get("title") or c.get("conversation_id") or ""),
                            str(c.get("conversation_id") or ""),
                        ),
                        "project_name": c.get("project_name", ""),
                        "worktree_branch": c.get("worktree_branch", ""),
                        "last_phase": c.get("last_phase", ""),
                        "last_verdict": c.get("last_verdict", ""),
                    }
                    for c in convs
                ],
            }
        )

    print(
        json.dumps(
            {
                "source": "tracked_local",
                "parent_conversation_id": parent_cid,
                "batch_count": len(summaries),
                "batches": summaries,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    """安全批量归档派发子对话（通过 UpdateConversation annotations.archived=true，保留 transcript）。"""
    cids = collect_target_cids(args)
    parent_cid = (
        getattr(args, "parent_id", None) or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ).strip()
    tracked_map = _build_tracked_meta_map(parent_cid)
    archived_val = not bool(args.unarchive)

    results: list[dict[str, Any]] = []
    failed = 0
    for cid in cids:
        meta = tracked_map.get(cid) or {}
        if args.only_completed and meta.get("last_phase") != "completed":
            results.append(
                {
                    "conversation_id": cid,
                    "status": "skipped",
                    "reason": f"未处于已记录的 completed 状态（当前：{meta.get('last_phase') or '未知'}）",
                }
            )
            continue

        if args.dry_run:
            results.append(
                {
                    "conversation_id": cid,
                    "status": "dry_run",
                    "archived": archived_val,
                }
            )
            continue

        try:
            conversation_rpc(
                "UpdateConversation",
                {
                    "conversationId": cid,
                    "annotations": {"archived": archived_val},
                },
            )
            results.append(
                {
                    "conversation_id": cid,
                    "status": "archived" if archived_val else "unarchived",
                    "archived": archived_val,
                }
            )
        except Exception as exc:
            failed += 1
            results.append(
                {
                    "conversation_id": cid,
                    "status": "failed",
                    "error": str(exc),
                }
            )

    print(
        json.dumps(
            {
                "total": len(results),
                "failed": failed,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 1 if failed > 0 and failed == len(results) else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """一键自检 Python 版本、本机 LS /healthz、Token 存在性、RPC 可达性与插件完整性。"""
    py_ver = sys.version_info
    py_ok = (py_ver.major, py_ver.minor) >= (3, 9)

    raw_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")
    try:
        clean_addr = sanitize_ls_address(raw_addr)
    except ValueError:
        clean_addr = "(invalid loopback address)"
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    parent_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    project_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

    healthz = check_healthz(timeout=3.0)
    projects_check: dict[str, Any] = {"ok": False}
    conv_check: dict[str, Any] = {"ok": False}
    recommendations: list[str] = []

    if not py_ok:
        recommendations.append("请升级至 Python 3.9+ 运行本工具。")
    if not token:
        recommendations.append("未检测到 ANTIGRAVITY_CSRF_TOKEN；请在 Antigravity 会话终端内运行或导出有效令牌。")
    if not healthz.get("ok"):
        if healthz.get("sandbox_blocked"):
            recommendations.append("本机 LS 访问被终端沙箱拦截（HTTP 403），请在沙箱外重试。")
        else:
            recommendations.append("本机 Language Server /healthz 不可达，请确认 Antigravity 正在运行。")

    if healthz.get("ok"):
        try:
            projects = fetch_projects(include_sidecars=False)
            projects_check = {"ok": True, "project_count": len(projects)}
        except Exception as exc:
            projects_check = {"ok": False, "error": str(exc)}
            recommendations.append(f"ListProjects 调用失败：{exc}")

        try:
            resp = conversation_rpc("ListConversations", {"pageSize": 1}, timeout=5.0)
            conv_check = {
                "ok": True,
                "sample_count": len(resp.get("conversations") or []),
            }
        except Exception as exc:
            conv_check = {"ok": False, "error": str(exc)}
            recommendations.append(f"ConversationService/ListConversations 调用失败：{exc}")

    plugin_root = Path(__file__).resolve().parent.parent
    tracked_dir = get_tracking_dir()
    tracked_writable = True
    try:
        tracked_dir.mkdir(parents=True, exist_ok=True)
        probe = tracked_dir / f".doctor-probe-{os.getpid()}-{secrets.token_hex(2)}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError:
        tracked_writable = False
        recommendations.append(f"追踪目录不可写：{tracked_dir}")

    files_check = {
        "plugin_json": (plugin_root / "plugin.json").is_file(),
        "hooks_json": (plugin_root / "hooks.json").is_file(),
        "session_start_hook": (plugin_root / "hooks" / "session_start.py").is_file(),
        "rules_agents_md": (plugin_root / "rules" / "AGENTS.md").is_file(),
        "skill_md": (plugin_root / "skills" / "dispatch-conversations" / "SKILL.md").is_file(),
    }

    overall_ok = (
        py_ok
        and bool(healthz.get("ok"))
        and bool(projects_check.get("ok"))
        and bool(conv_check.get("ok"))
        and tracked_writable
        and all(files_check.values())
    )

    report = {
        "ok": overall_ok,
        "version": VERSION,
        "python": {
            "ok": py_ok,
            "version": f"{py_ver.major}.{py_ver.minor}.{py_ver.micro}",
            "minimum": "3.9",
        },
        "env": {
            "ls_address": clean_addr,
            "ls_address_sanitized": raw_addr.strip() != clean_addr if raw_addr.strip() else False,
            "csrf_token_present": bool(token),
            "csrf_token_length": len(token),
            "conversation_id_present": bool(parent_cid),
            "project_id": project_id or "(unset)",
            "app_data_dir": str(get_app_data_dir()),
        },
        "checks": {
            "healthz": healthz,
            "list_projects": projects_check,
            "list_conversations": conv_check,
            "tracked_dir_writable": tracked_writable,
            "plugin_files": files_check,
        },
        "recommendations": recommendations,
    }

    if args.format == "table":
        print(f"suggested-replies doctor v{VERSION} -> {'OK' if overall_ok else 'ISSUES FOUND'}")
        print(f"- Python: {report['python']['version']} ({'OK' if py_ok else 'FAIL'})")
        print(f"- LS Address: {clean_addr} | Token: {'present' if token else 'MISSING'}")
        print(f"- /healthz: {'OK' if healthz.get('ok') else 'FAIL'}")
        print(f"- ListProjects: {'OK' if projects_check.get('ok') else 'FAIL'}")
        print(f"- ListConversations: {'OK' if conv_check.get('ok') else 'FAIL'}")
        print(f"- Tracked dir writable: {'OK' if tracked_writable else 'FAIL'}")
        for rec in recommendations:
            print(f"  * 建议：{rec}")
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if overall_ok else 1


def build_parser() -> argparse.ArgumentParser:
    """构建 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        description=f"Antigravity 跨项目/子对话批量派发与监听工具（v{VERSION}）"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list-projects", help="列出左侧已注册项目")
    p_list.add_argument("--all", action="store_true", help="包含 sidecar 与默认 CLI 项目")
    p_list.add_argument("--format", choices=["json", "table"], default="json")
    p_list.set_defaults(func=cmd_list_projects)

    p_res = sub.add_parser("resolve", help="解析目标路径或项目名对应的 projectId")
    p_res.add_argument("--target", required=True, help="项目名、projectId、本地路径或 current")
    p_res.set_defaults(func=cmd_resolve)

    p_spawn = sub.add_parser("spawn", help="按 JSON 规格批量拉起对话并落盘追踪记录")
    p_spawn.add_argument("--spec-file", help="JSON 规格文件路径；省略时从 stdin 读取")
    p_spawn.add_argument("--parent-id", help="指定父对话 ID（默认取 ANTIGRAVITY_CONVERSATION_ID）")
    p_spawn.add_argument("--dry-run", action="store_true", help="仅解析目标项目与请求体，不实际创建对话")
    p_spawn.add_argument("--fail-fast", action="store_true", help="遇到单任务创建失败立即中止后续创建（已创建项仍落盘）")
    p_spawn.set_defaults(func=cmd_spawn)

    p_status = sub.add_parser("status", help="查询指定子对话或本对话派发批次的实时状态")
    p_status.add_argument("conversation_ids", nargs="*", help="待查询的 conversationId；留空则读取本对话追踪记录")
    p_status.add_argument("--parent-id", help="指定父对话 ID（默认取 ANTIGRAVITY_CONVERSATION_ID）")
    p_status.add_argument("--batch-id", help="指定追踪批次 ID（默认最新批次）")
    p_status.add_argument("--all-batches", action="store_true", help="查询该父对话历史所有批次")
    p_status.add_argument("--only-incomplete", action="store_true", help="仅查询未标记完成的子对话")
    p_status.add_argument("--exclude", action="append", default=[], help="排除指定 conversationId（可重复或逗号分隔）")
    p_status.add_argument("--max-chars", type=int, default=800, help="最终回复摘录最大字符数")
    p_status.set_defaults(func=cmd_status)

    p_watch = sub.add_parser("watch", help="后台监听一批子对话直至全部进入终态并输出汇总 JSON")
    p_watch.add_argument("conversation_ids", nargs="*", help="待监听的 conversationId；留空则监听本对话最近派发批次")
    p_watch.add_argument("--parent-id", help="指定父对话 ID（默认取 ANTIGRAVITY_CONVERSATION_ID）")
    p_watch.add_argument("--batch-id", help="指定追踪批次 ID（默认最新批次）")
    p_watch.add_argument("--all-batches", action="store_true", help="监听该父对话历史所有批次")
    p_watch.add_argument("--only-incomplete", action="store_true", help="仅续监未完成（非 completed）的子对话")
    p_watch.add_argument("--exclude", action="append", default=[], help="排除指定 conversationId（如已卡住的子对话）")
    p_watch.add_argument("--interval", type=float, default=3.0, help="轮询间隔秒数（默认 3 秒）")
    p_watch.add_argument("--timeout", type=float, default=1800.0, help="最长监听秒数（默认 1800 秒）")
    p_watch.add_argument("--settle-checks", type=int, default=2, help="终态三元组连续稳定确认次数（默认 2 次）")
    p_watch.add_argument("--start-grace", type=float, default=60.0, help="冷启动无回复宽限秒数（默认 60 秒）")
    p_watch.add_argument("--stall-timeout", type=float, default=180.0, help="运行/空闲无推进停滞判定秒数（默认 180 秒）")
    p_watch.add_argument("--max-rpc-failures", type=int, default=5, help="单会话连续 RPC 瞬时失败容错阈值（默认 5 次）")
    p_watch.add_argument(
        "--exit-on-waiting",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="遇到子对话卡在 waiting_user 人工审批/提问时立即退出提醒父对话（默认开启）",
    )
    p_watch.add_argument(
        "--exit-on-stalled",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="遇到子对话停滞超过阈值（含疑似等待命令审批）时退出提醒父对话（默认开启）",
    )
    p_watch.add_argument("--max-chars", type=int, default=1000, help="最终回复摘录最大字符数")
    p_watch.set_defaults(func=cmd_watch)

    p_batches = sub.add_parser("batches", help="列出历史派发批次，或从本机 LS 反向找回派发子对话")
    p_batches.add_argument("--parent-id", help="指定父对话 ID（默认取 ANTIGRAVITY_CONVERSATION_ID）")
    p_batches.add_argument("--discover", action="store_true", help="通过 ListConversations 反向找回带 dispatched 标签的会话")
    p_batches.add_argument("--include-archived", action="store_true", help="--discover 时包含已归档会话")
    p_batches.add_argument("--limit", type=int, default=50, help="--discover 最大返回条数（默认 50，最大 100）")
    p_batches.set_defaults(func=cmd_batches)

    p_archive = sub.add_parser("archive", help="批量归档（或取消归档）派发子对话（非破坏性，保留 transcript）")
    p_archive.add_argument("conversation_ids", nargs="*", help="待归档的 conversationId；留空则取本对话追踪批次")
    p_archive.add_argument("--parent-id", help="指定父对话 ID（默认取 ANTIGRAVITY_CONVERSATION_ID）")
    p_archive.add_argument("--batch-id", help="指定追踪批次 ID（默认最新批次）")
    p_archive.add_argument("--all-batches", action="store_true", help="操作该父对话历史所有批次")
    p_archive.add_argument("--only-completed", action="store_true", help="仅归档已记录为 completed 的子对话")
    p_archive.add_argument("--exclude", action="append", default=[], help="排除指定 conversationId")
    p_archive.add_argument("--unarchive", action="store_true", help="取消归档（archived=false）")
    p_archive.add_argument("--dry-run", action="store_true", help="仅预览待归档列表，不实际修改")
    p_archive.set_defaults(func=cmd_archive)

    p_doc = sub.add_parser("doctor", help="自检运行环境、本机 LS 连通性与插件健康状态")
    p_doc.add_argument("--format", choices=["json", "table"], default="json")
    p_doc.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        err_payload: dict[str, Any] = {"error": str(exc)}
        if isinstance(exc, RpcError):
            if exc.status_code is not None:
                err_payload["status_code"] = exc.status_code
            if exc.diagnosis:
                err_payload["diagnosis"] = exc.diagnosis
            if exc.is_sandbox_blocked:
                err_payload["sandbox_blocked"] = True
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
