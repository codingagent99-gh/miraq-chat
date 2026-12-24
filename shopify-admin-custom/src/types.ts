// Shape of GET /shopify/admin/status (routes/shopify_admin.py, _status_payload).

/** _setup_state(): active -> ready, provision_failed / no tenant -> failed,
 *  anything else (warming, transitional) -> indexing. */
export type SetupState = "ready" | "indexing" | "failed";

/** The merchant's Instagram switches (ChannelConnection.settings). */
export interface InstagramSettings {
  /** Off pauses MiraQ on Instagram. */
  ai_replies: boolean;
  /** Emoji-only messages get no reply. */
  text_only: boolean;
}

/** _instagram(): only "available" when Instagram connect is configured
 *  on the backend and the store isn't archived. */
export type InstagramStatus =
  | { available: false }
  | {
      available: true;
      connected: false;
      account: null;
      /** The Instagram login can't run in the admin iframe — opened in a pop-up,
       *  with &attempt=<id> added; the outcome is read back from
       *  GET /shopify/admin/instagram/attempt. */
      connect_url: string;
    }
  | {
      available: true;
      connected: true;
      /** "@handle" */
      account: string;
      /** The Facebook Page linked to the account (Facebook Login only; null
       *  for accounts connected with Instagram Login). */
      page_name: string | null;
      /** Who connected it: the Facebook user, or the Instagram account's name. */
      connected_by: string | null;
      /** No saved token, Meta rejected it, or it expired: replies can't be sent. */
      needs_reconnect: boolean;
      settings: InstagramSettings;
      connect_url: string;
    };

/** whatsapp_connect.status(): "available" only when Embedded Signup is
 *  configured on the backend (META_WHATSAPP_CONFIG_ID) and offered to this
 *  store. connect_url opens MiraQ's own Embedded Signup page in a pop-up. */
export type WhatsAppStatus =
  | { available: false }
  | {
      available: true;
      connected: boolean;
      /** "+1 555 498 4435" (or the phone number ID if Meta gave no number). */
      number: string | null;
      /** The number's verified business name. */
      name: string | null;
      /** Meta rejected the saved token: replies can't be sent. */
      needs_reconnect: boolean;
      /** The number's switch; null when nothing is connected. */
      settings: WhatsAppSettings | null;
      connect_url: string;
    };

/** text_only on: emoji-only messages get no reply (off by default). */
export interface WhatsAppSettings {
  text_only: boolean;
}

/** Whether the chat app embed is switched on in the live theme. "unknown"
 *  when the theme couldn't be read (e.g. read_themes not yet approved). */
export type WidgetState = "on" | "off" | "unknown";

// GET /shopify/admin/instagram/attempt and POST /shopify/admin/instagram/choose
// (routes/shopify_admin.py, instagram_connect.attempt_view / choose_for_attempt).

/** "waiting" until the pop-up's outcome is recorded; "expired" after 10 minutes. */
export type InstagramAttemptStatus =
  | "waiting"
  | "expired"
  | "connected"
  | "choose"
  | "cancelled"
  | "no_account"
  | "taken"
  | "failed"
  | "error";

/** One account to choose from. No tokens ever reach the page. */
export interface InstagramAccountChoice {
  id: string;
  /** "@handle" */
  label: string;
  /** The Facebook Page it is linked to. */
  page: string;
}

export interface InstagramAttempt {
  status: InstagramAttemptStatus;
  /** "@handle" for connected / taken / failed. */
  account?: string | null;
  /** Only for "choose". */
  accounts?: InstagramAccountChoice[];
}

export interface InstagramChooseResult {
  attempt: InstagramAttempt;
  status: Status;
}

/** Only the MIRAQ_SUPPORT_* / MIRAQ_PRIVACY_URL values that are set. */
export interface Support {
  email?: string;
  url?: string;
  privacy_url?: string;
}

export interface Status {
  shop: string;
  setup: SetupState;
  /** Theme editor deep link that opens with the app embed switched on. */
  embed_url: string;
  widget: WidgetState;
  instagram: InstagramStatus;
  whatsapp: WhatsAppStatus;
  /** Store Info and Documents sections: custom-distribution apps only. */
  store_docs: { available: boolean };
  /** Human support (WhatsApp handoff) section: custom-distribution apps only for now. */
  handoff: { available: boolean };
  support: Support;
}

// GET /shopify/admin/conversations and /shopify/admin/conversations/<id>
// (routes/shopify_admin.py). Read-only; App Store requirement 5.1.5.

export interface ConversationSummary {
  id: string;
  started_at: string;
  last_active_at: string;
  /** Shopify customer id of a signed-in shopper; null for guests. */
  customer_id: string | null;
  message_count: number;
  /** The shopper's first message, shortened. */
  first_question: string;
  /** Pass as `before` to get the conversations after this one. */
  cursor: string;
}

export interface ConversationPage {
  conversations: ConversationSummary[];
  has_more: boolean;
}

export interface TranscriptMessage {
  from: "shopper" | "miraq";
  text: string;
  sent_at: string;
  /** Product cards aren't sent, only how many the shopper saw. */
  products_shown: number;
}

export interface Transcript {
  id: string;
  started_at: string;
  customer_id: string | null;
  messages: TranscriptMessage[];
  /** More messages than the backend returns for one conversation. */
  truncated: boolean;
}

// GET/POST /shopify/admin/store-info (routes/shopify_admin.py,
// store_docs/shopify_fetch.py). Custom-distribution apps only.

export type StoreInfoKind = "shipping" | "returns" | "faq" | "privacy";

/** "" (none), "policy:REFUND_POLICY" or "page:<id>". */
export type StoreInfoChoices = Record<StoreInfoKind, string>;

export interface StoreInfoOption {
  value: string;
  label: string;
  /** False for a policy with no text or an unpublished page. */
  usable: boolean;
}

export type StoreInfo =
  /** The store hasn't approved reading its policies and pages yet. */
  | { needs_permission: true }
  | {
      needs_permission: false;
      choices: StoreInfoChoices;
      /** False until the merchant saves: Returns/Shipping/Privacy are
       *  pre-selected from the matching Shopify policies. */
      saved: boolean;
      /** Why a pick can't be used. */
      warnings: Partial<Record<StoreInfoKind, string>>;
      policies: StoreInfoOption[];
      pages: StoreInfoOption[];
      /** When MiraQ last read the chosen content (ISO), if ever. */
      checked_at: string | null;
    };

// GET/POST /shopify/admin/documents (store_docs/uploads.py).

export interface UploadedDocument {
  id: string;
  filename: string;
  /** Shown when the chat quotes it. */
  title: string;
  size_bytes: number;
  uploaded_at: string | null;
}

export interface DocumentsUsage {
  files: number;
  used_bytes: number;
  max_files: number;
  max_total_bytes: number;
}

export interface DocumentsList {
  documents: UploadedDocument[];
  usage: DocumentsUsage;
}

export interface DocumentUploaded extends DocumentsList {
  document: UploadedDocument & { replaced: boolean };
}

// GET/POST /shopify/admin/support (routes/shopify_admin.py, handoff_settings.py).
// The same settings as the WordPress plugin's Support tab.

export interface HandoffSettings {
  enabled: boolean;
  /** Digits only, international format: country code then number. */
  whatsapp_phone: string;
  /** Typed into the shopper's WhatsApp message box. */
  prefill: string;
}

export interface Handoff extends HandoffSettings {
  prefill_max: number;
  /** The link shoppers get; null while it's off or has no valid number. */
  link: string | null;
}

// GET/POST /shopify/admin/replies (reply_texts.py).
// The chat's standard messages; a store can reword any of them.

/** Where a message can show; "channels" is Instagram and WhatsApp. */
export type ReplyWhere = "all" | "website" | "channels" | "whatsapp";

/** A placeholder's guidance: what the chat fills it in with. */
export interface ReplyGuide {
  name: string;
  meaning: string;
  /** May be empty. */
  example: string;
  /** The message can't be saved without it; the others are recommended. */
  required: boolean;
}

/** Who last changed a message, and when (in the store's time zone). */
export interface ReplyEdit {
  /** The person's name; may be empty. */
  by: string;
  /** Where from: "shopify", "wordpress" or "whatsapp" (may be empty). */
  via: string;
  /** e.g. "23 Dec 2026, 12:13 PM IST". */
  on: string;
}

export interface ReplyMessage {
  key: string;
  group: string;
  label: string;
  where: ReplyWhere;
  /** MiraQ's wording. */
  default: string;
  /** The store's wording: the default unless edited. */
  text: string;
  edited: boolean;
  /** Names the chat fills in, written {name}; an edit can't use others. */
  placeholders: string[];
  /** The placeholders an edit has to keep. */
  required: string[];
  /** What each placeholder is filled in with, for the guidance under the box. */
  guide: ReplyGuide[];
  /** The last change to this message; null if none was recorded. */
  last_edit: ReplyEdit | null;
}

export interface Replies {
  /** Group names in list order. */
  groups: string[];
  messages: ReplyMessage[];
  where_labels: Record<ReplyWhere, string>;
  max_length: number;
  /** The store's latest reply text change; null if none was recorded. */
  last_edit: ReplyEdit | null;
  /** The line above each message's placeholder guidance. */
  guide_heading: string;
}

/** The messages as a CSV file to fill in (reply_csv.py). */
export interface RepliesCsv {
  filename: string;
  content: string;
}

/** One thing to fix in an uploaded CSV, by row. */
export interface RepliesCsvProblem {
  row: number;
  name: string;
  message: string;
}

/** What an uploaded CSV changes. Nothing is saved yet. */
export interface RepliesCsvCheck {
  /** Texts for the boxes, {key: text}: only messages that change. */
  texts: Record<string, string>;
  errors: Record<string, string>;
  problems: RepliesCsvProblem[];
  changed: number;
}

/** A WhatsApp number linked as a store admin (channel_admin.py). */
export interface ChannelAdmin {
  id: string;
  channel: string;
  /** Masked: "+9198•••••210". */
  number: string;
  /** Who signed in to link it. */
  name: string;
  linked_at: string;
  expires_at: string;
  /** false once the link expired (90 days); it can sign in again. */
  active: boolean;
}
