#!/usr/bin/env python3
"""认证信息提取辅助脚本（打印浏览器控制台 JS，无网络请求）。"""

CONSOLE_JS = r"""(() => {
  const out = { token: null, tokenKeys: [], cookies: document.cookie };
  for (const [label, st] of [['', localStorage], ['(session) ', sessionStorage]]) {
    try {
      for (let i = 0; i < st.length; i++) {
        const k = st.key(i), v = st.getItem(k) || '';
        if (k === 'Trim-MC-token' || /token|auth/i.test(k)) out.tokenKeys.push([label + k, v.slice(0, 120)]);
      }
    } catch (e) {}
  }
  out.token = (out.tokenKeys[0] || [])[1] || null;
  console.log('=== FnTools 认证信息 ===\n' + JSON.stringify(out, null, 2));
  return out;
})()"""

ALTERNATIVE_JS = r"""(() => {
  if (window.__fntoolsPatched) return;
  window.__fntoolsPatched = true;
  const orig = window.fetch;
  window.fetch = function (...args) {
    try {
      const h = (args[1] && args[1].headers) || {};
      const v = h.Authorization || h.authorization || (h.get && h.get('Authorization')) || '';
      if (v) console.log('[FnTools] Authorization =', v, '\nCookie =', document.cookie);
    } catch (e) {}
    return orig.apply(this, args);
  };
})()"""


def main() -> None:
    print("【方法一】在浏览器控制台粘贴运行：\n" + CONSOLE_JS + "\n\n【方法二】抓取 fetch 请求头：\n" + ALTERNATIVE_JS)


if __name__ == "__main__":
    main()
