'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

// 从 core/docker_web_mount.py 提取 CLIENT_PATCH_JS（避免在测试里写死两份代码）
const pyFile = path.resolve(__dirname, '../app/server/core/docker_web_mount.py');
const pySrc = fs.readFileSync(pyFile, 'utf8');
const match = pySrc.match(/CLIENT_PATCH_JS = r"""([\s\S]*?)"""/);
assert(match, '未能从 docker_web_mount.py 提取 CLIENT_PATCH_JS');
const PATCH_JS = match[1];

class FakeElement {
  constructor(tag, attrs = {}, children = [], text = '') {
    this.tagName = tag.toUpperCase();
    this.attrs = { ...attrs };
    this.children = [];
    this.parentElement = null;
    this.nextElementSibling = null;
    this._text = text;
    this.dataset = {};
    this.className = attrs.class || '';
    for (const c of children) this.appendChild(c);
  }
  appendChild(child) {
    if (this.children.length) {
      this.children[this.children.length - 1].nextElementSibling = child;
    }
    child.parentElement = this;
    this.children.push(child);
    return child;
  }
  get textContent() {
    if (this.children.length) return this.children.map((c) => c.textContent).join('');
    return this._text;
  }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : '';
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === 'class') this.className = String(v);
  }
  removeAttribute(k) {
    delete this.attrs[k];
  }
  _all() {
    let out = [];
    for (const c of this.children) {
      out.push(c);
      out = out.concat(c._all());
    }
    return out;
  }
  querySelector(sel) {
    return this.querySelectorAll(sel)[0] || null;
  }
  querySelectorAll(sel) {
    const nodes = this._all();
    if (sel === 'img') return nodes.filter((n) => n.tagName === 'IMG');
    if (sel === '[title]') return nodes.filter((n) => !!n.attrs.title);
    return [];
  }
}

function el(tag, attrs, children, text) {
  return new FakeElement(tag, attrs, children, text);
}

// 构造实机 #45 五处真实 React DOM 结构：
// 1. Compose 列表卡片 yT（中文项目 + 英文同名冲突项目）
function makeComposeCard(name) {
  const img = el('img', { class: 'relative size-[42px]', src: '/apps/docker/assets/project-DQLUpbRr.png' });
  const wrap = el('div', { class: 'relative size-[42px] shrink-0' }, [img]);
  const info = el('div', { class: 'relative flex min-w-0 flex-1' }, [
    el('p', { title: name, class: 'm-0 truncate' }, [], name),
  ]);
  return { img, node: el('div', { class: 'compose-card' }, [wrap, info]) };
}

// 2. Compose 详情弹窗 RT（无 title 属性，首叶 span 为项目名）+ 容器子列表 NT
function makeComposeDetail(projectName, containerRows) {
  const headImg = el('img', { class: 'size-full', src: '/apps/docker/assets/project-DQLUpbRr.png' });
  const head = el('div', {}, [
    el('div', { class: 'relative size-[42px] shrink-0' }, [headImg]),
    el('div', { class: 'flex min-w-0 flex-1' }, [
      el('span', { class: 'truncate' }, [], projectName),
      el('span', { class: 'badge' }, [], '运行中'),
    ]),
  ]);
  const subs = containerRows.map(({ name, src }) => {
    const img = el('img', { class: 'relative size-[42px]', src });
    const row = el('div', {}, [
      el('div', { class: 'relative size-[42px] shrink-0' }, [img]),
      el('div', { class: 'ml-3 flex min-w-0 flex-1' }, [
        el('p', { title: name, class: 'm-0 truncate' }, [], name),
      ]),
    ]);
    return { img, row };
  });
  return { headImg, subs, node: el('div', { class: 'compose-modal' }, [head, ...subs.map((s) => s.row)]) };
}

// 3. 容器列表 Wk（Semi Image 包裹 + default-icon 或 /docker/images/）
function makeContainerRow(name, src) {
  const img = el('img', { src });
  const row = el('div', {}, [
    el('div', { class: 'relative mr-3 size-[42px] shrink-0' }, [
      el('span', { class: 'semi-image' }, [img]),
    ]),
    el('div', {}, [
      el('div', { class: 'w-full truncate', title: name }, [], name),
    ]),
  ]);
  return { img, row };
}

// 4. 容器详情头（container-icon-BCugBHpj.png）
function makeContainerDetail(name, src) {
  const img = el('img', { class: 'size-full', src });
  const node = el('div', {}, [
    el('div', { class: 'relative size-[42px] shrink-0' }, [img]),
    el('div', { class: 'flex-1 overflow-hidden' }, [
      el('div', { title: name }, [], name),
    ]),
  ]);
  return { img, node };
}

// 5. 本地镜像列表 Uk（同名 nginx:latest 与无 slug 兜底 Uo）
function makeImageRow(name, src) {
  const img = el('img', { src });
  const row = el('div', {}, [
    el('div', { class: 'relative size-[42px] shrink-0' }, [
      el('span', { class: 'semi-image' }, [img]),
    ]),
    el('div', { class: 'flex min-w-0 flex-1 flex-col' }, [
      el('div', {}, [el('span', { class: 'truncate', title: name }, [], name)]),
    ]),
  ]);
  return { img, row };
}

async function runScenario(pathname, body, currentMap) {
  let observerCb = null;
  let intervalCb = null;
  const sandbox = {
    console,
    location: { pathname },
    fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(currentMap.value) }),
    document: {
      readyState: 'complete',
      hidden: false,
      body,
      documentElement: body,
      addEventListener: () => {},
    },
    window: { addEventListener: () => {} },
    MutationObserver: function (cb) {
      observerCb = cb;
      return { observe: () => {} };
    },
    requestAnimationFrame: (fn) => { fn(); return 1; },
    setInterval: (fn) => { intervalCb = fn; return 1; },
    setTimeout: (fn) => { fn(); return 1; },
  };
  vm.runInNewContext(PATCH_JS, sandbox);
  await new Promise((r) => setImmediate(r));
  return { observerCb, intervalCb };
}

(async () => {
  const currentMap = {
    value: {
      images: {
        '<none>:<none>': '/docker/images/fntools-docker/images/img_abc.png?v=1',
        'nginx': '/docker/images/fntools-docker/images/nginx_fb.png?v=1',
      },
      containers: {
        'nginx-custom': '/docker/images/fntools-docker/containers/nginx-custom.png?v=1',
        'emby': '/docker/images/fntools-docker/containers/emby_container.png?v=1',
      },
      compose: {
        '我的项目': '/docker/images/fntools-docker/compose/chinese.png?v=1',
        'emby': '/docker/images/fntools-docker/compose/emby_compose.png?v=1',
      },
    },
  };

  // A. 测试 /compose 页面：中文项目 + 同名 emby 项目 + 自动继承 /docker/images/<slug>.png 项目 + 详情弹窗 + 容器子列表独立覆盖
  currentMap.value.compose['inherited-app'] = '/docker/images/amilys_embyserver.png?v=1';
  const cnCard = makeComposeCard('我的项目');
  const embyCard = makeComposeCard('emby');
  const inhCard = makeComposeCard('inherited-app');
  const composeDetail = makeComposeDetail('我的项目', [
    { name: 'nginx-custom', src: '/docker/images/nginx.png' },
    { name: 'nginx-inherited', src: '/docker/images/nginx.png' },
  ]);
  const composeBody = el('body', {}, [cnCard.node, embyCard.node, inhCard.node, composeDetail.node]);
  const composeEnv = await runScenario('/apps/docker/compose', composeBody, currentMap);

  assert.strictEqual(cnCard.img.getAttribute('src'), currentMap.value.compose['我的项目']);
  assert.strictEqual(embyCard.img.getAttribute('src'), currentMap.value.compose.emby);
  assert.strictEqual(inhCard.img.getAttribute('src'), '/docker/images/amilys_embyserver.png?v=1');
  // 镜像换图后版本号更新，Compose 继承 URL 立即刷新且保留 origSrc；移除映射后还原默认图
  currentMap.value.compose['inherited-app'] = '/docker/images/amilys_embyserver.png?v=2';
  await composeEnv.intervalCb();
  assert.strictEqual(inhCard.img.getAttribute('src'), '/docker/images/amilys_embyserver.png?v=2');
  delete currentMap.value.compose['inherited-app'];
  await composeEnv.intervalCb();
  assert.strictEqual(inhCard.img.getAttribute('src'), '/apps/docker/assets/project-DQLUpbRr.png');
  assert.strictEqual(composeDetail.headImg.getAttribute('src'), currentMap.value.compose['我的项目']);
  // Compose 详情内容器子列表：nginx-custom 优先容器独立图；nginx-inherited 保留镜像图
  assert.strictEqual(composeDetail.subs[0].img.getAttribute('src'), currentMap.value.containers['nginx-custom']);
  assert.strictEqual(composeDetail.subs[1].img.getAttribute('src'), '/docker/images/nginx.png');

  // B. 测试 /container 页面：同名 emby 容器拿到容器图，而不是 Compose 图；未定制容器保持原样；容器详情头生效
  const cCustom = makeContainerRow('nginx-custom', '/docker/images/nginx.png');
  const cInherit = makeContainerRow('nginx-inherited', '/docker/images/nginx.png');
  const cEmby = makeContainerRow('emby', '/apps/docker/assets/default-icon-DJKb9Hk4.png');
  const cDetail = makeContainerDetail('nginx-custom', '/apps/docker/assets/container-icon-BCugBHpj.png');
  const containerBody = el('body', {}, [cCustom.row, cInherit.row, cEmby.row, cDetail.node]);
  const containerEnv = await runScenario('/apps/docker/container', containerBody, currentMap);

  assert.strictEqual(cCustom.img.getAttribute('src'), currentMap.value.containers['nginx-custom']);
  assert.strictEqual(cInherit.img.getAttribute('src'), '/docker/images/nginx.png');
  assert.strictEqual(cEmby.img.getAttribute('src'), currentMap.value.containers.emby);
  assert.strictEqual(cDetail.img.getAttribute('src'), currentMap.value.containers['nginx-custom']);

  // 验证取消容器映射后自动恢复 origSrc（零闪烁还原）
  delete currentMap.value.containers['nginx-custom'];
  await containerEnv.intervalCb();
  assert.strictEqual(cCustom.img.getAttribute('src'), '/docker/images/nginx.png');
  assert.strictEqual(cDetail.img.getAttribute('src'), '/apps/docker/assets/container-icon-BCugBHpj.png');

  // 验证 Semi/React 重渲染把 src 改回 origSrc 时 MutationObserver 能补回
  cEmby.img.setAttribute('src', '/apps/docker/assets/default-icon-DJKb9Hk4.png');
  composeEnv.observerCb();
  containerEnv.observerCb();
  assert.strictEqual(cEmby.img.getAttribute('src'), currentMap.value.containers.emby);

  // C. 测试 /image 页面：同名 nginx-custom 不串容器图；仅匹配 map.images
  const imgFallback = makeImageRow('<none>:<none>', 'data:image/png;base64,AAA');
  const imgSameNameAsContainer = makeImageRow('nginx-custom', '/docker/images/nginx.png');
  const imageBody = el('body', {}, [imgFallback.row, imgSameNameAsContainer.row]);
  await runScenario('/apps/docker/image', imageBody, currentMap);

  assert.strictEqual(imgFallback.img.getAttribute('src'), currentMap.value.images['<none>:<none>']);
  assert.strictEqual(imgSameNameAsContainer.img.getAttribute('src'), '/docker/images/nginx.png');

  console.log('docker_web_patch_check.cjs: ALL ASSERTIONS PASSED');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
