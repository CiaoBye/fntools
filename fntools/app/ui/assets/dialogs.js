/* ---------- 诊断与工具弹窗 ---------- */
function openToolDialog(title, content) {
  const mask = document.createElement('div');
  mask.className = 'confirm-mask tool-mask';
  mask.innerHTML = `<div class="confirm-panel tool-panel">
    <header class="tool-head"><h3>${esc(title)}</h3><button type="button" class="btn btn-sm" data-tool-close>关闭</button></header>
    ${content}
  </div>`;
  const closeButton = mask.querySelector('[data-tool-close]');
  const close = attachModalBehavior(mask, {
    label: title,
    canClose: () => mask.dataset.writing !== 'true',
    initialFocus: closeButton,
    fallbackFocusSelector: 'nav [aria-current="page"]',
  });
  closeButton.onclick = close;
  return mask;
}

function setToolWriting(dialog, writing) {
  dialog.dataset.writing = String(writing);
  const closer = dialog.querySelector('[data-tool-close]');
  closer.disabled = writing;
}

function showBackupPreview(id) {
  const base = '/api/backups/' + encodeURIComponent(id);
  const labels = {restore: '还原', remove: '删除', skip: '跳过', error: '错误', unchanged: '无需改动'};
  const dialog = openToolDialog('回滚预演', `
    <div class="tool-content" tabindex="0" data-results></div>
    <div role="status" aria-live="polite" data-status></div>
    <div class="tool-footer">
      <label class="hidden" data-force-wrap style="display:flex;align-items:center;gap:6px;margin-right:auto;font-size:12.5px;cursor:pointer">
        <input type="checkbox" data-force style="width:auto">
        <span>强制回滚（跳过校验并覆盖）</span>
      </label>
      <button type="button" class="btn danger" data-commit disabled>执行回滚</button>
    </div>`);
  const results = dialog.querySelector('[data-results]');
  const status = dialog.querySelector('[data-status]');
  const commit = dialog.querySelector('[data-commit]');
  const forceWrap = dialog.querySelector('[data-force-wrap]');
  const forceInput = dialog.querySelector('[data-force]');
  let baseCanRun = false;
  const syncCommitState = () => {
    commit.disabled = !(baseCanRun || forceInput.checked);
  };
  forceInput.onchange = syncCommitState;
  async function preview() {
    commit.disabled = true;
    forceWrap.classList.add('hidden');
    forceInput.checked = false;
    status.textContent = '正在校验恢复点…';
    const plan = await api(base + '/preview');
    if (!dialog.isConnected) return;
    const items = plan.items || [];
    results.innerHTML = items.length
      ? `<ul class="tool-results">${items.map(item => `<li><strong>${esc(labels[item.action] || item.action)}</strong>
        ${esc(item.path)}${item.reason ? '<div class="muted">' + esc(item.reason) + '</div>' : ''}</li>`).join('')}</ul>`
      : '<p>此恢复点没有待处理文件。</p>';
    const mutations = items.filter(item => item.action === 'restore' || item.action === 'remove').length;
    const hasBlocked = items.some(item => item.action === 'skip' || item.action === 'error');
    const canFinalize = plan.ok && plan.phase !== 'reverted';
    baseCanRun = Boolean(mutations || canFinalize);
    if (plan.phase !== 'reverted' && (hasBlocked || !plan.ok)) {
      forceWrap.classList.remove('hidden');
    }
    syncCommitState();
    commit.textContent = mutations ? '执行回滚' : (hasBlocked ? '强制回滚' : '完成回滚');
    status.textContent = mutations
      ? `预计修改 ${mutations} 项。执行时会重新校验当前文件与备份内容。`
      : canFinalize ? '文件无需改动，可以完成回滚记录。' : '部分文件发生变更或缺失；如需强行恢复，可勾选「强制回滚」。';
  }
  preview().catch(err => { status.textContent = '预演失败：' + err.message; });
  commit.onclick = async () => {
    commit.disabled = true;
    setToolWriting(dialog, true);
    results.focus();
    status.textContent = '正在回滚…';
    try {
      const r = await api(base + '/rollback', {method: 'POST', body: {force: forceInput.checked}});
      const skipped = r.skipped || [], errors = r.errors || [];
      status.textContent = `已还原 ${r.restored?.length || 0} 项 · 已删除 ${r.removed?.length || 0} 项 · 跳过 ${skipped.length} 项 · 失败 ${errors.length} 项`;
      results.innerHTML = [...skipped, ...errors].length
        ? `<ul class="tool-results">${[...skipped, ...errors].map(item => `<li>${esc(item.path || '')}
          <div class="muted">${esc(item.reason || item.error || '')}</div></li>`).join('')}</ul>`
        : '';
      if (skipped.length || errors.length) {
        baseCanRun = false;
        forceWrap.classList.remove('hidden');
        syncCommitState();
      }
      await Promise.allSettled([loadBackups(), loadPatches()]);
    } catch (err) {
      status.textContent = '回滚失败：' + err.message;
      syncCommitState();
    } finally {
      setToolWriting(dialog, false);
      if (!dialog.contains(document.activeElement)) dialog.querySelector('[data-tool-close]').focus();
    }
  };
}

const POSTER_EXCEPTION_LABELS = {
  unmatched: '未匹配', ambiguous: '匹配冲突', outside_library: '库未参与同步', strm: 'STRM 条目',
  duplicate: '重复条目', no_image: '缺少来源图片', sync_failed: '同步失败', season_failed: '季海报同步失败',
  scan_failed: '扫描失败',
};

function showPosterExceptions() {
  const base = '/api/patch-custom/emby-poster-sync';
  const dialog = openToolDialog('海报同步异常清单', `
    <div class="tool-filters">
      <label class="f"><span>媒体库</span><select data-library aria-label="媒体库"><option value="">全部媒体库</option></select></label>
      <label class="f"><span>原因</span><select data-reason aria-label="原因"><option value="">全部原因</option>
        ${Object.entries(POSTER_EXCEPTION_LABELS).map(([value, label]) => `<option value="${value}">${label}</option>`).join('')}
      </select></label>
      <button type="button" class="btn btn-sm" data-refresh>重新检查</button>
    </div>
    <div class="tool-content" tabindex="0" data-results></div>
    <div role="status" aria-live="polite" data-status></div>
    <div class="tool-footer">
      <span class="muted" data-page></span>
      <button type="button" class="btn btn-sm" data-prev disabled>上一页</button>
      <button type="button" class="btn btn-sm" data-next disabled>下一页</button>
    </div>`);
  const library = dialog.querySelector('[data-library]');
  const reason = dialog.querySelector('[data-reason]');
  const status = dialog.querySelector('[data-status]');
  const results = dialog.querySelector('[data-results]');
  const prev = dialog.querySelector('[data-prev]');
  const next = dialog.querySelector('[data-next]');
  const refresh = dialog.querySelector('[data-refresh]');
  let page = 1, pages = 1, total = 0, sequence = 0, rows = [];
  async function load(wanted, fresh = false) {
    const seq = ++sequence;
    library.disabled = reason.disabled = prev.disabled = next.disabled = refresh.disabled = true;
    results.setAttribute('aria-busy', 'true');
    results.querySelectorAll('button').forEach(button => { button.disabled = true; });
    status.textContent = fresh ? '正在检查媒体库…' : '正在加载…';
    try {
      const r = await api(base + '/exceptions', { method: 'POST', body: {
        library: library.value, reason: reason.value, refresh: fresh, page: wanted, page_size: 25,
      } });
      if (seq !== sequence || !dialog.isConnected) return;
      if (!r.ok) throw new Error(r.error || r.message || '检查失败');
      rows = r.rows || [];
      page = r.page;
      total = r.total;
      pages = Math.max(1, Math.ceil(total / r.page_size));
      const selected = library.value;
      library.replaceChildren(new Option('全部媒体库', ''), ...(r.libraries || []).map(name => new Option(name, name)));
      if ([...library.options].some(option => option.value === selected)) library.value = selected;
      results.innerHTML = rows.length
        ? `<ul class="tool-results">${rows.map((row, i) => `<li>
            <strong>${esc(row.name || row.id || '媒体库扫描')}</strong> · ${esc(POSTER_EXCEPTION_LABELS[row.reason] || row.reason)}
            <div class="muted">${esc([row.library, row.target ? '目标：' + row.target : '', row.detail].filter(Boolean).join(' · '))}</div>
            ${row.retryable ? `<button type="button" class="btn btn-sm" data-retry="${i}" aria-label="重试同步 ${esc(row.name)}">重试同步</button>` : ''}
          </li>`).join('')}</ul>`
        : '<p>当前筛选下没有异常。</p>';
      dialog.querySelector('[data-page]').textContent = `第 ${page} / ${pages} 页 · ${total} 项`;
      status.textContent = r.warning
        ? '本次检查未完成：' + r.warning
        : `已检查 ${r.checked || 0} 个条目${r.scanned_at ? ' · ' + r.scanned_at : ''}`;
    } catch (err) {
      if (seq !== sequence || !dialog.isConnected) return;
      results.textContent = '';
      dialog.querySelector('[data-page]').textContent = '';
      status.textContent = '检查失败：' + err.message;
      page = pages = 1;
    } finally {
      if (seq === sequence && dialog.isConnected) {
        results.removeAttribute('aria-busy');
        library.disabled = reason.disabled = refresh.disabled = false;
        prev.disabled = page <= 1;
        next.disabled = page >= pages;
      }
    }
  }
  library.onchange = reason.onchange = () => load(1);
  refresh.onclick = () => load(1, true);
  prev.onclick = () => load(page - 1);
  next.onclick = () => load(page + 1);
  results.onclick = async (event) => {
    const button = event.target.closest('[data-retry]');
    if (!button || dialog.dataset.writing === 'true') return;
    const row = rows[Number(button.dataset.retry)];
    if (!row?.retryable) return;
    const confirmed = await askConfirm({
      title: '重试海报同步',
      desc: `将按 Emby 当前图片重试「${row.name}」${row.target ? ' → ' + row.target : ''}。`,
      confirmText: '重试同步',
    });
    if (!confirmed || !dialog.isConnected) return;
    setToolWriting(dialog, true);
    results.focus();
    dialog.querySelectorAll('button, select').forEach(control => { control.disabled = true; });
    status.textContent = '正在重试同步…';
    try {
      const r = await api(base + '/retry-exception', { method: 'POST', body: { id: row.id, target_guid: row.target_guid } });
      if (!r.ok) throw new Error(r.errors?.[0] || r.message || r.error || '重试未完成');
      await load(page);
      status.textContent = r.message || '已重试同步。';
      await loadPatches().catch(() => {});
    } catch (err) {
      status.textContent = '重试失败：' + err.message;
    } finally {
      setToolWriting(dialog, false);
      library.disabled = reason.disabled = refresh.disabled = false;
      prev.disabled = page <= 1;
      next.disabled = page >= pages;
      results.querySelectorAll('button').forEach(control => { control.disabled = false; });
    }
  };
  load(1, true);
}

function showLyricsImportCandidates() {
  const dialog = openToolDialog('本地歌词待导入', `
    <p class="muted">按批检查已入库曲目，找出可补录的同名 LRC 文件。</p>
    <div class="tool-content" tabindex="0" data-results></div>
    <div role="status" aria-live="polite" data-status></div>
    <div class="tool-footer"><button type="button" class="btn btn-sm" data-more>检查下一批</button></div>`);
  const results = dialog.querySelector('[data-results]');
  const status = dialog.querySelector('[data-status]');
  const more = dialog.querySelector('[data-more]');
  let cursor = 0, checked = 0, candidates = 0, issues = 0;
  const allEntries = [];
  async function load() {
    more.disabled = true;
    results.setAttribute('aria-busy', 'true');
    status.textContent = '正在检查曲目…';
    try {
      const r = await api('/api/patch-custom/music-artist-enhancer/lyrics-import-candidates', {
        method: 'POST', body: { cursor, limit: 100 },
      });
      if (!dialog.isConnected) return;
      if (!r.ok) throw new Error(r.error || r.message || '检查失败');
      cursor = r.next_cursor ?? null;
      const items = (r.items || []).map(x => ({ ...x, _kind: 'candidate' }));
      const warnings = (r.issues || []).map(x => ({ ...x, _kind: 'issue' }));
      checked += r.checked || 0;
      candidates += items.length;
      issues += warnings.length;
      allEntries.push(...items, ...warnings);
      results.innerHTML = allEntries.length ? `<ul class="tool-results">${allEntries.map(item => `<li>
        <strong>${esc(item.title || '未命名曲目')}</strong>
        <span class="badge ${item._kind === 'candidate' ? 'ok' : 'warn'}" style="margin-left:6px">${item._kind === 'candidate' ? '待补录' : '需处理'}</span>
        <div class="muted">${esc(item.audio_path)}</div>
        <div>${esc(item.lyric_path || item.reason)}</div>
      </li>`).join('')}</ul>` : '<p>没有待补录或需处理的曲目。</p>';
      status.textContent = `累计检查 ${checked} 首 · 待补录 ${candidates} 首 · 需处理 ${issues} 首${cursor === null ? ' · 检查完成' : ''}`;
      if (cursor === null) more.textContent = '已全部检查';
    } catch (err) {
      status.textContent = '检查失败：' + err.message;
      more.textContent = '重试检查';
    } finally {
      results.removeAttribute('aria-busy');
      more.disabled = cursor === null;
    }
  }
  more.onclick = () => {
    more.textContent = '检查下一批';
    load();
  };
  load();
}

function showVideoNfo() {
  const dialog = openToolDialog('生成影视 NFO', `
    <form class="tool-content" data-nfo-form>
      <p class="muted">下载后将 NFO 放到视频同目录，并在飞牛影视媒体库中启用优先读取本地 NFO 和图片。</p>
      <label class="f"><span>视频文件名</span><input name="filename" placeholder="例如 家庭录像.mp4" required maxlength="255"></label>
      <label class="f"><span>标题</span><input name="title" required maxlength="300"></label>
      <label class="f"><span>日期（可选）</span><input name="date" type="date" min="0001-01-01" max="9999-12-31"></label>
      <label class="f"><span>简介（可选）</span><textarea name="plot" rows="3" maxlength="10000"></textarea></label>
      <p class="tool-error" role="alert" data-error></p>
      <details open><summary>预览 NFO</summary><pre class="tool-preview" data-nfo-preview></pre></details>
      <div class="tool-footer"><button class="btn primary" type="submit" disabled>下载 NFO</button></div>
    </form>`);
  const form = dialog.querySelector('[data-nfo-form]');
  const preview = form.querySelector('[data-nfo-preview]');
  const submit = form.querySelector('button[type="submit"]');
  const error = form.querySelector('[data-error]');
  const encoder = new TextEncoder();
  function prepare() {
    const data = new FormData(form);
    const filename = data.get('filename').trim(), title = data.get('title').trim();
    const extension = filename.lastIndexOf('.');
    if (filename) {
      if (/[<>:"/\\|?*\x00-\x1f]/.test(filename)) {
        error.textContent = '文件名不能包含路径分隔符或特殊字符（<>:"/\\|?*）。';
        return { nfo: null, msg: '请修正文件名中的非法字符。' };
      }
      if (extension <= 0 || extension === filename.length - 1) {
        error.textContent = '请输入带扩展名的视频文件名。';
        return { nfo: null, msg: '请先输入带扩展名的视频文件名。' };
      }
      const nfoName = filename.slice(0, extension) + '.nfo';
      if (encoder.encode(nfoName).length > 255) {
        error.textContent = '生成的 .nfo 文件名超过 255 字节限制，请缩短文件名。';
        return { nfo: null, msg: '文件名过长，请缩短后重试。' };
      }
    }
    if (!form.elements.date.validity.valid) {
      error.textContent = '请输入有效的日期。';
      return { nfo: null, msg: '日期格式无效。' };
    }
    if (!filename || !title) return { nfo: null, msg: '请先填写视频文件名和标题。' };
    const fields = [['title', title], ['premiered', data.get('date')], ['plot', data.get('plot').trim()]];
    const xml = fields.filter(([, value]) => value).map(([tag, value]) => {
      const safe = value.replace(/[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\u{10000}-\u{10ffff}]/gu, '');
      return `  <${tag}>${esc(safe)}</${tag}>`;
    }).join('\n');
    return { nfo: {filename: filename.slice(0, extension) + '.nfo', xml: `<?xml version="1.0" encoding="UTF-8"?>\n<movie>\n${xml}\n</movie>\n`}, msg: '' };
  }
  form.oninput = () => {
    error.textContent = '';
    const res = prepare();
    const nfo = res.nfo;
    preview.textContent = nfo?.xml || res.msg || '请先填写视频文件名和标题。';
    submit.disabled = !nfo;
    submit.textContent = nfo ? '下载 ' + nfo.filename : '下载 NFO';
  };
  form.onsubmit = (event) => {
    event.preventDefault();
    const { nfo } = prepare();
    if (!nfo) return;
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([nfo.xml], {type: 'application/xml;charset=utf-8'}));
    link.download = nfo.filename;
    form.appendChild(link);
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    link.remove();
    toast('已生成并下载 ' + nfo.filename, 'ok');
  };
  form.oninput();
}

/* ---------- 匹配诊断弹窗 ---------- */
function showDiagnose(r) {
  const cls = (r.match_rate ?? 0) >= 80 ? 'ok' : 'warn';
  const rows = (list) => (list || []).map(x =>
    `<div class="muted">· ${esc(x.name)}${x.target ? ' → ' + esc(x.target) : ''}${x.reason && x.reason !== '飞牛影视中未找到对应条目' ? '：' + esc(x.reason) : ''}</div>`).join('');
  openToolDialog('匹配诊断结果', `<div class="tool-content" tabindex="0">
    <p><span class="badge ${cls}">匹配率 ${esc(r.match_rate ?? 0)}%</span>
       取样 ${esc(r.emby?.sampled ?? 0)} / Emby 共 ${esc(r.emby?.items_total ?? 0)} 条 ·
       影视 ${esc(r.media?.entries ?? 0)} 条</p>
    <p>匹配 <b>${esc(r.matched ?? 0)}</b> 条（其中 ${esc(r.matched_with_poster ?? 0)} 条有海报），
       未匹配 <b>${esc(r.unmatched ?? 0)}</b> 条</p>
    ${r.libraries ? `<p class="muted">参与同步的媒体库：${esc((r.libraries.shared || []).join('、') || '无')}${(r.libraries.emby_only || []).length ? '<br>跳过 Emby 独有媒体库：' + esc(r.libraries.emby_only.join('、')) : ''}</p>` : '<p class="muted">未能对应两边媒体库目录，按全部 Emby 条目匹配</p>'}
    ${r.samples?.matched?.length ? '<p><b>匹配示例</b></p>' + rows(r.samples.matched) : ''}
    ${r.samples?.unmatched?.length ? '<p><b>未匹配示例</b></p>' + rows(r.samples.unmatched) : ''}
    <p class="muted">${esc(r.hint || '')}</p>
  </div>`);
}

/* 读取飞牛音乐的登录令牌。
   cookie 的 domain 是 NAS 地址、path=/，所以面板页（不同端口）也能读到；
   它只在跳转到本机服务时随请求带一次，不写入任何存储。 */
function readMusicToken() {
  const m = document.cookie.match(/(?:^|;\s*)music-token=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : '';
}

/* 基本标签走官方接口；已有本地歌词只更新内容，保留曲目与歌词身份。 */
async function refreshDriftedMetadata(items, btn) {
  const guids = items.map(i => i.guid).filter(Boolean);
  if (!guids.length) return;
  if (!await askConfirm({
    title: '刷新元数据',
    desc: `重新读取选中的 ${guids.length} 个曲目的标签和本地歌词。`,
    list: [
      '更新标题 / 专辑 / 艺术家 / 风格 / 年份，以及已有的内嵌和同名外置歌词',
      '收藏、播放历史、自建歌单都不受影响（曲目记录本身不变）',
      '保留封面、歌词选择和时间偏移；在线和手动关联歌词不改动',
    ],
    note: '仅更新已有歌词；新增、移除或有歧义的歌词保留原值并提示。库中没有的艺术家或风格会列出。',
    confirmText: '开始刷新',
  })) return;

  const token = readMusicToken();
  if (!token) {
    toast('没读到飞牛音乐的登录令牌 —— 请先在浏览器里打开并登录一次飞牛音乐，再回来刷新', 'err');
    return;
  }
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = '刷新中…';
  try {
    const r = await api('/api/patch-custom/music-artist-enhancer/refresh-metadata', {
      method: 'POST',
      body: { guids, token },
    });
    const d = r.data || {};
    if (!r.ok) throw new Error(r.error || d.error || '刷新失败');
    const missed = (d.missing_names || []).length
      ? `；库中还没有：${d.missing_names.slice(0, 6).join('、')}${d.missing_names.length > 6 ? ' 等' : ''}`
      : '';
    const problems = [
      ...(d.failed || []).map(i => `${i.title || i.guid}：${i.error}`),
      ...(d.lyric_issues || []).map(i => `${i.title || i.guid}：${(i.errors || []).join('；')}`),
    ];
    const summary = `基本标签已刷新 ${d.metadata_refreshed ?? d.refreshed ?? 0} / ${d.requested || 0} 个曲目，已更新 ${d.lyrics_updated || 0} 份歌词`;
    toast(summary + missed, problems.length ? 'err' : 'ok');
    const panel = btn.closest('.card');
    panel.querySelector('[data-metadata-result]')?.remove();
    const result = document.createElement('div');
    result.dataset.metadataResult = '';
    result.setAttribute('role', 'status');
    result.style.cssText = 'font-size:12.5px;line-height:1.6;max-height:180px;overflow:auto';
    result.innerHTML = `<div>${esc(summary + missed)}</div>`
      + (problems.length ? `<details open><summary>有 ${esc(problems.length)} 个曲目未完整刷新</summary>`
        + problems.map(p => `<div style="color:var(--warn)">${esc(p)}</div>`).join('') + '</details>' : '')
      + ((d.metadata_refreshed ?? d.refreshed ?? 0) ? `<div class="muted">${d.lyrics_updated
          ? '刷新飞牛音乐页面并重新打开歌曲，可载入更新后的信息和歌词。'
          : '刷新飞牛音乐页面，可载入已更新的基本标签。'}</div>` : '');
    panel.insertBefore(result, btn.parentElement);
    if (d.failed && d.failed.length) {
      console.warn('[FnTools] 刷新失败的曲目：', d.failed);
    }
    btn.textContent = problems.length ? '部分刷新完成' : '刷新完成';
    setTimeout(() => {
      btn.disabled = false;
      btn.textContent = label;
      btn.dispatchEvent(new Event('metadata-refresh-idle'));
    }, 2500);
  } catch (err) {
    toast('刷新失败：' + (err.message || err), 'err');
    btn.disabled = false;
    btn.textContent = label;
  }
}

/* ---------- 元数据差异清单 ----------
   背景（NAS 实测确认）：飞牛的「扫描音乐库」只做「文件系统 ↔ 数据库」的增删对比 ——
   文件不在库就新建解析、文件消失就删记录，而**已入库的文件一律跳过重新解析**，
   判据与 size / hash / mtime 都无关。所以用外部软件改完内嵌标签后，
   无论点多少次扫描，界面都还是旧值。
   差异只能自己比出来：读文件标签 → 与库里的值对照 → 列给用户看。 */
function showMetadataDrift(data) {
  const items = data.items || [];
  const stats = `检查 ${esc(data.checked)} 个文件（另有 ${esc(data.skipped)} 个未参与检查），`
    + `发现 <b>${esc(data.drifted)}</b> 个与库中不一致 · 耗时 ${esc((Number(data.elapsed_ms || 0) / 1000).toFixed(1))}s`;
  // 读不出标签的文件数必须显示：否则 ffprobe 缺失/全部读取失败时，
  // 界面会显示「未发现差异 🎉」，把「工具没工作」伪装成「标签没问题」。
  const unreadable = data.unreadable || 0;
  const lyricIssues = data.lyric_issues || [];
  const lyricWarn = data.lyrics_available === false
    ? '<div class="muted">未找到歌词存储，本次仅检查基本标签。</div>'
    : (lyricIssues.length ? `<details open><summary>有 ${esc(lyricIssues.length)} 项歌词未完成检查</summary>`
      + lyricIssues.map(i => `<div class="muted">${esc(i.title || i.guid)}：${esc(i.error)}</div>`).join('') + '</details>' : '');
  const warn = (unreadable
    ? `<div style="padding:10px 12px;border-radius:8px;background:var(--warn-subtle);border:1px solid var(--warn);color:var(--fg);font-size:12.5px">
         有 <b>${esc(unreadable)}</b> 个文件读不出内嵌标签（格式不支持 / 权限不足 / 文件损坏），
         它们<b>未参与比对</b>，所以「未发现差异」不代表这些文件没问题。
       </div>`
    : '') + lyricWarn;
  const rows = items.map((it, index) => {
    const first = it.diffs[0];
    const extra = it.diffs.slice(1)
      .map(d => `<div class="muted" style="font-size:12px;margin-top:2px">${esc(d.field)}：「${esc(d.db)}」→「${esc(d.file)}」</div>`)
      .join('');
    return `<tr>
      <td style="width:32px"><input type="checkbox" data-drift-index="${index}"
        aria-label="${esc('选择：' + it.title + '，' + it.path)}"></td>
      <td>
        <div style="font-weight:600">${esc(it.title)}</div>
        <div class="muted" style="font-size:11.5px;word-break:break-all">${esc(it.path)}</div>
        ${extra}
      </td>
      <td style="white-space:nowrap">${esc(first.field)}</td>
      <td class="muted">${esc(first.db) || '<i>（空）</i>'}</td>
      <td><b>${esc(first.file) || '<i>（空）</i>'}</b></td>
    </tr>`;
  }).join('');

  const body = items.length
    ? `<div style="overflow:auto;flex:1;border:1px solid var(--line);border-radius:8px">
         <table style="margin:0">
           <thead><tr><th><input type="checkbox" id="drift-select-all" aria-label="选择全部曲目"></th><th style="width:auto">曲目</th><th>字段</th><th>飞牛库里的值</th><th>文件里的值</th></tr></thead>
           <tbody>${rows}</tbody>
         </table>
       </div>`
    : `<div style="padding:28px;text-align:center;color:var(--fg2)">
         <div style="font-size:15px;margin-bottom:6px">未发现差异 🎉</div>
         <div class="muted">${data.full
            ? '在本次成功读取的标签与已有本地歌词中未发现差异；未完成的检查见上方提示。'
            : '默认检查比库记录更新的音频或歌词文件；若外部工具保留了修改时间，可点「全量检查」比对全部文件（约需几分钟）。'}</div>
       </div>`;

  const mask = document.createElement('div');
  mask.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:999;'
    + 'display:flex;align-items:center;justify-content:center;padding:24px';
  mask.innerHTML = `
    <div class="card" style="max-width:920px;width:100%;max-height:82vh;margin:0;display:flex;flex-direction:column;gap:12px">
      <div>
        <h2 style="margin:0 0 4px"><span class="icon">🔍</span> 元数据差异检测</h2>
        <div class="desc" style="margin:0">对比文件标签、已有内嵌及外置歌词与飞牛音乐库里的值。</div>
      </div>
      <div class="muted">${stats}${data.full ? ' · 全量模式' : ''}</div>
      ${warn}
      ${body}
      <div class="muted" style="line-height:1.6">
        飞牛的「扫描音乐库」不会重新解析已入库的文件，所以这些差异<b>点多少次扫描都不会消失</b>。
      </div>
      <div class="row" style="justify-content:flex-end">
        ${items.length ? '<button class="btn primary" id="drift-refresh" disabled>刷新选中曲目（0）</button>' : ''}
        ${data.full ? '' : '<button class="btn ghost" id="drift-full">全量检查</button>'}
        <button class="btn ghost" id="drift-close">关闭</button>
      </div>
    </div>`;
  const driftCloseBtn = mask.querySelector('#drift-close');
  const closeDrift = attachModalBehavior(mask, {
    label: '元数据差异检测',
    initialFocus: driftCloseBtn,
  });
  driftCloseBtn.onclick = closeDrift;

  const refreshBtn = mask.querySelector('#drift-refresh');
  if (refreshBtn) {
    const checks = [...mask.querySelectorAll('[data-drift-index]')];
    const selectAll = mask.querySelector('#drift-select-all');
    const selected = () => checks.filter(c => c.checked).map(c => items[Number(c.dataset.driftIndex)]);
    const updateSelection = () => {
      const count = selected().length;
      refreshBtn.disabled = !count;
      refreshBtn.textContent = `刷新选中曲目（${count}）`;
      selectAll.checked = count === checks.length;
      selectAll.indeterminate = count > 0 && count < checks.length;
    };
    checks.forEach(c => { c.onchange = updateSelection; });
    refreshBtn.addEventListener('metadata-refresh-idle', updateSelection);
    selectAll.onchange = () => { checks.forEach(c => { c.checked = selectAll.checked; }); updateSelection(); };
    refreshBtn.onclick = async () => {
      checks.forEach(c => { c.disabled = true; });
      selectAll.disabled = true;
      await refreshDriftedMetadata(selected(), refreshBtn);
      checks.forEach(c => { c.disabled = false; });
      selectAll.disabled = false;
    };
  }

  const fullBtn = mask.querySelector('#drift-full');
  if (fullBtn) {
    fullBtn.onclick = async () => {
      fullBtn.disabled = true;
      fullBtn.textContent = '全量检查中…（可能几分钟）';
      try {
        const r = await api('/api/patch-custom/music-artist-enhancer/metadata-drift?full=1');
        if (!r.ok) throw new Error(r.error || '检测失败');
        closeDrift();
        showMetadataDrift(r.data);
      } catch (err) {
        toast('全量检查失败：' + (err.message || err), 'err');
        fullBtn.disabled = false;
        fullBtn.textContent = '全量检查';
      }
    };
  }
}

/* ---------- 统一抽屉焦点与关闭管理 ---------- */
function setupDrawerModal(overlay, label, options = {}) {
  overlay.className = 'fn-drawer-scrim';
  return attachModalBehavior(overlay, { label, ...options });
}
