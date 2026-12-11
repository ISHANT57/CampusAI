"""Check CampusBrain's MCP server against the official MCP Python SDK (M-25).

The server is hand-written because the SDK cannot be installed next to this
service's pinned FastAPI. This script is the interoperability check: it
drives a running server with the real SDK client.

Run it in its OWN virtualenv, never the service's:

    python -m venv /tmp/mcpenv && /tmp/mcpenv/bin/pip install mcp==2.3.0
    /tmp/mcpenv/bin/python scripts/mcp_sdk_check.py http://localhost:8000/mcp cbk_...

Exits 0 when every check passes. Read-only: it calls the read tools once
each and reads one resource.
"""

import asyncio
import json
import sys


async def main(url: str, key: str, mode: str) -> int:
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'ok  ' if ok else 'FAIL'} {name}{(': ' + detail) if detail else ''}")
        if not ok:
            failures.append(name)

    transport = streamable_http_client(url, http_client=create_mcp_http_client(headers={"X-API-Key": key}))
    async with Client(transport, mode=mode) as client:
        check("connected", True, f"protocol {client.protocol_version}, server {client.server_info.name if client.server_info else '?'}")

        tools = await client.list_tools()
        names = [t.name for t in tools.tools]
        check("tools/list", names[:1] == ["search"], ", ".join(names))

        result = await client.call_tool("search", {"query": "policy", "mode": "keyword", "top_k": 3})
        hits = (result.structured_content or {}).get("hits")
        check("tools/call search", not result.is_error and isinstance(hits, list), f"{len(hits or [])} hits")

        bad = await client.call_tool("search", {"query": ""})
        check("invalid arguments come back as a tool error", bad.is_error)

        if "list_documents" in names:
            listed = await client.call_tool("list_documents", {"limit": 5})
            docs = (listed.structured_content or {}).get("documents", [])
            check("tools/call list_documents", not listed.is_error, f"{len(docs)} documents")

            templates = await client.list_resource_templates()
            check("resources/templates/list", len(templates.resource_templates) == 1,
                  templates.resource_templates[0].uri_template if templates.resource_templates else "")

            resources = await client.list_resources()
            check("resources/list", True, f"{len(resources.resources)} resources")
            if resources.resources:
                read = await client.read_resource(str(resources.resources[0].uri))
                text = getattr(read.contents[0], "text", "")
                check("resources/read", text.startswith("[page"), f"{len(text)} chars")

    print(json.dumps({"failures": failures}))
    return 1 if failures else 0


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    sys.exit(asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "auto")))
