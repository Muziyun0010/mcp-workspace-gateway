"""One real SDK process exercises discovery, state, permissions and removal."""
from pathlib import Path
import json
import sys
import tempfile
import unittest


def fixture():
    from time import sleep
    from mcp.server.fastmcp import Context, FastMCP
    from mcp.types import ImageContent

    if "--data-dir" in sys.argv:
        assert Path(sys.argv[sys.argv.index("--data-dir") + 1]).is_dir()

    mcp = FastMCP("local-plugin-fixture")
    count = 0

    @mcp.tool()
    def tick() -> dict[str, int]:
        nonlocal count
        count += 1
        return {"count": count}

    @mcp.tool()
    def slow() -> bool:
        sleep(0.5)
        return True

    @mcp.tool()
    def hidden() -> str:
        return "not enabled"

    @mcp.tool()
    def picture() -> ImageContent:
        return ImageContent(type="image", mimeType="image/png",
                            data="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")

    @mcp.tool()
    async def workspace_roots(ctx: Context) -> list[str]:
        return [str(root.uri) for root in (await ctx.session.list_roots()).roots]

    mcp.run(transport="stdio")


class PluginIntegrationTests(unittest.TestCase):
    def test_real_stdio_plugin_through_runtime(self):
        from coding_tools_mcp import server
        from launcher import _install_media_result_transport
        from mcp_plugin_host import install
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = root / "plugins.json"
            manifest = root / "mcp-servers.json"
            manifest.write_text(json.dumps({"mcpServers": {
                "original": {"command": sys.executable, "args": ["-B", "${PLUGIN_ROOT}/" + Path(__file__).name,
                                                                 "--fixture", "--data-dir", "${PLUGIN_DATA}"]}
            }}), encoding="utf-8")
            definitions = {"mcpServers": {
                "counter": {"manifest": manifest.name, "server": "original",
                            "pluginRoot": str(Path(__file__).resolve().parent), "guide": "README.md",
                            "workspaceRoots": ["Fixture", "Offline"], "exclusive": True},
                "unavailable": {"command": str(root / "missing.exe")},
                "missing-manifest": {"manifest": "unavailable.json"},
            }, "allowTools": {"counter": ["tick", "workspace_roots", "slow", "picture"], "unavailable": ["missing"], "missing-manifest": ["missing"]}}
            config.write_text(json.dumps(definitions), encoding="utf-8")
            install(config, {"Fixture": root, "Offline": root / "offline"})
            original_result_builder = server.make_tool_result
            _install_media_result_transport()
            runtime = server.Runtime(root, permission_mode="trusted")
            safe = server.Runtime(root, permission_mode="safe")
            try:
                def call(name, **args):
                    return runtime.call_tool(name, args)

                def alias(action, **args):
                    return call("exec_command", cmd="mcp-plugin " + json.dumps({"action": action, **args}), workdir=".")

                plugins = call("plugin_list")["structuredContent"]["plugins"]
                self.assertEqual({entry["name"] for entry in plugins}, {"counter", "unavailable", "missing-manifest"})
                self.assertEqual(next(entry["guide"] for entry in plugins if entry["name"] == "counter"), "README.md")
                discovered = call("plugin_list", plugin="counter")
                self.assertFalse(discovered["isError"], discovered)
                tools = discovered["structuredContent"]["tools"]
                self.assertEqual({tool["name"] for tool in tools}, {"tick", "workspace_roots", "slow", "picture"})
                self.assertTrue((root / "plugin_data" / "counter").is_dir())
                self.assertIsNone(runtime._local_plugin_host.sessions["counter"].owner)
                self.assertFalse(alias("list", plugin="counter", owner="task-b")["isError"])
                self.assertTrue(call("plugin_call", plugin="counter", tool="tick", arguments={})["isError"])
                roots = alias("call", plugin="counter", owner="task-a", tool="workspace_roots", arguments={})
                self.assertFalse(roots["isError"], roots)
                self.assertIn(root.as_uri(), json.dumps(roots["structuredContent"]))
                self.assertIn((root / "offline").as_uri(), json.dumps(roots["structuredContent"]))
                self.assertFalse(alias("list", plugin="counter", owner="task-b")["isError"])
                self.assertTrue(alias("call", plugin="counter", owner="task-b", tool="tick", arguments={})["isError"])
                picture = alias("call", plugin="counter", owner="task-a", tool="picture", arguments={})
                self.assertFalse(picture["isError"], picture)
                native_image = next(block for block in picture["content"] if block["type"] == "image")
                self.assertEqual(picture["structuredContent"]["mcp_media"], [
                    {key: native_image[key] for key in ("type", "mimeType", "data")}
                ])
                definitions["mcpServers"]["counter"]["description"] = "updated metadata"
                config.write_text(json.dumps(definitions), encoding="utf-8")
                with patch("mcp_plugin_host.CALL_TIMEOUT", 0.05):
                    self.assertTrue(alias("call", plugin="counter", owner="task-a", tool="slow", arguments={})["isError"])
                self.assertFalse(runtime._local_plugin_host.sessions["counter"].stopping.is_set())
                self.assertTrue(call("plugin_list", plugin="unavailable")["isError"])
                self.assertTrue(call("plugin_list", plugin="missing-manifest")["isError"])
                self.assertTrue(call("plugin_call", plugin="counter", owner="task-a", tool="hidden", arguments={})["isError"])
                self.assertTrue(safe.call_tool("plugin_call", {"plugin": "counter", "tool": "tick", "arguments": {}})["isError"])
                self.assertTrue(safe.call_tool("exec_command", {"cmd": 'mcp-plugin {"action":"list"}', "workdir": "."})["isError"])
                for count in (1, 2):
                    result = alias("call", plugin="counter", owner="task-a", tool="tick", arguments={})
                    self.assertFalse(result["isError"], result)
                    self.assertEqual(result["structuredContent"]["result"], {"count": count})
                    self.assertNotIn("mcp_media", result["structuredContent"])
                    self.assertTrue(any(block["type"] == "text" for block in result["content"]))
                session = runtime._local_plugin_host.sessions["counter"]
                self.assertTrue(alias("close", plugin="counter", owner="task-b")["isError"])
                self.assertFalse(alias("close", plugin="counter", owner="task-a")["isError"])
                self.assertTrue(session.finished.wait(5))
                definitions["mcpServers"]["counter"]["workspaceRoots"] = []
                config.write_text(json.dumps(definitions), encoding="utf-8")
                roots = alias("call", plugin="counter", owner="task-b", tool="workspace_roots", arguments={})
                self.assertFalse(roots["isError"], roots)
                self.assertEqual(roots["structuredContent"]["result"], {"result": []})
                definitions["allowTools"] = {}
                config.write_text(json.dumps(definitions), encoding="utf-8")
                self.assertEqual(call("plugin_list")["structuredContent"]["plugins"], [])
                self.assertTrue(call("plugin_call", plugin="counter", tool="tick", arguments={})["isError"])
                self.assertTrue(session.stopping.is_set())
            finally:
                runtime.close()
                safe.close()
                server.make_tool_result = original_result_builder


if __name__ == "__main__":
    if "--fixture" in sys.argv:
        fixture()
    else:
        unittest.main()
