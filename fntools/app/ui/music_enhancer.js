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

    const FNTOOLS_PORT = 18080;
    const API_PATH = '/api/patch-custom/music-artist-enhancer';
    const API_ORIGIN = (() => {
        try {
            const src = document.currentScript && document.currentScript.src;
            if (src) {
                const url = new URL(src, location.href);
                if (/^https?:$/.test(url.protocol) && url.pathname.startsWith(API_PATH + '/')) return url.origin;
            }
        } catch (_) {}
        return `${location.protocol}//${location.hostname}:${FNTOOLS_PORT}`;
    })();
    const API_BASE = `${API_ORIGIN}${API_PATH}`;
    const DEFAULT_AVATAR = "data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='80' height='80' fill='%2364748b' viewBox='0 0 16 16'><path d='M8 8a3 3 0 1 0 0-6 3 3 0 0 0 0 6zm2-3a2 2 0 1 1-4 0 2 2 0 0 1 4 0zm4 8c0 1-1 1-1 1H3s-1 0-1-1 1-4 6-4 6 3 6 4zm-1-.004c-.001-.246-.154-.986-.832-1.664C11.516 10.68 10.289 10 8 10c-2.29 0-3.516.68-4.168 1.332-.678.678-.83 1.418-.832 1.664h10z'/></svg>";
    const svg = (sz, body, cls = '') => `<svg width="${sz}" height="${sz}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"${cls ? ` class="${cls}"` : ''}>${body}</svg>`;
    const ICO_BOLT = svg(13, '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon>');
    const ICO_SEARCH = (sz = 13, cls = '') => svg(sz, '<circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line>', cls);
    const ICO_CAM = svg(16, '<path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/>');

    let state = {
        artists: [], filteredArtists: [], selectedArtist: null, stats: null, albumStats: null,
        activeTab: 'all', searchKw: '', isSearchingOnline: false, isSaving: false,
        isBatchOperating: false, selectedImageUrl: null, saveLocal: false,
    };

    const STYLES = `
        #fn-enh-confirm { position: fixed !important; inset: 0 !important; z-index: 2147483000 !important; display: flex !important; align-items: center !important; justify-content: center !important; padding: 24px !important; background: rgba(8, 9, 12, 0.6) !important; backdrop-filter: blur(10px) saturate(120%) !important; -webkit-backdrop-filter: blur(10px) saturate(120%) !important; animation: fn-enh-mask-in 0.18s ease !important; }
        @keyframes fn-enh-mask-in { from { opacity: 0 } to { opacity: 1 } }
        .fn-enh-confirm-panel { width: min(440px, 100%) !important; padding: 22px 24px 18px !important; border-radius: 14px !important; background: linear-gradient(180deg, #26262b 0%, #1c1c20 100%) !important; border: 1px solid rgba(255, 255, 255, 0.1) !important; box-shadow: 0 24px 60px rgba(0, 0, 0, 0.6) !important; color: #f1f2f6 !important; text-align: left !important; animation: fn-enh-panel-in 0.22s cubic-bezier(0.16, 1, 0.3, 1) !important; }
        @keyframes fn-enh-panel-in { from { opacity: 0; transform: translateY(10px) scale(0.985) } to { opacity: 1; transform: none } }
        .fn-enh-confirm-panel h3 { margin: 0 0 12px !important; font-size: 16px !important; font-weight: 600 !important; line-height: 1.4 !important; display: flex !important; align-items: center !important; gap: 9px !important; }
        .fn-enh-confirm-panel h3::before { content: "" !important; width: 3px !important; height: 15px !important; border-radius: 2px !important; background: #3b82f6 !important; flex-shrink: 0 !important; }
        .fn-enh-confirm-panel.danger h3::before { background: #ef4444 !important; }
        .fn-enh-confirm-desc { margin: 0 0 14px !important; font-size: 13.5px !important; line-height: 1.65 !important; color: rgba(255, 255, 255, 0.72) !important; white-space: pre-line !important; }
        .fn-enh-confirm-list { margin: 0 0 14px !important; padding: 0 !important; list-style: none !important; display: flex !important; flex-direction: column !important; gap: 7px !important; }
        .fn-enh-confirm-list li { position: relative !important; padding-left: 18px !important; font-size: 13px !important; line-height: 1.55 !important; color: rgba(255, 255, 255, 0.72) !important; }
        .fn-enh-confirm-list li::before { content: "" !important; position: absolute !important; left: 4px !important; top: 8px !important; width: 5px !important; height: 5px !important; border-radius: 50% !important; background: rgba(255, 255, 255, 0.28) !important; }
        .fn-enh-confirm-note { margin: 0 0 16px !important; padding: 9px 12px !important; border-radius: 8px !important; background: rgba(16, 185, 129, 0.1) !important; border: 1px solid rgba(16, 185, 129, 0.3) !important; font-size: 12.5px !important; line-height: 1.5 !important; color: rgba(255, 255, 255, 0.72) !important; }
        .fn-enh-confirm-actions { display: flex !important; justify-content: flex-end !important; gap: 9px !important; }
        .fn-enh-confirm-btn { padding: 8px 18px !important; border-radius: 8px !important; border: 1px solid rgba(255, 255, 255, 0.14) !important; background: rgba(255, 255, 255, 0.06) !important; color: rgba(255, 255, 255, 0.86) !important; font-size: 13px !important; cursor: pointer !important; transition: background 0.15s ease, border-color 0.15s ease !important; }
        .fn-enh-confirm-btn:hover { background: rgba(255, 255, 255, 0.12) !important; }
        .fn-enh-confirm-btn.primary { background: #3b82f6 !important; border-color: #3b82f6 !important; color: #fff !important; font-weight: 500 !important; }
        .fn-enh-confirm-btn.primary:hover { background: #2563eb !important; }
        .fn-enh-confirm-btn.primary.danger { background: #dc2626 !important; border-color: #dc2626 !important; }
        .fn-enh-confirm-btn.primary.danger:hover { background: #b91c1c !important; }
        .fn-enh-detail-icon-btn { width: 44px !important; height: 44px !important; min-width: 44px !important; padding: 0 !important; display: inline-flex !important; align-items: center !important; justify-content: center !important; border-radius: 44px !important; border: none !important; background: rgba(255, 255, 255, 0.08) !important; color: #ffffff !important; cursor: pointer !important; transition: background 0.15s ease, color 0.15s ease !important; vertical-align: middle !important; user-select: none !important; flex-shrink: 0 !important; }
        .fn-enh-detail-icon-btn svg { width: 16px !important; height: 16px !important; flex-shrink: 0 !important; }
        .fn-enh-detail-icon-btn:hover { background: rgba(255, 255, 255, 0.14) !important; color: #ffffff !important; }
        .fn-enh-detail-icon-btn:active { background: rgba(255, 255, 255, 0.2) !important; }
        .fn-enh-btn { display: inline-flex !important; align-items: center !important; gap: 6px !important; height: 32px !important; padding: 0 14px !important; background: rgba(255, 255, 255, 0.08) !important; border: 1px solid rgba(255, 255, 255, 0.15) !important; border-radius: 8px !important; color: #f1f5f9 !important; font-size: 13px !important; font-weight: 500 !important; cursor: pointer !important; transition: all 0.18s ease !important; user-select: none !important; vertical-align: middle !important; flex-shrink: 0 !important; white-space: nowrap !important; }
        .fn-enh-btn:hover { background: rgba(99, 102, 241, 0.25) !important; border-color: #6366f1 !important; color: #ffffff !important; box-shadow: 0 4px 12px rgba(99, 102, 241, 0.2) !important; }
        .fn-enh-btn-primary { background: #6366f1 !important; border: 1px solid #6366f1 !important; color: #ffffff !important; font-weight: 600 !important; }
        .fn-enh-btn-primary:hover { background: #4f46e5 !important; border-color: #4f46e5 !important; box-shadow: 0 4px 16px rgba(99, 102, 241, 0.4) !important; }
        #fn-music-manage-modal { position: fixed !important; inset: 0 !important; background: rgba(10, 9, 15, 0.82) !important; backdrop-filter: blur(16px) !important; z-index: 99999999 !important; display: flex !important; align-items: center !important; justify-content: center !important; opacity: 0 !important; pointer-events: none !important; transition: opacity 0.22s cubic-bezier(0.16, 1, 0.3, 1) !important; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", sans-serif !important; }
        #fn-music-manage-modal.active { opacity: 1 !important; pointer-events: auto !important; }
        #fn-music-manage-modal[aria-hidden="true"] { visibility: hidden !important; }
        #fn-music-manage-modal :focus-visible { outline: 2px solid #a5b4fc !important; outline-offset: 2px !important; }
        .fn-mm-container { background: #14121b !important; border: 1px solid rgba(255, 255, 255, 0.1) !important; border-radius: 18px !important; width: 1060px !important; max-width: 94vw !important; height: 82vh !important; max-height: 840px !important; display: flex !important; flex-direction: column !important; box-shadow: 0 32px 64px rgba(0, 0, 0, 0.85), 0 0 0 1px rgba(255, 255, 255, 0.05) !important; color: #f8fafc !important; overflow: hidden !important; animation: fn-modal-in 0.25s cubic-bezier(0.16, 1, 0.3, 1) forwards !important; }
        @keyframes fn-modal-in { from { transform: scale(0.96) translateY(10px); opacity: 0; } to { transform: scale(1) translateY(0); opacity: 1; } }
        .fn-mm-header { display: flex !important; justify-content: space-between !important; align-items: center !important; padding: 16px 24px !important; border-bottom: 1px solid rgba(255, 255, 255, 0.08) !important; background: rgba(255, 255, 255, 0.02) !important; gap: 16px !important; }
        .fn-mm-title-box, .fn-mm-actions-top { display: flex !important; align-items: center !important; gap: 10px !important; }
        .fn-mm-title-box h3 { margin: 0 !important; font-size: 16px !important; font-weight: 600 !important; color: #ffffff !important; display: flex !important; align-items: center !important; gap: 8px !important; }
        .fn-mm-action-chip { display: inline-flex !important; align-items: center !important; gap: 6px !important; padding: 6px 13px !important; border-radius: 8px !important; font-size: 12px !important; font-weight: 500 !important; cursor: pointer !important; border: 1px solid rgba(255, 255, 255, 0.12) !important; background: rgba(255, 255, 255, 0.05) !important; color: #cbd5e1 !important; transition: all 0.18s ease !important; }
        .fn-mm-action-chip:hover { background: rgba(255, 255, 255, 0.1) !important; color: #ffffff !important; border-color: rgba(255, 255, 255, 0.25) !important; }
        .fn-mm-action-chip.danger { color: #f87171 !important; border-color: rgba(248, 113, 113, 0.3) !important; background: rgba(248, 113, 113, 0.08) !important; }
        .fn-mm-action-chip.danger:hover { background: rgba(248, 113, 113, 0.18) !important; color: #fca5a5 !important; }
        .fn-mm-close { background: none !important; border: none !important; color: #94a3b8 !important; font-size: 20px !important; cursor: pointer !important; line-height: 1 !important; padding: 4px !important; border-radius: 6px !important; transition: color 0.15s !important; }
        .fn-mm-close:hover { color: #ffffff !important; background: rgba(255, 255, 255, 0.06) !important; }
        .fn-mm-body { display: grid !important; grid-template-columns: 340px 1fr !important; flex: 1 !important; overflow: hidden !important; }
        .fn-mm-sidebar { display: flex !important; flex-direction: column !important; border-right: 1px solid rgba(255, 255, 255, 0.08) !important; background: rgba(0, 0, 0, 0.25) !important; overflow: hidden !important; }
        .fn-mm-search-box { padding: 14px 16px 10px !important; }
        .fn-mm-input-wrap { position: relative !important; width: 100% !important; display: flex !important; align-items: center !important; }
        .fn-mm-search-icon { position: absolute !important; left: 10px !important; color: #64748b !important; pointer-events: none !important; }
        .fn-mm-search-input { width: 100% !important; box-sizing: border-box !important; background: #0d0c14 !important; border: 1px solid rgba(255, 255, 255, 0.12) !important; border-radius: 8px !important; padding: 8px 12px 8px 30px !important; color: #f8fafc !important; font-size: 13px !important; outline: none !important; transition: border-color 0.2s !important; }
        .fn-mm-search-input:focus { border-color: #6366f1 !important; }
        .fn-mm-filter-tabs { display: flex !important; gap: 6px !important; padding: 0 16px 12px !important; overflow-x: auto !important; scrollbar-width: none !important; }
        .fn-mm-filter-tabs::-webkit-scrollbar { display: none !important; }
        .fn-mm-tab-pill { padding: 4px 10px !important; border-radius: 6px !important; font-size: 11px !important; cursor: pointer !important; white-space: nowrap !important; background: rgba(255, 255, 255, 0.04) !important; border: 1px solid rgba(255, 255, 255, 0.06) !important; color: #94a3b8 !important; transition: all 0.15s !important; }
        .fn-mm-tab-pill:hover { color: #ffffff !important; background: rgba(255, 255, 255, 0.08) !important; }
        .fn-mm-tab-pill.active { background: #6366f1 !important; color: #ffffff !important; border-color: #6366f1 !important; font-weight: 600 !important; }
        .fn-mm-artist-list { flex: 1 !important; overflow-y: auto !important; padding: 0 8px 16px !important; display: flex !important; flex-direction: column !important; gap: 3px !important; }
        .fn-mm-artist-item { display: flex !important; align-items: center !important; gap: 12px !important; padding: 8px 12px !important; border-radius: 10px !important; cursor: pointer !important; transition: all 0.15s !important; user-select: none !important; border: 1px solid transparent !important; width: 100% !important; background: transparent !important; text-align: left !important; color: inherit !important; font: inherit !important; }
        .fn-mm-artist-item:hover { background: rgba(255, 255, 255, 0.05) !important; }
        .fn-mm-artist-item.selected { background: rgba(99, 102, 241, 0.16) !important; border-color: rgba(99, 102, 241, 0.4) !important; }
        .fn-mm-artist-thumb { width: 40px !important; height: 40px !important; border-radius: 50% !important; object-fit: cover !important; background: #252436 !important; flex-shrink: 0 !important; border: 1px solid rgba(255, 255, 255, 0.1) !important; }
        .fn-mm-artist-info, .fn-mm-card-info { flex: 1 !important; min-width: 0 !important; }
        .fn-mm-artist-name { display: block !important; font-size: 13px !important; font-weight: 500 !important; color: #f1f5f9 !important; white-space: nowrap !important; overflow: hidden !important; text-overflow: ellipsis !important; line-height: 1.3 !important; }
        .fn-mm-artist-sub { display: flex !important; align-items: center !important; gap: 6px !important; margin-top: 3px !important; }
        .fn-badge { font-size: 10px !important; padding: 1px 5px !important; border-radius: 4px !important; line-height: 1.2 !important; }
        .fn-badge-success { background: rgba(16, 185, 129, 0.15) !important; color: #34d399 !important; }
        .fn-badge-warning { background: rgba(245, 158, 11, 0.15) !important; color: #fbbf24 !important; }
        .fn-badge-gray { background: rgba(148, 163, 184, 0.12) !important; color: #94a3b8 !important; }
        .fn-badge-album { background: rgba(139, 92, 246, 0.15) !important; color: #a78bfa !important; }
        .fn-mm-detail-panel { display: flex !important; flex-direction: column !important; overflow-y: auto !important; padding: 24px 28px !important; gap: 20px !important; }
        .fn-mm-artist-card { display: flex !important; align-items: center !important; gap: 20px !important; background: rgba(255, 255, 255, 0.025) !important; border: 1px solid rgba(255, 255, 255, 0.06) !important; border-radius: 14px !important; padding: 18px 22px !important; }
        .fn-mm-detail-avatar { width: 86px !important; height: 86px !important; border-radius: 50% !important; object-fit: cover !important; border: 2px solid #6366f1 !important; box-shadow: 0 4px 20px rgba(99, 102, 241, 0.3) !important; background: #252436 !important; flex-shrink: 0 !important; }
        .fn-mm-card-name { font-size: 20px !important; font-weight: 700 !important; color: #ffffff !important; margin-bottom: 4px !important; }
        .fn-mm-card-path { font-size: 12px !important; color: #94a3b8 !important; word-break: break-all !important; line-height: 1.4 !important; }
        .fn-mm-card-actions { display: flex !important; gap: 10px !important; flex-shrink: 0 !important; }
        .fn-mm-search-toolbar { display: flex !important; flex-direction: column !important; align-items: stretch !important; gap: 10px !important; }
        .fn-mm-search-row { display: flex !important; align-items: center !important; gap: 10px !important; flex-wrap: wrap !important; min-width: 0 !important; }
        .fn-mm-platform-select { flex: 0 0 auto !important; height: 36px !important; background: #0d0c14 !important; border: 1px solid rgba(255, 255, 255, 0.12) !important; color: #f8fafc !important; padding: 0 10px !important; border-radius: 8px !important; font-size: 13px !important; outline: none !important; cursor: pointer !important; }
        .fn-mm-search-row .fn-mm-input-wrap { flex: 1 1 200px !important; width: auto !important; min-width: 0 !important; }
        .fn-mm-search-row .fn-mm-search-input { height: 36px !important; min-width: 0 !important; padding: 0 12px 0 30px !important; }
        .fn-mm-search-btn { flex: 0 0 auto !important; display: inline-flex !important; align-items: center !important; justify-content: center !important; gap: 6px !important; height: 36px !important; padding: 0 18px !important; border: 1px solid #6366f1 !important; border-radius: 8px !important; background: #6366f1 !important; color: #ffffff !important; font-size: 13px !important; font-weight: 600 !important; letter-spacing: 0.02em !important; white-space: nowrap !important; cursor: pointer !important; transition: background 0.18s ease, box-shadow 0.18s ease !important; }
        .fn-mm-search-btn svg { flex-shrink: 0 !important; }
        .fn-mm-search-btn:hover { background: #4f46e5 !important; border-color: #4f46e5 !important; box-shadow: 0 4px 14px rgba(99, 102, 241, 0.35) !important; }
        .fn-mm-search-btn:active { background: #4338ca !important; }
        .fn-mm-search-btn[disabled] { opacity: 0.6 !important; cursor: default !important; box-shadow: none !important; }
        .fn-mm-sync-check { display: flex !important; align-items: center !important; gap: 8px !important; font-size: 12px !important; color: #cbd5e1 !important; cursor: pointer !important; user-select: none !important; }
        .fn-mm-sync-check input { cursor: pointer !important; accent-color: #6366f1 !important; }
        .fn-mm-results-grid { display: grid !important; grid-template-columns: repeat(auto-fill, minmax(130px, 1fr)) !important; gap: 14px !important; flex: 1 !important; min-height: 240px !important; }
        .fn-mm-img-card { background: rgba(255, 255, 255, 0.03) !important; border: 2px solid transparent !important; border-radius: 12px !important; overflow: hidden !important; position: relative !important; aspect-ratio: 1 / 1 !important; cursor: pointer !important; transition: all 0.2s cubic-bezier(0.4, 0, 0.2, 1) !important; display: flex !important; flex-direction: column !important; }
        .fn-mm-img-card:hover { border-color: #818cf8 !important; transform: translateY(-2px) !important; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5) !important; }
        .fn-mm-img-card.selected { border-color: #6366f1 !important; box-shadow: 0 0 0 2px rgba(99, 102, 241, 0.4) !important; }
        .fn-mm-img-card img { width: 100% !important; height: 100% !important; object-fit: cover !important; display: block !important; }
        .fn-mm-img-platform { position: absolute !important; bottom: 6px !important; left: 6px !important; background: rgba(0, 0, 0, 0.78) !important; backdrop-filter: blur(4px) !important; font-size: 10px !important; padding: 2px 6px !important; border-radius: 4px !important; color: #cbd5e1 !important; font-weight: 500 !important; }
        .fn-mm-img-overlay { position: absolute !important; inset: 0 !important; background: rgba(0, 0, 0, 0.45) !important; display: flex !important; align-items: center !important; justify-content: center !important; opacity: 0 !important; transition: opacity 0.2s !important; }
        .fn-mm-img-card:hover .fn-mm-img-overlay, .fn-mm-img-card:focus-within .fn-mm-img-overlay { opacity: 1 !important; }
        .fn-mm-apply-btn { background: #6366f1 !important; color: #ffffff !important; border: none !important; border-radius: 6px !important; padding: 6px 14px !important; font-size: 12px !important; font-weight: 600 !important; cursor: pointer !important; box-shadow: 0 4px 12px rgba(0, 0, 0, 0.4) !important; }
        #fn-enh-toast { position: fixed !important; bottom: 36px !important; left: 50% !important; transform: translateX(-50%) translateY(20px) !important; background: rgba(20, 18, 27, 0.95) !important; border: 1px solid rgba(255, 255, 255, 0.15) !important; box-shadow: 0 16px 36px rgba(0, 0, 0, 0.6) !important; color: #ffffff !important; padding: 10px 22px !important; border-radius: 24px !important; font-size: 13px !important; font-weight: 500 !important; z-index: 100000000 !important; opacity: 0 !important; pointer-events: none !important; transition: all 0.25s cubic-bezier(0.16, 1, 0.3, 1) !important; }
        #fn-enh-toast.show { opacity: 1 !important; transform: translateX(-50%) translateY(0) !important; }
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
        if (!t) { t = document.createElement('div'); t.id = 'fn-enh-toast'; document.body.appendChild(t); }
        t.textContent = msg;
        t.classList.add('show');
        clearTimeout(showToast._timer);
        showToast._timer = setTimeout(() => t.classList.remove('show'), duration);
    }

    function askConfirm(opts = {}) {
        const { title = '请确认', desc = '', list = [], note = '', danger = false, confirmText = '确定', cancelText = '取消' } =
            typeof opts === 'string' ? { title: opts } : opts;
        return new Promise((resolve) => {
            const mask = document.createElement('div');
            mask.id = 'fn-enh-confirm';
            mask.setAttribute('role', 'dialog');
            mask.setAttribute('aria-modal', 'true');
            const panel = document.createElement('div');
            panel.className = 'fn-enh-confirm-panel' + (danger ? ' danger' : '');
            const mk = (tag, cls, txt) => { const e = document.createElement(tag); if (cls) e.className = cls; if (txt != null) e.textContent = txt; return e; };
            panel.appendChild(mk('h3', '', title));
            if (desc) panel.appendChild(mk('p', 'fn-enh-confirm-desc', desc));
            if (list.length) {
                const ul = mk('ul', 'fn-enh-confirm-list');
                list.forEach(item => ul.appendChild(mk('li', '', item)));
                panel.appendChild(ul);
            }
            if (note) panel.appendChild(mk('div', 'fn-enh-confirm-note', note));
            const actions = mk('div', 'fn-enh-confirm-actions');
            const cancelBtn = mk('button', 'fn-enh-confirm-btn', cancelText);
            const okBtn = mk('button', 'fn-enh-confirm-btn primary' + (danger ? ' danger' : ''), confirmText);
            actions.append(cancelBtn, okBtn);
            panel.appendChild(actions);
            mask.appendChild(panel);
            document.body.appendChild(mask);
            const previouslyFocused = document.activeElement;
            const close = (result) => {
                document.removeEventListener('keydown', onKey, true);
                mask.remove();
                if (previouslyFocused?.isConnected) previouslyFocused.focus();
                resolve(result);
            };
            const onKey = (e) => {
                if (e.key === 'Escape') { e.preventDefault(); close(false); }
                else if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); if (document.activeElement === okBtn) close(true); else if (document.activeElement === cancelBtn) close(false); else if (!danger) close(true); }
                else if (e.key === 'Tab') {
                    if (e.shiftKey && document.activeElement === cancelBtn) { e.preventDefault(); okBtn.focus(); }
                    else if (!e.shiftKey && document.activeElement === okBtn) { e.preventDefault(); cancelBtn.focus(); }
                }
            };
            document.addEventListener('keydown', onKey, true);
            mask.addEventListener('click', (e) => { if (e.target === mask) close(false); });
            cancelBtn.onclick = () => close(false);
            okBtn.onclick = () => close(true);
            (danger ? cancelBtn : okBtn).focus();
        });
    }

    let modalEl = null, modalReturnFocus = null, searchRequestId = 0;
    const escapeHtml = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
    const coverImageUrl = (guid, refresh = false) => guid
        ? `/music/api/v1/static/cover?coverId=artist_${encodeURIComponent(String(guid))}${refresh ? `&t=${Date.now()}` : ''}`
        : DEFAULT_AVATAR;
    function safeRemoteImageUrl(value) {
        try { const url = new URL(String(value), location.href); return /^https?:$/.test(url.protocol) ? url.href : null; }
        catch (_) { return null; }
    }
    async function responseJson(response) {
        if (response.status === 401) throw new Error('请先打开 FnTools 管理页面登录，再刷新飞牛音乐。');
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
                        <button id="fn-mm-import-all-btn" class="fn-mm-action-chip" title="批量扫描所有本地歌手目录并导入 artist.jpg（自动跳过已是最新的）">${ICO_BOLT}<span>一键导入本地封面</span></button>
                        <button id="fn-mm-force-refresh-btn" class="fn-mm-action-chip" title="用其他软件改过歌手图片后，忽略时间戳全量重新导入 artist.jpg">${svg(13, '<polyline points="23 4 23 10 17 10"></polyline><polyline points="1 20 1 14 7 14"></polyline><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"></path>')}<span>强制刷新封面</span></button>
                        <button id="fn-mm-align-btn" class="fn-mm-action-chip danger" title="将合唱曲目对齐为专辑艺术家，移除无专辑游离歌手">${svg(13, '<path d="M22 3H2l8 9.46V19l4 2v-8.54L22 3z"></path>')}<span>仅保留专辑艺术家</span></button>
                        <button id="fn-mm-revert-btn" class="fn-mm-action-chip" style="display:none;" title="从备份恢复原始多歌手关联">${svg(13, '<polyline points="1 4 1 10 7 10"></polyline><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"></path>')}<span>还原原始歌手</span></button>
                        <button id="fn-mm-close-btn" class="fn-mm-close" title="关闭">✕</button>
                    </div>
                </div>
                <div class="fn-mm-body">
                    <div class="fn-mm-sidebar">
                        <div class="fn-mm-search-box"><div class="fn-mm-input-wrap">${ICO_SEARCH(13, 'fn-mm-search-icon')}<input id="fn-mm-filter-input" class="fn-mm-search-input" placeholder="搜索歌手姓名..." /></div></div>
                        <div class="fn-mm-filter-tabs">
                            <button type="button" class="fn-mm-tab-pill active" data-tab="all" aria-pressed="true">全部 (<span id="fn-tab-cnt-all">0</span>)</button>
                            <button type="button" class="fn-mm-tab-pill" data-tab="has_cover" aria-pressed="false">已有封面 (<span id="fn-tab-cnt-cover">0</span>)</button>
                            <button type="button" class="fn-mm-tab-pill" data-tab="pending_import" aria-pressed="false">待导入本地 (<span id="fn-tab-cnt-pending">0</span>)</button>
                            <button type="button" class="fn-mm-tab-pill" data-tab="missing" aria-pressed="false">无封面 (<span id="fn-tab-cnt-missing">0</span>)</button>
                            <button type="button" class="fn-mm-tab-pill" data-tab="guest" id="fn-tab-guest" style="display:none;" aria-pressed="false">客串歌手 (<span id="fn-tab-cnt-guest">0</span>)</button>
                        </div>
                        <div id="fn-mm-artist-list" class="fn-mm-artist-list"><div style="text-align:center;padding:40px;color:#64748b;font-size:13px;">正在加载歌手列表...</div></div>
                    </div>
                    <div id="fn-mm-detail" class="fn-mm-detail-panel"><div style="text-align:center;padding:80px;color:#64748b;font-size:14px;">请在左侧选择一位歌手查看详情与搜图</div></div>
                </div>
            </div>`;
        document.body.appendChild(modalEl);

        modalEl.querySelector('#fn-mm-close-btn').onclick = closeManageModal;
        modalEl.onclick = (e) => { if (e.target === modalEl) closeManageModal(); };
        modalEl.onkeydown = (e) => {
            if (e.key === 'Escape') { e.preventDefault(); closeManageModal(); }
            else if (e.key === 'Tab') {
                const focusable = Array.from(modalEl.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled)')).filter(el => el.getClientRects().length > 0);
                if (!focusable.length) { e.preventDefault(); return; }
                const first = focusable[0], last = focusable[focusable.length - 1];
                if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
                else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
            }
        };
        document.addEventListener('keydown', (e) => {
            if (!modalEl.classList.contains('active') || modalEl.contains(document.activeElement)) return;
            if (e.key === 'Escape') { e.preventDefault(); closeManageModal(); }
            else if (e.key === 'Tab') { e.preventDefault(); modalEl.querySelector('#fn-mm-filter-input').focus(); }
        });
        modalEl.querySelector('#fn-mm-import-all-btn').onclick = () => doImportAllLocal(false);
        modalEl.querySelector('#fn-mm-force-refresh-btn').onclick = () => doImportAllLocal(true);
        modalEl.querySelector('#fn-mm-align-btn').onclick = doAlignAlbumArtists;
        modalEl.querySelector('#fn-mm-revert-btn').onclick = doRevertAlbumArtists;
        const input = modalEl.querySelector('#fn-mm-filter-input');
        input.oninput = () => { state.searchKw = input.value.trim().toLowerCase(); applyFilter(null, { autoSearch: false }); };
        modalEl.querySelectorAll('.fn-mm-tab-pill').forEach(pill => {
            pill.onclick = () => {
                modalEl.querySelectorAll('.fn-mm-tab-pill').forEach(p => { p.classList.remove('active'); p.setAttribute('aria-pressed', 'false'); });
                pill.classList.add('active');
                pill.setAttribute('aria-pressed', 'true');
                state.activeTab = pill.dataset.tab;
                applyFilter();
            };
        });
    }

    async function openManageModal(targetArtistName = null) {
        injectStyles(); createManageModal();
        modalReturnFocus = document.activeElement;
        if (targetArtistName) {
            state.searchKw = ''; state.activeTab = 'all';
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

    async function loadArtistsAndStats(selectName = null, opts = {}) {
        try {
            const [artResp, statResp] = await Promise.all([
                fetch(`${API_BASE}/artists`, { credentials: 'include' }),
                fetch(`${API_BASE}/status`, { credentials: 'include' }),
            ]);
            const [artData, statData] = await Promise.all([responseJson(artResp), responseJson(statResp)]);
            if (!artResp.ok || !artData.ok) throw new Error(artData.error || '加载歌手失败');
            if (!statResp.ok || !statData.ok) throw new Error(statData.error || '加载状态失败');
            state.artists = artData.artists || [];
            state.stats = statData.stats || {};
            state.albumStats = statData.album_stats || {};
            state.saveLocal = statData.save_local_artist_jpg === true;
            modalEl.querySelector('#fn-mm-status-tag').textContent = `全库 ${state.stats.total || state.artists.length} 位歌手 · ${state.stats.has_cover || 0} 位已有封面`;
            modalEl.querySelector('#fn-mm-revert-btn').style.display = state.albumStats.has_backup ? 'inline-flex' : 'none';
            updateTabCounts();
            applyFilter(selectName, opts);
            if (!modalEl.contains(document.activeElement)) modalEl.querySelector('#fn-mm-filter-input').focus();
        } catch (e) {
            console.error('[FnMusicEnhancer] 加载数据失败:', e);
            state.selectedArtist = null;
            modalEl.querySelector('#fn-mm-artist-list').textContent = '歌手列表加载失败，请关闭后重试。';
            modalEl.querySelector('#fn-mm-detail').textContent = '无法加载歌手详情';
            showToast('加载数据失败：' + e.message);
        }
    }

    function updateTabCounts() {
        const A = state.artists;
        modalEl.querySelector('#fn-tab-cnt-all').textContent = A.length;
        modalEl.querySelector('#fn-tab-cnt-cover').textContent = A.filter(a => !!a.cover_guid).length;
        modalEl.querySelector('#fn-tab-cnt-pending').textContent = A.filter(a => !!a.local_cover && !a.cover_guid).length;
        modalEl.querySelector('#fn-tab-cnt-missing').textContent = A.filter(a => !a.cover_guid && !a.local_cover).length;
        const guests = state.albumStats?.guest_artists_count || (state.albumStats?.guest_artists?.length || 0);
        const guestTab = modalEl.querySelector('#fn-tab-guest');
        if (guestTab) {
            guestTab.style.display = guests > 0 ? 'block' : 'none';
            if (guests > 0) modalEl.querySelector('#fn-tab-cnt-guest').textContent = guests;
        }
    }

    function applyFilter(selectName = null, opts = {}) {
        const kw = state.searchKw, tab = state.activeTab;
        const guestIds = new Set((state.albumStats?.guest_artists || []).map(g => g.id));
        state.filteredArtists = state.artists.filter(a => {
            if (kw && !String(a.name ?? '').toLowerCase().includes(kw)) return false;
            if (tab === 'has_cover') return !!a.cover_guid;
            if (tab === 'pending_import') return !!a.local_cover && !a.cover_guid;
            if (tab === 'missing') return !a.cover_guid && !a.local_cover;
            if (tab === 'guest') return guestIds.has(a.id);
            return true;
        });
        renderArtistList(selectName, guestIds, opts);
    }

    function renderArtistList(selectName = null, guestIds = null, opts = {}) {
        const listEl = modalEl.querySelector('#fn-mm-artist-list');
        listEl.innerHTML = '';
        if (!state.filteredArtists.length) {
            state.selectedArtist = null; searchRequestId++;
            listEl.innerHTML = '<div style="text-align:center;padding:40px;color:#64748b;font-size:13px;">无匹配歌手</div>';
            modalEl.querySelector('#fn-mm-detail').textContent = '请在左侧选择一位歌手';
            return;
        }
        const gset = guestIds || new Set((state.albumStats?.guest_artists || []).map(g => g.id));
        let targetToSelect = null;
        state.filteredArtists.forEach(item => {
            const row = document.createElement('button');
            row.type = 'button';
            row.className = 'fn-mm-artist-item' + (state.selectedArtist?.id === item.id ? ' selected' : '');
            row.dataset.id = item.id;
            const isGuest = gset.has(item.id);
            row.innerHTML = `<img class="fn-mm-artist-thumb" alt="" /><span class="fn-mm-artist-info"><span class="fn-mm-artist-name">${escapeHtml(item.name)}</span><span class="fn-mm-artist-sub">${isGuest ? '<span class="fn-badge fn-badge-gray">客串歌手</span>' : '<span class="fn-badge fn-badge-album">专辑艺术家</span>'}${item.cover_guid ? '<span class="fn-badge fn-badge-success">官方封面</span>' : (item.local_cover ? '<span class="fn-badge fn-badge-warning">本地有图</span>' : '<span class="fn-badge fn-badge-gray">无封面</span>')}</span></span>`;
            const img = row.querySelector('img');
            img.src = coverImageUrl(item.cover_guid);
            img.onerror = (e) => { e.target.onerror = null; e.target.src = DEFAULT_AVATAR; };
            row.setAttribute('aria-pressed', String(state.selectedArtist?.id === item.id));
            row.onclick = () => selectArtist(item);
            listEl.appendChild(row);
            if (selectName && String(item.name ?? '').toLowerCase() === selectName.toLowerCase()) targetToSelect = item;
        });
        const visibleSelection = state.filteredArtists.find(a => a.id === state.selectedArtist?.id);
        selectArtist(targetToSelect || visibleSelection || state.filteredArtists[0], opts);
    }

    function selectArtist(artist, opts = {}) {
        const changed = state.selectedArtist?.id !== artist.id; state.selectedArtist = artist;
        modalEl.querySelectorAll('.fn-mm-artist-item').forEach(el => { const selected = el.dataset.id === String(artist.id); el.classList.toggle('selected', selected); el.setAttribute('aria-pressed', String(selected)); });
        const detailEl = modalEl.querySelector('#fn-mm-detail'), hasDetail = Boolean(detailEl.querySelector('#fn-mm-results'));
        if (!changed && hasDetail) {
            const mainAvatar = detailEl.querySelector('#fn-mm-main-avatar'), singleBtn = detailEl.querySelector('#fn-mm-import-single-btn');
            if (mainAvatar) mainAvatar.src = coverImageUrl(artist.cover_guid, true);
            if (singleBtn) singleBtn.onclick = () => doImportSingleLocal(artist, singleBtn);
            return;
        }
        renderDetailPanel(artist, { autoSearch: opts.autoSearch !== false && !opts.preserveResults });
    }

    function renderDetailPanel(artist, { autoSearch = true } = {}) {
        const detailEl = modalEl.querySelector('#fn-mm-detail');
        detailEl.innerHTML = `
            <div class="fn-mm-artist-card">
                <img id="fn-mm-main-avatar" class="fn-mm-detail-avatar" alt="" />
                <div class="fn-mm-card-info">
                    <div class="fn-mm-card-name">${escapeHtml(artist.name)}</div>
                    <div class="fn-mm-card-path">📁 本地目录：${escapeHtml(artist.artist_dir || '未探测到')}</div>
                    ${artist.local_cover ? `<div class="fn-mm-card-path" style="color:#fbbf24;margin-top:2px;">🖼️ 本地封面：${escapeHtml(artist.local_cover)}</div>` : ''}
                </div>
                <div class="fn-mm-card-actions">${artist.local_cover ? `<button id="fn-mm-import-single-btn" class="fn-enh-btn fn-enh-btn-primary" style="display:inline-flex;align-items:center;gap:6px;">${ICO_BOLT}<span>导入本地封面</span></button>` : ''}</div>
            </div>
            <div class="fn-mm-search-toolbar">
                <div class="fn-mm-search-row">
                    <select id="fn-mm-platform" class="fn-mm-platform-select"><option value="all">全平台 (网易/QQ/酷狗)</option><option value="netease">网易云音乐</option><option value="qq">QQ 音乐</option><option value="kugou">酷狗音乐</option></select>
                    <div class="fn-mm-input-wrap">${ICO_SEARCH(13, 'fn-mm-search-icon')}<input id="fn-mm-online-input" class="fn-mm-search-input" placeholder="输入歌手名搜图..." /></div>
                    <button id="fn-mm-do-search-btn" class="fn-mm-search-btn" type="button" title="搜索该歌手的高清封面">${ICO_SEARCH(14)}<span>搜图</span></button>
                </div>
                <label class="fn-mm-sync-check"><input type="checkbox" id="fn-mm-save-local-check" ${state.saveLocal ? 'checked' : 'disabled'} /><span>选图保存时同步写入本地 artist.jpg</span></label>
            </div>
            <div id="fn-mm-results" class="fn-mm-results-grid"><div style="grid-column:1/-1;text-align:center;padding:60px 0;color:#64748b;font-size:13px;">点击右侧【搜图】，快速检索网易云、QQ 音乐、酷狗的高清歌手封面</div></div>`;
        const mainAvatar = detailEl.querySelector('#fn-mm-main-avatar');
        mainAvatar.src = coverImageUrl(artist.cover_guid, true);
        mainAvatar.onerror = () => { mainAvatar.onerror = null; mainAvatar.src = DEFAULT_AVATAR; };
        const singleBtn = detailEl.querySelector('#fn-mm-import-single-btn');
        if (singleBtn) singleBtn.onclick = () => doImportSingleLocal(artist, singleBtn);
        const searchBtn = detailEl.querySelector('#fn-mm-do-search-btn');
        const searchInp = detailEl.querySelector('#fn-mm-online-input');
        searchInp.value = String(artist.name ?? '');
        searchBtn.onclick = () => doSearchOnline(searchInp.value.trim() || artist.name);
        searchInp.onkeydown = (e) => { if (e.key === 'Enter') doSearchOnline(searchInp.value.trim() || artist.name); };
        if (autoSearch) doSearchOnline(artist.name); else searchRequestId++;
    }

    async function doSearchOnline(kw) {
        if (!kw) return;
        const requestId = ++searchRequestId, artistId = state.selectedArtist?.id;
        const resBox = modalEl.querySelector('#fn-mm-results');
        const platform = modalEl.querySelector('#fn-mm-platform').value;
        resBox.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:50px 0;color:#94a3b8;"><div class="fn-badge" style="font-size:13px;padding:6px 16px;">正在多平台搜索高清歌手封面...</div></div>';
        try {
            const resp = await fetch(`${API_BASE}/search-online?keyword=${encodeURIComponent(kw)}&platform=${platform}`, { credentials: 'include' });
            const data = await responseJson(resp);
            if (requestId !== searchRequestId || artistId !== state.selectedArtist?.id || !resBox.isConnected) return;
            if (!resp.ok || !data.ok) throw new Error(data.data?.error || data.error || '搜图失败');
            const results = data.results || [];
            if (!results.length) {
                resBox.innerHTML = '<div style="grid-column:1/-1;text-align:center;padding:50px 0;color:#64748b;">未搜索到匹配图片，可尝试精简歌手名重新搜索</div>';
                return;
            }
            resBox.innerHTML = '';
            results.forEach(item => {
                const safeUrl = safeRemoteImageUrl(item.avatar_url);
                if (!safeUrl) return;
                const card = document.createElement('div'); card.className = 'fn-mm-img-card';
                const image = document.createElement('img'); image.src = safeUrl; image.loading = 'lazy'; image.alt = '候选歌手封面';
                image.onerror = () => { image.onerror = null; image.src = DEFAULT_AVATAR; };
                const label = document.createElement('div'); label.className = 'fn-mm-img-platform'; label.textContent = item.platform_name || item.platform || '';
                const action = document.createElement('div'); action.className = 'fn-mm-img-overlay';
                const button = document.createElement('button'); button.type = 'button'; button.className = 'fn-mm-apply-btn'; button.textContent = '应用此图';
                button.onclick = () => doApplyCover(safeUrl, artistId);
                action.appendChild(button); card.append(image, label, action); resBox.appendChild(card);
            });
        } catch (e) {
            if (requestId !== searchRequestId || !resBox.isConnected) return;
            resBox.textContent = `搜索失败：${e.message}`;
        }
    }

    async function postJson(url, bodyObj) {
        const init = { method: 'POST', credentials: 'include' };
        if (bodyObj !== undefined) { init.headers = { 'Content-Type': 'application/json' }; init.body = JSON.stringify(bodyObj); }
        const resp = await fetch(url, init);
        const data = await responseJson(resp);
        if (!resp.ok || !data.ok) throw new Error(data.data?.error || data.error || '请求失败');
        return data;
    }

    async function doApplyCover(imgUrl, artistId) {
        if (state.isSaving || !state.selectedArtist || state.selectedArtist.id !== artistId) return;
        state.isSaving = true;
        const artist = state.selectedArtist;
        const syncLocal = state.saveLocal && !!modalEl.querySelector('#fn-mm-save-local-check')?.checked;
        showToast(`正在应用歌手【${artist.name}】封面...`);
        try {
            const data = await postJson(`${API_BASE}/save-cover`, {
                artist_id: artist.id, artist_guid: artist.guid || '', image_url: imgUrl, save_local: syncLocal,
            });
            artist.cover_guid = data.data?.cover_guid;
            const newUrl = coverImageUrl(artist.cover_guid, true);
            const avatar = modalEl.querySelector('#fn-mm-main-avatar');
            if (avatar && state.selectedArtist?.id === artist.id) avatar.src = newUrl;
            const row = Array.from(modalEl.querySelectorAll('.fn-mm-artist-item')).find(el => el.dataset.id === String(artist.id));
            if (row?.querySelector('.fn-mm-artist-thumb')) row.querySelector('.fn-mm-artist-thumb').src = newUrl;
            showToast(`歌手【${artist.name}】封面已更换！全端秒级生效。`);
            await loadArtistsAndStats(state.selectedArtist?.name || artist.name, { preserveResults: true });
        } catch (e) { showToast('应用封面失败：' + e.message); }
        finally { state.isSaving = false; }
    }

    async function doImportSingleLocal(artist, btn = null) {
        if (state.isSaving || state.isBatchOperating || !artist?.local_cover) return;
        state.isSaving = true;
        const labelEl = btn?.querySelector('span'), prevText = labelEl?.textContent;
        if (btn) { btn.disabled = true; if (labelEl) labelEl.textContent = '导入中…'; }
        showToast(`正在导入【${artist.name}】本地封面...`);
        try {
            const data = await postJson(`${API_BASE}/scan-import-local`, { artist_id: artist.id, artist_guid: artist.guid || '' }), imported = Number(data.data?.imported_count || 0), upToDate = Number(data.data?.up_to_date_count || 0);
            showToast(imported ? `已导入【${artist.name}】本地封面！` : (upToDate ? `【${artist.name}】本地封面已是最新。` : `【${artist.name}】未找到可导入的本地封面。`));
            await loadArtistsAndStats(artist.name, { preserveResults: true });
        } catch (e) { showToast('导入失败：' + e.message); } finally { state.isSaving = false; if (btn?.isConnected) { btn.disabled = false; if (labelEl && prevText != null) labelEl.textContent = prevText; } }
    }

    async function doImportAllLocal(force = false) {
        if (state.isBatchOperating) return;
        if (force && !await askConfirm({
            title: '强制刷新本地封面', desc: '忽略时间戳，把本地 artist.jpg 全部重新导入一遍。',
            list: ['适用于用其他软件（Mp3tag、foobar2000 等）改过歌手图片的情况', '已是最新的歌手会一并重导，耗时略长'],
            confirmText: '强制刷新',
        })) return;
        state.isBatchOperating = true;
        showToast(force ? '正在强制刷新：全量重新导入本地 artist.jpg...' : '正在扫描全库本地 artist.jpg 并批量导入官方库...');
        try {
            const data = await postJson(`${API_BASE}/scan-import-local`, { force: !!force });
            const count = data.data?.imported_count || 0, upToDate = data.data?.up_to_date_count || 0;
            showToast(force ? `强制刷新完成！已重新导入 ${count} 位歌手封面。` : `导入完成：新导入 ${count} 位${upToDate ? `，另有 ${upToDate} 位已是最新` : ''}。`);
            await loadArtistsAndStats(null, { preserveResults: true });
        } catch (e) { showToast('批量导入失败：' + e.message); }
        finally { state.isBatchOperating = false; }
    }

    async function doAlignAlbumArtists() {
        if (state.isBatchOperating) return;
        const guestCount = state.albumStats?.guest_artists_count || 0, comboCount = state.albumStats?.fold_combo_enabled === true ? (state.albumStats?.combo_artists_count || 0) : 0;
        const tail = comboCount ? `\n3. 同时将 ${comboCount} 位合体专辑艺术家归并到已存在的首位主歌手名下；\n4. 系统已自动生成逐行记录，可随时一键【还原】。` : '\n3. 系统已自动生成逐行记录，可随时一键【还原】。';
        if (!await askConfirm({
            title: '仅保留专辑艺术家',
            desc: `确认将全库曲目歌手对齐为专辑艺术家？\n\n1. 合唱/客串曲目将统一归入对应专辑的主艺术家；\n2. ${guestCount} 位无独立专辑的客串歌手将从歌手列表中移除；${tail}`,
            danger: true, confirmText: '确认净化',
        })) return;
        state.isBatchOperating = true;
        showToast('正在执行曲目歌手对齐与客串艺人净化...');
        try {
            const data = await postJson(`${API_BASE}/align-album-artists`), folded = data.data?.folded_albums_count || 0;
            showToast(`净化完成！${folded ? `已归并 ${folded} 张合体歌手专辑、` : '已'}对齐 ${data.data?.aligned_tracks_count || 0} 首合唱歌曲，清理 ${data.data?.removed_artists_count || 0} 位冗余${folded ? '客串/合体' : '客串'}歌手，当前收敛至 ${data.data?.total_artists_now || 0} 位专辑艺术家！`, 5000);
            await loadArtistsAndStats(null, { preserveResults: true });
        } catch (e) { showToast('执行对齐失败：' + e.message); }
        finally { state.isBatchOperating = false; }
    }

    async function doRevertAlbumArtists() {
        if (state.isBatchOperating) return;
        if (!await askConfirm({
            title: '还原原始歌手', desc: '按逐行记录还原本次对齐的曲目关联与歌手。',
            note: '若相关数据在对齐后被修改，冲突行会保留并提示。', confirmText: '还原',
        })) return;
        state.isBatchOperating = true;
        showToast('正在按逐行记录还原歌手关联...');
        try {
            const data = await postJson(`${API_BASE}/revert-album-artists`, {});
            if (data.data?.ok === false) {
                const pending = data.data?.pending_count;
                const reason = data.data?.error || data.data?.message || (pending ? `${pending} 项仍待处理` : '请检查冲突条目');
                if (data.data?.can_force && await askConfirm({
                    title: '部分条目还原受阻，是否保留现状并结束净化？', desc: reason,
                    note: '将清理剩余净化记录，不会覆盖净化后已被修改的曲目。', danger: true, confirmText: '保留现状并结束',
                })) {
                    const rf = await postJson(`${API_BASE}/revert-album-artists`, { force: true });
                    showToast(rf.data?.message || '已结束歌手列表净化。');
                    await loadArtistsAndStats();
                    return;
                }
                showToast('还原未完成：' + reason);
                await loadArtistsAndStats();
                return;
            }
            showToast(data.data?.message || '已还原本次对齐的歌手关联。');
            await loadArtistsAndStats();
        } catch (e) { showToast('还原失败：' + e.message); }
        finally { state.isBatchOperating = false; }
    }

    const WEB_FEATURES = { cover_button: true, auto_fill_year: true, artist_align: false };
    async function refreshWebFeatures() {
        try {
            const resp = await fetch(`${API_BASE}/settings`, { credentials: 'include' });
            const data = await responseJson(resp);
            if (resp.ok && data.ok && data.data) {
                WEB_FEATURES.cover_button = data.data.cover_button !== false;
                WEB_FEATURES.auto_fill_year = data.data.auto_fill_year !== false;
                WEB_FEATURES.artist_align = data.data.artist_align === true;
            }
        } catch (_) {}
    }

    const STAT_RE = /首歌\s*[·・]\s*\d+\s*张专辑/;
    function ownText(el) {
        let text = '';
        for (const node of el.childNodes) { if (node.nodeType === 3) text += node.nodeValue; }
        return text.trim();
    }
    function scanDetailMarks() {
        const stats = []; let playAll = false;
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
        const badNavBtn = document.getElementById('fn-mm-artists-nav-btn');
        if (badNavBtn) badNavBtn.remove();
        const staleManageBtn = document.getElementById('fn-mm-artists-icon-btn');
        if (staleManageBtn) staleManageBtn.remove();

        const onArtistsPath = (location.pathname === '/artists' || location.pathname.endsWith('/artists') || location.pathname.includes('/artist'));
        let isArtistDetail = false;
        if (WEB_FEATURES.cover_button && onArtistsPath) {
            if (new URLSearchParams(location.search).has('artistId')) isArtistDetail = true;
            else { const marks = scanDetailMarks(); isArtistDetail = marks.stats.length > 0 || marks.playAll; }
        }
        if (isArtistDetail) mountWebButtons._hotUntil = performance.now() + 1500;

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
                if (r.width >= 32 && r.width <= 56 && Math.abs(r.width - r.height) <= 8) return (mountWebButtons._anchor = el);
            }
            return null;
        };
        const notAboveOfficial = (btn, row) => {
            const anchor = officialAnchor(btn, row);
            if (!anchor) return true;
            const a = anchor.getBoundingClientRect(), b = btn.getBoundingClientRect();
            return (b.top + b.bottom) / 2 >= (a.top + a.bottom) / 2 - 6;
        };
        const scheduleRemount = () => {
            const now = performance.now();
            if (mountWebButtons._remountPending || now - (mountWebButtons._remountAt || 0) < 60) return;
            mountWebButtons._remountPending = true;
            requestAnimationFrame(() => { mountWebButtons._remountPending = false; mountWebButtons._remountAt = performance.now(); mountWebButtons(); });
        };
        const settleThenReveal = (btn) => {
            btn.style.visibility = 'hidden';
            let prevKey = '', stable = 0;
            const step = (n) => {
                if (!btn.isConnected) return;
                const row = btn.parentElement, aligned = !row || notAboveOfficial(btn, row);
                if (n > 10) { if (aligned) btn.style.visibility = ''; return; }
                const r = btn.getBoundingClientRect(), key = `${Math.round(r.x)},${Math.round(r.y)}`;
                if (key === prevKey) { if (++stable >= 2 && aligned) { btn.style.visibility = ''; return; } }
                else { prevKey = key; stable = 0; }
                requestAnimationFrame(() => step(n + 1));
            };
            requestAnimationFrame(() => step(0));
        };
        const ensureFrameGuard = () => {
            if (mountWebButtons._frameGuard) return;
            const tick = () => {
                mountWebButtons._frameGuard = requestAnimationFrame(tick);
                const target = mountWebButtons._btn, row = mountWebButtons._row;
                if (!target || !row) return;
                const hot = performance.now() < (mountWebButtons._hotUntil || 0) || target.style.visibility === 'hidden';
                if (!hot) { mountWebButtons._idleTick = ((mountWebButtons._idleTick || 0) + 1) % 12; if (mountWebButtons._idleTick !== 0) return; }
                if (!row.isConnected) {
                    const host = target.parentElement;
                    if (target.isConnected && host && !notAboveOfficial(target, host)) { target.style.visibility = 'hidden'; scheduleRemount(); }
                    return;
                }
                if (target.parentElement === row && !notAboveOfficial(target, row)) {
                    target.style.visibility = 'hidden'; mountWebButtons._rowStable = 0; scheduleRemount(); return;
                }
                const rr = row.getBoundingClientRect(), posKey = `${Math.round(rr.x)},${Math.round(rr.y)}`;
                if (posKey !== mountWebButtons._rowPos) { mountWebButtons._rowPos = posKey; mountWebButtons._rowStable = 0; target.style.visibility = 'hidden'; }
                else if (target.style.visibility === 'hidden' && (mountWebButtons._rowStable = (mountWebButtons._rowStable || 0) + 1) >= 2) {
                    target.style.visibility = ''; mountWebButtons._rowStable = 0;
                }
                if (target.parentElement !== row) { row.appendChild(target); settleThenReveal(target); }
            };
            mountWebButtons._frameGuard = requestAnimationFrame(tick);
        };
        const stopFrameGuard = () => {
            if (mountWebButtons._frameGuard) cancelAnimationFrame(mountWebButtons._frameGuard);
            Object.assign(mountWebButtons, { _frameGuard: 0, _row: null, _btn: null, _rowPos: '', _rowStable: 0, _anchor: null });
        };

        if (isArtistDetail) {
            const inNoise = (el) => !!(el.closest('aside') || el.closest('nav') || el.closest('#fn-music-manage-modal') || el.closest('#fn-enh-action-btn'));
            const isOfficialIconBtn = (el) => {
                if (!el || el.id === 'fn-enh-action-btn' || inNoise(el) || (el.textContent || '').trim() || !el.querySelector?.('svg')) return false;
                const r = el.getBoundingClientRect();
                return r.width >= 32 && r.width <= 56 && Math.abs(r.width - r.height) <= 8;
            };
            const isHorizontalFlexRow = (el) => { const cs = window.getComputedStyle(el); return cs.display.includes('flex') && !cs.flexDirection.startsWith('column'); };
            const iconBtnCandidates = (root) => Array.from(root.querySelectorAll('span, button, div')).filter(el =>
                el.childElementCount <= 3 && el.id !== 'fn-enh-action-btn' && el.querySelector?.('svg') && !inNoise(el) && !(el.textContent || '').trim());
            const resolveDetailHeader = () => {
                for (const leaf of scanDetailMarks().stats.filter(el => el.children.length === 0 && /^(DIV|SPAN|P)$/.test(el.tagName))) {
                    if (inNoise(leaf)) continue;
                    for (let i = 0, node = leaf.parentElement; i < 5 && node && node !== document.body; i++, node = node.parentElement) {
                        if (iconBtnCandidates(node).some(isOfficialIconBtn)) return node;
                    }
                }
                return null;
            };
            const resolveActionRow = () => {
                const scope = resolveDetailHeader();
                if (!scope) return null;
                const found = [];
                for (const el of iconBtnCandidates(scope)) {
                    if (!isOfficialIconBtn(el) || !el.parentElement || !isHorizontalFlexRow(el.parentElement)) continue;
                    const parent = el.parentElement, cls = typeof parent.className === 'string' ? parent.className : '';
                    const label = (el.getAttribute('aria-label') || el.getAttribute('title') || '').trim();
                    found.push({ row: parent, wrap: cls.includes('flex-wrap'), named: label.includes('排序') || label.includes('筛选') || /sort|filter/i.test(label) });
                }
                if (!found.length) return null;
                const outermost = found.filter(a => !found.some(b => b.row !== a.row && b.row.contains(a.row)));
                const pool = outermost.length ? outermost : found;
                return (pool.find(c => c.wrap && c.named) || pool.find(c => c.wrap) || pool.find(c => c.named) || pool[0]).row;
            };
            const resolveArtistName = (container) => {
                if (!container?.querySelectorAll) return '';
                let name = '', maxFs = 0;
                container.querySelectorAll('h1, h2, h3, div, span, p').forEach(n => {
                    if (n.children.length > 0) return;
                    const t = (n.textContent || '').trim();
                    if (!t || t.length > 120 || /播放全部|首歌|专辑|排序|筛选/.test(t)) return;
                    const fs = parseFloat(window.getComputedStyle(n).fontSize) || 0;
                    if (fs > maxFs && fs >= 13) { maxFs = fs; name = t; }
                });
                return name;
            };
            if (typeof mountWebButtons._detailArtist !== 'string') mountWebButtons._detailArtist = '';

            const guardActionRow = (btn, row) => {
                if (!btn) return;
                const prev = mountWebButtons._guard;
                if (prev && prev.btn === btn && prev.observer) return;
                if (prev?.observer) prev.observer.disconnect();
                const gs = { btn, lastRow: row || null, scheduled: false, tries: 0, observer: null };
                gs.observer = new MutationObserver((muts) => {
                    const lost = muts.some(m => Array.from(m.removedNodes).some(n => n.nodeType === 1 && (n === gs.btn || n.contains?.(gs.btn))));
                    if (!lost || gs.scheduled) return;
                    gs.scheduled = true; gs.tries = 0;
                    const restore = () => {
                        gs.scheduled = false;
                        const target = gs.btn; if (!target) return;
                        const currentRow = resolveActionRow();
                        if (currentRow) {
                            gs.lastRow = currentRow;
                            if (target.parentElement !== currentRow) { currentRow.appendChild(target); settleThenReveal(target); }
                            mountWebButtons._row = currentRow; return;
                        }
                        if (gs.lastRow) {
                            if (gs.lastRow.isConnected) { if (target.parentElement !== gs.lastRow) gs.lastRow.appendChild(target); }
                            else target.remove();
                            return;
                        }
                        if (++gs.tries <= 3) { gs.scheduled = true; requestAnimationFrame(restore); }
                    };
                    requestAnimationFrame(restore);
                });
                gs.observer.observe(document.body, { childList: true, subtree: true });
                mountWebButtons._guard = gs;
            };

            const header = resolveDetailHeader(), row = resolveActionRow(), artistName = resolveArtistName(header || row);
            if (row && artistName) {
                let btn = document.querySelector('#fn-enh-action-btn');
                if (!btn) {
                    injectStyles();
                    btn = document.createElement('button');
                    btn.id = 'fn-enh-action-btn';
                    btn.className = 'fn-enh-detail-icon-btn';
                    btn.setAttribute('title', '更换歌手封面');
                    btn.setAttribute('aria-label', '更换歌手封面');
                    btn.innerHTML = ICO_CAM;
                    btn.onclick = (e) => { e.stopPropagation(); openManageModal(mountWebButtons._detailArtist || artistName); };
                    settleThenReveal(btn);
                }
                if (btn.parentElement !== row) { row.appendChild(btn); settleThenReveal(btn); }
                guardActionRow(btn, row);
                mountWebButtons._row = row; mountWebButtons._btn = btn; ensureFrameGuard();
                mountWebButtons._detailArtist = artistName; mountWebButtons._detailMisses = 0;
            } else if (row && !artistName && document.querySelector('#fn-enh-action-btn')) {
                document.querySelector('#fn-enh-action-btn').style.visibility = 'hidden';
                mountWebButtons._detailArtist = '';
            } else if ((mountWebButtons._detailMisses = (mountWebButtons._detailMisses || 0) + 1) >= 5 && !mountWebButtons._warnedDetail) {
                mountWebButtons._warnedDetail = true;
                console.warn('[FnTools] 未能挂载「更换歌手封面」按钮：', { pathname: location.pathname, search: location.search, hasHeader: !!header, hasActionRow: !!row, artistName: artistName || '(未解析到歌手名)' });
            }
        } else {
            document.querySelector('#fn-enh-action-btn')?.remove();
            mountWebButtons._guard?.observer?.disconnect();
            mountWebButtons._guard = null;
            stopFrameGuard();
        }
    }

    function installPostScanYearRepair() {
        if (window.__fnMusicYearRepairInstalled) return;
        window.__fnMusicYearRepairInstalled = true;
        const nativeFetch = window.fetch;
        let scanWatch = null;
        const requestPath = (input) => {
            try { const v = typeof input === 'string' || input instanceof URL ? input : input?.url; return v ? new URL(v, location.href).pathname.replace(/\/+$/, '') : ''; }
            catch (_) { return ''; }
        };
        const requestMethod = (input, init) => String(init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
        const collectTasks = (value, depth = 0) => {
            if (depth > 4 || value == null) return [];
            if (Array.isArray(value)) return value.filter(x => x && typeof x === 'object' && !Array.isArray(x));
            if (typeof value !== 'object') return [];
            for (const key of ['data', 'list', 'tasks', 'result', 'payload']) {
                if (value[key] !== undefined) { const found = collectTasks(value[key], depth + 1); if (found.length) return found; }
            }
            return [];
        };
        const createdAtMs = (task) => {
            const raw = task?.createdAt;
            if (typeof raw === 'number' || /^\d+$/.test(String(raw || ''))) { const n = Number(raw); return n > 0 && n < 1e12 ? n * 1000 : n; }
            const parsed = Date.parse(String(raw || '')); return Number.isFinite(parsed) ? parsed : 0;
        };
        async function autoFillEnabled() {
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
            if (!token) { showToast('曲库扫描已完成；未读取到音乐登录令牌，请保持登录后手动补齐空缺年份。', 6000); return; }
            showToast('曲库扫描完成，正在从歌曲内嵌时间补齐空缺年份…', 5000);
            let scanResp, scanData;
            for (let attempt = 0; ; attempt++) {
                scanResp = await nativeFetch(`${API_BASE}/missing-years?after_id=${encodeURIComponent(afterId)}`, { credentials: 'include' });
                scanData = await responseJson(scanResp);
                if (!(scanData && scanData.busy) || attempt >= 6) break;
                await new Promise(resolve => setTimeout(resolve, 10000));
            }
            if (!scanResp.ok || !scanData.ok) throw new Error(scanData.error || '读取空缺年份失败');
            const items = scanData.data?.items || [];
            if (!items.length) return;
            let updated = 0, failed = 0, skipped = 0;
            for (let offset = 0; offset < items.length; offset += 100) {
                const resp = await nativeFetch(`${API_BASE}/refresh-missing-years`, {
                    method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ guids: items.slice(offset, offset + 100).map(item => item.guid), token }),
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
        async function postScanAlignIfEnabled() {
            try {
                const resp = await nativeFetch(`${API_BASE}/settings`, { credentials: 'include' });
                const data = await responseJson(resp);
                if (!resp.ok || data?.ok !== true || data?.data?.artist_align !== true) return;
                const res = await nativeFetch(`${API_BASE}/align-album-artists`, { method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' }, body: '{}' });
                const payload = await responseJson(res);
                const aligned = Number(payload?.data?.aligned_tracks_count || 0), removed = Number(payload?.data?.removed_artists_count || 0);
                if (res.ok && payload?.ok && (aligned || removed)) {
                    showToast(`扫描后已自动增量净化 ${aligned} 首合唱曲目，清理 ${removed} 位客串歌手`, 4500);
                }
            } catch (err) { console.warn('[FnTools] 扫描后增量净化歌手失败：', err); }
        }
        function finishScan(watch) {
            if (!watch || scanWatch !== watch || watch.repairStarted) return;
            watch.repairStarted = true; clearTimeout(watch.fallbackTimer);
            setTimeout(() => {
                repairEmptyYears(Number.isSafeInteger(watch.afterId) && watch.afterId >= 0 ? watch.afterId : null).catch(err => {
                    console.error('[FnTools] 扫描后日期兼容补齐失败：', err);
                    showToast('扫描后日期补齐失败：' + (err.message || err), 6000);
                }).finally(() => { postScanAlignIfEnabled(); });
            }, 1800);
        }
        function observeTaskResponse(response, watch) {
            response.clone().json().then(payload => {
                if (scanWatch !== watch || watch.repairStarted) return;
                const candidates = collectTasks(payload).filter(task => {
                    if (task.type !== 'fileScan') return false;
                    const created = createdAtMs(task);
                    return created ? created >= watch.startedAt - 10_000 : !task.done;
                });
                for (const task of candidates) { if (task.id != null) watch.taskIds.add(String(task.id)); watch.sawTask = true; }
                if (candidates.some(task => task.done !== true || task.cancelling === true)) {
                    clearTimeout(watch.fallbackTimer);
                    watch.fallbackTimer = setTimeout(() => finishScan(watch), 5 * 60 * 1000);
                    return;
                }
                if (watch.sawTask) finishScan(watch);
            }).catch(() => {});
        }
        window.fetch = function (input, init) {
            const path = requestPath(input), method = requestMethod(input, init);
            if (method === 'POST' && /\/api\/v1\/shared-library\/scan(?:-all)?$/.test(path)) {
                if (scanWatch) clearTimeout(scanWatch.fallbackTimer);
                const watch = scanWatch = { startedAt: 0, afterId: null, sawTask: false, taskIds: new Set(), repairStarted: false, fallbackTimer: null };
                return (async () => {
                    try {
                        const ac = typeof AbortController === 'function' ? new AbortController() : null, markTimer = ac ? setTimeout(() => ac.abort(), 1500) : null;
                        try {
                            const markResp = await nativeFetch(`${API_BASE}/ingest-watermark`, { credentials: 'include', signal: ac?.signal }), mark = await responseJson(markResp), rawMark = mark?.data?.max_track_id;
                            if (markResp.ok && mark?.ok === true && Number.isSafeInteger(rawMark) && rawMark >= 0) watch.afterId = rawMark;
                        } catch (markErr) { console.warn('[FnTools] 无法读取入库边界，扫描后将跳过自动补年：', markErr); } finally { if (markTimer) clearTimeout(markTimer); }
                        watch.startedAt = Date.now();
                        const response = await nativeFetch.apply(this, arguments);
                        if (!response.ok && scanWatch === watch) scanWatch = null;
                        else if (response.ok && scanWatch === watch) watch.fallbackTimer = setTimeout(() => finishScan(watch), 5 * 60 * 1000);
                        return response;
                    } catch (err) {
                        if (scanWatch === watch) { clearTimeout(watch.fallbackTimer); scanWatch = null; }
                        throw err;
                    }
                })();
            }
            const isTaskList = method === 'GET' && /\/api\/v1\/task\/list$/.test(path), watch = scanWatch;
            return nativeFetch.apply(this, arguments).then(response => {
                if (isTaskList && watch && !watch.repairStarted) observeTaskResponse(response, watch);
                return response;
            });
        };
    }

    installPostScanYearRepair();
    let debounceTimer = null;
    new MutationObserver(() => {
        if (mountWebButtons._btn) mountWebButtons._hotUntil = performance.now() + 1500;
        if (debounceTimer) clearTimeout(debounceTimer);
        debounceTimer = setTimeout(mountWebButtons, 250);
    }).observe(document.documentElement, { childList: true, subtree: true });
    refreshWebFeatures().finally(mountWebButtons);
    document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') refreshWebFeatures().finally(mountWebButtons);
    });
})();
