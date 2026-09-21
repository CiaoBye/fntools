#!/usr/bin/env python3
"""认证信息提取辅助脚本（供排查用）。

背景：飞牛影视的会话 token 存在 localStorage["Trim-MC-token"]，
但浏览器控制台默认不展示它；而飞牛桌面里点开影视时可能已经免密登录，
用户并不清楚 token 在哪里。

本脚本不含任何网络请求，仅打印一段可粘贴到浏览器控制台的 JS，
运行后会把所有可能的认证信息（localStorage / sessionStorage / cookie）
一次性打印出来，方便填入 FnTools 面板。

用法：python3 tools/grab_token.py
"""

CONSOLE_JS = r"""
(() => {
  const out = { token: null, tokenKeys: [], storage: {}, cookies: document.cookie };
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      const v = localStorage.getItem(k) || '';
      if (k === 'Trim-MC-token' || /token|auth/i.test(k)) {
        out.tokenKeys.push([k, v.slice(0, 120)]);
      }
    }
  } catch (e) { out.localStorageError = String(e); }
  try {
    for (let i = 0; i < sessionStorage.length; i++) {
      const k = sessionStorage.key(i);
      const v = sessionStorage.getItem(k) || '';
      if (k === 'Trim-MC-token' || /token|auth/i.test(k)) {
        out.tokenKeys.push(['(session) ' + k, v.slice(0, 120)]);
      }
    }
  } catch (e) { out.sessionStorageError = String(e); }
  out.token = (out.tokenKeys[0] || [])[1] || null;
  console.log('%c=== FnTools 认证信息 ===', 'color:#4c8bf5;font-weight:bold');
  console.log(JSON.stringify(out, null, 2));
  if (out.token) {
    console.log('%c把上面的 token 值复制到 FnTools 面板的「飞牛影视 Token」', 'color:#3fbf7f');
  } else {
    console.log('%c没找到 token —— 请先确认已登录飞牛影视，或改用 Network 面板取 Authorization 头',
                'color:#e0a33e');
  }
  return out;
})()
"""

ALTERNATIVE_JS = r"""
// 备选方案：从真实请求里抓 Authorization 头（适用于 token 不在 storage 的情况）
(() => {
  if (!window.__fntoolsPatched) {
    window.__fntoolsPatched = true;
    const origFetch = window.fetch;
    window.fetch = function (...args) {
      try {
        const h = (args[1] && args[1].headers) || {};
        const v = h.Authorization || h.authorization ||
                  (h.get && h.get('Authorization')) || '';
        if (v) {
          console.log('%c[FnTools] Authorization = ' + v, 'color:#3fbf7f;font-weight:bold');
          console.log('[FnTools] Cookie = ' + document.cookie);
        }
      } catch (e) {}
      return origFetch.apply(this, args);
    };
    console.log('%c已挂钩 fetch，请刷新页面或点几下影视界面…', 'color:#4c8bf5');
  }
})()
"""


def main() -> None:
    print("=" * 68)
    print("FnTools · 飞牛影视认证信息提取")
    print("=" * 68)
    print()
    print("【方法一】推荐：在浏览器控制台粘贴下面这段并回车")
    print("-" * 68)
    print(CONSOLE_JS.strip())
    print("-" * 68)
    print()
    print("它会打印出 token（如果存在）。把 token 值填到 FnTools 面板即可。")
    print()
    print("【方法二】如果方法一没找到 token")
    print("-" * 68)
    print("1) 打开 F12 → Network（网络）面板")
    print("2) 在影视界面点几下（比如切换媒体库），让请求出现")
    print("3) 找任意一个 /v/api/v1/... 的请求 → Headers → Request Headers")
    print("4) 复制 Authorization 的值，或整行 Cookie 的值")
    print()
    print("如果只有 Cookie 没有 Authorization，也可以直接用 Cookie：")
    print("把整行 Cookie 值填入面板的「飞牛影视 Token」框，FnTools 会自动识别。")
    print()
    print("若想自动抓取，可在控制台先运行下面这段，再刷新页面：")
    print("-" * 68)
    print(ALTERNATIVE_JS.strip())
    print("-" * 68)


if __name__ == "__main__":
    main()
