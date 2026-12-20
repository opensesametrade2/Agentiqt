// REV004 audit P1: the UI must tell wrong credentials, a rate limit, an unavailable upstream and an
// expired session apart, and must never print a raw body or a secret. FIXTURES ONLY, no network.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {createRequire} from 'node:module';

const WEB = new URL('../../web/', import.meta.url);
const {explain} = createRequire(import.meta.url)('../../web/errors.js').AgentErrors;
const SECRET = 'https://discord.com/api/webhooks/111122223333/TEST-ONLY-token';

test('sign-in form: four different failures give four different messages', () => {
  const wrong = explain('login', 401, {detail: 'Invalid credentials'});
  const limited = explain('login', 429, {detail: 'Too many login attempts'}, '300');
  const down = explain('login', 502, null);
  const offline = explain('login', 0, null);
  assert.deepEqual([wrong.kind, limited.kind, down.kind, offline.kind], ['wrong_credentials', 'rate_limited', 'upstream_unavailable', 'network']);
  assert.equal(wrong.message, 'Incorrect email or password.');
  assert.equal(limited.message, 'Too many sign-in attempts. Try again in about 5 minutes.');
  assert.equal(explain('login', 429, {}, '45').message, 'Too many sign-in attempts. Try again in about 1 minute.');
  assert.equal(explain('login', 429, {}, null).message, 'Too many sign-in attempts. Try again in about 5 minutes.');
  assert.equal(new Set([wrong.message, limited.message, down.message, offline.message]).size, 4);
  for (const x of [wrong, limited, down, offline]) assert.ok(!/session expired/i.test(x.message), 'a failed sign-in is never "session expired"');
  assert.equal(explain('login', 422, {detail: [{loc: ['body', 'password']}]}).kind, 'invalid_input');
});

test('signed-in requests: only a real 401 is a session expiry', () => {
  const expired = explain('api', 401, {detail: 'Session expired or invalid'});
  assert.deepEqual([expired.kind, expired.signOut], ['session_expired', true]);
  for (const [status, body] of [[429, {detail: 'x'}], [503, {detail: 'provider_http_401'}], [503, {detail: 'provider_http_429'}], [502, null], [500, {detail: 'boom'}], [409, {detail: 'kill switch engaged'}], [422, {detail: []}], [0, null]]) {
    const x = explain('api', status, body);
    assert.notEqual(x.kind, 'session_expired', status + ' is not a session expiry');
    assert.ok(!x.signOut, status + ' must not sign the operator out');
  }
  assert.equal(explain('api', 429, {detail: 'x'}).kind, 'rate_limited');
  assert.equal(explain('api', 503, {detail: 'provider_http_401'}).kind, 'upstream_unavailable');   // the PROVIDER refused its key: not our session
  assert.match(explain('api', 503, {detail: 'provider_http_401'}).message, /provider is unavailable \(provider_http_401\)/);
  assert.equal(explain('api', 503, {detail: 'provider_http_429'}).kind, 'upstream_rate_limited');
  assert.equal(explain('api', 503, {detail: 'alpaca_broker_not_configured'}).message, 'This integration is not configured on the server.');
  assert.equal(explain('api', 502, null).kind, 'upstream_unavailable');
  assert.deepEqual(explain('api', 409, {detail: 'kill switch engaged'}), {kind: 'rejected', message: 'kill switch engaged'});
  assert.equal(explain('api', 400, {}).message, 'Request rejected');
});

test('no raw body, token or URL reaches a message', () => {
  const bodies = [null, SECRET, {detail: SECRET}, {detail: {token: SECRET}}, {detail: [SECRET]}, {error: SECRET}, [SECRET], {detail: '<html>' + SECRET + '</html>'}];
  for (const context of ['login', 'api']) for (const status of [0, 401, 403, 429, 500, 502, 503, 504]) for (const body of bodies) {
    const m = explain(context, status, body, SECRET).message;
    assert.ok(!m.includes('TEST-ONLY-token') && !m.includes('webhooks') && !m.includes('<html>'), context + ' ' + status + ': ' + m);
  }
  assert.equal(explain('api', 409, {detail: 'Bearer ' + 'a'.repeat(48)}).message, 'Request rejected');       // token-like run
  assert.ok(explain('api', 409, {detail: 'word '.repeat(1000)}).message.length <= 200);
  assert.equal(explain('api', 409, {detail: 'Question must be 1–1000 characters'}).message, 'Question must be 1–1000 characters');
});

// ---- the shipped web/app.js, driven with a minimal fake DOM (no browser, no network) ----
function page(responder) {
  const els = new Map();
  const el = id => { if (!els.has(id)) els.set(id, {id, hidden: false, textContent: '', innerHTML: '', value: '', disabled: false, dataset: {}, classList: {toggle() {}}, reset() {}}); return els.get(id); };
  el('workspace').hidden = true;
  const calls = [];
  const box = {console, setInterval: () => 1, clearInterval() {}, confirm: () => true, location: {reload() {}},
    document: {getElementById: el, querySelectorAll: () => []},
    FormData: class { constructor() { return [['username', 'admin@agentiqt.com'], ['password', 'pw']]; } },
    fetch: async (url, opts = {}) => { calls.push({url, auth: opts.headers?.Authorization}); return responder(url, opts); }};
  box.window = box;
  vm.createContext(box);
  for (const f of ['errors.js', 'app.js']) vm.runInContext(fs.readFileSync(new URL(f, WEB), 'utf8'), box, {filename: f});
  const submit = () => el('loginForm').onsubmit({preventDefault() {}, target: el('loginForm')});
  return {el, calls, submit, box};
}
const res = (status, body, headers = {}) => ({ok: status >= 200 && status < 300, status, headers: {get: k => headers[k] ?? null},
  json: async () => { if (typeof body === 'string') throw new SyntaxError('Unexpected token <'); return body; }});
const STATUS = {mode: 'paper', kill: true, watchlist: ['AAPL'], scan: 'complete', last_scan: null, errors: [], autopilot: 'locked', configured: {}};

test('app.js sign-in: each failure shows its own sentence and never opens the workspace', async () => {
  const cases = [[res(401, {detail: 'Invalid credentials'}), 'Incorrect email or password.'],
    [res(429, {detail: 'Too many login attempts'}, {'Retry-After': '300'}), 'Too many sign-in attempts. Try again in about 5 minutes.'],
    [res(502, '<html>Bad Gateway</html>'), 'AgentIQT is temporarily unavailable. Try again shortly.'],
    [res(200, '<html>captive portal</html>'), 'AgentIQT is temporarily unavailable. Try again shortly.'],
    [null, 'Cannot reach AgentIQT. Check your connection and try again.']];
  for (const [response, want] of cases) {
    const p = page(async () => { if (!response) throw new TypeError('fetch failed'); return response; });
    await p.submit();
    assert.equal(p.el('loginMsg').textContent, want);
    assert.equal(p.el('workspace').hidden, true);
    assert.equal(p.el('login').hidden, false);
  }
});

test('app.js after sign-in: a provider outage keeps the session, a real 401 ends it', async () => {
  let mode = 'ok';
  const p = page(async url => {
    if (url === '/api/login') return res(200, {ok: true, token: 'session-token', expires_in: 3600});
    if (url === '/api/ideas') return res(200, []);
    if (url === '/api/status') return mode === 'ok' ? res(200, STATUS) : mode === 'provider' ? res(503, {detail: 'provider_http_401'}) : mode === 'html' ? res(504, '<html>') : res(401, {detail: 'Session expired or invalid'});
    return res(404, {detail: 'Not Found'});
  });
  await p.submit();
  assert.equal(p.el('workspace').hidden, false, p.el('loginMsg').textContent);
  assert.equal(p.el('login').hidden, true);
  for (const [m, want] of [['provider', 'A data or broker provider is unavailable (provider_http_401). Try again shortly.'], ['html', 'AgentIQT is temporarily unavailable. Try again shortly.']]) {
    mode = m;
    await p.el('refresh').onclick();
    assert.equal(p.el('message').textContent, want);
    assert.equal(p.el('workspace').hidden, false, m + ' must not sign the operator out');
    assert.equal(p.el('loginMsg').textContent, '');
  }
  mode = 'expired';
  await p.el('refresh').onclick();
  assert.equal(p.el('workspace').hidden, true);
  assert.equal(p.el('login').hidden, false);
  assert.equal(p.el('loginMsg').textContent, 'Your session expired. Sign in again.');
  assert.equal(p.calls.at(-1).auth, 'Bearer session-token');
});

test('app.js observer session: status line says read-only and operator controls are disabled', async () => {
  const controls = ['scan', 'kill', 'advisoryScan', 'recover', 'refresh', 'logout', 'filter'].map(id => ({id, disabled: false, title: '', closest: () => null}));
  const navButton = {id: '', disabled: false, title: '', closest: s => (s === 'nav' ? {} : null)};
  for (const role of ['observer', 'operator', undefined]) {
    for (const c of [...controls, navButton]) { c.disabled = false; c.title = ''; }
    const p = page(async url => {
      if (url === '/api/login') return res(200, {ok: true, token: 't', expires_in: 3600, role});
      if (url === '/api/ideas') return res(200, []);
      if (url === '/api/status') return res(200, {...STATUS, observation_only: true});
      return res(404, {detail: 'Not Found'});
    });
    p.box.document.querySelectorAll = sel => (sel.startsWith('#workspace') ? [...controls, navButton] : []);
    await p.submit();
    assert.equal(p.el('workspace').hidden, false, p.el('loginMsg').textContent);
    const line = p.el('status').textContent;
    assert.match(line, /OBSERVATION ONLY/);
    const off = controls.filter(c => c.disabled).map(c => c.id);
    if (role === 'observer') {
      assert.match(line, /READ-ONLY OBSERVER$/);
      assert.deepEqual(off, ['scan', 'kill', 'advisoryScan', 'recover']);          // refresh, logout, filter and the nav stay usable
      assert.equal(navButton.disabled, false);
    } else {
      assert.doesNotMatch(line, /OBSERVER/);
      assert.deepEqual(off, []);
    }
  }
});
