let bootTimer = null, bootAttempts = 0, bootRunning = false, versionTimer = null, driftAutoApplied = false, versionVisibilityHandler = null;
const BOOT_MAX_ATTEMPTS = 6;

function showBootError(msg) {
  const mask = $('#boot-mask');
  if (!mask || mask.classList.contains('is-hidden')) return;
  mask.classList.remove('is-loading');
  mask.classList.add('is-error');
  $('#boot-title').textContent = '本地服务尚未就绪';
  $('#boot-desc').textContent = msg;
  $('#boot-retry').classList.remove('hidden');
}

function hideBootMask() {
  const mask = $('#boot-mask');
  if (!mask || mask.classList.contains('is-hidden')) return;
  clearTimeout(bootTimer);
  mask.classList.add('is-hidden');
}

function showVersionBanner(runningVersion, codeVersion, state) {
  const auto = state !== 'manual';
  let bar = $('#version-banner');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'version-banner';
    bar.className = 'version-banner';
    document.body.insertBefore(bar, document.body.firstChild);
  }
  document.documentElement.classList.add('has-version-banner');
  const html = auto
    ? `<span>正在自动应用新版本 <b>v${esc(codeVersion)}</b>…</span><span class="muted">服务重启期间无需操作，恢复后页面会自动刷新。</span>`
    : `<span>已安装新版本 <b>v${esc(codeVersion)}</b>，但服务仍在运行 v${esc(runningVersion)}。</span><span class="muted">自动重启未生效，可点右侧按钮手动重启。</span><button class="btn primary btn-sm" id="version-restart-btn">立即重启服务</button>`;
  if (bar.dataset.state === state && bar.innerHTML === html) return;
  bar.dataset.state = state;
  bar.innerHTML = html;
  if (!auto) $('#version-restart-btn').onclick = (e) => manualRestart(e.currentTarget, codeVersion);
}

async function restartAndWait(btn, codeVersion) {
  try { await api('/api/restart', { method: 'POST', body: {} }); } catch (_) {}
  for (let i = 0; i < 40; i++) {
    await new Promise(r => setTimeout(r, 1000));
    try {
      const health = await (await fetch('/api/health', { cache: 'no-store' })).json();
      if (health.version === codeVersion) { location.reload(); return true; }
    } catch (_) {}
  }
  if (btn) { btn.disabled = false; btn.textContent = '立即重启服务'; }
  return false;
}

async function manualRestart(btn, codeVersion) {
  btn.disabled = true; btn.textContent = '正在重启…';
  toast('服务正在重启，页面将在恢复后自动刷新', 'ok');
  if (!await restartAndWait(btn, codeVersion)) toast('重启后版本仍未切换，请到应用中心停用再启用一次', 'err');
}

function hideVersionBanner() { $('#version-banner')?.remove(); document.documentElement.classList.remove('has-version-banner'); }

function startVersionWatch() {
  clearInterval(versionTimer);
  if (versionVisibilityHandler) document.removeEventListener('visibilitychange', versionVisibilityHandler);
  const poll = async () => {
    if (document.hidden) return;
    let health;
    try { health = await api('/api/health'); } catch (_) { return; }
    const drifted = health.restart_required && health.code_version && health.code_version !== health.version;
    if (!drifted) { driftAutoApplied = false; hideVersionBanner(); return; }
    if (driftAutoApplied) { showVersionBanner(health.version, health.code_version, 'manual'); return; }
    driftAutoApplied = true;
    showVersionBanner(health.version, health.code_version, 'auto');
    const target = health.code_version;
    setTimeout(async () => {
      try {
        const h = await api('/api/health');
        if (!h.restart_required || h.code_version === h.version) return;
      } catch (_) { return; }
      await restartAndWait(null, target);
    }, 8000);
  };
  versionVisibilityHandler = () => { if (!document.hidden) poll(); };
  document.addEventListener('visibilitychange', versionVisibilityHandler);
  poll();
  versionTimer = setInterval(poll, 5000);
}

async function boot() {
  if (bootRunning) return;
  bootRunning = true;
  let ok = false, reason = '';
  try {
    const [config, patches] = await Promise.all([api('/api/config'), api('/api/patches'), loadEnv().catch(() => {})]);
    CONFIG = config;
    renderConfigForm();
    await loadPatches(patches);
    ok = true;
  } catch (err) {
    reason = (err && err.message) || '无法连接本地服务';
  }
  bootRunning = false;
  if (ok) {
    bootAttempts = 0;
    hideBootMask();
    startVersionWatch();
    return;
  }
  if ($('#boot-mask').classList.contains('is-hidden')) return;
  bootAttempts += 1;
  const cancelledAuth = reason === '管理登录已取消';
  const retrying = !cancelledAuth && bootAttempts < BOOT_MAX_ATTEMPTS;
  const prefix = cancelledAuth ? '管理登录已取消。' : (reason ? reason + ' ' : '') + '通常出现在应用安装或升级过程中。';
  showBootError(retrying
    ? `${prefix} 正在自动重试（${bootAttempts}/${BOOT_MAX_ATTEMPTS}），或点击下方按钮立即重试。`
    : `${prefix} 可点击下方按钮重试，或稍后刷新页面。`);
  if (retrying) bootTimer = setTimeout(boot, 2500);
}

$('#boot-retry').onclick = () => {
  clearTimeout(bootTimer); bootAttempts = 0;
  const mask = $('#boot-mask');
  mask.classList.remove('is-error'); mask.classList.add('is-loading');
  $('#boot-title').textContent = '飞牛工具箱正在启动…';
  $('#boot-desc').textContent = '正在重新连接本地服务…';
  $('#boot-retry').classList.add('hidden');
  boot();
};

boot();
