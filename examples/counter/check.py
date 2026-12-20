from pathlib import Path

if int(Path("counter.txt").read_text()) != 1:
    raise SystemExit("Expected one step")
print("PASS counter step")
