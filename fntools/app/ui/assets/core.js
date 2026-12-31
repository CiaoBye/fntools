try { if (window.self !== window.top) document.documentElement.classList.add('embedded'); } catch (_) { document.documentElement.classList.add('embedded'); }
const $ = (s) => document.querySelector(s);
const MODAL_FOCUS_SELECTOR = 'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], [tabindex="0"]';
let _modalInertDepth = 0, adminLoginPromise = null, busyCount = 0;

function attachModalBehavior(container, {
  label = '', markInert = true, closeOnBackdrop = true, canClose = null, onClose = null,
  onKeyExtra = null, focusables = null, initialFocus = null, fallbackFocusSelector = null, useDocumentKeydown = false,
} = {}) {
  container.setAttribute('role', 'dialog');
  container.setAttribute('aria-modal', 'true');
  if (label) container.setAttribute('aria-label', label);
  const previousFocus = document.activeElement, app = markInert ? $('.app') : null;
  let closed = false;
  const getControls = () => typeof focusables === 'function'
    ? focusables().filter(Boolean)
    : [...container.querySelectorAll(MODAL_FOCUS_SELECTOR)].filter(el => !el.disabled && el.getClientRects().length > 0);
  const close = (...args) => {
    if (closed || (canClose && !canClose())) return;
    closed = true;
    if (useDocumentKeydown) document.removeEventListener('keydown', onKey, true);
    container.remove();
    if (app) { _modalInertDepth = Math.max(0, _modalInertDepth - 1); if (_modalInertDepth === 0) app.inert = false; }
    if (previousFocus?.isConnected && !previousFocus.disabled && typeof previousFocus.focus === 'function') {
      try { previousFocus.focus(); } catch (_) {}
    } else if (fallbackFocusSelector && app) app.querySelector(fallbackFocusSelector)?.focus();
    if (onClose) onClose(...args);
  };
  const onKey = (e) => {
    if (onKeyExtra && onKeyExtra(e, close) === true) return;
    if (e.key === 'Escape') { e.preventDefault(); close(); return; }
    if (e.key !== 'Tab') return;
    const controls = getControls(), first = controls[0], last = controls[controls.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last?.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first?.focus(); }
  };
  if (useDocumentKeydown) document.addEventListener('keydown', onKey, true); else container.onkeydown = onKey;
  if (closeOnBackdrop) container.addEventListener('click', (e) => { if (e.target === container) close(); });
  document.body.appendChild(container);
  if (app) { _modalInertDepth += 1; app.inert = true; }
  const targetFocus = typeof initialFocus === 'function' ? initialFocus() : initialFocus;
  if (targetFocus && typeof targetFocus.focus === 'function') targetFocus.focus();
  return close;
}

const mkEl = (tag, cls, text) => {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
};

function requestAdminSession(authInfo = null) {
  if (adminLoginPromise) return adminLoginPromise;
  adminLoginPromise = new Promise((resolve, reject) => {
    const mask = mkEl('div', 'confirm-mask fn-login-mask'), panel = mkEl('form', 'confirm-panel fn-login');
    const tokenFile = mkEl('p', 'muted fn-login__file'), label = mkEl('label', '', '管理令牌');
    const input = Object.assign(document.createElement('input'), { type: 'password', name: 'fntools-admin-token', autocomplete: 'off', required: true });
    label.appendChild(input);
    const error = mkEl('p', 'fn-login__error'); error.setAttribute('role', 'alert');
    const actions = mkEl('div', 'cf-actions');
    const cancel = Object.assign(mkEl('button', 'btn', '取消'), { type: 'button' });
    const submit = Object.assign(mkEl('button', 'btn primary', '登录'), { type: 'submit' });
    actions.append(cancel, submit);
    panel.append(mkEl('h3', '', '登录 FnTools 管理界面'), mkEl('p', 'cf-desc', '在 NAS 终端读取 FnTools 管理令牌，只在本次输入。'), tokenFile, label, error, actions);
    mask.appendChild(panel);
    const close = attachModalBehavior(mask, {
      label: '登录 FnTools 管理界面', markInert: false, closeOnBackdrop: false,
      focusables: () => [input, cancel, submit], initialFocus: input,
      onClose: (failure = null) => { input.value = ''; if (failure) reject(failure); else resolve(); },
      onKeyExtra: (e, doClose) => { if (e.key === 'Escape') { e.preventDefault(); doClose(new Error('管理登录已取消')); return true; } },
    });
    cancel.onclick = () => close(new Error('管理登录已取消'));
    panel.onsubmit = async (event) => {
      event.preventDefault();
      const token = input.value.trim();
      if (!token) return;
      if (!/^[\x21-\x7e]+$/.test(token)) { error.textContent = '令牌格式无效，请检查是否误粘入了空格或非 ASCII 字符。'; input.focus(); return; }
      submit.disabled = true; error.textContent = '';
      try {
        const response = await fetch('/api/auth/session', { method: 'POST', headers: { Authorization: `Bearer ${token}` }, credentials: 'same-origin' });
        input.value = '';
        if (!response.ok) { error.textContent = response.status === 401 ? '令牌无效，请重试。' : `登录失败：HTTP ${response.status}`; input.focus(); return; }
        close();
      } catch (err) {
        input.value = ''; error.textContent = '无法连接 FnTools 服务：' + err.message;
      } finally { submit.disabled = false; }
    };
    if (authInfo?.token_file) tokenFile.textContent = `令牌文件：${authInfo.token_file}`;
    else fetch('/api/auth/status', { credentials: 'same-origin' }).then(r => r.ok ? r.json() : null)
      .then(info => { if (info?.token_file && mask.isConnected) tokenFile.textContent = `令牌文件：${info.token_file}`; }).catch(() => {});
  }).finally(() => { adminLoginPromise = null; });
  return adminLoginPromise;
}

const trackBusy = async (opts, run) => {
  if (!/^(POST|DELETE|PUT)$/i.test(opts.method || 'GET')) return run();
  const bar = document.getElementById('busy-bar');
  busyCount += 1; bar?.classList.add('on');
  try { return await run(); }
  finally { if (--busyCount <= 0) { busyCount = 0; bar?.classList.remove('on'); } }
};

const api = async (path, opts = {}, retryAuth = true) => {
  const res = await trackBusy(opts, () => fetch(path, {
    headers: { 'Content-Type': 'application/json' }, credentials: 'same-origin', ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  }));
  if (res.status === 401 && retryAuth) {
    const auth = await fetch('/api/auth/status', { credentials: 'same-origin' }).then(r => r.ok ? r.json() : null).catch(() => null);
    if (auth?.required) { await requestAdminSession(auth); return api(path, opts, false); }
  }
  const text = await res.text();
  let data;
  try { data = JSON.parse(text); } catch { data = { raw: text }; }
  if (!res.ok) {
    const err = new Error(data?.error || data?.message || data?.data?.error || data?.data?.message || `HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return data;
};

const toast = (msg, kind = '') => {
  const host = $('#toast');
  if (!host) return;
  const key = `${kind}|${msg}`;
  [...host.children].forEach(ch => { if (ch.dataset.toastKey === key) ch.remove(); });
  while (host.children.length >= 2) host.firstElementChild?.remove();
  const el = mkEl('div', 'toast-item' + (kind ? ' ' + kind : ''));
  el.dataset.toastKey = key;
  if (kind === 'err') el.setAttribute('role', 'alert');
  el.appendChild(mkEl('span', 'toast-msg', msg));
  const closeBtn = Object.assign(mkEl('button', 'toast-close', '×'), { type: 'button', title: '关闭提示' });
  closeBtn.setAttribute('aria-label', '关闭提示');
  el.appendChild(closeBtn);
  const ttl = kind === 'err' || kind === 'warn' ? 5000 : 2400;
  let timer = null;
  const dismiss = () => { clearTimeout(timer); el.remove(); };
  const arm = (ms = ttl) => { clearTimeout(timer); timer = setTimeout(dismiss, ms); };
  closeBtn.onclick = dismiss;
  el.addEventListener('mouseenter', () => clearTimeout(timer));
  el.addEventListener('mouseleave', () => arm(1800));
  el.addEventListener('focusin', () => clearTimeout(timer));
  el.addEventListener('focusout', () => arm(1800));
  host.appendChild(el);
  arm();
};

function askConfirm(opts = {}) {
  const { title = '请确认', desc = '', list = [], note = '', danger = false, confirmText = '确定', cancelText = '取消' } =
    typeof opts === 'string' ? { title: opts } : opts;
  return new Promise((resolve) => {
    const mask = mkEl('div', 'confirm-mask'), panel = mkEl('div', 'confirm-panel' + (danger ? ' danger' : ''));
    panel.appendChild(mkEl('h3', '', title));
    if (desc) panel.appendChild(mkEl('p', 'cf-desc', desc));
    if (list.length) {
      const ul = mkEl('ul', 'cf-list');
      for (const item of list) ul.appendChild(mkEl('li', '', item));
      panel.appendChild(ul);
    }
    if (note) panel.appendChild(mkEl('div', 'cf-note', note));
    const actions = mkEl('div', 'cf-actions');
    const cancelBtn = mkEl('button', 'btn', cancelText);
    const okBtn = mkEl('button', 'btn ' + (danger ? 'danger' : 'primary'), confirmText);
    actions.append(cancelBtn, okBtn);
    panel.appendChild(actions);
    mask.appendChild(panel);
    const close = attachModalBehavior(mask, {
      label: title, markInert: false, useDocumentKeydown: true,
      focusables: () => [cancelBtn, okBtn], initialFocus: danger ? cancelBtn : okBtn,
      onClose: (result = false) => resolve(Boolean(result)),
      onKeyExtra: (e, doClose) => {
        if (e.key === 'Enter' && !e.shiftKey) {
          e.preventDefault();
          if (document.activeElement === okBtn) doClose(true);
          else if (document.activeElement === cancelBtn) doClose(false);
          else if (!danger) doClose(true);
          return true;
        }
      },
    });
    cancelBtn.onclick = () => close(false);
    okBtn.onclick = () => close(true);
  });
}

const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c]));
const safeRemoteImageUrl = (value) => { try { const url = new URL(String(value), location.href); return /^(https?:)$/.test(url.protocol) ? url.href : null; } catch { return null; } };
let PATCHES = [], CONFIG = {};
const configEnabled = (key) => CONFIG[key] === true || CONFIG[key] === 'true';

const ICONS = {
  film: '<rect x="3" y="4" width="18" height="16" rx="3" fill="currentColor" fill-opacity="0.16"/><path d="M7.5 4v16M16.5 4v16M3 8.5h4.5M3 12h18M3 15.5h4.5M16.5 8.5H21M16.5 15.5H21"/>',
  music: '<circle cx="6.5" cy="17.5" r="3" fill="currentColor" fill-opacity="0.18"/><circle cx="18" cy="15.5" r="3" fill="currentColor" fill-opacity="0.18"/><path d="M9.5 17.5V5.2l11.5-2.2v12.5"/>',
  box: '<path d="M12 3 3.5 7.7v8.6L12 21l8.5-4.7V7.7L12 3Z" fill="currentColor" fill-opacity="0.16"/><path d="m3.5 7.7 8.5 4.8 8.5-4.8M12 12.5V21"/>',
  fileText: '<path d="M14 2.5H6.5A2.5 2.5 0 0 0 4 5v14a2.5 2.5 0 0 0 2.5 2.5h11A2.5 2.5 0 0 0 20 19V8.5L14 2.5Z" fill="currentColor" fill-opacity="0.16"/><path d="M14 2.5V8.5h6M8 13h8M8 16.5h5.5"/>',
  shield: '<path d="M12 21.5s7.5-3.8 7.5-9.8V5.5L12 2.5 4.5 5.5v6.2c0 6 7.5 9.8 7.5 9.8Z" fill="currentColor" fill-opacity="0.16"/><path d="m9 12 2.1 2.1 4.2-4.4"/>',
  logs: '<rect x="3" y="4" width="18" height="16" rx="3" fill="currentColor" fill-opacity="0.14"/><path d="m7.5 9.5 2.8 2.5-2.8 2.5M12.5 14.5h4"/>',
  settings: '<path d="M21 5h-7M10 5H3M21 12h-9M8 12H3M21 19h-5M12 19H3"/><circle cx="12" cy="5" r="2" fill="currentColor" fill-opacity="0.22"/><circle cx="10" cy="12" r="2" fill="currentColor" fill-opacity="0.22"/><circle cx="14" cy="19" r="2" fill="currentColor" fill-opacity="0.22"/>',
  refresh: '<path d="M21 12a9 9 0 0 1-15.4 6.3L3 16M3 12a9 9 0 0 1 15.4-6.3L21 8"/><path d="M21 3v5h-5M8 16H3v5"/>',
  userX: '<circle cx="9" cy="7.5" r="3.8" fill="currentColor" fill-opacity="0.18"/><path d="M15.5 20.5v-1.8a4 4 0 0 0-4-4h-5a4 4 0 0 0-4 4v1.8M17 8.5l4.5 4.5M21.5 8.5 17 13"/>',
  image: '<rect x="3" y="3.5" width="18" height="17" rx="3.5" fill="currentColor" fill-opacity="0.15"/><circle cx="8.8" cy="9" r="1.8" fill="currentColor"/><path d="m21 15.5-3.4-3.4a2 2 0 0 0-2.8 0L6.5 20.5"/>',
  portrait: '<rect x="3" y="3" width="18" height="18" rx="4" fill="currentColor" fill-opacity="0.16"/><circle cx="12" cy="10" r="3" fill="currentColor" fill-opacity="0.2"/><path d="M7 20.5a5 5 0 0 1 10 0"/>',
  tag: '<path d="M12.6 2.6A2 2 0 0 0 11.2 2H4a2 2 0 0 0-2 2v7.2a2 2 0 0 0 .6 1.4l8.8 8.8a2 2 0 0 0 2.8 0l7.2-7.2a2 2 0 0 0 0-2.8Z" fill="currentColor" fill-opacity="0.16"/><circle cx="7.5" cy="7.5" r="1.5" fill="currentColor"/>',
  users: '<circle cx="9" cy="7.5" r="3.5" fill="currentColor" fill-opacity="0.18"/><path d="M3 20v-1.5A4.5 4.5 0 0 1 7.5 14h3A4.5 4.5 0 0 1 15 18.5V20M16 4.5a3 3 0 0 1 0 5.8M21 20v-1.5a4 4 0 0 0-3-3.8"/>',
  docker: '<path d="M3.5 13h17v2.5a4.5 4.5 0 0 1-4.5 4.5H8a4.5 4.5 0 0 1-4.5-4.5V13Z" fill="currentColor" fill-opacity="0.16"/><path d="M7 13V9.2h3V13M10.5 13V9.2h3V13M14 13V9.2h3V13M10.5 9.2V5.8h3v3.4"/>',
  chevron: '<path d="m6 9 6 6 6-6"/>',
  chevronLeft: '<path d="m15 6-6 6 6 6"/>',
  chevronRight: '<path d="m9 6 6 6-6 6"/>',
  alert: '<path d="M10.3 3.9 2.1 18a2 2 0 0 0 1.7 3h16.4a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" fill="currentColor" fill-opacity="0.16"/><path d="M12 9v4M12 17h.01"/>',
  check: '<circle cx="12" cy="12" r="9.5" fill="currentColor" fill-opacity="0.16"/><path d="m8.2 12.2 2.6 2.6 5.2-5.4"/>',
  home: '<rect x="3" y="3" width="8" height="8" rx="2.2" fill="currentColor" fill-opacity="0.18"/><rect x="13" y="3" width="8" height="5" rx="2"/><rect x="13" y="10" width="8" height="11" rx="2.2" fill="currentColor" fill-opacity="0.16"/><rect x="3" y="13" width="8" height="8" rx="2"/>',
  search: '<circle cx="11" cy="11" r="7" fill="currentColor" fill-opacity="0.12"/><path d="m20.5 20.5-4.2-4.2"/>',
  sun: '<circle cx="12" cy="12" r="4.2" fill="currentColor" fill-opacity="0.2"/><path d="M12 2.5v2.2M12 19.3v2.2M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6M2.5 12h2.2M19.3 12h2.2M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6"/>',
  moon: '<path d="M20.2 14.4A8.3 8.3 0 0 1 9.6 3.8a8.5 8.5 0 1 0 10.6 10.6Z" fill="currentColor" fill-opacity="0.18"/>',
  monitor: '<rect x="3" y="4" width="18" height="12.5" rx="2.5" fill="currentColor" fill-opacity="0.15"/><path d="M8.5 20h7M12 16.5V20"/>',
  railLeft: '<path d="m14.5 17.5-5.5-5.5 5.5-5.5"/>',
};
const icon = (name, size = 18) =>
  `<svg viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ICONS.box}</svg>`;

function hydrateIcons(root = document) {
  root.querySelectorAll('[data-icon]').forEach(el => {
    if (el.dataset.iconDone) return;
    el.dataset.iconDone = '1';
    el.insertAdjacentHTML('afterbegin', icon(el.dataset.icon, Number(el.dataset.iconSize) || (el.classList.contains('icon-only') ? 16 : 18)));
  });
}
hydrateIcons();
