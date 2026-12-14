'use client';

import React, { useMemo, useState } from 'react';
import Link from 'next/link';
import { dashboardHref } from '@/lib/accountSelection';
import { Activity, ExternalLink, LayoutGrid, MessageSquare, Search, Zap } from 'lucide-react';

export interface SummaryPlay {
  category: string; title: string; priority: string; products: string[];
  /** source_url: the article the News & Signals page links, '' when none.
   *  page: the dashboard page that shows this evidence, '' when none. */
  evidence: { quote: string; statement: string; kind: string;
              source_url?: string; source_label?: string; page?: string } | null;
}
export interface SummaryRow {
  id: string; name: string; country: string;
  urgency_score: number | null; urgency_max_score: number | null;
  plays: SummaryPlay[];
  latest_signal: { headline: string; date: string } | null;
}

/** The link's host, for a source with no publisher name. */
function hostLabel(href: string): string {
  try { return new URL(href).hostname.replace(/^www\./, ''); } catch { return ''; }
}

type SortKey = 'urgency_desc' | 'urgency_asc' | 'latest' | 'name';
const SORTS: { key: SortKey; label: string }[] = [
  { key: 'urgency_desc', label: 'Urgency · high to low' },
  { key: 'urgency_asc', label: 'Urgency · low to high' },
  { key: 'latest', label: 'Latest signal' },
  { key: 'name', label: 'Account name · A–Z' },
];

const PRIORITY_STYLE: Record<string, string> = {
  critical: 'bg-red-50 text-red-700 border-red-200',
  high: 'bg-amber-50 text-amber-800 border-amber-200',
  medium: 'bg-sky-50 text-sky-800 border-sky-200',
  low: 'bg-slate-50 text-slate-600 border-slate-200',
};

function initials(name: string) {
  return name.replace(/\s+-\s+[A-Z]{2}$/, '').split(/\s+/).filter(Boolean).slice(0, 2)
    .map((w) => w[0]).join('').toUpperCase();
}

function scoreStyle(score: number) {
  if (score >= 65) return 'bg-red-50 text-red-700 border-red-200';
  if (score >= 55) return 'bg-amber-50 text-amber-800 border-amber-200';
  return 'bg-slate-50 text-slate-700 border-slate-200';
}

/**
 * The consolidated My Accounts table: every account the user may open, with
 * its HP products, the relevant HP plays (the Opportunity Map's first two, in
 * dashboard order), the evidence behind each and the urgency score. An
 * account name opens that account's dashboard; ticked accounts can be taken
 * into the combined Strategy Chat.
 */
export function AccountSummary({ rows, selected, onSelect, onChat }: {
  rows: SummaryRow[];
  selected: Set<string>;
  onSelect: (next: Set<string>) => void;
  onChat: () => void;
}) {
  const [query, setQuery] = useState('');
  const [category, setCategory] = useState('All');
  const [sort, setSort] = useState<SortKey>('urgency_desc');

  const categories = useMemo(() => {
    const seen = new Set<string>();
    rows.forEach((r) => r.plays.forEach((p) => p.category && seen.add(p.category)));
    return ['All', ...Array.from(seen).sort()];
  }, [rows]);

  const shown = useMemo(() => {
    const q = query.trim().toLowerCase();
    const list = rows
      .filter((r) => !q || r.name.toLowerCase().includes(q))
      .filter((r) => category === 'All' || r.plays.some((p) => p.category === category));
    const score = (r: SummaryRow) => (r.urgency_score ?? -1);
    return [...list].sort((a, b) => {
      if (sort === 'urgency_desc') return score(b) - score(a) || a.name.localeCompare(b.name);
      if (sort === 'urgency_asc') {
        // Unscored accounts last either way: no score is not a low score.
        if (a.urgency_score == null || b.urgency_score == null) return a.urgency_score == null ? 1 : -1;
        return score(a) - score(b);
      }
      if (sort === 'latest') return (b.latest_signal?.date || '').localeCompare(a.latest_signal?.date || '');
      return a.name.localeCompare(b.name);
    });
  }, [rows, query, category, sort]);

  const scored = rows.filter((r) => r.urgency_score != null).length;
  const critical = rows.filter((r) => r.plays.some((p) => p.priority.toLowerCase() === 'critical')).length;
  const allShownSelected = shown.length > 0 && shown.every((r) => selected.has(r.id));

  const toggle = (id: string) => {
    const next = new Set(selected);
    if (next.has(id)) next.delete(id); else next.add(id);
    onSelect(next);
  };
  const toggleShown = () => {
    const next = new Set(selected);
    shown.forEach((r) => (allShownSelected ? next.delete(r.id) : next.add(r.id)));
    onSelect(next);
  };

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
        {[
          { Icon: LayoutGrid, value: rows.length, label: 'Accessible accounts', tone: 'bg-sky-50 text-hp-navy' },
          { Icon: Activity, value: scored, label: 'Accounts with an urgency score', tone: 'bg-emerald-50 text-emerald-700' },
          { Icon: Zap, value: critical, label: 'Accounts with a Critical HP play', tone: 'bg-amber-50 text-amber-700' },
        ].map(({ Icon, value, label, tone }) => (
          <div key={label} className="bg-white rounded-2xl border border-slate-200 shadow-sm p-4 flex items-center gap-3">
            <div className={`w-10 h-10 rounded-xl flex items-center justify-center ${tone}`}><Icon className="w-5 h-5" /></div>
            <div>
              <div className="text-xl font-extrabold text-slate-900 leading-none">{value}</div>
              <div className="text-xs text-slate-500 mt-1">{label}</div>
            </div>
          </div>
        ))}
      </div>

      <div className="bg-white rounded-2xl border border-slate-200 shadow-sm overflow-hidden">
        <div className="p-4 space-y-3 border-b border-slate-100">
          <div>
            <h2 className="text-base font-extrabold text-slate-900">Account summary</h2>
            <p className="text-xs text-slate-500">The relevant HP plays come from each account&apos;s Opportunity Map, with the evidence behind them.</p>
          </div>
          <div className="flex flex-col md:flex-row md:items-center justify-between gap-3">
            <div className="relative md:w-80">
              <Search className="w-4 h-4 text-slate-400 absolute left-3 top-1/2 -translate-y-1/2" />
              <input type="search" value={query} onChange={(e) => setQuery(e.target.value)}
                placeholder="Search accounts" aria-label="Search accounts"
                className="w-full pl-9 pr-3 py-2 text-xs border border-slate-300 rounded-xl focus:outline-none focus:ring-2 focus:ring-hp-navy/30" />
            </div>
            <label className="flex items-center gap-2 text-xs text-slate-600">
              Sort by
              <select value={sort} onChange={(e) => setSort(e.target.value as SortKey)}
                className="text-xs border border-slate-300 rounded-xl px-2.5 py-2 bg-white focus:outline-none focus:ring-2 focus:ring-hp-navy/30">
                {SORTS.map((s) => <option key={s.key} value={s.key}>{s.label}</option>)}
              </select>
            </label>
          </div>
          <div className="flex flex-wrap gap-2">
            {categories.map((c) => (
              <button key={c} type="button" onClick={() => setCategory(c)}
                className={`text-xs font-bold px-3 py-1.5 rounded-full border transition ${category === c
                  ? 'bg-sky-50 border-sky-300 text-hp-navy' : 'bg-white border-slate-200 text-slate-700 hover:border-slate-300'}`}>
                {c === 'All' ? 'All products' : c}
              </button>
            ))}
          </div>
        </div>

        <div className="flex items-center justify-between gap-3 px-4 py-2.5 bg-slate-50 border-b border-slate-100 text-xs">
          <span className="text-slate-600">{selected.size} selected</span>
          <div className="flex items-center gap-3">
            <label className="inline-flex items-center gap-1.5 text-slate-700 cursor-pointer">
              <input type="checkbox" checked={allShownSelected} onChange={toggleShown} className="rounded" />
              Select visible
            </label>
            <button type="button" onClick={() => onSelect(new Set())} disabled={selected.size === 0}
              className="font-bold text-hp-navy disabled:opacity-40">Clear selection</button>
            <button type="button" onClick={onChat} disabled={selected.size === 0}
              className="inline-flex items-center gap-1.5 font-bold text-white bg-hp-navy rounded-xl px-3 py-2 disabled:opacity-40">
              <MessageSquare className="w-3.5 h-3.5" /> Chat with selected
            </button>
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full text-xs">
            <thead>
              <tr className="text-left text-[10px] font-extrabold uppercase tracking-wider text-slate-500 border-b border-slate-200">
                <th className="w-8 px-4 py-3" />
                <th className="px-3 py-3 min-w-[200px]">Account name</th>
                <th className="px-3 py-3 min-w-[150px]">HP products and solutions</th>
                <th className="px-3 py-3 min-w-[220px]">Relevant HP play</th>
                <th className="px-3 py-3 min-w-[260px]">Supporting evidence</th>
                <th className="px-3 py-3 text-right">Urgency score</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((r) => {
                const plays = r.plays.length ? r.plays : [null];
                return plays.map((p, i) => (
                  <tr key={`${r.id}-${i}`} className={`align-top ${i === plays.length - 1 ? 'border-b border-slate-100' : ''}`}>
                    {i === 0 && (
                      <>
                        <td rowSpan={plays.length} className="px-4 py-4">
                          <input type="checkbox" checked={selected.has(r.id)} onChange={() => toggle(r.id)}
                            aria-label={`Select ${r.name}`} className="rounded" />
                        </td>
                        <td rowSpan={plays.length} className="px-3 py-4">
                          <div className="flex items-start gap-2.5">
                            <span className="w-8 h-8 rounded-lg bg-sky-50 text-hp-navy text-[10px] font-extrabold flex items-center justify-center flex-shrink-0">
                              {initials(r.name)}
                            </span>
                            <div>
                              <Link href={dashboardHref(r.id)} className="font-bold text-hp-navy underline underline-offset-2 hover:text-slate-900">
                                {r.name}
                              </Link>
                              {r.country && <div className="text-[11px] text-slate-500 mt-0.5">{r.country}</div>}
                            </div>
                          </div>
                        </td>
                      </>
                    )}
                    <td className="px-3 py-4">
                      <div className="flex flex-wrap gap-1">
                        {(p?.products.length ? p.products : p ? [p.category] : []).map((x) => (
                          <span key={x} className="px-2 py-0.5 rounded-md bg-sky-50 text-hp-navy font-semibold text-[11px]">{x}</span>
                        ))}
                      </div>
                    </td>
                    <td className="px-3 py-4 text-slate-800 leading-relaxed">
                      {p && (
                        <>
                          {p.priority && (
                            <span className={`inline-block mb-1 px-2 py-0.5 rounded-md border text-[10px] font-bold ${PRIORITY_STYLE[p.priority.toLowerCase()] || PRIORITY_STYLE.low}`}>
                              {p.priority}
                            </span>
                          )}
                          <div>{p.title}</div>
                        </>
                      )}
                    </td>
                    <td className="px-3 py-4 leading-relaxed">
                      {p?.evidence && (
                        <>
                          <span className="inline-block mb-1 px-2 py-0.5 rounded-md bg-emerald-50 text-emerald-700 text-[10px] font-bold">{p.evidence.kind}</span>
                          <div className="font-semibold text-slate-900">{p.evidence.quote}</div>
                          {p.evidence.statement && <div className="text-slate-600 mt-0.5">{p.evidence.statement}</div>}
                          {(p.evidence.source_url || p.evidence.page) && (
                            <div className="flex flex-wrap gap-x-3 gap-y-1 mt-1.5 text-[11px] font-semibold">
                              {p.evidence.source_url && (
                                <a href={p.evidence.source_url} target="_blank" rel="noopener noreferrer"
                                   title={p.evidence.source_url}
                                   className="inline-flex items-center gap-1 text-hp-blue hover:underline">
                                  Source: {p.evidence.source_label || hostLabel(p.evidence.source_url) || 'article'}
                                  <ExternalLink className="w-3 h-3" />
                                </a>
                              )}
                              {p.evidence.page && (
                                <Link href={dashboardHref(r.id, p.evidence.page)}
                                      className="text-slate-500 hover:text-hp-blue hover:underline">
                                  View in dashboard
                                </Link>
                              )}
                            </div>
                          )}
                        </>
                      )}
                      {i === 0 && r.latest_signal && (
                        <div className="text-[10.5px] text-slate-400 mt-1.5">Latest signal {r.latest_signal.date}</div>
                      )}
                    </td>
                    {i === 0 && (
                      <td rowSpan={plays.length} className="px-3 py-4 text-right">
                        {r.urgency_score != null ? (
                          <span className={`inline-block px-2 py-1 rounded-md border font-extrabold whitespace-nowrap ${scoreStyle(r.urgency_score)}`}>
                            {r.urgency_score} / {r.urgency_max_score ?? 100}
                          </span>
                        ) : (
                          <span className="text-[11px] text-slate-500 whitespace-nowrap">Not scored</span>
                        )}
                      </td>
                    )}
                  </tr>
                ));
              })}
            </tbody>
          </table>
        </div>
        <div className="px-4 py-3 text-[11px] text-slate-500 border-t border-slate-100">
          Showing {shown.length} of {rows.length} accessible accounts
        </div>
      </div>
    </div>
  );
}
