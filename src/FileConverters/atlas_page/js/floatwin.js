// A floating window over the 2D view, opened by a toolbar button (Position: poswin.js; Atlas): dragged by its title,
// see-through until the mouse is over it (page.css .floatWin), hidden with the 2D panel. Its place and whether it is open
// are kept in this browser. Channels (channels.js) is its own, older, version of the same.
import { $ } from './state.js';

// win, head, btn, close: ids. key: the localStorage prefix (key + 'Pos', key + 'Open'). defaultOpen: the first time.
// corner: where it first appears in the 2D view ('topleft' | 'bottomleft'); after: the id of a window it then goes just
// right of, along the top, when that one is open (else at the top left). shownWith: an element id whose hidden
// attribute it follows (shown only while that is), or null.
export function floatWin({ win, head, btn, close, key, defaultOpen = false, corner = 'topleft', after = null, shownWith = null }) {
  const W_ = $(win), host = $('cutHost'), POS_KEY = key + 'Pos', OPEN_KEY = key + 'Open';
  let open = defaultOpen;
  try { const v = localStorage.getItem(OPEN_KEY); if (v !== null) open = v === '1'; } catch (e) {}

  function place(pos) {                          // (page coordinates, kept inside the browser window)
    const W = window.innerWidth, H = window.innerHeight, w = W_.offsetWidth, h = W_.offsetHeight;
    if (!pos) { try { pos = JSON.parse(localStorage.getItem(POS_KEY)); } catch (e) {} }
    const r = host.getBoundingClientRect();
    const prev = after && $(after);
    const x0 = prev && !prev.hidden ? prev.getBoundingClientRect().right + 8 : r.left + 10;
    let [x, y] = pos && Number.isFinite(pos.x) ? [pos.x, pos.y]
               : [x0, corner === 'bottomleft' ? r.bottom - h - 10 : r.top + 10];
    x = Math.max(0, Math.min(W - w, x)); y = Math.max(0, Math.min(Math.max(0, H - h), y));
    W_.style.left = `${x}px`; W_.style.top = `${y}px`;
  }
  function sync() {
    const show = open && !(shownWith && $(shownWith).hidden);
    const was = !W_.hidden;
    W_.hidden = !show;
    $(btn).classList.toggle('on', open);
    if (show && !was) place();
  }
  function setOpen(o) {
    open = o;
    try { localStorage.setItem(OPEN_KEY, o ? '1' : '0'); } catch (e) {}
    sync();
  }
  $(btn).addEventListener('click', () => setOpen(!open));
  $(close).addEventListener('click', () => setOpen(false));
  const h = $(head);
  let start = null;
  h.addEventListener('pointerdown', e => {
    if (e.target.closest('button')) return;
    start = [e.clientX, e.clientY, W_.offsetLeft, W_.offsetTop]; h.setPointerCapture(e.pointerId); W_.classList.add('dragging');
  });
  h.addEventListener('pointermove', e => { if (start) place({ x: start[2] + e.clientX - start[0], y: start[3] + e.clientY - start[1] }); });
  const end = () => {
    if (!start) return;
    start = null; W_.classList.remove('dragging');
    try { localStorage.setItem(POS_KEY, JSON.stringify({ x: W_.offsetLeft, y: W_.offsetTop })); } catch (e) {}
  };
  h.addEventListener('pointerup', end); h.addEventListener('pointercancel', end);
  if (shownWith) new MutationObserver(sync).observe($(shownWith), { attributes: true, attributeFilter: ['hidden'] });
  window.addEventListener('resize', () => { if (!W_.hidden) place(); });
  // (the 2D panel opened: placed again, now that it has a size to start from)
  new MutationObserver(() => { if (!W_.hidden && document.body.classList.contains('split')) place(); })
    .observe(document.body, { attributes: true, attributeFilter: ['class'] });
  sync();
  return { setOpen, sync };
}
