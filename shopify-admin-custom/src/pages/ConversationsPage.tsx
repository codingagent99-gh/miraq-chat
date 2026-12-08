import type { Status } from "../types";
import AppPage from "../components/AppPage";
import ConversationsSection from "../sections/ConversationsSection";

/** Chats shoppers had with MiraQ (App Store requirement 5.1.5). Read-only. */
export default function ConversationsPage({ status }: { status: Status }) {
  return (
    <AppPage heading="Conversations" shop={status.shop}>
      <s-text color="subdued">
        Chats shoppers had with MiraQ on your store. Conversations are deleted after 30 days.
      </s-text>
      <ConversationsSection shop={status.shop} />
    </AppPage>
  );
}
