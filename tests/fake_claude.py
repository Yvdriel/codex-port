"""Offline stand-in for claude -p with stream-json output."""
import json
import os
import sys


def send(**msg):
    print(json.dumps(msg), flush=True)


argv = sys.argv[1:]
option = lambda name: argv[argv.index(name) + 1]
prompt = sys.stdin.read()
assert "-p" in argv and "--restricted" in argv and "--strict-mcp-config" in argv
assert "--no-session-persistence" in argv and option("--tools") == "Read,Grep,Glob"
assert "CLAUDECODE" not in os.environ and "CLAUDE_CODE_SESSION_ID" not in os.environ
mode = os.getenv("FAKE_CLAUDE", "")
if mode == "exit":
    raise SystemExit(1)
send(type="system", subtype="init", session_id="S", model=option("--model"), mcp_servers=[],
     tools=["Read", "Grep", "Glob", "StructuredOutput", *(["Bash"] if mode == "leak" else [])])
if mode == "garbage":
    print("{not json", flush=True)
    raise SystemExit(0)
if mode in ("limit", "busy"):
    if mode == "limit":
        send(type="rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": 1798603200})
    send(type="result", subtype="success", is_error=True, api_error_status=429,
         result="You've hit your weekly limit" if mode == "limit" else "Too many requests")
    raise SystemExit(1)
send(type="rate_limit_event", rate_limit_info={"status": "allowed", "overageStatus": "rejected"})
usage = {"input_tokens": 2, "cache_read_input_tokens": 10, "output_tokens": 3}
for _ in range(2):  # One message per content block, each with the same usage.
    send(type="assistant", message={"id": "M", "usage": usage})
fields = json.loads(option("--json-schema"))["properties"]
answer = {"outcome": "proposed", "summary": prompt, "handoff": [], "evidence": "",
          "edits": [{"path": "counter.txt", "old": "0", "new": "1"}]}
if "steps" in fields:
    answer = dict(summary="Counter", blocker="", steps=[
        dict(goal="One", test="one", fields=["value"], checks=[])])
elif "verdict" in fields:
    answer = dict(summary="Measured", verdict="accept", coverage=[
        dict(field="value", step=1, check="experiment", measurement="PORT_MEASUREMENT",
             evidence="The counter assertion measured one in the saved fixture")])
send(type="result", subtype="success", is_error=False, structured_output=None if mode == "empty" else answer,
     modelUsage={"m": {"inputTokens": 2, "outputTokens": 30, "cacheReadInputTokens": 10}})
