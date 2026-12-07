"""정지 이유 · 감독이 표지와 같이 safety 상태 `stop_cause` 에 싣는다 · humble 만 · H2 (사용자 2026-12-07)

- 정지 요청의 `cause`(「정지」 버튼 · 지진 · 그룹 정지 · 프로그램 재시작)
- 서보 알람으로 감독이 스스로 세우면 「2번 모터 알람 0x1600 과부하」
"""

import json

from std_msgs.msg import String

from test_stop_fence import Capture, _last_safety, _supervisor


def test_a_stop_request_carries_its_cause_into_the_safety_status():
    supervisor = _supervisor()
    supervisor._result_pub = Capture()
    supervisor._safety_request_callback(String(data=json.dumps({
        'request_id': 'r1', 'command': 'safety_motion_stop', 'cause': '「정지」 버튼',
    })))
    safety = _last_safety(supervisor)
    assert safety['stop_epoch'] == 1
    assert safety['stop_cause'] == '「정지」 버튼'


def test_each_stop_has_its_own_cause_and_an_old_caller_leaves_it_empty():
    supervisor = _supervisor()
    supervisor._handle_safety_stop(True, cause='지진 M4.6 · 42.0 km')
    assert _last_safety(supervisor)['stop_cause'] == '지진 M4.6 · 42.0 km'
    supervisor._handle_safety_stop(True)
    assert _last_safety(supervisor)['stop_cause'] == ''


def test_an_alarm_stop_names_the_motor_and_the_code():
    supervisor = _supervisor()
    supervisor._servo_alarm_guard_instance()._active = [
        {'axis': 2, 'code': 0x1600, 'grade': 2, 'error_text': '과부하', 'errorcode_hex': '0x1600'},
        {'axis': 0, 'code': 0x0001, 'grade': 1, 'error_text': '경고', 'errorcode_hex': '0x0001'},
    ]
    assert supervisor._servo_alarm_stop_cause() == '2번 모터 알람 0x1600 과부하'
