// The 2D panel's floating windows (floatwin.js), opened from its toolbar:
// - Position: the selected section's Rotation and Shift as numbers, Reset, and how far it is off the anchors' line (user,
//   2026-12-07: rarely typed, so out of the toolbar). The boxes are wired in edit.js, as before. Shown only while the
//   toolbar's button is (#secEdit: a section selected that can be edited, C and D folded). Closed at first.
// - Atlas: the overlay's regions, images aligned to the atlas or the atlas to the images, Fill, Opacity (view2d.js wires
//   them). Open at first.
import { floatWin } from './floatwin.js';

// (first places, until moved: along the top of the 2D view, Atlas at the left and Position beside it)
floatWin({ win: 'atlasWin', head: 'atlasHead', btn: 'atlasBtn', close: 'atlasClose', key: 'atlas3d.atlasWin', defaultOpen: true });
floatWin({ win: 'posWin', head: 'posHead', btn: 'posBtn', close: 'posClose', key: 'atlas3d.posWin', shownWith: 'secEdit',
           after: 'atlasWin' });
