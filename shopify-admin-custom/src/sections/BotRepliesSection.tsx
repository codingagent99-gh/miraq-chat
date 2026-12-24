import { memo, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { ApiError, checkRepliesCsv, fetchReplies, fetchRepliesCsv, saveReplies } from "../api";
import type { Replies, RepliesCsvProblem, ReplyEdit, ReplyMessage } from "../types";
import AppPage from "../components/AppPage";
import SaveBar from "../components/SaveBar";
import { useLoadingBar } from "../components/loading";

// Bot replies: the chat's standard messages, which the store can reword
// (reply_texts.py, tenants.features["replies"]). Each box holds the store's
// current text; one nobody changed holds MiraQ's default. Saved through the
// admin save bar, sending only the messages that changed. The checks below
// mirror reply_texts.validate, so a mistake shows before saving; the backend
// checks again and its messages show under the boxes.
//
// The same messages can be filled in as a CSV or Excel (.xlsx) file (reply_csv.py): the
// download has the default and the store's saved text per message; an upload
// is read by the backend and its texts fill the boxes, to save as usual. The
// Export and Import buttons are at the top of the page content.
//
// Who last changed each message, and when, shows under its box; the latest
// change shows at the top, with a pointer to Export for the current file.

type LoadState =
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "ok"; saved: Replies };

const ALL_GROUPS = "";

const errorText = (err: unknown) =>
  err instanceof ApiError ? err.message : "MiraQ couldn't be reached. Try again.";

/** Text boxes send line breaks as \r\n or \n; compare and save them as \n. */
const norm = (text: string) => text.replace(/\r\n/g, "\n");
const sameText = (a: string, b: string) => norm(a).trim() === norm(b).trim();

const BRACKETS = "Check the curly brackets: each placeholder is written as {name}.";

/** The {name} placeholders in a text, or what's wrong with its brackets. */
function placeholdersIn(text: string): { names: string[] } | { error: string } {
  const names: string[] = [];
  let i = 0;
  while (i < text.length) {
    const c = text[i];
    if (c === "{") {
      if (text[i + 1] === "{") {
        i += 2;
        continue;
      }
      const end = text.indexOf("}", i + 1);
      const name = end === -1 ? "" : text.slice(i + 1, end);
      if (end === -1 || name.includes("{")) return { error: BRACKETS };
      if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) {
        return { error: `{${name}} is not a placeholder this message has.` };
      }
      if (!names.includes(name)) names.push(name);
      i = end + 1;
      continue;
    }
    if (c === "}") {
      if (text[i + 1] === "}") {
        i += 2;
        continue;
      }
      return { error: BRACKETS };
    }
    i += 1;
  }
  return { names };
}

const braces = (names: string[]) => names.map((n) => `{${n}}`).join(", ");

/** "Keep {a} and {b}" — the same wording as the server's error. */
function missingText(message: ReplyMessage, missing: string[]): string {
  if (missing.length === 1) {
    const meaning = message.guide.find((g) => g.name === missing[0])?.meaning.split(". ")[0];
    return meaning
      ? `Keep {${missing[0]}} in the message. It's filled in with ${meaning}.`
      : `Keep {${missing[0]}} in the message.`;
  }
  const names = missing.map((n) => `{${n}}`);
  return `Keep ${names.slice(0, -1).join(", ")} and ${names[names.length - 1]} in the message. They're filled in automatically.`;
}

/** What's wrong with an edited text, if anything (an empty box resets the message). */
function problemWith(message: ReplyMessage, text: string, maxLength: number): string | undefined {
  const value = norm(text);
  if (value.trim() === "") return undefined;
  if (value.length > maxLength) return `Keep it under ${maxLength} characters.`;
  const found = placeholdersIn(value);
  if ("error" in found) return found.error;
  const missing = message.required.filter((p) => !found.names.includes(p));
  const extra = found.names.filter((p) => !message.placeholders.includes(p));
  const bits: string[] = [];
  if (missing.length) bits.push(missingText(message, missing));
  if (extra.length) bits.push(`${braces(extra)} can't be used in this message.`);
  return bits.length ? bits.join(" ") : undefined;
}

/** The file's bytes as base64, without the data: URL prefix. */
const toBase64 = (file: File) =>
  new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] ?? "");
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });

/** Save text as a file through the browser's download. */
function downloadText(filename: string, content: string) {
  const url = URL.createObjectURL(new Blob([content], { type: "text/csv;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/** "Diya", "Diya (WhatsApp)", "WhatsApp" or "" (matches the file's "Edited by"). */
const editedBy = (e: ReplyEdit) =>
  e.via === "whatsapp" ? (e.by ? `${e.by} (WhatsApp)` : "WhatsApp") : e.by;

const draftsFrom = (saved: Replies) =>
  Object.fromEntries(saved.messages.map((m) => [m.key, m.text]));

/** Rows for a box: enough for the text, within reason. */
const rowsFor = (text: string) =>
  Math.min(8, Math.max(2, norm(text).split("\n").length + Math.floor(text.length / 90)));

interface EditorProps {
  message: ReplyMessage;
  value: string;
  error: string | undefined;
  /** Shown after a first Save: a recommended placeholder was removed. */
  notice: string | undefined;
  whereLabel: string;
  maxLength: number;
  /** The line above the placeholder guidance. */
  guideHeading: string;
  busy: boolean;
  onChange: (key: string, text: string) => void;
}

const MessageEditor = memo(function MessageEditor({
  message,
  value,
  error,
  notice,
  whereLabel,
  maxLength,
  guideHeading,
  busy,
  onChange,
}: EditorProps) {
  const edited = !sameText(value, message.default);
  return (
    <s-stack gap="small-200">
      <s-stack direction="inline" gap="small-200" alignItems="center">
        <s-text type="strong">{message.label}</s-text>
        <s-badge>{whereLabel}</s-badge>
        {edited && <s-badge tone="info">Edited</s-badge>}
      </s-stack>
      <s-text-area
        label={message.label}
        labelAccessibilityVisibility="exclusive"
        value={value}
        rows={rowsFor(value)}
        maxLength={maxLength}
        error={error}
        onInput={(event) => onChange(message.key, event.currentTarget.value)}
      />
      {notice && !error && <s-text tone="caution">{notice}</s-text>}
      {message.guide.length > 0 && (
        <s-stack gap="small-100">
          <s-text color="subdued">{guideHeading}</s-text>
          {message.guide.map((g) => (
            <s-text key={g.name} color="subdued">
              {`{${g.name}}${g.required ? " (required)" : ""}: ${g.meaning}${g.example ? `, e.g. ${g.example}` : ""}`}
            </s-text>
          ))}
        </s-stack>
      )}
      {edited && (
        <s-stack direction="inline">
          <s-button
            variant="tertiary"
            disabled={busy}
            onClick={() => onChange(message.key, message.default)}
          >
            Reset to default
          </s-button>
        </s-stack>
      )}
      {message.last_edit && (
        <s-text color="subdued">
          {editedBy(message.last_edit)
            ? `Last edited by ${editedBy(message.last_edit)} · ${message.last_edit.on}`
            : `Last edited ${message.last_edit.on}`}
        </s-text>
      )}
    </s-stack>
  );
});

export default function BotRepliesSection({ shop }: { shop: string }) {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [serverErrors, setServerErrors] = useState<Record<string, string>>({});
  const [notices, setNotices] = useState<Record<string, string>>({});
  const [search, setSearch] = useState("");
  const [group, setGroup] = useState(ALL_GROUPS);
  const [noticeSaves, setNoticeSaves] = useState(0);
  const [busy, setBusy] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [reading, setReading] = useState(false);
  const [fileProblems, setFileProblems] = useState<RepliesCsvProblem[]>([]);
  const picker = useRef<HTMLInputElement>(null);
  const noticeTop = useRef<HTMLDivElement>(null);
  useLoadingBar(state.kind === "loading");

  const show = (saved: Replies) => {
    setState({ kind: "ok", saved });
    setDrafts(draftsFrom(saved));
    setServerErrors({});
    setNotices({});
    setFileProblems([]);
  };

  const download = async () => {
    setDownloading(true);
    try {
      const file = await fetchRepliesCsv();
      downloadText(file.filename, file.content);
      shopify.toast.show("Fill in the \u201cYour message\u201d column, then import the file.");
    } catch (err) {
      shopify.toast.show(errorText(err), { isError: true });
    } finally {
      setDownloading(false);
    }
  };

  // Read an uploaded .csv or .xlsx: its texts go into the boxes; saving is as usual.
  const readFile = async (file: File | undefined) => {
    if (!file) return;
    if (!/\.(csv|xlsx)$/i.test(file.name)) {
      shopify.toast.show("Import the .csv or .xlsx file exported from this page.", { isError: true });
      return;
    }
    setReading(true);
    try {
      const result = await checkRepliesCsv(await toBase64(file));
      setDrafts((d) => ({ ...d, ...result.texts }));
      setServerErrors((e) => ({ ...e, ...result.errors }));
      setNotices((n) => Object.fromEntries(Object.entries(n).filter(([key]) => !(key in result.texts))));
      setFileProblems(result.problems);
      if (result.changed === 0 && result.problems.length === 0) {
        shopify.toast.show("The file has no changes.");
      } else {
        shopify.toast.show(
          `${result.changed} ${result.changed === 1 ? "message" : "messages"} from the file. Check and save.`,
        );
      }
    } catch (err) {
      shopify.toast.show(errorText(err), { isError: true });
    } finally {
      setReading(false);
    }
  };

  const load = async () => {
    setState({ kind: "loading" });
    try {
      show(await fetchReplies());
    } catch (err) {
      setState({ kind: "error", message: errorText(err) });
    }
  };

  useEffect(() => {
    void load();
  }, []);

  const onChange = useMemo(
    () => (key: string, text: string) => {
      setDrafts((d) => ({ ...d, [key]: text }));
      const drop = (e: Record<string, string>) => {
        if (!(key in e)) return e;
        const { [key]: _gone, ...rest } = e;
        return rest;
      };
      setServerErrors(drop);
      setNotices(drop);
    },
    [],
  );

  const saved = state.kind === "ok" ? state.saved : null;

  // Changed messages, as they'd be sent: "" puts a message back to its default.
  const changes = useMemo(() => {
    const out: Record<string, string> = {};
    if (!saved) return out;
    for (const m of saved.messages) {
      const draft = drafts[m.key] ?? m.text;
      if (sameText(draft, m.text)) continue;
      out[m.key] = sameText(draft, m.default) ? "" : norm(draft);
    }
    return out;
  }, [saved, drafts]);

  const problems = useMemo(() => {
    const out: Record<string, string> = {};
    if (!saved) return out;
    for (const m of saved.messages) {
      if (!(m.key in changes)) continue;
      const problem = problemWith(m, changes[m.key], saved.max_length);
      if (problem) out[m.key] = problem;
    }
    return out;
  }, [saved, changes]);

  // The page is long: bring the notice into view when a Save brings one.
  const noticeCount = Object.keys(notices).length;
  useEffect(() => {
    if (noticeCount > 0) noticeTop.current?.scrollIntoView({ block: "center" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [noticeSaves]);

  const page = (children: ReactNode, actions?: ReactNode) => (
    <AppPage heading="Reply text" shop={shop} secondaryActions={actions}>
      {children}
    </AppPage>
  );

  if (state.kind === "loading") {
    return page(
      <s-section>
        <s-text color="subdued">Loading the chat's messages…</s-text>
      </s-section>,
    );
  }

  if (state.kind === "error" || saved === null) {
    return page(
      <s-banner tone="critical" heading="Reply text couldn't load">
        <s-paragraph>{state.kind === "error" ? state.message : ""}</s-paragraph>
        <s-button slot="secondary-actions" onClick={() => void load()}>
          Try again
        </s-button>
      </s-banner>,
    );
  }

  const dirty = Object.keys(changes).length > 0;
  const canSave = Object.keys(problems).length === 0;

  const save = async () => {
    setBusy(true);
    try {
      // A notice still showing is for a text that hasn't changed since: saving
      // again keeps it.
      show(await saveReplies(changes, Object.keys(notices)));
      shopify.toast.show("Reply text saved");
    } catch (err) {
      if (err instanceof ApiError && err.notices) {
        const more = err.notices;
        setNotices((n) => ({ ...n, ...more }));
        setNoticeSaves((n) => n + 1);
        shopify.toast.show("Not saved yet. Check the notice on the page.");
        return;
      }
      if (err instanceof ApiError && err.errors) setServerErrors(err.errors);
      shopify.toast.show(errorText(err), { isError: true });
    } finally {
      setBusy(false);
    }
  };

  const query = search.trim().toLowerCase();
  const visible = saved.messages.filter(
    (m) =>
      (group === ALL_GROUPS || m.group === group) &&
      (query === "" ||
        m.label.toLowerCase().includes(query) ||
        (drafts[m.key] ?? m.text).toLowerCase().includes(query) ||
        m.default.toLowerCase().includes(query)),
  );
  const editedCount = saved.messages.filter((m) => m.edited).length;

  // In the page, not the header: Shopify draws header buttons outside the app's
  // frame, and a click passed on from there can't open the file chooser.
  const csvActions = (
    <s-stack direction="inline" gap="base">
      <s-button
        icon="export"
        accessibilityLabel="Export as CSV"
        loading={downloading}
        onClick={() => void download()}
      >
        Export
      </s-button>
      <s-button
        icon="import"
        accessibilityLabel="Import CSV or Excel file"
        loading={reading}
        disabled={busy}
        onClick={() => picker.current?.click()}
      >
        Import
      </s-button>
    </s-stack>
  );

  return page(
    <>
      <input
        ref={picker}
        type="file"
        accept=".csv,.xlsx,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        hidden
        onChange={(event) => {
          const file = event.currentTarget.files?.[0];
          event.currentTarget.value = "";
          void readFile(file);
        }}
      />
      <SaveBar
        id="miraq-replies-save"
        dirty={dirty}
        saving={busy}
        canSave={canSave}
        onSave={() => void save()}
        onDiscard={() => {
          setDrafts(draftsFrom(saved));
          setServerErrors({});
          setNotices({});
          setFileProblems([]);
        }}
      />

      {noticeCount > 0 && (
        <div ref={noticeTop}>
          <s-banner tone="warning" heading="Not saved yet">
            <s-paragraph>Check these messages. To save them as they are, save again.</s-paragraph>
            <s-unordered-list>
              {saved.messages
                .filter((m) => m.key in notices)
                .map((m) => (
                  <s-list-item key={m.key}>
                    {m.label}: {notices[m.key]}
                  </s-list-item>
                ))}
            </s-unordered-list>
          </s-banner>
        </div>
      )}

      {saved.last_edit && (
        <s-banner tone="info">
          <s-paragraph>
            {editedBy(saved.last_edit)
              ? `Last edited by ${editedBy(saved.last_edit)} on ${saved.last_edit.on}.`
              : `Last edited on ${saved.last_edit.on}.`}{" "}
            Click Export to get the latest version.
          </s-paragraph>
        </s-banner>
      )}

      {csvActions}

      <s-section>
        <s-stack gap="base">
          <s-paragraph>
            Change the wording of the messages the chat sends on your website, Instagram and
            WhatsApp. Words in curly brackets, like {"{product}"}, are filled in by the chat.
            Keep them in the message. Clear a box to go back to the default text. To edit them in a
            spreadsheet, use Export and Import at the top: fill in the &ldquo;Your message&rdquo;
            column and leave a cell empty to keep that message as it is.
          </s-paragraph>
          <s-grid gridTemplateColumns="2fr 1fr" gap="base">
            <s-search-field
              label="Search messages"
              labelAccessibilityVisibility="exclusive"
              placeholder="Search messages"
              value={search}
              onInput={(event) => setSearch(event.currentTarget.value)}
            />
            <s-select
              label="Group"
              labelAccessibilityVisibility="exclusive"
              value={group}
              onChange={(event) => setGroup(event.currentTarget.value)}
            >
              <s-option value={ALL_GROUPS}>All groups</s-option>
              {saved.groups.map((g) => (
                <s-option key={g} value={g}>
                  {g}
                </s-option>
              ))}
            </s-select>
          </s-grid>
          <s-text color="subdued">
            {visible.length === saved.messages.length
              ? `${saved.messages.length} messages`
              : `${visible.length} of ${saved.messages.length} messages`}
            {editedCount > 0 ? ` · ${editedCount} edited` : ""}
          </s-text>
        </s-stack>
      </s-section>

      {fileProblems.length > 0 && (
        <s-banner
          tone="warning"
          heading={`${fileProblems.length} ${fileProblems.length === 1 ? "row" : "rows"} in the file need a look`}
          dismissible
          onDismiss={() => setFileProblems([])}
        >
          <s-unordered-list>
            {fileProblems.map((p, i) => (
              <s-list-item key={i}>
                Row {p.row}
                {p.name ? ` (${p.name})` : ""}: {p.message}
              </s-list-item>
            ))}
          </s-unordered-list>
        </s-banner>
      )}

      {visible.length === 0 && (
        <s-section>
          <s-empty-state heading="No messages match">
            <s-paragraph slot="subheading">Try other words or another group.</s-paragraph>
          </s-empty-state>
        </s-section>
      )}

      {saved.groups.map((g) => {
        const inGroup = visible.filter((m) => m.group === g);
        if (inGroup.length === 0) return null;
        return (
          <s-section key={g} heading={g}>
            <s-stack gap="base">
              {inGroup.map((m, i) => (
                <s-stack key={m.key} gap="base">
                  {i > 0 && <s-divider />}
                  <MessageEditor
                    message={m}
                    value={drafts[m.key] ?? m.text}
                    error={problems[m.key] ?? serverErrors[m.key]}
                    notice={notices[m.key]}
                    whereLabel={saved.where_labels[m.where]}
                    maxLength={saved.max_length}
                    guideHeading={saved.guide_heading}
                    busy={busy}
                    onChange={onChange}
                  />
                </s-stack>
              ))}
            </s-stack>
          </s-section>
        );
      })}
    </>,
  );
}
