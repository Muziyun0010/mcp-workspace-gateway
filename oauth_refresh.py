"""Persistent, rotating OAuth refresh grants for the upstream MCP server."""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import jwt

IDLE_SECONDS = 90 * 86400
ABSOLUTE_SECONDS = 365 * 86400
MAX_FAMILIES = 4096
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{64}")


class InvalidGrant(ValueError):
    pass


class RefreshStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        with self._transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS refresh_grants (
                digest TEXT PRIMARY KEY, family TEXT NOT NULL,
                client_id TEXT NOT NULL, resource TEXT NOT NULL,
                expires INTEGER NOT NULL, absolute_expires INTEGER NOT NULL,
                used INTEGER NOT NULL DEFAULT 0)""")
            db.execute("CREATE INDEX IF NOT EXISTS refresh_family ON refresh_grants(family)")

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _digest(key: bytes, token: str) -> str:
        return hmac.new(key, b"mcp-refresh-v1:" + token.encode("ascii"), hashlib.sha256).hexdigest()

    @staticmethod
    def _prune(db, now: int) -> None:
        db.execute("DELETE FROM refresh_grants WHERE absolute_expires <= ?", (now,))
        db.execute("""DELETE FROM refresh_grants WHERE family IN
            (SELECT family FROM refresh_grants WHERE used=0 AND expires<=?)""", (now,))

    def _insert(self, db, key: bytes, family: str, client_id: str,
                resource: str, now: int, absolute: int) -> str:
        token = secrets.token_urlsafe(48)
        db.execute("INSERT INTO refresh_grants VALUES (?, ?, ?, ?, ?, ?, 0)",
                   (self._digest(key, token), family, client_id, resource,
                    min(now + IDLE_SECONDS, absolute), absolute))
        return token

    def issue(self, key: bytes, client_id: str, resource: str) -> str:
        now = int(time.time())
        with self._transaction() as db:
            self._prune(db, now)
            if db.execute("SELECT count(*) FROM refresh_grants WHERE used=0").fetchone()[0] >= MAX_FAMILIES:
                raise RuntimeError("refresh grant capacity reached")
            return self._insert(db, key, secrets.token_hex(24), client_id,
                                resource, now, now + ABSOLUTE_SECONDS)

    def rotate(self, key: bytes, token: str, client_id: str,
               resource: str) -> str:
        if not TOKEN_PATTERN.fullmatch(token):
            raise InvalidGrant("Invalid or expired refresh token")
        digest = self._digest(key, token)
        now = int(time.time())
        replacement = None
        with self._transaction() as db:
            self._prune(db, now)
            row = db.execute("""SELECT family, client_id, resource, expires,
                absolute_expires, used FROM refresh_grants WHERE digest=?""",
                             (digest,)).fetchone()
            if row:
                family, owner, bound_resource, expires, absolute, used = row
                if owner == client_id and bound_resource == resource:
                    if used:
                        # A previously rotated token was presented again.
                        # Revoke the entire family, including its latest token.
                        db.execute("DELETE FROM refresh_grants WHERE family=?", (family,))
                    elif now < expires and now < absolute:
                        db.execute("UPDATE refresh_grants SET used=1 WHERE digest=?", (digest,))
                        replacement = self._insert(db, key, family, owner,
                                                   bound_resource, now, absolute)
        if replacement is None:
            raise InvalidGrant("Invalid or expired refresh token")
        return replacement


def _normalize_resource_form(form: str, base: str, endpoint: str) -> str:
    """Map the exact transport URL to the existing resource identifier.

    The upstream issuer and token audience use the origin. Both identifiers
    refer to the same MCP service; do not accept other hosts or paths.
    """
    params = urllib.parse.parse_qsl(form, keep_blank_values=True)
    resources = [value for key, value in params if key == "resource"]
    if len(resources) != 1 or resources[0].rstrip("/") != base + endpoint:
        return form
    return urllib.parse.urlencode([(key, base if key == "resource" else value)
                                  for key, value in params])


def install(path: Path) -> None:
    import coding_tools_mcp.oauth as oauth
    import coding_tools_mcp.server as server

    handler = server.MCPHandler
    if getattr(handler, "_persistent_refresh_installed", False):
        return
    store = RefreshStore(path)
    original = handler.handle_oauth_token
    authorize_get = handler.handle_oauth_authorize_get
    authorize_post = handler.handle_oauth_authorize_post
    supported = tuple(dict.fromkeys((*oauth.OAUTH_GRANT_TYPES_SUPPORTED, "refresh_token")))
    oauth.OAUTH_GRANT_TYPES_SUPPORTED = supported
    server.OAUTH_GRANT_TYPES_SUPPORTED = supported

    def normalize(self: Any, form: str) -> str:
        return _normalize_resource_form(form, self.oauth_base_url(), "/mcp")

    def handle_authorize_get(self: Any) -> None:
        if self.runtime.oauth_config is None:
            return authorize_get(self)
        original_path = self.path
        path, separator, query = original_path.partition("?")
        self.path = path + separator + normalize(self, query)
        try:
            authorize_get(self)
        finally:
            self.path = original_path

    def handle_authorize_post(self: Any) -> None:
        if self.runtime.oauth_config is None:
            return authorize_post(self)
        read_body = self._read_oauth_body

        def read_normalized_body():
            body = read_body()
            if body is None or self.headers.get_content_type().lower() != "application/x-www-form-urlencoded":
                return body
            try:
                return normalize(self, body.decode("utf-8")).encode("utf-8")
            except UnicodeError:
                return body

        self._read_oauth_body = read_normalized_body
        try:
            authorize_post(self)
        finally:
            self._read_oauth_body = read_body

    def handle_token(self: Any) -> None:
        cfg = self.runtime.oauth_config
        if cfg is None:
            return original(self)
        body = self._read_oauth_body()
        if body is None:
            return

        def error(code: str, status: int = 400) -> None:
            headers = {"Pragma": "no-cache"}
            if status == 401:
                headers["WWW-Authenticate"] = 'Basic realm="coding-tools-mcp"'
            self.send_json({"error": code}, status=status, extra_headers=headers)

        if self.headers.get_content_type().lower() != "application/x-www-form-urlencoded":
            return error("invalid_request")
        try:
            params = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True,
                                           max_num_fields=64)
        except (UnicodeError, ValueError):
            return error("invalid_request")
        if any(len(values) != 1 for values in params.values()):
            return error("invalid_request")

        # Normalize before either the code exchange or refresh grant is checked.
        # Keep all existing client, PKCE and resource checks in place.
        normalized = normalize(self, body.decode("utf-8"))
        if normalized != body.decode("utf-8"):
            body = normalized.encode("utf-8")
            params = urllib.parse.parse_qs(normalized, keep_blank_values=True)

        def value(name: str) -> str:
            return params.get(name, [""])[0]

        resource = self.oauth_base_url()
        if value("grant_type") == "refresh_token":
            client_id, secret = value("client_id"), value("client_secret")
            method = "client_secret_post" if secret else "none"
            auth = self.headers.get("Authorization", "")
            if auth:
                if not auth.startswith("Basic ") or "client_secret" in params:
                    return error("invalid_client", 401)
                try:
                    decoded = base64.b64decode(auth[6:], validate=True).decode("utf-8")
                    basic_id, sep, basic_secret = decoded.partition(":")
                    if not sep:
                        raise ValueError("invalid basic credentials")
                    basic_id = urllib.parse.unquote_plus(basic_id)
                    if client_id and client_id != basic_id:
                        raise ValueError("conflicting client_id")
                    client_id = basic_id
                    secret = urllib.parse.unquote_plus(basic_secret)
                    method = "client_secret_basic"
                except (ValueError, UnicodeError):
                    return error("invalid_client", 401)
            if not cfg.registry.authenticates(client_id, secret, method):
                return error("invalid_client", 401 if auth else 400)
            if "resource" in params and value("resource").rstrip("/") != resource:
                return error("invalid_target")
            if "scope" in params and value("scope") != "mcp":
                return error("invalid_scope")
            try:
                replacement = store.rotate(cfg.token_secret, value("refresh_token"), client_id, resource)
            except InvalidGrant:
                return error("invalid_grant")
            except sqlite3.Error:
                return error("server_error", 500)
            return self.send_json({
                "access_token": oauth.create_access_token(cfg, resource, client_id=client_id),
                "token_type": "Bearer", "expires_in": cfg.token_ttl,
                "refresh_token": replacement, "scope": "mcp",
            }, extra_headers={"Pragma": "no-cache"})

        # Reuse the upstream authorization-code path verbatim, including PKCE,
        # client authentication, single-use codes and resource validation.
        # The body was already read; replay it only for this handler invocation.
        read_body, send_json = self._read_oauth_body, self.send_json

        def send_with_refresh(payload: Any, *, status=200, extra_headers=None, head_only=False):
            if status == 200 and isinstance(payload, dict) and "access_token" in payload:
                try:
                    claims = jwt.decode(payload["access_token"], cfg.token_secret,
                                        algorithms=["HS256"], audience=resource, issuer=resource)
                    client_id = claims["client_id"]
                    if not isinstance(client_id, str) or cfg.registry.get(client_id) is None:
                        raise InvalidGrant("Unknown client")
                    token = store.issue(cfg.token_secret, client_id, resource)
                except (jwt.PyJWTError, KeyError, InvalidGrant, RuntimeError, sqlite3.Error):
                    return send_json({"error": "server_error"}, status=500,
                                     extra_headers={"Pragma": "no-cache"})
                payload = {**payload, "refresh_token": token, "scope": "mcp"}
                extra_headers = {**(extra_headers or {}), "Pragma": "no-cache"}
            return send_json(payload, status=status, extra_headers=extra_headers, head_only=head_only)

        self._read_oauth_body = lambda: body
        self.send_json = send_with_refresh
        try:
            original(self)
        finally:
            self._read_oauth_body = read_body
            self.send_json = send_json

    handler.handle_oauth_authorize_get = handle_authorize_get
    handler.handle_oauth_authorize_post = handle_authorize_post
    handler.handle_oauth_token = handle_token
    handler._persistent_refresh_installed = True
