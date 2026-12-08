import { useEffect, useState } from "react";
import { ApiError, fetchStoreInfo, refreshStoreInfo, saveStoreInfo } from "../api";
import type { StoreInfo, StoreInfoChoices, StoreInfoKind, StoreInfoOption } from "../types";
import SaveBar from "../components/SaveBar";
import { useLoadingBar } from "../components/loading";

// Store Info: which Shopify policy or Online Store page MiraQ quotes when a
// shopper asks about shipping, returns, privacy or common questions — the Shopify
// counterpart of the WordPress plugin's Store Info tab
// (store_docs/shopify_fetch.py). Saved through the admin save bar.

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
  useLoadingBar(state.kind === "loading");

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
      <s-section>
        <s-text color="subdued">Loading your policies and pages…</s-text>
      </s-section>
    );
  }

  if (state.kind === "error") {
    return (
      <s-banner tone="critical" heading="Store info couldn't load">
        <s-paragraph>{state.message}</s-paragraph>
        <s-button slot="secondary-actions" onClick={() => void load()}>
          Try again
        </s-button>
      </s-banner>
    );
  }

  const { info } = state;
  if (info.needs_permission || draft === null) {
    return (
      <s-banner tone="warning" heading="Approve MiraQ's updated permissions">
        <s-paragraph>
          MiraQ needs permission to read your store's policies and pages to answer shipping,
          returns and FAQ questions. Reload this page and approve the update Shopify shows you.
        </s-paragraph>
      </s-banner>
    );
  }

  const changed = KINDS.some(({ kind }) => draft[kind] !== info.choices[kind]);
  const visible = (options: StoreInfoOption[], current: string) =>
    options.filter((o) => o.usable || o.value === current);

  // The save bar shows only for the merchant's own edits. Picks MiraQ
  // pre-selected (never saved) are confirmed from the banner instead, so
  // opening the page doesn't block leaving it.
  const dirty = changed;
  const confirmFirst = !info.saved && !changed;

  return (
    <>
      <SaveBar
        id="miraq-store-info-save"
        dirty={dirty}
        saving={busy === "save"}
        canSave={busy === null}
        onSave={() => void run("save", () => saveStoreInfo(draft), "Store info saved")}
        onDiscard={() => setDraft({ ...info.choices })}
      />

      {confirmFirst && (
        <s-banner tone="info" heading="Check the pre-selected policies">
          <s-paragraph>
            MiraQ picked your matching Shopify policies. Change any that aren't right, then save
            so the chat starts answering from them.
          </s-paragraph>
          <s-button
            slot="secondary-actions"
            loading={busy === "save"}
            disabled={busy !== null}
            onClick={() => void run("save", () => saveStoreInfo(draft), "Store info saved")}
          >
            Save picks
          </s-button>
        </s-banner>
      )}

      <s-section>
        <s-stack gap="base">
          {KINDS.map(({ kind, label, policy }) => {
            const current = draft[kind];
            const policies = visible(info.policies, current);
            const pages = visible(info.pages, current);
            const warning = current === info.choices[kind] ? info.warnings[kind] : undefined;
            const preselected =
              !info.saved && policy && current !== "" && current === info.choices[kind];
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
          <s-text color="subdued">
            One policy or page can cover several items, e.g. a single "Shipping & Returns" page.
          </s-text>
        </s-stack>
      </s-section>

      <s-section>
        <s-stack direction="inline" gap="base" alignItems="center" justifyContent="space-between">
          <s-stack gap="small-100">
            <s-text type="strong">Keep answers up to date</s-text>
            <s-text color="subdued">
              {info.checked_at
                ? `Last refreshed ${when.format(new Date(info.checked_at))}. MiraQ also checks once a day.`
                : "MiraQ checks your policies and pages once a day."}
            </s-text>
          </s-stack>
          <s-button
            icon="refresh"
            loading={busy === "refresh"}
            disabled={busy !== null || dirty}
            onClick={() => void run("refresh", refreshStoreInfo, "Store info refreshed")}
          >
            Refresh now
          </s-button>
        </s-stack>
      </s-section>
    </>
  );
}
