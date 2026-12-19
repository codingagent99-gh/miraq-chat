import type { Status } from "../types";
import AppPage from "../components/AppPage";
import BotRepliesSection from "../sections/BotRepliesSection";

/** The chat's standard messages, in this store's wording. */
export default function BotRepliesPage({ status }: { status: Status }) {
  return (
    <AppPage heading="Bot replies" shop={status.shop}>
      <BotRepliesSection />
    </AppPage>
  );
}
