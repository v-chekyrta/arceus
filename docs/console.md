# The web console

One address with a sign-in for everything people do with the factory, instead of SSH tunnels. It runs on the VM
in Docker beside the observability stack and is set up by `setup.sh` (the `console` phase).

## How it is put together

```
browser ──https──▶ load balancer (ends TLS) ──http──▶ nginx :console.port ──▶ console 127.0.0.1:8180
                                                          │
                                                          └─ /grafana/ ─▶ Grafana 127.0.0.1:3000, once the console says who asks
console ──reads/writes──▶ ~/arceus/data: runner.db, config.yaml, console/console.db
console ──reads──▶ the runner's metrics (127.0.0.1:9464)
```

- **The console** (`runner/src/arceus_runner/console`) is part of the runner's package and is built into an image
  of its own (`console/Dockerfile`) from the same source, on the same Ubuntu as the VM, so it opens `runner.db`
  with the same SQLite as the runner. It runs as the run user, with a read-only root, no capabilities and
  `no-new-privileges`; it has no sudo, no Docker socket and no D-Bus.
- **What it sees.** The data folder at its own path, because SQLite keeps `runner.db`'s journal beside it. Every
  file or folder there that holds a credential is replaced by an empty one: `secrets.env`, `bulava.env`, any
  `*.env` or `secrets*`, `grafana-admin-password`, keys, `google/`. Setup lists them from the folder each time it
  runs; a new secret file put there later is hidden from the next `setup.sh` on, and `setup.sh --check` shows the
  `console` phase as `todo` until then. Report folders that `config.yaml` puts outside the data folder are mounted
  read-only, never the run user's home, a folder above it, its hidden folders or the machine's own folders
  (`/etc`, `/var`, `/usr`, `/opt/arceus-*` and the like); setup says so and leaves such a folder out.
- **What the container protects, and what it does not.** On the host the console would run as the run user,
  with its rights (sudo too, where that user has it). In the container a bug that reads files (a path the code did not mean to open) finds
  no sudo and no tokens: `secrets.env` and the rest are empty there, the home's folders are not mounted at all.
  What it does not stop is someone who runs code in the console's process. The console may write `config.yaml`
  and `runner.db`, and both steer the runner: `health.devstack_check` is a shell command the runner runs,
  `tracker.url`/`code_host.url` decide where its tokens go, and a run's brief in `runner.db` reaches the agent,
  which has the run user's rights. Treat the console's process, and an **admin** account (which may change those settings), as
  control of the VM; give the admin role accordingly, and keep its passwords long.
- **The security boundary is still the VM.** The agents run as the same user (`docs/security.md`): they
  can read `console.db` and change anything the console can. The console keeps strangers out; it does not keep
  the agents in. People with the QA or architect role write instructions the agent follows (the test and review
  instructions); the architecture reviews' decision notes are screened, those files are not.

## Its data

The console works with two SQLite databases in the data folder, both opened directly (no API in between, no
copy):

- **`console/console.db`, its own.** People and roles, sessions, invitations and reset links, failed sign-ins,
  the journal of what people did, and every version of `config.yaml` and of the instruction files saved from the
  console. Only the console writes it, and it migrates it itself.
- **`runner.db`, the runner's, shared.** The pages read the runner's state from it (tasks, runs, findings, the
  health it recorded, the config it started with) with read-only connections. The console also writes into it,
  and only what a person decided: a test run or an architecture review queued or asked to stop, a decision on a
  finding. The host's executor, as the run user, sets and lifts the drain before an engine restart. The console
  never migrates `runner.db`: it writes only when its schema is the one this code knows (the runner and the
  console come from the same setup), and otherwise says the two are of different versions.

`config.yaml` and the instruction files stay files; the console edits them in place. Operation requests and their
output are files too (`console/ops`), with the host's own ledger in `/var/lib/arceus/ops`.

**Backups.** A backup of `runner.db` alone keeps the work, not the people: keep `console/console.db` as well.
Both run in WAL mode, so copy them with SQLite's own backup while they are in use
(`sqlite3 runner.db ".backup /backup/runner.db"`), not with `cp` of the file alone.

## Turning it on

In `config.yaml`:

```yaml
console:
  enabled: true
  public_url: https://console.example.com   # the address people open
  port: 80                                  # what nginx listens on; the load balancer forwards public_url here
  # listen: 172.18.0.1                      # the address it listens on; unset: every address of the machine
  tls: false                                # true: the load balancer talks HTTPS to nginx (see below)
  trusted_proxies: [10.0.0.0/8]             # who may say who the visitor is (X-Forwarded-For)
```

Some load balancers talk HTTPS to their backends even on port 80. A Kubernetes ingress with
`backend-protocol: HTTPS` does: nginx then sees a TLS handshake where it expects HTTP, answers 400, and the
visitor gets a 502. `tls: true` makes nginx speak TLS on `port` with a certificate setup makes for it once
(`/opt/arceus-console/tls`, ten years). Such load balancers do not check the backend's certificate. The other way
out is to have the load balancer talk plain HTTP to the backend.

nginx runs in the host's network and listens on `port` on every address of the machine. That suits a load
balancer elsewhere, with the machine's firewall closed to everyone else. When the reverse proxy runs on the
same machine in Docker (Traefik, Caddy) and nothing filters the machine's ports, set `listen` to the gateway of
the proxy's Docker network (`docker network inspect <net> -f '{{range .IPAM.Config}}{{.Gateway}}{{end}}'`): the
proxy reaches nginx there, and the port is not open on the public address. The proxy is then in
`trusted_proxies` (its network, for example `172.18.0.0/16`).

Then `sudo ./setup.sh` (or `--phase console`). The first admin comes from the server:

```bash
/opt/arceus-runner/venv/bin/arceus-runner console invite --admin you@example.com
```

It prints a one-time link (48 hours). Open it, choose a name and a password, and sign in.

To check an installation from outside and over SSH (HTTPS, the cookie, closed inner ports, the services, the
console reading the VM's own database, the operations it ran, nothing failed since a moment, an owner's
invitation; exits 0 only if all of it holds):

```bash
bash setup/checks/console-live.sh https://console.example.com user@vm -p 22 --owner you@example.com --since 2026-11-08T23:20
```

While the console is on, the runner serves no report pages of its own on `qa.port`, `architect.port` and
`secops.port`: the Slack notice of a finished test run, architecture review or triage run, and `arceus-runner qa`,
`arch` and `secops`, link the report's page in the console (`public_url` + `/qa/<n>/`, `/architecture/<n>/` or
`/secops/<n>/`). Signed out, the link opens the sign-in and then that report.

## Home

What the factory does now, in one line at the top: working on a ticket (and which), running a platform test or
an architecture review, idle, waiting on people, held by a failing health check, queued tickets that all wait for
tickets they depend on, queued tickets behind a code review or other work, observing, or that the runner does not
answer. Under it: whether the runner answers and when it last finished a pass, the queue (a ticket that waits for
tickets it depends on names them, and a line says why the queue has not started: the job in the workspace and how many
go before new tickets, with a link to **Tasks**), the tickets
waiting on people, those in code review, what runs now, the latest test run and architecture review, the health
checks that fail with their reason, and Claude's and Codex's subscription usage. Every ticket's key opens its page
under **Tasks**, every run its page under **Test runs**, **Architecture** or **Advisory triage**.

The queue holds only the tickets the runner may still take. One its turn let go for good (the tag removed, moved out of
the queued state, the tag's author no longer in `allowed_users`, deleted: [task-lifecycle.md](task-lifecycle.md),
step 2) leaves it, on Home, under **Tasks** and in the count of the headline, also after the runner restarts; it comes
back only when someone on the list sets the tag again. Without a task of its own such a ticket has no page.

Whatever cannot be read is said as such, never shown as fine: no database yet, metrics off or not answering, a
runner that has not finished its first pass ("starting"), a pass that ended more than 15 minutes ago ("stuck"), a
`config.yaml` that does not load.

## Tasks

**Tasks** lists the tickets the runner has queued and every task it has taken, newest change first: development,
research, and people's merge requests it was asked to review. A queued ticket that waits for tickets it depends on
says for which, and why each is not ready.

Above the queue, **Workspace** shows the one job that works in the shared workspace now (a ticket's task and what it
does, a code review and who asked for it, or a test run or architecture review) and, in the order the runner takes
them, everything that goes before a new ticket: fixes for open merge requests (with what they carry: the code review's
findings, comments, a failed pipeline, a merge conflict; and, while `review_debounce` runs, when they go), `/continue`
requests, requested code reviews, and test runs or architecture reviews that work in the shared workspace. Each says
since when it waits. Under **Queued**, one line says why the queue has not started: new work held by a failing health
check, the job in the workspace and how many go after it, the work ahead, or the tickets they depend on.

A ticket opens at `/tasks/<KEY>/` and shows:

- **Why it is where it is**, in words: queued (and behind what, or waiting for tickets it depends on: each with why
  it is not ready and the parent the link is on when it is a parent's, as the ticket's last turn found them, in the
  words of the ticket's comment), held by a failing health check, an engine restart or mode `observe`, the agent
  working, the checks or Codex at work, a subscription window used up (always the whole factory's, never this
  task's spend), opening merge requests, waiting for an answer on the ticket, held by the security screen, waiting
  for people to merge, failed (with the reason, and until when `/continue` resumes it), stopped, done. Whom a
  ticket waits for is known again only once its turn comes after the runner restarts: until then it reads as
  queued.
- **The agent's question**, whole, with its options, beside a link to the ticket where it is answered.
- **Now:** the engine's step and since when, when the agent last wrote anything, and whether the runner answers.
- **Limits:** the time left to answer before `needs_input_fail_after` ("no deadline" for the agent's conclusion
  that nothing needs changing, which waits until the ticket is closed or someone replies), and the review rounds and CI repairs used
  against their limits, as the runner counts them with the `config.yaml` it started with.
- **Progress:** the attempt's story as the ticket's Progress section tells it
  ([task-lifecycle.md](task-lifecycle.md#following-the-task)). An agent that has written nothing for longer than
  `limits.agent_quiet_after` while it has the turn is said plainly at the top.
- **Merge requests,** one per repository, each with the commit Codex passed; **code reviews** asked for on the
  ticket; and **the security screen's hold** (what kind of text was held and the commands a reviewer answers on
  the ticket, never the text itself).

Live figures come from the runner's metrics and are as old as its last pass; when they are out of date, or the
runner has not read the task's engine files lately, the page says so. The page follows the task every 15 seconds
without a reload, replacing only the parts that changed, so a question being read stays still. Nothing on the page
acts: answers, `/continue` and security decisions stay on the ticket.

## Test runs

**Test runs** lists the test scenarios ([qa.md](qa.md)) with their schedule in words and when each is next due, and
below them every run, newest first. People with the QA role and admins make, rename, reschedule and delete
scenarios, edit each scenario's instructions (which nobody else can open, since they hold the test accounts), and
start and stop runs. A save of a scenario's name or schedule over one someone changed since the page was opened is
refused: the page shows the name and schedule saved now and keeps the person's own changes in the form.

A queued or running run opens at `/qa/<n>/` as where it is: what it waits for, or its step, the agent's activity,
the time it has run, when its agent stops testing and its time limit, and its test plan as the runner last counted
it (checks done out of all, each result's count). The page never estimates when a run ends. A finished run opens
as its report. Only the report's own files are served, never the run's copy of the instructions.

## Architecture

**Architecture** lists the reviews and a count of open, decided and fixed findings; **All findings** shows every
finding kept. A review queued or under way opens at `/architecture/<n>/` as where it is, as a test run does. A
finished review opens as its report. Each finding shows Codex's second check apart from the person's decision.

People with the architect role and admins decide: **Accept the risk** or **False positive**, each with a reason,
or **Take the decision back**. The finding shows who decided, when and why, and every decision before. If someone
else decided since the page was opened, the second decision is refused and the page says what stands now. The next
review gets the reason only after the security screen cleared it ([architect.md](architect.md)). Architects also
start and stop a review and edit the review instructions (`/architecture/instructions/`).

## Advisory triage

**Advisory triage** lists every triage run ([secops.md](secops.md)), newest first, with its result or its step and
who or what started it. A run queued or under way opens at `/secops/<n>/` as where it is; a finished one opens as
its report: each advisory with its verdicts by repository, their evidence and links into the code, and whether each
went to the register.

It is for reading only. A run is started with `arceus-runner secops run` or by `secops.schedule` and stopped with
`secops stop`, on the server. Admins edit the team's notes on its stack under **Triage notes**
(`/secops/instructions/`).

## Project notes and instructions

**Settings** opens with the project's notes ([agent-instructions.md](agent-instructions.md)): whether the agent
can be given what the file holds now (its size against the runner's limit), and whether it was changed on the
server since the last save here. Operators see it; admins edit it under **Edit** (`/settings/project-notes/`).
With `paths.project_notes` not set there is nothing to edit, and the page says how to set it.

The project's notes, a scenario's instructions, the review instructions and the triage notes share one editor:

- it edits the file the runner reads, so a change made over SSH is what the next task gets and what the editor
  opens; edit in one place at a time;
- it checks the text by the runner's own rules before it writes, so a save never stops the next task or run;
- a save over a version that changed meanwhile is refused with the difference shown;
- every saved version is kept with who saved it and opens again as a draft;
- a task or run keeps the text it started with, so a save reaches the next one only.

A file the editor cannot hold (a symbolic link, over 1 MB) is edited on the server. A file outside the data folder
is seen read-only: keep the edited ones in the data folder, as the defaults do. The server's notes
(`config/agent-notes.md`) are shown, never edited: they change through Arceus' own review.

Older addresses lead to the current pages: `/qa/instructions/` to the first scenario's instructions, `/instructions/`
to the project's notes in Settings (or home for whoever does not see Settings), and `/instructions/project-notes/`
and `/instructions/secops/` to the project's notes and the triage notes, keeping a version's link and a form's
save.

## Settings

**Settings** is `config.yaml` as a form, a page per section, with every setting of the runner's schema at its
current value or its default. A map or an optional block is edited as YAML in place, and the whole file can be
edited as YAML too.

Admins change it in two steps. **Check the change** shows the exact difference in `config.yaml`, the runner's own
verdict on it (a value it would refuse cannot be saved) and what it needs to take effect: a runner restart, or, for
`console`, `paths`, `metrics`, the engine's checks and a reports or instructions folder moved outside the data
folder, `setup.sh` and then a restart. **Save** rewrites only the lines of the settings that changed, so comments,
order and formatting stay. If `config.yaml` changed since the page was opened, nothing is written: the page shows
what changed on the server and the person's own changes on top of it. Saving restarts nothing.

**History** lists every version saved from the console with who saved it and why, and which one is in the file now
and which one the runner runs with; any version opens again in the editor. Settings says when the file has changed
since the runner started and needs a restart to apply.

Operators see all of it read-only. Nobody else opens it. Secrets are not in `config.yaml` (only the names of the
variables in `secrets.env`), and the console never reads `secrets.env`: a setting that needs a secret is checked and
saved whether the secret is there or not, and the runner then does not start until it is, so the secret goes in first.
TypeSafe's key goes in before `relevance.provider: jev` too, though without it the runner starts all the same: it
reads comments as with the classifier off, and its health warns on the home page until the key is there and the
runner restarted ([task-lifecycle.md](task-lifecycle.md#comments-meant-for-the-agent)).

## Assistant

**Settings → Assistant** is the project's assistant ([assistant.md](assistant.md)) on one page. Operators see it;
admins change it.

- **How it is now:** its service, Slack (the workspace and the bot, or why it is not connected), who pays for its
  Claude and how its last reply went, the web chat. The assistant writes this status itself every 30 seconds; a
  status not kept up is shown as unknown, with what was last seen and when.
- **Saved is not applied:** when the file differs from the one the assistant started with, **Restart to apply**
  (operators and admins) runs the host's `restart-assistant` operation.
- **Who talks to her, and who pays:** the web chat's people, the Slack audience, who may have tickets made, whom
  she calls, and what her replies run on.
- **Keys, write-only:** `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `SLACK_APP_TOKEN`, `SLACK_BOT_TOKEN`,
  `YOUTRACK_TOKEN`. An admin sets, replaces or removes a key; the page shows only whether each is set, since when
  and by whom. The host's executor writes it into the data folder's `assistant.env` (mode 600); the console never
  reads that file, and no log names the value. A Slack token restarts the assistant; the other keys apply to her
  next reply.
- **Its settings** are the `assistant:` section, through the same Check → Save and History. What would run code or
  read files into what she says (`claude_bin`, `ticket_engine`, `home`, `secrets`, `persona_file`,
  `knowledge_file`, `port`) is set on the server only; `enabled`, `web` and `port` are applied by setup.
- **The web chat** is on only where nginx routes `/assistant/` to her, which setup writes from `assistant.web`; a
  restart does not. When nginx does not route as the saved settings say, the page asks for **Run setup**.

## Operations

**Operations** restarts the runner and the engine and runs setup. The console has no root, so it writes a request
and a root service on the host (`arceus-ops`) checks it against a fixed list and runs it. Operators restart the
runner and the engine and run the setup check; only admins run setup. One operation at a time: a request while one
is under way is refused, with the reason. When the host's executor has not reported for 90 seconds, the page says
it is not answering and starts nothing.

Before an operation, the page names the services it touches and the work under way. Afterwards the operation's
page shows its state and output as they come, its result and the service's health after it; a reload or a restart
of the console loses nothing, and setup can rebuild the console while it runs. An operation cut off without a
result (a reboot, a killed process) is shown as **interrupted**, never as a success, and is not run again.

**Restart the engine when it is idle.** Restarting the engine ends its tasks' sessions, so the operation first
asks the runner to start nothing new in the engine: no new tickets, follow-ups, code reviews or runs, which wait
and start later. A run that waits past its own time limit ends without having started. While the runner is running,
the operation waits for it to confirm the request, and without that confirmation within 10 minutes it ends and
restarts nothing; when the runner is stopped, nothing else starts work in the engine, so it goes on without one.
It then waits for the engine's running tasks to end, however long they take, showing which ones, and restarts
`bulava-engine`. While it waits it can be cancelled. Either way the runner takes work again
afterwards, also when the machine restarted mid-operation.

**Restart the runner** restarts it straight away. A task in work keeps going, since its session belongs to the
engine. The operation is done once the runner is up again and has recorded the `config.yaml` it started with.

## Grafana

**Monitoring** opens Grafana at `/grafana/` on the console's address, in a new tab, as do the dashboards' links on Home. nginx asks the console who the visitor is
before each request; without a session it sends them to the sign-in, and from there back to the dashboard they
opened (its path; its time range starts over). Grafana gets the person's email in
`X-WEBAUTH-USER`, as a Viewer, or an Admin for the console's admins, and makes their Grafana user on the first
visit. nginx writes those headers from the console's answer over anything the browser sent, and Grafana takes
them only from 127.0.0.1. Reaching Grafana over an SSH tunnel instead is in
[setup/README.md](../setup/README.md#watching-it-grafana).

## People and roles

Anyone can ask for an account on the sign-in page; it waits until an admin approves it on **People** and picks
its roles. An admin can also invite someone with a link that makes an account with roles already set. Roles
combine:

| Role | What it adds |
|---|---|
| (none) | sees the status, the tasks, the reports, the findings and the monitoring; changes nothing |
| QA | starts and stops test runs of the platform, edits their instructions |
| Architect | decides on architecture findings, starts and stops reviews, edits their instructions |
| Operator | sees the settings, restarts the runner and the engine, runs the setup check |
| Admin | everything: edits the settings, the project's notes and the advisory triage's notes, runs setup, approves people and gives roles |

The server checks the role on every request; a button that is not shown is not the check. A change of roles
applies on the next page the person opens. Disabling an account signs it out everywhere at once. The last active
admin can be neither disabled nor demoted: to hand the factory over, make the next person an admin first, then
disable yourself or let them do it. **People → What people did** lists sign-ins, approvals, role changes,
decisions, settings saved and operations started, with who did it.

A forgotten password: an admin makes a reset link on the person's page. When nobody can sign in, from the server:

```bash
/opt/arceus-runner/venv/bin/arceus-runner console reset-password you@example.com [--enable]
/opt/arceus-runner/venv/bin/arceus-runner console users
```

## Sessions and forms

Passwords are stored as scrypt hashes. Five wrong passwords for one address from one network address within 15
minutes make the next attempt from there wait; thirty from one network address, whatever the accounts, too. A
stranger's wrong passwords therefore do not keep an account's owner out (only a hundred from everywhere in 15
minutes would). One network address can ask for at most five accounts an hour. Email addresses are printable ASCII
only, and names keep no control characters: both go into the headers nginx passes to Grafana. A session lasts `session_idle` (24 hours) after the last page opened
and `session_max` (14 days) at most. Its cookie is `HttpOnly` and `SameSite=Lax`, and behind `https://` it is a
`__Host-` cookie with `Secure`, and the pages carry `Strict-Transport-Security`. Every form carries a token of its session, and a form the browser says came from
another site is refused.
