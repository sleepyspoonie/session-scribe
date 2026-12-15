/* Session Scribe UI. A static page that reads and edits the private data repo through
   GitHub's API with the visitor's own token. Nothing is stored anywhere but GitHub and
   this browser. */
(() => {
  'use strict';

  const CFG = window.SCRIBE_CONFIG || {};
  const memory = {};
  const store = {
    get(k) { try { return localStorage.getItem('scribe.' + k); } catch { return memory[k] ?? null; } },
    set(k, v) { try { localStorage.setItem('scribe.' + k, v); } catch { memory[k] = v; } },
    del(k) { try { localStorage.removeItem('scribe.' + k); } catch { delete memory[k]; } },
  };
  const auth = {
    owner: store.get('owner') || CFG.owner || '',
    repo: store.get('repo') || CFG.repo || '',
    branch: store.get('branch') || CFG.branch || 'main',
    token: store.get('token') || '',
  };
  const state = { campaigns: [], campaign: store.get('campaign'), user: null, settings: null };

  const STAGES = {
    recording: ['Recording', 'busy'],
    waiting: ['Recording ended', 'busy'],
    exporting: ['Exporting audio', 'busy'],
    transcribing: ['Transcribing', 'busy'],
    drafting: ['Writing synopsis', 'busy'],
    redraft: ['Redrafting', 'busy'],
    review: ['Ready for review', 'review'],
    approved: ['Approved', 'approved'],
    error: ['Needs attention', 'error'],
  };
  const BUSY = ['recording', 'waiting', 'exporting', 'transcribing', 'drafting', 'redraft'];
  const MODELS = ['claude-sonnet-5-5', 'claude-opus-5-5', 'claude-haiku-5-5'];
  const KINDS = ['Party', 'NPC', 'Place', 'Faction', 'Item', 'Spell', 'Creature', 'Event', 'Other'];

  // ---------- small helpers ----------
  const app = document.getElementById('app');
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === 'class') el.className = v;
      else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
      else if (k === 'html') el.innerHTML = v;
      else if (k === 'value') el.value = v;
      else el.setAttribute(k, v === true ? '' : v);
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return el;
  }
  function mount(...nodes) { app.replaceChildren(...nodes.filter(Boolean)); window.scrollTo(0, 0); }
  let toastTimer;
  function toast(msg, bad) {
    const t = document.getElementById('toast');
    t.textContent = msg; t.className = 'show' + (bad ? ' bad' : '');
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.className = ''; }, bad ? 6000 : 3000);
  }
  function badge(stage) {
    const [label, cls] = STAGES[stage] || [stage || 'Unknown', ''];
    return h('span', { class: 'badge ' + cls }, label);
  }
  // A session's number on a d20 face, like the app icon.
  function hex(n, stage, big) {
    const cls = STAGES[stage]?.[1] || '';
    return h('span', { class: 'hex ' + cls + (big ? ' big' : ''), 'aria-hidden': 'true' }, n === 0 ? '0' : String(n ?? '?'));
  }
  function excerptOf(text) {
    const flat = (text || '').replace(/^[-#>*\s]+/gm, '').replace(/\s+/g, ' ').trim();
    if (flat.length <= 150) return flat;
    const cut = flat.slice(0, 150);
    return cut.slice(0, cut.lastIndexOf(' ')) + '…';
  }
  function md(text) {
    return DOMPurify.sanitize(marked.parse(text || '', { breaks: false, gfm: true }));
  }
  function fmtDate(iso) {
    if (!iso) return '';
    const d = new Date(iso.length === 10 ? iso + 'T12:00:00' : iso);
    return isNaN(d) ? iso : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
  }
  function fmtWhen(iso) {
    const d = new Date(iso); return isNaN(d) ? '' : d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  }
  async function busy(button, fn) {
    const label = button.textContent; button.disabled = true; button.textContent = 'Working…';
    try { await fn(); } catch (e) { console.error(e); toast(e.message || String(e), true); }
    finally { button.disabled = false; button.textContent = label; }
  }
  const splitList = (s) => s.split(/[\s,]+/).map((x) => x.trim()).filter(Boolean);

  // ---------- GitHub ----------
  function b64encode(str) {
    const bytes = new TextEncoder().encode(str); let bin = '';
    for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    return btoa(bin);
  }
  function b64decode(b64) {
    const bin = atob(b64.replace(/\s/g, ''));
    return new TextDecoder().decode(Uint8Array.from(bin, (c) => c.charCodeAt(0)));
  }
  async function gh(path, opts = {}) {
    const res = await fetch('https://api.github.com' + path, {
      cache: 'no-store', ...opts,
      headers: { Accept: 'application/vnd.github+json', Authorization: 'Bearer ' + auth.token,
        'X-GitHub-Api-Version': '2022-11-28', ...(opts.headers || {}) },
    });
    if (!res.ok) {
      let msg = res.statusText;
      try { msg = (await res.json()).message || msg; } catch { /* not json */ }
      const err = new Error(res.status === 401 ? 'GitHub didn\'t accept the token. Sign in again.' : `GitHub: ${msg}`);
      err.status = res.status; throw err;
    }
    return res;
  }
  const contents = (p) => `/repos/${auth.owner}/${auth.repo}/contents/${p.split('/').map(encodeURIComponent).join('/')}`;
  async function getFile(path) {
    try {
      const j = await (await gh(contents(path) + '?ref=' + encodeURIComponent(auth.branch))).json();
      if (j.encoding === 'base64' && j.content) return { text: b64decode(j.content), sha: j.sha };
      if (j.size === 0) return { text: '', sha: j.sha };
      const raw = await gh(contents(path) + '?ref=' + encodeURIComponent(auth.branch), { headers: { Accept: 'application/vnd.github.raw' } });
      return { text: await raw.text(), sha: j.sha };
    } catch (e) { if (e.status === 404) return null; throw e; }
  }
  async function getJson(path, fallback) {
    const f = await getFile(path);
    return f ? { data: JSON.parse(f.text), sha: f.sha } : { data: fallback, sha: null };
  }
  async function putFile(path, text, sha, message) {
    const body = { message, content: b64encode(text), branch: auth.branch };
    if (sha) body.sha = sha;
    const j = await (await gh(contents(path), { method: 'PUT', body: JSON.stringify(body) })).json();
    return j.content.sha;
  }
  /** Read fresh, change, write; retry if someone else saved in between. */
  async function updateJson(path, mutate, message, fallback) {
    for (let i = 0; i < 4; i++) {
      const { data, sha } = await getJson(path, fallback);
      const next = (await mutate(structuredClone(data))) ?? data;
      try { await putFile(path, JSON.stringify(next, null, 2) + '\n', sha, message); return next; }
      catch (e) { if (e.status === 409 || e.status === 422) { await sleep(700 * (i + 1)); continue; } throw e; }
    }
    throw new Error('Someone else saved this at the same moment. Try again.');
  }

  // ---------- data ----------
  const cpath = (slug, rest) => `campaigns/${slug}/${rest}`;
  const spath = (slug, sid, rest) => `campaigns/${slug}/sessions/${sid}/${rest}`;

  async function loadBasics() {
    const [{ data: settings }, list] = await Promise.all([
      getJson('settings.json', {}),
      gh(contents('campaigns') + '?ref=' + encodeURIComponent(auth.branch)).then((r) => r.json()),
    ]);
    state.settings = settings;
    const dirs = list.filter((x) => x.type === 'dir').map((x) => x.name);
    state.campaigns = await Promise.all(dirs.map(async (slug) => {
      const { data } = await getJson(cpath(slug, 'campaign.json'), {});
      return { slug, name: data.name || slug, active: data.active !== false };
    }));
    if (!state.campaigns.find((c) => c.slug === state.campaign)) {
      state.campaign = settings.defaultCampaign && dirs.includes(settings.defaultCampaign) ? settings.defaultCampaign : dirs[0];
    }
    try { state.user = await (await gh('/user')).json(); } catch { state.user = null; }
    const sel = document.getElementById('campaign');
    state.campaigns.sort((a, b) => (b.active - a.active) || a.name.localeCompare(b.name));
    sel.replaceChildren(...state.campaigns.map((c) => h('option', { value: c.slug }, c.active ? c.name : `${c.name} (finished)`)),
      h('option', { value: '__new' }, '+ New campaign…'));
    sel.value = state.campaign; sel.hidden = false;
    sel.onchange = () => {
      if (sel.value === '__new') { sel.value = state.campaign; location.hash = '#/new'; return; }
      state.campaign = sel.value; store.set('campaign', sel.value); location.hash = '#/'; route();
    };
    document.getElementById('nav').hidden = false;
  }

  async function setStatus(slug, sid, changes, message) {
    const status = await updateJson(spath(slug, sid, 'status.json'), (st) => {
      const old = st.stage;
      Object.assign(st, changes);
      st.updatedAt = new Date().toISOString().replace(/\.\d+Z$/, '+00:00');
      if (st.stage !== old) (st.history = st.history || []).push({ stage: st.stage, at: st.updatedAt, by: state.user?.login });
      return st;
    }, message);
    await updateJson(cpath(slug, 'index.json'), (index) => {
      const prev = index.find((e) => e.id === status.id) || {};
      const entry = { ...prev, id: status.id, number: status.number, title: status.title, book: status.book, date: status.date, stage: status.stage, updatedAt: status.updatedAt };
      const rest = index.filter((e) => e.id !== status.id);
      rest.push(entry); rest.sort((a, b) => (b.number || 0) - (a.number || 0));
      return rest;
    }, `${slug}: index for ${sid}`, []);
    return status;
  }

  // ---------- views ----------
  function viewLogin(errorMsg) {
    document.getElementById('nav').hidden = true;
    const owner = h('input', { type: 'text', value: auth.owner, autocomplete: 'username' });
    const repo = h('input', { type: 'text', value: auth.repo });
    const token = h('input', { type: 'password', value: '', placeholder: 'github_pat_…', autocomplete: 'current-password' });
    const btn = h('button', { class: 'primary', type: 'submit' }, 'Sign in');
    const form = h('form', { class: 'panel', onsubmit: (e) => {
      e.preventDefault();
      busy(btn, async () => {
        auth.owner = owner.value.trim(); auth.repo = repo.value.trim(); auth.token = token.value.trim();
        await gh(`/repos/${auth.owner}/${auth.repo}`);
        store.set('owner', auth.owner); store.set('repo', auth.repo); store.set('token', auth.token);
        await loadBasics(); location.hash = '#/'; route();
      });
    } },
    h('h1', {}, 'Sign in'),
    h('p', { class: 'muted' }, 'This page reads and edits the private repo where your sessions live. You need to be a collaborator on that repo and paste a GitHub token that can read and write it. The token stays in this browser.'),
    errorMsg ? h('div', { class: 'callout error' }, errorMsg) : null,
    h('label', {}, 'Repo owner'), owner,
    h('label', {}, 'Data repo'), repo,
    h('label', {}, 'GitHub token'),
    h('p', { class: 'hint' }, 'Make one at GitHub → Settings → Developer settings → Fine-grained tokens. Give it access to just the data repo, with Contents set to "Read and write".'),
    token,
    h('div', { class: 'btns' }, btn));
    mount(form);
  }

  async function viewSessions() {
    const slug = state.campaign;
    const { data: index } = await getJson(cpath(slug, 'index.json'), []);
    const needs = index.filter((e) => e.stage === 'review' || e.stage === 'error');
    const working = index.filter((e) => BUSY.includes(e.stage));
    const done = index.filter((e) => e.stage === 'approved');

    const row = (e) => {
      const custom = e.title && e.title !== `Session ${e.number}` ? e.title : null;
      const status = e.stage !== 'approved' ? h('span', { class: 'status ' + (STAGES[e.stage]?.[1] || '') }, STAGES[e.stage]?.[0] || e.stage) : null;
      return h('a', { class: 'row', href: `#/s/${slug}/${e.id}`, 'aria-label': e.title || e.id },
        hex(e.number, e.stage),
        h('div', { class: 'grow' },
          custom ? h('div', { class: 'title' }, custom) : null,
          e.excerpt ? h('div', { class: 'excerpt' }, e.excerpt) : (!custom ? h('div', { class: 'title' }, e.title || e.id) : null),
          status || e.date ? h('div', { class: 'meta' }, status, e.date ? h('span', {}, fmtDate(e.date)) : null) : null));
    };

    const search = h('input', { type: 'search', placeholder: 'Find a session by number, name or what happened', 'aria-label': 'Find a session' });
    const archive = h('div');
    const drawArchive = () => {
      const q = search.value.trim().toLowerCase();
      const hits = done.filter((e) => !q || (e.title || '').toLowerCase().includes(q) || (e.excerpt || '').toLowerCase().includes(q) || String(e.number) === q);
      const books = [...new Set(hits.map((e) => e.book || ''))];
      archive.replaceChildren(...books.map((book) => h('div', {},
        book ? h('h3', { class: 'book' }, book) : null,
        h('div', { class: 'list' }, hits.filter((e) => (e.book || '') === book).map(row)))));
      if (!hits.length) archive.replaceChildren(h('p', { class: 'muted' }, done.length ? 'No sessions match that.' : 'Approved sessions collect here.'));
    };
    search.oninput = drawArchive; drawArchive();

    const camp = state.campaigns.find((c) => c.slug === slug);
    const top = h('div', { class: 'page-top' },
      h('p', { class: 'muted' }, 'Missed a recording, or writing one up yourself?'),
      h('button', { onclick: () => { location.hash = '#/add'; } }, 'Add a session'));

    mount(
      top,
      needs.length ? h('div', { class: 'group' }, h('div', { class: 'group-h' }, h('h2', {}, 'Needs you')), h('div', { class: 'list' }, needs.map(row))) : null,
      working.length ? h('div', { class: 'group' }, h('div', { class: 'group-h' }, h('h2', {}, 'In progress')), h('div', { class: 'list' }, working.map(row))) : null,
      !needs.length && !working.length ? h('p', { class: 'muted' }, camp?.active === false
        ? 'This campaign is finished, so new recordings won\'t be filed here.'
        : 'Nothing waiting on you. New sessions show up here once Craig finishes recording.') : null,
      h('div', { class: 'group-h' }, h('h2', {}, 'The chronicle'), h('span', { class: 'muted small' }, `${done.length} sessions`)),
      search, archive);
  }

  async function viewSession(slug, sid) {
    const [{ data: st }, syn, { data: camp }] = await Promise.all([
      getJson(spath(slug, sid, 'status.json'), null),
      getFile(spath(slug, sid, 'synopsis.md')),
      getJson(cpath(slug, 'campaign.json'), {}),
    ]);
    if (!st) { mount(h('p', {}, 'That session doesn\'t exist anymore. ', h('a', { href: '#/' }, 'Back to sessions'))); return; }
    let synopsis = syn ? syn.text : '';
    let synSha = syn ? syn.sha : null;
    const cache = {};
    const lazy = async (file) => (cache[file] ??= (await getFile(spath(slug, sid, file)))?.text ?? '');
    const reload = () => viewSession(slug, sid).catch(fail);

    const head = h('div', { class: 'session-head' },
      hex(st.number, st.stage, true),
      h('div', {},
        h('h1', {}, st.title || sid),
        h('div', { class: 'meta' },
          st.stage !== 'approved' ? badge(st.stage) : null,
          ...[st.date ? fmtDate(st.date) : null, st.book, st.words ? `${st.words} words` : null,
            st.durationMinutes ? `${Math.round(st.durationMinutes / 6) / 10} hours recorded` : null].filter(Boolean).map((x) => h('span', {}, x)))));

    // stage-specific callout and actions
    const callout = h('div');
    const drawCallout = async () => {
      const kids = [];
      if (st.stage === 'review') {
        const notes = await lazy('notes.md');
        const unsure = (notes.split(/^##\s*Unsure\s*$/m)[1] || '').split(/^##\s/m)[0].trim();
        const approve = h('button', { class: 'primary', onclick: (e) => busy(e.target, async () => {
          if (!confirm('Approve this synopsis? If you\'ve set up a players\' channel, it posts there too.')) return;
          await setStatus(slug, sid, { stage: 'approved', approvedAt: new Date().toISOString(), approvedBy: state.user?.login || null }, `${slug}: approve ${sid}`);
          toast('Approved.'); reload();
        }) }, 'Approve');
        const changes = h('button', { onclick: () => { feedbackBox.hidden = !feedbackBox.hidden; feedbackBox.querySelector('textarea').focus(); } }, 'Ask for changes');
        const fb = h('textarea', { placeholder: 'What should change? e.g. "Taber is the one who opens the door, not Belasco. Shorter combat section."' });
        const feedbackBox = h('div', { hidden: true },
          h('label', {}, 'Changes for Claude'), fb,
          h('div', { class: 'btns' }, h('button', { class: 'primary', onclick: (e) => busy(e.target, async () => {
            if (!fb.value.trim()) { toast('Say what should change first.', true); return; }
            await setStatus(slug, sid, { stage: 'redraft', feedback: fb.value.trim() }, `${slug}: redraft ${sid}`);
            toast('Sent. The new draft shows up here when it\'s ready.'); reload();
          }) }, 'Send to Claude')));
        kids.push(h('div', { class: 'callout review' },
          h('strong', {}, 'Draft ready for review.'), ' Read it over, edit anything directly, or ask Claude for changes.',
          unsure && !/^nothing\.?$/i.test(unsure) ? h('details', { style: 'margin-top:.6rem' }, h('summary', {}, 'Things Claude wasn\'t sure about'), h('div', { class: 'small', html: md(unsure) })) : null,
          h('div', { class: 'btns' }, approve, changes), feedbackBox));
      } else if (st.stage === 'error') {
        kids.push(h('div', { class: 'callout error' },
          h('strong', {}, `Something went wrong while ${({ exporting: 'exporting the audio', transcribing: 'transcribing', drafting: 'writing the synopsis', redraft: 'redrafting' })[st.failedStage] || 'processing'}.`),
          h('p', { class: 'small transcript' }, st.error || ''),
          h('div', { class: 'btns' }, h('button', { class: 'primary', onclick: (e) => busy(e.target, async () => {
            await setStatus(slug, sid, { retry: true }, `${slug}: retry ${sid}`);
            toast('Retrying. This page updates as it goes.'); reload();
          }) }, 'Try again'))));
      } else if (BUSY.includes(st.stage)) {
        const p = st.progress;
        const pct = p && p.total ? Math.round((100 * p.done) / p.total) : null;
        const text = {
          recording: 'Craig is recording this session.',
          waiting: 'The recording ended. Processing starts once Craig has been quiet for a little while, in case the session picks back up.',
          exporting: 'Your laptop is getting each speaker\'s audio from Craig, cutting the silence and uploading it.',
          transcribing: st.processor === 'github'
            ? 'GitHub is turning the audio into text. On Groq\'s free tier this takes a few hours, working in hourly bursts. Your laptop can be off.'
            : 'Turning the audio into text. On the free tier this can take a few hours.',
          drafting: st.source === 'outline' ? 'Claude is writing the synopsis from your outline. It usually shows up here within a few minutes.' : 'Claude is writing the synopsis.',
          redraft: 'Claude is redrafting with your changes.',
        }[st.stage];
        kids.push(h('div', { class: 'callout' }, text,
          st.error ? h('p', { class: 'small muted' }, `Hit a problem and will retry on its own: ${st.error}`) : null,
          pct !== null && st.stage === 'transcribing' ? h('div', {}, h('div', { class: 'progress' }, h('span', { style: `width:${pct}%` })), h('div', { class: 'small muted' }, `${p.done} of ${p.total} pieces`)) : null,
          h('div', { class: 'btns' }, h('button', { onclick: reload }, 'Refresh'))));
      } else if (st.stage === 'approved' && st.approvedAt) {
        kids.push(h('p', { class: 'muted small' }, `${st.source === 'manual' ? 'Added by hand' : 'Approved'} ${fmtWhen(st.approvedAt)}${st.approvedBy ? ' by ' + st.approvedBy : ''}.`));
      }
      callout.replaceChildren(...kids);
    };

    // tabs
    const body = h('div');
    const tabs = h('div', { class: 'tabs', role: 'tablist' });
    const tabDefs = [['Synopsis', drawSynopsis]];
    if (st.source === 'outline') {
      tabDefs.push(['Outline', async () => { const o = await lazy('outline.md'); body.replaceChildren(o ? h('div', { class: 'panel', html: md(o) }) : h('p', { class: 'muted' }, 'No outline for this session.')); }]);
    } else if (st.source !== 'manual') {
      tabDefs.push(['Notes', async () => { const n = await lazy('notes.md'); body.replaceChildren(n ? h('div', { class: 'panel', html: md(n) }) : h('p', { class: 'muted' }, 'No notes for this session.')); }],
        ['Transcript', drawTranscript]);
    }
    tabDefs.push(['Details', drawDetails]);
    function pick(i) {
      [...tabs.children].forEach((b, j) => b.classList.toggle('on', i === j));
      tabDefs[i][1]().catch(fail);
    }
    tabDefs.forEach(([label], i) => tabs.append(h('button', { role: 'tab', onclick: () => pick(i) }, label)));

    async function drawSynopsis() {
      if (!synopsis && BUSY.includes(st.stage)) { body.replaceChildren(h('p', { class: 'muted' }, 'No draft yet.')); return; }
      const view = h('div', { class: 'panel prose', html: md(synopsis) });
      const edit = h('button', { onclick: () => {
        const ta = h('textarea', { class: 'big', value: synopsis });
        const save = h('button', { class: 'primary', onclick: (e) => busy(e.target, async () => {
          try { synSha = await putFile(spath(slug, sid, 'synopsis.md'), ta.value.replace(/\s*$/, '\n'), synSha, `${slug}: edit ${sid} synopsis`); }
          catch (err) { if (err.status === 409) throw new Error('The synopsis changed since you opened it. Reload the page and edit again.'); throw err; }
          synopsis = ta.value.replace(/\s*$/, '\n');
          await updateJson(cpath(slug, 'index.json'), (index) => {
            const entry = index.find((x) => x.id === sid); if (entry) entry.excerpt = excerptOf(synopsis); return index;
          }, `${slug}: index for ${sid}`, []);
          toast('Saved.');
          drawSynopsis();
        }) }, 'Save');
        body.replaceChildren(ta, h('div', { class: 'btns' }, save, h('button', { onclick: drawSynopsis }, 'Cancel')));
        ta.focus();
      } }, 'Edit');
      // Style examples: this session can be an example for any running campaign (including one
      // that borrows from a finished campaign).
      let exampleBox = null;
      if (st.stage === 'approved') {
        const targets = state.campaigns.filter((c) => c.active || c.slug === slug);
        const refFor = (target) => (target === slug ? sid : `${slug}/${sid}`);
        const lists = Object.fromEntries(await Promise.all(targets.map(async (c) =>
          [c.slug, c.slug === slug ? (camp.exampleSessions || []) : ((await getJson(cpath(c.slug, 'campaign.json'), {})).data.exampleSessions || [])])));
        exampleBox = h('div', { class: 'panel small', style: 'margin-top:1rem' }, h('strong', {}, 'Style example for'),
          h('div', { class: 'chips', style: 'margin-top:.5rem' }, targets.map((c) => {
            const box = h('input', { type: 'checkbox', checked: lists[c.slug].includes(refFor(c.slug)) });
            box.onchange = () => busy(box, async () => {
              const on = box.checked;
              const next = await updateJson(cpath(c.slug, 'campaign.json'), (cj) => {
                const set = new Set(cj.exampleSessions || []);
                on ? set.add(refFor(c.slug)) : set.delete(refFor(c.slug));
                cj.exampleSessions = [...set]; return cj;
              }, `${c.slug}: ${on ? 'use' : 'stop using'} ${slug}/${sid} as a style example`);
              if (c.slug === slug) camp.exampleSessions = next.exampleSessions;
              toast(on ? `Claude will imitate this one when writing ${c.name}.` : `No longer an example for ${c.name}.`);
            });
            return h('label', { class: 'chip', style: 'margin:0;font-weight:500;padding:.25rem .7rem' }, box, ' ' + c.name);
          })));
      }
      body.replaceChildren(view, h('div', { class: 'btns' }, synopsis ? edit : null), exampleBox);
    }

    async function drawTranscript() {
      body.replaceChildren(h('p', { class: 'muted' }, 'Loading transcript…'));
      const text = await lazy('transcript.md');
      if (!text) { body.replaceChildren(h('p', { class: 'muted' }, 'No transcript for this session.')); return; }
      const lines = text.split('\n');
      const out = h('div', { class: 'panel transcript' });
      const filter = h('input', { type: 'text', placeholder: 'Filter lines (a name, a word…)' });
      const draw = () => {
        const q = filter.value.trim().toLowerCase();
        const shown = q ? lines.filter((l) => l.toLowerCase().includes(q)) : lines;
        out.textContent = shown.join('\n') || 'No matching lines.';
      };
      filter.oninput = draw; draw();
      body.replaceChildren(filter, h('div', { style: 'height:.6rem' }), out);
    }

    async function drawDetails() {
      const title = h('input', { type: 'text', value: st.title || '' });
      const date = h('input', { type: 'text', value: st.date || '', placeholder: 'YYYY-MM-DD' });
      const book = h('input', { type: 'text', value: st.book || '' });
      const drafts = JSON.parse((await lazy('drafts.json')) || '[]');
      body.replaceChildren(
        h('div', { class: 'panel' },
          h('label', {}, 'Title'), title, h('label', {}, 'Date'), date, h('label', {}, 'Book'), book,
          h('div', { class: 'btns' }, h('button', { class: 'primary', onclick: (e) => busy(e.target, async () => {
            Object.assign(st, await setStatus(slug, sid, { title: title.value.trim() || st.title, date: date.value.trim() || null, book: book.value.trim() || null }, `${slug}: details for ${sid}`));
            head.querySelector('h1').textContent = st.title; toast('Saved.');
          }) }, 'Save details'))),
        h('h2', {}, 'History'),
        h('div', { class: 'list' }, (st.history || []).slice().reverse().map((x) => h('div', { class: 'row' },
          h('div', { class: 'grow' }, STAGES[x.stage]?.[0] || x.stage, x.by ? h('span', { class: 'muted small' }, ` by ${x.by}`) : null),
          h('span', { class: 'meta' }, fmtWhen(x.at))))),
        (st.history || []).length ? null : h('p', { class: 'muted' }, st.imported ? 'Imported from the original synopsis docs.' : 'No history yet.'),
        drafts.length ? h('div', {}, h('h2', {}, 'Earlier drafts'), ...drafts.slice().reverse().map((d) => h('details', { class: 'panel' },
          h('summary', {}, `${fmtWhen(d.at)}${d.feedback ? ' — asked for: ' + d.feedback.slice(0, 80) : ''}`),
          h('div', { class: 'prose', style: 'margin-top:.8rem', html: md(d.text) })))) : null);
    }

    const others = state.campaigns.filter((c) => c.active && c.slug !== slug);
    let where = null;
    if (st.stage !== 'approved' && others.length) {
      const pickSel = h('select', { class: 'field', style: 'width:auto;display:inline-block;margin:0 .4rem' },
        h('option', { value: '' }, 'Move to…'), others.map((c) => h('option', { value: c.slug }, c.name)));
      pickSel.onchange = () => {
        const target = pickSel.value; if (!target) return;
        const name = others.find((c) => c.slug === target).name;
        if (!confirm(`Move this session to ${name}?${st.stage === 'review' ? ' Claude will rewrite the draft for that campaign.' : ''}`)) { pickSel.value = ''; return; }
        pickSel.disabled = true;
        setStatus(slug, sid, { moveTo: target }, `${slug}: move ${sid} to ${target}`).then(() => {
          toast(`Moving to ${name}. It shows up there in a minute or two.`);
          state.campaign = target; store.set('campaign', target); document.getElementById('campaign').value = target;
          location.hash = '#/';
        }).catch((err) => { pickSel.disabled = false; pickSel.value = ''; toast(err.message || String(err), true); });
      };
      const campName = state.campaigns.find((c) => c.slug === slug)?.name || slug;
      where = h('p', { class: 'small muted' },
        st.moveTo ? `Moving to ${state.campaigns.find((c) => c.slug === st.moveTo)?.name || st.moveTo}…`
          : [`Filed under ${campName}`, st.campaignReason ? ` because ${st.campaignReason}.` : '.', ' Wrong campaign?', pickSel]);
    }
    mount(h('p', { class: 'back small' }, h('a', { href: '#/' }, 'All sessions')), head, where, callout, tabs, body);
    await drawCallout();
    pick(0);
    if (BUSY.includes(st.stage)) {
      const here = location.hash;
      setTimeout(() => { if (location.hash === here && document.visibilityState === 'visible') reload(); }, 60000);
    }
  }

  async function viewCast() {
    const slug = state.campaign;
    let { data: cast, sha } = await getJson(cpath(slug, 'cast.json'), []);
    const tbody = h('tbody');
    const field = (obj, key, ph) => h('input', { type: 'text', value: obj[key] || '', placeholder: ph || '', oninput: (e) => { obj[key] = e.target.value; } });
    const draw = () => {
      tbody.replaceChildren(...cast.map((c, i) => h('tr', { class: !c.character && !['dm', 'skip'].includes(c.role || 'player') ? 'new-user' : '' },
        h('td', {}, field(c, 'discordName', 'username')),
        h('td', {}, field(c, 'player', 'their name')),
        h('td', {}, field(c, 'character', 'who they play')),
        h('td', {}, h('select', { onchange: (e) => { c.role = e.target.value; draw(); } },
          ...[['player', 'Player'], ['dm', 'DM'], ['guest', 'Guest'], ['skip', 'Don\'t transcribe']].map(([v, l]) => { const o = h('option', { value: v }, l); if ((c.role || 'player') === v) o.selected = true; return o; }))),
        h('td', {}, field(c, 'notes', 'optional')),
        h('td', {}, h('button', { class: 'link', title: 'Remove', onclick: () => { cast.splice(i, 1); draw(); } }, '✕')))));
    };
    draw();
    const save = h('button', { class: 'primary', onclick: (e) => busy(e.target, async () => {
      try { sha = await putFile(cpath(slug, 'cast.json'), JSON.stringify(cast, null, 2) + '\n', sha, `${slug}: update cast`); }
      catch (err) { if (err.status === 409) throw new Error('The cast changed since you opened this page (probably a new player was added). Reload and try again.'); throw err; }
      toast('Saved. Sessions in review pick this up if you ask for changes.');
    }) }, 'Save cast');
    mount(
      h('h1', {}, 'Cast'),
      h('p', { class: 'muted' }, 'Who\'s who at the table, so the transcript says "Taber (Kate)" instead of a Discord username. Anyone Craig records shows up here automatically, highlighted until you fill them in. The Discord name has to match their username, not their display name. Bots, like a music bot, are left out automatically; set anyone else who shouldn\'t be transcribed to "Don\'t transcribe".'),
      h('div', { class: 'table-wrap' }, h('table', {},
        h('thead', {}, h('tr', {}, ['Discord username', 'Player', 'Character', 'Role', 'Notes', ''].map((x) => h('th', {}, x)))), tbody)),
      h('div', { class: 'btns' }, save, h('button', { onclick: () => { cast.push({ discordName: '', player: '', character: '', role: 'player', notes: '' }); draw(); } }, 'Add person')));
  }

  async function viewGlossary() {
    const slug = state.campaign;
    let { data: terms, sha } = await getJson(cpath(slug, 'glossary.json'), []);
    const tbody = h('tbody');
    const search = h('input', { type: 'text', placeholder: 'Search names', style: 'flex:1;min-width:12rem' });
    const list = h('datalist', { id: 'kinds' }, KINDS.map((k) => h('option', { value: k })));
    const count = h('span', { class: 'muted small' });
    const draw = () => {
      const q = search.value.trim().toLowerCase();
      const shown = terms.map((t, i) => [t, i]).filter(([t]) => !q || t.term.toLowerCase().includes(q) || (t.notes || '').toLowerCase().includes(q));
      count.textContent = `${terms.length} names`;
      tbody.replaceChildren(...shown.slice(0, 400).map(([t, i]) => h('tr', {},
        h('td', {}, h('input', { type: 'text', value: t.term, oninput: (e) => { t.term = e.target.value; } })),
        h('td', {}, h('input', { type: 'text', value: t.kind || '', list: 'kinds', oninput: (e) => { t.kind = e.target.value; } })),
        h('td', {}, h('input', { type: 'text', value: t.notes || '', placeholder: 'who or what this is', oninput: (e) => { t.notes = e.target.value; } })),
        h('td', { class: 'num' }, t.mentions ? String(t.mentions) : ''),
        h('td', {}, h('button', { class: 'link', title: 'Remove', onclick: () => { terms.splice(i, 1); draw(); } }, '✕')))));
    };
    search.oninput = draw; draw();
    const add = h('button', { onclick: () => { terms.unshift({ term: search.value.trim(), kind: '', notes: '', mentions: 0 }); search.value = ''; draw(); tbody.querySelector('input')?.focus(); } }, 'Add name');
    const doSave = (btn) => busy(btn, async () => {
      const clean = terms.filter((t) => t.term && t.term.trim()).map((t) => ({ ...t, term: t.term.trim() }));
      try { sha = await putFile(cpath(slug, 'glossary.json'), JSON.stringify(clean, null, 1) + '\n', sha, `${slug}: update glossary`); }
      catch (err) { if (err.status === 409) throw new Error('The glossary changed since you opened this page. Reload and try again.'); throw err; }
      terms = clean; draw(); toast('Saved.');
    });
    const saveBtn = () => h('button', { class: 'primary', onclick: (e) => doSave(e.target) }, 'Save glossary');
    mount(
      h('h1', {}, 'Glossary'),
      h('p', { class: 'muted' }, 'Names Claude should spell right: NPCs, places, factions, items, spells. Speech-to-text mangles fantasy names, so Claude matches what it hears to this list. A short note ("Aracelli\'s father") helps it keep people straight. This list started from every name in your past synopses, most-mentioned first.'),
      h('div', { class: 'btns', style: 'margin:0 0 .8rem' }, search, add, saveBtn(), count), list,
      h('div', { class: 'table-wrap' }, h('table', {},
        h('thead', {}, h('tr', {}, ['Name', 'Kind', 'Notes', 'Mentions', ''].map((x) => h('th', {}, x)))), tbody)),
      h('div', { class: 'btns' }, saveBtn()));
  }

  async function viewStyle() {
    const slug = state.campaign;
    const [style, background, { data: camp, sha: campSha }, { data: settings }] = await Promise.all([
      getFile(cpath(slug, 'style.md')), getFile(cpath(slug, 'background.md')),
      getJson(cpath(slug, 'campaign.json'), {}), getJson('settings.json', {}),
    ]);
    let campShaNow = campSha;
    const styleTa = h('textarea', { class: 'big', value: style?.text || '' });
    const bgTa = h('textarea', { value: background?.text || '', style: 'min-height:16rem' });
    let styleSha = style?.sha, bgSha = background?.sha;
    const textSave = (ta, path, getSha, setSha, label) => h('button', { class: 'primary', onclick: (e) => busy(e.target, async () => {
      try { setSha(await putFile(path, ta.value.replace(/\s*$/, '\n'), getSha(), `${slug}: update ${label}`)); }
      catch (err) { if (err.status === 409) throw new Error(`The ${label} changed since you opened this page. Reload and try again.`); throw err; }
      toast('Saved. The next draft uses it.');
    }) }, 'Save');

    // campaign fields
    const name = h('input', { type: 'text', value: camp.name || '' });
    const book = h('input', { type: 'text', value: camp.currentBook || '' });
    const channels = h('input', { type: 'text', value: (camp.voiceChannelIds || []).join(', ') });
    const active = h('input', { type: 'checkbox', checked: camp.active !== false });
    const aliases = h('input', { type: 'text', value: (camp.aliases || []).join(', ') });
    const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
    const dayBoxes = DAYS.map((d) => h('input', { type: 'checkbox', value: d, checked: (camp.playDays || []).includes(d) }));
    const days = h('div', { class: 'chips' }, DAYS.map((d, i) => h('label', { class: 'chip', style: 'margin:0;font-weight:500;padding:.25rem .7rem' }, dayBoxes[i], ' ' + d)));
    const recent = h('input', { type: 'number', min: 0, max: 10, value: camp.recentContextCount ?? 3 });
    const examples = h('div', { class: 'chips' });
    let exampleIds = [...(camp.exampleSessions || [])];
    const drawExamples = () => examples.replaceChildren(...(exampleIds.length ? exampleIds.map((id) => h('span', { class: 'chip' },
      (() => {
        const [s2, sid2] = id.includes('/') ? id.split('/') : [slug, id];
        const label = (s2 !== slug ? (state.campaigns.find((c) => c.slug === s2)?.name || s2) + ' · ' : '') + 'Session ' + Number(sid2.replace('session-', ''));
        return h('a', { href: `#/s/${s2}/${sid2}` }, label);
      })(),
      h('button', { class: 'link', title: 'Remove', onclick: () => { exampleIds = exampleIds.filter((x) => x !== id); drawExamples(); } }, '✕'))) : [h('span', { class: 'muted small' }, 'None. Add some from a session\'s page.')]));
    drawExamples();
    const campSave = h('button', { class: 'primary', onclick: (e) => busy(e.target, async () => {
      await updateJson(cpath(slug, 'campaign.json'), (c) => Object.assign(c, {
        name: name.value.trim() || c.name, currentBook: book.value.trim() || null, active: active.checked,
        aliases: aliases.value.split(',').map((x) => x.trim()).filter(Boolean),
        playDays: dayBoxes.filter((b) => b.checked).map((b) => b.value),
        voiceChannelIds: splitList(channels.value), recentContextCount: Number(recent.value) || 0, exampleSessions: exampleIds,
      }), `${slug}: campaign settings`);
      const entry = state.campaigns.find((c) => c.slug === slug); if (entry) { entry.active = active.checked; entry.name = name.value.trim() || entry.name; }
      toast('Saved.');
    }) }, 'Save campaign settings');

    // global settings
    const reviewers = h('input', { type: 'text', value: (settings.reviewerDiscordIds || []).join(', ') });
    const model = h('select', { class: 'field' }, [...new Set([...MODELS, settings.model].filter(Boolean))].map((m) => { const o = h('option', { value: m }, m); if (m === settings.model) o.selected = true; return o; }));
    const minMin = h('input', { type: 'number', min: 1, value: settings.minRecordingMinutes ?? 30 });
    const settle = h('input', { type: 'number', min: 0, value: settings.settleMinutes ?? 20 });
    const uiUrl = h('input', { type: 'text', value: settings.uiUrl || location.href.split('#')[0] });
    const def = h('select', { class: 'field' }, state.campaigns.filter((c) => c.active || c.slug === settings.defaultCampaign).map((c) => { const o = h('option', { value: c.slug }, c.name); if (c.slug === settings.defaultCampaign) o.selected = true; return o; }));
    const setSave = h('button', { class: 'primary', onclick: (e) => busy(e.target, async () => {
      state.settings = await updateJson('settings.json', (s) => Object.assign(s, {
        reviewerDiscordIds: splitList(reviewers.value), model: model.value, minRecordingMinutes: Number(minMin.value) || 30,
        settleMinutes: Number(settle.value) || 0, uiUrl: uiUrl.value.trim(), defaultCampaign: def.value,
      }), 'Update settings', {});
      toast('Saved.');
    }) }, 'Save settings');

    mount(
      h('h1', {}, 'Style & settings'),
      h('h2', {}, 'Style guide'),
      h('p', { class: 'muted' }, 'How synopses should read. Claude follows this alongside the example sessions, so describe the habits you\'d want a new co-writer to pick up.'),
      styleTa, h('div', { class: 'btns' }, textSave(styleTa, cpath(slug, 'style.md'), () => styleSha, (s) => { styleSha = s; }, 'style guide')),
      h('h2', {}, 'Campaign background'),
      h('p', { class: 'muted' }, 'The big picture: who\'s in the party, where they are, what\'s going on. Claude also sees the last few approved synopses, so this doesn\'t need every detail.'),
      bgTa, h('div', { class: 'btns' }, textSave(bgTa, cpath(slug, 'background.md'), () => bgSha, (s) => { bgSha = s; }, 'background')),
      h('h2', {}, 'This campaign'),
      h('div', { class: 'panel' },
        h('label', {}, 'Name'), name,
        h('label', {}, 'Current book or arc'), h('p', { class: 'hint' }, 'New sessions are filed under this.'), book,
        h('label', {}, 'Other names'), h('p', { class: 'hint' }, 'Short names people use for this campaign, separated by commas. A Discord event whose name or description includes one of these (or the campaign\'s name) gets its recordings filed here. Typing "/note ES2" in Discord during a session works the same way.'), aliases,
        h('label', {}, h('span', {}, active, ' Still running')), h('p', { class: 'hint' }, 'New recordings only go to running campaigns. Finished ones stay here to browse.'),
        h('label', {}, 'Play days'), h('p', { class: 'hint' }, 'A fallback for sorting recordings when there\'s no Discord event naming the campaign. Only helps if the campaigns play on different days.'), days,
        h('label', {}, 'Voice channel IDs (optional)'), h('p', { class: 'hint' }, 'Only if this campaign has its own voice channel. Recordings from a channel only one campaign lists go straight to it. In Discord, turn on Developer Mode, then right-click the channel → Copy Channel ID.'), channels,
        h('label', {}, 'Recent sessions to include'), h('p', { class: 'hint' }, 'How many of the latest approved synopses Claude reads for continuity.'), recent,
        h('label', {}, 'Style examples'), h('p', { class: 'hint' }, 'Hand-picked synopses Claude imitates. Three to five is plenty. They can come from another campaign: Claude copies the writing, not the story.'), examples,
        h('div', { class: 'btns' }, campSave)),
      h('h2', {}, 'Everything else'),
      h('div', { class: 'panel' },
        h('label', {}, 'Reviewers'), h('p', { class: 'hint' }, 'Discord user IDs, separated by commas. Each gets a direct message from the recorder bot when a draft is ready or something breaks. In Discord, turn on Developer Mode, then right-click a person → Copy User ID.'), reviewers,
        h('label', {}, 'Claude model'), h('p', { class: 'hint' }, 'Sonnet is the default. Opus writes a little better and costs more.'), model,
        h('label', {}, 'Default campaign'), h('p', { class: 'hint' }, 'Where a recording goes when who was there and the play day don\'t settle it. You can always move a session from its page.'), def,
        h('label', {}, 'Shortest recording that counts as a session (minutes)'), minMin,
        h('label', {}, 'Minutes to wait after a recording ends'), h('p', { class: 'hint' }, 'In case Craig drops and rejoins mid-session.'), settle,
        h('label', {}, 'Link to this page'), h('p', { class: 'hint' }, 'Used in the direct messages.'), uiUrl,
        h('div', { class: 'btns' }, setSave)),
      h('h2', {}, 'This browser'),
      h('div', { class: 'panel' }, h('p', { class: 'muted', style: 'margin-top:0' }, `Signed in to ${auth.owner}/${auth.repo}${state.user ? ' as ' + state.user.login : ''}.`),
        h('button', { class: 'danger', onclick: () => { store.del('token'); auth.token = ''; location.hash = '#/login'; route(); } }, 'Sign out')));
  }


  async function viewNewCampaign() {
    const running = state.campaigns.filter((c) => c.active);
    const name = h('input', { type: 'text', placeholder: 'e.g. Winter one-shot' });
    const short = h('input', { type: 'text', placeholder: 'e.g. Oneshot, Winter' });
    const styleFrom = h('select', { class: 'field' }, state.campaigns.map((c) => {
      const o = h('option', { value: c.slug }, c.name); if (c.slug === (state.settings?.defaultCampaign || running[0]?.slug)) o.selected = true; return o;
    }));
    const castFrom = h('select', { class: 'field' }, h('option', { value: '' }, 'Start empty'),
      state.campaigns.map((c) => { const o = h('option', { value: c.slug }, c.name); if (c.slug === styleFrom.value) o.selected = true; return o; }));
    const go = h('button', { class: 'primary', type: 'submit' }, 'Create campaign');
    const form = h('form', { class: 'panel', onsubmit: (e) => {
      e.preventDefault();
      busy(go, async () => {
        const title = name.value.trim();
        if (!title) throw new Error('Give it a name first.');
        let slug = title.toLowerCase().normalize('NFKD').replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 40) || 'campaign';
        const taken = new Set(state.campaigns.map((c) => c.slug));
        for (let i = 2; taken.has(slug); i++) slug = slug.replace(/-\d+$/, '') + '-' + i;

        const src = styleFrom.value;
        const [{ data: srcCamp }, srcStyle, { data: srcCast }] = await Promise.all([
          getJson(cpath(src, 'campaign.json'), {}), getFile(cpath(src, 'style.md')),
          castFrom.value ? getJson(cpath(castFrom.value, 'cast.json'), []) : Promise.resolve({ data: [] }),
        ]);
        const srcName = srcCamp.name || src;
        const examples = (srcCamp.exampleSessions || []).map((ref) => (ref.includes('/') ? ref : `${src}/${ref}`));
        const camp = {
          name: title, slug, active: true, currentBook: null, playDays: [], voiceChannelIds: [],
          aliases: short.value.split(',').map((x) => x.trim()).filter(Boolean),
          exampleSessions: examples, recentContextCount: 3,
        };
        const style = (srcStyle?.text || '# How synopses are written\n')
          .replace(/^# How .* synopses are written/m, `# How ${title} synopses are written`)
          .split(srcName).join(title);
        const cast = srcCast.map((c) => ({ ...c, character: '', notes: '' }));
        const background = `# ${title} background\n\nShort notes Claude reads before every synopsis, so it knows who's who. Keep it current as the story moves.\n\n## The gang\n\n- (Who's in the party.)\n\n## Where things stand\n\n- (The setup: where it starts and what the hook is.)\n`;
        const files = [
          ['campaign.json', JSON.stringify(camp, null, 2) + '\n'],
          ['style.md', style],
          ['background.md', background],
          ['cast.json', JSON.stringify(cast, null, 2) + '\n'],
          ['glossary.json', '[]\n'],
          ['index.json', '[]\n'],
          ['sessions/.gitkeep', ''],
        ];
        for (const [file, text] of files) await putFile(cpath(slug, file), text, null, `${slug}: new campaign (${file})`);
        state.campaigns = []; await loadBasics();
        state.campaign = slug; store.set('campaign', slug); document.getElementById('campaign').value = slug;
        toast(`${title} is set up. Fill in the cast and background before the first session.`);
        location.hash = '#/style';
      });
    } },
    h('h1', {}, 'New campaign'),
    h('p', { class: 'muted' }, 'For a one-shot, a mini-campaign, or anything new. It starts out running, so recordings can be filed under it right away. When it\'s over, untick "Still running" in its settings and it stays here to browse.'),
    h('label', {}, 'Name'), name,
    h('label', {}, 'Short names'), h('p', { class: 'hint' }, 'What you\'d call it in a Discord event title or a /note, separated by commas. The full name already counts.'), short,
    h('label', {}, 'Copy the writing style from'), h('p', { class: 'hint' }, 'Copies that campaign\'s style guide and borrows its example synopses, so the first drafts already sound like you.'), styleFrom,
    h('label', {}, 'Copy the cast from'), h('p', { class: 'hint' }, 'Brings over the same people with their character names left blank for you to fill in.'), castFrom,
    h('div', { class: 'btns' }, go, h('button', { type: 'button', onclick: () => history.back() }, 'Cancel')));
    mount(form);
    name.focus();
  }

  async function viewAddSession() {
    const slug = state.campaign;
    const campName = state.campaigns.find((c) => c.slug === slug)?.name || slug;
    const [{ data: index }, { data: camp }] = await Promise.all([
      getJson(cpath(slug, 'index.json'), []), getJson(cpath(slug, 'campaign.json'), {})]);
    const next = Math.max(0, ...index.map((e) => e.number || 0)) + 1;
    const number = h('input', { type: 'number', min: '1', step: '1', value: String(next), class: 'narrow' });
    const date = h('input', { type: 'date', value: new Date().toLocaleDateString('en-CA'), class: 'narrow' });
    const title = h('input', { type: 'text', placeholder: `Session ${next}` });
    number.oninput = () => { title.placeholder = `Session ${number.value || next}`; };
    const text = h('textarea', { class: 'big', placeholder: 'Paste a finished synopsis, or jot down what happened as bullet points:\n\n- The gang reaches the foundry\n- Rachel\'s crew sets off flashbangs\n- Felix blows up the powder kegs' });

    const save = (mode) => async () => {
      const n = Number(number.value);
      if (!Number.isInteger(n) || n < 1) throw new Error('Give it a session number.');
      const body = text.value.trim();
      if (!body) throw new Error(mode === 'post' ? 'Write or paste the synopsis first.' : 'Write the outline first.');
      const sid = `session-${String(n).padStart(4, '0')}`;
      const { data: fresh } = await getJson(cpath(slug, 'index.json'), []);
      if (fresh.some((e) => e.number === n) || await getFile(spath(slug, sid, 'status.json'))) {
        throw new Error(`${campName} already has a Session ${n}. Pick another number.`);
      }
      const now = new Date().toISOString().replace(/\.\d+Z$/, '+00:00');
      const by = state.user?.login || null;
      const st = {
        id: sid, campaign: slug, number: n, title: title.value.trim() || `Session ${n}`,
        book: camp.currentBook || null, date: date.value || null,
        source: mode === 'post' ? 'manual' : 'outline', campaignLocked: true,
        campaignReason: 'it was added by hand on this page', addedBy: by,
      };
      if (mode === 'post') {
        await putFile(spath(slug, sid, 'synopsis.md'), body + '\n', null, `${slug}: add ${sid} by hand`);
        Object.assign(st, { stage: 'approved', approvedAt: now, approvedBy: by, words: body.split(/\s+/).length });
      } else {
        await putFile(spath(slug, sid, 'outline.md'), body + '\n', null, `${slug}: outline for ${sid}`);
        Object.assign(st, { stage: 'drafting', processor: 'github' });
      }
      Object.assign(st, { updatedAt: now, history: [{ stage: st.stage, at: now, by }] });
      await putFile(spath(slug, sid, 'status.json'), JSON.stringify(st, null, 2) + '\n', null,
        mode === 'post' ? `${slug}: ${sid} added by hand` : `${slug}: ${sid} to be written from an outline`);
      await updateJson(cpath(slug, 'index.json'), (idx) => {
        const rest = idx.filter((e) => e.id !== sid);
        rest.push({ id: sid, number: n, title: st.title, book: st.book, date: st.date, stage: st.stage, updatedAt: now,
          ...(mode === 'post' ? { excerpt: excerptOf(body) } : {}) });
        rest.sort((a, b) => (b.number || 0) - (a.number || 0));
        return rest;
      }, `${slug}: index for ${sid}`, []);
      toast(mode === 'post' ? `Session ${n} posted.` : 'Sent to Claude. The draft shows up under Needs you in a few minutes.');
      location.hash = `#/s/${slug}/${sid}`;
    };
    const post = h('button', { type: 'button' }, 'Post as session');
    const write = h('button', { type: 'button', class: 'primary' }, 'Write synopsis from outline');
    post.onclick = () => busy(post, save('post'));
    write.onclick = () => busy(write, save('outline'));

    mount(h('div', { class: 'panel' },
      h('p', { class: 'back small' }, h('a', { href: '#/' }, 'All sessions')),
      h('h1', {}, `Add a session to ${campName}`),
      h('p', { class: 'muted' }, 'For a session nobody recorded, or one you\'d rather write up yourself.'),
      h('div', { class: 'field-row' },
        h('div', {}, h('label', {}, 'Session number'), number),
        h('div', {}, h('label', {}, 'Date played'), date),
        h('div', { class: 'grow' }, h('label', {}, 'Title'), title)),
      h('label', {}, 'What happened'),
      h('p', { class: 'hint' }, 'Post as session saves this exactly as written. Write synopsis from outline has Claude turn your notes into a synopsis in the house style, which then waits for review like any other draft.'),
      text,
      h('div', { class: 'btns' }, write, post, h('button', { type: 'button', onclick: () => history.back() }, 'Cancel'))));
    text.focus();
  }

  // ---------- routing ----------
  function fail(e) {
    console.error(e);
    if (e.status === 401) { store.del('token'); auth.token = ''; viewLogin(e.message); return; }
    mount(h('div', { class: 'callout error' }, h('strong', {}, 'Couldn\'t load this page. '), e.message || String(e)),
      h('button', { onclick: route }, 'Try again'));
  }
  async function route() {
    const parts = location.hash.replace(/^#\/?/, '').split('/').filter(Boolean);
    document.querySelectorAll('[data-nav]').forEach((a) => a.classList.toggle('on', (parts[0] || 'sessions') === a.dataset.nav || ((parts[0] === 's' || parts[0] === 'add') && a.dataset.nav === 'sessions')));
    if (!auth.token || parts[0] === 'login') { viewLogin(); return; }
    if (!state.campaigns.length) await loadBasics();
    if (parts[0] === 's' && parts[1] && parts[2]) {
      if (parts[1] !== state.campaign && state.campaigns.find((c) => c.slug === parts[1])) {
        state.campaign = parts[1]; document.getElementById('campaign').value = parts[1];
      }
      return viewSession(parts[1], parts[2]);
    }
    if (parts[0] === 'new') return viewNewCampaign();
    if (parts[0] === 'add') return viewAddSession();
    if (parts[0] === 'cast') return viewCast();
    if (parts[0] === 'glossary') return viewGlossary();
    if (parts[0] === 'style') return viewStyle();
    return viewSessions();
  }
  window.addEventListener('hashchange', () => route().catch(fail));
  route().catch(fail);
})();
