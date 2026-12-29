import type { Status } from "../types";
import AppPage from "../components/AppPage";
import StoreInfoSection from "../sections/StoreInfoSection";
import DocumentsSection from "../sections/DocumentsSection";

/** What the chat answers from besides the catalog: policies, pages, documents. */
export default function KnowledgePage({ status }: { status: Status }) {
  if (!status.store_docs.available) {
    return (
      <AppPage heading="Knowledge" shop={status.shop}>
        <s-section>
          <s-empty-state heading="Knowledge isn't available for your store yet">
            <s-paragraph slot="subheading">Contact MiraQ support to turn it on.</s-paragraph>
          </s-empty-state>
        </s-section>
      </AppPage>
    );
  }

  return (
    <AppPage heading="Knowledge" shop={status.shop}>
      <div className="mq mq-home">
        <StoreInfoSection />
        <DocumentsSection />
      </div>
    </AppPage>
  );
}
