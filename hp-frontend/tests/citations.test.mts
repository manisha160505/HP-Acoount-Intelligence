// Chat citations: stripping [n] from the text and collecting a block's numbers.
//
// Run: npm test

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { blockCites, mergeCites, stripCites } from '../src/components/chat/citations.ts';

test('stripCites removes the marker and the space before it', () => {
  assert.equal(stripCites('Acme is hot [1].'), 'Acme is hot.');
  assert.equal(stripCites('Acme [1] is hot'), 'Acme is hot');
  assert.equal(stripCites('Acme is hot. [1]'), 'Acme is hot.');
});

test('stripCites removes adjacent markers in every spacing style', () => {
  for (const t of ['x [1][2]', 'x [1] [2]', 'x [1], [2]', 'x [2];[1]']) assert.equal(stripCites(t), 'x', t);
  assert.equal(stripCites('x [1], [2]. y'), 'x. y');
});

test('stripCites leaves text without markers alone and drops invalid numbers too', () => {
  assert.equal(stripCites('Nothing cited, [see] this.'), 'Nothing cited, [see] this.');
  assert.equal(stripCites('x [99]'), 'x');
});

test('blockCites: first-appearance order, deduped', () => {
  assert.deepEqual(blockCites('a [3] b [1][3] c [2]', 9), [3, 1, 2]);
});

test('blockCites drops numbers outside 1..max', () => {
  assert.deepEqual(blockCites('a [0] b [2] c [9]', 5), [2]);
  assert.deepEqual(blockCites('none', 5), []);
});

test('mergeCites keeps order and dedupes (heading carry-over)', () => {
  assert.deepEqual(mergeCites([2, 1], [1, 3], []), [2, 1, 3]);
});
