import { useEffect, useState } from "react";
import { ApiError, fetchSupport, saveSupport } from "../api";
import type { Handoff, HandoffSettings } from "../types";
import SaveBar from "../components/SaveBar";
import { useLoadingBar } from "../components/loading";

// Human support: when a shopper asks the chat for a person, the chat replies
// with a WhatsApp click-to-chat link to the number set here
// (handlers/handoff_handler.py). The Shopify counterpart of the WordPress
// plugin's Support tab, with the same checks. Saved through the admin save bar.

type LoadState =
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "ok"; saved: Handoff };

const errorText = (err: unknown) =>
  err instanceof ApiError ? err.message : "MiraQ couldn't be reached. Try again.";

const digits = (value: string) => value.replace(/\D/g, "");

/** Same rule as the backend (handoff_settings.is_valid_phone). */
const phoneProblem = (phone: string) => {
  const d = digits(phone);
  if (d === "") return undefined;
  if (d.length < 8 || d.length > 15 || d.startsWith("0")) {
    return "Country code then number, 8 to 15 digits, no leading zero (e.g. 919876543210).";
  }
  return undefined;
};

const toDraft = (saved: Handoff): HandoffSettings => ({
  enabled: saved.enabled,
  whatsapp_phone: saved.whatsapp_phone,
  prefill: saved.prefill,
});

export default function SupportSection() {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [draft, setDraft] = useState<HandoffSettings | null>(null);
  const [busy, setBusy] = useState(false);
  useLoadingBar(state.kind === "loading");

  const show = (saved: Handoff) => {
    setState({ kind: "ok", saved });
    setDraft(toDraft(saved));
  };

  const load = async () => {
    setState({ kind: "loading" });
    try {
      show(await fetchSupport());
    } catch (err) {
      setState({ kind: "error", message: errorText(err) });
    }
  };

  useEffect(() => {
    void load();
  }, []);

  if (state.kind === "loading") {
    return (
      <s-section>
        <s-text color="subdued">Loading your support settings…</s-text>
      </s-section>
    );
  }

  if (state.kind === "error" || draft === null) {
    return (
      <s-banner tone="critical" heading="Support settings couldn't load">
        <s-paragraph>{state.kind === "error" ? state.message : ""}</s-paragraph>
        <s-button slot="secondary-actions" onClick={() => void load()}>
          Try again
        </s-button>
      </s-banner>
    );
  }

  const { saved } = state;
  const phoneError = phoneProblem(draft.whatsapp_phone);
  const missing = draft.enabled && digits(draft.whatsapp_phone) === "";
  const changed =
    draft.enabled !== saved.enabled ||
    digits(draft.whatsapp_phone) !== saved.whatsapp_phone ||
    draft.prefill.trim() !== saved.prefill;

  const save = async () => {
    setBusy(true);
    try {
      show(
        await saveSupport({
          enabled: draft.enabled,
          whatsapp_phone: digits(draft.whatsapp_phone),
          prefill: draft.prefill.trim(),
        }),
      );
      shopify.toast.show("Support settings saved");
    } catch (err) {
      shopify.toast.show(errorText(err), { isError: true });
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <SaveBar
        id="miraq-support-save"
        dirty={changed}
        saving={busy}
        canSave={phoneError === undefined && !missing}
        onSave={() => void save()}
        onDiscard={() => setDraft(toDraft(saved))}
      />

      <s-section>
        <s-stack gap="base">
          <s-stack direction="inline" gap="small-200" alignItems="center">
            {saved.enabled && saved.link ? (
              <s-badge tone="success">On</s-badge>
            ) : (
              <s-badge>Off</s-badge>
            )}
            <s-text>
              {saved.enabled && saved.link
                ? "Shoppers who ask for a person get your WhatsApp link."
                : "The chat tells shoppers it can't connect them to a person."}
            </s-text>
          </s-stack>

          <s-switch
            label="Let shoppers reach a person on WhatsApp"
            checked={draft.enabled}
            disabled={busy}
            onChange={(event) => {
              const enabled = event.currentTarget.checked;
              setDraft((d) => (d ? { ...d, enabled } : d));
            }}
          />

          <s-text-field
            label="WhatsApp number"
            value={draft.whatsapp_phone}
            maxLength={20}
            placeholder="919876543210"
            error={phoneError ?? (missing ? "Add a WhatsApp number to turn on human support." : undefined)}
            details="Country code then number, no + or leading zero. In a wa.me link, it's the digits after wa.me/."
            onInput={(event) => {
              const whatsapp_phone = event.currentTarget.value;
              setDraft((d) => (d ? { ...d, whatsapp_phone } : d));
            }}
          />

          <s-text-area
            label="Prefilled message (optional)"
            value={draft.prefill}
            rows={3}
            maxLength={saved.prefill_max}
            placeholder="Hi, I need help with an order"
            details={`Typed into the shopper's WhatsApp message box; they can edit it before sending. Up to ${saved.prefill_max} characters.`}
            onInput={(event) => {
              const prefill = event.currentTarget.value;
              setDraft((d) => (d ? { ...d, prefill } : d));
            }}
          />

          {saved.link && !changed && (
            <s-link href={saved.link} target="_blank">
              Open the link shoppers will get
            </s-link>
          )}
        </s-stack>
      </s-section>
    </>
  );
}
