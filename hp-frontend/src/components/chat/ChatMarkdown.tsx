'use client';

import React from 'react';

/**
 * The cross-account chat's answer: the little Markdown the model writes
 * (headings, **bold**, bullet and numbered lists, tables) with each [n]
 * citation turned into a superscript link to source n below.
 *
 * Built from React elements only - never innerHTML - so nothing in an answer
 * can run as markup.
 */
const CITE_RE = /\[(\d+)\]/g;

function inline(text: string, idPrefix: string, maxSource: number): React.ReactNode[] {
  const out: React.ReactNode[] = [];
  let key = 0;
  // Bold first, then citations inside each piece.
  text.split(/(\*\*[^*]+\*\*)/g).forEach((piece) => {
    const bold = /^\*\*[^*]+\*\*$/.test(piece);
    const body = bold ? piece.slice(2, -2) : piece;
    const parts: React.ReactNode[] = [];
    let cursor = 0;
    for (const m of Array.from(body.matchAll(CITE_RE))) {
      const at = m.index ?? 0;
      const n = Number(m[1]);
      if (at > cursor) parts.push(body.slice(cursor, at));
      if (n >= 1 && n <= maxSource) {
        parts.push(
          <sup key={`c${key++}`} className="ml-0.5">
            <a href={`#${idPrefix}-src-${n}`} title="Jump to this source"
               className="text-hp-navy no-underline hover:underline font-bold px-0.5">{n}</a>
          </sup>,
        );
      }
      cursor = at + m[0].length;
    }
    if (cursor < body.length) parts.push(body.slice(cursor));
    out.push(bold ? <strong key={`b${key++}`} className="font-semibold text-slate-900">{parts}</strong>
      : <React.Fragment key={`t${key++}`}>{parts}</React.Fragment>);
  });
  return out;
}

const cells = (line: string) => line.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
const isRule = (line: string) => /^\s*\|?[\s:|-]+\|?\s*$/.test(line) && line.includes('-');

export function ChatMarkdown({ text, idPrefix, maxSource }:
  { text: string; idPrefix: string; maxSource: number }) {
  const lines = text.split('\n');
  const blocks: React.ReactNode[] = [];
  let i = 0;
  let key = 0;
  const il = (s: string) => inline(s, idPrefix, maxSource);
  while (i < lines.length) {
    const line = lines[i];
    const t = line.trim();
    if (!t || t === '---') { i++; continue; }
    if (t.startsWith('|') && i + 1 < lines.length && isRule(lines[i + 1])) {
      const head = cells(t);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith('|')) rows.push(cells(lines[i++]));
      blocks.push(
        <div key={key++} className="overflow-x-auto my-2">
          <table className="text-[11px] border-collapse min-w-full">
            <thead><tr>{head.map((h, j) => (
              <th key={j} className="text-left font-semibold text-slate-700 bg-slate-50 border border-slate-200 px-2 py-1">{il(h)}</th>
            ))}</tr></thead>
            <tbody>{rows.map((r, ri) => (
              <tr key={ri}>{r.map((c, j) => (
                <td key={j} className="align-top border border-slate-200 px-2 py-1 text-slate-700">{il(c)}</td>
              ))}</tr>
            ))}</tbody>
          </table>
        </div>,
      );
      continue;
    }
    const heading = /^(#{1,6})\s+(.*)$/.exec(t);
    if (heading) {
      blocks.push(<p key={key++} className="mt-3 mb-1 text-[13px] font-bold text-slate-900">{il(heading[2])}</p>);
      i++;
      continue;
    }
    if (/^([*-]|\d+\.)\s+/.test(t)) {
      const ordered = /^\d+\./.test(t);
      const items: { depth: number; text: string }[] = [];
      while (i < lines.length && /^\s*([*-]|\d+\.)\s+/.test(lines[i])) {
        const depth = (lines[i].match(/^\s*/)?.[0].length ?? 0) >= 2 ? 1 : 0;
        items.push({ depth, text: lines[i].trim().replace(/^([*-]|\d+\.)\s+/, '') });
        i++;
      }
      const List = ordered ? 'ol' : 'ul';
      blocks.push(
        <List key={key++} className={`${ordered ? 'list-decimal' : 'list-disc'} pl-5 my-1 space-y-0.5`}>
          {items.map((it, j) => <li key={j} className={it.depth ? 'ml-4' : ''}>{il(it.text)}</li>)}
        </List>,
      );
      continue;
    }
    blocks.push(<p key={key++} className="my-1">{il(t)}</p>);
    i++;
  }
  return <div className="text-xs leading-relaxed text-slate-700">{blocks}</div>;
}
