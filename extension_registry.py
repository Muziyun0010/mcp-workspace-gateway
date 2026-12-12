"""Register static built-in tools before upstream Runtime construction."""
from __future__ import annotations


_providers = {}


def register(provider_id, tools, schemas, *, close=None):
    import coding_tools_mcp.server as server

    if provider_id in _providers:
        return
    if set(tools) != set(schemas):
        raise ValueError(f"Inconsistent tool/schema set in {provider_id}")
    collisions = set(tools).intersection(server.TOOL_REGISTRY)
    if collisions:
        raise ValueError(f"Extension tool names already registered: {sorted(collisions)}")

    if not _providers:
        merged = dict(server.input_schemas())
        original_close = server.Runtime.close

        def close_runtime(runtime):
            try:
                for callback in _providers.values():
                    if callback is not None:
                        callback(runtime)
            finally:
                original_close(runtime)

        server.input_schemas = lambda: merged
        server.Runtime.close = close_runtime

    server.input_schemas().update(schemas)
    for name, (spec, handler) in tools.items():
        server.TOOL_REGISTRY[name] = spec
        setattr(server.Runtime, name, handler)
    _providers[provider_id] = close
