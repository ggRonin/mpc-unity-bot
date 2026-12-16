// Решатель Vercel Security Checkpoint (страница «We're verifying your browser», x-vercel-mitigated: challenge)
// без браузера (ступень «vercel» в bypass).
//   node --permission --allow-fs-read=<cap_env.js>,<vercel_machine.json> vercel_solver.js < input.json > output.json
// input:  {"token", "version", "script": <challenge.vN.min.js>, "wasm": <base64 challenge.vN.wasm>,
//          "href": <страница, на которой стоит проверка>, "env": {...окно, как в cap_env.js}}
// output: {"url", "headers", "body": <base64>, "badInfo"} — запрос на /.well-known/vercel/security/request-challenge;
//          отправляет его Python той же HTTP-сессией (прокси, TLS, куки), сервер ставит куку _vcrcs.
//
// Как устроена проверка (challenge.v2):
//  - страница запускает Web Worker со скриптом и передаёт ему MessagePort, затем шлёт solve-request {token, version};
//  - воркер грузит wasm (TinyGo), считает proof-of-work и через порт просит страницу выполнить пробы
//    (eval-request): WebGL, 2D-холст, «канарейку» (признаки webdriver/phantom/selenium/Node/headless) и отпечаток
//    (экран, железо, фокус, часовой пояс); ответы (eval-response) входят в телеметрию;
//  - воркер сам проверяет своё окружение: importScripts и createImageBitmap есть, process/require/module нет,
//    а console.log не читает stack у Error (иначе «открыт DevTools»). Плохое окружение воркер не скрывает:
//    в решение попадает префикс badInfo («1.0;…»), и сервер отвечает отказом (Code 10/11/30/34 на странице);
//  - решение уходит POST-ом с заголовками x-vercel-challenge-token/-solution/-version.
// Здесь: воркер — в vm-контексте с глобалами воркера, пробы — в окне Chrome из cap_env.js (вкладка сайта),
// WebGL и холст — снимок настоящего Chromium (vercel_machine.json). Запрос решения перехватываем и отдаём наружу.
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { makeWindow } = require('./cap_env');

const MACHINE = JSON.parse(fs.readFileSync(path.join(__dirname, 'vercel_machine.json'), 'utf8'));
const TIMEOUT_MS = 45000;

function fail(msg, code = 1) {
  process.stderr.write('vercel: ' + msg + '\n');
  process.exit(code);
}

// ── окно страницы (для проб) ────────────────────────────────────────────────
function pageWindow(env, href) {
  const ctx = makeWindow({
    webgl: MACHINE.webgl, canvas: MACHINE.canvas, webglVendor: MACHINE.webgl.VENDOR, webglRenderer: MACHINE.webgl.RENDERER,
    ...env, top: true, href,
  }, { name: href });
  // window.eval страницы — косвенный eval в этом окне: const/let пробы живут только внутри неё, как в браузере
  const evaluate = vm.runInContext('eval', ctx);
  return { ctx, evaluate };
}

// ── глобалы воркера ─────────────────────────────────────────────────────────
function workerScope(env, origin, scriptUrl, wasm, onSolution) {
  const native = fn => fn.bind(null);
  const scope = {};
  const listeners = [];

  class WorkerNavigator {}
  Object.defineProperty(WorkerNavigator.prototype, Symbol.toStringTag, { value: 'WorkerNavigator' });
  const NAV = {
    userAgent: env.userAgent, appVersion: env.userAgent.replace(/^Mozilla\//, ''), appName: 'Netscape',
    appCodeName: 'Mozilla', product: 'Gecko', platform: env.platform, language: env.language,
    languages: Object.freeze([...env.languages]), hardwareConcurrency: env.hardwareConcurrency,
    deviceMemory: env.deviceMemory, onLine: true, webdriver: false,
    userAgentData: { brands: env.brands.map(([brand, version]) => ({ brand, version })), mobile: false, platform: env.uaPlatform },
  };
  for (const [k, v] of Object.entries(NAV)) Object.defineProperty(WorkerNavigator.prototype, k, { get: () => v, enumerable: true, configurable: true });
  const navigator = Object.create(WorkerNavigator.prototype);

  const u = new URL(scriptUrl);
  const location = { href: u.href, origin: u.origin, protocol: u.protocol, host: u.host, hostname: u.hostname,
                     port: u.port, pathname: u.pathname, search: u.search, hash: u.hash, toString() { return u.href; } };

  async function fetch(input, init = {}) {
    const url = new URL(String(input && input.url || input), scriptUrl);
    if (url.pathname.endsWith('.wasm')) {
      return new Response(wasm, { status: 200, headers: { 'content-type': 'application/wasm' } });
    }
    if (url.origin === origin && /request-challenge/.test(url.pathname)) {
      onSolution(url, init);
      return new Promise(() => {});   // процесс завершится раньше: ответ получит Python
    }
    throw new TypeError('Failed to fetch');
  }

  const own = {
    self: scope, globalThis: scope, navigator, location, origin,
    importScripts: native(function importScripts() {}),
    createImageBitmap: native(async function createImageBitmap() { throw new TypeError('The source image could not be decoded.'); }),
    fetch: native(fetch),
    WebAssembly, Response, Headers, Request, URL, URLSearchParams, Blob, TextEncoder, TextDecoder,
    crypto: globalThis.crypto, performance, atob, btoa, structuredClone, queueMicrotask,
    setTimeout, clearTimeout, setInterval, clearInterval, MessageChannel, MessagePort, MessageEvent: globalThis.MessageEvent,
    // console без чтения аргументов: настоящий console при закрытом DevTools не трогает Error.stack
    console: { log() {}, info() {}, warn() {}, error() {}, debug() {}, trace() {}, dir() {} },
    postMessage: native(function postMessage() {}),
    close: native(function close() {}),
    addEventListener: native(function addEventListener(type, fn) { if (type === 'message' && typeof fn === 'function') listeners.push(fn); }),
    removeEventListener: native(function removeEventListener() {}),
    onmessage: null,
    isSecureContext: true,
    name: '',
  };
  for (const [k, v] of Object.entries(own)) Object.defineProperty(scope, k, { value: v, writable: true, configurable: true, enumerable: k === 'onmessage' });
  const ctx = vm.createContext(scope, { name: scriptUrl });
  const deliver = data => {
    const ev = { data, type: 'message', ports: [] };
    if (typeof scope.onmessage === 'function') scope.onmessage(ev);
    for (const fn of listeners) fn(ev);
  };
  return { ctx, deliver };
}

// ── решение ─────────────────────────────────────────────────────────────────
function run(input) {
  const { token, version, script, href, env } = input;
  if (!token || !script || !input.wasm || !href || !env) fail('input: нужны token, script, wasm, href, env');
  const origin = new URL(href).origin;
  const ver = String(version || token.split('.')[0] || '2');
  const scriptUrl = new URL(`/.well-known/vercel/security/static/challenge.v${ver}.min.js`, origin).href;
  const wasm = Buffer.from(input.wasm, 'base64');
  const page = pageWindow(env, href);

  const guard = setTimeout(() => fail('таймаут: решение не получено', 2), TIMEOUT_MS);
  const onSolution = (url, init) => {
    clearTimeout(guard);
    const headers = {};
    new Headers(init.headers || {}).forEach((v, k) => { headers[k] = v; });
    const b = init.body;
    const body = b == null ? Buffer.alloc(0)
      : typeof b === 'string' ? Buffer.from(b)
      : ArrayBuffer.isView(b) ? Buffer.from(b.buffer, b.byteOffset, b.byteLength)
      : Buffer.from(b);
    const sol = headers['x-vercel-challenge-solution'] || '';
    const m = /^(\d+\.\d+);/.exec(sol);
    process.stdout.write(JSON.stringify({
      url: url.pathname + url.search, method: (init.method || 'GET').toUpperCase(), headers,
      body: body.toString('base64'), badInfo: m ? m[1] : '',
    }));
    process.exit(0);
  };

  const w = workerScope(env, origin, scriptUrl, wasm, onSolution);
  const { port1, port2 } = new MessageChannel();
  port2.onmessage = async (e) => {
    const d = e.data;
    if (!d || d.token !== token) return;
    if (d.type === 'eval-request') {
      try {
        const value = await page.evaluate(d.argv);
        port2.postMessage({ type: 'eval-response', id: d.id, value, mouseAtProbe: null, token });
      } catch (err) {
        port2.postMessage({ type: 'eval-response', id: d.id, error: err, mouseAtProbe: null, token });
      }
    } else if (d.type === 'solve-response' && !d.success) {
      // ответ воркера без запроса к серверу: он сам решил, что окружение негодное
      fail(`воркер отказался: ${d.blocked ? 'blocked' : 'metadata ' + d.metadata}`, 3);
    }
  };
  try {
    vm.runInContext(script, w.ctx, { filename: scriptUrl });
  } catch (e) {
    fail('скрипт проверки: ' + (e && e.message));
  }
  w.deliver({ port: port1 });
  port2.postMessage({ type: 'solve-request', token, version: ver });
}

let raw = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', c => { raw += c; });
process.stdin.on('end', () => {
  let input;
  try { input = JSON.parse(raw); } catch (e) { fail('input: не JSON'); }
  run(input);
});
