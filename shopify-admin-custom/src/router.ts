import { useEffect, useState } from "react";

// Path routing under the app URL. The page is served at <prefix>/shopify/app
// (the prefix is whatever the reverse proxy adds, e.g. /chatbot-shopify-multi/api),
// and each page is a path below it: /shopify/app/channels, /shopify/app/knowledge…
//
// Navigation comes from three places, all handled here:
//   - the App Bridge nav menu (s-app-nav): App Bridge changes the URL itself;
//   - links and buttons on our pages: caught by the click listener below;
//   - the browser's back/forward buttons: popstate.
// history.pushState/replaceState are wrapped so any URL change re-renders.

const match = window.location.pathname.match(/^(.*?\/shopify\/app)(?:\/.*)?$/);

/** "<prefix>/shopify/app" — the app's home page path. */
export const BASE = match ? match[1] : window.location.pathname.replace(/\/+$/, "");

/** "<prefix>/shopify/" — the backend's admin API sits under it (admin/status…). */
export const API_ROOT = BASE.replace(/app$/, "");

export type Route =
  | { page: "home" }
  | { page: "channels" }
  | { page: "website" }
  | { page: "instagram" }
  | { page: "whatsapp" }
  | { page: "whatsapp-chat" }
  | { page: "knowledge" }
  | { page: "bot-replies" }
  | { page: "conversations" }
  | { page: "settings" }
  | { page: "not-found" };

export const PATHS = {
  home: "/",
  channels: "/channels",
  website: "/channels/website",
  instagram: "/channels/instagram",
  whatsapp: "/channels/whatsapp",
  "whatsapp-chat": "/channels/whatsapp-chat",
  knowledge: "/knowledge",
  "bot-replies": "/bot-replies",
  conversations: "/conversations",
  settings: "/settings",
} as const;

/** The path below BASE, without a trailing slash; "/" for home. */
function currentPath(): string {
  const { pathname } = window.location;
  if (!pathname.startsWith(BASE)) return "/";
  const rest = pathname.slice(BASE.length).replace(/\/+$/, "");
  return rest === "" ? "/" : rest;
}

function parse(path: string): Route {
  for (const [page, p] of Object.entries(PATHS)) {
    if (p === path) return { page } as Route;
  }
  return { page: "not-found" };
}

/** Full href for an in-app path. Keeps the query (shop, host…) so a reload
 *  still tells the backend which store and app opened the page. */
export function href(path: string): string {
  return BASE + (path === "/" ? "" : path) + window.location.search;
}

/** Nav menu hrefs: an absolute path on the app's origin, without the query. */
export function navHref(path: string): string {
  return BASE + (path === "/" ? "" : path);
}

const CHANGE = "miraq:locationchange";

for (const method of ["pushState", "replaceState"] as const) {
  const original = window.history[method];
  window.history[method] = function (...args: Parameters<History["pushState"]>) {
    original.apply(window.history, args);
    window.dispatchEvent(new Event(CHANGE));
  };
}
window.addEventListener("popstate", () => window.dispatchEvent(new Event(CHANGE)));

/** Go to an in-app path. Asks about unsaved changes first (save bar).
 *  hash: "#<conversation id>" opens that chat (ConversationsSection). */
export async function navigate(path: string, hash = ""): Promise<void> {
  if (typeof shopify !== "undefined") await shopify.saveBar.leaveConfirmation();
  window.history.pushState(null, "", href(path) + hash);
  window.scrollTo(0, 0);
}

/** In-app links: clicks on an element whose href is under BASE (s-link,
 *  s-button, s-clickable — the href sits on the host element) are routed here
 *  instead of reloading the page. New-tab clicks and target=_blank are left alone. */
document.addEventListener(
  "click",
  (event) => {
    if (event.defaultPrevented || event.button !== 0) return;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    for (const node of event.composedPath()) {
      if (!(node instanceof Element)) continue;
      const raw = node.getAttribute("href");
      if (raw === null) continue;
      const target = node.getAttribute("target");
      if (target && target !== "_self") return;
      const url = new URL(raw, window.location.href);
      if (url.origin !== window.location.origin) return;
      if (url.pathname !== BASE && !url.pathname.startsWith(BASE + "/")) return;
      event.preventDefault();
      const path = url.pathname.slice(BASE.length).replace(/\/+$/, "") || "/";
      void navigate(path, url.hash);
      return;
    }
  },
  true,
);

export function useRoute(): Route {
  const [route, setRoute] = useState<Route>(() => parse(currentPath()));
  useEffect(() => {
    const update = () => setRoute(parse(currentPath()));
    window.addEventListener(CHANGE, update);
    return () => window.removeEventListener(CHANGE, update);
  }, []);
  return route;
}
