import { API_ROOT } from "./router";
import type {
  ConversationPage,
  DocumentUploaded,
  DocumentsList,
  Handoff,
  HandoffSettings,
  StoreInfo,
  StoreInfoChoices,
  InstagramAttempt,
  Replies,
  RepliesCsv,
  RepliesCsvCheck,
  ChannelAdmin,
  InstagramChooseResult,
  InstagramSettings,
  WhatsAppSettings,
  Status,
  Transcript,
} from "./types";

// Calls to the backend's /shopify/admin/* routes.
//
// Plain fetch() on purpose: inside Shopify admin, App Bridge (loaded first in
// index.html) adds the session token as the Authorization header to fetch
// requests to the app's own origin. The backend verifies it
// (shopify_session.verify_session_token).
//
// Paths are relative to API_ROOT (<prefix>/shopify/), not to the page URL: the
// page itself moves between /shopify/app/<page> paths.

/** 202: the backend is still installing this store — try again shortly. */
export class SetupInProgress extends Error {}

/** Any other non-2xx answer. The message is the backend's `error`, if any;
 *  `errors` holds per-item messages where the backend sends them (Bot replies),
 *  `notices` what to show before the same save is sent again. */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    readonly errors?: Record<string, string>,
    readonly notices?: Record<string, string>,
  ) {
    super(message);
  }
}

function resolve(path: string): string {
  return new URL(API_ROOT + path, window.location.origin).toString();
}

async function call<T>(path: string, method: "GET" | "POST", body?: unknown): Promise<T> {
  const res = await fetch(resolve(path), {
    method,
    headers:
      body === undefined
        ? { Accept: "application/json" }
        : { Accept: "application/json", "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (res.status === 202) throw new SetupInProgress("setup in progress");
  if (!res.ok) {
    let message = `HTTP ${res.status}`;
    let errors: Record<string, string> | undefined;
    let notices: Record<string, string> | undefined;
    try {
      const body = await res.json();
      if (body?.error) message = String(body.error);
      if (body?.errors && typeof body.errors === "object") errors = body.errors;
      if (body?.notices && typeof body.notices === "object") notices = body.notices;
    } catch {
      // not JSON — keep the HTTP status
    }
    throw new ApiError(res.status, message, errors, notices);
  }
  return (await res.json()) as T;
}

export const fetchStatus = () => call<Status>("admin/status", "GET");
export const retrySetup = () => call<Status>("admin/retry", "POST");
/** Save the WhatsApp switch; returns the fresh status. */
export const saveWhatsAppSettings = (changes: Partial<WhatsAppSettings>) =>
  call<Status>("admin/whatsapp/settings", "POST", changes);

/** Remove the store's WhatsApp number; returns the fresh status. */
export const disconnectWhatsApp = () =>
  call<Status>("admin/whatsapp/disconnect", "POST");

export const disconnectInstagram = () =>
  call<Status>("admin/instagram/disconnect", "POST");

/** Save Instagram switches; returns the fresh status. */
export const saveInstagramSettings = (changes: Partial<InstagramSettings>) =>
  call<Status>("admin/instagram/settings", "POST", changes);

/** Where a connect started from this page stands (the pop-up writes its outcome there). */
export const fetchInstagramAttempt = (id: string) =>
  call<InstagramAttempt>(`admin/instagram/attempt?id=${encodeURIComponent(id)}`, "GET");

/** Connect the account chosen from a "choose" outcome. */
export const chooseInstagramAccount = (attempt: string, account: string) =>
  call<InstagramChooseResult>("admin/instagram/choose", "POST", { attempt, account });

/** One page of recent conversations; `before` is the cursor of the last row shown. */
export const fetchConversations = (before?: string) => {
  const q = new URLSearchParams({ limit: "25" });
  if (before) q.set("before", before);
  return call<ConversationPage>(`admin/conversations?${q.toString()}`, "GET");
};

export const fetchTranscript = (id: string) =>
  call<Transcript>(`admin/conversations/${encodeURIComponent(id)}`, "GET");

/** Store Info: the options, the current picks and any warnings. */
export const fetchStoreInfo = () => call<StoreInfo>("admin/store-info", "GET");

/** Save the picks; the backend reads the chosen content at once. */
export const saveStoreInfo = (choices: StoreInfoChoices) =>
  call<StoreInfo>("admin/store-info", "POST", choices);

/** Read the chosen policies/pages again (after editing them in Shopify). */
export const refreshStoreInfo = () => call<StoreInfo>("admin/store-info/refresh", "POST");

export const fetchDocuments = () => call<DocumentsList>("admin/documents", "GET");

/** The whole .docx goes as base64 in the JSON body. */
export const uploadDocument = (filename: string, title: string, contentB64: string) =>
  call<DocumentUploaded>("admin/documents", "POST", {
    filename,
    title,
    content_b64: contentB64,
  });

export const deleteDocument = (id: string) =>
  call<DocumentsList>("admin/documents/delete", "POST", { id });

/** Human support: the WhatsApp number shoppers are sent to when they ask for a person. */
export const fetchSupport = () => call<Handoff>("admin/support", "GET");

export const saveSupport = (settings: HandoffSettings) =>
  call<Handoff>("admin/support", "POST", settings);

/** Bot replies: every standard message with the store's wording. */
export const fetchReplies = () => call<Replies>("admin/replies", "GET");

/** Save changed messages, {key: text}; "" puts one back to its default. */
export const saveReplies = (replies: Record<string, string>, confirmed: string[]) =>
  call<Replies>("admin/replies", "POST", { replies, confirmed });

/** The messages as a CSV file, with the store's saved texts. */
export const fetchRepliesCsv = () => call<RepliesCsv>("admin/replies/csv", "GET");

/** Read a filled-in CSV (base64). Saves nothing: returns the texts for the boxes. */
export const checkRepliesCsv = (contentB64: string) =>
  call<RepliesCsvCheck>("admin/replies/csv-check", "POST", { content_b64: contentB64 });

/** WhatsApp numbers linked as store admins. */
export const fetchChannelAdmins = () =>
  call<{ admins: ChannelAdmin[] }>("admin/channel-admins", "GET");

/** Unlink one; returns the list after. */
export const removeChannelAdmin = (id: string) =>
  call<{ admins: ChannelAdmin[] }>("admin/channel-admins/remove", "POST", { id });
