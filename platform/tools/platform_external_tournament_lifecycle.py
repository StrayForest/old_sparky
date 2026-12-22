"""Fixed-origin external tournament client. All credentials stay inside the worker."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime
import http.client
import json
import re
import threading
import time
from typing import Any, Callable, Iterable

if __package__:
    from . import platform_external_load as load
    from . import platform_tournament_lifecycle_contract as contract
    from .platform_http_transport import HTTP11KeepAliveClient, TransportResponse
else:
    import platform_external_load as load
    import platform_tournament_lifecycle_contract as contract
    from platform_http_transport import HTTP11KeepAliveClient, TransportResponse

require = contract.require
Actor = load.VirtualUser
BRACKET = "/bracket?teams_view=summary"
WORKSPACE = "/workspace?participants_limit=0&participants_offset=0&include_current_user=false&workspace_view="
ASSIGNMENT = "/deadlock/auto-assignment"
READY = "/deadlock/ready-check"
MASS = {
    "registration_join", "ready_vote", "initial_bracket",
    "teammate_profile", "opponent_profile", "completed_workspace",
}
ETAG = re.compile(r'(?:W/)?"[a-f0-9]{64}"')


def _component(value: Any) -> str:
    require(isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value)))
    return value


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    require(parsed.utcoffset() is not None)
    return parsed


def _expect(payload: dict[str, Any], **expected: Any) -> None:
    require(isinstance(payload, dict))
    for key, value in expected.items():
        require(type(payload.get(key)) is type(value) and payload[key] == value)


@dataclass
class Tournament:
    fixture: dict[str, Any]
    players: list[Actor]
    ready_id: int = 0
    ready_deadline: float = 0
    captain_id: int = 0
    run_id: str = ""
    task_id: str = ""
    polls: int = 0
    roster: dict[str, list[str]] = field(default_factory=dict)
    rounds: list[list[dict[str, Any]]] = field(default_factory=list)
    targets: dict[str, tuple[str, str]] = field(default_factory=dict)
    revision: int = 1
    etag: str = ""
    completed: int = 0

    def _read_roster(self, payload: dict[str, Any]) -> None:
        bracket = payload["bracket"]
        _expect(bracket, tournament_id=self.fixture["id"], revision=1)
        require(len(bracket["teams"]) == 64)
        self.roster = {
            team["id"]: [member["user_id"] for member in team["members"]]
            for team in bracket["teams"]
        }
        members = {user for roster in self.roster.values() for user in roster}
        require(len(self.roster) == 64 and all(len(roster) == 7 for roster in self.roster.values()))
        require(len(members) == 448 and members <= {actor.user_id for actor in self.players})

    def _profile_targets(self) -> None:
        # Only the 448 rostered players have teammates and opening opponents.
        # The remaining 52 inspect one member of each of two opposing teams.
        for match in self.rounds[0]:
            home, away = self.roster[match["team_a_id"]], self.roster[match["team_b_id"]]
            for own, opposing in ((home, away), (away, home)):
                for index, member in enumerate(own):
                    self.targets[member] = (own[(index + 1) % 7], opposing[index])
        require(len(self.targets) == 448)
        for index, user in enumerate(self.players):
            if user.user_id not in self.targets:
                match = self.rounds[0][index % 32]
                self.targets[user.user_id] = (
                    self.roster[match["team_a_id"]][index % 7],
                    self.roster[match["team_b_id"]][index % 7],
                )

    def operation(self, name: str, user: Actor, wave: int) -> tuple[str, dict[str, Any] | None]:
        if name == "registration_join":
            return "/join", {"entry_type": "solo", "invite_code": self.fixture["invite_code"]}
        if name in {"registration_close", "tournament_start"}:
            return "/status", {"status": "in_progress" if name == "tournament_start" else "registration_closed"}
        if name in {"ready_start", "ready_close", "ready_vote"}:
            return READY + "/" + name[6:], {"choice": "yes"} if name == "ready_vote" else None
        if name in {"ready_deadline", "roster_detail"}:
            return WORKSPACE + "detail", None
        if name == "captain_start":
            return "/deadlock/captain-round/start", {"teams_count": 64}
        if name == "assignment_queue":
            return ASSIGNMENT + "/run-async", None
        if name == "assignment_poll":
            return ASSIGNMENT, None
        if name in {"assignment_publish", "assignment_lock"}:
            return f"{ASSIGNMENT}/{_component(self.run_id)}/{name[11:]}", None
        if name in {"teammate_profile", "opponent_profile"}:
            target = self.targets[user.user_id][int(name == "opponent_profile")]
            return f"/profiles/{_component(target)}", None
        if name.startswith("score_round_"):
            number = int(name[-1])
            match = self.rounds[number - 1][wave]
            return f"/matches/{_component(match['id'])}/report", {
                "home_score": 3 if number == 6 else 2, "away_score": 0, "expected_revision": self.revision,
            }
        if name == "completed_workspace":
            return WORKSPACE + "bracket_summary", None
        require(name in {"initial_bracket", "initial_conditional"}
                or name.startswith(("graph_round_", "conditional_round_")))
        return BRACKET, None

    def observe(
        self, name: str, actor: Actor, wave: int, data: dict[str, Any], etag: str, sent: float,
    ) -> None:
        tournament_id = self.fixture["id"]
        if name == "registration_join":
            _expect(data, tournament_id=tournament_id, user_id=actor.user_id, entry_type="solo", status="registered")
        elif name in {"registration_close", "tournament_start"}:
            status = "registration_closed" if name == "registration_close" else "in_progress"
            _expect(data, id=tournament_id, slug=self.fixture["slug"], status=status)
        elif name == "ready_start":
            _expect(data, tournament_id=tournament_id, status="active", eligible_participant_count=500,
                    ready_count=0, declined_count=0)
            require(type(data["id"]) is int and data["id"] > 0)
            self.ready_id = data["id"]
            self.ready_deadline = sent + 600
        elif name == "ready_deadline":
            _expect(data["tournament"], id=tournament_id, status="registration_closed")
            _expect(data["ready_check"]["active_round"], id=self.ready_id, tournament_id=tournament_id,
                    status="active", eligible_participant_count=500)
            remaining = _timestamp(data["tournament"]["ready_check_ends_at"]) - _timestamp(data["server_time"])
            self.ready_deadline = min(self.ready_deadline, sent + remaining.total_seconds())
        elif name == "ready_vote":
            _expect(data, tournament_id=tournament_id, round_id=self.ready_id, status="active",
                    eligible_participant_count=500, current_user_choice="yes", changed=True)
        elif name == "ready_close":
            _expect(data, tournament_id=tournament_id, id=self.ready_id, status="closed",
                    eligible_participant_count=500, ready_count=500, declined_count=0)
        elif name == "captain_start":
            _expect(data, tournament_id=tournament_id, source_ready_round_id=self.ready_id, status="finalized",
                    assigned_count=64, teams_count=64)
            require(type(data["id"]) is int and data["id"] > 0)
            self.captain_id = data["id"]
        elif name == "assignment_queue":
            _expect(data, status="queued")
            self.task_id = _component(data["task_id"])
        elif name in {"assignment_poll", "assignment_publish", "assignment_lock"}:
            if name == "assignment_poll":
                self.polls += 1
                require(data["published_run"] is None)
                if data["latest_run"] is None:
                    return
                data = data["latest_run"]
                self.run_id = _component(data["id"])
            status = {"assignment_poll": "generated", "assignment_publish": "published",
                      "assignment_lock": "locked"}[name]
            _expect(data, tournament_id=tournament_id, id=self.run_id, status=status,
                    source_ready_round_id=self.ready_id, source_captain_round_id=self.captain_id)
            require(isinstance(data["teams"], list) and len(data["teams"]) == 64)
        elif name == "roster_detail":
            _expect(data["tournament"], id=tournament_id, status="registration_closed")
            self._read_roster(data)
        elif name == "initial_bracket" or name.startswith("graph_round_"):
            number = 0 if name == "initial_bracket" else int(name[-1])
            require(bool(ETAG.fullmatch(etag)) and data["revision"] == self.revision)
            rounds = contract.verify_bracket(
                data, tournament_id=tournament_id, team_count=64, completed_rounds=number,
                locked_rounds=self.rounds or None,
            )
            if actor is self.players[0]:
                if not number:
                    self.rounds = rounds
                    self._profile_targets()
                self.etag = etag
            else:
                require(etag == self.etag)
        elif name == "initial_conditional" or name.startswith("conditional_round_"):
            require(etag == self.etag and bool(etag))
        elif name in {"teammate_profile", "opponent_profile"}:
            target = self.targets[actor.user_id][int(name == "opponent_profile")]
            _expect(data["profile"], user_id=target)
        elif name.startswith("score_round_"):
            number = int(name[-1])
            match = self.rounds[number - 1][wave]
            # Every prior match was a home victory. Follow the first-round source
            # all the way up the tree, including newly propagated team IDs.
            winner = self.rounds[0][wave << (number - 1)]["team_a_id"]
            _expect(data, tournament_id=tournament_id, id=match["id"], round_number=number,
                    sequence_number=wave + 1, status="completed", home_score=3 if number == 6 else 2,
                    away_score=0, winner_side="home", winner_team_id=winner)
            self.revision += 1
        else:
            require(name == "completed_workspace")
            _expect(data["tournament"], id=tournament_id, status="completed")
            _expect(data["bracket"], tournament_id=tournament_id, tournament_status="completed",
                    revision=64, status="ready", teams=[], matches=[])
            self.completed += 1


@dataclass
class Measurements:
    raw: load._ResultAccumulator = field(default_factory=load._ResultAccumulator)
    logical: load._LogicalAccumulator = field(default_factory=load._LogicalAccumulator)

    def add(self, action: load.LogicalRequestResult) -> None:
        self.raw.add(action.final)
        self.logical.add(action)

    def summary(self) -> dict[str, Any]:
        return {"raw_http": self.raw.summary(), "logical": self.logical.summary()}


def _rejection_reason(name: str, expected: int, response: TransportResponse | None) -> str:
    if response is None:
        return "transport"
    if response.status == expected:
        return "deadline"
    if name == "ready_vote" and response.status == 503:
        try:
            body = contract.closed_json(response.body)
        except (ValueError, RecursionError):
            return "http_status"
        if (
            set(body) == {"code", "retryable", "retry_after_ms"}
            and body["code"] == "READY_VOTE_OVERLOADED" and body["retryable"] is True
            and type(body["retry_after_ms"]) is int and body["retry_after_ms"] in (250, 350)
        ):
            return "ready_admission"
    return "http_status"


class LifecycleFailure(load.ExternalLoadError):
    """Only scheduler counts and a closed classification cross the worker boundary."""

    def __init__(self, scenario: Lifecycle):
        super().__init__("tournament lifecycle contract failed")
        self.index = len(scenario.phases)
        self.prior = sum(phase["completed_actions"] for phase in scenario.phases.values())
        self.validated = scenario.total.raw.requests
        self.submitted = scenario.dispatched
        self.status, self.reason = scenario.failure

    def inventory(self, phases: list[dict[str, Any]]) -> dict[str, Any] | None:
        if (
            not all(type(n) is int for n in (self.index, self.prior, self.validated, self.submitted))
            or not 0 <= self.index < len(phases)
            or not 0 <= self.prior <= self.validated <= self.submitted <= 65_000
            or self.submitted - self.prior > phases[self.index]["logical_actions"]
            or type(self.reason) is not str
            or self.reason not in {"phase_contract", "response_contract", "transport", "deadline",
                                   "ready_admission", "http_status"}
            or (self.status is not None and (
                type(self.status) is not int or not (self.status == 0 or 100 <= self.status <= 599)
                or self.validated >= self.submitted
            ))
        ):
            return None
        return {
            "phase": phases[self.index]["name"], "reason": self.reason, "status": self.status,
            "submitted": self.submitted, "validated": self.validated,
            "phase_submitted": self.submitted - self.prior, "phase_validated": self.validated - self.prior,
            "unobserved": self.submitted - self.validated - int(self.status is not None),
        }


class Lifecycle:
    def __init__(
        self, manifest: dict[str, Any], users: list[Actor], *, runtime_budget: load.LoadRuntimeBudget,
        concurrency: int, timeout: float, max_http_attempts: int,
        progress_callback: Callable[[str, Any], None] | None,
    ):
        self.manifest = manifest
        self.tournaments = [
            Tournament(fixture, users[i * 500:(i + 1) * 500])
            for i, fixture in enumerate(manifest["tournaments"])
        ]
        self.budget = runtime_budget
        self.concurrency = concurrency
        self.timeout = timeout
        self.limit = max_http_attempts
        self.progress = progress_callback
        self.total = Measurements()
        self.dispatched = 0
        self.failure: tuple[int | None, str] = (None, "phase_contract")
        self.local = threading.local()
        self.clients: list[HTTP11KeepAliveClient] = []
        self.phases: dict[str, Any] = {}
        self.windows: list[dict[str, str]] = []
        self.deadline = self.budget.scenario_deadline_monotonic
        self.next_time = 0.0

    def _send(
        self, phase: dict[str, Any], actor: Actor, path: str, payload: dict[str, Any] | None,
        etag: str, scheduled: float, enqueued: float,
    ) -> tuple[load.LogicalRequestResult, TransportResponse | None]:
        method = phase["method"]
        name = phase["name"]
        headers = {
            "Accept": "application/json", "Accept-Encoding": "identity",
            "Origin": load.EXPECTED_ORIGIN, "User-Agent": "old-sparky-external-load/2",
            "X-Platform-QA-Phase": name, "X-CSRF-Token": actor.csrf_token,
            "Cookie": (
                f"{self.manifest['session_cookie_name']}={actor.session_token}; "
                f"{self.manifest['csrf_cookie_name']}={actor.csrf_token}"
            ),
        }
        if etag:
            require(bool(ETAG.fullmatch(etag)))
            headers["If-None-Match"] = etag
        body = None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("ascii")
            headers["Content-Type"] = "application/json"
        # Separate sockets for reads and one-shot writes. The write client
        # reuses its verified TLS context but never reuses a connection.
        slot = "reader" if method == "GET" else "writer"
        client = getattr(self.local, slot, None)
        if client is None:
            client = HTTP11KeepAliveClient(
                load.EXPECTED_ORIGIN, timeout=self.timeout, max_response_bytes=2 * 1024 * 1024,
                reuse_connection=method == "GET",
            )
            setattr(self.local, slot, client)
            self.clients.append(client)
        if method == "GET" and time.monotonic() - getattr(self.local, "last_read", 0) >= 1:
            client.close()
        started = time.monotonic()
        timeout = self.budget.bound_timeout(self.timeout, "http")
        deadline = min(self.deadline, started + timeout)
        require(started < deadline)
        response = None
        try:
            response = client.request(
                method, path, headers=headers, body=body, timeout=timeout, deadline=deadline,
            )
        except (OSError, http.client.HTTPException, ValueError):
            client.close()
        finished = time.monotonic()
        if method == "GET":
            self.local.last_read = finished
        status = response.status if response else 0
        elapsed = (finished - started) * 1000
        result = load.RequestResult(
            name, method, "", status, elapsed, status == phase["status"] and finished <= deadline,
            len(response.body) if response else 0, transport_timing=client.last_timing,
            time_to_first_byte_ms=client.last_timing.get("ttfb_ms"),
            started_at_monotonic=started, finished_at_monotonic=finished,
        )
        action = load.LogicalRequestResult([result], elapsed)
        load._annotate_timing(action, scheduled_at=scheduled, enqueued_at=enqueued)
        return action, response

    def _batches(self, name: str) -> Iterable[tuple[int, Iterable[tuple[Tournament, Actor]]]]:
        if name in MASS:
            first = 0
            if name == "initial_bracket":
                # Bind all 20 opening graphs before comparing other actors.
                yield 0, ((t, t.players[0]) for t in self.tournaments)
                first = 1
            yield 0, ((t, t.players[index]) for index in range(first, 500) for t in self.tournaments)
        elif name == "assignment_poll":
            for wave in range(contract.MAX_POLLS):
                waiting = [t for t in self.tournaments if not t.run_id]
                if not waiting:
                    return
                if wave:
                    self._wait_until(self.budget.now() + 5)
                yield wave, ((t, t.players[0]) for t in waiting)
        else:
            waves = 64 >> int(name[-1]) if name.startswith("score_round_") else 1
            # One in-flight score per tournament. The next wave consumes the
            # revision advanced only by an accepted result in this wave.
            for wave in range(waves):
                yield wave, ((t, t.players[0]) for t in self.tournaments)

    def _wait_until(self, when: float) -> None:
        require(when < self.deadline)
        self.budget.sleep(max(0, when - self.budget.now()), "http")
        require(self.budget.now() < self.deadline)

    def _phase(self, executor: ThreadPoolExecutor, phase: dict[str, Any]) -> None:
        name = phase["name"]
        maximum = phase["logical_actions"]
        rate = phase["target_logical_actions_per_second"]
        self.deadline = self.budget.scenario_deadline_monotonic
        if name in {"ready_vote", "ready_close"}:
            self.deadline = min(self.deadline, *(t.ready_deadline for t in self.tournaments))
            if name == "ready_vote":
                self.deadline -= 120
                require(self.budget.now() + maximum / rate < self.deadline)
        if name == "assignment_poll":
            self.deadline = min(self.deadline, self.budget.now() + 600)
        started_at = datetime.now(UTC).isoformat()
        start = self.budget.now()
        measured = Measurements()
        pending: dict[Future, tuple[Tournament, Actor, int]] = {}
        offered = 0

        def collect(*, block: bool) -> None:
            if not pending:
                return
            remaining = self.deadline - self.budget.now()
            require(remaining > 0)
            done, _ = wait(pending, timeout=remaining if block else 0, return_when=FIRST_COMPLETED)
            require(bool(done) or not block)
            for future in done:
                tournament, actor, wave = pending.pop(future)
                action, response = future.result()
                if self.progress:
                    self.progress("http", action)
                if not action.final.ok or response is None:
                    self.failure = action.final.status, _rejection_reason(name, phase["status"], response)
                    raise ValueError("unexpected lifecycle response")
                self.failure = action.final.status, "response_contract"
                if phase["status"] == 304:
                    require(not response.body)
                    data = {}
                else:
                    data = contract.closed_json(response.body)
                tournament.observe(name, actor, wave, data, response.headers.get("etag", ""),
                                   action.started_at_monotonic)
                measured.add(action)
                self.total.add(action)
                self.failure = None, "phase_contract"

        for wave, batch in self._batches(name):
            for tournament, actor in batch:
                scheduled = max(start, self.next_time)
                self._wait_until(scheduled)
                collect(block=len(pending) >= self.concurrency)
                require(self.dispatched < self.limit and offered < maximum)
                suffix, body = tournament.operation(name, actor, wave)
                path = f"/api/v1/tournaments/{actor.tournament_slug}{suffix}"
                etag = tournament.etag if phase["status"] == 304 else ""
                require(phase["status"] != 304 or bool(etag))
                enqueued = self.budget.now()
                require(enqueued < self.deadline)
                # No catch-up bursts after a slow operation or a full executor.
                self.next_time = enqueued + 1 / rate
                future = executor.submit(self._send, phase, actor, path, body, etag, scheduled, enqueued)
                offered += 1
                self.dispatched += 1
                pending[future] = tournament, actor, wave
            while pending:
                collect(block=True)
        if name == "assignment_poll":
            require(all(t.run_id for t in self.tournaments))
            require(len({t.run_id for t in self.tournaments}) == 20)
        else:
            require(offered == maximum)
        if name == "assignment_queue":
            require(len({t.task_id for t in self.tournaments}) == 20)
        require(self.budget.now() < self.deadline and measured.raw.requests == offered)
        finished_at = datetime.now(UTC).isoformat()
        window = {"started_at": started_at, "finished_at": finished_at}
        self.windows.append({"phase": name, **window})
        self.phases[name] = {
            **window, "duration_seconds": self.budget.now() - start,
            "target_logical_actions_per_second": rate, "method": phase["method"],
            "completed_actions": offered, **measured.summary(),
        }

    def run(self, phases: list[dict[str, Any]]) -> dict[str, Any]:
        if self.progress:
            self.progress("http", None)
        started = datetime.now(UTC).isoformat()
        pool = ThreadPoolExecutor(max_workers=self.concurrency)
        try:
            for phase in phases:
                self._phase(pool, phase)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            for client in self.clients:
                client.close()
        self.budget.check("http")
        require(all(t.revision == 64 and t.completed == 500 for t in self.tournaments))
        polls = [t.polls for t in self.tournaments]
        require(self.total.raw.requests == self.dispatched == contract.FIXED_REQUESTS + sum(polls))
        members = sum(len(team) for t in self.tournaments for team in t.roster.values())
        scores = sum(t.revision - 1 for t in self.tournaments)
        actors = sum(t.completed for t in self.tournaments)
        # Sessions and commitment release require the independent database
        # receipt. HTTP proves the actor, roster and match populations.
        measured = self.total.summary()
        return {
            "mode": contract.MODE, "scope": "full_population",
            "users": actors, "fixture_marker": self.manifest["marker"],
            "origin_class": "production_origin", "client_transport": "http1-keepalive",
            "started_at": started, "finished_at": datetime.now(UTC).isoformat(),
            "phases": self.phases, "phase_windows": self.windows,
            "assignment_polls": polls, "profile_reads": {
                "teammate": members, "opponent": members, "other_roster": 2 * (actors - members),
            },
            "terminal_counts": {
                "users": actors, "tournaments": len(self.tournaments),
                "min_revision": min(t.revision for t in self.tournaments),
                "max_revision": max(t.revision for t in self.tournaments),
                "completed": sum(t.completed == 500 for t in self.tournaments),
                "joins": self.phases["registration_join"]["completed_actions"],
                "votes": self.phases["ready_vote"]["completed_actions"],
                "yes_votes": self.phases["ready_vote"]["completed_actions"],
                "teams": sum(len(t.roster) for t in self.tournaments), "members": members,
                "matches": sum(len(r) for t in self.tournaments for r in t.rounds), "decided": scores,
            },
            "overall": measured["raw_http"], **measured,
        }


def run_lifecycle(
    *, manifest: dict[str, Any], users: list[Actor], phase_plan: list[dict[str, Any]],
    runtime_budget: load.LoadRuntimeBudget, concurrency: int, timeout: float,
    max_http_attempts: int, progress_callback: Callable[[str, Any], None] | None,
    **_: Any,
) -> dict[str, Any]:
    scenario = None
    try:
        require(runtime_budget is not None and manifest["purpose"] == contract.PURPOSE)
        scenario = Lifecycle(
            manifest, users, runtime_budget=runtime_budget, concurrency=concurrency,
            timeout=timeout, max_http_attempts=max_http_attempts, progress_callback=progress_callback,
        )
        return scenario.run(phase_plan)
    except (ValueError, KeyError, TypeError, IndexError, OSError, RecursionError, OverflowError) as exc:
        if scenario is not None:
            raise LifecycleFailure(scenario) from exc
        raise load.ExternalLoadError("tournament lifecycle contract failed") from exc
