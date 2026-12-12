import base64
import hashlib
import http.client
import json
import secrets
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import coding_tools_mcp.oauth as oauth
import coding_tools_mcp.server as server
import oauth_refresh


class RefreshStoreTests(unittest.TestCase):
    def test_rotation_persistence_binding_and_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "grants.sqlite3"
            key = secrets.token_bytes(32)
            first = oauth_refresh.RefreshStore(path).issue(key, "client", "https://example.test")
            store = oauth_refresh.RefreshStore(path)
            for wrong_key, client, resource in [
                (secrets.token_bytes(32), "client", "https://example.test"),
                (key, "other", "https://example.test"),
                (key, "client", "https://other.test"),
            ]:
                with self.assertRaises(oauth_refresh.InvalidGrant):
                    store.rotate(wrong_key, first, client, resource)
            second = store.rotate(key, first, "client", "https://example.test")
            self.assertNotEqual(first, second)
            self.assertNotIn(first.encode(), path.read_bytes())
            self.assertNotIn(second.encode(), path.read_bytes())
            with self.assertRaises(oauth_refresh.InvalidGrant):
                store.rotate(key, first, "client", "https://example.test")
            with self.assertRaises(oauth_refresh.InvalidGrant):
                store.rotate(key, second, "client", "https://example.test")
            expired = store.issue(key, "client", "https://example.test")
            db = sqlite3.connect(path)
            try:
                db.execute("UPDATE refresh_grants SET expires=0")
                db.commit()
            finally:
                db.close()
            with self.assertRaises(oauth_refresh.InvalidGrant):
                store.rotate(key, expired, "client", "https://example.test")


class RefreshHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.original = server.MCPHandler.handle_oauth_token
        cls.original_authorize_get = server.MCPHandler.handle_oauth_authorize_get
        cls.original_authorize_post = server.MCPHandler.handle_oauth_authorize_post
        cls.grants = oauth.OAUTH_GRANT_TYPES_SUPPORTED, server.OAUTH_GRANT_TYPES_SUPPORTED
        cls.addClassCleanup(cls.restore)
        oauth_refresh.install(Path(cls.temp.name) / "refresh.sqlite3")
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.MCPHandler)
        cls.addClassCleanup(cls.httpd.server_close)
        cls.origin = f"http://127.0.0.1:{cls.httpd.server_port}"
        cls.cfg = oauth.OAuthConfig(password="test-only-password", server_url=cls.origin,
                                    token_secret=secrets.token_bytes(32))
        cls.httpd.runtime = SimpleNamespace(oauth_config=cls.cfg, auth_token=None)
        thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(cls.httpd.shutdown)

    @classmethod
    def restore(cls):
        server.MCPHandler.handle_oauth_token = cls.original
        server.MCPHandler.handle_oauth_authorize_get = cls.original_authorize_get
        server.MCPHandler.handle_oauth_authorize_post = cls.original_authorize_post
        del server.MCPHandler._persistent_refresh_installed
        oauth.OAUTH_GRANT_TYPES_SUPPORTED, server.OAUTH_GRANT_TYPES_SUPPORTED = cls.grants

    def request(self, path, values=None, *, authorization=None, json_body=False):
        connection = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
        try:
            headers = {}
            if authorization:
                headers["Authorization"] = authorization
            if values is not None:
                headers["Content-Type"] = "application/json" if json_body else "application/x-www-form-urlencoded"
                body = json.dumps(values) if json_body else urllib.parse.urlencode(values)
            else:
                body = None
            connection.request("POST" if values is not None else "GET", path, body, headers)
            response = connection.getresponse()
            raw = response.read()
            payload = json.loads(raw) if raw and response.getheader("Content-Type", "").startswith("application/json") else raw.decode("utf-8") if raw else None
            return response.status, response.getheaders(), payload
        finally:
            connection.close()

    def authorize(self, method, *, resource_suffix=""):
        status, _, registration = self.request("/oauth/register", {
            "redirect_uris": ["https://example.test/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_method": method,
        }, json_body=True)
        self.assertEqual(status, 201)
        self.assertIn("refresh_token", registration["grant_types"])
        client = registration["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        redirect = "https://example.test/callback"
        params = {
            "client_id": client, "redirect_uri": redirect, "resource": self.origin + resource_suffix,
            "code_challenge": challenge, "code_challenge_method": "S256", "response_type": "code",
        }
        status, _, _ = self.request("/oauth/authorize?" + urllib.parse.urlencode(params))
        self.assertEqual(status, 200)
        for invalid in (self.origin + "/other", "https://other.test/mcp", ""):
            status, _, _ = self.request("/oauth/authorize?" + urllib.parse.urlencode({**params, "resource": invalid}))
            self.assertEqual(status, 400)
        status, headers, _ = self.request("/oauth/authorize", {
            **params,
            "password": self.cfg.password,
        })
        self.assertEqual(status, 302)
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(dict(headers)["Location"]).query)["code"][0]
        credentials = {"client_id": client}
        auth = None
        if method == "client_secret_post":
            credentials["client_secret"] = registration["client_secret"]
        elif method == "client_secret_basic":
            auth = "Basic " + base64.b64encode((client + ":" + registration["client_secret"]).encode()).decode()
            credentials = {}
        status, headers, issued = self.request("/oauth/token", {
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect,
            "resource": self.origin + resource_suffix, "code_verifier": verifier, **credentials,
        }, authorization=auth)
        self.assertEqual(status, 200)
        self.assertEqual(dict(headers)["Cache-Control"], "no-store")
        self.assertTrue(oauth.validate_access_token(issued["access_token"], self.cfg, self.origin))
        return credentials, auth, issued

    def test_metadata_and_refresh_for_all_client_auth_methods(self):
        status, _, metadata = self.request("/.well-known/oauth-authorization-server")
        self.assertEqual(status, 200)
        self.assertIn("refresh_token", metadata["grant_types_supported"])
        for method in ("none", "client_secret_post", "client_secret_basic"):
            with self.subTest(method=method):
                suffix = "/mcp" if method == "client_secret_post" else ""
                credentials, auth, issued = self.authorize(method, resource_suffix=suffix)
                form = {"grant_type": "refresh_token", "refresh_token": issued["refresh_token"], **credentials}
                self.assertFalse(oauth.validate_access_token(issued["refresh_token"], self.cfg, self.origin))
                status, _, _ = self.request("/oauth/token", {**form, "resource": "https://other.test"}, authorization=auth)
                self.assertEqual(status, 400)
                status, _, _ = self.request("/oauth/token", {**form, "resource": self.origin + "/other"}, authorization=auth)
                self.assertEqual(status, 400)
                status, _, _ = self.request("/oauth/token", {**form, "scope": "admin"}, authorization=auth)
                self.assertEqual(status, 400)
                if method == "client_secret_post":
                    status, _, _ = self.request("/oauth/token", {**form, "client_secret": "wrong"})
                    self.assertEqual(status, 400)
                status, _, renewed = self.request("/oauth/token", {**form, "resource": self.origin + suffix}, authorization=auth)
                self.assertEqual(status, 200)
                self.assertTrue(oauth.validate_access_token(renewed["access_token"], self.cfg, self.origin))
                self.assertNotEqual(renewed["refresh_token"], issued["refresh_token"])
                status, _, error = self.request("/oauth/token", form, authorization=auth)
                self.assertEqual((status, error["error"]), (400, "invalid_grant"))
                status, _, error = self.request("/oauth/token", {**form, "refresh_token": renewed["refresh_token"]}, authorization=auth)
                self.assertEqual((status, error["error"]), (400, "invalid_grant"))


if __name__ == "__main__":
    unittest.main()
