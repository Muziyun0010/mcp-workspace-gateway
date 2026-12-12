"""Legacy-only regression tests and one native plugin integration check."""
import http.client
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import coding_tools_mcp.server as server
from mcp_plugin_host import PluginHost
import workbench_tools as tools


WORKBENCH = Path(__file__).resolve().parent.parent / "ResearchWorkbench"


@unittest.skipUnless((WORKBENCH / "server.mjs").is_file(), "Optional Workbench project not installed")
class WorkbenchToolTests(unittest.TestCase):
    def setUp(self):
        self.process = subprocess.Popen(
            ["node", "--input-type=module", "-e",
             "import {createWorkbench} from './server.mjs'; "
             "const s=createWorkbench({database:':memory:'});"
             "s.listen(0,'127.0.0.1',()=>console.log(s.address().port));"],
            cwd=WORKBENCH, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8",
        )
        self.addCleanup(self.stop_server)
        self.client = tools.WorkbenchClient(int(self.process.stdout.readline().strip()))

    def stop_server(self):
        if self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=5)
        self.process.stdout.close()

    def call(self, name, **args):
        return tools.execute(name, args, self.client)

    def test_preview_commit_and_stale_version(self):
        payload = dict(revision=0, nodes=[{"id": "tool-note", "text": "Tool observation", "tags": ["review"]}],
                       positions=[{"id": "tool-note", "x": 30, "y": 120}],
                       relations=[{"id": "tool-link", "from": "research-question", "to": "tool-note", "label": "observation"}],
                       message={"id": "tool-message", "text": "Found evidence", "contextIds": ["tool-note"], "sender": "gpt"})
        preview = self.call("workbench_patch", **payload, dry_run=True)
        self.assertFalse(preview["persisted"])
        self.assertEqual(self.client.request()["revision"], 0)
        saved = self.call("workbench_patch", **payload)
        self.assertTrue(saved["persisted"])
        self.assertEqual(saved["project"]["revision"], 1)
        found = self.call("workbench_search", query="review")["matches"][0]
        self.assertEqual(found["id"], "tool-note")
        self.assertEqual(found["position"]["x"], 30)
        self.assertEqual(self.client.request()["messages"][0]["sender"], "gpt")
        with self.assertRaises(tools.WorkbenchError) as failure:
            self.call("workbench_patch", **payload)
        self.assertEqual(failure.exception.code, "WORKBENCH_CONFLICT")
        with self.assertRaises(tools.WorkbenchError):
            self.call("workbench_patch", revision=1, removeNodes=["tool-note"])
        self.call("workbench_patch", revision=1, removeNodes=["tool-note"], confirm_delete=True)
        self.assertNotIn("tool-link", [r["id"] for r in self.client.request()["relations"]])

    def test_invalid_batch_and_author_do_not_mutate(self):
        before = self.client.request()
        for change in [
            {"nodes": [{"id": "partial", "text": "not saved"}],
             "relations": [{"id": "bad", "from": "partial", "to": "missing"}]},
            {"message": {"id": "bad-message", "text": "impersonation", "contextIds": [], "sender": "user"}},
        ]:
            with self.assertRaises(tools.WorkbenchError):
                self.call("workbench_patch", revision=0, **change)
            self.assertEqual(self.client.request(), before)

    def test_legacy_search_scope_and_discussion(self):
        project_id, query = "bridge-search-project", "scope-test"
        connection = http.client.HTTPConnection(tools.HOST, self.client.port, timeout=3)
        try:
            connection.request("POST", "/api/projects", json.dumps({"id": project_id, "title": "Search"}),
                               {"Content-Type": "application/json"})
            created = connection.getresponse()
            self.assertEqual(created.status, 201)
            created.read()
        finally:
            connection.close()
        route = f"/api/project?projectId={project_id}"
        world = self.client.request(route=route)
        self.client.request("PATCH", route, {
            "revision": world["revision"],
            "nodes": [
                {"id": "library", "text": "Library"},
                {"id": "original", "kind": "reference", "text": query},
                {"id": "appearance", "parentId": "library", "sourceId": "original"},
            ],
            "positions": [{"id": "appearance", "x": 157}],
            "message": {"id": "note", "text": query + " note", "contextIds": ["original"]},
        })
        self.assertEqual(self.call("workbench_search", query=query)["matches"], [])
        matches = self.call("workbench_search", query=query, projectId=project_id,
                            scope_id="library", include_discussion=True)["matches"]
        self.assertEqual([row["id"] for row in matches], ["appearance", "note"])
        self.assertEqual(matches[0]["sourceId"], "original")
        self.assertEqual(matches[0]["position"]["x"], 157)
        leaves = self.call("workbench_search", query=query, projectId=project_id,
                           scope_id=None, kind="reference", include_discussion=True)
        self.assertEqual([row["id"] for row in leaves["matches"]], ["original"])
        with self.assertRaises(tools.WorkbenchError):
            self.call("workbench_search", query=query, projectId="missing")
        with self.assertRaises(tools.WorkbenchError):
            self.call("workbench_search", query=query, projectId=project_id + "&unknown=value")

    def test_legacy_registry_and_native_plugin(self):
        tools.install(self.client)
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            safe = server.Runtime(root, permission_mode="safe")
            try:
                exposed = {row["name"] for row in safe.list_tools()["tools"] if row["name"].startswith("workbench_")}
                self.assertEqual(exposed, {"workbench_search", "workbench_patch"})
                self.assertTrue(safe.call_tool("workbench_patch", {"revision": 0, "nodes": []})["isError"])
                self.assertFalse(safe.call_tool("workbench_search", {"query": "research"})["isError"])
            finally:
                safe.close()
            config = root / "plugins.json"
            allowed = ["workbench_projects", "workbench_read", "workbench_search", "workbench_presence",
                       "workbench_screenshot", "workbench_run_experiment", "workbench_reply",
                       "workbench_worker", "workbench_propose"]
            config.write_text(json.dumps({"mcpServers": {"workbench": {
                "type": "streamable-http", "url": f"http://127.0.0.1:{self.client.port}/mcp"}},
                "allowTools": {"workbench": allowed}}), encoding="utf-8")
            host = PluginHost(config)
            try:
                catalog = {row["name"]: row for row in host.request("workbench")}
                self.assertEqual(set(catalog), set(allowed))
                self.assertIn("management_history", catalog["workbench_read"]["inputSchema"]["properties"]["mode"]["enum"])

                def native(name, **args):
                    result = host.request("workbench", name, args)
                    self.assertFalse(result.get("isError", False), result)
                    return result["structuredContent"]

                project = native("workbench_read", mode="outline")["project"]
                self.assertEqual(project["id"], self.client.request()["id"])
                detail = native("workbench_read", mode="node", nodeId="research-question")
                self.assertEqual(detail["node"]["id"], "research-question")
                self.assertTrue(native("workbench_search", query="research") is not None)
                proposal = native("workbench_propose", id="bridge-proposal", actor="gpt", patch={
                    "revision": 0, "outline": {"title": "Purpose", "text": "Native gateway check"},
                })
                self.assertEqual(self.client.request()["revision"], 0)
                receipt = native("workbench_read", mode="proposal", proposalId=proposal["id"],
                                 reviewId=proposal["reviewId"])
                self.assertEqual(receipt["proposal"]["status"], "pending")
                png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j7xkAAAAASUVORK5CYII="
                position = next(row for row in self.client.request()["positions"] if row["id"] == "research-question")
                self.client._request_json("POST", "/api/collaboration/presence", {
                    "id": "person", "actor": "user", "scope": None, "selection": ["research-question"],
                    "camera": {"x": position["x"] - 70, "y": position["y"] - 70, "z": 1},
                    "viewport": {"width": 450, "height": 330},
                    "screenshot": {"mimeType": "image/png", "data": png, "revision": 0},
                })
                image = host.request("workbench", "workbench_screenshot", {"participantId": "person"})
                self.assertFalse(image.get("isError", False), image)
                self.assertIn({"type": "image", "mimeType": "image/png", "data": png}, image["content"])
            finally:
                host.close()


if __name__ == "__main__":
    unittest.main()
