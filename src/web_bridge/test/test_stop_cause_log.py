"""재생 정지 한 줄 · 무엇이 세웠나 · 「원인」 글자 없이 · humble 만 · H2 (사용자 2026-12-07)

요청 · 「정지하면 로그로 · 수동 조작인지 · 지진인지 · 스케줄인지 · 모터 에러인지 · 모터 에러면 몇 번인지」
"""

from types import SimpleNamespace

from motion_web_bridge.safety_service import SafetyService
from test_motor_event_log import event_log_bridge


def _stops(log):
    return [event for event in log.events()['events'] if event['event_type'] == 'motion_stopped']


RUN = {'motion_file_id': 'a.json', 'axes': [{}, {}]}


def _play_then(log, end):
    log.record_motion_run_transition({'state': 'idle'})
    log.record_motion_run_transition({'state': 'running', **RUN})
    log.record_motion_run_transition({**RUN, **end})


def test_a_stop_line_says_what_stopped_it(tmp_path):
    log = event_log_bridge(tmp_path)
    _play_then(log, {'state': 'stopping', 'stop_cause': '「정지」 버튼'})
    log.record_motion_run_transition({**RUN, 'state': 'stopped', 'message': '연속 모션 정지', 'stop_cause': '「정지」 버튼'})

    stops = _stops(log)
    assert len(stops) == 1, '정지 중 → 정지 · 한 번만'
    assert stops[0]['content'] == '재생 정지 · 「정지」 버튼'
    assert stops[0]['category'] == 'motion'
    assert stops[0]['target'] == 'a.json · 2축'


def test_an_alarm_error_without_a_cause_names_the_motor(tmp_path):
    log = event_log_bridge(tmp_path)
    log.record_motor_error_transitions({'motors': [{
        'controller_index': 1, 'fault': True, 'errorcode': 0x1600, 'errorcode_hex': '0x1600', 'error_text': '과부하',
    }]})
    _play_then(log, {'state': 'error', 'message': '모션 실행 실패: 2등급 서보 에러: 전체 모터 동작 차단'})

    assert _stops(log)[0]['content'] == '재생 정지 · 1번 모터 알람 0x1600 과부하'


def test_without_a_cause_the_runtime_message_is_shown(tmp_path):
    log = event_log_bridge(tmp_path)
    _play_then(log, {'state': 'stopped', 'message': '운영 구간 종료: 회차 후 정지'})
    assert _stops(log)[0]['content'] == '재생 정지 · 운영 구간 종료: 회차 후 정지'

    log2 = event_log_bridge(tmp_path / 'b')
    _play_then(log2, {'state': 'error', 'message': '모션 실행 실패: 재생 프레임 전송 실패'})
    assert _stops(log2)[0]['content'] == '재생 정지 · 재생 프레임 전송 실패'


def test_a_normal_end_and_a_stop_while_idle_write_no_stop_line(tmp_path):
    log = event_log_bridge(tmp_path)
    _play_then(log, {'state': 'completed', 'message': '모션 실행 완료'})
    log.record_motion_run_transition({'state': 'stopped', 'message': '정지 요청', 'stop_cause': '「정지」 버튼'})
    assert _stops(log) == []


def test_a_stop_while_waiting_at_the_initial_position_is_written(tmp_path):
    log = event_log_bridge(tmp_path)
    log.record_motion_run_transition({'state': 'idle'})
    log.record_motion_run_transition({'state': 'initialized'})
    log.record_motion_run_transition({'state': 'stopped', 'stop_cause': '지진 M4.6 · 42.0 km'})
    assert _stops(log)[0]['content'] == '재생 정지 · 지진 M4.6 · 42.0 km'


def test_the_stop_buttons_send_their_names_to_this_pc_and_to_the_group():
    sent = []
    group = SimpleNamespace(
        local_execution_blocker=lambda: '그룹 실행 중',
        request_control=lambda payload: sent.append(dict(payload)),
    )
    bridge = SimpleNamespace(
        coordination=group,
        publish_safety_stop=lambda emergency, cause='': sent.append(('local', emergency, cause)) or 'req-1',
    )
    SafetyService(bridge).stop(emergency=False, kind='전체 동작 정지', message='보냈습니다', cause='「정지」 버튼')
    assert sent == [('local', False, '「정지」 버튼'), {'command': 'stop_now', 'cause': '「정지」 버튼'}]


def test_the_routes_and_the_ui_use_the_on_screen_button_names():
    from pathlib import Path

    from motion_web_bridge import safety_service

    assert safety_service.MOTION_STOP_CAUSE == '「정지」 버튼'
    assert safety_service.EMERGENCY_STOP_CAUSE == '「긴급 정지」 버튼'
    root = Path(__file__).resolve().parents[2]
    actions = (root / 'web_ui' / 'static' / 'v2' / 'js' / 'actions.js').read_text(encoding='utf-8')
    assert "stop: '「정지」 버튼'" in actions
    assert "emergency: '「긴급 정지」 버튼'" in actions
    assert "now: '「즉시 정지」 버튼'" in actions


def test_stop_after_cycle_says_who_asked(monkeypatch):
    from motion_web_bridge.bridge_node import MotionWebBridge

    sent = []
    bridge = MotionWebBridge.__new__(MotionWebBridge)
    bridge.schedule_end = None
    bridge._request_motion_run = lambda command, request, timeout_sec: sent.append(dict(request)) or {'success': True}

    bridge.motion_run_stop_after_cycle({})
    bridge.motion_run_stop_after_cycle({'reason': 'schedule_end'})
    bridge.motion_run_stop_after_cycle({'group_wide': True})

    assert [row['cause'] for row in sent] == ['「이번 회차 후 정지」 버튼', '운영 종료', '그룹 회차 후 정지']


def test_a_group_stop_between_cycles_is_written(tmp_path):
    """그룹 회차 사이(장벽 · `motion_completed`) 에 선 것도 한 줄"""
    log = event_log_bridge(tmp_path)
    _play_then(log, {'state': 'motion_completed'})
    log.record_motion_run_transition({'state': 'stopped', 'message': '현재 그룹 모션 회차 완료 후 정지'})
    assert _stops(log)[0]['content'] == '재생 정지 · 현재 그룹 모션 회차 완료 후 정지'
