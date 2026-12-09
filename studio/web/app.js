'use strict';

const ACTIVE_STATUSES = new Set(['queued', 'cleaning', 'directing', 'reviewing', 'casting', 'rendering', 'packaging']);
const STATUS_LABELS = {
  queued: '排队中',
  cleaning: '精洗文本',
  directing: '生成剧本',
  reviewing: '二次审校',
  casting: '画像选角',
  rendering: '逐章合成',
  packaging: '封装导出',
  completed: '已完成',
  failed: '制作失败',
  cancelled: '已取消'
};
const MODE_LABELS = {
  multi_role: '多角色广播剧',
  single_narrator: '单人说书'
};
const STEP_LABELS = ['精洗文本', '剧本与审校', '画像选角', '逐章合成', '封装导出'];
const STAGE_STEPS = {
  queued: -1,
  cleaning: 0,
  directing: 1,
  reviewing: 1,
  casting: 2,
  rendering: 3,
  packaging: 4,
  completed: 5
};
const WARM_HUES = [18, 24, 30, 36, 12, 42];
const REDUCED_MOTION = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

const state = {
  health: null,
  healthLoading: false,
  voices: [],
  voicesLoaded: false,
  voicesLoading: false,
  voicesError: null,
  voicesFilter: 'all',
  settings: null,
  pi: null,
  settingsSeq: 0,
  book: null,
  selection: new Set(),
  mode: 'multi_role',
  starting: false,
  uploadBusy: false,
  exportTouched: false,
  jobs: [],
  jobsLoading: false,
  jobsError: null,
  currentJobId: null,
  renderedJobId: null,
  job: null,
  pollTimer: null,
  boostUntil: 0,
  jobFetchSeq: 0,
  chapterEls: new Map(),
  castSig: '',
  deliverySig: '',
  logText: '',
  audioVersion: 0,
  playing: null,
  voiceDuration: null,
  cancelResetTimer: 0,
  view: 'make'
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

document.addEventListener('DOMContentLoaded', init);

function init() {
  wireStaticEvents();
  loadHealth();
  loadJobs({ quiet: true });
  loadVoices({ quiet: true });
  loadDefaultSettings();
  initFromHash();
  setInterval(() => {
    if (!document.hidden) loadHealth();
  }, 30000);
}

function wireStaticEvents() {
  $('#tab-make').addEventListener('click', () => setView('make'));
  $('#tab-job').addEventListener('click', () => setView('job'));
  $('.tabs').addEventListener('keydown', onTabKeydown);
  $('#brand-home').addEventListener('click', (event) => {
    event.preventDefault();
    setView('make');
  });

  $('#voices-open').addEventListener('click', openVoices);
  $('#settings-open').addEventListener('click', openSettings);
  $('#jobs-refresh').addEventListener('click', () => loadJobs({ quiet: false }));

  const fileInput = $('#file-input');
  fileInput.addEventListener('change', (event) => {
    const file = event.target.files && event.target.files[0];
    if (file) handleFile(file);
  });

  const zone = $('#upload-zone');
  zone.addEventListener('click', () => {
    if (!state.uploadBusy) fileInput.click();
  });
  zone.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    event.preventDefault();
    if (!state.uploadBusy) fileInput.click();
  });
  ['dragenter', 'dragover'].forEach((name) => {
    zone.addEventListener(name, (event) => {
      event.preventDefault();
      if (!state.uploadBusy) zone.classList.add('is-drag');
    });
  });
  ['dragleave', 'dragend'].forEach((name) => {
    zone.addEventListener(name, () => zone.classList.remove('is-drag'));
  });
  zone.addEventListener('drop', (event) => {
    event.preventDefault();
    zone.classList.remove('is-drag');
    if (state.uploadBusy) return;
    const file = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
    if (file) handleFile(file);
  });
  document.addEventListener('dragover', (event) => event.preventDefault());
  document.addEventListener('drop', (event) => {
    if (!zone.contains(event.target)) event.preventDefault();
  });

  $('#book-replace').addEventListener('click', () => fileInput.click());
  $('#chapter-list').addEventListener('change', onChapterChange);
  $$('[data-preset]').forEach((button) => {
    button.addEventListener('click', () => applyPreset(button.dataset.preset));
  });
  $('#mode-grid').addEventListener('change', (event) => {
    if (event.target.name !== 'mode') return;
    state.mode = event.target.value === 'single_narrator' ? 'single_narrator' : 'multi_role';
    syncModeCards();
    syncCta();
  });
  $('#narrator-select').addEventListener('change', syncCta);
  $('#export-abs').addEventListener('change', () => {
    state.exportTouched = true;
    syncCta();
  });
  $('#start-job').addEventListener('click', startJob);

  $('#job-list').addEventListener('click', (event) => {
    const item = event.target.closest('[data-job-id]');
    if (item) loadJob(item.dataset.jobId);
  });

  $('#voice-file').addEventListener('change', onVoiceFileChange);
  $('#voice-upload-form').addEventListener('submit', onVoiceUpload);

  $('#settings-body').addEventListener('click', (event) => {
    if (event.target.closest('[data-settings-retry]')) loadSettingsForDialog();
  });
  $('#settings-body').addEventListener('change', (event) => {
    if (event.target.name !== 'settings-mode') return;
    const form = event.target.closest('#settings-form');
    if (form) syncSettingsMode(form);
  });
  $('#settings-body').addEventListener('submit', onSettingsSubmit);

  document.addEventListener('click', onDocumentClick);
  document.addEventListener('change', onDocumentChange);
  document.addEventListener('toggle', onDetailsToggle, true);

  $$('dialog').forEach((dialog) => {
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog) dialog.close();
    });
    dialog.addEventListener('close', () => stopClip());
  });

  window.addEventListener('hashchange', onHashChange);
}

function onTabKeydown(event) {
  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
  event.preventDefault();
  const next = state.view === 'make' ? 'job' : 'make';
  setView(next);
  $('#' + (next === 'make' ? 'tab-make' : 'tab-job')).focus();
}

function onHashChange() {
  const match = /^#job=(.+)$/.exec(location.hash || '');
  if (match) {
    let jobId = match[1];
    try {
      jobId = decodeURIComponent(jobId);
    } catch (error) {
      return;
    }
    if (jobId !== state.currentJobId) loadJob(jobId);
    return;
  }
  if (!$('#view-job').hidden) setView('make');
}

function initFromHash() {
  const match = /^#job=(.+)$/.exec(location.hash || '');
  if (!match) {
    setView('make', { scroll: false });
    return;
  }
  let jobId = match[1];
  try {
    jobId = decodeURIComponent(jobId);
  } catch (error) {
    setView('make', { scroll: false });
    return;
  }
  loadJob(jobId, { scroll: false });
}

function setView(view, options = {}) {
  const next = view === 'job' ? 'job' : 'make';
  const make = next === 'make';
  state.view = next;
  $('#tab-make').setAttribute('aria-selected', String(make));
  $('#tab-job').setAttribute('aria-selected', String(!make));
  $('#tab-make').tabIndex = make ? 0 : -1;
  $('#tab-job').tabIndex = make ? -1 : 0;
  $('#view-make').hidden = !make;
  $('#view-job').hidden = make;
  if (make) {
    history.replaceState(null, '', '#make');
  } else {
    $('#job-empty').hidden = Boolean(state.currentJobId);
    history.replaceState(null, '', state.currentJobId ? '#job=' + encodeURIComponent(state.currentJobId) : '#jobs');
  }
  if (options.scroll !== false) {
    window.scrollTo({ top: 0, behavior: REDUCED_MOTION ? 'auto' : 'smooth' });
  }
}

function esc(value) {
  return String(value == null ? '' : value).replace(/[&<>"']/g, (character) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;'
  })[character]);
}

function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

function pad2(value) {
  return String(Number(value) || 0).padStart(2, '0');
}

function formatChars(value) {
  const chars = Math.max(0, Number(value) || 0);
  if (chars >= 10000) {
    const wan = chars / 10000;
    return `${wan >= 100 ? Math.round(wan) : Number(wan.toFixed(1))} 万字`;
  }
  return `${chars.toLocaleString('zh-CN')} 字`;
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  return hours ? `${hours}:${pad2(minutes)}:${pad2(secs)}` : `${minutes}:${pad2(secs)}`;
}

function formatBytes(bytes) {
  const value = Number(bytes) || 0;
  if (value >= 1024 * 1024) return `${Number((value / 1024 / 1024).toFixed(1))} MB`;
  if (value >= 1024) return `${Math.round(value / 1024)} KB`;
  return `${value} B`;
}

function safeFilename(value) {
  const cleaned = String(value || 'audiobook')
    .replace(/[\\/:*?"<>|\r\n]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
  return cleaned.slice(0, 80) || 'audiobook';
}

function hashString(value) {
  let hash = 0;
  const text = String(value || '');
  for (let index = 0; index < text.length; index += 1) {
    hash = (hash * 31 + text.charCodeAt(index)) >>> 0;
  }
  return hash;
}

function hueFor(value) {
  return WARM_HUES[hashString(value) % WARM_HUES.length];
}

function shortId(value) {
  const text = String(value || '');
  if (text.length <= 10) return text;
  return `${text.slice(0, 8)}…`;
}

function genderLabel(value) {
  const labels = { male: '男声', female: '女声', other: '其他' };
  return labels[String(value || '').toLowerCase()] || (value ? String(value) : '');
}

function ageLabel(value) {
  const labels = { child: '童声', young: '青年', middle: '中年', older: '年长', senior: '年长' };
  return labels[String(value || '').toLowerCase()] || (value ? String(value) : '');
}

function energyLabel(value) {
  const labels = { steady: '稳重', lively: '活泼', calm: '平静', warm: '温润', deep: '低沉', bright: '明亮' };
  return labels[String(value || '').toLowerCase()] || (value ? String(value) : '');
}

function modeLabel(value) {
  return MODE_LABELS[value] || '制作模式';
}

function statusLabel(value) {
  return STATUS_LABELS[value] || '准备中';
}

function speakerName(unit) {
  if (unit && unit.role_name) return unit.role_name;
  if (unit && unit.speaker === 'narrator') return '旁白';
  return (unit && unit.speaker) || '未知';
}

function versionedUrl(url) {
  if (!url) return '';
  if (!state.audioVersion) return url;
  return `${url}${url.includes('?') ? '&' : '?'}_r=${state.audioVersion}`;
}

async function parseError(response) {
  let message = `请求失败（HTTP ${response.status}）`;
  try {
    const data = await response.json();
    const detail = data && (data.detail != null ? data.detail : (data.error != null ? data.error : data.message));
    if (typeof detail === 'string') {
      message = detail;
    } else if (Array.isArray(detail)) {
      message = detail.map((item) => {
        if (typeof item === 'string') return item;
        if (item && item.msg) return item.msg;
        return JSON.stringify(item);
      }).join('；');
    } else if (detail) {
      message = JSON.stringify(detail);
    }
  } catch (error) {
    try {
      const text = await response.text();
      if (text) message = text.slice(0, 240);
    } catch (ignored) {
      // Keep the HTTP fallback.
    }
  }
  return message;
}

async function requestJSON(path, options = {}) {
  const request = {
    method: options.method || 'GET',
    headers: { Accept: 'application/json' }
  };
  if (options.body !== undefined) {
    request.headers['Content-Type'] = 'application/json';
    request.body = JSON.stringify(options.body);
  }
  const response = await fetch(path, request);
  if (!response.ok) throw new Error(await parseError(response));
  if (response.status === 204) return null;
  const contentType = response.headers.get('content-type') || '';
  return contentType.includes('application/json') ? response.json() : null;
}

function toast(message, kind = 'info') {
  const region = $('#toast-region');
  if (!region || !message) return;
  const item = document.createElement('div');
  item.className = 'toast';
  item.dataset.kind = kind;
  item.textContent = message;
  region.appendChild(item);
  while (region.children.length > 3) region.firstElementChild.remove();
  setTimeout(() => {
    item.classList.add('is-leaving');
    setTimeout(() => item.remove(), 220);
  }, 4300);
}

function setButtonBusy(button, label) {
  if (!button) return;
  if (!button.dataset.originalHtml) button.dataset.originalHtml = button.innerHTML;
  button.disabled = true;
  button.innerHTML = `<span class="spinner spinner-sm" aria-hidden="true"></span><span>${esc(label)}</span>`;
}

function restoreButton(button) {
  if (!button) return;
  button.disabled = false;
  if (button.dataset.originalHtml) {
    button.innerHTML = button.dataset.originalHtml;
    delete button.dataset.originalHtml;
  }
}

function showFormAlert(form, message) {
  const alertBox = form.querySelector('[data-form-alert]');
  if (!alertBox) {
    toast(message, 'error');
    return;
  }
  alertBox.textContent = message;
  alertBox.hidden = false;
  alertBox.scrollIntoView({ block: 'nearest', behavior: REDUCED_MOTION ? 'auto' : 'smooth' });
}

function clearFormAlert(form) {
  const alertBox = form.querySelector('[data-form-alert]');
  if (alertBox) {
    alertBox.hidden = true;
    alertBox.textContent = '';
  }
}

function stopClip(targetAudio) {
  const playing = state.playing;
  if (!playing) return;
  if (targetAudio && playing.audio !== targetAudio) return;
  clearTimeout(playing.timer);
  try {
    playing.audio.pause();
  } catch (error) {
    // The clip may already be detached by the browser.
  }
  state.playing = null;
  const button = playing.btn;
  if (button) {
    button.classList.remove('is-playing');
    button.removeAttribute('aria-pressed');
    if (button.dataset.idleLabel) button.textContent = button.dataset.idleLabel;
  }
}

function playClip(button, url, options = {}) {
  if (!url) return;
  if (state.playing && state.playing.btn === button) {
    stopClip();
    return;
  }
  stopClip();
  const audio = new Audio(url);
  const idleLabel = button ? button.textContent : '';
  if (button) {
    button.dataset.idleLabel = idleLabel;
    button.classList.add('is-playing');
    button.setAttribute('aria-pressed', 'true');
    button.textContent = options.limitSeconds ? '停止试听' : '■';
  }
  const playing = { audio, btn: button, timer: 0 };
  state.playing = playing;
  audio.addEventListener('ended', () => stopClip(audio), { once: true });
  audio.addEventListener('error', () => {
    stopClip(audio);
    toast('音频加载失败，请稍后再试。', 'error');
  }, { once: true });
  const promise = audio.play();
  if (promise && typeof promise.catch === 'function') {
    promise.catch(() => {
      stopClip(audio);
      toast('浏览器拦截了播放，请再点一次。', 'error');
    });
  }
  if (options.limitSeconds) {
    playing.timer = setTimeout(() => stopClip(audio), options.limitSeconds * 1000);
  }
}

async function loadHealth() {
  if (state.healthLoading) return;
  state.healthLoading = true;
  try {
    const health = await requestJSON('/api/health');
    state.health = health;
    applyTtsStatus(health.docker_tts);
    applyAbsStatus(health);
    if (state.job) {
      state.deliverySig = '';
      syncDelivery(state.job);
    }
  } catch (error) {
    applyTtsStatus(null);
    const link = $('#abs-link');
    if (link) {
      link.dataset.state = 'error';
      link.title = `无法读取服务状态：${error.message}`;
    }
  } finally {
    state.healthLoading = false;
  }
}

function applyTtsStatus(online) {
  const pill = $('#tts-status');
  if (!pill) return;
  const label = pill.querySelector('.status-label');
  if (online === true) {
    pill.dataset.state = 'online';
    label.textContent = 'TTS 引擎在线';
    pill.title = 'Docker TTS 引擎可用';
  } else if (online === false) {
    pill.dataset.state = 'offline';
    label.textContent = 'TTS 引擎未就绪';
    pill.title = 'Docker TTS 引擎没有响应，请先启动渲染服务';
  } else {
    pill.dataset.state = 'error';
    label.textContent = 'TTS 状态未连接';
    pill.title = '无法读取 /api/health';
  }
}

function applyAbsStatus(health) {
  const link = $('#abs-link');
  if (!link) return;
  if (health.audiobookshelf_url) link.href = health.audiobookshelf_url;
  if (health.audiobookshelf_up) {
    link.dataset.state = 'online';
    link.title = `Audiobookshelf 在线 · ${link.href}`;
  } else {
    link.dataset.state = 'offline';
    link.title = `Audiobookshelf 未响应 · ${link.href}`;
  }
}

async function loadDefaultSettings() {
  try {
    const data = await requestJSON('/api/settings');
    state.settings = data.settings || {};
    state.pi = data.pi_discovered || null;
    if (!state.exportTouched) {
      $('#export-abs').checked = state.settings.export_to_audiobookshelf !== false;
      syncCta();
    }
  } catch (error) {
    // The settings dialog surfaces this error when opened; the home screen stays usable.
  }
}

function setUploadBusy(busy) {
  state.uploadBusy = busy;
  const zone = $('#upload-zone');
  zone.classList.toggle('is-busy', busy);
  zone.setAttribute('aria-busy', String(busy));
  syncCta();
}

function showUploadError(message) {
  const box = $('#upload-status');
  if (!box) return;
  box.textContent = message;
  box.hidden = false;
}

function hideUploadError() {
  const box = $('#upload-status');
  if (!box) return;
  box.hidden = true;
  box.textContent = '';
}

async function handleFile(file) {
  if (state.uploadBusy) return;
  const extension = String(file.name || '').toLowerCase().match(/\.(epub|md|txt)$/);
  if (!extension) {
    showUploadError('只支持 .epub / .md / .txt 文件，请换一个书稿。');
    toast('文件格式不支持，请上传 .epub / .md / .txt。', 'error');
    $('#file-input').value = '';
    return;
  }
  if (file.size > 200 * 1024 * 1024) {
    showUploadError('文件超过 200 MB，建议先在本地压缩或拆分后再上传。');
    $('#file-input').value = '';
    return;
  }
  hideUploadError();
  setUploadBusy(true);
  const form = new FormData();
  form.append('file', file);
  try {
    const response = await fetch('/api/books/upload', { method: 'POST', body: form });
    if (!response.ok) throw new Error(await parseError(response));
    const data = await response.json();
    const book = data && data.book;
    if (!book || !book.book_id) throw new Error('服务器没有返回可用的书稿信息。');
    applyBook(book);
    const chapters = Array.isArray(book.chapters) ? book.chapters : [];
    toast(`《${book.title || '书稿'}》解析完成，共 ${chapters.length} 章`, 'success');
  } catch (error) {
    showUploadError(`上传失败：${error.message}`);
    toast(`上传失败：${error.message}`, 'error');
  } finally {
    setUploadBusy(false);
    $('#file-input').value = '';
  }
}

function applyBook(book) {
  const chapters = Array.isArray(book.chapters) ? book.chapters : [];
  state.book = book;
  state.selection = new Set(chapters
    .filter((chapter) => !chapter.is_front_matter && chapter.selected_default !== false)
    .map((chapter) => chapter.id));
  state.audioVersion = 0;
  $('#book-panel').hidden = false;
  renderBookHeader();
  renderChapters();
  syncModeCards();
  syncCta();
  setView('make', { scroll: false });
  requestAnimationFrame(() => {
    $('#book-panel').scrollIntoView({ behavior: REDUCED_MOTION ? 'auto' : 'smooth', block: 'start' });
  });
}

function renderBookHeader() {
  const book = state.book;
  if (!book) return;
  const chapters = Array.isArray(book.chapters) ? book.chapters : [];
  const title = book.title || '未命名书稿';
  const chars = Number(book.total_chars) || chapters.reduce((total, chapter) => total + (Number(chapter.char_count) || 0), 0);
  $('#book-title').textContent = title;
  $('#book-byline').textContent = book.author ? `作者 · ${book.author}` : '作者未署名';
  $('#book-stats').textContent = `共 ${chapters.length} 章 · 全文 ${formatChars(chars)}`;
  $('#book-cover-char').textContent = Array.from(title.replace(/\s/g, ''))[0] || '书';
  $('#book-cover').style.setProperty('--cover-hue', hueFor(title));
}

function renderChapters() {
  const list = $('#chapter-list');
  const chapters = Array.isArray(state.book && state.book.chapters) ? state.book.chapters : [];
  if (!chapters.length) {
    list.innerHTML = '<p class="muted" style="padding:12px 10px;margin:0">没有识别到章节，请换一个文件再试。</p>';
    syncChapterSummary();
    return;
  }
  const fragment = document.createDocumentFragment();
  let lastPart = null;
  chapters.forEach((chapter) => {
    if (chapter.part && chapter.part !== lastPart) {
      const label = document.createElement('div');
      label.className = 'chapter-group-label';
      label.textContent = chapter.part;
      fragment.appendChild(label);
      lastPart = chapter.part;
    }
    const checked = state.selection.has(chapter.id);
    const row = document.createElement('label');
    row.className = 'chapter-row' + (checked ? ' is-selected' : '');
    row.dataset.chapterId = chapter.id;
    row.innerHTML = `
      <input type="checkbox" value="${esc(chapter.id)}" ${checked ? 'checked' : ''} aria-label="${esc(chapter.title || '未命名章节')}">
      <span class="chapter-order">${esc(pad2(chapter.index))}</span>
      <span class="chapter-name"><span>${esc(chapter.title || '未命名章节')}</span>${chapter.is_front_matter ? '<span class="tag">前置</span>' : ''}</span>
      <span class="chapter-chars">${esc(formatChars(chapter.char_count))}</span>`;
    fragment.appendChild(row);
  });
  list.innerHTML = '';
  list.appendChild(fragment);
  syncChapterSummary();
}

function syncChapterSummary() {
  if (!state.book) return;
  const chapters = Array.isArray(state.book.chapters) ? state.book.chapters : [];
  const selected = chapters.filter((chapter) => state.selection.has(chapter.id));
  const selectedChars = selected.reduce((total, chapter) => total + (Number(chapter.char_count) || 0), 0);
  const summary = $('#chapter-summary');
  if (summary) summary.textContent = `已选 ${selected.length} / ${chapters.length} 章 · 约 ${formatChars(selectedChars)}`;
  const stats = $('#book-stats');
  if (stats) {
    const totalChars = Number(state.book.total_chars) || chapters.reduce((total, chapter) => total + (Number(chapter.char_count) || 0), 0);
    stats.textContent = `共 ${chapters.length} 章 · 全文 ${formatChars(totalChars)}`;
  }
}

function onChapterChange(event) {
  const input = event.target.closest('input[type="checkbox"]');
  if (!input) return;
  const row = input.closest('.chapter-row');
  if (!row) return;
  if (input.checked) state.selection.add(row.dataset.chapterId);
  else state.selection.delete(row.dataset.chapterId);
  row.classList.toggle('is-selected', input.checked);
  syncChapterSummary();
  syncCta();
}

function applyPreset(preset) {
  if (!state.book) return;
  const chapters = Array.isArray(state.book.chapters) ? state.book.chapters : [];
  const narrative = chapters.filter((chapter) => !chapter.is_front_matter);
  const pool = narrative.length ? narrative : chapters;
  let picked = [];
  if (preset === 'first') picked = pool.slice(0, 1);
  else if (preset === 'first3') picked = pool.slice(0, 3);
  else if (preset === 'all') picked = pool;
  state.selection = new Set(picked.map((chapter) => chapter.id));
  $$('#chapter-list .chapter-row').forEach((row) => {
    const input = row.querySelector('input[type="checkbox"]');
    if (!input) return;
    input.checked = state.selection.has(input.value);
    row.classList.toggle('is-selected', input.checked);
  });
  syncChapterSummary();
  syncCta();
}

function syncModeCards() {
  $$('.mode-card').forEach((card) => {
    const input = card.querySelector('input[name="mode"]');
    const selected = Boolean(input && input.value === state.mode);
    card.classList.toggle('is-selected', selected);
    if (input) input.checked = selected;
  });
  const label = $('#narrator-label');
  if (label) label.textContent = state.mode === 'multi_role' ? '旁白声线（可选）' : '说书声线（可选）';
}

function syncCta() {
  const button = $('#start-job');
  if (!button) return;
  const chapters = state.book && Array.isArray(state.book.chapters) ? state.book.chapters : [];
  const selected = chapters.filter((chapter) => state.selection.has(chapter.id));
  const kicker = $('#cta-kicker');
  const detail = $('#cta-detail');
  if (!selected.length) {
    button.disabled = true;
    kicker.textContent = chapters.length ? '还没有选择章节' : '等待书稿';
    detail.textContent = chapters.length ? '至少勾选一章，或使用上方的快捷选择。' : '上传书稿后，这里会显示预计章节与字数。';
    return;
  }
  const chars = selected.reduce((total, chapter) => total + (Number(chapter.char_count) || 0), 0);
  button.disabled = state.starting || state.uploadBusy;
  kicker.textContent = `${modeLabel(state.mode)} · ${selected.length} 章`;
  const select = $('#narrator-select');
  const voice = select && select.value ? select.selectedOptions[0].textContent.split(' · ')[0] : '';
  const exportChecked = $('#export-abs') && $('#export-abs').checked;
  const voiceFallback = state.mode === 'single_narrator' ? '说书声线自动匹配' : '旁白自动匹配';
  detail.textContent = `约 ${formatChars(chars)} · ${voice ? `旁白：${voice}` : voiceFallback}${exportChecked ? ' · 完成后自动入库' : ''}`;
}

async function startJob() {
  if (!state.book || state.starting) return;
  const chapters = Array.isArray(state.book.chapters) ? state.book.chapters : [];
  const order = new Map(chapters.map((chapter, index) => [chapter.id, index]));
  const chapterIds = Array.from(state.selection).sort((left, right) => (order.get(left) || 0) - (order.get(right) || 0));
  if (!chapterIds.length) {
    toast('请至少选择一章再开始制作。', 'error');
    return;
  }
  const button = $('#start-job');
  const narratorValue = $('#narrator-select').value;
  const payload = {
    book_id: state.book.book_id,
    chapter_ids: chapterIds,
    mode: state.mode,
    narrator_voice_id: narratorValue || null,
    voice_overrides: null,
    export_abs: Boolean($('#export-abs').checked)
  };
  state.starting = true;
  syncCta();
  setButtonBusy(button, '正在创建任务…');
  try {
    const data = await requestJSON('/api/jobs', { method: 'POST', body: payload });
    const job = data && data.job;
    if (job && job.job_id) {
      toast('任务已开始，正在精洗文本…', 'success');
      await loadJob(job.job_id);
      loadJobs({ quiet: true });
    } else {
      toast('任务已创建，请在书架中打开。', 'info');
      setView('job');
      loadJobs({ quiet: false });
    }
  } catch (error) {
    toast(`创建任务失败：${error.message}`, 'error');
  } finally {
    state.starting = false;
    restoreButton(button);
    syncCta();
  }
}

async function loadJobs(options = {}) {
  if (state.jobsLoading) return;
  state.jobsLoading = true;
  if (!state.jobs.length) renderJobList();
  try {
    const data = await requestJSON('/api/jobs');
    state.jobs = Array.isArray(data.jobs) ? data.jobs : [];
    state.jobsError = null;
  } catch (error) {
    state.jobsError = error.message;
    if (!options.quiet) toast(`书架刷新失败：${error.message}`, 'error');
  } finally {
    state.jobsLoading = false;
    renderJobList();
  }
}

function renderJobList() {
  const list = $('#job-list');
  if (!list) return;
  if (state.jobsLoading && !state.jobs.length) {
    list.innerHTML = Array.from({ length: 3 }).map(() => `
      <div class="skeleton-job">
        <div class="skeleton skeleton-line" style="width:72%"></div>
        <div class="skeleton skeleton-line" style="width:45%;height:7px"></div>
      </div>`).join('');
    return;
  }
  if (state.jobsError && !state.jobs.length) {
    list.innerHTML = `
      <div class="state-card state-error">
        <strong>书架没有加载出来</strong>
        <p>${esc(state.jobsError)}</p>
        <button class="btn btn-small btn-quiet" type="button" data-jobs-retry>重试</button>
      </div>`;
    return;
  }
  if (!state.jobs.length) {
    list.innerHTML = `
      <div class="library-empty">
        <p>书架还空着。</p>
        <p class="muted">上传第一本书，制作任务会出现在这里。</p>
        <button class="btn btn-small btn-quiet" type="button" data-go-make>去上传一本书</button>
      </div>`;
    return;
  }
  const sorted = state.jobs.slice().sort((left, right) => {
    const rank = (job) => ACTIVE_STATUSES.has(job.status) ? 0 : (job.status === 'completed' ? 1 : 2);
    return rank(left) - rank(right);
  });
  list.innerHTML = sorted.map(jobItemHTML).join('');
}

function jobItemHTML(job) {
  const id = job.job_id || job.id || '';
  const status = job.status || 'queued';
  const title = job.title || job.book_title || '未命名任务';
  const progress = job.status === 'completed' ? 100 : clamp(Math.round((Number(job.progress) || 0) * 100), 0, 100);
  const active = id && id === state.currentJobId;
  const stage = ACTIVE_STATUSES.has(status) && job.stage_label ? job.stage_label : statusLabel(status);
  return `
    <button class="job-item${active ? ' is-active' : ''}" type="button" data-job-id="${esc(id)}" aria-current="${active ? 'true' : 'false'}">
      <span class="job-item-title"><span class="status-dot" data-state="${esc(status)}"></span>${esc(title)}</span>
      <span class="job-item-sub"><span class="tag">${esc(modeLabel(job.mode))}</span><span>${esc(stage)}</span></span>
      <span class="mini-progress" aria-hidden="true"><span style="width:${progress}%"></span></span>
    </button>`;
}

async function loadJob(jobId, options = {}) {
  if (!jobId) return;
  stopPolling();
  stopClip();
  state.currentJobId = jobId;
  state.job = null;
  state.renderedJobId = null;
  state.chapterEls = new Map();
  state.castSig = '';
  state.deliverySig = '';
  state.logText = null;
  state.boostUntil = 0;
  state.jobFetchSeq += 1;
  setView('job', { scroll: options.scroll !== false });
  $('#job-empty').hidden = true;
  $('#job-detail').innerHTML = jobLoadingHTML();
  renderJobList();
  const requestId = ++state.jobFetchSeq;
  try {
    const job = await requestJSON(`/api/jobs/${encodeURIComponent(jobId)}`);
    if (requestId !== state.jobFetchSeq || state.currentJobId !== jobId) return;
    state.job = job;
    renderJobShell(job);
    renderJobList();
    if (ACTIVE_STATUSES.has(job.status)) startPolling();
  } catch (error) {
    if (requestId !== state.jobFetchSeq || state.currentJobId !== jobId) return;
    $('#job-detail').innerHTML = `
      <div class="state-card state-error">
        <strong>任务没有加载出来</strong>
        <p>${esc(error.message)}</p>
        <div class="job-error-actions">
          <button class="btn btn-small btn-quiet" type="button" data-retry-job>重试</button>
          <button class="btn btn-small btn-quiet" type="button" data-go-make>回到一键制作</button>
        </div>
      </div>`;
  }
}

function jobLoadingHTML() {
  return `
    <div class="job-view" aria-busy="true">
      <div>
        <div class="skeleton" style="width:84px;height:9px;margin-bottom:12px"></div>
        <div class="skeleton" style="width:min(420px,72%);height:28px;margin-bottom:10px"></div>
        <div class="skeleton" style="width:190px;height:10px"></div>
      </div>
      <div class="card progress-card">
        <div class="skeleton" style="width:100%;height:56px;margin-bottom:18px"></div>
        <div class="skeleton" style="width:100%;height:9px;margin-bottom:12px"></div>
        <div class="skeleton" style="width:44%;height:9px"></div>
      </div>
      <div class="skeleton" style="width:100%;height:150px;border-radius:20px"></div>
      <p class="sr-only">正在加载任务详情</p>
    </div>`;
}

function renderJobShell(job) {
  state.renderedJobId = job.job_id || state.currentJobId;
  state.chapterEls = new Map();
  state.castSig = '';
  state.deliverySig = '';
  state.logText = null;
  const id = job.job_id || state.currentJobId;
  $('#job-detail').innerHTML = `
    <div class="job-view" id="job-view-root">
      <header class="job-head">
        <div class="job-ident">
          <p class="eyebrow">制作任务</p>
          <h2 id="job-title">${esc(job.title || '未命名有声书')}</h2>
          <div class="job-meta" id="job-meta">
            <span class="tag tag-code" title="任务 ID">#${esc(shortId(id))}</span>
            <span class="tag" data-job-mode>${esc(modeLabel(job.mode))}</span>
            <span class="status-badge" id="job-status-badge" data-state="${esc(job.status || 'queued')}">${esc(statusLabel(job.status))}</span>
            <span class="live-note" id="job-live-note" hidden>连接中断，正在重试…</span>
          </div>
        </div>
        <div class="job-head-actions">
          <button class="btn btn-small btn-primary" type="button" id="job-resume" data-job-resume hidden>断点续跑</button>
          <button class="btn btn-small btn-quiet" type="button" id="job-cancel" data-job-cancel hidden>取消任务</button>
        </div>
      </header>
      <section class="card progress-card" aria-labelledby="progress-title">
        <h3 class="sr-only" id="progress-title">制作进度</h3>
        <ol class="stepper" id="job-stepper">
          ${STEP_LABELS.map((label, index) => `<li class="step" data-step="${index}"><span class="step-dot">${index + 1}</span><span class="step-label">${esc(label)}</span></li>`).join('')}
        </ol>
        <div class="progress-row">
          <div class="progress-track" id="job-progress-track" role="progressbar" aria-label="总体制作进度" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0">
            <div class="progress-fill" id="job-progress-bar"></div>
          </div>
          <span class="progress-pct" id="job-progress-pct">0%</span>
        </div>
        <div class="progress-meta">
          <span id="job-stage-label">正在排队…</span>
          <span id="job-chapter-progress"></span>
        </div>
        <div class="job-error" id="job-error-banner" hidden></div>
        <details class="log-panel" id="job-log-panel">
          <summary><span>运行日志</span><span class="log-count" id="job-log-count">0 条</span></summary>
          <pre class="log-body" id="job-log"></pre>
        </details>
      </section>
      <section class="delivery" id="job-delivery" hidden aria-labelledby="delivery-title"></section>
      <section class="job-section" id="job-cast-section" hidden>
        <h3>卡司表 <span class="section-note">点 ▶ 试听 10 秒干声，换声纹只重录这个角色</span></h3>
        <div class="cast-grid" id="job-cast"></div>
      </section>
      <section class="job-section">
        <h3>章节与逐句精修 <span class="section-note" id="job-chapter-note"></span></h3>
        <div class="chapter-stack" id="job-chapters"><p class="muted chapter-empty-note">章节数据准备中…</p></div>
      </section>
    </div>`;
  syncJobView(job);
}

function syncJobView(job) {
  if (!job || !$('#job-view-root')) return;
  const id = job.job_id || state.currentJobId;
  const active = ACTIVE_STATUSES.has(job.status);
  const title = $('#job-title');
  if (title) title.textContent = job.title || '未命名有声书';
  const modeTag = $('[data-job-mode]');
  if (modeTag) modeTag.textContent = modeLabel(job.mode);
  const badge = $('#job-status-badge');
  if (badge) {
    badge.dataset.state = job.status || 'queued';
    badge.textContent = statusLabel(job.status);
  }
  const cancel = $('#job-cancel');
  if (cancel) {
    cancel.hidden = !active;
    if (!active) resetCancelButton(cancel);
  }
  const resume = $('#job-resume');
  if (resume) {
    const resumable = job.status === 'failed' || job.status === 'cancelled';
    resume.hidden = !resumable;
    if (resumable && resume.disabled) {
      resume.disabled = false;
      resume.textContent = '断点续跑';
    }
  }
  const percent = job.status === 'completed'
    ? 100
    : clamp(Math.round((Number(job.progress) || 0) * 100), 0, 100);
  const bar = $('#job-progress-bar');
  const label = $('#job-progress-pct');
  const track = $('#job-progress-track');
  if (bar) bar.style.width = `${percent}%`;
  if (label) label.textContent = `${percent}%`;
  if (track) track.setAttribute('aria-valuenow', String(percent));
  const stage = $('#job-stage-label');
  if (stage) stage.textContent = stageText(job);
  const chapterProgress = $('#job-chapter-progress');
  if (chapterProgress) chapterProgress.textContent = chaptersProgressText(job);
  syncStepper(job);
  syncError(job);
  syncLogs(job);
  syncDelivery(job);
  syncCast(job);
  syncChapters(job);
  const note = $('#job-chapter-note');
  const chapters = Array.isArray(job.chapters) ? job.chapters : [];
  const idle = !ACTIVE_STATUSES.has(job.status);
  if (note) note.textContent = chapters.length ? `${chapters.length} 章 · ${idle ? '逐句可重录' : '渲染完成后可逐句重录'}` : '';
  const live = $('#job-live-note');
  if (live) live.hidden = true;
  if (!job.job_id && id) state.renderedJobId = id;
}

function stageStep(job) {
  if (Object.prototype.hasOwnProperty.call(STAGE_STEPS, job.status)) return STAGE_STEPS[job.status];
  const progress = clamp(Number(job.progress) || 0, 0, 1);
  return clamp(Math.floor(progress * STEP_LABELS.length), 0, STEP_LABELS.length - 1);
}

function syncStepper(job) {
  const completed = job.status === 'completed';
  const failed = job.status === 'failed';
  const cancelled = job.status === 'cancelled';
  const current = completed ? STEP_LABELS.length : stageStep(job);
  $$('#job-stepper .step').forEach((step, index) => {
    step.classList.toggle('is-done', completed || index < current);
    step.classList.toggle('is-active', !completed && !failed && !cancelled && index === current);
    step.classList.toggle('is-error', failed && index === current);
  });
}

function stageText(job) {
  if (job.status === 'completed') return '全部完成，成品已就绪';
  if (job.status === 'failed') return '制作失败，请查看下方错误信息';
  if (job.status === 'cancelled') return '任务已取消';
  return job.stage_label || statusLabel(job.status);
}

function chaptersProgressText(job) {
  const chapters = Array.isArray(job.chapters) ? job.chapters : [];
  if (!chapters.length) return '';
  const done = chapters.filter((chapter) => chapter.status === 'done').length;
  return `章节 ${done} / ${chapters.length} 已完成`;
}

function syncError(job) {
  const banner = $('#job-error-banner');
  if (!banner) return;
  const message = job.error ? String(job.error) : (job.status === 'failed' ? '制作流程中断，请检查模型与 TTS 配置后重试。' : '');
  if (!message) {
    banner.hidden = true;
    banner.innerHTML = '';
    banner.dataset.message = '';
    return;
  }
  if (banner.dataset.message === message) return;
  banner.dataset.message = message;
  banner.innerHTML = `
    <strong>制作没有完成</strong>
    <p>${esc(message)}</p>
    <div class="job-error-actions">
      <button class="btn btn-small btn-primary" type="button" data-job-resume>断点续跑</button>
      <button class="btn btn-small btn-quiet" type="button" data-go-make>重新选书制作</button>
      <button class="btn btn-small btn-quiet" type="button" data-open-settings>检查模型设置</button>
    </div>`;
  banner.hidden = false;
}

function syncLogs(job) {
  const pre = $('#job-log');
  const count = $('#job-log-count');
  if (!pre) return;
  const logs = Array.isArray(job.logs) ? job.logs : [];
  if (count) count.textContent = `${logs.length} 条`;
  const panel = $('#job-log-panel');
  const wasNearBottom = panel && panel.open && (pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40);
  const text = logs.slice(-300).join('\n');
  if (text !== state.logText) {
    state.logText = text;
    pre.textContent = text || '等待日志…';
    if (wasNearBottom) pre.scrollTop = pre.scrollHeight;
  }
}

function syncDelivery(job) {
  const section = $('#job-delivery');
  if (!section) return;
  const show = job.status === 'completed';
  if (!show) {
    section.hidden = true;
    section.innerHTML = '';
    state.deliverySig = '';
    return;
  }
  const outputs = job.outputs || {};
  const absUrl = (state.health && state.health.audiobookshelf_url) || 'http://localhost:13378';
  const signature = JSON.stringify([
    outputs.zip_url,
    outputs.m4b_url,
    outputs.vtt_url,
    outputs.audiobookshelf_exported,
    outputs.audiobookshelf_path,
    absUrl
  ]);
  if (signature === state.deliverySig) {
    section.hidden = false;
    return;
  }
  state.deliverySig = signature;
  section.hidden = false;
  const id = job.job_id || state.currentJobId;
  const zipUrl = outputs.zip_url || `/api/jobs/${encodeURIComponent(id)}/download/chapters.zip`;
  const m4bUrl = outputs.m4b_url || `/api/jobs/${encodeURIComponent(id)}/download/m4b`;
  const vttUrl = outputs.vtt_url || `/api/jobs/${encodeURIComponent(id)}/download/vtt`;
  const baseName = safeFilename(job.title || 'audiobook');
  const exported = outputs.audiobookshelf_exported === true;
  const absDown = state.health && state.health.audiobookshelf_up === false;
  let note = '';
  if (exported) {
    note = `已自动入库：${outputs.audiobookshelf_path || 'Audiobookshelf 媒体库'}。`;
  } else {
    note = '本任务未自动入库，可下载 M4B 后手动放进书库，或在制作前勾选「完成后自动同步」。';
  }
  if (absDown) note += ' Audiobookshelf 当前没有响应，打开链接可能会失败。';
  section.innerHTML = `
    <div class="delivery-head">
      <div>
        <h3 id="delivery-title">成品已就绪 <span class="tag tag-ok">可分享</span></h3>
        <p>分章 MP3 适合社区分享，M4B 适合整本收听，VTT 可做字幕或逐句对照。</p>
      </div>
    </div>
    <div class="delivery-actions">
      <a class="delivery-btn delivery-btn-primary" href="${esc(zipUrl)}" download="${esc(baseName)}-分章MP3.zip">
        <span class="delivery-icon" aria-hidden="true">📦</span>
        <span><strong>打包下载全部分章 MP3</strong><small>社区分享 · 分章成品</small></span>
      </a>
      <a class="delivery-btn" href="${esc(m4bUrl)}" download="${esc(baseName)}.m4b">
        <span class="delivery-icon" aria-hidden="true">🎧</span>
        <span><strong>下载整本 M4B</strong><small>带章节书签 · 适合入库</small></span>
      </a>
      <a class="delivery-btn" href="${esc(vttUrl)}" download="${esc(baseName)}.vtt">
        <span class="delivery-icon" aria-hidden="true">📝</span>
        <span><strong>下载字幕 VTT</strong><small>逐句时间轴 · 可做字幕</small></span>
      </a>
      <a class="delivery-btn" href="${esc(absUrl)}" target="_blank" rel="noopener noreferrer">
        <span class="delivery-icon" aria-hidden="true">📚</span>
        <span><strong>在 Audiobookshelf 打开</strong><small>${exported ? '成品已在媒体库中' : '打开私人听书库'}</small></span>
      </a>
    </div>
    <p class="delivery-note">${esc(note)}</p>`;
}

function syncCast(job) {
  const section = $('#job-cast-section');
  const container = $('#job-cast');
  if (!section || !container) return;
  const cast = Array.isArray(job.cast) ? job.cast : [];
  const show = cast.length > 0 && (job.mode === 'multi_role' || cast.length > 1);
  section.hidden = !show;
  if (!show) {
    state.castSig = '';
    return;
  }
  const idle = !ACTIVE_STATUSES.has(job.status);
  const signature = JSON.stringify([
    idle,
    cast.map((member) => [
      member.speaker_id,
      member.role_name,
      member.voice_id,
      member.voice_name,
      member.gender,
      member.energy,
      member.unit_count
    ])
  ]);
  if (signature === state.castSig) return;
  state.castSig = signature;
  container.innerHTML = cast.map((member) => castCardHTML(member, idle)).join('');
}

function castCardHTML(member, idle) {
  const name = member.role_name || (member.speaker_id === 'narrator' ? '旁白' : member.speaker_id);
  const hue = hueFor(member.speaker_id || name);
  const tags = [genderLabel(member.gender), energyLabel(member.energy)].filter(Boolean);
  const voiceId = member.voice_id || '';
  const voiceName = member.voice_name || voiceId || '未分配';
  const currentInList = state.voices.some((voice) => voice.id === voiceId);
  let options = `<option value=""${voiceId ? '' : ' selected'}>选择声纹…</option>`;
  if (voiceId && !currentInList) {
    options += `<option value="${esc(voiceId)}" selected>${esc(voiceName)}</option>`;
  }
  options += state.voices.map((voice) => {
    const label = `${voice.name || voice.id}${voice.gender ? ` · ${genderLabel(voice.gender)}` : ''}`;
    return `<option value="${esc(voice.id)}"${voice.id === voiceId ? ' selected' : ''}>${esc(label)}</option>`;
  }).join('');
  const rationale = member.rationale || '声纹按角色画像自动匹配，也可以在下方直接换声。';
  return `
    <article class="cast-card" data-speaker-id="${esc(member.speaker_id)}">
      <div class="cast-head">
        <span class="cast-avatar" style="--cast-hue:${hue}" aria-hidden="true">${esc(Array.from(String(name || '角'))[0])}</span>
        <div class="cast-who">
          <p class="cast-name">${esc(name)}</p>
          <div class="cast-tags">${tags.map((tag) => `<span class="tag">${esc(tag)}</span>`).join('')}</div>
        </div>
      </div>
      <p class="cast-rationale">${esc(rationale)}</p>
      <div class="cast-voice">
        <span class="voice-chip">
          <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M12 4a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V7a3 3 0 0 0-3-3ZM6 11a6 6 0 0 0 12 0M12 17v3M9 20h6" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>
          ${esc(voiceName)}
        </span>
        <span>${esc(Number(member.unit_count) || 0)} 句</span>
      </div>
      <div class="cast-actions">
        <button class="btn btn-small btn-quiet" type="button" data-cast-audition="${esc(voiceId)}" ${voiceId ? '' : 'disabled'}>▶ 试听 10 秒</button>
      </div>
      <label class="cast-recast">
        ${idle ? '换声纹（只重录这个角色）' : '换声纹 · 全部章节完成后可用'}
        <select data-recast="${esc(member.speaker_id)}" data-current="${esc(voiceId)}" ${state.voices.length && idle ? '' : 'disabled'}>
          ${options}
        </select>
      </label>
    </article>`;
}

function syncChapters(job) {
  const container = $('#job-chapters');
  if (!container) return;
  const chapters = Array.isArray(job.chapters) ? job.chapters : [];
  if (!chapters.length) {
    if (!state.chapterEls.size) {
      container.innerHTML = '<p class="muted chapter-empty-note">章节数据准备中，任务开始清洗文本后会逐渐出现。</p>';
    }
    return;
  }
  const emptyNote = container.querySelector('.chapter-empty-note');
  if (emptyNote) emptyNote.remove();
  chapters.forEach((chapter) => {
    let refs = state.chapterEls.get(chapter.id);
    if (!refs) {
      refs = createChapterCard(chapter, job);
      container.appendChild(refs.root);
      state.chapterEls.set(chapter.id, refs);
    }
    syncChapter(refs, chapter, job);
  });
  const validIds = new Set(chapters.map((chapter) => chapter.id));
  state.chapterEls.forEach((refs, chapterId) => {
    if (!validIds.has(chapterId)) {
      refs.root.remove();
      state.chapterEls.delete(chapterId);
    }
  });
}

function createChapterCard(chapter, job) {
  const root = document.createElement('article');
  root.className = 'chapter-card';
  root.dataset.chapterId = chapter.id;
  root.innerHTML = `
    <header class="chapter-head">
      <div class="chapter-title-wrap">
        <span class="chapter-index">${esc(pad2(chapter.index))}</span>
        <div>
          <h4>${esc(chapter.title || '未命名章节')}</h4>
          <p class="chapter-sub" data-chapter-sub></p>
        </div>
      </div>
      <span class="chapter-state" data-chapter-state>等待中</span>
    </header>
    <div class="chapter-body">
      <div class="chapter-player" data-chapter-player hidden>
        <audio controls preload="none" data-chapter-audio></audio>
        <a class="btn btn-small btn-quiet" data-chapter-download download>
          <svg viewBox="0 0 24 24" fill="none" aria-hidden="true"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>
          下载 MP3
        </a>
      </div>
      <div class="chapter-rendering" data-chapter-rendering hidden>
        <span class="spinner spinner-sm" aria-hidden="true"></span>
        <span data-chapter-render-text>正在合成…</span>
      </div>
      <p class="chapter-failed" data-chapter-failed hidden>本章合成失败，可以在逐句列表里重录问题句。</p>
      <p class="chapter-pending" data-chapter-pending>等待前面的章节完成，随后自动开始。</p>
      <details class="units" data-units data-chapter-id="${esc(chapter.id)}">
        <summary><span>逐句精修</span><span class="units-count" data-units-count></span></summary>
        <div class="unit-list" data-unit-list><p class="muted">展开后加载逐句内容…</p></div>
      </details>
    </div>`;
  return {
    root,
    title: root.querySelector('h4'),
    sub: root.querySelector('[data-chapter-sub]'),
    state: root.querySelector('[data-chapter-state]'),
    player: root.querySelector('[data-chapter-player]'),
    audio: root.querySelector('[data-chapter-audio]'),
    download: root.querySelector('[data-chapter-download]'),
    rendering: root.querySelector('[data-chapter-rendering]'),
    renderText: root.querySelector('[data-chapter-render-text]'),
    failed: root.querySelector('[data-chapter-failed]'),
    pending: root.querySelector('[data-chapter-pending]'),
    units: root.querySelector('[data-units]'),
    unitsCount: root.querySelector('[data-units-count]'),
    unitList: root.querySelector('[data-unit-list]'),
    unitNodes: new Map(),
    unitsReady: false,
    audioSrc: ''
  };
}

function syncChapter(refs, chapter, job) {
  const units = Array.isArray(chapter.units) ? chapter.units : [];
  const status = chapter.status || 'pending';
  const done = status === 'done';
  const jobId = job.job_id || state.currentJobId;
  const unitTotal = Number(chapter.units_total) || units.length || 0;
  const duration = Number(chapter.duration_s) || 0;
  const subParts = [chapter.part, unitTotal ? `${unitTotal} 句` : '', duration ? formatDuration(duration) : ''].filter(Boolean);
  refs.sub.textContent = subParts.join(' · ');
  refs.state.dataset.state = status;
  refs.state.textContent = chapterStateText(chapter, unitTotal);
  const chapterUrl = done ? (chapter.mp3_url || `/api/jobs/${encodeURIComponent(jobId)}/chapters/${encodeURIComponent(chapter.id)}/mp3`) : '';
  refs.player.hidden = !chapterUrl;
  if (chapterUrl) {
    const source = versionedUrl(chapterUrl);
    if (refs.audioSrc !== source) {
      refs.audio.setAttribute('src', source);
      refs.audioSrc = source;
    }
    refs.download.href = chapterUrl;
    refs.download.setAttribute('download', `${pad2(chapter.index)}_${safeFilename(chapter.title || 'chapter')}.mp3`);
  }
  refs.rendering.hidden = status !== 'rendering';
  if (status === 'rendering') {
    const doneUnits = Number(chapter.units_done) || 0;
    refs.renderText.textContent = unitTotal
      ? `正在合成 ${doneUnits} / ${unitTotal} 句…`
      : '正在合成这一章…';
  }
  refs.failed.hidden = status !== 'failed';
  refs.pending.hidden = done || status === 'rendering' || status === 'failed';
  refs.units.hidden = !units.length;
  refs.unitsCount.textContent = units.length ? `${units.length} 句` : '';
  if (refs.units.open && units.length) syncUnits(refs, chapter, job);
}

function chapterStateText(chapter, total) {
  if (chapter.status === 'done') return '已渲染';
  if (chapter.status === 'rendering') {
    const done = Number(chapter.units_done) || 0;
    return total ? `合成中 ${done}/${total}` : '合成中';
  }
  if (chapter.status === 'failed') return '合成失败';
  return '等待中';
}

function syncUnits(refs, chapter, job) {
  const units = Array.isArray(chapter.units) ? chapter.units : [];
  const jobId = (job && job.job_id) || state.currentJobId;
  const idle = Boolean(job) && !ACTIVE_STATUSES.has(job.status);
  if (!refs.unitsReady) {
    refs.unitList.innerHTML = '';
    refs.unitNodes = new Map();
    refs.unitsReady = true;
  }
  if (!units.length) {
    refs.unitList.innerHTML = '<p class="muted" style="padding:8px">本章还没有逐句数据。</p>';
    refs.unitNodes.clear();
    return;
  }
  const empty = refs.unitList.querySelector('p.muted');
  if (empty) empty.remove();
  units.forEach((unit) => {
    let row = refs.unitNodes.get(unit.key);
    if (!row) {
      row = buildUnitRow(unit, chapter);
      refs.unitList.appendChild(row.root);
      refs.unitNodes.set(unit.key, row);
    }
    updateUnitRow(row, unit, chapter, jobId, idle);
  });
  const validKeys = new Set(units.map((unit) => unit.key));
  refs.unitNodes.forEach((row, key) => {
    if (!validKeys.has(key)) {
      row.root.remove();
      refs.unitNodes.delete(key);
    }
  });
}

function buildUnitRow(unit, chapter) {
  const root = document.createElement('div');
  root.className = 'unit-row';
  root.dataset.unitKey = unit.key || '';
  root.dataset.chapterId = chapter.id;
  root.innerHTML = `
    <span class="unit-speaker"></span>
    <p class="unit-text"></p>
    <div class="unit-actions">
      <button class="mini-btn" type="button" data-unit-play aria-label="播放这一句">▶</button>
      <button class="mini-btn" type="button" data-unit-reroll aria-label="只重录这一句">🔄 重录</button>
    </div>`;
  return {
    root,
    speaker: root.querySelector('.unit-speaker'),
    text: root.querySelector('.unit-text'),
    play: root.querySelector('[data-unit-play]'),
    reroll: root.querySelector('[data-unit-reroll]')
  };
}

function updateUnitRow(row, unit, chapter, jobId, idle) {
  const status = unit.status || (chapter.status === 'done' ? 'ok' : 'pending');
  row.root.dataset.state = status;
  const speaker = speakerName(unit);
  if (row.speaker.textContent !== speaker) row.speaker.textContent = speaker;
  const text = unit.text || unit.spoken_text || '';
  if (row.text.textContent !== text) row.text.textContent = text;
  const source = status === 'ok'
    ? versionedUrl(unit.audio_url || `/api/jobs/${encodeURIComponent(jobId)}/units/${encodeURIComponent(chapter.id)}/${encodeURIComponent(unit.key)}/wav`)
    : '';
  if (source) {
    if (row.play.dataset.audioSrc !== source) row.play.dataset.audioSrc = source;
    row.play.disabled = false;
    row.play.title = '播放这一句';
  } else {
    delete row.play.dataset.audioSrc;
    row.play.disabled = true;
    row.play.title = '这一句还没有音频';
  }
  const canReroll = idle && (status === 'ok' || status === 'failed' || chapter.status === 'done');
  row.reroll.disabled = !canReroll || row.reroll.dataset.busy === '1';
  row.reroll.title = canReroll ? '只重录这一句（换一个随机种子）' : '全部章节完成后才能重录单句';
  row.reroll.textContent = row.reroll.dataset.busy === '1' ? '重录中…' : '🔄 重录';
  row.root.title = unit.key || '';
}

function onDetailsToggle(event) {
  const details = event.target && event.target.closest ? event.target.closest('details[data-units]') : null;
  if (!details || !details.open) return;
  const chapterId = details.dataset.chapterId;
  const refs = state.chapterEls.get(chapterId);
  const chapters = state.job && Array.isArray(state.job.chapters) ? state.job.chapters : [];
  const chapter = chapters.find((item) => item.id === chapterId);
  if (refs && chapter) syncUnits(refs, chapter, state.job);
}

function onDocumentClick(event) {
  const closeButton = event.target.closest('[data-close-dialog]');
  if (closeButton) {
    const dialog = closeButton.closest('dialog');
    if (dialog) dialog.close();
    return;
  }
  if (event.target.closest('[data-go-make]')) {
    setView('make');
    const zone = $('#upload-zone');
    if (zone) zone.focus({ preventScroll: true });
    return;
  }
  if (event.target.closest('[data-open-settings]')) {
    openSettings();
    return;
  }
  if (event.target.closest('[data-retry-job]')) {
    if (state.currentJobId) loadJob(state.currentJobId);
    return;
  }
  if (event.target.closest('[data-jobs-retry]')) {
    loadJobs({ quiet: false });
    return;
  }
  if (event.target.closest('[data-voices-retry]')) {
    loadVoices({ quiet: false });
    return;
  }
  const filterButton = event.target.closest('[data-voice-filter]');
  if (filterButton) {
    setVoiceFilter(filterButton.dataset.voiceFilter);
    return;
  }
  const cancelButton = event.target.closest('[data-job-cancel]');
  if (cancelButton) {
    handleCancel(cancelButton);
    return;
  }
  const resumeButton = event.target.closest('[data-job-resume]');
  if (resumeButton) {
    handleResume(resumeButton);
    return;
  }
  const audition = event.target.closest('[data-cast-audition]');
  if (audition) {
    const voiceId = audition.dataset.castAudition;
    if (voiceId) playClip(audition, `/api/voices/${encodeURIComponent(voiceId)}/audio`, { limitSeconds: 10 });
    return;
  }
  const playButton = event.target.closest('[data-unit-play]');
  if (playButton) {
    const source = playButton.dataset.audioSrc;
    if (source) playClip(playButton, source);
    return;
  }
  const rerollButton = event.target.closest('[data-unit-reroll]');
  if (rerollButton) {
    rerollUnit(rerollButton);
    return;
  }
  const voicePlay = event.target.closest('[data-voice-play]');
  if (voicePlay) {
    playClip(voicePlay, `/api/voices/${encodeURIComponent(voicePlay.dataset.voicePlay)}/audio`);
    return;
  }
  const setNarrator = event.target.closest('[data-voice-narrator]');
  if (setNarrator) {
    pickNarratorVoice(setNarrator.dataset.voiceNarrator);
  }
}

function onDocumentChange(event) {
  const select = event.target.closest('[data-recast]');
  if (!select) return;
  recastVoice(select);
}

async function handleCancel(button) {
  if (!state.currentJobId) return;
  if (button.dataset.confirm !== '1') {
    button.dataset.confirm = '1';
    button.textContent = '再点一次确认取消';
    button.classList.add('is-confirming', 'btn-warn');
    clearTimeout(state.cancelResetTimer);
    state.cancelResetTimer = window.setTimeout(() => resetCancelButton(button), 4500);
    return;
  }
  button.disabled = true;
  button.textContent = '正在取消…';
  try {
    await requestJSON(`/api/jobs/${encodeURIComponent(state.currentJobId)}/cancel`, { method: 'POST' });
    toast('已请求取消任务。', 'info');
    ensurePolling(15000);
    scheduleRefresh(800);
  } catch (error) {
    toast(`取消失败：${error.message}`, 'error');
    resetCancelButton(button);
  }
}

function resetCancelButton(button) {
  if (!button) return;
  clearTimeout(state.cancelResetTimer);
  button.dataset.confirm = '';
  button.textContent = '取消任务';
  button.classList.remove('is-confirming', 'btn-warn');
  button.disabled = false;
}

async function handleResume(button) {
  if (!state.currentJobId || button.disabled) return;
  const original = button.textContent;
  button.disabled = true;
  button.textContent = '正在恢复…';
  try {
    const data = await requestJSON(`/api/jobs/${encodeURIComponent(state.currentJobId)}/resume`, { method: 'POST' });
    toast('已从断点续跑，已完成的剧本与章节会自动复用。', 'info');
    if (data && data.job) syncJobView(data.job);
    ensurePolling(15000);
    scheduleRefresh(600);
    loadJobs({ quiet: true });
  } catch (error) {
    toast(`续跑失败：${error.message}`, 'error');
    button.disabled = false;
    button.textContent = original;
  }
}

async function rerollUnit(button) {
  if (!state.currentJobId || button.dataset.busy === '1') return;
  const row = button.closest('.unit-row');
  const card = button.closest('.chapter-card');
  if (!row || !card) return;
  const chapterId = card.dataset.chapterId;
  const unitKey = row.dataset.unitKey;
  if (!chapterId || !unitKey) return;
  button.dataset.busy = '1';
  button.disabled = true;
  button.textContent = '重录中…';
  try {
    await requestJSON(`/api/jobs/${encodeURIComponent(state.currentJobId)}/reroll`, {
      method: 'POST',
      body: { chapter_id: chapterId, unit_key: unitKey, voice_id: null }
    });
    state.audioVersion += 1;
    stopClip();
    toast('这一句已提交重录，完成后会自动刷新试听。', 'success');
    ensurePolling(25000);
    scheduleRefresh(700);
  } catch (error) {
    button.disabled = false;
    toast(`重录失败：${error.message}`, 'error');
  } finally {
    delete button.dataset.busy;
    if (button.isConnected) {
      button.textContent = '🔄 重录';
      if (row.dataset.state !== 'pending') button.disabled = false;
    }
  }
}

async function recastVoice(select) {
  if (!state.currentJobId) return;
  const speakerId = select.dataset.recast;
  const voiceId = select.value;
  const previous = select.dataset.current || '';
  if (!speakerId || !voiceId || voiceId === previous) return;
  select.disabled = true;
  try {
    await requestJSON(`/api/jobs/${encodeURIComponent(state.currentJobId)}/recast`, {
      method: 'POST',
      body: { speaker_id: speakerId, voice_id: voiceId }
    });
    select.dataset.current = voiceId;
    select.disabled = false;
    state.audioVersion += 1;
    stopClip();
    toast('已换声，正在只重录这个角色…', 'success');
    ensurePolling(30000);
    scheduleRefresh(700);
  } catch (error) {
    select.value = previous;
    select.disabled = false;
    toast(`换声失败：${error.message}`, 'error');
  }
}

function ensurePolling(boostMs) {
  if (!state.job) return;
  state.boostUntil = Math.max(state.boostUntil, Date.now() + Math.max(0, Number(boostMs) || 0));
  if (!state.pollTimer) startPolling();
}

function startPolling() {
  stopPolling();
  if (!state.job) return;
  state.pollTimer = window.setInterval(pollTick, 2500);
}

function stopPolling() {
  if (state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

function pollTick() {
  if (document.hidden) return;
  if (!state.job) {
    stopPolling();
    return;
  }
  if (!ACTIVE_STATUSES.has(state.job.status) && Date.now() > state.boostUntil) {
    stopPolling();
    return;
  }
  refreshJob({ silent: true });
}

function scheduleRefresh(delay) {
  window.setTimeout(() => {
    if (!state.currentJobId) return;
    refreshJob({ silent: true });
  }, Math.max(0, Number(delay) || 0));
}

async function refreshJob(options = {}) {
  if (!state.currentJobId) return;
  const jobId = state.currentJobId;
  const requestId = ++state.jobFetchSeq;
  try {
    const job = await requestJSON(`/api/jobs/${encodeURIComponent(jobId)}`);
    if (requestId !== state.jobFetchSeq || state.currentJobId !== jobId) return;
    const previousStatus = state.job && state.job.status;
    state.job = job;
    if (state.renderedJobId !== (job.job_id || jobId)) renderJobShell(job);
    else syncJobView(job);
    const live = $('#job-live-note');
    if (live) live.hidden = true;
    if (previousStatus && previousStatus !== job.status && !ACTIVE_STATUSES.has(job.status)) {
      loadJobs({ quiet: true });
      if (job.status === 'completed') toast('有声书制作完成，成品已解锁。', 'success');
    }
    if (!ACTIVE_STATUSES.has(job.status) && Date.now() > state.boostUntil) stopPolling();
  } catch (error) {
    const live = $('#job-live-note');
    if (live) {
      live.textContent = '连接中断，正在重试…';
      live.hidden = false;
    }
    if (options.silent === false) toast(`刷新任务失败：${error.message}`, 'error');
  }
}

async function loadVoices(options = {}) {
  state.voicesLoading = true;
  state.voicesError = null;
  if ($('#voices-dialog').open) renderVoiceGrid();
  try {
    const data = await requestJSON('/api/voices');
    state.voices = Array.isArray(data.voices) ? data.voices : [];
    state.voicesLoaded = true;
    populateNarratorOptions();
    if (state.job) {
      state.castSig = '';
      syncCast(state.job);
    }
  } catch (error) {
    state.voicesError = error.message;
    if (options.quiet !== true && $('#voices-dialog').open) {
      toast(`声纹库加载失败：${error.message}`, 'error');
    }
  } finally {
    state.voicesLoading = false;
    if ($('#voices-dialog').open) renderVoiceGrid();
  }
}

function populateNarratorOptions() {
  const select = $('#narrator-select');
  if (!select) return;
  const previous = select.value;
  const options = ['<option value="">自动分配（按画像匹配）</option>'];
  state.voices.forEach((voice) => {
    const tags = [genderLabel(voice.gender), energyLabel(voice.energy)].filter(Boolean).join(' / ');
    options.push(`<option value="${esc(voice.id)}">${esc(voice.name || voice.id)}${tags ? ` · ${esc(tags)}` : ''}</option>`);
  });
  select.innerHTML = options.join('');
  select.value = state.voices.some((voice) => voice.id === previous) ? previous : '';
  syncCta();
}

function openVoices() {
  const dialog = $('#voices-dialog');
  if (!dialog) return;
  if (!dialog.open) {
    if (typeof dialog.showModal === 'function') dialog.showModal();
    else dialog.setAttribute('open', '');
  }
  syncVoiceFilters();
  if (state.voices.length) {
    renderVoiceGrid();
    loadVoices({ quiet: true });
  } else {
    loadVoices({ quiet: false });
  }
}

function setVoiceFilter(filter) {
  state.voicesFilter = filter || 'all';
  syncVoiceFilters();
  renderVoiceGrid();
}

function syncVoiceFilters() {
  $$('#voice-filters [data-voice-filter]').forEach((button) => {
    const active = button.dataset.voiceFilter === state.voicesFilter;
    button.classList.toggle('is-active', active);
    button.setAttribute('aria-pressed', String(active));
  });
}

function filteredVoices() {
  return state.voices.filter((voice) => {
    if (state.voicesFilter === 'male' || state.voicesFilter === 'female') {
      return String(voice.gender || '').toLowerCase() === state.voicesFilter;
    }
    if (state.voicesFilter === 'steady' || state.voicesFilter === 'lively') {
      return String(voice.energy || '').toLowerCase() === state.voicesFilter;
    }
    return true;
  });
}

function renderVoiceGrid() {
  const grid = $('#voice-grid');
  const count = $('#voice-count');
  if (!grid) return;
  if (state.voicesLoading && !state.voices.length) {
    if (count) count.textContent = '正在加载声纹…';
    grid.innerHTML = Array.from({ length: 4 }).map(() => `
      <div class="voice-card">
        <div class="skeleton" style="width:62%;height:16px;margin-bottom:10px"></div>
        <div class="skeleton" style="width:82%;height:10px;margin-bottom:12px"></div>
        <div class="skeleton" style="width:100%;height:34px"></div>
      </div>`).join('');
    return;
  }
  if (state.voicesError && !state.voices.length) {
    if (count) count.textContent = '加载失败';
    grid.innerHTML = `
      <div class="state-card state-error" style="grid-column:1/-1">
        <strong>声纹库没有加载出来</strong>
        <p>${esc(state.voicesError)}</p>
        <button class="btn btn-small btn-quiet" type="button" data-voices-retry>重试</button>
      </div>`;
    return;
  }
  const voices = filteredVoices();
  if (count) count.textContent = `共 ${state.voices.length} 套 · 当前 ${voices.length} 套`;
  if (!voices.length) {
    grid.innerHTML = `
      <div class="state-card" style="grid-column:1/-1">
        <strong>没有符合筛选的声纹</strong>
        <p>换一个标签看看，或者上传自己的干声加入声纹库。</p>
        <button class="chip" type="button" data-voice-filter="all">查看全部声纹</button>
      </div>`;
    return;
  }
  grid.innerHTML = voices.map(voiceCardHTML).join('');
}

function voiceCardHTML(voice, index) {
  const tags = [genderLabel(voice.gender), ageLabel(voice.age_band), energyLabel(voice.energy)]
    .filter(Boolean)
    .map((tag) => `<span class="tag">${esc(tag)}</span>`)
    .join('');
  const f0 = Number(voice.median_f0_hz) ? `${Math.round(Number(voice.median_f0_hz))} Hz` : '';
  const duration = Number(voice.duration_s) ? `${Number(voice.duration_s).toFixed(1)} s` : '';
  const meta = [f0, duration].filter(Boolean).join(' · ') || '标准普通话';
  const description = voice.description || '同棚标准普通话底模，可按角色画像换声。';
  return `
    <article class="voice-card">
      <div class="voice-card-head">
        <div>
          <h3 class="voice-name">${esc(voice.name || voice.id)}</h3>
          <p class="voice-meta">${esc(meta)}</p>
        </div>
        <span class="voice-num" aria-hidden="true">${String(index + 1).padStart(2, '0')}</span>
      </div>
      <div class="cast-tags">${tags}</div>
      <p class="voice-desc">${esc(description)}</p>
      <div class="voice-actions">
        <button class="btn btn-small btn-quiet" type="button" data-voice-play="${esc(voice.id)}">▶ 试听</button>
        <button class="btn btn-small btn-quiet" type="button" data-voice-narrator="${esc(voice.id)}">设为旁白</button>
      </div>
    </article>`;
}

function findVoice(voiceId) {
  return state.voices.find((voice) => voice.id === voiceId);
}

function pickNarratorVoice(voiceId) {
  const voice = findVoice(voiceId);
  const select = $('#narrator-select');
  if (!voice || !select) return;
  if (!Array.from(select.options).some((option) => option.value === voice.id)) {
    select.add(new Option(voice.name || voice.id, voice.id));
  }
  select.value = voice.id;
  syncCta();
  toast(`已设为旁白声线：${voice.name || voice.id}`, 'success');
  const dialog = $('#voices-dialog');
  if (dialog && dialog.open) dialog.close();
}

function onVoiceFileChange(event) {
  const file = event.target.files && event.target.files[0];
  const hint = $('#voice-duration-hint');
  state.voiceDuration = null;
  if (!hint) return;
  delete hint.dataset.state;
  if (!file) {
    hint.textContent = '建议提前准备 8–12 秒、安静环境下的 WAV 干声。';
    return;
  }
  hint.textContent = `已选择 ${file.name}（${formatBytes(file.size)}），正在读取时长…`;
  const objectUrl = URL.createObjectURL(file);
  const audio = new Audio();
  audio.preload = 'metadata';
  audio.addEventListener('loadedmetadata', () => {
    state.voiceDuration = Number.isFinite(audio.duration) ? audio.duration : null;
    updateVoiceDurationHint();
    URL.revokeObjectURL(objectUrl);
  }, { once: true });
  audio.addEventListener('error', () => {
    hint.textContent = `已选择 ${file.name}（${formatBytes(file.size)}），无法读取时长；仍可尝试上传。`;
    URL.revokeObjectURL(objectUrl);
  }, { once: true });
  audio.src = objectUrl;
}

function updateVoiceDurationHint() {
  const hint = $('#voice-duration-hint');
  if (!hint) return;
  if (state.voiceDuration == null) {
    hint.textContent = '无法读取音频时长，请确认是 8–12 秒的干声文件。';
    hint.dataset.state = 'warn';
    return;
  }
  const seconds = state.voiceDuration.toFixed(1);
  if (state.voiceDuration < 7.5 || state.voiceDuration > 12.5) {
    hint.textContent = `当前时长 ${seconds} 秒。建议 8–12 秒，过短或过长都会影响克隆质量。`;
    hint.dataset.state = 'warn';
  } else {
    hint.textContent = `当前时长 ${seconds} 秒，正好适合做声纹底样。`;
    hint.dataset.state = 'ok';
  }
}

async function onVoiceUpload(event) {
  const form = event.target;
  if (form.id !== 'voice-upload-form') return;
  event.preventDefault();
  clearFormAlert(form);
  const fileInput = form.elements.namedItem('file');
  const file = fileInput && fileInput.files && fileInput.files[0];
  const name = String((form.elements.namedItem('name') || {}).value || '').trim();
  const refText = String((form.elements.namedItem('ref_text') || {}).value || '').trim();
  if (!file) {
    showFormAlert(form, '请选择一段 8–12 秒的干声文件。');
    return;
  }
  if (!/\.wav$/i.test(String(file.name || ''))) {
    showFormAlert(form, '请上传 .wav 格式的干声文件。');
    return;
  }
  if (!name) {
    showFormAlert(form, '请给这套声纹起一个容易辨认的名字。');
    return;
  }
  if (!refText) {
    showFormAlert(form, '请填写与录音内容一致的参考文本。');
    return;
  }
  const submit = form.querySelector('[type="submit"]');
  setButtonBusy(submit, '正在上传…');
  try {
    const body = new FormData();
    body.append('file', file);
    body.append('name', name);
    body.append('ref_text', refText);
    body.append('gender', String((form.elements.namedItem('gender') || {}).value || 'male'));
    body.append('age_band', String((form.elements.namedItem('age_band') || {}).value || 'middle'));
    body.append('energy', String((form.elements.namedItem('energy') || {}).value || 'steady'));
    const response = await fetch('/api/voices/upload', { method: 'POST', body });
    if (!response.ok) throw new Error(await parseError(response));
    const data = await response.json();
    form.reset();
    state.voiceDuration = null;
    const hint = $('#voice-duration-hint');
    if (hint) {
      hint.textContent = '建议提前准备 8–12 秒、安静环境下的 WAV 干声。';
      delete hint.dataset.state;
    }
    toast(`声纹「${(data.voice && data.voice.name) || name}」已加入声纹库`, 'success');
    await loadVoices({ quiet: true });
  } catch (error) {
    showFormAlert(form, `上传失败：${error.message}`);
    toast(`声纹上传失败：${error.message}`, 'error');
  } finally {
    restoreButton(submit);
  }
}

function openSettings() {
  const dialog = $('#settings-dialog');
  if (!dialog) return;
  if (!dialog.open) {
    if (typeof dialog.showModal === 'function') dialog.showModal();
    else dialog.setAttribute('open', '');
  }
  loadSettingsForDialog();
}

async function loadSettingsForDialog() {
  const dialog = $('#settings-dialog');
  const body = $('#settings-body');
  if (!dialog || !body || !dialog.open) return;
  const requestId = ++state.settingsSeq;
  body.innerHTML = `
    <div class="settings-skeleton" aria-busy="true">
      <div class="skeleton"></div>
      <div class="skeleton"></div>
      <div class="skeleton"></div>
    </div>`;
  try {
    const data = await requestJSON('/api/settings');
    if (requestId !== state.settingsSeq || !dialog.open) return;
    state.settings = data.settings || {};
    state.pi = data.pi_discovered || null;
    renderSettingsForm();
  } catch (error) {
    if (requestId !== state.settingsSeq) return;
    body.innerHTML = `
      <div class="state-card state-error">
        <strong>设置没有加载出来</strong>
        <p>${esc(error.message)}</p>
        <button class="btn btn-small btn-quiet" type="button" data-settings-retry>重试</button>
      </div>`;
  }
}

function renderSettingsForm() {
  const body = $('#settings-body');
  if (!body) return;
  const settings = state.settings || {};
  const pi = state.pi || { found: false, providers: [] };
  const providers = Array.isArray(pi.providers) ? pi.providers : [];
  const providerIds = Array.from(new Set(providers.map((provider) => provider.id).filter(Boolean)));
  const models = Array.from(new Set(providers.flatMap((provider) => Array.isArray(provider.models) ? provider.models : []).filter(Boolean)));
  const mode = settings.mode === 'custom_openai' ? 'custom_openai' : 'pi_auto';
  const providerRows = providers.length ? `
    <ul class="pi-provider-list">
      ${providers.map((provider) => {
        const name = provider.name || provider.id || '未命名 provider';
        const keyTag = provider.has_key
          ? '<span class="tag tag-ok">已有 Key</span>'
          : '<span class="tag tag-warn">无 Key</span>';
        const modelCount = Array.isArray(provider.models) ? provider.models.length : 0;
        return `
          <li>
            <div class="pi-provider-main">
              <strong>${esc(name)}</strong>
              ${provider.id && provider.id !== name ? `<span class="mono">${esc(provider.id)}</span>` : ''}
            </div>
            <div class="pi-provider-meta">
              ${keyTag}
              ${provider.base_url ? `<span>${esc(provider.base_url)}</span>` : ''}
              <span>${modelCount} 个模型</span>
            </div>
          </li>`;
      }).join('')}
    </ul>` : '';
  const piMessage = pi.found
    ? `已识别本机 Pi 配置${pi.default_provider ? `，默认 provider 为 ${esc(pi.default_provider)}` : ''}${pi.default_model ? `，默认模型 ${esc(pi.default_model)}` : ''}。`
    : '没有检测到本机 Pi 配置。你仍然可以切换到自定义 OpenAI 兼容接口继续。';
  body.innerHTML = `
    <form id="settings-form" class="settings-form" novalidate>
      <fieldset>
        <legend>模型来源</legend>
        <div class="radio-stack">
          <label class="radio-card${mode === 'pi_auto' ? ' is-selected' : ''}">
            <input type="radio" name="settings-mode" value="pi_auto"${mode === 'pi_auto' ? ' checked' : ''}>
            <span>
              <strong>自动使用本机 Pi 配置</strong>
              <small>读取 ~/.pi 的 provider、模型与鉴权，页面不会回显任何原始密钥。</small>
            </span>
          </label>
          <label class="radio-card${mode === 'custom_openai' ? ' is-selected' : ''}">
            <input type="radio" name="settings-mode" value="custom_openai"${mode === 'custom_openai' ? ' checked' : ''}>
            <span>
              <strong>自定义 OpenAI 兼容模型 / API</strong>
              <small>任意兼容 Chat Completions 的端点，例如本地 Ollama、vLLM 或代理服务。</small>
            </span>
          </label>
        </div>
      </fieldset>
      <div class="pi-panel">
        <div class="pi-panel-head">
          <span class="tag${pi.found ? ' tag-ok' : ' tag-warn'}">${pi.found ? '本机 Pi 已就绪' : '本机 Pi 未发现'}</span>
          <strong>自动识别状态</strong>
        </div>
        <p>${piMessage}</p>
        ${providerRows}
      </div>
      <div class="custom-fields" data-custom-fields${mode === 'custom_openai' ? '' : ' hidden'}>
        <label class="field field-full">
          <span class="field-label">Base URL</span>
          <input type="url" name="base_url" value="${esc(settings.base_url || '')}" placeholder="http://127.0.0.1:11434/v1" autocomplete="off">
        </label>
        <label class="field">
          <span class="field-label">Provider</span>
          <input type="text" name="provider" value="${esc(settings.provider || '')}" list="pi-provider-ids" placeholder="例如 openai / local" autocomplete="off">
        </label>
        <label class="field">
          <span class="field-label">模型名</span>
          <input type="text" name="model" value="${esc(settings.model || '')}" list="pi-model-ids" placeholder="例如 qwen3-14b" autocomplete="off">
        </label>
        <label class="field field-full">
          <span class="field-label">API Key（只写不读）</span>
          <input type="password" name="api_key" value="" placeholder="${settings.has_api_key ? '已保存密钥，留空保持不变' : '粘贴 API Key；只写入本机'}" autocomplete="new-password">
        </label>
        <p class="form-hint field-full">选择「自动使用本机 Pi」时不需要填写这里；自定义模式下 Base URL 与模型名必填。</p>
      </div>
      <datalist id="pi-provider-ids">${providerIds.map((id) => `<option value="${esc(id)}"></option>`).join('')}</datalist>
      <datalist id="pi-model-ids">${models.map((model) => `<option value="${esc(model)}"></option>`).join('')}</datalist>
      <fieldset>
        <legend>制作质量</legend>
        <label class="switch-line">
          <span>
            <strong>Goal 式二次审校</strong>
            <small>多角色模式下跨章复核人物表与说话人，最多审校数轮。</small>
          </span>
          <span class="switch">
            <input name="use_goal_review" type="checkbox"${settings.use_goal_review !== false ? ' checked' : ''}>
            <span class="switch-slider"></span>
          </span>
        </label>
        <div class="setting-grid">
          <label class="field">
            <span class="field-label">审校最大轮数</span>
            <input type="number" name="review_max_rounds" min="1" max="5" step="1" value="${clamp(Number(settings.review_max_rounds) || 3, 1, 5)}">
          </label>
          <label class="field">
            <span class="field-label">TTS 批量大小</span>
            <input type="number" name="tts_batch_size" min="1" max="10" step="1" value="${clamp(Number(settings.tts_batch_size) || 3, 1, 10)}">
          </label>
        </div>
        <p class="form-hint">批量越大吞吐越高，显存占用也越高。12 GB 显卡建议 2–3。</p>
      </fieldset>
      <label class="switch-line">
        <span>
          <strong>默认同步到 Audiobookshelf</strong>
          <small>新任务的「自动同步」默认勾选，也可以在一键制作页单独关闭。</small>
        </span>
        <span class="switch">
          <input name="export_to_audiobookshelf" type="checkbox"${settings.export_to_audiobookshelf !== false ? ' checked' : ''}>
          <span class="switch-slider"></span>
        </span>
      </label>
      <div class="form-alert" data-form-alert hidden></div>
      <div class="dialog-actions">
        <button class="btn btn-quiet" type="button" data-close-dialog>取消</button>
        <button class="btn btn-primary" type="submit">保存设置</button>
      </div>
    </form>`;
  syncSettingsMode($('#settings-form'));
}

function syncSettingsMode(form) {
  if (!form) return;
  const mode = form.querySelector('input[name="settings-mode"]:checked');
  const customMode = Boolean(mode && mode.value === 'custom_openai');
  form.querySelectorAll('.radio-card').forEach((card) => {
    const input = card.querySelector('input[name="settings-mode"]');
    card.classList.toggle('is-selected', Boolean(input && input.checked));
  });
  const customFields = form.querySelector('[data-custom-fields]');
  if (customFields) customFields.hidden = !customMode;
}

async function onSettingsSubmit(event) {
  const form = event.target;
  if (!form || form.id !== 'settings-form') return;
  event.preventDefault();
  clearFormAlert(form);
  const modeInput = form.querySelector('input[name="settings-mode"]:checked');
  const mode = modeInput && modeInput.value === 'custom_openai' ? 'custom_openai' : 'pi_auto';
  const value = (name) => {
    const field = form.elements.namedItem(name);
    return field && 'value' in field ? String(field.value).trim() : '';
  };
  const checked = (name) => {
    const field = form.elements.namedItem(name);
    return Boolean(field && field.checked);
  };
  const payload = {
    mode,
    provider: mode === 'custom_openai' ? value('provider') : ((state.settings && state.settings.provider) || ''),
    model: mode === 'custom_openai' ? value('model') : ((state.settings && state.settings.model) || ''),
    base_url: mode === 'custom_openai' ? value('base_url') : '',
    use_goal_review: checked('use_goal_review'),
    review_max_rounds: clamp(Number(value('review_max_rounds')) || 3, 1, 5),
    tts_batch_size: clamp(Number(value('tts_batch_size')) || 3, 1, 10),
    export_to_audiobookshelf: checked('export_to_audiobookshelf')
  };
  if (mode === 'custom_openai') {
    if (!/^https?:\/\//i.test(payload.base_url)) {
      showFormAlert(form, '请填写以 http:// 或 https:// 开头的 Base URL。');
      return;
    }
    if (!payload.model) {
      showFormAlert(form, '请填写要使用的模型名，例如 qwen3-14b。');
      return;
    }
    const apiKey = value('api_key');
    if (apiKey) payload.api_key = apiKey;
  }
  const submit = form.querySelector('[type="submit"]');
  setButtonBusy(submit, '正在保存…');
  try {
    const data = await requestJSON('/api/settings', { method: 'POST', body: payload });
    state.settings = data.settings || { ...payload, has_api_key: Boolean(payload.api_key || (state.settings && state.settings.has_api_key)) };
    if (!state.exportTouched) {
      $('#export-abs').checked = state.settings.export_to_audiobookshelf !== false;
      syncCta();
    }
    const dialog = $('#settings-dialog');
    if (dialog && dialog.open) dialog.close();
    toast('模型设置已保存。', 'success');
  } catch (error) {
    showFormAlert(form, `保存失败：${error.message}`);
    toast(`设置保存失败：${error.message}`, 'error');
  } finally {
    restoreButton(submit);
  }
}
