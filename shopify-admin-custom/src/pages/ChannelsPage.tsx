import type { Status } from "../types";
import { PATHS, href } from "../router";
import {
  type Badge,
  instagramBadge,
  useSupportBadge,
  websiteBadge,
  whatsappBadge,
} from "../status";
import AppPage from "../components/AppPage";
import StatusBadge from "../components/StatusBadge";

interface CardProps {
  icon: "chat" | "social-post" | "phone";
  title: string;
  text: string;
  badge: Badge | undefined;
  action: string;
  path: string;
}

function ChannelCard({ icon, title, text, badge, action, path }: CardProps) {
  return (
    <s-section>
      <s-stack gap="base">
        <s-stack direction="inline" gap="base" alignItems="center" justifyContent="space-between">
          <s-stack direction="inline" gap="small-200" alignItems="center">
            <s-icon type={icon} />
            <s-heading>{title}</s-heading>
          </s-stack>
          {badge ? <StatusBadge badge={badge} /> : <s-spinner size="base" accessibilityLabel="Checking" />}
        </s-stack>
        <s-paragraph color="subdued">{text}</s-paragraph>
        <s-stack direction="inline">
          <s-button href={href(path)}>{action}</s-button>
        </s-stack>
      </s-stack>
    </s-section>
  );
}

/** Every place MiraQ talks to shoppers, as cards with their status. */
export default function ChannelsPage({ status }: { status: Status }) {
  const support = useSupportBadge(status);
  const ig = instagramBadge(status);
  const igConnected = status.instagram.available && status.instagram.connected;
  const wa = whatsappBadge(status);
  const waConnected = status.whatsapp.available && status.whatsapp.connected;

  return (
    <AppPage heading="Channels" shop={status.shop}>
      <s-query-container>
        <s-grid gridTemplateColumns="@container (inline-size > 560px) 1fr 1fr, 1fr" gap="base">
          <ChannelCard
            icon="chat"
            title="Website chat"
            text="The chat button on your online store. Shoppers search products, track orders and get answers."
            badge={websiteBadge(status)}
            action={status.widget === "on" ? "Manage" : "Set up"}
            path={PATHS.website}
          />
          {ig && (
            <ChannelCard
              icon="social-post"
              title="Instagram"
              text="MiraQ answers direct messages to your Instagram Business or Creator account."
              badge={ig}
              action={igConnected ? "Manage" : "Connect"}
              path={PATHS.instagram}
            />
          )}
          {wa && (
            <ChannelCard
              icon="chat"
              title="WhatsApp"
              text="MiraQ answers customers who message your WhatsApp Business number."
              badge={wa}
              action={waConnected ? "Manage" : "Connect"}
              path={PATHS["whatsapp-chat"]}
            />
          )}
          {support !== null && (
            <ChannelCard
              icon="phone"
              title="Human support"
              text="When a shopper asks for a person, the chat sends them to your WhatsApp."
              badge={support}
              action="Manage"
              path={PATHS.whatsapp}
            />
          )}
        </s-grid>
      </s-query-container>
    </AppPage>
  );
}
