import type { Status } from "../types";
import { PATHS } from "../router";
import { websiteBadge } from "../status";
import AppPage from "../components/AppPage";
import Annotated from "../components/Annotated";
import StatusBadge from "../components/StatusBadge";

/** Website chat: the storefront app embed (App Store requirement 5.1.3). */
export default function WebsiteChatPage({ status }: { status: Status }) {
  const on = status.widget === "on";

  return (
    <AppPage
      heading="Website chat"
      shop={status.shop}
      back={{ label: "Channels", path: PATHS.channels }}
      primaryAction={
        on ? undefined : (
          <s-button slot="primary-action" variant="primary" href={status.embed_url} target="_top">
            Turn on chat widget
          </s-button>
        )
      }
    >
      <Annotated
        title="Chat widget"
        description="The chat button shows in the corner of every page of your online store."
      >
        <s-section>
          <s-stack gap="base">
            <s-stack direction="inline" gap="small-200" alignItems="center">
              <StatusBadge badge={websiteBadge(status)} />
              <s-text>
                {on
                  ? "Shoppers can chat with MiraQ on your store."
                  : status.widget === "off"
                    ? "Shoppers can't see the chat yet."
                    : "MiraQ couldn't check your theme. Open the theme editor to see if it's on."}
              </s-text>
            </s-stack>

            {on ? (
              <s-text color="subdued">
                To turn it off: theme editor → App embeds → switch off MiraQ Shopper Agent → Save.
              </s-text>
            ) : (
              <s-ordered-list>
                <s-list-item>
                  Click <s-text type="strong">Turn on chat widget</s-text>. Your theme editor opens
                  with the MiraQ app embed switched on.
                </s-list-item>
                <s-list-item>
                  Check the widget in the preview, then click <s-text type="strong">Save</s-text>.
                </s-list-item>
                <s-list-item>Open your store and look for the chat button in the corner.</s-list-item>
              </s-ordered-list>
            )}

            <s-stack direction="inline" gap="small-200">
              {on ? (
                <s-button href={status.embed_url} target="_top" icon="theme-edit">
                  Open theme editor
                </s-button>
              ) : (
                <s-button variant="primary" href={status.embed_url} target="_top">
                  Turn on chat widget
                </s-button>
              )}
            </s-stack>
          </s-stack>
        </s-section>
      </Annotated>

      <s-divider />

      <Annotated
        title="Appearance"
        description="Your logo and footer text in the chat window."
      >
        <s-section>
          <s-stack gap="base">
            <s-paragraph>
              Set them in the theme editor, under <s-text type="strong">App embeds → MiraQ Shopper
              Agent</s-text>: <s-text type="strong">Custom widget logo</s-text> and{" "}
              <s-text type="strong">Widget footer text</s-text>.
            </s-paragraph>
            <s-stack direction="inline">
              <s-button href={status.embed_url} target="_top" icon="paint-brush-flat">
                Edit appearance
              </s-button>
            </s-stack>
          </s-stack>
        </s-section>
      </Annotated>
    </AppPage>
  );
}
