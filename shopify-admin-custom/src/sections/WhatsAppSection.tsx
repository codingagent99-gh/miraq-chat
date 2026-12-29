import { startWhatsApp } from "../api";
import { useConnect } from "../components/connect";
import type { WhatsAppSettings, WhatsAppStatus } from "../types";

interface Props {
  whatsapp: Extract<WhatsAppStatus, { available: true }>;
  working: boolean;
  onDisconnect: () => void;
  onSaveSettings: (changes: Partial<WhatsAppSettings>) => void;
  /** Reload the status (while and after the pop-up is open). */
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
 * Connect / disconnect the store's WhatsApp number. The signup can't run
 * inside the admin, so it opens in a pop-up (components/connect.ts), which also
 * tells the merchant when it didn't work.
 */
export default function WhatsAppSection({
  whatsapp,
  working,
  onDisconnect,
  onSaveSettings,
  onRefresh,
}: Props) {
  const { phase, start, stop } = useConnect({
    name: "WhatsApp",
    getUrl: startWhatsApp,
    account: whatsapp.connected && !whatsapp.needs_reconnect ? whatsapp.number : null,
    onRefresh,
  });

  if (phase.kind !== "idle") {
    return (
      <s-section>
        <s-stack direction="inline" gap="small-200" alignItems="center">
          <s-spinner accessibilityLabel="Waiting for WhatsApp" />
          <s-text>Finish connecting in the WhatsApp window.</s-text>
        </s-stack>
        {phase.kind === "waiting" && phase.blocked && (
          <s-paragraph>
            Your browser blocked the window.{" "}
            <s-link href={phase.url} target="_blank">
              Open the WhatsApp setup
            </s-link>{" "}
            instead; this page updates when you're done.
          </s-paragraph>
        )}
        <s-button variant="tertiary" onClick={stop}>
          Cancel
        </s-button>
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
