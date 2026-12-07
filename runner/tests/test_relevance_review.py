"""Notes on a merge request without the bot's mention, read by the relevance classifier: a sure "not for the agent"
is recorded once and wakes nothing, anything else goes to the agent as a mention does, and a classifier that gives no
answer leaves the note as with it off, to be asked about on a later poll."""

from __future__ import annotations

from datetime import timedelta

from arceus_runner.config import Secrets, SlackNotify
from arceus_runner.relevance import HEALTH, MAX_REFUSALS, SINCE, UNADDRESSED, Message, RelevanceUnavailable

from .conftest import GL_TOKEN, YT_TOKEN
from .fakes import FakeRelevance
from .harness import NOW, World, iso
from .test_relevance_ticket import SURE_FOR, SURE_NOT, UNSURE, decisions, fake, switch, w  # fake, w: fixtures
from .test_review import award_posts, eyes, fix_and_settle, later, published, sends

BOT = "@acme-agent-bot"


def say(w: World, body: str, author: str = "reviewer", **kw) -> str:
    """A note on the MR written now, after the MR was published and the classifier switched on: its discussion. The
    note's id is w.gl._note."""
    return w.gl.note(1, author, body, created_at=iso(w.now + timedelta(seconds=1)), **kw)


def thread(w: World, d: str) -> dict:
    return next(x for x in w.gl.discussions[1] if x["id"] == d)


# -- off --------------------------------------------------------------------------------------------------------------

def test_with_the_classifier_off_a_note_without_the_mention_wakes_nothing(w, fake):
    published(w)
    switch(w, None)
    say(w, "Please rename this function", path="app/login.py", line=12)
    w.tick()
    later(w)
    later(w)
    assert sends(w) == [] and fake.calls == [] and w.store.signals_of_kind("ACME-1", "review") == []
    assert not w.events_named("review_relevance", "review_signal") and HEALTH not in w.runner.health


def test_switched_on_without_its_key_a_note_wakes_the_agent_only_with_the_mention_as_with_it_off(tmp_path, secrets,
                                                                                                 fake):
    """loop.run makes no classifier without the key: a note without the mention is never read, and health warns."""
    with World(tmp_path, secrets, settings={"relevance": {"provider": "jev"}}) as w:
        published(w)
        say(w, "This should be a constant", path="app/login.py", line=12)
        w.tick()
        later(w)
        later(w)
        assert sends(w) == [] and w.store.signals_of_kind("ACME-1", "review") == []
        say(w, f"{BOT} Please rename this function")
        w.tick()
        later(w)
        [send] = sends(w)
        assert "Please rename this function" in send["argv"][-1]
        assert fake.calls == [] and not w.events_named("review_relevance")
        assert w.runner.health[HEALTH] == "warn" and w.runner.can_take()


# -- what the classifier says -----------------------------------------------------------------------------------------

def test_a_note_the_classifier_takes_for_the_agents_goes_to_it_once_with_the_bots_eyes(w, fake):
    published(w)
    later(w)
    assert HEALTH not in w.runner.health                                    # never asked yet: nothing to say
    say(w, "Please rename this function", path="app/login.py", line=12)
    note = w.gl._note
    w.tick()
    assert sends(w) == [] and eyes(w, note) == [w.gl.username]            # seen at once, sent after quiet
    later(w)
    [send] = sends(w)
    assert "- NEW, to you: reviewer: Please rename this function" in send["argv"][-1]
    assert w.runner.health[HEALTH] == "ok"
    later(w)
    w.restart()
    later(w)
    assert len(sends(w)) == 1 and len(award_posts(w)) == 1 and len(fake.calls) == 1
    [e] = w.events_named("review_relevance")
    assert e == {**e, "task_id": "ACME-1", "surface": "mr_note", "repo": "acme-platform", "decision": "for",
                 "probability": SURE_FOR, "model": "jev-1.14.0"}
    assert e["url"].endswith(f"#note_{note}") and "error" not in e
    assert [s["kind"] for s in w.events_named("review_signal")] == ["review"]


def test_a_note_the_classifier_is_not_sure_about_goes_to_the_agent_too(w, fake):
    fake.probability = UNSURE
    published(w)
    say(w, "Hmm, and the timeouts here?")
    note = w.gl._note
    w.tick()
    later(w)
    assert len(sends(w)) == 1 and eyes(w, note) == [w.gl.username]
    [e] = w.events_named("review_relevance")
    assert e["decision"] == "unsure" and e["probability"] == UNSURE


def test_a_note_the_classifier_is_sure_is_not_for_the_agent_is_recorded_once_and_wakes_nothing(w, fake):
    fake.probability = SURE_NOT
    published(w)
    say(w, "Ann, it is done, have a look")
    note = w.gl._note
    w.tick()
    later(w)
    later(w)
    w.restart()
    later(w)
    assert sends(w) == [] and eyes(w, note) == [] and award_posts(w) == []
    assert len(fake.calls) == 1                         # recorded: never asked about again, after a restart either
    [sig] = w.store.signals_of_kind("ACME-1", "review")
    assert sig.batch_id == UNADDRESSED and sig.discussion_id and sig.repo == "acme-platform"
    assert not w.store.has_pending_review() and w.store.task("ACME-1").state == "code_review"
    assert decisions(w) == ["not"] and not w.events_named("review_signal")


def test_a_classifier_that_does_not_answer_leaves_the_note_for_a_later_poll(w, fake):
    published(w)
    fake.rules.append(("", RelevanceUnavailable("timed out after 10s")))
    say(w, "Please rename this function")
    note = w.gl._note
    w.tick()
    assert w.store.signals_of_kind("ACME-1", "review") == [] and eyes(w, note) == []
    later(w)
    assert sends(w) == [] and len(fake.calls) == 2                      # asked again on the next poll
    assert HEALTH not in w.runner.health                                # one call without an answer is no news
    e = w.events_named("review_relevance")[0]
    assert e["decision"] == "unavailable" and e["error"] == "timed out after 10s" and "probability" not in e
    fake.rules.clear()                                                      # it answers again
    later(w)
    assert eyes(w, note) == [w.gl.username]
    later(w)
    assert len(sends(w)) == 1 and w.runner.health[HEALTH] == "ok"
    assert decisions(w) == ["unavailable", "unavailable", "for"]


def test_after_a_call_without_an_answer_the_classifier_is_not_asked_again_in_that_tick(w, fake):
    published(w)
    fake.rules.append(("", RelevanceUnavailable("unreachable")))
    say(w, "Please rename this function")
    say(w, "And this constant belongs in the settings")
    w.tick()
    assert len(fake.calls) == 1
    later(w)
    assert len(fake.calls) == 2
    fake.rules.clear()
    later(w)
    assert len(fake.calls) == 4 and len(w.store.signals("ACME-1", unbatched=True)) == 2


def test_a_note_the_classifier_refuses_keeps_no_note_after_it_unread(w, fake):
    """A refusal is about the one note it was asked about: the notes after it are still read, in that tick and on
    the polls after it."""
    fake.rules.append(("POISON", RelevanceUnavailable("HTTP 422: the request was refused", outage=False)))
    published(w)
    say(w, "POISON in a note TypeSafe will not take")
    refused = w.gl._note
    say(w, "Please rename this function")
    first = w.gl._note
    w.tick()
    assert fake.texts() == ["POISON in a note TypeSafe will not take", "Please rename this function"]
    assert eyes(w, first) == [w.gl.username] and eyes(w, refused) == []
    say(w, "And this constant belongs in the settings")
    second = w.gl._note
    later(w)
    assert fake.texts()[-1] == "And this constant belongs in the settings" and eyes(w, second) == [w.gl.username]
    later(w)
    [send] = sends(w)
    assert "Please rename this function" in send["argv"][-1] and "belongs in the settings" in send["argv"][-1]
    assert "POISON" not in send["argv"][-1] and eyes(w, refused) == []
    assert decisions(w) == ["unavailable", "for", "unavailable", "for", "unavailable"]  # the refused one, each poll


def test_a_note_the_classifier_keeps_refusing_is_left_as_with_it_off_without_asking_again(w, fake):
    """Asked MAX_REFUSALS times, then read as with the classifier off without a call or an event; a restart forgets
    the count, as the security screen forgets its failures, so it is tried that many times more at most."""
    fake.rules.append(("POISON", RelevanceUnavailable("HTTP 422: the request was refused", outage=False)))
    published(w)
    say(w, "POISON in a note TypeSafe will not take")
    refused = w.gl._note
    w.tick()
    for _ in range(MAX_REFUSALS + 2):
        later(w)
    assert len(fake.calls) == MAX_REFUSALS and decisions(w) == ["unavailable"] * MAX_REFUSALS
    assert sends(w) == [] and eyes(w, refused) == [] and w.store.signals_of_kind("ACME-1", "review") == []
    w.restart()
    for _ in range(MAX_REFUSALS + 2):
        later(w)
    assert len(fake.calls) == 2 * MAX_REFUSALS and sends(w) == []
    fake.rules.clear()                                                  # TypeSafe takes it now: nobody asks
    later(w)
    assert len(fake.calls) == 2 * MAX_REFUSALS and sends(w) == []


def test_one_call_without_an_answer_between_answers_is_no_news(w, fake):
    fake.probability = SURE_NOT                                         # no round: the notes are read on every poll
    published(w)
    say(w, "Ann, it is done, have a look")
    w.tick()
    later(w)
    assert w.runner.health[HEALTH] == "ok"
    fake.rules.append(("", RelevanceUnavailable("HTTP 529: overloaded")))
    say(w, "Anyone for lunch?")
    later(w)
    fake.rules.clear()
    later(w)
    later(w)
    assert decisions(w) == ["not", "unavailable", "not"] and w.runner.health[HEALTH] == "ok"
    assert [e["status_to"] for e in w.events_named("health_changed") if e["check"] == HEALTH] == ["ok"]


def test_calls_without_an_answer_for_longer_than_service_down_after_warn_in_the_same_words_until_it_answers(w, fake):
    """Measured on the runner's clock, from the first call without an answer to the latest; the words name when it
    began and why, never the seconds of a pause, so the check is written once, not on every tick."""
    down_after = SlackNotify().service_down_after                       # the example has no slack section
    published(w)
    say(w, "Please rename this function")
    began = w.now
    for i, why in enumerate(["HTTP 529: overloaded", "paused for 59s more after HTTP 529: overloaded",
                             "paused for 31s more after HTTP 529: overloaded"]):
        fake.rules[:] = [("", RelevanceUnavailable(why))]
        w.now = began + i * down_after / 2
        w.tick()
    assert HEALTH not in w.runner.health                                # a spell of exactly down_after: not yet
    fake.rules[:] = [("", RelevanceUnavailable("paused for 7s more after HTTP 529: overloaded"))]
    w.now = began + down_after + timedelta(minutes=1)
    w.tick()
    w.tick()                                                            # health is read at the start of a tick
    assert w.runner.health[HEALTH] == "warn"
    detail = w.runner.health_detail[HEALTH][1]
    assert detail == ("no answer since 2026-10-20 07:00 UTC (HTTP 529: overloaded); comments are read as with the "
                      "classifier off")
    stored = w.store.state("health")
    for _ in range(3):
        fake.rules[:] = [("", RelevanceUnavailable("paused for 3s more after HTTP 529: overloaded"))]
        w.now += timedelta(minutes=2)
        w.tick()
    assert w.runner.health_detail[HEALTH][1] == detail and w.store.state("health") == stored
    fake.rules.clear()
    later(w)
    later(w)
    assert w.runner.health[HEALTH] == "ok" and eyes(w, w.gl._note) == [w.gl.username]
    assert [e["status_to"] for e in w.events_named("health_changed") if e["check"] == HEALTH] == ["warn", "ok"]


# -- the mention ------------------------------------------------------------------------------------------------------

def test_a_note_that_mentions_the_bot_goes_to_the_agent_without_asking_the_classifier(w, fake):
    fake.probability = SURE_NOT
    published(w)
    say(w, f"{BOT} Please rename this function")
    w.tick()
    later(w)
    assert len(sends(w)) == 1 and fake.calls == [] and not w.events_named("review_relevance")


def test_a_note_left_out_and_edited_since_to_mention_the_bot_goes_to_the_agent_once(w, fake):
    fake.probability = SURE_NOT
    published(w)
    d = say(w, "The name could be better")
    note = w.gl._note
    w.tick()
    assert eyes(w, note) == [] and decisions(w) == ["not"]
    thread(w, d)["notes"][0]["body"] = f"{BOT} The name could be better: rename it to `load_user`"
    w.tick()
    assert eyes(w, note) == [w.gl.username]                                # seen at once, sent after quiet
    later(w)
    later(w)
    w.restart()
    later(w)
    [send] = sends(w)
    assert "rename it to `load_user`" in send["argv"][-1]
    assert len(award_posts(w)) == 1 and len(fake.calls) == 1
    [sig] = w.store.signals_of_kind("ACME-1", "review")
    assert sig.batch_id.startswith("review-") and "rename it to `load_user`" in sig.body


# -- what is never asked about ----------------------------------------------------------------------------------------

def test_a_note_written_before_the_mr_was_published_is_not_asked_about(w, fake):
    w.store.set_state(SINCE, iso(NOW - timedelta(days=1)))   # switched on long before
    w.restart()
    published(w)
    w.gl.note(1, "reviewer", "Written while the agent worked", created_at=iso(NOW - timedelta(minutes=1)))
    w.tick()
    later(w)
    say(w, "Written after")
    later(w)
    assert fake.texts() == ["Written after"]


def test_notes_written_while_the_classifier_was_off_are_never_asked_about(tmp_path, secrets):
    fake = FakeRelevance(SURE_NOT)                           # nothing goes to the agent: the task stays in review
    with World(tmp_path, secrets) as w:
        published(w)
        say(w, "Written before it was switched on")
        later(w)
        switch(w, fake)
        assert w.store.state(SINCE)[0] == w.now.isoformat()
        later(w)
        assert fake.calls == []
        say(w, "Written after it was switched on")
        later(w)
        switch(w, None)                                      # off: when it was switched on is forgotten
        assert w.store.state(SINCE)[0] is None
        say(w, "Written while it was off again")
        later(w)
        switch(w, fake)
        later(w)
        later(w)
        assert fake.texts() == ["Written after it was switched on"] and sends(w) == []


def test_a_note_in_a_resolved_thread_is_not_asked_about(w, fake):
    published(w)
    d = say(w, "Typo in the docstring", path="app/login.py", line=3)
    thread(w, d)["notes"][0]["resolved"] = True
    w.tick()
    later(w)
    assert fake.calls == [] and sends(w) == []


def test_a_note_in_a_thread_resolved_before_it_was_read_is_asked_about_once_the_thread_is_reopened(w, fake):
    """Reopened, the thread is open discussion again: its note is read then, and may go to the agent with 👀."""
    published(w)
    d = say(w, "Typo in the docstring", path="app/login.py", line=3)
    note = w.gl._note
    thread(w, d)["notes"][0]["resolved"] = True
    w.tick()
    later(w)
    assert fake.calls == [] and sends(w) == []
    thread(w, d)["notes"][0]["resolved"] = False
    later(w)
    later(w)
    assert fake.texts() == ["Typo in the docstring"] and eyes(w, note) == [w.gl.username]
    [send] = sends(w)
    assert "Typo in the docstring" in send["argv"][-1]


def test_the_runners_own_notes_the_hosts_and_the_review_command_are_not_asked_about(tmp_path):
    approver_token = "glpat-approver-token-789"
    fake = FakeRelevance(SURE_NOT)
    w = World(tmp_path, Secrets(tracker=YT_TOKEN, code_host=GL_TOKEN, slack=None, approver=approver_token),
              settings={"review_agent": {"enabled": True},
                        "code_host": {"approver": {"user": "acme-review-bot", "token_env": "GITLAB_REVIEW_TOKEN"}}},
              relevance=fake)
    try:
        w.gl.tokens[approver_token] = "acme-review-bot"
        published(w)
        say(w, "Arceus pushed the branch", author=w.gl.username)                           # the bot's own
        say(w, "added 1 commit", system=True)                                              # the host's
        d = say(w, "Ready to merge.\n\n<!-- arceus:review-1 -->", author="acme-review-bot")  # the code review's
        say(w, "/review mostly the migration", author="j.doe")                             # the review command
        say(w, "Can you add a test for this too?", author="acme-review-bot", discussion=d)  # the person behind it
        w.tick()
        later(w)
        [item] = fake.calls
        assert item.text == "Can you add a test for this too?"
        assert item.earlier == (Message("acme-review-bot", "Ready to merge.", own=True),)
        assert item.agent_said == "Ready to merge."
    finally:
        w.close()


def test_a_note_by_an_ignored_account_is_never_asked_about_and_a_persons_reply_to_it_is(tmp_path, secrets, fake):
    """A scanner's finding is no request, whatever the classifier would say of it; a person's reply in its thread
    is asked about with the finding before it, as any thread."""
    with World(tmp_path, secrets, settings={"code_host": {"ignore_authors": ["group_*_bot_*"]}},
               relevance=fake) as w:
        published(w)
        finding = "Bearer: javascript_lang_logger_leak - Leakage of information in logger message"
        d = say(w, finding, author="group_42_bot_7f3a", path="app/login.py", line=10)
        w.tick()
        later(w)
        w.restart()
        later(w)
        assert fake.calls == [] and sends(w) == [] and w.store.signals_of_kind("ACME-1", "review") == []
        assert not w.events_named("review_relevance", "review_signal")
        say(w, "Please keep the token out of this log line", discussion=d)
        note = w.gl._note
        w.tick()
        later(w)
        [item] = fake.calls
        assert item.text == "Please keep the token out of this log line"
        assert item.earlier == (Message("group_42_bot_7f3a", finding),)
        assert len(sends(w)) == 1 and eyes(w, note) == [w.gl.username]


# -- what the classifier reads ----------------------------------------------------------------------------------------

def test_the_classifier_reads_the_note_with_its_thread_before_it(w, fake):
    published(w)
    d = say(w, f"{BOT} Why do the retries live in the client?", path="app/api.py", line=42)
    say(w, "I wondered the same", author="anna", discussion=d)
    say(w, "They belong to the client's contract.\n\n<!-- arceus:note-0-1 -->", author=w.gl.username, discussion=d)
    say(w, "Fair, but then the timeout too", discussion=d)
    say(w, "Unrelated: lunch at noon?", author="anna")                     # a thread of its own
    w.tick()
    first, item, other = fake.calls                                         # the mention is not asked about
    assert first.earlier == (Message("reviewer", f"{BOT} Why do the retries live in the client?"),)
    assert first.agent_said == ""
    assert (item.surface, item.task_id, item.summary, item.author, item.text) == \
        ("mr_note", "ACME-1", "Fix login page", "reviewer", "Fair, but then the timeout too")
    assert item.earlier == (Message("reviewer", f"{BOT} Why do the retries live in the client?"),
                            Message("anna", "I wondered the same"),
                            Message(w.gl.username, "They belong to the client's contract.", own=True))
    assert item.agent_said == "They belong to the client's contract."
    assert item.where == "acme-platform app/api.py:42"                     # the reply sits on its thread's line
    assert other.text == "Unrelated: lunch at noon?"
    assert other.earlier == () and other.agent_said == "" and other.where == ""


def test_events_name_a_note_by_its_link_and_never_by_its_words(w, fake):
    texts = ["Please rename this function", "Anyone for lunch?", "And the timeouts?", "This one hangs"]
    fake.rules += [("rename", SURE_FOR), ("lunch", SURE_NOT), ("timeouts", UNSURE),
                   ("hangs", RelevanceUnavailable("timed out after 10s"))]
    published(w)
    for text in texts:
        say(w, text)
    w.tick()
    later(w)
    assert decisions(w)[:4] == ["for", "not", "unsure", "unavailable"]
    log = w.cfg.paths.events.read_text()
    assert not [t for t in texts if t in log]
    assert all(e["url"].startswith(w.gl.mrs[0]["web_url"]) for e in w.events_named("review_relevance"))


# -- the threads around a round ---------------------------------------------------------------------------------------

def test_a_thread_taken_on_the_classifiers_word_is_not_brought_again_as_an_open_discussion(w, fake):
    published(w)
    say(w, "Please rename this function", path="app/login.py", line=12)
    w.tick()
    later(w)
    fix_and_settle(w)
    w.yt.comment("2-1", "j.doe", "Thanks. Also see the MR")
    w.tick()
    later(w)
    assert len(sends(w)) == 2
    assert "Also see the MR" in sends(w)[1]["argv"][-1] and "Please rename this function" not in sends(w)[1]["argv"][-1]


def test_a_reply_people_wrote_to_each_other_after_a_note_taken_comes_along_with_its_thread(w, fake):
    """The agent has the first note of the thread, not the reply after it: "do as agreed on the MR" brings the thread
    whole."""
    published(w)
    d = say(w, "Move 2048 into the constants", path="app/login.py", line=12)
    w.tick()
    later(w)
    fix_and_settle(w)
    fake.rules.append(("Oleh, maybe", SURE_NOT))
    say(w, "Oleh, maybe the config rather than a constant?", discussion=d)
    w.tick()
    fake.rules.append(("as agreed", SURE_FOR))
    w.yt.comment("2-1", "j.doe", "Do it as agreed on the MR")
    w.tick()
    later(w)
    assert len(sends(w)) == 2
    text = sends(w)[1]["argv"][-1]
    assert "Do it as agreed on the MR" in text and "## Open discussions on the merge requests" in text
    assert "- ALREADY ASKED OF YOU: reviewer: Move 2048 into the constants" in text
    assert "- reviewer: Oleh, maybe the config rather than a constant?" in text
    assert decisions(w) == ["for", "not", "for"]


def test_a_reply_the_classifier_has_not_answered_on_comes_along_with_its_thread(w, fake):
    """Jev out: the reply after a note taken is no signal yet, and a ticket comment that points to it still brings
    it."""
    published(w)
    d = say(w, "Move 2048 into the constants", path="app/login.py", line=12)
    w.tick()
    later(w)
    fix_and_settle(w)
    fake.rules.append(("", RelevanceUnavailable("timed out after 10s")))
    say(w, "And the same for 4096 below", discussion=d)
    w.yt.comment("2-1", "j.doe", "See the latest in the MR thread")
    w.tick()
    later(w)
    assert len(sends(w)) == 2
    text = sends(w)[1]["argv"][-1]
    assert "See the latest in the MR thread" in text and "And the same for 4096 below" in text
    assert [s.id for s in w.store.signals_of_kind("ACME-1", "review") if "4096" in s.body] == []


def test_a_thread_the_classifier_left_out_still_comes_along_with_a_ticket_comment(w, fake):
    fake.probability = SURE_NOT
    published(w)
    say(w, "`user` should be typed `User`, not `User_`", path="app/login.py", line=12)
    w.tick()
    fake.rules.append(("Discussions have been added", SURE_FOR))           # the ticket comment is for the agent
    w.yt.comment("2-1", "j.doe", "Discussions have been added to the MR")
    w.tick()
    later(w)
    [send] = sends(w)
    assert "## Open discussions on the merge requests" in send["argv"][-1]
    assert "should be typed `User`" in send["argv"][-1] and "app/login.py:12" in send["argv"][-1]


def test_a_note_the_classifier_left_out_shows_in_its_thread_when_a_later_note_there_goes_to_the_agent(w, fake):
    """"Do what was suggested above" in the same thread: the thread goes whole, the note left out included."""
    fake.rules.append(("Oleh", SURE_NOT))
    published(w)
    d = say(w, "Oleh, shall we move the button to the right?")
    w.tick()
    say(w, "Bot, do what was suggested above", discussion=d)
    w.tick()
    later(w)
    [send] = sends(w)
    assert "- reviewer: Oleh, shall we move the button to the right?\n- NEW, to you: reviewer: Bot, do what was " \
           "suggested above" in send["argv"][-1]
    assert decisions(w) == ["not", "for"]


def test_the_thread_of_a_note_taken_on_the_classifiers_word_gets_one_reply_after_the_fix(w, fake):
    published(w)
    d = say(w, "Please rename this function", path="app/login.py", line=12)
    w.tick()
    later(w)
    sha = fix_and_settle(w)
    later(w)
    w.restart()
    later(w)
    replies = [n for n in thread(w, d)["notes"] if n["author"]["username"] == w.gl.username]
    assert len(replies) == 1 and sha[:12] in replies[0]["body"]
    assert len(sends(w)) == 1 and len(fake.calls) == 1                     # the bot's reply is never asked about
