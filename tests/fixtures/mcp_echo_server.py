"""A tiny stdio MCP server for tests: tools `echo`, `fail` and `slow`, two pages of tools/list, and one request
of its own to the client (which the client must refuse)."""
import json
import sys
import time

PAGE1 = [{"name": "echo", "description": "Echo the text back", "inputSchema": {
    "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}]
PAGE2 = [{"name": "fail", "description": "Always fails"}, {"name": "slow", "description": "Sleeps"},
         {"name": "data", "description": "Structured only"}]


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


print("this server logs to stdout before speaking JSON-RPC", flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    rid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if rid is None:
        continue  # a notification, or a reply to our own request
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {
            "protocolVersion": params.get("protocolVersion"), "capabilities": {"tools": {}},
            "serverInfo": {"name": "echo", "version": "0.1"}}})
        send({"jsonrpc": "2.0", "id": "srv-1", "method": "roots/list"})
    elif method == "tools/list":
        if params.get("cursor") == "p2":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": PAGE2}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": PAGE1, "nextCursor": "p2"}})
    elif method == "tools/call":
        name, args = params["name"], params.get("arguments") or {}
        if name == "echo":
            result = {"content": [{"type": "text", "text": "echo: " + args.get("text", "")}]}
        elif name == "fail":
            result = {"content": [{"type": "text", "text": "boom"}], "isError": True}
        elif name == "data":
            result = {"content": [], "structuredContent": {"n": 1}}
        else:
            time.sleep(3)
            result = {"content": [{"type": "text", "text": "late"}]}
        send({"jsonrpc": "2.0", "id": rid, "result": result})
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown method {method}"}})
