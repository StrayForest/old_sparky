const SOURCE_DATE_SUFFIX = /\s*(?:[-–—|]\s*)?\d{1,2}[-./]\d{1,2}[-./]\d{4}\s*$/u;
const patchDateFormatter = new Intl.DateTimeFormat("ru-RU", {
  day: "2-digit",
  month: "2-digit",
  year: "numeric",
  timeZone: "UTC"
});

export function isNewPatch(publishedAt: string, now = Date.now()): boolean {
  const age = now - Date.parse(publishedAt);
  return age >= 0 && age < 3 * 24 * 60 * 60 * 1000;
}

export function formatPatchTitle(title: string): string {
  return title.replace(SOURCE_DATE_SUFFIX, "").trim();
}

export function formatPatchDate(publishedAt: string): string {
  const date = new Date(publishedAt);
  if (Number.isNaN(date.getTime())) {
    return "";
  }
  const parts = patchDateFormatter.formatToParts(date);
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${values.day}-${values.month}-${values.year}`;
}
