/* ---------- 功能分组与导航 ----------
   分组来自后端 meta.group；内部补丁（meta.hidden，如音乐网页加载器）不在面板出现。
   未声明分组的功能归入「其他」，不会被漏掉。 */
const NAV_GROUPS = [
  { id: 'media', icon: 'film', label: '影视' },
  { id: 'music', icon: 'music', label: '音乐' },
  { id: 'docker', icon: 'docker', label: '图标' },
];
// 后端未返回分组时（例如面板页面比后端先更新）按已知功能兜底，不让分组退化
const KNOWN_GROUPS = {
  'hide-no-avatar-actors': 'media',
  'emby-poster-sync': 'media',
  'library-cover-sync': 'media',
  'poster-search-all-langs': 'media',
  'danmaku': 'media',
  'music-artist-cover': 'music',
  'music-metadata-sync': 'music',
  'music-artist-align': 'music',
  'music-auto-refresh': 'music',
  'docker-icon-manager': 'docker',
  'fnos-app-icons': 'docker',
  'compose-icons': 'docker',
};
const patchGroupOf = (p) => p.meta.group || KNOWN_GROUPS[p.meta.id] || 'other';
const visiblePatches = () => PATCHES.filter(p => !p.meta.hidden);
let NAV = [];
const VIEW_KEY = 'fntools.view';
let currentView = (() => {
  try { return localStorage.getItem(VIEW_KEY) || 'home'; } catch (_) { return 'home'; }
})();
const openRows = new Set();     // 已展开的功能栏

function groupItems(id) {
  return visiblePatches().filter(p => patchGroupOf(p) === id ||
    (id === 'other' && !NAV_GROUPS.some(g => g.id === patchGroupOf(p))));
}

/* ---------- 各功能的界面定义 ----------
   primary：栏上的常用操作；ops：展开区里的全部操作；settings：该功能自己的选项；
   needsEnabled：操作需要功能处于开启状态；confirmToggle：开关前需要确认（会改数据库）。 */
const SECRET_FIELDS = new Set(['emby_token', 'media_token', 'tmdb_token', 'fanart_token', 'webhook_token', 'danmaku_url']);
const CONFIG_PATCH_DEPS = {
  emby_url: ['emby-poster-sync', 'library-cover-sync'],
  emby_token: ['emby-poster-sync', 'library-cover-sync'],
  media_base: ['emby-poster-sync', 'library-cover-sync'],
  media_host: ['emby-poster-sync', 'library-cover-sync'],
  media_token: ['emby-poster-sync', 'library-cover-sync'],
  image_types: ['emby-poster-sync'],
  poll_interval: ['emby-poster-sync'],
  library_cover_interval: ['library-cover-sync'],
  filter_crew: ['hide-no-avatar-actors'],
  tmdb_token: ['poster-search-all-langs'],
  tmdb_proxy_url: ['poster-search-all-langs'],
  fanart_token: ['poster-search-all-langs'],
  fanart_proxy_url: ['poster-search-all-langs'],
  poster_proxy_url: ['poster-search-all-langs'],
  danmaku_url: ['danmaku'],
  inject_web_button: ['music-artist-cover'],
  save_local_artist_jpg: ['music-artist-cover'],
  music_auto_refresh_interval: ['music-auto-refresh'],
  icon_local_dir: ['docker-icon-manager'],
  icon_cache_dir: ['docker-icon-manager'],
};

const FEATURE_UI = {
  'hide-no-avatar-actors': {
    icon: 'userX',
    settings: [{ k: 'filter_crew', label: '无头像的幕后人员', type: 'bool', on: '同时隐藏', off: '保留（只隐藏演员）' }],
  },
  'emby-poster-sync': {
    icon: 'refresh',
    needsEnabled: true,
    primary: { act: 'poll', label: '扫描变更' },
    ops: [
      { act: 'poll', label: '扫描变更' },
      { act: 'poll-force', label: '全量重新同步' },
      { act: 'diagnose', label: '匹配诊断' },
      { act: 'poster-exceptions', label: '同步异常清单', readOnly: true },
      { act: 'poster-unlock', label: '解除海报锁定' },
    ],
    settings: [
      { k: 'poll_interval', label: '轮询间隔（秒，0 为关闭）', type: 'number' },
      { k: 'image_types', label: '同步的图片类型', type: 'array', placeholder: 'Primary,Backdrop,Logo' },
    ],
    note: 'Emby 连接在「设置」中配置。',
  },
  'library-cover-sync': {
    icon: 'image',
    needsEnabled: true,
    primary: { act: 'libcover-sync', label: '立即同步' },
    ops: [
      { act: 'libcover-sync', label: '立即同步' },
      { act: 'libcover-plan', label: '预览匹配' },
      { act: 'libcover-restore', label: '还原默认封面' },
    ],
    settings: [
      { k: 'library_cover_interval', label: '检查间隔（秒，0 为关闭）', type: 'number' },
    ],
    note: '按库名同步 Emby 封面，连接在「设置」中配置；停用保留已有封面。',
  },
  'poster-search-all-langs': {
    icon: 'image',
    note: 'TMDB / Fanart 密钥与代理在「设置」中配置。',
  },
  'danmaku': {
    icon: 'film',
    ops: [
      { act: 'danmaku-test', label: '测试连接' },
      { act: 'danmaku-sync', label: '应用地址' },
    ],
    settings: [
      { k: 'danmaku_url', label: '御坂弹幕地址（含 token）', type: 'text', secret: true,
        placeholder: 'http://主机:7768/api/v1/<token>' },
    ],
    note: '地址含 Token 且写入静态配置，未登录访客亦可读，建议用独立限额 Token（HTTPS 页面需 HTTPS 地址）；改后点「应用地址」。',
  },
  'music-artist-cover': {
    icon: 'portrait',
    primary: (p) => {
      const n = p.status?.details?.stats?.has_local || 0;
      return n ? { act: 'music-import-local', label: `导入 ${n} 位本地封面` } : null;
    },
    ops: [
      { act: 'music-import-local', label: '导入本地封面' },
      { act: 'music-force-refresh', label: '重导本地封面' },
      { act: 'music-manage', label: '管理歌手封面' },
      { act: 'music-open-web', label: '打开飞牛音乐' },
    ],
    settings: [
      { k: 'inject_web_button', label: '歌手页换封面按钮', type: 'bool', on: '显示', off: '不显示' },
      { k: 'save_local_artist_jpg', label: '在线换图写回 artist.jpg', type: 'bool', on: '写回歌手目录', off: '只写飞牛封面库' },
    ],
  },
  'music-metadata-sync': {
    icon: 'tag',
    primary: { act: 'music-metadata-drift', label: '检测差异' },
    ops: [
      { act: 'music-metadata-drift', label: '检测元数据差异' },
      { act: 'music-fill-missing-years', label: '补齐空缺年份' },
      { act: 'lyrics-import-candidates', label: '本地歌词待导入', readOnly: true },
    ],
    note: '开关控制扫描后自动补年份；差异检测与手动补齐随时可用。',
  },
  'music-auto-refresh': {
    icon: 'tag',
    settings: [
      { k: 'music_auto_refresh_interval', label: '检测间隔（秒，默认 300）', type: 'number', min: 30 },
    ],
    note: '开启后按间隔检测变更并自动刷新，连续失败自动停止。',
  },
  'music-artist-align': {
    icon: 'users',
    tag: { cls: 'warn', text: '改数据库' },
    confirmToggle: true,
    note: '开启净化、关闭按记录还原，切换前会再次确认。',
  },
  'docker-icon-manager': {
    icon: 'docker',
    title: '镜像与容器图标',
    needsEnabled: true,
    primary: { act: 'docker-manage', label: '管理图标' },
    ops: [
      { act: 'docker-manage', label: '管理图标' },
      { act: 'docker-auto', label: '自动匹配' },
      { act: 'docker-cache-all', label: '下载图标库' },
    ],
    settings: [
      { k: 'icon_local_dir', label: '自备图标目录', type: 'text', placeholder: '留空用数据目录 icons-local' },
      { k: 'icon_cache_dir', label: '下载缓存目录', type: 'text', placeholder: '留空用数据目录 icon-cache' },
    ],
    note: '镜像换图后，容器与 Compose 自动复用；也可按容器单独覆盖。',
  },
  'fnos-app-icons': {
    icon: 'image',
    needsEnabled: true,
    primary: { act: 'appicon-manage', label: '管理图标' },
    ops: [
      { act: 'appicon-manage', label: '管理图标' },
    ],
    note: '只读挂载生效，飞牛大版本升级前建议先关闭。',
  },
  'compose-icons': {
    icon: 'box',
    needsEnabled: true,
    primary: { act: 'compose-manage', label: '管理图标' },
    ops: [
      { act: 'compose-manage', label: '管理图标' },
    ],
    note: '未单独设图时自动继承镜像图标；只读挂载生效，大版本升级前建议先关闭。',
  },
};

const isExperimentalPatch = (p) => {
  const level = p.status?.details?.support_level;
  if (level === 'supported') return false;
  if (level === 'experimental' || level === 'blocked') return true;
  return Boolean(FEATURE_UI[p.meta.id]?.experimental);
};
const patchEnabled = (p) => Boolean(p.state?.enabled || p.status?.enabled);
const patchInactive = (p) => Boolean(p.state?.enabled && !p.status?.enabled);
const REAPPLY_PATCHES = new Set(['hide-no-avatar-actors', 'poster-search-all-langs', 'danmaku',
  'music-artist-cover', 'music-metadata-sync']);
const canReapply = (p) => REAPPLY_PATCHES.has(p.meta.id) && p.status?.available &&
  (patchInactive(p) || (patchEnabled(p) && p.status?.healthy === false));

function patchStatusText(p) {
  const st = p.status || {};
  if (patchInactive(p)) {
    const reason = st.available ? '' : st.message;
    return '已开启但未生效' + (reason ? ' · ' + reason : '');
  }
  const ui = FEATURE_UI[p.meta.id];
  if (isExperimentalPatch(p) && !patchEnabled(p) && st.available && ui?.experimentalSummary) {
    const assigned = st.details?.assigned || 0;
    return ui.experimentalSummary + (assigned ? ` · 已记录 ${assigned} 个` : '');
  }
  let msg = st.message || (patchEnabled(p) ? '已开启' : '未开启');
  const cCustom = st.details?.container_customized_count;
  if (p.meta.id === 'docker-icon-manager' && cCustom > 0 && !msg.includes('容器独立')) {
    msg += ` · 容器独立 ${cCustom} 个`;
  }
  return msg;
}

function rowState(p) {
  const st = p.status || {};
  const available = Boolean(st.available), enabled = patchEnabled(p);
  if (patchInactive(p)) return 'error';
  if (!available) return enabled ? 'error' : 'unsupported';
  if (!enabled) return 'off';
  return st.healthy === false ? 'error' : 'on';
}

function settingField(f) {
  const v = CONFIG[f.k];
  const label = `<span>${esc(f.label)}</span>`;
  if (f.type === 'bool') {
    const on = v === true || v === 'true';
    return `<label class="f">${label}<select data-fk="${esc(f.k)}" data-bool="1">
      <option value="true"${on ? ' selected' : ''}>${esc(f.on)}</option>
      <option value="false"${on ? '' : ' selected'}>${esc(f.off)}</option></select></label>`;
  }
  if (f.type === 'array') {
    return `<label class="f">${label}<input data-fk="${esc(f.k)}" data-array="1"
      value="${esc(Array.isArray(v) ? v.join(',') : (v ?? ''))}" placeholder="${esc(f.placeholder || '')}"></label>`;
  }
  if (f.secret || SECRET_FIELDS.has(f.k)) {
    const isSet = Boolean(CONFIG[f.k + '_set']);
    const ph = isSet ? '已配置，留空保持不变；输入新值覆盖' : (f.placeholder || '');
    return `<label class="f">${label}<div class="secret-input-wrap">
      <input data-fk="${esc(f.k)}" data-secret="1" data-orig-placeholder="${esc(f.placeholder || '')}" type="password" autocomplete="off"
        value="" placeholder="${esc(ph)}">
      <button type="button" class="btn btn-sm ghost${isSet ? '' : ' hidden'}" data-clear-secret="${esc(f.k)}">清除</button>
    </div></label>`;
  }
  const range = f.min != null ? ` min="${esc(f.min)}" data-min="${esc(f.min)}"` : '';
  return `<label class="f">${label}<input data-fk="${esc(f.k)}" type="${f.type === 'number' ? 'number' : 'text'}"${range}
    value="${esc(v ?? '')}" placeholder="${esc(f.placeholder || '')}"></label>`;
}

function featureDetail(p, ui, usable) {
  const m = p.meta, st = p.status || {};
  const ops = (ui.ops || []).filter(o => usable || o.readOnly);
  if (canReapply(p)) ops.push({ act: 'reapply', label: '预演并重新应用' });
  const settings = ui.settings || [];
  return `<div class="feature-detail">
    <div class="patch-desc">${esc(m.desc)}</div>
    ${(st.message || '').length > 40 ? `<div class="detail-status">${esc(st.message)}</div>` : ''}
    ${ui.warning ? `<div class="feature-callout"><b>⚠ 说明</b><span>${esc(ui.warning)}</span></div>` : ''}
    ${ops.length ? `<div class="detail-section"><div class="detail-title">操作</div><div class="detail-ops">
      ${ops.map(o => `<button class="btn btn-sm" data-act="${esc(o.act)}" data-id="${esc(m.id)}">${esc(o.label)}</button>`).join('')}
    </div></div>` : ''}
    ${settings.length ? `<div class="detail-section"><div class="detail-title">设置</div>
      <div class="detail-form">${settings.map(settingField).join('')}</div>
      <div class="detail-foot"><button class="btn btn-sm primary-ghost" data-act="save-feature" data-id="${esc(m.id)}">保存设置</button></div>
    </div>` : ''}
    ${ui.note ? `<div class="detail-section muted">${esc(ui.note)}${ui.note.includes('「设置」')
      ? ' <a href="#" data-nav-link="config">前往设置</a>' : ''}</div>` : ''}
  </div>`;
}

function featureRow(p) {
  const m = p.meta, st = p.status || {}, ui = FEATURE_UI[m.id] || {};
  const displayName = ui.title || m.name;
  const state = rowState(p);
  const enabled = patchEnabled(p), available = Boolean(st.available);
  const canToggle = available || enabled;
  const usable = available && (!ui.needsEnabled || st.enabled);
  const primary = usable ? (typeof ui.primary === 'function' ? ui.primary(p) : ui.primary) : null;
  const open = openRows.has(m.id);
  const exp = isExperimentalPatch(p);
  const tags = [];
  if (ui.tag) tags.push(`<span class="feature-tag ${ui.tag.cls}">${esc(ui.tag.text)}</span>`);
  if (!enabled && m.default_enabled && available && !exp) tags.push('<span class="feature-tag rec">推荐</span>');
  if (exp) tags.push('<span class="feature-tag warn">不建议</span>');
  if (state === 'error') tags.push('<span class="feature-tag err">需处理</span>');
  if (state === 'unsupported') tags.push('<span class="feature-tag warn">环境不支持</span>');
  const status = patchStatusText(p);
  return `
  <div class="feature-row${open ? ' is-open' : ''}" data-feature="${esc(m.id)}" data-state="${state}">
    <div class="feature-head">
      <span class="feature-icon">${icon(ui.icon)}</span>
      <div class="feature-main">
        <div class="feature-name">${esc(displayName)}${tags.join('')}</div>
        <div class="feature-status" title="${esc(status)}">${esc(status)}</div>
      </div>
      ${primary ? `<button class="btn btn-sm" data-act="${esc(primary.act)}" data-id="${esc(m.id)}">${esc(primary.label)}</button>` : ''}
      <label class="switch" title="${enabled ? '点击关闭' : (canToggle ? '点击开启' : '当前环境不支持')}">
        <input type="checkbox" data-act="toggle" data-id="${esc(m.id)}" aria-label="${esc(displayName)}"${enabled ? ' checked' : ''}${canToggle ? '' : ' disabled'}>
        <span class="slider"></span>
      </label>
      <button type="button" class="feature-chevron" data-expand="${esc(m.id)}" aria-expanded="${open}" aria-label="${open ? '收起' : '展开'}${esc(displayName)}">${icon('chevron', 16)}</button>
    </div>
    ${open ? featureDetail(p, ui, usable) : ''}
  </div>`;
}

function renderNav() {
  const vis = visiblePatches();
  NAV = NAV_GROUPS.filter(g => vis.some(p => patchGroupOf(p) === g.id));
  if (vis.some(p => !NAV_GROUPS.some(g => g.id === patchGroupOf(p)))) {
    NAV.push({ id: 'other', icon: 'box', label: '其他' });
  }
  $('#nav-groups').innerHTML = NAV.map(g => {
    const items = groupItems(g.id);
    const on = items.filter(patchEnabled).length;
    // 只在有问题时亮红点；正常是常态，不需要一直亮着
    const broken = items.filter(p => rowState(p) === 'error').length;
    const dot = broken
      ? `<span class="nav-dot" data-s="err" title="${broken} 项功能需处理" role="img" aria-label="${broken} 项功能需处理"></span>` : '';
    const view = 'group:' + g.id;
    return `<button type="button" class="nav-item" data-nav="${esc(view)}"${currentView === view ? ' aria-current="page"' : ''}
      title="${on}/${items.length} 项已开启">
      ${icon(g.icon)}<span>${esc(g.label)}</span>${dot}</button>`;
  }).join('');
}

function renderPatchGroup() {
  const id = currentView.startsWith('group:') ? currentView.slice(6) : '';
  const g = NAV.find(x => x.id === id) || NAV[0];
  $('#btn-video-nfo').classList.toggle('hidden', g?.id !== 'media');
  if (!g) {
    $('#page-title').textContent = '功能';
    $('#page-sub').textContent = '';
    $('#patch-list').innerHTML = '<div class="card">暂无可用功能</div>';
    return;
  }
  const items = groupItems(g.id);
  const on = items.filter(patchEnabled).length;
  $('#page-title').textContent = g.label;
  $('#page-sub').textContent = `${items.length} 项功能 · ${on} 项已开启`;
  // 「一键开启推荐」只在首次使用（还没有开启任何功能）时出现
  const vis = visiblePatches();
  const firstUse = !vis.some(patchEnabled) &&
    vis.some(p => p.meta.default_enabled && p.status?.available);
  $('#recommend-banner').classList.toggle('hidden', !firstUse);
  const main = items.filter(p => !isExperimentalPatch(p)), exp = items.filter(isExperimentalPatch);
  const list = (xs) => `<div class="feature-list">${xs.map(featureRow).join('')}</div>`;
  $('#patch-list').innerHTML = (main.length ? list(main) : '') + (exp.length
    ? `<div class="list-section">实验性 <span class="feature-tag warn">${exp.length}</span>
        <span class="list-section-hint">当前飞牛版本下不生效，建议保持关闭</span></div>${list(exp)}`
    : '');
}

