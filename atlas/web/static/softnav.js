// מעבר מהיר בין המסכים (שיחות / לידים / תורים...) בלי לטעון מחדש את כל הדף.
//
// לחיצה על קישור בתפריט (סרגל הצד, הסרגל התחתון, גיליון "עוד") מביאה את הדף החדש ברקע ומחליפה רק את
// התוכן (<main id="main">), את הכותרת ואת סימון הפריט הפעיל בתפריט. העיצוב, הגופנים והסקריפטים של
// המעטפת לא נטענים מחדש, אין הבהוב לבן, והבקשה מתחילה כבר כשהאצבע נוגעת בקישור (לפני שהלחיצה הושלמה).
//
// הקושי: הסקריפטים של כל עמוד מפעילים טיימרים (בדיקת הודעות חדשות כל כמה שניות) ומאזינים על window /
// document. אם רק מחליפים את התוכן, הם ממשיכים לרוץ על עמוד שכבר לא קיים. לכן הקובץ הזה נטען ראשון
// (ב-<head>) ועוטף את setTimeout / setInterval / requestAnimationFrame / addEventListener ואת
// ה-Observers: כל אחד מהם נרשם לפי "הדור" של הקוד שיצר אותו - קוד של המעטפת (base.html, push.js) נשאר
// לתמיד, קוד של עמוד (סקריפט בתוך <main>, וכל מה שהוא מפעיל בהמשך) מבוטל כשעוברים לעמוד אחר.
// כל תקלה (תשובה לא צפויה, התחברות שפגה, שגיאה) - נופלים לטעינה רגילה של הדף.
(function () {
    'use strict';
    if (!window.fetch || !window.DOMParser || !history.pushState || !window.WeakMap) return;

    var SHELL = -1;          // דור המעטפת - לא מבוטל לעולם
    var gen = 0;             // הדור של העמוד המוצג עכשיו
    var ctx = null;          // הדור של הקוד שרץ ברגע זה (בתוך callback עטוף)
    var pageTimers = [];     // [{gen, kind, id}]
    var pageListeners = [];  // [{gen, target, type, fn, options}]
    var pageObservers = [];  // [{gen, observer}]
    var deferredReady = null; // בזמן הרצת סקריפטים של עמוד שהוחלף: מאזיני DOMContentLoaded/load שמחכים

    function ownerGen() {
        if (ctx !== null) return ctx;
        var s = document.currentScript;
        if (s) return s.closest && s.closest('#main') ? gen : SHELL;
        return gen;  // קוד אסינכרוני (then של fetch וכו') - כמעט תמיד של העמוד
    }

    function wrap(fn, g) {
        return function () {
            if (g !== SHELL && g !== gen) return undefined;  // עמוד שכבר הוחלף
            var prev = ctx;
            ctx = g;
            try { return fn.apply(this, arguments); } finally { ctx = prev; }
        };
    }

    // --- טיימרים ---
    function patchTimer(name, clearName, kind) {
        var orig = window[name];
        var origClear = window[clearName];
        if (!orig) return;
        window[name] = function (fn) {
            if (typeof fn !== 'function') return orig.apply(window, arguments);
            var g = ownerGen();
            var args = Array.prototype.slice.call(arguments);
            args[0] = wrap(fn, g);
            var id = orig.apply(window, args);
            if (g !== SHELL) {
                if (pageTimers.length > 2000) pageTimers = pageTimers.slice(-1000);
                pageTimers.push({ gen: g, clear: origClear, id: id });
            }
            return id;
        };
    }
    patchTimer('setTimeout', 'clearTimeout');
    patchTimer('setInterval', 'clearInterval');
    patchTimer('requestAnimationFrame', 'cancelAnimationFrame');

    // --- מאזינים ---
    var proto = EventTarget.prototype;
    var origAdd = proto.addEventListener;
    var origRemove = proto.removeEventListener;
    var wrappedOf = new WeakMap();  // fn -> [{target, type, capture, wrapped}]

    function captureOf(options) {
        return typeof options === 'boolean' ? options : !!(options && options.capture);
    }

    proto.addEventListener = function (type, fn, options) {
        if (typeof fn !== 'function') return origAdd.call(this, type, fn, options);
        var g = ownerGen();
        // סקריפט של עמוד שהוחלף רץ אחרי שהמסמך כבר נטען - DOMContentLoaded/load לא יגיעו, אז מריצים אחר כך
        if (deferredReady && g !== SHELL && (this === document || this === window) && (type === 'DOMContentLoaded' || type === 'load')) {
            deferredReady.push(wrap(fn, g));
            return undefined;
        }
        var wrapped = wrap(fn, g);
        var capture = captureOf(options);
        var list = wrappedOf.get(fn);
        if (!list) { list = []; wrappedOf.set(fn, list); }
        list.push({ target: this, type: type, capture: capture, wrapped: wrapped });
        // מאזינים של עמוד על משהו שלא נמחק יחד עם התוכן (window, document, הסרגל התחתון...) - להסרה במעבר
        if (g !== SHELL) {
            var main = document.getElementById('main');
            var insideMain = this instanceof Node && main && main.contains(this);
            if (!insideMain) pageListeners.push({ gen: g, target: this, type: type, fn: wrapped, options: options });
        }
        return origAdd.call(this, type, wrapped, options);
    };

    proto.removeEventListener = function (type, fn, options) {
        var list = typeof fn === 'function' ? wrappedOf.get(fn) : null;
        if (list) {
            var capture = captureOf(options);
            for (var i = 0; i < list.length; i++) {
                var r = list[i];
                if (r.target === this && r.type === type && r.capture === capture) {
                    list.splice(i, 1);
                    return origRemove.call(this, type, r.wrapped, options);
                }
            }
        }
        return origRemove.call(this, type, fn, options);
    };

    // --- Observers (ResizeObserver של השיחה הפתוחה וכו') ---
    ['ResizeObserver', 'MutationObserver', 'IntersectionObserver'].forEach(function (name) {
        var Orig = window[name];
        if (!Orig) return;
        var Patched = function (cb, opts) {
            var g = ownerGen();
            var obs = new Orig(typeof cb === 'function' ? wrap(cb, g) : cb, opts);
            if (g !== SHELL) pageObservers.push({ gen: g, observer: obs });
            return obs;
        };
        Patched.prototype = Orig.prototype;
        window[name] = Patched;
    });

    // מבטלת את כל מה שהעמוד הנוכחי הפעיל
    function teardown() {
        pageTimers.forEach(function (t) { try { t.clear.call(window, t.id); } catch (e) { /* ignore */ } });
        pageTimers = [];
        pageListeners.forEach(function (l) { try { origRemove.call(l.target, l.type, l.fn, l.options); } catch (e) { /* ignore */ } });
        pageListeners = [];
        pageObservers.forEach(function (o) { try { o.observer.disconnect(); } catch (e) { /* ignore */ } });
        pageObservers = [];
    }

    // --- טעינת עמוד ---
    var prefetched = null;  // {url, promise, at}
    var shownUrl = location.pathname + location.search;  // הדף שהתוכן שלו מוצג עכשיו
    var navToken = 0;

    function sameOriginPage(a) {
        if (!a || !a.href || a.target && a.target !== '_self' || a.hasAttribute('download')) return null;
        var url = new URL(a.href, location.href);
        if (url.origin !== location.origin || url.pathname.indexOf('/static/') === 0) return null;
        if (url.pathname === location.pathname && url.search === location.search && url.hash) return null;
        return url;
    }

    function navLink(target) {
        var a = target && target.closest && target.closest('a[href]');
        if (!a || !a.closest('.sidebar, .bottom-nav, .more-sheet, [data-soft-nav]')) return null;
        if (a.closest('[data-no-soft-nav]')) return null;
        return sameOriginPage(a) ? a : null;
    }

    function request(url) {
        if (prefetched && prefetched.url === url && Date.now() - prefetched.at < 8000) {
            var p = prefetched.promise;
            prefetched = null;
            return p;
        }
        return fetch(url, { credentials: 'same-origin', headers: { 'X-Soft-Nav': '1' } }).then(function (r) {
            var type = r.headers.get('Content-Type') || '';
            if (!r.ok || type.indexOf('text/html') === -1) throw new Error('not a page');
            var finalUrl = new URL(r.url || url, location.href);
            if (finalUrl.pathname === '/login') throw new Error('login');
            return r.text().then(function (html) { return { html: html, url: finalUrl.pathname + finalUrl.search }; });
        });
    }

    function prefetch(url) {
        if (prefetched && prefetched.url === url && Date.now() - prefetched.at < 8000) return;
        var promise = request(url);
        promise.catch(function () { /* ייטען שוב בלחיצה */ });
        prefetched = { url: url, promise: promise, at: Date.now() };
    }

    function shellKey(el) {
        return el.tagName + '#' + (el.id || '') + '.' + (el.className && el.className.baseVal === undefined ? el.className : '');
    }

    function syncNav(doc) {
        // סימון הפריט הפעיל ומוני ההתראות - לפי הדף החדש, בלי להחליף את האלמנטים (יש עליהם מאזינים)
        ['.sidebar a', '.bottom-nav .bn-item', '.more-sheet a'].forEach(function (sel) {
            var mine = document.querySelectorAll(sel);
            var theirs = doc.querySelectorAll(sel);
            if (mine.length !== theirs.length) return;
            for (var i = 0; i < mine.length; i++) {
                mine[i].className = theirs[i].className;
                if (theirs[i].hasAttribute('aria-current')) mine[i].setAttribute('aria-current', theirs[i].getAttribute('aria-current'));
                else mine[i].removeAttribute('aria-current');
            }
        });
        var more = document.getElementById('more-btn');
        var moreNew = doc.getElementById('more-btn');
        if (more && moreNew) more.className = moreNew.className;
        doc.querySelectorAll('[data-nav-count]').forEach(function (badge) {
            var kind = badge.getAttribute('data-nav-count');
            document.querySelectorAll('[data-nav-count="' + kind + '"]').forEach(function (mineBadge) {
                mineBadge.textContent = badge.textContent;
                mineBadge.hidden = badge.hidden;
            });
        });
    }

    function runScripts(container) {
        var scripts = Array.prototype.slice.call(container.querySelectorAll('script'));
        scripts.forEach(function (old) {
            var type = old.getAttribute('type');
            if (type && type !== 'text/javascript' && type !== 'module') return;  // JSON וכו' - נתונים, לא קוד
            var s = document.createElement('script');
            for (var i = 0; i < old.attributes.length; i++) s.setAttribute(old.attributes[i].name, old.attributes[i].value);
            s.text = old.textContent;
            old.parentNode.replaceChild(s, old);  // הרצה סינכרונית, במקום של הסקריפט המקורי (currentScript תקין)
        });
    }

    function swap(page, push) {
        var doc = new DOMParser().parseFromString(page.html, 'text/html');
        var newMain = doc.getElementById('main');
        var oldMain = document.getElementById('main');
        if (!newMain || !oldMain) throw new Error('no main');

        teardown();
        gen += 1;

        // אלמנטים שעמוד קודם הוסיף ישירות ל-body (חלונות, הודעות זמניות) - כל מה שלא קיים בדף החדש
        var shell = {};
        Array.prototype.forEach.call(doc.body.children, function (el) { shell[shellKey(el)] = true; });
        Array.prototype.slice.call(document.body.children).forEach(function (el) {
            if (el.tagName !== 'SCRIPT' && !shell[shellKey(el)] && !el.classList.contains('softnav-bar')) el.remove();
        });
        // משתנים/סגנונות שהעמוד הקודם שם על html/body (למשל גובה המסך של השיחות בטלפון)
        document.documentElement.removeAttribute('style');
        document.body.removeAttribute('style');

        var keep = ['dark', 'sidebar-collapsed'].filter(function (c) { return document.body.classList.contains(c); });
        document.body.className = doc.body.className;
        keep.forEach(function (c) { document.body.classList.add(c); });
        document.title = doc.title;

        var flash = document.querySelector('.flash-container');
        var flashNew = doc.querySelector('.flash-container');
        if (flash && flashNew) flash.innerHTML = flashNew.innerHTML;
        syncNav(doc);

        var imported = document.importNode(newMain, true);
        oldMain.parentNode.replaceChild(imported, oldMain);

        shownUrl = page.url;
        if (push) history.pushState({ softnav: true }, '', page.url);
        else if (location.pathname + location.search !== page.url) history.replaceState({ softnav: true }, '', page.url);
        window.scrollTo(0, 0);

        deferredReady = [];
        try {
            runScripts(imported);
        } finally {
            var ready = deferredReady;
            deferredReady = null;
            ready.forEach(function (fn) { try { fn.call(document, new Event('DOMContentLoaded')); } catch (e) { setTimeout(function () { throw e; }); } });
        }
        document.dispatchEvent(new CustomEvent('softnav:load'));
    }

    function navigate(url, push) {
        var token = ++navToken;
        document.body.classList.add('softnav-loading');
        return request(url).then(function (page) {
            if (token !== navToken) return;  // בינתיים לחצו על משהו אחר
            swap(page, push);
        }).catch(function () {
            if (token !== navToken) return;
            if (push) location.href = url; else location.reload();
        }).then(function () {
            if (token === navToken) document.body.classList.remove('softnav-loading');
        });
    }

    // מתחילים להביא כבר במגע/ריחוף - עד שהלחיצה מסתיימת (~100-200ms) הדף כבר בדרך
    origAdd.call(document, 'pointerdown', function (e) {
        var a = navLink(e.target);
        if (a) prefetch(a.href);
    }, { capture: true, passive: true });

    origAdd.call(document, 'click', function (e) {
        if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        var a = navLink(e.target);
        if (!a) return;
        e.preventDefault();
        // משוב מיידי: הפריט שנלחץ מסומן כפעיל עוד לפני שהדף הגיע
        var bar = a.closest('.bottom-nav, .sidebar');
        if (bar) {
            bar.querySelectorAll('.active').forEach(function (el) { el.classList.remove('active'); });
            a.classList.add('active');
        }
        navigate(a.href, true);
    });

    // חזרה/קדימה. לא טוענים מחדש: כשרק העוגן (#) השתנה, וכשעמוד השיחות מוצג והיעד הוא גם בתוכו - הוא מנהל
    // בעצמו את המעבר בין הרשימה לשיחה פתוחה
    origAdd.call(window, 'popstate', function () {
        var target = location.pathname + location.search;
        if (target === shownUrl) return;
        if (document.getElementById('chat-app') && location.pathname.indexOf('/bot-conversations') === 0) return;
        navigate(target, false);
    });

    if (!history.state) {
        try { history.replaceState({ softnav: true }, ''); } catch (e) { /* ignore */ }
    }
})();
