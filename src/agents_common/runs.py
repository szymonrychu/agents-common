"""Idempotent dispatch and tracking of one triggered run (design D8).

A run owns one agents-orchestrator session (deterministic slug) and one prompt message carrying
a marker. agents-orchestrator has no idempotency key, so every step is skipped when its id is
already stored and a message carrying the marker is adopted instead of posting another: calling
`dispatch` again after a crash at any point creates no second session and posts no second message.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol, runtime_checkable

from agents_common.orchestrator import (
    Attachment,
    Entrypoint,
    Message,
    NotFound,
    OrchestratorClient,
    OrchestratorError,
    OverridesRefused,
    Session,
)

RunStatus = Literal["handled", "failed"]
RunId = int | str
RESULT_TEXT_MAX = 8000


@dataclass(frozen=True)
class PresetBinding:
    """What a trigger maps to: a preset and an optional prompt template."""

    preset_id: str
    prompt_template: str | None = None
    entrypoint: Entrypoint | None = None


@dataclass(frozen=True)
class RunRef:
    """The run columns a service stores."""

    id: RunId
    slug: str
    preset_id: str
    session_id: str | None
    message_id: str | None
    started_at: datetime


@runtime_checkable
class RunStore(Protocol):
    """Writes of one run; each is a status-guarded update on an in-progress row."""

    async def set_session(self, run_id: RunId, session_id: str) -> None: ...

    async def set_message(self, run_id: RunId, message_id: str) -> None: ...

    async def finish(self, run_id: RunId, status: RunStatus, reason: str | None) -> bool: ...


def marker(run_kind: str, run_id: RunId) -> str:
    return f"<!-- agents-{run_kind}:{run_id} -->"


async def dispatch(
    client: OrchestratorClient,
    store: RunStore,
    run: RunRef,
    text: str,
    marker: str,
    attachments: Sequence[Attachment] | None = None,
    *,
    from_user: bool | None = None,
    project: str | None = None,
    entrypoint: Entrypoint | None = None,
) -> RunRef:
    """Create the run's session and post its prompt, each step at most once.

    `project` places the session in that project; None keeps the preset's project.
    `entrypoint` (a `PresetBinding.entrypoint`) is sent as the create's entrypoint block.

    A missing preset or session finishes the run failed (`preset_not_found`,
    `session_not_found`) and re-raises the NotFound; refused overrides (`OverridesRefused`, a
    permanent refusal: the binding is bad against the preset) finish the run failed with
    "<code>: <message>" and re-raise; other agents-orchestrator errors propagate,
    among them `UsageQuotaRefused` (the usage gate refused the session): nothing is finished and
    the run is left as it was, so the caller can hold it until `retry_at`.
    """
    session_id = run.session_id
    if session_id is None:
        try:
            session = await client.create_session(
                run.preset_id, run.slug, project=project, entrypoint=entrypoint
            )
        except NotFound:
            await store.finish(run.id, "failed", "preset_not_found")
            raise
        except OverridesRefused as exc:
            await store.finish(run.id, "failed", f"{exc.code}: {exc.message}")
            raise
        session_id = str(session.id)
        await store.set_session(run.id, session_id)
        run = dataclasses.replace(run, session_id=session_id)
    return await _post_once(
        client, store, run, session_id, text, marker, attachments, from_user=from_user
    )


async def post_update(
    client: OrchestratorClient,
    store: RunStore,
    run: RunRef,
    session_id: str,
    text: str,
    marker: str,
    attachments: Sequence[Attachment] | None = None,
    *,
    from_user: bool | None = None,
) -> RunRef:
    """Post `text` to an existing session with the same adopt-before-post rule."""
    if run.session_id is None:
        await store.set_session(run.id, session_id)
        run = dataclasses.replace(run, session_id=session_id)
    return await _post_once(
        client, store, run, session_id, text, marker, attachments, from_user=from_user
    )


async def running_session(client: OrchestratorClient, session_id: str) -> Session | None:
    """The session while it exists with desired `active`; None when gone or being deleted.

    OrchestratorUnavailable propagates.
    """
    try:
        session = await client.get_session(session_id)
    except NotFound:
        return None
    return session if session.desired == "active" else None


async def session_finished(client: OrchestratorClient, session_id: str) -> bool:
    """True when the session is gone, asked to close or is no longer desired `active`.

    OrchestratorUnavailable and other OrchestratorError propagate (the caller retries).
    """
    try:
        session = await client.get_session(session_id)
    except NotFound:
        return True
    return session.close_requested_at is not None or session.desired != "active"


def result_text(message: Message | None) -> str | None:
    """The final text of a completed turn, capped at RESULT_TEXT_MAX characters; else None."""
    if message is None or message.turn is None or message.turn.status != "completed":
        return None
    if message.turn.final_text is None:
        return None
    return message.turn.final_text[:RESULT_TEXT_MAX]


class RecordingClient(OrchestratorClient):
    """The client of `inner`, remembering the last message `get_message` returned in `message`.

    Every other call goes to `inner` unchanged.
    """

    def __init__(self, inner: OrchestratorClient) -> None:
        self._inner = inner
        self.message: Message | None = None

    async def get_message(self, message_id: int) -> Message:
        message = await self._inner.get_message(message_id)
        self.message = message
        return message

    def __getattribute__(self, name: str):
        if name.startswith("_") or name in ("message", "get_message"):
            return object.__getattribute__(self, name)
        return getattr(object.__getattribute__(self, "_inner"), name)


async def deliver(
    client: OrchestratorClient,
    store: RunStore,
    run: RunRef,
    session_id: str,
    text: str,
    marker: str,
    attachments: Sequence[Attachment] | None = None,
    *,
    from_user: bool | None = None,
) -> RunRef | None:
    """Like `post_update`, but a gone session returns None and leaves the run open.

    Gone means 404 `not_found`, or 409 / 410 on the post (session being deleted); the caller
    then falls back to a new session.
    """
    if run.session_id is None:
        await store.set_session(run.id, session_id)
        run = dataclasses.replace(run, session_id=session_id)
    try:
        return await _post_once(
            client,
            store,
            run,
            session_id,
            text,
            marker,
            attachments,
            fail_run=False,
            from_user=from_user,
        )
    except NotFound:
        return None
    except OrchestratorError as exc:
        if exc.status in (409, 410):
            return None
        raise


async def _post_once(
    client: OrchestratorClient,
    store: RunStore,
    run: RunRef,
    session_id: str,
    text: str,
    marker: str,
    attachments: Sequence[Attachment] | None = None,
    *,
    fail_run: bool = True,
    from_user: bool | None = None,
) -> RunRef:
    if run.message_id is not None:
        return run
    try:
        existing = await client.list_messages(session_id)
        adopted = next((m for m in existing if m.text and marker in m.text), None)
        message = adopted or await client.post_message(
            session_id, f"{text}\n\n{marker}", attachments=attachments, from_user=from_user
        )
    except NotFound:
        if fail_run:
            await store.finish(run.id, "failed", "session_not_found")
        raise
    message_id = str(message.id)
    await store.set_message(run.id, message_id)
    return dataclasses.replace(run, message_id=message_id)


async def track(  # noqa: PLR0911
    client: OrchestratorClient,
    store: RunStore,
    run: RunRef,
    now: datetime,
    timeout_seconds: float,
) -> RunStatus | None:
    """Poll the run's message once; finish the run when it is decided.

    A turn decides the run; a command message with no turn is decided by its outcome: completed
    is handled, failed is `command_<error>` (`command_failed` without one), cancelled is
    `command_cancelled`. A command promoted to a turn (result `turn`) and a command with no
    outcome yet wait for the turn or the timeout.

    Returns the status the run was finished with, or None while it is still running.
    OrchestratorUnavailable propagates so the caller retries on its next tick.
    """
    if run.message_id is None:
        raise ValueError(f"run {run.id} has no message to track")
    try:
        message = await client.get_message(int(run.message_id))
    except NotFound:
        return await _finish(store, run, "failed", "session_not_found")
    turn = message.turn
    if turn is not None and turn.status == "completed":
        return await _finish(store, run, "handled", None)
    if message.status in ("failed", "cancelled"):
        return await _finish(store, run, "failed", f"message_{message.status}")
    if turn is not None and turn.status == "failed":
        return await _finish(store, run, "failed", "turn_failed")
    command = message.command
    promoted = command is not None and command.state == "completed" and command.result == "turn"
    if turn is None and command is not None and not promoted:
        if command.state == "completed":
            return await _finish(store, run, "handled", None)
        if command.state == "cancelled":
            return await _finish(store, run, "failed", "command_cancelled")
        return await _finish(store, run, "failed", f"command_{command.error or 'failed'}")
    if (now - run.started_at).total_seconds() > timeout_seconds:
        return await _finish(store, run, "failed", "timeout")
    return None


async def track_delivery(
    client: OrchestratorClient,
    store: RunStore,
    run: RunRef,
    *,
    timeout_seconds: float,
    now: datetime | None = None,
) -> Literal["handled", "gone"] | None:
    """Poll a delivered message once.

    `sent` finishes the run handled; cancelled, failed or a missing message returns "gone"
    without finishing so the caller can fall back; past the timeout the run is finished
    failed (`timeout`); still queued or dispatching returns None.
    """
    if run.message_id is None:
        raise ValueError(f"run {run.id} has no message to track")
    try:
        message = await client.get_message(int(run.message_id))
    except NotFound:
        return "gone"
    if message.status == "sent":
        await store.finish(run.id, "handled", None)
        return "handled"
    if message.status in ("cancelled", "failed"):
        return "gone"
    now = now or datetime.now(UTC)
    if (now - run.started_at).total_seconds() > timeout_seconds:
        await store.finish(run.id, "failed", "timeout")
    return None


async def _finish(store: RunStore, run: RunRef, status: RunStatus, reason: str | None) -> RunStatus:
    await store.finish(run.id, status, reason)
    return status
