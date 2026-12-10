import asyncio
import contextlib
import copy
import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import rclpy
import uvicorn
import yaml
from fastapi import FastAPI, HTTPException, Request
from motion_common import generation, joint_mapping, minas_absolute, motion_segment, multiturn_clear, process_alive, rpc, topics, upper_restart
from motion_common import paths as common_paths
from motion_common import motor_ref as motor_ref_rules
from motion_common import run_state, stop_fence
from fastapi.responses import JSONResponse
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from std_msgs.msg import String
from std_srvs.srv import SetBool, Trigger

from .access_log import install_access_log_filter
from .system_update import SystemUpdate, blocker_from_run_status
from .wifi_settings import WifiSettings
from .system_timezone import SystemTimezone
from .ethercat_alias_manager import EthercatAliasError, EthercatAliasManager
from .coordination_bridge import (
    CoordinationWebBridge, LeaveNotice, local_motion_control, local_motion_readiness,
)
from . import after_response, motion_file_analysis, motion_joint_values, motor_config_rules, run_mode_gate
from .execution_context_service import ExecutionContextService
from .manual_motor_commands import ManualMotorCommandService
from .schedule_end import WAKING_MESSAGE, ScheduleEndService
from .earthquake_guard import EarthquakeGuard, event_target
from .store_control import StoreControl
from .supervisor_watchdog import SupervisorWatchdog
from .startup_ready import StartupReadiness
from .auto_backup import AutoBackupService
from .absolute_setup import AbsoluteSetup, reference_prompt
from .drive_maintenance import DriveMaintenance
from .drive_params import DriveParams
from . import boot_params, minas_params
from .manual_stream import ManualStreamService
from .xtouch_recording import RecordingService
from .manual_range_gate import ManualRangeGate
from . import animation_preview, sim_scene
from .motor_runtime_service import MotorRuntimeService
from .project_service import ProjectService
from .motor_config_service import MotorConfigService
from .motor_event_log import MotorEventLog
from .auto_fault_recovery import AutoFaultRecovery
from .motion_trace_service import MotionTraceService
from .scan_orchestrator import ScanOrchestrator
from .bridge_helpers import (
    add_monitoring_motion_values,
    motor_activity_snapshot,
    _monitoring_finite_float,
    _workspace_root,
)
from .routes import (
    register_project_routes,
    register_motor_routes,
    register_motion_run_routes,
    register_safety_routes,
    register_earthquake_routes,
    register_store_routes,
    register_system_routes,
    register_schedule_routes,
    register_motion_trace_routes,
    register_stream_routes,
    register_robot_pack_routes,
)
# 재수출 · 외부에서 bridge_node 경유로 참조한다
from .project_tree import _project_tree_category_signature  # noqa: F401
from .project_repository import NO_PROJECT_SELECTED, ProjectRepository
from .servo_alarm_policy import (
    CATALOG_VERSION as SERVO_ALARM_CATALOG_VERSION,
    catalog_payload,
    configured_counts,
    effective_grade_map,
    GRADE_DEFINITIONS,
    normalize_overrides,
    policy_revision,
)


#: 스케줄 노드 상태(1초마다)가 이보다 늙었으면 「구간 안」 을 믿지 않는다 · 수정 목록 131
SCHEDULE_STATUS_FRESH_SEC = 10.0

#: 웹 역감시 · **고장 검출기** · 그룹 실행 중 연동 노드의 「살아 있음」(`topics.COORDINATION_ALIVE` · 0.5 s 마다)이
#: 이만큼 끊기고 프로세스도 없으면 이 PC 재생을 세운다(연동 노드가 죽음 · 이 PC 는 그룹 명령을 더 못 받는다) ·
#: 전에는 「연동 노드가 웹 `local-status` 를 50 ms 마다 물었나」 를 봤다 · 웹이 바쁘면 그 질문이 밀려 살아 있는 연동
#: 노드를 죽은 것으로 볼 수 있었다 · 이제 연동 노드가 로컬 DDS 로 직접 알린다 · 수정 목록 209 (전 172 · 184 E)
COORDINATION_ALIVE_TIMEOUT_SEC = 2.0
#: 연동 노드 프로세스가 **살아 있는데** 알림이 끊겼을 때 기다리는 한도 · **고장 검출기** · 끊김 시험 E (2026-11-08) ·
#: 연동 노드 실행기가 통째로 2~3 s 멈췄다 깨어나는 일이 실물에 있었다(B) · 그것만으로 이 PC 가 서지 않게 ·
#: 정말 멈춰 버린 연동 노드는 systemd 감시(WatchdogSec 15 s · G)가 다시 띄운다 · 그보다 짧게
COORDINATION_SLOW_TIMEOUT_SEC = 10.0


def _managed_motor_service() -> str:
    """Motor Manager 가 따로 도는 설치인가 · 아니면 빈 글자 (멈출 것이 없다)"""
    service = str(os.environ.get('MOTION_MOTOR_SERVICE_UNIT') or '').strip()
    return service if service == 'motion-motor.service' else ''


class MotionWebBridge(Node):
    def __init__(self) -> None:
        """네 마디로 뜬다 · §6-193

        **전에는 424줄이 한 줄로 이어져 있었다.**

        브리지가 뜰 때 문제가 생기면 — 구독 이름이 틀렸다, 파라미터가 빠졌다,
        순서가 꼬였다 — 424줄을 눈으로 훑어야 했다 · 실제로 「노드가 다 서기
        전에 작업공간을 물어서」 터진 일이 이 근처였다.

        **파일을 쪼개지는 않았다** · 브리지는 원래 모든 것을 잇는 자리라
        넓은 것이 맞다 · 나누면 「무엇이 어디에 꽂혀 있나」를 찾으려고 파일
        여럿을 오가야 한다 · 여기서는 **읽는 순서만** 드러낸다.

        **순서가 곧 뜻이다.**

            1  이름을 정한다      통로 이름·경로 · 아직 아무것도 안 만든다
            2  제 것을 만든다     상태 칸·락·파일을 다루는 서비스
            3  통로를 연다        ROS 구독·발행·클라이언트, 그리고 그 통로를
                                 쥔 서비스 · 타이머는 맨 끝
            4  떴다고 알린다

        3번에서 통로와 서비스가 섞여 있는 것은 **일부러다** · 검색 클라이언트
        넷을 만들고 그것을 쥔 `ScanOrchestrator` 를 바로 만든다 · 떼어 놓으면
        「무엇을 쥐고 있나」가 안 보인다.

        타이머가 맨 끝인 이유 · 타이머는 **일을 시작한다** · 아직 안 만든
        것을 건드리면 뜨는 도중에 터진다.
        """
        super().__init__('motion_web_bridge')
        self._name_the_channels()
        self._create_own_state()
        self._open_channels()
        self._log_started()

    def _name_the_channels(self) -> None:
        """통로 이름과 경로를 정한다 · 아직 아무것도 만들지 않는다 · §6-193

        이름은 `topics` 가 단독으로 정한다 · 여기 글자로 적으면 PC 이름표가
        빠져 **남의 PC 가 대답한다** (§6-103) · 파라미터로 열어 두는 것은
        현장에서 런치 파일로 갈아끼울 수 있게 하기 위해서다.
        """
        self.ethercat_alias_manager = EthercatAliasManager()
        self.motion_state_topic = self.declare_parameter(
            'motion_state_topic',
            topics.MOTION_STATE,
        ).value
        self.motion_value_topic = self.declare_parameter(
            'motion_value_topic',
            topics.MOTION_VALUE_STATE,
        ).value
        # 이름은 `topics` 가 단독으로 정한다 · 여기 글자로 적으면 PC 이름표가
        # 빠져 **남의 PC 가 대답한다** · §6-103
        self.monitoring_service = self.declare_parameter(
            'monitoring_service',
            topics.SET_MONITORING,
        ).value
        self.scan_service = self.declare_parameter(
            'scan_service',
            topics.SCAN_MOTORS,
        ).value
        self.scan_ac_servo_service = self.declare_parameter(
            'scan_ac_servo_service',
            topics.SCAN_AC_SERVO_MOTORS,
        ).value
        self.scan_dynamixel_service = self.declare_parameter(
            'scan_dynamixel_service',
            topics.SCAN_DYNAMIXEL_MOTORS,
        ).value
        self.scan_progress_topic = self.declare_parameter(
            'scan_progress_topic',
            topics.MOTOR_SCAN_PROGRESS,
        ).value
        self.jog_request_topic = self.declare_parameter(
            'jog_request_topic',
            topics.MANUAL_JOG_REQUEST,
        ).value
        self.jog_result_topic = self.declare_parameter(
            'jog_result_topic',
            topics.MANUAL_JOG_RESULT,
        ).value
        self.manual_stream_request_topic = self.declare_parameter(
            'manual_stream_request_topic',
            topics.MANUAL_STREAM_REQUEST,
        ).value
        self.manual_stream_result_topic = self.declare_parameter(
            'manual_stream_result_topic',
            topics.MANUAL_STREAM_RESULT,
        ).value
        self.safety_request_topic = self.declare_parameter(
            'safety_request_topic',
            topics.SAFETY_REQUEST,
        ).value
        self.action_request_topic = self.declare_parameter(
            'action_request_topic',
            topics.MANUAL_ACTION_REQUEST,
        ).value
        self.action_result_topic = self.declare_parameter(
            'action_result_topic',
            topics.MANUAL_ACTION_RESULT,
        ).value
        self.motion_mapping_request_topic = self.declare_parameter(
            'motion_mapping_request_topic',
            topics.MOTION_MAPPING_REQUEST,
        ).value
        self.motion_mapping_response_topic = self.declare_parameter(
            'motion_mapping_response_topic',
            topics.MOTION_MAPPING_RESPONSE,
        ).value
        self.motion_run_request_topic = self.declare_parameter(
            'motion_run_request_topic',
            topics.MOTION_RUN_REQUEST,
        ).value
        self.motion_run_response_topic = self.declare_parameter(
            'motion_run_response_topic',
            topics.MOTION_RUN_RESPONSE,
        ).value
        self.motion_run_status_topic = self.declare_parameter(
            'motion_run_status_topic',
            topics.MOTION_RUN_STATUS,
        ).value
        self.safety_status_topic = self.declare_parameter(
            'safety_status_topic', topics.SAFETY_STATUS
        ).value
        self.max_jog_delta_deg = float(
            self.declare_parameter('max_jog_delta_deg', 360.0).value
        )
        self.host = self.declare_parameter('host', '0.0.0.0').value
        self.port = int(self.declare_parameter('port', 8000).value)
        self.access_host = str(self.declare_parameter('access_host', '').value)
        self.workspace_root = _workspace_root()
        # 이 둘은 **다음 마디에서 쓴다** · `_create_own_state()` 가
        # `MotorConfigService` 를 만들 때 쥐여 준다 · 마디를 넘으므로
        # 지역 변수로 두면 안 된다 · §6-193
        default_config = self.workspace_root / 'config' / 'bootstrap_motor_config.yaml'
        self.launch_motor_config_file = Path(
            str(self.declare_parameter('motor_config_file', str(default_config)).value)
        ).expanduser()
        default_restart_script = self.workspace_root / 'scripts' / 'restart_motion_monitor.sh'
        self.restart_script = Path(
            str(self.declare_parameter('restart_script', str(default_restart_script)).value)
        ).expanduser()
        # 프로젝트 폴더 · 스케줄 노드·실행 노드와 같은 함수 하나 · 파라미터 없음 · 수정 목록 32
        self.motion_projects_dir = common_paths.motion_projects_dir()
        self.project_repository = ProjectRepository(self.motion_projects_dir)
        self._motor_lifecycle_lock = threading.Lock()

    def _create_own_state(self) -> None:
        """제 상태 칸과 락, 파일을 다루는 서비스를 만든다 · §6-193

        아직 ROS 통로는 열지 않는다 · 여기서 만드는 서비스들은 파일과
        저장소만 다루므로 통로가 없어도 선다.
        """
        # 기동 시점의 파일과 선택 프로젝트의 편집 파일을 분리해 둔다. 적용·재시작
        # 전까지는 실행 중인 모터 스택이 기동 시점 파일을 물고 있다.
        self._project = ProjectService(
            self,
            repository=self.project_repository,
            motion_projects_dir=self.motion_projects_dir,
        )
        self._motor_runtime = MotorRuntimeService(
            self,
            project=self._project,
            repository=self.project_repository,
            workspace_root=self.workspace_root,
        )
        self._execution_context = ExecutionContextService(
            self,
            project=self._project,
            repository=self.project_repository,
            workspace_root=self.workspace_root,
        )
        self._motor_config = MotorConfigService(
            self,
            project=self._project,
            runtime=self._motor_runtime,
            lifecycle_lock=self._motor_lifecycle_lock,
            repository=self.project_repository,
            workspace_root=self.workspace_root,
            selected=self.launch_motor_config_file,
            applied=self.launch_motor_config_file.resolve(),
            restart_script=self.restart_script,
        )
        self._project.bind_selected_sources()
        default_event_log_dir = self.workspace_root / 'log' / 'motor_events'
        self.event_log_dir = Path(
            str(self.declare_parameter('event_log_dir', str(default_event_log_dir)).value)
        ).expanduser()
        self.event_log_dir.mkdir(parents=True, exist_ok=True)
        self.event_log_retention_days = max(
            1,
            int(self.declare_parameter('event_log_retention_days', 14).value),
        )
        self.event_log_max_bytes = max(
            1024 * 1024,
            int(self.declare_parameter('event_log_max_bytes', 10 * 1024 * 1024).value),
        )
        self.event_log_max_records = max(
            100,
            int(self.declare_parameter('event_log_max_records', 5000).value),
        )
        self.event_log_max_files = max(
            1,
            int(self.declare_parameter('event_log_max_files', 14).value),
        )
        self._motor_event_log = MotorEventLog(
            log_dir=self.event_log_dir,
            retention_days=self.event_log_retention_days,
            max_bytes=self.event_log_max_bytes,
            max_records=self.event_log_max_records,
            max_files=self.event_log_max_files,
            repository=self.project_repository,
            workspace_root=self.workspace_root,
            runtime_project_id=lambda: self._project.runtime_project_id(),
            logger=self.get_logger,
        )
        # 직전에 supervisor·상태 모니터가 죽어 상위 서비스가 다시 떴으면 1건 · 수정 목록 72
        self._record_upper_service_crash()
        # 회차별 모션 기록 조회 · 쓰는 쪽은 motion_runtime.motion_trace
        self.motion_trace = MotionTraceService(self.project_repository)
        self.web_publish_hz = float(self.declare_parameter('web_publish_hz', 10.0).value)
        self._web_access = self._build_web_access_info()

        self._lock = threading.Lock()
        self._motion_state: Optional[Dict[str, Any]] = None
        self._motion_state_received_at: Optional[float] = None
        self._motion_value_lock = threading.Lock()
        self._motion_value_state: Dict[str, Any] = {
            'project_id': '',
            'project_generation': 0,
            'values': {},
            'sources': {},
            'stamps': {},
        }
        # 요청·응답 저장소 · motion_common.rpc.ResultStore 단일 구현
        self._motion_mapping_store = rpc.ResultStore()
        self._motion_run_store = rpc.ResultStore()
        self._motion_run_lock = threading.Lock()
        self._motion_run_status: Dict[str, Any] = {}
        self._schedule_status_lock = threading.Lock()
        self._schedule_status: Dict[str, Any] = {}
        self._schedule_status_monotonic = 0.0
        # 연동 노드 「살아 있음」 받은 때 · 웹 역감시 · 수정 목록 209
        self._coordination_alive_lock = threading.Lock()
        self._coordination_alive_monotonic = 0.0
        self._coordination_watchdog_stop_execution_id = ''
        self._safety_status_lock = threading.Lock()
        self._safety_status: Dict[str, Any] = {}
        # safety 상태가 올 때마다 깨운다 · 「정지 정리 끝」 을 시간이 아니라 상태로 기다린다 · 수정 목록 200
        self._safety_status_changed = threading.Condition(self._safety_status_lock)
        # supervisor 생존·수신 감시 · 수정 목록 29 + 14 · 상태 콜백보다 먼저 만든다
        self.supervisor_watchdog = SupervisorWatchdog(
            log_dir=Path(self.workspace_root) / 'log',
            restart=self._restart_upper_services_for_watchdog,
            dump_threads=self._dump_supervisor_threads,
        )
        # 「준비 끝」 · supervisor · 재생 관리자 첫 상태 · 연동 노드 · 시작 판정이 시간 대신 본다 · 수정 목록 202
        self._startup = StartupReadiness()
        self._monitoring_motion_mapping_lock = threading.Lock()
        self._monitoring_motion_mapping_context_id = ''
        self._monitoring_motion_mapping_rows: List[Dict[str, Any]] = []
        self._project_generation_lock = threading.Lock()
        self._project_generation = self.project_repository.project_generation()
        self._supervisor_project_generation = 0
        self._bridge_instance_id = f'{os.getpid()}-{time.time_ns()}'
        self._bridge_started_at = time.time()

    def _open_channels(self) -> None:
        """ROS 통로를 열고, 그 통로를 쥔 서비스를 만든다 · §6-193

        **통로와 서비스가 섞여 있는 것은 일부러다** · 검색 클라이언트 넷을
        만들고 그것을 쥔 `ScanOrchestrator` 를 바로 만든다 · 발행 통로를
        만들고 그것을 쥔 `ManualMotorCommandService` 를 바로 만든다 ·
        떼어 놓으면 「무엇을 쥐고 있나」가 안 보인다.

        **타이머는 맨 끝이다** · 타이머는 일을 시작한다 · 아직 안 만든 것을
        건드리면 뜨는 도중에 터진다.
        """
        self._subscription = self.create_subscription(
            String,
            self.motion_state_topic,
            self._motion_state_callback,
            10,
        )
        motion_value_qos = QoSProfile(
            depth=10,
            reliability=ReliabilityPolicy.RELIABLE,
            durability=DurabilityPolicy.TRANSIENT_LOCAL,
        )
        self._motion_value_subscription = self.create_subscription(
            String,
            self.motion_value_topic,
            self._motion_value_callback,
            motion_value_qos,
        )
        self._scan_progress_subscription = self.create_subscription(
            String,
            self.scan_progress_topic,
            lambda msg: self._scan.progress_callback(msg),
            20,
        )
        self._monitoring_client = self.create_client(SetBool, self.monitoring_service)
        self._scan_client = self.create_client(Trigger, self.scan_service)
        self._scan_ac_servo_client = self.create_client(Trigger, self.scan_ac_servo_service)
        self._scan_dynamixel_client = self.create_client(Trigger, self.scan_dynamixel_service)
        self._scan = ScanOrchestrator(
            self,
            project=self._project,
            runtime=self._motor_runtime,
            lifecycle_lock=self._motor_lifecycle_lock,
            repository=self.project_repository,
            scan_client=self._scan_client,
            scan_ac_servo_client=self._scan_ac_servo_client,
            scan_dynamixel_client=self._scan_dynamixel_client,
            scan_service=self.scan_service,
            scan_ac_servo_service=self.scan_ac_servo_service,
            scan_dynamixel_service=self.scan_dynamixel_service,
            load_motor_config=self._motor_config.load,
        )
        self._jog_request_publisher = self.create_publisher(String, self.jog_request_topic, 10)
        self._safety_request_publisher = self.create_publisher(
            String, self.safety_request_topic, 10
        )
        self._action_request_publisher = self.create_publisher(String, self.action_request_topic, 10)
        self._manual = ManualMotorCommandService(
            self,
            repository=self.project_repository,
            jog_publisher=self._jog_request_publisher,
            action_publisher=self._action_request_publisher,
            jog_result_topic=self.jog_result_topic,
            action_result_topic=self.action_result_topic,
        )
        # MINAS 드라이브 정비 · EEPROM 저장 · 앱솔루트 방식 · 다회전 클리어 · 수정 목록 15 + 34-3
        self.drive_maintenance = DriveMaintenance(
            read_slaves=self.ethercat_alias_manager.read_slaves,
            registry_motor=self._registry_motor_for_axis,
            current_motor=self._current_motor_for_axis,
            # 앱솔루트 설정이 도는 동안은 낱개 정비를 막는다 · 같은 드라이브를 두 길로 만지지 않게 · 62
            safety_blocker=lambda: (
                self.absolute_setup.blocker()
                or self._motor_runtime.ethercat_scan_safety_blocker(require_fresh_motor_state=True)
            ),
            lifecycle_lock=self._motor_lifecycle_lock,
            motor_service=_managed_motor_service,
            service_active=self._motor_runtime.managed_service_active,
            run_service=lambda action, service: self._motor_runtime.run_managed_service(action, service),
            wait_release=lambda: motor_config_rules.wait_for_ethercat_release(timeout_sec=5.0),
            # 온라인 뒤 서보가 다 켜질 때까지(최대 8 초) · 수정 목록 109 메모
            wait_recovery=self._wait_maintenance_recovery,
            expected_axes=self._detected_axes,
            record=self._record_drive_maintenance,
            # 다회전 클리어만 하는 길도 PC 단위 표시 · 기준점 다시 지정 전까지 재생 막힘 · 수정 목록 140 ④
            record_clear=self._record_multiturn_clear,
        )
        # 부팅 시 적용값 · **지금 도는** 세션이 쓴 값 · 지금 설정과 다르면 「설정 적용 필요」 · 수정 목록 116
        self.boot_params = boot_params.BootParamsWatch(
            config_file=self.project_repository.runtime.selected_runtime_motor_config,
            expected=lambda axes: boot_params.expected_for(
                self.workspace_root, (self._motor_config.load().get('registry') or {}).get('motors') or [],
            )(axes),
            labels=boot_params.LABELS,
        )
        # MINAS 파라미터 고급 보기·쓰기 · 드라이브 지금 · 부팅 때 · 팩토리값 · 수정 목록 109 · 114
        self.drive_params = DriveParams(
            target=self.drive_maintenance._target,
            # 지금 도는 세션 기준 · 적용된 세션이 없으면 지금 설정으로 계산(예전 그대로) · 116
            boot_values=lambda axis: (
                self.boot_params.running_for_axis(axis)
                or minas_params.boot_values(
                    self.workspace_root, minas_params.param_overrides(self._registry_motor_for_axis(axis) or {}),
                )
            ),
            boot_next=lambda axis: minas_params.boot_values(
                self.workspace_root, minas_params.param_overrides(self._registry_motor_for_axis(axis) or {}),
            ),
            boot_stale=lambda: ' · '.join(filter(None, (
                self.boot_params.status().get('message'), self.boot_params.status().get('detail'),
            ))),
            safety_blocker=lambda: (
                self.absolute_setup.blocker()
                or self._motor_runtime.ethercat_scan_safety_blocker(require_fresh_motor_state=True)
            ),
            record=self._record_drive_maintenance,
        )
        # MINAS 「앱솔루트 설정」 · 앱솔루트 + 다회전 클리어 · 전원 재투입 감지 · 수정 목록 62 ③④
        self.absolute_setup = AbsoluteSetup(
            minas_absolute_state=lambda: (self.motion_state() or {}).get('minas_absolute'),
            visible_slaves=self._visible_ethercat_slaves,
            current_motor=self._current_motor_for_axis,
            servo_off=lambda axis: self._manual.ac_servo_control('servo_off', axis, 'selected'),
            safety_blocker=lambda: self._motor_runtime.ethercat_scan_safety_blocker(
                require_fresh_motor_state=True,
            ),
            lifecycle_lock=self._motor_lifecycle_lock,
            motor_service=_managed_motor_service,
            service_active=self._motor_runtime.managed_service_active,
            run_service=lambda action, service: self._motor_runtime.run_managed_service(action, service),
            wait_release=lambda: motor_config_rules.wait_for_ethercat_release(timeout_sec=5.0),
            wait_recovery=lambda service, axes: self._motor_runtime.wait_for_runtime_recovery(
                axes, timeout_sec=12.0, motor_service=service,
            ),
            expected_axes=self._detected_axes,
            record=self._record_absolute_setup,
            # 실패한 작업 이어서 하기 · 웹 브리지·PC 를 다시 켜도 남게 작업 폴더 runtime/(git 밖) · 24 h · 시리얼 확인 · 134
            resume_file=self.workspace_root / 'runtime' / 'absolute_setup_resume.json',
            # Err40 인 드라이브만 클리어 · 클리어 직전 PC 단위 표시 · 끝나면 「기준점 다시 지정 대기」 · 수정 목록 140
            record_clear=self._record_multiturn_clear,
            pending_axes=lambda: multiturn_clear.pending_axes(self.multiturn_clear_state()),
        )
        # 스케줄 끝 · 기준점 주차 → 서보 OFF · 다음 시작 전 다시 켜기 · 수정 목록 36
        self.schedule_end = ScheduleEndService(
            self,
            fill_active_files=self._with_active_project_files,
            ac_servo_control=self._manual.ac_servo_control,
            dynamixel_torque_control=self._manual.dynamixel_torque_control,
            load_motor_registry=lambda: self._motor_config.load().get('registry') or {},
            alarm_grade=lambda: int((self._safety_status or {}).get('servo_alarm_grade') or 0),
            # 스케줄 모드 PC 만 주차 · 수동·끔은 멈추기만 · 사용자 2026-10-13
            run_mode=lambda: run_mode_gate.current_run_mode(self),
            # 주차 다시 시도를 그만둘 때 · 구간이 다시 열렸나(마스터만 앎) · 수정 목록 131
            in_window=self._schedule_window_open,
            # 주차 실패 · 그 자리에서 서보 끔 · 모터 기록(운영 로그)에 · 수정 목록 131
            record_event=lambda event_type, content, details: self._motor_event_log.append(
                category='system', event_type=event_type, target='스케줄 끝',
                content=content, details=details,
            ),
            # 운영시간 시작에 꺼진 서보를 켤 때 긴급 정지 잠김이면 켜지 않는다 · 수정 목록 193
            emergency_latched=lambda: bool((self._safety_status or {}).get('emergency_latched')),
        )
        self._resume_schedule_end()
        # 정지 유지 · 지진 감시(USGS 목록) · 매장 화면 STOP → 긴급 정지 → 사람 RESUME 만 재개 · humble 만(임시) ·
        # 수정 목록 H1 · H3
        self.earthquake_guard = EarthquakeGuard(
            workspace_root=self.workspace_root,
            emergency_stop=self._earthquake_emergency_stop,
            safety_status=lambda: dict(getattr(self, '_safety_status', None) or {}),
            motors=lambda: list((self.motion_state() or {}).get('motors') or []),
            ac_servo_on=lambda axis: self._manual.ac_servo_control('servo_on', axis, 'selected'),
            dynamixel_torque_on=lambda axes: self._manual.dynamixel_torque_control('torque_on', axes),
            restart_program=lambda: self._motor_config.restart_managed_program({'stop_first': True}),
            run_mode=lambda: run_mode_gate.current_run_mode(self),
            window_open=self._schedule_own_window_open,
            record_event=lambda event_type, content, details: self._motor_event_log.append(
                category='system', event_type=event_type, target=event_target(event_type),
                content=content, details=details,
            ),
            # 재개 뒤 첫 재생이 시작되면 매장 화면 WAITING 을 지운다 · H5
            playing=self._store_playing,
        )
        self.earthquake_guard.start()
        # 매장 화면 `/store` · STOP · RESUME · 전체 · PC 별 · humble 만(임시) · 수정 목록 H3
        self.store_control = StoreControl(
            workspace_root=self.workspace_root,
            guard=self.earthquake_guard,
            network_pcs=self._store_network_pcs,
            safety_status=lambda: dict(getattr(self, '_safety_status', None) or {}),
            motors=lambda: list((self.motion_state() or {}).get('motors') or []),
            run_status=self._store_run_status,
            run_mode=lambda: run_mode_gate.current_run_mode(self),
            window_open=self._schedule_own_window_open,
            next_cycle_unix=self._store_next_cycle_unix,
            # 운영 종료 시각 · 「until 9:00 PM」 · H5
            operating_until=self._schedule_own_window_ends_at,
            schedule_resume=lambda: self.coordination.request_control({'command': 'schedule_resume'}),
        )
        self._manual_stream_request_publisher = self.create_publisher(
            String, self.manual_stream_request_topic, 10
        )
        self.manual_stream = ManualStreamService(
            self, publisher=self._manual_stream_request_publisher
        )
        # X-Touch 녹화 · supervisor 램프 값을 받아 둔다 · 수정 목록 156
        # 바탕 위 녹화(⑨) · 덮어쓰기 입력 → 재생 노드 · 재생 노드 프레임 알림 → 녹화
        self._punch_input_publisher = self.create_publisher(String, topics.MOTION_RUN_PUNCH_INPUT, 50)
        self.xtouch_recording = RecordingService(
            self,
            mapping=lambda: (
                self._manual_range_gate_instance().saved_rows(),
                self._manual_range_gate_instance().motors(),
            ),
            record_event=lambda event_type, content, details: self._motor_event_log.append(
                category='system', event_type=event_type, target='X-Touch 녹화',
                content=content, details=details,
            ),
            read_motion=lambda file_id: self.project_repository.read_file(
                self.project_repository.require_selected_project_id(), 'motions', file_id,
            )['content'],
            start_playback=self.motion_run_start,
            stop_playback=self.motion_run_stop,
            publish_punch=lambda payload: self._punch_input_publisher.publish(
                String(data=json.dumps(payload, ensure_ascii=False))
            ),
        )
        self._take_frames_subscription = self.create_subscription(
            String,
            topics.MOTION_RUN_TAKE_FRAMES,
            lambda msg: self.xtouch_recording.take_frames_callback(msg),
            100,
        )
        self._manual_stream_samples_subscription = self.create_subscription(
            String,
            topics.MANUAL_STREAM_SAMPLES,
            lambda msg: self.xtouch_recording.samples_callback(msg),
            50,
        )
        self._motion_mapping_request_publisher = self.create_publisher(
            String,
            self.motion_mapping_request_topic,
            10,
        )
        self._motion_run_request_publisher = self.create_publisher(
            String,
            self.motion_run_request_topic,
            10,
        )
        self._jog_result_subscription = self.create_subscription(
            String,
            self.jog_result_topic,
            lambda msg: self._manual.jog_result_callback(msg),
            10,
        )
        self._action_result_subscription = self.create_subscription(
            String,
            self.action_result_topic,
            lambda msg: self._manual.action_result_callback(msg),
            10,
        )
        self._manual_stream_result_subscription = self.create_subscription(
            String,
            self.manual_stream_result_topic,
            lambda msg: self.manual_stream.result_callback(msg),
            10,
        )
        self._motion_mapping_response_subscription = self.create_subscription(
            String,
            self.motion_mapping_response_topic,
            self._motion_mapping_response_callback,
            10,
        )
        self._motion_run_response_subscription = self.create_subscription(
            String,
            self.motion_run_response_topic,
            self._motion_run_response_callback,
            10,
        )
        self._motion_run_status_subscription = self.create_subscription(
            String,
            self.motion_run_status_topic,
            self._motion_run_status_callback,
            10,
        )
        # 스케줄 노드의 상태 · §6-147
        #
        # 이 토픽은 **구독자가 하나도 없었다** · 스케줄 노드가 1초마다 내보내는
        # 값이 허공으로 갔고, 그래서 "시각이 됐는데 연동이 거부했다" 를 화면이
        # 알 길이 없었다 · 배지는 초록불인 채 매분 거부당했다.
        self._schedule_status_subscription = self.create_subscription(
            String,
            topics.SCHEDULE_STATUS,
            self._schedule_status_callback,
            10,
        )
        self._safety_status_subscription = self.create_subscription(
            String,
            self.safety_status_topic,
            self._safety_status_callback,
            10,
        )
        # 연동 노드 「살아 있음」 · 웹 역감시의 근거 · 연동 노드가 로컬 도메인에 직접 낸다 · 수정 목록 209
        self._coordination_alive_subscription = self.create_subscription(
            String,
            topics.COORDINATION_ALIVE,
            self._coordination_alive_callback,
            10,
        )
        self._coordination_web_bridge = CoordinationWebBridge(
            self,
            self.workspace_root,
            self.current_project_generation,
        )
        # 웹에서 업데이트 · 재생 중이면 거절 (재시작이 모터를 세운다) · 2026-10-08
        self._system_update = SystemUpdate(
            self.workspace_root,
            blocker=lambda: blocker_from_run_status(self._cached_motion_run_status()),
        )
        # Wi-Fi · 재생 중이면 바꾸지 않는다 (연동이 끊긴다) · 수정 목록 81
        self._wifi = WifiSettings(
            self.workspace_root,
            blocker=lambda: blocker_from_run_status(self._cached_motion_run_status()),
        )
        # 시간대 · 재생 중이면 바꾸지 않는다 (바꾼 뒤 프로그램을 다시 띄운다) · 수정 목록 79
        self._system_timezone = SystemTimezone(
            blocker=lambda: blocker_from_run_status(self._cached_motion_run_status()),
        )
        self._startup_project_context_timer = self.create_timer(
            1.0, self._execution_context.schedule_reconcile
        )
        self._motor_operation_reconcile_timer = self.create_timer(
            0.2, self._motor_runtime.reconcile_callback
        )
        self._coordination_watchdog_timer = self.create_timer(
            0.1, self._coordination_watchdog_callback
        )
        self._supervisor_watchdog_timer = self.create_timer(
            1.0, self._supervisor_watchdog_tick
        )
        # 프로젝트 자동 백업 · 하루 1회 · 만드는 일은 별도 스레드 · 수정 목록 33-4
        self.auto_backup = AutoBackupService(
            self.project_repository.auto_backup,
            log_info=self.get_logger().info,
            log_error=self.get_logger().error,
        )
        self._auto_backup_timer = self.create_timer(60.0, self.auto_backup.tick)
        # 재생 중이라 미룬 MuJoCo 계산 · 5 초마다 · 수정 목록 170
        self._precompute_deferred_timer = self.create_timer(5.0, self._precompute_deferred_tick)
        # 통신성 드라이브 알람 자동 초기화 · 스케줄 모드 · 축마다 1시간 3번 · 수정 목록 178
        self._auto_fault_recovery = AutoFaultRecovery()
        self._auto_fault_timer = self.create_timer(1.0, self._auto_fault_tick)

    def _auto_fault_tick(self) -> None:
        """통신성 알람(Err80 · 81 · 84 · 85 · 88)이 2 s 넘게 그대로면 초기화하고 서보를 다시 켠다 · 178

        기구 · 부하성 알람은 하지 않는다 · 스케줄 모드에서만(사람 없는 운영) · 한도를 넘으면 운영 로그에
        한 번 남기고 그 헤드는 정지 그대로 · 그룹 복귀는 연동 노드가 회차 경계에서 한다.
        """
        try:
            motors = self._manual._motion_state_motors()
            if not any(motor.get('fault') for motor in motors):
                self._auto_fault_recovery.plan(motors, enabled=False)
                return
            enabled = run_mode_gate.current_run_mode(self) == 'schedule'
            plan = self._auto_fault_recovery.plan(motors, enabled=enabled)
        except Exception as exc:  # noqa: BLE001 · 자동 복구가 브리지를 멈추면 안 된다
            self.get_logger().warning(f'자동 오류 초기화 점검 실패 · {exc}')
            return
        for item in plan['exhausted']:
            text = (
                f'{item["axis"]}번 모터 Err{item["code"]}: 자동 오류 초기화 한도(1시간 3회) 초과. '
                '해당 헤드는 정지 상태를 유지합니다. 현장 확인이 필요합니다'
            )
            self.get_logger().error(text)
            self._motor_event_log.append('error', 'auto_fault_reset_exhausted', f'{item["axis"]}번 모터', text, item)
        for item in plan['reset']:
            axis = int(item['axis'])
            result = self._manual.ac_servo_control('fault_reset', axis, 'selected')
            text = (
                f'{axis}번 모터 Err{item["code"]}: 자동 오류 초기화 {item["attempt"]}/3회 '
                f'{"성공" if result.get("success") else "실패: " + str(result.get("message") or "")}'
            )
            self.get_logger().warning(text)
            self._motor_event_log.append('error', 'auto_fault_reset', f'{axis}번 모터', text, item)
            if result.get('success'):
                # 초기화는 드라이브를 서보 OFF 로 떨어뜨린다 · 상태가 반영된 뒤 다시 켠다
                timer = threading.Timer(
                    1.5, lambda a=axis: self._manual.ac_servo_control('servo_on', a, 'selected'),
                )
                timer.daemon = True
                timer.start()

    def _log_started(self) -> None:
        """무엇을 물고 떴는지 남긴다 · 현장에서 이 줄 하나로 원인을 찾는다."""
        self.get_logger().info(
            f'motion_web_bridge started: topic={self.motion_state_topic}, '
            f'scan_service={self.scan_service}, '
            f'scan_ac_servo_service={self.scan_ac_servo_service}, '
            f'scan_dynamixel_service={self.scan_dynamixel_service}, '
            f'jog_request_topic={self.jog_request_topic}, '
            f'jog_result_topic={self.jog_result_topic}, '
            f'action_request_topic={self.action_request_topic}, '
            f'action_result_topic={self.action_result_topic}, '
            f'motion_mapping_request_topic={self.motion_mapping_request_topic}, '
            f'motion_mapping_response_topic={self.motion_mapping_response_topic}, '
            f'motion_run_request_topic={self.motion_run_request_topic}, '
            f'motion_run_response_topic={self.motion_run_response_topic}, '
            f'max_jog_delta_deg={self.max_jog_delta_deg:g}, '
            f'motor_config_file={self._motor_config.selected}, '
            f'motion_projects_dir={self.motion_projects_dir}, '
            f'restart_script={self._motor_config.restart_script}, '
            f'url={self._web_access["url"]}'
        )

    def _motion_state_callback(self, msg: String) -> None:
        try:
            payload = json.loads(msg.data)
        except json.JSONDecodeError:
            self.get_logger().warn(f'Invalid {self.motion_state_topic} JSON received.')
            return

        if (
            not self._project.selected_owns_runtime()
            or not self._project.payload_matches_selected(
                payload, require_generation=False
            )
        ):
            return
        with self._lock:
            self._motion_state = payload
            self._motion_state_received_at = time.time()
        self._motor_event_log.record_motor_error_transitions(
            payload, lambda: self._joint_names_for_motor_events(payload),
        )
        self._motor_event_log.record_minas_absolute_transition(payload)
        self._motor_event_log.record_mailbox_stuck_transition(payload)   # 멈춘 메일박스 · 139 ③

    def _joint_names_for_motor_events(self, payload: Dict[str, Any]) -> Dict[int, str]:
        """운영 로그 「0번 모터 · 조인트 이름」 · 적용된 조인트 매핑에서 축 → 조인트 이름 · 수정 목록 167

        운영 로그가 새로 적을 오류가 있을 때만 부른다(`record_motor_error_transitions`) ·
        매핑은 실행 컨텍스트마다 한 번 읽어 둔 것(`_monitoring_mapping_rows_for_context`) · 못 찾으면 빈 표
        """
        motors = payload.get('motors') if isinstance(payload, dict) else None
        if not isinstance(motors, list):
            return {}
        try:
            rows = self._monitoring_mapping_rows_for_context(
                self._execution_context.status(validate_files=False),
                self.project_repository.selected_project_id(),
            )
            probe = {'motors': [dict(motor) for motor in motors if isinstance(motor, dict)]}
            add_monitoring_motion_values(probe, rows, {})
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            return {}
        names: Dict[int, str] = {}
        for motor in probe['motors']:
            joint = str(motor.get('motion_id') or '').strip()
            try:
                axis = int(motor.get('controller_index'))
            except (TypeError, ValueError):
                continue
            if joint:
                names[axis] = joint
        return names

    def _record_upper_service_crash(self) -> None:
        """launch 가 남긴 비정상 종료 표지를 모터 이벤트로 옮긴다 · 수정 목록 72"""
        marker = upper_restart.take_marker(self.workspace_root)
        if not marker:
            return
        content = upper_restart.event_content(marker)
        self.get_logger().error(f'[상위 서비스 재시작] {content}')
        self._motor_event_log.append(
            category='system',
            event_type='upper_service_crashed',
            target=str(marker.get('node') or '상위 서비스'),
            content=content,
            details=marker,
        )

    def _motion_value_callback(self, msg: String) -> None:
        try:
            payload = json.loads(msg.data)
        except json.JSONDecodeError:
            self.get_logger().warn(f'Invalid {self.motion_value_topic} JSON received.')
            return
        if not isinstance(payload, dict):
            return
        project_id = str(payload.get('project_id') or '')
        try:
            generation = int(payload.get('project_generation'))
        except (TypeError, ValueError):
            return
        if (
            project_id != self.project_repository.selected_project_id()
            or generation != self.current_project_generation()
        ):
            return
        raw_values = payload.get('values')
        if not isinstance(raw_values, dict):
            return
        source = str(payload.get('source') or '')
        stamp = _monitoring_finite_float(payload.get('stamp')) or time.time()
        updates = {}
        for motion_id, value in raw_values.items():
            key = str(motion_id or '').strip()
            number = _monitoring_finite_float(value)
            if key and number is not None:
                updates[key] = number
        if not updates:
            return
        with self._motion_value_lock:
            if (
                self._motion_value_state.get('project_id') != project_id
                or self._motion_value_state.get('project_generation') != generation
            ):
                self._motion_value_state = {
                    'project_id': project_id,
                    'project_generation': generation,
                    'values': {},
                    'sources': {},
                    'stamps': {},
                }
            values = self._motion_value_state['values']
            sources = self._motion_value_state['sources']
            stamps = self._motion_value_state['stamps']
            for motion_id, value in updates.items():
                if stamp < float(stamps.get(motion_id) or 0.0):
                    continue
                values[motion_id] = value
                sources[motion_id] = source
                stamps[motion_id] = stamp

    def _motion_mapping_response_callback(self, msg: String) -> None:
        try:
            payload = json.loads(msg.data)
        except json.JSONDecodeError:
            self.get_logger().warn(f'Invalid {self.motion_mapping_response_topic} JSON received.')
            return
        if not isinstance(payload, dict):
            return

        request_id = str(payload.get('request_id') or '')
        if not request_id or not self._response_matches_current_generation(payload):
            return

        self._motion_mapping_store.store(request_id, payload)

    def _motion_run_response_callback(self, msg: String) -> None:
        try:
            payload = json.loads(msg.data)
        except json.JSONDecodeError:
            self.get_logger().warn(f'Invalid {self.motion_run_response_topic} JSON received.')
            return
        if not isinstance(payload, dict):
            return

        request_id = str(payload.get('request_id') or '')
        if not request_id or not self._response_matches_current_generation(payload):
            return

        self._motion_run_store.store(request_id, payload)
        status = payload.get('status')
        with self._motion_run_lock:
            if isinstance(status, dict) and self._project.payload_matches_selected(status):
                self._motion_run_status = status
        if isinstance(status, dict) and self._project.payload_matches_selected(status):
            self._motor_event_log.record_motion_run_transition(status)

    def _schedule_status_callback(self, msg: String) -> None:
        """스케줄 노드가 내보낸 마지막 상태 · 화면이 읽을 수 있게 들고 있는다."""
        try:
            payload = json.loads(msg.data)
        except json.JSONDecodeError:
            self.get_logger().warn('스케줄 상태 JSON 을 읽지 못했습니다')
            return
        if not isinstance(payload, dict):
            return
        with self._schedule_status_lock:
            self._schedule_status = payload
            self._schedule_status_monotonic = time.monotonic()

    def schedule_node_status(self) -> Dict[str, Any]:
        """스케줄 노드가 살아 있는가 · 마지막으로 무엇을 말했나.

        노드가 죽으면 값이 늙는다 · 늙은 값을 현재처럼 보여주면 "거부당한 적
        없다" 로 읽혀서, 실제로는 스케줄이 아예 안 도는 상태를 놓친다.
        """
        with self._schedule_status_lock:
            payload = dict(self._schedule_status)
            stamp = self._schedule_status_monotonic
        age = (time.monotonic() - stamp) if stamp else None
        return {
            'received': bool(stamp),
            'age_sec': age,
            'last_failure': dict(payload.get('last_failure') or {}),
            # 지금 돌아야 하는 구간 안인가 · 멈춰도 다시 시작되는지의 근거 · §6-149
            'active_schedule_id': payload.get('active_schedule_id') or '',
            # 이 PC 스케줄의 운영시간(슬레이브도) · 수정 목록 178
            'window_schedule_id': payload.get('window_schedule_id') or '',
            # 이어지는 운영시간이 끝나는 시각(유닉스 초) · 0 = 없음 · 수정 목록 182
            'window_ends_at': float(payload.get('window_ends_at') or 0.0),
            'reconcile_interval_sec': payload.get('reconcile_interval_sec'),
        }

    def _earthquake_emergency_stop(self, cause: str = '지진') -> None:
        """지진 정지 · 화면 「긴급 정지」 와 같은 두 단계 · 서보 끔 잠김 먼저 → 재생 정지 · 그룹 정지 신호는 없음 · H1 ·
        `cause` · 로그 「재생 정지 · 지진 M4.6 · 42.0 km」 · H2"""
        self.publish_safety_stop(True, cause)
        try:
            self.motion_run_stop(cause)
        except Exception as exc:  # noqa: BLE001 · 잠김이 이미 모든 명령을 막는다
            self.get_logger().warn(f'지진 정지 · 재생 정지 요청 실패: {exc}')

    def _store_network_pcs(self) -> list:
        """같은 망 PC 표 · 연동 노드 상태에서 · 매장 화면 · H3"""
        runtime = self.coordination.snapshot().get('runtime') or {}
        rows = runtime.get('network_pcs') if isinstance(runtime, dict) else []
        return list(rows) if isinstance(rows, list) else []

    def _store_run_status(self) -> Dict[str, Any]:
        """재생 상태 · 받아 둔 값(요청하지 않는다 · 화면이 2 초마다 묻는다) · 매장 화면 · H3"""
        with self._motion_run_lock:
            return dict(self._motion_run_status) if self._motion_run_status else {}

    def _store_playing(self) -> bool:
        """재생이 도는가(초기 위치 이동 포함) · 상태를 아직 못 받았으면 아님 · 매장 화면 · H5"""
        state = str(self._store_run_status().get('state') or '')
        return bool(state) and run_state.is_running(state)

    def _store_next_cycle_unix(self) -> float:
        """시간표 재생 다음 회차 시각 · 신호 재생 · 모름 = 0 · 매장 화면 · H3"""
        runtime = self.coordination.snapshot().get('runtime') or {}
        timetable = runtime.get('timetable') if isinstance(runtime, dict) else {}
        if not isinstance(timetable, dict) or timetable.get('mode') != 'clock':
            return 0.0
        try:
            return float(timetable.get('next_start_unix') or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _resume_schedule_end(self) -> None:
        """브리지가 다시 켜졌다 · 같은 구간 끝의 주차 다시 시도 · 포기 알림을 잇는다(횟수는 파일) · 수정 목록 131"""
        try:
            self.schedule_end.resume()
        except Exception as exc:  # noqa: BLE001 · 이어 하지 못해도 브리지는 뜬다
            self.get_logger().warn(f'[스케줄 끝] 지난 주차 다시 시도 기록을 읽지 못했습니다 · {exc}')

    def _schedule_window_open(self) -> bool:
        """스케줄 노드가 지금 운영 구간 안이라고 말하나 · 늙은 값 · 슬레이브(말 안 함)는 False · 수정 목록 131"""
        status = self.schedule_node_status()
        age = status.get('age_sec')
        if not status.get('received') or age is None or age > SCHEDULE_STATUS_FRESH_SEC:
            return False
        return bool(status.get('active_schedule_id'))

    def _schedule_own_window_open(self) -> bool:
        """이 PC 스케줄로 지금 운영시간인가 · 마스터 · 슬레이브 모두 · 늙은 값이면 False · 수정 목록 178"""
        try:
            status = self.schedule_node_status()
        except Exception:  # noqa: BLE001 · 못 보면 운영시간 아님(스스로 잇지 않는다)
            return False
        age = status.get('age_sec')
        if not status.get('received') or age is None or age > SCHEDULE_STATUS_FRESH_SEC:
            return False
        return bool(status.get('window_schedule_id') or status.get('active_schedule_id'))

    def _schedule_own_window_ends_at(self) -> float:
        """이 PC 스케줄의 운영시간이 이어서 끝나는 시각(유닉스 초) · 밖이거나 늙은 값이면 0 · 수정 목록 182"""
        if not self._schedule_own_window_open():
            return 0.0
        try:
            return float(self.schedule_node_status().get('window_ends_at') or 0.0)
        except Exception:  # noqa: BLE001 · 못 보면 없음
            return 0.0

    def _motion_run_status_callback(self, msg: String) -> None:
        try:
            payload = json.loads(msg.data)
        except json.JSONDecodeError:
            self.get_logger().warn(f'Invalid {self.motion_run_status_topic} JSON received.')
            return
        if not isinstance(payload, dict):
            return
        # 재생 관리자가 떴다 · 프로젝트 거름 앞 · 프로젝트가 없어도 「떴다」 는 맞다 · 수정 목록 202
        startup = getattr(self, '_startup', None)
        if startup is not None:
            startup.mark('motion_run_manager')
        if not self._project.payload_matches_selected(payload):
            return
        with self._motion_run_lock:
            self._motion_run_status = payload
        self._motor_event_log.record_motion_run_transition(payload)

    def _safety_status_callback(self, msg: String) -> None:
        try:
            payload = json.loads(msg.data)
        except json.JSONDecodeError:
            self.get_logger().warn(f'Invalid {self.safety_status_topic} JSON received.')
            return
        if isinstance(payload, dict):
            with self._safety_status_lock:
                self._safety_status = payload
                changed = getattr(self, '_safety_status_changed', None)
                if changed is not None:
                    changed.notify_all()
            watchdog = getattr(self, 'supervisor_watchdog', None)
            if watchdog is not None:
                watchdog.safety_received(payload)
            # supervisor 가 떴다 · 수정 목록 202
            startup = getattr(self, '_startup', None)
            if startup is not None:
                startup.mark('supervisor')

    def wait_for_stop_settled(self, marker, timeout_sec: float) -> bool:
        """이 정지(표지)의 「정지 정리 끝」 을 기다린다 · safety 상태가 올 때마다 깨어 본다 · 수정 목록 200

        감독은 재생 노드가 정지 표지를 보고 정지 전 재생 세션을 닫았다고 알려 올 때 `stop_settled` 를
        세운다 · 상한(`timeout_sec`)은 고장 감지뿐(재생 노드가 멈춰 알리지 못함) · 넘기면 거짓.
        """
        changed = getattr(self, '_safety_status_changed', None)
        if changed is None or marker is None:
            return False
        deadline = time.monotonic() + max(float(timeout_sec), 0.0)
        with changed:
            while not stop_fence.settled_for(self._safety_status, marker):
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                changed.wait(remaining)
            return True

    def _wait_for_motion_mapping_result(
        self,
        request_id: str,
        timeout_sec: float = 2.0,
    ) -> Optional[Dict[str, Any]]:
        return self._motion_mapping_store.wait(request_id, timeout_sec)

    def _wait_for_motion_run_result(
        self,
        request_id: str,
        timeout_sec: float = 2.0,
    ) -> Optional[Dict[str, Any]]:
        return self._motion_run_store.wait(request_id, timeout_sec)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            motion_state = copy.deepcopy(self._motion_state)
            received_at = self._motion_state_received_at
        with self._motion_value_lock:
            motion_value_state = copy.deepcopy(self._motion_value_state)
        with self._motion_run_lock:
            motion_run_status = dict(self._motion_run_status) if self._motion_run_status else {}
        with self._safety_status_lock:
            safety_status = dict(self._safety_status) if self._safety_status else {}

        runtime_status = motor_config_rules.runtime_service_status(
            motion_state,
            applied_motor_config_file=getattr(getattr(self, '_motor_config', None), 'applied', None),
            repository=getattr(self, 'project_repository', None),
            workspace_root=getattr(self, 'workspace_root', Path()),
        )
        # Websocket status is published frequently. The stored execution
        # project service).  The stored execution context hashes every active
        # project file, so validating it for every websocket frame makes page
        # and API responses contend with continuous disk reads and hashing.
        # The coordinator and explicit context endpoints still perform the
        # full validation; a status frame only reports that validated result.
        execution_context = self._execution_context.status(validate_files=False)
        motor_operation = self.project_repository.runtime.motor_operation_status()
        selected_project_id = self.project_repository.selected_project_id()
        runtime_project_id = self._project.runtime_project_id_from_path()
        stored_context = execution_context.get('context')
        motor_config_applied = bool(
            isinstance(stored_context, dict)
            and stored_context.get('project_id') == selected_project_id
            and stored_context.get('motor_applied')
        )
        project_scope = {
            'selected_project_id': selected_project_id,
            'runtime_project_id': runtime_project_id,
            'runtime_matches_selected': bool(
                selected_project_id
                and runtime_project_id
                and selected_project_id == runtime_project_id
            ),
            'motor_config_applied': motor_config_applied,
        }
        # 적용된 조인트 매핑의 범위 미확인 줄 · 상단 빨간 칸 · 재생 계획과 같은 판정 · 수정 목록 97
        mapping_range_blocker = ''
        if isinstance(motion_state, dict):
            mapping_rows = self._monitoring_mapping_rows_for_context(
                execution_context,
                selected_project_id,
            )
            mapping_range_blocker = joint_mapping.range_block_reason(mapping_rows)
            current_generation = self.current_project_generation()
            if (
                motion_value_state.get('project_id') != selected_project_id
                or motion_value_state.get('project_generation') != current_generation
            ):
                motion_value_state = {}
            add_monitoring_motion_values(
                motion_state,
                mapping_rows,
                motion_value_state,
            )
            motion_state['project_scope'] = project_scope
            motion_state['project_generation'] = current_generation

        watchdog = getattr(self, 'supervisor_watchdog', None)
        startup = getattr(self, '_startup', None)
        return {
            'bridge_state': 'ok',
            # supervisor 살아 있나 · 자동 재시작 횟수 · 수정 목록 29
            'supervisor_watchdog': watchdog.snapshot() if watchdog is not None else {},
            # 프로그램 「준비 끝」 · 오래 안 끝나면 `overdue` → 확인할 일 · 수정 목록 202
            'startup': startup.status() if startup is not None else {},
            # 지진 감시 · 대기 중이면 확인할 일 · humble 만(임시) · 수정 목록 H1
            'earthquake': self.earthquake_guard.status() if getattr(self, 'earthquake_guard', None) else {},
            'bridge_instance_id': str(getattr(self, '_bridge_instance_id', '')),
            'bridge_started_at': getattr(self, '_bridge_started_at', None),
            'project_generation': self.current_project_generation(),
            'system_info': {
                'hostname': socket.gethostname(),
                'workspace_root': str(Path(getattr(self, 'workspace_root', Path.cwd())).resolve()),
                'motion_projects_dir': str(Path(getattr(self, 'motion_projects_dir', Path.cwd())).resolve()),
            },
            'service_management': {
                'managed': bool(os.environ.get('MOTION_CONTROL_SERVICE_UNIT')),
                'mode': 'automatic' if os.environ.get('MOTION_CONTROL_SERVICE_UNIT') else 'manual',
                'unit': str(os.environ.get('MOTION_CONTROL_SERVICE_UNIT') or ''),
                'motor_managed': (
                    os.environ.get('MOTION_MOTOR_SERVICE_UNIT') == 'motion-motor.service'
                ),
                'motor_unit': str(os.environ.get('MOTION_MOTOR_SERVICE_UNIT') or ''),
                'runtime': runtime_status,
            },
            'motion_state_topic': self.motion_state_topic,
            # 서버 시각 · 웹 3D 가 실물 재생 위치를 서버 시계로 맞춘다 · 수정 목록 92
            'server_time': time.time(),
            'motion_state_received_at': received_at,
            'motion_state_age_sec': None if received_at is None else round(time.time() - received_at, 3),
            'motion_test_limits': {
                'max_jog_delta_deg': self.max_jog_delta_deg,
            },
            'web_access': self._web_access,
            # 「모터를 움직일 수 있나」의 답 · 화면은 이것을 그대로 보여준다 · §6-171
            'motor_action_blocker': self.motor_action_blocker(
                safety_status=safety_status,
                execution_context=execution_context,
            ),
            # 연결된 MINAS 드라이브 앱솔루트 미확인 사유 · 상단 빨간 칸 · 수정 목록 62
            'minas_absolute_blocker': self.minas_absolute_blocker(),
            # 다회전 클리어 뒤 기준점 다시 지정 전 · 재생·초기 이동·스케줄·그룹 참가 막힘 · 「확인할 일」 · 수정 목록 140 ③
            'multiturn_clear': self.multiturn_clear_status(),
            # 조인트 범위 미확인 사유 · 재생·초기 이동이 막혀 있다 · 수정 목록 97
            'mapping_range_blocker': mapping_range_blocker,
            # 지금 도는 모터 프로그램의 부팅 값이 지금 설정과 다른가 · 「설정 적용 필요」 · 수정 목록 116
            'boot_params': (
                self.boot_params.public_status()
                if getattr(self, 'boot_params', None) is not None else {}
            ),
            # 운영 종료 동작 · `notice` 가 있으면 「확인할 일」 (주차 실패 · 그 자리에서 서보 끔) · 수정 목록 131
            'schedule_end': (
                self.schedule_end.status()
                if getattr(self, 'schedule_end', None) is not None else {}
            ),
            'motion_run_status': motion_run_status,
            'motor_activity': motor_activity_snapshot(
                motion_run_status,
                safety_status,
            ),
            'safety_status': safety_status,
            'execution_context': execution_context,
            'motor_operation': motor_operation,
            'project_scope': project_scope,
            'coordination': (
                self._coordination_web_bridge.snapshot()
                if hasattr(self, '_coordination_web_bridge') else {}
            ),
            'motion_state': motion_state,
        }

    def coordination_local_readiness(self, payload: Any = None) -> Dict[str, Any]:
        """Check the currently active local execution files and safety state."""
        return local_motion_readiness(self, payload)

    def record_coordination_note(
        self, event_type: str, content: str, details: Dict[str, Any],
    ) -> Dict[str, Any]:
        """연동 기록을 운영 로그에 · 그룹 실행에서 뺀 PC 등 · 수정 목록 30-2"""
        self._motor_event_log.append(
            category='coordination',
            event_type=event_type,
            target='그룹 연동',
            content=content[:500],
            details=details,
        )
        return {'success': True}

    def coordination_local_status(self, *, link_down: bool = False) -> Dict[str, Any]:
        """연동 노드에 주는 웹 쪽 칸 · 0.5 s 마다 · 못 받아도 그룹에서 빠지지 않는다 · 수정 목록 209

        재생 상태 · 안전 상태는 연동 노드가 재생 관리자 · 감독에서 로컬 DDS 로 직접 받는다(`local_link.py`) ·
        여기 실린 같은 칸은 그 연결이 없을 때(되돌리기)만 쓴다 · 이 질문은 더 이상 연동 노드 생사의 근거가
        아니다(웹 역감시는 `topics.COORDINATION_ALIVE`).

        `link_down` · 연동 노드가 로컬 연결을 못 열어 웹 길로 되돌린 동안만 · 그때는 「살아 있음」 토픽을 낼 길이 없다 ·
        이 질문을 「살아 있음」 으로 센다(209 전과 같은 근거) · 안 세면 그 PC 의 그룹 재생을 역감시가 바로 세웠다 · 206 · 209 잇기
        """
        if link_down:
            with self._coordination_alive_lock:
                self._coordination_alive_monotonic = time.monotonic()
        with self._motion_run_lock:
            motion_run_status = (
                dict(self._motion_run_status) if self._motion_run_status else {}
            )
        with self._safety_status_lock:
            safety_status = (
                dict(self._safety_status) if self._safety_status else {}
            )
        startup = getattr(self, '_startup', None)
        return {
            'bridge_state': 'ok',
            'sampled_monotonic': time.monotonic(),
            # 「준비 끝」 · 이 웹 프로세스 번호(다시 뜨면 바뀜) · 연동 노드가 기동 · 다시 시작을 시간 대신
            # 이것으로 가른다(전 90 s · 120 s) · 칸이 없는 옛 웹은 답한 것을 준비 끝으로 본다 · 수정 목록 202
            'ready': startup.ready if startup is not None else True,
            'bridge_instance_id': str(getattr(self, '_bridge_instance_id', '')),
            'motion_run_status': motion_run_status,
            'safety_status': safety_status,
            # 운전 모드 · 하트비트로 마스터에게 · 오프·수동 PC 는 그룹 시작에서 뺀다 · 수정 목록 30-6
            'operation_mode': self._cached_operation_mode(),
            # 실행 준비 안 됨(설정 없음 · 모터 끊김 등) · 하트비트로 · 마스터가 선택 때 미리 뺀다 · 수정 목록 136
            'start_blocker': self._cached_start_blocker(),
            # 이 PC 스케줄로 지금 운영시간인가 · 진행 PC 가 안 보일 때 스스로 이을지 · 수정 목록 178
            'schedule_window_open': self._schedule_own_window_open(),
            # 그 운영시간이 끝나는 시각 · 진행 PC 가 그룹 명령에 싣는다(참가 PC 는 이 값을 따른다) · 수정 목록 182
            'schedule_window_ends_at': self._schedule_own_window_ends_at(),
            # 시간표 재생 · 스케줄 항목 · 재생 목록 · 필요 시간(가장 긴 애니 + 초기 이동) · 2 s 에 한 번 읽음 · 186
            **self._timetable_fields(),
        }

    def _timetable_fields(self) -> Dict[str, Any]:
        source = getattr(self, '_timetable_source', None)
        if source is None:
            from .timetable_source import TimetableSource
            source = self._timetable_source = TimetableSource(self)
        return source.fields()

    def _cached_start_blocker(self) -> str:
        """50ms 마다 불린다 · 1초에 한 번만 본다 · 사람 조작(조그 · 단독 재생)은 연동 노드가 따로 본다

        준비 단계가 다시 맞춰 풀 수 있는 것(적용 중 · 노드 대기)은 넣지 않는다 · 빼기만 하고 넣지는 않는다.
        """
        now = time.monotonic()
        cached = getattr(self, '_start_blocker_cache', None)
        if cached is not None and now - cached[0] < 1.0:
            return cached[1]
        reason = ''
        try:
            context = getattr(self, '_execution_context', None)
            terminal = getattr(context, 'terminal_block_reason', None)
            reason = terminal() if callable(terminal) else ''
            if not reason:
                # 다회전 클리어 뒤 기준점 다시 지정 전 · 그룹 참가도 막는다 · 수정 목록 140 ③
                reason = self.multiturn_clear_blocker()
            if not reason:
                reason = self.motor_runtime_control_blocker()
        except Exception:  # noqa: BLE001 · 못 보면 빈 값 · 준비 단계가 다시 본다
            reason = ''
        text = f'실행 준비 미완료: {reason}'[:200] if reason else ''
        self._start_blocker_cache = (now, text)
        return text

    def _cached_operation_mode(self) -> str:
        """50ms 마다 불린다 · 파일은 1초에 한 번만 읽는다."""
        now = time.monotonic()
        cached = getattr(self, '_operation_mode_cache', None)
        if cached is not None and now - cached[0] < 1.0:
            return cached[1]
        try:
            mode = run_mode_gate.current_run_mode(self)
        except Exception:  # noqa: BLE001 · 못 읽으면 빈 값 · 시작 판정은 준비 단계가 다시 본다
            mode = ''
        self._operation_mode_cache = (now, str(mode or ''))
        return self._operation_mode_cache[1]

    def _coordination_alive_callback(self, msg: String) -> None:
        """연동 노드 「살아 있음」 · 내용은 진단용 · 받은 때만 본다 · 수정 목록 209"""
        with self._coordination_alive_lock:
            self._coordination_alive_monotonic = time.monotonic()

    def _coordination_watchdog_callback(self) -> None:
        """Stop a local group run if its coordination process disappears."""
        with self._motion_run_lock:
            status = dict(self._motion_run_status or {})
        execution_id = str(status.get('execution_id') or '')
        phase = str(status.get('phase') or '')
        active = bool(
            status.get('group_execution')
            and execution_id
            and phase not in {'stopped', 'group_motion_completed', 'error'}
        )
        if not active:
            self._coordination_watchdog_stop_execution_id = ''
            return
        with self._coordination_alive_lock:
            received = self._coordination_alive_monotonic
        quiet = time.monotonic() - received if received else None
        if quiet is not None and quiet <= COORDINATION_ALIVE_TIMEOUT_SEC:
            self._coordination_watchdog_slow_noted = ''
            return
        if self._coordination_watchdog_stop_execution_id == execution_id:
            return
        # 죽었나 · 느린가 · 살아 있으면 10 s 까지 기다린다 · 끊김 시험 E
        alive = process_alive.coordination_alive(
            process_alive.coordination_pid_path(getattr(self, 'workspace_root', None)),
        )
        if alive and quiet is not None and quiet <= COORDINATION_SLOW_TIMEOUT_SEC:
            if getattr(self, '_coordination_watchdog_slow_noted', '') != execution_id:
                self._coordination_watchdog_slow_noted = execution_id
                self._watchdog_log(
                    f'[연동 역감시] 연동 노드 살아 있음 알림 {quiet:.1f} s 끊김 · 프로세스는 살아 있음 · '
                    f'{COORDINATION_SLOW_TIMEOUT_SEC:.0f} s 까지 기다림 · 재생 계속'
                )
            return
        self._watchdog_log(
            '[연동 역감시] '
            + (
                f'연동 노드 살아 있음 알림 {quiet:.1f} s 끊김 · ' if quiet is not None
                else '연동 노드 살아 있음 알림 없음 · '
            )
            + ('살아 있지만 너무 오래 조용함' if alive else '연동 노드 프로세스 없음')
            + ' · 이 PC 재생 정지'
        )
        self._coordination_watchdog_stop_execution_id = execution_id
        threading.Thread(
            target=self.coordination_stop_now,
            name='coordination-watchdog-stop',
            daemon=True,
        ).start()

    def _watchdog_log(self, text: str) -> None:
        try:
            self.get_logger().warn(text)
        except Exception:  # noqa: BLE001 · 로그 실패로 정지 판단을 막지 않는다
            pass

    def coordination_local_control(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a validated loopback request through motion_run_manager."""
        return local_motion_control(self, payload)

    def coordination_stop_now(self, cause: str = '') -> Dict[str, Any]:
        """Publish the final-output safety command before stopping motion run."""
        errors = []
        try:
            request_id = self.publish_safety_stop(False, cause) if cause else self.publish_safety_stop(False)
            safety_stop = {
                'success': True,
                'request_id': request_id,
                'acknowledgement_pending': True,
                'message': '최종 모터 출력 정지 명령 우선 전송 완료',
            }
        except Exception as exc:
            safety_stop = {
                'success': False,
                'request_id': '',
                'acknowledgement_pending': False,
                'message': f'최종 모터 출력 정지 명령 전송 실패: {exc}',
            }
            errors.append(str(safety_stop['message']))
        try:
            result = self.motion_run_stop(cause) if cause else self.motion_run_stop()
        except Exception as exc:
            result = {
                'success': False,
                'message': f'motion_run_manager 정지 요청 실패: {exc}',
            }
        result = dict(result) if isinstance(result, dict) else {
            'success': False,
            'message': 'motion_run_manager 정지 응답 형식 오류',
        }
        result['safety_stop'] = safety_stop
        if errors:
            source_message = str(result.get('message') or '')
            result['success'] = False
            result['message'] = ' · '.join(filter(None, (
                *errors, source_message,
            )))
        return result


    def _monitoring_mapping_rows_for_context(
        self,
        execution_context: Dict[str, Any],
        project_id: str,
    ) -> List[Dict[str, Any]]:
        """Load the applied mapping once per immutable execution context."""
        context_id = str(execution_context.get('context_id') or '')
        context = execution_context.get('context')
        if (
            not execution_context.get('ready')
            or not context_id
            or not project_id
            or not isinstance(context, dict)
            or str(context.get('project_id') or '') != project_id
        ):
            return []
        files = context.get('files')
        mapping_info = (
            files.get('motion_axis_matching')
            if isinstance(files, dict) else None
        )
        if not isinstance(mapping_info, dict):
            return []
        mapping_name = str(mapping_info.get('name') or '').strip()
        expected_sha = str(mapping_info.get('sha256') or '').strip()
        if not mapping_name or not expected_sha:
            return []

        if not hasattr(self, '_monitoring_motion_mapping_lock'):
            self._monitoring_motion_mapping_lock = threading.Lock()
            self._monitoring_motion_mapping_context_id = ''
            self._monitoring_motion_mapping_rows = []
        with self._monitoring_motion_mapping_lock:
            if self._monitoring_motion_mapping_context_id == context_id:
                return copy.deepcopy(self._monitoring_motion_mapping_rows)
            rows: List[Dict[str, Any]] = []
            try:
                result = self.project_repository.read_file(
                    project_id,
                    'motion_axis_matching',
                    mapping_name,
                )
                if str(result.get('sha256') or '') == expected_sha:
                    payload = yaml.safe_load(str(result.get('content') or '')) or {}
                    raw_rows = payload.get('mappings') if isinstance(payload, dict) else None
                    if isinstance(raw_rows, list):
                        rows = [dict(row) for row in raw_rows if isinstance(row, dict)]
            except (AttributeError, OSError, ValueError, yaml.YAMLError):
                rows = []
            self._monitoring_motion_mapping_context_id = context_id
            self._monitoring_motion_mapping_rows = rows
            return copy.deepcopy(rows)

    def motor_action_blocker(
        self, *, safety_status=None, execution_context=None
    ) -> str:
        """모터를 움직이는 기능을 지금 쓸 수 있는가 · 못 쓰면 그 이유 · §6-171

        **화면이 이 판단을 브라우저에서 처음부터 다시 하고 있었다.**

        `main.js` 에 같은 판단이 통째로 또 있었다 · 긴급정지 · 안전 차단 ·
        실행 컨텍스트 · 상태 수신 · 모니터링 · 모터 연결을 순서대로 보고
        제 나름의 문구를 만들었다 · 심지어 「상태가 오래됐나」의 임계값까지
        따로 들고 있었다 (서버 1.0초 · 화면 1.5초).

        같은 질문에 두 답이 있으면 언젠가 갈린다 · 버튼은 켜져 있는데 눌러
        보면 서버가 거절하거나, 그 반대가 된다 · 그때 사용자는 프로그램이
        고장 났다고 본다.

        판단은 여기 하나다 · 화면은 받아서 보여 주기만 한다.

        **화면만 아는 것 하나** : 모터 등록 중의 신원 불일치 · 그것은 아직
        서버에 올라오지 않은 화면 안의 일이라 화면이 덧붙인다.
        """
        if safety_status is None:
            with self._safety_status_lock:
                safety_status = dict(self._safety_status or {})
        if safety_status.get('emergency_latched'):
            return '긴급정지 잠김 상태입니다. 「프로그램 재시작」을 누르세요.'
        if safety_status.get('commands_blocked'):
            return str(
                safety_status.get('message')
                or '서보 에러로 모터 동작이 제한된 상태입니다.'
            )
        if execution_context is None:
            execution_context = self._execution_context.status(validate_files=False)
        if not execution_context.get('ready'):
            return str(
                execution_context.get('message')
                or '현재 프로젝트 실행 설정 적용 대기 중입니다.'
            )
        return self.motor_runtime_control_blocker()

    def _supervisor_watchdog_tick(self) -> None:
        with self._motion_run_lock:
            state = str((self._motion_run_status or {}).get('state') or '')
        reason = self.supervisor_watchdog.tick(state)
        if reason:
            self.get_logger().error(f'[supervisor 감시] {reason}')

    def _restart_upper_services_for_watchdog(self) -> str:
        """상위 서비스만 재시작 · Motor Manager 는 따로라 모터는 홀드 · 수정 목록 29-2

        「프로그램 재시작」 버튼과 같은 서비스를 같은 방법으로 다시 띄운다 ·
        다만 프로젝트 변경 잠금은 보지 않는다 · supervisor 가 죽었으면 어차피
        아무것도 움직이지 못한다.
        """
        managed = str(os.environ.get('MOTION_CONTROL_SERVICE_UNIT') or '').strip()
        if managed != 'motion-control.service':
            return '자동 실행 서비스가 아니므로 재시작 생략'
        services = [managed]
        coordination = str(os.environ.get('MOTION_COORDINATION_SERVICE_UNIT') or '').strip()
        if coordination == 'motion-coordination.service':
            services.append(coordination)
        try:
            motor_config_rules.schedule_managed_service_restart(*services)
        except (OSError, ValueError) as exc:
            return f'재시작 요청 실패: {exc}'
        return '재시작 요청: ' + ', '.join(services)

    @staticmethod
    def _dump_supervisor_threads() -> None:
        """supervisor 에 SIGUSR1 · 스레드 스택이 log/motion_supervisor_threads.log 에 · 14-2"""
        if os.name != 'posix':
            return
        subprocess.run(
            ['/usr/bin/pkill', '-USR1', '-f', 'motion_supervisor/motion_supervisor'],
            check=False, timeout=2.0,
        )
        time.sleep(0.5)

    def motor_runtime_control_blocker(self) -> str:
        watchdog = getattr(self, 'supervisor_watchdog', None)
        silent = watchdog.unresponsive_reason() if watchdog is not None else ''
        if silent:
            return silent
        # 아직 안 뜸(supervisor · 재생 관리자 첫 상태 전) · 고장 글이 아니라 「시작 중」 · 수정 목록 202
        startup = getattr(self, '_startup', None)
        starting = startup.blocker() if startup is not None else ''
        if starting:
            return starting
        lock = getattr(self, '_lock', None)
        if lock is None:
            motion_state = copy.deepcopy(getattr(self, '_motion_state', None))
            received_at = getattr(self, '_motion_state_received_at', None)
        else:
            with lock:
                motion_state = copy.deepcopy(getattr(self, '_motion_state', None))
                received_at = getattr(self, '_motion_state_received_at', None)
        if not isinstance(motion_state, dict) or received_at is None:
            return '모터 상태를 아직 수신하지 못했습니다'
        if time.time() - float(received_at) > 1.0:
            return '모터 상태 수신 중단'

        motors = [
            motor for motor in motion_state.get('motors') or []
            if isinstance(motor, dict)
        ]
        if not motors:
            return '실행할 모터가 없습니다'

        unavailable = []
        faulted = []
        for motor in motors:
            try:
                axis = int(motor.get('controller_index'))
            except (TypeError, ValueError):
                axis = '?'
            if motor.get('fault') is True:
                faulted.append(str(axis))
            if (
                motor.get('connection_connected') is not True
                or str(motor.get('connection_state') or '') != 'online'
            ):
                unavailable.append(str(axis))
        if unavailable:
            return f'연결되지 않은 모터가 있습니다: {", ".join(unavailable)}'
        if faulted:
            return f'오류 상태인 모터가 있습니다: {", ".join(faulted)}'
        setup = getattr(self, 'absolute_setup', None)
        if setup is not None and setup.active():
            return setup.blocker()
        # 연결된 MINAS 드라이브 전부 앱솔루트 확인 전에는 막는다 · 등록 안 된 드라이브도 ·
        # 축 연결·오류 사유가 더 구체적이라 그 뒤에 본다 · 수정 목록 62
        return minas_absolute.block_reason(motion_state.get('minas_absolute'))

    def establish_project_generation_boundary(self, *, force: bool = False) -> None:
        """Synchronize the persistent project generation with the command owner.

        The supervisor is recreated by a full program restart and therefore
        starts at generation zero, while the bridge restores the persisted
        generation.  Establish the boundary before any project consumer can
        become ready so valid MIDI commands are not rejected after restart.
        """
        generation = self.current_project_generation()
        if (
            not force
            and int(getattr(self, '_supervisor_project_generation', 0) or 0)
            == generation
        ):
            return
        boundary_id = self.new_project_request_id('project-boundary')
        boundary = String()
        boundary.data = json.dumps({
            'request_id': boundary_id,
            'project_generation': generation,
            'command': 'project_generation_boundary',
        }, ensure_ascii=False)
        publisher = getattr(self, '_action_request_publisher', None)
        if publisher is not None:
            publisher.publish(boundary)
            acknowledged = self._manual.wait_for_action_result(boundary_id, timeout_sec=1.0)
            if not isinstance(acknowledged, dict) or acknowledged.get('success') is not True:
                raise ValueError(
                    '모터 명령 노드가 프로젝트 전환을 확인하지 않았습니다'
                )
        policy_result = self.publish_servo_alarm_policy()
        if policy_result.get('success') is not True:
            self._execution_context._set_status(
                state='waiting_motor_runtime',
                ready=False,
                project_id=str(self.project_repository.selected_project_id() or ''),
                context_id='',
                message='선택 프로젝트의 서보 에러 정책 적용 대기',
                nodes={},
                failures={
                    'servo_alarm_policy': str(
                        policy_result.get('message') or '응답 없음'
                    ),
                },
            )
            raise ValueError(
                '최종 모터 명령 노드가 서보 에러 정책을 확인하지 않았습니다: '
                f'{policy_result.get("message") or "응답 없음"}'
            )
        self._supervisor_project_generation = generation

    def _build_web_access_info(self) -> Dict[str, Any]:
        lan_ip = self.access_host or self._detect_lan_ip()
        display_host = lan_ip or self.host
        if display_host in ('', '0.0.0.0', '::'):
            display_host = '<this-pc-ip>'
        return {
            'bind_host': self.host,
            'port': self.port,
            'lan_ip': lan_ip,
            'url': f'http://{display_host}:{self.port}/',
        }

    @staticmethod
    def _detect_lan_ip() -> str:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(('8.8.8.8', 80))
                ip = sock.getsockname()[0]
                if ip and not ip.startswith('127.'):
                    return ip
        except OSError:
            pass

        try:
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                if ip and not ip.startswith('127.'):
                    return ip
        except OSError:
            pass

        return ''

    def write_ethercat_alias(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if payload.get('confirmed') is not True:
            return {
                'success': False,
                'message': '확인 미수신으로 EEPROM Alias 쓰기를 중단했습니다.',
            }
        try:
            master_index = int(payload.get('master_index', 0))
            slave_position = int(payload.get('slave_position'))
            new_alias = int(payload.get('new_alias'))
        except (TypeError, ValueError):
            return {
                'success': False,
                'message': (
                    'EtherCAT Master 번호, Slave Position과 EEPROM Alias는 '
                    '정수여야 합니다.'
                ),
            }
        if master_index < 0:
            return {
                'success': False,
                'message': 'EtherCAT Master 번호는 0 이상의 정수여야 합니다.',
            }
        expected = payload.get('expected')
        if not isinstance(expected, dict):
            return {'success': False, 'message': '선택한 장비의 확인 정보가 없습니다.'}
        try:
            result = self.ethercat_alias_manager.write_alias(
                slave_position,
                new_alias,
                expected,
                master_index=master_index,
            )
        except EthercatAliasError as exc:
            return {'success': False, 'message': str(exc)}
        self._motor_event_log.append(
            category='system',
            event_type='ethercat_alias_written',
            target=(
                f'Master {result["master_index"]} · '
                f'Slave {result["slave_position"]}'
            ),
            content=(
                f'EEPROM Alias {result["previous_alias"]} → {result["new_alias"]}'
            ),
            details=result,
        )
        return {'success': True, **result}


    def current_project_generation(self) -> int:
        lock = getattr(self, '_project_generation_lock', None)
        if lock is None:
            return int(getattr(self, '_project_generation', 1))
        with lock:
            return int(self._project_generation)

    def _advance_project_generation(self) -> int:
        with self._project_generation_lock:
            next_generation = self._project_generation + 1
            self.project_repository.set_project_generation(next_generation)
            self._project_generation = next_generation
            return int(self._project_generation)

    # ----------------------------------------------------------------- #
    # 서비스 창구 · 길목이 밑줄 붙은 칸 이름을 알 필요는 없다 · §6-187
    #
    # 라우트 파일들이 `bridge._project` · `bridge._scan` 처럼 속살을 집어
    # 공개 메서드를 불렀다 · **38회** · 서비스 하나의 칸 이름을 바꾸면
    # 길목이 우수수 깨진다.
    #
    # 서비스 쪽 결합을 0으로 만들어 놓고도 **옆문이 열려 있었다** ·
    # 감시 시험이 `motion_web_bridge/*.py` 만 보고 `routes/*.py` 는
    # 안 봤기 때문에 아무도 몰랐다.
    # ----------------------------------------------------------------- #

    @property
    def project(self):
        """프로젝트 생성·전환·삭제와 파일 조작"""
        return self._project

    @property
    def scan(self):
        """모터 찾기"""
        return self._scan

    @property
    def manual(self):
        """수동 조그·동작"""
        return self._manual

    @property
    def motor_config(self):
        """모터 설정 저장·적용"""
        return self._motor_config

    @property
    def motor_event_log(self):
        """모터 사건 기록"""
        return self._motor_event_log

    @property
    def system_update(self):
        """이 PC 코드 갱신 (`install.sh --code-only`) · 「모든 PC 업데이트」 의 한 칸"""
        return self._system_update

    @property
    def system_timezone(self):
        """이 PC 시간대 바꾸기 (polkit · sudo 없이) · 수정 목록 79"""
        return self._system_timezone

    @property
    def wifi(self):
        """이 PC Wi-Fi 보기·바꾸기 · 60초 확인 없으면 되돌림 · 수정 목록 81"""
        return self._wifi

    def _cached_motion_run_status(self) -> Dict[str, Any]:
        with self._motion_run_lock:
            return dict(self._motion_run_status) if self._motion_run_status else {}

    def cached_run_status(self) -> Dict[str, Any]:
        """마지막으로 받은 재생 상태 한 장 · 묻지 않는다(빠름) · 「프로그램 다시 시작」 이 본다 · 수정 목록 144"""
        return self._cached_motion_run_status()

    @property
    def coordination(self):
        """연동 창구 · **없을 수 있다** · 쓰지 않는 PC 에서는 `None` 이다"""
        return getattr(self, '_coordination_web_bridge', None)

    def settle_stopping_run_state(self, message: str) -> bool:
        """정지 중이던 실행을 「정지」로 매듭짓는다 · §6-186

        **제 상태는 제가 적는다.**

        전에는 `motor_config_service` 가 브리지 속에 손을 넣어 직접 적었다.

            with run_lock:
                run_status = getattr(bridge, 'run_status_field', {})
                if run_status.get('state') == 'stopping':
                    bridge.run_status_field = {...}   ← 남의 칸에 직접

        그런데 자물쇠가 없을 때를 대비한 **같은 블록이 한 벌 더** 있었다 ·
        두 벌이 조금씩 달라지면 어느 쪽으로 왔느냐에 따라 「정지 중」이 영영
        안 풀린다 · 실행 적용 해제 뒤에 모터가 잠긴 것처럼 보인다.

        돌려주는 값은 「정말 매듭지었나」다 · 정지 중이 아니었으면 `False` ·
        부르는 쪽이 굳이 상태를 먼저 들여다볼 필요가 없다.
        """
        # 자물쇠가 아직 없을 수 있다 (노드가 다 서기 전, 시험용 껍데기) ·
        # 그 예비가 전에는 **부르는 쪽에** 한 벌 더 있었다 · 여기 한 벌만 둔다
        lock = getattr(self, '_motion_run_lock', None) or contextlib.nullcontext()
        with lock:
            status = getattr(self, '_motion_run_status', None) or {}
            if str(status.get('state') or '') != 'stopping':
                return False
            self._motion_run_status = {
                **dict(status), 'state': 'stopped', 'message': message,
            }
            return True

    def execution_context_status(self, *, validate_files: bool = True) -> Dict[str, Any]:
        """실행 컨텍스트 상태 · 어디 사는지는 브리지만 안다 · §6-186"""
        return self._execution_context.status(validate_files=validate_files)

    def managed_context_nodes(self) -> Dict[str, Any]:
        """실행 컨텍스트를 함께 지키는 노드들 · 이름 → 말 거는 법 · §6-185

        **같은 목록이 세 곳에 적혀 있었다.**

            무효화   네 노드   invalidate_context   0.5초
            적용     네 노드   apply_context        2초
            확인     세 노드   confirm_context      2초

        세 곳 모두 `bridge._request_motion_mapping` · `_request_motion_run` 을
        손으로 나열했다 · 노드가 늘거나 통로 이름이 바뀌면 **세 곳을 모두
        찾아야** 하고, 한 곳을 놓치면 그 노드만 옛 컨텍스트에 남는다.

        목록은 여기 하나다 · **거는 말과 기다리는 시간은 부르는 쪽이 정한다** ·
        그것은 세 경우가 실제로 다르기 때문이다 (합치면 거짓말이 된다).
        """
        return {
            'motion_mapping': self._request_motion_mapping,
            'motion_run': self._request_motion_run,
        }

    # 모션 상태는 ROS 콜백이 계속 갈아끼운다 · 1초보다 오래된 것은 없는
    # 것으로 본다 · 이 값은 운영 수치다 · 바꾸려면 사람이 정한다 · §6-184
    MOTION_STATE_MAX_AGE_SEC = 1.0

    def motion_state(self) -> Optional[Dict[str, Any]]:
        """지금 모션 상태 · **복사본**을 준다 · §6-184

        자물쇠 안에서 복사해 내보낸다 · 전에는 `manual_motor_commands` 가
        자물쇠 안에서 **원본 참조만** 받아 밖에서 읽었다.

            with bridge_lock:
                state = bridge_motion_state    ← 참조만 받는다
            motors = state.get('motors', [])   ← 자물쇠 밖에서 읽는다

        그 사이 ROS 콜백이 `_motion_state` 를 통째로 갈아끼우면 읽던 쪽은 옛
        것을 붙들고 있다 · 자물쇠를 잡은 뜻이 없어진다.
        """
        with self._lock:
            return copy.deepcopy(self._motion_state)

    def motion_state_with_time(self) -> tuple:
        """상태와 **받은 시각**을 함께 · §6-184

        「오래됐나」를 부르는 쪽마다 다르게 따진다.

            1초가 넘었나                     축을 셀 때
            정지 명령을 넣은 뒤에 온 것인가   정지를 확인할 때

        기준이 다르니 판정을 여기서 대신해 줄 수 없다 · 대신 **자물쇠를
        잡는 일**만 맡는다 · 그것이 부르는 쪽마다 틀렸던 부분이다.
        """
        with self._lock:
            return copy.deepcopy(self._motion_state), self._motion_state_received_at

    def fresh_motion_state(
        self, max_age_sec: Optional[float] = None
    ) -> Optional[Dict[str, Any]]:
        """너무 오래된 상태는 없는 것으로 본다 · §6-184

        **같은 검사가 두 곳에 있었다** · `scan_orchestrator` 가 축을 셀 때
        두 번, 글자 하나까지 똑같이.

            if (not isinstance(motion_state, dict)
                or received_at is None
                or time.time() - float(received_at) > 1.0):
                return []

        한쪽만 고치면 「어떤 길로 왔느냐」에 따라 축이 보였다 안 보였다 한다.
        """
        limit = self.MOTION_STATE_MAX_AGE_SEC if max_age_sec is None else max_age_sec
        state, received_at = self.motion_state_with_time()
        if not isinstance(state, dict) or received_at is None:
            return None
        if time.time() - float(received_at) > float(limit):
            return None
        return state

    @contextlib.contextmanager
    def changing_project(self) -> Iterator[None]:
        """프로젝트가 바뀐다 · 세대를 올리고 실행 컨텍스트를 멈춘다 · §6-183

        **한 마디로 끝난다.**

        전에는 프로젝트를 만들 때·고를 때·지울 때 세 곳에서 같은 춤을 손으로
        췄다.

            bridge._execution_context._apply_lock.acquire()
            try:
                bridge._advance_project_generation()
                bridge._execution_context.invalidate_nodes()
                <할 일>
            finally:
                bridge._execution_context._apply_lock.release()

        여섯 줄 중 다섯 줄이 남의 속살이다 · 순서가 하나라도 어긋나면(자물쇠
        전에 세대를 올린다든지) 노드들이 옛 세대를 붙든 채 남는다 · 세 곳이
        따로 적혀 있으니 한 곳만 고치는 실수가 나기 쉬웠다.

        **순서가 왜 이런가** · 자물쇠를 먼저 잡아 재조정을 멈추고, 그 다음
        세대를 올리고, 그 세대로 노드들을 무효화한다 · 반대로 하면 재조정이
        옛 세대와 새 세대 사이에 끼어든다.
        """
        with self._execution_context.paused_for_project_change():
            self._advance_project_generation()
            self._execution_context.invalidate_nodes()
            yield

    def select_motor_axes_file(self, path: Any = None) -> None:
        """이 모터 축 파일을 쓴다 · 빈 값이면 고른 것 없음 · §6-183"""
        self._motor_config.select_file(path)

    def selected_motor_axes_file(self) -> Path:
        return self._motor_config.selected_file()

    def applied_motor_axes_file(self) -> Path:
        return self._motor_config.applied_file()

    def mark_project_selected(self, project_id: Any) -> None:
        """골랐지만 아직 적용 전이다 · 판정은 실행 컨텍스트가 한다 · §6-183"""
        self._execution_context.mark_project_selected(str(project_id))

    def reconcile_execution_context(self) -> Dict[str, Any]:
        """실행 컨텍스트를 지금 상태에 맞춘다 · §6-183

        실행 컨텍스트가 브리지의 어느 칸에 사는지는 브리지만 안다 ·
        프로젝트 쪽은 「맞춰라」만 말한다.
        """
        return self._execution_context.reconcile()

    def new_project_request_id(self, prefix: str) -> str:
        return generation.new_request_id(prefix, self.current_project_generation())

    def _response_matches_current_generation(self, payload: Any) -> bool:
        return generation.response_matches(payload, self.current_project_generation())

    def forget_project_memory(self) -> None:
        """프로젝트가 바뀌었다 · 들고 있던 것을 버린다 · §6-170

        **제 것은 제가 버린다.**

        전에는 `project_service` 가 이 일을 했다 · 프로젝트를 다루는 쪽이
        브리지 속으로 손을 넣어 `_motion_state` 를 `None` 으로, `_motion_run_status`
        를 `{}` 로 만들고, 락 세 개를 직접 잡았다 · 그 한 메서드 때문에
        `project_service` 가 브리지의 **13가지 속살**을 알아야 했다.

        그래서 프로젝트를 건드릴 때마다 MIDI·모터·스튜디오가 딸려 왔다 ·
        어느 하나의 이름이 바뀌면 프로젝트 쪽이 깨졌다.

        이제 프로젝트 쪽은 **한 마디만 한다** — 「잊어라」 · 무엇을 어떻게
        잊을지는 가진 쪽이 안다.
        """
        with self._lock:
            self._motion_state = None
            self._motion_state_received_at = None
        with self._motion_run_lock:
            self._motion_run_status = {}
        self._motor_event_log.clear_project_memory()
        self._manual.clear_pending()
        self.manual_stream.clear_pending()
        self._motion_mapping_store.clear()
        self._motion_run_store.clear()
        scan = getattr(self, '_scan', None)
        if scan is not None:
            scan.clear_progress()

    def ensure_project_mutation_allowed(self, project_id: Any) -> None:
        """검사는 프로젝트 쪽이 한다 · 여기서는 넘기기만 · §6-183

        브리지 밖(`motor_config_service`)에서도 이 검사가 필요해서 남겨 둔
        통로다 · **판정은 `ProjectService` 가 한다** · 프로젝트 쪽이 이 길로
        돌아오면 제자리 돌기가 되므로, 거기서는 제 것을 직접 부른다.
        """
        self._project.ensure_mutation_allowed(project_id)

    def servo_alarm_policy(self) -> Dict[str, Any]:
        project_id = self.project_repository.selected_project_id()
        stored = self.project_repository.load_servo_alarm_policy(project_id)
        overrides = normalize_overrides(stored.get('overrides'))
        return self._servo_alarm_policy_payload(project_id, overrides)

    def _servo_alarm_policy_payload(
        self,
        project_id: str,
        overrides: Dict[str, int],
    ) -> Dict[str, Any]:
        catalog = catalog_payload(overrides)
        effective_grades = effective_grade_map(overrides)
        return {
            'success': True,
            'project_id': project_id,
            'project_generation': self.current_project_generation(),
            'catalog_version': SERVO_ALARM_CATALOG_VERSION,
            'grade_definitions': GRADE_DEFINITIONS,
            'overrides': overrides,
            'effective_grades': effective_grades,
            'policy_revision': policy_revision(
                effective_grades,
                SERVO_ALARM_CATALOG_VERSION,
            ),
            'counts': configured_counts(catalog),
            'catalog': catalog,
        }

    def save_servo_alarm_policy(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        project_id = self.project_repository.require_selected_project_id()
        self._project.ensure_change_allowed()
        overrides = normalize_overrides(payload.get('overrides'))
        previous = self.servo_alarm_policy()
        candidate = self._servo_alarm_policy_payload(project_id, overrides)
        published = self.publish_servo_alarm_policy(candidate)
        if published.get('success') is not True:
            raise ValueError(
                '서보 에러 등급을 Supervisor에 적용하지 못해 저장하지 않았습니다: '
                f'{published.get("message") or "응답 없음"}'
            )
        try:
            saved = self.project_repository.save_servo_alarm_policy(
                project_id,
                overrides,
            )
        except Exception:
            self.publish_servo_alarm_policy(previous)
            raise
        return {
            **candidate,
            'message': '현재 프로젝트의 서보 에러 등급을 저장하고 적용했습니다',
            'saved': saved,
            'supervisor_applied': True,
            'supervisor_message': published.get('message', ''),
        }

    def publish_servo_alarm_policy(
        self,
        policy: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        policy = policy or self.servo_alarm_policy()
        request_id = self.new_project_request_id('servo-alarm-policy')
        payload = {
            'request_id': request_id,
            'project_generation': self.current_project_generation(),
            'project_id': policy.get('project_id', ''),
            'command': 'servo_alarm_policy_update',
            'catalog_version': policy['catalog_version'],
            'grades': policy['effective_grades'],
            'policy_revision': policy['policy_revision'],
        }
        publisher = getattr(self, '_safety_request_publisher', None)
        if publisher is None:
            return {'success': False, 'message': '서보 에러 정책 전송 경로가 없습니다'}
        publisher.publish(
            String(data=json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
        )
        result = self._manual.wait_for_jog_result(request_id, timeout_sec=1.0)
        if not isinstance(result, dict):
            return {'success': False, 'message': 'Supervisor 정책 적용 응답이 없습니다'}
        return {
            'success': bool(result.get('success')),
            'message': str(result.get('message') or ''),
            'request_id': request_id,
        }


    def list_motion_mappings(self) -> Dict[str, Any]:
        result = self._request_motion_mapping('list', {})
        project_id = self.project_repository.selected_project_id()
        if not project_id:
            result['message'] = NO_PROJECT_SELECTED
        else:
            result['message'] = '현재 프로젝트의 조인트 매핑을 불러왔습니다'
        # 어느 것이 **등록된** 파일인가를 같이 말한다 · §6-238
        #
        # 전에는 안 말해줬다 · 그래서 화면은 목록의 **첫 번째**를 골랐다 ·
        # 파일이 하나뿐이면 우연히 맞지만, 프로젝트가 물고 있는 파일이
        # 무엇인지와는 아무 상관이 없는 규칙이었다.
        result['active_file_id'] = self.project_repository.active_file_name(
            project_id, 'motion_axis_matching'
        ) if project_id else ''
        return result

    def _present_motor_refs(self) -> set:
        """지금 이 PC 에 달려 있는 모터의 `motor_ref` 들 · §6-141

        매핑 검사는 `motion_mapping_manager` 가 하는데 그 노드는 모터 상태를
        받지 않는다 · 무엇이 실제로 달려 있는지는 여기(브리지)만 안다.
        """
        with self._lock:
            motion_state = copy.deepcopy(getattr(self, '_motion_state', None))
            received_at = getattr(self, '_motion_state_received_at', None)
        if not isinstance(motion_state, dict) or received_at is None:
            return set()
        if time.time() - float(received_at) > 3.0:
            return set()
        return motor_ref_rules.present_motor_refs(
            motion_state.get('motors') or []
        )

    def _note_missing_motors(self, result: Dict[str, Any]) -> None:
        """모터가 없는 매핑 줄에 표시를 남긴다 · 끄지는 않는다 · §6-141

        모터축을 지우면 그 모터를 가리키던 줄이 남는다 · 재생은 그 축을
        건너뛰는데(§6-139) 화면은 `ok` 라고 해서 둘이 달랐다.

        줄을 **끄지 않는다** · 자동으로 끄면 모르는 사이 설정이 바뀌고, 모터를
        다시 달았을 때 손으로 되켜야 한다 · 말만 하면 다시 달렸을 때 저절로
        조용해진다.

        모터 상태를 아직 못 받았으면 아무 말도 하지 않는다 · 프로그램이 막
        떴을 때 「모터가 없습니다」가 전부 뜨면 없는 문제를 만든다.
        """
        validation = result.get('validation')
        mapping = result.get('mapping')
        if not isinstance(validation, dict) or not isinstance(mapping, dict):
            return
        present = self._present_motor_refs()
        if not present:
            return
        rows = validation.get('rows')
        if not isinstance(rows, dict):
            return
        message = '해당 모터는 모터 설정에 없습니다. 재생 시 해당 모터는 제외합니다'
        warnings = validation.setdefault('warnings', [])
        for row in mapping.get('mappings') or []:
            if not isinstance(row, dict) or row.get('enabled') is False:
                continue
            motor_ref = str(row.get('motor_ref') or '').strip().lower()
            if not motor_ref or motor_ref in present:
                continue
            motion_id = str(row.get('motion_id') or '').strip()
            entry = rows.get(motion_id)
            if not isinstance(entry, dict):
                continue
            entry['messages'] = [*(entry.get('messages') or []), message]
            if entry.get('status') != 'error':
                entry['status'] = 'warning'
            warnings.append(f'{motion_id}: {message}')

    def load_motion_mapping(self, file_id: Any) -> Dict[str, Any]:
        result = self._request_motion_mapping('load', {'file_id': file_id})
        if result.get('success') is False:
            return result
        self._note_missing_motors(result)

        return result

    def save_registered_motion_file(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """재생 등록 파일만 바꾼다 · §6-160

        `save_motion_mapping` 과 갈라놓는다 · 저것은 조인트 매핑 **전체**를
        보내는 길이라, 모션 실행 화면에서 파일만 갈아 끼우려 해도 설정 개정
        검사에 걸려 「조인트 매핑 저장 충돌」 창이 떴다 · 편집한 적도 없는
        설정을 되돌릴지 묻는 창이었다.

        모션이 도는 중인지는 여전히 본다 · 도는 중에 재생 파일이 바뀌면
        다음 회차가 무엇을 돌지 알 수 없다.
        """
        blocker = self._project.change_blocker()
        if blocker:
            return {'success': False, 'message': blocker, 'files': []}
        result = self._request_motion_mapping('save_motion_file', payload)
        if result.get('success') is False:
            return result
        file_id = str(payload.get('file_id') or '').strip()
        if file_id and getattr(self, 'project_repository', None) is not None:
            project_id = self.project_repository.selected_project_id()
            result = self._project.sync_file(
                result,
                'motion_axis_matching',
                self.project_repository.export_path(
                    project_id, 'motion_axis_matching', file_id
                ),
            )
            execution_context = self._execution_context.reconcile()
            result['execution_context'] = execution_context
            result['runtime_applied'] = bool(execution_context.get('ready'))
        return result

    def save_motion_mapping(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        blocker = self._project.change_blocker()
        if blocker:
            return {'success': False, 'message': blocker, 'files': []}
        result = self._request_motion_mapping('save', payload)
        if result.get('success') is False:
            return result

        saved_file_id = motion_file_analysis.motion_mapping_file_id(result)
        if saved_file_id and getattr(self, 'project_repository', None) is not None:
            project_id = self.project_repository.selected_project_id()
            result = self._project.sync_file(
                result,
                'motion_axis_matching',
                self.project_repository.export_path(
                    project_id, 'motion_axis_matching', saved_file_id
                ),
            )
            # 조인트 매핑 범위 = 모터 운전 한계의 원본 · 모터 설정 파일을 맞춘다
            # (드라이브 반영은 「장비에 적용 · 모터 재시작」) · 2026-10-02
            limits = self._motor_config.sync_limits_from_mapping()
            result['motor_limits'] = limits
            # 클리어 뒤 기준점을 다시 지정했으면 그 축 표시를 끈다 · 수정 목록 140 ③
            result['multiturn_clear_released'] = self._release_multiturn_clear(result)
            # The active mapping file is one immutable part of the project
            # execution context. Reconcile the complete context after the
            # repository has confirmed the saved file and active-file selection.
            execution_context = self._execution_context.reconcile()
            result['execution_context'] = execution_context
            result['runtime_applied'] = bool(execution_context.get('ready'))
            if result['runtime_applied']:
                result['message'] = (
                    '조인트 매핑을 저장하고 재생에 반영했습니다'
                )
            else:
                runtime_message = str(
                    execution_context.get('message')
                    or '재생 반영 대기'
                )
                result['runtime_apply_warning'] = runtime_message
                result['message'] = (
                    '조인트 매핑은 저장됐지만 아직 재생에 반영되지 않았습니다: '
                    f'{runtime_message}'
                )
            if limits.get('changed'):
                axes = ', '.join(str(item.get('controller_index')) for item in limits['changed'])
                result['message'] += (
                    f'. {axes}번 모터의 운전 한계를 변경했습니다. 드라이브에 반영하려면 '
                    '「모터 설정」에서 「저장 후 장비에 적용」을 누르세요'
                )
            elif limits.get('success') is False:
                result['message'] += f" · {limits.get('message')}"
        return result

    def validate_motion_mapping(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request_motion_mapping('validate', payload)

    def _request_motion_mapping(
        self,
        command: str,
        payload: Dict[str, Any],
        timeout_sec: float = 2.0,
    ) -> Dict[str, Any]:
        request_id = self.new_project_request_id('mapping')
        project_generation = self.current_project_generation()
        msg = String()
        request_payload = dict(payload) if isinstance(payload, dict) else {}
        request_payload['project_id'] = self.project_repository.selected_project_id()
        request_payload['project_generation'] = project_generation
        msg.data = json.dumps({
            'request_id': request_id,
            'project_generation': project_generation,
            'command': command,
            'payload': request_payload,
        }, ensure_ascii=False)
        self._motion_mapping_request_publisher.publish(msg)
        result = self._wait_for_motion_mapping_result(request_id, timeout_sec=timeout_sec)
        if result is None:
            return {
                'success': False,
                'message': 'motion_mapping_manager response timeout',
                'files': [],
                'mapping': None,
                'content': '',
            }
        result.pop('_received_at', None)
        return result

    def motion_run_status(self) -> Dict[str, Any]:
        result = self._request_motion_run('status', {}, timeout_sec=1.0)
        if result.get('success') is False and result.get('message') == 'motion_run_manager response timeout':
            with self._motion_run_lock:
                status = dict(self._motion_run_status) if self._motion_run_status else {}
            if status:
                result = {
                    'success': True,
                    'message': 'motion run status from cache',
                    'status': status,
                }
        end = getattr(self, 'schedule_end', None)
        if end is not None and isinstance(result, dict):
            result = {**result, 'schedule_end': end.status()}
        return result

    def minas_drive_maintenance(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """MINAS 드라이브 정비 · `POST /api/motor-config/drive-maintenance` · 수정 목록 15 + 34-3"""
        result = self.drive_maintenance.run(payload if isinstance(payload, dict) else {})
        return {**result, **self.snapshot()}

    def minas_drive_gains(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """MINAS 게인 쓰기 · `POST /api/motor-config/drive-gains` · 수정 목록 108 (다)"""
        result = self.drive_maintenance.write_gains(payload if isinstance(payload, dict) else {})
        return {**result, **self.snapshot()}

    def minas_eeprom_save_all(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """모든 MINAS 축 EEPROM 저장 · 재시작 한 번 · `POST /api/motor-config/eeprom-save-all` · 108 (다)"""
        result = self.drive_maintenance.save_eeprom_all(payload if isinstance(payload, dict) else {})
        return {**result, **self.snapshot()}

    def _registry_motor_for_axis(self, axis: int) -> Optional[Dict[str, Any]]:
        registry = self._motor_config.load().get('registry') or {}
        for entry in registry.get('motors') or []:
            if isinstance(entry, dict) and entry.get('axis') is not None and int(entry['axis']) == int(axis):
                return entry
        return None

    def _current_motor_for_axis(self, axis: int) -> Optional[Dict[str, Any]]:
        state = self.motion_state()
        for motor in (state or {}).get('motors') or []:
            if isinstance(motor, dict) and motor.get('controller_index') is not None:
                if int(motor['controller_index']) == int(axis):
                    return motor
        return None

    def _wait_maintenance_recovery(self, service: str, axes: List[int]) -> Dict[str, Any]:
        """드라이브 정비 뒤 · 모터가 온라인으로 돌아오고 서보가 다 켜질 때까지 · 수정 목록 109 메모"""
        recovery = self._motor_runtime.wait_for_runtime_recovery(axes, timeout_sec=12.0, motor_service=service)
        if recovery.get('recovered'):
            recovery.update(self._motor_runtime.wait_for_servo_on(axes, timeout_sec=8.0))
        return recovery

    def _detected_axes(self) -> List[int]:
        state = self.motion_state()
        return sorted(
            int(motor['controller_index'])
            for motor in (state or {}).get('motors') or []
            if isinstance(motor, dict) and motor.get('controller_index') is not None
            and str(motor.get('state') or '') == 'detected'
        )

    def _visible_ethercat_slaves(self) -> Optional[List[Dict[str, Any]]]:
        """지금 보이는 슬레이브 · 하나도 없으면 [] (전원이 꺼진 것) · 목록을 못 읽으면 None(모름)"""
        try:
            return self.ethercat_alias_manager.read_slaves()
        except EthercatAliasError as exc:
            return [] if '찾지 못했습니다' in str(exc) else None

    def _record_absolute_setup(self, entry: Dict[str, Any]) -> None:
        targets = ', '.join(str(item.get('label')) for item in entry.get('targets') or [])
        self._motor_event_log.append(
            category='system',
            event_type=str(entry.get('event_type') or 'minas_absolute_setup'),
            target=f'MINAS 드라이브 · {targets}',
            content=str(entry.get('message') or ''),
            details=entry,
        )

    def absolute_setup_preview(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.absolute_setup.preview(payload if isinstance(payload, dict) else {})

    def absolute_setup_start(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.absolute_setup.start(payload if isinstance(payload, dict) else {})

    def _record_drive_maintenance(self, entry: Dict[str, Any]) -> None:
        self._motor_event_log.append(
            category='system',
            event_type=str(entry.get('event_type') or 'minas_maintenance'),
            target=f'{entry.get("axis")}번 모터 · Master {entry.get("master_index")} · Slave {entry.get("slave_position")}',
            content=str(entry.get('message') or ''),
            details=entry,
        )

    def schedule_end_start_blocker(self, payload: Dict[str, Any], *, wait: bool = True) -> str:
        """스케줄 끝에 끈 서보를 켠다 · 주차 중이면 막는다 · 수정 목록 36

        스케줄 시간표의 첫 회차 준비(`group_prepare` · 실행 번호 `tt-s…` · 복귀 회차 없음) = 운영시간 시작 ·
        꺼진 서보를 모두 켠다(사람이 끈 것 포함 · 긴급 정지 · 알람 제외) · 사용자 2026-11-11 · 수정 목록 193 ·
        `wait=False` 면 그 켜기를 기다리지 않고 켜는 중이면 `schedule_end.WAKING_MESSAGE` · 수정 목록 217
        """
        end = getattr(self, 'schedule_end', None)
        if end is None or str(payload.get('request_source') or '') == 'schedule_end':
            return ''
        wake_all = (
            str(payload.get('execution_id') or '').startswith('tt-s')
            and not int(payload.get('join_cycle_number') or 0)
        )
        return end.start_blocker(wake_all=True, wait=wait) if wake_all else end.start_blocker()

    def motion_run_check(self, payload: Dict[str, Any], timeout_sec: float = 3.0) -> Dict[str, Any]:
        """실행 준비 검사 · `timeout_sec` · 그룹 참가 준비는 남은 준비 예산을 넘긴다 · 수정 목록 164"""
        # 검사·그룹 참가 준비(`local_motion_readiness`)도 앱솔루트 확인 뒤에만 · 수정 목록 62
        absolute = self.minas_absolute_blocker()
        if absolute:
            return {'success': False, 'message': f'실행 준비 검사 실패: {absolute}'}
        cleared = self.multiturn_clear_blocker()
        if cleared:
            return {'success': False, 'message': f'실행 준비 검사 실패: {cleared}'}
        return self._request_motion_run('check', payload, timeout_sec=max(float(timeout_sec), 0.5))

    # -- 다회전 클리어 뒤 기준점 보호 · 수정 목록 140 ③ ------------------------------------ #

    def _multiturn_clear_path(self) -> Path:
        return multiturn_clear.marker_path(getattr(self, 'workspace_root', None) or Path.cwd())

    def multiturn_clear_state(self) -> Dict[str, Any]:
        """PC 단위 표시 · 1초에 한 번만 읽는다(상태 · 하트비트가 자주 부름) · 우리가 쓰면 바로 다시 읽는다"""
        now = time.monotonic()
        cached = getattr(self, '_multiturn_clear_cache', None)
        if cached is not None and now - cached[0] < 1.0:
            return cached[1]
        state = multiturn_clear.load(self._multiturn_clear_path())
        self._multiturn_clear_cache = (now, state)
        return state

    def _active_mapping_rows(self) -> List[Dict[str, Any]]:
        """지금 적용된 조인트 매핑 줄 · 실행 컨텍스트마다 한 번 읽음 · 못 읽으면 빈 목록(표시의 pending 은 그대로 막음)"""
        try:
            execution_context = self._execution_context.status(validate_files=False)
            project_id = self.project_repository.selected_project_id()
            return self._monitoring_mapping_rows_for_context(execution_context, project_id)
        except Exception:  # noqa: BLE001
            return []

    def multiturn_clear_blocker(self) -> str:
        """재생 · 초기 위치 이동 · 스케줄 · 그룹 참가를 막을 이유 · 수동 조그는 막지 않는다 · 판정은 `multiturn_clear`"""
        state = self.multiturn_clear_state()
        if not state.get('axes'):
            return ''
        return multiturn_clear.block_reason(state, self._active_mapping_rows())

    def multiturn_clear_status(self) -> Dict[str, Any]:
        """웹 상태 · 「확인할 일」 · 기준점 지정 화면의 「기준점 재지정 필요」"""
        state = self.multiturn_clear_state()
        if not state.get('axes'):
            return {'blocked_axes': [], 'pending_axes': [], 'stale_axes': [], 'message': '', 'prompt': ''}
        summary = multiturn_clear.summary(state, self._active_mapping_rows())
        summary['prompt'] = reference_prompt(summary['blocked_axes']) if summary['blocked_axes'] else ''
        summary['not_aligned_label'] = multiturn_clear.NOT_ALIGNED_LABEL
        return summary

    def _record_multiturn_clear(self, drives: List[Dict[str, Any]]) -> None:
        """클리어 명령 직전 · PC 단위 표시 + 모터 기록 · 못 쓰면 클리어를 하지 않는다(올린다)"""
        axes = multiturn_clear.record_clear(self._multiturn_clear_path(), drives)
        self._multiturn_clear_cache = None
        if axes:
            self._motor_event_log.append(
                category='system',
                event_type='minas_multiturn_clear_marked',
                target=' · '.join(f'{axis}번 모터' for axis in axes),
                content=f'{multiturn_clear.message_for(axes)}. 기준점 재지정 및 저장 전까지 재생·초기 위치 이동·스케줄·그룹 참여 차단',
                details={'drives': [dict(drive) for drive in drives]},
            )

    def _release_multiturn_clear(self, result: Dict[str, Any]) -> List[int]:
        """조인트 매핑 저장 결과 · 클리어 뒤 기준점을 지정한 축의 표시를 끈다 · 이 프로젝트 줄은 같은 시각 칸으로 풀림"""
        mapping = result.get('mapping') if isinstance(result.get('mapping'), dict) else {}
        try:
            released = multiturn_clear.mark_reference_saved(self._multiturn_clear_path(), mapping.get('mappings') or [])
        except OSError as exc:
            self.get_logger().warn(f'다회전 클리어 표시 갱신 실패: {exc}')
            return []
        self._multiturn_clear_cache = None
        if released:
            self._motor_event_log.append(
                category='system',
                event_type='minas_multiturn_clear_reference_set',
                target=' · '.join(f'{axis}번 모터' for axis in released),
                content='다회전 클리어 후 기준점 재지정을 완료했습니다. 해당 축 차단을 해제합니다(다른 프로젝트는 각 프로젝트에서 재지정 전까지 차단 유지)',
                details={'axes': released},
            )
        return released

    def minas_absolute_blocker(self) -> str:
        """연결된 MINAS 드라이브 앱솔루트 미확인이면 그 이유 · 상태를 못 받았으면 빈 문자열
        (상태 없음은 다른 검사가 막는다) · 판정은 `motion_common.minas_absolute` · 수정 목록 62"""
        lock = getattr(self, '_lock', None)
        if lock is None:
            motion_state = getattr(self, '_motion_state', None)
        else:
            with lock:
                motion_state = getattr(self, '_motion_state', None)
        if not isinstance(motion_state, dict):
            return ''
        return minas_absolute.block_reason(motion_state.get('minas_absolute'))

    def manual_range_blocker(self, axis: Any = None) -> str:
        """수동 조작(조그·다이얼·절대 이동·범위 복구·페이더)을 막을 이유 · 조인트 범위 확인 전 · 수정 목록 97"""
        return self._manual_range_gate_instance().block_reason(axis)

    def manual_range_axis_blocker(self, axis: Any) -> str:
        """페이더 목표 하나 · 마지막 전체 판정 + 축 연결만 (초당 수십 번 불린다) · 수정 목록 97"""
        return self._manual_range_gate_instance().cached_axis_reason(axis)

    def manual_speed_limits(self, axis: Any) -> Dict[str, float]:
        """수동 조작 상한 · 모터 rad/s · rad/s² · 매핑 이득으로 · 수정 목록 126"""
        return self._manual_range_gate_instance().speed_limits(axis)

    def xtouch_speed_limits(self, axis: Any) -> Tuple[Dict[str, float], str]:
        """X-Touch 상한 · 조인트 매핑 최대 속도·가속도 · 비면 (빈 dict, 이유) · 수정 목록 156"""
        return self._manual_range_gate_instance().xtouch_limits(axis)

    def _manual_range_gate_instance(self) -> ManualRangeGate:
        gate = getattr(self, '_manual_range_gate', None)
        if gate is None:
            gate = ManualRangeGate(self)
            self._manual_range_gate = gate
        return gate

    def coordination_execution_blocker(self) -> str:
        service = getattr(self, '_coordination_web_bridge', None)
        return service.local_execution_blocker() if service is not None else ''

    def solo_start_group_blocker(self) -> str:
        """사람이 누른 단독 재생 · 초기 위치 이동 · 시간표 재생 중이어도 이 PC 가 수동 모드면 막지 않는다 · 수정 목록 194"""
        service = getattr(self, '_coordination_web_bridge', None)
        if service is None:
            return ''
        try:
            manual = run_mode_gate.current_run_mode(self) == 'manual'
        except Exception:  # noqa: BLE001 · 모드를 못 읽으면 예전처럼 막는다
            manual = False
        return service.local_execution_blocker(timetable_ok=manual)

    @staticmethod
    def _with_motion_segment(payload: Dict[str, Any]) -> Dict[str, Any]:
        """구간 재생 칸 정리 · 화면 `segment` → `segment_start_sec` · `segment_end_sec` · 2026-10-16

        스케줄(`schedule_id`) · 자동 반복은 늘 통째로(0/0) · 틀린 값은 ValueError(받기 전에 거절).
        """
        allowed = not str(payload.get('schedule_id') or '').strip() and not payload.get('automation_run')
        return motion_segment.apply_to_payload(payload, allowed=allowed)

    def motion_run_initialize(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        off = run_mode_gate.motion_command_block_reason(self)
        if off:
            return {'success': False, 'message': f'초기 위치 이동 불가: {off}'}
        human = run_mode_gate.human_start_block_reason(self, payload)
        if human:
            return {'success': False, 'message': f'초기 위치 이동 불가: {human}'}
        if str(payload.get('request_source') or '') != 'network_control':
            conflict = self.solo_start_group_blocker()
            if conflict:
                return {'success': False, 'message': f'초기 위치 이동 불가: {conflict}'}
        blocker = self.multiturn_clear_blocker() or self.motor_runtime_control_blocker()
        if blocker:
            return {'success': False, 'message': f'초기 위치 이동 불가: {blocker}'}
        parked = self.schedule_end_start_blocker(payload)
        if parked:
            return {'success': False, 'message': f'초기 위치 이동 불가: {parked}'}
        # 구간 재생이면 구간 시작 자세로 · 2026-10-16
        try:
            payload = self._with_motion_segment(dict(payload or {}))
        except ValueError as exc:
            return {'success': False, 'message': f'초기 위치 이동 불가: {exc}'}
        return self._request_motion_run('initialize', payload, timeout_sec=2.0)

    def schedule_start_blocked_by_manual_mode(self, payload: Dict[str, Any]) -> str:
        """스케줄이 보낸 시작인가 · 그렇다면 정말 스케줄 모드인가 · §6-270

        스케줄 노드는 운전 모드를 **0.5초짜리 조회**로 받는다 · 못 받으면
        「스케줄」로 친다(`DEFAULT_RUN_MODE`) · 그래서 브릿지가 잠깐 막히면
        사람이 걸어 둔 「수동」이 무시된다.

        실측으로 17:58:17 에 브릿지가 626ms 막혔고, 같은 초에 스케줄이 수동
        모드인데도 모터를 돌렸다 · 저장 파일은 그때도 `manual` 이었다.

        그래서 **받는 쪽에서 한 번 더 본다** · 여기서는 조회가 아니라
        **저장 파일**을 읽으므로 브릿지가 막혀도 흔들리지 않는다 · 사람이 손으로
        누른 시작(`schedule_id` 가 없다)은 그대로 통과시킨다.
        """
        if not str(payload.get('schedule_id') or '').strip():
            return ''
        try:
            from motion_common.schedule_store import (
                SCHEDULE_MODE, ScheduleStore,
            )
            project_id = self.project_repository.selected_project_id()
            if not project_id:
                return '현재 프로젝트가 없습니다'
            store = ScheduleStore(
                projects_dir=str(self.workspace_root / 'motion_projects'),
                current_project_id=project_id,
            )
            if store.mode != SCHEDULE_MODE:
                label = '오프' if store.mode == 'off' else '수동'
                return f'운전 모드가 「{label}」입니다. 스케줄을 시작하지 않습니다'
        except (OSError, ValueError) as exc:
            self.get_logger().warn(f'스케줄 시작 확인 실패: {exc}')
        return ''

    def motion_run_start(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        payload = dict(payload or {})
        # 옛 화면이 보내던 「같이 보기」 칸 · 서버는 더 이상 뷰어 창을 띄우지 않는다(7) ·
        # 보기는 브라우저 몫 · 값은 버린다
        payload.pop('with_mujoco', None)
        payload.pop('mujoco_fps', None)
        off = run_mode_gate.motion_command_block_reason(self)
        if off:
            return {'success': False, 'message': f'모션 실행 불가: {off}'}
        human = run_mode_gate.human_start_block_reason(self, payload)
        if human:
            return {'success': False, 'message': f'모션 실행 불가: {human}'}
        manual = self.schedule_start_blocked_by_manual_mode(payload)
        if manual:
            self.get_logger().warn(f'스케줄 시작 거절 · {manual}')
            return {'success': False, 'message': f'모션 실행 불가: {manual}'}
        if str(payload.get('request_source') or '') != 'network_control':
            conflict = self.solo_start_group_blocker()
            if conflict:
                return {'success': False, 'message': f'모션 실행 불가: {conflict}'}
        blocker = self.multiturn_clear_blocker() or self.motor_runtime_control_blocker()
        if blocker:
            return {'success': False, 'message': f'모션 실행 불가: {blocker}'}
        parked = self.schedule_end_start_blocker(payload)
        if parked:
            return {'success': False, 'message': f'모션 실행 불가: {parked}'}
        # 구간 재생 · 틀린 값은 런타임에 가기 전에 거절 · 2026-10-16
        try:
            payload = self._with_motion_segment(payload)
        except ValueError as exc:
            return {'success': False, 'message': f'모션 실행 불가: {exc}'}
        # 스케줄러처럼 화면 없는 호출자는 무엇을 재생할지 모른다 ·
        # 프로젝트가 정해 둔 활성 파일로 채운다 · §6-68
        filled = self._with_active_project_files(payload)
        return self._request_motion_run('start', filled, timeout_sec=2.0)

    def _with_active_project_files(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """빠진 모션·매핑 파일을 현재 프로젝트의 활성 파일로 채운다.

        화면은 무엇을 재생할지 알고 보내지만, 스케줄러 같은 화면 없는 호출자는
        모른다. 프로젝트가 이미 "재생 등록" 으로 정해 둔 값을 서버가 채운다 · §6-68
        """
        with self._lock:
            project_id = self.project_repository.selected_project_id()
            context = self.project_repository.execution_context(project_id) if project_id else {}
            files = context.get('files') if isinstance(context.get('files'), dict) else {}
            motions = files.get('motions') if isinstance(files.get('motions'), dict) else {}
            mapping = files.get('motion_axis_matching') if isinstance(files.get('motion_axis_matching'), dict) else {}
            active_motion = str(motions.get('name') or '').strip()
            active_mapping = str(mapping.get('name') or '').strip()
            # 재생 등록(매핑 파일의 `motion_file_id` = 재생 목록 1번)이 먼저다 ·
            # 목록은 늘 1번부터 시작한다 · 수정 목록 35
            registered = self._registered_motion_file(project_id, active_mapping)
            if registered:
                active_motion = registered

        filled = dict(payload if payload is not None else {})
        if not str(filled.get('motion_file_id') or '').strip():
            filled['motion_file_id'] = active_motion
        if not str(filled.get('mapping_file_id') or '').strip():
            filled['mapping_file_id'] = active_mapping
        return filled

    def _registered_motion_file(self, project_id: str, mapping_id: str) -> str:
        export_path = getattr(self.project_repository, 'export_path', None)
        if not project_id or not mapping_id or export_path is None:
            return ''
        try:
            path = export_path(
                project_id, 'motion_axis_matching', mapping_id,
            )
            root = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
        except (OSError, ValueError, yaml.YAMLError):
            return ''
        return str(root.get('motion_file_id') or '').strip() if isinstance(root, dict) else ''

    def motion_automation_configure(
        self, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        return self._request_motion_run(
            'automation_configure',
            self._with_active_project_files(payload),
            timeout_sec=2.0,
        )

    def delete_motion_file(self, file_id: str) -> Dict[str, Any]:
        """애니메이션 삭제 · 재생 등록된 파일은 거부 · `DELETE /api/motion-files/{id}`

        라우트와 화면(「삭제」)은 있는데 메서드가 없어 500 이 났다 · 수정 목록
        10-7 (2026-10-03) · 등록 여부는 **현재 프로젝트의 매핑 파일**만 본다 ·
        다른 프로젝트의 등록은 이 프로젝트 파일 삭제를 막지 않는다 (프로젝트 격리).
        """
        repository = self.project_repository
        project_id = repository.selected_project_id()
        if not project_id:
            return {'success': False, 'message': NO_PROJECT_SELECTED}
        name = str(file_id or '').strip()
        if not name:
            return {'success': False, 'message': '삭제할 애니메이션을 선택하세요'}
        registered = self._mapping_files_registering(project_id, name)
        if registered:
            return {
                'success': False,
                'deletion_blocked': 'registered_motion_file',
                'registered_mapping_files': registered,
                'message': (
                    f'재생 등록된 애니메이션입니다: {name}. '
                    f'재생 등록을 해제한 뒤 삭제하세요 (등록 파일: {", ".join(registered)})'
                ),
            }
        self.ensure_project_mutation_allowed(project_id)
        result = repository.delete_file(project_id, 'motions', name)
        payload = dict(result) if isinstance(result, dict) else {}
        payload.setdefault('success', True)
        payload.setdefault('message', f'애니메이션 삭제 완료: {name}')
        return payload

    def _mapping_files_registering(self, project_id: str, motion_file_id: str) -> List[str]:
        """이 프로젝트의 조인트 매핑 파일 중 그 애니메이션을 재생 등록(목록 포함)한 것."""
        repository = self.project_repository
        try:
            tree = repository.get_project(project_id).get('tree') or []
        except (OSError, ValueError, KeyError):
            return []
        names: List[str] = []
        for folder in tree:
            if not isinstance(folder, dict) or folder.get('category') != 'motion_axis_matching':
                continue
            for item in folder.get('children') or []:
                file_name = str((item or {}).get('name') or '')
                if not file_name:
                    continue
                try:
                    content = repository.read_file(project_id, 'motion_axis_matching', file_name)
                    mapping = yaml.safe_load(str(content.get('content') or '')) or {}
                except (OSError, ValueError, yaml.YAMLError):
                    continue
                if not isinstance(mapping, dict):
                    continue
                # 재생 목록 안에 있어도 등록이다 · 지우면 그 차례에서 재생이 멈춘다 · 수정 목록 35
                listed = mapping.get('motion_playlist')
                listed = [str(item or '') for item in listed] if isinstance(listed, list) else []
                if (
                    str(mapping.get('motion_file_id') or '') == motion_file_id
                    or motion_file_id in listed
                ):
                    names.append(file_name)
        return sorted(names)

    # ------------------------------------------------------------------ #
    # 웹 3D 표시 · 장면·프레임을 브라우저가 그린다 · 7-a
    # ------------------------------------------------------------------ #

    def preview_scene_state(self) -> Dict[str, Any]:
        return sim_scene.scene_state(self.workspace_root)

    def preview_scene_export(self) -> Dict[str, Any]:
        return sim_scene.launch_scene_export(self.workspace_root)

    def preview_scene_path(self) -> Optional[Path]:
        """준비된 장면 JSON 파일 · 없으면 None (라우트가 파일로 흘려보낸다)."""
        path = sim_scene.scene_path(self.workspace_root)
        return path if path is not None and path.is_file() else None

    def preview_blender_scene_path(self) -> Optional[Path]:
        """팩의 Blender 뷰 장면(scene.glb) · 없으면 None · 수정 목록 50"""
        return sim_scene.blender_scene_path(self.workspace_root)

    def motion_joint_values(self, file_id: str) -> Dict[str, Any]:
        """애니메이션 json 의 조인트 값(rad · 고른 시각표) · 웹 3D 「Blender 뷰」 가 노드를 돌린다 · 수정 목록 98"""
        project_id = self.project_repository.selected_project_id()
        if not project_id:
            return {'success': False, 'message': NO_PROJECT_SELECTED}
        motion_path = self.project_repository.export_path(project_id, 'motions', file_id)
        return motion_joint_values.joint_values_payload(motion_path)

    def preview_motion_frames(self, file_id: str) -> Dict[str, Any]:
        """선택한 애니메이션의 MuJoCo 계산 결과(t · qpos) · 브라우저 재생용."""
        project_id = self.project_repository.selected_project_id()
        if not project_id:
            return {'success': False, 'message': NO_PROJECT_SELECTED}
        motion_path = self.project_repository.export_path(project_id, 'motions', file_id)
        return sim_scene.frames_payload(self.workspace_root, motion_path)

    def precompute_motion_file(self, file_id: str) -> Dict[str, Any]:
        """MuJoCo 계산 시작 · 업로드 직후 화면이 자동으로 부른다 · P7"""
        project_id = self.project_repository.selected_project_id()
        if not project_id:
            return {'success': False, 'message': NO_PROJECT_SELECTED}
        motion_path = self.project_repository.export_path(
            project_id, 'motions', file_id,
        )
        # 재생 · 그룹 재생 중이면 미룬다 · 끝나면 `_precompute_deferred_tick` 이 시작 · 수정 목록 170
        return animation_preview.launch_precompute(
            self.workspace_root, motion_path, busy=self._precompute_busy_reason(),
        )

    def _precompute_busy_reason(self) -> str:
        """MuJoCo 계산을 지금 시작하면 안 되는 이유 · 이 PC 재생 중 · 그룹 재생 중 · 수정 목록 170"""
        if blocker_from_run_status(self._cached_motion_run_status()):
            return '재생 중'
        coordination = getattr(self, 'coordination', None)
        try:
            if coordination is not None and coordination.local_execution_blocker():
                return '그룹 재생 중'
        except Exception:  # noqa: BLE001 · 연동 노드를 못 보면 재생 상태만 본다
            pass
        return ''

    def _precompute_deferred_tick(self) -> None:
        """미룬 MuJoCo 계산 · 재생이 끝났으면 하나 시작 · 실행기를 막지 않게 스레드에서"""
        if not animation_preview.deferred_count():
            return
        worker = getattr(self, '_precompute_deferred_worker', None)
        if worker is not None and worker.is_alive():
            return

        def work() -> None:
            try:
                started = animation_preview.start_deferred(self._precompute_busy_reason)
                if started:
                    self.get_logger().info(f'미룬 MuJoCo 계산 시작: {started.get("message", "")}')
            except Exception as exc:  # noqa: BLE001
                self.get_logger().warning(f'미룬 MuJoCo 계산 시작 실패: {exc}')

        self._precompute_deferred_worker = threading.Thread(
            target=work, name='precompute-deferred', daemon=True,
        )
        self._precompute_deferred_worker.start()

    def set_motion_run_live_override(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """재생 라이브 오버라이드(조인트 뮤트·좁힌 리밋) · 움직임 명령이
        아니라 **줄이는** 조작이라 오프 모드에서도 막지 않는다 · P7"""
        return self._request_motion_run(
            'set_live_override', dict(payload or {}), timeout_sec=2.0,
        )

    def motion_run_stop(self, cause: str = '') -> Dict[str, Any]:
        """`cause` · 정지 이유 한 줄 · 재생 관리자가 상태에 싣고 로그 「재생 정지 · …」 가 쓴다 · H2"""
        cause = stop_fence.cause_text(cause)
        return self._request_motion_run('stop', {'cause': cause} if cause else {}, timeout_sec=2.0)

    def motion_run_stop_after_cycle(self, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """현재 회차 후 정지 · 스케줄 끝이면 그 뒤에 기준점 주차 → 서보 OFF · 수정 목록 36

        `reason='schedule_end'` 는 스케줄(또는 그룹 마스터의 스케줄)이 보낸다 ·
        사람이 누른 「현재 회차 후 정지」 는 옛 그대로 멈추기만 한다.
        """
        payload = payload if isinstance(payload, dict) else {}
        end = getattr(self, 'schedule_end', None)
        if end is not None and end.active():
            # 1분마다 오는 스케줄 점검이 주차 중인 초기 위치 이동을 끊지 않게
            return {'success': True, 'message': end.status().get('message') or '스케줄 끝 동작 중'}
        # 이유를 런타임까지 넘긴다 · 구간 끝 그룹 정지가 「그룹 실행 취소」 대신 「구간 끝 · 회차 후 정지」 로 끝나게 · 수정 목록 141
        reason = str(payload.get('reason') or '')
        request: Dict[str, Any] = {'reason': reason} if reason else {}
        if payload.get('group_wide') is True:
            # 연동 노드가 보낸 그룹 전체 회차 후 정지 · 회차 맞춤은 장벽에서 풀기를 기다린다 · 수정 목록 154
            request['group_wide'] = True
        # 정지 이유 · 로그 「재생 정지 · 운영 종료」 · H2
        request['cause'] = stop_fence.cause_text(payload.get('cause')) or (
            '운영 종료' if reason == 'schedule_end'
            else '그룹 회차 후 정지' if payload.get('group_wide') is True
            else '「이번 회차 후 정지」 버튼'
        )
        result = self._request_motion_run('stop_after_cycle', request, timeout_sec=2.0)
        if reason == 'schedule_end' and end is not None:
            # 이미 멈춰 있어서 정지가 거절돼도 주차는 한다
            status = end.begin()
            result = {**result, 'schedule_end': status}
            if result.get('success') is False and status.get('state') != 'failed':
                # 멈춰 있던 로봇 · 「반복 실행 중일 때만」 거절은 실패가 아니다 · 스케줄 화면에 빨강으로 남지 않게 · 사용자 2026-10-13
                result = {**result, 'success': True, 'message': status.get('message') or '운영 종료 동작',
                          'stop_message': result.get('message') or ''}
        return result

    def group_prepare_gate(self) -> str:
        """그룹 실행 준비 관문 · 오프 모드 · 모터 문제 · 막혔으면 사유 · 수정 목록 209 · 207

        `group_prepare`(이 웹 길)와 준비 검사(`local-readiness`)가 같이 본다 · 연동 노드는 준비가 끝난 뒤
        그룹 초기 위치 예약을 재생 관리자에 바로 보낸다 · 그래서 같은 관문을 준비 때 미리 본다.
        """
        # 오프 모드 · 원격 그룹 시작도 이 PC 에서는 받지 않는다 (준비 거절 →
        # 코디네이터가 이 PC 를 뺀다) · 정지·취소 명령은 계속 받는다
        off = run_mode_gate.motion_command_block_reason(self)
        if off:
            return f'그룹 실행 준비 불가: {off}'
        blocker = self.motor_runtime_control_blocker()
        if blocker:
            return f'그룹 실행 준비 불가: {blocker}'
        return ''

    def motion_group_prepare(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        blocked = self.group_prepare_gate()
        if blocked:
            return {'success': False, 'message': blocked}
        # 연동 노드가 HTTP 로 기다리는 길 · 운영시간 첫 회차의 서보 켜기는 기다리지 않고 「켜는 중」 으로 바로 답한다 ·
        # 연동 노드가 잠시 뒤 다시 묻는다 · 수정 목록 217
        parked = self.schedule_end_start_blocker(payload, wait=False)
        if parked == WAKING_MESSAGE:
            return {'success': False, 'pending': 'servo_wake', 'message': parked}
        if parked:
            return {'success': False, 'message': f'그룹 실행 준비 불가: {parked}'}
        return self._request_motion_run('group_prepare', payload, timeout_sec=2.0)

    def motion_group_start_at(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request_motion_run('group_start_at', payload, timeout_sec=2.0)

    def motion_group_initialize_at(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request_motion_run('group_initialize_at', payload, timeout_sec=2.0)

    def motion_group_cycle_at(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """시간표 재생 회차 명령 · 초기 이동 → 시작을 재생 관리자가 제 시계로 · 수정 목록 206"""
        return self._request_motion_run('group_cycle_at', payload, timeout_sec=2.0)

    def motion_group_join_commit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """도는 그룹에 복귀 · 진행 PC 가 합류를 확정했다 · 수정 목록 30-3"""
        return self._request_motion_run('group_join_commit', payload, timeout_sec=2.0)

    def motion_group_cancel(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request_motion_run('group_cancel', payload, timeout_sec=2.0)

    def _request_motion_run(
        self,
        command: str,
        payload: Dict[str, Any],
        timeout_sec: float = 2.0,
    ) -> Dict[str, Any]:
        request_id = self.new_project_request_id('run')
        project_generation = self.current_project_generation()
        msg = String()
        request_payload = dict(payload) if isinstance(payload, dict) else {}
        request_payload['project_id'] = self.project_repository.selected_project_id()
        request_payload['project_generation'] = project_generation
        if command in {
            'check',
            'initialize',
            'start',
            'group_prepare',
            'group_start_at',
            'group_initialize_at',
            'group_cycle_at',
            'automation_configure',
            'automation_start',
            'automation_disable',
        }:
            request_payload['context_id'] = self._execution_context.context_id()
        msg.data = json.dumps({
            'request_id': request_id,
            'project_generation': project_generation,
            'command': command,
            'payload': request_payload,
        }, ensure_ascii=False)
        self._motion_run_request_publisher.publish(msg)
        result = self._wait_for_motion_run_result(request_id, timeout_sec=timeout_sec)
        if result is None:
            return {
                'success': False,
                'message': 'motion_run_manager response timeout',
                'status': {},
            }
        result.pop('_received_at', None)
        return result

    def request_safety_stop(self, emergency: bool, cause: str = '') -> Dict[str, Any]:
        request_id = self.publish_safety_stop(emergency, cause)
        result = self._manual.wait_for_jog_result(request_id, timeout_sec=2.0)
        if result is None:
            return {
                'success': False,
                'message': 'motion_supervisor safety stop response timed out',
                'request_id': request_id,
                **self.snapshot(),
            }
        return {
            'success': bool(result.get('success')),
            'message': str(result.get('message') or 'safety stop result unavailable'),
            'request_id': request_id,
            'supervisor_result': result,
            **self.snapshot(),
        }

    def publish_safety_stop(self, emergency: bool, cause: str = '') -> str:
        """Publish a priority safety command without waiting for acknowledgement.

        `cause` · 정지 이유 한 줄(「정지」 버튼 · 지진 · 프로그램 재시작) · 감독이 표지와 같이 safety 상태에 싣는다 ·
        로그 「재생 정지 · …」 · H2
        """
        request_id = self.new_project_request_id('safety-stop')
        payload = {
            'request_id': request_id,
            'project_generation': self.current_project_generation(),
            'command': 'safety_emergency_stop' if emergency else 'safety_motion_stop',
        }
        cause = stop_fence.cause_text(cause)
        if cause:
            payload['cause'] = cause
        self._safety_request_publisher.publish(
            String(data=json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
        )
        return request_id


def _safety_first_stop(bridge: MotionWebBridge, method, *args, cause: str = ''):
    """Hold final motor output before waiting for an upper-level source to stop.

    `cause` · 정지 이유 한 줄 · 감독 정지와 재생 정지 둘 다에 같은 글 · 어느 쪽이 먼저 닿아도 같다 · H2
    """
    if cause:
        safety_result = bridge.request_safety_stop(False, cause)
        source_result = method(*args, cause=cause)
    else:
        safety_result = bridge.request_safety_stop(False)
        source_result = method(*args)
    result = dict(source_result) if isinstance(source_result, dict) else {
        'success': False,
        'message': '정지 대상 노드의 응답 형식이 올바르지 않습니다',
    }
    result['safety_stop'] = safety_result
    failures = []
    if safety_result.get('success') is False:
        failures.append(
            f'최종 모터 출력 정지 확인 실패: '
            f'{safety_result.get("message") or "응답 없음"}'
        )
    if result.get('success') is False:
        failures.append(str(result.get('message') or '상위 동작 정지 확인 실패'))
    if failures:
        result['success'] = False
        result['message'] = ' · '.join(failures)
    return result


#: 이벤트 루프가 이만큼 늦으면 적어 둔다 · §6-153
#:
#: 연동 노드는 그룹 실행 중 로컬 상태를 한 번에 300ms 안에 받아야 하고, 1.5초 못 받으면
#: **전체를 정지시킨다**(0.5초였다 · 수정 목록 172) · 그 길이 이 루프다 · 루프가 100ms
#: 막혔다면 시도 한 번의 3분의 1을 까먹은 것이니 남길 값어치가 있다.
EVENT_LOOP_LAG_WARN_SEC = 0.10

#: 얼마나 자주 재는가 · 재는 일 자체는 거의 공짜다(잠들었다 깨어날 뿐)
EVENT_LOOP_LAG_PROBE_SEC = 0.10


async def _watch_event_loop_lag(bridge) -> None:
    """루프가 막힌 시간을 잰다 · §6-153

    0.1초 자고 일어나 **실제로 얼마나 지났는지** 본다 · 0.15초가 지났다면
    루프가 0.05초 막혀 있었다는 뜻이다 · 다른 방법으로는 알 수 없다.

    왜 필요한가 · 그룹이 멈춘 뒤 남는 것은 「응답 없음: timed out」 한 줄이었다 ·
    브리지가 느렸는지, 죽었는지, 무엇 때문에 느렸는지 알 길이 없어서 원인 찾기에
    반나절이 갔고 재현도 안 됐다 · 이제 그 순간 루프가 몇 ms 막혔는지가 남는다 ·
    연동 노드 쪽 기록과 시각을 맞춰 보면 둘 중 누구 탓인지 바로 갈린다.
    """
    worst = 0.0
    while True:
        started = time.monotonic()
        await asyncio.sleep(EVENT_LOOP_LAG_PROBE_SEC)
        lag = time.monotonic() - started - EVENT_LOOP_LAG_PROBE_SEC
        if lag < EVENT_LOOP_LAG_WARN_SEC:
            continue
        worst = max(worst, lag)
        bridge.get_logger().warn(
            f'[루프 지연] {lag * 1000:.0f}ms 막힘 · 이번 기동 최악 '
            f'{worst * 1000:.0f}ms · 연동 예산은 시도 한 번 300ms · 끊김 1500ms 입니다'
        )


def create_app(bridge: MotionWebBridge) -> FastAPI:
    app = FastAPI(title='Motion Web Bridge')

    @app.on_event('startup')
    async def _start_lag_watch():
        # 루프 위에서 도는 유일한 상시 작업 · 자고 깨는 것이 전부라 부담이 없다
        asyncio.create_task(_watch_event_loop_lag(bridge))

    @app.middleware('http')
    async def project_generation_boundary(request: Request, call_next):
        request_generation = request.headers.get('X-Project-Generation')
        start_generation = bridge.current_project_generation()
        if request_generation not in (None, ''):
            try:
                if int(request_generation) != start_generation:
                    return JSONResponse(
                        status_code=409,
                        content={
                            'success': False,
                            'stale_project_generation': True,
                            'project_generation': start_generation,
                            'message': '현재 프로젝트 세대와 다른 요청을 폐기했습니다',
                        },
                    )
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={'success': False, 'message': '프로젝트 세대 형식이 올바르지 않습니다'},
                )
        response = await call_next(request)
        response.headers['X-Project-Generation'] = str(
            bridge.current_project_generation()
        )
        return response

    def _project_call_blocking(method, *args):
        try:
            return method(*args)
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def project_call(method, *args):
        """프로젝트 파일 작업은 **스레드에서** 한다 · §6-146

        여기 있는 일은 거의 다 디스크를 읽고 쓴다 · 이벤트 루프에서 그대로
        하면 그 동안 **웹 서버 전체가 멈춘다** · 화면에서 탭 하나를 눌러
        패널 조회가 몰리면 루프가 막히고, 그 틈에 연동 노드가 50ms 마다 묻는
        `/api/coordination/local-status` 가 0.25초 제한을 넘긴다 · 그게 0.5초
        이어지면 **그룹 실행이 통째로 정지한다**(`GROUP_PARTICIPANT_FAILURE`) ·
        (지금 기준 · 시도 한 번 0.3초 · 끊김 1.5초 · 수정 목록 172).

        실제로 그렇게 멈췄다 · 24회차까지 멀쩡히 돌던 3대 연동이, 사람이 웹
        탭을 누른 순간 섰다 · 재보니 평상시 3.8ms 이던 응답이 475ms 로 뛰었다.

        고치는 자리는 여기 하나다 · 프로젝트 조회는 모두 이 문을 지난다.
        """
        return await asyncio.to_thread(_project_call_blocking, method, *args)

    register_system_routes(app, bridge, project_call)
    register_project_routes(app, bridge, project_call)
    register_motor_routes(app, bridge, project_call)
    register_motion_run_routes(app, bridge, _safety_first_stop)
    register_safety_routes(app, bridge)
    register_earthquake_routes(app, bridge)
    register_store_routes(app, bridge)
    register_schedule_routes(app, bridge, project_call)
    register_motion_trace_routes(app, bridge, project_call)
    register_stream_routes(app, bridge)
    register_robot_pack_routes(app, bridge)

    # 맨 바깥 · 「장비에 적용」 · 「프로그램 다시 시작」 의 서비스 재시작은 응답을 다 보낸 뒤에 · 수정 목록 204
    after_response.wrap(app)
    return app


class _LeaveNoticeServer(uvicorn.Server):
    """종료 신호를 받은 그 순간 연동 노드에 「이 PC 빠짐」 · 수정 목록 145 ①

    `systemctl --user restart motion-control` · systemd 자동 재시작 · 「프로그램 다시 시작」 이 모두
    이 신호로 웹 서비스를 내린다 · 웹 서버가 연결을 닫는 동안 연동 노드가 0.5 s 안에 「상태 수신 중단」
    을 보기 전에 닿아야 이 PC 만 빠진다(그룹 오류로 잠그지 않음) · uvicorn 이 신호마다 부르는 자리.
    """

    def __init__(self, config, on_exit) -> None:
        super().__init__(config)
        self._on_exit = on_exit

    def handle_exit(self, sig, frame) -> None:
        self._on_exit()
        super().handle_exit(sig, frame)


def _leave_notice(bridge: MotionWebBridge) -> LeaveNotice:
    def send():
        coordination = bridge.coordination
        if coordination is None:
            return {'success': True, 'skipped': True}
        return coordination.notify_leaving('웹 서비스 재시작')
    return LeaveNotice(send)


def main(args=None) -> None:
    rclpy.init(args=args)
    bridge = MotionWebBridge()
    spin_thread = threading.Thread(target=rclpy.spin, args=(bridge,), daemon=True)
    spin_thread.start()

    app = create_app(bridge)
    leave_notice = _leave_notice(bridge)
    try:
        # 로깅 설정은 Config 가 만들 때 한다 · 그 뒤에 거름망을 달아야 지워지지 않는다 ·
        # 성공한 GET(화면 폴링) 접속 기록을 버린다 · 수정 목록 77
        config = uvicorn.Config(app, host=bridge.host, port=bridge.port, log_level='info')
        install_access_log_filter()
        _LeaveNoticeServer(config, leave_notice.send).run()
    finally:
        # 신호 없이 끝난 경우도 알린다 · 한 번만 간다 · 답을 잠깐 기다린다 · 수정 목록 145 ①
        leave_notice.send()
        leave_notice.wait()
        bridge.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
        spin_thread.join(timeout=1.0)


if __name__ == '__main__':
    main()
