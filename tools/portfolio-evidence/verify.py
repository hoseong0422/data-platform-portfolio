"""Check the public evidence bundle without importing apps or accessing a cluster."""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
counts: Counter[str] = Counter()
errors: list[str] = []

tracked = subprocess.check_output(
    ["git", "ls-files", "-c", "-o", "--exclude-standard", "-z"], cwd=ROOT
).decode().split("\0")
files = sorted({ROOT / p for p in tracked if p and (ROOT / p).is_file()})

for path in files:
    rel = path.relative_to(ROOT)
    try:
        if path.suffix == ".py":
            ast.parse(path.read_text(), filename=str(rel))
            counts["python"] += 1
        elif path.name == "pom.xml":
            ET.parse(path)
            counts["pom"] += 1
        elif path.suffix == ".sh":
            p = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
            if p.returncode:
                errors.append(f"{rel}: {p.stderr.strip()}")
            counts["shell"] += 1
        elif path.suffix == ".md":
            text = re.sub(r"```.*?```", "", path.read_text(), flags=re.S)
            for target in re.findall(r"\]\(([^\s)]+)(?:\s+[^)]*)?\)", text):
                if re.match(r"(?:[a-z]+:|#|/)", target, flags=re.I):
                    continue
                target = unquote(target.split("#", 1)[0])
                if target and not (path.parent / target).exists():
                    errors.append(f"{rel}: missing link {target}")
            counts["markdown"] += 1
    except (SyntaxError, UnicodeError, ET.ParseError) as exc:
        errors.append(f"{rel}: {exc}")

for kind, count in sorted(counts.items()):
    print(f"{kind}: {count}")
for error in errors:
    print(error)
raise SystemExit(bool(errors))
