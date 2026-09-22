/**
 * 验证 music_enhancer.js 在歌手详情页两个 tab 下的按钮挂载位置（真实浏览器）。
 *
 * 复刻官方 DOM（tests/fixtures/artist_detail_dom.html），注入真实脚本，
 * 断言相机按钮落在「官方按钮行内、排序按钮之后、同一水平行」——
 * 这正是用户截图里箭头所指的位置，且歌曲/专辑两个 tab 都要成立。
 *
 * 注意：本脚本会启动 Chrome。默认使用无窗口模式（headless），
 * 不会弹出可见窗口；如需肉眼观察，传 --visible。
 *
 * 用法：node tests/verify_artist_btn_mount.cjs [--visible]
 */
const path = require('path');
const fs = require('fs');

const PLAYWRIGHT_PATH = '/Users/ayuan/.cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright';
const CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';

let chromium;
try {
  ({ chromium } = require(PLAYWRIGHT_PATH));
} catch (e) {
  console.error('无法加载 playwright：', e.message);
  process.exit(2);
}

const ROOT = path.resolve(__dirname, '..');
const FIXTURE = path.join(ROOT, 'tests', 'fixtures', 'artist_detail_dom.html');
const SCRIPT = path.join(ROOT, 'app', 'ui', 'music_enhancer.js');

const results = [];
function check(name, ok, detail = '') {
  results.push({ name, ok, detail });
  console.log(`  ${ok ? '✓' : '✗'} ${name}${detail ? ' — ' + detail : ''}`);
}

(async () => {
  const html = fs.readFileSync(FIXTURE, 'utf8');
  const script = fs.readFileSync(SCRIPT, 'utf8');
  const visible = process.argv.includes('--visible');
  const browser = await chromium.launch({
    executablePath: CHROME,
    headless: !visible,          // 默认无窗口，避免打扰正在使用电脑的人
    args: ['--no-first-run', '--no-default-browser-check', '--disable-extensions'],
  });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });

  const pageErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));

  // 让页面处于歌手详情页路由，并拦截后端接口
  await page.route('**/*', async (route) => {
    const url = route.request().url();
    if (url.includes('/api/')) {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ ok: true, artists: [], data: {} }),
      });
    }
    return route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: html });
  });

  await page.goto('http://localhost:5666/music/artists?artistId=42', { waitUntil: 'domcontentloaded' });
  // 注入被测脚本（真实产物，未做任何改写）
  await page.addScriptTag({ content: script });
  await page.waitForTimeout(900);

  const btnId = '#fn-enh-action-btn';

  // ---- 歌曲 tab ----
  const songs = await page.evaluate((sel) => {
    const btn = document.querySelector(sel);
    const sort = document.querySelector('#sort-btn');
    const row = document.querySelector('#action-row');
    if (!btn) return { found: false };
    const b = btn.getBoundingClientRect();
    const s = sort.getBoundingClientRect();
    const r = row.getBoundingClientRect();
    return {
      found: true,
      parentIsRow: btn.parentElement === row,
      inSidebar: !!btn.closest('aside'),
      afterSort: Boolean(sort.compareDocumentPosition(btn) & Node.DOCUMENT_POSITION_FOLLOWING),
      sameRow: Math.abs((b.top + b.height / 2) - (s.top + s.height / 2)) < 6,
      withinRow: b.top >= r.top - 2 && b.bottom <= r.bottom + 2,
      iconOnly: (btn.textContent || '').trim() === '',
      title: btn.getAttribute('title'),
      size: [Math.round(b.width), Math.round(b.height)],
    };
  }, btnId);

  console.log('\n【歌曲 tab】');
  check('按钮已注入', songs.found);
  if (songs.found) {
    check('父容器就是官方按钮行', songs.parentIsRow);
    check('未挂到侧边栏（侧边栏同样有排序按钮，必须限定作用域）', !songs.inSidebar);
    check('位于排序按钮之后', songs.afterSort);
    check('与排序按钮同一水平行', songs.sameRow);
    check('未溢出按钮行', songs.withinRow);
    check('纯图标无文字', songs.iconOnly);
    check('带悬停提示', songs.title === '更换歌手封面', String(songs.title));
    check('尺寸对齐官方 44×44', songs.size[0] === 44 && songs.size[1] === 44, songs.size.join('×'));
  }

  // ---- 专辑 tab ----
  await page.click('#tab-albums');
  await page.waitForTimeout(800);

  const albums = await page.evaluate((sel) => {
    const btn = document.querySelector(sel);
    const sort = document.querySelector('#sort-btn');
    const row = document.querySelector('#action-row');
    if (!btn) return { found: false };
    const b = btn.getBoundingClientRect();
    const s = sort.getBoundingClientRect();
    const r = row.getBoundingClientRect();
    return {
      found: true,
      parentIsRow: btn.parentElement === row,
      afterSort: Boolean(sort.compareDocumentPosition(btn) & Node.DOCUMENT_POSITION_FOLLOWING),
      sameRow: Math.abs((b.top + b.height / 2) - (s.top + s.height / 2)) < 6,
      withinRow: b.top >= r.top - 2 && b.bottom <= r.bottom + 2,
      count: document.querySelectorAll(sel).length,
    };
  }, btnId);

  console.log('\n【专辑 tab】');
  check('按钮已注入', albums.found);
  if (albums.found) {
    check('父容器就是官方按钮行', albums.parentIsRow);
    check('位于排序按钮之后', albums.afterSort);
    check('与排序按钮同一水平行', albums.sameRow);
    check('未溢出按钮行', albums.withinRow);
    check('页面内只有一个按钮（无重复注入）', albums.count === 1, `count=${albums.count}`);
  }

  // ---- 无脚本报错 ----
  console.log('\n【运行健康度】');
  check('无页面 JS 异常', pageErrors.length === 0, pageErrors.slice(0, 3).join(' | '));

  await browser.close();

  const failed = results.filter((r) => !r.ok);
  console.log(`\n结果：${results.length - failed.length} 通过，${failed.length} 失败`);
  process.exit(failed.length ? 1 : 0);
})().catch((e) => {
  console.error('运行失败：', e);
  process.exit(1);
});
