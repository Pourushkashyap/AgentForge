"""Make every `npm install` in the backend also install devDependencies (vite etc.).

Run from the backend2 folder:  python patch_npm_dev.py
Safe to run twice.
"""
import re
from pathlib import Path

OLD = re.compile(r'"install",\s*"--no-audit",\s*"--no-fund"')
NEW = '"install", "--include=dev", "--no-audit", "--no-fund"'

changed = 0
for folder in ("generation", "api", "workflow", "core", "planning"):
    for path in sorted(Path(folder).glob("**/*.py")) if Path(folder).is_dir() else []:
        raw = path.read_bytes().decode("utf-8")
        text = OLD.sub(NEW, raw)
        if text != raw:
            path.write_bytes(text.encode("utf-8"))
            count = len(OLD.findall(raw))
            changed += count
            print(f"patched {path} ({count} place{'s' if count != 1 else ''})")

if not changed:
    print("Nothing to patch: already done, or the npm install call looks different.")
else:
    print("Done. Commit and push, then redeploy.")