"""Windows-specific runtime setup and upstream process compatibility."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any


# coding-tools-mcp's filtered child-process environment may omit these common
# Windows variables. Some Windows components keep paths such as
# "%SystemDrive%\ProgramData\Microsoft\Windows\Caches" in expandable-string
# form; if SystemDrive/ProgramData are missing, they can be treated as literal
# relative path segments and create a literal %SystemDrive% directory.
SHELL_ENV_SET = "CODING_TOOLS_MCP_SHELL_ENV_SET"


def executor_processes():
    """Discover the launcher, querying command lines only for Python processes."""
    import psutil

    launcher = os.path.normcase(str(Path(__file__).with_name("launcher.py")))
    found = []
    for proc in psutil.process_iter(["name"]):
        if (proc.info["name"] or "").lower() != "python.exe":
            continue
        try:
            args = proc.cmdline()
            if not any(os.path.normcase(arg) == launcher for arg in args[1:]):
                continue
            if "--workspace" not in args or "--port" not in args:
                continue
            port = int(args[args.index("--port") + 1])
            proc.create_time()  # Pin the identity before retaining the process.
            found.append((proc, port))
        except (psutil.Error, OSError, ValueError, IndexError):
            continue
    return found


def executor_listening(process, port):
    """Check the actual listener owned by this process, not an arbitrary open port."""
    import psutil

    return any(c.status == psutil.CONN_LISTEN and c.laddr
               and c.laddr.ip == "127.0.0.1" and c.laddr.port == port
               for c in process.net_connections(kind="tcp"))


def restart_executor(profile_path):
    """Stop the identified launcher, then wait for the new owned listener."""
    import psutil
    from executor_config import CONFIG_ENV, parse_config

    profile_path = Path(profile_path).absolute()
    raw = json.loads(profile_path.read_text(encoding="utf-8-sig"))
    profile = parse_config(raw, profile_path)
    launch = raw["launch"]
    port = launch["port"]
    python = os.path.expandvars(launch.get("python") or "") or shutil.which("python")
    if (profile.primary_workspace is None or not profile.primary_workspace.is_dir()
            or type(port) is not int or not 1 <= port <= 65535
            or launch["permission_mode"] not in {"safe", "trusted", "dangerous"}
            or not python or not Path(python).is_file()):
        raise ValueError("主工作区、端口、权限模式或 Python 配置无效")

    running = executor_processes()
    if len(running) > 1:
        raise RuntimeError("发现多个执行器进程，拒绝自动重启")
    if running:
        old, _ = running[0]
        try:
            old.terminate()
            old.wait(timeout=10)
        except psutil.NoSuchProcess:
            pass

    root = Path(__file__).resolve().parent
    env = {**os.environ, CONFIG_ENV: str(profile_path)}
    user_temp = str(Path(env["LOCALAPPDATA"]) / "Temp")
    for name in ("TEMP", "TMP", "TMPDIR"):
        env[name] = user_temp
    child = subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-File", str(root / "run-user.ps1")],
        cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
    )
    deadline = time.monotonic() + 20
    candidate = None
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise RuntimeError(f"执行器启动脚本提前退出（{child.returncode}）")
        if candidate is None or not candidate[0].is_running():
            found = executor_processes()
            if len(found) > 1:
                raise RuntimeError("启动时发现多个执行器进程")
            candidate = found[0] if found else None
        if candidate and candidate[1] == port:
            try:
                if executor_listening(*candidate):
                    return candidate
            except psutil.NoSuchProcess:
                candidate = None
        time.sleep(0.15)
    raise RuntimeError("执行器尚未建立监听端口，请检查启动状态")


def configure_environment() -> None:
    if os.name != "nt":
        return
    env = os.environ
    drive = env.get("SystemDrive") or "C:"
    system_root = Path(env.get("SystemRoot") or r"C:\Windows")
    profile = Path(env.get("USERPROFILE") or system_root / "System32" / "config" / "systemprofile")
    programs = env.get("ProgramFiles") or r"C:\Program Files"
    defaults = {
        "SystemDrive": drive,
        "ProgramData": r"C:\ProgramData",
        "USERPROFILE": str(profile),
        "HOMEDRIVE": profile.drive or drive,
        "HOMEPATH": str(profile)[len(profile.drive):] or "\\",
        "APPDATA": str(profile / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(profile / "AppData" / "Local"),
        "ProgramFiles": programs,
        "ProgramFiles(x86)": r"C:\Program Files (x86)",
        "ProgramW6432": programs,
    }
    # Windows environment names are case-insensitive. Use the same values for
    # the launcher and the upstream core-inheritance allowlist.
    required = {name: env.get(name) or value for name, value in defaults.items()}
    env.update(required)
    required.update(
        GCM_CREDENTIAL_STORE="dpapi",
        GCM_DPAPI_STORE_PATH=str(Path(env["LOCALAPPDATA"]) / "CodingToolsMCP" / "git-dpapi"),
    )
    try:
        settings = json.loads(env.get(SHELL_ENV_SET) or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{SHELL_ENV_SET} must be a JSON object") from exc
    if not isinstance(settings, dict):
        raise RuntimeError(f"{SHELL_ENV_SET} must be a JSON object")
    settings.update({name: value for name, value in required.items() if not settings.get(name)})
    env[SHELL_ENV_SET] = json.dumps(settings, separators=(",", ":"))


def install_completion_guard() -> None:
    """Distinguish a natural exit at the deadline from attempted termination."""
    if os.name != "nt":
        return
    import coding_tools_mcp.server as server

    marker = "_persistent_command_completion_guard_installed"
    if getattr(server.Runtime, marker, False):
        return

    original_make = server.Runtime._make_command
    original_terminate = server.terminate_process_group
    original_snapshot = server.CommandRun.snapshot_since_cursor

    def make_command(self: Any, process: Any, **kwargs: Any) -> Any:
        command = original_make(self, process, **kwargs)
        process._persistent_completion_lock = threading.RLock()
        process._persistent_termination_started = False
        return command

    def terminate_process_group(process: Any, signum: Any, *, force: bool = False) -> None:
        lock = getattr(process, "_persistent_completion_lock", None)
        if lock is None:
            return original_terminate(process, signum, force=force)
        with lock:
            if not force and process.poll() is not None:
                # The process exited between the watchdog's earlier poll and
                # its termination attempt. Do not send a signal to a finished job.
                return
            process._persistent_termination_started = True
            return original_terminate(process, signum, force=force)

    def snapshot_since_cursor(command: Any, max_output_bytes: int) -> dict[str, Any]:
        process = command.process
        lock = getattr(process, "_persistent_completion_lock", None)
        if lock is None:
            return original_snapshot(command, max_output_bytes)
        with lock:
            if command.timed_out and not process._persistent_termination_started and process.poll() is not None:
                command.timed_out = False
            payload = original_snapshot(command, max_output_bytes)
            if payload.get("timed_out") and not process._persistent_termination_started:
                code = process.poll()
                if code is None:
                    # A timeout flag was raised, but the terminating path has
                    # not yet acquired this lock. Keep the command pollable.
                    payload.update(status="running", timed_out=False)
                else:
                    command.timed_out = False
                    command.refresh_status()
                    payload.update(
                        status="terminated" if command.signal_name is not None else "exited",
                        exit_code=command.exit_code,
                        signal=command.signal_name,
                        timed_out=False,
                    )
            return payload

    server.Runtime._make_command = make_command
    server.terminate_process_group = terminate_process_group
    server.CommandRun.snapshot_since_cursor = snapshot_since_cursor
    setattr(server.Runtime, marker, True)


def install_no_window_exec() -> None:
    """Prevent non-TTY exec_command child consoles from flashing on Windows."""
    if os.name != "nt":
        return

    import coding_tools_mcp.server as server

    marker = "_persistent_no_window_exec_installed"
    if getattr(server, marker, False):
        return

    original = server.process_group_popen_kwargs

    def process_group_popen_kwargs() -> dict[str, Any]:
        kwargs = dict(original())
        flags = int(kwargs.get("creationflags", 0))
        flags |= int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        kwargs["creationflags"] = flags
        return kwargs

    server.process_group_popen_kwargs = process_group_popen_kwargs
    setattr(server, marker, True)


def configure_runtime_paths() -> None:
    """Keep service and per-workspace runtimes out of inherited child TMPs."""
    if os.name != "nt":
        return
    import tempfile

    profile = Path(os.environ["USERPROFILE"])
    user_temp = Path(os.environ["LOCALAPPDATA"]) / "Temp"
    if not profile.is_absolute() or not user_temp.is_absolute() or not user_temp.is_dir():
        raise RuntimeError("Cannot resolve the real Windows user temporary directory.")
    for name in ("TEMP", "TMP", "TMPDIR"):
        os.environ[name] = str(user_temp)
    # tempfile caches its first result, and TMPDIR takes precedence on Windows too.
    tempfile.tempdir = None
    # Upstream allocates an isolated <root>/<workspace hash>/<instance> for
    # every command manager. The base must not be inside any workspace,
    # including the read-only AppData discovery route.
    root_name = "CODING_TOOLS_MCP_RUNTIME_ROOT"
    if not os.environ.get(root_name, "").strip():
        os.environ[root_name] = str(profile / ".coding-tools-mcp-runtime")


def configure_git_identity() -> None:
    """Share only the real user's Git author identity across isolated homes."""
    if os.name != "nt":
        return
    settings = json.loads(os.environ.get(SHELL_ENV_SET) or "{}")
    if settings.get("GIT_CONFIG_GLOBAL"):
        return
    host_env = dict(os.environ, HOME=os.environ["USERPROFILE"])
    host_env.pop("GIT_CONFIG_GLOBAL", None)
    config = Path(os.environ["CODING_TOOLS_MCP_RUNTIME_ROOT"]) / "git-global.conf"
    try:
        identity = {}
        for key in ("user.name", "user.email"):
            result = subprocess.run(["git", "config", "--global", "--includes", "--get", key],
                                    env=host_env, capture_output=True, timeout=5,
                                    creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode == 0 and result.stdout.strip():
                identity[key] = result.stdout.decode("utf-8").rstrip("\r\n")
        if len(identity) == 2:
            config.parent.mkdir(parents=True, exist_ok=True)
            for key, value in identity.items():
                subprocess.run(["git", "config", "--file", str(config), "--replace-all", key, value],
                               check=True, capture_output=True, timeout=5,
                               creationflags=subprocess.CREATE_NO_WINDOW)
            settings["GIT_CONFIG_GLOBAL"] = str(config)
            os.environ[SHELL_ENV_SET] = json.dumps(settings, separators=(",", ":"))
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        print(f"Git identity inheritance unavailable: {type(exc).__name__}", file=sys.stderr)


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "--restart":
        raise SystemExit("Usage: windows_runtime.py --restart <profile>")
    process, port = restart_executor(sys.argv[2])
    print(f"Executor ready: PID {process.pid}, port {port}", flush=True)
