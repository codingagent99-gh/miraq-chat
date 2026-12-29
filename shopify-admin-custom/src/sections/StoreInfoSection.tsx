import { useEffect, useState } from "react";
import { ApiError, fetchStoreInfo, refreshStoreInfo, saveStoreInfo } from "../api";
import type { StoreInfo, StoreInfoChoices } from "../types";
import SaveBar from "../components/SaveBar";
import { useLoadingBar } from "../components/loading";
import StoreInfoFields, { storeInfoChanged } from "./StoreInfoFields";

// Store Info: which Shopify policy or Online Store page MiraQ quotes when a
// shopper asks about shipping, returns, privacy or common questions — the Shopify
// counterpart of the WordPress plugin's Store Info tab
// (store_docs/shopify_fetch.py). Saved through the admin save bar.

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

  const info = state.kind === "ok" && !state.info.needs_permission ? state.info : null;
  // The save bar shows only for the merchant's own edits. Picks MiraQ
  // pre-selected (never saved) are confirmed from the strip instead, so
  // opening the page doesn't block leaving it.
  const dirty = info !== null && draft !== null && storeInfoChanged(info, draft);

  return (
    <section className="mq-card" aria-labelledby="mq-store-info">
      <SaveBar
        id="miraq-store-info-save"
        dirty={dirty}
        saving={busy === "save"}
        canSave={busy === null}
        onSave={() => draft && void run("save", () => saveStoreInfo(draft), "Store info saved")}
        onDiscard={() => info && setDraft({ ...info.choices })}
      />

      <div className="mq-card-head">
        <div>
          <h2 id="mq-store-info">Store info</h2>
          <p>
            The policy or page MiraQ quotes, with a link, for each topic. If nothing is picked, the chat says it
            doesn't have that information.
          </p>
        </div>
        {info && (
          <s-button
            icon="refresh"
            loading={busy === "refresh"}
            disabled={busy !== null || dirty}
            onClick={() => void run("refresh", refreshStoreInfo, "Store info refreshed")}
          >
            Refresh now
          </s-button>
        )}
      </div>

      {state.kind === "loading" && <div className="mq-skeleton mq-skeleton-card" role="status" aria-label="Loading" />}
      {state.kind === "error" && (
        <div className="mq-card-body">
          <s-banner tone="critical" heading="Store info couldn't load">
            <s-paragraph>{state.message}</s-paragraph>
            <s-button slot="secondary-actions" onClick={() => void load()}>
              Try again
            </s-button>
          </s-banner>
        </div>
      )}
      {state.kind === "ok" && state.info.needs_permission && (
        <div className="mq-card-body">
          <s-banner tone="warning" heading="Approve MiraQ's updated permissions">
            <s-paragraph>
              MiraQ needs permission to read your store's policies and pages to answer shipping, returns and FAQ
              questions. Reload this page and approve the update Shopify shows you.
            </s-paragraph>
          </s-banner>
        </div>
      )}

      {info && draft && (
        <>
          {!info.saved && !dirty && (
            <div className="mq-strip mq-strip-info">
              <b>Check the pre-selected policies</b>
              <span>Change any that aren't right, then save so the chat starts answering from them.</span>
              <s-button
                loading={busy === "save"}
                disabled={busy !== null}
                onClick={() => void run("save", () => saveStoreInfo(draft), "Store info saved")}
              >
                Save picks
              </s-button>
            </div>
          )}
          <div className="mq-card-body">
            <div className="mq-fields">
              <StoreInfoFields
                info={info}
                draft={draft}
                onChange={(kind, value) => setDraft((d) => (d ? { ...d, [kind]: value } : d))}
              />
            </div>
            <p>One policy or page can cover several topics, e.g. a single "Shipping & Returns" page.</p>
          </div>
          <div className="mq-card-foot">
            {info.checked_at
              ? `Last refreshed ${when.format(new Date(info.checked_at))}. MiraQ also checks once a day.`
              : "MiraQ checks your policies and pages once a day."}
          </div>
        </>
      )}
    </section>
  );
}
