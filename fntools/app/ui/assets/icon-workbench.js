const DOCKER_PATCH = '/api/patch-custom/docker-icon-manager', APPICON_PATCH = '/api/patch-custom/fnos-app-icons', COMPOSE_PATCH = '/api/patch-custom/compose-icons';
const isLocalDockerSource = (source) => { const s = String(source || ''); return s === 'docker' || s === 'upload' || s === 'url' || s === 'reuse' || s.startsWith('auto-'); };
const dockerIconUrl = (source, name, slug = '', ver = '') => {
  const src = isLocalDockerSource(source) ? 'docker' : String(source || '');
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
      el.textContent = `高清库下载中 ${st.done}/${st.total}（${st.total ? Math.round(st.done * 100 / st.total) : 0}%${st.failed ? ` · 失败 ${st.failed}` : ''}）`;
      el.classList.add('ic-cache-running'); el.classList.remove('ic-cache-idle');
    } else if (total) {
      el.textContent = cached >= total ? `高清库已全部缓存（${cached}）` : `高清库已缓存 ${cached}/${total}`;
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
  const EMPTY_SVG = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><rect x="4" y="4" width="16" height="16" rx="4"/></svg>';

  const subEl = q('#wb-sub'), alertEl = q('#wb-alert'), galleryEl = q('#wb-gallery'), listSearchEl = q('#wb-list-search');
  const statusSegEl = q('#wb-status-seg'), danglingBtn = q('#wb-dangling-btn'), batchToggleBtn = q('#wb-batch-toggle');
  const batchBarEl = q('#wb-batch-bar'), batchCountEl = q('#wb-batch-count'), selAllBtn = q('#wb-sel-all'), batchCancelEl = q('#wb-batch-cancel'), batchApplyBtn = q('#wb-batch-apply');
  const autoDetectBtn = q('#wb-auto-detect'), autoBtn = q('#wb-auto'), settingsBtn = q('#wb-settings-btn'), gearDotEl = q('#wb-gear-dot');
  const progressEl = q('#wb-progress'), progressTextEl = q('#wb-progress-text'), progressBarEl = q('#wb-progress-bar');

  let activeTab = 'images', composeMounted = true, showDangling = false, listFilter = '', statusFilter = 'all', batchMode = false;
  const itemsByTab = { images: [], containers: [], compose: [], apps: [] };
  const loadedByTab = { images: false, containers: false, compose: false, apps: false };
  const currentByTab = { images: null, containers: null, compose: null, apps: null };
  const loadSeqByTab = { images: 0, containers: 0, compose: 0, apps: 0 };
  const selectedKeys = new Set(), recCache = new Map();
  let lib = { q: '', source: 'hd', page: 1, pages: 1, total: 0, items: [] }, libBooted = false, usedIcons = [], usedBooted = false;
  let recItems = [], probeState = { key: '', label: '', items: [] }, savedUrlDraft = '';
  let libSeq = 0, recSeq = 0, usedSeq = 0, applying = false;
  let picker = null;

  const setBusy = (on, text = '', done = 0, total = 1) => {
    section.classList.toggle('is-busy', on); section.setAttribute('aria-busy', String(on));
    picker?.panel?.classList.toggle('is-busy', on);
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

  const onImgError = (e) => {
    const img = e.target;
    if (!(img instanceof HTMLImageElement)) return;
    const wrap = img.closest('.ic-card__thumb, .ic-target-preview');
    if (wrap) { wrap.classList.add('is-empty'); wrap.innerHTML = EMPTY_SVG; return; }
    img.classList.add('ic-img-broken');
  };
  section.addEventListener('error', onImgError, true);

  const baseRows = () => (itemsByTab[activeTab] || []).filter(it => activeTab !== 'images' || showDangling || !isDanglingImage(it));
  const visibleRows = () => {
    const needle = listFilter.trim().toLowerCase();
    return baseRows().filter(it => {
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

  const cardStateMeta = (it) => {
    if (it.kind === 'image') {
      const used = it.raw?.used_by?.length || 0, suffix = used ? ` · ${used} 个容器` : '';
      if (it.icon?.overridden) return { cls: 'warn', text: '已被系统覆盖' + suffix, warn: true };
      if (it.icon?.assigned) return { cls: 'custom', text: '已替换' + suffix };
      if (it.icon?.external) return { cls: 'ext', text: '外部图标' + suffix };
      return { cls: '', text: '未设图' + suffix };
    }
    if (it.kind === 'container') {
      const img = (it.raw?.image || '').split('/').pop();
      if (it.custom) return { cls: 'custom', text: '容器独立' + (img ? ` · ${img}` : '') };
      if (it.imageIcon) return { cls: 'inherited', text: '继承镜像' + (img ? ` · ${img}` : '') };
      return { cls: '', text: '未设图' + (img ? ` · ${img}` : '') };
    }
    if (it.kind === 'compose') {
      if (it.icon?.assigned) return { cls: 'custom', text: '独立图标' };
      if (it.icon?.inherited) return { cls: 'inherited', text: `继承 ${(it.icon.inherited_image || it.icon.inherited_slug).split('/').pop()}` };
      return { cls: '', text: '未设图' };
    }
    if (isAppUnmounted(it)) return { cls: 'warn', text: '未挂载 · 需恢复', warn: true };
    return it.assigned ? { cls: 'custom', text: '已替换' } : { cls: '', text: '默认图标' };
  };

  const renderSummaryAndFilters = () => {
    const all = baseRows(), unsetN = all.filter(isItemUnset).length, customN = all.filter(isItemCustom).length;
    const lbl = TAB_META[activeTab].label;
    if (loadedByTab[activeTab]) {
      const bits = [`${all.length} 个${lbl}`];
      if (customN) bits.push(`${customN} 项已替换`);
      if (unsetN) bits.push(`${unsetN} 项待设图`);
      else if (all.length) bits.push('全部已有图标');
      subEl.textContent = bits.join(' · ');
    }
    const labels = { all: '全部', unset: unsetN ? `未设图 ${unsetN}` : '未设图', custom: '已替换' };
    statusSegEl.querySelectorAll('[data-wb-filter]').forEach(btn => {
      const f = btn.dataset.wbFilter;
      btn.setAttribute('aria-pressed', String(f === statusFilter));
      btn.textContent = labels[f] || f;
    });
    const danglingCount = activeTab === 'images' ? itemsByTab.images.filter(isDanglingImage).length : 0;
    danglingBtn.classList.toggle('hidden', activeTab !== 'images' || danglingCount === 0);
    danglingBtn.setAttribute('aria-pressed', String(showDangling));
    danglingBtn.textContent = `无标签 (${danglingCount})`;
    batchToggleBtn.setAttribute('aria-pressed', String(batchMode));
    batchBarEl.classList.toggle('hidden', !batchMode);
    batchCountEl.textContent = `已选 ${selectedKeys.size} 项`;
    batchApplyBtn.disabled = selectedKeys.size === 0;
  };

  const renderGearDot = () => {
    gearDotEl.classList.toggle('hidden', !['docker-icon-manager', 'compose-icons', 'fnos-app-icons'].some(id => {
      const p = PATCHES.find(x => x.meta.id === id); return p && rowState(p) === 'error';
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

  const renderGallery = () => {
    renderSummaryAndFilters();
    const rows = visibleRows();
    if (!rows.length) {
      galleryEl.innerHTML = `<div class="panel ic-grid-span"><div class="empty-state"><b>${listFilter || statusFilter !== 'all' ? '没有匹配的图标项' : '暂无项目'}</b>${listFilter || statusFilter !== 'all' ? '可调整筛选条件或清空关键词。<div class="ic-mt-sm"><button type="button" class="btn btn-sm" id="wb-reset-filter">重置筛选</button></div>' : '当前分类下还没有可管理的项目。'}</div></div>`;
      const resetBtn = galleryEl.querySelector('#wb-reset-filter');
      if (resetBtn) resetBtn.onclick = () => { listFilter = listSearchEl.value = ''; statusFilter = 'all'; renderGallery(); };
      return;
    }
    const shortImg = (t) => { const ps = t.split('/'), last = ps[ps.length - 1]; return /^(?:server|app|web|main|core|api|ui|client|backend|frontend|service|bot|proxy|agent|runner)(?::|$)/i.test(last) && ps.length >= 2 ? `${ps[ps.length - 2]}/${last}` : last; };
    galleryEl.innerHTML = rows.map(it => {
      const selected = batchMode && selectedKeys.has(it.key), url = itemThumbUrl(it), st = cardStateMeta(it);
      const displayTitle = it.kind === 'image' && it.title.includes('/') ? shortImg(it.title) : it.title;
      const thumb = url ? `<div class="ic-card__thumb${it.icon?.external ? ' is-ext' : ''}"><img src="${url}" alt="" loading="lazy" decoding="async"></div>` : `<div class="ic-card__thumb is-empty">${EMPTY_SVG}</div>`;
      const runDot = it.kind === 'container' ? `<span class="state-dot ${it.state === 'running' ? 'on' : ''}" title="${esc(it.status || it.state || '')}"></span>` : '';
      const tail = batchMode ? `<span class="ic-card__check" aria-hidden="true">${selected ? '✓' : ''}</span>` : `<span class="ic-card__arrow" aria-hidden="true">${icon('chevronRight', 15)}</span>`;
      return `<button type="button" class="ic-card${selected ? ' is-selected' : ''}${st.warn ? ' is-warn' : ''}" data-key="${esc(it.key)}" title="${esc(it.title)}"${batchMode ? ` aria-pressed="${selected}"` : ''}>${thumb}<div class="ic-card__meta"><div class="ic-card__title">${runDot}<span class="txt">${esc(displayTitle)}</span></div><div class="ic-card__sub"><span class="ic-state-mark ${st.cls}"></span><span class="txt">${esc(st.text)}</span></div></div>${tail}</button>`;
    }).join('');
    galleryEl.querySelectorAll('[data-key]').forEach(card => {
      card.onclick = () => {
        const key = card.dataset.key, item = (itemsByTab[activeTab] || []).find(x => x.key === key);
        if (!item) return;
        if (batchMode) {
          if (selectedKeys.has(key)) selectedKeys.delete(key); else selectedKeys.add(key);
          renderGallery(); return;
        }
        setCurrent(item); openPickerDrawer(false);
      };
    });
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
    tab: activeTab, hadBatch: Boolean(picker?.batch),
    targets: picker?.batch ? (itemsByTab[activeTab] || []).filter(x => selectedKeys.has(x.key)).map(x => ({ ...x })) : (getCurrent() ? [{ ...getCurrent() }] : []),
  });

  const applyToTargets = async (payload, label, frozen = null) => {
    if (applying) return;
    const snap = frozen || snapshotTargets(), targetTab = snap.tab, targets = snap.targets || [];
    if (!isPatchOn(targetTab)) { toast(`请先开启「${TAB_META[targetTab].patchName}」`, 'warn'); return; }
    if (!targets.length) { toast('请先选择目标', 'warn'); return; }
    if (targets.length > 1) {
      const ok = await askConfirm({
        title: `批量替换 ${targets.length} 项图标`, desc: `将把图标「${label}」应用到已勾选的 ${targets.length} 个目标。`,
        list: targets.slice(0, 6).map(t => t.title || t.key), note: targets.length > 6 ? `仅展示前 6 项，共 ${targets.length} 项。` : '', confirmText: '确认替换',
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
      else toast(`批量应用完成：成功 ${okCount} 项${failCount ? `，失败 ${failCount} 项（${failedNames.slice(0, 3).join('、')}${failedNames.length > 3 ? '…' : ''}；${lastErr}）` : ''}`, failCount ? 'warn' : 'ok');
      if (targetTab === 'images' && okCount) loadedByTab.containers = loadedByTab.compose = false;
      if (snap.hadBatch && selectedKeys.size === 0) { batchMode = false; picker?.close?.(); }
      setBusy(true, '应用完成，正在刷新列表…', targets.length, targets.length);
      await Promise.all([loadTab(targetTab, true), loadUsedIcons()]); loadPatches().catch(() => {});
    } finally { applying = false; setBusy(false); }
  };

  const renderPickerHeadAndOps = () => {
    if (!picker) return;
    const { headEl, opsEl } = picker;
    if (picker.batch) {
      const items = (itemsByTab[activeTab] || []).filter(x => selectedKeys.has(x.key));
      const names = items.slice(0, 3).map(x => x.title).join('、') + (items.length > 3 ? ` 等 ${items.length} 项` : '');
      headEl.innerHTML = `<div class="ic-target-text"><h3>批量换图标 · 已选 ${items.length} 项</h3><p>${esc(names || '未选择目标')}</p></div><button type="button" class="btn btn-sm ghost icon-only" data-pk-close aria-label="关闭">✕</button>`;
      opsEl.innerHTML = `<span class="muted">点击下方任意图标即可批量套用</span><span class="spacer"></span><button type="button" class="btn btn-sm" data-pk-import aria-expanded="${!picker.importEl.classList.contains('hidden')}">上传 / 直链</button>`;
      bindPickerHeaderButtons(); return;
    }
    const cur = getCurrent();
    if (!cur) { picker.close(); return; }
    const rows = visibleRows(), idx = rows.findIndex(x => x.key === cur.key);
    const thumbUrl = itemThumbUrl(cur), st = cardStateMeta(cur);
    const thumb = thumbUrl ? `<div class="ic-target-preview${cur.icon?.external ? ' is-ext' : ''}"><img src="${thumbUrl}" alt=""></div>` : `<div class="ic-target-preview is-empty">${EMPTY_SVG}</div>`;
    headEl.innerHTML = `${thumb}<div class="ic-target-text"><h3 title="${esc(cur.title)}">${esc(cur.title)}</h3><p>${esc(st.text)}</p></div><div class="ic-picker-head__nav"><button type="button" class="btn btn-sm ghost icon-only" data-pk-step="-1" title="上一个"${idx <= 0 ? ' disabled' : ''}>${icon('chevronLeft', 15)}</button><button type="button" class="btn btn-sm ghost icon-only" data-pk-step="1" title="下一个"${idx < 0 || idx >= rows.length - 1 ? ' disabled' : ''}>${icon('chevronRight', 15)}</button><button type="button" class="btn btn-sm ghost icon-only" data-pk-close aria-label="关闭">✕</button></div>`;
    let acts = '';
    const canProbe = (cur.kind === 'image' && (cur.raw?.used_by?.length || 0) > 0) || cur.kind === 'container' || cur.kind === 'compose';
    if (canProbe) acts += '<button type="button" class="btn btn-sm" data-pk-act="probe" title="从运行中容器读取 LABEL 或网页图标">抓取网页图标</button>';
    if ((cur.kind === 'image' && cur.icon?.overridden) || (cur.kind === 'app' && isAppUnmounted(cur))) {
      acts += `<button type="button" class="btn btn-sm" data-pk-act="reapply">${cur.kind === 'app' ? '恢复挂载' : '重应用'}</button><button type="button" class="btn btn-sm ghost" data-pk-act="forget">放弃</button>`;
    }
    if ((cur.kind === 'image' && cur.icon?.assigned) || (cur.kind === 'container' && cur.custom) || (cur.kind === 'compose' && cur.icon?.assigned) || (cur.kind === 'app' && cur.assigned)) {
      const lbl = cur.kind === 'container' || (cur.kind === 'compose' && cur.icon?.inherited_slug) ? '恢复继承' : '还原';
      acts += `<button type="button" class="btn btn-sm" data-pk-act="restore">${lbl}</button>`;
    }
    opsEl.innerHTML = `${acts}<span class="spacer"></span><button type="button" class="btn btn-sm" data-pk-import aria-expanded="${!picker.importEl.classList.contains('hidden')}">上传 / 直链</button>`;
    bindPickerHeaderButtons(cur, rows, idx);
  };

  const bindPickerHeaderButtons = (cur = null, rows = [], idx = -1) => {
    if (!picker) return;
    picker.headEl.querySelector('[data-pk-close]').onclick = () => picker.close();
    picker.headEl.querySelectorAll('[data-pk-step]').forEach(btn => {
      btn.onclick = () => {
        const next = rows[idx + Number(btn.dataset.pkStep)];
        if (!next) return;
        setCurrent(next); probeState = { key: '', label: '', items: [] };
        renderPickerHeadAndOps(); renderPickerProbe(); renderPickerLibrary(); loadRecommendations();
      };
    });
    const impBtn = picker.opsEl.querySelector('[data-pk-import]');
    if (impBtn) impBtn.onclick = () => {
      const hidden = picker.importEl.classList.toggle('hidden');
      impBtn.setAttribute('aria-expanded', String(!hidden));
      if (!hidden) picker.urlEl.focus();
    };
    const probeBtn = picker.opsEl.querySelector('[data-pk-act="probe"]');
    if (probeBtn && cur) probeBtn.onclick = async () => {
      const body = cur.kind === 'container' ? { container: cur.containerName } : cur.kind === 'compose' ? { compose_project: cur.title || cur.projectName } : { slug: cur.slug };
      probeBtn.disabled = true; probeBtn.textContent = '探测中…';
      try {
        const res = await api(`${DOCKER_PATCH}/probe`, { method: 'POST', body }), cands = res.candidates || [];
        probeState = cands.length ? { key: `${cur.kind}:${cur.key}`, label: `从容器「${res.container || cur.title}」探测到 ${cands.length} 个图标（点击应用）`, items: cands } : { key: '', label: '', items: [] };
        renderPickerProbe();
        toast(res.message || (cands.length ? `探测到 ${cands.length} 个图标` : '未探测到可用的网页图标'), cands.length ? 'ok' : 'warn');
      } catch (err) { toast('探测失败：' + (err.message || err), 'err'); }
      finally { if (probeBtn.isConnected) { probeBtn.disabled = false; probeBtn.textContent = '抓取网页图标'; } }
    };
    const run = async (ep, body, okMsg, reloadUsed = false) => {
      try {
        const res = await api(ep, { method: 'POST', body });
        toast(okMsg(res), res.ok === false ? 'warn' : 'ok');
        await (reloadUsed ? Promise.all([loadTab(activeTab, true), loadUsedIcons()]) : loadTab(activeTab, true));
        loadPatches().catch(() => {});
      } catch (err) { toast('操作失败：' + err.message, 'err'); }
    };
    const restoreBtn = picker.opsEl.querySelector('[data-pk-act="restore"]');
    if (restoreBtn && cur) restoreBtn.onclick = async () => {
      const title = cur.kind === 'container' || (cur.kind === 'compose' && cur.icon?.inherited_slug) ? '恢复继承镜像图标？' : '还原默认图标？';
      if (!await askConfirm({ title, desc: `将清除「${cur.title}」的自定义图标。`, confirmText: '确认' })) return;
      const [ep, body] = cur.kind === 'image' ? [`${DOCKER_PATCH}/restore`, { slug: cur.slug }]
        : cur.kind === 'container' ? [`${DOCKER_PATCH}/container-restore`, { container: cur.containerName }]
        : cur.kind === 'compose' ? [`${COMPOSE_PATCH}/restore`, { project: cur.projectName }] : [`${APPICON_PATCH}/restore`, { app: cur.appId }];
      if (cur.kind === 'image') loadedByTab.containers = loadedByTab.compose = false;
      await run(ep, body, (res) => (res.results?.[0]?.message) || (res.restored ? '已还原' : '未还原'), true);
    };
    const reapplyBtn = picker.opsEl.querySelector('[data-pk-act="reapply"]');
    if (reapplyBtn && cur) reapplyBtn.onclick = () => run(cur.kind === 'app' ? `${APPICON_PATCH}/reapply` : `${DOCKER_PATCH}/reapply`, cur.kind === 'app' ? { app: cur.appId } : { slug: cur.slug }, (res) => res.reapplied ? '已重新应用' : (res.message || '无需处理'));
    const forgetBtn = picker.opsEl.querySelector('[data-pk-act="forget"]');
    if (forgetBtn && cur) forgetBtn.onclick = async () => {
      if (!await askConfirm({ title: '放弃记录？', desc: '仅移除记录，不动当前图标文件。', confirmText: '放弃' })) return;
      await run(cur.kind === 'app' ? `${APPICON_PATCH}/forget` : `${DOCKER_PATCH}/forget`, cur.kind === 'app' ? { app: cur.appId } : { slug: cur.slug }, (res) => res.message || '已放弃记录', true);
    };
  };

  const renderPickerProbe = () => {
    if (!picker) return;
    const cur = getCurrent(), curKey = cur ? `${cur.kind}:${cur.key}` : '';
    const show = Boolean(!picker.batch && probeState.items.length && probeState.key === curKey);
    picker.probeWrap.classList.toggle('hidden', !show);
    if (!show) { picker.probeRow.innerHTML = ''; return; }
    picker.probeLabel.textContent = probeState.label || '从容器探测到的图标';
    picker.probeRow.innerHTML = probeState.items.map((it, idx) => {
      const dim = it.width && it.height ? `${it.width}×${it.height}` : (it.mime === 'image/svg+xml' ? 'SVG' : it.origin);
      return `<button type="button" class="ic-rec-pill" data-probe-idx="${idx}" title="${esc(it.source_url || it.origin)}"><img alt=""><span>${esc(dim)}${it.ready_png ? '' : ' · 转PNG'}</span></button>`;
    }).join('');
    picker.probeRow.querySelectorAll('[data-probe-idx]').forEach(btn => {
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

  const renderPickerRecs = () => {
    if (!picker) return;
    const show = !picker.batch && recItems.length > 0 && lib.source !== 'used' && !lib.q.trim();
    picker.recWrap.classList.toggle('hidden', !show);
    if (!show) { picker.recRow.innerHTML = ''; return; }
    picker.recRow.innerHTML = recItems.map(it => `<button type="button" class="ic-rec-pill" data-rec="${esc(it.source)}|${esc(it.name)}" title="${esc(it.label)}"><img src="${dockerIconUrl(it.source, it.name)}" alt="" loading="lazy"><span>${esc(it.label)}</span></button>`).join('');
    picker.recRow.querySelectorAll('[data-rec]').forEach(btn => {
      btn.onclick = () => {
        const [source, name] = btn.dataset.rec.split('|');
        applyToTargets({ source, name }, recItems.find(i => i.source === source && i.name === name)?.label || name);
      };
    });
  };

  const loadRecommendations = async () => {
    if (!picker || picker.batch) return;
    const qStr = buildHints(getCurrent()), src = ['hd', 'selfhst', 'dash', 'local'].includes(lib.source) ? lib.source : 'hd';
    if (!qStr) { ++recSeq; recItems = []; renderPickerRecs(); return; }
    const cacheKey = `${src}:${qStr}`;
    if (recCache.has(cacheKey)) { ++recSeq; recItems = recCache.get(cacheKey); renderPickerRecs(); return; }
    const seq = ++recSeq;
    try {
      const res = await api(`${DOCKER_PATCH}/recommend?q=${encodeURIComponent(qStr)}&source=${encodeURIComponent(src)}&limit=6`);
      if (seq !== recSeq || !picker) return;
      recItems = res.items || []; recCache.set(cacheKey, recItems); renderPickerRecs();
    } catch (_) { if (seq === recSeq) { recItems = []; renderPickerRecs(); } }
  };

  const loadUsedIcons = async () => {
    const seq = ++usedSeq;
    try {
      const res = await api(`${DOCKER_PATCH}/used-icons`);
      if (seq !== usedSeq || !section.isConnected) return;
      usedIcons = res.items || []; usedBooted = true;
      if (lib.source === 'used') renderPickerLibrary();
    } catch (_) {}
  };

  const renderPickerLibrary = () => {
    if (!picker) return;
    const cur = picker.batch ? null : getCurrent(), { libLabel, gridEl, summaryEl, pageEl, prevBtn, nextBtn } = picker;
    if (lib.source === 'used') {
      libLabel.textContent = '可复用图标';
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
      summaryEl.textContent = `本机已用 ${filtered.length} 个图标`; pageEl.textContent = '1 / 1';
      prevBtn.disabled = nextBtn.disabled = true; return;
    }
    libLabel.textContent = ({ hd: 'HD-Icons 高清圆角库', selfhst: 'Selfh.st 自托管库', dash: 'Dashboard 极简库', local: '本地自备图标目录' })[lib.source] || '图标库';
    if (!lib.items.length) gridEl.innerHTML = `<div class="ic-empty-note ic-grid-span">${lib.source === 'local' ? '本地自备目录暂无 PNG 图标（可在右上角「图标设置 → 图标库与存储」指定目录）' : '没有找到匹配图标'}</div>`;
    else {
      gridEl.innerHTML = lib.items.map(it => `<button type="button" class="ic-tile${cur && currentMatchesIcon(cur, it.source, it.name) ? ' is-current' : ''}" data-icon-item="${esc(it.source)}|${esc(it.name)}" title="${esc(it.label)}"><div class="ic-tile-box"><img src="${dockerIconUrl(it.source, it.name)}" alt="" loading="lazy"></div><span class="ic-tile-name">${esc(it.label)}</span></button>`).join('');
      gridEl.querySelectorAll('[data-icon-item]').forEach(btn => {
        btn.onclick = () => { const [source, name] = btn.dataset.iconItem.split('|'); applyToTargets({ source, name }, lib.items.find(i => i.source === source && i.name === name)?.label || name); };
      });
    }
    summaryEl.textContent = lib.source === 'local' ? `本地共 ${lib.total} 个 PNG` : `共 ${lib.total} 个图标`;
    pageEl.textContent = `${lib.page} / ${lib.pages}`; prevBtn.disabled = lib.page <= 1; nextBtn.disabled = lib.page >= lib.pages;
  };

  const loadLibrary = async (page = lib.page) => {
    libBooted = true;
    if (lib.source === 'used') { renderPickerLibrary(); return; }
    const seq = ++libSeq;
    if (picker) picker.gridEl.innerHTML = '<div class="ic-empty-note ic-grid-span">加载图标库…</div>';
    try {
      const res = await api(`${DOCKER_PATCH}/library?q=${encodeURIComponent(lib.q)}&source=${encodeURIComponent(lib.source)}&page=${page}&limit=60`);
      if (seq !== libSeq || !section.isConnected) return;
      lib = { ...lib, page: res.page, pages: res.pages, total: res.total, items: res.items || [] };
      if (res.cache) renderDockerCacheProgress({ running: false, cached_by_source: { hd: res.cache.cached || 0 }, library: { hd: res.cache.total || 0 } });
    } catch (err) {
      if (seq !== libSeq || !section.isConnected) return;
      lib = { ...lib, items: [], total: 0, pages: 1 }; toast('图标库加载失败：' + err.message, 'err');
    }
    renderPickerLibrary();
  };

  const openPickerDrawer = (batch = false) => {
    if (picker) picker.close();
    const overlay = mkEl('div', 'fn-drawer-scrim');
    overlay.innerHTML = `<div class="card ic-picker-drawer"><div class="ic-picker-head" data-pk="head"></div><div class="ic-picker-ops" data-pk="ops"></div><div class="ic-import-drawer hidden" data-pk="import"><label class="btn btn-sm">选择 PNG<input type="file" data-pk="upload" accept="image/png" class="sr-only"></label><input type="text" data-pk="url" placeholder="或拖拽 PNG 到此处 / 粘贴 PNG 直链" aria-label="PNG 图标直链地址"><button type="button" class="btn btn-sm primary" data-pk="url-apply">应用</button></div><div class="ic-picker-tools"><div class="field-search" data-icon="search" data-icon-size="15"><input type="text" data-pk="search" placeholder="搜索图标（中英文，如 emby / 下载）" aria-label="搜索图标库" autocomplete="off"><button type="button" class="field-clear" data-pk="clear" aria-label="清除搜索">×</button></div><div class="seg" role="tablist" aria-label="图标来源"><button type="button" role="tab" data-wb-src="hd">高清库</button><button type="button" role="tab" data-wb-src="selfhst">Selfh.st</button><button type="button" role="tab" data-wb-src="dash">极简库</button><button type="button" role="tab" data-wb-src="local">本地</button><button type="button" role="tab" data-wb-src="used">已用</button></div></div><div class="ic-picker-scroll"><div class="hidden" data-pk="probe-wrap"><div class="ic-section-label" data-pk="probe-label"></div><div class="ic-rec-row" data-pk="probe-row"></div></div><div class="hidden" data-pk="rec-wrap"><div class="ic-section-label">推荐匹配</div><div class="ic-rec-row" data-pk="rec-row"></div></div><div class="ic-section-label" data-pk="lib-label">全部图标</div><div class="ic-icon-grid" data-pk="grid"></div></div><footer class="ic-pager-foot"><span data-pk="summary"></span><div class="ic-pager-btns"><button type="button" class="btn btn-sm ghost" data-pk="prev">上一页</button><span data-pk="page"></span><button type="button" class="btn btn-sm ghost" data-pk="next">下一页</button></div></footer></div>`;
    hydrateIcons(overlay);
    overlay.addEventListener('error', onImgError, true);
    const p = (k) => overlay.querySelector(`[data-pk="${k}"]`);
    const panel = overlay.querySelector('.ic-picker-drawer');
    const close = setupDrawerModal(overlay, batch ? '批量更换图标' : '更换图标', { onClose: () => { picker = null; } });
    picker = {
      batch, panel, close, headEl: p('head'), opsEl: p('ops'), importEl: p('import'), urlEl: p('url'), searchEl: p('search'),
      probeWrap: p('probe-wrap'), probeLabel: p('probe-label'), probeRow: p('probe-row'), recWrap: p('rec-wrap'), recRow: p('rec-row'),
      libLabel: p('lib-label'), gridEl: p('grid'), summaryEl: p('summary'), pageEl: p('page'), prevBtn: p('prev'), nextBtn: p('next'),
    };
    picker.searchEl.value = lib.q;
    picker.urlEl.value = savedUrlDraft;
    picker.urlEl.oninput = (e) => { savedUrlDraft = e.target.value; };
    const syncSrcTabs = () => overlay.querySelectorAll('[data-wb-src]').forEach(x => { const on = x.dataset.wbSrc === lib.source; x.setAttribute('aria-selected', String(on)); x.tabIndex = on ? 0 : -1; });
    syncSrcTabs();
    overlay.querySelectorAll('[data-wb-src]').forEach(b => {
      b.onclick = () => { if (b.dataset.wbSrc === lib.source) return; lib.source = b.dataset.wbSrc; syncSrcTabs(); loadLibrary(1); loadRecommendations(); };
    });
    let libTimer = null;
    picker.searchEl.oninput = (e) => { clearTimeout(libTimer); const v = e.target.value; libTimer = setTimeout(() => { lib.q = v; renderPickerRecs(); loadLibrary(1); }, 240); };
    p('clear').onclick = () => { clearTimeout(libTimer); picker.searchEl.value = lib.q = ''; renderPickerRecs(); loadLibrary(1); picker.searchEl.focus(); };
    picker.prevBtn.onclick = () => { if (lib.page > 1) loadLibrary(lib.page - 1); };
    picker.nextBtn.onclick = () => { if (lib.page < lib.pages) loadLibrary(lib.page + 1); };
    const handleFile = (file) => {
      if (!file) return;
      if (file.type !== 'image/png') { toast('只支持 PNG 图片', 'warn'); return; }
      if (file.size > 5 * 1024 * 1024) { toast('图片不能超过 5 MB', 'warn'); return; }
      const frozen = snapshotTargets(), reader = new FileReader();
      reader.onload = () => applyToTargets({ image_base64: String(reader.result).split(',')[1] || '', name: file.name }, file.name, frozen);
      reader.readAsDataURL(file);
    };
    p('upload').onchange = (e) => { const f = e.target.files?.[0]; e.target.value = ''; handleFile(f); };
    picker.importEl.ondragover = (e) => { e.preventDefault(); picker.importEl.classList.add('is-drag'); };
    picker.importEl.ondragleave = () => picker.importEl.classList.remove('is-drag');
    picker.importEl.ondrop = (e) => { e.preventDefault(); picker.importEl.classList.remove('is-drag'); handleFile(e.dataTransfer?.files?.[0]); };
    p('url-apply').onclick = () => { const url = picker.urlEl.value.trim(); if (!url) { toast('请先粘贴 PNG 直链', 'warn'); return; } applyToTargets({ url }, '直链图片'); };

    renderPickerHeadAndOps(); renderPickerProbe();
    if (!libBooted) loadLibrary(1); else renderPickerLibrary();
    if (!usedBooted) loadUsedIcons();
    loadRecommendations();
  };

  const loadTab = async (tab, force = false) => {
    if (loadedByTab[tab] && !force) { renderAlert(); renderGallery(); if (picker) { renderPickerHeadAndOps(); renderPickerLibrary(); } return; }
    const seq = ++loadSeqByTab[tab];
    if (!loadedByTab[tab]) galleryEl.innerHTML = '<div class="ic-empty-note ic-grid-span">加载中…</div>';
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
    } catch (err) { if (seq !== loadSeqByTab[tab]) return; toast('加载列表失败：' + err.message, 'err'); }
    if (seq === loadSeqByTab[tab] && tab === activeTab && section.isConnected) {
      renderAlert(); renderGallery();
      if (picker) { renderPickerHeadAndOps(); renderPickerProbe(); renderPickerLibrary(); }
    }
  };

  const syncTabUI = (resetFilter = false) => {
    section.querySelectorAll('[data-wb-tab]').forEach(b => { const on = b.dataset.wbTab === activeTab; b.setAttribute('aria-selected', String(on)); b.tabIndex = on ? 0 : -1; });
    autoBtn.classList.toggle('hidden', activeTab !== 'images');
    autoDetectBtn.classList.toggle('hidden', activeTab !== 'images' && activeTab !== 'containers');
    autoDetectBtn.classList.toggle('primary', activeTab === 'containers');
    listSearchEl.placeholder = TAB_META[activeTab].searchPh;
    if (resetFilter) listFilter = listSearchEl.value = '';
  };

  const switchTab = (next, force = false) => {
    if (!validTabs.includes(next)) next = 'images';
    const changed = next !== activeTab; activeTab = next;
    if (changed) { selectedKeys.clear(); batchMode = false; picker?.close?.(); }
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
        toast(`已自动识别并应用 ${applied} 个自建容器图标（共检查 ${checked} 个${failed ? `，${failed} 个失败` : ''}）`, failed ? 'warn' : 'ok');
        loadedByTab.images = loadedByTab.containers = loadedByTab.compose = false;
        setBusy(true, '识别完成，正在刷新列表…', conv.length || 1, conv.length || 1);
        await Promise.all([loadTab(activeTab, true), loadUsedIcons()]); loadPatches().catch(() => {});
      } else toast(failed > 0 ? `已检查 ${checked} 个容器，${failed} 个图标转换或写入失败` : `已检查 ${checked} 个容器，未发现新增可自动应用的自建图标`, 'warn');
    } catch (err) { toast('自动识别失败：' + (err.message || err), 'err'); }
    finally { applying = false; setBusy(false); if (btn && btn.isConnected) { btn.disabled = false; btn.textContent = oldText; } }
  };

  const openSettingsDrawer = async () => {
    const overlay = mkEl('div', 'fn-drawer-scrim');
    overlay.dataset.fnModal = 'icon-settings';
    const engines = [
      { id: 'docker-icon-manager', title: '镜像与容器图标', desc: '为镜像设图（容器默认继承，支持单容器覆盖）' },
      { id: 'compose-icons', title: 'Compose 项目图标', desc: '为项目继承镜像图标或单独指定' },
      { id: 'fnos-app-icons', title: '系统应用图标', desc: '替换飞牛桌面与系统内置应用图标' },
    ];
    const dockerOn = isPatchOn('images');
    overlay.innerHTML = `<div class="card fn-feature-drawer"><div class="fn-drawer-head"><span class="feature-icon feature-icon--sm" data-tone="blue">${icon('docker', 16)}</span><div class="fn-drawer-head__meta"><h3>图标设置</h3></div><button type="button" class="btn btn-sm ghost icon-only" id="ic-set-close" aria-label="关闭">✕</button></div><div class="fn-drawer-body"><div class="detail-section"><div class="detail-title">启用范围</div><div class="setting-switch-list">${engines.map(d => {
      const p = PATCHES.find(x => x.meta.id === d.id), on = p ? patchEnabled(p) : false, canToggle = (p ? Boolean(p.status?.available) : true) || on;
      const errDesc = p && (!p.status?.available || rowState(p) === 'error') ? (p.status?.message || '') : '';
      return `<div class="setting-switch-row"><div class="setting-switch-row__text"><strong>${esc(d.title)}</strong><span>${esc(errDesc || d.desc)}</span></div><label class="switch" title="${on ? '点击关闭' : (canToggle ? '点击开启' : '当前环境不支持')}"><input type="checkbox" data-ic-engine="${esc(d.id)}"${on ? ' checked' : ''}${canToggle ? '' : ' disabled'}><span class="slider"></span></label></div>`;
    }).join('')}</div></div><div class="detail-section"><div class="detail-title">自动维护</div><div class="setting-switch-list"><div class="setting-switch-row${dockerOn ? '' : ' is-disabled'}" id="ic-auto-detect-row"><div class="setting-switch-row__text"><strong>自动识别自建容器图标</strong><span>启动容器时自动读取 LABEL 或网页图标</span></div><label class="switch" title="自动识别自建容器图标"><input type="checkbox" data-instant-cfg="docker_auto_detect_icons" data-instant-patch="docker-icon-manager"${CONFIG.docker_auto_detect_icons !== false ? ' checked' : ''}${dockerOn ? '' : ' disabled'}><span class="slider"></span></label></div><div class="setting-switch-row"><div class="setting-switch-row__text"><strong>自动更新图标库索引</strong><span>每 7 天同步在线图标列表</span></div><label class="switch" title="自动更新图标库索引"><input type="checkbox" data-instant-cfg="icon_index_auto_update"${CONFIG.icon_index_auto_update !== false ? ' checked' : ''}><span class="slider"></span></label></div></div></div><details class="ic-adv-box"><summary><span>图标库与存储目录</span><span class="ic-adv-box__chev" aria-hidden="true">${icon('chevron', 15)}</span></summary><div class="ic-adv-box__body"><div class="ic-maint-row"><span data-cache-progress class="ic-cache-idle">检查缓存状态…</span><button type="button" class="btn btn-sm" id="wb-lib-cache">下载图标库</button></div><div class="ic-maint-row"><span id="ic-index-status">检查索引状态…</span><button type="button" class="btn btn-sm" id="ic-refresh-index">更新索引</button></div><div class="detail-form"><label class="f"><span>自备图标目录</span><input id="ic-dir-local" type="text" value="${esc(CONFIG.icon_local_dir ?? '')}" placeholder="留空用数据目录 icons-local"></label><label class="f"><span>下载缓存目录</span><input id="ic-dir-cache" type="text" value="${esc(CONFIG.icon_cache_dir ?? '')}" placeholder="留空用数据目录 icon-cache"></label></div></div></details></div><div class="fn-drawer-foot hidden" id="ic-dir-foot"><span class="fn-drawer-foot__hint">有未保存的目录修改</span><button type="button" class="btn btn-sm ghost" id="ic-dir-discard">放弃</button><button type="button" class="btn btn-sm primary" id="ic-dir-save">保存目录</button></div></div>`;
    overlay.querySelector('#ic-set-close').onclick = setupDrawerModal(overlay, '图标设置');
    const syncAutoDetectDep = (on) => {
      const row = overlay.querySelector('#ic-auto-detect-row'), inp = row?.querySelector('input');
      row?.classList.toggle('is-disabled', !on);
      if (inp) inp.disabled = !on;
    };
    overlay.querySelectorAll('[data-ic-engine]').forEach(cb => {
      cb.onchange = async () => {
        const pid = cb.dataset.icEngine, want = cb.checked; cb.disabled = true;
        try {
          const r = await api(`/api/patches/${encodeURIComponent(pid)}/${want ? 'enable' : 'disable'}`, { method: 'POST', body: {} });
          toast(r.ok ? `${want ? '已开启' : '已关闭'}：${r.message || '完成'}` : (r.message || '操作失败'), r.ok ? 'ok' : 'err');
          if (!r.ok) cb.checked = !want;
          if (pid === 'docker-icon-manager') { loadedByTab.images = loadedByTab.containers = false; syncAutoDetectDep(cb.checked); }
          else if (pid === 'compose-icons') loadedByTab.compose = false;
          else if (pid === 'fnos-app-icons') loadedByTab.apps = false;
          await loadPatches(); renderAlert();
        } catch (err) { toast('操作失败：' + err.message, 'err'); cb.checked = !want; } finally { cb.disabled = false; }
      };
    });
    const advBox = overlay.querySelector('.ic-adv-box'), idxEl = overlay.querySelector('#ic-index-status');
    if (advBox) advBox.ontoggle = () => { if (advBox.open) advBox.scrollIntoView({ behavior: 'smooth', block: 'end' }); };
    const renderIdx = (st) => {
      const total = Number(st.index_total || 0) || ((st.library?.hd || 0) + (st.library?.selfhst || 0) + (st.library?.dash || 0)), ts = Number(st.index_updated_at || 0);
      idxEl.textContent = `共 ${total} 个在线图标 · ${ts ? new Date(ts * 1000).toLocaleDateString() : '内置最新'}`;
    };
    overlay.querySelector('#ic-refresh-index').onclick = async (e) => {
      const btn = e.currentTarget; btn.disabled = true; btn.textContent = '更新中…';
      try {
        const res = await api(`${DOCKER_PATCH}/refresh-index`, { method: 'POST', body: {} });
        const added = Number(res.total_added || 0), total = Object.values(res.sources || {}).reduce((s, x) => s + Number(x?.total || 0), 0);
        toast(added > 0 ? `图标索引已更新：新增 ${added} 个（共 ${total} 个）` : `图标索引已是最新（共 ${total} 个）`, 'ok');
        renderIdx({ index_total: total, index_updated_at: res.updated_at }); recCache.clear(); if (lib.source !== 'used' && libBooted) loadLibrary(1);
      } catch (err) { toast('更新索引失败：' + (err.message || err), 'err'); }
      finally { if (btn.isConnected) { btn.disabled = false; btn.textContent = '更新索引'; } }
    };
    overlay.querySelector('#wb-lib-cache').onclick = () => dockerCacheAll().catch(err => toast('图标库下载失败：' + err.message, 'err'));
    const dirLocal = overlay.querySelector('#ic-dir-local'), dirCache = overlay.querySelector('#ic-dir-cache'), dirFoot = overlay.querySelector('#ic-dir-foot');
    const syncDirDirty = () => dirFoot.classList.toggle('hidden', dirLocal.value.trim() === (CONFIG.icon_local_dir ?? '') && dirCache.value.trim() === (CONFIG.icon_cache_dir ?? ''));
    dirLocal.oninput = dirCache.oninput = syncDirDirty;
    overlay.querySelector('#ic-dir-discard').onclick = () => { dirLocal.value = CONFIG.icon_local_dir ?? ''; dirCache.value = CONFIG.icon_cache_dir ?? ''; syncDirDirty(); };
    overlay.querySelector('#ic-dir-save').onclick = async (e) => {
      const btn = e.currentTarget, body = { icon_local_dir: dirLocal.value.trim(), icon_cache_dir: dirCache.value.trim() }; btn.disabled = true;
      try {
        const r = await api('/api/config', { method: 'POST', body }); if (!r.ok) throw new Error(r.error || '保存失败');
        CONFIG = r.config || { ...CONFIG, ...body };
        if (PATCHES.find(x => x.meta.id === 'docker-icon-manager')?.status?.enabled) {
          const res = await api('/api/patches/docker-icon-manager/enable', { method: 'POST', body: {} }); if (!res.ok) throw new Error(res.message || '重新应用失败');
        }
        syncDirDirty(); toast('目录设置已保存', 'ok'); await loadPatches(); if (lib.source !== 'used' && libBooted) loadLibrary(1);
      } catch (err) { toast('保存失败：' + (err.message || err), 'err'); } finally { btn.disabled = false; }
    };
    try {
      const st = await api(`${DOCKER_PATCH}/cache-status`);
      if (overlay.isConnected) {
        renderDockerCacheProgress(st); renderIdx(st);
        const cBtn = overlay.querySelector('#wb-lib-cache'), hdTotal = st.library?.hd || 0, hdDone = st.cached_by_source?.hd ?? 0;
        if (cBtn && hdTotal && hdDone >= hdTotal && !st.running) { cBtn.textContent = '已全部缓存'; cBtn.disabled = true; }
        if (st.running) watchDockerCache();
      }
    } catch (_) {}
  };

  section.querySelectorAll('[data-wb-tab]').forEach(b => { b.onclick = () => { if (b.dataset.wbTab !== activeTab) switchTab(b.dataset.wbTab); }; });
  statusSegEl.querySelectorAll('[data-wb-filter]').forEach(b => { b.onclick = () => { statusFilter = b.dataset.wbFilter; renderGallery(); }; });
  danglingBtn.onclick = () => { showDangling = !showDangling; renderGallery(); };
  batchToggleBtn.onclick = () => { batchMode = !batchMode; if (!batchMode) selectedKeys.clear(); renderGallery(); };
  selAllBtn.onclick = () => { visibleRows().forEach(r => selectedKeys.add(r.key)); renderGallery(); };
  batchCancelEl.onclick = () => { batchMode = false; selectedKeys.clear(); renderGallery(); };
  batchApplyBtn.onclick = () => { if (selectedKeys.size) openPickerDrawer(true); };
  autoDetectBtn.onclick = () => runAutoDetectSelfHosted(autoDetectBtn);
  autoBtn.onclick = () => dockerAutoMatch().catch(err => toast('自动匹配失败：' + err.message, 'err'));
  settingsBtn.onclick = () => openSettingsDrawer().catch(() => {});
  section.querySelectorAll('[role="tablist"]').forEach(tl => {
    tl.onkeydown = (e) => {
      const tabs = [...tl.querySelectorAll('[role="tab"]')], i = tabs.indexOf(document.activeElement);
      const n = ({ ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 })[e.key];
      if (i < 0 || n === undefined) return;
      e.preventDefault(); const next = tabs[(n + tabs.length) % tabs.length]; next.focus(); next.click();
    };
  });
  let listTimer = null;
  listSearchEl.oninput = (e) => { clearTimeout(listTimer); const v = e.target.value; listTimer = setTimeout(() => { listFilter = v; renderGallery(); }, 180); };
  q('#wb-list-clear').onclick = () => { clearTimeout(listTimer); listSearchEl.value = listFilter = ''; renderGallery(); listSearchEl.focus(); };

  iconWb = {
    isBusy: () => applying, setExternalBusy: (on, text = '', done = 0, total = 1) => { applying = on; setBusy(on, text, done, total); },
    onAutoMatchApplied: async () => { loadedByTab.containers = loadedByTab.compose = false; if (currentView === 'group:docker') await Promise.all([loadTab('images', true), loadUsedIcons()]); else loadedByTab.images = false; },
    prepareTab: (tab) => { if (!validTabs.includes(tab) || tab === activeTab) return; activeTab = tab; selectedKeys.clear(); batchMode = false; syncTabUI(true); },
    activate: async ({ tab = null, refreshActiveTab = true, refreshUsed = false } = {}) => {
      const tasks = [];
      if (tab && validTabs.includes(tab)) tasks.push(switchTab(tab, refreshActiveTab));
      else if (refreshActiveTab || !loadedByTab[activeTab]) tasks.push(loadTab(activeTab, refreshActiveTab));
      else { renderAlert(); renderGallery(); }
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
