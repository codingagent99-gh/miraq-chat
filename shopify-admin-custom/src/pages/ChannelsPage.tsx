import type { Status } from "../types";
import { PATHS, href } from "../router";
import { type Badge, instagramBadge, useSupportBadge, websiteBadge, whatsappBadge } from "../status";
import AppPage from "../components/AppPage";
import StatusBadge from "../components/StatusBadge";

interface Row {
  key: string;
  icon: "chat" | "social-post" | "phone" | "person";
  title: string;
  badge: Badge;
  /** What it's doing now, or what it's for while it isn't in use. */
  text: string;
  /** Shown while it isn't in use. */
  points: string[];
  path: string;
  action: "Manage" | "Connect" | "Set up" | "Reconnect";
}

function rowsFor(status: Status, support: Badge | null | undefined): Row[] {
  const { instagram, whatsapp } = status;
  const questions = status.chat_sign_in.available
    ? "Answers order and policy questions"
    : "Answers from your policies and documents";
  const rows: Row[] = [
    {
      key: "website",
      icon: "chat",
      title: "Website chat",
      badge: websiteBadge(status),
      text:
        status.widget === "on"
          ? "Shows on every page of your store"
          : status.widget === "off"
            ? "The chat button on your online store"
            : "MiraQ couldn't check your theme. Open the theme editor to see if the chat is on.",
      points: ["Helps shoppers find products", "Tracks orders", "Answers from your policies and documents"],
      path: PATHS.website,
      action: status.widget === "off" ? "Set up" : "Manage",
    },
  ];
  const ig = instagramBadge(status);
  if (ig && instagram.available) {
    rows.push({
      key: "instagram",
      icon: "social-post",
      title: "Instagram",
      badge: ig,
      text: !instagram.connected
        ? "Let MiraQ answer messages to your Instagram Business or Creator account"
        : instagram.needs_reconnect
          ? `Connect ${instagram.account} again so MiraQ can answer its messages`
          : instagram.settings.ai_replies
            ? `Answering messages to ${instagram.account}`
            : `Paused for ${instagram.account}. Reply to customers in the Instagram app.`,
      points: ["Answers direct messages", "Helps customers find products", questions],
      path: PATHS.instagram,
      action: !instagram.connected ? "Connect" : instagram.needs_reconnect ? "Reconnect" : "Manage",
    });
  }
  const wa = whatsappBadge(status);
  if (wa && whatsapp.available) {
    rows.push({
      key: "whatsapp",
      icon: "phone",
      title: "WhatsApp",
      badge: wa,
      text: !whatsapp.connected
        ? "Let MiraQ answer your WhatsApp Business number"
        : whatsapp.needs_reconnect
          ? `Connect ${whatsapp.number} again so MiraQ can answer its messages`
          : `Answering messages to ${whatsapp.number}`,
      points: ["Helps customers find products", questions, "You keep using the app on your phone"],
      path: PATHS["whatsapp-chat"],
      action: !whatsapp.connected ? "Connect" : whatsapp.needs_reconnect ? "Reconnect" : "Manage",
    });
  }
  if (support) {
    rows.push({
      key: "support",
      icon: "person",
      title: "Human support",
      badge: support,
      text: "Sends shoppers who ask for a person to your WhatsApp",
      points: ["Opens WhatsApp with your number", "The shopper sends the first message", "Your team replies there"],
      path: PATHS.whatsapp,
      action: support.label === "Off" ? "Set up" : "Manage",
    });
  }
  return rows;
}

const notInUse = (r: Row) => r.badge.label === "Off" || r.badge.label === "Not connected";

/** Every place MiraQ talks to shoppers: what needs attention, what's live, what can be added. */
export default function ChannelsPage({ status }: { status: Status }) {
  const rows = rowsFor(status, useSupportBadge(status));
  const groups = [
    { title: "Needs attention", rows: rows.filter((r) => r.badge.tone === "critical") },
    { title: "Live", rows: rows.filter((r) => r.badge.tone !== "critical" && !notInUse(r)) },
    { title: "Available", rows: rows.filter(notInUse) },
  ];

  return (
    <AppPage heading="Channels" shop={status.shop}>
      <div className="mq mq-home">
        {groups.map(
          (group) =>
            group.rows.length > 0 && (
              <section key={group.title} className="mq-group" aria-label={group.title}>
                <h2>{group.title}</h2>
                {group.rows.map((r) => (
                  <ChannelCard key={r.key} row={r} />
                ))}
              </section>
            ),
        )}
      </div>
    </AppPage>
  );
}

function ChannelCard({ row }: { row: Row }) {
  const main = row.action === "Connect" || row.action === "Reconnect";
  return (
    <div className="mq-card mq-channel">
      <span className={`mq-tile mq-tile-${row.key}`}>
        <s-icon type={row.icon} />
      </span>
      <div>
        <div className="mq-channel-title">
          <h3>{row.title}</h3>
          <StatusBadge badge={row.badge} />
        </div>
        <p>{row.text}</p>
      </div>
      <s-button
        href={href(row.path)}
        variant={main ? "primary" : "secondary"}
        accessibilityLabel={`${row.action} ${row.title}`}
      >
        {row.action}
      </s-button>
      {notInUse(row) && (
        <ul>
          {row.points.map((point) => (
            <li key={point}>
              <s-icon type="check" />
              {point}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
