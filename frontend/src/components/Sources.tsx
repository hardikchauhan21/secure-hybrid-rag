import type { Citation } from "../api";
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
            <span className="muted small">
              {c.page ? `p.${c.page}` : ""}
              {c.sheet ? `sheet ${c.sheet}` : ""}
              {c.section && !c.sheet ? ` ${c.section}` : ""}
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
