// Postman-compatible request runner used by the in-browser API tester (GET /).
//
// Runs Postman v2.1 collection items with their own pre-request and test scripts through a `pm`
// sandbox and a chai-style `expect` (the API surface Postman scripts commonly use). Pure: no DOM
// access, so the same file also runs under Node (tools/run_tester_engine.mjs) for automated
// checks. Exposes `globalThis.PostmanEngine`.
//
// Variable precedence follows Postman: local > environment > collection > globals.
(function (root) {
  "use strict";

  // ------------------------------------------------------------------ helpers
  const isObj = (v) => v !== null && typeof v === "object";
  const clone = (v) => (v === undefined ? undefined : JSON.parse(JSON.stringify(v)));
  const show = (v) => {
    if (typeof v === "string") return JSON.stringify(v.length > 160 ? v.slice(0, 160) + "…" : v);
    if (v === undefined) return "undefined";
    if (typeof v === "function") return "[Function]";
    if (v instanceof RegExp) return String(v);
    try {
      const s = JSON.stringify(v);
      return s === undefined ? String(v) : s.length > 200 ? s.slice(0, 200) + "…" : s;
    } catch (e) {
      return String(v);
    }
  };
  function deepEqual(a, b) {
    if (a === b) return true;
    if (typeof a === "number" && typeof b === "number") return Number.isNaN(a) && Number.isNaN(b);
    if (!isObj(a) || !isObj(b)) return false;
    if (Array.isArray(a) !== Array.isArray(b)) return false;
    if (a instanceof Date && b instanceof Date) return a.getTime() === b.getTime();
    const ka = Object.keys(a), kb = Object.keys(b);
    if (ka.length !== kb.length) return false;
    return ka.every((k) => Object.prototype.hasOwnProperty.call(b, k) && deepEqual(a[k], b[k]));
  }
  const typeOf = (v) => {
    if (v === null) return "null";
    if (Array.isArray(v)) return "array";
    if (v instanceof RegExp) return "regexp";
    if (v instanceof Date) return "date";
    return typeof v;
  };
  const sizeOf = (v) => {
    if (v == null) return undefined;
    if (typeof v === "string" || Array.isArray(v)) return v.length;
    if (v instanceof Map || v instanceof Set) return v.size;
    if (isObj(v)) return Object.keys(v).length;
    return undefined;
  };

  // ------------------------------------------------------------------ chai-style expect
  class AssertionError extends Error {
    constructor(message) {
      super(message);
      this.name = "AssertionError";
    }
  }

  function expect(actual, message) {
    const flags = { negate: false, deep: false };
    const fail = (positive, negative) => {
      const text = flags.negate ? negative : positive;
      throw new AssertionError((message ? message + ": " : "") + text);
    };
    const check = (cond, positive, negative) => {
      if (flags.negate ? cond : !cond) fail(positive, negative);
      return chain;
    };
    const A = () => show(actual);
    const chain = {};
    const word = (name) => Object.defineProperty(chain, name, { get: () => chain });
    ["to", "be", "been", "is", "that", "which", "and", "has", "have", "with", "at", "of", "same", "but", "does", "still", "also"].forEach(word);
    Object.defineProperty(chain, "not", { get: () => ((flags.negate = !flags.negate), chain) });
    Object.defineProperty(chain, "deep", { get: () => ((flags.deep = true), chain) });
    const prop = (name, fn) => Object.defineProperty(chain, name, { get: fn });

    const eql = (v) => check(deepEqual(actual, v), `expected ${A()} to deeply equal ${show(v)}`, `expected ${A()} to not deeply equal ${show(v)}`);
    const equal = (v) =>
      flags.deep ? eql(v) : check(actual === v, `expected ${A()} to equal ${show(v)}`, `expected ${A()} to not equal ${show(v)}`);
    chain.eql = chain.eqls = eql;
    chain.equal = chain.equals = chain.eq = equal;

    const include = (v) => {
      let ok = false;
      if (typeof actual === "string") ok = actual.includes(String(v));
      else if (Array.isArray(actual)) ok = actual.some((x) => (flags.deep || isObj(v) ? deepEqual(x, v) : x === v));
      else if (actual instanceof Set) ok = actual.has(v);
      else if (isObj(actual) && isObj(v)) ok = Object.keys(v).every((k) => deepEqual(actual[k], v[k]));
      else if (isObj(actual)) ok = Object.prototype.hasOwnProperty.call(actual, v);
      return check(ok, `expected ${A()} to include ${show(v)}`, `expected ${A()} to not include ${show(v)}`);
    };
    chain.include = chain.includes = chain.contain = chain.contains = include;
    chain.match = chain.matches = (re) =>
      check(re instanceof RegExp && re.test(String(actual)), `expected ${A()} to match ${re}`, `expected ${A()} not to match ${re}`);
    chain.string = (s) => check(typeof actual === "string" && actual.includes(s), `expected ${A()} to contain ${show(s)}`, `expected ${A()} to not contain ${show(s)}`);
    chain.oneOf = (list) =>
      check(Array.isArray(list) && list.some((x) => (flags.deep || isObj(x) ? deepEqual(x, actual) : x === actual)), `expected ${A()} to be one of ${show(list)}`, `expected ${A()} to not be one of ${show(list)}`);
    const a = (t) => {
      t = String(t).toLowerCase();
      return check(typeOf(actual) === t, `expected ${A()} to be a ${t}`, `expected ${A()} not to be a ${t}`);
    };
    chain.a = chain.an = a;
    chain.instanceOf = chain.instanceof = (C) => check(actual instanceof C, `expected ${A()} to be an instance of ${C && C.name}`, `expected ${A()} to not be an instance of ${C && C.name}`);
    const cmp = (op, label) => (n) => check(op(actual, n), `expected ${A()} to be ${label} ${show(n)}`, `expected ${A()} to not be ${label} ${show(n)}`);
    chain.above = chain.gt = chain.greaterThan = cmp((x, n) => x > n, "above");
    chain.below = chain.lt = chain.lessThan = cmp((x, n) => x < n, "below");
    chain.least = chain.gte = chain.greaterThanOrEqual = cmp((x, n) => x >= n, "at least");
    chain.most = chain.lte = chain.lessThanOrEqual = cmp((x, n) => x <= n, "at most");
    chain.within = (lo, hi) => check(actual >= lo && actual <= hi, `expected ${A()} to be within ${lo}..${hi}`, `expected ${A()} to not be within ${lo}..${hi}`);
    chain.closeTo = chain.approximately = (n, d) => check(Math.abs(actual - n) <= d, `expected ${A()} to be close to ${n} +/- ${d}`, `expected ${A()} not to be close to ${n} +/- ${d}`);
    const lengthOf = (n) => check(sizeOf(actual) === n, `expected ${A()} to have a length of ${n} but got ${sizeOf(actual)}`, `expected ${A()} to not have a length of ${n}`);
    chain.lengthOf = lengthOf;
    // `.length(n)` / `.lengthOf(n)` assert; `.length` alone is a language chain (`.length.above(2)`).
    Object.defineProperty(chain, "length", {
      get: () => {
        const proxyTarget = (n) => lengthOf(n);
        ["above", "below", "least", "most", "within", "gt", "lt", "gte", "lte"].forEach((k) => {
          proxyTarget[k] = (...args) => {
            const saved = actual;
            actual = sizeOf(saved);
            try {
              return chain[k](...args);
            } finally {
              actual = saved;
            }
          };
        });
        return proxyTarget;
      },
    });
    chain.property = (name, ...val) => {
      const has = actual != null && (isObj(actual) || typeof actual === "string") && name in Object(actual);
      if (!val.length) {
        check(has, `expected ${A()} to have property ${show(name)}`, `expected ${A()} to not have property ${show(name)}`);
        if (!flags.negate && has) actual = actual[name];
        return chain;
      }
      const ok = has && (flags.deep ? deepEqual(actual[name], val[0]) : actual[name] === val[0]);
      return check(ok, `expected ${A()} to have property ${show(name)} of ${show(val[0])}`, `expected ${A()} to not have property ${show(name)} of ${show(val[0])}`);
    };
    chain.ownProperty = chain.haveOwnProperty = (name) =>
      check(isObj(actual) && Object.prototype.hasOwnProperty.call(actual, name), `expected ${A()} to have own property ${show(name)}`, `expected ${A()} to not have own property ${show(name)}`);
    chain.keys = chain.key = (...ks) => {
      if (ks.length === 1 && Array.isArray(ks[0])) ks = ks[0];
      const own = isObj(actual) ? Object.keys(actual) : [];
      const ok = ks.every((k) => own.includes(k));
      return check(ok, `expected ${A()} to have keys ${show(ks)}`, `expected ${A()} to not have keys ${show(ks)}`);
    };
    chain.members = (list) => {
      const ok = Array.isArray(actual) && actual.length === list.length && list.every((x) => actual.some((y) => deepEqual(x, y)));
      return check(ok, `expected ${A()} to have the same members as ${show(list)}`, `expected ${A()} to not have the same members as ${show(list)}`);
    };
    chain.satisfy = chain.satisfies = (fn) => check(!!fn(actual), `expected ${A()} to satisfy the given function`, `expected ${A()} to not satisfy the given function`);
    chain.throw = chain.throws = chain.Throw = (pattern) => {
      let thrown = null;
      try {
        actual();
      } catch (e) {
        thrown = e;
      }
      let ok = thrown !== null;
      if (ok && pattern instanceof RegExp) ok = pattern.test(String(thrown && thrown.message));
      else if (ok && typeof pattern === "string") ok = String(thrown && thrown.message).includes(pattern);
      return check(ok, `expected function to throw`, `expected function to not throw`);
    };
    prop("exist", () => check(actual !== undefined && actual !== null, `expected ${A()} to exist`, `expected ${A()} to not exist`));
    prop("empty", () => check(sizeOf(actual) === 0, `expected ${A()} to be empty`, `expected ${A()} not to be empty`));
    prop("ok", () => check(!!actual, `expected ${A()} to be truthy`, `expected ${A()} to be falsy`));
    prop("true", () => check(actual === true, `expected ${A()} to be true`, `expected ${A()} to not be true`));
    prop("false", () => check(actual === false, `expected ${A()} to be false`, `expected ${A()} to not be false`));
    prop("null", () => check(actual === null, `expected ${A()} to be null`, `expected ${A()} to not be null`));
    prop("undefined", () => check(actual === undefined, `expected ${A()} to be undefined`, `expected ${A()} to not be undefined`));
    prop("NaN", () => check(Number.isNaN(actual), `expected ${A()} to be NaN`, `expected ${A()} not to be NaN`));
    return chain;
  }
  expect.fail = (msg) => {
    throw new AssertionError(msg || "expect.fail()");
  };

  // ------------------------------------------------------------------ variables
  // A scope holds the four variable layers. `environment` is an array of Postman env values
  // ({key, value, enabled, type}) so the UI can edit it in place; the others are plain objects.
  function newScope(init = {}) {
    return {
      environment: init.environment || [],
      collection: init.collection || {},
      globals: init.globals || {},
      local: init.local || {},
    };
  }
  const envEntry = (scope, key) => scope.environment.find((v) => v.key === key && v.enabled !== false);
  function lookup(scope, name) {
    if (Object.prototype.hasOwnProperty.call(scope.local, name)) return { found: true, value: scope.local[name] };
    const e = envEntry(scope, name);
    if (e) return { found: true, value: e.value };
    if (Object.prototype.hasOwnProperty.call(scope.collection, name)) return { found: true, value: scope.collection[name] };
    if (Object.prototype.hasOwnProperty.call(scope.globals, name)) return { found: true, value: scope.globals[name] };
    return { found: false, value: undefined };
  }
  const uuid = () =>
    "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
      const r = (Math.random() * 16) | 0;
      return (c === "x" ? r : (r & 0x3) | 0x8).toString(16);
    });
  const DYNAMIC = {
    $guid: uuid,
    $randomUUID: uuid,
    $timestamp: () => String(Math.floor(Date.now() / 1000)),
    $isoTimestamp: () => new Date().toISOString(),
    $randomInt: () => String(Math.floor(Math.random() * 1001)),
  };
  // Unresolved variables are left as `{{name}}`, as Postman does.
  function resolve(str, scope, depth = 0) {
    if (str === undefined || str === null) return str;
    return String(str).replace(/\{\{([^{}]+?)\}\}/g, (m, raw) => {
      const name = raw.trim();
      if (DYNAMIC[name]) return DYNAMIC[name]();
      const hit = lookup(scope, name);
      if (!hit.found) return m;
      const v = hit.value === null || hit.value === undefined ? "" : String(hit.value);
      return depth < 5 && v.includes("{{") ? resolve(v, scope, depth + 1) : v;
    });
  }
  function variablesIn(str) {
    const out = [];
    String(str || "").replace(/\{\{([^{}]+?)\}\}/g, (m, n) => (out.push(n.trim()), m));
    return out;
  }

  // ------------------------------------------------------------------ collection model
  // Every request in a collection becomes a node: {id, name, path, item, scripts, auth}.
  // `scripts` are the inherited events (collection, then folders); `auth` is the inherited auth.
  function index(collection) {
    const nodes = [];
    const folders = [];
    const walk = (items, path, events, auth, prefix) => {
      (items || []).forEach((it, i) => {
        const id = prefix + i;
        if (Array.isArray(it.item)) {
          const fevents = [...events, ...(it.event || [])];
          const fauth = it.auth && it.auth.type !== "inherit" ? it.auth : auth;
          folders.push({ id, name: it.name, path, item: it });
          walk(it.item, [...path, it.name], fevents, fauth, id + ".");
        } else {
          nodes.push({ id, name: it.name, path, item: it, scripts: events, auth });
        }
      });
    };
    walk(collection.item, [], collection.event || [], collection.auth && collection.auth.type !== "inherit" ? collection.auth : null, "");
    return { nodes, folders };
  }
  const scriptText = (ev) => {
    if (!ev || !ev.script) return "";
    const e = ev.script.exec;
    return Array.isArray(e) ? e.join("\n") : String(e || "");
  };
  const urlRaw = (url) => {
    if (!url) return "";
    if (typeof url === "string") return url;
    if (url.raw) return url.raw;
    const host = Array.isArray(url.host) ? url.host.join(".") : url.host || "";
    const path = Array.isArray(url.path) ? "/" + url.path.join("/") : url.path || "";
    const q = (url.query || []).filter((p) => !p.disabled).map((p) => p.key + (p.value != null ? "=" + p.value : "")).join("&");
    return (url.protocol ? url.protocol + "://" : "") + host + path + (q ? "?" + q : "");
  };

  // Editable request model (what the UI edits and what the runner sends).
  function modelFromItem(item) {
    const r = item.request || {};
    const req = typeof r === "string" ? { method: "GET", url: r } : r;
    const pre = (item.event || []).filter((e) => e.listen === "prerequest").map(scriptText).join("\n");
    const tests = (item.event || []).filter((e) => e.listen === "test").map(scriptText).join("\n");
    const body = req.body || {};
    return {
      method: (req.method || "GET").toUpperCase(),
      url: urlRaw(req.url),
      headers: (req.header || []).map((h) => ({ key: h.key, value: h.value == null ? "" : String(h.value), enabled: !h.disabled })),
      auth: req.auth ? clone(req.auth) : { type: "inherit" },
      body: {
        mode: body.mode || "none",
        raw: body.raw == null ? "" : String(body.raw),
        language: (body.options && body.options.raw && body.options.raw.language) || "",
        urlencoded: (body.urlencoded || []).map((p) => ({ key: p.key, value: p.value == null ? "" : String(p.value), enabled: !p.disabled })),
      },
      prerequest: pre,
      tests,
      description: typeof req.description === "string" ? req.description : (req.description && req.description.content) || "",
    };
  }

  const authParams = (auth, kind) => {
    const list = (auth && auth[kind]) || [];
    if (!Array.isArray(list)) return list; // v2.0 object form
    return Object.fromEntries(list.map((x) => [x.key, x.value]));
  };
  const LANGUAGE_TYPES = { json: "application/json", xml: "application/xml", text: "text/plain", html: "text/html", javascript: "application/javascript" };
  // Browsers refuse to let scripts set these; skip them instead of failing the request.
  const FORBIDDEN = new Set(["accept-charset", "accept-encoding", "access-control-request-headers", "access-control-request-method", "connection", "content-length", "cookie", "cookie2", "date", "dnt", "expect", "host", "keep-alive", "origin", "referer", "te", "trailer", "transfer-encoding", "upgrade", "via"]);

  // Resolve a model into a concrete HTTP request.
  function buildRequest(model, scope, inheritedAuth) {
    const headers = [];
    const setHeader = (k, v) => {
      const i = headers.findIndex((h) => h[0].toLowerCase() === k.toLowerCase());
      if (i >= 0) headers[i] = [k, v];
      else headers.push([k, v]);
    };
    model.headers.filter((h) => h.enabled !== false && h.key).forEach((h) => headers.push([resolve(h.key, scope), resolve(h.value, scope)]));
    let url = resolve(model.url, scope).trim();
    if (url && !/^[a-z][a-z0-9+.-]*:\/\//i.test(url) && !url.startsWith("/")) url = "http://" + url;
    const auth = !model.auth || model.auth.type === "inherit" ? inheritedAuth : model.auth;
    let authDesc = "none";
    if (auth && auth.type === "apikey") {
      const p = authParams(auth, "apikey");
      const key = resolve(p.key || "X-API-Key", scope);
      const value = resolve(p.value || "", scope);
      if ((p.in || "header") === "query") {
        url += (url.includes("?") ? "&" : "?") + encodeURIComponent(key) + "=" + encodeURIComponent(value);
      } else if (!headers.some((h) => h[0].toLowerCase() === key.toLowerCase())) {
        headers.push([key, value]);
      }
      authDesc = "API key (" + key + ")";
    } else if (auth && auth.type === "bearer") {
      const p = authParams(auth, "bearer");
      setHeader("Authorization", "Bearer " + resolve(p.token || "", scope));
      authDesc = "Bearer token";
    } else if (auth && auth.type === "basic") {
      const p = authParams(auth, "basic");
      const s = resolve(p.username || "", scope) + ":" + resolve(p.password || "", scope);
      const b64 = typeof btoa === "function" ? btoa(unescape(encodeURIComponent(s))) : Buffer.from(s).toString("base64");
      setHeader("Authorization", "Basic " + b64);
      authDesc = "Basic auth";
    }
    let body;
    const b = model.body || { mode: "none" };
    const hasCT = () => headers.some((h) => h[0].toLowerCase() === "content-type");
    if (b.mode === "raw") {
      body = resolve(b.raw || "", scope);
      if (!hasCT() && LANGUAGE_TYPES[b.language]) headers.push(["Content-Type", LANGUAGE_TYPES[b.language]]);
    } else if (b.mode === "urlencoded") {
      body = (b.urlencoded || []).filter((p) => p.enabled !== false && p.key).map((p) => encodeURIComponent(resolve(p.key, scope)) + "=" + encodeURIComponent(resolve(p.value, scope))).join("&");
      if (!hasCT()) headers.push(["Content-Type", "application/x-www-form-urlencoded"]);
    }
    const method = (model.method || "GET").toUpperCase();
    if (method === "GET" || method === "HEAD") body = undefined;
    return { method, url, headers, body, auth: authDesc };
  }

  function toCurl(req) {
    const q = (s) => "'" + String(s).replace(/'/g, "'\\''") + "'";
    const parts = ["curl", "-sS", "-X", req.method, q(req.url)];
    req.headers.forEach(([k, v]) => parts.push("-H", q(k + ": " + v)));
    if (req.body !== undefined && req.body !== "") parts.push("--data-binary", q(req.body));
    return parts.join(" ");
  }

  // ------------------------------------------------------------------ pm sandbox
  function varApi(get, set, unset, all, clear, scope) {
    return {
      get: (k) => get(k),
      set: (k, v) => set(k, v),
      unset: (k) => unset(k),
      has: (k) => get(k) !== undefined,
      toObject: () => all(),
      clear: () => clear(),
      replaceIn: (s) => resolve(s, scope),
    };
  }
  function makeVarApis(scope) {
    const plain = (obj) =>
      varApi((k) => obj()[k], (k, v) => (obj()[k] = v), (k) => delete obj()[k], () => ({ ...obj() }), () => Object.keys(obj()).forEach((k) => delete obj()[k]), scope);
    const environment = varApi(
      (k) => {
        const e = envEntry(scope, k);
        return e ? e.value : undefined;
      },
      (k, v) => {
        const e = scope.environment.find((x) => x.key === k);
        if (e) {
          e.value = v;
          e.enabled = true;
        } else scope.environment.push({ key: k, value: v, enabled: true, type: "default" });
      },
      (k) => {
        const i = scope.environment.findIndex((x) => x.key === k);
        if (i >= 0) scope.environment.splice(i, 1);
      },
      () => Object.fromEntries(scope.environment.filter((x) => x.enabled !== false).map((x) => [x.key, x.value])),
      () => scope.environment.splice(0, scope.environment.length),
      scope
    );
    const variables = varApi(
      (k) => lookup(scope, k).value,
      (k, v) => (scope.local[k] = v),
      (k) => delete scope.local[k],
      () => ({ ...scope.globals, ...scope.collection, ...environment.toObject(), ...scope.local }),
      () => Object.keys(scope.local).forEach((k) => delete scope.local[k]),
      scope
    );
    return {
      environment,
      collectionVariables: plain(() => scope.collection),
      globals: plain(() => scope.globals),
      variables,
    };
  }

  function headerList(headers) {
    const list = headers.map(([k, v]) => ({ key: k, value: v }));
    const find = (k) => list.find((h) => h.key.toLowerCase() === String(k).toLowerCase());
    return {
      get: (k) => {
        const h = find(k);
        return h ? h.value : undefined;
      },
      has: (k, v) => {
        const h = find(k);
        return !!h && (v === undefined || h.value === v);
      },
      all: () => list.slice(),
      toObject: () => Object.fromEntries(list.map((h) => [h.key.toLowerCase(), h.value])),
      each: (fn) => list.forEach(fn),
      count: () => list.length,
    };
  }

  function makeResponse(res) {
    const headers = headerList(res.headers);
    let parsed;
    const json = () => {
      if (parsed === undefined) parsed = JSON.parse(res.text);
      return parsed;
    };
    const r = {
      code: res.status,
      status: res.statusText,
      responseTime: res.time,
      responseSize: res.size,
      headers,
      json,
      text: () => res.text,
      reason: () => res.statusText,
    };
    const statusCheck = (want) => {
      const ok = typeof want === "number" ? res.status === want : res.statusText === want;
      if (!ok) throw new AssertionError(`expected response to have status ${typeof want === "number" ? "code" : "reason"} ${show(want)} but got ${res.status} ${res.statusText}: ${show(res.text.slice(0, 200))}`);
    };
    const classCheck = (lo, hi, label) => () => {
      if (!(res.status >= lo && res.status < hi)) throw new AssertionError(`expected response code to be ${label} but found ${res.status}`);
    };
    r.to = {
      have: {
        status: statusCheck,
        header: (k, v) => {
          if (!headers.has(k)) throw new AssertionError(`expected response to have header ${show(k)}`);
          if (v !== undefined && headers.get(k) !== v) throw new AssertionError(`expected response header ${show(k)} to have value ${show(v)} but got ${show(headers.get(k))}`);
        },
        body: (v) => {
          if (v !== undefined && res.text !== v) throw new AssertionError(`expected response body to equal ${show(v)}`);
          if (v === undefined && !res.text) throw new AssertionError(`expected response to have a body`);
        },
        jsonBody: (path, v) => {
          let d;
          try {
            d = json();
          } catch (e) {
            throw new AssertionError("expected response body to be valid JSON");
          }
          if (path !== undefined) {
            const val = String(path).split(".").reduce((o, k) => (o == null ? undefined : o[k]), d);
            if (v === undefined ? val === undefined : !deepEqual(val, v)) throw new AssertionError(`expected response JSON to have ${show(path)}${v === undefined ? "" : " = " + show(v)}`);
          }
        },
      },
      be: {},
      not: { have: { status: (want) => { if (res.status === want) throw new AssertionError(`expected response to not have status code ${want}`); } } },
    };
    Object.defineProperties(r.to.be, {
      ok: { get: () => statusCheck(200) },
      success: { get: classCheck(200, 300, "2XX") },
      info: { get: classCheck(100, 200, "1XX") },
      redirection: { get: classCheck(300, 400, "3XX") },
      clientError: { get: classCheck(400, 500, "4XX") },
      serverError: { get: classCheck(500, 600, "5XX") },
      error: { get: classCheck(400, 600, "4XX or 5XX") },
      json: { get: () => { try { json(); } catch (e) { throw new AssertionError("expected response body to be valid JSON"); } } },
    });
    return r;
  }

  const TIMER_CAP_MS = 10000;
  // Runs one script. Timers and pm.sendRequest calls are awaited (capped), like Postman's sandbox.
  async function runScript(code, ctx) {
    const pending = [];
    const logs = ctx.logs;
    const fmt = (args) => args.map((a) => (typeof a === "string" ? a : show(a))).join(" ");
    const consoleApi = {};
    ["log", "info", "warn", "error", "debug"].forEach((lvl) => (consoleApi[lvl] = (...args) => logs.push({ level: lvl, text: fmt(args) })));
    const guard = (fn, label) => {
      try {
        const out = fn();
        if (out && typeof out.then === "function") pending.push(out.catch((e) => ctx.tests.push({ name: label, passed: false, error: String(e && e.message ? e.message : e) })));
      } catch (e) {
        ctx.tests.push({ name: label, passed: false, error: String(e && e.message ? e.message : e) });
      }
    };
    const sbTimeout = (fn, ms) => {
      const wait = Math.max(0, Math.min(Number(ms) || 0, TIMER_CAP_MS));
      pending.push(new Promise((res) => setTimeout(() => (typeof fn === "function" && guard(fn, "Error in setTimeout callback"), res()), wait)));
      return pending.length;
    };
    const pm = ctx.pm;
    pm.test = (name, fn) => {
      if (typeof fn !== "function") {
        ctx.tests.push({ name, passed: false, skipped: true, error: "skipped" });
        return pm;
      }
      try {
        const out = fn.length > 0 ? new Promise((res, rej) => { try { fn((err) => (err ? rej(err) : res())); } catch (e) { rej(e); } }) : fn();
        if (out && typeof out.then === "function") {
          const entry = { name, passed: true, error: null };
          ctx.tests.push(entry);
          pending.push(out.then(() => {}, (e) => ((entry.passed = false), (entry.error = String(e && e.message ? e.message : e)))));
        } else ctx.tests.push({ name, passed: true, error: null });
      } catch (e) {
        ctx.tests.push({ name, passed: false, error: String(e && e.message ? e.message : e) });
      }
      return pm;
    };
    pm.test.skip = (name) => (ctx.tests.push({ name, passed: false, skipped: true, error: "skipped" }), pm);
    pm.sendRequest = (req, cb) => {
      const p = sendRaw(req, ctx).then(
        (res) => (cb && guard(() => cb(null, makeResponse(res)), "Error in sendRequest callback"), makeResponse(res)),
        (err) => (cb && guard(() => cb(err, null), "Error in sendRequest callback"), null)
      );
      pending.push(p);
      return p;
    };
    const postman = {
      setNextRequest: (n) => pm.execution.setNextRequest(n),
      setEnvironmentVariable: (k, v) => pm.environment.set(k, v),
      getEnvironmentVariable: (k) => pm.environment.get(k),
      setGlobalVariable: (k, v) => pm.globals.set(k, v),
      getGlobalVariable: (k) => pm.globals.get(k),
    };
    try {
      // eslint-disable-next-line no-new-func
      const fn = new Function("pm", "postman", "setTimeout", "console", "expect", code);
      await fn(pm, postman, sbTimeout, consoleApi, expect);
    } catch (e) {
      ctx.tests.push({ name: "Script error (" + ctx.phase + ")", passed: false, error: String(e && e.message ? e.message : e), scriptError: true });
    }
    // Wait for timers / requests, including ones scheduled by callbacks.
    for (let i = 0; i < 50 && pending.length; i++) {
      const batch = pending.splice(0, pending.length);
      await Promise.all(batch);
    }
  }

  async function sendRaw(req, ctx) {
    const scope = ctx.scope;
    const r = typeof req === "string" ? { url: req, method: "GET" } : req || {};
    const model = {
      method: r.method || "GET",
      url: urlRaw(r.url),
      headers: Array.isArray(r.header)
        ? r.header.map((h) => ({ key: h.key, value: h.value, enabled: true }))
        : Object.entries(r.header || {}).map(([k, v]) => ({ key: k, value: v, enabled: true })),
      auth: r.auth || { type: "noauth" },
      body: r.body ? { mode: r.body.mode || "raw", raw: r.body.raw || "", urlencoded: r.body.urlencoded || [] } : { mode: "none" },
    };
    return send(buildRequest(model, scope, null), ctx.fetch);
  }

  async function send(built, fetchImpl, signal) {
    const f = fetchImpl || root.fetch.bind(root);
    const headers = [];
    built.headers.forEach(([k, v]) => {
      if (!FORBIDDEN.has(String(k).toLowerCase()) && !/^(proxy-|sec-)/i.test(k)) headers.push([k, v]);
    });
    const t0 = Date.now();
    const res = await f(built.url, { method: built.method, headers, body: built.body, redirect: "follow", cache: "no-store", signal });
    const text = await res.text();
    const time = Date.now() - t0;
    const rh = [];
    res.headers.forEach((v, k) => rh.push([k, v]));
    const size = typeof TextEncoder !== "undefined" ? new TextEncoder().encode(text).length : text.length;
    return { status: res.status, statusText: res.statusText || STATUS_TEXT[res.status] || "", headers: rh, text, time, size };
  }
  const STATUS_TEXT = { 200: "OK", 201: "Created", 202: "Accepted", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large", 415: "Unsupported Media Type", 422: "Unprocessable Entity", 429: "Too Many Requests", 500: "Internal Server Error", 503: "Service Unavailable" };

  // Execute one request node: pre-request scripts, HTTP call, test scripts.
  // opts: {model, scope, fetch, signal, iteration}. Returns a result record.
  async function execute(node, opts) {
    const scope = opts.scope;
    const model = opts.model || modelFromItem(node.item);
    const ctx = { scope, tests: [], logs: [], fetch: opts.fetch, phase: "pre-request" };
    let next; // undefined = not called
    const vars = makeVarApis(scope);
    const execution = {
      setNextRequest: (n) => (next = n === undefined ? null : n),
      skipRequest: () => (ctx.skip = true),
      location: node.path.concat(node.name),
    };
    const reqView = () => {
      const b = buildRequest(model, scope, node.auth);
      return { url: { toString: () => b.url, raw: b.url }, method: b.method, headers: headerList(b.headers), body: b.body === undefined ? undefined : { mode: model.body.mode, raw: b.body } };
    };
    const basePm = (eventName) => ({
      ...vars,
      expect,
      info: { requestName: node.name, requestId: node.id, iteration: opts.iteration || 0, iterationCount: 1, eventName },
      execution,
      get request() {
        return reqView();
      },
      cookies: { get: () => undefined, has: () => false, toObject: () => ({}) },
    });
    const started = Date.now();
    const preCode = node.scripts.filter((e) => e.listen === "prerequest").map(scriptText).concat(model.prerequest ? [model.prerequest] : []).filter((c) => c.trim());
    for (const code of preCode) {
      ctx.pm = basePm("prerequest");
      await runScript(code, ctx);
    }
    const built = buildRequest(model, scope, node.auth);
    const result = { id: node.id, name: node.name, path: node.path, request: built, response: null, error: null, tests: ctx.tests, logs: ctx.logs, next: undefined, started };
    if (ctx.skip) {
      result.skipped = true;
      result.next = next;
      return result;
    }
    try {
      result.response = await send(built, opts.fetch, opts.signal);
    } catch (e) {
      if (e && e.name === "AbortError") throw e;
      result.error = "Could not send request: " + (e && e.message ? e.message : String(e));
      result.next = next;
      return result;
    }
    ctx.phase = "test";
    const testCode = node.scripts.filter((e) => e.listen === "test").map(scriptText).concat(model.tests ? [model.tests] : []).filter((c) => c.trim());
    for (const code of testCode) {
      ctx.pm = { ...basePm("test"), response: makeResponse(result.response) };
      await runScript(code, ctx);
    }
    result.next = next;
    return result;
  }

  // Run nodes in order with Postman runner semantics for setNextRequest (jump to a request by
  // name; null stops the run). A request that sets itself as next is a poll: its repeats are
  // folded into one result (`polls`), with the final attempt's tests.
  // opts: {scope, getModel(node), fetch, signal, delayMs, stopOnFailure, maxSteps, onStart, onResult}
  async function runSequence(nodes, opts) {
    const results = [];
    const maxSteps = opts.maxSteps || nodes.length * 20 + 200;
    let i = 0, steps = 0, stopped = null;
    let carry = null; // poll fold
    const sleep = (ms) => new Promise((res) => setTimeout(res, ms));
    while (i < nodes.length) {
      if (opts.signal && opts.signal.aborted) {
        stopped = "aborted";
        break;
      }
      if (++steps > maxSteps) {
        stopped = "too many steps (setNextRequest loop?)";
        break;
      }
      const node = nodes[i];
      if (opts.onStart) opts.onStart(node, carry ? carry.polls + 1 : 0);
      let r;
      try {
        r = await execute(node, { model: opts.getModel ? opts.getModel(node) : null, scope: opts.scope, fetch: opts.fetch, signal: opts.signal, iteration: 0 });
      } catch (e) {
        if (e && e.name === "AbortError") {
          stopped = "aborted";
          break;
        }
        throw e;
      }
      if (carry && carry.id === r.id) r.polls = carry.polls + 1;
      else r.polls = 0;
      const pollAgain = r.next === node.name;
      if (pollAgain) {
        carry = r;
        if (opts.onPoll) opts.onPoll(r);
        if (opts.delayMs) await sleep(opts.delayMs);
        continue;
      }
      carry = null;
      results.push(r);
      if (opts.onResult) opts.onResult(r);
      const failed = !!r.error || r.tests.some((t) => !t.passed && !t.skipped);
      if (failed && opts.stopOnFailure) {
        stopped = "stopped on failure";
        break;
      }
      if (r.next === null) {
        stopped = "setNextRequest(null)";
        break;
      }
      if (typeof r.next === "string") {
        const j = nodes.findIndex((n) => n.name === r.next);
        if (j < 0) {
          stopped = "setNextRequest: no request named " + JSON.stringify(r.next);
          break;
        }
        i = j;
      } else i++;
      if (opts.delayMs && i < nodes.length) await sleep(opts.delayMs);
    }
    return { results, stopped };
  }

  function summarize(results) {
    let passed = 0, failed = 0, skipped = 0, requestsFailed = 0;
    results.forEach((r) => {
      let bad = !!r.error;
      r.tests.forEach((t) => {
        if (t.skipped) skipped++;
        else if (t.passed) passed++;
        else ((failed++), (bad = true));
      });
      if (bad) requestsFailed++;
    });
    return { requests: results.length, requestsFailed, passed, failed, skipped };
  }

  root.PostmanEngine = { expect, AssertionError, deepEqual, newScope, resolve, variablesIn, index, modelFromItem, buildRequest, toCurl, execute, runSequence, summarize, urlRaw, send };
})(typeof globalThis !== "undefined" ? globalThis : this);
