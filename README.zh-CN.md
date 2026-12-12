# MCP Workspace Gateway · 本地执行器

[English](README.md) · [插件清单格式](README.md#local-mcp-plugins) · [OAuth 状态管理](README.md#persistent-state)

让 ChatGPT 或其他远程 MCP 客户端通过一个入口，使用 Windows 电脑上的多个项目目录、本地文件、终端、Git 和已安装的 MCP 服务。

例如，给渲染插件选中 Studio 和 Motion，给音频插件选中 SoundLab。点一个插件名就能反查它收到了哪些目录。接入下一个插件时，复用已有入口和 OAuth 授权。

![印纹视图。每个方向对应一个插件，勾选会改变同一圈纹样的轮廓](docs/workspace-seal.png)

## 适合解决什么问题

- **多个项目共用一个连接**　工作区可以设为读写、只读或仅发现。次要磁盘离线时，在需要访问该目录时单独检查。
- **让远程客户端调用本地 MCP 服务**　支持已安装的 stdio 服务和本机回环地址上的 Streamable HTTP 服务。可以导入现有清单，按插件选择工具和工作区根目录。也可以发现本地 Agent Skills。
- **重启后保留授权**　持久化 OAuth 客户端注册和签名状态。支持刷新令牌的客户端可以轮换令牌。
- **从 Windows 桌面管理配置**　托盘设置窗口可以编辑目录、命令权限、插件、技能和启动参数。服务可以独立运行。

项目使用 [Coding Tools MCP 0.3.0](https://pypi.org/project/coding-tools-mcp/0.3.0/) 提供文件、补丁、终端和 Git 能力。[上游项目](https://github.com/xyTom/coding-tools-mcp) 使用 Apache-2.0 许可证。

## 在 Windows 上启动

本机验证环境为 Python 3.13。在仓库目录打开 PowerShell。以下命令会创建虚拟环境并安装桌面版依赖，已有本地配置会保留。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-desktop.txt
if (-not (Test-Path -LiteralPath .\executor.local.json)) {
    Copy-Item -LiteralPath .\executor.example.json -Destination .\executor.local.json
}
.\.venv\Scripts\python.exe .\config_manager.pyw
```

1. 在 **工作区** 选中主目录，点 **编辑**，填入实际存在的项目路径。建议先用测试目录。
2. 在 **运行设置** 选择本仓库虚拟环境内的 `.venv\Scripts\python.exe`，保留初始的 `safe` 权限模式。
3. 点 **应用设置**，按提示启动服务。也可以稍后执行 `.\run-user.ps1`。启动账户需要具备受保护的 [OAuth 状态目录](README.md#persistent-state) 的访问权限。
4. 使用默认端口时，运行 `Invoke-RestMethod http://127.0.0.1:8765/.well-known/oauth-authorization-server` 检查本机服务。本机 MCP 地址是 `http://127.0.0.1:8765/mcp`。

**从 ChatGPT 连接**　远程客户端无法访问您电脑的回环地址。需要自行提供 HTTPS 入口，把 MCP 和 OAuth 路由转发到本机服务，并核对发现信息中的签发地址和授权地址。仓库不含公网域名、托管中继或个人凭据。

只运行服务时，可安装 `requirements.txt` 中的依赖，手工编辑 `executor.local.json` 后运行启动脚本。

## 给插件选择目录

在 **MCP 插件 → 添加插件** 中导入可信的已安装插件或 MCP 清单。读取原生工具列表可能启动该服务。新导入的插件默认勾选发现的工具，确认前请核对工具范围。

在 **工作区** 或 **MCP 插件** 页选中一项，打开 **工作区授权**。两种视图共用本次修改记录。

- **弦光**　上提光束接入，向下拖动断开。
- **印纹**　把端点向外牵引或向内收回。
- 点击圆点也能切换。点名称反查，`Ctrl+F` 搜索，`Ctrl+1` 和 `Ctrl+2` 切换视图。按住空格对比进入时的状态，`Ctrl+Z` 撤销，`Ctrl+Y` 重做。
- 点 **完成** 回到设置草稿，再点 **应用设置** 写入。插件和技能配置在下一次请求时读取。工作区映射、命令权限和启动参数变更需要重启执行器。

![弦光视图。示例工作区的插件选择](docs/workspace-grants.png)

**权限边界**　只有读写目录可以作为 MCP roots 传给插件。停用插件会保留配置。插件进程仍有其操作系统账户的权限，MCP roots 和工作区访问模式都不能代替系统级沙箱。请勿公开个人配置、OAuth 状态或插件凭据。

## 验证

在虚拟环境中运行 `python -B -m unittest discover`。测试使用本机临时服务，覆盖 OAuth 刷新、工作区、命令策略和真实 stdio 插件调用等功能。缺少 aria2 时会跳过分段传输测试。
