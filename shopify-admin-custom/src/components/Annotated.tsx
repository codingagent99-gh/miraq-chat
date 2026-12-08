import type { ReactNode } from "react";

interface Props {
  title: string;
  description: ReactNode;
  children: ReactNode;
}

/**
 * Shopify's settings layout: title and a short description on the left, the
 * card(s) on the right. Stacks into one column on narrow screens.
 */
export default function Annotated({ title, description, children }: Props) {
  return (
    <s-query-container>
      <s-grid gridTemplateColumns="@container (inline-size > 640px) 1fr 2fr, 1fr" gap="large">
        <s-stack gap="small-200">
          <s-heading>{title}</s-heading>
          <s-paragraph color="subdued">{description}</s-paragraph>
        </s-stack>
        <s-stack gap="base">{children}</s-stack>
      </s-grid>
    </s-query-container>
  );
}
