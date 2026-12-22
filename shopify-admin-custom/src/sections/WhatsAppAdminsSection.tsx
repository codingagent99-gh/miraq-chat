import { useEffect, useState } from "react";
import { ApiError, fetchChannelAdmins, removeChannelAdmin } from "../api";
import type { ChannelAdmin } from "../types";

// WhatsApp numbers linked as store admins (channel_admin.py). A number links
// itself: someone sends "admin" to the store's WhatsApp and signs in with
// their Shopify staff login. Here the store sees them and can remove one.

const when = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });

const errorText = (err: unknown) =>
  err instanceof ApiError ? err.message : "Something went wrong. Please try again.";

type State =
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "ok"; admins: ChannelAdmin[] };

export default function WhatsAppAdminsSection() {
  const [state, setState] = useState<State>({ kind: "loading" });
  const [confirming, setConfirming] = useState<string | null>(null);
  const [removing, setRemoving] = useState<string | null>(null);

  const load = async () => {
    setState({ kind: "loading" });
    try {
      const { admins } = await fetchChannelAdmins();
      setState({ kind: "ok", admins });
    } catch (err) {
      setState({ kind: "error", message: errorText(err) });
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const remove = async (id: string) => {
    setRemoving(id);
    try {
      const { admins } = await removeChannelAdmin(id);
      setState({ kind: "ok", admins });
      setConfirming(null);
      shopify.toast.show("Number removed");
    } catch (err) {
      shopify.toast.show(errorText(err), { isError: true });
    } finally {
      setRemoving(null);
    }
  };

  if (state.kind === "loading") {
    return (
      <s-section>
        <s-text color="subdued">Loading…</s-text>
      </s-section>
    );
  }

  if (state.kind === "error") {
    return (
      <s-banner tone="critical" heading="Admins couldn't load">
        <s-paragraph>{state.message}</s-paragraph>
        <s-button slot="secondary-actions" onClick={() => void load()}>
          Try again
        </s-button>
      </s-banner>
    );
  }

  const { admins } = state;
  return (
    <s-section padding={admins.length === 0 ? "base" : "none"}>
      {admins.length === 0 ? (
        <s-empty-state heading="No admin numbers yet">
          <s-paragraph slot="subheading">
            Send &ldquo;admin&rdquo; to your store&rsquo;s WhatsApp number from your phone and sign
            in with your Shopify login.
          </s-paragraph>
        </s-empty-state>
      ) : (
        <s-table>
          <s-table-header-row>
            <s-table-header listSlot="primary">Number</s-table-header>
            <s-table-header listSlot="secondary">Signed in as</s-table-header>
            <s-table-header>Linked</s-table-header>
            <s-table-header listSlot="inline">Remove</s-table-header>
          </s-table-header-row>
          <s-table-body>
            {admins.map((a) => (
              <s-table-row key={a.id}>
                <s-table-cell>
                  <s-stack direction="inline" gap="small-200">
                    <s-text>{a.number}</s-text>
                    {!a.active && <s-badge>Expired</s-badge>}
                  </s-stack>
                </s-table-cell>
                <s-table-cell>{a.name || "—"}</s-table-cell>
                <s-table-cell>{when.format(new Date(a.linked_at))}</s-table-cell>
                <s-table-cell>
                  {confirming === a.id ? (
                    <s-stack direction="inline" gap="small-200">
                      <s-button
                        tone="critical"
                        loading={removing === a.id}
                        onClick={() => void remove(a.id)}
                      >
                        Remove
                      </s-button>
                      <s-button variant="tertiary" onClick={() => setConfirming(null)}>
                        Cancel
                      </s-button>
                    </s-stack>
                  ) : (
                    <s-button variant="tertiary" tone="critical" onClick={() => setConfirming(a.id)}>
                      Remove
                    </s-button>
                  )}
                </s-table-cell>
              </s-table-row>
            ))}
          </s-table-body>
        </s-table>
      )}
    </s-section>
  );
}
