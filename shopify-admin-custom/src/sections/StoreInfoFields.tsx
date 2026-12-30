import type { StoreInfo, StoreInfoChoices, StoreInfoKind, StoreInfoOption } from "../types";

// The four Store Info picks, shown on the Knowledge page (StoreInfoSection)
// and in the setup steps on Home (SetupSteps).

const KINDS: { kind: StoreInfoKind; label: string; policy: string }[] = [
  { kind: "shipping", label: "Shipping", policy: "Shipping policy" },
  { kind: "returns", label: "Returns & Refunds", policy: "Refund policy" },
  { kind: "faq", label: "FAQ", policy: "" },
  { kind: "privacy", label: "Privacy policy", policy: "Privacy policy" },
];

export type LoadedStoreInfo = Extract<StoreInfo, { needs_permission: false }>;

export const storeInfoChanged = (info: LoadedStoreInfo, draft: StoreInfoChoices) =>
  KINDS.some(({ kind }) => draft[kind] !== info.choices[kind]);

interface Props {
  info: LoadedStoreInfo;
  draft: StoreInfoChoices;
  onChange: (kind: StoreInfoKind, value: string) => void;
}

export default function StoreInfoFields({ info, draft, onChange }: Props) {
  const visible = (options: StoreInfoOption[], current: string) =>
    options.filter((o) => o.usable || o.value === current);

  return (
    <>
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
            onChange={(event) => onChange(kind, event.currentTarget.value)}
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
    </>
  );
}
