// ==UserScript==
// @name         飞牛音乐 Web 端歌手封面增强与管理中心
// @namespace    https://github.com/CiaoBye/fntools
// @version      1.5.0
// @description  直接在飞牛音乐 Web 页面查看与管理歌手封面，支持专辑艺术家净化、多源搜图、本地同步与全端秒级点亮
// @author       CiaoBye
// ==/UserScript==

(function () {
    'use strict';

    if (window.__fnMusicEnhancerInjected) return;
    window.__fnMusicEnhancerInjected = true;

    console.log('[FnTools] 飞牛音乐增强脚本已激活 (v1.5.0)');

    // 接口地址跟随脚本的实际加载来源（协议 + 主机 + 端口）：面板端口不是 18080、
    // 或经反代以 HTTPS 提供时都能对上。拿不到 currentScript（如被内联注入）才回退默认值。
    const FNTOOLS_PORT = 18080;
    const API_PATH = '/api/patch-custom/music-artist-enhancer';
    const API_ORIGIN = (() => {
        try {
            const src = document.currentScript && document.currentScript.src;
            if (src) {
                const url = new URL(src, location.href);
                if (/^https?:$/.test(url.protocol) && url.pathname.startsWith(API_PATH + '/')) {
                    return url.origin;
                }
            }
        } catch (_) { /* 回退默认地址 */ }
        return `${location.protocol}//${location.hostname}:${FNTOOLS_PORT}`;
    })();
    const API_BASE = `${API_ORIGIN}${API_PATH}`;

    // 全局默认头像 SVG Data URI
    const DEFAULT_AVATAR = "data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='80' height='80' fill='%2364748b' viewBox='0 0 16 16'><path d='M8 8a3 3 0 1 0 0-6 3 3 0 0 0 0 6zm2-3a2 2 0 1 1-4 0 2 2 0 0 1 4 0zm4 8c0 1-1 1-1 1H3s-1 0-1-1 1-4 6-4 6 3 6 4zm-1-.004c-.001-.246-.154-.986-.832-1.664C11.516 10.68 10.289 10 8 10c-2.29 0-3.516.68-4.168 1.332-.678.678-.83 1.418-.832 1.664h10z'/></svg>";

    // 全局状态
    let state = {
        artists: [],
        filteredArtists: [],
        selectedArtist: null,
        stats: null,
        albumStats: null,
        activeTab: 'all', // 'all', 'has_cover', 'pending_import', 'missing', 'guest'
        searchKw: '',
        isSearchingOnline: false,
        isSaving: false,
        isBatchOperating: false,
        selectedImageUrl: null,
        saveLocal: false,
    };

    // 样式注入
    const STYLES = `
        /* 详情页圆形 icon-only 按钮（对齐官方 排序/筛选 图标样式） */
        /* ---------- 应用内确认弹窗：深色磨砂玻璃，打开时背景降噪 ---------- */
        #fn-enh-confirm {
            position: fixed !important;
            inset: 0 !important;
            z-index: 2147483000 !important;
            display: flex !important;
            align-items: center !important;
            justify-content: center !important;
            padding: 24px !important;
            background: rgba(8, 9, 12, 0.6) !important;
            backdrop-filter: blur(10px) saturate(120%) !important;
            -webkit-backdrop-filter: blur(10px) saturate(120%) !important;
            animation: fn-enh-mask-in 0.18s ease !important;
        }
        @keyframes fn-enh-mask-in { from { opacity: 0 } to { opacity: 1 } }
        .fn-enh-confirm-panel {
            width: min(440px, 100%) !important;
            padding: 22px 24px 18px !important;
            border-radius: 14px !important;
            background: linear-gradient(180deg, #26262b 0%, #1c1c20 100%) !important;
            border: 1px solid rgba(255, 255, 255, 0.1) !important;
            box-shadow: 0 24px 60px rgba(0, 0, 0, 0.6) !important;
            color: #f1f2f6 !important;
            text-align: left !important;
            animation: fn-enh-panel-in 0.22s cubic-bezier(0.16, 1, 0.3, 1) !important;
        }
        @keyframes fn-enh-panel-in {
            from { opacity: 0; transform: translateY(10px) scale(0.985) }
            to { opacity: 1; transform: none }
        }
        .fn-enh-confirm-panel h3 {
            margin: 0 0 12px !important;
            font-size: 16px !important;
            font-weight: 600 !important;
            line-height: 1.4 !important;
            display: flex !important;
            align-items: center !important;
            gap: 9px !important;
        }
        .fn-enh-confirm-panel h3::before {
            content: "" !important;
            width: 3px !important;
            height: 15px !important;
            border-radius: 2px !important;
            background: #3b82f6 !important;
            flex-shrink: 0 !important;
        }
        .fn-enh-confirm-panel.danger h3::before { background: #ef4444 !important; }
        .fn-enh-confirm-desc {
            margin: 0 0 14px !important;
            font-size: 13.5px !important;
            line-height: 1.65 !important;
            color: rgba(255, 255, 255, 0.72) !important;
        }
        .fn-enh-confirm-list {
            margin: 0 0 14px !important;
            padding: 0 !important;
            list-style: none !important;
            display: flex !important;
            flex-direction: column !important;
            gap: 7px !important;
        }
        .fn-enh-confirm-list li {
            position: relative !important;
            padding-left: 18px !important;
            font-size: 13px !important;
            line-height: 1.55 !important;
            color: rgba(255, 255, 255, 0.72) !important;
        }
        .fn-enh-confirm-list li::before {
            content: "" !important;
            position: absolute !important;
            left: 4px !important;
            top: 8px !important;
            width: 5px !important;
            height: 5px !important;
            border-radius: 50% !important;
            background: rgba(255, 255, 255, 0.28) !important;
        }
        .fn-enh-confirm-note {
            margin: 0 0 16px !important;
            padding: 9px 12px !important;
            border-radius: 8px !important;
            background: rgba(16, 185, 129, 0.1) !important;
            border: 1px solid rgba(16, 185, 129, 0.3) !important;
            font-size: 12.5px !important;
            line-height: 1.5 !important;
            color: rgba(255, 255, 255, 0.72) !important;
        }
        .fn-enh-confirm-actions {
            display: flex !important;
            justify-content: flex-end !important;
            gap: 9px !important;
        }
        .fn-enh-confirm-btn {
            padding: 8px 18px !important;
            border-radius: 8px !important;
            border: 1px solid rgba(255, 255, 255, 0.14) !important;
            background: rgba(255, 255, 255, 0.06) !important;
            color: rgba(255, 255, 255, 0.86) !important;
            font-size: 13px !important;
            cursor: pointer !important;
            transition: background 0.15s ease, border-color 0.15s ease !important;
        }
        .fn-enh-confirm-btn:hover { background: rgba(255, 255, 255, 0.12) !important; }
        .fn-enh-confirm-btn.primary {
            background: #3b82f6 !important;
            border-color: #3b82f6 !important;
            color: #fff !important;
            font-weight: 500 !important;
        }
        .fn-enh-confirm-btn.primary:hover { background: #2563eb !important; }
        .fn-enh-confirm-btn.primary.danger {
            background: #dc2626 !important;
            border-color: #dc2626 !important;
        }
        .fn-enh-confirm-btn.primary.danger:hover { background: #b91c1c !important; }

        /* 详情页圆形 icon 按钮：尺寸、底色、配色严格对齐官方（实测值）
           官方排序/筛选按钮的真实取值（Playwright 读取 computed style）：
             button.semi-button-tertiary  44×44、border-radius 44px、
             background rgba(255,255,255,.08) 常驻圆底、color #fff 纯白、图标 16×16。
           此前做成「透明底 + 75% 白、悬停才出底色」，与并排的官方按钮相比
           明显"飘"在外面、不像同一组控件 —— 这正是用户反馈的"不融合"。 */
        .fn-enh-detail-icon-btn {
            width: 44px !important;
            height: 44px !important;
            min-width: 44px !important;
            padding: 0 !important;
            display: inline-flex !important;
            align-items: center !important;
            justify-content: center !important;
            border-radius: 44px !important;
            border: none !important;
            background: rgba(255, 255, 255, 0.08) !important;
            color: #ffffff !important;
            cursor: pointer !important;
            transition: background 0.15s ease, color 0.15s ease !important;
            vertical-align: middle !important;
            user-select: none !important;
            flex-shrink: 0 !important;
        }
        .fn-enh-detail-icon-btn svg {
            width: 16px !important;
            height: 16px !important;
            flex-shrink: 0 !important;
        }
        .fn-enh-detail-icon-btn:hover {
            background: rgba(255, 255, 255, 0.14) !important;
            color: #ffffff !important;
        }
        .fn-enh-detail-icon-btn:active {
            background: rgba(255, 255, 255, 0.2) !important;
        }

        /* 注入弹窗基础操作按钮 */
        .fn-enh-btn {
            display: inline-flex !important;
            align-items: center !important;
            gap: 6px !important;
            height: 32px !important;
            padding: 0 14px !important;
            background: rgba(255, 255, 255, 0.08) !important;
            border: 1px solid rgba(255, 255, 255, 0.15) !important;
            border-radius: 8px !important;
            color: #f1f5f9 !important;
            font-size: 13px !important;
            font-weight: 500 !important;
            cursor: pointer !important;
            transition: all 0.18s ease !important;
            user-select: none !important;
            vertical-align: middle !important;
            /* 不被 flex 容器压缩、文字不换行 —— 按钮被压窄时中文会逐字竖排 */
            flex-shrink: 0 !important;
            white-space: nowrap !important;
        }
        .fn-enh-btn:hover {
            background: rgba(99, 102, 241, 0.25) !important;
            border-color: #6366f1 !important;
            color: #ffffff !important;
            box-shadow: 0 4px 12px rgba(99, 102, 241, 0.2) !important;
        }
        .fn-enh-btn-primary {
            background: #6366f1 !important;
            border: 1px solid #6366f1 !important;
            color: #ffffff !important;
            font-weight: 600 !important;
        }
        .fn-enh-btn-primary:hover {
            background: #4f46e5 !important;
            border-color: #4f46e5 !important;
            box-shadow: 0 4px 16px rgba(99, 102, 241, 0.4) !important;
        }

        /* 全局暗黑管理弹窗遮罩 */
        #fn-music-manage-modal {
            position: fixed !important;
            inset: 0 !important;
            background: rgba(10, 9, 15, 0.82) !important;
            backdrop-filter: blur(16px) !important;
            z-index: 99999999 !important;
            display: flex !important;
            align-items: center !important;
            justify-content: center !important;
            opacity: 0 !important;
            pointer-events: none !important;
            transition: opacity 0.22s cubic-bezier(0.16, 1, 0.3, 1) !important;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", sans-serif !important;
        }
        #fn-music-manage-modal.active {
            opacity: 1 !important;
            pointer-events: auto !important;
        }
        #fn-music-manage-modal[aria-hidden="true"] { visibility: hidden !important; }
        #fn-music-manage-modal :focus-visible {
            outline: 2px solid #a5b4fc !important;
            outline-offset: 2px !important;
        }

        /* 弹窗主容器 */
        .fn-mm-container {
            background: #14121b !important;
            border: 1px solid rgba(255, 255, 255, 0.1) !important;
            border-radius: 18px !important;
            width: 1060px !important;
            max-width: 94vw !important;
            height: 82vh !important;
            max-height: 840px !important;
            display: flex !important;
            flex-direction: column !important;
            box-shadow: 0 32px 64px rgba(0, 0, 0, 0.85), 0 0 0 1px rgba(255, 255, 255, 0.05) !important;
            color: #f8fafc !important;
            overflow: hidden !important;
            animation: fn-modal-in 0.25s cubic-bezier(0.16, 1, 0.3, 1) forwards !important;
        }
        @keyframes fn-modal-in {
            from { transform: scale(0.96) translateY(10px); opacity: 0; }
            to { transform: scale(1) translateY(0); opacity: 1; }
        }

        /* 弹窗头部 */
        .fn-mm-header {
            display: flex !important;
            justify-content: space-between !important;
            align-items: center !important;
            padding: 16px 24px !important;
            border-bottom: 1px solid rgba(255, 255, 255, 0.08) !important;
            background: rgba(255, 255, 255, 0.02) !important;
            gap: 16px !important;
        }
        .fn-mm-title-box {
            display: flex !important;
            align-items: center !important;
            gap: 10px !important;
        }
        .fn-mm-title-box h3 {
            margin: 0 !important;
            font-size: 16px !important;
            font-weight: 600 !important;
            color: #ffffff !important;
            display: flex !important;
            align-items: center !important;
            gap: 8px !important;
        }
        .fn-mm-actions-top {
            display: flex !important;
            align-items: center !important;
            gap: 10px !important;
        }
        .fn-mm-action-chip {
            display: inline-flex !important;
            align-items: center !important;
            gap: 6px !important;
            padding: 6px 13px !important;
            border-radius: 8px !important;
            font-size: 12px !important;
            font-weight: 500 !important;
            cursor: pointer !important;
            border: 1px solid rgba(255, 255, 255, 0.12) !important;
            background: rgba(255, 255, 255, 0.05) !important;
            color: #cbd5e1 !important;
            transition: all 0.18s ease !important;
        }
        .fn-mm-action-chip:hover {
            background: rgba(255, 255, 255, 0.1) !important;
            color: #ffffff !important;
            border-color: rgba(255, 255, 255, 0.25) !important;
        }
        .fn-mm-action-chip.danger {
            color: #f87171 !important;
            border-color: rgba(248, 113, 113, 0.3) !important;
            background: rgba(248, 113, 113, 0.08) !important;
        }
        .fn-mm-action-chip.danger:hover {
            background: rgba(248, 113, 113, 0.18) !important;
            color: #fca5a5 !important;
        }
        .fn-mm-close {
            background: none !important;
            border: none !important;
            color: #94a3b8 !important;
            font-size: 20px !important;
            cursor: pointer !important;
            line-height: 1 !important;
            padding: 4px !important;
            border-radius: 6px !important;
            transition: color 0.15s !important;
        }
        .fn-mm-close:hover { color: #ffffff !important; background: rgba(255, 255, 255, 0.06) !important; }

        /* 主体双栏布局 */
        .fn-mm-body {
            display: grid !important;
            grid-template-columns: 340px 1fr !important;
            flex: 1 !important;
            overflow: hidden !important;
        }

        /* 左侧列表侧边栏 */
        .fn-mm-sidebar {
            display: flex !important;
            flex-direction: column !important;
            border-right: 1px solid rgba(255, 255, 255, 0.08) !important;
            background: rgba(0, 0, 0, 0.25) !important;
            overflow: hidden !important;
        }
        .fn-mm-search-box {
            padding: 14px 16px 10px !important;
        }
        .fn-mm-input-wrap {
            position: relative !important;
            width: 100% !important;
            display: flex !important;
            align-items: center !important;
        }
        .fn-mm-search-icon {
            position: absolute !important;
            left: 10px !important;
            color: #64748b !important;
            pointer-events: none !important;
        }
        .fn-mm-search-input {
            width: 100% !important;
            box-sizing: border-box !important;
            background: #0d0c14 !important;
            border: 1px solid rgba(255, 255, 255, 0.12) !important;
            border-radius: 8px !important;
            padding: 8px 12px 8px 30px !important;
            color: #f8fafc !important;
            font-size: 13px !important;
            outline: none !important;
            transition: border-color 0.2s !important;
        }
        .fn-mm-search-input:focus {
            border-color: #6366f1 !important;
        }
        .fn-mm-filter-tabs {
            display: flex !important;
            gap: 6px !important;
            padding: 0 16px 12px !important;
            overflow-x: auto !important;
            scrollbar-width: none !important;
        }
        .fn-mm-filter-tabs::-webkit-scrollbar { display: none !important; }
        .fn-mm-tab-pill {
            padding: 4px 10px !important;
            border-radius: 6px !important;
            font-size: 11px !important;
            cursor: pointer !important;
            white-space: nowrap !important;
            background: rgba(255, 255, 255, 0.04) !important;
            border: 1px solid rgba(255, 255, 255, 0.06) !important;
            color: #94a3b8 !important;
            transition: all 0.15s !important;
        }
        .fn-mm-tab-pill:hover {
            color: #ffffff !important;
            background: rgba(255, 255, 255, 0.08) !important;
        }
        .fn-mm-tab-pill.active {
            background: #6366f1 !important;
            color: #ffffff !important;
            border-color: #6366f1 !important;
            font-weight: 600 !important;
        }
        .fn-mm-artist-list {
            flex: 1 !important;
            overflow-y: auto !important;
            padding: 0 8px 16px !important;
            display: flex !important;
            flex-direction: column !important;
            gap: 3px !important;
        }
        .fn-mm-artist-item {
            display: flex !important;
            align-items: center !important;
            gap: 12px !important;
            padding: 8px 12px !important;
            border-radius: 10px !important;
            cursor: pointer !important;
            transition: all 0.15s !important;
            user-select: none !important;
            border: 1px solid transparent !important;
            width: 100% !important;
            background: transparent !important;
            text-align: left !important;
            color: inherit !important;
            font: inherit !important;
        }
        .fn-mm-artist-item:hover {
            background: rgba(255, 255, 255, 0.05) !important;
        }
        .fn-mm-artist-item.selected {
            background: rgba(99, 102, 241, 0.16) !important;
            border-color: rgba(99, 102, 241, 0.4) !important;
        }
        .fn-mm-artist-thumb {
            width: 40px !important;
            height: 40px !important;
            border-radius: 50% !important;
            object-fit: cover !important;
            background: #252436 !important;
            flex-shrink: 0 !important;
            border: 1px solid rgba(255, 255, 255, 0.1) !important;
        }
        .fn-mm-artist-info {
            flex: 1 !important;
            min-width: 0 !important;
        }
        .fn-mm-artist-name {
            display: block !important;
            font-size: 13px !important;
            font-weight: 500 !important;
            color: #f1f5f9 !important;
            white-space: nowrap !important;
            overflow: hidden !important;
            text-overflow: ellipsis !important;
            line-height: 1.3 !important;
        }
        .fn-mm-artist-sub {
            display: flex !important;
            align-items: center !important;
            gap: 6px !important;
            margin-top: 3px !important;
        }
        .fn-badge {
            font-size: 10px !important;
            padding: 1px 5px !important;
            border-radius: 4px !important;
            line-height: 1.2 !important;
        }
        .fn-badge-success { background: rgba(16, 185, 129, 0.15) !important; color: #34d399 !important; }
        .fn-badge-warning { background: rgba(245, 158, 11, 0.15) !important; color: #fbbf24 !important; }
        .fn-badge-gray { background: rgba(148, 163, 184, 0.12) !important; color: #94a3b8 !important; }
        .fn-badge-album { background: rgba(139, 92, 246, 0.15) !important; color: #a78bfa !important; }

        /* 右侧详情与操作面板 */
        .fn-mm-detail-panel {
            display: flex !important;
            flex-direction: column !important;
            overflow-y: auto !important;
            padding: 24px 28px !important;
            gap: 20px !important;
        }
        .fn-mm-artist-card {
            display: flex !important;
            align-items: center !important;
            gap: 20px !important;
            background: rgba(255, 255, 255, 0.025) !important;
            border: 1px solid rgba(255, 255, 255, 0.06) !important;
            border-radius: 14px !important;
            padding: 18px 22px !important;
        }
        .fn-mm-detail-avatar {
            width: 86px !important;
            height: 86px !important;
            border-radius: 50% !important;
            object-fit: cover !important;
            border: 2px solid #6366f1 !important;
            box-shadow: 0 4px 20px rgba(99, 102, 241, 0.3) !important;
            background: #252436 !important;
            flex-shrink: 0 !important;
        }
        .fn-mm-card-info {
            flex: 1 !important;
            min-width: 0 !important;
        }
        .fn-mm-card-name {
            font-size: 20px !important;
            font-weight: 700 !important;
            color: #ffffff !important;
            margin-bottom: 4px !important;
        }
        .fn-mm-card-path {
            font-size: 12px !important;
            color: #94a3b8 !important;
            word-break: break-all !important;
            line-height: 1.4 !important;
        }
        .fn-mm-card-actions {
            display: flex !important;
            gap: 10px !important;
            flex-shrink: 0 !important;
        }

        /* 搜图与写回区：拆成两行 —— 控件一行、同步开关一行。
           旧版把下拉、搜索框、按钮、勾选项全塞进同一个 flex-wrap 行，
           而搜索框容器是 width:100%，flex 收缩时把按钮压到只剩几像素宽，
           「搜图」两个字被挤成竖排（实测现象）。 */
        .fn-mm-search-toolbar {
            display: flex !important;
            flex-direction: column !important;
            align-items: stretch !important;
            gap: 10px !important;
        }
        .fn-mm-search-row {
            display: flex !important;
            align-items: center !important;
            gap: 10px !important;
            flex-wrap: wrap !important;
            min-width: 0 !important;
        }
        .fn-mm-platform-select {
            flex: 0 0 auto !important;
            height: 36px !important;
            background: #0d0c14 !important;
            border: 1px solid rgba(255, 255, 255, 0.12) !important;
            color: #f8fafc !important;
            padding: 0 10px !important;
            border-radius: 8px !important;
            font-size: 13px !important;
            outline: none !important;
            cursor: pointer !important;
        }
        /* 搜索行内：输入框自适应伸缩（min-width 允许收缩），按钮固定不压缩 ——
           这是「搜图」不再竖排的关键。作用域限定在 .fn-mm-search-row，
           左侧歌手搜索框仍走 .fn-mm-input-wrap 的 width:100%。 */
        .fn-mm-search-row .fn-mm-input-wrap {
            flex: 1 1 200px !important;
            width: auto !important;
            min-width: 0 !important;
        }
        .fn-mm-search-row .fn-mm-search-input {
            height: 36px !important;
            min-width: 0 !important;
            padding: 0 12px 0 30px !important;
        }
        .fn-mm-search-btn {
            flex: 0 0 auto !important;
            display: inline-flex !important;
            align-items: center !important;
            justify-content: center !important;
            gap: 6px !important;
            height: 36px !important;
            padding: 0 18px !important;
            border: 1px solid #6366f1 !important;
            border-radius: 8px !important;
            background: #6366f1 !important;
            color: #ffffff !important;
            font-size: 13px !important;
            font-weight: 600 !important;
            letter-spacing: 0.02em !important;
            white-space: nowrap !important;
            cursor: pointer !important;
            transition: background 0.18s ease, box-shadow 0.18s ease !important;
        }
        .fn-mm-search-btn svg { flex-shrink: 0 !important; }
        .fn-mm-search-btn:hover {
            background: #4f46e5 !important;
            border-color: #4f46e5 !important;
            box-shadow: 0 4px 14px rgba(99, 102, 241, 0.35) !important;
        }
        .fn-mm-search-btn:active { background: #4338ca !important; }
        .fn-mm-search-btn[disabled] {
            opacity: 0.6 !important;
            cursor: default !important;
            box-shadow: none !important;
        }
        .fn-mm-sync-check {
            display: flex !important;
            align-items: center !important;
            gap: 8px !important;
            font-size: 12px !important;
            color: #cbd5e1 !important;
            cursor: pointer !important;
            user-select: none !important;
        }
        .fn-mm-sync-check input {
            cursor: pointer !important;
            accent-color: #6366f1 !important;
        }

        /* 搜图结果网格 */
        .fn-mm-results-grid {
            display: grid !important;
            grid-template-columns: repeat(auto-fill, minmax(130px, 1fr)) !important;
            gap: 14px !important;
            flex: 1 !important;
            min-height: 240px !important;
        }
        .fn-mm-img-card {
            background: rgba(255, 255, 255, 0.03) !important;
            border: 2px solid transparent !important;
            border-radius: 12px !important;
            overflow: hidden !important;
            position: relative !important;
            aspect-ratio: 1 / 1 !important;
            cursor: pointer !important;
            transition: all 0.2s cubic-bezier(0.4, 0, 0.2, 1) !important;
            display: flex !important;
            flex-direction: column !important;
        }
        .fn-mm-img-card:hover {
            border-color: #818cf8 !important;
            transform: translateY(-2px) !important;
            box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5) !important;
        }
        .fn-mm-img-card.selected {
            border-color: #6366f1 !important;
            box-shadow: 0 0 0 2px rgba(99, 102, 241, 0.4) !important;
        }
        .fn-mm-img-card img {
            width: 100% !important;
            height: 100% !important;
            object-fit: cover !important;
            display: block !important;
        }
        .fn-mm-img-platform {
            position: absolute !important;
            bottom: 6px !important;
            left: 6px !important;
            background: rgba(0, 0, 0, 0.78) !important;
            backdrop-filter: blur(4px) !important;
            font-size: 10px !important;
            padding: 2px 6px !important;
            border-radius: 4px !important;
            color: #cbd5e1 !important;
            font-weight: 500 !important;
        }
        .fn-mm-img-overlay {
            position: absolute !important;
            inset: 0 !important;
            background: rgba(0, 0, 0, 0.45) !important;
            display: flex !important;
            align-items: center !important;
            justify-content: center !important;
            opacity: 0 !important;
            transition: opacity 0.2s !important;
        }
        .fn-mm-img-card:hover .fn-mm-img-overlay,
        .fn-mm-img-card:focus-within .fn-mm-img-overlay {
            opacity: 1 !important;
        }
        .fn-mm-apply-btn {
            background: #6366f1 !important;
            color: #ffffff !important;
            border: none !important;
            border-radius: 6px !important;
            padding: 6px 14px !important;
            font-size: 12px !important;
            font-weight: 600 !important;
            cursor: pointer !important;
            box-shadow: 0 4px 12px rgba(0, 0, 0, 0.4) !important;
        }

        /* Toast 提示 */
        #fn-enh-toast {
            position: fixed !important;
            bottom: 36px !important;
            left: 50% !important;
            transform: translateX(-50%) translateY(20px) !important;
            background: rgba(20, 18, 27, 0.95) !important;
            border: 1px solid rgba(255, 255, 255, 0.15) !important;
            box-shadow: 0 16px 36px rgba(0, 0, 0, 0.6) !important;
            color: #ffffff !important;
            padding: 10px 22px !important;
            border-radius: 24px !important;
            font-size: 13px !important;
            font-weight: 500 !important;
            z-index: 100000000 !important;
            opacity: 0 !important;
            pointer-events: none !important;
            transition: all 0.25s cubic-bezier(0.16, 1, 0.3, 1) !important;
        }
        #fn-enh-toast.show {
            opacity: 1 !important;
            transform: translateX(-50%) translateY(0) !important;
        }
    `;

    function injectStyles() {
        if (document.getElementById('fn-enh-styles')) return;
        const style = document.createElement('style');
        style.id = 'fn-enh-styles';
        style.textContent = STYLES;
        document.head.appendChild(style);
    }

    function showToast(msg, duration = 3000) {
        let t = document.getElementById('fn-enh-toast');
        if (!t) {
            t = document.createElement('div');
            t.id = 'fn-enh-toast';
            document.body.appendChild(t);
        }
        t.textContent = msg;
        t.classList.add('show');
        clearTimeout(showToast._timer);
        showToast._timer = setTimeout(() => {
            t.classList.remove('show');
        }, duration);
    }

    /* ---------- 应用内确认弹窗 ----------
       本脚本注入在飞牛音乐页面里，拿不到工具箱面板的样式，
       因此自带一套：深色磨砂玻璃 + 背景模糊降噪，与飞牛音乐同色系。
       替代原生 confirm()：原生弹窗样式割裂，且打开时背景不做处理。 */
    function askConfirm(opts = {}) {
        const {
            title = '请确认',
            desc = '',
            list = [],
            note = '',
            danger = false,
            confirmText = '确定',
            cancelText = '取消',
        } = typeof opts === 'string' ? { title: opts } : opts;

        return new Promise((resolve) => {
            const mask = document.createElement('div');
            mask.id = 'fn-enh-confirm';
            mask.setAttribute('role', 'dialog');
            mask.setAttribute('aria-modal', 'true');

            const panel = document.createElement('div');
            panel.className = 'fn-enh-confirm-panel' + (danger ? ' danger' : '');

            const h = document.createElement('h3');
            h.textContent = title;
            panel.appendChild(h);

            if (desc) {
                const p = document.createElement('p');
                p.className = 'fn-enh-confirm-desc';
                p.textContent = desc;
                panel.appendChild(p);
            }
            if (list.length) {
                const ul = document.createElement('ul');
                ul.className = 'fn-enh-confirm-list';
                for (const item of list) {
                    const li = document.createElement('li');
                    li.textContent = item;
                    ul.appendChild(li);
                }
                panel.appendChild(ul);
            }
            if (note) {
                const div = document.createElement('div');
                div.className = 'fn-enh-confirm-note';
                div.textContent = note;
                panel.appendChild(div);
            }

            const actions = document.createElement('div');
            actions.className = 'fn-enh-confirm-actions';
            const cancelBtn = document.createElement('button');
            cancelBtn.className = 'fn-enh-confirm-btn';
            cancelBtn.textContent = cancelText;
            const okBtn = document.createElement('button');
            okBtn.className = 'fn-enh-confirm-btn primary' + (danger ? ' danger' : '');
            okBtn.textContent = confirmText;
            actions.append(cancelBtn, okBtn);
            panel.appendChild(actions);
            mask.appendChild(panel);
            document.body.appendChild(mask);

            const close = (result) => {
                document.removeEventListener('keydown', onKey, true);
                mask.remove();
                if (previouslyFocused?.isConnected) previouslyFocused.focus();
                resolve(result);
            };
            const onKey = (e) => {
                if (e.key === 'Escape') { e.preventDefault(); close(false); }
                else if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); close(document.activeElement !== cancelBtn); }
                else if (e.key === 'Tab') {
                    if (e.shiftKey && document.activeElement === cancelBtn) { e.preventDefault(); okBtn.focus(); }
                    else if (!e.shiftKey && document.activeElement === okBtn) { e.preventDefault(); cancelBtn.focus(); }
                }
            };
            document.addEventListener('keydown', onKey, true);
            mask.addEventListener('click', (e) => { if (e.target === mask) close(false); });
            cancelBtn.onclick = () => close(false);
            okBtn.onclick = () => close(true);
            const previouslyFocused = document.activeElement;
            okBtn.focus();
        });
    }

    // =========================================================================
    // 管理弹窗主 DOM 与交互
    // =========================================================================
    let modalEl = null;
    let modalReturnFocus = null;
    let searchRequestId = 0;

    function escapeHtml(value) {
        return String(value ?? '').replace(/[&<>"']/g, c =>
            ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
    }

    function coverImageUrl(guid, refresh = false) {
        if (!guid) return DEFAULT_AVATAR;
        const url = `/music/api/v1/static/cover?coverId=artist_${encodeURIComponent(String(guid))}`;
        return refresh ? `${url}&t=${Date.now()}` : url;
    }

    function safeRemoteImageUrl(value) {
        try {
            const url = new URL(String(value), location.href);
            return /^(https?:)$/.test(url.protocol) ? url.href : null;
        } catch (_) {
            return null;
        }
    }

    async function responseJson(response) {
        if (response.status === 401) {
            throw new Error('请先打开 FnTools 管理页面登录，再刷新飞牛音乐。');
        }
        return response.json();
    }

    function createManageModal() {
        if (document.getElementById('fn-music-manage-modal')) return;

        modalEl = document.createElement('div');
        modalEl.id = 'fn-music-manage-modal';
        modalEl.setAttribute('role', 'dialog');
        modalEl.setAttribute('aria-modal', 'true');
        modalEl.setAttribute('aria-label', '歌手封面与分类管理');
        modalEl.setAttribute('aria-hidden', 'true');
        modalEl.inert = true;
        modalEl.innerHTML = `
            <div class="fn-mm-container">
                <div class="fn-mm-header">
                    <div class="fn-mm-title-box">
                        <h3>歌手封面与分类管理</h3>
                        <span id="fn-mm-status-tag" class="fn-badge fn-badge-album" style="font-size:11px;padding:3px 8px;">加载中...</span>
                    </div>
                    <div class="fn-mm-actions-top">
                        <button id="fn-mm-import-all-btn" class="fn-mm-action-chip" title="批量扫描所有本地歌手目录并导入 artist.jpg（自动跳过已是最新的）">
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon></svg>
                            <span>一键导入本地封面</span>
                        </button>
                        <button id="fn-mm-force-refresh-btn" class="fn-mm-action-chip" title="用其他软件改过歌手图片后，忽略时间戳全量重新导入 artist.jpg">
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"></polyline><polyline points="1 20 1 14 7 14"></polyline><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"></path></svg>
                            <span>强制刷新封面</span>
                        </button>
                        <button id="fn-mm-align-btn" class="fn-mm-action-chip danger" title="将合唱曲目对齐为专辑艺术家，移除无专辑游离歌手，使歌手列表与专辑保持整洁">
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 3H2l8 9.46V19l4 2v-8.54L22 3z"></path></svg>
                            <span>仅保留专辑艺术家</span>
                        </button>
                        <button id="fn-mm-revert-btn" class="fn-mm-action-chip" style="display:none;" title="从备份恢复原始多歌手关联">
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polyline points="1 4 1 10 7 10"></polyline><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"></path></svg>
                            <span>还原原始歌手</span>
                        </button>
                        <button id="fn-mm-close-btn" class="fn-mm-close" title="关闭">✕</button>
                    </div>
                </div>
                <div class="fn-mm-body">
                    <!-- 左侧列表 -->
                    <div class="fn-mm-sidebar">
                        <div class="fn-mm-search-box">
                            <div class="fn-mm-input-wrap">
                                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" class="fn-mm-search-icon">
                                    <circle cx="11" cy="11" r="8"></circle>
                                    <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
                                </svg>
                                <input id="fn-mm-filter-input" class="fn-mm-search-input" placeholder="搜索歌手姓名..." />
                            </div>
                        </div>
                        <div class="fn-mm-filter-tabs">
                            <button type="button" class="fn-mm-tab-pill active" data-tab="all" aria-pressed="true">全部 (<span id="fn-tab-cnt-all">0</span>)</button>
                            <button type="button" class="fn-mm-tab-pill" data-tab="has_cover" aria-pressed="false">已有封面 (<span id="fn-tab-cnt-cover">0</span>)</button>
                            <button type="button" class="fn-mm-tab-pill" data-tab="pending_import" aria-pressed="false">待导入本地 (<span id="fn-tab-cnt-pending">0</span>)</button>
                            <button type="button" class="fn-mm-tab-pill" data-tab="missing" aria-pressed="false">无封面 (<span id="fn-tab-cnt-missing">0</span>)</button>
                            <button type="button" class="fn-mm-tab-pill" data-tab="guest" id="fn-tab-guest" style="display:none;" aria-pressed="false">客串歌手 (<span id="fn-tab-cnt-guest">0</span>)</button>
                        </div>
                        <div id="fn-mm-artist-list" class="fn-mm-artist-list">
                            <div style="text-align:center;padding:40px;color:#64748b;font-size:13px;">正在加载歌手列表...</div>
                        </div>
                    </div>

                    <!-- 右侧详情 -->
                    <div id="fn-mm-detail" class="fn-mm-detail-panel">
                        <div style="text-align:center;padding:80px;color:#64748b;font-size:14px;">请在左侧选择一位歌手查看详情与搜图</div>
                    </div>
                </div>
            </div>
        `;

        document.body.appendChild(modalEl);

        // 绑定头部事件
        modalEl.querySelector('#fn-mm-close-btn').onclick = closeManageModal;
        modalEl.onclick = (e) => {
            if (e.target === modalEl) closeManageModal();
        };
        modalEl.onkeydown = (e) => {
            if (e.key === 'Escape') {
                e.preventDefault();
                closeManageModal();
            } else if (e.key === 'Tab') {
                const focusable = Array.from(modalEl.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled)'))
                    .filter(el => el.getClientRects().length > 0);
                if (!focusable.length) { e.preventDefault(); return; }
                const first = focusable[0], last = focusable[focusable.length - 1];
                if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
                else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
            }
        };
        // 列表重绘会移除当前焦点节点；此时 Esc/Tab 仍应受弹窗控制。
        document.addEventListener('keydown', (e) => {
            if (!modalEl.classList.contains('active') || modalEl.contains(document.activeElement)) return;
            if (e.key === 'Escape') {
                e.preventDefault();
                closeManageModal();
            } else if (e.key === 'Tab') {
                e.preventDefault();
                modalEl.querySelector('#fn-mm-filter-input').focus();
            }
        });

        // 注意：必须用箭头函数包一层。直接把函数赋给 onclick 会把「点击事件对象」
        // 作为第一个参数传进去，而 Event 是 truthy —— 普通导入会误入强制模式并弹确认框。
        modalEl.querySelector('#fn-mm-import-all-btn').onclick = () => doImportAllLocal(false);
        modalEl.querySelector('#fn-mm-force-refresh-btn').onclick = () => doImportAllLocal(true);
        modalEl.querySelector('#fn-mm-align-btn').onclick = doAlignAlbumArtists;
        modalEl.querySelector('#fn-mm-revert-btn').onclick = doRevertAlbumArtists;

        // 绑定搜索与过滤 Tab
        const input = modalEl.querySelector('#fn-mm-filter-input');
        input.oninput = () => {
            state.searchKw = input.value.trim().toLowerCase();
            applyFilter();
        };

        modalEl.querySelectorAll('.fn-mm-tab-pill').forEach(pill => {
            pill.onclick = () => {
                modalEl.querySelectorAll('.fn-mm-tab-pill').forEach(p => {
                    p.classList.remove('active');
                    p.setAttribute('aria-pressed', 'false');
                });
                pill.classList.add('active');
                pill.setAttribute('aria-pressed', 'true');
                state.activeTab = pill.dataset.tab;
                applyFilter();
            };
        });
    }

    async function openManageModal(targetArtistName = null) {
        injectStyles();
        createManageModal();
        modalReturnFocus = document.activeElement;
        // 歌手详情页入口必须覆盖上次筛选和 Tab，否则右侧会留在旧歌手。
        if (targetArtistName) {
            state.searchKw = '';
            state.activeTab = 'all';
            modalEl.querySelector('#fn-mm-filter-input').value = '';
            modalEl.querySelectorAll('.fn-mm-tab-pill').forEach(p => {
                const active = p.dataset.tab === 'all';
                p.classList.toggle('active', active);
                p.setAttribute('aria-pressed', String(active));
            });
        }
        modalEl.inert = false;
        modalEl.setAttribute('aria-hidden', 'false');
        modalEl.classList.add('active');
        modalEl.querySelector('#fn-mm-filter-input').focus();
        await loadArtistsAndStats(targetArtistName);
    }

    function closeManageModal() {
        if (!modalEl) return;
        modalEl.classList.remove('active');
        modalEl.setAttribute('aria-hidden', 'true');
        modalEl.inert = true;
        searchRequestId++;
        if (modalReturnFocus?.isConnected) modalReturnFocus.focus();
        modalReturnFocus = null;
    }

    // =========================================================================
    // 数据加载与筛选渲染
    // =========================================================================
    async function loadArtistsAndStats(selectName = null) {
        try {
            const [artResp, statResp] = await Promise.all([
                fetch(`${API_BASE}/artists`, { credentials: 'include' }),
                fetch(`${API_BASE}/status`, { credentials: 'include' }),
            ]);
            const artData = await responseJson(artResp);
            const statData = await responseJson(statResp);
            if (!artResp.ok || !artData.ok) throw new Error(artData.error || '加载歌手失败');
            if (!statResp.ok || !statData.ok) throw new Error(statData.error || '加载状态失败');

            state.artists = artData.artists || [];
            state.stats = statData.stats || {};
            state.albumStats = statData.album_stats || {};
            state.saveLocal = statData.save_local_artist_jpg === true;

            // 更新头部状态
            const tag = modalEl.querySelector('#fn-mm-status-tag');
            tag.textContent = `全库 ${state.stats.total || state.artists.length} 位歌手 · ${state.stats.has_cover || 0} 位已有封面`;

            // 还原按钮可见性
            const revBtn = modalEl.querySelector('#fn-mm-revert-btn');
            if (state.albumStats.has_backup) {
                revBtn.style.display = 'inline-flex';
            } else {
                revBtn.style.display = 'none';
            }

            // 更新 Tab 计数
            updateTabCounts();
            applyFilter(selectName);
            if (!modalEl.contains(document.activeElement)) {
                modalEl.querySelector('#fn-mm-filter-input').focus();
            }
        } catch (e) {
            console.error('[FnMusicEnhancer] 加载数据失败:', e);
            state.selectedArtist = null;
            modalEl.querySelector('#fn-mm-artist-list').textContent = '歌手列表加载失败，请关闭后重试。';
            modalEl.querySelector('#fn-mm-detail').textContent = '无法加载歌手详情';
            showToast('加载数据失败：' + e.message);
        }
    }

    function updateTabCounts() {
        const total = state.artists.length;
        const hasCover = state.artists.filter(a => !!a.cover_guid).length;
        // 待导入本地：本地有有效文件，且官方封面缺失/损坏
        const pendingImport = state.artists.filter(a => !!a.local_cover && !a.cover_guid).length;
        // 无封面：既无官方封面也无本地封面
        const missing = state.artists.filter(a => !a.cover_guid && !a.local_cover).length;
        // 客串歌手数量
        const guests = state.albumStats?.guest_artists_count || (state.albumStats?.guest_artists?.length || 0);

        modalEl.querySelector('#fn-tab-cnt-all').textContent = total;
        modalEl.querySelector('#fn-tab-cnt-cover').textContent = hasCover;
        modalEl.querySelector('#fn-tab-cnt-pending').textContent = pendingImport;
        modalEl.querySelector('#fn-tab-cnt-missing').textContent = missing;

        const guestTab = modalEl.querySelector('#fn-tab-guest');
        if (guestTab) {
            if (guests > 0) {
                guestTab.style.display = 'block';
                modalEl.querySelector('#fn-tab-cnt-guest').textContent = guests;
            } else {
                guestTab.style.display = 'none';
            }
        }
    }

    function applyFilter(selectName = null) {
        const kw = state.searchKw;
        const tab = state.activeTab;

        state.filteredArtists = state.artists.filter(a => {
            if (kw && !String(a.name ?? '').toLowerCase().includes(kw)) return false;

            if (tab === 'has_cover') {
                if (!a.cover_guid) return false;
            } else if (tab === 'pending_import') {
                if (!a.local_cover || a.cover_guid) return false;
            } else if (tab === 'missing') {
                if (a.cover_guid || a.local_cover) return false;
            } else if (tab === 'guest') {
                const isGuest = state.albumStats?.guest_artists?.some(g => g.id === a.id);
                if (!isGuest) return false;
            }
            return true;
        });

        renderArtistList(selectName);
    }

    function renderArtistList(selectName = null) {
        const listEl = modalEl.querySelector('#fn-mm-artist-list');
        listEl.innerHTML = '';

        if (state.filteredArtists.length === 0) {
            state.selectedArtist = null;
            listEl.innerHTML = '<div style="text-align:center;padding:40px;color:#64748b;font-size:13px;">无匹配歌手</div>';
            modalEl.querySelector('#fn-mm-detail').textContent = '请在左侧选择一位歌手';
            return;
        }

        let targetToSelect = null;

        state.filteredArtists.forEach(item => {
            const row = document.createElement('button');
            row.type = 'button';
            row.className = 'fn-mm-artist-item' + (state.selectedArtist?.id === item.id ? ' selected' : '');
            row.dataset.id = item.id;

            const coverUrl = coverImageUrl(item.cover_guid);

            const isGuest = state.albumStats?.guest_artists?.some(g => g.id === item.id);

            row.innerHTML = `
                <img class="fn-mm-artist-thumb" alt="" />
                <span class="fn-mm-artist-info">
                    <span class="fn-mm-artist-name">${escapeHtml(item.name)}</span>
                    <span class="fn-mm-artist-sub">
                        ${isGuest ? '<span class="fn-badge fn-badge-gray">客串歌手</span>' : '<span class="fn-badge fn-badge-album">专辑艺术家</span>'}
                        ${item.cover_guid ? '<span class="fn-badge fn-badge-success">官方封面</span>' : (item.local_cover ? '<span class="fn-badge fn-badge-warning">本地有图</span>' : '<span class="fn-badge fn-badge-gray">无封面</span>')}
                    </span>
                </span>
            `;
            row.querySelector('img').src = coverUrl;
            row.querySelector('img').onerror = (e) => { e.target.onerror = null; e.target.src = DEFAULT_AVATAR; };
            row.setAttribute('aria-pressed', String(state.selectedArtist?.id === item.id));

            row.onclick = () => selectArtist(item);
            listEl.appendChild(row);

            if (selectName && String(item.name ?? '').toLowerCase() === selectName.toLowerCase()) {
                targetToSelect = item;
            }
        });

        const visibleSelection = state.filteredArtists.find(a => a.id === state.selectedArtist?.id);
        // 过滤后详情必须始终属于可见列表；指定目标找不到时也不能保留旧目标。
        selectArtist(targetToSelect || visibleSelection || state.filteredArtists[0]);
    }

    function selectArtist(artist) {
        state.selectedArtist = artist;
        modalEl.querySelectorAll('.fn-mm-artist-item').forEach(el => {
            const selected = el.dataset.id === String(artist.id);
            el.classList.toggle('selected', selected);
            el.setAttribute('aria-pressed', String(selected));
        });
        renderDetailPanel(artist);
    }

    // =========================================================================
    // 右侧详情与搜图操作
    // =========================================================================
    function renderDetailPanel(artist) {
        const detailEl = modalEl.querySelector('#fn-mm-detail');
        const coverUrl = coverImageUrl(artist.cover_guid, true);

        detailEl.innerHTML = `
            <!-- 歌手信息卡片 -->
            <div class="fn-mm-artist-card">
                <img id="fn-mm-main-avatar" class="fn-mm-detail-avatar" alt="" />
                <div class="fn-mm-card-info">
                    <div class="fn-mm-card-name">${escapeHtml(artist.name)}</div>
                    <div class="fn-mm-card-path">📁 本地目录：${escapeHtml(artist.artist_dir || '未探测到')}</div>
                    ${artist.local_cover ? `<div class="fn-mm-card-path" style="color:#fbbf24;margin-top:2px;">🖼️ 本地封面：${escapeHtml(artist.local_cover)}</div>` : ''}
                </div>
                <div class="fn-mm-card-actions">
                    ${artist.local_cover ? `
                        <button id="fn-mm-import-single-btn" class="fn-enh-btn fn-enh-btn-primary" style="display:inline-flex;align-items:center;gap:6px;">
                            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon></svg>
                            <span>导入本地封面</span>
                        </button>
                    ` : ''}
                </div>
            </div>

            <!-- 在线多源搜图与写回配置 -->
            <div class="fn-mm-search-toolbar">
                <div class="fn-mm-search-row">
                    <select id="fn-mm-platform" class="fn-mm-platform-select">
                        <option value="all">全平台 (网易/QQ/酷狗)</option>
                        <option value="netease">网易云音乐</option>
                        <option value="qq">QQ 音乐</option>
                        <option value="kugou">酷狗音乐</option>
                    </select>
                    <div class="fn-mm-input-wrap">
                        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" class="fn-mm-search-icon">
                            <circle cx="11" cy="11" r="8"></circle>
                            <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
                        </svg>
                        <input id="fn-mm-online-input" class="fn-mm-search-input" placeholder="输入歌手名搜图..." />
                    </div>
                    <button id="fn-mm-do-search-btn" class="fn-mm-search-btn" type="button" title="搜索该歌手的高清封面">
                        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                            <circle cx="11" cy="11" r="8"></circle>
                            <line x1="21" y1="21" x2="16.65" y2="16.65"></line>
                        </svg>
                        <span>搜图</span>
                    </button>
                </div>
                <label class="fn-mm-sync-check">
                    <input type="checkbox" id="fn-mm-save-local-check" ${state.saveLocal ? 'checked' : ''} ${state.saveLocal ? '' : 'disabled'} />
                    <span>选图保存时同步写入本地 artist.jpg</span>
                </label>
            </div>

            <!-- 搜索结果卡片区 -->
            <div id="fn-mm-results" class="fn-mm-results-grid">
                <div style="grid-column:1/-1;text-align:center;padding:60px 0;color:#64748b;font-size:13px;">
                    点击右侧【搜图】，快速检索网易云、QQ 音乐、酷狗的高清歌手封面
                </div>
            </div>
        `;
        const mainAvatar = detailEl.querySelector('#fn-mm-main-avatar');
        mainAvatar.src = coverUrl;
        mainAvatar.onerror = () => { mainAvatar.onerror = null; mainAvatar.src = DEFAULT_AVATAR; };

        // 绑定事件
        const singleBtn = detailEl.querySelector('#fn-mm-import-single-btn');
        if (singleBtn) {
            singleBtn.onclick = () => doImportSingleLocal(artist);
        }

        const searchBtn = detailEl.querySelector('#fn-mm-do-search-btn');
        const searchInp = detailEl.querySelector('#fn-mm-online-input');
        searchInp.value = String(artist.name ?? '');
        searchBtn.onclick = () => doSearchOnline(searchInp.value.trim() || artist.name);
        searchInp.onkeydown = (e) => {
            if (e.key === 'Enter') doSearchOnline(searchInp.value.trim() || artist.name);
        };

        // 默认自动触发一次在线搜索
        doSearchOnline(artist.name);
    }

    async function doSearchOnline(kw) {
        if (!kw) return;
        const requestId = ++searchRequestId;
        const artistId = state.selectedArtist?.id;
        const resBox = modalEl.querySelector('#fn-mm-results');
        const platform = modalEl.querySelector('#fn-mm-platform').value;

        resBox.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:50px 0;color:#94a3b8;"><div class="fn-badge" style="font-size:13px;padding:6px 16px;">正在多平台搜索高清歌手封面...</div></div>';

        try {
            const resp = await fetch(`${API_BASE}/search-online?keyword=${encodeURIComponent(kw)}&platform=${platform}`, { credentials: 'include' });
            const data = await responseJson(resp);
            if (requestId !== searchRequestId || artistId !== state.selectedArtist?.id || !resBox.isConnected) return;
            if (!resp.ok || !data.ok) throw new Error(data.data?.error || data.error || '搜图失败');

            const results = data.results || [];
            if (results.length === 0) {
                resBox.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:50px 0;color:#64748b;">未搜索到匹配图片，可尝试精简歌手名重新搜索</div>';
                return;
            }

            resBox.innerHTML = '';
            results.forEach(item => {
                const safeUrl = safeRemoteImageUrl(item.avatar_url);
                if (!safeUrl) return;
                const card = document.createElement('div');
                card.className = 'fn-mm-img-card';
                const image = document.createElement('img');
                image.src = safeUrl;
                image.loading = 'lazy';
                image.alt = '候选歌手封面';
                image.onerror = () => { image.onerror = null; image.src = DEFAULT_AVATAR; };
                const label = document.createElement('div');
                label.className = 'fn-mm-img-platform';
                label.textContent = item.platform_name || item.platform || '';
                const action = document.createElement('div');
                action.className = 'fn-mm-img-overlay';
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'fn-mm-apply-btn';
                button.textContent = '应用此图';
                button.onclick = () => doApplyCover(safeUrl, artistId);
                action.appendChild(button);
                card.append(image, label, action);
                resBox.appendChild(card);
            });
        } catch (e) {
            if (requestId !== searchRequestId || !resBox.isConnected) return;
            resBox.textContent = `搜索失败：${e.message}`;
        }
    }

    async function doApplyCover(imgUrl, artistId) {
        if (state.isSaving || !state.selectedArtist || state.selectedArtist.id !== artistId) return;
        state.isSaving = true;
        const artist = state.selectedArtist;

        const syncLocal = state.saveLocal && !!modalEl.querySelector('#fn-mm-save-local-check')?.checked;
        showToast(`正在应用歌手【${artist.name}】封面...`);

        try {
            const resp = await fetch(`${API_BASE}/save-cover`, {
                method: 'POST',
                credentials: 'include',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    artist_id: artist.id,
                    artist_guid: artist.guid || '',
                    image_url: imgUrl,
                    save_local: syncLocal,
                }),
            });
            const data = await responseJson(resp);
            if (!resp.ok || !data.ok) throw new Error(data.error || data.data?.error || '保存封面失败');

            const coverGuid = data.data?.cover_guid;
            artist.cover_guid = coverGuid;

            // 更新详情与头像预览
            const newUrl = coverImageUrl(coverGuid, true);
            const avatar = modalEl.querySelector('#fn-mm-main-avatar');
            if (avatar && state.selectedArtist?.id === artist.id) avatar.src = newUrl;

            // 更新左侧列表项
            const itemRow = Array.from(modalEl.querySelectorAll('.fn-mm-artist-item'))
                .find(el => el.dataset.id === String(artist.id));
            if (itemRow) {
                const thumb = itemRow.querySelector('.fn-mm-artist-thumb');
                if (thumb) thumb.src = newUrl;
            }

            showToast(`歌手【${artist.name}】封面已更换！全端秒级生效。`);
            await loadArtistsAndStats(state.selectedArtist?.name || artist.name);
        } catch (e) {
            showToast('应用封面失败：' + e.message);
        } finally {
            state.isSaving = false;
        }
    }

    async function doImportSingleLocal(artist) {
        if (!artist.local_cover) return;
        showToast(`正在导入【${artist.name}】本地封面...`);
        try {
            const resp = await fetch(`${API_BASE}/scan-import-local`, {
                method: 'POST',
                credentials: 'include',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ artist_id: artist.id, artist_guid: artist.guid || '' }),
            });
            const data = await responseJson(resp);
            if (!resp.ok || !data.ok) throw new Error(data.data?.error || data.error || '导入失败');
            const imported = Number(data.data?.imported_count || 0);
            const upToDate = Number(data.data?.up_to_date_count || 0);
            showToast(imported ? `已导入【${artist.name}】本地封面！` :
                (upToDate ? `【${artist.name}】本地封面已是最新。` : `【${artist.name}】未找到可导入的本地封面。`));
            await loadArtistsAndStats(artist.name);
        } catch (e) {
            showToast('导入失败：' + e.message);
        }
    }

    async function doImportAllLocal(force = false) {
        if (state.isBatchOperating) return;
        if (force && !await askConfirm({
            title: '强制刷新本地封面',
            desc: '忽略时间戳，把本地 artist.jpg 全部重新导入一遍。',
            list: [
                '适用于用其他软件（Mp3tag、foobar2000 等）改过歌手图片的情况',
                '已是最新的歌手会一并重导，耗时略长',
            ],
            confirmText: '强制刷新',
        })) return;
        state.isBatchOperating = true;
        showToast(force
            ? '正在强制刷新：全量重新导入本地 artist.jpg...'
            : '正在扫描全库本地 artist.jpg 并批量导入官方库...');
        try {
            const resp = await fetch(`${API_BASE}/scan-import-local`, {
                method: 'POST',
                credentials: 'include',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ force: !!force }),
            });
            const data = await responseJson(resp);
            if (!resp.ok || !data.ok) throw new Error(data.data?.error || data.error || '批量导入失败');

            const count = data.data?.imported_count || 0;
            const upToDate = data.data?.up_to_date_count || 0;
            showToast(force
                ? `强制刷新完成！已重新导入 ${count} 位歌手封面。`
                : `导入完成：新导入 ${count} 位${upToDate ? `，另有 ${upToDate} 位已是最新` : ''}。`);
            await loadArtistsAndStats();
        } catch (e) {
            showToast('批量导入失败：' + e.message);
        } finally {
            state.isBatchOperating = false;
        }
    }

    async function doAlignAlbumArtists() {
        if (state.isBatchOperating) return;

        const guestCount = state.albumStats?.guest_artists_count || 0;
        const confirmMsg = `确认将全库曲目歌手对齐为专辑艺术家？\n\n` +
            `1. 合唱/客串曲目将统一归入对应专辑的主艺术家；\n` +
            `2. ${guestCount} 位无独立专辑的客串歌手（如左小祖咒、派伟俊等）将从歌手列表中移除；\n` +
            `3. 系统已自动生成备份表，可随时一键【还原】。\n\n` +
            `是否立即执行？`;

        if (!await askConfirm({
            title: '仅保留专辑艺术家',
            desc: confirmMsg,
            confirmText: '确认净化',
        })) return;

        state.isBatchOperating = true;
        showToast('正在执行曲目歌手对齐与客串艺人净化...');

        try {
            const resp = await fetch(`${API_BASE}/align-album-artists`, { method: 'POST', credentials: 'include' });
            const data = await responseJson(resp);
            if (!resp.ok || !data.ok) throw new Error(data.data?.error || data.error || '对齐失败');

            const alignedTracks = data.data?.aligned_tracks_count || 0;
            const removed = data.data?.removed_artists_count || 0;
            const totalNow = data.data?.total_artists_now || 0;

            showToast(`净化完成！已对齐 ${alignedTracks} 首合唱歌曲，清理 ${removed} 位冗余客串歌手，当前歌手列表收敛至 ${totalNow} 位专辑艺术家！`, 5000);
            await loadArtistsAndStats();
        } catch (e) {
            showToast('执行对齐失败：' + e.message);
        } finally {
            state.isBatchOperating = false;
        }
    }

    async function doRevertAlbumArtists() {
        if (state.isBatchOperating) return;
        if (!await askConfirm({
            title: '还原原始歌手',
            desc: '按逐行记录还原本次对齐的曲目关联与歌手。',
            note: '若相关数据在对齐后被修改，冲突行会保留并提示。',
            confirmText: '还原',
        })) return;

        state.isBatchOperating = true;
        showToast('正在按逐行记录还原歌手关联...');

        try {
            const resp = await fetch(`${API_BASE}/revert-album-artists`, { method: 'POST', credentials: 'include' });
            const data = await responseJson(resp);
            // 后端把业务结果放在 data.data.ok（外层 ok 恒为 true）——只判 data.ok 会把
            // 「没有备份表可还原」当成成功并提示「已成功还原」。
            if (!resp.ok || !data.ok) {
                throw new Error(data.data?.error || data.error || '还原失败');
            }
            if (data.data?.ok === false) {
                const pending = data.data?.pending_count;
                showToast('还原未完成：' + (data.data?.error || data.data?.message ||
                    (pending ? `${pending} 项仍待处理` : '请检查冲突条目')));
                await loadArtistsAndStats();
                return;
            }

            showToast('已还原本次对齐的歌手关联。');
            await loadArtistsAndStats();
        } catch (e) {
            showToast('还原失败：' + e.message);
        } finally {
            state.isBatchOperating = false;
        }
    }

    // =========================================================================
    // 飞牛音乐 Web 原生入口挂载（精准对齐官方 UI 规范）
    // =========================================================================
    // 工具箱里各音乐功能的开关（实时读取；读取失败时按开启处理，保持原有行为）
    const WEB_FEATURES = { cover_button: true, auto_fill_year: true };
    async function refreshWebFeatures() {
        try {
            const resp = await fetch(`${API_BASE}/settings`, { credentials: 'include' });
            const data = await responseJson(resp);
            if (resp.ok && data.ok && data.data) {
                WEB_FEATURES.cover_button = data.data.cover_button !== false;
                WEB_FEATURES.auto_fill_year = data.data.auto_fill_year !== false;
            }
        } catch (_) { /* 保持上次的值 */ }
    }

    // 详情页识别只看元素的**直接文本节点**：React 会把「{n} 首歌 · {m} 张专辑」
    // 渲染成同一元素下的多个文本节点，拼起来即可；而对每个祖先取 textContent
    // 等于把整页文本反复拼接（每次 DOM 变化防抖后一次，长列表页面很卡）。
    const STAT_RE = /首歌\s*[·・]\s*\d+\s*张专辑/;
    function ownText(el) {
        let text = '';
        for (const node of el.childNodes) {
            if (node.nodeType === 3) text += node.nodeValue;
        }
        return text.trim();
    }
    // 一次遍历文本节点，收集「N 首歌 · M 张专辑」所在元素与是否存在「播放全部」
    function scanDetailMarks() {
        const stats = [];
        let playAll = false;
        if (!document.body) return { stats, playAll };
        const seen = new Set();
        const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
            const value = node.nodeValue;
            if (!value) continue;
            const hasStat = value.includes('首歌') || value.includes('张专辑');
            const hasPlay = !playAll && value.includes('播放全部');
            if (!hasStat && !hasPlay) continue;
            const el = node.parentElement;
            if (!el || seen.has(el)) continue;
            seen.add(el);
            const text = ownText(el);
            if (hasPlay && text === '播放全部') playAll = true;
            if (hasStat && STAT_RE.test(text)) stats.push(el);
        }
        return { stats, playAll };
    }

    function mountWebButtons() {
        // 彻底移除历史上错误注入在主左侧导航栏中的按钮
        const badNavBtn = document.getElementById('fn-mm-artists-nav-btn');
        if (badNavBtn) badNavBtn.remove();

        // 清除旧版本遗留的调色盘管理按钮；管理面板仍由详情页的相机按钮打开。
        const staleManageBtn = document.getElementById('fn-mm-artists-icon-btn');
        if (staleManageBtn) staleManageBtn.remove();

        // 单歌手详情页以结构特征为主、路由为辅识别，兼容不同的官方页面路由。
        const onArtistsPath = (
            location.pathname === '/artists' || location.pathname.endsWith('/artists') ||
            location.pathname.includes('/artist')
        );
        // 先看开关与路由，再决定要不要扫描页面：
        // 「歌手封面」关闭或关掉了网页按钮时不挂载（脚本仍可能因「曲目信息同步」而加载）；
        // 不在歌手路由时也不扫描（首页、专辑页等的 DOM 变化不再触发全页文本遍历）。
        let isArtistDetail = false;
        if (WEB_FEATURES.cover_button && onArtistsPath) {
            if (new URLSearchParams(location.search).has('artistId')) {
                isArtistDetail = true;
            } else {
                const marks = scanDetailMarks();
                isArtistDetail = marks.stats.length > 0 || marks.playAll;
            }
        }
        // 逐帧守护在 DOM 刚变化后的一小段时间内逐帧核对，其余时间降频（见 ensureFrameGuard）
        if (isArtistDetail) mountWebButtons._hotUntil = performance.now() + 1500;

        // 单歌手详情页的换封面按钮只在详情路由生效。
        /* 逐帧落点守护 —— 解决「点击切 tab 时按钮会短暂出现在播放全部上方」。

           为什么单靠 MutationObserver 不够：它只能看到「节点被移除」这一类变化，
           而官方 React 重建 DOM 时也可能把我们的按钮搬到别处（甚至直接搬进
           歌手名/统计那个纵向容器里）。这类搬动不产生我们关心的 removedNodes，
           于是没有任何回调被触发；等全局观察器 250ms 后纠正时，肉眼已经看到了。

           这里在详情页期间用 rAF 每帧核对一次落点，不合法就立刻搬回：
           错位最多存在一帧（<16ms），视觉上不可见。
           只做「父节点比较 + 必要时 appendChild」，不重算按钮行，开销可忽略；
           离开详情页立即停表，不做无谓轮询。 */
        /* 行内对齐闸门 —— 「先出现在上面、再滑下来」的另一条成因（取自官方 bundle）：
           歌手头部外层行 div.mt-super-loose.flex.w-full.flex-wrap 里，歌曲 tab 的工具栏
           是一个 w-full 的动画容器。切换歌手的渲染中间态里按钮可能先落进外层行，
           随后 React 把新的工具栏**追加在按钮之后** —— 按钮独占一行排在「播放全部」上方。
           按钮始终没离开缓存的行、行也没移动，上面两道守护都不会触发，
           只能等全局观察器 250ms 后重新解析才归位，肉眼正好看到「在上面一下再下来」。
           判据：按钮不得高于同一行里的官方图标按钮（允许窄屏换行落到下方）。
           不满足就保持隐形，并在下一帧重新解析按钮行，不等防抖。 */
        const officialAnchor = (btn, row) => {
            const cached = mountWebButtons._anchor;
            if (cached && cached.isConnected && cached !== btn && row.contains(cached)) {
                const r = cached.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) return cached;
            }
            mountWebButtons._anchor = null;
            for (const el of row.querySelectorAll('button, span')) {
                if (el === btn || btn.contains(el) || el.closest('#fn-enh-action-btn')) continue;
                if ((el.textContent || '').trim() || !el.querySelector('svg')) continue;
                const r = el.getBoundingClientRect();
                if (r.width >= 32 && r.width <= 56 && Math.abs(r.width - r.height) <= 8) {
                    mountWebButtons._anchor = el;
                    return el;
                }
            }
            return null;
        };
        const notAboveOfficial = (btn, row) => {
            const anchor = officialAnchor(btn, row);
            if (!anchor) return true;               // 行里没有官方图标可比（极端布局）：不拦
            const a = anchor.getBoundingClientRect();
            const b = btn.getBoundingClientRect();
            return (b.top + b.bottom) / 2 >= (a.top + a.bottom) / 2 - 6;
        };
        const scheduleRemount = () => {
            const now = performance.now();
            if (mountWebButtons._remountPending || now - (mountWebButtons._remountAt || 0) < 60) return;
            mountWebButtons._remountPending = true;
            requestAnimationFrame(() => {
                mountWebButtons._remountPending = false;
                mountWebButtons._remountAt = performance.now();
                mountWebButtons();
            });
        };

        const ensureFrameGuard = () => {
            if (mountWebButtons._frameGuard) return;
            const tick = () => {
                mountWebButtons._frameGuard = requestAnimationFrame(tick);
                const target = mountWebButtons._btn;
                const row = mountWebButtons._row;
                if (!target || !row) return;
                // 降频：DOM 刚变化（官方重渲染、切 tab）或按钮正隐形等待显形时逐帧核对；
                // 页面静止时每 12 帧（约 200ms）才核对一次，避免每帧多次 getBoundingClientRect。
                const hot = performance.now() < (mountWebButtons._hotUntil || 0) ||
                    target.style.visibility === 'hidden';
                if (!hot) {
                    mountWebButtons._idleTick = ((mountWebButtons._idleTick || 0) + 1) % 12;
                    if (mountWebButtons._idleTick !== 0) return;
                }
                // 缓存行已被卸载：若按钮仍挂在页面某处，照样做对齐校验，不对就隐形并重解析
                if (!row.isConnected) {
                    const host = target.parentElement;
                    if (target.isConnected && host && !notAboveOfficial(target, host)) {
                        target.style.visibility = 'hidden';
                        scheduleRemount();
                    }
                    return;
                }
                // ① 位置稳定监测：**所在行在移动时让按钮隐形**，稳定后再显形。
                //    这是「先出现在上面、再滑下来」的正解 —— 官方详情页分阶段渲染，
                //    按钮行会从偏上的位置滑到最终位置；按钮始终在行里（所以下面的落点
                //    判据不会触发、控制台也没有告警），但那一行在动。
                //    只监测行本身，比逐帧比对按钮坐标更早发现移动、也更省。
                // ⓪ 行内对齐：按钮排到了官方控件上方（见 notAboveOfficial）就隐形并立即重解析
                if (target.parentElement === row && !notAboveOfficial(target, row)) {
                    target.style.visibility = 'hidden';
                    mountWebButtons._rowStable = 0;
                    scheduleRemount();
                    return;
                }
                const rr = row.getBoundingClientRect();
                const posKey = `${Math.round(rr.x)},${Math.round(rr.y)}`;
                if (posKey !== mountWebButtons._rowPos) {
                    mountWebButtons._rowPos = posKey;
                    mountWebButtons._rowStable = 0;
                    target.style.visibility = 'hidden';      // 行一动就藏起来
                } else if (target.style.visibility === 'hidden') {
                    if ((mountWebButtons._rowStable = (mountWebButtons._rowStable || 0) + 1) >= 2) {
                        target.style.visibility = '';        // 连续两帧没动才显形
                        mountWebButtons._rowStable = 0;
                    }
                }

                // ② 落点纠正：只在真的离开这一行时才搬
                if (target.parentElement !== row) {
                    // 判据只到「是否还在这一行里」为止，**不要求它是最后一个子元素**。
                    // 官方会往按钮行里追加它自己的控件，那时按钮位置本来就是对的；
                    // 把「不在末尾」也算成错位、强行 appendChild 拖到末尾，反而会打乱
                    // 官方顺序并造成肉眼可见的跳动 —— 实测告警里 movedTo 与 expected
                    // 是同一个容器，正是这个误判。
                    if (!mountWebButtons._warnedMisplace) {
                        mountWebButtons._warnedMisplace = true;
                        console.warn('[FnTools] 换封面按钮离开了按钮行，已自动搬回。'
                            + '若你愿意反馈，请把这条信息发给开发者：', {
                                movedTo: target.parentElement
                                    ? `${target.parentElement.tagName}.${String(target.parentElement.className).slice(0, 60)}`
                                    : '(已脱离文档)',
                                expected: `${row.tagName}.${String(row.className).slice(0, 60)}`,
                                rowChildren: Array.from(row.children)
                                    .map(c => `${c.tagName}.${String(c.className).slice(0, 26)}`),
                                pathname: location.pathname,
                            });
                    }
                    row.appendChild(target);
                    settleThenReveal(target);
                }
            };
            mountWebButtons._frameGuard = requestAnimationFrame(tick);
        };
        const stopFrameGuard = () => {
            if (mountWebButtons._frameGuard) cancelAnimationFrame(mountWebButtons._frameGuard);
            mountWebButtons._frameGuard = 0;
            mountWebButtons._row = null;
            mountWebButtons._btn = null;
            mountWebButtons._rowPos = '';
            mountWebButtons._rowStable = 0;
            mountWebButtons._anchor = null;
        };

        /* 让按钮「无声地」出现在新位置：先隐形，等它所在位置连续两帧不变再显形。
           为什么每次搬动都要做：官方详情页分阶段渲染 —— 先出一版布局（按钮行偏上），
           随后歌手信息与封面撑开，按钮行才落到最终位置。按钮始终在正确的行里
           （所以守护器不会告警），但**那一行在动**，用户就会看到按钮「先在上面、再滑下来」。
           只在「创建按钮」时隐藏是不够的：切页/切 tab 时按钮是被搬过去的、节点复用，
           根本走不到创建分支，移动依然可见。
           隐藏期间按钮照样跟着布局走，只是看不见；最多等 10 帧，位置稳定两帧即显形。 */
        const settleThenReveal = (btn) => {
            btn.style.visibility = 'hidden';
            let prevKey = '';
            let stable = 0;
            const step = (n) => {
                if (!btn.isConnected) return;          // 已被移除，无需再管
                // 落点不对（排在官方控件上方）时绝不显形，交给逐帧守护重解析后再显形
                const row = btn.parentElement;
                const aligned = !row || notAboveOfficial(btn, row);
                if (n > 10) { if (aligned) btn.style.visibility = ''; return; }
                const r = btn.getBoundingClientRect();
                const key = `${Math.round(r.x)},${Math.round(r.y)}`;
                if (key === prevKey) {
                    if (++stable >= 2 && aligned) { btn.style.visibility = ''; return; }
                } else {
                    prevKey = key;
                    stable = 0;
                }
                requestAnimationFrame(() => step(n + 1));
            };
            requestAnimationFrame(() => step(0));
        };

        if (isArtistDetail) {
            // 官方详情页结构（取自前端 bundle，两个 tab 布局不同）：
            //   <div className="min-w-0 flex-1">
            //     <ArtistHeader/>                        // 歌手名 + "N 首歌 · M 张专辑"
            //     <div className="... flex ... gap-2">   ← 按钮应落在这一行
            //       {歌曲 tab：<播放全部 + 排序/筛选/选择 工具栏>}
            //       {专辑 tab：<排序按钮>}
            // 以**官方排序/筛选按钮所在行**为锚点，两个 tab 都能落到同一视觉位置；
            // 旧实现插进「播放全部」的父容器，歌曲 tab 下会落进工具栏内层导致错位换行。
            // 详情页结构（实测）：
            //   <div class="flex max-w-full flex-wrap items-center gap-2">   ← 按钮行
            //     <button>播放全部</button><span aria-label="排序">…</span><span aria-label="筛选">…</span>
            //   </div>
            //
            // 重要教训：**不要用「N 首歌 · M 张专辑」定位作用域**。
            // 侧边栏歌手列表里每位歌手都带这段文字，实测页面上有 24 个匹配叶子节点，
            // 会全部命中侧边栏，把作用域指到错误的地方。
            // 反过来以「播放全部」为唯一锚点（全页仅 1 个）推导容器才可靠。

            const inNoise = (el) => !!(el.closest('aside') || el.closest('nav') ||
                el.closest('#fn-music-manage-modal') || el.closest('#fn-enh-action-btn'));

            // 官方「图标动作按钮」的判据：纯图标、无可见文字、44×44 圆形。
            // 尺寸过滤是关键 —— 官方前端里带 svg 的 span/div 到处都是，
            // 不卡尺寸就会把外层包装容器也当成按钮，进而把「按钮行」定位到包装层，
            // 结果按钮被追加到包装层末尾而不是与官方图标同行。
            const isOfficialIconBtn = (el) => {
                if (!el || el.id === 'fn-enh-action-btn') return false;
                if (inNoise(el)) return false;
                if ((el.textContent || '').trim()) return false;      // 「播放全部」这类带文字的跳过
                if (!el.querySelector || !el.querySelector('svg')) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 32 && r.width <= 56 && Math.abs(r.width - r.height) <= 8;
            };

            // 按钮行必须是**横向** flex 容器。
            // 只判 display 含 'flex' 不够：歌手名 + 「N 首歌 · M 张专辑」那一段是
            // flex-col，同样满足 display: flex。一旦被误选，按钮会被追加到它的末尾 ——
            // 表现为按钮短暂出现在「播放全部」上方（用户反馈的现象），
            // 等全局观察器下一轮校正才归位。
            const isHorizontalFlexRow = (el) => {
                const cs = window.getComputedStyle(el);
                return cs.display.includes('flex') && !cs.flexDirection.startsWith('column');
            };

            // 先按「子元素很少 + 无文字 + 含 svg」粗筛（便宜），再做尺寸判定（会触发重排）。
            // 子元素数量先卡住：图标按钮只包一两层 svg，大容器（歌曲列表等）直接跳过，
            // 不再对它们取整棵子树的 textContent。
            const iconBtnCandidates = (root) => Array.from(root.querySelectorAll('span, button, div'))
                .filter(el => el.childElementCount <= 3 && el.id !== 'fn-enh-action-btn' &&
                    el.querySelector && el.querySelector('svg') && !inNoise(el) &&
                    !(el.textContent || '').trim());

            // 详情页头部容器 = 同时含「N 首歌 · M 张专辑」统计文本与「官方图标按钮」的**最小**容器。
            // 锚点用统计文本，但必须排除侧边栏 —— 侧边栏每位歌手都带这段文字
            // （实测 24 处），否则作用域会被指到歌手列表里。
            //
            // 注意：**不要要求存在 h1/h2/h3**。实测官方前端的歌手名并不是标题元素，
            // 页面上一个标题都没有；旧实现把标题当必要条件，函数一直返回 null，
            // 只是靠调用方 `resolveDetailHeader() || document` 兜底才碰巧能用 ——
            // 一旦去掉那个兜底（它会命中播放器之类无关区域），按钮就直接不显示了。
            const resolveDetailHeader = () => {
                // 每次都重新扫描：补挂守护会在之后的帧里调用这里，那时 DOM 可能已被官方重建
                const leaves = scanDetailMarks().stats
                    .filter(el => el.children.length === 0 && /^(DIV|SPAN|P)$/.test(el.tagName));
                for (const leaf of leaves) {
                    if (inNoise(leaf)) continue;
                    let node = leaf.parentElement;
                    for (let i = 0; i < 5 && node && node !== document.body; i++) {
                        if (iconBtnCandidates(node).some(isOfficialIconBtn)) return node;
                        node = node.parentElement;
                    }
                }
                return null;
            };

            // 按钮行 = **官方图标按钮的直接父元素**（实测两个 tab 都成立）：
            //   歌曲 tab：div.relative.min-h-11.w-full.overflow-hidden
            //             └ div.flex.max-w-full.flex-wrap.items-center.gap-2        ← 按钮行
            //   专辑 tab：div.mt-super-loose.flex.w-full.flex-wrap.items-center.gap-2 ← 按钮行
            // 旧实现向上找「含图标按钮的 flex 祖先」，专辑 tab 下会一路命中头部容器
            // （div.min-w-0.flex-1），按钮被追加到头部末尾 ——
            // 表现为掉到排序按钮下方**另起一行**（实测坐标准确复现）。
            const resolveActionRow = () => {
                // 头部算不出来（页面正在重渲染）时**不退回全页搜索**：
                // 那会命中播放器/其它区域的图标，把按钮挂到毫不相干的位置。
                // 宁可这一轮不动作，交给全局观察器下一轮再试。
                const scope = resolveDetailHeader();
                if (!scope) return null;
                const found = [];
                for (const el of iconBtnCandidates(scope)) {
                    if (!isOfficialIconBtn(el)) continue;
                    const parent = el.parentElement;
                    if (!parent) continue;
                    if (!isHorizontalFlexRow(parent)) continue;
                    const cls = typeof parent.className === 'string' ? parent.className : '';
                    const label = (el.getAttribute('aria-label') || el.getAttribute('title') || '').trim();
                    found.push({
                        row: parent,
                        wrap: cls.includes('flex-wrap'),   // 官方按钮行都带 flex-wrap
                        named: label.includes('排序') || label.includes('筛选') ||
                            /sort|filter/i.test(label),
                    });
                }
                if (!found.length) return null;

                // 官方图标按钮外面通常还套着一层 <span class="inline-flex">
                // （Tooltip / Dropdown 触发器的包装）。直接取按钮的父元素会选中这层包装，
                // 新按钮就被塞进包装内部 —— 实测表现为排序与搜图挤成一团、把「筛选」挤出该行。
                // 因此只保留**最外层**的候选容器（不再被其它候选容器包含）。
                const outermost = found.filter(a => !found.some(b =>
                    b.row !== a.row && b.row.contains(a.row)));
                const pool = outermost.length ? outermost : found;
                const pick = pool.find(c => c.wrap && c.named) || pool.find(c => c.wrap) ||
                    pool.find(c => c.named) || pool[0];
                return pick.row;
            };

            // 解析歌手名：在头部容器里取字号最大的短文本（跳过按钮与统计文案）。
            // 同样**不使用**「N 首歌 · M 张专辑」定位 —— 侧边栏列表里到处都是这段文字。
            // 也不再向上找 h1 —— 页面上没有标题元素，那会让容器一路退到 body，
            // 把整页文本都变成候选。
            const resolveArtistName = (container) => {
                if (!container || !container.querySelectorAll) return '';

                let name = '';
                let maxFs = 0;
                container.querySelectorAll('h1, h2, h3, div, span, p').forEach(n => {
                    if (n.children.length > 0) return;      // 只看叶子节点，避免取到整块容器
                    const t = (n.textContent || '').trim();
                    // 上限放宽到 120：「...And You Will Know Us By The Trail Of Dead」这类
                    // 歌手名有 40+ 字符，旧的 30 字符上限会让歌手名解析为空，整个挂载/纠正
                    // 分支被跳过，按钮停在补挂守护随手放下的位置（排到「播放全部」上方）。
                    // 作用域已限定在详情头部，字号最大者即歌手名，不会误取长段落。
                    if (!t || t.length > 120) return;
                    if (t.includes('播放全部') || t.includes('首歌') || t.includes('专辑') ||
                        t.includes('排序') || t.includes('筛选')) return;
                    const fs = parseFloat(window.getComputedStyle(n).fontSize) || 0;
                    // 门槛取 13px 而不是 16px：实测官方歌手名就是 14px（1600/1280/1024
                    // 三种视口下一致）。卡 16px 会让 artistName 永远解析为空 →
                    // 按钮根本挂不上（控制台报「未能挂载」）；偶尔"挂上"是因为退而取到了
                    // 别的更大字号文本，那更糟 —— 点开会打开错误的歌手。
                    // 容器内取「字号最大的短文本」本身已经足够定位歌手名。
                    if (fs > maxFs && fs >= 13) { maxFs = fs; name = t; }
                });
                return name;
            };

            // 记住当前绑定的歌手名：官方 SPA 切歌手时按钮节点可能被复用，
            // 若闭包里始终是第一位歌手，点开的就是错误的歌手。
            if (typeof mountWebButtons._detailArtist !== 'string') {
                mountWebButtons._detailArtist = '';
            }


            /* 即时补挂：官方 React 重渲染会把「它不认识的子节点」一并移除 ——
               也就是我们插进去的按钮。全局 MutationObserver 带 250ms 防抖，
               实测切 tab 时按钮会先消失、近 300ms 后才回来，肉眼能明显看到闪一下
               （用户反馈的「每次点击都要闪一下才出现」）。
               这里再挂一个精准观察器，只在「按钮本身被摘掉」时用 rAF 于下一帧补回，
               空窗压到一帧以内。
               观察目标必须是 document.body：切 tab 时官方会重建详情页整棵子树，
               连头部容器都被换成新节点（实测 currentBtnRowMarked = 新节点），
               挂在其上的观察器随之失效 —— 这一点踩过坑。
               回调只按「被移除的节点是否包含本按钮」判断，动画等高频变更不会触发重算。 */
            const guardActionRow = (btn, row) => {
                if (!btn) return;
                const prev = mountWebButtons._guard;
                if (prev && prev.btn === btn && prev.observer) return;    // 已在守同一个按钮
                if (prev && prev.observer) prev.observer.disconnect();
                const state = { btn, lastRow: row || null, scheduled: false, tries: 0, observer: null };
                state.observer = new MutationObserver((muts) => {
                    let lost = false;
                    for (const m of muts) {
                        for (const n of m.removedNodes) {
                            if (n.nodeType !== 1) continue;
                            if (n === state.btn || (n.contains && n.contains(state.btn))) {
                                lost = true;
                                break;
                            }
                        }
                        if (lost) break;
                    }
                    if (!lost || state.scheduled) return;
                    state.scheduled = true;
                    state.tries = 0;
                    const restore = () => {
                        state.scheduled = false;
                        // 必须用保存的引用：按钮此刻已被移出文档，querySelector 必然返回
                        // null —— 用它做判断等于每次都在这里放弃补挂（实测踩过这个坑）。
                        const target = state.btn;
                        if (!target) return;
                        const currentRow = resolveActionRow();
                        if (currentRow) {
                            state.lastRow = currentRow;
                            if (target.parentElement !== currentRow) {
                                currentRow.appendChild(target);
                                settleThenReveal(target);
                            }
                            // 同步逐帧守护的缓存行：否则它还盯着已卸载的旧行、每帧直接返回，
                            // 按钮之后被官方工具栏挤到上方时不会有任何纠正。
                            mountWebButtons._row = currentRow;
                            return;
                        }
                        // 先挂回**上次确认过的行**，绝不退化到「某个 flex 祖先」——
                        // 那正是按钮跑到错误位置（如「播放全部」上方）的成因。
                        if (state.lastRow) {
                            if (state.lastRow.isConnected) {
                                // 宿主行还在：属切 tab 的渲染中间态，挂回去即可
                                if (target.parentElement !== state.lastRow) {
                                    state.lastRow.appendChild(target);
                                }
                            } else {
                                // 宿主整棵子树已被卸载（切到首页等）。此时再补挂只会把
                                // 按钮塞进别的容器 —— 直接摘掉，回到歌手页会重建。
                                target.remove();
                            }
                            return;
                        }
                        if (++state.tries <= 3) {
                            // 还没确认过按钮行、且页面仍在渲染：再等一帧
                            state.scheduled = true;
                            requestAnimationFrame(restore);
                        }
                    };
                    requestAnimationFrame(restore);
                });
                state.observer.observe(document.body, { childList: true, subtree: true });
                mountWebButtons._guard = state;
            };

            const header = resolveDetailHeader();
            const row = resolveActionRow();
            const artistName = resolveArtistName(header || row);

            // 页面还在渲染（按钮行尚未出现）时不做任何挂载，
            // 更不能退回到「最近的 flex 祖先」—— 那会把按钮挂到页面级容器上，
            // 表现为跑到右上角（实测踩过）。等 MutationObserver 下一轮再试。
            if (row && artistName) {
                let btn = document.querySelector('#fn-enh-action-btn');
                if (!btn) {
                    injectStyles();
                    btn = document.createElement('button');
                    btn.id = 'fn-enh-action-btn';
                    btn.className = 'fn-enh-detail-icon-btn';
                    btn.setAttribute('title', '更换歌手封面');
                    btn.setAttribute('aria-label', '更换歌手封面');
                    btn.innerHTML = `
                        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                            <path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/>
                            <circle cx="12" cy="13" r="4"/>
                        </svg>
                    `;
                    btn.onclick = (e) => {
                        e.stopPropagation();
                        // 读共享变量而非创建时的常量：切歌手后仍指向当前歌手
                        openManageModal(mountWebButtons._detailArtist || artistName);
                    };
                    // 新按钮先隐形，等它所在的那一行**位置稳定**后再显形。
                    //
                    // 为什么需要：官方详情页是分阶段渲染的 —— 先出一版布局（按钮行还在
                    // 偏上的位置），随后歌手信息/封面撑开，按钮行才落到最终位置。
                    // 按钮始终在自己那一行里（所以守护器的「是否离开行」判据不会触发、
                    // 控制台也没有告警），但**那一行在移动**，用户就会看到按钮
                    // 「先出现在上面，再跟着滑下来」。
                    // 隐藏期间按钮照样跟着布局走，只是看不见 —— 移动过程因此不可见。
                    // 最多等 8 帧（约 130ms），位置连续 2 帧不变即显形，正常路径下
                    // 通常 2~3 帧就恢复了，肉眼只是一次普通出现。
                    settleThenReveal(btn);
                }
                // 每次都校正位置：切 tab 会让官方重渲染按钮行，
                // 旧按钮可能还留在已隐藏的容器里（等于消失），必须搬到当前行。
                //
                // 判据只看「是否在这一行里」，**不看是否在末尾**：
                // 官方会往按钮行追加它自己的控件（实测行里还有个 aria="多选" 的按钮），
                // 于是按钮经常会「在行内但不在末尾」。若把这种情况也当成需要校正、
                // 每轮都 appendChild 拖回末尾，按钮就会在行内反复跳动 ——
                // 用户看到的「闪一下」有一半来自这里。
                if (btn.parentElement !== row) {
                    row.appendChild(btn);   // 只有真的离开了这一行才搬
                    settleThenReveal(btn);  // 搬完先隐形，等位置稳定再显形（避免看到移动过程）
                }
                guardActionRow(btn, row);
                // 缓存当前落点并启动逐帧守护（见 ensureFrameGuard 说明）
                mountWebButtons._row = row;
                mountWebButtons._btn = btn;
                ensureFrameGuard();
                // 同步当前歌手名（仅在有值时覆盖，避免解析失败把可用值清空）
                mountWebButtons._detailArtist = artistName;
                mountWebButtons._detailMisses = 0;
            } else if (row && !artistName && document.querySelector('#fn-enh-action-btn')) {
                // 按钮行在但歌手名解析失败：按钮可能是上一位歌手留下的，
                // 点开会打开错误的歌手，位置也未经校正 —— 先隐藏，下一轮解析成功再显形。
                const leftover = document.querySelector('#fn-enh-action-btn');
                leftover.style.visibility = 'hidden';
                mountWebButtons._detailArtist = '';
            } else if ((mountWebButtons._detailMisses = (mountWebButtons._detailMisses || 0) + 1) >= 5 &&
                       !mountWebButtons._warnedDetail) {
                // 已在歌手详情页却挂不上。刚进入详情页时按钮行还没渲染，偶发一两次属正常 ——
                // 连续 5 轮仍失败才值得报出来，否则控制台被时序噪音占满、真正的故障反而被淹没。
                mountWebButtons._warnedDetail = true;
                console.warn(
                    '[FnTools] 未能挂载「更换歌手封面」按钮，请把这条信息反馈给开发者：',
                    {
                        pathname: location.pathname,
                        search: location.search,
                        hasHeader: !!header,
                        hasActionRow: !!row,
                        artistName: artistName || '(未解析到歌手名)',
                    }
                );
            }
        } else {
            // 不在歌手详情页：把按钮清掉，并**断开补挂守护器**。
            // 两个都必须做，缺一不可：
            //   · 官方 SPA 切页时会复用部分容器（首页右上角那组圆形按钮就是），
            //     按钮若挂在被复用的节点里就会跟着留到首页；
            //   · 而只要守护器还活着，它会在按钮被摘掉的瞬间又补回去 ——
            //     哪怕当前已经是首页，于是首页也冒出一个换封面图标。
            // 用户反馈的「首页不该有这个图标」正是这两件事叠加的结果。
            const stale = document.querySelector('#fn-enh-action-btn');
            if (stale) stale.remove();
            const guard = mountWebButtons._guard;
            if (guard && guard.observer) guard.observer.disconnect();
            mountWebButtons._guard = null;
            stopFrameGuard();
        }
    }

    // 飞牛首次导入 FLAC 时会把 YEAR 写入曲目年份，但当前扫描链路漏映射
    // Vorbis/FLAC 的标准 DATE。监听官方 fileScan 任务结束后，只给年份为空的
    // 曲目补写歌曲自身的时间标签；不改音频文件，也不覆盖已有年份。
    function installPostScanYearRepair() {
        if (window.__fnMusicYearRepairInstalled) return;
        window.__fnMusicYearRepairInstalled = true;

        const nativeFetch = window.fetch;
        let scanWatch = null;

        function requestPath(input) {
            try {
                const value = typeof input === 'string' || input instanceof URL
                    ? input : input?.url;
                return value ? new URL(value, location.href).pathname.replace(/\/+$/, '') : '';
            } catch (_) { return ''; }
        }

        function requestMethod(input, init) {
            return String(init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
        }

        function collectTasks(value, depth = 0) {
            if (depth > 4 || value == null) return [];
            if (Array.isArray(value)) {
                return value.filter(x => x && typeof x === 'object' && !Array.isArray(x));
            }
            if (typeof value !== 'object') return [];
            for (const key of ['data', 'list', 'tasks', 'result', 'payload']) {
                if (value[key] !== undefined) {
                    const found = collectTasks(value[key], depth + 1);
                    if (found.length) return found;
                }
            }
            return [];
        }

        function createdAtMs(task) {
            const raw = task?.createdAt;
            if (typeof raw === 'number' || /^\d+$/.test(String(raw || ''))) {
                const n = Number(raw);
                return n > 0 && n < 1e12 ? n * 1000 : n;
            }
            const parsed = Date.parse(String(raw || ''));
            return Number.isFinite(parsed) ? parsed : 0;
        }

        async function autoFillEnabled() {
            // 每次扫描结束时实时读取：fail-closed，仅在明确确认 auto_fill_year === true 时才自动执行，
            // 避免接口报错、超时或未鉴权时误触发补齐写入。
            try {
                const resp = await nativeFetch(`${API_BASE}/settings`, { credentials: 'include' });
                const data = await responseJson(resp);
                return Boolean(resp.ok && data?.ok === true && data?.data?.auto_fill_year === true);
            } catch (_) { return false; }
        }

        async function repairEmptyYears(afterId = null) {
            if (!await autoFillEnabled()) return;
            if (!Number.isSafeInteger(afterId) || afterId < 0) {
                console.warn('[FnTools] 缺少有效的入库水位 after_id，已跳过自动补年以避免全库扫描');
                showToast('曲库扫描已完成；未能读取入库水位，已跳过自动补年，请按需手动补齐。', 5000);
                return;
            }
            const tokenMatch = document.cookie.match(/(?:^|;\s*)music-token=([^;]+)/);
            const token = tokenMatch ? decodeURIComponent(tokenMatch[1]) : '';
            if (!token) {
                showToast('曲库扫描已完成；未读取到音乐登录令牌，请保持登录后手动补齐空缺年份。', 6000);
                return;
            }

            showToast('曲库扫描完成，正在从歌曲内嵌时间补齐空缺年份…', 5000);
            const suffix = `?after_id=${encodeURIComponent(afterId)}`;
            // 后端同一时间只允许一个重量级扫描：遇到「扫描进行中」稍等再试（最多约 1 分钟）
            let scanResp, scanData;
            for (let attempt = 0; ; attempt++) {
                scanResp = await nativeFetch(`${API_BASE}/missing-years${suffix}`, { credentials: 'include' });
                scanData = await responseJson(scanResp);
                if (!(scanData && scanData.busy) || attempt >= 6) break;
                await new Promise(resolve => setTimeout(resolve, 10000));
            }
            if (!scanResp.ok || !scanData.ok) {
                throw new Error(scanData.error || '读取空缺年份失败');
            }
            const items = scanData.data?.items || [];
            if (!items.length) {
                return;
            }

            let updated = 0, failed = 0, skipped = 0;
            for (let offset = 0; offset < items.length; offset += 100) {
                const batch = items.slice(offset, offset + 100);
                const resp = await nativeFetch(`${API_BASE}/refresh-missing-years`, {
                    method: 'POST',
                    credentials: 'include',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ guids: batch.map(item => item.guid), token }),
                });
                const result = await responseJson(resp);
                if (!resp.ok || !result.ok) throw new Error(result.error || '写入空缺年份失败');
                updated += Number(result.data?.refreshed || 0);
                failed += Number(result.data?.failed_count || 0);
                skipped += Number(result.data?.already_set || 0);
            }
            if (updated || failed || skipped) {
                showToast(`日期兼容补齐：写入 ${updated} 首${skipped ? `，跳过已有年份 ${skipped} 首` : ''}${failed ? `，失败 ${failed} 首` : ''}`, failed ? 6000 : 4500);
            }
        }

        function finishScan(watch) {
            if (!watch || scanWatch !== watch || watch.repairStarted) return;
            watch.repairStarted = true;
            clearTimeout(watch.fallbackTimer);
            // 官方 API 启动扫描后会先创建任务；留一小段时间让索引事务落库。
            setTimeout(() => {
                repairEmptyYears(Number.isSafeInteger(watch.afterId) && watch.afterId >= 0 ? watch.afterId : null).catch(err => {
                    console.error('[FnTools] 扫描后日期兼容补齐失败：', err);
                    showToast('扫描后日期补齐失败：' + (err.message || err), 6000);
                });
            }, 1800);
        }

        function observeTaskResponse(response, watch) {
            response.clone().json().then(payload => {
                if (scanWatch !== watch || watch.repairStarted) return;
                const tasks = collectTasks(payload);
                const candidates = tasks.filter(task => {
                    if (task.type !== 'fileScan') return false;
                    const created = createdAtMs(task);
                    return created ? created >= watch.startedAt - 10_000 : !task.done;
                });

                for (const task of candidates) {
                    if (task.id != null) watch.taskIds.add(String(task.id));
                    watch.sawTask = true;
                }
                const active = candidates.some(task => task.done !== true || task.cancelling === true);
                if (active) {
                    // 扫描仍在进行中：延后兜底定时器，避免大曲库超过 5 分钟时提前结束。
                    clearTimeout(watch.fallbackTimer);
                    watch.fallbackTimer = setTimeout(() => finishScan(watch), 5 * 60 * 1000);
                    return;
                }
                if (watch.sawTask) finishScan(watch);
            }).catch(() => {});
        }

        window.fetch = function (input, init) {
            const path = requestPath(input);
            const method = requestMethod(input, init);
            const isScan = method === 'POST' && /\/api\/v1\/shared-library\/scan(?:-all)?$/.test(path);
            const isTaskList = method === 'GET' && /\/api\/v1\/task\/list$/.test(path);
            if (isScan) {
                if (scanWatch) clearTimeout(scanWatch.fallbackTimer);
                scanWatch = {
                    startedAt: 0,
                    afterId: null,
                    sawTask: false,
                    taskIds: new Set(),
                    repairStarted: false,
                    fallbackTimer: null,
                };
                const watch = scanWatch;
                return (async () => {
                    try {
                        // 扫描前记下曲目 ID 上界；完成后只检查新入库曲目，避免每次扫描都重读旧文件。
                        try {
                            const markResp = await nativeFetch(`${API_BASE}/ingest-watermark`, { credentials: 'include' });
                            const mark = await responseJson(markResp);
                            const rawMark = mark?.data?.max_track_id;
                            if (markResp.ok && mark?.ok === true && Number.isSafeInteger(rawMark) && rawMark >= 0) {
                                watch.afterId = rawMark;
                            }
                        } catch (markErr) {
                            // 边界读取失败绝不能拦截飞牛自己的曲库扫描，同时扫描后也不降级为全库写入。
                            console.warn('[FnTools] 无法读取入库边界，扫描后将跳过自动补年：', markErr);
                        }
                        watch.startedAt = Date.now();
                        const response = await nativeFetch.apply(this, arguments);
                        if (!response.ok && scanWatch === watch) {
                            scanWatch = null;
                        } else if (response.ok && scanWatch === watch) {
                            // 若当前版本没有轮询任务列表，兜底延迟处理；正常路径由 fileScan 完成态触发。
                            watch.fallbackTimer = setTimeout(() => finishScan(watch), 5 * 60 * 1000);
                        }
                        return response;
                    } catch (err) {
                        if (scanWatch === watch) {
                            clearTimeout(watch.fallbackTimer);
                            scanWatch = null;
                        }
                        throw err;
                    }
                })();
            }
            const watch = scanWatch;
            return nativeFetch.apply(this, arguments).then(response => {
                if (isTaskList && watch && !watch.repairStarted) {
                    observeTaskResponse(response, watch);
                }
                return response;
            });
        };
    }

    installPostScanYearRepair();

    let debounceTimer = null;
    const observer = new MutationObserver(() => {
        // 有按钮在守护时，DOM 变化后的 1.5 秒内让逐帧守护恢复逐帧核对
        if (mountWebButtons._btn) mountWebButtons._hotUntil = performance.now() + 1500;
        if (debounceTimer) clearTimeout(debounceTimer);
        debounceTimer = setTimeout(mountWebButtons, 250);
    });

    observer.observe(document.documentElement, {
        childList: true,
        subtree: true,
    });

    // 先读开关再挂载；切回本标签页时重新读取，工具箱里改了开关无需刷新音乐页
    refreshWebFeatures().finally(mountWebButtons);
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') refreshWebFeatures().finally(mountWebButtons);
    });
})();
