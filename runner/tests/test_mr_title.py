"""An MR's title (code_host.mr_title): made from the template once, when the runner opens the MR, so a title a person
changed stays; {commit_subject} is the subject of a commit the MR brings in, against fake trackers and real git."""

from __future__ import annotations

from pathlib import Path

import pytest

from arceus_runner.config import MR_TITLE_FIELDS
from arceus_runner.gitops import Git, GitError
from arceus_runner.publish import subject_for_title

from .harness import git, take, World
from .test_review import close, fix_and_settle, later, published, sends


@pytest.fixture
def w(tmp_path, secrets):
    """A World whose MRs are titled after a commit, as a project whose CI checks MR titles sets it."""
    with World(tmp_path, secrets, settings={"code_host": {"mr_title": "{commit_subject}"}}) as world:
        yield world


@pytest.fixture
def plain(tmp_path, secrets):
    """A World of the example config: MRs titled with the ticket's key and summary."""
    with World(tmp_path, secrets) as world:
        yield world


def commit_with(repo: Path, *subjects: str) -> str:
    """A commit with each subject, oldest first, each adding a line to changes.txt; the last one's sha."""
    for subject in subjects:
        with (repo / "changes.txt").open("a") as f:
            f.write(subject + "\n")
        git(repo, "add", "changes.txt")
        git(repo, "commit", "-q", "-m", subject)
    return git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("name", MR_TITLE_FIELDS)
def test_every_placeholder_the_config_allows_is_filled_in_when_an_mr_is_opened(tmp_path, secrets, name):
    """A placeholder the config accepts but publishing does not fill in would fail every MR the runner opens."""
    filled = {"key": "ACME-1", "summary": "Fix login page", "commit_subject": "add feature.txt"}
    with World(tmp_path, secrets, settings={"code_host": {"mr_title": f"{{{name}}}"}}) as world:
        published(world)
        [mr] = world.gl.mrs
        assert mr["title"] == filled[name]


@pytest.mark.parametrize("subjects, title", [
    (["test: cover a wrong password", "fix: keep the login page"], "fix: keep the login page"),
    (["docs: say what a wrong password does", "fix: keep the login page"], "fix: keep the login page"),
    (["fix: keep the login page", "feat: remember the user"], "fix: keep the login page"),
    (["docs: say what happens", "test: cover it", "chore: tidy", "style: wrap", "ci: lint", "build: bump"],
     "docs: say what happens"),
    (["test(login): cover it", "fix(auth): keep the session"], "fix(auth): keep the session"),
    (["ci!: drop node 18", "feat!: a new login page"], "feat!: a new login page"),
    (["build(deps)!: bump django", "feat(api)!: a new login api"], "feat(api)!: a new login api"),
    (["Docs: say what happens", "CHORE: tidy", "Fix: keep the login page"], "Fix: keep the login page"),
    (["test: cover it", "Keep the login page after a wrong password"], "Keep the login page after a wrong password"),
    (["tests: cover it", "fix: keep the login page"], "tests: cover it"),
    (["chore:tidy", "fix: keep the login page"], "chore:tidy"),
    ([], None),
])
def test_the_title_takes_the_oldest_commit_whose_type_is_not_a_service_one(subjects, title):
    """test, chore, style, ci, build and docs say nothing of what an MR is for; the type is read in any case, with a
    scope and a `!`. A subject not in Conventional Commits form (no type, an unknown one, no space after the colon)
    has no service type, so it may be the title. Only service types: the oldest."""
    assert subject_for_title(subjects) == title


def test_with_the_commit_subject_template_a_new_mr_is_titled_after_the_branchs_commit(w):
    """A project whose CI checks MR titles against Conventional Commits: the MR carries the agent's commit subject,
    not the ticket's key and summary."""
    take(w)
    commit_with(w.repo, "fix: [ACME-1] keep the login page after a wrong password")
    w.settle("ACME-1", "waiting_review")
    w.tick()
    [mr] = w.gl.mrs
    assert mr["title"] == "fix: [ACME-1] keep the login page after a wrong password"


def test_the_title_passes_over_service_commits_and_merges_the_mr_brings_in(w):
    take(w)
    branch = w.store.task("ACME-1").branch
    commit_with(w.repo, "test: cover a wrong password")
    git(w.repo, "switch", "-q", "-c", "side")
    commit_with(w.repo, "chore: tidy the login form")
    git(w.repo, "switch", "-q", branch)
    git(w.repo, "merge", "-q", "--no-ff", "-m", "Merge branch 'side'", "side")  # no type: a title, were it read
    commit_with(w.repo, "fix: keep the login page after a wrong password", "docs: say what a wrong password does")
    w.settle("ACME-1", "waiting_review")
    w.tick()
    [mr] = w.gl.mrs
    assert mr["title"] == "fix: keep the login page after a wrong password"


def test_a_branch_that_brings_in_only_a_merge_is_titled_with_the_tickets_summary(w):
    """The agent merged what a person had put on main meanwhile and made its change in the merge commit: the MR brings
    in no commit but that merge, so the ticket's summary stands in for {commit_subject}."""
    take(w)
    branch = w.store.task("ACME-1").branch
    git(w.repo, "switch", "-q", "-c", "side")
    commit_with(w.repo, "chore: tidy the login form")
    git(w.repo, "push", "-q", "origin", "side:main")
    git(w.repo, "switch", "-q", branch)
    git(w.repo, "merge", "-q", "--no-ff", "--no-commit", "side")
    (w.repo / "login.txt").write_text("kept after a wrong password\n")
    git(w.repo, "add", "login.txt")
    git(w.repo, "commit", "-q", "-m", "fix: keep the login page, merged with main")
    w.settle("ACME-1", "waiting_review")
    w.tick()
    [mr] = w.gl.mrs
    assert mr["title"] == "Fix login page"


def test_a_commit_subject_that_is_not_utf8_is_read_with_its_bad_bytes_replaced(tmp_path):
    """A message in another encoding, not marked so, still gives a subject: a decoding error would stop every tick.
    `git commit` would read such bytes as Latin-1 and store UTF-8, so the commit is written as a tool other than git
    may write it."""
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    head = f"tree {git(repo, 'rev-parse', 'main^{tree}')}\nparent {git(repo, 'rev-parse', 'main')}\n" \
           "author t <t@t> 0 +0000\ncommitter t <t@t> 0 +0000\n\n"
    (tmp_path / "commit").write_bytes(head.encode() + "fix: keep the café page\n".encode("latin-1"))
    sha = git(repo, "hash-object", "-t", "commit", "-w", str(tmp_path / "commit"))
    assert Git(None, "t", "t@t").commit_subjects(repo, "main", sha) == ["fix: keep the caf� page"]


def test_each_repository_of_the_task_titles_its_mr_after_its_own_commits(w):
    take(w)
    commit_with(w.repo, "fix: keep the login page after a wrong password")
    commit_with(w.cfg.paths.workspace / "acme-theme", "docs: list the colours", "feat(theme): a dark theme")
    w.settle("ACME-1", "waiting_review")
    w.tick()
    assert {m["project_id"]: m["title"] for m in w.gl.mrs} == {
        0: "fix: keep the login page after a wrong password", 1: "feat(theme): a dark theme"}


def test_a_title_a_person_changed_stays_after_the_next_round(w, monkeypatch):
    """The title is given when the MR is opened and never again: a later round rewrites only the description, and
    does not read the commits for a title."""
    reads = []
    real = Git.commit_subjects
    monkeypatch.setattr(Git, "commit_subjects", lambda self, *a: reads.append(a) or real(self, *a))
    published(w)
    [mr] = w.gl.mrs
    assert mr["title"] == "add feature.txt" and len(reads) == 1
    mr["title"] = "fix: renamed by a person"
    w.gl.note(1, "reviewer", "@acme-agent-bot Please rename this function", path="app/login.py", line=12)
    w.tick()
    later(w)
    assert len(sends(w)) == 1
    fix_and_settle(w)
    assert w.store.task("ACME-1").state == "code_review" and "Renamed as asked" in mr["description"]
    assert w.gl.mrs == [mr] and mr["title"] == "fix: renamed by a person" and len(reads) == 1


def test_a_new_mr_after_a_person_closed_the_last_one_is_titled_after_its_own_commits(w):
    """A person closed the only MR and asked for more with /continue: the new MR next to the closed one gets its title
    from the template too, from the commits it brings in now."""
    take(w)
    commit_with(w.repo, "test: cover a wrong password")
    w.settle("ACME-1", "waiting_review")
    w.tick()
    [first] = w.gl.mrs
    assert first["title"] == "test: cover a wrong password"  # only a service commit: that one
    close(w, 0)
    w.tick()
    task = w.store.task("ACME-1")
    assert task.state == "stopped"
    w.yt.clock = task.failed_at_ms + 1000
    w.yt.comment("2-1", "j.doe", "/continue Fix the page itself too")
    w.tick()
    w.tick()
    assert w.store.task("ACME-1").state == "dispatched"
    commit_with(w.repo, "fix: keep the login page after a wrong password")
    w.settle("ACME-1", "waiting_review")
    w.tick()
    assert w.store.task("ACME-1").state == "code_review" and len(w.gl.mrs) == 2
    assert (first["state"], first["title"]) == ("closed", "test: cover a wrong password")
    assert w.gl.mrs[1]["title"] == "fix: keep the login page after a wrong password"


def test_commits_that_cannot_be_read_for_the_title_hold_the_mr_until_the_next_tick(w):
    """The title is given once, so a failure reading the commits opens no MR under a stand-in title: the next tick
    opens it, once, with the right one."""
    take(w)
    commit_with(w.repo, "fix: keep the login page after a wrong password")
    w.settle("ACME-1", "waiting_review")

    def broken(self, *a):
        raise GitError("git log: fatal: cannot read the commits")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Git, "commit_subjects", broken)
        w.tick()
    assert w.gl.mrs == [] and w.store.task("ACME-1").state == "publishing"
    assert [e["task_id"] for e in w.events_named("reconcile_failed")] == ["ACME-1"]
    w.tick()
    [mr] = w.gl.mrs
    assert mr["title"] == "fix: keep the login page after a wrong password"
    assert w.store.task("ACME-1").state == "code_review"


def test_the_commits_are_not_read_for_a_title_that_does_not_name_them(plain, monkeypatch):
    """Without {commit_subject} the title is the ticket's key and summary, as it always was, and no git runs for it."""
    reads = []
    monkeypatch.setattr(Git, "commit_subjects", lambda self, *a: reads.append(a) or [])
    published(plain)
    assert plain.gl.mrs[0]["title"] == "ACME-1: Fix login page" and reads == []


def test_with_mr_draft_a_new_mr_is_opened_as_a_draft(tmp_path, secrets):
    """A project whose people mark an MR ready themselves: GitLab reads the title's marker as the draft flag."""
    with World(tmp_path, secrets, settings={"code_host": {"mr_draft": True}}) as world:
        published(world)
        [mr] = world.gl.mrs
        assert mr["title"] == "Draft: ACME-1: Fix login page"


def test_without_mr_draft_a_new_mr_is_opened_ready(plain):
    published(plain)
    [mr] = plain.gl.mrs
    assert mr["title"] == "ACME-1: Fix login page"
