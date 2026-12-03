#!/usr/bin/env python3
"""cxone-orphan-cleaner

Reconciles Checkmarx One projects against GitHub. A project whose GitHub
repository no longer exists is flagged (CxOne tag + local state) and, once it
has been continuously missing for GRACE_DAYS, deleted.

Meant to be run on a schedule (e.g. hourly); every run is idempotent.
CxOne access goes through CheckmarxPythonSDK, which is configured with its
usual CXONE_* environment variables (see README).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from logging.handlers import RotatingFileHandler
from typing import Any, Callable, Optional
from urllib.parse import quote, urlparse

import httpx

__version__ = "0.0.5"

EXIT_OK, EXIT_ERROR, EXIT_ABORTED, EXIT_LOCKED = 0, 1, 2, 3
ORPHAN_TAG = "orphaned"
IGNORE_TAG = "orphan-cleaner-ignore"  # put this tag on a project to exempt it

log = logging.getLogger("cleaner")


def kv(msg: str, **fields: Any) -> str:
    """Render 'message key=value key="value with spaces"' for greppable logs."""
    parts = [msg]
    for k, v in fields.items():
        s = str(v)
        parts.append(f'{k}="{s}"' if (not s or re.search(r'[\s"=]', s)) else f"{k}={s}")
    return " ".join(parts)


# ---------------------------------------------------------------- config

def load_env_file(path: str) -> None:
    """Read KEY=VALUE lines; real environment variables take precedence."""
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:]
            key, sep, value = line.partition("=")
            if sep and key.strip() not in os.environ:
                os.environ[key.strip()] = value.strip().strip("\"'")


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or "").strip() or default


@dataclass
class Config:
    github_token: str = ""
    github_api: str = "https://api.github.com"
    github_host: str = "github.com"
    gitlab_url: str = ""
    gitlab_token: str = ""
    gitlab_verify: Any = True  # True | False | path to a CA bundle
    grace_days: int = 0
    dry_run: bool = True
    max_orphan_percent: float = 10.0
    max_deletes_per_run: int = 20
    workers: int = 8
    delete_workers: int = 5
    state_file: str = "./data/state.json"
    log_file: str = "./logs/cleaner.log"
    audit_file: str = "./logs/audit.jsonl"
    lock_file: str = "./data/cleaner.lock"
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, apply: bool = False) -> "Config":
        missing = [k for k in ("CXONE_SERVER", "CXONE_TENANT_NAME", "CXONE_ACCESS_CONTROL_URL") if not _env(k)]
        if not _env("GITHUB_TOKEN") and not (_env("GITLAB_URL") and _env("GITLAB_TOKEN")):
            missing.append("GITHUB_TOKEN and/or GITLAB_URL + GITLAB_TOKEN")
        if bool(_env("GITLAB_URL")) != bool(_env("GITLAB_TOKEN")):
            missing.append("both GITLAB_URL and GITLAB_TOKEN (only one is set)")
        if not (_env("CXONE_REFRESH_TOKEN") or (_env("CXONE_CLIENT_ID") and _env("CXONE_CLIENT_SECRET"))):
            missing.append("CXONE_REFRESH_TOKEN (or CXONE_GRANT_TYPE=client_credentials + CXONE_CLIENT_ID/SECRET)")
        if missing:
            raise ValueError("missing required configuration: " + ", ".join(missing))
        cfg = cls(
            github_token=_env("GITHUB_TOKEN"),
            github_api=_env("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
            github_host=_env("GITHUB_HOST", "github.com").lower(),
            gitlab_url=_env("GITLAB_URL").rstrip("/"),
            gitlab_token=_env("GITLAB_TOKEN"),
            gitlab_verify=(False if _env("GITLAB_SSL_VERIFY", "true").lower() == "false"
                           else (_env("GITLAB_CA_BUNDLE") or True)),
            grace_days=int(_env("GRACE_DAYS", "0")),
            dry_run=not apply and _env("DRY_RUN", "true").lower() != "false",
            max_orphan_percent=float(_env("MAX_ORPHAN_PERCENT", "10")),
            max_deletes_per_run=int(_env("MAX_DELETES_PER_RUN", "20")),
            workers=int(_env("WORKERS", "8")),
            delete_workers=int(_env("DELETE_WORKERS", "5")),
            state_file=_env("STATE_FILE", "./data/state.json"),
            log_file=_env("LOG_FILE", "./logs/cleaner.log"),
            audit_file=_env("AUDIT_FILE", "./logs/audit.jsonl"),
            lock_file=_env("LOCK_FILE", "./data/cleaner.lock"),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
        )
        if cfg.grace_days < 0 or cfg.workers < 1:
            raise ValueError("GRACE_DAYS must be >= 0 and WORKERS >= 1")
        if cfg.dry_run:  # separate bookkeeping, so going live starts a fresh grace clock
            cfg.state_file += ".dryrun"
        return cfg


def setup_logging(cfg: Config) -> None:
    fmt = logging.Formatter("%(asctime)s level=%(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%S%z")
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(getattr(logging, cfg.log_level, logging.INFO))
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    if cfg.log_file:
        os.makedirs(os.path.dirname(os.path.abspath(cfg.log_file)), exist_ok=True)
        fh = RotatingFileHandler(cfg.log_file, maxBytes=20 << 20, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    # keep third-party chatter out of the log unless debugging
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class Audit:
    """Append-only JSON-lines record of every state-changing decision."""

    def __init__(self, path: str, run_id: str, dry_run: bool):
        self.path, self.run_id, self.dry_run = path, run_id, dry_run
        self._lock = threading.Lock()
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def record(self, action: str, project_id: str, project_name: str, repo: str, detail: str = "") -> None:
        if not self.path:
            return
        row = {"time": datetime.now(timezone.utc).isoformat(timespec="seconds"), "run_id": self.run_id,
               "action": action, "dry_run": self.dry_run, "project_id": project_id,
               "project_name": project_name, "repo": repo, "detail": detail}
        with self._lock, open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")


# ---------------------------------------------------------------- state / lock

def load_state(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        text = f.read().strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"state file {path} is corrupt: {e}") from e


def save_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


class LockedError(RuntimeError):
    pass


class RunLock:
    """Prevents overlapping runs. A lock older than `stale_after` is treated as a crashed run."""

    def __init__(self, path: str, stale_after: float = 55 * 60):
        self.path, self.stale_after = path, stale_after

    def __enter__(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.path) > self.stale_after:
                        os.remove(self.path)
                        continue
                except FileNotFoundError:
                    continue
                raise LockedError(f"another run is in progress (lock file {self.path})")
        raise LockedError(f"could not acquire lock {self.path}")

    def __exit__(self, *exc):
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass


# ---------------------------------------------------------------- SCM providers (GitHub, GitLab self-hosted)

class RepoStatus(Enum):
    EXISTS = "exists"
    MISSING = "missing"
    UNKNOWN = "unknown"


@dataclass
class RepoRef:
    provider: str      # "github" | "gitlab"
    path: str          # "owner/name" (GitHub) or "group/subgroup/name" (GitLab)
    repo_id: str = ""  # numeric, immutable SCM id when CxOne knows it

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.path.lower()}"


def _split_url(raw: str) -> tuple[str, str]:
    """Return (lower-case host without 'www.', path) for https, ssh:// and scp-style git URLs."""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("empty repoUrl")
    if "://" not in raw and "@" in raw and ":" in raw:  # git@host:owner/repo.git
        host, _, path = raw.split("@", 1)[1].partition(":")
    else:
        u = urlparse(raw)
        if not u.hostname:
            raise ValueError(f"unparsable repoUrl {raw!r}")
        host, path = u.hostname, u.path
    return host.lower().removeprefix("www."), path


def parse_github_url(raw: str, host: str = "github.com") -> tuple[str, str]:
    """Return (owner, repo); raise ValueError if the URL is not on `host`."""
    h, path = _split_url(raw)
    if h != host.lower():
        raise ValueError(f"host {h!r} is not {host!r}")
    parts = [p for p in path.strip("/").split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"cannot find owner/repo in {raw!r}")
    return parts[0], parts[1].removesuffix(".git")


def parse_gitlab_url(raw: str, host: str, base_path: str = "") -> str:
    """Return 'group/subgroup/project' (any nesting depth); raise ValueError if not on `host`."""
    h, path = _split_url(raw)
    if h != host.lower():
        raise ValueError(f"host {h!r} is not {host!r}")
    path = path.strip("/")
    if base_path and path.startswith(base_path.strip("/") + "/"):  # GitLab served under a sub-path
        path = path[len(base_path.strip("/")) + 1:]
    path = path.split("/-/")[0].removesuffix("/-")  # drop /-/tree/main etc.
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        raise ValueError(f"cannot find group/project in {raw!r}")
    parts[-1] = parts[-1].removesuffix(".git")
    return "/".join(parts)


class ScmError(RuntimeError):
    pass


GitHubError = GitHubAuthError = ScmError  # backwards-compatible names


class _ScmClient:
    """Shared HTTP behaviour: retries on 5xx/network errors and waits out rate limits."""
    name = "scm"

    def __init__(self, http: httpx.Client, sleep: Callable[[float], None]):
        self.http, self.sleep = http, sleep

    def _get(self, path: str) -> httpx.Response:
        last: Any = None
        for attempt in range(4):
            try:
                r = self.http.get(path)
            except httpx.HTTPError as e:
                last = e
                self.sleep(2 ** attempt * 2)
                continue
            if r.status_code in (403, 429):
                h, wait = r.headers, 0.0
                if h.get("Retry-After", "").isdigit():
                    wait = float(h["Retry-After"])
                else:
                    for pre in ("X-RateLimit", "RateLimit"):  # GitHub / GitLab header spellings
                        if h.get(f"{pre}-Remaining") == "0" and h.get(f"{pre}-Reset", "").isdigit():
                            wait = max(0.0, float(h[f"{pre}-Reset"]) - time.time()) + 1
                            break
                if 0 < wait <= 120:
                    log.warning(kv(f"{self.name} rate limited, waiting", path=path, wait_seconds=int(wait)))
                    self.sleep(wait)
                    continue
                if wait > 120:
                    raise ScmError(f"{self.name} rate limit exhausted, resets in {int(wait)}s")
            if r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                self.sleep(2 ** attempt * 2)
                continue
            return r
        raise ScmError(f"GET {path} failed after retries: {last}")

    def _lookup(self, ref: RepoRef, lookups: list[tuple[str, str]],
                on_found: Callable[[dict, str], tuple[RepoStatus, str]]) -> tuple[RepoStatus, str]:
        """Conservative: MISSING only if every lookup (by id, then by path) returned 404."""
        not_found = []
        for path, how in lookups:
            try:
                r = self._get(path)
            except ScmError as e:
                return RepoStatus.UNKNOWN, f"{how}: {e}"
            if r.status_code == 200:
                return on_found(r.json(), how)
            if r.status_code == 404:
                not_found.append(how)
                continue
            return RepoStatus.UNKNOWN, f"{how}: HTTP {r.status_code}: {r.text[:150]}"
        return RepoStatus.MISSING, "HTTP 404 for " + " and ".join(not_found)


class GitHubClient(_ScmClient):
    name = "github"

    def __init__(self, cfg: Config, transport: Optional[httpx.BaseTransport] = None,
                 sleep: Callable[[float], None] = time.sleep):
        super().__init__(httpx.Client(
            base_url=cfg.github_api, timeout=30, transport=transport, follow_redirects=True,
            headers={"Authorization": f"Bearer {cfg.github_token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": f"cxone-orphan-cleaner/{__version__}"}), sleep)
        self.host = cfg.github_host

    def parse(self, raw: str) -> str:
        owner, name = parse_github_url(raw, self.host)
        return f"{owner}/{name}"

    def preflight(self) -> None:
        r = self._get("/rate_limit")
        if r.status_code == 401:
            raise ScmError("GitHub rejected the token (HTTP 401)")
        if r.status_code != 200:
            raise ScmError(f"GitHub preflight HTTP {r.status_code}: {r.text[:200]}")
        core = r.json().get("resources", {}).get("core", {})
        log.info(kv("GitHub token OK", rate_limit=core.get("limit"), remaining=core.get("remaining")))

    def check(self, ref: RepoRef) -> tuple[RepoStatus, str]:
        owner, _, name = ref.path.partition("/")
        lookups = []
        if ref.repo_id:
            lookups.append((f"/repositories/{ref.repo_id}", f"id {ref.repo_id}"))
        lookups.append((f"/repos/{quote(owner)}/{quote(name)}", f"name {ref.path}"))

        def found(body: dict, how: str) -> tuple[RepoStatus, str]:
            full = body.get("full_name", "")
            detail = f"found via {how} as {full}"
            if full and full.lower() != ref.path.lower():
                detail += " (renamed/transferred)"
            if body.get("archived"):
                detail += " (archived)"
            return RepoStatus.EXISTS, detail

        return self._lookup(ref, lookups, found)


class GitLabClient(_ScmClient):
    name = "gitlab"

    def __init__(self, cfg: Config, transport: Optional[httpx.BaseTransport] = None,
                 sleep: Callable[[float], None] = time.sleep):
        base = cfg.gitlab_url.rstrip("/")
        u = urlparse(base)
        super().__init__(httpx.Client(
            base_url=base + "/api/v4", timeout=30, transport=transport, follow_redirects=True,
            verify=cfg.gitlab_verify,
            headers={"PRIVATE-TOKEN": cfg.gitlab_token,
                     "User-Agent": f"cxone-orphan-cleaner/{__version__}"}), sleep)
        self.host, self.base_path = (u.hostname or "").lower(), u.path.strip("/")

    def parse(self, raw: str) -> str:
        return parse_gitlab_url(raw, self.host, self.base_path)

    def preflight(self) -> None:
        r = self._get("/version")
        if r.status_code == 401:
            raise ScmError("GitLab rejected the token (HTTP 401)")
        if r.status_code != 200:
            raise ScmError(f"GitLab preflight HTTP {r.status_code}: {r.text[:200]}")
        log.info(kv("GitLab token OK", url=self.host, version=r.json().get("version")))

    def check(self, ref: RepoRef) -> tuple[RepoStatus, str]:
        lookups = []
        if ref.repo_id:
            lookups.append((f"/projects/{ref.repo_id}", f"id {ref.repo_id}"))
        lookups.append((f"/projects/{quote(ref.path, safe='')}", f"path {ref.path}"))

        def found(body: dict, how: str) -> tuple[RepoStatus, str]:
            full = body.get("path_with_namespace", "")
            pending = body.get("marked_for_deletion_at") or body.get("marked_for_deletion_on")
            if pending:  # GitLab delayed deletion: project is gone for users and can still be restored
                return RepoStatus.MISSING, f"scheduled for deletion on {pending} (found via {how} as {full})"
            detail = f"found via {how} as {full}"
            if full and full.lower() != ref.path.lower():
                detail += " (renamed/moved)"
            if body.get("archived"):
                detail += " (archived)"
            return RepoStatus.EXISTS, detail

        return self._lookup(ref, lookups, found)


# ---------------------------------------------------------------- reconciliation

@dataclass
class Summary:
    total: int = 0
    not_github: int = 0
    ignored: int = 0
    repos: int = 0
    exists: int = 0
    missing: int = 0
    unknown: int = 0
    newly_flagged: int = 0
    in_grace: int = 0
    recovered: int = 0
    deleted: int = 0
    would_delete: int = 0
    delete_failed: int = 0
    delete_skipped_cap: int = 0
    tag_failed: int = 0


def set_orphan_tag(api: Any, project_id: str, date: Optional[str]) -> None:
    """Add (date) or remove (None) the orphan tag, preserving the project's other tags.

    Uses PATCH of the tags only: the SDK's add/remove_project_single_tag do a full PUT, which
    CxOne rejects for SCM-imported projects ("cannot update repo_url for an imported project").
    """
    from CheckmarxPythonSDK.CxOne.dto import ProjectInput  # lazy: keeps --version/tests light
    tags = dict(api.get_a_project_by_id(project_id).tags or {})
    if date is None:
        tags.pop(ORPHAN_TAG, None)
    else:
        tags[ORPHAN_TAG] = date
    if not api.update_specific_project_fields(project_id, ProjectInput(tags=tags)):
        raise RuntimeError("tag update did not return 204 No Content")


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def reconcile(cfg: Config, projects_api: Any, scms: Any, run_id: str,
              stop: Optional[threading.Event] = None) -> int:
    """projects_api needs: get_all_projects, get_a_project_by_id,
    update_specific_project_fields, delete_a_project (CheckmarxPythonSDK ProjectsAPI)."""
    started = time.time()
    stop = stop or threading.Event()
    log.info(kv("run started", run_id=run_id, version=__version__, dry_run=cfg.dry_run, grace_days=cfg.grace_days,
                max_orphan_percent=cfg.max_orphan_percent, max_deletes_per_run=cfg.max_deletes_per_run,
                state_file=cfg.state_file))
    if cfg.dry_run:
        log.warning("DRY RUN: no tags or deletions will be performed (set DRY_RUN=false or pass --apply)")
    audit = Audit(cfg.audit_file, run_id, cfg.dry_run)

    providers = list(scms) if isinstance(scms, (list, tuple)) else [scms]
    by_name = {c.name: c for c in providers}
    for prov in providers:
        prov.preflight()
    state = load_state(cfg.state_file)
    projects = projects_api.get_all_projects()
    s = Summary(total=len(projects))
    log.info(kv("CxOne projects loaded", count=len(projects)))

    # classify + group by repository (monorepo => several projects share one lookup)
    targets: dict[str, tuple[RepoRef, list]] = {}
    for p in projects:
        if p.tags and IGNORE_TAG in p.tags:
            s.ignored += 1
            log.info(kv("skip: project has ignore tag", project=p.name, id=p.id))
            continue
        ref = None
        reasons = []
        for prov in providers:
            try:
                ref = RepoRef(prov.name, prov.parse(p.repo_url))
                break
            except ValueError as e:
                reasons.append(f"{prov.name}: {e}")
        if ref is None:
            s.not_github += 1
            log.debug(kv("skip: not hosted on a configured SCM", project=p.name, id=p.id, reason="; ".join(reasons)))
            continue
        scm_id = str(p.scm_repo_id or "").strip()
        if scm_id.isdigit():
            ref.repo_id = scm_id
        entry = targets.setdefault(ref.key, (ref, []))
        if not entry[0].repo_id:
            entry[0].repo_id = ref.repo_id
        entry[1].append(p)
    s.repos = len(targets)
    log.info(kv("repositories to check", repos=s.repos, skipped_other_host=s.not_github, skipped_ignored=s.ignored))

    def check(key: str):
        if stop.is_set():
            return key, None
        res = by_name[targets[key][0].provider].check(targets[key][0])
        log.log(logging.DEBUG if res[0] is RepoStatus.EXISTS else logging.INFO,
                kv("repo checked", repo=key, status=res[0].value, detail=res[1]))
        return key, res

    with ThreadPoolExecutor(max_workers=cfg.workers) as pool:
        results = dict(pool.map(check, sorted(targets)))
    if stop.is_set() or any(v is None for v in results.values()):
        log.error("interrupted before all repositories were checked; no changes made")
        return EXIT_ERROR

    # safety brake: mass-orphaning almost always means a bad token / missing permissions
    for prov in providers:
        keys_p = [k for k in targets if targets[k][0].provider == prov.name]
        n_projects = sum(len(targets[k][1]) for k in keys_p)
        missing_projects = sum(len(targets[k][1]) for k in keys_p if results[k][0] is RepoStatus.MISSING)
        if n_projects and missing_projects >= 5:
            pct = missing_projects / n_projects * 100
            if pct > cfg.max_orphan_percent:
                log.error(kv("SAFETY ABORT: too many projects look orphaned (likely a token/permission problem). "
                             "No changes made.", scm=prov.name, missing_projects=missing_projects,
                             scm_projects=n_projects, percent=f"{pct:.1f}", limit_percent=cfg.max_orphan_percent))
                return EXIT_ABORTED

    now = datetime.now(timezone.utc)
    grace = timedelta(days=cfg.grace_days)
    tagging = not cfg.dry_run and cfg.grace_days > 0  # with no grace period the project is deleted at once
    deletes = 0
    to_delete: list = []  # (project, repo key, missing_for, first_missing) - deleted concurrently below
    for key in sorted(targets):
        status, detail = results[key]
        for p in targets[key][1]:
            entry = state.get(p.id)
            if status is RepoStatus.EXISTS:
                s.exists += 1
                if entry:
                    log.info(kv("RECOVERED: repo exists again, clearing orphan flag", project=p.name, id=p.id, repo=key))
                    audit.record("recovered", p.id, p.name, key, detail)
                    if entry.get("tagged") and not cfg.dry_run:
                        try:
                            set_orphan_tag(projects_api, p.id, None)
                        except Exception as e:  # noqa: BLE001 - tag cleanup is best effort
                            log.warning(kv("could not remove orphan tag", project=p.name, err=e))
                    del state[p.id]
                    s.recovered += 1
            elif status is RepoStatus.UNKNOWN:
                s.unknown += 1
                log.warning(kv("repo status unknown, leaving project untouched", project=p.name, id=p.id,
                               repo=key, detail=detail))
            else:  # MISSING
                s.missing += 1
                if entry is None:
                    entry = state[p.id] = {"first_missing": _iso(now), "tagged": False}
                    s.newly_flagged += 1
                    what = "starting grace period" if cfg.grace_days > 0 else "no grace period, deleting"
                    log.warning(kv(f"FLAGGED: repo not found, {what}", project=p.name, id=p.id,
                                   repo=key, grace_days=cfg.grace_days, detail=detail))
                    audit.record("flagged", p.id, p.name, key, detail)
                    if tagging:
                        try:
                            set_orphan_tag(projects_api, p.id, now.strftime("%Y-%m-%d"))
                            entry["tagged"] = True
                        except Exception as e:  # noqa: BLE001
                            s.tag_failed += 1
                            log.warning(kv("could not tag project (state file still tracks it)",
                                           project=p.name, err=e))
                elif not entry.get("tagged") and tagging:  # retry a tag that failed earlier
                    try:
                        set_orphan_tag(projects_api, p.id, entry["first_missing"][:10])
                        entry["tagged"] = True
                        log.info(kv("orphan tag applied on retry", project=p.name, id=p.id))
                    except Exception as e:  # noqa: BLE001
                        s.tag_failed += 1
                        log.warning(kv("could not tag project", project=p.name, err=e))
                entry.update(project_name=p.name, repo=key, last_checked=_iso(now))
                first = datetime.fromisoformat(entry["first_missing"])
                age = now - first
                if age < grace:
                    s.in_grace += 1
                    log.info(kv("in grace period", project=p.name, id=p.id, repo=key,
                                missing_for=str(age).split(".")[0], deletes_after=_iso(first + grace)))
                    continue
                if deletes >= cfg.max_deletes_per_run:
                    s.delete_skipped_cap += 1
                    log.warning(kv("delete skipped: MAX_DELETES_PER_RUN reached, will retry next run",
                                   project=p.name, id=p.id))
                    continue
                if cfg.dry_run:
                    s.would_delete += 1
                    deletes += 1
                    log.warning(kv("DRY RUN: would DELETE project", project=p.name, id=p.id, repo=key,
                                   missing_for=str(age).split(".")[0]))
                    audit.record("would_delete", p.id, p.name, key, "grace period elapsed")
                    continue
                deletes += 1
                to_delete.append((p, key, str(age).split(".")[0], entry["first_missing"]))

    def delete_one(item):
        p = item[0]
        try:
            if not projects_api.delete_a_project(p.id):
                raise RuntimeError("API did not return 204 No Content")
            return item, None
        except Exception as e:  # noqa: BLE001
            return item, e

    if to_delete:
        log.info(kv("deleting projects", count=len(to_delete), workers=cfg.delete_workers))
        with ThreadPoolExecutor(max_workers=cfg.delete_workers) as pool:
            outcomes = list(pool.map(delete_one, to_delete))
        for (p, key, missing_for, first_missing), err in outcomes:
            if err is not None:
                s.delete_failed += 1
                log.error(kv("DELETE FAILED", project=p.name, id=p.id, repo=key, err=err))
                audit.record("delete_failed", p.id, p.name, key, str(err))
            else:
                s.deleted += 1
                log.warning(kv("DELETED project", project=p.name, id=p.id, repo=key, missing_for=missing_for))
                audit.record("deleted", p.id, p.name, key, f"repo missing since {first_missing}")
                del state[p.id]

    live_ids = {p.id for p in projects}
    for pid in [i for i in state if i not in live_ids]:
        log.info(kv("project no longer in CxOne, dropping from state", id=pid))
        del state[pid]
    save_state(cfg.state_file, state)

    log.info(kv("run finished", run_id=run_id, duration_s=f"{time.time() - started:.1f}",
                projects_total=s.total, skipped_other_host=s.not_github, skipped_ignored=s.ignored,
                repos_checked=s.repos, exists=s.exists, missing=s.missing, unknown=s.unknown,
                newly_flagged=s.newly_flagged, in_grace=s.in_grace, recovered=s.recovered, deleted=s.deleted,
                would_delete=s.would_delete, delete_failed=s.delete_failed,
                delete_skipped_cap=s.delete_skipped_cap, tag_failed=s.tag_failed, dry_run=cfg.dry_run))
    return EXIT_ERROR if s.delete_failed else EXIT_OK


# ---------------------------------------------------------------- entry point

def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Delete CxOne projects whose GitHub repo no longer exists.")
    ap.add_argument("--env-file", help="KEY=VALUE configuration file (real env vars take precedence)")
    ap.add_argument("--apply", action="store_true", help="actually tag/delete (default is dry-run)")
    ap.add_argument("--version", action="store_true")
    args, _ = ap.parse_known_args(argv)
    if args.version:
        print(__version__)
        return EXIT_OK
    try:
        if args.env_file:
            load_env_file(args.env_file)
        cfg = Config.from_env(apply=args.apply)
        setup_logging(cfg)
    except (ValueError, OSError) as e:
        print(f"configuration error: {e}", file=sys.stderr)
        return EXIT_ERROR

    try:
        lock = RunLock(cfg.lock_file).__enter__()
    except LockedError as e:
        log.warning(kv("skipping run", reason=e))
        return EXIT_LOCKED

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        # imported late so --version/--help work without SDK config and so the
        # SDK reads the env vars loaded from --env-file
        from CheckmarxPythonSDK.CxOne.projectsAPI import ProjectsAPI
        scms: list = []
        if cfg.github_token:
            scms.append(GitHubClient(cfg))
        if cfg.gitlab_url:
            scms.append(GitLabClient(cfg))
        return reconcile(cfg, ProjectsAPI(), scms, run_id, stop)
    except Exception as e:  # noqa: BLE001
        log.error(kv("run failed", run_id=run_id, err=repr(e)), exc_info=True)
        return EXIT_ERROR
    finally:
        lock.__exit__()


if __name__ == "__main__":
    sys.exit(main())
