#!/usr/bin/env python3
"""Small helpers shared by cc-intake.yml and day2-deploy.yml.

Standard library only, so they run inside the danischm/nac container.

  cc_helpers.py notify <stage> <status> [detail]
      POST a status update to the Cloud Control webhook (WF2).
      Env: CC_WEBHOOK_URL (skipped if empty), CHANGE_ID, PR_URL, RUN_URL.
      Never fails the job.

  cc_helpers.py plan-summary <plan.json> <out.md>
      Summarise `terraform show -json` output as markdown. Writes
      add/change/destroy counts and pure_deletes to $GITHUB_OUTPUT.

  cc_helpers.py fetch-state
      Fallback when the Actions cache has no state (cache entries expire after
      7 days without use): download the newest `terraform-state` or
      `terraform-state-post-destroy` artifact and unpack it here.
      Env: GITHUB_TOKEN (actions: read), GITHUB_REPOSITORY, GITHUB_API_URL.

  cc_helpers.py open-pr <head> <base> <title> <body.md>
      Open a PR (or update the open one for the same branch) and write
      pr_url / pr_number to $GITHUB_OUTPUT. Env: GITHUB_TOKEN, GITHUB_REPOSITORY.
"""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
import urllib.request
import zipfile

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")


def write_output(name: str, value) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as fh:
            fh.write(f"{name}={value}\n")


# ── notify ──────────────────────────────────────────────────────────────────

def notify(stage: str, status: str, detail: str = "") -> int:
    url = os.environ.get("CC_WEBHOOK_URL", "").strip()
    if not url:
        print(f"CC_WEBHOOK_URL not set; skipping Cloud Control callback ({stage}/{status})")
        return 0
    body = {
        "change_id": os.environ.get("CHANGE_ID") or "unknown",
        "stage": stage,
        "status": status,
        "pr_url": os.environ.get("PR_URL", ""),
        "run_url": os.environ.get("RUN_URL", ""),
        "detail": detail[:900],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            print(f"Cloud Control callback {stage}/{status}: HTTP {resp.status}")
    except Exception as exc:  # a failed callback must never fail the pipeline
        print(f"::warning::Cloud Control callback {stage}/{status} failed: {exc}")
    return 0


# ── plan-summary ────────────────────────────────────────────────────────────

def plan_summary(plan_json: str, out_md: str) -> int:
    with open(plan_json) as fh:
        plan = json.load(fh)

    add = change = destroy = pure_deletes = 0
    lines = []
    for rc in plan.get("resource_changes", []):
        actions = rc.get("change", {}).get("actions", [])
        if actions in (["no-op"], ["read"]):
            continue
        if "create" in actions:
            add += 1
        if "update" in actions:
            change += 1
        if "delete" in actions:
            destroy += 1
            if "create" not in actions:
                pure_deletes += 1
        symbol = {"create": "+", "update": "~", "delete": "-"}
        mark = "-/+" if set(actions) == {"create", "delete"} else "".join(symbol.get(a, "?") for a in actions)
        lines.append(f"{mark} {rc.get('address')}")

    counts = f"{add} to add, {change} to change, {destroy} to destroy"
    shown = lines[:60]
    more = f"\n… and {len(lines) - 60} more" if len(lines) > 60 else ""
    md = (
        f"### Terraform plan: {counts}\n\n"
        + ("```diff\n" + "\n".join(shown) + more + "\n```\n" if lines else "No changes.\n")
    )
    with open(out_md, "w") as fh:
        fh.write(md)

    print(counts)
    write_output("counts", counts)
    write_output("pure_deletes", pure_deletes)
    write_output("has_changes", "true" if lines else "false")
    return 0


# ── GitHub API ──────────────────────────────────────────────────────────────

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def gh(method: str, path: str, data=None, raw: bool = False):
    req = urllib.request.Request(
        path if path.startswith("http") else f"{API}{path}",
        data=json.dumps(data).encode() if data is not None else None,
        method=method,
        headers={
            "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    if raw:
        return urllib.request.build_opener(_NoRedirect).open(req, timeout=60)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read() or b"null")


def fetch_state() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    candidates = []
    for name in ("terraform-state", "terraform-state-post-destroy"):
        found = gh("GET", f"/repos/{repo}/actions/artifacts?name={name}&per_page=20")
        candidates += [a for a in found.get("artifacts", []) if not a.get("expired")]

    if not candidates:
        print("::error::No terraform-state artifact found. Run 'Deploy Small Branch as Code' first.")
        return 1

    newest = max(candidates, key=lambda a: a["created_at"])
    print(f"Using artifact '{newest['name']}' from run {newest.get('workflow_run', {}).get('id')} ({newest['created_at']})")

    # The download URL redirects to blob storage; follow it without the token.
    try:
        gh("GET", newest["archive_download_url"], raw=True)
        print("::error::Expected a redirect for the artifact download")
        return 1
    except urllib.error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            raise
        location = exc.headers["Location"]
    with urllib.request.urlopen(location, timeout=120) as resp:
        payload = resp.read()

    with zipfile.ZipFile(io.BytesIO(payload)) as zf:
        for member in zf.namelist():
            if member in ("terraform.tfstate", "terraform.tfstate.backup"):
                zf.extract(member, ".")
                print(f"Restored {member}")
    return 0 if os.path.exists("terraform.tfstate") else 1


def open_pr(head: str, base: str, title: str, body_file: str) -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    owner = repo.split("/")[0]
    with open(body_file) as fh:
        body = fh.read()
    try:
        pr = gh("POST", f"/repos/{repo}/pulls", {"title": title, "head": head, "base": base, "body": body})
    except urllib.error.HTTPError as exc:
        if exc.code != 422:
            print(f"::error::Could not open PR: HTTP {exc.code} {exc.read().decode(errors='replace')}")
            return 1
        # A PR for this branch is already open (re-run of the same change): update it.
        existing = gh("GET", f"/repos/{repo}/pulls?state=open&head={owner}:{head}")
        if not existing:
            print("::error::PR creation returned 422 and no open PR was found. "
                  "Check 'Allow GitHub Actions to create and approve pull requests' in the repo settings.")
            return 1
        pr = gh("PATCH", f"/repos/{repo}/pulls/{existing[0]['number']}", {"title": title, "body": body})

    print(f"PR: {pr['html_url']}")
    write_output("pr_url", pr["html_url"])
    write_output("pr_number", pr["number"])
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd == "notify" and 2 <= len(args) <= 3:
        return notify(*args)
    if cmd == "plan-summary" and len(args) == 2:
        return plan_summary(*args)
    if cmd == "fetch-state" and not args:
        return fetch_state()
    if cmd == "open-pr" and len(args) == 4:
        return open_pr(*args)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
