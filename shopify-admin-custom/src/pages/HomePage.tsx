import { useCallback, useEffect, useRef, useState } from "react";
import { fetchOverview } from "../api";
import type { Channel, Overview, OverviewDays, Status } from "../types";
import { useSupportBadge } from "../status";
import { useLoadingBar } from "../components/loading";
import AppPage from "../components/AppPage";
import ChatPreview from "../components/ChatPreview";
import AddAnyTime from "../sections/AddAnyTime";
import LiveStatus from "../sections/LiveStatus";
import OverviewSection from "../sections/OverviewSection";
import SetupSteps from "../sections/SetupSteps";

interface Props {
  status: Status;
  working: boolean;
  onRetry: () => void;
  onRefresh: () => void;
}

/**
 * Home, in three states:
 *   new store (setup left, no chats)   setup steps, what can be added, a preview
 *   setup left, but chats exist        setup steps above the numbers
 *   set up                             live status and the numbers
 */
export default function HomePage({ status, working, onRetry, onRefresh }: Props) {
  const support = useSupportBadge(status);
  const [days, setDays] = useState<OverviewDays>(30);
  const [channel, setChannel] = useState<Channel | null>(null);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  /** Has the store had any chats in the last 30 days; null until known. */
  const [hasChats, setHasChats] = useState<boolean | null>(null);
  const request = useRef(0);
  const shown = useRef<[OverviewDays, Channel | null]>([30, null]);
  useLoadingBar(loading);

  const load = useCallback(async (d: OverviewDays, c: Channel | null) => {
    const id = ++request.current;
    setLoading(true);
    setFailed(false);
    try {
      const loaded = await fetchOverview(d, c);
      if (id !== request.current) return; // a newer choice is loading
      setOverview(loaded);
      if (d === 30 && c === null) setHasChats(loaded.conversations > 0);
    } catch {
      if (id === request.current) setFailed(true);
    }
    if (id === request.current) setLoading(false);
  }, []);

  // Again once the products are read: the counts are new then.
  useEffect(() => {
    void load(...shown.current);
    return () => {
      request.current += 1;
    };
  }, [load, status.setup]);

  const change = (d: OverviewDays, c: Channel | null) => {
    setDays(d);
    setChannel(c);
    shown.current = [d, c];
    void load(d, c);
  };

  // When the theme can't be read, chats are the sign that the chat is on.
  const chatOn = status.widget === "on" || (status.widget === "unknown" && hasChats === true);
  const setUp = status.setup === "ready" && status.store_docs.saved && chatOn;
  const knowledge = overview?.knowledge ?? null;

  let body;
  if (!setUp && hasChats === null && !failed) {
    body = <div className="mq-skeleton mq-skeleton-page" role="status" aria-label="Loading" />;
  } else {
    const setup = !setUp && (
      <SetupSteps
        status={status}
        working={working}
        running={hasChats === true}
        chatOn={chatOn}
        knowledge={knowledge}
        onRetry={onRetry}
        onRefresh={onRefresh}
      />
    );
    body =
      !setUp && !hasChats ? (
        <div className="mq-new">
          <div>
            {setup}
            <AddAnyTime status={status} support={support} />
          </div>
          <ChatPreview />
        </div>
      ) : (
        <>
          {setup}
          <LiveStatus status={status} support={support} knowledge={knowledge} />
          <OverviewSection
            status={status}
            overview={overview}
            failed={failed}
            loading={loading}
            days={days}
            channel={channel}
            onChange={change}
            onReload={() => void load(days, channel)}
          />
        </>
      );
  }

  return (
    <AppPage heading="MiraQ Shopper Agent" shop={status.shop}>
      <div className="mq mq-home">
        {body}
        {status.support.email && (
          <p className="mq-help">
            Need help? Email <s-link href={`mailto:${status.support.email}`}>{status.support.email}</s-link>
          </p>
        )}
      </div>
    </AppPage>
  );
}
