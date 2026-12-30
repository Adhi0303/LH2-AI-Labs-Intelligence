const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const wait = ms => new Promise(done => setTimeout(done, ms));

async function api(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(typeof body.detail === 'string' ? body.detail : 'Check both fields and try again.');
    error.answered = true;
    throw error;
  }
  return body;
}

// Times are stored in UTC and shown in the reader's own time zone.
for (const time of $$('time'))
  time.textContent = new Date(time.dateTime).toLocaleString(undefined, {dateStyle: 'medium', timeStyle: 'short'});

// Help panel
const help = $('#help');
if (help) {
  $$('[data-help]').forEach(b => b.addEventListener('click', () => help.showModal()));
  help.addEventListener('click', e => { if (e.target === help || e.target.closest('[data-close]')) help.close(); });
}

// Search and sort
const rows = $$('.results tbody tr');
$('.search')?.addEventListener('input', e => {
  const query = e.target.value.trim().toLowerCase();
  let shown = 0;
  for (const row of rows) { row.hidden = !row.textContent.toLowerCase().includes(query); shown += !row.hidden; }
  $('#no-match').hidden = shown > 0;
});
$$('.results th button').forEach(button => button.addEventListener('click', () => {
  const header = button.closest('th'), column = header.cellIndex;
  const down = header.getAttribute('aria-sort') !== 'descending';
  $$('.results th').forEach(th => th.removeAttribute('aria-sort'));
  header.setAttribute('aria-sort', down ? 'descending' : 'ascending');
  const value = row => row.cells[column].dataset.sort;
  rows.sort((a, b) => value(a).localeCompare(value(b), undefined, {numeric: true}) * (down ? -1 : 1));
  $('.results tbody').append(...rows);
}));

const SLOW = 'GitHub is taking longer than usual to start a worker. You can leave this page: the company is saved, and its verdict will appear here and in the Sheet.';

// Check a company
const form = $('#check');
if (form) {
  const error = $('#check-error'), track = $('#track'), note = $('#track-note'), open = $('#track-open');
  const steps = $$('li', track);
  const show = current => {
    track.hidden = false;
    steps.forEach((step, i) => {
      step.className = i < current ? 'done' : i === current ? 'now' : '';
      if (i === current) step.setAttribute('aria-current', 'step'); else step.removeAttribute('aria-current');
    });
  };
  const watch = async (id, started = true) => {
    const began = Date.now();
    for (;;) {
      try {
        const company = await api('/api/companies/' + id);
        if (company.status === 'done' && company.verdict) {
          show(3);
          note.textContent = `${company.company}: ${company.verdict.toLowerCase()}, ${company.score} out of 12.`;
          open.href = '/companies/' + id; open.hidden = false;
          history.replaceState(null, '', '/');
          return;
        }
        if (company.status === 'failed') {
          track.hidden = true; error.hidden = false;
          error.textContent = `${company.company} could not be researched: ${company.error}`;
          return;
        }
        show(company.status === 'running' ? 1 : 0);
        note.textContent = company.status === 'running' ? `Reading public sources about ${company.company}. This usually takes about a minute.`
          : company.status === 'retry' ? 'The AI services are busy. The next run will try again.'
          : !started ? 'GitHub did not start a worker. The company is saved, and the next scheduled run will research it.'
          : Date.now() - began > 180000 ? SLOW : 'Starting a worker. This usually takes a minute or two.';
      } catch (problem) {
        if (problem.answered) { track.hidden = true; return; }
        note.textContent = 'Connection lost. Checking again.';
      }
      await wait(4000);
    }
  };
  form.addEventListener('submit', async e => {
    e.preventDefault();
    const button = $('button', form), data = Object.fromEntries(new FormData(form));
    error.hidden = open.hidden = true; button.disabled = true;
    try {
      const result = await api('/api/companies', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
      if (result.outcome === 'existing') {
        show(3);
        note.textContent = `${result.company} has already been researched.`;
        open.href = '/companies/' + result.id; open.hidden = false;
      } else {
        form.reset();
        history.replaceState(null, '', '/?watch=' + result.id); // so a refresh keeps following it
        watch(result.id, result.worker_started);
      }
    } catch (problem) {
      track.hidden = true; error.hidden = false;
      error.textContent = problem.answered ? problem.message : 'The server could not be reached. Try again.';
    }
    button.disabled = false;
  });
  const watched = new URLSearchParams(location.search).get('watch');
  if (/^[0-9a-f-]{36}$/.test(watched || '')) watch(watched);
}

// Run now: research every new or changed row in the Sheet
const run = $('#run');
if (run) {
  const status = $('#run-status');
  const follow = async id => {
    const began = Date.now();
    run.disabled = true;
    for (;;) {
      try {
        const now = await api('/api/runs/' + id);
        if (now.status === 'queued') status.textContent = Date.now() - began > 180000 ? 'GitHub is taking longer than usual to start a worker.' : 'Starting a worker. This usually takes a minute or two.';
        else if (now.status === 'running') {
          const finished = now.jobs.filter(j => ['done', 'failed', 'retry'].includes(j.status)).length;
          status.textContent = now.jobs.length ? `Researching: ${finished} of ${now.jobs.length} finished.` : 'Reading the Sheet.';
        } else if (!$('#track') || $('#track').hidden) return location.reload();
        else { run.disabled = false; status.textContent = 'Run finished. Refresh to see all results.'; return; }
      } catch { status.textContent = 'Connection lost. Checking again.'; }
      await wait(4000);
    }
  };
  run.addEventListener('click', async () => {
    run.disabled = true; status.textContent = 'Requesting a run.';
    try { follow((await api('/api/runs', {method: 'POST'})).id); }
    catch (problem) { run.disabled = false; status.textContent = problem.answered ? problem.message : 'The server could not be reached. Try again.'; }
  });
  if (run.dataset.active) follow(run.dataset.active);
}
