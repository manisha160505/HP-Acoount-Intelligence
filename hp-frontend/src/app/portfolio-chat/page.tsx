'use client';

import React, { useCallback, useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import { ProtectedRoute } from '@/components/common/ProtectedRoute';
import { TryAgain } from '@/components/common/TryAgain';
import { AccountPicker } from '@/components/users/AccountPicker';
import { ChatMarkdown } from '@/components/chat/ChatMarkdown';
import api from '@/services/api';
import { CompanyAccount } from '@/types/account';
import { dashboardHref } from '@/lib/accountSelection';
import { ArrowLeft, Loader2, MessagesSquare, RotateCcw, Send } from 'lucide-react';

/**
 * Ask across accounts: one question over several of the seller's accounts
 * (POST /portfolio-chat/ask). The accounts come from /accounts/user-list, the
 * same list the Accounts page shows; the server checks them again, so this
 * picker is a convenience, not the access control.
 *
 * Every factual line carries a numbered source; each source opens that
 * account's dashboard.
 */

interface Source { n: number; account: string; account_id: string; section: string; item: string }
interface Reply {
  answer: string; sources: Source[]; category: string; accounts_searched: number;
  repair: { retried?: boolean; dropped?: number; refused?: boolean }; ms: number;
}
interface Turn { role: 'user' | 'assistant'; content: string; reply?: Reply }

// The one message a failed action ever shows (client rule, 21 Oct).
const ACTION_ERROR_MESSAGE = 'Something went wrong. Please try again.';
// A long plan over many accounts takes up to about a minute, with one retry.
const ASK_TIMEOUT_MS = 180000;
const STARTERS = [
  'Which of these accounts is most urgent, and why?',
  'Which accounts show the strongest intent for Print?',
  'Who are the senior IT decision makers across these accounts?',
  'Give me a one-line next step for each account.',
];

export default function PortfolioChatPage() {
  const [accounts, setAccounts] = useState<CompanyAccount[]>([]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [loading, setLoading] = useState(true);
  const [loadFailed, setLoadFailed] = useState(false);
  const [enabled, setEnabled] = useState<boolean | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [draft, setDraft] = useState('');
  const [asking, setAsking] = useState(false);
  const [askFailed, setAskFailed] = useState(false);
  const endRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadFailed(false);
    try {
      const [list, status] = await Promise.all([
        api.get<CompanyAccount[]>('/accounts/user-list'),
        api.get<{ enabled: boolean }>('/portfolio-chat/status'),
      ]);
      setAccounts(list.data);
      setSelected(new Set(list.data.map((a) => a.id)));
      setEnabled(Boolean(status.data?.enabled));
    } catch {
      setLoadFailed(true);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);
  useEffect(() => { endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' }); }, [turns, asking]);

  const ask = async (question: string) => {
    const q = question.trim();
    if (!q || asking || selected.size === 0) return;
    const history = turns.map((t) => ({ role: t.role, content: t.content }));
    setTurns((prev) => [...prev, { role: 'user', content: q }]);
    setDraft('');
    setAsking(true);
    setAskFailed(false);
    try {
      const r = await api.post<Reply>('/portfolio-chat/ask',
        { question: q, account_ids: Array.from(selected), history },
        { timeout: ASK_TIMEOUT_MS });
      setTurns((prev) => [...prev, { role: 'assistant', content: r.data.answer, reply: r.data }]);
    } catch {
      // Take the question back out so the seller can send it again.
      setTurns((prev) => prev.slice(0, -1));
      setDraft(q);
      setAskFailed(true);
    } finally {
      setAsking(false);
    }
  };

  const names = new Map(accounts.map((a) => [a.id, a.name]));

  return (
    <ProtectedRoute allowedRoles={['user', 'admin']}>
      <div className="min-h-[calc(100vh-4rem)] bg-slate-50">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6">
          <div className="flex items-center justify-between gap-3 mb-4">
            <div>
              <Link href="/accounts" className="inline-flex items-center gap-1 text-[11px] font-bold text-slate-500 hover:text-hp-navy">
                <ArrowLeft className="w-3.5 h-3.5" /> Accounts
              </Link>
              <h1 className="mt-1 text-xl font-extrabold text-slate-900 tracking-tight flex items-center gap-2">
                <MessagesSquare className="w-5 h-5 text-hp-navy" /> Ask across accounts
              </h1>
              <p className="text-xs text-slate-500">One question over the accounts you tick. Every fact links to its dashboard.</p>
            </div>
            {turns.length > 0 && (
              <button type="button" onClick={() => { setTurns([]); setAskFailed(false); }}
                className="inline-flex items-center gap-1.5 text-xs font-bold text-slate-600 hover:text-hp-navy">
                <RotateCcw className="w-3.5 h-3.5" /> New conversation
              </button>
            )}
          </div>

          {loading ? (
            <div className="flex items-center gap-2 text-xs text-slate-500 p-10"><Loader2 className="w-4 h-4 animate-spin" /> Loading your accounts</div>
          ) : loadFailed ? (
            <TryAgain onRetry={load} className="p-10" />
          ) : enabled === false ? (
            <div className="bg-white rounded-2xl border border-slate-200 p-10 text-center text-sm text-slate-600">
              Ask across accounts is coming soon.
            </div>
          ) : (
            <div className="grid grid-cols-1 lg:grid-cols-[300px_1fr] gap-4">
              <aside className="bg-white rounded-2xl border border-slate-200 p-3 self-start">
                <p className="text-[11px] font-bold text-slate-500 uppercase tracking-wider mb-2">Accounts in scope</p>
                <AccountPicker accounts={accounts.map((a) => ({ id: a.id, name: a.name }))}
                  selected={selected} onChange={setSelected} />
              </aside>

              <section className="bg-white rounded-2xl border border-slate-200 flex flex-col min-h-[70vh]">
                <div className="flex-1 overflow-y-auto p-4 space-y-4">
                  {turns.length === 0 && (
                    <div className="py-8">
                      <p className="text-sm font-bold text-slate-800">Try one of these</p>
                      <div className="mt-3 grid sm:grid-cols-2 gap-2">
                        {STARTERS.map((s) => (
                          <button key={s} type="button" onClick={() => ask(s)} disabled={selected.size === 0}
                            className="text-left text-xs text-slate-700 bg-slate-50 hover:bg-sky-50 border border-slate-200 hover:border-sky-200 rounded-xl px-3 py-2.5 disabled:opacity-50">
                            {s}
                          </button>
                        ))}
                      </div>
                    </div>
                  )}

                  {turns.map((t, i) => t.role === 'user' ? (
                    <div key={i} className="flex justify-end">
                      <div className="max-w-[80%] bg-hp-navy text-white text-xs rounded-2xl rounded-br-md px-3.5 py-2 whitespace-pre-wrap">{t.content}</div>
                    </div>
                  ) : (
                    <div key={i} className="max-w-[92%]">
                      <div className="bg-slate-50 border border-slate-200 rounded-2xl rounded-bl-md px-4 py-3">
                        <ChatMarkdown text={t.content} idPrefix={`pc${i}`} maxSource={t.reply?.sources.length ?? 0} />
                        {(t.reply?.repair?.dropped ?? 0) > 0 && (
                          <p className="mt-2 text-[10px] text-slate-500">
                            Lines the dashboards did not support were left out of this answer.
                          </p>
                        )}
                      </div>
                      {t.reply && t.reply.sources.length > 0 && (
                        <ol className="mt-2 space-y-0.5 text-[10.5px] text-slate-500 pl-1">
                          {t.reply.sources.map((s) => (
                            <li key={s.n} id={`pc${i}-src-${s.n}`} className="scroll-mt-24">
                              <span className="font-bold text-slate-600">{s.n}.</span>{' '}
                              {s.account_id && names.has(s.account_id) ? (
                                <Link href={dashboardHref(s.account_id)} className="font-semibold text-hp-navy hover:underline">{s.account}</Link>
                              ) : <span className="font-semibold">{s.account}</span>}
                              {' › '}{s.section}{s.item ? ` › ${s.item}` : ''}
                            </li>
                          ))}
                        </ol>
                      )}
                    </div>
                  ))}

                  {asking && (
                    <div className="flex items-center gap-2 text-xs text-slate-500">
                      <Loader2 className="w-4 h-4 animate-spin" />
                      Reading {selected.size} account{selected.size === 1 ? '' : 's'}
                    </div>
                  )}
                  <div ref={endRef} />
                </div>

                <form className="border-t border-slate-200 p-3 flex items-end gap-2"
                  onSubmit={(e) => { e.preventDefault(); ask(draft); }}>
                  <textarea value={draft} onChange={(e) => setDraft(e.target.value)} rows={2} maxLength={2000}
                    onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(draft); } }}
                    placeholder={selected.size === 0 ? 'Tick at least one account' : `Ask about ${selected.size === 1 ? names.get(Array.from(selected)[0]) : `${selected.size} accounts`}`}
                    aria-label="Your question"
                    className="flex-1 resize-none text-xs border border-slate-300 rounded-xl px-3 py-2 focus:outline-none focus:ring-2 focus:ring-hp-navy/30" />
                  <button type="submit" disabled={asking || !draft.trim() || selected.size === 0}
                    aria-label="Send"
                    className="inline-flex items-center justify-center w-10 h-10 rounded-xl bg-hp-navy text-white disabled:opacity-40">
                    {asking ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />}
                  </button>
                </form>
                {askFailed && <p className="px-4 pb-3 text-[11px] text-slate-600">{ACTION_ERROR_MESSAGE}</p>}
              </section>
            </div>
          )}
        </div>
      </div>
    </ProtectedRoute>
  );
}
