/** 매장 화면 · 상태 한 단어 · 탭 · 전체 요약 · 실패 알림 · humble 만(임시) · 수정 목록 H3 (사용자 2026-12-07) */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { failureText, summary, tabLabels, viewOf } from '../static/store/store_model.js';

test('화면 글은 STOPPED · RUNNING 둘 · 응답 없음만 따로', () => {
  for (const state of ['check', 'alarm', 'estop', 'earthquake', 'stopped']) {
    assert.equal(viewOf(state).label, 'STOPPED', state);
    assert.equal(viewOf(state).tone, 'bad', state);
  }
  for (const state of ['running', 'standby', 'resuming', 'closed', 'manual', 'off']) {
    assert.equal(viewOf(state).label, 'RUNNING', state);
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
