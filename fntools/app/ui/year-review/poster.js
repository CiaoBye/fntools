/* 飞牛音乐年度听歌总结 · 纯本机 Canvas 1080×1920 三风格分享海报导出（零外网依赖） */
(function () {
  'use strict';

  const W = 1080, H = 1920;
  const CN_NUM = ['一', '二', '三', '四', '五'];

  function loadImg(url) {
    if (!url) return Promise.resolve(null);
    return new Promise((resolve) => {
      const img = new Image();
      img.decoding = 'async';
      img.onload = () => resolve(img);
      img.onerror = () => resolve(null);
      img.src = url;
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
      const sx = (img.naturalWidth - side) / 2;
      const sy = (img.naturalHeight - side) / 2;
      ctx.drawImage(img, sx, sy, side, side, x, y, size, size);
    } else {
      const hues = ['#d96b38', '#2f6f65', '#325a9c', '#8b3e2f', '#5b4c7a'];
      const g = ctx.createLinearGradient(x, y, x + size, y + size);
      g.addColorStop(0, hues[(fallbackSeed || 0) % hues.length]);
      g.addColorStop(1, '#12151c');
      ctx.fillStyle = g;
      ctx.fillRect(x, y, size, size);
      ctx.strokeStyle = 'rgba(255,255,255,0.28)';
      ctx.lineWidth = 4;
      ctx.beginPath();
      ctx.arc(x + size / 2, y + size / 2, size * 0.28, 0, Math.PI * 2);
      ctx.stroke();
    }
    ctx.restore();
  }

  function clipText(ctx, text, maxW) {
    const raw = String(text || '');
    if (ctx.measureText(raw).width <= maxW) return raw;
    let lo = 0, hi = raw.length;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (ctx.measureText(raw.slice(0, mid) + '…').width <= maxW) lo = mid;
      else hi = mid - 1;
    }
    return raw.slice(0, Math.max(1, lo)) + '…';
  }

  function drawFluidPoster(ctx, report, imgs, palette) {
    const s = report.summary || {};
    const topAlb = (report.top_albums || [])[0] || {};
    const cov = imgs[0] || null;

    ctx.fillStyle = '#090b10';
    ctx.fillRect(0, 0, W, H);
    if (cov) {
      ctx.save();
      ctx.filter = 'blur(96px) saturate(1.9) brightness(0.54)';
      ctx.drawImage(cov, -160, -160, W + 320, H + 320);
      ctx.restore();
    } else {
      const g = ctx.createLinearGradient(0, 0, W, H);
      g.addColorStop(0, palette[0] || '#c86438');
      g.addColorStop(0.55, palette[1] || '#2c5e8a');
      g.addColorStop(1, '#0b0e14');
      ctx.fillStyle = g;
      ctx.fillRect(0, 0, W, H);
    }
    const scrim = ctx.createLinearGradient(0, 0, 0, H);
    scrim.addColorStop(0, 'rgba(6,8,12,0.44)');
    scrim.addColorStop(0.45, 'rgba(6,8,12,0.18)');
    scrim.addColorStop(1, 'rgba(6,8,12,0.82)');
    ctx.fillStyle = scrim;
    ctx.fillRect(0, 0, W, H);

    ctx.fillStyle = 'rgba(255,255,255,0.78)';
    ctx.font = '600 32px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(`飞牛音乐 · ${report.year} 年度听歌总结`, 84, 118);
    ctx.textAlign = 'right';
    ctx.fillText(report.user_name || '我', W - 84, 118);
    ctx.textAlign = 'left';

    const covSize = 510, covX = (W - covSize) / 2, covY = 200;
    ctx.save();
    ctx.shadowColor = 'rgba(0,0,0,0.58)';
    ctx.shadowBlur = 72;
    ctx.shadowOffsetY = 26;
    drawCoverArt(ctx, cov, covX, covY, covSize, 36, 0);
    ctx.restore();

    ctx.textAlign = 'center';
    ctx.fillStyle = 'rgba(255,255,255,0.74)';
    ctx.font = '500 30px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText('年度专辑 No.1', W / 2, 784);
    ctx.fillStyle = '#ffffff';
    ctx.font = '800 56px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(clipText(ctx, topAlb.name || '暂无专辑', W - 160), W / 2, 856);
    ctx.fillStyle = 'rgba(255,255,255,0.82)';
    ctx.font = '500 34px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(`${topAlb.artist || ''} · ${topAlb.plays || 0} 次播放`, W / 2, 912);
    ctx.textAlign = 'left';

    ctx.strokeStyle = 'rgba(255,255,255,0.22)';
    ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(84, 984); ctx.lineTo(W - 84, 984); ctx.stroke();

    const colW = (W - 220) / 2;
    const drawList = (title, rows, x0) => {
      ctx.fillStyle = 'rgba(255,255,255,0.64)';
      ctx.font = '700 28px -apple-system, "PingFang SC", sans-serif';
      ctx.fillText(title, x0, 1052);
      rows.slice(0, 5).forEach((label, idx) => {
        const y = 1122 + idx * 72;
        ctx.fillStyle = 'rgba(255,255,255,0.56)';
        ctx.font = '600 32px -apple-system, "PingFang SC", sans-serif';
        ctx.fillText(String(idx + 1), x0, y);
        ctx.fillStyle = '#ffffff';
        ctx.font = '700 36px -apple-system, "PingFang SC", sans-serif';
        ctx.fillText(clipText(ctx, label, colW - 44), x0 + 42, y);
      });
    };
    drawList('TOP 5 歌手', (report.top_artists || []).map(x => x.name), 84);
    drawList('TOP 5 单曲', (report.top_tracks || []).map(x => x.title), 84 + colW + 52);

    ctx.beginPath(); ctx.moveTo(84, 1528); ctx.lineTo(W - 84, 1528); ctx.stroke();
    ctx.fillStyle = 'rgba(255,255,255,0.7)';
    ctx.font = '500 28px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText('年度时长', 84, 1592);
    ctx.fillStyle = '#ffffff';
    ctx.font = '800 62px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(`${Number(s.total_minutes || 0).toLocaleString()} 分钟`, 84, 1668);

    const gText = (report.top_genres || []).slice(0, 2).map(g => g.name).join(' / ') || '音乐';
    ctx.textAlign = 'right';
    ctx.fillStyle = 'rgba(255,255,255,0.7)';
    ctx.font = '500 28px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText('年度曲风', W - 84, 1592);
    ctx.fillStyle = '#ffffff';
    ctx.font = '700 50px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(clipText(ctx, gText, 380), W - 84, 1664);

    ctx.textAlign = 'left';
    ctx.fillStyle = 'rgba(255,255,255,0.64)';
    ctx.font = '500 28px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(`${s.active_days || 0} 天陪伴 · ${s.unique_albums || 0} 张专辑`, 84, 1820);
    ctx.textAlign = 'right';
    ctx.fillText(`${report.year} REPLAY`, W - 84, 1820);
    ctx.textAlign = 'left';
  }

  function drawFilmPoster(ctx, report, imgs) {
    const s = report.summary || {};
    const grid = (report.four_grid || []).slice(0, 4);

    ctx.fillStyle = '#f4f0e8';
    ctx.fillRect(0, 0, W, H);
    ctx.fillStyle = '#161513';
    ctx.font = '700 52px "Songti SC", Georgia, serif';
    ctx.fillText(`${report.year} 年度音乐四格`, 74, 134);
    ctx.textAlign = 'right';
    ctx.fillStyle = '#5c574f';
    ctx.font = '600 30px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText(`${report.user_name || '我'} · ${s.total_hours || 0} HRS`, W - 74, 132);
    ctx.textAlign = 'left';

    ctx.strokeStyle = '#161513';
    ctx.lineWidth = 4;
    ctx.beginPath(); ctx.moveTo(74, 174); ctx.lineTo(W - 74, 174); ctx.stroke();

    const gap = 36, cardW = (W - 148 - gap) / 2, cardH = 612;
    grid.forEach((cell, i) => {
      const col = i % 2, row = Math.floor(i / 2);
      const x = 74 + col * (cardW + gap);
      const y = 224 + row * (cardH + gap);
      ctx.save();
      ctx.shadowColor = 'rgba(22,21,19,0.12)';
      ctx.shadowBlur = 28;
      ctx.shadowOffsetY = 12;
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(x, y, cardW, cardH);
      ctx.restore();
      ctx.strokeStyle = 'rgba(22,21,19,0.12)';
      ctx.lineWidth = 2;
      ctx.strokeRect(x, y, cardW, cardH);

      const pad = 20, imgS = cardW - pad * 2;
      drawCoverArt(ctx, imgs[i], x + pad, y + pad, imgS, 4, i);

      ctx.fillStyle = '#d8341b';
      ctx.font = '700 28px -apple-system, "PingFang SC", sans-serif';
      ctx.fillText(cell.tag || '', x + pad, y + pad + imgS + 48);
      ctx.fillStyle = '#161513';
      ctx.font = '700 36px "Songti SC", Georgia, serif';
      ctx.fillText(clipText(ctx, cell.title || '', imgS), x + pad, y + pad + imgS + 98);
      ctx.fillStyle = '#67625a';
      ctx.font = '500 26px -apple-system, "PingFang SC", sans-serif';
      ctx.fillText(clipText(ctx, cell.sub || '', imgS), x + pad, y + pad + imgS + 140);
    });

    const footY = 1546;
    ctx.strokeStyle = '#161513';
    ctx.lineWidth = 4;
    ctx.beginPath(); ctx.moveTo(74, footY); ctx.lineTo(W - 74, footY); ctx.stroke();

    ctx.fillStyle = '#5c574f';
    ctx.font = '500 28px -apple-system, "PingFang SC", sans-serif';
    ctx.fillText('年度挚爱歌手', 74, footY + 62);
    const artists3 = (report.top_artists || []).slice(0, 3).map(a => a.name).join(' · ');
    ctx.fillStyle = '#161513';
    ctx.font = '700 46px "Songti SC", Georgia, serif';
    ctx.fillText(clipText(ctx, artists3 || '—', W - 260), 74, footY + 132);
    ctx.fillStyle = '#5c574f';
    ctx.font = '500 28px -apple-system, "PingFang SC", sans-serif';
    const g0 = (report.top_genres || [])[0]?.name || '音乐';
    ctx.fillText(`${s.active_days || 0} 天陪伴 · 最长连续 ${s.longest_streak || 0} 天 · ${g0}`, 74, footY + 194);

    ctx.textAlign = 'right';
    ctx.fillStyle = '#d8341b';
    ctx.font = '700 96px "Songti SC", Georgia, serif';
    ctx.fillText(String(report.year || 2026).slice(-2), W - 74, footY + 168);
    ctx.textAlign = 'left';
  }

  function drawCeladonPoster(ctx, report, imgs) {
    const s = report.summary || {};
    const topAr = (report.top_artists || [])[0] || {};
    const topTr = (report.top_tracks || [])[0] || {};

    const bg = ctx.createLinearGradient(0, 0, W, H);
    bg.addColorStop(0, '#cce1d9');
    bg.addColorStop(0.5, '#b4d2c7');
    bg.addColorStop(1, '#98beb2');
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, W, H);

    ctx.strokeStyle = 'rgba(20,42,40,0.14)';
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    ctx.moveTo(0, 360); ctx.lineTo(200, 460); ctx.lineTo(340, 410); ctx.lineTo(560, 560); ctx.lineTo(780, 500); ctx.lineTo(W, 640);
    ctx.moveTo(340, 410); ctx.lineTo(260, 820); ctx.lineTo(120, 1060);
    ctx.stroke();
    ctx.strokeStyle = 'rgba(166,123,34,0.48)';
    ctx.lineWidth = 4;
    ctx.beginPath();
    ctx.moveTo(0, 1410); ctx.lineTo(260, 1320); ctx.lineTo(520, 1450); ctx.lineTo(800, 1350); ctx.lineTo(W, 1480);
    ctx.stroke();

    ctx.fillStyle = '#1b3e3a';
    ctx.font = '700 32px "Songti SC", Georgia, serif';
    ctx.fillText(`天青开片 · ${report.year} 听歌志`, 84, 118);
    ctx.textAlign = 'right';
    ctx.fillText(report.user_name || '我', W - 84, 118);
    ctx.textAlign = 'left';

    const frameS = 500, fx = (W - frameS) / 2, fy = 200;
    ctx.save();
    ctx.shadowColor = 'rgba(20,42,40,0.24)';
    ctx.shadowBlur = 54;
    ctx.shadowOffsetY = 22;
    ctx.fillStyle = 'rgba(248,246,238,0.94)';
    roundRectPath(ctx, fx, fy, frameS, frameS, 28);
    ctx.fill();
    ctx.restore();
    drawCoverArt(ctx, imgs[0], fx + 22, fy + 22, frameS - 44, 18, 0);

    ctx.textAlign = 'center';
    ctx.fillStyle = '#7a540d';
    ctx.font = '700 30px "Songti SC", Georgia, serif';
    ctx.fillText('年度挚爱歌手', W / 2, 774);
    ctx.fillStyle = '#142a28';
    ctx.font = '700 66px "Songti SC", Georgia, serif';
    ctx.fillText(clipText(ctx, topAr.name || '—', W - 160), W / 2, 858);
    ctx.fillStyle = '#294d48';
    ctx.font = '500 34px "Songti SC", Georgia, serif';
    ctx.fillText(`相伴 ${topAr.hours || 0} 小时 · 年度之歌《${topTr.title || '—'}》`, W / 2, 916);
    ctx.textAlign = 'left';

    ctx.strokeStyle = 'rgba(20,42,40,0.22)';
    ctx.lineWidth = 2;
    ctx.beginPath(); ctx.moveTo(84, 988); ctx.lineTo(W - 84, 988); ctx.stroke();

    const colW = (W - 220) / 2;
    const drawCnList = (title, rows, x0) => {
      ctx.fillStyle = '#7a540d';
      ctx.font = '700 28px "Songti SC", Georgia, serif';
      ctx.fillText(title, x0, 1054);
      rows.slice(0, 5).forEach((label, idx) => {
        const y = 1126 + idx * 72;
        ctx.fillStyle = '#365c57';
        ctx.font = '600 30px "Songti SC", Georgia, serif';
        ctx.fillText(CN_NUM[idx] || String(idx + 1), x0, y);
        ctx.fillStyle = '#142a28';
        ctx.font = '700 36px -apple-system, "PingFang SC", sans-serif';
        ctx.fillText(clipText(ctx, label, colW - 52), x0 + 50, y);
      });
    };
    drawCnList('TOP 5 歌手', (report.top_artists || []).map(x => x.name), 84);
    drawCnList('TOP 5 专辑', (report.top_albums || []).map(x => x.name), 84 + colW + 52);

    ctx.beginPath(); ctx.moveTo(84, 1532); ctx.lineTo(W - 84, 1532); ctx.stroke();
    ctx.fillStyle = '#294d48';
    ctx.font = '500 28px "Songti SC", Georgia, serif';
    ctx.fillText('年度聆听', 84, 1596);
    ctx.fillStyle = '#142a28';
    ctx.font = '700 62px "Songti SC", Georgia, serif';
    ctx.fillText(`${s.total_hours || 0} 小时`, 84, 1672);

    ctx.textAlign = 'right';
    ctx.fillStyle = '#294d48';
    ctx.font = '500 28px "Songti SC", Georgia, serif';
    ctx.fillText('年度人格', W - 84, 1596);
    ctx.fillStyle = '#7a540d';
    ctx.font = '700 48px "Songti SC", Georgia, serif';
    ctx.fillText(clipText(ctx, s.persona || '深夜独行', 420), W - 84, 1668);

    ctx.textAlign = 'left';
    ctx.fillStyle = '#264a46';
    ctx.font = '500 28px "Songti SC", Georgia, serif';
    ctx.fillText(`${s.active_days || 0} 天相伴 · ${s.unique_albums || 0} 张唱片`, 84, 1820);
    ctx.textAlign = 'right';
    ctx.fillStyle = '#7a540d';
    ctx.font = '700 30px "Songti SC", Georgia, serif';
    ctx.fillText('飞牛音乐', W - 84, 1820);
    ctx.textAlign = 'left';
  }

  async function exportPoster(report, skin, palette) {
    const urls = skin === 'film'
      ? (report.four_grid || []).slice(0, 4).map(c => c.cover_url)
      : [skin === 'celadon' ? ((report.top_artists || [])[0]?.cover_url || (report.top_albums || [])[0]?.cover_url) : ((report.top_albums || [])[0]?.cover_url || '')];
    const imgs = await Promise.all(urls.map(loadImg));
    const canvas = document.createElement('canvas');
    canvas.width = W;
    canvas.height = H;
    const ctx = canvas.getContext('2d');

    if (skin === 'film') drawFilmPoster(ctx, report, imgs);
    else if (skin === 'celadon') drawCeladonPoster(ctx, report, imgs);
    else drawFluidPoster(ctx, report, imgs, palette || []);

    const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/png'));
    if (!blob) throw new Error('海报生成失败');
    const filename = `fnmusic-${report.year || 2026}-${skin}.png`;
    const file = typeof File === 'function' ? new File([blob], filename, { type: 'image/png' }) : null;
    if (file && navigator.canShare && navigator.canShare({ files: [file] })) {
      try {
        await navigator.share({ files: [file], title: `${report.year} 年度听歌总结` });
        return { shared: true, filename };
      } catch (err) {
        if (err && err.name === 'AbortError') return { cancelled: true, filename };
      }
    }
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
    return { downloaded: true, filename };
  }

  window.YearReviewPoster = { exportPoster };
})();
