"""매장 화면 · STOP · RESUME · 전체 · PC 별 · 비밀번호 · humble 만(임시) · 수정 목록 H3 (사용자 2026-12-07)

LA 매장 · 「화면 전체에 정지 · 시작 큰 버튼 2개」 · 기본 탭 전체 · 전체 제어가 안 될 때 PC 별 ·
STOP = 긴급 정지 + 유지 · RESUME = 유지 해제 → 프로그램 재시작 → 서보 ON → 스케줄 재생.
"""

import json
import urllib.error
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from motion_web_bridge import store_control
from motion_web_bridge.routes import store_routes, system_routes
from motion_web_bridge.store_control import (
    PCS_FILE,
    REMEMBER_SEC,
    PasswordError,
    StoreControl,
    classify,
    clock_text,
    date_text,
    token_for,
)

NOW = 1_800_000_000.0
REPO = Path(__file__).resolve().parents[3]


class FakeGuard:
    def __init__(self):
        self.phase = 'idle'
        self.sources = []
        self.calls = []
        self.resumed_at = 0.0

    def status(self):
        return {'phase': self.phase, 'sources': list(self.sources), 'events': [], 'resumed_at': self.resumed_at}

    def store_stop(self, cause='매장 화면 STOP'):
        self.calls.append('stop')
        self.phase, self.sources = 'holding', ['store']
        return {'success': True}

    def resume(self, by='매장 화면 RESUME'):
        self.calls.append('resume')
        if self.phase == 'idle':
            return {'success': True, 'resumed': False}
        self.phase = 'resuming'
        return {'success': True, 'resumed': True}


class Rig:
    """이 PC floating3 · 같은 망 floating2(온라인) · floating4(온라인) · floating10(기억만)"""

    def __init__(self, root, *, peers=('floating2', 'floating4')):
        self.root = root
        self.now = NOW
        self.guard = FakeGuard()
        self.calls = []
        self.order = []
        self.down = set()
        self.sleeps = []
        self.schedule_resumes = 0
        self.run = {'state': 'running'}
        self.until = 0.0
        self.network = [{'pc_id': 'floating3', 'display_name': 'floating3', 'role': 'robot', 'is_local': True,
                         'web_url': 'http://10.0.0.3:8000', 'online': True}]
        for pc_id in peers:
            number = pc_id.removeprefix('floating')
            self.network.append({'pc_id': pc_id, 'display_name': pc_id, 'role': 'robot', 'is_local': False,
                                 'web_url': f'http://10.0.0.{number}:8000', 'online': True})
        self.network.append({'pc_id': 'speaker', 'display_name': 'speaker', 'role': 'speaker', 'is_local': False,
                             'web_url': 'http://10.0.0.9:8000', 'online': True})
        self.store = self.make()

    def make(self):
        return StoreControl(
            workspace_root=self.root,
            guard=self.guard,
            network_pcs=lambda: [dict(row) for row in self.network],
            safety_status=lambda: {'emergency_latched': self.guard.phase == 'holding'},
            motors=lambda: [],
            run_status=lambda: dict(self.run),
            run_mode=lambda: 'schedule',
            window_open=lambda: True,
            next_cycle_unix=lambda: NOW + 600,
            operating_until=lambda: self.until,
            schedule_resume=self.schedule_resume,
            http=self.http,
            clock=lambda: self.now,
            sleep=self.sleeps.append,
        )

    def schedule_resume(self):
        self.schedule_resumes += 1
        self.order.append('schedule_resume')
        return {'success': True, 'cleared': True}

    def http(self, url, *, method='GET', body=None, timeout):
        self.calls.append((method, url))
        host = url.split('/')[2]
        if host in self.down:
            raise urllib.error.URLError('timed out')
        pc_id = 'floating' + host.split('.')[-1].split(':')[0]
        if url.endswith('/api/store/local/status'):
            return {'state': 'running', 'pc_id': 'ignored'}
        if url.endswith('/api/store/local/stop'):
            self.order.append(f'stop:{pc_id}')
            return {'ok': True, 'code': 'stopped'}
        if url.endswith('/api/store/local/resume'):
            self.order.append(f'resume:{pc_id}')
            return {'ok': True, 'code': 'resuming'}
        raise AssertionError(url)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_one_state_per_pc_most_urgent_first():
    base = {'hold_phase': 'idle', 'sources': [], 'emergency_latched': False, 'alarm_axes': [],
            'run_mode': 'schedule', 'playing': False, 'window_open': True}
    assert classify(base) == 'standby'
    assert classify({**base, 'window_open': False}) == 'closed'
    assert classify({**base, 'playing': True}) == 'running'
    assert classify({**base, 'run_mode': 'manual', 'playing': True}) == 'manual'
    assert classify({**base, 'run_mode': 'off'}) == 'off'
    assert classify({**base, 'alarm_axes': [2], 'playing': True}) == 'alarm'
    assert classify({**base, 'emergency_latched': True, 'alarm_axes': [2]}) == 'estop'
    assert classify({**base, 'hold_phase': 'holding', 'sources': ['store'], 'emergency_latched': True}) == 'stopped'
    assert classify({**base, 'hold_phase': 'holding', 'sources': ['store', 'earthquake']}) == 'earthquake'
    assert classify({**base, 'hold_phase': 'resuming', 'emergency_latched': True}) == 'resuming'
    assert classify({**base, 'hold_phase': 'needs_check'}) == 'check'
    # 재개 뒤 첫 재생 전 · WAITING · 재생이 시작되면 RUNNING · 수동 · 끔 · 재개 중이 먼저 · H5
    assert classify({**base, 'resume_waiting': True}) == 'waiting'
    assert classify({**base, 'resume_waiting': True, 'window_open': False}) == 'waiting'
    assert classify({**base, 'resume_waiting': True, 'playing': True}) == 'running'
    assert classify({**base, 'resume_waiting': True, 'run_mode': 'manual'}) == 'manual'
    assert classify({**base, 'resume_waiting': True, 'hold_phase': 'resuming'}) == 'resuming'


def test_robot_list_is_this_pc_and_robot_peers_in_number_order(rig):
    rig.network.append({'pc_id': 'floating10', 'display_name': 'floating10', 'role': 'robot', 'is_local': False,
                        'web_url': 'http://10.0.0.10:8000', 'online': True})
    assert [pc['pc_id'] for pc in rig.store.pcs()] == ['floating2', 'floating3', 'floating4', 'floating10']


def test_a_robot_that_drops_off_the_network_list_keeps_its_tab_and_address(rig):
    rig.store.pcs()
    rig.network = [row for row in rig.network if row['pc_id'] != 'floating4']
    rig.now += 60
    rows = {pc['pc_id']: pc for pc in rig.store.pcs()}
    assert rows['floating4']['web_url'] == 'http://10.0.0.4:8000'
    assert rows['floating4']['online'] is False
    # 프로그램 재시작 뒤에도(파일)
    assert 'floating4' in json.loads((rig.root / PCS_FILE).read_text(encoding='utf-8'))
    rig.store = rig.make()
    assert 'floating4' in [pc['pc_id'] for pc in rig.store.pcs()]
    # 7 일 넘게 안 보이면 잊는다
    rig.now += REMEMBER_SEC + 1
    assert 'floating4' not in [pc['pc_id'] for pc in rig.store.pcs()]


def test_stop_all_stops_this_pc_and_every_robot_peer(rig):
    result = rig.store.act('stop', 'all')
    assert result['success'] is True
    assert [row['pc_id'] for row in result['results']] == ['floating2', 'floating3', 'floating4']
    assert rig.guard.calls == ['stop']
    posted = sorted(url for method, url in rig.calls if method == 'POST')
    assert posted == ['http://10.0.0.2:8000/api/store/local/stop', 'http://10.0.0.4:8000/api/store/local/stop']
    assert not any('10.0.0.9' in url for _, url in rig.calls), '스피커는 대상 아님'


def test_stop_all_reports_the_robot_that_did_not_answer(rig):
    rig.down.add('10.0.0.4:8000')
    result = rig.store.act('stop', 'all')
    assert result['success'] is False
    rows = {row['pc_id']: row for row in result['results']}
    assert rows['floating4']['code'] == 'unreachable'
    assert rows['floating2']['ok'] and rows['floating3']['ok']


def test_stop_one_robot_touches_only_that_robot(rig):
    result = rig.store.act('stop', 'floating4')
    assert [row['pc_id'] for row in result['results']] == ['floating4']
    assert rig.guard.calls == []
    with pytest.raises(ValueError):
        rig.store.act('stop', 'floating99')


def test_resume_all_does_peers_first_then_this_pc_with_the_group_stop_cleared_before(rig):
    rig.guard.store_stop()
    result = rig.store.act('resume', 'all')
    assert result['success'] is True
    # 이 PC RESUME 은 곧 프로그램 재시작 · 마지막 · 그 전에 사람 그룹 정지(시간표) 지움
    assert rig.order[-1] == 'schedule_resume'
    assert set(rig.order[:2]) == {'resume:floating2', 'resume:floating4'}
    assert rig.guard.calls[-1] == 'resume'
    assert {row['pc_id']: row['code'] for row in result['results']}['floating3'] == 'resuming'


def test_resume_on_a_running_pc_says_so(rig):
    result = rig.store.act('resume', 'floating3')
    assert result['results'][0]['code'] == 'not_stopped'
    assert rig.schedule_resumes == 1


def test_password_locks_the_whole_page_until_login(rig):
    """사용자 2026-12-07 「페이지 들어가려면 비밀번호」 · 상태 · STOP · RESUME 모두 잠금"""
    rig.store.set_password('lapass')
    assert rig.store.password_required()
    for call in (rig.store.status_all, lambda: rig.store.act('stop', 'all'), lambda: rig.store.act('resume', 'all')):
        with pytest.raises(PasswordError):
            call()
    assert rig.guard.calls == [] and rig.calls == [], '잠겨 있으면 아무것도 하지 않는다'
    with pytest.raises(PasswordError):
        rig.store.login('wrong')
    assert rig.sleeps == [store_control.WRONG_PASSWORD_DELAY_SEC], '틀리면 늦게 답한다'
    token = rig.store.login('lapass')
    assert token == token_for('lapass')
    assert rig.store.status_all(token)['success'] is True
    assert rig.store.act('stop', 'all', token)['success'] is True
    assert rig.store.act('resume', 'all', token)['success'] is True
    assert 'lapass' not in (rig.root / store_control.CONFIG_FILE).read_text(encoding='utf-8')


def test_no_password_file_means_no_lock(rig):
    assert rig.store.password_required() is False
    assert rig.store.login('anything') == ''
    assert rig.store.status_all()['success'] is True
    assert rig.store.act('stop', 'all')['success'] is True


def test_peers_need_no_password(rig):
    """사용자 2026-12-08 「로봇 PC 들은 비밀번호 필요 없어 · 저 페이지만」 · 비밀번호는 이 PC 화면 잠금만"""
    rig.store.set_password('lapass')
    token = token_for('lapass')
    assert rig.store.act('stop', 'all', token)['success'] is True
    result = rig.store.act('resume', 'all', token)
    assert result['success'] is True
    assert {row['pc_id']: row['code'] for row in result['results']}['floating4'] == 'resuming'


def test_changing_the_password_needs_the_current_one(rig):
    rig.store.set_password('one')
    with pytest.raises(PasswordError):
        rig.store.set_password('two', 'wrong')
    assert rig.sleeps == [store_control.WRONG_PASSWORD_DELAY_SEC]
    rig.store.set_password('two', 'one')
    assert rig.store.authorized(token_for('two'))
    rig.store.set_password('', 'two')
    assert rig.store.password_required() is False
    assert rig.store.authorized('')


def test_status_lists_every_robot_and_marks_the_silent_one(rig):
    rig.down.add('10.0.0.2:8000')
    status = rig.store.status_all()
    rows = {row['pc_id']: row for row in status['pcs']}
    assert rows['floating2']['state'] == 'unreachable'
    assert rows['floating4']['state'] == 'running'
    assert rows['floating4']['pc_id'] == 'floating4', '이름은 이 PC 표 기준'
    assert rows['floating3']['state'] == 'running'
    assert rows['floating3']['next_cycle_unix'] == NOW + 600
    assert status['password_required'] is False


def test_time_and_date_text_in_this_pc_timezone():
    """매장 화면 「until 9:05 PM」 · 「starts at 12:07 AM」 · 날짜 「2026-12-10」 · H5"""
    assert clock_text(datetime(2026, 12, 10, 21, 5).timestamp()) == '9:05 PM'
    assert clock_text(datetime(2026, 12, 10, 0, 7).timestamp()) == '12:07 AM'
    assert clock_text(datetime(2026, 12, 10, 12, 0).timestamp()) == '12:00 PM'
    assert clock_text(0) == ''
    assert date_text(datetime(2026, 12, 10, 23, 59).timestamp()) == '2026-12-10'


def test_local_view_carries_playback_schedule_and_waiting(rig):
    """한 줄 「Playing · On Schedule until 9:00 PM」 · 막대 · WAITING 에 쓰는 칸 · H5"""
    rig.until = datetime(2026, 12, 10, 21, 0).timestamp()
    rig.run = {'state': 'running', 'progress': {'elapsed_sec': 30.0, 'duration_sec': 900.0}}
    view = rig.store.local_view()
    assert view['state'] == 'running'
    assert view['run_state'] == 'running'
    assert view['progress'] == {'elapsed_sec': 30.0, 'duration_sec': 900.0}
    assert view['operating_until_text'] == '9:00 PM'
    assert view['next_cycle_text'] == clock_text(NOW + 600)
    assert view['resume_waiting'] is False
    # 초기 위치 이동 · 막대 없음
    rig.run = {'state': 'initializing', 'progress': {'elapsed_sec': 1.0, 'duration_sec': 900.0}}
    view = rig.store.local_view()
    assert (view['state'], view['run_state'], view['progress']) == ('running', 'initializing', None)
    # 재개를 마치고 첫 재생 전
    rig.run = {'state': 'idle'}
    rig.guard.resumed_at = NOW - 5
    view = rig.store.local_view()
    assert view['state'] == 'waiting'
    assert view['resume_waiting'] is True
    # 운영시간 밖 · 지난 다음 회차 시각은 빈 글
    rig.until = 0.0
    rig.now = NOW + 601
    view = rig.store.local_view()
    assert view['operating_until_text'] == ''
    assert view['next_cycle_text'] == ''


def test_status_all_has_the_date(rig):
    assert rig.store.status_all()['date_text'] == date_text(NOW)


# ------------------------------------------------------------------ 길


def _app(rig):
    app = FastAPI()
    store_routes.register_store_routes(app, SimpleNamespace(store_control=rig.store))
    return TestClient(app)


def test_routes_are_locked_until_the_cookie_is_set(rig):
    rig.store.set_password('lapass')
    client = _app(rig)
    assert client.get('/api/store/status').status_code == 401
    assert client.post('/api/store/stop', json={'target': 'all'}).status_code == 401
    assert client.post('/api/store/resume', json={'target': 'all'}).status_code == 401
    assert client.post('/api/store/login', json={'password': 'bad'}).status_code == 401
    login = client.post('/api/store/login', json={'password': 'lapass'})
    assert login.status_code == 200
    assert 'httponly' in login.headers['set-cookie'].lower()
    assert 'max-age=34560000' in login.headers['set-cookie'].lower()
    assert client.get('/api/store/status').status_code == 200
    assert client.post('/api/store/stop', json={'target': 'all'}).status_code == 200
    assert client.post('/api/store/resume', json={'target': 'all'}).status_code == 200


def test_peer_routes_need_no_password(rig):
    rig.store.set_password('lapass')
    client = _app(rig)
    assert client.get('/api/store/local/status').status_code == 200
    assert client.post('/api/store/local/stop').json()['code'] == 'stopped'
    assert client.post('/api/store/local/resume').status_code == 200


def test_store_page_is_served(monkeypatch, tmp_path):
    monkeypatch.setattr(system_routes, 'get_package_share_directory', lambda _name: str(tmp_path))
    monkeypatch.setenv('MOTION_WORKSPACE', str(REPO))
    app = FastAPI()
    system_routes.register_system_routes(app, bridge=None, project_call=None)
    client = TestClient(app)
    page = client.get('/store')
    assert page.status_code == 200
    assert '/static/store/store.js' in page.text
    assert client.get('/static/store/store_model.js').status_code == 200
