"""Calendar dates shared by tournament scheduling and roster availability."""

from datetime import date, datetime
from zoneinfo import ZoneInfo


PROJECT_TIMEZONE = ZoneInfo("Europe/Moscow")


def tournament_dates(
    starts_at: datetime | None, ends_on: date | None
) -> tuple[date, date] | None:
    """Return inclusive project dates. An unscheduled legacy event blocks every date."""
    if starts_at is None:
        if ends_on is not None:
            raise ValueError("An end date requires a tournament start.")
        return None
    if starts_at.utcoffset() is None:
        raise ValueError("Tournament start must include a time zone.")
    starts_on = starts_at.astimezone(PROJECT_TIMEZONE).date()
    if ends_on is not None and ends_on < starts_on:
        raise ValueError("Tournament end date cannot precede its start date.")
    return starts_on, ends_on or starts_on
