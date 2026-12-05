"""Sandbox stand-in for the build job (bdh-app-catalog#437 end-to-end).

Writes the built item a real matrix job would upload, without GHCR: a fake
image digest, the planned base, this run's build id and attestation URL. A
rebuild copies the entry being rebuilt; a new version copies the app's newest
entry with the new version's fields.
"""
import argparse
import copy
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import bdhcatalog as bc  # noqa: E402


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--item", required=True, help="the matrix item (JSON)")
    p.add_argument("--catalog", required=True, help="the catalog the plan was made against")
    p.add_argument("--run-id", required=True)
    p.add_argument("--attempt", required=True)
    p.add_argument("--repo", required=True, help="this repository (owner/name)")
    p.add_argument("--name", default="")
    p.add_argument("-o", "--out", required=True)
    args = p.parse_args(argv)
    item = json.loads(args.item)
    catalog = bc.load_catalog(args.catalog)
    app_id, version = item["app"], item["tag"].removeprefix("v")
    app = catalog["apps"][app_id]
    images = [v for v in app["versions"] if bc.is_image(v)]
    if item["reason"] == "rebuild":
        entry = copy.deepcopy(next(v for v in images if v["version"] == version))
    else:
        newest = max(images, key=lambda v: bc.version_key(v["version"]))
        entry = copy.deepcopy(newest)
        entry["wheel_url"] = entry["wheel_url"].replace(f"v{newest['version']}/", f"v{version}/").replace(
            f"-{newest['version']}-", f"-{version}-")
        entry.update(version=version, channel=bc.channel_for(version), changelog=f"sandbox {version}",
                     released_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    digest = hashlib.sha256(f"{args.run_id}.{args.attempt}/{app_id}/{version}".encode()).hexdigest()
    entry.update(
        image=f"{bc.image_repo(app_id)}@sha256:{digest}",
        base=item["base"],
        build=f"gh-{args.run_id}.{args.attempt}",
        built_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        # The schema only accepts the catalog's own attestation URLs.
        attestation={"url": f"https://github.com/{bc.CATALOG_REPO}/attestations/{args.run_id}{int(digest[:6], 16)}",
                     "signer_workflow": bc.BUILDER_WORKFLOW},
    )
    name = args.name.strip()
    built = {"app_id": app_id, "entry": entry, "name_given": bool(name), "icon_known": False,
             "app": {**{k: app[k] for k in ("name", "description", "repo")}, **({"name": name} if name else {})}}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{item['reason']}-{app_id}-{version}.json"
    path.write_text(json.dumps(built, indent=2) + "\n", encoding="utf-8")
    print(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
