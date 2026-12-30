import { Fragment, type ReactNode } from "react";

/** Tiny, safe markdown subset: paragraphs, bullet lists, **bold**, `code` and [n] citation chips.
 *  Everything is rendered as React text nodes – no innerHTML, so model output cannot inject markup. */
function inline(text: string, onCite: (n: number) => void, key: string): ReactNode[] {
  const parts = text.split(/(\*\*[^*]+\*\*|`[^`]+`|\[\d{1,2}\])/g);
  return parts.map((p, i) => {
    const k = `${key}-${i}`;
    if (/^\*\*[^*]+\*\*$/.test(p)) return <strong key={k}>{p.slice(2, -2)}</strong>;
    if (/^`[^`]+`$/.test(p)) return <code key={k}>{p.slice(1, -1)}</code>;
    const m = p.match(/^\[(\d{1,2})\]$/);
    if (m) {
      const n = Number(m[1]);
      return (
        <button key={k} className="cite" onClick={() => onCite(n)} title={`Show source ${n}`}>
          {n}
        </button>
      );
    }
    return <Fragment key={k}>{p}</Fragment>;
  });
}

export default function AnswerText({ text, onCite }: { text: string; onCite: (n: number) => void }) {
  const blocks: ReactNode[] = [];
  let list: string[] = [];
  const flush = (i: number) => {
    if (list.length) {
      blocks.push(
        <ul key={`ul-${i}`}>
          {list.map((li, j) => (
            <li key={j}>{inline(li, onCite, `li-${i}-${j}`)}</li>
          ))}
        </ul>,
      );
      list = [];
    }
  };
  text.split("\n").forEach((line, i) => {
    const bullet = line.match(/^\s*(?:[-*•]|\d+[.)])\s+(.*)$/);
    if (bullet) {
      list.push(bullet[1]);
      return;
    }
    flush(i);
    if (line.trim()) blocks.push(<p key={`p-${i}`}>{inline(line, onCite, `p-${i}`)}</p>);
  });
  flush(-1);
  return <div className="answer">{blocks}</div>;
}
