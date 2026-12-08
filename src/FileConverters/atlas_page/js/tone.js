// The 2D view's look: Dark (a dark background and white atlas borders, for fluorescence sections) or Light (a white background
// and dark borders, for brightfield sections, e.g. thionin). The Atlas window's Display menu: Auto, Dark or Light (user,
// 2026-12-08; the background is the 2D view's only, body.lightBg in page.css; the 3D view stays as it is). Auto decides from
// the first section picture that comes: its tissue (the pixels that are not black: outside its outline a section is blanked) is
// brightfield if most of it is light. The choice is kept in the browser (localStorage). gpucut.js (the shader) and view2d.js (the
// server's picture, &tone=dark) ask outlineDark(); a change is announced with the window event 'outlinetone'.
import { $ } from './state.js';

const KEY = 'atlasOutlineTone';
const BRIGHT = 140;            // the tissue's median brightness (0-255) above which a section is taken for brightfield
let autoDark = null;           // Auto's finding: null until a picture has been looked at

function choice() { return $('lineTone').value; }          // 'auto' | 'fluor' | 'bright'

// brightfield: dark outlines on a light background
export function outlineDark() {
  const c = choice();
  return c === 'bright' || (c === 'auto' && autoDark === true);
}

function showAuto() {
  const opt = $('lineTone').querySelector('option[value="auto"]');
  opt.textContent = autoDark === null ? 'Auto' : `Auto (${autoDark ? 'light' : 'dark'})`;
}

function announce() {
  document.body.classList.toggle('lightBg', outlineDark());
  window.dispatchEvent(new Event('outlinetone'));
}

// A section's picture has come (scene3d.js): the first one decides Auto.
export function noteSectionImage(img) {
  if (autoDark !== null || !img || !img.width) return;
  try {
    const n = 96, c = document.createElement('canvas');
    c.width = c.height = n;
    const ctx = c.getContext('2d', { willReadFrequently: true });
    ctx.drawImage(img, 0, 0, n, n);
    const d = ctx.getImageData(0, 0, n, n).data, lum = [];
    for (let i = 0; i < d.length; i += 4) {
      if (d[i + 3] < 128 || Math.max(d[i], d[i + 1], d[i + 2]) <= 12) continue;      // (blank: outside the outline, or nothing there)
      lum.push(0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2]);
    }
    if (lum.length < 50) return;                     // (too little tissue to tell: the next picture decides)
    lum.sort((a, b) => a - b);
    autoDark = lum[lum.length >> 1] > BRIGHT;
  } catch (e) { return; }                            // (a picture that can't be read: the next one decides)
  showAuto();
  if (choice() === 'auto') announce();
}

try {                                                // (saved before the menu was Display: 'light' / 'dark' were the outlines')
  const saved = ({ light: 'fluor', dark: 'bright' })[localStorage.getItem(KEY)] || localStorage.getItem(KEY);
  if (['auto', 'fluor', 'bright'].includes(saved)) $('lineTone').value = saved;
} catch (e) {}
document.body.classList.toggle('lightBg', outlineDark());
$('lineTone').addEventListener('change', () => {
  try { localStorage.setItem(KEY, choice()); } catch (e) {}
  announce();
});
