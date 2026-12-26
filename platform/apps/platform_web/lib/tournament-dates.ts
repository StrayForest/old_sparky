import { translate } from "@/lib/i18n";

// Tournament times use the same Moscow wall clock as the schedule editor.
// The inclusive last day is a calendar value and never passes through Date.
export function moscowDateTime(iso: string | null | undefined): string {
  const timestamp = iso ? Date.parse(iso) : NaN;
  return Number.isFinite(timestamp)
    ? new Date(timestamp + 3 * 60 * 60 * 1000).toISOString().slice(0, 16)
    : "";
}

export function formatDisplayDate(day: string): string {
  return day.split("-").reverse().join(".");
}

export function tournamentDateLabels(startsAt: string | null | undefined, endsOn?: string | null) {
  const [day, time] = moscowDateTime(startsAt).split("T");
  if (!day) {
    return { startsAtLabel: translate("tournament.datePending"), startTimeLabel: "" };
  }
  const start = formatDisplayDate(day);
  const range = endsOn && day < endsOn
    ? `${day.slice(0, 4) === endsOn.slice(0, 4) ? start.slice(0, 5) : start} – ${formatDisplayDate(endsOn)}`
    : start;
  return { startsAtLabel: range, startTimeLabel: translate("tournament.startTime", { time }) };
}
