import { useEffect, useState } from "react";
import type { WhatsAppSettings, WhatsAppStatus } from "../types";

/** How often the page checks whether the pop-up has been closed. */
const POLL_MS = 1000;

type Phase =
  | { kind: "idle" }
  | { kind: "waiting"; url: string; blocked: boolean };

interface Props {
  whatsapp: Extract<WhatsAppStatus, { available: true }>;
  working: boolean;
  onDisconnect: () => void;
  onSaveSettings: (changes: Partial<WhatsAppSettings>) => void;
  /** Reload the status (after the pop-up closes). */
  onRefresh: () => void;
}

function Requirements() {
  return (
    <s-unordered-list>
      <s-list-item>
        The WhatsApp Business app on your phone, with your store's number
      </s-list-item>
      <s-list-item>A Facebook account to log in with</s-list-item>
    </s-unordered-list>
  );
}

/**
 * Embedded Signup can't run in the admin iframe, so it runs on MiraQ's own
 * page (routes/whatsapp_connect.py) in a pop-up. That page finishes the
 * connection itself; this section only waits for the pop-up to close and
 * then reloads the status.
 */
export default function WhatsAppSection({
  whatsapp,
  working,
  onDisconnect,
  onSaveSettings,
  onRefresh,
}: Props) {
  const [phase, setPhase] = useState<Phase>({ kind: "idle" });
  const [popup, setPopup] = useState<Window | null>(null);

  const start = () => {
    const win = window.open(
      whatsapp.connect_url,
      "miraq_whatsapp_connect",
      "popup=yes,width=600,height=760",
    );
    setPopup(win);
    setPhase({ kind: "waiting", url: whatsapp.connect_url, blocked: win === null });
  };

  useEffect(() => {
    if (phase.kind !== "waiting" || popup === null) return;
    const timer = window.setInterval(() => {
      if (!popup.closed) return;
      window.clearInterval(timer);
      setPopup(null);
      setPhase({ kind: "idle" });
      onRefresh();
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [phase.kind, popup, onRefresh]);

  const done = () => {
    setPhase({ kind: "idle" });
    onRefresh();
  };

  if (phase.kind === "waiting") {
    return (
      <s-section>
        <s-stack direction="inline" gap="small-200" alignItems="center">
          <s-spinner accessibilityLabel="Waiting for WhatsApp" />
          <s-text>Finish connecting in the WhatsApp window.</s-text>
        </s-stack>
        {phase.blocked && (
          <s-paragraph>
            Your browser blocked the window.{" "}
            <s-link href={phase.url} target="_blank">
              Open the WhatsApp setup
            </s-link>{" "}
            instead, then click Done when you've finished.
          </s-paragraph>
        )}
        <s-stack direction="inline" gap="small-200">
          {phase.blocked && <s-button onClick={done}>Done</s-button>}
          <s-button variant="tertiary" onClick={done}>
            Cancel
          </s-button>
        </s-stack>
      </s-section>
    );
  }

  if (whatsapp.connected) {
    return (
      <s-section>
        {whatsapp.needs_reconnect && (
          <s-banner tone="critical" heading="MiraQ can't reply on WhatsApp right now">
            <s-paragraph>
              Connect {whatsapp.number} again so MiraQ can answer its messages.
            </s-paragraph>
          </s-banner>
        )}
        <s-stack direction="inline" gap="small-200" alignItems="center">
          {whatsapp.needs_reconnect ? (
            <s-badge tone="critical">Needs reconnect</s-badge>
          ) : (
            <s-badge tone="success">Connected</s-badge>
          )}
          <s-text type="strong">{whatsapp.number}</s-text>
        </s-stack>
        {whatsapp.name && <s-paragraph color="subdued">{whatsapp.name}</s-paragraph>}
        <s-paragraph>
          Customers who message this number get answers from MiraQ. You can keep
          using the WhatsApp Business app on your phone.
        </s-paragraph>
        {whatsapp.settings && (
          <s-switch
            label="Reply only to messages with text"
            details="Emoji-only messages get no reply."
            checked={whatsapp.settings.text_only}
            disabled={working}
            onChange={(event) =>
              onSaveSettings({ text_only: event.currentTarget.checked })
            }
          />
        )}
        <s-stack direction="inline" gap="small-200">
          <s-button
            variant={whatsapp.needs_reconnect ? "primary" : "secondary"}
            onClick={start}
            disabled={working}
          >
            {whatsapp.needs_reconnect ? "Reconnect" : "Connect a different number"}
          </s-button>
          <s-button
            tone="critical"
            variant="tertiary"
            onClick={onDisconnect}
            disabled={working}
          >
            Disconnect
          </s-button>
        </s-stack>
      </s-section>
    );
  }

  return (
    <s-section>
      <s-paragraph>
        Let MiraQ answer customers who message your store's WhatsApp Business
        number. You'll keep using the WhatsApp Business app on your phone.
      </s-paragraph>
      <s-paragraph color="subdued">You need:</s-paragraph>
      <Requirements />
      <s-paragraph color="subdued">
        You'll log in with Facebook in a small window, then scan a code with the
        WhatsApp Business app.
      </s-paragraph>
      <s-button variant="primary" onClick={start} disabled={working}>
        Connect WhatsApp
      </s-button>
    </s-section>
  );
}
