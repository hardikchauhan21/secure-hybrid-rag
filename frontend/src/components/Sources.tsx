import type { Citation, GuardEvent } from "../api";
import { DeptBadge, LevelBadge } from "./Badges";

export default function Sources({ citations, highlight }: { citations: Citation[]; highlight: number | null }) {
  if (!citations.length) return null;
  return (
    <div className="sources">
      {citations.map((c) => (
        <details key={`${c.n}-${c.id}`} className={`source ${highlight === c.n ? "hl" : ""}`} id={`src-${c.id}`}
          open={highlight === c.n}>
          <summary>
            <span className="num">{c.n}</span>
            <span className="title">{c.title ?? "Untitled"}</span>
            {c.source_type === "web" ? <span className="badge web">web</span> : <DeptBadge dept={c.department} />}
            <LevelBadge level={c.source_type === "web" ? null : c.classification} />
            {c.via_grant && <span className="badge temp" title="You can read this through temporary access">temporary access</span>}
            {c.stale && <span className="badge stale" title={c.stale}>may be out of date</span>}
            <span className="muted small">
              {c.page ? `p.${c.page}` : ""}
              {c.sheet ? `sheet ${c.sheet}` : ""}
              {c.section && !c.sheet ? ` ${c.section}` : ""}
              {c.source_type !== "web" && (c.effective_date || c.updated_at) && (
                <> · {c.version && c.version > 1 ? `v${c.version}, ` : ""}
                  {c.effective_date ? `dated ${c.effective_date}` : `updated ${new Date((c.updated_at ?? 0) * 1000).toLocaleDateString()}`}</>
              )}
            </span>
          </summary>
          <p className="snippet">{c.snippet}</p>
          {c.url && (
            <a href={c.url} target="_blank" rel="noopener noreferrer nofollow">{c.url}</a>
          )}
        </details>
      ))}
    </div>
  );
}

interface Side {
  doc_id: string;
  title: string;
  sentence: string;
  date?: string;
}

/** Notices about the sources themselves: two of them disagree, or one may be out of date. */
export function SourceNotices({ events }: { events: GuardEvent[] }) {
  const conflicts = events.filter((e) => e.type === "sources_disagree") as unknown as
    { a: Side; b: Side; newer?: "a" | "b"; kind?: string; says_replaces?: "a" | "b" }[];
  const stale = events.find((e) => e.type === "stale_source") as unknown as
    { sources: { doc_id: string; title: string; reason: string }[] } | undefined;
  if (!conflicts.length && !stale) return null;
  return (
    <div className="source-notices">
      {conflicts.map((c, i) => (
        <div key={i} className="notice warn">
          <strong>These sources disagree.</strong>
          {(["a", "b"] as const).map((side) => (
            <div key={side} className="side">
              <span className="title">{c[side].title}</span>
              {c[side].date && <span className="muted small"> ({c[side].date})</span>}
              {c.newer === side && <span className="badge newer">newer</span>}: “{c[side].sentence}”
            </div>
          ))}
          {c.says_replaces && (
            <div className="small">
              <strong>{c[c.says_replaces].title}</strong> says it replaces{" "}
              <strong>{c[c.says_replaces === "a" ? "b" : "a"].title}</strong>. Someone who manages both can mark it
              as the new version on the Documents page.
            </div>
          )}
          <span className="muted small">
            {c.kind === "judged" ? "Flagged by the language model, so it may be wrong. " : ""}
            {c.newer ? "The newer document is more likely to be right; " : ""}check with the owner of the documents.
          </span>
        </div>
      ))}
      {stale && (
        <div className="notice warn">
          {stale.sources.map((s) => (
            <div key={s.doc_id}><strong>{s.title}</strong> may be out of date: {s.reason}.</div>
          ))}
        </div>
      )}
    </div>
  );
}
