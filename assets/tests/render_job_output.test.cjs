const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { OutputBuffer, reconstruct, preview } = require('../static/js/render_job_output.js');

const row = (id, content, origin = 'process') => ({ id, content, origin });
const page = (chunks, has_older = false, has_newer = false) => ({ chunks, has_older, has_newer,
  pagination: { page: has_older ? 2 : 1, total_pages: has_older || has_newer ? 2 : 1 } });

test('chunk boundaries do not introduce newlines; panel events do not break process lines', () => {
  assert.equal(reconstruct([row(1, 'first half'), row(2, ' and rest\r'), row(3, '\nnext\rupdate\nlast')]), 'first half and rest\nnext\nupdate\nlast');
  assert.equal(reconstruct([row(1, 'progress 45.'), row(2, 'Pause requested', 'panel'), row(3, '256%\n')]), 'Pause requested\nprogress 45.256%\n');
});

test('preview contains the first three lines, omitted count, and latest line', () => {
  assert.deepEqual(preview({ first_lines: ['a', 'b', 'c'], last_line: 'z', line_count: 10 }), { first: 'a\nb\nc', skipped: 6, last: 'z' });
  assert.deepEqual(preview({ first_lines: ['a'], last_line: 'a', line_count: 1 }), { first: 'a', skipped: 0, last: '' });
});

test('retrying pages never duplicates output and the display window stays bounded', () => {
  const output = new OutputBuffer(12);
  output.replace(page([row(1, 'aaaa\n'), row(2, 'bbbb\n')]));
  output.append(page([row(2, 'bbbb\n'), row(3, 'cccc\n')]));
  assert.equal(output.text(), 'bbbb\ncccc\n');
  assert.equal(output.first, 2);
  assert.equal(output.last, 3);
  assert.equal(output.hasOlder, true);
  assert.ok(output.bytes <= 12);
  output.replace(page([row(1, 'aaaa\n')], false, true), false);
  assert.equal(output.following, false);
  assert.equal(output.text(), 'aaaa\n');
});

function browserHarness({ active = false, deferred = false, hasOlder = false } = {}) {
  let totalPages = hasOlder ? 2 : 1;
  class Element {
    constructor(dataset = {}) {
      this.dataset = dataset;
      this.hidden = false;
      this.textContent = '';
      this.listeners = {};
      this.attributes = {};
      this.classes = new Set();
      this.classList = { toggle: (name, enabled) => enabled ? this.classes.add(name) : this.classes.delete(name) };
      this.scrollHeight = 100;
      this.clientHeight = 100;
      this.scrollTop = 0;
    }
    setAttribute(name, value) { this.attributes[name] = value; }
    removeAttribute(name) { delete this.attributes[name]; }
    addEventListener(name, callback) { this.listeners[name] = callback; }
    click() { this.listeners.click(); }
  }
  const ids = new Map();
  const get = (id) => { if (!ids.has(id)) ids.set(id, new Element()); return ids.get(id); };
  const modes = ['preview', 'scroll', 'expand'].map((mode) => new Element({ outputMode: mode }));
  const streams = ['stdout', 'stderr'].map((stream) => new Element({ outputStream: stream }));
  const counts = ['stdout', 'stderr'].map((stream) => new Element({ streamCount: stream }));
  get('render-job-state').dataset = { statusUrl: '/jobs/1/status/', logsUrl: '/jobs/1/logs/' };
  const status = { active, job: { status: active ? 'running' : 'succeeded', status_label: 'Running', command: [] },
    summary: { cursor: 1, latest: { line: 'last line', stream: 'stdout' }, streams: { stdout: { first_lines: ['a', 'b', 'c'], last_line: 'z', line_count: 10 } }, progress: { percent: 45.26, label: 'Reported progress' } } };
  get('job-initial-state').textContent = JSON.stringify(status);
  const calls = [];
  const pending = [];
  const timers = [];
  const fetch = async (url) => {
    calls.push(url);
    if (url.pathname.endsWith('/status/')) return { ok: true, json: async () => ({ ...status, output_paging: { stream: url.searchParams.get('output_stream') || 'stdout', total_pages: totalPages } }) };
    const selectedPage = url.searchParams.get('page') === 'latest' ? totalPages : Number(url.searchParams.get('page') || totalPages);
    const earlier = selectedPage < totalPages;
    const data = { ...page([row(selectedPage, `${url.searchParams.get('stream')} ${earlier ? 'earlier' : 'line'}\n`)], selectedPage > 1, earlier),
      pagination: { page: selectedPage, total_pages: totalPages }, stream: url.searchParams.get('stream') };
    if (deferred) await new Promise((resolve) => pending.push(resolve));
    return { ok: true, json: async () => data };
  };
  const context = { document: { getElementById: get, querySelectorAll: (query) => ({ '[data-output-mode]': modes, '[data-output-stream]': streams, '[data-stream-count]': counts })[query] || [] },
    window: { RenderJobOutput: { OutputBuffer, preview }, location: { href: 'http://localhost/jobs/1/' }, setTimeout: (callback) => timers.push(callback) },
    fetch, URL, AbortController, console };
  vm.runInNewContext(fs.readFileSync(require.resolve('../static/js/render_job_detail.js'), 'utf8'), context);
  return { get, modes, streams, calls, pending, timers, setPageCount: (count) => { totalPages = count; status.summary.cursor += 1; } };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

test('preview is the default; scroll loads lazily; expand changes layout without refetching', async () => {
  const browser = browserHarness();
  assert.equal(browser.calls.length, 0);
  assert.equal(browser.modes[0].attributes['aria-pressed'], 'true');
  assert.equal(browser.get('job-output-first').textContent, 'a\nb\nc');
  assert.match(browser.get('job-output-omitted').textContent, /6 lines omitted/);
  browser.modes[1].click();
  await settle();
  assert.equal(browser.calls.length, 1);
  assert.equal(browser.get('job-output-text').textContent, 'stdout line\n');
  assert.ok(browser.get('job-output-text').classes.has('job-output-scroll'));
  browser.modes[2].click();
  assert.equal(browser.calls.length, 1);
  assert.ok(browser.get('job-output-text').classes.has('job-output-expand'));
  assert.ok(!browser.get('job-output-text').classes.has('job-output-scroll'));
  browser.modes[0].click();
  assert.equal(browser.get('job-output-full').hidden, true);
});

test('an old in-flight stdout response cannot overwrite the selected stderr stream', async () => {
  const browser = browserHarness({ deferred: true });
  browser.modes[1].click();
  browser.streams[1].click();
  browser.pending[0]();
  await settle();
  assert.notEqual(browser.get('job-output-text').textContent, 'stdout line\n');
  browser.pending[1]();
  await settle();
  assert.equal(browser.get('job-output-text').textContent, 'stderr line\n');
});

test('status updates request no raw logs and do not reset the selected output view', async () => {
  const browser = browserHarness({ active: true });
  browser.modes[2].click();
  await settle();
  await browser.timers.shift()();
  await settle();
  const statusCall = browser.calls.find((url) => url.pathname.endsWith('/status/'));
  assert.equal(statusCall.searchParams.get('include_logs'), '0');
  assert.equal(browser.modes[2].attributes['aria-pressed'], 'true');
  assert.ok(browser.get('job-output-text').classes.has('job-output-expand'));
  assert.equal(browser.get('job-output-text').textContent, 'stdout line\n');
});

test('switching streams preserves an earlier output window and its scroll position', async () => {
  const browser = browserHarness({ hasOlder: true });
  browser.modes[1].click();
  await settle();
  browser.get('job-output-previous').click();
  await settle();
  assert.equal(browser.get('job-output-text').textContent, 'stdout earlier\n');
  browser.get('job-output-text').scrollTop = 42;
  browser.streams[1].click();
  await settle();
  const requests = browser.calls.length;
  browser.streams[0].click();
  await settle();
  assert.equal(browser.calls.length, requests);
  assert.equal(browser.get('job-output-text').textContent, 'stdout earlier\n');
  assert.equal(browser.get('job-output-text').scrollTop, 42);
  browser.modes[0].click();
  browser.modes[1].click();
  assert.equal(browser.get('job-output-text').scrollTop, 42);
});

test('single-page output hides paging and jump-to-bottom scrolls without refetching', async () => {
  const browser = browserHarness();
  browser.modes[1].click();
  await settle();
  assert.equal(browser.get('job-output-pagination').hidden, true);
  const output = browser.get('job-output-text');
  output.scrollHeight = 1000;
  output.clientHeight = 100;
  output.scrollTop = 100;
  output.listeners.scroll();
  assert.equal(browser.get('job-output-bottom').hidden, false);
  const requests = browser.calls.length;
  browser.get('job-output-bottom').click();
  assert.equal(output.scrollTop, 1000);
  assert.equal(browser.calls.length, requests);
  assert.equal(browser.get('job-output-bottom').hidden, true);
});

test('page arrows show exact positions, replace page contents, and return to the latest page', async () => {
  const browser = browserHarness({ hasOlder: true });
  browser.modes[1].click();
  await settle();
  assert.equal(browser.get('job-output-pagination').hidden, false);
  assert.equal(browser.get('job-output-page-label').textContent, 'Page 2 of 2');
  assert.equal(browser.get('job-output-latest').disabled, true);
  browser.get('job-output-previous').click();
  await settle();
  assert.equal(browser.get('job-output-page-label').textContent, 'Page 1 of 2');
  assert.equal(browser.get('job-output-previous').disabled, true);
  assert.equal(browser.get('job-output-next').disabled, false);
  assert.equal(browser.get('job-output-text').textContent, 'stdout earlier\n');
  const output = browser.get('job-output-text');
  output.scrollHeight = 1000;
  output.clientHeight = 100;
  browser.get('job-output-latest').click();
  await settle();
  assert.equal(browser.get('job-output-page-label').textContent, 'Page 2 of 2');
  assert.equal(output.textContent, 'stdout line\n');
  assert.equal(output.scrollTop, 1000);
});

test('page counts update without replacing an older page being read', async () => {
  const browser = browserHarness({ active: true, hasOlder: true });
  browser.modes[1].click();
  await settle();
  browser.get('job-output-previous').click();
  await settle();
  browser.setPageCount(3);
  await browser.timers.shift()();
  await settle();
  assert.equal(browser.get('job-output-page-label').textContent, 'Page 1 of 3');
  assert.equal(browser.get('job-output-text').textContent, 'stdout earlier\n');
});

test('live page rollover preserves a reader above the bottom until Latest page is selected', async () => {
  const browser = browserHarness({ active: true, hasOlder: true });
  browser.modes[1].click();
  await settle();
  const output = browser.get('job-output-text');
  output.scrollHeight = 1000;
  output.clientHeight = 100;
  output.scrollTop = 0;
  browser.setPageCount(3);
  await browser.timers.shift()();
  await settle();
  assert.equal(browser.get('job-output-page-label').textContent, 'Page 2 of 3');
  assert.equal(output.scrollTop, 0);
  browser.get('job-output-latest').click();
  await settle();
  assert.equal(browser.get('job-output-page-label').textContent, 'Page 3 of 3');
  assert.equal(output.scrollTop, 1000);
});
