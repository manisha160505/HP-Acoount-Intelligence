/** One evidence source behind an answer's [n] citation. */
export interface Source {
  n: number; account: string; account_id: string; section: string; item: string; feature_key?: string;
}

export const ACROSS_LABEL = 'Across your selected accounts';

// "Urgency & Opportunity Score (executive_dashboard)" -> "Urgency & Opportunity Score"
export const cleanSection = (s: string) => s.replace(/\s*\([a-z0-9_]+\)\s*$/i, '').trim();
