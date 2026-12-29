import { Fragment, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { fetchConversations, fetchTranscript } from "../api";
import type { Channel, ConversationSummary, Status, Transcript, TranscriptMessage } from "../types";
import { CHANNEL_LABELS, channelsInUse } from "../status";
import { ago, dayOf, timeOf } from "../time";
import { useLoadingBar } from "../components/loading";
import MessageText from "../components/MessageText";
import Segmented from "../components/Segmented";

// Chats shoppers had with MiraQ, shown back to the merchant (App Store
// requirement 5.1.5). Read-only. The backend deletes chats after 30 days
// (purge_chat_history.py).
//
// The list and the open chat scroll on their own inside a panel as tall as the
// window, so the page itself doesn't scroll. On narrow screens they show one at
// a time. Conversations#<id> opens that chat first.

const MIN_HEIGHT = 420;

/** Shopify customer ids are numeric; anything else isn't linkable. */
const customerLink = (id: string | null) =>
  id && /^\d+$/.test(id) ? `shopify://admin/customers/${id}` : null;

type ListState =
  | { kind: "loading" }
  | { kind: "error" }
  | { kind: "ok"; rows: ConversationSummary[]; hasMore: boolean; more: "idle" | "loading" | "error" };

type ChatState =
  | { kind: "none" }
  | { kind: "loading"; id: string }
  | { kind: "error"; id: string }
  | { kind: "ok"; id: string; transcript: Transcript };

/** Make the panel end at the bottom of the window. */
function fit(panel: HTMLDivElement) {
  const boxes = [...panel.querySelectorAll(".mq-scroll")];
  const scrolled = boxes.map((b) => b.scrollTop);
  // As tall as the window, the page overflows by whatever is around the panel.
  panel.style.height = `${window.innerHeight}px`;
  const around = document.documentElement.scrollHeight - window.innerHeight;
  panel.style.height = `${Math.max(MIN_HEIGHT, window.innerHeight - around)}px`;
  boxes.forEach((b, i) => {
    b.scrollTop = scrolled[i];
  });
}

/** Ref for the panel: fitted when it appears and when the window changes. */
const fitted = (panel: HTMLDivElement) => {
  const onResize = () => fit(panel);
  fit(panel);
  window.addEventListener("resize", onResize);
  return () => window.removeEventListener("resize", onResize);
};

export default function ConversationsSection({ status }: { status: Status }) {
  const [channel, setChannel] = useState<Channel | null>(null);
  const [list, setList] = useState<ListState>({ kind: "loading" });
  const [chat, setChat] = useState<ChatState>({ kind: "none" });
  /** Narrow screens show one of the two. */
  const [view, setView] = useState<"list" | "chat">("list");
  const listRequest = useRef(0);
  const chatRequest = useRef(0);
  const listBox = useRef<HTMLDivElement>(null);
  const channels = channelsInUse(status);
  useLoadingBar(list.kind === "loading" || chat.kind === "loading");

  const openChat = useCallback(async (id: string) => {
    const request = ++chatRequest.current;
    setChat({ kind: "loading", id });
    try {
      const transcript = await fetchTranscript(id);
      // Ignore a slow answer for a chat that is no longer open.
      if (request === chatRequest.current) setChat({ kind: "ok", id, transcript });
    } catch {
      if (request === chatRequest.current) setChat({ kind: "error", id });
    }
  }, []);

  /** The latest chats of a channel; opens the first unless one is to stay open. */
  const loadList = useCallback(
    async (of: Channel | null, keepOpen: (rows: ConversationSummary[]) => boolean) => {
      const request = ++listRequest.current;
      setList({ kind: "loading" });
      try {
        const page = await fetchConversations(undefined, of);
        if (request !== listRequest.current) return;
        const rows = page.conversations;
        setList({ kind: "ok", rows, hasMore: page.has_more, more: "idle" });
        if (keepOpen(rows)) return;
        if (rows.length > 0) {
          void openChat(rows[0].id);
        } else {
          chatRequest.current += 1;
          setChat({ kind: "none" });
        }
      } catch {
        if (request === listRequest.current) setList({ kind: "error" });
      }
    },
    [openChat],
  );

  useEffect(() => {
    const linked = window.location.hash.slice(1);
    if (linked) {
      setView("chat");
      void openChat(linked);
    }
    void loadList(null, () => linked !== "");
    return () => {
      listRequest.current += 1;
      chatRequest.current += 1;
    };
  }, [loadList, openChat]);

  const pickChannel = (of: Channel | null) => {
    setChannel(of);
    if (listBox.current) listBox.current.scrollTop = 0;
    // The open chat stays if it belongs to the picked channel.
    const open = chat.kind === "ok" ? chat : null;
    void loadList(of, (rows) =>
      open !== null && (of === null || open.transcript.channel === of || rows.some((r) => r.id === open.id)),
    );
  };

  const loadMore = async () => {
    if (list.kind !== "ok" || list.more === "loading") return;
    const request = listRequest.current;
    const { rows } = list;
    setList({ ...list, more: "loading" });
    try {
      const page = await fetchConversations(rows[rows.length - 1].cursor, channel);
      if (request !== listRequest.current) return; // the channel changed
      setList({ kind: "ok", rows: [...rows, ...page.conversations], hasMore: page.has_more, more: "idle" });
    } catch {
      if (request === listRequest.current) setList({ ...list, more: "error" });
    }
  };

  if (list.kind === "ok" && list.rows.length === 0 && channel === null && chat.kind === "none") {
    return (
      <s-section>
        <s-empty-state heading="No conversations yet">
          <s-paragraph slot="subheading">
            Chats show up here after shoppers talk to MiraQ. They are deleted after 30 days.
          </s-paragraph>
          <s-button slot="primary-action" href={`https://${status.shop}`} target="_blank">
            Open your store
          </s-button>
        </s-empty-state>
      </s-section>
    );
  }

  const openId = chat.kind === "none" ? null : chat.id;

  return (
    <div className="mq mq-chats">
      <p>Chats shoppers had with MiraQ. Conversations are deleted after 30 days.</p>
      <div className="mq-card mq-panes" data-view={view} ref={fitted}>
        <section className="mq-list" aria-label="Conversations">
          {channels.length > 1 && (
            <div className="mq-pane-head">
              <Segmented<Channel | null>
                label="Channel"
                options={[
                  { value: null, label: "All" },
                  ...channels.map((c) => ({ value: c, label: CHANNEL_LABELS[c] })),
                ]}
                value={channel}
                onChange={pickChannel}
              />
            </div>
          )}
          <div className="mq-scroll" ref={listBox}>
            {list.kind === "loading" && <div className="mq-skeleton mq-skeleton-rows" role="status" aria-label="Loading" />}
            {list.kind === "error" && (
              <div className="mq-empty">
                <p>Conversations couldn't load.</p>
                <s-button onClick={() => void loadList(channel, () => chat.kind === "ok")}>Try again</s-button>
              </div>
            )}
            {list.kind === "ok" && list.rows.length === 0 && (
              <div className="mq-empty">
                {channel ? `No ${CHANNEL_LABELS[channel]} conversations yet.` : "No conversations yet."}
              </div>
            )}
            {list.kind === "ok" &&
              list.rows.map((c) => (
                <button
                  key={c.id}
                  type="button"
                  className="mq-chat-row"
                  aria-current={c.id === openId}
                  onClick={() => {
                    setView("chat");
                    if (c.id !== openId || chat.kind === "error") void openChat(c.id);
                  }}
                >
                  <span>
                    <b>{c.customer_id ? "Customer" : "Guest"}</b>
                    <time dateTime={c.last_active_at}>{ago(c.last_active_at)}</time>
                  </span>
                  <span>{c.first_question || "—"}</span>
                  <span>
                    {c.channel && `${CHANNEL_LABELS[c.channel]} · `}
                    {c.message_count === 1 ? "1 message" : `${c.message_count} messages`}
                  </span>
                </button>
              ))}
            {list.kind === "ok" && list.hasMore && (
              <div className="mq-more">
                {list.more === "error" && <p>More conversations couldn't load.</p>}
                <button type="button" onClick={() => void loadMore()} aria-disabled={list.more === "loading"}>
                  {list.more === "loading" ? "Loading…" : list.more === "error" ? "Try again" : "Load more"}
                </button>
              </div>
            )}
          </div>
        </section>

        <section className="mq-chat" aria-label="Open conversation">
          <ChatPane chat={chat} onBack={() => setView("list")} onRetry={(id) => void openChat(id)} />
        </section>
      </div>
    </div>
  );
}

interface ChatPaneProps {
  chat: ChatState;
  onBack: () => void;
  onRetry: (id: string) => void;
}

function ChatPane({ chat, onBack, onRetry }: ChatPaneProps) {
  const messages = useRef<HTMLDivElement>(null);
  const transcript = chat.kind === "ok" ? chat.transcript : null;
  // A chat opens at its latest message.
  useLayoutEffect(() => {
    const el = messages.current;
    if (el) el.scrollTop = transcript ? el.scrollHeight : 0;
  }, [transcript]);

  const customer = transcript && customerLink(transcript.customer_id);
  return (
    <>
      <div className="mq-pane-head">
        <button type="button" className="mq-back" onClick={onBack}>
          Back
        </button>
        {transcript && (
          <div className="mq-live-text">
            <h2>{transcript.customer_id ? "Customer" : "Guest"}</h2>
            <span>
              {transcript.channel && `${CHANNEL_LABELS[transcript.channel]} · `}
              Started {dayOf(transcript.started_at)}, {timeOf(transcript.started_at)}
            </span>
          </div>
        )}
        {customer && <s-link href={customer}>View customer</s-link>}
      </div>
      <div className="mq-scroll" ref={messages} tabIndex={0} role="region" aria-label="Messages">
        {chat.kind === "loading" && (
          <div className="mq-empty">
            <s-spinner accessibilityLabel="Loading conversation" />
          </div>
        )}
        {chat.kind === "error" && (
          <div className="mq-empty">
            <p>This conversation couldn't load. It may have been deleted.</p>
            <s-button onClick={() => onRetry(chat.id)}>Try again</s-button>
          </div>
        )}
        {transcript && (
          <div className="mq-messages">
            {transcript.truncated && (
              <p className="mq-day">Only the latest {transcript.messages.length} messages are shown.</p>
            )}
            {transcript.messages.map((m, i) => (
              <Fragment key={i}>
                {(i === 0 || dayOf(m.sent_at) !== dayOf(transcript.messages[i - 1].sent_at)) && (
                  <p className="mq-day">{dayOf(m.sent_at)}</p>
                )}
                <Message message={m} />
              </Fragment>
            ))}
          </div>
        )}
      </div>
    </>
  );
}

function Message({ message }: { message: TranscriptMessage }) {
  const shopper = message.from === "shopper";
  const products = message.products_shown;
  return (
    <div className={shopper ? "mq-message mq-message-shopper" : "mq-message"}>
      <div>{shopper ? message.text || "—" : <MessageText text={message.text || "—"} />}</div>
      <small>
        {shopper ? "Shopper" : "MiraQ"} · {timeOf(message.sent_at)}
        {products > 0 && ` · ${products === 1 ? "1 product shown" : `${products} products shown`}`}
      </small>
    </div>
  );
}
