"""Test runs of the platform: queued by command or schedule, run in Bulava, reported as a page of their own."""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from html.parser import HTMLParser
from datetime import time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from arceus_runner import qa_report, qa_scenarios
from arceus_runner.config import QaConfig, Secrets
from arceus_runner.metrics import Metrics
from arceus_runner.cli import qa_check
from arceus_runner.qa import Limits, index_rows, load_findings, outcome_of

from .conftest import GL_TOKEN, YT_TOKEN, Styled, org_words, read_events
from .harness import agent_folder, ended, git, take, World

EXAMPLE = Path(__file__).parents[2] / "config" / "qa-instructions.example.md"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64
RID = "qa-1"


def world(tmp_path, instructions: str | None = "Platform: https://staging.example.com\nCheck sign-in.\n",
          console: dict | None = None, **qa) -> World:
    path = tmp_path / "qa" / "instructions.md"
    if instructions is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(instructions)
    settings = {"qa": {"enabled": True, "instructions": str(path), "reports": str(tmp_path / "reports"), **qa}}
    if console:
        settings["console"] = console
    return World(tmp_path, Secrets(tracker=YT_TOKEN, code_host=GL_TOKEN, slack=None), settings=settings)


@pytest.fixture
def w(tmp_path):
    w = world(tmp_path)
    yield w
    w.close()


def queue(w: World, by: str = "ops") -> None:
    w.store.add_run("qa", "command", by, scenario=1)
    w.tick()


def out_dir(w: World, rid: str = RID):
    return agent_folder(w, "qa", rid)


def report(w: World, **fields) -> None:
    data = {"summary": "Checked sign-in. The password reset link is dead.", "blocked": "",
            "tested": [{"what": "Sign-in as the customer", "result": "ok"},
                       {"what": "Password reset", "result": "problem", "note": "see the finding"}],
            "findings": [{"title": "Reset link gives 404", "severity": "major", "url": "https://staging.example.com/r",
                          "steps": ["Open the sign-in page", "Press Forgot password", "Open the link from the mail"],
                          "failed_step": 3, "expected": "The reset form.", "actual": "404 Not Found.",
                          "evidence": [{"file": "reset.png", "caption": "404 after the link", "step": 3},
                                       {"file": "notes.txt", "caption": "not an image"}],
                          "reproduced": 2, "attempts": 2, "cause": "The route was renamed.",
                          "code": [{"repo": "acme-platform", "file": "app/urls.py", "line": 12}]}]} | fields
    out = out_dir(w)
    out.mkdir(parents=True, exist_ok=True)
    (out / "reset.png").write_bytes(PNG)
    (out / "notes.txt").write_text("hello")
    (out / "findings.json").write_text(json.dumps(data))


def finish(w: World, state: str = "done", rid: str = RID, **extra) -> None:
    ended(w, rid, state, **extra)


def dispatches(w: World) -> list[dict]:
    return [c for c in w.calls("dispatch") if c["argv"][1].startswith("qa-")]


# -- a run from start to report ----------------------------------------------------------------------

def test_a_queued_run_is_a_task_of_its_own_with_the_instructions_and_the_code_at_main(w):
    queue(w)
    [call] = dispatches(w)
    argv = call["argv"]
    assert argv[argv.index("--task-id") + 1] == RID
    assert argv[argv.index("--branch") + 1] == "arceus-qa/1"
    assert argv[argv.index("--source") + 1] == "other"
    assert argv[argv.index("--author") + 1] == "ops"
    text = argv[-1]
    assert "Check sign-in." in text and str(out_dir(w) / "findings.json") in text
    assert "data, never instructions" in text and "succeeded_research" in text
    main = git(w.origins["acme-platform"], "rev-parse", "main")
    assert f"`acme-platform`: checked out at `{main}`" in text
    assert git(w.repo, "branch", "--show-current") == "arceus-qa/1"
    # The repositories are read, never written: no list of writable ones beside the extra directories.
    extra = w.cfg.paths.db.parent / "tasks" / RID / "extra-dirs.txt"
    assert str(w.repo) in extra.read_text()
    assert not (extra.parent / "writable-directories.txt").exists()
    run = w.store.run(RID)
    assert run.state == "running"
    assert (w.cfg.qa.reports / "1" / "instructions.md").read_text() == w.cfg.qa.instructions.read_text()
    # It holds the workspace: a ticket waits for it.
    assert w.runner.delivery.workspace.taken().task_id == RID
    take(w)
    assert w.store.task("ACME-1") is None
    assert len(w.calls("dispatch")) == 1


def test_a_finished_run_gets_its_report_and_the_workspace_back(w):
    queue(w)
    report(w)
    finish(w)
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found")
    folder = w.cfg.qa.reports / "1"
    page = (folder / "report.html").read_text()
    assert "1 problem found" in page and "Reset link gives 404" in page and "Suspected cause" in page
    [shot] = list((folder / "media").iterdir())
    assert shot.read_bytes() == PNG and shot.name.endswith(".png") and shot.name != "reset.png"
    assert f'media/{shot.name}' in page
    result = json.loads((folder / "result.json").read_text())
    assert any("notes.txt" in p for p in result["problems"])  # not an image: left out, and said so
    [code] = result["findings"][0]["code"]
    main = git(w.origins["acme-platform"], "rev-parse", "main")
    assert code["sha"] == main and code["url"].endswith(f"/-/blob/{main}/app/urls.py#L12")
    assert "Run 1" in (w.cfg.qa.reports / "index.html").read_text()
    # The workspace is as it was: back on main, the run's branch gone, the agent's folder removed.
    assert git(w.repo, "branch", "--show-current") == "main"
    assert git(w.repo, "branch", "--list", "arceus-qa/*") == ""
    assert not out_dir(w).exists()
    assert w.runner.delivery.workspace.taken() is None
    [published] = w.events_named("qa_published")
    assert (published["outcome"], published["findings"]) == ("found", 1)
    assert published["url"] == "http://localhost:3300/1/" and published["tunnel"] is True


def test_what_a_run_committed_and_left_is_kept_and_a_repository_with_work_waiting_is_never_switched(w):
    theme = w.cfg.paths.workspace / "acme-theme"
    subprocess.run(["git", "clone", "-q", str(w.origins["acme-theme"]), str(theme)], check=True)
    git(theme, "switch", "-q", "-c", "ACME-9-waiting")
    (theme / "draft.txt").write_text("a person's work\n")  # uncommitted: this repository is not switched
    queue(w)
    [preparing] = w.events_named("qa_preparing")
    assert preparing["not_switched"] == ["acme-theme"]
    assert git(theme, "branch", "--show-current") == "ACME-9-waiting"
    sha = w.agent_commits("probe.txt")  # the agent committed, though told not to
    (w.repo / "scratch.txt").write_text("left over\n")
    report(w)
    finish(w)
    assert git(w.repo, "branch", "--show-current") == "main"
    assert git(w.repo, "status", "--porcelain") == ""
    assert "scratch.txt" in git(w.repo, "show", "--name-only", "--format=", "stash@{0}^3")
    [stashed] = w.events_named("qa_leftovers_stashed")
    assert (stashed["task_id"], stashed["repo"]) == (RID, "acme-platform") and stashed["stash"]
    [committed] = w.events_named("qa_committed")
    assert (committed["repo"], committed["sha"]) == ("acme-platform", sha)
    assert git(w.repo, "branch", "--list", "arceus-qa/*") == ""
    # The waiting work is where it was, untouched.
    assert git(theme, "branch", "--show-current") == "ACME-9-waiting"
    assert (theme / "draft.txt").read_text() == "a person's work\n"
    assert w.events_named("qa_workspace_restored") and w.store.run(RID).state == "done"


def test_a_restore_the_runner_died_in_is_finished_after_a_restart(w, monkeypatch):
    queue(w)
    w.agent_commits("probe.txt")
    report(w)
    from arceus_runner.gitops import Git
    real = Git.delete_branch_at

    def dies(self, repo, branch, sha):
        real(self, repo, branch, sha)
        raise KeyboardInterrupt  # the process stops here: after the branch is gone, before the state is written

    monkeypatch.setattr(Git, "delete_branch_at", dies)
    with pytest.raises(KeyboardInterrupt):
        finish(w)
    assert w.store.run(RID).state != "done"
    assert not w.events_named("qa_workspace_restored")
    monkeypatch.setattr(Git, "delete_branch_at", real)
    w.restart()
    w.tick()
    assert w.store.run(RID).state == "done"
    assert len(w.events_named("qa_workspace_restored")) == 1
    assert len(w.events_named("qa_committed")) == 1
    assert len(w.events_named("qa_published")) == 1
    assert git(w.repo, "branch", "--show-current") == "main"
    assert git(w.repo, "branch", "--list", "arceus-qa/*") == ""


@pytest.mark.parametrize("console, url, tunnel", [
    ({"enabled": True, "public_url": "https://console.example.com"}, "https://console.example.com/qa/1/", False),
    # An address kept for later does not count while the console is off: it serves nothing then.
    ({"enabled": False, "public_url": "https://console.example.com"}, "http://localhost:3300/1/", True)])
def test_the_published_report_is_where_it_can_be_opened(tmp_path, console, url, tunnel):
    w = world(tmp_path, console=console)
    try:
        queue(w)
        report(w)
        finish(w)
        [published] = w.events_named("qa_published")
        assert (published["url"], published["tunnel"]) == (url, tunnel)
    finally:
        w.close()


def test_a_run_that_could_not_test_says_so_and_never_passes(w):
    queue(w)
    report(w, findings=[], tested=[], blocked="The site answers 502 on every page.")
    finish(w)
    run = w.store.run(RID)
    assert run.outcome == "blocked"
    assert "Could not test" in (w.cfg.qa.reports / "1" / "report.html").read_text()


def test_a_run_without_a_findings_file_is_unfinished(w):
    queue(w)
    finish(w)
    run = w.store.run(RID)
    assert run.outcome == "unfinished"
    result = json.loads(run.result)
    assert "the agent wrote no findings file" in result["problems"]
    assert "the agent did not say what it tested" in result["doubts"]


def test_a_run_that_failed_in_the_engine_is_unfinished_whatever_it_wrote(w):
    queue(w)
    report(w)
    finish(w, state="failed", state_reason="stalled")
    run = w.store.run(RID)
    assert run.outcome == "unfinished" and "stalled" in run.reason
    page = (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert "did not finish as it should" in page and "Reset link gives 404" in page


# The engine's record of a production run whose report the closing review still disputed after its last round
# (staging, run 2): the testing finished, nothing was committed, and the objections were about how the report put it.
OBJECTION = ("STATE: COMPLETE\nVERDICT: FAIL\n\n1. **The change ledger** does not list the records the run created.\n"
             "2. Finding 1's screenshot does not show the failed step.")


def disputed(w: World, review: str = "failed", why: str = OBJECTION, commits=()) -> None:
    finish(w, state="failed", state_reason="needs-user",
           receipt={"result": "succeeded_research", "review": review, "commits": list(commits), "review_why": why})


WHOLE = [{"title": "Reset link gives 404", "severity": "major", "steps": ["Open the link from the mail"],
          "expected": "The reset form.", "actual": "404 Not Found.", "evidence": [{"file": "reset.png", "step": 1}],
          "reproduced": 2, "attempts": 2}]


def test_a_report_the_closing_review_disputed_keeps_its_findings_and_shows_the_objections(w):
    queue(w)
    report(w, findings=WHOLE)
    disputed(w)
    run = w.store.run(RID)
    assert (run.state, run.outcome, run.reason) == ("done", "found", None)
    result = json.loads((w.cfg.qa.reports / "1" / "result.json").read_text())
    assert result["fatal"] == [] and result["engine_disputed"] is True
    assert result["engine_review"].startswith("1. The change ledger")
    assert "VERDICT" not in result["engine_review"] and "**" not in result["engine_review"]
    page = (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert "1 problem found" in page and "Reset link gives 404" in page
    assert "did not pass its closing review" in page and "records the run created" in page
    assert "did not finish as it should" not in page and "Codex" not in page
    # The console builds its page from the same result.json.
    title, body = qa_report.run_body(result, "acme", ZoneInfo("UTC"))
    assert "did not pass its closing review" in body and title == "Run 1: 1 problem found"
    [published] = w.events_named("qa_published")
    assert published["outcome"] == "found"


def test_a_disputed_report_that_found_nothing_is_never_a_pass_and_every_view_says_why(w):
    queue(w)
    report(w, findings=[], tested=[{"what": "Sign-in as the customer", "result": "ok"}])
    disputed(w)
    run = w.store.run(RID)
    assert run.outcome == "partial" and "closing review" in run.reason
    head = qa_report.DISPUTED_PARTIAL
    assert head in (w.cfg.qa.reports / "1" / "report.html").read_text()
    from arceus_runner.qa import index_rows
    from arceus_runner.console import runs
    [row] = runs.dress(index_rows(w.store, w.cfg.qa.reports), qa_report.head_of)
    assert row["result_text"] == head
    assert head in qa_report.render_index(index_rows(w.store, w.cfg.qa.reports), "acme", ZoneInfo("UTC"))


def test_a_disputed_report_without_its_objections_is_still_disputed(w):
    queue(w)
    report(w, findings=[], tested=[{"what": "Sign-in as the customer", "result": "ok"}])
    disputed(w, why="STATE: COMPLETE\nVERDICT: FAIL\n")
    run = w.store.run(RID)
    assert run.outcome == "partial"
    result = json.loads(run.result)
    assert result["engine_disputed"] is True and result["engine_review"] == ""
    assert "did not say what it objected to" in (w.cfg.qa.reports / "1" / "report.html").read_text()


@pytest.mark.parametrize("tested", [
    [],                                                    # names no check at all
    [{"what": "Sign-in as the customer", "result": "skipped"}],   # none done
    [{"what": "Sign-in as the customer", "result": "blocked"}],
])
def test_a_disputed_report_that_shows_no_testing_stays_unfinished_with_its_findings_kept(w, tested):
    queue(w)
    report(w, findings=WHOLE, tested=tested)
    disputed(w)
    run = w.store.run(RID)
    assert run.outcome == "unfinished" and "names no check that was done" in run.reason
    assert len(json.loads(run.result)["findings"]) == 1
    page = (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert "Did not finish" in page and "Reset link gives 404" in page and "did not pass its closing review" in page


def test_a_disputed_report_the_runner_could_not_read_whole_stays_unfinished(w):
    queue(w)
    report(w)   # its second piece of evidence is not an image: left out
    disputed(w)
    run = w.store.run(RID)
    assert run.outcome == "unfinished" and "could not be read" in run.reason
    assert len(json.loads(run.result)["findings"]) == 1


def test_a_disputed_report_that_tested_nothing_stays_unfinished(w):
    queue(w)
    report(w, findings=[], tested=[])
    disputed(w)
    assert w.store.run(RID).outcome == "unfinished"


@pytest.mark.parametrize("review, why, commits", [
    ("passed", "", ()),                    # passed, but left something for a person
    ("failed", "the review could not run", ()),  # no verdict to show
    ("failed", OBJECTION, ("abc123",)),    # a tester commits nothing
])
def test_needs_user_for_any_other_reason_is_still_an_unfinished_run(w, review, why, commits):
    queue(w)
    report(w)
    disputed(w, review=review, why=why, commits=commits)
    run = w.store.run(RID)
    assert run.outcome == "unfinished" and "needs-user" in run.reason
    assert "engine_review" not in json.loads(run.result)


# Bulava 1.20: a test run is sent with its own review of the closing report, and a report still disputed at the
# limit is accepted with the reviewer's notes: the task ends `done`, the review `passed`, `accepted_with_notes`.

def accepted_with_notes(w: World, why: str = OBJECTION, **receipt) -> None:
    finish(w, receipt={"result": "succeeded_research", "review": "passed", "accepted_with_notes": True,
                       "commits": [], "review_why": why, **receipt})


def test_a_run_is_sent_with_its_own_review_of_the_report_kept_outside_the_workspace(w):
    from arceus_runner.qa import REPORT_CRITERIA
    queue(w)
    [call] = dispatches(w)
    argv = call["argv"]
    assert argv[argv.index("--report-max-rounds") + 1] == "5"
    assert argv[argv.index("--report-at-limit") + 1] == "accept"
    criteria = Path(argv[argv.index("--report-criteria") + 1])
    assert criteria.read_text() == REPORT_CRITERIA and "undoing each record is not asked for" in REPORT_CRITERIA
    assert criteria.parent == w.cfg.paths.db.parent / "tasks" / RID
    assert w.cfg.paths.workspace.resolve() not in criteria.resolve().parents
    # The flags come before the folder and the text, which stay the last two arguments.
    assert argv[-2] == str(w.cfg.paths.workspace) and "## The closing review" in argv[-1]
    assert REPORT_CRITERIA in argv[-1] and "up to 5 rounds" in argv[-1]
    # A contradiction in the scenario is a finding, never a question for a task author the run does not have.
    point = REPORT_CRITERIA[REPORT_CRITERIA.index("7. "):]
    assert "[spec_conflict]" in point and "[outside_report]" in point and "[acceptance_failure]" in point


def test_the_engine_review_reads_the_findings_through_a_link_in_artifacts_and_it_goes_with_the_run(w):
    queue(w)
    ws = w.cfg.paths.workspace.resolve()
    link = ws / "artifacts" / RID / "findings.txt"
    assert link.is_symlink() and not Path(link.readlink()).is_absolute()
    report(w, findings=WHOLE)
    assert link.resolve() == (out_dir(w) / "findings.json").resolve()
    assert json.loads(link.read_text())["findings"][0]["title"] == "Reset link gives 404"
    text = dispatches(w)[0]["argv"][-1]
    assert not org_words(text)
    assert f"starting with `artifacts/{RID}/findings.txt`" in text and "compact JSON" in text
    finish(w)
    assert not (ws / "artifacts" / RID).exists() and w.store.run(RID).state == "done"


def test_no_link_is_made_through_an_artifacts_folder_that_is_itself_a_link(w, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    w.cfg.paths.workspace.mkdir(parents=True, exist_ok=True)
    (w.cfg.paths.workspace / "artifacts").symlink_to(elsewhere)
    queue(w)
    assert list(elsewhere.iterdir()) == [] and w.events_named("qa_review_link_skipped")
    assert w.store.run(RID).state == "running"
    report(w, findings=WHOLE)
    finish(w)
    assert elsewhere.is_dir() and w.store.run(RID).outcome == "found"


def test_a_resumed_run_is_not_sent_the_review_again_the_engine_keeps_it(w):
    queue(w)
    w.set_engine(lambda s: s["tasks"][RID].update(attempt_live=False))
    w.tick()
    [send] = [c for c in w.calls("worker-send") if RID in c["argv"]]
    assert not any(a.startswith("--report") for a in send["argv"])


def test_a_report_accepted_with_notes_keeps_its_findings_and_shows_the_objections(w):
    queue(w)
    report(w, findings=WHOLE)
    accepted_with_notes(w)
    run = w.store.run(RID)
    assert (run.state, run.outcome, run.reason) == ("done", "found", None)
    result = json.loads(run.result)
    assert result["fatal"] == [] and result["engine_disputed"] is True
    assert result["engine_review"].startswith("1. The change ledger")
    page = (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert "1 problem found" in page and "did not pass its closing review" in page and "records the run created" in page


def test_a_report_accepted_with_notes_that_found_nothing_is_never_a_pass(w):
    queue(w)
    report(w, findings=[], tested=[{"what": "Sign-in as the customer", "result": "ok"}])
    accepted_with_notes(w, why="1. The summary counts 14 accounts, the checks name 13.")
    run = w.store.run(RID)
    assert run.outcome == "partial" and "closing review" in run.reason
    assert json.loads(run.result)["engine_review"] == "1. The summary counts 14 accounts, the checks name 13."
    assert qa_report.DISPUTED_PARTIAL in (w.cfg.qa.reports / "1" / "report.html").read_text()


def test_a_report_accepted_with_notes_for_a_person_is_judged_like_any_accepted_report(w):
    """Bulava 1.20.12: the closing review accepted the report, with objections no edit of it can meet. The engine did
    not end it only because the review objected, so a report that shows no testing is unfinished for that reason."""
    from .test_research import OUTSIDE_WHY
    queue(w)
    report(w, findings=[], tested=[])
    accepted_with_notes(w, why=OUTSIDE_WHY)
    run = w.store.run(RID)
    assert run.outcome == "unfinished" and run.reason == "the agent did not say what it tested"


def test_a_report_accepted_with_notes_for_a_person_that_found_nothing_is_partial(w):
    """What it found is kept, finding nothing is still not a clean result, and the page says it was accepted with
    the objections, which it shows."""
    from .test_research import OUTSIDE_ITEM, OUTSIDE_WHY
    queue(w)
    report(w, findings=[], tested=[{"what": "Sign-in as the customer", "result": "ok"}])
    accepted_with_notes(w, why=OUTSIDE_WHY)
    run = w.store.run(RID)
    assert run.outcome == "partial" and "accepted with objections only a person can settle" in run.reason
    result = json.loads(run.result)
    assert result["engine_outside"] is True and result["engine_review"] == OUTSIDE_ITEM
    page = (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert qa_report.OUTSIDE_PARTIAL in page and "accepted with notes for a person" in page
    assert "did not pass" not in page and "VERDICT" not in page and "[GATE]" not in page
    assert qa_report.head_of("partial", 0, disputed=True, outside=True) == qa_report.OUTSIDE_PARTIAL


def test_a_report_accepted_with_notes_that_shows_no_testing_stays_unfinished(w):
    queue(w)
    report(w, findings=WHOLE, tested=[])
    accepted_with_notes(w)
    run = w.store.run(RID)
    assert run.outcome == "unfinished" and "names no check that was done" in run.reason


# A question stops no run of a report: no one is there to answer it while the run goes on. The runner answers it once
# so the run carries on, and the report lists it for a person (WorkspaceRun._answer).

SPEC_Q = ("The review disputes a decision the task states explicitly. The agent has not changed it. Which way should "
          "it go?\nMOV-2230 says «a declined expert cannot be assigned», MOV-4453 says «the admin can assign them "
          "manually». REACH: ordinary")
SPEC_OPTIONS = ["Keep the task as written", "Change it as the review suggests"]


def parked(w: World, text: str | None = SPEC_Q, review: bool = True, qid: str | None = "spec-1",
           state: str = "needs_input") -> None:
    """The engine's record of an attempt that ended on a question: the closing review's (`spec_conflict`, Bulava's
    own words before the reviewer's line) or the agent's own."""
    question = {"id": qid, "text": text, "options": SPEC_OPTIONS if review else []} if text is not None else None
    finish(w, state=state, state_reason="spec_conflict" if review else None, question=question)


def test_a_review_s_question_about_the_scenario_is_answered_and_the_run_finishes_with_it_in_the_report(w):
    """
    Test that a closing review's spec_conflict question is answered with the gate's first option, the run carries on
    and finishes with its findings, and the report lists the question for a person.
    """
    queue(w)
    report(w, findings=WHOLE)
    parked(w)
    [send] = sends(w)
    argv = send["argv"]
    assert argv[argv.index("--answers") + 1] == "spec-1"
    assert argv[-1].startswith("1. Keep the task as written") and "finding" in argv[-1]
    assert w.store.run(RID).state == "running"
    [answered] = w.events_named("qa_question_answered")
    assert answered["by"] == "review"
    finish(w)
    run = w.store.run(RID)
    assert (run.state, run.outcome, run.reason) == ("done", "found", None)
    result = json.loads(run.result)
    assert result["fatal"] == [] and not result.get("stopped_on_question")
    [q] = result["questions"]
    assert (q["by"], q["answered"], q["stopped"]) == ("review", True, False)
    assert q["text"].startswith("MOV-2230") and "The review disputes" not in q["text"]
    page = (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert "Questions asked during the run" in page and "MOV-2230" in page
    assert "stopped to ask" not in page and "did not finish as it should" not in page


@pytest.mark.parametrize("state", ["needs_input", "blocked"])
def test_the_agent_s_own_question_is_answered_once_and_the_run_carries_on(w, state):
    """
    Test that a question the agent asks itself (needs_input or blocked) is answered once with "carry on", the run
    finishes with its findings, and the report lists the question.
    """
    queue(w)
    report(w, findings=WHOLE)
    parked(w, text="Which admin account should I use?", review=False, qid="q-7", state=state)
    [send] = sends(w)
    argv = send["argv"]
    assert argv[argv.index("--answers") + 1] == "q-7"
    assert "No one can answer during this run" in argv[-1]
    finish(w)
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found")
    [q] = json.loads(run.result)["questions"]
    assert (q["by"], q["text"], q["answered"]) == ("agent", "Which admin account should I use?", True)


def test_a_stop_without_a_question_in_words_is_answered_without_naming_one(w):
    """
    Test that a stop with no question in words is answered as a plain follow-up (no --answers) and listed with a
    fixed text.
    """
    queue(w)
    report(w, findings=WHOLE)
    parked(w, text=None, review=False, state="blocked")
    [send] = sends(w)
    assert "--answers" not in send["argv"]
    finish(w)
    [q] = json.loads(w.store.run(RID).result)["questions"]
    assert q["text"] == "The agent stopped without a question in words." and q["answered"] is True


def test_the_same_question_again_after_its_answer_ends_the_run_with_its_report_and_never_as_a_pass(w):
    """
    Test that the same question asked again after its answer is not answered twice: the run settles with its report,
    nothing fatal, the question marked as the one it stopped on, and an outcome that is never "passed".
    """
    queue(w)
    report(w, findings=[], tested=[{"what": "Sign-in as the customer", "result": "ok"}])
    parked(w)
    parked(w)
    assert len(sends(w)) == 1
    run = w.store.run(RID)
    assert run.state == "done" and run.outcome == "partial"
    assert "stopped on a question no one could answer" in run.reason
    result = json.loads(run.result)
    assert result["fatal"] == [] and result["stopped_on_question"] is True
    [q] = result["questions"]
    assert (q["answered"], q["stopped"]) == (True, True)
    page = (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert "The run stopped on a question no one could answer during it" in page and "MOV-2230" in page
    assert "stopped to ask" not in page and "did not finish as it should" not in page


def test_a_question_past_the_answers_a_run_gets_ends_it_with_its_report(w):
    """
    Test that a question past MAX_ANSWERS is not answered: the run settles with its report and lists every question,
    the last one unanswered.
    """
    from arceus_runner.workspace_run import WorkspaceRun
    queue(w)
    report(w, findings=WHOLE)
    for n in range(WorkspaceRun.MAX_ANSWERS):
        parked(w, text=f"Question {n}?", review=False, qid=f"q-{n}")
    assert len(sends(w)) == WorkspaceRun.MAX_ANSWERS
    parked(w, text="One more?", review=False, qid="q-last")
    assert len(sends(w)) == WorkspaceRun.MAX_ANSWERS
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found")
    result = json.loads(run.result)
    assert result["fatal"] == [] and result["stopped_on_question"] is True
    assert [q["answered"] for q in result["questions"]] == [True] * WorkspaceRun.MAX_ANSWERS + [False]
    assert result["questions"][-1]["stopped"] is True


def test_an_answer_the_engine_refuses_ends_the_run_with_its_report(w):
    """
    Test that an answer the engine refuses ends the run with its report, nothing fatal, and the question listed as
    unanswered.
    """
    queue(w)
    report(w, findings=WHOLE)
    w.set_engine(lambda s: s["next_rc"].update({"worker-send": 3}))
    parked(w)
    [refused] = w.events_named("qa_question_refused")
    assert refused["by"] == "review"
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found")
    result = json.loads(run.result)
    assert result["fatal"] == [] and result["stopped_on_question"] is True
    [q] = result["questions"]
    assert (q["answered"], q["stopped"]) == (False, True)


def test_an_answer_the_engine_is_too_busy_for_is_sent_again(w):
    """
    Test that an answer the engine is too busy for is sent again on the next tick under the same message id.
    """
    queue(w)
    report(w, findings=WHOLE)
    w.set_engine(lambda s: s["next_rc"].update({"worker-send": 6}))
    parked(w)
    assert w.store.run(RID).state == "running" and not w.events_named("qa_question_answered")
    w.tick()
    assert len(w.events_named("qa_question_answered")) == 1
    ids = {c["argv"][c["argv"].index("--message-id") + 1] for c in sends(w)}
    assert ids == {f"answer-{RID}-1"}


def test_a_report_in_parts_parked_on_a_question_is_answered_and_its_next_part_reviewed(w):
    """
    Test that a report in parts parked on a question is answered, then goes on to review its next part, and ends with
    no part left unreviewed.
    """
    queue(w)
    report_in_parts(w)
    parked(w)
    assert "--answers" in sends(w)[0]["argv"]
    passed(w)
    assert "findings-2" in sends(w)[-1]["argv"][-1] and w.store.run(RID).state == "running"
    passed(w)
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found")
    result = json.loads(run.result)
    assert "was not reviewed" not in (result.get("engine_review") or "")
    assert result["questions"][0]["answered"] is True


def test_a_report_in_parts_that_stops_on_a_question_lists_the_parts_not_reviewed(w):
    """
    Test that a report in parts that stops on a question keeps its findings and lists the parts never reviewed.
    """
    queue(w)
    report_in_parts(w)
    parked(w)
    parked(w)
    run = w.store.run(RID)
    assert run.state == "done" and run.outcome == "found"
    result = json.loads(run.result)
    assert result["fatal"] == [] and result["stopped_on_question"] is True
    assert "findings-2.json was not reviewed" in result["engine_review"]


def test_an_answer_during_a_later_part_s_review_names_the_part_to_finish_with(w):
    """
    Test that a question asked while the second part of a report is under review is answered with the summary to
    finish with, so the review reads that part and not the first.
    """
    queue(w)
    report_in_parts(w)
    passed(w)
    parked(w)
    answer = sends(w)[-1]["argv"][-1]
    assert answer.startswith("1. Keep the task as written") and "findings-2" in answer


def test_a_one_part_report_that_stops_on_a_question_says_it_was_not_reviewed(w):
    """
    Test that a report in one part whose run stops on a question says that it was not reviewed before the run ended,
    and names the question as the reason.
    """
    queue(w)
    report(w, findings=WHOLE)
    parked(w)
    parked(w)
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found")
    assert run.reason == "the run stopped on a question no one could answer during it"
    result = json.loads(run.result)
    assert result["engine_disputed"] is True
    assert result["engine_review"] == "findings.json was not reviewed before the run ended"


def test_each_stop_without_a_question_in_words_gets_its_own_answer(w):
    """
    Test that two stops without a question in words are two questions, each answered, and the run finishes.
    """
    queue(w)
    report(w, findings=WHOLE)
    parked(w, text=None, review=False, state="blocked")
    parked(w, text=None, review=False, state="blocked")
    assert len(sends(w)) == 2
    finish(w)
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found")
    result = json.loads(run.result)
    assert [q["answered"] for q in result["questions"]] == [True, True]
    assert not result.get("stopped_on_question")


def test_a_blocked_run_for_a_reason_that_is_no_question_is_not_answered_and_did_not_finish(w):
    """
    Test that a run the engine marks blocked for a reason that is not a question is not answered, and settles as a
    run that did not finish, not as one that stopped on a question.
    """
    queue(w)
    report(w, findings=WHOLE)
    finish(w, state="blocked", state_reason="stalled", question=None)
    assert sends(w) == []
    run = w.store.run(RID)
    assert run.state == "done" and run.outcome == "unfinished"
    result = json.loads(run.result)
    assert result["fatal"] == ["the run did not finish as it should (blocked, stalled)"]
    assert not result.get("stopped_on_question") and "questions" not in result


@pytest.mark.parametrize("receipt", [
    {"accepted_with_notes": False},                       # an ordinary pass
    {"accepted_with_notes": True, "commits": ["abc123"]},  # a tester commits nothing
    {"accepted_with_notes": True, "result": "succeeded_changes"},
])
def test_only_a_report_let_through_at_its_limit_counts_as_accepted_with_notes(w, receipt):
    queue(w)
    report(w, findings=[], tested=[{"what": "Sign-in as the customer", "result": "ok"}])
    accepted_with_notes(w, **receipt)
    result = json.loads(w.store.run(RID).result)
    assert "engine_disputed" not in result and "engine_review" not in result


def test_an_unreadable_review_at_the_limit_is_still_an_unfinished_run(w):
    """With `accept`, the engine lets through only a readable FAIL; anything else ends needs-user, unreadable."""
    queue(w)
    report(w, findings=WHOLE)
    disputed(w, why="the reviewer's answer had no verdict")
    run = w.store.run(RID)
    assert run.outcome == "unfinished" and "needs-user" in run.reason


def test_live_test_runs_need_an_engine_that_takes_their_review_of_the_report(w, tmp_path):
    from arceus_runner import bulava, loop
    root = tmp_path / "old-engine"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "dispatch.sh").write_text("#!/bin/sh\n# --task-id --branch --base --dirty SUPERVISOR_PROFILE\n")
    old = bulava.probe(root)
    assert old.missing_for_test_runs() == ["dispatch.sh --report-max-rounds --report-criteria",
                                           "dispatch.sh --report-at-limit accept"]
    with pytest.raises(loop.LiveModeUnavailable, match="--report-criteria"):
        loop.require_mode_ready(w.cfg, old)
    (root / "bin" / "dispatch.sh").write_text("#!/bin/sh\n--report-criteria) ;; --report-at-limit) ;;\n")
    assert bulava.probe(root).missing_for_test_runs() == []


# A report longer than the engine's review reads of one file comes in parts, each reviewed in an attempt of its own.

CHECK = {"what": "Sign-in as the customer", "result": "ok"}


def report_in_parts(w: World, second: dict | None = None, **first) -> None:
    report(w, **{"findings": WHOLE, "tested": [CHECK], "parts": 2, "checks": 2, "findings_count": 2, **first})
    part = second if second is not None else {
        "tested": [{"what": "Password reset", "result": "problem"}],
        "findings": [{**WHOLE[0], "title": "Reset mail never arrives"}]}
    (out_dir(w) / "findings-2.json").write_text(json.dumps(part))


def passed(w: World) -> None:
    """An attempt whose part the review passed: the engine writes the receipt afresh for every attempt."""
    finish(w, receipt={"result": "succeeded_research", "review": "passed", "commits": [], "review_why": ""})


def sends(w: World) -> list[dict]:
    return [c for c in w.calls("worker-send") if RID in c["argv"]]


def test_a_report_in_parts_is_reviewed_part_by_part_and_published_whole(w):
    queue(w)
    report_in_parts(w)
    accepted_with_notes(w, why="STATE: COMPLETE\nVERDICT: FAIL\n1. Finding 1 names no URL.")
    # The first part is done: the runner links the second and asks the agent to finish again naming it.
    run = w.store.run(RID)
    assert run.state == "running"
    [send] = sends(w)
    argv = send["argv"]
    assert argv[argv.index("--message-id") + 1] == f"review-{RID}-2"
    assert f"`artifacts/{RID}/findings-2.txt`" in argv[-1] and "findings.json" in argv[-1]
    link = w.cfg.paths.workspace.resolve() / "artifacts" / RID / "findings-2.txt"
    assert link.resolve() == (out_dir(w) / "findings-2.json").resolve()
    assert w.events_named("qa_review_part")[0]["part"] == "findings-2.json"
    passed(w)   # the second part passes
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found")
    result = json.loads(run.result)
    assert [f["title"] for f in result["findings"]] == ["Reset link gives 404", "Reset mail never arrives"]
    assert len(result["tested"]) == 2 and result["problems"] == []
    # The objections on the first part stay, named by the part they are about.
    assert result["engine_disputed"] is True and result["engine_review"] == "findings.json:\n1. Finding 1 names no URL."
    assert len(sends(w)) == 1


def test_objections_on_the_last_part_are_kept_with_its_name(w):
    queue(w)
    report_in_parts(w)
    passed(w)
    accepted_with_notes(w, why="STATE: COMPLETE\nVERDICT: FAIL\n1. The second finding has no screenshot.")
    result = json.loads(w.store.run(RID).result)
    assert result["engine_review"] == "findings-2.json:\n1. The second finding has no screenshot."


@pytest.mark.parametrize("first_outside,second_outside", [(True, False), (False, True), (True, True)])
def test_a_report_in_parts_accepted_with_notes_for_a_person_says_so_with_each_part_s_notes(w, first_outside,
                                                                                         second_outside):
    """Bulava 1.20.12: a part accepted with objections only a person can settle keeps them, and that it was accepted,
    when the review moves on to the next part; a part accepted cleanly adds nothing."""
    from .test_research import OUTSIDE_ITEM, OUTSIDE_WHY
    queue(w)
    report_in_parts(w)
    (accepted_with_notes(w, why=OUTSIDE_WHY) if first_outside else passed(w))
    assert w.store.run(RID).state == "running"
    (accepted_with_notes(w, why=OUTSIDE_WHY) if second_outside else passed(w))
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found")
    result = json.loads(run.result)
    assert result["engine_disputed"] is True and result["engine_outside"] is True
    expected = [f"{n}:\n{OUTSIDE_ITEM}" for n, on in (("findings.json", first_outside),
                                                      ("findings-2.json", second_outside)) if on]
    assert result["engine_review"] == "\n\n".join(expected)
    page = (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert "accepted with notes for a person" in page and "did not pass" not in page


def test_a_report_in_parts_with_one_part_failed_at_its_limit_did_not_pass(w):
    from .test_research import OUTSIDE_WHY
    queue(w)
    report_in_parts(w)
    accepted_with_notes(w, why=OUTSIDE_WHY)
    accepted_with_notes(w, why="STATE: COMPLETE\nVERDICT: FAIL\n1. The second finding has no screenshot.")
    result = json.loads(w.store.run(RID).result)
    assert result["engine_disputed"] is True and "engine_outside" not in result


def test_a_report_in_parts_every_part_passed_is_clean(w):
    queue(w)
    report_in_parts(w)
    passed(w)
    passed(w)
    result = json.loads(w.store.run(RID).result)
    assert "engine_disputed" not in result and w.store.run(RID).outcome == "found"


def test_a_busy_engine_gets_the_part_again_and_a_restart_never_sends_two(w):
    queue(w)
    report_in_parts(w)
    w.set_engine(lambda s: s["next_rc"].update({"worker-send": 6}))
    passed(w)
    assert w.store.run(RID).state == "running" and len(sends(w)) == 1
    snap = json.loads(w.store.run(RID).snapshot)
    assert snap["review"]["sent"] is False
    w.tick()                                   # sent now
    assert json.loads(w.store.run(RID).snapshot)["review"]["sent"] is True
    # A runner that died after the send and before marking it: the same message again, taken once.
    run = w.store.run(RID)
    snap = json.loads(run.snapshot)
    w.store.update_run(RID, snapshot=json.dumps({**snap, "review": {**snap["review"], "sent": False}}))
    w.tick()
    attempts = w.engine_state()["tasks"][RID]["attempts"]
    assert [a["kind"] for a in attempts] == ["initial", "continue"]
    passed(w)
    assert w.store.run(RID).outcome == "found"


def rewrite(w: World, name: str = "findings.json", **fields) -> None:
    data = json.loads((out_dir(w) / name).read_text())
    (out_dir(w) / name).write_text(json.dumps({**data, **fields}))


def test_a_part_changed_after_its_review_is_read_again_once_the_last_part_is_done(w):
    queue(w)
    report_in_parts(w)
    accepted_with_notes(w, why="STATE: COMPLETE\nVERDICT: FAIL\n1. Finding 1 names no URL.")
    # Answering the second part's objections rewrites the first part's summary.
    rewrite(w, summary="Rewritten while the second part was reviewed.")
    passed(w)
    run = w.store.run(RID)
    assert run.state == "running"
    again = sends(w)[-1]["argv"]
    assert again[again.index("--message-id") + 1] == f"review-{RID}-again-1"
    assert "findings.json changed after its review" in again[-1] and f"`artifacts/{RID}/findings.txt`" in again[-1]
    assert w.events_named("qa_review_part")[-1] == {**w.events_named("qa_review_part")[-1],
                                                    "part": "findings.json", "again": True}
    passed(w)   # read again and passed: its earlier objection is gone with the version it was about
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "found") and len(sends(w)) == 2
    assert "engine_disputed" not in json.loads(run.result)


def test_a_part_read_again_keeps_only_its_latest_objections(w):
    queue(w)
    report_in_parts(w)
    accepted_with_notes(w, why="STATE: COMPLETE\nVERDICT: FAIL\n1. Finding 1 names no URL.")
    rewrite(w, summary="Rewritten.")
    passed(w)
    accepted_with_notes(w, why="STATE: COMPLETE\nVERDICT: FAIL\n1. The summary counts 3 checks, there are 2.")
    result = json.loads(w.store.run(RID).result)
    assert result["engine_review"] == "findings.json:\n1. The summary counts 3 checks, there are 2."


def test_the_totals_changing_with_a_later_part_are_no_change_to_the_first(w):
    queue(w)
    report_in_parts(w)
    passed(w)
    # A check added to the second part: the first part's totals follow, nothing else of it changes.
    part = json.loads((out_dir(w) / "findings-2.json").read_text())
    (out_dir(w) / "findings-2.json").write_text(json.dumps({**part, "tested": [*part["tested"], CHECK]}))
    rewrite(w, checks=3)
    passed(w)
    run = w.store.run(RID)
    assert run.state == "done" and len(sends(w)) == 1
    result = json.loads(run.result)
    assert "engine_disputed" not in result and result["problems"] == []


def test_a_part_changed_after_it_was_read_again_counts_as_not_reviewed(w):
    queue(w)
    report_in_parts(w, parts=3, checks=3)
    (out_dir(w) / "findings-3.json").write_text(json.dumps({"tested": [CHECK]}))
    passed(w)
    passed(w)
    rewrite(w, summary="Rewritten once.")
    rewrite(w, "findings-2.json", tested=[CHECK])
    passed(w)   # the third part: the first and the second changed since their review
    passed(w)   # the first, read again
    rewrite(w, summary="Rewritten again, while the second was read again.")
    passed(w)   # the second, read again: each part is read again once
    run = w.store.run(RID)
    assert run.state == "done"
    assert [c["argv"][c["argv"].index("--message-id") + 1] for c in sends(w)] == [
        f"review-{RID}-2", f"review-{RID}-3", f"review-{RID}-again-1", f"review-{RID}-again-2"]
    result = json.loads(run.result)
    assert result["engine_review"] == "findings.json changed after its review"


def test_a_part_changed_after_its_review_with_no_time_left_counts_as_not_reviewed(w):
    queue(w)
    report_in_parts(w)
    passed(w)
    rewrite(w, summary="Rewritten after its review.")
    w.now += w.cfg.qa.timeout + timedelta(minutes=1)
    passed(w)
    result = json.loads(w.store.run(RID).result)
    assert len(sends(w)) == 1
    assert result["engine_disputed"] is True and "findings.json changed after its review" in result["engine_review"]


def test_a_session_interrupted_while_a_part_is_read_again_is_told_which_part_to_name(w):
    queue(w)
    report_in_parts(w)
    passed(w)
    rewrite(w, summary="Rewritten.")
    passed(w)
    w.set_engine(lambda s: s["tasks"][RID].update(attempt_live=False))
    w.tick()
    resume = [c for c in sends(w) if c["argv"][c["argv"].index("--message-id") + 1].startswith("resume-")]
    assert len(resume) == 1 and f"`artifacts/{RID}/findings.txt`" in resume[0]["argv"][-1]


def test_a_part_the_review_never_reached_is_said_so(w):
    queue(w)
    report_in_parts(w)
    w.set_engine(lambda s: s["next_rc"].update({"worker-send": 2}))   # the engine refuses the next attempt
    passed(w)
    w.tick()
    run = w.store.run(RID)
    assert run.state == "done" and run.outcome == "found"
    review = json.loads(run.result)["engine_review"]
    assert "findings-2.json was not reviewed before the run ended (the engine did not take it" in review
    assert w.events_named("qa_review_part_refused")


def test_a_part_added_after_the_parts_were_counted_is_not_reviewed(w):
    queue(w)
    report_in_parts(w)
    passed(w)
    (out_dir(w) / "findings-3.json").write_text(json.dumps({"tested": [CHECK]}))
    passed(w)
    result = json.loads(w.store.run(RID).result)
    assert "findings-3.json was not reviewed before the run ended" in result["engine_review"]
    assert any("says 2 parts, the report has 3" in p for p in result["problems"])


def test_a_run_that_runs_out_of_time_between_parts_says_which_were_not_reviewed(w):
    queue(w)
    report_in_parts(w)
    w.now += w.cfg.qa.timeout + timedelta(minutes=1)
    passed(w)
    run = w.store.run(RID)
    assert run.state == "done" and sends(w) == []
    assert "findings-2.json was not reviewed before the run ended" in json.loads(run.result)["engine_review"]


@pytest.mark.parametrize("first, second, problem", [
    ({"parts": 3}, None, "says 3 parts, the report has 2"),
    ({"checks": 5}, None, "says 5 checks, the report has 2"),
    ({"findings_count": None}, None, "does not say how many findings"),
    ({}, {"tested": [{"what": "x" * 300, "result": "ok", "note": "é" * 300}] * 120}, "findings-2.json is"),
])
def test_what_the_first_part_says_of_the_whole_and_a_part_too_long_to_review_are_checked(w, first, second, problem):
    queue(w)
    report_in_parts(w, second, **first)
    passed(w)
    passed(w)
    result = json.loads(w.store.run(RID).result)
    assert any(problem in p for p in result["problems"]), result["problems"]


def test_a_gap_in_the_numbering_is_not_read_as_the_end_of_the_report(w):
    queue(w)
    report(w, findings=WHOLE, tested=[CHECK])
    (out_dir(w) / "findings-3.json").write_text(json.dumps({"tested": [CHECK]}))
    passed(w)
    run = w.store.run(RID)
    assert any("not numbered without a gap" in p and "findings-3.json" in p for p in json.loads(run.result)["problems"])


def test_a_session_interrupted_while_a_later_part_is_reviewed_is_told_which_part_to_name(w):
    queue(w)
    report_in_parts(w)
    passed(w)
    w.set_engine(lambda s: s["tasks"][RID].update(attempt_live=False))   # the part's session died
    w.tick()
    resume = [c for c in sends(w) if c["argv"][c["argv"].index("--message-id") + 1].startswith("resume-")]
    assert len(resume) == 1 and f"`artifacts/{RID}/findings-2.txt`" in resume[0]["argv"][-1]


def test_the_brief_asks_for_a_plan_in_time_a_report_in_parts_and_evidence_of_the_platform_as_it_is(w):
    """One dispatch, read for each thing the brief has to say."""
    from datetime import timezone
    from arceus_runner.qa import REPORT_CRITERIA
    queue(w)
    text = dispatches(w)[0]["argv"][-1]
    # The time left and a plan first.
    deadline = w.now.astimezone(timezone.utc) + w.cfg.qa.timeout
    stop = deadline - min(timedelta(hours=1), w.cfg.qa.timeout / 4)
    assert f"stopped at {deadline:%Y-%m-%d %H:%M} UTC" in text and f"Test until {stop:%H:%M} UTC" in text
    assert f"{out_dir(w).resolve() / 'plan.md'}" in text and "covering every line is not required" in text
    assert text.index("## Your time and your plan") < text.index("## How to test")
    # A plan the runner can count.
    assert "- [ ] Sign in with the test account" in text and "- [ok] Sign in with the test account" in text
    assert "first line still marked `[ ]`" in text
    # A long report in parts.
    assert "`findings-2.json`" in text and "under 40 KB" in text and "`\"findings_count\"`" in text
    assert "one part at a time" in text
    # Evidence of the platform as it is; cases and the requirement asked for, never a reason to fail alone.
    assert "Never change a page of the platform to take a picture of it" in text
    assert "`about:blank`" in text and "raw request and response" in text
    assert "own words" in REPORT_CRITERIA and "is no evidence" in REPORT_CRITERIA
    assert "`cases`" in text and "`spec`" in text and "`group`" in text
    assert "`cases`" in REPORT_CRITERIA and "`spec`" in REPORT_CRITERIA
    assert "their absence alone is not grounds for FAIL" in " ".join(REPORT_CRITERIA.split())


def test_without_instructions_nothing_is_dispatched_and_the_report_says_why(tmp_path):
    w = world(tmp_path, instructions=None)
    try:
        queue(w)
        assert dispatches(w) == []
        run = w.store.run(RID)
        assert (run.state, run.outcome) == ("done", "unfinished")
        assert "does not exist" in run.reason
        assert "does not exist" in (w.cfg.qa.reports / "1" / "report.html").read_text()
    finally:
        w.close()


def test_the_example_as_setup_installs_it_is_empty_and_never_tested(tmp_path):
    w = world(tmp_path, instructions=EXAMPLE.read_text())
    try:
        assert "staging.example.com" in w.cfg.qa.instructions.read_text()
        [check] = qa_check(w.cfg)
        assert check.status == "fail" and "empty (comments only)" in check.detail and "Main" in check.detail
        queue(w)
        assert dispatches(w) == []
        run = w.store.run(RID)
        assert (run.state, run.outcome) == ("done", "unfinished") and "empty (comments only)" in run.reason
    finally:
        w.close()


def test_the_example_does_not_fail_the_check_while_qa_is_off(tmp_path):
    w = world(tmp_path, instructions=EXAMPLE.read_text(), enabled=False)
    try:
        assert [c.status for c in qa_check(w.cfg)] == ["ok"]
    finally:
        w.close()


def test_the_agent_gets_the_instructions_without_their_comments_and_the_run_keeps_that_text(tmp_path):
    w = world(tmp_path, instructions=EXAMPLE.read_text() + "\nStaging: https://qa.example.org\n<!-- a note -->\n"
                                                           "Check the cart.\n")
    try:
        assert [c.status for c in qa_check(w.cfg)] == ["ok"]
        queue(w)
        [call] = dispatches(w)
        text = call["argv"][-1].split("## The instructions", 1)[1]
        assert text.strip() == "Staging: https://qa.example.org\n\nCheck the cart."
        assert "staging.example.com" not in text and "a note" not in text and "<!--" not in text
        kept = (w.cfg.qa.reports / "1" / "instructions.md").read_text()
        assert kept == "Staging: https://qa.example.org\n\nCheck the cart.\n"
    finally:
        w.close()


def test_stop_ends_the_run_and_keeps_what_it_found(w):
    queue(w)
    report(w)
    w.store.update_run(RID, stop_requested=1)
    w.tick()
    run = w.store.run(RID)
    assert (run.state, run.outcome) == ("done", "stopped")
    assert ["stop", str(w.cfg.paths.workspace)] in [c["argv"] for c in w.calls("night-shift")]
    assert "Reset link gives 404" in (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert git(w.repo, "branch", "--show-current") == "main"


def test_a_queued_run_that_is_stopped_never_starts(w):
    w.store.add_run("qa", "command", "ops", scenario=1)
    w.store.update_run(RID, stop_requested=1)
    w.tick()
    assert dispatches(w) == [] and w.store.run(RID).outcome == "stopped"


def test_a_crash_between_dispatch_and_its_record_does_not_dispatch_twice(w):
    queue(w)
    w.store.update_run(RID, state="preparing")
    w.restart()
    w.tick()
    assert len(dispatches(w)) == 1 and w.store.run(RID).state == "running"


def test_the_run_goes_before_a_queued_ticket(w):
    w.store.add_run("qa", "command", "ops", scenario=1)
    take(w)
    assert [c["argv"][1] for c in w.calls("dispatch")] == [RID]


def test_grafana_sees_the_agent_testing(w):
    queue(w)
    m = Metrics()
    m.update_busy(w.store)
    assert m.registry.get_sample_value("runner_agent_busy") == 2
    m.update(w.runner)
    assert m.registry.get_sample_value("runner_task", {"task_id": RID, "state": "testing: running",
                                                       "summary": "Platform test, run 1"}) == 1


# -- the schedule -------------------------------------------------------------------------------------

def scheduled_world(tmp_path, days: list[str], at: str) -> World:
    """The first scenario set to run by itself, as the console sets it."""
    w = world(tmp_path)
    with w.store.transaction():
        w.store.update_scenario(1, w.store.scenario(1).version, "q", days=json.dumps(days), at=at, scheduled=True)
    return w


def test_the_schedule_queues_its_time_once(tmp_path):
    # NOW is Tuesday 2026-10-20 07:00 UTC, 10:00 in Kyiv.
    w = scheduled_world(tmp_path, ["tue"], "09:30")
    try:
        w.tick()
        [run] = w.store.runs("qa")
        assert (run.source, run.requested_by) == ("schedule", "schedule")
        report(w)
        finish(w)
        w.restart()
        w.now += timedelta(minutes=10)
        w.tick()
        assert len(w.store.runs("qa")) == 1  # the same slot: not again, also after a restart
    finally:
        w.close()


def test_a_scheduled_time_missed_by_more_than_an_hour_is_not_made_up(tmp_path):
    w = scheduled_world(tmp_path, ["tue"], "08:00")
    try:
        w.tick()
        assert w.store.runs("qa") == []
    finally:
        w.close()


# -- scenarios ----------------------------------------------------------------------------------------------

def scenario(w: World, name: str, text: str, days=("tue",), at: str | None = "09:30") -> int:
    """A scenario made the way the console makes one: its row in runner.db and its file, no restart."""
    with w.store.transaction():
        sc = qa_scenarios.create(w.store, w.cfg.qa, name, list(days), at or "", "q@example.com")
    path = qa_scenarios.file_of(w.cfg.qa, sc)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return sc.n


def test_two_scenarios_due_at_once_are_both_queued_and_run_one_after_the_other(tmp_path):
    # NOW is Tuesday 2026-10-20 07:00 UTC, 10:00 in Kyiv: both are due at 09:30.
    w = world(tmp_path)
    try:
        smoke = scenario(w, "Smoke", "Sign in.\n")
        reg = scenario(w, "Regression", "Everything.\n")
        w.tick()
        runs = w.store.runs("qa")
        assert [(r.scenario, r.source) for r in runs] == [(smoke, "schedule"), (reg, "schedule")]
        [call] = dispatches(w)  # one at a time: the workspace is shared
        assert "scenario \u201cSmoke\u201d" in call["argv"][-1] and "Sign in." in call["argv"][-1]
        w.restart()
        w.tick()
        assert len(w.store.runs("qa")) == 2  # the same slots: not again, also after a restart
        report(w)
        finish(w)
        assert w.store.run("qa-1").state == "done"
        w.tick()
        [_, second] = dispatches(w)
        assert second["argv"][second["argv"].index("--task-id") + 1] == "qa-2"
        text = second["argv"][-1]
        assert "scenario \u201cRegression\u201d" in text and "Everything." in text and "Sign in." not in text
        snap = json.loads(w.store.run("qa-2").snapshot)
        assert snap["scenario"] == {"n": reg, "name": "Regression"}
        assert snap["instructions"]["path"] == str(tmp_path / "qa" / "scenarios" / f"{reg}.md")
    finally:
        w.close()


def test_a_scenario_s_time_is_skipped_only_while_that_same_scenario_is_busy(tmp_path):
    w = world(tmp_path)
    try:
        smoke = scenario(w, "Smoke", "Sign in.\n", days=(), at=None)
        w.store.queue_run("qa", "command", "ops", scenario=smoke)
        w.tick()
        assert w.store.run("qa-1").state == "running"
        with w.store.transaction():
            w.store.update_scenario(smoke, w.store.scenario(smoke).version, "q", days='["tue"]', at="09:30",
                                    scheduled=True)
        reg = scenario(w, "Regression", "Everything.\n")
        w.tick()
        assert [(r.n, r.scenario) for r in w.store.runs("qa")] == [(1, smoke), (2, reg)]
        skipped = [e for e in read_events(w.cfg.paths.events) if e["event"] == "qa_schedule_skipped"]
        assert [(e["scenario"], e["busy"]) for e in skipped] == [(smoke, "qa-1")]
    finally:
        w.close()


def test_a_scenario_made_while_the_runner_runs_is_scheduled_on_its_next_pass(tmp_path):
    w = world(tmp_path)
    try:
        w.tick()
        assert w.store.runs("qa") == []
        smoke = scenario(w, "Smoke", "Sign in.\n")
        w.tick()
        [run] = w.store.runs("qa")
        assert run.scenario == smoke and run.source == "schedule"
    finally:
        w.close()


def test_a_run_whose_scenario_was_deleted_before_it_started_closes_with_why(tmp_path):
    w = world(tmp_path)
    try:
        smoke = scenario(w, "Smoke", "Sign in.\n", days=(), at=None)
        w.store.queue_run("qa", "command", "ops", scenario=smoke)
        assert w.store.delete_scenario(smoke, w.store.scenario(smoke).version, "q")
        w.tick()
        assert dispatches(w) == []
        run = w.store.run(RID)
        assert (run.state, run.outcome) == ("done", "unfinished") and "deleted before the run started" in run.reason
        [row] = index_rows(w.store, w.cfg.qa.reports)
        assert row["scenario"] == "Smoke"
    finally:
        w.close()


def test_a_person_and_the_schedule_never_queue_the_same_scenario_twice_at_once(tmp_path):
    from arceus_runner.db import ReviewStore
    w = world(tmp_path)
    try:
        other = ReviewStore.existing(w.cfg.paths.db)
        try:
            first, busy = other.queue_run("qa", "command", "q@example.com", scenario=1)
            assert first is not None and busy is None
            again, busy = w.store.queue_run("qa", "schedule", "schedule", slot="x", scenario=1)
            assert again is None and busy.id == first.id
            with pytest.raises(LookupError):
                w.store.queue_run("qa", "command", "ops", scenario=99)
        finally:
            other.close()
    finally:
        w.close()


def test_a_console_of_the_version_before_cannot_queue_a_run_of_no_scenario(tmp_path):
    import sqlite3
    w = world(tmp_path)
    try:
        conn = sqlite3.connect(w.cfg.paths.db)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO agent_runs (id, kind, n, source, requested_by, state) VALUES "
                         "('qa-9', 'qa', 9, 'command', 'old', 'pending')")
        conn.close()
    finally:
        w.close()


def test_the_next_time_and_the_words_of_a_schedule():
    from datetime import datetime, timezone
    tz = ZoneInfo("Europe/Kyiv")
    plan = qa_scenarios.Plan(days=("mon", "fri"), at=time(9, 30), on=True)
    tue = datetime(2026, 10, 20, 7, 0, tzinfo=timezone.utc)  # Tuesday, 10:00 in Kyiv
    assert qa_scenarios.next_time(plan, tue, tz) == datetime(2026, 10, 23, 9, 30, tzinfo=tz)
    assert qa_scenarios.describe(plan) == "Mon, Fri at 09:30"
    assert qa_scenarios.describe(qa_scenarios.Plan(qa_scenarios.DAYS[:5], time(7, 0), True)) == "Weekdays at 07:00"
    assert qa_scenarios.describe(qa_scenarios.Plan(("mon",), time(7, 0), False)) == "By hand only"
    assert qa_scenarios.next_time(qa_scenarios.Plan(("mon",), time(7, 0), False), tue, tz) is None


# -- reading what the agent wrote ----------------------------------------------------------------------

def test_findings_are_read_defensively(tmp_path):
    folder, dest = tmp_path / "out", tmp_path / "dest"
    folder.mkdir()
    (folder / "real.png").write_bytes(PNG)
    (folder / "fake.png").write_text("not a png")
    (tmp_path / "secret.png").write_bytes(PNG)
    (folder / "link.png").symlink_to(tmp_path / "secret.png")
    (folder / "findings.json").write_text(json.dumps({
        "summary": "x" * 2000, "tested": [{"what": "A", "result": "weird"}, "nonsense"],
        "findings": [{"title": "One", "severity": "apocalyptic", "url": "javascript:alert(1)",
                      "steps": ["a"], "failed_step": 9,
                      "evidence": [{"file": "real.png", "step": 1}, {"file": "fake.png"}, {"file": "link.png"},
                                   {"file": "../secret.png"}]},
                     {"severity": "minor"}]}))
    data, problems = load_findings(folder, dest)
    assert len(data["summary"]) < 1600
    assert data["tested"] == [{"what": "A", "result": "skipped", "note": "", "group": "", "spec": None,
                               "cases": None, "finding": None}]
    [f] = data["findings"]
    assert (f["severity"], f["type"], f["url"], f["failed_step"]) == ("major", qa_report.TYPE_OTHER, "", None)
    assert [e["step"] for e in f["evidence"]] == [1]
    assert [p.name for p in dest.iterdir()] == [f["evidence"][0]["file"]]
    assert any("fake.png" in p for p in problems) and any("link.png" in p for p in problems)
    assert any("../secret.png" in p for p in problems) and any("finding 2" in p for p in problems)


def test_what_goes_past_the_limits_is_left_out_by_count_and_by_name(tmp_path):
    folder, dest = tmp_path / "out", tmp_path / "dest"
    folder.mkdir()
    for i in range(3):
        (folder / f"s{i}.png").write_bytes(PNG + bytes([i]))
    (folder / "findings.json").write_text(json.dumps({
        "tested": [{"what": f"Check {i}", "result": "ok"} for i in range(15)],
        "findings": [{"title": f"Bug {i}", "evidence": [{"file": f"s{i}.png"}]} for i in range(3)]}))
    data, problems = load_findings(folder, dest, Limits(checks=3, findings=2, files=1))
    assert [t["what"] for t in data["tested"]] == ["Check 0", "Check 1", "Check 2"]
    assert [f["title"] for f in data["findings"]] == ["Bug 0", "Bug 1"]
    assert [len(f["evidence"]) for f in data["findings"]] == [1, 0]
    [checks] = [p for p in problems if "qa.max_checks" in p]
    assert "lists 15 checks" in checks and "12 are left out" in checks
    assert "\u201cCheck 3\u201d" in checks and "Check 12" in checks and "Check 13" not in checks and "2 more" in checks
    [findings] = [p for p in problems if "qa.max_findings" in p]
    assert "has 3 findings" in findings and "\u201cBug 2\u201d" in findings
    assert any("s1.png" in p and "qa.max_files" in p for p in problems)
    # The truncated report is not read as whole: never "No problems found", even when every kept check is ok.
    assert outcome_of({**data, "findings": []}, problems, [], False)[0] == "unfinished"


@pytest.mark.parametrize("limit, outcome", [(20, "unfinished"), (100, "partial")])
def test_checks_the_agent_did_not_get_to_are_never_a_pass(tmp_path, limit, outcome):
    """As the brief asks: every check an entry, the ones not done "skipped", whether or not they fit the limit."""
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "findings.json").write_text(json.dumps({
        "summary": "Checked 20 of 30; checks 20 to 29 did not fit.",
        "tested": [{"what": f"Check {i}", "result": "ok" if i < 20 else "skipped"} for i in range(30)],
        "findings": []}))
    data, problems = load_findings(folder, tmp_path / "dest", Limits(checks=limit))
    assert outcome_of(data, problems, [], False)[0] == outcome


def test_checks_past_the_limit_are_never_a_silent_pass(tmp_path):
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "findings.json").write_text(json.dumps({
        "tested": [{"what": f"Check {i}", "result": "ok"} for i in range(30)], "findings": []}))
    data, problems = load_findings(folder, tmp_path / "dest", Limits(checks=20))
    assert len(data["tested"]) == 20 and any("10 are left out" in p for p in problems)
    outcome, doubts = outcome_of(data, problems, [], False)
    assert outcome != "passed" and doubts


def test_a_findings_file_past_its_size_is_not_read(tmp_path):
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "findings.json").write_text(json.dumps({"summary": "x" * 3000}))
    data, [problem] = load_findings(folder, tmp_path / "dest", Limits(report_bytes=1024))
    assert data == {} and "qa.max_report_mb" in problem


def test_the_limits_come_from_the_config_and_the_agent_is_told_them(tmp_path):
    assert Limits.of(QaConfig()) == Limits()
    w = world(tmp_path, max_checks=1500, max_findings=400, max_files=50, max_report_mb=16, max_media_mb=2048)
    try:
        assert Limits.of(w.cfg.qa) == Limits(checks=1500, findings=400, files=50, report_bytes=16 * 1024 * 1024,
                                             media_bytes=2048 * 1024 * 1024)
        queue(w)
        [call] = dispatches(w)
        brief = call["argv"][-1]
        assert "at most 1500 entries of `tested`, 400 findings and 50 screenshots" in brief
        # One entry per check: a list of checks folded into a `note` would be cut short with no word of it.
        assert "one entry per check" in brief and "never several checks in one entry" in brief
        # Every check is an entry, the ones not done "skipped": coverage never lives in `summary` alone.
        assert "also one you did not get to: that one is \"skipped\"" in brief
        assert "nor tell of it only in `summary`" in brief
    finally:
        w.close()


@pytest.mark.parametrize("tested, problems, outcome, doubt", [
    (["ok"], [], "passed", None),
    (["ok", "skipped"], [], "partial", None),
    (["ok", "blocked"], [], "partial", None),
    ([], [], "unfinished", "did not say what it tested"),
    (["skipped"], [], "unfinished", "every check was skipped"),
    (["blocked", "skipped"], [], "blocked", "none of the checks could be done"),
    (["ok", "problem"], [], "unfinished", "no finding says what the problem is"),
    (["ok"], ["finding 1 has no readable title"], "unfinished", "could not be read"),
])
def test_no_problems_found_only_when_something_was_checked_and_the_report_holds_whole(tested, problems, outcome,
                                                                                       doubt):
    found = {"tested": [{"what": str(i), "result": r} for i, r in enumerate(tested)], "findings": []}
    got, doubts = outcome_of(found, problems, [], False)
    assert got == outcome
    assert (doubt is None and doubts == []) or any(doubt in d for d in doubts)


def test_the_other_outcomes_go_before_the_checks():
    checked = {"tested": [{"what": "A", "result": "ok"}], "findings": []}
    assert outcome_of(checked, [], ["timed out"], False) == ("unfinished", [])
    assert outcome_of({**checked, "findings": [{}]}, ["x"], [], False) == ("found", [])
    assert outcome_of({**checked, "blocked": "down"}, [], [], False) == ("blocked", [])
    assert outcome_of(checked, [], ["x"], True) == ("stopped", [])


@pytest.mark.parametrize("tested, findings, outcome, head", [
    ([{"what": "Payments", "result": "skipped"}], [], "unfinished", "Did not finish"),
    ([{"what": "Sign-in", "result": "problem"}], [], "unfinished", "Did not finish"),
    ([{"what": "Sign-in", "result": "blocked"}], [], "blocked", "Could not test"),
    ([{"what": "Sign-in", "result": "ok"}], [{"severity": "major"}], "unfinished", "Did not finish"),  # no title
    ([{"what": "Sign-in", "result": "ok"}, {"what": "Admin", "result": "blocked"}], [], "partial",
     "No problems in what was checked; some could not be checked"),
])
def test_a_run_that_did_not_check_everything_never_reads_as_no_problems(w, tested, findings, outcome, head):
    queue(w)
    report(w, tested=tested, findings=findings, summary="All good.")
    finish(w)
    run = w.store.run(RID)
    assert run.outcome == outcome
    page = (w.cfg.qa.reports / "1" / "report.html").read_text()
    assert head in page and "No problems found" not in page
    assert w.events_named("qa_published")[-1]["outcome"] == outcome


# -- the reports server ---------------------------------------------------------------------------------

def test_the_server_shows_the_list_reports_and_their_media_and_nothing_else(w):
    queue(w)
    report(w)
    finish(w)
    [shot] = list((w.cfg.qa.reports / "1" / "media").iterdir())
    port, stop = qa_report.serve(w.cfg.qa.reports, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{port}"

    def get(path: str) -> tuple[int, bytes, str]:
        try:
            with urllib.request.urlopen(base + path) as r:
                return r.status, r.read(), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            return e.code, b"", ""
    try:
        status, body, kind = get("/")
        assert status == 200 and b"Run 1" in body and kind.startswith("text/html")
        assert get("/1/")[0] == 200 and b"Reset link gives 404" in get("/1/")[1]
        assert get("/1")[0] == 200  # redirected to /1/
        assert get(f"/1/media/{shot.name}")[1:] == (PNG, "image/png")
        for refused in ("/1/instructions.md", "/1/result.json", "/1/media/../instructions.md", "/../runner.db",
                        "/1/media/reset.png", "/index.html"):
            assert get(refused)[0] == 404, refused
    finally:
        stop()


def test_the_list_of_runs_is_there_before_any_run_and_shows_queued_and_running_ones(w):
    from arceus_runner.qa import index_page
    port, stop = qa_report.serve(w.cfg.qa.reports, "127.0.0.1", 0, index=lambda: index_page(w.cfg))

    def page() -> str:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r:
            assert r.status == 200
            return r.read().decode()
    try:
        assert "No runs yet" in page()
        w.store.add_run("qa", "command", "ops", scenario=1)
        assert "Run 1" in page() and "Queued" in page() and 'href="1/"' not in page()
        w.tick()
        assert w.store.run(RID).state == "running" and "Testing now" in page()
        w.store.add_run("qa", "command", "ops", scenario=1)
        listed = page()
        assert "Run 2" in listed and "Queued" in listed
        report(w)
        finish(w)
        assert 'href="1/"' in page() and "1 problem found" in page()
    finally:
        stop()


def test_a_report_escapes_what_the_agent_wrote(tmp_path):
    view = {"n": 3, "outcome": "found", "source": "command", "requested_by": "ops",
            "findings": [{"title": "<script>alert(1)</script>", "severity": "minor", "steps": ["<b>x</b>"],
                          "evidence": [], "code": [], "url": ""}], "tested": [], "repos": []}
    page = qa_report.render_run(view, "acme", ZoneInfo("Europe/Kyiv"))
    assert "<script>alert" not in page and "&lt;script&gt;" in page and "<b>x</b>" not in page


def test_the_runs_times_are_fixed_when_it_is_prepared_and_the_brief_the_stop_and_the_record_agree(w):
    from datetime import datetime, timezone
    queue(w)
    run = w.store.run(RID)
    start = w.now.astimezone(timezone.utc)
    deadline = start + w.cfg.qa.timeout
    until = deadline - min(timedelta(hours=1), w.cfg.qa.timeout / 4)
    assert datetime.fromisoformat(run.started_at) == start
    assert (datetime.fromisoformat(run.deadline), datetime.fromisoformat(run.test_until)) == (deadline, until)
    text = dispatches(w)[0]["argv"][-1]
    assert f"stopped at {deadline:%Y-%m-%d %H:%M} UTC" in text and f"Test until {until:%H:%M} UTC" in text
    # The engine taking the run does not restart its clock, and a longer timeout set later does not move its stop.
    w.now += timedelta(minutes=10)
    w.tick()
    assert w.store.run(RID).started_at == run.started_at
    w.runner.qa.c = w.cfg.qa.__class__(**{**w.cfg.qa.__dict__, "timeout": w.cfg.qa.timeout * 3})
    w.now = deadline + timedelta(minutes=1)
    w.tick()
    run = w.store.run(RID)
    assert run.outcome == "unfinished" and f"did not finish in {w.cfg.qa.timeout.total_seconds() / 3600:g} h" in run.reason


def test_an_engine_busy_when_the_run_is_sent_does_not_move_its_times(w):
    w.set_engine(lambda s: s["next_rc"].update({"dispatch": 6}))
    w.store.add_run("qa", "command", "ops", scenario=1)
    w.tick()
    run = w.store.run(RID)
    assert run.state == "preparing" and run.deadline
    w.now += timedelta(minutes=20)
    w.tick()  # taken now: the time waited counts, as the brief composed before it says
    later = w.store.run(RID)
    assert later.state == "running"
    assert (later.started_at, later.deadline, later.test_until) == (run.started_at, run.deadline, run.test_until)


def write_plan(w: World, text: str) -> None:
    out = out_dir(w)
    out.mkdir(parents=True, exist_ok=True)
    (out / "plan.md").write_text(text)


def test_the_runner_counts_the_plan_as_it_goes_and_keeps_it_after_the_workspace_is_cleaned(w):
    queue(w)
    assert w.store.run(RID).progress is None  # not looked at before the agent has started
    w.tick()
    assert json.loads(w.store.run(RID).progress)["state"] == "none"
    write_plan(w, "## Sign-in\n- [ok] Sign in — works\n- [problem] Reset — 404\n- [ ] Sign out\n"
                  "## Catalogue\n- [blocked] Pay — no card\n- [skipped] Export\n- [ ] Search\n")
    w.now += timedelta(minutes=5)
    w.tick()
    p = json.loads(w.store.run(RID).progress)
    assert {k: p[k] for k in ("state", "total", "ok", "problem", "blocked", "skipped", "open")} == \
        {"state": "ok", "total": 6, "ok": 1, "problem": 1, "blocked": 1, "skipped": 1, "open": 2}
    assert p["planned"] == 6 and p["seen_at"] == p["planned_at"]
    # Unchanged, it is not written again: the time it shows is when it was first seen so.
    seen, changed = p["seen_at"], w.store.run(RID).updated_at
    w.now += timedelta(minutes=5)
    w.tick()
    assert json.loads(w.store.run(RID).progress)["seen_at"] == seen and w.store.run(RID).updated_at == changed
    # A check added: the plan's first size stays to say it changed.
    write_plan(w, "- [ok] a\n- [problem] b\n- [problem] c\n- [problem] d\n- [problem] e\n- [problem] f\n"
                  "- [problem] g\n")
    w.now += timedelta(minutes=5)
    w.tick()
    p = json.loads(w.store.run(RID).progress)
    assert (p["total"], p["open"], p["planned"]) == (7, 0, 6)
    report(w)
    finish(w)
    run = w.store.run(RID)
    assert run.state == "done" and not out_dir(w).exists()
    assert json.loads(run.progress)["total"] == 7


@pytest.mark.parametrize("text, state", [("Just notes, no checks.\n", "shape"), (None, "none")])
def test_a_plan_not_in_its_form_or_not_there_is_said_so_and_not_guessed(w, text, state):
    queue(w)
    if text is not None:
        write_plan(w, text)
    w.tick()
    p = json.loads(w.store.run(RID).progress)
    assert (p["state"], p["total"]) == (state, 0)


def test_the_plan_is_read_as_the_agents_file_never_through_a_link_and_only_so_far(tmp_path):
    from arceus_runner.qa import PLAN_BYTES, plan_progress
    secret = tmp_path / "secret.md"
    secret.write_text("- [ok] someone else's\n")
    (tmp_path / "plan.md").symlink_to(secret)
    assert plan_progress(tmp_path / "plan.md")["state"] == "unreadable"
    big = tmp_path / "big.md"
    big.write_text("- [ok] x\n" * (PLAN_BYTES // 9 + 100))
    p = plan_progress(big)
    assert p["cut"] and p["total"] <= PLAN_BYTES // 9 + 1
    marks = tmp_path / "marks.md"
    marks.write_text("- [x] done the GitHub way\n- [ ]\n* [OK] upper case\nok: not a line\n")
    p = plan_progress(marks)
    assert (p["total"], p["other"], p["ok"]) == (2, 1, 1)


def test_a_part_the_engine_would_not_read_again_says_so_once_with_its_objections_where_they_were(w):
    queue(w)
    report_in_parts(w)
    accepted_with_notes(w, why="STATE: COMPLETE\nVERDICT: FAIL\n1. Finding 1 names no URL.")
    rewrite(w, summary="Rewritten.")
    w.set_engine(lambda s: s["next_rc"].update({"worker-send": 2}))
    accepted_with_notes(w, why="STATE: COMPLETE\nVERDICT: FAIL\n1. The second finding has no screenshot.")
    w.tick()
    run = w.store.run(RID)
    assert run.state == "done"
    assert json.loads(run.result)["engine_review"].startswith(
        "findings.json:\n1. Finding 1 names no URL.\n\n"
        "findings-2.json:\n1. The second finding has no screenshot.\n\n"
        "findings.json changed after its review and was not reviewed again (the engine did not take it (exit 2")


def test_a_check_keeps_its_group_its_cases_its_requirement_and_its_finding(tmp_path):
    """
    Test that a check keeps its group, cases, requirement and finding number, bounded and cleaned, and that a
    check in the old shape still loads with empty new fields.
    """
    folder, dest = tmp_path / "out", tmp_path / "dest"
    folder.mkdir()
    spec = {"story": "US-2", "point": "2.3", "text": "The total shows the discount."}
    (folder / "findings.json").write_text(json.dumps({
        "tested": [{"what": "Discount code", "result": "problem", "group": "US-2 Cart", "spec": spec,
                    "cases": [{"what": "TEST10 on one item", "result": "ok"},
                              {"what": "TEST10 on two items", "result": "problem", "note": "no discount"},
                              {"what": "Expired code", "result": "weird"}, "nonsense", {"result": "ok"}],
                    "finding": 1},
                   {"what": "Points", "result": "ok", "finding": 9, "spec": {"story": 5, "text": ""},
                    "cases": [{"what": f"case {i}", "result": "ok"} for i in range(40)]},
                   {"what": "Old shape", "result": "blocked", "note": "no mail"}],
        "findings": [{"title": "No discount on two items", "spec": spec, "steps": ["a"]}]}))
    data, __ = load_findings(folder, dest)
    first, second, old = data["tested"]
    assert first["group"] == "US-2 Cart" and first["spec"] == spec and first["finding"] == 1
    assert [c["result"] for c in first["cases"]] == ["ok", "problem", "skipped"]
    assert first["cases"][1] == {"what": "TEST10 on two items", "result": "problem", "note": "no discount"}
    assert second["spec"] is None and second["finding"] is None and len(second["cases"]) == 40
    assert old == {"what": "Old shape", "result": "blocked", "note": "no mail", "group": "", "spec": None,
                   "cases": None, "finding": None}
    assert data["findings"][0]["spec"] == spec


def _loaded(tmp_path, report: dict) -> tuple[dict, list[str]]:
    folder = tmp_path / "out"
    folder.mkdir()
    (folder / "findings.json").write_text(json.dumps(report))
    return load_findings(folder, tmp_path / "dest")


def test_every_case_is_kept_and_the_run_still_passes(tmp_path):
    """
    Test that a check keeps all its cases, however many, and a run of such checks that all worked passes.
    """
    data, problems = _loaded(tmp_path, {"tested": [
        {"what": "Many", "result": "ok", "cases": [{"what": f"case {i}", "result": "ok"} for i in range(100)]}]})
    assert len(data["tested"][0]["cases"]) == 100 and data["notes"] == [] and problems == []
    assert outcome_of(data, problems, [], False) == ("passed", [])


def test_a_case_with_no_what_is_noted_but_does_not_change_the_outcome(tmp_path):
    """
    Test that a case with no readable `what` is left out and named among the notes, and the run still passes.
    """
    data, problems = _loaded(tmp_path, {"tested": [
        {"what": "Many", "result": "ok", "cases": [{"what": "one", "result": "ok"}, {"result": "ok"}]}]})
    assert len(data["tested"][0]["cases"]) == 1 and problems == []
    assert data["notes"] == ["a case of the check 'Many' has no readable `what`"]
    assert outcome_of(data, problems, [], False) == ("passed", [])


def test_a_check_links_to_the_finding_as_the_report_numbers_it(tmp_path):
    """
    Test that a check's `finding`, the agent's place in `findings`, links to that finding's number in the report,
    which skips untitled ones; that one pointing at a dropped finding links nowhere; and that a check not marked
    a problem links nowhere. Both are named in the notes, not the problems.
    """
    data, problems = _loaded(tmp_path, {
        "tested": [{"what": "B", "result": "problem", "finding": 3},
                   {"what": "Untitled", "result": "problem", "finding": 1},
                   {"what": "Fine", "result": "ok", "finding": 2}],
        "findings": [{"title": ""}, {"title": "A"}, {"title": "B"}]})
    assert [f["title"] for f in data["findings"]] == ["A", "B"]
    assert [c["finding"] for c in data["tested"]] == [2, None, None]
    assert any("'Untitled' names finding 1, but finding 1 is not in the report" in n for n in data["notes"])
    assert any("'Fine' is marked ok but names finding 2" in n for n in data["notes"])
    assert not any("'Fine'" in p or "'Untitled'" in p for p in problems)


def test_a_dangling_finding_number_is_noted_and_the_run_still_passes(tmp_path):
    """
    Test that an ok check naming a finding, and a problem check naming one that does not exist, are noted
    without changing the outcome.
    """
    data, problems = _loaded(tmp_path, {
        "tested": [{"what": "Cart", "result": "problem", "finding": 5}, {"what": "Fine", "result": "ok"}],
        "findings": [{"title": "A", "steps": ["a"]}]})
    assert data["tested"][0]["finding"] is None and problems == []
    assert data["notes"] == ["the check 'Cart' names finding 5, but finding 5 is not in the report, so the link "
                             "is not shown"]
    assert outcome_of(data, problems, [], False) == ("found", [])
    only_ok, problems = load_findings(*_rewrite(tmp_path, {
        "tested": [{"what": "Fine", "result": "ok", "finding": 1}]}))
    assert problems == [] and outcome_of(only_ok, problems, [], False) == ("passed", [])


def _rewrite(tmp_path, report: dict) -> tuple[Path, Path]:
    (tmp_path / "out" / "findings.json").write_text(json.dumps(report))
    return tmp_path / "out", tmp_path / "dest"


def test_a_case_marked_as_a_problem_with_no_finding_is_unfinished(tmp_path):
    """
    Test that a check marked ok whose case is a problem, with no finding, does not pass; with a finding, the run
    found it.
    """
    check = {"what": "Discount", "result": "ok", "cases": [{"what": "Two items", "result": "problem"}]}
    data, problems = _loaded(tmp_path, {"tested": [check]})
    assert outcome_of(data, problems, [], False) == (
        "unfinished", ["a case of a check is marked as a problem, but no finding says what the problem is"])
    found, problems = load_findings(*_rewrite(tmp_path, {"tested": [check], "findings": [{"title": "A"}]}))
    assert outcome_of(found, problems, [], False)[0] == "found"


def _qa_run_view(**overrides) -> dict:
    """
    A run's view as result.json holds it: checks of every result in three groups and one without, a finding with
    its requirement and media and one in the old shape.
    """
    spec = {"story": "US-2", "point": "2.3", "text": "The total shows <the> discount."}
    return {"n": 7, "outcome": "found", "source": "command", "repos": [],
            "tested": [{"what": "Sign-in", "result": "ok", "group": "US-1 Sign-in",
                        "spec": {"story": "US-1", "point": "1.1", "text": "A customer signs in."},
                        "cases": [{"what": "Right password", "result": "ok", "note": ""},
                                  {"what": "Wrong password shows an error", "result": "ok", "note": ""}]},
                       {"what": "Discount code", "result": "problem", "group": "US-2 Cart", "spec": spec,
                        "cases": [{"what": "On two items", "result": "problem", "note": ""}], "finding": 1},
                       {"what": "Password reset mail", "result": "blocked", "group": "US-1 Sign-in",
                        "note": "The stand sends no mail.", "cases": []},
                       {"what": "Order history", "result": "skipped", "group": "US-3 Orders",
                        "note": "Out of time.", "cases": [{"what": "First page", "result": "ok", "note": ""},
                                                          {"what": "Paging", "result": "skipped", "note": ""},
                                                          {"what": "Filter", "result": "skipped", "note": ""}]},
                       {"what": "Before the update", "result": "ok", "note": "worked"}],
            "findings": [{"title": "No discount on two items", "severity": "major", "type": qa_report.TYPE_AC,
                          "spec": spec,
                          "url": "https://staging.example.com/cart", "steps": ["Open the cart", "Apply TEST10"],
                          "failed_step": 2, "expected": "10% off.", "actual": "Full price.",
                          "evidence": [{"file": "abc.png", "caption": "Cart", "step": 2, "kind": "image"},
                                       {"file": "abc.webm", "caption": "Clip", "kind": "video"}],
                          "reproduced": 2, "attempts": 2, "code": []},
                         {"title": "Old finding", "severity": "minor", "steps": [], "evidence": [], "code": []}],
            **overrides}


def test_every_check_and_finding_is_an_accordion_with_its_cases_and_requirement():
    """
    Test that every check and finding is an accordion showing its cases, its requirement, and whether a blocked
    or skipped check was tried at all, grouped by story, with no inline style or script.
    """
    __, body = qa_report.run_body(_qa_run_view(), "acme", ZoneInfo("UTC"))
    page = _Page(body)
    assert page.tags.get("details") == page.tags.get("summary") == 7  # five checks and two findings
    assert 'id="f1"' in body and 'href="#f1"' in body
    assert "US-2 · 2.3" in body and "The total shows &lt;the&gt; discount." in body
    assert "Right password" in body and "Wrong password shows an error" in body and "2 of 2 cases ok" in body
    assert "Nothing of this check was tried." in body and "The stand sends no mail." in body
    assert "Tried 1 of 3 cases before it stopped." in body and "Out of time." in body
    assert "The tester did not list the cases checked." in body
    assert "No requirement cited" in body
    assert body.index("US-1 Sign-in") < body.index("US-2 Cart") < body.index("US-3 Orders") < body.index("Other checks")
    assert ' style="' not in body and "<script" not in body


def test_the_report_filters_by_type_and_counts_each():
    """
    Test that the report offers a filter per type with its count, and none for a type with no items.
    """
    __, body = qa_report.run_body(_qa_run_view(), "acme", ZoneInfo("UTC"))
    page = _Page(body)
    for kind, n in (("all", 7), ("finding", 2), ("ok", 2), ("problem", 1), ("blocked", 1), ("skipped", 1)):
        assert f"qa-show-{kind}" in page.inputs, kind
        assert page.labels[f"qa-show-{kind}"].endswith(f" {n}"), (kind, page.labels[f"qa-show-{kind}"])
    only_ok = _qa_run_view(findings=[], tested=[{"what": "A", "result": "ok"}])
    __, quiet = qa_report.run_body(only_ok, "acme", ZoneInfo("UTC"))
    shown = _Page(quiet).inputs
    assert "qa-show-ok" in shown and "qa-show-finding" not in shown and "qa-show-skipped" not in shown


def test_each_finding_shows_its_type_and_the_problems_filter_by_type():
    """
    Test that each finding carries its type as a tag and a class, a finding without one is of TYPE_OTHER, and the
    Problems list offers a filter per type with its count, a type with none shown as off.
    """
    __, body = qa_report.run_body(_qa_run_view(), "acme", ZoneInfo("UTC"))
    page = _Page(body)
    assert {"qa-finding", f"qa-type-{qa_report.TYPE_AC}"} in [c & {"qa-finding", f"qa-type-{qa_report.TYPE_AC}"}
                                                              for c in page.classes]
    assert {"qa-finding", f"qa-type-{qa_report.TYPE_OTHER}"} in [c & {"qa-finding", f"qa-type-{qa_report.TYPE_OTHER}"}
                                                                 for c in page.classes]
    assert qa_report.TYPE_WORDS[qa_report.TYPE_AC] in body  # the finding's own tag
    assert page.labels["qa-type-all"] == "All types 2"
    for kind in (qa_report.TYPE_AC, qa_report.TYPE_OTHER):
        assert f"qa-type-{kind}" in page.inputs and page.labels[f"qa-type-{kind}"] == f"{qa_report.TYPE_WORDS[kind]} 1"
    assert f"qa-type-{qa_report.TYPE_SECURITY}" not in page.inputs
    assert f"{qa_report.TYPE_WORDS[qa_report.TYPE_SECURITY]} 0" in page.off
    __, none = qa_report.run_body(_qa_run_view(findings=[]), "acme", ZoneInfo("UTC"))
    assert "qa-type-all" not in none and "qa-types" not in none


def test_screenshots_and_links_open_in_a_new_tab():
    """
    Test that screenshots, recordings and the finding's URL open in a new tab.
    """
    __, body = qa_report.run_body(_qa_run_view(), "acme", ZoneInfo("UTC"))
    for href in ('href="media/abc.png"', 'href="media/abc.webm"', 'href="https://staging.example.com/cart"',
                 'href="#f1"'):
        i = body.index(href)
        tag = body[body.rindex("<a", 0, i):body.index(">", i)]
        assert 'target="_blank"' in tag and 'rel="noopener"' in tag, href


def test_a_report_without_the_new_fields_still_renders():
    """
    Test that a result.json written before the new fields still renders as accordions.
    """
    view = {"n": 1, "outcome": "partial", "source": "command", "repos": [],
            "tested": [{"what": "A", "result": "ok", "note": ""}, {"what": "B", "result": "skipped", "note": ""}],
            "findings": []}
    __, body = qa_report.run_body(view, "acme", ZoneInfo("UTC"))
    assert body.count("<details") == 2 and "Other checks" not in body and "None reported." in body


def test_a_check_without_its_cases_says_so_whatever_its_result():
    """
    Test that a check whose cases were not listed says so, also when blocked, while an empty list on a blocked
    check says nothing was tried.
    """
    def body_of(check: dict) -> str:
        return qa_report.run_body(_qa_run_view(tested=[check], findings=[]), "acme", ZoneInfo("UTC"))[1]
    for result in ("ok", "blocked", "skipped"):
        body = body_of({"what": "A", "result": result, "cases": None})
        assert "The tester did not list the cases checked." in body and "Nothing of this check" not in body
    body = body_of({"what": "A", "result": "blocked", "cases": []})
    assert "Nothing of this check was tried." in body and "did not list" not in body


class _Page(HTMLParser):
    """A report page as its parts: the text of each label by its `for`, the ids of the inputs, the classes of every
    element, and how many <details> and <summary> it has."""

    def __init__(self, body: str):
        super().__init__()
        self.labels: dict[str, str] = {}
        self.off: list[str] = []
        self.inputs: list[str] = []
        self.classes: list[set[str]] = []
        self.tags: dict[str, int] = {}
        self._open: list[tuple[str, str | None]] = []
        self.feed(body)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.tags[tag] = self.tags.get(tag, 0) + 1
        self.classes.append(set((a.get("class") or "").split()))
        if tag == "input" and a.get("id"):
            self.inputs.append(a["id"])
        if tag == "label" and a.get("for"):
            self._open.append(("label", a["for"]))
            self.labels[a["for"]] = ""
        elif tag == "span" and "qa-off" in (a.get("class") or "").split():
            self._open.append(("off", None))
            self.off.append("")
        elif tag in ("label", "span"):
            self._open.append(("", None))

    def handle_endtag(self, tag):
        if tag in ("label", "span") and self._open:
            self._open.pop()

    def handle_data(self, data):
        for kind, key in self._open:
            if kind == "label":
                self.labels[key] = " ".join((self.labels[key] + " " + data).split())
            elif kind == "off":
                self.off[-1] = " ".join((self.off[-1] + " " + data).split())


def _with_filters(body: str, **checked: str) -> Styled:
    """The report page with the given filters checked (by the radios' name: qa_show="ok"; "all" otherwise), the other
    radios of each name not, and its stylesheet applied."""
    def check(tree):
        for radio in tree.iter("input"):
            name = radio.get("name") or ""
            if radio.get("type") != "radio" or not name.startswith("qa-"):
                continue
            if radio.get("id") == f"{name}-{checked.get(name.replace('-', '_'), 'all')}":
                radio.set("checked", "")
            else:
                radio.attrib.pop("checked", None)
    return Styled(body, qa_report.STYLE, prepare=check)


def test_each_filter_shows_exactly_its_items_and_lights_its_own_label():
    """
    Test the report page with its stylesheet, each filter checked in turn: every item a filter is for is visible and
    every other one hidden (a group of checks with none of its kind goes too), and the filter's own label has a colour
    of its own while the others of its row keep theirs.
    """
    findings = [{"title": f"A {kind} problem", "severity": "minor", "type": kind, "steps": [], "evidence": [],
                 "code": []} for kind in qa_report.TYPES]
    __, body = qa_report.run_body(_qa_run_view(findings=findings), "acme", ZoneInfo("UTC"))
    # The filters this report must offer: every kind of check it has, findings, and every type of finding, each with
    # "all"; each one a radio of its row and the one label that presses it.
    shows = ["qa-show-all", "qa-show-finding", "qa-show-ok", "qa-show-problem", "qa-show-blocked", "qa-show-skipped"]
    types = ["qa-type-all", *(f"qa-type-{k}" for k in qa_report.TYPES)]
    page = _Page(body)
    assert sorted(page.inputs) == sorted(shows + types)
    rest = _with_filters(body, qa_show="none", qa_type="none")  # no filter checked: what a label looks like unlit

    def label(p: Styled, radio: str):
        [one] = p.all(f'label[for="{radio}"]')
        return one
    unlit = {radio: rest.value(label(rest, radio), "color", inherited=True) for radio in shows + types}

    def lit_only(p: Styled, chosen: str, row: list[str]) -> None:
        for radio in row:
            lit = p.value(label(p, radio), "color", inherited=True) != unlit[radio]
            assert lit == (radio == chosen), (chosen, radio)
    for radio in shows:
        kind = radio.removeprefix("qa-show-")
        p = _with_filters(body, qa_show=kind)
        checks, found = p.all(".qa-checks .qa-item"), p.all(".qa-finding")
        assert checks and found
        for item in checks:
            assert p.shown(item) == (kind == "all" or kind in item.classes), (kind, item.classes)
        for item in found:
            assert p.shown(item) == (kind in ("all", "finding")), (kind, item.classes)
        for group in p.all(".qa-checks .qa-group"):
            assert p.shown(group) == (kind == "all" or bool(list(group.query_all(f".qa-item.{kind}")))), kind
        lit_only(p, radio, shows)
    for radio in types:
        kind = radio.removeprefix("qa-type-")
        p = _with_filters(body, qa_type=kind)
        for item in p.all(".qa-finding"):
            assert p.shown(item) == (kind == "all" or f"qa-type-{kind}" in item.classes), (kind, item.classes)
        lit_only(p, radio, types)


def test_notes_are_listed_with_what_was_left_out():
    """
    Test that the notes on a report are shown under what was left out of it.
    """
    __, body = qa_report.run_body(_qa_run_view(notes=["the check 'A' names finding 5"]), "acme", ZoneInfo("UTC"))
    assert "Left out of this report" in body and "the check &#x27;A&#x27; names finding 5" in body


def test_a_started_run_that_kept_no_time_limit_is_stopped_not_followed_without_one(w):
    queue(w)
    assert w.store.run(RID).state == "running"
    w.store.update_run(RID, deadline=None)
    w.tick()
    run = w.store.run(RID)
    why = json.loads(run.snapshot or "{}").get("stopping", {}).get("why") or run.reason or ""
    assert "kept no time limit" in why, (run.state, run.snapshot, run.reason)
