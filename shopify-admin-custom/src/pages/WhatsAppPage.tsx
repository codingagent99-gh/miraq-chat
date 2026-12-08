import type { Status } from "../types";
import { PATHS } from "../router";
import AppPage from "../components/AppPage";
import Annotated from "../components/Annotated";
import SupportSection from "../sections/SupportSection";

export default function WhatsAppPage({ status }: { status: Status }) {
  const back = { label: "Channels", path: PATHS.channels };

  if (!status.handoff.available) {
    return (
      <AppPage heading="Human support" shop={status.shop} back={back}>
        <s-section>
          <s-empty-state heading="Human support isn't available for your store yet">
            <s-paragraph slot="subheading">Contact MiraQ support to turn it on.</s-paragraph>
          </s-empty-state>
        </s-section>
      </AppPage>
    );
  }

  return (
    <AppPage heading="Human support" shop={status.shop} back={back}>
      <Annotated
        title="WhatsApp handoff"
        description="When a shopper asks to talk to a person, the chat replies with a link that opens WhatsApp with your number. The shopper sends the first message and your team replies there."
      >
        <SupportSection />
      </Annotated>
    </AppPage>
  );
}
