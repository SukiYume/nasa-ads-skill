// Local Web reader of the personal literature library: the browser side of library_web.py.
//   1. Sidebar: library statistics, the topic tree, and the writing-role filters.
//   2. Paper list: search, filters, sorting, paging, and BibTeX export of the selected papers or of the current results.
//   3. Reader: one paper's overview, scientific facets, citation, and stored full-text versions, in four tabs.
//   4. Address bar: filters, page, open paper, and reader tab live in the URL, so reload and back/forward restore the view.
// Usage: index.html loads this script; it reads the JSON endpoints of library_web.py and never writes to the library.

'use strict';

// 1. Constants and page state

const $ = selector => document.querySelector(selector);

// Display labels of stored vocabulary values; roles and levels are listed in sidebar and menu order
const roles            = {review: '综述', intro: '引言', methods: '方法', discussion: '讨论', comparison: '结果比较'};
const levels           = {full: '完整阅读', visual: '完整视觉阅读', abstract: '摘要记录', metadata: '题录记录', targeted: '局部阅读'};
const findingKinds     = {measurement: '测量', constraint: '约束', interpretation: '作者解释', prediction: '模型预测', nondetection: '未探测', method: '方法', comparison: '比较', limitation: '局限'};
const confidenceLevels = {high: '高可信度', medium: '中等可信度', low: '低可信度'};
const valueStatuses    = {measured: '测量值', fitted: '拟合值', derived: '推导值', fixed: '固定值', assumed: '假设值', predicted: '预测值', 'upper-limit': '上限', 'lower-limit': '下限'};
const studyTypes       = {observational: '观测', theoretical: '理论', simulation: '数值模拟', laboratory: '实验室', instrumentation: '仪器', methods: '方法', catalog: '星表与数据发布', review: '综述'};
const entityTypes      = {source: '天体或事件', instrument: '仪器', survey: '巡天', catalog: '星表', software: '软件', simulation: '模拟', model: '模型', other: '其他'};
const datasetTypes     = {observation: '观测', survey: '巡天', archival: '存档数据', catalog: '星表', simulation: '模拟', laboratory: '实验室'};
const productTypes     = {data: '数据', code: '代码', catalog: '星表', table: '表格', software: '软件', other: '其他'};
const versionKinds     = {published: '出版版', accepted: '接收稿', preprint: '预印本', scan: '扫描版'};
const holdings         = {body: '正文', data: '数据链接'};  // SciX `has` values the reader lists
const locatorLabels    = [['section', '章节'], ['page', '页'], ['figure', '图'], ['table', '表'], ['equation', '公式'], ['appendix', '附录'], ['paragraph', '段落']];  // in display order

const pageSize     = 30;    // papers per page of the list
const exportLimit  = 2000;  // most papers /api/citations exports at once (library_web.py)
const overlayWidth = 1100;  // px; at or below this window width the reader covers the list (style.css)

// Leading "Section", "Sec." or "§" of a section locator
const sectionPrefix = /^(?:sections?|sects?\.?|secs?\.?|§)\s*/i;

// Named character references decoded in SciX text; nbsp becomes a plain space
const namedEntities = {amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' '};

// Page state; the filter fields are mirrored in the URL query
const state = {
  query         : '',         // submitted search text
  collection    : '',         // topic path filter
  role          : '',         // writing-role filter
  tag           : '',         // tag filter
  yearFrom      : '',         // applied year range as digit strings, '' when open
  yearTo        : '',
  uncategorized : false,      // only papers without a topic
  offset        : 0,          // index of the first paper on the page
  selected      : new Set(),  // paper ids chosen for export, kept across pages
  page          : [],         // paper ids on the current page
  expanded      : new Set(),  // topic paths whose children are shown
  active        : null,       // paper id open in the reader
  detailTab     : 0,          // index of the reader tab shown
  request       : 0,          // number of the latest list request; older responses are dropped
  detailRequest : 0,          // number of the latest reader request; older responses are dropped
  libraryDir    : '',         // library directory of the last statistics response
};
const emptyReader            = $('#reader').firstElementChild.cloneNode(true);  // placeholder shown while no paper is open
const collectionDescriptions = new Map();  // topic path -> description, rebuilt with the topic tree

let restoreRequest = 0;  // number of the latest URL restore; a user navigation increments it so a pending restore stops
let noticeTimer;         // timeout that hides the notice

// 2. DOM and network helpers

// Create an element with optional text and class; null or undefined text leaves it empty
function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

// Decode numeric and common named character references; a code point outside Unicode stays as written
function decodeEntities(text) {
  return text.replace(/&#(x[0-9a-f]+|[0-9]+);|&(amp|lt|gt|quot|apos|nbsp);/gi, (match, numeric, named) => {
    if (numeric) {
      const code = numeric[0].toLowerCase() === 'x' ? parseInt(numeric.slice(1), 16) : Number(numeric);
      return code > 0 && code <= 0x10ffff ? String.fromCodePoint(code) : match;
    }
    return namedEntities[named.toLowerCase()];
  });
}

// Create an element holding SciX text (a title, journal, author list, abstract, or a search snippet of them), like el
//   <sup> and <sub> become superscript and subscript elements, <p> and <br> a line break, other tags are dropped, and
//   character references are decoded. A tag needs a letter or / right after its <, so text such as "a < b" stays.
//   A snippet can cut a tag or reference: the rest of one after the leading … of an FTS5 snippet, and the start of one
//   at the end of the text, are dropped; the [ ] marks and … of FTS5 stay as written.
function sourceEl(tag, text, className) {
  const node  = el(tag, null, className);
  const whole = String(text)
    .replace(/^(\s*…\s*)(?:\[?[A-Za-z][\w:-]*\]?>|(?:amp|lt|gt|quot|apos|nbsp);)/, '$1')
    .replace(/(?:<\/?[A-Za-z][^<>]*?|&(?:#x?[0-9a-f]*|[a-z]*))(\s*…\s*)?$/, '$1');
  let parent = node;  // where text goes: node, or an open <sup> or <sub>
  whole.split(/(<\/?\[?[a-z][^<>]*>)/i).forEach((piece, index) => {
    if (index % 2 === 0) { parent.append(decodeEntities(piece)); return; }
    const known = piece.match(/^<(\/?)(sup|sub|p|br)\b/i);
    const name  = known?.[2].toLowerCase();
    if (name === 'p' || name === 'br') parent.append('\n');
    else if (known?.[1]) parent = node;
    else if (known) parent = parent.appendChild(el(name));
  });
  return node;
}

// Show a message at the bottom of the page for 5 s
function notice(text) {
  $('#notice').textContent = text;
  $('#notice').hidden      = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { $('#notice').hidden = true; }, 5000);
}

// GET a JSON endpoint; a failed response throws with the server's error message
async function api(path) {
  const response = await fetch(path, {credentials: 'same-origin'});
  const data     = await response.json();
  if (!response.ok) throw new Error(data.error || '读取失败，请重试。');
  return data;
}

// Link that opens in a new tab; a URL that is not http(s) renders as plain text
function externalLink(label, url) {
  try { if (!['https:', 'http:'].includes(new URL(url).protocol)) return el('span', label); }
  catch { return el('span', label); }
  const link  = el('a', label);
  link.href   = url;
  link.target = '_blank';
  link.rel    = 'noopener noreferrer';
  return link;
}

// Link to a same-origin download endpoint
function downloadLink(label, url) {
  const link = el('a', label);
  link.href  = url;
  return link;
}

// 3. List query, address bar, and year range

// Query parameters of the list view, shared by the list request, the URL, and the export of the current results
function browseParams() {
  const params = new URLSearchParams({query: state.query, scope: $('#scope').value, sort: $('#sort').value});
  for (const key of ['collection', 'role', 'tag']) if (state[key]) params.set(key, state[key]);
  if (state.uncategorized) params.set('uncategorized', '1');
  if ($('#status').value) params.set('status', $('#status').value);
  if (state.yearFrom) params.set('year_from', state.yearFrom);
  if (state.yearTo) params.set('year_to', state.yearTo);
  return params;
}

// Write the view into the URL: mode 'push' adds a history entry, 'replace' rewrites the current one, null skips
//   Default values are left out of the query; the open paper goes in the hash as #paper=<id>
function syncLocation(mode = 'push') {
  if (!mode) return;
  const url      = new URL(location.href);
  const params   = browseParams();
  const defaults = [['query', ''], ['scope', 'all'], ['sort', 'year-desc']];
  for (const [key, value] of defaults) if (params.get(key) === value) params.delete(key);
  if (state.offset) params.set('offset', state.offset);
  if (state.active && state.detailTab) params.set('view', state.detailTab);
  url.search = params.toString();
  url.hash   = state.active ? 'paper=' + state.active : '';
  if (url.href !== location.href) history[mode === 'replace' ? 'replaceState' : 'pushState'](null, '', url);
}

// Validation message for the year inputs: '' when each is empty or an integer 1-9999 and the range is in order
function yearError() {
  const from = $('#year-from');
  const to   = $('#year-to');
  for (const field of [from, to]) {
    const malformed = field.value && (!/^\d{1,4}$/.test(field.value) || Number(field.value) < 1);
    if (field.validity.badInput || malformed) return '年份需要填写 1 至 9999 之间的整数。';
  }
  return from.value && to.value && Number(from.value) > Number(to.value) ? '起始年需要小于或等于截止年。请调整年份范围。' : '';
}

// Show a year validation message, or the usage hint when message is empty, and flag both inputs accordingly
function yearFeedback(message = '') {
  $('#year-feedback').textContent = message || '调整范围后，点击应用年份。';
  $('#year-feedback').classList.toggle('invalid', !!message);
  for (const field of ['#year-from', '#year-to']) $(field).setAttribute('aria-invalid', String(!!message));
}

// Store valid year inputs as the applied range and close the year panel; invalid input keeps the panel open and returns false
function applyYears() {
  const error = yearError();
  yearFeedback(error);
  if (error) { $('.year-filter').open = true; return false; }
  state.yearFrom         = $('#year-from').value ? String(Number($('#year-from').value)) : '';
  state.yearTo           = $('#year-to').value ? String(Number($('#year-to').value)) : '';
  $('.year-filter').open = false;
  return true;
}

// Clear the applied year range and the year inputs
function clearYears() {
  state.yearFrom        = '';
  state.yearTo          = '';
  $('#year-from').value = '';
  $('#year-to').value   = '';
  yearFeedback();
}

// 4. Navigation drawer, reader, and filter changes

// Close the navigation drawer of narrow windows
function closeNavigation() {
  document.body.classList.remove('nav-open');
  $('#nav-backdrop').hidden = true;
  $('#navigation-toggle').setAttribute('aria-expanded', 'false');
}

// Close the reader and show its placeholder; cancels a pending paper load and, unless cancelRestore is false, a pending URL restore
function closeReader({cancelRestore = true} = {}) {
  if (cancelRestore) ++restoreRequest;
  ++state.detailRequest;
  state.active    = null;
  state.detailTab = 0;
  $('.layout').classList.remove('reading-open', 'focus-reading');
  $('#reader').replaceChildren(emptyReader.cloneNode(true));
  document.querySelectorAll('.paper-row.selected').forEach(row => row.classList.remove('selected'));
}

// Go back to the list: close the drawer and the reader, record the list view in the URL, and focus the search box
function returnToSearch() {
  closeNavigation();
  closeReader();
  syncLocation();
  $('#query').focus();
}

// Show the first page of the list under the current filters, with the drawer and the reader closed
function showFirstPage() {
  state.offset = 0;
  closeNavigation();
  closeReader();
  loadList();
}

// List the papers of one topic
function navigateTopic(path) {
  state.collection    = path;
  state.uncategorized = false;
  showFirstPage();
}

// Drop every filter except the sort order and list the whole library
function resetFilters() {
  Object.assign(state, {query: '', collection: '', role: '', tag: '', uncategorized: false});
  $('#query').value      = '';
  $('#scope').value      = 'all';
  $('#status').value     = '';
  $('.year-filter').open = false;
  clearYears();
  showFirstPage();
}

// 5. Paper list

// Sync the row checkboxes, the export button, the clear-selection button, and the select-page checkbox with the selection
function updateExport() {
  const checked = state.page.filter(id => state.selected.has(id)).length;  // selected papers on this page

  document.querySelectorAll('.paper-row > input').forEach(input => { input.checked = state.selected.has(Number(input.parentElement.dataset.paperId)); });

  $('#export').disabled           = state.selected.size === 0;
  $('#export').textContent        = state.selected.size ? `导出所选 (${state.selected.size})` : '导出所选';
  $('#clear-selection').hidden    = !state.selected.size;
  $('#select-page').checked       = state.page.length > 0 && checked === state.page.length;
  $('#select-page').indeterminate = checked > 0 && checked < state.page.length;
  $('#select-page').disabled      = !state.page.length;
}

// Sync the sidebar highlight, the list heading, and the filter chips with the state
function navState() {

  // Sidebar highlight, heading, and topic description
  const filterTitle = state.uncategorized ? '待分类文献' : state.role ? roles[state.role] + '参考文献' : state.tag ? '标签：' + state.tag : '全部文献';
  const description = collectionDescriptions.get(state.collection) || '';
  $('#all').classList.toggle('active', !state.collection && !state.role && !state.tag && !state.uncategorized);
  $('#uncategorized').classList.toggle('active', state.uncategorized);
  document.querySelectorAll('[data-collection]').forEach(node => node.classList.toggle('active', node.dataset.collection === state.collection));
  document.querySelectorAll('[data-role]').forEach(node => node.classList.toggle('active', node.dataset.role === state.role));
  $('#view-title').textContent         = state.collection.split('/').pop() || filterTitle;
  $('#breadcrumb').textContent         = state.collection.includes('/') ? state.collection.split('/').slice(0, -1).join(' / ') : '文献总览';
  $('#collection-summary').textContent = description;
  $('#collection-summary').hidden      = !description;

  // One chip per active filter, each removing its filter and reloading the first page, then a clear-all button
  const chips = [];
  for (const [key, label] of [['collection', state.collection], ['role', roles[state.role]], ['tag', state.tag], ['query', state.query]]) {
    if (!label) continue;
    chips.push([label, () => {
      state[key] = '';
      if (key === 'query') $('#query').value = '';
    }]);
  }
  if (state.yearFrom || state.yearTo) chips.push([`年份：${state.yearFrom || '不限'}–${state.yearTo || '不限'}`, clearYears]);
  if ($('#status').value) chips.push([`阅读：${$('#status').selectedOptions[0].textContent}`, () => { $('#status').value = ''; }]);
  if (state.query && $('#scope').value !== 'all') chips.push([`范围：${$('#scope').selectedOptions[0].textContent}`, () => { $('#scope').value = 'all'; }]);
  const filters = $('#active-filters');
  filters.replaceChildren();
  for (const [label, remove] of chips) {
    const chip = el('button', label + ' ×', 'filter-chip');
    chip.setAttribute('aria-label', '移除筛选：' + label);
    chip.addEventListener('click', () => {
      remove();
      state.offset = 0;
      loadList();
    });
    filters.append(chip);
  }
  if (chips.length || state.uncategorized) {
    const clear = el('button', '清除筛选', 'text-button');
    clear.addEventListener('click', resetFilters);
    filters.append(clear);
  }
}

// Load and render the current page of the list; historyMode goes to syncLocation, and 'push' also cancels a pending URL restore
//   A response that arrives after a newer request is dropped; an offset past the end moves to the last page
//   On failure the rows of the last successful load stay and a message is shown
async function loadList({historyMode = 'push'} = {}) {
  if (historyMode === 'push') ++restoreRequest;
  const request = ++state.request;
  const params  = browseParams();
  params.set('offset', state.offset);
  params.set('limit', pageSize);
  $('#papers').setAttribute('aria-busy', 'true');
  $('#export-view').disabled = true;
  $('#list-feedback').hidden = true;
  navState();
  try {
    const data = await api('/api/papers?' + params);
    if (request !== state.request) return;
    if (data.count && state.offset >= data.count) {
      state.offset = Math.floor((data.count - 1) / pageSize) * pageSize;
      return loadList({historyMode: 'replace'});
    }
    state.page                     = data.results.map(item => item.paper_id);
    $('#result-count').textContent = `${data.count} 篇文献`;

    // Rows, or a message when nothing matches
    $('#papers').replaceChildren();
    if (!data.results.length) {
      const filtered = state.query || state.collection || state.role || state.tag || $('#status').value || state.yearFrom || state.yearTo;
      const message  = filtered ? '当前条件下没有文献。调整关键词或筛选条件后继续查找。' : state.uncategorized ? '全部文献均已分类。新增文献需要整理时，会出现在这里。' : '文献库准备就绪。通过 SciX 检索后，文章会出现在这里。';
      $('#papers').append(el('p', message, 'empty'));
    }
    for (const item of data.results) {
      const row           = el('article', null, 'paper-row' + (state.active === item.paper_id ? ' selected' : ''));
      const title         = sourceEl('h3', item.title, 'paper-title');
      row.dataset.paperId = item.paper_id;
      const checkbox      = el('input');
      checkbox.type       = 'checkbox';
      checkbox.setAttribute('aria-label', '选择引用：' + title.textContent);
      checkbox.addEventListener('change', () => {
        checkbox.checked ? state.selected.add(item.paper_id) : state.selected.delete(item.paper_id);
        updateExport();
      });

      // The row body opens the paper: title, authors, reading level, snippet, and up to two topics
      const open       = el('button', null, 'paper-open');
      const authors    = item.authors.slice(0, 2).join('; ') + (item.authors.length > 2 ? ' et al.' : '');
      const level      = levels[item.reading_status] || item.reading_status;
      const topicNames = item.collections.slice(0, 2).map(path => path.split('/').slice(-1)[0]).join(' · ');
      const moreTopics = item.collections.length > 2 ? ` · +${item.collections.length - 2} 个主题` : '';
      open.append(title);
      open.append(sourceEl('p', [item.year, authors, item.pub].filter(Boolean).join(' · '), 'paper-meta'));
      if (item.tags.includes('已撤回')) open.append(el('span', '已撤回 · 查看来源修正', 'caution'));
      open.append(el('span', level, 'level'));
      if (item.snippet) open.append(sourceEl('p', item.snippet, 'paper-summary'));
      if (item.collections.length) open.append(el('p', topicNames + moreTopics, 'paper-context'));
      open.addEventListener('click', () => openPaper(item.paper_id));
      row.append(checkbox, open);
      $('#papers').append(row);
    }

    // Paging, the row checkboxes and export buttons, and the URL
    $('#previous').disabled      = state.offset === 0;
    $('#next').disabled          = state.offset + pageSize >= data.count;
    $('#page-label').textContent = data.count ? `${state.offset + 1}–${Math.min(state.offset + pageSize, data.count)} / ${data.count}` : '0 / 0';
    $('#export-view').disabled   = !data.count || data.count > exportLimit;
    updateExport();
    syncLocation(historyMode);
  } catch {
    if (request === state.request) {
      $('#list-feedback').textContent = '文献列表加载失败。当前显示上次成功读取的内容，点击刷新可重试。';
      $('#list-feedback').hidden      = false;
    }
  }
  finally { if (request === state.request) $('#papers').removeAttribute('aria-busy'); }
}

// 6. Reader

// True for anything except undefined, null, and '', so 0 is printed
function present(item) {
  return item !== undefined && item !== null && item !== '';
}

// Locator as "章节 2.1 · 图 3"; the section drops its own "Section" or "§" prefix since the label names it
function formatLocator(locator) {
  const fields = locatorLabels.filter(([key]) => locator?.[key]);
  return fields.map(([key, label]) => `${label} ${key === 'section' ? String(locator[key]).replace(sectionPrefix, '') : locator[key]}`).join(' · ');
}

// One reported value as "name (symbol) = value ± uncertainty [low, high] unit · status · qualifiers"
function formatValue(value) {
  const label       = present(value.symbol) ? `${value.name} (${value.symbol})` : value.name;
  const uncertainty = present(value.uncertainty) && !/^[±+\-]/.test(String(value.uncertainty)) ? '± ' + value.uncertainty : value.uncertainty;
  const amount      = [value.value, uncertainty, value.range && `[${value.range[0]}, ${value.range[1]}]`, value.unit].filter(present).join(' ');
  const context     = [
    valueStatuses[value.status] || value.status,
    value.qualifier,
    value.model && '模型：' + value.model,
    value.dataset && '数据：' + value.dataset,
    value.method && '方法：' + value.method,
    value.condition,
    value.cited_from && '引自：' + value.cited_from,
  ].filter(present);
  return `${label} = ${amount}${context.length ? ' · ' + context.join(' · ') : ''}`;
}

// Append an optional heading and a paragraph; empty text appends nothing
function paragraph(container, title, text) {
  if (!text) return;
  if (title) container.append(el('h3', title));
  container.append(el('p', text));
}

// Append an optional heading and a bulleted list; a missing or empty list appends nothing
function lines(container, title, values) {
  if (!values?.length) return;
  if (title) container.append(el('h3', title));
  const list = el('ul');
  for (const value of values) list.append(el('li', value));
  container.append(list);
}

// Append a heading and a row of tag buttons; clicking one calls choose(value); a missing or empty list appends nothing
function tagButtons(container, title, values, choose) {
  if (!values?.length) return;
  container.append(el('h3', title));
  const group = el('div', null, 'tag-links');
  for (const value of values) {
    const button = el('button', value);
    button.addEventListener('click', () => choose(value));
    group.append(button);
  }
  container.append(group);
}

// Open a paper in the reader on tab detailTab; historyMode goes to syncLocation, and 'push' also cancels a pending URL restore
//   A response that arrives after a newer open or close is dropped; a failed load shows the error as a notice
async function openPaper(id, {historyMode = 'push', detailTab = 0} = {}) {
  if (historyMode === 'push') ++restoreRequest;
  const request = ++state.detailRequest;
  try {
    const data = await api('/api/paper?id=' + id);
    if (request !== state.detailRequest) return;
    state.active    = id;
    state.detailTab = detailTab;
    document.querySelectorAll('.paper-row').forEach(row => row.classList.toggle('selected', Number(row.dataset.paperId) === id));
    const reader = $('#reader');
    reader.replaceChildren();

    // Toolbar: back to the list, focus mode, copy the page link
    const toolbar = el('div', null, 'reader-toolbar');
    const back    = el('button', '← 返回文献列表', 'subtle back-button');
    back.addEventListener('click', returnToSearch);
    const focus = el('button', '专注阅读', 'subtle focus-button');
    focus.addEventListener('click', () => {
      const on          = $('.layout').classList.toggle('focus-reading');
      focus.textContent = on ? '恢复分栏' : '专注阅读';
    });
    const permalink = el('button', '复制文献链接', 'subtle');
    permalink.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(location.href);
        notice('文献链接已复制，可在本机打开。');
      } catch {
        notice('浏览器暂未允许复制。');
      }
    });
    toolbar.append(back, focus, permalink);
    reader.append(toolbar);

    // Title block: reading level, title, authors, publication, source links, and SciX holdings
    const version = data.versions.find(item => item.id === data.preferred_version_id);
    const digest  = version?.digest?.digest;  // digest of the preferred version, if it has one
    if (data.tags.includes('已撤回')) paragraph(reader, '', '此论文已撤回。阅读总结保留原报告及后续源身份修正，请核对相关更正记录。');
    reader.append(el('span', digest ? levels[digest.reading.status] : levels[data.brief?.evidence_level || 'metadata'], 'level'));
    reader.append(sourceEl('h2', data.paper.title, 'article-title'));
    reader.append(sourceEl('p', data.paper.authors.slice(0, 5).join('; ') + (data.paper.authors.length > 5 ? ' et al.' : ''), 'authors'));
    if (data.paper.authors.length > 5) {
      const authors = el('details', null, 'all-authors');
      authors.append(el('summary', `查看全部 ${data.paper.authors.length} 位作者`), sourceEl('p', data.paper.authors.join('; ')));
      reader.append(authors);
    }
    reader.append(sourceEl('p', [data.paper.year, data.paper.pub, data.paper.bibcode].filter(Boolean).join(' · '), 'paper-meta'));
    const links = el('div', null, 'source-links');
    if (data.paper.bibcode) links.append(externalLink('SciX 原始记录 ↗', 'https://scixplorer.org/abs/' + encodeURIComponent(data.paper.bibcode) + '/abstract'));
    const doi   = data.paper.identifiers.find(item => item.kind === 'doi');
    const arxiv = data.paper.identifiers.find(item => item.kind === 'arxiv');
    if (doi) links.append(externalLink('DOI ↗', 'https://doi.org/' + encodeURIComponent(doi.value)));
    if (arxiv) links.append(externalLink('arXiv ↗', 'https://arxiv.org/abs/' + arxiv.value));
    reader.append(links);
    const held = (data.paper.metadata.has || []).filter(value => holdings[value]).map(value => holdings[value]);
    if (held.length) reader.append(el('p', 'SciX 收录：' + held.join(' · '), 'paper-meta'));

    // Tab panels, rendered into content when their tab is selected
    const tabs = el('div', null, 'tabs');
    tabs.setAttribute('role', 'tablist');
    tabs.setAttribute('aria-label', '文献详情栏目');
    const content = el('div', null, 'detail-content');
    content.id    = 'detail-panel';
    content.setAttribute('role', 'tabpanel');
    const views = {
      '概览': () => {
        if (digest) {
          if (!digest.overview.summary?.startsWith(digest.overview.tldr)) paragraph(content, '一句话总结', digest.overview.tldr);
          paragraph(content, '论文总结', digest.overview.summary);
          lines(content, '研究问题', digest.overview.questions);
          paragraph(content, '研究类型', digest.overview.study_types?.map(type => studyTypes[type] || type).join('、'));
          lines(content, '研究对象与设施', digest.entities.map(item => [
            item.name,
            entityTypes[item.type] || item.type,
            item.aliases?.length && '别名：' + item.aliases.join('、'),
            item.description,
          ].filter(Boolean).join(' · ')));
          lines(content, '观测、实验与样本', digest.datasets.map(item => [
            item.name,
            datasetTypes[item.type] || item.type,
            item.description,
            formatLocator(item.locator),
            item.cited_from && '引自：' + item.cited_from,
          ].filter(Boolean).join(' · ')));
          lines(content, '主要方法', digest.methods.map(item => [
            item.name,
            item.description,
            ...(item.assumptions || []).map(text => '假设：' + text),
            formatLocator(item.locator),
            item.cited_from && '引自：' + item.cited_from,
          ].filter(Boolean).join(' · ')));
          lines(content, '适用范围与局限', digest.global_limitations);
          lines(content, '阅读评估（读者判断，非原文观点）', digest.assessment);
          lines(content, '数据与代码', digest.data_products.map(item => [
            item.name,
            productTypes[item.type] || item.type,
            item.availability,
            item.locator,
            item.url,
          ].filter(Boolean).join(' · ')));
        } else {
          paragraph(content, '总结状态', '题录与来源已经保存，阅读总结等待补写。');
        }
        const abstract = data.brief?.source.abstract || data.paper.abstract;
        if (abstract) {
          const details = el('details');
          details.append(el('summary', '原始摘要'), el('h3', '来源摘要'), sourceEl('p', abstract));
          content.append(details);
        }
        if (data.collections.length) {
          content.append(el('h3', '相关主题'));
          const topics = el('div', null, 'topic-links');
          for (const path of data.collections) {
            const button = el('button', path.split('/').slice(-2).join(' / '));
            button.title = path;
            button.addEventListener('click', () => navigateTopic(path));
            topics.append(button);
          }
          content.append(topics);
        }
        tagButtons(content, 'UAT 主题词', data.paper.metadata.uat, value => {
          state.query       = value;
          $('#query').value = value;
          showFirstPage();
        });
        lines(content, '写作用途', data.roles.map(role => roles[role] || role));
        tagButtons(content, '检索标签', data.tags, value => {
          state.tag = value;
          showFirstPage();
        });
        lines(content, '个人笔记', data.notes.map(note => note.text));
      },
      '科学维度': () => {
        if (!digest) { paragraph(content, '', '完整阅读后，这里会展示可复用的研究维度、结果和证据位置。'); return; }
        const toggle = el('button', '展开全部维度', 'text-button');
        let expanded = false;  // whether the toggle last opened every facet
        toggle.addEventListener('click', () => {
          expanded = !expanded;
          content.querySelectorAll('details').forEach(item => { item.open = expanded; });
          toggle.textContent = expanded ? '收起全部维度' : '展开全部维度';
        });
        content.append(toggle);
        for (const facet of digest.facets) {
          const details = el('details');
          details.open  = digest.facets.length <= 3;
          details.append(el('summary', facet.label));
          paragraph(details, '', facet.summary);
          facet.findings.forEach((finding, index) => {
            const block       = el('div', null, 'finding');
            const kind        = findingKinds[finding.kind] || finding.kind;
            const confidence  = confidenceLevels[finding.confidence] || finding.confidence;
            const attribution = [finding.cited_from && '引自：' + finding.cited_from, finding.compared_with?.length && '比较对象：' + finding.compared_with.join('、')].filter(Boolean).map(text => ' · ' + text).join('');
            block.append(el('p', finding.statement));
            block.append(el('div', `${kind} · ${confidence} · ${formatLocator(finding.locator)}${attribution} · 编号 ${facet.key}.${index + 1}`, 'locator'));
            if (finding.quote) block.append(el('div', `原文：“${finding.quote}”`, 'locator'));
            for (const value of finding.values || []) block.append(el('div', formatValue(value), 'locator'));
            details.append(block);
          });
          content.append(details);
        }
      },
      '引用': () => {
        paragraph(content, '引用键', data.citation.citekey);
        paragraph(content, '来源', data.citation.source === 'ads' ? 'SciX 官方 BibTeX，已保存在本地。' : '根据本地题录生成。投稿前可获取 SciX 官方条目，核对期刊、卷号与页码。');
        const copy = el('button', '复制 BibTeX');
        copy.addEventListener('click', async () => {
          try {
            await navigator.clipboard.writeText(data.citation.bibtex);
            notice('BibTeX 已复制。');
          } catch {
            notice('复制功能暂不可用，可选中下方文本或下载引用。');
          }
        });
        content.append(copy, el('pre', data.citation.bibtex));
        content.append(downloadLink('下载这篇文献的 .bib 文件', '/api/citations?ids=' + id));
      },
      '全文版本': () => {
        if (!data.versions.length) { paragraph(content, '', '当前保存了题录与摘要。阅读全文后会保存对应的文章文件、版本和阅读范围。'); return; }
        for (const item of data.versions) {
          const kind      = versionKinds[item.version_kind] || item.version_kind;
          const preferred = item.id === data.preferred_version_id ? ' · 当前优先版本' : '';
          paragraph(content, `${kind} · ${item.format.toUpperCase()}${preferred}`, `保存时间：${item.retrieved_at || '未记录'}`);
          const actions = el('div', null, 'source-links');
          actions.append(downloadLink('下载文章文件', `/api/artifact?version=${item.id}&kind=article`));
          if (item.text_path) actions.append(downloadLink('下载提取文本', `/api/artifact?version=${item.id}&kind=text`));
          content.append(actions);
          const reading = item.digest?.digest?.reading;
          if (reading) {
            lines(content, '章节摘要', reading.sections.map(section => [section.heading, section.gist].filter(Boolean).join(' — ')));
            if (reading.status === 'targeted') lines(content, '尚未阅读的章节', reading.unread_sections);
            paragraph(content, '视觉阅读页码', reading.visual_page_ranges?.join(', '));
            paragraph(content, '阅读说明', reading.notes);
          }
          paragraph(content, '内容指纹', item.content_sha256);
        }
      }
    };

    // Tab buttons: click selects, arrow keys move between tabs, Home and End jump to the ends
    let initializing = true;  // the opening tab is selected without touching the URL; syncLocation at the end records it
    Object.entries(views).forEach(([label, render], index) => {
      const button = el('button', label);
      button.id    = 'reader-tab-' + index;
      button.setAttribute('role', 'tab');
      button.setAttribute('aria-controls', 'detail-panel');
      button.addEventListener('click', () => {
        tabs.querySelectorAll('button').forEach(node => {
          const active = node === button;
          node.classList.toggle('active', active);
          node.setAttribute('aria-selected', active);
          node.tabIndex = active ? 0 : -1;
        });
        content.setAttribute('aria-labelledby', button.id);
        content.replaceChildren();
        render();
        state.detailTab = index;
        if (!initializing) syncLocation('replace');
      });
      button.addEventListener('keydown', event => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
        event.preventDefault();
        const buttons = [...tabs.children];
        const step    = event.key === 'ArrowRight' ? 1 : -1;
        const next    = event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : (index + step + buttons.length) % buttons.length;
        buttons[next].click();
        buttons[next].focus();
      });
      tabs.append(button);
    });
    reader.append(tabs, content);
    (tabs.children[detailTab] || tabs.firstElementChild).click();
    initializing     = false;
    reader.scrollTop = 0;
    $('.layout').classList.add('reading-open');
    if (window.innerWidth <= overlayWidth) reader.focus();
    syncLocation(historyMode);
  } catch (error) { notice(error.message); }
}

// 7. Sidebar and library statistics

// Render topic tree nodes into parent, recursively, and record each topic's description for the list heading
//   A node with children gets an expand toggle; its open state is kept in state.expanded
function folderNodes(nodes, parent) {
  for (const item of nodes) {
    collectionDescriptions.set(item.path, item.description);
    const row                 = el('div', null, 'folder-row');
    const button              = el('button', null, 'nav-button');
    button.dataset.collection = item.path;
    const label               = el('span', null, 'folder-label');
    label.append(el('span', item.name), el('span', item.count, 'folder-count'));
    button.append(label);
    button.addEventListener('click', () => navigateTopic(item.path));
    parent.append(row);
    if (item.children.length) {
      const toggle = el('button', '›', 'folder-toggle');
      const child  = el('div', null, 'folder-children');
      child.hidden = !state.expanded.has(item.path);
      toggle.setAttribute('aria-label', '展开或收起：' + item.name);
      toggle.setAttribute('aria-expanded', !child.hidden);
      toggle.addEventListener('click', () => {
        child.hidden = !child.hidden;
        toggle.setAttribute('aria-expanded', !child.hidden);
        child.hidden ? state.expanded.delete(item.path) : state.expanded.add(item.path);
      });
      row.append(toggle, button);
      folderNodes(item.children, child);
      parent.append(child);
    } else {
      row.append(el('span', null, 'folder-spacer'), button);
    }
  }
}

// Reload the statistics, role counts, and topic tree, then the list; historyMode goes to loadList
//   A library directory different from the last load clears the selection and closes the reader
async function refresh({historyMode = 'replace'} = {}) {
  try {
    const [stats, tree] = await Promise.all([api('/api/stats'), api('/api/collections')]);
    const details       = [
      `${stats.counts.papers} 篇文献 · ${stats.counts.versions} 个全文版本`,
      `${stats.counts.complete_digests} 份全文总结 · ${stats.counts.citations} 份已缓存引用`,
      '',
      '存储位置',
      stats.library_dir,
      '',
      '浏览方式：只读',
    ];
    $('#stats').textContent               = `${stats.counts.papers} 篇文献 · ${stats.counts.complete_digests} 份全文总结`;
    $('#all-count').textContent           = stats.counts.papers;
    $('#uncategorized-count').textContent = stats.uncategorized;
    $('#library-info').title              = stats.library_dir;
    $('#library-details').textContent     = details.join('\n');
    if (state.libraryDir && state.libraryDir !== stats.library_dir) {
      state.selected.clear();
      closeReader();
    }
    state.libraryDir = stats.library_dir;
    document.querySelectorAll('[data-role]').forEach(button => { button.querySelector('.nav-count').textContent = stats.roles[button.dataset.role] || 0; });

    // Topic tree: top-level topics with the most papers first, children in path order
    const topics = [...tree.collections].sort((a, b) => b.count - a.count || a.name.localeCompare(b.name, 'zh-CN'));
    $('#collections').replaceChildren();
    collectionDescriptions.clear();
    folderNodes(topics, $('#collections'));
    if (!tree.count) $('#collections').append(el('p', '分类会随文献整理逐步建立。', 'muted'));
    await loadList({historyMode});
  } catch {
    $('#stats').textContent         = '文献库读取失败';
    $('#list-feedback').textContent = '文献库连接失败。请确认本地服务已启动，再点击刷新。';
    $('#list-feedback').hidden      = false;
    $('#export-view').disabled      = true;
  }
}

// 8. Restoring the view from the URL

// Rebuild the view from the URL on page load and on back/forward; invalid values fall back to their defaults
//   A newer restore or a user navigation during the load stops this one before it opens the paper
async function restoreLocation() {
  const restore = ++restoreRequest;
  const params  = new URLSearchParams(location.search);
  closeNavigation();
  closeReader({cancelRestore: false});

  // Filters, page, and year range
  for (const key of ['query', 'collection', 'tag']) state[key] = params.get(key) || '';
  state.role          = Object.hasOwn(roles, params.get('role')) ? params.get('role') : '';
  state.uncategorized = params.get('uncategorized') === '1';
  state.offset        = /^\d{1,8}$/.test(params.get('offset') || '') ? Number(params.get('offset')) : 0;
  $('#query').value   = state.query;
  for (const [id, fallback] of [['scope', 'all'], ['status', ''], ['sort', 'year-desc']]) {
    const select = $('#' + id);
    const value  = params.get(id);
    select.value = [...select.options].some(option => option.value === value) ? value : fallback;
  }
  for (const [key, id, param] of [['yearFrom', 'year-from', 'year_from'], ['yearTo', 'year-to', 'year_to']]) {
    const value       = params.get(param) || '';
    state[key]        = /^[1-9]\d{0,3}$/.test(value) ? value : '';
    $('#' + id).value = state[key];
  }
  const error = yearError();
  yearFeedback(error);
  if (error) {
    state.yearFrom         = '';
    state.yearTo           = '';
    $('.year-filter').open = true;
  }

  // Expand the ancestors of the selected topic
  const pieces = state.collection.split('/');
  for (let i = 1; i < pieces.length; i++) state.expanded.add(pieces.slice(0, i).join('/'));

  // Load the sidebar and list, then reopen the paper named in the hash on the tab named by view (0-3)
  const paper     = location.hash.match(/^#paper=(\d+)$/);
  const detailTab = /^[0-3]$/.test(params.get('view') || '') ? Number(params.get('view')) : 0;
  await refresh({historyMode: null});
  if (restore !== restoreRequest) return;
  if (paper) await openPaper(Number(paper[1]), {historyMode: 'replace', detailTab});
  else syncLocation('replace');
}

// 9. Event bindings and start-up

// Sidebar: one toggle button per writing role, then the fixed filters and the topic tree controls
for (const [value, label] of Object.entries(roles)) {
  const button        = el('button', null, 'nav-button');
  button.dataset.role = value;
  button.append(el('span', label), el('span', '', 'nav-count'));
  button.addEventListener('click', () => {
    state.role = state.role === value ? '' : value;
    showFirstPage();
  });
  $('#roles').append(button);
}
$('#all').addEventListener('click', resetFilters);
$('#uncategorized').addEventListener('click', () => {
  state.collection    = '';
  state.role          = '';
  state.tag           = '';
  state.uncategorized = true;
  showFirstPage();
});
$('#collapse-tree').addEventListener('click', () => {
  state.expanded.clear();
  document.querySelectorAll('.folder-children').forEach(child => { child.hidden = true; });
  document.querySelectorAll('.folder-toggle').forEach(button => button.setAttribute('aria-expanded', 'false'));
});

// Search form, filter menus, and year range; the reading-level menu lists the levels after its "all" option
for (const [value, label] of Object.entries(levels)) $('#status').append(new Option(label, value));
$('#search-form').addEventListener('submit', event => {
  event.preventDefault();
  if (!applyYears()) return;
  state.query = $('#query').value.trim();
  showFirstPage();
});
for (const selector of ['#scope', '#status', '#sort']) $(selector).addEventListener('change', showFirstPage);
for (const selector of ['#year-from', '#year-to']) $(selector).addEventListener('input', () => yearFeedback(yearError()));
$('#apply-years').addEventListener('click', () => { if (applyYears()) showFirstPage(); });
$('#clear-years').addEventListener('click', () => {
  clearYears();
  state.offset = 0;
  loadList();
});

// Paging, refresh, selection, and export
$('#previous').addEventListener('click', () => {
  state.offset = Math.max(0, state.offset - pageSize);
  loadList();
  $('#workspace').scrollTop = 0;
});
$('#next').addEventListener('click', () => {
  state.offset += pageSize;
  loadList();
  $('#workspace').scrollTop = 0;
});
$('#refresh').addEventListener('click', () => refresh());
$('#export').addEventListener('click', () => window.location.assign('/api/citations?ids=' + [...state.selected].join(',')));
$('#export-view').addEventListener('click', () => {
  const params = browseParams();
  params.set('view', 'filtered');
  window.location.assign('/api/citations?' + params);
});
$('#select-page').addEventListener('change', event => {
  for (const id of state.page) event.target.checked ? state.selected.add(id) : state.selected.delete(id);
  updateExport();
});
$('#clear-selection').addEventListener('click', () => {
  state.selected.clear();
  updateExport();
});

// Navigation drawer and library dialog
$('#navigation-toggle').addEventListener('click', () => {
  closeReader();
  syncLocation();
  const open                = document.body.classList.toggle('nav-open');
  $('#nav-backdrop').hidden = !open;
  $('#navigation-toggle').setAttribute('aria-expanded', open);
});
$('#nav-backdrop').addEventListener('click', closeNavigation);
$('#library-info').addEventListener('click', () => $('#library-dialog').showModal());
$('#close-library-dialog').addEventListener('click', () => $('#library-dialog').close());

// Keyboard: / outside a form field goes to the search box; Escape closes the year panel, or else the drawer and the reader
document.addEventListener('keydown', event => {
  if ($('#library-dialog').open) return;
  const typing = ['INPUT', 'TEXTAREA', 'SELECT'].includes(event.target.tagName);
  if (event.key === '/' && !event.ctrlKey && !event.metaKey && !typing) {
    event.preventDefault();
    returnToSearch();
  }
  if (event.key === 'Escape') {
    if ($('.year-filter').open) {
      $('.year-filter').open = false;
      $('.year-filter summary').focus();
    } else {
      returnToSearch();
    }
  }
});
window.addEventListener('popstate', restoreLocation);
restoreLocation();
