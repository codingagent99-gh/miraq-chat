import type { Status } from "../types";
import { catalogBadge } from "../status";
import AppPage from "../components/AppPage";
import Annotated from "../components/Annotated";
import StatusBadge from "../components/StatusBadge";

interface Props {
  status: Status;
  working: boolean;
  onRetry: () => void;
}

export default function SettingsPage({ status, working, onRetry }: Props) {
  const { support } = status;
  const hasHelp = Boolean(support.email || support.url || support.privacy_url);

  return (
    <AppPage heading="Settings" shop={status.shop}>
      <Annotated
        title="Store"
        description="The store MiraQ is set up for, and its product catalog."
      >
        <s-section>
          <s-stack gap="base">
            <s-stack gap="small-100">
              <s-text color="subdued">Store</s-text>
              <s-text type="strong">{status.shop}</s-text>
            </s-stack>
            <s-divider />
            <s-stack direction="inline" gap="base" alignItems="center" justifyContent="space-between">
              <s-stack gap="small-100">
                <s-text color="subdued">Product catalog</s-text>
                <s-stack direction="inline" gap="small-200" alignItems="center">
                  <StatusBadge badge={catalogBadge(status)} />
                  <s-text>
                    {status.setup === "ready"
                      ? "Indexed. MiraQ keeps it up to date when you edit products."
                      : status.setup === "indexing"
                        ? "Indexing. This page updates by itself."
                        : "Setup didn't finish."}
                  </s-text>
                </s-stack>
              </s-stack>
              {status.setup === "failed" && (
                <s-button onClick={onRetry} disabled={working} loading={working}>
                  Retry setup
                </s-button>
              )}
            </s-stack>
          </s-stack>
        </s-section>
      </Annotated>

      {hasHelp && (
        <>
          <s-divider />
          <Annotated title="Help" description="Questions about MiraQ, or something not working?">
            <s-section>
              <s-stack gap="small-200">
                {support.email && (
                  <s-stack direction="inline" gap="small-200" alignItems="center">
                    <s-icon type="email" />
                    <s-link href={`mailto:${support.email}`}>{support.email}</s-link>
                  </s-stack>
                )}
                {support.url && (
                  <s-stack direction="inline" gap="small-200" alignItems="center">
                    <s-icon type="question-circle" />
                    <s-link href={support.url} target="_blank">
                      Help center
                    </s-link>
                  </s-stack>
                )}
                {support.privacy_url && (
                  <s-stack direction="inline" gap="small-200" alignItems="center">
                    <s-icon type="lock" />
                    <s-link href={support.privacy_url} target="_blank">
                      Privacy policy
                    </s-link>
                  </s-stack>
                )}
              </s-stack>
            </s-section>
          </Annotated>
        </>
      )}
    </AppPage>
  );
}
