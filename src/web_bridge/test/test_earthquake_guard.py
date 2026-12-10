"""정지 유지 · 지진 감시 · 매장 화면 STOP · 수정 목록 H1 · H3 (humble 만 · 임시) · 사용자 2026-12-07

긴급 정지 → 유지(새 지진 · 다시 STOP 이면 세운 쪽만 더함 · 잠김이 풀리면 다시 잠금) → **자동 재개 없음** →
사람 RESUME(매장 화면 · 「지진 정지 해제」) → 프로그램 재시작 → 정지 전 서보 ON → 재생 문 열림 · 실패는 사람 확인.
"""

import json
from types import SimpleNamespace

import pytest

from motion_web_bridge import run_mode_gate
from motion_web_bridge.earthquake_guard import (
    PHASE_HOLDING,
    PHASE_IDLE,
    PHASE_NEEDS_CHECK,
    PHASE_RESUMING,
    STATE_FILE,
    EarthquakeGuard,
    GuardConfig,
    distance_km,
    next_poll_at,
    parse_config,
    qualifying_events,
)

# 시험용 매장 위치 · 실제 매장 아님
HOME = (34.0, -118.0)
NOW = 1_800_000_000.0


def feature(event_id, mag, lat, lon, origin):
    return {
        'id': event_id,
        'properties': {'mag': mag, 'time': origin * 1000.0, 'place': 'test place'},
        'geometry': {'coordinates': [lon, lat, 10.0]},
    }


class Rig:
    """가짜 브리지 · 모터 3개(AC) · 0 · 1 서보 ON"""

    def __init__(self, root, *, config=None, servo_on=(0, 1), run_mode='schedule', window=True):
        self.now = NOW
        self.root = root
        self.feed = {'features': []}
        self.safety = {'emergency_latched': False}
        self.motors = [
            {'controller_index': axis, 'state': 'detected', 'motor_type': 'ac_servo',
             'servo_on': axis in servo_on, 'fault': False, 'errorcode': 0}
            for axis in range(3)
        ]
        self.stops = 0
        self.causes = []
        self.restarts = 0
        self.servo_on_calls = []
        self.events = []
        self.run_mode = run_mode
        self.window = window
        self.playing = False
        if config is not None:
            path = root / 'config' / 'earthquake_guard.local.json'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(config), encoding='utf-8')
        self.guard = self.make_guard()

    def make_guard(self):
        return EarthquakeGuard(
            workspace_root=self.root,
            emergency_stop=self.stop,
            safety_status=lambda: dict(self.safety),
            motors=lambda: [dict(motor) for motor in self.motors],
            ac_servo_on=self.servo_on,
            dynamixel_torque_on=lambda axes: {'success': True},
            restart_program=self.restart,
            run_mode=lambda: self.run_mode,
            window_open=lambda: self.window,
            playing=lambda: self.playing,
            record_event=lambda kind, text, details: self.events.append(kind),
            fetch=lambda url: self.feed,
            clock=lambda: self.now,
            sleep=lambda sec: None,
        )

    def stop(self, cause=''):
        self.stops += 1
        self.causes.append(cause)
        self.safety = {'emergency_latched': True}
        for motor in self.motors:
            motor['servo_on'] = False

    def restart(self):
        self.restarts += 1
        return {'success': True}

    def servo_on(self, axis):
        self.servo_on_calls.append(axis)
        self.motors[axis]['servo_on'] = True
        return {'success': True}

    def quake(self, event_id='q1', mag=5.0, km_north=10.0, minutes_ago=2.0):
        lat = HOME[0] + km_north / 111.2
        self.feed = {'features': [feature(event_id, mag, lat, HOME[1], self.now - minutes_ago * 60.0)]}

    def tick(self, seconds=0.0):
        self.now += seconds
        self.guard.tick()

    def phase(self):
        return self.guard.status()['phase']


ON = {'enabled': True, 'latitude': HOME[0], 'longitude': HOME[1], 'radius_km': 100, 'min_magnitude': 4.0,
      'hold_min': 30}


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path, config=ON)


def test_distance_and_filter():
    # 위도 1° ≈ 111 km
    assert distance_km(34.0, -118.0, 35.0, -118.0) == pytest.approx(111.2, abs=0.5)
    config = parse_config(ON)
    feed = {'features': [
        feature('near-big', 4.5, 34.5, -118.0, NOW - 60),     # 56 km · M4.5 → 해당
        feature('near-small', 3.9, 34.1, -118.0, NOW - 60),   # 규모 미달
        feature('far-big', 6.0, 36.0, -118.0, NOW - 60),      # 222 km · 반경 밖
        feature('old', 5.0, 34.1, -118.0, NOW - 31 * 60),     # 유효 시간(30 분)보다 오래됨
        {'id': 'broken', 'properties': {'mag': None}, 'geometry': {}},
    ]}
    found = qualifying_events(feed, config, NOW)
    assert [event['id'] for event in found] == ['near-big']
    assert found[0]['km'] == pytest.approx(55.6, abs=0.5)


def test_config_validation():
    with pytest.raises(ValueError, match='위도'):
        parse_config({'enabled': True})
    with pytest.raises(ValueError, match='반경'):
        parse_config({**ON, 'radius_km': 0})
    assert parse_config({}) == GuardConfig()   # 기본 = 꺼짐


def test_polls_on_the_same_clock_grid_for_every_pc():
    assert next_poll_at(NOW + 1.0) == next_poll_at(NOW + 29.0) == NOW + 30.0


def test_disabled_guard_never_reads_the_feed(tmp_path):
    rig = Rig(tmp_path)   # 설정 파일 없음 = 꺼짐
    rig.quake()
    rig.tick()
    assert rig.stops == 0 and rig.phase() == PHASE_IDLE


def test_quake_latches_emergency_stop_and_blocks_starts(rig, monkeypatch):
    rig.quake()
    rig.tick()
    assert rig.stops == 1
    assert rig.phase() == PHASE_HOLDING
    assert rig.guard.status()['sources'] == ['earthquake']
    state = json.loads((rig.root / STATE_FILE).read_text(encoding='utf-8'))
    assert state['restore'] == {'ac_servo': [0, 1], 'dynamixel': []}
    bridge = SimpleNamespace(earthquake_guard=rig.guard)
    monkeypatch.setattr(run_mode_gate, 'current_run_mode', lambda _bridge: 'schedule')
    assert '지진' in run_mode_gate.motion_command_block_reason(bridge)
    assert 'earthquake_stop' in rig.events
    # 로그 「재생 정지 · 지진 M5.0 · …」 · H2
    assert rig.causes[0].startswith('지진 M5.0 · ')


def test_no_automatic_resume_only_a_person(rig):
    """사용자 2026-12-07 · 「지진 API 는 STOP 만 · 재개는 사람 RESUME 만」 · H3"""
    rig.quake()
    rig.tick()
    rig.tick(3 * 3600.0)
    assert rig.phase() == PHASE_HOLDING
    assert rig.restarts == 0
    assert rig.guard.block_reason()


def test_same_event_does_not_stop_twice(rig):
    rig.quake()
    rig.tick()
    rig.tick(30.0)
    assert rig.stops == 1


def test_relatches_when_the_latch_is_gone_during_the_hold(rig):
    rig.quake()
    rig.tick()
    rig.safety = {'emergency_latched': False}   # 사람이 프로그램 재시작 · 재부팅
    rig.tick(10.0)
    assert rig.stops == 2


def test_new_quake_while_holding_stops_again_and_keeps_holding(rig):
    rig.quake('q1', minutes_ago=2)
    rig.tick()
    rig.quake('q2', minutes_ago=0)
    rig.tick(600.0)
    assert rig.phase() == PHASE_HOLDING
    assert rig.stops == 2
    assert [event['id'] for event in rig.guard.status()['events']] == ['q1', 'q2']
    assert 'earthquake_again' in rig.events


def test_resume_restarts_program_then_restores_servos(rig):
    rig.quake()
    rig.tick()
    rig.guard.resume()
    assert rig.phase() == PHASE_RESUMING
    rig.tick(1.0)
    assert rig.restarts == 1
    rig.tick(5.0)   # 재시작 기다리는 중 · 다시 요청하지 않는다
    assert rig.restarts == 1
    # 새 프로세스 · 잠김 해제 · 같은 상태 파일에서 이어 간다
    rig.safety = {'emergency_latched': False}
    rig.guard = rig.make_guard()
    assert rig.guard.block_reason()   # 서보 켜기 전에는 아직 막는다
    rig.tick(5.0)
    assert rig.servo_on_calls == [0, 1]
    assert rig.phase() == PHASE_IDLE
    assert rig.guard.block_reason() == ''
    assert rig.guard.status()['sources'] == []
    assert 'hold_resume' in rig.events


def test_release_button_is_the_same_as_resume(rig):
    rig.quake()
    rig.tick()
    assert rig.guard.release()['resumed'] is True
    assert rig.phase() == PHASE_RESUMING


def test_failed_servo_on_needs_a_person_then_resume_retries(rig):
    rig.quake()
    rig.tick()
    rig.guard.resume()
    rig.safety = {'emergency_latched': False}
    rig.servo_on = lambda axis: {'success': False, 'message': 'alarm'}
    rig.guard = rig.make_guard()
    rig.tick(1.0)
    assert rig.phase() == PHASE_NEEDS_CHECK
    assert rig.guard.block_reason()
    rig.guard.resume()
    assert rig.phase() == PHASE_RESUMING


def test_outside_operating_hours_servos_stay_off(tmp_path):
    rig = Rig(tmp_path, config=ON, window=False)
    rig.quake()
    rig.tick()
    rig.guard.resume()
    rig.safety = {'emergency_latched': False}
    rig.tick(5.0)
    assert rig.servo_on_calls == []
    assert rig.phase() == PHASE_IDLE


def test_quake_during_resume_goes_back_to_holding_and_stops(rig):
    rig.quake('q1')
    rig.tick()
    rig.guard.resume()
    assert rig.phase() == PHASE_RESUMING
    rig.quake('q2', minutes_ago=0)
    rig.tick(30.0)
    assert rig.phase() == PHASE_HOLDING
    assert rig.stops == 2


def test_simulated_quake_holds_until_resume(rig):
    rig.guard.simulate()
    assert rig.stops == 1 and rig.phase() == PHASE_HOLDING
    assert rig.causes == ['지진 시험']
    assert rig.guard.status()['test'] is True
    rig.tick(3600.0)
    assert rig.phase() == PHASE_HOLDING


def test_unreadable_state_file_waits_for_a_person(tmp_path):
    path = tmp_path / STATE_FILE
    path.parent.mkdir(parents=True)
    path.write_text('{broken', encoding='utf-8')
    rig = Rig(tmp_path, config=ON)
    assert rig.phase() == PHASE_NEEDS_CHECK


def test_old_h1_state_file_counts_as_an_earthquake_hold(tmp_path):
    path = tmp_path / STATE_FILE
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'phase': 'holding', 'until': NOW + 100, 'seen': ['q1'],
                                'restore': {'ac_servo': [0], 'dynamixel': []}}), encoding='utf-8')
    rig = Rig(tmp_path, config=ON)
    assert rig.guard.status()['sources'] == ['earthquake']
    rig.tick(3600.0)
    assert rig.phase() == PHASE_HOLDING   # 옛 대기 끝 시각을 지나도 자동 재개 없음


# ------------------------------------------------------------------ 매장 화면 STOP · RESUME (H3)


def test_store_stop_holds_until_resume(rig):
    rig.guard.store_stop()
    assert rig.stops == 1
    assert rig.causes == ['매장 화면 STOP']
    assert rig.phase() == PHASE_HOLDING
    assert rig.guard.status()['sources'] == ['store']
    assert '매장 화면 STOP' in rig.guard.block_reason()
    rig.tick(3600.0)
    assert rig.phase() == PHASE_HOLDING
    rig.guard.resume()
    assert rig.phase() == PHASE_RESUMING


def test_quake_after_store_stop_keeps_both_and_one_resume_releases_both(rig):
    """STOP 뒤 지진 · 지진 대기 중 STOP · RESUME 하나가 둘 다 푼다 · 사용자 2026-12-07"""
    rig.guard.store_stop()
    rig.quake()
    rig.tick()
    assert rig.guard.status()['sources'] == ['store', 'earthquake']
    assert '지진' in rig.guard.block_reason()
    # 정지 전 서보는 처음 STOP 때 것 · 지진이 덮지 않는다
    state = json.loads((rig.root / STATE_FILE).read_text(encoding='utf-8'))
    assert state['restore'] == {'ac_servo': [0, 1], 'dynamixel': []}
    rig.guard.resume()
    rig.safety = {'emergency_latched': False}
    rig.tick(1.0)
    assert rig.phase() == PHASE_IDLE
    assert rig.servo_on_calls == [0, 1]


def test_store_stop_during_resume_stops_again(rig):
    rig.guard.store_stop()
    rig.guard.resume()
    assert rig.phase() == PHASE_RESUMING
    rig.guard.store_stop()
    assert rig.phase() == PHASE_HOLDING
    assert rig.stops == 2


def test_resume_clears_a_plain_emergency_latch_and_turns_on_every_detected_motor(rig):
    """기존 화면 「긴급 정지」 뒤 · 유지 상태 없음 · RESUME 이 같은 길로 · 정지 전 서보를 몰라 모두 켠다"""
    rig.stop('「긴급 정지」 버튼')
    result = rig.guard.resume()
    assert result['resumed'] is True
    assert rig.guard.status()['sources'] == ['latch']
    rig.tick(1.0)
    assert rig.restarts == 1
    rig.safety = {'emergency_latched': False}
    rig.tick(1.0)
    assert rig.servo_on_calls == [0, 1, 2]
    assert rig.phase() == PHASE_IDLE


def test_resume_when_nothing_is_stopped_does_nothing(rig):
    result = rig.guard.resume()
    assert result['resumed'] is False
    assert rig.phase() == PHASE_IDLE
    assert rig.restarts == 0


def _resume_to_idle(rig):
    """STOP → RESUME → 재시작 → 서보 ON → 유지 끝"""
    rig.guard.store_stop()
    rig.guard.resume()
    rig.tick(1.0)
    rig.safety = {'emergency_latched': False}
    rig.guard = rig.make_guard()
    rig.tick(5.0)
    assert rig.phase() == PHASE_IDLE


def test_after_resume_waits_for_the_first_cycle_even_across_a_restart(rig):
    """매장 화면 WAITING · 재개를 마친 뒤 첫 재생(초기 위치 이동 포함) 전까지 · H5"""
    _resume_to_idle(rig)
    resumed = rig.guard.status()['resumed_at']
    assert resumed == rig.now
    rig.tick(30.0)
    assert rig.guard.status()['resumed_at'] == resumed, '재생 전에는 그대로'
    rig.guard = rig.make_guard()   # 웹 재시작 · 파일에서 이어 간다
    assert rig.guard.status()['resumed_at'] == resumed
    rig.playing = True
    rig.tick(1.0)
    assert rig.guard.status()['resumed_at'] == 0.0
    rig.guard = rig.make_guard()
    assert rig.guard.status()['resumed_at'] == 0.0, '파일에서도 지움'


def test_a_new_stop_drops_the_waiting_mark(rig):
    _resume_to_idle(rig)
    assert rig.guard.status()['resumed_at'] > 0
    rig.guard.store_stop()
    assert rig.guard.status()['resumed_at'] == 0.0
    state = json.loads((rig.root / STATE_FILE).read_text(encoding='utf-8'))
    assert 'resumed_at' not in state


def test_no_waiting_mark_without_a_resume(rig):
    rig.tick(10.0)
    assert rig.guard.status()['resumed_at'] == 0.0


def test_many_stops_need_one_resume_and_never_stop_again_afterwards(rig):
    """STOP 을 여러 번 눌러도 쌓이지 않는다 · RESUME 한 번이면 풀리고 · 그 뒤 다시 서지 않는다(사용자 2026-12-10)"""
    for _ in range(3):
        rig.guard.store_stop()
        rig.tick(1.0)
    assert rig.stops == 3, '누를 때마다 긴급 정지는 다시 보낸다'
    assert rig.guard.status()['sources'] == ['store'], '세운 쪽은 하나'
    state = json.loads((rig.root / STATE_FILE).read_text(encoding='utf-8'))
    assert state['restore']['ac_servo'] == [0, 1], '두 번째 STOP 이 「켜져 있던 서보」 를 지우지 않는다'
    _resume_to_idle_after_stop(rig)
    assert rig.servo_on_calls == [0, 1]
    stops = rig.stops
    rig.tick(3600.0)
    rig.guard = rig.make_guard()   # 재시작해도
    rig.tick(3600.0)
    assert rig.phase() == PHASE_IDLE
    assert rig.stops == stops, 'RESUME 뒤 다시 서지 않는다'


def _resume_to_idle_after_stop(rig):
    rig.guard.resume()
    rig.tick(1.0)
    rig.safety = {'emergency_latched': False}
    rig.guard = rig.make_guard()
    rig.tick(5.0)
    assert rig.phase() == PHASE_IDLE
