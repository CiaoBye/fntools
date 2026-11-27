/* ---------- 启动流程：服务未就绪时保持可见状态并自动重试 ----------
   场景：应用安装/升级（或服务重启）期间，桌面 iframe 已经打开了本页面，
   此时本地服务尚未监听，/api/* 会连接失败或返回 5xx。
   旧实现是裸的 await，首调失败即静默中止 —— 页面停在只有外壳的「白屏」。
   现在改为：可见的启动态 → 失败提示 + 自动重试 → 成功后淡出。 */
let bootTimer = null;
let bootAttempts = 0;
let bootRunning = false;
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
  // 数据已渲染完整时一次性切换，避免「已就绪」闪一下又渐隐。
  mask.classList.add('is-hidden');
}

/* ---------- 版本漂移监视：装好新版本但服务仍是旧代码 ----------
   飞牛装完新包会自行拉起服务，可能与升级回调里的重启互相覆盖，
   结果进程仍加载旧代码：应用中心显示新版本，面板却还是旧版本号。
   服务端有自愈线程（检测到代码指纹变化即重启），但自愈有轮询间隔，
   用户在这个窗口里打开面板就会看到「需要重启」—— 长得像出错了。
   这里改成：发现漂移先给一句「正在自动应用」的轻提示并自动重启，
   只有自动重启迟迟不生效时才把按钮交回给用户。 */
let versionTimer = null;
let driftAutoApplied = false;      // 本轮漂移是否已自动处理过

/** 漂移提示条。state='auto' 正在自动应用；'manual' 需要用户介入。 */
function showVersionBanner(runningVersion, codeVersion, state) {
  const auto = state !== 'manual';
  let bar = $('#version-banner');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'version-banner';
    bar.style.cssText = [
      'position:sticky', 'top:0', 'z-index:60',
      'display:flex', 'align-items:center', 'justify-content:center', 'gap:12px',
      'flex-wrap:wrap', 'padding:10px 16px',
      'background:var(--warn-subtle)', 'border-bottom:1px solid var(--warn)',
      'color:var(--fg)', 'font-size:13px',
    ].join(';');
    document.body.insertBefore(bar, document.body.firstChild);
  }
  const html = auto
    ? `<span>⏳ 正在自动应用新版本 <b>v${esc(codeVersion)}</b>…</span>
       <span class="muted">服务重启期间无需操作，恢复后页面会自动刷新。</span>`
    : `<span>⚠️ 已安装新版本 <b>v${esc(codeVersion)}</b>，但服务仍在运行 v${esc(runningVersion)}。</span>
       <span class="muted">自动重启未生效，可点右侧按钮手动重启。</span>
       <button class="btn primary btn-sm" id="version-restart-btn">↻ 立即重启服务</button>`;
  if (bar.dataset.state === state && bar.innerHTML === html) return;
  bar.dataset.state = state;
  bar.innerHTML = html;
  if (!auto) $('#version-restart-btn').onclick = (e) => manualRestart(e.currentTarget, codeVersion);
}

/** 请求重启并等待新版本上线，成功后整页刷新以加载新的前端资源。 */
async function restartAndWait(btn, codeVersion) {
  try {
    await api('/api/restart', { method: 'POST', body: {} });
  } catch (err) {
    // 服务可能重启得很快、连接被直接掐断，这属于预期情况，继续等待即可
  }
  // 最多等 40 秒；服务起不来时把入口交回用户
  for (let i = 0; i < 40; i++) {
    await new Promise(r => setTimeout(r, 1000));
    try {
      const res = await fetch('/api/health', { cache: 'no-store' });
      const health = await res.json();
      if (health.version === codeVersion) {
        location.reload();
        return true;
      }
    } catch (err) { /* 服务尚未恢复，继续等待 */ }
  }
  if (btn) { btn.disabled = false; btn.textContent = '↻ 立即重启服务'; }
  return false;
}

async function manualRestart(btn, codeVersion) {
  btn.disabled = true;
  btn.textContent = '正在重启…';
  toast('服务正在重启，页面将在恢复后自动刷新', 'ok');
  if (!await restartAndWait(btn, codeVersion)) {
    toast('重启后版本仍未切换，请到应用中心停用再启用一次', 'err');
  }
}

function hideVersionBanner() {
  const bar = $('#version-banner');
  if (bar) bar.remove();
}

let versionVisibilityHandler = null;
function startVersionWatch() {
  clearInterval(versionTimer);
  if (versionVisibilityHandler) document.removeEventListener('visibilitychange', versionVisibilityHandler);
  const poll = async () => {
    if (document.hidden) return;
    let health;
    try {
      health = await api('/api/health');
    } catch (err) {
      return;                       // 服务重启中，忽略本轮
    }
    const drifted = health.restart_required && health.code_version &&
      health.code_version !== health.version;
    if (!drifted) {
      driftAutoApplied = false;
      hideVersionBanner();
      return;
    }
    if (driftAutoApplied) {
      // 已经自动重启过一次仍未切换：多半是自愈和平台重启互相打架，
      // 不再无限重试，把决定权交回用户。
      showVersionBanner(health.version, health.code_version, 'manual');
      return;
    }
    driftAutoApplied = true;
    showVersionBanner(health.version, health.code_version, 'auto');
    const target = health.code_version;
    // 先给服务端自愈线程几秒钟（它会在指纹变化后主动重启）；
    // 仍然没动静才由前端补一次，避免两端同时重启造成端口争抢。
    setTimeout(async () => {
      try {
        const h = await api('/api/health');
        if (!h.restart_required || h.code_version === h.version) return;
      } catch (err) {
        return;                     // 正在重启，说明自愈已生效
      }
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
  let ok = false;
  let reason = '';
  try {
    CONFIG = await api('/api/config');
    renderConfigForm();
    await loadPatches();
    await loadEnv();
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
  if ($('#boot-mask').classList.contains('is-hidden')) return;  // 已进入主界面，不打扰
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
  clearTimeout(bootTimer);
  bootAttempts = 0;
  const mask = $('#boot-mask');
  mask.classList.remove('is-error');
  mask.classList.add('is-loading');
  $('#boot-title').textContent = '飞牛工具箱正在启动…';
  $('#boot-desc').textContent = '正在重新连接本地服务…';
  $('#boot-retry').classList.add('hidden');
  boot();
};

boot();
