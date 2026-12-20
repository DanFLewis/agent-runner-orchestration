"""pack-slice.py without the sample-card scan, plus a source check.

Every slice must name where it comes from, or nothing is prepared:
  --row W21-8                    a row in wave19-plan.md .. wave24-plan.md, not held or done in wave-status.txt
  --outside-waves "the owner's words"  only for work the owner asked for that is in no wave; quote the owner
Other arguments go to pack-slice.py unchanged.
"""
import importlib.util, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))


def refuse(why):
    print(f"REFUSED_SOURCE: {why}")
    raise SystemExit(4)


def take(args, name):
    """Remove `name value` or `name=value` from args; return the value."""
    for i, a in enumerate(args):
        if a == name:
            if i + 1 >= len(args) or args[i + 1].startswith("--"):
                refuse(f"{name} needs a value")
            value = args[i + 1]
            del args[i:i + 2]
            return value.strip()
        if a.startswith(name + "="):
            del args[i]
            return a.split("=", 1)[1].strip()
    return ""


def row_title(row):
    m = re.fullmatch(r"W(\d+)-(\d+)", row)
    plan = os.path.join(HERE, f"wave{m[1]}-plan.md") if m else ""
    if not m or not os.path.isfile(plan):
        refuse(f"'{row}' is not a wave row; write it like W21-8")
    with open(plan, encoding="utf-8", errors="replace") as f:
        for line in f:
            hit = re.match(rf"\|\s*\*\*{m[2]}\.\s*`?([^`*|]+)", line)
            if hit:
                return hit[1].strip()
    refuse(f"wave{m[1]}-plan.md has no row {m[2]}")


def check_status(row):
    with open(os.path.join(HERE, "wave-status.txt"), encoding="utf-8") as f:
        for line in f:
            parts = line.split(None, 2)
            if len(parts) >= 2 and parts[0] == row and parts[1] in ("held", "done"):
                refuse(f"{line.strip()} (wave-status.txt)")


def main():
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(__doc__)
        return 0
    row, outside = take(args, "--row"), take(args, "--outside-waves")
    if bool(row) == bool(outside):
        refuse("give exactly one of --row W<wave>-<row> or --outside-waves \"<the owner's words>\"")
    if row:
        title = row_title(row)
        check_status(row)
        source = f"Source: wave row {row} ({title}). Name {row} in the PR title."
    else:
        source = f"Source: not in a wave; the owner asked: {outside}"
    spec_text = take(args, "--spec")
    spec = importlib.util.spec_from_file_location("pack_slice", os.path.join(HERE, "pack-slice.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.DEFAULT_CARDSFOLDER = ""
    sys.argv = [sys.argv[0], *args, "--spec", f"{source}\n{spec_text}"]
    print(source)
    return m.main()


raise SystemExit(main())
