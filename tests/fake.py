"""Offline stand-in for the Codex stdio protocol."""
import json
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
    elif method == "thread/start":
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
