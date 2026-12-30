// One Step 6 page in use at a time. "Open in new browser tab" opens a new tab even when one is already open, and the two
// would share everything kept in the Section Assembler (edits, Undo, markers, the selected section) but each have its own
// preview and settings: two previews with different settings make the Section Assembler redo the section for each in
// turn. So the newest page takes over: on starting it says so on a BroadcastChannel (only pages of this Step 6 hear it:
// the channel is per origin, and each Step 6 has its own port), and an older one pauses: greyed out under a banner, its
// preview off, its keys ignored. "Use this tab instead" takes over again (and pauses the other).
import { $ } from './state.js';

const me = Math.random().toString(36).slice(2);
let channel = null;
try { channel = new BroadcastChannel('step6-page'); } catch (e) {}
let paused = false;
const listeners = [];
export const isPaused = () => paused;
export function onPaused(f) { listeners.push(f); }

function setPaused(on) {
  if (on === paused) return;
  paused = on;
  $('otherTab').hidden = !on;
  for (const f of listeners) { try { f(on); } catch (e) {} }
}
function takeOver() {
  setPaused(false);
  if (channel) channel.postMessage({ kind: 'in-use', id: me });
}
if (channel) channel.onmessage = e => { if (e.data && e.data.kind === 'in-use' && e.data.id !== me) setPaused(true); };
$('otUse').addEventListener('click', takeOver);
// (the banner covers the page against the mouse; the keys, e.g. Ctrl+Z or the arrows that step through sections, here)
window.addEventListener('keydown', e => { if (paused) { e.stopImmediatePropagation(); e.preventDefault(); } }, true);

export function startTabs() { takeOver(); }
