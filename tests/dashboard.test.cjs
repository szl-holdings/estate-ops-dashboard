const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const script = html.match(/<script>([\s\S]+)<\/script>/)[1];
const NOW = '2026-12-28T12:00:00.000Z';

// Minimal DOM: assigning innerHTML is an error, so rows must be built as text.
class Node {
  constructor() { this.children = []; this.textContent = ''; this.className = ''; }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...children) { this.children = children; }
  set innerHTML(_) { throw new Error('innerHTML used'); }
}

const row = (name, extra = {}) => ({
  id: 'SZLHOLDINGS/' + name, private: false, likes: 0, downloads: 7, lastModified: '2026-12-28T11:00:00Z', ...extra});

async function page(overrides = {}) {
  const nodes = new Map(), requests = [];
  const node = id => { if (!nodes.has(id)) nodes.set(id, new Node()); return nodes.get(id); };
  const clock = Date.parse(NOW);
  class FixedDate extends Date {
    constructor(...args) { super(...(args.length ? args : [clock])); }
    static now() { return clock; }
  }
  vm.runInNewContext(script, {
    Date: FixedDate, AbortController, setTimeout, clearTimeout, TextDecoder, Uint8Array, console,
    document: {getElementById: node, querySelector: node, createElement: () => new Node()},
    fetch: async (url, options) => {
      requests.push({url, options});
      const kind = new URL(url).pathname.split('/').pop();
      const {rows = [row(kind + '-0')], raw, status = 200, headers = {}} = overrides[kind] || {};
      return new Response(raw ?? JSON.stringify(rows), {status, headers});
    },
  });
  for (let i = 0; i < 100 && !node('status').textContent; i++) await new Promise(setImmediate);
  return {
    text: id => node(id).textContent, node, requests,
    table: () => node('#t tbody').children.map(tr => tr.children.map(td => td.textContent)),
  };
}

test('complete listings show counts, observation time and a text-only table', async () => {
  const {text, table, requests} = await page({models: {rows: [
    row('old', {lastModified: '2026-12-20T00:00:00Z'}), row('new', {likes: 3})]}});
  assert.deepEqual(['m', 'd', 's', 'u'].map(text), ['2', '1', '1', '1']);
  assert.deepEqual(table(), [
    ['SZLHOLDINGS/new', '3', '7', '2026-12-28'], ['SZLHOLDINGS/old', '0', '7', '2026-12-20']]);
  assert.ok(text('status').startsWith('Observed ' + NOW));
  assert.equal(requests.length, 3);
  for (const {options} of requests) {
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'error');
    assert.equal(options.cache, 'no-store');
  }
});

test('the 24h count covers every returned model, not only the 15 table rows', async () => {
  const {text, table} = await page({models: {rows: Array.from({length: 40}, (_, i) => row('model-' + i))}});
  assert.equal(text('u'), '40');
  assert.equal(table().length, 15);
});

test('failed, malformed or incomplete model listings are UNKNOWN, never zero', async () => {
  const good = row('one');
  const cases = {
    http: {status: 503}, nonArray: {rows: {error: 'bad'}}, badJson: {raw: '[{'},
    capped: {rows: Array.from({length: 1000}, (_, i) => row('model-' + i))},
    continued: {headers: {Link: '<https://huggingface.co/api/models?cursor=a>; rel="next"'}},
    oversized: {raw: '[' + ' '.repeat(8 * 1024 * 1024) + ']'},
    duplicate: {rows: [good, good]}, private: {rows: [{...good, private: true}]},
    unmarked: {rows: [{...good, private: undefined}]}, nullRow: {rows: [null]},
    markup: {rows: [{...good, id: '<img src=x onerror=alert(1)>'}]},
    otherOrg: {rows: [{...good, id: 'other/one'}]},
  };
  for (const [name, models] of Object.entries(cases)) {
    const {text, table, node} = await page({models});
    assert.deepEqual(['m', 'u', 'd', 's'].map(text), ['UNKNOWN', 'UNKNOWN', '1', '1'], name);
    assert.equal(node('m').className, 'num unknown', name);
    assert.equal(table().length, 0, name);
    assert.match(text('status'), /^PARTIAL: models could not be retrieved/, name);
  }
});

test('all listings failing is reported as unavailable', async () => {
  const down = {status: 500};
  const {text} = await page({models: down, datasets: down, spaces: down});
  assert.deepEqual(['m', 'd', 's', 'u'].map(text), Array(4).fill('UNKNOWN'));
  assert.match(text('status'), /^UNAVAILABLE: models, datasets, spaces/);
});

test('missing, impossible or future dates make the 24h count unknown', async () => {
  for (const lastModified of [undefined, 'today', '2026-02-30T00:00:00Z', '2026-12-28T11:00:00', '2026-12-29T00:00:00Z']) {
    const {text, table} = await page({models: {rows: [row('dated'), row('undated', {lastModified})]}});
    assert.equal(text('m'), '2');
    assert.equal(text('u'), 'UNKNOWN', String(lastModified));
    assert.deepEqual(table().map(cells => cells[0]), ['SZLHOLDINGS/dated']);
    assert.match(text('status'), /1 model\(s\) without a valid date/);
  }
});

test('missing or invalid likes and downloads are UNKNOWN', async () => {
  const {table} = await page({models: {rows: [row('one', {likes: undefined, downloads: '<b>9</b>'})]}});
  assert.deepEqual(table()[0].slice(1, 3), ['UNKNOWN', 'UNKNOWN']);
});

test('the page reflows on narrow screens and the table scrolls in a labelled keyboard region', () => {
  assert.match(html, /<html lang="en">/);
  assert.match(html, /<meta name="viewport" content="width=device-width, initial-scale=1">/);
  const region = html.match(/<div class="table-region"[^>]*>/)[0];
  assert.match(region, /role="region"/);
  assert.match(region, /aria-label="[^"]+"/);
  assert.match(region, /tabindex="0"/);
  assert.match(html, /\.table-region\{[^}]*max-width:100%;overflow-x:auto/);
  assert.match(html, /\.table-region:focus-visible\{outline:2px/);
  assert.match(html, /minmax\(min\(100%,180px\),1fr\)/);
  assert.match(html, /prefers-reduced-motion:reduce/);
  assert.match(html, /<p id="status" role="status"[^>]*>Loading public listings…<\/p>/);
});
