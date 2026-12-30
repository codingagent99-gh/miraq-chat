import { useEffect, useState } from "react";
import type { ReactNode } from "react";
import { ApiError, fetchStoreInfo, saveStoreInfo } from "../api";
import type { Overview, Status, StoreInfo, StoreInfoChoices } from "../types";
import StoreInfoFields from "./StoreInfoFields";

interface Props {
  status: Status;
  working: boolean;
  /** The store already has chats: this finishes the setup, it doesn't start it. */
  running: boolean;
  /** Website chat counts as on (HomePage decides when the theme can't be read). */
  chatOn: boolean;
  knowledge: Overview["knowledge"] | null;
  onRetry: () => void;
  onRefresh: () => void;
}

/** What a store needs before the website chat can answer. Gone once all is done. */
export default function SetupSteps({ status, working, running, chatOn, knowledge, onRetry, onRefresh }: Props) {
  // The step the merchant opened; "auto" opens the first one not done.
  const [picked, setPicked] = useState<number | null | "auto">("auto");
  const steps: { title: string; done: boolean; body: ReactNode }[] = [
    {
      title: "Check store info",
      done: status.store_docs.saved,
      body: (
        <StoreInfoStep
          onSaved={() => {
            setPicked("auto");
            onRefresh();
          }}
        />
      ),
    },
    { title: "Turn on website chat", done: chatOn, body: <ChatStep status={status} /> },
  ];
  const done = steps.filter((s) => s.done).length;
  const next = steps.findIndex((s) => !s.done);
  const open = picked === "auto" ? next : picked;

  return (
    <section className="mq-card" aria-labelledby="mq-setup">
      <div className="mq-setup-head">
        <h2 id="mq-setup">{running ? "Finish setting up MiraQ" : "Get MiraQ live on your store"}</h2>
        <div className="mq-progress">
          <div
            role="progressbar"
            aria-label="Setup progress"
            aria-valuenow={done}
            aria-valuemin={0}
            aria-valuemax={steps.length}
          >
            <div style={{ width: `${(done / steps.length) * 100}%` }} />
          </div>
          <span>
            {done} of {steps.length} done
          </span>
        </div>
      </div>

      <Catalog status={status} working={working} knowledge={knowledge} onRetry={onRetry} />

      {!running && <h3 className="mq-setup-label">Needed to go live</h3>}
      <ol className="mq-steps">
        {steps.map((step, i) => (
          <li key={step.title} className={open === i ? "mq-step-open" : undefined}>
            <button type="button" aria-expanded={open === i} onClick={() => setPicked(open === i ? null : i)}>
              <StepMark done={step.done} />
              {step.title}
            </button>
            {open === i && <div className="mq-step-body">{step.body}</div>}
          </li>
        ))}
      </ol>
    </section>
  );
}

function StepMark({ done }: { done: boolean }) {
  return (
    <svg width="20" height="20" viewBox="0 0 20 20" role="img" aria-label={done ? "Done" : "To do"}>
      {done ? (
        <>
          <circle cx="10" cy="10" r="9" fill="#0f7b4f" />
          <path
            d="M6 10.2l2.7 2.7L14 7.6"
            fill="none"
            stroke="#fff"
            strokeWidth="1.8"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </>
      ) : (
        <circle cx="10" cy="10" r="8.5" fill="none" stroke="#8a8a8a" strokeWidth="1.5" strokeDasharray="3 2.4" />
      )}
    </svg>
  );
}

/** Reading the products runs by itself; this only says how far it is. */
function Catalog({ status, working, knowledge, onRetry }: Pick<Props, "status" | "working" | "knowledge" | "onRetry">) {
  if (status.setup === "failed") {
    return (
      <div className="mq-strip mq-strip-bad">
        <b>Setup didn't finish</b>
        <span>MiraQ couldn't read your products. If it fails again, contact support.</span>
        <s-button onClick={onRetry} disabled={working} loading={working}>
          Try again
        </s-button>
      </div>
    );
  }
  if (status.setup === "indexing") {
    return (
      <div className="mq-strip">
        <s-spinner size="base" accessibilityLabel="Reading your products" />
        <b>Reading your products</b>
        <span>This takes a few minutes, longer for a large store. You can go on with the steps below.</span>
      </div>
    );
  }
  return (
    <div className="mq-strip mq-strip-ok">
      <s-icon type="check" />
      <b>Store read</b>
      {knowledge?.products != null && (
        <span>
          <b>{knowledge.products.toLocaleString()}</b> {knowledge.products === 1 ? "product" : "products"}
        </span>
      )}
    </div>
  );
}

function ChatStep({ status }: { status: Status }) {
  if (status.widget === "on") return <p>The chat button shows on every page of your store.</p>;
  return (
    <>
      {status.widget === "unknown" && (
        <p>MiraQ couldn't check your theme. Open the theme editor to see if the chat is on.</p>
      )}
      <ol>
        <li>
          Click <b>Turn on chat widget</b>. Your theme editor opens with MiraQ switched on.
        </li>
        <li>
          Check the chat in the preview, then click <b>Save</b>.
        </li>
      </ol>
      <s-button variant="primary" href={status.embed_url} target="_top">
        Turn on chat widget
      </s-button>
    </>
  );
}

const errorText = (err: unknown) =>
  err instanceof ApiError ? err.message : "MiraQ couldn't be reached. Try again.";

function StoreInfoStep({ onSaved }: { onSaved: () => void }) {
  const [info, setInfo] = useState<StoreInfo | null>(null);
  const [draft, setDraft] = useState<StoreInfoChoices | null>(null);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  const load = async () => {
    setError("");
    try {
      const loaded = await fetchStoreInfo();
      setInfo(loaded);
      setDraft(loaded.needs_permission ? null : { ...loaded.choices });
    } catch (err) {
      setError(errorText(err));
    }
  };
  useEffect(() => {
    void load();
  }, []);

  const save = async () => {
    if (!draft) return;
    setSaving(true);
    try {
      await saveStoreInfo(draft);
      shopify.toast.show("Store info saved");
      onSaved();
    } catch (err) {
      shopify.toast.show(errorText(err), { isError: true });
    } finally {
      setSaving(false);
    }
  };

  if (error) {
    return (
      <>
        <p>{error}</p>
        <s-button onClick={() => void load()}>Try again</s-button>
      </>
    );
  }
  if (info === null) return <s-spinner size="base" accessibilityLabel="Loading your policies and pages" />;
  if (info.needs_permission || draft === null) {
    return (
      <p>
        MiraQ needs permission to read your store's policies and pages. Reload this page and approve the update
        Shopify shows you.
      </p>
    );
  }
  return (
    <>
      <p>The policy or page MiraQ answers from for each topic. Change any that aren't right, then save.</p>
      <div className="mq-fields">
        <StoreInfoFields
          info={info}
          draft={draft}
          onChange={(kind, value) => setDraft((d) => (d ? { ...d, [kind]: value } : d))}
        />
      </div>
      <s-button variant="primary" onClick={() => void save()} loading={saving} disabled={saving}>
        Save
      </s-button>
    </>
  );
}
