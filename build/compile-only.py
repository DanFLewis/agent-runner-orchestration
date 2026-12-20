"""Compile every object file in ./build but link no tests (called by compile-only.sh inside a build slot)."""
import os, subprocess, sys
jobs = os.environ.get("BUILD_JOBS", "2")
out = subprocess.run(["ninja", "-C", "build", "-t", "targets", "all"], capture_output=True, text=True, errors="replace")
if out.returncode:
    sys.exit(out.stdout + out.stderr)
objs = [n for n, r in (l.rsplit(": ", 1) for l in out.stdout.splitlines() if ": " in l)
        if n.endswith(".obj") and "COMPILER" in r]
if not objs:
    sys.exit("ninja: error: no object targets found")
print(f"compile-only: {len(objs)} objects", flush=True)
batch, size, batches = [], 0, []
for o in objs:  # Windows command lines stop at 32k characters
    if size + len(o) + 3 > 24000:
        batches.append(batch); batch, size = [], 0
    batch.append(o); size += len(o) + 3
batches.append(batch)
for b in batches:
    rc = subprocess.run(["ninja", "-C", "build", "-j", jobs, "-k", "20", *b]).returncode
    if rc:
        sys.exit(rc)
