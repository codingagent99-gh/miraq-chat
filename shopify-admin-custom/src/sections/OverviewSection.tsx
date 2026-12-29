import { useEffect, useState } from "react";
import { fetchConversations } from "../api";
import type { Channel, ConversationSummary, Overview, OverviewDays, Status, Topic } from "../types";
import { PATHS, href } from "../router";
import { CHANNEL_LABELS, channelsInUse } from "../status";
import LineChart from "../components/LineChart";
import Segmented from "../components/Segmented";

const TOPIC_LABELS: Record<Topic, string> = {
  products: "Finding products",
  product_details: "Product details",
  orders: "Orders",
  cart: "Cart and reorders",
  discounts: "Discounts",
  policies: "Policies and documents",
  person: "Talking to a person",
};

const RECENT = 5;

interface Props {
  status: Status;
  /** The numbers last loaded; null until the first answer. */
  overview: Overview | null;
  failed: boolean;
  /** Newer numbers are on their way. */
  loading: boolean;
  days: OverviewDays;
  channel: Channel | null;
  onChange: (days: OverviewDays, channel: Channel | null) => void;
  onReload: () => void;
}

const share = (part: number, whole: number) => (whole > 0 ? Math.round((part / whole) * 100) : 0);

function ago(iso: string): string {
  const at = new Date(iso);
  const minutes = Math.floor((Date.now() - at.getTime()) / 60000);
  if (minutes < 1) return "Just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} ${hours === 1 ? "hour" : "hours"} ago`;
  return new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" }).format(at);
}

/** Home's numbers: chats over time, what they were about, and the latest ones. */
export default function OverviewSection(props: Props) {
  const { status, overview, failed, loading, days, channel, onChange, onReload } = props;
  const channels = channelsInUse(status);

  return (
    <>
      <div className="mq-toolbar">
        <h2>Performance</h2>
        {channels.length > 1 && (
          <Segmented<Channel | null>
            label="Channel"
            options={[{ value: null, label: "All" }, ...channels.map((c) => ({ value: c, label: CHANNEL_LABELS[c] }))]}
            value={channel}
            onChange={(c) => onChange(days, c)}
          />
        )}
        <Segmented<OverviewDays>
          label="Period"
          options={[
            { value: 7, label: "7 days" },
            { value: 30, label: "30 days" },
          ]}
          value={days}
          onChange={(d) => onChange(d, channel)}
        />
      </div>

      {failed && (
        <s-banner tone="critical" heading="The numbers couldn't load">
          <s-button slot="secondary-actions" onClick={onReload}>
            Try again
          </s-button>
        </s-banner>
      )}

      {overview ? (
        <Numbers overview={overview} stale={loading || failed} />
      ) : (
        !failed && <div className="mq-skeleton mq-skeleton-chart" role="status" aria-label="Loading" />
      )}

      <div className="mq-lower">
        {overview ? (
          <Topics overview={overview} stale={loading || failed} />
        ) : (
          !failed && <div className="mq-skeleton mq-skeleton-topics" />
        )}
        <Recent key={channel ?? "all"} channel={channel} />
      </div>
    </>
  );
}

function Numbers({ overview, stale }: { overview: Overview; stale: boolean }) {
  const { conversations, replies, asked_for_person: person } = overview;
  return (
    <div className={`mq-numbers${stale ? " mq-stale" : ""}`}>
      <section className="mq-card mq-number mq-number-main" aria-label="Conversations">
        <span>Conversations</span>
        <strong>{conversations.toLocaleString()}</strong>
        {conversations > 0 ? (
          <LineChart
            key={overview.days}
            points={overview.per_day.map((d) => ({ date: d.date, value: d.conversations }))}
            unit={["conversation", "conversations"]}
          />
        ) : (
          <div className="mq-empty">No conversations in this period.</div>
        )}
      </section>
      <div className="mq-number-side">
        <section className="mq-card mq-number" aria-label="Replies">
          <span>Replies</span>
          <strong>{replies.toLocaleString()}</strong>
          {conversations > 0 && <small>{(replies / conversations).toFixed(1)} per conversation</small>}
        </section>
        <section className="mq-card mq-number" aria-label="Asked for a person">
          <span>Asked for a person</span>
          <strong>{person.toLocaleString()}</strong>
          {conversations > 0 && <small>{share(person, conversations)}% of conversations</small>}
        </section>
      </div>
    </div>
  );
}

function Topics({ overview, stale }: { overview: Overview; stale: boolean }) {
  return (
    <section className={`mq-card mq-topics${stale ? " mq-stale" : ""}`} aria-labelledby="mq-topics">
      <h3 id="mq-topics">What shoppers ask about</h3>
      <p>Share of conversations</p>
      {overview.topics.length === 0 ? (
        <div className="mq-empty">Nothing to show yet.</div>
      ) : (
        <ul>
          {overview.topics.map((t) => {
            const percent = share(t.conversations, overview.conversations);
            return (
              <li key={t.topic}>
                <span>{TOPIC_LABELS[t.topic]}</span>
                <span>{percent}%</span>
                <div aria-hidden="true">
                  <div style={{ width: `${percent}%` }} />
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

type RecentState = { kind: "loading" } | { kind: "error" } | { kind: "ok"; rows: ConversationSummary[] };

function Recent({ channel }: { channel: Channel | null }) {
  const [state, setState] = useState<RecentState>({ kind: "loading" });
  useEffect(() => {
    let stopped = false;
    fetchConversations(undefined, channel, RECENT)
      .then((page) => {
        if (!stopped) setState({ kind: "ok", rows: page.conversations });
      })
      .catch(() => {
        if (!stopped) setState({ kind: "error" });
      });
    return () => {
      stopped = true;
    };
  }, [channel]);

  return (
    <section className="mq-card mq-recent" aria-labelledby="mq-recent">
      <div className="mq-recent-head">
        <h3 id="mq-recent">Recent conversations</h3>
        <s-link href={href(PATHS.conversations)}>View all</s-link>
      </div>
      {state.kind === "loading" && <div className="mq-skeleton mq-skeleton-list" role="status" aria-label="Loading" />}
      {state.kind === "error" && <div className="mq-empty">These couldn't load. Reload the page to try again.</div>}
      {state.kind === "ok" && state.rows.length === 0 && <div className="mq-empty">No conversations yet.</div>}
      {state.kind === "ok" &&
        state.rows.map((c) => (
          <a key={c.id} href={href(PATHS.conversations)}>
            <span className="mq-live-text">
              <span className="mq-recent-question">{c.first_question || "—"}</span>
              <span>
                {c.customer_id ? "Customer" : "Guest"}
                {c.channel && ` · ${CHANNEL_LABELS[c.channel]}`}
              </span>
            </span>
            <time dateTime={c.last_active_at}>{ago(c.last_active_at)}</time>
          </a>
        ))}
    </section>
  );
}
