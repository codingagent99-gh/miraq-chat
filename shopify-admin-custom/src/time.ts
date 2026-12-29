// Dates and times in the merchant's own language and time zone.

const dayMonth = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });
const clock = new Intl.DateTimeFormat(undefined, { timeStyle: "short" });

/** "12 min ago", "3 hours ago", then the date. */
export function ago(iso: string): string {
  const at = new Date(iso);
  const minutes = Math.floor((Date.now() - at.getTime()) / 60000);
  if (minutes < 1) return "Just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} ${hours === 1 ? "hour" : "hours"} ago`;
  return dayMonth.format(at);
}

export const dayOf = (iso: string) => dayMonth.format(new Date(iso));
export const timeOf = (iso: string) => clock.format(new Date(iso));
