import { useEffect, useRef, useState } from "react";
import { ApiError } from "../api";

/** How often the status is reloaded while the merchant logs in. */
const STATUS_MS = 5000;
/** How often the page checks whether the merchant closed the pop-up. */
const CLOSED_MS = 1000;
/** Stop waiting after this. */
const GIVE_UP_MS = 10 * 60 * 1000;

export type ConnectPhase =
  | { kind: "idle" }
  /** The pop-up is open; its address is being fetched. */
  | { kind: "opening" }
  /** blocked: the browser didn't open the pop-up, so the page shows a link. */
  | { kind: "waiting"; url: string; blocked: boolean };

interface Options {
  /** As shown in messages: "Instagram", "WhatsApp". */
  name: string;
  /** Asks the backend for the login page's address. */
  getUrl: () => Promise<{ connect_url: string }>;
  /** The account that is connected and working now, else null. */
  account: string | null;
  /** Reload the status. */
  onRefresh: () => void;
}

/**
 * Connect an account in a pop-up. The login runs on the webhook service's own
 * page, which reports the account to MiraQ; this page sees it in the status.
 *
 * popup.closed alone can't end the wait: login pages can cut the pop-up's link
 * to this window (Cross-Origin-Opener-Policy), and the browser then says
 * "closed" while it is still open. It counts only once this page has the focus
 * again.
 */
export function useConnect({ name, getUrl, account, onRefresh }: Options) {
  const [phase, setPhase] = useState<ConnectPhase>({ kind: "idle" });
  const popup = useRef<Window | null>(null);
  /** Goes up with every start and cancel, so an answer that comes late is dropped. */
  const run = useRef(0);
  /** The account when the login was started; undefined when none is in progress. */
  const before = useRef<string | null | undefined>(undefined);

  const start = async () => {
    const id = ++run.current;
    before.current = account;
    // Opened in the click itself, so the browser treats it as user-initiated.
    const win = window.open("", `miraq-${name}`, "popup=yes,width=600,height=760");
    popup.current = win;
    setPhase({ kind: "opening" });
    try {
      const { connect_url: url } = await getUrl();
      if (id !== run.current) {
        win?.close();
        return;
      }
      if (win) win.location.href = url;
      setPhase({ kind: "waiting", url, blocked: win === null });
    } catch (err) {
      win?.close();
      if (id !== run.current) return;
      before.current = undefined;
      setPhase({ kind: "idle" });
      // 404 / 502 carry the backend's own message.
      const message =
        err instanceof ApiError && [404, 502].includes(err.status) && !err.message.startsWith("HTTP")
          ? err.message
          : "Something went wrong. Try again.";
      shopify.toast.show(message, { isError: true });
    }
  };

  /** Stop waiting. The status is reloaded in case the account was connected. */
  const stop = () => {
    run.current += 1;
    setPhase({ kind: "idle" });
    onRefresh();
  };

  const waiting = phase.kind === "waiting";
  useEffect(() => {
    if (!waiting) return;
    const end = () => {
      setPhase({ kind: "idle" });
      onRefresh();
    };
    const status = window.setInterval(onRefresh, STATUS_MS);
    const closed = window.setInterval(() => {
      if (popup.current?.closed && document.hasFocus()) end();
    }, CLOSED_MS);
    const giveUp = window.setTimeout(end, GIVE_UP_MS);
    return () => {
      window.clearInterval(status);
      window.clearInterval(closed);
      window.clearTimeout(giveUp);
    };
  }, [waiting, onRefresh]);

  // The status shows an account that wasn't there when the login started.
  useEffect(() => {
    if (before.current === undefined || account === null || account === before.current) return;
    before.current = undefined;
    setPhase({ kind: "idle" });
    shopify.toast.show(`${name} connected: ${account}`);
  }, [account, name]);

  return { phase, start: () => void start(), stop };
}
