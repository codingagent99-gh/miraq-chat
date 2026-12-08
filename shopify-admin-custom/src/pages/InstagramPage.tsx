import type { InstagramSettings, Status } from "../types";
import { PATHS } from "../router";
import AppPage from "../components/AppPage";
import Annotated from "../components/Annotated";
import InstagramSection from "../sections/InstagramSection";

interface Props {
  status: Status;
  working: boolean;
  onDisconnect: () => void;
  onSaveSettings: (changes: Partial<InstagramSettings>) => void;
  onStatus: (status: Status) => void;
  onRefresh: () => void;
}

export default function InstagramPage({ status, ...actions }: Props) {
  const back = { label: "Channels", path: PATHS.channels };

  if (!status.instagram.available) {
    return (
      <AppPage heading="Instagram" shop={status.shop} back={back}>
        <s-section>
          <s-empty-state heading="Instagram isn't available for your store yet">
            <s-paragraph slot="subheading">Contact MiraQ support to turn it on.</s-paragraph>
          </s-empty-state>
        </s-section>
      </AppPage>
    );
  }

  return (
    <AppPage heading="Instagram" shop={status.shop} back={back}>
      <Annotated
        title="Account"
        description="MiraQ answers direct messages to your Instagram Business or Creator account, the same way it answers on your store."
      >
        <InstagramSection instagram={status.instagram} {...actions} />
      </Annotated>
    </AppPage>
  );
}
