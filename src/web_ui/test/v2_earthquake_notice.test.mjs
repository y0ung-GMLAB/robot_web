/** 정지 유지(지진 · 매장 화면 STOP) · 확인할 일 · humble 만(임시) · 수정 목록 H1 · H3 (사용자 2026-12-07) */
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { collectIssues, earthquakeNotice } from '../static/v2/js/model.js';

const config = { enabled: true, latitude: 34, longitude: -118, radius_km: 100, min_magnitude: 4, hold_min: 30 };
const holding = {
  config, phase: 'holding', sources: ['earthquake'], test: false, events_text: 'M4.6 · 42.0 km · test place · 14:05 발생',
  message: '지진 감지로 긴급 정지 중입니다.', note: '', stale: false,
};

test('유지 중 · 빨간 줄 · 지진 글 · 자동 재개 없음 · 해제 버튼', () => {
  const notice = earthquakeNotice(holding);
  assert.equal(notice.tone, 'bad');
  assert.equal(notice.title, '지진 감지 · 긴급 정지 중');
  assert.match(notice.detail, /M4\.6 · 42\.0 km/);
  assert.match(notice.detail, /자동 재개하지 않습니다/);
  assert.match(notice.detail, /매장 화면 RESUME/);
  assert.deepEqual(notice.action, { kind: 'earthquake-release', label: '지진 정지 해제' });
  assert.equal(earthquakeNotice({ ...holding, test: true }).title, '지진 시험 정지 중');
  // 옛 서버(세운 쪽 칸 없음) = 지진
  assert.equal(earthquakeNotice({ ...holding, sources: undefined }).title, '지진 감지 · 긴급 정지 중');
});

test('매장 화면 STOP 유지 · 정지 해제 버튼', () => {
  const notice = earthquakeNotice({ ...holding, sources: ['store'], events_text: '' });
  assert.equal(notice.title, '매장 화면 STOP · 긴급 정지 중');
  assert.deepEqual(notice.action, { kind: 'earthquake-release', label: '정지 해제' });
});

test('평소 · 감시 꺼짐 · 옛 버전(칸 없음)은 줄 없음 · 목록 못 읽으면 경고', () => {
  assert.equal(earthquakeNotice(undefined), null);
  assert.equal(earthquakeNotice({ config, phase: 'idle', stale: false }), null);
  assert.equal(earthquakeNotice({ config: { ...config, enabled: false }, phase: 'idle', stale: true }), null);
  const stale = earthquakeNotice({ config, phase: 'idle', stale: true, last_error: 'timed out' });
  assert.equal(stale.tone, 'warn');
  assert.match(stale.detail, /timed out/);
});

test('사람 확인 · 이유와 해제 버튼', () => {
  const notice = earthquakeNotice({ ...holding, phase: 'needs_check', note: '2번 모터 서보 ON 실패: alarm' });
  assert.equal(notice.tone, 'bad');
  assert.equal(notice.title, '정지 해제 · 재개 실패');
  assert.match(notice.detail, /2번 모터 서보 ON 실패/);
  assert.equal(notice.action.kind, 'earthquake-release');
});

test('지진 정지 중에는 일반 「긴급 정지 · 프로그램 재시작」 줄을 띄우지 않는다', () => {
  const snap = { motion_state: { motors: [] }, safety_status: { emergency_latched: true }, earthquake: holding };
  const titles = collectIssues(snap, {}).map((issue) => issue.title);
  assert.deepEqual(titles, ['지진 감지 · 긴급 정지 중']);
  const plain = collectIssues({ ...snap, earthquake: { config, phase: 'idle' } }, {}).map((issue) => issue.title);
  assert.deepEqual(plain, ['긴급 정지 상태입니다']);
});

test('해제 버튼이 서버 해제 길을 부른다', () => {
  const shell = readFileSync(new URL('../static/v2/js/shell.js', import.meta.url), 'utf8');
  assert.match(shell, /'earthquake-release': act\.earthquakeRelease/);
  const actions = readFileSync(new URL('../static/v2/js/actions.js', import.meta.url), 'utf8');
  assert.match(actions, /\/api\/safety\/earthquake\/release', \{ body: \{ confirmed: true \}/);
});
