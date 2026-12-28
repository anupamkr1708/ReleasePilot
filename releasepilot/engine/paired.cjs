// Private two-phase worker. The supervisor owns the ASGI gate and durable claim.
// Only fixed role operations and body fingerprints cross this process boundary.
'use strict';
const {chromium} = require('playwright');
const {createHash, randomUUID} = require('node:crypto');
const lines = require('node:readline').createInterface({input: process.stdin});
const input = lines[Symbol.asyncIterator]();
const check = ok => { if (!ok) throw Error('unproven'); };
const hash = b => createHash('sha256').update(b).digest('hex');
let browser, stage = 'launch';
async function framed(message, limit, read, outbound=false) {
  const headers = await message.headersArray();
  const all = name => headers.filter(h => h.name.toLowerCase() === name).map(h => h.value);
  const lens = all('content-length');
  check(all('content-type').length === 1 && all('content-type')[0] === 'application/json');
  check(!all('transfer-encoding').length && !all('content-encoding').length);
  // Chromium may omit its own computed length from routed request metadata.
  // The admission gate requires the actual header and fingerprints those exact bytes.
  if (!outbound || lens.length)
    check(lens.length === 1 && /^[1-9]\d{0,4}$/.test(lens[0]) && +lens[0] <= limit);
  const bytes = await read();
  check(bytes && bytes.length > 0 && bytes.length <= limit && (!lens.length || bytes.length === +lens[0]));
  return hash(bytes);
}

async function run() {
  const plan = JSON.parse((await input.next()).value);
  const {entry, destination, steps, limit, timeout, executable} = plan;
  const origin = new URL(entry).origin;
  check(/^http:\/\/127\.0\.0\.1:\d+$/.test(origin) && new URL(destination).origin === origin);
  check(!new URL(destination).search && !new URL(destination).hash);
  browser = await chromium.launch({headless:true, executablePath:executable, timeout,
    args:['--host-resolver-rules=EXCLUDE 127.0.0.1, MAP * ~NOTFOUND']});
  const ctx = await browser.newContext({serviceWorkers:'block',acceptDownloads:false});
  ctx.setDefaultTimeout(timeout);
  const page = await ctx.newPage();
  let armed = false, bad = false, navigated = false, request = null, exchange;
  ctx.on('page', () => { bad = true; });
  await ctx.routeWebSocket('**/*', ws => { bad = true; ws.close(); });
  ctx.on('request', req => {
    if (req.method() !== 'GET') {
      if (request || !armed || req.method() !== 'POST' || req.url() !== destination) bad = true;
      else { request = req; exchange = randomUUID(); }
    }
  });
  await ctx.route('**/*', route => {
    const r = route.request();
    if (!bad && !r.redirectedFrom() && r.frame() === page.mainFrame()) {
      if (!navigated && r.method() === 'GET' && r.url() === entry && r.isNavigationRequest()) {
        navigated = true;
        return route.continue();
      }
      if (armed && r === request && ['fetch','xhr'].includes(r.resourceType()) &&
          r.postDataBuffer()?.length <= limit)
        return route.continue();
    }
    bad = true;
    return route.abort();
  });
  stage = 'entry';
  const initial = await page.goto(entry);
  check(initial && initial.status() === 200 && !initial.request().redirectedFrom() && page.url() === entry);
  const button = steps.pop();
  for (const step of steps) {
    const control = page.getByRole(step.role, {name:step.name,exact:true});
    check(await control.count() === 1);
    if (step.action === 'fill') await control.fill(step.value);
    else { check(step.action === 'select'); await control.selectOption({value:step.value}); }
  }
  const submit = page.getByRole('button', {name:button.name,exact:true});
  check(!bad && !request && button.action === 'click' && await submit.count() === 1 &&
        await submit.isEnabled() && page.url() === entry);
  stage = 'dispatch';
  process.stdout.write('ready\n');
  check((await input.next()).value === 'dispatch' && !bad && page.url() === entry);
  armed = true;
  const [response] = await Promise.all([
    page.waitForResponse(r => r.request() === request, {timeout}),
    submit.click({timeout})
  ]);
  stage = 'pair';
  process.stdout.write('phase:pair\n');
  const completed = await Promise.race([response.finished(),
    new Promise(resolve => setTimeout(() => resolve('timeout'),timeout).unref())]);
  stage = 'completion';
  check(completed === null);
  stage = 'identity';
  check(!bad && request && response.request() === request && !request.redirectedFrom() &&
        !request.redirectedTo() && !response.fromServiceWorker() && response.url() === destination);
  stage = 'status';
  check(response.status() >= 200 && response.status() < 300);
  stage = 'request';
  process.stdout.write('phase:request\n');
  const sent = await framed(request,limit,() => request.postDataBuffer(),true);
  stage = 'response';
  process.stdout.write('phase:response\n');
  const result = {exchange, status:response.status(), request:sent,
    response:await framed(response,limit,() => response.body())};
  armed = false;
  process.stdout.write('phase:closing\n');
  await ctx.close();
  check(!bad);
  return result;
}
lines.on('close', () => { if (browser) browser.close().catch(() => { process.exitCode = 1; }); });
(async () => {
  try {
    const result = await run();
    process.stdout.write('phase:context_closed\n');
    await browser.close();
    process.stdout.write(JSON.stringify(result)+'\n', () => process.exit(0));
  } catch {
    if (browser) await browser.close();
    process.stdout.write(stage+'\n', () => process.exit(1));
  }
})().catch(() => { process.exitCode = 1; });
