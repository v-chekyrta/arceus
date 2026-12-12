"""In-memory YouTrack and GitLab that speak just enough of the REST API."""

from __future__ import annotations

import json
import re

import httpx

from .conftest import json_response


class FakeYouTrack:
    def __init__(self, login: str = "agent-runner"):
        self.login = login
        self.issues: list[dict] = []
        self.activities: dict[str, list[dict]] = {}
        self.fail: dict[str, int] = {}  # path -> status to return
        self.requests: list[httpx.Request] = []
        self.users = {"j.doe", "a.smith", "mallory"}
        self.tags = {"agent", "agent-needs-input", "agent-failed"}
        self.states = ["To Do", "In Progress", "Code Review", "Done"]
        self.resolved_states = {"Done"}  # the states the project marks as resolved: YouTrack sets `resolved` in them
        self.issue_tags: dict[str, set[str]] = {}
        self.issue_fields: dict[str, dict[str, object]] = {}
        self.comments: dict[str, list[dict]] = {}
        self.comment_edits = 0
        self.clock = 1_792_479_600_000  # 2026-10-20 07:00 UTC in ms, the test runner's 'now'
        self.fail_once: dict[tuple[str, str], int] = {}  # (method, path) -> status, once
        self.attachments: dict[str, list[tuple[str, bytes]]] = {}  # comment id -> (file name, content)
        self.files: dict[str, list[dict]] = {}  # issue db id -> every attachment as /attachments lists it, with "data"
        self.prefix = ""  # the installation's path, as YouTrack puts it into an attachment's url ("/youtrack")
        self.reactions: dict[str, list[dict]] = {}  # comment id -> reactions as YouTrack lists them
        self.state_rules: dict[str, dict] = {}  # state -> the 400 body a workflow rule answers a move into it with
        self.bundles: dict[str, list[str]] = {}  # enum fields of the project besides State: name -> values in order
        self.archived: set[str] = set()  # values of `bundles` archived in the field's settings
        self.plain_fields: list[str] = []  # fields with no list of values (a text, a number)
        # Link types as /api/issueLinkTypes lists them, name -> directed: YouTrack's own. A test takes Depend away or
        # makes it undirected.
        self.link_types: dict[str, bool] = {"Relates": False, "Depend": True, "Duplicate": True, "Subtask": True}
        # Links between issues, (link type, source key, target key), oldest first. A directed type reads from the
        # source: Depend "is required for" the target, Subtask "parent for" it. Each issue's `links` is built from
        # them when it is read; see depend() and subtask().
        self.links: list[tuple[str, str, str]] = []
        # Changes of the issues' custom fields, oldest first, as /activitiesPage lists them for CustomFieldCategory:
        # a move of the State by the API or by move() is one.
        self.field_history: dict[str, list[dict]] = {}

    def attach(self, db_id: str, author: str, name: str, data: bytes, comment_id: str | None = None, *,
               mime: str = "", size: int | None = None, **extra) -> str:
        """A file a person attached to the issue (or to one of its comments). `extra`: removed, draft, url."""
        self.clock += 1
        fid = f"74-{sum(len(v) for v in self.files.values()) + 1}"
        self.files.setdefault(db_id, []).append({
            "id": fid, "name": name, "mimeType": mime, "size": len(data) if size is None else size,
            "created": self.clock, "author": {"login": author}, "comment": {"id": comment_id} if comment_id else None,
            "url": f"{self.prefix}/api/files/{fid}?sign=SECRETSIGN{fid}&updated={self.clock}", "data": data, **extra})
        return fid

    def comment(self, db_id: str, author: str, text: str) -> None:
        self.clock += 1
        self.comments.setdefault(db_id, []).append({"id": f"c-{self.clock}", "text": text, "created": self.clock,
                                                    "author": {"login": author}})
        for i in self.issues:  # as YouTrack does: a new comment is a change of the issue
            if i["id"] == db_id:
                i["updated"] = self.clock

    def move(self, db_id: str, state: str) -> None:
        """A person moves the issue to `state`: its State now, and a change in its history."""
        self.issue_fields.setdefault(db_id, {})["State"] = {"name": state}
        self._moved(db_id, state)

    def _moved(self, db_id: str, state: str) -> None:
        self.clock += 1
        self.field_history.setdefault(db_id, []).append(
            {"id": f"f-{self.clock}", "field": {"presentation": "State", "id": "57-3"}, "added": [{"name": state}]})

    def depend(self, n: int, m: int) -> None:
        """ACME-n depends on ACME-m: m is required for n (Depend, m -> n)."""
        self.links.append(("Depend", f"ACME-{m}", f"ACME-{n}"))

    def subtask(self, c: int, p: int) -> None:
        """ACME-c is a subtask of ACME-p (Subtask, p -> c). Its `parent` then says so too, as YouTrack's does."""
        self.links.append(("Subtask", f"ACME-{p}", f"ACME-{c}"))

    def _resolved(self, db_id: str) -> int | None:
        """`resolved` as YouTrack gives it: set while the issue is in one of `resolved_states`, None otherwise."""
        state = ((self.issue_fields.get(db_id) or {"State": {"name": "To Do"}}).get("State") or {}).get("name")
        return self.clock if state in self.resolved_states else None

    def _links(self, key: str) -> list[dict]:
        """The issue's `links` as YouTrack gives them: an entry for each link type and direction (BOTH for one that is
        not directed), empty ones too; each linked issue with its key and its own `resolved` now. An issue that is not
        there is not listed, as YouTrack lists none the bot may not see."""
        out = []
        for name, directed in self.link_types.items():
            for direction in ("OUTWARD", "INWARD") if directed else ("BOTH",):
                keys = [t for kind, s, t in self.links if kind == name and s == key and direction != "INWARD"]
                keys += [s for kind, s, t in self.links if kind == name and t == key and direction != "OUTWARD"]
                ids = [(k, self._db_id(k)) for k in dict.fromkeys(keys)]
                out.append({"direction": direction, "linkType": {"name": name},
                            "issues": [{"id": d, "idReadable": k, "resolved": self._resolved(d)} for k, d in ids if d]})
        return out

    def _write(self, request: httpx.Request) -> httpx.Response | None:
        path, method = request.url.path, request.method
        parts = path.split("/")
        if len(parts) >= 4 and parts[1:3] == ["api", "issues"]:
            db_id = self._db_id(parts[3])
            if db_id is None:
                return json_response({"error": "no issue"}, 404)
            rest = parts[4:]
            if method == "GET" and not rest:
                issue = next(i for i in self.issues if i["id"] == db_id)
                fields = self.issue_fields.setdefault(db_id, {"State": {"name": "To Do"}})
                found = {**issue, "description": issue.get("description", "Task description"),
                         "resolved": self._resolved(db_id),
                         "customFields": [{"name": k, "value": v} for k, v in fields.items()]}
                parents = [s for kind, s, t in self.links if kind == "Subtask" and t == issue["idReadable"]]
                if parents:
                    found["parent"] = {"issues": [{"idReadable": parents[0]}]}
                if "links(" in request.url.params.get("fields", ""):
                    found["links"] = self._links(issue["idReadable"])
                return json_response(found)
            if method == "POST" and not rest:
                for f in json.loads(request.content)["customFields"]:
                    if f["name"] == "State" and f["value"]["name"] not in self.states:  # as YouTrack answers it
                        return json_response({"error": "bad request", "error_description": "Unknown state"}, 400)
                    if f["name"] == "State" and f["value"]["name"] in self.state_rules:
                        return json_response(self.state_rules[f["value"]["name"]], 400)
                for f in json.loads(request.content)["customFields"]:
                    self.issue_fields.setdefault(db_id, {})[f["name"]] = f["value"]
                    if f["name"] == "State":
                        self._moved(db_id, f["value"]["name"])
                return json_response({"id": db_id})
            if rest == ["comments"] and method == "GET":
                return json_response(self._page(self.comments.get(db_id, []), request))
            if rest == ["comments"] and method == "POST":
                self.comment(db_id, self.login, json.loads(request.content)["text"])
                c = self.comments[db_id][-1]
                return json_response({"id": c["id"], "created": c["created"]})
            if len(rest) == 2 and rest[0] == "comments" and method == "POST":
                c = next((c for c in self.comments.get(db_id, []) if c["id"] == rest[1]), None)
                if c is None:
                    return json_response({"error": "Not Found"}, 404)
                c["text"] = json.loads(request.content)["text"]
                self.comment_edits += 1
                return json_response({"id": c["id"]})
            if len(rest) == 3 and rest[0] == "comments" and rest[2] == "reactions":
                if not any(c["id"] == rest[1] for c in self.comments.get(db_id, [])):
                    return json_response({"error": "Not Found"}, 404)
                if method == "GET":
                    return json_response(self._page(self.reactions.get(rest[1], []), request))
                self.reactions.setdefault(rest[1], []).append(
                    {"reaction": json.loads(request.content)["reaction"], "author": {"login": self.login}})
                return json_response({"id": f"r-{len(self.reactions[rest[1]])}"})
            if len(rest) == 3 and rest[0] == "comments" and rest[2] == "attachments" and method == "POST":
                name, data = _multipart_file(request)
                self.attachments.setdefault(rest[1], []).append((name, data))
                self.attach(db_id, self.login, name, data, rest[1])
                return json_response([{"id": f"a-{len(self.attachments[rest[1]])}", "name": name}])
            if rest == ["attachments"] and method == "GET":
                listed = [{k: v for k, v in a.items() if k != "data"} for a in self.files.get(db_id, [])]
                return json_response(self._page(listed, request))
            if rest == ["tags"] and method == "GET":
                return json_response(self._page([{"id": f"t-{n}", "name": n}
                                                 for n in sorted(self.issue_tags.get(db_id, set()))], request))
            if rest == ["tags"] and method == "POST":
                tag_id = json.loads(request.content)["id"]
                self.issue_tags.setdefault(db_id, set()).add(tag_id.removeprefix("t-"))
                return json_response({"id": tag_id})
            if len(rest) == 2 and rest[0] == "tags" and method == "DELETE":
                self.issue_tags.setdefault(db_id, set()).discard(rest[1].removeprefix("t-"))
                return json_response({})
        return None

    def _db_id(self, ref: str) -> str | None:
        for i in self.issues:
            if ref in (i["id"], i["idReadable"]):
                return i["id"]
        return None

    def add_issue(self, n: int, *tag_events: tuple[str, str, str]) -> str:
        """tag_events: (activity_id, author, '+agent' or '-agent')."""
        db_id = f"2-{n}"
        self.issue_tags[db_id] = {"agent"} if not tag_events or tag_events[-1][2] == "+agent" else set()
        self.issues.append({"id": db_id, "idReadable": f"ACME-{n}", "summary": f"Issue {n}", "created": n,
                            "updated": n})
        self.activities[db_id] = [
            {"id": aid, "timestamp": i, "author": {"login": who},
             "added": [{"name": tag[1:]}] if tag[0] == "+" else [],
             "removed": [{"name": tag[1:]}] if tag[0] == "-" else []}
            for i, (aid, who, tag) in enumerate(tag_events)
        ]
        return db_id

    def set_field(self, db_id: str, name: str, *values: str) -> None:
        """An enum field of the issue (one of `bundles`): no values is empty, several is a field of several values."""
        found = [{"name": v} for v in values]
        fields = self.issue_fields.setdefault(db_id, {"State": {"name": "To Do"}})  # as GET of the issue starts it
        fields[name] = found if len(found) > 1 else (found[0] if found else None)

    def _with_ordinal(self, name: str, value: object) -> object:
        """A value as /api/issues gives it with value(name,ordinal): its place in the field's list."""
        if isinstance(value, list):
            return [self._with_ordinal(name, v) for v in value]
        if isinstance(value, dict) and name in self.bundles and value.get("name") in self.bundles[name]:
            return {**value, "ordinal": self.bundles[name].index(value["name"])}
        return value

    @staticmethod
    def _page(items: list, request: httpx.Request) -> list:
        top = int(request.url.params.get("$top", 42))
        skip = int(request.url.params.get("$skip", 0))
        return items[skip:skip + top]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        once = self.fail_once.pop((request.method, path), None)
        if once:
            return json_response({"error": "temporarily"}, once)
        if path in self.fail:
            return json_response({"error": "nope", "echo": request.headers.get("authorization")}, self.fail[path])
        if path == "/api/users/me":
            return json_response({"id": "1-1", "login": self.login})
        if path == "/api/admin/projects":
            return json_response(self._page([{"id": "0-1", "shortName": "ACME", "name": "Acme"}], request))
        if path == "/api/admin/projects/0-1/customFields":
            fields = [
                {"field": {"name": "State"}, "$type": "StateProjectCustomField",
                 "bundle": {"values": [{"name": s, "ordinal": n} for n, s in enumerate(self.states)]}},
                *({"field": {"name": name}, "$type": "EnumProjectCustomField",
                   "bundle": {"values": [{"name": v, "ordinal": n, "archived": v in self.archived}
                                         for n, v in enumerate(values)]}}
                  for name, values in self.bundles.items()),
                *({"field": {"name": name}, "$type": "SimpleProjectCustomField"} for name in self.plain_fields),
            ]
            return json_response(self._page(fields, request))
        if path == "/api/tags":
            q = request.url.params.get("query")
            return json_response(self._page([{"id": f"t-{t}", "name": t} for t in sorted(self.tags)
                                             if not q or t == q], request))
        if path == "/api/users":
            q = request.url.params.get("query")
            return json_response(self._page([{"login": u} for u in sorted(self.users) if u == q], request))
        if path == "/api/issueLinkTypes":
            return json_response(self._page([{"name": n, "directed": d} for n, d in self.link_types.items()], request))
        if path == "/api/issues":
            # The two searches the runner makes: the queue (the tag and To Do), and every issue in one state.
            q = request.url.params.get("query", "")
            state = re.search(r"State: \{([^}]*)\}", q)
            want = state.group(1) if state else "To Do"
            found = [i for i in self.issues if ("tag:" not in q or "agent" in self.issue_tags.get(i["id"], set()))
                     and (self.issue_fields.get(i["id"], {}).get("State") or {"name": "To Do"})["name"] == want]
            if "customFields" in request.url.params.get("fields", ""):
                found = [{**i, "customFields": [{"name": k, "value": self._with_ordinal(k, v)}
                                                for k, v in self.issue_fields.get(i["id"], {}).items()]}
                         for i in found]
            return json_response(self._page(found, request))
        if path.startswith("/api/files/"):
            fid = path.removeprefix("/api/files/")
            a = next((a for v in self.files.values() for a in v if a["id"] == fid), None)
            if a is None or request.url.params.get("sign") != f"SECRETSIGN{fid}":
                return json_response({"error": "not found"}, 404)
            return httpx.Response(200, content=a["data"])
        written = None if path.endswith("/activitiesPage") else self._write(request)
        if written is not None:
            return written
        if path.startswith("/api/issues/") and path.endswith("/activitiesPage"):
            db_id = path.split("/")[3]
            acts = self.activities.get(db_id)
            if acts is not None and request.url.params.get("categories") == "CustomFieldCategory":
                acts = self.field_history.get(db_id, [])
            if acts is None:
                return json_response({"error": "not found"}, 404)
            top = int(request.url.params.get("$top", 42))
            start = int(request.url.params.get("cursor", 0))
            chunk = acts[start:start + top]
            more = start + top < len(acts)
            return json_response({"activities": chunk, "hasAfter": more, "afterCursor": str(start + top) if more else None})
        return json_response({"error": f"unexpected {path}"}, 400)


class FakeGitLab:
    def __init__(self, username: str = "acme-agent-bot"):
        self.username = username
        self.status: int | None = None
        self.retry_after: str | None = None
        self.requests: list[httpx.Request] = []
        self.repos = ["acme-platform", "acme-theme", "acme-infra"]
        self.projects: dict[str, dict] = {}
        self.merge_requests: list[tuple[int, dict]] = []
        self.merge_refusal = ""
        self.head_sha = ""
        self.token = {"scopes": ["api"], "expires_at": "2027-06-01", "active": True}
        self.branch_late = 0  # MR creations refused with "source_branch does not exist" before one goes through
        self.urls: dict[str, str] = {}
        self.descriptions: dict[str, str] = {}
        self.mrs: list[dict] = []
        self.discussions: dict[int, list[dict]] = {}   # MR iid -> discussions
        self.jobs: dict[int, list[dict]] = {}          # pipeline id -> jobs
        self.traces: dict[int, str] = {}               # job id -> log
        self.uploads: list[tuple[int, str, bytes]] = []  # (project id, file name, content)
        self.refuse_uploads = False
        self._note = 1000
        self.tokens: dict[str, str] = {}  # token → username, for a second account (the approver); else the bot
        self.refuse_approval: int | None = None  # the status an approval gets, as for an account without rights
        self.awards: dict[int, list[dict]] = {}  # note id -> emoji reactions as GitLab lists them
        self.refuse_awards: int | None = None     # the status every emoji reaction call gets, as in an outage
        self.unlisted: set[str] = set()  # discussions the listing leaves out (a page it did not get) but that exist
        self.unfound: set[str] = set()   # discussions a GET by id answers with a plain 404 although they exist
        self.refused_replies: set[str] = set()  # discussions shown, whose replies get a plain 404 (no access)
        self.listing_404 = False         # the MR's discussions listing answers 404, as for an account without access

    def mr(self, iid: int) -> dict:
        return next(m for m in self.mrs if m["iid"] == iid)

    def note(self, iid: int, author: str, body: str, discussion: str | None = None, path=None, line=None,
             system: bool = False, commit: str | None = None, created_at: str = "2026-10-20T07:00:00Z",
             resolvable: bool | None = None) -> str:
        """A note on MR iid, in a new discussion or as a reply in an existing one.

        `resolvable` is GitLab's unless given: a comment on the diff can be resolved, a plain comment cannot, and a
        reply makes a thread of a plain comment, every note of it resolvable then (GitLab converts it, the bot's
        replies through the API too); the host's own note never is."""
        self._note += 1
        threads = self.discussions.setdefault(iid, [])
        thread = next(d for d in threads if d["id"] == discussion) if discussion else None
        if resolvable is None:
            resolvable = not system and (thread is not None or path is not None)
            if thread and resolvable:
                for x in thread["notes"]:
                    x["resolvable"] = not x["system"]
        n = {"id": self._note, "body": body, "system": system, "author": {"username": author},
             "created_at": created_at, "resolvable": resolvable,
             "position": {"new_path": path, "new_line": line, "head_sha": commit} if path else None}
        if thread:
            thread["notes"].append(n)
            return discussion
        threads.append({"id": f"d{self._note}", "notes": [n]})
        return f"d{self._note}"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status:
            return json_response({}, self.status, {"Retry-After": self.retry_after} if self.retry_after else None)
        path = request.url.path
        if path == "/api/v4/user":
            return json_response({"id": 7, "username": self.username})
        if path == "/api/v4/personal_access_tokens/self":
            return json_response(self.token)
        if path == "/api/v4/groups/clients%2Facme" or request.url.raw_path.startswith(b"/api/v4/groups/clients%2Facme"):
            return json_response({"id": 42, "full_path": "clients/acme"})
        if request.url.raw_path.startswith(b"/api/v4/projects/") and b"%2F" in request.url.raw_path.split(b"?")[0]:
            full = request.url.raw_path.split(b"?")[0][len(b"/api/v4/projects/"):].decode().replace("%2F", "/")
            p = self.projects.get(full)
            if p is None:
                return json_response({"message": "404 Project Not Found"}, 404)
            return json_response({"id": p.get("id", 100), "path": full.rsplit("/", 1)[1], "path_with_namespace": full,
                                  "default_branch": "main", "archived": p.get("archived", False),
                                  "http_url_to_repo": f"https://gl/{full}.git", "description": p.get("description")})
        if path == "/api/v4/groups/42/projects":
            page = int(request.url.params.get("page", 1))
            items = [{"id": i, "path": r, "path_with_namespace": f"clients/acme/{r}", "default_branch": "main",
                      "archived": False, "http_url_to_repo": self.urls.get(r, f"https://gl/clients/acme/{r}.git"),
                      "description": self.descriptions.get(r)}
                     for i, r in enumerate(self.repos)]
            headers = {"x-next-page": ""}
            return json_response(items if page == 1 else [], headers=headers)
        parts = path.split("/")
        if "merge_requests" in parts and parts[-1] != "merge_requests":
            iid = int(parts[parts.index("merge_requests") + 1])
            mr = next((m for m in self.mrs if m["iid"] == iid), None)
            if mr is None:
                return json_response({"message": "404 Not found"}, 404)
            tail = parts[parts.index("merge_requests") + 2:]
            if not tail and request.method == "GET":
                return json_response({**mr, "detailed_merge_status": mr.get("detailed_merge_status", "mergeable"),
                                      "sha": mr.get("sha") or self.head_sha, "head_pipeline": mr.get("head_pipeline")})
            if not tail and request.method == "PUT":
                body = json.loads(request.content)
                if body.pop("state_event", None) == "close":
                    mr.update(state="closed", closed_by={"username": self.username})
                mr.update(body)
                return json_response(mr)
            if tail == ["versions"]:  # `versions_page`: how many a page holds, to read past the first page
                n, page = mr.get("versions_page", 100), int(request.url.params.get("page", 1))
                versions = mr.get("versions", [])
                more = len(versions) > page * n
                return json_response(versions[(page - 1) * n:page * n],
                                     headers={"x-next-page": str(page + 1) if more else ""})
            if tail == ["merge"] and request.method == "PUT":
                body = json.loads(request.content)
                self.merge_requests.append((iid, body))
                if self.merge_refusal:
                    return json_response({"message": self.merge_refusal}, 405)
                if body.get("sha") and body["sha"] != mr.get("sha", body["sha"]):
                    return json_response({"message": "SHA does not match HEAD of source branch"}, 409)
                mr["merge_when_pipeline_succeeds"] = True
                return json_response(mr)
            if tail == ["approvals"]:
                return json_response({"approved_by": [{"user": {"username": u}} for u in mr.get("approved_by", [])]})
            if tail == ["approve"] and request.method == "POST":
                who = self.tokens.get(request.headers.get("private-token"), self.username)
                if self.refuse_approval or who == self.username:  # GitLab's default: an author may not approve
                    return json_response({"message": "401 Unauthorized"}, self.refuse_approval or 401)
                if mr.get("sha") and json.loads(request.content).get("sha") != mr["sha"]:
                    return json_response({"message": "SHA does not match HEAD of source branch"}, 409)
                mr.setdefault("approved_by", []).append(who)
                return json_response({"approved": True}, 201)
            if tail == ["unapprove"] and request.method == "POST":
                who = self.tokens.get(request.headers.get("private-token"), self.username)
                if who not in mr.get("approved_by", []):
                    return json_response({"message": "404 Not Found"}, 404)
                mr["approved_by"].remove(who)
                return json_response({}, 201)
            if tail == ["notes"] and request.method == "POST":
                who = self.tokens.get(request.headers.get("private-token"), self.username)
                self.note(iid, who, json.loads(request.content)["body"])
                return json_response({"id": self._note}, 201)
            if tail == ["discussions"]:
                if self.listing_404:
                    return json_response({"message": "404 Not found"}, 404)
                page = int(request.url.params.get("page", 1))
                listed = [d for d in self.discussions.get(iid, []) if d["id"] not in self.unlisted]
                return json_response(listed if page == 1 else [], headers={"x-next-page": ""})
            if len(tail) == 2 and tail[0] == "discussions" and request.method == "GET":
                found = [d for d in self.discussions.get(iid, []) if d["id"] == tail[1] and d["id"] not in self.unfound]
                return json_response(found[0]) if found else json_response({"message": "404 Not found"}, 404)
            if len(tail) == 3 and tail[0] == "notes" and tail[2] == "award_emoji":
                if self.refuse_awards:
                    return json_response({"message": f"{self.refuse_awards}"}, self.refuse_awards)
                note = int(tail[1])
                if not any(n["id"] == note for d in self.discussions.get(iid, []) for n in d["notes"]):
                    return json_response({"message": "404 Note Not Found"}, 404)
                awards = self.awards.setdefault(note, [])
                if request.method == "GET":
                    page = int(request.url.params.get("page", 1))
                    return json_response(awards if page == 1 else [], headers={"x-next-page": ""})
                who = self.tokens.get(request.headers.get("private-token"), self.username)
                name = json.loads(request.content)["name"]
                if any(a["name"] == name and a["user"]["username"] == who for a in awards):
                    return json_response({"message": "404 Award Emoji Name has already been taken"}, 404)
                awards.append({"id": len(awards) + 1, "name": name, "user": {"username": who}})
                return json_response(awards[-1], 201)
            if len(tail) == 3 and tail[0] == "discussions" and tail[2] == "notes":
                if tail[1] in self.refused_replies or not any(d["id"] == tail[1] for d in self.discussions.get(iid, [])):
                    return json_response({"message": "404 Not found"}, 404)
                body = json.loads(request.content)["body"]
                self.note(iid, self.username, body, discussion=tail[1])
                return json_response({"id": self._note}, 201)
        if "pipelines" in parts and parts[-1] == "jobs":
            page = int(request.url.params.get("page", 1))
            jobs = self.jobs.get(int(parts[-2]), [])
            if scope := request.url.params.get_list("scope[]"):
                jobs = [j for j in jobs if j.get("status", "failed") in scope]
            return json_response(jobs if page == 1 else [], headers={"x-next-page": ""})
        if "jobs" in parts and parts[-1] == "trace":
            return httpx.Response(200, text=self.traces.get(int(parts[-2]), ""))
        if path.endswith("/uploads") and request.method == "POST":
            if self.refuse_uploads:
                return json_response({"message": "413 Request Entity Too Large"}, 413)
            name, data = _multipart_file(request)
            self.uploads.append((int(parts[4]), name, data))
            return json_response({"url": f"/uploads/{len(self.uploads):032x}/{name}",
                                  "markdown": f"![{name}](/uploads/{len(self.uploads):032x}/{name})"}, 201)
        if path.endswith("/merge_requests"):
            pid = int(path.split("/")[4])
            if request.method == "GET":
                sb = request.url.params.get("source_branch")
                want = request.url.params.get("state", "all")
                found = [m for m in self.mrs if m["project_id"] == pid and m["source_branch"] == sb
                         and want in ("all", m["state"])]
                return json_response(sorted(found, key=lambda m: -m["iid"]))
            if self.branch_late:  # GitLab's API learns of a pushed branch a moment after the push
                self.branch_late -= 1
                return json_response({"message": {"source_branch": ["does not exist"]}}, 400)
            body = json.loads(request.content)
            mr = {**body, "project_id": pid, "iid": len(self.mrs) + 1, "state": "opened",
                  "web_url": f"https://gl/clients/acme/-/merge_requests/{len(self.mrs) + 1}"}
            self.mrs.append(mr)
            return json_response(mr, 201)
        return json_response({"message": f"unexpected {path}"}, 400)


def _multipart_file(request: httpx.Request) -> tuple[str, bytes]:
    """The one file of a multipart/form-data upload: (file name, content)."""
    import email.parser
    import email.policy
    head = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(head + request.read())
    part = next(p for p in msg.iter_parts() if p.get_filename())
    return part.get_filename(), part.get_payload(decode=True)


class FakeScreen:
    """The security classifier: `allow`, unless a rule matches the payload. Records every message it read."""

    def __init__(self):
        self.calls: list[dict] = []
        self.rules: list[tuple[str, object]] = []  # (substring of the payload, Verdict or an exception to raise)

    def __call__(self, message: dict):
        from arceus_runner.screening import Verdict
        self.calls.append(message)
        # What it reads: the text and every file that came with it, as the real classifier does.
        read = message["payload"] + "".join(f.data.decode("utf-8", "replace") for f in message.get("files", []))
        for needle, outcome in self.rules:
            if needle in read:
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
        return Verdict("allow", (), "ordinary work", "fake-model")

    def payloads(self) -> list[str]:
        return [m["payload"] for m in self.calls]


class FakeRelevance:
    """The relevance classifier: `probability` for every item, unless a rule matches its text. Records every item
    it read. By default 0.5, which the default thresholds read as not sure: the comment goes to the agent."""

    def __init__(self, probability: float = 0.5, model: str = ""):
        self.probability = probability
        self.model = model  # the model it says answered; empty: it names none, as a provider may not
        self.calls: list = []
        # (substring of the item's own text, the answer: a probability, anything else as a malformed answer, or an
        # exception to raise)
        self.rules: list[tuple[str, object]] = []

    def __call__(self, item):
        from arceus_runner.relevance import Answer
        self.calls.append(item)
        for needle, outcome in self.rules:
            if needle in item.text:
                if isinstance(outcome, Exception):
                    raise outcome
                return Answer(outcome, self.model)
        return Answer(self.probability, self.model)

    def texts(self) -> list[str]:
        return [i.text for i in self.calls]


class FakeJev:
    """TypeSafe's Jev API as the runner calls it. POST /v1/systemone answers each question with `probability` as
    `model` (the exact version, as the real one names it), and refuses one with a model not in `known` with 400, as
    the real API does. A key other than `key` is refused with 401. `fail`: a path answered with a status, or an
    exception raised for it; a 422 echoes the request back in `input`, as the real API does. `raw`: the bytes
    /v1/systemone answers with instead."""

    def __init__(self, key: str = "ts-test-key-0001", probability: object = 0.5, model: str = "jev-1.14.0"):
        self.key = key
        self.probability = probability
        self.model = model
        self.known = {"jev-latest", "jev-preview", "jev-1.14.0", "jev-1.13.0"}  # the models it takes: aliases, versions
        self.fail: dict[str, int | Exception] = {}
        self.raw: bytes | None = None
        self.requests: list[httpx.Request] = []

    def asked(self) -> list[dict]:
        """The bodies of the classification requests, oldest first."""
        return [json.loads(r.content) for r in self.requests if r.url.path == "/v1/systemone"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        failure = self.fail.get(path)
        if isinstance(failure, Exception):
            raise failure
        if request.headers.get("authorization") != f"Bearer {self.key}":
            return json_response({"detail": "Invalid API key"}, 401)
        if failure == 422:
            body = json.loads(request.content)
            return json_response({"detail": [{"loc": ["body", "state"], "msg": "Input should be valid",
                                              "type": "value_error", "input": body, "ctx": {}}]}, 422)
        if failure:
            return json_response({"detail": "error"}, failure)
        if path == "/v1/systemone" and request.method == "POST":
            body = json.loads(request.content)
            if body["model"] not in self.known:
                return json_response({"error_type": "api_usage_error", "message": f"Unknown model: {body['model']}"},
                                     400)
            if self.raw is not None:
                return httpx.Response(200, content=self.raw, headers={"content-type": "application/json"})
            questions = body["questions"]
            return json_response({"model": self.model, "answers": {q: {"noul": self.probability} for q in questions},
                                  "usage": {"input_tokens": 100, "output_tokens": 0}})
        return json_response({"detail": "Not Found"}, 404)
