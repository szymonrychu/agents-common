"""In-memory fake of the agents-orchestrator service API, for tests and e2e."""

from __future__ import annotations

import base64
import binascii
import uuid
from datetime import UTC, datetime
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from agents_common.orchestrator import Attachment


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class FakeOrchestrator:
    """Serves the agents-orchestrator service-port routes the client uses (presets, sessions,
    messages, projects). `app` is an ASGI app."""

    def __init__(self, token: str = "test-token"):
        self.token = token
        self.presets: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.projects: dict[str, dict[str, Any]] = {}
        self.add_project("default", "Default")
        self.messages: dict[int, dict[str, Any]] = {}
        self.attachments: dict[int, list[Attachment]] = {}
        self.files: dict[tuple[str, str], bytes] = {}
        self.downloads: list[tuple[str, str, str | None]] = []
        self.requests: list[Request] = []
        self.discarded: list[str] = []
        self.agent_tokens: dict[str, tuple[str, str]] = {}
        self._fail: dict[str, list[int]] = {}
        self._usage_refusals: list[tuple[datetime, str, float, int, str]] = []
        self.override_checks: list[dict[str, Any]] = []
        self._overrides_refusal: tuple[int, str, list[str]] | None = None
        self._next_message_id = 1
        self.app = Starlette(
            routes=[
                Route("/api/v1/presets", self._wrap("list_presets", self._list_presets)),
                Route("/api/v1/presets/{id}", self._wrap("get_preset", self._get_preset)),
                Route(
                    "/api/v1/presets/{id}/overrides/check",
                    self._wrap("check_overrides", self._check_overrides),
                    methods=["POST"],
                ),
                Route(
                    "/api/v1/sessions",
                    self._wrap("sessions", self._sessions),
                    methods=["GET", "POST"],
                ),
                Route("/api/v1/projects", self._wrap("list_projects", self._list_projects)),
                Route("/api/v1/projects/{slug}", self._wrap("get_project", self._get_project)),
                Route("/api/v1/sessions/{id}", self._wrap("get_session", self._get_session)),
                Route(
                    "/api/v1/sessions/{id}",
                    self._wrap("discard_session", self._delete_session),
                    methods=["DELETE"],
                ),
                Route(
                    "/api/v1/sessions/{id}/spec",
                    self._wrap("attach_spec", self._attach_spec),
                    methods=["POST"],
                ),
                Route(
                    "/api/v1/sessions/{id}/agent-token/verify",
                    self._wrap("verify_agent_token", self._verify_agent_token),
                    methods=["POST"],
                ),
                Route(
                    "/api/v1/sessions/{id}/messages",
                    self._wrap("messages", self._messages),
                    methods=["GET", "POST"],
                ),
                Route(
                    "/api/v1/sessions/{id}/files/download",
                    self._wrap("download_file", self._download_file),
                ),
                Route("/api/v1/messages/{id}", self._wrap("get_message", self._get_message)),
            ]
        )

    # helpers -------------------------------------------------------------

    def add_preset(
        self,
        name: str,
        is_default: bool = False,
        spec: dict[str, Any] | None = None,
        labels: list[str] | None = None,
        project: str = "default",
    ) -> _PresetRef:
        pid = str(uuid.uuid4())
        self.presets[pid] = {
            "id": pid,
            "name": name,
            "is_default": is_default,
            "spec": dict(spec or {}),
            "labels": list(labels or []),
            "project": project,
            "created_at": _now(),
            "updated_at": _now(),
        }
        return _PresetRef(uuid.UUID(pid), name)

    def add_project(
        self, slug: str, name: str, description: str = "", archived: bool = False
    ) -> None:
        """Add (or replace) a project; `default` exists from the start."""
        self.projects[slug] = {
            "slug": slug,
            "name": name,
            "description": description,
            "archived": archived,
            "created_at": _now(),
            "updated_at": _now(),
            "presets": None,
            "sessions": None,
        }

    def put_file(self, session_id: str, path: str, data: bytes) -> None:
        """Make `path` downloadable from the session's workdir."""
        self.files[(str(session_id), path)] = data

    def mark_sent(self, message_id: int) -> None:
        self.messages[message_id]["status"] = "sent"

    def set_session_ready(
        self,
        session_id: str,
        ready: int = 1,
        start_state: str = "ready",
        ready_with_session: int = 1,
    ) -> None:
        """Set the session's readiness summary (a fresh session is booting with no ready agent)."""
        self.sessions[str(session_id)]["summary"] = {
            "ready": ready,
            "start_state": start_state,
            "ready_with_session": ready_with_session,
        }

    def discard_session(self, session_id: str) -> None:
        """Start deleting the session: desired becomes `deleting`, queued messages are cancelled
        and posts answer 409 `session_deleting`."""
        self.sessions[str(session_id)]["desired"] = "deleting"
        for msg in self.messages.values():
            if msg["session_id"] == str(session_id) and msg["status"] == "queued":
                msg["status"] = "cancelled"

    def request_close(self, session_id: str) -> None:
        """The session asked to close (self-close): `close_requested_at` is set to now."""
        self.sessions[str(session_id)]["close_requested_at"] = _now()

    def remove_session(self, session_id: str) -> None:
        """The session row is gone: it and its messages answer 404."""
        sid = str(session_id)
        del self.sessions[sid]
        self.messages = {i: m for i, m in self.messages.items() if m["session_id"] != sid}

    def complete_turn(self, message_id: int, final_text: str) -> None:
        msg = self.messages[message_id]
        msg["status"] = "sent"
        msg["turn"] = {
            "status": "completed",
            "started_at": _now(),
            "completed_at": _now(),
            "final_text": final_text,
        }

    def fail_turn(self, message_id: int) -> None:
        msg = self.messages[message_id]
        msg["status"] = "failed"
        msg["error"] = "turn failed"
        msg["turn"] = None

    def complete_command(
        self, message_id: int, result: str = "ok", turn_id: str | None = None
    ) -> None:
        """Mark a command message sent with a completed outcome (result `turn` with `turn_id`
        is a command promoted to a turn)."""
        self._command_outcome(message_id, "completed", result, None, turn_id)

    def fail_command(self, message_id: int, error: str | None, state: str = "failed") -> None:
        """Mark a command message sent with a failed or cancelled outcome."""
        if state not in ("failed", "cancelled"):
            raise ValueError(f"fail_command state must be failed or cancelled, not {state!r}")
        self._command_outcome(message_id, state, None, error, None)

    def _command_outcome(
        self,
        message_id: int,
        state: str,
        result: str | None,
        error: str | None,
        turn_id: str | None,
    ) -> None:
        msg = self.messages[message_id]
        msg["status"] = "sent"
        msg["command"] = {
            "state": state,
            "result": result,
            "error": error,
            "turn_id": turn_id,
            "at": _now(),
        }

    def fail_next(self, route: str, status: int) -> None:
        """Answer the next call of `route` with `status` (route is a method name of the
        client, plus `list_sessions`/`create_session`/`list_messages`/`post_message`)."""
        self._fail.setdefault(route, []).append(status)

    def refuse_usage(
        self,
        resets_at: datetime,
        *,
        metric: str = "seven_day",
        percent: float = 90.0,
        limit: int = 80,
        times: int = 1,
        code: str = "usage_quota",
    ) -> None:
        """Answer the next `times` create_session calls with the orchestrator's 409
        `code` refusal (`usage_quota` or `usage_soft_quota`; body and `Retry-After` header) and
        create nothing."""
        self._usage_refusals.extend([(resets_at, metric, percent, limit, code)] * times)

    def refuse_overrides(
        self, status: int = 422, code: str = "override_field_not_allowed", fields=("wrapper",)
    ) -> None:
        """Answer every overrides check, and every create carrying an entrypoint, with this refusal
        until `accept_overrides`."""
        self._overrides_refusal = (status, code, list(fields))

    def accept_overrides(self) -> None:
        self._overrides_refusal = None

    # plumbing ------------------------------------------------------------

    def _wrap(self, name: str, handler):
        async def endpoint(request: Request):
            self.requests.append(request)
            if request.headers.get("authorization") != f"Bearer {self.token}":
                return _error(401, "unauthorized", "missing or invalid service token")
            route = name
            if name == "sessions":
                route = "create_session" if request.method == "POST" else "list_sessions"
            elif name == "messages":
                route = "post_message" if request.method == "POST" else "list_messages"
            queued = self._fail.get(route)
            if queued:
                status = queued.pop(0)
                codes = {409: "conflict", 404: "not_found"}
                return _error(status, codes.get(status, "internal"), f"injected {status}")
            return await handler(request)

        return endpoint

    async def _list_presets(self, request: Request):
        return JSONResponse(list(self.presets.values()))

    async def _get_preset(self, request: Request):
        preset = self.presets.get(request.path_params["id"])
        if preset is None:
            return _error(404, "not_found", "preset not found")
        return JSONResponse(preset)

    async def _check_overrides(self, request: Request):
        if request.path_params["id"] not in self.presets:
            return _error(404, "not_found", "preset not found")
        self.override_checks.append(await request.json())
        if self._overrides_refusal is not None:
            return self._overrides_refused()
        return Response(status_code=204)

    def _overrides_refused(self):
        status, code, fields = self._overrides_refusal
        body = {"error": {"code": code, "message": f"refused {code}", "fields": fields}}
        return JSONResponse(body, status_code=status)

    async def _sessions(self, request: Request):  # noqa: PLR0911
        if request.method == "GET":
            slug = request.query_params.get("slug")
            return JSONResponse([s for s in self.sessions.values() if slug in (None, s["slug"])])
        if self._usage_refusals:
            return self._usage_refusal(*self._usage_refusals.pop(0))
        body = await request.json()
        preset_id, slug = body.get("preset_id"), body.get("slug")
        if preset_id not in self.presets:
            return _error(404, "not_found", "preset not found")
        project = body.get("project") or self.presets[preset_id]["project"]
        if project not in self.projects:
            return _error(422, "unknown_project", f"project {project!r} does not exist")
        if self.projects[project]["archived"]:
            return _error(422, "project_archived", f"project {project!r} is archived")
        if any(s["slug"] == slug for s in self.sessions.values()):
            return _error(409, "conflict", f"session {slug!r} already exists")
        if self._overrides_refusal is not None and body.get("entrypoint") is not None:
            return self._overrides_refused()
        merged = {
            **((body.get("entrypoint") or {}).get("overrides") or {}),
            **(body.get("overrides") or {}),
        }
        sid = str(uuid.uuid4())
        session = {
            "id": sid,
            "slug": slug,
            "preset_id": preset_id,
            "preset_name": self.presets[preset_id]["name"],
            "project": project,
            "desired": "active",
            "close_requested_at": None,
            "replicas": merged.get("replicas"),
            "start_prompt": merged.get("start_prompt"),
            "entrypoint": body.get("entrypoint"),
            "spec_key": body.get("spec_key"),
            "spec_trigger": body.get("spec_trigger"),
            "summary": {"ready": 0, "start_state": "booting", "ready_with_session": 0},
            "created_at": _now(),
        }
        self.sessions[sid] = session
        return JSONResponse(session, status_code=201)

    @staticmethod
    def _usage_refusal(resets_at: datetime, metric: str, percent: float, limit: int, code: str):
        retry_after = max(1, int((resets_at - datetime.now(UTC)).total_seconds()))
        body = {
            "error": {
                "code": code,
                "message": f"{metric} usage {percent}% is at or over the {limit}% limit",
                "retry_after": retry_after,
                "usage": {
                    "metric": metric,
                    "percent": percent,
                    "limit": limit,
                    "resets_at": resets_at.isoformat(),
                },
            }
        }
        return JSONResponse(body, status_code=409, headers={"Retry-After": str(retry_after)})

    async def _list_projects(self, request: Request):
        archived = request.query_params.get("archived") == "true"
        return JSONResponse([p for p in self.projects.values() if p["archived"] == archived])

    async def _get_project(self, request: Request):
        project = self.projects.get(request.path_params["slug"])
        if project is None:
            return _error(404, "not_found", "project not found")
        return JSONResponse(project)

    async def _attach_spec(self, request: Request):
        session = self.sessions.get(request.path_params["id"])
        if session is None:
            return _error(404, "not_found", "session not found")
        body = await request.json()
        session["spec_key"] = body["spec_key"]
        session["spec_trigger"] = body["trigger"]
        return JSONResponse({"spec_key": body["spec_key"], "message_id": 1}, status_code=202)

    async def _get_session(self, request: Request):
        session = self.sessions.get(request.path_params["id"])
        if session is None:
            return _error(404, "not_found", "session not found")
        return JSONResponse(session)

    def set_agent_token(self, session_id: str, token: str, answer_id: str | None = None) -> None:
        """Make `token` the agent token of `session_id`; the 200 answer echoes `answer_id`
        (default the session id) so a test can model a confused orchestrator."""
        self.agent_tokens[session_id] = (token, answer_id or session_id)

    async def _verify_agent_token(self, request: Request):
        sid = request.path_params["id"]
        body = await request.json()
        known = self.agent_tokens.get(sid)
        if sid not in self.sessions or known is None or body.get("token") != known[0]:
            return _error(404, "not_found", "session not found")
        return JSONResponse({"session_id": known[1]})

    async def _delete_session(self, request: Request):
        sid = request.path_params["id"]
        if sid not in self.sessions:
            return _error(404, "not_found", "session not found")
        self.discarded.append(sid)
        self.discard_session(sid)
        return JSONResponse(self.sessions[sid], status_code=202)

    async def _messages(self, request: Request):
        sid = request.path_params["id"]
        if sid not in self.sessions:
            return _error(404, "not_found", "session not found")
        if request.method == "GET":
            return JSONResponse([m for m in self.messages.values() if m["session_id"] == sid])
        if self.sessions[sid]["desired"] == "deleting":
            return _error(409, "session_deleting", "session is being deleted")
        body = await request.json()
        try:
            atts = [
                Attachment(a["name"], a["mime"], base64.b64decode(a["data_b64"], validate=True))
                for a in body.get("attachments", [])
            ]
        except (binascii.Error, KeyError, TypeError, ValueError):
            return _error(422, "invalid_attachment", "attachment is malformed")
        from_user = body.get("from_user")
        if from_user is not None and not isinstance(from_user, bool):
            return _error(422, "invalid_request", "from_user must be a boolean")
        mid = self._next_message_id
        self._next_message_id += 1
        if atts:
            self.attachments[mid] = atts
        self.messages[mid] = {
            "id": mid,
            "session_id": sid,
            "text": body["text"],
            "from_user": from_user,
            "status": "queued",
            "error": None,
            "created_at": _now(),
            "turn": None,
            "command": None,
            "attachments": [
                {
                    "name": a.name,
                    "mime": a.mime,
                    "size": len(a.data),
                    "path": f".attachments/orch-{mid}/{a.name}",
                }
                for a in atts
            ],
        }
        return JSONResponse({"message_id": mid, "status": "queued"}, status_code=202)

    async def _download_file(self, request: Request):
        sid = request.path_params["id"]
        path = request.query_params.get("path", "")
        agent_id = request.query_params.get("agent_id")
        self.downloads.append((sid, path, agent_id))
        data = self.files.get((sid, path))
        if sid not in self.sessions or data is None:
            return _error(404, "not_found", "file not found")
        return Response(data, media_type="application/octet-stream")

    async def _get_message(self, request: Request):
        try:
            msg = self.messages.get(int(request.path_params["id"]))
        except ValueError:
            msg = None
        if msg is None:
            return _error(404, "not_found", "message not found")
        return JSONResponse(msg)


class _PresetRef:
    """Returned by add_preset: the id (UUID) and name of the new preset."""

    def __init__(self, id: uuid.UUID, name: str):
        self.id = id
        self.name = name
