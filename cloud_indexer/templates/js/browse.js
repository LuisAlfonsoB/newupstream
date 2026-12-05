{% raw %}
(function () {
    'use strict';
    var CFG = window.TG || {};
    function $(s, r) { return (r || document).querySelector(s); }
    function $$(s, r) { return Array.prototype.slice.call((r || document).querySelectorAll(s)); }
    function allCards() { return $$('.item-card'); }
    function visibleCards() { return allCards().filter(function (c) { return c.style.display !== 'none'; }); }
    function cardKey(c) { return c.dataset.alias + ':' + c.dataset.id; }
    function typing(e) {
        var t = e.target;
        return !!t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable);
    }
    function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) {} return null; }

    var toastEl = $('#toast'), toastTimer = null;
    function toast(msg) {
        if (!toastEl) return;
        toastEl.textContent = msg; toastEl.hidden = false;
        clearTimeout(toastTimer);
        toastTimer = setTimeout(function () { toastEl.hidden = true; }, 2600);
    }

    /* ---------------- Image viewer: slideshow, pinch-zoom, swipe ---------------- */
    var lb = $('#lb'), stage = $('#lb-stage'), img = $('#lb-img');
    var lbList = [], lbIdx = 0, playing = false, slideTimer = null;
    var slideMs = parseInt(store('tgSlideMs') || '4000', 10) || 4000;
    var Z = { s: 1, x: 0, y: 0 }, MAXZ = 6;
    var ptrs = {}, pinch = null, drag = null, lastTap = { t: 0, x: 0, y: 0 };

    function lbOpen() { return lb && !lb.hidden; }
    function applyZ() {
        img.style.transform = 'translate(' + Z.x + 'px,' + Z.y + 'px) scale(' + Z.s + ')';
        stage.classList.toggle('zoomed', Z.s > 1.001);
    }
    function clampZ() {
        if (Z.s <= 1) { Z.x = 0; Z.y = 0; return; }
        var mx = Math.max(0, (img.clientWidth * Z.s - stage.clientWidth) / 2);
        var my = Math.max(0, (img.clientHeight * Z.s - stage.clientHeight) / 2);
        Z.x = Math.min(mx, Math.max(-mx, Z.x));
        Z.y = Math.min(my, Math.max(-my, Z.y));
    }
    function resetZ() { Z.s = 1; Z.x = 0; Z.y = 0; applyZ(); }
    function zoomAt(px, py, ns) {            // px,py: point relative to the stage centre
        ns = Math.min(MAXZ, Math.max(1, ns));
        var k = ns / Z.s;
        Z.x = px - (px - Z.x) * k; Z.y = py - (py - Z.y) * k; Z.s = ns;
        clampZ(); applyZ();
    }
    function rel(cx, cy) {
        var r = stage.getBoundingClientRect();
        return { x: cx - (r.left + r.width / 2), y: cy - (r.top + r.height / 2) };
    }

    function schedule() {
        clearTimeout(slideTimer);
        if (!playing || !lbOpen()) return;
        slideTimer = setTimeout(function () {
            if (Z.s > 1.001) { schedule(); return; }      // don't move on while the picture is zoomed
            lbShow(lbIdx + 1);
        }, slideMs);
    }
    function setPlaying(on) {
        playing = on;
        var b = $('#lb-play');
        b.classList.toggle('is-on', on);
        b.innerHTML = on ? '&#10074;&#10074; Pause' : '&#9654; Slideshow';
        if (on) schedule(); else clearTimeout(slideTimer);
    }
    function lbShow(i) {
        lbIdx = (i + lbList.length) % lbList.length;
        var c = lbList[lbIdx], my = lbIdx;
        resetZ();
        $('#lb-title').textContent = c.dataset.title || '';
        $('#lb-count').textContent = (lbIdx + 1) + ' / ' + lbList.length;
        $('#lb-open').href = c.dataset.page;
        var dl = $('#lb-dl');
        if (c.dataset.dl) { dl.href = c.dataset.dl; dl.hidden = false; } else { dl.hidden = true; }
        $('#lb-prev').hidden = $('#lb-next').hidden = lbList.length < 2;
        $('#lb-status').textContent = 'Loading…';
        img.style.opacity = '.55';
        img.src = c.dataset.thumb;                      // instant preview, then the original
        var loader = new Image();
        loader.onload = function () { if (my !== lbIdx) return; img.src = c.dataset.full; img.style.opacity = ''; $('#lb-status').textContent = ''; schedule(); };
        loader.onerror = function () { if (my !== lbIdx) return; img.style.opacity = ''; $('#lb-status').textContent = 'Could not load the full image.'; schedule(); };
        loader.src = c.dataset.full;
        [1, -1].forEach(function (d) {
            var n = lbList[(lbIdx + d + lbList.length) % lbList.length];
            if (n && n !== c) new Image().src = n.dataset.full;
        });
    }
    function lbOpenAt(card) {
        lbList = visibleCards().filter(function (c) { return c.dataset.img === '1'; });
        var i = lbList.indexOf(card);
        if (i < 0) return;
        lb.hidden = false;
        document.body.style.overflow = 'hidden';
        $('#lb-speed').value = String(slideMs);
        lbShow(i);
    }
    function lbClose() {
        setPlaying(false);
        if (document.fullscreenElement && document.exitFullscreen) document.exitFullscreen();
        lb.hidden = true;
        document.body.style.overflow = '';
        img.removeAttribute('src');
    }

    if (lb) {
        $('#lb-close').addEventListener('click', lbClose);
        $('#lb-prev').addEventListener('click', function () { lbShow(lbIdx - 1); });
        $('#lb-next').addEventListener('click', function () { lbShow(lbIdx + 1); });
        $('#lb-play').addEventListener('click', function () { setPlaying(!playing); });
        $('#lb-speed').addEventListener('change', function (e) { slideMs = parseInt(e.target.value, 10) || 4000; store('tgSlideMs', String(slideMs)); schedule(); });
        var fs = $('#lb-full');
        if (!document.fullscreenEnabled) fs.hidden = true;
        fs.addEventListener('click', function () {
            if (document.fullscreenElement) document.exitFullscreen(); else lb.requestFullscreen();
        });
        stage.addEventListener('click', function (e) { if (e.target === stage && Z.s <= 1.001) lbClose(); });

        stage.addEventListener('wheel', function (e) {
            e.preventDefault();
            var p = rel(e.clientX, e.clientY);
            zoomAt(p.x, p.y, Z.s * (e.deltaY < 0 ? 1.2 : 1 / 1.2));
        }, { passive: false });

        stage.addEventListener('pointerdown', function (e) {
            if (e.target.closest('.lb-nav')) return;
            ptrs[e.pointerId] = { x: e.clientX, y: e.clientY };
            var ids = Object.keys(ptrs);
            if (ids.length === 2) {
                var a = ptrs[ids[0]], b = ptrs[ids[1]];
                pinch = { d: Math.hypot(a.x - b.x, a.y - b.y) || 1, s: Z.s };
                drag = null;
            } else if (ids.length === 1) {
                drag = { x: e.clientX, y: e.clientY, tx: Z.x, ty: Z.y, moved: false };
            }
        });
        window.addEventListener('pointermove', function (e) {
            if (!ptrs[e.pointerId]) return;
            ptrs[e.pointerId] = { x: e.clientX, y: e.clientY };
            var ids = Object.keys(ptrs);
            if (ids.length === 2 && pinch) {
                var a = ptrs[ids[0]], b = ptrs[ids[1]];
                var mid = rel((a.x + b.x) / 2, (a.y + b.y) / 2);
                zoomAt(mid.x, mid.y, pinch.s * (Math.hypot(a.x - b.x, a.y - b.y) / pinch.d));
            } else if (ids.length === 1 && drag) {
                var dx = e.clientX - drag.x, dy = e.clientY - drag.y;
                if (Math.abs(dx) + Math.abs(dy) > 6) drag.moved = true;
                if (Z.s > 1.001) { Z.x = drag.tx + dx; Z.y = drag.ty + dy; clampZ(); applyZ(); }
            }
        });
        function pointerEnd(e) {
            if (!ptrs[e.pointerId]) return;
            delete ptrs[e.pointerId];
            if (Object.keys(ptrs).length < 2) pinch = null;
            if (Object.keys(ptrs).length === 0 && drag) {
                var dx = e.clientX - drag.x, dy = e.clientY - drag.y, moved = drag.moved;
                drag = null;
                if (Z.s <= 1.001 && Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.5) {
                    lbShow(lbIdx + (dx < 0 ? 1 : -1));            // swipe
                } else if (!moved && e.target === img) {
                    var now = Date.now();
                    if (now - lastTap.t < 320 && Math.abs(e.clientX - lastTap.x) < 30 && Math.abs(e.clientY - lastTap.y) < 30) {
                        var p = rel(e.clientX, e.clientY);          // double tap / double click
                        if (Z.s > 1.001) resetZ(); else zoomAt(p.x, p.y, 2.5);
                        lastTap.t = 0;
                    } else { lastTap = { t: now, x: e.clientX, y: e.clientY }; }
                }
            }
        }
        window.addEventListener('pointerup', pointerEnd);
        window.addEventListener('pointercancel', function (e) { delete ptrs[e.pointerId]; pinch = null; drag = null; });

        document.addEventListener('click', function (e) {              // open a picture
            if (e.button || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
            var a = e.target.closest ? e.target.closest('a.ui-thumb[data-lightbox]') : null;
            if (!a) return;
            e.preventDefault();
            lbOpenAt(a.closest('.item-card'));
        });
    }

    /* ---------------- Selection, playlists, ZIP ---------------- */
    var selected = {}, selectMode = false, lastClicked = null;
    function selCount() { return Object.keys(selected).length; }
    function selectedCards() { return allCards().filter(function (c) { return selected[cardKey(c)]; }); }
    function setCard(c, on) {
        if (on) selected[cardKey(c)] = true; else delete selected[cardKey(c)];
        c.classList.toggle('is-selected', on);
    }
    function updateBar() {
        var bar = $('#sel-bar');
        if (!bar) return;
        var sel = selectedCards();
        bar.hidden = !(selectMode && selCount() > 0);
        $('#sel-count').textContent = selCount() + ' selected';
        var playable = sel.filter(function (c) { return c.dataset.kind === 'video' || c.dataset.kind === 'audio'; }).length;
        var images = sel.filter(function (c) { return c.dataset.kind === 'image'; }).length;
        $('#sel-copy').hidden = CFG.blocked;
        $('#sel-m3u').hidden = CFG.blocked || playable === 0;
        $('#sel-zip').hidden = CFG.blocked || images === 0;
        $('#sel-zip').textContent = 'Download images (ZIP · ' + images + ')';
    }
    function clearSelection() { allCards().forEach(function (c) { setCard(c, false); }); selected = {}; updateBar(); }
    function setSelectMode(on) {
        selectMode = on;
        document.body.classList.toggle('select-mode', on);
        var t = $('#select-toggle'); if (t) t.checked = on;
        if (!on) clearSelection(); else updateBar();
    }
    function streamUrl(c) { return location.protocol + '//' + (CFG.auth || '') + location.host + c.dataset.stream; }
    function copyText(text, okMsg) {
        function done(ok) { toast(ok ? okMsg : 'Copy failed'); }
        if (navigator.clipboard && window.isSecureContext) {
            navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(false); });
        } else {
            var t = document.createElement('textarea'); t.value = text; document.body.appendChild(t); t.select();
            var ok = false; try { ok = document.execCommand('copy'); } catch (e) {}
            document.body.removeChild(t); done(ok);
        }
    }
    function saveText(name, text) {
        var a = document.createElement('a');
        a.href = URL.createObjectURL(new Blob([text], { type: 'application/vnd.apple.mpegurl' }));
        a.download = name; document.body.appendChild(a); a.click(); document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
    }

    if ($('#sel-bar')) {
        var tg = $('#select-toggle');
        if (tg) tg.addEventListener('change', function () { setSelectMode(tg.checked); });
        $('#sel-clear').addEventListener('click', function () { setSelectMode(false); });
        $('#sel-all').addEventListener('click', function () {
            visibleCards().forEach(function (c) { if (c.dataset.name) setCard(c, true); }); updateBar();
        });
        $('#sel-copy').addEventListener('click', function () {
            var urls = selectedCards().filter(function (c) { return c.dataset.stream; }).map(streamUrl);
            if (urls.length) copyText(urls.join('\n'), urls.length + ' link' + (urls.length > 1 ? 's' : '') + ' copied');
        });
        $('#sel-m3u').addEventListener('click', function () {
            var items = selectedCards().filter(function (c) { return c.dataset.kind === 'video' || c.dataset.kind === 'audio'; });
            if (!items.length) { toast('Select some videos or audio first'); return; }
            var text = '#EXTM3U\n' + items.map(function (c) { return '#EXTINF:-1,' + c.dataset.name.replace(/[\r\n]/g, ' ') + '\n' + streamUrl(c); }).join('\n') + '\n';
            saveText('playlist.m3u8', text);
            toast('Playlist with ' + items.length + ' item' + (items.length > 1 ? 's' : '') + ' saved');
        });
        $('#sel-zip').addEventListener('click', function () {
            var groups = {}, n = 0;
            selectedCards().filter(function (c) { return c.dataset.kind === 'image'; }).forEach(function (c) {
                (groups[c.dataset.alias] = groups[c.dataset.alias] || []).push(c.dataset.id); n++;
            });
            var urls = [];
            Object.keys(groups).forEach(function (alias) {
                for (var i = 0; i < groups[alias].length; i += 150) {
                    urls.push('/' + alias + '/zip?ids=' + groups[alias].slice(i, i + 150).join(','));
                }
            });
            urls.forEach(function (u, i) {
                setTimeout(function () {
                    var a = document.createElement('a'); a.href = u; a.download = ''; document.body.appendChild(a); a.click(); document.body.removeChild(a);
                }, i * 900);
            });
            toast('Preparing ' + n + ' image' + (n > 1 ? 's' : '') + (urls.length > 1 ? ' in ' + urls.length + ' ZIP files' : '') + '…');
        });

        // In select mode a click on a card selects it (the action buttons still work).
        document.addEventListener('click', function (e) {
            if (!selectMode || (lb && lbOpen())) return;
            var c = e.target.closest ? e.target.closest('.item-card') : null;
            if (!c || e.target.closest('.ui-actions')) return;
            e.preventDefault(); e.stopPropagation();
            if (!c.dataset.name) return;                     // text-only cards can't be selected
            if (e.shiftKey && lastClicked && lastClicked !== c) {
                var vis = visibleCards(), a = vis.indexOf(lastClicked), b = vis.indexOf(c);
                if (a >= 0 && b >= 0) vis.slice(Math.min(a, b), Math.max(a, b) + 1).forEach(function (x) { if (x.dataset.name) setCard(x, true); });
            } else {
                setCard(c, !selected[cardKey(c)]);
            }
            lastClicked = c; updateBar();
        }, true);
    }

    /* ---------------- Keyboard navigation ---------------- */
    var focused = null;
    function focusCard(c) {
        if (!c) return;
        if (focused) focused.classList.remove('is-kb');
        focused = c; c.classList.add('is-kb');
        c.focus({ preventScroll: true });
        c.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    }
    function move(dir) {
        var list = visibleCards();
        if (!list.length) return;
        if (!focused || list.indexOf(focused) < 0) { focusCard(list[0]); return; }
        var r = focused.getBoundingClientRect(), cx = r.left + r.width / 2, cy = r.top + r.height / 2, best = null, bs = Infinity;
        list.forEach(function (c) {
            if (c === focused) return;
            var q = c.getBoundingClientRect(), dx = q.left + q.width / 2 - cx, dy = q.top + q.height / 2 - cy, p, s;
            if (dir === 'right') { if (dx <= 8) return; p = dx; s = Math.abs(dy); }
            else if (dir === 'left') { if (dx >= -8) return; p = -dx; s = Math.abs(dy); }
            else if (dir === 'down') { if (dy <= 8) return; p = dy; s = Math.abs(dx); }
            else { if (dy >= -8) return; p = -dy; s = Math.abs(dx); }
            var score = p + s * 3;
            if (score < bs) { bs = score; best = c; }
        });
        if (!best && (dir === 'left' || dir === 'right')) {          // wrap to the previous / next card
            best = list[list.indexOf(focused) + (dir === 'right' ? 1 : -1)];
        }
        if (best) focusCard(best);
        else if (dir === 'down' && window.TG_loadMore) window.TG_loadMore();
    }
    function activate(c) {
        if (selectMode && c.dataset.name) { setCard(c, !selected[cardKey(c)]); lastClicked = c; updateBar(); return; }
        if (c.dataset.img === '1') { lbOpenAt(c); return; }
        var a = $('a.ui-title', c);
        if (a) location.href = a.href;
    }
    document.addEventListener('keydown', function (e) {
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        if (lbOpen()) {
            if (e.key === 'Escape') lbClose();
            else if (e.key === 'ArrowLeft') lbShow(lbIdx - 1);
            else if (e.key === 'ArrowRight') lbShow(lbIdx + 1);
            else if (e.key === ' ') { e.preventDefault(); setPlaying(!playing); }
            else if (e.key === '+' || e.key === '=') zoomAt(0, 0, Z.s * 1.3);
            else if (e.key === '-') zoomAt(0, 0, Z.s / 1.3);
            else if (e.key === '0') resetZ();
            else if (e.key === 'f' || e.key === 'F') { if (document.fullscreenEnabled) $('#lb-full').click(); }
            return;
        }
        if (typing(e)) { if (e.key === 'Escape') e.target.blur(); return; }
        var dir = { ArrowRight: 'right', ArrowLeft: 'left', ArrowDown: 'down', ArrowUp: 'up' }[e.key];
        if (dir && allCards().length) { e.preventDefault(); move(dir); }
        else if (e.key === 'Enter' && focused && document.body.contains(focused)) { e.preventDefault(); activate(focused); }
        else if (e.key === ' ' && focused && document.body.contains(focused) && focused.dataset.name) {
            e.preventDefault();
            if (!selectMode) setSelectMode(true);
            setCard(focused, !selected[cardKey(focused)]); lastClicked = focused; updateBar();
        }
        else if (e.key === '/') { var s = $('#search'); if (s) { e.preventDefault(); s.focus(); s.select(); } }
        else if (e.key === 's' && $('#sel-bar')) { setSelectMode(!selectMode); }
        else if (e.key === 'Escape' && selectMode) { setSelectMode(false); }
    });

    /* ---------------- Infinite scroll ---------------- */
    var grid = $('#items'), pager = $('.ui-pager');
    if (grid && pager && CFG.infinite !== false) {
        var nextUrl = null, loading = false, chain = 0, io = null;
        var sentinel = document.createElement('div');
        sentinel.id = 'scroll-sentinel'; sentinel.className = 'ui-muted';
        grid.parentNode.insertBefore(sentinel, grid.nextSibling);
        var on = store('tgInfinite') !== '0';

        function readNext(root) { var a = $('a[title="Next page"]', root); return a ? a.getAttribute('href') : null; }
        nextUrl = readNext(document);
        function totalUpdate() { var t = $('#total-count'); if (t) t.textContent = allCards().length; if (window.applyView) window.applyView(); }
        function loadMore() {
            if (!on || loading || !nextUrl) return;
            loading = true; chain++;
            sentinel.textContent = 'Loading more…';
            fetch(nextUrl, { credentials: 'same-origin' }).then(function (r) {
                if (!r.ok) throw new Error('HTTP ' + r.status);
                return r.text();
            }).then(function (html) {
                var doc = new DOMParser().parseFromString(html, 'text/html');
                var have = {}; allCards().forEach(function (c) { have[cardKey(c)] = true; });
                var n = allCards().length, newGrid = doc.getElementById('items');
                if (newGrid) $$('.item-card', newGrid).forEach(function (c) {
                    if (have[cardKey(c)]) return;
                    var node = document.importNode(c, true);
                    node.dataset.idx = n++;
                    grid.appendChild(node);
                });
                nextUrl = readNext(doc);
                sentinel.textContent = nextUrl ? '' : 'End of results';
                loading = false;
                totalUpdate();
                if (nextUrl) { if (chain >= 4) showMore(); else { io.unobserve(sentinel); io.observe(sentinel); } }
            }).catch(function () {
                loading = false;
                sentinel.innerHTML = 'Could not load more. <a href="#" class="ui-link" id="retry-more">Retry</a>';
                $('#retry-more').addEventListener('click', function (e) { e.preventDefault(); loadMore(); });
            });
        }
        function showMore() {
            sentinel.innerHTML = '<button type="button" class="ui-btn" id="more-btn">Load more</button>';
            $('#more-btn').addEventListener('click', function () { chain = 0; loadMore(); });
        }
        window.TG_loadMore = function () { chain = 0; loadMore(); };
        io = new IntersectionObserver(function (es) {
            if (!es[0].isIntersecting) return;
            if (chain >= 4) { showMore(); return; }       // many pages loaded without scrolling: ask first
            loadMore();
        }, { rootMargin: '800px' });
        var scrollTimer = null;
        window.addEventListener('scroll', function () {
            clearTimeout(scrollTimer);
            scrollTimer = setTimeout(function () { if (chain >= 4 && !loading) { chain = 0; sentinel.textContent = ''; io.unobserve(sentinel); io.observe(sentinel); } }, 200);
        }, { passive: true });

        function setInfinite(enabled) {
            on = enabled; store('tgInfinite', enabled ? '1' : '0');
            var t = $('#infinite-toggle'); if (t) t.checked = enabled;
            pager.style.display = enabled ? 'none' : '';
            if (enabled) { sentinel.textContent = nextUrl ? '' : (allCards().length ? 'End of results' : ''); chain = 0; io.observe(sentinel); }
            else { io.unobserve(sentinel); sentinel.textContent = ''; }
        }
        var it = $('#infinite-toggle');
        if (it) it.addEventListener('change', function () { setInfinite(it.checked); });
        setInfinite(on);
    }
})();
{% endraw %}
