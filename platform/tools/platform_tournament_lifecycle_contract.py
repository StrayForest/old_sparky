"""Pure lifecycle graph and closed, credential-free production receipts."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

PROFILE = "tournament-lifecycle-10k-v1"
MODE = "external-tournament-lifecycle"
PURPOSE = "external_tournament_lifecycle"
KIND = "tournament_lifecycle_10k_v1"
ATTEMPT = re.compile(r"[1-9][0-9]{0,8}")
DIGEST = re.compile(r"[0-9a-f]{64}")
FIXED_REQUESTS = 61_720
MAX_POLLS = 120
TERMINAL_COUNTS = {
    "users": 10000, "sessions": 10000, "tournaments": 20,
    "min_revision": 64, "max_revision": 64, "completed": 20,
    "joins": 10000, "votes": 10000, "yes_votes": 10000,
    "teams": 1280, "members": 8960, "commitments": 8960,
    "active_commitments": 0, "matches": 1260, "decided": 1260,
}
PROFILE_READS = {
    "teammate": 8960, "opponent": 8960, "other_roster": 2080,
}


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid tournament lifecycle evidence")


def closed_json(raw: bytes) -> dict[str, Any]:
    def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(items)
        require(len(result) == len(items))
        return result

    value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    require(isinstance(value, dict))
    return value


def exact_counts(value: Any, expected: dict[str, int]) -> bool:
    return (
        isinstance(value, dict) and value == expected
        and all(type(count) is int for count in value.values())
    )


def poll_count(report: dict[str, Any]) -> int:
    polls = report.get("assignment_polls")
    require(isinstance(polls, list) and len(polls) == 20)
    require(all(type(n) is int and 1 <= n <= MAX_POLLS for n in polls))
    return sum(polls)


def _receipt(path: Path) -> dict[str, Any]:
    try:
        require(not path.is_symlink() and path.is_file())
        with path.open("rb") as stream:
            raw = stream.read(16385)
        require(0 < len(raw) <= 16384)
        return closed_json(raw)
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError("invalid lifecycle receipt") from exc


def validate_lifecycle_receipts(
    matrix_path: Path, cleanup_path: Path, *,
    external_run_id: str, external_run_attempt: str,
    source_git_sha: str, app_target_sha: str, source_binding_sha256: str | None,
    fixture_manifest_sha256: str,
) -> dict[str, int]:
    """Bind the pre-cleanup DB result and exact, single-marker cleanup to this job."""
    require(isinstance(external_run_id, str) and bool(re.fullmatch(r"[1-9][0-9]{0,31}", external_run_id)))
    require(isinstance(external_run_attempt, str) and bool(ATTEMPT.fullmatch(external_run_attempt)))
    require(all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha)
                for sha in (source_git_sha, app_target_sha)))
    require(isinstance(fixture_manifest_sha256, str) and bool(DIGEST.fullmatch(fixture_manifest_sha256)))
    if source_git_sha == app_target_sha:
        require(source_binding_sha256 is None)
    else:
        require(isinstance(source_binding_sha256, str) and bool(DIGEST.fullmatch(source_binding_sha256)))
    matrix = _receipt(matrix_path)
    lifecycle = matrix.get("lifecycle")
    require(set(matrix) == {"schema", "passed", "lifecycle"} and matrix["passed"] is True)
    require(type(matrix["schema"]) is int and matrix["schema"] == 1)
    require(isinstance(lifecycle, dict) and exact_counts(lifecycle.get("counts"), TERMINAL_COUNTS))
    require(lifecycle == {
        "fixture_kind": KIND,
        "external_run_id": external_run_id, "external_run_attempt": external_run_attempt,
        "source_git_sha": source_git_sha, "app_target_sha": app_target_sha,
        "source_binding_sha256": source_binding_sha256,
        "fixture_manifest_sha256": fixture_manifest_sha256, "counts": TERMINAL_COUNTS,
    })
    cleanup = _receipt(cleanup_path)
    require(cleanup.pop("ok", None) is True and cleanup.pop("control_account_preserved", None) is True)
    models = cleanup.pop("read_models", None)
    require(exact_counts(cleanup, {
        "markers": 1, "users_deleted": 10000, "tournaments_deleted": 20,
        "remaining_users": 0, "remaining_tournaments": 0,
        "remaining_sessions": 0, "remaining_audit_logs": 0,
    }))
    require(isinstance(models, dict) and set(models) == {"keys_expected", "keys_deleted", "keys_remaining"})
    require(all(type(value) is int for value in models.values()))
    # Full completion owns two keys per player and seven per tournament.
    require(models["keys_expected"] == 20_140 and 0 <= models["keys_deleted"] <= models["keys_expected"])
    require(models["keys_remaining"] == 0)
    return lifecycle["counts"]


def verify_bracket(
    bracket: dict[str, Any],
    *,
    tournament_id: str,
    team_count: int,
    completed_rounds: int = 0,
    locked_rounds: list[list[dict[str, Any]]] | None = None,
) -> list[list[dict[str, Any]]]:
    """Verify the graph seeded by roster lock and the home-win fixture's progression."""

    total_rounds = team_count.bit_length() - 1
    expected_status = "registration_closed" if not completed_rounds else (
        "completed" if completed_rounds == total_rounds else "in_progress"
    )
    # One lock revision plus exactly one per reported result.
    reported = team_count - (team_count >> completed_rounds)
    if (
        bracket.get("tournament_id") != tournament_id
        or bracket.get("tournament_status") != expected_status
        or bracket.get("status") != "ready"
        or type(bracket.get("revision")) is not int
        or bracket.get("revision") != reported + 1
    ):
        raise ValueError("lifecycle bracket identity, status or revision mismatch")

    teams = {team["id"] for team in bracket["teams"]}
    matches = bracket["matches"]
    if (
        len(teams) != team_count or len(bracket["teams"]) != team_count or not all(teams)
        or len(matches) != team_count - 1
        or len({match["id"] for match in matches}) != len(matches)
        or not all(match["id"] for match in matches)
    ):
        raise ValueError("lifecycle bracket team or match inventory mismatch")

    rounds: list[list[dict[str, Any]]] = []
    for number in range(1, total_rounds + 1):
        current = sorted(
            (match for match in matches if match["round_number"] == number),
            key=lambda match: match["sequence_number"],
        )
        if len(current) != team_count >> number:
            raise ValueError("lifecycle bracket round size mismatch")
        for index, match in enumerate(current):
            final = number == total_rounds
            played = number <= completed_rounds
            if (
                type(match["round_number"]) is not int or type(match["sequence_number"]) is not int
                or match["sequence_number"] != index + 1
                or match["match_format"] != ("bo5" if final else "bo3")
                or match["ready"] is not (number <= completed_rounds + 1)
                or match["status"] != ("completed" if played else "scheduled")
            ):
                raise ValueError("lifecycle bracket match state mismatch")
            if locked_rounds and match["id"] != locked_rounds[number - 1][index]["id"]:
                raise ValueError("lifecycle bracket match identity changed after lock")
            for offset, (team_key, source_key) in enumerate((
                ("team_a_id", "home_source_match_id"), ("team_b_id", "away_source_match_id"),
            )):
                if number == 1:
                    if match[source_key] is not None or match[team_key] not in teams:
                        raise ValueError("lifecycle opening round must cover every team exactly once")
                    teams.remove(match[team_key])
                    if locked_rounds and match[team_key] != locked_rounds[0][index][team_key]:
                        raise ValueError("lifecycle opening pairing changed after lock")
                else:
                    source = rounds[-1][2 * index + offset]
                    if match[source_key] != source["id"] or match[team_key] != source["winner_team_id"]:
                        raise ValueError("lifecycle bracket source or propagated team mismatch")
            if (
                (played and (type(match["home_score"]) is not int or type(match["away_score"]) is not int))
                or match["home_score"] != ((3 if final else 2) if played else None)
                or match["away_score"] != (0 if played else None)
                or match["winner_side"] != ("home" if played else None)
                or match["winner_team_id"] != (match["team_a_id"] if played else None)
            ):
                raise ValueError("lifecycle bracket score or winner mismatch")
        rounds.append(current)
    return rounds
