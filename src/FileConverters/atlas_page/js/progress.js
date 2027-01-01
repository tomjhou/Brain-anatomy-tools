// The banner across the middle of the 3D view (#cellsBusy): what is under way that matters (saving, exporting, finding or loading
// cells), where it can't be missed (user, 2027-01-01: said only in the side panel, it was). One line per job; the side panel still says it too.
import { $ } from './state.js';

const DONE_MS = 6000;                  // how long "Saved: ..." stays; a problem stays until its ✕ is clicked
const jobs = new Map();                // key -> {el, title, sub, bar, track, timer}

function make(key) {
  const el = document.createElement('div'), head = document.createElement('div');
  const spin = document.createElement('span'), title = document.createElement('span'), x = document.createElement('button');
  const sub = document.createElement('div'), track = document.createElement('div'), bar = document.createElement('div');
  el.className = 'job'; head.className = 'jobHead'; spin.className = 'spin'; x.className = 'jobHide'; x.textContent = '✕';
  sub.className = 'jobSub'; track.className = 'jobTrack'; track.append(bar);
  head.append(spin, title, x); el.append(head, sub, track);
  const job = { el, title, sub, track, bar, x, timer: null };
  jobs.set(key, job); $('cellsBusy').append(el);
  return job;
}
// kind: 'busy' (a spinner, until said otherwise), 'done' (goes by itself) or 'bad' (stays until dismissed). sub: a smaller line under it;
// share: 0..1, a bar; onHide: a busy job can be hidden, and this is told
export function say(key, text, { kind = 'busy', sub = '', share = null, onHide = null } = {}) {
  const job = jobs.get(key) || make(key);
  clearTimeout(job.timer);
  job.el.className = 'job ' + kind;
  job.title.textContent = text;
  job.sub.textContent = sub; job.sub.hidden = !sub;
  job.track.hidden = share === null;
  if (share !== null) job.bar.style.width = `${Math.round(100 * share)}%`;
  job.x.hidden = kind !== 'bad' && !onHide;
  job.x.title = kind === 'bad' ? 'Close this message' : 'Hide this: it goes on, and the panel on the left still shows it';
  job.x.onclick = () => { unsay(key); if (onHide) onHide(); };
  if (kind === 'done') job.timer = setTimeout(() => unsay(key), DONE_MS);
  $('cellsBusy').hidden = false;
}
export function unsay(key) {
  const job = jobs.get(key);
  if (!job) return;
  clearTimeout(job.timer); job.el.remove(); jobs.delete(key);
  $('cellsBusy').hidden = !jobs.size;
}
