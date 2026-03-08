"""Remove orphaned dead code from ui_server/main.py."""
import sys

with open("ui_server/main.py", "r") as f:
    lines = f.readlines()

# Find the line with "return _SE.ai_enrich_signals" (end of FIRST good wrapper)
first_ai_return = None
second_ai_def = None
ai_orig_def = None
ai_orig_end = None

seen_ai_defs = 0
for i, line in enumerate(lines):
    if "def _ai_enrich_signals_ORIGINAL" in line:
        ai_orig_def = i
    elif "def _ai_enrich_signals" in line:
        seen_ai_defs += 1
        if seen_ai_defs == 2:
            second_ai_def = i

if ai_orig_def is None and second_ai_def is not None:
    # ORIGINAL is after second def in file order
    for i in range(second_ai_def + 1, len(lines)):
        if "def _ai_enrich_signals_ORIGINAL" in lines[i]:
            ai_orig_def = i
            break

# first_ai_return: the "return _SE.ai_enrich_signals" line that comes BEFORE second_ai_def
for i in range(second_ai_def - 1, 0, -1):
    if "return _SE.ai_enrich_signals" in lines[i]:
        first_ai_return = i
        break

# Find where _ORIGINAL block ends (next top-level def / @app / class)
if ai_orig_def:
    for i in range(ai_orig_def + 1, len(lines)):
        s = lines[i]
        if s.startswith("def ") or s.startswith("@app") or s.startswith("class "):
            ai_orig_end = i
            break

print(f"first_ai_return:  line {first_ai_return+1 if first_ai_return is not None else None}")
print(f"second_ai_def:    line {second_ai_def+1 if second_ai_def else None}")
print(f"ai_orig_def:      line {ai_orig_def+1 if ai_orig_def else None}")
print(f"ai_orig_end:      line {ai_orig_end+1 if ai_orig_end else None}")

if any(x is None for x in [first_ai_return, second_ai_def, ai_orig_def, ai_orig_end]):
    print("Could not locate all boundaries — aborting.")
    sys.exit(1)

# Keep lines 0..first_ai_return (inclusive), then skip to ai_orig_end
cleaned = (
    lines[: first_ai_return + 1]  # up to and including first good wrapper's return
    + ["\n", "\n"]
    + lines[ai_orig_end:]           # resume from @app.get("/api/signals/scan")
)

with open("ui_server/main.py", "w") as f:
    f.writelines(cleaned)

print(f"Done. File now has {len(cleaned)} lines (removed {len(lines)-len(cleaned)} lines of dead code).")
