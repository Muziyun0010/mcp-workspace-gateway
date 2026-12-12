# MCP Workspace Gateway

**Connect ChatGPT to multiple local MCP servers through one HTTPS endpoint.**

Run this self-hosted MCP gateway on Windows. Import an installed plugin’s `.mcp.json` and select its native tools. **Each new plugin reuses the gateway’s URL and OAuth setup.** No separate public server or custom adapter is required.

[中文说明](README.zh-CN.md) · [Windows setup](#windows-setup) · [Add a plugin](#local-mcp-plugins) · [Reference](docs/reference.md)

## One task across tools and projects

> Check the orders table with SQLite. Compare its columns with `Documents/orders.md`, fix the exporter in `Studio`, run its tests and show me the Git diff.

- **Local MCP plugins** supply specialized tools such as SQLite queries. File editing, terminal and Git tools come with the gateway.
- **Workspace permissions** let you edit code in `Studio`, keep a reference library read-only and limit archive access to listing filenames.
- **Existing Agent Skills** stay in place. Register their directory so ChatGPT or another remote MCP client can find and read the original `SKILL.md` files.

## Local MCP plugins

1. In **MCP 插件 → 添加插件** (Add plugin), import a trusted plugin folder or manifest. The gateway supports installed `stdio` servers and Streamable HTTP on `127.0.0.1` or `[::1]`. Tool discovery may start the server.
2. All discovered tools start selected. **Keep only the tools you need**, choose the read-write folders to pass as MCP roots, then click **确定 → 应用设置** (OK → Apply).
3. On a [trusted connection](#windows-setup), the client can discover the plugin and its native tool schemas with `plugin_list`, then use `plugin_call` to run an allowed tool.

![Documents is already selected for Audio and SQLite. Render is the only pending addition.](docs/workspace-grants.png)

Open **工作区授权** (Workspace grants) from a workspace or plugin. Here, `Documents` is already assigned to Audio and SQLite. Adding Render changes just one assignment. [See both views and controls](docs/reference.md#edit-workspace-grants)

**MCP roots tell plugins which folders you selected.** Plugins and shell commands retain their Windows account permissions. Workspace rules do not create an OS sandbox.

## Windows setup

Tested on Windows with Python 3.13. Remote access requires your own HTTPS endpoint. For service-only installation, follow the [headless setup](docs/reference.md#headless-setup).

Run these commands in a private PowerShell window at the repository root. The account needs access to the protected [OAuth directory](docs/reference.md#persistent-state). **Save the authorization password shown when the gateway first creates its state.**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
if (-not (Test-Path -LiteralPath .\executor.local.json)) {
    Copy-Item -LiteralPath .\executor.example.json -Destination .\executor.local.json
}
.\.venv\Scripts\python.exe .\launcher.py --persistent-oauth-prepare
.\.venv\Scripts\pythonw.exe .\config_manager.pyw
```

1. In **工作区 → 编辑** (Edit workspace), set the primary workspace to an existing test project. In **运行设置** (Runtime), select this environment’s `.venv\Scripts\python.exe`.
2. Keep **执行权限 → 安全** (`safe`) for the first check. Click **应用设置** and start the service when prompted. Verify that `Invoke-RestMethod http://127.0.0.1:8765/.well-known/oauth-authorization-server` returns OAuth metadata.
3. Forward `/mcp`, `/oauth/*` and `/.well-known/*` from your HTTPS host to `http://127.0.0.1:8765`. Check that the public issuer and authorization URLs use your HTTPS host. Connect the client to `https://your-host.example/mcp` using OAuth.
4. **For plugins and skill discovery**, review the broader command and network permissions under **执行权限 → 受信任** (`trusted`). Apply and restart to enable them. Plugin changes apply on the next catalog request. Changes to workspace mappings, execution permissions or launch settings require a restart.

### Persistent state

The gateway keeps OAuth client registrations and signing keys across restarts. Clients that support refresh tokens can renew access. Keep the [OAuth state](docs/reference.md#persistent-state), local profiles and plugin credentials private.

[Manifest examples](docs/reference.md#reuse-an-installed-plugins-mcp-manifest) · [Client commands](docs/reference.md#client-lifecycle-commands) · [Diagnostics](docs/reference.md#remote-client-diagnostics) · [Run tests](docs/reference.md#verify-locally)

File, patch, terminal and Git tools come from [Coding Tools MCP 0.3.0](https://pypi.org/project/coding-tools-mcp/0.3.0/) ([upstream](https://github.com/xyTom/coding-tools-mcp), Apache-2.0).
