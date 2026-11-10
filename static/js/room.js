// Room client, used for both multiplayer rooms and single player.
//
// This file is a renderer. The server owns the game: it decides who buzzed
// first, runs the timers, keeps score, and tells every browser where in the
// audio it should be. Everything here either draws the latest snapshot the
// server sent or forwards a player's intention (buzz, answer, next) to it.
//
// Single player is a "solo" room: the same page with one player who is
// always the host, no room code or player list, and scores that are also
// saved to the session cookie so they survive the in-memory room.

import { Tossup } from './tossup.js';
import { TossupHistory } from './history.js';
import { VoiceRecorder } from './recorder.js';
import { MobileLayout } from './mobile.js';

const NAME_KEY = 'qbv-player-name';
const SHOW_TEXT_KEY = 'qbv-show-text';
const VOICE_KEY = 'qbv-voice-answer';
// A take ends this long before the answer deadline so the upload beats the
// server's timeout; and this long at most when the deadline is unknown.
const VOICE_DEADLINE_MARGIN_MS = 600;
const VOICE_FALLBACK_MS = 9000;
const CLOCK_SAMPLES = 4;
const SEEK_TOLERANCE = 0.35; // seconds of drift before we nudge the audio

document.addEventListener('DOMContentLoaded', () => {
    const roomCode = document.body.dataset.roomCode;
    const solo = document.body.dataset.solo === '1';
    // The server has a speech service and this browser can record
    const voiceAvailable = document.body.dataset.voice === '1' && VoiceRecorder.supported;

    // ------------------------------------------------------------------
    // Elements (some exist only in one of the two modes)
    // ------------------------------------------------------------------
    const $ = (id) => document.getElementById(id);

    const audio = $('audio');
    const nextButton = $('nextTossup');
    const pauseButton = $('pauseButton');
    const buzzButton = $('buzzButton');
    const tossupNumber = $('tossupNumber');
    const progressBar = document.querySelector('.progress-bar');
    const statusBanner = $('statusBanner');
    const enableAudioButton = $('enableAudio');

    const tossupMetadata = document.querySelector('.tossup-metadata');
    const setNameElement = document.querySelector('.set-name');
    const textDisplay = document.querySelector('.text-display');
    const tossupTextElement = document.querySelector('.tossup-text');
    const answerDisplay = document.querySelector('.answer-display');
    const answerElement = $('answer');
    const toggleCorrectButton = $('toggleCorrect');

    const answerInputContainer = document.querySelector('.answer-input-container');
    const answerInput = $('answerInput');
    const submitAnswer = $('submitAnswer');
    const voiceButton = $('voiceButton');
    const voiceLabel = voiceButton.querySelector('.voice-label');

    const timerDisplay = document.querySelector('.timer-display');
    const buzzTimer = document.querySelector('.buzz-timer');
    const buzzTimerValue = buzzTimer.querySelector('.timer-value');
    const answerTimer = document.querySelector('.answer-timer');
    const answerTimerValue = answerTimer.querySelector('.timer-value');

    const playerList = $('playerList');
    const connStatus = $('connStatus');
    const copyLinkButton = $('copyLink');
    const hostNote = $('hostNote');

    const showTextToggle = $('show-text-toggle');
    const voiceToggle = $('voice-answer-toggle');
    const voiceItem = $('voice-answer-item');
    const allowRebuzzToggle = $('allow-rebuzz-toggle');
    const resetScoresButton = $('resetScores');
    const readingSpeedSlider = $('reading-speed');
    const readingSpeedValue = $('reading-speed-value');
    const hostOnlyInputs = Array.from(document.querySelectorAll('.host-only'));

    const scoreElements = solo ? {
        powers: $('powerScore'), tens: $('tenScore'), negs: $('negScore'), total: $('totalScore'),
    } : null;

    const resultsFeed = $('resultsFeed');
    const resultsEmpty = $('resultsEmpty');

    const nameOverlay = $('nameOverlay');
    const nameForm = $('nameForm');
    const nameInput = $('nameInput');

    const notification = document.querySelector('.notification');
    const notificationMessage = document.querySelector('.notification-message');

    // Previous tossups, with their audio, for replaying. Each multiplayer
    // room keeps its own list; solo play keeps the list it always had.
    const tossupHistory = new TossupHistory({
        list: document.querySelector('.history-list'),
        count: document.querySelector('.history-count'),
        empty: document.querySelector('.history-empty'),
        clearButton: $('clearHistory'),
        storageKey: solo ? undefined : `qbv-tossup-history:${roomCode}`,
    });

    // Phones: panels in bottom sheets, bars above the keyboard, and the
    // text kept in view as it is read. Inert on a wide screen.
    const mobileLayout = new MobileLayout();

    // ------------------------------------------------------------------
    // Client state (all of it mirrors the server)
    // ------------------------------------------------------------------
    let socket = null;
    let myId = null;
    let playerName = null;
    let snapshot = null;
    let tossup = null;           // Tossup instance, used only for text sync
    let currentDuration = null;  // null when the server could not align the audio
    let clockOffset = 0;         // serverTime(ms) - Date.now()
    let clockSamples = [];
    let reconnectDelay = 1000;
    let pendingPlay = null;      // timeout handle for a scheduled start
    let timerTick = null;
    let notificationTimeout = null;
    let saveTimeout = null;

    // Voice answers: null when idle, else 'starting' (mic opening),
    // 'recording', or 'uploading' (sent, waiting for the transcript)
    const recorder = new VoiceRecorder();
    let voiceState = null;
    let lastAnswerSpoken = false;

    // What this browser knows about the tossup being read, for the history
    let live = null;             // { id, setName, audioPath, myAnswer, myResult }
    const recordedIds = new Set(tossupHistory.entries.map(e => e.id));

    const playersById = () => Object.fromEntries((snapshot?.players || []).map(p => [p.id, p]));
    const isHost = () => snapshot && snapshot.hostId === myId;
    const me = () => playersById()[myId];
    const serverNow = () => Date.now() + clockOffset;
    const isMyTurn = () => !!snapshot && snapshot.state === 'buzzed' && snapshot.buzzerId === myId;
    const voiceOn = () => voiceAvailable && voiceToggle.checked;

    // ------------------------------------------------------------------
    // Personal preference: whether the text follows the audio
    // ------------------------------------------------------------------
    try {
        const stored = localStorage.getItem(SHOW_TEXT_KEY);
        if (stored !== null) showTextToggle.checked = stored === 'true';
    } catch (e) { /* no storage */ }

    // Personal preference: answer by speaking rather than typing
    voiceItem.hidden = !voiceAvailable;
    if (voiceAvailable) {
        try { voiceToggle.checked = localStorage.getItem(VOICE_KEY) === 'true'; } catch (e) { /* no storage */ }
    }

    // ------------------------------------------------------------------
    // Name, then connect
    // ------------------------------------------------------------------
    if (solo) {
        playerName = 'You';
        connect();
    } else {
        try { playerName = localStorage.getItem(NAME_KEY); } catch (e) { /* no storage */ }
        if (playerName) {
            connect();
        } else {
            nameOverlay.hidden = false;
            nameInput.focus();
        }
        nameForm.addEventListener('submit', (event) => {
            event.preventDefault();
            const name = nameInput.value.trim();
            if (!name) return;
            playerName = name;
            try { localStorage.setItem(NAME_KEY, name); } catch (e) { /* no storage */ }
            nameOverlay.hidden = true;
            connect();
        });
    }

    function connect() {
        const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
        socket = new WebSocket(`${scheme}://${location.host}/ws/${roomCode}`);
        setConnStatus('Connecting…', true);

        socket.addEventListener('open', () => {
            reconnectDelay = 1000;
            clockSamples = [];
            sampleClock();
        });

        socket.addEventListener('message', (event) => {
            let msg;
            try { msg = JSON.parse(event.data); } catch (e) { return; }
            handleMessage(msg.type, msg.data || {});
        });

        socket.addEventListener('close', (event) => {
            if (event.code === 4404) {
                setConnStatus('Room closed', true);
                if (solo) {
                    // The solo room was swept while this tab sat idle; a fresh
                    // one is seeded from the saved scores
                    showNotification('Session expired, starting a new one.', 4000);
                    setTimeout(() => window.location.reload(), 1500);
                } else {
                    showNotification('This room no longer exists.', 6000);
                    setTimeout(() => { window.location.href = `/multiplayer?missing=${roomCode}`; }, 2000);
                }
                return;
            }
            setConnStatus('Reconnecting…', true);
            if (solo) showNotification('Connection lost, reconnecting…', reconnectDelay);
            setTimeout(connect, reconnectDelay);
            reconnectDelay = Math.min(reconnectDelay * 2, 15000);
        });
    }

    function send(type, extra = {}) {
        if (socket && socket.readyState === WebSocket.OPEN) {
            socket.send(JSON.stringify({ type, ...extra }));
        }
    }

    // Measure the clock offset a few times and keep the sample with the
    // smallest round trip, which is the least distorted by network delay.
    function sampleClock() {
        send('clock', { t0: Date.now() });
    }

    function handleClock(data) {
        const now = Date.now();
        const rtt = now - data.t0;
        clockSamples.push({ rtt, offset: data.server - (data.t0 + rtt / 2) });
        if (clockSamples.length < CLOCK_SAMPLES) {
            sampleClock();
            return;
        }
        clockSamples.sort((a, b) => a.rtt - b.rtt);
        clockOffset = clockSamples[0].offset;
        send('join', { name: playerName });
        setConnStatus('Connected');
    }

    // ------------------------------------------------------------------
    // Messages from the server
    // ------------------------------------------------------------------
    function handleMessage(type, data) {
        switch (type) {
            case 'clock': handleClock(data); break;
            case 'welcome': myId = data.playerId; break;
            case 'state': applyState(data); break;
            case 'audio': loadAudio(data); break;
            case 'reveal': showReveal(data); break;
            case 'result': showResult(data); break;
            case 'error': showNotification(data.message || 'Something went wrong.'); break;
            default: break;
        }
    }

    function applyState(s) {
        const previous = snapshot;
        snapshot = s;

        renderPlayers();
        renderSettings();
        renderControls(previous);
        renderTimer();
        syncPlayback();
        if (solo) scheduleSave();

        mobileLayout.refresh();
        if (s.state === 'playTossup' && (!previous || previous.state !== 'playTossup')) {
            mobileLayout.onTossupStart();
        }
    }

    // ------------------------------------------------------------------
    // Rendering
    // ------------------------------------------------------------------
    function renderPlayers() {
        const mine = me();
        if (scoreElements) {
            scoreElements.powers.textContent = mine ? mine.powers : 0;
            scoreElements.tens.textContent = mine ? mine.tens : 0;
            scoreElements.negs.textContent = mine ? mine.negs : 0;
            scoreElements.total.textContent = mine ? mine.total : 0;
        }
        if (!playerList) return;

        playerList.innerHTML = '';
        for (const p of snapshot.players) {
            const li = document.createElement('li');
            li.className = 'player-row';
            if (p.id === myId) li.classList.add('me');
            if (p.id === snapshot.buzzerId) li.classList.add('buzzing');
            if (!p.connected) li.classList.add('offline');
            if (p.lockedOut) li.classList.add('locked');

            const name = document.createElement('span');
            name.className = 'player-name';
            name.textContent = p.name + (p.id === myId ? ' (you)' : '');

            const total = document.createElement('span');
            total.className = 'player-total';
            total.textContent = p.total;

            const tags = document.createElement('span');
            tags.className = 'player-tags';
            if (p.id === snapshot.hostId) tags.appendChild(tag('Host', 'host'));
            if (p.id === snapshot.buzzerId) tags.appendChild(tag('Buzzed', 'buzz'));
            if (p.lockedOut && p.id !== snapshot.buzzerId) tags.appendChild(tag('Locked out'));
            if (!p.connected) tags.appendChild(tag('Offline'));

            const breakdown = document.createElement('span');
            breakdown.className = 'player-breakdown';
            breakdown.textContent = `${p.powers} P · ${p.tens} T · ${p.negs} N`;

            li.append(name, total, tags, breakdown);
            playerList.appendChild(li);
        }
    }

    function tag(label, kind) {
        const el = document.createElement('span');
        el.className = 'player-tag' + (kind ? ` ${kind}` : '');
        el.textContent = label;
        return el;
    }

    function renderSettings() {
        const host = isHost();
        if (hostNote) hostNote.hidden = host;
        for (const input of hostOnlyInputs) input.disabled = !host;

        const st = snapshot.settings;
        // Do not fight the host's own edits while they are mid-drag
        if (document.activeElement !== readingSpeedSlider) {
            readingSpeedSlider.value = st.readingSpeed;
            readingSpeedValue.textContent = `${formatSpeed(st.readingSpeed)}x`;
        }
        allowRebuzzToggle.checked = !!st.allowRebuzz;
        for (const box of document.querySelectorAll('input[name="difficulty"]')) {
            box.checked = st.difficulties.includes(box.value);
        }
        for (const box of document.querySelectorAll('input[name="subject"]')) {
            box.checked = st.subjects.includes(box.value);
        }
    }

    function formatSpeed(value) {
        const n = Number(value);
        return Number.isInteger(n * 10) ? n.toFixed(1) : n.toFixed(2);
    }

    function renderControls(previous) {
        const s = snapshot;
        const host = isHost();
        const mine = me();
        const playing = s.playback && s.playback.playing;

        nextButton.disabled = !host || s.state === 'generating';
        nextButton.textContent = (!solo && s.state === 'init') ? 'Start' : 'Next';

        pauseButton.disabled = !host || s.state !== 'playTossup';
        pauseButton.textContent = (s.state === 'playTossup' && !playing) ? 'Resume' : 'Pause';

        const canBuzz = (s.state === 'playTossup' && playing) || s.state === 'grace';
        buzzButton.disabled = !canBuzz || !mine || mine.lockedOut;

        if (tossupNumber) tossupNumber.textContent = s.tossup ? `Tossup ${s.tossup.number}` : '';

        // Answer box: only for whoever holds the buzz. While their recording
        // is being transcribed the box stays but takes no input.
        const myTurn = s.state === 'buzzed' && s.buzzerId === myId;
        const answering = myTurn && !s.answerPending && voiceState !== 'uploading';
        answerInputContainer.classList.toggle('hidden', !myTurn);
        answerInputContainer.classList.toggle('visible', myTurn);
        answerInput.disabled = !answering;
        submitAnswer.disabled = !answering;
        const freshTurn = myTurn && !(previous && previous.state === 'buzzed' && previous.buzzerId === myId);
        if (freshTurn) {
            answerInput.value = '';
            answerInput.focus();
            if (voiceOn()) startVoiceAnswer(s);
        }
        if (!myTurn) cancelVoice();
        renderVoice();

        // Status banner
        const buzzer = playersById()[s.buzzerId];
        let banner = '';
        if (s.state === 'init') {
            banner = solo ? '' : (host ? 'Press Start when everyone is in.' : 'Waiting for the host to start.');
        } else if (s.state === 'generating') {
            banner = 'Generating tossup…';
        } else if (s.state === 'playTossup' && !playing) {
            banner = solo ? 'Paused.' : 'Paused by the host.';
        } else if (s.state === 'grace') {
            banner = 'Question over. Buzz now if you know it.';
        } else if (s.state === 'buzzed') {
            if (!myTurn) banner = `${buzzer ? buzzer.name : 'Someone'} buzzed and is answering…`;
            else if (s.answerPending) banner = 'Transcribing your answer…';
            else banner = voiceOn() ? 'You buzzed. Say your answer, or type it.' : 'You buzzed. Type your answer.';
        }
        statusBanner.textContent = banner;
        statusBanner.classList.toggle('hidden', !banner);
        statusBanner.classList.toggle('buzzed', s.state === 'buzzed');

        // A new tossup clears the previous one's text and answer
        if (s.tossup && (!previous || !previous.tossup || previous.tossup.id !== s.tossup.id)) {
            tossupTextElement.textContent = '';
            answerDisplay.classList.add('hidden');
            setNameElement.textContent = s.tossup.setName || '';
            tossupMetadata.classList.toggle('hidden', !s.tossup.setName);
            progressBar.style.width = '0%';
        }
        if (!s.tossup) {
            tossupMetadata.classList.add('hidden');
            answerDisplay.classList.add('hidden');
            tossupTextElement.textContent = '';
        }

        textDisplay.classList.toggle('hidden', !showTextToggle.checked && s.state !== 'revealed');

        // Once the answer is showing, whoever answered may overrule the checker
        // A voided answer (an earlier buzz was overturned to correct) cannot be changed
        const judged = s.state === 'revealed' && s.tossup && s.tossup.results
            ? s.tossup.results[myId] : null;
        const myResult = judged && !judged.voided ? judged : null;
        toggleCorrectButton.classList.toggle('hidden', !myResult);
        if (myResult) {
            toggleCorrectButton.classList.toggle('correct', myResult.correct);
            toggleCorrectButton.classList.toggle('incorrect', !myResult.correct);
            toggleCorrectButton.textContent = myResult.correct ? 'Mark as Incorrect' : 'Mark as Correct';
        }
    }

    function renderTimer() {
        if (timerTick) {
            clearInterval(timerTick);
            timerTick = null;
        }
        const t = snapshot.timer;
        if (!t || !t.kind) {
            timerDisplay.classList.add('hidden');
            timerDisplay.classList.remove('active');
            buzzTimer.classList.add('hidden');
            answerTimer.classList.add('hidden');
            return;
        }
        const valueEl = t.kind === 'grace' ? buzzTimerValue : answerTimerValue;
        timerDisplay.classList.remove('hidden');
        timerDisplay.classList.add('active');
        buzzTimer.classList.toggle('hidden', t.kind !== 'grace');
        answerTimer.classList.toggle('hidden', t.kind !== 'answer');

        const update = () => {
            const remaining = t.deadline
                ? (t.deadline * 1000 - serverNow()) / 1000
                : t.remaining;
            valueEl.textContent = Math.max(0, Math.ceil(remaining));
        };
        update();
        timerTick = setInterval(update, 200);
    }

    // ------------------------------------------------------------------
    // Audio
    // ------------------------------------------------------------------
    function loadAudio(data) {
        // Moving on before the previous tossup was revealed means it was
        // skipped; it still goes in the history so it can be replayed
        if (live && live.id !== data.id) recordHistory('skipped');
        if (!live || live.id !== data.id) {
            live = { id: data.id, setName: data.setName, audioPath: data.audioPath, myAnswer: '', myResult: null };
        }

        // Older tossups the server just aged out can no longer be replayed
        tossupHistory.expire(data.expiredTossupIds);

        currentDuration = data.duration;
        tossup = new Tossup([], [], 1);
        tossup.id = data.id;
        tossup.syncMap = data.syncMap;
        tossup.powerMarkPos = data.powerMarkPos;
        tossup.processTextCues();

        if (audio.getAttribute('src') !== data.audioPath) {
            audio.pause();
            audio.src = data.audioPath;
            audio.load();
        }
        syncPlayback();
    }

    // Put the local <audio> where the server says everyone should be. Called
    // after every state message, so pause, resume, and start are all just
    // "match the snapshot".
    function syncPlayback() {
        if (!snapshot) return;
        const pb = snapshot.playback;
        if (pendingPlay) {
            clearTimeout(pendingPlay);
            pendingPlay = null;
        }
        if (!pb || !audio.getAttribute('src')) {
            if (!audio.paused) audio.pause();
            return;
        }

        const elapsed = (serverNow() / 1000) - snapshot.serverTime;
        const target = pb.playing ? pb.position + elapsed : pb.position;

        if (!pb.playing) {
            if (!audio.paused) audio.pause();
            seekTo(Math.max(0, target));
            return;
        }

        if (target < 0) {
            // The server scheduled the start slightly in the future so that
            // every browser could preload; wait for that moment.
            if (!audio.paused) audio.pause();
            seekTo(0);
            pendingPlay = setTimeout(() => {
                pendingPlay = null;
                playAudio();
            }, -target * 1000);
            return;
        }

        seekTo(target);
        playAudio();
    }

    function seekTo(position) {
        if (Math.abs(audio.currentTime - position) > SEEK_TOLERANCE) {
            try { audio.currentTime = position; } catch (e) { /* not loaded yet */ }
        }
    }

    function playAudio() {
        const attempt = audio.play();
        if (attempt && attempt.catch) {
            attempt.then(() => {
                enableAudioButton.hidden = true;
            }).catch(() => {
                // Autoplay blocked: the browser wants a click first
                enableAudioButton.hidden = false;
            });
        }
    }

    enableAudioButton.addEventListener('click', () => {
        enableAudioButton.hidden = true;
        syncPlayback();
    });

    audio.addEventListener('play', () => {
        if (tossup && showTextToggle.checked) {
            tossup.startTextSync(tossupTextElement, audio);
        }
    });

    audio.addEventListener('timeupdate', () => {
        if (audio.duration) {
            progressBar.style.width = `${(audio.currentTime / audio.duration) * 100}%`;
        }
        // On a phone the latest words must stay above the action bar
        if (!audio.paused && showTextToggle.checked) mobileLayout.follow(tossupTextElement);
    });

    audio.addEventListener('ended', () => {
        // With no alignment the server cannot know the audio length, so the
        // host's browser reports the end
        if (isHost() && currentDuration == null) send('ended');
    });

    // ------------------------------------------------------------------
    // Reveal, results, and the history of tossups read
    // ------------------------------------------------------------------
    function showReveal(data) {
        if (tossup) tossup.stopTextSync(audio);
        textDisplay.classList.remove('hidden');
        tossupTextElement.textContent = data.text || '';
        answerElement.innerHTML = data.answer || '';
        answerDisplay.classList.remove('hidden');
        if (data.setName) {
            setNameElement.textContent = data.setName;
            tossupMetadata.classList.remove('hidden');
        }
        requestAnimationFrame(() => mobileLayout.follow(answerDisplay));

        // A reconnecting client is sent the reveal again; only record it once
        if (live && live.id === data.tossupId) {
            live.question = data.text;
            live.answer = data.answer;
            recordHistory();
        }

        // A tossup nobody got is still worth a line in the feed
        if (resultsFeed && !data.buzzPosition && data.buzzPosition !== 0) {
            addResultLine('dead', 'Nobody buzzed', `Answer: ${stripTags(data.answer)}`, '');
        }
    }

    /**
     * Add the tossup being read to the history. Safe to call more than once
     * for the same tossup: only the first call is recorded.
     * @param {string} [result] - overrides the result derived from my buzzes
     */
    function recordHistory(result) {
        if (!live || recordedIds.has(live.id)) return;
        recordedIds.add(live.id);
        tossupHistory.add({
            id: live.id,
            setName: live.setName,
            answer: live.answer || '',
            question: live.question || '',
            audioPath: live.audioPath,
            userAnswer: live.myAnswer,
            result: result || live.myResult || 'dead',
        });
    }

    function showResult(data) {
        if (data.override) {
            showOverride(data);
            return;
        }
        const who = playersById()[data.playerId];
        const name = who ? who.name : 'Someone';
        const given = data.given ? `“${data.given}”` : '(no answer)';
        let verdict;
        if (data.verdict === 'accept') verdict = data.power ? 'Power!' : 'Correct';
        else if (data.verdict === 'prompt') verdict = 'Prompt';
        else verdict = 'Incorrect';

        const points = data.points ? (data.points > 0 ? `+${data.points}` : `${data.points}`) : '';
        if (resultsFeed) addResultLine(data.verdict, name, `${given} — ${verdict}`, points);

        if (data.playerId === myId) {
            if (live) {
                live.myAnswer = data.given;
                if (data.verdict === 'accept') live.myResult = data.power ? 'power' : 'ten';
                else if (data.verdict === 'reject') live.myResult = 'neg';
            }
            let message = data.verdict === 'prompt' ? 'Prompt! Improve your answer.' : `${verdict} ${points}`.trim();
            const spoken = lastAnswerSpoken && !!data.given;
            if (spoken) message = `Heard ${given} — ${message}`;
            lastAnswerSpoken = false;
            showNotification(message, spoken ? 4500 : 3000);
        } else {
            showNotification(`${name}: ${verdict}`);
        }
    }

    // A player overruled the checker on their own answer after the reveal
    function showOverride(data) {
        const who = playersById()[data.playerId];
        const name = who ? who.name : 'Someone';
        const correct = data.verdict === 'accept';
        const verdict = correct ? (data.power ? 'Marked as power' : 'Marked as correct') : 'Marked as incorrect';
        const points = data.points ? (data.points > 0 ? `+${data.points}` : `${data.points}`) : '';
        if (resultsFeed) {
            addResultLine(data.verdict, name, `— ${verdict}`, points);
            // Later buzzes that this overturn cancelled, or brought back
            for (const [ids, text] of [[data.voided, 'answer voided'], [data.restored, 'answer restored']]) {
                for (const id of ids || []) {
                    const other = playersById()[id];
                    addResultLine('dead', other ? other.name : 'Someone', `— ${text}`, '');
                }
            }
        }
        if ((data.voided || []).includes(myId) && live) {
            tossupHistory.updateEntry(live.id, { result: 'dead' });
            showNotification(`${name}'s earlier answer was marked correct, so yours no longer counts.`, 4500);
        } else if ((data.restored || []).includes(myId) && live) {
            const r = snapshot?.tossup?.results?.[myId];
            if (r) tossupHistory.updateEntry(live.id, { result: r.correct ? (r.power ? 'power' : 'ten') : 'neg' });
        }

        if (data.playerId === myId) {
            const result = correct ? (data.power ? 'power' : 'ten') : 'neg';
            if (live) {
                live.myResult = result;
                tossupHistory.updateEntry(live.id, { result });
            }
            showNotification(`${verdict} ${points}`.trim());
        } else {
            showNotification(`${name}: ${verdict.toLowerCase()}`);
        }
    }

    function addResultLine(kind, who, text, points) {
        resultsEmpty.hidden = true;
        const li = document.createElement('li');
        li.className = kind;
        const whoEl = document.createElement('span');
        whoEl.className = 'who';
        whoEl.textContent = who + ' ';
        const pointsEl = document.createElement('span');
        pointsEl.className = 'points';
        pointsEl.textContent = points;
        li.append(whoEl, document.createTextNode(text), pointsEl);
        resultsFeed.prepend(li);
        while (resultsFeed.children.length > 30) resultsFeed.lastChild.remove();
    }

    function stripTags(html) {
        const el = document.createElement('div');
        el.innerHTML = html || '';
        return el.textContent;
    }

    // ------------------------------------------------------------------
    // Solo persistence: scores and settings outlive the in-memory room
    // ------------------------------------------------------------------
    function scheduleSave() {
        if (saveTimeout) clearTimeout(saveTimeout);
        saveTimeout = setTimeout(saveSettings, 500);
    }

    function saveSettings() {
        if (!solo || !snapshot) return;
        const mine = me();
        const body = {
            difficulties: snapshot.settings.difficulties,
            subjects: snapshot.settings.subjects,
            readingSpeed: snapshot.settings.readingSpeed,
            allowRebuzz: snapshot.settings.allowRebuzz,
            showText: showTextToggle.checked,
            voiceAnswer: voiceToggle.checked,
            powers: mine ? mine.powers : 0,
            tens: mine ? mine.tens : 0,
            negs: mine ? mine.negs : 0,
            total: mine ? mine.total : 0,
        };
        const blob = new Blob([JSON.stringify(body)], { type: 'application/json' });
        // keepalive lets the request finish even if the tab is closing
        fetch('/save-settings', { method: 'POST', body: blob, keepalive: true }).catch(() => { });
    }

    if (solo) window.addEventListener('pagehide', saveSettings);

    // ------------------------------------------------------------------
    // Player actions
    // ------------------------------------------------------------------
    nextButton.addEventListener('click', () => send('next'));
    buzzButton.addEventListener('click', () => {
        if (mobileLayout.active) {
            // iOS only raises the keyboard for a focus() made inside the tap
            // itself, so the answer box opens now rather than when the server
            // confirms the buzz. If someone else had it, the next state
            // message hides the box again.
            answerInputContainer.classList.remove('hidden');
            answerInput.disabled = false;
            answerInput.value = '';
            if (!voiceOn()) answerInput.focus({ preventScroll: true });
            if (navigator.vibrate) navigator.vibrate(30);
        }
        send('buzz');
    });
    pauseButton.addEventListener('click', () => {
        if (!snapshot || !snapshot.playback) return;
        send(snapshot.playback.playing ? 'pause' : 'resume');
    });
    toggleCorrectButton.addEventListener('click', () => send('toggle'));
    resetScoresButton.addEventListener('click', () => {
        const prompt = solo ? 'Reset your scores to zero?' : 'Reset everyone’s scores to zero?';
        if (confirm(prompt)) send('reset');
    });

    function submitCurrentAnswer() {
        if (answerInput.disabled) return;
        const typed = answerInput.value.trim();
        // Enter or Submit with nothing typed while the mic is open means
        // "I'm done talking"; anything typed wins over the recording.
        if (voiceState === 'recording' && !typed) {
            recorder.finish('manual');
            return;
        }
        if (voiceState === 'starting' || voiceState === 'recording') {
            recorder.cancel();
            voiceState = null;
            renderVoice();
        }
        lastAnswerSpoken = false;
        send('answer', { answer: typed });
        answerInput.disabled = true;
        submitAnswer.disabled = true;
    }
    submitAnswer.addEventListener('click', submitCurrentAnswer);
    answerInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') submitCurrentAnswer();
    });

    // ------------------------------------------------------------------
    // Voice answers. After a buzz the microphone opens and the take ends on
    // the Done button, on Enter with nothing typed, after a pause following
    // speech, or just before the answer deadline. The WAV goes to the server
    // over HTTP; the verdict comes back over the socket like any answer.
    // ------------------------------------------------------------------
    async function startVoiceAnswer(s) {
        const deadline = s.timer && s.timer.kind === 'answer' && s.timer.deadline ? s.timer.deadline * 1000 : null;
        const until = Date.now() + (deadline ? deadline - serverNow() : VOICE_FALLBACK_MS) - VOICE_DEADLINE_MARGIN_MS;
        voiceState = 'starting';
        renderVoice();
        try {
            await recorder.start({
                until,
                onStop: (blob) => sendVoiceAnswer(blob),
                onLevel: (rms) => voiceButton.style.setProperty('--level', Math.min(1, rms * 6).toFixed(2)),
            });
        } catch (e) {
            if (voiceState === 'starting') {
                voiceState = null;
                renderVoice();
                showNotification('Microphone unavailable. Type your answer.', 4000);
            }
            return;
        }
        // The turn may have ended, or been cancelled, while the mic was opening
        if (voiceState !== 'starting' || !isMyTurn()) {
            recorder.cancel();
            if (voiceState === 'starting') voiceState = null;
            renderVoice();
            return;
        }
        voiceState = 'recording';
        renderVoice();
    }

    async function sendVoiceAnswer(blob) {
        if (!isMyTurn()) {
            voiceState = null;
            renderVoice();
            return;
        }
        if (!blob) {
            voiceState = null;
            renderVoice();
            showNotification('Nothing was recorded. Type your answer.', 4000);
            return;
        }
        voiceState = 'uploading';
        lastAnswerSpoken = true;
        renderVoice();
        answerInput.disabled = true;
        submitAnswer.disabled = true;

        const form = new FormData();
        form.append('audio', blob, 'answer.wav');
        let body;
        try {
            const resp = await fetch(`/rooms/${roomCode}/voice-answer`, { method: 'POST', body: form });
            body = await resp.json();
        } catch (e) {
            body = { success: false, error: 'Could not send your recording. Type your answer.' };
        }
        voiceState = null;
        renderVoice();
        if (body.success) return;

        // The server put the answer timer back where it was; type instead
        lastAnswerSpoken = false;
        showNotification(body.error || 'Could not transcribe your answer. Type it instead.', 4000);
        if (isMyTurn() && !snapshot.answerPending) {
            answerInput.disabled = false;
            submitAnswer.disabled = false;
            answerInput.focus();
        }
    }

    function cancelVoice() {
        if (voiceState === 'starting' || voiceState === 'recording') recorder.cancel();
        if (voiceState !== null) {
            voiceState = null;
            renderVoice();
        }
    }

    function renderVoice() {
        const labels = { starting: 'Opening mic…', recording: 'Done', uploading: 'Transcribing…' };
        voiceButton.hidden = voiceState === null;
        voiceButton.disabled = voiceState !== 'recording';
        voiceButton.classList.toggle('recording', voiceState === 'recording');
        voiceLabel.textContent = labels[voiceState] || '';
        if (voiceState !== 'recording') voiceButton.style.removeProperty('--level');
        answerInput.placeholder = voiceState === 'recording' ? 'Listening… or type your answer' : 'Type your answer...';
    }

    voiceButton.addEventListener('click', () => {
        if (voiceState === 'recording') recorder.finish('manual');
    });

    voiceToggle.addEventListener('change', async () => {
        try { localStorage.setItem(VOICE_KEY, String(voiceToggle.checked)); } catch (e) { /* no storage */ }
        if (solo) scheduleSave();
        if (!voiceToggle.checked) {
            cancelVoice();
            return;
        }
        // Get the permission prompt out of the way now rather than mid-buzz
        try {
            await recorder.warmUp();
            showNotification('Voice answers on. After you buzz, say your answer.');
        } catch (e) {
            voiceToggle.checked = false;
            try { localStorage.setItem(VOICE_KEY, 'false'); } catch (e2) { /* no storage */ }
            showNotification('Microphone access was refused, so voice answers stay off.', 5000);
        }
    });

    window.addEventListener('pagehide', () => recorder.cancel());

    document.addEventListener('keydown', (e) => {
        if (isInputFocused()) return;
        const key = e.key.toLowerCase();
        if (key === 'n' && !nextButton.disabled) nextButton.click();
        else if (key === 'p' && !e.repeat && !pauseButton.disabled) pauseButton.click();
        else if (e.key === ' ') {
            e.preventDefault();
            if (!buzzButton.disabled) buzzButton.click();
        }
    });

    // Host settings go to the server, which echoes them to everyone
    function sendSettings() {
        if (!isHost()) return;
        send('settings', {
            settings: {
                difficulties: Array.from(document.querySelectorAll('input[name="difficulty"]:checked')).map(b => b.value),
                subjects: Array.from(document.querySelectorAll('input[name="subject"]:checked')).map(b => b.value),
                readingSpeed: parseFloat(readingSpeedSlider.value),
                allowRebuzz: allowRebuzzToggle.checked,
            }
        });
    }
    for (const input of hostOnlyInputs) {
        if (input.tagName === 'INPUT') input.addEventListener('change', sendSettings);
    }
    readingSpeedSlider.addEventListener('input', () => {
        readingSpeedValue.textContent = `${readingSpeedSlider.value}x`;
    });

    showTextToggle.addEventListener('change', () => {
        try { localStorage.setItem(SHOW_TEXT_KEY, String(showTextToggle.checked)); } catch (e) { /* no storage */ }
        const revealed = snapshot && snapshot.state === 'revealed';
        textDisplay.classList.toggle('hidden', !showTextToggle.checked && !revealed);
        if (showTextToggle.checked && tossup && !audio.paused) {
            tossup.startTextSync(tossupTextElement, audio);
        }
        if (solo) scheduleSave();
    });

    if (copyLinkButton) {
        copyLinkButton.addEventListener('click', async () => {
            const url = `${location.origin}/room/${roomCode}`;
            try {
                await navigator.clipboard.writeText(url);
                showNotification('Invite link copied.');
            } catch (e) {
                window.prompt('Copy this link:', url);
            }
        });
    }

    // ------------------------------------------------------------------
    // Collapsible boxes: the settings groups and every history entry.
    // Handled by delegation so history boxes added later need no wiring.
    // ------------------------------------------------------------------
    function setCollapsed(header, collapsed, persist) {
        const targetId = header.getAttribute('data-target');
        const content = document.getElementById(targetId);
        if (!content) return;

        header.classList.toggle('collapsed', collapsed);
        content.classList.toggle('collapsed', collapsed);
        header.setAttribute('aria-expanded', String(!collapsed));

        // Only the settings groups remember their state between visits;
        // history boxes are session-scoped and always start collapsed.
        if (persist && header.hasAttribute('data-persist')) {
            try { localStorage.setItem(targetId + '-collapsed', collapsed); } catch (e) { /* no storage */ }
        }
    }

    function toggleCollapsible(header) {
        setCollapsed(header, !header.classList.contains('collapsed'), true);
    }

    document.addEventListener('click', (event) => {
        const header = event.target.closest?.('.collapsible-header');
        if (header) toggleCollapsible(header);
    });

    // Enter only: Space is the global buzz shortcut
    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Enter') return;
        const header = event.target.closest?.('.collapsible-header');
        if (header) {
            event.preventDefault();
            toggleCollapsible(header);
        }
    });

    document.body.classList.add('collapsibles-initializing');
    document.querySelectorAll('.collapsible-header[data-persist]').forEach(header => {
        let stored = null;
        try { stored = localStorage.getItem(header.getAttribute('data-target') + '-collapsed'); } catch (e) { /* no storage */ }
        setCollapsed(header, stored === null ? header.classList.contains('collapsed') : stored === 'true', false);
    });
    requestAnimationFrame(() => {
        requestAnimationFrame(() => document.body.classList.remove('collapsibles-initializing'));
    });

    // ------------------------------------------------------------------
    // Helpers
    // ------------------------------------------------------------------
    function isInputFocused() {
        const el = document.activeElement;
        return el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA');
    }

    function setConnStatus(text, offline = false) {
        if (!connStatus) return;
        connStatus.textContent = text;
        connStatus.classList.toggle('offline', offline);
    }

    function showNotification(message, duration = 3000) {
        notificationMessage.textContent = message;
        notification.classList.remove('hidden');
        if (notificationTimeout) clearTimeout(notificationTimeout);
        notificationTimeout = setTimeout(() => notification.classList.add('hidden'), duration);
    }
});
