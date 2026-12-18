/**
 * Game shell: reduced-motion preference (resource HUD strip removed).
 */
(function () {
    'use strict';

    function initReducedMotion() {
        if (!window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
        document.body.classList.add('game-reduced-motion');
    }

    document.addEventListener('DOMContentLoaded', function () {
        if (!document.body.classList.contains('game-shell-active')) return;
        initReducedMotion();
    });
})();

/**
 * Toggle the mobile resource drawer.
 */
var resourceDrawerLastFocus = null;
var resourceDrawerBackground = [];
var resourceDrawerOverflow = '';
function toggleResourceDrawer() {
    var drawer = document.getElementById('game-resource-drawer');
    if (!drawer) return;
    var opening = !drawer.classList.contains('is-open');
    if (opening) {
        resourceDrawerLastFocus = document.activeElement;
        resourceDrawerBackground = Array.from(document.body.children).filter(function (el) { return el !== drawer && !el.inert; });
        resourceDrawerBackground.forEach(function (el) { el.inert = true; });
        resourceDrawerOverflow = document.body.style.overflow;
        drawer.inert = false;
        drawer.setAttribute('aria-hidden', 'false');
        drawer.classList.add('is-open');
        document.body.style.overflow = 'hidden';
        var close = drawer.querySelector('button');
        if (close) close.focus(); else drawer.focus();
    } else {
        drawer.classList.remove('is-open');
        drawer.setAttribute('aria-hidden', 'true');
        drawer.inert = true;
        resourceDrawerBackground.forEach(function (el) { el.inert = false; });
        resourceDrawerBackground = [];
        document.body.style.overflow = resourceDrawerOverflow;
        if (resourceDrawerLastFocus && resourceDrawerLastFocus.isConnected) resourceDrawerLastFocus.focus();
    }
    document.querySelectorAll('[aria-controls="game-resource-drawer"]').forEach(function (button) { button.setAttribute('aria-expanded', opening ? 'true' : 'false'); });
}
document.addEventListener('keydown', function (event) {
    var drawer = document.getElementById('game-resource-drawer');
    if (!drawer || !drawer.classList.contains('is-open')) return;
    if (event.key === 'Escape') { event.preventDefault(); toggleResourceDrawer(); return; }
    if (event.key !== 'Tab') return;
    var items = Array.from(drawer.querySelectorAll('a[href],button:not([disabled]),input:not([disabled]),select:not([disabled]),textarea:not([disabled]),[tabindex]:not([tabindex="-1"])')).filter(function (el) { return el.getClientRects().length; });
    if (!items.length) { event.preventDefault(); drawer.focus(); return; }
    if (event.shiftKey && document.activeElement === items[0]) { event.preventDefault(); items[items.length - 1].focus(); }
    else if (!event.shiftKey && document.activeElement === items[items.length - 1]) { event.preventDefault(); items[0].focus(); }
});
