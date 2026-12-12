"""Legacy REST search and direct patch; native MCP uses the plugin host."""
from __future__ import annotations

import http.client
import json
import re
from collections import Counter
from urllib.parse import urlencode

HOST = "127.0.0.1"
PORT = 4317
MAX_RESPONSE = 32 * 1024 * 1024
MAX_REQUEST = 2_000_000
MAX_BATCH = 100
PROJECT_ID_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9_:-]{0,95}$"
KINDS = ["note", "question", "evidence", "decision", "ir", "hypothesis",
         "requirement", "constraint", "reference", "code", "research"]
STR = {"type": "string"}
ID = {"type": "string", "minLength": 1, "maxLength": 96}
BOOL = {"type": "boolean"}
NUM = {"type": "number"}


def obj(properties, required=()):
    return {"type": "object", "properties": properties,
            "required": list(required), "additionalProperties": False}


def arr(items):
    return {"type": "array", "items": items, "maxItems": MAX_BATCH}


PAGE = {"offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50}}
NULL_ID = {"type": ["string", "null"]}
PORT_SCHEMA = obj({"id": ID, "direction": {**STR, "enum": ["in", "out"]},
                   "side": {**STR, "enum": ["top", "right", "bottom", "left"]},
                   "offset": NUM, "name": {**STR, "maxLength": 120}},
                  ("id", "direction", "side", "offset", "name"))
NODE = obj({"id": ID, "text": {**STR, "maxLength": 20000},
            "kind": {**STR, "enum": KINDS}, "stable": BOOL, "parentId": NULL_ID,
            "ports": arr(PORT_SCHEMA), "color": NULL_ID, "tags": arr(STR)}, ("id",))
POSITION = obj({"id": ID, **{k: NUM for k in ("x", "y", "w", "h", "angle", "z")}}, ("id",))
RELATION = obj({"id": ID, "from": ID, "to": ID, "label": {**STR, "maxLength": 500},
                "fromPort": ID, "toPort": ID, "color": NULL_ID}, ("id",))
MESSAGE = obj({"id": ID, "text": {**STR, "maxLength": 10000},
               "contextIds": arr(ID),
               "sender": {**STR, "enum": ["agent", "gpt", "codex"]}},
              ("id", "text", "contextIds"))
SCHEMAS = {
    "workbench_search": obj({
        "query": {**STR, "minLength": 1, "maxLength": 500},
        "projectId": {**ID, "pattern": PROJECT_ID_PATTERN,
                      "description": "可指定 workbench_projects 返回的项目 ID。省略时搜索默认项目。"},
        "kind": {**STR, "enum": KINDS},
        "scope_id": {**NULL_ID, "description": "省略时跨所有空间搜索；显式 null 只查根空间。"},
        "include_discussion": BOOL, **PAGE,
    }, ("query",)),
    "workbench_patch": obj({
        "revision": {"type": "integer", "minimum": 0,
                     "description": "必须使用读取时的 revision；409 后重新读取并重新评估，不要盲目重试。"},
        "nodes": arr(NODE), "positions": arr(POSITION), "relations": arr(RELATION),
        "removeNodes": arr(ID), "removeRelations": arr(ID), "message": MESSAGE,
        "dry_run": {**BOOL, "description": "服务端校验整个批次但不保存、不增加 revision。"},
        "confirm_delete": {**BOOL, "description": "删除节点或连接时必须显式为 true。删除节点会移除关联连接。"},
    }, ("revision",)),
}
DESCRIPTIONS = {
    "workbench_search": ("Search Project World", "在指定项目内按关键词查找节点标题、正文、标签及可选讨论记录。复用对象保留所在空间和原对象 ID。"),
    "workbench_patch": ("Patch Project World", "原子提交节点、位置、关系、删除和带引用的 AI 讨论消息。必填 revision；支持 dry_run；删除必须明确 confirm_delete。不会启动模型或执行代码。"),
}


class WorkbenchError(Exception):
    def __init__(self, code, message, *, category="runtime", retryable=False, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.category = category
        self.retryable = retryable
        self.details = details or {}

def invalid(message):
    return WorkbenchError("WORKBENCH_INVALID", message, category="validation")


class WorkbenchClient:
    def __init__(self, port=PORT):
        self.port = port

    def request(self, method="GET", route="/api/project", payload=None):
        result = self._request_json(method, route, payload)
        if not isinstance(result.get("revision"), int):
            raise WorkbenchError("WORKBENCH_PROTOCOL", "工作台响应缺少 revision。")
        return result

    def _request_json(self, method, route, payload):
        body = None if payload is None else json.dumps(
            payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        if body is not None and len(body) > MAX_REQUEST:
            raise invalid("批量请求超过 2 MB。")
        connection = http.client.HTTPConnection(HOST, self.port, timeout=12)
        try:
            connection.request(method, route, body=body, headers={
                "Accept": "application/json", "Content-Type": "application/json; charset=utf-8",
            })
            response = connection.getresponse()
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise WorkbenchError("WORKBENCH_RESPONSE_LIMIT", "工作台响应超过读取限制。请缩小读取范围。")
            try:
                result = json.loads(raw)
            except (ValueError, UnicodeError) as exc:
                raise WorkbenchError("WORKBENCH_PROTOCOL", "工作台未返回合法 JSON。") from exc
            if not isinstance(result, dict):
                raise WorkbenchError("WORKBENCH_PROTOCOL", "工作台响应须为 JSON 对象。")
            if response.status == 409:
                raise WorkbenchError("WORKBENCH_CONFLICT", "项目版本已变化。请重新读取并评估修改。",
                                     category="conflict", retryable=True, details={"revision": result.get("revision")})
            if response.status == 400:
                raise invalid(result.get("error", "修改未通过校验。"))
            if response.status != 200:
                raise WorkbenchError("WORKBENCH_HTTP_ERROR", f"工作台返回 HTTP {response.status}。",
                                     details={"status": response.status})
            return result
        except (OSError, http.client.HTTPException) as exc:
            raise WorkbenchError("WORKBENCH_OFFLINE",
                                 "无法访问本机工作台 127.0.0.1:4317，请检查服务。若写入期间断开，请先读取确认是否已提交。",
                                 retryable=True) from exc
        finally:
            connection.close()

def project_header(world):
    return {key: world[key] for key in ("id", "title", "schemaVersion", "revision")}


def page(rows, args, default=15):
    offset, limit = args.get("offset", 0), args.get("limit", default)
    if not (type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 50):
        raise invalid("offset 须非负，limit 须为 1 至 50。")
    return rows[offset:offset+limit], {"total": len(rows), "offset": offset, "limit": limit,
                                       "next_offset": offset+limit if offset+limit < len(rows) else None}


def node_record(node, positions, child_counts):
    record = dict(node)
    text = record.pop("text", "")
    record["title"] = text.split("\n", 1)[0][:180] or "未命名节点"
    record["preview"] = text[:480]
    record["text_truncated"] = len(text) > 480
    record["position"] = positions.get(node["id"])
    record["child_count"] = child_counts[node["id"]]
    if "ports" not in record:
        record["ports"] = [
            {"id": "in", "direction": "in", "side": "left", "offset": .7, "name": ""},
            {"id": "out", "direction": "out", "side": "right", "offset": .7, "name": ""},
        ]
    return record


def indexes(world):
    return ({n["id"]: n for n in world["nodes"]},
            {p["id"]: p for p in world["positions"]},
            Counter(n.get("parentId") for n in world["nodes"]))


def match_excerpt(text, query):
    at = text.casefold().find(query)
    start = max(0, at - 120)
    return ("…" if start else "") + text[start:start+400]


def search_world(client, args):
    q = args["query"].strip().casefold()
    if not q:
        raise invalid("关键词不能为空。")
    route = "/api/project"
    if "projectId" in args:
        project_id = args["projectId"]
        if not isinstance(project_id, str) or not re.fullmatch(PROJECT_ID_PATTERN, project_id):
            raise invalid("项目 ID 格式无效。")
        route += "?" + urlencode({"projectId": project_id})
    world = client.request(route=route)
    nodes, positions, children = indexes(world)
    scope = args.get("scope_id")
    if scope is not None and scope not in nodes:
        raise invalid(f"找不到空间 {scope}。")

    def object_id(node):
        return node.get("sourceId") or node["id"]

    scoped = "scope_id" in args
    appearances = [node for node in world["nodes"] if not scoped or node.get("parentId") == scope]
    scoped_objects = {object_id(node) for node in appearances} if scoped else set()
    hits = []
    for appearance in appearances:
        source = nodes.get(object_id(appearance), {})
        node = {**source, **appearance}
        if args.get("kind") and node["kind"] != args["kind"]:
            continue
        text = node["text"]
        tags = node.get("tags", [])
        if q not in text.casefold() and not any(q in tag.casefold() for tag in tags):
            continue
        hits.append({"type": "node", **node_record(node, positions, children),
                     "excerpt": match_excerpt(text, q)})
    if args.get("include_discussion", False) and not args.get("kind"):
        for m in reversed(world["messages"]):
            if scoped and not any(i in nodes and object_id(nodes[i]) in scoped_objects for i in m["contextIds"]):
                continue
            if q in m["text"].casefold():
                hits.append({"type": "message", "id": m["id"], "sender": m["sender"],
                             "contextIds": m["contextIds"], "contextRevision": m["contextRevision"],
                             "excerpt": match_excerpt(m["text"], q)})
    records, pagination = page(hits, args)
    return {"project": project_header(world), "query": args["query"], "matches": records, "page": pagination}


def patch_world(client, args):
    payload = {key: value for key, value in args.items() if key not in ("dry_run", "confirm_delete")}
    if type(payload.get("revision")) is not int or payload["revision"] < 0:
        raise invalid("必须提供读取时的 revision。")
    for key in ("nodes", "positions", "relations", "removeNodes", "removeRelations"):
        if len(payload.get(key, [])) > MAX_BATCH:
            raise invalid(f"{key} 每批最多 {MAX_BATCH} 项。")
    if not any(payload.get(k) for k in payload if k != "revision"):
        raise invalid("没有需要提交的修改。")
    if (payload.get("removeNodes") or payload.get("removeRelations")) and not args.get("dry_run") and args.get("confirm_delete") is not True:
        raise invalid("删除操作必须明确提供 confirm_delete=true。建议先 dry_run。")
    if "message" in payload:
        m = dict(payload["message"])
        m.setdefault("sender", "agent")
        if m["sender"] not in ("agent", "gpt", "codex"):
            raise invalid("AI 工具不能以用户身份写入讨论。")
        payload["message"] = m
    dry = args.get("dry_run", False)
    world = client.request("POST" if dry else "PATCH",
                           "/api/project/preview" if dry else "/api/project", payload)
    result = {"status": "preview" if dry else "committed", "project": project_header(world),
              "based_on_revision": payload["revision"], "persisted": not dry,
              "affected": {key: [r["id"] for r in payload.get(key, [])] for key in ("nodes", "positions", "relations")},
              "removed_nodes": payload.get("removeNodes", []), "removed_relations": payload.get("removeRelations", []),
              "counts": {k: len(world[k]) for k in ("nodes", "relations", "messages")}}
    if "message" in payload:
        result["message"] = {k: payload["message"][k] for k in ("id", "sender", "contextIds")}
    return result


HANDLERS = {"workbench_search": search_world, "workbench_patch": patch_world}


def execute(name, args, client=None):
    if name not in HANDLERS:
        raise invalid("未知工作台工具。")
    result = HANDLERS[name](client or WorkbenchClient(), args)
    return {"ok": True, **result}


def model_text(result):
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if len(text) <= 48_000:
        return text
    return text[:46_000] + "\n[输出过长：请减小 limit，或使用原生工作台 MCP 读取单个节点。]"


def install(client=None):
    """Register only the legacy capabilities not provided by native MCP."""
    import coding_tools_mcp.server as server
    from extension_registry import register

    client = client or WorkbenchClient()

    def make_handler(name):
        def handler(runtime, args):
            if name == "workbench_patch" and runtime.permission_mode not in ("trusted", "dangerous"):
                raise server.ToolFailure("WORKBENCH_PERMISSION", "此连接没有工作台写入权限。", category="permission")
            try:
                result = execute(name, args, client)
                result["summary"] = model_text(result)
                return result
            except WorkbenchError as exc:
                raise server.ToolFailure(exc.code, exc.message, category=exc.category,
                                         retryable=exc.retryable, details=exc.details) from exc
        return handler

    register("workbench-legacy", {
        name: (server.ToolSpec(title=title, description=description,
                              read_only=name == "workbench_search",
                              destructive=name == "workbench_patch",
                              idempotent=name == "workbench_search", open_world=False),
               make_handler(name))
        for name, (title, description) in DESCRIPTIONS.items()
    }, SCHEMAS)
