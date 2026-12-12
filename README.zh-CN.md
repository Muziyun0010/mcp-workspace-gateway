# MCP Workspace Gateway · 本地执行器

**ChatGPT 只需连接一个 HTTPS 地址，就能调用 Windows 电脑上已有的多个 MCP 服务。**

在本机导入插件已有的 `.mcp.json`，勾选要开放的工具。**每个插件都能复用网关的域名和 OAuth 授权**，不用单独建站，也不用为它改执行器代码。

[English](README.md) · [快速开始](#在-windows-上启动) · [接入已有插件](#接入已有插件) · [配置参考](docs/reference.md)

## 一次对话，跨项目调用本地工具

> 用 SQLite 查一下订单表有哪些字段，对照 `Documents/orders.md` 里的规范，改好 `Studio` 的导出脚本。跑完测试，把 Git diff 给我看。

- **本地插件**提供 SQLite 查询等专用工具。文件编辑、终端和 Git 由执行器提供。
- **工作区权限**可以分开设。`Studio` 允许读写，参考资料只读，归档目录只列文件名。
- **已有的 Agent Skills** 可以留在原处。指定目录后，ChatGPT 或其他远程 MCP 客户端就能找到并读取原来的 `SKILL.md`。

## 接入已有插件

1. 打开 **MCP 插件 → 添加插件**，导入可信的插件目录或 MCP 清单。支持已安装的 `stdio` 服务和本机回环地址上的 Streamable HTTP 服务。读取工具列表时可能启动插件。
2. 新导入的插件默认选中发现的全部工具。**只保留需要的工具**，勾选要传给插件的读写目录，点 **确定 → 应用设置**。
3. 使用[受信任连接](#在-windows-上启动)时，客户端就能通过 `plugin_list` 发现插件和工具参数，再用 `plugin_call` 调用获准的工具。

![弦光视图中，Documents 已分配给 Audio 和 SQLite，本次只新增 Render。](docs/workspace-grants.png)

从 **工作区** 或 **MCP 插件** 打开 **工作区授权**。图中 `Documents` 已分给 Audio 和 SQLite，这次只新增 Render。点 Render 能反查它收到了哪些目录。

<details>
<summary>查看两种授权视图的操作和快捷键</summary>

弦光（`Ctrl+2`）上提接入、下拉断开，[印纹](docs/workspace-seal.png)（`Ctrl+1`）向外接入、向内断开。点圆点也能切换。用 `Ctrl+F` 搜索，按住空格对比改动，`Ctrl+Z` 撤销，`Ctrl+Y` 重做。点 **完成** 返回设置页，点 **应用设置** 保存。

</details>

**MCP roots 只告诉插件你选了哪些读写目录。** 插件和终端命令仍拥有运行账户的 Windows 权限，工作区规则不提供系统级沙箱。

## 在 Windows 上启动

已在 Windows 和 Python 3.13 上验证。远程连接需要自行提供 HTTPS 入口。只运行服务可参阅[无界面启动](docs/reference.md#headless-setup)。

在仓库目录打开独立的 PowerShell 窗口。启动账户需要有权访问受保护的 [OAuth 目录](docs/reference.md#persistent-state)。**首次创建授权状态时，终端会显示授权密码，请妥善保存。**

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
if (-not (Test-Path -LiteralPath .\executor.local.json)) {
    Copy-Item -LiteralPath .\executor.example.json -Destination .\executor.local.json
}
.\.venv\Scripts\python.exe .\launcher.py --persistent-oauth-prepare
.\.venv\Scripts\pythonw.exe .\config_manager.pyw
```

1. 在 **工作区 → 编辑** 里把主目录改为已有的测试项目。在 **运行设置** 里选择本仓库的 `.venv\Scripts\python.exe`。
2. 先保留 **执行权限 → 安全**（`safe`），点 **应用设置**，按提示启动服务。运行 `Invoke-RestMethod http://127.0.0.1:8765/.well-known/oauth-authorization-server`，确认能看到 OAuth 配置信息。
3. 把 HTTPS 入口的 `/mcp`、`/oauth/*` 和 `/.well-known/*` 转发到 `http://127.0.0.1:8765`。确认公网返回的签发地址和授权地址使用你的 HTTPS 域名，再让客户端通过 OAuth 连接 `https://your-host.example/mcp`（替换为你的域名）。
4. **需要调用插件或发现技能时**，先核对 **执行权限 → 受信任**（`trusted`）开放的网络和命令权限，再应用并重启。之后增删插件、调整工具授权都无需重启。修改工作区映射、执行权限或启动参数仍需重启。

服务重启后保留 OAuth 客户端注册和签名密钥。支持刷新令牌的客户端可续期。请勿公开个人配置、插件凭据和 OAuth 状态。

[复用插件清单](docs/reference.md#reuse-an-installed-plugins-mcp-manifest) · [管理授权](docs/reference.md#client-lifecycle-commands) · [排查连接问题](docs/reference.md#remote-client-diagnostics) · [运行测试](docs/reference.md#verify-locally)

文件、补丁、终端和 Git 工具由 [Coding Tools MCP 0.3.0](https://pypi.org/project/coding-tools-mcp/0.3.0/) 提供。[上游项目](https://github.com/xyTom/coding-tools-mcp) 使用 Apache-2.0 许可证。
