from __future__ import annotations

from datetime import date

import httpx

from arceus_runner.checks import _guard, check_tracker
from arceus_runner.gitlab import GitLab, GitLabReview, check_gitlab, gitlab_client
from arceus_runner.integrations import build_tracker
from arceus_runner.youtrack import YouTrack, YouTrackWriter, query_value, youtrack_client

from .fakes import FakeGitLab, FakeYouTrack


def yt(cfg, secrets, fake) -> YouTrack:
    return YouTrack(youtrack_client(cfg.tracker, secrets.tracker, cfg.http, transport=httpx.MockTransport(fake)))


def gl(cfg, secrets, fake) -> GitLab:
    return GitLab(gitlab_client(cfg.code_host, secrets.code_host, cfg.http, transport=httpx.MockTransport(fake)))


def check_youtrack(cfg, secrets, fake):
    return check_tracker(cfg, build_tracker(cfg, secrets, transport=httpx.MockTransport(fake)))


def test_more_than_42_issues_are_all_read(cfg, secrets):
    fake = FakeYouTrack()
    for n in range(1, 251):
        fake.add_issue(n, ("a", "j.doe", "+agent"))
    issues = yt(cfg, secrets, fake).queued_issues("ACME", "agent", "State", "To Do")
    assert [i.key for i in issues] == [f"ACME-{n}" for n in range(1, 251)]
    assert len([r for r in fake.requests if r.url.path == "/api/issues"]) == 3
    q = fake.requests[0].url.params["query"]
    assert q == "project: {ACME} tag: {agent} State: {To Do} sort by: created asc"


def test_text_from_youtrack_and_gitlab_comes_in_as_utf8_can_hold_it(cfg, secrets):
    """Half an emoji each service's JSON escapes on its own (a lone surrogate in Python) is U+FFFD in what the clients
    read: a ticket's summary in the queue and in its details, its description and comments, a merge request's
    description and its notes."""
    tracker = FakeYouTrack()
    db_id = tracker.add_issue(1, ("a1", "j.doe", "+agent"))
    tracker.issues[-1].update(summary="Login \ud83d", description="Fix it \ud83d")
    tracker.comment(db_id, "j.doe", "And this \ud83d")
    youtrack = YouTrackWriter(youtrack_client(cfg.tracker, secrets.tracker, cfg.http,
                                              transport=httpx.MockTransport(tracker)))
    [queued] = youtrack.queued_issues("ACME", "agent", "State", "To Do")
    issue = youtrack.issue(db_id)
    [comment] = youtrack.comments(db_id)
    assert (queued.summary, issue.summary, issue.description, comment.text) == (
        "Login \ufffd", "Login \ufffd", "Fix it \ufffd", "And this \ufffd")

    host = FakeGitLab()
    gitlab = GitLabReview(gitlab_client(cfg.code_host, secrets.code_host, cfg.http, transport=httpx.MockTransport(host)))
    mr = gitlab.create_mr(100, source_branch="agent/ACME-1-login", target_branch="main", title="ACME-1: Login",
                          description="Done", label="agent")
    host.mr(mr.iid)["description"] = "Done, and a person's word \ud83d"
    host.note(mr.iid, "reviewer", "@acme-agent-bot Rename it \ud83d")
    [note] = gitlab.notes(100, mr.iid, mr.url)
    assert (gitlab.description(100, mr.iid), note.body) == (
        "Done, and a person's word \ufffd", "@acme-agent-bot Rename it \ufffd")


def test_gitlab_says_which_notes_are_in_a_thread_people_can_resolve(cfg, secrets):
    """A comment on the diff and a thread started without one can be resolved, a plain comment ("LGTM") cannot; a
    note GitLab says nothing about counts as one that cannot, so it is never taken for a thread left open."""
    host = FakeGitLab()
    gitlab = GitLabReview(gitlab_client(cfg.code_host, secrets.code_host, cfg.http, transport=httpx.MockTransport(host)))
    mr = gitlab.create_mr(100, source_branch="agent/ACME-1-login", target_branch="main", title="ACME-1: Login",
                          description="Done", label="agent")
    diff = host.note(mr.iid, "reviewer", "Rename it", path="app/login.py", line=12)
    host.note(mr.iid, "reviewer", "Should we log it?", resolvable=True)
    host.note(mr.iid, "reviewer", "LGTM")
    host.note(mr.iid, "reviewer", "From a GitLab that does not say")
    discussions = host.discussions[mr.iid]
    discussions[0]["notes"][0]["resolved"] = True
    del discussions[3]["notes"][0]["resolvable"]
    assert [(n.body, n.resolvable, n.resolved) for n in gitlab.notes(100, mr.iid, mr.url)] == [
        ("Rename it", True, True), ("Should we log it?", True, False), ("LGTM", False, False),
        ("From a GitLab that does not say", False, False)]
    assert [(n.resolvable, n.resolved) for n in gitlab.thread(100, mr.iid, mr.url, diff)] == [(True, True)]


def test_query_value_refuses_braces():
    assert query_value("In Progress") == "{In Progress}"
    try:
        query_value("a}b")
    except ValueError:
        pass
    else:
        raise AssertionError


def test_tag_setter_follows_cursor_and_last_setter_wins(cfg, secrets):
    fake = FakeYouTrack()
    events = [(f"x{i}", "noise", "+other") for i in range(150)]
    events += [("a1", "j.doe", "+agent"), ("a2", "j.doe", "-agent"), ("a3", "mallory", "+agent")]
    db_id = fake.add_issue(1, *events)
    setter = yt(cfg, secrets, fake).tag_setter(db_id, "agent")
    assert (setter.activity_id, setter.author) == ("a3", "mallory")
    assert len([r for r in fake.requests if r.url.path.endswith("activitiesPage")]) == 2


def test_tag_removed_last_means_no_setter(cfg, secrets):
    fake = FakeYouTrack()
    db_id = fake.add_issue(1, ("a1", "j.doe", "+agent"), ("a2", "a.smith", "-agent"))
    assert yt(cfg, secrets, fake).tag_setter(db_id, "agent") is None


def test_youtrack_check_reports_each_mistake_separately(cfg, secrets):
    fake = FakeYouTrack()
    fake.states = ["Open", "In Progress", "Code Review"]  # queued state "To Do" is missing
    fake.tags.discard("agent-failed")
    fake.users.discard("a.smith")
    results = {c.name: c for c in check_youtrack(cfg, secrets, fake)}
    failed = sorted(n for n, c in results.items() if c.status == "fail")
    assert failed == [
        "security.reviewers.a.smith",  # a reviewer must be a real user too
        "tracker.allowed_users.a.smith",
        "youtrack.states.queued",
        "youtrack.tags.failed",
    ]
    assert "available: Open, In Progress, Code Review" in results["youtrack.states.queued"].detail
    # The default merged state is only a guess at the board: missing, it warns and names the setting.
    assert results["youtrack.states.merged"].status == "warn"
    assert "tracker.states.merged" in results["youtrack.states.merged"].detail


def test_a_merged_state_set_in_the_config_must_exist(cfg, secrets):
    states = type(cfg.tracker.states).model_validate(cfg.tracker.states.model_dump() | {"merged": "QA"})
    cfg = cfg.model_copy(update={"tracker": cfg.tracker.model_copy(update={"states": states})})
    results = {c.name: c for c in check_youtrack(cfg, secrets, FakeYouTrack())}
    assert results["youtrack.states.merged"].status == "fail"


def test_tags_on_that_youtrack_does_not_have_warn_by_name(cfg, secrets):
    tags_on = type(cfg.tracker.tags_on).model_validate({"merged": {"add": ["ready for dev", "qa"]},
                                                        "answered": {"add": ["qa"]}})
    cfg = cfg.model_copy(update={"tracker": cfg.tracker.model_copy(update={"tags_on": tags_on})})
    fake = FakeYouTrack()
    fake.tags.add("qa")
    results = {c.name: c for c in check_youtrack(cfg, secrets, fake)}
    assert results["youtrack.tags_on.merged"].status == "warn"
    assert "'ready for dev'" in results["youtrack.tags_on.merged"].detail
    assert "'qa'" not in results["youtrack.tags_on.merged"].detail
    assert (results["youtrack.tags_on.answered"].status, results["youtrack.tags_on.answered"].detail) == ("ok", "qa")


def test_no_tags_on_no_check(cfg, secrets):
    assert not [c for c in check_youtrack(cfg, secrets, FakeYouTrack()) if c.name.startswith("youtrack.tags_on")]


def test_youtrack_check_finds_the_link_types_dependencies_and_subtasks_are_read_by_in_one_read(cfg, secrets):
    fake = FakeYouTrack()
    results = {c.name: c for c in check_youtrack(cfg, secrets, fake)}
    assert (results["youtrack.links.depend"].status, results["youtrack.links.depend"].detail) == ("ok", "Depend")
    assert (results["youtrack.links.subtask"].status, results["youtrack.links.subtask"].detail) == ("ok", "Subtask")
    [asked] = [r for r in fake.requests if r.url.path == "/api/issueLinkTypes"]
    assert asked.url.params["fields"] == "name,directed"


def test_youtrack_check_warns_without_a_depend_link_type(cfg, secrets):
    """The runner works without it, so it is a warning, and it says what is lost."""
    fake = FakeYouTrack()
    fake.link_types.pop("Depend")
    results = {c.name: c for c in check_youtrack(cfg, secrets, fake)}
    found = results["youtrack.links.depend"]
    assert found.status == "warn"
    assert "no link type 'Depend'" in found.detail and "dependencies between tickets are not read" in found.detail
    assert "Link types: Duplicate, Relates, Subtask" in found.detail
    assert results["youtrack.links.subtask"].status == "ok"
    assert not [n for n, c in results.items() if c.status == "fail"]


def test_youtrack_check_warns_without_a_subtask_link_type(cfg, secrets):
    """A feature's subtasks are not read then: one the agent built through them is ready only once resolved. Only a
    warning, and Depend is still read."""
    fake = FakeYouTrack()
    fake.link_types.pop("Subtask")
    results = {c.name: c for c in check_youtrack(cfg, secrets, fake)}
    found = results["youtrack.links.subtask"]
    assert found.status == "warn"
    assert "no link type 'Subtask'" in found.detail and "a feature's subtasks are not read" in found.detail
    assert "counts as ready only once it is resolved" in found.detail
    assert "Link types: Depend, Duplicate, Relates" in found.detail
    assert results["youtrack.links.depend"].status == "ok"
    assert not [n for n, c in results.items() if c.status == "fail"]


def test_youtrack_check_warns_when_subtask_is_not_directed(cfg, secrets):
    fake = FakeYouTrack()
    fake.link_types["Subtask"] = False
    results = {c.name: c for c in check_youtrack(cfg, secrets, fake)}
    found = results["youtrack.links.subtask"]
    assert found.status == "warn"
    assert "is not directed" in found.detail and "a feature's subtasks are not read" in found.detail
    assert results["youtrack.links.depend"].status == "ok"


def test_youtrack_check_warns_when_depend_is_not_directed(cfg, secrets):
    """An undirected Depend does not say which ticket waits for which."""
    fake = FakeYouTrack()
    fake.link_types["Depend"] = False
    found = {c.name: c for c in check_youtrack(cfg, secrets, fake)}["youtrack.links.depend"]
    assert found.status == "warn"
    assert "is not directed" in found.detail and "dependencies between tickets are not read" in found.detail


def test_youtrack_check_warns_when_the_link_types_cannot_be_read_and_the_other_checks_stand(cfg, secrets):
    """One failed read warns on both link types, each saying what is not known."""
    fake = FakeYouTrack()
    fake.fail["/api/issueLinkTypes"] = 404
    results = {c.name: c for c in check_youtrack(cfg, secrets, fake)}
    depend, subtask = results["youtrack.links.depend"], results["youtrack.links.subtask"]
    assert depend.status == subtask.status == "warn"
    assert "cannot read the link types" in depend.detail and "whether dependencies between tickets" in depend.detail
    assert "cannot read the link types" in subtask.detail and "whether a feature's subtasks" in subtask.detail
    assert secrets.tracker not in depend.detail + subtask.detail  # the fake echoes the Authorization header
    assert len([r for r in fake.requests if r.url.path == "/api/issueLinkTypes"]) == 1
    assert results["youtrack.tags.queue"].status == "ok" and "tracker.allowed_users.j.doe" in results
    assert not [n for n, c in results.items() if c.status == "fail"]


def test_youtrack_check_wrong_bot(cfg, secrets):
    results = {c.name: c for c in check_youtrack(cfg, secrets, FakeYouTrack(login="someone"))}
    assert results["youtrack.bot_user"].status == "fail"
    assert "token belongs to 'someone'" in results["youtrack.bot_user"].detail


def test_youtrack_check_auth_failure(cfg, secrets):
    fake = FakeYouTrack()
    fake.fail["/api/users/me"] = 401
    [c] = check_youtrack(cfg, secrets, fake)
    assert (c.name, c.status) == ("youtrack.auth", "fail")
    assert secrets.tracker not in c.detail


def test_gitlab_check(cfg, secrets):
    fake = FakeGitLab()
    fake.repos = ["acme-theme", "acme-infra"]
    fake.token = {"scopes": ["read_api"], "expires_at": "2026-10-30"}
    results = {c.name: c for c in check_gitlab(cfg.code_host, gl(cfg, secrets, fake), 14, today=date(2026, 10, 23))}
    assert results["gitlab.bot_user"].status == "ok"
    assert "gitlab.default_repo" not in results
    assert results["gitlab.token_scopes"].status == "fail"
    assert (results["gitlab.token_expiry"].status, results["gitlab.token_expiry"].detail) == (
        "warn", "expires 2026-10-30 (7 days)")


def test_gitlab_check_expired_token(cfg, secrets):
    fake = FakeGitLab()
    fake.token = {"scopes": ["api"], "expires_at": "2026-10-01"}
    results = {c.name: c for c in check_gitlab(cfg.code_host, gl(cfg, secrets, fake), 14, today=date(2026, 10, 23))}
    assert results["gitlab.token_expiry"].status == "fail"


def test_error_bodies_are_scrubbed_of_our_tokens(cfg, secrets):
    fake = FakeYouTrack()
    fake.fail["/api/admin/projects"] = 422  # the fake echoes the Authorization header
    [result] = _guard("youtrack", lambda: check_youtrack(cfg, secrets, fake))
    assert (result.name, result.status) == ("youtrack.request", "fail")
    text = result.detail
    assert "HTTP 422" in text and secrets.tracker not in text


def _projects_cfg(cfg, projects):
    from arceus_runner.gitlab import GitLabConfig
    raw = cfg.code_host.model_dump()
    raw.update(group="", projects=projects, exclude_repos=[])
    return GitLabConfig.model_validate(raw)


def test_gitlab_projects_config_takes_one_scope_and_distinct_names(cfg):
    import pytest
    from pydantic import ValidationError
    ok = _projects_cfg(cfg, ["mobile/other/app ", "/backend/api/"])
    assert ok.projects == ["mobile/other/app", "backend/api"] and ok.group == ""
    raw = ok.model_dump()
    for bad in ({"group": "clients/acme"},
                {"projects": []},
                {"projects": ["mobile/app", "web/app"]},
                {"projects": ["app"]}):
        with pytest.raises(ValidationError):
            from arceus_runner.gitlab import GitLabConfig
            GitLabConfig.model_validate({**raw, **bad})


def test_gitlab_projects_check_reads_each_repository(cfg, secrets):
    fake = FakeGitLab()
    fake.token = {"scopes": ["api"], "expires_at": "2027-10-30"}
    fake.projects = {"mobile/other/app": {"id": 5}, "backend/team/api": {"id": 6, "archived": True}}
    g = _projects_cfg(cfg, ["mobile/other/app", "backend/team/api"])
    results = {c.name: c for c in check_gitlab(g, gl(cfg, secrets, fake), 14, today=date(2026, 10, 23))}
    assert results["gitlab.projects"].status == "ok"
    assert results["gitlab.projects"].detail == "2 repositories: mobile/other/app, backend/team/api"
    assert results["gitlab.projects.archived"].status == "warn"
    assert "gitlab.group" not in results

    fake.projects.pop("backend/team/api")
    results = {c.name: c for c in check_gitlab(g, gl(cfg, secrets, fake), 14, today=date(2026, 10, 23))}
    assert results["gitlab.projects.backend/team/api"].status == "fail"
    assert "gitlab.projects" not in results


def test_gitlab_projects_host_lists_them_and_reads_their_merge_request_links(cfg, secrets):
    from arceus_runner.gitlab import GitLabHost
    fake = FakeGitLab()
    fake.projects = {"mobile/other/app": {"id": 5}, "backend/team/api": {"id": 6},
                     "backend/team/old": {"id": 7, "archived": True}}
    g = _projects_cfg(cfg, ["mobile/other/app", "backend/team/api", "backend/team/old"])
    host = GitLabHost(g, gitlab_client(g, secrets.code_host, cfg.http, transport=httpx.MockTransport(fake)),
                      secrets.code_host)
    repos = host.repos()
    assert [(r.id, r.relative_path) for r in repos] == [(5, "app"), (6, "api")]
    assert (host.scope_kind, host.scope) == ("projects", "mobile/other/app, backend/team/api, backend/team/old")
    assert host.mr_link("https://gitlab.example.com/backend/team/api/-/merge_requests/9", repos) == (repos[1], 9)
    assert host.mr_link("https://gitlab.example.com/Mobile/Other/App/merge_requests/3", repos) == (repos[0], 3)
    for other in ("https://gitlab.example.com/elsewhere/api/-/merge_requests/9",
                  "https://gitlab.example.com/backend/team/old/-/merge_requests/1"):
        assert host.mr_link(other, repos) is None, other
