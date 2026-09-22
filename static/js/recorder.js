// Records a spoken answer from the microphone as 16-bit PCM.
//
// The samples are captured raw (through an AudioWorklet, or a
// ScriptProcessorNode where worklets are unavailable) rather than with
// MediaRecorder, because MediaRecorder's container differs by browser and
// the server's transcriber expects LINEAR16. The result is a mono WAV at the
// device's own sample rate; the WAV header carries that rate to the server.

const WORKLET_URL = '/static/js/pcm-worklet.js';
const SPEECH_RMS = 0.02;         // level above which a block counts as speech
const DEFAULT_SILENCE_MS = 1200; // quiet this long after speech ends the take

export class VoiceRecorder {
    constructor() {
        this.context = null;
        this.stream = null;
        this.source = null;
        this.node = null;
        this.chunks = [];
        this.active = false;
        this.heardSpeech = false;
        this.lastVoiceAt = 0;
        this.silenceMs = DEFAULT_SILENCE_MS;
        this.maxTimer = null;
        this.onStop = null;
        this.onLevel = null;
    }

    static get supported() {
        return !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia
            && (window.AudioContext || window.webkitAudioContext));
    }

    get recording() {
        return this.active;
    }

    /** Ask for the microphone now, so the permission prompt happens when the
     *  option is switched on rather than in the middle of a buzz. */
    async warmUp() {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        stream.getTracks().forEach(t => t.stop());
    }

    /**
     * Open the microphone and start capturing. Resolves once audio is flowing.
     * @param {object} opts
     * @param {number} opts.until        Date.now() value at which the take ends itself
     * @param {number} [opts.silenceMs]  quiet after speech that ends the take early
     * @param {(blob: Blob|null, reason: string) => void} opts.onStop
     *        called once with the WAV when the take ends for any reason but cancel()
     * @param {(rms: number) => void} [opts.onLevel]  input level, for a meter
     */
    async start({ until, silenceMs = DEFAULT_SILENCE_MS, onStop, onLevel }) {
        if (this.active) this.cancel();
        this.chunks = [];
        this.heardSpeech = false;
        this.silenceMs = silenceMs;
        this.onStop = onStop;
        this.onLevel = onLevel || null;

        this.stream = await navigator.mediaDevices.getUserMedia({
            audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
        });
        const Ctx = window.AudioContext || window.webkitAudioContext;
        this.context = new Ctx();
        if (this.context.state === 'suspended') await this.context.resume();
        this.source = this.context.createMediaStreamSource(this.stream);

        let wired = false;
        if (this.context.audioWorklet) {
            try {
                await this.context.audioWorklet.addModule(WORKLET_URL);
                this.node = new AudioWorkletNode(this.context, 'pcm-capture', { numberOfOutputs: 0 });
                this.node.port.onmessage = (e) => this.handleBlock(e.data);
                this.source.connect(this.node);
                wired = true;
            } catch (e) { /* fall back below */ }
        }
        if (!wired) {
            // Deprecated, but the only option without worklets. It only runs
            // while connected to the destination; it outputs silence.
            this.node = this.context.createScriptProcessor(4096, 1, 1);
            this.node.onaudioprocess = (e) => this.handleBlock(new Float32Array(e.inputBuffer.getChannelData(0)));
            this.source.connect(this.node);
            this.node.connect(this.context.destination);
        }

        this.active = true;
        this.lastVoiceAt = performance.now();
        const maxMs = until ? until - Date.now() : 0;
        if (maxMs > 0) this.maxTimer = setTimeout(() => this.finish('timeout'), maxMs);
        else if (until) this.finish('timeout');
    }

    handleBlock(samples) {
        if (!this.active) return;
        this.chunks.push(samples);
        let sum = 0;
        for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
        const rms = Math.sqrt(sum / samples.length);
        if (this.onLevel) this.onLevel(rms);

        const now = performance.now();
        if (rms > SPEECH_RMS) {
            this.heardSpeech = true;
            this.lastVoiceAt = now;
        } else if (this.heardSpeech && now - this.lastVoiceAt > this.silenceMs) {
            this.finish('silence');
        }
    }

    /** End the take and hand the WAV to onStop. */
    finish(reason = 'manual') {
        if (!this.active) return;
        const onStop = this.onStop;
        const blob = this.chunks.length ? encodeWav(this.chunks, this.context.sampleRate) : null;
        this.teardown();
        if (onStop) onStop(blob, reason);
    }

    /** Throw the take away without calling onStop. */
    cancel() {
        if (this.active) this.teardown();
    }

    teardown() {
        this.active = false;
        if (this.maxTimer) {
            clearTimeout(this.maxTimer);
            this.maxTimer = null;
        }
        this.onStop = null;
        this.onLevel = null;
        if (this.node && this.node.port) this.node.port.onmessage = null;
        try { if (this.node) this.node.disconnect(); } catch (e) { /* already gone */ }
        try { if (this.source) this.source.disconnect(); } catch (e) { /* already gone */ }
        if (this.stream) this.stream.getTracks().forEach(t => t.stop());
        if (this.context) this.context.close().catch(() => { });
        this.node = this.source = this.stream = this.context = null;
        this.chunks = [];
    }
}

/** Float samples in [-1, 1] to a 16-bit mono RIFF/WAV blob. */
function encodeWav(chunks, sampleRate) {
    const length = chunks.reduce((n, c) => n + c.length, 0);
    const buffer = new ArrayBuffer(44 + length * 2);
    const view = new DataView(buffer);
    const ascii = (offset, text) => {
        for (let i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
    };
    ascii(0, 'RIFF');
    view.setUint32(4, 36 + length * 2, true);
    ascii(8, 'WAVE');
    ascii(12, 'fmt ');
    view.setUint32(16, 16, true);           // fmt chunk size
    view.setUint16(20, 1, true);            // PCM
    view.setUint16(22, 1, true);            // mono
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true); // byte rate
    view.setUint16(32, 2, true);            // block align
    view.setUint16(34, 16, true);           // bits per sample
    ascii(36, 'data');
    view.setUint32(40, length * 2, true);

    let offset = 44;
    for (const chunk of chunks) {
        for (let i = 0; i < chunk.length; i++, offset += 2) {
            const s = Math.max(-1, Math.min(1, chunk[i]));
            view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
        }
    }
    return new Blob([buffer], { type: 'audio/wav' });
}
