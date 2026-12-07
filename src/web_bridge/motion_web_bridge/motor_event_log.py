"""모터 동작 로그 · 기록 · 보존 · 조회 · 단일 소유자.

보존 정리(`prune`)는 **새 기록이 쓰일 때만** 돈다 · 기록이 없는 동안은 지우지
않는다 · 14일·파일 14개·5,000건·10MB 상한 안이라 유지 · 수정 목록 21-4

`MotionWebBridge`가 흩어 갖고 있던 이벤트 로그 상태와 메서드를 모았다.
`docs/ARCHITECTURE_REVIEW.md` §5 분해 목표안의 `MotorEventLog`다 · §6-17

노드에서 받는 것은 협력자뿐이다 · 저장소 · 경로 · 세대 판정 콜러블 · 로거.
락은 이 객체가 갖는다. `append`가 `prune`을 락 안에서 다시 부르므로 `RLock`이다.

전이 기록 두 개(`record_motor_error_transitions` · `record_motion_run_transition`)도
여기 있다. 이전 상태와 비교해 새 이벤트만 남기는 판정이 같은 락 아래에서
일어나야 중복 기록이 생기지 않는다.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from motion_common import run_state, store
from motion_common.values import optional_int

#: 재생이 여기로 끝나면 「재생 정지 · 이유」 한 줄 · 정상 완료(`completed` 등)는 적지 않는다 · humble 만 · H2
STOP_END_STATES = frozenset({'stopped', 'error'})
#: 쉬는 상태지만 재생이 아직 쥐고 있다 · 초기 위치에서 대기 · 그룹 회차 사이(장벽) · 여기서 서도 한 줄
_HOLDING_STATES = frozenset({'initialized', 'motion_completed'})
#: 재생 관리자 오류 문구 머리 · 로그에는 뒤쪽 이유만
_RUN_FAILURE_PREFIX = '모션 실행 실패: '


def _event_log_paths(log_dir: Path) -> List[Path]:
    return sorted(
        path for path in log_dir.glob('*.jsonl')
        if path.is_file() and not path.is_symlink()
    )


def _event_log_lines(path: Path) -> List[str]:
    try:
        return [
            line
            for line in path.read_text(encoding='utf-8').splitlines()
            if line.strip()
        ]
    except OSError:
        return []


def _low_water(limit: int) -> int:
    """한도를 넘어 줄일 때 남길 양 · 한도의 90 % · 작은 한도는 그대로 · 수정 목록 130"""
    limit = int(limit)
    return max(limit - limit // 10, 1)


class MotorEventLog:
    def __init__(
        self,
        *,
        log_dir: Path,
        retention_days: int,
        max_bytes: int,
        max_records: int,
        max_files: int,
        repository: Any,
        workspace_root: Path,
        runtime_project_id: Callable[[], str],
        logger: Callable[[], Any],
    ) -> None:
        self.log_dir = log_dir
        self.retention_days = retention_days
        self.max_bytes = max_bytes
        self.max_records = max_records
        self.max_files = max_files
        self.repository = repository
        self.workspace_root = workspace_root
        self.runtime_project_id = runtime_project_id
        self.logger = logger
        #: `append`가 락 안에서 `prune`을 다시 부른다 · 재진입 필요
        self._lock = threading.RLock()
        self._active_motor_errors: Dict[str, str] = {}
        #: 지금 알람 중인 모터 · 축 → 「2번 모터 알람 0x1600 과부하」 · 이유 없이 오류로 선 재생의 이유 · H2
        self._active_motor_error_text: Dict[str, str] = {}
        self._last_motion_run_state: Optional[str] = None
        #: 마지막으로 적은 앱솔루트 차단 문구 · '' = 막히지 않음 · None = 아직 모름 · 수정 목록 62
        self._last_minas_absolute_message: Optional[str] = None
        #: 마지막으로 본 멈춘 메일박스 · (마스터, 링 위치) → 감시 노드 항목 · 수정 목록 139 ③
        self._stuck_mailboxes: Dict[tuple, Dict[str, Any]] = {}
        #: 로그 폴더마다 정리 뒤 셈 · 건수 · 크기 · 파일 수 · 정리한 날 · 수정 목록 130
        self._tally: Dict[Path, Dict[str, Any]] = {}

    def clear_project_memory(self) -> None:
        """프로젝트가 바뀌면 전이 판정 기준을 지운다."""
        with self._lock:
            self._active_motor_errors = {}
            self._active_motor_error_text = {}
            self._last_motion_run_state = None
            self._last_minas_absolute_message = None
            self._stuck_mailboxes = {}

    def record_motor_error_transitions(
        self,
        payload: Dict[str, Any],
        joint_names: Optional[Callable[[], Dict[int, str]]] = None,
    ) -> None:
        """모터 오류·경고가 바뀔 때만 1건 · `target` 은 「0번 모터 · 조인트 이름」 ·
        조인트 매핑 이름이 있으면 모터 설정 이름(「모터 0」)보다 먼저 · 수정 목록 167 ·
        `joint_names` 는 축 → 조인트 이름을 돌려주는 함수 · 새로 적을 것이 있을 때만 잠금 밖에서 한 번 부른다
        (오류가 오래 남아도 10 Hz 마다 매핑을 찾지 않게) ·
        MINAS 경고(A0 등 · `error_kind` warning)는 details 에 표시만 · 같은 「모터 오류」 칸 · 수정 목록 166"""
        motors = payload.get('motors')
        if not isinstance(motors, list):
            return

        current_errors: Dict[str, str] = {}
        current_texts: Dict[str, str] = {}
        new_events: List[Dict[str, Any]] = []
        with self._lock:
            previous_errors = dict(self._active_motor_errors)
            for motor in motors:
                if not isinstance(motor, dict):
                    continue
                axis = optional_int(motor.get('controller_index'), None)
                if axis is None:
                    continue
                errorcode = optional_int(motor.get('errorcode'), 0) or 0
                statusword = optional_int(motor.get('statusword'), 0) or 0
                fault = bool(motor.get('fault')) or errorcode != 0 or bool(statusword & 0x0008)
                if not fault:
                    continue

                error_hex = str(motor.get('errorcode_hex') or f'0x{errorcode & 0xFFFF:04X}')
                error_text = str(
                    motor.get('error_text')
                    or motor.get('status_text')
                    or '모터 오류 상태'
                )
                signature = f'{error_hex}|{statusword & 0x0008}|{error_text}'
                axis_key = str(axis)
                current_errors[axis_key] = signature
                current_texts[axis_key] = f'{axis}번 모터 알람 {error_hex} {error_text}'.strip()
                if previous_errors.get(axis_key) == signature:
                    continue

                name = str(motor.get('display_name') or f'{axis}번 모터')
                kind = str(motor.get('error_kind') or '')
                new_events.append({
                    'category': 'error',
                    'event_type': 'motor_error',
                    'target': f'{axis}번 모터 · {name}',
                    'content': f'{error_hex} {error_text}',
                    'details': {
                        'axis': axis,
                        'name': name,
                        'joint': str(motor.get('motion_id') or '').strip(),
                        # 'warning' 이면 드라이브는 계속 돈다(Fault 아님) · 화면이 경고 색으로
                        'error_kind': kind,
                        'motor_type': str(motor.get('motor_type_label') or motor.get('motor_type') or ''),
                        'errorcode': errorcode,
                        'errorcode_hex': error_hex,
                        'error_text': error_text,
                        'statusword': statusword,
                    },
                })
            self._active_motor_errors = current_errors
            self._active_motor_error_text = current_texts

        if new_events and joint_names is not None:
            try:
                names = joint_names() or {}
            except (AttributeError, KeyError, OSError, TypeError, ValueError):
                names = {}
            for event in new_events:
                details = event['details']
                details['joint'] = str(names.get(details['axis']) or details['joint'] or '').strip()
        for event in new_events:
            if event['details']['joint']:
                event['target'] = f"{event['details']['axis']}번 모터 · {event['details']['joint']}"
            self.append(**event)

    def record_minas_absolute_transition(self, payload: Dict[str, Any]) -> None:
        """앱솔루트 미확인으로 막힘 · 풀림 · 바뀔 때만 1건 · 「확인 중」 은 적지 않는다 · 수정 목록 62"""
        summary = payload.get('minas_absolute') if isinstance(payload, dict) else None
        if not isinstance(summary, dict):
            return
        state = str(summary.get('state') or '')
        # 드라이브 0대(전원 꺼짐 · state none)도 전환이 아니다 · 직전 문구를 그대로 둔다 · 전에는 '' 로 읽혀
        # 직전 「Pr0.15=1 차단」 뒤에 「앱솔루트 확인됨 · 차단 해제」 로 적혔다(실물 S-4 · 2026-10-14) ·
        # 드라이브가 돌아와 정말 앱솔루트(ok)일 때 그때 해제를 적는다 · 수정 목록 142
        if state in ('checking', 'none'):
            return
        message = str(summary.get('message') or '') if state == 'blocked' else ''
        with self._lock:
            previous = self._last_minas_absolute_message
            if previous == message:
                return
            self._last_minas_absolute_message = message
        if message:
            self.append(
                category='error',
                event_type='minas_absolute_blocked',
                target='MINAS 드라이브',
                content=f'{message}. 전체 모터 동작 차단',
                details={'drives': summary.get('drives') or []},
            )
        elif previous:
            self.append(
                category='system',
                event_type='minas_absolute_confirmed',
                target='MINAS 드라이브',
                content='앱솔루트 확인 완료, 모터 동작 차단 해제',
                details={'drives': summary.get('drives') or []},
            )

    def record_mailbox_stuck_transition(self, payload: Dict[str, Any]) -> None:
        """드라이브 메일박스 멈춤 · 풀림 · 바뀔 때만 드라이브마다 1건 · 수정 목록 139 ③

        감시 노드가 `minas_absolute.stuck_mailboxes` 로 판정해 싣는다 · 칸이 없으면(옛 감시 노드 · 정보 없음)
        아무것도 바꾸지 않는다.
        """
        summary = payload.get('minas_absolute') if isinstance(payload, dict) else None
        if not isinstance(summary, dict) or not isinstance(summary.get('stuck_mailboxes'), list):
            return
        current: Dict[tuple, Dict[str, Any]] = {}
        for item in summary['stuck_mailboxes']:
            if not isinstance(item, dict) or not item.get('message'):
                continue
            slot = (optional_int(item.get('master_index'), 0) or 0, optional_int(item.get('slave_position'), None))
            current[slot] = item
        with self._lock:
            previous = dict(self._stuck_mailboxes)
            self._stuck_mailboxes = current
        for slot, item in sorted(current.items(), key=lambda pair: str(pair[0])):
            if slot not in previous:
                self.append(
                    category='error',
                    event_type='ethercat_mailbox_stuck',
                    target=self._mailbox_target(slot, item),
                    content=str(item['message']),
                    details=dict(item),
                )
        for slot, item in sorted(previous.items(), key=lambda pair: str(pair[0])):
            if slot not in current:
                self.append(
                    category='system',
                    event_type='ethercat_mailbox_recovered',
                    target=self._mailbox_target(slot, item),
                    content='메일박스 정지 해제 (응답 복구 또는 드라이브 재연결)',
                    details=dict(item),
                )

    @staticmethod
    def _mailbox_target(slot: tuple, item: Dict[str, Any]) -> str:
        axis = optional_int(item.get('axis'), None)
        return f'{axis}번 드라이브' if axis is not None else f'슬레이브 {slot[1]}'

    def record_motion_run_transition(self, status: Dict[str, Any]) -> None:
        state = str(status.get('state') or 'idle')
        with self._lock:
            previous_state = self._last_motion_run_state
            self._last_motion_run_state = state
        if previous_state is None or previous_state == state:
            return

        motion_file = str(status.get('motion_file_id') or '-')
        mapping_file = str(status.get('mapping_file_id') or '-')
        axes = status.get('axes') if isinstance(status.get('axes'), list) else []
        target = f'{motion_file} · {len(axes)}축'
        details = {
            'previous_state': previous_state,
            'state': state,
            'motion_file_id': motion_file,
            'mapping_file_id': mapping_file,
            'axis_count': len(axes),
            'run_mode': str(status.get('run_mode') or 'once'),
        }

        if state == 'initializing' and previous_state != 'initializing':
            self.append(
                category='initial_position',
                event_type='initial_position_started',
                target=target,
                content=f'초기 위치 이동 시작 (매핑 {mapping_file})',
                details=details,
            )

        if previous_state == 'initializing' and state != 'initializing':
            completed = state in {'initialized', 'ready', 'running'}
            self.append(
                category='initial_position',
                event_type='initial_position_completed' if completed else 'initial_position_stopped',
                target=target,
                content='초기 위치 이동 완료' if completed else f'초기 위치 이동 종료 (상태 {state})',
                details=details,
            )

        if state in STOP_END_STATES and (
            previous_state in _HOLDING_STATES or run_state.is_running(previous_state)
        ):
            # 재생 · 초기 위치 이동 · 대기 중에 섰다 · 무엇이 세웠나 · 「원인」 글자 없이 · humble 만 · H2
            cause = self._motion_stop_cause(status, state)
            self.append(
                category='motion',
                event_type='motion_stopped',
                target=target,
                content=f'재생 정지 · {cause}',
                details={
                    **details,
                    'stop_cause': cause,
                    'message': str(status.get('message') or ''),
                },
            )

        if state == 'running' and previous_state != 'running':
            continuous = details['run_mode'] == 'continuous'
            motion_label = '연속 재생' if continuous else '1회 재생'
            self.append(
                category='motion',
                event_type='continuous_motion_started' if continuous else 'single_motion_started',
                target=target,
                content=f'{motion_label} 시작 (매핑 {mapping_file})',
                details=details,
            )

    def _motion_stop_cause(self, status: Dict[str, Any], state: str) -> str:
        """재생을 세운 쪽 · 보낸 쪽이 적은 이유(버튼 · 지진 · 그룹 · 운영 종료 · 모터 알람)가 먼저 ·
        없으면 오류일 때 지금 알람 중인 모터 · 그다음 재생 관리자 문구 · H2"""
        cause = ' '.join(str(status.get('stop_cause') or '').split())
        if cause:
            return cause
        if state == 'error':
            with self._lock:
                alarms = [self._active_motor_error_text[key] for key in sorted(
                    self._active_motor_error_text, key=lambda key: optional_int(key, 0) or 0,
                )]
            if alarms:
                return ' · '.join(alarms)
        message = ' '.join(str(status.get('message') or '').split())
        if message.startswith(_RUN_FAILURE_PREFIX.strip()):
            message = message[len(_RUN_FAILURE_PREFIX.strip()):].strip()
        return message or ('오류' if state == 'error' else '정지')

    def append(
        self,
        category: str,
        event_type: str,
        target: str,
        content: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now = datetime.now().astimezone()
        record = {
            'id': f'{time.time_ns()}',
            'timestamp': now.timestamp(),
            'timestamp_text': now.isoformat(timespec='milliseconds'),
            'category': str(category),
            'event_type': str(event_type),
            'target': str(target),
            'content': str(content),
            'details': details if isinstance(details, dict) else {},
        }
        log_dir, project_id, project_name = self.context(for_write=True)
        if project_id:
            record['project_id'] = project_id
            record['project_name'] = project_name
        path = log_dir / f'{now:%Y-%m-%d}.jsonl'
        line = json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n'
        try:
            with self._lock:
                log_dir.mkdir(parents=True, exist_ok=True)
                new_file = not path.exists()
                with path.open('a', encoding='utf-8') as stream:
                    stream.write(line)
                # 한도를 넘었을 때만 정리 · 전에는 한 줄 쓸 때마다 모든 파일을 읽고 오늘 파일을
                # 통째로 다시 썼다(fsync) · 그동안 이 락을 쥐어 브리지 ROS 콜백까지 섰다 · 수정 목록 130
                if self._tally_after_append(log_dir, now.date(), len(line.encode('utf-8')), new_file):
                    self.prune(log_dir)
        except OSError as error:
            self.logger().error(f'Failed to write motor event log {path}: {error}')
        return record

    def _tally_after_append(self, log_dir: Path, day: Any, size: int, new_file: bool) -> bool:
        """방금 쓴 한 줄을 셈에 더한다 · 정리가 필요하면 참 · 락 안에서 부른다 · 수정 목록 130

        셈이 없으면(처음 · 지운 뒤) · 날이 바뀌면(보존 일수) · 건수 · 크기 · 파일 수가 한도를
        넘으면 정리한다 · 정리가 셈을 새로 맞춘다.
        """
        tally = self._tally.get(log_dir)
        if tally is None or tally.get('day') != day:
            return True
        tally['records'] += 1
        tally['bytes'] += int(size)
        if new_file:
            tally['files'] += 1
        return (
            tally['records'] > self.max_records
            or tally['bytes'] > self.max_bytes
            or tally['files'] > self.max_files
        )

    def context(self, for_write: bool = False) -> tuple[Path, str, str]:
        configured_fallback = self.log_dir
        workspace_root = self.workspace_root
        fallback = Path(configured_fallback or workspace_root / 'log' / 'motor_events')
        repository = self.repository
        if repository is None:
            return fallback, '', ''

        project_id = ''
        if for_write:
            try:
                project_id = str(self.runtime_project_id() or '')
            except (AttributeError, OSError, ValueError):
                project_id = ''
        if not project_id:
            try:
                project_id = str(repository.selected_project_id() or '')
            except (AttributeError, OSError, ValueError):
                project_id = ''
        if not project_id:
            return fallback, '', ''
        try:
            project = repository.get_project(project_id).get('project') or {}
            return repository.project_logs_dir(project_id), project_id, str(project.get('name') or project_id)
        except (AttributeError, OSError, ValueError):
            return fallback, '', ''


    def prune(self, log_dir: Optional[Path] = None) -> None:
        target_dir = Path(log_dir or self.log_dir)
        cutoff = datetime.now().astimezone().date() - timedelta(
            days=self.retention_days - 1
        )
        with self._lock:
            paths = _event_log_paths(target_dir)
            for path in list(paths):
                try:
                    file_date = datetime.strptime(path.stem, '%Y-%m-%d').date()
                except ValueError:
                    continue
                if file_date < cutoff:
                    try:
                        path.unlink()
                    except OSError:
                        continue
                    paths.remove(path)

            while len(paths) > self.max_files:
                oldest = paths.pop(0)
                try:
                    oldest.unlink()
                except OSError:
                    pass

            sizes: Dict[Path, int] = {}
            for path in paths:
                try:
                    sizes[path] = path.stat().st_size
                except OSError:
                    sizes[path] = 0
            total_bytes = sum(sizes.values())
            while total_bytes > self.max_bytes and len(paths) > 1:
                oldest = paths.pop(0)
                try:
                    oldest.unlink()
                except OSError:
                    continue
                total_bytes -= sizes.get(oldest, 0)

            line_counts = {path: len(_event_log_lines(path)) for path in paths}
            total_records = sum(line_counts.values())
            while total_records > self.max_records and len(paths) > 1:
                oldest = paths.pop(0)
                try:
                    oldest.unlink()
                except OSError:
                    continue
                total_records -= line_counts.get(oldest, 0)
                total_bytes -= sizes.get(oldest, 0)

            if paths:
                newest = paths[-1]
                # 오늘 파일 하나가 한도를 넘었을 때만 다시 쓴다 · 넘었으면 한도의 90 % 까지 줄여
                # 다음 몇백 줄은 다시 쓰지 않게 · 전에는 정리 때마다(= 한 줄마다) 통째로 다시 썼다 · 수정 목록 130
                if (
                    line_counts.get(newest, 0) > self.max_records
                    or sizes.get(newest, 0) > self.max_bytes
                ):
                    lines = _event_log_lines(newest)
                    if len(lines) > self.max_records:
                        lines = lines[-_low_water(self.max_records):]
                    encoded_lines = [(line + '\n').encode('utf-8') for line in lines]
                    encoded_size = sum(len(line) for line in encoded_lines)
                    if encoded_size > self.max_bytes:
                        keep_bytes = _low_water(self.max_bytes)
                        while encoded_lines and encoded_size > keep_bytes:
                            encoded_size -= len(encoded_lines.pop(0))
                    try:
                        # 원자적 교체 · 정리 도중 죽어도 로그가 잘리지 않는다 · §6-24
                        store.atomic_write_text(
                            newest, b''.join(encoded_lines).decode('utf-8')
                        )
                        total_records += len(encoded_lines) - line_counts.get(newest, 0)
                        total_bytes += encoded_size - sizes.get(newest, 0)
                    except (OSError, UnicodeDecodeError):
                        pass
            self._tally[target_dir] = {
                'day': datetime.now().astimezone().date(),
                'records': max(int(total_records), 0),
                'bytes': max(int(total_bytes), 0),
                'files': len(paths),
            }

    def clear(self) -> Dict[str, Any]:
        log_dir, project_id, project_name = self.context()
        deleted_files = 0
        deleted_bytes = 0
        with self._lock:
            self._tally.pop(Path(log_dir), None)
            for path in _event_log_paths(log_dir):
                try:
                    deleted_bytes += path.stat().st_size
                    path.unlink()
                    deleted_files += 1
                except OSError:
                    continue
        return {
            'success': True,
            'message': '현재 프로젝트의 모터 동작 로그를 삭제했습니다.',
            'deleted_files': deleted_files,
            'deleted_bytes': deleted_bytes,
            'project_id': project_id,
            'project_name': project_name,
        }

    def events(
        self, limit: int = 200, category: str = 'all', file_name: str = 'all'
    ) -> Dict[str, Any]:
        safe_limit = max(1, min(int(limit), 1000))
        category_filter = str(category or 'all')
        file_filter = str(file_name or 'all')
        log_dir, project_id, project_name = self.context()
        events: List[Dict[str, Any]] = []
        file_rows: List[Dict[str, Any]] = []
        with self._lock:
            paths = list(reversed(_event_log_paths(log_dir)))
            for path in paths:
                lines = _event_log_lines(path)
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                file_rows.append({
                    'name': path.name,
                    'size': size,
                    'record_count': len(lines),
                })
            if file_filter != 'all':
                paths = [path for path in paths if path.name == file_filter]
            for path in paths:
                try:
                    lines = path.read_text(encoding='utf-8').splitlines()
                except OSError:
                    continue
                for line in reversed(lines):
                    try:
                        event = json.loads(line)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    if category_filter != 'all' and event.get('category') != category_filter:
                        continue
                    events.append(event)
                    if len(events) >= safe_limit:
                        break
                if len(events) >= safe_limit:
                    break
        return {
            'success': True,
            'category': category_filter,
            'file_name': file_filter,
            'count': len(events),
            'events': events,
            'files': file_rows,
            'retention_days': self.retention_days,
            'max_bytes': self.max_bytes,
            'max_records': self.max_records,
            'max_files': self.max_files,
            'project_id': project_id,
            'project_name': project_name,
        }
