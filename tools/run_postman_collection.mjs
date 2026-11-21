// Minimal, dependency-free runner for a Postman v2.1 collection (CI smoke / when newman is not
// available). Executes requests in order with the collection's own test scripts through a small
// `pm` + chai-style `expect` shim (the subset the swift-screening collections use).
//
// Usage: node tools/run_postman_collection.mjs <collection.json> <environment.json> [baseUrl]
// Exit code 1 if any test fails.
import { readFileSync } from "node:fs";

const [, , collectionPath, envPath, baseOverride] = process.argv;
const collection = JSON.parse(readFileSync(collectionPath, "utf8"));
const env = Object.fromEntries(JSON.parse(readFileSync(envPath, "utf8")).values.map((v) => [v.key, v.value]));
if (baseOverride) env.baseUrl = baseOverride;
const vars = Object.fromEntries((collection.variable || []).map((v) => [v.key, v.value]));
const sub = (s) => String(s).replace(/\{\{(\w+)\}\}/g, (_, k) => (k in vars ? vars[k] : env[k] ?? ""));

class AssertionError extends Error {}
function expect(actual) {
  let negate = false;
  const ok = (cond, msg) => {
    if (negate ? cond : !cond) throw new AssertionError(`${negate ? "not " : ""}${msg} (got ${JSON.stringify(actual)?.slice(0, 200)})`);
  };
  const deepEq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const chain = {
    eql: (v) => ok(deepEq(actual, v), `eql ${JSON.stringify(v)}`),
    include: (v) => ok(actual != null && actual.includes(v), `include ${JSON.stringify(v)}`),
    match: (re) => ok(re.test(actual), `match ${re}`),
    oneOf: (list) => ok(list.some((x) => deepEq(x, actual)), `oneOf ${JSON.stringify(list)}`),
    a: (t) => { ok(typeof actual === t || (t === "array" && Array.isArray(actual)), `a ${t}`); return chain; },
    below: (n) => ok(actual < n, `below ${n}`),
    above: (n) => ok(actual > n, `above ${n}`),
    least: (n) => ok(actual >= n, `at least ${n}`),
    property: (k) => ok(actual != null && typeof actual === "object" && k in actual, `have property ${JSON.stringify(k)}`),
    get exist() { ok(actual !== undefined && actual !== null, "exist"); return chain; },
  };
  chain.an = chain.a;
  chain.that = chain; chain.is = chain;
  Object.defineProperty(chain, "empty", { get() { ok(actual != null && actual.length === 0, "empty"); return chain; } });
  chain.to = chain; chain.be = chain; chain.have = chain; chain.at = chain;
  Object.defineProperty(chain, "not", { get() { negate = !negate; return chain; } });
  return chain;
}

let failures = 0, passes = 0;
async function run(item, scripts) {
  if (item.item) { for (const child of item.item) await run(child, [...scripts, ...(item.event || [])]); return; }
  let attempts = 0;
  while (true) {
    const req = item.request;
    const headers = Object.fromEntries((req.header || []).map((h) => [h.key, sub(h.value)]));
    const auth = req.auth || collection.auth;
    if (auth && auth.type === "apikey") {
      const a = Object.fromEntries(auth.apikey.map((x) => [x.key, x.value]));
      headers[a.key] = sub(a.value);
    } else if (auth && auth.type === "bearer") {
      const b = Object.fromEntries(auth.bearer.map((x) => [x.key, x.value]));
      headers.Authorization = `Bearer ${sub(b.token)}`;
    }
    const url = typeof req.url === "string" ? req.url : req.url.raw;
    const res = await fetch(sub(url), { method: req.method, headers, body: req.body ? sub(req.body.raw ?? "") : undefined });
    const text = await res.text();
    let next = null;
    const tests = [];
    const pm = {
      response: {
        code: res.status,
        json: () => JSON.parse(text),
        text: () => text,
        headers: { get: (k) => res.headers.get(k) },
        to: { have: { status: (s) => { if (res.status !== s) throw new AssertionError(`status ${s} (got ${res.status}: ${text.slice(0, 200)})`); } } },
      },
      test: (name, fn) => { try { fn(); tests.push([name, null]); } catch (e) { tests.push([name, e.message]); } },
      expect,
      collectionVariables: { get: (k) => vars[k], set: (k, v) => { vars[k] = v; } },
      info: { requestName: item.name },
      execution: { setNextRequest: (n) => { next = n; } },
    };
    const code = [...scripts, ...(item.event || [])].filter((e) => e.listen === "test").map((e) => e.script.exec.join("\n"));
    for (const c of code) {
      try { new Function("pm", "setTimeout", c)(pm, () => {}); } catch (e) { tests.push(["script", e.message]); }
    }
    if (next === item.name && attempts < 60) { attempts++; await new Promise((r) => setTimeout(r, 500)); continue; }
    const bad = tests.filter(([, e]) => e);
    failures += bad.length; passes += tests.length - bad.length;
    console.log(`${bad.length ? "FAIL" : "ok  "} [${res.status}] ${item.name}${attempts ? ` (polled ${attempts}x)` : ""}`);
    for (const [n, e] of bad) console.log(`       x ${n}: ${e}`);
    return;
  }
}

for (const folder of collection.item) { console.log(`\n# ${folder.name}`); await run(folder, collection.event || []); }
console.log(`\n${passes} assertions passed, ${failures} failed`);
process.exit(failures ? 1 : 0);
