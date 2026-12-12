"""Operator-owned local profile; no personal defaults or filesystem discovery."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path


CONFIG_ENV = "CODING_TOOLS_MCP_CONFIG"
DEFAULT_CONFIG = Path(__file__).with_name("executor.local.json")
ACCESS_MODES = ("read_write", "read_only", "discovery")


@dataclass(frozen=True)
class ExecutorConfig:
    primary_workspace: Path | None = None
    primary_name: str = "Primary"
    workspaces: dict[str, dict[str, Path]] = field(default_factory=lambda: {mode: {} for mode in ACCESS_MODES})
    aria2_path: Path | None = None
    workbench_compat: bool = False
    plugin_config: Path | None = None
    instructions: tuple[str, ...] = ()


def absolute_path(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty absolute path")
    path = Path(os.path.expandvars(value)).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{label} must be an absolute path")
    # No resolve(), exists() or is_dir(): unavailable secondary drives are valid.
    return path


def load_config(path: Path | None = None) -> ExecutorConfig:
    override = os.environ.get(CONFIG_ENV)
    explicit = path is not None or bool(override)
    path = Path(path) if path is not None else Path(override).expanduser() if override else DEFAULT_CONFIG
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        if explicit:
            raise RuntimeError(f"Configured executor profile not found: {path}") from None
        return ExecutorConfig()
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"Cannot read executor profile: {path}") from exc
    return parse_config(raw, path)


def parse_config(raw, path: Path = DEFAULT_CONFIG) -> ExecutorConfig:
    """Validate an in-memory profile using the same rules as startup."""
    if not isinstance(raw, dict):
        raise ValueError("Executor profile must be a JSON object")
    primary = raw.get("primary_workspace")
    primary_name = raw.get("primary_name", "Primary")
    if not isinstance(primary_name, str) or not primary_name.strip():
        raise ValueError("Invalid primary workspace name")
    rows = raw.get("workspaces", [])
    if not isinstance(rows, list):
        raise ValueError("workspaces must be a list")
    roots = {mode: {} for mode in ACCESS_MODES}
    seen = {"primary", "mixed", primary_name.casefold()}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid workspace entry")
        name, access = row.get("name"), row.get("access")
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name)
                or name.casefold() in seen or access not in roots):
            raise ValueError(f"Invalid or duplicate workspace route: {name!r}")
        roots[access][name] = absolute_path(row.get("path"), name)
        seen.add(name.casefold())
    instructions = raw.get("instructions", [])
    workbench = raw.get("workbench_compat", False)
    if not isinstance(instructions, list) or not all(isinstance(line, str) for line in instructions):
        raise ValueError("instructions must be an array of strings")
    if type(workbench) is not bool:
        raise ValueError("workbench_compat must be boolean")
    plugin_config = raw.get("plugin_config")
    if plugin_config is not None and (not isinstance(plugin_config, str) or not plugin_config.strip()):
        raise ValueError("plugin_config must be a path or null")
    aria2 = raw.get("aria2_path")
    return ExecutorConfig(
        primary_workspace=absolute_path(primary, "primary_workspace") if primary is not None else None,
        primary_name=primary_name, workspaces=roots,
        aria2_path=absolute_path(aria2, "aria2_path") if aria2 is not None else None,
        workbench_compat=workbench, instructions=tuple(instructions),
        plugin_config=path.parent / Path(os.path.expandvars(plugin_config)).expanduser() if plugin_config else None,
    )
