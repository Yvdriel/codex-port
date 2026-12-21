"""Offline stand-in for the Codex stdio protocol."""
import json
import os
import sys


def send(**msg):
    print(json.dumps(msg), flush=True)


for line in sys.stdin:
    call = json.loads(line)
    method = call["method"]
    if method == "initialized":
        continue
    params = call["params"]
    if method == "initialize":
        result = {}
    elif method == "model/list":
        result = {"data": [{"model": "fake", "isDefault": True,
                            "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]}
    elif method == "config/read":
        result = {"config": {"mcp_servers": {"fixture": {"enabled": True}}}}
    elif method == "mcpServerStatus/list":
        assert params["threadId"] == "T"
        if os.getenv("FAKE_MCP_LEAK"):
            result = ({"data": [{"tools": {"echo": {}}}]} if params.get("cursor")
                      else {"data": [], "nextCursor": "again"})
        else:
            result = {"data": []}
    elif method == "thread/start":
        assert params["config"] == {"model_auto_compact_token_limit": 48000, "features.apps": False,
                                    "mcp_servers": {"fixture": {"enabled": False}}}
        assert params["sandbox"] == "read-only" and params["approvalPolicy"] == "never"
        result = {"thread": {"id": "T"}}
    elif method == "turn/start":
        assert params["threadId"] == "T" and params["outputSchema"]["type"] == "object"
        send(id=call["id"], result={"turn": {"id": "A"}})
        send(method="thread/tokenUsage/updated", params={"tokenUsage": {"total": {"totalTokens": 42}}})
        answer = {"outcome": "proposed", "summary": "Change the counter",
                  "edits": [{"path": "counter.txt", "old": "0", "new": "1"}]}
        fields = params["outputSchema"]["properties"]
        if "steps" in fields:
            answer = dict(summary="Counter", blocker="", steps=[
                dict(goal="One", test="one", fields=["value"], checks=[])])
        elif "verdict" in fields:
            answer = dict(summary="Measured", verdict="accept", coverage=[
                dict(field="value", step=1, check="experiment", measurement="PORT_MEASUREMENT",
                     evidence="The counter assertion measured one in the saved fixture")])
        send(method="item/completed", params={"item": {"type": "agentMessage", "text": json.dumps(answer)}})
        send(method="turn/completed", params={"turn": {"id": "A", "status": "completed"}})
        continue
    else:
        raise AssertionError(method)
    send(id=call["id"], result=result)
