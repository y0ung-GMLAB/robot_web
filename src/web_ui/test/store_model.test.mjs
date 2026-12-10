/** 매장 화면 · 상태 한 단어 · 한 줄 · 막대 · 확인 창 · 탭 · 전체 요약 · 실패 알림 · humble 만(임시) · 수정 목록 H3 · H5 */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import {
  barRatio, canResume, confirmText, detail, failureText, resumeInfoText, summary, tabLabels, untilText, viewKeyIn, viewOf,
} from '../static/store/store_model.js';

test('화면 글은 STOPPED · WAITING · RUNNING · STANDBY · 응답 없음만 따로', () => {
  for (const state of ['check', 'alarm', 'estop', 'earthquake', 'stopped']) {
    assert.equal(viewOf(state).label, 'STOPPED', state);
    assert.equal(viewOf(state).tone, 'bad', state);
  }
  for (const state of ['resuming', 'waiting']) {
    assert.equal(viewOf(state).label, 'WAITING', state);
    assert.equal(viewOf(state).tone, 'warn', state);
  }
  // 서버 `standby` = 운영시간 안 · 회차 사이 → RUNNING · 운영시간 밖 · 수동 · 끔 → STANDBY
  for (const state of ['running', 'standby']) {
    assert.equal(viewOf(state).label, 'RUNNING', state);
  }
  for (const state of ['closed', 'manual', 'off']) {
    assert.equal(viewOf(state).label, 'STANDBY', state);
    assert.equal(viewOf(state).tone, 'standby', state);
  }
  assert.equal(viewOf('unreachable').label, 'NO CONNECTION');
  assert.equal(viewOf(undefined).label, 'NO CONNECTION');
});

test('탭 · floating2 · 3 · 4 는 숫자만 · 섞이면 화면 이름', () => {
  const pcs = [{ pc_id: 'floating2' }, { pc_id: 'floating3' }, { pc_id: 'floating4' }];
  assert.deepEqual(tabLabels(pcs), ['2', '3', '4']);
  assert.deepEqual(tabLabels([{ pc_id: 'floating2' }, { pc_id: 'lobby', display_name: 'Lobby' }]), ['floating2', 'Lobby']);
  assert.deepEqual(tabLabels([]), []);
});

test('전체 탭 · 한 대라도 STOPPED 면 STOPPED · 다음 응답 없음 · 모두 돌면 RUNNING', () => {
  const running = [{ pc_id: 'floating2', state: 'running' }, { pc_id: 'floating3', state: 'standby' }];
  assert.equal(summary(running).label, 'RUNNING');
  assert.equal(summary([...running, { pc_id: 'floating4', state: 'unreachable' }]).label, 'NO CONNECTION');
  assert.equal(summary([...running, { pc_id: 'floating4', state: 'earthquake' }, { pc_id: 'floating5', state: 'unreachable' }]).label,
    'STOPPED');
  assert.equal(summary([]).label, 'NO CONNECTION');
  assert.equal(summary([...running, { pc_id: 'floating4', state: 'waiting' }]).label, 'WAITING');
  assert.equal(summary([{ pc_id: 'floating2', state: 'resuming' }, { pc_id: 'floating3', state: 'unreachable' }]).label,
    'NO CONNECTION');
});

test('STANDBY · 운영시간 밖은 그룹 기준 · 슬레이브(closed)는 마스터가 운영시간 안이면 RUNNING · 수동 · 끔은 재생 중이면 RUNNING', () => {
  const master = { pc_id: 'floating2', state: 'standby', run_state: 'idle', window_open: true,
    operating_until: 1700000000, operating_until_text: '9:00 PM' };
  const slave = { pc_id: 'floating3', state: 'closed', run_state: 'idle', window_open: false };
  // 운영시간 안 · 회차 사이 · 모두 RUNNING
  assert.equal(viewKeyIn(slave, [master, slave]), 'running');
  assert.equal(summary([master, slave]).label, 'RUNNING');
  assert.deepEqual(detail([master, slave], 'floating3'), { text: 'On Schedule until 9:00 PM', bar: null });
  // 운영시간 밖 · 모두 closed → STANDBY · Off Schedule
  const night = [{ ...master, state: 'closed', window_open: false, operating_until: 0, operating_until_text: '' }, slave];
  assert.equal(summary(night).label, 'STANDBY');
  assert.deepEqual(detail(night, 'all'), { text: 'Off Schedule', bar: null });
  assert.deepEqual(detail(night, 'floating3'), { text: 'Off Schedule', bar: null });
  // 수동 · 끔 모드 · 재생 안 하면 STANDBY · 그 말 · 재생 · 초기 위치 이동 중이면 RUNNING
  const manual = { pc_id: 'floating4', state: 'manual', run_state: 'idle', window_open: true };
  assert.equal(viewKeyIn(manual, [master, slave, manual]), 'standby');
  assert.deepEqual(detail([master, slave, manual], 'floating4'), { text: 'Manual Mode', bar: null });
  assert.equal(viewKeyIn({ ...manual, run_state: 'running' }, [manual]), 'running');
  assert.equal(viewKeyIn({ ...manual, run_state: 'initializing' }, [manual]), 'running');
  assert.equal(detail([{ pc_id: 'floating2', state: 'off' }], 'all').text, 'Off Mode');
  assert.equal(summary([{ pc_id: 'floating2', state: 'off' }]).label, 'STANDBY');
  // 섞이면 · 한 대라도 RUNNING 이면 RUNNING · STOPPED · WAITING 이 먼저
  assert.equal(summary([master, slave, manual]).label, 'RUNNING');
  assert.equal(summary([...night, { pc_id: 'floating4', state: 'stopped' }]).label, 'STOPPED');
  assert.equal(summary([...night, { pc_id: 'floating4', state: 'waiting' }]).label, 'WAITING');
  // RESUME · STANDBY 뿐이면 「Nothing to resume」 · 섞여 RUNNING 이면 「Already running」
  assert.equal(resumeInfoText(night, 'all'), 'Nothing to resume');
  assert.equal(resumeInfoText([master, slave, manual], 'floating4'), 'Nothing to resume');
  assert.equal(resumeInfoText([master, slave, manual], 'all'), 'Already running');
});

test('버튼 · STOP : RESUME = 3 : 1 · 위아래 · 낮은 가로 화면은 옆으로 너비 3 : 1 · 안내 줄 너비 = 버튼 너비', () => {
  const css = readFileSync(new URL('../static/store/store.css', import.meta.url), 'utf8');
  assert.match(css, /\.big \{\s+flex: 1 1 0;\s+min-height: 0;/);
  assert.match(css, /\.big\.stop \{ flex-grow: 3; \}/);
  assert.match(css, /\.big\.resume \{ flex-grow: 1; min-height: 44px; \}/);
  assert.match(css, /\.buttons \{\s+flex: 0 1 var\(--btn-area\);\s+display: flex;\s+flex-direction: column;/);
  assert.match(css, /max-height: 500px\) \{\s+\.buttons \{ flex-direction: row;/);
  assert.match(css, /\.hint \{[^}]*width: var\(--btn-w\);/);
});

test('STANDBY 색 · 탭 밑줄 · 큰 글자 · 응답 없음 회색과 다름', () => {
  const css = readFileSync(new URL('../static/store/store.css', import.meta.url), 'utf8');
  assert.match(css, /--standby: #[0-9a-f]{6}/);
  assert.match(css, /\.tab\[data-tone="standby"\] \{ border-bottom-color: var\(--standby\); \}/);
  assert.match(css, /\.status\[data-tone="standby"\] \.headline \{ color: var\(--standby\); \}/);
  const js = readFileSync(new URL('../static/store/store.js', import.meta.url), 'utf8');
  assert.match(js, /VIEWS\[viewKeyIn\(pc, rows\)\]\.tone/);
});

const play = (pcId, elapsed, duration, extra = {}) => ({
  pc_id: pcId, state: 'running', run_state: 'running', window_open: false,
  progress: { elapsed_sec: elapsed, duration_sec: duration }, ...extra,
});

test('한 줄 · 「재생 상태 · 스케줄 상태」 · 운영 종료 시각은 그룹 기준 · 막대는 재생 중만', () => {
  const until = { window_open: true, operating_until: 1700000000, operating_until_text: '9:00 PM' };
  // 마스터만 운영시간 · 종료 시각을 안다(슬레이브는 밖 · 0) · 모든 탭이 같은 시각
  const standby = { pc_id: 'floating3', state: 'closed', run_state: 'idle', window_open: false };
  const pcs = [play('floating2', 30, 900, until), standby, play('floating4', 10, 600)];
  assert.equal(untilText(pcs), '9:00 PM');
  assert.deepEqual(detail(pcs, 'all'), { text: 'Playing · On Schedule until 9:00 PM', bar: { elapsed: 30, duration: 900 } });
  assert.deepEqual(detail(pcs, 'floating3'), { text: 'On Schedule until 9:00 PM', bar: null });
  assert.deepEqual(detail(pcs, 'floating4'),
    { text: 'Playing · On Schedule until 9:00 PM', bar: { elapsed: 10, duration: 600 } });
  // 초기 위치 이동 · 막대 없음
  const init = { pc_id: 'floating2', state: 'running', run_state: 'initializing', progress: null, ...until };
  assert.deepEqual(detail([init], 'all'), { text: 'Positioning · On Schedule until 9:00 PM', bar: null });
  // 운영시간 안 · 끝 시각 모름 / 밖
  assert.equal(detail([{ pc_id: 'floating2', state: 'standby', run_state: 'idle', window_open: true }], 'all').text,
    'On Schedule');
  assert.equal(detail([{ pc_id: 'floating2', state: 'closed', run_state: 'idle', window_open: false }], 'all').text,
    'Off Schedule');
  // 수동 · 끔 모드는 그 말 · 수동으로 재생 중이면 앞에 Playing
  assert.equal(detail([{ pc_id: 'floating2', state: 'manual', run_state: 'idle' }], 'floating2').text, 'Manual Mode');
  assert.equal(detail([{ pc_id: 'floating2', state: 'off' }], 'all').text, 'Off Mode');
  assert.equal(detail([play('floating2', 1, 10, { state: 'manual' })], 'all').text, 'Playing · Manual Mode');
  // 옛 PC(run_state 없음) · 서버 상태 running = Playing
  assert.equal(detail([{ pc_id: 'floating2', state: 'running', progress: null }], 'all').text, 'Playing · On Schedule');
});

test('한 줄 · WAITING 은 「Waiting for next cycle · starts at …」 · STOPPED · 응답 없음은 빈 줄', () => {
  const pcs = [{ pc_id: 'floating2', state: 'waiting' }, play('floating3', 5, 100)];
  assert.deepEqual(detail(pcs, 'all'), { text: 'Waiting for next cycle', bar: null });
  assert.deepEqual(detail(pcs, 'floating2'), { text: 'Waiting for next cycle', bar: null });
  assert.deepEqual(detail([{ pc_id: 'floating2', state: 'resuming' }], 'all'), { text: 'Waiting for next cycle', bar: null });
  // 시간표 재생 · 다음 회차 시각 · 그 PC 가 모르면 다른 PC 값
  const next = { next_cycle_unix: 1700000900, next_cycle_text: '3:15 PM' };
  const timed = [{ pc_id: 'floating2', state: 'waiting', ...next }, { pc_id: 'floating3', state: 'resuming' }];
  assert.deepEqual(detail(timed, 'all'), { text: 'Waiting for next cycle · starts at 3:15 PM', bar: null });
  assert.equal(detail(timed, 'floating3').text, 'Waiting for next cycle · starts at 3:15 PM');
  assert.deepEqual(detail([{ pc_id: 'floating2', state: 'stopped' }, play('floating3', 5, 100)], 'all'), { text: '', bar: null });
  assert.deepEqual(detail([{ pc_id: 'floating2', state: 'unreachable' }], 'all'), { text: '', bar: null });
  assert.deepEqual(detail([], 'all'), { text: '', bar: null });
});

test('RESUME · 풀 PC 가 있으면 확인 창 · 없으면 알림 창(OK 하나) · 재생 중 · 재개 중 · 알람 · 응답 없음', () => {
  const pcs = [{ pc_id: 'floating2', state: 'running' }, { pc_id: 'floating3', state: 'stopped' },
    { pc_id: 'floating4', state: 'waiting' }];
  const labels = { floating2: '2', floating3: '3', floating4: '4' };
  assert.equal(canResume(pcs, 'all'), true, '한 대라도 정지면 ALL 은 확인 창');
  assert.equal(resumeInfoText(pcs, 'all', labels), '');
  assert.equal(resumeInfoText(pcs, 'floating3', labels), '');
  assert.equal(resumeInfoText(pcs, 'floating2', labels), 'Already running');
  assert.equal(resumeInfoText(pcs, 'floating4', labels), 'Already resuming');
  for (const state of ['stopped', 'earthquake', 'estop', 'check']) {
    assert.equal(canResume([{ pc_id: 'floating2', state }]), true, state);
  }
  for (const state of ['running', 'standby', 'closed', 'manual', 'off', 'resuming', 'waiting', 'alarm', 'unreachable']) {
    assert.equal(canResume([{ pc_id: 'floating2', state }]), false, state);
  }
  const three = ['floating2', 'floating3', 'floating4'].map((pc_id) => ({ pc_id, state: 'running' }));
  assert.equal(resumeInfoText(three, 'all', labels), 'Already running');
  assert.equal(resumeInfoText([{ pc_id: 'floating2', state: 'standby' }]), 'Already running');
  assert.equal(resumeInfoText([{ pc_id: 'floating2', state: 'alarm' }]), 'Motor alarm');
  assert.equal(resumeInfoText([...three.slice(0, 2), { pc_id: 'floating4', state: 'unreachable' }], 'all', labels),
    'Head 4 not responding');
  assert.equal(resumeInfoText([three[0], { pc_id: 'floating3', state: 'unreachable' }, { pc_id: 'floating4', state: 'unreachable' }],
    'all', labels), 'Heads 3, 4 not responding');
  assert.equal(resumeInfoText(three, 'all', labels, false), 'No connection');
  assert.equal(resumeInfoText([], 'all'), 'No connection');
  // 화면 · RESUME 은 늘 누름(회색 없음) · 할 일 없으면 알림 창만 · 서버에 안 보냄
  const js = readFileSync(new URL('../static/store/store.js', import.meta.url), 'utf8');
  assert.doesNotMatch(js, /\.disabled = !\(received/);
  assert.match(js, /const info = resumeInfoText\(shown\(pcs\), target, labelMap\(\), received && failures < 2\);\s+if \(info\) \{\s+await ask\('resume', target, info\);\s+return;/);
});

test('막대 · 받은 뒤 흐른 시간을 더함 · 0~1', () => {
  assert.equal(barRatio({ elapsed: 30, duration: 120 }, 0), 0.25);
  assert.equal(barRatio({ elapsed: 30, duration: 120 }, 30), 0.5);
  assert.equal(barRatio({ elapsed: 110, duration: 120 }, 30), 1);
  assert.equal(barRatio(null, 5), 0);
});

test('확인 창 · 「Stop all 3 Floating Heads」 · 물음표 없음 · PC 탭은 그 헤드만 · 안내 줄 없음', () => {
  const pcs = [{ pc_id: 'floating2' }, { pc_id: 'floating3' }, { pc_id: 'floating4' }];
  assert.equal(confirmText('stop', 'all', pcs), 'Stop all 3 Floating Heads');
  assert.equal(confirmText('resume', 'all', pcs), 'Resume all 3 Floating Heads');
  assert.equal(confirmText('stop', 'floating3', pcs, { floating3: '3' }), 'Stop Floating Head 3');
  assert.equal(confirmText('stop', 'all', [{ pc_id: 'floating2' }]), 'Stop the Floating Head');
  const html = readFileSync(new URL('../static/store/index.html', import.meta.url), 'utf8');
  assert.doesNotMatch(html, /confirm-note/);
});

test('알림 · 실패한 PC 만 · 모두 되면 빈 글', () => {
  const ok = [{ pc_id: 'floating2', ok: true, code: 'stopped' }, { pc_id: 'floating3', ok: true, code: 'stopped' }];
  assert.equal(failureText('stop', ok), '');
  const bad = [...ok, { pc_id: 'floating4', ok: false, code: 'unreachable' }];
  assert.equal(failureText('stop', bad, { floating4: '4' }), 'STOP failed · 4: no response');
  assert.equal(failureText('resume', [{ pc_id: 'floating3', ok: true, code: 'not_stopped' }]), '');
  assert.equal(failureText('resume', []), 'RESUME failed · no robot');
});

test('화면 · STOP · RESUME 두 버튼 · 영어 · 지진 글 없음 · 서버 길', () => {
  const html = readFileSync(new URL('../static/store/index.html', import.meta.url), 'utf8');
  const js = readFileSync(new URL('../static/store/store.js', import.meta.url), 'utf8');
  const model = readFileSync(new URL('../static/store/store_model.js', import.meta.url), 'utf8');
  assert.match(html, /<html lang="en">/);
  assert.match(html, />STOP</);
  assert.match(html, />RESUME</);
  assert.match(html, />Cancel</);
  // 버튼 바로 위 안내 · 확인 창에서 한 번 더(사용자 2026-12-10)
  assert.match(html,
    /<p id="hint" class="hint"><span>The buttons below ask twice\.<\/span> <span>Make sure to confirm in the pop-up window\.<\/span><\/p>\s+<main class="buttons">/);
  // 한 줄 글은 줄바꿈 없이 · 넘치면 글자를 줄인다(사용자 2026-12-10)
  const css = readFileSync(new URL('../static/store/store.css', import.meta.url), 'utf8');
  for (const name of ['headline', 'line', 'hint', 'dialog-text']) {
    const block = css.match(new RegExp(`\\n\\.${name} \\{[^}]*\\}`))?.[0] || '';
    assert.match(block, /white-space: nowrap/, name);
  }
  assert.match(js, /const FIT_IDS = \['headline', 'line', 'hint'\]/);
  // 실제 글 너비(소수점)로 넘침 판정 · scrollWidth 반올림으로 끝이 「…」 로 잘리지 않게
  assert.match(js, /while \(overflows\(el\) && size > FIT_MIN_PX\)/);
  assert.match(js, /range\.getClientRects\(\)/);
  assert.match(js, /addEventListener\('resize', fitAll\)/);
  // STOP 도 확인 창 먼저(사용자 2026-12-10)
  assert.match(js, /async function doStop\(\) \{\s+const target = selected;\s+if \(!\(await ask\('stop', target\)\)\) return;/);
  assert.doesNotMatch(html, /[가-힣]/, '화면 글은 영어만');
  for (const path of ['/api/store/status', '/api/store/stop', '/api/store/resume', '/api/store/login']) {
    assert.ok(js.includes(`'${path}'`), path);
  }
  // 화면에 나가는 글(따옴표 안 · 주석 빼고) · 한글 · earthquake 없음
  const shown = [html, js, model].join('\n').split('\n').filter((line) => !/^\s*(\/\/|\/\*\*|\*)/.test(line))
    .flatMap((line) => [...line.matchAll(/(['`])((?:(?!\1).)*)\1/g)].map((m) => m[2]));
  assert.doesNotMatch(shown.join('\n'), /[가-힣]/, '화면 글은 영어만');
  assert.doesNotMatch(shown.filter((text) => text !== 'earthquake').join('\n'), /earthquake/i, '지진 글 없음');
  assert.doesNotMatch(html, /earthquake/i);
});

test('화면 잠금 · 401 이면 비밀번호 칸만 · 비밀번호 창(dialog)은 없음', () => {
  const html = readFileSync(new URL('../static/store/index.html', import.meta.url), 'utf8');
  const js = readFileSync(new URL('../static/store/store.js', import.meta.url), 'utf8');
  const css = readFileSync(new URL('../static/store/store.css', import.meta.url), 'utf8');
  assert.match(html, /<body data-auth="unknown">/, '처음에는 버튼을 안 보인다');
  assert.match(html, /<section id="lock" class="lock" hidden>/);
  assert.doesNotMatch(html, /<dialog id="password"/);
  assert.equal((js.match(/status === 401\) setAuth\('locked'\)/g) || []).length, 3, '상태 · STOP · RESUME 모두');
  assert.match(css, /body\[data-auth="locked"\] \.buttons/);
});
