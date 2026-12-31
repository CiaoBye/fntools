let bootTimer = null, bootAttempts = 0, bootRunning = false, versionTimer = null, driftAutoTimer = null, driftAutoApplied = false, driftPhase = '', driftRestarting = false, versionVisibilityHandler = null, updatePollTimer = null, lastUpdateStatus = null;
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
  clearTimeout(driftAutoTimer); driftAutoTimer = null; driftRestarting = true;
  btn.disabled = true; btn.textContent = '正在重启…';
  toast('服务正在重启，页面将在恢复后自动刷新', 'ok');
  const ok = await restartAndWait(btn, codeVersion); driftRestarting = false;
  if (!ok) { driftPhase = 'manual'; toast('重启后版本仍未切换，请到应用中心停用再启用一次', 'err'); }
}

function hideVersionBanner() { $('#version-banner')?.remove(); document.documentElement.classList.remove('has-version-banner'); }

function startVersionWatch() {
  clearInterval(versionTimer); clearTimeout(driftAutoTimer); driftAutoTimer = null;
  if (versionVisibilityHandler) document.removeEventListener('visibilitychange', versionVisibilityHandler);
  const poll = async () => {
    if (document.hidden) return;
    let health;
    try { health = await api('/api/health'); } catch (_) { return; }
    const drifted = health.restart_required && health.code_version && health.code_version !== health.version;
    if (!drifted) { clearTimeout(driftAutoTimer); driftAutoTimer = null; driftAutoApplied = driftRestarting = false; driftPhase = ''; hideVersionBanner(); return; }
    if (driftAutoApplied) { if (driftPhase === 'manual' && !driftRestarting) showVersionBanner(health.version, health.code_version, 'manual'); return; }
    driftAutoApplied = true; driftPhase = 'auto'; showVersionBanner(health.version, health.code_version, 'auto');
    const runningVer = health.version, target = health.code_version;
    driftAutoTimer = setTimeout(async () => {
      driftAutoTimer = null;
      try { const h = await api('/api/health'); if (!h.restart_required || h.code_version === h.version) return; } catch (_) { return; }
      driftRestarting = true; const ok = await restartAndWait(null, target); driftRestarting = false;
      if (!ok) { driftPhase = 'manual'; showVersionBanner(runningVer, target, 'manual'); }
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
    refreshUpdateStatus();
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

function formatReleaseNotesHtml(raw) {
  const inline = (s) => esc(s).replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>').replace(/`([^`]+)`/g, '<code>$1</code>');
  const items = String(raw || '').split(/\r?\n/).map(l => l.trim()).filter(l => l && !/^#{1,6}\s*/.test(l)).map(l => l.replace(/^[-*•]\s+/, ''));
  return items.length ? `<ul>${items.map(l => `<li>${inline(l)}</li>`).join('')}</ul>` : '';
}

function renderUpdateStatus(st) {
  if (!st) return;
  lastUpdateStatus = st;
  const badge = $('#upd-badge'), desc = $('#upd-desc'), notes = $('#upd-notes'), msg = $('#upd-msg');
  const applyBtn = $('#btn-upd-apply'), link = $('#upd-release-link'), pill = $('#ver-update');
  const busy = st.phase === 'downloading' || st.phase === 'installing';
  if (pill) {
    pill.classList.toggle('hidden', !st.has_update);
    pill.textContent = st.has_update ? `v${st.latest_version}` : '有更新';
  }
  if (!badge) return;
  badge.className = 'badge ' + (busy ? 'warn' : st.has_update ? 'ok' : 'off');
  badge.textContent = busy ? '升级中…' : st.has_update ? `新版本 v${st.latest_version}` : (st.is_ahead ? '本地领先' : (st.latest_version ? '已是最新' : '未检查'));
  if (desc) {
    const bits = [`当前 v${st.current_version}`];
    if (st.latest_version) bits.push(st.is_ahead ? `高于远端最新 v${st.latest_version}` : `最新 v${st.latest_version}`);
    else if (st.repo) bits.push(`来源 ${st.repo}`);
    if (st.checked_at) bits.push(`检查于 ${st.checked_at}`);
    desc.textContent = bits.join(' · ');
  }
  if (notes) {
    const html = st.has_update && st.release_notes ? formatReleaseNotesHtml(st.release_notes) : '';
    notes.classList.toggle('hidden', !html);
    notes.innerHTML = html;
  }
  if (link) {
    const safeUrl = st.release_url && safeRemoteImageUrl(st.release_url);
    link.classList.toggle('hidden', !safeUrl);
    if (safeUrl) link.href = safeUrl;
  }
  if (applyBtn) {
    applyBtn.classList.toggle('hidden', !st.has_update);
    applyBtn.disabled = busy || !st.can_self_update || !st.has_asset;
    applyBtn.textContent = busy ? '正在升级…' : `一键升级到 v${st.latest_version || ''}`;
    applyBtn.title = !st.can_self_update ? (st.self_update_reason || '') : (!st.has_asset ? '该版本未附带安装包' : '');
  }
  if (msg) {
    const rawMsg = st.message || '', stale = st.phase === 'idle' && /^已升级至\s+v([\d.]+)/.exec(rawMsg);
    const cleanMsg = stale && stale[1] !== st.current_version ? '' : rawMsg;
    const text = st.error || cleanMsg || (!st.can_self_update && st.has_update ? st.self_update_reason : '');
    msg.className = 'test-result' + (st.error ? ' err' : (text ? ' ok' : ''));
    msg.textContent = text;
  }
  if (busy && st.target_version) watchUpgradeProgress(st.target_version);
}

async function refreshUpdateStatus() {
  try { renderUpdateStatus(await api('/api/update/status')); } catch (_) {}
}

function watchUpgradeProgress(targetVersion) {
  if (updatePollTimer) return;
  showVersionBanner('', targetVersion, 'auto');
  let ticks = 0;
  updatePollTimer = setInterval(async () => {
    ticks += 1;
    try {
      const health = await (await fetch('/api/health', { cache: 'no-store' })).json();
      if (health.version === targetVersion) { clearInterval(updatePollTimer); updatePollTimer = null; location.reload(); return; }
      const st = await api('/api/update/status');
      renderUpdateStatus(st);
      if (st.phase === 'error' || (st.phase === 'idle' && ticks > 2)) {
        clearInterval(updatePollTimer); updatePollTimer = null; hideVersionBanner();
        if (st.error) toast(st.error, 'err');
      }
    } catch (_) {}
    if (ticks >= 120) { clearInterval(updatePollTimer); updatePollTimer = null; hideVersionBanner(); toast('等待升级恢复超时，请刷新页面确认版本', 'warn'); }
  }, 1500);
}

$('#ver-update')?.addEventListener('click', () => { navigate('config'); $('#setting-update')?.scrollIntoView({ behavior: 'smooth', block: 'start' }); });
$('#btn-upd-check')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true; btn.textContent = '检查中…';
  try {
    const st = await api('/api/update/check', { method: 'POST', body: {} });
    renderUpdateStatus(st);
    toast(st.error ? st.error : (st.has_update ? `发现新版本 v${st.latest_version}` : (st.is_ahead ? `当前 v${st.current_version} 高于远端最新 v${st.latest_version}` : `当前 v${st.current_version} 已是最新`)), st.error ? 'err' : 'ok');
  } catch (err) { toast(err.message || '检查更新失败', 'err'); }
  finally { btn.disabled = false; btn.textContent = '检查更新'; }
});
$('#btn-upd-apply')?.addEventListener('click', async (e) => {
  const btn = e.currentTarget, prevText = btn.textContent, target = lastUpdateStatus?.latest_version;
  if (!target) return;
  const ok = await askConfirm({
    title: `升级到 FnTools v${target}`, desc: `将从 GitHub 下载 v${target} 安装包并校验 SHA-256 后自动安装。`,
    list: ['现有配置、备份与补丁启用状态会完整保留', '安装过程中服务会短暂重启约 15 秒，完成后页面自动刷新'],
    confirmText: '开始升级', cancelText: '暂不升级',
  });
  if (!ok) return;
  btn.disabled = true; btn.textContent = '启动中…';
  try {
    const st = await api('/api/update/apply', { method: 'POST', body: {} }); renderUpdateStatus(st);
    toast(st.ok ? `已开始升级至 v${target}` : (st.error || '无法启动升级'), st.ok ? 'ok' : 'err');
    if (!st.ok) { btn.disabled = false; btn.textContent = prevText; await refreshUpdateStatus(); }
  } catch (err) { btn.disabled = false; btn.textContent = prevText; toast(err.message || '启动升级失败', 'err'); await refreshUpdateStatus(); }
});

const THEME_KEY = 'fntools.theme', RAIL_KEY = 'fntools.rail';
const _themeMql = window.matchMedia?.('(prefers-color-scheme: light)');
function effectiveTheme() {
  const mode = document.documentElement.dataset.theme;
  if (mode === 'light' || mode === 'dark') return mode;
  return _themeMql?.matches ? 'light' : 'dark';
}
function applyThemeMode(mode) {
  if (mode === 'light' || mode === 'dark') document.documentElement.dataset.theme = mode;
  else delete document.documentElement.dataset.theme;
  try { (mode === 'light' || mode === 'dark') ? localStorage.setItem(THEME_KEY, mode) : localStorage.removeItem(THEME_KEY); } catch (_) {}
  syncThemeControl();
}
function syncThemeControl() {
  const mode = document.documentElement.dataset.theme || 'auto', eff = effectiveTheme(), btn = $('#btn-theme');
  if (btn) {
    const toLight = eff === 'dark';
    btn.innerHTML = icon(toLight ? 'sun' : 'moon', 16);
    btn.title = toLight ? '切换为日间模式' : '切换为夜间模式';
    btn.setAttribute('aria-label', btn.title);
  }
  document.querySelectorAll('#theme-seg [data-theme-opt]').forEach(b => b.setAttribute('aria-checked', String(b.dataset.themeOpt === mode)));
}
function syncRailControl() {
  const btn = $('#btn-rail');
  if (btn) btn.title = document.documentElement.classList.contains('rail-collapsed') ? '展开侧栏' : '收起侧栏';
}
$('#btn-theme')?.addEventListener('click', () => applyThemeMode(effectiveTheme() === 'dark' ? 'light' : 'dark'));
$('#theme-seg')?.addEventListener('click', (e) => {
  const opt = e.target.closest('[data-theme-opt]');
  if (opt) applyThemeMode(opt.dataset.themeOpt);
});
_themeMql?.addEventListener?.('change', syncThemeControl);
$('#btn-rail')?.addEventListener('click', () => {
  const collapsed = document.documentElement.classList.toggle('rail-collapsed');
  syncRailControl();
  try { collapsed ? localStorage.setItem(RAIL_KEY, '1') : localStorage.removeItem(RAIL_KEY); } catch (_) {}
});
syncThemeControl();
syncRailControl();
boot();
