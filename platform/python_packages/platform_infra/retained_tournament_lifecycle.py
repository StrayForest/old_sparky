"""Exact ownership and persisted graph checks for the retained 20×500 fixture.

Shared by the origin preparer and the separately installed cleanup payload.
There is deliberately no command line, destination, credentials or deletion
authority here. Callers hold the durable run row until transaction end.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
import re
import secrets
from typing import Any
from uuid import UUID

from sqlalchemy import String, any_, bindparam, or_, select
from sqlalchemy.dialects.postgresql import ARRAY

from . import models as m


KIND = "tournament_lifecycle_10k_v1"
PURPOSE = "external_tournament_lifecycle"
ORIGIN = "https://old-sparky.com"
ROOT = Path("/opt/oldsparky/platform/shared/production-retained-matrix")
EXPECTED = {
    "users": 10_000, "sessions": 10_000, "tournaments": 20,
    "min_revision": 64, "max_revision": 64, "completed": 20,
    "joins": 10_000, "votes": 10_000, "yes_votes": 10_000,
    "teams": 1280, "members": 8960, "commitments": 8960,
    "active_commitments": 0, "matches": 1260, "decided": 1260,
}


def require(condition: bool) -> None:
    if not condition:
        # Never include an identity, query, credential or API response.
        raise RuntimeError("retained tournament lifecycle scope or state mismatch")


def validate_identity(identity: dict[str, Any], report_path: str) -> None:
    require(isinstance(identity, dict) and set(identity) == {
        "fixture_kind", "external_run_id", "external_run_attempt", "source_git_sha",
        "app_target_sha", "source_binding_sha256", "input_handoff_sha256",
    })
    require(identity["fixture_kind"] == KIND)
    for field, pattern in (
        ("external_run_id", r"[1-9][0-9]{0,31}"),
        ("external_run_attempt", r"[1-9][0-9]{0,8}"),
        ("source_git_sha", r"[0-9a-f]{40}"),
        ("app_target_sha", r"[0-9a-f]{40}"),
        ("input_handoff_sha256", r"[0-9a-f]{64}"),
    ):
        require(isinstance(identity[field], str) and re.fullmatch(pattern, identity[field]) is not None)
    digest = identity["source_binding_sha256"]
    if identity["source_git_sha"] == identity["app_target_sha"]:
        require(digest is None)
    else:
        require(isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None)
    run_root = ROOT / f"gha-{identity['external_run_id']}"
    require(report_path == str(run_root / "external-vote" / "external-vote.json"))


def cohort_name(marker: str, index: int) -> str:
    return f"LC{index + 1:02d}-{marker[-16:]}"


def description(marker: str, index: int) -> str:
    return f"Write burst profile {marker} lifecycle_{index + 1:02d}."


def inventory(report: dict[str, Any]) -> dict[str, int]:
    validate_identity(report["lifecycle"], report["report_path"])
    require(re.fullmatch(r"preprod[0-9]{12}[0-9a-f]{4}", report["marker"]) is not None)
    require(report["mode"] == "write-burst" and report["origin_class"] == "production_origin")
    require(report["tournament_visibility"] == "invite_only")
    users, tournaments = report["user_ids"], report["tournament_ids"]
    for values in (users, tournaments):
        require(isinstance(values, list) and len(values) == len(set(values)))
        require(all(isinstance(value, str) and str(UUID(value)) == value for value in values))
    require(0 < len(users) <= 10_000 and len(users) % 500 == 0)
    require(len(tournaments) in (0, 20) and (not tournaments or len(users) == 10_000))
    return {user_id: index // 500 for index, user_id in enumerate(users)}


def owned_tournaments(report: dict[str, Any], tournaments: list[Any]) -> dict[str, int]:
    by_id = inventory(report)
    marker = report["marker"]
    owned: dict[str, int] = {}
    for tournament in tournaments:
        index = by_id.get(tournament.organizer_user_id)
        require(index is not None and index not in owned.values())
        require(
            len(by_id) == 10_000
            and report["user_ids"][index * 500] == tournament.organizer_user_id
            and tournament.name == cohort_name(marker, index)
            and tournament.slug == tournament.name.lower()
            and tournament.description == description(marker, index)
            and tournament.visibility == "invite_only"
            and tournament.format_slug == "solo"
            and tournament.max_participants == 500 and tournament.teams_count == 64
            and tournament.match_format == "bo3" and tournament.final_format == "bo5"
            and not tournament.admin_test_fixture
        )
        owned[tournament.id] = index
    require(len(owned) == len(tournaments))
    if report["tournament_ids"]:
        require(sorted(owned, key=owned.get) == report["tournament_ids"])
    return owned


def validate_bracket(matches: list[Any], team_keys: set[str]) -> None:
    require(len(matches) == 63 and len(team_keys) == 64)
    previous: dict[str, str] = {}
    for number in range(1, 7):
        current = [match for match in matches if match.round_number == number]
        require(len(current) == 64 >> number)
        sources = []
        played = []
        for match in current:
            require(match.status == "completed" and match.winner_side in ("home", "away"))
            require(match.winner_team_id == getattr(match, f"{match.winner_side}_team_id"))
            for side in ("home", "away"):
                key = getattr(match, f"{side}_team_id")
                source = getattr(match, f"{side}_source_match_id")
                require(key in team_keys)
                require(source is None if number == 1 else previous.get(source) == key)
                sources.append(source)
                played.append(key)
        require(len(set(played)) == len(played))
        require(set(played) == team_keys if number == 1 else set(sources) == set(previous))
        previous = {match.id: match.winner_team_id for match in current}


def validate_terminal(graph: dict[str, list[Any]], users: set[str]) -> None:
    require(len(graph["ready"]) == len(graph["captains"]) == len(graph["runs"]) == 1)
    ready, captain, run = graph["ready"][0], graph["captains"][0], graph["runs"][0]
    require(ready.status == "closed" and set(ready.eligible_user_ids) == users)
    require(captain.status == "finalized" and captain.teams_count == 64)
    require(captain.source_ready_round_id == ready.id and run.source_ready_round_id == ready.id)
    require(run.source_captain_round_id == captain.id and run.status == "locked")
    require(run.published_at is not None and run.locked_at is not None)
    for key in ("joins", "votes"):
        require(len(graph[key]) == 500 and {row.user_id for row in graph[key]} == users)
    require(all(vote.choice == "yes" for vote in graph["votes"]))
    teams = {team.id: team for team in graph["teams"]}
    require(len(teams) == 64 and all(t.source_assignment_run_id == run.id for t in teams.values()))
    members = graph["members"]
    require(Counter(row.team_id for row in members) == {key: 7 for key in teams})
    require({row.team_id: row.user_id for row in members if row.roster_role == "captain"}
            == {team.id: team.captain_user_id for team in teams.values()})
    roster = {row.user_id: teams[row.team_id].team_key for row in members}
    require(len(roster) == len(graph["commitments"]) == 448)
    require({row.user_id: row.team_id for row in graph["commitments"]} == roster)
    require(all(row.released_at is not None and row.assignment_run_id == run.id
                for row in graph["commitments"]))
    validate_bracket(graph["matches"], {team.team_key for team in teams.values()})


async def inspect_scope(
    db: Any,
    report: dict[str, Any],
    *,
    stage: str,
    session_digests: dict[str, str] | None = None,
    codes: dict[str, str] | None = None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Lock parents before users; read every cohort in bulk in both directions."""
    require(stage in {"handoff", "terminal", "cleanup"})
    marker = report["marker"]
    by_id = inventory(report)
    # One array parameter even on references with several possible user fields.
    scoped = any_(bindparam(None, list(by_id), type_=ARRAY(String)))
    tournaments = list((await db.scalars(
        select(m.Tournament).where(or_(
            m.Tournament.id.in_(report["tournament_ids"]),
            m.Tournament.organizer_user_id == scoped,
            m.Tournament.description.like(f"Write burst profile {marker} %"),
        )).order_by(m.Tournament.id).with_for_update()
    )).all())
    owned = owned_tournaments(report, tournaments)
    users = list((await db.scalars(
        select(m.User).where(or_(m.User.id == scoped, m.User.email.like(f"{marker}-%@example.com")))
        .order_by(m.User.id).with_for_update()
    )).all())
    emails = {uid: f"{marker}-p{i:05d}@example.com" for i, uid in enumerate(by_id)}
    require({row.id: row.email for row in users} == emails)
    require(all(row.status == "active" and not row.private_tournament_credits
                and not row.public_tournament_credits for row in users))
    # These synthetic identities have no sign-in method beyond the seeded
    # session. Reject unrelated ownership rather than cascading through it.
    for model in (
        m.PasswordCredential, m.ExternalIdentity, m.SteamEmailLinkIntent,
        m.PasswordResetToken, m.EmailVerificationToken, m.DeadlockDreamSlot,
    ):
        require(await db.scalar(select(model.user_id).where(model.user_id == scoped).limit(1)) is None)
    for query in (
        select(m.User.id).where(m.User.tournament_banned_by_user_id == scoped),
        select(m.AdminTournamentTestPlayer.user_id).where(m.AdminTournamentTestPlayer.user_id == scoped),
        select(m.AdminTournamentTestFixture.id).where(or_(
            m.AdminTournamentTestFixture.tournament_id.in_(owned),
            m.AdminTournamentTestFixture.creator_user_id == scoped,
        )),
        select(m.MediaAsset.id).where(or_(
            m.MediaAsset.owner_user_id == scoped, m.MediaAsset.tournament_id.in_(owned),
        )),
    ):
        require(await db.scalar(query.limit(1)) is None)
    roles: dict[str, set[str]] = defaultdict(set)
    for uid, role in await db.execute(select(m.UserRole.user_id, m.Role.slug)
                                      .join(m.Role, m.UserRole.role_id == m.Role.id)
                                      .where(m.UserRole.user_id == scoped)):
        roles[uid].add(role)
    require(set(roles) == set(by_id) and all(v == {"authenticated_user", "player"} for v in roles.values()))
    session_query = select(m.UserSession).where(m.UserSession.user_id == scoped)
    if stage == "cleanup":
        session_query = session_query.order_by(m.UserSession.id).with_for_update()
    sessions = list((await db.scalars(session_query)).all())
    require(all(row.user_agent == KIND for row in sessions))
    # An auth flow has two independent CASCADE edges. A link to a synthetic
    # session can carry another user_id. Lock the parents before either check.
    session_ids = select(m.UserSession.id).where(m.UserSession.user_id == scoped)
    for flow in (m.SteamAuthFlow, m.GoogleAuthFlow):
        require(await db.scalar(select(flow.id).where(or_(
            flow.user_id == scoped, flow.session_id.in_(session_ids),
        )).limit(1)) is None)
    if stage != "cleanup":
        require(len(owned) == 20 and len(sessions) == len(users) == 10_000)
        require(session_digests is not None and set(session_digests) == set(by_id))
        require({row.user_id: row.token_digest for row in sessions} == session_digests)
        require(all(row.invalidated_at is None and row.expires_at > datetime.now(UTC) for row in sessions))
        require(codes is not None and set(codes) == set(owned))

    graph: dict[str, dict[str, list[Any]]] = {key: defaultdict(list) for key in owned}
    for key, model, fields in (
        ("joins", m.TournamentParticipant, ("user_id", "moderated_by_user_id")),
        ("invites", m.TournamentInvite, ("created_by_user_id", "last_claimed_by_user_id")),
        ("matches", m.TournamentMatch, ("reported_by_user_id",)),
        ("teams", m.TournamentTeam, ("captain_user_id",)),
        ("members", m.TournamentTeamMember, ("user_id",)),
        ("commitments", m.PlayerTournamentCommitment, ("user_id",)),
        ("ready", m.TournamentDeadlockReadyRound, ("initiated_by_user_id",)),
        ("captains", m.TournamentDeadlockCaptainRound, ("initiated_by_user_id",)),
        ("runs", m.TournamentDeadlockAssignmentRun,
         ("created_by_user_id", "published_by_user_id", "locked_by_user_id")),
    ):
        statement = select(model).where(or_(
            model.tournament_id.in_(owned), *(getattr(model, name) == scoped for name in fields),
        ))
        if stage == "cleanup" and key in {"joins", "ready", "captains", "runs", "matches"}:
            statement = statement.order_by(model.id).with_for_update()
        rows = await db.scalars(statement)
        for row in rows:
            require(row.tournament_id in owned)
            for name in fields:
                uid = getattr(row, name)
                require(uid is None or by_id.get(uid) == owned[row.tournament_id])
            graph[row.tournament_id][key].append(row)
    # Both FKs are independent. In particular a team with a null captain
    # outside this run can be deleted through its source assignment alone.
    for child, parent, reference in (
        (m.TournamentTeam, m.TournamentDeadlockAssignmentRun, m.TournamentTeam.source_assignment_run_id),
        (m.TournamentParticipantSlot, m.TournamentParticipant, m.TournamentParticipantSlot.participant_id),
    ):
        cross = (select(child.id).join(parent, parent.id == reference)
                 .where(or_(child.tournament_id.in_(owned), parent.tournament_id.in_(owned)),
                        child.tournament_id != parent.tournament_id))
        require(await db.scalar(cross.limit(1)) is None)
    for key, model, parent in (
        ("votes", m.TournamentDeadlockReadyVote, m.TournamentDeadlockReadyRound),
        ("entries", m.TournamentDeadlockCaptainEntry, m.TournamentDeadlockCaptainRound),
    ):
        rows = await db.execute(select(parent.tournament_id, model).join(parent, parent.id == model.round_id)
                                .where(or_(parent.tournament_id.in_(owned), model.user_id == scoped)))
        for tournament_id, row in rows:
            require(tournament_id in owned and by_id.get(row.user_id) == owned[tournament_id])
            graph[tournament_id][key].append(row)
    for tournament in tournaments:
        bucket = graph[tournament.id]
        start = owned[tournament.id] * 500
        cohort = set(report["user_ids"][start:start + 500])
        require(len(bucket["invites"]) == 1)
        invite = bucket["invites"][0]
        require(invite.created_by_user_id == tournament.organizer_user_id and invite.max_uses == 500)
        if codes is not None:
            require(invite.code == codes[tournament.id] and invite.revoked_at is None and invite.expires_at is None)
        for ready in bucket["ready"]:
            require(set(ready.eligible_user_ids) <= cohort)
        match_ids = {row.id for row in bucket["matches"]}
        for match in bucket["matches"]:
            require(all(source is None or source in match_ids
                        for source in (match.home_source_match_id, match.away_source_match_id)))
        ready_ids = {row.id for row in bucket["ready"]}
        captain_ids = {row.id for row in bucket["captains"]}
        assignment_ids = {row.id for row in bucket["runs"]}
        require(all(row.source_ready_round_id in ready_ids for row in bucket["captains"]))
        require(all(row.source_assignment_run_id in assignment_ids for row in bucket["teams"]))
        require(all(row.assignment_run_id in assignment_ids for row in bucket["commitments"]))
        for assignment in bucket["runs"]:
            require(assignment.source_ready_round_id in ready_ids and assignment.source_captain_round_id in captain_ids)
            require(set(assignment.candidate_pool_user_ids) | set(assignment.leftover_user_ids) <= cohort)
        if stage == "handoff":
            require(tournament.status == "registration_open" and invite.use_count == 0)
            require(not any(rows for name, rows in bucket.items() if name != "invites"))
        elif stage == "terminal":
            require(tournament.status == "completed" and tournament.bracket_revision == 64)
            validate_terminal(bucket, cohort)
    if stage != "terminal":
        return owned, {}
    counts = {
        "users": len(users), "sessions": len(sessions), "tournaments": len(tournaments),
        "min_revision": min(t.bracket_revision for t in tournaments),
        "max_revision": max(t.bracket_revision for t in tournaments),
        "completed": sum(t.status == "completed" for t in tournaments),
        **{key: sum(len(bucket[key]) for bucket in graph.values())
           for key in ("joins", "votes", "teams", "members", "commitments", "matches")},
        "yes_votes": sum(v.choice == "yes" for bucket in graph.values() for v in bucket["votes"]),
        "active_commitments": sum(c.released_at is None for bucket in graph.values() for c in bucket["commitments"]),
        "decided": sum(match.status == "completed" and match.winner_side is not None
                       for bucket in graph.values() for match in bucket["matches"]),
    }
    require(counts == EXPECTED)
    return owned, counts


@asynccontextmanager
async def worker_fence(client: Any, tournament_ids: set[str]):
    """Interlock with the actual worker while locked parents are being deleted.

    A queue entry need not have started yet. It cannot enter while fenced, and
    the worker re-reads the parent after acquiring the key (absent after commit).
    """
    token = secrets.token_hex(32)
    held = []
    try:
        for tournament_id in sorted(tournament_ids):
            key = f"platform:deadlock-auto-assignment:run-lock:{tournament_id}"
            require(bool(await client.set(key, token, nx=True, ex=900)))
            held.append(key)
        yield
    finally:
        if held:
            released = await client.eval(
                "local n=0 for _,k in ipairs(KEYS) do if redis.call('get',k)==ARGV[1] then "
                "n=n+redis.call('del',k) end end return n", len(held), *held, token,
            )
            require(released == len(held))
