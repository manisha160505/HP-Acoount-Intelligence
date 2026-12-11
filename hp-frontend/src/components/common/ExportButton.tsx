'use client';

import React, { useEffect, useRef, useState } from 'react';
import { Download, FileSpreadsheet, FileText, Layers, Loader2, Users } from 'lucide-react';
import api from '@/services/api';
import logger, { toErrorField } from '@/lib/logger';
import { ACTION_FAILED } from '@/lib/uiCopy';

/** Pages the backend exports (EXPORTABLE_FEATURES in services/export/tables.py), in sidebar order. */
const EXPORTABLE_PAGES: [string, string][] = [
  ['executive_dashboard', 'Executive Dashboard'], ['recent_news_signals', 'Live Signals'],
  ['intent_demand_signals', 'Intent & Demand Signals'], ['stakeholder_map', 'Stakeholder Map'],
  ['solution_narrative_opportunity_map', 'Opportunity Map'], ['tech_landscape', 'Technographic Map'],
  ['objection_playbook', 'Objection Playbook'],
];
export const EXPORTABLE_FEATURES = new Set(EXPORTABLE_PAGES.map(([k]) => k));

interface Choice {
  label: string;
  hint: string;
  icon: React.ReactNode;
  params: Record<string, string>;
}

const MENU_WIDTH = 300;

/** The file name the server chose: `filename*` (UTF-8, any account name) first, then `filename`. */
function filenameFrom(disposition: string | undefined, fallback: string): string {
  const utf8 = /filename\*=UTF-8''([^;]+)/i.exec(disposition || '');
  if (utf8) {
    try {
      return decodeURIComponent(utf8[1].trim());
    } catch { /* malformed: use the plain name */ }
  }
  const m = /filename="?([^";]+)"?/i.exec(disposition || '');
  return m ? m[1] : fallback;
}

/**
 * The Export button in the dashboard header: this page or every page of the
 * current account, as Excel or CSV; on the Executive Dashboard also every
 * account the user can see. The file is built by GET /export, which checks
 * access the same way the page does.
 */
export function ExportButton({ accountId, accountName, featureKey, featureLabel }: {
  accountId: string; accountName: string; featureKey: string; featureLabel: string;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const button = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const [pos, setPos] = useState({ top: 0, left: 0 });

  useEffect(() => {
    if (!open) return;
    const close = (e: Event) => {
      if (e.type === 'keydown' && (e as KeyboardEvent).key !== 'Escape') return;
      if (e.type === 'mousedown' && (menu.current?.contains(e.target as Node)
          || button.current?.contains(e.target as Node))) return;
      setOpen(false);
    };
    window.addEventListener('mousedown', close);
    window.addEventListener('keydown', close);
    window.addEventListener('resize', close);
    return () => {
      window.removeEventListener('mousedown', close);
      window.removeEventListener('keydown', close);
      window.removeEventListener('resize', close);
    };
  }, [open]);

  if (!EXPORTABLE_FEATURES.has(featureKey) || !accountId) return null;

  const choices: Choice[] = [
    { label: `${featureLabel} · Excel`, hint: `This page for ${accountName}`,
      icon: <FileSpreadsheet className="w-4 h-4" />,
      params: { account_ids: accountId, features: featureKey, format: 'xlsx' } },
    { label: `${featureLabel} · CSV`, hint: 'This page, one CSV per section (zip)',
      icon: <FileText className="w-4 h-4" />,
      params: { account_ids: accountId, features: featureKey, format: 'csv' } },
    { label: 'All pages · Excel', hint: `Every page for ${accountName}`,
      icon: <Layers className="w-4 h-4" />,
      params: { account_ids: accountId, format: 'xlsx' } },
  ];
  // Every account the user can see, one page per file (all pages for all
  // accounts at once is too large for one request; the backend refuses it).
  const allAccounts: Choice[] = featureKey === 'executive_dashboard'
    ? EXPORTABLE_PAGES.map(([key, label]) => ({
      label, hint: '', icon: <Users className="w-4 h-4" />,
      params: { features: key, format: 'xlsx' },
    }))
    : [];

  const run = async (c: Choice) => {
    setOpen(false);
    setError(null);
    setBusy(c.label);
    try {
      const res = await api.get('/export', { params: c.params, responseType: 'blob', timeout: 15 * 60 * 1000 });
      const fallback = `export.${c.params.format === 'csv' ? 'zip' : 'xlsx'}`;
      const name = filenameFrom(res.headers['content-disposition'], fallback);
      const url = URL.createObjectURL(res.data as Blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      logger.warn('export failed', { error: toErrorField(err), params: c.params });
      // The approved wording for a failed action, never the server's text.
      setError(ACTION_FAILED);
    } finally {
      setBusy(null);
    }
  };

  return (
    <>
      <button
        ref={button}
        data-tour="header-export"
        type="button"
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={!!busy}
        title={busy ? `Exporting: ${busy}` : 'Download this data as Excel or CSV'}
        onClick={() => {
          const r = button.current?.getBoundingClientRect();
          if (r) setPos({ top: r.bottom + 6, left: Math.max(8, r.right - MENU_WIDTH) });
          setOpen((o) => !o);
        }}
        className="inline-flex items-center space-x-1.5 px-3.5 py-1.5 rounded-xl border text-xs font-bold transition shadow-xs bg-white text-slate-700 border-slate-300 hover:bg-slate-50 disabled:opacity-60"
      >
        {busy ? <Loader2 className="w-3.5 h-3.5 text-hp-navy animate-spin" /> : <Download className="w-3.5 h-3.5 text-hp-navy" />}
        <span className="hidden lg:inline">{busy ? 'Exporting...' : 'Export'}</span>
      </button>
      {error && (
        <span role="alert" className="text-[11px] font-semibold text-red-600 max-w-[260px] truncate" title={error}>
          {error}
        </span>
      )}
      {open && (
        <div
          ref={menu}
          role="menu"
          aria-label="Export"
          style={{ top: pos.top, left: pos.left, width: MENU_WIDTH,
            maxHeight: `calc(100vh - ${pos.top + 8}px)`, overflowY: 'auto' }}
          className="fixed z-50 bg-white rounded-xl border border-gray-200 shadow-xl p-1.5 as-fade"
        >
          {choices.map((c) => (
            <React.Fragment key={c.label}>
              <button
                type="button"
                role="menuitem"
                onClick={() => run(c)}
                className="w-full flex items-start gap-2.5 px-3 py-2 rounded-md text-left transition hover:bg-slate-100 focus:bg-slate-100 focus:outline-none"
              >
                <span className="text-gray-400 mt-0.5">{c.icon}</span>
                <span>
                  <span className="block text-xs font-semibold text-gray-700">{c.label}</span>
                  <span className="block text-[11px] text-gray-500">{c.hint}</span>
                </span>
              </button>
            </React.Fragment>
          ))}
          {allAccounts.length > 0 && (
            <>
              <div className="my-1.5 border-t border-gray-100" />
              <div className="px-3 pt-1 pb-1.5 text-[11px] font-bold text-gray-500">
                All my accounts · one page (Excel) - can take a few minutes
              </div>
              {/* One column, so every page name shows in full. */}
              <div className="flex flex-col gap-0.5">
                {allAccounts.map((c) => (
                  <button
                    key={c.params.features}
                    type="button"
                    role="menuitem"
                    onClick={() => run({ ...c, label: `All my accounts · ${c.label}` })}
                    className="flex items-center gap-2 px-3 py-1.5 rounded-md text-left text-xs font-semibold text-gray-700 transition hover:bg-slate-100 focus:bg-slate-100 focus:outline-none"
                  >
                    <span className="text-gray-400">{c.icon}</span>
                    <span>{c.label}</span>
                  </button>
                ))}
              </div>
            </>
          )}
        </div>
      )}
    </>
  );
}
