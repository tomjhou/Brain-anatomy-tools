// The atlas cut drawn here, on the graphics card: the label volume (labels.bin, 25 um, cropped to the brain) as a 3D
// integer texture, sampled by a shader at every pixel of a quad whose points map to atlas um (toAtlas). Borders are where
// a pixel's region (at the chosen level) differs from the next pixel's, so they are one screen pixel wide at any zoom; the
// brain's outline is where inside meets outside. Instant, so the cut follows scanning and live edits as they happen. The
// 2D panel draws it from the full volume; the 3D view from a copy at 50 um (one graphics-memory copy each). Until the
// volume is loaded, or without WebGL2, the server's cuts (view2d.js refreshCut) are used instead.
//
// Three r160 GLSL3: declare `out` / `in` and the fragment output yourself (no gl_FragColor, no varying).
import * as THREE from 'three';
import { planeMatrix } from './sagittal.js';
import { $, state, overlayOpacity } from './state.js';
import { outlineDark } from './tone.js';
import { borders, sections, applyVisibility, isAnchorId } from './scene3d.js';
import { aligned, pictureTransform, drawCut, forgetServerCut, refreshCut, cutAlpha } from './view2d.js';

export const gpu = { ready: false, header: null, labels: null, dims: null, origin: null };
// Fill: the brain tinted in one shade, but the ventricles (these divisions; as atlas_slice.VENTRICLE_DIVISIONS) left empty
const VENTRICLES = ['VL', 'V3', 'V4', 'AQ', 'c'];
const SHADE_ALPHA = (70 / 255).toFixed(4);
const CUT_VERTEX = `
  uniform mat4 toAtlas;
  out vec3 vAtlas;
  void main() { vAtlas = (toAtlas * vec4(position, 1.0)).xyz; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`;
const CUT_FRAGMENT = `
  precision highp float; precision highp int; precision highp usampler3D; precision highp usampler2D;
  uniform usampler3D labels; uniform usampler2D codes;
  uniform vec3 dims; uniform vec3 origin; uniform float voxel; uniform float stepv;
  uniform int level; uniform int fill; uniform float opacity; uniform float boost; uniform int thick; uniform int dark;
  in vec3 vAtlas;
  out highp vec4 fragColor;
  uint codeOf(uint l) { return l == 0u ? 0u : texelFetch(codes, ivec2(int(l), level), 0).r; }
  uint voxelAt(ivec3 j, ivec3 size) {
    return any(lessThan(j, ivec3(0))) || any(greaterThanEqual(j, size)) ? 0u : texelFetch(labels, j, 0).r;
  }
  // The label at p, found by a vote of the 8 voxels around p (each weighted as in trilinear interpolation, voted by region
  // at the shown level): borders then run smoothly between voxel centres instead of along voxel edges, where a plane across
  // the 25 um grid makes stairs and little hooks.  (stepv 2: the 50 um copy)
  uint labelAt(vec3 p) {
    vec3 q = p / voxel - origin;                              // (25 um voxels of the cropped volume; voxel j covers [j, j + 1))
    if (any(lessThan(q, vec3(0.0))) || any(greaterThanEqual(q, dims))) return 0u;
    vec3 t = q / stepv - 0.5;                                 // (texel centres at whole numbers)
    ivec3 i0 = ivec3(floor(t)), size = textureSize(labels, 0);
    vec3 f = t - vec3(i0);
    uint ls[8]; uint cs[8]; float ws[8];
    for (int k = 0; k < 8; k++) {
      ivec3 o = ivec3(k & 1, (k >> 1) & 1, (k >> 2) & 1);
      ls[k] = voxelAt(i0 + o, size); cs[k] = codeOf(ls[k]);
      vec3 w = mix(vec3(1.0) - f, f, vec3(o));
      ws[k] = w.x * w.y * w.z;
    }
    float best = -1.0; uint win = 0u;
    for (int k = 0; k < 8; k++) {
      float s = 0.0;
      for (int m = 0; m < 8; m++) if (cs[m] == cs[k]) s += ws[m];
      if (s > best) { best = s; win = ls[k]; }
    }
    return win;
  }
  void main() {
    vec3 dx = dFdx(vAtlas), dy = dFdy(vAtlas);
    uint l = labelAt(vAtlas), lx = labelAt(vAtlas + dx), ly = labelAt(vAtlas + dy);
    uint lxm = labelAt(vAtlas - dx), lym = labelAt(vAtlas - dy);
    uint c = codeOf(l);
    bool inside = l > 0u;
    bool rim = inside != (lx > 0u) || inside != (ly > 0u) || inside != (lxm > 0u) || inside != (lym > 0u);
    if (thick == 1 && !rim)                                   // (an anchor: the rim twice as wide, 2 pixels each side)
      rim = inside != (labelAt(vAtlas + 2.0 * dx) > 0u) || inside != (labelAt(vAtlas + 2.0 * dy) > 0u) ||
            inside != (labelAt(vAtlas - 2.0 * dx) > 0u) || inside != (labelAt(vAtlas - 2.0 * dy) > 0u);
    bool edge = c != codeOf(lx) || c != codeOf(ly);
    vec4 col = vec4(0.0);
    bool tissue = inside && texelFetch(codes, ivec2(int(l), 3), 0).r == 1u;   // (row 3: brain tissue, not ventricle)
    // (dark: for brightfield sections on a light background; tone.js. The same colours as atlas_slice.py's)
    if (fill == 1 && tissue) col = dark == 1 ? vec4(70.0 / 255.0, 85.0 / 255.0, 120.0 / 255.0, ${SHADE_ALPHA}) : vec4(0.86, 0.89, 0.96, ${SHADE_ALPHA});
    if (edge) col = dark == 1 ? vec4(20.0 / 255.0, 20.0 / 255.0, 20.0 / 255.0, 230.0 / 255.0) : vec4(1.0, 1.0, 1.0, 230.0 / 255.0);
    // (the brain's outline: orange on an anchor, as anchors are everywhere, else blue; user, 2026-12-30)
    if (rim) col = thick == 1 ? (dark == 1 ? vec4(190.0 / 255.0, 90.0 / 255.0, 0.0, 1.0) : vec4(1.0, 214.0 / 255.0, 102.0 / 255.0, 1.0))
                              : (dark == 1 ? vec4(30.0 / 255.0, 95.0 / 255.0, 210.0 / 255.0, 1.0) : vec4(91.0 / 255.0, 155.0 / 255.0, 1.0, 1.0));
    if (col.a > 0.0) col.a = mix(col.a * opacity, 1.0, boost);   // (state.js overlayOpacity)
    if (col.a <= 0.003) discard;
    fragColor = vec4(col.rgb * col.a, col.a);                  // (premultiplied)
  }`;
function cutMaterial() {
  return new THREE.ShaderMaterial({
    glslVersion: THREE.GLSL3, vertexShader: CUT_VERTEX, fragmentShader: CUT_FRAGMENT,
    uniforms: { labels: { value: null }, codes: { value: null }, dims: { value: new THREE.Vector3() },
                origin: { value: new THREE.Vector3() }, voxel: { value: 25 }, stepv: { value: 1 }, level: { value: 1 },
                fill: { value: 0 }, opacity: { value: 0.85 }, boost: { value: 0 }, thick: { value: 0 }, dark: { value: 0 }, toAtlas: { value: new THREE.Matrix4() } },
    transparent: true, premultipliedAlpha: true, depthWrite: false, side: THREE.DoubleSide,
    polygonOffset: true, polygonOffsetFactor: -2, polygonOffsetUnits: -2 });
}
function integerTexture3D(data, nx, ny, nz) {
  const t = new THREE.Data3DTexture(data, nx, ny, nz);
  t.format = THREE.RedIntegerFormat; t.type = THREE.UnsignedShortType; t.internalFormat = 'R16UI';
  t.minFilter = t.magFilter = THREE.NearestFilter; t.unpackAlignment = 1; t.needsUpdate = true;
  return t;
}
function setCutLook(mat) {
  const u = mat.uniforms;
  const lv = $('level').value;                   // (off: nothing drawn)
  u.level.value = Math.max(0, ['division', 'structure', 'substructure'].indexOf(lv));
  u.fill.value = $('fill').checked ? 1 : 0;
  u.dark.value = outlineDark() ? 1 : 0;
  u.thick.value = isAnchorId(state.selected) && !state.ribbons ? 1 : 0;      // (an anchor: the brain's outline orange and twice as thick)
  const o = overlayOpacity();
  u.opacity.value = lv === 'off' ? 0 : o.scale;
  u.boost.value = lv === 'off' ? 0 : o.boost;
}

// the 2D panel's layer: its own WebGL canvas over the picture's canvas, drawing one quad in the panel's view coordinates
const cutGL = $('cutGL');
let r2 = null, scene2 = null, cam2 = null, quad2 = null, mat2 = null, mat3 = null;

function useVolume(mat, data, nx, ny, nz, header, codeTex) {    // (a cut material's volume, replacing the one it had)
  mat.uniforms.labels.value?.dispose(); mat.uniforms.codes.value?.dispose();
  mat.uniforms.labels.value = integerTexture3D(data, nx, ny, nz);
  mat.uniforms.codes.value = codeTex();
  mat.uniforms.origin.value.set(...header.origin);
}

function serverBorders() {                       // (the 3D borders back to the server's pictures of the cut)
  if (borders.material === mat3) {
    borders.material = new THREE.MeshBasicMaterial({ transparent: true, depthWrite: false, side: THREE.DoubleSide,
      polygonOffset: true, polygonOffsetFactor: -2, polygonOffsetUnits: -2, opacity: cutAlpha() });
    borders.onBeforeRender = () => {};
  }
}

// The atlas volume, drawn here from then on. Called again when another atlas is chosen in Settings (the server's "atlas"
// event): the same renderer and materials get the new volume.
let gpuSeq = 0;
export async function loadGpu() {
  const seq = ++gpuSeq, again = !!r2;
  try {
    if (new URLSearchParams(location.search).has('nogpu'))
      throw Object.assign(new Error('turned off by ?nogpu in the address'), { webgl: true });
    const reply = await fetch('labels.json', { cache: 'no-store' });
    if (!reply.ok) throw new Error(await reply.text());          // (no atlas volume: the server's cuts say so too)
    const header = await reply.json();
    if (!header.dims) throw new Error('no atlas volume');
    const buf = await (await fetch('labels.bin', { cache: 'no-store' })).arrayBuffer();
    if (seq !== gpuSeq) return;                  // (another atlas chosen meanwhile: its load does the rest)
    const [nx, ny, nz] = header.dims;
    const labels = new Uint16Array(buf);
    if (labels.length !== nx * ny * nz) throw new Error('the atlas volume is not the size its header says');
    if (!r2) {
      try { r2 = new THREE.WebGLRenderer({ canvas: cutGL, alpha: true, antialias: false, premultipliedAlpha: true }); }
      catch (err) { throw Object.assign(err, { webgl: true }); }
      if (!r2.capabilities.isWebGL2) throw Object.assign(new Error('this browser has WebGL 1 only, not WebGL2'), { webgl: true });
      r2.setClearColor(0x000000, 0);
    }
    const n = header.labels, codes = new Uint16Array(n * 4);
    header.codes.forEach((row, lv) => row.forEach((c, i) => { codes[lv * n + i] = c; }));
    for (const [i, nm] of Object.entries(header.names))         // (row 3: 1 = brain tissue: tinted / filled; ventricles left empty)
      if (+i > 0 && +i < n && !VENTRICLES.includes(nm[0][0])) codes[3 * n + +i] = 1;
    const codeTex = () => { const t = new THREE.DataTexture(codes, n, 4, THREE.RedIntegerFormat, THREE.UnsignedShortType);
      t.internalFormat = 'R16UI'; t.minFilter = t.magFilter = THREE.NearestFilter; t.unpackAlignment = 1; t.needsUpdate = true; return t; };
    // 2D: the full volume
    if (!mat2) {
      mat2 = cutMaterial();
      mat2.depthTest = false; mat2.polygonOffset = false;
      scene2 = new THREE.Scene(); cam2 = new THREE.Camera();
      quad2 = new THREE.Mesh(new THREE.BufferGeometry(), mat2); quad2.frustumCulled = false; scene2.add(quad2);
      quad2.geometry.setIndex([0, 1, 2, 0, 2, 3]);
      quad2.geometry.setAttribute('position', new THREE.Float32BufferAttribute(new Float32Array(12), 3));
    }
    useVolume(mat2, labels, nx, ny, nz, header, codeTex);
    mat2.uniforms.dims.value.set(nx, ny, nz);
    // 3D: every other voxel each way (an eighth of the memory; the 3D view's sections are small on the screen)
    const hx = Math.ceil(nx / 2), hy = Math.ceil(ny / 2), hz = Math.ceil(nz / 2), half = new Uint16Array(hx * hy * hz);
    for (let z = 0, o = 0; z < hz; z++) for (let y = 0; y < hy; y++) {
      const row = ((2 * z) * ny + 2 * y) * nx;
      for (let x = 0; x < hx; x++) half[o++] = labels[row + 2 * x];
    }
    if (!mat3) { mat3 = cutMaterial(); mat3.uniforms.stepv.value = 2; }
    useVolume(mat3, half, hx, hy, hz, header, codeTex);
    mat3.uniforms.dims.value.set(nx, ny, nz);
    if (borders.material !== mat3) {
      borders.material.map?.dispose(); borders.material.dispose();
      borders.material = mat3;
      borders.onBeforeRender = () => { mat3.uniforms.toAtlas.value.copy(borders.matrixWorld); };
    }
    Object.assign(gpu, { ready: true, header, labels, dims: [nx, ny, nz], origin: header.origin });
    forgetServerCut();
    if (state.selected !== null || state.ribbons) placeGpuBorders();
    applyVisibility(); drawCut();
  } catch (e) {
    if (seq !== gpuSeq) return;
    if (again && !e.webgl) {                     // (another atlas that can't be read: the server's cuts say why)
      console.warn('The atlas could not be loaded:', e);
      gpu.ready = false; serverBorders(); forgetServerCut(); clearGpuCut(); applyVisibility(); refreshCut(); drawCut();
      return;
    }
    console.warn('The atlas is drawn by the server instead:', e);
    if (e.webgl) {                               // (the cuts still come, from the server: slower, and only when stepping stops)
      const w = $('gpuWarn');
      w.hidden = false;
      w.title = `The atlas cut is drawn by the Section Assembler instead of this browser (${e.message}).\n\n` +
        'It still shows, but about 0.2 s after each change: it will not keep up while you scan through the sections ' +
        'with the arrow keys or drag an edit.\n\nDrawing it here needs WebGL2: Chrome, Edge or Firefox, with graphics ' +
        'acceleration on and an up-to-date graphics driver.';
    }
    if (r2) { r2.dispose(); r2 = null; }
  }
}

export function placeGpuBorders() {             // (the 3D borders lie on the selected section's own square)
  const s = sections.get(state.selected); if (!s && !state.ribbons) return;
  borders.matrix.copy(state.ribbons ? planeMatrix() : s.mesh.matrix);     // (or on the ribbon view's plane)
  borders.matrixWorldNeedsUpdate = true;
  setCutLook(mat3);
}

export function restyleBorders() {               // (the 2D bar's level / fill / opacity changed: the 3D borders follow)
  if (gpu.ready) setCutLook(mat3); else borders.material.opacity = cutAlpha();
}

export function clearGpuCut() { if (r2 && !gpu.ready) r2.clear(); }
export function hideGpuCut() { if (r2) r2.clear(); }      // (no atlas in the 2D view at all: view2d.js, while leveling)

function viewToAtlasMatrix(s) {                  // 4x4: 2D view coordinates (x, y, 0, 1) -> atlas um, on the section's plane
  const [a, b, c, d, e, f] = pictureTransform(s), det = a * d - b * c;
  const G = new THREE.Matrix4().set(d / det, -c / det, 0, (c * f - d * e) / det,
                                    -b / det, a / det, 0, (b * e - a * f) / det,
                                    0, 0, 0, 0,
                                    0, 0, 0, 1);
  return new THREE.Matrix4().multiplyMatrices(s.mesh.matrix, G);
}

export function drawGpuCut(s, v, w, h, dpr) {
  // aligned: the whole panel as it shows now (view coordinates), not the stack's fixed window: view2d's holdSectionInView pans
  // the view when a cutting angle turns the frame, and the section (with its atlas) can leave that window (user, 2026-12-08).
  // Outside the volume the shader draws nothing.
  const rect = aligned() ? [-v.ox / v.k, -v.oy / v.k, (w - v.ox) / v.k, (h - v.oy) / v.k] : [0, 0, 1, s.aspect];
  drawGpuPlane(viewToAtlasMatrix(s), rect, v, w, h, dpr);
}
// the atlas cut along any plane: toAtlas, the view's coordinates (x, y, 0, 1) -> atlas um; rect: the part of the view to draw
export function drawGpuPlane(toAtlas, rect, v, w, h, dpr) {
  const [x0, y0, x1, y1] = rect, pos = quad2.geometry.attributes.position;
  pos.array.set([x0, y0, 0, x1, y0, 0, x1, y1, 0, x0, y1, 0]); pos.needsUpdate = true;
  mat2.uniforms.toAtlas.value.copy(toAtlas);
  setCutLook(mat2);
  cam2.projectionMatrix.set(2 * v.k / w, 0, 0, 2 * v.ox / w - 1,     // (view coordinates -> clip space, y down)
                            0, -2 * v.k / h, 0, 1 - 2 * v.oy / h,
                            0, 0, 0, 0,
                            0, 0, 0, 1);
  r2.setPixelRatio(dpr); r2.setSize(w, h, false);
  r2.render(scene2, cam2);
}

export function regionHere(s, u, t) {            // (the volume in this page: names without asking the server)
  const p = new THREE.Vector3(u, t, 0).applyMatrix4(s.mesh.matrix);
  return regionAtlas(p.x, p.y, p.z);
}
export function regionAtlas(x, y, z) {           // (at a place in the atlas, um)
  const p = { x, y, z };
  const [nx, ny, nz] = gpu.dims, [ox0, oy0, oz0] = gpu.origin;
  const ix = Math.floor(p.x / 25) - ox0, iy = Math.floor(p.y / 25) - oy0, iz = Math.floor(p.z / 25) - oz0;
  const inside = ix >= 0 && iy >= 0 && iz >= 0 && ix < nx && iy < ny && iz < nz;
  const label = inside ? gpu.labels[(iz * ny + iy) * nx + ix] : 0;
  const names = label ? gpu.header.names[String(label)] : null;
  return { atlas: [Math.round(p.x), Math.round(p.y), Math.round(p.z)], label,
           levels: names ? { division: names[0], structure: names[1], substructure: names[2] } : {} };
}
