"""Sandbox stand-in for `builder.py plan` (bdh-app-catalog#437 end-to-end).

The real builder.plan() runs on the real catalog; only its inputs come from
sandbox/fixture.json on the planned main commit (or the FIXTURE env, from
the dispatch input) instead of GHCR (the runtime
bases) and the app repos (their releases). "bases": null plans nothing.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import bdhcatalog as bc  # noqa: E402
import builder  # noqa: E402


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--apps", default="")
    p.add_argument("--rebuild-all", action="store_true")
    p.add_argument("--catalog", required=True)
    p.add_argument("--main-sha", required=True)
    args = p.parse_args(argv)
    # A dispatch's fixture input overrides the file (no commit on main needed).
    raw = os.environ.get("FIXTURE") or subprocess.run(
        ["git", "show", f"{args.main_sha}:sandbox/fixture.json"], check=True, capture_output=True, text=True).stdout
    fixture = json.loads(raw)
    bases = fixture.get("bases")
    include = []
    if bases:
        apps = [a.strip() for a in args.apps.split(",") if a.strip()]
        include = builder.plan(bc.load_catalog(args.catalog), bases, fixture.get("releases") or {},
                               apps, args.rebuild_all)
    print(json.dumps({"bases": bases or {}, "main_sha": args.main_sha, "include": include}))


if __name__ == "__main__":
    main()
