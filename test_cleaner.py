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
    return c.Config(github_token="t", dry_run=False, grace_days=14, max_orphan_percent=100, workers=2,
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


def test_no_grace_period_deletes_immediately_without_tagging(cfg):
    cfg.grace_days = 0
    cx = FakeCx(PROJECTS)
    assert c.reconcile(cfg, cx, make_gh(cfg, ROUTES), "t") == c.EXIT_OK
    assert sorted(cx.deleted) == ["p2", "p3"]  # missing repos go at once; p7 (unknown) is untouched
    assert cx.tagged == []
    assert c.load_state(cfg.state_file) == {}


def test_flagged_log_wording_follows_grace(cfg, caplog):
    import logging
    with caplog.at_level(logging.WARNING):
        c.reconcile(cfg, FakeCx(PROJECTS), make_gh(cfg, ROUTES), "t")
        assert "FLAGGED: repo not found, starting grace period" in caplog.text
        caplog.clear()
        c.save_state(cfg.state_file, {})
        cfg.grace_days = 0
        c.reconcile(cfg, FakeCx(PROJECTS), make_gh(cfg, ROUTES), "t")
        assert "FLAGGED: repo not found, no grace period, deleting" in caplog.text


def test_default_grace_is_zero():
    assert c.Config().grace_days == 0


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
    assert gh.check(c.RepoRef("github", "acme/one"))[0] is c.RepoStatus.EXISTS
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


# ------------------------------------------------------------ GitLab self-hosted

GL_HOST = "gitlab.example.com"


def gl_cfg(cfg):
    cfg.gitlab_url, cfg.gitlab_token = f"https://{GL_HOST}", "glpat"
    return cfg


def make_gl(cfg, handler):
    return c.GitLabClient(gl_cfg(cfg), transport=httpx.MockTransport(handler), sleep=lambda s: None)


def test_parse_gitlab_url():
    p = c.parse_gitlab_url
    assert p("https://gitlab.example.com/grp/proj.git", GL_HOST) == "grp/proj"
    assert p("https://gitlab.example.com/a/b/c/proj", GL_HOST) == "a/b/c/proj"
    assert p("git@gitlab.example.com:a/b/proj.git", GL_HOST) == "a/b/proj"
    assert p("https://gitlab.example.com/a/proj/-/tree/main", GL_HOST) == "a/proj"
    assert p("https://gitlab.example.com/gitlab/a/proj", GL_HOST, "gitlab") == "a/proj"  # served under /gitlab
    for bad in ["https://github.com/a/b", "https://gitlab.example.com/onlyone"]:
        with pytest.raises(ValueError):
            p(bad, GL_HOST)


def test_gitlab_check(cfg):
    seen = []

    def handler(req):
        seen.append(req.url.raw_path.decode())
        path = req.url.raw_path.decode()
        if path == "/api/v4/projects/7":
            return httpx.Response(200, json={"path_with_namespace": "grp/moved"})
        if path == "/api/v4/projects/a%2Fb%2Fproj":
            return httpx.Response(200, json={"path_with_namespace": "a/b/proj"})
        if path == "/api/v4/projects/9":
            return httpx.Response(200, json={"path_with_namespace": "grp/pend", "marked_for_deletion_at": "2026-12-20"})
        if path == "/api/v4/projects/grp%2Fforbidden":
            return httpx.Response(403, json={"message": "403 Forbidden"})
        return httpx.Response(404)

    gl = make_gl(cfg, handler)
    st, d = gl.check(c.RepoRef("gitlab", "grp/old-name", "7"))
    assert st is c.RepoStatus.EXISTS and "renamed/moved" in d
    assert gl.check(c.RepoRef("gitlab", "a/b/proj"))[0] is c.RepoStatus.EXISTS  # nested path is %2F-encoded
    assert "/api/v4/projects/a%2Fb%2Fproj" in seen
    st, d = gl.check(c.RepoRef("gitlab", "grp/pend", "9"))
    assert st is c.RepoStatus.MISSING and "scheduled for deletion" in d
    assert gl.check(c.RepoRef("gitlab", "grp/gone", "5"))[0] is c.RepoStatus.MISSING
    assert gl.check(c.RepoRef("gitlab", "grp/forbidden"))[0] is c.RepoStatus.UNKNOWN


def test_mixed_github_and_gitlab_run(cfg):
    def gl_handler(req):
        path = req.url.raw_path.decode()
        if path == "/api/v4/version":
            return httpx.Response(200, json={"version": "18.7.1"})
        if path in ("/api/v4/projects/1", "/api/v4/projects/grp%2Falive"):
            return httpx.Response(200, json={"path_with_namespace": "grp/alive"})
        return httpx.Response(404)

    projects = [
        proj("g1", "https://github.com/acme/one"),
        proj("l1", f"https://{GL_HOST}/grp/alive", scm="1"),
        proj("l2", f"https://{GL_HOST}/grp/sub/dead", scm="99"),
        proj("o1", "https://bitbucket.org/x/y"),
    ]
    cx = FakeCx(projects)
    c.save_state(cfg.state_file, aged_state("l2", 20))
    assert c.reconcile(cfg, cx, [make_gh(cfg, ROUTES), make_gl(cfg, gl_handler)], "t") == c.EXIT_OK
    assert cx.deleted == ["l2"]


def test_safety_brake_is_per_provider(cfg):
    cfg.max_orphan_percent = 10
    gl_projects = [proj(f"l{i}", f"https://{GL_HOST}/grp/gone{i}") for i in range(6)]
    gh_projects = [proj(f"g{i}", "https://github.com/acme/one") for i in range(1)]

    def gl_handler(req):  # GitLab token broken: everything 404
        return httpx.Response(200, json={"version": "x"}) if req.url.path.endswith("/version") else httpx.Response(404)

    cx = FakeCx(gh_projects + gl_projects)
    assert c.reconcile(cfg, cx, [make_gh(cfg, ROUTES), make_gl(cfg, gl_handler)], "t") == c.EXIT_ABORTED
    assert cx.deleted == [] and cx.tagged == []


def test_config_requires_one_scm(monkeypatch):
    for k in ("GITHUB_TOKEN", "GITLAB_URL", "GITLAB_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"CXONE_SERVER": "s", "CXONE_TENANT_NAME": "t", "CXONE_ACCESS_CONTROL_URL": "a", "CXONE_REFRESH_TOKEN": "r"}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ValueError, match="GITHUB_TOKEN and/or GITLAB"):
        c.Config.from_env()
    monkeypatch.setenv("GITLAB_URL", "https://gl.example.com")
    with pytest.raises(ValueError, match="both GITLAB_URL and GITLAB_TOKEN"):
        c.Config.from_env()
    monkeypatch.setenv("GITLAB_TOKEN", "x")
    assert c.Config.from_env().gitlab_url == "https://gl.example.com"
