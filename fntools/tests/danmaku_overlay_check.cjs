// 在 node 里加载 danmaku_overlay.js（带最小 DOM 桩），校验纯函数：md5、请求签名、文件名拼装、弹幕解析、
// 以及「御坂匹配 → 取弹幕」整条数据流（fetch 被桩替换）。输出一行 JSON，由 test_danmaku.py 断言。
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, '..', 'app', 'ui', 'danmaku_overlay.js'), 'utf8');

function makeEnv({ protocol = 'http:', pathname = '/v/', routes = {}, token = 'tok123', cookie = undefined, dpr = 1, videoEl = null } = {}) {
  const calls = [];
  const win = { devicePixelRatio: dpr };
  const loc = { protocol, pathname };
  let nextRafId = 1;
  const rafQueue = new Map();
  const canceledRaf = [];
  let setTransformCalls = 0;
  let controlsNode = null;
  const createdCanvases = [];
  const fakeFetch = async (url, opts = {}) => {
    calls.push({ url: String(url), opts });
    const key = Object.keys(routes).find((k) => String(url).includes(k));
    if (!key) return { ok: false, status: 404, json: async () => ({}) };
    const body = typeof routes[key] === 'function' ? routes[key](url, opts) : routes[key];
    return { ok: true, status: 200, json: async () => body };
  };
  const makeNode = (tag) => {
    const node = {
      tagName: String(tag || 'DIV').toUpperCase(),
      style: {},
      children: [],
      parentElement: null,
      hidden: false,
      addEventListener() {},
      setAttribute() {},
      querySelector(sel) {
        if (sel === 'button') return makeNode('button');
        if (sel === '#fn-danmaku-settings') return makeNode('div');
        if (sel === 'input[type=checkbox]') return makeNode('input');
        if (sel === 'input[type=range]') return makeNode('input');
        if (sel === 'select') return makeNode('select');
        return null;
      },
      appendChild(child) {
        child.parentElement = this;
        this.children.push(child);
        return child;
      },
      remove() {
        if (this.parentElement) {
          this.parentElement.children = this.parentElement.children.filter((c) => c !== this);
          this.parentElement = null;
        }
      },
      getBoundingClientRect: () => ({ left: 0, top: 0, width: 853, height: 480 }),
      getContext: () => ({
        setTransform() { setTransformCalls += 1; },
        clearRect() {},
        measureText: (txt) => ({ width: String(txt || '').length * 12 }),
        strokeText() {},
        fillText() {},
      }),
    };
    if (tag === 'canvas') createdCanvases.push(node);
    if (tag === 'div' && !controlsNode) controlsNode = node;
    return node;
  };
  const doc = {
    documentElement: {}, body: { appendChild() {} },
    cookie: cookie === undefined ? 'a=1; Trim-MC-token=' + encodeURIComponent(token) + '; b=2' : cookie,
    querySelector: (sel) => (sel === 'video' ? videoEl : null),
    addEventListener() {},
    contains: (el) => !!(el && el.connected !== false),
    createElement: (tag) => makeNode(tag),
  };
  const timers = [];
  const sandbox = {
    window: win, document: doc, location: loc, console, navigator: {},
    localStorage: { getItem: (k) => (k === 'Trim-MC-token' && cookie !== undefined ? token : null) },
    MutationObserver: class { observe() {} }, WeakSet,
    fetch: fakeFetch,
    requestAnimationFrame: (fn) => { const id = nextRafId++; rafQueue.set(id, fn); return id; },
    cancelAnimationFrame: (id) => { canceledRaf.push(id); rafQueue.delete(id); },
    getComputedStyle: () => ({ position: 'relative' }),
    setInterval: (fn) => { timers.push(fn); return 1; }, clearTimeout() {}, setTimeout: (fn) => 0,
    unescape, encodeURIComponent,
  };
  const fn = new Function(...Object.keys(sandbox), src);
  fn(...Object.values(sandbox));
  return {
    win, loc, calls, timers, rafQueue, canceledRaf, createdCanvases,
    getTransformCalls: () => setTransformCalls,
  };
}

(async () => {
  const out = {};
  const { win } = makeEnv();
  const t = win.FnDanmaku._t;

  // md5：覆盖空串、短串、跨分块边界、中文
  out.md5 = ['', 'a', 'abc', 'x'.repeat(55), 'x'.repeat(56), 'x'.repeat(64), 'x'.repeat(200), '嫁金钗 S01E01']
    .map((s) => t.md5(s) === crypto.createHash('md5').update(s, 'utf8').digest('hex'));

  // 签名：按 clients/media.py 的公式独立重算
  const SECRET = 'NDzZTVxnRKP8Z0jXg1VAMonaG8akvh';
  const bytes = [152,159,234,234,236,235,154,237,132,232,235,157,155,132,153,158,158,237,132,154,159,232,152,132,239,154,156,156,154,155,157,236,157,155,154,158];
  const apiKey = Buffer.from(bytes.map((b) => b ^ 169)).toString('utf8');
  const hdr = t.signHeader('/v/api/v1/item/abc');
  const m = /^nonce=(\d{6})&timestamp=(\d+)&sign=([0-9a-f]{32})$/.exec(hdr);
  const md5 = (s) => crypto.createHash('md5').update(s, 'utf8').digest('hex');
  out.sign = !!m && m[3] === md5([SECRET, '/v/api/v1/item/abc', m[1], m[2], md5(''), apiKey].join('_'));

  out.tokens = [
    makeEnv({ token: 'abc/def' }).win.FnDanmaku._t.getToken(),                       // cookie（含需解码的字符）
    makeEnv({ token: 'ls-token', cookie: 'x=1' }).win.FnDanmaku._t.getToken(),       // 无 cookie，回退 localStorage
    makeEnv({ token: '', cookie: 'xTrim-MC-token=bad' }).win.FnDanmaku._t.getToken(), // 同名前缀不能误匹配
    makeEnv({ token: 'ls-empty-cookie', cookie: 'Trim-MC-token=; b=2' }).win.FnDanmaku._t.getToken(), // 空 cookie 回退 localStorage
  ];

  out.names = [
    t.buildFileName({ type: 'Episode', tv_title: '嫁金钗', season_number: 1, episode_number: 3 }),
    t.buildFileName({ type: 'Episode', tv_title: '嫁金钗', season_number: 1, episode_number: 0 }),
    t.buildFileName({ type: 'Movie', title: '哈利·波特', release_date: '2004-05-31' }),
    t.buildFileName({ type: 'Movie', title: '某电影' }),
    t.buildFileName({ type: 'Episode', tv_title: '剧', season_number: 12, episode_number: 105 }),
  ];

  out.parse = t.parse([
    { p: '5.5,1,16777215,[youku]', m: '后' }, { p: '1.25,5,255,[youku]', m: '先' },
    { p: 'bad,1,1,x', m: '坏' }, { p: '3,1,1,x', m: '' }, 'x',
  ]).map((c) => [c.t, c.mode, c.color, c.text]);

  // 数据流：条目 → match → comment，全程校验请求形态
  const guid = '8aa0f2944fcc4f4ba282793d0be562e6';
  const item = { code: 0, data: { type: 'Episode', tv_title: '嫁金钗', season_number: 1, episode_number: 2 } };
  const env = makeEnv({
    pathname: `/v/video/${guid}`,
    routes: {
      'fntools-danmaku.json': { base: 'https://misaka.test/api/v1/TOKEN/' },
      [`/v/api/v1/item/${guid}`]: item,
      '/api/v2/match': { success: true, matches: [{ episodeId: 25000001010002, animeTitle: '嫁金钗', episodeTitle: '第2集' }] },
      '/api/v2/comment/25000001010002': { comments: [{ p: '2,1,16777215,[x]', m: 'hi' }] },
    },
  });
  env.timers.forEach((fn) => fn());                       // 触发路径轮询 → loadFor(guid)
  await new Promise((r) => setImmediate(r)); await new Promise((r) => setImmediate(r));
  for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r));
  const itemCall = env.calls.find((c) => c.url.includes('/v/api/v1/item/'));
  const matchCall = env.calls.find((c) => c.url.includes('/api/v2/match'));
  out.flow = {
    state: env.win.FnDanmaku.state(),
    itemHeaders: itemCall && Object.keys(itemCall.opts.headers).sort(),
    itemAuth: itemCall && itemCall.opts.headers.Authorization,
    matchUrl: matchCall && matchCall.url,
    matchBody: matchCall && matchCall.opts.body,
    commentUrls: env.calls.filter((c) => c.url.includes('/comment/')).map((c) => c.url),
  };

  // 没有登录凭据：不应发出任何影视 / 御坂请求
  const anon = makeEnv({
    pathname: `/v/video/${guid}`, cookie: 'x=1', token: '',
    routes: { 'fntools-danmaku.json': { base: 'https://misaka.test/api/v1/T' }, [`/v/api/v1/item/${guid}`]: item },
  });
  anon.timers.forEach((fn) => fn());
  for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r));
  out.anonItemCalls = anon.calls.filter((c) => c.url.includes('/v/api/v1/item/')).length;

  // HTTPS 页面 + HTTP 御坂：必须不发请求
  const mixed = makeEnv({
    protocol: 'https:', pathname: `/v/video/${guid}`,
    routes: { 'fntools-danmaku.json': { base: 'http://192.168.1.2:7768/api/v1/T' }, [`/v/api/v1/item/${guid}`]: item },
  });
  mixed.timers.forEach((fn) => fn());
  for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r));
  out.mixed = mixed.calls.filter((c) => c.url.includes('192.168.1.2')).length;

  // HiDPI 小数缩放（1.25x）不得每帧重建画布；离开播放页必须取消 rAF 并释放引用
  const hostEl = {
    style: {},
    children: [],
    appendChild(child) { child.parentElement = this; this.children.push(child); return child; },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 853, height: 480 }),
  };
  const videoEl = {
    connected: true,
    paused: false,
    currentTime: 0,
    videoWidth: 1920,
    videoHeight: 1080,
    parentElement: hostEl,
    addEventListener() {},
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 853, height: 480 }),
  };
  const dprEnv = makeEnv({
    pathname: `/v/video/${guid}`,
    dpr: 1.25,
    videoEl,
    routes: {
      'fntools-danmaku.json': { base: 'https://misaka.test/api/v1/TOKEN/' },
      [`/v/api/v1/item/${guid}`]: item,
      '/api/v2/match': { success: true, matches: [{ episodeId: 25000001010002, animeTitle: '嫁金钗', episodeTitle: '第2集' }] },
      '/api/v2/comment/25000001010002': { comments: [] },
    },
  });
  dprEnv.timers.forEach((fn) => fn());
  for (let i = 0; i < 2; i++) {
    const firstEntry = dprEnv.rafQueue.entries().next().value;
    if (firstEntry) {
      dprEnv.rafQueue.delete(firstEntry[0]);
      firstEntry[1]((i + 1) * 16);
    }
  }
  const transformsAfter2Frames = dprEnv.getTransformCalls();
  const canvasSize = dprEnv.createdCanvases[0] ? [dprEnv.createdCanvases[0].width, dprEnv.createdCanvases[0].height] : null;
  dprEnv.loc.pathname = '/v/';
  dprEnv.timers.forEach((fn) => fn());
  // cookie getter 抛异常时仍能回退到 localStorage
  const throwCookieEnv = (() => {
    const win = { devicePixelRatio: 1 };
    const doc = {
      documentElement: {}, body: { appendChild() {} },
      get cookie() { throw new Error('SecurityError'); },
      querySelector: () => null, addEventListener() {}, contains: () => false,
      createElement: () => ({ style: {}, addEventListener() {}, setAttribute() {}, remove() {} }),
    };
    const sb = {
      window: win, document: doc, location: { protocol: 'http:', pathname: '/v/' },
      console, navigator: {},
      localStorage: { getItem: (k) => (k === 'Trim-MC-token' ? 'fallback-tok' : null) },
      MutationObserver: class { observe() {} }, WeakSet,
      fetch: async () => ({ ok: false, status: 404, json: async () => ({}) }),
      requestAnimationFrame: () => 1, cancelAnimationFrame() {},
      getComputedStyle: () => ({ position: 'relative' }),
      setInterval: () => 1, clearTimeout() {}, setTimeout: () => 0,
      unescape, encodeURIComponent,
    };
    new Function(...Object.keys(sb), src)(...Object.values(sb));
    return win.FnDanmaku._t.getToken();
  })();

  // 非播放路由即使存在预览 <video> 也不应挂载
  const previewVideo = {
    connected: true, paused: false, currentTime: 0, videoWidth: 640, videoHeight: 360,
    parentElement: { style: {}, children: [], appendChild(c) { this.children.push(c); return c; }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 640, height: 360 }) },
    addEventListener() {}, getBoundingClientRect: () => ({ left: 0, top: 0, width: 640, height: 360 }),
  };
  const nonPlayerEnv = makeEnv({ pathname: '/v/home', videoEl: previewVideo });

  // 相同物理像素（800x450@1 -> 400x225@2）仍需刷新 CSS 尺寸与 transform
  let curRect = { left: 0, top: 0, width: 800, height: 450 };
  const swapHost = {
    style: {}, children: [],
    appendChild(c) { c.parentElement = this; this.children.push(c); return c; },
    getBoundingClientRect: () => curRect,
  };
  const swapVideo = {
    connected: true, paused: false, currentTime: 0, videoWidth: 1600, videoHeight: 900,
    parentElement: swapHost, addEventListener() {}, getBoundingClientRect: () => curRect,
  };
  const swapEnv = makeEnv({ pathname: `/v/video/${guid}`, dpr: 1, videoEl: swapVideo });
  swapEnv.timers.forEach((fn) => fn());
  const stepFrame = (ts) => {
    const first = swapEnv.rafQueue.entries().next().value;
    if (first) { swapEnv.rafQueue.delete(first[0]); first[1](ts); }
  };
  stepFrame(16);
  const tBefore = swapEnv.getTransformCalls();
  curRect = { left: 0, top: 0, width: 400, height: 225 };
  swapEnv.win.devicePixelRatio = 2;
  stepFrame(32);
  const tAfter = swapEnv.getTransformCalls();
  const styleAfter = swapEnv.createdCanvases[0] ? [swapEnv.createdCanvases[0].style.width, swapEnv.createdCanvases[0].style.height] : null;

  out.lifecycle = {
    transformsAfter2Frames,
    canvasSize,
    canvasClearedAfterLeave: dprEnv.createdCanvases[0] ? [dprEnv.createdCanvases[0].width, dprEnv.createdCanvases[0].height] : null,
    canceledCount: dprEnv.canceledRaf.length,
    attachedAfterLeave: dprEnv.win.FnDanmaku.state().attached,
    activeRafAfterLeave: dprEnv.rafQueue.size,
    cookieThrowFallback: throwCookieEnv,
    attachedOnNonPlayerRoute: nonPlayerEnv.win.FnDanmaku.state().attached,
    samePhysicalDprSwapTransforms: [tBefore, tAfter],
    samePhysicalDprSwapStyle: styleAfter,
  };

  process.stdout.write(JSON.stringify(out));
})().catch((e) => { process.stdout.write(JSON.stringify({ error: String(e && e.stack || e) })); process.exit(1); });
