// @shopify/app-bridge-types 0.7 declares its elements on the global JSX
// namespace; React 19 reads React.JSX. Declare the two this page uses there.
import type { Key } from "react";
import type { SAppNavAttributes, UISaveBarAttributes } from "@shopify/app-bridge-types";

declare module "react" {
  namespace JSX {
    interface IntrinsicElements {
      "s-app-nav": SAppNavAttributes & { key?: Key };
      "ui-save-bar": UISaveBarAttributes & { key?: Key };
    }
  }
}
