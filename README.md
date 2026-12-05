# cxone-orphan-cleaner

Automatically deletes Checkmarx One projects whose **GitHub or self-managed GitLab repository no longer exists**.
It is a single Linux binary that you run hourly with a scheduler.

> This is a customer-side workaround, not a CxOne product feature.
> **Deleting a CxOne project permanently removes its scan history and results.** Export reports first if you need them.

## How it works

Each run checks every CxOne project that was imported from your GitHub / GitLab and asks the SCM whether the repo still exists.

1. A repo that is gone (the SCM answers "not found") means its CxOne project is **deleted** on that run. If the repo is restored later, your normal CxOne repo monitoring imports it again as a new project.
2. Optional: set `GRACE_DAYS` (default 0) to wait first. The project is then tagged `orphaned=<date>` and deleted only after it has stayed missing that long. If the repo comes back during the wait, the tag is cleared and the project is kept.
4. Any other answer (timeout, 5xx, 403) is treated as unknown and the project is left alone. Archived repos count as existing; GitLab projects scheduled for deletion count as gone.

Safeguards:

| Safeguard | Detail |
|---|---|
| Dry run by default | Nothing is tagged or deleted until you set `DRY_RUN=false` (or pass `--apply`). |
| Optional grace period | `GRACE_DAYS` (default 0 = delete immediately) if you want a delay against accidental repo deletes. |
| Mass-orphan brake | If more than `MAX_ORPHAN_PERCENT` (10 %, and at least 5) of one SCM's projects look gone, the run **aborts and changes nothing**. This is the typical symptom of a token that cannot see private repos. |
| Delete cap | At most `MAX_DELETES_PER_RUN` (20) deletions per run. |
| Opt out | Tag a CxOne project `orphan-cleaner-ignore` to exempt it. |
| No overlap | A second run while one is active exits with code 3. |

## Before you start

You need three credentials. Create dedicated service accounts, not personal ones.

| For | What it needs |
|---|---|
| **Checkmarx One** | An API key or OAuth client whose role can read, update (tag) and delete projects. |
| **GitHub** | A token that can **read every repo that has a CxOne project**, otherwise private repos look deleted. Use a fine-grained PAT or GitHub App token with read-only *Metadata* on all repositories (a classic PAT with `repo` also works). Authorize it for SSO if your org uses SSO. |
| **GitLab** (self-managed) | A token with `read_api`. Use an **administrator** token, or a group owner token covering all imported groups, otherwise private projects look deleted. |

GitHub and GitLab are each optional; configure the ones you use. A server running Linux x86_64 (Ubuntu 22.04+, RHEL 9+, Debian 12+ or newer) with outbound HTTPS to CxOne and your SCM is enough. No Python is needed.

## 1. Download

Get the latest binary and its checksum from the [releases page](https://github.com/cx-happy-yang/cxone-orphan-cleaner/releases), or:

```bash
sudo mkdir -p /opt/cxone-orphan-cleaner/{data,logs}
cd /opt/cxone-orphan-cleaner
BASE=https://github.com/cx-happy-yang/cxone-orphan-cleaner/releases/latest/download
sudo curl -fLO $BASE/cxone-orphan-cleaner
sudo curl -fLO $BASE/cxone-orphan-cleaner.sha256
sha256sum -c cxone-orphan-cleaner.sha256        # must print: cxone-orphan-cleaner: OK
sudo chmod +x cxone-orphan-cleaner
./cxone-orphan-cleaner --version
```

Behind a proxy? Set it first, e.g. `export https_proxy=http://proxy.example.com:3128`, and use `sudo -E curl ...` for the downloads in this guide (plain `sudo` drops the proxy setting and the download fails).
## 2. Configure

```bash
RAW=https://raw.githubusercontent.com/cx-happy-yang/cxone-orphan-cleaner/main
sudo curl -fL $RAW/config.env.example -o config.env
sudo chmod 600 config.env                       # it contains secrets
sudoedit config.env
```

Fill in the CxOne section and the GitHub and/or GitLab section. Leave `DRY_RUN=true` for now.

| Setting | Default | Meaning |
|---|---|---|
| `CXONE_SERVER`, `CXONE_ACCESS_CONTROL_URL`, `CXONE_TENANT_NAME` | – | your CxOne region and tenant |
| `CXONE_REFRESH_TOKEN` | – | API key (or use the OAuth client settings in the file) |
| `GITHUB_TOKEN` | – | enables GitHub. For GitHub Enterprise Server also set `GITHUB_API_URL` and `GITHUB_HOST` |
| `GITLAB_URL`, `GITLAB_TOKEN` | – | enable GitLab (both required). `GITLAB_CA_BUNDLE=/path/ca.pem` for a private CA |
| `DRY_RUN` | true | set `false` to tag and delete |
| `GRACE_DAYS` | 0 | days a repo must stay missing before deletion (0 = delete on the first run that sees it gone) |
| `MAX_ORPHAN_PERCENT` | 10 | safety abort threshold |
| `MAX_DELETES_PER_RUN` | 20 | deletion cap per run |
| `LOG_LEVEL` | INFO | DEBUG also logs every healthy or skipped repo |

The file also sets the log, audit and state paths under `/opt/cxone-orphan-cleaner`. Keep them absolute.

## 3. Test with a dry run

```bash
cd /opt/cxone-orphan-cleaner
./cxone-orphan-cleaner --env-file config.env
grep -E 'FLAGGED|would DELETE|SAFETY ABORT|unknown|run finished' logs/cleaner.log
```

Check that every `FLAGGED` / `would DELETE` line is a repo that really was deleted, and that `unknown=0`. If you see `SAFETY ABORT`, the token probably cannot see all repos: fix the token permissions first.

## 4. Schedule it hourly

### Linux, systemd (recommended)

```bash
sudo useradd --system --home /opt/cxone-orphan-cleaner cxcleaner
sudo chown -R cxcleaner: /opt/cxone-orphan-cleaner
sudo curl -fL $RAW/deploy/cxone-orphan-cleaner.service -o /etc/systemd/system/cxone-orphan-cleaner.service
sudo curl -fL $RAW/deploy/cxone-orphan-cleaner.timer   -o /etc/systemd/system/cxone-orphan-cleaner.timer
sudo systemctl daemon-reload
sudo systemctl enable --now cxone-orphan-cleaner.timer

systemctl list-timers cxone-orphan-cleaner.timer      # next run
sudo systemctl start cxone-orphan-cleaner.service     # run now
journalctl -u cxone-orphan-cleaner -n 50              # output
```

### Linux, cron (alternative)

```cron
0 * * * * cd /opt/cxone-orphan-cleaner && ./cxone-orphan-cleaner --env-file config.env >> logs/cron.out 2>&1
```

Leave it running in dry-run for a day or two.

## 5. Go live

Set `DRY_RUN=false` in `config.env`. From the next run, projects whose repo is gone are **deleted** (up to `MAX_DELETES_PER_RUN` per run). If you set `GRACE_DAYS` above 0, they are tagged `orphaned=<date>` first and deleted after that many days. Dry run keeps separate state, so going live starts fresh.

## Uninstall

Linux, systemd:

```bash
sudo systemctl disable --now cxone-orphan-cleaner.timer
sudo systemctl stop cxone-orphan-cleaner.service        # only needed if a run is active
sudo rm /etc/systemd/system/cxone-orphan-cleaner.service /etc/systemd/system/cxone-orphan-cleaner.timer
sudo systemctl daemon-reload
sudo userdel cxcleaner
sudo rm -rf /opt/cxone-orphan-cleaner                   # binary, config.env (secrets), logs, state
```

Keep `/opt/cxone-orphan-cleaner/logs/audit.jsonl` somewhere safe first if you need the record of what was deleted. Uninstalling does not restore anything: tags already added to CxOne projects (`orphaned=<date>`) stay until you remove them, and deleted projects stay deleted.

Cron: remove the line with `crontab -e`, then delete the folder as above.

## Logs and monitoring

* `logs/cleaner.log` – one `key=value` line per decision and a summary per run, rotated at 20 MB × 5:

```
level=INFO run finished run_id=... duration_s=41.2 projects_total=712 repos_checked=698 exists=695 missing=3 unknown=0 newly_flagged=1 in_grace=2 recovered=0 deleted=0 ...
```
* `logs/audit.jsonl` – one JSON line per flag, recover and delete (who, when, which project and repo).
* `data/state.json` – first-missing time per project. Delete it to reset all grace periods.

Exit codes: `0` ok · `1` error or a delete failed · `2` safety abort (nothing changed) · `3` skipped, previous run still active.

Alert on exit code `1` or `2`, a log line containing `SAFETY ABORT` or `DELETE FAILED`, or no `run finished` line for more than 2 hours.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `SAFETY ABORT`, many repos "missing" | The token cannot see private repos (GitHub and GitLab answer 404). Widen the token's access. |
| `unknown` counts above 0 | Rate limit, network or auth problem; those projects are untouched. Check the log line for the status code. |
| GitLab TLS errors | Set `GITLAB_CA_BUNDLE` to your internal CA file. |
| A project must never be deleted | Add the tag `orphan-cleaner-ignore` to it in CxOne. |
| Exit code 3 | A previous run is still active; harmless. |

Building from source and releasing: see [DEVELOPMENT.md](DEVELOPMENT.md).
