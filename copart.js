// Katru dienu pārbauda copart.fi un VIENMĒR nosūta vienu ntfy ziņu: ir / nav / neizdevās.
// Tikai lasa publiskās lapas. Ja vietne rāda pārbaudi pret robotiem, to neapiet, bet paziņo.
const BASE = process.env.COPART_BASE || 'https://www.copart.fi';
const NTFY = process.env.NTFY_URL || 'https://ntfy.sh';
const TOPIC = process.env.NTFY_TOPIC;
const WAIT = Number(process.env.WAIT_MS || 45000);

const QUERIES = [
  { name: 'Honda Civic', q: 'honda civic', kind: 'civic', own: /\bhonda\b.*\b(civic|type[\s-]?r)\b/i },
  { name: 'Mitsubishi', q: 'mitsubishi', kind: 'lancer', own: /\bmitsubishi\b/i },
  { name: 'Subaru', q: 'subaru', kind: 'impreza', own: /\bsubaru\b/i },
];

const NAMED = {
  civic: /\btype[\s-]?r\b/i,
  lancer: /\bevo(lution)?(\b|[\s-]?([ivx]+|\d+)\b)/i,
  impreza: /\b(wrx|sti)\b/i,
};
const DIESEL_HYBRID = /diesel|hybrid|\bdi-?d\b|c[dt]{2}i|i-?dtec|e:?hev|\bima\b/i;

// Vai ir vērts atvērt detaļu lapu?
function needsDetail(kind, title) {
  const t = title.replace(/(\d),(\d)/g, '$1.$2');
  if (NAMED[kind].test(t)) return true;
  if (kind === 'civic') return !DIESEL_HYBRID.test(t) && !/\b(1\.[34578]|2\.2)/.test(t);
  if (kind === 'lancer') return /lancer/i.test(t) && !DIESEL_HYBRID.test(t) && !/\b1\.[35689]/.test(t);
  return /impreza|wrx/i.test(t);
}

function parseDetail(text) {
  const get = (label) => {
    const m = text.match(new RegExp('(?:^|\\n)[ \\t]*' + label + ':[ \\t]*\\n?[ \\t]*([^\\n]*)', 'i'));
    return m ? m[1].trim() : '';
  };
  const num = (s) => { const m = s.replace(/(\d)\s+(?=\d)/g, '$1').match(/\d+/); return m ? Number(m[0]) : null; };
  return {
    bid: (text.match(/Current Bid:?\s*\n\s*([^\n]+)/i) || [])[1]?.trim() || '',
    kw: num(get('Engine Output')), cc: num(get('Engine Capacity').replace(/cm.*$/i, '')),
    drive: get('Drive'), fuel: get('Fuel'), spec: get('Model Specifier'), info: get('Additional Info'),
    km: get('Meter Readout'), primary: get('Primary Damage'), secondary: get('Secondary Damage'),
    location: get('Location'), sale: get('Sale Date'),
    starts: /\nEngine Starts\b/i.test(text) ? 'jā' : 'nav apstiprināts',
  };
}

// 'yes' | 'maybe' | 'similar' | 'no'
function classify(kind, title, d) {
  if (NAMED[kind].test([title, d.spec, d.info].join(' | '))) return 'yes';
  if (kind === 'lancer' && /ralliart/i.test(title + ' ' + d.spec)) return 'similar';
  if (DIESEL_HYBRID.test([title, d.spec, d.fuel].join(' '))) return 'no';
  const { kw, cc } = d;
  const between = (a, b) => cc === null || (cc >= a && cc <= b);
  const fwd = /fwd|front/i.test(d.drive);
  const awd = /awd|4wd|4x4|all/i.test(d.drive);
  const rule = {
    civic: [{ a: 1590, b: 1600, kw: 130 }, { a: 1990, b: 2000, kw: 140 }],
    lancer: [{ a: 1980, b: 2005, kw: 180 }],
    impreza: [{ a: 1990, b: 2000, kw: 150 }, { a: 2450, b: 2465, kw: 150 }],
  }[kind].filter((r) => between(r.a, r.b));
  if (!rule.length) return 'no';
  if (kind === 'lancer' && fwd) return 'no';
  if (kw === null) return 'maybe';
  if (kind === 'lancer' && kw >= 170 && kw < 180) return 'similar';
  const min = Math.min(...rule.map((r) => r.kw));
  if (kw < min - 5) return 'no';
  if (kw < min || cc === null || (kind === 'lancer' && !awd)) return 'maybe';
  return 'yes';
}

class Blocked extends Error {}

async function assertNotBlocked(page, res) {
  const html = await page.content().catch(() => '');
  const body = await page.evaluate(() => document.body?.innerText || '').catch(() => '');
  if ((res && [403, 429].includes(res.status())) || /Request unsuccessful|Incapsula incident|Additional security check/i.test(html + body)
      || (body.trim().length < 50 && /_Incapsula_Resource/.test(html))) {
    throw new Blocked(`vietne bloķē automātisko pārbaudi (HTTP ${res ? res.status() : '?'})`);
  }
}

async function open(page, path, ready, arg) {
  const res = await page.goto(BASE + path, { waitUntil: 'domcontentloaded', timeout: WAIT });
  try {
    await page.waitForFunction(ready, arg, { timeout: WAIT });
  } catch (e) {
    await assertNotBlocked(page, res);
    throw new Error(`rezultāti neielādējās (HTTP ${res ? res.status() : '?'})`);
  }
}

async function search(page, q) {
  await open(page, `/en/lotSearchResults?free=true&query=${encodeURIComponent(q)}`, () =>
    location.pathname.includes('noSearchResults') ||
    (/\d/.test(document.querySelector('search-results-header h3')?.innerText || '') &&
      document.querySelector('tbody tr a[href*="/lot/"]')));
  if (page.url().includes('noSearchResults')) return [];
  const total = Number((await page.locator('search-results-header h3').first().innerText()).replace(/\D/g, ''));
  const lots = new Map();
  for (let p = 0; p < 20; p++) {
    const rows = await page.$$eval('tbody tr', (trs) => trs.map((tr) => ({
      id: (tr.querySelector('a[href*="/lot/"]')?.getAttribute('href') || '').match(/\/lot\/(\d+)/)?.[1],
      title: tr.querySelector('.search_result_lot_detail')?.innerText.trim() || '',
    })));
    rows.filter((r) => r.id && r.title).forEach((r) => lots.set(r.id, r));
    if (lots.size >= total) break;
    const next = page.locator('.p-paginator-next').first();
    if (!(await next.count()) || (await next.isDisabled())) break;
    const before = await page.locator('.p-paginator-current').first().innerText();
    const firstId = rows[0]?.id;
    await next.click();
    await page.waitForFunction(([b, id]) =>
      document.querySelector('.p-paginator-current')?.innerText !== b &&
      !(document.querySelector('tbody tr a[href*="/lot/"]')?.getAttribute('href') || id).includes(id),
    [before, firstId], { timeout: WAIT });
  }
  if (lots.size < total) throw new Error(`"${q}": nolasīti tikai ${lots.size} no ${total} ierakstiem`);
  return [...lots.values()];
}

async function detail(page, id) {
  await open(page, `/en/lot/${id}`, (n) => {
    const t = document.body?.innerText || '';
    return t.includes(n) && /Sale Date:/.test(t) && /Full vehicle details/.test(t);
  }, id);
  return parseDetail(await page.evaluate(() => document.body.innerText));
}

async function retry(fn) {
  try { return await fn(); } catch (e) {
    if (e instanceof Blocked) throw e;
    await new Promise((r) => setTimeout(r, Number(process.env.RETRY_MS || 10000)));
    return fn();
  }
}

async function run() {
  const { chromium } = require('playwright');
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 1400, height: 1000 }, locale: 'en-GB' });
    const hits = [], counts = {};
    for (const { name, q, kind, own } of QUERIES) {
      const lots = (await retry(() => search(page, q))).filter((l) => own.test(l.title));
      counts[name] = lots.length;
      for (const lot of lots.filter((l) => needsDetail(kind, l.title))) {
        let d = null, verdict;
        try { d = await retry(() => detail(page, lot.id)); verdict = classify(kind, lot.title, d); }
        catch (e) { if (e instanceof Blocked) throw e; verdict = NAMED[kind].test(lot.title) ? 'yes' : 'maybe'; }
        if (verdict !== 'no') hits.push({ ...lot, d, verdict });
      }
    }
    return { hits, counts };
  } finally { await browser.close(); }
}

const when = (h) => { const t = Date.parse((h.d?.sale || '').replace(/^\w+day, ?/i, '').replace(/\s*(EET|EEST)\s*$/i, '')); return isNaN(t) ? Infinity : t; };

function compose({ hits, counts }) {
  const seen = Object.entries(counts).map(([k, v]) => `${k}: ${v}`).join(', ');
  const main = hits.filter((h) => h.verdict === 'yes' || h.verdict === 'maybe').sort((a, b) => when(a) - when(b));
  const similar = hits.filter((h) => h.verdict === 'similar').sort((a, b) => when(a) - when(b));
  const line = (h) => {
    const d = h.d, url = `https://www.copart.fi/en/lot/${h.id}`;
    const note = { maybe: ' (iespējams, jāpārbauda)', similar: ' (līdzīgs, nav Evo)' }[h.verdict] || '';
    if (!d) return `${h.title}${note}\nDetaļas neizdevās nolasīt.\n${url}`;
    return [`${h.title}${note}: ${d.bid || 'cena nav zināma'}`,
      `Izsole: ${d.sale || '?'}`,
      `${d.km || '?'} km, ${d.kw ?? '?'} kW, ${d.drive || 'piedziņa ?'}`,
      `Bojājumi: ${[d.primary, d.secondary].filter(Boolean).join(' / ') || '?'}`,
      `Dzinējs startē: ${d.starts}. Vieta: ${d.location || '?'}`, url].join('\n');
  };
  const body = [...main, ...similar].map(line);
  if (!main.length) {
    return { title: 'Copart.fi: nav neviena Type R, Evo vai WRX', priority: 3, tags: ['zzz'], click: BASE,
      message: [`Apskatīti sludinājumi: ${seen}.`, ...body].join('\n\n') };
  }
  const sure = main.find((h) => h.verdict === 'yes'), top = sure || main[0];
  return { title: `Copart.fi: ${sure ? 'atrasta' : 'varbūt atrasta'} ${top.title}${top.d?.bid ? ', ' + top.d.bid : ''}`,
    priority: sure ? 5 : 4, tags: ['racing_car'], click: `https://www.copart.fi/en/lot/${top.id}`,
    message: [...body, `Apskatīti: ${seen}.`].join('\n\n') };
}

async function notify(msg) {
  let message = msg.message;
  while (Buffer.byteLength(message) > 3900) message = message.slice(0, -50);
  for (let i = 0; ; i++) {
    try {
      const r = await fetch(NTFY, { method: 'POST', body: JSON.stringify({ topic: TOPIC, ...msg, message }) });
      if (!r.ok) throw new Error(`ntfy HTTP ${r.status}`);
      return;
    } catch (e) { if (i >= 2) throw e; await new Promise((r) => setTimeout(r, 5000)); }
  }
}

async function main() {
  if (!TOPIC) throw new Error('Nav norādīts NTFY_TOPIC');
  let msg;
  try { msg = compose(await run()); }
  catch (e) {
    process.exitCode = 1;
    msg = { title: 'Copart.fi pārbaude neizdevās', priority: 4, tags: ['warning'], click: BASE,
      message: `Iemesls: ${String(e.message).split('\n')[0]}. Nav zināms, vai mašīnas šodien ir.` };
  }
  console.log(msg.title + '\n' + msg.message);
  await notify(msg);
}

if (require.main === module) main().catch((e) => { console.error(e.message); process.exit(1); });
module.exports = { needsDetail, parseDetail, classify, compose };
