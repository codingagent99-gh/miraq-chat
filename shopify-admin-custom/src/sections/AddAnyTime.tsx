import type { Status } from "../types";
import { PATHS, href } from "../router";
import { type Badge, instagramBadge, whatsappBadge } from "../status";
import StatusBadge from "../components/StatusBadge";

interface Row {
  key: string;
  icon: "social-post" | "phone" | "person" | "file";
  title: string;
  text: string;
  path: string;
  action: string;
  /** Shown once it's in use. */
  badge?: Badge | null;
}

/** What a store can add when it wants to; none of it is needed to go live. */
export default function AddAnyTime({ status, support }: { status: Status; support: Badge | null | undefined }) {
  const { instagram, whatsapp } = status;
  const rows: Row[] = [];
  if (instagram.available) {
    rows.push({
      key: "instagram",
      icon: "social-post",
      title: "Instagram",
      text: "Answer direct messages",
      path: PATHS.instagram,
      action: instagram.connected ? "Manage" : "Connect",
      badge: instagram.connected ? instagramBadge(status) : null,
    });
  }
  if (whatsapp.available) {
    rows.push({
      key: "whatsapp",
      icon: "phone",
      title: "WhatsApp",
      text: "Answer your WhatsApp Business number",
      path: PATHS["whatsapp-chat"],
      action: whatsapp.connected ? "Manage" : "Connect",
      badge: whatsapp.connected ? whatsappBadge(status) : null,
    });
  }
  if (status.handoff.available) {
    const on = support?.label === "On";
    rows.push({
      key: "support",
      icon: "person",
      title: "Human support",
      text: "Send shoppers who ask for a person to your team",
      path: PATHS.whatsapp,
      action: on ? "Manage" : "Set up",
      badge: on ? support : null,
    });
  }
  if (status.store_docs.available) {
    rows.push({
      key: "documents",
      icon: "file",
      title: "Documents",
      text: "Answer from your own Word files",
      path: PATHS.knowledge,
      action: "Upload",
    });
  }
  if (rows.length === 0) return null;

  return (
    <section className="mq-card" aria-labelledby="mq-add">
      <h2 id="mq-add" className="mq-card-title">
        Add any time
      </h2>
      <ul className="mq-rows">
        {rows.map((r) => (
          <li key={r.key}>
            <span className={`mq-tile mq-tile-${r.key}`}>
              <s-icon type={r.icon} />
            </span>
            <span className="mq-live-text">
              <b>{r.title}</b>
              <span>{r.text}</span>
            </span>
            {r.badge && <StatusBadge badge={r.badge} />}
            <s-button href={href(r.path)} accessibilityLabel={`${r.action} ${r.title}`}>
              {r.action}
            </s-button>
          </li>
        ))}
      </ul>
    </section>
  );
}
