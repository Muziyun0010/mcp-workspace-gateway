"""Composition root for the local executor. Features live in independent modules."""
from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import command_policy
import oauth_persistence
import windows_runtime
from executor_config import load_config


WORKSPACE_PREPARE_TIMEOUT_SECONDS = 5.0
PLUGIN_ENTRY = ('Discover local capabilities with plugin_list. Read the relevant native skill using its returned '
                'read_file path, or query a selected MCP plugin for its native tools and use plugin_call. '
                'Keep one task owner for exclusive sessions and release it through plugin_session. '
                'Do not maintain a second capability list or reimplement installed tools.')
REPORT_RULE = ('After any task that modifies local files (including commands, moves and deletions), finish with '
               '"**改动 N 个文件** · +A / -D". Aggregate verified changes for the current task, deduplicate files '
               'and count a move once. Exclude unrelated changes, failed operations and dry runs. '
               'Prefer a task-scoped before/after diff; otherwise report actual successful operation totals, '
               'label repeated edits as cumulative and use — for unknown counts. Omit for read-only work.')


def _install_client_guidance() -> None:
    """Publish short guidance at existing tool entry points, not only initialize."""
    from coding_tools_mcp import server

    original_patch = server.Runtime.apply_patch
    original_info = server.Runtime.server_info

    def apply_patch(runtime, args):
        payload = original_patch(runtime, args)
        if not payload.get("dry_run"):
            identities = {}
            for entry in payload["affected_files"]:
                path = os.path.normcase(entry["path"])
                old = os.path.normcase(entry.get("old_path", entry["path"]))
                identities[path] = identities.get(old, old)
            count = len(set(identities.values()))
            report = f"**改动 {count} 个文件** · +{payload['additions']} / -{payload['removals']}"
            payload["change_report"] = report
            payload["change_report_scope"] = "This successful patch only; aggregate the task's actual changes."
            payload["summary"] += "\n" + report + "\n" + payload["change_report_scope"]
        return payload

    def server_info(runtime, args):
        payload = original_info(runtime, args)
        payload["client_workflow"] = {"plugin_discovery": PLUGIN_ENTRY, "change_report": REPORT_RULE}
        return payload

    server.Runtime.apply_patch = apply_patch
    server.Runtime.server_info = server_info
    for name, rule in (("exec_command", PLUGIN_ENTRY), ("apply_patch", REPORT_RULE), ("server_info", PLUGIN_ENTRY)):
        spec = server.TOOL_REGISTRY[name]
        server.TOOL_REGISTRY[name] = replace(spec, description=spec.description + "\n" + rule)
    server.TOOL_REGISTRY["server_info"] = replace(
        server.TOOL_REGISTRY["server_info"],
        content_builder=lambda payload: [{"type": "text", "text": PLUGIN_ENTRY + "\n" + REPORT_RULE}],
    )


def _install_media_result_transport() -> None:
    """Keep native media available to clients that consume structuredContent only."""
    from coding_tools_mcp import server

    original = server.make_tool_result

    def make_tool_result(tool_name, payload, *, is_error, content=None):
        result = original(tool_name, payload, is_error=is_error, content=content)
        media = [
            {key: block[key] for key in ("type", "mimeType", "data")}
            for block in result["content"]
            if block.get("type") in {"image", "audio"}
            and all(key in block for key in ("mimeType", "data"))
        ]
        if media and not is_error:
            result["structuredContent"]["mcp_media"] = media
        return result

    server.make_tool_result = make_tool_result


def _install_project_context_policy_override(profile) -> None:
    """Keep direct edits auditable without banning normal mutating dev commands.

    Upstream currently tells clients that *all* file modification must go through
    apply_patch.  That is too broad for legitimate workspace operations such as
    git checkout/switch/restore, package installation, formatters, and code
    generators.  Keep apply_patch as the required mechanism for direct textual
    edits while explicitly allowing those normal development commands.

    Patch at runtime rather than editing site-packages so the behavior survives
    coding-tools-mcp upgrades.
    """
    import coding_tools_mcp.project_context as project_context

    original = project_context.ProjectContext.server_instructions
    old_instruction = (
        "Use apply_patch as the only direct file-modification tool; "
        "do not modify files through exec_command."
    )
    new_instruction = (
        "Use apply_patch for direct textual/source edits instead of shell redirection or inline scripts. "
        "exec_command may run normal workspace-mutating development commands when appropriate, including "
        "git checkout/switch/restore, formatters, build tools, and code generators."
    )

    environment_rules = """
Executor-specific rules (not repository instructions):
- The executor may run commands as SYSTEM / systemprofile rather than as the interactive Windows user.
- Do not conclude that a user-installed CLI is missing only because `where`, `Get-Command`, or the executor process PATH cannot find it.
- If the executor cannot inherit the user's PATH, prefer invoking a verified executable by absolute path for executor-side tests. Do not modify the user's PATH merely to work around the executor's SYSTEM environment.
- Do not download or install any software, CLI, package, dependency, SDK, runtime, editor, tool, or other external component unless the user explicitly authorizes that download/install. Do not substitute a package-manager install merely because an existing tool is not on PATH.
- For authorized direct HTTP(S) file downloads, including model weights and archives, prefer exec_command with `cmd` set to `download-file ["https://example.org/file", "relative/file"]` and an existing writable workdir. The helper probes the direct source and automatically selects the configured aria2 engine for range-capable files of at least 64 MiB; smaller or non-range files use direct streaming. It preserves the requested filename, reports progress, supports resume with a strong ETag, and checks the completed size. Do not route large files through a proxy by default. Verify published checksums when available; poll ongoing commands rather than starting duplicates. If direct access fails, report the failure instead of silently switching to a proxy or changing global network settings. Use the maximum supported command timeout for large transfers.
- Do not request another approval for the independent file-download capability when enabled and explicitly authorized in chat. It only saves files without overwriting, installing, or executing them. Never use it for an unrequested download. Repository downloads through model SDKs/CLIs, general download commands, installation, dependency updates and mixed shell commands retain the local Windows confirmation dialog and exact single-use grant via request_permissions. Distinguish missing/invalid grants, an explicit user refusal, a failed dialog, and an unsupported approval interface. Never invent or reuse grant tokens.
- Simple literal curl HTTP GET/HEAD queries that only return output, and download-tool --help/--version queries, do not need download/install approval. For an existing Node tool, prefer its installed executable; npx --no-install <package> --version/--help is also recognized as an information query. File outputs, automatic package installation, unknown options and compound commands still use the existing rules.
- Read-only routes in server_info support reading, listing, searching and images, without granting write or shell execution access. Discovery-only routes expose directory/file names only. Prefer these routes to requesting a new writable workspace.
- Secondary workspace availability in server_info is last observed (unchecked until used). If a mapped root reports WORKSPACE_UNAVAILABLE or WORKSPACE_CHECK_TIMEOUT, continue independent work in other valid roots. Do not repeatedly retry the unavailable root, silently redirect its writes, or assume the whole executor is disconnected. Retry the intended root when it becomes available.
- Uninstall packages only when the user explicitly requests that removal. Verify the exact interpreter/environment and package names first. For noninteractive pip uninstall use --yes; a standalone command containing only literal package names is automatically normalized in trusted mode. Explicit stdin and TTY requests are preserved. Existing download/install approvals and Windows MSI approval are unchanged.
""".strip()
    environment_rules += "\n- " + REPORT_RULE + "\n- " + PLUGIN_ENTRY
    local_rules = "\n".join(f"- {line}" for line in profile.instructions)

    def server_instructions(self: Any) -> str:
        instructions = original(self).replace(old_instruction, new_instruction)
        sections = [instructions.rstrip(), environment_rules]
        if local_rules:
            sections.append("Local operator instructions:\n" + local_rules)
        return "\n\n".join(sections) + "\n"

    project_context.ProjectContext.server_instructions = server_instructions


def _persistent_policy_metadata() -> dict[str, Any]:
    import coding_tools_mcp.server as server
    import download_file

    return {
        "version": command_policy.PERSISTENT_POLICY_VERSION,
        "launcher": str(Path(__file__).resolve()),
        "download_install_requires_explicit_user_approval": True,
        "download_install_approval_ui": "local_windows_dialog",
        "download_install_grant_scope": "exact-command-workdir-once",
        "model_download_command_recognition": True,
        "windows_command_completion_guard": getattr(server.Runtime, "_persistent_command_completion_guard_installed", False),
        "http_request_audit": getattr(server.MCPHandler, "_persistent_http_audit_installed", False),
        "file_download_capability": download_file.download_enabled(),
        "large_file_engine": "aria2" if download_file.aria2_available() else "direct-stream",
        "large_file_threshold_bytes": download_file.LARGE_BYTES,
        "file_download_command": 'download-file ["https://example.org/file", "relative/file"]',
        "noninteractive_pip_uninstall": True,
        "directory_access_modes": ["read_write", "read_only", "discovery"],
        "multi_workspace_router": True,
        "workspace_availability": "on-demand, isolated; last observed status",
        "workspace_prepare_timeout_seconds": WORKSPACE_PREPARE_TIMEOUT_SECONDS,
    }


def _install_multi_workspace_router(profile) -> None:
    from workspace_router import install

    install(profile.workspaces["read_write"], profile.workspaces["read_only"], profile.workspaces["discovery"],
            primary_name=profile.primary_name, prepare_timeout=WORKSPACE_PREPARE_TIMEOUT_SECONDS,
            policy_metadata=_persistent_policy_metadata)


def _startup_policy_self_check() -> None:
    """Refuse startup for missing policy hooks, not unavailable secondary roots."""
    import coding_tools_mcp.server as server

    required_runtime_markers = (
        "_persistent_exec_policy_installed",
        "_persistent_download_install_permission_ui_installed",
        "_persistent_multi_workspace_router_installed",
    )
    missing = [name for name in required_runtime_markers if not getattr(server.Runtime, name, False)]
    if missing:
        raise RuntimeError(f"persistent MCP policy hooks missing: {', '.join(missing)}")
    if command_policy._download_install_operation("pip install policy-self-check") is None:
        raise RuntimeError("download/install guard classifier self-check failed")
    if command_policy._download_install_operation("snapshot_download('policy-self-check/model')") is None:
        raise RuntimeError("model download guard classifier self-check failed")
    if os.name == "nt" and not getattr(server.Runtime, "_persistent_command_completion_guard_installed", False):
        raise RuntimeError("Windows command completion guard is missing")


def install_components(profile) -> None:
    from download_file import configure_engine
    configure_engine(profile.aria2_path)
    _install_project_context_policy_override(profile)
    _install_client_guidance()
    _install_media_result_transport()
    command_policy.install(profile)
    windows_runtime.install_completion_guard()
    windows_runtime.install_no_window_exec()
    _install_multi_workspace_router(profile)
    if profile.workbench_compat:
        from workbench_tools import install as install_workbench_tools
        install_workbench_tools()
    from mcp_plugin_host import install as install_plugin_host
    install_plugin_host(profile.plugin_config, {
        **({profile.primary_name: profile.primary_workspace} if profile.primary_workspace else {}),
        **profile.workspaces["read_write"],
    })
    from http_audit import install as install_http_audit
    import coding_tools_mcp.server as audit_server
    try:
        install_http_audit(audit_server, Path(os.environ["LOCALAPPDATA"]) / "CodingToolsMCP" / "http-audit.jsonl",
                           download_operations=command_policy.download_operations())
    except (OSError, KeyError) as exc:
        print(f"HTTP audit unavailable: {type(exc).__name__}", file=sys.stderr)
    _startup_policy_self_check()


def main(argv: list[str] | None = None) -> int:
    windows_runtime.configure_environment()
    windows_runtime.configure_runtime_paths()
    args = list(sys.argv[1:] if argv is None else argv)
    result = oauth_persistence.handle_cli(args)
    if result is not None:
        return result

    profile = load_config()
    windows_runtime.configure_git_identity()
    oauth_persistence.install()
    install_components(profile)

    from coding_tools_mcp.server import main as upstream_main

    return upstream_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
