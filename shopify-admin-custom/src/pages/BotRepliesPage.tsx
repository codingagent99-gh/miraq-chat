import type { Status } from "../types";
import BotRepliesSection from "../sections/BotRepliesSection";

/** The chat's standard messages, in this store's wording. The section draws
 *  the page itself, so its CSV buttons can sit in the page header. */
export default function BotRepliesPage({ status }: { status: Status }) {
  return <BotRepliesSection shop={status.shop} />;
}
