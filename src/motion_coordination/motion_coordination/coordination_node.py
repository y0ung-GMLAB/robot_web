"""DDS-only multi-PC group coordination node.

The node exposes only typed high-level group messages to the LAN. Motor commands
continue to use motion_run_manager -> motion_supervisor -> motion_system.

이 PC 안쪽 · 수정 목록 209 · 207 · 재생 관리자 · 감독과는 로컬 도메인 컨텍스트로 직접(`local_link.py`) ·
재생 · 안전 상태를 받고 그룹 예약 · 정지를 바로 보낸다 · 웹(loopback Web Bridge API)은 웹만 아는 일 ·
준비 검사(실행 컨텍스트 · 서보 켜기) · 운영 종료 주차 · 복귀 준비 · 운영 로그 · 화면 칸(운전 모드 · 시간표 칸) ·
웹이 느리거나 죽어도 그룹에서 빠지지 않는다.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Optional

import rclpy
from motion_coordination_interfaces.msg import (
    GroupAlarm,
    GroupCommand,
    GroupEvent,
    GroupHeartbeat,
    GroupTimeSync,
    GroupSystemInfo,
    PcPresence,
)
from dataclasses import replace

from rclpy.executors import ExternalShutdownException
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from .alarm_registry import AlarmRegistry
from .cycle_grid import aligned_start, next_grid_start, snap_period
from .command_dispatcher import CommandDispatcher
from motion_common import motion_segment, net_ready, process_alive
from motion_common.group_config import (
    GroupConfig,
    load_group_config,
    migrate_legacy_group_config,
    save_group_config,
)
from .group_execution import (
    GROUP_PROTOCOL_VERSION,
    PARTICIPANT_LEFT_EVENT,
    GroupExecution,
    LocalBridgeReadiness,
    Member,
    MemberRegistry,
    ScheduledAction,
    StaleLeaseWatch,
    drop_release_command_id,
    is_drop_release,
    is_own_drop_release,
    is_own_join,
    late_refusal_reason,
)
from .participant_rules import (
    SCHEDULE_END_REASON,
    SOLO_BUSY_REASON,
    SPREAD_DROP_MS,
    solo_busy,
    STARTED_BY_SCHEDULE,
    spread_outliers,
    exclusion_reason,
    idle_park_wanted,
    local_start_blocker,
    normalize_started_by,
    self_exclusion_reason,
    start_summary,
)
from .group_peer_display import enrich_peer_row
from .heartbeat_pump import HeartbeatPump
from .local_api import LocalCoordinationApi
from .local_link import LinkUnavailable, LocalLink
from .local_runtime_monitor import LocalRuntimeMonitor
from .safety_stop import SafetyStopController, SafetyStopOutcome
from .stall_watch import StallWatch, default_stall_log_path, stall_watch_enabled
from .systemd_notify import SystemdWatchdog, configured_watchdog_sec
from .timetable_node import TIMETABLE_STOP_COMMAND, TimetableMixin
from .schedule_lead import (
    SCHEDULED_COMMANDS, ScheduleLeadPlanner, command_kind, is_not_accepted_rejection,
)
from motion_common import group_env, group_run_request, stop_fence, topics
from motion_common.repeat_policy import GROUP_LOCKSTEP, normalize_group_sync_mode
from motion_common.run_state import GROUP_CYCLE_FINISHING_PHASE, group_stop_skip_reason
from motion_common.timing import INITIAL_MOVE_FALLBACK_SEC, initial_move_sec
from .trigger_sync import (
    TriggerSyncEstimator,
    coordinator_to_local_ns,
    local_to_coordinator_ns,
)


MAX_LOCAL_BODY_BYTES = 64 * 1024

# 이 PC 상태 · 수정 목록 209
#
# 전에는 재생 · 안전 상태까지 웹(HTTP)에서 50 ms 마다 읽고(시도 0.3 s) 1.5 s 못 받으면 그룹에서 빠졌다(172 ·
# 실물 NY 2026-11-04 · 「웹 서버가 한 번 멈칫한 것만으로 4대가 모두 섰다」) · 그 판정을 버티게 하려고 「회차 끝까지
# 버팀」(188 ④ · 5 s) · 「연동 노드 자체 멈춤이면 한 번 더 물음」(184 B) 을 덧댔다 · 이제 재생 · 안전 상태는 재생
# 관리자 · 감독에서 로컬 DDS 로 직접 받는다 · 웹에는 웹만 아는 칸만 묻는다 · 그 질문은 늦거나 실패해도 아무것도 정하지 않는다.

#: 웹 쪽 칸(운전 모드 · 시작 막힘 · 운영시간 · 시간표 칸 · 「준비 끝」)을 묻는 간격
BRIDGE_FIELDS_INTERVAL_SEC = 0.5
#: 그 질문 한 번을 기다리는 시간 · 늦으면 지난 값을 쓴다 · 빠짐 · 정지 판단에는 쓰지 않는다
BRIDGE_FIELDS_HTTP_TIMEOUT_SEC = 2.0
#: 재생 관리자 상태가 끊겼다고 보는 시간 · **고장 검출기**(시간 짐작이 아니라 죽은 부품 잡기) ·
#: 재생 관리자는 상태가 바뀔 때 바로 · 아니어도 0.5 s 마다 낸다 · 열 번 연속 안 오면 그 프로세스가 죽었거나
#: 실행기가 멈춘 것 · 그때만 이 PC 가 그룹에서 빠진다(복귀 권유는 받는다 · 다시 오면 경계에서 들어온다)
RUNTIME_SILENT_SEC = 5.0
#: 연동 노드 「살아 있음」 간격 · 웹 역감시(`bridge_node.COORDINATION_ALIVE_TIMEOUT_SEC` 2 s)보다 넉넉히 짧게
ALIVE_INTERVAL_SEC = 0.5
#: 재생 관리자 상태 끊김으로 빠진 기록의 코드 · 잠그지 않음
RUNTIME_LOST_CODE = 'GROUP_LOCAL_RUNTIME_LOST'
#: 재생 관리자에 바로 보내는 로컬 명령 · 나머지(준비 · 복귀 준비 · 주차 · 운영 로그)는 웹 길 · 수정 목록 209
_RUNTIME_DIRECT = {
    'group_start_at': 'group_start_at',
    'group_initialize_at': 'group_initialize_at',
    # 시간표 재생 회차 명령 · 「k 회차를 S 에 · 다음 회차 N」 · 세션이 서 있어 재생 파일을 안 고른다 · 수정 목록 206
    'group_cycle_at': 'group_cycle_at',
    'group_join_commit': 'group_join_commit',
    'group_cancel': 'group_cancel',
    'cancel_before_start': 'group_cancel',
}
_STOP_COMMANDS = frozenset({'stop_motion', 'stop_initialize', 'stop_now'})
#: `stop_reason` 칸의 코드 값 · 사람이 읽는 정지 이유가 아니다(회차 후 정지 · 시간표 정지에서 쓴다)
_STOP_REASON_CODES = frozenset({'now', 'after_cycle', SCHEDULE_END_REASON})


def group_stop_cause(coordinator_id: str, reason: Any = '') -> str:
    """참가 PC 로그 「재생 정지 · 그룹 정지 · floating1 · 「정지」 버튼」 · 진행 PC 가 즉시 정지 명령의
    `stop_reason` 에 이유를 싣는다(칸은 원래 있다 · 연동 버전 그대로) · humble 만 · H2"""
    head = f'그룹 정지 · {coordinator_id}' if str(coordinator_id or '').strip() else '그룹 정지'
    text = stop_fence.cause_text(reason)
    if not text or text in _STOP_REASON_CODES:
        return head
    return f'{head} · {text}'

#: 시계 왕복을 재는 통로의 QoS · **최선형이어야 한다** · §6-299
#:
#: 여기만 밖으로 꺼내 둔 이유가 있다 · 이 값이 순서 보장으로 바뀌면 **아무
#: 오류 없이** 옛 버그가 돌아온다 · 탐침 하나가 빠지면 뒤 것이 전부 대기하고,
#: 그 대기시간(Fast DDS 기본 보수 주기 3초)이 그대로 「상대 시계가 1.8초
#: 어긋났다」로 읽힌다 · 그래서 시험이 이 값을 직접 붙잡는다.
#:
#: 사연은 `topics.GROUP_TIME_PROBE`.
TRIGGER_PROBE_QOS = QoSProfile(
    depth=32, reliability=ReliabilityPolicy.BEST_EFFORT,
)

#: 같은 망 PC 알림 · 그룹 참가와 상관없이 늘 보낸다 · 마스터 화면에서 IP 를 보고 탭을 연다
#: 최선형 · 스피커 앱(최선형 구독·발행)과도 맞물린다 · 하나 빠져도 2초 뒤 다음 것
PRESENCE_QOS = QoSProfile(depth=8, reliability=ReliabilityPolicy.BEST_EFFORT)
PRESENCE_INTERVAL_SEC = 2.0
#: 이만큼 소식이 없으면 「끊김」 · 알림 3번
PRESENCE_OFFLINE_SEC = 6.5
#: 이만큼 지나면 표에서 뺀다 · 이름을 바꾼 PC 의 옛 줄이 남지 않게
PRESENCE_FORGET_SEC = 600.0
#: 시각 맞추기 · 불확실성이 크면 설정 측정 수(5)의 이만큼 배까지 더 잰다 · 수정 목록 93
#: Wi-Fi 실측(2026-10-08) · 평균 6 ms · 1 % 가 20 ms 넘음 · 가끔 250 ms · 한두 번 튀어도 더 재면 빠른 왕복이 나온다
SYNC_MAX_ROUNDS = 4


def _stamp_to_float(stamp: Any) -> float:
    return float(stamp.sec) + (float(stamp.nanosec) / 1_000_000_000.0)


def _set_stamp(stamp: Any, value: float) -> None:
    seconds = max(float(value), 0.0)
    stamp.sec = int(seconds)
    stamp.nanosec = int(round((seconds - int(seconds)) * 1_000_000_000.0))
    if stamp.nanosec >= 1_000_000_000:
        stamp.sec += 1
        stamp.nanosec = 0


def _message_uint32(message: Any, field_name: str, default: int = 0) -> int:
    return int(getattr(message, field_name, default) or 0)


def _message_initial_move_time(message: Any) -> float:
    """그룹 명령의 초기 위치 이동 시간 · 옛 명령엔 칸이 없다 · 0 = PC마다 조인트 매핑 값"""
    try:
        value = float(getattr(message, 'initial_move_time_sec', 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0.0 else 0.0


def _message_segment(message: Any) -> tuple[float, float]:
    """그룹 명령의 구간 재생 · 옛 명령엔 칸이 없다 · 틀린 값도 통째로(0/0) · 2026-10-16"""
    try:
        return motion_segment.parse({
            motion_segment.START_KEY: getattr(message, motion_segment.START_KEY, 0.0) or 0.0,
            motion_segment.END_KEY: getattr(message, motion_segment.END_KEY, 0.0) or 0.0,
        })
    except ValueError:
        return 0.0, 0.0


class _LateCommandDropped(Exception):
    """정지된 그룹 실행의 늦게 온 명령 · 버리는 것이 맞다 · 실패가 아니라 사건을 내지 않는다 · 수정 목록 102"""


def _set_optional_message_field(message: Any, field_name: str, value: Any) -> None:
    if hasattr(message, field_name):
        setattr(message, field_name, value)


class MotionCoordinationNode(TimetableMixin, Node):
    def __init__(self, config: Optional[GroupConfig] = None) -> None:
        super().__init__('motion_group_coordinator')
        workspace = Path(os.environ.get('MOTION_WORKSPACE') or Path.cwd()).resolve()
        config_path = Path(
            os.environ.get('MOTION_COORDINATION_CONFIG')
            or workspace / 'config/motion_coordination.yaml'
        ).expanduser()
        self._config = config or load_group_config(config_path)
        self._config_path = config_path
        self._boot_id = f'boot-{uuid.uuid4().hex}'
        # **마지막으로 누른 것을 따른다** · §6-282
        #
        # 전에는 설정만 보고 뜰 때마다 자동으로 참가했다 · 「그룹 나가기」가
        # 메모리에만 남아 서비스가 다시 뜨면 도로 들어갔고, 사람 눈에는
        # 화면에서만 막히는 것처럼 보였다.
        self._joined = bool(self._config.configured and self._config.joined)
        self._sequence = 0
        self._git_branch = ''
        self._git_hash = ''
        self._git_message = ''
        try:
            cwd = os.environ.get('MOTION_WORKSPACE', os.getcwd())
            self._git_branch = subprocess.check_output(['git', 'rev-parse', '--abbrev-ref', 'HEAD'], cwd=cwd).decode('utf-8').strip()
            self._git_hash = subprocess.check_output(['git', 'rev-parse', '--short', 'HEAD'], cwd=cwd).decode('utf-8').strip()
            self._git_message = subprocess.check_output(['git', 'log', '-1', '--format=%s'], cwd=cwd).decode('utf-8').strip()
        except Exception:
            pass
        self._lock = threading.RLock()
        self._trigger_sync_status: Dict[str, Any] = {
            'trigger_sync_state': 'idle',
            'trigger_sync_uncertainty_ms': 0.0,
            'trigger_sync_source': 'dds_relative_monotonic',
        }
        self._local_sync_offset_ns = 0
        self._sync_estimators: Dict[str, TriggerSyncEstimator] = {}
        self._sync_sent_samples: Dict[str, int] = {}
        self._sync_probes: Dict[tuple[str, int], int] = {}
        self._sync_ready: set[str] = set()
        self._sync_next_action = ''
        self._sync_deadline = 0.0
        self._sync_last_probe_at = 0.0
        self._local_status: Dict[str, Any] = {}
        self._last_local_event_key: tuple[Any, ...] = ()
        #: 복귀(`join`)를 받은 벽시계 · 그 전에 끝난 로컬 정지 · 오류는 옛 것이라 내지 않는다 · 끊김 시험 R
        self._rejoin_accepted_wall = 0.0
        self._last_alarm_key: tuple[Any, ...] = ()
        self._alarm_registry = AlarmRegistry()
        self._seen_commands: Dict[str, float] = {}
        self._system_info_cache: Dict[str, GroupSystemInfo] = {}
        self._cancelled_execution_ids: set[str] = set()
        # 풀기(drop release)로만 놓은 실행 · 그 실행의 복귀 권유(`join`)는 받는다 · 수정 목록 181
        self._drop_released_execution_ids: set[str] = set()
        self._coordination_error: Dict[str, Any] = {}
        # 기동 시점의 랜 주소 · `_check_network_drift` 가 견주는 기준점
        self._boot_lan_addresses = net_ready.lan_addresses()
        self._network_stale: Dict[str, Any] = {}
        self._duplicate_pc_boot_id = ''
        self._registry = MemberRegistry(
            warning_timeout_sec=self._config.warning_timeout_sec,
            timeout_sec=self._config.peer_timeout_sec,
        )
        self._execution = GroupExecution(start_lead_sec=self._config.start_lead_sec)
        # 예약 여유 · PC 마다 잰 확인 시간으로 · 보낸 예약 명령 시각 · 수정 목록 130
        self._schedule_lead = ScheduleLeadPlanner()
        self._schedule_sent: Dict[str, tuple] = {}
        # 로컬 웹 「준비 끝」 · 기동 · 다시 시작을 시간(전 90 s · 120 s) 대신 웹이 알린 것으로 · 수정 목록 202
        self._bridge_readiness = LocalBridgeReadiness(time.monotonic())
        # 끝난 실행 감시 · 마지막 시작 실패 · 수정 목록 123·124
        self._stale_lease = StaleLeaseWatch()
        self._last_start_failure: Dict[str, Any] = {}
        # 재생 관리자 상태가 끊겨 이 PC 가 빠진 기록 · 잠그지 않음 · 다시 받으면 지움 · 수정 목록 209
        self._runtime_loss: Dict[str, Any] = {}
        # One object owns both execution state and its transient command lease.
        self._safety_stop = SafetyStopController()
        local_web_port = int(os.environ.get('MOTION_WEB_BRIDGE_PORT') or 8000)
        self._local_web_base_url = f'http://127.0.0.1:{local_web_port}'
        # 재생 관리자 · 감독과 로컬 DDS 로 직접 · 상태 · 그룹 예약 · 정지 · 살아 있음 · 수정 목록 209 · 207
        # 실행 번호 → 준비 검사가 통과한 재생 파일 · 실행 설정(초기 위치 예약을 바로 보낼 때)
        self._run_requests: Dict[str, Dict[str, Any]] = {}
        self._local_link = self._open_local_link(config_path)
        # 웹 쪽 칸만 · 0.5 s 마다 · 늦거나 실패해도 그룹에서 빠지지 않는다 · 수정 목록 209
        self._local_runtime_monitor = LocalRuntimeMonitor(
            self._fetch_bridge_fields,
            active_interval_sec=BRIDGE_FIELDS_INTERVAL_SEC,
            idle_interval_sec=BRIDGE_FIELDS_INTERVAL_SEC,
        )
        self._local_runtime_monitor.start()
        # 제 PID · 웹 역감시가 「연동 노드 죽음」 과 「잠깐 멈춤」 을 가른다 · 끊김 시험 R
        process_alive.write_pid_file(process_alive.coordination_pid_path(workspace))
        # 노드가 통째로 멈추면 그때 스택을 파일로 · 끊김 시험 B · 끄기 MOTION_COORDINATION_STALL_WATCH=0
        self._stall_watch = None
        if stall_watch_enabled():
            stall_watch = StallWatch(default_stall_log_path(), self.get_logger().warn)
            if stall_watch.start():
                self._stall_watch = stall_watch
        self._command_dispatcher = CommandDispatcher(self._process_group_command)
        self._command_dispatcher.start()
        # 진행 PC 자신의 그룹 예약 · DDS 로 제게 돌아온 명령 · HTTP 대신 이 프로세스 안에서 · 수정 목록 207
        self._own_reservations = CommandDispatcher(
            self._reserve_own_now, name='motion-coordination-own-reservation',
        )
        self._own_reservations.start()

        reliable = QoSProfile(depth=32, reliability=ReliabilityPolicy.RELIABLE)
        probe_qos = TRIGGER_PROBE_QOS
        heartbeat_qos = QoSProfile(
            depth=8,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        alarm_qos = QoSProfile(
            depth=16,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        system_info_qos = QoSProfile(
            depth=16,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        self._heartbeat_pub = self.create_publisher(
            GroupHeartbeat, topics.GROUP_HEARTBEAT, heartbeat_qos
        )
        self._system_info_pub = self.create_publisher(
            GroupSystemInfo, topics.GROUP_SYSTEM_INFO, system_info_qos
        )
        self._command_pub = self.create_publisher(
            GroupCommand, topics.GROUP_COMMAND, reliable
        )
        self._event_pub = self.create_publisher(
            GroupEvent, topics.GROUP_EVENT, reliable
        )
        self._alarm_pub = self.create_publisher(
            GroupAlarm, topics.GROUP_ALARM, alarm_qos
        )
        self._time_sync_pub = self.create_publisher(
            GroupTimeSync, topics.GROUP_TIME_SYNC, reliable
        )
        self._time_probe_pub = self.create_publisher(
            GroupTimeSync, topics.GROUP_TIME_PROBE, probe_qos
        )
        self._heartbeat_sub = self.create_subscription(
            GroupHeartbeat, topics.GROUP_HEARTBEAT, self._heartbeat_callback, heartbeat_qos
        )
        self._system_info_sub = self.create_subscription(
            GroupSystemInfo, topics.GROUP_SYSTEM_INFO, self._system_info_callback, system_info_qos
        )
        self._command_sub = self.create_subscription(
            GroupCommand, topics.GROUP_COMMAND, self._command_callback, reliable
        )
        self._event_sub = self.create_subscription(
            GroupEvent, topics.GROUP_EVENT, self._event_callback, reliable
        )
        self._alarm_sub = self.create_subscription(
            GroupAlarm, topics.GROUP_ALARM, self._alarm_callback, alarm_qos
        )
        self._time_sync_sub = self.create_subscription(
            GroupTimeSync, topics.GROUP_TIME_SYNC,
            self._time_sync_callback, reliable,
        )
        self._time_probe_sub = self.create_subscription(
            GroupTimeSync, topics.GROUP_TIME_PROBE,
            self._time_sync_callback, probe_qos,
        )
        # 시간표 재생 · 그룹 설정 묶음 · 이 PC 시간표 구동 · 수정 목록 186
        self._init_timetable(workspace)
        # 같은 망 PC 표 · 그룹과 상관없이 · 핵심 요구 4
        self._presence: Dict[tuple, Dict[str, Any]] = {}
        self._presence_lock = threading.Lock()
        self._presence_pub = self.create_publisher(
            PcPresence, topics.GROUP_PRESENCE, PRESENCE_QOS
        )
        self._presence_sub = self.create_subscription(
            PcPresence, topics.GROUP_PRESENCE, self._presence_callback, PRESENCE_QOS
        )

        local_port = int(os.environ.get('MOTION_COORDINATION_LOCAL_PORT') or 8011)
        self._local_api = LocalCoordinationApi(
            self.snapshot, self._handle_local_request, port=local_port,
        )
        self._local_api.start()
        # 하트비트는 실행기와 따로 · 실행기가 로컬 웹 호출(최대 4 s)에 막혀도 굶지 않게 · 끊김 시험 N
        self._heartbeat_pump = HeartbeatPump(
            self._config.heartbeat_sec, self._heartbeat_tick, self.get_logger().warn,
        )
        self._heartbeat_pump.start()
        self._state_timer = self.create_timer(0.1, self._state_tick)
        self._presence_timer = self.create_timer(PRESENCE_INTERVAL_SEC, self._publish_presence)
        # 「준비 끝」(READY=1) + systemd 감시 · 실행기가 멈추면 다시 띄운다 · 알림은 `_state_tick` · 끊김 시험 G ·
        # 유닛 Type=notify · 감시는 이 순간부터(전에는 실행 스크립트를 띄운 순간부터 90 s 짐작) · 수정 목록 202
        self._systemd_watchdog = SystemdWatchdog()
        if self._systemd_watchdog.start():
            self.get_logger().info(
                f'systemd 준비 끝 알림 · 감시 켬 · {configured_watchdog_sec():.0f} s 넘게 실행기가 멈추면 서비스 다시 시작'
            )
        elif self._systemd_watchdog.ready_sent:
            self.get_logger().warn('systemd 준비 끝 알림 · 감시 끔(MOTION_COORDINATION_WATCHDOG_SEC=0)')
        self.get_logger().info(
            'DDS group coordination initialized · '
            f'pc={self._config.pc_id} · group={self._config.group_id or "none"} · '
            f'domain={self._config.dds_domain_id} · joined={str(self._joined).lower()}'
        )
        self._publish_system_info()

    def _publish_system_info(self) -> None:
        message = GroupSystemInfo()
        message.pc_id = self._config.pc_id
        message.git_branch = self._git_branch
        message.git_hash = self._git_hash
        message.git_message = self._git_message
        self._system_info_pub.publish(message)

    def _system_info_callback(self, message: GroupSystemInfo) -> None:
        if message.pc_id == self._config.pc_id:
            return
        self._system_info_cache[message.pc_id] = message
        member = self._registry.member(message.pc_id)
        if member:
            member.git_branch = message.git_branch
            member.git_hash = message.git_hash
            member.git_message = message.git_message

    def _heartbeat_tick(self) -> None:
        self._check_network_drift()
        if self._config.configured and self._joined:
            self._publish_heartbeat(joined=True)

    def _check_network_drift(self) -> None:
        """기동 뒤에 랜 주소가 바뀌었는가 · §6-96

        DDS 는 참가자를 만드는 그 순간의 랜카드만 보고 자기 주소를 정한다 ·
        그래서 기동할 때와 지금의 주소가 다르면 이 노드는 **지금 없는 주소로
        자기를 광고하고 있다** · 다른 PC 는 영영 못 찾는다.

        이걸 말해 주지 않으면 아무도 원인을 모른다 · 상대 화면에도 내 화면에도
        그냥 「통신 단절」로만 보이고, 설정도 네트워크도 멀쩡해 보인다.

        고쳐 주지는 않는다 · 되살리는 길은 재시작뿐인데 모터가 도는 중일 수
        있다 · 무엇을 언제 멈출지는 사람이 정한다.
        """
        current = net_ready.lan_addresses()
        with self._lock:
            if current == self._boot_lan_addresses:
                if not self._network_stale:
                    return
                # 주소가 제자리로 돌아왔다 · 광고한 주소가 다시 맞는다
                self._network_stale = {}
                self.get_logger().info('랜 주소가 기동 시점과 같아졌습니다')
                return
            if self._network_stale.get('now') == list(current):
                return  # 같은 말을 심장박동마다 되풀이하지 않는다
            if self._boot_lan_addresses:
                reason = '기동 후 랜 주소 변경 감지'
            else:
                reason = '서비스 기동 후 랜 연결 활성화'
            message = (
                f'{reason} (기동 시 '
                f'{", ".join(self._boot_lan_addresses) or "없음"}, 현재 '
                f'{", ".join(current) or "없음"}). 연동 서비스를 '
                '재시작해야 다른 PC가 표시됩니다'
            )
            self._network_stale = {
                'active': True,
                'reason': reason,
                'message': message,
                'boot': list(self._boot_lan_addresses),
                'now': list(current),
            }
        self.get_logger().warn(message)

    def _publish_heartbeat(self, *, joined: bool) -> None:
        message = GroupHeartbeat()
        message.group_id = self._config.group_id
        message.pc_id = self._config.pc_id
        message.boot_id = self._boot_id
        message.display_name = self._config.display_name
        message.sequence = self._next_sequence()
        _set_stamp(message.sent_at, time.time())
        message.joined = bool(joined)
        message.is_master = bool(self._config.is_master)
        with self._lock:
            message.execution_active = bool(self._execution.execution_id)
            message.execution_id = self._execution.execution_id
            message.cycle_number = int(self._execution.cycle_number)
            message.state = self._local_group_state()
            message.trigger_sync_state = str(
                self._trigger_sync_status.get('trigger_sync_state') or 'idle'
            )
            message.trigger_sync_uncertainty_ms = float(
                self._trigger_sync_status.get(
                    'trigger_sync_uncertainty_ms'
                ) or 0.0
            )
            message.servo_alarm_grade = self._local_alarm_grade()
            local_status = self._local_status.get('motion_run_status')
            local_status = local_status if isinstance(local_status, Mapping) else {}
            progress = local_status.get('progress')
            progress = progress if isinstance(progress, Mapping) else {}
            message.motion_phase = str(local_status.get('phase') or '')
            message.display_step = str(local_status.get('display_step') or '')
            message.motion_elapsed_sec = float(progress.get('elapsed_sec') or 0.0)
            message.motion_duration_sec = float(progress.get('duration_sec') or 0.0)
            message.motion_progress_ratio = float(progress.get('ratio') or 0.0)
            message.current_cycle = int(
                self._resolve_motion_cycle(local_status)
            )
            # 운전 모드 · 웹 주소 · 약속 번호 · 마스터 표와 시작 판정이 본다 · 수정 목록 30-6·30-7
            _set_optional_message_field(
                message, 'operation_mode',
                str(self._local_status.get('operation_mode') or ''),
            )
            _set_optional_message_field(message, 'web_url', self._web_url())
            _set_optional_message_field(
                message, 'protocol_version', GROUP_PROTOCOL_VERSION,
            )
            # 지금 그룹을 시작 못 하는 이유 · 마스터가 선택 때 미리 뺀다 · 수정 목록 136 ⑤
            _set_optional_message_field(
                message, 'start_blocker', local_start_blocker(self._local_status),
            )
        # 시간표 재생 · 가진 설정 버전 · 필요 시간(자동 회차 간격) · 제 시간표 상태 · 수정 목록 186
        timetable_version, timetable_report = self._timetable_heartbeat()
        _set_optional_message_field(message, 'timetable_version', timetable_version)
        _set_optional_message_field(message, 'timetable_report', timetable_report)
        self._heartbeat_pub.publish(message)

    def _web_url(self) -> str:
        addresses = tuple(getattr(self, '_boot_lan_addresses', ()) or ())
        return f'http://{addresses[0]}:8000' if addresses else ''

    def _lan_address(self) -> str:
        addresses = tuple(getattr(self, '_boot_lan_addresses', ()) or ())
        return str(addresses[0]) if addresses else ''

    def _publish_presence(self) -> None:
        """같은 망 PC 알림 · 연동을 안 써도 · 나가 있어도 보낸다 · 핵심 요구 4"""
        message = PcPresence()
        message.pc_id = self._config.pc_id
        message.display_name = self._config.display_name
        message.role = 'robot'
        message.address = self._lan_address()
        message.web_url = self._web_url()
        message.group_id = self._config.group_id if self._config.configured else ''
        message.joined = bool(self._joined)
        message.is_master = bool(self._config.is_master)
        message.boot_id = self._boot_id
        message.git_hash = str(self._git_hash or '')
        message.protocol_version = GROUP_PROTOCOL_VERSION
        _set_stamp(message.sent_at, time.time())
        self._presence_pub.publish(message)

    def _presence_callback(self, message: PcPresence) -> None:
        if message.pc_id == self._config.pc_id and message.boot_id == self._boot_id:
            return
        row = {
            'pc_id': str(message.pc_id),
            'display_name': str(message.display_name or message.pc_id),
            'role': str(message.role or 'robot'),
            'address': str(message.address),
            'web_url': str(message.web_url),
            'group_id': str(message.group_id),
            'joined': bool(message.joined),
            'is_master': bool(message.is_master),
            'git_hash': str(message.git_hash),
            'protocol_version': _message_uint32(message, 'protocol_version'),
            'received_monotonic': time.monotonic(),
        }
        # 같은 이름의 PC 가 둘이면(설정 실수) 두 줄로 보인다 · 주소로 가른다
        key = (row['role'], row['pc_id'], row['address'])
        if getattr(self, '_presence', None) is None:
            self._presence, self._presence_lock = {}, threading.Lock()
        with self._presence_lock:
            self._presence[key] = row

    def _network_pcs(self) -> list:
        """같은 망 PC 표 · 이 PC 가 맨 위 · 로봇 다음 스피커 · 이름순"""
        now = time.monotonic()
        presence = getattr(self, '_presence', None)
        if presence is None:
            self._presence, self._presence_lock = {}, threading.Lock()
        with self._presence_lock:
            for key in [k for k, row in self._presence.items()
                        if now - row['received_monotonic'] > PRESENCE_FORGET_SEC]:
                del self._presence[key]
            others = [dict(row) for row in self._presence.values()]
        my_group = self._config.group_id if self._config.configured else ''
        rows = [{
            'pc_id': self._config.pc_id,
            'display_name': self._config.display_name,
            'role': 'robot',
            'address': self._lan_address(),
            'web_url': self._web_url(),
            'group_id': my_group,
            'joined': bool(self._joined),
            'is_master': bool(self._config.is_master),
            'git_hash': str(self._git_hash or ''),
            'protocol_version': GROUP_PROTOCOL_VERSION,
            'is_local': True,
            'online': True,
            'age_sec': 0.0,
        }]
        for row in sorted(others, key=lambda r: (r['role'] != 'robot', r['display_name'], r['address'])):
            age = now - row.pop('received_monotonic')
            row.update({
                'is_local': False,
                'online': age <= PRESENCE_OFFLINE_SEC,
                'age_sec': round(age, 1),
            })
            rows.append(row)
        for row in rows:
            row['same_group'] = bool(my_group) and row['group_id'] == my_group
            row['version_differs'] = bool(
                row['git_hash'] and rows[0]['git_hash'] and row['git_hash'] != rows[0]['git_hash']
            )
            row['protocol_mismatch'] = (
                row['role'] == 'robot' and row['protocol_version'] != GROUP_PROTOCOL_VERSION
            )
        return rows

    def _state_tick(self) -> None:
        watchdog = getattr(self, '_systemd_watchdog', None)
        if watchdog is not None:
            watchdog.ping()
        # 웹 역감시가 듣는 「살아 있음」 · 실행기 틱에서 · 실행기가 멈추면 끊긴다 · 수정 목록 209
        self._publish_alive()
        # 재생 상태는 재생 관리자가 바뀔 때 바로 내준다(로컬 연결) · 전에는 재생 중 50 ms 로 웹을 물었다(38 · 188 ⑥)
        self._consume_local_runtime_status()
        self._emit_local_runtime_event()
        self._announce_solo_motion()
        self._enforce_execution_membership()
        self._drive_autonomous_cycle()
        self._drive_aligned_start()
        # 시간표 재생 · 이 PC 시간표 구동 · 마스터면 설정 유지 · 수정 목록 186
        self._drive_timetable()
        self._enforce_schedule_ack_deadline()
        self._enforce_motion_start_report_deadline()
        self._drive_trigger_sync()
        self._manage_rejoiners()
        self._drive_merge_hold()
        self._enforce_join_wait()
        self._enforce_barrier_wait()
        self._reap_stale_execution()
        self._prune_seen_commands()
        self._check_multiple_masters()
        self._auto_recover_group_errors()

    def _auto_recover_group_errors(self) -> None:
        if not self._joined:
            return
        with self._lock:
            if not self._coordination_error.get('active'):
                return
            code = self._coordination_error.get('code')
            if code not in {
                'GROUP_PARTICIPANT_DISCONNECTED',
                'GROUP_SCHEDULE_ACK_TIMEOUT',
                'GROUP_MOTION_START_REPORT_TIMEOUT'
            }:
                return
        
        required_peers = (
            tuple(self._config.required_peers)
            or tuple(self._coordination_error.get('participants') or ())
        )
        if not required_peers:
            return
            
        now = time.monotonic()
        for pc_id in required_peers:
            if pc_id == self._config.pc_id:
                if self._local_alarm_grade() > 0:
                    return
                continue
            if self._registry.status(pc_id, now=now) != 'online':
                return
            member = self._registry.member(pc_id)
            if not member or not member.joined or member.alarm_grade > 0:
                return
                
        # All required peers are back and healthy! Auto-clear the error.
        self.get_logger().info(f'통신 단절 복구 감지: {code} 자동 해제 및 복구 진행')
        self._acknowledge_coordination_error()

    def _heartbeat_callback(self, message: GroupHeartbeat) -> None:
        if message.group_id != self._config.group_id:
            return
        if message.pc_id == self._config.pc_id:
            if message.boot_id and message.boot_id != self._boot_id:
                self._handle_duplicate_pc_id(message.boot_id)
            return
        if self._registry.is_outdated_boot_id(message.pc_id, message.boot_id):
            return
        previous = self._registry.member(message.pc_id)
        restarted = bool(previous and previous.boot_id != message.boot_id)
        info = self._system_info_cache.get(message.pc_id)
        self._registry.update(Member(
            pc_id=message.pc_id,
            boot_id=message.boot_id,
            joined=bool(message.joined),
            is_master=bool(message.is_master),
            git_branch=str(info.git_branch) if info else '',
            git_hash=str(info.git_hash) if info else '',
            git_message=str(info.git_message) if info else '',
            state=message.state,
            trigger_sync_state=message.trigger_sync_state,
            trigger_sync_uncertainty_ms=float(
                message.trigger_sync_uncertainty_ms
            ),
            alarm_grade=int(message.servo_alarm_grade),
            received_monotonic=time.monotonic(),
            sequence=int(message.sequence),
            display_name=str(message.display_name),
            motion_phase=str(message.motion_phase),
            motion_elapsed_sec=float(message.motion_elapsed_sec),
            motion_duration_sec=float(message.motion_duration_sec),
            motion_progress_ratio=float(message.motion_progress_ratio),
            current_cycle=int(message.current_cycle),
            display_step=str(message.display_step),
            # 옛 PC 는 칸이 없다 · 빈 값 · 약속 번호 0
            operation_mode=str(getattr(message, 'operation_mode', '') or ''),
            web_url=str(getattr(message, 'web_url', '') or ''),
            protocol_version=_message_uint32(message, 'protocol_version'),
            start_blocker=str(getattr(message, 'start_blocker', '') or ''),
            # 그 PC 가 쥔 실행 · 「연락 끊김」 PC 를 세우지 않고 다시 합칠지 본다 · 수정 목록 183
            execution_id=str(message.execution_id or ''),
        ))
        pending_alarm = self._alarm_registry.member_boot_changed(
            message.pc_id, message.boot_id,
            previous.boot_id if restarted and previous is not None else '',
        )
        if pending_alarm is not None:
            self._alarm_callback(pending_alarm)
        if message.execution_id:
            self._resend_stop_if_still_held(message.pc_id, str(message.execution_id))
        # 시간표 재생 · 그 PC 상태 · 시계 차이 · 수정 목록 186
        self._note_timetable_heartbeat(message)
        if restarted and message.pc_id in self._execution.participants:
            # 다시 뜬 PC 는 실행을 잃었다 · 그 PC 만 뺀다(진행 PC 가) · 정상이 되면 회차 경계에서 다시 ·
            # 전에는 모든 PC 가 그룹 전체를 세우고 잠갔다 · 수정 목록 178
            threading.Thread(
                target=self._drop_member_only,
                args=({message.pc_id: '프로그램 재시작'},),
                daemon=True,
            ).start()

    def _handle_duplicate_pc_id(self, conflicting_boot_id: str) -> None:
        with self._lock:
            self._duplicate_pc_boot_id = conflicting_boot_id
            current = self._coordination_error
            if (
                current.get('active')
                and current.get('code') == 'DUPLICATE_PC_ID'
                and current.get('conflicting_boot_id') == conflicting_boot_id
            ):
                return
            execution_id = self._execution.execution_id
        if execution_id:
            # 이 PC(같은 ID 를 쓰는 쪽)만 그룹에서 빠진다 · 나머지 PC 의 재생은 세우지 않는다 · 끊김 시험 M ·
            # 전에는 그룹 전체를 세우고 GROUP_PARTICIPANT_FAILURE 로 잠갔다(자동 해제 없음)
            self._drop_member_only({self._config.pc_id: f'중복 PC ID 감지: {self._config.pc_id}'})
        self._publish_coordination_error(
            code='DUPLICATE_PC_ID',
            message=(
                f'같은 PC ID를 사용하는 다른 연동 프로세스가 있습니다: '
                f'{self._config.pc_id}'
            ),
            execution_id=execution_id,
        )

    def _check_multiple_masters(self) -> None:
        if not self._config.is_master:
            return
        masters = self._other_live_masters()
        with self._lock:
            current = self._coordination_error
            shown = bool(current.get('active') and current.get('code') == 'MULTIPLE_MASTERS')
            execution_id = self._execution.execution_id
        if not masters:
            if shown and current.get('pc_id', self._config.pc_id) == self._config.pc_id:
                # 다른 마스터가 사라졌다 · 표시를 스스로 지운다 · 끊김 시험 M
                self.get_logger().info('다중 마스터 해소 · 표시 지움')
                self._acknowledge_coordination_error()
            return
        if shown:
            return
        # 재생은 세우지 않는다 · 표시만 · 진행은 번호가 낮은 마스터(`_accept_execution_claim` 의 정함과 같다) ·
        # 높은 쪽은 새 그룹을 시작하지 않는다(`_multiple_master_block`) · 전에는 그룹 전체를 세우고 잠갔다 · 끊김 시험 M
        self._publish_coordination_error(
            code='MULTIPLE_MASTERS',
            message=(
                f'그룹 내에 마스터 역할을 가진 PC가 여러 대 있습니다: '
                f'{self._config.pc_id}, {", ".join(masters)}'
            ),
            execution_id=execution_id,
        )

    def _other_live_masters(self) -> list:
        return [
            pc_id for pc_id in self._registry.live_joined()
            if pc_id != self._config.pc_id
            and self._registry.member(pc_id) and self._registry.member(pc_id).is_master
        ]

    #: 그룹 시작을 막지 않는 그룹 오류 · 표시만 · 그 PC 문제는 그 PC 가 빠져 해결한다 · 수정 목록 30 · 끊김 시험 M
    _NON_BLOCKING_GROUP_ERRORS = frozenset({
        'GROUP_PARTICIPANT_DISCONNECTED', 'DUPLICATE_PC_ID', 'MULTIPLE_MASTERS',
    })

    def _multiple_master_block(self) -> str:
        """마스터가 여럿이면 번호가 낮은 쪽만 시작한다 · 이 PC 가 시작하면 안 되는 이유 · 끊김 시험 M"""
        lower = sorted(pc_id for pc_id in self._other_live_masters() if pc_id < self._config.pc_id)
        if not lower:
            return ''
        return f'마스터가 2대 이상입니다. 번호가 낮은 {lower[0]}가 진행합니다. 현재 PC의 마스터 설정을 확인하세요'

    def _time_sync_callback(self, message: GroupTimeSync) -> None:
        """시계 맞추기 한 통 · **통로가 둘이다** · §6-299

            probe · response      `GROUP_TIME_PROBE`   최선형
            result · result_ack   `GROUP_TIME_SYNC`    순서 보장

        앞의 둘은 **왕복을 재는 것**이라 유실이 값에 섞이면 안 된다 · 빠지면
        그 표본만 없는 것이고, 남은 탐침을 더 쏘면 그만이다.

        뒤의 둘은 **정해진 값을 알리는 것**이라 반드시 도착해야 한다 ·
        result_ack 를 놓치면 그 PC 는 영영 준비되지 않은 채로 남는다.
        """
        if (
            message.group_id != self._config.group_id
            or not self._joined
            or message.execution_id != self._execution.execution_id
            or message.coordinator_id != self._execution.coordinator_id
        ):
            return
        kind = str(message.kind)
        if kind == 'probe':
            if message.target_pc_id != self._config.pc_id:
                return
            response = GroupTimeSync()
            response.group_id = message.group_id
            response.execution_id = message.execution_id
            response.coordinator_id = message.coordinator_id
            response.target_pc_id = self._config.pc_id
            response.responder_pc_id = self._config.pc_id
            response.kind = 'response'
            response.sample_number = int(message.sample_number)
            response.t1_monotonic_ns = int(message.t1_monotonic_ns)
            response.t2_monotonic_ns = time.monotonic_ns()
            response.t3_monotonic_ns = time.monotonic_ns()
            self._time_probe_pub.publish(response)
            return
        if kind == 'response':
            if message.coordinator_id != self._config.pc_id:
                return
            pc_id = str(message.responder_pc_id)
            with self._lock:
                estimator = self._sync_estimators.get(pc_id)
                if estimator is None or pc_id in self._sync_ready:
                    return
                probe_key = (pc_id, int(message.sample_number))
                expected_t1 = self._sync_probes.pop(probe_key, None)
                if expected_t1 != int(message.t1_monotonic_ns):
                    return
                accepted = estimator.add_exchange(
                    t1_ns=int(message.t1_monotonic_ns),
                    t2_ns=int(message.t2_monotonic_ns),
                    t3_ns=int(message.t3_monotonic_ns),
                    t4_ns=time.monotonic_ns(),
                )
                wanted = self._sync_wanted_samples(pc_id)
                if not accepted or estimator.sample_count < wanted:
                    return
                estimate = estimator.estimate()
                if (
                    estimate.uncertainty_ms
                    > self._config.max_trigger_sync_uncertainty_ms
                ):
                    # Wi-Fi 가 잠깐 튀었을 수 있다 · 바로 멈추지 말고 더 잰다(가장 빠른 왕복들로 다시) ·
                    # 한도까지 재도 크면 그때 멈춘다 · 기준(20 ms)은 그대로 · 수정 목록 93 (2026-10-09 사용자)
                    if estimator.sample_count < self._config.trigger_sync_samples * SYNC_MAX_ROUNDS:
                        self._sync_wanted[pc_id] = wanted + self._config.trigger_sync_samples
                        self.get_logger().warn(
                            f'{pc_id} DDS 트리거 동기화 불확실성 {estimate.uncertainty_ms:.3f}ms · '
                            f'{estimator.sample_count}번 잼 · 더 잽니다'
                        )
                        return
                    self._fail_trigger_sync(
                        f'{pc_id} DDS 트리거 동기화 불확실성 '
                        f'{estimate.uncertainty_ms:.3f}ms ({estimator.sample_count}번 잼)',
                        failed=(pc_id,),
                    )
                    return
                result = GroupTimeSync()
                result.group_id = self._config.group_id
                result.execution_id = self._execution.execution_id
                result.coordinator_id = self._config.pc_id
                result.target_pc_id = pc_id
                result.responder_pc_id = pc_id
                result.kind = 'result'
                result.sample_number = int(estimator.sample_count)
                result.offset_ns = int(estimate.offset_ns)
                result.uncertainty_ns = int(estimate.uncertainty_ns)
                self._time_sync_pub.publish(result)
            return
        if kind == 'result':
            if message.target_pc_id != self._config.pc_id:
                return
            uncertainty_ms = int(message.uncertainty_ns) / 1_000_000.0
            if uncertainty_ms > self._config.max_trigger_sync_uncertainty_ms:
                return
            with self._lock:
                self._local_sync_offset_ns = int(message.offset_ns)
                self._trigger_sync_status = {
                    'trigger_sync_state': 'ready',
                    'trigger_sync_uncertainty_ms': round(uncertainty_ms, 6),
                    'trigger_sync_source': 'dds_relative_monotonic',
                    'coordinator_id': message.coordinator_id,
                }
            acknowledgement = GroupTimeSync()
            acknowledgement.group_id = message.group_id
            acknowledgement.execution_id = message.execution_id
            acknowledgement.coordinator_id = message.coordinator_id
            acknowledgement.target_pc_id = self._config.pc_id
            acknowledgement.responder_pc_id = self._config.pc_id
            acknowledgement.kind = 'result_ack'
            acknowledgement.sample_number = int(message.sample_number)
            acknowledgement.offset_ns = int(message.offset_ns)
            acknowledgement.uncertainty_ns = int(message.uncertainty_ns)
            self._time_sync_pub.publish(acknowledgement)
            return
        if kind == 'result_ack' and message.coordinator_id == self._config.pc_id:
            with self._lock:
                pc_id = str(message.responder_pc_id)
                if pc_id not in self._sync_estimators:
                    return
                self._sync_ready.add(pc_id)
                self._complete_trigger_sync_if_ready()

    def _begin_trigger_sync(self, next_action: str) -> None:
        if next_action not in {'initialize', 'cycle_initialize', 'start'}:
            raise ValueError('DDS 트리거 동기화 후속 동작이 올바르지 않습니다')
        with self._lock:
            if self._execution.coordinator_id != self._config.pc_id:
                raise ValueError('임시 진행 PC만 트리거 동기화를 시작할 수 있습니다')
            remote = [
                pc_id for pc_id in self._execution.participants
                if pc_id != self._config.pc_id
            ]
            self._sync_estimators = {
                pc_id: TriggerSyncEstimator() for pc_id in remote
            }
            self._sync_sent_samples = {pc_id: 0 for pc_id in remote}
            self._sync_wanted = {}
            self._sync_probes = {}
            self._sync_ready = {self._config.pc_id}
            self._sync_next_action = next_action
            self._sync_deadline = time.monotonic() + self._config.prepare_timeout_sec
            self._sync_last_probe_at = 0.0
            self._local_sync_offset_ns = 0
            self._trigger_sync_status = {
                'trigger_sync_state': 'syncing' if remote else 'ready',
                'trigger_sync_uncertainty_ms': 0.0,
                'trigger_sync_source': 'dds_relative_monotonic',
                'coordinator_id': self._config.pc_id,
            }
            self._complete_trigger_sync_if_ready()

    def _drive_trigger_sync(self) -> None:
        with self._lock:
            if (
                not self._sync_next_action
                or self._execution.coordinator_id != self._config.pc_id
            ):
                return
            now = time.monotonic()
            if now >= self._sync_deadline:
                missing = sorted(set(self._execution.participants) - self._sync_ready)
                self._fail_trigger_sync(
                    f'DDS 트리거 동기화 제한시간 초과: {", ".join(missing)}',
                    failed=missing,
                )
                return
            if now - self._sync_last_probe_at < 0.05:
                return
            self._sync_last_probe_at = now
            for pc_id, estimator in self._sync_estimators.items():
                if pc_id in self._sync_ready:
                    continue
                sent = self._sync_sent_samples.get(pc_id, 0)
                wanted = self._sync_wanted_samples(pc_id)
                if estimator.sample_count >= wanted:
                    continue
                if sent >= wanted * 3:
                    continue
                probe = GroupTimeSync()
                probe.group_id = self._config.group_id
                probe.execution_id = self._execution.execution_id
                probe.coordinator_id = self._config.pc_id
                probe.target_pc_id = pc_id
                probe.kind = 'probe'
                probe.sample_number = sent + 1
                probe.t1_monotonic_ns = time.monotonic_ns()
                self._sync_sent_samples[pc_id] = sent + 1
                self._sync_probes[(pc_id, sent + 1)] = int(
                    probe.t1_monotonic_ns
                )
                self._time_probe_pub.publish(probe)

    def _sync_wanted_samples(self, pc_id: str) -> int:
        """이 PC 에서 모을 측정 수 · 처음엔 설정값(5) · 불확실성이 크면 늘어난다(93)"""
        wanted = getattr(self, '_sync_wanted', None) or {}
        return int(wanted.get(pc_id) or self._config.trigger_sync_samples)

    def _complete_trigger_sync_if_ready(self) -> None:
        if not self._sync_next_action:
            return
        # 「모두 맞췄나」 · 진행 PC 가 참가 목록 밖이면(바빠서 빠짐) 진부분집합 비교가 틀린다 · 수정 목록 136
        if not self._sync_ready >= set(self._execution.participants):
            return
        next_action = self._sync_next_action
        self._sync_next_action = ''
        self._sync_deadline = 0.0
        self._trigger_sync_status.update({'trigger_sync_state': 'ready'})
        # 여유는 잰 확인 시간으로(망 왕복 + 각 PC 연동 노드 → 재생 관리자) · 수정 목록 130 · 회차 초기화는 따로 잰다(153 ①) ·
        # 진행 PC 자신의 예약은 이 프로세스 안에서 바로(207) · 회차 초기화 바닥(153)은 없앴다 · 재시작 뒤 잰 값이 없으면
        # 방금 잰 다른 예약 값(`schedule_lead.SAMPLE_FALLBACK`) · 바닥은 둘 남김 · 초기 위치 3 s · 1회차 시작 3 s(잰 값이 없을
        # 때의 기본값 · 사용자 결정 179 · `schedule_lead.FIRST_START_LEAD_MIN_SEC`)
        if next_action in {'initialize', 'cycle_initialize'}:
            kind = next_action
        elif self._execution.state == 'armed':
            kind = 'first_start'
        else:
            kind = 'schedule'
        lead = self._schedule_lead_sec(kind)
        if next_action == 'initialize':
            action = self._execution.initialize_action(now=time.monotonic(), lead_sec=lead)
        elif next_action == 'cycle_initialize':
            action = self._execution.cycle_initialize_action(now=time.monotonic(), lead_sec=lead)
        else:
            action = self._align_start_to_grid(
                self._execution.start_action(now=time.monotonic(), lead_sec=lead)
            )
        self._publish_action(action)

    def _align_start_to_grid(self, action: ScheduledAction) -> ScheduledAction:
        """회차 맞춤 연속 재생 · 2회차부터 시작을 눈금(앞 시작 + 주기)에 놓는다 · 수정 목록 178

        참가 PC 가 진행 PC 를 잃어도 같은 눈금으로 스스로 이어 갈 수 있게(`_drive_autonomous_cycle`) ·
        주기는 10 s 단위 올림 · 줄이지 않는다 · 1회차와 그 밖의 실행(한 번 · 각자)은 그대로.
        """
        grid = getattr(self, '_start_grid', None)
        if grid is None or grid.get('execution_id') != action.execution_id:
            grid = self._start_grid = {'execution_id': action.execution_id}
        last = grid.get('last_start')
        if (
            action.cycle_number <= 1
            or last is None
            or self._execution.sync_mode != GROUP_LOCKSTEP
            or self._execution.run_mode != 'continuous'
        ):
            grid.update(last_start=float(action.scheduled_at), cycle=int(action.cycle_number))
            return action
        start, period = aligned_start(
            natural=float(action.scheduled_at), last_start=float(last),
            period=float(grid.get('period') or 0.0),
        )
        if period != grid.get('period'):
            self.get_logger().info(
                f'그룹 회차 눈금 · 주기 {period:.0f} s · {action.cycle_number}회차부터 · '
                f'{action.execution_id}'
            )
        grid.update(last_start=start, cycle=int(action.cycle_number), period=period)
        return replace(action, scheduled_at=start)

    def _lead_planner(self) -> ScheduleLeadPlanner:
        planner = getattr(self, '_schedule_lead', None)
        if planner is None:
            planner = self._schedule_lead = ScheduleLeadPlanner()
        return planner

    def _schedule_lead_sec(self, kind: str) -> float:
        """다음 예약 명령의 여유 · 참가 PC 들의 최근 확인 시간으로 · 수정 목록 130"""
        return self._lead_planner().lead_sec(
            kind, self._execution.participants,
            base_lead_sec=float(self._config.start_lead_sec),
            ack_margin_sec=float(self._config.schedule_ack_margin_sec),
        )

    def _fail_trigger_sync(self, reason: str, *, failed=()) -> None:
        """시계를 못 맞춘 PC 만 빼고 나머지로 · 수정 목록 178

        전에는 한 PC 의 Wi-Fi 가 튀어 못 맞추면 그룹 시작을 취소하고 TRIGGER_SYNC_FAILED 로 잠갔다 ·
        못 맞춘 PC 를 알 수 없거나(빈 목록) 모두 못 맞췄으면 옛 길(취소 · 이제 잠그지 않음).
        """
        failure_status = {
            'trigger_sync_state': 'failed',
            'trigger_sync_uncertainty_ms': 0.0,
            'trigger_sync_source': 'dds_relative_monotonic',
            'message': reason,
        }
        failed = [str(pc_id) for pc_id in (failed or ()) if str(pc_id)]
        with self._lock:
            others_left = bool(set(self._execution.participants) - set(failed))
        if failed and others_left:
            self._warn(f'{reason} · {", ".join(failed)} 만 뺌')
            self._drop_member_only({pc_id: f'시계 동기화 실패: {reason}' for pc_id in failed})
            return
        self._cancel_before_start(reason, code='TRIGGER_SYNC_FAILED', latch=False)
        self._trigger_sync_status = failure_status
        self.get_logger().error(reason)

    def _command_callback(self, message: GroupCommand) -> None:
        if message.group_id != self._config.group_id or not self._joined:
            return
        if message.command == TIMETABLE_STOP_COMMAND:
            # 시간표 재생 · 슬레이브의 정지 요청 · 마스터만 처리 · 수정 목록 186
            self._timetable_remote_stop(message)
            return
        if self._config.pc_id not in set(message.participant_ids):
            return
        if not message.command_id or self._command_seen(message.command_id):
            return
        if is_own_drop_release(
            message.command, message.command_id, message.coordinator_id, self._config.pc_id,
        ):
            # 뺀 PC 에 보낸 풀기 · 진행 PC 는 제 실행을 계속한다 · 수정 목록 123 (실물 S-11)
            return
        if is_own_join(message.command, message.coordinator_id, self._config.pc_id):
            # 복귀 PC 에 보낸 권유 · 진행 PC 가 제 복귀로 처리하면 참가 목록이 덮인다 · 수정 목록 136 (V-8)
            return
        with self._lock:
            participants = tuple(sorted(set(message.participant_ids)))
            urgent_stop = bool(
                message.command in {'stop_now', 'cancel_before_start'}
                and self._config.pc_id in set(message.participant_ids)
                and self._trusted_coordinator(message.coordinator_id, participants)
                and self._stop_command_matches(message.execution_id, participants)
            )
            if urgent_stop:
                self._cancelled_execution_ids.add(message.execution_id)
                # 뺀 PC 에 보낸 풀기는 「빠짐」 · 진짜 정지가 오면 그때부터 「정지」 · 수정 목록 181
                if is_drop_release(message.command, message.command_id):
                    self._drop_released().add(message.execution_id)
                else:
                    self._drop_released().discard(message.execution_id)
        if not self._command_dispatcher.submit(
            message, urgent_stop=urgent_stop,
        ):
            self.get_logger().warn('종료 중인 그룹 명령을 폐기했습니다')

    def _process_group_command(self, message: GroupCommand) -> None:
        try:
            command = str(message.command)
            with self._lock:
                execution_cancelled = (
                    message.execution_id in self._cancelled_execution_ids
                )
                # 빠졌던 실행의 복귀 권유 · 「정지된 실행의 지연 명령」 으로 버리면 영영 못 돌아온다 ·
                # 실물 NY 2026-11-07 15:08 공유기 끊김 뒤 floating2·3·4 · 수정 목록 181
                if (
                    execution_cancelled and command == 'join'
                    and message.execution_id in self._drop_released()
                ):
                    self._cancelled_execution_ids.discard(message.execution_id)
                    self._drop_released().discard(message.execution_id)
                    execution_cancelled = False
                    rejoin_after_drop = True
                else:
                    rejoin_after_drop = False
            self._note_operating_until(message)
            if rejoin_after_drop:
                self.get_logger().info(
                    f'빠졌던 그룹 실행으로 복귀 권유 받음 · {message.execution_id} · '
                    f'{int(message.cycle_number)}회차 경계'
                )
            if execution_cancelled and command not in {
                'stop_after_cycle', 'stop_now', 'cancel_before_start'
            }:
                raise _LateCommandDropped('정지된 그룹 실행의 지연 명령을 폐기했습니다')
            participants = tuple(sorted(set(message.participant_ids)))
            if not 1 <= len(participants) <= 8:
                raise ValueError('그룹 실행 참가 PC는 1~8대여야 합니다')
            if command == 'update_participants':
                # 진행 PC 가 참가 목록을 바꿨다 · 빠진 PC 를 뺐거나(30) 복귀 PC 를 넣었다(30-3)
                with self._lock:
                    if (
                        message.execution_id != self._execution.execution_id
                        or message.coordinator_id != self._execution.coordinator_id
                        or self._config.pc_id not in participants
                    ):
                        raise ValueError('참가 목록 갱신이 현재 실행과 일치하지 않습니다')
                    joining_self = self._execution.join_cycle > 0
                    merging = bool(getattr(self._execution, 'merging', False))
                if joining_self:
                    # 이 PC 가 복귀 대상이다 · 합류 확정 · 다음 회차 초기화부터 같이 · 그대로 재생하던 PC 는
                    # 계획을 그대로 쓰고 회차 번호만 진행 PC 것으로 맞춘다(`merge` · 183)
                    commit = {
                        'command': 'group_join_commit',
                        'execution_id': message.execution_id,
                        'cycle_number': int(message.cycle_number),
                        'network_operation_id': message.command_id,
                    }
                    if merging:
                        commit['merge'] = True
                    committed = self._call_local_control(commit)
                    if not committed.get('success'):
                        raise ValueError(
                            '복귀 합류 확정 실패: '
                            + str(committed.get('message') or '응답 없음')
                        )
                with self._lock:
                    if message.execution_id == self._execution.execution_id:
                        self._execution.participants = participants
                        self._execution.join_cycle = 0
                        self._execution.join_started = 0.0
                        if merging and joining_self:
                            # 다시 진행 PC 를 따른다 · 스스로 잇던 것도 끝 · 183
                            self._execution.merging = False
                            self._autonomy = None
                if merging and joining_self:
                    self.get_logger().info(
                        f'그룹 다시 합침 · 재생을 세우지 않음 · {int(message.cycle_number) + 1}회차부터 '
                        f'진행 PC 를 따름 · {message.execution_id}'
                    )
                return
            if command == 'join':
                self._accept_rejoin(message, participants)
                return
            if command == 'prepare':
                self._accept_execution_claim(message, participants)
                with self._lock:
                    self._execution.repeat_mode = (
                        str(message.repeat_mode or 'direct').strip().lower()
                    )
                    self._execution.dwell_sec = max(float(message.dwell_sec), 0.0)
                    self._execution.initialization_only = bool(
                        message.initialization_only
                    )
                    self._execution.run_mode = str(
                        message.run_mode or 'continuous'
                    ).strip().lower()
                    # 옛 PC 가 보낸 명령에는 칸이 없다 · 그때는 회차 맞춤 · 수정 목록 35
                    self._execution.sync_mode = normalize_group_sync_mode(
                        getattr(message, 'sync_mode', ''),
                    )
                    self._execution.target_cycle_count = int(
                        getattr(message, 'target_cycle_count', 0) or 0
                    )
                    self._execution.initial_move_time_sec = _message_initial_move_time(message)
                    (
                        self._execution.segment_start_sec, self._execution.segment_end_sec,
                    ) = _message_segment(message)
                result = self._local_readiness()
                event = 'ready' if result.get('success') else 'rejected'
                if result.get('success'):
                    # 준비가 통과한 재생 파일 · 실행 설정 · 이 실행의 초기 위치 예약을 재생 관리자에 바로 · 209 · 207
                    self._remember_run_request(str(message.execution_id), result)
                self._publish_event(
                    message, event, bool(result.get('success')),
                    str(result.get('message') or event),
                )
                if not result.get('success') and message.coordinator_id != self._config.pc_id:
                    # 진행 PC 가 이 PC 를 빼고 나머지로 간다 · 잡아 둔 실행을 놓는다 · 수정 목록 30-6
                    with self._lock:
                        if self._execution.execution_id == message.execution_id:
                            self._execution.stop_now()
                            self._clear_active_execution()
                return
            if command == 'cancel_before_start' and self._already_released(message, participants):
                # 이미 놓은 실행의 풀기(준비를 거절하고 놓은 PC 등) · 「거절」 대신 「정지」 로 답한다 ·
                # 거절은 진행 PC 가 「참가 PC 명령 실패」 로 읽어 전체 정지했다 · 수정 목록 136 ③
                self._publish_event(message, 'stopped', True, '현재 PC는 해당 그룹 실행에서 이미 이탈했습니다')
                return
            if command in {'stop_after_cycle', 'stop_now', 'cancel_before_start'}:
                self._require_stop_command(message, participants)
            else:
                self._require_active_command(message, participants)
            if command in SCHEDULED_COMMANDS:
                event, result = self._reserve_locally(message)
            elif command == 'stop_after_cycle':
                result = self._call_local_control({
                    'command': 'stop_after_cycle',
                    'execution_id': message.execution_id,
                    'network_operation_id': message.command_id,
                    'reason': str(getattr(message, 'stop_reason', '') or ''),
                    # 그룹 전체 정지 · 회차 맞춤은 제 회차 뒤 장벽에서 진행 PC 의 풀기를 기다린다 · 수정 목록 154
                    'group_wide': True,
                })
                with self._lock:
                    if self._execution.coordinator_id == self._config.pc_id:
                        self._execution.stop_after_cycle = True
                event = 'stop_after_cycle_accepted'
            elif command in {'stop_now', 'cancel_before_start'}:
                release_timeout = (
                    0.25 if command == 'stop_now'
                    else self._LOCAL_WORKER_RELEASE_TIMEOUT_SEC
                )
                result = self._call_local_control({
                    'command': 'stop_now' if command == 'stop_now' else 'group_cancel',
                    'execution_id': message.execution_id,
                    'network_operation_id': message.command_id,
                    'cause': group_stop_cause(
                        message.coordinator_id, getattr(message, 'stop_reason', ''),
                    ),
                }, timeout_sec=release_timeout)
                event = 'stopped'
                with self._lock:
                    if (
                        self._execution.coordinator_id != self._config.pc_id
                        and result.get('success')
                    ):
                        self._clear_active_execution()
            else:
                raise ValueError('지원하지 않는 그룹 명령입니다')
            if command in {'initialize_at', 'cycle_initialize_at', 'start_at'}:
                self._note_own_schedule_latency(message, result)
                with self._lock:
                    # 스스로 빠진 진행 PC(수정 목록 178)도 · 실행은 계속 진행하므로 취소 목록에는 안 넣는다 ·
                    # 빠지기 전에 나간 제 로컬 예약이 뒤늦게 잡혔으면 제 재생만 세운다
                    execution_cancelled = (
                        message.execution_id in self._cancelled_execution_ids
                        or message.execution_id in self._self_dropped_ids()
                    )
                if execution_cancelled:
                    self._call_local_control({
                        'command': 'stop_now',
                        'execution_id': message.execution_id,
                        'network_operation_id': (
                            f'late-command-stop-{message.command_id}'
                        ),
                    }, timeout_sec=0.25)
                    raise _LateCommandDropped('정지 후 완료된 지연 그룹 명령을 폐기했습니다')
            self._publish_event(
                message, event if result.get('success') else 'rejected',
                bool(result.get('success')),
                str(result.get('message') or event),
            )
        except _LateCommandDropped as exc:
            # 「거절」 사건을 내면 진행 PC 가 「그룹 명령 실패」 로 읽어 그룹 오류(전체 정지)를 띄웠다 ·
            # 실물 2026-10-12 14:21 · 정지된 실행이라 기다리는 쪽도 없다 · 로그만 남긴다 (수정 목록 102)
            self.get_logger().info(
                f'{exc} · {message.command} · {message.execution_id} · {message.command_id}'
            )
        except Exception as exc:
            if command_kind(str(getattr(message, 'command', ''))):
                self._note_own_schedule_latency(message, {'success': False, 'message': str(exc)})
            self._publish_event(message, 'rejected', False, str(exc))

    def _event_callback(self, message: GroupEvent) -> None:
        if message.group_id != self._config.group_id:
            return
        not_ready_reason = ''
        spread_failure: Optional[Dict[str, Any]] = None
        exclude_reasons: Dict[str, str] = {}
        keep_playing: tuple = ()
        drop_self = False
        left = False
        with self._lock:
            if (
                not self._execution.execution_id
                or message.execution_id != self._execution.execution_id
            ):
                return
            if self._execution.coordinator_id != self._config.pc_id:
                return
            late_refusal = late_refusal_reason(
                event=message.event, command_id=message.command_id,
                state=self._execution.state,
                pending_command=self._execution.pending_command,
                pending_command_id=self._execution.pending_command_id,
                prepare_command_id=getattr(self._execution, 'prepare_command_id', ''),
            )
            if late_refusal:
                # 정리 중 · 준비 뒤에 온 준비 거절 · 그 PC 는 이미 놓았다 · 전체 정지로 읽지 않는다 ·
                # 실물 V-4 · 마스터 취소 뒤 floating2 의 늦은 준비 거절 → 전체 정지 · 수정 목록 136 ③
                self.get_logger().info(
                    f'늦은 거절 무시 · {message.pc_id} · {late_refusal} · {message.message or ""}'
                )
                return
            joiner_drop = ''
            if (
                message.pc_id in self._execution.joining
                and message.pc_id not in self._execution.participants
            ):
                # 복귀 준비 중인 PC · 그 PC 의 실패가 도는 그룹을 멈추면 안 된다 · 30-3
                info = self._execution.joining[message.pc_id]
                if message.event == 'join_ready' and message.success:
                    info['state'] = 'ready'
                elif (
                    message.event == 'join_accepted' and message.success
                    and str(message.state or '') == 'merging'
                    and info.get('state') == 'preparing'
                ):
                    # 그대로 재생하며 회차 끝을 기다린다 · 회차 하나가 길어도 준비 제한시간(30 s)을 걸지 않는다 ·
                    # 하트비트가 끊기거나 실행을 놓으면 접는다(풀지 않음) · 183
                    info.update(state='merging', warm=True)
                elif (
                    message.event == 'join_accepted' and message.success and info.get('warm')
                    and str(message.state or '') != 'merging'
                ):
                    # 그 PC 는 이미 재생을 놓아 계획을 새로 짓는다 · 보통 복귀(30-3)로 본다
                    info['warm'] = False
                elif message.event == PARTICIPANT_LEFT_EVENT:
                    joiner_drop = f'복귀 중 이탈: {message.message or "웹 재시작"}'
                elif message.event in {'rejected', 'error', 'stopped'} or not message.success:
                    joiner_drop = f'복귀 실패: {message.message or message.event}'
                if not joiner_drop:
                    return
            elif message.pc_id not in self._execution.participants:
                # 이번 실행 밖 PC(뺐거나 복귀를 접은 PC)의 늦은 사건 · 그 PC 의 「정지」·
                # 「거절」 이 도는 그룹을 멈추면 안 된다 · 수정 목록 30-3
                return
            elif (
                message.event == PARTICIPANT_LEFT_EVENT
                and message.pc_id != self._config.pc_id
            ):
                # 참가 PC 의 웹 서비스가 내려간다(다시 시작 · 서비스 정지) · 그 PC 만 빼고 나머지는 계속 ·
                # 그 PC 가 마지막이면 그룹만 세운다 · 잠그지 않는다 · 수정 목록 145 ①
                exclude_reasons = {message.pc_id: message.message or '웹 재시작'}
                left = True
            elif (
                message.event == 'rejected'
                and message.pc_id in self._execution.admitted
                and message.pc_id != self._config.pc_id
                and self._execution.state in {'motion_completed', 'cycle_initializing'}
            ):
                # 이번 경계에서 넣은 복귀 PC 가 확정·초기화를 거절했다 · 그 PC 만 뺀다 · 그대로 재생하던
                # 「연락 끊김」 PC 면 풀지 않는다(다음 회차를 이미 스스로 잡았을 수 있다 · 다음 경계에 다시) · 183
                exclude_reasons = {
                    message.pc_id: f'복귀 거부: {message.message or "로컬 준비 실패"}',
                }
                if message.pc_id in self._execution.lost:
                    keep_playing = (message.pc_id,)
                # 같은 PC 에 바로 다시 권하지 않는다 · 거듭되면 더 늦게 · 187
                self._note_join_failure(message.pc_id)
        if joiner_drop:
            self._drop_joiner(message.pc_id, joiner_drop)
            return
        if exclude_reasons:
            self._exclude_participants(exclude_reasons, left=left, keep_playing=keep_playing)
            return
        with self._lock:
            if (
                not self._execution.execution_id
                or message.execution_id != self._execution.execution_id
                or self._execution.coordinator_id != self._config.pc_id
            ):
                return
            try:
                if self._execution.independent and message.event in {
                    'motion_started', 'motion_completed', 'cycle_initialized',
                    'armed',
                }:
                    # 각자 재생 · PC 마다 제 회차를 돈다 · 회차 장벽 보고는 받지 않는다
                    return
                if (
                    self._execution.independent
                    and message.event == 'stopped'
                    and self._execution.pending_command != 'cancel_before_start'
                ):
                    # 모두 제 회차를 끝내고 멈춰야 그룹을 푼다 · 수정 목록 35
                    if self._execution.mark_independent_stopped(message.pc_id):
                        self._begin_group_release()
                    return
                if message.event == 'ready' and message.success:
                    self._record_schedule_ack(message)
                    self._execution.mark_ready(message.pc_id)
                    if self._execution.ready == set(self._execution.participants):
                        self._begin_trigger_sync('initialize')
                elif (
                    message.event == 'rejected'
                    and self._execution.state == 'preparing'
                    and message.pc_id != self._config.pc_id
                    and message.pc_id in self._execution.participants
                ):
                    # 슬레이브 1대가 준비를 거절했다(오프·수동 모드·모터 문제) ·
                    # 고장 PC 와 같게 · 빼고 나머지로 · 수정 목록 30-6
                    exclude_reasons = {
                        message.pc_id: f'준비 거부: {message.message or "로컬 준비 실패"}',
                    }
                elif (
                    message.event == 'rejected'
                    and self._execution.state == 'preparing'
                    and message.pc_id == self._config.pc_id
                    and any(pc != self._config.pc_id for pc in self._execution.participants)
                ):
                    # 진행 PC 자신이 준비를 거절했다(사람 조작 중 · 앱솔루트 확인 전 · 모터 상태 대기) ·
                    # 다른 PC 와 같게 · 빠지고 진행만 한다 · 나머지는 그룹으로 돈다 · 수정 목록 136 ①
                    # (선택 때 마지막 로컬 상태로 이미 빼지만 0.5 s 안에 시작한 조그 등은 여기서 보인다)
                    exclude_reasons = {
                        message.pc_id: f'준비 거부: {message.message or "로컬 준비 실패"}',
                    }
                    drop_self = True
                elif (
                    message.event == 'rejected'
                    and self._execution.state == 'preparing'
                    and message.pc_id == self._config.pc_id
                ):
                    # 진행 PC 자신이 준비를 거절했다(앱솔루트 확인 전 · 모터 상태 대기 · 사람 조작 중) ·
                    # 고장이 아니라 아직 준비가 안 된 것 · 취소만 하고 잠그지 않는다 · 스케줄은 다음
                    # 점검(1분)에 다시 · 전에는 GROUP_START_REJECTED 2등급으로 잠겨 준비가 끝난 뒤에도
                    # 사람이 「그룹 오류 해제」 를 눌러야 했다(실물 S-12 · 15:34) · 수정 목록 124
                    not_ready_reason = (
                        f'{message.pc_id} 실행 준비 안 됨: '
                        f'{message.message or "로컬 준비 실패"}'
                    )
                elif message.event == 'rejected':
                    # 한 PC 의 거절은 그 PC 만 뺀다 · 전에는 시작 전이면 취소+잠금, 도는 중이면 전체
                    # 정지+잠금이었다 · 진행 PC 자신이면 진행만 하고 빠진다 · 수정 목록 178
                    stage = (
                        '그룹 시작 거부'
                        if self._execution.state in {
                            'preparing', 'initializing', 'armed', 'start_scheduled',
                            'motion_completed', 'cycle_initializing',
                        } else '그룹 명령 실패'
                    )
                    exclude_reasons = {
                        message.pc_id: f'{stage} · {message.message or "로컬 준비 실패"}',
                    }
                    drop_self = message.pc_id == self._config.pc_id
                    left = True
                elif message.event == 'armed' and message.success:
                    self._execution.mark_armed(
                        message.pc_id,
                        int(message.triggered_monotonic_ns) / 1_000_000_000.0,
                    )
                    if self._execution.state == 'armed':
                        self.get_logger().info(
                            '그룹 초기화 트리거 편차 · '
                            f'execution={self._execution.execution_id} · '
                            f'spread_ms={self._execution.last_initialize_spread_ms}'
                        )
                        if self._execution.initialize_within_tolerance() is False:
                            spread_failure = {
                                'stage': 'initialize',
                                'execution_id': self._execution.execution_id,
                                'participants': tuple(self._execution.participants),
                                'cycle_number': 0,
                                'spread_ms': self._execution.last_initialize_spread_ms,
                                'triggered': dict(
                                    self._execution.initialize_triggered
                                ),
                            }
                        elif self._execution.initialization_only:
                            self._finish_group_initialization()
                        else:
                            self._publish_next_start()
                elif message.event == 'initialize_scheduled' and message.success:
                    self._record_schedule_ack(message)
                elif message.event == 'cycle_initialize_scheduled' and message.success:
                    self._record_schedule_ack(message)
                elif message.event == 'start_scheduled' and message.success:
                    self._execution.mark_scheduled(message.pc_id, int(message.cycle_number))
                    self._record_schedule_ack(message)
                elif message.event == 'motion_started' and message.success:
                    self._execution.mark_triggered(
                        message.pc_id,
                        int(message.cycle_number),
                        int(message.triggered_monotonic_ns) / 1_000_000_000.0,
                    )
                    # 다시 합친 「연락 끊김」 PC 가 같이 시작했다 · 이제 보통 참가 PC · 183
                    self._execution.lost.pop(message.pc_id, None)
                    if self._execution.state == 'running':
                        self._execution.motion_start_report_deadline = 0.0
                        self.get_logger().info(
                            '그룹 모션 시작 트리거 편차 · '
                            f'execution={self._execution.execution_id} · '
                            f'cycle={self._execution.cycle_number} · '
                            f'spread_ms={self._execution.last_start_spread_ms}'
                        )
                    if (
                        self._execution.trigger_within_tolerance() is False
                        # 이 회차를 다 받았을 때 한 번 · 앞 회차의 편차로 다시 잡지 않는다 · 끊김 시험 F
                        and self._execution.triggered.keys() >= set(self._execution.participants)
                    ):
                        spread_failure = {
                            'stage': 'motion_start',
                            'execution_id': self._execution.execution_id,
                            'participants': tuple(self._execution.participants),
                            'cycle_number': self._execution.cycle_number,
                            'spread_ms': self._execution.last_start_spread_ms,
                            'triggered': dict(self._execution.triggered),
                        }
                elif message.event == 'motion_completed' and message.success:
                    self._execution.mark_motion_completed(
                        message.pc_id, int(message.cycle_number),
                    )
                    if self._execution.state == 'motion_completed':
                        if (
                            self._execution.stop_after_cycle
                            or self._execution.run_mode == 'once'
                        ):
                            self._begin_group_release()
                        else:
                            self._publish_next_cycle()
                elif message.event == 'cycle_initialized' and message.success:
                    self._execution.mark_cycle_initialized(
                        message.pc_id, int(message.cycle_number),
                    )
                    if self._execution.state == 'cycle_ready':
                        self._publish_next_start()
                elif message.event == 'stopped':
                    if (
                        self._execution.pending_command == 'cancel_before_start'
                        and message.command_id
                        == self._execution.pending_command_id
                    ):
                        self._record_schedule_ack(message)
                        if self._execution.pending_acks >= set(
                            self._execution.participants
                        ):
                            self._execution.stop_now(
                                error=bool(self._execution.release_error),
                            )
                            self._clear_active_execution()
                    elif self._execution.pending_command == 'cancel_before_start':
                        # Runtime-only stopped events use synthetic IDs and must
                        # not interfere with the release ACK barrier.
                        pass
                    elif (
                        self._execution.stop_after_cycle
                        and self._execution.pending_command != 'cancel_before_start'
                        and self._execution.state != 'running'
                    ):
                        # 사람이 「이번 회차 후 정지」 를 눌렀고 회차 사이(초기 위치 · 시작 대기)에 받은 PC 가 바로 섰다 ·
                        # 그룹 정지 그 자체 · 모두 같이 선다 · 바로 푼다 · 수정 목록 154 · 212
                        self._begin_group_release()
                    elif self._execution.state != 'releasing':
                        # 참가 PC 가 저 혼자 멈췄다(그 PC 의 즉시 정지 · 알람 · 오류 · 회차 뒤 정지 · 감독 정지 ·
                        # 프로젝트 경계 · 「장비에 적용」(200 뒤로 `stopped`)) · 그 PC 만 빼고 나머지는 계속 · 아무도 안
                        # 남으면 조용히 선다 · 전에는 모두 풀었다(123 · 154) · 그룹 전체 정지는 그룹 정지 명령(사람)으로만 ·
                        # 수정 목록 178 · 「회차 후 정지」 를 기다리는 중(회차 재생 중)에 선 PC 도 그 PC 만 · 다른 PC 의
                        # 마지막 회차를 자르지 않는다 · 수정 목록 212
                        exclude_reasons = {
                            message.pc_id: f'선행 정지: {message.message or "정지"}',
                        }
                        drop_self = message.pc_id == self._config.pc_id
                        left = True
                elif message.event == 'error':
                    # 한 PC 의 재생 오류(모터 상태 끊김 · 도달 확인 실패 등)는 그 PC 만 뺀다 · 전에는 전체 정지 +
                    # 잠금(회차 실패는 3번까지 전체 자동 재시작) · 빠진 PC 는 정상이 되면 다시 들어온다 · 수정 목록 178
                    exclude_reasons = {
                        message.pc_id: f'로컬 그룹 실행 오류: {message.message or "확인 필요"}',
                    }
                    drop_self = message.pc_id == self._config.pc_id
                    left = True
            except ValueError as exc:
                self.get_logger().warn(f'Group event rejected: {exc}')
        if exclude_reasons and left:
            # 도는 중 · 그 PC 만 · 진행 PC 자신이면 제 재생도 세운다 · 수정 목록 178
            self._drop_member_only(exclude_reasons)
        elif exclude_reasons:
            self._exclude_participants(exclude_reasons, allow_coordinator=drop_self)
        if not_ready_reason:
            self._cancel_before_start(
                not_ready_reason, code='GROUP_START_NOT_READY', latch=False,
            )
        if spread_failure is not None:
            self._handle_trigger_spread_exceeded(spread_failure)

    _LOCAL_WORKER_RELEASE_TIMEOUT_SEC = 5.0

    def _release_local_worker(
        self,
        execution_id: str,
        *,
        network_operation_id: str = '',
        timeout_sec: Optional[float] = None,
        participants: Optional[tuple[str, ...]] = None,
    ) -> Dict[str, Any]:
        """Stop the local group worker and wait until its thread exits."""
        release_timeout = (
            float(timeout_sec)
            if timeout_sec is not None
            else self._LOCAL_WORKER_RELEASE_TIMEOUT_SEC
        )
        roster = participants
        if roster is None:
            with self._lock:
                roster = self._execution.participants
        if not self._runs_execution_here(execution_id, tuple(roster or ())):
            # 바빠서 빠진 진행 PC · 풀 것이 없다 · 제 단독 재생 · 조그를 건드리지 않는다 · 수정 목록 136 ②
            return {'success': True, 'skipped': True, 'message': '현재 PC는 해당 그룹 실행 미참가'}
        cancel_result = self._call_local_control({
            'command': 'group_cancel',
            'execution_id': execution_id,
            'network_operation_id': network_operation_id,
        }, timeout_sec=release_timeout)
        if cancel_result.get('success'):
            return cancel_result
        stop_participants = participants
        if not stop_participants:
            with self._lock:
                stop_participants = self._execution.participants
        if not stop_participants:
            stop_participants = (self._config.pc_id,)
        stop_outcome = self._issue_stop_now(
            execution_id=execution_id,
            participants=stop_participants,
            cycle_number=0,
            command_id=network_operation_id or f'local-release-{uuid.uuid4().hex}',
        )
        return stop_outcome.local_result

    def _enter_group_release(
        self,
        cancel_message: GroupCommand,
        *,
        local_release: Mapping[str, Any],
        error: bool = False,
    ) -> None:
        """Begin or advance the multi-PC release barrier."""
        with self._lock:
            execution_id = self._execution.execution_id
            if not execution_id or execution_id != cancel_message.execution_id:
                return
            participants = set(self._execution.participants)
            self._execution.pending_command = 'cancel_before_start'
            self._execution.state = 'releasing'
            self._execution.pending_command_id = cancel_message.command_id
            self._execution.pending_acks.clear()
            if local_release.get('success'):
                self._execution.pending_acks.add(self._config.pc_id)
            self._execution.pending_ack_deadline = (
                time.monotonic() + self._config.prepare_timeout_sec
            )
            self._execution.release_error = error
            release_complete = self._execution.pending_acks >= participants
            if release_complete:
                self._execution.stop_now(error=error)
                self._clear_active_execution()
                return
        self._command_pub.publish(cancel_message)

    def _cancel_before_start(self, reason: str, *, code: str, latch: bool = True) -> None:
        """Cancel a pre-start session locally, notify peers, then release its lease.

        `latch=False` · 아직 준비가 안 된 것(진행 PC 준비 거절 · 준비 응답 없음)은 그룹 오류로
        잠그지 않는다 · 이유는 「마지막 시작 실패」 로 남겨 화면과 스케줄이 본다 · 수정 목록 124
        """
        self._remember_start_failure(reason, code=code)
        with self._lock:
            execution_id = self._execution.execution_id
            if not execution_id:
                return
            participants = self._execution.participants
            is_coordinator = self._execution.coordinator_id == self._config.pc_id
            cancel_message = self._new_command(
                command='cancel_before_start',
                execution_id=execution_id,
                cycle_number=self._execution.cycle_number,
                participants=participants,
            )
        local_release = self._release_local_worker(
            execution_id,
            network_operation_id=cancel_message.command_id,
            participants=participants,
        )
        message = str(reason)
        if not local_release.get('success'):
            message += (
                '. 로컬 worker 정리 실패: '
                f'{local_release.get("message") or "응답 없음"}'
            )
            with self._lock:
                if self._execution.execution_id == execution_id:
                    self._execution.stop_now(error=True)
                    self._clear_active_execution()
            self._publish_coordination_error(
                code='GROUP_WORKER_STILL_RUNNING',
                message=message,
                execution_id=execution_id,
            )
            return
        if is_coordinator and any(pc_id != self._config.pc_id for pc_id in participants):
            self._enter_group_release(
                cancel_message, local_release=local_release, error=latch,
            )
        else:
            with self._lock:
                if self._execution.execution_id == execution_id:
                    self._execution.stop_now(error=latch)
                    self._clear_active_execution()
        if not latch:
            self._warn(f'그룹 시작 취소 · 잠그지 않음(다음 시작에 다시) · {message}')
            return
        self._publish_coordination_error(
            code=code, message=message, execution_id=execution_id,
        )

    def _remember_start_failure(self, reason: str, *, code: str) -> None:
        """마지막 그룹 시작 실패 · 화면 「확인할 일」 과 스케줄 노드가 본다 · 수정 목록 123·124

        잠그지 않는 실패도 사람이 알 수 있어야 한다 · 스케줄이 1분마다 다시 해도 계속 실패하면
        스케줄 노드가 이것을 거부로 센다(3번이면 빨강).
        """
        with self._lock:
            self._last_start_failure = {
                'code': str(code),
                'message': str(reason),
                'at': time.time(),
            }

    def _handle_trigger_spread_exceeded(self, context: Mapping[str, Any]) -> None:
        """시작(초기화) 시각 어긋남 · 그룹은 세우지 않는다 · 수정 목록 178 · 끊김 시험 F

        기준은 참가 PC 시각의 가운데 값 · `SPREAD_DROP_MS`(250 ms) 넘게 벗어난 PC 만 다룬다 · 그 아래는
        기록만 · 1회차 뒤 회차 맞춤 연속 재생이면 그 PC 도 빼지 않고 「연락 끊김」 처럼 재생을 이어 가며 회차
        경계에서 다시 맞춘다 · 그 전(초기 위치 · 1회차 시작)이면 그 PC 만 뺀다 · 모두 어긋났으면(2대뿐 등
        누가 틀렸는지 모름) 기록만 · 전에는 진행 PC 기준 35 ms 를 넘으면 빼고 모두 어긋나면 그룹 전체를
        세우고 잠갔다(자동 해제 없음).
        """
        stage = str(context.get('stage') or 'motion_start')
        label = '초기화' if stage == 'initialize' else '모션 시작'
        spread_ms = float(context.get('spread_ms') or 0.0)
        outliers = spread_outliers(dict(context.get('triggered') or {}))
        participants = tuple(context.get('participants') or ())
        tolerance = float(getattr(self._execution, 'max_start_spread_ms', 70.0) or 70.0)
        picked = ', '.join(f'{pc}({ms:+.0f}ms)' for pc, ms in outliers.items())
        self._warn(
            f'{label} 시각 어긋남 {spread_ms:.1f}ms · 허용 {tolerance:.0f}ms 초과 · '
            + (picked if outliers else f'{SPREAD_DROP_MS:.0f}ms 넘게 벗어난 PC 없음 · 기록만 · 재생 계속')
        )
        if outliers and len(outliers) < len(participants):
            reasons = {
                pc_id: f'{label} 시각 어긋남 {offset_ms:+.1f}ms'
                for pc_id, offset_ms in outliers.items()
            }
            with self._lock:
                keep_playing = bool(
                    stage == 'motion_start'
                    and int(context.get('cycle_number') or 0) >= 1
                    and self._execution.run_mode == 'continuous'
                    and self._execution.sync_mode == GROUP_LOCKSTEP
                )
            if not keep_playing:
                # 초기 위치 · 한 번 재생 · 따로 재생 · 움직이는 클립이 없거나 경계에서 다시 맞출 수 없다 · 그 PC 만 뺀다
                self._drop_member_only(reasons)
                return
            # 회차 맞춤 연속 재생 · 모터는 멀쩡하다 · 그 PC 는 이 회차를 끝까지 재생하고 경계에서 다시 맞춘다
            # (끊김 시험 J) · 진행 PC 자신이면 빼지 않는다(기록만) · 다음 회차 시작도 진행 PC 가 같은 시각으로 잡는다
            others = {pc_id: reason for pc_id, reason in reasons.items() if pc_id != self._config.pc_id}
            if others:
                self._exclude_participants(
                    {pc_id: f'{reason} (재생 계속, 회차 경계에서 재동기화)' for pc_id, reason in others.items()},
                    left=True, keep_playing=tuple(others),
                )
            return
        if stage == 'initialize':
            # 그룹을 세우지 않았다 · 멈춰 둔 다음 단계(시작 예약)를 잇는다
            with self._lock:
                armed = self._execution.state == 'armed'
                initialization_only = self._execution.initialization_only
            if armed:
                if initialization_only:
                    self._finish_group_initialization()
                else:
                    self._publish_next_start()

    def _publish_coordination_error(
        self, *, code: str, message: str, execution_id: str,
        participants: tuple[str, ...] = (),
    ) -> None:
        error = {
            'active': True,
            'code': str(code),
            'error_source': 'group_coordination',
            'grade': 2,
            'execution_id': str(execution_id),
            'participants': list(participants),
            'message': str(message),
            'occurred_at': time.time(),
        }
        with self._lock:
            self._coordination_error = error
        alarm = GroupAlarm()
        alarm.group_id = self._config.group_id
        alarm.execution_id = str(execution_id)
        alarm.pc_id = self._config.pc_id
        alarm.boot_id = self._boot_id
        alarm.sequence = self._next_sequence()
        _set_stamp(alarm.occurred_at, error['occurred_at'])
        alarm.grade = 2
        alarm.motor_axis = -1
        alarm.error_code = str(code)
        alarm.error_source = 'group_coordination'
        alarm.action = '그룹 실행 중지·재실행 차단'
        alarm.message = str(message)[:512]
        alarm.active = True
        if self._joined and self._config.group_id:
            self._alarm_pub.publish(alarm)

    def _acknowledge_coordination_error(self) -> Dict[str, Any]:
        with self._lock:
            if not self._coordination_error.get('active'):
                return {'success': True, 'message': '확인할 그룹 동기화 오류가 없습니다'}
            if self._coordination_error.get('code') == 'DUPLICATE_PC_ID':
                raise ValueError('중복 PC ID를 수정하고 연동 서비스를 재시작하세요')
            previous = dict(self._coordination_error)
            self._coordination_error = {}
            self._alarm_registry.alarms = {
                pc_id: alarm for pc_id, alarm in self._alarm_registry.alarms.items()
                if alarm.get('error_source') != 'group_coordination'
            }
        alarm = GroupAlarm()
        alarm.group_id = self._config.group_id
        alarm.execution_id = str(previous.get('execution_id') or '')
        alarm.pc_id = self._config.pc_id
        alarm.boot_id = self._boot_id
        alarm.sequence = self._next_sequence()
        _set_stamp(alarm.occurred_at, time.time())
        alarm.grade = 0
        alarm.motor_axis = -1
        alarm.error_code = str(previous.get('code') or '')
        alarm.error_source = 'group_coordination'
        alarm.action = '사용자 오류 확인'
        alarm.message = '그룹 동기화 오류 확인 완료'
        alarm.active = False
        if self._joined and self._config.group_id:
            self._alarm_pub.publish(alarm)
        return {'success': True, 'message': '그룹 동기화 오류 확인 완료'}

    def _warn(self, message: str) -> None:
        """경고를 남긴다 · 남기지 못해도 하던 일은 계속한다 · §6-282

        나가기는 **어떤 이유로도 막히면 안 된다** · 기록이 안 되는 것 때문에
        그룹에서 못 나가는 일이 생기지 않게 한다.
        """
        try:
            self.get_logger().warning(message)
        except Exception:
            pass

    def _remember_joined(self, joined: bool) -> None:
        """참가·나가기를 **설정 파일에 적는다** · §6-282

        적지 못해도 지금 상태는 그대로 간다 · 다시 뜰 때만 옛 값으로
        돌아간다 · 그때는 로그로 남겨 왜 되돌아갔는지 알 수 있게 한다.
        """
        path = getattr(self, '_config_path', None)
        if path is None or self._config.joined == bool(joined):
            return
        config = replace(self._config, joined=bool(joined))
        try:
            save_group_config(path, config)
        except (OSError, ValueError) as exc:
            self._warn(f'그룹 참가 상태를 설정에 남기지 못했습니다: {exc}')
            return
        self._config = config

    def _leave_group(self) -> Dict[str, Any]:
        """이 PC 를 그룹에서 뺀다 · §6-164

        **들어오거나 나가거나 둘 뿐이다.**

        전에는 「그룹 나가기」와 「지금 빠지기」가 따로 있었다 · 멈춰 있을
        때는 둘이 완전히 같은 일이었고, 도는 중일 때만 갈렸다 (나가기는
        거부, 빠지기는 강제로 세우고 나감) · 사용자는 어느 쪽을 눌러야
        하는지를 매번 골라야 했다.

        규칙 하나로 간다 · **도는 중에는 못 나간다** · 먼저 세운다 ·
        연동 설정을 바꿀 때도 같은 규칙이다 (§6-163).

        나갈 때는 **조건 없이 비운다** · 「이럴 때만 치운다」 를 두면 안
        치우는 경우가 생기고, 그 상태로는 단독 작업으로 돌아갈 길이 막힌다 ·
        어차피 나가는 마당이라 남겨 둘 것이 없다.
        """
        with self._lock:
            if self._execution.execution_id:
                raise ValueError(
                    '연동 모션 진행 중에는 그룹에서 이탈할 수 없습니다. '
                    '정지 후 이탈하세요'
                )
            self._execution.reset()
            self._clear_active_execution()
            self._coordination_error = {}
            self._alarm_registry.clear_coordination()
            joined = self._joined
            self._joined = False
        self._remember_joined(False)
        if joined and self._config.configured:
            self._publish_heartbeat(joined=False)
        return {
            'success': True,
            'message': (
                '현재 PC를 그룹에서 제외했습니다. '
                '단독 재생을 사용할 수 있습니다.'
            ),
        }

    def _alarm_callback(self, message: GroupAlarm) -> None:
        if message.group_id != self._config.group_id:
            return
        if message.pc_id == self._config.pc_id:
            return
        member = self._registry.member(message.pc_id)
        if not self._alarm_registry.accept(
            message, member.boot_id if member is not None else '',
        ):
            return
        coordination_alarm = message.error_source == 'group_coordination'
        with self._lock:
            if message.active:
                self._alarm_registry.set(message.pc_id, {
                    'pc_id': message.pc_id,
                    'execution_id': message.execution_id,
                    'grade': int(message.grade),
                    'motor_axis': int(message.motor_axis),
                    'error_code': message.error_code,
                    'error_source': message.error_source,
                    'action': message.action,
                    'message': message.message,
                    'occurred_at': _stamp_to_float(message.occurred_at),
                })
                if coordination_alarm:
                    self._coordination_error = {
                        'active': True,
                        'code': message.error_code,
                        'error_source': message.error_source,
                        'grade': int(message.grade),
                        'execution_id': message.execution_id,
                        'pc_id': message.pc_id,
                        'message': message.message,
                        'occurred_at': _stamp_to_float(message.occurred_at),
                    }
            else:
                self._alarm_registry.remove(message.pc_id)
                if coordination_alarm:
                    self._alarm_registry.clear_coordination()
                    if not self._duplicate_pc_boot_id:
                        self._coordination_error = {}
                return
        # GroupAlarm only shares status. Motion control is delivered once on
        # the ordered GroupCommand path (stop_after_cycle or stop_now).

    def _handle_local_request(
        self, request: Mapping[str, Any]
    ) -> Dict[str, Any]:
        try:
            command = str(request.get('command') or '')
            if command in {'status', 'check_readiness'}:
                result = {'success': True, **self.snapshot()}
            elif command == 'join':
                if not self._config.configured:
                    raise ValueError('그룹 ID와 DDS Domain ID 설정이 필요합니다')
                if self._duplicate_pc_boot_id:
                    raise ValueError('중복 PC ID를 먼저 수정하세요')
                self._joined = True
                self._remember_joined(True)
                result = {'success': True, 'message': 'DDS 그룹 참가'}
            elif command == 'leave':
                result = self._leave_group()
            elif (
                command in {'start_group', 'synchronized_run'} and self._timetable_clock()
                and normalize_started_by(request.get('started_by')) == STARTED_BY_SCHEDULE
            ):
                # 시간표 재생은 스케줄에만 · 각 PC 가 스케줄 시간표로 · 수정 목록 186
                result = self._timetable_start(request)
            elif command in {'start_group', 'synchronized_run'}:
                # 사람이 누른 그룹 재생 · 재생 방식과 상관없이 신호 재생 · 시간표 회차가 남았으면 거절 · 186
                blocker = self._timetable_human_start_blocker() if self._timetable_clock() else ''
                if blocker:
                    raise ValueError(blocker)
                result = self._start_group_execution(request=request)
            elif command == 'timetable_set':
                result = self._timetable_set(request)
            elif command == 'schedule_resume':
                # 매장 화면 RESUME · 사람 그룹 정지(시간표) 지움 · 마스터만 · humble 만(임시) · H3
                result = self._timetable_clear_stop()
            elif command == 'initialize_group':
                blocker = self._timetable_human_start_blocker() if self._timetable_clock() else ''
                if blocker:
                    raise ValueError(blocker)
                result = self._start_group_execution(
                    request=request, initialization_only=True,
                )
            elif command == 'stop_after_cycle' and self._timetable_routes_stop(str(request.get('reason') or '')):
                result = self._timetable_stop(after_cycle=True, reason=str(request.get('reason') or ''))
            elif command == 'stop_after_cycle':
                result = self._request_group_stop(
                    after_cycle=True, reason=str(request.get('reason') or ''),
                )
            elif command in {'stop_now', 'stop_motion'} and self._timetable_routes_stop(''):
                result = self._timetable_stop(after_cycle=False, cause=str(request.get('cause') or ''))
            elif command in {'stop_now', 'stop_motion'}:
                result = self._request_group_stop(after_cycle=False, cause=str(request.get('cause') or ''))
            elif command == 'acknowledge_group_error':
                result = self._acknowledge_coordination_error()
            elif command == 'planned_restart':
                # 「프로그램 다시 시작」 · 이 PC 만 빠진다 · 수정 목록 123 → 145 ①
                # 새 웹이 「준비 끝」 을 알릴 때까지 「다시 뜨는 중」(전 120 s) · 수정 목록 202
                self._bridge_ready_tracker().leaving(time.monotonic())
                result = self._local_bridge_leaving('프로그램 재시작')
            elif command == 'bridge_leaving':
                # 웹 서비스 정상 종료(SIGTERM · SIGINT · systemd 다시 시작) · 수정 목록 145 ① · 202
                self._bridge_ready_tracker().leaving(time.monotonic())
                result = self._local_bridge_leaving(str(request.get('reason') or '웹 재시작'))
            else:
                raise ValueError('지원하지 않는 그룹 연동 요청입니다')
        except Exception as exc:
            result = {'success': False, 'message': str(exc)}
        return result

    def _timetable_routes_stop(self, reason: str) -> bool:
        """정지를 시간표로 보낼까 · 시간표 재생 · 신호 재생 실행 없음 · 운영시간 끝 주차(도는 시간표 없음)는 신호 길 그대로"""
        if not self._timetable_clock():
            return False
        with self._lock:
            if self._execution.execution_id:
                return False
        if reason == SCHEDULE_END_REASON and not self._timetable_execution_view():
            return False
        return True

    def _start_group_execution(
        self,
        *,
        participants_override: Optional[tuple[str, ...]] = None,
        request: Optional[Mapping[str, Any]] = None,
        initialization_only: bool = False,
    ) -> Dict[str, Any]:
        if not self._joined:
            raise ValueError('먼저 DDS 그룹에 참가하세요')
        # 시작은 마스터만 · 정지는 누구나 · §6-70
        #
        # 스케줄로 시작하는 길은 마스터만 열려 있었는데(노드가 마스터가 아니면
        # 타이머를 건너뛴다) 손으로 시작하는 길은 참가한 PC 면 누구나였다.
        # 같은 일인데 경로에 따라 권한이 달랐다. 여러 사람이 각자 앞의 PC 에서
        # 시작을 누르면 그룹이 어느 명령을 따르는지 알 수 없다.
        if not self._config.is_master:
            raise ValueError(
                '현재 PC는 연동 슬레이브이므로 그룹 실행을 시작할 수 없습니다. '
                '마스터 PC에서 시작하세요'
            )
        request = request or {}
        run_mode = str(request.get('run_mode') or 'continuous').strip().lower()
        repeat_mode = str(request.get('repeat_mode') or 'reinitialize').strip().lower()
        try:
            dwell_sec = float(request.get('dwell_sec') or 0.0)
        except (TypeError, ValueError) as exc:
            raise ValueError('그룹 대기 시간은 숫자여야 합니다') from exc
        try:
            target_cycle_count = int(request.get('target_cycle_count') or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError('목표 정지 회차가 올바르지 않습니다') from exc
        if target_cycle_count < 0:
            raise ValueError('목표 정지 회차는 0 이상이어야 합니다')
        if run_mode not in {'once', 'continuous'}:
            raise ValueError('그룹 실행 방식은 1회 또는 연속이어야 합니다')
        if repeat_mode not in {'direct', 'dwell', 'reinitialize', 'dwell_reinitialize'}:
            raise ValueError('지원하지 않는 그룹 회차 사이 동작입니다')
        # 옛 direct·dwell 은 초기 위치를 거치게 · 수정 목록 112 라 (사용자 결정 2026-10-13)
        repeat_mode = {'direct': 'reinitialize', 'dwell': 'dwell_reinitialize'}.get(repeat_mode, repeat_mode)
        if dwell_sec < 0.0:
            raise ValueError('그룹 대기 시간은 0초 이상이어야 합니다')
        if repeat_mode not in {'dwell', 'dwell_reinitialize'}:
            dwell_sec = 0.0
        sync_mode = normalize_group_sync_mode(request.get('sync_mode'))
        # 초기 위치 이동 시간 · 없거나 0 이면 PC마다 조인트 매핑 값 · 2026-10-12
        try:
            initial_move_time_sec = float(request.get('initial_move_time_sec') or 0.0)
        except (TypeError, ValueError) as exc:
            raise ValueError('초기 위치 이동 시간은 숫자여야 합니다') from exc
        if initial_move_time_sec < 0.0:
            raise ValueError('초기 위치 이동 시간은 0초 이상이어야 합니다')
        # 누가 시작했나 · 사람(재생 화면)이면 수동 PC 도 넣는다 · 스케줄이면 스케줄 PC 만 · 수정 목록 122
        started_by = normalize_started_by(request.get('started_by'))
        # 구간 재생 · 모든 PC 가 제 재생 목록 1번을 같은 시각으로 · 스케줄이 켠 그룹은 늘 통째로 · 2026-10-16
        segment_start_sec, segment_end_sec = (
            (0.0, 0.0) if started_by == STARTED_BY_SCHEDULE else motion_segment.parse(request)
        )
        with self._lock:
            if self._duplicate_pc_boot_id:
                raise ValueError('중복 PC ID를 수정하고 연동 서비스를 재시작하세요')
            blocked_by_master = self._multiple_master_block()
            if blocked_by_master:
                raise ValueError(blocked_by_master)
            recovered_disconnect = False
            if self._coordination_error.get('active'):
                # 참가 PC 통신 단절은 **빠진 PC 를 빼고** 다시 시작하면 풀린다 ·
                # 그 PC 가 돌아올 때까지 매장 전체가 서 있지 않게 · 수정 목록 30
                if self._coordination_error.get('code') not in self._NON_BLOCKING_GROUP_ERRORS:
                    raise ValueError(
                        '그룹 동기화 오류를 확인한 후 다시 실행하세요: '
                        f'{self._coordination_error.get("message") or "확인 필요"}'
                    )
                # 끊긴 PC 를 뺀 새 실행이 나가면 닫는다 · 다중 마스터 · 중복 ID 표시는 원인이 풀릴 때까지 둔다 · M
                recovered_disconnect = (
                    self._coordination_error.get('code') == 'GROUP_PARTICIPANT_DISCONNECTED'
                )
            # 마스터 자기 모터 문제(서보 알람 · 스케줄이 알려 준 이유)는 그룹을 막지 않는다 · 진행만 하고 빠진다 ·
            # 나으면 회차 경계에서 스스로 들어간다(`_self_dropped_ids`) · 전에는 「이 PC의 Servo 알람을 확인하세요」 로
            # 그룹 전체가 시작하지 못했다 · 끊김 시험 H
            sit_out = str(request.get('coordinator_sits_out') or '').strip()[:200]
            alarm_grade = self._local_alarm_grade()
            if alarm_grade > 0 and not sit_out:
                sit_out = f'현재 PC 서보 알람 {alarm_grade}등급'
            participants, excluded = self._select_participants(
                participants_override, started_by=started_by, sit_out=sit_out,
            )
            aligned = self._align_start_with_old_runs(request, excluded)
            if aligned is not None:
                return aligned
            if not participants:
                # 바쁜 마스터만 남았다 · 시작 전에 거절한다 · 취소 · 잠금 없음 · 수정 목록 136 ①
                refusal = '그룹 시작 불가: 참여 가능한 PC가 없습니다. ' + start_summary(participants, excluded)
                self._remember_start_failure(refusal, code='GROUP_START_NOT_READY')
                raise ValueError(refusal)
            if len(participants) > 8:
                raise ValueError('그룹 실행 참가 PC는 최대 8대입니다')
            execution_id = self._execution.begin(
                self._config.pc_id, participants,
                run_mode=run_mode, repeat_mode=repeat_mode, dwell_sec=dwell_sec,
                target_cycle_count=target_cycle_count,
                initialization_only=initialization_only,
                sync_mode=sync_mode,
                initial_move_time_sec=initial_move_time_sec,
                started_by=started_by,
                coordinator_participates=self._config.pc_id in participants,
                segment_start_sec=segment_start_sec,
                segment_end_sec=segment_end_sec,
            )
            self._execution.excluded = dict(excluded)
            if sit_out and self._config.pc_id not in participants:
                # 나으면 회차 경계에서 스스로 들어간다 · 끊김 시험 H
                self._self_dropped_ids().add(execution_id)
            # 새 시도 · 지난 실패는 스케줄이 이미 읽었다 · 수정 목록 124
            self._last_start_failure = {}
            self._sync_estimators.clear()
            self._sync_sent_samples.clear()
            self._sync_probes.clear()
            self._sync_ready.clear()
            self._sync_next_action = ''
            self._local_sync_offset_ns = 0
            self._trigger_sync_status = {
                'trigger_sync_state': 'idle',
                'trigger_sync_uncertainty_ms': 0.0,
                'trigger_sync_source': 'dds_relative_monotonic',
            }
            command = self._new_command(
                command='prepare', execution_id=execution_id,
                cycle_number=0, participants=participants,
                repeat_mode=repeat_mode, dwell_sec=dwell_sec,
                target_cycle_count=target_cycle_count,
                initialization_only=initialization_only,
                run_mode=run_mode,
                sync_mode=sync_mode,
                initial_move_time_sec=initial_move_time_sec,
                segment_start_sec=segment_start_sec,
                segment_end_sec=segment_end_sec,
            )
            self._execution.pending_command = 'prepare'
            self._execution.pending_command_id = command.command_id
            self._execution.prepare_command_id = command.command_id
            self._execution.pending_acks.clear()
            self._execution.pending_ack_deadline = (
                time.monotonic() + self._config.prepare_timeout_sec
            )
            self._execution.pending_scheduled_at = 0.0
            self._command_pub.publish(command)
        if recovered_disconnect:
            # 끊긴 PC 를 뺀 새 실행이 나갔다 · 그 오류는 여기서 닫는다 · 수정 목록 30
            self._acknowledge_coordination_error()
        if excluded:
            self._note_excluded(execution_id, excluded, participants, stage='시작')
        return {
            'success': True,
            'message': (
                '그룹 초기 위치 이동 준비 확인 시작'
                if initialization_only else '그룹 실행 준비 확인 시작'
            ) + ' · ' + start_summary(participants, excluded),
            'execution_id': execution_id,
            'started_by': started_by,
            'participants': list(participants),
            'run_mode': run_mode,
            'repeat_mode': repeat_mode,
            'dwell_sec': dwell_sec,
            'sync_mode': sync_mode,
            'initial_move_time_sec': initial_move_time_sec,
            **motion_segment.fields(segment_start_sec, segment_end_sec),
            'initialization_only': initialization_only,
            'excluded': excluded,
        }

    #: 옛 실행 회차 끝을 기다리는 한도 · 넘으면 지금처럼 그 PC 를 빼고 바로 시작 · 끊김 시험 I
    ALIGN_START_MAX_SEC = 1200.0
    ALIGN_START_MARGIN_SEC = 30.0

    def _old_run_holders(self, excluded: Mapping[str, str]) -> Dict[str, float]:
        """「단독 재생 중」 으로 뺀 PC 가운데 사실은 **옛 그룹 실행**을 재생 중인 PC · {PC: 회차 끝까지 s}

        진행 PC 가 회차 중간에 재시작하면 참가 PC 는 옛 실행을 계속 재생한다(I) · 하트비트에 그 실행 번호가 있다.
        """
        with self._lock:
            mine = self._execution.execution_id
        holders: Dict[str, float] = {}
        for pc_id, reason in dict(excluded or {}).items():
            if reason != SOLO_BUSY_REASON:
                continue
            member = self._registry.member(pc_id)
            held = str(getattr(member, 'execution_id', '') or '') if member is not None else ''
            if not held or held == mine:
                continue
            duration = float(getattr(member, 'motion_duration_sec', 0.0) or 0.0)
            elapsed = float(getattr(member, 'motion_elapsed_sec', 0.0) or 0.0)
            if duration <= 0.0:
                continue
            holders[pc_id] = max(duration - elapsed, 0.0)
        return holders

    def _align_start_with_old_runs(
        self, request: Mapping[str, Any], excluded: Mapping[str, str],
    ) -> Optional[Dict[str, Any]]:
        """옛 실행을 재생 중인 PC 가 있으면 그 회차 끝에 맞춰 시작하도록 미룬다 · 미뤘으면 답 · 끊김 시험 I

        사용자 2026-11-08 「마스터 재시작돼도 슬레이브는 계속 재생」 · 전에는 새로 뜬 진행 PC 가 그 PC 들을
        「단독 재생 중」 으로 빼고 바로 시작해, 그 PC 들은 회차를 마친 뒤 새 실행의 다음 경계까지(최대 1회차) 섰다 ·
        이제 그 PC 들의 회차 끝(하트비트의 진행 · 전체 시간)까지 진행 PC 만 기다렸다가 다 같이 시작한다 ·
        회차 끝에서는 그 PC 들이 장벽에 서 있어(단독 재생 아님) 새 실행에 들어가고, 옛 실행은 그 자리에서 놓는다.
        """
        if request.get('_aligned'):
            return None
        holders = {
            pc_id: remaining for pc_id, remaining in self._old_run_holders(excluded).items()
            if remaining <= self.ALIGN_START_MAX_SEC
        }
        if not holders:
            return None
        wait = max(holders.values())
        pending = getattr(self, '_aligned_start', None)
        if not pending:
            self._aligned_start = {
                'request': {**dict(request), '_aligned': True},
                'holders': tuple(sorted(holders)),
                'deadline': time.monotonic() + wait + self.ALIGN_START_MARGIN_SEC,
            }
            self._warn(
                '그룹 시작 · 옛 실행을 재생 중인 PC ' + ', '.join(sorted(holders))
                + f' · 회차 끝(약 {wait:.0f} s)에 맞춰 다 같이 시작'
            )
        return {
            'success': True, 'deferred': True, 'aligned_start': True,
            'holders': sorted(holders), 'wait_sec': round(wait, 1),
            'message': f'이전 실행을 재생 중인 PC의 회차 종료(약 {wait:.0f}초)에 맞춰 시작',
        }

    def _drive_aligned_start(self) -> None:
        """미룬 시작 · 기다리던 PC 가 모두 회차 끝(또는 안 보임 · 한도)이면 시작 · 끊김 시험 I"""
        pending = getattr(self, '_aligned_start', None)
        if not pending:
            return
        now = time.monotonic()
        waiting = []
        for pc_id in pending.get('holders') or ():
            member = self._registry.member(pc_id)
            if member is None or self._registry.status(pc_id) == 'offline':
                continue
            if solo_busy(member.motion_phase) and str(member.execution_id or ''):
                waiting.append(pc_id)
        if waiting and now < float(pending.get('deadline') or 0.0):
            return
        self._aligned_start = None
        request = dict(pending.get('request') or {})

        def start() -> None:
            try:
                result = self._start_group_execution(request=request)
                self.get_logger().info(f'맞춰 둔 그룹 시작 · {result.get("message") or "시작"}')
            except ValueError as exc:
                self._warn(f'맞춰 둔 그룹 시작 실패 · {exc}')

        threading.Thread(target=start, daemon=True).start()

    def _select_participants(
        self, participants_override: Optional[tuple[str, ...]] = None,
        *, started_by: str = STARTED_BY_SCHEDULE, log: bool = True, sit_out: str = '',
    ) -> tuple[tuple[str, ...], Dict[str, str]]:
        """이번 실행에 들어갈 PC · **지금 정상인 PC 만** · 수정 목록 30

        전에는 기억하는 참가 PC 가 하나라도 비정상이면 시작을 거절했다 ·
        어제 참가했던 PC 1대가 안 켜지면 매장 전체가 1분마다 실패만 했다.
        이제는 빼고 나머지로 시작한다 · 뺀 PC 와 이유를 돌려준다(화면·기록).

        명단(`required_peers`)이 있으면 명단 = 와야 할 PC · 명단 밖은 「미등록」 으로
        빼고, 명단에 있는데 안 보이면 「미접속」 으로 적는다. 명단이 없으면
        참가한 PC 전부가 후보다(옛 동작).
        """
        me = self._config.pc_id
        roster = {
            str(pc_id) for pc_id in (self._config.required_peers or ())
            if str(pc_id) and str(pc_id) != me
        }
        candidates = set(participants_override or self._registry.joined())
        candidates.discard(me)
        excluded: Dict[str, str] = {}
        if roster:
            for pc_id in sorted(candidates - roster):
                excluded[pc_id] = '미등록'
            candidates &= roster
            for pc_id in sorted(roster - candidates):
                excluded[pc_id] = '미접속'
        # 규칙은 `participant_rules` 하나 · 시작 · 미리 보기 · 복귀가 같다 · 수정 목록 122
        for pc_id in sorted(candidates):
            reason = exclusion_reason(
                self._registry.member(pc_id), self._registry.status(pc_id),
                protocol_version=GROUP_PROTOCOL_VERSION, started_by=started_by,
            )
            if reason:
                excluded[pc_id] = reason
        # 마스터 자신도 같은 눈으로 본다 · 단독 재생 · 사람 조작 · 준비 안 됨이면 빠지고 진행만 ·
        # 전에는 늘 넣어 제 준비 답에서야 바쁜 것이 보였고 시작이 통째로 취소됐다 · 수정 목록 136 ①
        own = sit_out or self._self_exclusion_reason()
        if own:
            excluded[me] = own
            participants = tuple(sorted(candidates - set(excluded)))
        else:
            participants = tuple(sorted({me, *(candidates - set(excluded))}))
        if excluded and log:
            self.get_logger().warn(
                '그룹 실행 · 뺀 PC · '
                + ', '.join(f'{pc_id}({reason})' for pc_id, reason in sorted(excluded.items()))
                + f' · 참가 {", ".join(participants)}'
            )
        return participants, excluded

    def _self_exclusion_reason(self) -> str:
        """마스터 자신을 그룹에 넣을 수 없는 이유 · 마지막 로컬 상태 한 장으로 · 수정 목록 136 ①"""
        with self._lock:
            status = dict(getattr(self, '_local_status', None) or {})
        return self_exclusion_reason(
            status.get('motion_run_status'), status.get('safety_status'),
            status.get('start_blocker'),
        )

    def _exclude_participants(
        self, reasons: Mapping[str, str], *, allow_coordinator: bool = False,
        left: bool = False, keep_playing: Iterable[str] = (),
    ) -> None:
        """준비 중 거절·무응답 PC 를 빼고 나머지에게 새 참가 목록을 알린다 · 수정 목록 30-6

        `allow_coordinator` · 진행 PC 자신의 준비 거절 · 진행만 하고 빠진다 · 수정 목록 136 ①
        `left` · 도는 중에 웹 서비스가 내려가 빠진 PC(「이 PC 빠짐」) · 남은 PC 로 계속 · 아무도
        안 남으면 그룹만 세운다 · 잠그지 않는다 · 수정 목록 145 ①
        `keep_playing` · 「연락 끊김」(하트비트만 끊김) PC · 장벽에서는 빼되 **풀기를 보내지 않는다** ·
        그 PC 는 제 회차를 계속 돈다 · 돌아오면 회차 경계에서 다시 합친다(`lost`) · 수정 목록 183 ·
        전에는 풀기가 망이 돌아온 순간 도착해 재생 중인 헤드를 세웠다(실물 NY 2026-11-07 15:08)
        """
        keep = {str(pc_id) for pc_id in keep_playing or ()}
        stage = '도는 중' if left else '준비 중'
        with self._lock:
            if not self._execution.execution_id:
                return
            dropped = self._execution.exclude(dict(reasons), allow_coordinator=allow_coordinator)
            if not dropped:
                return
            execution_id = self._execution.execution_id
            now = time.monotonic()
            for pc_id in dropped:
                if pc_id in keep and pc_id != self._config.pc_id:
                    self._execution.lost.setdefault(pc_id, now)
            if keep and all(pc_id in keep for pc_id in dropped):
                stage = '연락 끊김'
            # 뺀 PC 에는 따로 풀라고 알린다 · 잡아 둔 실행·계획을 들고 서 있지 않게 · 진행 PC 자신은 빼고 ·
            # 「연락 끊김」 PC 는 풀지 않는다(재생 계속 · 183)
            releases = [
                self._new_command(
                    command='cancel_before_start',
                    execution_id=execution_id,
                    cycle_number=self._execution.cycle_number,
                    participants=tuple(sorted({self._config.pc_id, pc_id})),
                    command_id=drop_release_command_id(),
                )
                for pc_id in dropped if pc_id != self._config.pc_id and pc_id not in keep
            ]
            empty_reason = ''
            if not self._execution.participants:
                # 아무도 안 남았다(바쁜 마스터만 진행 중이었다 · 혼자 돌던 PC 가 빠졌다) · 뺀 PC 만
                # 풀고 조용히 놓는다 · 잠그지 않는다 · 수정 목록 136 ① · 145 ①
                self._execution.stop_now()
                self._clear_active_execution()
                empty_reason = (
                    ('그룹 실행 정지: 잔여 PC 없음 (잠금 없음) · ' if left else
                     '그룹 시작 취소: 참여 가능한 PC 없음 (잠금 없음) · ')
                    + ', '.join(f'{pc_id}({reasons[pc_id]})' for pc_id in dropped)
                )
            else:
                message = self._new_command(
                    command='update_participants',
                    execution_id=execution_id,
                    cycle_number=self._execution.cycle_number,
                    participants=self._execution.participants,
                )
                remaining = set(self._execution.participants)
                if (
                    self._execution.pending_command == 'prepare'
                    and self._execution.pending_acks >= remaining
                ):
                    # 남은 PC 는 다 답했다 · 준비 확인 끝
                    self._execution.pending_command = ''
                    self._execution.pending_command_id = ''
                    self._execution.pending_ack_deadline = 0.0
                # 빠진 PC 만 기다리던 중이었다 · 남은 PC 가 다 준비됐으면 바로 다음 단계
                start_sync = (
                    self._execution.state == 'preparing'
                    and self._execution.ready >= remaining
                    and not self._sync_next_action
                )
        if empty_reason:
            for release in releases:
                self._command_pub.publish(release)
            self._remember_start_failure(
                empty_reason, code='GROUP_PARTICIPANT_LEFT' if left else 'GROUP_START_NOT_READY',
            )
            self._warn(empty_reason)
            self._note_excluded(
                execution_id, {pc_id: reasons[pc_id] for pc_id in dropped}, (), stage=stage,
            )
            return
        self.get_logger().warn(
            f'그룹 실행 · {stage} 뺀 PC · '
            + ', '.join(f'{pc_id}({reasons[pc_id]})' for pc_id in dropped)
        )
        self._command_pub.publish(message)
        for release in releases:
            self._command_pub.publish(release)
        # 뺀 PC 만 기다리던 장벽을 다시 본다 · 시계 맞추기 · 초기 위치 · 회차 시작 · 회차 완료 ·
        # 회차 초기화 완료 · 풀기 확인 · 30-3 · 145 ①
        step = ''
        with self._lock:
            if self._execution.execution_id == execution_id:
                try:
                    self._complete_trigger_sync_if_ready()
                except ValueError as exc:
                    # 남은 PC 로 맞춤을 끝냈는데 다음 예약을 만들 단계가 아니다 · 빼기는 그대로 · 178
                    self._warn(f'뺀 PC 뒤 시계 맞춤 마무리 실패 · {exc}')
                step = self._execution.settle_after_exclude()
        if step:
            self._continue_after_exclusion(execution_id, step)
        self._note_excluded(
            message.execution_id, {pc_id: reasons[pc_id] for pc_id in dropped},
            tuple(message.participant_ids), stage=stage,
        )
        if start_sync:
            self._begin_trigger_sync('initialize')

    def _continue_after_exclusion(self, execution_id: str, step: str) -> None:
        """뺀 PC 만 기다리던 장벽을 넘긴 뒤 할 일 · 사건이 왔을 때와 같은 길 · 수정 목록 145 ①"""
        with self._lock:
            if self._execution.execution_id != execution_id:
                return
            try:
                if step == 'released':
                    self._execution.stop_now(error=bool(self._execution.release_error))
                    self._clear_active_execution()
                elif step == 'armed':
                    if self._execution.initialization_only:
                        self._finish_group_initialization()
                    else:
                        self._publish_next_start()
                elif step == 'motion_completed':
                    if self._execution.stop_after_cycle or self._execution.run_mode == 'once':
                        self._begin_group_release()
                    else:
                        self._publish_next_cycle()
                elif step == 'cycle_ready':
                    self._publish_next_start()
                elif step == 'independent_stopped':
                    self._begin_group_release()
            except ValueError as exc:
                self._warn(f'뺀 PC 뒤 다음 단계 실패 · {step} · {exc}')

    def _self_dropped_ids(self) -> set:
        """진행 PC 가 제 자신만 뺀 실행 · 진행은 계속 · 늦게 잡힌 제 로컬 예약만 세운다 · 수정 목록 178"""
        ids = getattr(self, '_self_dropped_execution_ids', None)
        if ids is None:
            ids = self._self_dropped_execution_ids = set()
        return ids

    def _drop_member_only(self, reasons: Mapping[str, str], *, rejoinable: bool = False) -> None:
        """한 PC 의 문제는 그 PC 만 뺀다 · 나머지는 계속 돈다 · 잠그지 않는다 · 수정 목록 178

        사용자 결정 2026-11-08 · 「과부하든 뭐든 그 헤드만 정지 · 재생은 최대한 · Wi-Fi 가 한 번씩
        끊겨도 운영 · 재생은 되게」 · 전에는 한 PC 의 재생 오류 · 하트비트 3 s 끊김 · 시작 어긋남 ·
        보고 늦음이 모두 그룹 전체를 세우고 GROUP_PARTICIPANT_FAILURE 2등급으로 잠갔다(실물 NY
        2026-11-07 08:22 · 08:47 · 09:35 · 사람이 「그룹 오류 해제」 를 눌러야 스케줄이 다시 돌았다).

        - 진행 PC · 그 PC 를 참가자에서 뺀다(`_exclude_participants` · 남은 PC 로 장벽을 넘긴다) ·
          진행 PC 자신이면 진행만 하고 빠진다 · 아무도 안 남으면 조용히 선다
        - 참가 PC · 이 PC 자신의 문제만 다룬다(스스로 빠짐) · 다른 PC 의 문제는 진행 PC 가 정한다
        빠진 PC 는 정상이 되면 회차 경계에서 다시 들어온다(`_manage_rejoiners`).
        `rejoinable` 은 이 PC 자신이 빠질 때만 쓴다(`_leave_group_execution`).
        """
        me = self._config.pc_id
        reasons = {
            str(pc_id): str(reason or '확인 필요')
            for pc_id, reason in dict(reasons or {}).items() if str(pc_id)
        }
        if not reasons:
            return
        if me in reasons:
            self._leave_group_execution(reasons.pop(me), rejoinable=rejoinable)
        if not reasons:
            return
        with self._lock:
            coordinator = bool(
                self._execution.execution_id
                and self._execution.coordinator_id == me
            )
        if coordinator:
            self._exclude_participants(reasons, left=True)

    def _leave_group_execution(
        self, reason: str, *, rejoinable: bool = False, park_after: bool = False,
    ) -> None:
        """이 PC 만 그룹 실행에서 빠지고 제 모터를 세운다 · 나머지는 계속 · 수정 목록 178

        진행 PC 면 제 자신을 참가자에서 빼고 진행은 계속한다 · 참가 PC 면 진행 PC 에 「빠짐」 사건을
        보내고 쥔 실행을 놓는다(웹 다시 시작 때와 같은 길 · `_local_bridge_leaving`) · 제 모터 정지는
        로컬 웹으로 · 웹이 막혀 있으면 실패할 수 있어 기다리지 않는다(웹 쪽 역감시가 세운다).

        `rejoinable` · 스스로 잇기 실패 · 장벽에서 오래 기다림 · 웹 끊김(잠그지 않는 일시 사유 · 145 ②)처럼
        **이 PC 사정으로** 놓았을 때 · 그 실행의 복귀 권유(`join`)는 받는다(181 과 같은 표시) · 사람이 뺀 것 ·
        웹 재시작 · 모터 문제는 그대로 안 받는다 · 진짜 정지(`stop_now`)가 오면 표시가 지워진다 · 끊김 시험 C ·
        웹 끊김은 끊김 시험 Q · 실물 NY 2026-11-08 19:30 floating4(마스터가 하트비트로 먼저 빼며 보낸 풀기가 늦게 와서 우연히
        풀렸다 · 그게 없으면 운영 끝까지 서 있었다)

        `park_after` · 세운 뒤 운영 종료와 같은 기준점 주차 → 서보 OFF(`schedule_end`) · 진행 PC 없이 운영시간이
        끝났을 때 · 끊김 시험 P
        """
        me = self._config.pc_id
        reason = str(reason or '').strip()[:160] or '확인 필요'
        with self._lock:
            execution_id = self._execution.execution_id
            coordinator = self._execution.coordinator_id == me
            participating = me in self._execution.participants
            joining = self._execution.join_cycle > 0
            cycle_number = self._execution.cycle_number
        if not execution_id:
            return
        if coordinator:
            if participating:
                with self._lock:
                    self._self_dropped_ids().add(execution_id)
                self._exclude_participants({me: reason}, allow_coordinator=True, left=True)
        else:
            if participating or joining:
                self._publish_runtime_event(
                    PARTICIPANT_LEFT_EVENT, execution_id, cycle_number,
                    success=True, message_text=reason,
                )
            with self._lock:
                if self._execution.execution_id == execution_id:
                    self._cancelled_execution_ids.add(execution_id)
                    if rejoinable:
                        self._drop_released().add(execution_id)
                    self._execution.stop_now()
                    self._clear_active_execution()
        if participating or joining:
            threading.Thread(
                target=self._stop_own_motion_quietly, args=(execution_id, reason),
                kwargs={'park_after': park_after}, daemon=True,
            ).start()
        self._warn(f'{me} 만 그룹에서 빠짐 · {reason} · 나머지 PC 는 계속')

    def _stop_own_motion_quietly(self, execution_id: str, reason: str, *, park_after: bool = False) -> None:
        """빠진 이 PC 의 재생만 세운다 · 그룹 명령은 보내지 않는다 · 수정 목록 178"""
        result = self._call_local_control({
            'command': 'stop_now',
            'execution_id': execution_id,
            'network_operation_id': f'self-drop-{uuid.uuid4().hex}',
        }, timeout_sec=3.0)
        if not result.get('success') and not result.get('skipped'):
            self._warn(
                f'빠진 PC 제 재생 정지 요청 실패 · {reason} · '
                f'{result.get("message") or "응답 없음"} · 웹 역감시가 세움'
            )
        if park_after:
            # 진행 PC 의 운영 종료 주차(`_broadcast_idle_park`)와 같은 로컬 명령 · 브리지가 스케줄 모드 ·
            # 알람 · 서보 켜짐을 다시 본다 · 끊김 시험 P
            parked = self._call_local_control({
                'command': 'stop_after_cycle',
                'execution_id': '',
                'network_operation_id': f'self-park-{uuid.uuid4().hex}',
                'reason': SCHEDULE_END_REASON,
            })
            self._warn(f'진행 PC 없이 운영 종료 · 기준점 주차 → 서보 OFF · {parked.get("message") or "응답 없음"}')

    def _local_bridge_leaving(self, reason: str) -> Dict[str, Any]:
        """이 PC 의 웹 서비스가 내려간다 · 이 PC 만 그룹 실행에서 뺀다 · 수정 목록 145 ①

        웹 서비스(motion-control)가 멈추기 직전에 알린다 · 「프로그램 다시 시작」 · SIGTERM ·
        `systemctl --user restart motion-control` · 전에는 알림 없이 사라져 연동 노드가 「로컬 Web Bridge
        상태 수신 중단」 으로 보고 그룹 전체를 세우고 GROUP_PARTICIPANT_FAILURE 2등급으로 잠갔다(실물 V-28 ④).

        - 진행 PC · 제 자신을 참가자에서 뺀다(뺀 PC 와 같은 길) · 다른 PC 가 남으면 그대로 돌고 이 PC 는
          진행만 한다(연동 서비스는 따로라 살아 있다) · 아무도 안 남으면 그룹만 세운다 · 잠그지 않는다
        - 참가 PC · 진행 PC 에 「빠짐」 사건을 보내고 쥔 실행을 놓는다 · 진행 PC 가 그 PC 만 뺀다

        이 PC 의 재생을 세우는 일은 웹 서비스가 한다(「프로그램 다시 시작」 의 정지 · 서비스 종료) ·
        여기서 웹을 다시 부르지 않는다(내려가는 중이라 답이 없다).
        """
        reason = str(reason or '').strip()[:120] or '웹 재시작'
        pc_id = self._config.pc_id
        with self._lock:
            execution_id = self._execution.execution_id
            coordinator = self._execution.coordinator_id == pc_id
            participating = pc_id in self._execution.participants
            joining = self._execution.join_cycle > 0
            cycle_number = self._execution.cycle_number
        if not execution_id:
            return {
                'success': True, 'left': False, 'still_coordinating': False,
                'message': f'{reason}: 진행 중인 그룹 실행 없음',
            }
        if coordinator:
            if participating:
                self._exclude_participants(
                    {pc_id: reason}, allow_coordinator=True, left=True,
                )
            with self._lock:
                still = bool(
                    self._execution.execution_id == execution_id
                    and self._execution.participants
                )
            message = (
                f'{pc_id} 제외({reason}): 나머지 PC로 그룹 계속, 현재 PC는 진행 역할만 수행'
                if still else
                f'{pc_id} 제외({reason}): 잔여 PC 없음, 그룹 정지 (잠금 없음)'
            )
            self._warn(message)
            return {
                'success': True, 'left': participating, 'still_coordinating': still,
                'message': message,
            }
        if participating or joining:
            # 진행 PC 가 이 사건을 「정지」 사건보다 먼저 받는다(같은 발행자 · 순서 보장) · 그래서 이 PC 의
            # 정지가 「참가 PC 먼저 정지 · 전체 풀기」 로 읽히지 않는다
            self._publish_runtime_event(
                PARTICIPANT_LEFT_EVENT, execution_id, cycle_number,
                success=True, message_text=reason,
            )
        with self._lock:
            if self._execution.execution_id == execution_id:
                # 놓은 실행의 늦은 명령은 거절 사건 없이 버린다
                self._cancelled_execution_ids.add(execution_id)
                self._execution.stop_now()
                self._clear_active_execution()
        message = f'{pc_id} 제외({reason}): 진행 PC에 통보, 나머지 PC 계속'
        self._warn(message)
        return {
            'success': True, 'left': bool(participating or joining),
            'still_coordinating': False, 'message': message,
        }

    def _note_excluded(
        self, execution_id: str, excluded: Mapping[str, str],
        participants: tuple[str, ...], *, stage: str,
    ) -> None:
        """뺀 PC 를 이 PC 웹의 「모터 동작 로그」 에 남긴다 · 원격에서도 본다 · 수정 목록 30-2

        그룹 알람(`GroupAlarm`)으로는 보내지 않는다 · 알람 표는 PC 마다 한 칸이라
        마스터의 서보 알람을 덮어쓰거나 지운다 · 기록이 목적이니 모터 동작 로그로 ·
        웹 응답을 기다리지 않게 따로 스레드에서(연동 명령 처리를 막지 않게).
        """
        payload = {
            'command': 'group_note',
            'event_type': 'group_excluded',
            'execution_id': str(execution_id or ''),
            'message': (
                f'그룹 실행 {stage}: 제외 PC '
                + ', '.join(f'{pc_id}({reason})' for pc_id, reason in sorted(excluded.items()))
                + f' · 참가 {", ".join(participants)}'
            ),
            'excluded': dict(excluded),
            'participants': list(participants),
        }

        def send() -> None:
            result = self._call_local_control(payload, timeout_sec=2.0)
            if not result.get('success'):
                self.get_logger().warn(f'운영 로그 기록 실패 · {result.get("message")}')

        threading.Thread(target=send, name='group-note', daemon=True).start()

    # ------------------------------------------------------------------ #
    # 도는 그룹 복귀 · 수정 목록 30-3
    #
    # 빠졌던 PC 가 돌아오면 진행 PC 가 `join` 을 보낸다 · 그 PC 는 계획만 만들고
    # 서 있는다(`join_ready`) · 지금 회차가 끝나 모두가 다음 회차 초기 위치로 갈 때
    # 참가 목록에 넣고(`update_participants`) 같이 초기 위치 → 다음 회차부터 같이 ·
    # 늘 회차 첫 프레임부터 · 다른 PC 를 기다리게 하지 않는다 · 회차 맞춤에서만.
    # ------------------------------------------------------------------ #

    JOIN_PREPARE_TIMEOUT_SEC = 30.0
    JOIN_RETRY_SEC = 30.0
    #: 같은 실행에서 같은 PC 의 복귀가 거듭 실패하면 다음 권유를 두 배씩 미룬다(30 · 60 · 120 … 이 값까지) ·
    #: 「복귀 거절 → 다시 권유 → 또 포기」 를 회차마다 되풀이하지 않게 · 1 시간 조용하면 처음부터 · 수정 목록 187
    JOIN_RETRY_MAX_SEC = 600.0
    JOIN_FAILURE_FORGET_SEC = 3600.0
    #: 복귀하는 쪽 · 합류 확정을 기다리는 한도 = 주기 + 머무름 + 초기 이동 + 여유(장벽 기다림과 같은 셈) ·
    #: 이보다 짧지 않게 · 주기를 모르면(웹 재시작 뒤) 가장 긴 회차(`ALIGN_START_MAX_SEC`)로 · 이 PC 애니메이션이
    #: 그룹에서 가장 긴 것보다 짧을 수 있어 제 계획 길이로는 모자람 · 오래 기다려 잃는 것은 없음 · 전에는 600 s 고정이라
    #: 회차가 920 s 면 경계 전에 포기하고 경계에서 「복귀 거절」 → 다시 권유를 운영 끝까지 되풀이했다 · 수정 목록 187
    JOINER_WAIT_LIMIT_SEC = 600.0
    JOINER_WAIT_MARGIN_SEC = 60.0

    def _member_exclusion_reason(self, pc_id: str) -> str:
        """그룹 실행에 넣을 수 없는 이유 · 비면 넣어도 된다 · 시작과 복귀가 같은 규칙

        복귀도 **그 실행을 누가 시작했나** 를 따른다 · 사람이 켠 그룹이면 수동 PC 도 돌아온다 ·
        스케줄이 켠 그룹이면 스케줄 PC 만 · 수정 목록 122 (라)
        """
        return exclusion_reason(
            self._registry.member(pc_id), self._registry.status(pc_id),
            protocol_version=GROUP_PROTOCOL_VERSION,
            started_by=getattr(self._execution, 'started_by', STARTED_BY_SCHEDULE),
        )

    def _rejoin_open(self) -> bool:
        """지금 도는 실행이 복귀를 받을 수 있나 · 진행 PC · 회차 맞춤 연속 재생이 도는 중"""
        execution = self._execution
        if (
            not execution.execution_id
            or execution.coordinator_id != self._config.pc_id
            or not self._config.is_master
            or execution.sync_mode != GROUP_LOCKSTEP
            or execution.run_mode != 'continuous'
            or execution.initialization_only
            or execution.stop_after_cycle
            or execution.state != 'running'
        ):
            return False
        # 목표 회차가 있으면 다음 회차가 남아 있어야 들어올 수 있다
        return not (
            execution.target_cycle_count
            and execution.cycle_number >= execution.target_cycle_count
        )

    # ------------------------------------------------------------------ #
    # 「연락 끊김」 PC 를 세우지 않고 다시 합치기 · 수정 목록 183
    #
    # 하트비트만 끊긴 PC 는 풀기 없이 뺀다(`lost`) · 그 PC 는 제 회차를 계속 돈다(진행 PC 가 안 보이면
    # 눈금대로 스스로 · 178 ④) · 다시 보이고 하트비트의 실행 번호가 같으면 `join` 을 보낸다 · 그 PC 는
    # 계획을 새로 짓지 않고 그대로 재생하다가(`merging`) 회차 끝 장벽에서 `join_ready` · 진행 PC 는
    # 회차 경계에서 넣는다(`update_participants` · 그 PC 는 진행 PC 의 회차 번호로 맞춤) · 그 PC 의
    # 회차 끝이 곧이면 경계를 잠깐 미뤄(`_hold_for_merging`) 다 같이 시작한다 · 풀기를 받은 PC 는
    # 전처럼 계획을 새로 짓는 복귀(30-3 · 181).
    # ------------------------------------------------------------------ #

    #: 경계에서 돌아오는 PC 를 기다리는 한도 · 초기 이동 시간(작으면 10 s) + 이만큼
    MERGE_HOLD_MARGIN_SEC = 5.0
    #: 참가 PC · 진행 PC 가 보이는데 회차 끝 장벽에서 명령도 합류도 없이 기다리는 최소 한도 · 넘으면 놓는다
    BARRIER_WAIT_MIN_SEC = 600.0
    BARRIER_WAIT_MARGIN_SEC = 60.0
    #: 이 로컬 상태면 그 실행을 「그대로 재생 중」 으로 보지 않는다 · 계획을 새로 짓는 복귀로
    _MERGE_COLD_STATES = frozenset({
        '', 'idle', 'stopped', 'error', 'completed', 'preparing', 'join_ready',
    })
    #: 회차 끝 장벽(제 회차를 끝내고 다음 회차 명령을 기다림)
    _BARRIER_PHASES = frozenset({'group_motion_completed', 'group_join_committed'})
    #: 진행 PC 가 「연락 끊김」 PC 를 다시 합칠 수 있는 실행 단계(1회차 시작 뒤)
    _MERGE_STATES = frozenset({
        'running', 'motion_completed', 'cycle_initializing', 'cycle_ready', 'start_scheduled',
    })

    def _merge_open(self) -> bool:
        """진행 PC · 「연락 끊김」 PC 를 풀지 않고 다시 합칠 수 있는 실행인가 · 회차 맞춤 연속 · 1회차 뒤 · 183

        복귀(`_rejoin_open`)와 같은 조건에 단계만 넓다(도는 중 · 회차 경계 · 회차 초기화 · 시작 예약).
        """
        execution = self._execution
        if (
            not execution.execution_id
            or execution.coordinator_id != self._config.pc_id
            or not self._config.is_master
            or execution.sync_mode != GROUP_LOCKSTEP
            or execution.run_mode != 'continuous'
            or execution.initialization_only
            or execution.stop_after_cycle
            or execution.state not in self._MERGE_STATES
            or execution.cycle_number < 1
        ):
            return False
        return not (
            execution.target_cycle_count
            and execution.cycle_number >= execution.target_cycle_count
        )

    def _merge_candidate(self, pc_id: str) -> bool:
        """풀지 않고 뺀 「연락 끊김」 PC 가 하트비트로 지금 실행을 아직 쥐고 있다고 알리나 · 그러면 세우지
        않고 합친다 · 풀기를 보낸 PC(다른 이유로 뺌)는 아니다 · 183"""
        member = self._registry.member(pc_id)
        execution_id = self._execution.execution_id
        return bool(
            member is not None and execution_id
            and pc_id in (getattr(self._execution, 'lost', None) or {})
            and str(getattr(member, 'execution_id', '') or '') == execution_id
        )

    def _merge_exclusion_reason(self, pc_id: str) -> str:
        """그대로 재생 중인 PC 를 다시 합칠 수 없는 이유 · 복귀와 같은 규칙 · 「단독 재생 중」 만 빼고

        하트비트 `motion_phase` 는 그룹 재생 중에도 `running` 이라 단독 재생으로 읽힌다 · 그 PC 는
        이 실행을 돌고 있다(실행 번호가 같다) · 183
        """
        member = self._registry.member(pc_id)
        if member is not None:
            member = replace(member, motion_phase='')
        return exclusion_reason(
            member, self._registry.status(pc_id),
            protocol_version=GROUP_PROTOCOL_VERSION,
            started_by=getattr(self._execution, 'started_by', STARTED_BY_SCHEDULE),
        )

    def _merge_eta(self, pc_id: str) -> Optional[float]:
        """돌아오는 PC 가 회차 끝 장벽에 닿기까지 몇 초 · 하트비트로 · 모르면(다음 회차를 이미 잡았음) None"""
        member = self._registry.member(pc_id)
        if (
            member is None
            or self._registry.status(pc_id) == 'offline'
            or not self._merge_candidate(pc_id)
        ):
            return None
        phase = str(member.motion_phase or '')
        if phase in self._BARRIER_PHASES or phase == GROUP_CYCLE_FINISHING_PHASE:
            # 장벽 전 틈 · 회차 애니는 끝났다 · 장벽 보고가 곧 · 수정 목록 199
            return 0.0
        duration = float(member.motion_duration_sec or 0.0)
        if phase in {'running', 'verifying'} and duration > 0.0:
            return max(duration - float(member.motion_elapsed_sec or 0.0), 0.0)
        return None

    def _merge_hold_limit_sec(self) -> float:
        """경계를 미룰 수 있는 한도 · 초기 이동 시간 하나 + 여유 · 사용자 2026-11-08 「조금 더 기다려도 동시 시작」

        돌아오는 PC 의 초기 이동 시간은 이 PC 가 모른다 · 상한 = 선택지 중 가장 긴 값(`motion_common.timing` 한 곳) · 수정 목록 205
        """
        initial = float(getattr(self._execution, 'initial_move_time_sec', 0.0) or 0.0)
        return max(initial, INITIAL_MOVE_FALLBACK_SEC) + self.MERGE_HOLD_MARGIN_SEC

    def _merge_pending(self, within_sec: float) -> Dict[str, float]:
        """아직 장벽에 닿지 않았지만 `within_sec` 안에 닿을 돌아오는 PC · {PC: 남은 초} · 락 안에서"""
        pending: Dict[str, float] = {}
        for pc_id, info in self._execution.joining.items():
            if not info.get('warm') or info.get('state') == 'ready':
                continue
            eta = self._merge_eta(pc_id)
            if eta is not None and eta <= within_sec:
                pending[pc_id] = eta
        return pending

    def _hold_for_merging(self) -> bool:
        """회차 경계 · 돌아오는 PC 의 회차 끝이 곧이면 회차 초기화를 잠깐 미룬다 · 참이면 미룸 · 183

        같이 시작하는 것이 빨리 시작하는 것보다 먼저(사용자 2026-11-08) · 한도는 초기 이동 시간 하나 +
        여유 · 넘으면 그 PC 없이 가고 다음 경계에 넣는다 · 회차 눈금은 늦어진 만큼 10 s 단위로 늘 수 있다.
        """
        with self._lock:
            execution = self._execution
            if not execution.execution_id or execution.state != 'motion_completed':
                return False
            key = (execution.execution_id, int(execution.cycle_number))
            hold = getattr(self, '_merge_hold', None) or {}
            if hold.get('key') == key:
                return not hold.get('done')
            limit = self._merge_hold_limit_sec()
            pending = self._merge_pending(limit)
            if not pending:
                self._merge_hold = {'key': key, 'done': True}
                return False
            now = time.monotonic()
            self._merge_hold = {'key': key, 'done': False, 'until': now + limit, 'since': now}
        self.get_logger().info(
            f'그룹 회차 경계 · 돌아오는 PC 를 기다림(최대 {limit:.0f} s) · '
            + ', '.join(f'{pc_id} 회차 끝까지 {eta:.1f} s' for pc_id, eta in sorted(pending.items()))
        )
        return True

    def _drive_merge_hold(self) -> None:
        """미룬 회차 경계 · 돌아오는 PC 가 장벽에 닿았거나 한도가 지나면 이어 간다 · 183"""
        with self._lock:
            hold = getattr(self, '_merge_hold', None) or {}
            if not hold or hold.get('done'):
                return
            execution = self._execution
            key = (execution.execution_id, int(execution.cycle_number))
            if hold.get('key') != key or execution.state != 'motion_completed':
                hold['done'] = True
                return
            now = time.monotonic()
            remaining = float(hold.get('until') or now) - now
            if remaining > 0.0 and self._merge_pending(remaining):
                return
            hold['done'] = True
            waited = now - float(hold.get('since') or now)
            late = sorted(
                pc_id for pc_id, info in execution.joining.items()
                if info.get('warm') and info.get('state') != 'ready'
            )
            stop = bool(execution.stop_after_cycle or execution.run_mode == 'once')
        self.get_logger().info(
            f'그룹 회차 경계 · {waited:.1f} s 기다림 끝'
            + (f' · {", ".join(late)} 없이 진행(다음 경계에 합침)' if late else '')
        )
        with self._lock:
            if stop:
                self._begin_group_release()
            else:
                self._publish_next_cycle_initialization()

    def _manage_rejoiners(self) -> None:
        """진행 PC · 돌아온 PC 에 복귀를 권하고, 늦거나 끊긴 복귀는 접는다"""
        now = time.monotonic()
        invites = []
        drops: Dict[str, str] = {}
        self_rejoin = False
        me = self._config.pc_id
        with self._lock:
            if (
                not self._execution.execution_id
                or self._execution.coordinator_id != self._config.pc_id
            ):
                return
            for pc_id, info in list(self._execution.joining.items()):
                if pc_id != self._config.pc_id and self._registry.status(pc_id) == 'offline':
                    drops[pc_id] = '복귀 중 통신 단절'
                elif info.get('warm') and not self._merge_candidate(pc_id):
                    # 그대로 재생하던 PC 가 실행을 놓았다 · 다음엔 계획을 새로 짓는 복귀로 · 183
                    drops[pc_id] = '복귀 중 해당 PC 실행 이탈'
                elif (
                    info.get('state') == 'preparing'
                    and now - float(info.get('since') or now) > self.JOIN_PREPARE_TIMEOUT_SEC
                ):
                    drops[pc_id] = '복귀 준비 응답 없음'
            cold_open = self._rejoin_open()
            if cold_open or self._merge_open():
                me = self._config.pc_id
                roster = {
                    str(pc_id) for pc_id in (self._config.required_peers or ())
                    if str(pc_id) and str(pc_id) != me
                }
                pool = roster or set(self._registry.joined())
                pool -= set(self._execution.participants)
                pool -= set(self._execution.joining)
                pool -= set(drops)
                pool.discard(me)
                retry = getattr(self, '_join_retry_after', {})
                # 진행 PC 자신이 빠졌다(제 오류 · 알람 · 늦음 · 수정 목록 178) · 정상이 되면 저도 돌아온다 ·
                # 명령을 DDS 로 보내지 않고 제 로컬 웹에 바로(`_begin_self_rejoin`)
                self_rejoin = bool(
                    cold_open
                    and self._execution.execution_id in self._self_dropped_ids()
                    and me not in self._execution.participants
                    and me not in self._execution.joining
                    and me not in drops
                    and retry.get(me, 0.0) <= now
                    and not self._self_exclusion_reason()
                    and self._local_alarm_grade() <= 0
                )
                if self_rejoin:
                    self._execution.joining[me] = {'state': 'preparing', 'since': now}
                for pc_id in sorted(pool):
                    # 그 실행을 아직 쥔 PC(「연락 끊김」 에서 돌아옴) · 재생을 세우지 않고 합친다 · 도는 중이
                    # 아니어도(회차 경계 · 초기화 · 시작 예약) 권한다 · 183
                    warm = self._merge_candidate(pc_id)
                    if not warm and not cold_open:
                        continue
                    if retry.get(pc_id, 0.0) > now or (
                        self._merge_exclusion_reason(pc_id) if warm
                        else self._member_exclusion_reason(pc_id)
                    ):
                        continue
                    self._execution.joining[pc_id] = (
                        {'state': 'preparing', 'since': now, 'warm': True} if warm
                        else {'state': 'preparing', 'since': now}
                    )
                    invites.append(self._new_command(
                        command='join',
                        execution_id=self._execution.execution_id,
                        cycle_number=self._execution.cycle_number,
                        participants=tuple(sorted({me, pc_id})),
                        repeat_mode=self._execution.repeat_mode,
                        dwell_sec=self._execution.dwell_sec,
                        target_cycle_count=self._execution.target_cycle_count,
                        run_mode=self._execution.run_mode,
                        sync_mode=self._execution.sync_mode,
                        initial_move_time_sec=self._execution.initial_move_time_sec,
                        segment_start_sec=self._execution.segment_start_sec,
                        segment_end_sec=self._execution.segment_end_sec,
                    ))
        for pc_id, reason in drops.items():
            self._drop_joiner(pc_id, reason)
        if self_rejoin:
            threading.Thread(target=self._begin_self_rejoin, daemon=True).start()
        for command in invites:
            joiner = next(pc for pc in command.participant_ids if pc != self._config.pc_id)
            self.get_logger().info(f'그룹 복귀 준비 · {joiner} · 회차 {command.cycle_number} 끝나면 합류')
            self._command_pub.publish(command)

    def _begin_self_rejoin(self) -> None:
        """빠졌던 진행 PC 자신의 복귀 준비 · 제 로컬 웹에 바로 · 수정 목록 178

        다른 PC 는 `join` 명령을 받아 `_accept_rejoin` 으로 한다 · 진행 PC 는 그 길을 쓰면 제 실행
        기록을 참가 PC 의 것으로 덮어쓴다 · 그래서 로컬 요청만 같은 모양으로 보낸다 · 준비가 끝나면
        로컬 상태가 `group_join_ready` → `join_ready` 사건 → 경계에서 `_admit_ready_joiners`.
        """
        me = self._config.pc_id
        with self._lock:
            execution_id = self._execution.execution_id
            if not execution_id or me not in self._execution.joining:
                return
            payload = {
                'command': 'group_join',
                'execution_id': execution_id,
                'join_cycle_number': int(self._execution.cycle_number),
                'network_operation_id': f'self-rejoin-{uuid.uuid4().hex}',
                'repeat_mode': self._execution.repeat_mode,
                'dwell_sec': self._execution.dwell_sec,
                'initialization_only': False,
                'run_mode': self._execution.run_mode,
                'sync_mode': self._execution.sync_mode,
                'target_cycle_count': self._execution.target_cycle_count,
                'initial_move_time_sec': self._execution.initial_move_time_sec,
                **self._segment_fields(),
            }
        result = self._local_readiness()
        if result.get('success'):
            result = self._call_local_control(payload)
        if result.get('success'):
            self.get_logger().info(f'그룹 복귀 준비 · {me}(진행 PC 자신) · 회차 끝나면 합류')
            return
        self._drop_joiner(me, f'복귀 준비 실패: {result.get("message") or "로컬 준비 실패"}')

    def _note_join_failure(self, pc_id: str) -> float:
        """진행 PC · 그 PC 의 복귀 실패를 센다 · 다음 권유까지 기다릴 시간(30 s 에서 두 배씩) · 잠금 안에서 · 187"""
        now = time.monotonic()
        execution_id = self._execution.execution_id
        failures = getattr(self, '_join_failures', None)
        if failures is None:
            failures = self._join_failures = {}
        count, last = failures.get((execution_id, pc_id), (0, 0.0))
        if now - last > self.JOIN_FAILURE_FORGET_SEC:
            count = 0
        count += 1
        failures[(execution_id, pc_id)] = (count, now)
        delay = min(self.JOIN_RETRY_SEC * (2 ** (count - 1)), self.JOIN_RETRY_MAX_SEC)
        retry = getattr(self, '_join_retry_after', None)
        if retry is None:
            retry = self._join_retry_after = {}
        retry[pc_id] = now + delay
        return delay

    def _drop_joiner(self, pc_id: str, reason: str) -> None:
        """복귀를 접는다 · 그 PC 는 계획을 버리고 다음 기회(30초 뒤)를 기다린다"""
        with self._lock:
            info = self._execution.joining.pop(pc_id, None)
            if info is None or not self._execution.execution_id:
                return
            delay = self._note_join_failure(pc_id)
            self._execution.excluded[pc_id] = reason
            warm = bool(info.get('warm')) and pc_id != self._config.pc_id
            if warm:
                # 그대로 재생하던 PC · 풀기를 보내지 않는다 · 재생 계속 · 다음 기회에 다시 · 183
                execution_id = self._execution.execution_id
                participants = tuple(self._execution.participants)
                message = None
            elif pc_id == self._config.pc_id:
                # 진행 PC 자신의 복귀 · 도는 실행을 풀면 안 된다 · 제 로컬 계획만 버린다 · 수정 목록 178
                execution_id = self._execution.execution_id
                participants = tuple(self._execution.participants)
                message = None
            else:
                message = self._new_command(
                command='cancel_before_start',
                execution_id=self._execution.execution_id,
                cycle_number=self._execution.cycle_number,
                    participants=tuple(sorted({self._config.pc_id, pc_id})),
                    command_id=drop_release_command_id(),
                )
                participants = tuple(self._execution.participants)
                execution_id = self._execution.execution_id
        self.get_logger().warn(
            f'그룹 복귀 접음 · {pc_id} · {reason}' + (' · 풀지 않음(재생 계속)' if warm else '')
            + f' · 다음 권유 {delay:.0f} s 뒤'
        )
        if warm:
            pass
        elif message is None:
            threading.Thread(
                target=self._call_local_control,
                args=({
                    'command': 'group_cancel',
                    'execution_id': execution_id,
                    'network_operation_id': f'self-rejoin-drop-{uuid.uuid4().hex}',
                },),
                daemon=True,
            ).start()
        else:
            self._command_pub.publish(message)
        self._note_excluded(execution_id, {pc_id: reason}, participants, stage='복귀 중')

    def _admit_ready_joiners(self) -> None:
        """회차 초기화 직전 · 준비가 끝난 복귀 PC 를 참가 목록에 넣는다"""
        with self._lock:
            self._execution.admitted = set()
            ready = [
                pc_id for pc_id, info in self._execution.joining.items()
                if info.get('state') == 'ready'
                and not (
                    self._self_exclusion_reason() or self._local_alarm_grade() > 0
                    if pc_id == self._config.pc_id
                    else self._merge_exclusion_reason(pc_id) if info.get('warm')
                    else self._member_exclusion_reason(pc_id)
                )
            ]
            if not ready or self._execution.stop_after_cycle:
                return
            added = self._execution.admit(ready)
            if not added:
                return
            message = self._new_command(
                command='update_participants',
                execution_id=self._execution.execution_id,
                cycle_number=self._execution.cycle_number,
                participants=self._execution.participants,
            )
            next_cycle = self._execution.cycle_number + 1
            execution_id = self._execution.execution_id
            participants = tuple(self._execution.participants)
        self.get_logger().info(f'그룹 복귀 · {", ".join(added)} · {next_cycle}회차부터 합류')
        self._command_pub.publish(message)
        if self._config.pc_id in added:
            # 진행 PC 자신의 합류 확정 · 다른 PC 는 `update_participants` 를 받고 스스로 한다 · 수정 목록 178
            committed = self._call_local_control({
                'command': 'group_join_commit',
                'execution_id': execution_id,
                'cycle_number': next_cycle - 1,
                'network_operation_id': message.command_id,
            }, timeout_sec=2.0)
            if committed.get('success'):
                with self._lock:
                    self._self_dropped_ids().discard(execution_id)
            else:
                self._exclude_participants(
                    {self._config.pc_id: '복귀 합류 확정 실패: '
                     + str(committed.get('message') or '응답 없음')},
                    allow_coordinator=True, left=True,
                )
        self._note_group(
            execution_id, 'group_rejoined',
            f'그룹 복귀: {", ".join(added)}, {next_cycle}회차부터 합류 (참가 {", ".join(participants)})',
            {'joined': list(added), 'participants': list(participants), 'cycle': next_cycle},
        )

    def _accept_rejoin(self, message: GroupCommand, participants: tuple[str, ...]) -> None:
        """복귀하는 쪽 · 계획만 만들고 서 있는다 · 합류는 진행 PC 가 확정한다

        그 실행을 아직 재생 중이면(「연락 끊김」 에서 돌아옴) 계획을 새로 짓지 않고 그대로 재생하다가
        회차 끝에서 합친다(`_accept_merge` · 183).
        """
        if self._accept_merge(message, participants):
            return
        # 실행 번호를 다시 쥐기 전에 · 그 뒤 로컬 상태에 남은 옛 정지가 보이기 시작한다 · 끊김 시험 R
        self._rejoin_accepted_wall = time.time()
        self._accept_execution_claim(message, participants)
        with self._lock:
            self._execution.repeat_mode = str(message.repeat_mode or 'direct').strip().lower()
            self._execution.dwell_sec = max(float(message.dwell_sec), 0.0)
            self._execution.initialization_only = False
            self._execution.run_mode = str(message.run_mode or 'continuous').strip().lower()
            self._execution.sync_mode = normalize_group_sync_mode(getattr(message, 'sync_mode', ''))
            self._execution.target_cycle_count = int(getattr(message, 'target_cycle_count', 0) or 0)
            self._execution.initial_move_time_sec = _message_initial_move_time(message)
            (
                self._execution.segment_start_sec, self._execution.segment_end_sec,
            ) = _message_segment(message)
            self._execution.join_cycle = int(message.cycle_number)
            self._execution.join_started = time.monotonic()
            # 새 복귀 · 같은 실행 · 같은 회차의 「준비 끝」 을 다시 낼 수 있게 · 수정 목록 188
            # 전에는 접힌 복귀에서 낸 사건과 열쇠가 같아 다시 안 냈다 · 진행 PC 는 30 s 뒤 「복귀 준비 응답 없음」 ·
            # 그 회차가 끝날 때까지 권유마다 되풀이(실물 NY 11-07 23:22 floating3 · 11-08 19:31 floating4 ·
            # 11-09 00:51 · 00:54 · 00:58 floating3) · 그대로 재생하며 합류(`_accept_merge`)는 이미 지운다
            self._last_local_event_key = ()
        result = self._local_readiness()
        if result.get('success'):
            result = self._call_local_control({
                'command': 'group_join',
                'execution_id': message.execution_id,
                'join_cycle_number': int(message.cycle_number),
                'network_operation_id': message.command_id,
                'repeat_mode': self._execution.repeat_mode,
                'dwell_sec': self._execution.dwell_sec,
                'initialization_only': False,
                'run_mode': self._execution.run_mode,
                'sync_mode': self._execution.sync_mode,
                'target_cycle_count': self._execution.target_cycle_count,
                'initial_move_time_sec': self._execution.initial_move_time_sec,
                **self._segment_fields(),
            })
        if result.get('success'):
            self._publish_event(message, 'join_accepted', True, '복귀 준비 시작')
            return
        self._publish_event(
            message, 'rejected', False, str(result.get('message') or '복귀 준비 실패'),
        )
        with self._lock:
            if self._execution.execution_id == message.execution_id:
                self._execution.stop_now()
                self._clear_active_execution()

    def _merge_possible(self, execution_id: str) -> bool:
        """참가 PC · 그 실행을 지금 그대로 재생 중인가(연동 노드도 로컬 재생도 그 실행 · 끝나지 않음) · 183"""
        with self._lock:
            if not execution_id or self._execution.execution_id != execution_id:
                return False
            if self._execution.join_cycle and not getattr(self._execution, 'merging', False):
                return False      # 계획을 새로 짓는 복귀가 이미 진행 중
            status = (self._local_status or {}).get('motion_run_status')
        status = status if isinstance(status, Mapping) else {}
        return bool(
            status.get('group_execution')
            and str(status.get('execution_id') or '') == execution_id
            and str(status.get('state') or '') not in self._MERGE_COLD_STATES
        )

    def _accept_merge(self, message: GroupCommand, participants: tuple[str, ...]) -> bool:
        """그대로 재생하며 합류 · 참이면 받음 · 수정 목록 183

        진행 PC 가 하트비트 끊김으로 이 PC 를 뺐지만 풀지는 않았다 · 이 PC 는 제 회차를 계속 돌았다 ·
        계획을 새로 짓지 않는다(재생을 세우지 않는다) · 이미 잡아 둔 회차는 마저 돌고 새 회차는 스스로
        잡지 않는다 · 회차 끝 장벽에서 `join_ready`(`_emit_local_runtime_event`) · 진행 PC 가 경계에서
        `update_participants` 로 넣으면 회차 번호를 진행 PC 것으로 맞춘다(`group_join_commit` · `merge`).
        """
        execution_id = str(message.execution_id or '')
        if not self._merge_possible(execution_id):
            return False
        self._accept_execution_claim(message, participants)
        with self._lock:
            if self._execution.execution_id != execution_id:
                return False
            self._execution.merging = True
            self._execution.join_cycle = max(int(message.cycle_number), 1)
            # 회차 하나가 길다(920 s) · 합류 확정 기다림은 회차 끝 장벽에 닿은 뒤부터 잰다(`_enforce_barrier_wait`)
            self._execution.join_started = 0.0
            # 같은 장벽에서 `join_ready` 를 다시 낼 수 있게
            self._last_local_event_key = ()
        self._publish_event(
            message, 'join_accepted', True,
            '재생 유지 및 합류 대기 (회차 종료 시 합류)', state='merging',
        )
        self.get_logger().info(
            f'그룹 다시 합치기 권유 받음 · 재생을 세우지 않음 · 회차 끝에서 합류 · {execution_id}'
        )
        return True

    def _enforce_barrier_wait(self) -> None:
        """참가 PC · 진행 PC 가 보이는데 회차 끝 장벽에서 명령도 합류도 오래 없으면 놓는다 · 수정 목록 183

        전에는 진행 PC 가 다시 보이면 스스로 잇던 회차를 마치고 바로 놓았다(178 ④) · 이제 놓지 않고 진행 PC
        의 합류를 기다린다 · 그래도 한도(주기 · 10 분 가운데 큰 값 + 머무름 + 1 분) 안에 아무것도 없으면 옛 길 ·
        놓고(「빠짐」) 진행 PC 의 복귀 권유를 받는다(풀기로 놓은 것처럼 `join` 을 받는다 · 181).
        """
        me = self._config.pc_id
        with self._lock:
            execution_id = self._execution.execution_id
            coordinator = self._execution.coordinator_id
            holding = bool(
                execution_id and coordinator != me
                and (me in self._execution.participants or getattr(self._execution, 'merging', False))
            )
            dwell = max(float(self._execution.dwell_sec or 0.0), 0.0)
            status = (self._local_status or {}).get('motion_run_status')
            seen = dict(getattr(self, '_grid_seen', None) or {})
        status = status if isinstance(status, Mapping) else {}
        phase = str(status.get('phase') or '')
        if (
            not holding
            or not status.get('group_execution')
            or str(status.get('execution_id') or '') != execution_id
            or phase not in self._BARRIER_PHASES
            or self._registry.status(coordinator) == 'offline'
            or self._coordinator_lost_run(coordinator, execution_id)
        ):
            # 진행 PC 가 안 보이거나 내 실행을 잃었으면 스스로 잇기(`_drive_autonomous_cycle`)가 맡는다 · I
            self._barrier_wait = None
            return
        now = time.monotonic()
        key = (execution_id, int(status.get('current_cycle') or status.get('group_cycle_number') or 0), phase)
        watch = getattr(self, '_barrier_wait', None)
        if not watch or watch.get('key') != key:
            self._barrier_wait = {'key': key, 'since': now}
            return
        period = float(seen.get('period') or 0.0) if seen.get('execution_id') == execution_id else 0.0
        limit = max(period, self.BARRIER_WAIT_MIN_SEC) + dwell + self.BARRIER_WAIT_MARGIN_SEC
        if now - float(watch.get('since') or now) < limit:
            return
        self._barrier_wait = None
        # 놓은 뒤 진행 PC 의 복귀 권유(`join`)는 받는다 · 181 과 같은 표시
        self._leave_group_execution(
            f'진행 PC 재합류 미승인: 회차 종료 후 {limit:.0f}초 대기, 복귀 요청 대기',
            rejoinable=True,
        )

    def _joiner_wait_limit(self) -> float:
        """복귀하는 쪽 · 합류 확정을 기다리는 한도 · 지금 회차가 막 시작했어도 그 끝 경계까지 · 수정 목록 187"""
        execution = self._execution
        seen = dict(getattr(self, '_grid_seen', None) or {})
        period = float(seen.get('period') or 0.0) if seen.get('execution_id') == execution.execution_id else 0.0
        if period <= 0.0:
            # 주기를 모름 · 이 PC 계획 길이와 가장 긴 회차 가운데 큰 값(진행 PC 가 주기를 실어 보내지 않음 · 약속 번호 그대로)
            status = (self._local_status or {}).get('motion_run_status')
            summary = status.get('summary') if isinstance(status, Mapping) else None
            try:
                own = float((summary or {}).get('duration_sec') or 0.0)
            except (AttributeError, TypeError, ValueError):
                own = 0.0
            period = max(own, self.ALIGN_START_MAX_SEC)
        dwell = max(float(execution.dwell_sec or 0.0), 0.0)
        # 실패 감지 한도 · 초기 이동은 상한(선택지 중 가장 긴 값)으로 · 수정 목록 205
        init = max(float(getattr(execution, 'initial_move_time_sec', 0.0) or 0.0), INITIAL_MOVE_FALLBACK_SEC)
        return max(self.JOINER_WAIT_LIMIT_SEC, period + dwell + init + self.JOINER_WAIT_MARGIN_SEC)

    def _enforce_join_wait(self) -> None:
        """복귀하는 쪽 · 합류 확정이 너무 오래 안 오면 계획을 버리고 놓는다"""
        with self._lock:
            if getattr(self._execution, 'merging', False):
                # 그대로 재생하며 합류 기다림 · 재생 중에는 끊지 않는다 · 장벽에서 `_enforce_barrier_wait` · 183
                return
            if not self._execution.join_cycle or not self._execution.join_started:
                return
            limit = self._joiner_wait_limit()
            if time.monotonic() - self._execution.join_started < limit:
                return
            execution_id = self._execution.execution_id
            join_cycle = int(self._execution.join_cycle)
        self.get_logger().warn(f'그룹 복귀 · 합류 확정이 {limit:.0f} s 오지 않아 놓음')
        # 진행 PC 에 알린다 · 모르면 그 PC 를 「준비 끝」 으로 쥔 채 경계에서 넣었다가 「참가 목록 갱신이 지금
        # 실행과 맞지 않습니다」 로 한 회차를 버렸다(실물 NY 11-08 22:16 놓음 → 22:20 floating2) · 수정 목록 188
        self._publish_runtime_event(
            'rejected', execution_id, join_cycle, success=False,
            message_text=f'합류 확정 {limit:.0f}초간 미수신으로 이탈',
        )
        self._call_local_control({
            'command': 'group_cancel',
            'execution_id': execution_id,
            'network_operation_id': f'join-timeout-{uuid.uuid4().hex}',
        })
        with self._lock:
            if self._execution.execution_id == execution_id:
                self._execution.stop_now()
                self._clear_active_execution()

    def _note_group(self, execution_id: str, event_type: str, message: str, details: Mapping[str, Any]) -> None:
        """연동 기록을 이 PC 웹의 모터 동작 로그에 · 응답을 기다리지 않는다"""
        payload = {
            'command': 'group_note', 'event_type': event_type,
            'execution_id': str(execution_id or ''), 'message': message, **dict(details),
        }

        def send() -> None:
            result = self._call_local_control(payload, timeout_sec=2.0)
            if not result.get('success'):
                self.get_logger().warn(f'운영 로그 기록 실패 · {result.get("message")}')

        threading.Thread(target=send, name='group-note', daemon=True).start()

    def _request_group_stop(self, *, after_cycle: bool, reason: str = '', cause: str = '') -> Dict[str, Any]:
        if getattr(self, '_aligned_start', None):
            # 회차 끝에 맞춰 미뤄 둔 시작도 버린다 · 끊김 시험 I
            self._aligned_start = None
            with self._lock:
                idle = not self._execution.execution_id
            if idle and not idle_park_wanted(after_cycle=after_cycle, reason=reason, execution_id=''):
                return {'success': True, 'message': '미뤄 둔 그룹 시작을 취소했습니다'}
        with self._lock:
            execution_id = self._execution.execution_id
        if idle_park_wanted(after_cycle=after_cycle, reason=reason, execution_id=execution_id):
            return self._broadcast_idle_park(reason)
        with self._lock:
            if not self._execution.execution_id:
                raise ValueError('활성 그룹 실행이 없습니다')
            command = 'stop_after_cycle' if after_cycle else 'stop_now'
            execution_id = self._execution.execution_id
            participants = self._execution.participants
            cycle_number = self._execution.cycle_number
        if after_cycle:
            with self._lock:
                # 「연락 끊김」 으로 그대로 재생하는 PC 도 회차 후 정지를 받는다 · 183
                reach = tuple(sorted(set(participants) | set(self._lost_ids(execution_id))))
            stop_message = self._new_command(
                command=command, execution_id=execution_id,
                cycle_number=cycle_number, participants=reach,
                stop_reason=reason,
            )
            # 스케줄 끝이면 PC 마다 제 설정대로 기준점 주차 → 서보 OFF · 수정 목록 36
            if self._runs_execution_here(execution_id, tuple(participants)):
                local = self._call_local_control({
                    'command': command,
                    'execution_id': execution_id,
                    'network_operation_id': stop_message.command_id,
                    'reason': reason,
                    'group_wide': True,   # DDS 로도 보낸다 · 수정 목록 154
                })
            else:
                # 바빠서 빠진 진행 PC · 제 단독 재생을 회차 끝에 세우지 않는다 · 수정 목록 136
                local = {'success': True, 'skipped': True}
            self._command_pub.publish(stop_message)
            dds_stop_published = True
        else:
            outcome = self._issue_stop_now(
                execution_id=execution_id, participants=participants,
                cycle_number=cycle_number, cause=cause or '그룹 정지 요청',
            )
            local = outcome.local_result
            dds_stop_published = outcome.dds_stop_published
        with self._lock:
            if self._execution.execution_id == execution_id:
                if after_cycle:
                    self._execution.request_stop_after_cycle()
                else:
                    self._execution.stop_now()
                    self._clear_active_execution()
        local_success = bool(local.get('success'))
        if not local_success and not after_cycle:
            self._publish_coordination_error(
                code='GROUP_LOCAL_STOP_FAILED',
                message=(
                    '현재 PC의 즉시 정지를 확인하지 못했습니다: '
                    f'{local.get("message") or "응답 없음"}'
                ),
                execution_id=execution_id,
            )
        return {
            'success': local_success,
            'message': (
                '현재 회차 후 정지 로컬 적용·DDS 전달'
                if after_cycle and local_success else
                '전체 즉시 정지 로컬 적용·DDS 전달'
                if local_success else
                f'로컬 정지 확인 실패, DDS 정지는 전달 완료: '
                f'{local.get("message") or "응답 없음"}'
            ),
            'dds_stop_published': dds_stop_published,
        }

    def _broadcast_idle_park(self, reason: str) -> Dict[str, Any]:
        """도는 그룹 없이 구간이 끝났다 · PC 마다 기준점 주차 → 서보 OFF · 사용자 2026-10-13

        실행 ID 없는 「회차 후 정지」 · 받는 PC 는 `_require_stop_command` 가 통과시키고 제 브리지로
        넘긴다(브리지가 스케줄 모드 · 알람 · 서보 켜짐을 다시 본다) · 받을 PC 는 스케줄이 켠 그룹과
        같은 규칙 · 수동 · 끔 · 알람 · 통신 끊김 · 다른 버전 · 단독 재생 중 PC 는 뺀다.
        """
        participants, excluded = self._select_participants(started_by=STARTED_BY_SCHEDULE, log=False)
        # 이 PC 의 주차는 제 브리지가 다시 본다(전처럼 늘 보낸다) · 받는 PC 목록에는 이 PC 도 적는다 · 수정 목록 136
        participants = tuple(sorted({self._config.pc_id, *participants}))
        excluded.pop(self._config.pc_id, None)
        message = self._new_command(
            command='stop_after_cycle', execution_id='', cycle_number=0,
            participants=participants, stop_reason=reason,
        )
        local = self._call_local_control({
            'command': 'stop_after_cycle',
            'execution_id': '',
            'network_operation_id': message.command_id,
            'reason': reason,
        })
        published = len(participants) > 1
        if published:
            self._command_pub.publish(message)
        summary = start_summary(participants, excluded)
        self.get_logger().info(f'운영 종료 · 멈춰 있는 PC 주차 전달 · {summary}')
        # 이 PC 의 주차 실패는 그 PC 기록에 남는다 · 길은 성공 · 스케줄이 단독 길로 또 보내지 않게
        return {
            'success': True,
            'message': f'운영 종료: 기준점 이동 → 서보 OFF 전달 ({summary}). 현재 PC {local.get("message") or "응답 없음"}',
            'dds_stop_published': published,
        }

    def _publish_action(self, action: ScheduledAction) -> None:
        sound = {}
        if action.command == 'start_at':
            # 스피커 · 이 시작의 애니메이션 · 시작까지 남은 초 · 수정 목록 38
            sound = {
                'motion_file_id': self._local_motion_file_id(),
                'start_delay_sec': float(action.scheduled_at) - time.monotonic(),
                # 구간 재생 · 스피커가 그 시각부터 음원을 튼다 · 2026-10-16
                **self._segment_fields(),
            }
        command = self._new_command(
            command=action.command,
            execution_id=action.execution_id,
            cycle_number=action.cycle_number,
            participants=self._execution.participants,
            command_id=action.command_id,
            scheduled_monotonic=action.scheduled_at,
            **sound,
        )
        self._execution.pending_command = action.command
        self._execution.pending_command_id = action.command_id
        self._execution.pending_acks.clear()
        self._execution.pending_ack_deadline = (
            action.scheduled_at - self._config.schedule_ack_margin_sec
        )
        self._execution.pending_scheduled_at = float(action.scheduled_at)
        if action.command == 'start_at':
            self._execution.motion_start_report_deadline = (
                float(action.scheduled_at)
                + self._config.trigger_report_timeout_sec
            )
        # 확인 시간 재기 · 다른 PC 는 사건이 올 때 · 이 PC 는 로컬 처리가 끝날 때(늦어도) · 수정 목록 130
        sent_at = time.monotonic()
        self._execution.pending_published_at = sent_at
        sent = getattr(self, '_schedule_sent', None)
        if sent is None:
            sent = self._schedule_sent = {}
        for stale_id in [key for key, value in sent.items() if sent_at - value[0] > 60.0]:
            sent.pop(stale_id, None)
        sent[action.command_id] = (sent_at, float(action.scheduled_at))
        if action.command == 'initialize_at':
            self.get_logger().info(
                f'그룹 초기 위치 예약 · 여유 {float(action.scheduled_at) - sent_at:.2f} s · '
                f'참가 {", ".join(self._execution.participants)}'
            )
        own = self._config.pc_id in self._execution.participants
        if own:
            # 제 예약은 이 프로세스 안에서 바로 · DDS 로 제게 돌아온 같은 명령은 버린다 · 수정 목록 207
            self._remember_own_command(command.command_id)
        self._command_pub.publish(command)
        if own:
            self._reserve_own(command)

    def _reserve_own(self, command: GroupCommand) -> None:
        """진행 PC 자신의 그룹 예약 · 제 차례(전용 스레드)에 넘긴다 · 수정 목록 207

        전에는 마스터도 제 예약을 다른 PC 와 같은 길로 받았다 · DDS 로 제게 돌아온 명령 → 명령 처리 줄(앞 명령 ·
        준비 검사 6 s 뒤에 설 수 있음) → HTTP → 웹(매번 프로젝트 · 매핑 YAML 디스크 읽기) → ROS → 재생 관리자 ·
        이 길이 웹 짐에 따라 늦어 「자신의 예약 확인 늦음」 으로 빠지거나 그룹이 취소됐다(130 · 153 · 171 · 179) ·
        이제 DDS 도 HTTP 도 없이 재생 관리자에 바로 · 락을 쥔 채 기다리지 않게 전용 스레드 하나에서.
        """
        lane = getattr(self, '_own_reservations', None)
        if lane is None:
            return   # 노드 없이 만든 시험 · 시험이 `_reserve_own_now` 를 직접 부른다
        if not lane.submit(command):
            self.get_logger().warn('종료 중 · 진행 PC 자신의 그룹 예약을 버렸습니다')

    def _reserve_own_now(self, message: GroupCommand) -> None:
        """진행 PC 자신의 그룹 예약을 재생 관리자에 · 확인을 바로 센다 · 못 잡으면 이 PC 만 빠진다 · 수정 목록 207

        실패해도 그룹을 취소하거나 다시 예약하지 않는다(153 ② 다시 예약 · 130 「자신만 늦음」 취소 없앰) · 다른 PC
        와 같게 이 PC 만 빠지고 나머지는 같은 시각에 돈다 · 빠진 PC 는 경계에서 다시 들어온다(178).
        """
        me = self._config.pc_id
        execution_id = str(message.execution_id)
        command_id = str(message.command_id)
        with self._lock:
            current = (
                self._execution.execution_id == execution_id
                and self._execution.coordinator_id == me
                and me in self._execution.participants
                and execution_id not in self._cancelled_execution_ids
                and self._execution.pending_command_id == command_id
            )
            if not current:
                (getattr(self, '_schedule_sent', None) or {}).pop(command_id, None)
        if not current:
            # 그 사이 실행이 끝났거나 이 PC 가 빠졌다 · 예약할 것이 없다
            self.get_logger().info(f'진행 PC 자신의 그룹 예약 건너뜀 · 지금 실행 아님 · {message.command} · {execution_id}')
            return
        try:
            event, result = self._reserve_locally(message)
        except Exception as exc:  # noqa: BLE001 · 여유 부족 · 시각 지남 · 그 밖 · 이 PC 만 빠진다
            event, result = 'rejected', {'success': False, 'message': str(exc)}
        self._note_own_schedule_latency(message, result)
        with self._lock:
            late = (
                execution_id in self._cancelled_execution_ids
                or execution_id in self._self_dropped_ids()
                or self._execution.execution_id != execution_id
            )
            if result.get('success') and not late and event == 'start_scheduled':
                try:
                    self._execution.mark_scheduled(me, int(message.cycle_number))
                except ValueError:
                    pass
        if result.get('success') and late:
            # 예약하는 사이 실행이 끝났거나 이 PC 가 빠졌다 · 잡힌 제 로컬 예약만 세운다
            self._call_local_control({
                'command': 'stop_now',
                'execution_id': execution_id,
                'network_operation_id': f'late-command-stop-{command_id}',
            }, timeout_sec=0.25)
            return
        if not result.get('success') and not late:
            reason = f'그룹 시작 거부: 현재 PC 예약 실패 ({message.command}, {result.get("message") or "응답 없음"})'
            self._warn(f'{me} 자신의 그룹 예약 실패 · 이 PC 만 빠지고 나머지는 같은 시각에 · {reason}')
            self._drop_member_only({me: reason})

    def _publish_next_start(self) -> None:
        # 상태가 나쁜 PC 는 빼고 나머지로 시작 · 전에는 전체 정지 + 잠금 · 수정 목록 178
        if not self._drop_unhealthy_members('다음 회차 시작 전'):
            return
        self._begin_trigger_sync('start')

    def _finish_group_initialization(self) -> None:
        """Release prepared group sessions after a successful init-only move."""
        with self._lock:
            execution_id = self._execution.execution_id
            if not execution_id:
                return
            message = self._new_command(
                command='cancel_before_start',
                execution_id=execution_id,
                cycle_number=self._execution.cycle_number,
                participants=self._execution.participants,
            )
        local = self._call_local_control({
            'command': 'group_cancel',
            'execution_id': execution_id,
            'network_operation_id': message.command_id,
        })
        # A group session may have already released itself after the
        # initialization callback. That is a successful cleanup, not a
        # group-initialization failure.
        if not local.get('success') and '세션이 일치하지 않습니다' not in str(
            local.get('message') or ''
        ):
            self._publish_coordination_error(
                code='GROUP_INITIALIZE_RELEASE_FAILED',
                message=str(local.get('message') or '그룹 초기 위치 이동 정리 실패'),
                execution_id=execution_id,
            )
        self._command_pub.publish(message)
        with self._lock:
            if self._execution.execution_id == execution_id:
                self._execution.stop_now()
                self._clear_active_execution()

    def _publish_next_cycle(self) -> None:
        """Apply the common group repeat policy after every completed cycle."""
        with self._lock:
            execution_id = self._execution.execution_id
            repeat_mode = self._execution.repeat_mode
            dwell_sec = self._execution.dwell_sec

        def schedule() -> None:
            with self._lock:
                if self._execution.execution_id != execution_id:
                    return
            self._publish_next_cycle_initialization()

        if repeat_mode in {'dwell', 'dwell_reinitialize'} and dwell_sec > 0.0:
            threading.Timer(dwell_sec, schedule).start()
        else:
            schedule()

    def _publish_next_cycle_initialization(self) -> None:
        # 돌아오는 「연락 끊김」 PC 의 회차 끝이 곧이면 잠깐 미뤄 같이 시작 · 183
        if self._hold_for_merging():
            return
        self._admit_ready_joiners()
        if not self._drop_unhealthy_members('회차 초기화 전'):
            return
        self._begin_trigger_sync('cycle_initialize')

    def _record_schedule_ack(self, message: GroupEvent) -> None:
        self._mark_schedule_ack(str(message.command_id), str(message.pc_id))

    def _mark_schedule_ack(self, command_id: str, pc_id: str) -> None:
        """예약 확인 하나 · 락 안에서 부른다"""
        if command_id != self._execution.pending_command_id:
            return
        kind = command_kind(self._execution.pending_command)
        if (
            kind and pc_id != self._config.pc_id
            and pc_id not in self._execution.pending_acks
            and self._execution.pending_published_at > 0.0
        ):
            # 다른 PC 의 확인 시간(DDS 왕복 포함) · 이 PC 는 `_note_own_schedule_latency` 가 잰다 · 수정 목록 130
            self._lead_planner().record(
                kind, pc_id,
                time.monotonic() - self._execution.pending_published_at,
            )
        self._execution.pending_acks.add(pc_id)
        if self._execution.pending_acks >= set(self._execution.participants):
            self._execution.pending_command = ''
            self._execution.pending_command_id = ''
            self._execution.pending_ack_deadline = 0.0
            self._execution.pending_scheduled_at = 0.0
            self._execution.pending_published_at = 0.0

    def _reserve_locally(self, message: GroupCommand) -> tuple:
        """그룹 예약 하나(`initialize_at` · `cycle_initialize_at` · `start_at`)를 이 PC 재생 관리자에 · (사건 이름, 답)

        슬레이브(DDS 로 받은 명령)와 진행 PC 자신(제 차례 · `_reserve_own_now` · 수정 목록 207)이 같은 길 ·
        재생 관리자에는 로컬 연결로 바로(`_call_local_control` · 수정 목록 209) · 시각이 지났거나 여유가 없으면 `ValueError`.
        """
        command = str(message.command)
        target = self._local_schedule_ns(message) / 1_000_000_000.0
        if command in {'initialize_at', 'cycle_initialize_at'}:
            control_command = 'group_prepare' if command == 'initialize_at' else 'group_initialize_at'
            result = self._call_local_control(self._local_initialize_payload(message, control_command, target))
            event = 'initialize_scheduled' if command == 'initialize_at' else 'cycle_initialize_scheduled'
            return event, result
        result = self._call_local_control({
            'command': 'group_start_at',
            'execution_id': message.execution_id,
            'cycle_number': int(message.cycle_number),
            'start_monotonic': target,
            'network_operation_id': message.command_id,
        })
        if result.get('success'):
            self._observe_group_start(str(message.execution_id), int(message.cycle_number), target)
        return 'start_scheduled', result

    def _local_initialize_payload(
        self, message: GroupCommand, control_command: str, initialize_monotonic: float,
    ) -> Dict[str, Any]:
        """초기 위치 · 회차 초기화 예약의 로컬 명령 칸 · 스스로 잇기(178)도 같은 칸"""
        return {
            'command': control_command,
            'execution_id': message.execution_id,
            'cycle_number': int(message.cycle_number),
            'initialize_monotonic': float(initialize_monotonic),
            'network_operation_id': message.command_id,
            'repeat_mode': self._execution.repeat_mode,
            'dwell_sec': self._execution.dwell_sec,
            'initialization_only': self._execution.initialization_only,
            'run_mode': self._execution.run_mode,
            'sync_mode': self._execution.sync_mode,
            'target_cycle_count': self._execution.target_cycle_count,
            'initial_move_time_sec': self._execution.initial_move_time_sec,
            **self._segment_fields(),
        }

    def _note_own_schedule_latency(self, message: GroupCommand, result: Mapping[str, Any]) -> None:
        """진행 PC 자신의 예약 확인 시간 · 잰다(다음 여유) · 로그 · 수정 목록 130 · 207

        마스터가 답한 시각이 어디에도 안 남아 「왜 늦었나」 를 못 봤다(실물 19:20 · motion-control 로그
        없음) · 이제 초기 위치 예약은 늘 · 다른 예약은 늦을 때만 한 줄 남긴다 · 207 뒤로 이 값은 재생 관리자
        왕복뿐이다(DDS · HTTP · 웹 없음) · 그래서 보통 수 ms.
        """
        if str(getattr(message, 'coordinator_id', '')) != str(self._config.pc_id):
            return
        kind = command_kind(str(getattr(message, 'command', '')))
        command_id = str(getattr(message, 'command_id', ''))
        sent = getattr(self, '_schedule_sent', None) or {}
        with self._lock:
            entry = sent.pop(command_id, None)
        if not kind or entry is None:
            return
        sent_at, scheduled_at = entry
        done_at = time.monotonic()
        elapsed = done_at - float(sent_at)
        budget = float(scheduled_at) - float(sent_at) - float(self._config.schedule_ack_margin_sec)
        late = elapsed > budget
        with self._lock:
            self._lead_planner().record(kind, self._config.pc_id, elapsed)
            if (
                result.get('success')
                and self._execution.execution_id == str(getattr(message, 'execution_id', ''))
                and str(getattr(message, 'execution_id', '')) not in self._cancelled_execution_ids
            ):
                # 제 확인은 DDS 를 돌아 사건으로 오기 전에 바로 센다 · 마감 직전에 끝난 답이
                # 사건 대기열에 있는 동안 마감 검사가 먼저 돌아 취소되지 않게 · 성공 = 로컬 재생
                # 관리자가 아직 오지 않은 예약 시각을 받아 둔 것 · 수정 목록 130
                self._mark_schedule_ack(command_id, self._config.pc_id)
        text = (
            f'그룹 예약 확인 · {message.command} · 이 PC {elapsed * 1000.0:.0f} ms · '
            f'마감까지 {budget * 1000.0:.0f} ms'
            + (' · 늦음(다음 여유를 늘림)' if late else '')
            + ('' if result.get('success') else f' · 거절 {result.get("message") or ""}')
        )
        if late:
            self.get_logger().warn(text)
        elif kind == 'initialize' or elapsed > budget * 0.5:
            self.get_logger().info(text)

    def _enforce_schedule_ack_deadline(self) -> None:
        """예약 확인 마감 · 답이 없는 PC 만 빼고 나머지로 · 진행 PC 자신도 같다 · 수정 목록 178 · 207

        207 전에는 진행 PC 자신만 늦으면 따로 다뤘다(130 「자신의 예약 확인 늦음」 취소 · 153 ② 회차 초기화 다시
        예약 · 기다림 15 s) · 그 늦음은 제 명령이 DDS → HTTP → 웹을 돌아온 탓이었다 · 이제 제 예약은 재생 관리자에
        바로 보내므로(`_reserve_own_now`) 마감까지 답이 없으면 이 PC 재생 관리자가 답을 못 한 것 · 다른 PC 와 같게 뺀다.
        """
        reason = ''
        command = ''
        with self._lock:
            if not self._execution.pending_command_id or time.monotonic() < self._execution.pending_ack_deadline:
                return
            missing = sorted(set(self._execution.participants) - self._execution.pending_acks)
            if not missing:
                return
            pending_kind = self._execution.pending_command
            label = {
                'prepare': '준비 응답 없음',
                'initialize_at': '초기화 예약 확인 없음',
                'cycle_initialize_at': '회차 초기화 예약 확인 없음',
                'start_at': '시작 예약 확인 없음',
            }.get(pending_kind, '예약 확인 없음')
            everyone = set(missing) >= set(self._execution.participants)
            if pending_kind == 'prepare':
                # 준비(웹 준비 검사 · 6 s)는 그대로 · 진행 PC 자신의 준비가 답이 없으면 시작 취소
                silent = {} if self._config.pc_id in missing else {pc_id: label for pc_id in missing}
            elif not everyone:
                # 답이 없는 PC 만 빼고 나머지로 · 진행 PC 자신이 빠지면 진행만 한다 · 178 · 207
                silent = {pc_id: label for pc_id in missing}
            else:
                silent = {}
            scheduled_at = self._execution.pending_scheduled_at
            command = 'cancel_before_start' if pending_kind in {
                'prepare', 'initialize_at', 'cycle_initialize_at', 'start_at',
            } else 'stop_now'
            if (
                pending_kind == 'start_at'
                and scheduled_at > 0.0
                and time.monotonic() >= scheduled_at
            ):
                command = 'stop_now'
            reason = f'그룹 예약 확인 제한 시간 초과: {", ".join(missing)}'
        if silent:
            if pending_kind == 'prepare':
                self._exclude_participants(silent)
            else:
                self._drop_member_only(silent)
            return
        if command == 'cancel_before_start':
            # 아무도 답이 없다(진행 PC 자신 포함) · 시작 전이면 취소만 · 잠그지 않는다 · 수정 목록 178
            self._cancel_before_start(
                reason, code='GROUP_SCHEDULE_ACK_TIMEOUT', latch=False,
            )
        elif command:
            # 출발 뒤 · 답이 없는 PC 를 모두 뺀다(진행 PC 자신 포함 · 진행은 계속) · 수정 목록 178
            self._drop_member_only({pc_id: '시작 예약 확인 없음' for pc_id in missing})
        if reason:
            self.get_logger().error(reason)

    def _enforce_motion_start_report_deadline(self) -> None:
        with self._lock:
            if (
                not self._execution.motion_start_report_deadline
                or time.monotonic() < self._execution.motion_start_report_deadline
                or not self._execution.execution_id
                or self._execution.coordinator_id != self._config.pc_id
            ):
                return
            missing = sorted(
                set(self._execution.participants)
                - set(self._execution.triggered)
            )
            if not missing:
                self._execution.motion_start_report_deadline = 0.0
                return
            execution_id = self._execution.execution_id
            self._execution.motion_start_report_deadline = 0.0
        # 시작 보고가 없는 PC 만 뺀다 · 전에는 전체 정지 + 잠금 · 수정 목록 178
        with self._lock:
            # 회차 맞춤 연속 재생 · 보고만 못 받았을 수 있다(망) · 그 PC 는 재생을 이어 가고 경계에서 다시 맞춘다 ·
            # 모터 문제면 그 PC 가 따로 오류 · 정지 사건을 보낸다 · 끊김 시험 J
            keep = bool(
                self._execution.run_mode == 'continuous'
                and self._execution.sync_mode == GROUP_LOCKSTEP
            )
        others = [pc_id for pc_id in missing if pc_id != self._config.pc_id]
        if keep and others:
            self._warn(
                f'모션 시작 트리거 보고 제한시간 초과 · {execution_id} · {", ".join(others)} · '
                '재생은 계속 · 경계에서 다시 맞춤'
            )
            self._exclude_participants(
                {pc_id: '모션 시작 보고 없음 (재생 계속)' for pc_id in others},
                left=True, keep_playing=tuple(others),
            )
            missing = [pc_id for pc_id in missing if pc_id not in others]
            if not missing:
                return
        self._warn(
            f'모션 시작 트리거 보고 제한시간 초과 · {execution_id} · {", ".join(missing)} 만 뺌'
        )
        self._drop_member_only({pc_id: '모션 시작 보고 없음' for pc_id in missing})

    def _broadcast_stop(self, command: str) -> None:
        if not self._execution.execution_id:
            return
        message = self._new_command(
            command=command,
            execution_id=self._execution.execution_id,
            cycle_number=self._execution.cycle_number,
            participants=self._execution.participants,
        )
        self._command_pub.publish(message)

    def _begin_group_release(self) -> None:
        """Keep the lease until every participant confirms worker release."""
        with self._lock:
            if not self._execution.execution_id:
                return
            if self._execution.pending_command == 'cancel_before_start':
                return
            execution_id = self._execution.execution_id
            message = self._new_command(
                command='cancel_before_start',
                execution_id=execution_id,
                cycle_number=self._execution.cycle_number,
                participants=self._execution.participants,
            )
            release_participants = self._execution.participants
            # 풀기를 못 받은 PC 가 하트비트에 이 실행을 계속 실으면 정지를 다시 보낸다 · 끊김 시험 D · I
            self._remember_stop(execution_id, tuple(release_participants), int(self._execution.cycle_number))
        local_release = self._release_local_worker(
            execution_id,
            network_operation_id=message.command_id,
            participants=release_participants,
        )
        if not local_release.get('success'):
            self.get_logger().error(
                '그룹 해제 전 로컬 worker 정리 실패: '
                f'{local_release.get("message") or "응답 없음"}'
            )
        self._enter_group_release(cancel_message=message, local_release=local_release)

    def _new_command(
        self, *, command: str, execution_id: str, cycle_number: int,
        participants: tuple[str, ...], command_id: str = '',
        scheduled_monotonic: float = 0.0,
        repeat_mode: str = '', dwell_sec: float = 0.0,
        target_cycle_count: int = 0,
        initialization_only: bool = False,
        run_mode: str = '',
        sync_mode: str = '',
        stop_reason: str = '',
        motion_file_id: str = '',
        start_delay_sec: float = 0.0,
        initial_move_time_sec: float = 0.0,
        segment_start_sec: float = 0.0,
        segment_end_sec: float = 0.0,
    ) -> GroupCommand:
        message = GroupCommand()
        message.group_id = self._config.group_id
        message.execution_id = execution_id
        message.command_id = command_id or f'cmd-{uuid.uuid4().hex}'
        message.coordinator_id = self._config.pc_id
        message.command = command
        message.sequence = self._next_sequence()
        message.cycle_number = int(cycle_number)
        _set_stamp(message.sent_at, time.time())
        message.scheduled_monotonic_ns = int(
            max(float(scheduled_monotonic), 0.0) * 1_000_000_000
        )
        message.participant_ids = list(participants)
        message.repeat_mode = str(repeat_mode)
        message.dwell_sec = float(dwell_sec)
        _set_optional_message_field(
            message, 'target_cycle_count', int(target_cycle_count)
        )
        message.initialization_only = bool(initialization_only)
        message.run_mode = str(run_mode)
        _set_optional_message_field(message, 'sync_mode', str(sync_mode))
        _set_optional_message_field(message, 'stop_reason', str(stop_reason))
        _set_optional_message_field(message, 'motion_file_id', str(motion_file_id))
        _set_optional_message_field(message, 'start_delay_sec', float(start_delay_sec))
        _set_optional_message_field(message, 'initial_move_time_sec', float(initial_move_time_sec or 0.0))
        # 구간 재생 · 0/0 = 통째로 · 모든 명령에 채운다(빈 칸 없이) · 2026-10-16
        _set_optional_message_field(message, 'segment_start_sec', max(float(segment_start_sec or 0.0), 0.0))
        _set_optional_message_field(message, 'segment_end_sec', max(float(segment_end_sec or 0.0), 0.0))
        # 진행 PC 의 운영시간 끝 · 모든 명령에 · 참가 PC 는 진행 PC 가 안 보일 때 이 시각까지만 스스로 잇는다 · 182
        _set_optional_message_field(
            message, 'operating_until_unix_sec', self._operating_until_to_send(execution_id),
        )
        return message

    def _operating_until_to_send(self, execution_id: str) -> float:
        """진행 PC 가 보낼 운영시간 끝(유닉스 초) · 이 PC 스케줄로 지금 운영시간이면 그 끝 · 아니면 0 · 수정 목록 182

        누가 시작했든(사람 · 스케줄) 같다 · 운영시간 안에 사람이 다시 시작해도 「진행 PC 가 꺼져도 계속」 은
        그대로 · 운영시간 밖(시험 · 사람이 지켜봄)은 0 이라 진행 PC 가 사라지면 참가 PC 는 회차를 마치고 기다린다 ·
        명령마다 새로 본다(도는 중 스케줄을 고쳐도 다음 명령부터 맞다).
        """
        if not execution_id or execution_id != self._execution.execution_id:
            return 0.0
        if self._execution.coordinator_id != self._config.pc_id:
            return 0.0
        try:
            ends_at = float((self._local_status or {}).get('schedule_window_ends_at') or 0.0)
        except (TypeError, ValueError):
            ends_at = 0.0
        value = ends_at if ends_at > time.time() else 0.0
        self._execution.operating_until = value
        return value

    def _note_operating_until(self, message: GroupCommand) -> None:
        """참가 PC · 진행 PC 가 실어 보낸 운영시간 끝을 기억한다 · 옛 진행 PC(칸 없음)는 0 · 수정 목록 182"""
        try:
            value = float(getattr(message, 'operating_until_unix_sec', 0.0) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        with self._lock:
            if (
                message.execution_id
                and message.execution_id == self._execution.execution_id
                and message.coordinator_id == self._execution.coordinator_id
                and message.coordinator_id != self._config.pc_id
            ):
                self._execution.operating_until = max(value, 0.0)

    def _publish_event(
        self, command: GroupCommand, event: str, success: bool, message_text: str,
        *, triggered_at: float = 0.0, state: str = '',
    ) -> None:
        message = GroupEvent()
        message.group_id = self._config.group_id
        message.execution_id = command.execution_id
        message.command_id = command.command_id
        message.pc_id = self._config.pc_id
        message.boot_id = self._boot_id
        message.event = event
        message.state = state or self._local_group_state()
        message.sequence = self._next_sequence()
        message.cycle_number = int(command.cycle_number)
        _set_stamp(message.occurred_at, time.time())
        message.triggered_monotonic_ns = (
            local_to_coordinator_ns(
                int(float(triggered_at) * 1_000_000_000),
                self._local_sync_offset_ns,
            )
            if triggered_at > 0.0 else 0
        )
        message.success = bool(success)
        message.message = str(message_text)[:512]
        self._event_pub.publish(message)

    def _publish_runtime_event(
        self, event: str, execution_id: str, cycle_number: int,
        *, success: bool = True, triggered_at: float = 0.0, message_text: str = '',
    ) -> None:
        command = GroupCommand()
        command.execution_id = execution_id
        command.command_id = f'runtime-{event}-{cycle_number}'
        command.cycle_number = int(cycle_number)
        self._publish_event(
            command, event, success, message_text or event,
            triggered_at=triggered_at,
        )

    def _emit_local_runtime_event(self) -> None:
        with self._lock:
            status = self._local_status.get('motion_run_status')
            status = status if isinstance(status, Mapping) else {}
            if not status.get('group_execution'):
                return
            execution_id = str(status.get('execution_id') or '')
            if not execution_id or execution_id != self._execution.execution_id:
                return
            coordinator_out = bool(
                self._execution.coordinator_id == self._config.pc_id
                and self._config.pc_id not in self._execution.participants
            )
            self_joining = self._config.pc_id in self._execution.joining
            if coordinator_out and not self_joining:
                # 진행 PC 가 참가에서 빠졌다(웹 다시 시작 · 145 ① · 제 오류 · 178) · 나머지는 계속 돈다 · 제
                # 재생의 「정지」 를 그룹 사건으로 내면 스피커가 진행 PC 의 정지로 읽고 소리를 끊는다 · 146 ·
                # 이 PC 자신도 실행 밖 PC 사건으로 버린다(`_event_callback`)
                return
            phase = str(status.get('phase') or '')
            cycle = int(status.get('group_cycle_number') or status.get('current_cycle') or 0)
            event = ''
            triggered_at = 0.0
            success = True
            if phase == 'group_armed':
                event = 'armed'
                triggered_at = float(
                    status.get('initialize_triggered_monotonic') or 0.0
                )
            elif phase == 'running':
                event = 'motion_started'
                triggered_at = float(
                    (status.get('lifecycle') or {}).get(
                        'motion_started_monotonic'
                    ) or 0.0
                )
            elif phase == 'group_motion_completed':
                event = 'motion_completed'
                cycle = int(status.get('current_cycle') or cycle)
                if (
                    getattr(self._execution, 'merging', False)
                    and self._execution.coordinator_id != self._config.pc_id
                ):
                    # 그대로 재생하며 합류 기다림 · 회차 끝 장벽에 닿았다 · 진행 PC 가 경계에서 넣는다 · 183
                    event = 'join_ready'
            elif phase == 'group_cycle_initialized':
                event = 'cycle_initialized'
                cycle = int(status.get('current_cycle') or cycle)
            elif phase == 'group_join_ready':
                # 도는 그룹 복귀 · 계획을 다 만들었다 · 수정 목록 30-3
                event = 'join_ready'
            elif phase == 'error':
                event = 'error'
                success = False
            elif phase == 'stopped':
                if self._execution.pending_command == 'cancel_before_start':
                    return
                event = 'stopped'
            if not event:
                return
            if event in {'stopped', 'error'} and self._stale_before_rejoin(status):
                return
            if coordinator_out and event not in {'join_ready', 'error'}:
                # 진행 PC 자신의 복귀 준비 중 · 복귀 사건(준비 끝 · 실패)만 · 수정 목록 178
                return
            key = (execution_id, event, cycle, triggered_at, success)
            if key == self._last_local_event_key:
                return
            self._last_local_event_key = key
        self._publish_runtime_event(
            event, execution_id, cycle, success=success,
            triggered_at=triggered_at,
            message_text=str(status.get('message') or event),
        )

    def _stale_before_rejoin(self, status: Mapping[str, Any]) -> bool:
        """복귀 준비 중 · 로컬 정지 · 오류가 복귀를 받기 전에 끝난 옛 것인가 · 끊김 시험 R (잠금 안에서 부름)

        실물 NY 2026-11-08 19:32 floating4 · 웹 끊김으로 스스로 빠질 때 로컬 재생이 같은 실행 번호로
        「stopped · 그룹 실행 취소」 에 남았다 · 빠지며 실행 번호를 비워 그동안은 안 냈는데 `join` 을 받아
        번호를 다시 쥐자 다음 틱에 그 옛 정지를 냈고 진행 PC 가 「복귀 실패 · 그룹 실행 취소」 로 접었다
        (권유 5번 중 3번) · 끝난 시각(`phase_finished_at` · 같은 PC 벽시계)이 받은 시각보다 앞이면 버린다 ·
        받은 뒤의 정지 · 오류는 그대로 낸다 · `join_cycle` 은 보지 않는다 · 번호를 쥔 직후 `join_cycle` 을
        적기 전 틱에도 걸러야 한다(받기 전에 끝난 것은 어느 때든 옛 것).
        """
        accepted = float(getattr(self, '_rejoin_accepted_wall', 0.0) or 0.0)
        finished = float(status.get('phase_finished_at') or 0.0)
        return bool(accepted and finished and finished < accepted)

    def _observe_group_start(
        self, execution_id: str, cycle: int, local_start: float, *, learn_period: bool = True,
    ) -> None:
        """진행 PC 가 정한 회차 시작(이 PC 시계) · 두 회차 간격 = 주기 · 수정 목록 178

        스스로 이은 회차(`learn_period=False`)는 주기를 다시 재지 않는다 · 칸을 건너뛰면 간격이 주기의 배수다.
        """
        with self._lock:
            seen = getattr(self, '_grid_seen', None)
            if seen is None or seen.get('execution_id') != execution_id:
                seen = self._grid_seen = {'execution_id': execution_id, 'period': 0.0}
            last_cycle = int(seen.get('cycle') or 0)
            last_start = seen.get('start')
            if (
                learn_period
                and last_start is not None
                and cycle == last_cycle + 1
                and local_start > float(last_start)
            ):
                seen['period'] = snap_period(float(local_start) - float(last_start))
            seen.update(cycle=int(cycle), start=float(local_start))

    #: 스스로 잇기 · 회차 초기화를 시작 몇 초 전에 걸까 · 초기 이동 시간에 더하는 여유
    AUTONOMY_INIT_MARGIN_SEC = 2.0

    def _autonomy_init_sec(self, status: Mapping[str, Any]) -> float:
        """스스로 잇기 초기화 시간 · 실행 값 → 이 실행의 재생 계획 값 → 이 PC 조인트 매핑 값 → 모르면 가장 긴 선택지 · 끊김 시험 A

        스케줄 시작은 실행 값을 0 으로 보낸다(「PC마다 매핑 값」) · 그 0 으로 계산하면 초기 이동(5 s)이 시작
        2 s 전에 출발해 3 s 늦게 끝나고 「트리거가 이미 지났습니다」 로 참가 PC 가 모두 빠졌다.
        `status` 는 이 실행의 로컬 상태(부르는 쪽이 실행 번호를 맞춰 봄)라 계획 요약이 이 실행의 값이다 · 요약이 없으면 웹이
        매핑에서 읽어 로컬 상태에 싣는 값(`initial_move_sec`) · 전에는 둘 다 없으면 따로 짐작한 10 s · 시간표 구동부 10 s ·
        웹 5 s 로 갈라져 있었다 · 이제 `motion_common.timing` 한 곳 · 수정 목록 205
        """
        try:
            summary = (status or {}).get('summary') or {}
            planned = summary.get('initialization_duration_sec')
        except (AttributeError, TypeError):
            planned = 0.0
        return initial_move_sec(
            getattr(self._execution, 'initial_move_time_sec', 0.0),
            planned,
            (getattr(self, '_local_status', None) or {}).get('initial_move_sec'),
        )

    def _drive_autonomous_cycle(self) -> None:
        """진행 PC 가 안 보이면 눈금대로 다음 회차를 스스로 · 참가 PC 만 · 수정 목록 178

        조건 · 회차 맞춤 연속 재생에 참가 중 · 진행 PC 하트비트 끊김(offline) · 주기를 안다(2회차부터) ·
        진행 PC 가 명령에 실어 보낸 운영시간 끝이 아직 안 지남(182 · 슬레이브 스케줄 불필요) · 끔 모드 아님 ·
        그러면 제 회차가 끝날 때마다
        진행 PC 가 했을 일(회차 초기화 → 시작)을 제 로컬 웹에 직접 한다 · 시작 = 마지막 시작 + n × 주기.
        진행 PC 가 다시 보이면 제 회차를 마치고 놓는다 · 진행 PC 가 회차 경계에서 다시 넣는다(복귀) ·
        운영시간이 끝나도 회차를 마치고 놓는다.
        """
        me = self._config.pc_id
        with self._lock:
            execution_id = self._execution.execution_id
            coordinator = self._execution.coordinator_id
            participating = me in self._execution.participants
            continuous = (
                self._execution.run_mode == 'continuous'
                and self._execution.sync_mode == GROUP_LOCKSTEP
                and not self._execution.initialization_only
            )
            local = dict(self._local_status or {})
            operating_until = float(getattr(self._execution, 'operating_until', 0.0) or 0.0)
            seen = dict(getattr(self, '_grid_seen', None) or {})
            state = getattr(self, '_autonomy', None)
            if state is not None and state.get('execution_id') != execution_id:
                state = self._autonomy = None
        if not execution_id or coordinator == me or not participating or not continuous:
            return
        status = local.get('motion_run_status')
        status = status if isinstance(status, Mapping) else {}
        if not status.get('group_execution') or str(status.get('execution_id') or '') != execution_id:
            return
        phase = str(status.get('phase') or '')
        # 진행 PC 가 안 보이거나 · 보이지만 내 실행을 잃었다(재시작 · 실행 없음) · 끊김 시험 I
        master_gone = (
            self._registry.status(coordinator) == 'offline'
            or self._coordinator_lost_run(coordinator, execution_id)
        )
        # 운영시간은 진행 PC 가 실어 보낸 값으로 · 슬레이브에 스케줄이 없어도 된다 · 수정 목록 182
        # (전에는 이 PC 의 스케줄 모드 + 제 스케줄 운영시간이어야 했다 · 178 ④) · 끔(off) 모드는 잇지 않는다
        operating = (
            operating_until > time.time()
            and str(local.get('operation_mode') or '') != 'off'
        )
        if state is None:
            if not master_gone or phase not in self._BARRIER_PHASES:
                return
            if not operating:
                self._autonomy_note(execution_id, '진행 PC 미확인: 운영시간 정보 없음 또는 종료로 자체 진행 생략')
                return
            if seen.get('execution_id') != execution_id or float(seen.get('period') or 0.0) <= 0.0:
                self._autonomy_note(execution_id, '진행 PC 미확인: 주기 정보 없음(2회차 전)으로 자체 진행 생략')
                return
            state = self._autonomy = {'execution_id': execution_id, 'stage': 'idle'}
            self._warn(f'진행 PC {coordinator} 안 보임 · 눈금대로 스스로 이어 감 · 주기 {seen["period"]:.3f} s')
        if not master_gone:
            # 진행 PC 가 돌아왔다 · 놓지 않는다 · 이미 잡은 회차(초기화 예약)는 마저 시작하고 새 회차는 잡지
            # 않는다 · 회차 끝 장벽에서 진행 PC 의 합류(`join` → 경계에서 넣음)를 기다린다 · 전에는 회차를 마치고
            # 놓아(178 ④) 다시 들어오기까지 1회차 이상 쉬었다 · 수정 목록 183 · 오래 안 오면 `_enforce_barrier_wait`
            if not (state.get('stage') == 'initializing' and phase == 'group_cycle_initialized'):
                if phase in self._BARRIER_PHASES:
                    self._autonomy = None
                    self._warn(
                        '스스로 잇기 멈춤 · 진행 PC 다시 보임 · 놓지 않고 회차 끝에서 진행 PC 의 합류를 기다림'
                    )
                return
        elif not operating:
            # 운영시간 끝 · 제 회차를 마치면 놓는다
            if phase in self._BARRIER_PHASES and state.get('stage') != 'releasing':
                state['stage'] = 'releasing'
                why = '운영시간 끝(진행 PC 가 알려 준 시각)'
                self._warn(f'스스로 잇기 끝 · {why} · 회차를 마치고 놓음 · 기준점 주차 → 서보 OFF')
                # 진행 PC 가 없어도 평소 운영 종료와 같이 주차 → 서보 OFF · 끊김 시험 P
                self._leave_group_execution(f'자체 진행 종료: {why}', park_after=True)
            return
        stage = state.get('stage')
        now = time.monotonic()
        if phase in self._BARRIER_PHASES and stage in {'idle', 'started'}:
            init_sec = self._autonomy_init_sec(status)
            try:
                steps, start = next_grid_start(
                    last_start=float(seen['start']), period=float(seen['period']),
                    earliest=now + init_sec + self.AUTONOMY_INIT_MARGIN_SEC + 1.0,
                )
            except (KeyError, ValueError) as exc:
                self._leave_group_execution(f'자체 진행 실패: {exc}', rejoinable=True)
                return
            # 회차 번호는 하나씩 · 칸을 건너뛰어도(쉬어도) 이 PC 재생 관리자는 「끝낸 회차 + 1」 만 받는다
            completed = int(status.get('current_cycle') or status.get('group_cycle_number') or seen.get('cycle') or 0)
            cycle = completed + 1
            initialize_at = max(now + 0.3, start - init_sec - self.AUTONOMY_INIT_MARGIN_SEC)
            fake = GroupCommand()
            fake.execution_id = execution_id
            fake.cycle_number = completed
            fake.command_id = f'autonomy-init-{uuid.uuid4().hex}'
            result = self._call_local_control(
                self._local_initialize_payload(fake, 'group_initialize_at', initialize_at),
            )
            if not result.get('success'):
                self._leave_group_execution(
                    f'자체 진행: 회차 초기화 예약 실패 ({result.get("message") or "응답 없음"})',
                    rejoinable=True,
                )
                return
            state.update(stage='initializing', cycle=cycle, start=start)
            self.get_logger().info(
                f'스스로 잇기 · {cycle}회차 · 시작까지 {start - now:.1f} s'
                + (f' · {steps - 1}칸 건너뜀' if steps > 1 else '')
            )
            return
        if phase == 'group_cycle_initialized' and stage == 'initializing':
            result = self._autonomy_start_at(execution_id, state)
            if not result.get('success') and is_not_accepted_rejection(str(result.get('message') or '')):
                # 준비가 시작 시각보다 늦게 끝났다 · 빠지지 않고 다음 눈금으로 한 번 더 · 끊김 시험 A
                try:
                    _steps, later = next_grid_start(
                        last_start=float(seen['start']), period=float(seen['period']),
                        earliest=time.monotonic() + self.AUTONOMY_INIT_MARGIN_SEC,
                    )
                except (KeyError, ValueError):
                    later = 0.0
                if later > float(state['start']):
                    self._warn(
                        f'스스로 잇기 · {state["cycle"]}회차 시작 시각을 놓침 · '
                        f'{result.get("message") or ""} · 다음 눈금(시작까지 {later - time.monotonic():.0f} s)으로 다시 잡음'
                    )
                    state['start'] = later
                    result = self._autonomy_start_at(execution_id, state)
            if not result.get('success'):
                self._leave_group_execution(
                    f'자체 진행: 시작 예약 실패 ({result.get("message") or "응답 없음"})',
                    rejoinable=True,
                )
                return
            self._observe_group_start(
                execution_id, int(state['cycle']), float(state['start']), learn_period=False,
            )
            state['stage'] = 'started'

    #: 진행 PC 하트비트가 이만큼 계속 「실행 없음」 이면 내 실행을 잃은 것으로 본다 · 끊김 시험 I
    COORDINATOR_LOST_RUN_SEC = 5.0

    def _coordinator_lost_run(self, coordinator: str, execution_id: str) -> bool:
        """진행 PC 가 보이는데 내 실행을 쥐고 있지 않다(재시작 · 실행 없음) · 5 s 넘게 · 끊김 시험 I

        사용자 2026-11-08 「마스터 재시작돼도 슬레이브는 계속 재생」 · 전에는 진행 PC 가 offline 이 아니라서
        스스로 잇지 않고 회차 끝에 섰다(최대 1회차) · 진행 PC 가 **다른** 실행을 쥐었으면(새로 시작함) 잃은 것으로
        보지 않는다 · 그 실행이 경계에서 이 PC 를 넣는다(진행 PC 쪽 경계 맞춤 · `_drive_aligned_start`) ·
        진행 PC 가 일부러 세운 실행이면 하트비트를 보고 정지를 다시 보낸다(D · `_resend_stop_if_still_held`).
        """
        member = self._registry.member(coordinator) if coordinator else None
        watch = getattr(self, '_lost_run_watch', None) or {}
        if (
            member is None
            or str(member.execution_id or '')        # 내 실행이든 새 실행이든 쥐고 있다
            or int(member.protocol_version or 0) != GROUP_PROTOCOL_VERSION   # 칸 없는 옛 PC
        ):
            self._lost_run_watch = {}
            return False
        now = time.monotonic()
        key = (coordinator, execution_id)
        if watch.get('key') != key:
            self._lost_run_watch = {'key': key, 'since': now}
            return False
        if now - float(watch.get('since') or now) < self.COORDINATOR_LOST_RUN_SEC:
            return False
        if not watch.get('noted'):
            watch['noted'] = True
            self._warn(f'진행 PC {coordinator} 가 실행 {execution_id} 을 잃음(재시작 등) · 눈금대로 스스로 이어 감')
        return True

    def _autonomy_start_at(self, execution_id: str, state: Mapping[str, Any]) -> Dict[str, Any]:
        """스스로 잇기 · 잡아 둔 회차 시작을 이 PC 로컬 웹에 예약"""
        return self._call_local_control({
            'command': 'group_start_at',
            'execution_id': execution_id,
            'cycle_number': int(state['cycle']),
            'start_monotonic': float(state['start']),
            'network_operation_id': f'autonomy-start-{uuid.uuid4().hex}',
        })

    def _autonomy_note(self, execution_id: str, text: str) -> None:
        """스스로 잇지 못하는 이유 · 실행마다 한 번"""
        noted = getattr(self, '_autonomy_noted', None)
        if noted is None:
            noted = self._autonomy_noted = {}
        if noted.get(execution_id) == text:
            return
        noted[execution_id] = text
        self._warn(text)

    def _enforce_execution_membership(self) -> None:
        """하트비트가 끊긴(3 s) 참가 PC 를 뺀다 · 진행 PC 만 · 나머지는 계속 · 수정 목록 178

        회차 맞춤 연속 재생이 1회차를 시작한 뒤면 「연락 끊김」 · 풀기 없이 빼고 기억한다(`lost`) ·
        그 밖(시작 전 · 한 번 · 각자 재생 · 회차 후 정지 중)은 전처럼 풀기 · 수정 목록 183

        전에는 모든 PC 가 이 검사를 해서 누구든 끊긴 PC 를 보면 그룹 전체를 세우고
        GROUP_PARTICIPANT_DISCONNECTED 로 잠갔다(실물 NY 2026-11-07 09:35 · 재부팅 중인 PC 하나로 2번) ·
        참가 PC 는 진행 PC 가 안 보여도 세우지 않는다 · 제 회차는 끝까지 돈다(마스터가 다시 보이면 이어 간다).
        끊긴 PC 는 다시 보이고 정상이면 회차 경계에서 다시 들어온다(`_manage_rejoiners`).
        """
        with self._lock:
            if not self._execution.execution_id:
                return
            if self._execution.coordinator_id != self._config.pc_id:
                return
            if self._execution.state in {'stopped', 'error', 'releasing'}:
                return
            missing = [
                pc_id for pc_id in self._execution.participants
                if pc_id != self._config.pc_id
                and self._registry.status(pc_id) == 'offline'
            ]
            keep = self._merge_open()
        if not missing:
            return
        timeout = float(self._config.peer_timeout_sec)
        if keep:
            # 하트비트만 끊김 · 그 PC 는 제 회차를 계속 돈다 · 장벽에서만 빼고 풀기는 보내지 않는다 ·
            # 돌아오면 회차 경계에서 다시 합친다(`_manage_rejoiners` · 183) · 전에는 망이 돌아온 순간 도착한
            # 풀기가 재생 중인 헤드를 세웠다(실물 NY 2026-11-07 15:08 · 공유기 112 s)
            self._exclude_participants(
                {pc_id: f'연락 끊김: 하트비트 {timeout:g}초 이상 미수신 (재생 계속)' for pc_id in missing},
                left=True, keep_playing=missing,
            )
            return
        self._drop_member_only({
            pc_id: f'통신 단절 · 하트비트 {timeout:g}초 넘게 없음'
            for pc_id in missing
        })

    def _accept_execution_claim(
        self, message: GroupCommand, participants: tuple[str, ...]
    ) -> None:
        with self._lock:
            if message.coordinator_id not in participants:
                # 바쁜 마스터는 빠진 채 진행만 한다 · 마스터로 알려진 PC 만 받는다 · 수정 목록 136 ①
                member = self._registry.member(message.coordinator_id)
                if member is None or not member.is_master:
                    raise ValueError('임시 진행 PC가 그룹 실행 참가 목록에 없습니다')
            # 참가 목록은 **진행 PC 가 정한다** · 수정 목록 30-1 · 전에는 이 PC 가
            # 기억하는 참가 PC 전부와 같아야 했다 · 1대가 빠지면 전부 거절했다
            if self._execution.execution_id and self._execution.execution_id != message.execution_id:
                # Deterministic arbitration prevents two simultaneous initiators
                # from leaving the group split between different executions.
                winner = min(self._execution.coordinator_id, message.coordinator_id)
                if winner != message.coordinator_id:
                    raise ValueError('다른 임시 진행 PC의 그룹 실행이 이미 활성 상태입니다')
                previous_execution_id = self._execution.execution_id
                self._call_local_control({
                    'command': 'group_cancel',
                    'execution_id': previous_execution_id,
                    'network_operation_id': f'claim-replaced-{uuid.uuid4().hex}',
                })
                self._execution.reset()
                self._clear_active_execution()
            if self._execution.execution_id != message.execution_id:
                self._execution.activate_claim(
                    message.execution_id, message.coordinator_id, participants,
                )
                self._execution.target_cycle_count = _message_uint32(
                    message, 'target_cycle_count'
                )
            else:
                self._execution.coordinator_id = message.coordinator_id
                self._execution.participants = participants
            if message.coordinator_id != self._config.pc_id:
                # 진행 PC 의 운영시간 끝 · 이 실행 동안 스스로 잇기의 기준 · 수정 목록 182
                self._execution.operating_until = max(
                    float(getattr(message, 'operating_until_unix_sec', 0.0) or 0.0), 0.0,
                )
                self._trigger_sync_status = {
                    'trigger_sync_state': 'sync_waiting',
                    'trigger_sync_uncertainty_ms': 0.0,
                    'trigger_sync_source': 'dds_relative_monotonic',
                    'coordinator_id': message.coordinator_id,
                }

    def _require_active_command(
        self, message: GroupCommand, participants: tuple[str, ...]
    ) -> None:
        with self._lock:
            if (
                message.execution_id != self._execution.execution_id
                or message.coordinator_id != self._execution.coordinator_id
                or participants != self._execution.participants
            ):
                raise ValueError('그룹 실행 ID·임시 진행 PC·참가 목록이 일치하지 않습니다')

    def _local_group_execution_id(self) -> str:
        status = self._local_status.get('motion_run_status')
        if isinstance(status, Mapping) and status.get('group_execution'):
            return str(status.get('execution_id') or '')
        return ''

    @staticmethod
    def _resolve_motion_cycle(local_status: Mapping[str, Any]) -> int:
        """Return motion_run display_cycle when available."""
        if not isinstance(local_status, Mapping):
            return 0
        return int(
            local_status.get('display_cycle')
            or local_status.get('group_cycle_number')
            or local_status.get('current_cycle')
            or 0
        )

    def _drop_released(self) -> set[str]:
        """풀기(drop release)로만 놓은 실행 번호 · 그 실행의 `join` 은 받는다 · 수정 목록 181"""
        ids = getattr(self, '_drop_released_execution_ids', None)
        if ids is None:
            ids = self._drop_released_execution_ids = set()
        return ids

    def _stop_command_matches(
        self, execution_id: str, participants: tuple[str, ...],
    ) -> bool:
        if not execution_id:
            return False
        with self._lock:
            local_execution_id = self._execution.execution_id
            local_participants = self._execution.participants
        if (
            execution_id == local_execution_id
            and (
                not local_participants
                or set(local_participants) == set(participants)
            )
        ):
            return True
        return execution_id == self._local_group_execution_id()

    def _trusted_coordinator(self, coordinator_id: str, participants: tuple[str, ...]) -> bool:
        """명령을 보낸 PC 를 믿나 · 참가 목록에 있거나 · 이 PC 가 쥔 실행의 진행 PC 거나 · 그룹 마스터

        바쁜 마스터는 참가자에서 빠진 채 진행만 한다(수정 목록 136 ①) · 그래서 「보낸 PC 가 참가
        목록에 있어야」 만으로는 그 마스터의 명령을 못 받는다 · 모르는 PC(마스터 아님)는 그대로 막는다.
        """
        coordinator_id = str(coordinator_id or '')
        if not coordinator_id:
            return False
        if coordinator_id in participants:
            return True
        if coordinator_id == self._execution.coordinator_id:
            return True
        member = self._registry.member(coordinator_id)
        return bool(member is not None and member.is_master)

    def _already_released(self, message: GroupCommand, participants: tuple[str, ...]) -> bool:
        """이 PC 는 그 실행을 이미 놓았나 · 연동 노드도 로컬 재생도 그 실행이 아니다 · 수정 목록 136 ③"""
        execution_id = str(message.execution_id or '')
        if not execution_id or self._config.pc_id not in participants:
            return False
        if not self._trusted_coordinator(message.coordinator_id, participants):
            return False
        with self._lock:
            holding = self._execution.execution_id == execution_id
        return not holding and self._local_group_execution_id() != execution_id

    def _runs_execution_here(self, execution_id: str, participants: tuple[str, ...]) -> bool:
        """이 PC 가 그 그룹 실행을 실제로 도나 · 참가 목록에 있거나 로컬 재생이 그 실행이다 · 수정 목록 136 ②"""
        if self._config.pc_id in tuple(participants or ()):
            return True
        return bool(execution_id) and self._local_group_execution_id() == str(execution_id)

    def _require_stop_command(
        self, message: GroupCommand, participants: tuple[str, ...]
    ) -> None:
        if self._config.pc_id not in participants:
            raise ValueError('그룹 정지 요청에 현재 PC가 포함되지 않았습니다')
        if not self._trusted_coordinator(message.coordinator_id, participants):
            raise ValueError('그룹 정지 요청 발신 PC가 참가 목록에 없습니다')
        if not message.execution_id:
            return
        if self._stop_command_matches(message.execution_id, participants):
            return
        # Allow stopping if the master explicitly targets this PC, even if participants list changed
        if message.execution_id == self._execution.execution_id:
            return
        raise ValueError('그룹 정지 요청의 실행 ID·참가 목록이 일치하지 않습니다')

    def _local_schedule_ns(self, message: GroupCommand) -> int:
        with self._lock:
            if self._trigger_sync_status.get('trigger_sync_state') != 'ready':
                raise ValueError('DDS 트리거 동기화 상태를 확인하세요')
            local_target_ns = coordinator_to_local_ns(
                int(message.scheduled_monotonic_ns),
                self._local_sync_offset_ns,
            )
        remaining_ns = local_target_ns - time.monotonic_ns()
        if remaining_ns < int(self._config.schedule_ack_margin_sec * 1_000_000_000):
            raise ValueError('그룹 예약 트리거의 준비 여유가 부족합니다')
        return local_target_ns

    def _local_readiness(self) -> Dict[str, Any]:
        """이 PC 가 지금 시작할 수 있는가 · **예산은 설정 하나에서 나온다** · §6-297

        전에는 여기서 4초를 기다리는데 브리지는 안에서 최대 10초를 썼다 ·
        그래서 모터가 멀쩡해도 「로컬 Web Bridge 응답 없음: timed out」이 떴고,
        정작 원인(모터 피드백 끊김)은 어디에도 안 실렸다.

        기다리는 시간은 `prepare_timeout_sec` 하나가 정한다 · 그 값을 함께
        보내서 브리지가 그보다 짧게 쓰도록 한다.
        """
        budget = max(1.5, float(self._config.prepare_timeout_sec))
        return self._local_http(
            '/api/coordination/local-readiness',
            # 구간 재생 · 재생 목록 1번이 구간 시작보다 짧으면 브리지가 거절한다(→ 이 PC 만 빠짐) · 2026-10-16
            {'budget_sec': budget, **self._segment_fields()},
            timeout_sec=budget,
        )

    def _segment_fields(self) -> Dict[str, float]:
        """지금 그룹 실행의 구간 재생 · 로컬 브리지 · 스피커 알림에 싣는 칸 · 0/0 = 통째로"""
        return motion_segment.fields(
            float(getattr(self._execution, 'segment_start_sec', 0.0) or 0.0),
            float(getattr(self._execution, 'segment_end_sec', 0.0) or 0.0),
        )

    def _call_local_control(
        self, payload: Mapping[str, Any], *, timeout_sec: float = 4.0,
    ) -> Dict[str, Any]:
        """이 PC 로컬 명령 하나 · 재생 관리자 · 감독에 바로(로컬 연결) · 웹만 아는 일은 웹 · 수정 목록 209 · 207

        전에는 모두 웹(HTTP `/api/coordination/local-control`) → ROS → 재생 관리자였다 · 웹이 바쁘면 그룹 예약 확인이
        늦어(130 · 153 · 171 · 179) 여유 바닥 · 다시 시도를 덧댔다 · 이제 그룹 예약 · 풀기 · 합류 확정 · 정지 · 회차 후
        정지는 로컬 DDS 로 바로 · 웹 길은 준비가 끝나지 않은 초기 위치 예약(시간표) · 복귀 준비 · 운영 종료 주차 ·
        운영 로그 · 로컬 연결이 없을 때(되돌리기 · 종료 중) · 시간표 구동부(`clock_driver`)도 이 문 하나를 쓴다.
        """
        link = self._runtime_link()
        if link is not None:
            try:
                direct = self._direct_local_control(link, payload, timeout_sec=float(timeout_sec))
            except LinkUnavailable as exc:
                direct = None
                self._note_link_fallback(str(payload.get('command') or ''), str(exc))
            if direct is not None:
                return direct
        return self._local_http(
            '/api/coordination/local-control', payload,
            timeout_sec=timeout_sec,
        )

    def _note_link_fallback(self, command: str, reason: str) -> None:
        """로컬 연결로 못 보내 웹 길로 되돌림 · 같은 사유는 한 번만"""
        key = (command, reason)
        if getattr(self, '_link_fallback_noted', None) == key:
            return
        self._link_fallback_noted = key
        self._warn(f'[로컬 연결] {command} · 웹 길로 되돌림 · {reason}')

    def _direct_local_control(
        self, link: LocalLink, payload: Mapping[str, Any], *, timeout_sec: float,
    ) -> Optional[Dict[str, Any]]:
        """재생 관리자에 바로 보낼 수 있으면 보내고 답 · 웹만 아는 일이면 None · 보낼 수 없으면 `LinkUnavailable`"""
        command = str(payload.get('command') or '')
        if command in _STOP_COMMANDS:
            return self._direct_stop(link, payload, timeout_sec=timeout_sec)
        if command == 'stop_after_cycle':
            if str(payload.get('reason') or '') == SCHEDULE_END_REASON:
                # 운영 종료 · 회차 뒤 기준점 주차 → 서보 OFF 는 웹(`schedule_end`)이 한다 · 웹 길
                return None
            return group_run_request.stop_after_cycle_result(link.request(
                'stop_after_cycle', group_run_request.stop_after_cycle_request(payload),
                timeout_sec=timeout_sec,
            ))
        if command == 'group_prepare':
            # 새 세션 · 준비 검사가 통과한 재생 파일 · 실행 설정으로 · 없으면(시간표 · 준비를 안 거친 길) 웹 길
            run_request = self._run_request_for(str(payload.get('execution_id') or ''))
            if not run_request:
                return None
            selection = {key: run_request[key] for key in ('motion_file_id', 'mapping_file_id') if key in run_request}
            runtime, _received = link.runtime()
            body = group_run_request.prepare_request(
                command, payload, selection,
                automation=lambda: runtime.get('automation') if isinstance(runtime.get('automation'), Mapping) else {},
            )
            return link.request('group_prepare', body, timeout_sec=timeout_sec, stamp=run_request)
        target = _RUNTIME_DIRECT.get(command)
        if not target:
            return None   # 준비 · 복귀 준비 · 운영 로그 · 모르는 명령 · 웹 길
        if target == 'group_cancel':
            body = {'execution_id': str(payload.get('execution_id') or '')}
            cause = stop_fence.cause_text(payload.get('cause'))
            if cause:
                # 시작 전 풀기 · 참가 PC 로그 「재생 정지 · 그룹 정지 · 진행 PC」 · H2
                body['cause'] = cause
            return group_run_request.cancel_result(link.request(target, body, timeout_sec=timeout_sec))
        if target == 'group_join_commit':
            return link.request(target, group_run_request.join_commit_request(payload), timeout_sec=timeout_sec)
        if target == 'group_cycle_at':
            # 시간표 재생 회차 명령 · 웹 길(`local_motion_control`)과 같은 본문 · 세대 · 실행 컨텍스트는 재생 관리자 상태의
            # 것(`LocalLink.stamp` · 서 있는 그룹 세션은 컨텍스트를 못 바꾼다) · 수정 목록 206 · 209
            return link.request(target, group_run_request.cycle_request(payload), timeout_sec=timeout_sec)
        run_request = self._run_request_for(str(payload.get('execution_id') or ''))
        selection = {key: run_request[key] for key in ('motion_file_id', 'mapping_file_id') if key in run_request}
        return link.request(
            target, group_run_request.schedule_request(target, payload, selection),
            timeout_sec=timeout_sec,
        )

    def _direct_stop(
        self, link: LocalLink, payload: Mapping[str, Any], *, timeout_sec: float,
    ) -> Dict[str, Any]:
        """즉시 정지 · 감독 안전 정지 먼저 · 그다음 재생 관리자 `stop` · 웹 `coordination_stop_now` 와 같은 순서 · 209

        그 실행을 돌지 않는 이 PC 의 단독 재생 · 조그는 세우지 않는다(`group_stop_skip_reason` · 136) ·
        재생 관리자 세대를 모르면(실행 설정 없음 · 그때는 재생도 없다) 안전 정지만 하고 재생 관리자 쪽은 웹 길.
        """
        runtime, _received = link.runtime()
        safety, _safety_at = link.safety()
        skipped = group_stop_skip_reason(runtime, safety, str(payload.get('execution_id') or ''))
        if skipped:
            return {'success': True, 'ignored': True, 'message': skipped}
        # 정지 이유 · 감독 표지와 재생 정지 요청 둘 다에 · 어느 쪽이 먼저 닿아도 같은 글 · H2
        cause = stop_fence.cause_text(payload.get('cause'))
        request_id = link.safety_stop(cause)
        try:
            result = link.request('stop', {'cause': cause} if cause else {}, timeout_sec=timeout_sec)
        except LinkUnavailable:
            fallback = self._local_http('/api/coordination/local-control', payload, timeout_sec=timeout_sec)
            return {**fallback, 'safety_stop': {'success': True, 'request_id': request_id}}
        return {**result, 'safety_stop': {'success': True, 'request_id': request_id}}

    def _remember_run_request(self, execution_id: str, result: Mapping[str, Any]) -> None:
        """준비 검사가 통과한 재생 파일 · 실행 설정 · 그 실행의 초기 위치 예약을 재생 관리자에 바로 · 207"""
        stamp = result.get('run_request') if isinstance(result, Mapping) else None
        if not execution_id or not isinstance(stamp, Mapping):
            return
        with self._lock:
            requests = getattr(self, '_run_requests', None)
            if requests is None:
                requests = self._run_requests = {}
            # 지금 실행 것만 남긴다 · 실행이 바뀌면 옛 것은 쓸 일이 없다
            for key in [key for key in requests if key != execution_id]:
                if key != self._execution.execution_id:
                    requests.pop(key, None)
            requests[execution_id] = dict(stamp)

    def _run_request_for(self, execution_id: str) -> Dict[str, Any]:
        with self._lock:
            return dict((getattr(self, '_run_requests', None) or {}).get(execution_id) or {})

    def _issue_stop_now(
        self, *, execution_id: str, participants: tuple[str, ...],
        cycle_number: int, command_id: str = '', cause: str = '',
    ) -> SafetyStopOutcome:
        """`cause` · 정지 이유 한 줄 · 이 PC 재생 정지와 참가 PC 명령(`stop_reason`)에 싣는다 · H2"""
        cause = stop_fence.cause_text(cause)
        with self._lock:
            self._cancelled_execution_ids.add(str(execution_id))
            # 「연락 끊김」 으로 그대로 재생하는 PC 도 즉시 정지는 받는다 · 183
            reach = tuple(sorted(set(participants or ()) | set(self._lost_ids(execution_id))))
            self._remember_stop(str(execution_id), reach or tuple(participants or ()), int(cycle_number))
        stop_message = self._new_command(
            command='stop_now', execution_id=execution_id,
            cycle_number=cycle_number, participants=reach or participants,
            command_id=command_id, stop_reason=cause,
        )

        def local_stop() -> Mapping[str, Any]:
            # 그 실행을 돌지 않는 이 PC(바빠서 빠진 마스터)는 세우지 않는다 · 단독 재생 · 조그가 섰다 ·
            # 실행 번호를 실어 브리지도 한 번 더 거른다 · 수정 목록 136 ② (실물 V-4 · V-5)
            if not self._runs_execution_here(str(execution_id), tuple(participants or ())):
                return {'success': True, 'skipped': True, 'message': '현재 PC는 해당 그룹 실행 미참가'}
            return self._call_local_control({
                'command': 'stop_now',
                'execution_id': execution_id,
                'network_operation_id': stop_message.command_id,
                'cause': cause or '그룹 정지',
            }, timeout_sec=3.0)

        return self._safety_stop.stop_now(
            local_stop,
            lambda: self._command_pub.publish(stop_message),
        )

    #: 보낸 즉시 정지를 기억하는 시간 · 그 사이 옛 실행을 쥔 채 다시 보이는 PC 에 다시 보낸다 · 끊김 시험 D
    STOP_RESEND_MEMORY_SEC = 1800.0
    #: 같은 PC 에 다시 보내는 간격
    STOP_RESEND_INTERVAL_SEC = 2.0

    def _stopped_recently(self) -> Dict[str, Dict[str, Any]]:
        """이 PC 가 보낸 즉시 정지 · {실행 번호: 참가 목록 · 회차 · 기억 끝 · PC별 마지막 재발행} · 락 안에서"""
        stopped = getattr(self, '_stopped_recently_ids', None)
        if stopped is None:
            stopped = self._stopped_recently_ids = {}
        return stopped

    def _remember_stop(self, execution_id: str, participants: tuple, cycle_number: int) -> None:
        """락 안에서 · 30분 지난 것은 지운다"""
        if not execution_id:
            return
        now = time.monotonic()
        stopped = self._stopped_recently()
        for key in [key for key, entry in stopped.items() if float(entry.get('until') or 0.0) < now]:
            del stopped[key]
        stopped[execution_id] = {
            'participants': tuple(participants), 'cycle': int(cycle_number),
            'until': now + self.STOP_RESEND_MEMORY_SEC, 'sent': {},
        }

    def _resend_stop_if_still_held(self, pc_id: str, execution_id: str) -> None:
        """정지한 실행을 아직 쥔 PC 가 보이면 즉시 정지를 다시 보낸다 · 끊김 시험 D

        명령 토픽은 VOLATILE 이라 끊긴 PC 에 보낸 정지는 사라진다 · 다시 붙은 PC 는 하트비트에 옛 실행 번호를
        싣고 혼자 재생을 이어 갔다(실물 floating2 · 약 11분) · 참가 목록 · 회차는 처음 보낸 그대로 ·
        그 PC 가 목록에 없었으면 넣는다 · 새 실행으로 옮긴 PC 는 번호가 달라 받지 않는다.
        """
        execution_id = str(execution_id or '')
        if not execution_id or not pc_id or pc_id == self._config.pc_id:
            return
        now = time.monotonic()
        with self._lock:
            entry = self._stopped_recently().get(execution_id)
            if entry is None:
                return
            if float(entry.get('until') or 0.0) < now:
                del self._stopped_recently()[execution_id]
                return
            if execution_id == self._execution.execution_id:
                return
            sent = entry.setdefault('sent', {})
            if now - float(sent.get(pc_id) or 0.0) < self.STOP_RESEND_INTERVAL_SEC:
                return
            sent[pc_id] = now
            counts = entry.setdefault('count', {})
            counts[pc_id] = int(counts.get(pc_id) or 0) + 1
            count = counts[pc_id]
            participants = tuple(sorted(set(entry.get('participants') or ()) | {pc_id}))
            cycle_number = int(entry.get('cycle') or 0)
        if count == 1 or count % 15 == 0:
            # 로그는 처음 · 그 뒤 30 s 마다 한 번
            self._warn(f'정지한 실행을 아직 쥔 PC · {pc_id} · 즉시 정지 다시 보냄({count}번째) · {execution_id}')
        self._command_pub.publish(self._new_command(
            command='stop_now', execution_id=execution_id,
            cycle_number=cycle_number, participants=participants,
        ))

    def _lost_ids(self, execution_id: str) -> tuple:
        """진행 PC · 그 실행의 「연락 끊김」 PC(풀지 않고 재생 계속) · 정지 명령은 이 PC 들도 받는다 · 183"""
        if not execution_id or execution_id != self._execution.execution_id:
            return ()
        if self._execution.coordinator_id != self._config.pc_id:
            return ()
        lost = getattr(self._execution, 'lost', None) or {}
        return tuple(pc_id for pc_id in lost if pc_id != self._config.pc_id)

    def _local_http(
        self, path: str, payload: Optional[Mapping[str, Any]] = None,
        *, timeout_sec: float = 4.0,
    ) -> Dict[str, Any]:
        base_url = getattr(self, '_local_web_base_url', 'http://127.0.0.1:8000')
        url = f'{base_url}{path}'
        data = None
        method = 'GET'
        headers: Dict[str, str] = {}
        if payload is not None:
            data = json.dumps(dict(payload), separators=(',', ':')).encode('utf-8')
            method = 'POST'
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=float(timeout_sec)) as response:
                value = json.loads(response.read(MAX_LOCAL_BODY_BYTES).decode('utf-8'))
            return value if isinstance(value, dict) else {
                'success': False, 'message': '로컬 응답 형식 오류'
            }
        except (OSError, ValueError, urllib.error.URLError) as exc:
            return {'success': False, 'message': f'로컬 Web Bridge 응답 없음: {exc}'}

    def _fetch_bridge_fields(self) -> Dict[str, Any]:
        """웹 쪽 칸 한 번 · 늦거나 실패하면 지난 값 · 이것으로 빠지거나 서지 않는다 · 수정 목록 209

        로컬 연결이 없는 동안(웹 길로 되돌림)은 「살아 있음」 토픽을 낼 수 없다 · 그때만 `?link=down` 을 붙여 이 질문을
        웹 역감시의 「살아 있음」 으로 세게 한다 · 안 그러면 되돌리기 길의 그룹 재생(시간표 회차 명령 포함)을 웹이 바로 세웠다
        """
        path = '/api/coordination/local-status'
        if self._runtime_link() is None:
            path += '?link=down'
        result = self._local_http(path, timeout_sec=BRIDGE_FIELDS_HTTP_TIMEOUT_SEC)
        if result.get('bridge_state') != 'ok':
            raise OSError(result.get('message') or '로컬 웹 서비스 상태 응답 없음')
        return result

    def _runtime_link(self) -> Optional[LocalLink]:
        """재생 관리자 · 감독 로컬 연결 · 없거나 끊겼으면 None(그때는 웹 길) · 수정 목록 209"""
        link = getattr(self, '_local_link', None)
        return link if link is not None and link.up else None

    def _open_local_link(self, config_path: Path) -> Optional[LocalLink]:
        """로컬 도메인(모터 · 웹 서비스와 같은 `group_env.local_target`)에 연결 · 못 열면 None · 웹 길 그대로"""
        try:
            resolved = dict(group_env.resolve(Path(config_path)))
        except Exception:  # noqa: BLE001 · 설정을 못 읽어도 그룹 도메인으로 셈
            resolved = {}
        resolved['domain_id'] = int(self._config.dds_domain_id)
        resolved.setdefault('local_domain_id', None)
        domain, loopback = group_env.local_target(resolved, os.environ)
        link = LocalLink(logger=self.get_logger().warn)
        if link.start(domain_id=domain, localhost_only=loopback):
            self.get_logger().info(
                f'재생 관리자 · 감독 로컬 연결 · 도메인 {domain}'
                + (' · 루프백' if loopback else ' · 네트워크(되돌리기 방식)')
            )
            return link
        self.get_logger().error(
            f'재생 관리자 로컬 연결을 열지 못함 · 웹 길(HTTP)로 · {link.error}'
        )
        return None

    def _publish_alive(self) -> None:
        """연동 노드 「살아 있음」 · 로컬 도메인 · 웹 역감시 · 0.5 s 마다 · 수정 목록 209"""
        link = self._runtime_link()
        if link is None:
            return
        now = time.monotonic()
        if now - float(getattr(self, '_alive_published_at', 0.0) or 0.0) < ALIVE_INTERVAL_SEC:
            return
        self._alive_published_at = now
        with self._lock:
            execution_id = self._execution.execution_id
        link.alive({
            'pc_id': self._config.pc_id,
            'boot_id': getattr(self, '_boot_id', ''),
            'pid': os.getpid(),
            'execution_id': execution_id,
        })

    def _consume_local_runtime_status(self) -> None:
        """이 PC 상태 한 장 · 재생 · 안전 상태는 로컬 연결 · 웹 쪽 칸은 웹(늦으면 지난 값) · 수정 목록 209

        전에는 여기서 「웹 상태를 1.5 s 못 받음」 이면 이 PC 를 그룹에서 뺐다(172) · 웹이 잠깐 느린 것으로
        재생 중인 PC 가 빠져서(188 ④ 실물 NY 2026-11-09 00:48 floating1) 「회차 끝까지 버팀」 · 「연동 노드 자체
        멈춤이면 한 번 더 물음」(184 B)을 덧댔다 · 이제 웹은 그룹 판단에 쓰이지 않는다 · 남은 판정은 하나 ·
        재생 관리자 상태가 `RUNTIME_SILENT_SEC` 넘게 끊기면(고장 검출기) 이 PC 만 빠진다(`_watch_runtime_link`).
        """
        sample = self._local_runtime_monitor.snapshot()
        bridge = sample.get('status')
        bridge = dict(bridge) if isinstance(bridge, Mapping) else {}
        received_monotonic = float(sample.get('received_monotonic') or 0.0)
        now = time.monotonic()
        # 웹이 알린 「준비 끝」 · 새로 받은 답만 · 표시 · 기록만(빠짐 판단 아님) · 수정 목록 202
        readiness = self._bridge_ready_tracker()
        readiness.observe(bridge, received_monotonic)
        self._note_bridge_startup_overdue(readiness, now)
        link = self._runtime_link()
        if link is not None:
            runtime, runtime_at = link.runtime()
            safety, _safety_at = link.safety()
            merged = {
                key: value for key, value in bridge.items()
                if key not in {'motion_run_status', 'safety_status'}
            }
            merged['motion_run_status'] = runtime
            merged['safety_status'] = safety
        else:
            # 로컬 연결이 없다(열지 못함 · 종료 중) · 웹이 주는 재생 · 안전 상태로(되돌리기 길) · 빠짐 판단 없음
            if not bridge:
                return
            merged = bridge
            runtime_at = 0.0
        with self._lock:
            self._local_status = merged
        if link is not None:
            self._watch_runtime_link(link, runtime_at, now)
        self._publish_local_alarm_if_changed()

    def _watch_runtime_link(self, link: LocalLink, runtime_at: float, now: float) -> None:
        """재생 관리자 상태 끊김 · **고장 검출기** · 그룹 실행에 들어 있을 때만 · 수정 목록 209

        재생 관리자가 죽었거나 실행기가 멈춤 · 이 PC 는 그룹 명령을 받을 수 없다 · 이 PC 만 빠진다(복귀 권유는 받는다) ·
        나머지 PC 는 그대로 · 상태가 다시 오면 기록을 지운다.
        """
        self._clear_runtime_loss_if_back(runtime_at)
        me = self._config.pc_id
        with self._lock:
            execution_id = self._execution.execution_id
            in_group = me in self._execution.participants or self._execution.join_cycle > 0
        if not execution_id or not in_group:
            return
        since = max(float(runtime_at or 0.0), float(getattr(link, 'started_at', 0.0) or 0.0))
        quiet = now - since
        if quiet <= RUNTIME_SILENT_SEC:
            return
        if getattr(self, '_runtime_silent_execution', '') == execution_id:
            return
        self._runtime_silent_execution = execution_id
        detail = (
            f'재생 관리자 상태 {quiet:.1f}초간 미수신 (0.5초 주기, 한도 {RUNTIME_SILENT_SEC:.0f}초)'
            if runtime_at else f'재생 관리자 상태 수신 이력 없음({quiet:.1f}초)'
        )
        self._drop_self_for_runtime_loss(detail)

    def _drop_self_for_runtime_loss(self, detail: str) -> None:
        """이 PC 재생 관리자가 끊겼다 · 이 PC 만 빠진다 · 기록(잠그지 않음) · 다시 받으면 지움 · 수정 목록 209"""
        with self._lock:
            execution_id = self._execution.execution_id
            participants = tuple(self._execution.participants)
        if not execution_id:
            return
        message = f'{self._config.pc_id} 재생 관리자 상태 중단: 현재 PC만 그룹에서 제외 ({detail})'
        with self._lock:
            self._runtime_loss = {
                'active': True,
                'code': RUNTIME_LOST_CODE,
                'grade': 1,
                'latched': False,
                'execution_id': execution_id,
                'participants': list(participants),
                'message': message,
                'occurred_at': time.time(),
                'lost_monotonic': time.monotonic(),
            }
        self.get_logger().error(f'[로컬 상태 끊김] {message} · 잠그지 않음')
        self._drop_member_only({self._config.pc_id: f'재생 관리자 상태 중단: {detail}'}, rejoinable=True)

    def _clear_runtime_loss_if_back(self, runtime_at: float) -> None:
        """끊김 뒤 재생 관리자 상태를 다시 받았다 · 기록을 지우고 모터 동작 로그에 남긴다 · 수정 목록 209"""
        with self._lock:
            loss = dict(getattr(self, '_runtime_loss', None) or {})
            if not loss.get('active'):
                return
            if float(runtime_at or 0.0) <= float(loss.get('lost_monotonic') or 0.0):
                return
            self._runtime_loss = {}
            self._runtime_silent_execution = ''
        text = f'{loss.get("message")}. 재생 관리자 상태 수신 재개 (잠금 없음)'
        self.get_logger().info(text)
        self._note_group(
            str(loss.get('execution_id') or ''), 'group_runtime_lost', text,
            {'participants': list(loss.get('participants') or ())},
        )

    #: PC 1대 재생에서 「돌고 있다」 로 보는 단계 · 초기 이동부터 빨리 읽어 첫 회차 시작을 놓치지 않는다
    _SOLO_BUSY_STATES = frozenset({'initializing', 'running', 'verifying', 'waiting', 'recovering'})

    def _local_motion_status(self) -> Mapping[str, Any]:
        with self._lock:
            status = (getattr(self, '_local_status', None) or {}).get('motion_run_status')
        return status if isinstance(status, Mapping) else {}

    def _local_motion_file_id(self) -> str:
        return str(self._local_motion_status().get('motion_file_id') or '')

    def _announce_solo_motion(self) -> None:
        """PC 1대 재생도 스피커가 듣게 · 회차마다 `start_at` 한 번 · 멈추면 정지 사건 · 수정 목록 38

        그룹 재생은 마스터가 `start_at` 을 보내므로 여기서는 안 보낸다 · 참가자를 **이 PC 하나**로
        적어 같은 그룹의 다른 로봇 PC 는 무시한다(`_command_callback` 이 참가자를 본다) ·
        그룹 ID 가 없으면(연동 미설정) 보내지 않는다 · 스피커는 같은 그룹 ID 로 듣는다.
        """
        if not getattr(self._config, 'configured', False) or not self._config.group_id:
            return
        status = self._local_motion_status()
        if status.get('group_execution'):
            self._solo_announced_key = None
            return
        state = str(status.get('state') or '')
        previous = getattr(self, '_solo_announced_key', None)
        if state == 'running':
            started_at = float(status.get('phase_started_at') or 0.0)
            cycle = int(status.get('current_cycle') or status.get('cycle_count') or 1)
            key = (str(status.get('motion_file_id') or ''), cycle, round(started_at, 3))
            if not started_at or key == previous:
                return
            self._solo_announced_key = key
            execution_id = f'solo-{self._config.pc_id}-{int(started_at * 1000)}'
            command = self._new_command(
                command='start_at',
                execution_id=execution_id,
                cycle_number=cycle,
                participants=(self._config.pc_id,),
                command_id=f'solo-{uuid.uuid4().hex}',
                run_mode=str(status.get('run_mode') or ''),
                motion_file_id=key[0],
                # 이미 시작했다 · 음수 · 스피커가 받은 시각에서 빼서 같은 순간에 맞춘다
                start_delay_sec=started_at - time.time(),
                # 구간 재생 · 스피커가 그 시각부터 · 2026-10-16
                segment_start_sec=float(status.get('segment_start_sec') or 0.0),
                segment_end_sec=float(status.get('segment_end_sec') or 0.0),
            )
            self._remember_own_command(command.command_id)
            self._command_pub.publish(command)
            return
        if previous is not None and state in {'stopped', 'error', 'idle', 'completed'}:
            self._solo_announced_key = None
            if state in {'stopped', 'error'}:
                event = GroupEvent()
                event.group_id = self._config.group_id
                event.execution_id = f'solo-{self._config.pc_id}'
                event.command_id = ''
                event.pc_id = self._config.pc_id
                event.boot_id = self._boot_id
                event.event = 'solo_stopped'
                event.state = state
                event.sequence = self._next_sequence()
                _set_stamp(event.occurred_at, time.time())
                event.success = state != 'error'
                event.message = str(status.get('message') or state)[:512]
                self._event_pub.publish(event)

    def _remember_own_command(self, command_id: str) -> None:
        """내가 보낸 PC 1대 알림이 내 명령 처리로 돌아오지 않게 · 이미 본 명령으로 적어 둔다"""
        with self._lock:
            seen = getattr(self, '_seen_commands', None)
            if isinstance(seen, dict):
                seen[command_id] = time.monotonic()

    def _publish_local_alarm_if_changed(self) -> None:
        safety = self._local_status.get('safety_status')
        safety = safety if isinstance(safety, Mapping) else {}
        grade = int(safety.get('servo_alarm_grade') or 0)
        active = safety.get('servo_alarm_active')
        active = active if isinstance(active, list) else []
        first = active[0] if active and isinstance(active[0], Mapping) else {}
        key = (grade, tuple(
            (int(item.get('axis') or -1), int(item.get('code') or 0), int(item.get('grade') or 0))
            for item in active if isinstance(item, Mapping)
        ))
        if key == self._last_alarm_key:
            return
        self._last_alarm_key = key
        message = GroupAlarm()
        message.group_id = self._config.group_id
        message.execution_id = self._execution.execution_id
        message.pc_id = self._config.pc_id
        message.boot_id = self._boot_id
        message.sequence = self._next_sequence()
        _set_stamp(message.occurred_at, time.time())
        message.grade = grade
        message.motor_axis = int(first.get('axis') or -1)
        message.error_code = str(first.get('code') or '')
        message.error_source = 'servo_alarm'
        message.action = {
            1: '해당 에러축 정지·다음 회차 차단',
            2: '전체 모션 즉시 정지',
            3: '전체 모터 제어 차단',
        }.get(grade, '')
        message.message = str(safety.get('message') or '')[:512]
        message.active = grade > 0
        if self._joined and self._config.group_id:
            self._alarm_pub.publish(message)
        if self._execution.execution_id and not self._runs_execution_here(
            self._execution.execution_id, tuple(self._execution.participants),
        ):
            # 바빠서 빠진 진행 PC 의 알람 · 그 그룹은 이 PC 모터를 안 쓴다 · 알리기만 한다 · 수정 목록 136
            return
        # 이 PC 의 알람은 이 PC 만 · 나머지는 계속 · 전에는 2등급이면 모두 즉시 정지, 1등급이면 진행 PC 의
        # 알람일 때 모두 회차 끝 정지 · 사용자 결정 2026-11-08 「과부하든 뭐든 그 헤드만」 · 수정 목록 178
        if grade >= 2 and self._execution.execution_id:
            # 모터 쪽은 supervisor 가 이미 세웠다(알람 가드) · 그룹에서 빠지고 제 재생을 세운다
            threading.Thread(
                target=self._drop_member_only,
                args=({self._config.pc_id: f'서보 알람 {grade}등급: {message.message or message.error_code}'},),
                daemon=True,
            ).start()
        elif grade == 1 and self._execution.execution_id:
            # 이 PC 만 회차 끝에 멈춘다 · 멈추면 `stopped` 사건 → 진행 PC 가 이 PC 만 뺀다
            self._call_local_control({
                'command': 'stop_after_cycle',
                'execution_id': self._execution.execution_id,
                'network_operation_id': f'local-grade1-{message.sequence}',
                'group_wide': False,
            })

    def snapshot(self) -> Dict[str, Any]:
        result = self._signal_snapshot()
        # 시간표 재생 · 설정 · 다음 회차 · PC 별 상태 · 시계 차이 · 수정 목록 186
        result['timetable'] = self._timetable_snapshot()
        execution = result.get('execution') or {}
        view = self._timetable_execution_view()
        if view and not execution.get('execution_id'):
            # 신호 재생 실행이 없고 시간표가 도는 중 · 스케줄 노드가 「도는 중」 으로 보게(다시 시작을 보내지 않게)
            result['execution'] = {**execution, **view, 'participants': [], 'excluded': {}, 'joining': {}, 'lost': {}}
        return result

    def _signal_snapshot(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            execution_id = self._execution.execution_id
        execution_active = bool(execution_id)
        # PC 별 줄 · 시간표 재생은 신호 재생 실행 없이 각 PC 가 돈다 · 전에는 실행이 없으면 모두 「그룹 대기」 로 덮어
        # 재생 중에도 그렇게 보였다(NY 2026-11-09 04:21) · 시간표가 도는 동안은 각 PC 가 보낸 단계를 그대로 · 수정 목록 188
        rows_active = execution_active or bool(self._timetable_execution_view())
        peers = []
        for pc_id in self._registry.joined():
            member = self._registry.member(pc_id)
            if member is None:
                continue
            peers.append(enrich_peer_row({
                'pc_id': pc_id,
                'display_name': member.display_name,
                'is_master': member.is_master,
                'git_branch': member.git_branch,
                'git_hash': member.git_hash,
                'git_message': member.git_message,
                'state': self._registry.status(pc_id, now=now),
                'motion_state': member.state,
                'trigger_sync_state': member.trigger_sync_state,
                'trigger_sync_uncertainty_ms': (
                    member.trigger_sync_uncertainty_ms
                ),
                'servo_alarm_grade': member.alarm_grade,
                'motion_phase': member.motion_phase,
                'motion_elapsed_sec': member.motion_elapsed_sec,
                'motion_duration_sec': member.motion_duration_sec,
                'motion_progress_ratio': member.motion_progress_ratio,
                'current_cycle': member.current_cycle,
                'display_cycle': member.current_cycle,
                'display_step': member.display_step,
                # 운전 모드 · 웹 주소 · 약속 번호 · 마스터 표 · 수정 목록 30-6·30-7
                'operation_mode': member.operation_mode,
                'web_url': member.web_url,
                'protocol_version': member.protocol_version,
                'protocol_mismatch': member.protocol_version != GROUP_PROTOCOL_VERSION,
                # 그룹을 시작 못 하는 이유 · 선택 때 이것으로 뺀다 · 수정 목록 136 ⑤
                'start_blocker': getattr(member, 'start_blocker', ''),
            }, execution_active=rows_active))
        # 사람이 지금 「그룹 전체」 를 누르면 들어갈 PC 와 빠질 PC · 재생 화면 「그룹 전체 · N대」 의 N ·
        # 시작과 같은 규칙(사람이 시작) · 마스터만 · 수정 목록 122 (다)
        start_preview: Dict[str, Any] = {}
        if self._joined and self._config.is_master and not execution_active:
            preview_participants, preview_excluded = self._select_participants(
                started_by='human', log=False,
            )
            start_preview = {
                'participants': list(preview_participants),
                'excluded': dict(preview_excluded),
            }
        with self._lock:
            local_status = self._local_status.get('motion_run_status')
            local_status = local_status if isinstance(local_status, Mapping) else {}
            execution_state = self._execution.state
            execution_id = self._execution.execution_id
            participants = self._execution.participants
            cycle_number = self._execution.cycle_number
            motion_cycle = self._resolve_motion_cycle(local_status)
            if self._execution.execution_id and motion_cycle > 0:
                cycle_number = motion_cycle
            if (
                self._execution.execution_id
                and self._execution.coordinator_id != self._config.pc_id
            ):
                execution_state = self._local_group_state()
                execution_id = self._execution.execution_id
                participants = self._execution.participants
            local_peer = enrich_peer_row({
                'pc_id': self._config.pc_id,
                'display_name': self._config.display_name,
                'git_branch': self._git_branch,
                'git_hash': self._git_hash,
                'git_message': self._git_message,
                'motion_state': self._local_group_state(),
                'trigger_sync_state': str(
                    self._trigger_sync_status.get(
                        'trigger_sync_state'
                    ) or 'idle'
                ),
                'trigger_sync_uncertainty_ms': float(
                    self._trigger_sync_status.get(
                        'trigger_sync_uncertainty_ms'
                    ) or 0.0
                ),
                'servo_alarm_grade': self._local_alarm_grade(),
                'motion_phase': str(local_status.get('phase') or ''),
                'motion_elapsed_sec': float(
                    (local_status.get('progress') or {}).get('elapsed_sec') or 0.0
                ),
                'motion_duration_sec': float(
                    (local_status.get('progress') or {}).get('duration_sec') or 0.0
                ),
                'motion_progress_ratio': float(
                    (local_status.get('progress') or {}).get('ratio') or 0.0
                ),
                'current_cycle': motion_cycle,
                'display_cycle': motion_cycle,
                'display_step': str(local_status.get('display_step') or ''),
            }, execution_active=rows_active)
            if local_peer.get('motion_cycle'):
                cycle_number = int(local_peer['motion_cycle'])
            return {
                'node_connected': True,
                'transport': 'ros2_dds',
                'config': {
                    'pc_id': self._config.pc_id,
                    'display_name': self._config.display_name,
                    'enabled': self._config.enabled,
                    'group_id': self._config.group_id,
                    'dds_domain_id': self._config.dds_domain_id,
                },
                'joined': self._joined,
                'local': local_peer,
                'peers': peers,
                'network_pcs': self._network_pcs(),
                'alarms': [
                    dict(self._alarm_registry.alarms[pc_id])
                    for pc_id in sorted(self._alarm_registry.alarms)
                ],
                'execution': {
                    'state': execution_state,
                    'execution_id': execution_id,
                    'coordinator_id': self._execution.coordinator_id,
                    'participants': list(participants),
                    'cycle_number': cycle_number,
                    'target_cycle_count': self._execution.target_cycle_count,
                    'sync_mode': self._execution.sync_mode,
                    # 구간 재생 · 0/0 = 통째로 · 2026-10-16
                    **self._segment_fields(),
                    # 누가 시작했나 · human · schedule · 진행 PC 만 안다(시작 요청을 받은 PC) · 나머지는 빈 값 ·
                    # 스케줄 노드가 구간 끝 정지 판정에 쓴다(제 기억보다 이것을 믿는다) · 로컬 상태 JSON 만 ·
                    # DDS 메시지 · 약속 번호는 그대로 · 수정 목록 143
                    'started_by': (
                        self._execution.started_by
                        if self._execution.execution_id
                        and self._execution.coordinator_id == self._config.pc_id
                        else ''
                    ),
                    # 이번 실행에서 뺀 PC 와 이유 · 수정 목록 30
                    'excluded': dict(self._execution.excluded),
                    # 도는 중 복귀하는 PC · preparing(계획 만드는 중) · ready(다음 회차 경계 대기) · 30-3
                    'joining': {
                        pc_id: str(info.get('state') or '')
                        for pc_id, info in self._execution.joining.items()
                    },
                    # 「연락 끊김」 · 풀지 않고 뺀 PC(그 PC 는 재생 계속) · 뺀 뒤 지난 초 · 수정 목록 183
                    'lost': {
                        pc_id: round(now - float(since), 1)
                        for pc_id, since in self._execution.lost.items()
                    },
                    'stop_after_cycle': self._execution.stop_after_cycle,
                    'initialize_spread_ms': self._execution.last_initialize_spread_ms,
                    'start_spread_ms': self._execution.last_start_spread_ms,
                    # 허용값을 **같이 내려준다** · §6-148
                    #
                    # 전에는 열쇠 이름이 `start_within_20ms` 였는데 판정은
                    # `max_start_spread_ms`(70ms)로 했다 · 화면·문서는 20ms 라
                    # 적혀 있고 실제로는 22.5ms 가 24회차 내내 그냥 통과했다 ·
                    # 숫자를 두 군데 적으면 반드시 갈린다 · 여기서만 적는다.
                    'spread_tolerance_ms': self._execution.max_start_spread_ms,
                    'initialize_within_tolerance': self._execution.initialize_within_tolerance(),
                    'start_within_tolerance': self._execution.trigger_within_tolerance(),
                },
                'trigger_sync': dict(self._trigger_sync_status),
                # 로컬 상태를 받는 형편 · 터지기 전에 여유를 볼 수 있어야 한다
                'local_runtime': self._local_runtime_health(),
                'coordination_error': dict(self._coordination_error),
                # 시작 전 미리 보기 · 마지막 시작 실패(잠그지 않은 것 포함) · 수정 목록 122·124
                'start_preview': start_preview,
                'last_start_failure': dict(getattr(self, '_last_start_failure', {}) or {}),
                # 옛 실행 회차 끝에 맞춰 미룬 시작 · 스케줄은 이것도 「도는 중」 으로 본다 · 끊김 시험 I
                'aligned_start': {
                    key: value for key, value in (getattr(self, '_aligned_start', None) or {}).items()
                    if key in {'holders'}
                },
                # 재생 관리자 상태 끊김으로 이 PC 가 빠진 기록 · 잠그지 않음 · 다시 받으면 지움 · 수정 목록 209
                # (전 `bridge_loss` · 웹 끊김은 이제 그룹과 상관없다)
                'runtime_loss': {
                    key: value
                    for key, value in (getattr(self, '_runtime_loss', {}) or {}).items()
                    if key != 'lost_monotonic'
                },
                'network_stale': dict(self._network_stale),
                'timeouts': {
                    'heartbeat_sec': self._config.heartbeat_sec,
                    'warning_sec': self._config.warning_timeout_sec,
                    'offline_sec': self._config.peer_timeout_sec,
                    'start_lead_sec': self._config.start_lead_sec,
                    'trigger_report_timeout_sec': (
                        self._config.trigger_report_timeout_sec
                    ),
                },
                # 예약 여유 · PC 마다 최근 예약 확인 ms · 마지막으로 쓴 여유 · 수정 목록 130
                'schedule_lead': self._lead_planner().snapshot(),
            }

    def _local_runtime_health(self) -> Dict[str, Any]:
        """이 PC 상태를 어떻게 받고 있나 · 판정에는 안 쓴다(재생 관리자 끊김 한도만 같이 보인다) · §6-153 · 209

        `runtime_link` · 재생 관리자 · 감독 로컬 연결(도메인 · 마지막으로 받은 뒤 지난 ms) ·
        `bridge_fields` · 웹 쪽 칸 질문(0.5 s · 실패해도 지난 값 · 빠짐 판단 없음) · `bridge_ready` · 웹 「준비 끝」(202).
        """
        now = time.monotonic()
        sample = self._local_runtime_monitor.snapshot()
        recent = list(sample.get('recent_ms') or ())
        link = getattr(self, '_local_link', None)
        if link is not None:
            _runtime, runtime_at = link.runtime()
            _safety, safety_at = link.safety()
            runtime_link = {
                'up': bool(link.up),
                'domain_id': link.domain_id,
                'localhost_only': link.localhost_only,
                'runtime_age_ms': round((now - runtime_at) * 1000.0) if runtime_at else None,
                'safety_age_ms': round((now - safety_at) * 1000.0) if safety_at else None,
                'silent_limit_ms': round(RUNTIME_SILENT_SEC * 1000.0),
                'error': link.error,
            }
        else:
            runtime_link = {'up': False, 'silent_limit_ms': round(RUNTIME_SILENT_SEC * 1000.0)}
        return {
            'runtime_link': runtime_link,
            'bridge_fields': {
                'recent_ms': recent,
                'last_ms': recent[-1] if recent else None,
                'worst_ms': sample.get('worst_ms'),
                'consecutive_failures': sample.get('consecutive_failures'),
                'failures_total': sample.get('failures_total'),
                'timeout_ms': round(BRIDGE_FIELDS_HTTP_TIMEOUT_SEC * 1000.0),
                'interval_ms': round(BRIDGE_FIELDS_INTERVAL_SEC * 1000.0),
            },
            # 웹 「준비 끝」 · ready · starting(기동 중) · restarting(다시 뜨는 중) · 오래 기다림 · 수정 목록 202
            'bridge_ready': self._bridge_ready_tracker().snapshot(now),
        }

    def _local_group_state(self) -> str:
        status = self._local_status.get('motion_run_status')
        if isinstance(status, Mapping) and status.get('group_execution'):
            return str(status.get('state') or 'unknown')
        return 'ready'

    def _local_alarm_grade(self) -> int:
        safety = self._local_status.get('safety_status')
        return int(safety.get('servo_alarm_grade') or 0) if isinstance(safety, Mapping) else 0

    def _command_seen(self, command_id: str) -> bool:
        with self._lock:
            if command_id in self._seen_commands:
                return True
            self._seen_commands[command_id] = time.monotonic()
            return False

    def _prune_seen_commands(self) -> None:
        cutoff = time.monotonic() - 86400.0
        with self._lock:
            self._seen_commands = {
                key: stamp for key, stamp in self._seen_commands.items() if stamp >= cutoff
            }
            if len(self._seen_commands) > 4096:
                rows = sorted(self._seen_commands.items(), key=lambda item: item[1])[-4096:]
                self._seen_commands = dict(rows)
            if len(self._cancelled_execution_ids) > 4096:
                active = self._execution.execution_id
                self._cancelled_execution_ids = {active} if active else set()
                self._drop_released().intersection_update(self._cancelled_execution_ids)

    def _announce_group_stopped(self) -> None:
        """진행 PC 가 그룹 실행을 놓는다 · 그 실행의 「정지」 사건을 한 번 낸다 · 수정 목록 146 ②

        스피커는 진행 PC 가 보낸 그 실행 번호의 `stopped` 로 소리를 멈춘다 · 전에는 즉시 정지 · 남은 PC
        없음 · 회차 후 정지 끝 · 진행 PC 자신의 빠짐 어디서도 확실한 사건이 없었다(진행 PC 의 런타임
        `stopped` 는 실행을 지운 뒤라 `_emit_local_runtime_event` 가 버렸다) · 그래서 지우기 **전에**
        여기서 낸다 · `state` 는 캐시된 모션 상태가 아니라 `stopped` · 같은 실행에 두 번 내지 않는다 ·
        진행 PC 자신은 이 사건을 지운 뒤에 받으므로(실행 번호가 다름) 장벽·풀기에 끼지 않는다.
        """
        execution_id = self._execution.execution_id
        if not execution_id or self._execution.coordinator_id != self._config.pc_id:
            return
        if getattr(self, '_group_stop_announced_id', '') == execution_id:
            return
        self._group_stop_announced_id = execution_id
        command = GroupCommand()
        command.execution_id = execution_id
        command.command_id = f'group-stopped-{execution_id}'
        command.cycle_number = int(self._execution.cycle_number)
        self._publish_event(
            command, 'stopped', True, '그룹 실행 정지', state='stopped',
        )

    def _clear_active_execution(self) -> None:
        self._announce_group_stopped()
        if (
            (self._execution.joining or self._execution.lost)
            and self._execution.coordinator_id == self._config.pc_id
        ):
            # 복귀 준비 중이던 PC 가 계획만 들고 서 있지 않게 · 30-3 · 「연락 끊김」 으로 그대로 재생하던
            # PC 도 실행이 끝나면 놓게(풀기는 실행이 끝날 때만 · 183)
            for pc_id in sorted(
                (set(self._execution.joining) | set(self._execution.lost)) - {self._config.pc_id}
            ):
                self._command_pub.publish(self._new_command(
                    command='cancel_before_start',
                    execution_id=self._execution.execution_id,
                    cycle_number=self._execution.cycle_number,
                    participants=tuple(sorted({self._config.pc_id, pc_id})),
                    command_id=drop_release_command_id(),
                ))
        self._execution.clear_active()
        self._sync_estimators.clear()
        self._sync_sent_samples.clear()
        self._sync_probes.clear()
        self._sync_ready.clear()
        self._sync_next_action = ''
        self._sync_deadline = 0.0
        self._sync_last_probe_at = 0.0
        self._local_sync_offset_ns = 0
        self._trigger_sync_status = {
            'trigger_sync_state': 'idle',
            'trigger_sync_uncertainty_ms': 0.0,
            'trigger_sync_source': 'dds_relative_monotonic',
        }

    def _execution_unhealthy_members(self) -> Dict[str, str]:
        """다음 단계에 넣지 않을 참가 PC · {PC: 이유} · 수정 목록 178

        하트비트가 끊김(3 s · offline)이거나 알람이 있는 PC · 전에는 「응답 지연」(1.5 s · warning)도
        그룹 전체를 세웠다 · 지연만이면 넣는다 · 정말 끊겼으면 예약 확인이 안 와서 그때 그 PC 만 빠진다.
        """
        unhealthy: Dict[str, str] = {}
        with self._lock:
            for pc_id in self._execution.participants:
                if pc_id == self._config.pc_id:
                    continue
                member = self._registry.member(pc_id)
                if member is None or self._registry.status(pc_id) == 'offline':
                    unhealthy[pc_id] = '통신 단절'
                elif member.alarm_grade > 0:
                    unhealthy[pc_id] = f'서보 알람 {member.alarm_grade}등급'
        return unhealthy

    def _drop_unhealthy_members(self, stage: str) -> bool:
        """상태가 나쁜 PC 만 빼고 계속할지 · 남은 PC 가 있으면 True · 수정 목록 178

        회차 경계(회차 초기화 전)의 하트비트 끊김은 「연락 끊김」 · 풀지 않는다(재생 계속 · 183)
        """
        unhealthy = self._execution_unhealthy_members()
        with self._lock:
            lost = (
                [pc_id for pc_id, reason in unhealthy.items() if reason == '통신 단절']
                if self._execution.state == 'motion_completed' and self._merge_open() else []
            )
        if lost:
            self._exclude_participants(
                {pc_id: f'{stage}: 연락 끊김 (재생 계속)' for pc_id in lost},
                left=True, keep_playing=lost,
            )
            unhealthy = {pc_id: reason for pc_id, reason in unhealthy.items() if pc_id not in lost}
        if unhealthy:
            self._drop_member_only({
                pc_id: f'{stage} · {reason}' for pc_id, reason in unhealthy.items()
            })
        with self._lock:
            return bool(self._execution.execution_id and self._execution.participants)

    #: 그룹 회차 실패 자동 복구 한도 · 런타임(`motion_player.AUTO_RECOVERY_*`)과 같은 값 · 73
    _CYCLE_FAILURE_LIMIT = 3
    _CYCLE_FAILURE_WINDOW_SEC = 600.0

    def _stop_for_cycle_failure(self, reason: str) -> None:
        """회차 하나가 실패 · 이번 실행만 끝내고 잠그지 않는다 · 수정 목록 67 (사용자 결정 2026-10-07)

        `_stop_for_peer_failure` 와 같이 모든 참가 PC 를 세우지만 그룹 오류(2등급)는 걸지 않는다 ·
        그래서 스케줄이 다음 점검(1분)에 다시 시작한다 · 서보 알람·통신 끊김은 이 길로 오지 않는다.
        """
        with self._lock:
            if not self._execution.execution_id:
                return
            execution_id = self._execution.execution_id
            participants = self._execution.participants
            cycle_number = self._execution.cycle_number
        self._issue_stop_now(
            execution_id=execution_id, participants=participants,
            cycle_number=cycle_number,
            command_id=f'cycle-failure-{uuid.uuid4().hex}',
            cause=f'그룹 회차 실패 · {reason}',
        )
        with self._lock:
            self._execution.stop_now(error=True)
            self._clear_active_execution()
        # 자동 복구 한도 · 10분 안 3번을 넘기면 그때는 잠근다(사람 확인) · 수정 목록 73
        now = time.monotonic()
        recent = [
            at for at in getattr(self, '_cycle_failure_times', [])
            if now - at < self._CYCLE_FAILURE_WINDOW_SEC
        ]
        if len(recent) >= self._CYCLE_FAILURE_LIMIT:
            self._cycle_failure_times = []
            self.get_logger().error(f'그룹 회차 실패 자동 복구 한도 초과 · 잠금: {reason}')
            self._publish_coordination_error(
                code='GROUP_AUTO_RECOVERY_EXHAUSTED',
                message=(
                    f'그룹 회차 실패가 {self._CYCLE_FAILURE_WINDOW_SEC / 60:.0f}분 이내 '
                    f'{self._CYCLE_FAILURE_LIMIT + 1}회 발생하여 자동 복구 중단: {reason}'
                ),
                execution_id=execution_id,
            )
            return
        recent.append(now)
        self._cycle_failure_times = recent
        self.get_logger().warning(
            f'그룹 회차 실패 · 이번 실행 정지 · 잠그지 않음(다음 스케줄 점검에서 다시 시작 · '
            f'{len(recent)}/{self._CYCLE_FAILURE_LIMIT}): {reason}'
        )

    def _stop_for_peer_failure(self, reason: str) -> None:
        with self._lock:
            if not self._execution.execution_id:
                return
            execution_id = self._execution.execution_id
            participants = self._execution.participants
            cycle_number = self._execution.cycle_number
        stop_outcome = self._issue_stop_now(
            execution_id=execution_id, participants=participants,
            cycle_number=cycle_number,
            command_id=f'peer-failure-{uuid.uuid4().hex}',
            cause=f'참가 PC 오류 · {reason}',
        )
        with self._lock:
            self._execution.stop_now(error=True)
            self._clear_active_execution()
        self.get_logger().error(f'그룹 참가 PC 오류 · 전체 정지: {reason}')
        self._publish_coordination_error(
            code='GROUP_PARTICIPANT_FAILURE',
            message=f'그룹 참가 PC 오류: {reason}',
            execution_id=execution_id,
        )

    def _bridge_ready_tracker(self) -> LocalBridgeReadiness:
        tracker = getattr(self, '_bridge_readiness', None)
        if tracker is None:
            tracker = self._bridge_readiness = LocalBridgeReadiness(time.monotonic())
        return tracker

    def _note_bridge_startup_overdue(self, readiness: LocalBridgeReadiness, now: float) -> None:
        """웹이 「준비 끝」 을 오래 안 알린다 · 오류 로그 한 줄 · 상태 칸(`local_runtime.bridge_ready`) · 수정 목록 202

        잠그지 않는다 · 새 그룹 시작 · 복귀는 웹 준비 검사를 거쳐서 이 PC 는 그때까지 못 들어간다(시작 때 준비 검사가
        뺀다) · 도는 그룹의 재생은 웹과 상관없다(수정 목록 209) · 준비 끝이 오면 그대로 들어온다.
        """
        waited = readiness.overdue_once(now)
        if not waited:
            return
        phase = '다시 시작 뒤' if readiness.phase == 'restarting' else '기동 뒤'
        self.get_logger().error(
            f'[로컬 상태] {self._config.pc_id} 웹 서비스 {phase} {waited:.0f} s 동안 「준비 끝」 없음 · '
            '새 그룹 시작 · 복귀는 준비 끝까지 못 함 · 잠그지 않음 · motion-control 서비스 확인 필요 · '
            f'{self._local_runtime_monitor.diagnosis()}'
        )

    def _release_without_latch(self, reason: str) -> None:
        """실행을 세우고 놓는다 · 그룹 오류로 잠그지 않는다 · 수정 목록 123

        사람이 누른 「프로그램 다시 시작」 · 기동 직후 · 아직 움직이기 전 단계에서 로컬 브리지가
        끊긴 경우 · 전에는 `_stop_for_peer_failure` 로 GROUP_PARTICIPANT_FAILURE 2등급이 걸려
        다시 뜬 뒤에도 「그룹 오류 해제」 를 눌러야 스케줄이 돌았다(실물 S-11 다시 · 15:26).
        """
        with self._lock:
            if not self._execution.execution_id:
                return
            execution_id = self._execution.execution_id
            participants = self._execution.participants
            cycle_number = self._execution.cycle_number
        self._issue_stop_now(
            execution_id=execution_id, participants=participants,
            cycle_number=cycle_number,
            command_id=f'quiet-release-{uuid.uuid4().hex}',
            cause=str(reason or ''),
        )
        with self._lock:
            if self._execution.execution_id == execution_id:
                self._execution.stop_now()
                self._clear_active_execution()
        self._remember_start_failure(reason, code='GROUP_RELEASED')
        self._warn(f'그룹 실행 정리 · 잠그지 않음: {reason}')

    def _reap_stale_execution(self) -> None:
        """끝났는데 지워지지 않은 실행을 놓는다 · 진행 PC 만 · 수정 목록 123

        어느 길에서 정리를 빠뜨려도 새 시작이 영영 「이전 그룹 실행 정리 확인 중입니다」 로
        막히지 않게 하는 마지막 그물 · 한도(`STALE_LEASE_LIMIT_SEC`)를 넘겨 `stopped` · `error`
        로 남은 실행을 참가 PC 에 풀라고 알리고 지운다.
        """
        watch = getattr(self, '_stale_lease', None)
        if watch is None:
            watch = self._stale_lease = StaleLeaseWatch()
        with self._lock:
            execution_id = self._execution.execution_id
            stale = watch.observe(
                execution_id=execution_id,
                state=self._execution.state,
                coordinator=self._execution.coordinator_id == self._config.pc_id,
                releasing=self._execution.pending_command == 'cancel_before_start',
                now=time.monotonic(),
            )
            if not stale:
                return
            state = self._execution.state
            release = self._new_command(
                command='cancel_before_start',
                execution_id=execution_id,
                cycle_number=self._execution.cycle_number,
                participants=self._execution.participants,
            )
            self._clear_active_execution()
        self._warn(
            f'끝난 그룹 실행이 {watch.limit_sec:.0f}초 넘게 남아 정리 · {execution_id} · {state}'
        )
        self._call_local_control({
            'command': 'group_cancel',
            'execution_id': execution_id,
            'network_operation_id': release.command_id,
        })
        self._command_pub.publish(release)

    def _next_sequence(self) -> int:
        with self._lock:
            self._sequence += 1
            return self._sequence

    def _stop_active_execution_for_shutdown(self) -> None:
        with self._lock:
            execution_id = self._execution.execution_id
            if not execution_id:
                return
            participants = self._execution.participants
            cycle_number = self._execution.cycle_number
        outcome = self._issue_stop_now(
            execution_id=execution_id,
            participants=participants,
            cycle_number=cycle_number,
            command_id=f'shutdown-{uuid.uuid4().hex}',
            cause='연동 노드 종료',
        )
        with self._lock:
            self._execution.stop_now(error=True)
            self._clear_active_execution()
        if not outcome.local_success:
            self.get_logger().error(
                '연동 서비스 종료 전 로컬 즉시 정지 확인 실패: '
                f'{outcome.local_result.get("message") or "응답 없음"}'
            )

    def destroy_node(self) -> bool:
        heartbeat_pump = getattr(self, '_heartbeat_pump', None)
        if heartbeat_pump is not None:
            # 마지막 「나감」 하트비트 뒤에 「참가」 가 또 나가지 않게 먼저 멈춘다
            heartbeat_pump.close()
        try:
            self._stop_active_execution_for_shutdown()
        except Exception as exc:  # noqa: BLE001 · Ctrl-C · SIGTERM 은 rclpy 가 컨텍스트를 먼저 내린다 · 그룹 사건은 못 보낸다
            # 로컬 정지는 위에서 이미 갔다(로컬 연결이 내려갔으면 웹 길) · 나머지 정리(로컬 API · 연결 닫기)는 계속
            self.get_logger().warn(f'종료 중 그룹 실행 정리 일부 못 함 · {exc}')
        if getattr(self, '_joined', False) and self._config.configured:
            try:
                self._publish_heartbeat(joined=False)
            except Exception:
                pass
            self._joined = False
        local_api = getattr(self, '_local_api', None)
        if local_api is not None:
            local_api.close()
        local_runtime_monitor = getattr(self, '_local_runtime_monitor', None)
        if local_runtime_monitor is not None:
            local_runtime_monitor.close()
        stall_watch = getattr(self, '_stall_watch', None)
        if stall_watch is not None:
            stall_watch.close()
        command_dispatcher = getattr(self, '_command_dispatcher', None)
        if command_dispatcher is not None:
            command_dispatcher.close()
        own_reservations = getattr(self, '_own_reservations', None)
        if own_reservations is not None:
            own_reservations.close()
        # 로컬 연결은 마지막 · 위의 정지가 이 연결로 재생 관리자 · 감독에 간다 · 수정 목록 209
        local_link = getattr(self, '_local_link', None)
        if local_link is not None:
            local_link.close()
        return super().destroy_node()


def main(args=None) -> None:
    workspace = Path(os.environ.get('MOTION_WORKSPACE') or Path.cwd()).resolve()
    config_path = Path(
        os.environ.get('MOTION_COORDINATION_CONFIG')
        or workspace / 'config/motion_coordination.yaml'
    ).expanduser()
    config, _migrated = migrate_legacy_group_config(config_path)
    rclpy.init(args=args, domain_id=config.dds_domain_id)
    node = MotionCoordinationNode(config)
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
