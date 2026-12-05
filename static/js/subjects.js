// The subject filter: categories, some of which open to show subcategories.
//
// The settings follow qbreader's meaning. `subjects` lists the chosen
// categories; `subcategories` lists the chosen parts of any category that is
// only partly chosen. A chosen category with none of its parts listed is
// played whole, and nothing chosen at all means every category.
//
// On screen a category's box is ticked when all its parts are, half-ticked
// when some are, and empty when none are. Its parts' boxes are the truth:
// reading the settings looks only at them, for categories that have parts.
//
// The tree listens for `change` in the capture phase on the document, so it
// has put both levels in step before any other listener (room.js sending the
// settings, mobile.js redrawing its chips) reads them.

export class SubjectTree {
    constructor(root = document) {
        this.nodes = Array.from(root.querySelectorAll('.subject-node')).map(node => ({
            node,
            category: node.querySelector('input[name="subject"]'),
            parts: Array.from(node.querySelectorAll('input[name="subcategory"]')),
            toggle: node.querySelector('.subject-expand'),
            list: node.querySelector('.subcategory-list'),
            count: node.querySelector('.subject-count'),
        })).filter(n => n.category);

        document.addEventListener('change', (event) => {
            const target = event.target;
            const owner = this.nodes.find(n => n.category === target || n.parts.includes(target));
            if (!owner) return;
            // Ticking or clearing a category does the same to all its parts
            if (target === owner.category) owner.parts.forEach(box => { box.checked = target.checked; });
            this.paint();
        }, true);

        for (const n of this.nodes) {
            n.toggle?.addEventListener('click', () => this.setOpen(n, n.list.hidden));
        }
        this.paint();
    }

    setOpen(n, open) {
        if (!n.list || !n.toggle) return;
        n.list.hidden = !open;
        n.toggle.setAttribute('aria-expanded', String(open));
        n.node.classList.toggle('is-open', open);
    }

    /** Redraw the category boxes and counts from the part boxes. */
    paint() {
        for (const n of this.nodes) {
            if (!n.parts.length) {
                n.node.classList.toggle('is-on', n.category.checked);
                continue;
            }
            const on = n.parts.filter(box => box.checked).length;
            n.category.checked = on === n.parts.length;
            n.category.indeterminate = on > 0 && on < n.parts.length;
            n.node.classList.toggle('is-on', on > 0);
            n.node.classList.toggle('is-partial', n.category.indeterminate);
            if (n.count) n.count.textContent = `${on}/${n.parts.length}`;
        }
    }

    /** {subjects, subcategories} for the room settings. */
    read() {
        const subjects = [];
        const subcategories = [];
        for (const n of this.nodes) {
            if (!n.parts.length) {
                if (n.category.checked) subjects.push(n.category.value);
                continue;
            }
            const on = n.parts.filter(box => box.checked);
            if (!on.length) continue;
            subjects.push(n.category.value);
            if (on.length < n.parts.length) subcategories.push(...on.map(box => box.value));
        }
        return { subjects, subcategories };
    }

    /** Show the room's settings. */
    apply(subjects = [], subcategories = []) {
        for (const n of this.nodes) {
            const chosen = subjects.includes(n.category.value);
            if (!n.parts.length) {
                n.category.checked = chosen;
                continue;
            }
            const narrowed = n.parts.some(box => subcategories.includes(box.value));
            for (const box of n.parts) {
                box.checked = chosen && (!narrowed || subcategories.includes(box.value));
            }
        }
        this.paint();
    }

    setDisabled(disabled) {
        for (const n of this.nodes) {
            n.category.disabled = disabled;
            n.parts.forEach(box => { box.disabled = disabled; });
        }
    }

    /** The chip's text: "All" when everything is chosen, else how many categories are. */
    summary() {
        const on = this.nodes.filter(n => n.node.classList.contains('is-on')).length;
        const full = this.nodes.every(n => n.category.checked);
        return on && full ? 'All' : String(on);
    }
}
