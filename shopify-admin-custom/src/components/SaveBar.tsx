import { useEffect } from "react";

interface Props {
  /** Unique per form on the page. */
  id: string;
  /** Show the bar: the form has unsaved changes. */
  dirty: boolean;
  saving: boolean;
  /** False while the form has a validation error. */
  canSave: boolean;
  onSave: () => void;
  onDiscard: () => void;
}

/**
 * The Shopify admin contextual save bar ("Unsaved changes · Discard · Save")
 * for one form. App Bridge also asks before leaving the page while it shows.
 */
export default function SaveBar({ id, dirty, saving, canSave, onSave, onDiscard }: Props) {
  useEffect(() => {
    void (dirty ? shopify.saveBar.show(id) : shopify.saveBar.hide(id));
  }, [id, dirty]);

  // Leaving the page (unmount) never leaves the bar behind.
  useEffect(
    () => () => {
      void shopify.saveBar.hide(id);
    },
    [id],
  );

  return (
    <ui-save-bar id={id}>
      <button
        variant="primary"
        loading={saving ? "" : undefined}
        disabled={!canSave || saving}
        onClick={onSave}
      ></button>
      <button disabled={saving} onClick={onDiscard}></button>
    </ui-save-bar>
  );
}
