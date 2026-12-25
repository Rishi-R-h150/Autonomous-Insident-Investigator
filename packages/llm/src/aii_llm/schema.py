"""Turn Pydantic/MCP JSON schemas into the plain subset LLM providers accept.

Providers support only part of JSON Schema. This inlines ``$ref``s and drops
annotation keys they reject or ignore. Our own Pydantic validation still runs on
every response, so nothing is lost by sending the provider a looser schema.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_DROP_KEYS = frozenset({"title", "default", "additionalProperties", "$schema", "examples"})


def plain_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``schema`` with ``$defs`` inlined and unsupported keys removed."""
    defs: Mapping[str, Any] = schema.get("$defs", {}) or schema.get("definitions", {})

    def resolve(node: Any, seen: tuple[str, ...]) -> Any:
        if isinstance(node, Mapping):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith(("#/$defs/", "#/definitions/")):
                name = ref.rsplit("/", 1)[-1]
                if name in seen:
                    return {"type": "object"}  # recursive schema: stop expanding
                return resolve(defs[name], (*seen, name))
            out: dict[str, Any] = {}
            for key, value in node.items():
                if key in _DROP_KEYS or key in ("$defs", "definitions"):
                    continue
                if key == "properties" and isinstance(value, Mapping):
                    # Property names are field names, never schema keywords: keep them all.
                    out[key] = {name: resolve(prop, seen) for name, prop in value.items()}
                else:
                    out[key] = resolve(value, seen)
            return out
        if isinstance(node, list):
            return [resolve(item, seen) for item in node]
        return node

    result = resolve(schema, ())
    if not isinstance(result, dict):
        raise TypeError("schema must be a JSON object")
    return result
