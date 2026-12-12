'use client';

import React, { useState } from 'react';
import Link from 'next/link';
import { FileText } from 'lucide-react';
import { dashboardHref } from '@/lib/accountSelection';
import { blockCites, mergeCites, stripCites } from './citations';
import { ACROSS_LABEL, Source, cleanSection } from './sources';

/**
 * The cross-account chat's answer: the little Markdown the model writes
 * (headings, **bold**, bullet and numbered lists, tables), shown as plain text
 * with no [n] markers. A paragraph, list item or table that cites sources ends
 * with one small chip ("2 sources"); clicking it opens a compact panel right
 * under that block. One panel is open at a time. Nothing reacts to hover.
 *
 * Built from React elements only - never innerHTML - so nothing in an answer
 * can run as markup.
 */
interface Ctx {
  idPrefix: string; sources: Source[]; linkable: (accountId: string) => boolean;
  openKey: string | null; toggle: (key: string) => void;
}

function Chip({ ns, k, ctx }: { ns: number[]; k: string; ctx: Ctx }) {
  const open = ctx.openKey === k;
  const label = `${ns.length} source${ns.length === 1 ? '' : 's'}`;
  return (
    <button type="button" onClick={() => ctx.toggle(k)} aria-expanded={open}
      aria-controls={open ? `${ctx.idPrefix}-panel-${k}` : undefined} aria-label={`${open ? 'Hide' : 'Show'} ${label}`}
      className="ml-1.5 inline-flex items-center gap-1 align-middle whitespace-nowrap rounded-full border border-slate-200 bg-white px-1.5 py-px text-[10px] font-medium text-slate-400 transition-colors hover:border-slate-300 hover:text-slate-600 focus:outline-none focus-visible:ring-2 focus-visible:ring-hp-navy/50">
      <FileText className="h-[11px] w-[11px]" aria-hidden="true" />{label}
    </button>
  );
}

function Panel({ ns, k, ctx }: { ns: number[]; k: string; ctx: Ctx }) {
  if (ctx.openKey !== k) return null;
  const srcs = ns.map((n) => ctx.sources.find((s) => s.n === n)).filter((s): s is Source => !!s);
  const groups = new Map<string, Source[]>();
  for (const s of srcs) {
    const g = s.account_id ? `a:${s.account_id}` : 'across';
    groups.set(g, [...(groups.get(g) ?? []), s]);
  }
  const row = (s: Source, lead: string | null) => {
    const linked = !!s.account_id && ctx.linkable(s.account_id);
    return (
      <li key={s.n} className="flex items-start justify-between gap-2 min-w-0">
        <div className="min-w-0 text-[11px]">
          <p className="truncate">
            {lead !== null && <span className="font-semibold text-slate-700">{lead}<span className="text-slate-400"> · </span></span>}
            <span className="text-slate-600">{cleanSection(s.section)}</span>
          </p>
          {s.item && <p className="truncate text-[10px] text-slate-400" title={s.item}>{s.item}</p>}
        </div>
        {linked && (
          <Link href={dashboardHref(s.account_id, s.feature_key || undefined)}
            className="flex-shrink-0 rounded-sm text-[10px] font-bold text-hp-navy hover:underline focus:outline-none focus-visible:ring-2 focus-visible:ring-hp-navy/50">
            Open ↗
          </Link>
        )}
      </li>
    );
  };
  return (
    <div id={`${ctx.idPrefix}-panel-${k}`} role="region" aria-label="Sources for this part of the answer"
      className="mt-1.5 mb-2 rounded-lg border border-slate-200 bg-slate-50/60 px-3 py-2 text-left font-normal">
      <ul className="space-y-1.5">
        {Array.from(groups.values()).map((items) => {
          const name = items[0].account_id ? items[0].account : ACROSS_LABEL;
          if (items.length === 1) return row(items[0], name);
          return (
            <li key={items[0].n} className="min-w-0">
              <p className="truncate text-[11px] font-semibold text-slate-700">{name}</p>
              <ul className="mt-0.5 space-y-1 pl-2">{items.map((s) => row(s, null))}</ul>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** Render text with **bold** toggling; `st.bold` carries across segments so a claim may cut a bold span. */
function boldRun(text: string, st: { bold: boolean; key: number }): React.ReactNode[] {
  return text.split('**').flatMap((piece, i) => {
    if (i > 0) st.bold = !st.bold;
    if (!piece) return [];
    return [st.bold
      ? <strong key={`b${st.key++}`} className="font-semibold text-slate-900">{piece}</strong>
      : <React.Fragment key={`t${st.key++}`}>{piece}</React.Fragment>];
  });
}

function inline(text: string): React.ReactNode[] {
  const st = { bold: false, key: 0 };
  return [<React.Fragment key="t">{boldRun(stripCites(text), st)}</React.Fragment>];
}

const cells = (line: string) => line.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
const isRule = (line: string) => /^\s*\|?[\s:|-]+\|?\s*$/.test(line) && line.includes('-');

export function ChatMarkdown({ text, idPrefix, maxSource, sources = [], linkable = () => false }:
  { text: string; idPrefix: string; maxSource?: number; sources?: Source[];
    linkable?: (accountId: string) => boolean }) {
  const [openKey, setOpenKey] = useState<string | null>(null);
  const lines = text.split('\n');
  const blocks: React.ReactNode[] = [];
  let i = 0;
  let key = 0;
  let carry: number[] = [];   // citations in a heading join the next block's chip
  const max = maxSource ?? sources.length;
  const ctx: Ctx = { idPrefix, sources, linkable, openKey, toggle: (k) => setOpenKey((p) => (p === k ? null : k)) };
  const take = (raw: string) => { const ns = mergeCites(carry, blockCites(raw, max)); carry = []; return ns; };
  while (i < lines.length) {
    const line = lines[i];
    const t = line.trim();
    if (!t || t === '---') { i++; continue; }
    if (t.startsWith('|') && i + 1 < lines.length && isRule(lines[i + 1])) {
      const head = cells(t);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].trim().startsWith('|')) rows.push(cells(lines[i++]));
      const ns = take([...head, ...rows.flat()].join(' '));
      const k = `b${key}`;
      blocks.push(
        <div key={key++} className="my-2">
          <div className="overflow-x-auto">
            <table className="text-[11px] border-collapse min-w-full">
              <thead><tr>{head.map((h, j) => (
                <th key={j} className="text-left font-semibold text-slate-700 bg-slate-50 border border-slate-200 px-2 py-1">{inline(h)}</th>
              ))}</tr></thead>
              <tbody>{rows.map((r, ri) => (
                <tr key={ri}>{r.map((c, j) => (
                  <td key={j} className="align-top border border-slate-200 px-2 py-1 text-slate-700">{inline(c)}</td>
                ))}</tr>
              ))}</tbody>
            </table>
          </div>
          {ns.length > 0 && <div className="mt-1"><Chip ns={ns} k={k} ctx={ctx} /></div>}
          {ns.length > 0 && <Panel ns={ns} k={k} ctx={ctx} />}
        </div>,
      );
      continue;
    }
    const heading = /^(#{1,6})\s+(.*)$/.exec(t);
    if (heading) {
      carry = mergeCites(carry, blockCites(heading[2], max));
      blocks.push(<p key={key++} className="mt-3 mb-1 text-[13px] font-bold text-slate-900">{inline(heading[2])}</p>);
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
      const listKey = key++;
      blocks.push(
        <List key={listKey} className={`${ordered ? 'list-decimal' : 'list-disc'} pl-5 my-1 space-y-0.5`}>
          {items.map((it, j) => {
            const ns = take(it.text);
            const k = `b${listKey}-${j}`;
            return (
              <li key={j} className={it.depth ? 'ml-4' : ''}>
                {inline(it.text)}{ns.length > 0 && <Chip ns={ns} k={k} ctx={ctx} />}
                <Panel ns={ns} k={k} ctx={ctx} />
              </li>
            );
          })}
        </List>,
      );
      continue;
    }
    const ns = take(t);
    const k = `b${key}`;
    blocks.push(
      <div key={key++} className="my-1">
        <p>{inline(t)}{ns.length > 0 && <Chip ns={ns} k={k} ctx={ctx} />}</p>
        <Panel ns={ns} k={k} ctx={ctx} />
      </div>,
    );
    i++;
  }
  return <div className="text-xs leading-relaxed text-slate-700">{blocks}</div>;
}
