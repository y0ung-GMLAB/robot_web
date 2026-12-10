// 매장 화면 · 상태 한 단어(STOPPED · WAITING · RUNNING) · 한 줄 상태 · 진행 막대 · 확인 창 글 · 탭 이름 · 실패 알림 ·
// DOM 없음(시험용) · humble 만(임시) · 수정 목록 H3 · H5
// 서버(`store_control.classify`)가 PC 마다 상태 하나를 정한다 · 화면은 다섯으로만 줄인다(사용자 2026-12-07 「stopped 인지
// running 인지만」 · 2026-12-10 RESUME 뒤 「WAITING」 · 운영시간 밖 「STANDBY」 추가) · STOP · 지진 · 긴급 정지 · 알람 ·
// 재개 실패 = STOPPED · 재개 중 · 재개 뒤 첫 재생 전 = WAITING · 운영시간 밖 · 수동 · 끔 모드(재생 안 함) = STANDBY ·
// 그 밖 = RUNNING · 응답 없음만 따로.

export const VIEWS = Object.freeze({
  stopped: Object.freeze({ label: 'STOPPED', tone: 'bad' }),
  waiting: Object.freeze({ label: 'WAITING', tone: 'warn' }),
  running: Object.freeze({ label: 'RUNNING', tone: 'ok' }),
  // 운영시간 밖 · 수동 · 끔 모드 · 멈춘 것(STOP)이 아니라 다음 운영시간에 스스로 시작 · 사용자 2026-12-10 「스탠바이」
  standby: Object.freeze({ label: 'STANDBY', tone: 'standby' }),
  offline: Object.freeze({ label: 'NO CONNECTION', tone: 'idle' }),
});

/** 확인 창 · 로봇 이름 · humble 은 플로팅 헤드 팝업 전용 */
export const ROBOT_NAME = 'Floating Head';

const STOPPED_STATES = new Set(['check', 'alarm', 'estop', 'earthquake', 'stopped']);
const WAITING_STATES = new Set(['resuming', 'waiting']);
// 서버 상태 `standby` 는 운영시간 안 · 회차 사이(RUNNING) · 화면 STANDBY 는 `closed` · `manual` · `off`
const STANDBY_STATES = new Set(['closed', 'manual', 'off']);
const ORDER = ['stopped', 'offline', 'waiting', 'running', 'standby'];

const WAITING_TEXT = 'Waiting for next cycle';
// 한 줄 앞부분 · 재생 상태(서버 `run_state`) · 초기 위치 이동 = 「Positioning」(사용자 2026-12-10 「한 단어로」) · 회차 사이 = 없음
const PLAY_TEXT = { running: 'Playing', verifying: 'Playing', initializing: 'Positioning' };
// 한 줄 뒷부분 · 운전 모드가 스케줄이 아니면 그 말
const MODE_TEXT = { manual: 'Manual Mode', off: 'Off Mode' };

/** 서버 상태 → 화면 한 단어 · 상태만 보고(그룹 운영시간 · 재생 여부 모름) · 화면은 `viewKeyIn` */
export function viewKey(state) {
  if (STOPPED_STATES.has(state)) return 'stopped';
  if (WAITING_STATES.has(state)) return 'waiting';
  if (!state || state === 'unreachable') return 'offline';
  if (STANDBY_STATES.has(state)) return 'standby';
  return 'running';
}

export function viewOf(state) {
  return VIEWS[viewKey(state)];
}

/**
 * 그룹 운영시간 안인가 · 슬레이브는 제 스케줄이 없어 늘 `closed`(운영시간 밖)로 올 수 있다 · 마스터 시간표를 따르므로
 * 한 PC 라도 운영시간 안이면 그룹 전체가 안 · 수동 · 끔 모드 PC 는 빼고 본다
 */
function groupOpen(rows) {
  return rows.some((pc) => !MODE_TEXT[pc.state] && (pc.window_open ?? pc.state !== 'closed'));
}

/**
 * 한 PC 화면 한 단어 · 그룹 기준 · 운영시간 안의 슬레이브(`closed`)는 RUNNING · 수동 · 끔 모드라도 재생 · 초기 위치
 * 이동 중이면 RUNNING · 그 밖 `viewKey`
 */
export function viewKeyIn(pc, rows = []) {
  const key = viewKey(pc?.state);
  if (key !== 'standby') return key;
  if (pc.state === 'closed') return groupOpen(Array.isArray(rows) ? rows : []) ? 'running' : 'standby';
  return playWord(pc) ? 'running' : 'standby';
}

/** 탭 이름 · 이름이 모두 「같은 글자 + 숫자」(floating2 · floating3)면 숫자만 · 아니면 화면 이름 */
export function tabLabels(pcs) {
  const rows = Array.isArray(pcs) ? pcs : [];
  const parts = rows.map((pc) => /^(.*?)(\d+)$/.exec(String(pc.pc_id || '')));
  const prefix = parts[0]?.[1];
  const numbered = rows.length > 0 && parts.every((m) => m && m[1] === prefix);
  return rows.map((pc, i) => (numbered ? parts[i][2] : String(pc.display_name || pc.pc_id || '?')));
}

/** 전체 탭 · 한 대라도 STOPPED 면 STOPPED · 그다음 응답 없음 · WAITING · RUNNING · 모두 STANDBY 면 STANDBY */
export function summaryKey(pcs) {
  const rows = Array.isArray(pcs) ? pcs : [];
  if (!rows.length) return 'offline';
  const keys = new Set(rows.map((pc) => viewKeyIn(pc, rows)));
  return ORDER.find((key) => keys.has(key));
}

export function summary(pcs) {
  return VIEWS[summaryKey(pcs)];
}

// RESUME 이 푸는 상태 · STOP · 지진 · 긴급 정지 잠김 · 재개 실패(`earthquake_guard.resume`) · 모터 알람만은 못 푼다
// (알람 해제는 기존 화면)
const RESUMABLE_STATES = new Set(['stopped', 'earthquake', 'estop', 'check']);

/**
 * RESUME 이 할 일이 있나 · 보는 탭(ALL = 모든 PC)에 RESUME 이 풀 PC 가 하나라도 있을 때만 ·
 * 없으면 확인 창 대신 알림 창(`resumeInfoText` · OK 하나) · STOP 은 언제나 확인 창
 */
export function canResume(pcs, selected = 'all') {
  const rows = Array.isArray(pcs) ? pcs : [];
  const scope = selected === 'all' ? rows : rows.filter((pc) => pc.pc_id === selected);
  return scope.some((pc) => RESUMABLE_STATES.has(pc.state));
}

/**
 * RESUME 을 눌렀는데 풀 PC 가 없을 때 알림 창 글 · 버튼은 OK 하나(사용자 2026-12-10 「RESUME 버튼 활성화 해 두되
 * 팝업에 RUNNING 중이라고 · OK 하나만」) · 빈 글 = 할 일 있음(확인 창으로) · 먼저 재개 중 · 알람 · 응답 없음 · 그 밖 재생 중
 */
export function resumeInfoText(pcs, selected = 'all', labels = {}, connected = true) {
  if (connected && canResume(pcs, selected)) return '';
  const rows = Array.isArray(pcs) ? pcs : [];
  const scope = selected === 'all' ? rows : rows.filter((pc) => pc.pc_id === selected);
  // 짧게(사용자 2026-12-10 「짧게」 · 휴대폰에서도 큰 글자로 한 줄)
  if (!connected || !scope.length) return 'No connection';
  if (scope.some((pc) => WAITING_STATES.has(pc.state))) return 'Already resuming';
  if (scope.some((pc) => pc.state === 'alarm')) return 'Motor alarm';
  const silent = scope.filter((pc) => viewKey(pc.state) === 'offline');
  if (silent.length) {
    if (selected !== 'all' || silent.length === rows.length) return 'No connection';
    const names = silent.map((pc) => labels[pc.pc_id] || pc.pc_id).join(', ');
    return `${silent.length > 1 ? 'Heads' : 'Head'} ${names} not responding`;
  }
  // 운영시간 밖 · 수동 · 끔 모드뿐 = 멈춘 것이 아님 · 풀 것 없음
  if (scope.every((pc) => viewKeyIn(pc, rows) === 'standby')) return 'Nothing to resume';
  return 'Already running';
}

/**
 * 운영 종료 시각 글 · PC 중 가장 늦은 값 · 슬레이브는 제 스케줄이 없어 0 일 수 있다(마스터 시간표를 따름) ·
 * 운영시간 밖이면 모두 0 → 빈 글
 */
export function untilText(pcs) {
  const rows = (Array.isArray(pcs) ? pcs : []).filter((pc) => Number(pc.operating_until) > 0 && pc.operating_until_text);
  if (!rows.length) return '';
  return rows.reduce((a, b) => (Number(b.operating_until) > Number(a.operating_until) ? b : a)).operating_until_text;
}

/**
 * 다음 회차 시작 시각 글 · 가장 이른 값 · 시간표 재생(정해진 시각에 회차 시작)에서만 · 그 밖 · 모름 = 빈 글 ·
 * 그룹은 모두 같은 시각에 시작한다
 */
export function nextText(pcs) {
  const rows = (Array.isArray(pcs) ? pcs : []).filter((pc) => Number(pc.next_cycle_unix) > 0 && pc.next_cycle_text);
  if (!rows.length) return '';
  return rows.reduce((a, b) => (Number(b.next_cycle_unix) < Number(a.next_cycle_unix) ? b : a)).next_cycle_text;
}

/** WAITING 한 줄 · 「Waiting for next cycle · starts at 3:15 PM」(사용자 2026-12-10) · 시각을 모르면 앞부분만 */
function waitingLine(next) {
  return next ? `${WAITING_TEXT} · starts at ${next}` : WAITING_TEXT;
}

/** 한 PC 재생 상태 말 · 옛 PC(`run_state` 없음)는 서버 상태 running = 재생 */
function playWord(pc) {
  if (pc.run_state) return PLAY_TEXT[pc.run_state] || '';
  return pc.state === 'running' ? PLAY_TEXT.running : '';
}

/** 앞부분 · 하나라도 재생 중이면 Playing · 다음 초기 위치 이동 · 그 밖 빈 글 */
function playText(scope) {
  const words = scope.map(playWord);
  if (words.includes(PLAY_TEXT.running)) return PLAY_TEXT.running;
  return words.includes(PLAY_TEXT.initializing) ? PLAY_TEXT.initializing : '';
}

/**
 * 뒷부분 · 「On Schedule until 9:00 PM」 · 운영시간 안인데 끝 시각 모름 = 「On Schedule」 · 밖 = 「Off Schedule」 ·
 * 보는 PC 가 모두 같은 수동 · 끔 모드면 그 말 · 운영시간은 그룹 기준(모든 PC) · 슬레이브는 제 스케줄이 없어
 * 운영시간 밖 · 끝 시각 0 으로 올 수 있다(마스터 시간표를 따름)
 */
function scheduleText(scope, rows) {
  const modes = new Set(scope.map((pc) => MODE_TEXT[pc.state] || ''));
  if (modes.size === 1 && !modes.has('')) return [...modes][0];
  const open = rows.some((pc) => !MODE_TEXT[pc.state] && (pc.window_open ?? pc.state !== 'closed'));
  if (!open) return 'Off Schedule';
  const until = untilText(rows);
  return until ? `On Schedule until ${until}` : 'On Schedule';
}

/** 진행 · 재생 중인 PC 중 가장 긴 애니메이션(그룹 회차 길이를 정하는 쪽) */
function progressPc(rows) {
  const playing = rows.filter((pc) => playWord(pc) === PLAY_TEXT.running && Number(pc.progress?.duration_sec) > 0);
  if (!playing.length) return null;
  return playing.reduce((a, b) => (Number(b.progress.duration_sec) > Number(a.progress.duration_sec) ? b : a));
}

/**
 * 상태 아래 한 줄 + 녹색 막대 · `selected` = 'all' 또는 PC 이름
 * 한 줄 = 「재생 상태 · 스케줄 상태」(사용자 2026-12-10) · 예 「Playing · On Schedule until 9:00 PM」 ·
 * 「Positioning · On Schedule until 9:00 PM」 · 회차 사이 「On Schedule until 9:00 PM」
 * 막대는 { elapsed, duration } (받은 순간 값) · 화면이 받은 뒤 흐른 시간을 더해 그린다 · 재생 중이 아니면 null
 */
export function detail(pcs, selected = 'all') {
  const rows = Array.isArray(pcs) ? pcs : [];
  let scope = rows;
  let key;
  if (selected === 'all') {
    key = summaryKey(rows);
  } else {
    const pc = rows.find((row) => row.pc_id === selected);
    scope = pc ? [pc] : [];
    key = pc ? viewKeyIn(pc, rows) : 'offline';
  }
  // 다음 회차 시각 · 그 PC 가 모르면(슬레이브 · 재시작 중) 다른 PC 값 · 그룹은 같은 시각에 시작
  if (key === 'waiting') return { text: waitingLine(nextText(scope) || nextText(rows)), bar: null };
  // STANDBY · 왜 쉬는지만 · Off Schedule · Manual Mode · Off Mode
  if (key === 'standby') return { text: scheduleText(scope, rows), bar: null };
  if (key !== 'running') return { text: '', bar: null };
  const lead = progressPc(scope);
  const text = [playText(scope), scheduleText(scope, rows)].filter(Boolean).join(' · ');
  return {
    text,
    bar: lead ? { elapsed: Number(lead.progress.elapsed_sec) || 0, duration: Number(lead.progress.duration_sec) } : null,
  };
}

/** 막대 비율 · 받은 뒤 흐른 초를 더한다 · 0~1 */
export function barRatio(bar, sinceSec = 0) {
  if (!bar || !(bar.duration > 0)) return 0;
  return Math.min(1, Math.max(0, (bar.elapsed + Math.max(0, sinceSec)) / bar.duration));
}

/** 확인 창 글 · 「Stop all 3 Floating Heads」 · PC 탭이면 「Stop Floating Head 2」 · 물음표 없음(사용자 2026-12-10) */
export function confirmText(action, selected, pcs, labels = {}) {
  const rows = Array.isArray(pcs) ? pcs : [];
  const verb = action === 'stop' ? 'Stop' : 'Resume';
  if (selected !== 'all') return `${verb} ${ROBOT_NAME} ${labels[selected] || selected}`;
  if (rows.length === 1) return `${verb} the ${ROBOT_NAME}`;
  if (!rows.length) return `${verb} all ${ROBOT_NAME}s`;
  return `${verb} all ${rows.length} ${ROBOT_NAME}s`;
}

const CODE_TEXT = {
  unreachable: 'no response',
};

/** 실패한 PC 만 한 줄 · 모두 됐으면 빈 글(상태 단어가 바로 바뀐다) */
export function failureText(action, results, labels = {}) {
  const rows = Array.isArray(results) ? results : [];
  const word = action === 'stop' ? 'STOP' : 'RESUME';
  if (!rows.length) return `${word} failed · no robot`;
  const failed = rows.filter((row) => !row.ok);
  if (!failed.length) return '';
  return `${word} failed · ${failed.map((row) => `${labels[row.pc_id] || row.pc_id}: ${CODE_TEXT[row.code] || 'failed'}`).join(' · ')}`;
}
