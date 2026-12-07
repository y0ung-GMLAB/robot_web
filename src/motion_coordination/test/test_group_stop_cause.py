"""그룹 정지 이유 · 참가 PC 로그 「재생 정지 · 그룹 정지 · floating1 · 「정지」 버튼」 · humble 만 · H2 (사용자 2026-12-07)

진행 PC 가 즉시 정지 명령의 `stop_reason` 칸(원래 있는 칸 · 연동 버전 그대로)에 이유를 싣고, 받는 PC 는
감독 정지 · 재생 정지 둘 다에 같은 이유를 실어 보낸다 · 어느 쪽이 먼저 닿아도 같은 글이 남는다.
"""

from motion_coordination.coordination_node import group_stop_cause
from local_link_fakes import fake_link
from test_coordination_node import _node


def _routed(link):
    node = _node()
    node._local_link = link
    node._local_http = lambda path, payload=None, **_kwargs: {'success': True, 'message': 'web'}
    return node


def test_the_cause_names_the_master_and_what_it_said():
    assert group_stop_cause('floating1', '「정지」 버튼') == '그룹 정지 · floating1 · 「정지」 버튼'
    # 옛 진행 PC(이유 칸 비움) · 코드 값(회차 후 정지 · 시간표)은 사람이 읽는 이유가 아니다
    assert group_stop_cause('floating1', '') == '그룹 정지 · floating1'
    assert group_stop_cause('floating1', 'now') == '그룹 정지 · floating1'
    assert group_stop_cause('', '') == '그룹 정지'


def test_a_group_stop_carries_its_cause_to_the_supervisor_and_the_runtime():
    link = fake_link()
    node = _routed(link)

    node._call_local_control({
        'command': 'stop_now', 'execution_id': 'exec-a', 'cause': '그룹 정지 · floating1 · 「정지」 버튼',
    }, timeout_sec=0.25)

    assert link.safety_sent[0]['cause'] == '그룹 정지 · floating1 · 「정지」 버튼'
    assert [(row['command'], row['payload'].get('cause')) for row in link.sent] == [
        ('stop', '그룹 정지 · floating1 · 「정지」 버튼'),
    ]


def test_a_stop_without_a_cause_sends_the_same_plain_requests_as_before():
    link = fake_link()
    node = _routed(link)

    node._call_local_control({'command': 'stop_now', 'execution_id': 'exec-a'}, timeout_sec=0.25)

    assert link.safety_sent == [{'request_id': link.safety_sent[0]['request_id'], 'command': 'safety_motion_stop'}]
    assert 'cause' not in link.sent[0]['payload']


def test_the_master_sends_the_pressed_button_with_the_group_stop():
    from motion_coordination.group_execution import GroupExecution
    from test_coordination_node import _Publisher

    node = _node()
    node._execution = GroupExecution()
    node._execution.begin('pc-a', ('pc-a', 'pc-b'))
    local = []
    node._call_local_control = lambda payload, **_kwargs: local.append(dict(payload)) or {'success': True}
    node._command_pub = _Publisher()

    node._request_group_stop(after_cycle=False, cause='「즉시 정지」 버튼')

    assert local[0]['cause'] == '「즉시 정지」 버튼'
    assert node._command_pub.messages[0].command == 'stop_now'
    assert node._command_pub.messages[0].stop_reason == '「즉시 정지」 버튼'


def test_a_group_stop_without_a_button_still_says_it_was_a_group_stop():
    from motion_coordination.group_execution import GroupExecution
    from test_coordination_node import _Publisher

    node = _node()
    node._execution = GroupExecution()
    node._execution.begin('pc-a', ('pc-a', 'pc-b'))
    local = []
    node._call_local_control = lambda payload, **_kwargs: local.append(dict(payload)) or {'success': True}
    node._command_pub = _Publisher()

    node._request_group_stop(after_cycle=False)

    assert local[0]['cause'] == '그룹 정지 요청'
    assert node._command_pub.messages[0].stop_reason == '그룹 정지 요청'


def test_a_cancel_before_start_carries_its_cause_too():
    link = fake_link()
    node = _routed(link)

    node._call_local_control({
        'command': 'group_cancel', 'execution_id': 'exec-a', 'cause': '그룹 정지 · floating1',
    }, timeout_sec=0.25)

    assert [(row['command'], row['payload'].get('cause')) for row in link.sent] == [
        ('group_cancel', '그룹 정지 · floating1'),
    ]
