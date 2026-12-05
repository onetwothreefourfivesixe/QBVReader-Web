// Phone layout for the reader page.
//
// Below 768px the settings panels and the history lists leave their columns
// and live in bottom sheets (Bootstrap offcanvas) opened from a row of chips
// above the question. They are the same DOM nodes wherever they sit, so the
// rest of room.js keeps finding its inputs; on a wide screen they go back to
// where the template put them.
//
// Also here, because they only matter on a phone: keeping the fixed bars
// above the on-screen keyboard, keeping the text being read above the bar,
// the Select all / Clear and speed-stepper buttons in the sheets, and the
// text-size preference.

const MOBILE_QUERY = '(max-width: 768px)';
const TEXT_SCALE_KEY = 'qbv-text-scale';
const TEXT_SCALES = [0.85, 1, 1.15, 1.3, 1.5];
// A reader who just scrolled by hand is left alone for this long
const USER_SCROLL_GRACE_MS = 2500;

export class MobileLayout {
    constructor() {
        this.query = window.matchMedia(MOBILE_QUERY);
        this.lastUserScroll = 0;
        this.textScaleIndex = TEXT_SCALES.indexOf(1);

        // Every panel that changes home, with where it came from
        const slot = (name) => document.querySelector(`[data-slot="${name}"]`);
        const groupOf = (id) => document.getElementById(id)?.closest('.input-group');
        const pairs = [
            [document.querySelector('.game-settings .settings-group'), slot('game')],
            [groupOf('difficulty-content'), slot('difficulty')],
            [groupOf('subjects-content'), slot('subjects')],
            ...Array.from(document.querySelectorAll('.tossup-area > .tossup-history')).map(n => [n, slot('history')]),
        ];
        this.placements = pairs
            .filter(([node, target]) => node && target)
            .map(([node, target]) => ({ node, target, parent: node.parentNode, next: node.nextSibling }));

        this.query.addEventListener('change', () => this.apply());
        this.apply();

        this.wireSheetButtons();
        this.wireTextSize();
        this.wireKeyboardOffset();

        const touched = () => { this.lastUserScroll = Date.now(); };
        window.addEventListener('touchmove', touched, { passive: true });
        window.addEventListener('wheel', touched, { passive: true });

        // The chip row scrolls sideways on narrow phones; a fade on its
        // right edge shows that while there is more to the right
        const row = document.querySelector('.mobile-chips');
        if (row) {
            this.syncChipRow = () => {
                const overflow = row.scrollWidth > row.clientWidth + 1;
                row.classList.toggle('chips-overflow', overflow);
                row.classList.toggle('chips-at-end', overflow && row.scrollLeft + row.clientWidth >= row.scrollWidth - 1);
            };
            row.addEventListener('scroll', this.syncChipRow, { passive: true });
            window.addEventListener('resize', this.syncChipRow);
        }

        // Chip counts follow the history list and the filters
        const count = document.querySelector('.history-count');
        if (count) {
            new MutationObserver(() => this.refresh())
                .observe(count, { childList: true, characterData: true, subtree: true });
        }
        document.addEventListener('change', (event) => {
            if (event.target.matches?.('input[name="difficulty"], input[name="subject"], input[name="subcategory"]')) this.refresh();
        });
        this.refresh();
    }

    /** True while the phone layout is in effect. */
    get active() {
        return this.query.matches;
    }

    apply() {
        if (this.active) {
            for (const p of this.placements) p.target.appendChild(p.node);
        } else {
            this.closeSheets();
            for (const p of this.placements) {
                // The recorded sibling is normally a text node, which never moves
                if (p.next && p.next.parentNode === p.parent) p.parent.insertBefore(p.node, p.next);
                else p.parent.appendChild(p.node);
            }
        }
        document.body.classList.toggle('sheets-active', this.active);
    }

    /** Redraw the chip counts from the DOM. Cheap; call after any state. */
    refresh() {
        const set = (name, text) => {
            for (const el of document.querySelectorAll(`[data-chip="${name}"]`)) {
                el.textContent = text;
                el.closest('.chip')?.classList.toggle('chip-empty', text === '0' && name !== 'history' && name !== 'players');
            }
        };
        const summary = (name) => {
            const boxes = Array.from(document.querySelectorAll(`input[name="${name}"]`));
            const on = boxes.filter(b => b.checked).length;
            return on && on === boxes.length ? 'All' : String(on);
        };
        set('difficulty', summary('difficulty'));
        // A category counts once whether it is played whole or narrowed to
        // some subcategories (subjects.js marks it .is-on either way)
        const nodes = Array.from(document.querySelectorAll('.subject-node'));
        const subjectsOn = nodes.filter(n => n.classList.contains('is-on')).length;
        const subjectsAll = nodes.length && nodes.every(n => n.querySelector('input[name="subject"]')?.checked);
        set('subjects', subjectsOn && subjectsAll ? 'All' : String(subjectsOn));
        set('history', document.querySelector('.history-count')?.textContent || '0');
        const players = document.getElementById('playerList');
        if (players) set('players', String(players.children.length));
        this.syncChipRow?.();
    }

    // Select all / Clear in the filter sheets and the −/+ beside the speed
    // slider. They change the inputs and fire the same events a tap would,
    // so room.js sends the settings as usual.
    wireSheetButtons() {
        document.addEventListener('click', (event) => {
            const select = event.target.closest?.('[data-select]');
            if (select) {
                // data-select may name several inputs, e.g. "subject,subcategory"
                const names = select.dataset.select.split(',').map(n => `input[name="${n.trim()}"]`);
                const boxes = Array.from(document.querySelectorAll(names.join(', ')));
                if (!boxes.length || boxes[0].disabled) return;
                const on = select.dataset.selectValue === 'all';
                boxes.forEach(box => { box.checked = on; });
                boxes[boxes.length - 1].dispatchEvent(new Event('change', { bubbles: true }));
                return;
            }
            const step = event.target.closest?.('[data-speed-step]');
            if (step) {
                const slider = document.getElementById('reading-speed');
                if (!slider || slider.disabled) return;
                if (Number(step.dataset.speedStep) > 0) slider.stepUp(); else slider.stepDown();
                slider.dispatchEvent(new Event('input', { bubbles: true }));
                slider.dispatchEvent(new Event('change', { bubbles: true }));
            }
        });
    }

    // ------------------------------------------------------------------
    // Text size: a multiplier on the phone font size, kept in the browser
    // ------------------------------------------------------------------
    wireTextSize() {
        try {
            const index = TEXT_SCALES.indexOf(Number(localStorage.getItem(TEXT_SCALE_KEY)));
            if (index >= 0) this.textScaleIndex = index;
        } catch (e) { /* no storage */ }
        this.applyTextScale();

        document.addEventListener('click', (event) => {
            const button = event.target.closest?.('[data-text-step]');
            if (!button) return;
            const next = this.textScaleIndex + Number(button.dataset.textStep);
            this.textScaleIndex = Math.min(TEXT_SCALES.length - 1, Math.max(0, next));
            this.applyTextScale();
            try { localStorage.setItem(TEXT_SCALE_KEY, String(TEXT_SCALES[this.textScaleIndex])); } catch (e) { /* no storage */ }
        });
    }

    applyTextScale() {
        const scale = TEXT_SCALES[this.textScaleIndex];
        document.documentElement.style.setProperty('--qbv-text-scale', String(scale));
        const value = document.getElementById('text-size-value');
        if (value) value.textContent = `${Math.round(scale * 100)}%`;
        for (const button of document.querySelectorAll('[data-text-step]')) {
            const direction = Number(button.dataset.textStep);
            button.disabled = (direction < 0 && this.textScaleIndex === 0)
                || (direction > 0 && this.textScaleIndex === TEXT_SCALES.length - 1);
        }
    }

    // ------------------------------------------------------------------
    // The on-screen keyboard. Where the browser shrinks the layout viewport
    // (Android, with interactive-widget=resizes-content) the fixed bars
    // follow by themselves. iOS keeps the layout viewport and shrinks only
    // the visual one, so the difference is pushed into --qbv-kb and the bars
    // sit that much higher.
    // ------------------------------------------------------------------
    wireKeyboardOffset() {
        const viewport = window.visualViewport;
        if (!viewport) return;
        const update = () => {
            let offset = 0;
            // Pinch zoom shrinks the visual viewport too; leave the bars alone then
            if (this.active && viewport.scale === 1) {
                offset = Math.max(0, Math.round(window.innerHeight - viewport.height - viewport.offsetTop));
            }
            document.documentElement.style.setProperty('--qbv-kb', `${offset}px`);
        };
        viewport.addEventListener('resize', update);
        viewport.addEventListener('scroll', update);
        update();
    }

    // ------------------------------------------------------------------
    // Scrolling
    // ------------------------------------------------------------------

    /** Where the page stops being visible: the top of whichever bar is up. */
    visibleBottom() {
        let limit = window.innerHeight;
        for (const selector of ['.answer-input-container', '.tossup-controls']) {
            const el = document.querySelector(selector);
            if (!el) continue;
            const style = getComputedStyle(el);
            if (style.position !== 'fixed' || style.display === 'none') continue;
            limit = Math.min(limit, el.getBoundingClientRect().top);
        }
        return limit;
    }

    /**
     * Scroll just enough that the bottom of `el` clears the action bar.
     * Does nothing on wide screens, or for a moment after the reader
     * scrolled by hand.
     */
    follow(el) {
        if (!this.active || !el) return;
        if (Date.now() - this.lastUserScroll < USER_SCROLL_GRACE_MS) return;
        const bottom = el.getBoundingClientRect().bottom;
        const limit = this.visibleBottom() - 12;
        if (bottom > limit + 2) window.scrollBy(0, bottom - limit);
    }

    /** A tossup is starting: back to the top, with every sheet shut. */
    onTossupStart() {
        if (!this.active) return;
        this.closeSheets();
        window.scrollTo({ top: 0 });
        this.lastUserScroll = 0;
    }

    closeSheets() {
        const Offcanvas = window.bootstrap?.Offcanvas;
        if (!Offcanvas) return;
        for (const el of document.querySelectorAll('.app-sheet.show')) {
            Offcanvas.getInstance(el)?.hide();
        }
    }
}
