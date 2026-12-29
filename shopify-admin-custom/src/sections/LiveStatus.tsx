import type { Overview, Status } from "../types";
import { PATHS, href } from "../router";
import type { Badge } from "../status";

type IconType = "chat" | "social-post" | "phone" | "person";
type State = "on" | "paused" | "problem" | "unknown";

interface Row {
  key: string;
  icon: IconType;
  title: string;
  text: string;
  state: State;
  path: string;
}

interface Props {
  status: Status;
  support: Badge | null | undefined;
  /** null while loading or if it couldn't be read. */
  knowledge: Overview["knowledge"] | null;
}

const list = (names: string[]) =>
  names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;

/** Today: the time; earlier: the date. */
function updated(iso: string): string {
  const at = new Date(iso);
  const today = at.toDateString() === new Date().toDateString();
  return new Intl.DateTimeFormat(undefined, today ? { timeStyle: "short" } : { dateStyle: "medium" }).format(at);
}

/** Is MiraQ answering, where, and from what. Channels not in use aren't listed. */
export default function LiveStatus({ status, support, knowledge }: Props) {
  const { instagram, whatsapp } = status;
  const rows: Row[] = [
    {
      key: "website",
      icon: "chat",
      title: "Website chat",
      text:
        status.widget === "on" ? "On every page" : status.widget === "off" ? "Off" : "Couldn't check your theme",
      state: status.widget === "on" ? "on" : status.widget === "off" ? "paused" : "unknown",
      path: PATHS.website,
    },
  ];
  if (instagram.available && instagram.connected) {
    const paused = !instagram.settings.ai_replies;
    rows.push({
      key: "instagram",
      icon: "social-post",
      title: "Instagram",
      text: instagram.needs_reconnect
        ? "Needs to be connected again"
        : paused
          ? `Paused · ${instagram.account}`
          : instagram.account,
      state: instagram.needs_reconnect ? "problem" : paused ? "paused" : "on",
      path: PATHS.instagram,
    });
  }
  if (whatsapp.available && whatsapp.connected) {
    rows.push({
      key: "whatsapp",
      icon: "phone",
      title: "WhatsApp",
      text: whatsapp.needs_reconnect ? "Needs to be connected again" : (whatsapp.number ?? "Connected"),
      state: whatsapp.needs_reconnect ? "problem" : "on",
      path: PATHS["whatsapp-chat"],
    });
  }
  const places: Record<string, string> = { website: "your website", instagram: "Instagram", whatsapp: "WhatsApp" };
  const answering = rows.filter((r) => r.state === "on").map((r) => places[r.key]);
  if (support?.label === "On") {
    rows.push({
      key: "support",
      icon: "person",
      title: "Human support",
      text: "Sends shoppers to WhatsApp",
      state: "on",
      path: PATHS.whatsapp,
    });
  }

  const live = answering.length > 0;
  const unknown = !live && status.widget === "unknown";
  const facts: [number | null, string, string][] = knowledge
    ? [
        [knowledge.products, "product", "products"],
        [knowledge.policies, "policy", "policies"],
        [knowledge.pages, "page", "pages"],
        [knowledge.documents, "document", "documents"],
      ]
    : [];
  const counted = facts.filter(([n]) => n !== null && n > 0);

  return (
    <section className="mq-card" aria-labelledby="mq-live">
      <div className="mq-live-head">
        <span className={`mq-pulse mq-pulse-${live ? "on" : unknown ? "unknown" : "paused"}`} aria-hidden="true" />
        <div>
          <h2 id="mq-live">
            {live
              ? "MiraQ is live on your store"
              : unknown
                ? "MiraQ couldn't check your theme"
                : "MiraQ isn't answering shoppers right now"}
          </h2>
          <p>
            {live
              ? `Answering shoppers on ${list(answering)}.`
              : unknown
                ? "Open the theme editor to see if the chat is on."
                : "Turn on a channel to start again."}
          </p>
        </div>
        <s-link href={href(PATHS.channels)}>Manage channels</s-link>
      </div>
      <div className="mq-live-rows">
        {rows.map((r) => (
          <a key={r.key} href={href(r.path)}>
            <span className={`mq-tile mq-tile-${r.key}`}>
              <s-icon type={r.icon} />
            </span>
            <span className="mq-live-text">
              <b>{r.title}</b>
              <span>{r.text}</span>
            </span>
            <span className={`mq-dot mq-dot-${r.state}`} aria-hidden="true" />
          </a>
        ))}
      </div>
      {knowledge && counted.length > 0 && (
        <div className="mq-facts">
          <span>Answers from</span>
          {counted.map(([n, one, many]) => (
            <span key={many}>
              <b>{n!.toLocaleString()}</b> {n === 1 ? one : many}
            </span>
          ))}
          <span className="mq-facts-end">
            {knowledge.products_updated_at && <span>Products updated {updated(knowledge.products_updated_at)}</span>}
            {status.store_docs.available && <s-link href={href(PATHS.knowledge)}>Manage knowledge</s-link>}
          </span>
        </div>
      )}
    </section>
  );
}
