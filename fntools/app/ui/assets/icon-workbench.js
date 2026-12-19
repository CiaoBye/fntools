const DOCKER_PATCH = '/api/patch-custom/docker-icon-manager', APPICON_PATCH = '/api/patch-custom/fnos-app-icons', COMPOSE_PATCH = '/api/patch-custom/compose-icons';
const isLocalDockerSource = (source) => { const s = String(source || ''); return s === 'docker' || s === 'upload' || s === 'url' || s === 'reuse' || s.startsWith('auto-'); };
const dockerIconUrl = (source, name, slug = '', ver = '') => {
  const s = String(source || '');
  const src = (s === 'docker' || s === 'upload' || s === 'url' || s === 'reuse' || s.startsWith('auto-')) ? 'docker' : s;
  return `/api/docker-icon?source=${encodeURIComponent(src)}&name=${encodeURIComponent(src === 'docker' ? (slug || name) : name)}${ver ? '&v=' + encodeURIComponent(ver) : ''}`;
};
const SAFE_IMAGE_DATA_URL_RE = /^data:image\/(png|jpeg|webp|x-icon|svg\+xml);base64,[A-Za-z0-9+/=]+$/;
const isSafeImageDataUrl = (u) => typeof u === 'string' && u.length <= 7 * 1024 * 1024 && SAFE_IMAGE_DATA_URL_RE.test(u);
const dataUrlToPngBase64 = (dataUrl, size = 256) => new Promise((resolve, reject) => {
  if (!isSafeImageDataUrl(dataUrl)) { reject(new Error('不支持的图标数据格式或体积超限')); return; }
  const img = new Image();
  img.onload = () => {
    try {
      const iw = img.naturalWidth || img.width || size, ih = img.naturalHeight || img.height || size;
      if (iw > 4096 || ih > 4096) { reject(new Error(`源图尺寸过大（${iw}×${ih}），已拒绝转换`)); return; }
      const canvas = Object.assign(document.createElement('canvas'), { width: size, height: size }), ctx = canvas.getContext('2d');
      if (!ctx) { reject(new Error('无法创建画布')); return; }
      const scale = Math.min(size / iw, size / ih), dw = Math.max(1, Math.round(iw * scale)), dh = Math.max(1, Math.round(ih * scale));
      ctx.clearRect(0, 0, size, size); ctx.drawImage(img, Math.round((size - dw) / 2), Math.round((size - dh) / 2), dw, dh);
      const b64 = canvas.toDataURL('image/png').split(',')[1] || '';
      if (!b64) { reject(new Error('PNG 转换失败')); return; }
      resolve(b64);
    } catch (err) { reject(err); }
  };
  img.onerror = () => reject(new Error('浏览器无法解码该图标格式'));
  img.src = dataUrl;
});
const appIconUrl = (appid, ver = '') => `/api/docker-icon?source=app&name=${encodeURIComponent(appid)}${ver ? '&v=' + encodeURIComponent(ver) : ''}`;
const composeIconUrl = (project, ver = '') => `/api/docker-icon?source=compose&name=${encodeURIComponent(project)}${ver ? '&v=' + encodeURIComponent(ver) : ''}`;

let dockerCacheTimer = null, iconWb = null, dockerAutoRunning = false;

function renderDockerCacheProgress(st) {
  const els = document.querySelectorAll('[data-cache-progress]');
  if (!els.length) return;
  const cached = st.cached_by_source?.hd ?? st.cached_total ?? 0, total = st.library?.hd || 0;
  els.forEach(el => {
    if (st.running) {
      el.textContent = `下载中 ${st.done}/${st.total}（${st.total ? Math.round(st.done * 100 / st.total) : 0}%${st.failed ? ` · 失败 ${st.failed}` : ''}）`;
      el.classList.add('ic-cache-running'); el.classList.remove('ic-cache-idle');
    } else if (total) {
      el.textContent = `已缓存 ${cached}/${total}${st.message ? ' · ' + st.message : ''}`;
      el.classList.remove('ic-cache-running'); el.classList.add('ic-cache-idle');
    } else {
      el.textContent = ''; el.classList.remove('ic-cache-running', 'ic-cache-idle');
    }
  });
}

function watchDockerCache() {
  clearInterval(dockerCacheTimer);
  dockerCacheTimer = setInterval(async () => {
    try {
      const st = await api(`${DOCKER_PATCH}/cache-status`);
      renderDockerCacheProgress(st);
      if (!st.running) { clearInterval(dockerCacheTimer); dockerCacheTimer = null; toast(st.message || '图标库下载完成', st.failed ? 'warn' : 'ok'); }
    } catch (_) { clearInterval(dockerCacheTimer); dockerCacheTimer = null; }
  }, 2000);
}

async function dockerCacheAll() {
  const st = await api(`${DOCKER_PATCH}/cache-status`);
  if (st.running) { toast(`正在下载图标库：${st.done}/${st.total}`, ''); watchDockerCache(); return; }
  const total = st.library?.hd || 0, cached = st.cached_by_source?.hd || 0;
  if (total && cached >= total) { toast(`图标库已全部缓存（${cached} 个）`, 'ok'); return; }
  if (!await askConfirm({ title: '下载图标库到本地', desc: `后台下载 ${total} 个高清图标（已有 ${cached} 个会跳过），完成后浏览更快。`, confirmText: '开始下载' })) return;
  const started = await api(`${DOCKER_PATCH}/cache-all`, { method: 'POST', body: {} });
  renderDockerCacheProgress(started); toast(`已开始后台下载（${started.total} 个）`, 'ok'); watchDockerCache();
}

async function dockerAutoMatch() {
  if (dockerAutoRunning || iconWb?.isBusy?.()) return false;
  dockerAutoRunning = true; const ctrl = iconWb;
  try {
    let plan; ctrl?.setExternalBusy?.(true, '正在分析可自动匹配的镜像…', 0, 1);
    try { plan = await api(`${DOCKER_PATCH}/auto-plan`, { method: 'POST', body: { only_missing: true } }); } finally { ctrl?.setExternalBusy?.(false); }
    const matched = (plan.plan || []).filter(p => p.match);
    if (!matched.length) { toast('没有可自动匹配的未设图镜像', 'warn'); return false; }
    if (!await askConfirm({ title: '一键自动匹配图标', desc: `为 ${matched.length} 个未设图镜像匹配并应用图标（容器与 Compose 自动复用）。`, list: matched.slice(0, 12).map(p => `${p.image} → ${p.match.label}`), note: matched.length > 12 ? `仅展示前 12 项，共 ${matched.length} 项。` : '', confirmText: '开始替换' }) || ctrl?.isBusy?.()) return false;
    let done = 0, failed = 0;
    for (let i = 0; i < matched.length; i++) {
      const item = matched[i]; ctrl?.setExternalBusy?.(true, `正在自动匹配 ${i + 1} / ${matched.length}…`, i, matched.length);
      try { await api(`${DOCKER_PATCH}/assign`, { method: 'POST', body: { slug: item.slug, source: item.match.source, name: item.match.name } }); done++; } catch (_) { failed++; }
    }
    toast(`自动匹配完成：成功 ${done} 个${failed ? `，失败 ${failed} 个` : ''}`, failed ? 'warn' : 'ok');
    if (done > 0) { if (ctrl?.onAutoMatchApplied) await ctrl.onAutoMatchApplied(); if (currentView.startsWith('group:')) loadPatches().catch(() => {}); }
    return done > 0;
  } finally { ctrl?.setExternalBusy?.(false); dockerAutoRunning = false; }
}

const APP_RECOMMEND_HINTS = {
  'trim.media': 'feiniu-media,emby,jellyfin,影视', 'trim.photos': 'feiniu-photo,immich,mt-photos,相册', 'trim.docker': 'docker',
  'trim.file-manager': 'file-browser,files,网盘', 'trim.download-center': 'transmission,qbittorrent,下载',
  'trim.virtual-machine': 'vmware,kvm,proxmox', 'trim.vm': 'vmware,kvm', 'trim.backup-and-sync': 'feiniu-sync,syncthing,backup',
  'trim.setting': 'settings,feiniu-fnos', 'trim.app-center': 'appstore,feiniu-fnos', 'trim.log-center': 'loggit,grafana',
  'trim.resource-manager': 'beszel,glances,netdata', 'trim.text-editor': 'vscode,code,notepad', 'trim.ai': 'openai,ollama,deepseek',
};

function ensureIconWorkbench() {
  if (iconWb) return iconWb;
  const section = $('#tab-icons'), q = (s) => section.querySelector(s);
  const validTabs = ['images', 'containers', 'compose', 'apps'];
  const TAB_META = {
    images: { label: '镜像', patchId: 'docker-icon-manager', patchName: '镜像与容器图标', searchPh: '筛选镜像…' },
    containers: { label: '容器', patchId: 'docker-icon-manager', patchName: '镜像与容器图标', searchPh: '筛选容器…' },
    compose: { label: 'Compose', patchId: 'compose-icons', patchName: 'Compose 项目图标', searchPh: '筛选项目…' },
    apps: { label: '系统应用', patchId: 'fnos-app-icons', patchName: '系统应用图标', searchPh: '筛选应用…' },
  };
  const EMPTY_THUMB_SVG = '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="4"/></svg>';
  const EMPTY_HERO_SVG = '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="4"/></svg>';

  const alertEl = q('#wb-alert'), paneLeftEl = q('#wb-pane-left'), listEl = q('#wb-list'), listSearchEl = q('#wb-list-search');
  const filterBtn = q('#wb-filter-btn'), filterDotEl = q('#wb-filter-dot'), filterPopEl = q('#wb-filter-pop');
  const danglingSepEl = q('#wb-dangling-sep'), danglingWrapEl = q('#wb-dangling-wrap'), danglingLabelEl = q('#wb-dangling-label'), danglingCbEl = q('#wb-toggle-dangling');
  const selAllBtn = q('#wb-sel-all'), batchFloatEl = q('#wb-batch-float'), batchCountEl = q('#wb-batch-count'), batchCancelEl = q('#wb-batch-cancel');
  const targetEl = q('#wb-target'), probeWrapEl = q('#wb-probe-wrap'), probeLabelEl = q('#wb-probe-label'), probeRowEl = q('#wb-probe-row');
  const recWrapEl = q('#wb-rec-wrap'), recRowEl = q('#wb-rec-row'), libSectionLabelEl = q('#wb-lib-section-label'), gridEl = q('#wb-lib-grid');
  const summaryEl = q('#wb-lib-summary'), pageEl = q('#wb-lib-page'), prevBtn = q('#wb-lib-prev'), nextBtn = q('#wb-lib-next');
  const libSearchEl = q('#wb-lib-search'), toggleImportBtn = q('#wb-toggle-import'), importDrawerEl = q('#wb-import-drawer'), urlInputEl = q('#wb-lib-url');
  const autoDetectBtn = q('#wb-auto-detect'), autoBtn = q('#wb-auto'), settingsBtn = q('#wb-settings-btn'), gearDotEl = q('#wb-gear-dot'), pickerBarEl = q('.ic-picker-bar'), progressEl = q('#wb-progress'), progressTextEl = q('#wb-progress-text'), progressBarEl = q('#wb-progress-bar');

  let activeTab = 'images', composeMounted = true, showDangling = false, listFilter = '', statusFilter = 'all';
  const itemsByTab = { images: [], containers: [], compose: [], apps: [] };
  const loadedByTab = { images: false, containers: false, compose: false, apps: false };
  const currentByTab = { images: null, containers: null, compose: null, apps: null };
  const loadSeqByTab = { images: 0, containers: 0, compose: 0, apps: 0 };
  const selectedKeys = new Set(), recCache = new Map();
  let lib = { q: '', source: 'hd', page: 1, pages: 1, total: 0, items: [] }, libBooted = false, usedIcons = [], usedBooted = false;
  let recItems = [], probeState = { key: '', label: '', items: [] }, libSeq = 0, recSeq = 0, usedSeq = 0, applying = false;
  const busyEls = [targetEl, pickerBarEl, gridEl, recRowEl, probeRowEl, importDrawerEl];
  const setBusy = (on, text = '', done = 0, total = 1) => {
    section.classList.toggle('is-busy', on); section.setAttribute('aria-busy', String(on));
    busyEls.forEach(el => { el.inert = on; });
    progressEl.classList.toggle('hidden', !on);
    if (on) { progressTextEl.textContent = text; progressBarEl.max = Math.max(1, total); progressBarEl.value = done; }
  };

  const isPatchOn = (tab = activeTab) => { const p = PATCHES.find(x => x.meta.id === TAB_META[tab].patchId); return !p || patchEnabled(p); };
  const isDanglingImage = (it) => Boolean(it.fallback) && !it.icon?.assigned && !(it.raw?.used_by?.length);
  const isAppUnmounted = (a) => Boolean(a.overridden || (a.assigned && a.mounted === false));
  const getCurrent = () => currentByTab[activeTab], setCurrent = (it) => { currentByTab[activeTab] = it; };
  const isItemCustom = (it) => it.kind === 'container' ? Boolean(it.custom) : it.kind === 'app' ? Boolean(it.assigned) : Boolean(it.icon?.assigned);
  const isItemUnset = (it) => it.kind === 'image' ? (!it.icon?.assigned && !it.icon?.external)
    : it.kind === 'container' ? (!it.custom && !it.imageIcon && !it.imageExternal)
    : it.kind === 'compose' ? (!it.icon?.assigned && !it.icon?.inherited) : !it.assigned;
  const currentMatchesIcon = (cur, src, name) => {
    if (!cur || !src || !name) return false;
    if (cur.kind === 'image') return Boolean(cur.icon?.assigned && cur.icon.source === src && cur.icon.name === name);
    if (cur.kind === 'container') { const ref = cur.custom ? cur.icon : cur.imageIcon; return Boolean(ref && ref.source === src && ref.name === name); }
    if (cur.kind === 'compose') return cur.icon?.assigned ? (cur.icon.source === src && cur.icon.name === name) : Boolean(cur.icon?.inherited && cur.icon.inherited_source === src && cur.icon.inherited_name === name);
    return cur.kind === 'app' && Boolean(cur.assigned && cur.raw?.source === src && cur.raw?.name === name);
  };

  const imageIconThumb = (ic, slug, isFb = false) => {
    const rawSrc = ic.source || 'hd';
    const useFallback = rawSrc === 'image-fallback' || ((isFb || ic.fallback) && isLocalDockerSource(rawSrc));
    const src = useFallback ? 'image-fallback' : rawSrc;
    const name = src === 'image-fallback' ? (ic.stem || slug || ic.name || '') : (ic.name || '');
    return dockerIconUrl(src, name, slug || '', ic.at || '');
  };

  const itemThumbUrl = (it) => {
    if (!it) return '';
    if (it.kind === 'container') {
      if (it.custom && it.icon) return dockerIconUrl('container', it.icon.stem || it.icon.name || it.containerName, '', it.icon.at || '');
      if (it.imageIcon) return imageIconThumb(it.imageIcon, it.slug, false);
      return it.imageExternal && it.slug ? dockerIconUrl('docker', it.slug, it.slug, '') : '';
    }
    if (it.kind === 'compose') {
      if (it.icon?.assigned && it.icon.exists) return composeIconUrl(it.projectName, it.icon.at || '');
      if (it.icon?.inherited && it.icon.inherited_slug) return dockerIconUrl(it.icon.inherited_fallback ? 'image-fallback' : 'docker', it.icon.inherited_slug, it.icon.inherited_slug, it.icon.inherited_at || '');
      return '';
    }
    if (it.kind === 'app') return appIconUrl(it.appId, it.at || '');
    if (it.icon?.assigned && it.icon.exists) return imageIconThumb(it.icon, it.slug, Boolean(it.fallback || it.raw?.fallback));
    return it.icon?.external && it.slug ? dockerIconUrl('docker', it.slug, it.slug, '') : '';
  };

  section.addEventListener('error', (e) => {
    const img = e.target;
    if (!(img instanceof HTMLImageElement)) return;
    const wrap = img.closest('.ic-t-thumb, .ic-target-preview');
    if (wrap) { wrap.classList.add('is-empty'); wrap.innerHTML = wrap.classList.contains('ic-target-preview') ? EMPTY_HERO_SVG : EMPTY_THUMB_SVG; return; }
    img.classList.add('ic-img-broken');
  }, true);

  const visibleRows = () => {
    const needle = listFilter.trim().toLowerCase();
    return (itemsByTab[activeTab] || []).filter(it => {
      if (activeTab === 'images' && !showDangling && isDanglingImage(it)) return false;
      if (statusFilter === 'unset' && !isItemUnset(it)) return false;
      if (statusFilter === 'custom' && !isItemCustom(it)) return false;
      return !needle || it.title.toLowerCase().includes(needle) || (it.subtitle || '').toLowerCase().includes(needle) || (it.searchExtra || '').toLowerCase().includes(needle);
    });
  };

  const buildHints = (it) => {
    if (!it) return '';
    const hints = [], repoShort = (s) => (s || '').split(':')[0].split('/').pop();
    if (it.kind === 'image') hints.push(repoShort(it.title), it.slug);
    else if (it.kind === 'container') hints.push(it.title, repoShort(it.raw?.image), it.slug);
    else if (it.kind === 'compose') hints.push(it.title, it.projectName, repoShort(it.icon?.inherited_image));
    else if (it.kind === 'app') hints.push(APP_RECOMMEND_HINTS[it.appId], it.title, it.appId?.replace(/^trim[._]/, ''));
    return hints.filter(Boolean).join(',');
  };

  const renderGearDot = () => {
    gearDotEl.classList.toggle('hidden', !['docker-icon-manager', 'compose-icons', 'fnos-app-icons'].some(id => {
      const p = PATCHES.find(x => x.meta.id === id); return p && (!patchEnabled(p) || rowState(p) === 'error');
    }));
  };

  const showAlert = (html, btnSel, handler) => {
    alertEl.classList.remove('hidden'); alertEl.innerHTML = html;
    alertEl.querySelector(btnSel).onclick = handler;
  };

  const renderAlert = () => {
    renderGearDot();
    const meta = TAB_META[activeTab];
    if (!isPatchOn(activeTab)) {
      return showAlert(`<span><b>未开启</b> · 开启「${esc(meta.patchName)}」后可替换图标</span><button class="btn btn-sm primary" id="wb-enable-patch" type="button">立即开启</button>`, '#wb-enable-patch', async () => {
        try {
          const r = await api(`/api/patches/${encodeURIComponent(meta.patchId)}/enable`, { method: 'POST', body: {} });
          toast(r.ok ? `已开启${meta.patchName}` : (r.message || '开启失败'), r.ok ? 'ok' : 'err');
          await loadPatches(); loadedByTab[activeTab] = false; await loadTab(activeTab, true);
        } catch (err) { toast('开启失败：' + err.message, 'err'); }
      });
    }
    if (activeTab === 'compose' && loadedByTab.compose && !composeMounted) {
      return showAlert('<span><b>未挂载</b> · Docker 页面只读挂载未生效</span><button class="btn btn-sm primary" id="wb-remount-compose" type="button">恢复挂载</button>', '#wb-remount-compose', async () => {
        try {
          const r = await api('/api/patches/compose-icons/enable', { method: 'POST', body: {} });
          toast(r.ok ? '已恢复挂载' : (r.message || '挂载失败'), r.ok ? 'ok' : 'err');
          await loadTab('compose', true); loadPatches().catch(() => {});
        } catch (err) { toast('恢复挂载失败：' + err.message, 'err'); }
      });
    }
    if (activeTab === 'apps' && loadedByTab.apps) {
      const unmounted = itemsByTab.apps.filter(isAppUnmounted).length;
      if (unmounted > 0) {
        return showAlert(`<span><b>${unmounted} 个未挂载</b> · 系统更新后需重新挂载图标</span><button class="btn btn-sm primary" id="wb-remount-apps" type="button">恢复挂载</button>`, '#wb-remount-apps', async () => {
          try {
            const res = await api(`${APPICON_PATCH}/reapply`, { method: 'POST', body: { all: true } });
            toast(res.reapplied ? `已恢复 ${res.reapplied} 个挂载` : '无需恢复', res.reapplied ? 'ok' : 'warn');
            await loadTab('apps', true); loadPatches().catch(() => {});
          } catch (err) { toast('恢复挂载失败：' + err.message, 'err'); }
        });
      }
    }
    alertEl.classList.add('hidden'); alertEl.innerHTML = '';
  };

  const renderFilterMenu = () => {
    const danglingCount = activeTab === 'images' ? itemsByTab.images.filter(isDanglingImage).length : 0;
    const showDangRow = activeTab === 'images' && danglingCount > 0;
    danglingSepEl.classList.toggle('hidden', !showDangRow); danglingWrapEl.classList.toggle('hidden', !showDangRow);
    danglingLabelEl.textContent = `无标签镜像 (${danglingCount})`; danglingCbEl.checked = showDangling;
    filterPopEl.querySelectorAll('[data-wb-filter]').forEach(btn => {
      const on = btn.dataset.wbFilter === statusFilter;
      btn.setAttribute('aria-pressed', String(on)); btn.lastElementChild.textContent = on ? '✓' : '';
    });
    filterDotEl.classList.toggle('hidden', statusFilter === 'all' && !(showDangRow && showDangling));
  };

  const mark = (cls, title) => `<span class="ic-state-mark ${cls}" title="${title}" role="img" aria-label="${title}"></span>`;
  const rowMarkHtml = (it) => {
    if (it.kind === 'container') return it.custom ? mark('custom', '容器独立图标') : (it.imageIcon ? mark('inherited', '继承镜像图标') : '');
    if (it.kind === 'compose') return it.icon?.assigned ? mark('custom', '独立图标') : (it.icon?.inherited ? mark('inherited', '继承镜像图标') : '');
    if (it.kind === 'app') return isAppUnmounted(it) ? mark('warn', '未挂载') : (it.assigned ? mark('custom', '已替换') : '');
    return it.icon?.overridden ? mark('warn', '已被系统覆盖') : it.icon?.assigned ? mark('custom', '已替换') : it.icon?.external ? mark('ext', '外部已有图标') : '';
  };

  const syncListSelectionState = () => {
    const cur = getCurrent();
    paneLeftEl.classList.toggle('has-checks', selectedKeys.size > 0);
    batchFloatEl.classList.toggle('hidden', selectedKeys.size === 0);
    batchCountEl.textContent = `已选 ${selectedKeys.size} 项`;
    listEl.querySelectorAll('.ic-t-row').forEach(row => {
      const btn = row.querySelector('[data-key]'), cb = row.querySelector('[data-check-key]');
      const key = btn?.dataset.key || '', active = Boolean(cur && cur.key === key), checked = selectedKeys.has(key);
      row.classList.toggle('is-active', active);
      row.classList.toggle('is-checked', checked);
      if (btn) btn.setAttribute('aria-pressed', String(active));
      if (cb && cb.checked !== checked) cb.checked = checked;
    });
  };
  const refreshSelectionViews = () => { syncListSelectionState(); renderTargetHead(); renderRecommendations(); renderLibrary(); };

  const renderList = () => {
    renderFilterMenu();
    const rows = visibleRows(), cur = getCurrent();
    paneLeftEl.classList.toggle('has-checks', selectedKeys.size > 0);
    batchFloatEl.classList.toggle('hidden', selectedKeys.size === 0);
    batchCountEl.textContent = `已选 ${selectedKeys.size} 项`;
    if (!rows.length) {
      listEl.innerHTML = `<div class="ic-empty-note">${listFilter || statusFilter !== 'all' ? '当前筛选下没有匹配项 <button type="button" class="btn btn-sm ghost ic-mt-sm" id="wb-reset-filter">重置筛选</button>' : '暂无项目'}</div>`;
      const resetBtn = listEl.querySelector('#wb-reset-filter');
      if (resetBtn) resetBtn.onclick = () => { listFilter = listSearchEl.value = ''; statusFilter = 'all'; renderList(); };
      return;
    }
    listEl.innerHTML = rows.map(it => {
      const active = cur && cur.key === it.key, checked = selectedKeys.has(it.key), url = itemThumbUrl(it);
      const thumb = url ? `<div class="ic-t-thumb${it.icon?.external ? ' is-ext' : ''}"><img src="${url}" alt="" loading="lazy" decoding="async"></div>` : `<div class="ic-t-thumb is-empty">${EMPTY_THUMB_SVG}</div>`;
      const stateDot = it.kind === 'container' ? `<span class="state-dot ${it.state === 'running' ? 'on' : ''}" title="${esc(it.status || it.state || '')}"></span>` : '';
      return `<div class="ic-t-row${active ? ' is-active' : ''}${checked ? ' is-checked' : ''}"><input type="checkbox" class="ic-t-check" data-check-key="${esc(it.key)}" aria-label="勾选 ${esc(it.title)}"${checked ? ' checked' : ''}><button type="button" class="ic-t-btn" data-key="${esc(it.key)}" aria-pressed="${Boolean(active)}">${thumb}<div class="ic-t-meta"><div class="ic-t-name">${stateDot}<span class="txt">${esc(it.title)}</span></div><div class="ic-t-sub">${esc(it.subtitle || '')}</div></div>${rowMarkHtml(it)}</button></div>`;
    }).join('');
    listEl.querySelectorAll('[data-check-key]').forEach(cb => {
      cb.onchange = () => { if (cb.checked) selectedKeys.add(cb.dataset.checkKey); else selectedKeys.delete(cb.dataset.checkKey); refreshSelectionViews(); };
    });
    listEl.querySelectorAll('[data-key]').forEach(btn => {
      btn.onclick = () => {
        setCurrent((itemsByTab[activeTab] || []).find(x => x.key === btn.dataset.key) || null);
        syncListSelectionState(); renderTargetHead(); renderLibrary(); loadRecommendations();
      };
    });
  };

  const renderTargetHead = () => {
    const checkedItems = selectedKeys.size ? (itemsByTab[activeTab] || []).filter(x => selectedKeys.has(x.key)) : [];
    if (checkedItems.length) {
      const names = checkedItems.slice(0, 4).map(x => x.title).join('、') + (checkedItems.length > 4 ? ` 等 ${checkedItems.length} 项` : '');
      targetEl.innerHTML = `<div class="ic-target-text"><h3>批量套用 · 已选 ${checkedItems.length} 项</h3><p>${esc(names)}</p></div><div class="ic-target-acts"><button class="btn btn-sm" id="wb-batch-top-cancel" type="button">退出批量</button></div>`;
      targetEl.querySelector('#wb-batch-top-cancel').onclick = () => { selectedKeys.clear(); refreshSelectionViews(); };
      renderProbeCandidates(); return;
    }
    const cur = getCurrent();
    if (!cur) { targetEl.innerHTML = '<div class="ic-target-text"><p>请在左侧选择目标</p></div>'; return; }
    const thumbUrl = itemThumbUrl(cur);
    const thumb = thumbUrl ? `<div class="ic-target-preview${cur.icon?.external ? ' is-ext' : ''}"><img src="${thumbUrl}" alt=""></div>` : `<div class="ic-target-preview is-empty">${EMPTY_HERO_SVG}</div>`;
    let sub = '', acts = '';
    if (cur.kind === 'image') {
      const assigned = Boolean(cur.icon?.assigned), usedCount = cur.raw?.used_by?.length || 0;
      sub = `${cur.slug}${usedCount ? ` · ${usedCount} 个容器共用` : ''} · ${cur.icon?.overridden ? '已被系统覆盖' : assigned ? '已替换' : cur.icon?.external ? '外部图标' : '默认图标'}`;
      if (usedCount > 0) acts += '<button class="btn btn-sm" id="wb-act-probe" type="button" title="从该镜像运行中的容器读取 LABEL 或网页图标">抓取网页图标</button>';
      if (cur.icon?.overridden) acts += '<button class="btn btn-sm" id="wb-act-reapply" type="button">重应用</button><button class="btn btn-sm ghost" id="wb-act-forget" type="button">放弃</button>';
      if (assigned) acts += '<button class="btn btn-sm" id="wb-act-restore" type="button">还原</button>';
    } else if (cur.kind === 'container') {
      sub = `${cur.raw?.image || ''} · ${cur.custom ? '容器独立图标' : (cur.imageIcon ? '继承镜像图标' : '默认图标')}`;
      acts += '<button class="btn btn-sm" id="wb-act-probe" type="button" title="从该容器读取 LABEL 或本机网页图标">抓取网页图标</button>';
      if (cur.custom) acts += '<button class="btn btn-sm" id="wb-act-restore" type="button">恢复继承</button>';
    } else if (cur.kind === 'compose') {
      const folder = (cur.folder || '').split('/').pop() || cur.projectName;
      sub = cur.icon?.assigned ? `${folder} · 独立图标` : cur.icon?.inherited ? `自动继承 ${cur.icon.inherited_image || cur.icon.inherited_slug}` : `${folder} · 默认图标`;
      acts += '<button class="btn btn-sm" id="wb-act-probe" type="button" title="从该 Compose 项目运行中的容器抓取网页图标">抓取网页图标</button>';
      if (cur.icon?.assigned) acts += `<button class="btn btn-sm" id="wb-act-restore" type="button">${cur.icon?.inherited_slug ? '恢复继承' : '还原'}</button>`;
    } else if (cur.kind === 'app') {
      const unmounted = isAppUnmounted(cur);
      sub = `${cur.appId} · ${unmounted ? '未挂载' : (cur.assigned ? '已替换' : '默认图标')}`;
      if (unmounted) acts += '<button class="btn btn-sm" id="wb-act-reapply" type="button">恢复挂载</button><button class="btn btn-sm ghost" id="wb-act-forget" type="button">放弃</button>';
      if (cur.assigned) acts += '<button class="btn btn-sm" id="wb-act-restore" type="button">还原</button>';
    }
    targetEl.innerHTML = `${thumb}<div class="ic-target-text"><h3>${esc(cur.title)}</h3>${sub ? `<p>${esc(sub)}</p>` : ''}</div>${acts ? `<div class="ic-target-acts">${acts}</div>` : ''}`;
    renderProbeCandidates();

    const probeBtn = targetEl.querySelector('#wb-act-probe');
    if (probeBtn) probeBtn.onclick = async () => {
      const body = cur.kind === 'container' ? { container: cur.containerName } : cur.kind === 'compose' ? { compose_project: cur.title || cur.projectName } : { slug: cur.slug };
      probeBtn.disabled = true; probeBtn.textContent = '探测中…';
      try {
        const res = await api(`${DOCKER_PATCH}/probe`, { method: 'POST', body }), cands = res.candidates || [];
        probeState = cands.length ? { key: `${cur.kind}:${cur.key}`, label: `从容器「${res.container || cur.title}」探测到 ${cands.length} 个图标（点击直接应用）`, items: cands } : { key: '', label: '', items: [] };
        renderProbeCandidates();
        toast(res.message || (cands.length ? `探测到 ${cands.length} 个图标` : '未探测到可用的网页图标'), cands.length ? 'ok' : 'warn');
      } catch (err) { toast('探测失败：' + (err.message || err), 'err'); }
      finally { if (probeBtn.isConnected) { probeBtn.disabled = false; probeBtn.textContent = '抓取网页图标'; } }
    };
    const restoreBtn = targetEl.querySelector('#wb-act-restore');
    if (restoreBtn) restoreBtn.onclick = async () => {
      const title = cur.kind === 'container' || (cur.kind === 'compose' && cur.icon?.inherited_slug) ? '恢复继承镜像图标？' : '还原默认图标？';
      if (!await askConfirm({ title, desc: `将清除「${cur.title}」的自定义图标。`, confirmText: '确认' })) return;
      try {
        let res;
        if (cur.kind === 'image') { res = await api(`${DOCKER_PATCH}/restore`, { method: 'POST', body: { slug: cur.slug } }); loadedByTab.containers = loadedByTab.compose = false; }
        else if (cur.kind === 'container') res = await api(`${DOCKER_PATCH}/container-restore`, { method: 'POST', body: { container: cur.containerName } });
        else if (cur.kind === 'compose') res = await api(`${COMPOSE_PATCH}/restore`, { method: 'POST', body: { project: cur.projectName } });
        else res = await api(`${APPICON_PATCH}/restore`, { method: 'POST', body: { app: cur.appId } });
        const r = (res.results || [])[0] || {};
        toast(r.message || (res.restored ? '已还原' : '未还原'), r.status === 'failed' || r.status === 'skipped' ? 'warn' : 'ok');
        await Promise.all([loadTab(activeTab, true), loadUsedIcons()]); loadPatches().catch(() => {});
      } catch (err) { toast('还原失败：' + err.message, 'err'); }
    };
    const reapplyBtn = targetEl.querySelector('#wb-act-reapply');
    if (reapplyBtn) reapplyBtn.onclick = async () => {
      try {
        const res = await api(cur.kind === 'app' ? `${APPICON_PATCH}/reapply` : `${DOCKER_PATCH}/reapply`, { method: 'POST', body: cur.kind === 'app' ? { app: cur.appId } : { slug: cur.slug } });
        toast(res.reapplied ? '已重新应用' : (res.message || '无需处理'), res.reapplied ? 'ok' : 'warn');
        await loadTab(activeTab, true); loadPatches().catch(() => {});
      } catch (err) { toast('操作失败：' + err.message, 'err'); }
    };
    const forgetBtn = targetEl.querySelector('#wb-act-forget');
    if (forgetBtn) forgetBtn.onclick = async () => {
      if (!await askConfirm({ title: '放弃记录？', desc: '仅移除记录，不动当前图标文件。', confirmText: '放弃' })) return;
      try {
        const res = await api(cur.kind === 'app' ? `${APPICON_PATCH}/forget` : `${DOCKER_PATCH}/forget`, { method: 'POST', body: cur.kind === 'app' ? { app: cur.appId } : { slug: cur.slug } });
        toast(res.message || '已放弃记录', res.status === 'forgotten' ? 'ok' : 'warn');
        await Promise.all([loadTab(activeTab, true), loadUsedIcons()]); loadPatches().catch(() => {});
      } catch (err) { toast('操作失败：' + err.message, 'err'); }
    };
  };

  const renderProbeCandidates = () => {
    const cur = getCurrent(), curKey = cur ? `${cur.kind}:${cur.key}` : '';
    const show = Boolean(probeState.items.length && probeState.key === curKey && selectedKeys.size === 0);
    probeWrapEl.classList.toggle('hidden', !show);
    if (!show) { probeRowEl.innerHTML = ''; return; }
    probeLabelEl.textContent = probeState.label || '从容器探测到的图标';
    probeRowEl.innerHTML = probeState.items.map((it, idx) => {
      const dim = it.width && it.height ? `${it.width}×${it.height}` : (it.mime === 'image/svg+xml' ? 'SVG' : it.origin);
      return `<button type="button" class="ic-rec-pill" data-probe-idx="${idx}" title="${esc(it.source_url || it.origin)}"><img alt=""><span>${esc(dim)}${it.ready_png ? '' : ' · 自动转PNG'}</span></button>`;
    }).join('');
    probeRowEl.querySelectorAll('[data-probe-idx]').forEach(btn => {
      const it = probeState.items[Number(btn.dataset.probeIdx)], imgEl = btn.querySelector('img');
      if (imgEl && it && isSafeImageDataUrl(it.data_url)) imgEl.src = it.data_url;
      btn.onclick = async () => {
        if (!it) return;
        const frozen = snapshotTargets(), frozenTitle = frozen.targets[0]?.title || cur?.title || 'web-icon';
        try {
          const b64 = it.ready_png && it.png_base64 ? it.png_base64 : await dataUrlToPngBase64(it.data_url, 256);
          await applyToTargets({ image_base64: b64, name: frozenTitle + '.png' }, '容器网页图标', frozen);
        } catch (err) { toast('转换或应用失败：' + (err.message || err), 'err'); }
      };
    });
  };

  const renderRecommendations = () => {
    const show = recItems.length > 0 && selectedKeys.size === 0 && lib.source !== 'used' && !lib.q.trim();
    recWrapEl.classList.toggle('hidden', !show);
    if (!show) { recRowEl.innerHTML = ''; return; }
    recRowEl.innerHTML = recItems.map(it => `<button type="button" class="ic-rec-pill" data-rec="${esc(it.source)}|${esc(it.name)}" title="${esc(it.label)}"><img src="${dockerIconUrl(it.source, it.name)}" alt="" loading="lazy"><span>${esc(it.label)}</span></button>`).join('');
    recRowEl.querySelectorAll('[data-rec]').forEach(btn => {
      btn.onclick = () => {
        const [source, name] = btn.dataset.rec.split('|');
        applyToTargets({ source, name }, recItems.find(i => i.source === source && i.name === name)?.label || name);
      };
    });
  };

  const loadRecommendations = async () => {
    const qStr = buildHints(getCurrent()), src = ['hd', 'selfhst', 'dash', 'local'].includes(lib.source) ? lib.source : 'hd';
    if (!qStr) { ++recSeq; recItems = []; renderRecommendations(); return; }
    const cacheKey = `${src}:${qStr}`;
    if (recCache.has(cacheKey)) { ++recSeq; recItems = recCache.get(cacheKey); renderRecommendations(); return; }
    const seq = ++recSeq;
    try {
      const res = await api(`${DOCKER_PATCH}/recommend?q=${encodeURIComponent(qStr)}&source=${encodeURIComponent(src)}&limit=6`);
      if (seq !== recSeq || !section.isConnected) return;
      recItems = res.items || []; recCache.set(cacheKey, recItems); renderRecommendations();
    } catch (_) { if (seq === recSeq) { recItems = []; renderRecommendations(); } }
  };

  const loadUsedIcons = async () => {
    const seq = ++usedSeq;
    try {
      const res = await api(`${DOCKER_PATCH}/used-icons`);
      if (seq !== usedSeq || !section.isConnected) return;
      usedIcons = res.items || []; usedBooted = true;
      if (lib.source === 'used') renderLibrary();
    } catch (_) {}
  };

  const applyOne = async (target, payload) => {
    if (target.kind === 'image') {
      const res = await api(`${DOCKER_PATCH}/assign`, { method: 'POST', body: { slug: target.slug, ...payload } });
      return { res, reuse: { reuse_source: target.fallback ? 'image-fallback' : 'docker', reuse_name: target.slug } };
    }
    if (target.kind === 'container') {
      const [ep, body] = payload.image_base64
        ? [`${DOCKER_PATCH}/container-upload`, { container: target.containerName, data_base64: payload.image_base64, filename: payload.name || 'icon.png' }]
        : payload.url ? [`${DOCKER_PATCH}/container-from-url`, { container: target.containerName, url: payload.url }]
        : [`${DOCKER_PATCH}/container-assign`, { container: target.containerName, ...payload }];
      const res = await api(ep, { method: 'POST', body });
      return { res, reuse: { reuse_source: 'container', reuse_name: res.stem || target.containerName } };
    }
    if (target.kind === 'compose') {
      const res = await api(payload.url ? `${COMPOSE_PATCH}/from-url` : `${COMPOSE_PATCH}/assign`, { method: 'POST', body: { project: target.projectName, ...payload } });
      return { res, reuse: { reuse_source: 'compose', reuse_name: target.projectName } };
    }
    const res = await api(`${APPICON_PATCH}/assign`, { method: 'POST', body: { app: target.appId, ...payload } });
    return { res, reuse: { reuse_source: 'app', reuse_name: target.appId } };
  };

  const snapshotTargets = () => ({
    tab: activeTab, hadBatch: selectedKeys.size > 0,
    targets: selectedKeys.size ? (itemsByTab[activeTab] || []).filter(x => selectedKeys.has(x.key)).map(x => ({ ...x })) : (getCurrent() ? [{ ...getCurrent() }] : []),
  });

  const applyToTargets = async (payload, label, frozen = null) => {
    if (applying) return;
    const snap = frozen || snapshotTargets(), targetTab = snap.tab, targets = snap.targets || [];
    if (!isPatchOn(targetTab)) { toast(`请先开启「${TAB_META[targetTab].patchName}」`, 'warn'); return; }
    if (!targets.length) { toast('请先在左侧选择目标', 'warn'); return; }
    if (targets.length > 1) {
      const ok = await askConfirm({
        title: `批量替换 ${targets.length} 项图标`,
        desc: `将把图标「${label}」应用到已勾选的 ${targets.length} 个目标。`,
        list: targets.slice(0, 6).map(t => t.title || t.key),
        note: targets.length > 6 ? `仅展示前 6 项，共 ${targets.length} 项。` : '',
        confirmText: '确认替换',
      });
      if (!ok) return;
    }
    applying = true;
    try {
      let okCount = 0, failCount = 0, lastErr = '', cachedReuse = null;
      const failedNames = [];
      setBusy(true, `正在应用 0 / ${targets.length}…`, 0, targets.length);
      for (let i = 0; i < targets.length; i++) {
        const target = targets[i];
        setBusy(true, `正在应用 ${i + 1} / ${targets.length}…`, i, targets.length);
        try {
          const out = await applyOne(target, (payload.url && cachedReuse) ? { ...cachedReuse, name: payload.name || 'url.png' } : payload);
          if (payload.url && !cachedReuse && out.reuse) cachedReuse = out.reuse;
          okCount++;
          if (snap.hadBatch && activeTab === targetTab) selectedKeys.delete(target.key);
        } catch (err) { failCount++; lastErr = err.message || String(err); failedNames.push(target.title || target.key); }
      }
      if (targets.length === 1) toast(okCount ? `已替换「${targets[0].title}」为 ${label}` : '替换失败：' + lastErr, okCount ? 'ok' : 'err');
      else toast(`批量应用完成：成功 ${okCount} 项${failCount ? `，失败 ${failCount} 项（已保留勾选：${failedNames.slice(0, 3).join('、')}${failedNames.length > 3 ? '…' : ''}；${lastErr}）` : ''}`, failCount ? 'warn' : 'ok');
      if (targetTab === 'images' && okCount) loadedByTab.containers = loadedByTab.compose = false;
      setBusy(true, '应用完成，正在刷新列表…', targets.length, targets.length);
      await Promise.all([loadTab(targetTab, true), loadUsedIcons()]); loadPatches().catch(() => {});
    } finally { applying = false; setBusy(false); }
  };

  const renderLibrary = () => {
    const cur = getCurrent();
    if (lib.source === 'used') {
      libSectionLabelEl.textContent = '可复用图标';
      const needle = lib.q.trim().toLowerCase();
      const filtered = usedIcons.filter(it => !needle || (it.label || '').toLowerCase().includes(needle) || (it.name || '').toLowerCase().includes(needle) || (it.used_in || []).some(u => String(u).toLowerCase().includes(needle)));
      if (!filtered.length) gridEl.innerHTML = `<div class="ic-empty-note ic-grid-span">${usedIcons.length ? '没有匹配的已用图标' : '暂无已用图标'}</div>`;
      else {
        gridEl.innerHTML = filtered.map((it, idx) => `<button type="button" class="ic-tile" data-used-idx="${idx}" title="${esc(it.used_in?.length ? `${it.label}（用于 ${it.used_in.join('、')}）` : it.label)}"><div class="ic-tile-box"><img src="/api/docker-icon?source=${encodeURIComponent(it.reuse_source)}&name=${encodeURIComponent(it.reuse_name)}${it.at ? '&v=' + encodeURIComponent(it.at) : ''}" alt="" loading="lazy"></div><span class="ic-tile-name">${esc(it.label)}</span></button>`).join('');
        gridEl.querySelectorAll('[data-used-idx]').forEach(btn => {
          btn.onclick = () => {
            const it = filtered[Number(btn.dataset.usedIdx)];
            if (!it) return;
            applyToTargets(it.reuse_source && it.reuse_name ? { reuse_source: it.reuse_source, reuse_name: it.reuse_name, reuse_sha256: it.sha256 || '', source: it.source || 'reuse', name: it.name || it.label } : { source: it.source, name: it.name }, it.label);
          };
        });
      }
      summaryEl.textContent = `本机已使用 ${filtered.length} 个图标 · 零外网下载`; pageEl.textContent = '1 / 1';
      prevBtn.disabled = nextBtn.disabled = true; return;
    }
    libSectionLabelEl.textContent = ({ hd: 'HD-Icons 高清圆角库', selfhst: 'Selfh.st 自托管超全库', dash: 'Dashboard Icons 极简库', local: '本地自备图标目录' })[lib.source] || '图标库';
    if (!lib.items.length) gridEl.innerHTML = `<div class="ic-empty-note ic-grid-span">${lib.source === 'local' ? '本地自备目录暂无 PNG 图标（可在右上角「设置 → 自备图标目录」放入自定义 PNG 后刷新）' : '没有找到图标'}</div>`;
    else {
      gridEl.innerHTML = lib.items.map(it => `<button type="button" class="ic-tile${!selectedKeys.size && currentMatchesIcon(cur, it.source, it.name) ? ' is-current' : ''}" data-icon-item="${esc(it.source)}|${esc(it.name)}" title="${esc(it.label)}"><div class="ic-tile-box"><img src="${dockerIconUrl(it.source, it.name)}" alt="" loading="lazy"></div><span class="ic-tile-name">${esc(it.label)}</span></button>`).join('');
      gridEl.querySelectorAll('[data-icon-item]').forEach(btn => {
        btn.onclick = () => { const [source, name] = btn.dataset.iconItem.split('|'); applyToTargets({ source, name }, lib.items.find(i => i.source === source && i.name === name)?.label || name); };
      });
    }
    summaryEl.textContent = lib.source === 'local' ? `本地共 ${lib.total} 个 PNG 图标` : `共 ${lib.total} 个图标`;
    pageEl.textContent = `${lib.page} / ${lib.pages}`; prevBtn.disabled = lib.page <= 1; nextBtn.disabled = lib.page >= lib.pages;
  };

  const loadLibrary = async (page = lib.page) => {
    libBooted = true;
    if (lib.source === 'used') { renderLibrary(); return; }
    const seq = ++libSeq;
    gridEl.innerHTML = '<div class="ic-empty-note ic-grid-span">加载图标库…</div>';
    try {
      const res = await api(`${DOCKER_PATCH}/library?q=${encodeURIComponent(lib.q)}&source=${encodeURIComponent(lib.source)}&page=${page}&limit=60`);
      if (seq !== libSeq || !section.isConnected) return;
      lib = { ...lib, page: res.page, pages: res.pages, total: res.total, items: res.items || [] };
      if (res.cache) renderDockerCacheProgress({ running: false, cached_by_source: { hd: res.cache.cached || 0 }, library: { hd: res.cache.total || 0 } });
    } catch (err) {
      if (seq !== libSeq || !section.isConnected) return;
      lib = { ...lib, items: [], total: 0, pages: 1 }; toast('图标库加载失败：' + err.message, 'err');
    }
    renderLibrary();
  };

  const loadTab = async (tab, force = false) => {
    if (loadedByTab[tab] && !force) { renderAlert(); renderList(); renderTargetHead(); renderLibrary(); loadRecommendations(); return; }
    const seq = ++loadSeqByTab[tab];
    if (!loadedByTab[tab]) listEl.innerHTML = '<div class="ic-empty-note">加载中…</div>';
    try {
      if (tab === 'images') {
        const res = await api(`${DOCKER_PATCH}/images`);
        if (seq !== loadSeqByTab[tab]) return;
        itemsByTab.images = (res.images || []).map(img => ({ key: img.tag || img.slug, title: img.tag || img.slug, subtitle: img.used_by?.length ? `${img.used_by.length} 个容器` : '无容器', searchExtra: img.slug || '', slug: img.slug, fallback: Boolean(img.fallback || img.icon?.fallback), icon: img.icon, kind: 'image', raw: img }))
          .sort((a, b) => ((a.raw?.used_by?.length ? 0 : 1) - (b.raw?.used_by?.length ? 0 : 1)) || a.title.localeCompare(b.title));
      } else if (tab === 'containers') {
        const res = await api(`${DOCKER_PATCH}/containers`);
        if (seq !== loadSeqByTab[tab]) return;
        itemsByTab.containers = (res.containers || []).map(c => ({ key: c.name || c.id, containerName: c.name, title: c.name, subtitle: c.image || '', searchExtra: c.slug || '', slug: c.slug || '', state: c.state || '', status: c.status || '', custom: Boolean(c.custom), icon: c.icon || null, imageIcon: c.image_icon || null, imageExternal: Boolean(c.image_external), kind: 'container', raw: c }));
      } else if (tab === 'compose') {
        const res = await api(`${COMPOSE_PATCH}/projects`);
        if (seq !== loadSeqByTab[tab]) return;
        composeMounted = Boolean(res.mounted ?? res.injected);
        itemsByTab.compose = (res.projects || []).map(p => ({ key: p.name, projectName: p.name, title: p.raw_name || p.name, subtitle: p.icon?.inherited ? `继承 ${(p.icon.inherited_image || p.icon.inherited_slug).split('/').pop()}` : ((p.folder || '').split('/').pop() || ''), searchExtra: `${p.name} ${p.folder || ''} ${p.icon?.inherited_image || ''}`, folder: p.folder || '', icon: p.icon || {}, kind: 'compose', raw: p }));
      } else if (tab === 'apps') {
        const res = await api(`${APPICON_PATCH}/apps`);
        if (seq !== loadSeqByTab[tab]) return;
        itemsByTab.apps = (res.apps || []).map(a => ({ key: a.id, appId: a.id, title: a.title || a.id, subtitle: a.id, searchExtra: a.path || '', assigned: Boolean(a.assigned), mounted: a.mounted, overridden: Boolean(a.overridden), at: a.at || 0, kind: 'app', raw: a }));
      }
      loadedByTab[tab] = true;
      const cur = currentByTab[tab];
      if (cur) currentByTab[tab] = itemsByTab[tab].find(x => x.key === cur.key) || null;
      if (!currentByTab[tab] && tab === activeTab) currentByTab[tab] = visibleRows()[0] || itemsByTab[tab][0] || null;
    } catch (err) { if (seq !== loadSeqByTab[tab]) return; toast('加载列表失败：' + err.message, 'err'); }
    if (seq === loadSeqByTab[tab] && tab === activeTab && section.isConnected) {
      renderAlert(); renderList(); renderTargetHead(); renderLibrary(); loadRecommendations();
    }
  };

  const syncTabUI = (resetFilter = false) => {
    section.querySelectorAll('[data-wb-tab]').forEach(b => { const on = b.dataset.wbTab === activeTab; b.setAttribute('aria-selected', String(on)); b.tabIndex = on ? 0 : -1; });
    autoBtn.classList.toggle('hidden', activeTab !== 'images');
    autoDetectBtn.classList.toggle('hidden', activeTab !== 'images' && activeTab !== 'containers');
    listSearchEl.placeholder = TAB_META[activeTab].searchPh;
    if (resetFilter) listFilter = listSearchEl.value = '';
  };

  const switchTab = (next, force = false) => {
    if (!validTabs.includes(next)) next = 'images';
    const changed = next !== activeTab; activeTab = next;
    if (changed) selectedKeys.clear();
    syncTabUI(changed);
    return loadTab(activeTab, force);
  };

  const runAutoDetectSelfHosted = async (btn = null) => {
    if (applying || dockerAutoRunning) return;
    if (!isPatchOn('images')) { toast('请先开启「镜像与容器图标」', 'warn'); return; }
    const oldText = btn ? btn.textContent : '';
    applying = true; setBusy(true, '正在扫描自建容器图标…', 0, 1);
    if (btn) { btn.disabled = true; btn.textContent = '扫描中…'; }
    try {
      const res = await api(`${DOCKER_PATCH}/auto-detect`, { method: 'POST', body: { force: true, include_convertible: true } });
      let applied = Number(res.applied || 0), failed = (Array.isArray(res.items) ? res.items : []).filter(i => i?.status === 'failed').length;
      const checked = Number(res.checked || 0), conv = Array.isArray(res.convertible) ? res.convertible : [];
      for (let idx = 0; idx < conv.length; idx++) {
        const item = conv[idx]; if (!item?.data_url) continue;
        setBusy(true, `正在应用自建图标 ${idx + 1} / ${conv.length}…`, idx, conv.length);
        try {
          const b64 = await dataUrlToPngBase64(item.data_url, 256), isImg = item.target === 'image' && item.slug;
          const r = isImg
            ? await api(`${DOCKER_PATCH}/assign`, { method: 'POST', body: { slug: item.slug, container: item.container || '', container_id: item.container_id || '', image_id: item.image_id || '', image_base64: b64, source: `auto-${item.origin || 'web'}`, name: item.container || item.slug, auto_commit: true } })
            : item.container ? await api(`${DOCKER_PATCH}/container-upload`, { method: 'POST', body: { container: item.container, container_id: item.container_id || '', image_id: item.image_id || '', data_base64: b64, source: `auto-${item.origin || 'web'}`, filename: `${item.container}.png`, auto_commit: true } }) : null;
          if (r && r.ok !== false && !r.skipped) applied++; else if (r && r.ok === false && !r.skipped) failed++;
        } catch (_) { failed++; }
      }
      if (applied > 0) {
        toast(`已自动识别并应用 ${applied} 个自建容器图标（共检查 ${checked} 个${failed ? `，${failed} 个转换/写入失败` : ''}）`, failed ? 'warn' : 'ok');
        loadedByTab.images = loadedByTab.containers = loadedByTab.compose = false;
        setBusy(true, '识别完成，正在刷新列表…', conv.length || 1, conv.length || 1);
        await Promise.all([loadTab(activeTab, true), loadUsedIcons()]); loadPatches().catch(() => {});
      } else toast(failed > 0 ? `已检查 ${checked} 个容器，${failed} 个图标转换或写入失败` : `已检查 ${checked} 个容器，未发现新增可自动应用的自建图标`, 'warn');
    } catch (err) { toast('自动识别失败：' + (err.message || err), 'err'); }
    finally { applying = false; setBusy(false); if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = oldText; } }
  };

  const openSettingsDrawer = async () => {
    const overlay = document.createElement('div');
    overlay.dataset.fnModal = 'icon-settings';
    const engineDefs = [
      { id: 'docker-icon-manager', title: '镜像与容器图标', desc: '镜像换图后容器自动复用；支持单容器覆盖' },
      { id: 'compose-icons', title: 'Compose 项目图标', desc: '只读挂载生效，未单独设图时自动继承镜像' },
      { id: 'fnos-app-icons', title: '系统应用图标', desc: '只读挂载生效，飞牛大版本升级前建议先关闭' },
    ];
    overlay.innerHTML = `<div class="card ic-settings-panel"><div class="ic-drawer-head"><h3>图标设置与开关</h3><button type="button" class="btn btn-sm ghost icon-only" id="ic-set-close" aria-label="关闭">✕</button></div><div class="ic-drawer-body"><div><div class="ic-set-title">功能开关</div>${engineDefs.map(d => {
      const p = PATCHES.find(x => x.meta.id === d.id), on = p ? patchEnabled(p) : false, canToggle = (p ? Boolean(p.status?.available) : true) || on;
      return `<div class="ic-switch-row"><div><strong>${esc(d.title)}</strong><span>${esc(p?.status?.message || d.desc)}</span></div><label class="switch" title="${on ? '点击关闭' : (canToggle ? '点击开启' : '当前环境不支持')}"><input type="checkbox" data-ic-engine="${esc(d.id)}"${on ? ' checked' : ''}${canToggle ? '' : ' disabled'}><span class="slider"></span></label></div>`;
    }).join('')}<div class="ic-switch-row"><div><strong>自动识别自建容器图标</strong><span>容器启动时自动读取 LABEL 或本机网页图标（PNG/ICO）并落盘</span></div><label class="switch" title="自动识别自建容器图标"><input type="checkbox" id="ic-auto-detect-cb"${CONFIG.docker_auto_detect_icons !== false ? ' checked' : ''}><span class="slider"></span></label></div><div class="ic-cache-row ic-mt-sm"><span class="ic-sub-text">立即扫描当前未设图的运行中容器</span><button type="button" class="btn btn-sm" id="ic-auto-detect-now">立即扫描</button></div><div class="ic-switch-row ic-mt-sm"><div><strong>自动更新图标库索引</strong><span>每 7 天自动同步 HD-Icons / Selfh.st / Dashboard 最新图标列表</span></div><label class="switch" title="自动更新图标库索引"><input type="checkbox" id="ic-index-auto-cb"${CONFIG.icon_index_auto_update !== false ? ' checked' : ''}><span class="slider"></span></label></div><div class="ic-cache-row ic-mt-sm"><span id="ic-index-status" class="ic-sub-text">检查图标索引状态…</span><button type="button" class="btn btn-sm" id="ic-refresh-index">更新索引</button></div></div><div><div class="ic-set-title">离线缓存</div><div class="ic-cache-row"><span data-cache-progress class="ic-sub-text">检查缓存状态…</span><button type="button" class="btn btn-sm" id="wb-lib-cache">下载图标库</button></div></div><div><div class="ic-set-title">自定义目录</div><label class="f"><span>自备图标目录</span><input id="ic-dir-local" type="text" value="${esc(CONFIG.icon_local_dir ?? '')}" placeholder="留空用数据目录 icons-local"></label><label class="f"><span>下载缓存目录</span><input id="ic-dir-cache" type="text" value="${esc(CONFIG.icon_cache_dir ?? '')}" placeholder="留空用数据目录 icon-cache"></label><div class="ic-dir-foot"><button type="button" class="btn btn-sm primary" id="ic-dir-save">保存目录</button></div></div></div></div>`;
    overlay.querySelector('#ic-set-close').onclick = setupDrawerModal(overlay, '图标设置与开关');
    overlay.querySelectorAll('[data-ic-engine]').forEach(cb => {
      cb.onchange = async () => {
        const pid = cb.dataset.icEngine, want = cb.checked; cb.disabled = true;
        try {
          const r = await api(`/api/patches/${encodeURIComponent(pid)}/${want ? 'enable' : 'disable'}`, { method: 'POST', body: {} });
          toast(r.ok ? `${want ? '已开启' : '已关闭'}：${r.message || '完成'}` : (r.message || '操作失败'), r.ok ? 'ok' : 'err');
          if (!r.ok) cb.checked = !want;
          if (pid === 'docker-icon-manager') loadedByTab.images = loadedByTab.containers = false;
          else if (pid === 'compose-icons') loadedByTab.compose = false;
          else if (pid === 'fnos-app-icons') loadedByTab.apps = false;
          await loadPatches();
        } catch (err) { toast('操作失败：' + err.message, 'err'); cb.checked = !want; } finally { cb.disabled = false; }
      };
    });
    const bindConfigToggle = (sel, key, onMsg, offMsg, reapplyDocker = false) => {
      const cb = overlay.querySelector(sel);
      if (cb) cb.onchange = async () => {
        const want = cb.checked; cb.disabled = true;
        try {
          const r = await api('/api/config', { method: 'POST', body: { [key]: want } });
          if (!r.ok || (Array.isArray(r.ignored) && r.ignored.includes(key))) throw new Error(r.error || '配置项未被服务端接受');
          CONFIG = r.config || { ...CONFIG, [key]: want };
          if (reapplyDocker && PATCHES.find(x => x.meta.id === 'docker-icon-manager') && patchEnabled(PATCHES.find(x => x.meta.id === 'docker-icon-manager'))) {
            const er = await api('/api/patches/docker-icon-manager/enable', { method: 'POST', body: {} });
            if (er && er.ok === false) throw new Error(er.message || '应用开关失败');
          }
          toast(want ? onMsg : offMsg, 'ok');
        } catch (err) { cb.checked = !want; toast('保存失败：' + (err.message || err), 'err'); } finally { cb.disabled = false; }
      };
    };
    bindConfigToggle('#ic-auto-detect-cb', 'docker_auto_detect_icons', '已开启自建容器图标自动识别', '已关闭自建容器图标自动识别', true);
    bindConfigToggle('#ic-index-auto-cb', 'icon_index_auto_update', '已开启图标库索引自动更新', '已关闭图标库索引自动更新');
    const autoDetectNowBtn = overlay.querySelector('#ic-auto-detect-now');
    if (autoDetectNowBtn) autoDetectNowBtn.onclick = () => { if (!applying) runAutoDetectSelfHosted(autoDetectNowBtn); };
    const indexStatusEl = overlay.querySelector('#ic-index-status');
    const renderIndexMeta = (st) => {
      if (!indexStatusEl) return;
      const total = Number(st.index_total || 0) || ((st.library?.hd || 0) + (st.library?.selfhst || 0) + (st.library?.dash || 0));
      const ts = Number(st.index_updated_at || 0);
      indexStatusEl.textContent = `共 ${total} 个在线图标 · 索引 ${ts ? new Date(ts * 1000).toLocaleDateString() : '内置最新'}`;
    };
    const refreshIndexBtn = overlay.querySelector('#ic-refresh-index');
    if (refreshIndexBtn) refreshIndexBtn.onclick = async () => {
      refreshIndexBtn.disabled = true; refreshIndexBtn.textContent = '更新中…';
      try {
        const res = await api(`${DOCKER_PATCH}/refresh-index`, { method: 'POST', body: {} });
        const added = Number(res.total_added || 0), total = Object.values(res.sources || {}).reduce((s, x) => s + Number(x?.total || 0), 0);
        toast(added > 0 ? `图标索引已更新：新增 ${added} 个（共 ${total} 个）` : `图标索引已是最新（共 ${total} 个）`, 'ok');
        renderIndexMeta({ index_total: total, index_updated_at: res.updated_at });
        recCache.clear(); if (lib.source !== 'used') loadLibrary(1);
      } catch (err) { toast('更新索引失败：' + (err.message || err), 'err'); }
      finally { if (refreshIndexBtn.isConnected) { refreshIndexBtn.disabled = false; refreshIndexBtn.textContent = '更新索引'; } }
    };
    overlay.querySelector('#wb-lib-cache').onclick = () => dockerCacheAll().catch(err => toast('图标库下载失败：' + err.message, 'err'));
    overlay.querySelector('#ic-dir-save').onclick = async (e) => {
      const btn = e.currentTarget, body = { icon_local_dir: overlay.querySelector('#ic-dir-local').value.trim(), icon_cache_dir: overlay.querySelector('#ic-dir-cache').value.trim() };
      btn.disabled = true;
      try {
        const r = await api('/api/config', { method: 'POST', body });
        if (!r.ok) throw new Error(r.error || '保存失败');
        CONFIG = r.config || { ...CONFIG, ...body };
        if (PATCHES.find(x => x.meta.id === 'docker-icon-manager')?.status?.enabled) {
          const res = await api('/api/patches/docker-icon-manager/enable', { method: 'POST', body: {} });
          if (!res.ok) throw new Error(res.message || '重新应用失败');
        }
        toast('目录设置已保存', 'ok'); await loadPatches(); if (lib.source !== 'used') loadLibrary(1);
      } catch (err) { toast('保存失败：' + (err.message || err), 'err'); } finally { btn.disabled = false; }
    };
    try {
      const st = await api(`${DOCKER_PATCH}/cache-status`);
      if (overlay.isConnected) { renderDockerCacheProgress(st); renderIndexMeta(st); if (st.running) watchDockerCache(); }
    } catch (_) {}
  };

  section.querySelectorAll('[data-wb-tab]').forEach(b => { b.onclick = () => { if (b.dataset.wbTab !== activeTab) switchTab(b.dataset.wbTab); }; });
  section.querySelectorAll('[data-wb-src]').forEach(b => {
    b.onclick = () => {
      const next = b.dataset.wbSrc; if (next === lib.source) return;
      lib.source = next;
      section.querySelectorAll('[data-wb-src]').forEach(x => { const on = x.dataset.wbSrc === lib.source; x.setAttribute('aria-selected', String(on)); x.tabIndex = on ? 0 : -1; });
      loadLibrary(1); loadRecommendations();
    };
  });
  section.querySelectorAll('[role="tablist"]').forEach(tl => {
    tl.onkeydown = (e) => {
      const tabs = [...tl.querySelectorAll('[role="tab"]')], i = tabs.indexOf(document.activeElement);
      const n = ({ ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 })[e.key];
      if (i < 0 || n === undefined) return;
      e.preventDefault();
      const next = tabs[(n + tabs.length) % tabs.length];
      next.focus(); next.click();
    };
  });
  const closePop = () => { filterPopEl.classList.add('hidden'); filterBtn.setAttribute('aria-expanded', 'false'); };
  filterBtn.onclick = (e) => { e.stopPropagation(); filterBtn.setAttribute('aria-expanded', String(!filterPopEl.classList.toggle('hidden'))); };
  document.addEventListener('click', (e) => { if (!filterPopEl.classList.contains('hidden') && !filterPopEl.contains(e.target) && !filterBtn.contains(e.target)) closePop(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !filterPopEl.classList.contains('hidden')) { e.preventDefault(); closePop(); filterBtn.focus(); } });
  filterPopEl.querySelectorAll('[data-wb-filter]').forEach(btn => { btn.onclick = () => { statusFilter = btn.dataset.wbFilter; closePop(); renderList(); renderTargetHead(); }; });
  danglingCbEl.onchange = (e) => { showDangling = Boolean(e.target.checked); renderList(); };
  selAllBtn.onclick = () => { visibleRows().forEach(r => selectedKeys.add(r.key)); closePop(); refreshSelectionViews(); };
  batchCancelEl.onclick = () => { selectedKeys.clear(); refreshSelectionViews(); };
  autoDetectBtn.onclick = () => runAutoDetectSelfHosted(autoDetectBtn);
  autoBtn.onclick = () => dockerAutoMatch().catch(err => toast('自动匹配失败：' + err.message, 'err'));
  settingsBtn.onclick = () => openSettingsDrawer().catch(() => {});

  let listTimer = null, libTimer = null;
  listSearchEl.oninput = (e) => { clearTimeout(listTimer); const v = e.target.value; listTimer = setTimeout(() => { listFilter = v; renderList(); }, 180); };
  libSearchEl.oninput = (e) => { clearTimeout(libTimer); const v = e.target.value; libTimer = setTimeout(() => { lib.q = v; renderRecommendations(); loadLibrary(1); }, 260); };
  q('#wb-list-clear').onclick = () => { clearTimeout(listTimer); listSearchEl.value = listFilter = ''; renderList(); listSearchEl.focus(); };
  q('#wb-lib-clear').onclick = () => { clearTimeout(libTimer); libSearchEl.value = lib.q = ''; renderRecommendations(); loadLibrary(1); libSearchEl.focus(); };
  prevBtn.onclick = () => { if (lib.page > 1) loadLibrary(lib.page - 1); };
  nextBtn.onclick = () => { if (lib.page < lib.pages) loadLibrary(lib.page + 1); };
  toggleImportBtn.onclick = () => { const hidden = importDrawerEl.classList.toggle('hidden'); toggleImportBtn.setAttribute('aria-expanded', String(!hidden)); if (!hidden) urlInputEl.focus(); };
  const handleUploadFile = (file) => {
    if (!file) return;
    if (file.type !== 'image/png') { toast('只支持 PNG 图片', 'warn'); return; }
    if (file.size > 5 * 1024 * 1024) { toast('图片不能超过 5 MB', 'warn'); return; }
    const frozen = snapshotTargets(), reader = new FileReader();
    reader.onload = () => applyToTargets({ image_base64: String(reader.result).split(',')[1] || '', name: file.name }, file.name, frozen);
    reader.readAsDataURL(file);
  };
  q('#wb-lib-upload').onchange = (e) => { const f = e.target.files?.[0]; e.target.value = ''; handleUploadFile(f); };
  importDrawerEl.ondragover = (e) => { e.preventDefault(); importDrawerEl.classList.add('is-drag'); };
  importDrawerEl.ondragleave = () => importDrawerEl.classList.remove('is-drag');
  importDrawerEl.ondrop = (e) => { e.preventDefault(); importDrawerEl.classList.remove('is-drag'); handleUploadFile(e.dataTransfer?.files?.[0]); };
  q('#wb-lib-url-apply').onclick = () => { const url = urlInputEl.value.trim(); if (!url) { toast('请先粘贴 PNG 直链', 'warn'); return; } applyToTargets({ url }, '直链图片'); };

  iconWb = {
    isBusy: () => applying, setExternalBusy: (on, text = '', done = 0, total = 1) => { applying = on; setBusy(on, text, done, total); },
    onAutoMatchApplied: async () => { loadedByTab.containers = loadedByTab.compose = false; if (currentView === 'group:docker') await Promise.all([loadTab('images', true), loadUsedIcons()]); else loadedByTab.images = false; },
    prepareTab: (tab) => { if (!validTabs.includes(tab) || tab === activeTab) return; activeTab = tab; selectedKeys.clear(); syncTabUI(true); },
    activate: async ({ tab = null, refreshActiveTab = true, refreshUsed = false } = {}) => {
      const tasks = [];
      if (tab && validTabs.includes(tab)) tasks.push(switchTab(tab, refreshActiveTab));
      else if (refreshActiveTab || !loadedByTab[activeTab]) tasks.push(loadTab(activeTab, refreshActiveTab));
      else renderAlert();
      if (!libBooted) tasks.push(loadLibrary(1));
      if (!usedBooted || refreshUsed) tasks.push(loadUsedIcons());
      await Promise.all(tasks);
    },
  };
  return iconWb;
}

function renderIconsPage(opts = {}) { ensureIconWorkbench().activate(opts).catch(() => {}); }
async function openIconWorkbench(initialTab = 'images') {
  const tab = ['images', 'containers', 'compose', 'apps'].includes(initialTab) ? initialTab : 'images';
  const wb = ensureIconWorkbench();
  wb.prepareTab(tab);
  if (currentView !== 'group:docker') navigate('group:docker');
  await wb.activate({ tab, refreshActiveTab: true });
}
const showDockerIconModal = () => openIconWorkbench('images');
const showComposeIconModal = () => openIconWorkbench('compose');
const showAppIconModal = () => openIconWorkbench('apps');
