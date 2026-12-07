import { useEffect, useState } from "react";
import { ApiError, fetchStoreInfo, refreshStoreInfo, saveStoreInfo } from "../api";
import type { StoreInfo, StoreInfoChoices, StoreInfoKind, StoreInfoOption } from "../types";

// Store Info: which Shopify policy or Online Store page MiraQ quotes when a
// shopper asks about shipping, returns, privacy or common questions — the Shopify
// counterpart of the WordPress plugin's Store Info tab
// (store_docs/shopify_fetch.py). Custom-distribution apps only.

const KINDS: { kind: StoreInfoKind; label: string; policy: string }[] = [
  { kind: "shipping", label: "Shipping", policy: "Shipping policy" },
  { kind: "returns", label: "Returns & Refunds", policy: "Refund policy" },
  { kind: "faq", label: "FAQ", policy: "" },
  { kind: "privacy", label: "Privacy policy", policy: "Privacy policy" },
];

const when = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

type LoadState =
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "ok"; info: StoreInfo };

const errorText = (err: unknown) =>
  err instanceof ApiError ? err.message : "MiraQ couldn't be reached. Try again.";

export default function StoreInfoSection() {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [draft, setDraft] = useState<StoreInfoChoices | null>(null);
  const [busy, setBusy] = useState<"save" | "refresh" | null>(null);

  const show = (info: StoreInfo) => {
    setState({ kind: "ok", info });
    setDraft(info.needs_permission ? null : { ...info.choices });
  };

  const load = async () => {
    setState({ kind: "loading" });
    try {
      show(await fetchStoreInfo());
    } catch (err) {
      setState({ kind: "error", message: errorText(err) });
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const run = async (which: "save" | "refresh", action: () => Promise<StoreInfo>, done: string) => {
    setBusy(which);
    try {
      show(await action());
      shopify.toast.show(done);
    } catch (err) {
      shopify.toast.show(errorText(err), { isError: true });
    } finally {
      setBusy(null);
    }
  };

  if (state.kind === "loading") {
    return (
      <s-section heading="Store info">
        <s-stack direction="inline" gap="base" alignItems="center">
          <s-spinner accessibilityLabel="Loading store info" />
          <s-text>Loading your policies and pages…</s-text>
        </s-stack>
      </s-section>
    );
  }

  if (state.kind === "error") {
    return (
      <s-section heading="Store info">
        <s-banner tone="critical" heading="Store info couldn't load">
          <s-paragraph>{state.message}</s-paragraph>
          <s-button slot="secondary-actions" onClick={() => void load()}>
            Try again
          </s-button>
        </s-banner>
      </s-section>
    );
  }

  const { info } = state;
  if (info.needs_permission || draft === null) {
    return (
      <s-section heading="Store info">
        <s-banner tone="warning" heading="Approve MiraQ's updated permissions">
          <s-paragraph>
            MiraQ needs permission to read your store's policies and pages so the chat can answer
            shipping, returns and FAQ questions. Reload this page and approve the update Shopify
            shows you.
          </s-paragraph>
        </s-banner>
      </s-section>
    );
  }

  const changed = KINDS.some(({ kind }) => draft[kind] !== info.choices[kind]);
  const visible = (options: StoreInfoOption[], current: string) =>
    options.filter((o) => o.usable || o.value === current);

  return (
    <s-section heading="Store info">
      <s-paragraph color="subdued">
        Pick the policy or page that holds your shipping details, returns and refunds policy, FAQ
        and privacy policy. When a shopper asks about these, the chat answers by quoting the matching part, with a
        link to the page. If nothing is picked, the chat says it doesn't have that information.
        The chat starts answering from them as soon as you save.
      </s-paragraph>

      {KINDS.map(({ kind, label, policy }) => {
        const current = draft[kind];
        const policies = visible(info.policies, current);
        const pages = visible(info.pages, current);
        const warning = current === info.choices[kind] ? info.warnings[kind] : undefined;
        const preselected = !info.saved && policy && current !== "" && current === info.choices[kind];
        return (
          <s-select
            key={kind}
            label={label}
            value={current}
            error={warning}
            details={preselected ? `Pre-selected: your Shopify ${policy}.` : undefined}
            onChange={(event) => {
              const value = event.currentTarget.value;
              setDraft((d) => (d ? { ...d, [kind]: value } : d));
            }}
          >
            <s-option value="">— None —</s-option>
            {policies.length > 0 && (
              <s-option-group label="Shopify policies">
                {policies.map((o) => (
                  <s-option key={o.value} value={o.value}>
                    {o.label}
                  </s-option>
                ))}
              </s-option-group>
            )}
            {pages.length > 0 && (
              <s-option-group label="Pages">
                {pages.map((o) => (
                  <s-option key={o.value} value={o.value}>
                    {o.label}
                  </s-option>
                ))}
              </s-option-group>
            )}
          </s-select>
        );
      })}

      <s-paragraph color="subdued">
        You can pick the same policy or page for more than one item, e.g. a single "Shipping &
        Returns" page.
      </s-paragraph>

      <s-stack direction="inline" gap="small-200" alignItems="center">
        <s-button
          variant="primary"
          loading={busy === "save"}
          disabled={busy !== null || (info.saved && !changed)}
          onClick={() => void run("save", () => saveStoreInfo(draft), "Store info saved")}
        >
          Save
        </s-button>
        <s-button
          loading={busy === "refresh"}
          disabled={busy !== null || changed}
          onClick={() => void run("refresh", refreshStoreInfo, "Store info refreshed")}
        >
          Refresh
        </s-button>
        {info.checked_at && (
          <s-text color="subdued">Last refreshed {when.format(new Date(info.checked_at))}</s-text>
        )}
      </s-stack>
      <s-paragraph color="subdued">
        Edited one of these policies or pages in Shopify? Click Refresh so the chat uses the new
        text. MiraQ also checks for changes once a day.
      </s-paragraph>
    </s-section>
  );
}
