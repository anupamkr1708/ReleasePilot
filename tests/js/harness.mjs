// Runs the real target-app/frontend/app.js under Node with a minimal DOM stub.
// usage: node harness.mjs <frontend_dir> <base_url> <scenario-json>
// Prints one JSON document describing what the page did and every request it sent.
import { cpSync, mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const [src, base, spec] = process.argv.slice(2);
const scenario = JSON.parse(spec);
const work = mkdtempSync(join(tmpdir(), 'rp-fe-'));
cpSync(src, work, { recursive: true });
writeFileSync(join(work, 'package.json'), '{"type":"module"}');

class El {
  constructor(tag) { this.tag = tag; this.kids = []; this.listeners = {}; this.textContent = ''; this.disabled = false; this.hidden = false; this.value = ''; this.type = ''; this.parent = null; }
  addEventListener(t, f) { this.listeners[t] = f; }
  detach() { if (this.parent) this.parent.kids = this.parent.kids.filter((k) => k !== this); this.parent = null; }
  append(...c) { for (const n of c) { n.detach(); n.parent = this; this.kids.push(n); } }
  prepend(n) { n.detach(); n.parent = this; this.kids.unshift(n); }
  after(n) { const i = this.parent.kids.indexOf(this); n.detach(); n.parent = this.parent; this.parent.kids.splice(i + 1, 0, n); }
  async fire(type) { await this.listeners[type]?.({ preventDefault() {} }); }
}
const form = new El('form'), tier = new El('select'), button = new El('button'), result = new El('div'), label = new El('label');
tier.options = [{ textContent: 'Choose' }, { textContent: 'Standard' }, { textContent: 'Member' }];
tier.insertBefore = () => {};
form.kids = [label, tier, button]; [label, tier, button].forEach((k) => (k.parent = form));
const main = new El('main'); main.kids = [form]; form.parent = main;
label.textContent = 'Customer type'; button.textContent = 'Request quote';
result.textContent = 'Awaiting request';
globalThis.document = {
  querySelector: (s) => ({ form, select: tier, button, '#result': result, label })[s],
  createElement: (t) => new El(t),
};
globalThis.location = { search: scenario.search || '' };
const requests = [];
const realFetch = globalThis.fetch;
let failNext = 0;
globalThis.fetch = async (url, init = {}) => {
  const entry = { method: init.method || 'GET', url, key: init.headers?.['Idempotency-Key'] ?? null, body: init.body ?? null };
  requests.push(entry);
  if (failNext > 0) { failNext--; throw new TypeError('network down'); }
  const response = await realFetch(base + url, init);
  entry.status = response.status;
  return response;
};

await import(pathToFileURL(join(work, 'app.js')).href);
const out = { steps: [], clicks: [], requests };
const names = form.kids.filter((k) => k.tag === 'button').map((k) => k.textContent);
out.layout = { label: label.textContent, buttons: names, note: main.kids.filter((k) => k.tag === 'p').map((k) => k.textContent)[0] ?? null, hidden: form.hidden, result: result.textContent };
for (const step of scenario.steps || []) {
  if (step.set) tier.value = step.set;
  if (step.failNext) failNext = step.failNext;
  if (step.click === 'final') await form.fire('submit');
  if (step.click === 'preview') await form.kids.find((k) => k.textContent === step.name).fire('click');
  out.steps.push({ result: result.textContent, buttonDisabled: button.disabled });
  if (step.click) out.clicks.push(result.textContent);
}
console.log(JSON.stringify(out));
