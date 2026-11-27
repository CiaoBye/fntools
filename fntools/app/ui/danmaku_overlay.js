/* FnTools 飞牛影视弹幕脚本
 *
 * 由补丁「影视弹幕」写入影视静态目录（/v/static/fntools-danmaku.js），并在 index.html
 * 挂一个同源的 <script> 标签载入。脚本与影视页面同源，所以 HTTP、HTTPS、反向代理、
 * FN Connect、App 内嵌网页都能加载，不依赖 FnTools 面板端口。
 *
 * 在播放页（/v/video/<guid>）上：
 *   1. 用页面自己的登录 token 与签名读取当前条目（剧名 / 季 / 集 / 年份）；
 *   2. 读取同目录 fntools-danmaku.json 里的御坂地址，浏览器直连御坂 match 剧集、取弹幕；
 *   3. 在 <video> 画面区域上叠加 canvas 渲染。
 * 播放页可点击「弹幕」调整显示，或按 D 键开关。设置保存在当前浏览器。
 *
 * 调试入口：window.FnDanmaku.load(comments) / toggle() / set({...}) / state()
 */
(function () {
  if (window.FnDanmaku) return;

  var GUID_RE = /\/v\/video\/([0-9a-f]{32})(?:[/?#]|$)/;
  var EPISODE_RE = /^\d{1,20}$/;
  var CONFIG_URL = '/v/static/fntools-danmaku.json';
  var TOKEN_KEY = 'Trim-MC-token';

  // 影视前端的请求签名常量（与 FnTools 的 clients/media.py 同源，来自影视前端 bundle）
  var SIGN_SECRET = 'NDzZTVxnRKP8Z0jXg1VAMonaG8akvh';
  var SIGN_API_KEY = (function () {
    var b = [152, 159, 234, 234, 236, 235, 154, 237, 132, 232, 235, 157, 155, 132, 153,
             158, 158, 237, 132, 154, 159, 232, 152, 132, 239, 154, 156, 156, 154, 155,
             157, 236, 157, 155, 154, 158];
    return b.map(function (x) { return String.fromCharCode(x ^ 169); }).join('');
  })();

  // ---- MD5（请求签名需要；浏览器没有内置 MD5）-------------------------------
  function md5(str) {
    function rl(n, c) { return (n << c) | (n >>> (32 - c)); }
    function add(x, y) {
      var l = (x & 0xffff) + (y & 0xffff), m = (x >> 16) + (y >> 16) + (l >> 16);
      return (m << 16) | (l & 0xffff);
    }
    function cmn(q, a, b, x, s, t) { return add(rl(add(add(a, q), add(x, t)), s), b); }
    function ff(a, b, c, d, x, s, t) { return cmn((b & c) | (~b & d), a, b, x, s, t); }
    function gg(a, b, c, d, x, s, t) { return cmn((b & d) | (c & ~d), a, b, x, s, t); }
    function hh(a, b, c, d, x, s, t) { return cmn(b ^ c ^ d, a, b, x, s, t); }
    function ii(a, b, c, d, x, s, t) { return cmn(c ^ (b | ~d), a, b, x, s, t); }
    var utf8 = unescape(encodeURIComponent(str)), n = utf8.length, words = [], i;
    for (i = 0; i < n; i++) words[i >> 2] |= (utf8.charCodeAt(i) & 0xff) << ((i % 4) * 8);
    words[n >> 2] |= 0x80 << ((n % 4) * 8);
    words[(((n + 8) >>> 6) << 4) + 14] = n * 8;
    var a = 1732584193, b = -271733879, c = -1732584194, d = 271733878;
    for (i = 0; i < words.length; i += 16) {
      var oa = a, ob = b, oc = c, od = d, x = words.slice(i, i + 16);
      for (var k = 0; k < 16; k++) if (x[k] === undefined) x[k] = 0;
      a = ff(a, b, c, d, x[0], 7, -680876936); d = ff(d, a, b, c, x[1], 12, -389564586);
      c = ff(c, d, a, b, x[2], 17, 606105819); b = ff(b, c, d, a, x[3], 22, -1044525330);
      a = ff(a, b, c, d, x[4], 7, -176418897); d = ff(d, a, b, c, x[5], 12, 1200080426);
      c = ff(c, d, a, b, x[6], 17, -1473231341); b = ff(b, c, d, a, x[7], 22, -45705983);
      a = ff(a, b, c, d, x[8], 7, 1770035416); d = ff(d, a, b, c, x[9], 12, -1958414417);
      c = ff(c, d, a, b, x[10], 17, -42063); b = ff(b, c, d, a, x[11], 22, -1990404162);
      a = ff(a, b, c, d, x[12], 7, 1804603682); d = ff(d, a, b, c, x[13], 12, -40341101);
      c = ff(c, d, a, b, x[14], 17, -1502002290); b = ff(b, c, d, a, x[15], 22, 1236535329);
      a = gg(a, b, c, d, x[1], 5, -165796510); d = gg(d, a, b, c, x[6], 9, -1069501632);
      c = gg(c, d, a, b, x[11], 14, 643717713); b = gg(b, c, d, a, x[0], 20, -373897302);
      a = gg(a, b, c, d, x[5], 5, -701558691); d = gg(d, a, b, c, x[10], 9, 38016083);
      c = gg(c, d, a, b, x[15], 14, -660478335); b = gg(b, c, d, a, x[4], 20, -405537848);
      a = gg(a, b, c, d, x[9], 5, 568446438); d = gg(d, a, b, c, x[14], 9, -1019803690);
      c = gg(c, d, a, b, x[3], 14, -187363961); b = gg(b, c, d, a, x[8], 20, 1163531501);
      a = gg(a, b, c, d, x[13], 5, -1444681467); d = gg(d, a, b, c, x[2], 9, -51403784);
      c = gg(c, d, a, b, x[7], 14, 1735328473); b = gg(b, c, d, a, x[12], 20, -1926607734);
      a = hh(a, b, c, d, x[5], 4, -378558); d = hh(d, a, b, c, x[8], 11, -2022574463);
      c = hh(c, d, a, b, x[11], 16, 1839030562); b = hh(b, c, d, a, x[14], 23, -35309556);
      a = hh(a, b, c, d, x[1], 4, -1530992060); d = hh(d, a, b, c, x[4], 11, 1272893353);
      c = hh(c, d, a, b, x[7], 16, -155497632); b = hh(b, c, d, a, x[10], 23, -1094730640);
      a = hh(a, b, c, d, x[13], 4, 681279174); d = hh(d, a, b, c, x[0], 11, -358537222);
      c = hh(c, d, a, b, x[3], 16, -722521979); b = hh(b, c, d, a, x[6], 23, 76029189);
      a = hh(a, b, c, d, x[9], 4, -640364487); d = hh(d, a, b, c, x[12], 11, -421815835);
      c = hh(c, d, a, b, x[15], 16, 530742520); b = hh(b, c, d, a, x[2], 23, -995338651);
      a = ii(a, b, c, d, x[0], 6, -198630844); d = ii(d, a, b, c, x[7], 10, 1126891415);
      c = ii(c, d, a, b, x[14], 15, -1416354905); b = ii(b, c, d, a, x[5], 21, -57434055);
      a = ii(a, b, c, d, x[12], 6, 1700485571); d = ii(d, a, b, c, x[3], 10, -1894986606);
      c = ii(c, d, a, b, x[10], 15, -1051523); b = ii(b, c, d, a, x[1], 21, -2054922799);
      a = ii(a, b, c, d, x[8], 6, 1873313359); d = ii(d, a, b, c, x[15], 10, -30611744);
      c = ii(c, d, a, b, x[6], 15, -1560198380); b = ii(b, c, d, a, x[13], 21, 1309151649);
      a = ii(a, b, c, d, x[4], 6, -145523070); d = ii(d, a, b, c, x[11], 10, -1120210379);
      c = ii(c, d, a, b, x[2], 15, 718787259); b = ii(b, c, d, a, x[9], 21, -343485551);
      a = add(a, oa); b = add(b, ob); c = add(c, oc); d = add(d, od);
    }
    var out = '';
    [a, b, c, d].forEach(function (v) {
      for (var j = 0; j < 4; j++) out += ('0' + ((v >>> (j * 8)) & 0xff).toString(16)).slice(-2);
    });
    return out;
  }

  // 影视接口的签名：md5([SECRET, 路径, nonce, 时间戳, md5(payload), API_KEY].join('_'))；GET 无参数 payload 为空串
  function signHeader(pathname) {
    var nonce = String(100000 + Math.floor(Math.random() * 900000)), ts = String(Date.now());
    var sign = md5([SIGN_SECRET, pathname, nonce, ts, md5(''), SIGN_API_KEY].join('_'));
    return 'nonce=' + nonce + '&timestamp=' + ts + '&sign=' + sign;
  }

  function pad2(n) {
    var s = String(n);
    return s.length < 2 ? '0' + s : s;
  }

  // 条目 → 御坂能识别的文件名：剧集「剧名 S01E02」，电影「片名 (年份)」（与补丁的服务端逻辑一致）
  function buildFileName(info) {
    var kind = String(info.type || '');
    if (kind === 'Episode') {
      var title = String(info.tv_title || '').trim();
      var season = info.season_number, episode = info.episode_number;
      if (title && typeof season === 'number' && typeof episode === 'number' && episode > 0) {
        return title + ' S' + pad2(Math.max(season, 0)) + 'E' + pad2(episode);
      }
      return title || String(info.title || '').trim();
    }
    var name = String(info.title || '').trim();
    var year = String(info.release_date || info.air_date || '').slice(0, 4);
    return name && /^\d{4}$/.test(year) ? name + ' (' + year + ')' : name;
  }

  var SETTINGS_KEY = 'fntools.danmaku.settings';
  var cfg = { opacity: 0.85, speed: 1, fontSize: 24, enabled: true, density: 0 };
  var list = [];          // 按时间排序的弹幕 {t, mode, color, text}
  var cursor = 0;         // 下一条待发射弹幕的下标
  var densitySecond = -1, emittedThisSecond = 0;
  var active = [];        // 屏幕上的弹幕
  var video = null, host = null, canvas = null, ctx = null;
  var lastCssW = 0, lastCssH = 0, lastDpr = 0;
  var raf = 0, lastT = 0, lastNow = 0;
  var currentGuid = '', loadToken = 0;
  var bound = typeof WeakSet === 'function' ? new WeakSet() : null;
  var toastEl = null, toastTimer = 0;
  var controls = null, settingsButton, settingsPanel, enabledInput, opacityInput, densityInput;

  function warn(msg, err) {
    try { console.warn('[FnTools 弹幕] ' + msg, err || ''); } catch (_) {}
  }

  function updateSettings(values, persist) {
    if (!values || typeof values !== 'object') return;
    if (typeof values.enabled === 'boolean' && cfg.enabled !== values.enabled) {
      cfg.enabled = values.enabled;
      seekTo(video ? video.currentTime : 0);
    }
    if (Number.isFinite(values.opacity)) cfg.opacity = Math.min(1, Math.max(0.15, values.opacity));
    if (Number.isFinite(values.speed)) cfg.speed = Math.min(5, Math.max(0.1, values.speed));
    if (Number.isFinite(values.fontSize)) cfg.fontSize = Math.min(80, Math.max(12, values.fontSize));
    if ([0, 3, 8, 16].indexOf(values.density) !== -1) cfg.density = values.density;
    if (persist) {
      try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(cfg)); } catch (_) {}
    }
    if (controls) {
      enabledInput.checked = cfg.enabled;
      opacityInput.value = String(Math.round(cfg.opacity * 100));
      densityInput.value = String(cfg.density);
    }
  }

  try { updateSettings(JSON.parse(localStorage.getItem(SETTINGS_KEY)), false); } catch (_) {}

  function toggleDanmaku() {
    updateSettings({ enabled: !cfg.enabled }, true);
    return cfg.enabled;
  }

  function setSettingsOpen(open) {
    settingsPanel.hidden = !open;
    settingsButton.setAttribute('aria-expanded', String(open));
  }

  function attachControls() {
    if (!currentGuid || !host) return;
    if (!controls) {
      controls = document.createElement('div');
      controls.style.cssText = 'position:absolute;right:12px;top:12px;z-index:3;text-align:right;' +
        'font:14px/1.5 system-ui,sans-serif;color:#fff;';
      controls.innerHTML =
        '<button type="button" aria-expanded="false" aria-controls="fn-danmaku-settings" ' +
        'style="min-height:44px;padding:0 12px;background:#202228;border:1px solid #595b63;border-radius:8px;color:#fff;cursor:pointer">弹幕</button>' +
        '<div id="fn-danmaku-settings" hidden style="margin-top:8px;padding:10px 12px;background:#202228;border:1px solid #595b63;' +
        'border-radius:8px;text-align:left;max-width:calc(100vw - 24px);box-sizing:border-box">' +
        '<label style="display:flex;align-items:center;min-height:32px;gap:8px"><input type="checkbox">显示弹幕</label>' +
        '<label style="display:flex;align-items:center;min-height:40px;gap:8px">透明度 ' +
        '<input type="range" min="15" max="100" step="5" style="width:100px"></label>' +
        '<label style="display:flex;align-items:center;min-height:40px;gap:8px">密度 ' +
        '<select style="min-height:32px"><option value="0">不限</option><option value="3">少</option>' +
        '<option value="8">中</option><option value="16">多</option></select></label></div>';
      settingsButton = controls.querySelector('button');
      settingsPanel = controls.querySelector('#fn-danmaku-settings');
      enabledInput = controls.querySelector('input[type=checkbox]');
      opacityInput = controls.querySelector('input[type=range]');
      densityInput = controls.querySelector('select');
      updateSettings(cfg, false);
      settingsButton.addEventListener('click', function () { setSettingsOpen(settingsPanel.hidden); });
      enabledInput.addEventListener('change', function () { updateSettings({ enabled: enabledInput.checked }, true); });
      opacityInput.addEventListener('input', function () { updateSettings({ opacity: Number(opacityInput.value) / 100 }, true); });
      densityInput.addEventListener('change', function () { updateSettings({ density: Number(densityInput.value) }, true); });
      controls.addEventListener('pointerdown', function (ev) { ev.stopPropagation(); });
      controls.addEventListener('click', function (ev) { ev.stopPropagation(); });
      controls.addEventListener('keydown', function (ev) {
        if (ev.key === 'Escape' && !settingsPanel.hidden) {
          ev.stopPropagation();
          setSettingsOpen(false);
          settingsButton.focus();
        }
      });
      document.addEventListener('pointerdown', function (ev) {
        if (!settingsPanel.hidden && !controls.contains(ev.target)) setSettingsOpen(false);
      });
    }
    if (controls.parentElement !== host) host.appendChild(controls);
  }

  // ---- 数据解析 ----------------------------------------------------------
  function toColor(n) {
    n = isFinite(n) ? n : 0xffffff;
    return '#' + ('000000' + (n >>> 0).toString(16)).slice(-6);
  }

  // 同时接受紧凑格式 [t, mode, color, text] 与弹弹play 格式 {p: "t,mode,color,...", m}
  function parse(raw) {
    var out = [];
    for (var i = 0; i < raw.length; i++) {
      var c = raw[i], t, mode, color, text;
      if (Array.isArray(c)) {
        t = +c[0]; mode = c[1]; color = +c[2]; text = c[3];
      } else if (c && c.p != null) {
        var p = String(c.p).split(',');
        t = parseFloat(p[0]); mode = parseInt(p[1], 10); color = parseInt(p[2], 10); text = c.m;
      } else continue;
      if (!isFinite(t) || !text) continue;
      out.push({ t: t, mode: mode === 4 ? 4 : mode === 5 ? 5 : 1, color: toColor(color), text: String(text) });
    }
    out.sort(function (a, b) { return a.t - b.t; });
    return out;
  }

  function seekTo(t) {
    active.length = 0;
    densitySecond = -1;
    emittedThisSecond = 0;
    var lo = 0, hi = list.length;
    while (lo < hi) { var mid = (lo + hi) >> 1; if (list[mid].t < t) lo = mid + 1; else hi = mid; }
    cursor = lo;
  }

  // ---- 画布 --------------------------------------------------------------
  // 画布只覆盖视频画面本身（object-fit: contain 的实际显示区域），不盖到黑边上。
  function pictureRect() {
    var r = video.getBoundingClientRect();
    var vw = video.videoWidth, vh = video.videoHeight;
    if (!vw || !vh || !r.width || !r.height) return r;
    var scale = Math.min(r.width / vw, r.height / vh);
    var w = vw * scale, h = vh * scale;
    return { left: r.left + (r.width - w) / 2, top: r.top + (r.height - h) / 2, width: w, height: h };
  }

  function resize() {
    if (!canvas || !video || !host) return false;
    var r = pictureRect();
    var dpr = window.devicePixelRatio || 1;
    var w = Math.max(1, Math.round(r.width)), h = Math.max(1, Math.round(r.height));
    var pw = Math.max(1, Math.round(w * dpr)), ph = Math.max(1, Math.round(h * dpr));
    if (canvas.width !== pw || canvas.height !== ph || lastCssW !== w || lastCssH !== h || lastDpr !== dpr) {
      canvas.width = pw; canvas.height = ph;
      canvas.style.width = w + 'px'; canvas.style.height = h + 'px';
      ctx.setTransform(pw / w, 0, 0, ph / h, 0, 0);
      lastCssW = w; lastCssH = h; lastDpr = dpr;
    }
    var pr = host.getBoundingClientRect();
    canvas.style.left = (r.left - pr.left) + 'px';
    canvas.style.top = (r.top - pr.top) + 'px';
    return true;
  }

  // 滚动弹幕按行分配轨道，避免重叠；轨道占满时丢弃，防止开头密集弹幕糊屏
  function pickLane(item, w, h, now) {
    var lh = cfg.fontSize + 6;
    var lanes = Math.max(1, Math.floor((h * (item.mode === 1 ? 0.7 : 0.35)) / lh));
    for (var l = 0; l < lanes; l++) {
      var busy = false;
      for (var i = 0; i < active.length; i++) {
        var a = active[i];
        if (a.lane !== l || a.mode !== item.mode) continue;
        if (item.mode === 1) { if (a.x + a.w > w - 20) { busy = true; break; } }
        else if (now < a.until) { busy = true; break; }
      }
      if (!busy) return l;
    }
    return -1;
  }

  function emit(item, w, h, now) {
    var second = Math.floor(item.t);
    if (second !== densitySecond) { densitySecond = second; emittedThisSecond = 0; }
    if (cfg.density && emittedThisSecond >= cfg.density) return;
    ctx.font = 'bold ' + cfg.fontSize + 'px sans-serif';
    var tw = ctx.measureText(item.text).width;
    var lane = pickLane(item, w, h, now);
    if (lane < 0) return;
    emittedThisSecond++;
    active.push({ text: item.text, color: item.color, mode: item.mode, lane: lane, w: tw, x: w, until: now + 4000 });
  }

  function detach() {
    if (raf) {
      if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(raf);
      raf = 0;
    }
    if (canvas) {
      if (canvas.parentElement) canvas.remove();
      canvas.width = 0;
      canvas.height = 0;
    }
    canvas = null;
    ctx = null;
    lastCssW = 0;
    lastCssH = 0;
    lastDpr = 0;
    active.length = 0;
    video = null;
    host = null;
  }

  function frame(now) {
    if (!video || !ctx || !document.contains(video)) {
      detach();
      return;
    }
    raf = requestAnimationFrame(frame);
    if (!resize()) return;
    var dpr = window.devicePixelRatio || 1;
    var w = canvas.width / dpr, h = canvas.height / dpr;
    var dt = Math.min(0.1, (now - lastNow) / 1000); lastNow = now;
    var t = video.currentTime;
    if (Math.abs(t - lastT) > 1.5) seekTo(t);   // 拖动进度条
    lastT = t;
    ctx.clearRect(0, 0, w, h);
    if (!cfg.enabled || !list.length) return;
    if (!video.paused) {
      while (cursor < list.length && list[cursor].t <= t) {
        if (t - list[cursor].t < 1) emit(list[cursor], w, h, now);
        cursor++;
      }
    }
    var lh = cfg.fontSize + 6, speed = (w / 8) * cfg.speed;
    ctx.globalAlpha = cfg.opacity;
    ctx.font = 'bold ' + cfg.fontSize + 'px sans-serif';
    ctx.textBaseline = 'top';
    for (var i = active.length - 1; i >= 0; i--) {
      var a = active[i];
      if (a.mode === 1) {
        if (!video.paused) a.x -= speed * dt * (video.playbackRate || 1);
        if (a.x + a.w < 0) { active.splice(i, 1); continue; }
      } else if (now > a.until) { active.splice(i, 1); continue; }
      var x = a.mode === 1 ? a.x : (w - a.w) / 2;
      var y = a.mode === 4 ? h - (a.lane + 1) * lh - 40 : a.lane * lh + 4;
      ctx.lineWidth = 3; ctx.strokeStyle = 'rgba(0,0,0,.85)'; ctx.strokeText(a.text, x, y);
      ctx.fillStyle = a.color; ctx.fillText(a.text, x, y);
    }
    ctx.globalAlpha = 1;
  }

  function attach(v) {
    if (video === v && canvas && canvas.parentElement === v.parentElement) return;
    video = v;
    host = v.parentElement;
    if (getComputedStyle(host).position === 'static') host.style.position = 'relative';
    if (!canvas) {
      canvas = document.createElement('canvas');
      canvas.id = 'fn-danmaku-canvas';
      canvas.style.cssText = 'position:absolute;pointer-events:none;z-index:2;';
      ctx = canvas.getContext('2d');
    }
    host.appendChild(canvas);
    if (!bound || !bound.has(v)) {
      if (bound) bound.add(v);
      v.addEventListener('seeking', function () { seekTo(v.currentTime); });
    }
    lastT = v.currentTime;
    seekTo(lastT);
    if (!raf) raf = requestAnimationFrame(frame);
  }

  function scan() {
    if (!GUID_RE.test(location.pathname)) {
      if (video) detach();
      if (controls && controls.parentElement) {
        setSettingsOpen(false);
        controls.remove();
      }
      return;
    }
    var v = document.querySelector('video');
    if (v && v.parentElement) {
      attach(v);
      attachControls();
    } else {
      if (video && !document.contains(video)) detach();
      if (controls && controls.parentElement) {
        setSettingsOpen(false);
        controls.remove();
      }
    }
  }

  // ---- 提示 --------------------------------------------------------------
  function toast(text) {
    try {
      if (!toastEl) {
        toastEl = document.createElement('div');
        toastEl.style.cssText = 'position:fixed;left:24px;bottom:96px;z-index:2147483000;padding:6px 12px;' +
          'border-radius:6px;background:rgba(0,0,0,.72);color:#fff;font:13px/1.5 sans-serif;' +
          'pointer-events:none;transition:opacity .3s;opacity:0';
        document.body.appendChild(toastEl);
      }
      toastEl.textContent = text;
      toastEl.style.opacity = '1';
      clearTimeout(toastTimer);
      toastTimer = setTimeout(function () { toastEl.style.opacity = '0'; }, 4000);
    } catch (_) {}
  }

  // ---- 数据获取 ------------------------------------------------------------
  var baseCache = null;          // 御坂地址（含 token），来自 fntools-danmaku.json
  var matchCache = {};           // guid → match 结果
  var commentCache = {};         // episodeId → 解析后的弹幕列表（只留最近几集）
  var commentOrder = [];

  function fail(msg) { var e = new Error(msg); e.userMessage = msg; return e; }

  function getBase() {
    if (baseCache) return Promise.resolve(baseCache);
    return fetch(CONFIG_URL, { cache: 'no-store' }).then(function (r) {
      if (!r.ok) throw fail('未找到弹幕配置，请在 FnTools 里启用并应用「影视弹幕」');
      return r.json();
    }).then(function (j) {
      var base = String((j && j.base) || '').replace(/\/+$/, '');
      if (!/^https?:\/\//.test(base)) throw fail('弹幕配置里的御坂地址无效');
      if (location.protocol === 'https:' && base.indexOf('http:') === 0) {
        throw fail('当前是 HTTPS 页面，御坂地址也需要是 HTTPS（浏览器会拦截 HTTP 请求）');
      }
      baseCache = base;
      return base;
    });
  }

  // 影视前端把登录 token 放在名为 Trim-MC-token 的 cookie 里（它自己用 cookie 库读取）；
  // 保险起见 localStorage 也兜底查一次
  function getToken() {
    var cookieStr = '';
    try { cookieStr = document.cookie || ''; } catch (_) {}
    var m = new RegExp('(?:^|;\\s*)' + TOKEN_KEY + '=([^;]*)').exec(cookieStr);
    if (m && m[1]) {
      try {
        var decoded = decodeURIComponent(m[1]);
        if (decoded) return decoded;
      } catch (_) {
        return m[1];
      }
    }
    try { return localStorage.getItem(TOKEN_KEY) || ''; } catch (_) { return ''; }
  }

  // 用页面自己的登录 token 读取条目信息（与影视前端发出的请求一致）
  function fetchItem(guid) {
    var path = '/v/api/v1/item/' + guid;
    var token = getToken();
    if (!token) return Promise.reject(fail('未登录或读取不到影视登录凭据，请重新登录影视'));
    return fetch(path, { headers: {
      'Authorization': token, 'authx': signHeader(path),
      'X-Trim-Client': 'web', 'X-Trim-Client-Version': '629'
    } }).then(function (r) {
      if (!r.ok) throw fail('读取影视条目失败（HTTP ' + r.status + '）');
      return r.json();
    }).then(function (j) {
      if (!j || j.code !== 0 || !j.data) throw fail('读取影视条目失败：' + ((j && j.msg) || '无数据'));
      return j.data;
    });
  }

  function misaka(base, path, body) {
    var opts = body ? { method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(body) } : {};
    return fetch(base + '/api/v2' + path, opts).then(function (r) {
      if (!r.ok) throw fail('御坂返回 HTTP ' + r.status);
      return r.json();
    }, function () { throw fail('无法连接御坂，请检查地址与网络'); });
  }

  function resolveItem(guid) {
    if (matchCache[guid]) return Promise.resolve(matchCache[guid]);
    return Promise.all([getBase(), fetchItem(guid)]).then(function (r) {
      var fileName = buildFileName(r[1]);
      if (!fileName) throw fail('条目缺少标题，无法匹配');
      return misaka(r[0], '/match', { fileName: fileName }).then(function (res) {
        var m = res && res.matches && res.matches[0];
        var out = { fileName: fileName, matched: !!(m && EPISODE_RE.test(String(m.episodeId))) };
        if (out.matched) {
          out.episodeId = String(m.episodeId);
          out.animeTitle = String(m.animeTitle || '');
          out.episodeTitle = String(m.episodeTitle || '');
          matchCache[guid] = out;          // 只缓存命中：库里新导入弹幕后刷新即可重试
        }
        return out;
      });
    });
  }

  function fetchComments(episodeId) {
    if (commentCache[episodeId]) return Promise.resolve(commentCache[episodeId]);
    return getBase().then(function (base) {
      return misaka(base, '/comment/' + episodeId);
    }).then(function (data) {
      var parsed = parse((data && data.comments) || []);
      if (parsed.length) {
        commentCache[episodeId] = parsed;
        commentOrder.push(episodeId);
        while (commentOrder.length > 6) delete commentCache[commentOrder.shift()];
      }
      return parsed;
    });
  }

  function reset() {
    list = []; active.length = 0; cursor = 0;
  }

  function loadFor(guid) {
    var token = ++loadToken;
    reset();
    if (!guid) return;
    resolveItem(guid).then(function (res) {
      if (token !== loadToken) return null;
      if (!res.matched) { toast('弹幕：御坂里没有「' + res.fileName + '」，请先在御坂导入'); return null; }
      return fetchComments(res.episodeId).then(function (items) {
        if (token !== loadToken) return;
        list = items;
        seekTo(video ? video.currentTime : 0);
        scan();
        toast('弹幕已载入 ' + list.length + ' 条（' + res.animeTitle + ' · ' + res.episodeTitle +
              '）');
      });
    }).catch(function (err) {
      if (token !== loadToken) return;
      warn('加载弹幕失败', err);
      toast('弹幕：' + ((err && err.userMessage) || '加载失败'));
    });
  }

  // 影视是单页应用，路由变化不会重新执行脚本：轮询路径判断是否换了条目
  function poll() {
    var m = GUID_RE.exec(location.pathname);
    var guid = m ? m[1] : '';
    if (guid === currentGuid) return;
    currentGuid = guid;
    if (!guid) {
      detach();
      if (controls && controls.parentElement) {
        setSettingsOpen(false);
        controls.remove();
      }
    }
    if (guid) scan();
    loadFor(guid);
  }

  var scanScheduled = false;
  function scheduleScan() {
    if (!GUID_RE.test(location.pathname) || scanScheduled) return;
    scanScheduled = true;
    requestAnimationFrame(function () {
      scanScheduled = false;
      if (GUID_RE.test(location.pathname)) scan();
    });
  }

  new MutationObserver(scheduleScan).observe(document.documentElement, { childList: true, subtree: true });
  if (GUID_RE.test(location.pathname)) scan();
  setInterval(poll, 800);
  poll();

  document.addEventListener('keydown', function (e) {
    if (!currentGuid || !video || !document.contains(video) || e.repeat ||
        (e.key !== 'd' && e.key !== 'D')) return;
    var tag = (e.target && e.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || (e.target && e.target.isContentEditable) ||
        e.ctrlKey || e.metaKey || e.altKey) return;
    toast(toggleDanmaku() ? '弹幕已开启' : '弹幕已关闭');
  });

  window.FnDanmaku = {
    load: function (comments) {
      loadToken++;
      list = parse(comments || []);
      active.length = 0;
      seekTo(video ? video.currentTime : 0);
      scan();
      return list.length;
    },
    toggle: toggleDanmaku,
    set: function (values) { updateSettings(values, true); },
    _t: { md5: md5, signHeader: signHeader, buildFileName: buildFileName, parse: parse, getToken: getToken },
    state: function () {
      return { attached: !!video, guid: currentGuid, count: list.length, active: active.length,
               cursor: cursor, enabled: cfg.enabled, opacity: cfg.opacity, density: cfg.density,
               time: video ? video.currentTime : null };
    }
  };
})();
