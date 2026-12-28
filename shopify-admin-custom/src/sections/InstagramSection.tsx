import { startInstagram } from "../api";
import { useConnect } from "../components/connect";
import type { InstagramSettings, InstagramStatus } from "../types";

interface Props {
  instagram: Extract<InstagramStatus, { available: true }>;
  working: boolean;
  onDisconnect: () => void;
  /** Save Instagram switches (AI replies, text only). */
  onSaveSettings: (changes: Partial<InstagramSettings>) => void;
  /** Reload the status (while and after the pop-up is open). */
  onRefresh: () => void;
}

function Requirements() {
  return (
    <s-unordered-list>
      <s-list-item>An Instagram Business or Creator account</s-list-item>
      <s-list-item>
        "Allow access to messages" switched on in Instagram (Settings → Messages
        and story replies → Message controls → Connected tools)
      </s-list-item>
    </s-unordered-list>
  );
}

/**
 * Connect / disconnect the store's Instagram account. The login can't run
 * inside the admin, so it opens in a pop-up (components/connect.ts), which also
 * tells the merchant when it didn't work.
 */
export default function InstagramSection({
  instagram,
  working,
  onDisconnect,
  onSaveSettings,
  onRefresh,
}: Props) {
  const { phase, start, stop } = useConnect({
    name: "Instagram",
    getUrl: startInstagram,
    account: instagram.connected && !instagram.needs_reconnect ? instagram.account : null,
    onRefresh,
  });

  if (phase.kind !== "idle") {
    return (
      <s-section>
        <s-stack direction="inline" gap="small-200" alignItems="center">
          <s-spinner accessibilityLabel="Waiting for Instagram" />
          <s-text>Finish connecting in the Instagram window.</s-text>
        </s-stack>
        {phase.kind === "waiting" && phase.blocked && (
          <s-paragraph>
            Your browser blocked the window.{" "}
            <s-link href={phase.url} target="_blank">
              Open the Instagram login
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

  if (instagram.connected) {
    const { settings } = instagram;
    return (
      <s-section>
        {instagram.needs_reconnect && (
          <s-banner
            tone="critical"
            heading="MiraQ can't reply on Instagram right now"
          >
            <s-paragraph>
              Connect {instagram.account} again so MiraQ can answer its
              messages.
            </s-paragraph>
          </s-banner>
        )}
        <s-stack direction="inline" gap="small-200" alignItems="center">
          {instagram.needs_reconnect ? (
            <s-badge tone="critical">Needs reconnect</s-badge>
          ) : settings.ai_replies ? (
            <s-badge tone="success">Connected</s-badge>
          ) : (
            <s-badge tone="warning">Paused</s-badge>
          )}
          <s-text type="strong">{instagram.account}</s-text>
        </s-stack>
        {instagram.connected_by && (
          <s-paragraph color="subdued">Connected by {instagram.connected_by}</s-paragraph>
        )}
        <s-paragraph>
          {settings.ai_replies
            ? "Customers who message this account get answers from MiraQ."
            : "MiraQ is paused on Instagram. Reply to customers in the Instagram app."}
        </s-paragraph>
        <s-switch
          label="Reply with AI on Instagram"
          details="Turn off to pause MiraQ on this account."
          checked={settings.ai_replies}
          disabled={working}
          onChange={(event) =>
            onSaveSettings({ ai_replies: event.currentTarget.checked })
          }
        />
        <s-switch
          label="Reply only to messages with text"
          details="Emoji-only messages get no reply."
          checked={settings.text_only}
          disabled={working}
          onChange={(event) =>
            onSaveSettings({ text_only: event.currentTarget.checked })
          }
        />
        <s-stack direction="inline" gap="small-200">
          <s-button
            variant={instagram.needs_reconnect ? "primary" : "secondary"}
            onClick={start}
            disabled={working}
          >
            {instagram.needs_reconnect
              ? "Reconnect"
              : "Connect a different account"}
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
        Let MiraQ answer customers who message your store on Instagram.
      </s-paragraph>
      <s-paragraph color="subdued">You need:</s-paragraph>
      <Requirements />
      <s-paragraph color="subdued">
        You'll log in with Instagram in a small window.
      </s-paragraph>
      <s-button variant="primary" onClick={start} disabled={working}>
        Connect Instagram
      </s-button>
    </s-section>
  );
}
