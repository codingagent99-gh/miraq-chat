import type { ReactNode } from "react";
import { href } from "../router";

interface Props {
  heading: string;
  /** The store's myshopify domain, for the Test chat button. */
  shop: string;
  /** Breadcrumb back to a parent page (e.g. Channels). */
  back?: { label: string; path: string };
  /** An element with slot="primary-action", if the page has one. */
  primaryAction?: ReactNode;
  /** More buttons with slot="secondary-actions", shown before Test chat. */
  secondaryActions?: ReactNode;
  children: ReactNode;
}

/** Every page: heading, optional breadcrumb, and Test chat in the header. */
export default function AppPage({ heading, shop, back, primaryAction, secondaryActions, children }: Props) {
  return (
    <s-page heading={heading}>
      {back && (
        <s-link slot="breadcrumb-actions" href={href(back.path)}>
          {back.label}
        </s-link>
      )}
      {primaryAction}
      {secondaryActions}
      <s-button slot="secondary-actions" href={`https://${shop}`} target="_blank" icon="external">
        Test chat
      </s-button>
      <s-stack gap="large">{children}</s-stack>
    </s-page>
  );
}
