// Runs on the audio thread: mixes the microphone input down to mono and posts
// each block of samples to the VoiceRecorder on the main thread, which keeps
// them for the WAV that is sent to the server.
class PcmCapture extends AudioWorkletProcessor {
    process(inputs) {
        const input = inputs[0];
        if (!input || !input.length) return true;
        const n = input[0].length;
        const mono = new Float32Array(n);
        for (const channel of input) {
            for (let i = 0; i < n; i++) mono[i] += channel[i];
        }
        if (input.length > 1) {
            for (let i = 0; i < n; i++) mono[i] /= input.length;
        }
        this.port.postMessage(mono, [mono.buffer]);
        return true;
    }
}

registerProcessor('pcm-capture', PcmCapture);
