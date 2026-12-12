"""Bounded, metadata-only audit for MCP HTTP request and response lifecycles."""
from __future__ import annotations

import json
import logging
import posixpath
import re
import secrets
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path


_METHODS = {
    "initialize", "notifications/initialized", "notifications/cancelled",
    "ping", "tools/list", "tools/call", "resources/list", "resources/read",
    "resources/templates/list", "prompts/list", "prompts/get",
}
_STATUSES = {"running", "exited", "timeout", "terminated", "granted",
             "denied", "unsupported", "failed", "required"}


def _client_hint(headers):
    # Never retain the raw user agent, cookies, tokens, or client identifiers.
    agent = str(headers.get("User-Agent", "")).lower()
    if "gemini" in agent or "google" in agent:
        return "google"
    if "openai" in agent or "chatgpt" in agent:
        return "openai"
    if "claude" in agent or "anthropic" in agent:
        return "anthropic"
    return "unknown"


def _error_code(value):
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", value):
        return value
    return None


def install(server, path: Path, *, download_operations=frozenset()):
    """Audit transport stages without changing authorization or dispatch."""
    handler = server.MCPHandler
    if getattr(handler, "_persistent_http_audit_installed", False):
        return
    logger = logging.getLogger("coding-tools-mcp.http-audit")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    path.parent.mkdir(parents=True, exist_ok=True)
    sink = RotatingFileHandler(path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8")
    sink.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(sink)

    original_post = handler.do_POST
    original_rpc = handler.handle_rpc
    original_response = handler.send_response

    def event(context, phase, **fields):
        try:
            record = {
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "request": context["id"],
                "client_hint": context["client"],
                "phase": phase,
                **fields,
            }
            logger.info(json.dumps(record, ensure_ascii=True, separators=(",", ":")))
        except Exception:
            # Diagnostics must not change the outcome of a request.
            pass

    def do_POST(self):
        if posixpath.normpath(self.path.split("?", 1)[0]) != server.MCP_ENDPOINT_PATH:
            return original_post(self)
        context = {"id": secrets.token_hex(8), "client": _client_hint(self.headers),
                   "start": time.monotonic(), "http_status": None}
        self._persistent_http_audit_context = context
        event(context, "http_in")
        failure = None
        try:
            return original_post(self)
        except BaseException as exc:
            failure = type(exc).__name__
            raise
        finally:
            event(context, "http_out", http_status=context["http_status"],
                  duration_ms=round((time.monotonic() - context["start"]) * 1000),
                  completed=failure is None, transport_error=failure)
            self._persistent_http_audit_context = None

    def send_response(self, code, message=None):
        context = getattr(self, "_persistent_http_audit_context", None)
        if context is not None:
            context["http_status"] = code
        return original_response(self, code, message)

    def handle_rpc(self, request, **kwargs):
        context = getattr(self, "_persistent_http_audit_context", None)
        if context is None:
            return original_rpc(self, request, **kwargs)
        method = request.get("method")
        method = method if isinstance(method, str) and method in _METHODS else "other"
        params = request.get("params")
        name = params.get("name") if method == "tools/call" and isinstance(params, dict) else None
        tool = name if isinstance(name, str) and name in server.TOOL_REGISTRY else None
        start = time.monotonic()
        event(context, "rpc_in", method=method, tool=tool)
        try:
            response = original_rpc(self, request, **kwargs)
        except BaseException as exc:
            event(context, "rpc_exception", method=method, tool=tool,
                  exception=type(exc).__name__, duration_ms=round((time.monotonic() - start) * 1000))
            raise
        fields = {"method": method, "tool": tool,
                  "duration_ms": round((time.monotonic() - start) * 1000)}
        if isinstance(response, dict):
            error = response.get("error")
            if isinstance(error, dict):
                fields["rpc_error"] = _error_code(error.get("code"))
            result = response.get("result")
            if method == "tools/call" and isinstance(result, dict):
                fields["tool_error"] = bool(result.get("isError", False))
                structured = result.get("structuredContent")
                if isinstance(structured, dict):
                    error = structured.get("error")
                    if isinstance(error, dict):
                        fields["tool_error_code"] = _error_code(error.get("code"))
                        details = error.get("details")
                        if isinstance(details, dict):
                            permission = details.get("permission")
                            if permission in ("network", "destructive_command", "long_timeout",
                                              "sensitive_env", "shell_expansion", "inline_script",
                                              "privileged_executable", "write_generated_or_ignored"):
                                fields["permission"] = permission
                            if details.get("reason") == "download_install":
                                fields["permission_reason"] = "download_install"
                                operation = details.get("operation")
                                if isinstance(operation, str) and operation in download_operations:
                                    fields["permission_operation"] = operation
                                state = details.get("approval_state")
                                if state in ("missing", "invalid_or_consumed", "expired", "command_mismatch", "granted"):
                                    fields["approval_state"] = state
                    status = structured.get("status")
                    if isinstance(status, str) and status in _STATUSES:
                        fields["tool_status"] = status
                    if isinstance(structured.get("exit_code"), int):
                        fields["exit_code"] = structured["exit_code"]
        else:
            fields["notification"] = response is None
        event(context, "rpc_out", **fields)
        return response

    handler.do_POST = do_POST
    handler.handle_rpc = handle_rpc
    handler.send_response = send_response
    handler._persistent_http_audit_installed = True
