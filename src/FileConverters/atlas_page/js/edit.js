// Editing the atlas registration (atlas_edit, through POST /edit): the Section Assembler owns the numbers; every edit
// goes there, comes back as the new state, and the sections it moved arrive as 'matrices' like any other change.
// Moves and turns are sent at most one at a time: what the pointer does meanwhile is added up and sent next.
//
// The left panel's "Atlas alignment (all sections)" (the shared settings, and the anchors), the 2D bar's Undo and ☆ Anchor, the top right's #editBar
// (Save, whether anything is unsaved, restoring autosaved edits) and the 2D bar's fields for the selected section; the mouse in the atlas-aligned 2D view: drag moves the section, Shift-drag
// turns it about its centre (Ctrl- or right-drag pans: view2d.js).
import { $, state, movesAlone, cellsMode } from './state.js';
import { say, unsay } from './progress.js';
import { aligned, inFrame, sectionMotion, viewPoint, cut, unfitViews, forgetServerCut, refreshCut, drawCut, overSection } from './view2d.js';
import { select, sections, setHoverSection, setStaleSections } from './scene3d.js';
import { levelRowToEdit, levelPivot, beginLevelTweak, tweakLevel, undoLevelTweak, redoLevelTweak, nextLevelTweak, levelTweaked } from './level.js';

const GLOBALS = [
  ['altitude', 'Cutting angle, up-down (°)', -15, 15, 0.05], ['azimuth', 'Cutting angle, left-right (°)', -15, 15, 0.05],
  ['scale_x', 'Scale left-right (%)', 80, 160, 0.1], ['scale_y', 'Scale dorsal-ventral (%)', 80, 160, 0.1],
  ['ap_shift', 'Move all along AP (µm)', -2000, 2000, 5], ['spacing', 'Section spacing (µm)', 10, 150, 0.5]];
let editState = null, gestureId = 0;
const SCALE_KEYS = new Set(['scale_x', 'scale_y']);
const SCALE_NAMES = { scale_x: 'left-right', scale_y: 'dorsal-ventral' };
const ANGLE_KEYS = new Set(['altitude', 'azimuth']);
const ANGLE_NAMES = { altitude: 'up-down', azimuth: 'left-right' };
const fmt = (v, step) => (+v).toFixed(step < 0.1 ? 2 : step < 1 ? 1 : 0);
(function buildAlignBox() {
  const box = $('alignRows');
  for (const [key, label, lo, hi, step] of GLOBALS) {
    const row = document.createElement('div'); row.className = 'arow';
    row.innerHTML = `<label for="g_${key}">${label}</label><div class="pair"><input id="g_${key}" type="range" min="${lo}" max="${hi}" step="${step}">` +
                    `<input id="n_${key}" type="number" step="${step}"></div>`;
    box.appendChild(row);
    const range = row.querySelector('input[type=range]'), num = row.querySelector('input[type=number]');
    let slideGesture = null, slideAll = false;
    // (a whole slide is one undo step; a Scale slider Shift-dragged while on an anchor changes every anchor: see scaleMode)
    range.addEventListener('pointerdown', e => { slideGesture = 'g' + (++gestureId); slideAll = e.shiftKey; });
    range.addEventListener('input', () => {
      num.value = fmt(range.value, step);
      if (SCALE_KEYS.has(key) && scaleMode() === 'anchor') sendAnchorScale(key, +range.value, slideGesture, slideAll);
      else if (ANGLE_KEYS.has(key) && angleMode() === 'anchor') sendAnchorAngle(key, +range.value, slideGesture, slideAll);
      else sendGlobal(key, +range.value, slideGesture);
    });
    range.addEventListener('change', () => { slideGesture = null; slideAll = false; });
    num.addEventListener('change', () => {
      if (num.value === '') return;
      if (SCALE_KEYS.has(key) && scaleMode() === 'anchor') sendAnchorScale(key, +num.value, null, false);
      else if (ANGLE_KEYS.has(key) && angleMode() === 'anchor') sendAnchorAngle(key, +num.value, null, false);
      else sendGlobal(key, +num.value, null);
    });
  }
})();

// one request at a time; later values of the same kind replace waiting ones, moves and turns add up
let editBusy = false, editQueue = [];
const NOT_EDITS = new Set(['state', 'undo', 'redo', 'save', 'save_check', 'discard']);
const ONE_SECTION = new Set(['move', 'rotate', 'set_section', 'reset_section']);
function sendEdit(op, merge) {
  if (!NOT_EDITS.has(op.op)) forgetRedo();          // (a new edit: what Undo took back can't be redone any more)
  // (leveling open, or the anchor's Adjust alone on: the section is adjusted on its own, an anchor not carrying the sections
  // around it)
  if (ONE_SECTION.has(op.op) && movesAlone()) op.alone = true;
  if (merge) {
    const last = editQueue[editQueue.length - 1];
    if (last && merge(last, op)) { kickEdits(); return; }
  }
  editQueue.push(op); kickEdits();
}
function kickEdits() {
  if (editBusy || !editQueue.length) return;
  const op = editQueue.shift(); editBusy = true;
  fetch('edit', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(op) })
    .then(r => r.json().then(j => [r.status, j]))
    .then(([status, st]) => {
      if (status === 503) { if (op.op === 'save') say('save', 'Not saved', { kind: 'bad', sub: st.error || '' }); state.editOK = false; for (const id of ['alignBox', 'editBar', 'secEdit', 'anchorGroup', 'undoGroup']) $(id).hidden = true; return; }
      if (st.error) {
        $('alignStatus').textContent = st.error; $('alignStatus').className = 'astatus bad';
        if (op.op === 'save') say('save', 'Not saved', { kind: 'bad', sub: st.error });
        return;
      }
      if (op.op === 'save') say('save', 'Saved', { kind: 'done', sub: saveWrites });
      showEditState(st, op.id);
    })
    .catch(e => {
      $('alignStatus').textContent = 'Not connected: ' + e.message;
      if (op.op === 'save') say('save', 'The Section Assembler did not answer: this may not be saved', { kind: 'bad', sub: e.message });
    })
    .finally(() => {
      editBusy = false; kickEdits();
      if (!editBusy) for (const done of whenIdle.splice(0)) done();
    });
}
let saveWrites = '';                               // (what the save under way writes, in words: for "Saved")
let whenIdle = [];                                 // (every edit sent and answered: editState is then what the server has)
const editsIdle = () => editBusy || editQueue.length ? new Promise(done => whenIdle.push(done)) : Promise.resolve();
export const sendOp = op => sendEdit(op);          // (another module's edit, e.g. level.js's Apply)
const sendGlobal = (key, value, gesture) =>
  sendEdit({ op: 'global', key, value, gesture, id: state.selected }, (last, op) =>
    last.op === 'global' && last.key === op.key && last.gesture === op.gesture ? (last.value = op.value, true) : false);
// The Scale sliders: 'global' (blue, the Scale setting of every section: no anchors, or Same scale for all anchors checked);
// 'anchor' (orange, the selected anchor's own scale: Same scale off; Shift-drag changes every anchor by as much); 'locked'
// (grey, read-only: Same scale off and a section that is not an anchor, whose scale is in a straight line between the
// anchors either side, shown as it is).
function scaleMode(st = editState) {
  if (!st || !(st.anchors || []).length || $('sameScale').checked) return 'global';
  return st.section && st.section.anchor ? 'anchor' : 'locked';
}
const sendAnchorScale = (key, value, gesture, all) =>
  sendEdit({ op: 'anchor_scale', number: editState.section.number, key, value, absolute: true, all, gesture, id: state.selected },
           (last, op) => last.op === 'anchor_scale' && last.key === op.key && last.gesture === op.gesture && op.gesture &&
                         last.all === op.all && last.number === op.number ? (last.value = op.value, true) : false);
function showScaleMode(st) {
  const mode = scaleMode(st), sec = st && st.section, n = sec && sec.number;
  for (const key of SCALE_KEYS) {
    const range = $('g_' + key), num = $('n_' + key), row = range.closest('.arow'), label = row.querySelector('label');
    const name = SCALE_NAMES[key];
    row.classList.toggle('scaleAnchor', mode === 'anchor');
    row.classList.toggle('scaleLocked', mode === 'locked');
    range.disabled = num.disabled = mode === 'locked';
    label.textContent = mode === 'anchor' ? `Scale of anchor ${n}, ${name} (%)` :
                        mode === 'locked' ? (sec ? `Scale of section ${n}, ${name} (%), from the anchors` : `Scale ${name} (%)`) :
                        `Scale ${name} (%)`;
    row.title = mode === 'anchor' ? `Anchor ${n}'s own scale ${name}. The sections up to the next anchors follow in a straight ` +
                  'line (beyond an end anchor: as it), each resized about its own centre. Shift-drag: every anchor changes by ' +
                  'the same amount. One Undo step for the whole slide.' :
                mode === 'locked' ? 'Only anchors can be set: with "Same scale for all anchors" off, each anchor has its own ' +
                  'scale, and the sections between them follow in a straight line (this shows the one this section gets). ' +
                  'Select an anchor, or make this section one, to change it.' : '';
    const v = mode === 'global' || !sec || !sec.scale ? (st && st.globals[key]) : sec.scale[key === 'scale_x' ? 0 : 1];
    if (v === undefined || v === null) continue;
    if (document.activeElement !== range) range.value = v;
    if (document.activeElement !== num) num.value = fmt(v, 0.1);
  }
}
// The Cutting angle sliders, the same way (Same cutting angle for all anchors): 'global', 'anchor' (orange, the selected
// anchor's own angle; Shift-drag turns every anchor by as much) or 'locked' (grey: a section between anchors, its angle in a
// straight line between theirs). Red, whatever the mode, while neighbouring sections cross (atlas_edit crossing()).
function angleMode(st = editState) {
  if (!st || !(st.anchors || []).length || $('sameAngle').checked) return 'global';
  return st.section && st.section.anchor ? 'anchor' : 'locked';
}
const sendAnchorAngle = (key, value, gesture, all) =>
  sendEdit({ op: 'anchor_angle', number: editState.section.number, key, value, all, gesture, id: state.selected },
           (last, op) => last.op === 'anchor_angle' && last.key === op.key && last.gesture === op.gesture && op.gesture &&
                         last.all === op.all && last.number === op.number ? (last.value = op.value, true) : false);
function crossingText(pairs) {
  // (runs of neighbours: 6-7, 7-8, 8-9 -> "6 to 9")
  const runs = [];
  for (const [a, b] of pairs) {
    const last = runs[runs.length - 1];
    if (last && last[1] === a) last[1] = b; else runs.push([a, b]);
  }
  const where = runs.map(([a, b]) => b === a + 1 ? `${a} and ${b}` : `${a} to ${b}`).join(', ');
  return `⚠ Sections cross: ${where}. At different cutting angles, neighbouring sections are no longer parallel, and ` +
         'these meet inside the tissue. Bring the anchors\' angles closer together, or put the anchors further apart.';
}
function showAngleMode(st) {
  const mode = angleMode(st), sec = st && st.section, n = sec && sec.number;
  const cross = (st && st.crossing) || [], warn = cross.length ? crossingText(cross) : '';
  for (const key of ANGLE_KEYS) {
    const range = $('g_' + key), num = $('n_' + key), row = range.closest('.arow'), label = row.querySelector('label');
    const name = ANGLE_NAMES[key];
    row.classList.toggle('scaleAnchor', mode === 'anchor');
    row.classList.toggle('scaleLocked', mode === 'locked');
    row.classList.toggle('crossing', cross.length > 0);
    range.disabled = num.disabled = mode === 'locked';
    label.textContent = mode === 'anchor' ? `Cutting angle of anchor ${n}, ${name} (°)` :
                        mode === 'locked' ? (sec ? `Cutting angle of section ${n}, ${name} (°), from the anchors` :
                                             `Cutting angle, ${name} (°)`) : `Cutting angle, ${name} (°)`;
    const tip = mode === 'anchor' ? `Anchor ${n}'s own cutting angle ${name}. The sections up to the next anchors follow in ` +
                  'a straight line (beyond an end anchor: as it), each turned about its own centre. Shift-drag: every anchor ' +
                  'turns by the same amount. One Undo step for the whole slide.' :
                mode === 'locked' ? 'Only anchors can be set: with "Same cutting angle for all anchors" off, each anchor has ' +
                  'its own angle, and the sections between them follow in a straight line (this shows the one this section ' +
                  'gets). Select an anchor, or make this section one, to change it.' : '';
    row.title = [warn, tip].filter(Boolean).join('\n\n');
    const v = mode === 'global' || !sec || !sec.angle ? (st && st.globals[key]) : sec.angle[key === 'altitude' ? 0 : 1];
    if (v === undefined || v === null) continue;
    if (document.activeElement !== range) range.value = v;
    if (document.activeElement !== num) num.value = fmt(v, 0.05);
  }
}
export const askState = () => sendEdit({ op: 'state', id: state.selected },     // (stepping fast: only the newest is asked)
  (last, op) => last.op === 'state' ? (last.id = op.id, true) : false);
// Undo and Redo: the sections' edits (atlas_edit's stacks) and Level's hand adjustments (level.js's) in the order they were
// made; redoKinds remembers what each Undo took back, newest last, so Redo puts back the same kind.
let redoKinds = [];
export function forgetRedo() { redoKinds = []; updateRedo(); }
function updateRedo() {
  stepTips();
  if (cellsMode()) { showUndo(); return; }
  const top = redoKinds[redoKinds.length - 1];
  $('redoBtn').disabled = !top || (top === 'edit' && !(editState && editState.can_redo));
}
// What was changed may be on another section than the one on show. So a step goes there first (nextStep says where), shows it as
// it is for LOOK_MS, and only then takes the change back; with a note of what it was. Any click or key meanwhile, another
// Ctrl+Z too, does it at once, so nothing can come in between.
const LOOK_MS = 900, NOTE_MS = 3000;
let steps = [], stepping = false, lookOver = null, noteTimer = 0;
export const undo = () => runSteps('undo');
export const redo = () => runSteps('redo');
function nextStep(which) {
  if (cellsMode()) return state.cellEdits ? state.cellEdits.next(which) : null;
  if (which === 'undo') return nextLevelTweak('undo') || (editState && editState.can_undo ? editState.next_undo : null);
  const top = redoKinds[redoKinds.length - 1];
  return top === 'tweak' ? nextLevelTweak('redo') || {} : top && editState && editState.can_redo ? editState.next_redo : null;
}
// The two buttons' tips: exactly what a click would take back or put back now, by how much, and on which section if it isn't on show
function stepTips() {
  for (const [which, button, word, keys] of [['undo', 'undoBtn', 'Undo', 'Ctrl+Z'], ['redo', 'redoBtn', 'Redo', 'Ctrl+Y, or Ctrl+Shift+Z']]) {
    const next = nextStep(which);
    let t = `Nothing to ${which}` + (cellsMode() ? ' for the cells' : '');
    if (next) {
      const id = next.id === undefined || next.id === null ? null : String(next.id), s = sections.get(id);
      t = `${word}: ${next.what || 'the last change'}` + (next.on && s ? ` on section ${s.label}` : '') + (next.how ? ` (${next.how})` : '');
      if (s && id !== String(state.selected)) t += `\nGoes to section ${s.label} first, to show it`;
    }
    $(button).title = `${t}\n${keys}`;
  }
}
for (const type of ['sectionselected', 'celledits']) window.addEventListener(type, stepTips);
$('undoGroup').addEventListener('pointerenter', stepTips);      // (whatever changed since)
async function runSteps(which) {
  steps.push(which);
  if (lookOver) lookOver();
  if (stepping) return;
  stepping = true;
  try {
    while (steps.length) {
      const kind = steps.shift();
      await (cellsMode() ? state.cellEdits && state.cellEdits.idle() : editsIdle());
      if (state.disconnected) { steps = []; break; }
      const next = nextStep(kind), inCells = cellsMode();
      if (!next) continue;
      const id = next.id === undefined || next.id === null ? null : String(next.id);
      if (id !== null && id !== String(state.selected) && sections.has(id)) {
        select(id, true);
        showStep(`${kind === 'undo' ? 'Undoing' : 'Redoing'}: ${next.what}…`, false);
        if (!steps.length) await new Promise(done => { lookOver = done; setTimeout(done, LOOK_MS); });
        lookOver = null;
      }
      if (inCells !== cellsMode() || state.disconnected) { hideStep(); continue; }      // (C or D opened or closed meanwhile)
      if (kind === 'undo') undoNow(); else redoNow();
      if (next.what) showStep(`${kind === 'undo' ? 'Undone' : 'Redone'}: ${next.what}`, true);
    }
  } finally { stepping = false; lookOver = null; }
}
function showStep(text, brief) {
  clearTimeout(noteTimer);
  $('stepNote').textContent = text; $('stepNote').hidden = false;
  if (brief) noteTimer = setTimeout(hideStep, NOTE_MS);
}
function hideStep() { clearTimeout(noteTimer); $('stepNote').hidden = true; }
window.addEventListener('sectionselected', () => { if (!stepping) hideStep(); });     // (left for another section: it is about the one before)
const hurry = e => {
  if (!lookOver || (e.type === 'keydown' && (e.repeat || ['Control', 'Shift', 'Alt', 'Meta'].includes(e.key)))) return;
  lookOver();
};
for (const type of ['pointerdown', 'keydown']) window.addEventListener(type, hurry, true);     // (before what it does itself)
const undoNow = () => {
  if (cellsMode()) { if (state.cellEdits) state.cellEdits.undo(); return; }      // (C or D open: the cells' Undo, detect.js)
  if (undoLevelTweak()) redoKinds.push('tweak');   // (Level's hand adjustments first, when they are the newest)
  else if (editState && editState.can_undo) { sendEdit({ op: 'undo', id: state.selected }); redoKinds.push('edit'); }
  updateRedo();
};
const redoNow = () => {
  if (cellsMode()) { if (state.cellEdits) state.cellEdits.redo(); return; }
  while (redoKinds.length) {
    const kind = redoKinds.pop();
    if (kind === 'tweak') { if (redoLevelTweak()) break; }     // (gone with its estimate, e.g. after an Apply: on to the next)
    else { sendEdit({ op: 'redo', id: state.selected }); break; }
  }
  updateRedo();
};

// what is saved and what isn't: the transforms (the edit state) and the cells (detect.js: 'cellssaved'), which Save writes together
let cellsUnsaved = false;
function showSaveStatus() {
  const st = editState, status = $('alignStatus');
  if (!st) return;
  const say = (text, changed, title = '') => { status.textContent = text; status.className = changed ? 'astatus changed' : 'astatus'; status.title = title; };
  if (st.dirty || cellsUnsaved) say(`Not saved yet: ${[st.dirty && 'transforms', cellsUnsaved && 'cells'].filter(Boolean).join(' and ')}`, true);
  else if (st.saved_to) say('Saved as ' + st.saved_to.split(/[\\/]/).pop().replace(/_transforms$/i, ''), false, st.saved_to);
  else if (st.from_scratch) say('Started from scratch: nothing saved yet', true);
  else say("The registration as loaded, unchanged", false);
}
window.addEventListener('cellssaved', e => {
  if (cellsUnsaved === e.detail) return;
  cellsUnsaved = e.detail;
  if (!editBusy) showSaveStatus();                // (a save under way: its answer shows it)
});
window.addEventListener('exported', () => askState());      // (an export of everything counts as saved)
function showEditState(st, forId) {
  if (forId !== state.selected) st = Object.assign({}, st, { section: editState && editState.section });  // (an answer about a section left since)
  editState = st;
  window.dispatchEvent(new CustomEvent('editstate', { detail: st }));     // (level.js: is its estimate still current?)
  for (const [key, , , , step] of GLOBALS) {
    if (SCALE_KEYS.has(key) || ANGLE_KEYS.has(key)) continue;   // (showScaleMode, showAngleMode, from showAnchors: the anchors decide)
    const v = st.globals[key], range = $('g_' + key), num = $('n_' + key);
    // (Move all along AP: as far as the whole atlas, front to back, from where the transforms put the stack; not while dragged)
    if (key === 'ap_shift' && st.globals.ap_range && document.activeElement !== range) {
      range.min = Math.floor(st.globals.ap_range[0] / 50) * 50; range.max = Math.ceil(st.globals.ap_range[1] / 50) * 50;
    }
    if (document.activeElement !== range) range.value = v;
    if (document.activeElement !== num) num.value = fmt(v, step);
  }
  if (!cellsMode()) $('undoBtn').disabled = !st.can_undo && !levelTweaked();
  updateRedo();
  showSaveStatus();
  $('secReset').title = st.from_scratch ? 'Back to where this section started (square to the atlas, centred)' : "Back to NeuroInfo's registration for this section";
  // (the edits not saved last time, put back by themselves when their transforms were chosen: said until the next edit)
  const restoredNow = !!st.auto_restored && st.undo_count === st.auto_restored_undo;
  $('restoredNote').hidden = !restoredNow;
  $('restoredNote').textContent = restoredNow ? `Your unsaved edits from ${st.auto_restored} are back (Undo takes them out).` : '';
  $('restoreBar').hidden = !st.pending_restore;
  $('restoreWhen').textContent = st.pending_restore || '';
  $('restoreWhy').textContent = st.pending_restore && !st.pending_kept ? ' (not saved when Step 6 last closed)' : '';
  const s = st.section;
  $('secEdit').hidden = $('anchorGroup').hidden = !s || cellsMode();
  if (s) {
    if (document.activeElement !== $('secRot')) $('secRot').value = s.rotation.toFixed(2);
    if (document.activeElement !== $('secX')) $('secX').value = s.shift_x.toFixed(1);
    if (document.activeElement !== $('secY')) $('secY').value = s.shift_y.toFixed(1);
    $('secReset').disabled = !s.changed;
    $('secAnchor').classList.toggle('on', !!s.anchor);
    $('secAnchor').textContent = s.anchor ? '★ Anchor' : '☆ Anchor';
    if (!s.anchor && String(state.alone) === String(state.selected)) setAlone(false);    // (no longer an anchor: nothing to hold)
    $('secAlone').hidden = !s.anchor;
    const o = s.offset;                                // (a section that is not an anchor: its own adjustment on top of the anchors')
    $('secOffset').textContent = o ? `Off the anchors' line by ${o[0].toFixed(2)}°, ${Math.hypot(o[1], o[2]).toFixed(0)} µm` : '';
  }
  showAnchors(st);
}

// C or D opened or folded (state.js cellsMode): the section's Rotation, Shift and anchor tools hidden or shown again, and
// Undo / Redo switched between the cells' edits (detect.js: state.cellEdits) and the alignment's
export function showUndo() {
  stepTips();
  const u = $('undoBtn'), r = $('redoBtn');
  if (cellsMode()) {
    const [nu, nr] = state.cellEdits ? state.cellEdits.counts() : [0, 0];
    u.disabled = !nu; r.disabled = !nr;
    return;
  }
  u.disabled = !(editState && editState.can_undo) && !levelTweaked();
  const top = redoKinds[redoKinds.length - 1];
  r.disabled = !top || (top === 'edit' && !(editState && editState.can_redo));
}
function cellsModeChanged() {
  const s = editState && editState.section;
  $('secEdit').hidden = $('anchorGroup').hidden = !s || cellsMode() || !state.editOK;
  $('undoGroup').hidden = !state.editOK && !cellsMode();
  showUndo();
}
for (const id of ['detectBox', 'cellsBox']) $(id).addEventListener('toggle', cellsModeChanged);
window.addEventListener('celledits', showUndo);      // (detect.js: the cells' Undo / Redo counts changed)

// ---- B: Anchors (atlas_edit: moving an anchor carries the sections up to the next anchors along; once there are
// anchors, they own the stack's AP: their places are typed here, and the AP settings below them step aside) -------------------------
const fmtUm = v => (v >= 0 ? '' : '−') + Math.abs(v).toFixed(0);
// Each anchor's row: its number (click: go to it), its AP typed, ✕, and a slider for its AP. The slider stays between the
// neighbouring anchors' places (anchors can't pass each other; at least AP_MIN_GAP um per section between them) and, at the
// ends, within the atlas (0 .. AP_MAX: twice atlas_alignment.ATLAS_CENTRE_UM's AP). A whole slide is one Undo step. The rows are
// made again only when the anchors change; otherwise updated in place, so that a slider being dragged is not replaced under it.
const AP_MAX = 2 * 6587.5, AP_MIN_GAP = 10;
let anchorRowsKey = '', anchorSliding = null;     // (the anchors the rows are for; the anchor whose slider is being dragged)
function apLimits(list, ap, i) {
  const at = j => ap[String(list[j][0])];
  const bounds = [0, AP_MAX];
  for (const j of [i - 1, i + 1]) {
    if (j < 0 || j >= list.length || at(j) === undefined || at(i) === undefined) continue;
    const gap = AP_MIN_GAP * Math.abs(list[j][0] - list[i][0]);
    if (at(j) < at(i)) bounds[0] = Math.max(bounds[0], at(j) + gap); else bounds[1] = Math.min(bounds[1], at(j) - gap);
  }
  return bounds;
}
function markAnchorHere() {                       // (the selected section's row, if it is an anchor, highlighted)
  for (const row of $('anchorTable').querySelectorAll('.anchorRow'))
    row.classList.toggle('here', row.dataset.id === String(state.selected));
}
window.addEventListener('sectionselected', markAnchorHere);
function showAnchors(st) {
  const list = st.anchor_ids || [], table = $('anchorTable'), ap = st.anchor_ap || {};
  const gaps = new Map((st.anchor_gaps || []).map(([a, , um]) => [a, um]));
  const key = list.map(([n]) => n).join(',');
  if (key !== anchorRowsKey || !list.length) {
    anchorRowsKey = key; anchorSliding = null;
    table.textContent = ''; setHoverSection(null);      // (a row under the pointer that goes says no mouseleave)
    if (!list.length) table.innerHTML = '<div class="astatus">No anchors yet.</div>';
    for (const [i, [n, id]] of list.entries()) {
      if (i > 0) {
        const g = document.createElement('div');
        g.className = 'gap'; g.dataset.after = list[i - 1][0];
        g.title = `Sections ${list[i - 1][0]} to ${n}: spaced evenly, each this thick (measured square to the sections, as the cryostat cut them; ` +
                  'not along AP, which differs a little when the cutting angle is not 0)';
        table.appendChild(g);
      }
      const box = document.createElement('div'); box.className = 'anchorRow'; box.dataset.id = String(id); box.dataset.n = n;
      box.addEventListener('mouseenter', () => setHoverSection(String(id)));    // (that section brighter in 3D)
      box.addEventListener('mouseleave', () => setHoverSection(null));
      const row = document.createElement('div'); row.className = 'arow2';
      const a = document.createElement('a');
      a.textContent = n; a.title = 'Go to section ' + n;
      a.addEventListener('click', () => select(String(id), true));
      const input = document.createElement('input');
      input.type = 'number'; input.step = '10'; input.title = `Section ${n}'s centre along anterior-posterior: µm from the atlas's front. ` +
        'Type a new place: the sections up to the next anchors are spaced evenly again.';
      input.addEventListener('change', () => { if (input.value !== '') sendEdit({ op: 'anchor_ap', number: n, value: +input.value, id: state.selected }); });
      const unit = document.createElement('span'); unit.className = 'dim'; unit.textContent = 'µm AP';
      const rm = document.createElement('button');
      rm.textContent = '✕'; rm.title = `Section ${n} no longer an anchor (the sections around it are spaced evenly again between the anchors left)`;
      rm.addEventListener('click', () => sendEdit({ op: 'anchor', number: n, on: false, id: state.selected }));
      row.append(a, input, unit, rm);
      const range = document.createElement('input');
      range.type = 'range'; range.step = '1'; range.className = 'apSlider';
      range.title = `Slide section ${n} along anterior-posterior (left: toward the front). It stays between the anchors either side ` +
                    'of it; the sections up to them are spaced evenly again as it goes. One Undo step for the whole slide. ' +
                    'While another section is selected, a click selects this anchor and leaves the slider where it is; a ' +
                    'click and drag selects it and slides it.';
      let gesture = null;
      const slide = () => {
        input.value = (+range.value).toFixed(0);
        sendEdit({ op: 'anchor_ap', number: n, value: +range.value, gesture, id: state.selected },
                 (last, op) => last.op === 'anchor_ap' && last.number === op.number && last.gesture === op.gesture ? (last.value = op.value, true) : false);
      };
      range.addEventListener('pointerdown', e => {
        if (state.selected === String(id)) { gesture = 'a' + (++gestureId); anchorSliding = n; return; }
        // (another section selected: the click selects this anchor and leaves the slider where it is; dragging on from
        // there slides it, by as much as the pointer moves: the thumb doesn't jump to the pointer)
        e.preventDefault(); select(String(id), true);
        const x0 = e.clientX, v0 = +range.value, pid = e.pointerId;
        let dragging = false;
        range.setPointerCapture(pid);
        const move = ev => {
          if (ev.pointerId !== pid) return;
          if (!dragging) {
            if (Math.abs(ev.clientX - x0) < 3) return;      // (a click's small wobble: not a drag)
            dragging = true; gesture = 'a' + (++gestureId); anchorSliding = n;
          }
          const span = Math.max(1, range.getBoundingClientRect().width - 14);   // (the thumb's centre travels the width less the thumb)
          const lo = +range.min, hi = +range.max;
          const v = Math.min(hi, Math.max(lo, Math.round(v0 + (ev.clientX - x0) * (hi - lo) / span)));
          if (v !== +range.value) { range.value = v; slide(); }
        };
        const up = ev => {
          if (ev.pointerId !== pid) return;
          range.removeEventListener('pointermove', move); range.removeEventListener('pointerup', up);
          range.removeEventListener('pointercancel', up);
          if (range.hasPointerCapture(pid)) range.releasePointerCapture(pid);
          gesture = null; anchorSliding = null;
        };
        range.addEventListener('pointermove', move); range.addEventListener('pointerup', up);
        range.addEventListener('pointercancel', up);
      });
      range.addEventListener('input', slide);
      range.addEventListener('change', () => { gesture = null; anchorSliding = null; });
      box.append(row, range);
      table.appendChild(box);
    }
  }
  // (the values: typed boxes not being typed in, sliders not being dragged)
  for (const [i, [n]] of list.entries()) {
    const box = table.querySelector(`.anchorRow[data-n="${n}"]`);
    if (!box) continue;
    const v = ap[String(n)], input = box.querySelector('input[type=number]'), range = box.querySelector('.apSlider');
    if (document.activeElement !== input) input.value = v !== undefined ? v.toFixed(0) : '';
    if (anchorSliding !== n && v !== undefined) {
      const [lo, hi] = apLimits(list, ap, i);
      range.min = Math.floor(Math.min(lo, v)); range.max = Math.ceil(Math.max(hi, v)); range.value = v;
    }
    const g = table.querySelector(`.gap[data-after="${list[i - 1]?.[0]}"]`);
    if (i > 0 && g) g.textContent = gaps.has(list[i - 1][0]) ? `${gaps.get(list[i - 1][0]).toFixed(1)} µm apart each` : '';
  }
  markAnchorHere();
  $('anchClear').disabled = !list.length;
  // Same scale for all anchors: kept in the Section Assembler, so that Undo and Redo put it back too (unchecked by itself whenever
  // an anchor's size differs from the Scale setting); the Scale sliders follow it (showScaleMode)
  $('sameScale').checked = st.same_scale !== false;
  $('sameScaleRow').hidden = !list.length;
  showScaleMode(st);
  // Same cutting angle for all anchors: likewise
  $('sameAngle').checked = st.same_angle !== false;
  $('sameAngleRow').hidden = !list.length;
  showAngleMode(st);
  // along AP the anchors decide once there are any (Move all along AP gives way to their own places; the spacing, to
  // the anchors' own, once there are two)
  const row = key => $('g_' + key).closest('.arow');
  row('ap_shift').hidden = list.length > 0;
  row('spacing').hidden = list.length > 1;
  const spacingLabel = document.querySelector('label[for="g_spacing"]');
  if (spacingLabel) spacingLabel.textContent = list.length === 1 ? 'Section spacing, on from the anchor (µm)' : 'Section spacing (µm)';
  $('apNote').hidden = !list.length;
  if (document.activeElement !== $('anchorsHold')) $('anchorsHold').checked = st.anchors_hold !== false;
}
$('anchAuto').addEventListener('click', () => {
  const a = (editState && editState.anchors) || [];
  if (a.length && !confirm(`Replace the anchors (${a.join(', ')}) with ones at 1/6, 1/2 and 5/6 of the stack?\n\nNothing moves (Undo brings the old ones back).`)) return;
  sendEdit({ op: 'auto_anchors', id: state.selected });
});
$('anchClear').addEventListener('click', () => {
  const a = (editState && editState.anchors) || [];
  if (!a.length || !confirm(`Clear the anchors (${a.join(', ')})?\n\nThe sections go back to even spacing along AP, at the Section spacing setting, about the middle section; nothing moves left-right or up-down (Undo brings the anchors and their spacing back).`)) return;
  sendEdit({ op: 'clear_anchors', id: state.selected });
});
$('sameScale').addEventListener('change', () => {
  const box = $('sameScale'), sizes = (editState && editState.anchor_scale) || {};
  const differ = Object.values(sizes).some(v => v.some(x => Math.abs(x - 100) > 1e-6));
  if (box.checked && differ) {
    // (one scale for every section again: the average of the anchors' own)
    const g = editState.globals, ids = Object.keys(sizes);
    const avg = i => ids.reduce((t, a) => t + g[i ? 'scale_y' : 'scale_x'] * sizes[a][i] / 100, 0) / ids.length;
    if (!confirm(`One scale for every section again: the average of the anchors', ${avg(0).toFixed(1)}% left-right and ` +
                 `${avg(1).toFixed(1)}% dorsal-ventral?\n\nThe sections are resized about their own centres (Undo brings the ` +
                 'anchors\' own scales back).')) { box.checked = false; return; }
  }
  sendEdit({ op: 'anchors_same_scale', on: box.checked, id: state.selected });
  showScaleMode(editState);
});
$('sameAngle').addEventListener('change', () => {
  const box = $('sameAngle'), tilts = (editState && editState.anchor_angle) || {};
  const ids = Object.keys(tilts);
  if (box.checked && Object.values(tilts).some(v => v.some(x => Math.abs(x) > 1e-6))) {
    // (one cutting angle for every section again: the average of the anchors' own)
    const g = editState.globals;
    const avg = i => ids.reduce((t, a) => t + g[i ? 'azimuth' : 'altitude'] + tilts[a][i], 0) / ids.length;
    if (!confirm(`One cutting angle for every section again: the average of the anchors', ${avg(0).toFixed(2)}° up-down and ` +
                 `${avg(1).toFixed(2)}° left-right?\n\nThe sections are turned about their own centres (Undo brings the ` +
                 'anchors\' own angles back).')) { box.checked = false; return; }
  }
  sendEdit({ op: 'anchors_same_angle', on: box.checked, id: state.selected });
  showAngleMode(editState);
});
$('secAnchor').addEventListener('click', () => {
  const on = !(editState && editState.section && editState.section.anchor);
  sendEdit({ op: 'anchor', on, id: state.selected });
});
// Adjust alone (the 2D bar, beside ★ Anchor): the selected anchor moved on its own, as any section, until another section is
// selected (or it is clicked off). The 2D bar's badge says so (view2d.js showMode).
function setAlone(on) {
  state.alone = on && state.selected !== null ? String(state.selected) : null;
  $('secAlone').classList.toggle('on', state.alone !== null);
  drawCut();
}
$('secAlone').addEventListener('click', () => setAlone(state.alone === null || String(state.alone) !== String(state.selected)));
window.addEventListener('sectionselected', () => { if (state.alone !== null && String(state.alone) !== String(state.selected)) setAlone(false); });
$('anchorsHold').addEventListener('change', () => sendEdit({ op: 'anchors_hold', on: $('anchorsHold').checked, id: state.selected }));
$('undoBtn').addEventListener('click', undo);
$('redoBtn').addEventListener('click', redo);

// ---- Load transforms…: other transforms of this stack (the Section Assembler asks which, in its window) ------------------
// Sections whose pieces were moved in Step 4 after these transforms (or the cells that came with them) were made: said
// under the transforms' name, and red ticks on the section slider (scene3d.js), until their transforms are saved again
function showPiecesNote(p) {
  const el = $('piecesNote'), t = (p && p.transforms) || [], c = (p && p.cells) || [];
  const list = a => (a.length > 12 ? a.slice(0, 12).join(', ') + ` and ${a.length - 12} more` : a.join(', '));
  const parts = [];
  if (t.length) parts.push(`the transforms of section${t.length > 1 ? 's' : ''} ${list(t)}`);
  if (c.length) parts.push(`the cells of section${c.length > 1 ? 's' : ''} ${list(c)}`);
  el.hidden = !parts.length;
  el.textContent = parts.length ? 'Pieces were moved in Step 4 after ' + parts.join(' and ') + ' were made: check ' +
    (t.length ? 'their alignment' : '') + (t.length && c.length ? ' and ' : '') + (c.length ? 'detect their cells again' : '') + '.' : '';
  el.title = 'Step 4 moved, hid or removed pieces of these sections\' tissue since. Their transforms stop being listed once saved again.';
  setStaleSections((p && p.ids) || []);
}
function showTransformsFolder(name, path) {
  $('tfFolder').textContent = !name ? '' : name.endsWith(' (from scratch)') ? 'Transforms: none (started from scratch)' : 'Transforms: ' + name;
  $('tfFolder').title = path || '';
}
export async function startTransforms() {
  try {
    const r = await (await fetch('transforms')).json();
    $('loadTfBtn').hidden = !r.available;
    $('closeBtn').hidden = !r.can_close;
    showTransformsFolder(r.folder, r.path);
    showPiecesNote(r.pieces);
  } catch (e) {}
}
$('loadTfBtn').addEventListener('click', async () => {        // (edits not saved: that window asks to save or discard them, before loading)
  $('loadTfBtn').disabled = true;
  $('alignStatus').textContent = "Choose the transforms in the Section Assembler's window…"; $('alignStatus').className = 'astatus';
  say('transforms', 'Loading other transforms…', { sub: 'Choose them in the Section Assembler’s window' });
  try { await fetch('transforms/load', { method: 'POST', body: '{}' }); } catch (e) { $('loadTfBtn').disabled = false; unsay('transforms'); }
});
// ---- Close: the Section Assembler's Step 6 window closes as its own X does (asking there first about unsaved work); once
// it has, main.js's banner says so ---------------------------------------------------------------------------------------
$('closeBtn').addEventListener('click', async () => {
  state.closingOnPurpose = true;
  $('alignStatus').textContent = (editState && editState.dirty) || cellsUnsaved
    ? 'Closing: your work is not saved, so the Section Assembler asks first, in its window.' : 'Closing…';
  $('alignStatus').className = 'astatus changed';
  try { await fetch('close', { method: 'POST', body: '{}' }); } catch (e) {}
  setTimeout(() => { state.closingOnPurpose = false; }, 60000);     // (answered Cancel: a later loss is not this close)
});
export function onTransforms(msg) {            // (the sections' new places came just before, as 'matrices')
  $('loadTfBtn').disabled = false; unsay('transforms');
  if (msg.folder) {
    state.planeFrame = msg.frame;
    showTransformsFolder(msg.folder, msg.path);
    showPiecesNote(msg.pieces);
    unfitViews(); forgetServerCut(); refreshCut(); drawCut();
  } else if (msg.message) { $('alignStatus').textContent = msg.message; $('alignStatus').className = 'astatus changed'; }
  askState();
}
// ---- Save as…: the transforms (a folder) and the cells (a .csv) beside the JPX, their name chosen here (the Section Assembler checks it as it is typed) ----
let saveReplaces = null;                          // (the name for which the button says Replace)
let saveCheck = null, saveCheckN = 0, saveTimer = 0;
async function checkSaveName() {
  const n = ++saveCheckN, name = $('saveName').value;
  let st = null;
  try {
    st = await (await fetch('edit', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                      body: JSON.stringify({ op: 'save_check', name, id: state.selected }) })).json();
  } catch (e) {}
  if (n !== saveCheckN) return null;                // (typed on since)
  const c = st && st.check, msg = $('saveMsg');
  saveCheck = c || null;
  if (!c) { msg.textContent = st && st.error ? st.error : 'Not connected to the Section Assembler.'; msg.className = 'bad'; }
  else if (c.error) { msg.textContent = c.error; msg.className = 'bad'; }
  else { msg.textContent = c.note || ''; msg.className = c.note ? 'warn' : ''; }
  $('saveWrites').textContent = c && c.writes ? c.writes : '';
  $('saveOk').textContent = c && c.exists && !c.error ? 'Replace' : 'Save';
  $('saveOk').disabled = !c || !!c.error;
  saveReplaces = c && c.exists && !c.error ? name : null;
  return c;
}
$('saveBtn').addEventListener('click', () => {
  const st = editState || {};
  $('saveName').value = st.save_name || '';
  $('saveWhere').textContent = st.save_dir ? 'In ' + st.save_dir : '';
  $('saveMsg').textContent = ''; $('saveMsg').className = ''; $('saveWrites').textContent = '';
  $('saveDlg').showModal();
  $('saveName').select();
  checkSaveName();
});
$('saveName').addEventListener('input', () => { clearTimeout(saveTimer); saveTimer = setTimeout(checkSaveName, 200); });
$('saveCancel').addEventListener('click', () => $('saveDlg').close());
$('saveForm').addEventListener('submit', async e => {
  e.preventDefault();
  clearTimeout(saveTimer);
  const told = saveReplaces === $('saveName').value, c = await checkSaveName();
  if (!c || c.error || (c.exists && !told)) return;   // (Enter before the button said Replace: it says so now, and waits)
  $('saveDlg').close();
  $('alignStatus').textContent = 'Saving…'; $('alignStatus').className = 'astatus';
  saveWrites = c.writes || '';
  say('save', 'Saving…', { sub: 'Don’t close the Section Assembler until this says Saved.' });
  sendEdit({ op: 'save', name: $('saveName').value, replace: c.exists, id: state.selected });
});
// Set distance between sections (atlas_step5.attach_respace): the JPX's distance changed in place, every section staying where it
// is in the atlas; offered: the average distance as the sections are placed now, or a value typed
let respaceInfo = null;
async function getRespace() {
  try { const r = await fetch('spacing', { cache: 'no-store' }); return r.ok ? await r.json() : null; } catch (e) { return null; }
}
const um = v => (+v).toLocaleString(undefined, { maximumFractionDigits: 2 });
function respaceChoice() {
  const avg = $('respaceAvg').checked && respaceInfo && respaceInfo.average;
  return avg ? Math.round(respaceInfo.average * 100) / 100 : +$('respaceValue').value;
}
function respaceCheck() {
  const v = respaceChoice(), ok = respaceInfo && !respaceInfo.error && v >= 1 && v < 10000 && Math.abs(v - respaceInfo.now) > 1e-6;
  $('respaceOk').disabled = !ok;
}
$('respaceBtn').addEventListener('click', async () => {
  respaceInfo = await getRespace();
  const i = respaceInfo;
  if (!i || !i.available) { alert('Not connected to the Section Assembler, or it is not editing these transforms.'); return; }
  $('respaceText').textContent = `Filename: ${i.jpx || 'the JPX'}\nCurrent setting: ${um(i.now)} µm between sections`;
  const hasAvg = i.average !== null && i.average !== undefined;
  $('respaceAvgLabel').textContent = hasAvg ? `Set new value to current average distance ${um(i.average)} µm` :
                                              'Set new value to current average distance (needs two sections)';
  $('respaceAvg').disabled = !hasAvg;
  $('respaceAvg').checked = hasAvg; $('respaceTyped').checked = !hasAvg;
  $('respaceValue').value = hasAvg ? Math.round(i.average * 10) / 10 : i.now;
  $('respaceWarn').textContent = i.error ? '' :
    'File will be modified IN PLACE: only the distance is altered, images are not touched. Every section ' +
    'stays where it is in the atlas: Step 6\'s saved transforms and unsaved edits are changed to fit, and so is the project.' +
    (i.theirs && i.theirs.length ? `\n\nNeuroInfo's own transforms are not changed, and won't fit the new distance: ${i.theirs.join(', ')}.` : '') +
    '\n\nCells exported before keep the old distance: export them again.';
  $('respaceMsg').textContent = i.error || ''; $('respaceMsg').className = i.error ? 'bad' : '';
  respaceCheck();
  $('respaceDlg').showModal();
});
for (const id of ['respaceAvg', 'respaceTyped']) $(id).addEventListener('change', respaceCheck);
$('respaceValue').addEventListener('input', () => { $('respaceTyped').checked = true; respaceCheck(); });
$('respaceCancel').addEventListener('click', () => $('respaceDlg').close());
$('respaceForm').addEventListener('submit', async e => {
  e.preventDefault();
  const v = respaceChoice();
  $('respaceOk').disabled = true; $('respaceMsg').className = ''; $('respaceMsg').textContent = 'Changing it…';
  let j = null;
  try {
    j = await (await fetch('spacing', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ um: v }) })).json();
  } catch (err) { j = { error: 'The Section Assembler did not answer.' }; }
  if (j.error) { $('respaceMsg').textContent = j.error; $('respaceMsg').className = 'bad'; respaceCheck(); return; }
  $('respaceDlg').close();
  $('respaceNow').textContent = `${um(j.now)} µm`;
  $('alignStatus').textContent = 'Distance between sections changed: ' + (j.done || []).join('; '); $('alignStatus').className = 'astatus';
  askState();
});
$('restoreBtn').addEventListener('click', () => sendEdit({ op: 'restore', id: state.selected }));
$('discardBtn').addEventListener('click', () => sendEdit({ op: 'discard', id: state.selected }));
$('secReset').addEventListener('click', () => sendEdit({ op: 'reset_section', id: state.selected }));
$('secRot').addEventListener('change', () => sendEdit({ op: 'set_section', id: state.selected, rotation: +$('secRot').value }));
$('secX').addEventListener('change', () => sendEdit({ op: 'set_section', id: state.selected, shift_x: +$('secX').value }));
$('secY').addEventListener('change', () => sendEdit({ op: 'set_section', id: state.selected, shift_y: +$('secY').value }));

// the mouse in the 2D view, whichever is held still, atlas or picture (view2d.js passes its pointer events here first)
let editDrag = null;
export function startEditDrag(e) {              // true: this press edits the section (else view2d.js pans)
  if (!inFrame() || !state.editOK || state.selected === null || e.ctrlKey || e.button !== 0 || cellsMode()) return false;
  // (Level's preview showing this section: the drag adjusts the estimate's correction for it instead: level.js)
  const row = levelRowToEdit(state.selected);
  if (row) beginLevelTweak(row);
  const pivot = row ? levelPivot(row) : editState && editState.section && editState.section.pivot;
  // (a drag on the section moves it; outside its outline, or with Shift, it turns it: fewer trips to the Shift key)
  editDrag = { id: state.selected, rotate: (e.shiftKey || !overSection(e)) && !!pivot, last: viewPoint(e), pivot, gesture: 'd' + (++gestureId), row };
  return true;
}
export const editDragging = () => editDrag !== null;
// The arrow keys: the selected section nudged by du, dv (um on the screen; v is down), as a drag would move it (Atlas aligned to
// images: the atlas goes the arrow's way) (Level's preview showing it: its correction). A key held down is one Undo step. False: nothing to nudge (not
// editable, no section, or C / D open).
let nudgeGesture = null;
export function nudgeSection(du, dv, repeat) {
  if (!inFrame() || !state.editOK || state.selected === null || cellsMode()) return false;
  if (!aligned()) {                              // (the same distance, in um, the way that arrow points on the picture)
    const [p, q] = sectionMotion([0, 0], [du, dv]), f = Math.hypot(du, dv) / (Math.hypot(q[0] - p[0], q[1] - p[1]) || 1);
    du = (q[0] - p[0]) * f; dv = (q[1] - p[1]) * f;
  }
  const row = levelRowToEdit(state.selected);
  if (row) {
    if (!repeat) beginLevelTweak(row);
    tweakLevel(row, 0, du, dv);
    return true;
  }
  if (!repeat || !nudgeGesture) nudgeGesture = 'k' + (++gestureId);
  sendEdit({ op: 'move', id: state.selected, du, dv, gesture: nudgeGesture },
           (last, op) => last.op === 'move' && last.gesture === op.gesture ? (last.du += op.du, last.dv += op.dv, true) : false);
  return true;
}
export function endEditDrag() { editDrag = null; }
export function moveEditDrag(e) {
  const p = viewPoint(e), d = editDrag;
  if (d.id !== state.selected) return;           // (Page Up / Down during the drag: it does not go on with the new section)
  const [m0, m1] = sectionMotion(d.last, p);
  if (d.rotate) {
    const a0 = Math.atan2(m0[1] - d.pivot[1], m0[0] - d.pivot[0]), a1 = Math.atan2(m1[1] - d.pivot[1], m1[0] - d.pivot[0]);
    let deg = (a1 - a0) * 180 / Math.PI; if (deg > 180) deg -= 360; if (deg < -180) deg += 360;
    if (d.row) tweakLevel(d.row, deg, 0, 0);
    else sendEdit({ op: 'rotate', id: state.selected, deg, gesture: d.gesture },
             (last, op) => last.op === 'rotate' && last.gesture === op.gesture ? (last.deg += op.deg, true) : false);
  } else if (d.row) {
    tweakLevel(d.row, 0, m1[0] - m0[0], m1[1] - m0[1]);
  } else {
    sendEdit({ op: 'move', id: state.selected, du: m1[0] - m0[0], dv: m1[1] - m0[1], gesture: d.gesture },
             (last, op) => last.op === 'move' && last.gesture === op.gesture ? (last.du += op.du, last.dv += op.dv, true) : false);
  }
  d.last = p;
}
// (turning: a round arrow, white edged in black so that it shows on any picture; its middle is the hot spot)
const TURN_CURSOR = 'url("data:image/svg+xml;utf8,' + encodeURIComponent(
  '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">' +
  '<g fill="none" stroke-linecap="round" stroke-linejoin="round">' +
  '<path d="M19 12a7 7 0 1 1-2.05-4.95" stroke="#000" stroke-width="4.5"/><path d="M19 4v4.5h-4.5" stroke="#000" stroke-width="4.5"/>' +
  '<path d="M19 12a7 7 0 1 1-2.05-4.95" stroke="#fff" stroke-width="2"/><path d="M19 4v4.5h-4.5" stroke="#fff" stroke-width="2"/>' +
  '</g></svg>') + '") 12 12, alias';
export function updateCutCursor(e, panning = false) {
  if (editDrag) { cut.style.cursor = editDrag.rotate ? TURN_CURSOR : 'move'; return; }     // (what the drag under way does)
  if (cellsMode()) { cut.style.cursor = panning ? 'grabbing' : 'crosshair'; return; }       // (a rectangle; over a cell: view2d.js)
  cut.style.cursor = panning ? 'grabbing' : !inFrame() || !state.editOK || state.selected === null ? 'grab' : e.ctrlKey ? 'grab'
    : e.shiftKey || !overSection(e) ? TURN_CURSOR : 'move';
}
