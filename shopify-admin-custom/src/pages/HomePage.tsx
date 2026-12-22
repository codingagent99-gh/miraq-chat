import { Fragment } from "react";
import type { Status } from "../types";
import { PATHS, href } from "../router";
import { type Badge, catalogBadge, instagramBadge, useSupportBadge, websiteBadge } from "../status";
import AppPage from "../components/AppPage";
import StatusBadge from "../components/StatusBadge";
import SetupBanner from "../sections/SetupBanner";

interface Props {
  status: Status;
  working: boolean;
  onRetry: () => void;
}

interface Row {
  icon: "chat" | "social-post" | "phone" | "catalog-product";
  title: string;
  text: string;
  /** undefined while it's still being read. */
  badge: Badge | undefined;
  path: string;
}

/** Home: setup state, every channel's status at a glance, shortcuts. */
export default function HomePage({ status, working, onRetry }: Props) {
  const support = useSupportBadge(status);
  const ig = instagramBadge(status);

  const rows: Row[] = [
    {
      icon: "chat",
      title: "Website chat",
      text:
        status.widget === "on"
          ? "The chat button shows on every page of your store."
          : "Turn on the chat widget so shoppers can see it.",
      badge: websiteBadge(status),
      path: PATHS.website,
    },
  ];
  if (ig) {
    rows.push({
      icon: "social-post",
      title: "Instagram",
      text: status.instagram.available && status.instagram.connected
        ? `Answering messages to ${status.instagram.account}.`
        : "Let MiraQ answer your Instagram messages.",
      badge: ig,
      path: PATHS.instagram,
    });
  }
  if (support !== null) {
    rows.push({
      icon: "phone",
      title: "Human support",
      text: "Send shoppers who ask for a person to your WhatsApp.",
      badge: support,
      path: PATHS.whatsapp,
    });
  }
  rows.push({
    icon: "catalog-product",
    title: "Product catalog",
    text:
      status.setup === "ready"
        ? "Your products are indexed and kept up to date."
        : status.setup === "indexing"
          ? "MiraQ is reading your products."
          : "Setup didn't finish.",
    badge: catalogBadge(status),
    path: PATHS.settings,
  });

  return (
    <AppPage heading="Home" shop={status.shop}>
      <SetupBanner status={status} working={working} onRetry={onRetry} />

      <s-section heading="Status">
        <s-stack gap="small-200">
          {rows.map((row, i) => (
            <Fragment key={row.title}>
              {i > 0 && <s-divider />}
              <s-clickable href={href(row.path)} padding="small-100" borderRadius="base">
                <s-grid gridTemplateColumns="auto 1fr auto auto" gap="base" alignItems="center">
                  <s-icon type={row.icon} />
                  <s-stack gap="small-500">
                    <s-text type="strong">{row.title}</s-text>
                    <s-text color="subdued">{row.text}</s-text>
                  </s-stack>
                  {row.badge ? <StatusBadge badge={row.badge} /> : <s-spinner size="base" accessibilityLabel="Checking" />}
                  <s-icon type="chevron-right" tone="neutral" />
                </s-grid>
              </s-clickable>
            </Fragment>
          ))}
        </s-stack>
      </s-section>

      <s-query-container>
        <s-grid
          gridTemplateColumns={
            status.store_docs.available
              ? "@container (inline-size > 720px) 1fr 1fr 1fr, 1fr"
              : "@container (inline-size > 560px) 1fr 1fr, 1fr"
          }
          gap="base"
        >
          {status.store_docs.available && (
            <Shortcut
              icon="book-open"
              title="Knowledge"
              text="Pick the policies and pages the chat answers from, and upload documents."
              action="Manage knowledge"
              path={PATHS.knowledge}
            />
          )}
          <Shortcut
            icon="chat-referral"
            title="Conversations"
            text="Read what shoppers asked and how MiraQ answered."
            action="View conversations"
            path={PATHS.conversations}
          />
          <Shortcut
            icon="text-block"
            title="Reply text"
            text="Change the wording of the chat's standard messages."
            action="Edit reply text"
            path={PATHS["bot-replies"]}
          />
        </s-grid>
      </s-query-container>

      {status.support.email && (
        <s-stack alignItems="center">
          <s-text color="subdued">
            Need help? Email <s-link href={`mailto:${status.support.email}`}>{status.support.email}</s-link>
          </s-text>
        </s-stack>
      )}
    </AppPage>
  );
}

function Shortcut({
  icon,
  title,
  text,
  action,
  path,
}: {
  icon: "book-open" | "chat-referral" | "text-block";
  title: string;
  text: string;
  action: string;
  path: string;
}) {
  return (
    <s-section>
      <s-stack gap="base">
        <s-stack direction="inline" gap="small-200" alignItems="center">
          <s-icon type={icon} />
          <s-heading>{title}</s-heading>
        </s-stack>
        <s-paragraph color="subdued">{text}</s-paragraph>
        <s-stack direction="inline">
          <s-button href={href(path)}>{action}</s-button>
        </s-stack>
      </s-stack>
    </s-section>
  );
}
