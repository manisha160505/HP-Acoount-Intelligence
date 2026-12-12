// Pure citation helpers for the chat answer (no React, so node --test runs it).
//
// The answer text is shown without [n] markers; each paragraph / list item /
// table collects the numbers it cites and shows them behind one small chip.

// A marker plus the space before it, and any run of adjacent markers: [1][2], [1] [2], [1], [2].
const CITE_RUN = /\s*\[\d+\](?:[\s,;]*\[\d+\])*/g;

/** Remove every [n] marker and tidy the space before it: "word [1]." -> "word.". */
export function stripCites(text: string): string {
  return text.replace(CITE_RUN, '').trim();
}

/** Valid citation numbers (1..maxSource) in first-appearance order, no duplicates. */
export function blockCites(text: string, maxSource: number): number[] {
  const seen = new Set<number>();
  for (const m of Array.from(text.matchAll(/\[(\d+)\]/g))) {
    const n = Number(m[1]);
    if (n >= 1 && n <= maxSource) seen.add(n);
  }
  return Array.from(seen);
}

/** Merge number lists (e.g. a heading's carry-over + the next block's), deduped, in order. */
export function mergeCites(...lists: number[][]): number[] {
  return Array.from(new Set(lists.flat()));
}
