// Editing the atlas registration (atlas_edit, through POST /edit): the Section Assembler owns the numbers; every edit
// goes there, comes back as the new state, and the sections it moved arrive as 'matrices' like any other change.
// Moves and turns are sent at most one at a time: what the pointer does meanwhile is added up and sent next.
//
// The left panel's "Atlas alignment (all sections)" (the shared settings), the 2D bar's Undo, the top right's #editBar
// (Save, whether anything is unsaved, restoring autosaved edits) and the 2D bar's fields for the selected section; the mouse in the atlas-aligned 2D view: drag moves the section, Shift-drag
// turns it about its centre (Ctrl- or right-drag pans: view2d.js).
import { $, state } from './state.js';
import { aligned, viewPoint, cut, unfitViews, forgetServerCut, refreshCut, drawCut } from './view2d.js';

const GLOBALS = [
  ['altitude', 'Cutting angle, up-down (°)', -15, 15, 0.05], ['azimuth', 'Cutting angle, left-right (°)', -15, 15, 0.05],
  ['scale_x', 'Scale left-right (%)', 80, 160, 0.1], ['scale_y', 'Scale dorsal-ventral (%)', 80, 160, 0.1],
  ['ap_shift', 'Move all along AP (µm)', -2000, 2000, 5], ['spacing', 'Section spacing (µm)', 10, 150, 0.5]];
let editState = null, gestureId = 0;
const fmt = (v, step) => (+v).toFixed(step < 0.1 ? 2 : step < 1 ? 1 : 0);
(function buildAlignBox() {
  const box = $('alignRows');
  for (const [key, label, lo, hi, step] of GLOBALS) {
    const row = document.createElement('div'); row.className = 'arow';
    row.innerHTML = `<label for="g_${key}">${label}</label><div class="pair"><input id="g_${key}" type="range" min="${lo}" max="${hi}" step="${step}">` +
                    `<input id="n_${key}" type="number" step="${step}"></div>`;
    box.appendChild(row);
    const range = row.querySelector('input[type=range]'), num = row.querySelector('input[type=number]');
    let slideGesture = null;
    range.addEventListener('pointerdown', () => { slideGesture = 'g' + (++gestureId); });   // (a whole slide is one undo step)
    range.addEventListener('input', () => { num.value = fmt(range.value, step); sendGlobal(key, +range.value, slideGesture); });
    range.addEventListener('change', () => { slideGesture = null; });
    num.addEventListener('change', () => { if (num.value !== '') sendGlobal(key, +num.value, null); });
  }
})();

// one request at a time; later values of the same kind replace waiting ones, moves and turns add up
let editBusy = false, editQueue = [];
function sendEdit(op, merge) {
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
      if (status === 503) { state.editOK = false; for (const id of ['alignBox', 'editBar', 'secEdit', 'undoGroup']) $(id).hidden = true; return; }
      if (st.error) { $('alignStatus').textContent = st.error; $('alignStatus').className = 'astatus bad'; return; }
      showEditState(st, op.id);
    })
    .catch(e => { $('alignStatus').textContent = 'Not connected: ' + e.message; })
    .finally(() => { editBusy = false; kickEdits(); });
}
const sendGlobal = (key, value, gesture) =>
  sendEdit({ op: 'global', key, value, gesture, id: state.selected }, (last, op) =>
    last.op === 'global' && last.key === op.key && last.gesture === op.gesture ? (last.value = op.value, true) : false);
export const askState = () => sendEdit({ op: 'state', id: state.selected },     // (stepping fast: only the newest is asked)
  (last, op) => last.op === 'state' ? (last.id = op.id, true) : false);
export const undo = () => sendEdit({ op: 'undo', id: state.selected });

function showEditState(st, forId) {
  if (forId !== state.selected) st = Object.assign({}, st, { section: editState && editState.section });  // (an answer about a section left since)
  editState = st;
  for (const [key, , , , step] of GLOBALS) {
    const v = st.globals[key], range = $('g_' + key), num = $('n_' + key);
    if (document.activeElement !== range) range.value = v;
    if (document.activeElement !== num) num.value = fmt(v, step);
  }
  $('undoBtn').disabled = !st.can_undo;
  const status = $('alignStatus');
  if (st.dirty) { status.textContent = 'Changed: not saved yet'; status.className = 'astatus changed'; status.title = ''; }
  else if (st.saved_to) { status.textContent = 'Saved to ' + st.saved_to.split(/[\\/]/).pop(); status.className = 'astatus'; status.title = st.saved_to; }
  else { status.textContent = "NeuroInfo's registration, unchanged"; status.className = 'astatus'; status.title = ''; }
  $('restoreBar').hidden = !st.pending_restore;
  $('restoreWhen').textContent = st.pending_restore || '';
  // unsaved edits kept from other transforms of this stack: offered back when those are loaded (Load transforms…)
  const other = st.elsewhere || [];
  $('elsewhere').hidden = !other.length;
  $('elsewhere').textContent = other.length ? 'Also unsaved: your edits on ' +
    other.map(e => `${e.name} (${e.time})`).join(', ') + '. To get them back: Load transforms…, choose that folder, then Restore them.' : '';
  const s = st.section;
  $('secEdit').hidden = !s;
  if (s) {
    if (document.activeElement !== $('secRot')) $('secRot').value = s.rotation.toFixed(2);
    if (document.activeElement !== $('secX')) $('secX').value = s.shift_x.toFixed(1);
    if (document.activeElement !== $('secY')) $('secY').value = s.shift_y.toFixed(1);
    $('secReset').disabled = !s.changed;
  }
}
$('undoBtn').addEventListener('click', undo);

// ---- Load transforms…: other transforms of this stack (the Section Assembler asks which, in its window) ------------------
function showTransformsFolder(name, path) {
  $('tfFolder').textContent = name ? 'Transforms: ' + name : '';
  $('tfFolder').title = path || '';
}
export async function startTransforms() {
  try {
    const r = await (await fetch('transforms')).json();
    $('loadTfBtn').hidden = !r.available;
    showTransformsFolder(r.folder, r.path);
  } catch (e) {}
}
$('loadTfBtn').addEventListener('click', async () => {
  if (editState && editState.dirty && !confirm('Your atlas edits are not saved. Load other transforms anyway?\n\n' +
      '(The edits are kept aside: when these transforms are loaded again, you are offered them back.)')) return;
  $('loadTfBtn').disabled = true;
  $('alignStatus').textContent = "Choose the transforms in the Section Assembler's window…"; $('alignStatus').className = 'astatus';
  try { await fetch('transforms/load', { method: 'POST', body: '{}' }); } catch (e) { $('loadTfBtn').disabled = false; }
});
export function onTransforms(msg) {            // (the sections' new places came just before, as 'matrices')
  $('loadTfBtn').disabled = false;
  if (msg.folder) {
    state.planeFrame = msg.frame;
    showTransformsFolder(msg.folder, msg.path);
    unfitViews(); forgetServerCut(); refreshCut(); drawCut();
  } else if (msg.message) { $('alignStatus').textContent = msg.message; $('alignStatus').className = 'astatus changed'; }
  askState();
}
// ---- Save transforms as…: a folder beside the JPX, its name chosen here (the Section Assembler checks it as it is typed) ----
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
  else if (c.exists) { msg.textContent = 'This folder exists (saved here before): saving replaces its transform files.'; msg.className = 'warn'; }
  else { msg.textContent = ''; msg.className = ''; }
  $('saveOk').textContent = c && c.exists && !c.error ? 'Replace' : 'Save';
  $('saveOk').disabled = !c || !!c.error;
  return c;
}
$('saveBtn').addEventListener('click', () => {
  const st = editState || {};
  $('saveName').value = st.save_name || '';
  $('saveSuffix').textContent = st.save_suffix || '_transforms';
  $('saveWhere').textContent = st.save_dir ? 'In ' + st.save_dir : '';
  $('saveMsg').textContent = ''; $('saveMsg').className = '';
  $('saveDlg').showModal();
  $('saveName').select();
  checkSaveName();
});
$('saveName').addEventListener('input', () => { clearTimeout(saveTimer); saveTimer = setTimeout(checkSaveName, 200); });
$('saveCancel').addEventListener('click', () => $('saveDlg').close());
$('saveForm').addEventListener('submit', async e => {
  e.preventDefault();
  clearTimeout(saveTimer);
  const c = await checkSaveName();
  if (!c || c.error) return;
  $('saveDlg').close();
  $('alignStatus').textContent = 'Saving the transforms (one file per section)…'; $('alignStatus').className = 'astatus';
  sendEdit({ op: 'save', name: $('saveName').value, replace: c.exists, id: state.selected });
});
$('restoreBtn').addEventListener('click', () => sendEdit({ op: 'restore', id: state.selected }));
$('discardBtn').addEventListener('click', () => sendEdit({ op: 'discard', id: state.selected }));
$('secReset').addEventListener('click', () => sendEdit({ op: 'reset_section', id: state.selected }));
$('secRot').addEventListener('change', () => sendEdit({ op: 'set_section', id: state.selected, rotation: +$('secRot').value }));
$('secX').addEventListener('change', () => sendEdit({ op: 'set_section', id: state.selected, shift_x: +$('secX').value }));
$('secY').addEventListener('change', () => sendEdit({ op: 'set_section', id: state.selected, shift_y: +$('secY').value }));

// the mouse in the atlas-aligned 2D view (view2d.js passes its pointer events here first)
let editDrag = null;
export function startEditDrag(e) {              // true: this press edits the section (else view2d.js pans)
  if (!aligned() || !state.editOK || state.selected === null || e.ctrlKey || e.button !== 0) return false;
  const pivot = editState && editState.section && editState.section.pivot;
  editDrag = { rotate: e.shiftKey && !!pivot, last: viewPoint(e), pivot, gesture: 'd' + (++gestureId) };
  return true;
}
export const editDragging = () => editDrag !== null;
export function endEditDrag() { editDrag = null; }
export function moveEditDrag(e) {
  const p = viewPoint(e), d = editDrag;
  if (d.rotate) {
    const a0 = Math.atan2(d.last[1] - d.pivot[1], d.last[0] - d.pivot[0]), a1 = Math.atan2(p[1] - d.pivot[1], p[0] - d.pivot[0]);
    let deg = (a1 - a0) * 180 / Math.PI; if (deg > 180) deg -= 360; if (deg < -180) deg += 360;
    sendEdit({ op: 'rotate', id: state.selected, deg, gesture: d.gesture },
             (last, op) => last.op === 'rotate' && last.gesture === op.gesture ? (last.deg += op.deg, true) : false);
  } else {
    sendEdit({ op: 'move', id: state.selected, du: p[0] - d.last[0], dv: p[1] - d.last[1], gesture: d.gesture },
             (last, op) => last.op === 'move' && last.gesture === op.gesture ? (last.du += op.du, last.dv += op.dv, true) : false);
  }
  d.last = p;
}
export function updateCutCursor(e, panning = false) {
  cut.style.cursor = panning ? 'grabbing' : !aligned() || !state.editOK ? 'grab' : e.ctrlKey ? 'grab' : e.shiftKey ? 'alias' : 'move';
}
