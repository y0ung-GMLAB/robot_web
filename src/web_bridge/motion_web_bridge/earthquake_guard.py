"""정지 유지 · 지진 감시(USGS 목록) · 매장 화면 STOP → 긴급 정지 → 사람 RESUME 으로만 재개 · 수정 목록 H1 · H3

사용자 2026-12-07 · LA 팝업 · 「모션과 별개로 지진 경보가 울리면 모션을 중단」 · 받는 곳은 USGS 목록(①).
같은 날 바뀜(H3) · 「지진 API 는 STOP 만 · 재개는 사람 RESUME 만」 ·
매장 화면(`/store`) STOP · RESUME 과 같은 정지 상태 하나를 쓴다(둘이 꼬이지 않게).

**흐름**

    지진(정각 기준 30 초마다 USGS 목록 · 기준 안 규모 · 매장 거리) 또는 매장 화면 STOP
      → 긴급 정지(서보 끔 · 잠김)                       phase = holding · sources = 세운 쪽들
      → 유지 중 새 지진 · 다시 STOP 이면 세운 쪽만 더한다 · 잠김이 풀려 있으면 다시 잠금(재부팅 · 사람 재시작)
      → **자동 재개 없음** · 사람이 RESUME(매장 화면) · 「지진 정지 해제」(기존 화면) 을 누를 때까지
      → 프로그램 재시작 예약(잠김 해제 · 웹 서버도 다시 뜬다)   phase = resuming
      → (새 프로세스) 정지 전에 켜져 있던 서보 켜기
      → phase = idle · 재생 시작 차단 해제 → 스케줄이 초기 위치 이동 뒤 재생
    재개 중 서보 켜기 실패 · 재시작 실패 → phase = needs_check(사람 확인 · RESUME 으로 다시 시도)

**정하는 것**

- 그룹 정지 신호는 보내지 않는다 · PC 마다 각자 선다 · 그룹 정지를 보내면 시간표 재생이 「사람 그룹 정지」 로
  그 운영시간 끝까지 쉰다(수정 목록 193)
- RESUME 하나가 세운 쪽 모두를 푼다(지진 · STOP) · 사용자 2026-12-07 「RESUME 이 지진 대기도 해제」
- 유지 중에는 재생 · 초기 위치 · 그룹 준비를 막는다(`block_reason`) · 잠김이 풀린 틈에도 시작 안 함
- 이 상태 없이 긴급 정지 잠김만 있을 때(기존 화면 「긴급 정지」)도 RESUME 이 푼다 · 정지 전 서보를 몰라
  감지된 모터를 모두 켠다
- 서보 다시 켜기 · 운전 모드 끔이면 안 켬 · 스케줄 모드면 이 PC 운영시간 안일 때만(밖이면 다음 운영시간
  첫 회차가 켠다)
- 상태는 `runtime/earthquake_guard_state.json`(git 밖) · 프로그램 재시작 · 재부팅 뒤에도 이어 간다

USGS 목록은 지진 **뒤** 보통 몇 분 안에 올라온다 · 흔들리기 전에 서는 조기 경보가 아니다.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger('bridge.earthquake')

#: USGS 실시간 목록 · 1 분마다 갱신 · 규모 2.5 이상 지난 1 시간 · 그보다 작은 기준이면 전체
FEED_URL_25 = 'https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/2.5_hour.geojson'
FEED_URL_ALL = 'https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/all_hour.geojson'
USER_AGENT = 'robot-web-earthquake-guard'

#: 정각 기준 읽는 간격(초) · PC 마다 같은 시각에 읽어 같이 선다
POLL_SEC = 30.0
FETCH_TIMEOUT_SEC = 8.0
#: 마지막 성공이 이보다 오래되면 화면에 「지진 정보 확인 안 됨」
STALE_SEC = 300.0
#: 잠김이 풀려 있으면 다시 잠그는 간격
RELATCH_SEC = 5.0
#: 재시작 요청 뒤 새 프로세스가 안 뜨면 다시 요청 · 최대 횟수
RESTART_RETRY_SEC = 90.0
RESTART_MAX_TRIES = 3
#: 재시작 뒤 모터가 보일 때까지 기다리는 상한
STARTUP_WAIT_SEC = 180.0
SERVO_ON_WAIT_SEC = 15.0
#: 기억하는 지진 번호 수 · 같은 지진으로 두 번 서지 않게
SEEN_LIMIT = 200

#: 세운 쪽 · 지진 · 매장 화면 STOP · 긴급 정지 잠김만(RESUME 이 풀 때)
SOURCE_EARTHQUAKE = 'earthquake'
SOURCE_STORE = 'store'
SOURCE_LATCH = 'latch'
#: 로그 · 재생 정지 이유(H2) · 매장 화면 글자는 화면 버튼 이름 그대로
STORE_STOP_CAUSE = '매장 화면 STOP'
STORE_RESUME_BY = '매장 화면 RESUME'

PHASE_IDLE = 'idle'
PHASE_HOLDING = 'holding'
PHASE_RESUMING = 'resuming'
PHASE_NEEDS_CHECK = 'needs_check'
BLOCKING_PHASES = (PHASE_HOLDING, PHASE_RESUMING, PHASE_NEEDS_CHECK)

CONFIG_FILE = Path('config') / 'earthquake_guard.local.json'
STATE_FILE = Path('runtime') / 'earthquake_guard_state.json'


@dataclass(frozen=True)
class GuardConfig:
    enabled: bool = False
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    radius_km: float = 100.0
    min_magnitude: float = 4.0
    #: 이보다 오래된 지진은 세지 않는다(분) · 재부팅 · 재개 뒤 같은 목록으로 다시 서지 않게 ·
    #: 자동 재개 시간이 아니다(H3 · 재개는 사람 RESUME 만)
    hold_min: float = 30.0

    @property
    def hold_sec(self) -> float:
        return float(self.hold_min) * 60.0

    @property
    def located(self) -> bool:
        return self.latitude is not None and self.longitude is not None


def parse_config(payload: Any, base: Optional[GuardConfig] = None) -> GuardConfig:
    """화면 · 파일 값 → 설정 · 틀리면 ValueError(한국어)"""
    if not isinstance(payload, dict):
        raise ValueError('설정 형식이 올바르지 않습니다')
    values = asdict(base or GuardConfig())
    for key in values:
        if key in payload:
            values[key] = payload[key]

    def number(key: str, low: float, high: float, label: str, *, optional: bool = False) -> Optional[float]:
        raw = values[key]
        if raw is None or raw == '':
            if optional:
                return None
            raise ValueError(f'{label} 값이 없습니다')
        try:
            value = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{label} 값이 숫자가 아닙니다') from exc
        if not math.isfinite(value) or value < low or value > high:
            raise ValueError(f'{label} 범위 초과({low:g} ~ {high:g})')
        return value

    config = GuardConfig(
        enabled=values['enabled'] is True,
        latitude=number('latitude', -90.0, 90.0, '위도', optional=True),
        longitude=number('longitude', -180.0, 180.0, '경도', optional=True),
        radius_km=number('radius_km', 1.0, 2000.0, '반경(km)'),
        min_magnitude=number('min_magnitude', 0.0, 10.0, '최소 규모'),
        hold_min=number('hold_min', 1.0, 240.0, '지진 유효 시간(분)'),
    )
    if config.enabled and not config.located:
        raise ValueError('감시를 켜려면 매장 위도 · 경도가 필요합니다')
    return config


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """두 지점 거리(km) · 진앙 기준 · 지구 평균 반지름"""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0088 * math.asin(min(1.0, math.sqrt(a)))


def feed_url(config: GuardConfig) -> str:
    return FEED_URL_25 if config.min_magnitude >= 2.5 else FEED_URL_ALL


def qualifying_events(feed: Any, config: GuardConfig, now: float) -> List[Dict[str, Any]]:
    """목록에서 기준 안 지진 · 유효 시간보다 오래된 것은 뺀다(재개 뒤 같은 지진으로 다시 서지 않게)"""
    if not config.located or not isinstance(feed, dict):
        return []
    found = []
    for feature in feed.get('features') or []:
        if not isinstance(feature, dict):
            continue
        props = feature.get('properties') or {}
        coords = (feature.get('geometry') or {}).get('coordinates') or []
        try:
            mag = float(props.get('mag'))
            origin = float(props.get('time')) / 1000.0
            lon, lat = float(coords[0]), float(coords[1])
        except (TypeError, ValueError, IndexError):
            continue
        if origin < now - config.hold_sec or origin > now + 600.0:
            continue
        km = distance_km(config.latitude, config.longitude, lat, lon)
        if mag < config.min_magnitude or km > config.radius_km:
            continue
        found.append({
            'id': str(feature.get('id') or props.get('code') or f'{origin:.0f}'),
            'mag': round(mag, 1),
            'km': round(km, 1),
            'place': str(props.get('place') or ''),
            'origin': origin,
        })
    found.sort(key=lambda event: event['origin'])
    return found


def fetch_feed(url: str, timeout: float = FETCH_TIMEOUT_SEC) -> Dict[str, Any]:
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8'))


def next_poll_at(now: float) -> float:
    """다음 정각 기준 읽을 시각 · PC 마다 같은 시각"""
    return (math.floor(now / POLL_SEC) + 1) * POLL_SEC


def clock_text(unix: float) -> str:
    return time.strftime('%H:%M', time.localtime(unix)) if unix else '-'


def event_text(event: Dict[str, Any]) -> str:
    place = f' · {event["place"]}' if event.get('place') else ''
    return f'M{event.get("mag")} · {event.get("km")} km{place} · {clock_text(float(event.get("origin") or 0))} 발생'


def stop_cause(events: List[Dict[str, Any]], test: bool = False) -> str:
    """긴급 정지 이유 한 줄 · 로그 「재생 정지 · 지진 M4.6 · 42.0 km」 · 시험이면 「지진 시험」 · H2"""
    if test:
        return '지진 시험'
    parts = [f'M{event.get("mag")} · {event.get("km")} km' for event in events[:2]]
    return '지진 ' + ' / '.join(parts) if parts else '지진'


def event_target(event_type: str) -> str:
    """모터 동작 로그 대상 칸 · 지진 · 매장 화면 · 해제 · 재개는 정지 유지"""
    if str(event_type).startswith('earthquake'):
        return '지진 감시'
    if str(event_type).startswith('store'):
        return '매장 화면'
    return '정지 유지'


def _sources(state: Dict[str, Any]) -> List[str]:
    """세운 쪽 목록 · 알 수 없는 값은 버린다"""
    known = (SOURCE_EARTHQUAKE, SOURCE_STORE, SOURCE_LATCH)
    return [str(item) for item in (state.get('sources') or []) if str(item) in known]


class EarthquakeGuard:
    """PC 하나의 지진 감시 · 상태 기계는 `tick` 하나 · 따로 스레드가 1 초마다 부른다"""

    def __init__(
        self,
        *,
        workspace_root: Path,
        emergency_stop: Callable[[str], Any],
        safety_status: Callable[[], Dict[str, Any]],
        motors: Callable[[], List[Dict[str, Any]]],
        ac_servo_on: Callable[[int], Dict[str, Any]],
        dynamixel_torque_on: Callable[[List[int]], Dict[str, Any]],
        restart_program: Callable[[], Dict[str, Any]],
        run_mode: Callable[[], str],
        window_open: Callable[[], bool],
        record_event: Callable[[str, str, Dict[str, Any]], None],
        playing: Callable[[], bool] = lambda: False,
        fetch: Callable[[str], Dict[str, Any]] = fetch_feed,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._root = Path(workspace_root)
        self._emergency_stop = emergency_stop
        self._safety_status = safety_status
        self._motors = motors
        self._ac_servo_on = ac_servo_on
        self._dynamixel_torque_on = dynamixel_torque_on
        self._restart_program = restart_program
        self._run_mode = run_mode
        self._window_open = window_open
        self._record = record_event
        # 재생이 도는가(초기 위치 이동 포함) · 재개 뒤 첫 재생이 시작되면 대기 표시를 지운다 · H5
        self._playing = playing
        self._fetch = fetch
        self._clock = clock
        self._sleep = sleep
        # 상태를 바꾸는 쪽(감시 스레드 · 해제 · 시험 · 설정)만 잡는다 · 서보 켜기 확인으로 오래 쥘 수 있다
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._config = self._load_config()
        self._state = self._load_state()
        # 읽는 쪽(화면 상태 · 재생 문)은 잠그지 않고 이 사본을 본다 · 참조 바꿔 끼우기는 한 번에 된다
        self._public: Dict[str, Any] = dict(self._state)
        # 이 프로세스에서만 쓰는 값 · 재시작 뒤 새로 센다
        self._next_poll = 0.0
        self._relatch_at = 0.0
        self._resume_seen_at = 0.0
        self._last_ok = 0.0
        self._last_error = ''
        self._fetching_since = 0.0

    # ------------------------------------------------------------------ 파일

    def _config_path(self) -> Path:
        return self._root / CONFIG_FILE

    def _state_path(self) -> Path:
        return self._root / STATE_FILE

    def _load_config(self) -> GuardConfig:
        try:
            return parse_config(json.loads(self._config_path().read_text(encoding='utf-8')))
        except FileNotFoundError:
            return GuardConfig()
        except (OSError, ValueError) as exc:
            logger.error('지진 감시 설정 읽기 실패 · 감시 꺼짐 · %s', exc)
            return GuardConfig()

    def _load_state(self) -> Dict[str, Any]:
        try:
            state = json.loads(self._state_path().read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {'phase': PHASE_IDLE, 'seen': []}
        except (OSError, ValueError) as exc:
            # 대기 중이었을 수 있다 · 모르면 사람 확인으로 둔다(멋대로 재개하지 않음)
            logger.error('지진 감시 상태 읽기 실패 · 사람 확인으로 둠 · %s', exc)
            return {'phase': PHASE_NEEDS_CHECK, 'seen': [], 'note': f'지진 감시 상태 파일 읽기 실패: {exc}'}
        if not isinstance(state, dict) or state.get('phase') not in (PHASE_IDLE, *BLOCKING_PHASES):
            return {'phase': PHASE_NEEDS_CHECK, 'seen': [], 'note': '지진 감시 상태 파일 형식 오류'}
        state.setdefault('seen', [])
        if state.get('phase') in BLOCKING_PHASES and not state.get('sources'):
            # H1 상태 파일 · 세운 쪽 칸이 없다 · 지진만 세웠다
            state['sources'] = [SOURCE_EARTHQUAKE]
        return state

    def _save_state(self) -> None:
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=1), encoding='utf-8')
        tmp.replace(path)
        self._public = dict(self._state)

    # ------------------------------------------------------------------ 밖에서 부르는 것

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name='earthquake-guard', daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()

    def config(self) -> GuardConfig:
        return self._config

    def set_config(self, payload: Any) -> Dict[str, Any]:
        config = parse_config(payload, self._config)
        path = self._config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(config), ensure_ascii=False, indent=1), encoding='utf-8')
        with self._lock:
            self._config = config
            self._next_poll = 0.0
        self._record('earthquake_guard_config', '지진 감시 설정 저장', asdict(config))
        return self.status()

    def block_reason(self) -> str:
        """재생 · 초기 위치 · 그룹 준비 문 · 유지 중이면 사유"""
        public = self._public
        phase = public.get('phase')
        if phase == PHASE_HOLDING:
            if SOURCE_EARTHQUAKE in _sources(public):
                return '지진 감지로 긴급 정지 중입니다. 매장 화면 RESUME 또는 「지진 정지 해제」 시 재개'
            return '매장 화면 STOP 으로 긴급 정지 중입니다. 매장 화면 RESUME 시 재개'
        if phase == PHASE_RESUMING:
            return '정지 해제 · 재개 준비 중입니다(프로그램 재시작 · 서보 ON)'
        if phase == PHASE_NEEDS_CHECK:
            return '정지 후 재개 실패 · 모터 상태 확인 후 매장 화면 RESUME 또는 「지진 정지 해제」 필요'
        return ''

    def status(self) -> Dict[str, Any]:
        state = self._public
        config = self._config
        last_ok = self._last_ok
        last_error = self._last_error
        now = self._clock()
        stale = bool(config.enabled and (not last_ok or now - last_ok > STALE_SEC))
        phase = state.get('phase') or PHASE_IDLE
        return {
            'config': asdict(config),
            'phase': phase,
            # 세운 쪽 · earthquake · store · latch · 유지 중일 때만
            'sources': _sources(state) if phase != PHASE_IDLE else [],
            'stopped_at': float(state.get('stopped_at') or 0.0),
            'events': list(state.get('events') or [])[-5:],
            # 화면 글 · 시각은 이 PC 시간대 · 원격 화면에서도 같은 글
            'events_text': ' / '.join(event_text(event) for event in list(state.get('events') or [])[-3:]),
            'note': str(state.get('note') or ''),
            'test': bool(state.get('test')),
            # 재개를 마치고 아직 재생이 시작되지 않았다(다음 회차 대기) · 시각 · 0 = 아님 · 매장 화면 WAITING · H5
            'resumed_at': float(state.get('resumed_at') or 0.0) if phase == PHASE_IDLE else 0.0,
            'last_ok': last_ok,
            'last_error': last_error,
            'stale': stale,
            'message': self.block_reason(),
        }

    def resume(self, by: str = STORE_RESUME_BY) -> Dict[str, Any]:
        """사람 RESUME · 세운 쪽 모두 풀고 재개 순서로(프로그램 재시작 → 서보 ON) · 알람 확인 없이

        유지 상태가 없어도 긴급 정지 잠김이면(기존 화면 「긴급 정지」) 같은 길로 푼다 · 정지 전 서보를 모르므로
        감지된 모터를 모두 켠다. 재시작 · 서보 켜기는 감시 스레드가 다음 틱에 한다 · 여기서 기다리지 않는다.
        """
        with self._lock:
            phase = self._state.get('phase')
            now = self._clock()
            if phase in BLOCKING_PHASES:
                sources = _sources(self._state)
                self._record('hold_release', f'정지 해제 · {by}', {'phase': phase, 'sources': sources})
                self._mark_resuming(now, reason=by)
                return {'success': True, 'resumed': True, 'message': '정지를 해제합니다. 프로그램 재시작 후 서보 ON',
                        **self.status()}
            if (self._safety_status() or {}).get('emergency_latched'):
                self._state.update({
                    'phase': PHASE_HOLDING,
                    'sources': [SOURCE_LATCH],
                    'stopped_at': now,
                    'restore': self._detected_axes(),
                    'events': [],
                    'test': False,
                })
                self._record('hold_release', f'긴급 정지 잠김 해제 · {by}', {'sources': [SOURCE_LATCH]})
                self._mark_resuming(now, reason=by)
                return {'success': True, 'resumed': True, 'message': '긴급 정지를 해제합니다. 프로그램 재시작 후 서보 ON',
                        **self.status()}
        return {'success': True, 'resumed': False, 'message': '정지 상태가 아닙니다', **self.status()}

    def release(self) -> Dict[str, Any]:
        """기존 화면 「지진 정지 해제」 · 매장 화면 RESUME 과 같다"""
        return self.resume(by='「지진 정지 해제」')

    def store_stop(self, cause: str = STORE_STOP_CAUSE) -> Dict[str, Any]:
        """매장 화면 STOP · 긴급 정지 + 유지(사람 RESUME 까지) · 이미 유지 중이어도 정지는 다시 보낸다"""
        cause = cause or STORE_STOP_CAUSE
        with self._lock:
            self._hold(self._clock(), SOURCE_STORE, cause=cause)
            self._record('store_stop', f'{cause} · 긴급 정지 · RESUME 까지 유지', {})
        return {'success': True, 'message': '긴급 정지했습니다', **self.status()}

    def simulate(self, hold_sec: Optional[float] = None) -> Dict[str, Any]:
        """현장 시험 · 가짜 지진 하나로 같은 길(긴급 정지 → 유지 → 사람 RESUME) · `hold_sec` 는 옛 호출용 · 쓰지 않음"""
        now = self._clock()
        event = {'id': f'test-{int(now)}', 'mag': 0.0, 'km': 0.0, 'place': '시험', 'origin': now}
        with self._lock:
            self._trigger(now, [event], test=True)
        return {'success': True, 'message': '시험 지진 정지 · RESUME 시 재개', **self.status()}

    # ------------------------------------------------------------------ 상태 기계

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 · 감시가 죽으면 안 된다
                logger.exception('지진 감시 오류')
            self._stop.wait(1.0)

    def tick(self) -> None:
        now = self._clock()
        if self._config.enabled and now >= self._next_poll:
            self._next_poll = next_poll_at(now)
            self._poll(now)
        with self._lock:
            phase = self._state.get('phase')
            if phase == PHASE_HOLDING:
                self._tick_holding(now)
            elif phase == PHASE_RESUMING:
                self._tick_resuming(now)
            elif self._state.get('resumed_at'):
                self._tick_waiting()

    def _tick_waiting(self) -> None:
        """재개 뒤 다음 회차 대기 · 재생(초기 위치 이동 포함)이 시작되면 대기 표시를 지운다 · H5"""
        try:
            playing = bool(self._playing())
        except Exception:  # noqa: BLE001 · 못 읽으면 다음 틱에
            return
        if playing:
            self._state.pop('resumed_at', None)
            self._save_state()

    def _poll(self, now: float) -> None:
        try:
            feed = self._fetch(feed_url(self._config))
        except Exception as exc:  # noqa: BLE001 · 망 · 형식 오류 모두 · 다음 차례에 다시
            with self._lock:
                if str(exc) != self._last_error:
                    logger.warning('지진 목록 읽기 실패 · %s', exc)
                self._last_error = str(exc)
            return
        events = qualifying_events(feed, self._config, now)
        with self._lock:
            self._last_ok = now
            self._last_error = ''
            seen = set(self._state.get('seen') or [])
            fresh = [event for event in events if event['id'] not in seen]
            if fresh:
                self._trigger(now, fresh)

    def _trigger(self, now: float, events: List[Dict[str, Any]], *, test: bool = False) -> None:
        state = self._state
        again = state.get('phase') in BLOCKING_PHASES
        seen = list(state.get('seen') or []) + [event['id'] for event in events]
        state['seen'] = seen[-SEEN_LIMIT:]
        if not again:
            state['events'] = []
        state['events'] = (list(state.get('events') or []) + events)[-20:]
        text = ' / '.join(event_text(event) for event in events)
        # 정지가 제일 급하다 · 기록보다 먼저 · 이유는 로그 「재생 정지 · 지진 M4.6 · 42.0 km」 · H2
        self._hold(now, SOURCE_EARTHQUAKE, cause=stop_cause(events, test), note=text, test=test)
        if again:
            self._record('earthquake_again', f'지진 추가 감지 · 정지 유지 · {text}', {'events': events})
            return
        title = '지진 시험 정지' if test else '지진 감지 · 긴급 정지'
        self._record('earthquake_stop', f'{title} · {text} · RESUME 까지 유지',
                     {'events': events, 'restore': state.get('restore'), 'test': test})

    def _hold(self, now: float, source: str, *, cause: str, note: str = '', test: bool = False) -> None:
        """유지로 · 세운 쪽 더하기 · 처음이면 켜져 있던 서보 기억 · 재개 중 · 확인 중이었으면 다시 유지 · 긴급 정지"""
        state = self._state
        # 다시 섰다 · 지난 재개의 대기 표시는 끝 · H5
        state.pop('resumed_at', None)
        if state.get('phase') not in BLOCKING_PHASES:
            state.update({
                'phase': PHASE_HOLDING,
                'sources': [],
                'stopped_at': now,
                'restore': self._servos_on_now(),
                'test': False,
                'restart_tries': 0,
                'restart_requested_at': 0.0,
            })
            if source != SOURCE_EARTHQUAKE:
                state['events'] = []
        else:
            # 재개 중이었다 · 재시작 뒤 새 프로세스가 다시 잠근다(유지) · 확인 중도 다시 유지
            state['phase'] = PHASE_HOLDING
        if test:
            state['test'] = True
        sources = _sources(state)
        if source not in sources:
            sources.append(source)
        state['sources'] = sources
        state['note'] = note or cause
        self._save_state()
        try:
            self._emergency_stop(cause)
        except Exception:  # noqa: BLE001 · 다음 틱에 다시 잠근다(_tick_holding)
            logger.exception('긴급 정지 요청 실패 · %s', cause)
        self._relatch_at = now + RELATCH_SEC

    def _tick_holding(self, now: float) -> None:
        """유지 중 · 잠김이 풀려 있으면 다시 잠근다(재부팅 · 사람 재시작) · 자동 재개 없음(H3)"""
        safety = self._safety_status() or {}
        if safety and not safety.get('emergency_latched') and now >= self._relatch_at:
            self._relatch_at = now + RELATCH_SEC
            try:
                self._emergency_stop('정지 유지 중 다시 잠금')
            except Exception:  # noqa: BLE001
                logger.exception('정지 유지 중 다시 잠그기 실패')

    def _mark_resuming(self, now: float, *, reason: str) -> None:
        self._state.update({
            'phase': PHASE_RESUMING,
            'note': reason,
            'restart_tries': 0,
            'restart_requested_at': 0.0,
        })
        self._save_state()
        self._resume_seen_at = now

    def _tick_resuming(self, now: float) -> None:
        safety = self._safety_status() or {}
        if not self._resume_seen_at:
            self._resume_seen_at = now
        if safety.get('emergency_latched'):
            requested = float(self._state.get('restart_requested_at') or 0.0)
            tries = int(self._state.get('restart_tries') or 0)
            if requested and now - requested < RESTART_RETRY_SEC:
                return
            if tries >= RESTART_MAX_TRIES:
                self._needs_check('프로그램 재시작 후에도 긴급 정지 잠김 유지')
                return
            self._state['restart_tries'] = tries + 1
            self._state['restart_requested_at'] = now
            self._save_state()
            self._record('hold_restart', f'정지 해제 · 프로그램 재시작 요청({tries + 1}회)', {})
            try:
                result = self._restart_program() or {}
            except Exception as exc:  # noqa: BLE001
                result = {'success': False, 'message': str(exc)}
            if result.get('success') is False:
                logger.warning('정지 해제 · 프로그램 재시작 요청 실패 · %s', result.get('message'))
            return
        # 잠김 없음 · 새 프로세스(재시작 뒤)이거나 잠근 적이 없다 · 모터가 보일 때까지 기다린다
        if not safety or self._alarm_axes() is None:
            if now - self._resume_seen_at > STARTUP_WAIT_SEC:
                self._needs_check('재개 중 모터 상태 확인 불가')
            return
        problem = self._restore_servos()
        if problem:
            self._needs_check(problem)
            return
        sources = _sources(self._state)
        # 재개 끝 · 첫 재생 전까지 매장 화면 WAITING(다음 회차 대기) · H5
        self._state.update({'phase': PHASE_IDLE, 'sources': [], 'note': '', 'restore': {}, 'test': False, 'events': [],
                            'resumed_at': now})
        self._save_state()
        self._record('hold_resume', '정지 해제 · 재생 재개(스케줄이 초기 위치 이동 후 재생)', {'sources': sources})

    def _needs_check(self, note: str) -> None:
        self._state.update({'phase': PHASE_NEEDS_CHECK, 'note': note})
        self._save_state()
        self._record('hold_needs_check', f'정지 해제 · 재개 실패 · {note}', {})

    # ------------------------------------------------------------------ 모터

    def _detected(self) -> List[Dict[str, Any]]:
        return [
            motor for motor in (self._motors() or [])
            if isinstance(motor, dict) and str(motor.get('state') or '') == 'detected'
            and motor.get('controller_index') is not None
        ]

    def _alarm_axes(self) -> Optional[List[int]]:
        """알람 모터 번호 · 감지된 모터가 없으면 None"""
        motors = self._detected()
        if not motors:
            return None
        return sorted(
            int(motor['controller_index']) for motor in motors
            if motor.get('fault') or int(motor.get('errorcode') or 0)
        )

    def _servos_on_now(self) -> Dict[str, List[int]]:
        from . import motor_config_rules  # noqa: PLC0415 · 순환 import 피함

        ac, dxl = [], []
        for motor in self._detected():
            if motor.get('servo_on') is not True:
                continue
            axis = int(motor['controller_index'])
            if motor_config_rules.is_ac_servo_motor(motor):
                ac.append(axis)
            elif motor_config_rules.is_dynamixel_motor(motor):
                dxl.append(axis)
        return {'ac_servo': sorted(ac), 'dynamixel': sorted(dxl)}

    def _detected_axes(self) -> Dict[str, List[int]]:
        """감지된 모터 전부 · 종류별 · 긴급 정지 잠김만 있을 때 RESUME 이 켤 대상"""
        from . import motor_config_rules  # noqa: PLC0415 · 순환 import 피함

        ac, dxl = [], []
        for motor in self._detected():
            axis = int(motor['controller_index'])
            if motor_config_rules.is_ac_servo_motor(motor):
                ac.append(axis)
            elif motor_config_rules.is_dynamixel_motor(motor):
                dxl.append(axis)
        return {'ac_servo': sorted(ac), 'dynamixel': sorted(dxl)}

    def _restore_servos(self) -> str:
        """정지 전에 켜져 있던 서보만 다시 켠다 · '' = 됨(켤 것 없음 포함) · 아니면 이유"""
        restore = self._state.get('restore') or {}
        ac = [int(axis) for axis in restore.get('ac_servo') or []]
        dxl = [int(axis) for axis in restore.get('dynamixel') or []]
        if not ac and not dxl:
            return ''
        mode = str(self._run_mode() or '')
        if mode == 'off' or (mode == 'schedule' and not self._window_open()):
            # 끔 모드 · 운영시간 밖 · 켜지 않는다(다음 운영시간 첫 회차가 켠다)
            self._record('hold_resume_servo_skip',
                         f'정지 해제 · 서보 ON 생략(운전 모드 {mode or "-"} · 운영시간 밖이면 다음 운영시간에 ON)', {})
            return ''
        on_now = set(self._servos_on_now()['ac_servo']) | set(self._servos_on_now()['dynamixel'])
        for axis in ac:
            if axis in on_now:
                continue
            reply = self._ac_servo_on(axis) or {}
            if reply.get('success') is False:
                return f'{axis}번 모터 서보 ON 실패: {reply.get("message") or ""}'
        dxl_off = [axis for axis in dxl if axis not in on_now]
        if dxl_off:
            reply = self._dynamixel_torque_on(dxl_off) or {}
            if reply.get('success') is False:
                return f'다이나믹셀 토크 ON 실패: {reply.get("message") or ""}'
        wanted = set(ac) | set(dxl)
        deadline = self._clock() + SERVO_ON_WAIT_SEC
        while True:
            now_on = self._servos_on_now()
            if wanted <= set(now_on['ac_servo']) | set(now_on['dynamixel']):
                return ''
            if self._clock() >= deadline:
                missing = sorted(wanted - set(now_on['ac_servo']) - set(now_on['dynamixel']))
                return f'서보 ON 확인 실패 · 모터 {", ".join(map(str, missing))}번'
            self._sleep(0.5)
