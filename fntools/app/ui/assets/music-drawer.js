/* ---------- 飞牛音乐歌手封面管理弹窗 ---------- */
/* 飞牛音乐与 fnOS 网页同端口（http 5666 / https 5667），面板独立运行在 18080。
   歌手头像、「打开飞牛音乐」都必须指向音乐服务的绝对地址 —— 相对路径
   /music/api/v1/static/cover 落在面板端口上只会 404。端口由后端 /artists 返回
   （music_web），拿不到时用默认值；面板被反代到其它端口时沿用当前地址。 */
let MUSIC_WEB = null;
function musicWebOrigin() {
  const web = MUSIC_WEB || {};
  const panelPort = String(web.panel_port || 18080);
  if (location.port !== panelPort) return location.origin;
  const port = location.protocol === 'https:' ? (web.https_port || 5667) : (web.http_port || 5666);
  return `${location.protocol}//${location.hostname}:${port}`;
}
function musicArtistCoverUrl(guid) {
  const path = (MUSIC_WEB && MUSIC_WEB.cover_path) || '/music/api/v1/static/cover';
  return `${musicWebOrigin()}${path}?coverId=artist_${encodeURIComponent(String(guid))}`;
}

async function showMusicManageModal() {
  const overlay = document.createElement('div');
  // 用 data 属性标记遮罩：cssText 赋值后浏览器会把内联样式序列化成
  // "position: fixed"（带空格），早先按无空格子串写的属性选择器永远匹配不到，
  // 导致 ✕ 按钮 closest() 返回 null、抛错且弹窗关不掉。
  overlay.dataset.fnModal = 'music-manage';

  overlay.innerHTML = `
    <div class="card fn-drawer">
      <div style="display:flex;justify-content:space-between;align-items:center;padding:16px 20px;border-bottom:1px solid var(--border);background:var(--bg-card)">
        <h2 style="margin:0;font-size:16px;display:flex;align-items:center;gap:8px">
          <span>🎵</span> 飞牛音乐歌手封面管理
        </h2>
        <button class="btn btn-sm ghost" id="music-modal-close" type="button" aria-label="关闭歌手管理" style="padding:4px 8px;font-size:18px">✕</button>
      </div>

      <div class="fn-split" style="display:grid;grid-template-columns:300px 1fr;flex:1;overflow:hidden">
        <!-- 左侧：歌手列表与快速过滤 -->
        <div style="border-right:1px solid var(--border);display:flex;flex-direction:column;background:var(--bg)">
          <div style="padding:12px;border-bottom:1px solid var(--border)">
            <input type="text" id="music-modal-search" placeholder="🔍 搜索歌手..." style="width:100%;box-sizing:border-box;padding:7px 10px;background:var(--bg-card);border:1px solid var(--border);border-radius:6px;color:var(--fg);font-size:13px">
          </div>
          <div id="music-modal-artist-list" style="flex:1;overflow-y:auto;padding:6px">
            <div style="text-align:center;padding:20px;color:var(--text-dim)">加载歌手中...</div>
          </div>
        </div>

        <!-- 右侧：详情与在线/本地选图 -->
        <div id="music-modal-detail" style="display:flex;flex-direction:column;overflow-y:auto;padding:20px;gap:16px;background:var(--bg-card)">
          <div style="text-align:center;padding:60px 20px;color:var(--text-dim)">请在左侧点击选择一位歌手</div>
        </div>
      </div>
    </div>
  `;
  let autoSearchTimer = null;
  const rawCloseModal = setupDrawerModal(overlay, '飞牛音乐歌手封面管理');
  const closeModal = () => {
    clearTimeout(autoSearchTimer);
    rawCloseModal();
  };
  overlay.onclick = (e) => { if (e.target === overlay) closeModal(); };
  overlay.querySelector('#music-modal-close').onclick = closeModal;
  overlay.querySelector('#music-modal-search').focus();

  let res;
  try {
    res = await api('/api/patch-custom/music-artist-enhancer/artists');
  } catch (err) {
    closeModal();
    throw err;
  }
  if (!res.ok) {
    toast('加载歌手失败：' + (res.error || '无法连接'), 'err');
    closeModal();
    return;
  }
  const allArtists = res.artists || [];
  if (res.music_web) MUSIC_WEB = res.music_web;
  let currentArtist = null;
  let searchSeq = 0;

  const renderList = (filterText = '', debounceSearch = false) => {
    const kw = filterText.trim().toLowerCase();
    const list = kw ? allArtists.filter(a => String(a.name ?? '').toLowerCase().includes(kw)) : allArtists;
    const listEl = overlay.querySelector('#music-modal-artist-list');
    const previousArtistId = currentArtist?.id;
    if (!list.length) {
      currentArtist = null;
      listEl.innerHTML = '<div style="text-align:center;padding:20px;color:var(--text-dim)">无匹配歌手</div>';
      renderDetail(null);
      return;
    }
    if (!list.some(a => a.id === currentArtist?.id)) currentArtist = list[0];
    listEl.innerHTML = list.map(a => {
      const hasCover = Boolean(a.cover_guid);
      const hasLocal = Boolean(a.local_cover);
      const badge = hasCover
        ? '<span class="badge ok" style="font-size:11px">官方封面</span>'
        : (hasLocal ? '<span class="badge warn" style="font-size:11px">本地可用</span>' : '<span class="badge" style="font-size:11px">无封面</span>');
      const isSel = currentArtist && currentArtist.id === a.id;
      return `
        <button type="button" class="music-artist-item" data-id="${esc(a.id)}" aria-pressed="${Boolean(isSel)}" style="width:100%;color:inherit;font:inherit;display:flex;align-items:center;justify-content:space-between;padding:8px 10px;border-radius:6px;cursor:pointer;margin-bottom:2px;background:${isSel ? 'var(--acc-subtle)' : 'transparent'};border:${isSel ? '1px solid var(--acc)' : '1px solid transparent'}">
          <span style="display:flex;align-items:center;gap:8px;overflow:hidden">
            <span style="width:28px;height:28px;border-radius:50%;background:#333;display:flex;align-items:center;justify-content:center;font-size:12px;overflow:hidden;flex-shrink:0">
              ${hasCover ? `<img src="${esc(musicArtistCoverUrl(a.cover_guid))}" alt="" style="width:100%;height:100%;object-fit:cover">` : '🎤'}
            </span>
            <span style="font-size:13px;font-weight:${isSel ? '600' : 'normal'};white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(a.name)}</span>
          </span>
          ${badge}
        </button>
      `;
    }).join('');

    listEl.querySelectorAll('.music-artist-item').forEach(el => {
      el.onclick = () => {
        currentArtist = allArtists.find(a => String(a.id) === el.dataset.id);
        renderList(overlay.querySelector('#music-modal-search').value, false);
      };
    });
    if (currentArtist?.id !== previousArtistId) renderDetail(currentArtist, debounceSearch);
  };

  const renderDetail = (art, debounceSearch = false) => {
    clearTimeout(autoSearchTimer);
    const detailEl = overlay.querySelector('#music-modal-detail');
    if (!art) {
      detailEl.innerHTML = '<div style="text-align:center;padding:60px 20px;color:var(--text-dim)">请在左侧点击选择一位歌手</div>';
      return;
    }

    const hasCover = Boolean(art.cover_guid);
    const hasLocal = Boolean(art.local_cover);

    detailEl.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid var(--border);padding-bottom:12px">
        <div style="display:flex;align-items:center;gap:12px">
          <div style="width:56px;height:56px;border-radius:50%;background:#222;overflow:hidden;display:flex;align-items:center;justify-content:center;border:2px solid var(--border)">
            ${hasCover ? `<img id="detail-current-avatar" src="${esc(musicArtistCoverUrl(art.cover_guid))}" alt="" style="width:100%;height:100%;object-fit:cover">` : '<span style="font-size:24px">🎤</span>'}
          </div>
          <div>
            <h3 style="margin:0;font-size:16px">${esc(art.name)}</h3>
            <div style="font-size:12px;color:var(--text-dim);margin-top:2px">
              ${hasCover ? '已配置官方封面' : '暂无官方封面'} · 目录：${esc(art.artist_dir || '未定位')}
            </div>
          </div>
        </div>
        ${hasLocal ? `
          <button class="btn btn-sm" id="btn-import-single-local" style="padding:6px 14px">
            ⚡ 导入本地 artist.jpg
          </button>
        ` : ''}
      </div>

      <!-- 在线搜图与设为封面 -->
      <div style="display:flex;flex-direction:column;gap:10px">
        <div style="display:flex;gap:8px;align-items:center">
          <input type="text" id="detail-search-kw" value="${esc(art.name)}" placeholder="搜索歌手图片..." style="flex:1 1 auto;min-width:0;width:auto;padding:7px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--fg);font-size:13px">
          <select id="detail-search-platform" style="flex:0 0 auto;width:auto;padding:7px 10px;background:var(--bg);border:1px solid var(--border);border-radius:6px;color:var(--fg);font-size:13px">
            <option value="all">全平台 (网易/QQ/酷狗)</option>
            <option value="kugou">酷狗音乐</option>
            <option value="netease">网易云音乐</option>
            <option value="qq">QQ 音乐</option>
          </select>
          <button class="btn primary" id="btn-detail-search" style="padding:7px 16px">搜图</button>
        </div>

        <div style="display:flex;align-items:center;gap:6px;font-size:12px;color:var(--text-dim)">
          <label style="display:flex;align-items:center;gap:4px;cursor:pointer">
            <input type="checkbox" id="detail-save-local-check" style="flex:0 0 auto;width:auto;height:auto" ${configEnabled('save_local_artist_jpg') ? 'checked' : 'disabled'}>
            <span>选图保存时同步写入本地 ${esc(art.artist_dir ? art.artist_dir + '/artist.jpg' : 'artist.jpg')}</span>
          </label>
        </div>

        <div id="detail-search-results" style="display:grid;grid-template-columns:repeat(auto-fill, minmax(130px, 1fr));gap:10px;max-height:360px;overflow-y:auto;padding-right:4px;margin-top:6px">
          <div style="grid-column:1/-1;text-align:center;padding:40px;color:var(--text-dim)">点击「搜图」获取高清歌手封面</div>
        </div>
      </div>
    `;

    const importSingleBtn = detailEl.querySelector('#btn-import-single-local');
    if (importSingleBtn) {
      importSingleBtn.onclick = async () => {
        importSingleBtn.disabled = true;
        try {
          const imported = await api('/api/patch-custom/music-artist-enhancer/scan-import-local', {
            method: 'POST', body: { artist_id: art.id }
          });
          if (!imported.ok) throw new Error(imported.error || imported.data?.error || '导入失败');
          const count = Number(imported.data?.imported_count || 0);
          const upToDate = Number(imported.data?.up_to_date_count || 0);
          toast(count ? `已导入【${art.name}】的本地 artist.jpg！` :
            (upToDate ? `【${art.name}】的本地封面已是最新。` : `【${art.name}】未找到可导入的本地封面。`), count ? 'ok' : '');
          loadPatches().catch(() => {});
          const fresh = await api('/api/patch-custom/music-artist-enhancer/artists?keyword=' + encodeURIComponent(art.name));
          if (!fresh.ok) throw new Error(fresh.error || '刷新歌手数据失败');
          const updated = (fresh.artists || []).find(item => String(item.id) === String(art.id));
          if (updated) {
            Object.assign(art, updated);
            if (currentArtist?.id === art.id) renderDetail(art);
            renderList(overlay.querySelector('#music-modal-search').value);
          }
        } catch (e) {
          toast('导入失败：' + e.message, 'err');
        } finally {
          importSingleBtn.disabled = false;
        }
      };
    }

    const searchBtn = detailEl.querySelector('#btn-detail-search');
    const kwInput = detailEl.querySelector('#detail-search-kw');
    const platformSelect = detailEl.querySelector('#detail-search-platform');
    const resultsBox = detailEl.querySelector('#detail-search-results');

    const executeSearch = async () => {
      const kw = kwInput.value.trim();
      if (!kw) return;
      const mySeq = ++searchSeq;
      resultsBox.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:30px;color:var(--text-dim)">跨源搜图中...</div>';
      try {
        const sr = await api(`/api/patch-custom/music-artist-enhancer/search-online?keyword=${encodeURIComponent(kw)}&platform=${platformSelect.value}`);
        if (mySeq !== searchSeq || !resultsBox.isConnected) return;
        if (!sr.ok) throw new Error(sr.error || sr.data?.error || '搜图失败');
        const list = sr.results || [];
        if (!list.length) {
          resultsBox.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:30px;color:var(--text-dim)">未找到封面结果</div>';
          return;
        }
        resultsBox.replaceChildren();
        for (const item of list) {
          const pickUrl = safeRemoteImageUrl(item.avatar_url);
          if (!pickUrl) continue;
          const card = document.createElement('div');
          card.className = 'card';
          card.style.cssText = 'padding:6px;display:flex;flex-direction:column;gap:6px;align-items:center;border:1px solid var(--border)';
          const img = document.createElement('img');
          img.src = pickUrl;
          img.alt = '候选歌手封面';
          img.loading = 'lazy';
          img.style.cssText = 'width:100%;aspect-ratio:1;object-fit:cover;border-radius:6px';
          const source = document.createElement('div');
          source.style.cssText = 'font-size:11px;color:var(--text-dim);text-align:center;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;width:100%';
          source.textContent = item.platform_name || item.platform || '';
          const btn = document.createElement('button');
          btn.className = 'btn btn-sm primary';
          btn.style.cssText = 'width:100%;padding:3px 0;font-size:11px';
          btn.textContent = '应用此图';
          card.append(img, source, btn);
          resultsBox.appendChild(card);
          btn.onclick = async (ev) => {
            ev.stopPropagation();
            const saveLocal = configEnabled('save_local_artist_jpg') && detailEl.querySelector('#detail-save-local-check').checked;
            btn.disabled = true;
            btn.textContent = '保存中...';
            try {
              const saveRes = await api('/api/patch-custom/music-artist-enhancer/save-cover', {
                method: 'POST',
                body: {
                  artist_id: art.id,
                  artist_name: art.name,
                  image_url: pickUrl,
                  save_local: saveLocal,
                }
              });
              if (!saveRes.ok) throw new Error(saveRes.error || '保存失败');
              toast(`已为【${art.name}】应用新封面！全端生效。`, 'ok');
              art.cover_guid = saveRes.data.cover_guid;
              if (currentArtist?.id === art.id) renderDetail(art);
              renderList(overlay.querySelector('#music-modal-search').value);
              loadPatches().catch(() => {});
            } catch (err) {
              toast('应用封面失败：' + err.message, 'err');
              btn.disabled = false;
              btn.textContent = '应用此图';
            }
          };
        }
        if (!resultsBox.childElementCount) resultsBox.textContent = '没有可用的封面图片';
      } catch (err) {
        if (mySeq !== searchSeq || !resultsBox.isConnected) return;
        resultsBox.innerHTML = `<div style="grid-column:1/-1;text-align:center;padding:30px;color:var(--err)">搜索异常：${esc(err.message)}</div>`;
      }
    };

    searchBtn.onclick = executeSearch;
    kwInput.onkeydown = (e) => { if (e.key === 'Enter') executeSearch(); };

    if (debounceSearch) {
      autoSearchTimer = setTimeout(executeSearch, 300);
    } else {
      executeSearch();
    }
  };

  overlay.querySelector('#music-modal-search').oninput = (e) => {
    renderList(e.target.value, true);
  };

  renderList();
}

