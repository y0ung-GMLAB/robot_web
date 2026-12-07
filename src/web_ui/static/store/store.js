// 매장 화면 · STOP · RESUME 두 버튼 · 탭(ALL · PC 별) · 상태 한 단어 · 2 초마다 · humble 만(임시) · 수정 목록 H3
// 글 · 판정은 store_model.js · 여기는 화면 잇기만 · 알림은 실패할 때만.
// 화면 잠금 · 서버가 401 이면 비밀번호 칸만 보인다 · 한 번 맞히면 쿠키(400 일) · 잠긴 동안 상태를 묻지 않는다.
import { failureText, summary, tabLabels, viewOf, VIEWS } from './store_model.js';

const POLL_MS = 2000;
const RESUME_GRACE_MS = 180000;
const $ = (id) => document.getElementById(id);

let pcs = [];
let selected = 'all';
let failures = 0;
let received = false;
let resumeSentAt = 0;
let lastView = null;
let auth = 'unknown';   // unknown · ok · locked
let polling = false;
let toastTimer = 0;

async function api(method, path, body, timeoutMs = 8000) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(path, {
      method,
      headers: body ? { 'Content-Type': 'application/json' } : {},
      body: body ? JSON.stringify(body) : undefined,
      signal: ctrl.signal,
      credentials: 'same-origin',
      cache: 'no-store',
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const error = new Error(data?.detail || `HTTP ${res.status}`);
      error.status = res.status;
      throw error;
    }
    return data;
  } finally {
    clearTimeout(timer);
  }
}

function labelMap() {
  const labels = tabLabels(pcs);
  return Object.fromEntries(pcs.map((pc, i) => [pc.pc_id, labels[i]]));
}

function targetName() {
  return selected === 'all' ? 'All robots' : `Robot ${labelMap()[selected] || selected}`;
}

function renderTabs() {
  const nav = $('tabs');
  const labels = tabLabels(pcs);
  const items = [{ id: 'all', label: 'ALL' }, ...pcs.map((pc, i) => ({ id: pc.pc_id, label: labels[i] }))];
  const key = items.map((item) => `${item.id}:${item.label}`).join('|');
  if (nav.dataset.key !== key) {
    nav.dataset.key = key;
    nav.replaceChildren(...items.map((item) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'tab';
      button.dataset.id = item.id;
      button.setAttribute('role', 'tab');
      button.textContent = item.label;
      button.addEventListener('click', () => { selected = item.id; render(); });
      return button;
    }));
  }
  for (const button of nav.children) {
    const active = button.dataset.id === selected;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', String(active));
    const pc = pcs.find((row) => row.pc_id === button.dataset.id);
    button.dataset.tone = pc ? viewOf(pc.state).tone : '';
  }
}

function currentView() {
  if (failures >= 2) {
    // RESUME 뒤 프로그램 재시작 중 · 끊긴 동안은 마지막 상태 그대로
    if (lastView && Date.now() - resumeSentAt < RESUME_GRACE_MS) return lastView;
    return VIEWS.offline;
  }
  if (!received) return { label: 'CONNECTING', tone: 'idle' };
  if (selected === 'all') return summary(pcs);
  return viewOf(pcs.find((row) => row.pc_id === selected)?.state);
}

function render() {
  if (selected !== 'all' && !pcs.some((pc) => pc.pc_id === selected)) selected = 'all';
  renderTabs();
  const view = currentView();
  if (failures === 0 && received) lastView = view;
  $('status').dataset.tone = view.tone;
  $('headline').textContent = view.label;
}

function setAuth(value) {
  if (auth === value) return;
  auth = value;
  document.body.dataset.auth = value;
  $('lock').hidden = value !== 'locked';
  if (value === 'locked') {
    $('confirm').close();
    $('lock-input').value = '';
    $('lock-input').focus();
  }
}

async function poll() {
  if (polling || auth === 'locked') return;
  polling = true;
  try {
    const data = await api('GET', '/api/store/status', null, 7000);
    pcs = Array.isArray(data.pcs) ? data.pcs : [];
    received = true;
    failures = 0;
    setAuth('ok');
  } catch (exc) {
    if (exc.status === 401) setAuth('locked');
    else failures += 1;
  } finally {
    polling = false;
    render();
  }
}

function loop() {
  poll().finally(() => setTimeout(loop, POLL_MS));
}

async function login(event) {
  event.preventDefault();
  const button = $('lock-ok');
  const error = $('lock-error');
  if (button.disabled) return;
  button.disabled = true;
  try {
    await api('POST', '/api/store/login', { password: $('lock-input').value }, 8000);
    error.style.visibility = 'hidden';
    setAuth('unknown');
    await poll();
  } catch (exc) {
    error.textContent = exc.status === 401 ? 'Wrong password' : 'No connection';
    error.style.visibility = 'visible';
    $('lock-input').value = '';
    $('lock-input').focus();
  } finally {
    button.disabled = false;
  }
}

function toast(text, tone) {
  const box = $('toast');
  box.textContent = text;
  box.dataset.tone = tone;
  box.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => box.classList.remove('show'), 6000);
}

/** 확인 창 · 예 = true */
function ask(dialog) {
  return new Promise((resolve) => {
    const done = () => { dialog.removeEventListener('close', done); resolve(dialog.returnValue === 'yes'); };
    dialog.addEventListener('close', done);
    dialog.returnValue = '';
    dialog.showModal();
  });
}

async function doStop() {
  const target = selected;
  const button = $('stop');
  button.classList.add('pressed');
  setTimeout(() => button.classList.remove('pressed'), 400);
  try {
    const result = await api('POST', '/api/store/stop', { target }, 10000);
    const text = failureText('stop', result.results, labelMap());
    if (text) toast(text, 'bad');
  } catch (exc) {
    if (exc.status === 401) setAuth('locked');
    else toast('STOP failed · no connection to the robot computer', 'bad');
  }
  poll();
}

async function sendResume(target) {
  try {
    const result = await api('POST', '/api/store/resume', { target }, 20000);
    resumeSentAt = Date.now();
    const text = failureText('resume', result.results, labelMap());
    if (text) toast(text, 'bad');
  } catch (exc) {
    if (exc.status === 401) setAuth('locked');
    else toast('RESUME failed · no connection', 'bad');
  }
  poll();
}

async function doResume() {
  const target = selected;
  $('confirm-title').textContent = `Resume ${target === 'all' ? 'all robots' : targetName().toLowerCase()}?`;
  if (!(await ask($('confirm')))) return;
  await sendResume(target);
}

$('lock-form').addEventListener('submit', login);
$('stop').addEventListener('click', doStop);
$('resume').addEventListener('click', doResume);
render();
loop();
