# MCP Workspace Gateway

[中文说明](README.zh-CN.md) · [Windows setup](#windows-setup) · [Connect a local MCP server](#local-mcp-plugins)

Give ChatGPT or another remote MCP client one connection to your Windows projects, local files, terminal, Git and installed MCP servers. Pick which tools each plugin exposes and which workspace roots it receives.

For example, let a renderer work with `Studio` and `Motion`, keep a reference library read-only, and leave other projects out of the renderer's root list. Click the renderer's name to see the relationship from its side.

![Windows settings showing the plugins selected for the Documents workspace](docs/workspace-grants.png)

**What runs locally**

- **Multi-workspace routing.** Mix read-write, read-only and discovery-only folders. A disconnected secondary drive is checked when requested.
- **MCP gateway.** Reuse installed stdio and loopback Streamable HTTP servers. Import an existing manifest, choose native tools and assign roots per plugin. Agent Skills can be discovered alongside tools.
- **Persistent OAuth.** Keep registrations and signing state across restarts. Refresh tokens rotate for clients that support the flow.
- **Windows controls.** Manage mappings, tool lists, command approvals and startup settings from a Qt tray app. The HTTP service can also run without the desktop UI.

The gateway imports [Coding Tools MCP 0.3.0](https://pypi.org/project/coding-tools-mcp/0.3.0/) for the coding runtime. The [upstream project](https://github.com/xyTom/coding-tools-mcp) provides file operations, patches, terminal sessions and Git support under its own Apache-2.0 license.

## Windows setup

Tested locally with Windows and Python 3.13. Start in the repository root in PowerShell. The desktop requirements include the service dependencies. For a headless installation, use `requirements.txt` instead.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
if (-not (Test-Path -LiteralPath .\executor.local.json)) {
    Copy-Item -LiteralPath .\executor.example.json -Destination .\executor.local.json
}
.\.venv\Scripts\python.exe .\config_manager.pyw
```

1. In **工作区** (Workspaces), edit the primary mapping to an existing project directory. Start with a project you can use for testing.
2. In **运行设置** (Runtime), set the Python executable to the absolute path of `.venv\Scripts\python.exe`. Keep the initial `safe` mode and inspect the permissions before enabling additional capabilities.
3. Click **应用设置** (Apply). Start the service once, either from the manager or with `.\run-user.ps1`. The service account needs access to the protected [OAuth state directory](#persistent-state).
4. With the sample port, check local discovery with `Invoke-RestMethod http://127.0.0.1:8765/.well-known/oauth-authorization-server`. The local MCP URL is `http://127.0.0.1:8765/mcp`.

**Connecting from ChatGPT.** A remote client cannot reach your PC's loopback address. Supply your own HTTPS endpoint that forwards the MCP and OAuth routes to this listener. Check the advertised issuer and authorization URLs against the public origin before connecting. The repository supplies no hosted relay, domain or credentials. Keep local profiles, plugin credentials and OAuth state private.

**Permission boundaries.** MCP roots tell plugins which directories you selected. A plugin still runs with its own OS permissions. Workspace access modes constrain gateway tools. They do not sandbox Windows processes. Only import servers you trust.

### Edit workspace grants

From **工作区** or **MCP 插件**, select an entry and choose **工作区授权**. The desktop editor is in Chinese. Both views share the same pending selection.

- In **弦光** (`Ctrl+2`), pull a strand up to select a root, or pull it down to remove it. In [**印纹**](docs/workspace-seal.png) (`Ctrl+1`), pull outward or inward.
- Click a point to toggle it. Click a name to look up the other side. `Ctrl+F` finds an alias, directory or plugin. Only read-write workspaces can be selected.
- Hold Space to compare with the selection on entry. Undo with `Ctrl+Z` and redo with `Ctrl+Y`. Choose **完成** to return to the settings draft, then **应用设置** to write the changes.

The screenshots use sample names. No plugins or private workspace mappings ship with the gateway.

### Verify locally

Run `python -B -m unittest discover` in the configured Python environment. Tests use local fixtures, including an HTTP listener for OAuth and a real stdio MCP server. The range-transfer smoke test needs aria2 and skips when it is unavailable.

## Architecture and extensions

One remote executor connection serves independent local capabilities. New MCP
servers do not require a separate public website, a modification to the
launcher, or a Python import into the executor process.

- `launcher.py`: startup and composition only.
- `executor_config.py`: local configuration and validation without probing drives.
- `oauth_persistence.py`, `oauth_refresh.py`: persistent OAuth state and refresh grants.
- `command_policy.py`: command classification and single-use local approval.
- `windows_runtime.py`: Windows environment and process compatibility.
- `download_file.py`: independent, narrowly scoped file transfer.
- `workspace_router.py`: workspace routing, access modes, lazy preparation
  and isolated runtime lifecycle; receives the configured roots.
- `extension_registry.py`: the common adapter for trusted built-in providers.
  Only this adapter registers their schemas and lifecycle hooks.
- `mcp_session.py`: shared MCP SDK transport for stdio and loopback HTTP.
- `mcp_plugin_host.py`: configuration, discovery, native calls and independent
  sessions for external local MCP servers.

Patch execution and Git diff queries use the upstream implementation.
Client-side patch presentation is outside the executor core.

ResearchWorkbench uses the generic MCP gateway for its native tools.
Only legacy search with discussion filters and direct patch remain optional
compatibility tools.

### Local configuration

On Windows, open **本地执行器** from the system tray or run
`pythonw config_manager.pyw` in the desktop environment. The optional
single-instance Qt 5 manager starts with the user launcher. Closing its window leaves the tray and executor
running. It edits the existing executor profile and plugin registry directly.
It does not start an additional HTTP service or store a second configuration.
It exposes workspace mappings, command permissions, additional command roots,
file-download settings, installed MCP imports, native tool allowlists,
plugin workspace roots, skill discovery directories and launch settings.

Import an installed plugin directory or its existing MCP manifest. The manager
reads the selected service's native tools/list using the same SDK transport.
New imports are enabled with the discovered tools selected by default; project
file roots remain a separate selection. Disabling a plugin retains its
allowlist via `enabled: false`; removing a registration never deletes installed
files. Skill discovery can be enabled or removed at directory level.

Apply explicitly to save edits. The manager checks for external configuration
changes before writing and preserves unknown JSON fields. Plugin and skill
configuration takes effect on the next catalog request; workspace, command
permission and launcher changes require a restart. Save and restart uses the
existing user launcher and restart scripts. OAuth credentials and download/
installation approval handling are not changed by the manager.

Copy `executor.example.json` to `executor.local.json` beside the launcher and
set the primary workspace, optional workspace routes with explicit access modes,
Python executable, launch settings and optional download engine. Use
`CODING_TOOLS_MCP_CONFIG` to select another profile. The local profile is not
part of the distributable source. `run-user.ps1` consumes this same profile;
there are no machine-specific workspace or executable paths in its code.

Direct Python startup retains upstream CLI arguments. With no profile it does
not register any extra workspace roots or the Workbench compatibility provider.
Set `workbench_compat` to true only if the two legacy Workbench tools are needed.
Set `plugin_config` to a separate plugin registry path (relative to the profile
directory, or absolute). This is independent of the legacy compatibility flag.
The profile's optional `instructions` list supplies local operator guidance.
Changes to this profile take effect at the next executor start; the separate
MCP plugin registry is still read on demand.

### Local MCP plugins

After starting the new executor version, `plugin_list` discovers enabled
plugins and installed Agent Skills. Given a plugin name it returns that MCP
server's actual native tool schemas.
`plugin_call` accepts the plugin name, native tool name and arguments.
The gateway reuses one session per plugin/runtime. Optional `exclusive: true`
requires a stable task `owner` for discovery and calls; other owners cannot
take over or release the occupied session. Use `plugin_session` with
`action: "status"` or `"close"` to inspect or release it. This is cooperative
task coordination, not an additional authentication boundary.

Optional `workspaceRoots` lists existing read-write workspace names from the
executor profile. Only those directories are resolved and passed through
standard MCP roots; no discovery-only or read-only route is promoted. Plugins
must enforce their own file restrictions; MCP roots are not an OS sandbox.

For clients with cached tool catalogs, `exec_command` in workdir `.` accepts
the reserved command `mcp-plugin {"action":"list"}`. Actions `call`, `status`,
and `close` forward to the same native gateway handlers and permission checks.
This does not spawn a new command or create a second session bridge.

Changing local configuration
is recognized on the next gateway request; disabling a plugin blocks new calls
and requests session shutdown. Unavailable plugin executables are checked only
when the selected plugin is used, not during executor startup.

The configuration is an operator-managed JSON file selected by the profile's
`plugin_config` field, defaulting to
`%LOCALAPPDATA%\CodingToolsMCP\plugins.json`. The
`CODING_TOOLS_MCP_PLUGIN_CONFIG` environment variable takes precedence.
It accepts standard MCP server entries and
an explicit per-server `allowTools` map. Example for a server already installed
locally:

```json
{
  "mcpServers": {
    "example": {
      "type": "stdio",
      "command": "python",
      "args": ["C:/path/to/installed/mcp_server.py"],
      "cwd": "C:/path/to/installed"
    }
  },
  "allowTools": {
    "example": ["read_data"]
  }
}
```

An existing local HTTP server can instead use
`{"type":"streamable-http","url":"http://127.0.0.1:4317/mcp"}` with its own
allowlist. Missing or empty allowlists disable the corresponding server.
An explicit `enabled: false` pauses an otherwise configured server without
discarding its existing tool authorization.

#### Native skill discovery

The same registry accepts `"skillRoots": ["Project/skills"]`. Paths use the
existing workspace namespace, including named workspace prefixes, exactly
as in `read_file` and `list_dir`; they are not relative to this registry file.
Each configured directory is inspected for immediate child directories
containing `SKILL.md`. The catalog returns only the native YAML
`name`, `description` and readable file path. Read the selected skill's
original file when needed. An existing MCP guide inside a discovered skill
directory is linked in `related_plugins`. Skill changes and added skill
directories appear on the next catalog request. Invalid or inaccessible
skills are reported separately in `skill_errors`.

Discovery uses the existing workspace read checks. It does not execute
skills, enable MCP servers, install dependencies, or extend file and
command permissions. Specific MCP tool calls do not scan skill roots.

#### Reuse an installed plugin's MCP manifest

Instead of copying a server definition, reference its original JSON manifest
(including an existing `.mcp.json`, `mcp_config.json` or `mcp-servers.json`):

```json
{
  "mcpServers": {
    "example": {
      "manifest": "../installed-plugin/.mcp.json",
      "server": "original-server-name",
      "description": "Existing local capability",
      "guide": "installed-plugin/skills/example/SKILL.md"
    }
  },
  "allowTools": {
    "example": ["read_data"]
  }
}
```

Manifest paths are relative to the local registry, and may be absolute.
Both wrapped `mcpServers` and flat server maps are supported. The chosen
server's relative paths use the manifest directory, or the explicitly set
`pluginRoot`. That directory supplies `${PLUGIN_ROOT}` and
`${CLAUDE_PLUGIN_ROOT}`; `${PLUGIN_DATA}` requires an explicit `pluginData`.
Unknown variables fail rather than inheriting arbitrary host secrets.

Only the selected plugin's worker opens its manifest. The ordinary transport
checks and local allowlist still apply. A changed source manifest is read when
its session is opened again; disable/re-enable the entry or restart to reload
an already-running session. No package installation, hooks, or automatic
execution of skill instructions is performed.

The optional description and guide are advertised by `plugin_list()`. Use an
existing workspace-readable guide path and the normal `read_file` tool to read
the original instructions; do not duplicate skill files in the host.

No server is installed or enabled automatically. Use existing installed
entrypoints, not package-manager launch commands. The gateway requires a
trusted, network-enabled executor connection; plugin processes retain their
own OS permissions and are **not** sandboxed by the executor. Do not put this
configuration or plugin credentials in a public repository. The current
compatibility target is MCP tools and their returned content, not proprietary
cloud-app UIs, automatic plugin-archive installation, or every vendor-specific
plugin feature. A remote client's cached tool catalog may need refreshing
once after deployment of the gateway itself.

The local profile supplies the named workspace roots. Persistent runtime policy
is re-applied on every launcher start, including a fail-closed command guard that
requires explicit per-call user approval before external software/tool/package/
dependency downloads or installs. Approval is obtained through a local Windows
Yes/No dialog showing the exact command. A Yes response issues a short-lived,
single-use random grant bound to that command and working directory; chat/model
text alone cannot authorize the operation. Startup fails instead of silently
dropping these hooks if their self-check does not pass.

### Independent download and directory capabilities

The user launcher enables `CODING_TOOLS_MCP_DOWNLOAD_ONLY=1` when
`launch.file_download` is true in the local profile. For a file download explicitly requested or permitted in chat, use `exec_command` with `cmd` equal to `download-file ["https://example.org/file", "relative/file"]` and an existing writable `workdir`. This path invokes a fixed HTTP(S) transfer helper, never a user-supplied shell command, and refuses existing destinations or paths outside the writable workspace. The normal command timeout applies; the file limit is 32 GiB. Disable the capability in the local profile and restart. General download/install commands still require the existing Windows approval. Chat authorization remains a client-side behavior rule, not authenticated message metadata.

`server_info.workspaces` reports independent `read_write`, `read_only`, and `discovery` access for configured routes. No personal folders are automatically exposed. Discovery roots expose names only. These are tool-level access checks; Windows shell commands are not an OS filesystem sandbox.

### Independent workspace availability

Secondary mappings are registered without touching their filesystem paths, even when their directories are absent. Startup does not require secondary roots to exist, and routing an absolute path does not resolve unrelated drives. Only the selected root is prepared and validated, with one in-flight preparation per route and a five-second wait limit. A missing or stalled root returns a scoped error; independent workspaces remain usable. A later call can recover a restored root without restarting the service. Existing command polling uses its original runtime even if the mapped directory disappears. server_info reports last-observed availability (unchecked, checking, available, unavailable), not a synchronous scan of every drive. A root that resolves to a different physical location is rejected rather than silently redirected. The primary workspace and all policy hooks remain required.

### Stable Windows runtime paths

The user launcher resets TEMP, TMP and TMPDIR before starting any subprocess, and explicitly sets CODING_TOOLS_MCP_RUNTIME_ROOT to `%USERPROFILE%\\.coding-tools-mcp-runtime`. The Python launcher also resets the cached tempfile base and supplies this runtime root if none is configured. Upstream continues allocating independent HOME, tmp and cache directories for each workspace/instance under that fixed root. A detached restart must never use the previous instance's isolated tmp as its parent. This avoids recursive paths and Windows long-path subprocess failures without disabling runtime isolation.

### Noninteractive package removal

For user-requested pip removals, use the exact Python environment and explicit --yes. In trusted mode, standalone pip uninstall or python -m pip uninstall commands with only literal package names automatically receive --yes if neither a TTY nor explicit stdin is requested. Compound commands and additional options are not rewritten. Existing command checks and download/install approvals remain in force.

### Model downloads and command completion

Use the existing `download-file` capability for authorized direct HTTP(S) transfers, including model weights and archives. The helper probes source size and Range support with proxies disabled. Range-capable files of at least 64 MiB use the configured aria2 engine or an existing aria2c on PATH (up to eight connections); other files use direct streaming. Strong ETags allow resuming matching incomplete transfers. The helper reports size and progress, checks the final size, preserves the specified filename and refuses overwrites. Verify published checksums when available. Poll running commands rather than duplicating downloads. Report failed direct access rather than silently switching to a proxy or changing global network settings. No new installation or permission grant is implied.

Recognized repository downloads (Hugging Face and ModelScope SDK/CLI, Ollama pull, Git LFS pull, and common weight-download SDK calls) use the existing local confirmation flow. Approval results distinguish an explicit refusal, a failed or unavailable dialog, an unsupported general client approval interface, and missing/invalid/expired/mismatched grants. Recognition is a command-text heuristic, not a complete analysis of arbitrary scripts.

Literal, single-URL curl GET/HEAD queries with recognized read-only options and no file output use stdout without download/install approval; the launcher disables curl's implicit startup configuration for these calls. Standalone download-tool version/help queries and explicit `npx --no-install <package> --version/--help` are also permitted. Output-file options, unrecognized switches, shell pipelines, automatic installs and other download operations retain the existing policy. This does not change client-side tool approval settings.

On Windows, a command observed to have exited naturally before a timeout termination attempt retains its actual exit status. Real termination attempts remain timeouts; completed file writes alone do not establish that the process exited successfully.

### Remote client diagnostics

The HTTP listener records a bounded metadata-only audit under %LOCALAPPDATA%\CodingToolsMCP\http-audit.jsonl (1 MiB per file, two rotated backups). Correlate http_in, rpc_in, rpc_out and http_out using the generated request identifier. This distinguishes requests that arrive, tool dispatch/results, and HTTP completion or a transport exception. The client hint is derived from the user-agent family and may be unknown; a completed response on the server does not prove that a remote client received or consumed it. Permission errors include allowlisted permission categories, download rule names and grant status when available. The audit does not store command arguments, paths, file contents, raw headers, credentials, or user messages. It does not change tool annotations, permissions, or authentication.

On Windows it also supplies standard non-secret path/profile variables such as
`SystemDrive`, `ProgramData`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, and the
standard `ProgramFiles` paths when the MCP's filtered child-process environment
omitted them. This prevents
Windows components from creating literal relative paths such as
`<workspace>\%SystemDrive%\ProgramData\...` and lets tools such as NuGet resolve
their normal per-user cache paths. The values are injected through the upstream
`CODING_TOOLS_MCP_SHELL_ENV_SET` mechanism, so they survive the default
`--shell-env-inherit core` filtering without switching to full host environment
inheritance.

Windows executor commands default to Git Credential Manager's DPAPI-protected
file store, at `%LOCALAPPDATA%\\CodingToolsMCP\\git-dpapi`. This is separate
from the transient executor HOME and the ordinary terminal's Windows Credential
Manager. The first authenticated Git operation may require a fresh GitHub login;
no existing credentials are copied and no global Git settings are changed.

At startup the Windows launcher reads only `user.name` and `user.email` from
the ordinary user's global Git configuration into an executor-specific global
config shared by its workspaces. Repository-local identity still takes
precedence; isolated HOME directories and the host Git configuration remain
unchanged. The executor does not copy credential settings or tokens.

## Optional Workbench integration

Configure the local Workbench MCP endpoint (normally
`http://127.0.0.1:4317/mcp`) as a plugin named `workbench` and explicitly
allow the native tools needed. Discover the live schemas using
`plugin_list({"plugin":"workbench"})`, then call them through `plugin_call`.
The gateway requires a trusted, network-enabled connection. Use the native
argument names (`nodeId`, `scopeId`, etc.) and respect its pagination limits.
For example, an outline read uses
`{"plugin":"workbench","tool":"workbench_read","arguments":{"mode":"outline"}}`.

Native tools retain their own schema validation, AI actor checks and proposal
review workflow. The executor no longer duplicates their protocol or reader.
If `workbench_compat` is enabled, the direct `workbench_search` retains kind,
scope and discussion filtering, and the direct `workbench_patch` retains
revision-checked writes, dry-run and explicit deletion confirmation. Use direct
writes only when explicitly requested; otherwise use the native proposal tool.
The two compatibility tools can be disabled independently of the plugin.

## Persistent state

The service stores its private OAuth state at:

`C:\ProgramData\CodingToolsMCP\auth\oauth-state.json`

The `auth` directory is restricted to `LocalSystem` and the built-in
Administrators group. The state contains the authorization password, token
signing secret, and registered OAuth clients (client secrets are stored only as
the SHA-256 digests already used by `coding-tools-mcp`).

New installations create fresh credentials and an empty client registry.
Existing persisted state is reused on restart; authorization is never inferred
from old service logs.

Every future RFC 7591 dynamic registration is written atomically to the same
state file before the registration response is returned. Each client also has
`registered_at` and `last_used_at` timestamps. A successful lookup of a known
client refreshes `last_used_at`, with writes throttled to at most once per hour
per active client.

Inactive dynamic clients are pruned automatically when the service starts.
The default retention period is 180 days. Set
`CODING_TOOLS_MCP_OAUTH_CLIENT_RETENTION_DAYS=0` to disable automatic pruning,
or set it to another non-negative number of days.

The persistent launcher also advertises and implements the OAuth refresh_token
grant. A successful authorization-code exchange returns a rotating refresh token
in addition to the upstream access token (24 hours by default). Refresh grants
are bound to the registered client and resource and survive server restarts.
Only keyed token digests are stored in oauth-refresh.sqlite3 in the restricted
auth directory; replaying an already-used refresh token revokes its entire
grant family. Grants expire after 90 days without use or 365 days total.
Existing access-only sessions need one new authorization before they can
receive a refresh token. Clients must support OAuth refresh; the launcher
cannot make a client use it. Client revocation and signing-key rotation
invalidate refresh grants as well.

## Service command

On Windows, the interactive-user launcher uses the configured profile:

```powershell
.\run-user.ps1
```

For a service manager, supply an installed Python executable and an explicit
workspace and permission mode. For example:

```text
python launcher.py --workspace "C:\Projects" --host 127.0.0.1 --port 8765 --permission-mode safe
```

To create/check the state without starting another HTTP listener:

```powershell
python launcher.py --persistent-oauth-prepare
```

## Client lifecycle commands

List registered clients without printing OAuth passwords or signing secrets:

```powershell
python launcher.py --oauth-list-clients
```

Revoke one exact client ID:

```powershell
python launcher.py --oauth-revoke-client <client_id>
```

Remove all clients that have not been used for a chosen number of days:

```powershell
python launcher.py --oauth-prune-clients 180
```
