# agents-common

Shared Python library for the agents trigger services (agents-webhook, agents-schedule):
database access, settings, orchestrator client, run tracking and test fixtures, so each
service stays small.

## Install

    agents-common @ git+https://github.com/szymonrychu/agents-common@v1.0.0

Test helpers need the extra: `agents-common[testing] @ git+https://github.com/szymonrychu/agents-common@v1.0.0`.

## `settings`

Public names: `BaseServiceSettings`, `SettingsError`, `load_settings`.

    from agents_common.settings import BaseServiceSettings, load_settings

    class Settings(BaseServiceSettings):
        webhook_secret: str

    settings = load_settings(Settings)  # raises SettingsError naming every missing variable

## `db`

Public names: `open_pool`, `listen`, `notify`, `run_migrations`, `MigrationError`, `claim`,
`transition`.

    from agents_common.db import open_pool, run_migrations, transition

    run_migrations(url, "myservice.migrations")
    pool = await open_pool(url)
    # status-guarded update: only moves the row when it is still in the expected status

## `runtime`

Public names: `advisory_singleton`, `run_service`, `lock_key`, `LostLock`.

    from agents_common.runtime import advisory_singleton

    async with advisory_singleton(pool, "agents-schedule"):
        ...  # only one replica holds the Postgres advisory lock at a time

## `orchestrator`

Client of the agents-orchestrator session API (`/api/v1/sessions`, `/api/v1/sessions/{id}`,
`/api/v1/sessions/{id}/messages`).

Public names: `OrchestratorClient` (`create_session`, `get_session`, `list_sessions`,
`discard_session`, `verify_agent_token`, `list_messages`, `post_message`, `get_message`, `download_file`, `list_presets`, `get_preset`), `Attachment`, `AttachmentMeta`, `Preset`, `Session`, `SessionSummary`, `Turn`,
`Message` (`session_id`, `command`, `attachments`), `CommandOutcome`, `OrchestratorError`, `NotFound`,
`UsageQuotaRefused`, `OrchestratorUnavailable`.
`Preset.spec` is the sparse preset spec and `Preset.reuse_running_agent` its optional
agent-reuse flag; `Session.status` is the session status document. `Message.command` is a
command message's outcome (`state` completed, failed or cancelled, `result`, `error`,
`turn_id`, `at`), None for a turn message and for a command with no outcome yet.
`Session.summary` is a `SessionSummary` (`ready`, `start_state` booting, ready or
bootstrap_failed, `ready_with_session`) or None; `Session.is_up` is true only when `desired` is
`active`, `start_state` is `ready` and `ready_with_session > 0`, i.e. an agent is ready and holds a
wrapper session (a missing summary, or an orchestrator that does not send the field, is not up). `get_session` carries the summary; list
rows may not.

    from agents_common.orchestrator import OrchestratorClient

    async with OrchestratorClient(base_url, token) as client:
        session = await client.create_session(preset_id, "run-42")  # idempotent on slug
        await client.post_message(session.id, "hello")

`create_session` raises `UsageQuotaRefused` (an `OrchestratorError`, 409 code `usage_quota` or `usage_soft_quota`) when
the Claude usage gate refuses a new session; `.code` carries the server's code. It carries `metric`, `percent`, `limit`,
`resets_at` and `retry_after` (the body's `error.retry_after`, else the `Retry-After` header; each
None when absent). `retry_at(now)` is when to try again: `resets_at` (else `now + retry_after`,
else `now + 300 s`) plus 60 s, never earlier than `now + 60 s`. Needs agents-orchestrator 3.1.0.

`post_message(session_id, text, attachments=[Attachment(name, mime, data)])` sends files with a
message; `data` is raw bytes and the client base64-encodes it. `Message.attachments` lists
`AttachmentMeta` (`name`, `mime`, `size`, `path`), never the bytes.
`download_file(session_id, path, agent_id=None, max_bytes=8388608)` returns the bytes of a file the
agent wrote in its workdir; it streams and raises `OrchestratorError(413, "too_large")` as soon as
the body passes `max_bytes`. `list_sessions()` returns every `Session`.
`discard_session(session_id)` starts deleting a session (DELETE, 202) and returns it; 404 is
`NotFound`. The fake records the ids in `discarded`.
`verify_agent_token(session_id, token)` asks the service port whether `token` is the agent token of
a session this service created (POST, token in the body, never in the URL or an error): it returns
the session id the orchestrator confirmed (200) or `None` (404, which never says why); any other
status raises. The caller must compare the returned id with the one it asked about. The fake
takes `set_agent_token(session_id, token, answer_id=None)`.

## `fake_orchestrator`

Public names: `FakeOrchestrator` (an in-process ASGI app speaking the agents-orchestrator
session API; its `sessions` and `messages` dicts are the store).
Helpers: `add_preset(name, is_default=False, spec=None)`, `mark_sent(message_id)`,
`discard_session(session_id)` (desired `deleting`, queued messages cancelled, posts answer 409
`session_deleting`), `remove_session(session_id)` (404), `complete_turn`, `fail_turn`,
`complete_command(message_id, result="ok", turn_id=None)` and
`fail_command(message_id, error, state="failed")` (`state` `failed` or `cancelled`; both mark the
message `sent` with that command outcome),
`refuse_usage(resets_at, *, metric="seven_day", percent=90.0, limit=80, times=1, code="usage_quota")` (the next
`times` `create_session` calls answer the 409 `code` refusal (`usage_quota` or `usage_soft_quota`) with a `Retry-After` header
and create nothing),
`put_file(session_id, path, data)` (makes it downloadable),
`set_session_ready(session_id, ready=1, start_state="ready", ready_with_session=1)` (new sessions start `booting` with `ready` and `ready_with_session` 0), the `attachments`, `files` and
`downloads` stores,
`fail_next(route, status)` (route labels are client method names plus `list_sessions`,
`create_session`, `get_session`, `download_file`, `discard_session`, `verify_agent_token`).

    from agents_common.fake_orchestrator import FakeOrchestrator

    fake = FakeOrchestrator()
    client = OrchestratorClient("http://orch", fake.token, transport=httpx.ASGITransport(app=fake.app))

## `runs`

Public names: `dispatch`, `post_update`, `running_session`, `session_finished`, `result_text`,
`RESULT_TEXT_MAX`, `RecordingClient`, `deliver`, `track_delivery`,
`track`, `marker`, `RunRef` (`session_id`), `RunStore` (`set_session`, `set_message`,
`finish`), `PresetBinding`, `RunStatus`, `RunId`. A missing preset fails the run with
`preset_not_found`, a missing session with `session_not_found`.

    from agents_common.runs import dispatch, marker

    run = await dispatch(client, store, run, text, marker("webhook", run.id))
    # safe to call again after a crash: no second session, no second message

`dispatch`, `post_update` and `deliver` take an optional `attachments` list and pass it to
`post_message`.

`create_session(..., entrypoint=Entrypoint(kind, ref, overrides, written_by))` sends the body's
`entrypoint` block (omitted when None; manual `overrides=` still goes in `overrides`);
`PresetBinding.entrypoint` carries it and `dispatch(..., entrypoint=)` passes it on.
`check_overrides(preset_id, overrides, written_by)` asks the orchestrator whether a create would
accept the overrides (204) and raises `OverridesRefused(status, code, fields)` on 422/403, so a
trigger service refuses a bad binding at save time. A create refused for the same codes raises
`OverridesRefused` too. The fake records the `entrypoint` on the created session, records checks
in `override_checks` and refuses them after `refuse_overrides(status, code, fields)`.

`dispatch` lets `UsageQuotaRefused` propagate and finishes nothing: the run stays in progress
for the caller to hold until `exc.retry_at(now)`.

Agent reuse: `running_session(client, session_id)` returns the session only while it exists
with desired `active`. `deliver(...)` posts like `post_update` but returns None (run left open)
when the session is gone, so the caller can create a new one. `track_delivery(client, store, run,
timeout_seconds=...)` returns "handled" (message sent, run finished), "gone" (message cancelled,
failed or missing, run left open), or None (still pending; past the timeout the run is finished
failed with `timeout`).

`track(client, store, run, now, timeout_seconds)` finishes the run by its message: a completed
turn is handled, a failed or cancelled message is `message_failed` / `message_cancelled`, a failed
turn is `turn_failed`. A command message with no turn is judged by its outcome: completed (`ok`,
`dismissed`, `skipped_cache`) is handled, failed is `command_<error>` (for example
`command_unknown_command`, `command_dialog_stuck`, `command_timeout`; `command_failed` when the
outcome has no error code) and cancelled is `command_cancelled`. A command promoted to a turn
(result `turn`) is decided by its turn. With no decision past `timeout_seconds` the run fails with
`timeout`.

## `testing`

Public names: fixtures `pg_url`, `migrated_db` (a pytest plugin registered via the `pytest11`
entry point; needs the `testing` extra and Docker).

    def test_it(migrated_db):
        url = migrated_db("myservice.migrations")  # fresh DB cloned from a migrated template

## `templating`

Public names: `render`, `validate`, `undeclared_variables`, `preview`, `TemplateError`. Sandboxed
Jinja2; `render` runs in a killable child bounded by `timeout` and `memory_mb`.

    from agents_common.templating import render, validate, undeclared_variables, preview

    validate("Hi {{ name }}")                       # raises TemplateError (message, line) if invalid
    undeclared_variables("Hi {{ name }}")           # ["name"]
    render("Hi {{ name }}", {"name": "x"})          # "Hi x"
    render("{{ (raw | from_json).a }}", {"raw": '{"a": 1}'})   # "1"; from_json parses a JSON string
    preview("Hi {{ name }}", {})                    # {rendered, error{line,message}, variables}; never raises

## `service_gate`

Public names: `ServiceTokenGate`, `load_tokens`, `EXEMPT_PATHS`. ASGI guard for a token-gated
admin listener: 401 (one shared body, `WWW-Authenticate: Bearer`) unless the bearer token matches
one of the accepted tokens; GET/HEAD on `/healthz` and `/readyz` are exempt; websockets are closed.
Tokens are compared by sha256 digest with `hmac.compare_digest` against every entry, and the
presented token is never logged.

    from agents_common.service_gate import ServiceTokenGate, load_tokens

    app = ServiceTokenGate(app, load_tokens("/etc/tokens/admin"))  # one token per line

## `labels`

Public names: `normalize_label`, `normalize_labels`, `is_project_label`, `labels_match`,
`LABEL_MAX_LEN`, `LABELS_MAX`, `PROJECT_PREFIX`, `PROJECT_SLUG_MAX`. A label is trimmed and
lowercased, 1 to 40 characters of `a-z0-9-_.:`; a list is deduplicated in first-seen order and
holds at most 20 labels (`ValueError` otherwise). The `project:` prefix is reserved: a project
label is `project:<slug>` with a slug of 1 to 32 characters of `a-z0-9-` that starts and ends
alphanumeric; callers apply `is_project_label` to normalised labels, and a label that starts with
`project:` and is not a project label is invalid. `labels_match(entry, target)` lets only
`project:` labels restrict: it is true when the entry has no `project:` label (unlabelled, or tags
only), else when the target holds at least one of the entry's `project:` labels; every other
label is a descriptive tag and never decides (inputs are already normalised).

    from agents_common.labels import labels_match, normalize_labels

    labels_match(normalize_labels(["Project:X"]), ["project:x"])  # True
    labels_match(["admin", "github"], ["project:x"])  # True: tags never restrict
    labels_match(["admin", "project:y"], ["project:x"])  # False

## `envelope`

Public names: `parse`, `Parsed`, `Envelope`, `EnvelopeError`, `Registry`, `TagSpec`, `Validator`,
`CHAT_TAGS`, `unescape`, `message_id`, `room`, `files`, `react_key`, `FILES_MAX`, `SNIPPET_MAX`.
Pure stdlib parser for tag envelopes in agent text. A tag counts only at a line start (leading
spaces or tabs allowed) outside ``` and ~~~ fences. A `Registry` maps tag names to a `TagSpec`
(attribute validators, required attributes, body cap, self-closing) and lists family prefixes: an
unregistered line-start tag of a family (for example `<chat-status>`) is an error. Attributes are
double-quoted and unescape only `&amp; &lt; &gt; &quot; &apos;`; a body is raw text up to the first
closing tag. `index` numbers every recognised opening tag, valid or not, from 1. `CHAT_TAGS`:
`chat-send` (attrs `room`, `reply_to`, `files`; body at most 20000 chars, empty only with `files`)
and `chat-react` (self-closing, `to` and `key` required).

    from agents_common.envelope import CHAT_TAGS, parse

    parsed = parse('<chat-send room="r">hi</chat-send>', CHAT_TAGS)
    parsed.envelopes[0].body  # "hi"

`HIVE_TAGS` (families `session-`, `agent-`, `project-`) registers `session-send` (`to` required,
`handled`, `lane` regular or idle; body at most 16000), `agent-send` (`to` required, a DNS-1123 pod
name or `leader`; `lane`, `notify="idle"`; body at most 60000) and `project-post` (`to`, `reply_to`,
`handled`, `project`; body at most 4000); every body is required. `merge_registries(*registries)`
unions tags and families so one `parse` numbers chat and hive envelopes together; a duplicate tag
raises `ValueError`.

## `frames`

Public names: `message_in`, `notice`, `escape_body`, `escape_attr`. Pure stdlib builders for the
`<message-in>` frames sent to agents. `escape_body` escapes `& < >` (newlines kept), `escape_attr`
also `"`. `message_in(channel, sender, msg_id, body, trailer, **attrs)` renders `channel`, `from`,
`id`, then the attrs in call order (None skipped; a trailing underscore is dropped, so `for_` is
`for`), the escaped body, the closing tag and the trailer. `notice(sender, ref, status, reason=None)`
renders the self-closing `channel="notice"` frame; status is `idle`, `delivered`, `refused` or
`failed`, else `ValueError`.

    from agents_common.frames import notice

    notice("s-2", "a99", "failed", "hop_limit")

## Versioning

Releases are git tags `vMAJOR.MINOR.PATCH`. Tags are never re-pointed: a fix is a new tag.
Consumers pin a tag in their dependency line.

Release jobs compute the next version with
`pipx run --spec 'git+https://github.com/szymonrychu/agents-common@v1.0.0' next-version`
(prints nothing when HEAD is already released).
