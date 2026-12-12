const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../src/analysis_dashboard.py'), 'utf8');
const section = source.slice(source.indexOf('    function smpteFromSeconds('), source.indexOf('    async function openClipDetail('));
const context = vm.createContext({encodeURIComponent});
vm.runInContext(`
const wrap = {innerHTML: '', querySelectorAll() { return []; }};
const $ = id => (id === 'reviewSearchResults' ? wrap : null);
const escapeHtml = s => String(s == null ? '' : s);
const state = {review: {searchQuery: 'beach', binFilter: '', searchResults: {success: true, results: ${process.argv[2]}}}};
${section}
renderSearchResults();
`, context);
const labels = [...vm.runInContext('wrap.innerHTML', context).matchAll(/<span class="tc">([^<]*)<\/span>/g)].map(m => m[1]);
console.log(JSON.stringify(labels));
