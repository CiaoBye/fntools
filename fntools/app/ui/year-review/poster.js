/* 飞牛音乐年度听歌总结 · 本机 Canvas 离线四风格海报导出（自动识别近 3 年 iPhone 全面屏尺寸 + 全行严格截断） */
(function () {
  'use strict';

  const CN_NUM = ['一', '二', '三', '四', '五'];

  // 近 3 年 iPhone（14 / 15 / 16 / 17 系列）逻辑屏尺寸 -> 精确物理像素映射
  const IPHONE_PRESETS = [
    { lw: 440, lh: 956, w: 1320, h: 2868, name: 'iPhone Pro Max' },
    { lw: 430, lh: 932, w: 1290, h: 2796, name: 'iPhone Plus/Max' },
    { lw: 402, lh: 874, w: 1206, h: 2622, name: 'iPhone Pro' },
    { lw: 393, lh: 852, w: 1179, h: 2556, name: 'iPhone 15/16' },
    { lw: 390, lh: 844, w: 1170, h: 2532, name: 'iPhone 14' },
  ];

  function detectPosterSize() {
    const sw = Math.min(window.screen?.width || 0, window.screen?.height || 0);
    const sh = Math.max(window.screen?.width || 0, window.screen?.height || 0);
    const dpr = Math.min(3, Math.max(2, Math.round(window.devicePixelRatio || 2)));
    const ua = navigator.userAgent || '';
    const isPhone = /iPhone|Android.*Mobile/i.test(ua) || (sw > 0 && sw <= 480);

    if (isPhone && sw > 0 && sh > 0) {
      for (const p of IPHONE_PRESETS) {
        if (Math.abs(sw - p.lw) <= 4 && Math.abs(sh - p.lh) <= 6) {
          return { w: p.w, h: p.h, label: `${p.w}×${p.h}`, tall: true };
        }
      }
      const w = Math.max(1080, Math.min(1320, Math.round(sw * dpr)));
      const ratio = Math.max(1.75, Math.min(2.22, sh / sw));
      const h = Math.round(w * ratio);
      return { w, h, label: `${w}×${h}`, tall: ratio > 1.95 };
    }
    // 桌面默认按主流 iPhone 16 Pro / 17 全面屏比例导出（1206×2622，适配近 3 年 iPhone 锁屏与分享）
    return { w: 1206, h: 2622, label: '1206×2622', tall: true };
  }

  function loadImg(url) {
    if (!url) return Promise.resolve(null);
    return new Promise((resolve) => {
      let done = false;
      const finish = (val) => { if (done) return; done = true; clearTimeout(t); resolve(val); };
      const t = setTimeout(() => finish(null), 3500), img = new Image();
      img.decoding = 'async'; img.onload = () => finish(img); img.onerror = () => finish(null); img.src = url;
    });
  }

  function roundRectPath(ctx, x, y, w, h, r) {
    const rr = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + rr, y);
    ctx.arcTo(x + w, y, x + w, y + h, rr);
    ctx.arcTo(x + w, y + h, x, y + h, rr);
    ctx.arcTo(x, y + h, x, y, rr);
    ctx.arcTo(x, y, x + w, y, rr);
    ctx.closePath();
  }

  function drawCoverArt(ctx, img, x, y, size, radius, fallbackSeed) {
    ctx.save();
    roundRectPath(ctx, x, y, size, size, radius);
    ctx.clip();
    if (img && img.naturalWidth > 0) {
      const side = Math.min(img.naturalWidth, img.naturalHeight);
      ctx.drawImage(img, (img.naturalWidth - side) / 2, (img.naturalHeight - side) / 2, side, side, x, y, size, size);
    } else {
      const hues = ['#d96b38', '#2f6f65', '#325a9c', '#8b3e2f', '#5b4c7a'];
      const g = ctx.createLinearGradient(x, y, x + size, y + size);
      g.addColorStop(0, hues[(fallbackSeed || 0) % hues.length]);
      g.addColorStop(1, '#12151c');
      ctx.fillStyle = g;
      ctx.fillRect(x, y, size, size);
    }
    ctx.restore();
  }

  function clipText(ctx, text, maxW) {
    const raw = String(text || '').trim();
    if (!raw || ctx.measureText(raw).width <= maxW) return raw;
    let lo = 0, hi = raw.length;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (ctx.measureText(raw.slice(0, mid) + '…').width <= maxW) lo = mid;
      else hi = mid - 1;
    }
    return raw.slice(0, Math.max(1, lo)) + '…';
  }

  function metrics(W, H) {
    const sc = W / 1080;
    const padX = Math.round(W * 0.082);
    const topY = Math.round(H * (H / W > 2.0 ? 0.072 : 0.056));
    const botY = Math.round(H * (H / W > 2.0 ? 0.946 : 0.948));
    return { sc, padX, contentW: W - padX * 2, topY, botY, innerH: botY - topY };
  }

  function drawTwoColLists(ctx, x0, y0, contentW, sc, cfg) {
    const gap = Math.round(52 * sc);
    const colW = (contentW - gap) / 2;
    const drawOne = (title, rows, cx) => {
      ctx.fillStyle = cfg.headColor;
      ctx.font = `700 ${Math.round(28 * sc)}px ${cfg.headFont}`;
      ctx.fillText(clipText(ctx, title, colW), cx, y0);
      rows.slice(0, 5).forEach((label, idx) => {
        const y = y0 + Math.round((70 + idx * 74) * sc);
        ctx.fillStyle = cfg.numColor;
        ctx.font = `600 ${Math.round(30 * sc)}px ${cfg.numFont}`;
        const nTxt = cfg.cn ? (CN_NUM[idx] || String(idx + 1)) : String(idx + 1);
        ctx.fillText(nTxt, cx, y);
        const off = Math.round((cfg.cn ? 50 : 40) * sc);
        ctx.fillStyle = cfg.itemColor;
        ctx.font = `700 ${Math.round(34 * sc)}px ${cfg.itemFont}`;
        ctx.fillText(clipText(ctx, label, colW - off), cx + off, y);
      });
    };
    drawOne(cfg.leftTitle, cfg.leftRows, x0);
    drawOne(cfg.rightTitle, cfg.rightRows, x0 + colW + gap);
  }

  function drawFluidOrGlassPoster(ctx, W, H, report, imgs, palette, isGlass) {
    const m = metrics(W, H), { sc, padX, contentW, topY, botY, innerH } = m;
    const s = report.summary || {}, topAlb = (report.top_albums || [])[0] || {}, cov = imgs[0] || null;
    const sans = '-apple-system, "PingFang SC", sans-serif';

    ctx.fillStyle = isGlass ? '#0b1020' : '#090b10';
    ctx.fillRect(0, 0, W, H);
    if (cov) {
      ctx.save();
      ctx.filter = isGlass ? 'blur(110px) saturate(2.3) brightness(0.76)' : 'blur(100px) saturate(1.9) brightness(0.55)';
      ctx.drawImage(cov, -W * 0.16, -H * 0.1, W * 1.32, H * 1.2);
      ctx.restore();
    } else {
      const g = ctx.createLinearGradient(0, 0, W, H);
      g.addColorStop(0, palette[0] || '#d96b38');
      g.addColorStop(0.55, palette[1] || '#2c5e8a');
      g.addColorStop(1, '#0b0e14');
      ctx.fillStyle = g;
      ctx.fillRect(0, 0, W, H);
    }
    if (isGlass) {
      const orbs = [[0.2, 0.22, palette[0] || '#56c2ff'], [0.85, 0.36, palette[1] || '#ff8b6b'], [0.3, 0.82, palette[2] || '#4fd1c5']];
      orbs.forEach(([ox, oy, col]) => {
        const rg = ctx.createRadialGradient(W * ox, H * oy, 10, W * ox, H * oy, W * 0.62);
        rg.addColorStop(0, col); rg.addColorStop(1, 'rgba(10,16,30,0)');
        ctx.save(); ctx.globalAlpha = 0.42; ctx.fillStyle = rg; ctx.fillRect(0, 0, W, H); ctx.restore();
      });
    }
    const scrim = ctx.createLinearGradient(0, 0, 0, H);
    scrim.addColorStop(0, isGlass ? 'rgba(10,14,26,0.22)' : 'rgba(6,8,12,0.42)');
    scrim.addColorStop(0.45, isGlass ? 'rgba(255,255,255,0.04)' : 'rgba(6,8,12,0.16)');
    scrim.addColorStop(1, isGlass ? 'rgba(6,10,20,0.62)' : 'rgba(6,8,12,0.84)');
    ctx.fillStyle = scrim;
    ctx.fillRect(0, 0, W, H);

    // Header
    ctx.fillStyle = 'rgba(255,255,255,0.84)';
    ctx.font = `600 ${Math.round(30 * sc)}px ${sans}`;
    ctx.fillText(clipText(ctx, `飞牛音乐 · ${report.year} 年度听歌总结`, contentW * 0.72), padX, topY);
    ctx.textAlign = 'right';
    ctx.fillText(clipText(ctx, report.user_name || '我', contentW * 0.26), W - padX, topY);
    ctx.textAlign = 'left';

    // Glass outer lens card (Liquid Glass signature)
    if (isGlass) {
      const lx = padX - Math.round(24 * sc), ly = topY + Math.round(innerH * 0.045);
      const lw = contentW + Math.round(48 * sc), lh = Math.round(innerH * 0.845);
      ctx.save();
      roundRectPath(ctx, lx, ly, lw, lh, Math.round(52 * sc));
      ctx.fillStyle = 'rgba(255,255,255,0.13)';
      ctx.fill();
      ctx.lineWidth = Math.round(2.5 * sc);
      const rim = ctx.createLinearGradient(lx, ly, lx + lw, ly + lh);
      rim.addColorStop(0, 'rgba(255,255,255,0.68)');
      rim.addColorStop(0.45, 'rgba(255,255,255,0.18)');
      rim.addColorStop(1, 'rgba(175,232,255,0.42)');
      ctx.strokeStyle = rim;
      ctx.stroke();
      ctx.restore();
    }

    // Hero Album Cover
    const covSize = Math.round(Math.min(contentW * 0.56, innerH * 0.28));
    const covX = (W - covSize) / 2, covY = topY + Math.round(innerH * 0.088);
    if (isGlass) {
      ctx.save();
      roundRectPath(ctx, covX - Math.round(14 * sc), covY - Math.round(14 * sc), covSize + Math.round(28 * sc), covSize + Math.round(28 * sc), Math.round(42 * sc));
      ctx.fillStyle = 'rgba(255,255,255,0.22)'; ctx.fill();
      ctx.strokeStyle = 'rgba(255,255,255,0.52)'; ctx.lineWidth = 2; ctx.stroke();
      ctx.restore();
    }
    ctx.save();
    ctx.shadowColor = 'rgba(0,0,0,0.55)'; ctx.shadowBlur = Math.round(64 * sc); ctx.shadowOffsetY = Math.round(24 * sc);
    drawCoverArt(ctx, cov, covX, covY, covSize, Math.round(32 * sc), 0);
    ctx.restore();

    const titleY = covY + covSize + Math.round(innerH * 0.055);
    ctx.textAlign = 'center';
    ctx.fillStyle = isGlass ? '#d8f0ff' : 'rgba(255,255,255,0.74)';
    ctx.font = `600 ${Math.round(28 * sc)}px ${sans}`;
    ctx.fillText('年度专辑 No.1', W / 2, titleY);
    ctx.fillStyle = '#ffffff';
    ctx.font = `800 ${Math.round(52 * sc)}px ${sans}`;
    ctx.fillText(clipText(ctx, topAlb.name || '暂无专辑', contentW - Math.round(24 * sc)), W / 2, titleY + Math.round(66 * sc));
    ctx.fillStyle = 'rgba(255,255,255,0.82)';
    ctx.font = `500 ${Math.round(32 * sc)}px ${sans}`;
    ctx.fillText(clipText(ctx, `${topAlb.artist || ''} · ${topAlb.plays || 0} 次播放`, contentW - Math.round(24 * sc)), W / 2, titleY + Math.round(118 * sc));
    ctx.textAlign = 'left';

    const listTop = topY + Math.round(innerH * 0.51);
    ctx.strokeStyle = isGlass ? 'rgba(255,255,255,0.26)' : 'rgba(255,255,255,0.2)';
    ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(padX, listTop - Math.round(48 * sc)); ctx.lineTo(W - padX, listTop - Math.round(48 * sc)); ctx.stroke();

    drawTwoColLists(ctx, padX, listTop, contentW, sc, {
      headColor: isGlass ? '#d8f0ff' : 'rgba(255,255,255,0.68)', headFont: sans,
      numColor: 'rgba(255,255,255,0.58)', numFont: sans,
      itemColor: '#ffffff', itemFont: sans, cn: false,
      leftTitle: 'TOP 5 歌手', leftRows: (report.top_artists || []).map(x => x.name),
      rightTitle: 'TOP 5 单曲', rightRows: (report.top_tracks || []).map(x => x.title),
    });

    const statY = topY + Math.round(innerH * 0.77);
    ctx.beginPath(); ctx.moveTo(padX, statY - Math.round(44 * sc)); ctx.lineTo(W - padX, statY - Math.round(44 * sc)); ctx.stroke();
    ctx.fillStyle = 'rgba(255,255,255,0.72)'; ctx.font = `500 ${Math.round(26 * sc)}px ${sans}`;
    ctx.fillText('年度时长', padX, statY);
    ctx.fillStyle = '#ffffff'; ctx.font = `800 ${Math.round(56 * sc)}px ${sans}`;
    ctx.fillText(clipText(ctx, `${Number(s.total_minutes || 0).toLocaleString()} 分钟`, contentW * 0.56), padX, statY + Math.round(68 * sc));

    const gText = (report.top_genres || []).slice(0, 2).map(g => g.name).join(' / ') || '音乐';
    ctx.textAlign = 'right';
    ctx.fillStyle = 'rgba(255,255,255,0.72)'; ctx.font = `500 ${Math.round(26 * sc)}px ${sans}`;
    ctx.fillText('年度曲风', W - padX, statY);
    ctx.fillStyle = isGlass ? '#d8f0ff' : '#ffffff'; ctx.font = `700 ${Math.round(46 * sc)}px ${sans}`;
    ctx.fillText(clipText(ctx, gText, contentW * 0.42), W - padX, statY + Math.round(64 * sc));

    ctx.textAlign = 'left';
    ctx.fillStyle = 'rgba(255,255,255,0.68)'; ctx.font = `500 ${Math.round(26 * sc)}px ${sans}`;
    ctx.fillText(clipText(ctx, `${s.active_days || 0} 天陪伴 · ${s.unique_albums || 0} 张专辑`, contentW * 0.7), padX, botY);
    ctx.textAlign = 'right';
    ctx.fillText(`${report.year} ${isGlass ? 'LIQUID GLASS' : 'REPLAY'}`, W - padX, botY);
    ctx.textAlign = 'left';
  }

  function drawFilmPoster(ctx, W, H, report, imgs) {
    const m = metrics(W, H), { sc, padX, contentW, topY, botY, innerH } = m;
    const s = report.summary || {}, grid = (report.four_grid || []).slice(0, 4);
    const serif = '"Songti SC", Georgia, serif', sans = '-apple-system, "PingFang SC", sans-serif';

    ctx.fillStyle = '#f4f0e8'; ctx.fillRect(0, 0, W, H);
    ctx.fillStyle = '#161513'; ctx.font = `700 ${Math.round(50 * sc)}px ${serif}`;
    ctx.fillText(clipText(ctx, `${report.year} 年度音乐四格`, contentW * 0.66), padX, topY + Math.round(16 * sc));
    ctx.textAlign = 'right';
    ctx.fillStyle = '#5c574f'; ctx.font = `600 ${Math.round(28 * sc)}px ${sans}`;
    ctx.fillText(clipText(ctx, `${report.user_name || '我'} · ${s.total_hours || 0} HRS`, contentW * 0.34), W - padX, topY + Math.round(14 * sc));
    ctx.textAlign = 'left';

    const ruleTop = topY + Math.round(52 * sc);
    ctx.strokeStyle = '#161513'; ctx.lineWidth = Math.round(4 * sc);
    ctx.beginPath(); ctx.moveTo(padX, ruleTop); ctx.lineTo(W - padX, ruleTop); ctx.stroke();

    const gap = Math.round(32 * sc), cardW = (contentW - gap) / 2;
    const imgPad = Math.round(18 * sc), imgS = cardW - imgPad * 2;
    const cardH = imgS + Math.round(164 * sc);
    const gridStartY = ruleTop + Math.round(Math.max(36 * sc, (innerH - cardH * 2 - gap - 290 * sc) * 0.38));

    grid.forEach((cell, i) => {
      const col = i % 2, row = Math.floor(i / 2);
      const x = padX + col * (cardW + gap), y = gridStartY + row * (cardH + gap);
      ctx.save();
      ctx.shadowColor = 'rgba(22,21,19,0.12)'; ctx.shadowBlur = Math.round(26 * sc); ctx.shadowOffsetY = Math.round(10 * sc);
      ctx.fillStyle = '#ffffff'; ctx.fillRect(x, y, cardW, cardH);
      ctx.restore();
      ctx.strokeStyle = 'rgba(22,21,19,0.12)'; ctx.lineWidth = 2; ctx.strokeRect(x, y, cardW, cardH);

      drawCoverArt(ctx, imgs[i], x + imgPad, y + imgPad, imgS, 4, i);
      ctx.fillStyle = '#d8341b'; ctx.font = `700 ${Math.round(26 * sc)}px ${sans}`;
      ctx.fillText(clipText(ctx, cell.tag || '', imgS), x + imgPad, y + imgPad + imgS + Math.round(44 * sc));
      ctx.fillStyle = '#161513'; ctx.font = `700 ${Math.round(33 * sc)}px ${serif}`;
      ctx.fillText(clipText(ctx, cell.title || '', imgS), x + imgPad, y + imgPad + imgS + Math.round(90 * sc));
      ctx.fillStyle = '#67625a'; ctx.font = `500 ${Math.round(24 * sc)}px ${sans}`;
      ctx.fillText(clipText(ctx, cell.sub || '', imgS), x + imgPad, y + imgPad + imgS + Math.round(128 * sc));
    });

    const footRule = botY - Math.round(196 * sc);
    ctx.strokeStyle = '#161513'; ctx.lineWidth = Math.round(4 * sc);
    ctx.beginPath(); ctx.moveTo(padX, footRule); ctx.lineTo(W - padX, footRule); ctx.stroke();

    ctx.fillStyle = '#5c574f'; ctx.font = `500 ${Math.round(26 * sc)}px ${sans}`;
    ctx.fillText('年度挚爱歌手', padX, footRule + Math.round(54 * sc));
    const artists3 = (report.top_artists || []).slice(0, 3).map(a => a.name).join(' · ');
    ctx.fillStyle = '#161513'; ctx.font = `700 ${Math.round(42 * sc)}px ${serif}`;
    ctx.fillText(clipText(ctx, artists3 || '—', contentW - Math.round(140 * sc)), padX, footRule + Math.round(118 * sc));
    ctx.fillStyle = '#5c574f'; ctx.font = `500 ${Math.round(26 * sc)}px ${sans}`;
    const g0 = (report.top_genres || [])[0]?.name || '音乐';
    ctx.fillText(clipText(ctx, `${s.active_days || 0} 天陪伴 · 最长连续 ${s.longest_streak || 0} 天 · ${g0}`, contentW - Math.round(140 * sc)), padX, botY);

    ctx.textAlign = 'right';
    ctx.fillStyle = '#d8341b'; ctx.font = `700 ${Math.round(92 * sc)}px ${serif}`;
    ctx.fillText(String(report.year || 2026).slice(-2), W - padX, botY - Math.round(8 * sc));
    ctx.textAlign = 'left';
  }

  function drawCeladonPoster(ctx, W, H, report, imgs) {
    const m = metrics(W, H), { sc, padX, contentW, topY, botY, innerH } = m;
    const s = report.summary || {}, topAr = (report.top_artists || [])[0] || {}, topTr = (report.top_tracks || [])[0] || {};
    const serif = '"Songti SC", Georgia, serif', sans = '-apple-system, "PingFang SC", sans-serif';

    const bg = ctx.createLinearGradient(0, 0, W, H);
    bg.addColorStop(0, '#cce1d9'); bg.addColorStop(0.5, '#b4d2c7'); bg.addColorStop(1, '#98beb2');
    ctx.fillStyle = bg; ctx.fillRect(0, 0, W, H);

    ctx.strokeStyle = 'rgba(20,42,40,0.14)'; ctx.lineWidth = Math.round(2.4 * sc);
    ctx.beginPath();
    ctx.moveTo(0, H * 0.2); ctx.lineTo(W * 0.2, H * 0.25); ctx.lineTo(W * 0.34, H * 0.22); ctx.lineTo(W * 0.56, H * 0.29); ctx.lineTo(W, H * 0.33);
    ctx.moveTo(W * 0.34, H * 0.22); ctx.lineTo(W * 0.24, H * 0.46); ctx.lineTo(W * 0.1, H * 0.58);
    ctx.stroke();
    ctx.strokeStyle = 'rgba(166,123,34,0.48)'; ctx.lineWidth = Math.round(3.6 * sc);
    ctx.beginPath();
    ctx.moveTo(0, H * 0.72); ctx.lineTo(W * 0.26, H * 0.68); ctx.lineTo(W * 0.52, H * 0.74); ctx.lineTo(W * 0.8, H * 0.69); ctx.lineTo(W, H * 0.75);
    ctx.stroke();

    ctx.fillStyle = '#1b3e3a'; ctx.font = `700 ${Math.round(30 * sc)}px ${serif}`;
    ctx.fillText(clipText(ctx, `天青开片 · ${report.year} 听歌志`, contentW * 0.72), padX, topY);
    ctx.textAlign = 'right';
    ctx.fillText(clipText(ctx, report.user_name || '我', contentW * 0.26), W - padX, topY);
    ctx.textAlign = 'left';

    const frameS = Math.round(Math.min(contentW * 0.56, innerH * 0.27));
    const fx = (W - frameS) / 2, fy = topY + Math.round(innerH * 0.065);
    ctx.save();
    ctx.shadowColor = 'rgba(20,42,40,0.24)'; ctx.shadowBlur = Math.round(48 * sc); ctx.shadowOffsetY = Math.round(20 * sc);
    ctx.fillStyle = 'rgba(248,246,238,0.95)';
    roundRectPath(ctx, fx, fy, frameS, frameS, Math.round(28 * sc)); ctx.fill();
    ctx.restore();
    const fp = Math.round(20 * sc);
    drawCoverArt(ctx, imgs[0], fx + fp, fy + fp, frameS - fp * 2, Math.round(16 * sc), 0);

    const ty = fy + frameS + Math.round(innerH * 0.05);
    ctx.textAlign = 'center';
    ctx.fillStyle = '#7a540d'; ctx.font = `700 ${Math.round(28 * sc)}px ${serif}`;
    ctx.fillText('年度挚爱歌手', W / 2, ty);
    ctx.fillStyle = '#142a28'; ctx.font = `700 ${Math.round(62 * sc)}px ${serif}`;
    ctx.fillText(clipText(ctx, topAr.name || '—', contentW), W / 2, ty + Math.round(74 * sc));
    ctx.fillStyle = '#294d48'; ctx.font = `500 ${Math.round(30 * sc)}px ${serif}`;
    const shortTrack = clipText(ctx, topTr.title || '—', contentW * 0.46);
    ctx.fillText(clipText(ctx, `相伴 ${topAr.hours || 0} 小时 · 年度之歌《${shortTrack}》`, contentW * 0.94), W / 2, ty + Math.round(130 * sc));
    ctx.textAlign = 'left';

    const listTop = topY + Math.round(innerH * 0.51);
    ctx.strokeStyle = 'rgba(20,42,40,0.22)'; ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(padX, listTop - Math.round(48 * sc)); ctx.lineTo(W - padX, listTop - Math.round(48 * sc)); ctx.stroke();

    drawTwoColLists(ctx, padX, listTop, contentW, sc, {
      headColor: '#7a540d', headFont: serif,
      numColor: '#365c57', numFont: serif,
      itemColor: '#142a28', itemFont: sans, cn: true,
      leftTitle: 'TOP 5 歌手', leftRows: (report.top_artists || []).map(x => x.name),
      rightTitle: 'TOP 5 专辑', rightRows: (report.top_albums || []).map(x => x.name),
    });

    const statY = topY + Math.round(innerH * 0.77);
    ctx.beginPath(); ctx.moveTo(padX, statY - Math.round(44 * sc)); ctx.lineTo(W - padX, statY - Math.round(44 * sc)); ctx.stroke();
    ctx.fillStyle = '#294d48'; ctx.font = `500 ${Math.round(26 * sc)}px ${serif}`;
    ctx.fillText('年度聆听', padX, statY);
    ctx.fillStyle = '#142a28'; ctx.font = `700 ${Math.round(58 * sc)}px ${serif}`;
    ctx.fillText(clipText(ctx, `${s.total_hours || 0} 小时`, contentW * 0.5), padX, statY + Math.round(70 * sc));

    ctx.textAlign = 'right';
    ctx.fillStyle = '#294d48'; ctx.font = `500 ${Math.round(26 * sc)}px ${serif}`;
    ctx.fillText('年度人格', W - padX, statY);
    ctx.fillStyle = '#7a540d'; ctx.font = `700 ${Math.round(44 * sc)}px ${serif}`;
    ctx.fillText(clipText(ctx, s.persona || '深夜独行', contentW * 0.46), W - padX, statY + Math.round(66 * sc));

    ctx.textAlign = 'left';
    ctx.fillStyle = '#264a46'; ctx.font = `500 ${Math.round(26 * sc)}px ${serif}`;
    ctx.fillText(clipText(ctx, `${s.active_days || 0} 天相伴 · ${s.unique_albums || 0} 张唱片`, contentW * 0.72), padX, botY);
    ctx.textAlign = 'right';
    ctx.fillStyle = '#7a540d'; ctx.font = `700 ${Math.round(28 * sc)}px ${serif}`;
    ctx.fillText('飞牛音乐', W - padX, botY);
    ctx.textAlign = 'left';
  }

  async function exportPoster(report, skin, palette) {
    const dim = detectPosterSize();
    const urls = skin === 'film'
      ? (report.four_grid || []).slice(0, 4).map(c => c.cover_url)
      : [skin === 'celadon' ? ((report.top_artists || [])[0]?.cover_url || (report.top_albums || [])[0]?.cover_url) : ((report.top_albums || [])[0]?.cover_url || '')];
    const imgs = await Promise.all(urls.map(loadImg));
    const canvas = document.createElement('canvas');
    canvas.width = dim.w;
    canvas.height = dim.h;
    const ctx = canvas.getContext('2d');

    if (skin === 'film') drawFilmPoster(ctx, dim.w, dim.h, report, imgs);
    else if (skin === 'celadon') drawCeladonPoster(ctx, dim.w, dim.h, report, imgs);
    else drawFluidOrGlassPoster(ctx, dim.w, dim.h, report, imgs, palette || [], skin === 'glass');

    const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/png'));
    if (!blob) throw new Error('海报生成失败');
    const filename = `fnmusic-${report.year || 2026}-${skin}-${dim.w}x${dim.h}.png`;
    const file = typeof File === 'function' ? new File([blob], filename, { type: 'image/png' }) : null;
    if (file && navigator.canShare && navigator.canShare({ files: [file] })) {
      try {
        await navigator.share({ files: [file], title: `${report.year} 年度听歌总结` });
        return { shared: true, filename, dim };
      } catch (err) {
        if (err && err.name === 'AbortError') return { cancelled: true, filename, dim };
      }
    }
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
    return { downloaded: true, filename, dim };
  }

  window.YearReviewPoster = { exportPoster, detectPosterSize };
})();
