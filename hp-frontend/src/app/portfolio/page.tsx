'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { ProtectedRoute } from '@/components/common/ProtectedRoute';
import { TryAgain } from '@/components/common/TryAgain';
import { AccountSummary, SummaryRow } from '@/components/portfolio/AccountSummary';
import { PortfolioChat, Scope } from '@/components/portfolio/PortfolioChat';
import api from '@/services/api';
import { LayoutGrid, Loader2, MessageSquare } from 'lucide-react';

type Tab = 'accounts' | 'chat';

/**
 * My Accounts and Strategy Chat across accounts, for account and product
 * managers (the client's consolidated view, piloted per user).
 *
 * Two tabs, kept in the URL hash (#accounts, #chat) so the account Strategy
 * Chat can link straight to the chat. Ticking accounts on My Accounts and
 * choosing "Chat with selected" opens the chat with those accounts in scope.
 * Shown only to users the server has switched on; anyone else is sent back to
 * the Accounts page.
 */
export default function PortfolioPage() {
  const [tab, setTab] = useState<Tab>('accounts');
  const [rows, setRows] = useState<SummaryRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [scope, setScope] = useState<Scope>('all');

  useEffect(() => {
    // Only the two tab hashes switch tab; any other hash (e.g. an in-page
    // anchor) is ignored so it cannot bounce the user off the chat.
    const read = () => {
      const h = window.location.hash;
      if (h === '#chat') setTab('chat');
      else if (h === '#accounts') setTab('accounts');
    };
    read();
    window.addEventListener('hashchange', read);
    return () => window.removeEventListener('hashchange', read);
  }, []);

  const go = (t: Tab) => {
    window.history.replaceState(null, '', `#${t}`);
    setTab(t);
  };

  const load = useCallback(async () => {
    setLoading(true);
    setFailed(false);
    try {
      const status = await api.get<{ enabled: boolean }>('/portfolio-chat/status');
      if (!status.data?.enabled) {
        window.location.replace('/accounts');
        return;
      }
      const r = await api.get<{ accounts: SummaryRow[] }>('/portfolio-chat/summary');
      setRows(r.data.accounts || []);
    } catch {
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  return (
    <ProtectedRoute allowedRoles={['user', 'admin']}>
      <div className="min-h-[calc(100vh-4rem)] bg-slate-50">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6 space-y-5">
          <div className="flex flex-col md:flex-row md:items-end justify-between gap-3">
            <div>
              <h1 className="text-2xl font-extrabold text-slate-900 tracking-tight">
                {tab === 'accounts' ? 'My Accounts' : 'Strategy Chat'}
              </h1>
              <p className="text-xs text-slate-500 mt-1">
                Review account urgency, find product matches and bring selected accounts into Strategy Chat.
              </p>
            </div>
            <div className="inline-flex bg-white border border-slate-200 rounded-xl p-1 shadow-sm" role="tablist">
              {([['accounts', 'My Accounts', LayoutGrid], ['chat', 'Strategy Chat', MessageSquare]] as const).map(([key, label, Icon]) => (
                <button key={key} type="button" role="tab" aria-selected={tab === key} onClick={() => go(key)}
                  className={`inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-xs font-bold transition ${tab === key
                    ? 'bg-hp-navy text-white' : 'text-slate-600 hover:text-hp-navy'}`}>
                  <Icon className="w-3.5 h-3.5" /> {label}
                </button>
              ))}
            </div>
          </div>

          {loading ? (
            <div className="flex items-center gap-2 text-xs text-slate-500 p-10"><Loader2 className="w-4 h-4 animate-spin" /> Loading your accounts</div>
          ) : failed ? (
            <TryAgain onRetry={load} className="p-10" />
          ) : tab === 'accounts' ? (
            <AccountSummary rows={rows} selected={selected} onSelect={setSelected}
              onChat={() => { setScope('selected'); go('chat'); }} />
          ) : (
            <PortfolioChat accounts={rows.map((r) => ({ id: r.id, name: r.name }))}
              scope={scope} onScope={setScope} selected={selected} onSelect={setSelected} />
          )}
        </div>
      </div>
    </ProtectedRoute>
  );
}
