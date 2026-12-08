import type { Badge } from "../status";

/** A status badge; "neutral" is Polaris' default (no tone). */
export default function StatusBadge({ badge }: { badge: Badge }) {
  if (badge.tone === "neutral") return <s-badge>{badge.label}</s-badge>;
  return <s-badge tone={badge.tone}>{badge.label}</s-badge>;
}
