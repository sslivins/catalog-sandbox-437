#!/usr/bin/env python3
"""End-to-end driver for bdh-app-catalog#437 on sslivins/catalog-sandbox-437.

Runs the approved plan's scenarios against the real build.yml/publish.py/
validate.py (sandbox overlay: fixture planner, fake build job) under the
real ruleset, and prints PASS/FAIL per scenario with run URLs.

    python sandbox/e2e.py [--only S2,S4] [--archive]

Needs gh (admin on the sandbox) and git. The repo is left in place unless
--archive; SANDBOX_CRON is always left off.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

REPO = "sslivins/catalog-sandbox-437"
URL = f"https://github.com/{REPO}"
BASE_REPO = "ghcr.io/blackdiamondhub/bdh-app-runtime"
STABLE = f"{BASE_REPO}@sha256:{'5' * 64}"
RADIANT = "blackdiamondhub/bdh-app-radiant"
CC = Path(os.environ.get("CC_SCRIPTS", r"C:\Users\stesli\code\wt-cc-437\skills\watch-pr-to-prod\scripts"))


def beta(c):
    return f"{BASE_REPO}@sha256:{c * 64}"


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def sh(*args, cwd=None, check=True, input=None):
    r = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, input=input,
                       encoding="utf-8", errors="replace")
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(args)}: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def gh(*args, check=True, input=None):
    return sh("gh", *args, check=check, input=input)


def ghj(*args):
    return json.loads(gh(*args) or "null")


def wait(pred, timeout, what, poll=10):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(poll)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


class Check:
    def __init__(self, name):
        self.name, self.ok, self.notes, self.runs = name, True, [], []

    def expect(self, cond, msg):
        self.notes.append(("ok  " if cond else "FAIL") + " " + msg)
        log(("  ok  " if cond else "  FAIL") + " " + msg)
        self.ok = self.ok and bool(cond)
        return cond


# --- GitHub state -------------------------------------------------------------

def set_var(name, value):
    if value is None:
        gh("variable", "delete", name, "-R", REPO, check=False)
    else:
        gh("variable", "set", name, "-R", REPO, "-b", str(value))


def set_token(name="catalog_sandbox_pat"):
    sec = Path.home() / ".copilot" / "skills" / "secrets"
    sys.path.insert(0, str(sec))
    import sec as secrets  # noqa: E402
    gh("secret", "set", "CATALOG_PR_TOKEN", "-R", REPO, input=secrets.get(name))


def dispatch_build(request_id, apps="", fixture=None, budget=None):
    args = ["workflow", "run", "build.yml", "-R", REPO, "-f", f"apps={apps}", "-f", f"request_id={request_id}"]
    if fixture is not None:
        args += ["-f", f"fixture={json.dumps(fixture)}"]
    if budget is not None:
        args += ["-f", f"publish_budget={budget}"]
    gh(*args)
    return wait(lambda: next((r["databaseId"] for r in ghj(
        "run", "list", "-R", REPO, "-w", "build.yml", "-L", "30", "--json", "databaseId,displayTitle")
        if r["displayTitle"].endswith(f" {request_id}")), None), 90, f"run {request_id}", poll=5)


def dispatch_promote(app, version):
    before = {r["databaseId"] for r in ghj("run", "list", "-R", REPO, "-w", "promote.yml", "-L", "20",
                                           "--json", "databaseId")}
    gh("workflow", "run", "promote.yml", "-R", REPO, "-f", f"app={app}", "-f", f"version={version}")
    return wait(lambda: next((r["databaseId"] for r in ghj(
        "run", "list", "-R", REPO, "-w", "promote.yml", "-L", "20", "--json", "databaseId")
        if r["databaseId"] not in before), None), 90, f"promote {app} {version}", poll=5)


def run_info(run_id):
    return ghj("run", "view", str(run_id), "-R", REPO, "--json", "status,conclusion,jobs,event")


def wait_run(run_id, timeout=2700):
    info = wait(lambda: (lambda i: i if i["status"] == "completed" else None)(run_info(run_id)),
                timeout, f"run {run_id}", poll=15)
    return info["conclusion"]


def run_log(run_id, jobs=("plan", "catalog")):
    """The plan and catalog jobs' logs (a whole run's log is refused once it has many jobs)."""
    out = []
    for j in run_info(run_id)["jobs"]:
        if j["name"] in jobs or not jobs:
            out.append(gh("run", "view", "-R", REPO, "--job", str(j["databaseId"]), "--log", check=False))
    return "\n".join(out)


def job_done(run_id, name):
    def done():
        for j in run_info(run_id)["jobs"]:
            if j["name"] == name and j["status"] == "completed":
                return j["conclusion"] or "done"
        return None
    return wait(done, 900, f"job {name} of {run_id}", poll=10)


def plan_of(run_id):
    job_done(run_id, "plan")
    d = tempfile.mkdtemp()
    wait(lambda: gh("run", "download", str(run_id), "-R", REPO, "-n", "plan", "-D", d, check=False) is not None
         and Path(d, "plan.json").exists(), 300, f"plan artifact of {run_id}", poll=10)
    return json.loads(Path(d, "plan.json").read_text(encoding="utf-8"))


def builder_refs():
    refs = ghj("api", f"repos/{REPO}/git/matching-refs/heads/builder/") or []
    return {r["ref"].removeprefix("refs/heads/"): r["object"]["sha"] for r in refs}


def open_prs():
    return ghj("pr", "list", "-R", REPO, "--state", "open", "-L", "100",
               "--json", "number,headRefName,title,autoMergeRequest")


def pr_state(number):
    return ghj("pr", "view", str(number), "-R", REPO, "--json", "state")["state"]


def of_run(names, run_id):
    return sorted(n for n in names if re.search(rf"-r{run_id}-a\d+$", n))


def run_url(run_id):
    return f"{URL}/actions/runs/{run_id}"


# --- local clone (main pushes as admin, seeded branches) ----------------------

class Clone:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="sbx437-"))
        sh("git", "clone", "-q", f"{URL}.git", str(self.dir))
        self.git("config", "user.name", "bdh-e2e")
        self.git("config", "user.email", "sslivins@users.noreply.github.com")
        self.git("config", "core.autocrlf", "false")

    def git(self, *args, check=True):
        return sh("git", *args, cwd=self.dir, check=check)

    def main(self):
        self.git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")
        return self.git("rev-parse", "origin/main").strip()

    def catalog(self, ref="origin/main"):
        self.main()
        return json.loads(self.git("show", f"{ref}:catalog.json"))

    def commit(self, files, message, parent="origin/main"):
        self.main()
        self.git("checkout", "-q", "--detach", parent)
        for path, content in files.items():
            p = self.dir / path
            if callable(content):
                content = content(p.read_bytes().decode())
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content.encode())
            self.git("add", path)
        sh("git", "commit", "-q", "-F", "-", cwd=self.dir, input=message)
        return self.git("rev-parse", "HEAD").strip()

    def push(self, sha, branch):
        self.git("push", "-q", "origin", f"{sha}:refs/heads/{branch}")

    def push_main(self, files, message):
        self.push(self.commit(files, message), "main")
        log(f"main <- {message.splitlines()[0]}")


# --- catalog checks -----------------------------------------------------------

def versions(cat):
    return {(a, v["version"]): v for a, app in cat["apps"].items() for v in app["versions"]}


def audit(c, before, after, allowed):
    """No entry dropped; every changed or added entry is one a scenario made."""
    b, a = versions(before), versions(after)
    dropped = sorted(set(b) - set(a))
    c.expect(not dropped, f"no entry dropped ({len(b)} before, {len(a)} after){'' if not dropped else ': ' + str(dropped[:5])}")
    changed = sorted(k for k in set(b) & set(a) if b[k] != a[k])
    added = sorted(set(a) - set(b))
    stray = [k for k in changed + added if k not in allowed]
    c.expect(not stray, f"{len(changed)} changed + {len(added)} added entries, all made by the scenario"
             + ("" if not stray else f"; unexplained: {stray[:5]}"))


def landed(c, cat, plan, run_id, label):
    """Every planned item of ``run_id`` is on main as built by that run."""
    v = versions(cat)
    bad = []
    for it in plan["include"]:
        e = v.get((it["app"], it["tag"][1:]))
        if not e or e["base"] != it["base"] or e["build"] != f"gh-{run_id}.1":
            bad.append(f"{it['app']} {it['tag']}")
    c.expect(not bad, f"{label}: all {len(plan['include'])} planned items on main as built by run {run_id}"
             + ("" if not bad else f"; missing/other: {bad[:6]}"))
    return {(it["app"], it["tag"][1:]) for it in plan["include"]}


def no_leftovers(c, run_id):
    refs, prs = of_run(builder_refs(), run_id), of_run([p["headRefName"] for p in open_prs()], run_id)
    c.expect(not refs and not prs, f"run {run_id} left no builder branch or open PR"
             + ("" if not (refs or prs) else f" (refs {refs}, PRs {prs})"))


# --- scenarios ----------------------------------------------------------------

class E2E:
    def __init__(self):
        self.clone = Clone()
        self.allowed = set()
        self.results = []
        self.finished = None
        self.state = {}

    def scenario(self, name, fn):
        c = Check(name)
        log(f"=== {name}")
        try:
            fn(c)
        except Exception as exc:  # noqa: BLE001
            c.expect(False, f"aborted: {exc}")
            traceback.print_exc()
        self.results.append(c)
        # Never leave a run behind for the next scenario.
        for r in ghj("run", "list", "-R", REPO, "-L", "20", "--json", "databaseId,status"):
            if r["status"] != "completed":
                wait_run(r["databaseId"])
        return c

    def promote_and_wait(self, c, app, version):
        rid = dispatch_promote(app, version)
        c.runs.append(run_url(rid))
        c.expect(wait_run(rid, 600) == "success", f"promote {app} {version} run {rid} succeeded")
        pr = wait(lambda: next((p for p in ghj("pr", "list", "-R", REPO, "--state", "all", "-L", "50",
                                                 "--json", "number,headRefName,state")
                                if p["headRefName"] == f"promote/{app}-{version}"), None), 120, "promote PR")
        wait(lambda: pr_state(pr["number"]) == "MERGED", 900, f"promote PR #{pr['number']} merged", poll=10)
        self.allowed.add((app, version))
        log(f"promote {app} {version} merged (#{pr['number']})")

    # S1: leftovers for the first run's reconcile -------------------------------
    def seed(self, c):
        f = self.finished
        built_by = f"Built by {URL}/actions/runs/{f}"
        legacy = {"builder/base-0123456789ab": "legacy base", "builder/radiant-2.1.0b4": "legacy radiant"}
        self.state["legacy_prs"] = {}
        for branch, title in legacy.items():
            sha = self.clone.commit({f"sandbox/{branch.replace('/', '_')}.txt": title + "\n"},
                                   f"{title}\n\n{built_by}\n")
            self.clone.push(sha, branch)
            url = gh("pr", "create", "-R", REPO, "--head", branch, "--base", "main", "--title", title,
                     "--body", built_by).strip()
            self.state["legacy_prs"][branch] = int(url.rsplit("/", 1)[1])
        bare = {
            f"builder/base-deadbeef0000-r{f}-a1": f"killed run\n\nBuilder-Run: {f}-a1\n",
            f"builder/base-handoff0000-r{f}-a1": f"handoff\n\nBuilder-Run: {f}-a1\nBuilder-Handoff: manual\n",
            f"builder/base-mismatch000-r{f}-a1": "contradicting trailer\n\nBuilder-Run: 999-a1\n",
            "builder/stray": "no owner\n",
        }
        for branch, msg in bare.items():
            self.clone.push(self.clone.commit({"sandbox/leftover.txt": branch + "\n"}, msg), branch)
        self.state["swept"] = list(legacy) + [f"builder/base-deadbeef0000-r{f}-a1"]
        self.state["kept"] = [b for b in bare if "deadbeef" not in b]
        c.expect(set(builder_refs()) >= set(legacy) | set(bare), "seeded 2 legacy PRs and 4 bare refs")

    def check_sweep(self, c, run_id):
        job_done(run_id, "plan")
        refs = builder_refs()
        for b in self.state["swept"]:
            c.expect(b not in refs, f"reconcile in run {run_id} deleted {b}")
        for b, n in self.state["legacy_prs"].items():
            c.expect(pr_state(n) == "CLOSED", f"legacy PR #{n} ({b}) closed")
        for b in self.state["kept"]:
            c.expect(b in refs, f"reconcile kept {b}")

    # S2: the #435 replay --------------------------------------------------------
    def replay(self, c):
        before = self.clone.catalog()
        fx1 = {"bases": {"stable": STABLE, "beta": beta("6")}, "releases": {}}
        set_var("SANDBOX_VALIDATE_SLEEP", 120)
        r1 = dispatch_build("e2e-r1", fixture=fx1)
        c.runs.append(run_url(r1))
        if "swept" in self.state:
            self.check_sweep(self.results[0], r1)
        plan1 = plan_of(r1)
        n_st = sum(1 for i in plan1["include"] if i["base"] == STABLE)
        c.expect(n_st == 29 and len(plan1["include"]) == 40, f"run 1 planned {n_st} stable + "
                 f"{len(plan1['include']) - n_st} beta rebuilds (expect 29 + 11)")
        wait(lambda: of_run([p["headRefName"] for p in open_prs()], r1), 900, "run 1's first PR")
        log("run 1's first PR is open; promoting voice 0.3.0b12 (outside its scope) and dispatching run 2")
        fx2 = {"bases": fx1["bases"], "releases": {RADIANT: ["v2.1.0b5"]}}
        r2 = dispatch_build("e2e-r2", apps="radiant", fixture=fx2)
        c.runs.append(run_url(r2))
        self.promote_and_wait(c, "voice", "0.3.0b12")
        c.expect(wait_run(r1) == "success", f"run 1 {r1} succeeded")
        l1 = run_log(r1)
        c.expect("regenerated on" in l1, "run 1 regenerated its PR on the moved main (BEHIND after the promote)")
        c.expect(len(re.findall(r": merged; \d+ item", l1)) == 2, "run 1 merged both groups (29, then 11)")
        c.expect(wait_run(r2) == "success", f"run 2 {r2} (apps=radiant) succeeded")
        plan2 = plan_of(r2)
        after = self.clone.catalog()
        self.allowed |= landed(c, after, plan1, r1, "run 1")
        self.allowed |= landed(c, after, plan2, r2, "run 2")
        c.expect(versions(after)[("voice", "0.3.0b12")]["channel"] == "stable", "the promote is on main")
        audit(c, before, after, self.allowed)
        no_leftovers(c, r1)
        no_leftovers(c, r2)
        self.state.update(r1=r1, r2=r2)

    # S3: run 1's trailers over run 2's change fail validate -----------------------
    def forced(self, c):
        r1 = self.state["r1"]
        cat = self.clone.catalog()
        app = cat["apps"]["radiant"]
        entry = next(v for v in app["versions"] if v["version"] == "2.1.0b5")
        entry["image"] = entry["image"][:-4] + "beef"
        ann = next(v for v in cat["apps"]["announcements"]["versions"] if v["version"] == "2.1.0b6")
        msg = (f"forced\n\nBuilder-Run: {r1}-a1\nBuilder-Item: rebuild announcements@2.1.0b6 "
               f"image={ann['image'].rsplit('@', 1)[1]} base={ann['base'].rsplit('@', 1)[1]}\n")
        sys.path.insert(0, str(self.clone.dir / "scripts"))
        import bdhcatalog as bc  # noqa: E402
        text = bc.render_catalog(cat)
        branch = f"builder/forced-r{r1}-a1"
        self.clone.push(self.clone.commit({"catalog.json": text}, msg), branch)
        url = gh("pr", "create", "-R", REPO, "--head", branch, "--base", "main", "--title", "forced",
                 "--body", f"Run 1's trailers over run 2's change ({URL}/actions/runs/{r1})").strip()
        n = int(url.rsplit("/", 1)[1])

        def result():
            for ch in ghj("pr", "view", str(n), "-R", REPO, "--json", "statusCheckRollup")["statusCheckRollup"]:
                if ch.get("name") == "validate" and ch.get("status") == "COMPLETED":
                    return ch
            return None
        ch = wait(result, 900, "validate on the forced PR", poll=15)
        c.runs.append(ch.get("detailsUrl", url))
        c.expect(ch["conclusion"] == "FAILURE", f"validate fails the forced PR {url}")
        rid = re.search(r"/runs/(\d+)", ch.get("detailsUrl", ""))
        if rid:
            text = run_log(rid[1], jobs=())
            c.expect("radiant" in text, "the failure names radiant (changed by a PR that doesn't list it)")
        gh("pr", "close", str(n), "-R", REPO, "--delete-branch")

    # S4: a promotion inside the run's scope fails loudly --------------------------
    def promote_in_scope(self, c):
        before = self.clone.catalog()
        set_var("SANDBOX_VALIDATE_SLEEP", 240)
        fx = {"bases": {"stable": STABLE, "beta": beta("7")}, "releases": {}}
        r = dispatch_build("e2e-r3", fixture=fx)
        c.runs.append(run_url(r))
        plan = plan_of(r)
        betas = [i for i in plan["include"] if i["base"] == beta("7")]
        target = next(i for i in betas if i["app"] == "weather")
        group = "base-" + "7" * 12
        wait(lambda: any(p["headRefName"] == f"builder/{group}-r{r}-a1" for p in open_prs()), 1500,
             "the beta group's PR")
        log("beta group PR open; promoting weather (in scope)")
        self.promote_and_wait(c, "weather", target["tag"][1:])
        c.expect(wait_run(r) == "failure", f"run {r} failed")
        text = run_log(r)
        c.expect(re.search(r"weather 2\.1\.0b4: channel changed from beta to stable", text) is not None,
                 "it fails loudly naming weather 2.1.0b4 (channel changed)")
        after = self.clone.catalog()
        v = versions(after)
        c.expect(not [i for i in betas if v[(i["app"], i["tag"][1:])]["base"] == beta("7")],
                 "nothing of the failed beta group landed")
        stable = [i for i in plan["include"] if i["base"] == STABLE]
        if stable:
            self.allowed |= landed(c, after, {"include": stable}, r, "stable group")
        audit(c, before, after, self.allowed)
        no_leftovers(c, r)

    # S5: timeout --------------------------------------------------------------
    def timeout(self, c):
        before = self.clone.catalog()
        set_var("SANDBOX_VALIDATE_SLEEP", 300)
        r = dispatch_build("e2e-r4", fixture={"bases": {"stable": STABLE, "beta": beta("8")}, "releases": {}},
                           budget=120)
        c.runs.append(run_url(r))
        plan = plan_of(r)
        groups = {i["base"] for i in plan["include"]}
        c.expect(wait_run(r) == "failure", f"run {r} failed")
        text = run_log(r)
        c.expect("budget is spent" in text, "the run reports its 2 min budget spent")
        if len(groups) > 1:
            c.expect("UNFINISHED" in text, f"{len(groups)} groups: the ones not started are reported UNFINISHED")
        after = self.clone.catalog()
        audit(c, before, after, self.allowed)
        c.expect(versions(after) == versions(before), "main unchanged")
        no_leftovers(c, r)

    # S6: cancellation, swept by the next run ----------------------------------
    def cancel(self, c):
        set_var("SANDBOX_VALIDATE_SLEEP", 300)
        r = dispatch_build("e2e-r5", fixture={"bases": {"stable": STABLE, "beta": beta("9")}, "releases": {}})
        c.runs.append(run_url(r))
        wait(lambda: of_run([p["headRefName"] for p in open_prs()], r), 900, "run 5's PR")
        gh("run", "cancel", str(r), "-R", REPO)
        c.expect(wait_run(r) == "cancelled", f"run {r} cancelled mid-wait")
        left = of_run(builder_refs(), r) + of_run([p["headRefName"] for p in open_prs()], r)
        log(f"after cancel, run {r} left: {left or 'nothing (cleanup ran)'}")
        self.state["cancelled"] = (r, left)

    # S7: no token: manual handoff -------------------------------------------
    def handoff(self, c):
        set_var("SANDBOX_VALIDATE_SLEEP", None)
        gh("secret", "delete", "CATALOG_PR_TOKEN", "-R", REPO)
        try:
            r = dispatch_build("e2e-r6", fixture={"bases": {"stable": STABLE, "beta": beta("a")}, "releases": {}})
            c.runs.append(run_url(r))
            rc, left = self.state.get("cancelled", (None, []))
            if rc:
                job_done(r, "plan")
                c.expect(not of_run(builder_refs(), rc) and not of_run([p["headRefName"] for p in open_prs()], rc),
                         f"the cancelled run {rc}'s leftovers ({left or 'none'}) are gone after run {r}'s reconcile")
            c.expect(wait_run(r) == "success", f"run {r} succeeded without a PR token")
        finally:
            set_token()
        refs = of_run(builder_refs(), r)
        prs = of_run([p["headRefName"] for p in open_prs()], r)
        self.clone.git("fetch", "-q", "origin", "+refs/heads/builder/*:refs/remotes/origin/builder/*")
        msgs = [self.clone.git("log", "-1", "--format=%B", f"origin/{b}") for b in refs]
        c.expect(refs and not prs, f"pushed {len(refs)} handoff branch(es), no PR: {refs}")
        c.expect(all("Builder-Handoff: manual" in m for m in msgs), "each carries Builder-Handoff: manual")
        c.expect("manual handoff" in run_log(r), "cleanup kept them as manual handoffs")
        self.state["handoff"] = refs
        self.state["kept"] += refs

    # S8: cron ----------------------------------------------------------------
    def cron(self, c):
        if os.environ.get("E2E_S8_DISPATCH"):
            return self.cron_dispatch(c)
        fx = {"bases": {"stable": STABLE, "beta": beta("b")}, "releases": {}}
        self.clone.push_main({".github/workflows/build.yml": lambda t: t.replace('- cron: "17 3 1 1 *"', '- cron: "*/5 * * * *"'),
                              "sandbox/fixture.json": json.dumps(fx, indent=2) + "\n"},
                             "sandbox e2e: cron every 5 min, beta base b")
        before = self.clone.catalog()
        set_var("SANDBOX_CRON", "on")
        try:
            t0 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            r = wait(lambda: next((x["databaseId"] for x in ghj("run", "list", "-R", REPO, "-w", "build.yml", "-e",
                                                                 "schedule", "-L", "5", "--json", "databaseId,createdAt")
                                   if x["createdAt"] >= t0), None), int(os.environ.get("E2E_CRON_WAIT", 2400)),
                     "a scheduled build run", poll=30)
            c.runs.append(run_url(r))
            set_var("SANDBOX_CRON", "off")  # later ticks skip planning
            plan = plan_of(r)
            refs = builder_refs()
            for b in self.state["kept"]:
                c.expect(b in refs, f"cron run's reconcile kept {b}")
            c.expect(wait_run(r) == "success", f"scheduled run {r} succeeded")
            after = self.clone.catalog()
            self.allowed |= landed(c, after, plan, r, "cron run")
            audit(c, before, after, self.allowed)
            no_leftovers(c, r)
        finally:
            set_var("SANDBOX_CRON", "off")
            self.clone.push_main({".github/workflows/build.yml": lambda t: t.replace('- cron: "*/5 * * * *"', '- cron: "17 3 1 1 *"')},
                                 "sandbox e2e: schedule dormant again")

    def cron_dispatch(self, c):
        # Lead ruling: GitHub never fired the sandbox schedule, so a workflow_dispatch with NO
        # inputs stands in (the only schedule/dispatch difference in build.yml is input defaults).
        fx = {"bases": {"stable": STABLE, "beta": beta("b")}, "releases": {}}
        self.clone.push_main({"sandbox/fixture.json": json.dumps(fx, indent=2) + "\n"},
                             "sandbox e2e: S8 stand-in, beta base b, no releases")
        before = self.clone.catalog()
        t0 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        gh("workflow", "run", "build.yml", "-R", REPO)  # no -f: every input at its default
        r = wait(lambda: next((x["databaseId"] for x in ghj("run", "list", "-R", REPO, "-w", "build.yml", "-e",
                                                             "workflow_dispatch", "-L", "5", "--json",
                                                             "databaseId,createdAt,displayTitle")
                               if x["createdAt"] >= t0 and x["displayTitle"].strip() == "Build all"), None),
                 120, "the no-input dispatch run", poll=5)
        c.runs.append(run_url(r))
        plan = plan_of(r)
        c.expect(len(plan["include"]) > 0, f"no-input run planned {len(plan['include'])} item(s) (all apps, no request id)")
        refs = builder_refs()
        for b in self.state["kept"]:
            c.expect(b in refs, f"its reconcile kept {b}")
        c.expect(wait_run(r) == "success", f"no-input run {r} succeeded")
        refs = builder_refs()
        for b in self.state["kept"]:
            c.expect(b in refs, f"{b} still there after the run")
        after = self.clone.catalog()
        self.allowed |= landed(c, after, plan, r, "no-input run")
        audit(c, before, after, self.allowed)
        no_leftovers(c, r)

    # S9: the watcher, stable first then the requested beta -------------------
    def watcher(self, c):
        ST, BT = os.environ.get("E2E_S9", "2.2.0,2.3.0b1").split(",")
        before = self.clone.catalog()
        fx = {"bases": {"stable": STABLE, "beta": beta("b")}, "releases": {RADIANT: [f"v{ST}", f"v{BT}"]}}
        self.clone.push_main({"sandbox/fixture.json": json.dumps(fx, indent=2) + "\n"},
                             f"sandbox e2e: radiant releases {ST} and {BT}")
        # A superseded (closed) builder PR for the same version, from a finished run.
        f = self.finished
        branch = f"builder/radiant-{BT}-r{f}-a1"
        self.clone.push(self.clone.commit({"sandbox/superseded.txt": "x\n"},
                                          f"radiant {BT}\n\nBuilder-Run: {f}-a1\n"), branch)
        url = gh("pr", "create", "-R", REPO, "--head", branch, "--base", "main", "--title", f"radiant {BT}",
                 "--body", "superseded").strip()
        gh("pr", "close", url, "-R", REPO, "--delete-branch")
        # An unrelated failing build.
        bad = dispatch_build("e2e-unrelated", apps="nosuchapp")
        c.runs.append(run_url(bad))
        set_var("SANDBOX_VALIDATE_SLEEP", 180)
        ps = (f". '{CC / 'ship_catalog.ps1'}'; "
              f"$r = Wait-CatalogVersion -CatalogRepo {REPO} -AppId radiant -Version {BT} -CatalogApp radiant "
              f"-Deadline (Get-Date).AddMinutes(50) -PollSeconds 20; "
              "Write-Output ('RESULT=' + ($r | ConvertTo-Json -Compress))")
        out = Path(tempfile.mkdtemp()) / "watcher.log"
        with open(out, "w", encoding="utf-8") as fh:
            proc = subprocess.Popen(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                                    stdout=fh, stderr=subprocess.STDOUT)
        try:
            # When the watcher's first builder PR opens, merge an unrelated promote so it goes BEHIND.
            first = wait(lambda: next((p for p in open_prs() if p["headRefName"].startswith("builder/radiant-")), None),
                         1500, "the watcher run's PR", poll=10)
            log(f"watcher's PR {first['headRefName']} open; promoting cameras 2.8.0b20 (unrelated)")
            self.promote_and_wait(c, "cameras", "2.8.0b20")
            proc.wait(timeout=3300)
        finally:
            if proc.poll() is None:
                proc.kill()
            set_var("SANDBOX_VALIDATE_SLEEP", None)
        text = out.read_text(encoding="utf-8", errors="replace")
        print(text)
        found = re.findall(r"RESULT=(\{.*\})", text)
        res = json.loads(found[-1]) if found else {}
        c.expect(res.get("Result") == "merged", f"Wait-CatalogVersion returned {res.get('Result')!r}: {res.get('Message')}")
        c.expect(re.search(r"own run \d+ attempt 1: completed/success", text) is not None and "not listed" not in text,
                 "the watcher tracked its own runs by request_id (none reported missing)")
        after = self.clone.catalog()
        v = versions(after)
        c.expect(("radiant", ST) in v and ("radiant", BT) in v,
                 f"main has radiant {ST} (stable, first run) and {BT} (the retry)")
        runs = [x for x in ghj("run", "list", "-R", REPO, "-w", "build.yml", "-L", "15",
                               "--json", "databaseId,displayTitle,conclusion") if x["displayTitle"].startswith("Build radiant ")]
        c.runs += [run_url(x["databaseId"]) for x in runs[:3]]
        merges = []
        for p in ghj("pr", "list", "-R", REPO, "--state", "merged", "-L", "30", "--json", "number,headRefName"):
            if p["headRefName"].startswith("builder/radiant-2."):
                commits = ghj("api", f"repos/{REPO}/pulls/{p['number']}/commits")
                merges += [x["commit"]["message"].splitlines()[0] for x in commits
                           if x["commit"]["message"].startswith("Merge branch")]
        c.expect(not merges, "no update-branch merge commits on the builder PRs (the publisher regenerates)")
        self.allowed |= {("radiant", ST), ("radiant", BT)}
        audit(c, before, after, self.allowed)

    def run(self, only):
        self.finished = int(ghj("run", "list", "-R", REPO, "-w", "token-probe.yml", "-L", "1",
                                "--json", "databaseId")[0]["databaseId"])
        self.initial = self.clone.catalog(os.environ.get("E2E_INITIAL", "origin/main"))
        if os.environ.get("E2E_R1"):  # resuming after S1/S2
            f = self.finished = int(os.environ["E2E_FINISHED"])
            self.state["r1"] = int(os.environ["E2E_R1"])
            self.state["kept"] = [f"builder/base-handoff0000-r{f}-a1", f"builder/base-mismatch000-r{f}-a1", "builder/stray"]
            self.state["kept"] += [b for b in os.environ.get("E2E_HANDOFFS", "").split(",") if b]
            # S2 already audited everything main gained since the initial catalog.
            b, a = versions(self.initial), versions(self.clone.catalog())
            self.allowed |= {k for k in a if k not in b or a[k] != b[k]}
        steps = [("S1 leftovers swept/kept by reconcile", self.seed), ("S2 #435 replay: concurrent runs and groups", self.replay),
                 ("S3 run 1 trailers over run 2 change fail validate", self.forced),
                 ("S4 in-scope promotion fails loudly", self.promote_in_scope), ("S5 timeout", self.timeout),
                 ("S6 cancellation", self.cancel), ("S7 no-token manual handoff", self.handoff),
                 ("S8 cron", self.cron), ("S9 watcher: stable first, then the beta", self.watcher)]
        for name, fn in steps:
            if only and name.split()[0] not in only:
                continue
            self.scenario(name, fn)
        final = self.clone.catalog()
        total = Check("whole session")
        audit(total, self.initial, final, self.allowed)
        self.results.append(total)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--only", default="")
    p.add_argument("--archive", action="store_true")
    args = p.parse_args()
    e = E2E()
    try:
        e.run({s.strip() for s in args.only.split(",") if s.strip()})
    finally:
        set_var("SANDBOX_CRON", "off")
        set_var("SANDBOX_VALIDATE_SLEEP", None)
        if not gh("secret", "list", "-R", REPO).strip():
            set_token()
        print("\n=== results")
        for c in e.results:
            print(f"{'PASS' if c.ok else 'FAIL'}  {c.name}")
            for n in c.notes:
                print(f"      {n}")
            for r in c.runs:
                print(f"      run: {r}")
        if args.archive:
            gh("repo", "archive", REPO, "-y")
    return 0 if e.results and all(c.ok for c in e.results) else 1


if __name__ == "__main__":
    sys.exit(main())
