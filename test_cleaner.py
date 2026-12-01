import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import httpx
import pytest

import cxone_orphan_cleaner as c


def proj(pid, repo_url, scm=None, tags=None):
    return NS(id=pid, name=f"proj-{pid}", repo_url=repo_url, scm_repo_id=scm, repo_id=None, tags=tags)


class FakeCx:
    def __init__(self, projects):
        self.projects, self.deleted, self.tagged, self.untagged = projects, [], [], []

    def get_all_projects(self):
        return self.projects

    def get_a_project_by_id(self, pid):
        return NS(tags={"keep": "me", c.ORPHAN_TAG: "old"} if pid == "p1" else {"keep": "me"})

    def update_specific_project_fields(self, pid, project_input):
        assert project_input.tags["keep"] == "me"  # other tags preserved
        (self.tagged if c.ORPHAN_TAG in project_input.tags else self.untagged).append(pid)
        return True

    def delete_a_project(self, pid):
        self.deleted.append(pid)
        return True


def make_gh(cfg, routes):
    return c.GitHubClient(cfg, transport=httpx.MockTransport(lambda r: routes.get(r.url.path, httpx.Response(404))),
                          sleep=lambda s: None)


OK = lambda name="x/y": httpx.Response(200, json={"full_name": name})  # noqa: E731


@pytest.fixture
def cfg(tmp_path):
    return c.Config(github_token="t", dry_run=False, max_orphan_percent=100, workers=2,
                    state_file=str(tmp_path / "state.json"), audit_file=str(tmp_path / "audit.jsonl"),
                    log_file="", lock_file=str(tmp_path / "lock"))


ROUTES = {
    "/rate_limit": httpx.Response(200, json={"resources": {"core": {"limit": 5000, "remaining": 4000}}}),
    "/repos/acme/one": OK("acme/one"),
    "/repositories/5": OK("acme/new-name"),
    "/repos/acme/seven": httpx.Response(500),
}

PROJECTS = [
    proj("p1", "https://github.com/acme/one"),
    proj("p2", "https://github.com/acme/two"),                 # missing, fresh
    proj("p3", "https://github.com/acme/three"),               # missing, aged
    proj("p4", "https://gitlab.com/acme/four"),                # not github
    proj("p5", "https://github.com/acme/old-name", scm="5"),   # renamed, found by id
    proj("p6", "https://github.com/acme/six", tags={c.IGNORE_TAG: ""}),
    proj("p7", "https://github.com/acme/seven"),               # GitHub 500 -> unknown
]


def aged_state(pid, days):
    return {pid: {"first_missing": (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(), "tagged": True}}


def test_parse_url():
    ok = {"https://github.com/acme/app": ("acme", "app"), "https://github.com/acme/app.git": ("acme", "app"),
          "git@github.com:acme/app.git": ("acme", "app"), "ssh://git@github.com/acme/app.git": ("acme", "app"),
          "https://user@www.github.com/Acme/App/tree/main": ("Acme", "App")}
    for raw, want in ok.items():
        assert c.parse_github_url(raw) == want
    for bad in ["", "https://gitlab.com/a/b", "https://github.com/onlyowner", "nonsense"]:
        with pytest.raises(ValueError):
            c.parse_github_url(bad)


def test_apply_flags_deletes_and_skips(cfg):
    c.save_state(cfg.state_file, aged_state("p3", 20))
    cx = FakeCx(PROJECTS)
    assert c.reconcile(cfg, cx, make_gh(cfg, ROUTES), "t") == c.EXIT_OK
    assert cx.deleted == ["p3"]
    assert cx.tagged == ["p2"]
    state = c.load_state(cfg.state_file)
    assert set(state) == {"p2"}  # p1,p5 exist; p7 unknown not flagged; p3 deleted


def test_dry_run_changes_nothing(cfg):
    cfg.dry_run = True
    c.save_state(cfg.state_file, aged_state("p3", 20))
    cx = FakeCx(PROJECTS)
    assert c.reconcile(cfg, cx, make_gh(cfg, ROUTES), "t") == c.EXIT_OK
    assert cx.deleted == [] and cx.tagged == []


def test_recovery_clears_state_and_tag(cfg):
    c.save_state(cfg.state_file, aged_state("p1", 30))
    cx = FakeCx(PROJECTS)
    c.reconcile(cfg, cx, make_gh(cfg, ROUTES), "t")
    assert "p1" not in c.load_state(cfg.state_file)
    assert cx.untagged == ["p1"] and "p1" not in cx.deleted


def test_safety_abort(cfg):
    cfg.max_orphan_percent = 10
    projects = [proj(f"x{i}", f"https://github.com/acme/gone{i}") for i in range(6)]
    cx = FakeCx(projects)
    assert c.reconcile(cfg, cx, make_gh(cfg, {"/rate_limit": ROUTES["/rate_limit"]}), "t") == c.EXIT_ABORTED
    assert cx.deleted == [] and cx.tagged == []


def test_delete_cap(cfg):
    cfg.max_deletes_per_run = 1
    projects = [proj(f"x{i}", f"https://github.com/acme/gone{i}") for i in range(3)]
    c.save_state(cfg.state_file, {p.id: aged_state(p.id, 20)[p.id] for p in projects})
    cx = FakeCx(projects)
    c.reconcile(cfg, cx, make_gh(cfg, {"/rate_limit": ROUTES["/rate_limit"]}), "t")
    assert len(cx.deleted) == 1


def test_rate_limit_waits_then_succeeds(cfg):
    calls, waits = [], []

    def handler(req):
        if req.url.path == "/repos/acme/one" and not calls:
            calls.append(1)
            return httpx.Response(403, headers={"Retry-After": "7"})
        return OK("acme/one")

    gh = c.GitHubClient(cfg, transport=httpx.MockTransport(handler), sleep=waits.append)
    assert gh.check(c.RepoRef("acme", "one"))[0] is c.RepoStatus.EXISTS
    assert waits == [7.0]


def test_lock_blocks_second_run(tmp_path):
    path = str(tmp_path / "l")
    with c.RunLock(path):
        with pytest.raises(c.LockedError):
            c.RunLock(path).__enter__()
    with c.RunLock(path):  # released
        pass


def test_concurrent_delete_reports_failures_and_keeps_state(cfg):
    projects = [proj(f"x{i}", f"https://github.com/acme/gone{i}") for i in range(4)]
    c.save_state(cfg.state_file, {p.id: aged_state(p.id, 20)[p.id] for p in projects})
    cx = FakeCx(projects)
    orig = cx.delete_a_project
    cx.delete_a_project = lambda pid: (_ for _ in ()).throw(RuntimeError("boom")) if pid == "x2" else orig(pid)
    assert c.reconcile(cfg, cx, make_gh(cfg, {"/rate_limit": ROUTES["/rate_limit"]}), "t") == c.EXIT_ERROR
    assert sorted(cx.deleted) == ["x0", "x1", "x3"]
    assert set(c.load_state(cfg.state_file)) == {"x2"}  # failed one retried next run
