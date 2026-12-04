const test = require('node:test');
const assert = require('node:assert/strict');
const { create } = require('../web/assist_voice.js');

class Utterance {
  constructor(text) { this.text = text; this.lang = ''; this.voice = null; }
}
function harness(voices = [{lang:'en-IN'}, {lang:'hi-IN'}], storage = new Map()) {
  const listeners = new Set();
  const synthesis = {
    queued: [], cancelCount: 0,
    getVoices: () => voices,
    speak(u) { this.queued.push(u); },
    cancel() { this.cancelCount++; },
    addEventListener(_name, fn) { listeners.add(fn); },
    removeEventListener(_name, fn) { listeners.delete(fn); },
    fireVoicesChanged() { for (const fn of [...listeners]) fn(); },
  };
  const store = {getItem:k=>storage.has(k)?storage.get(k):null,setItem:(k,v)=>storage.set(k,v)};
  const states=[];
  const unavailable=[];
  const voice=create(synthesis,{Utterance,storage:store,onSpeaking:v=>states.push(v),onUnavailable:r=>unavailable.push(r),voiceWaitMs:10});
  return {voice,synthesis,storage,states,unavailable};
}

test('speaks English with a matching available English voice', async () => {
  const h=harness();
  assert.equal(await h.voice.speak('Hello','en','response-1'),true);
  assert.equal(h.synthesis.queued[0].lang,'en-IN');
});

test('speaks Hindi with a Hindi voice and never falls back to English', async () => {
  const h=harness();
  assert.equal(await h.voice.speak('नमस्ते','hi','response-2'),true);
  assert.equal(h.synthesis.queued[0].lang,'hi-IN');
  const noHindi=harness([{lang:'en-US'}]);
  assert.equal(await noHindi.voice.speak('नमस्ते','hi','response-3'),false);
  assert.equal(noHindi.synthesis.queued.length,0);
  assert.deepEqual(noHindi.unavailable,['hindi_voice_unavailable']);
});

test('Auto-detect uses the language resolved for the response', async () => {
  const h=harness();
  const backendResolvedLanguage='hi';
  await h.voice.speak('हिन्दी उत्तर',backendResolvedLanguage,'response-auto');
  assert.equal(h.synthesis.queued[0].lang,'hi-IN');
});

test('Hinglish responses select an available Hindi voice', async () => {
  const h=harness();
  assert.equal(await h.voice.speak('Aap panel check kar sakte hain','hinglish','response-hinglish'),true);
  assert.equal(h.synthesis.queued[0].lang,'hi-IN');
});

test('replay speaks again, stop cancels current speech', async () => {
  const h=harness();
  await h.voice.speak('Hello','en','response-4');
  await h.voice.speak('Hello','en','response-4');
  assert.equal(h.synthesis.queued.length,1);
  await h.voice.speak('Hello','en','response-4',true);
  assert.equal(h.synthesis.queued.length,2);
  h.voice.stop();
  assert.ok(h.synthesis.cancelCount>=3);
});

test('mute state persists and muting stops active speech', async () => {
  const h=harness();
  await h.voice.speak('Hello','en','response-5');
  h.voice.setEnabled(false);
  assert.equal(h.voice.isEnabled(),false);
  assert.equal(h.storage.get(h.voice.storageKey),'false');
  assert.equal(await h.voice.speak('Muted','en','response-6'),false);
  const restored=harness([{lang:'en-IN'}],h.storage);
  assert.equal(restored.voice.isEnabled(),false);
  restored.voice.setEnabled(true);
  assert.equal(h.storage.get(restored.voice.storageKey),'true');
});

test('rerenders cannot duplicate an automatic response ID', async () => {
  const h=harness();
  assert.equal(await h.voice.speak('One response','en','same-id'),true);
  assert.equal(await h.voice.speak('One response','en','same-id'),false);
  assert.equal(h.synthesis.queued.length,1);
});

test('missing synthesis remains text-only without throwing', async () => {
  const h=create(null,{Utterance,storage:null});
  assert.equal(h.supported,false);
  assert.equal(await h.speak('Visible text','en','response-7'),false);
});

test('stop cancels a response waiting for browser voices', async () => {
  const h=harness([]);
  const pending=h.voice.speak('नमस्ते','hi','waiting-response');
  h.voice.stop();
  h.synthesis.getVoices=()=>[{lang:'hi-IN'}];
  h.synthesis.fireVoicesChanged();
  assert.equal(await pending,false);
  assert.equal(h.synthesis.queued.length,0);
});
