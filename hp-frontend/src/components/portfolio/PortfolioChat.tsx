'use client';

import React, { useEffect, useRef, useState } from 'react';
import Link from 'next/link';
import api from '@/services/api';
import { dashboardHref } from '@/lib/accountSelection';
import { AccountPicker } from '@/components/users/AccountPicker';
import { ChatMarkdown } from '@/components/chat/ChatMarkdown';
import { ACROSS_LABEL, Source, cleanSection } from '@/components/chat/sources';
import { CheckCircle2, ChevronDown, ChevronRight, ExternalLink, FileText, Info, Loader2, Mail, MessageSquare, RotateCcw, Send, Sparkles, X } from 'lucide-react';

interface Reply {
  answer: string; sources: Source[]; category: string; accounts_searched: number;
  repair: { retried?: boolean; dropped?: number; refused?: boolean }; ms: number;
}
interface Turn { id: string; role: 'user' | 'assistant'; content: string; time: string; reply?: Reply }
export interface ChatAccount { id: string; name: string }
export type Scope = 'all' | 'selected';

// The client-approved wording for a failed turn (21 Oct), as the account chat uses.
const CHAT_FAILURE_MESSAGE = "The assistant couldn't answer right now. Please try again in a moment.";
// A long plan over many accounts takes up to about a minute, with one retry.
const ASK_TIMEOUT_MS = 180000;
const EXAMPLES = [
  'Summarise the latest developments across my accounts.',
  'Which accounts show evidence of a need for workstations?',
  'Which accounts should I review first for a Poly campaign, and why?',
  'Rank my accounts by urgency and give the #1 HP play for each.',
];

interface SourceGroup { key: string; label: string; accountId: string; items: Source[] }
function groupSources(sources: Source[], linkable: (id: string) => boolean): SourceGroup[] {
  const groups = new Map<string, SourceGroup>();
  for (const s of [...sources].sort((a, b) => a.n - b.n)) {
    const key = s.account_id ? `a:${s.account_id}` : 'across';
    const g = groups.get(key) ?? {
      key, accountId: s.account_id && linkable(s.account_id) ? s.account_id : '',
      label: s.account_id ? s.account : ACROSS_LABEL, items: [],
    };
    g.items.push(s);
    groups.set(key, g);
  }
  return Array.from(groups.values());  // Map keeps first-seen order = lowest source number
}

function SourcesBlock({ idPrefix, sources, linkable, open, onToggle }: {
  idPrefix: string; sources: Source[]; linkable: (id: string) => boolean; open: boolean; onToggle: () => void;
}) {
  const groups = groupSources(sources, linkable);
  const accountCount = groups.filter((g) => g.key !== 'across').length;
  const summary = `All sources · ${sources.length}${accountCount ? ` from ${accountCount} account${accountCount === 1 ? '' : 's'}` : ''}`;
  return (
    <div className="pt-2 border-t border-slate-200/80 space-y-2">
      <button type="button" onClick={onToggle} aria-expanded={open}
        className="flex items-center gap-1 text-[11px] font-medium text-slate-500 hover:text-hp-navy">
        {open ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
        <span>{summary}</span>
        <span className="font-bold text-hp-navy ml-1">{open ? 'Hide' : 'Show'}</span>
      </button>
      {open && (
        <div className="space-y-2">
          {groups.map((g) => (
            <div key={g.key} className="rounded-xl border border-slate-200 bg-white px-3 py-2">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[11px] font-bold text-slate-800 truncate">{g.label}</span>
                {g.accountId && (
                  <Link href={dashboardHref(g.accountId)}
                    className="text-[10px] font-bold text-hp-navy hover:underline inline-flex items-center gap-1 flex-shrink-0">
                    Open dashboard <ExternalLink className="w-3 h-3" />
                  </Link>
                )}
              </div>
              <ul className="mt-1.5 space-y-0.5">
                {g.items.map((s) => {
                  const body = (
                    <>
                      <span className="text-[11px] font-semibold text-slate-700 flex-shrink-0">{cleanSection(s.section)}</span>
                      {s.item && <span className="text-[10px] text-slate-500 truncate min-w-0" title={s.item}>{s.item}</span>}
                    </>
                  );
                  const cls = 'flex items-center gap-2 rounded-lg px-1.5 py-1 min-w-0';
                  return (
                    <li key={s.n} className="rounded-lg">
                      {g.accountId ? (
                        <Link href={dashboardHref(g.accountId, s.feature_key || undefined)}
                          title={`${cleanSection(s.section)}${s.item ? ` - ${s.item}` : ''}`}
                          className={`${cls} hover:bg-slate-50`}>{body}</Link>
                      ) : <div className={cls}>{body}</div>}
                    </li>
                  );
                })}
              </ul>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

const stamp = () => new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

/**
 * Strategy Chat across accounts. It looks and behaves like the account
 * Strategy Chat (same header, bubbles, sources, copy and email), with an
 * account scope instead of one account: all the user's accounts, or the ones
 * they choose. The server checks the scope again; the picker only offers the
 * user's own accounts.
 */
export function PortfolioChat({ accounts, scope, onScope, selected, onSelect }: {
  accounts: ChatAccount[];
  scope: Scope;
  onScope: (s: Scope) => void;
  selected: Set<string>;
  onSelect: (s: Set<string>) => void;
}) {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [draft, setDraft] = useState('');
  const [pending, setPending] = useState(false);
  const [stage, setStage] = useState(0);
  const [picking, setPicking] = useState(false);
  const [pickDraft, setPickDraft] = useState<Set<string>>(new Set());
  const [showIncluded, setShowIncluded] = useState(false);
  const [copied, setCopied] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const toggleSources = (id: string) => setExpanded((p) => {
    const n = new Set(p);
    if (n.has(id)) n.delete(id); else n.add(id);
    return n;
  });
  const endRef = useRef<HTMLDivElement>(null);

  const inScope = scope === 'all' ? accounts : accounts.filter((a) => selected.has(a.id));
  const names = new Map(accounts.map((a) => [a.id, a.name]));
  const scopeLabel = scope === 'all'
    ? `All ${accounts.length} accessible accounts`
    : `${inScope.length} selected account${inScope.length === 1 ? '' : 's'}`;

  useEffect(() => { endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' }); }, [turns, pending]);
  // The steps are narrated, not streamed: the answer is checked before it is shown.
  useEffect(() => {
    if (!pending) return;
    const t1 = window.setTimeout(() => setStage(1), 3000);
    const t2 = window.setTimeout(() => setStage(2), 9000);
    return () => { window.clearTimeout(t1); window.clearTimeout(t2); };
  }, [pending]);

  const ask = async (question: string) => {
    const q = question.trim();
    if (!q || pending || inScope.length === 0) return;
    const history = turns.map((t) => ({ role: t.role, content: t.content }));
    setTurns((prev) => [...prev, { id: `u${Date.now()}`, role: 'user', content: q, time: stamp() }]);
    setDraft('');
    setStage(0);
    setPending(true);
    try {
      const r = await api.post<Reply>('/portfolio-chat/ask',
        { question: q, account_ids: inScope.map((a) => a.id), history }, { timeout: ASK_TIMEOUT_MS });
      setTurns((prev) => [...prev, { id: `a${Date.now()}`, role: 'assistant', content: r.data.answer, time: stamp(), reply: r.data }]);
    } catch {
      setTurns((prev) => [...prev, { id: `a${Date.now()}`, role: 'assistant', content: CHAT_FAILURE_MESSAGE, time: stamp() }]);
    } finally {
      setPending(false);
    }
  };

  const openPicker = () => { setPickDraft(new Set(selected)); setPicking(true); };

  return (
    <div className="space-y-6">
      <div className="border-b border-slate-200 pb-4">
        <h3 className="text-xl font-extrabold text-slate-900 tracking-tight flex items-center gap-2">
          <MessageSquare className="w-6 h-6 text-hp-navy" />
          <span>AI Strategy Chat</span>
        </h3>
        <p className="text-xs text-slate-500 mt-0.5">Explore developments and campaign opportunities across your accessible accounts.</p>
      </div>

      {/* Account scope */}
      <div className="bg-white rounded-2xl border border-slate-200 shadow-sm p-4 flex flex-col md:flex-row md:items-center justify-between gap-3 text-xs">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-bold text-slate-700">Chat covers</span>
          <select value={scope} onChange={(e) => { const s = e.target.value as Scope; onScope(s); if (s === 'selected' && selected.size === 0) openPicker(); }}
            className="text-xs font-bold border border-slate-300 rounded-xl px-2.5 py-2 bg-slate-50 focus:outline-none focus:ring-2 focus:ring-hp-navy/30">
            <option value="all">All my accounts</option>
            <option value="selected">Selected accounts</option>
          </select>
          <button type="button" onClick={openPicker} className="font-bold text-hp-navy hover:underline">Choose accounts</button>
          <button type="button" onClick={() => setShowIncluded((v) => !v)} className="text-slate-500 hover:text-hp-navy">
            {showIncluded ? '▾' : '▸'} View included accounts
          </button>
        </div>
        <div className="flex items-center gap-1.5 text-slate-500 font-medium">
          <Info className="w-3.5 h-3.5 text-hp-navy" />
          <span>Grounded in: <strong className="text-slate-800">{scopeLabel}</strong></span>
        </div>
      </div>
      {showIncluded && (
        <div className="-mt-3 bg-white rounded-2xl border border-slate-200 p-4 flex flex-wrap gap-1.5">
          {inScope.map((a) => <span key={a.id} className="px-2 py-1 rounded-md bg-slate-50 border border-slate-200 text-[11px] text-slate-700">{a.name}</span>)}
        </div>
      )}

      <div className="grid grid-cols-1 xl:grid-cols-[1fr_280px] gap-4">
        <div className="bg-white rounded-2xl border border-slate-200 shadow-sm p-6 min-h-[520px] flex flex-col justify-between">
          {turns.length === 0 ? (
            <div className="text-center max-w-2xl mx-auto space-y-3 my-auto">
              <div className="w-14 h-14 rounded-2xl bg-blue-50 border border-blue-200 flex items-center justify-center mx-auto">
                <MessageSquare className="w-7 h-7 text-hp-navy" />
              </div>
              <h4 className="text-lg font-black text-slate-900">ABM Strategy Assistant</h4>
              <p className="text-xs text-slate-600 leading-relaxed font-medium">
                Ask about recent developments, product opportunities or account comparisons across {scopeLabel.toLowerCase()}.
                Every fact is grounded in the accounts&apos; own intelligence, with a numbered source.
              </p>
            </div>
          ) : (
            <div className="space-y-4 max-h-[560px] overflow-y-auto pr-2 w-full">
              {turns.map((t) => (
                <div key={t.id} className={`flex ${t.role === 'user' ? 'justify-end' : 'justify-start'}`}>
                  {t.role === 'user' ? (
                    <div className="bg-hp-navy text-white rounded-2xl p-4 max-w-2xl space-y-1 shadow-xs">
                      <p className="text-xs font-medium leading-relaxed whitespace-pre-wrap">{t.content}</p>
                      <span className="text-[9px] font-mono opacity-60 block text-right">{t.time}</span>
                    </div>
                  ) : (
                    <div className="bg-slate-50 border border-slate-200 text-slate-800 rounded-2xl p-5 max-w-3xl space-y-3 shadow-xs">
                      <div className="flex items-center gap-1.5 border-b border-slate-200/80 pb-2">
                        <Sparkles className="w-3.5 h-3.5 text-amber-500" />
                        <span className="text-xs font-black text-hp-navy">ABM Strategy Assistant</span>
                      </div>
                      <ChatMarkdown text={t.content} idPrefix={t.id} sources={t.reply?.sources ?? []}
                        linkable={(id) => names.has(id)} />
                      {(t.reply?.repair?.dropped ?? 0) > 0 && (
                        <p className="text-[10px] text-slate-500">Lines the account evidence did not support were left out of this answer.</p>
                      )}
                      {t.reply && t.reply.sources.length > 0 && (
                        <SourcesBlock idPrefix={t.id} sources={t.reply.sources}
                          linkable={(id) => names.has(id)}
                          open={expanded.has(t.id)} onToggle={() => toggleSources(t.id)} />
                      )}
                      <div className="flex items-center gap-3 pt-1">
                        <button type="button" onClick={() => { navigator.clipboard?.writeText(t.content.replace(/\[\d+\]/g, '')); setCopied(t.id); setTimeout(() => setCopied(null), 1500); }}
                          className="text-[10px] font-bold text-slate-500 hover:text-hp-navy inline-flex items-center gap-1">
                          <FileText className="w-3 h-3" />{copied === t.id ? 'Copied' : 'Copy'}
                        </button>
                        <a href={`mailto:?subject=${encodeURIComponent('Account strategy notes')}&body=${encodeURIComponent(t.content.replace(/\[\d+\]/g, ''))}`}
                          className="text-[10px] font-bold text-slate-500 hover:text-hp-navy inline-flex items-center gap-1">
                          <Mail className="w-3 h-3" />Send as email
                        </a>
                      </div>
                      <span className="text-[9px] font-mono text-slate-400 block">{t.time}</span>
                    </div>
                  )}
                </div>
              ))}
              {pending && (
                <div className="flex justify-start">
                  <div className="bg-slate-50 border border-slate-200 rounded-2xl p-5 max-w-2xl w-full space-y-3 shadow-xs">
                    <div className="flex items-center gap-1.5 border-b border-slate-200/80 pb-2">
                      <Sparkles className="w-3.5 h-3.5 text-amber-500" />
                      <span className="text-xs font-black text-hp-navy">ABM Strategy Assistant</span>
                    </div>
                    {[`Reading ${scopeLabel.toLowerCase()}`, 'Writing your answer', 'Checking every fact against the evidence'].map((label, i) => (
                      <div key={label} className="flex items-center gap-2.5">
                        {i < stage ? <CheckCircle2 className="w-3.5 h-3.5 text-emerald-600" />
                          : i === stage ? <Loader2 className="w-3.5 h-3.5 text-hp-navy animate-spin" />
                            : <div className="w-3.5 h-3.5 flex items-center justify-center"><div className="w-1.5 h-1.5 rounded-full bg-slate-300" /></div>}
                        <span className={`text-xs ${i === stage ? 'font-bold text-slate-800' : 'text-slate-400'}`}>{label}</span>
                      </div>
                    ))}
                    <p className="text-[10px] text-slate-400 pt-1 border-t border-slate-200/80">
                      Answers are shown only once every fact has been matched to account evidence.
                    </p>
                  </div>
                </div>
              )}
              <div ref={endRef} />
            </div>
          )}

          <div className="pt-4 border-t border-slate-100 w-full mt-4">
            <form onSubmit={(e) => { e.preventDefault(); ask(draft); }} className="flex items-end gap-2">
              <textarea value={draft} onChange={(e) => setDraft(e.target.value)} rows={2} maxLength={2000}
                onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(draft); } }}
                placeholder={inScope.length === 0 ? 'Choose at least one account' : 'Ask about the accounts in scope…'}
                aria-label="Your question"
                className="flex-1 resize-none text-xs border border-slate-300 rounded-xl px-3 py-2.5 focus:outline-none focus:ring-2 focus:ring-hp-navy/30" />
              <button type="submit" disabled={pending || !draft.trim() || inScope.length === 0}
                className="inline-flex items-center gap-1.5 px-4 py-2.5 rounded-xl bg-hp-navy text-white text-xs font-bold disabled:opacity-40">
                {pending ? <Loader2 className="w-4 h-4 animate-spin" /> : <Send className="w-4 h-4" />} Send
              </button>
            </form>
            {turns.length > 0 && (
              <button type="button" onClick={() => setTurns([])} disabled={pending}
                className="mt-2 inline-flex items-center gap-1 text-[11px] font-bold text-slate-500 hover:text-hp-navy disabled:opacity-40">
                <RotateCcw className="w-3 h-3" /> New conversation
              </button>
            )}
          </div>
        </div>

        <aside className="bg-white rounded-2xl border border-slate-200 shadow-sm p-4 self-start space-y-2">
          <h4 className="text-sm font-extrabold text-slate-900">Example prompts</h4>
          <p className="text-[11px] text-slate-500">Choose a question to try with the current scope.</p>
          {EXAMPLES.map((q) => (
            <button key={q} type="button" onClick={() => ask(q)} disabled={pending || inScope.length === 0}
              className="w-full text-left text-xs font-bold text-slate-800 p-3 rounded-xl border border-slate-200 bg-slate-50/60 hover:bg-blue-50/60 hover:border-hp-navy/40 disabled:opacity-50">
              {q}
            </button>
          ))}
        </aside>
      </div>

      {picking && (
        <div className="fixed inset-0 z-50 bg-slate-900/40 flex items-center justify-center p-4" role="dialog" aria-modal="true" aria-label="Choose accounts">
          <div className="bg-white rounded-2xl shadow-xl w-full max-w-md p-5 space-y-3">
            <div className="flex items-center justify-between">
              <h4 className="text-sm font-extrabold text-slate-900">Choose accounts</h4>
              <button type="button" onClick={() => setPicking(false)} aria-label="Close"><X className="w-4 h-4 text-slate-500" /></button>
            </div>
            <p className="text-xs text-slate-500">Choose from the accounts you can open.</p>
            <AccountPicker accounts={accounts} selected={pickDraft} onChange={setPickDraft} />
            <div className="flex justify-end gap-2 pt-1">
              <button type="button" onClick={() => setPicking(false)} className="text-xs font-bold text-slate-600 px-3 py-2">Cancel</button>
              <button type="button" disabled={pickDraft.size === 0}
                onClick={() => { onSelect(pickDraft); onScope('selected'); setPicking(false); }}
                className="text-xs font-bold text-white bg-hp-navy rounded-xl px-3 py-2 disabled:opacity-40">Apply selection</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
