"""Local command policy, exact one-time approvals and command normalization."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from executor_config import ExecutorConfig
from workspace_router import _named_workspace_prefix


PERSISTENT_POLICY_VERSION = "2026-12-12.4"
# Set by install(); the module can also be used independently for classification.
NAMED_WORKSPACE_ROOTS: dict[str, Path] = {}
PRIMARY_WORKSPACE_ROOT: Path | None = None

DOWNLOAD_INSTALL_GRANT_ENV = "CODING_TOOLS_MCP_DOWNLOAD_INSTALL_GRANT"
DOWNLOAD_INSTALL_GRANT_MAX_SECONDS = 300
_download_install_grants: dict[str, tuple[str, float]] = {}
_download_install_grants_lock = threading.Lock()


_DOWNLOAD_INSTALL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Python package/dependency operation",
        re.compile(
            r"(?i)\b(?:pip|pip3)(?:\.exe)?\s+"
            r"(?:install|download|wheel)\b"
        ),
    ),
    (
        "Node package/dependency operation",
        re.compile(
            r"(?i)\b(?:npm|pnpm|yarn)(?:\.cmd|\.exe)?\s+(?:install|i|add|ci|update|upgrade)\b"
        ),
    ),
    (
        "npx package execution/download",
        re.compile(r"(?i)\bnpx(?:\.cmd|\.exe)?\b"),
    ),
    (
        "Windows package manager operation",
        re.compile(
            r"(?i)\b(?:winget|choco|scoop)(?:\.exe)?\s+(?:install|upgrade|update)\b"
        ),
    ),
    (
        ".NET/NuGet dependency operation",
        re.compile(
            r"(?i)\b(?:dotnet(?:\.exe)?\s+(?:restore|tool\s+(?:install|update)|add\s+package)"
            r"|nuget(?:\.exe)?\s+(?:install|restore|update))\b"
        ),
    ),
    (
        "Windows installer execution",
        re.compile(r"(?i)\b(?:msiexec(?:\.exe)?|[^\s\"']+\.msi)\b"),
    ),
    (
        "PowerShell/BITS download",
        re.compile(
            r"(?i)\b(?:Invoke-WebRequest|iwr|Start-BitsTransfer|DownloadFile|DownloadString|DownloadData)\b"
        ),
    ),
    (
        "command-line download client",
        re.compile(r"(?i)\b(?:curl|wget|aria2c)(?:\.exe)?\b"),
    ),
    (
        "Git external checkout",
        re.compile(r"(?i)\bgit(?:\.exe)?[\"']?\s+(?:clone|submodule\s+update|lfs\s+pull)\b"),
    ),
    (
        "Model repository download CLI",
        re.compile(
            r"(?i)\b(?:hf|huggingface-cli|modelscope)(?:\.exe|\.cmd)?[\"']?\s+download\b"
            r"|\b(?:huggingface_hub\.cli\.hf|huggingface_hub\.commands\.huggingface_cli|modelscope\.cli\.cli)\s+download\b"
            r"|\bollama(?:\.exe)?[\"']?\s+pull\b"
        ),
    ),
    (
        "Model repository download SDK",
        re.compile(
            r"(?i)\b(?:snapshot_download|hf_hub_download|model_file_download|"
            r"download_url_to_file|load_state_dict_from_url)\s*\("
        ),
    ),
)


_CURL_STDOUT_QUERY = re.compile(
    r'[ \t]*curl(?:\.exe)?(?P<args>'
    r'(?:[ \t]+(?:-[qIsSfiL]+|--(?:disable|head|silent|show-error|fail|fail-with-body|location|include|compressed)'
    r'|(?:--max-time|--connect-timeout)[ \t]+[0-9]+(?:\.[0-9]+)?|(?:-X|--request)[ \t]+(?:GET|HEAD)))*'
    r'[ \t]+(?:https?://[A-Za-z0-9._~:/?=@+\-]+|"https?://[A-Za-z0-9._~:/?=@+&\-]+"))[ \t]*'
)
_DOWNLOAD_TOOL_INFO = re.compile(
    r'[ \t]*(?:curl|wget|aria2c|npx)(?:\.exe|\.cmd)?[ \t]+--(?:version|help)[ \t]*'
)
_NPX_LOCAL_INFO = re.compile(
    r'[ \t]*npx(?:\.cmd|\.exe)?[ \t]+--no-install[ \t]+'
    r'(?:@[A-Za-z0-9._-]+/)?[A-Za-z0-9][A-Za-z0-9._-]*[ \t]+--(?:version|help)[ \t]*'
)


def _literal_curl_query(cmd: str) -> str | None:
    """Recognize a single stdout-only HTTP GET/HEAD, with startup config disabled."""
    match = _CURL_STDOUT_QUERY.fullmatch(cmd)
    if match is None:
        return None
    executable = "curl.exe" if os.name == "nt" else "curl"
    return executable + " --disable" + match.group("args")


def _download_install_operation(cmd: str) -> str | None:
    """Classify commands that can fetch/install external software or dependencies."""
    if (_literal_curl_query(cmd) is not None or _DOWNLOAD_TOOL_INFO.fullmatch(cmd)
            or _NPX_LOCAL_INFO.fullmatch(cmd)):
        return None
    for description, pattern in _DOWNLOAD_INSTALL_PATTERNS:
        if pattern.search(cmd):
            return description
    return None


# A plain named-package uninstall is already permitted by trusted mode.
# Normalize the noninteractive case without changing general command policy.
_PIP_UNINSTALL_COMMAND = re.compile(
    r'(?i)[ \t]*(?:(?:"[^"\r\n%&|<>^!]+[\\/]pip(?:3(?:\.\d+)?)?\.exe"|'
    r'(?:[^\s"%&|<>^!]+[\\/])?pip(?:3(?:\.\d+)?)?(?:\.exe)?)|'
    r'(?:"[^"\r\n%&|<>^!]+[\\/]python(?:3(?:\.\d+)?)?\.exe"|'
    r'(?:[^\s"%&|<>^!]+[\\/])?python(?:3(?:\.\d+)?)?(?:\.exe)?|py(?:\.exe)?(?:[ \t]+-3(?:\.\d+)?)?)[ \t]+-m[ \t]+pip)'
    r'[ \t]+uninstall(?:[ \t]+[A-Za-z0-9][A-Za-z0-9._-]*)+[ \t]*'
)


def _normalize_noninteractive_uninstall(cmd: str, args: dict[str, Any], permission_mode: str) -> str:
    if (permission_mode in {"trusted", "dangerous"} and not args.get("tty")
            and not args.get("stdin") and _PIP_UNINSTALL_COMMAND.fullmatch(cmd)):
        return cmd.rstrip() + " --yes"
    return cmd


def _approval_workdir(raw_workdir: Any, *, runtime_root: Path | None = None,
                      request_root: Path | None = None) -> str:
    """Canonicalize either a client approval request or an already-routed invocation."""
    text = str(raw_workdir or ".")
    if runtime_root is None:
        match = _named_workspace_prefix(text, NAMED_WORKSPACE_ROOTS)
        if match is not None:
            name, relative = match
            return str((NAMED_WORKSPACE_ROOTS[name] / relative).resolve(strict=False))
    # Child runtime arguments are already relative to their selected root.
    # A subdirectory named like another workspace must not be routed twice.
    path = Path(text)
    if path.is_absolute():
        return str(path.resolve(strict=False))
    root = (runtime_root or request_root or PRIMARY_WORKSPACE_ROOT or Path.cwd()).resolve(strict=False)
    return str((root / path).resolve(strict=False))


def _download_install_fingerprint(arguments: dict[str, Any], *, runtime_root: Path | None = None) -> str:
    """Bind a grant to the security-relevant parts of one exact invocation."""
    env = {
        str(key): str(value)
        for key, value in dict(arguments.get("env") or {}).items()
        if str(key) != DOWNLOAD_INSTALL_GRANT_ENV
    }
    payload = {
        "cmd": str(arguments.get("cmd", "")),
        "workdir": _approval_workdir(
            arguments.get("workdir", arguments.get("cwd", ".")),
            runtime_root=runtime_root,
        ),
        "env": env,
        "stdin": str(arguments.get("stdin", "")),
        "tty": bool(arguments.get("tty", False)),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _issue_download_install_grant(arguments: dict[str, Any], ttl_seconds: int) -> tuple[str, int]:
    ttl = max(1, min(int(ttl_seconds), DOWNLOAD_INSTALL_GRANT_MAX_SECONDS))
    token = secrets.token_urlsafe(32)
    fingerprint = _download_install_fingerprint(arguments)
    expires_at = time.monotonic() + ttl
    with _download_install_grants_lock:
        now = time.monotonic()
        expired = [key for key, (_, expiry) in _download_install_grants.items() if expiry <= now]
        for key in expired:
            _download_install_grants.pop(key, None)
        _download_install_grants[token] = (fingerprint, expires_at)
    return token, ttl


def _consume_download_install_grant(token: str, arguments: dict[str, Any], *, runtime_root: Path) -> str:
    if not token:
        return "missing"
    fingerprint = _download_install_fingerprint(arguments, runtime_root=runtime_root)
    with _download_install_grants_lock:
        record = _download_install_grants.pop(token, None)
    if record is None:
        return "invalid_or_consumed"
    expected_fingerprint, expires_at = record
    if expires_at <= time.monotonic():
        return "expired"
    if not secrets.compare_digest(expected_fingerprint, fingerprint):
        return "command_mismatch"
    return "granted"


def _show_download_install_approval(operation: str, arguments: dict[str, Any]) -> tuple[str, str]:
    """Require a real local-user click before issuing an install/download grant."""
    if os.name != "nt":
        return "APPROVAL_UNAVAILABLE", "Local Windows confirmation is unavailable on this platform."
    try:
        import ctypes

        cmd = str(arguments.get("cmd", ""))
        workdir = _approval_workdir(arguments.get("workdir", arguments.get("cwd", ".")))
        message = (
            "Coding Tools MCP 请求执行一次外部下载/安装操作。\n\n"
            f"类型：{operation}\n"
            f"工作目录：{workdir}\n\n"
            "命令：\n"
            f"{cmd}\n\n"
            "仅当这是你刚刚明确同意的操作时点击“是”。\n"
            "授权只对这条命令有效一次，且最多 5 分钟。"
        )
        MB_YESNO = 0x00000004
        MB_ICONWARNING = 0x00000030
        MB_DEFBUTTON2 = 0x00000100
        MB_SETFOREGROUND = 0x00010000
        MB_TOPMOST = 0x00040000
        IDYES = 6
        message_box = ctypes.WinDLL("user32", use_last_error=True).MessageBoxW
        result = message_box(
            None,
            message,
            "Coding Tools MCP - 下载/安装授权",
            MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2 | MB_SETFOREGROUND | MB_TOPMOST,
        )
        if int(result) == IDYES:
            return "GRANTED", ""
        if int(result) == 7:  # IDNO
            return "USER_DENIED", "The local user explicitly declined this download/install operation."
        return "APPROVAL_UNAVAILABLE", f"The local confirmation dialog did not return a user choice (result={result}, WinError={ctypes.get_last_error()})."
    except Exception as exc:
        return "APPROVAL_FAILED", f"The local confirmation dialog could not be opened ({type(exc).__name__})."


def _normalize_exec_workdir(workspace_root: Path, raw_path: str) -> str:
    """Convert an in-workspace absolute exec cwd to the relative form upstream accepts.

    File-oriented workspace paths remain relative-only.  This compatibility
    normalization is intentionally limited to exec_command's workdir/cwd so
    callers can pass the configured workspace path reported by server_info.
    Absolute paths outside the workspace are returned unchanged and therefore
    keep receiving the upstream ABSOLUTE_PATH_DENIED error.
    """
    path = Path(raw_path)
    if not path.is_absolute():
        return raw_path

    try:
        relative = path.resolve(strict=False).relative_to(workspace_root.resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return raw_path

    display = relative.as_posix()
    return display if display else "."


def _install_exec_policy() -> None:
    """One ordered command-policy hook, including final workdir normalization."""
    import coding_tools_mcp.server as server

    marker = "_persistent_exec_policy_installed"
    if getattr(server.Runtime, marker, False):
        return

    original_exec_command = server.Runtime.exec_command

    def dispatch(runtime: Any, args: dict[str, Any]) -> dict[str, Any]:
        for field in ("workdir", "cwd"):
            if field in args:
                args[field] = _normalize_exec_workdir(runtime.workspace.root, str(args[field]))
        return original_exec_command(runtime, args)

    def exec_command(self: Any, arguments: dict[str, Any]) -> dict[str, Any]:
        args = dict(arguments)
        env = dict(args.get("env") or {})
        grant = str(env.pop(DOWNLOAD_INSTALL_GRANT_ENV, "")).strip()
        if "env" in args or env:
            args["env"] = env

        cmd = str(args.get("cmd", ""))
        if cmd == "download-file" or cmd.startswith("download-file "):
            from download_file import build_download_command, download_enabled

            if not download_enabled() or not self.allow_network or self.permission_mode not in ("trusted", "dangerous"):
                raise server.ToolFailure("PERMISSION_REQUIRED", "The independent file-download capability is not enabled for this connection.", category="permission")
            if env or args.get("stdin") or args.get("tty") or grant:
                raise server.ToolFailure("INVALID_ARGUMENTS", "download-file does not accept environment overrides, stdin, TTY, or approval tokens.", category="validation")
            try:
                args["cmd"] = build_download_command(cmd, args, self.workspace.root)
            except (ValueError, OSError) as exc:
                raise server.ToolFailure("INVALID_ARGUMENTS", str(exc), category="validation") from exc
            return dispatch(self, args)

        operation = _download_install_operation(cmd)
        grant_status = _consume_download_install_grant(
            grant, args, runtime_root=self.workspace.root,
        ) if operation is not None else "not_required"
        if operation is not None and grant_status != "granted":
            raise server.ToolFailure(
                "PERMISSION_REQUIRED",
                (
                    f"Blocked {operation}: approval grant is {grant_status}. "
                    "Use request_permissions for this exact command and working directory to obtain "
                    "a local Windows confirmation, then retry with the returned one-time grant token. "
                    "For a user-authorized direct HTTP(S) file transfer, prefer the independent "
                    "download-file capability when enabled. This does not authorize installation."
                ),
                category="permission",
                retryable=True,
                details={
                    "permission": "destructive_command",
                    "reason": "download_install",
                    "policy": "local-user-click-required",
                    "policy_version": PERSISTENT_POLICY_VERSION,
                    "grant_env": DOWNLOAD_INSTALL_GRANT_ENV,
                    "operation": operation,
                    "approval_state": grant_status,
                },
            )
        if operation is None:
            query = _literal_curl_query(cmd)
            if query is not None:
                args["cmd"] = query
            elif not grant:
                args["cmd"] = _normalize_noninteractive_uninstall(cmd, args, self.permission_mode)
        return dispatch(self, args)

    server.Runtime.exec_command = exec_command
    setattr(server.Runtime, marker, True)


def _install_download_install_permission_ui() -> None:
    """Turn request_permissions into a local-user approval gate for installs/downloads."""
    import coding_tools_mcp.server as server

    marker = "_persistent_download_install_permission_ui_installed"
    if getattr(server.Runtime, marker, False):
        return

    original_request_permissions = server.Runtime.request_permissions

    def request_permissions(self: Any, args: dict[str, Any]) -> dict[str, Any]:
        requested = dict(args.get("arguments") or {})
        if str(args.get("tool_name", "")) != "exec_command":
            return original_request_permissions(self, args)

        operation = _download_install_operation(str(requested.get("cmd", "")))
        if operation is None:
            result = original_request_permissions(self, args)
            if (result.get("error") or {}).get("code") == "ELICITATION_UNSUPPORTED":
                result["error"]["message"] = (
                    "The client does not support this general permission-confirmation interface. "
                    "No user refusal has been received. Only recognized download/install commands "
                    "use the separate local Windows dialog."
                )
            return result

        requested["workdir"] = _approval_workdir(
            requested.get("workdir", requested.get("cwd", ".")), request_root=self.workspace.root,
        )
        approval_code, approval_message = _show_download_install_approval(operation, requested)
        if approval_code != "GRANTED":
            return {
                "ok": False,
                "status": {
                    "USER_DENIED": "denied",
                    "APPROVAL_UNAVAILABLE": "unsupported",
                }.get(approval_code, "failed"),
                "grant_id": None,
                "error": {
                    "code": approval_code,
                    "message": approval_message,
                    "category": "permission",
                    "retryable": False,
                    "details": {
                        "operation": operation,
                        "approval_method": "local_windows_dialog",
                        "policy_version": PERSISTENT_POLICY_VERSION,
                    },
                },
            }

        token, ttl = _issue_download_install_grant(requested, int(args.get("ttl_seconds", 300)))
        return {
            "ok": True,
            "status": "granted",
            "grant_id": token,
            "expires_in_seconds": ttl,
            "constraints": {
                "scope": "once",
                "operation": operation,
                "command_fingerprint": _download_install_fingerprint(requested),
                "grant_env": DOWNLOAD_INSTALL_GRANT_ENV,
                "policy_version": PERSISTENT_POLICY_VERSION,
            },
            "warnings": ["Grant is single-use and bound to the exact command and working directory."],
        }

    server.Runtime.request_permissions = request_permissions
    setattr(server.Runtime, marker, True)


def install(profile: ExecutorConfig) -> None:
    global NAMED_WORKSPACE_ROOTS, PRIMARY_WORKSPACE_ROOT
    NAMED_WORKSPACE_ROOTS = profile.workspaces["read_write"]
    PRIMARY_WORKSPACE_ROOT = profile.primary_workspace
    _install_exec_policy()
    _install_download_install_permission_ui()


def download_operations() -> frozenset[str]:
    return frozenset(name for name, _ in _DOWNLOAD_INSTALL_PATTERNS)
