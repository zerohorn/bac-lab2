# Day-2 changes from Cisco Cloud Control

Cloud Control sends a change request. GitHub turns it into a pull request, and merging the PR deploys it to Meraki. The deploy uses the same Terraform state that **Deploy Small Branch as Code** (`pipeline.yml`) created.

```
Cloud Control WF1 ──repository_dispatch──▶ cc-intake.yml
                                            render → nac-validate → plan → open PR
                                                         │
                                              you approve + squash-merge
                                                         ▼
                                            day2-deploy.yml
                                            restore state → plan → apply → save state
                                            → idempotency → nac-test
Cloud Control WF2 ◀──webhook (each stage)── both workflows
```

## Files

| File | Purpose |
| --- | --- |
| `.github/workflows/cc-intake.yml` | `repository_dispatch` type `nac-change` (or a manual run with a JSON payload). Renders the change, validates it, plans it against the deployed state (read-only) and opens a PR. |
| `.github/workflows/day2-deploy.yml` | Runs on a push to `main` that touches `data/`. Plans and applies in one job using the shared state, then saves the state back. It never runs `terraform destroy`. |
| `scripts/render_intent.py` | Validates the request and edits `data/pods_variables.nac.yaml`. Comments and `!env` tags are kept. |
| `scripts/cc_helpers.py` | Cloud Control callback, plan summary, state-artifact fallback and PR creation. Standard library only. |

## How the state is shared

`pipeline.yml`, `destroy.yml` and `day2-deploy.yml` all save state to the Actions cache with keys starting `terraform-state-<branch>-`. Each one restores the newest matching entry.

- **Cache expired?** GitHub removes cache entries that haven't been used for 7 days. In that case the workflows download the newest `terraform-state` or `terraform-state-post-destroy` artifact instead, which is kept for 90 days.
- **No state or empty state** (for example after `destroy.yml`)? Both workflows stop without touching Meraki and tell Cloud Control.
- **Concurrency:** `day2-deploy.yml` uses the same concurrency group as `pipeline.yml` and `destroy.yml`, so only one of them writes the state at a time.

## Supported requests

`vlan_update` re-addresses an existing VLAN on one branch:

```json
{
  "change_id": "CC-1001",
  "change_type": "vlan_update",
  "requested_by": "matt",
  "params": {
    "branch": "Unified Branch 1",
    "vlan_id": 30,
    "subnet": "10.1.31.0/24",
    "appliance_ip": "10.1.31.1"
  },
  "justification": "Re-address IoT VLAN"
}
```

`setting_update` sets one per-branch variable on every branch, or on one branch if you pass `branch`. Allowed settings: `syslog_server`, `syslog_port`, `netflow_server`, `netflow_port`, `dns_server_1`, `dns_server_2`.

```json
{
  "change_id": "CC-1002",
  "change_type": "setting_update",
  "params": { "setting": "syslog_server", "value": "10.9.9.9" }
}
```

Requests are rejected before a PR exists in these cases:
- the branch is unknown
- the VLAN doesn't exist, or it is VLAN 999 (management)
- the subnet isn't private, isn't /16–/29, or overlaps any VLAN on any branch
- the gateway is outside the subnet
- the change ID is malformed
- the change would do nothing

Adding a brand-new VLAN is a template change in this repo, so `vlan_update` doesn't do it.

## One-time setup

1. **Settings → Actions → General → Workflow permissions:** tick *Allow GitHub Actions to create and approve pull requests*.
2. **Settings → Rules → Rulesets → New branch ruleset** for `main`. Require a pull request with 1 approval, and allow squash merge only. Leave the bypass list empty.
3. **Settings → General → Pull Requests:** allow squash merging. Optionally, set the default squash commit message to the PR title. `day2-deploy.yml` reads the `[CC-xxxx]` and `(#PR)` parts of that title.
4. **Optional secret `CC_WEBHOOK_URL`:** the Cloud Control WF2 webhook URL, including its `api_key`. Without it, the callbacks are skipped.
5. **Optional variable `DRY_RUN` (for piloting without a Meraki lab):** under **Settings → Secrets and variables → Actions → Variables**, add `DRY_RUN` = `true`. Both workflows run `render_intent.py`, `nac-validate`, PR creation, branch-ruleset approval/merge, and all Cloud Control webhook callbacks, while skipping Terraform state restore, plan/apply, and `nac-test`. Set to `false` (or delete it) once your Meraki lab is deployed.
6. **In Cloud Control,** create a fine-grained personal access token for this repo only, with **Contents: Read and write**. Store it as a Bearer account key. WF1 then makes this call:

```
POST https://api.github.com/repos/zerohorn/bac-lab2/dispatches
Accept: application/vnd.github+json
X-GitHub-Api-Version: 2022-11-28
Authorization: Bearer <PAT>

{"event_type": "nac-change", "client_payload": { ...request as above... }}
```

A `204 No Content` response means the request was accepted.

## Test without Cloud Control

```bash
gh api repos/zerohorn/bac-lab2/dispatches \
  -f event_type=nac-change \
  -F 'client_payload[change_id]=CC-1001' \
  -F 'client_payload[change_type]=vlan_update' \
  -F 'client_payload[params][branch]=Unified Branch 1' \
  -F 'client_payload[params][vlan_id]=30' \
  -F 'client_payload[params][subnet]=10.1.31.0/24' \
  -F 'client_payload[params][appliance_ip]=10.1.31.1'
```

You can also start **Cloud Control Intake** manually from the Actions tab and paste the JSON into `payload`.

## Lab lifecycle

1. **Deploy Small Branch as Code** builds the branches and saves the first state.
2. Day-2 changes run through **Cloud Control Intake**, the PR, then **Day-2 Change Deploy**.
3. Before the lab is reprovisioned, run **Cleanup – Delete Branch Networks**. It saves an empty state, so nothing stale carries over.
4. After the lab is reprovisioned, update `.env` with the new org name, hub name and serials, plus the `MERAKI_API_KEY` secret. Then go back to step 1.

## Known rough edges (PoC)

- The PR shows the plan from when the request arrived. The deploy re-plans against the latest state. If you push extra commits to the PR branch, they aren't re-planned until you merge.
- PRs opened with `GITHUB_TOKEN` don't trigger other workflows. That's why there's no separate PR check, and why merging (a push by you) is what starts the deploy.
- The deploy blocks a plan that deletes resources outright. Replacements are allowed. To override, run *Day-2 Change Deploy* manually with `allow_destroy`.
- This is a public repo, so Actions logs and artifacts are public. The new workflows don't upload state or plan files. The existing `pipeline.yml` still does.
