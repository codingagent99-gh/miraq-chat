import { useEffect } from "react";

// The thin loading bar at the top of Shopify admin, shared by every section:
// it stays on while any of them is loading.
let active = 0;

export function useLoadingBar(on: boolean): void {
  useEffect(() => {
    if (!on || typeof shopify === "undefined") return;
    active += 1;
    shopify.loading(true);
    return () => {
      active -= 1;
      if (active === 0) shopify.loading(false);
    };
  }, [on]);
}
