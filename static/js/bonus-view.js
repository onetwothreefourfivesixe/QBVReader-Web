// Draws a bonus in the question box: one block per part, separated by a
// line, each filled in as it is read and given its answer once the part is
// over. The server's snapshot is the source of truth; this only renders it.
//
// The part being read is filled word by word by a SyncedText (tossup.js)
// pointed at that part's text element, the same way a tossup is.

export class BonusView {
    /**
     * @param {HTMLElement} container - the question text box
     * @param {(part: number) => void} onToggle - mark my answer to a part right or wrong
     */
    constructor(container, onToggle) {
        this.container = container;
        this.onToggle = onToggle;
        // Says plainly that this is a bonus, not another tossup
        this.heading = document.createElement('div');
        this.heading.className = 'bonus-heading';
        this.root = document.createElement('div');
        this.root.className = 'bonus-parts';
        this.summary = document.createElement('div');
        this.summary.className = 'bonus-summary hidden';
        this.roundId = null;
        this.blocks = [];
    }

    /** Start drawing bonus `roundId`, clearing any other bonus first. */
    ensure(roundId) {
        if (this.roundId !== roundId) {
            this.roundId = roundId;
            this.blocks = [];
            this.root.replaceChildren();
            this.summary.classList.add('hidden');
        }
        this.attach();
    }

    /** Put the blocks back in the box after it was cleared for a new round. */
    attach() {
        if (this.heading.parentNode !== this.container) this.container.prepend(this.heading);
        if (this.root.parentNode !== this.container) this.container.append(this.root);
        if (this.summary.parentNode !== this.container) this.container.append(this.summary);
    }

    reset() {
        this.roundId = null;
        this.blocks = [];
        this.root.replaceChildren();
        this.heading.remove();
        this.root.remove();
        this.summary.remove();
    }

    /** The element the reading of part `i` is written into. */
    textElement(i) {
        return this.block(i).text;
    }

    block(i) {
        while (this.blocks.length <= i) {
            const n = this.blocks.length;
            const el = document.createElement('div');
            el.className = 'bonus-part';
            el.dataset.part = String(n);

            const value = document.createElement('span');
            value.className = 'bonus-part-value';

            const text = document.createElement('span');
            text.className = 'bonus-part-text';

            const answer = document.createElement('div');
            answer.className = 'bonus-part-answer hidden';

            const verdicts = document.createElement('div');
            verdicts.className = 'bonus-part-verdicts hidden';

            const toggle = document.createElement('button');
            toggle.type = 'button';
            toggle.className = 'bonus-toggle hidden';
            toggle.addEventListener('click', () => this.onToggle(n));

            el.append(value, text, answer, verdicts, toggle);
            this.root.append(el);
            this.blocks.push({ el, value, text, answer, verdicts, toggle, revealed: false });
        }
        return this.blocks[i];
    }

    /**
     * @param {object} bonus - snapshot.bonus
     * @param {object} ctx - { state, myId, players (by id), solo, showText, heading }
     */
    render(bonus, { state, myId, players, solo, showText, heading }) {
        this.ensure(bonus.id);
        this.heading.textContent = heading || 'Bonus';
        const over = state === 'revealed';
        bonus.parts.forEach((part, i) => {
            const b = this.block(i);
            b.el.hidden = !(i <= bonus.partIndex || part.revealed);
            b.el.classList.toggle('current', i === bonus.partIndex && !part.revealed);
            b.value.textContent = `[${part.value}]`;

            if (part.revealed && !b.revealed) {
                // The whole part, in case the text was off or the alignment failed
                b.text.textContent = part.text || '';
                b.revealed = true;
            }
            b.text.hidden = !part.revealed && !showText;

            b.answer.classList.toggle('hidden', !part.revealed);
            if (part.revealed) {
                // Answer lines carry the packet's own <b>/<u> markup
                b.answer.innerHTML = `<strong>ANSWER:</strong> ${part.answer || ''}`;
            }

            const results = part.results || {};
            b.verdicts.classList.toggle('hidden', !part.revealed);
            if (part.revealed) b.verdicts.replaceChildren(...this.verdictNodes(results, { myId, players, solo }));

            const mine = part.revealed ? results[myId] : null;
            b.toggle.classList.toggle('hidden', !mine);
            if (mine) {
                b.toggle.textContent = mine.correct ? 'Mark as incorrect' : 'Mark as correct';
                b.toggle.classList.toggle('correct', mine.correct);
                b.toggle.classList.toggle('incorrect', !mine.correct);
            }
        });

        this.summary.classList.toggle('hidden', !over);
        if (over) this.summary.textContent = this.summaryText(bonus, { myId, players, solo });
    }

    verdictNodes(results, { myId, players, solo }) {
        const ids = Object.keys(results);
        if (!ids.length) {
            const none = document.createElement('span');
            none.className = 'bonus-verdict none';
            none.textContent = solo ? 'No answer' : 'Nobody answered';
            return [none];
        }
        // Mine first, then everyone else in join order
        ids.sort((a, b) => (a === myId ? -1 : b === myId ? 1 : 0));
        return ids.map(id => {
            const r = results[id];
            const span = document.createElement('span');
            span.className = `bonus-verdict ${r.correct ? 'correct' : 'incorrect'}`;
            const who = id === myId ? 'You' : (players[id]?.name || 'Someone');
            const given = r.given ? `“${r.given}”` : 'no answer';
            // A prompt along the way is part of how the answer was reached
            const path = r.prompted ? `“${r.prompted}” (prompted) → ${given}` : given;
            span.textContent = `${who}: ${path} ${r.correct ? `✓ +${r.points}` : '✗'}`;
            return span;
        });
    }

    summaryText(bonus, { myId, players, solo }) {
        const total = bonus.totalValue;
        if (solo) return `You scored ${bonus.points[myId] || 0} of ${total}.`;
        const line = Object.entries(bonus.points)
            .filter(([id]) => players[id])
            .sort((a, b) => b[1] - a[1])
            .map(([id, pts]) => `${id === myId ? 'You' : players[id].name} ${pts}`)
            .join(' · ');
        return `Bonus of ${total}: ${line}`;
    }
}
