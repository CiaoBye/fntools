function openToolDialog(title, content) {
  const mask = document.createElement('div');
  mask.className = 'confirm-mask tool-mask';
  mask.innerHTML = `<div class="confirm-panel tool-panel"><header class="tool-head"><h3>${esc(title)}</h3><button type="button" class="btn btn-sm" data-tool-close>关闭</button></header>${content}</div>`;
  const closeButton = mask.querySelector('[data-tool-close]');
  closeButton.onclick = attachModalBehavior(mask, {
    label: title, canClose: () => mask.dataset.writing !== 'true',
    initialFocus: closeButton, fallbackFocusSelector: 'nav [aria-current="page"]',
  });
  return mask;
}

function setToolWriting(dialog, writing) {
  dialog.dataset.writing = String(writing);
  dialog.querySelector('[data-tool-close]').disabled = writing;
}

function showBackupPreview(id) {
  const base = '/api/backups/' + encodeURIComponent(id);
  const labels = { restore: '还原', remove: '删除', skip: '跳过', error: '错误', unchanged: '无需改动' };
  const dialog = openToolDialog('回滚预演', `
    <div class="tool-content" tabindex="0" data-results></div>
    <div role="status" aria-live="polite" data-status></div>
    <div class="tool-footer">
      <label class="hidden check-label" data-force-wrap><input type="checkbox" data-force><span>强制回滚（跳过校验并覆盖）</span></label>
      <button type="button" class="btn danger" data-commit disabled>执行回滚</button>
    </div>`);
  const results = dialog.querySelector('[data-results]'), status = dialog.querySelector('[data-status]');
  const commit = dialog.querySelector('[data-commit]'), forceWrap = dialog.querySelector('[data-force-wrap]'), forceInput = dialog.querySelector('[data-force]');
  let baseCanRun = false;
  const syncCommitState = () => { commit.disabled = !(baseCanRun || forceInput.checked); };
  forceInput.onchange = syncCommitState;
  (async () => {
    commit.disabled = true; forceWrap.classList.add('hidden'); forceInput.checked = false;
    status.textContent = '正在校验恢复点…';
    const plan = await api(base + '/preview');
    if (!dialog.isConnected) return;
    const items = plan.items || [];
    results.innerHTML = items.length
      ? `<ul class="tool-results">${items.map(item => `<li><strong>${esc(labels[item.action] || item.action)}</strong> ${esc(item.path)}${item.reason ? '<div class="muted">' + esc(item.reason) + '</div>' : ''}</li>`).join('')}</ul>`
      : '<p>此恢复点没有待处理文件。</p>';
    const mutations = items.filter(i => i.action === 'restore' || i.action === 'remove').length;
    const hasBlocked = items.some(i => i.action === 'skip' || i.action === 'error');
    const canFinalize = plan.ok && plan.phase !== 'reverted';
    baseCanRun = Boolean(mutations || canFinalize);
    if (plan.phase !== 'reverted' && (hasBlocked || !plan.ok)) forceWrap.classList.remove('hidden');
    syncCommitState();
    commit.textContent = mutations ? '执行回滚' : (hasBlocked ? '强制回滚' : '完成回滚');
    status.textContent = mutations ? `预计修改 ${mutations} 项。执行时会重新校验当前文件与备份内容。`
      : canFinalize ? '文件无需改动，可以完成回滚记录。' : '部分文件发生变更或缺失；如需强行恢复，可勾选「强制回滚」。';
  })().catch(err => { status.textContent = '预演失败：' + err.message; });
  commit.onclick = async () => {
    commit.disabled = true; setToolWriting(dialog, true); results.focus(); status.textContent = '正在回滚…';
    try {
      const r = await api(base + '/rollback', { method: 'POST', body: { force: forceInput.checked } });
      const skipped = r.skipped || [], errors = r.errors || [], issues = [...skipped, ...errors];
      status.textContent = `已还原 ${r.restored?.length || 0} 项 · 已删除 ${r.removed?.length || 0} 项 · 跳过 ${skipped.length} 项 · 失败 ${errors.length} 项`;
      results.innerHTML = issues.length ? `<ul class="tool-results">${issues.map(item => `<li>${esc(item.path || '')}<div class="muted">${esc(item.reason || item.error || '')}</div></li>`).join('')}</ul>` : '';
      if (issues.length) { baseCanRun = false; forceWrap.classList.remove('hidden'); syncCommitState(); }
      await Promise.allSettled([loadBackups(), loadPatches()]);
    } catch (err) {
      status.textContent = '回滚失败：' + err.message; syncCommitState();
    } finally {
      setToolWriting(dialog, false);
      if (!dialog.contains(document.activeElement)) dialog.querySelector('[data-tool-close]').focus();
    }
  };
}

const POSTER_EXCEPTION_LABELS = {
  unmatched: '未匹配', ambiguous: '匹配冲突', outside_library: '库未参与同步', strm: 'STRM 条目',
  duplicate: '重复条目', no_image: '缺少来源图片', sync_failed: '同步失败', season_failed: '季海报同步失败', scan_failed: '扫描失败',
};

function showPosterExceptions() {
  const base = '/api/patch-custom/emby-poster-sync';
  const dialog = openToolDialog('海报同步异常清单', `
    <div class="tool-filters">
      <label class="f"><span>媒体库</span><select data-library aria-label="媒体库"><option value="">全部媒体库</option></select></label>
      <label class="f"><span>原因</span><select data-reason aria-label="原因"><option value="">全部原因</option>${Object.entries(POSTER_EXCEPTION_LABELS).map(([v, l]) => `<option value="${v}">${l}</option>`).join('')}</select></label>
      <button type="button" class="btn btn-sm" data-refresh>重新检查</button>
    </div>
    <div class="tool-content" tabindex="0" data-results></div>
    <div role="status" aria-live="polite" data-status></div>
    <div class="tool-footer"><span class="muted" data-page></span><button type="button" class="btn btn-sm" data-prev disabled>上一页</button><button type="button" class="btn btn-sm" data-next disabled>下一页</button></div>`);
  const library = dialog.querySelector('[data-library]'), reason = dialog.querySelector('[data-reason]');
  const status = dialog.querySelector('[data-status]'), results = dialog.querySelector('[data-results]');
  const prev = dialog.querySelector('[data-prev]'), next = dialog.querySelector('[data-next]'), refresh = dialog.querySelector('[data-refresh]');
  let page = 1, pages = 1, total = 0, sequence = 0, rows = [];
  async function load(wanted, fresh = false) {
    const seq = ++sequence;
    library.disabled = reason.disabled = prev.disabled = next.disabled = refresh.disabled = true;
    results.setAttribute('aria-busy', 'true');
    results.querySelectorAll('button').forEach(b => { b.disabled = true; });
    status.textContent = fresh ? '正在检查媒体库…' : '正在加载…';
    try {
      const r = await api(base + '/exceptions', { method: 'POST', body: { library: library.value, reason: reason.value, refresh: fresh, page: wanted, page_size: 25 } });
      if (seq !== sequence || !dialog.isConnected) return;
      if (!r.ok) throw new Error(r.error || r.message || '检查失败');
      rows = r.rows || []; page = r.page; total = r.total; pages = Math.max(1, Math.ceil(total / r.page_size));
      const selected = library.value;
      library.replaceChildren(new Option('全部媒体库', ''), ...(r.libraries || []).map(name => new Option(name, name)));
      if ([...library.options].some(o => o.value === selected)) library.value = selected;
      results.innerHTML = rows.length
        ? `<ul class="tool-results">${rows.map((row, i) => `<li><strong>${esc(row.name || row.id || '媒体库扫描')}</strong> · ${esc(POSTER_EXCEPTION_LABELS[row.reason] || row.reason)}<div class="muted">${esc([row.library, row.target ? '目标：' + row.target : '', row.detail].filter(Boolean).join(' · '))}</div>${row.retryable ? `<button type="button" class="btn btn-sm" data-retry="${i}" aria-label="重试同步 ${esc(row.name)}">重试同步</button>` : ''}</li>`).join('')}</ul>`
        : '<p>当前筛选下没有异常。</p>';
      dialog.querySelector('[data-page]').textContent = `第 ${page} / ${pages} 页 · ${total} 项`;
      status.textContent = r.warning ? '本次检查未完成：' + r.warning : `已检查 ${r.checked || 0} 个条目${r.scanned_at ? ' · ' + r.scanned_at : ''}`;
    } catch (err) {
      if (seq !== sequence || !dialog.isConnected) return;
      results.textContent = ''; dialog.querySelector('[data-page]').textContent = '';
      status.textContent = '检查失败：' + err.message; page = pages = 1;
    } finally {
      if (seq === sequence && dialog.isConnected) {
        results.removeAttribute('aria-busy'); library.disabled = reason.disabled = refresh.disabled = false;
        prev.disabled = page <= 1; next.disabled = page >= pages;
      }
    }
  }
  library.onchange = reason.onchange = () => load(1);
  refresh.onclick = () => load(1, true); prev.onclick = () => load(page - 1); next.onclick = () => load(page + 1);
  results.onclick = async (event) => {
    const button = event.target.closest('[data-retry]');
    if (!button || dialog.dataset.writing === 'true') return;
    const row = rows[Number(button.dataset.retry)];
    if (!row?.retryable) return;
    if (!await askConfirm({ title: '重试海报同步', desc: `将按 Emby 当前图片重试「${row.name}」${row.target ? ' → ' + row.target : ''}。`, confirmText: '重试同步' }) || !dialog.isConnected) return;
    setToolWriting(dialog, true); results.focus();
    dialog.querySelectorAll('button, select').forEach(c => { c.disabled = true; });
    status.textContent = '正在重试同步…';
    try {
      const r = await api(base + '/retry-exception', { method: 'POST', body: { id: row.id, target_guid: row.target_guid } });
      if (!r.ok) throw new Error(r.errors?.[0] || r.message || r.error || '重试未完成');
      await load(page); status.textContent = r.message || '已重试同步。';
      await loadPatches().catch(() => {});
    } catch (err) { status.textContent = '重试失败：' + err.message; }
    finally {
      setToolWriting(dialog, false); library.disabled = reason.disabled = refresh.disabled = false;
      prev.disabled = page <= 1; next.disabled = page >= pages;
      results.querySelectorAll('button').forEach(c => { c.disabled = false; });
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
  const results = dialog.querySelector('[data-results]'), status = dialog.querySelector('[data-status]'), more = dialog.querySelector('[data-more]');
  let cursor = 0, checked = 0, candidates = 0, issues = 0;
  const allEntries = [];
  async function load() {
    more.disabled = true; results.setAttribute('aria-busy', 'true'); status.textContent = '正在检查曲目…';
    try {
      const r = await api('/api/patch-custom/music-artist-enhancer/lyrics-import-candidates', { method: 'POST', body: { cursor, limit: 100 } });
      if (!dialog.isConnected) return;
      if (!r.ok) throw new Error(r.error || r.message || '检查失败');
      cursor = r.next_cursor ?? null;
      const items = (r.items || []).map(x => ({ ...x, _kind: 'candidate' })), warnings = (r.issues || []).map(x => ({ ...x, _kind: 'issue' }));
      checked += r.checked || 0; candidates += items.length; issues += warnings.length;
      allEntries.push(...items, ...warnings);
      results.innerHTML = allEntries.length
        ? `<ul class="tool-results">${allEntries.map(item => `<li><strong>${esc(item.title || '未命名曲目')}</strong> <span class="badge ${item._kind === 'candidate' ? 'ok' : 'warn'}">${item._kind === 'candidate' ? '待补录' : '需处理'}</span><div class="muted">${esc(item.audio_path)}</div><div>${esc(item.lyric_path || item.reason)}</div></li>`).join('')}</ul>`
        : '<p>没有待补录或需处理的曲目。</p>';
      status.textContent = `累计检查 ${checked} 首 · 待补录 ${candidates} 首 · 需处理 ${issues} 首${cursor === null ? ' · 检查完成' : ''}`;
      if (cursor === null) more.textContent = '已全部检查';
    } catch (err) { status.textContent = '检查失败：' + err.message; more.textContent = '重试检查'; }
    finally { results.removeAttribute('aria-busy'); more.disabled = cursor === null; }
  }
  more.onclick = () => { more.textContent = '检查下一批'; load(); };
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
  const form = dialog.querySelector('[data-nfo-form]'), preview = form.querySelector('[data-nfo-preview]');
  const submit = form.querySelector('button[type="submit"]'), error = form.querySelector('[data-error]'), encoder = new TextEncoder();
  function prepare() {
    const data = new FormData(form), filename = data.get('filename').trim(), title = data.get('title').trim(), ext = filename.lastIndexOf('.');
    if (filename) {
      if (/[<>:"/\\|?*\x00-\x1f]/.test(filename)) { error.textContent = '文件名不能包含路径分隔符或特殊字符（<>:"/\\|?*）。'; return { nfo: null, msg: '请修正文件名中的非法字符。' }; }
      if (ext <= 0 || ext === filename.length - 1) { error.textContent = '请输入带扩展名的视频文件名。'; return { nfo: null, msg: '请先输入带扩展名的视频文件名。' }; }
      if (encoder.encode(filename.slice(0, ext) + '.nfo').length > 255) { error.textContent = '生成的 .nfo 文件名超过 255 字节限制，请缩短文件名。'; return { nfo: null, msg: '文件名过长，请缩短后重试。' }; }
    }
    if (!form.elements.date.validity.valid) { error.textContent = '请输入有效的日期。'; return { nfo: null, msg: '日期格式无效。' }; }
    if (!filename || !title) return { nfo: null, msg: '请先填写视频文件名和标题。' };
    const xml = [['title', title], ['premiered', data.get('date')], ['plot', data.get('plot').trim()]].filter(([, v]) => v)
      .map(([tag, v]) => `  <${tag}>${esc(v.replace(/[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\u{10000}-\u{10ffff}]/gu, ''))}</${tag}>`).join('\n');
    return { nfo: { filename: filename.slice(0, ext) + '.nfo', xml: `<?xml version="1.0" encoding="UTF-8"?>\n<movie>\n${xml}\n</movie>\n` }, msg: '' };
  }
  form.oninput = () => {
    error.textContent = '';
    const res = prepare(), nfo = res.nfo;
    preview.textContent = nfo?.xml || res.msg || '请先填写视频文件名和标题。';
    submit.disabled = !nfo; submit.textContent = nfo ? '下载 ' + nfo.filename : '下载 NFO';
  };
  form.onsubmit = (event) => {
    event.preventDefault();
    const { nfo } = prepare();
    if (!nfo) return;
    const link = Object.assign(document.createElement('a'), { href: URL.createObjectURL(new Blob([nfo.xml], { type: 'application/xml;charset=utf-8' })), download: nfo.filename });
    form.appendChild(link); link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    link.remove(); toast('已生成并下载 ' + nfo.filename, 'ok');
  };
  form.oninput();
}

function showDiagnose(r) {
  const cls = (r.match_rate ?? 0) >= 80 ? 'ok' : 'warn';
  const rows = (list) => (list || []).map(x => `<div class="muted">· ${esc(x.name)}${x.target ? ' → ' + esc(x.target) : ''}${x.reason && x.reason !== '飞牛影视中未找到对应条目' ? '：' + esc(x.reason) : ''}</div>`).join('');
  openToolDialog('匹配诊断结果', `<div class="tool-content" tabindex="0">
    <p><span class="badge ${cls}">匹配率 ${esc(r.match_rate ?? 0)}%</span> 取样 ${esc(r.emby?.sampled ?? 0)} / Emby 共 ${esc(r.emby?.items_total ?? 0)} 条 · 影视 ${esc(r.media?.entries ?? 0)} 条</p>
    <p>匹配 <b>${esc(r.matched ?? 0)}</b> 条（其中 ${esc(r.matched_with_poster ?? 0)} 条有海报），未匹配 <b>${esc(r.unmatched ?? 0)}</b> 条</p>
    ${r.libraries ? `<p class="muted">参与同步的媒体库：${esc((r.libraries.shared || []).join('、') || '无')}${(r.libraries.emby_only || []).length ? '<br>跳过 Emby 独有媒体库：' + esc(r.libraries.emby_only.join('、')) : ''}</p>` : '<p class="muted">未能对应两边媒体库目录，按全部 Emby 条目匹配</p>'}
    ${r.samples?.matched?.length ? '<p><b>匹配示例</b></p>' + rows(r.samples.matched) : ''}
    ${r.samples?.unmatched?.length ? '<p><b>未匹配示例</b></p>' + rows(r.samples.unmatched) : ''}
    <p class="muted">${esc(r.hint || '')}</p></div>`);
}

function readMusicToken() {
  const m = document.cookie.match(/(?:^|;\s*)music-token=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : '';
}

async function refreshDriftedMetadata(items, btn) {
  const guids = items.map(i => i.guid).filter(Boolean);
  if (!guids.length) return;
  if (!await askConfirm({
    title: '刷新元数据', desc: `重新读取选中的 ${guids.length} 个曲目的标签和本地歌词。`,
    list: ['更新标题 / 专辑 / 艺术家 / 风格 / 年份，以及已有的内嵌和同名外置歌词', '收藏、播放历史、自建歌单都不受影响（曲目记录本身不变）', '保留封面、歌词选择和时间偏移；在线和手动关联歌词不改动'],
    note: '仅更新已有歌词；新增、移除或有歧义的歌词保留原值并提示。库中没有的艺术家或风格会列出。', confirmText: '开始刷新',
  })) return;
  const token = readMusicToken();
  if (!token) { toast('没读到飞牛音乐的登录令牌 —— 请先在浏览器里打开并登录一次飞牛音乐，再回来刷新', 'err'); return; }
  const label = btn.textContent; btn.disabled = true; btn.textContent = '刷新中…';
  try {
    const r = await api('/api/patch-custom/music-artist-enhancer/refresh-metadata', { method: 'POST', body: { guids, token } });
    const d = r.data || {};
    if (!r.ok) throw new Error(r.error || d.error || '刷新失败');
    const missed = (d.missing_names || []).length ? `；库中还没有：${d.missing_names.slice(0, 6).join('、')}${d.missing_names.length > 6 ? ' 等' : ''}` : '';
    const problems = [...(d.failed || []).map(i => `${i.title || i.guid}：${i.error}`), ...(d.lyric_issues || []).map(i => `${i.title || i.guid}：${(i.errors || []).join('；')}`)];
    const summary = `基本标签已刷新 ${d.metadata_refreshed ?? d.refreshed ?? 0} / ${d.requested || 0} 个曲目，已更新 ${d.lyrics_updated || 0} 份歌词`;
    toast(summary + missed, problems.length ? 'err' : 'ok');
    const panel = btn.closest('.drift-panel');
    panel.querySelector('[data-metadata-result]')?.remove();
    const result = mkEl('div', 'metadata-result');
    result.dataset.metadataResult = ''; result.setAttribute('role', 'status');
    result.innerHTML = `<div>${esc(summary + missed)}</div>${problems.length ? `<details open><summary>有 ${esc(problems.length)} 个曲目未完整刷新</summary>${problems.map(p => `<div class="warn-text">${esc(p)}</div>`).join('')}</details>` : ''}${(d.metadata_refreshed ?? d.refreshed ?? 0) ? `<div class="muted">${d.lyrics_updated ? '刷新飞牛音乐页面并重新打开歌曲，可载入更新后的信息和歌词。' : '刷新飞牛音乐页面，可载入已更新的基本标签。'}</div>` : ''}`;
    panel.insertBefore(result, btn.parentElement);
    if (d.failed?.length) console.warn('[FnTools] 刷新失败的曲目：', d.failed);
    btn.textContent = problems.length ? '部分刷新完成' : '刷新完成';
    setTimeout(() => { btn.disabled = false; btn.textContent = label; btn.dispatchEvent(new Event('metadata-refresh-idle')); }, 2500);
  } catch (err) { toast('刷新失败：' + (err.message || err), 'err'); btn.disabled = false; btn.textContent = label; }
}

function showMetadataDrift(data) {
  const items = data.items || [], unreadable = data.unreadable || 0, lyricIssues = data.lyric_issues || [];
  const stats = `检查 ${esc(data.checked)} 个文件（另有 ${esc(data.skipped)} 个未参与检查），发现 <b>${esc(data.drifted)}</b> 个与库中不一致 · 耗时 ${esc((Number(data.elapsed_ms || 0) / 1000).toFixed(1))}s`;
  const lyricWarn = data.lyrics_available === false ? '<div class="muted">未找到歌词存储，本次仅检查基本标签。</div>'
    : (lyricIssues.length ? `<details open><summary>有 ${esc(lyricIssues.length)} 项歌词未完成检查</summary>${lyricIssues.map(i => `<div class="muted">${esc(i.title || i.guid)}：${esc(i.error)}</div>`).join('')}</details>` : '');
  const warn = (unreadable ? `<div class="drift-warn">有 <b>${esc(unreadable)}</b> 个文件读不出内嵌标签（格式不支持 / 权限不足 / 文件损坏），它们<b>未参与比对</b>，所以「未发现差异」不代表这些文件没问题。</div>` : '') + lyricWarn;
  const rows = items.map((it, idx) => {
    const first = it.diffs[0];
    const extra = it.diffs.slice(1).map(d => `<div class="muted drift-diff">${esc(d.field)}：「${esc(d.db)}」→「${esc(d.file)}」</div>`).join('');
    return `<tr><td class="drift-check"><input type="checkbox" data-drift-index="${idx}" aria-label="${esc('选择：' + it.title + '，' + it.path)}"></td><td><div class="drift-title">${esc(it.title)}</div><div class="muted drift-path">${esc(it.path)}</div>${extra}</td><td class="nowrap">${esc(first.field)}</td><td class="muted">${esc(first.db) || '<i>（空）</i>'}</td><td><b>${esc(first.file) || '<i>（空）</i>'}</b></td></tr>`;
  }).join('');
  const body = items.length
    ? `<div class="drift-table"><table><thead><tr><th><input type="checkbox" id="drift-select-all" aria-label="选择全部曲目"></th><th>曲目</th><th>字段</th><th>飞牛库里的值</th><th>文件里的值</th></tr></thead><tbody>${rows}</tbody></table></div>`
    : `<div class="empty-state"><b>未发现差异</b><div class="muted">${data.full ? '在本次成功读取的标签与已有本地歌词中未发现差异；未完成的检查见上方提示。' : '默认检查比库记录更新的音频或歌词文件；若外部工具保留了修改时间，可点「全量检查」比对全部文件（约需几分钟）。'}</div></div>`;
  const mask = mkEl('div', 'confirm-mask');
  mask.innerHTML = `<div class="confirm-panel drift-panel"><div><h3>元数据差异检测</h3><div class="desc">对比文件标签、已有内嵌及外置歌词与飞牛音乐库里的值。</div></div><div class="muted">${stats}${data.full ? ' · 全量模式' : ''}</div>${warn}${body}<div class="muted drift-note">飞牛的「扫描音乐库」不会重新解析已入库的文件，所以这些差异<b>点多少次扫描都不会消失</b>。</div><div class="row drift-actions">${items.length ? '<button class="btn primary" id="drift-refresh" disabled>刷新选中曲目（0）</button>' : ''}${data.full ? '' : '<button class="btn ghost" id="drift-full">全量检查</button>'}<button class="btn ghost" id="drift-close">关闭</button></div></div>`;
  const driftCloseBtn = mask.querySelector('#drift-close');
  const closeDrift = attachModalBehavior(mask, { label: '元数据差异检测', canClose: () => mask.dataset.writing !== 'true', initialFocus: driftCloseBtn });
  driftCloseBtn.onclick = closeDrift;
  const refreshBtn = mask.querySelector('#drift-refresh');
  const fullBtn = mask.querySelector('#drift-full');
  if (refreshBtn) {
    const checks = [...mask.querySelectorAll('[data-drift-index]')], selectAll = mask.querySelector('#drift-select-all');
    const selected = () => checks.filter(c => c.checked).map(c => items[Number(c.dataset.driftIndex)]);
    const updateSelection = () => {
      const count = selected().length;
      refreshBtn.disabled = !count; refreshBtn.textContent = `刷新选中曲目（${count}）`;
      selectAll.checked = count === checks.length; selectAll.indeterminate = count > 0 && count < checks.length;
    };
    checks.forEach(c => { c.onchange = updateSelection; });
    refreshBtn.addEventListener('metadata-refresh-idle', updateSelection);
    selectAll.onchange = () => { checks.forEach(c => { c.checked = selectAll.checked; }); updateSelection(); };
    refreshBtn.onclick = async () => {
      mask.dataset.writing = 'true'; driftCloseBtn.disabled = true; if (fullBtn) fullBtn.disabled = true;
      checks.forEach(c => { c.disabled = true; }); selectAll.disabled = true;
      try { await refreshDriftedMetadata(selected(), refreshBtn); }
      finally { mask.dataset.writing = 'false'; driftCloseBtn.disabled = false; if (fullBtn) fullBtn.disabled = false; checks.forEach(c => { c.disabled = false; }); selectAll.disabled = false; }
    };
  }
  if (fullBtn) fullBtn.onclick = async () => {
    fullBtn.disabled = true; fullBtn.textContent = '全量检查中…（可能几分钟）';
    try {
      const r = await api('/api/patch-custom/music-artist-enhancer/metadata-drift?full=1');
      if (!r.ok) throw new Error(r.error || '检测失败');
      if (!mask.isConnected) return;
      closeDrift(); showMetadataDrift(r.data);
    } catch (err) { if (!mask.isConnected) return; toast('全量检查失败：' + (err.message || err), 'err'); fullBtn.disabled = false; fullBtn.textContent = '全量检查'; }
  };
}

function showAlbumMaintenance() {
  const base = '/api/patch-custom/music-metadata-sync/album-maintenance';
  const dialog = openToolDialog('整理重复专辑与历史日期', `
    <p class="muted">合并因年份/日期格式不同分裂出的同名专辑、清理 0 曲目空专辑，并可选回填历史空日期专辑；全程不改曲目 ID，播放历史、收藏与歌单 100% 保留。</p>
    <div class="tool-content" tabindex="0" data-results></div>
    <div role="status" aria-live="polite" data-status></div>
    <div class="tool-footer">
      <label class="hidden check-label" data-backfill-wrap><input type="checkbox" data-backfill><span>同时回填历史空日期专辑（防后续改单曲分裂）</span></label>
      <button type="button" class="btn btn-sm" data-rescan>重新检测</button>
      <button type="button" class="btn primary" data-commit disabled>开始整理</button>
    </div>`);
  const results = dialog.querySelector('[data-results]'), status = dialog.querySelector('[data-status]');
  const backfillWrap = dialog.querySelector('[data-backfill-wrap]'), backfillChk = dialog.querySelector('[data-backfill]');
  const rescanBtn = dialog.querySelector('[data-rescan]'), commitBtn = dialog.querySelector('[data-commit]');
  let planData = null, planSeq = 0;
  const syncCommit = () => {
    if (dialog.dataset.writing === 'true') { commitBtn.disabled = true; return; }
    const s = planData?.summary || {};
    const hasWork = (s.duplicate_groups || 0) > 0 || (s.zombies || 0) > 0 || (backfillChk.checked && (s.backfill_albums || 0) > 0);
    commitBtn.disabled = !hasWork;
  };
  backfillChk.onchange = syncCommit;
  function renderPlan(d, scanningDates = false) {
    planData = d || {};
    const s = planData.summary || {}, dups = planData.duplicate_groups || [], zombies = planData.zombies || [], bfs = planData.backfill_items || [], confs = planData.backfill_conflicts || [];
    const blocks = [];
    if (planData.warnings?.length) blocks.push(`<div class="drift-warn">${planData.warnings.map(esc).join('<br>')}</div>`);
    if (dups.length) {
      blocks.push(`<p><b>同名分裂专辑（${dups.length} 组，将合并移除 ${s.drop_albums || 0} 张，迁移 ${s.moved_tracks || 0} 首曲目）</b></p><ul class="tool-results">${dups.slice(0, 30).map(g => `<li><strong>${esc(g.name)}</strong>${g.artist_names?.length ? ' · ' + esc(g.artist_names.join(' / ')) : ''}<div class="muted">保留 #${g.keep.id}（${esc(g.keep.release_date || '无日期')}，${g.keep.active_tracks} 首）← 合并 ${g.drops.map(d => `#${d.id}(${esc(d.release_date || '无日期')}/${d.active_tracks}首)`).join('、')}${g.target_release_date ? ' → 统一日期 ' + esc(g.target_release_date) : ''}</div></li>`).join('')}</ul>`);
    }
    if (zombies.length) {
      blocks.push(`<p><b>0 曲目空专辑（${zombies.length} 张）</b></p><div class="muted">${zombies.slice(0, 20).map(z => esc(z.name || `#${z.id}`)).join('、')}${zombies.length > 20 ? ` 等共 ${zombies.length} 张` : ''}</div>`);
    }
    if (scanningDates && (s.null_date_albums || 0) > 0) {
      blocks.push(`<p class="muted">正在扫描 ${s.null_date_albums} 张空日期历史专辑的音频标签…</p>`);
    } else if (bfs.length) {
      backfillWrap.classList.remove('hidden');
      blocks.push(`<p><b>可回填日期的历史旧专辑（${bfs.length} 张）</b></p><div class="muted">${bfs.slice(0, 12).map(b => `${esc(b.name)} → ${esc(b.release_date)}`).join('；')}${bfs.length > 12 ? ` ……共 ${bfs.length} 张` : ''}</div>`);
    }
    if (confs.length) {
      blocks.push(`<details><summary class="muted">跳过 ${confs.length} 张曲目日期不一致的专辑</summary><ul class="tool-results">${confs.slice(0, 20).map(c => `<li>${esc(c.name)}<div class="muted">${esc(c.reason)}</div></li>`).join('')}</ul></details>`);
    }
    results.innerHTML = blocks.join('') || '<p>曲库专辑状态干净，没有发现重复同名专辑、空专辑或可回填的历史日期。</p>';
    const dateTail = scanningDates ? ` · 正在检查 ${s.null_date_albums || 0} 张老专辑日期…` : ` · 可回填日期 ${bfs.length} 张`;
    status.textContent = `共检查 ${s.total_albums || 0} 张专辑 · 分裂 ${dups.length} 组 · 空专辑 ${zombies.length} 张${dateTail}`;
    syncCommit();
  }
  async function loadPlan() {
    const seq = ++planSeq;
    commitBtn.disabled = true; rescanBtn.disabled = true; backfillWrap.classList.add('hidden'); backfillChk.checked = false;
    status.textContent = '正在检测重复专辑与空专辑…'; results.innerHTML = '';
    try {
      const fast = await api(base + '/plan?include_backfill=0');
      if (seq !== planSeq || !dialog.isConnected) return;
      if (!fast.ok) throw new Error(fast.error || '扫描失败');
      const needDates = (fast.data?.summary?.null_date_albums || 0) > 0;
      renderPlan(fast.data, needDates);
      if (needDates) {
        const full = await api(base + '/plan?include_backfill=1');
        if (seq !== planSeq || !dialog.isConnected) return;
        if (full.ok) renderPlan(full.data, false);
        else status.textContent += '；老专辑日期扫描失败：' + (full.error || '未知原因');
      }
    } catch (err) {
      if (seq === planSeq && dialog.isConnected) status.textContent = '扫描失败：' + err.message;
    } finally {
      if (seq === planSeq && dialog.isConnected) rescanBtn.disabled = false;
    }
  }
  rescanBtn.onclick = loadPlan;
  commitBtn.onclick = async () => {
    const s = planData?.summary || {}, doBackfill = backfillChk.checked && (s.backfill_albums || 0) > 0;
    const desc = [s.duplicate_groups ? `合并 ${s.duplicate_groups} 组重复专辑` : '', s.zombies ? `清理 ${s.zombies} 张空专辑` : '', doBackfill ? `回填 ${s.backfill_albums} 张历史专辑发行日期` : ''].filter(Boolean).join('，');
    if (!await askConfirm({ title: '确认整理专辑', desc: `将执行：${desc}。`, note: '只调整专辑归属与发行日期，不改动曲目 ID，播放历史、收藏、歌单和歌词偏好全部保留。', confirmText: '开始整理' }) || !dialog.isConnected) return;
    planSeq++;
    commitBtn.disabled = true; rescanBtn.disabled = true; setToolWriting(dialog, true); status.textContent = '正在整理专辑并重建搜索索引…';
    try {
      const r = await api(base + '/apply', { method: 'POST', body: { token: readMusicToken(), merge_duplicates: true, clean_zombies: true, backfill_dates: doBackfill } });
      if (!r.ok) throw new Error(r.error || r.data?.error || '整理失败');
      const d = r.data || {};
      const msg = (d.message || '整理完成') + (d.index_rebuilt ? '，已重建飞牛搜索索引' : '');
      toast(msg, 'ok');
      await loadPlan();
      status.textContent = msg + (d.warnings?.length ? '；' + d.warnings.join('；') : '');
      await loadPatches().catch(() => {});
    } catch (err) {
      status.textContent = '整理失败：' + err.message; toast('整理专辑失败：' + err.message, 'err');
    } finally {
      setToolWriting(dialog, false); rescanBtn.disabled = false; if (dialog.isConnected) syncCommit();
    }
  };
  loadPlan();
}

function showComboArtistPreview() {
  const d = openToolDialog('合体专辑艺术家归并预览', '<div class="tool-filters"><button type="button" class="btn btn-sm" data-refresh>重新检查</button></div><div class="tool-content" tabindex="0" data-results></div><div role="status" aria-live="polite" data-status></div>');
  const results = d.querySelector('[data-results]'), status = d.querySelector('[data-status]'), refresh = d.querySelector('[data-refresh]');
  let seq = 0;
  const load = async () => {
    const id = ++seq; refresh.disabled = true; status.textContent = '正在扫描合体专辑艺术家…'; results.textContent = '';
    try {
      const r = await api('/api/patch-custom/music-artist-align/combo-preview'), items = r.items || [];
      if (id !== seq || !d.isConnected) return;
      if (!r.ok) throw new Error(r.error || '预览失败');
      results.innerHTML = items.length ? `<ul class="tool-results">${items.map(it => `<li><strong>${esc(it.name)}</strong> → <strong>${esc(it.target_name)}</strong><div class="muted">涉及 ${esc(it.album_count || 0)} 张专辑</div></li>`).join('')}</ul>` : '<p>当前曲库没有符合安全归并条件的合体专辑艺术家。</p>';
      status.textContent = (items.length ? `共命中 ${items.length} 位合体歌手` : '无需归并') + (r.enabled ? ' · 已开启合体归并（净化时生效，关闭总开关可按记录还原）' : ' · 当前未开启合体归并（仅预览），如需生效请在设置中开启并保存');
    } catch (err) { if (id === seq && d.isConnected) status.textContent = '预览失败：' + err.message; } finally { if (id === seq && d.isConnected) refresh.disabled = false; }
  };
  refresh.onclick = load; load();
}

function setupDrawerModal(overlay, label, options = {}) {
  overlay.className = 'fn-drawer-scrim';
  return attachModalBehavior(overlay, { label, ...options });
}
