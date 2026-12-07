# agents-common memory

Lessons that outlive a session. Newest first.

- 2026-11-28: `next_version` lives here (S-99, Q3 C, v0.23.0) so every component releases from one
  source instead of a copied script. Stdlib only; CI runs
  `pipx run --spec 'git+https://github.com/szymonrychu/agents-common@v0.23.0' next-version`.
  Also S-99: markers registered with `--strict-markers`, `critical` lane (`mise run test:critical`),
  ruff C90/PLR/RET/ERA with a noqa baseline on envelope.parse, fake_orchestrator and runs.track;
  config/structure tests deleted (nomenclature, package, release, settings tests).

- 2026-11-08: `agents_common.labels` exists so the vault has one owner of the label rules and the
  labels epic has a seam to switch to. It copies the orchestrator rules verbatim; the orchestrator
  and agents-taskboard keep their own copies until that epic. `is_project_label` assumes a project
  slug is a DNS-label-like `[a-z0-9]([-a-z0-9]*[a-z0-9])?` of at most 32 characters, applied to
  normalised labels; any `project:` label that fails it is invalid. `labels_match` treats an empty
  entry as match-all and does no normalisation.

- 2026-10-25: a shared library (design D1) exists so agents-webhook and agents-schedule share one
  tested database, orchestrator-client and run-tracking layer instead of copying it; services pin
  a tag and tags are never re-pointed.
- 2026-10-25: run idempotency (design D8) rests on a marker comment in the prompt message: the
  orchestrator has no idempotency key, so `dispatch` adopts an existing message carrying the
  marker (and an existing cluster with the slug) instead of creating a second one after a crash.
- 2026-10-31: `agents_common.templating` is ported from agents-webhook's prompt sandbox but is
  context-generic: `render(template, context)` takes a plain dict (must be picklable, it crosses a
  process boundary) and the webhook-only `from_json` filter stays in the webhook. One
  `TemplateError(message, line)` covers syntax, size, timeout and runtime failures so `preview`
  can report `error{line,message}` without parsing strings; the line comes from the template frame
  in the traceback.
- 2026-11-01: `UsageQuotaRefused.retry_at(now)` is `max(resets_at or now + retry_after or now + 300 s,
  now) + 60 s`: the 60 s margin lets the usage window actually reset before the retry, the floor
  keeps a stale `resets_at` from retrying at once, and the 300 s default matches the usage poll
  period. It subclasses `OrchestratorError` (not `NotFound`) and `create_session` only adopts on
  409 `conflict`, so the refusal reaches the trigger services untouched; malformed optional
  fields in the 409 body parse to None rather than hiding the refusal.
- 2026-11-02: `Attachment` is a frozen dataclass holding raw `bytes` and the client does the
  base64 encoding (`to_json`), so callers never handle the wire format and the fake can compare
  real bytes. `download_file` streams with a cap (`max_bytes`, default 8 MiB) and aborts at the
  first chunk past it (also on a declared Content-Length), so an agent-written huge file cannot
  exhaust memory; the cap surfaces as `OrchestratorError(413, "too_large")`.
- 2026-11-03: `discard_session` is a thin DELETE returning the 202 `SessionView`; the client does not
  treat 404 specially beyond `NotFound`, because the orchestrator answers 404 both for an unknown
  session and for one the calling service did not create (ownership check), and callers close
  best effort. The fake's DELETE is a separate route from GET with a private handler
  (`_delete_session`) since the public helper `discard_session` already exists on the fake; it
  only 404s on unknown ids and does not model ownership.
- 2026-11-04: `verify_agent_token` returns `uuid.UUID | None` (confirmed id, or None on 404) instead of a
  bool: the orchestrator answer echoes a session id and the caller must check it is the one it
  asked about, so the client hands it over rather than hiding it. 404 is not an error here
  because the orchestrator uses one 404 for every refusal; all other statuses still raise.
- 2026-11-09: projects (v0.12.0; labels shipped in v0.11.0). `Preset.project`/`Session.project` default "default";
  `Project` model; `create_session(..., project=)` adopts a 409 `conflict` session via
  `GET /api/v1/sessions?slug=` only when its project matches (any when project is None), else
  re-raises, so a slug clash across projects is never silently adopted. `list_projects` and
  `get_project` (NotFound on 404, archived included) back taskboard's ProjectLookup. The fake
  seeds `default`, has `add_project`, `add_preset(project=)`, and answers 422 `unknown_project` /
  `project_archived` on create like the orchestrator.
- 2026-11-09: `labels_match` (v0.13.0, T-72, user decision Q25 A): only `project:` labels restrict. Why: the
  user tags every vault entry with descriptive labels (admin, github, ...) and presets carry none, so
  intersecting all labels made every attach fail 422 vault_label_mismatch. Other labels stay stored and
  shown but never decide; the target stays the preset's effective labels (preset labels + project:<slug>).
- 2026-11-12: `Session.summary` / `is_up` (v0.14.0, T-138). `is_up` needs `desired == "active"`, `start_state == "ready"` and `ready > 0`. Why: the matrix connector marks a Messenger chat read at handoff, and a bootstrap_failed or deleting session must never mark a chat read; a missing summary (older orchestrator, list rows) means unknown and is treated as not up.
- 2026-11-12: `ready_with_session` (next free minor after v0.15.0, expected v0.16.0, T-167). `SessionSummary.ready_with_session: int = 0` and `is_up` requires it `> 0` (replacing `ready > 0`). Why: `ready` counts pods whose readinessProbe passes, which says nothing about a wrapper session, so the connector marked a chat read while no agent could take the message. No compat shim: an orchestrator without the field yields 0 (pydantic default), so `is_up` is false and the connector's `sent` tracker path sends the receipt, which is the accurate path. Deploy the orchestrator first. The fake's `set_session_ready` takes `ready_with_session=1`.
- 2026-11-12: `from_user` (v0.15.0, T-137). v0.14.0 was already taken by `Session.summary`, so this is v0.15.0. `post_message` and the runs helpers send `from_user` only when not None, so callers that never set it work against any orchestrator; an adopted (marker) message is never re-posted and so never re-stamped. Why: the orchestrator stamps `last_user_message_at` in the same transaction as the enqueue, and a retry must not move the timestamp.
- 2026-11-14: trigger chain helpers (v0.17.0, T-325, S-50). `session_finished` treats a 404, `close_requested_at` set or `desired != active` as finished, whichever comes first, because a chain must fire when the agent self-closes, not only when the row is deleted; transient errors propagate so the watcher retries instead of chaining early. `result_text` caps at 8000 characters and returns None for a non-completed turn, so a failed turn never feeds a next prompt. `RecordingClient` subclasses `OrchestratorClient` but forwards every public attribute to the inner client via `__getattribute__`, so it stays correct as the client grows methods; it generalises agents-schedule's `_RecordingClient`.
- 2026-11-14: `dispatch(..., project=)` (v0.18.0, S-51). `project` goes to `create_session(preset, slug, project=)`; None keeps the preset's project. Why: spec approval autostart in agents-taskboard must put the implementation session in the spec's project, not the preset's; replay with the same slug and project adopts the existing session (409 adopt only on matching project).
- 2026-11-17: `envelope` (v0.19.0, T-559, S-70). Registry-driven so the hive tags (S-71) are a second `Registry` with no parser change. `TagSpec.body_required` (default True) is an addition to the planned fields: S-71 bodies are required, chat-send's is waived by `files` via `body_required_unless`. `s<n>` reply ids give a dedicated error (decision: send ids are not echoed to agents). A tag that fails validation still consumes its body, so an invalid envelope never leaks its text as a second parse. Unclosed tags consume only the opening line, so later envelopes are still found.
- 2026-11-22: `frames.message_in` takes extra attributes as `**attrs` and strips one trailing underscore from a name, because Python cannot spell a kwarg `for`; `notice` takes the reference positionally and always renders it as `for`.
- 2026-11-22: create overrides (v0.21.0, S-83 step 2, T-670). `dispatch` takes `overrides=` (the caller passes `binding.overrides`) because `PresetBinding` is not an argument of `dispatch`; None keeps the body byte-identical so older orchestrators are unaffected. The fake exposes `replicas` and `start_prompt` as top-level keys of the session dict (None when not overridden); the `Session` model ignores them.
- 2026-11-28: soft usage refusal (next tag v0.24.0, S-101 step 4). A 409 with code `usage_quota` or `usage_soft_quota` (`USAGE_REFUSAL_CODES`) becomes `UsageQuotaRefused` and `.code` keeps the server's code, so schedule/webhook hold and retry on both while the code stays distinguishable. The fake's `refuse_usage` takes `code=`.
- 2026-11-30: entrypoint overrides (v1.0.0, S-128 step 3, T-885). `PresetBinding.entrypoint` and `dispatch(entrypoint=)` replace `overrides` with no shim (major, `feat!`): the only caller was agents-schedule, migrated in the next step, and a binding must now say where the overrides came from (kind, ref) and who wrote them because the orchestrator merges and ceilings by that. `Entrypoint` lives in orchestrator.py (re-exported through runs.py imports) because runs.py imports the client, not the reverse. `OverridesRefused` is raised from `_error_from` for the override codes (incl. `privileged_target`) so a create at fire time and `check_overrides` at save time fail the same way; `check_overrides` no longer re-wraps: `_error_from` classifies on the route, so only the override codes (plus `invalid_request` on the check route) are `OverridesRefused` and e.g. an auth `forbidden` stays a plain `OrchestratorError` (2026-11-30 review fix). The error body is parsed once. `_request` returns None for an empty body (the 204).
- 2026-11-30: `dispatch` finishes the run failed with `<code>: <message>` and re-raises on `OverridesRefused`, like NotFound: the refusal is permanent (binding bad against a tightened preset), so retrying would loop; one place for all three trigger services. The fake's `refuse_overrides` also refuses creates that carry an entrypoint, so the fire-time path is testable.
- 2026-12-06: `Session.spec` and `Session.is_superleader` (S-251 step 2, T-1171). The orchestrator's SessionView carries the session spec; superleader means `spec.session_messaging` true (the orchestrator's `_SUPERLEADER` SQL, COALESCE to false). Why: taskboard's autostart at_limit must not count superleader sessions (an always-on one ate the cap on 2026-12-05).
- 2026-12-06: `create_session(spec_key=, spec_trigger=)` and `attach_spec` (v1.2.0, S-251 step 6, T-1175). Both fields are sent only when not None, so an orchestrator without S-251 sees an unchanged body; `attach_spec` returns the queued message id (the orchestrator answers 202 `{spec_key, message_id}`). Why: taskboard starts sessions for a spec and must make the new or running session the spec's assignee in one call.
- 2026-12-07: `Preset.superleader_manageable` (v1.3.0, S-269). Mirrors the orchestrator's preset flag (default False when absent) so consumers read it through `get_preset` instead of raw HTTP.
