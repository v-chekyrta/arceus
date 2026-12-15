"""The branch a ticket's work starts from and merges into, picked by its tags (code_host.branch_tags)."""

from __future__ import annotations

import subprocess

import pytest

from .conftest import example_raw
from .harness import git, World

BRANCH = "agent/ACME-1-fix-login-page"


@pytest.fixture
def w(tmp_path, secrets):
    with World(tmp_path, secrets, settings={"code_host": {"branch_tags": {"lab": "lab", "next": "develop"}}}) as world:
        yield world


def add_lab(w: World, repo: str = "acme-platform") -> str:
    """A `lab` branch one commit ahead of main in the repository's origin; returns that commit."""
    seed = w.tmp / f"lab-{repo}"
    subprocess.run(["git", "clone", "-q", str(w.origins[repo]), str(seed)], check=True)
    git(seed, "checkout", "-q", "-b", "lab")
    (seed / "lab.txt").write_text("lab only\n")
    git(seed, "add", "lab.txt")
    git(seed, "commit", "-q", "-m", "lab work")
    git(seed, "push", "-q", "origin", "lab")
    return git(seed, "rev-parse", "HEAD")


def take_tagged(w: World, *tags: str) -> str:
    db_id = w.yt.add_issue(1, ("a1", "j.doe", "+agent"))
    w.yt.issue_tags[db_id].update(tags)
    w.yt.issues[-1]["summary"] = "Fix login page"
    w.tick()
    return db_id


def test_a_tagged_ticket_works_on_its_branch_where_the_repository_has_it(w):
    lab = add_lab(w)
    take_tagged(w, "lab")
    task = w.store.task("ACME-1")
    assert (task.state, task.work_base) == ("dispatched", "lab")
    platform, theme = (w.cfg.paths.workspace / n for n in ("acme-platform", "acme-theme"))
    assert git(platform, "rev-parse", "HEAD") == lab
    assert git(theme, "rev-parse", "HEAD") == git(theme, "rev-parse", "origin/main")  # no lab there
    [claim] = [t for t in w.bot_comments() if "[arceus:claim]" in t]
    assert "starts from `lab`" in claim

    sha = w.agent_commits()
    w.settle("ACME-1", "waiting_review")
    w.tick()
    [mr] = w.gl.mrs
    assert (mr["source_branch"], mr["target_branch"]) == (BRANCH, "lab")
    assert w.remote_branch(BRANCH) == sha

    w.yt.issue_tags["2-1"].discard("lab")  # a tag taken off later does not move work under way
    w.restart()
    assert w.store.task("ACME-1").work_base == "lab"


def test_without_a_branch_tag_the_work_stays_on_the_default_branch(w):
    add_lab(w)
    take_tagged(w)
    assert w.store.task("ACME-1").work_base == ""
    w.agent_commits()
    w.settle("ACME-1", "waiting_review")
    w.tick()
    assert w.gl.mrs[0]["target_branch"] == "main"


def test_tags_that_name_different_branches_leave_the_choice_to_people(w):
    take_tagged(w, "lab", "next")
    assert w.store.task("ACME-1") is None and not w.calls("dispatch")
    [said] = w.yt.comments["2-1"]
    assert "`lab` → `lab`" in said["text"] and "`next` → `develop`" in said["text"]
    assert w.events_named("task_not_taken")[0]["reason"].endswith("lab, next")
    w.tick()
    assert len(w.yt.comments["2-1"]) == 1


def test_branch_tags_are_checked_when_the_config_is_read():
    from arceus_runner.config import Config
    for bad in ({"lab": "has space"}, {"lab": "-x"}, {"lab": "a..b"}, {"agent": "lab"}, {"Lab": "a", "lab": "b"}):
        raw = example_raw()
        raw["code_host"]["branch_tags"] = bad
        with pytest.raises(ValueError):
            Config.model_validate(raw)
    raw = example_raw()
    raw["code_host"].update(base_branch="lab", branch_tags={"release": "main"})
    host = Config.model_validate(raw).code_host
    assert host.work_base({"bug"}) == ("lab", [])
    assert host.work_base({"Release"}) == ("main", [])
