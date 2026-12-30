import { useState } from "react";
import type { PointerEvent } from "react";

interface Props {
  /** "YYYY-MM-DD", oldest first. */
  points: { date: string; value: number }[];
  /** e.g. ["conversation", "conversations"]. */
  unit: [string, string];
}

const W = 600;
const H = 180;
const dayFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });

/** The date as written, not shifted to the browser's time zone. */
function dayLabel(date: string): string {
  const [y, m, d] = date.split("-").map(Number);
  return dayFormat.format(new Date(y, m - 1, d));
}

/** Whole-number gridlines from 0: a round step that needs at most 4 of them. */
function scale(max: number): { top: number; ticks: number[] } {
  let step = 1;
  for (let size = 1; ; size *= 10) {
    const fits = [1, 2, 5].map((n) => n * size).find((n) => n * 4 >= max);
    if (fits) {
      step = fits;
      break;
    }
  }
  const lines = Math.max(1, Math.ceil(max / step));
  return { top: lines * step, ticks: Array.from({ length: lines + 1 }, (_, i) => i * step) };
}

/** One value per day as a line; pointing at a day shows its number. */
export default function LineChart({ points, unit }: Props) {
  const [active, setActive] = useState<number | null>(null);
  const max = Math.max(0, ...points.map((p) => p.value));
  const { top, ticks } = scale(max);
  const x = (i: number) => (points.length > 1 ? i / (points.length - 1) : 0);
  const y = (value: number) => 1 - value / top;
  const line = points
    .map((p, i) => `${i ? "L" : "M"}${(x(i) * W).toFixed(1)} ${(y(p.value) * H).toFixed(1)}`)
    .join("");
  const last = points.length - 1;
  const middle = Math.floor(last / 2);
  const busiest = points.reduce((best, p) => (p.value > best.value ? p : best), points[0]);

  const point = (event: PointerEvent<HTMLDivElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    const at = Math.round(((event.clientX - box.left) / box.width) * last);
    setActive(Math.min(last, Math.max(0, at)));
  };
  const shown = active !== null ? points[active] : undefined;
  const count = (n: number) => `${n} ${n === 1 ? unit[0] : unit[1]}`;

  return (
    <div className="mq-chart">
      <div className="mq-chart-y" aria-hidden="true">
        {ticks.map((t) => (
          <span key={t} style={{ top: `${y(t) * 100}%` }}>
            {t}
          </span>
        ))}
      </div>
      <div className="mq-chart-plot" onPointerMove={point} onPointerDown={point} onPointerLeave={() => setActive(null)}>
        <svg
          viewBox={`0 0 ${W} ${H}`}
          preserveAspectRatio="none"
          role="img"
          aria-label={`${unit[1]} per day, ${dayLabel(points[0].date)} to ${dayLabel(points[last].date)}. Busiest: ${dayLabel(busiest.date)}, ${count(busiest.value)}.`}
        >
          {ticks.map((t) => (
            <path key={t} className={t === 0 ? "mq-chart-base" : "mq-chart-grid"} d={`M0 ${y(t) * H}H${W}`} />
          ))}
          <path className="mq-chart-area" d={`${line}L${W} ${H}L0 ${H}Z`} />
          <path className="mq-chart-line" d={line} />
        </svg>
        {active !== null && shown && (
          <>
            <span className="mq-chart-guide" style={{ left: `${x(active) * 100}%` }} />
            <span className="mq-chart-dot" style={{ left: `${x(active) * 100}%`, top: `${y(shown.value) * 100}%` }} />
            <span
              className="mq-chart-tip"
              style={{ left: `${x(active) * 100}%`, transform: `translateX(${-x(active) * 100}%)` }}
            >
              <b>{count(shown.value)}</b> {dayLabel(shown.date)}
            </span>
          </>
        )}
      </div>
      <div className="mq-chart-x" aria-hidden="true">
        <span>{dayLabel(points[0].date)}</span>
        <span>{dayLabel(points[middle].date)}</span>
        <span>{dayLabel(points[last].date)}</span>
      </div>
    </div>
  );
}
