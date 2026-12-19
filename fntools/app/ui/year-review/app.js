/* 飞牛音乐年度听歌总结 · 四风格全八幕沉浸式 Story 交互控制器（零内联样式） */
(function () {
  'use strict';

  const SKIN_KEY = 'fntools.year_review.skin';
  const SKINS = ['fluid', 'glass', 'film', 'celadon'];
  const CN_NUM = ['一', '二', '三', '四', '五'];
  const SLIDE_META = [
    { id: 'open', label: '启幕', sub: '年度音乐记忆', obi: '年度唱片印本' },
    { id: 'time', label: '年度时长', sub: '收听分钟与音乐色', obi: '年度聆听档案' },
    { id: 'artist', label: '年度歌手', sub: '陪你最久的声音', obi: '年度挚爱歌手' },
    { id: 'artists', label: 'Top 5 歌手', sub: '挚爱歌手榜', obi: '挚爱歌手目录' },
    { id: 'album', label: '年度专辑', sub: '整张循环之最', obi: '年度唱片推荐' },
    { id: 'track', label: '年度单曲', sub: '单曲循环最久', obi: '年度循环单曲' },
    { id: 'night', label: '深夜与曲风', sub: '听歌时刻与口味', obi: '' },
    { id: 'share', label: '终幕分享', sub: '保存高清海报', obi: '年度音乐四格' },
  ];

  const FALLBACK_SVG = "data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='300' height='300' viewBox='0 0 300 300'><defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'><stop offset='0' stop-color='%232c3e50'/><stop offset='1' stop-color='%230d1016'/></linearGradient></defs><rect width='300' height='300' fill='url(%23g)'/><circle cx='150' cy='150' r='84' fill='none' stroke='%23ffffff' stroke-opacity='0.22' stroke-width='2'/><circle cx='150' cy='150' r='22' fill='%23ff6b2b'/></svg>";

  const $ = (s) => document.querySelector(s);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const covSrc = (url) => url || FALLBACK_SVG;

  let report = null;
  let slideIdx = 0;
  let slideDir = 'next';
  let skin = (() => {
    try { const v = localStorage.getItem(SKIN_KEY); return SKINS.includes(v) ? v : 'fluid'; } catch (_) { return 'fluid'; }
  })();
  let palette = ['#d96b38', '#3872a8', '#3d8b7d', '#c9a45c'];
  const imgCache = new Map();
  let toastTimer = null;
  let touchStart = null;
  let forceSample = false;
  let fetchSeq = 0;
  let fetchAbort = null;

  function showToast(msg) {
    const el = $('#yr-toast');
    if (!el) return;
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('show'), 2600);
  }

  function loadImg(url) {
    if (!url) return Promise.resolve(null);
    if (imgCache.has(url)) return imgCache.get(url);
    const p = new Promise((resolve) => {
      let done = false;
      const finish = (val) => { if (done) return; done = true; clearTimeout(t); if (!val) imgCache.delete(url); resolve(val); };
      const t = setTimeout(() => finish(null), 3500);
      const img = new Image();
      img.decoding = 'async';
      img.onload = () => finish(img);
      img.onerror = () => finish(null);
      img.src = url;
    });
    imgCache.set(url, p);
    return p;
  }

  function sampleDominantHex(img) {
    if (!img || !img.naturalWidth) return null;
    try {
      const c = document.createElement('canvas');
      c.width = 24; c.height = 24;
      const ctx = c.getContext('2d');
      ctx.drawImage(img, 0, 0, 24, 24);
      const d = ctx.getImageData(0, 0, 24, 24).data;
      let r = 0, g = 0, b = 0, n = 0;
      for (let i = 0; i < d.length; i += 4) {
        const lum = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2];
        if (lum < 26 || lum > 235) continue;
        r += d[i]; g += d[i + 1]; b += d[i + 2]; n += 1;
      }
      if (!n) return null;
      const toHex = (v) => Math.max(24, Math.min(228, Math.round(v / n))).toString(16).padStart(2, '0');
      return `#${toHex(r)}${toHex(g)}${toHex(b)}`;
    } catch (_) {
      return null;
    }
  }

  async function extractPalette(data) {
    const urls = [...new Set([
      ...(data.top_albums || []).map(a => a.cover_url),
      ...(data.top_artists || []).map(a => a.cover_url),
    ].filter(Boolean))].slice(0, 5);
    const imgs = await Promise.all(urls.map(loadImg));
    const found = imgs.map(sampleDominantHex).filter(Boolean);
    palette = [...found, '#d96b38', '#3872a8', '#3d8b7d', '#c9a45c'].slice(0, 4);
  }

  function currentCoverUrl() {
    if (!report) return '';
    const albs = report.top_albums || [], ars = report.top_artists || [], trs = report.top_tracks || [];
    if (slideIdx === 0) return albs[0]?.cover_url || ars[0]?.cover_url || '';
    if (slideIdx === 2) return ars[0]?.cover_url || albs[0]?.cover_url || '';
    if (slideIdx === 3) return ars[1]?.cover_url || albs[1]?.cover_url || albs[0]?.cover_url || '';
    if (slideIdx === 4) return albs[0]?.cover_url || '';
    if (slideIdx === 5) return trs[0]?.cover_url || albs[0]?.cover_url || '';
    if (slideIdx === 6) return report.summary?.latest_night?.cover_url || albs[2]?.cover_url || albs[0]?.cover_url || '';
    return albs[0]?.cover_url || '';
  }

  async function paintAmbient() {
    const stageC = $('#yr-stage-bg');
    const cardC = $('#yr-card-bg');
    const img = await loadImg(currentCoverUrl());

    if (stageC) {
      const w = stageC.width = Math.max(320, Math.round(window.innerWidth / 3));
      const h = stageC.height = Math.max(240, Math.round(window.innerHeight / 3));
      const ctx = stageC.getContext('2d');
      ctx.clearRect(0, 0, w, h);
      if ((skin === 'fluid' || skin === 'glass') && img) {
        ctx.save();
        ctx.filter = skin === 'glass' ? 'blur(46px) saturate(2.2) brightness(0.46)' : 'blur(42px) saturate(1.7) brightness(0.32)';
        ctx.drawImage(img, -w * 0.15, -h * 0.15, w * 1.3, h * 1.3);
        ctx.restore();
      } else {
        const g = ctx.createRadialGradient(w * 0.5, h * 0.4, 20, w * 0.5, h * 0.5, Math.max(w, h) * 0.75);
        g.addColorStop(0, skin === 'film' ? '#2c2620' : (skin === 'celadon' ? '#1c3b36' : (palette[0] || '#2a2232')));
        g.addColorStop(1, skin === 'film' ? '#141210' : (skin === 'celadon' ? '#0b1917' : '#06070a'));
        ctx.fillStyle = g;
        ctx.fillRect(0, 0, w, h);
      }
    }

    if (cardC && (skin === 'fluid' || skin === 'glass')) {
      const rect = cardC.getBoundingClientRect();
      const w = cardC.width = Math.max(200, Math.round(rect.width || 380));
      const h = cardC.height = Math.max(360, Math.round(rect.height || 720));
      const ctx = cardC.getContext('2d');
      ctx.clearRect(0, 0, w, h);

      if (skin === 'glass') {
        ctx.fillStyle = '#0c1324';
        ctx.fillRect(0, 0, w, h);
        if (img) {
          ctx.save();
          ctx.filter = 'blur(54px) saturate(2.4) brightness(0.74)';
          ctx.drawImage(img, -w * 0.25, -h * 0.18, w * 1.5, h * 1.36);
          ctx.restore();
        }
        const blobs = [
          [0.18, 0.2, palette[0] || '#5bc0ff'],
          [0.86, 0.34, palette[1] || '#ff8866'],
          [0.24, 0.82, palette[2] || '#4fd1c5'],
        ];
        blobs.forEach(([bx, by, col]) => {
          const g = ctx.createRadialGradient(w * bx, h * by, 6, w * bx, h * by, w * 0.7);
          g.addColorStop(0, col); g.addColorStop(1, 'rgba(12,19,36,0)');
          ctx.save(); ctx.globalAlpha = 0.42; ctx.fillStyle = g; ctx.fillRect(0, 0, w, h); ctx.restore();
        });
      } else if (slideIdx === 1) {
        ctx.fillStyle = '#0d1017'; ctx.fillRect(0, 0, w, h);
        [[0.18, 0.2], [0.85, 0.25], [0.75, 0.82], [0.18, 0.84]].forEach(([px, py], i) => {
          const g = ctx.createRadialGradient(w * px, h * py, 8, w * px, h * py, w * 0.72);
          g.addColorStop(0, palette[i] || '#d96b38'); g.addColorStop(1, 'rgba(13,16,23,0)');
          ctx.fillStyle = g; ctx.fillRect(0, 0, w, h);
        });
      } else if (slideIdx === 2 && img) {
        const sc = Math.max(w / img.naturalWidth, h / img.naturalHeight);
        const dw = img.naturalWidth * sc, dh = img.naturalHeight * sc;
        ctx.save(); ctx.filter = 'brightness(0.74) contrast(1.06)';
        ctx.drawImage(img, (w - dw) / 2, (h - dh) / 2, dw, dh); ctx.restore();
      } else if (img) {
        ctx.save();
        ctx.filter = slideIdx === 6 ? 'blur(48px) saturate(1.5) brightness(0.36)' : 'blur(46px) saturate(1.85) brightness(0.56)';
        ctx.drawImage(img, -w * 0.22, -h * 0.18, w * 1.44, h * 1.36); ctx.restore();
      } else {
        const g = ctx.createLinearGradient(0, 0, w, h);
        g.addColorStop(0, palette[slideIdx % palette.length] || '#2c3e50'); g.addColorStop(1, '#0b0d12');
        ctx.fillStyle = g; ctx.fillRect(0, 0, w, h);
      }
    }
  }

  function paintColorOrbs() {
    const c = $('#yr-orbs');
    if (!c) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    c.width = 184 * dpr; c.height = 36 * dpr;
    const ctx = c.getContext('2d');
    ctx.scale(dpr, dpr);
    palette.forEach((hex, i) => {
      const cx = 18 + i * 44, cy = 18;
      ctx.beginPath(); ctx.arc(cx, cy, 14, 0, Math.PI * 2);
      ctx.fillStyle = hex; ctx.fill();
      ctx.lineWidth = 1.6;
      ctx.strokeStyle = (skin === 'fluid' || skin === 'glass') ? 'rgba(255,255,255,0.52)' : 'rgba(20,20,20,0.24)';
      ctx.stroke();
    });
  }

  function fanHtml(items) {
    const list = [items[0], items[1] || items[0], items[2] || items[0], items[3] || items[1] || items[0], items[4] || items[2] || items[0]];
    const cls = ['yr-fan-c0', 'yr-fan-l1', 'yr-fan-r1', 'yr-fan-l2', 'yr-fan-r2'];
    return `<div class="yr-fan">${[3, 1, 0, 2, 4].map(i => `<img class="yr-fan-item ${cls[i]}" src="${esc(covSrc(list[i]?.cover_url))}" alt="">`).join('')}</div>`;
  }

  function fmtDur(sec) {
    const m = Math.floor((sec || 240) / 60), s = Math.floor((sec || 240) % 60);
    return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  }

  function slideMarkup(idx) {
    const s = report.summary || {}, albs = report.top_albums || [], ars = report.top_artists || [], trs = report.top_tracks || [], gns = report.top_genres || [];
    const topAr = ars[0] || { name: '暂无歌手', plays: 0, hours: 0, top_track: '' };
    const topAlb = albs[0] || { name: '暂无专辑', artist: '', year: '', plays: 0 };
    const topTr = trs[0] || { title: '暂无曲目', artist: '', plays: 0, hours: 0, duration_sec: 240 };
    const numLbl = (i) => (skin === 'celadon' ? (CN_NUM[i] || String(i + 1)) : (skin === 'film' ? `0${i + 1}` : String(i + 1)));

    if (idx === 0) {
      return `
        <div class="yr-center yr-stagger">
          ${fanHtml(albs)}
          <div class="yr-lens">
            <div class="yr-say">${esc(report.user_name)} 的年度音乐记忆</div>
            <h1 class="yr-h1">${esc(report.year)} 听歌报告</h1>
            <p class="yr-sub">${s.active_days ? `${s.active_days} 天，` : ''}${s.unique_albums || 0} 张唱片，都在这里。</p>
            <button type="button" class="yr-cta" data-yr-act="next">开启回放</button>
          </div>
        </div>`;
    }
    if (idx === 1) {
      return `
        <div class="yr-lens yr-stagger">
          <div class="yr-say">这一年，音乐陪你度过了</div>
          <div class="yr-num">${Number(s.total_minutes || 0).toLocaleString()}</div>
          <div class="yr-unit">分钟</div>
          <p class="yr-sub">折合 <strong>${esc(s.total_hours || 0)} 小时</strong>${s.active_days ? `，全年 <strong>${s.active_days} 天</strong>都有歌声响起` : ''}，听过 ${s.unique_artists || 0} 位歌手与 ${s.unique_albums || 0} 张专辑。</p>
          <canvas class="yr-orbs-canvas" id="yr-orbs"></canvas>
          <div class="yr-say">你的年度音乐色 · 提取自常听专辑封面</div>
        </div>`;
    }
    if (idx === 2) {
      return `
        <div class="yr-artist-stage yr-stagger">
          ${skin === 'fluid' ? '' : `<img class="yr-artist-cover" src="${esc(covSrc(topAr.cover_url || topAlb.cover_url))}" alt="">`}
          <div class="yr-lens">
            <div class="yr-say">今年陪你最久的声音</div>
            <h1 class="yr-h1">${esc(topAr.name)}</h1>
            <p class="yr-sub">全年相伴 <strong>${esc(topAr.hours)} 小时</strong>，播放 <strong>${esc(topAr.plays)} 次</strong>。无论白天还是深夜，你总会自动切回这里。</p>
          </div>
        </div>`;
    }
    if (idx === 3) {
      return `
        <div class="yr-lens yr-stagger">
          <div class="yr-say">霸占你耳机的五位歌手</div>
          <h1 class="yr-h1">年度 Top 5 歌手</h1>
          <ol class="yr-rank">${ars.slice(0, 5).map((a, i) => `
            <li>
              <span class="yr-rk-n">${numLbl(i)}</span>
              <img class="yr-rk-img" src="${esc(covSrc(a.cover_url))}" alt="">
              <div><div class="yr-rk-name">${esc(a.name)}</div><div class="yr-rk-sub">${a.plays} 次播放</div></div>
              <span class="yr-rk-val">${a.hours}h</span>
            </li>`).join('')}
          </ol>
        </div>`;
    }
    if (idx === 4) {
      const others = albs.slice(1, 4).map(a => a.name).join(' · ');
      return `
        <div class="yr-center yr-stagger">
          <div class="yr-say">今年单张循环最多的专辑</div>
          ${fanHtml(albs)}
          <div class="yr-lens">
            <h1 class="yr-h1">${esc(topAlb.name)}</h1>
            <div class="yr-say yr-accent">${esc(topAlb.artist)}${topAlb.year ? ` · ${esc(topAlb.year)}` : ''} · ${topAlb.plays} 次播放</div>
            ${others ? `<p class="yr-also" title="${esc(others)}">常听：${esc(others)}</p>` : ''}
          </div>
        </div>`;
    }
    if (idx === 5) {
      const dur = topTr.duration_sec || 240, cur = Math.round(dur * 0.62);
      return `
        <div class="yr-center yr-stagger">
          <div class="yr-say">这一年循环最久的一首歌</div>
          <div class="yr-vinyl-wrap">
            <div class="yr-vinyl-disc" aria-hidden="true"></div>
            <img class="yr-vinyl-sleeve" src="${esc(covSrc(topTr.cover_url || topAlb.cover_url))}" alt="">
          </div>
          <div class="yr-lens">
            <h1 class="yr-h1">${esc(topTr.title)}</h1>
            <div class="yr-say yr-accent">${esc(topTr.artist)} · 重播 ${topTr.plays} 次</div>
            <div class="yr-play-line">
              <span>${fmtDur(cur)}</span>
              <progress class="yr-play-prog" value="${cur}" max="${dur}"></progress>
              <span>${fmtDur(dur)}</span>
            </div>
          </div>
        </div>`;
    }
    if (idx === 6) {
      const night = s.latest_night || {};
      const genreText = gns.slice(0, 3).map(g => g.name).join(' · ') || '多元曲风';
      return `
        <div class="yr-lens yr-stagger">
          <div class="yr-say">${esc(night.date || '深夜')} · 今年听歌最晚的一夜</div>
          <div class="yr-num">${esc(night.time || '22:30')}</div>
          <p class="yr-sub">世界安静下来时，只有《${esc(night.track || topTr.title)}》还在耳机里陪你。${s.longest_streak ? `这一年，你曾连续 <strong>${s.longest_streak} 天</strong>每天都在听歌。` : ''}</p>
          <dl class="yr-night-split">
            <div><dt>最爱曲风</dt><dd>${esc(genreText)}</dd></div>
            <div><dt>听歌高峰</dt><dd>${esc(s.peak_hour_range || s.persona || '夜间聆听')}</dd></div>
          </dl>
        </div>`;
    }
    const dim = window.YearReviewPoster ? window.YearReviewPoster.detectPosterSize() : { label: '1206×2622' };
    if (skin === 'film') {
      const grid = (report.four_grid || []).slice(0, 4);
      return `
        <div class="yr-stagger">
          <div class="yr-pol-grid">${grid.map(c => `
            <div class="yr-pol-cell">
              <img src="${esc(covSrc(c.cover_url))}" alt="">
              <div class="yr-pol-tag">${esc(c.tag)}</div>
              <div class="yr-pol-title">${esc(c.title)}</div>
              <div class="yr-pol-sub">${esc(c.sub)}</div>
            </div>`).join('')}
          </div>
          <button type="button" class="yr-cta" data-yr-act="export">保存 ${esc(dim.label)} 四格海报</button>
        </div>`;
    }
    const rightColTitle = skin === 'celadon' ? 'TOP 5 专辑' : 'TOP 5 单曲';
    const rightRows = skin === 'celadon' ? albs.slice(0, 5).map(a => a.name) : trs.slice(0, 5).map(t => t.title);
    const heroCov = skin === 'celadon' ? (topAr.cover_url || topAlb.cover_url) : topAlb.cover_url;
    const heroHeading = skin === 'celadon' ? topAr.name : topAlb.name;
    const heroCaption = skin === 'celadon' ? `年度挚爱歌手 · ${topAr.hours} 小时` : `年度专辑 No.1 · ${topAlb.artist}`;
    const btnTitle = skin === 'glass' ? `保存 ${dim.label} 液态玻璃海报` : (skin === 'celadon' ? `保存 ${dim.label} 瓷板海报` : `保存 ${dim.label} 流光海报`);
    return `
      <div class="yr-lens yr-stagger">
        <img class="yr-fin-cover" src="${esc(covSrc(heroCov))}" alt="">
        <div class="yr-center">
          <div class="yr-say">${esc(heroCaption)}</div>
          <h1 class="yr-h1">${esc(heroHeading)}</h1>
        </div>
        <div class="yr-two-col">
          <div>
            <h4>TOP 5 歌手</h4>
            <ol>${ars.slice(0, 5).map((a, i) => `<li><span class="yr-li-n">${numLbl(i)}</span><span class="yr-ellip">${esc(a.name)}</span></li>`).join('')}</ol>
          </div>
          <div>
            <h4>${rightColTitle}</h4>
            <ol>${rightRows.map((name, i) => `<li><span class="yr-li-n">${numLbl(i)}</span><span class="yr-ellip">${esc(name)}</span></li>`).join('')}</ol>
          </div>
        </div>
        <div class="yr-fin-stats">
          <strong>${Number(s.total_minutes || 0).toLocaleString()} 分钟</strong>
          <span class="yr-accent">${esc(gns[0]?.name || '音乐')} · ${esc(s.persona || '')}</span>
        </div>
        <button type="button" class="yr-cta" data-yr-act="export">${esc(btnTitle)}</button>
      </div>`;
  }

  function footMarkup(idx) {
    const s = report.summary || {}, ars = report.top_artists || [], trs = report.top_tracks || [];
    const lefts = [
      report.is_sample ? '示例预览（已加载曲库真封面）' : '基于本地播放记录生成',
      `${s.total_plays || 0} 次播放`,
      ars[0]?.top_track ? `代表作 · ${ars[0].top_track}` : '挚爱之声',
      `全年共听过 ${s.unique_artists || 0} 位歌手`,
      '你更偏爱整张专辑聆听',
      `${trs[0]?.hours || 0} 小时单曲陪伴`,
      s.peak_day ? `${s.peak_day} 单日 ${s.peak_day_plays} 次` : `${s.active_days || 0} 天陪伴`,
      `${s.active_days || 0} 天陪伴 · ${s.unique_albums || 0} 张专辑`,
    ];
    return `<span>${esc(lefts[idx] || '')}</span><span>${idx < 7 ? '继续 →' : `${report.year} REPLAY`}</span>`;
  }

  function renderProgress() {
    $('#yr-prog').innerHTML = SLIDE_META.map((m, i) => {
      const cls = i < slideIdx ? 'is-done' : (i === slideIdx ? 'is-active' : '');
      return `<button type="button" class="yr-prog-seg ${cls}" data-goto="${i}" aria-label="第 ${i + 1} 幕：${m.label}" aria-selected="${i === slideIdx}"></button>`;
    }).join('');
  }

  function renderSlide() {
    if (!report) return;
    const meta = SLIDE_META[slideIdx];
    $('#yr-frame').classList.toggle('is-night-slide', slideIdx === 6);
    $('#yr-slide-label').textContent = skin === 'celadon' ? `天青开片 · ${meta.label}` : (skin === 'glass' ? `液态玻璃 · ${meta.label}` : `${report.year} · ${meta.label}`);
    $('#yr-slide-user').textContent = `${report.user_name || '我'}${report.is_sample ? '（示例）' : ''}`;

    const obi = $('#yr-obi-slot');
    obi.innerHTML = meta.obi ? `<strong>${esc(meta.obi)}</strong><span>NO.0${slideIdx + 1} · ${esc(report.year)}</span>` : '';

    renderProgress();
    const stage = $('#yr-slide-stage');
    stage.classList.remove('dir-next', 'dir-prev');
    stage.innerHTML = slideMarkup(slideIdx);
    void stage.offsetWidth;
    stage.classList.add(slideDir === 'prev' ? 'dir-prev' : 'dir-next');
    $('#yr-card-foot').innerHTML = footMarkup(slideIdx);

    const prev = SLIDE_META[slideIdx - 1], next = SLIDE_META[slideIdx + 1];
    $('#yr-btn-prev').disabled = !prev;
    $('#yr-btn-next').disabled = !next;
    $('#yr-preview-prev').disabled = !prev;
    $('#yr-preview-next').disabled = !next;
    $('#yr-prev-idx').textContent = prev ? `0${slideIdx} · 上一幕` : '';
    $('#yr-prev-title').textContent = prev ? prev.label : '';
    $('#yr-prev-sub').textContent = prev ? prev.sub : '';
    $('#yr-next-idx').textContent = next ? `0${slideIdx + 2} · 下一幕` : '';
    $('#yr-next-title').textContent = next ? next.label : '';
    $('#yr-next-sub').textContent = next ? next.sub : '';

    if (slideIdx === 1) paintColorOrbs();
    paintAmbient();
  }

  function renderDrawer() {
    if (!report) return;
    const s = report.summary || {};
    $('#yr-drawer-sub').textContent = `${report.year} · ${report.user_name} · ${Number(s.total_minutes || 0).toLocaleString()} 分钟`;
    const listHtml = (items, mapFn) => `<ol class="yr-dlist">${items.map((x, i) => {
      const m = mapFn(x);
      return `<li><span>${i + 1}</span><img src="${esc(covSrc(m.cover))}" alt=""><div><div class="yr-rk-name">${esc(m.title)}</div><div class="yr-rk-sub">${esc(m.sub)}</div></div><span class="yr-rk-val">${esc(m.val)}</span></li>`;
    }).join('')}</ol>`;
    $('#yr-drawer-body').innerHTML = `
      <div class="yr-dsec"><h3>Top 5 歌手</h3>${listHtml(report.top_artists || [], a => ({ cover: a.cover_url, title: a.name, sub: `${a.plays} 次播放`, val: `${a.hours}h` }))}</div>
      <div class="yr-dsec"><h3>Top 5 专辑</h3>${listHtml(report.top_albums || [], a => ({ cover: a.cover_url, title: a.name, sub: a.artist, val: `${a.plays} 次` }))}</div>
      <div class="yr-dsec"><h3>Top 5 单曲</h3>${listHtml(report.top_tracks || [], t => ({ cover: t.cover_url, title: t.title, sub: `${t.artist} · ${t.album}`, val: `${t.plays} 次` }))}</div>
      <div class="yr-dnote">${esc(report.coverage?.note || '')}</div>`;
  }

  function applySkin(nextSkin) {
    skin = SKINS.includes(nextSkin) ? nextSkin : 'fluid';
    document.body.dataset.skin = skin;
    try { localStorage.setItem(SKIN_KEY, skin); } catch (_) {}
    document.querySelectorAll('[data-skin-btn]').forEach(btn => {
      btn.setAttribute('aria-pressed', String(btn.dataset.skinBtn === skin));
    });
    if (report) renderSlide();
  }

  function go(nextIdx) {
    const clamped = Math.max(0, Math.min(SLIDE_META.length - 1, nextIdx));
    if (clamped === slideIdx && $('#yr-slide-stage').childElementCount) return;
    slideDir = clamped < slideIdx ? 'prev' : 'next';
    slideIdx = clamped;
    renderSlide();
  }

  async function fetchReport() {
    const seq = ++fetchSeq;
    if (fetchAbort) { try { fetchAbort.abort(); } catch (_) {} }
    const controller = typeof AbortController === 'function' ? new AbortController() : null; fetchAbort = controller;
    let timedOut = false; const abortTimer = controller ? setTimeout(() => { timedOut = true; try { controller.abort(); } catch (_) {} }, 12000) : null;
    const scope = $('#yr-scope').value, uid = $('#yr-user').value || '';
    const qs = new URLSearchParams();
    if (scope) qs.set('scope', scope);
    if (uid) qs.set('user_id', uid);
    if (forceSample) qs.set('sample', '1');
    try {
      const res = await fetch(`/api/patch-custom/music-year-review/report?${qs.toString()}`, {
        credentials: 'same-origin', signal: controller ? controller.signal : undefined,
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (seq !== fetchSeq) return;
      if (!data || !data.ok) throw new Error(data?.error || '加载报告失败');
      report = data;
      $('#yr-brand-title').textContent = `${data.year} 年度听歌总结`;
      $('#yr-sample-toggle').setAttribute('aria-pressed', String(Boolean(data.is_sample)));
      const users = data.users || [], uSel = $('#yr-user');
      if (users.length > 1) {
        const sig = users.map(u => `${u.id}:${u.name}`).join('|');
        if (uSel.dataset.sig !== sig) {
          const cur = uSel.value;
          uSel.innerHTML = `<option value="">全部用户</option>${users.map(u => `<option value="${u.id}">${esc(u.name)}</option>`).join('')}`;
          uSel.dataset.sig = sig;
          if (cur) uSel.value = cur;
        }
        uSel.classList.remove('hidden');
      } else {
        uSel.classList.add('hidden');
      }
      renderSlide();
      renderDrawer();
      extractPalette(data).then(() => {
        if (seq !== fetchSeq) return;
        if (slideIdx === 1) paintColorOrbs();
        paintAmbient();
      });
    } catch (err) {
      if (seq !== fetchSeq || (!timedOut && err?.name === 'AbortError')) return;
      const msg = timedOut ? '请求超时，请稍后重试' : (err?.message || err);
      showToast((report ? '切换失败：' : '加载失败：') + msg);
      if (!report) $('#yr-slide-stage').innerHTML = `<div class="yr-center"><p class="yr-sub">加载失败：${esc(msg)}</p></div>`;
    } finally {
      if (abortTimer) clearTimeout(abortTimer);
      if (fetchAbort === controller) fetchAbort = null;
    }
  }

  async function handleExport(btn) {
    if (!report || !window.YearReviewPoster) return;
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = '正在绘制高清海报…';
    try {
      const res = await window.YearReviewPoster.exportPoster(report, skin, palette);
      if (!res?.cancelled) showToast(res?.shared ? '已调起系统分享' : `已保存 ${res?.dim?.label || ''} 高清海报`);
    } catch (err) {
      showToast('导出失败：' + (err.message || err));
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  }

  document.addEventListener('click', (e) => {
    const skinBtn = e.target.closest('[data-skin-btn]');
    if (skinBtn) { applySkin(skinBtn.dataset.skinBtn); return; }
    const seg = e.target.closest('[data-goto]');
    if (seg) { go(Number(seg.dataset.goto)); return; }
    const act = e.target.closest('[data-yr-act]');
    if (act) {
      if (act.dataset.yrAct === 'next') go(slideIdx + 1);
      if (act.dataset.yrAct === 'export') handleExport(act);
      return;
    }
    if (e.target.closest('#yr-tap-left') || e.target.closest('#yr-btn-prev') || e.target.closest('#yr-preview-prev')) { go(slideIdx - 1); return; }
    if (e.target.closest('#yr-tap-right') || e.target.closest('#yr-btn-next') || e.target.closest('#yr-preview-next')) { go(slideIdx + 1); return; }
    if (e.target.closest('#yr-drawer-open')) { $('#yr-drawer-mask').classList.remove('hidden'); return; }
    if (e.target.closest('#yr-drawer-close') || e.target === $('#yr-drawer-mask')) { $('#yr-drawer-mask').classList.add('hidden'); return; }
    if (e.target.closest('#yr-sample-toggle')) {
      forceSample = $('#yr-sample-toggle').getAttribute('aria-pressed') !== 'true';
      $('#yr-sample-toggle').setAttribute('aria-pressed', String(forceSample));
      fetchReport();
    }
  });

  $('#yr-scope').addEventListener('change', (e) => { e.target.blur(); fetchReport(); });
  $('#yr-user').addEventListener('change', (e) => { e.target.blur(); fetchReport(); });

  document.addEventListener('keydown', (e) => {
    if (e.target && e.target.closest && e.target.closest('select, input, textarea')) return;
    if (!$('#yr-drawer-mask').classList.contains('hidden')) {
      if (e.key === 'Escape') $('#yr-drawer-mask').classList.add('hidden');
      return;
    }
    if (e.key === 'ArrowRight' || e.key === ' ' || e.key === 'ArrowDown') { e.preventDefault(); go(slideIdx + 1); }
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') { e.preventDefault(); go(slideIdx - 1); }
  });

  const frame = $('#yr-frame');
  frame.addEventListener('touchstart', (e) => {
    if (e.touches.length === 1) touchStart = { x: e.touches[0].clientX, y: e.touches[0].clientY };
  }, { passive: true });
  frame.addEventListener('touchend', (e) => {
    if (!touchStart || !e.changedTouches.length) return;
    const dx = e.changedTouches[0].clientX - touchStart.x;
    const dy = e.changedTouches[0].clientY - touchStart.y;
    touchStart = null;
    if (Math.abs(dx) > 42 && Math.abs(dx) > Math.abs(dy)) go(slideIdx + (dx < 0 ? 1 : -1));
    else if (Math.abs(dy) > 56 && Math.abs(dy) > Math.abs(dx)) go(slideIdx + (dy < 0 ? 1 : -1));
  }, { passive: true });

  window.addEventListener('resize', () => { if (report) paintAmbient(); });

  applySkin(skin);
  fetchReport();
})();
