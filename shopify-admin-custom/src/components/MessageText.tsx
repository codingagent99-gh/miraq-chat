import type { ReactNode } from "react";

// **bold** and [text](https://…): the marks MiraQ's replies use.
const MARKS = /\*\*(.+?)\*\*|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g;

/** A reply as the shopper saw it: bold and links, everything else as written. */
export default function MessageText({ text }: { text: string }) {
  const parts: ReactNode[] = [];
  let from = 0;
  for (const m of text.matchAll(MARKS)) {
    parts.push(text.slice(from, m.index));
    parts.push(
      m[1] !== undefined ? (
        <b key={m.index}>{m[1]}</b>
      ) : (
        <a key={m.index} href={m[3]} target="_blank" rel="noreferrer">
          {m[2]}
        </a>
      ),
    );
    from = m.index + m[0].length;
  }
  parts.push(text.slice(from));
  return <>{parts}</>;
}
