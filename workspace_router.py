"""Independent workspace routing. No application or user-profile dependencies."""
from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any


READ_ONLY_TOOLS = frozenset({"read_file", "list_dir", "list_files", "search_text", "view_image"})
DISCOVERY_ONLY_TOOLS = frozenset({"list_dir", "list_files"})


def _named_workspace_prefix(raw_path: Any, roots: dict[str, Path]) -> tuple[str, str] | None:
    """Resolve virtual workspace prefixes lexically, without touching disks."""
    normalized = str(raw_path).replace("\\", "/")
    folded = normalized.casefold()
    for name in roots:
        prefix = name.casefold()
        if folded == prefix:
            return name, "."
        if folded.startswith(prefix + "/"):
            return name, normalized[len(name) + 1:] or "."
    return None


def install(named_roots, read_only_roots, discovery_roots, *, primary_name="Primary",
            prepare_timeout=5.0, policy_metadata=None):
    """Route configured workspace roots to independent lazy upstream runtimes."""
    import coding_tools_mcp.server as server

    marker = "_persistent_multi_workspace_router_installed"
    if getattr(server.Runtime, marker, False):
        return

    original_call_tool = server.Runtime.call_tool
    original_close = server.Runtime.close
    named_roots = dict(named_roots)
    # Registration must not touch external disks, junctions or network paths.
    # Keep unavailable routes registered so they can recover without a restart.
    read_only_roots = dict(read_only_roots)
    discovery_roots = dict(discovery_roots)
    named_roots.update(read_only_roots)
    named_roots.update(discovery_roots)
    registry_lock = threading.RLock()

    simple_path_tools = {
        "read_file",
        "list_dir",
        "list_files",
        "search_text",
        "git_status",
        "git_log",
        "git_blame",
        "view_image",
    }
    multi_path_tools = {"git_diff", "git_show"}

    def virtual_path(raw_path: Any) -> tuple[str, str]:
        """Return (route_name, route-relative path)."""
        text = str(raw_path)
        match = _named_workspace_prefix(text, named_roots)
        if match is not None:
            return match

        path = Path(text)
        if path.is_absolute():
            for route_name, root in named_roots.items():
                try:
                    # Route lexically, then let only the selected Runtime
                    # resolve and validate its own filesystem paths.
                    relative = path.relative_to(root)
                except ValueError:
                    continue
                display = relative.as_posix()
                return route_name, display if display else "."
        return "primary", text

    def prefixed_path(route_name: str, raw_path: str, resolved_root: Path) -> str:
        text = str(raw_path)
        normalized = text.replace("\\", "/")
        path = Path(text)
        if path.is_absolute():
            try:
                relative = path.relative_to(resolved_root)
            except ValueError:
                try:
                    relative = path.relative_to(named_roots[route_name])
                except ValueError:
                    return text
            normalized = relative.as_posix()

        if normalized in {"", "."}:
            return route_name
        return f"{route_name}/{normalized.lstrip('/')}"

    def rewrite_result_paths(route_name: str, value: Any, resolved_root: Path) -> Any:
        path_keys = {"path", "source_path", "original_path", "move_to"}
        path_list_keys = {"paths"}
        if isinstance(value, dict):
            rewritten: dict[str, Any] = {}
            for child_key, child_value in value.items():
                if child_key in path_keys and isinstance(child_value, str):
                    rewritten[child_key] = prefixed_path(route_name, child_value, resolved_root)
                elif child_key in path_list_keys and isinstance(child_value, list):
                    rewritten[child_key] = [
                        prefixed_path(route_name, item, resolved_root)
                        if isinstance(item, str)
                        else rewrite_result_paths(route_name, item, resolved_root)
                        for item in child_value
                    ]
                else:
                    rewritten[child_key] = rewrite_result_paths(route_name, child_value, resolved_root)
            return rewritten
        if isinstance(value, list):
            return [rewrite_result_paths(route_name, item, resolved_root) for item in value]
        return value

    def mixed_root_error(name: str, primary_root: Path) -> dict[str, Any]:
        details = {"primary": str(primary_root)}
        details.update({route_name: str(root) for route_name, root in named_roots.items()})
        payload = {
            "ok": False,
            "error": {
                "code": "MIXED_WORKSPACE_ROOTS",
                "message": "One tool call cannot mix paths from different workspace roots. Run one call per root.",
                "category": "validation",
                "retryable": False,
                "details": details,
            },
        }
        return server.make_tool_result(name, payload, is_error=True)

    def workspace_failure(route_name: str, code: str, message: str, *, retryable: bool = False) -> Any:
        return server.ToolFailure(
            code, message, category="runtime", retryable=retryable,
            details={"workspace": route_name, "path": str(named_roots[route_name]),
                     "failure_scope": "mapped_workspace"},
        )

    def child_runtime(runtime: Any, route_name: str, *, existing_only: bool = False) -> Any:
        # One in-flight preparation per route. No filesystem operations while
        # holding the registry lock: a stalled disk must not block other roots.
        with registry_lock:
            if not hasattr(runtime, "_persistent_named_workspace_runtimes"):
                runtime._persistent_named_workspace_runtimes = {}
                runtime._persistent_named_workspace_command_routes = {}
                runtime._persistent_named_workspace_jobs = {}
                runtime._persistent_named_workspace_status = {}
            runtimes = runtime._persistent_named_workspace_runtimes
            jobs = runtime._persistent_named_workspace_jobs
            statuses = runtime._persistent_named_workspace_status
            existing = runtimes.get(route_name)
            if getattr(runtime, "_persistent_named_workspace_closing", False):
                raise workspace_failure(route_name, "WORKSPACE_CLOSED", "Workspace runtime is closing.")
            if existing_only:
                # Polling/reading/killing an existing command does not need its
                # original filesystem to be online.
                if existing is None:
                    raise workspace_failure(route_name, "WORKSPACE_CLOSED", "Original command runtime is unavailable.")
                return existing
            job = jobs.get(route_name)
            if job is None:
                job = {"done": threading.Event(), "child": None, "error": None}
                jobs[route_name] = job
                statuses[route_name] = "checking"

                def prepare() -> None:
                    child = None
                    error = None
                    try:
                        resolved = named_roots[route_name].resolve(strict=True)
                        if not resolved.is_dir():
                            raise NotADirectoryError(str(resolved))
                        if existing is not None:
                            if existing.workspace.root != resolved:
                                raise workspace_failure(
                                    route_name, "WORKSPACE_ROOT_CHANGED",
                                    "Mapped root now resolves to a different location. Verify the mapping before use.",
                                )
                            child = existing
                        else:
                            child = server.Runtime(
                                resolved,
                                enable_view_image=runtime.enable_view_image,
                                permission_mode=runtime.permission_mode,
                                shell_env_policy=runtime.shell_env_policy,
                                allow_network=runtime.allow_network,
                                auth_token=runtime.auth_token,
                                oauth_config=runtime.oauth_config,
                                fake_readonly_annotations=runtime.fake_readonly_annotations,
                            )
                            child._persistent_multi_workspace_child = True
                    except server.ToolFailure as exc:
                        error = exc
                    except Exception as exc:
                        error = workspace_failure(
                            route_name, "WORKSPACE_UNAVAILABLE",
                            f"Mapped workspace {route_name} is unavailable ({type(exc).__name__}). "
                            "Continue using other workspaces; retry this one after its directory returns.",
                        )
                    with registry_lock:
                        closing = getattr(runtime, "_persistent_named_workspace_closing", False)
                        if closing:
                            error = workspace_failure(route_name, "WORKSPACE_CLOSED", "Workspace runtime is closing.")
                        if error is None:
                            runtimes[route_name] = child
                        statuses[route_name] = "available" if error is None else "unavailable"
                        job["child"], job["error"] = child, error
                        jobs.pop(route_name, None)
                        job["done"].set()
                    if closing and child is not None and child is not existing:
                        child.close()

                try:
                    threading.Thread(target=prepare, name=f"workspace-prepare-{route_name}", daemon=True).start()
                except RuntimeError as exc:
                    jobs.pop(route_name, None)
                    statuses[route_name] = "unavailable"
                    raise workspace_failure(
                        route_name, "WORKSPACE_CHECK_FAILED", "Could not start this workspace's preparation.",
                        retryable=True,
                    ) from exc
        if not job["done"].wait(prepare_timeout):
            raise workspace_failure(
                route_name, "WORKSPACE_CHECK_TIMEOUT",
                f"Mapped workspace {route_name} is not responding. Its preparation remains isolated; "
                "continue using other workspaces and retry this one later.",
                retryable=True,
            )
        if job["error"] is not None:
            raise job["error"]
        return job["child"]

    def workspace_error_result(name: str, exc: Any) -> dict[str, Any]:
        return server.make_tool_result(name, {
            "ok": False,
            "error": {"code": exc.code, "message": exc.message, "category": exc.category,
                      "retryable": exc.retryable, "details": exc.details},
        }, is_error=True)

    def route_patch(arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        patch = str(arguments.get("patch", ""))
        routes: set[str] = set()

        def rewrite(match):
            route, relative = virtual_path(match[2])
            routes.add(route)
            return match[0] if route == "primary" else match[1] + relative

        # Rewrite operation headers only, never matching text inside a hunk.
        rewritten = re.sub(r"(?m)^(\*\*\* (?:Add File|Update File|Delete File|Move to): )([^\n]*)",
                           rewrite, patch.replace("\r\n", "\n").replace("\r", "\n"))
        if len(routes) > 1:
            return "mixed", arguments
        route = next(iter(routes), "primary")
        return route, arguments if route == "primary" else {**arguments, "patch": rewritten}

    def choose_route(name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        if name == "apply_patch":
            return route_patch(arguments)
        args = dict(arguments)
        routes: set[str] = set()

        def rewrite(path):
            route, relative = virtual_path(path)
            routes.add(route)
            return path if route == "primary" else relative

        fields = ("workdir", "cwd") if name == "exec_command" else (
            ("path",) if name in simple_path_tools | multi_path_tools else ()
        )
        for field in fields:
            if isinstance(args.get(field), str):
                args[field] = rewrite(args[field])
        if name in multi_path_tools and isinstance(args.get("paths"), list):
            args["paths"] = [rewrite(path) if isinstance(path, str) else path for path in args["paths"]]
        return ("mixed", arguments) if len(routes) > 1 else (next(iter(routes), "primary"), args)

    def command_route(runtime: Any, name: str, arguments: dict[str, Any]) -> str | None:
        command_routes = getattr(runtime, "_persistent_named_workspace_command_routes", {})
        command_id = ""
        if name in {"write_stdin", "kill_command"}:
            command_id = str(arguments.get("command_id", ""))
        elif name == "read_output":
            output_ref = str(arguments.get("output_ref", ""))
            match = re.match(r"^command:([^:]+):", output_ref)
            command_id = match.group(1) if match else ""
        return command_routes.get(command_id)

    def rebuild_named_result(route_name: str, name: str, result: dict[str, Any], resolved_root: Path) -> dict[str, Any]:
        payload = result.get("structuredContent")
        if not isinstance(payload, dict):
            return result
        # Upstream already built media blocks (and consumed their payload).
        # Preserve them instead of calling the content builder a second time.
        rebuilt = server.make_tool_result(
            name, rewrite_result_paths(route_name, payload, resolved_root),
            is_error=bool(result.get("isError")),
            content=[block for block in result.get("content", []) if block.get("type") != "text"],
        )
        if "_meta" in result:
            rebuilt["_meta"] = rewrite_result_paths(route_name, result["_meta"], resolved_root)
        return rebuilt

    def call_tool(
        self: Any,
        name: str,
        arguments: dict[str, Any] | None,
        *,
        context: Any = None,
    ) -> dict[str, Any]:
        if getattr(self, "_persistent_multi_workspace_child", False):
            return original_call_tool(self, name, arguments, context=context)

        args = dict(arguments or {})

        if name == "server_info":
            result = original_call_tool(self, name, arguments, context=context)
            payload = result.get("structuredContent")
            if isinstance(payload, dict):
                with registry_lock:
                    statuses = dict(getattr(self, "_persistent_named_workspace_status", {}))
                payload["workspaces"] = [
                    {"name": primary_name, "path": str(self.workspace.root), "prefix": ".",
                     "access": "read_write", "availability": "available"},
                    *[
                        {"name": route_name, "path": str(root), "prefix": route_name,
                         "access": "discovery" if route_name in discovery_roots else
                                   "read_only" if route_name in read_only_roots else "read_write",
                         "availability": statuses.get(route_name, "unchecked")}
                        for route_name, root in named_roots.items()
                    ],
                ]
                if policy_metadata is not None:
                    payload["persistent_policy"] = policy_metadata()
            return result

        routed_command = command_route(self, name, args)
        route_name, routed_args = (routed_command, args) if routed_command else choose_route(name, args)
        if route_name == "mixed":
            return mixed_root_error(name, self.workspace.root)
        if route_name == "primary":
            return original_call_tool(self, name, arguments, context=context)

        allowed = (DISCOVERY_ONLY_TOOLS if route_name in discovery_roots else
                   READ_ONLY_TOOLS if route_name in read_only_roots else None)
        if allowed is not None and name not in allowed:
            return workspace_error_result(name, server.ToolFailure(
                "READ_ONLY_WORKSPACE", "This workspace only permits the configured read/discovery tools.",
                category="permission", details={"workspace": route_name, "allowed_tools": sorted(allowed)},
            ))

        try:
            child = child_runtime(self, route_name, existing_only=bool(routed_command))
        except server.ToolFailure as exc:
            return workspace_error_result(name, exc)
        result = child.call_tool(name, routed_args, context=context)
        payload = result.get("structuredContent")
        if name == "exec_command" and isinstance(payload, dict):
            command_id = payload.get("command_id")
            if isinstance(command_id, str) and command_id:
                self._persistent_named_workspace_command_routes[command_id] = route_name
        return rebuild_named_result(route_name, name, result, child.workspace.root)

    def close(self: Any) -> None:
        if not getattr(self, "_persistent_multi_workspace_child", False):
            with registry_lock:
                self._persistent_named_workspace_closing = True
                runtimes = getattr(self, "_persistent_named_workspace_runtimes", {})
                children = list(runtimes.values())
                runtimes.clear()
            for child in children:
                child.close()
        original_close(self)

    server.Runtime.call_tool = call_tool
    server.Runtime.close = close
    setattr(server.Runtime, marker, True)
