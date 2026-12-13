"""Opt-in local MCP plugin host. Plugins remain independent processes/services."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import threading
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from mcp_session import open_session, list_all_tools


CONFIG_ENV = "CODING_TOOLS_MCP_PLUGIN_CONFIG"
START_TIMEOUT = 25
CALL_TIMEOUT = 125


class PluginError(Exception):
    pass


@dataclass(frozen=True)
class Plugin:
    name: str
    settings: dict
    allowed: frozenset[str]
    description: str = field(default="", compare=False)
    guide: str = field(default="", compare=False)
    roots: tuple = ()
    exclusive: bool = False


def config_path():
    explicit = os.environ.get(CONFIG_ENV)
    if explicit:
        return Path(explicit).expanduser()
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "CodingToolsMCP" / "plugins.json"


def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _string_map(value):
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


_PACKAGE_LAUNCHERS = {"npx", "npm", "pnpm", "yarn", "bunx", "uvx", "uv", "pip", "pipx",
                      "cmd", "powershell", "pwsh", "bash", "sh"}


def _check_entrypoint(command):
    if Path(command).stem.lower() in _PACKAGE_LAUNCHERS:
        raise PluginError("Use an installed MCP server entrypoint, not a package launcher or shell")


def default_plugin_data(directory, name):
    return Path(os.path.abspath(directory / "plugin_data" / name))


def parse_plugin(name, raw, allowed, directory, workspace_roots=None):
    if (not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name) or name.endswith(".")
            or Path(name).is_reserved() or not isinstance(raw, dict)):
        raise PluginError("Invalid plugin definition")
    if not _strings(allowed) or not allowed or any(not tool or tool == "*" for tool in allowed):
        raise PluginError("An explicit local tool allowlist is required")
    description, guide = raw.get("description", ""), raw.get("guide", "")
    if not isinstance(description, str) or not isinstance(guide, str):
        raise PluginError("Invalid plugin discovery metadata")
    names = raw.get("workspaceRoots", [])
    exclusive = raw.get("exclusive", False)
    if not _strings(names) or type(exclusive) is not bool:
        raise PluginError("Invalid workspaceRoots or exclusive setting")
    authorized = workspace_roots or {}
    if any(alias not in authorized for alias in names):
        raise PluginError("Plugin roots must name explicitly configured read-write workspaces")
    roots = tuple((alias, str(authorized[alias])) for alias in dict.fromkeys(names))
    if "manifest" in raw:
        manifest, server = raw["manifest"], raw.get("server", name)
        if not all(isinstance(value, str) and value for value in (manifest, server)):
            raise PluginError("A manifest path and server name are required")
        path = Path(os.path.abspath(directory / manifest))
        variables = raw.get("variables", {})
        if not _string_map(variables) or {"PLUGIN_ROOT", "PLUGIN_DATA", "CLAUDE_PLUGIN_ROOT"} & variables.keys():
            raise PluginError("Invalid manifest variables; use pluginRoot and pluginData for reserved paths")
        variables = dict(variables)
        for field, variable in (("pluginRoot", "PLUGIN_ROOT"), ("pluginData", "PLUGIN_DATA")):
            if field in raw:
                if not isinstance(raw[field], str) or not raw[field]:
                    raise PluginError("Invalid plugin directory")
                variables[variable] = os.path.abspath(directory / raw[field])
        variables.setdefault("PLUGIN_ROOT", str(path.parent))
        variables.setdefault("PLUGIN_DATA", str(default_plugin_data(directory, name)))
        variables["CLAUDE_PLUGIN_ROOT"] = variables["PLUGIN_ROOT"]
        settings = {"type": "manifest", "path": str(path), "server": server, "variables": variables}
        return Plugin(name, settings, frozenset(allowed), description, guide, roots, exclusive)
    kind = raw.get("type", "stdio" if "command" in raw else "streamable-http")
    if kind == "stdio":
        command = raw.get("command")
        args, env = raw.get("args", []), raw.get("env", {})
        if not isinstance(command, str) or not _strings(args) or not _string_map(env):
            raise PluginError("Invalid stdio configuration")
        # The gateway is not an installation mechanism. Package-manager
        # launchers and shell wrappers must be replaced with installed entrypoints.
        _check_entrypoint(command)
        path = Path(command)
        executable = str(directory / path) if path.is_absolute() or "/" in command or chr(92) in command else command
        cwd = raw.get("cwd", str(directory))
        if not isinstance(cwd, str):
            raise PluginError("Invalid MCP working directory")
        settings = {"type": kind, "command": executable, "args": args, "env": env,
                    "cwd": os.path.abspath(directory / cwd)}
    elif kind in {"http", "streamable-http"}:
        url, headers = raw.get("url"), raw.get("headers", {})
        if not isinstance(url, str) or not _string_map(headers):
            raise PluginError("Invalid HTTP configuration")
        parsed = urlsplit(url)
        if (parsed.scheme not in {"http", "https"} or parsed.hostname not in {"127.0.0.1", "::1"}
                or parsed.username is not None or parsed.password is not None or parsed.fragment):
            raise PluginError("Only explicit loopback MCP HTTP endpoints are supported")
        settings = {"type": "streamable-http", "url": url, "headers": headers}
    else:
        raise PluginError("Unsupported MCP transport")
    return Plugin(name, settings, frozenset(allowed), description, guide, roots, exclusive)


def read_manifest(path):
    """Read the installed manifest, without launching any server."""
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        servers = document.get("mcpServers", document)
        if not isinstance(servers, dict):
            raise ValueError
        return servers
    except (OSError, ValueError, TypeError, AttributeError):
        raise PluginError("Cannot read the configured MCP manifest") from None


def manifest_settings(plugin):
    """Read only the chosen installed server definition, on its own worker."""
    reference = plugin.settings
    try:
        servers = read_manifest(reference["path"])
        raw = servers[reference["server"]]
        if not isinstance(raw, dict) or "manifest" in raw:
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise PluginError("Cannot read the configured MCP server from its local manifest") from None

    used = set()

    def expand(value):
        if isinstance(value, str):
            def substitute(match):
                if match[1] not in reference["variables"]:
                    raise PluginError(f"Unconfigured plugin manifest variable: {match[1]}")
                used.add(match[1])
                return reference["variables"][match[1]]
            return re.sub(r"\$\{([^}]+)\}", substitute, value)
        if isinstance(value, list):
            return [expand(item) for item in value]
        if isinstance(value, dict):
            return {key: expand(item) for key, item in value.items()}
        return value

    # Use exactly the same transport validation and launch restrictions as a
    # directly configured server. Package hooks and other manifest fields are ignored.
    settings = parse_plugin(plugin.name, expand(raw), list(plugin.allowed),
                            Path(reference["variables"]["PLUGIN_ROOT"])).settings
    if "PLUGIN_DATA" in used:
        settings["data_dir"] = reference["variables"]["PLUGIN_DATA"]
    return settings


def prepare_settings(plugin):
    """Only the selected plugin's worker touches its executable and directory."""
    settings = manifest_settings(plugin) if plugin.settings["type"] == "manifest" else dict(plugin.settings)
    # Roots describe grants, not current disk availability. The server checks
    # the selected path when used; unrelated mapped drives cannot block startup.
    settings["roots"] = plugin.roots
    if settings["type"] == "stdio":
        executable = shutil.which(settings["command"])
        if not executable or not Path(executable).is_file():
            raise PluginError("Configured MCP executable is not installed")
        _check_entrypoint(executable)
        if not Path(settings["cwd"]).is_dir():
            raise PluginError("Configured MCP working directory is unavailable")
        settings["command"] = executable
    if data_dir := settings.pop("data_dir", None):
        try:
            Path(data_dir).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PluginError(f"Cannot prepare plugin data directory: {data_dir}") from exc
    return settings


def load_plugins(path, workspace_roots=None):
    """Load MCP registrations, tool authorization and skill discovery roots."""
    try:
        document = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}, {}, []
    except (OSError, ValueError) as exc:
        raise PluginError("Cannot read local plugin configuration") from exc
    return parse_registry(document, path.parent, workspace_roots)


def parse_registry(document, directory, workspace_roots=None):
    """Validate the registry in memory, including explicit enablement."""
    if not isinstance(document, dict):
        raise PluginError("Invalid local plugin configuration")
    definitions, permissions = document.get("mcpServers", {}), document.get("allowTools", {})
    if not isinstance(definitions, dict) or not isinstance(permissions, dict):
        raise PluginError("mcpServers and allowTools must be objects")
    plugins, errors = {}, {}
    for name, allowed in permissions.items():
        if not allowed:  # Disabled by default, even if a manifest declares a server.
            continue
        try:
            raw = definitions.get(name)
            enabled = raw.get("enabled", True) if isinstance(raw, dict) else True
            if type(enabled) is not bool:
                raise PluginError("enabled must be a boolean")
            if enabled:
                plugins[name] = parse_plugin(name, raw, allowed, directory, workspace_roots)
        except (PluginError, OSError, ValueError) as exc:
            errors[name] = str(exc) if isinstance(exc, PluginError) else "Invalid plugin configuration"
    return plugins, errors, document.get("skillRoots", [])


def discover_skills(runtime, roots, plugins):
    """Read only native skill metadata through the existing workspace routes."""
    import yaml

    skills, errors, seen = [], {}, set()
    if not _strings(roots) or any(not root.strip() for root in roots):
        return skills, {"skillRoots": "Expected a list of workspace-readable directory paths"}

    def read(tool, args):
        result = runtime.call_tool(tool, args)
        return result.get("structuredContent") or {}

    for root in dict.fromkeys(roots):
        listing = read("list_dir", {"path": root, "include_ignored": True})
        if not listing.get("ok", True):
            errors[root] = listing["error"]["message"]
            continue
        if listing.get("truncated"):
            errors[root] = "Skill directory listing was truncated"
        for entry in listing.get("entries", []):
            if entry["type"] != "directory":
                continue
            directory = entry["path"].rstrip("/")
            path = directory + "/SKILL.md"
            source = read("read_file", {"path": path, "max_bytes": 32768, "max_lines": 128})
            if not source.get("ok", True):
                if source["error"]["code"] != "NOT_FOUND":
                    errors[path] = source["error"]["message"]
                continue
            try:
                lines = source["content"].lstrip("\ufeff").splitlines()
                if not lines or lines[0] != "---":
                    raise ValueError("Missing YAML frontmatter")
                metadata = yaml.safe_load("\n".join(lines[1:lines.index("---", 1)]))
                if not isinstance(metadata, dict):
                    raise ValueError("Expected a metadata mapping")
                name, description = metadata.get("name"), metadata.get("description")
                if name != entry["name"] or not isinstance(description, str) or not description.strip():
                    raise ValueError("Expected the skill directory name and a nonempty description")
            except (ValueError, yaml.YAMLError) as exc:
                errors[path] = f"Invalid skill metadata ({type(exc).__name__})"
                continue
            path = source["path"]
            identity = os.path.normcase(path)
            if identity in seen:
                continue
            seen.add(identity)
            skill = {"name": name, "description": description.strip(), "path": path}
            related = [plugin.name for plugin in plugins.values()
                       if os.path.normcase(plugin.guide).startswith(os.path.normcase(directory + "/"))]
            if related:
                skill["related_plugins"] = related
            skills.append(skill)
    return skills, errors


class Session:
    """One reusable SDK session per plugin; each has an independent event loop."""
    def __init__(self, plugin, owner=None):
        self.plugin = plugin
        self.owner = owner
        self.ready = threading.Event()
        self.finished = threading.Event()
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.loop = self.stop_event = self.client = None
        self.failure = None
        self.thread = threading.Thread(target=self._run, name=f"mcp-plugin-{plugin.name}", daemon=True)
        self.thread.start()

    def _run(self):
        try:
            asyncio.run(self._serve())
        except Exception as exc:
            self.failure = str(exc) if isinstance(exc, PluginError) else f"Plugin session failed ({type(exc).__name__})"
        finally:
            self.finished.set()
            self.ready.set()

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        self.stop_event = asyncio.Event()
        if self.stopping.is_set():
            return
        async with open_session(prepare_settings(self.plugin)) as client:
            self.client = client
            self.ready.set()
            if not self.stopping.is_set():
                await self.stop_event.wait()

    async def _request(self, tool, arguments):
        if tool is None:
            return await list_all_tools(self.client)
        return await self.client.call_tool(tool, arguments)

    def request(self, tool=None, arguments=None):
        if not self.ready.wait(START_TIMEOUT):
            self.close()
            raise PluginError("Plugin startup timed out")
        from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
        from mcp.shared.exceptions import McpError
        from mcp.types import CONNECTION_CLOSED

        with self.lock:
            if self.finished.is_set() or self.stopping.is_set() or self.client is None:
                raise PluginError(self.failure or "Plugin session is unavailable")
            coroutine = self._request(tool, arguments)
            try:
                future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
            except RuntimeError:
                coroutine.close()
                raise PluginError("Plugin session is unavailable") from None
            try:
                return future.result(timeout=CALL_TIMEOUT)
            except FutureTimeout:
                future.cancel()
                raise PluginError("Plugin request timed out; check its result before repeating a write") from None
            except McpError as exc:
                if exc.error.code == CONNECTION_CLOSED:
                    self.close()
                raise PluginError(f"Plugin RPC error ({exc.error.code}); check its result before repeating a write") from None
            except (BrokenResourceError, ClosedResourceError, EndOfStream):
                self.close()
                raise PluginError("Plugin transport closed; check its result before repeating a write") from None
            except Exception as exc:
                raise PluginError(f"Plugin request failed ({type(exc).__name__}); check its result before repeating a write") from None

    def close(self, *, wait=True):
        self.stopping.set()
        if self.loop is not None and self.stop_event is not None:
            try:
                self.loop.call_soon_threadsafe(self.stop_event.set)
            except RuntimeError:
                pass
        if wait:
            self.thread.join(timeout=3)


class PluginHost:
    def __init__(self, path, workspace_roots=None):
        self.path = Path(path)
        self.workspace_roots = dict(workspace_roots or {})
        self.sessions = {}
        self.closed = False
        self.lock = threading.Lock()

    def catalog(self):
        with self.lock:
            return self._catalog()

    def _catalog(self):
        if self.closed:
            raise PluginError("Plugin host is closed")
        plugins, errors, skill_roots = load_plugins(self.path, self.workspace_roots)
        for name, session in list(self.sessions.items()):
            if session.finished.is_set():
                del self.sessions[name]
            elif plugins.get(name) != session.plugin:
                session.close(wait=False)
        return plugins, errors, skill_roots

    def request(self, name, tool=None, arguments=None, owner=None):
        with self.lock:
            plugins, errors, _ = self._catalog()
            if name not in plugins:
                raise PluginError(errors.get(name, "Plugin is not locally enabled"))
            plugin = plugins[name]
            if tool is not None and plugin.exclusive and not owner:
                raise PluginError("This plugin requires a stable task owner; reuse it for every call")
            if tool is not None and tool not in plugin.allowed:
                raise PluginError("Tool is not on this plugin's local allowlist")
            session = self.sessions.get(name)
            if session is None:
                session = self.sessions[name] = Session(plugin, owner if tool is not None else None)
            elif session.stopping.is_set():
                raise PluginError("Previous plugin session is still closing")
            elif tool is not None and plugin.exclusive:
                if session.owner is not None and session.owner != owner:
                    raise PluginError("Plugin session is occupied by another task; do not replace or close it")
                session.owner = owner
        result = session.request(tool, arguments)
        if tool is None:
            return [item.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for item in result.tools if item.name in plugin.allowed]
        return result.model_dump(mode="json", by_alias=True, exclude_none=True)

    def session_status(self, name, *, close=False, owner=None):
        with self.lock:
            self._catalog()
            session = self.sessions.get(name)
            if session is None:
                return {"active": False}
            if close:
                if session.plugin.exclusive and session.owner is not None and session.owner != owner:
                    raise PluginError("Only the task holding this session may release it")
                session.close(wait=False)
            return {"active": not session.finished.is_set(),
                    "closing": session.stopping.is_set(), "owner": session.owner}

    def close(self):
        with self.lock:
            self.closed = True
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for session in sessions:
            session.close()


def install(path=None, workspace_roots=None):
    from coding_tools_mcp import server
    from extension_registry import register

    path = config_path() if path is None or os.environ.get(CONFIG_ENV) else Path(path)
    host_lock = threading.Lock()
    string = {"type": "string", "minLength": 1}
    schemas = {
        "plugin_list": server.object_schema({"plugin": string, "owner": string}),
        "plugin_call": server.object_schema(
            {"plugin": string, "tool": string, "arguments": {"type": "object"}, "owner": string},
            ["plugin", "tool", "arguments"]),
        "plugin_session": server.object_schema(
            {"plugin": string, "owner": string, "action": {"type": "string", "enum": ["status", "close"]}},
            ["plugin", "action"]),
    }

    def get_host(runtime):
        with host_lock:
            if not hasattr(runtime, "_local_plugin_host"):
                runtime._local_plugin_host = PluginHost(path, workspace_roots)
            return runtime._local_plugin_host

    def close_host(runtime):
        with host_lock:
            host = getattr(runtime, "_local_plugin_host", None)
        if host is not None:
            host.close()

    def require_trusted(runtime):
        if runtime.permission_mode not in {"trusted", "dangerous"} or not runtime.allow_network:
            raise server.ToolFailure("PLUGIN_PERMISSION", "Local MCP plugins require a trusted, network-enabled connection.", category="permission")

    def plugin_list(runtime, args):
        require_trusted(runtime)
        host = get_host(runtime)
        try:
            if "plugin" in args:
                tools = host.request(args["plugin"], owner=args.get("owner"))
                return {"tools": tools, "summary": json.dumps(tools, ensure_ascii=False)}
            plugins, errors, skill_roots = host.catalog()
            entries = [{"name": p.name, "transport": p.settings["type"], "allowed_tool_count": len(p.allowed)}
                       for p in plugins.values()]
            for entry, plugin in zip(entries, plugins.values()):
                entry["exclusive"] = plugin.exclusive
                entry["workspace_roots"] = [name for name, _ in plugin.roots]
                if plugin.description:
                    entry["description"] = plugin.description
                if plugin.guide:
                    entry["guide"] = plugin.guide
            skills, skill_errors = discover_skills(runtime, skill_roots, plugins)
            summary = {"plugins": entries, "skills": skills, "configuration_errors": errors,
                       "skill_errors": skill_errors}
            return {**summary, "summary": json.dumps(summary, ensure_ascii=False)}
        except PluginError as exc:
            raise server.ToolFailure("PLUGIN_UNAVAILABLE", str(exc), category="runtime") from exc

    def plugin_call(runtime, args):
        require_trusted(runtime)
        try:
            native = get_host(runtime).request(args["plugin"], args["tool"], args["arguments"], args.get("owner"))
        except PluginError as exc:
            raise server.ToolFailure("PLUGIN_CALL_FAILED", str(exc), category="runtime") from exc
        failed = native.get("isError", False)
        content = native.get("content", [])
        result = native.get("structuredContent")
        if result is None:
            result = [block for block in content if block.get("type") == "text"] or None
        payload = {"ok": not failed, "plugin": args["plugin"], "tool": args["tool"],
                   "result": result, "_plugin_content": content}
        if failed:
            payload["error"] = {"code": "PLUGIN_TOOL_ERROR", "message": "The native MCP tool reported an error.", "category": "runtime", "retryable": False, "details": {}}
        elif payload["result"] is not None and not payload["_plugin_content"]:
            payload["summary"] = json.dumps(payload["result"], ensure_ascii=False)
        else:
            payload["summary"] = f'{args["plugin"]}/{args["tool"]} completed.'
        return payload

    def plugin_session(runtime, args):
        require_trusted(runtime)
        try:
            state = get_host(runtime).session_status(args["plugin"], close=args["action"] == "close", owner=args.get("owner"))
        except PluginError as exc:
            raise server.ToolFailure("PLUGIN_SESSION", str(exc), category="runtime") from exc
        return {**state, "summary": json.dumps(state, ensure_ascii=False)}

    register("local-mcp-plugins", {
        "plugin_list": (server.ToolSpec(title="Discover local capabilities",
            description="Discover enabled MCP plugins and native Agent Skills. Skills include their original metadata and read_file paths; read the relevant SKILL.md to use them. Provide a plugin name to retrieve its allowed native tools and input schemas.",
            read_only=True, idempotent=True), plugin_list),
        "plugin_call": (server.ToolSpec(title="Call a local MCP plugin",
            description="Call an explicitly enabled tool on an installed local MCP server. Use the actual schema from plugin_list.",
            destructive=True, open_world=True,
            content_builder=lambda payload: payload.pop("_plugin_content", [])), plugin_call),
        "plugin_session": (server.ToolSpec(title="Manage a local MCP session",
            description="Inspect or release a persistent plugin session. The first actual tool call claims an exclusive session; later calls require the same owner.",
            destructive=True, open_world=False), plugin_session),
    }, schemas, close=close_host)

    # A connector can cache its tool catalog across server upgrades. The
    # reserved exec_command verb reaches the same registered handlers and
    # result pipeline, not another shell process or permission system.
    original_call = server.Runtime.call_tool
    verbs = {"list": "plugin_list", "call": "plugin_call", "status": "plugin_session", "close": "plugin_session"}

    def call_tool(runtime, name, arguments, *, context=None):
        args = arguments or {}
        cmd = args.get("cmd", "")
        if name != "exec_command" or not isinstance(cmd, str) or not cmd.startswith("mcp-plugin "):
            return original_call(runtime, name, arguments, context=context)
        server.validate_arguments(name, args)
        if any(args.get(key) for key in ("env", "stdin", "tty")) or any(args.get(key, ".") != "." for key in ("workdir", "cwd")):
            raise server.JsonRpcError(-32602, "mcp-plugin accepts no shell options or workspace override")
        try:
            request = json.loads(cmd.removeprefix("mcp-plugin "))
            action = request.pop("action")
            target = verbs[action]
        except (ValueError, TypeError, AttributeError, KeyError):
            raise server.JsonRpcError(-32602, "Use mcp-plugin with one JSON object and action=list/call/status/close") from None
        if action in ("status", "close"):
            request["action"] = action
        return original_call(runtime, target, request, context=context)

    server.Runtime.call_tool = call_tool
