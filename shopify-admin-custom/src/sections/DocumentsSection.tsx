import { useEffect, useState } from "react";
import { ApiError, deleteDocument, fetchDocuments, uploadDocument } from "../api";
import type { DocumentsList } from "../types";
import { useLoadingBar } from "../components/loading";

// Documents: Word files (.docx) the chat answers from — warranty terms, care
// guide, installation notes — the same as the WordPress plugin's Documents
// area (store_docs/uploads.py). The backend checks the file, enforces the
// limits and keeps only the text.

const when = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });

const size = (bytes: number) =>
  bytes <= 0
    ? "0 KB"
    : bytes >= 1048576
      ? `${(bytes / 1048576).toFixed(1)} MB`
      : `${Math.max(1, Math.round(bytes / 1024))} KB`;

type LoadState =
  | { kind: "loading" }
  | { kind: "error"; message: string }
  | { kind: "ok"; list: DocumentsList };

const errorText = (err: unknown) =>
  err instanceof ApiError ? err.message : "MiraQ couldn't be reached. Try again.";

/** The file's bytes as base64, without the data: URL prefix. */
const toBase64 = (file: File) =>
  new Promise<string>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",", 2)[1] ?? "");
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });

export default function DocumentsSection() {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [file, setFile] = useState<File | null>(null);
  const [title, setTitle] = useState("");
  const [uploading, setUploading] = useState(false);
  const [confirming, setConfirming] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<string | null>(null);
  /** The upload form is open. */
  const [adding, setAdding] = useState(false);
  useLoadingBar(state.kind === "loading");

  const load = async () => {
    setState({ kind: "loading" });
    try {
      setState({ kind: "ok", list: await fetchDocuments() });
    } catch (err) {
      setState({ kind: "error", message: errorText(err) });
    }
  };

  useEffect(() => {
    void load();
  }, []);

  // The form (and the file in its drop zone) is gone once closed.
  const closeForm = () => {
    setAdding(false);
    setFile(null);
    setTitle("");
  };

  const upload = async () => {
    if (!file) return;
    if (!file.name.toLowerCase().endsWith(".docx")) {
      shopify.toast.show("Only Word documents (.docx) can be uploaded.", { isError: true });
      return;
    }
    setUploading(true);
    try {
      const result = await uploadDocument(file.name, title.trim(), await toBase64(file));
      setState({ kind: "ok", list: result });
      closeForm();
      shopify.toast.show(
        `${result.document.replaced ? "Document replaced" : "Document uploaded"}: ${result.document.title}`,
      );
    } catch (err) {
      shopify.toast.show(errorText(err), { isError: true });
    } finally {
      setUploading(false);
    }
  };

  const remove = async (id: string) => {
    setDeleting(id);
    try {
      setState({ kind: "ok", list: await deleteDocument(id) });
      shopify.toast.show("Document deleted");
    } catch (err) {
      shopify.toast.show(errorText(err), { isError: true });
    } finally {
      setDeleting(null);
      setConfirming(null);
    }
  };

  const list = state.kind === "ok" ? state.list : null;
  const documents = list?.documents ?? [];
  const usage = list?.usage;

  return (
    <section className="mq-card" aria-labelledby="mq-documents">
      <div className="mq-card-head">
        <div>
          <h2 id="mq-documents">Documents</h2>
          <p>
            Word documents (.docx) the chat answers from, such as warranty terms, a care guide or installation notes.
          </p>
        </div>
        {list && !adding && (
          <s-button variant="primary" onClick={() => setAdding(true)}>
            Upload document
          </s-button>
        )}
      </div>

      {state.kind === "loading" && <div className="mq-skeleton mq-skeleton-card" role="status" aria-label="Loading" />}
      {state.kind === "error" && (
        <div className="mq-card-body">
          <s-banner tone="critical" heading="Documents couldn't load">
            <s-paragraph>{state.message}</s-paragraph>
            <s-button slot="secondary-actions" onClick={() => void load()}>
              Try again
            </s-button>
          </s-banner>
        </div>
      )}

      {adding && usage && (
        <div className="mq-card-body mq-upload">
          {documents.length >= usage.max_files && (
            <s-banner tone="warning" heading={`You've reached ${usage.max_files} documents`}>
              <s-paragraph>
                Delete one to add another, or upload a file with the same name as an existing one to replace it.
              </s-paragraph>
            </s-banner>
          )}
          <s-drop-zone
            label="Word document (.docx)"
            accept=".docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            onInput={(event) => setFile(event.currentTarget.files[0] ?? null)}
          />
          {file && <s-text>Selected: {file.name}</s-text>}
          <s-text-field
            label="Title (optional)"
            value={title}
            maxLength={120}
            placeholder="e.g. Warranty terms"
            details="Shown when the chat quotes it. Leave empty to use the document's own title or file name."
            onInput={(event) => setTitle(event.currentTarget.value)}
          />
          <p>
            Tip: use headings in the document so each topic is found on its own. A file with the same name as one
            already here replaces it.
          </p>
          <div className="mq-actions">
            <s-button
              variant="primary"
              loading={uploading}
              disabled={!file || uploading}
              onClick={() => void upload()}
            >
              Upload
            </s-button>
            <s-button disabled={uploading} onClick={closeForm}>
              Cancel
            </s-button>
          </div>
        </div>
      )}

      {list && documents.length === 0 && !adding && <div className="mq-empty">No documents yet.</div>}
      {documents.length > 0 && (
        <s-table>
          <s-table-header-row>
            <s-table-header listSlot="primary">Title (shown in answers)</s-table-header>
            <s-table-header listSlot="secondary">File</s-table-header>
            <s-table-header format="numeric">Size</s-table-header>
            <s-table-header>Uploaded</s-table-header>
            <s-table-header listSlot="inline">Delete</s-table-header>
          </s-table-header-row>
          <s-table-body>
            {documents.map((d) => (
              <s-table-row key={d.id}>
                <s-table-cell>{d.title}</s-table-cell>
                <s-table-cell>{d.filename}</s-table-cell>
                <s-table-cell>{size(d.size_bytes)}</s-table-cell>
                <s-table-cell>{d.uploaded_at ? when.format(new Date(d.uploaded_at)) : "—"}</s-table-cell>
                <s-table-cell>
                  {confirming === d.id ? (
                    <s-stack direction="inline" gap="small-200">
                      <s-button
                        tone="critical"
                        loading={deleting === d.id}
                        onClick={() => void remove(d.id)}
                      >
                        Delete
                      </s-button>
                      <s-button variant="tertiary" onClick={() => setConfirming(null)}>
                        Cancel
                      </s-button>
                    </s-stack>
                  ) : (
                    <s-button variant="tertiary" tone="critical" onClick={() => setConfirming(d.id)}>
                      Delete
                    </s-button>
                  )}
                </s-table-cell>
              </s-table-row>
            ))}
          </s-table-body>
        </s-table>
      )}
      {usage && documents.length > 0 && (
        <div className="mq-card-foot">
          {documents.length} of {usage.max_files} documents · {size(usage.used_bytes)} of{" "}
          {size(usage.max_total_bytes)} used
        </div>
      )}
    </section>
  );
}
