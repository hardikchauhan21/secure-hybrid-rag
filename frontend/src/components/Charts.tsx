/** Small SVG charts for the analytics page: stacked bars, lines and horizontal bars, with hover tooltips. */
import { useEffect, useRef, useState, type ReactNode } from "react";

export interface Series {
  key: string;
  label: string;
  color: string;
}

export interface Point {
  label: string; // x label (a date) or row label
  values: Record<string, number | null>;
}

const M = { top: 10, right: 12, bottom: 24, left: 40 };

function useWidth<T extends HTMLElement>(): [React.RefObject<T | null>, number] {
  const ref = useRef<T>(null);
  const [width, setWidth] = useState(600);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const ro = new ResizeObserver(([entry]) => setWidth(Math.max(240, Math.floor(entry.contentRect.width))));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, width];
}

/** A "nice" axis maximum and step: 0, 5, 10… or 0, 20, 40… */
export function niceScale(max: number, ticks = 4): { top: number; step: number } {
  if (max <= 0) return { top: ticks, step: 1 };
  const raw = max / ticks;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) ?? 10 * mag;
  return { top: Math.ceil(max / step) * step, step };
}

const fmtDate = (iso: string) =>
  new Date(`${iso}T00:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });

/** A bar rising from the baseline with 4px rounded top corners. */
function topRounded(x: number, y: number, w: number, h: number, r = 4) {
  const rr = Math.min(r, w / 2, h);
  return `M${x},${y + h}V${y + rr}Q${x},${y} ${x + rr},${y}H${x + w - rr}Q${x + w},${y} ${x + w},${y + rr}V${y + h}Z`;
}

function rightRounded(x: number, y: number, w: number, h: number, r = 4) {
  const rr = Math.min(r, h / 2, w);
  return `M${x},${y}H${x + w - rr}Q${x + w},${y} ${x + w},${y + rr}V${y + h - rr}Q${x + w},${y + h} ${x + w - rr},${y + h}H${x}Z`;
}

function Tooltip({ x, width, children }: { x: number; width: number; children: ReactNode }) {
  const left = x > width * 0.6 ? undefined : x + 14;
  const right = x > width * 0.6 ? width - x + 14 : undefined;
  return <div className="chart-tip" style={{ left, right }}>{children}</div>;
}

export function Legend({ series }: { series: Series[] }) {
  return (
    <div className="legend">
      {series.map((s) => (
        <span key={s.key}><i style={{ background: s.color }} />{s.label}</span>
      ))}
    </div>
  );
}

function YAxis({ top, step, y, width, unit = "" }: { top: number; step: number; y: (v: number) => number;
  width: number; unit?: string }) {
  const ticks = [];
  for (let v = 0; v <= top + 1e-9; v += step) ticks.push(v);
  return (
    <g className="axis">
      {ticks.map((v) => (
        <g key={v}>
          <line x1={M.left} x2={width - M.right} y1={y(v)} y2={y(v)} className={v === 0 ? "baseline" : "grid"} />
          <text x={M.left - 6} y={y(v)} dy="0.32em" textAnchor="end">{Number(v.toFixed(1))}{unit}</text>
        </g>
      ))}
    </g>
  );
}

function XLabels({ data, x, band, height }: { data: Point[]; x: (i: number) => number; band: number;
  height: number }) {
  // about one label per 64px, counted back from the last day so the most recent one is always labelled
  const every = Math.max(1, Math.ceil(data.length / Math.max(2, Math.floor((band * data.length) / 64))));
  return (
    <g className="axis">
      {data.map((d, i) => (data.length - 1 - i) % every === 0 ? (
        <text key={d.label} x={x(i) + band / 2} y={height - 6} textAnchor="middle">{fmtDate(d.label)}</text>
      ) : null)}
    </g>
  );
}

/** Vertical bars per day, stacked by series (in the given order, first at the bottom). */
export function StackedBars({ data, series, height = 220, label }: { data: Point[]; series: Series[];
  height?: number; label: string }) {
  const [ref, width] = useWidth<HTMLDivElement>();
  const [hover, setHover] = useState<number | null>(null);
  const totals = data.map((d) => series.reduce((a, s) => a + (d.values[s.key] ?? 0), 0));
  const { top, step } = niceScale(Math.max(...totals, 1));
  const band = (width - M.left - M.right) / Math.max(1, data.length);
  const barW = Math.max(2, Math.min(28, band * 0.72));
  const x = (i: number) => M.left + i * band;
  const y = (v: number) => M.top + (height - M.top - M.bottom) * (1 - v / top);
  return (
    <div className="chart" ref={ref} onMouseLeave={() => setHover(null)}>
      <svg width={width} height={height} role="img" aria-label={label}>
        <YAxis top={top} step={step} y={y} width={width} />
        {hover !== null && <rect className="hover-band" x={x(hover)} y={M.top} width={band} height={height - M.top - M.bottom} />}
        {data.map((d, i) => {
          let acc = 0;
          const visible = series.filter((s) => (d.values[s.key] ?? 0) > 0);
          return (
            <g key={d.label}>
              {visible.map((s, j) => {
                const v = d.values[s.key] ?? 0;
                const y0 = y(acc), y1 = y(acc + v);
                acc += v;
                const bx = x(i) + (band - barW) / 2;
                return j === visible.length - 1
                  ? <path key={s.key} d={topRounded(bx, y1, barW, y0 - y1)} fill={s.color} className="seg" />
                  : <rect key={s.key} x={bx} y={y1} width={barW} height={y0 - y1} fill={s.color} className="seg" />;
              })}
              <rect x={x(i)} y={M.top} width={band} height={height - M.top - M.bottom} fill="transparent"
                onMouseEnter={() => setHover(i)} />
            </g>
          );
        })}
        <XLabels data={data} x={x} band={band} height={height} />
      </svg>
      {hover !== null && (
        <Tooltip x={x(hover) + band / 2} width={width}>
          <strong>{fmtDate(data[hover].label)}</strong>
          {[...series].reverse().map((s) => (
            <div key={s.key} className="tip-row"><i style={{ background: s.color }} />{s.label}
              <b>{data[hover].values[s.key] ?? 0}</b></div>
          ))}
          <div className="tip-row total">Total<b>{totals[hover]}</b></div>
        </Tooltip>
      )}
    </div>
  );
}

/** Lines per day with a crosshair; gaps where a day has no value. */
export function Lines({ data, series, height = 200, unit = "", label }: { data: Point[]; series: Series[];
  height?: number; unit?: string; label: string }) {
  const [ref, width] = useWidth<HTMLDivElement>();
  const [hover, setHover] = useState<number | null>(null);
  const all = data.flatMap((d) => series.map((s) => d.values[s.key] ?? 0));
  const { top, step } = niceScale(Math.max(...all, 1));
  const endPad = Math.max(...series.map((s) => s.label.length)) * 7 + 14; // room for the end labels
  const band = (width - M.left - M.right - endPad) / Math.max(1, data.length);
  const cx = (i: number) => M.left + i * band + band / 2;
  const y = (v: number) => M.top + (height - M.top - M.bottom) * (1 - v / top);
  const path = (key: string) => {
    let d = "", pen = false;
    data.forEach((p, i) => {
      const v = p.values[key];
      if (v === null || v === undefined) { pen = false; return; }
      d += `${pen ? "L" : "M"}${cx(i).toFixed(1)},${y(v).toFixed(1)}`;
      pen = true;
    });
    return d;
  };
  const last = (key: string) => {
    for (let i = data.length - 1; i >= 0; i--) if (data[i].values[key] != null) return i;
    return -1;
  };
  return (
    <div className="chart" ref={ref} onMouseLeave={() => setHover(null)}>
      <svg width={width} height={height} role="img" aria-label={label}>
        <YAxis top={top} step={step} y={y} width={width - endPad} unit={unit} />
        {hover !== null && <line className="crosshair" x1={cx(hover)} x2={cx(hover)} y1={M.top} y2={height - M.bottom} />}
        {series.map((s) => <path key={s.key} d={path(s.key)} fill="none" stroke={s.color} strokeWidth={2}
          strokeLinejoin="round" strokeLinecap="round" />)}
        {series.map((s) => {
          const i = last(s.key);
          return i < 0 ? null : (
            <text key={s.key} className="end-label" x={cx(i) + 8} y={y(data[i].values[s.key] ?? 0)} dy="0.32em">{s.label}</text>
          );
        })}
        {hover !== null && series.map((s) => data[hover].values[s.key] != null && (
          <circle key={s.key} cx={cx(hover)} cy={y(data[hover].values[s.key] ?? 0)} r={4} fill={s.color}
            stroke="#fff" strokeWidth={2} />
        ))}
        {data.map((d, i) => <rect key={d.label} x={cx(i) - band / 2} y={M.top} width={band}
          height={height - M.top - M.bottom} fill="transparent" onMouseEnter={() => setHover(i)} />)}
        <XLabels data={data} x={(i) => cx(i) - band / 2} band={band} height={height} />
      </svg>
      {hover !== null && (
        <Tooltip x={cx(hover)} width={width}>
          <strong>{fmtDate(data[hover].label)}</strong>
          {series.map((s) => (
            <div key={s.key} className="tip-row"><i style={{ background: s.color }} />{s.label}
              <b>{data[hover].values[s.key] == null ? "–" : `${data[hover].values[s.key]}${unit}`}</b></div>
          ))}
        </Tooltip>
      )}
    </div>
  );
}

/** Horizontal bars per row, stacked by series, total at the end. */
export function HBars({ data, series, label, format = String }: { data: Point[]; series: Series[];
  label: string; format?: (n: number) => string }) {
  const [ref, width] = useWidth<HTMLDivElement>();
  const [hover, setHover] = useState<number | null>(null);
  const longest = Math.max(...data.map((d) => d.label.length), 4);
  const labelW = Math.min(width * 0.5, Math.max(80, longest * 6.6 + 14));
  const row = 26, barH = 14, valueW = 44;
  const height = data.length * row + 4;
  const totals = data.map((d) => series.reduce((a, s) => a + (d.values[s.key] ?? 0), 0));
  const max = Math.max(...totals, 1);
  const scale = (v: number) => ((width - labelW - valueW) * v) / max;
  return (
    <div className="chart" ref={ref} onMouseLeave={() => setHover(null)}>
      <svg width={width} height={height} role="img" aria-label={label}>
        {data.map((d, i) => {
          let acc = 0;
          const visible = series.filter((s) => (d.values[s.key] ?? 0) > 0);
          const yy = i * row + (row - barH) / 2;
          return (
            <g key={d.label}>
              {hover === i && <rect className="hover-band" x={0} y={i * row} width={width} height={row} />}
              <text className="row-label" x={labelW - 10} y={yy + barH / 2} dy="0.32em" textAnchor="end">{d.label}</text>
              {visible.map((s, j) => {
                const v = d.values[s.key] ?? 0;
                const x0 = labelW + scale(acc);
                acc += v;
                const w = scale(v);
                return j === visible.length - 1
                  ? <path key={s.key} d={rightRounded(x0, yy, w, barH)} fill={s.color} className="seg" />
                  : <rect key={s.key} x={x0} y={yy} width={w} height={barH} fill={s.color} className="seg" />;
              })}
              <text className="value" x={labelW + scale(totals[i]) + 6} y={yy + barH / 2} dy="0.32em">{format(totals[i])}</text>
              <rect x={0} y={i * row} width={width} height={row} fill="transparent" onMouseEnter={() => setHover(i)} />
            </g>
          );
        })}
      </svg>
      {hover !== null && series.length > 1 && (
        <Tooltip x={labelW + scale(totals[hover])} width={width}>
          <strong>{data[hover].label}</strong>
          {series.map((s) => (
            <div key={s.key} className="tip-row"><i style={{ background: s.color }} />{s.label}
              <b>{data[hover].values[s.key] ?? 0}</b></div>
          ))}
        </Tooltip>
      )}
    </div>
  );
}

/** The same numbers as a table: for screen readers, and anyone who'd rather read them. */
export function DataTable({ data, series, first }: { data: Point[]; series: Series[]; first: string }) {
  return (
    <div className="chart-table">
      <table className="table compact">
        <thead><tr><th>{first}</th>{series.map((s) => <th key={s.key}>{s.label}</th>)}</tr></thead>
        <tbody>
          {data.map((d) => (
            <tr key={d.label}>
              <td>{/^\d{4}-\d{2}-\d{2}$/.test(d.label) ? fmtDate(d.label) : d.label}</td>
              {series.map((s) => <td key={s.key}>{d.values[s.key] ?? "–"}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
