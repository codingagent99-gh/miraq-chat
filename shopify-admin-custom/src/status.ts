import { useEffect, useState } from "react";
import { fetchSupport } from "./api";
import type { Channel, Status } from "./types";

// One status badge per channel / area, the same wording everywhere:
// On · Off · Connected · Paused · Needs attention · Not connected.

export const CHANNEL_LABELS: Record<Channel, string> = {
  website: "Website",
  instagram: "Instagram",
  whatsapp: "WhatsApp",
};

/** The website, then the messaging channels this store has connected. */
export function channelsInUse(status: Status): Channel[] {
  const channels: Channel[] = ["website"];
  if (status.instagram.available && status.instagram.connected) channels.push("instagram");
  if (status.whatsapp.available && status.whatsapp.connected) channels.push("whatsapp");
  return channels;
}

export type Tone = "success" | "warning" | "critical" | "info" | "neutral";

export interface Badge {
  tone: Tone;
  label: string;
}

export function websiteBadge(status: Status): Badge {
  switch (status.widget) {
    case "on":
      return { tone: "success", label: "On" };
    case "off":
      return { tone: "warning", label: "Off" };
    default:
      return { tone: "neutral", label: "Not checked" };
  }
}

/** null when Instagram isn't offered for this store. */
export function instagramBadge(status: Status): Badge | null {
  const ig = status.instagram;
  if (!ig.available) return null;
  if (!ig.connected) return { tone: "neutral", label: "Not connected" };
  if (ig.needs_reconnect) return { tone: "critical", label: "Needs attention" };
  if (!ig.settings.ai_replies) return { tone: "warning", label: "Paused" };
  return { tone: "success", label: "Connected" };
}

/** null when WhatsApp connect isn't offered for this store. */
export function whatsappBadge(status: Status): Badge | null {
  const wa = status.whatsapp;
  if (!wa.available) return null;
  if (!wa.connected) return { tone: "neutral", label: "Not connected" };
  if (wa.needs_reconnect) return { tone: "critical", label: "Needs attention" };
  return { tone: "success", label: "Connected" };
}

export function catalogBadge(status: Status): Badge {
  switch (status.setup) {
    case "ready":
      return { tone: "success", label: "Indexed" };
    case "indexing":
      return { tone: "info", label: "Indexing" };
    default:
      return { tone: "critical", label: "Needs attention" };
  }
}

/**
 * Human support (WhatsApp) badge. The status payload doesn't carry it, so it is
 * read from /admin/support; undefined while loading, null when not offered.
 */
export function useSupportBadge(status: Status): Badge | null | undefined {
  const [badge, setBadge] = useState<Badge | null | undefined>(
    status.handoff.available ? undefined : null,
  );
  useEffect(() => {
    if (!status.handoff.available) return;
    let stopped = false;
    fetchSupport()
      .then((h) => {
        if (stopped) return;
        setBadge(h.enabled && h.link ? { tone: "success", label: "On" } : { tone: "neutral", label: "Off" });
      })
      .catch(() => {
        if (!stopped) setBadge({ tone: "neutral", label: "Not checked" });
      });
    return () => {
      stopped = true;
    };
  }, [status.handoff.available]);
  return badge;
}
