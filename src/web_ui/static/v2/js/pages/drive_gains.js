/**
 * UI v2 · 모터 설정 ② · 드라이브 게인 · 수정 목록 108 (다) (사용자 2026-10-13)
 * 자동조정(Pr0.02) · 강성(Pr0.03) · 지령 스무딩(Pr2.22) · 지령 FIR(Pr2.23) · 추정 속도(Pr6.31) · 평소엔 잠김 · 「잠금 해제」 확인 뒤에만 쓴다.
 * 쓰기는 모터 프로그램을 멈추지 않는다(토크가 안 풀림) · 드라이브 RAM 에만 · 남기려면 EEPROM 저장(재시작).
 * 값은 숫자 그대로 · 뜻은 마우스를 올리면 (사용자 2026-10-13).
 * 관성비는 자동조정이 정하므로 쓰지 않는다 · 위치·속도 게인도 자동조정이 강성과 관성비로 정한다.
 */
import { h } from '../dom.js';
import { api } from '../net.js';
import { confirmBox, toast } from '../dialog.js';
import { tip } from '../tip.js';

export const GAIN_FIELDS = [
  { key: 'auto_tuning', label: '자동조정', number: 'Pr0.02', min: 0, max: 4,
    meanings: { 0: '끔 (게인 고정)', 1: '표준 (일반 축)', 2: '위치결정 (짧게 이동하고 자주 정지하는 축)', 3: '수직축 (중력 부하가 있는 축)', 4: '마찰 보상' } },
  { key: 'stiffness', label: '강성', number: 'Pr0.03', min: 0, max: 31,
    meanings: null, note: '값이 높을수록 지령 추종성 향상, 과도한 경우 진동·소음 발생\n낮은 값부터 1칸씩 올려 조정\n팩토리값 13' },
  // 지령 필터 · 입력은 드라이브 값 그대로(0.1 ms 정수 · 92 = 9.2 ms) · 옆에 ms 로 바꿔 보여 줌 · 2026-10-16 (사용자 요청)
  { key: 'command_smoothing', label: '지령 스무딩 필터', number: 'Pr2.22', min: 0, max: 10000, msPerUnit: 0.1,
    meanings: null, note: '위치 지령 1차 지연 필터 (시작·정지 동작 완화, 그만큼 추종 지연)'
      + '\n단위 0.1 ms (92 = 9.2 ms)'
      + '\n팩토리값 92(A~C 프레임), 139(D~H 프레임)'
      + '\n2자유도 제어(Pr6.47 bit0 = 1)일 때 최대 2000(200.0 ms)'
      + '\n강성 변경 시 자동조정이 해당 값을 재설정할 수 있음'
      + '\n한 로봇의 모든 모터를 같은 값으로 설정' },
  { key: 'command_fir', label: '지령 FIR 필터', number: 'Pr2.23', min: 0, max: 10000, msPerUnit: 0.1, stoppedOnly: true,
    meanings: null, note: '위치 지령 이동 평균 필터 (설정 시간만큼 추종 지연)'
      + '\n단위 0.1 ms (10 = 1.0 ms)'
      + '\n팩토리값 10'
      + '\n모든 모터가 정지해 있을 때만 변경 가능'
      + '\n한 로봇의 모든 모터를 같은 값으로 설정' },
  { key: 'estimation_speed', label: '관성비 추정 속도', number: 'Pr6.31', min: 0, max: 3,
    meanings: { 0: '추정 안 함 (관성비 고정)', 1: '분 단위로 천천히 (팩토리값)', 2: '초 단위', 3: '최대한 빠르게 (부하가 급변하는 축)' } },
];

/** 읽기 전용 · 자동조정이 정하는 값(파나텀 자동조정 화면 항목) · 바꾸기는 「파라미터 (고급)」 · 2026-12-06 humble
 *  값은 드라이브 단위 정수 그대로 · scale 이 있으면 옆에 바꾼 값 */
export const AUTO_FIELDS = [
  { key: 'inertia_ratio', label: '관성비', number: 'Pr0.04', unit: '%' },
  { key: 'unbalanced_load', label: '편하중 보상', number: 'Pr6.07', unit: '%', note: '토크 지령 가산값 (중력 등 한쪽으로 걸리는 부하 보상)' },
  { key: 'friction_positive', label: '정방향 마찰 보상', number: 'Pr6.08', unit: '%', note: '정방향 토크 보상값' },
  { key: 'friction_negative', label: '부방향 마찰 보상', number: 'Pr6.09', unit: '%', note: '부방향 토크 보상값' },
  { key: 'viscous_friction', label: '점성 마찰 보상', number: 'Pr6.50', note: '점성 마찰 보상 게인\n단위 0.1 %/(10000 r/min)' },
  { key: 'position_gain_1', label: '위치 루프 게인 1', number: 'Pr1.00', scale: 0.1, digits: 1, unit: '/s' },
  { key: 'velocity_gain_1', label: '속도 루프 게인 1', number: 'Pr1.01', scale: 0.1, digits: 1, unit: 'Hz' },
  { key: 'velocity_integral_1', label: '속도 루프 적분 시정수 1', number: 'Pr1.02', scale: 0.1, digits: 1, unit: 'ms' },
  { key: 'velocity_filter_1', label: '속도 검출 필터 1', number: 'Pr1.03' },
  { key: 'torque_filter_1', label: '토크 필터 시정수 1', number: 'Pr1.04', scale: 0.01, digits: 2, unit: 'ms' },
];

/** 「480 (48.0 /s)」 · 「-12 %」 · 「0」 · 없으면 「-」 */
export function autoValueText(field, value) {
  if (value === null || value === undefined || value === '' || !Number.isFinite(Number(value))) return '-';
  if (field.scale) return `${value} (${(Number(value) * field.scale).toFixed(field.digits ?? 1)} ${field.unit})`;
  return field.unit ? `${value} ${field.unit}` : String(value);
}

const ui = { unlockedAxis: null, draft: {}, busy: false };

/** 0.1 ms 칸 → 「9.2 ms」 · 다른 칸 · 숫자가 아니면 '' */
export function gainMs(field, value) {
  if (!field.msPerUnit || value === null || value === undefined || String(value).trim() === '') return '';
  const number = Number(value);
  if (!Number.isFinite(number)) return '';
  return `${(number * field.msPerUnit).toFixed(1)} ms`;
}

/** 보여 주는 값 · 「92 (9.2 ms)」 · ms 칸이 아니면 숫자 그대로 · 없으면 「-」 */
export function gainValueText(field, value) {
  if (value === null || value === undefined || value === '') return '-';
  const ms = gainMs(field, value);
  return ms ? `${value} (${ms})` : String(value);
}

export function gainHint(field, value) {
  if (field.meanings) {
    const meaning = field.meanings[value];
    const all = Object.entries(field.meanings).map(([v, text]) => `${v} = ${text}`).join('\n');
    return `${field.number} ${field.label}${meaning ? ` · ${value} = ${meaning}` : ''}\n${all}`;
  }
  const ms = gainMs(field, value);
  return `${field.number} ${field.label}${ms ? ` · 현재 ${value} = ${ms}` : ''}${field.note ? `\n${field.note}` : ''}`;
}

/** 바뀐 칸만 · 숫자 · 범위 밖이면 문제 글 */
export function gainChanges(gains, draft) {
  const values = {};
  const problems = [];
  for (const field of GAIN_FIELDS) {
    if (!(field.key in (draft || {}))) continue;
    const text = String(draft[field.key] ?? '').trim();
    if (text === '') continue;
    const value = Number(text);
    if (!Number.isInteger(value) || value < field.min || value > field.max) {
      problems.push(`${field.label}(${field.number})는 ${field.min}~${field.max} 사이 정수여야 합니다${field.msPerUnit ? ' (0.1 ms 단위, 92 = 9.2 ms)' : ''}`);
      continue;
    }
    if (gains && gains[field.key] === value) continue;
    values[field.key] = value;
  }
  return { values, problems };
}

async function unlock(row, changed) {
  const ok = await confirmBox({
    title: `${row.axis}번 게인 잠금 해제`,
    body: '강성을 너무 높이면 진동이나 소음이 발생합니다. 한 번에 1~2칸씩 변경하고, 주변에 사람이 없는지 확인하세요.\n'
      + '모터 프로그램 정지 없이 즉시 적용하며, 전원 차단 시 원래 값으로 복귀합니다.\n'
      + '지령 필터(스무딩, FIR)는 값이 클수록 동작이 부드러우나 그만큼 추종 지연이 커집니다. 한 로봇의 모든 모터를 같은 값으로 설정하세요.',
    confirmLabel: '잠금 해제', tone: 'warning',
  });
  if (!ok) return;
  ui.unlockedAxis = row.axis;
  ui.draft = {};
  changed();
}

async function write(row, changed, reload) {
  const { values, problems } = gainChanges(row.gains, ui.draft);
  if (problems.length) { toast(problems.join(' · '), 'bad'); return; }
  if (!Object.keys(values).length) { ui.unlockedAxis = null; changed(); return; }
  const before = row.gains?.stiffness;
  const jump = values.stiffness !== undefined && Number.isInteger(before) && Math.abs(values.stiffness - before) > 2;
  const lines = Object.entries(values).map(([key, value]) => {
    const field = GAIN_FIELDS.find((f) => f.key === key);
    const before = row.gains?.[key];
    return `· ${field.label}(${field.number}) ${before === null || before === undefined ? '?' : gainValueText(field, before)} → ${gainValueText(field, value)}`;
  });
  const stoppedOnly = GAIN_FIELDS.filter((f) => f.stoppedOnly && values[f.key] !== undefined).map((f) => f.label);
  const ok = await confirmBox({
    title: `${row.axis}번 게인 쓰기`,
    body: `${lines.join('\n')}\n\n${jump ? '강성을 한 번에 2칸 넘게 변경합니다. 진동 발생 시 즉시 「정지」를 누르고 값을 복원하세요.\n' : ''}`
      + (stoppedOnly.length ? `${stoppedOnly.join(', ')}는 모든 모터가 정지해 있을 때만 바뀝니다.\n` : '')
      + '모터 정지 상태에서만 씁니다. 즉시 적용하며, 전원 차단 시 원래 값으로 복귀합니다.',
    confirmLabel: '쓰기', tone: jump ? 'danger' : 'warning',
  });
  if (!ok) return;
  ui.busy = true;
  changed();
  try {
    const result = await api('POST', '/api/motor-config/drive-gains', { body: { axis: row.axis, values, confirmed: true }, timeoutMs: 30000 });
    if (result?.success === false) { toast(result.message || '쓰지 못했습니다', 'bad'); return; }
    toast(result?.message || '썼습니다', 'ok');
    ui.unlockedAxis = null;
    ui.draft = {};
    const keep = await confirmBox({
      title: '드라이브 저장(EEPROM)',
      body: '현재 값은 전원 차단 시 원래 값으로 복귀합니다. 드라이브 EEPROM에도 저장할까요?\n저장 시 모터 프로그램이 수 초간 정지 후 재시작하며, 그동안 서보 OFF 상태가 됩니다. 브레이크 없는 모터는 처질 수 있습니다.\n값을 더 조정할 예정이면 「나중에」를 누르세요. 표의 게인 칸은 1분 이내에 갱신합니다.',
      confirmLabel: '저장', cancelLabel: '나중에', tone: 'warning',
    });
    if (keep) await saveAll([row.axis], changed, reload);
  } catch (error) {
    toast(error.message || String(error), 'bad');
  } finally {
    ui.busy = false;
    changed();
  }
}

/** 여러 축 EEPROM 저장 · 모터 프로그램 재시작 한 번 */
export async function saveAll(axes, changed, reload) {
  ui.busy = true;
  changed();
  try {
    const result = await api('POST', '/api/motor-config/eeprom-save-all', { body: { axes, confirmed: true }, timeoutMs: 120000 });
    toast(result?.message || (result?.success === false ? 'EEPROM 저장 실패' : '저장했습니다'), result?.success === false ? 'bad' : 'ok');
  } catch (error) {
    toast(error.message || String(error), 'bad');
  } finally {
    ui.busy = false;
    if (reload) await reload();
    changed();
  }
}

/** 모터 상세 칸 · 게인 묶음 */
export function gainField(row, changed, reload) {
  if (!row.ac) return null;
  const gains = row.gains;
  const unlocked = ui.unlockedAxis === row.axis;
  const cells = GAIN_FIELDS.map((field) => {
    const current = gains?.[field.key];
    const shown = ui.draft[field.key] !== undefined ? ui.draft[field.key] : (current ?? '');
    const control = unlocked
      ? (field.meanings
        ? h('select', { class: 'input mono', 'aria-label': field.label, title: gainHint(field, Number(shown)),
          onchange: (e) => { ui.draft[field.key] = e.target.value; changed(); } },
        Object.keys(field.meanings).map((v) => h('option', { value: v, title: `${v} = ${field.meanings[v]}`, selected: String(shown) === v ? '' : null }, v)))
        : h('input', { class: 'input mono num-input', type: 'number', min: field.min, max: field.max, step: '1', value: shown,
          'aria-label': field.msPerUnit ? `${field.label} (0.1 ms 단위)` : field.label, title: gainHint(field, current),
          oninput: (e) => { ui.draft[field.key] = e.target.value; }, onchange: () => changed() }))
      : h('span', { class: 'mono hint', text: gainValueText(field, current), title: gainHint(field, current) });
    // ms 칸 · 입력은 0.1 ms 정수 · 쓰는 중엔 바꾼 값을 ms 로 바로 아래에
    const unit = field.msPerUnit
      ? h('span', { class: 'muted small mono', text: unlocked && String(shown).trim() !== '' ? `× 0.1 ms = ${gainMs(field, shown) || '?'}` : '× 0.1 ms' })
      : null;
    return h('label', { class: 'field' }, h('span', { class: 'field-label', text: `${field.label} ` }, h('span', { class: 'muted small mono', text: field.number })), control, unit);
  });
  // 자동조정이 정하는 값 · 늘 같은 칸(못 읽었으면 「-」) · 잠금 해제와 상관없이 읽기 전용
  const autoCells = AUTO_FIELDS.map((field) => h('div', { class: 'field' },
    h('span', { class: 'field-label', text: `${field.label} ` }, h('span', { class: 'muted small mono', text: field.number })),
    h('span', { class: 'mono hint', text: autoValueText(field, gains?.[field.key]),
      title: [`${field.number} ${field.label}`, field.note, '자동조정 사용 시 드라이브가 설정 · 변경은 「파라미터 (고급)」'].filter(Boolean).join('\n') })));
  return h('div', { class: 'field' },
    h('div', { class: 'group-title' }, '게인', tip([
      '자동조정 사용 시 관성비와 위치·속도 게인은 드라이브가 자동 설정, 강성만 수동 조정',
      '지령 필터(스무딩, FIR)는 0.1 ms 단위 정수로 입력 (92 = 9.2 ms)',
      '지령 필터 값이 클수록 동작은 부드러우나 추종 지연',
      '지령 필터는 모든 모터를 같은 값으로 설정하고, FIR은 정지 상태에서만 변경 가능',
      '드라이브 쓰기 즉시 적용, 전원 차단 시 원래 값으로 복귀',
      '값 유지: 「드라이브 저장(EEPROM)」',
      '관성비 · 편하중 · 마찰 보상 · 게인 1: 읽기 전용, 변경은 「파라미터 (고급)」 (자동조정 사용 중이면 드라이브가 다시 설정)',
    ], '게인 설명')),
    h('span', { class: 'muted small', text: '드라이브에 저장된 값' }),
    h('div', { class: 'row form-row' }, cells),
    h('span', { class: 'muted small', text: '자동조정이 정하는 값 (읽기 전용)' }),
    h('div', { class: 'row form-row' }, autoCells),
    h('div', { class: 'row' },
      unlocked
        ? [h('button', { class: 'btn btn-mini btn-primary', type: 'button', disabled: ui.busy, onclick: () => write(row, changed, reload) }, ui.busy ? '쓰는 중' : '드라이브에 쓰기'),
          h('button', { class: 'btn btn-mini', type: 'button', disabled: ui.busy, onclick: () => { ui.unlockedAxis = null; ui.draft = {}; changed(); } }, '취소')]
        : h('button', { class: 'btn btn-mini', type: 'button', disabled: ui.busy || !gains, title: gains ? '' : '아직 드라이브에서 읽지 못했습니다',
          onclick: () => unlock(row, changed) }, '잠금 해제')));
}
