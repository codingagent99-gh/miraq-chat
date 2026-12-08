import type { Status } from "../types";
import AppPage from "../components/AppPage";
import Annotated from "../components/Annotated";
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
      <Annotated
        title="Store info"
        description="The policy or page MiraQ quotes, with a link, when shoppers ask about shipping, returns, your FAQ or privacy. If nothing is picked, the chat says it doesn't have that information."
      >
        <StoreInfoSection />
      </Annotated>

      <s-divider />

      <Annotated
        title="Documents"
        description="Word documents (.docx) the chat answers from, such as warranty terms, a care guide or installation notes."
      >
        <DocumentsSection />
      </Annotated>
    </AppPage>
  );
}
