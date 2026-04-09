const state = {
  payload: null,
  activeJobId: null,
  pollTimer: null,
};

const els = {
  messages: document.getElementById('messages'),
  composer: document.getElementById('composer'),
  promptInput: document.getElementById('promptInput'),
  sendBtn: document.getElementById('sendBtn'),
  jobStatus: document.getElementById('jobStatus'),
  canvasStage: document.getElementById('canvasStage'),
  canvasMeta: document.getElementById('canvasMeta'),
  gallery: document.getElementById('gallery'),
  lockChip: document.getElementById('lockChip'),
  lockDialog: document.getElementById('lockDialog'),
  lockForm: document.getElementById('lockForm'),
  editLockBtn: document.getElementById('editLockBtn'),
  closeDialogBtn: document.getElementById('closeDialogBtn'),
  newSessionBtn: document.getElementById('newSessionBtn'),
  messageTemplate: document.getElementById('messageTemplate'),
  thumbTemplate: document.getElementById('thumbTemplate'),
};

async function init() {
  bindEvents();
  await refreshState();
}

function bindEvents() {
  els.composer.addEventListener('submit', onSubmit);
  els.editLockBtn.addEventListener('click', openLockDialog);
  els.closeDialogBtn.addEventListener('click', () => els.lockDialog.close());
  els.lockForm.addEventListener('submit', saveLock);
  els.newSessionBtn.addEventListener('click', createNewSession);
}

async function refreshState() {
  const res = await api('/api/state');
  state.payload = res.state;
  render();
}

async function onSubmit(event) {
  event.preventDefault();
  const message = els.promptInput.value.trim();
  if (!message || state.activeJobId) return;
  els.promptInput.value = '';
  setJobStatus('Queued');
  const res = await api('/api/chat', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ message }),
  });
  state.payload = res.state;
  state.activeJobId = res.job.id;
  render();
  startPolling();
}

function startPolling() {
  clearInterval(state.pollTimer);
  state.pollTimer = setInterval(async () => {
    if (!state.activeJobId) return;
    const res = await api(`/api/jobs/${state.activeJobId}`);
    state.payload = res.state;
    const job = res.job;
    if (job.status === 'completed') {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      state.activeJobId = null;
      clearJobStatus();
      render();
      return;
    }
    if (job.status === 'failed') {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      state.activeJobId = null;
      setJobStatus(`Failed: ${job.error.replace(/_/g, ' ')}`);
      render();
      return;
    }
    setJobStatus(job.stageLabel || 'Working');
    render();
  }, 700);
}

function setJobStatus(text) {
  els.jobStatus.textContent = text;
  els.jobStatus.classList.remove('hidden');
}

function clearJobStatus() {
  els.jobStatus.textContent = '';
  els.jobStatus.classList.add('hidden');
}

function render() {
  renderLockChip();
  renderMessages();
  renderCanvas();
  renderGallery();
}

function renderLockChip() {
  const session = state.payload?.activeSession;
  if (!session) return;
  els.lockChip.textContent = `${session.styleLock.artStyle} · ${session.styleLock.palette} · ${session.styleLock.animation}`;
}

function renderMessages() {
  els.messages.innerHTML = '';
  const messages = state.payload?.activeSession?.messages || [];
  for (const msg of messages) {
    const node = els.messageTemplate.content.firstElementChild.cloneNode(true);
    node.classList.add(msg.role);
    node.querySelector('.role').textContent = msg.role;
    node.querySelector('.content').textContent = msg.content;
    if (msg.sprite) {
      const card = document.createElement('button');
      card.type = 'button';
      card.className = 'embedded-sprite';
      card.innerHTML = `
        <img src="${msg.sprite.thumbnailUrl}" alt="${msg.sprite.title}" />
        <div>
          <strong>${escapeHtml(msg.sprite.title)}</strong>
          <div class="eyebrow">Open on canvas</div>
        </div>
      `;
      card.addEventListener('click', () => focusSprite(msg.sprite.id));
      node.querySelector('.content').appendChild(card);
    }
    els.messages.appendChild(node);
  }
  els.messages.scrollTop = els.messages.scrollHeight;
}

function renderCanvas() {
  const sprite = state.payload?.focusedSprite;
  const meta = sprite?.metadata || {};
  const gameRes = meta.game_resolution;
  const dispRes = meta.display_resolution;

  els.canvasMeta.textContent = sprite
    ? `Gen ${sprite.generation} · ${sprite.provider}${gameRes ? ` · ${gameRes[0]}×${gameRes[1]} game res` : ''}`
    : 'No sprite selected';

  if (!sprite) {
    els.canvasStage.classList.add('empty');
    els.canvasStage.innerHTML = `
      <div class="empty-state">
        <h3>The canvas is waiting</h3>
        <p>Generate one character and it will land here as the hero image.</p>
      </div>
    `;
    return;
  }

  els.canvasStage.classList.remove('empty');
  const checks = (sprite.checks || [])
    .map((check) => {
      const passClass = check.pass ? 'canvas-tag pass' : 'canvas-tag fail';
      return `<span class="${passClass}">${check.name}: ${check.detail}</span>`;
    })
    .join('');

  // Build download chips for the extra files if they exist.
  // The Node server exposes them at /generated/... via static middleware.
  const extras = [];
  if (sprite.assetUrl) extras.push(`<a class="dl-chip" href="${sprite.assetUrl}" download>GIF (${dispRes ? dispRes[0]+'×'+dispRes[1] : 'display'})</a>`);
  // Game-res and sheet URLs derive from the asset URL by substitution
  if (sprite.assetUrl && gameRes) {
    const gameUrl = sprite.assetUrl.replace(/\.gif$/, '-gameres.png');
    const sheetUrl = sprite.assetUrl.replace(/\.gif$/, '-sheet.png');
    extras.push(`<a class="dl-chip" href="${gameUrl}" download>PNG (${gameRes[0]}×${gameRes[1]} game res)</a>`);
    extras.push(`<a class="dl-chip" href="${sheetUrl}" download>Sheet (${meta.sheet_layout || '4x1'})</a>`);
  }

  els.canvasStage.innerHTML = `
    <figure class="canvas-figure">
      <img src="${sprite.assetUrl}" alt="${escapeHtml(sprite.title)}" />
      <figcaption class="canvas-copy">
        <p class="eyebrow">Current sprite</p>
        <h3>${escapeHtml(sprite.title)}</h3>
        <p>${escapeHtml(sprite.prompt)}</p>
        <div class="canvas-tags">${checks}</div>
        <div class="canvas-downloads">${extras.join('')}</div>
      </figcaption>
    </figure>
  `;
}

function renderGallery() {
  els.gallery.innerHTML = '';
  const gallery = state.payload?.gallery || [];
  if (!gallery.length) {
    const empty = document.createElement('div');
    empty.className = 'thumb-copy';
    empty.innerHTML = '<span style="color: var(--muted)">Generated sprites will stack here.</span>';
    els.gallery.appendChild(empty);
    return;
  }
  for (const sprite of gallery) {
    const node = els.thumbTemplate.content.firstElementChild.cloneNode(true);
    if (sprite.id === state.payload.focusedSpriteId) {
      node.classList.add('active');
    }
    const img = node.querySelector('img');
    img.src = sprite.thumbnailUrl;
    img.alt = sprite.title;
    node.querySelector('strong').textContent = sprite.title;
    node.querySelector('span').textContent = sprite.prompt;
    node.addEventListener('click', () => focusSprite(sprite.id));
    els.gallery.appendChild(node);
  }
}

async function focusSprite(spriteId) {
  const res = await api('/api/focus', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ spriteId }),
  });
  state.payload = res.state;
  render();
}

function openLockDialog() {
  const style = state.payload?.activeSession?.styleLock;
  if (!style) return;
  els.lockForm.artStyle.value = style.artStyle;
  els.lockForm.palette.value = style.palette;
  els.lockForm.resolution.value = style.resolution;
  els.lockForm.animation.value = style.animation;
  els.lockForm.outputFormat.value = style.outputFormat;
  els.lockDialog.showModal();
}

async function saveLock(event) {
  event.preventDefault();
  const body = {
    styleLock: {
      artStyle: els.lockForm.artStyle.value,
      palette: els.lockForm.palette.value,
      resolution: els.lockForm.resolution.value,
      animation: els.lockForm.animation.value,
      outputFormat: els.lockForm.outputFormat.value,
    },
  };
  const res = await api('/api/style-lock', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  state.payload = res.state;
  els.lockDialog.close();
  render();
}

async function createNewSession() {
  const res = await api('/api/session/new', { method: 'POST' });
  state.payload = res.state;
  state.activeJobId = null;
  clearInterval(state.pollTimer);
  clearJobStatus();
  render();
}

async function api(url, options = {}) {
  const res = await fetch(url, options);
  const json = await res.json();
  if (!res.ok || json.ok === false) {
    throw new Error(json.error || 'request_failed');
  }
  return json;
}

function escapeHtml(value) {
  return `${value || ''}`
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');
}

init();
