// What the page's modules share. Modules can read each other's exports but not assign them, so anything one module
// changes and others read lives here, in one object.
export const $ = id => document.getElementById(id);

export const state = {
  selected: null,       // the selected section's id, or null
  waiting: null,        // a section stepped to whose picture is not in yet (scene3d's goTo), or null
  planeFrame: null,     // the stack's shared frame (scene.json 'frame'): {m: 16 numbers, row by row, atlas -> (u, v, w);
                        // box: [u0, v0, u1, v1], the brain's extent in it}. The 2D view draws each section in its OWN
                        // plane's frame (view2d.js sectionFrame); only the box (the window) is taken from this
  editOK: true,         // false once the Section Assembler says editing is not available here (POST /edit: 503)
  ribbons: null,        // 'sagittal' or 'horizontal': the 2D panel shows that ribbon view (sagittal.js) instead of the selected section
  alone: null,          // the anchor being adjusted on its own (the 2D bar's Adjust alone), or null: off again when another
                        // section is selected (edit.js)
};

// Leveling is on while its chart is open (the top bar's Level sections…, level.js): a drag in the 2D view then moves only
// that section, anchors too, and the 2D view shows a cross hair.
export const levelOpen = () => !$('levelChart').hidden;
// C or D open (finding cells, or the cells found): the 2D view edits cells instead of the section's alignment (a drag
// moves a cell, Delete removes the selected ones, Undo and Redo are the cells'; detect.js), and the section's Rotation,
// Shift and anchor tools are hidden (edit.js)
export const cellsMode = () => $('detectBox').open || $('cellsBox').open;
// A drag, Rotation, Shift or Reset of the selected section moves it alone (an anchor does not carry its neighbours)
export const movesAlone = () => levelOpen() || (state.alone !== null && String(state.alone) === String(state.selected));

// The atlas overlay's Opacity slider. Up to KNEE (its starting value) it scales the overlay's own see-through colours (the
// fill is faint, the borders nearly solid); from there to 100% everything goes on to fully opaque. An overlay pixel of alpha
// a shows with  mix(a * scale, 1, boost).
export const OPACITY_KNEE = 0.85;
export function overlayOpacity() {
  const s = Math.max(0, Math.min(1, +$('cutOp').value / 100));
  return { scale: Math.min(s, OPACITY_KNEE), boost: s <= OPACITY_KNEE ? 0 : (s - OPACITY_KNEE) / (1 - OPACITY_KNEE) };
}
