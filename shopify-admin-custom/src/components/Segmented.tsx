interface Props<T> {
  /** What the choice is about, for screen readers. */
  label: string;
  options: { value: T; label: string }[];
  value: T;
  onChange: (value: T) => void;
}

/** A row of choices with one picked, e.g. All · Website · Instagram. */
export default function Segmented<T extends string | number | null>({ label, options, value, onChange }: Props<T>) {
  return (
    <div className="mq-segmented" role="group" aria-label={label}>
      {options.map((o) => (
        <button
          key={String(o.value)}
          type="button"
          aria-pressed={o.value === value}
          onClick={() => {
            if (o.value !== value) onChange(o.value);
          }}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}
