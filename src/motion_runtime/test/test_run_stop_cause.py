"""정지 이유 · 재생 관리자 상태 `stop_cause` · 웹 로그 「재생 정지 · …」 · humble 만 · H2 (사용자 2026-12-07)

- 정지를 보낸 쪽이 실은 이유(재생 정지 요청 `cause` · 감독 정지 표지의 `stop_cause`)를 실행에 남긴다
- 실행 하나에 **처음 온 이유**만 · 「정지」 버튼 뒤 따라오는 그룹 정지 · 재생 정지 요청이 덮지 않는다
- 다음 실행 상태에는 실리지 않는다
"""

import threading

from motion_runtime.motion_run_manager import MotionRunManager


class _Logger:
    def info(self, _message):
        pass

    warn = warning = error = debug = info


def _manager(*, alive=True):
    manager = MotionRunManager.__new__(MotionRunManager)
    manager._run_lock = threading.RLock()
    manager._run_seq = 3
    manager._run_stop_marker = ('boot-a', 1)
    manager._safety_status_lock = threading.Lock()
    manager.get_logger = lambda: _Logger()
    release = threading.Event()
    manager._run_thread = threading.Thread(target=release.wait, daemon=True)
    if alive:
        manager._run_thread.start()
    manager._run_task_done = False
    manager._release = release
    stopped = []
    manager.stop_for_supervisor = lambda marker: stopped.append(marker) or True
    manager._announce_playback_session = lambda: None
    return manager, stopped


def test_the_first_cause_of_a_run_wins():
    manager, _ = _manager()
    manager._note_stop_cause({'cause': '「정지」 버튼'})
    manager._note_stop_cause({'cause': '그룹 정지 · floating1 · 「정지」 버튼'})
    manager._note_stop_cause({})
    with manager._run_lock:
        assert manager._stop_cause_for_status() == '「정지」 버튼'
    manager._release.set()


def test_the_next_run_starts_without_a_cause():
    manager, _ = _manager()
    manager._note_stop_cause({'cause': '지진 M4.6 · 42.0 km'})
    manager._run_seq += 1   # 새 실행 (`_claim_run_slot`)
    with manager._run_lock:
        assert manager._stop_cause_for_status() == ''
    manager._note_stop_cause({'cause': '운영 종료'})
    with manager._run_lock:
        assert manager._stop_cause_for_status() == '운영 종료'
    manager._release.set()


def test_a_supervisor_stop_hands_over_its_cause_with_the_marker():
    manager, stopped = _manager()
    manager._on_stop_marker({'stop_boot': 'boot-a', 'stop_epoch': 2, 'stop_cause': '2번 모터 알람 0x1600 과부하'})
    assert stopped == [('boot-a', 2)]
    with manager._run_lock:
        assert manager._stop_cause_for_status() == '2번 모터 알람 0x1600 과부하'
    manager._release.set()


def test_an_alarm_stop_that_ends_the_run_as_an_error_still_keeps_its_cause():
    """알람 · 긴급과 함께 온 정지는 재생기가 오류로 끝낸다 · 이유는 그래도 남는다"""
    manager, stopped = _manager()
    manager._on_stop_marker({
        'stop_boot': 'boot-a', 'stop_epoch': 2, 'emergency_latched': True, 'stop_cause': '「긴급 정지」 버튼',
    })
    assert stopped == []
    with manager._run_lock:
        assert manager._stop_cause_for_status() == '「긴급 정지」 버튼'
    manager._release.set()


def test_a_stop_from_before_this_run_or_without_a_run_leaves_no_cause():
    manager, _ = _manager()
    manager._on_stop_marker({'stop_boot': 'boot-a', 'stop_epoch': 1, 'stop_cause': '「정지」 버튼'})   # 이 실행 앞의 정지
    with manager._run_lock:
        assert manager._stop_cause_for_status() == ''
    manager._release.set()
    idle, _ = _manager(alive=False)
    idle._on_stop_marker({'stop_boot': 'boot-a', 'stop_epoch': 5, 'stop_cause': '「정지」 버튼'})
    with idle._run_lock:
        assert idle._stop_cause_for_status() == ''
