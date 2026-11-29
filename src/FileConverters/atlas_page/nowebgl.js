// (before anything else: without WebGL the 3D view cannot start, and the page says so rather than staying blank)
window.addEventListener('DOMContentLoaded', () => {
  const c = document.createElement('canvas');
  if (c.getContext('webgl2') || c.getContext('webgl')) return;
  const div = document.createElement('div');
  div.id = 'noWebGL'; div.className = 'warn';
  div.innerHTML = '<b>!</b>No WebGL: the 3D view cannot be shown';
  div.title = 'This browser has WebGL turned off, or no graphics driver it can use, so neither the 3D view nor the ' +
    'atlas drawing can run.\n\nTry: Chrome or Edge, with "Use graphics acceleration when available" on (Settings > ' +
    'System), an up-to-date graphics driver, or another computer. Remote Desktop sessions sometimes have no WebGL.';
  document.body.appendChild(div);
  document.getElementById('busy').textContent = '';
});
