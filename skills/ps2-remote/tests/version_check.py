"""Checks that the repository's version numbers agree: plugin.json, the firmware's kVersion and the
newest CHANGELOG entry. Usage: python -I skills/ps2-remote/tests/version_check.py; exit 1 on a mismatch."""
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
found = {
    ".claude-plugin/plugin.json": json.loads((REPO / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"],
}
m = re.search(r'kVersion\s*=\s*"([^"]+)"', (REPO / "fw" / "src" / "main.cpp").read_text(encoding="utf-8"))
found["fw/src/main.cpp kVersion"] = m.group(1) if m else None
m = re.search(r"^## (\S+)", (REPO / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
found["CHANGELOG.md newest entry"] = m.group(1) if m else None
for where, v in found.items():
    print(f"{v}  {where}")
if len(set(found.values())) != 1 or None in found.values():
    print("version numbers differ")
    sys.exit(1)
print("versions agree")
