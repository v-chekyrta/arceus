"""What a code review writes for people: its note on a merge request, its words on the ticket, the findings it sends
the author, and the reviewer's own brief."""

from __future__ import annotations

import json
import re

from arceus_runner.db import ReviewRequest, Task
from arceus_runner.integrations import Comment, IssueDetails, Note
from arceus_runner.replies import decisions_file
from arceus_runner.ticket_progress import SEPARATOR as PROGRESS_SEPARATOR
from arceus_runner.times import utc_text

AUTO_PREFIX = "auto-"      # the request the runner makes itself once the author pushed fixes

FIT_WORDS = {"rule": "the project's rule", "existing": "already done by", "needless": "plainly",
             "unasked": "asked for by nobody"}

FIX_KIND = "code_review"   # the signal that carries a review's findings to the author

# What the engine's Codex judges the reviewer's closing report by, in place of the server's rule about data changes: a
# review builds the MRs and runs their tests, which make test databases and containers by their nature, and the server's
# rule had Codex ask for an account of every table and record they made, round after round, until the review ended
# unverified. The reviewer is given the same text, so it writes to it from the start.
REPORT_CRITERIA = """\
This is the closing report of a code review: a reviewer read one or more merge requests against their ticket, built
them, ran their tests and checks, and wrote a verdict for each merge request. The report (the outcome's summary) puts
that verdict in words. The review changed no code. Judge the report by these points, and only these:

1. Each verdict follows from what the reviewer checked. "ready" needs the ticket's requirements met and the build and
   tests run and passing; a requirement not met, a test the change fails or a defect that is a
   blocker by point 3 rules it out; a suggestion does not. A verdict that the code or the reviewer's logs contradict is grounds for FAIL.
2. Every claim that something was run, passed or failed names the command and what it showed, or the file and line.
   A check that could not be run is said to be so, never called passed. What people see counts as looked at only
   when the report names the suites or the screens and states it looked at; otherwise it was not looked at.
3. A finding points to the place in the code it is about and says what is wrong there. A blocker also names the
   requirement or the working behaviour it breaks and how ordinary use reaches it; one that asks for more than the
   ticket and the people's comments do, or that only made-up input reaches, is grounds for FAIL. So is a blocker that
   the target branch already has, unless it leaves a requirement of the ticket unmet or the change makes it worse or
   easier to reach, and one reached only with a new setting the change itself adds and leaves off by default, unless
   what the ticket asks for does not work with the setting on. A "fit" finding
   names what it stands on: a rule quoted from the project's notes or a repository's CLAUDE.md or AGENTS.md, the
   existing code that already does the same job, the code in the change that does nothing or goes the long way
   round, or the change no line of the ticket or the people's comments asks for. It asks to remove the change or
   bring it in line with what is there, never to add to it; one that stands on nothing it names, or that asks for
   more than the ticket, is grounds for FAIL. A suggestion is not grounds for FAIL.
4. The report claims no more than the checks show, and the numbers it gives agree with what it lists.
5. Data and state the checks made in throwaway places (a test database, a temporary file, a container started for
   the tests) are expected: naming where they ran is enough. Counting the records or tables they made, recovering
   their contents or proving each one gone is not asked for. A change to the repositories under review, a push, or
   anything outside the machine (a real service, a shared database) is grounds for FAIL.

Do not fail the report for its style, for exact counts that do not bear on the verdict, or for checks the ticket did
not need."""

SCHEMA_EXAMPLE = """\
{"summary": "Two or three sentences for the ticket.",
 "mrs": [{"mr": "M1", "verdict": "ready", "requirements_met": true, "build": "passed", "tests": "passed",
          "checked": "make verify: 132 tests passed", "ui": "checked", "ui_checked": "…",
          "scope": [{"what": "…", "asked_by": "AC2: …"}, {"what": "…", "existing": "app/validators.py:12"}],
          "findings": [{"severity": "blocker", "file": "app/login.py", "line": 40, "text": "…",
                        "breaks": "…", "reached_by": "…"},
                       {"severity": "fit", "file": "app/forms.py", "line": 30, "text": "…",
                        "basis": "existing", "evidence": "app/validators.py:12 validate_postcode"},
                       {"severity": "suggestion", "file": "app/forms.py", "line": 12, "text": "…"}],
          "attention": [{"file": "app/accounts.py", "why": "…"}],
          "deploy": [{"file": "Dockerfile", "what": "…"}]}]}"""

TEST_WORDS = {"none": "none in the repository",
              "failed_before": "some fail, the same ones as on the target branch without this change, so not because "
                               "of it (see what was run)"}

UI_WORDS = {"checked": "looked at", "not_run": "not looked at", "none": "nothing changed"}

_TRACKER_MARK = re.compile(r"\s*\[arceus:[^\]]*\]\s*$")

def _auto_of(row) -> str:
    """The review whose fixes a request the runner made itself reviews again: auto-<commits>-<review id>."""
    return row.comment_id.split("-", 2)[2]

_when = utc_text

def attention_matches(files: list[str], patterns: list[str]) -> dict[str, str]:
    """Changed file → the `attention_paths` pattern it matches. A pattern without `/` matches the file name."""
    compiled = [(p, path_glob(p)) for p in patterns]
    out: dict[str, str] = {}
    for f in files:
        name = f.rsplit("/", 1)[-1]
        for p, rx in compiled:
            if rx.match(f if "/" in p else name):
                out[f] = p
                break
    return out

def path_glob(pattern: str) -> re.Pattern:
    """A path pattern as a regular expression: `**` crosses folders, `*` and `?` do not; case is ignored."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.IGNORECASE)


class ReviewTexts:
    """ReviewAgent's words for people (its delivery, config and store)."""

    def _mr_text(self, row: ReviewRequest, task: Task, mr: dict) -> str:
        v = mr["verdict"] or {}
        outcome = self._mr_outcome(row, task, mr)
        approval = self._approval(row, task, mr)
        head = {
            "approved": "**Code review: ready to merge.**",
            "ready": "**Code review: no problems found, but not approved.**",
            "attention": "**Code review: approved, but a person needs to look at some of its changes before merge.**",
            "changes": "**Code review: changes are needed before merge.**",
            "unverified": "**Code review: this merge request could not be confirmed.**",
        }[outcome]
        why = (f"again after the agent's fixes for {_auto_of(row)}"
               if row.comment_id.startswith(AUTO_PREFIX) else f"as {row.author} asked on the ticket")
        lines = [head, "", f"Reviewed at commit `{mr['sha'][:12]}` against {task.task_id}, {why}.", ""]
        if mr.get("stale"):
            return "\n".join([*lines, "Why:", *(f"- {r}" for r in mr["reasons"]), "",
                               "What the review found answers what people asked before that, so none of it is shown "
                               f"here. Not approved. Write `{self.rc.command}` on the ticket to review it again."])
        if v:
            met = {True: "met", False: "not met", None: "not judged"}[v["requirements_met"]]
            in_ci = mr.get("in_ci") or {}
            ran = {w: f"passed in CI ({', '.join(in_ci[w])})" for w in in_ci}
            ran |= {w: "not run, not needed for this repository" for w in mr.get("not_needed") or []}
            lines += [f"- Requirements of the ticket: {met}",
                      f"- Build: {ran.get('build') or v['build'].replace('_', ' ')}",
                      f"- Tests: {ran.get('tests') or TEST_WORDS.get(v['tests'], v['tests'].replace('_', ' '))}"]
            if v.get("ui"):
                lines.append(f"- What people see: {UI_WORDS[v['ui']]}" + (f" ({v['ui_checked']})" if v["ui_checked"]
                                                                           and v["ui"] != "none" else ""))
            if v["checked"]:
                lines.append(f"- What was run: {v['checked']}")
        lines += [f"- CI: {self._ci_words(mr['ci'])}", ""]
        blockers = [f for f in v.get("findings", []) if f["severity"] == "blocker"]
        suggestions = [f for f in v.get("findings", []) if f["severity"] == "suggestion"]
        fits = [f for f in v.get("findings", []) if f["severity"] == "fit"]
        attention = self._attention(mr)
        if outcome == "approved" and fits:
            lines.append("Approved: nothing has to change for it to work. What does not fit the project is below.")
        elif outcome == "approved":
            lines.append("Approved: the review found nothing that has to change before merge.")
        elif outcome == "ready":
            why = list(mr["reasons"])
            if approval and not approval["done"]:
                why.append(approval["detail"] or f"{self.host.label} did not take the approval")
            lines += ["Not approved:", *(f"- {r}" for r in why)]
        elif outcome == "attention":
            lines += ["Approved: the review found nothing that has to change. Before merge, a person has to decide "
                      "on or act on these:",
                      *(f"- `{f}`" + (f": {why}" if why else "") for f, why in attention)]
        elif outcome == "changes":
            failed = v and "failed" in (v["build"], v["tests"])
            if blockers or failed:
                lines += ["What has to change:", *(f"- {self._finding(f)}" for f in blockers)]
            if failed:
                lines.append(f"- The {'build' if v['build'] == 'failed' else 'tests'} failed.")
            if fits and (blockers or failed):
                lines += ["", "Also to bring in line with the project:", *(f"- {self._finding(f)}" for f in fits)]
            elif fits:
                lines += ["To bring in line with the project (nothing is broken; once the fix rounds are used up "
                          "this no longer holds up the merge):", *(f"- {self._finding(f)}" for f in fits)]
            if self._question(v):
                lines += ["", *self._question(v, "Left open for a person to decide:"), "", self._answer_words(task)]
            lines += ["", "Not approved. " + self._sent_back_words(row, task)]
        else:
            asks = not mr.get("partial") and self._question(v)
            if asks and v.get("question"):
                lines += [*self._question(v, "Question for people:", why=False), ""]
            lines += ["Why:", *(f"- {r}" for r in mr["reasons"] or ["the review did not finish"]), ""]
            lines.append("Not approved. " + (self._answer_words(task) if asks else
                                             f"Write `{self.rc.command}` on the ticket to review it again."))
        if outcome == "changes" and mr["reasons"]:
            lines += ["", *(f"Note: {r}." for r in mr["reasons"])]
        if attention and outcome in ("ready", "changes", "unverified"):
            lines += ["", "Also for a person to look at:", *(f"- `{f}`" + (f": {why}" if why else "")
                                                               for f, why in attention)]
        deploy = [(d["file"], d["what"]) for d in v.get("deploy", [])]
        if deploy:
            lines += ["", "For whoever deploys it (no decision needed before merge):",
                      *(f"- `{f}`: {what}" if f else f"- {what}" for f, what in deploy)]
        if fits and outcome != "changes":
            lines += ["", "Does not fit the project, not sent to the agent (" + self._fit_kept(task, outcome) + "):",
                      *(f"- {self._finding(f)}" for f in fits)]
        unsupported = [f for f in v.get("findings", []) if f["severity"] == "unsupported"]
        if unsupported:
            lines += ["", "Asked for without the requirement it breaks or an ordinary way to reach it, so not sent to "
                      "the agent (a person decides):", *(f"- {self._finding(f)}" for f in unsupported)]
        if suggestions:
            lines += ["", "Suggestions (not blocking):", *(f"- {self._finding(f)}" for f in suggestions)]
        return "\n".join(lines)[:60000]

    def _answer_words(self, task: Task) -> str:
        """On the MR's note: the question is answered on the ticket, and the review asked for again after that."""
        if task.people_work:
            return (f"Settle the question with the code's author on the ticket, then write `{self.rc.command}` there "
                    "again.")
        return ("Answer the question in a comment on the ticket first; once the agent has answered and the ticket is "
                f"back in Code Review, write `{self.rc.command}` there again.")

    @staticmethod
    def _question(v: dict | None, head: str = "**Question:**", why: bool = True) -> list[str]:
        """The decision an unsure reviewer leaves to people, the answers it offers, and why it asks."""
        if not v or v.get("verdict") != "unsure" or not (v.get("question") or v.get("unsure_because")):
            return []
        lines = [f"{head} {v.get('question') or v['unsure_because']}"]
        if v.get("options"):
            lines += ["", "Possible answers:", *(f"- {o}" for o in v["options"])]
        if why and v.get("question") and v.get("unsure_because"):
            lines += ["", f"Why the reviewer asks: {v['unsure_because']}"]
        return lines

    def _fit_kept(self, task: Task, outcome: str) -> str:
        """Why findings of fit stayed on the note instead of going to the agent."""
        if task.people_work:
            return "people wrote this code: its author decides"
        if not self.rc.fix_rounds:
            return "findings go back only when a person passes them on"
        if len(self.store.signals_of_kind(task.task_id, FIX_KIND)) >= self.rc.fix_rounds:
            return f"the {self.rc.fix_rounds} automatic fix rounds of this ticket are used up"
        if outcome == "unverified":
            return "the review did not confirm the merge request, so a person decides first"
        if task.state != "code_review":
            return "the task is not waiting in Code Review"
        return "they already went to the agent once for these commits, and it kept them"

    @staticmethod
    def _finding(f: dict) -> str:
        where = f["file"] + (f":{f['line']}" if f["file"] and f["line"] else "")
        text = (f"`{where}`: " if where else "") + f["text"].replace("\n", " ")
        if f.get("severity") == "blocker" and f.get("breaks") and f.get("reached_by"):
            text += f" (breaks: {f['breaks']}; reached by: {f['reached_by']})".replace("\n", " ")
        if f.get("severity") == "fit" and f.get("evidence"):
            text += f" ({FIT_WORDS[f['basis']]}: {f['evidence']})".replace("\n", " ")
        return text

    def _ticket_text(self, row: ReviewRequest, task: Task, result: dict, overall: str) -> str:
        who = self.tracker.mention(row.author)
        if result["off"]:
            given = [mr["url"] for mr in result["mrs"] if (self._approval(row, task, mr) or {}).get("done")]
            if given:
                return (f"{who}, the code review was switched off before it finished; nothing more was posted on "
                        "the merge requests. Approved before that: " + ", ".join(given) + ".")
            return (f"{who}, the code review was switched off while it ran; nothing was posted on the merge "
                    "requests and nothing was approved.")
        words = {"approved": "ready to merge, approved; the review found nothing that has to change",
                 "ready": "no problems found, but not approved (the merge request says why)",
                 "attention": "approved, but a person needs to look at some of its changes before merge "
                              "(the merge request lists them)",
                 "changes": "changes are needed before merge",
                 "unverified": "the review could not confirm it",
                 "closed": "merged or closed while the review ran; nothing posted there"}
        # A question only people can answer comes first, with how to answer it: the rest is what they read after.
        asked = [mr for mr in result["mrs"] if mr["kind"] in ("unverified", "changes") and not mr.get("stale")
                 and not mr.get("partial") and self._question(mr["verdict"])] if not result.get("stale") else []
        lines = []
        if asked:
            lines += [f"{who}, the code review needs your answer before it can pass the merge requests.", ""]
            for mr in asked:
                head = f"**Question ({mr['repo']}):**" if len(result["mrs"]) > 1 else "**Question:**"
                lines += [*self._question(mr["verdict"], head), ""]
            if task.people_work:
                lines += [f"Settle it with the code's author on this ticket, then write `{self.rc.command}` again.", ""]
            else:
                # The agent gets the comment alone, never this question: an answer of "No" would tell it nothing.
                v = asked[0]["verdict"]
                q = v.get("question") or ""
                example = (f' For example: "{q} {v["options"][0]}."' if q and v.get("options") else "")
                # Whether the answer needs a commit, and whether a fix round's own re-review ran before it, the
                # review reads the decision only when asked after the agent has answered.
                lines += [f"Answer in a comment on this ticket (not with `{self.rc.command}`): the agent gets it and "
                          "changes the code if your answer needs that. It gets your comment only, not this question, "
                          "so write the decision in full, not just a yes or no." + example +
                          f" Once the agent has answered and the ticket is back in Code Review, write "
                          f"`{self.rc.command}` again, also when it changed nothing.", ""]
            lines.append("The code review of the merge requests:")
        else:
            lines += [f"{who}, code review of the merge requests:", ""]
        for mr in result["mrs"]:
            lines.append(f"- {mr['repo']}: {words[self._mr_outcome(row, task, mr) if mr['kind'] != 'closed' else 'closed']}"
                         f". {mr['url']}")
        skipped = json.loads(row.snapshot or "{}").get("skipped") or []
        if skipped:
            lines += ["", "Not reviewed:", *(f"- {x['url']}: {x['why']}." for x in skipped)]
        if result.get("stale"):
            lines += ["", f"Not confirmed: {result['stale']}. What the review found answers what people asked before "
                      "that, so it is left out."]
        elif result["summary"]:
            lines += ["", result["summary"]]
        if result["problems"] and overall in ("unverified", "nothing"):
            lines += ["", "What got in the way: " + "; ".join(result["problems"][:5]) + "."]
        if overall == "changes":
            lines += ["", self._sent_back_words(row, task)]
        elif overall == "unverified" and not asked:
            lines += ["", f"Write `{self.rc.command}` again to repeat the review."]
        if any((mr["verdict"] or {}).get("findings") for mr in result["mrs"] if not mr.get("stale")) \
                and not result.get("stale"):
            lines += ["", "Each finding and suggestion is on its merge request, in the review's note."]
        return "\n".join(lines)

    def _compose(self, row: ReviewRequest, task: Task, issue: IssueDetails, comments: list[Comment],
                 mrs: list[dict], mr_comments: list[tuple[str, Note]]) -> str:
        """The reviewer's brief: the ticket whole, the MRs and how to answer. The same inputs give the same
        text, so a repeat is the same message for the engine and the same text for the screen."""
        bot = self.cfg.tracker.bot_user
        ws = self.cfg.paths.workspace.resolve()
        lines = [f"Code review of the merge requests of ticket {task.task_id}, asked for by {row.author}"
                 + (f" (again, on the fixes the author pushed for {_auto_of(row)})"
                    if row.comment_id.startswith(AUTO_PREFIX) else "") + ".", "",
                 "You are the reviewer. " + ("This is a review-only run for changes submitted separately" if task.people_work
                                              else "Another agent wrote this code")
                 + "; you check the changes and report what you find. You do "
                 "not fix anything: do not edit files, do not commit, do not push. Do not ask anyone a question: "
                 "nobody answers during this run. When something is unclear, decide what you can, say what you "
                 "assumed, and mark that merge request \"unsure\" instead of stopping.", ""]
        if row.request:
            lines += [f"What {row.author} asked of the review: {row.request}", ""]
        lines += ["## The ticket", "", f"{issue.key}: {issue.summary}", "", issue.description.strip() or "(no description)",
                  ""]
        tags = self.d._tags_section(self.d._ticket_tags(task), reviewer=True)
        if tags:
            lines += [tags, ""]
        lines += ["## Comments on the ticket, oldest first", ""]
        shown = [x for x in comments if x.text.strip()]
        for x in shown:
            who = "Arceus (the runner)" if x.author == bot else x.author
            text = x.text.split(PROGRESS_SEPARATOR, 1)[0] if x.author == bot else x.text
            body = _TRACKER_MARK.sub("", text).strip().replace("\n", "\n  ")
            lines.append(f"- {who}, {_when(x.created)}: {body}")
        if not shown:
            lines.append("(none)")
        lines += ["", "## Comments on the merge requests, oldest first", ""]
        for repo, n in mr_comments:
            where = f" ({n.path}:{n.line})" if n.path else ""
            when = n.created_at[:16].replace("T", " ") + " UTC" if n.created_at else "at an unknown time"
            lines.append(f"- {n.author} on {repo}{where}, {when}: {n.body.strip().replace(chr(10), chr(10) + '  ')}")
        if not mr_comments:
            lines.append("(none)")
        lines += ["", "The requirements are the description as the later comments, on the ticket and on the merge "
                  "requests, changed or narrowed it.", "",
                  "## Merge requests to review", ""]
        for m in mrs:
            lines += [f"### {m['label']} · {m['repo']}", m["url"],
                      f"Branch {m['source']} into {m['target']}, at commit {m['sha']}. In the workspace, "
                      f"`{ws / m['repo']}` is checked out at that commit; the change is "
                      f"`git diff origin/{m['target']}...HEAD` there ({len(m['files'])} files).", ""]
            checks = self._checks_hint(self.rc.checks(m["repo"]))
            if checks:
                lines += [checks, ""]
            always = self._always_attention(m["files"])
            hints = [f for f in attention_matches(m["files"], self.rc.review_hint_paths) if f not in always]
            if always:
                lines += ["Listed for a person by the runner in any case (security, secrets), so do not repeat "
                          "them in `attention` unless you have something to add: "
                          + ", ".join(f"`{f}`" for f in always) + ".", ""]
            if hints:
                lines += ["Read these with extra care (build, CI, dependencies, configuration, migrations); they go to `attention` "
                          "or `deploy` only by the rules of point 3: " + ", ".join(f"`{f}`" for f in hints) + ".", ""]
        if not task.people_work:
            lines += [f"Why the author chose what it did, if it wrote it down: {decisions_file(ws, task.task_id)}.", ""]
        lines += ["## The project's own rules", "",
                  f"Before the code, read the rules the project wrote down: its notes in `{ws / 'AGENTS.md'}` (under "
                  "\"Project notes\"), and in each repository under review its CLAUDE.md and AGENTS.md, at the root "
                  "and in the folders of the changed files, with the files they point to. They say how this project "
                  "wants its code, its tests and its merge requests; you judge by them, not by your own taste. Where "
                  "a merge request edits one of them, judge by the version on its target branch "
                  "(`git show origin/<target>:<path>`), and an edit of a rule nobody asked for is itself a finding "
                  "of fit. Where a rule and the ticket or a person's decision disagree, the ticket and the decision "
                  "win.", "",
                  "## What to check in each merge request", "",
                  "Go through every point below for the whole change of every merge request before you settle on a "
                  "verdict. The first blocker does not end the review: look on for others, in the same code and in the "
                  "rest of the change, and follow a broken behaviour through the other ways a user reaches it. Report "
                  "every blocker and every finding of fit you found, each as a finding of its own, so that the author can "
                  "fix them in one go; only suggestions have a limit. A review after a fix goes through the whole change "
                  "again, and a blocker an earlier review missed is still a blocker.", "",
                  "1. Requirements. Does the change do what the ticket asks, all of it? The requirements are the "
                  "ticket's description, acceptance criteria and design notes, as people's comments on the ticket or "
                  "the merge requests later changed or narrowed them. Read each criterion as it is written. A "
                  "decision a person wrote down is a requirement even where you would have chosen otherwise: never "
                  "ask to undo it, and do not raise it again as a suggestion from another angle. Where a criterion reads two ways and the answer changes the code, that is a "
                  "question for people (\"unsure\"), not a blocker; where the change took the wider reading and "
                  "the narrower one would do, it is a finding of fit by point 5. Missing or wrong behaviour is a "
                  "blocker.",
                  "   Do not add requirements. Validation, hardening, retries, fallbacks, ordering or concurrency "
                  "guarantees, logging, tooling and refactors that neither the ticket nor a person asked for are not "
                  "requirements, however sensible: never a blocker. What the change adds that the ticket did not ask "
                  "for is a finding of fit by point 5.",
                  "2. Build and tests. Build the project and run its tests the way the repository does it (README, "
                  "Makefile, verify.sh, CI config). Say what you ran. A repository without tests is \"none\", not "
                  "\"passed\". If something cannot run here (a service, a secret, the network), say so and use "
                  "\"not_run\". When tests fail, run the same ones on the target branch without the change "
                  "(`git stash`, then `git checkout origin/<target>`; back to the reviewed commit after). If exactly "
                  "those fail there too and the change adds no failure of its own, that is \"failed_before\": not a "
                  "blocker, say in `checked` which ones and that they fail on the target branch as well. A test the "
                  "change breaks, or one it was meant to fix and did not, is \"failed\". Never report a result you "
                  "did not see. A build or tests you could not run are \"not_run\" and by themselves no reason for "
                  "\"unsure\": judge the code as you would otherwise, and the runner decides what an unrun build or "
                  "unrun tests mean for the merge.",
                  "3. What a person has to decide before merge, and what whoever deploys it has to know. `attention` "
                  "stops the merge until a person looks, so it holds only a decision you cannot settle yourself by "
                  "reading and running the code:",
                  "   - a change of substance to a security boundary: who can do what, authentication, sessions, "
                  "secrets or credentials, input that reaches SQL, a shell or HTML;",
                  "   - a CI job or check that was removed, weakened or bypassed; privileges, exposed ports or hosts "
                  "that were widened;",
                  "   - a migration or start-up step that drops, renames, rewrites or narrows existing data or columns, "
                  "or a choice someone has to make about existing data (whose records these become, what a backfill "
                  "should write). One that only adds tables, columns or indexes is `deploy` (say: back up first);",
                  "   - behaviour other systems rely on (an API's status codes, fields or URLs) changed in a way the "
                  "ticket did not ask for or rules out;",
                  "   - a product decision the ticket left open, made in the change, that is hard to reverse later.",
                  "   `deploy` is for what whoever deploys it should know or do, when the change itself is right "
                  "as the ticket asked: an environment variable or proxy setting to set, a runtime, framework or "
                  "library upgrade the ticket asked for, a new dependency, a schema change applied at start-up that "
                  "only adds, a new health check or file the service writes, a version that is out of upstream "
                  "support and wants a follow-up. Each item says in `what` what to set, check or plan. It does not "
                  "stop the merge.",
                  "   Neither list is for changes the ticket asked for that you verified and that fit none of the "
                  "above: routine build or test tooling (a `make verify` target, test scripts, e2e setup), lock files, "
                  "styling and layout, refactors the tests cover, a development-only setting. Describe those in "
                  "`summary` if they matter; what should be better goes to `findings`. Not `attention` either: a change "
                  "that is correct and tested but sits on a hot or shared path (\"every request goes through it\", "
                  "\"a person should understand it\", \"recheck it on the next upgrade\"); a CI change that adds or "
                  "tightens a check; a fix that turns a 500 into a proper answer or closes an injection; a status, "
                  "schema or format change the ticket's own upgrade or feature brings. A missing safeguard (no foreign "
                  "key, no retention) is a finding. A known defect is a blocker or a "
                  "suggestion by the rules below, not `attention`; something you could not check makes the verdict "
                  "\"unsure\", not `attention`. "
                  "Each `attention` item's `why` is the question a person must answer before merge (\"Who should own "
                  "the existing links?\"); what you cannot put as such a question is `deploy`, `summary` or a "
                  "finding. Most merge requests have no "
                  "`attention` at all: when in doubt between the two lists, it is `deploy`.",
                  f"4. Improvements. Only what matters: bugs, missing tests for new behaviour, a clear maintainability "
                  f"problem. A preference neither the project's rules nor the code around it share is not a finding. "
                  f"At most {self.rc.max_suggestions} suggestions per merge request.",
                  "5. Fit with the project. Fit with the code around it is not style: it is what the people who keep "
                  "this code send back most. Before any finding of fit, take stock of the change and write it into "
                  "`scope` (see the verdict):",
                  "   - what the change does, group by group: a mechanism or behaviour, a new file, endpoint, "
                  "parameter, setting, dependency, script or build target, a change to shared code or defaults, a "
                  "test or fixture set. For each, `asked_by` is the line of the ticket or of a person's comment that "
                  "asks for it, quoted, or the asked-for change that cannot work without it (\"needed for AC2: ...\"), "
                  "or \"nobody\". A change that settles a question people left open, reads a criterion more widely "
                  "than its words, or guards against what the ticket does not mention is \"nobody\" too: if the "
                  "quote needs \"read as\" or \"assumed\" beside it, it is \"nobody\";",
                  "   - each new definition (function, class, type, enum, constant, validator, error format, "
                  "component, hook, endpoint): `existing` is how the code around it already does that kind of thing, "
                  "found by opening the module's files of that kind (its validators, helpers, constants, errors, "
                  "components): the closest definition doing the same job, or else the established shape for that "
                  "kind (validators that raise the framework's validation error with a code, one error format, one "
                  "way to build a query), as `file:line`, or \"none\".",
                  "   The findings of fit follow from that list, the largest first: a mechanism nobody asked for "
                  "outweighs any comment or constant out of place, so never report the small ones and leave the large "
                  "one out. A finding of fit (`severity` \"fit\") is one of these, and `basis` says which, with "
                  "`evidence` to back it:",
                  "   - \"rule\": it breaks a rule the project wrote down (above); `evidence` quotes the rule and "
                  "names the file it is in;",
                  "   - \"existing\": it solves a job its module already solves another way, or in a shape of its "
                  "own where the module has an established shape for that kind of thing (a validator, helper, type, "
                  "enum or error format of its own beside the existing ones), changes one of two places that do "
                  "the same job (two forms, two endpoints) and leaves the other behind, or changes what is shown or "
                  "returned while the tests' mocks, fixtures or screenshot baselines still hold the old version; "
                  "`evidence` is the existing code to follow, `file:line`. Name the existing code to follow;",
                  "   - \"needless\": code in the change that does nothing (a guard nothing reaches, a check made "
                  "twice, a default that is never used) or takes the long way round where the plain form does the "
                  "same (a generic helper, comprehension or layer for two fixed cases); `evidence` is the plain form;",
                  "   - \"unasked\": a group your `scope` marks \"nobody\" that is more than a line or two (a "
                  "mechanism, tooling, a refactor, a setting, a change to shared code or defaults wider than the "
                  "ticket needs); `evidence` is what it changes beyond the ticket and what the smaller change that "
                  "meets the ticket leaves out. Where the change took the wider of two readings nobody settled, the "
                  "extra is this finding, not a question: the smaller change is the default, and people widen it if "
                  "they want. \"unsure\" is for what even the smaller change leaves open.",
                  "   A finding of fit asks to remove the change or bring it in line with what is there, never to add "
                  "to it. Only what a careful maintainer of this project would send back, one finding per thing. "
                  "What the rules leave open and the code around it does both ways is taste, not a finding. A "
                  "person's decision on the ticket or the merge requests settles a thing: never a finding against "
                  "it. " + ("Findings of fit are notes for the people who wrote the code" if task.people_work else
                            "A reason in the author's decisions file is not a person's decision, but say it in the "
                            "finding. Findings of fit go back to the author before approval")
                  + "; they are not blockers unless they also break something by the rules below.",
                  "6. What people see. When the change alters anything a person sees or operates (a page, a "
                  "component, a dialog, a message, copy, layout, keyboard or screen-reader use, an email), look at it, "
                  "not only at its code. Run the repository's own suites that drive it (end-to-end, visual, "
                  "accessibility) for what changed, and open the changed screens yourself in a browser (the "
                  "repository's Playwright or a headless Chromium in a throwaway container) in the states the ticket "
                  "names: the empty, the error and the filled state, at a phone and a desktop width or at the widths "
                  "the project's rules or test config use. Where the look is not meant to change, compare with the "
                  "target branch. Screenshot baselines that pass only within a tolerance while showing the old text "
                  "are a finding. What is wrong on screen is a blocker when it breaks a requirement or what worked on "
                  "the target branch (a column pushed off the screen, a control a screen reader no longer finds by "
                  "its visible label, an error the form no longer shows). Say in `ui_checked` what you ran and looked "
                  "at, or why you could not. An API, a job or a script that no person operates directly is not this "
                  "point.", "",
                  "A blocker is something that must change before merge, and you can say both of these about it:",
                  "- what it breaks: a requirement by point 1 (quote the ticket or the comment) or behaviour that works "
                  "on the target branch;",
                  "- how ordinary use reaches it: the steps a real user, a producer in these repositories or a "
                  "service the system works with takes in the setup the ticket describes, ending in the wrong result; "
                  "for a test the ticket requires that is missing entirely, where the ticket requires it.",
                  "What only made-up input reaches (a database row nothing writes, a payload no producer sends, a "
                  "value the code's own checks already refuse), or a race that needs several unlikely things to "
                  "happen at once, is a suggestion: say what would make it reachable. A race that ordinary use runs into, "
                  "or one the ticket asks to guard against, can be a blocker.",
                  "Two more kinds of defect are a suggestion, however real:",
                  "- one the target branch already has: check it there (`git show origin/<target>:<path>`, or run it) and "
                  "say so. It is a blocker only when it leaves a requirement of the ticket unmet, or when the "
                  "change makes it worse or easier to reach;",
                  "- one that is reached only with a new setting the change itself adds and leaves off by default: say that "
                  "it has to be fixed before the setting is turned on. It is a blocker when what the ticket asks for does "
                  "not work with the setting on. A setting the target branch already has may be on somewhere: what the "
                  "change breaks behind it is judged as any other regression.",
                  "Neither takes anything off `attention`: what point 3 leaves to a person still goes there. "
                  "Tests that exist and pass but "
                  "could be stronger are a suggestion. Everything else is a suggestion and does not stop the merge. "
                  "A blocker without both is not counted as one: the runner leaves that merge request to a person "
                  "instead of sending it back to the author.", "",
                  "## Your verdict", "",
                  f"Write it to {self._verdict_file(row)} as JSON, one entry per merge request:", "", "```json",
                  SCHEMA_EXAMPLE, "```", "",
                  "- `verdict`: \"ready\" (meets the ticket, no blocker, and the build and tests you could run "
                  "passed or fail only as they did before; findings of fit and suggestions leave it ready), \"changes\" "
                  "(at least one blocker), or \"unsure\" (reading the code, you could not tell whether it is right). A question "
                  "only people can answer, such as a product decision the ticket leaves open, makes it \"unsure\", "
                  "not a blocker: the runner then asks people instead of sending it to the agent.",
                  "- `unsure_because`: with \"unsure\", what you could not tell and why, in a sentence a person can "
                  "check (\"whether the retry is safe: it depends on the payment provider's idempotency, which is "
                  "not in the repository\"); it is the reason the note gives.",
                  "- `question` and `options`: with \"unsure\", the one decision people have to make, as a question "
                  "ending in \"?\" that someone who has not read the code can answer (\"Should an imported link keep "
                  "its own expiry?\"), and 2 to 4 answers they can pick, each saying in a line what the "
                  "code would then need (\"No: lock the expiry field for imported links\", \"Yes: leave the code as it "
                  "is\"). The ticket comment starts with them, so the person asked sees what to answer.",
                  "- `requirements_met`: true or false. `build` (passed, failed, not_run) and `tests` (passed, failed, "
                  "failed_before, not_run, none): what you saw yourself.",
                  "- `checked`: the commands you ran and what they showed, in a line or two.",
                  "- `ui`: by point 6, \"checked\" (the change alters what people see and you looked at it), "
                  "\"not_run\" (it does and you could not; the runner then does not approve until a person looks, "
                  "so judge the rest as usual) or \"none\" (nothing a person sees changed). `ui_checked`: what you "
                  "ran and looked at, or why you could not.",
                  "- `scope`: by point 5, one entry per group of the change (`what`, `asked_by`) and per new "
                  "definition (`what`, `existing`).",
                  "- `findings`: `severity` is \"blocker\", \"fit\" or \"suggestion\"; `file` and `line` when it is "
                  "about a place in the code. A blocker also has `breaks` (what it breaks) and `reached_by` (how "
                  "ordinary use reaches it); a finding of fit has `basis` (rule, existing, needless or unasked) and "
                  "`evidence` by point 5, and without them counts as a suggestion.",
                  "- `attention`: what a person has to decide before merge, by point 3, each `why` the question they "
                  "must answer; an empty list when there is nothing.",
                  "- `deploy`: what whoever deploys it should know or do, by point 3; an empty list when there is "
                  "nothing.",
                  "- `summary`: a few sentences for the ticket.",
                  "",
                  "Your closing report (the outcome's summary) is checked by Codex against the code and your logs, "
                  "and a report it does not accept is never approved. Say only what you verified, each claim with "
                  "its evidence: the command and what it showed, or the file and line. Leave out what does not bear "
                  "on the verdict. Anything you ran that changed data or state (a database you seeded, a container "
                  "you started, a file you wrote) runs somewhere throwaway; say where. Codex judges the report by "
                  "this:",
                  "", REPORT_CRITERIA, "",
                  f"Write in English. The runner reads the file and posts the result; you cannot post on "
                  f"{self.tracker.label} or {self.host.label} yourself. Then finish with the outcome "
                  "succeeded_research and the same summary. Never end with needs_input or blocked."]
        return "\n".join(lines)
