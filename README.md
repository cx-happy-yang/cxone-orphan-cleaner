# cxone-orphan-cleaner

Automatically deletes Checkmarx One projects whose **GitHub or self-managed GitLab repository no longer exists**.
Built on [CheckmarxPythonSDK](https://github.com/checkmarx-ts/checkmarx-python-sdk) and shipped as a single-file binary that is run hourly by a scheduler.

> This is a customer-side workaround, not a CxOne product feature.

## How it works

Every run (idempotent, safe to repeat):

1. List all CxOne projects via the SDK; keep those whose `repoUrl` is on a configured SCM host (`GITHUB_HOST`, and the host of `GITLAB_URL`). Others (Bitbucket, CLI-created projects with no URL, ...) are skipped and logged at DEBUG. Each SCM is optional: configure GitHub, GitLab, or both.
2. De-duplicate by repository (monorepo → one GitHub lookup, all its projects follow the same decision) and query GitHub concurrently. ~700 projects ≈ at most ~700 API calls/hour, far below GitHub's 5,000/h limit.
3. A repo is **missing** only if *every* lookup returned 404: first by immutable repo ID when the project's `scmRepoId` is numeric (CxOne's GitLab import stores the GitLab project ID there), then by path (`owner/name`, or `group/subgroup/project` for GitLab, any nesting depth). (Projects created by the CxOne GitHub import store the repo *name* in `scmRepoId`, so only the name lookup applies; GitHub redirects renamed/transferred repos, so those still resolve as existing.) Archived repos count as existing. **GitLab projects scheduled for deletion** (delayed deletion, `marked_for_deletion_at`) count as missing, since they are gone for users; if someone restores them, the flag clears automatically. Any other answer (5xx, 403, network) is **unknown** and the project is left untouched.
4. Missing → **flagged**: first-seen time is stored in the state file and the CxOne project gets the tag `orphaned=<date>`.
5. Still missing after `GRACE_DAYS` (default 14) → **deleted**.
6. If the repo comes back (restored), the flag and tag are cleared automatically.

### Safeguards

| Safeguard | Detail |
|---|---|
| Dry-run by default | Nothing is tagged or deleted until you pass `--apply` or set `DRY_RUN=false`. Dry-run uses its own state file (`*.dryrun`), so going live starts a fresh grace period. |
| Grace period | `GRACE_DAYS` (14). Also protects against accidental repo deletion + restore. |
| Mass-orphan brake | Per SCM: if more than `MAX_ORPHAN_PERCENT` (10 %) of that SCM's projects (and ≥ 5) look missing, the run **aborts with exit code 2 and changes nothing**. This is the typical symptom of a token that cannot see private repos (GitHub and GitLab return 404 for those). |
| Delete cap | At most `MAX_DELETES_PER_RUN` (20) deletions per run. |
| Opt-out | Add the tag `orphan-cleaner-ignore` (any value) to a CxOne project to exempt it. |
| No overlapping runs | Lock file; a second run exits with code 3. A lock older than 55 min is treated as stale. |
| Audit trail | Every flag / recover / delete is appended to `audit.jsonl`. |

> **Deleting a CxOne project permanently removes its scan history and results.** Confirm with the customer whether reports must be exported first.

## Requirements

**GitHub token** – must be able to *read every repo that has a CxOne project*, otherwise private repos look "deleted".
Recommended: a GitHub App installation token or a fine-grained PAT owned by an org owner, with read-only *Metadata* on all repositories. Classic PAT with `repo` scope also works. For SSO orgs, authorize the token for SSO.

**GitLab token** (self-managed) – `read_api` scope. GitLab also answers 404 for projects the token cannot see, so use an **administrator** token (or a group-owner token covering every imported group) or private projects will look "deleted". A private CA is supported with `GITLAB_CA_BUNDLE`. Set both `GITLAB_URL` and `GITLAB_TOKEN`.

**CxOne credentials** – an API key or OAuth client whose role can read projects, update projects (tag), and delete projects, scoped to the relevant groups. Use a dedicated service account.

## Build the binary

PyInstaller cannot cross-compile; build on the same OS/arch as the target host (e.g. build on Linux for a Linux server).

```bash
git clone git@github.com:cx-happy-yang/cxone-orphan-cleaner.git
cd cxone-orphan-cleaner
./build.sh            # creates .venv, runs tests, builds dist/cxone-orphan-cleaner
```

Windows: `py -m venv .venv`, `.venv\Scripts\pip install -r requirements-dev.txt`, then
`.venv\Scripts\pyinstaller --onefile --name cxone-orphan-cleaner --collect-submodules CheckmarxPythonSDK cxone_orphan_cleaner.py`.

### Linux binary via GitHub Actions (recommended for servers)

`.github/workflows/publish.yml` builds on `ubuntu:22.04` (old glibc ⇒ portable across current Linux distros), runs the tests, builds with PyInstaller and publishes the binary plus a `.sha256` to a GitHub release:

```bash
git tag v0.0.1 && git push origin v0.0.1     # creates release "Version v0.0.1" with the binary attached
```

Run the workflow manually (Actions → Publish → *Run workflow*) to get the binary as a downloadable build artifact without cutting a release. Download on the server with `gh release download v0.0.1 -R cx-happy-yang/cxone-orphan-cleaner` and verify with `sha256sum -c cxone-orphan-cleaner.sha256`.

Without a binary you can also run `python cxone_orphan_cleaner.py` after `pip install -r requirements.txt`.

## Configure

```bash
sudo mkdir -p /opt/cxone-orphan-cleaner/{data,logs}
sudo cp dist/cxone-orphan-cleaner /opt/cxone-orphan-cleaner/
sudo cp config.env.example /opt/cxone-orphan-cleaner/config.env
sudo chmod 600 /opt/cxone-orphan-cleaner/config.env      # contains secrets
sudoedit /opt/cxone-orphan-cleaner/config.env
```

All settings are in [`config.env.example`](config.env.example). CxOne settings use the SDK's own `CXONE_*` names (an existing `~/.Checkmarx/config.ini` also works). Real environment variables override the env file.

| Variable | Default | Meaning |
|---|---|---|
| `GITHUB_TOKEN` | – | required |
| `GITHUB_API_URL` / `GITHUB_HOST` | `https://api.github.com` / `github.com` | change for GitHub Enterprise Server |
| `GRACE_DAYS` | 14 | days a repo must stay missing before deletion |
| `DRY_RUN` | true | `false` (or `--apply`) to act |
| `MAX_ORPHAN_PERCENT` | 10 | safety abort threshold |
| `MAX_DELETES_PER_RUN` | 20 | deletion cap per run |
| `GITLAB_URL` / `GITLAB_TOKEN` | – | enable GitLab self-managed support (both required) |
| `GITLAB_CA_BUNDLE` / `GITLAB_SSL_VERIFY` | system CAs / true | private CA bundle path, or `false` to skip verification |
| `WORKERS` | 8 | parallel SCM lookups |
| `DELETE_WORKERS` | 5 | parallel CxOne deletions |
| `STATE_FILE`, `LOG_FILE`, `AUDIT_FILE`, `LOCK_FILE` | `./data`, `./logs` | use absolute paths when scheduled |
| `LOG_LEVEL` | INFO | DEBUG also logs every skipped/healthy repo |

## Roll-out (recommended)

1. **Dry run** – `cd /opt/cxone-orphan-cleaner && ./cxone-orphan-cleaner --env-file config.env`. Review `logs/cleaner.log`; every `FLAGGED` line should be a genuinely deleted repo. Check `unknown` counts are 0.
2. Schedule it hourly in dry-run mode for a day or two.
3. **Go live**: set `DRY_RUN=false` in `config.env` (or add `--apply`). Flagged projects get the `orphaned` tag immediately; deletion happens only after the grace period.

Exit codes: `0` ok · `1` error / a delete failed · `2` safety abort (nothing changed) · `3` skipped, previous run still active.

## Schedule it hourly

### Linux – systemd (preferred)

```bash
sudo useradd --system --home /opt/cxone-orphan-cleaner cxcleaner
sudo chown -R cxcleaner: /opt/cxone-orphan-cleaner
sudo cp deploy/cxone-orphan-cleaner.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now cxone-orphan-cleaner.timer
systemctl list-timers cxone-orphan-cleaner.timer      # next run
sudo systemctl start cxone-orphan-cleaner.service     # run now
journalctl -u cxone-orphan-cleaner -n 50              # output
```

### Linux/macOS – cron

```cron
0 * * * * cd /opt/cxone-orphan-cleaner && ./cxone-orphan-cleaner --env-file config.env >> logs/cron.out 2>&1
```

### Windows – Task Scheduler

```powershell
schtasks /Create /TN "cxone-orphan-cleaner" /SC HOURLY /RU SYSTEM `
  /TR "C:\cxone-orphan-cleaner\cxone-orphan-cleaner.exe --env-file C:\cxone-orphan-cleaner\config.env"
```
Use absolute `STATE_FILE`/`LOG_FILE`/... paths in `config.env`.

## Logs

* `logs/cleaner.log` (also stdout) – `key=value` lines, rotated at 20 MB × 5. One summary line per run:

```
level=INFO run finished run_id=... duration_s=41.2 projects_total=712 skipped_not_github=9 repos_checked=698 exists=695 missing=3 unknown=0 newly_flagged=1 in_grace=2 recovered=0 deleted=0 ...
```
  Decisions are easy to grep: `grep -E 'FLAGGED|RECOVERED|DELETED|DELETE FAILED|SAFETY ABORT|unknown' logs/cleaner.log`
* `logs/audit.jsonl` – one JSON object per flag/recover/delete (`time, run_id, action, dry_run, project_id, project_name, repo, detail`). Rotate with `deploy/logrotate.conf`.
* `data/state.json` – first-missing time per project. Delete the file to reset all grace periods.

## Alerting suggestion

Alert on: exit code `1` or `2`, a log line containing `SAFETY ABORT`, `DELETE FAILED`, or no `run finished` line for > 2 h.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```
