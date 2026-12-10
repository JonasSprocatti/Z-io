// Zóio: app web (PWA). Sem build, sem dependências: o player vem do go2rtc via /live/.

import * as device from '/web/device.js';

const $ = (sel) => document.querySelector(sel);
const state = { config: null, me: null, cameras: [], allCameras: [], liveEls: new Map(), alertsUnread: 0, oldestAlert: null, pendingDevices: 0 };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const store = {
  get(key, fallback) { try { return JSON.parse(localStorage.getItem(key)) ?? fallback; } catch { return fallback; } },
  set(key, value) { try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* modo privado */ } },
};

// Erros em palavras: sem internet, Pi fora do ar, respostas padrão do servidor.
const HTTP_TEXT = {
  413: 'O arquivo é grande demais.',
  502: 'O Zóio não está respondendo no Pi (pode estar reiniciando ou sendo atualizado). Tente de novo em instantes.',
  503: 'O Zóio não está respondendo no Pi (pode estar reiniciando ou sendo atualizado). Tente de novo em instantes.',
  504: 'O Pi demorou demais para responder. Tente de novo.',
  507: 'O cartão do Pi está cheio: libere espaço no Pi e tente de novo.',
};

async function send(path, init) {
  try {
    return await fetch(path, init);
  } catch (err) {
    if (err.name === 'AbortError') throw err;
    throw new Error(navigator.onLine === false
      ? 'Sem internet neste aparelho.'
      : 'Sem conexão com o Pi. Confira a internet e se a VPN (Tailscale) está ligada.');
  }
}

async function failure(res) {
  let text = '';
  try { text = (await res.text()).trim(); } catch { /* resposta cortada */ }
  try {
    const data = JSON.parse(text);
    if (typeof data?.error === 'string') text = data.error;
  } catch { /* texto simples */ }
  // Corpo padrão do servidor ("500: Internal Server Error"), página de erro de um proxy ou código interno (sem_espaco).
  if (!text || /^\d{3}:/.test(text) || text.startsWith('<') || /^[a-z_]+$/.test(text)) {
    text = HTTP_TEXT[res.status] ?? (res.status >= 500
      ? `O Zóio teve um erro no Pi (${res.status}). Tente de novo; se continuar, veja o log no Pi: journalctl -u zoio -n 50`
      : `O Zóio recusou o pedido (${res.status}).`);
  }
  return new Error(text);
}

async function api(path, opts = {}, retry = true) {
  const res = await send(path, {
    ...opts,
    headers: opts.body ? { 'Content-Type': 'application/json' } : undefined,
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  // Sessão vencida ou aparelho revogado: entra de novo com a chave do aparelho.
  if (res.status === 401 && retry) {
    await ensureSession();
    return api(path, opts, false);
  }
  if (!res.ok) throw await failure(res);
  try {
    return await res.json();
  } catch {
    throw new Error('Resposta inesperada do Pi. Recarregue o app.');
  }
}

// ------------------------------------------------------------------ aparelho

let sessionPromise = null;
function ensureSession() {
  sessionPromise ??= authenticate().finally(() => { sessionPromise = null; });
  return sessionPromise;
}

function hideSplash() {
  $('#splash')?.remove();
}

function showPair(mode, rec) {
  hideSplash();
  $('#pair').hidden = false;
  $('#pair-wait').hidden = mode !== 'wait';
  $('#pair-revoked').hidden = mode !== 'revoked';
  $('#pair-unsupported').hidden = mode !== 'unsupported';
  if (mode === 'wait' && rec) {
    $('#pair-code').textContent = rec.code ?? '····-····';
    $('#pair-cmd').textContent = `sudo zoio aparelhos aprovar ${rec.code ?? ''}`;
    const name = $('#pair-name');
    if (document.activeElement !== name) name.value = rec.name ?? '';
    $('#pair-save').onclick = async () => {
      const value = name.value.trim();
      if (!value) return;
      await device.rename(rec, value);
      const res = await device.register(rec, value);
      $('#pair-status').textContent = res.error ? 'Não consegui salvar o nome.' : 'Nome salvo. Aguardando aprovação…';
    };
    $('#pair-ios').hidden = !(/iPhone|iPad/.test(navigator.userAgent));
  }
}

async function authenticate() {
  const me = await (await fetch('/api/devices/me')).json();
  if (!me.required || me.device) {
    state.me = me;
    return;
  }
  if (!device.supported()) {
    showPair('unsupported');
    return new Promise(() => {}); // sem chave, não há como seguir
  }
  const rec = await device.identity();
  for (;;) {
    try {
      if (!rec.id) {
        const reg = await device.register(rec);
        if (reg.status === 'revoked') {
          showPair('revoked');
          await sleep(30000);
          continue;
        }
        if (reg.error) throw new Error(reg.error.error ?? 'cadastro recusado');
      }
      const res = await device.login(rec);
      if (res.status === 'approved') {
        $('#pair').hidden = true;
        state.me = { required: true, device: res.device };
        return;
      }
      if (res.status === 'unknown') { // excluído da lista: pede acesso de novo
        rec.id = null;
        continue;
      }
      if (res.status === 'revoked') {
        showPair('revoked');
        await sleep(30000);
        continue;
      }
      if (res.status === 'pending') {
        showPair('wait', rec);
        $('#pair-status').textContent = 'Aguardando aprovação…';
      } else {
        throw new Error(res.status);
      }
    } catch (err) {
      showPair('wait', rec);
      $('#pair-status').textContent = `Sem resposta do Pi (${err.message}). Tentando de novo…`;
    }
    await sleep(4000);
  }
}

function toast(text, ms = 3500) {
  const el = $('#toast');
  el.textContent = text;
  el.hidden = false;
  clearTimeout(toast.t);
  toast.t = setTimeout(() => { el.hidden = true; }, ms);
}

const pad = (n) => String(n).padStart(2, '0');
const today = () => { const d = new Date(); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
const hhmm = (dvrTime) => dvrTime.slice(11, 16);
const mb = (bytes) => bytes ? `${(bytes / 1048576).toFixed(bytes > 1e8 ? 0 : 1)} MB` : '';
const camName = (n) => state.allCameras.find((c) => c.number === n)?.name ?? `Câmera ${n}`;
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) node.setAttribute(k, v === true ? '' : v);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined));
  return node;
}
// Ícone do conjunto que fica no index.html (<symbol id="i-...">).
function icon(name, cls = 'icon') {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('class', cls);
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  use.setAttribute('href', `#i-${name}`);
  svg.append(use);
  return svg;
}
const evIcon = (name, tone) => el('span', { class: `ev-icon ${tone}` }, icon(name));

// ------------------------------------------------------------------ ao vivo

let playerReady = null;
function loadPlayer() {
  playerReady ??= import('/live/video-stream.js').catch((err) => {
    toast('Não consegui carregar o player ao vivo. O go2rtc está rodando no Pi?');
    throw err;
  });
  return playerReady;
}

function makeStream(src, { controls }) {
  const v = document.createElement('video-stream');
  // MSE e HLS passam pelo mesmo endereço HTTPS do Zóio; nada de portas extras.
  v.mode = 'mse,hls';
  v.background = false;
  v.visibilityCheck = true; // para quando o app vai para segundo plano
  v.visibilityThreshold = 0.01; // e quando a câmera sai da tela (rolagem)
  queueMicrotask(() => {
    if (v.video) { v.video.controls = controls; v.video.muted = true; guardNativeFullscreen(v.video); }
    v.src = `/live/ws?src=${encodeURIComponent(src)}`;
  });
  return v;
}

// `allCameras` tem também as ocultas (só aparecem em Ajustes › Câmeras).
function setCameras(list) {
  state.allCameras = list;
  state.cameras = list.filter((c) => !c.hidden);
}

// Nome ou visibilidade mudou (aqui ou em outro aparelho): refaz o que mostra câmeras.
async function reloadCameras() {
  const cfg = await api('/api/config');
  state.config.cameras = cfg.cameras;
  setCameras(cfg.cameras);
  $('#grid').replaceChildren();
  state.liveEls.clear();
  if (currentView === 'live') renderGrid();
  if (currentView === 'single') route();
  if (currentView === 'settings') { renderCameraSettings(); renderPush(); }
  if ($('#rec-camera').childElementCount) fillCameraSelect($('#rec-camera'), Number($('#rec-camera').value));
}

async function renderGrid() {
  $('#grid-empty').hidden = state.cameras.length > 0;
  await loadPlayer();
  const grid = $('#grid');
  if (grid.childElementCount) return;
  for (const cam of state.cameras) {
    const tile = el('div', { class: 'tile', 'data-cam': cam.number, onclick: () => { location.hash = `#camera/${cam.number}`; } },
      el('span', { class: 'label' }, cam.name), el('span', { class: 'motion-chip' }, 'movimento'));
    grid.append(tile);
    tile.prepend(makeStream(cam.sub, { controls: false }));
    state.liveEls.set(cam.number, tile);
  }
}

function setCols(cols) {
  document.documentElement.style.setProperty('--cols', cols);
  for (const b of document.querySelectorAll('#layout-picker button')) b.classList.toggle('on', b.dataset.cols === String(cols));
  store.set('cols', cols);
}

async function renderSingle(number) {
  await loadPlayer();
  const cam = state.cameras.find((c) => c.number === number);
  if (!cam) { location.hash = '#ao-vivo'; return; }
  $('#single-name').textContent = cam.name;
  $('#single-rec').onclick = () => { location.hash = `#gravacoes?cam=${cam.number}`; };
  const box = $('#single-video');
  box.replaceChildren(makeStream(cam.main, { controls: true }), fullscreenButton(box));
  syncFullscreenButtons();
}

// ------------------------------------------------------------------ proporção e tela cheia

// O DVR manda a imagem "espremida" (sub 352x240, canais em 1080N 960x1080) e a
// câmera é 16:9: as caixas de vídeo têm a proporção do servidor e o vídeo estica até ela.
function applyAspect(aspect) {
  const [w, h] = (aspect || '16:9').split(':').map(Number);
  const root = document.documentElement.style;
  root.setProperty('--aspect', `${w} / ${h}`);
  root.setProperty('--aspect-n', (w / h).toFixed(4));
  document.body.classList.toggle('stretch', !!aspect);
}

const fsElement = () => document.fullscreenElement ?? document.webkitFullscreenElement ?? null;
const isFull = (box) => fsElement() === box || box.classList.contains('pseudo-full');

// A tela cheia é da caixa, não do <video>, para manter a proporção certa.
// O iPhone não tem tela cheia de elemento: lá a caixa ocupa a janela e basta deitar o celular.
async function enterFullscreen(box) {
  const request = box.requestFullscreen ?? box.webkitRequestFullscreen;
  if (request) {
    try {
      await request.call(box, { navigationUI: 'hide' });
      screen.orientation?.lock?.('landscape').catch(() => {}); // só o Android deixa
      return;
    } catch { /* sem permissão: usa a janela toda */ }
  }
  box.classList.add('pseudo-full');
  syncFullscreenButtons();
}

function exitFullscreen() {
  if (fsElement()) (document.exitFullscreen ?? document.webkitExitFullscreen).call(document)?.catch?.(() => {});
  document.querySelector('.pseudo-full')?.classList.remove('pseudo-full');
  syncFullscreenButtons();
}

function fullscreenButton(box) {
  return el('button', { class: 'fs-btn', type: 'button', 'aria-label': 'Tela cheia', onclick: (e) => {
    e.stopPropagation();
    isFull(box) ? exitFullscreen() : enterFullscreen(box);
  } }, icon('expand'));
}

function syncFullscreenButtons() {
  for (const box of document.querySelectorAll('.vbox')) {
    const btn = box.querySelector('.fs-btn');
    if (!btn) continue;
    const full = isFull(box);
    btn.setAttribute('aria-label', full ? 'Sair da tela cheia' : 'Tela cheia');
    btn.querySelector('use').setAttribute('href', full ? '#i-shrink' : '#i-expand');
  }
}

// O botão de tela cheia do próprio <video> mostraria a imagem espremida: troca pela caixa.
function guardNativeFullscreen(video) {
  video.setAttribute('controlslist', 'nofullscreen'); // Chrome e Android escondem o botão
  video.addEventListener('webkitbeginfullscreen', () => { // iPhone
    const box = video.closest('.vbox');
    if (!box) return;
    video.webkitExitFullscreen();
    enterFullscreen(box);
    setTimeout(() => video.play().catch(() => {}), 300);
  });
}

function setupFullscreen() {
  const changed = () => {
    const fs = fsElement();
    const box = fs?.tagName === 'VIDEO' ? fs.closest('.vbox') : null;
    if (box) { // Firefox, que não esconde o botão
      (document.exitFullscreen ?? document.webkitExitFullscreen).call(document)?.then?.(() => enterFullscreen(box), () => {});
      return;
    }
    if (!fs) screen.orientation?.unlock?.();
    syncFullscreenButtons();
  };
  document.addEventListener('fullscreenchange', changed);
  document.addEventListener('webkitfullscreenchange', changed);
  const player = $('#player-box');
  player.append(fullscreenButton(player));
  guardNativeFullscreen($('#player-video'));
}

function flashMotion(camera) {
  const tile = state.liveEls.get(camera);
  if (!tile) return;
  tile.classList.add('motion');
  clearTimeout(tile._t);
  tile._t = setTimeout(() => tile.classList.remove('motion'), 15000);
}

// ------------------------------------------------------------------ gravações

function fillCameraSelect(select, selected) {
  select.replaceChildren(...state.cameras.map((c) => el('option', { value: c.number, selected: c.number === selected }, c.name)));
}

async function searchRecordings() {
  const cam = Number($('#rec-camera').value);
  const date = $('#rec-date').value || today();
  const list = $('#rec-list');
  list.replaceChildren(el('li', { class: 'empty' }, 'Buscando no DVR…'));
  try {
    let items = await api(`/api/recordings?camera=${cam}&date=${date}`);
    if ($('#rec-motion').checked) items = items.filter((i) => i.motion);
    if (!items.length) { list.replaceChildren(el('li', { class: 'empty' }, 'Nenhuma gravação nesse dia.')); return; }
    list.replaceChildren(...items.map((it) => el('li', {},
      evIcon(it.motion ? 'motion' : 'rec', it.motion ? 'bad' : 'info'),
      el('div', { class: 'main' },
        el('div', {}, `${hhmm(it.begin)} – ${hhmm(it.end)} `, it.motion ? el('span', { class: 'tag' }, 'movimento') : null),
        el('div', { class: 'sub' }, mb(it.size))),
      el('button', { class: 'ghost small', onclick: () => openClip(it) }, icon('play'), 'Assistir'))));
  } catch (err) {
    list.replaceChildren(el('li', { class: 'empty' }, `Erro: ${err.message}`));
  }
}

let clipPoll = null;
async function openClip(item, startAt = 0) {
  clearTimeout(clipPoll);
  const box = $('#player');
  const status = $('#player-status');
  const video = $('#player-video');
  const link = $('#player-download');
  box.hidden = false;
  $('#player-box').hidden = true;
  link.hidden = true;
  video.removeAttribute('src');
  box.scrollIntoView({ behavior: 'smooth', block: 'start' });
  const bar = el('div', {});
  status.replaceChildren(el('div', {}, `${camName(item.camera)} · ${item.begin.slice(0, 16)}`), el('div', { class: 'sub muted' }, 'Pedindo ao DVR…'), el('div', { class: 'progress' }, bar));

  const show = (job) => {
    const pct = job.total ? Math.min(100, Math.round((job.received / job.total) * 100)) : null;
    bar.style.width = `${pct ?? 5}%`;
    status.children[1].textContent = {
      'na fila': 'Na fila (outro download em andamento)…',
      baixando: `Baixando do DVR… ${pct !== null ? pct + '%' : mb(job.received)}`,
      convertendo: 'Preparando o vídeo…',
      pronto: 'Pronto',
      erro: `Erro: ${job.error}`,
    }[job.state] ?? job.state;
    if (job.state === 'pronto') {
      status.querySelector('.progress')?.remove();
      video.src = job.url;
      if (startAt) video.addEventListener('loadedmetadata', () => { video.currentTime = Math.min(startAt, video.duration || startAt); }, { once: true });
      $('#player-box').hidden = false;
      link.href = `${job.url}?download=1`;
      link.hidden = false;
      video.play().catch(() => {});
      video.onerror = () => { status.children[1].textContent = 'Este navegador não toca H.265. Use o botão Baixar e abra no VLC.'; };
    } else if (job.state !== 'erro') {
      clipPoll = setTimeout(async () => show(await api(`/api/clips/${job.id}`)), 1000);
    }
  };
  try {
    show(await api('/api/clips', { method: 'POST', body: { camera: item.camera, file: item.file, begin: item.begin, end: item.end, size: item.size } }));
  } catch (err) {
    status.children[1].textContent = `Erro: ${err.message}`;
  }
}

function renderRecordings(params) {
  const visible = (n) => state.cameras.some((c) => c.number === n);
  const cam = [Number(params.get('cam')), Number($('#rec-camera').value)].find(visible) ?? state.cameras[0]?.number;
  fillCameraSelect($('#rec-camera'), cam);
  if (params.get('date')) $('#rec-date').value = params.get('date');
  if (!$('#rec-date').value) $('#rec-date').value = today();
  if (params.get('cam') || !$('#rec-list').childElementCount) searchRecordings();
}

// ------------------------------------------------------------------ alertas

function showPhoto(eventId) {
  const box = $('#lightbox');
  box.querySelector('img').src = `/api/portaria/photos/${eventId}.jpg`;
  box.hidden = false;
}

const PORTARIA_KINDS = new Set(['Portao', 'Garagem', 'Campainha', 'Conversa']);
const duration = (s) => `${Math.floor(s / 60)}:${pad(s % 60)}`;

// Portão, garagens e campainha: quem fez, o resultado e a foto daquela hora.
function portariaItem(ev, when, date) {
  const d = ev.detail ?? {};
  const failed = ev.status === 'Falhou';
  let title;
  let who = d.by ? `por ${d.by}` : null;
  if (ev.kind === 'Campainha') title = d.house_name ? `Campainha tocou: ${d.house_name}` : 'Campainha tocou';
  else if (ev.kind === 'Conversa') title = failed ? 'Conversa no portão não começou' : `Conversa no portão (${duration(d.seconds ?? 0)})`;
  else if (ev.kind === 'Portao') title = failed ? 'Portão não abriu' : 'Portão aberto';
  else if (ev.status === 'Abriu' || ev.status === 'Fechou') {
    title = `${d.name ?? 'Garagem'} ${ev.status === 'Abriu' ? 'abriu' : 'fechou'}`;
    who = 'pelo controle ou na mão';
  } else title = failed ? `${d.name ?? 'Garagem'}: comando falhou` : `${d.name ?? 'Garagem'}: ${ev.status.toLowerCase()}`;
  const tag = { Campainha: ['bell', 'campainha'], Portao: ['gate', 'portão'], Garagem: ['gate', 'garagem'], Conversa: ['gate', 'conversa'] }[ev.kind];
  const symbol = { Campainha: 'bell', Portao: 'gate', Garagem: 'garage', Conversa: 'mic' }[ev.kind];
  return el('li', {},
    d.photo
      ? el('img', { class: 'thumb', src: `/api/portaria/photos/${ev.id}.jpg`, alt: `Foto: ${title}`, loading: 'lazy', onclick: () => showPhoto(ev.id) })
      : evIcon(symbol, failed ? 'bad' : ev.kind === 'Campainha' ? 'warn' : 'ok'),
    el('div', { class: 'main' },
      el('div', {}, `${title} `, el('span', { class: failed ? 'tag' : `tag ${tag[0]}` }, tag[1])),
      el('div', { class: 'sub' }, [who, when.toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'medium' }), failed ? d.error : null].filter(Boolean).join(' · '))),
    ev.camera ? el('a', { class: 'ghost small', href: `#gravacoes?cam=${ev.camera}&date=${date}` }, icon('rec'), 'Gravação') : null);
}

function alertItem(ev) {
  const when = new Date(ev.received_at * 1000);
  const date = `${when.getFullYear()}-${pad(when.getMonth() + 1)}-${pad(when.getDate())}`;
  if (PORTARIA_KINDS.has(ev.kind)) return portariaItem(ev, when, date);
  return el('li', {},
    evIcon('motion', 'bad'),
    el('div', { class: 'main' },
      el('div', {}, ev.name ?? camName(ev.camera), ' ', el('span', { class: 'tag' }, ev.kind === 'VideoMotion' ? 'movimento' : ev.kind)),
      el('div', { class: 'sub' }, when.toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'medium' }))),
    el('a', { class: 'ghost small', href: `#gravacoes?cam=${ev.camera}&date=${date}` }, icon('rec'), 'Gravação'));
}

async function loadAlerts(more = false) {
  const list = $('#alert-list');
  const qs = more && state.oldestAlert ? `?before=${state.oldestAlert}` : '';
  const rows = await api(`/api/events${qs}`);
  if (!more) list.replaceChildren();
  if (!rows.length && !more) list.append(el('li', { class: 'empty' }, 'Nenhum alerta ainda.'));
  list.append(...rows.map(alertItem));
  if (rows.length) state.oldestAlert = rows[rows.length - 1].id;
  $('#alert-more').hidden = rows.length < 100;
}

function setBadge(n) {
  state.alertsUnread = n;
  const b = $('#alert-badge');
  b.hidden = n === 0;
  b.textContent = n > 99 ? '99+' : n;
}

function listenEvents() {
  const src = new EventSource('/api/events/stream');
  src.onmessage = (msg) => {
    const ev = JSON.parse(msg.data);
    if (ev.type === 'device') {
      if (ev.status === 'pending') toast(`Aparelho novo pedindo acesso: ${ev.name}. Aprove em Ajustes.`, 6000);
      refreshDevices();
      return;
    }
    if (ev.type === 'portaria') { portariaUpdate(ev); return; }
    if (ev.type === 'cameras') { reloadCameras().catch(() => {}); return; }
    if (ev.type === 'porta' || ev.type === 'campainha') {
      const list = $('#alert-list');
      list.querySelector('.empty')?.remove();
      if (list.childElementCount) list.prepend(alertItem(ev));
      if (ev.type === 'campainha') { ringed(ev); return; }
      const d = ev.detail ?? {};
      if (d.by && d.device_id !== state.me?.device?.id) {
        toast(ev.status === 'Falhou' ? `${d.name}: comando de ${d.by} falhou.` : `${d.name}: ${ev.status.toLowerCase()} por ${d.by}.`, 5000);
      }
      return;
    }
    if (ev.type !== 'motion') return;
    if (ev.status === 'Start') {
      flashMotion(ev.camera);
      const list = $('#alert-list');
      list.querySelector('.empty')?.remove();
      if (list.childElementCount) list.prepend(alertItem(ev));
      if (currentView !== 'alerts') setBadge(state.alertsUnread + 1);
    }
  };
  src.onerror = () => {
    updateStatus();
    // Com 401 o navegador desiste da conexão; entra de novo e reabre.
    if (src.readyState === EventSource.CLOSED) {
      setTimeout(() => ensureSession().catch(() => {}).finally(listenEvents), 5000);
    }
  };
}

// ------------------------------------------------------------------ notificações

function b64ToBytes(b64) {
  const s = atob(b64.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (b64.length % 4)) % 4));
  return Uint8Array.from(s, (c) => c.charCodeAt(0));
}

async function pushSubscription() {
  if (!('serviceWorker' in navigator) || !('PushManager' in window)) return null;
  const reg = await navigator.serviceWorker.ready;
  return reg.pushManager.getSubscription();
}

async function renderPush() {
  const info = $('#push-info');
  const supported = 'serviceWorker' in navigator && 'PushManager' in window && state.config.push_key;
  const sub = supported ? await pushSubscription() : null;
  const isIOS = /iPhone|iPad/.test(navigator.userAgent);
  const standalone = matchMedia('(display-mode: standalone)').matches || navigator.standalone;
  if (!supported) {
    info.textContent = isIOS && !standalone
      ? 'No iPhone, primeiro adicione o Zóio à Tela de Início (Compartilhar › Adicionar à Tela de Início) e abra por lá.'
      : 'Este navegador não aceita notificações (é preciso abrir pelo endereço https do Tailscale).';
    $('#push-on').hidden = true;
    return;
  }
  const chosen = new Set(store.get('pushCameras', state.cameras.map((c) => c.number)));
  $('#push-cameras').replaceChildren(...state.cameras.map((c) => el('label', {},
    el('input', { type: 'checkbox', value: c.number, checked: chosen.has(c.number) }), c.name)));
  info.textContent = sub ? 'Ativas neste aparelho. Marque as câmeras que devem avisar.' : 'Receba um aviso quando uma câmera detectar movimento.';
  $('#push-on').textContent = sub ? 'Salvar câmeras' : 'Ativar neste aparelho';
  $('#push-test').hidden = !sub;
  $('#push-off').hidden = !sub;
}

async function enablePush() {
  try {
    const perm = await Notification.requestPermission();
    if (perm !== 'granted') { toast('Permissão de notificação negada.'); return; }
    const reg = await navigator.serviceWorker.ready;
    const sub = (await reg.pushManager.getSubscription()) ?? await subscribePush(reg);
    const cameras = [...document.querySelectorAll('#push-cameras input:checked')].map((i) => Number(i.value));
    store.set('pushCameras', cameras);
    await api('/api/push/subscribe', { method: 'POST', body: { subscription: sub.toJSON(), cameras } });
    toast('Notificações ativadas.');
  } catch (err) {
    toast(pushErrorText(err), 12000);
  }
  renderPush();
}

// O navegador fala com o serviço de push dele (no Android, o FCM do Google), não com o Pi.
// Às vezes o primeiro registro falha logo depois de abrir o navegador, então tenta mais uma vez.
async function subscribePush(reg) {
  const opts = { userVisibleOnly: true, applicationServerKey: b64ToBytes(state.config.push_key) };
  try {
    return await reg.pushManager.subscribe(opts);
  } catch (err) {
    if (err.name !== 'AbortError') throw err;
    await new Promise((r) => setTimeout(r, 2000));
    return reg.pushManager.subscribe(opts);
  }
}

function pushErrorText(err) {
  if (err.name === 'AbortError' && /push service/i.test(err.message)) {
    return 'Não deu para ativar: o navegador não conseguiu falar com o serviço de notificações do Google. '
      + 'Use o Chrome, confira se o Google Play Services pode usar dados em segundo plano '
      + 'e se o VPN ou um bloqueador de anúncios não está barrando o Google (mtalk.google.com).';
  }
  return `Não deu para ativar: ${err.message}`;
}

async function disablePush() {
  const sub = await pushSubscription();
  if (sub) {
    await api('/api/push/unsubscribe', { method: 'POST', body: { endpoint: sub.endpoint } }).catch(() => {});
    await sub.unsubscribe();
  }
  toast('Notificações desativadas.');
  renderPush();
}

// ------------------------------------------------------------------ portaria

const HOLD_MS = 1200;
const gate = { door: 'portao', nonce: null, nonceAt: 0, timer: 0, busy: false, chips: '' };
const ACTION_LABEL = { abrir: 'abrir', fechar: 'fechar', acionar: 'acionar' };
const portaria = () => state.config.portaria ?? { doors: [] };
const currentDoor = () => portaria().doors.find((d) => d.id === gate.door) ?? portaria().doors[0];
const serverNow = () => Date.now() / 1000 + (state.clockSkew ?? 0); // relógio do Pi

// Mesma regra do servidor (que confere de novo): fechar só com o sensor dizendo "aberta".
function doorActions(d) {
  if (d.kind === 'portao') return ['abrir'];
  if (serverNow() < d.moving_until) return ['parar'];
  if (!d.sensor || d.unsure || d.open === null) return ['acionar'];
  return [d.open ? 'fechar' : 'abrir'];
}

function setupGate() {
  const p = portaria();
  $('#gate-btn').hidden = !(p.enabled && p.allowed);
}

function doorState(d) {
  if (d.kind === 'portao') return null;
  if (serverNow() < d.moving_until) return ['moving', 'em movimento'];
  if (d.open === true) return ['open', 'aberta'];
  if (d.open === false) return ['closed', 'fechada'];
  return null;
}

// Um desafio pedido antes, para o comando (principalmente o Parar) sair na hora.
async function takeNonce() {
  let nonce = Date.now() - gate.nonceAt < 90000 ? gate.nonce : null;
  gate.nonce = null;
  nonce ??= await device.challenge();
  device.challenge().then((n) => { gate.nonce = n; gate.nonceAt = Date.now(); }).catch(() => {});
  return nonce;
}

async function openGateSheet(door) {
  const p = portaria();
  if (!(p.enabled && p.allowed)) return;
  if (door) gate.door = door;
  if (!p.doors.some((d) => d.id === gate.door)) gate.door = p.doors[0]?.id ?? 'portao';
  const wasHidden = $('#gate').hidden;
  $('#gate').hidden = false;
  if (wasHidden) {
    gate.nonceAt = 0;
    takeNonce().then((n) => { gate.nonce = n; gate.nonceAt = Date.now(); }).catch(() => {});
    clearInterval(gate.timer);
    gate.timer = setInterval(tickGate, 1000); // contagem do Parar e vídeo pronto
  }
  renderGateSheet(true);
}

function closeGateSheet() {
  endTalk();
  $('#gate').hidden = true;
  $('#gate-ring').hidden = true;
  $('#gate-video').replaceChildren(); // desliga o vídeo
  clearInterval(gate.timer);
  if (location.hash.startsWith('#portaria')) history.replaceState(null, '', '#ao-vivo');
}

const chipsSignature = () => `${gate.door}|` + portaria().doors.map((d) => `${d.id}:${d.name}:${doorState(d)?.[0] ?? ''}`).join(',');

function renderChips() {
  const p = portaria();
  $('#gate-doors').replaceChildren(...p.doors.map((d) => {
    const st = doorState(d);
    return el('button', {
      class: `door-chip${d.id === gate.door ? ' on' : ''}`, type: 'button', role: 'tab', 'aria-selected': String(d.id === gate.door),
      onclick: () => { if (gate.door !== d.id) { gate.door = d.id; renderGateSheet(true); } },
    }, d.name, st ? el('span', { class: `tag ${st[0]}` }, st[1]) : null);
  }));
  $('#gate-doors').hidden = p.doors.length < 2;
  gate.chips = chipsSignature();
}

function tickGate() {
  if (chipsSignature() !== gate.chips) renderChips(); // fim do tempo de manobra
  renderGateControls();
}

async function renderGateSheet(changedDoor) {
  const p = portaria();
  $('#gate-offline').hidden = p.online !== false;
  renderChips();
  const door = currentDoor();
  $('#gate-title').textContent = p.doors.length > 1 ? 'Portaria' : (door?.name ?? 'Portão');
  renderTalk();
  if (changedDoor) {
    resetHold(undefined, '');
    const cam = state.cameras.find((c) => c.number === door?.camera);
    const box = $('#gate-video');
    box.replaceChildren();
    if (cam) {
      await loadPlayer().catch(() => {});
      if (!$('#gate').hidden && currentDoor()?.id === door.id) box.replaceChildren(makeStream(cam.sub, { controls: false }));
    }
  }
  renderGateControls();
}

// Fechar a garagem de longe só com o vídeo dela rodando na tela.
function needsVideo(door, action) {
  return door.kind === 'garagem' && (action === 'fechar' || action === 'acionar');
}
function videoPlaying() {
  const v = $('#gate-video video');
  return !!v && v.readyState >= 2 && !v.paused;
}

function renderGateControls() {
  const door = currentDoor();
  const hold = $('#gate-hold');
  const stop = $('#gate-stop');
  if (!door) {
    hold.hidden = true; stop.hidden = true;
    $('#gate-status').textContent = portaria().online === false ? '' : 'Nenhuma porta encontrada na placa do porteiro.';
    return;
  }
  const action = doorActions(door)[0];
  const moving = action === 'parar';
  stop.hidden = !moving;
  hold.hidden = moving;
  if (moving) {
    const left = Math.max(0, Math.ceil(door.moving_until - serverNow()));
    if (!gate.busy) $('#gate-status').textContent = `${door.name} em movimento (${left} s). Toque em Parar se precisar.`;
    return;
  }
  if (gate.busy || hold.classList.contains('done') || hold.classList.contains('failed')) return;
  const waiting = needsVideo(door, action) && (!door.camera ? 'nocam' : !videoPlaying() ? 'wait' : null);
  hold.disabled = !!waiting || portaria().online === false;
  $('#gate-hold-label').textContent = waiting === 'nocam' ? 'Sem câmera' : `Segure para ${ACTION_LABEL[action] ?? action}`;
  $('#gate-status').textContent =
    portaria().online === false ? '' :
    waiting === 'nocam' ? 'Para fechar pelo app, defina a câmera desta garagem (ZOIO_GARAGE_CAMERAS).' :
    waiting === 'wait' ? 'Esperando o vídeo da garagem para liberar o botão.' :
    action === 'acionar' ? (door.unsure ? 'Depois de parar, o próximo toque pode abrir ou fechar, conforme a central do motor.' : 'Sem leitura do sensor: o mesmo toque abre, para ou fecha.') :
    'Mantenha o botão apertado até completar o círculo.';
}

function resetHold(label, status) {
  const btn = $('#gate-hold');
  btn.classList.remove('done', 'failed');
  btn.style.setProperty('--p', 0);
  btn.disabled = false;
  if (label !== undefined) $('#gate-hold-label').textContent = label;
  if (status !== undefined) $('#gate-status').textContent = status;
}

// Segurar evita abrir com um toque sem querer (no bolso, por exemplo).
function bindHold(btn, action) {
  let start = 0;
  let raf = 0;
  const stop = () => {
    if (!raf) return;
    cancelAnimationFrame(raf);
    raf = 0;
    btn.style.setProperty('--p', 0);
  };
  const tick = (t) => {
    const p = Math.min(1, (t - start) / HOLD_MS);
    btn.style.setProperty('--p', p);
    if (p < 1) { raf = requestAnimationFrame(tick); return; }
    raf = 0;
    action();
  };
  const begin = (e) => {
    if (btn.disabled || raf) return;
    e.preventDefault();
    start = performance.now();
    raf = requestAnimationFrame(tick);
  };
  btn.addEventListener('pointerdown', (e) => { btn.setPointerCapture?.(e.pointerId); begin(e); });
  for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) btn.addEventListener(name, stop);
  btn.addEventListener('keydown', (e) => { if ((e.key === ' ' || e.key === 'Enter') && !e.repeat) begin(e); });
  btn.addEventListener('keyup', (e) => { if (e.key === ' ' || e.key === 'Enter') stop(); });
  btn.addEventListener('contextmenu', (e) => e.preventDefault());
}

const DONE_TEXT = { Aberto: 'aberto', Abrindo: 'abrindo', Fechando: 'fechando', Parado: 'parado', Acionado: 'acionado' };

async function doGateAction(action) {
  const door = currentDoor();
  if (!door || gate.busy) return;
  action ??= doorActions(door)[0];
  if (needsVideo(door, action) && !videoPlaying()) return renderGateControls();
  const btn = action === 'parar' ? $('#gate-stop') : $('#gate-hold');
  gate.busy = true;
  btn.disabled = true;
  if (action !== 'parar') $('#gate-hold-label').textContent = 'Enviando…';
  $('#gate-status').textContent = '';
  let res;
  try {
    const rec = await device.identity();
    res = await device.portaria(rec, door.id, action, await takeNonce());
    if (res.status === 401 && res.data?.error === 'aparelho_nao_autorizado') { // sessão vencida
      await ensureSession();
      res = await device.portaria(rec, door.id, action);
    }
  } catch (err) {
    res = { status: 0, data: { error: err.message } };
  }
  gate.busy = false;
  btn.disabled = false;
  const at = (ts) => new Date(ts * 1000).toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' });
  if (res.status === 200) {
    navigator.vibrate?.(80);
    $('#gate-status').textContent = `${door.name}: ${DONE_TEXT[res.data.status] ?? res.data.status} às ${at(res.data.received_at)}.`;
    if (door.kind === 'portao') {
      btn.classList.add('done');
      $('#gate-hold-label').textContent = 'Aberto';
      setTimeout(() => { if (!$('#gate').hidden) { resetHold(); renderGateControls(); } }, 6000);
    }
    return;
  }
  const reason = res.data?.detail?.error ?? res.data?.error ?? `erro ${res.status}`;
  if (action === 'parar') {
    $('#gate-status').textContent = `Não consegui parar: ${reason}`;
    return;
  }
  btn.classList.add('failed');
  $('#gate-hold-label').textContent = 'Não foi';
  $('#gate-status').textContent = `Não consegui ${ACTION_LABEL[action] ?? action}: ${reason}`;
  setTimeout(() => { if (!$('#gate').hidden) { resetHold(); renderGateControls(); } }, 3000);
}

function portariaUpdate(ev) {
  const p = portaria();
  p.online = ev.online;
  p.doors = ev.doors;
  p.talk = ev.talk;
  p.talking = ev.talking;
  if (!$('#gate').hidden) renderGateSheet(false);
}

// ------------------------------------------------------------------ conversa no portão
// Estilo rádio: segure para falar, solte para ouvir. O áudio vai pelo Zóio
// (WebSocket) até a placa do portão, que não tem cancelamento de eco.

const talk = { state: 'idle', ws: null, ctx: null, stream: null, speaker: null, holding: false, started: 0, timer: 0, reason: null, last: '' };

function renderTalk() {
  const p = portaria();
  $('#talk').hidden = !p.talk;
  const mine = talk.state !== 'idle';
  $('#talk-start').hidden = talk.state === 'live';
  $('#talk-live').hidden = talk.state !== 'live';
  $('#talk-start').disabled = mine || !!p.talking || p.online === false;
  $('#talk-start-label').textContent = talk.state === 'connecting' ? 'Chamando…' : 'Conversar';
  if (talk.state === 'live') $('#talk-time').textContent = duration(Math.floor((Date.now() - talk.started) / 1000));
  else if (!mine) $('#talk-status').textContent = p.talking ? `${p.talking} está conversando no portão.` : talk.last;
}

function talkStatus(text) {
  $('#talk-status').textContent = text;
}

async function startTalk() {
  if (talk.state !== 'idle') return;
  talk.state = 'connecting';
  talk.reason = null;
  renderTalk();
  talkStatus('Ligando o microfone…');
  // O áudio precisa ser criado no toque (iPhone).
  const ctx = new (window.AudioContext || window.webkitAudioContext)({ latencyHint: 'interactive' });
  talk.ctx = ctx;
  try {
    if (!navigator.mediaDevices?.getUserMedia || !ctx.audioWorklet) throw new Error('este navegador não tem o que a conversa precisa');
    const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    if (talk.ctx !== ctx) { stream.getTracks().forEach((t) => t.stop()); return; } // encerrada no meio
    talk.stream = stream;
    await ctx.audioWorklet.addModule('/web/conversa-worklet.js');
    const mic = new AudioWorkletNode(ctx, 'zoio-microfone');
    const sink = ctx.createGain();
    sink.gain.value = 0; // o microfone só precisa ser processado, não tocado
    ctx.createMediaStreamSource(stream).connect(mic).connect(sink).connect(ctx.destination);
    mic.port.onmessage = (e) => { if (talk.holding && talk.ws?.readyState === WebSocket.OPEN) talk.ws.send(e.data); };
    talk.speaker = new AudioWorkletNode(ctx, 'zoio-alto-falante', { outputChannelCount: [1] });
    talk.speaker.connect(ctx.destination);
    await ctx.resume();

    talkStatus('Chamando a placa do portão…');
    const rec = await device.identity();
    let hello = await device.talkHello(rec);
    if (!hello) { await ensureSession(); hello = await device.talkHello(rec); }
    if (!hello) throw new Error('sem permissão de portaria');
    if (talk.ctx !== ctx) return;
    const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/portaria/conversa`);
    ws.binaryType = 'arraybuffer';
    talk.ws = ws;
    ws.onopen = () => ws.send(JSON.stringify(hello));
    ws.onmessage = (e) => {
      if (typeof e.data !== 'string') { talk.speaker?.port.postMessage(e.data, [e.data]); return; }
      const msg = JSON.parse(e.data);
      if (msg.type === 'pronto') {
        talk.state = 'live';
        talk.started = Date.now();
        talk.timer = setInterval(renderTalk, 1000);
        navigator.vibrate?.(60);
        talkStatus('Segure o botão para falar e solte para ouvir.');
        renderTalk();
      } else if (msg.type === 'fim') {
        talk.reason = msg.motivo;
      }
    };
    ws.onclose = () => endTalk(talk.reason ?? (talk.state === 'live' ? 'a conexão caiu' : 'não consegui falar com o Zóio'));
  } catch (err) {
    endTalk(err.name === 'NotAllowedError'
      ? 'o microfone foi bloqueado; libere o microfone para o Zóio nas permissões do navegador'
      : err.message);
  }
}

function endTalk(reason) {
  if (talk.state === 'idle') return;
  const ws = talk.ws;
  talk.ws = null;
  if (ws) {
    ws.onclose = null;
    if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'fim' }));
    ws.close();
  }
  talk.stream?.getTracks().forEach((t) => t.stop());
  talk.ctx?.close().catch(() => {});
  clearInterval(talk.timer);
  const wasLive = talk.state === 'live';
  const seconds = wasLive ? Math.floor((Date.now() - talk.started) / 1000) : 0;
  Object.assign(talk, { state: 'idle', ctx: null, stream: null, speaker: null, holding: false, timer: 0 });
  $('#talk-ptt').classList.remove('on');
  talk.last = !reason || reason === 'encerrada'
    ? (wasLive ? `Conversa encerrada (${duration(seconds)}).` : '')
    : wasLive ? `Conversa encerrada: ${reason}.` : `Não deu para conversar: ${reason}.`;
  talkStatus(talk.last);
  renderTalk();
}

// Aperte para falar: enquanto segura, o som do portão fica mudo (sem eco).
function bindPushToTalk(btn) {
  const press = (e) => {
    if (talk.state !== 'live' || talk.holding) return;
    e.preventDefault();
    talk.holding = true;
    talk.speaker?.port.postMessage('mute');
    btn.classList.add('on');
    talkStatus('Falando… solte para ouvir.');
  };
  const release = () => {
    if (!talk.holding) return;
    talk.holding = false;
    talk.speaker?.port.postMessage('unmute');
    btn.classList.remove('on');
    if (talk.state === 'live') talkStatus('Ouvindo. Segure o botão para falar.');
  };
  btn.addEventListener('pointerdown', (e) => { btn.setPointerCapture?.(e.pointerId); press(e); });
  for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) btn.addEventListener(name, release);
  btn.addEventListener('keydown', (e) => { if ((e.key === ' ' || e.key === 'Enter') && !e.repeat) press(e); });
  btn.addEventListener('keyup', (e) => { if (e.key === ' ' || e.key === 'Enter') release(); });
  btn.addEventListener('contextmenu', (e) => e.preventDefault());
}

function ringed(ev) {
  const p = portaria();
  if (!(p.enabled && p.allowed)) return;
  // aparelho de uma casa só abre a portaria quando tocam a campainha dela
  const house = state.me?.device?.house;
  const d = ev.detail ?? {};
  if (d.house_name && house && d.house !== house) return;
  const at = new Date(ev.received_at * 1000).toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' });
  openGateSheet('portao');
  $('#gate-ring').textContent = `Tocaram a campainha${d.house_name ? ` (${d.house_name})` : ''} às ${at}.`;
  $('#gate-ring').hidden = false;
  navigator.vibrate?.([300, 150, 300]);
}

// ------------------------------------------------------------------ ajustes

function hevcSupport() {
  const mse = window.ManagedMediaSource || window.MediaSource;
  return !!mse && mse.isTypeSupported('video/mp4; codecs="hvc1.1.6.L153.B0"');
}

const kv = (k, v) => el('li', {}, el('span', {}, k), el('span', {}, v));
const wifiQuality = (dbm) => dbm >= -65 ? 'bom' : dbm >= -75 ? 'fraco: o áudio pode picotar' : 'ruim: precisa de repetidor';
const when = (ts) => ts ? new Date(ts * 1000).toLocaleString('pt-BR', { dateStyle: 'short', timeStyle: 'short' }) : '—';

function setSettingsBadge(n) {
  state.pendingDevices = n;
  const b = $('#settings-badge');
  b.hidden = n === 0;
  b.textContent = n;
}

function shortUA(ua) {
  const os = /iPhone/.test(ua) ? 'iPhone' : /iPad/.test(ua) ? 'iPad' : /Android/.test(ua) ? 'Android'
    : /Windows/.test(ua) ? 'Windows' : /Mac OS X/.test(ua) ? 'Mac' : /Linux/.test(ua) ? 'Linux' : '';
  const nav = /Edg\//.test(ua) ? 'Edge' : /Firefox\//.test(ua) ? 'Firefox' : /Chrome\//.test(ua) ? 'Chrome' : /Safari\//.test(ua) ? 'Safari' : '';
  return [os, nav].filter(Boolean).join(' ');
}

function deviceItem(d) {
  const [cls, label] = {
    pending: ['wait', 'aguardando'],
    approved: ['ok', d.role === 'pc' ? 'PC da análise' : d.admin ? 'administrador' : 'aprovado'],
    revoked: ['off', 'revogado'],
  }[d.status] ?? ['off', d.status];
  const details = [
    d.status === 'pending' ? `pediu em ${when(d.created_at)}` : `visto em ${when(d.last_seen)}`,
    d.status === 'pending' ? null : `código ${d.code}`, // o código do aparelho novo é conferido na tela dele
    d.user,
    d.user_agent ? shortUA(d.user_agent) : null,
  ].filter(Boolean).join(' · ');
  const act = async (path, question) => {
    if (question && !confirm(question)) return;
    try {
      await api(`/api/devices/${d.id}/${path}`, { method: 'POST', body: {} });
    } catch (err) {
      toast(err.message);
    }
    refreshDevices();
  };
  const actions = [];
  if (d.status === 'pending') actions.push(el('button', { class: 'ghost small danger', onclick: () => act('revoke', `Recusar o pedido de "${d.name}"?`) }, 'Recusar'));
  if (d.status === 'approved' && !d.current) actions.push(el('button', { class: 'ghost small danger', onclick: () => act('revoke', `Revogar "${d.name}"? Ele perde o acesso na hora.`) }, 'Revogar'));
  if (d.status === 'revoked') actions.push(el('button', { class: 'ghost small', onclick: () => act('delete', `Excluir "${d.name}"? Ele poderá pedir acesso de novo.`) }, 'Excluir'));
  const gateOn = portaria().enabled;
  const bells = portaria().bells ?? [];
  const houses = gateOn && d.status === 'approved' && d.gate && bells.length > 1;
  if (gateOn && d.status === 'approved' && d.role !== 'pc') { // o PC da análise nunca usa a portaria
    actions.push(el('button', { class: 'ghost small', onclick: () => setGatePermission(d, !d.gate) }, d.gate ? 'Bloquear portaria' : 'Liberar portaria'));
  }
  if (houses) actions.push(houseSelect(d, bells));
  const houseName = houses ? bells.find((b) => b.house === d.house)?.name : null;
  return el('li', {},
    evIcon('phone', { wait: 'warn', ok: 'info', off: 'muted' }[cls]),
    el('div', { class: 'main' },
      el('div', {}, d.name, d.current ? ' (este aparelho) ' : ' ', el('span', { class: `tag ${cls}` }, label),
        gateOn && d.status === 'approved' && d.gate ? el('span', { class: 'tag gate' }, 'portaria') : null,
        houseName ? el('span', { class: 'tag bell' }, houseName) : null),
      el('div', { class: 'sub' }, details)),
    el('div', { class: 'dev-actions' }, ...actions));
}

// Com uma campainha por casa: de qual casa este aparelho recebe o aviso.
function houseSelect(d, bells) {
  const select = el('select', { 'aria-label': `Campainha que "${d.name}" recebe` },
    el('option', { value: '', selected: d.house == null }, 'todas'),
    ...bells.map((b) => el('option', { value: b.house, selected: b.house === d.house }, b.name)));
  select.addEventListener('change', async () => {
    try {
      await api(`/api/devices/${d.id}/house`, { method: 'POST', body: { house: select.value ? Number(select.value) : null } });
      if (d.current) {
        state.config = await api('/api/config');
        state.me.device = state.config.device;
      }
    } catch (err) {
      toast(err.message);
    }
    refreshDevices();
  });
  return el('label', { class: 'dev-house' }, 'Campainha', select);
}

async function setGatePermission(d, allow) {
  const question = allow
    ? `Deixar "${d.name}" usar a portaria? Ele poderá abrir o portão, mexer nas garagens e receber a campainha.`
    : `Tirar de "${d.name}" a permissão de portaria?`;
  if (!confirm(question)) return;
  try {
    await api(`/api/devices/${d.id}/gate`, { method: 'POST', body: { allow } });
    if (d.current) {
      state.config = await api('/api/config');
      state.me.device = state.config.device;
      setupGate();
    }
  } catch (err) {
    toast(err.message);
  }
  refreshDevices();
}

function approveForm() {
  const code = el('input', { type: 'text', placeholder: 'ABCD-EFGH', maxlength: 9, autocomplete: 'off', 'aria-label': 'Código do aparelho novo' });
  const admin = el('input', { type: 'checkbox' });
  const gate = el('input', { type: 'checkbox' });
  const gateOn = portaria().enabled;
  const submit = async (e) => {
    e.preventDefault();
    const body = { code: code.value, admin: admin.checked };
    if (gateOn) body.gate = gate.checked;
    try {
      const d = await api('/api/devices/approve', { method: 'POST', body });
      toast(`Aprovado: ${d.name}.`);
      code.value = '';
    } catch (err) {
      toast(err.message);
    }
    refreshDevices();
  };
  return el('li', { class: 'column' },
    el('form', { onsubmit: submit },
      el('div', {}, 'Aprovar aparelho novo'),
      el('div', { class: 'sub' }, 'Digite o código que aparece na tela dele.'),
      el('div', { class: 'dev-approve' }, code, el('button', { type: 'submit' }, 'Aprovar')),
      el('label', { class: 'check' }, admin, 'pode aprovar outros aparelhos'),
      gateOn ? el('label', { class: 'check' }, gate, 'pode usar a portaria (portão, garagens e campainha)') : null));
}

async function refreshDevices() {
  if (!state.me?.device?.admin) return;
  let items;
  try {
    items = await api('/api/devices');
  } catch (err) {
    $('#device-list').replaceChildren(el('li', { class: 'empty' }, err.message));
    return;
  }
  const pending = items.filter((d) => d.status === 'pending');
  setSettingsBadge(pending.length);
  if (currentView !== 'settings') return;
  $('#device-list').replaceChildren(approveForm(), ...items.map(deviceItem));
}

function cameraItem(c) {
  const input = el('input', { type: 'text', maxlength: 40, value: c.name, placeholder: c.default_name, autocomplete: 'off', 'aria-label': `Nome da câmera ${c.number}` });
  const save = el('button', { class: 'ghost small cam-save', type: 'submit', hidden: true }, 'Salvar');
  const update = async (body, done) => {
    try {
      await api(`/api/cameras/${c.number}`, { method: 'POST', body });
      toast(done);
      await reloadCameras();
    } catch (err) {
      toast(err.message);
    }
  };
  // Enquanto edita o nome, o Salvar toma o lugar do Ocultar (no celular não cabem os dois).
  input.addEventListener('input', () => {
    save.hidden = input.value.trim() === c.name;
    input.closest('li').classList.toggle('editing', !save.hidden);
  });
  const rename = (e) => {
    e.preventDefault();
    const name = input.value.trim();
    if (name === c.name) return;
    update({ name }, name ? 'Nome salvo.' : `Voltou ao nome original: ${c.default_name}.`);
  };
  const toggle = el('button', { class: 'ghost small', type: 'button', 'aria-pressed': c.hidden, onclick: () => update({ hidden: !c.hidden }, c.hidden ? `${c.name} voltou a aparecer.` : `${c.name} ficou oculta.`) },
    icon(c.hidden ? 'eye' : 'eye-off'), c.hidden ? 'Mostrar' : 'Ocultar');
  return el('li', { class: `cam-item${c.hidden ? ' off' : ''}` },
    evIcon(c.hidden ? 'eye-off' : 'live', c.hidden ? 'muted' : 'info'),
    el('form', { class: 'main row', onsubmit: rename }, el('span', { class: 'cam-num' }, c.number), input, save),
    toggle);
}

function renderCameraSettings() {
  const admin = !!state.me?.device?.admin;
  $('#cameras-card').hidden = !admin;
  if (admin) $('#camera-list').replaceChildren(...state.allCameras.map(cameraItem));
}

async function renderSettings() {
  renderCameraSettings();
  renderPush();
  const me = state.me?.device;
  $('#device-info').replaceChildren(
    ...(me ? [kv('Nome', me.name), kv('Código', me.code), kv('Permissão', me.admin ? 'administrador' : 'comum')] : []),
    ...(me && portaria().enabled ? [kv('Portaria', me.gate ? 'pode usar' : 'sem permissão')] : []),
    kv('Vídeo H.265 ao vivo', hevcSupport() ? 'suportado' : 'não suportado (peça H.264 no fluxo secundário do DVR)'),
    kv('Usuário Tailscale', state.config.user ?? '—'));
  $('#device-rename').hidden = !me;
  if (me) {
    $('#device-name').value = me.name;
    $('#device-name-save').onclick = async () => {
      const name = $('#device-name').value.trim();
      if (!name) return;
      try {
        const r = await api('/api/devices/rename', { method: 'POST', body: { name } });
        me.name = r.name;
        toast('Nome salvo.');
        renderSettings();
      } catch (err) {
        toast(err.message);
      }
    };
  }
  $('#devices-card').hidden = !me?.admin;
  if (me?.admin) refreshDevices();
  try {
    const s = await api('/api/status');
    $('#server-info').replaceChildren(
      kv('Ao vivo (go2rtc)', s.live ? 'ok' : 'parado'),
      kv('Alertas do DVR', s.alerts ? 'conectado' : (s.alerts_error ?? 'desconectado')),
      kv('Último alerta', s.last_event_at ? new Date(s.last_event_at * 1000).toLocaleString('pt-BR') : '—'),
      kv('Porteiro', s.portaria ? (s.portaria_online ? 'conectado' : `desconectado: ${s.portaria_error ?? 'sem resposta'}`) : (s.portaria_error ?? 'não configurado')),
      ...(s.portaria_online && s.portaria_wifi != null ? [kv('Wi-Fi do porteiro', `${s.portaria_wifi} dBm (${wifiQuality(s.portaria_wifi)})`)] : []),
      kv('Espaço no cartão', s.disk?.free != null ? `${gb(s.disk.free)} livres de ${gb(s.disk.total)}${s.disk.low ? ' (pouco)' : ''}` : '—'),
      kv('Versão', state.config.version));
    renderDiskWarn(s.disk);
    $('#gate-test').hidden = !(s.portaria && me?.admin);
  } catch (err) {
    $('#server-info').replaceChildren(kv('Servidor', `erro: ${err.message}`));
  }
}

async function updateStatus() {
  const dot = $('#status');
  try {
    const s = await api('/api/status');
    if (s.time) state.clockSkew = s.time - Date.now() / 1000;
    const low = Boolean(s.disk?.low);
    dot.className = `status ${s.live && s.alerts && !low ? 'ok' : s.live ? 'warn' : 'bad'}`;
    dot.title = !s.live ? 'Ao vivo parado' : low ? 'Pouco espaço no cartão do Pi' : s.alerts ? 'Tudo ok' : `Alertas: ${s.alerts_error}`;
    renderDiskWarn(s.disk);
  } catch {
    dot.className = 'status bad';
    dot.title = 'Sem conexão com o Pi';
  }
}

// Cartão do Pi abaixo da folga livre (ZOIO_MIN_FREE_MB): o Zóio já apagou as cópias de
// gravações que podia; daí em diante não baixa gravação nova e a busca de pessoas espera.
const DISK_GUIDE = 'https://github.com/JonasSprocatti/Z-io#cartão-do-pi-cheio';
function renderDiskWarn(disk) {
  const box = $('#disk-warn');
  box.hidden = !disk?.low;
  if (!disk?.low) return;
  box.replaceChildren(
    `Cartão do Pi quase cheio: ${gb(disk.free ?? 0)} livres, e o Zóio deixa pelo menos ${gb(disk.reserve)} sobrando. Até liberar espaço, o app não abre gravações e a busca de pessoas espera. `,
    isAdmin() ? 'Apague buscas antigas na aba Pessoas ou ' : '',
    el('a', { href: DISK_GUIDE, target: '_blank', rel: 'noopener' }, isAdmin() ? 'libere espaço no Pi' : 'Veja como liberar espaço no Pi'),
    '.');
}

// ------------------------------------------------------------------ pessoas nas gravações

// pi: o Pi também analisa buscas (desligado por padrão: só o PC de casa analisa; o Pi guarda o resultado)
const ppl = { scan: null, pc: null, pi: false, offset: 0, timer: 0, personTimer: 0, total: -1, people: [], sheetPassage: null };
const isAdmin = () => Boolean(state.config?.device?.admin);
const RUNNING = new Set(['na fila', 'rodando', 'cancelando']);
const STUCK_AFTER = 180; // segundos sem avançar (o Pi conta): a busca parece parada
const SCAN_LABEL = { 'na fila': 'Na fila', rodando: 'Analisando', cancelando: 'Parando…', pronta: 'Pronta', cancelada: 'Parada', erro: 'Erro' };
const CAM_STATE = { 'na fila': 'na fila', listando: 'listando as gravações', analisando: 'analisando', pronta: 'pronta', erro: 'erro' };
const inputTime = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
const dvrToDate = (t) => new Date(t.replace(' ', 'T'));
const dayMonth = (t) => `${t.slice(8, 10)}/${t.slice(5, 7)}`;
const shortWhen = (t) => `${dayMonth(t)} ${t.slice(11, 16)}`;
const gb = (bytes) => (bytes >= 1e9 ? `${(bytes / 1e9).toFixed(bytes >= 1e10 ? 0 : 1).replace(/\.0$/, '').replace('.', ',')} GB` : `${Math.round(bytes / 1e6)} MB`);
function dur(s) {
  s = Math.round(s);
  if (s < 60) return `${s} s`;
  const m = Math.floor(s / 60);
  if (m < 60) return s % 60 ? `${m} min ${pad(s % 60)} s` : `${m} min`;
  return `${Math.floor(m / 60)}h${pad(m % 60)}`;
}
const sentence = (text) => `${text.charAt(0).toUpperCase()}${text.slice(1)}${/[.!?]$/.test(text) ? '' : '.'}`;
function period(begin, end) {
  return begin.slice(0, 10) === end.slice(0, 10) ? `${dayMonth(begin)}, ${begin.slice(11, 16)} às ${end.slice(11, 16)}` : `${shortWhen(begin)} a ${shortWhen(end)}`;
}

async function renderPeople(path, params) {
  clearTimeout(ppl.timer);
  clearTimeout(ppl.personTimer);
  const [, sub, raw] = path.split('/');
  for (const id of ['ppl-home', 'ppl-scan', 'ppl-person']) $(`#${id}`).hidden = true;
  if (!isAdmin()) {
    $('#ppl-worker').hidden = false;
    $('#ppl-worker').textContent = 'Só um aparelho administrador usa a busca de pessoas.';
    return;
  }
  if (sub === 'busca') return openScan(Number(raw));
  if (sub === 'pessoa') return openPerson(Number(raw));
  $('#ppl-home').hidden = false;
  fillScanForm(params);
  return loadPeopleHome();
}

function fillScanForm(params) {
  const chosen = new Set((params.get('cams') ?? store.get('pplCams', []).join(',')).split(',').filter(Boolean).map(Number));
  $('#ppl-cams').replaceChildren(...state.cameras.map((c) => el('label', {},
    el('input', { type: 'checkbox', value: c.number, checked: chosen.has(c.number) }), c.name)));
  const now = new Date();
  now.setSeconds(0, 0);
  if (params.get('inicio')) $('#ppl-begin').value = params.get('inicio');
  else if (!$('#ppl-begin').value) $('#ppl-begin').value = inputTime(new Date(now - 3 * 3600e3));
  if (params.get('fim')) $('#ppl-end').value = params.get('fim');
  else if (!$('#ppl-end').value) $('#ppl-end').value = inputTime(now);
  if (params.get('minimo')) $('#ppl-min').value = params.get('minimo');
  const runner = params.get('onde') ?? store.get('pplRunner', null);
  if (runner === 'pc' || runner === 'pi') $('#ppl-runner').value = runner;
  updateEstimate();
}

function scanFormValues() {
  const cameras = [...document.querySelectorAll('#ppl-cams input:checked')].map((i) => Number(i.value));
  const begin = $('#ppl-begin').value;
  const end = $('#ppl-end').value;
  return { cameras, begin, end, min_stay: Number($('#ppl-min').value), runner: ppl.pi ? $('#ppl-runner').value : 'pc' };
}

function updateEstimate() {
  const v = scanFormValues();
  const hours = (new Date(v.end) - new Date(v.begin)) / 3600e3;
  const out = $('#ppl-estimate');
  if (!v.cameras.length) { out.textContent = 'Escolha as câmeras que mostram o lugar.'; return; }
  if (!(hours > 0)) { out.textContent = 'O fim precisa ser depois do começo.'; return; }
  const total = hours * v.cameras.length;
  out.textContent = `${dur(hours * 3600)} × ${v.cameras.length} câmera${v.cameras.length > 1 ? 's' : ''} = ${dur(total * 3600)} de gravação para analisar. A previsão de quanto falta aparece depois de alguns minutos.`;
}

async function createScan(e) {
  e.preventDefault();
  const v = scanFormValues();
  if (!v.cameras.length) { toast('Escolha pelo menos uma câmera.'); return; }
  store.set('pplCams', v.cameras);
  if (ppl.pi) store.set('pplRunner', v.runner);
  try {
    const scan = await api('/api/pessoas/buscas', { method: 'POST', body: { ...v, begin: v.begin.replace('T', ' '), end: v.end.replace('T', ' ') } });
    location.hash = `#pessoas/busca/${scan.id}`;
  } catch (err) {
    toast(err.message, 5000);
  }
}

// Avisos do serviço do Pi (zoio-pessoas). Com a análise só no PC (o padrão), ele só lê as fotos
// de "Procurar por foto": aí só avisa se houver foto esperando por ele.
function renderWorker(w, photosWaiting) {
  const box = $('#ppl-worker');
  let text = '';
  if (ppl.pi) {
    if (!w.online) text = 'O serviço de análise do Pi (zoio-pessoas) não está rodando, então as buscas do Pi ficam na fila. Atualize o Zóio no Pi (sudo ./deploy/install.sh) ou veja o que houve com: sudo systemctl status zoio-pessoas';
    else if (w.error) text = `Serviço de análise do Pi com problema: ${w.error}`;
    else if (!w.faces) text = 'Sem o modelo de rostos no Pi: as buscas do Pi acham as pessoas, mas não reconhecem rostos. Rode o instalador de novo (sudo ./deploy/install.sh).';
  } else if (photosWaiting) {
    if (!w.online) text = 'O serviço do Pi que lê as fotos (zoio-pessoas) não está rodando, então as fotos enviadas esperam. Veja o que houve com: sudo systemctl status zoio-pessoas';
    else if (w.error) text = `O Pi não conseguiu ler as fotos: ${w.error}`;
  }
  box.textContent = text;
  box.hidden = !text;
}

// PC de casa (modo PC): a análise roda num programa no PC, que manda o resultado para cá.
const PC_GUIDE = 'https://github.com/JonasSprocatti/Z-io/blob/main/docs/pessoas.md#analisar-no-pc-de-casa';
const pcOn = () => Boolean(ppl.pc?.online);
const timeOf = (ts) => new Date(ts * 1000).toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' });

function renderPcState() {
  const pc = ppl.pc ?? {};
  const out = $('#ppl-pc-state');
  const guide = el('a', { href: PC_GUIDE, target: '_blank', rel: 'noopener' }, 'como instalar no PC');
  $('#ppl-runner-field').hidden = !ppl.pi; // só o PC analisa: não há o que escolher
  $('#ppl-pi').checked = ppl.pi;
  const lead = ppl.pi ? 'O PC de casa' : 'A análise roda no PC de casa, que';
  if (ppl.pi && $('#ppl-runner').value !== 'pc') {
    out.replaceChildren('O Pi 3 analisa perto de 1 hora de gravação por hora. Para muitas horas, use o PC de casa.');
  } else if (pc.online) {
    const what = [pc.system, pc.threads ? `${pc.threads} núcleos` : null].filter(Boolean).join(', ');
    out.replaceChildren(`${lead} está conectado (${what})${pc.faces === false ? ', sem o modelo de rostos' : ''}.`);
  } else if (pc.at) {
    out.replaceChildren(`${lead} está desligado (visto às ${timeOf(pc.at)}). A busca espera na fila até você abrir o Zóio no PC.`);
  } else {
    out.replaceChildren(`${lead} ainda não foi ligado ao Zóio: veja `, guide, '. Até lá, a busca espera na fila.');
  }
}

// "Deixar o Pi analisar também": desligado (o padrão), todas as buscas vão para o PC de casa.
async function setPiAnalysis(e) {
  const on = e.target.checked;
  if (on && !confirm('Deixar o Pi analisar também? O Pi 3 leva horas por busca e fica ocupado enquanto isso. Você escolhe onde analisar em cada busca.')) {
    e.target.checked = false;
    return;
  }
  try {
    ppl.pi = (await api('/api/pessoas/ajustes', { method: 'POST', body: { pi: on } })).pi;
    if (!ppl.pi) toast('Pronto: só o PC de casa analisa. Buscas que estavam com o Pi passam para o PC.', 5000);
  } catch (err) {
    e.target.checked = ppl.pi;
    toast(err.message, 5000);
  }
  renderPcState();
  loadPeopleHome();
}

async function loadPeopleHome() {
  let data;
  try {
    data = await api('/api/pessoas');
  } catch (err) {
    $('#ppl-scans').replaceChildren(el('li', { class: 'empty' }, `Erro: ${err.message}`));
    return;
  }
  ppl.pc = data.pc;
  ppl.pi = data.pi !== false; // (um Pi de antes da 0.8.3 não manda: lá o Pi sempre analisa)
  if (ppl.pi && !store.get('pplRunner', null) && !new URLSearchParams(location.hash.split('?')[1] ?? '').get('onde')) {
    $('#ppl-runner').value = data.pc?.at ? 'pc' : 'pi'; // primeira vez: o PC, se ele já se apresentou
  }
  renderPcState();
  renderWorker(data.worker, data.procuradas.some((p) => p.photos.some((f) => f.state === 'pendente')));
  ppl.people = data.procuradas;
  $('#ppl-scans').replaceChildren(...(data.buscas.length ? [el('li', { class: 'list-title' }, 'Buscas'), ...data.buscas.map(scanItem)] : []));
  renderPeopleList(data.procuradas);
  if (data.buscas.some((b) => RUNNING.has(b.state))) {
    ppl.timer = setTimeout(() => { if (currentView === 'people' && !$('#ppl-home').hidden) loadPeopleHome(); }, 8000);
  }
}

function scanItem(b) {
  const running = RUNNING.has(b.state);
  const pct = Math.round((b.progress || 0) * 100);
  const found = b.total ? `${b.stayed} ${b.stayed === 1 ? 'parou' : 'pararam'} · ${b.total} pessoa${b.total === 1 ? '' : 's'} no total` : (b.state === 'pronta' ? 'ninguém apareceu' : '');
  const tone = { pronta: b.stayed ? 'warn' : 'ok', erro: 'bad', cancelada: 'muted' }[b.state] ?? 'info';
  const bar = running ? el('div', { class: 'progress' }, el('div', { style: `width:${Math.max(pct, 2)}%` })) : null;
  const eta = b.state === 'rodando' ? (b.detail?.eta ? ` · faltam ~${b.detail.eta_text}` : ' · calculando quanto falta…') : '';
  const where = running ? (b.runner === 'pc' ? ` · no PC${pcOn() ? '' : ' (desligado)'}` : ' · no Pi') : '';
  const stuck = b.state === 'rodando' && b.idle >= STUCK_AFTER ? ` · sem avançar há ${dur(b.idle)}` : '';
  return el('li', { class: 'clickable', onclick: () => { location.hash = `#pessoas/busca/${b.id}`; } },
    evIcon('person-search', tone),
    el('div', { class: 'main' },
      el('div', {}, `${SCAN_LABEL[b.state] ?? b.state}${b.state === 'rodando' ? ` ${pct}%` : ''}`, found ? el('span', { class: 'muted' }, ` · ${found}`) : null),
      el('div', { class: 'sub' }, `${b.cameras.map(camName).join(', ')} · ${period(b.begin, b.end)}${where}${eta}${stuck}`),
      bar));
}

function renderPeopleList(people) {
  const list = $('#ppl-people');
  if (!people.length) { list.replaceChildren(); return; }
  list.replaceChildren(...people.map((p) => {
    const ready = p.photos.filter((f) => f.state === 'pronta').length;
    const sub = p.photos.length ? `${p.photos.length} foto${p.photos.length > 1 ? 's' : ''}${ready < p.photos.length ? `, ${ready} com rosto` : ''}` : 'sem fotos ainda';
    return el('li', { class: 'clickable', onclick: () => { location.hash = `#pessoas/pessoa/${p.id}`; } },
      p.photos.length ? el('img', { class: 'ppl-avatar', src: p.photos[0].url, alt: '', loading: 'lazy' }) : evIcon('person', 'muted'),
      el('div', { class: 'main' }, el('div', {}, p.name), el('div', { class: 'sub' }, sub)));
  }));
}

// ---- uma busca

async function openScan(id, refresh = false) {
  clearTimeout(ppl.timer);
  $('#ppl-scan').hidden = false;
  let scan;
  try {
    scan = await api(`/api/pessoas/buscas/${id}`);
  } catch (err) {
    $('#ppl-scan-status').replaceChildren(el('p', {}, `Erro: ${err.message}`));
    return;
  }
  if (currentView !== 'people' || $('#ppl-scan').hidden) return;
  const changed = !refresh || scan.total !== ppl.total || scan.state !== ppl.scan?.state;
  ppl.scan = scan;
  ppl.pc = scan.pc ?? ppl.pc;
  ppl.total = scan.total;
  $('#ppl-scan-title').textContent = period(scan.begin, scan.end);
  const action = $('#ppl-scan-action');
  action.textContent = RUNNING.has(scan.state) ? 'Parar' : 'Apagar';
  action.classList.toggle('danger', !RUNNING.has(scan.state));
  action.disabled = scan.state === 'cancelando';
  renderScanStatus(scan);
  if (!refresh) {
    const select = $('#ppl-filter-cam');
    select.replaceChildren(el('option', { value: '' }, 'Todas as câmeras'), ...scan.cameras.map((c) => el('option', { value: c }, camName(c))));
  }
  if (changed) {
    loadTimeline(scan);
    loadPassages(true);
  }
  if (RUNNING.has(scan.state)) ppl.timer = setTimeout(() => openScan(id, true), 5000);
}

function renderScanStatus(scan) {
  const d = scan.detail ?? {};
  const running = RUNNING.has(scan.state);
  const pct = Math.round((scan.progress || 0) * 100);
  const onPc = scan.runner === 'pc';
  const pcBusy = pcOn() && ppl.pc?.scan && ppl.pc.scan !== scan.id;
  const queued = onPc
    ? (pcOn() ? (pcBusy ? 'Na fila do PC de casa: começa quando ele terminar a busca atual.' : 'Na fila do PC de casa. Começa em instantes.') : 'Na fila do PC de casa, que está desligado: começa quando você abrir o Zóio no PC.')
    : 'Na fila do Pi. Começa quando a busca anterior terminar.';
  const note = scan.error ? ` ${sentence(scan.error)}` : '';
  const head = {
    'na fila': queued,
    rodando: `Analisando no ${onPc ? 'PC' : 'Pi'}: ${pct}%${d.eta ? `, faltam ~${d.eta_text}` : ', calculando quanto falta…'}${onPc && !pcOn() ? ' (o PC parou de responder)' : ''}`,
    // (se quem está com a busca não confirmar em 2 min, o Zóio para por ele: veja release_stale)
    cancelando: `Parando… ${onPc ? 'O PC termina de mandar ao Pi as pessoas que já achou.' : 'O Pi para no próximo trecho.'} Se não confirmar em 2 minutos, a busca para assim mesmo.`,
    pronta: scan.total ? `Pronta: ${scan.stayed} pessoa${scan.stayed === 1 ? '' : 's'} ${scan.stayed === 1 ? 'parou' : 'pararam'} na frente das câmeras, ${scan.total} apareceram no total.` : 'Pronta: ninguém apareceu nas câmeras nesse período.',
    cancelada: `Parada antes do fim (${pct}%).${note} O que foi achado até ali está abaixo.`,
    erro: `A busca não deu certo.${note || ' Falha na busca.'} Depois de corrigir, faça a busca de novo.`,
  }[scan.state] ?? scan.state;
  const rows = Object.entries(d.cameras ?? {}).map(([cam, c]) => {
    const parts = [CAM_STATE[c.state] ?? c.state];
    if (c.until && c.state === 'analisando') parts[0] += ` (vídeo das ${c.until.slice(11, 16)})`;
    if (c.people) parts.push(`${c.stayed} ${c.stayed === 1 ? 'parou' : 'pararam'}, ${c.people} no total`);
    if (c.bytes) parts.push(`baixado ${gb(c.received)} de ${gb(c.bytes)}`);
    return el('li', {}, el('span', {}, camName(Number(cam))), el('span', {}, parts.join(' · ') + (c.errors?.length ? ` · ${c.errors.join('; ')}` : '')));
  });
  // Há quanto tempo não avança (o Pi conta, para não depender do relógio do celular): é assim que se vê se travou.
  const idle = scan.state === 'rodando' ? scan.idle : null;
  const stuck = idle != null && idle >= STUCK_AFTER;
  // Esperando espaço: no Pi (ou no PC) a análise não baixa mais nada até liberar a folga livre;
  // com o cartão do Pi cheio e a busca no PC, as pessoas achadas esperam no PC.
  const space = scan.state === 'rodando' ? d.space : null;
  let warn = null;
  if (scan.state === 'rodando' && !onPc && scan.worker_online === false) {
    warn = 'O serviço de análise do Pi não está rodando, então a busca não anda. Atualize o Zóio no Pi (sudo ./deploy/install.sh) ou veja o que houve com: sudo systemctl status zoio-pessoas';
  } else if (space?.where === 'pc') {
    warn = `Esperando espaço no disco do PC: ${gb(space.free ?? 0)} livres, e a análise deixa pelo menos ${gb(space.reserve)} sobrando. Libere espaço no PC e a busca continua sozinha.`;
  } else if (space) { // (o aviso do alto da tela diz como liberar espaço no Pi)
    warn = `Esperando espaço no cartão do Pi: ${gb(space.free ?? 0)} livres, e o Zóio deixa pelo menos ${gb(space.reserve)} sobrando. A busca continua sozinha quando liberar espaço.`;
  } else if (scan.state === 'rodando' && onPc && scan.disk?.low) {
    warn = 'Com o cartão do Pi quase cheio, as pessoas que o PC achar esperam no PC até liberar espaço no Pi.';
  } else if (stuck && (!onPc || pcOn())) {
    warn = `Sem avançar há ${dur(idle)}. Se chegar a 15 min, ${onPc ? 'o programa do PC' : 'o Zóio'} recomeça a análise sozinho, de onde parou.`;
  }
  const fresh = idle != null && !stuck ? (idle < 10 ? 'atualizado agora' : `atualizado há ${dur(idle)}`) : null;
  // Ritmo em horas de gravação: "MB/s" engana quando quem segura é a análise, não a rede.
  const tech = [fresh, d.pace ? `1 h de gravação a cada ${dur(3600 / d.pace)}` : null, d.detect_ms ? `${d.detect_ms} ms por quadro analisado` : null].filter(Boolean).join(' · ');
  const other = onPc ? 'pi' : 'pc';
  // Com a análise no Pi desligada, só dá para passar do Pi para o PC.
  const move = ['na fila', 'rodando'].includes(scan.state) && (other === 'pc' || scan.pi !== false)
    ? el('div', { class: 'ppl-where' },
      el('button', { class: 'ghost small', type: 'button', onclick: () => moveScan(scan, other) }, other === 'pc' ? 'Passar para o PC de casa' : 'Passar para o Pi'),
      other === 'pc' && !pcOn() ? el('span', { class: 'muted small-print' }, 'O PC está desligado agora.') : null)
    : null;
  $('#ppl-scan-status').replaceChildren(...[
    el('div', { class: running ? '' : 'muted' }, head),
    running ? el('div', { class: 'progress' }, el('div', { style: `width:${Math.max(pct, 2)}%` })) : null,
    warn ? el('p', { class: 'notice ppl-stuck' }, warn) : null,
    rows.length ? el('ul', { class: 'kv ppl-cams' }, ...rows) : null,
    tech && running ? el('div', { class: 'sub muted small-print' }, tech) : null,
    move,
  ].filter(Boolean));
}

async function moveScan(scan, runner) {
  const toPc = runner === 'pc';
  const question = scan.state === 'rodando'
    ? `Passar esta busca para o ${toPc ? 'PC de casa' : 'Pi'}? ${toPc ? 'O Pi' : 'O PC'} para onde está e ${toPc ? 'o PC' : 'o Pi'} continua dali, sem perder o que já achou.`
    : `Analisar esta busca no ${toPc ? 'PC de casa' : 'Pi'}?`;
  if (!confirm(toPc && !pcOn() ? `${question} O PC está desligado agora: a busca espera por ele.` : question)) return;
  try {
    await api(`/api/pessoas/buscas/${scan.id}/onde`, { method: 'POST', body: { runner } });
  } catch (err) {
    toast(err.message);
  }
  openScan(scan.id, true);
}

async function loadTimeline(scan) {
  const box = $('#ppl-timeline');
  let items;
  try {
    items = await api(`/api/pessoas/buscas/${scan.id}/linha`);
  } catch {
    box.hidden = true;
    return;
  }
  const t0 = dvrToDate(scan.begin).getTime();
  const span = Math.max(dvrToDate(scan.end).getTime() - t0, 1);
  const at = (t) => Math.min(100, Math.max(0, ((dvrToDate(t).getTime() - t0) / span) * 100));
  const rows = scan.cameras.map((cam) => el('div', { class: 'tl-row' },
    el('span', { class: 'tl-label' }, camName(cam)),
    el('div', { class: 'tl-track' }, ...items.filter((it) => it.camera === cam).map((it) => el('button', {
      type: 'button',
      class: `tl-mark${it.stayed ? ' on' : ''}`,
      style: `left:${at(it.begin).toFixed(3)}%;width:${it.stayed ? Math.max(0.6, (it.seconds * 1000 / span) * 100).toFixed(3) : 0.3}%`,
      title: `${it.begin.slice(11, 19)} · ${it.stayed ? 'ficou' : 'passou'} ${dur(it.seconds)}`,
      'aria-label': `${camName(cam)}, ${it.begin.slice(11, 19)}, ${it.stayed ? 'ficou' : 'passou'} ${dur(it.seconds)}`,
      onclick: () => openPassageById(it.id),
    })))));
  const ticks = [0, 0.25, 0.5, 0.75, 1].map((f) => {
    const d = new Date(t0 + f * span);
    return el('span', {}, `${pad(d.getHours())}:${pad(d.getMinutes())}${span < 600e3 ? `:${pad(d.getSeconds())}` : ''}`);
  });
  box.replaceChildren(...rows, el('div', { class: 'tl-axis' }, ...ticks));
  box.hidden = false;
}

async function loadPassages(reset) {
  const scan = ppl.scan;
  if (!scan) return;
  const list = $('#ppl-list');
  if (reset) {
    ppl.offset = 0;
    list.replaceChildren(el('li', { class: 'empty' }, 'Carregando…'));
  }
  const filter = $('#ppl-filter .on')?.dataset.f ?? 'paradas';
  const q = new URLSearchParams({ filtro: filter, ordem: $('#ppl-order').value, offset: ppl.offset, limit: 120 });
  if ($('#ppl-filter-cam').value) q.set('camera', $('#ppl-filter-cam').value);
  let items;
  try {
    items = await api(`/api/pessoas/buscas/${scan.id}/passagens?${q}`);
  } catch (err) {
    list.replaceChildren(el('li', { class: 'empty' }, `Erro: ${err.message}`));
    return;
  }
  if (reset) list.replaceChildren();
  const multiDay = scan.begin.slice(0, 10) !== scan.end.slice(0, 10);
  list.append(...items.map((p) => passageItem(p, multiDay)));
  ppl.offset += items.length;
  $('#ppl-more').hidden = items.length < 120;
  if (!list.childElementCount) {
    const empty = {
      paradas: RUNNING.has(scan.state) ? 'Ninguém parou na frente das câmeras até agora.' : 'Ninguém parou na frente das câmeras. Veja em Todas quem só passou.',
      todas: RUNNING.has(scan.state) ? 'Ninguém apareceu até agora.' : 'Ninguém apareceu nas câmeras nesse período.',
      rostos: 'Nenhum rosto ficou nítido o bastante (a pessoa precisa passar perto da câmera, de frente).',
    }[filter];
    list.replaceChildren(el('li', { class: 'empty' }, empty));
  }
}

function passageTags(p) {
  const tags = [];
  if (p.match) tags.push(el('span', { class: `tag ${p.match.by === 'rosto' ? 'match' : 'info'}` }, p.match.by === 'rosto' ? `rosto ${p.match.label}` : p.match.label));
  if (p.video) tags.push(el('span', { class: 'tag info' }, 'vídeo'));
  if (p.faces) tags.push(el('span', { class: 'tag off' }, 'rosto'));
  if (p.night) tags.push(el('span', { class: 'tag off' }, 'noite'));
  return tags.length ? el('div', { class: 'tags' }, ...tags) : null;
}

function passageSummary(p) {
  if (p.still) return `Parado no mesmo lugar ${dur(p.seconds)}: pode não ser gente`;
  return p.stayed ? `Ficou ${dur(p.seconds)}` : `Passou (${dur(p.seconds)} na imagem)`;
}

function passageItem(p, withDate = false) {
  return el('li', { class: `ppl-item${p.stayed && !p.still ? ' stayed' : ''}`, tabindex: 0, role: 'button', onclick: () => openPassage(p), onkeydown: (e) => { if (e.key === 'Enter') openPassage(p); } },
    el('img', { class: 'ppl-thumb', src: p.thumb, alt: '', loading: 'lazy' }),
    el('div', { class: 'main' },
      el('div', {}, withDate ? `${dayMonth(p.begin)} ${p.begin.slice(11, 19)}` : p.begin.slice(11, 19)),
      el('div', { class: 'sub' }, `${camName(p.camera)} · ${passageSummary(p)}`),
      passageTags(p)));
}

// ---- detalhe de uma passagem

async function openPassageById(id) {
  try {
    openPassage(await api(`/api/pessoas/passagens/${id}`));
  } catch (err) {
    toast(err.message);
  }
}

function closePassage() {
  const sheet = $('#ppl-sheet');
  sheet.querySelector('video')?.pause();
  sheet.hidden = true;
  $('#ppl-sheet-media').replaceChildren();
  ppl.sheetPassage = null;
}

function openPassage(p) {
  ppl.sheetPassage = p;
  $('#ppl-sheet').hidden = false;
  $('#ppl-sheet-title').textContent = `${camName(p.camera)} · ${shortWhen(p.begin)}`;
  const media = $('#ppl-sheet-media');
  if (p.video) {
    const note = el('p', { class: 'ppl-media-note', hidden: true }, 'Este navegador não toca H.265. Use Baixar vídeo e abra no VLC.');
    const video = el('video', { src: p.video, poster: p.frame, controls: true, playsinline: true, preload: 'metadata' });
    video.onerror = () => { note.hidden = false; };
    media.replaceChildren(video, note);
  } else {
    media.replaceChildren(el('img', { src: p.frame, alt: `Quadro com a pessoa marcada, ${p.begin.slice(11, 19)}` }));
  }
  const info = [
    ['Apareceu', p.begin.slice(11, 19)],
    ['Sumiu', p.end.slice(11, 19)],
    ['Tempo na imagem', dur(p.seconds)],
    ['Vista em', `${p.sightings} quadro${p.sightings > 1 ? 's' : ''} (um a cada ~2 s)`],
  ];
  if (p.clip === 2) info.push(['Vídeo', 'começo e fim da visita (a visita foi longa)']);
  if (p.match) info.push(['Comparação', p.match.by === 'rosto' ? `rosto ${p.match.label} (${Math.round(p.match.score * 100)}%)` : `roupa parecida (${Math.round(p.match.score * 100)}%)`]);
  $('#ppl-sheet-info').replaceChildren(...info.map(([k, v]) => kv(k, v)));
  const actions = [
    el('button', { class: 'ghost small', type: 'button', onclick: () => showSimilar(p) }, icon('search'), 'Parecidos'),
    el('button', { class: 'ghost small', type: 'button', onclick: () => showWho(p) }, icon('person'), 'Quem é?'),
  ];
  if (p.video) actions.push(el('a', { class: 'ghost small', href: `${p.video}?download=1` }, icon('download'), 'Baixar vídeo'));
  if (p.file?.FileName) actions.push(el('button', { class: 'ghost small', type: 'button', onclick: () => openFullRecording(p) }, icon('rec'), 'Gravação inteira'));
  $('#ppl-sheet-actions').replaceChildren(...actions);
  const extra = [el('div', { class: 'ppl-crops' },
    el('img', { src: p.thumb, alt: 'Recorte da pessoa' }),
    p.face ? el('img', { src: p.face, alt: 'Rosto' }) : null)];
  $('#ppl-sheet-extra').replaceChildren(...extra);
}

async function showSimilar(p) {
  const box = el('div', {}, el('p', { class: 'muted' }, 'Procurando parecidos…'));
  $('#ppl-sheet-extra').replaceChildren(box);
  try {
    const items = await api(`/api/pessoas/passagens/${p.id}/parecidos`);
    if (!items.length) { box.replaceChildren(el('p', { class: 'muted' }, 'Nada parecido nas buscas feitas.')); return; }
    box.replaceChildren(el('h3', { class: 'ppl-section' }, 'Parecidos (rosto ou roupa)'), el('ul', { class: 'ppl-list compact' }, ...items.map((it) => passageItem(it, true))));
  } catch (err) {
    box.replaceChildren(el('p', { class: 'muted' }, `Erro: ${err.message}`));
  }
}

function showWho(p) {
  const select = el('select', { 'aria-label': 'Pessoa' },
    el('option', { value: '' }, 'Pessoa nova…'),
    ...ppl.people.map((x) => el('option', { value: x.id }, x.name)));
  const name = el('input', { maxlength: 60, placeholder: 'Nome', 'aria-label': 'Nome da pessoa nova' });
  select.onchange = () => { name.hidden = Boolean(select.value); };
  const form = el('form', { class: 'row ppl-who', onsubmit: async (e) => {
    e.preventDefault();
    const body = select.value ? { procurada: Number(select.value) } : { name: name.value };
    try {
      const person = await api(`/api/pessoas/passagens/${p.id}/procurada`, { method: 'POST', body });
      toast(`Guardado em ${person.name}. As buscas por foto dela já usam esta passagem.`, 5000);
      ppl.people = (await api('/api/pessoas')).procuradas;
      $('#ppl-sheet-extra').replaceChildren();
    } catch (err) {
      toast(err.message, 5000);
    }
  } }, select, name, el('button', { type: 'submit' }, 'Guardar'));
  $('#ppl-sheet-extra').replaceChildren(
    el('p', { class: 'muted small-print' }, p.faces ? 'Guarde o rosto e a roupa desta passagem numa pessoa, para achar os outros momentos em que ela aparece.' : 'Esta passagem não tem rosto nítido; fica guardada só a cor da roupa (serve para o mesmo dia).'),
    form);
}

function openFullRecording(p) {
  closePassage();
  const f = p.file;
  const start = Math.max(0, (dvrToDate(p.begin) - dvrToDate(f.BeginTime)) / 1000 - 5);
  location.hash = `#gravacoes?cam=${p.camera}&date=${p.begin.slice(0, 10)}`;
  setTimeout(() => openClip({ camera: p.camera, file: f.FileName, begin: f.BeginTime, end: f.EndTime, size: f.FileLength ? parseInt(f.FileLength, 16) * 1024 : null }, start), 50);
}

// ---- pessoas procuradas por foto

async function openPerson(id) {
  clearTimeout(ppl.personTimer);
  $('#ppl-person').hidden = false;
  let person;
  try {
    person = await api(`/api/pessoas/procuradas/${id}`);
  } catch (err) {
    $('#ppl-person-title').textContent = 'Pessoa';
    $('#ppl-matches').replaceChildren(el('li', { class: 'empty' }, `Erro: ${err.message}`));
    return;
  }
  if (currentView !== 'people' || $('#ppl-person').hidden) return;
  $('#ppl-person').dataset.id = id;
  $('#ppl-person-title').textContent = person.name;
  const label = { pendente: 'analisando…', pronta: 'rosto ok', 'sem rosto': 'sem rosto', erro: 'erro' };
  $('#ppl-photos').replaceChildren(...person.photos.map((f) => el('div', { class: `ppl-photo ${f.state.replace(' ', '-')}` },
    el('img', { src: f.url, alt: '', loading: 'lazy' }),
    el('span', { class: 'state', title: f.error ?? '' }, f.state === 'sem rosto' && f.has_appearance ? 'sem rosto: só a roupa' : (label[f.state] ?? f.state)),
    el('button', { class: 'del', type: 'button', 'aria-label': 'Apagar foto', onclick: () => deletePhoto(f.id) }, '×'))));
  const pending = person.photos.some((f) => f.state === 'pendente');
  const faces = person.photos.filter((f) => f.state === 'pronta').length;
  $('#ppl-photo-status').textContent = !person.photos.length
    ? 'Mande uma ou mais fotos. Rosto de frente, sem óculos escuros, funciona melhor.'
    : pending ? 'Analisando as fotos no Pi…' : faces ? `${faces} foto${faces > 1 ? 's' : ''} com rosto.` : 'Nenhuma foto com rosto: a comparação fica só pela roupa.';
  if (pending) ppl.personTimer = setTimeout(() => openPerson(id), 2500);
  loadMatches(id);
}

async function loadMatches(id) {
  const list = $('#ppl-matches');
  try {
    const items = await api(`/api/pessoas/procuradas/${id}/momentos`);
    list.replaceChildren(...items.map((p) => passageItem(p, true)));
    if (!items.length) list.replaceChildren(el('li', { class: 'empty' }, 'Nenhum momento encontrado nas buscas feitas até agora. Faça uma busca do período em que a pessoa deve ter passado.'));
  } catch (err) {
    list.replaceChildren(el('li', { class: 'empty' }, `Erro: ${err.message}`));
  }
}

async function shrinkPhoto(file, max = 1600) {
  let src = await createImageBitmap(file, { imageOrientation: 'from-image' }).catch(() => null);
  if (!src) {
    src = new Image();
    src.src = URL.createObjectURL(file);
    await src.decode();
  }
  const w = src.width || src.naturalWidth;
  const h = src.height || src.naturalHeight;
  const s = Math.min(1, max / Math.max(w, h));
  const canvas = el('canvas', { width: Math.round(w * s), height: Math.round(h * s) });
  canvas.getContext('2d').drawImage(src, 0, 0, canvas.width, canvas.height);
  if (src instanceof HTMLImageElement) URL.revokeObjectURL(src.src);
  return new Promise((resolve, reject) => canvas.toBlob((b) => (b ? resolve(b) : reject(new Error('não consegui ler a foto'))), 'image/jpeg', 0.9));
}

async function uploadPhoto(id, blob, retry = true) {
  const res = await send(`/api/pessoas/procuradas/${id}/fotos`, { method: 'POST', headers: { 'Content-Type': 'image/jpeg' }, body: blob });
  if (res.status === 401 && retry) {
    await ensureSession();
    return uploadPhoto(id, blob, false);
  }
  if (!res.ok) throw await failure(res);
  return res.json();
}

async function addPhotos(e) {
  const id = Number($('#ppl-person').dataset.id);
  const files = [...e.target.files];
  e.target.value = '';
  let sent = 0;
  for (const file of files) {
    $('#ppl-photo-status').textContent = `Enviando ${sent + 1} de ${files.length}…`;
    try {
      await uploadPhoto(id, await shrinkPhoto(file));
      sent += 1;
    } catch (err) {
      toast(`${file.name}: ${err.message}`, 5000);
    }
  }
  openPerson(id);
}

async function deletePhoto(photoId) {
  if (!confirm('Apagar esta foto?')) return;
  try {
    await api(`/api/pessoas/fotos/${photoId}/apagar`, { method: 'POST', body: {} });
  } catch (err) {
    toast(err.message);
  }
  openPerson(Number($('#ppl-person').dataset.id));
}

function setupPeople() {
  $('#ppl-form').addEventListener('submit', createScan);
  $('#ppl-form').addEventListener('input', updateEstimate);
  $('#ppl-form').addEventListener('change', updateEstimate);
  $('#ppl-person-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      const person = await api('/api/pessoas/procuradas', { method: 'POST', body: { name: $('#ppl-person-name').value } });
      $('#ppl-person-name').value = '';
      location.hash = `#pessoas/pessoa/${person.id}`;
    } catch (err) {
      toast(err.message);
    }
  });
  const back = () => { location.hash = '#pessoas'; };
  $('#ppl-scan-back').onclick = back;
  $('#ppl-person-back').onclick = back;
  $('#ppl-scan-action').onclick = async () => {
    const scan = ppl.scan;
    if (!scan) return;
    const running = RUNNING.has(scan.state);
    if (!confirm(running ? 'Parar esta busca? O que já foi achado fica guardado.' : 'Apagar esta busca, com as fotos e os vídeos dela?')) return;
    try {
      await api(`/api/pessoas/buscas/${scan.id}/${running ? 'parar' : 'apagar'}`, { method: 'POST', body: {} });
      if (running) openScan(scan.id, true);
      else back();
    } catch (err) {
      toast(err.message);
    }
  };
  for (const b of document.querySelectorAll('#ppl-filter button')) {
    b.onclick = () => {
      for (const x of document.querySelectorAll('#ppl-filter button')) x.classList.toggle('on', x === b);
      loadPassages(true);
    };
  }
  $('#ppl-filter-cam').onchange = () => loadPassages(true);
  $('#ppl-runner').onchange = renderPcState;
  $('#ppl-pi').onchange = setPiAnalysis;
  $('#ppl-order').onchange = () => loadPassages(true);
  $('#ppl-more').onclick = () => loadPassages(false);
  $('#ppl-photo-input').onchange = addPhotos;
  $('#ppl-person-delete').onclick = async () => {
    const id = Number($('#ppl-person').dataset.id);
    if (!confirm(`Apagar ${$('#ppl-person-title').textContent} e as fotos?`)) return;
    try {
      await api(`/api/pessoas/procuradas/${id}/apagar`, { method: 'POST', body: {} });
      back();
    } catch (err) {
      toast(err.message);
    }
  };
  $('#ppl-person-menu').onclick = () => {
    const title = $('#ppl-person-title');
    const id = Number($('#ppl-person').dataset.id);
    const input = el('input', { value: title.textContent, maxlength: 60, 'aria-label': 'Nome' });
    const form = el('form', { class: 'row ppl-rename', onsubmit: async (e) => {
      e.preventDefault();
      try {
        await api(`/api/pessoas/procuradas/${id}`, { method: 'POST', body: { name: input.value } });
      } catch (err) {
        toast(err.message);
      }
      openPerson(id);
    } }, input, el('button', { type: 'submit' }, 'Salvar'));
    title.replaceChildren(form);
    input.focus();
  };
  $('#ppl-sheet-close').onclick = closePassage;
  $('#ppl-sheet').addEventListener('click', (e) => { if (e.target.id === 'ppl-sheet') closePassage(); });
}

// ------------------------------------------------------------------ navegação

let currentView = null;
function route() {
  const [path, query = ''] = location.hash.slice(1).split('?');
  const params = new URLSearchParams(query);
  let view = { 'ao-vivo': 'live', gravacoes: 'recordings', alertas: 'alerts', ajustes: 'settings' }[path] ?? 'live';
  if (path.startsWith('camera/')) view = 'single';
  if (path === 'pessoas' || path.startsWith('pessoas/')) view = 'people';
  if (path === 'portaria') openGateSheet(params.get('porta') || 'portao');

  if (view !== currentView) exitFullscreen();
  if (!$('#ppl-sheet').hidden) closePassage();
  if (view !== 'people') { clearTimeout(ppl.timer); clearTimeout(ppl.personTimer); }
  // Sair da câmera desliga o fluxo principal (o mais pesado).
  if (currentView === 'single' && view !== 'single') $('#single-video').replaceChildren();
  currentView = view;
  for (const sec of document.querySelectorAll('.view')) sec.hidden = sec.id !== `view-${view}`;
  for (const a of document.querySelectorAll('.tabs a')) a.classList.toggle('on', a.dataset.view === view || (view === 'single' && a.dataset.view === 'live'));
  document.body.classList.toggle('live', view === 'live');
  document.body.classList.toggle('single', view === 'single');

  if (view === 'live') renderGrid();
  if (view === 'single') renderSingle(Number(path.split('/')[1]));
  if (view === 'recordings') renderRecordings(params);
  if (view === 'alerts') { setBadge(0); loadAlerts().catch((e) => toast(e.message)); }
  if (view === 'settings') renderSettings();
  if (view === 'people') renderPeople(path, params);
}

async function init() {
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
  try {
    await ensureSession();
    state.config = await api('/api/config');
    if (state.config.device) state.me = { required: true, device: state.config.device };
  } catch (err) {
    const p = document.createElement('p');
    p.style.padding = '24px';
    p.textContent = `Não consegui falar com o Zóio. ${err.message}`;
    document.body.replaceChildren(p);
    return;
  }
  setCameras(state.config.cameras);
  applyAspect(state.config.aspect);
  hideSplash();
  setCols(store.get('cols', window.innerWidth >= 900 ? 4 : 2));
  $('#layout-picker').addEventListener('click', (e) => { if (e.target.dataset.cols) setCols(Number(e.target.dataset.cols)); });
  $('#single-back').onclick = () => { history.length > 1 ? history.back() : (location.hash = '#ao-vivo'); };
  $('#rec-form').addEventListener('submit', (e) => { e.preventDefault(); searchRecordings(); });
  $('#alert-more').onclick = () => loadAlerts(true);
  setupGate();
  setupFullscreen();
  setupPeople();
  $('#tab-people').hidden = !isAdmin();
  $('#gate-btn').onclick = () => openGateSheet();
  $('#gate-close').onclick = closeGateSheet;
  $('#gate').addEventListener('click', (e) => { if (e.target.id === 'gate') closeGateSheet(); });
  bindHold($('#gate-hold'), () => doGateAction());
  $('#gate-stop').onclick = () => doGateAction('parar'); // parar é um toque só, sem segurar
  $('#talk-start').onclick = startTalk;
  $('#talk-end').onclick = () => endTalk();
  bindPushToTalk($('#talk-ptt'));
  window.addEventListener('pagehide', () => endTalk());
  $('#lightbox').onclick = () => { $('#lightbox').hidden = true; };
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if ($('.pseudo-full')) exitFullscreen();
    else if (!$('#lightbox').hidden) $('#lightbox').hidden = true;
    else if (!$('#ppl-sheet').hidden) closePassage();
    else if (!$('#gate').hidden) closeGateSheet();
  });
  $('#gate-test').onclick = async () => {
    try {
      const r = await api('/api/portaria/check', { method: 'POST', body: {} });
      const doors = r.doors.map((d) => d.kind === 'garagem' && !d.sensor ? `${d.name} (sem sensor)` : d.name);
      toast(`Placa ${r.name} respondeu: ${doors.join(', ') || 'nenhuma porta'}${r.doorbell ? ', campainha' : ''}.`, 6000);
    } catch (err) {
      toast(`Placa do porteiro: ${err.message}`, 6000);
    }
  };
  $('#push-on').onclick = enablePush;
  $('#push-off').onclick = disablePush;
  $('#push-test').onclick = async () => {
    const sub = await pushSubscription();
    if (sub) api('/api/push/test', { method: 'POST', body: { subscription: { endpoint: sub.endpoint } } }).then((r) => toast(r.ok ? 'Enviado.' : 'Falhou.'));
  };
  window.addEventListener('hashchange', route);
  route();
  listenEvents();
  updateStatus();
  refreshDevices();
  // Reenvia a inscrição de push deste navegador: liga a inscrição ao aparelho
  // aprovado e acompanha uma eventual troca de endereço pelo serviço de push.
  pushSubscription().then((sub) => {
    if (sub && state.config.push_key) {
      api('/api/push/subscribe', { method: 'POST', body: { subscription: sub.toJSON(), cameras: store.get('pushCameras', []) } }).catch(() => {});
    }
  }).catch(() => {});
  setInterval(updateStatus, 30000);
}

init();
