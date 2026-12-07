// 매장 화면 · 상태 한 단어(STOPPED · RUNNING) · 탭 이름 · 실패 알림 · DOM 없음(시험용) · humble 만(임시) · 수정 목록 H3
// 서버(`store_control.classify`)가 PC 마다 상태 하나를 정한다 · 화면은 둘로만 줄인다(사용자 2026-12-07 「stopped 인지
// running 인지만」) · STOP · 지진 · 긴급 정지 · 알람 · 재개 실패 = STOPPED · 그 밖 = RUNNING · 응답 없음만 따로.

export const VIEWS = Object.freeze({
  stopped: Object.freeze({ label: 'STOPPED', tone: 'bad' }),
  running: Object.freeze({ label: 'RUNNING', tone: 'ok' }),
  offline: Object.freeze({ label: 'NO CONNECTION', tone: 'idle' }),
});

const STOPPED_STATES = new Set(['check', 'alarm', 'estop', 'earthquake', 'stopped']);
const ORDER = ['stopped', 'offline', 'running'];

/** 서버 상태 → 화면 한 단어 */
export function viewKey(state) {
  if (STOPPED_STATES.has(state)) return 'stopped';
  if (!state || state === 'unreachable') return 'offline';
  return 'running';
}

export function viewOf(state) {
  return VIEWS[viewKey(state)];
}

/** 탭 이름 · 이름이 모두 「같은 글자 + 숫자」(floating2 · floating3)면 숫자만 · 아니면 화면 이름 */
export function tabLabels(pcs) {
  const rows = Array.isArray(pcs) ? pcs : [];
  const parts = rows.map((pc) => /^(.*?)(\d+)$/.exec(String(pc.pc_id || '')));
  const prefix = parts[0]?.[1];
  const numbered = rows.length > 0 && parts.every((m) => m && m[1] === prefix);
  return rows.map((pc, i) => (numbered ? parts[i][2] : String(pc.display_name || pc.pc_id || '?')));
}

/** 전체 탭 · 한 대라도 STOPPED 면 STOPPED · 그다음 응답 없음 · 모두 RUNNING 이면 RUNNING */
export function summary(pcs) {
  const rows = Array.isArray(pcs) ? pcs : [];
  if (!rows.length) return VIEWS.offline;
  const keys = new Set(rows.map((pc) => viewKey(pc.state)));
  return VIEWS[ORDER.find((key) => keys.has(key))];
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
