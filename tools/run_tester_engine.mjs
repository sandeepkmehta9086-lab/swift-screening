// Runs Postman collections through the in-browser API tester's engine
// (src/swift_screening/api/tester_engine.js) under Node, so the exact code the browser page runs
// is checked against a live server (tests/integration/test_api_tester.py calls this).
//
// Usage: node tools/run_tester_engine.mjs <baseUrl> <environment.json> <collection.json>...
// Prints one line per request and a JSON summary as the last line; exit code 1 on any failure.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const engineFile = fileURLToPath(new URL("../src/swift_screening/api/tester_engine.js", import.meta.url));
vm.runInThisContext(readFileSync(engineFile, "utf8"), { filename: engineFile });
const E = globalThis.PostmanEngine;

const [, , baseUrl, envPath, ...collections] = process.argv;
const env = JSON.parse(readFileSync(envPath, "utf8"));
const environment = env.values.map((v) => ({ ...v, value: v.key === "baseUrl" ? baseUrl : v.value }));

const totals = [];
let bad = 0;
for (const path of collections) {
  const collection = JSON.parse(readFileSync(path, "utf8"));
  const scope = E.newScope({
    environment,
    collection: Object.fromEntries((collection.variable || []).map((v) => [v.key, v.value])),
  });
  const { nodes } = E.index(collection);
  console.log(`\n# ${collection.info.name}`);
  const { results, stopped } = await E.runSequence(nodes, {
    scope,
    onResult: (r) => {
      const fails = r.tests.filter((t) => !t.passed && !t.skipped);
      const status = r.response ? r.response.status : "ERR";
      console.log(`${fails.length || r.error ? "FAIL" : "ok  "} [${status}] ${r.name}${r.polls ? ` (polled ${r.polls}x)` : ""}`);
      if (r.error) console.log(`       x ${r.error}`);
      fails.forEach((t) => console.log(`       x ${t.name}: ${t.error}`));
    },
  });
  const s = E.summarize(results);
  if (stopped) console.log(`run stopped: ${stopped}`);
  console.log(`${s.passed} assertions passed, ${s.failed} failed (${s.requests} requests)`);
  bad += s.failed + (stopped ? 1 : 0) + results.filter((r) => r.error).length;
  totals.push({ collection: collection.info.name, ...s, stopped });
}
console.log(JSON.stringify(totals));
process.exit(bad ? 1 : 0);
