from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from arceus_runner.cli import EXIT_CHECK_FAILED, EXIT_CONFIG, EXIT_OK, main
from arceus_runner.config import Config, ConfigError, load_config, load_secrets, parse_duration
from arceus_runner.health import autostart  # the real one: conftest stands in for it in every other test

from .conftest import EXAMPLE, example_raw

HOOK = "https://hooks.slack.com/services/T0ACME/B0ACME/XXXXsecretXXXX"
SLACK_HOOK = f"SLACK_WEBHOOK_URL={HOOK}\n"



def write(tmp_path: Path, raw: dict) -> Path:
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(raw, allow_unicode=True))
    return p


def write_secrets(tmp_path: Path, text: str, mode: int = 0o600) -> Path:
    p = tmp_path / "secrets.env"
    p.write_text(text)
    p.chmod(mode)
    return p


def test_example_config_is_valid():
    cfg = load_config(EXAMPLE)
    assert cfg.mode == "observe"
    assert cfg.schedule.poll_working == timedelta(minutes=2)
    assert cfg.limits.needs_input_fail_after == timedelta(days=5)
    assert cfg.code_host.exclude_repos == []
    assert (cfg.tracker.type, cfg.code_host.type) == ("youtrack", "gitlab")


@pytest.mark.parametrize("raw,expected", [("30s", 30), ("2m", 120), ("6h", 21600), ("5d", 432000)])
def test_durations(raw, expected):
    assert parse_duration(raw).total_seconds() == expected


@pytest.mark.parametrize("bad", ["2", "2 minutes", "-1m", "1w", ""])
def test_bad_durations(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


def test_four_mistakes_give_four_errors(tmp_path, capsys):
    raw = example_raw()
    raw["polling"] = "2m"                                   # unknown key
    raw["schedule"]["timezone"] = "Mars/Base"               # bad zone
    del raw["tracker"]["states"]["in_progress"]              # missing state
    raw["code_host"]["git_author"]["email"] = "not-an-email"  # bad email
    path = write(tmp_path, raw)

    with pytest.raises(ConfigError) as e:
        load_config(path)
    assert sorted(e.value.problems) == sorted([
        "polling: unknown key (typo?)",
        "schedule.timezone: unknown time zone 'Mars/Base'",
        "tracker.states.in_progress: required",
        "code_host.git_author.email: String should match pattern '^[^@\\s]+@[^@\\s]+$'",
    ])

    rc = main(["--config", str(path), "check", "--offline"])
    err = capsys.readouterr().err
    assert rc == EXIT_CONFIG
    assert len(err.strip().splitlines()) == 4
    assert "Traceback" not in err


def test_cross_field_rules(tmp_path):
    raw = example_raw()
    raw["tracker"]["allowed_users"].append(raw["tracker"]["bot_user"])
    with pytest.raises(ConfigError, match="must not contain the bot"):
        load_config(write(tmp_path, raw))

    raw = example_raw()
    raw["schedule"]["working_hours"]["from"] = "20:00"
    with pytest.raises(ConfigError, match="'from' must be earlier than 'to'"):
        load_config(write(tmp_path, raw))


def test_no_author_is_ignored_unless_the_project_names_one():
    """Without ignore_authors every MR note is heard as before; the example only shows the key in a comment."""
    c = Config.model_validate(example_raw()).code_host
    assert c.ignore_authors == [] and not c.ignores("group_42_bot_7f3a")


def test_an_ignored_mask_matches_whole_usernames_case_sensitively():
    """A scanner's mask catches its accounts, and nobody else: not people, not the runner's own bot."""
    raw = example_raw()
    raw["code_host"]["ignore_authors"] = ["group_*_bot_*", "renovate"]
    c = Config.model_validate(raw).code_host
    assert c.ignores("group_42_bot_7f3a") and c.ignores("renovate")
    assert not c.ignores("j.doe") and not c.ignores("acme-agent-bot")
    assert not c.ignores("Group_42_Bot_7f3a") and not c.ignores("renovate-bot")


@pytest.mark.parametrize("mask", ["acme-agent-*", "*", "acme-agent-bot"])
def test_a_mask_that_matches_the_bot_is_refused(tmp_path, mask):
    """The runner finds its own notes by their author (markers, repeated replies): ignoring them would post again."""
    raw = example_raw()
    raw["code_host"]["ignore_authors"] = ["group_*_bot_*", mask]
    with pytest.raises(ConfigError, match=r"ignore_authors must not match bot_user \(acme-agent-bot\)"):
        load_config(write(tmp_path, raw))


def test_a_mask_that_matches_the_approver_is_refused(tmp_path):
    """The code review's notes are signed by the approver; a mask on it would hide the runner's own review."""
    raw = example_raw()
    raw["code_host"]["approver"] = {"user": "acme-review-bot", "token_env": "GITLAB_REVIEW_TOKEN"}
    raw["code_host"]["ignore_authors"] = ["*-review-bot"]
    with pytest.raises(ConfigError, match=r"must not match approver\.user \(acme-review-bot\)"):
        load_config(write(tmp_path, raw))
    raw["code_host"]["approver"] = None  # without an approver the same mask names nobody the runner needs
    assert Config.model_validate(raw).code_host.ignore_authors == ["*-review-bot"]


@pytest.mark.parametrize("mask", ["", "  ", " group_*_bot_*", "group_*_bot_* "])
def test_an_empty_mask_or_one_with_spaces_around_it_is_refused(tmp_path, mask):
    """An empty item, or one with spaces around it (a quoted " group_*_bot_* "), is a slip in the list, not a
    username: it is reported, not silently matched against nothing."""
    raw = example_raw()
    raw["code_host"]["ignore_authors"] = [mask]
    with pytest.raises(ConfigError, match="no empty masks, nor spaces around one"):
        load_config(write(tmp_path, raw))


def test_secrets_from_file_not_environment(tmp_path):
    raw = example_raw()
    raw["paths"] = {"secrets": str(write_secrets(tmp_path, "YOUTRACK_TOKEN=a1\nGITLAB_TOKEN='g1'\n" + SLACK_HOOK))}
    cfg = load_config(write(tmp_path, raw))
    s = load_secrets(cfg, environ={})
    assert (s.tracker, s.code_host, s.slack, s.slack_webhook) == ("a1", "g1", None, HOOK)
    assert "a1" not in repr(s)
    # The webhook URL is a secret, and so is its last part alone (error texts may quote a path).
    assert HOOK in s.values() and "XXXXsecretXXXX" in s.values()


def test_missing_secret_names_the_variable(tmp_path):
    raw = example_raw()
    raw["paths"] = {"secrets": str(write_secrets(tmp_path, "YOUTRACK_TOKEN=a1\n"))}
    cfg = load_config(write(tmp_path, raw))
    with pytest.raises(ConfigError) as e:
        load_secrets(cfg, environ={})
    assert e.value.problems == [
        f"code_host.token_env: GITLAB_TOKEN is not set in {tmp_path / 'secrets.env'} or the environment",
        f"slack.webhook_env: SLACK_WEBHOOK_URL is not set in {tmp_path / 'secrets.env'} or the environment",
    ]


def test_the_bot_token_is_needed_only_with_alerts_channel(tmp_path):
    raw = example_raw()
    raw["slack"] = {"alerts_channel": "#acme"}
    raw["paths"] = {"secrets": str(write_secrets(tmp_path, "YOUTRACK_TOKEN=a1\nGITLAB_TOKEN=g1\n"))}
    with pytest.raises(ConfigError, match="slack.token_env: SLACK_BOT_TOKEN is not set"):
        load_secrets(load_config(write(tmp_path, raw)), environ={})
    raw["paths"] = {"secrets": str(write_secrets(tmp_path, "YOUTRACK_TOKEN=a1\nGITLAB_TOKEN=g1\nSLACK_BOT_TOKEN=s1\n"))}
    s = load_secrets(load_config(write(tmp_path, raw)), environ={})
    assert (s.slack, s.slack_webhook) == ("s1", None)


def test_slack_webhook_must_be_an_incoming_webhook(tmp_path):
    raw = example_raw()
    for url in ("https://hooks.slack.com/triggers/T0/1/abc", "http://hooks.slack.com/services/T0/B0/x",
                "https://example.com/services/T0/B0/x"):
        raw["paths"] = {"secrets": str(write_secrets(tmp_path, f"YOUTRACK_TOKEN=a\nGITLAB_TOKEN=b\nSLACK_WEBHOOK_URL={url}\n"))}
        with pytest.raises(ConfigError) as e:
            load_secrets(load_config(write(tmp_path, raw)), environ={})
        assert "is not a Slack incoming webhook" in str(e.value)
        assert url not in str(e.value)  # the URL is the credential: never on a terminal


def test_slack_section_needs_a_webhook_or_a_channel_and_member_ids(tmp_path):
    raw = example_raw()
    raw["slack"] = {"people": {}}
    with pytest.raises(ConfigError, match="needs webhook_env"):
        load_config(write(tmp_path, raw))
    raw["slack"] = {"webhook_env": "SLACK_WEBHOOK_URL", "people": {"j.doe": "jdoe"}}
    with pytest.raises(ConfigError, match="Slack member IDs look like U0123ABCD"):
        load_config(write(tmp_path, raw))


def test_world_readable_secrets_rejected(tmp_path):
    raw = example_raw()
    raw["paths"] = {"secrets": str(write_secrets(tmp_path, "YOUTRACK_TOKEN=a\nGITLAB_TOKEN=b\n" + SLACK_HOOK,
                                                 mode=0o644))}
    cfg = load_config(write(tmp_path, raw))
    with pytest.raises(ConfigError, match="permissions are 644, must be 600"):
        load_secrets(cfg, environ={})


def test_live_mode_is_refused_without_the_engine_contract(tmp_path, capsys):
    raw = example_raw()
    raw["mode"] = "live"
    raw["paths"] = {"bulava": str(tmp_path / "no-engine")}
    raw["paths"]["secrets"] = str(write_secrets(tmp_path, "YOUTRACK_TOKEN=a\nGITLAB_TOKEN=b\n" + SLACK_HOOK))
    path = write(tmp_path, raw)

    assert main(["--config", str(path), "check", "--offline"]) == EXIT_CHECK_FAILED
    out = capsys.readouterr().out
    assert "[FAIL] config.mode: mode: live needs the Bulava server contract" in out
    assert "no-engine does not exist" in out

    assert main(["--config", str(path), "run", "--once"]) == EXIT_CONFIG
    assert "mode: live needs the Bulava server contract" in capsys.readouterr().err


def test_offline_check_passes_on_example(tmp_path):
    raw = example_raw()
    raw["paths"] = {"secrets": str(write_secrets(tmp_path, "YOUTRACK_TOKEN=a\nGITLAB_TOKEN=b\n" + SLACK_HOOK))}
    assert main(["--config", str(write(tmp_path, raw)), "check", "--offline"]) == EXIT_OK


def test_token_variable_names_need_no_config(tmp_path):
    raw = example_raw()
    assert "token_env" not in raw["tracker"] and "token_env" not in raw["code_host"]
    raw["paths"] = {"secrets": str(write_secrets(tmp_path, "YOUTRACK_TOKEN=a1\nGITLAB_TOKEN=g1\n" + SLACK_HOOK))}
    cfg = load_config(write(tmp_path, raw))
    assert (cfg.tracker.token_env, cfg.code_host.token_env, cfg.slack.token_env) == (
        "YOUTRACK_TOKEN", "GITLAB_TOKEN", "SLACK_BOT_TOKEN")
    assert load_secrets(cfg, environ={}).tracker == "a1"


def test_a_token_env_of_its_own_name_is_read_from_secrets(tmp_path):
    raw = example_raw()
    raw["tracker"]["token_env"] = "YT_BOT"
    raw["paths"] = {"secrets": str(write_secrets(tmp_path, "YT_BOT=a1\nGITLAB_TOKEN=g1\n" + SLACK_HOOK))}
    assert load_secrets(load_config(write(tmp_path, raw)), environ={}).tracker == "a1"


def test_chosen_models_become_the_engine_variables(tmp_path):
    raw = example_raw()
    raw["bulava"].update(claude_model="opus", claude_effort="none", codex_model="gpt-6.1-sol", codex_effort="ultra")
    b = load_config(write(tmp_path, raw)).bulava
    assert b.model_env() == {"SUPERVISOR_CLAUDE_MODEL": "opus", "SUPERVISOR_CLAUDE_EFFORT": "none",
                             "SUPERVISOR_CODEX_MODEL": "gpt-6.1-sol", "SUPERVISOR_CODEX_EFFORT": "ultra"}


@pytest.mark.parametrize("key,value", [
    ("claude_model", "opus; rm -rf ~"), ("claude_model", "--dangerously-skip-permissions"), ("codex_model", ""),
    ("claude_effort", "ultra"), ("codex_effort", "ultracode"), ("codex_effort", "none"), ("claude_effort", ""),
])
def test_a_model_or_depth_the_engine_would_not_take_is_refused(tmp_path, key, value):
    raw = example_raw()
    raw["bulava"][key] = value
    with pytest.raises(ConfigError) as e:
        load_config(write(tmp_path, raw))
    assert [p.split(":")[0] for p in e.value.problems] == [f"bulava.{key}"]


def _engine(tmp_path: Path, config_sh: str, night_shift: str) -> Path:
    root = tmp_path / "engine"
    (root / "bin").mkdir(parents=True)
    (root / "supervisor").mkdir()
    (root / "supervisor" / "config.sh").write_text(config_sh)
    for name in ("dispatch.sh", "worker-send.sh", "night-shift.sh"):
        f = root / "bin" / name
        f.write_text(night_shift if name == "night-shift.sh" else "#!/bin/sh\n")
        f.chmod(0o755)
    return root


def test_a_chosen_model_needs_an_engine_that_takes_it(tmp_path, monkeypatch):
    from arceus_runner import bulava
    from arceus_runner.cli import models_check
    from arceus_runner.loop import LiveModeUnavailable, require_mode_ready
    monkeypatch.setattr("arceus_runner.bulava._writable_by_us", lambda root: [])
    old = bulava.probe(_engine(tmp_path, "# SUPERVISOR_CLAUDE_MODEL only in a comment\n", "#!/bin/sh\n"))
    raw = example_raw()
    assert models_check(load_config(EXAMPLE), old).status == "ok"  # auto asks nothing of the engine
    raw["bulava"]["claude_effort"] = "xhigh"
    cfg = load_config(write(tmp_path, raw))
    c = models_check(cfg, old)
    assert c.status == "fail" and "NIGHT_SHIFT_SETTINGS=off" in c.detail and "Claude auto·xhigh" in c.detail
    live = cfg.model_copy(update={"mode": "live"})
    with pytest.raises(LiveModeUnavailable, match=r"SUPERVISOR_\{CLAUDE,CODEX\}"):
        require_mode_ready(live, old)

    new = bulava.probe(_engine(tmp_path / "new", ': "${SUPERVISOR_CLAUDE_MODEL:=}"\n',
                               '#!/bin/sh\ncase "${NIGHT_SHIFT_SETTINGS:-}" in off) ;; esac\n'))
    assert new.missing_for_models() == [] and models_check(cfg, new).status == "ok"


def test_the_engine_is_given_no_claude_check_settings(tmp_path):
    """Nothing the runner starts the engine with names the removed checks, a bulava.env that still has
    them included: only the tokens and the proxy pass from there."""
    from arceus_runner.engine import Engine
    env_file = tmp_path / "bulava.env"
    env_file.write_text("CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-test\nSUPERVISOR_CLAUDE_CHECKS=1\n"
                        "SUPERVISOR_CLAUDE_CHECKS_REQUIRED=1\n")
    env_file.chmod(0o600)
    cfg = load_config(EXAMPLE)
    cfg = cfg.model_copy(update={"paths": cfg.paths.model_copy(update={"bulava_env": env_file})})
    env = Engine(cfg).env()
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-test"
    assert not [k for k in env if k.startswith("SUPERVISOR_CLAUDE_CHECKS")], sorted(env)


def test_the_engines_own_checks_are_shown_with_their_status(tmp_path):
    from types import SimpleNamespace
    from arceus_runner.health import engine_doctor
    cfg = load_config(EXAMPLE)

    def doctor(*rows):
        engine = SimpleNamespace(cfg=cfg, doctor=lambda: {"checks": list(rows)})
        return {c.name: c for c in engine_doctor(engine)}

    team = {"name": "engine.review_team", "status": "ok", "detail": {"members": ["contract", "security", "state"]}}
    c = doctor(team)["bulava.engine.review_team"]
    assert c.status == "ok" and "contract" in c.detail
    assert doctor({**team, "status": "fail"})["bulava.engine.review_team"].status == "fail"
    assert doctor({**team, "status": "unexpected"})["bulava.engine.review_team"].status == "warn"  # not understood
    assert doctor()["bulava.doctor"].status == "warn"
    assert doctor(team)["bulava.doctor"].status == "ok"  # a doctor that answers clears its own earlier failure


def test_a_doctor_that_answers_again_clears_its_timeout(tmp_path):
    from datetime import datetime
    from types import SimpleNamespace
    from arceus_runner.engine import EngineError
    from arceus_runner.health import engine_doctor
    from arceus_runner.loop import Runner

    def failing():
        raise EngineError("night-shift.sh: timed out after 120s")

    loop = Runner.__new__(Runner)
    loop.health, loop.health_detail, loop.health_since = {}, {}, {}
    loop.notifier = None
    loop.events = SimpleNamespace(emit=lambda *a, **kw: None)
    loop.store = SimpleNamespace(set_state=lambda *a: None)
    loop.now = datetime.now
    loop._record_health(engine_doctor(SimpleNamespace(doctor=failing)))
    assert loop.health["bulava.doctor"] == "fail"
    ok = {"name": "engine.profile", "status": "ok", "detail": "server"}
    loop._record_health(engine_doctor(SimpleNamespace(doctor=lambda: {"checks": [ok]})))
    assert loop.health["bulava.doctor"] == "ok"


def test_a_service_that_would_not_come_back_after_a_reboot_is_named(monkeypatch):
    from subprocess import CompletedProcess
    monkeypatch.setattr("arceus_runner.health.shutil.which", lambda name: f"/usr/bin/{name}")

    def systemctl(**states):
        # systemctl is-enabled exits 0 for enabled-runtime too: only its word tells the two apart.
        def run(argv, **kw):
            state = states[argv[-1].replace("-", "_")]
            return CompletedProcess(argv, 0 if state.startswith("enabled") else 1, state + "\n", "")
        return run

    [c] = autostart(run=systemctl(bulava_engine="enabled", runner="disabled"))
    assert c.status == "warn"
    assert c.detail == "runner is disabled: it will not start after a reboot (sudo systemctl enable runner)"
    [c] = autostart(run=systemctl(bulava_engine="enabled-runtime", runner="enabled"))
    assert c.status == "warn" and c.detail.startswith("bulava-engine is enabled-runtime")
    [c] = autostart(run=systemctl(bulava_engine="enabled", runner="not-found"))
    assert c.status == "warn" and c.detail.startswith("runner is not-found")
    [c] = autostart(run=systemctl(bulava_engine="enabled", runner="enabled"))
    assert c.status == "ok"
    assert autostart(run=systemctl(bulava_engine="not-found", runner="not-found")) == []   # a developer's machine
    monkeypatch.setattr("arceus_runner.health.shutil.which", lambda name: None)
    assert autostart(run=systemctl(bulava_engine="disabled", runner="disabled")) == []


def test_slack_notify_idle_repeat_is_no_longer_a_setting(tmp_path):
    raw = example_raw()
    raw["slack"].setdefault("notify", {})["idle_repeat"] = "2h"
    with pytest.raises(ConfigError) as e:
        load_config(write(tmp_path, raw))
    assert e.value.problems == ["slack.notify.idle_repeat: unknown key (typo?)"]


def test_a_typo_in_a_key_is_an_error(tmp_path):
    raw = example_raw()
    raw["schedule"]["repo_synk"] = "24h"
    with pytest.raises(ConfigError, match="schedule.repo_synk: unknown key"):
        load_config(write(tmp_path, raw))


@pytest.mark.parametrize("key, value, least", [("poll_working", "30s", "1m"), ("poll_off_hours", "0s", "1m"),
                                               ("poll_local", "5s", "30s")])
def test_the_company_services_are_not_polled_more_often_than_the_floor(key, value, least):
    raw = example_raw()
    raw["schedule"][key] = value
    with pytest.raises(ValidationError, match=f"{key} must be at least {least}"):
        Config.model_validate(raw)
    raw["schedule"][key] = least
    Config.model_validate(raw)


@pytest.mark.parametrize("backoff", [{"start": "20m", "max": "15m"}, {"start": "0s", "max": "15m"}])
def test_a_backoff_that_starts_past_its_ceiling_or_at_zero_is_refused(backoff):
    raw = example_raw()
    raw["http"]["backoff"] = backoff
    with pytest.raises(ValidationError, match="'start' must be more than 0 and no more than 'max'"):
        Config.model_validate(raw)


def example_paths(text: str) -> set[tuple[str, ...]]:
    """Every key config.example.yaml names, as its full path: set or in a comment ("  # key:" is a key at the indent
    of its "#"; each space after the first one more indent), and the keys of an inline {…} under the key before it."""
    import re
    out: set[tuple[str, ...]] = set()
    stack: list[tuple[int, str]] = []
    for line in text.splitlines():
        m = re.match(r"^( *)(#( +))?([A-Za-z_][\w./*-]*|\*):(.*)$", line)
        if not m:
            continue
        indent = len(m.group(1)) + (len(m.group(3)) - 1 if m.group(2) else 0)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = (*(k for _, k in stack), m.group(4))
        out.add(path)
        stack.append((indent, m.group(4)))
        inline = re.match(r"\s*\{(.*)\}", m.group(5))
        if inline:
            out |= {(*path, k) for k in re.findall(r"([A-Za-z_]\w*)\s*:", inline.group(1))}
    return out


def test_every_key_of_the_schema_is_named_in_its_section_of_the_example():
    """CLAUDE.md: a key goes into config.py, config/config.example.yaml and its doc together. Each key the schema
    knows is named in the example at its own place, set or in a comment; under a mapping the example's own names
    (a repository, a tracker login) stand for any."""
    import typing
    from pydantic import BaseModel

    named = example_paths(EXAMPLE.read_text())

    def keys(model, prefix=()):
        for name, f in model.model_fields.items():
            path = (*prefix, f.alias or name)  # as config.yaml spells it
            yield path
            if typing.get_origin(f.annotation) is dict:  # {any name: a model}
                for v in typing.get_args(f.annotation)[1:]:
                    if isinstance(v, type) and issubclass(v, BaseModel):
                        yield from keys(v, (*path, "*"))
                continue
            for t in (f.annotation, *typing.get_args(f.annotation)):  # a model, or one of an Optional/Union
                if isinstance(t, type) and issubclass(t, BaseModel):
                    yield from keys(t, path)

    def found(path):
        return any(len(p) == len(path) and all(a == "*" or a == b for a, b in zip(path, p)) for p in named)
    missing = [".".join(k) for k in keys(Config) if not found(k)]
    assert missing == []


def test_the_examples_commented_register_and_token_names_pass_the_schema():
    """What config.example.yaml shows in comments for the advisory register and the token variables is valid."""
    raw = example_raw()
    raw["secops"].update(enabled=True, register={
        "type": "files", "advisories": "~/arceus/data/secops/advisories",
        "verdicts": "~/arceus/data/secops/verdicts.json", "author": "ACME Security <security@example.com>",
        "token_env": "ADVISORY_REGISTER_TOKEN"})
    raw["tracker"]["token_env"], raw["code_host"]["token_env"] = "YOUTRACK_TOKEN", "GITLAB_TOKEN"
    raw["code_host"]["approver"] = {"user": "acme-review-bot", "token_env": "GITLAB_REVIEW_TOKEN"}
    Config.model_validate(raw)


PLACEHOLDERS = "{key}, {summary}, {commit_subject}"


def titled(tmp_path: Path, template: str) -> Path:
    """The example config with code_host.mr_title set to `template`."""
    raw = example_raw()
    raw["code_host"]["mr_title"] = template
    return write(tmp_path, raw)


def mr_title_problems(tmp_path: Path, template: str) -> list[str]:
    """What loading the example config with this mr_title reports: an MR title the runner could not fill in, or would
    fill in wrong, stops it at start rather than at each MR."""
    with pytest.raises(ConfigError) as e:
        load_config(titled(tmp_path, template))
    return e.value.problems


def test_an_mr_is_titled_with_the_ticket_key_and_summary_unless_mr_title_is_set():
    assert load_config(EXAMPLE).code_host.mr_title == "{key}: {summary}"


@pytest.mark.parametrize("template", ["{commit_subject}", "[{key}] {commit_subject}", "{summary} ({key})",
                                      "{{{key}}} {summary}", "{key:}: {summary}"])
def test_an_mr_title_with_the_known_placeholders_loads(tmp_path, template):
    """`{{`/`}}` stand for a brace itself, as Python's str.format reads them; an empty format spec is no spec."""
    assert load_config(titled(tmp_path, template)).code_host.mr_title == template


@pytest.mark.parametrize("template, fields", [
    ("{key}: {summary}", {"key", "summary"}),
    ("{commit_subject} ({key}, {key})", {"commit_subject", "key"}),
    ("{{commit_subject}} is text", set()),
])
def test_the_mr_title_fields_are_the_placeholders_the_template_names(tmp_path, template, fields):
    """What publishing goes by to know whether a title needs the commits: a doubled brace is text, not a placeholder."""
    assert load_config(titled(tmp_path, template)).code_host.mr_title_fields == fields


@pytest.mark.parametrize("template, given", [
    ("{ticket}: {summary}", "{ticket}"), ("{}: {summary}", "{}"), ("{0}", "{0}"), ("{key.real}", "{key.real}"),
    ("{key[0]}", "{key[0]}"), ("{ticket!r}", "{ticket}"),
])
def test_an_mr_title_with_an_unknown_placeholder_is_refused_naming_the_placeholders(tmp_path, template, given):
    assert mr_title_problems(tmp_path, template) == [
        f"code_host.mr_title: {given} is not one of the placeholders {PLACEHOLDERS}"]


@pytest.mark.parametrize("template, given", [
    ("{key!r}", "{key}"), ("{summary:>10}", "{summary}"), ("{commit_subject!s:.50}", "{commit_subject}"),
])
def test_an_mr_title_placeholder_with_a_conversion_or_a_format_spec_is_refused(tmp_path, template, given):
    assert mr_title_problems(tmp_path, template) == [
        f"code_host.mr_title: {given} is written without a !conversion or :format spec: the placeholders are "
        f"{PLACEHOLDERS}"]


@pytest.mark.parametrize("template", ["{key}: {summary", "{key}}: {summary}", "{key!}: {summary}"])
def test_an_mr_title_with_a_lone_brace_or_an_unfinished_placeholder_is_refused(tmp_path, template):
    assert mr_title_problems(tmp_path, template) == [
        "code_host.mr_title: a brace without its pair or a placeholder left unfinished: the placeholders are "
        f"{PLACEHOLDERS}, a brace itself is written "
        "{{ or }}"]


@pytest.mark.parametrize("template", ["", "  "])
def test_an_empty_mr_title_is_refused(tmp_path, template):
    assert mr_title_problems(tmp_path, template) == [
        f"code_host.mr_title: must not be empty: text with the placeholders {PLACEHOLDERS}"]
