// 매장 화면 · STOP · RESUME 두 버튼 · 탭(ALL · PC 별) · 상태 한 단어 + 한 줄 + 녹색 막대 · 2 초마다 · humble 만(임시) ·
// 수정 목록 H3 · H5
// 글 · 판정은 store_model.js · 여기는 화면 잇기만 · 알림은 실패할 때만.
// STOP · RESUME 모두 확인 창 먼저(사용자 2026-12-10 「바로 정지 · 재개가 아니라 팝업」).
// 화면 잠금 · 서버가 401 이면 비밀번호 칸만 보인다 · 한 번 맞히면 쿠키(400 일) · 잠긴 동안 상태를 묻지 않는다.
import {
  barRatio, confirmText, detail, failureText, resumeInfoText, summary, tabLabels, viewKeyIn, VIEWS,
} from './store_model.js';

const POLL_MS = 2000;
const BAR_MS = 250;
// RESUME 뒤 프로그램 재시작 · 그동안 응답 없는 PC 는 WAITING 으로 본다
const RESUME_GRACE_MS = 180000;
const $ = (id) => document.getElementById(id);

let pcs = [];
let selected = 'all';
let failures = 0;
let received = false;
let receivedAt = 0;
let resumeSentAt = 0;
let resumeIds = new Set();
let lastFrame = null;
let frame = null;
let auth = 'unknown';   // unknown · ok · locked
let polling = false;
let toastTimer = 0;
let dateText = '';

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

function resumeGrace() {
  return resumeSentAt > 0 && Date.now() - resumeSentAt < RESUME_GRACE_MS;
}

/** RESUME 직후 · 재시작 중이라 응답 없는 PC 는 WAITING */
function shown(rows) {
  if (!resumeGrace()) return rows;
  return rows.map((pc) => (resumeIds.has(pc.pc_id) && pc.state === 'unreachable' ? { ...pc, state: 'resuming' } : pc));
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
  const rows = shown(pcs);
  for (const button of nav.children) {
    const active = button.dataset.id === selected;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', String(active));
    const pc = rows.find((row) => row.pc_id === button.dataset.id);
    button.dataset.tone = pc ? VIEWS[viewKeyIn(pc, rows)].tone : '';
  }
}

function currentFrame() {
  if (failures >= 2) {
    // RESUME 뒤 프로그램 재시작 중 · 끊긴 동안은 마지막 상태 그대로
    if (lastFrame && resumeGrace()) return lastFrame;
    return { view: VIEWS.offline, line: '', bar: null };
  }
  if (!received) return { view: { label: 'CONNECTING', tone: 'idle' }, line: '', bar: null };
  const rows = shown(pcs);
  const pc = rows.find((row) => row.pc_id === selected);
  const view = selected === 'all' ? summary(rows) : VIEWS[pc ? viewKeyIn(pc, rows) : 'offline'];
  const info = detail(rows, selected);
  return { view, line: info.text, bar: info.bar };
}

function renderBar() {
  const bar = $('bar');
  const on = Boolean(frame?.bar);
  bar.dataset.on = on ? 'yes' : 'no';
  const ratio = on ? barRatio(frame.bar, (Date.now() - receivedAt) / 1000) : 0;
  $('bar-fill').style.width = `${(ratio * 100).toFixed(2)}%`;
  bar.setAttribute('aria-valuenow', String(Math.round(ratio * 100)));
}

/**
 * 한 줄 글 · 줄바꿈 없이(CSS nowrap) · 넘치면 글자를 1 px 씩 줄여 맞춘다 · 최소 FIT_MIN_PX(그래도 넘치면 「…」) ·
 * 사용자 2026-12-10 「길어지면서 줄바꿈 안 나게」
 */
const FIT_MIN_PX = 12;
const FIT_IDS = ['headline', 'line', 'hint'];

/**
 * 글이 칸을 넘나 · 실제 글 너비(소수점 픽셀)로 본다 · `scrollWidth` 는 정수로 반올림돼 0.4 px 넘쳐도 「맞음」이라
 * 끝이 「…」 로 잘린 적이 있다(360 px 휴대폰 · 2026-12-10)
 */
function overflows(el) {
  if (el.scrollWidth > el.clientWidth + 1) return true;
  // 칸이 글에 맞춰 줄어드는 경우(가운데 정렬 글)도 있어 글 끝 = 칸 끝이면 맞음 · 넘친 글은 왼쪽부터 놓여 오른쪽으로 나간다
  const right = el.getBoundingClientRect().right + 0.05;
  const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  const range = document.createRange();
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    range.selectNodeContents(node);
    for (const rect of range.getClientRects()) {
      if (rect.width > 0 && rect.right > right) return true;
    }
  }
  return false;
}

function fit(el) {
  el.style.fontSize = '';
  if (!el.textContent || !el.clientWidth) return;
  let size = parseFloat(getComputedStyle(el).fontSize);
  while (overflows(el) && size > FIT_MIN_PX) {
    size = Math.max(FIT_MIN_PX, size - 1);
    el.style.fontSize = `${size}px`;
  }
}

function fitAll() {
  for (const id of FIT_IDS) fit($(id));
  if ($('confirm').open) fit($('confirm-text'));
}

function render() {
  if (selected !== 'all' && !pcs.some((pc) => pc.pc_id === selected)) selected = 'all';
  renderTabs();
  frame = currentFrame();
  if (failures === 0 && received) lastFrame = frame;
  $('status').dataset.tone = frame.view.tone;
  setText($('headline'), frame.view.label);
  setText($('line'), frame.line || '');
  $('date').textContent = dateText || localDate();
  renderBar();
}

/** 글이 바뀔 때만 다시 맞춘다(2 초마다 같은 글이면 그대로) · 화면 크기가 바뀌면 `fitAll` */
function setText(el, text) {
  if (el.textContent === text) return;
  el.textContent = text;
  fit(el);
}

/** 서버 날짜가 없을 때(옛 PC) · 이 기기 날짜 · 「2026-12-10」 */
function localDate() {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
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
    dateText = String(data.date_text || '');
    received = true;
    receivedAt = Date.now();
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

/**
 * 확인 창 · STOP · RESUME 같은 모양 · 예 = true · `info` 가 있으면 알림 창(그 글 · OK 하나 · 늘 false)
 */
function ask(action, target, info = '') {
  const dialog = $('confirm');
  const ok = $('confirm-ok');
  $('confirm-text').textContent = info || confirmText(action, target, pcs, labelMap());
  ok.textContent = info ? 'OK' : (action === 'stop' ? 'STOP' : 'RESUME');
  ok.className = info ? 'confirm info' : `confirm ${action}`;
  ok.value = info ? 'no' : 'yes';
  $('confirm-cancel').hidden = Boolean(info);
  dialog.dataset.single = info ? 'yes' : 'no';
  return new Promise((resolve) => {
    const done = () => { dialog.removeEventListener('close', done); resolve(dialog.returnValue === 'yes'); };
    dialog.addEventListener('close', done);
    dialog.returnValue = '';
    dialog.showModal();
    fit($('confirm-text'));
  });
}

async function doStop() {
  const target = selected;
  if (!(await ask('stop', target))) return;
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

async function doResume() {
  const target = selected;
  // 풀 PC 가 없으면(재생 중 · 재개 중 · 알람 · 연결 끊김) 알림 창만 · 서버에 보내지 않는다
  const info = resumeInfoText(shown(pcs), target, labelMap(), received && failures < 2);
  if (info) {
    await ask('resume', target, info);
    return;
  }
  if (!(await ask('resume', target))) return;
  try {
    const result = await api('POST', '/api/store/resume', { target }, 20000);
    // 실제로 재개에 들어간 PC 만(정지 상태가 아니던 PC 는 `not_stopped`)
    const okIds = (result.results || []).filter((row) => row.ok && row.code === 'resuming').map((row) => row.pc_id);
    resumeSentAt = Date.now();
    resumeIds = new Set(okIds);
    // 다음 상태가 오기 전에(이 PC 도 곧 재시작) 바로 WAITING · 서버도 같은 순간 「재개 중」 이다
    pcs = pcs.map((pc) => (resumeIds.has(pc.pc_id) ? { ...pc, state: 'resuming' } : pc));
    render();
    const text = failureText('resume', result.results, labelMap());
    if (text) toast(text, 'bad');
  } catch (exc) {
    if (exc.status === 401) setAuth('locked');
    else toast('RESUME failed · no connection', 'bad');
  }
  poll();
}

$('lock-form').addEventListener('submit', login);
$('stop').addEventListener('click', doStop);
$('resume').addEventListener('click', doResume);
window.addEventListener('resize', fitAll);
render();
fitAll();
document.fonts?.ready?.then(fitAll);
loop();
setInterval(() => { if (frame?.bar) renderBar(); }, BAR_MS);
