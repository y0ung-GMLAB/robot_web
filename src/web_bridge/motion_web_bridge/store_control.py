"""매장 화면 · STOP · RESUME 두 버튼 · 전체(ALL) · PC 별 탭 · humble 만(임시) · 수정 목록 H3

사용자 2026-12-07 · LA 매장 · 「화면 전체에 정지 · 시작 큰 버튼 2개」 · 기본 탭 전체 · 전체 제어가 안 될 때
PC 별 탭 · 그 밖의 버튼 없음 · 화면 글은 영어(매장 직원용) · 주소 `/store`.

- STOP = 긴급 정지(서보 끔) + 유지 · `EarthquakeGuard.store_stop`
- RESUME = 유지 해제 → 프로그램 재시작(잠김 해제) → 서보 ON → 스케줄이 다음 회차에 초기 위치 이동 뒤 재생 ·
  마스터면 사람 그룹 정지(시간표 · 수정 목록 193)도 지운다 · 운전 모드는 바꾸지 않는다(사용자 2026-12-07)
- 지진 정지도 같은 유지 상태 · RESUME 하나가 모두 푼다 · 지진 자동 재개는 없다(`earthquake_guard`)
- 다른 PC 는 이 서버가 그 PC 웹(`/api/store/local/*`)을 대신 부른다 · 브라우저가 남의 주소를 직접 부르지 않는다
  (`remote_run_mode` · 모든 PC 업데이트와 같은 길) · 본 적 있는 PC 는 7 일 기억 · 같은 망 알림이 잠깐 끊겨도
  탭 · 주소가 남는다
- 비밀번호 = 화면 잠금(사용자 2026-12-07 「페이지 들어가려면 비밀번호」) · PC 설정 파일
  (`config/store_page.local.json` · 표만 · 비밀번호 글은 저장 안 함)에 있으면 화면이 부르는 상태 · STOP · RESUME 이
  모두 쿠키를 본다 · 기기마다 한 번 · 쿠키 400 일 · 틀리면 1 초 늦게 답한다(마구 넣어 보기 막기) ·
  설정 파일이 없으면 잠그지 않는다 · 화면을 띄울 수 있는 PC 모두 같은 비밀번호(`target=all` · 명령 한 번)
- 비밀번호는 이 화면 잠금만(사용자 2026-12-08 「로봇 PC 들은 비밀번호 필요 없어 · 저 페이지만」) · PC 끼리
  부르는 길(`/api/store/local/*`)은 상태 · STOP · RESUME 모두 비밀번호 없이 · 기존 화면(`/v2`) · 다른 API 도
  그대로 열려 있다
- H5(사용자 2026-12-10) · PC 한 줄에 화면 한 줄 상태 재료(`run_state` · `progress` · 운영 끝 · 다음 회차 시각 글)와
  WAITING(`resume_waiting` = 재개를 마치고 첫 재생 전 · `earthquake_guard` 의 `resumed_at`) · 시각 · 날짜 글은 이 PC
  시간대로 서버가 만든다 · 확인 창 · 한 줄 글은 화면(`store_model.js`)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from motion_common import run_state

CONFIG_FILE = Path('config') / 'store_page.local.json'
PCS_FILE = Path('runtime') / 'store_page_pcs.json'
COOKIE_NAME = 'store_token'
#: 쿠키 수명 · 브라우저 상한(Chrome 400 일)
COOKIE_MAX_AGE_SEC = 400 * 24 * 3600
#: 본 적 있는 PC 를 기억하는 기간 · 같은 망 알림이 끊겨도 탭이 남는다
REMEMBER_SEC = 7 * 24 * 3600
#: 기억 파일 갱신 간격 · 화면이 2 초마다 묻는다 · 디스크에 매번 쓰지 않는다
REMEMBER_WRITE_SEC = 600.0
STATUS_TIMEOUT_SEC = 2.5
STOP_TIMEOUT_SEC = 3.0
RESUME_TIMEOUT_SEC = 5.0
TOKEN_SALT = b'robot-web-store-v1'

TARGET_ALL = 'all'
ACTIONS = ('stop', 'resume')

#: 비밀번호가 틀렸을 때 답을 늦추는 시간 · 같은 망에서 마구 넣어 보기 막기
WRONG_PASSWORD_DELAY_SEC = 1.0

#: 한 PC 상태 · 화면(영어 글)이 이 값으로 고른다
STATE_CHECK = 'check'            # 재개 실패 · 사람 확인
STATE_RESUMING = 'resuming'      # 재개 중(프로그램 재시작 · 서보 ON)
STATE_EARTHQUAKE = 'earthquake'  # 지진 정지 유지
STATE_STOPPED = 'stopped'        # STOP 유지
STATE_ESTOP = 'estop'            # 긴급 정지 잠김(기존 화면 「긴급 정지」)
STATE_ALARM = 'alarm'            # 모터 알람
STATE_OFF = 'off'                # 운전 모드 끔 · 화면 STANDBY(재생 중이면 RUNNING)
STATE_MANUAL = 'manual'          # 운전 모드 수동 · 화면 STANDBY(재생 중이면 RUNNING)
STATE_RUNNING = 'running'        # 재생 중(초기 위치 이동 포함)
STATE_WAITING = 'waiting'        # 재개 뒤 첫 재생 전(다음 회차 대기) · H5
STATE_CLOSED = 'closed'          # 운영시간 밖 · 화면 STANDBY(그룹 모두 밖일 때 · 슬레이브는 늘 밖으로 옴)
STATE_STANDBY = 'standby'        # 운영시간 안 · 다음 회차 대기 · 화면은 RUNNING(이름 주의 · 화면 STANDBY 와 다름)
STATE_UNREACHABLE = 'unreachable'

_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix='store-page')


class PasswordError(PermissionError):
    """비밀번호 없음 · 틀림 · 화면이 비밀번호 창을 띄운다"""


def token_for(password: str) -> str:
    """비밀번호 → 표 · 쿠키 · PC 사이 헤더에 싣는 값 · 비밀번호 자체는 디스크에 두지 않는다"""
    return hmac.new(str(password).encode('utf-8'), TOKEN_SALT, hashlib.sha256).hexdigest()


def classify(view: Mapping[str, Any]) -> str:
    """한 PC 상태 하나 · 위가 먼저(재개 실패 > 재개 중 > 지진 > STOP > 잠김 > 알람 > 모드 > 재생 > 재개 뒤 대기 >
    운영시간)"""
    phase = str(view.get('hold_phase') or 'idle')
    if phase == 'needs_check':
        return STATE_CHECK
    if phase == 'resuming':
        return STATE_RESUMING
    if phase == 'holding':
        return STATE_EARTHQUAKE if 'earthquake' in (view.get('sources') or []) else STATE_STOPPED
    if view.get('emergency_latched'):
        return STATE_ESTOP
    if view.get('alarm_axes'):
        return STATE_ALARM
    mode = str(view.get('run_mode') or '')
    if mode == 'off':
        return STATE_OFF
    if mode == 'manual':
        return STATE_MANUAL
    if view.get('playing'):
        return STATE_RUNNING
    if view.get('resume_waiting'):
        return STATE_WAITING
    if not view.get('window_open'):
        return STATE_CLOSED
    return STATE_STANDBY


def clock_text(unix: float) -> str:
    """시각 글 · 이 PC 시간대 · 「9:00 PM」 · 0 = 빈 글 · 매장 화면 「until 9:00 PM」 · H5"""
    if not unix or unix <= 0:
        return ''
    try:
        moment = datetime.fromtimestamp(float(unix)).astimezone()
    except (OverflowError, OSError, ValueError):
        return ''
    return f"{moment.hour % 12 or 12}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def date_text(unix: float) -> str:
    """날짜 글 · 이 PC 시간대 · 「2026-12-10」 · 매장 화면 구석 · H5"""
    try:
        return datetime.fromtimestamp(float(unix)).astimezone().strftime('%Y-%m-%d')
    except (OverflowError, OSError, ValueError):
        return ''


def _progress(run: Mapping[str, Any]) -> Optional[Dict[str, float]]:
    """재생 진행 · 모션이 실제로 재생되는 동안만(초기 위치 이동 · 대기 중은 없음) · 녹색 막대 · H5"""
    if not run_state.is_moving(str(run.get('state') or '')):
        return None
    progress = run.get('progress') if isinstance(run.get('progress'), Mapping) else {}
    try:
        elapsed = float(progress.get('elapsed_sec') or 0.0)
        duration = float(progress.get('duration_sec') or 0.0)
    except (TypeError, ValueError):
        return None
    if duration <= 0:
        return None
    return {'elapsed_sec': max(0.0, min(elapsed, duration)), 'duration_sec': duration}


def _natural(text: str) -> List[Any]:
    """floating2 < floating10 · 탭 순서"""
    return [int(part) if part.isdigit() else part for part in re.split(r'(\d+)', str(text))]


def _http(url: str, *, method: str = 'GET', body: Optional[Mapping[str, Any]] = None,
          timeout: float) -> Dict[str, Any]:
    data = json.dumps(dict(body)).encode('utf-8') if body is not None else None
    request = urllib.request.Request(url, method=method, data=data, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 · 같은 망 PC
            payload = json.loads(response.read().decode('utf-8') or '{}')
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise PasswordError('password') from exc
        raise
    return payload if isinstance(payload, dict) else {}


class StoreControl:
    """매장 화면 서버 쪽 · 이 PC 상태 · 전체 · PC 별 STOP · RESUME · 비밀번호"""

    def __init__(
        self,
        *,
        workspace_root: Path,
        guard: Any,
        network_pcs: Callable[[], List[Mapping[str, Any]]],
        safety_status: Callable[[], Mapping[str, Any]],
        motors: Callable[[], List[Mapping[str, Any]]],
        run_status: Callable[[], Mapping[str, Any]],
        run_mode: Callable[[], str],
        window_open: Callable[[], bool],
        next_cycle_unix: Callable[[], float],
        schedule_resume: Callable[[], Mapping[str, Any]],
        operating_until: Callable[[], float] = lambda: 0.0,
        http: Callable[..., Dict[str, Any]] = _http,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._root = Path(workspace_root)
        self._guard = guard
        self._network_pcs = network_pcs
        self._safety_status = safety_status
        self._motors = motors
        self._run_status = run_status
        self._run_mode = run_mode
        self._window_open = window_open
        self._next_cycle_unix = next_cycle_unix
        self._schedule_resume = schedule_resume
        self._operating_until = operating_until
        self._http = http
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._remembered = self._load_remembered()
        self._remember_written = 0.0

    # ------------------------------------------------------------------ 비밀번호

    def _stored_token(self) -> str:
        try:
            data = json.loads((self._root / CONFIG_FILE).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return ''
        return str(data.get('token') or '') if isinstance(data, dict) else ''

    def password_required(self) -> bool:
        return bool(self._stored_token())

    def authorized(self, token: str) -> bool:
        stored = self._stored_token()
        return not stored or hmac.compare_digest(stored, str(token or ''))

    def _check(self, token: str) -> None:
        """화면 잠금 · 쿠키 표가 없거나 다르면 401(화면이 비밀번호 칸을 띄운다)"""
        if not self.authorized(token):
            raise PasswordError('password')

    def _wrong(self, message: str) -> PasswordError:
        self._sleep(WRONG_PASSWORD_DELAY_SEC)
        return PasswordError(message)

    def login(self, password: str) -> str:
        """맞으면 쿠키에 넣을 표 · 비밀번호가 없는 PC 는 빈 표"""
        stored = self._stored_token()
        if not stored:
            return ''
        token = token_for(password)
        if not hmac.compare_digest(stored, token):
            raise self._wrong('wrong password')
        return token

    def set_password(self, password: str, current: str = '', *, target: str = 'self') -> Dict[str, Any]:
        """비밀번호 저장 · 있으면 지금 비밀번호가 맞아야 · 빈 값 = 없앰 · `target=all` 이면 다른 PC 에도

        이 PC 의 지금 비밀번호를 먼저 본다 · 틀리면 다른 PC 도 바꾸지 않는다.
        """
        stored = self._stored_token()
        if stored and not hmac.compare_digest(stored, token_for(current)):
            raise self._wrong('wrong current password')
        results = []
        if target == TARGET_ALL:
            for pc in self.pcs():
                if pc['is_local']:
                    continue
                results.append(self._remote_password(pc, password, current))
        path = self._root / CONFIG_FILE
        if password:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.tmp')
            tmp.write_text(json.dumps({'token': token_for(password)}), encoding='utf-8')
            tmp.replace(path)
        elif path.exists():
            path.unlink()
        results.insert(0, {'pc_id': self._self_row()['pc_id'], 'ok': True, 'code': 'ok'})
        return {'success': all(row['ok'] for row in results), 'results': results}

    def _remote_password(self, pc: Mapping[str, Any], password: str, current: str) -> Dict[str, Any]:
        row = {'pc_id': pc['pc_id'], 'ok': False, 'code': 'error'}
        try:
            self._http(f"{pc['web_url']}/api/store/password", method='PUT', timeout=RESUME_TIMEOUT_SEC,
                       body={'password': password, 'current_password': current, 'target': 'self'})
            row.update(ok=True, code='ok')
        except PasswordError:
            row['code'] = 'password'
        except (OSError, urllib.error.URLError, ValueError) as exc:
            row.update(code='unreachable', message=str(exc))
        return row

    # ------------------------------------------------------------------ PC 목록

    def _load_remembered(self) -> Dict[str, Dict[str, Any]]:
        try:
            data = json.loads((self._root / PCS_FILE).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}
        return {str(k): dict(v) for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}

    def _self_row(self) -> Dict[str, Any]:
        for pc in self._network_pcs() or []:
            if isinstance(pc, Mapping) and pc.get('is_local'):
                return {'pc_id': str(pc.get('pc_id') or ''), 'display_name': str(pc.get('display_name') or '')}
        host = socket.gethostname()
        return {'pc_id': host, 'display_name': host}

    def pcs(self) -> List[Dict[str, Any]]:
        """로봇 PC 목록 · 이 PC + 같은 망 로봇 PC + 기억한 PC · 이름 순(숫자는 숫자 순)"""
        now = self._clock()
        rows: Dict[str, Dict[str, Any]] = {}
        changed = False
        with self._lock:
            for pc in self._network_pcs() or []:
                if not isinstance(pc, Mapping) or str(pc.get('role') or 'robot') != 'robot':
                    continue
                pc_id = str(pc.get('pc_id') or '')
                if not pc_id:
                    continue
                local = bool(pc.get('is_local'))
                online = local or pc.get('online', True) is not False
                web_url = str(pc.get('web_url') or '')
                rows[pc_id] = {'pc_id': pc_id, 'display_name': str(pc.get('display_name') or pc_id),
                               'web_url': web_url, 'is_local': local, 'online': online}
                if local or not online or not web_url:
                    continue
                known = self._remembered.get(pc_id) or {}
                if (known.get('web_url') != web_url or now - float(known.get('seen') or 0.0) > REMEMBER_WRITE_SEC):
                    self._remembered[pc_id] = {'display_name': rows[pc_id]['display_name'], 'web_url': web_url,
                                               'seen': now}
                    changed = True
            for pc_id, known in list(self._remembered.items()):
                if now - float(known.get('seen') or 0.0) > REMEMBER_SEC:
                    del self._remembered[pc_id]
                    changed = True
                    continue
                row = rows.get(pc_id)
                if row is None:
                    rows[pc_id] = {'pc_id': pc_id, 'display_name': str(known.get('display_name') or pc_id),
                                   'web_url': str(known.get('web_url') or ''), 'is_local': False, 'online': False}
                elif not row['is_local'] and not row['web_url']:
                    row['web_url'] = str(known.get('web_url') or '')
            if not any(row['is_local'] for row in rows.values()):
                me = self._self_row()
                rows[me['pc_id']] = {**me, 'web_url': '', 'is_local': True, 'online': True}
            if changed:
                self._save_remembered()
        return sorted(rows.values(), key=lambda row: _natural(row['pc_id']))

    def _save_remembered(self) -> None:
        path = self._root / PCS_FILE
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix('.tmp')
            tmp.write_text(json.dumps(self._remembered, ensure_ascii=False, indent=1), encoding='utf-8')
            tmp.replace(path)
        except OSError:
            pass   # 기억을 못 해도 화면은 지금 보이는 PC 로 된다

    # ------------------------------------------------------------------ 이 PC

    def local_view(self) -> Dict[str, Any]:
        """이 PC 한 줄 · 화면이 영어 글로 바꾼다"""
        guard = self._guard.status() if self._guard is not None else {}
        safety = dict(self._safety_status() or {})
        run = dict(self._run_status() or {})
        alarm_axes = sorted(
            int(motor['controller_index']) for motor in (self._motors() or [])
            if isinstance(motor, Mapping) and str(motor.get('state') or '') == 'detected'
            and motor.get('controller_index') is not None
            and (motor.get('fault') or int(motor.get('errorcode') or 0))
        )
        try:
            mode = str(self._run_mode() or '')
        except Exception:  # noqa: BLE001 · 못 읽으면 빈 값(상태는 다른 칸으로)
            mode = ''
        try:
            until = float(self._operating_until() or 0.0)
        except Exception:  # noqa: BLE001 · 못 읽으면 시각 없이
            until = 0.0
        now = self._clock()
        try:
            next_cycle = float(self._next_cycle_unix() or 0.0)
        except Exception:  # noqa: BLE001 · 못 읽으면 시각 없이
            next_cycle = 0.0
        view = {
            **self._self_row(),
            'hold_phase': str(guard.get('phase') or 'idle'),
            'sources': list(guard.get('sources') or []),
            'events': [
                {'mag': event.get('mag'), 'km': event.get('km'), 'origin': event.get('origin')}
                for event in list(guard.get('events') or [])[-3:]
            ],
            'emergency_latched': bool(safety.get('emergency_latched')),
            'alarm_axes': alarm_axes,
            'run_mode': mode,
            'playing': run_state.is_running(str(run.get('state') or '')) if run.get('state') else False,
            # 재생 관리자 상태 그대로 · 화면 「Playing」(running) · 「Positioning」(initializing) · H5
            'run_state': str(run.get('state') or ''),
            # 재개를 마치고 첫 재생 전 · WAITING · H5
            'resume_waiting': bool(guard.get('resumed_at')),
            # 모션 재생 진행 · 녹색 막대 · 재생 중만 · H5
            'progress': _progress(run),
            'window_open': bool(self._window_open()),
            # 이어지는 운영시간 끝 · 「until 9:00 PM」 · 글은 이 PC 시간대 · H5
            'operating_until': until,
            'operating_until_text': clock_text(until),
            'next_cycle_unix': next_cycle,
            # 다음 회차 시작 · 「Waiting for next cycle · starts at 3:15 PM」 · 지난 시각 · 모름은 빈 글 · H5
            'next_cycle_text': clock_text(next_cycle) if next_cycle > now else '',
            'password_required': self.password_required(),
            'server_time': now,
        }
        view['state'] = classify(view)
        return view

    def local_stop(self) -> Dict[str, Any]:
        """이 PC STOP · 긴급 정지 + 유지"""
        if self._guard is None:
            return {'ok': False, 'code': 'error', 'message': 'stop hold not ready'}
        self._guard.store_stop()
        return {'ok': True, 'code': 'stopped'}

    def local_resume(self) -> Dict[str, Any]:
        """이 PC RESUME · 마스터면 사람 그룹 정지 먼저 지움(재시작 전에) · 그다음 유지 해제"""
        cleared = False
        try:
            cleared = bool((self._schedule_resume() or {}).get('cleared'))
        except Exception:  # noqa: BLE001 · 연동 노드가 없어도 이 PC 재개는 한다
            cleared = False
        if self._guard is None:
            return {'ok': False, 'code': 'error', 'message': 'stop hold not ready'}
        result = self._guard.resume()
        if result.get('resumed'):
            return {'ok': True, 'code': 'resuming', 'group_stop_cleared': cleared}
        return {'ok': True, 'code': 'not_stopped', 'group_stop_cleared': cleared}

    # ------------------------------------------------------------------ 전체 · PC 별

    def status_all(self, token: str = '') -> Dict[str, Any]:
        self._check(token)
        pcs = self.pcs()
        rows = list(_POOL.map(self._status_of, pcs))
        now = self._clock()
        return {
            'success': True,
            'pcs': rows,
            'password_required': self.password_required(),
            'server_time': now,
            # 화면 구석 날짜 · 이 PC 시간대 · 「2026-12-10」 · H5
            'date_text': date_text(now),
        }

    def _status_of(self, pc: Mapping[str, Any]) -> Dict[str, Any]:
        base = {'pc_id': pc['pc_id'], 'display_name': pc['display_name'], 'is_local': pc['is_local']}
        if pc['is_local']:
            return {**self.local_view(), **base}
        if not pc.get('web_url'):
            return {**base, 'state': STATE_UNREACHABLE}
        try:
            answer = self._http(f"{pc['web_url']}/api/store/local/status", timeout=STATUS_TIMEOUT_SEC)
        except (OSError, urllib.error.URLError, ValueError, PasswordError):
            return {**base, 'state': STATE_UNREACHABLE}
        return {**answer, **base}

    def act(self, action: str, target: str, token: str = '') -> Dict[str, Any]:
        """STOP · RESUME · `target` = all 또는 PC 이름 · 화면 잠금(이 PC 비밀번호) 확인 먼저"""
        self._check(token)
        if action not in ACTIONS:
            raise ValueError('action must be stop or resume')
        pcs = self.pcs()
        if target and target != TARGET_ALL:
            pcs = [pc for pc in pcs if pc['pc_id'] == target]
            if not pcs:
                raise ValueError(f'unknown robot: {target}')
        local = [pc for pc in pcs if pc['is_local']]
        remote = [pc for pc in pcs if not pc['is_local']]
        if action == 'stop':
            # 정지가 급하다 · 이 PC 와 다른 PC 를 한꺼번에
            futures = [_POOL.submit(self._act_one, action, pc) for pc in local + remote]
            rows = [future.result() for future in futures]
        else:
            # 다른 PC 먼저 · 이 PC RESUME 은 곧 프로그램 재시작이라 마지막에
            rows = list(_POOL.map(lambda pc: self._act_one(action, pc), remote))
            rows = [self._act_one(action, pc) for pc in local] + rows
        rows.sort(key=lambda row: _natural(row['pc_id']))
        return {'success': all(row['ok'] for row in rows), 'action': action, 'target': target or TARGET_ALL,
                'results': rows}

    def _act_one(self, action: str, pc: Mapping[str, Any]) -> Dict[str, Any]:
        base = {'pc_id': pc['pc_id'], 'display_name': pc['display_name']}
        try:
            if pc['is_local']:
                return {**base, **(self.local_stop() if action == 'stop' else self.local_resume())}
            if not pc.get('web_url'):
                return {**base, 'ok': False, 'code': 'unreachable'}
            timeout = STOP_TIMEOUT_SEC if action == 'stop' else RESUME_TIMEOUT_SEC
            answer = self._http(f"{pc['web_url']}/api/store/local/{action}", method='POST', body={},
                                timeout=timeout)
            return {**base, 'ok': bool(answer.get('ok')), 'code': str(answer.get('code') or 'error')}
        except (OSError, urllib.error.URLError, ValueError) as exc:
            return {**base, 'ok': False, 'code': 'unreachable', 'message': str(exc)}
        except Exception as exc:  # noqa: BLE001 · 한 PC 실패가 나머지 결과를 막지 않게
            return {**base, 'ok': False, 'code': 'error', 'message': str(exc)}
