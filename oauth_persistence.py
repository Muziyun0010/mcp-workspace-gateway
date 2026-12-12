"""Persistent OAuth state and lifecycle commands; upstream protocol stays authoritative."""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any


STATE_VERSION = 1
DEFAULT_CLIENT_RETENTION_DAYS = 180
CLIENT_TOUCH_PERSIST_INTERVAL_SECONDS = 60 * 60
PROGRAM_DATA = Path(os.environ.get("PROGRAMDATA") or r"C:\ProgramData")
SERVICE_DIR = PROGRAM_DATA / "CodingToolsMCP"
AUTH_DIR = SERVICE_DIR / "auth"
STATE_FILE = AUTH_DIR / "oauth-state.json"

_state_lock = threading.Lock()


def _secure_auth_dir() -> None:
    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        return

    # Keep the OAuth password, token signing key, and client secret digests out
    # of the normal ProgramData read ACL. Use SIDs so this also works on
    # non-English Windows installations.
    command = [
        "icacls",
        str(AUTH_DIR),
        "/inheritance:r",
        "/grant:r",
        "*S-1-5-18:(OI)(CI)F",       # LocalSystem
        "*S-1-5-32-544:(OI)(CI)F",   # Built-in Administrators
    ]
    completed = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"failed to secure OAuth state directory with icacls: {AUTH_DIR}")


def _validate_state(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
        raise RuntimeError(f"unsupported or invalid OAuth state file: {STATE_FILE}")

    password = state.get("authorize_password")
    token_secret_hex = state.get("token_secret_hex")
    clients = state.get("clients")
    if not isinstance(password, str) or not password:
        raise RuntimeError("OAuth state is missing authorize_password")
    if not isinstance(token_secret_hex, str):
        raise RuntimeError("OAuth state is missing token_secret_hex")
    try:
        token_secret = bytes.fromhex(token_secret_hex)
    except ValueError as exc:
        raise RuntimeError("OAuth state token_secret_hex is invalid") from exc
    if len(token_secret) < 32:
        raise RuntimeError("OAuth state token signing secret is too short")
    if not isinstance(clients, list):
        raise RuntimeError("OAuth state clients must be a list")

    now = int(time.time())
    normalized_clients: list[dict[str, Any]] = []
    seen_client_ids: set[str] = set()
    for raw_client in clients:
        if not isinstance(raw_client, dict):
            raise RuntimeError("OAuth state contains a non-object client record")
        client_id = raw_client.get("client_id")
        redirect_uris = raw_client.get("redirect_uris")
        auth_method = raw_client.get("token_endpoint_auth_method")
        if not isinstance(client_id, str) or not client_id:
            raise RuntimeError("OAuth state contains a client without client_id")
        if client_id in seen_client_ids:
            raise RuntimeError(f"OAuth state contains duplicate client_id: {client_id}")
        seen_client_ids.add(client_id)
        if not isinstance(redirect_uris, list) or not redirect_uris or not all(
            isinstance(item, str) and item for item in redirect_uris
        ):
            raise RuntimeError(f"OAuth client {client_id} has invalid redirect_uris")
        if auth_method not in {"none", "client_secret_post", "client_secret_basic"}:
            raise RuntimeError(f"OAuth client {client_id} has invalid token_endpoint_auth_method")

        issued_at = int(raw_client.get("issued_at") or now)
        registered_at = int(raw_client.get("registered_at") or issued_at)
        last_used_at = int(raw_client.get("last_used_at") or registered_at)
        normalized = dict(raw_client)
        normalized["issued_at"] = issued_at
        normalized["registered_at"] = registered_at
        normalized["last_used_at"] = last_used_at
        normalized_clients.append(normalized)

    state["clients"] = normalized_clients
    return state


def _write_state(state: dict[str, Any]) -> None:
    _secure_auth_dir()
    payload = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    temporary = STATE_FILE.with_suffix(".tmp")
    temporary.write_text(payload, encoding="utf-8")
    os.replace(temporary, STATE_FILE)


def _create_initial_state() -> dict[str, Any]:
    # New installations start with their own credentials. Existing state is
    # always loaded first; never infer authorization from historical logs.
    state = {
        "version": STATE_VERSION,
        "authorize_password": secrets.token_urlsafe(32),
        "token_secret_hex": secrets.token_hex(32),
        "server_url": None,
        "clients": [],
    }
    _write_state(state)
    print(f"OAuth authorize password: {state['authorize_password']}", file=sys.stderr)
    return state


def _load_or_create_state() -> dict[str, Any]:
    with _state_lock:
        if STATE_FILE.exists():
            try:
                loaded = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"cannot read OAuth state file: {STATE_FILE}") from exc
            before = json.dumps(loaded, ensure_ascii=False, sort_keys=True)
            validated = _validate_state(loaded)
            after = json.dumps(validated, ensure_ascii=False, sort_keys=True)
            if after != before:
                _write_state(validated)
            return validated
        return _validate_state(_create_initial_state())


def _client_to_record(client: Any, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    metadata = metadata or {}
    record = asdict(client)
    registered = int(metadata.get("registered_at") or client.issued_at)
    record.update(redirect_uris=list(client.redirect_uris), registered_at=registered,
                  last_used_at=int(metadata.get("last_used_at") or registered))
    return record


def _install_registry_persistence(state: dict[str, Any]) -> None:
    import coding_tools_mcp.oauth as oauth

    registry_type = oauth.OAuthClientRegistry
    original_init = registry_type.__init__
    original_register = registry_type.register
    original_get = registry_type.get

    # Guard against accidental double-patching if this module is invoked from a
    # test harness more than once in the same interpreter.
    if getattr(registry_type, "_persistent_launcher_installed", False):
        return

    def persistent_init(self: Any) -> None:
        original_init(self)
        records = state.get("clients", [])
        self._persistent_client_meta = {}
        with self._lock:
            for record in records:
                try:
                    client = oauth.OAuthClient(
                        client_id=str(record["client_id"]),
                        redirect_uris=tuple(str(item) for item in record["redirect_uris"]),
                        token_endpoint_auth_method=str(record["token_endpoint_auth_method"]),
                        client_name=record.get("client_name"),
                        secret_digest=record.get("secret_digest"),
                        issued_at=int(record.get("issued_at") or time.time()),
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise RuntimeError("invalid OAuth client record in persistent state") from exc
                self._clients[client.client_id] = client
                self._persistent_client_meta[client.client_id] = {
                    "registered_at": int(record.get("registered_at") or client.issued_at),
                    "last_used_at": int(record.get("last_used_at") or record.get("registered_at") or client.issued_at),
                }

    def persist_registry(registry: Any) -> None:
        # Serialize snapshots and writes in the same order; an older snapshot
        # must not overwrite a more recent registration.
        with _state_lock, registry._lock:
            state["clients"] = [
                _client_to_record(client, registry._persistent_client_meta.get(client.client_id))
                for client in registry._clients.values()
            ]
            _write_state(state)

    def persistent_register(self: Any, metadata: dict[str, Any]) -> dict[str, Any]:
        response = original_register(self, metadata)
        client_id = str(response.get("client_id") or "")
        now = int(time.time())
        with self._lock:
            self._persistent_client_meta[client_id] = {
                "registered_at": now,
                "last_used_at": now,
            }
        try:
            persist_registry(self)
        except Exception as exc:
            # Do not hand a client a registration that would disappear after
            # restart. Roll this registration back and surface a normal DCR
            # validation error to the upstream handler.
            if client_id:
                with self._lock:
                    self._clients.pop(client_id, None)
                    self._persistent_client_meta.pop(client_id, None)
            raise ValueError("failed to persist dynamic OAuth client registration") from exc
        return response

    def persistent_get(self: Any, client_id: str) -> Any:
        client = original_get(self, client_id)
        if client is None:
            return None

        now = int(time.time())
        should_persist = False
        with self._lock:
            metadata = self._persistent_client_meta.setdefault(
                client_id,
                {"registered_at": int(client.issued_at), "last_used_at": int(client.issued_at)},
            )
            previous = int(metadata.get("last_used_at") or 0)
            if now - previous >= CLIENT_TOUCH_PERSIST_INTERVAL_SECONDS:
                metadata["last_used_at"] = now
                should_persist = True
        if should_persist:
            try:
                persist_registry(self)
            except Exception as exc:
                print(f"WARNING: failed to persist OAuth client last_used_at: {exc}", file=sys.stderr)
        return client

    registry_type.__init__ = persistent_init
    registry_type.register = persistent_register
    registry_type.get = persistent_get
    registry_type._persistent_launcher_installed = True


def _format_timestamp(value: Any) -> str:
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return "unknown"
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(timestamp))


def _prune_inactive_clients(state: dict[str, Any], days: int) -> list[dict[str, Any]]:
    if days <= 0:
        return []
    cutoff = int(time.time()) - days * 24 * 60 * 60
    clients = state.get("clients", [])
    removed = [client for client in clients if int(client.get("last_used_at") or 0) < cutoff]
    if not removed:
        return []
    removed_ids = {str(client.get("client_id") or "") for client in removed}
    state["clients"] = [client for client in clients if str(client.get("client_id") or "") not in removed_ids]
    _write_state(state)
    return removed


def _retention_days_from_environment() -> int:
    raw = os.environ.get("CODING_TOOLS_MCP_OAUTH_CLIENT_RETENTION_DAYS")
    if raw is None or not raw.strip():
        return DEFAULT_CLIENT_RETENTION_DAYS
    try:
        days = int(raw)
    except ValueError as exc:
        raise RuntimeError("CODING_TOOLS_MCP_OAUTH_CLIENT_RETENTION_DAYS must be an integer") from exc
    if days < 0:
        raise RuntimeError("CODING_TOOLS_MCP_OAUTH_CLIENT_RETENTION_DAYS must be >= 0")
    return days


def list_clients() -> int:
    state = _load_or_create_state()
    clients = state.get("clients", [])
    print(f"registered_clients={len(clients)}")
    for client in sorted(clients, key=lambda item: int(item.get("last_used_at") or 0), reverse=True):
        print(f"client_id={client['client_id']}")
        print(f"  name={client.get('client_name') or '-'}")
        print(f"  registered_at={_format_timestamp(client.get('registered_at'))}")
        print(f"  last_used_at={_format_timestamp(client.get('last_used_at'))}")
        print(f"  auth_method={client.get('token_endpoint_auth_method') or '-'}")
        print(f"  redirect_uris={','.join(client.get('redirect_uris') or [])}")
    return 0


def revoke_client(client_id: str) -> int:
    state = _load_or_create_state()
    clients = state.get("clients", [])
    remaining = [client for client in clients if str(client.get("client_id") or "") != client_id]
    if len(remaining) == len(clients):
        print(f"client not found: {client_id}", file=sys.stderr)
        return 1
    state["clients"] = remaining
    _write_state(state)
    print(f"revoked_client={client_id}")
    return 0


def prune_clients(days_text: str) -> int:
    try:
        days = int(days_text)
    except ValueError:
        print("days must be an integer", file=sys.stderr)
        return 2
    if days <= 0:
        print("days must be greater than zero", file=sys.stderr)
        return 2
    state = _load_or_create_state()
    removed = _prune_inactive_clients(state, days)
    print(f"pruned_clients={len(removed)}")
    for client in removed:
        print(f"  {client.get('client_id')} last_used_at={_format_timestamp(client.get('last_used_at'))}")
    return 0


def _configure_oauth_environment(state: dict[str, Any]) -> None:
    # Explicit service environment still wins if the operator deliberately sets
    # one of these later. Otherwise the persistent state supplies stable values.
    os.environ.setdefault("CODING_TOOLS_MCP_OAUTH_PASSWORD", state["authorize_password"])
    os.environ.setdefault("CODING_TOOLS_MCP_OAUTH_TOKEN_SECRET", state["token_secret_hex"])
    server_url = state.get("server_url")
    if isinstance(server_url, str) and server_url:
        os.environ.setdefault("CODING_TOOLS_MCP_SERVER_URL", server_url)


def _configure_default_auth_mode() -> None:
    """Enable OAuth by default for this persistent OAuth launcher."""
    os.environ.setdefault("CODING_TOOLS_MCP_AUTH_MODE", "oauth")


def prepare_only() -> int:
    state = _load_or_create_state()
    _configure_oauth_environment(state)
    _configure_default_auth_mode()
    print(f"state_file={STATE_FILE}")
    print(f"registered_clients={len(state.get('clients', []))}")
    print(f"server_url={state.get('server_url') or 'dynamic'}")
    print("authorize_password=persisted")
    print("token_signing_secret=persisted")
    return 0


def handle_cli(args: list[str]) -> int | None:
    if args == ["--persistent-oauth-prepare"]:
        return prepare_only()
    if args == ["--oauth-list-clients"]:
        return list_clients()
    if len(args) == 2 and args[0] == "--oauth-revoke-client":
        return revoke_client(args[1])
    if len(args) == 2 and args[0] == "--oauth-prune-clients":
        return prune_clients(args[1])
    return None


def install() -> None:
    state = _load_or_create_state()
    retention_days = _retention_days_from_environment()
    removed = _prune_inactive_clients(state, retention_days)
    if removed:
        print(
            f"Pruned {len(removed)} OAuth client(s) inactive for more than {retention_days} days.",
            file=sys.stderr,
        )
    _configure_oauth_environment(state)
    _configure_default_auth_mode()
    _install_registry_persistence(state)
    _secure_auth_dir()
    from oauth_refresh import install as install_oauth_refresh
    install_oauth_refresh(AUTH_DIR / "oauth-refresh.sqlite3")
