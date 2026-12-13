// Runs the control panel's page script against a stand-in browser and records
// every piece of HTML it writes. Input on stdin: {script, hash, storage, routes,
// steps}. `routes` maps a path prefix to the JSON answered, `steps` are lines of
// page code, each run in turn. Output: {written: {step: [html]}, requests, ...}.
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

let current = 'load';
const written = {};
const note = html => (written[current] = written[current] || []).push(String(html));

const nodes = new Map();
function element(name = 'div') {
  const classes = new Set();
  let html = '';
  return {
    tagName: name.toUpperCase(), nodeType: 1, dataset: {}, style: {}, value: '', checked: false, children: [],
    classList: {
      add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c),
      toggle: (c, on) => ((on ?? !classes.has(c)) ? classes.add(c) : classes.delete(c)),
    },
    get innerHTML() { return html; },
    set innerHTML(value) { html = String(value); note(html); },
    insertAdjacentHTML(_, value) { note(value); },
    textContent: '',
    addEventListener() {}, removeEventListener() {}, setAttribute() {}, removeAttribute() {},
    getAttribute() { return null; }, hasAttribute() { return false; },
    append() {}, appendChild(child) { return child; }, remove() {}, replaceWith() {}, focus() {}, blur() {}, click() {},
    querySelector: () => element(), querySelectorAll: () => [], closest: () => null, contains: () => false,
    getBoundingClientRect: () => ({ top: 0, left: 0, width: 0, height: 0, right: 0, bottom: 0 }),
    scrollIntoView() {}, scrollTo() {}, showModal() {}, close() {},
  };
}
const byId = id => { if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id); };
const document = {
  body: element('body'), documentElement: element('html'), activeElement: null, nodeType: 9, hidden: false,
  getElementById: byId, createElement: element, querySelector: () => null, querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {},
  createTreeWalker: () => ({ nextNode: () => null }),
};
const store = new Map(Object.entries(input.storage || {}));
const refuse = () => { throw new Error('storage refused'); };
const localStorage = input.storage === null
  ? { getItem: refuse, setItem: refuse, removeItem: refuse, key: refuse, get length() { return refuse(); } }
  : {
    getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)),
    removeItem: k => store.delete(k), key: i => [...store.keys()][i], get length() { return store.size; },
  };
const requests = [];
const location = { hash: input.hash || '', pathname: '/', search: '', href: 'http://127.0.0.1/' };
const history = { replaceState(_, __, url) { location.hash = String(url).startsWith('#') ? url : ''; } };
async function fetch(path, options = {}) {
  requests.push({ path, authorization: (options.headers || {}).Authorization || null });
  const key = Object.keys(input.routes || {}).filter(p => path.startsWith(p)).sort((a, b) => b.length - a.length)[0];
  if (key === undefined) return new Promise(() => {});    // not part of this run: never answers
  return { ok: true, status: 200, statusText: 'OK', json: async () => JSON.parse(JSON.stringify(input.routes[key])),
    headers: { get: () => null } };
}
const window = { location, history, localStorage, addEventListener() {}, innerWidth: 1200, innerHeight: 800, document };
const context = vm.createContext({
  window, document, localStorage, location, history, fetch, console: { log() {}, warn() {}, error() {}, info() {} },
  navigator: { languages: ['en'], platform: 'test', clipboard: { writeText: async () => {} } },
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, requestAnimationFrame() {},
  MutationObserver: class { observe() {} }, NodeFilter: { SHOW_ELEMENT: 1, SHOW_TEXT: 4 },
  Node: { TEXT_NODE: 3, ELEMENT_NODE: 1, DOCUMENT_NODE: 9 },
  alert() {}, confirm: () => false, prompt: () => null, CSS: { escape: String }, URLSearchParams, URL, Blob, Event: class {},
});
(async () => {
  const errors = {};
  try { vm.runInContext(input.script, context); } catch (err) { errors.load = String(err && err.stack || err); }
  for (const step of input.steps || []) {
    current = step;
    try { await vm.runInContext(`(async () => { ${step} })()`, context); } catch (err) { errors[step] = String(err && err.stack || err); }
  }
  // Exits once the pipe is drained; no timer or request is left running.
  process.stdout.write(JSON.stringify({ written, requests, errors, hash: location.hash }));
})();
