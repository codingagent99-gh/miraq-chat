import { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError,
  SetupInProgress,
  disconnectInstagram,
  disconnectWhatsApp,
  saveWhatsAppSettings,
  saveInstagramSettings,
  fetchStatus,
  retrySetup,
} from "./api";
import type { Status } from "./types";
import { PATHS, href, navHref, useRoute } from "./router";
import { useLoadingBar } from "./components/loading";
import AppPage from "./components/AppPage";
import HomePage from "./pages/HomePage";
import ChannelsPage from "./pages/ChannelsPage";
import WebsiteChatPage from "./pages/WebsiteChatPage";
import InstagramPage from "./pages/InstagramPage";
import WhatsAppChatPage from "./pages/WhatsAppChatPage";
import WhatsAppPage from "./pages/WhatsAppPage";
import KnowledgePage from "./pages/KnowledgePage";
import BotRepliesPage from "./pages/BotRepliesPage";
import ConversationsPage from "./pages/ConversationsPage";
import SettingsPage from "./pages/SettingsPage";

/** Wait before asking again while the backend answers 202 (installing). */
const SETUP_RETRY_MS = 2000;
/** Refresh interval while the catalog is indexing. */
const INDEXING_POLL_MS = 10000;

type PageState =
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "ok"; status: Status };

const HEADING = "MiraQ Shopper Agent";

/** The App Bridge nav menu in Shopify admin's sidebar, under the app name. */
function AppNav({ knowledge, replies = false }: { knowledge: boolean; replies?: boolean }) {
  return (
    <s-app-nav>
      {/* rel="home" isn't in the s-link typings; App Bridge reads it. */}
      <s-link href={navHref(PATHS.home)} {...{ rel: "home" }}>
        Home
      </s-link>
      <s-link href={navHref(PATHS.conversations)}>Conversations</s-link>
      <s-link href={navHref(PATHS.channels)}>Channels</s-link>
      {knowledge && <s-link href={navHref(PATHS.knowledge)}>Knowledge</s-link>}
      {replies && <s-link href={navHref(PATHS["bot-replies"])}>Reply text</s-link>}
      <s-link href={navHref(PATHS.settings)}>Settings</s-link>
    </s-app-nav>
  );
}

export default function App() {
  const [state, setState] = useState<PageState>({ kind: "loading" });
  const [working, setWorking] = useState(false);
  const inFlight = useRef(false);
  const timer = useRef<number | undefined>(undefined);
  const route = useRoute();
  useLoadingBar(state.kind === "loading");

  const schedule = (fn: () => void, ms: number) => {
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(fn, ms);
  };

  const showStatus = useCallback((status: Status) => {
    setState({ kind: "ok", status });
    if (status.setup === "indexing") {
      schedule(() => {
        void load.current();
      }, INDEXING_POLL_MS);
    }
  }, []);

  // Kept in a ref so timers and the focus listener always call the latest one.
  const load = useRef<() => Promise<void>>(async () => {});
  load.current = async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    try {
      showStatus(await fetchStatus());
    } catch (err) {
      if (err instanceof SetupInProgress) {
        schedule(() => {
          void load.current();
        }, SETUP_RETRY_MS);
      } else {
        const message =
          err instanceof ApiError ? err.message : "Could not reach MiraQ.";
        // Once the page has loaded, a failed refresh keeps what's shown.
        setState((prev) =>
          prev.kind === "ok" ? prev : { kind: "error", message },
        );
      }
    } finally {
      inFlight.current = false;
    }
  };

  useEffect(() => {
    if (typeof shopify === "undefined") return;
    void load.current();
    const onFocus = () => {
      void load.current();
    };
    window.addEventListener("focus", onFocus);
    return () => {
      window.removeEventListener("focus", onFocus);
      window.clearTimeout(timer.current);
    };
  }, []);

  /** Stable callback for pages that need a status reload. */
  const refresh = useCallback(() => {
    void load.current();
  }, []);

  /** Run a button action; on success show its toast and the new status. */
  const act = async (action: () => Promise<Status>, done: string) => {
    setWorking(true);
    try {
      showStatus(await action());
      shopify.toast.show(done);
    } catch (err) {
      const message =
        err instanceof SetupInProgress
          ? "MiraQ is busy setting up. Try again in a moment."
          : "Something went wrong. Try again.";
      shopify.toast.show(message, { isError: true });
    } finally {
      setWorking(false);
    }
  };

  // Opened outside Shopify admin: App Bridge isn't there, so nothing works.
  if (typeof shopify === "undefined") {
    return (
      <s-page heading={HEADING}>
        <s-banner tone="warning" heading="Open MiraQ from your Shopify admin">
          <s-paragraph>
            This page only works inside Shopify admin → Apps → MiraQ Shopper
            Agent.
          </s-paragraph>
        </s-banner>
      </s-page>
    );
  }

  if (state.kind === "loading") {
    return (
      <>
        <AppNav knowledge />
        <s-page heading={HEADING}>
          <s-section>
            <s-text color="subdued">Setting things up…</s-text>
          </s-section>
        </s-page>
      </>
    );
  }

  if (state.kind === "error") {
    return (
      <>
        <AppNav knowledge />
        <s-page heading={HEADING}>
          <s-banner tone="critical" heading="MiraQ couldn't load">
            <s-paragraph>
              Reload the page. If it keeps happening, contact MiraQ support.
            </s-paragraph>
            <s-button
              slot="secondary-actions"
              onClick={() => {
                void load.current();
              }}
            >
              Try again
            </s-button>
          </s-banner>
        </s-page>
      </>
    );
  }

  const { status } = state;
  const onRetry = () => {
    void act(retrySetup, "Setup restarted");
  };

  let page;
  switch (route.page === "bot-replies" && !status.replies.available ? "not-found" : route.page) {
    case "home":
      page = <HomePage status={status} working={working} onRetry={onRetry} onRefresh={refresh} />;
      break;
    case "channels":
      page = <ChannelsPage status={status} />;
      break;
    case "website":
      page = <WebsiteChatPage status={status} />;
      break;
    case "instagram":
      page = (
        <InstagramPage
          status={status}
          working={working}
          onDisconnect={() => {
            void act(disconnectInstagram, "Instagram disconnected");
          }}
          onSaveSettings={(changes) => {
            void act(
              () => saveInstagramSettings(changes),
              "Instagram settings saved",
            );
          }}
          onRefresh={refresh}
        />
      );
      break;
    case "whatsapp-chat":
      page = (
        <WhatsAppChatPage
          status={status}
          working={working}
          onDisconnect={() => {
            void act(disconnectWhatsApp, "WhatsApp disconnected");
          }}
          onSaveSettings={(changes) => {
            void act(
              () => saveWhatsAppSettings(changes),
              "WhatsApp settings saved",
            );
          }}
          onRefresh={refresh}
        />
      );
      break;
    case "whatsapp":
      page = <WhatsAppPage status={status} />;
      break;
    case "knowledge":
      page = <KnowledgePage status={status} />;
      break;
    case "bot-replies":
      page = <BotRepliesPage status={status} />;
      break;
    case "conversations":
      page = <ConversationsPage status={status} />;
      break;
    case "settings":
      page = <SettingsPage status={status} working={working} onRetry={onRetry} />;
      break;
    default:
      page = (
        <AppPage heading="Page not found" shop={status.shop}>
          <s-section>
            <s-empty-state heading="This page doesn't exist">
              <s-paragraph slot="subheading">It may have moved.</s-paragraph>
              <s-button slot="primary-action" href={href(PATHS.home)}>
                Go to Home
              </s-button>
            </s-empty-state>
          </s-section>
        </AppPage>
      );
  }

  return (
    <>
      <AppNav knowledge={status.store_docs.available} replies={status.replies.available} />
      {/* A new page per route: each loads its own data on mount. */}
      <div key={route.page}>{page}</div>
    </>
  );
}
