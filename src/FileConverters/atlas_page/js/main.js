// Step 6's page (served by atlas_view3d): the sections placed in the atlas in 3D around a see-through brain, the selected
// one beside it in 2D with the atlas cut along its plane, and editing of the atlas registration. Everything it shows
// comes from the Section Assembler; changes arrive as server-sent events (/events).
//
//   state.js    what the modules share (the selected section, the 2D frame, whether editing is available)
//   scene3d.js  the 3D view, the sections, selecting
//   gpucut.js   the atlas cut drawn on the graphics card (2D panel and 3D borders)
//   view2d.js   the 2D panel: picture, cut, zoom / pan, region names, its bar
//   edit.js     editing the registration (left panel's alignment box, the section's fields, drag / Shift-drag)
//   detect.js   cell detection (left panel's Cell detection, cells in 2D and 3D, loading _points.csv files)
//   sagittal.js the 2D panel's sagittal and horizontal views: ribbons of the sections, side by side along the brain, and their plane in 3D
//   ribbons.js  its ribbons in more detail when zoomed in
//   level.js    Level the sections (the top bar's Level sections…: the strip charts over the 3D view, Apply)
//   tiles.js    the 2D panel's sharper pictures as tiles (detection's channel; the normal view's colour picture)
//   main.js     this: the left panel, the keyboard, the server's events, starting up
//
// The modules import each other in a circle; that is fine as long as module top level only builds its own things and
// adds listeners: everything that calls across modules runs from here, after all of them are loaded.
import { $, state, cellsMode, levelOpen } from './state.js';
import { sections, borders, addSections, firstViewOnce, applyVisibility, setMatrix, select, step,
         setView, draw, resize, loadScene, reloadShell, updateSectionBar, placeAnchorArrows, selectFromServer, sliderSteps } from './scene3d.js';
import { gpu, loadGpu } from './gpucut.js';
import { aligned, drawCut, refreshCut, unfitViews, forgetServerCut, cutAlpha } from './view2d.js';
import { askState, undo, redo, startTransforms, onTransforms, nudgeSection } from './edit.js';
import { startDetect, onDetectEvent, cancelGauge, reloadRunCells, cellsFollow, stopPreview, deleteSelectedCells, forgetCellSelection,
         folderCells, stopAdding } from './detect.js';
import { startTabs, onPaused } from './tabs.js';
import { startFrameTiles, onFrameReady } from './tiles.js';
import { startChannels, onLevels } from './channels.js';
import './poswin.js';                          // (the Position window: Rotation, Shift, Reset)
import { onLevelEvent, startLevel } from './level.js';
import { moveCut, unfitRibbonViews } from './sagittal.js';
import { onRibbonReady, onRibbonStage } from './ribbons.js';

window.pageStarted = true;                     // (every module arrived: index.html's watchdog need not reload the page)
try { sessionStorage.removeItem('pageReloads'); } catch (e) {}

// the panel's sections fold up each on its own; all start folded (index.html). C (finding cells) needs the panel's height:
// opening it folds A and B, and opening B folds C. C and D (the cells found) are the two ways of working with cells, one at
// a time: opening either folds the other (D: no preview runs; C's preview starts and stops with C). While C or D is open
// the atlas fill is off (the cells show plainly); with both folded it is put back as it was before. Opening C or D with no
// section selected selects the middle one, so the 2D panel opens with a section in it
let fillBeforeCells = null;
function setFill(on) { if ($('fill').checked !== on) { $('fill').checked = on; $('fill').dispatchEvent(new Event('change')); } }
function cellsPanelToggled(box, other) {
  if (box.open) {
    other.open = false;
    $('alignBox').open = false;                    // (C and D edit cells, not the alignment: B, and leveling, close)
    if (levelOpen()) $('lcClose').click();
    if (fillBeforeCells === null) { fillBeforeCells = $('fill').checked; setFill(false); }
    if (state.selected === null && !state.ribbons) {
      const ids = sliderSteps().filter(id => sections.has(id));             // (in stack order; those that are in)
      if (ids.length) select(ids[Math.floor((ids.length - 1) / 2)], true);
    }
  } else if (!$('detectBox').open && !$('cellsBox').open && fillBeforeCells !== null) {
    setFill(fillBeforeCells); fillBeforeCells = null;
  }
}
$('detectBox').addEventListener('toggle', () => {
  if ($('detectBox').open) { $('viewFold').open = false; $('alignBox').open = false; }
  cellsPanelToggled($('detectBox'), $('cellsBox'));
});
$('cellsBox').addEventListener('toggle', () => cellsPanelToggled($('cellsBox'), $('detectBox')));
$('alignBox').addEventListener('toggle', () => { if ($('alignBox').open) $('detectBox').open = $('cellsBox').open = false; });
// (leveling moves sections: C and D fold when it opens)
$('levelBtn').addEventListener('click', () => setTimeout(() => { if (levelOpen()) $('detectBox').open = $('cellsBox').open = false; }, 0));
for (const id of ['brainOp', 'secOp', 'every', 'only', 'borders3d']) $(id).addEventListener('input', applyVisibility);
document.querySelectorAll('button[data-view]').forEach(b => b.addEventListener('click', () => setView(b.dataset.view)));

// the keyboard: ← → (and ↑ ↓) step through the sections, Ctrl+Z undoes an atlas edit (with C or D open, a cell edit),
// Ctrl+Y (or Ctrl+Shift+Z) redoes it; with C or D open Delete removes the selected cells and Esc unselects them
window.addEventListener('keydown', e => {
  if (e.key === 'Escape') { cancelGauge(); stopAdding(); if (cellsMode()) forgetCellSelection(); }
  // Page Up / Down with a slider or a number box last used: still the previous / next section. (A slider would take them for its own
  // big steps: one of B's anchors slid along AP, its arrow with it.) Left first, so that a number just typed goes to the section
  // it was typed for, and the arrow keys then move the new section, not the slider
  if ((e.key === 'PageUp' || e.key === 'PageDown') && ['range', 'number'].includes(e.target.type) && !e.target.closest('dialog')) {
    e.target.blur(); step(e.key === 'PageUp' ? -1 : 1); e.preventDefault(); return;
  }
  if (e.target.tagName === 'INPUT' && e.target.type !== 'checkbox' && e.target.type !== 'range') return;
  if (e.target.tagName === 'SELECT') return;
  if (e.target.closest && e.target.closest('dialog')) return;        // (Save as…: its keys are its own)
  const k = e.key.toLowerCase();
  // (C or D open: Undo and Redo are the cells', and Delete removes the selected cells: detect.js)
  const can = state.editOK || cellsMode();
  if ((e.ctrlKey || e.metaKey) && can && (k === 'y' || (k === 'z' && e.shiftKey))) { redo(); e.preventDefault(); return; }
  if ((e.ctrlKey || e.metaKey) && k === 'z' && can) { undo(); e.preventDefault(); return; }
  if ((e.key === 'Delete' || e.key === 'Backspace') && cellsMode()) { deleteSelectedCells(); e.preventDefault(); return; }
  if (e.target.closest && e.target.closest('#alignBox')) return;     // (arrow keys on its sliders move the slider only)
  // Page Up / Down: the previous / next section. The arrows nudge the selected section, 5 um (Shift: 50 um), as in step 4
  // (jpx_aligner.py's NUDGE_UM); where there is nothing to nudge (not editable, or C / D open) they step instead.
  if (e.key === 'PageUp') { step(-1); e.preventDefault(); return; }
  if (e.key === 'PageDown') { step(1); e.preventDefault(); return; }
  const arrow = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
  if (!arrow) return;
  if (state.ribbons) { moveCut(arrow[0] + arrow[1] < 0 ? -1 : 1, e.shiftKey); e.preventDefault(); return; }
  const um = e.shiftKey ? NUDGE_BIG_UM : NUDGE_UM;
  if (!nudgeSection(arrow[0] * um, arrow[1] * um, e.repeat)) step(arrow[0] + arrow[1] < 0 ? -1 : 1);
  e.preventDefault();
});
const NUDGE_UM = 5, NUDGE_BIG_UM = 50;

window.addEventListener('resize', () => {
  try { const saved = parseFloat(localStorage.getItem(DIVIDER_KEY)); if (Number.isFinite(saved)) setTwodWidth(saved); } catch (e) {}
  unfitViews(); unfitRibbonViews(); resize();
});

// the divider between the 3D and 2D views: the 2D panel's share of the width, from 20% up to where the 3D view keeps room
// for its settings panel and Undo / Save side by side (560 px, or half a small window); remembered in this browser
const DIVIDER_KEY = 'atlas3d.twodWidth';
function setTwodWidth(pct) {
  const keep3d = Math.min(560, window.innerWidth / 2);
  pct = Math.max(20, Math.min(100 - keep3d / window.innerWidth * 100, pct));
  document.documentElement.style.setProperty('--twod', pct.toFixed(2) + '%');
  return pct;
}
try { const saved = parseFloat(localStorage.getItem(DIVIDER_KEY)); if (Number.isFinite(saved)) setTwodWidth(saved); } catch (e) {}
{
  const divider = $('divider');
  let dragging = false, pct = null;
  divider.addEventListener('pointerdown', e => {
    dragging = true;
    try { divider.setPointerCapture(e.pointerId); } catch (err) {}
    divider.classList.add('dragging'); document.body.classList.add('resizing'); e.preventDefault();
  });
  divider.addEventListener('pointermove', e => {
    if (!dragging) return;
    pct = setTwodWidth((window.innerWidth - e.clientX) / window.innerWidth * 100);
    resize();                                    // (the 3D view's size, and the 2D panel redrawn: its start view too)
  });
  const end = () => {
    if (!dragging) return;
    dragging = false; divider.classList.remove('dragging'); document.body.classList.remove('resizing');
    if (pct !== null) try { localStorage.setItem(DIVIDER_KEY, String(pct)); } catch (e) {}
  };
  divider.addEventListener('pointerup', end);
  divider.addEventListener('pointercancel', end);
}
resize();
borders.material.opacity = cutAlpha();

// the Section Assembler's news
const events = new EventSource('events');
events.onmessage = e => {
  const msg = JSON.parse(e.data);
  if (msg.kind.startsWith('detect')) onDetectEvent(msg);
  else if (msg.kind === 'level') onLevelEvent(msg);
  else if (msg.kind === 'frame_ready') onFrameReady(msg);
  else if (msg.kind === 'ribbon_ready') onRibbonReady(msg);
  else if (msg.kind === 'ribbon_stage') onRibbonStage(msg);
  else if (msg.kind === 'levels') onLevels(msg);
  else if (msg.kind === 'reload') loadScene();
  else if (msg.kind === 'add') {
    addSections(msg.sections, () => { placeAnchorArrows(); applyVisibility(); updateSectionBar(); });   // (scene3d: also kept for a loadScene that is under way)
    placeAnchorArrows();
    $('busy').style.display = 'none';
    firstViewOnce();
    applyVisibility();
    updateSectionBar();
  }
  else if (msg.kind === 'matrices') {
    for (const [id, m] of Object.entries(msg.m)) { const s = sections.get(id); if (s) setMatrix(s.mesh, m); }
    placeAnchorArrows();                         // (the anchors' arrows go with their sections)
    cellsFollow(Object.keys(msg.m));             // (and the cells' 3D dots)
    if (state.ribbons) drawCut();               // (its ribbons)
    else if (state.selected !== null && msg.m[state.selected]) {
      if (gpu.ready) setMatrix(borders, msg.m[state.selected]);        // (drawn here: always where the section is)
      else if (!aligned()) setMatrix(borders, msg.m[state.selected]);  // (the old borders move with it until the new cut arrives)
      drawCut();                                 // (aligned: the picture moves in the still atlas)
      refreshCut();
    }
    window.movesReceived = (window.movesReceived || 0) + 1;
    draw();
  } else if (msg.kind === 'select') selectFromServer(msg.id);
  else if (msg.kind === 'transforms') { onTransforms(msg); if (msg.folder) reloadRunCells().then(folderCells); }
  else if (msg.kind === 'atlas') onAtlasChanged(msg);
};
// another atlas chosen in the Section Assembler's Settings: its brain, and its regions for the cuts and names (the sections stay)
function onAtlasChanged(msg) {
  $('status').textContent = msg.error ? `The atlas chosen in Settings couldn't be read: ${msg.error}`
                                      : 'The atlas chosen in Settings is shown.';
  reloadShell();
  forgetServerCut(); refreshCut();                 // (the server's cuts, if they are what is shown)
  if (gpu.ready || !msg.error) loadGpu();
}
// The whole scene is fetched each time the news connects (at the start, and again after a lost connection reconnects): news
// sent before that, or while it was away, would otherwise be missed for good (a section that never comes). The server
// listens before it says it is connected, so nothing falls between the two.
let everConnected = false;
// Lost: after a moment without the news coming back (a blip reconnects at once), the page is greyed out and blocked under
// a "Disconnected" banner (#disconnected), so that no edits are made that would go nowhere; the browser keeps retrying.
let lostTimer = 0;
const showDisconnected = on => {
  state.disconnected = on;
  if (on && state.closingOnPurpose) {            // (closed by the page's own Close button: edit.js)
    document.querySelector('#disconnected .dcBanner').innerHTML = '<div class="dcTitle">Closed</div>' +
      '<div class="dcText">The Section Assembler\'s Step 6 is closed. You can close this tab.</div>';
  }
  $('disconnected').hidden = !on;
};
events.onerror = () => {
  $('status').textContent = 'Not connected to the Section Assembler (closed?).';
  if (!everConnected) { everConnected = true; loadScene(); }       // (no news at all: what there is, once)
  if (!lostTimer) lostTimer = setTimeout(() => { lostTimer = 0; if (events.readyState !== EventSource.OPEN) showDisconnected(true); }, 1500);
};
for (const type of ['keydown', 'keyup', 'wheel', 'pointerdown', 'mousedown', 'click', 'contextmenu'])   // (nothing gets past it)
  window.addEventListener(type, e => {
    if (state.disconnected && !(e.target.closest && e.target.closest('.dcBanner'))) { e.stopPropagation(); e.preventDefault(); }
  }, { capture: true, passive: false });
events.onopen = () => {
  clearTimeout(lostTimer); lostTimer = 0;
  if (state.disconnected) { showDisconnected(false); askState(); startLevel(); }   // (back: the editor's state afresh)
  everConnected = true;
  $('status').textContent = 'Drag to turn, right-drag to pan, wheel to zoom. Click a section to select it, outside the brain to hide its highlight; PgUp/PgDn step through them.';
  loadScene();
};
loadGpu();
askState();
startTransforms();
onPaused(on => { if (on) stopPreview(); });
startTabs();
startDetect();
startFrameTiles();
startChannels();
startLevel();
