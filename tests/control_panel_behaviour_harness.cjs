// Runs the control panel's page against a small working DOM, so a test can click,
// press keys and answer requests in the order it chooses. Input on stdin:
// {html, script, hash, storage, routes, test}. `routes` maps a path prefix to what is
// answered at once; every other request waits until the test answers it. `test` is
// the body of an async function run in the page. Output: {result, error, pageErrors}.
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

const VOID = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr']);
const ENTITIES = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ' };
const decode = text => text.replace(/&(#x[0-9a-f]+|#\d+|\w+);/gi, (all, name) =>
  (name[0] === '#' ? String.fromCodePoint(name[1] === 'x' ? parseInt(name.slice(2), 16) : Number(name.slice(1)))
    : ENTITIES[name] ?? all));
const camel = name => name.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
const dashed = name => name.replace(/[A-Z]/g, c => `-${c.toLowerCase()}`);

class Node_ {
  constructor(type) { this.nodeType = type; this.parentNode = null; this.childNodes = []; }
  get parentElement() { return this.parentNode?.nodeType === 1 ? this.parentNode : null; }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === document; }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.childNodes.splice(this.parentNode.childNodes.indexOf(this), 1);
    this.parentNode = null;
  }
}
class Text extends Node_ {
  constructor(data) { super(3); this.data = data; }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
  get nodeValue() { return this.data; }
}
class PageEvent {
  constructor(type, init = {}) {
    Object.assign(this, init);
    this.type = type; this.bubbles = init.bubbles ?? true; this.defaultPrevented = false; this._stop = false;
  }
  preventDefault() { this.defaultPrevented = true; }
  stopPropagation() { this._stop = true; }
  stopImmediatePropagation() { this._stop = this._now = true; }
}
class Target extends Node_ {
  constructor(type) { super(type); this.listeners = []; }
  addEventListener(type, fn, options) {
    const capture = options === true || Boolean(options?.capture);
    this.listeners.push({ type, fn, capture, once: Boolean(options?.once) });
  }
  removeEventListener(type, fn, options) {
    const capture = options === true || Boolean(options?.capture);
    this.listeners = this.listeners.filter(l => !(l.type === type && l.fn === fn && l.capture === capture));
  }
  _fire(event, capture) {
    event.currentTarget = this;
    const handler = !capture && typeof this[`on${event.type}`] === 'function'
      ? [{ type: event.type, fn: this[`on${event.type}`], capture }] : [];
    for (const l of [...this.listeners, ...handler]) {
      if (l.type !== event.type || l.capture !== capture || event._now) continue;
      if (l.once) this.listeners = this.listeners.filter(x => x !== l);
      try {
        const out = l.fn.call(this, event);
        if (out?.catch) out.catch(err => pageErrors.push(String(err?.stack || err)));
      } catch (err) { pageErrors.push(String(err?.stack || err)); }
    }
  }
  dispatchEvent(event) {
    event.target = this;
    const path = [];
    for (let n = this; n; n = n.parentNode) path.push(n);
    path.push(window);
    for (const n of [...path].reverse()) { if (event._stop) break; n._fire(event, true); }
    for (const n of event.bubbles ? path : [this]) { if (event._stop) break; n._fire(event, false); }
    return !event.defaultPrevented;
  }
  append(...nodes) { nodes.forEach(n => this.appendChild(typeof n === 'string' ? new Text(n) : n)); }
  appendChild(node) { node.remove(); node.parentNode = this; this.childNodes.push(node); return node; }
  get children() { return this.childNodes.filter(n => n.nodeType === 1); }
  get firstElementChild() { return this.children[0] || null; }
  *descendants() { for (const c of this.children) { yield c; yield* c.descendants(); } }
  querySelectorAll(selector) { return [...this.descendants()].filter(n => n.matches(selector)); }
  querySelector(selector) { for (const n of this.descendants()) if (n.matches(selector)) return n; return null; }
  contains(node) { for (let n = node; n; n = n.parentNode) if (n === this) return true; return false; }
}

const PART = /([\w-]+|\*)|#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:([*^$]?=)"?((?:[^"\]\\]|\\.)*)"?)?\]|:not\(((?:[^()]|\([^)]*\))*)\)|:(checked|disabled|first-child|hover|focus|empty)/gy;
function compound(node, text) {
  PART.lastIndex = 0;
  while (PART.lastIndex < text.length) {
    const at = PART.lastIndex;
    const m = PART.exec(text);
    if (!m) throw new Error(`selector not supported by the test page: ${text} at ${at}`);
    const [, tag, id, cls, attr, op, raw, not, pseudo] = m;
    if (tag && tag !== '*' && node.tagName.toLowerCase() !== tag.toLowerCase()) return false;
    if (id && node.getAttribute('id') !== id) return false;
    if (cls && !node.classList.contains(cls)) return false;
    if (attr) {
      const have = node.getAttribute(attr);
      if (have === null) return false;
      const want = (raw || '').replace(/\\(.)/g, '$1');
      if (op === '=' && have !== want) return false;
      if (op === '*=' && !have.includes(want)) return false;
      if (op === '^=' && !have.startsWith(want)) return false;
      if (op === '$=' && !have.endsWith(want)) return false;
    }
    if (not && node.matches(not)) return false;
    if (pseudo === 'checked' && !node.checked) return false;
    if (pseudo === 'disabled' && !node.disabled) return false;
    if (pseudo === 'first-child' && node.parentNode.children[0] !== node) return false;
    if (pseudo === 'hover' || pseudo === 'focus') return false;
  }
  return true;
}
function splitTop(text, pattern) {
  const out = []; let depth = 0, quote = '', piece = '';
  for (const c of text) {
    if (quote) { if (c === quote) quote = ''; } else if (c === '"' || c === "'") quote = c;
    else if ('[('.includes(c)) depth += 1; else if ('])'.includes(c)) depth -= 1;
    if (!depth && !quote && pattern.test(c)) { out.push(piece); piece = ''; } else piece += c;
  }
  return [...out, piece].map(s => s.trim()).filter(Boolean);
}

class Element extends Target {
  constructor(tag) {
    super(1);
    this.tagName = tag.toUpperCase(); this.attributes_ = new Map(); this.style = { setProperty() {}, removeProperty() {} };
    this.scrollTop = 0; this.scrollHeight = 0; this.clientHeight = 0; this.offsetWidth = 0; this.offsetHeight = 0;
    const self = this;
    this.classList = {
      get list() { return (self.getAttribute('class') || '').split(/\s+/).filter(Boolean); },
      contains(c) { return this.list.includes(c); },
      add(...cs) { self.setAttribute('class', [...new Set([...this.list, ...cs])].join(' ')); },
      remove(...cs) { self.setAttribute('class', this.list.filter(c => !cs.includes(c)).join(' ')); },
      toggle(c, on) { const want = on ?? !this.contains(c); if (want) this.add(c); else this.remove(c); return want; },
    };
    this.dataset = new Proxy({}, {
      get: (_, k) => (typeof k === 'string' ? self.getAttribute(`data-${dashed(k)}`) ?? undefined : undefined),
      set: (_, k, v) => { self.setAttribute(`data-${dashed(k)}`, v); return true; },
      has: (_, k) => self.hasAttribute(`data-${dashed(k)}`),
      deleteProperty: (_, k) => { self.removeAttribute(`data-${dashed(k)}`); return true; },
      ownKeys: () => [...self.attributes_.keys()].filter(k => k.startsWith('data-')).map(k => camel(k.slice(5))),
      getOwnPropertyDescriptor: () => ({ enumerable: true, configurable: true }),
    });
  }
  getAttribute(name) { return this.attributes_.has(name) ? this.attributes_.get(name) : null; }
  setAttribute(name, value) { this.attributes_.set(name, String(value)); }
  removeAttribute(name) { this.attributes_.delete(name); }
  hasAttribute(name) { return this.attributes_.has(name); }
  toggleAttribute(name, on) { if (on ?? !this.hasAttribute(name)) this.setAttribute(name, ''); else this.removeAttribute(name); }
  get id() { return this.getAttribute('id') || ''; }
  set id(v) { this.setAttribute('id', v); }
  get className() { return this.getAttribute('class') || ''; }
  set className(v) { this.setAttribute('class', v); }
  get title() { return this.getAttribute('title') || ''; }
  set title(v) { this.setAttribute('title', v); }
  get isContentEditable() { return Boolean(this.closest('[contenteditable="true"]')); }
  matches(selector) {
    return splitTop(selector, /,/).some(one => {
      const parts = splitTop(one.replace(/\s*>\s*/g, ' '), /\s/);
      if (!compound(this, parts.pop())) return false;
      let node = this.parentElement;
      while (parts.length) {
        while (node && !compound(node, parts.at(-1))) node = node.parentElement;
        if (!node) return false;
        parts.pop(); node = node.parentElement;
      }
      return true;
    });
  }
  closest(selector) { for (let n = this; n; n = n.parentElement) if (n.matches(selector)) return n; return null; }
  get textContent() { return this.childNodes.map(n => n.textContent).join(''); }
  set textContent(v) { [...this.childNodes].forEach(n => n.remove()); if (v !== '') this.append(new Text(String(v))); }
  get innerText() { return this.textContent; }
  get innerHTML() { return this._html ?? ''; }
  set innerHTML(html) {
    [...this.childNodes].forEach(n => n.remove());
    this._html = String(html); parseInto(this, this._html);
  }
  insertAdjacentHTML(where, html) {
    const holder = new Element('div'); parseInto(holder, String(html));
    const nodes = [...holder.childNodes];
    if (where === 'beforeend') nodes.forEach(n => this.appendChild(n));
    else nodes.forEach(n => {
      n.remove();
      const home = where === 'afterbegin' ? this : this.parentNode;
      const at = where === 'afterbegin' ? 0 : home.childNodes.indexOf(this) + (where === 'afterend' ? 1 : 0);
      n.parentNode = home; home.childNodes.splice(at, 0, n);
    });
  }
  replaceWith(node) {
    const home = this.parentNode, at = home.childNodes.indexOf(this);
    this.remove(); node.remove(); node.parentNode = home; home.childNodes.splice(at, 0, node);
  }
  get options() { return this.querySelectorAll('option'); }
  get value() {
    if (this._value !== undefined) return this._value;
    if (this.tagName === 'SELECT') {
      const pick = this.options.find(o => o.hasAttribute('selected')) || this.options[0];
      return pick ? pick.value : '';
    }
    if (this.tagName === 'TEXTAREA') return this.textContent;
    if (this.tagName === 'OPTION') return this.getAttribute('value') ?? this.textContent;
    return this.getAttribute('value') ?? (this.getAttribute('type') === 'checkbox' ? 'on' : '');
  }
  set value(v) { this._value = String(v ?? ''); }
  get checked() { return this._checked ?? this.hasAttribute('checked'); }
  set checked(v) { this._checked = Boolean(v); }
  get disabled() { return this.hasAttribute('disabled'); }
  set disabled(v) { this.toggleAttribute('disabled', Boolean(v)); }
  get hidden() { return this.hasAttribute('hidden'); }
  set hidden(v) { this.toggleAttribute('hidden', Boolean(v)); }
  focus() { document.activeElement = this; }
  blur() { if (document.activeElement === this) document.activeElement = document.body; }
  select() {}
  click() {
    if (this.disabled) return;
    if (this.getAttribute('type') === 'checkbox') this.checked = !this.checked;
    this.dispatchEvent(new PageEvent('click'));
    if (this.getAttribute('type') === 'checkbox') this.dispatchEvent(new PageEvent('change'));
  }
  getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0, right: 0, bottom: 0 }; }
  scrollIntoView() {} scrollTo() {} showModal() {} close() {} load() {} pause() {} async play() {}
}

function parseInto(root, html) {
  const token = /<!--[\s\S]*?-->|<!doctype[^>]*>|<\/([\w-]+)\s*>|<([\w-]+)((?:\s+[^\s=>\/"']+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?|\s*)*)\s*(\/?)>|[^<]+|</gi;
  let node = root;
  for (let m = token.exec(html); m; m = token.exec(html)) {
    const [text, close, open, attrs, self] = m;
    if (text.startsWith('<!')) continue;
    if (close) {
      for (let n = node; n && n !== root; n = n.parentNode) if (n.tagName === close.toUpperCase()) { node = n.parentNode; break; }
    } else if (open) {
      const el = new Element(open);
      for (const a of (attrs || '').matchAll(/([^\s=>\/"']+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g))
        el.setAttribute(a[1], decode(a[2] ?? a[3] ?? a[4] ?? ''));
      node.appendChild(el);
      const name = open.toLowerCase();
      if (name === 'script' || name === 'style') {
        const end = html.toLowerCase().indexOf(`</${name}`, token.lastIndex);
        token.lastIndex = html.indexOf('>', end < 0 ? html.length : end) + 1 || html.length;
      } else if (!self && !VOID.has(name)) node = el;
    } else node.appendChild(new Text(decode(text)));
  }
}

const pageErrors = [];
const window = new Target(0);
const document = new Target(9);
Object.assign(document, {
  hidden: false, visibilityState: 'visible', activeElement: null,
  createElement: tag => new Element(tag), createTextNode: data => new Text(data),
  getElementById: id => { for (const n of document.descendants()) if (n.getAttribute('id') === id) return n; return null; },
  createTreeWalker: root => {
    const found = []; (function walk(n) { n.childNodes.forEach(c => { found.push(c); walk(c); }); })(root);
    let at = -1; const walker = { currentNode: root, nextNode: () => (walker.currentNode = found[++at] || null) };
    return walker;
  },
});
parseInto(document, input.html);
document.documentElement = document.querySelector('html');
document.body = document.querySelector('body');

const store = new Map(Object.entries(input.storage || {}));
const localStorage = {
  getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k), key: i => [...store.keys()][i], get length() { return store.size; },
};
const answer = (status, payload) => ({
  ok: status < 400, status, statusText: status < 400 ? 'OK' : 'Error',
  json: async () => JSON.parse(JSON.stringify(payload)), text: async () => JSON.stringify(payload),
  headers: { get: () => null },
});
// What the test drives: every request made, and answers in any order.
const net = {
  requests: [], waiting: [], routes: input.routes || {},
  sent(prefix, method) { return net.requests.filter(r => r.path.startsWith(prefix) && (!method || r.method === method)); },
  async answer(prefix, payload, { status = 200, pick = 0, method } = {}) {
    const hits = net.waiting.filter(w => w.path.startsWith(prefix) && (!method || w.method === method));
    const hit = hits.at(pick);
    if (!hit) throw new Error(`no waiting request for ${prefix}; waiting: ${net.waiting.map(w => w.path).join(', ')}`);
    net.waiting.splice(net.waiting.indexOf(hit), 1);
    hit.resolve(answer(status, payload));
    await settle();
  },
};
const settle = async () => { for (let i = 0; i < 60; i += 1) await null; await new Promise(r => setImmediate(r)); };
async function fetch(path, options = {}) {
  const request = { path, method: options.method || 'GET', headers: options.headers || {},
    body: options.body ? JSON.parse(options.body) : null };
  net.requests.push(request);
  const key = Object.keys(net.routes).filter(p => path.startsWith(p)).sort((a, b) => b.length - a.length)[0];
  if (key !== undefined) return answer(200, net.routes[key]);
  return new Promise(resolve => net.waiting.push({ ...request, resolve }));
}
const press = (key, init = {}) => {
  const target = document.activeElement || document.body;
  const event = new PageEvent('keydown', { key, ...init });
  // A browser turns Enter on a focused button into a click, unless a handler said no.
  if (target.dispatchEvent(event) && key === 'Enter' && target.tagName === 'BUTTON') target.click();
  return event;
};
const alerts = [];
const copied = [];
const opened = [];
const timers = [];
const answers = { confirm: true };
const location = { hash: input.hash || '', pathname: '/', search: '', href: 'http://127.0.0.1/' };
const history = { replaceState(_, __, url) { location.hash = String(url).startsWith('#') ? url : ''; }, pushState(_, __, url) { history.replaceState(_, __, url); } };
Object.assign(window, { location, history, localStorage, innerWidth: 1200, innerHeight: 800, document,
  setInterval: () => 0, setTimeout: fn => timers.push(fn), scrollX: 0, scrollY: 0, getSelection: () => null,
  confirm: () => answers.confirm, prompt: () => null, open: url => { opened.push(url); return {}; }, matchMedia: () => ({ matches: false, addEventListener() {} }) });
const context = vm.createContext({
  window, document, localStorage, location, history, fetch,
  console: { log() {}, warn() {}, info() {}, error() {} },
  navigator: { languages: [input.language || 'en'], platform: 'test', clipboard: { writeText: async t => { copied.push(t); } } },
  setTimeout: fn => timers.push(fn), clearTimeout() {}, setInterval: () => 0, clearInterval() {},
  requestAnimationFrame: fn => { fn(); return 0; },
  MutationObserver: class { observe() {} disconnect() {} }, NodeFilter: { SHOW_ELEMENT: 1, SHOW_TEXT: 4 },
  Node: { TEXT_NODE: 3, ELEMENT_NODE: 1, DOCUMENT_NODE: 9 },
  alert: text => alerts.push(String(text)), confirm: () => answers.confirm, prompt: () => null, CSS: { escape: String },
  URLSearchParams, URL, Blob, Event: PageEvent, PageEvent, encodeURIComponent, decodeURIComponent,
  net, answers, settle, press, alerts, copied, opened, timers, byId: document.getElementById,
});
(async () => {
  let result = null, error = null;
  try {
    vm.runInContext(input.script, context);
    await settle();
    result = await vm.runInContext(`(async () => { ${input.test} })()`, context);
  } catch (err) { error = String(err?.stack || err); }
  process.stdout.write(JSON.stringify({ result: result ?? null, error, pageErrors }));
})();
