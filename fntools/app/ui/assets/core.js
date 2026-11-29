// 嵌在飞牛桌面窗口里时，窗口标题栏已有图标和名称，侧边栏不再重复显示品牌区
try { if (window.self !== window.top) document.documentElement.classList.add('embedded'); } catch (_) { document.documentElement.classList.add('embedded'); }
const $ = (s) => document.querySelector(s);

/* ---------- 统一弹窗无障碍、焦点循环与背景 inert 管理 ---------- */
const MODAL_FOCUS_SELECTOR = 'button:not(:disabled), input:not(:disabled), select:not(:disabled), textarea:not(:disabled), a[href], [tabindex="0"]';
let _modalInertDepth = 0;

function attachModalBehavior(container, {
  label = '',
  markInert = true,
  closeOnBackdrop = true,
  canClose = null,
  onClose = null,
  onKeyExtra = null,
  focusables = null,
  initialFocus = null,
  fallbackFocusSelector = null,
  useDocumentKeydown = false,
} = {}) {
  container.setAttribute('role', 'dialog');
  container.setAttribute('aria-modal', 'true');
  if (label) container.setAttribute('aria-label', label);
  const previousFocus = document.activeElement;
  const app = markInert ? $('.app') : null;
  let closed = false;

  const getControls = () => {
    if (typeof focusables === 'function') return focusables().filter(Boolean);
    return [...container.querySelectorAll(MODAL_FOCUS_SELECTOR)]
      .filter(el => !el.disabled && el.getClientRects().length > 0);
  };

  const close = (...args) => {
    if (closed) return;
    if (canClose && !canClose()) return;
    closed = true;
    if (useDocumentKeydown) document.removeEventListener('keydown', onKey, true);
    container.remove();
    if (app) {
      _modalInertDepth = Math.max(0, _modalInertDepth - 1);
      if (_modalInertDepth === 0) app.inert = false;
    }
    if (previousFocus?.isConnected && !previousFocus.disabled && typeof previousFocus.focus === 'function') {
      try { previousFocus.focus(); } catch (_) { /* 元素可能已卸载 */ }
    } else if (fallbackFocusSelector && app) {
      app.querySelector(fallbackFocusSelector)?.focus();
    }
    if (onClose) onClose(...args);
  };

  const onKey = (e) => {
    if (onKeyExtra && onKeyExtra(e, close) === true) return;
    if (e.key === 'Escape') { e.preventDefault(); close(); return; }
    if (e.key !== 'Tab') return;
    const controls = getControls();
    const first = controls[0], last = controls[controls.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last?.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first?.focus(); }
  };

  if (useDocumentKeydown) document.addEventListener('keydown', onKey, true);
  else container.onkeydown = onKey;
  if (closeOnBackdrop) container.addEventListener('click', (e) => { if (e.target === container) close(); });

  document.body.appendChild(container);
  if (app) {
    _modalInertDepth += 1;
    app.inert = true;
  }
  const targetFocus = typeof initialFocus === 'function' ? initialFocus() : initialFocus;
  if (targetFocus && typeof targetFocus.focus === 'function') targetFocus.focus();
  return close;
}

let adminLoginPromise = null;
function requestAdminSession(authInfo = null) {
  if (adminLoginPromise) return adminLoginPromise;
  adminLoginPromise = new Promise((resolve, reject) => {
    const mask = document.createElement('div');
    mask.className = 'confirm-mask';
    mask.style.zIndex = '100001'; // 启动遮罩为 99999，首次登录必须位于其上方。
    const panel = document.createElement('form');
    panel.className = 'confirm-panel';
    panel.style.width = 'min(440px, 92vw)';
    const title = document.createElement('h3');
    title.textContent = '登录 FnTools 管理界面';
    const description = document.createElement('p');
    description.className = 'cf-desc';
    description.textContent = '在 NAS 终端读取 FnTools 管理令牌，只在本次输入。';
    const tokenFile = document.createElement('p');
    tokenFile.className = 'muted';
    tokenFile.style.wordBreak = 'break-all';
    const label = document.createElement('label');
    label.textContent = '管理令牌';
    const input = document.createElement('input');
    input.type = 'password';
    input.name = 'fntools-admin-token';
    input.autocomplete = 'off';
    input.required = true;
    input.style.cssText = 'display:block;width:100%;box-sizing:border-box;margin-top:8px;padding:10px;color:var(--fg);background:var(--bg);border:1px solid var(--line);border-radius:8px';
    label.appendChild(input);
    const error = document.createElement('p');
    error.setAttribute('role', 'alert');
    error.style.cssText = 'color:var(--err);min-height:1.4em;margin:8px 0';
    const actions = document.createElement('div');
    actions.className = 'cf-actions';
    const cancel = document.createElement('button');
    cancel.type = 'button';
    cancel.className = 'btn';
    cancel.textContent = '取消';
    const submit = document.createElement('button');
    submit.type = 'submit';
    submit.className = 'btn primary';
    submit.textContent = '登录';
    actions.append(cancel, submit);
    panel.append(title, description, tokenFile, label, error, actions);
    mask.appendChild(panel);
    const close = attachModalBehavior(mask, {
      label: '登录 FnTools 管理界面',
      markInert: false,
      closeOnBackdrop: false,
      focusables: () => [input, cancel, submit],
      initialFocus: input,
      onClose: (failure = null) => {
        input.value = '';
        if (failure) reject(failure); else resolve();
      },
      onKeyExtra: (e, doClose) => {
        if (e.key === 'Escape') { e.preventDefault(); doClose(new Error('管理登录已取消')); return true; }
      },
    });
    cancel.onclick = () => close(new Error('管理登录已取消'));
    panel.onsubmit = async (event) => {
      event.preventDefault();
      const token = input.value.trim();
      if (!token) return;
      if (!/^[\x21-\x7e]+$/.test(token)) {
        error.textContent = '令牌格式无效，请检查是否误粘入了空格或非 ASCII 字符。';
        input.focus();
        return;
      }
      submit.disabled = true;
      error.textContent = '';
      try {
        const response = await fetch('/api/auth/session', {
          method: 'POST',
          headers: { Authorization: `Bearer ${token}` },
          credentials: 'same-origin',
        });
        input.value = '';
        if (!response.ok) {
          error.textContent = response.status === 401 ? '令牌无效，请重试。' : `登录失败：HTTP ${response.status}`;
          input.focus();
          return;
        }
        close();
      } catch (err) {
        input.value = '';
        error.textContent = '无法连接 FnTools 服务：' + err.message;
      } finally {
        submit.disabled = false;
      }
    };
    if (authInfo?.token_file) {
      tokenFile.textContent = `令牌文件：${authInfo.token_file}`;
    } else {
      fetch('/api/auth/status', { credentials: 'same-origin' })
        .then(response => response.ok ? response.json() : null)
        .then(info => { if (info?.token_file && mask.isConnected) tokenFile.textContent = `令牌文件：${info.token_file}`; })
        .catch(() => {});
    }
  }).finally(() => { adminLoginPromise = null; });
  return adminLoginPromise;
}
// 写操作（POST/DELETE）进行中时，顶部显示细进度条，长任务不再「点了没反应」
let busyCount = 0;
const trackBusy = async (opts, run) => {
  const write = /^(POST|DELETE|PUT)$/i.test(opts.method || 'GET');
  if (!write) return run();
  const bar = document.getElementById('busy-bar');
  busyCount += 1; bar?.classList.add('on');
  try { return await run(); }
  finally { if (--busyCount <= 0) { busyCount = 0; bar?.classList.remove('on'); } }
};
const api = async (path, opts = {}, retryAuth = true) => {
  const res = await trackBusy(opts, () => fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    credentials: 'same-origin',
    ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  }));
  if (res.status === 401 && retryAuth) {
    const auth = await fetch('/api/auth/status', { credentials: 'same-origin' })
      .then(response => response.ok ? response.json() : null).catch(() => null);
    if (auth?.required) {
      await requestAdminSession(auth);
      return api(path, opts, false);
    }
  }
  const text = await res.text();
  let data;
  try { data = JSON.parse(text); } catch { data = { raw: text }; }
  if (!res.ok) {
    const detail = data?.error || data?.message || data?.data?.error || data?.data?.message || `HTTP ${res.status}`;
    const err = new Error(detail);
    err.status = res.status;
    throw err;
  }
  return data;
};
const toast = (msg, kind = '') => {
  const el = document.createElement('div');
  el.className = kind; el.textContent = msg;
  $('#toast').appendChild(el);
  setTimeout(() => el.remove(), 4600);
};

/* ---------- 自定义确认弹窗 ---------- */
function askConfirm(opts = {}) {
  const {
    title = '请确认',
    desc = '',
    list = [],
    note = '',
    danger = false,
    confirmText = '确定',
    cancelText = '取消',
  } = typeof opts === 'string' ? { title: opts } : opts;

  return new Promise((resolve) => {
    const mask = document.createElement('div');
    mask.className = 'confirm-mask';

    const panel = document.createElement('div');
    panel.className = 'confirm-panel' + (danger ? ' danger' : '');
    const titleEl = document.createElement('h3');
    titleEl.textContent = title;
    panel.appendChild(titleEl);

    if (desc) {
      const p = document.createElement('p');
      p.className = 'cf-desc';
      p.textContent = desc;
      panel.appendChild(p);
    }
    if (list.length) {
      const ul = document.createElement('ul');
      ul.className = 'cf-list';
      for (const item of list) {
        const li = document.createElement('li');
        li.textContent = item;
        ul.appendChild(li);
      }
      panel.appendChild(ul);
    }
    if (note) {
      const div = document.createElement('div');
      div.className = 'cf-note';
      div.textContent = note;
      panel.appendChild(div);
    }

    const actions = document.createElement('div');
    actions.className = 'cf-actions';
    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'btn';
    cancelBtn.textContent = cancelText;
    const okBtn = document.createElement('button');
    okBtn.className = 'btn ' + (danger ? 'danger' : 'primary');
    okBtn.textContent = confirmText;
    actions.append(cancelBtn, okBtn);
    panel.appendChild(actions);
    mask.appendChild(panel);

    const close = attachModalBehavior(mask, {
      label: title,
      markInert: false,
      useDocumentKeydown: true,
      focusables: () => [cancelBtn, okBtn],
      initialFocus: okBtn,
      onClose: (result = false) => resolve(Boolean(result)),
      onKeyExtra: (e, doClose) => {
        if (e.key === 'Enter' && !e.shiftKey) {
          e.preventDefault();
          doClose(document.activeElement !== cancelBtn);
          return true;
        }
      },
    });
    cancelBtn.onclick = () => close(false);
    okBtn.onclick = () => close(true);
  });
}
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const safeRemoteImageUrl = (value) => {
  try {
    const url = new URL(String(value), location.href);
    return /^(https?:)$/.test(url.protocol) ? url.href : null;
  } catch { return null; }
};

let PATCHES = [], CONFIG = {};
const configEnabled = (key) => CONFIG[key] === true || CONFIG[key] === 'true';

/* ---------- 图标 ----------
   统一的线条图标（内联 SVG，不依赖外网字体；也不用 emoji —— 不同系统上 emoji 长得不一样）。 */
const ICONS = {
  film: '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M7 3v18M17 3v18M3 7.5h4M3 12h18M3 16.5h4M17 7.5h4M17 16.5h4"/>',
  music: '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
  box: '<path d="M21 8 12 3 3 8v8l9 5 9-5z"/><path d="m3 8 9 5 9-5M12 13v8"/>',
  shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/>',
  logs: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M16 13H8M16 17H8M10 9H8"/>',
  settings: '<path d="M21 4h-7M10 4H3M21 12h-9M8 12H3M21 20h-5M12 20H3M14 2v4M8 10v4M16 18v4"/>',
  refresh: '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>',
  userX: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="m17 8 5 5M22 8l-5 5"/>',
  image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.09-3.09a2 2 0 0 0-2.82 0L6 21"/>',
  portrait: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="12" cy="10" r="3"/><path d="M7 21v-1a5 5 0 0 1 10 0v1"/>',
  tag: '<path d="M12.59 2.59A2 2 0 0 0 11.17 2H4a2 2 0 0 0-2 2v7.17a2 2 0 0 0 .59 1.41l8.83 8.83a2 2 0 0 0 2.83 0l7.17-7.17a2 2 0 0 0 0-2.83z"/><circle cx="7.5" cy="7.5" r="1.5"/>',
  users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>',
  docker: '<path d="M4 13h16v3a4 4 0 0 1-4 4H8a4 4 0 0 1-4-4z"/><path d="M7 13V9h3v4M11 13V9h3v4M15 13V9h3v4M11 8V5h3v3"/>',
  chevron: '<path d="m6 9 6 6 6-6"/>',
  home: '<path d="M3 11 12 3l9 8"/><path d="M5 10v10h5v-6h4v6h5V10"/>',
};
const icon = (name, size = 18) =>
  `<svg viewBox="0 0 24 24" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ICONS.box}</svg>`;

/* 静态元素上的 data-icon 占位（侧栏系统入口、设置卡片、刷新按钮） */
function hydrateIcons(root = document) {
  root.querySelectorAll('[data-icon]').forEach(el => {
    if (el.dataset.iconDone) return;
    el.dataset.iconDone = '1';
    el.insertAdjacentHTML('afterbegin', icon(el.dataset.icon, el.classList.contains('icon-btn') ? 16 : 18));
  });
}
hydrateIcons();

