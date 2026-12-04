/* Small, dependency-free SpeechSynthesis controller for Community Assist. */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.VisionAssistVoice = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  const STORAGE_KEY = "vision-assist-voice-enabled";

  function create(synthesis, options = {}) {
    const Utterance = options.Utterance || (typeof SpeechSynthesisUtterance !== "undefined" ? SpeechSynthesisUtterance : null);
    const storage = options.storage || (typeof localStorage !== "undefined" ? localStorage : null);
    const onSpeaking = options.onSpeaking || function () {};
    const onUnavailable = options.onUnavailable || function () {};
    const timers = options.timers || globalThis;
    let enabled = true;
    try { if (storage && storage.getItem(STORAGE_KEY) !== null) enabled = storage.getItem(STORAGE_KEY) === "true"; } catch (_) {}
    let current = null;
    let generation = 0;
    const spoken = new Set();
    const supported = !!(synthesis && Utterance);

    function stop() {
      generation += 1;
      current = null;
      if (supported) synthesis.cancel();
      onSpeaking(false);
    }

    function setEnabled(value) {
      enabled = !!value;
      try { if (storage) storage.setItem(STORAGE_KEY, String(enabled)); } catch (_) {}
      if (!enabled) stop();
      return enabled;
    }

    function waitForVoices() {
      let voices = synthesis.getVoices();
      if (voices.length) return Promise.resolve(voices);
      return new Promise(resolve => {
        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          if (synthesis.removeEventListener) synthesis.removeEventListener("voiceschanged", changed);
          resolve(synthesis.getVoices());
        };
        const changed = () => finish();
        if (synthesis.addEventListener) synthesis.addEventListener("voiceschanged", changed, { once: true });
        else synthesis.onvoiceschanged = changed;
        timers.setTimeout(finish, options.voiceWaitMs == null ? 800 : options.voiceWaitMs);
      });
    }

    function chooseVoice(voices, language) {
      const prefix = language === "hi" || language === "hinglish" ? "hi" : "en";
      const matching = voices.filter(v => (v.lang || "").toLowerCase().startsWith(prefix));
      if (!matching.length) return null;
      const preferred = language === "hi" || language === "hinglish" ? ["hi-in", "hi"] : ["en-in", "en-us", "en-gb", "en"];
      for (const code of preferred) {
        const found = matching.find(v => (v.lang || "").toLowerCase() === code);
        if (found) return found;
      }
      return matching[0];
    }

    async function speak(text, language, responseId, replay = false) {
      const lang = language === "hi" || language === "hinglish" ? "hi" : "en";
      if (!supported) { onUnavailable("speech_unsupported"); return false; }
      if (!enabled || !String(text || "").trim()) return false;
      const id = String(responseId || "");
      if (!replay && id && spoken.has(id)) return false;
      if (!replay && id) spoken.add(id);
      stop();
      const requestGeneration = generation;
      const voices = await waitForVoices();
      if (!enabled || requestGeneration !== generation) return false;
      const voice = chooseVoice(voices, lang);
      if (!voice) { onUnavailable(lang === "hi" ? "hindi_voice_unavailable" : "english_voice_unavailable"); return false; }
      const utterance = new Utterance(String(text));
      utterance.lang = voice.lang;
      utterance.voice = voice;
      utterance.onstart = () => { if (current === utterance) onSpeaking(true); };
      utterance.onend = () => { if (current === utterance) { current = null; onSpeaking(false); } };
      utterance.onerror = () => { if (current === utterance) { current = null; onSpeaking(false); } };
      current = utterance;
      synthesis.speak(utterance);
      return true;
    }

    return { supported, speak, stop, setEnabled, isEnabled: () => enabled,
      clearConversation: () => { stop(); spoken.clear(); }, storageKey: STORAGE_KEY };
  }

  return { create };
});
