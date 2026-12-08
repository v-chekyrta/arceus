"""What the home page shows: the factory now, from what the runner leaves behind.

Two sources, each of which can be missing, and each missing one is said, never shown as fine:
- runner.db, read-only: the tickets in work, waiting on people, the queue with whom a queued ticket waits for as its
  turn last found it (runner_state `waiting`), the background runs, the findings, and the health checks with their
  detail as the runner last wrote them (runner_state `health`);
- the runner's metrics on localhost (metrics.py): whether it answers, when it last finished a pass, the checks'
  status now, subscription usage. Until its first pass ends, a runner that answers knows none of these yet.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx
from prometheus_client.parser import text_string_to_metric_families

from arceus_runner.config import Config
from arceus_runner.db import ACTIVE_STATES, RUN_HOLDS, RUN_UNDER_WAY, ReviewStore, Task

# A pass ends at least every poll interval; this long without one means the loop is stuck in a call.
STUCK_AFTER = 15 * 60
RUN_WORDS = {"qa": ("Platform test", "Testing the platform"),
             "arch": ("Architecture review", "Reviewing the architecture"),
             "secops": ("Advisory triage", "Triaging advisories")}
STATE_WORDS = {"claimed": "Starting", "dispatched": "Agent working", "publishing": "Opening merge requests",
               "needs_input": "Question for people", "security_hold": "Held by the security screen",
               "code_review": "In code review", "failed": "Failed", "done": "Done", "stopped": "Stopped"}


# What a fix waiting for the agent carries, by its signals' kind (review.py).
FIX_WORDS = {"code_review": "the code review's findings", "review": "comments on the merge request",
             "ci": "a failed pipeline", "conflict": "a merge conflict", "ticket": "new comments on the ticket",
             "moved": "commits pushed to its branch", "closed": "a merge request closed by people"}


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def _parse(text: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat(text) if text else None
    except ValueError:
        return None
    return at.replace(tzinfo=UTC) if at and at.tzinfo is None else at


def _doing(store: ReviewStore, t: Task) -> str:
    """What a ticket's task in the workspace is doing, in a few words."""
    if t.state == "dispatched" and t.mr_urls not in ("", "[]"):
        sent = store.last_sent_batch(t.task_id)
        started, at = _parse(t.attempt_started), _parse(sent.sent_at if sent else None)
        if started and at and abs((started - at).total_seconds()) < 60:
            return "fixing what came back on its merge requests"
        return "working on it again"
    return STATE_WORDS.get(t.state, t.state).lower()


def lineup(store: ReviewStore, cfg: Config, now: datetime | None = None) -> dict:
    """Who has the shared workspace now and what takes it before the next new ticket, in the runner's own order
    (loop.Runner.tick): fixes for open MRs, `/continue`, requested code reviews, background runs in the shared
    workspace. One job at a time works there, and a new ticket starts only when none of these is left.

    {"holder": row or None, "ahead": [rows]}; a row is {kind, key, href, what, since, note}, and one ahead also has
    `short` (its name alone, for a sentence). A fix still inside
    `review_debounce` is ahead too: the runner keeps the workspace for it (Workspace.fixes_first)."""
    now = now or datetime.now(UTC)
    holder = None
    review = store.review_holding()
    run = store.run_holding()
    active = store.tasks(*ACTIVE_STATES)
    if review is not None:
        holder = {"kind": "review", "key": review.task_id, "href": f"/tasks/{review.task_id}/",
                  "what": f"code review {review.n}" + (f", asked by {review.author}" if review.author else ""),
                  "since": review.started_at or review.updated_at, "note": ""}
    elif run is not None:
        holder = {"key": "", "href": "", "what": f"{RUN_WORDS.get(run.kind, (run.kind,))[0]}, run {run.n}",
                  "since": run.started_at or run.created_at, "note": "", "kind": run.kind, "n": run.n}
    elif active:
        t = active[0]
        holder = {"kind": "task", "key": t.task_id, "href": f"/tasks/{t.task_id}/", "what": _doing(store, t),
                  "since": t.attempt_started or t.updated_at, "note": ""}

    ahead = []
    debounce = cfg.schedule.review_debounce
    for t in store.fixes_waiting():
        pending = store.signals(t.task_id, unbatched=True)
        batch = store.open_batch(t.task_id)
        kinds = list(dict.fromkeys(s.kind for s in [*pending, *(store.signals(t.task_id, batch.id) if batch else [])]))
        newest = max((at for s in pending if (at := _parse(s.seen_at))), default=None)
        first = min((at for s in pending if (at := _parse(s.seen_at))), default=_parse(batch.created_at if batch else None))
        quiet_at = newest + debounce if newest and not batch else None
        ahead.append({"key": t.task_id, "href": f"/tasks/{t.task_id}/", "kind": "fixes",
                      "short": f"Fixes for {t.task_id}'s merge requests",
                      "what": "fixes for its merge requests: " + ", ".join(FIX_WORDS.get(k, k) for k in kinds),
                      "since": _iso(first) if first else "", "note": "",
                      # Still inside review_debounce: the fixes go once nothing new has come in until then.
                      "quiet_at": _iso(quiet_at) if quiet_at and quiet_at > now else ""})
    # The MR poll goes through them oldest task first and sends the first one ready: those still inside
    # review_debounce go after every ready one.
    ahead.sort(key=lambda a: bool(a["quiet_at"]))
    for _, task_id, _ in store.pending_continues():
        t = store.task(task_id)
        if t is None or t.state == "security_hold":
            continue
        ahead.append({"key": task_id, "href": f"/tasks/{task_id}/", "kind": "continue", "what": "/continue asked",
                      "short": f"A /continue on {task_id}",
                      "since": "", "note": ""})
    for r in store.reviews("pending"):
        t = store.task(r.task_id)
        if t is None or t.state == "security_hold":
            continue
        note = "" if t.state in ("code_review", "needs_input", "failed") else "waits for the agent's own round to end"
        ahead.append({"key": r.task_id, "href": f"/tasks/{r.task_id}/", "kind": "review",
                      "short": f"Code review {r.n} of {r.task_id}",
                      "what": f"code review {r.n}" + (f", asked by {r.author}" if r.author else ""),
                      "since": datetime.fromtimestamp(r.asked_at_ms / 1000, UTC).isoformat() if r.asked_at_ms else "",
                      "note": note})
    own = {"qa": cfg.qa.workspace}
    for r in store.runs(None, "pending"):
        if r.stop_requested or own.get(r.kind):
            continue  # stopping, or works in a folder of its own: tickets do not wait for it
        ahead.append({"key": "", "href": "", "kind": r.kind, "n": r.n,
                      "short": f"{RUN_WORDS.get(r.kind, (r.kind,))[0]}, run {r.n}",
                      "what": f"{RUN_WORDS.get(r.kind, (r.kind,))[0]}, run {r.n}" +
                              (f", asked by {r.requested_by}" if r.requested_by and r.requested_by != "schedule" else ""),
                      "since": r.created_at, "note": ""})
    return {"holder": holder, "ahead": ahead}


def label(row: dict) -> str:
    """A lineup row as one phrase: "GH-12: code review 2, asked by j.doe"."""
    return f"{row['key']}: {row['what']}" if row.get("key") else row["what"][:1].upper() + row["what"][1:]


def queue_words(line: dict, queued: int, waiting: int, can_take: bool | None) -> tuple[str, str] | None:
    """Why the queued tickets have not started, as (tone, sentence), or None with nothing queued. In the order the
    runner decides: new work held at all, the workspace taken, work that goes before new tickets, tickets that wait
    for others."""
    if not queued:
        return None
    n = f"{queued} queued"
    ahead = len(line["ahead"])
    first = f"{ahead} job{'s' if ahead != 1 else ''} that go{'es' if ahead == 1 else ''} before new tickets"
    if can_take is False:
        return "wait", f"{n}, but new work is held while a health check fails"
    if line["holder"] and ahead:
        return "busy", f"{n}: the workspace is busy ({label(line['holder'])}), then {first}"
    if line["holder"]:
        return "busy", f"{n}: the next one starts when {label(line['holder'])} is done"
    if ahead:
        return "busy", f"{n}, behind {first}"
    if waiting == queued:
        return "wait", f"{n}, {'each ' if queued != 1 else ''}waiting for tickets it depends on"
    return "busy", f"{n}: the next one starts on the runner's next pass"


@dataclass
class Metrics:
    answered: bool = False
    error: str = ""
    last_tick: float | None = None
    mode: str = ""
    version: str = ""
    can_take: bool | None = None
    health: dict[str, int] = field(default_factory=dict)        # check -> 0 ok, 1 warn, 2 fail
    usage: dict[tuple[str, str], float] = field(default_factory=dict)   # (provider, window) -> percent
    resets: dict[tuple[str, str], float] = field(default_factory=dict)  # (provider, window) -> epoch
    # Per engine task id (a ticket's key, <key>.review-<n>, qa-<n>, arch-<n>), only while the runner follows it:
    steps: dict[str, tuple[str, str, float]] = field(default_factory=dict)  # id -> (stage, state, since epoch)
    active: dict[str, float] = field(default_factory=dict)    # id -> when the agent's transcript last changed
    quiet: dict[str, float] = field(default_factory=dict)     # id -> seconds quiet while the step is the agent's
    observed: dict[str, float] = field(default_factory=dict)  # id -> when the runner last read its engine files


def read_metrics(cfg: Config, timeout: float = 2.0) -> Metrics:
    m = Metrics()
    if not cfg.metrics.enabled:
        m.error = "metrics are off in config.yaml (metrics.enabled)"
        return m
    host = cfg.metrics.address if cfg.metrics.address not in ("0.0.0.0", "::") else "127.0.0.1"
    try:
        r = httpx.get(f"http://{host}:{cfg.metrics.port}/metrics", timeout=timeout)
        r.raise_for_status()
    except httpx.HTTPError as e:
        m.error = f"nothing answers on {host}:{cfg.metrics.port} ({type(e).__name__})"
        return m
    m.answered = True
    for family in text_string_to_metric_families(r.text):
        for s in family.samples:
            name, labels, value = s.name, s.labels, s.value
            if name == "runner_last_tick_seconds":
                m.last_tick = value or None
            elif name == "runner_info" and value:
                m.mode, m.version = labels.get("mode", ""), labels.get("version", "")
            elif name == "runner_can_take":
                m.can_take = bool(value)
            elif name == "runner_health":
                m.health[labels.get("check", "?")] = int(value)
            elif name == "runner_usage_percent":
                m.usage[(labels.get("provider", ""), labels.get("window", ""))] = value
            elif name == "runner_usage_resets_at_seconds":
                m.resets[(labels.get("provider", ""), labels.get("window", ""))] = value
            elif name == "runner_task_step_since_seconds" and labels.get("task_id"):
                m.steps[labels["task_id"]] = (labels.get("stage", ""), labels.get("state", ""), value)
            elif name == "runner_agent_last_activity_seconds" and labels.get("task_id"):
                m.active[labels["task_id"]] = value
            elif name == "runner_agent_quiet_seconds" and labels.get("task_id"):
                m.quiet[labels["task_id"]] = value
            elif name == "runner_engine_observed_seconds" and labels.get("task_id"):
                m.observed[labels["task_id"]] = value
    return m



def question_line(t, limit: int = 160) -> str:
    """The first line of the question a task waits on, for a list; '' when it waits on none or the record keeps an
    earlier question's words. The task's page shows it whole."""
    if t.state != "needs_input" or not getattr(t, "question", None):
        return ""
    try:
        q = json.loads(t.question)
    except ValueError:
        return ""
    if not isinstance(q, dict) or q.get("id") != t.question_id or not isinstance(q.get("text"), str):
        return ""
    line = next((x.strip() for x in q["text"].splitlines() if x.strip()), "")
    return line if len(line) <= limit else line[:limit].rstrip() + "…"


def _task(t, issue_url) -> dict:
    return {"key": t.task_id, "summary": t.summary, "state": t.state, "words": STATE_WORDS.get(t.state, t.state),
            "url": issue_url(t.task_id) if issue_url else "", "since": t.updated_at, "author": t.tag_author,
            "question_line": question_line(t), "reason": t.reason or ""}


def read_store(cfg: Config, issue_url=None) -> dict:
    """Everything the page shows from runner.db, or why it could not be read."""
    try:
        store = ReviewStore.read_only(cfg.paths.db)
    except FileNotFoundError:
        return {"error": f"no runner database at {cfg.paths.db} yet: the runner has not run with this config"}
    except RuntimeError as e:
        return {"error": str(e)}
    try:
        active = store.tasks(*ACTIVE_STATES)
        waiting = store.tasks("needs_input", "security_hold")
        review = store.tasks("code_review")
        day_ago = datetime.fromtimestamp(time.time() - 86400, UTC).isoformat()
        failed = [t for t in store.tasks("failed") if (t.updated_at or "") >= day_ago[:19]]
        queue = [d.issue_key for d in store.accepted_untaken()]
        under_way = store.runs(None, *RUN_UNDER_WAY)
        latest = {}
        for kind in ("qa", "arch"):
            done = store.runs(kind, "done", limit=1)
            if done:
                r = done[-1]
                result = json.loads(r.result or "{}")
                latest[kind] = {"n": r.n, "outcome": r.outcome, "finished_at": r.finished_at,
                                "findings": len(result.get("findings") or []), "summary": result.get("summary") or ""}
        findings = store.findings("open")
        health = store.state("health")
        line = lineup(store, cfg)
        return {
            "health": health[0] if health else {},
            "active": [_task(t, issue_url) for t in active],
            "waiting": [_task(t, issue_url) for t in waiting],
            "review": [_task(t, issue_url) for t in review],
            "failed": [_task(t, issue_url) for t in failed],
            "queue": queue,
            "lineup": line,
            "waits": {key: [w.key for w in ws] for key, ws in store.dependency_waits().items()},
            "runs": [{"kind": r.kind, "n": r.n, "state": r.state, "holds": r.state in RUN_HOLDS,
                      "label": RUN_WORDS[r.kind][0], "doing": RUN_WORDS[r.kind][1], "since": r.started_at or r.created_at,
                      "stop": bool(r.stop_requested), "by": r.requested_by} for r in under_way],
            "latest": latest,
            "findings_open": sum(1 for f in findings if not f.decision),
            "findings_decided": sum(1 for f in findings if f.decision),
        }
    finally:
        store.close()


def ago(epoch: float | None, now: float | None = None) -> str:
    if not epoch:
        return ""
    s = max(0, int((now or time.time()) - epoch))
    if s < 60:
        return f"{s} s ago"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h {s % 3600 // 60:02d} min ago"
    return f"{s // 86400} d ago"


def runner_status(m: Metrics, now: float) -> dict:
    """Whether the runner answers and passes: {tone, words, detail, stuck, starting, fresh}. Only a fresh runner's
    metrics say what is going on now; otherwise they are as old as its last pass, or not there at all."""
    stuck = bool(m.answered and m.last_tick and now - m.last_tick > STUCK_AFTER)
    starting = bool(m.answered and not m.last_tick)
    if not m.answered:
        out = {"tone": "bad", "words": "Not answering", "detail": m.error}
    elif starting:
        out = {"tone": "unknown", "words": "Starting", "detail": "its first pass has not finished yet"}
    elif stuck:
        out = {"tone": "bad", "words": "Stuck", "detail": f"its last pass ended {ago(m.last_tick, now)}"}
    else:
        out = {"tone": "good", "words": "Running", "detail": f"last pass {ago(m.last_tick, now)}"}
    return {**out, "stuck": stuck, "starting": starting, "fresh": out["tone"] == "good"}


def snapshot(cfg: Config, issue_url=None, now: float | None = None) -> dict:
    """The home page's facts and its one-line headline: (tone, words). Tones: good, busy, wait, bad, unknown."""
    now = now or time.time()
    m = read_metrics(cfg)
    db = read_store(cfg, issue_url)
    runner = runner_status(m, now)
    starting = runner["starting"]
    recorded = db.get("health") or {}
    failing = [{"check": k, "status": "fail" if v == 2 else "warn", "detail": (recorded.get(k) or {}).get("detail", ""),
                "since": (recorded.get(k) or {}).get("since")} for k, v in sorted(m.health.items()) if v]
    failing.sort(key=lambda c: c["status"] != "fail")
    mode = m.mode or cfg.mode

    tone, words = "good", "Idle: nothing is queued"
    if db.get("error"):
        tone, words = "unknown", "The runner's state cannot be read"
    elif db["active"]:
        t = db["active"][0]
        tone, words = "busy", f"Working on {t['key']}: {t['summary']}" if t["summary"] else f"Working on {t['key']}"
    elif any(r["holds"] for r in db["runs"]):
        r = next(r for r in db["runs"] if r["holds"])
        tone, words = "busy", f"{r['doing']}, run {r['n']}"
    elif db["queue"]:
        tone, words = queue_words(db["lineup"], len(db["queue"]), len(db["waits"]), m.can_take)
    elif db["lineup"]["holder"]:
        tone, words = "busy", label(db["lineup"]["holder"])
    elif db["waiting"]:
        n = len(db["waiting"])
        tone, words = "wait", f"Waiting on people: {n} ticket{'s' if n != 1 else ''}"
    if mode == "observe" and not db.get("error"):
        tone, words = "wait", "Observing: the runner takes no work (mode: observe)"
    if runner["tone"] == "bad":
        tone, words = "bad", "The runner is not answering" if not m.answered else "The runner is stuck"
    elif starting:
        tone, words = "unknown", "The runner is starting: its health and usage are not known until its first pass ends"

    usage = []
    for provider, title in (("claude", "Claude"), ("codex", "Codex")):
        for window, wtitle in (("5h", "5 hours"), ("7d", "7 days")):
            pct = m.usage.get((provider, window))
            resets = m.resets.get((provider, window))
            usage.append({"name": f"{title}, {wtitle}", "pct": pct,
                          "level": None if pct is None else "bad" if pct >= 90 else "warn" if pct >= 70 else "ok",
                          "resets": datetime.fromtimestamp(resets, cfg.schedule.tz).strftime("%a %H:%M")
                          if resets else ""})
    # Health and usage are known once the runner answers and has finished a pass; before that they are not.
    known = m.answered and not starting
    why = None if db.get("error") else queue_words(db["lineup"], len(db["queue"]), len(db["waits"]), m.can_take)
    return {"tone": tone, "words": words, "queue_why": why[1] if why else "", "runner": runner, "mode": mode, "version": m.version, "known": known,
            "metrics": m, "failing": failing, "db": db, "usage": usage, "can_take": m.can_take}
