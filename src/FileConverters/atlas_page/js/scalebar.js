// Scale bars for the 3D and 2D views: a bar of a round length (1, 2 or 5 times a power of ten) about 100 px long, with its
// length written beside it. Each view calls setScaleBar(element, um per CSS pixel) whenever it redraws.

const TARGET_PX = 100;

export function barFor(umPerPx) {                 // {um, px, label} for a view showing umPerPx um in a CSS pixel
  const raw = umPerPx * TARGET_PX, p = 10 ** Math.floor(Math.log10(raw)), m = raw / p;
  const um = (m >= 5 ? 5 : m >= 2 ? 2 : 1) * p;
  const num = x => String(parseFloat(x.toPrecision(3)));
  const label = um >= 1000 ? num(um / 1000) + ' mm' : um >= 1 ? num(um) + ' µm' : num(um * 1000) + ' nm';
  return { um, px: um / umPerPx, label };
}

export function setScaleBar(el, umPerPx) {        // el: a .scaleBar div; no bar (hidden) when the scale is not known
  if (!el) return;
  if (!(umPerPx > 0) || !isFinite(umPerPx)) { el.hidden = true; return; }
  const { px, label } = barFor(umPerPx);
  el.hidden = false;
  if (!el.firstChild) el.innerHTML = '<span class="label"></span><span class="line"></span>';
  const [text, line] = el.children;
  if (text.textContent !== label) text.textContent = label;
  line.style.width = Math.round(px) + 'px';
}
