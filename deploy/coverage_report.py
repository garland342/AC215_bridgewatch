"""Report missing functions and line numbers, enforcing line coverage per service."""
import json
import sys
from pathlib import Path

data = json.loads(Path(sys.argv[1]).read_text())
total = data["totals"]
covered, lines = total["covered_lines"], total["num_statements"]
print(f"{covered}/{lines} executable lines covered ({100 * covered / lines:.2f}%).")
for path, info in sorted(data["files"].items()):
    if info["missing_lines"]:
        print(f"\n{path}")
        for name, function in info["functions"].items():
            if function["missing_lines"]:
                missing = ", ".join(map(str, function["missing_lines"]))
                print(f"  {name or '<module>'}: {missing}")
if covered * 100 < 70 * lines:
    raise SystemExit("Line coverage must reach 70% for each service.")
