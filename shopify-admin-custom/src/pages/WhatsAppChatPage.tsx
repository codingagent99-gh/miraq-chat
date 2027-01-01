import type { Status, WhatsAppSettings } from "../types";
import { PATHS } from "../router";
import AppPage from "../components/AppPage";
import Annotated from "../components/Annotated";
import WhatsAppSection from "../sections/WhatsAppSection";
import WhatsAppAdminsSection from "../sections/WhatsAppAdminsSection";

interface Props {
  status: Status;
  working: boolean;
  onDisconnect: () => void;
  onSaveSettings: (changes: Partial<WhatsAppSettings>) => void;
  onRefresh: () => void;
}

/** MiraQ answering on the store's WhatsApp number (Embedded Signup).
 *  Not the "Human support" page, which hands shoppers over to WhatsApp. */
export default function WhatsAppChatPage({ status, ...actions }: Props) {
  const back = { label: "Channels", path: PATHS.channels };

  if (!status.whatsapp.available) {
    return (
      <AppPage heading="WhatsApp" shop={status.shop} back={back}>
        <s-section>
          <s-empty-state heading="WhatsApp isn't available for your store yet">
            <s-paragraph slot="subheading">Contact MiraQ support to turn it on.</s-paragraph>
          </s-empty-state>
        </s-section>
      </AppPage>
    );
  }

  return (
    <AppPage heading="WhatsApp" shop={status.shop} back={back}>
      <Annotated
        title="Number"
        description="MiraQ answers customers who message your WhatsApp Business number, the same way it answers on your store."
      >
        <WhatsAppSection whatsapp={status.whatsapp} {...actions} />
      </Annotated>
      {status.whatsapp.connected && status.replies.available && (
        <Annotated
          title="Admins"
          description="Numbers that can export and import the reply text from WhatsApp."
        >
          <WhatsAppAdminsSection />
        </Annotated>
      )}
    </AppPage>
  );
}
