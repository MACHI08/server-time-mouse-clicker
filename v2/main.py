import ctypes
import json
import socket
import struct
import threading
import time
import tkinter as tk
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from statistics import median
from tkinter import ttk
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


# 확인하려는 서버 주소로 변경하세요.
SERVER_URL = "https://store.frommyarti.com/"

# 프로그램 버전
APP_VERSION = "2.5.0"

# 예약 좌클릭 설정입니다. 빈 시각은 예약 기능을 비활성화합니다.
# 입력 예시: "2026-07-30 12:00:00.000"
TARGET_CLICK_TIME = "2026-07-30 12:00:00.000"
CLICK_MAX_LATE_SECONDS = 2
CLICK_NOT_BEFORE_MS = 0
MAX_SYNC_AGE_SECONDS = 60

# 프로그램에서 변경한 목표시각을 저장할 파일
SETTINGS_PATH = Path(__file__).with_name("settings.json")

# 서버 시간 재동기화 간격(초)과 한 번에 측정할 횟수
SYNC_INTERVAL_SECONDS = 10
SYNC_SAMPLE_COUNT = 12
SITE_PHASE_HISTORY_SIZE = 5
SITE_PHASE_MAX_RANGE_MS = 500
HTTP_RELIABLE_LATENCY_MARGIN_MS = 100

# PC 시계의 밀리초 오차를 자동 보정할 NTP 설정
NTP_SERVERS = (
    "time.google.com",
    "time.cloudflare.com",
    "time.windows.com",
    "pool.ntp.org",
)
NTP_SAMPLE_COUNT = len(NTP_SERVERS)
NTP_TIMEOUT_SECONDS = 1
NTP_EPOCH_DELTA = 2_208_988_800

# 화면 시간 갱신 간격(밀리초)
DISPLAY_INTERVAL_MS = 10


TARGET_PART_NAMES = (
    "year",
    "month",
    "day",
    "hour",
    "minute",
    "second",
    "millisecond",
)


def target_parts_from_text(target_text):
    target = datetime.strptime(target_text, "%Y-%m-%d %H:%M:%S.%f")
    return {
        "year": str(target.year),
        "month": f"{target.month:02d}",
        "day": f"{target.day:02d}",
        "hour": f"{target.hour:02d}",
        "minute": f"{target.minute:02d}",
        "second": f"{target.second:02d}",
        "millisecond": f"{target.microsecond // 1000:03d}",
    }


def target_text_from_parts(parts):
    millisecond = int(parts["millisecond"])
    if not 0 <= millisecond <= 999:
        raise ValueError("millisecond out of range")

    target = datetime(
        int(parts["year"]),
        int(parts["month"]),
        int(parts["day"]),
        int(parts["hour"]),
        int(parts["minute"]),
        int(parts["second"]),
        millisecond * 1000,
    )
    return target.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def normalize_server_url(url):
    normalized_url = url.strip()
    parsed_url = urlparse(normalized_url)
    if (
        parsed_url.scheme not in ("http", "https")
        or not parsed_url.netloc
    ):
        raise ValueError("http 또는 https 주소를 입력하세요.")
    return normalized_url


def load_settings():
    default_parts = target_parts_from_text(TARGET_CLICK_TIME)
    try:
        saved = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        saved = {}

    try:
        saved_parts = {
            name: str(saved[name]).strip()
            for name in TARGET_PART_NAMES
        }
        target_parts = target_parts_from_text(
            target_text_from_parts(saved_parts)
        )
    except (
        KeyError,
        OverflowError,
        TypeError,
        ValueError,
    ):
        target_parts = default_parts

    try:
        target_url = normalize_server_url(
            str(saved.get("target_url", SERVER_URL))
        )
    except (TypeError, ValueError):
        target_url = SERVER_URL
    return target_parts, target_url


def save_settings(parts, target_url):
    settings = {
        "target_url": normalize_server_url(target_url),
        **parts,
    }
    SETTINGS_PATH.write_text(
        json.dumps(settings, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def get_cursor_position():
    point = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
        return None
    return point.x, point.y


# SendInput reports whether Windows accepted the input events; it does not
# confirm that the application or website acted on them.
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

class INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]

class INPUT(ctypes.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("type", wintypes.DWORD), ("data", INPUTUNION)]

def click_current_position(expected_window=None):
    position = get_cursor_position()
    if position is None:
        raise OSError("현재 마우스 좌표를 읽지 못했습니다.")
    user32 = ctypes.windll.user32
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    events = (INPUT * 2)(INPUT(type=0, mi=MOUSEINPUT(0, 0, 0, 2, 0, 0)),
                         INPUT(type=0, mi=MOUSEINPUT(0, 0, 0, 4, 0, 0)))
    sent_at = time.monotonic_ns()
    sent = user32.SendInput(2, events, ctypes.sizeof(INPUT))
    if sent != 2:
        # Attempt to release the button if only the down event was accepted.
        if sent == 1:
            user32.SendInput(1, ctypes.byref(events[1]), ctypes.sizeof(INPUT))
        raise OSError(f"Windows 입력 전송 실패 ({sent}/2). 권한 수준을 확인하세요.")
    return (*position, sent_at)


class ScheduledLeftClick:
    def __init__(self, clock, target_text, click_action):
        self.clock = clock
        self.click_action = click_action
        self._lock = threading.Lock()
        self._generation = 0
        self.target_utc = None
        self.completed = True
        self.triggered = False
        self.status = "좌클릭 예약: 비활성"
        # Saved values populate the form but never arm a click on startup.
        self.expected_window = None
        self.delay_ms = CLICK_NOT_BEFORE_MS
        self.mode = "ntp"

    def arm(self, target_text, expected_window=None, delay_ms=CLICK_NOT_BEFORE_MS, mode="ntp"):
        target_text = target_text.strip()
        if not target_text:
            with self._lock:
                self._generation += 1
                self.target_utc = None
                self.completed = True
                self.triggered = False
                self.status = "좌클릭 예약: 비활성"
            return True

        try:
            local_target = datetime.strptime(
                target_text,
                "%Y-%m-%d %H:%M:%S.%f",
            )
        except ValueError:
            with self._lock:
                self._generation += 1
                self.target_utc = None
                self.completed = True
                self.triggered = False
                self.status = (
                    "좌클릭 예약 오류: YYYY-MM-DD HH:MM:SS.mmm 형식 필요"
                )
            return False

        local_timezone = datetime.now().astimezone().tzinfo
        target_utc = local_target.replace(
            tzinfo=local_timezone
        ).astimezone(timezone.utc)

        server_utc, status, _ = self.clock.snapshot(mode)
        if server_utc is None:
            self.reject("예약 실패: 신뢰할 수 있는 시간 동기화가 필요합니다.")
            return False
        if target_utc <= server_utc:
            self.reject("예약 실패: 목표 시각은 현재보다 미래여야 합니다.")
            return False
        with self._lock:
            self._generation += 1
            self.expected_window = expected_window
            self.delay_ms = delay_ms
            self.mode = mode
            self.target_utc = target_utc
            self.completed = False
            self.triggered = False
            self.status = (
                f"예약 중: {target_text} +{delay_ms}ms | 실행 시 현재 커서 위치 클릭"
            )
        return True

    def reject(self, status):
        with self._lock:
            self._generation += 1
            self.target_utc = None
            self.completed = True
            self.triggered = False
            self.status = status

    def check(self):
        with self._lock:
            if self.completed or self.target_utc is None:
                return None
            target_utc = self.target_utc
            generation = self._generation
            delay_ms = self.delay_ms
            mode = self.mode

        server_utc, _, _ = self.clock.snapshot(mode)
        if server_utc is None:
            with self._lock:
                if generation == self._generation:
                    self.completed = True
                    self.status = "예약 취소: 시간 동기화가 만료되었거나 실패했습니다."
            return None

        remaining_seconds = (target_utc - server_utc).total_seconds()
        safe_remaining_seconds = (
            remaining_seconds + delay_ms / 1000
        )
        if safe_remaining_seconds > 0:
            return safe_remaining_seconds

        if -remaining_seconds > CLICK_MAX_LATE_SECONDS:
            with self._lock:
                if generation == self._generation:
                    self.completed = True
                    self.status = (
                        "좌클릭 예약 취소: 목표 시각이 이미 지났습니다."
                    )
            return None

        # Hold the lock through input submission so cancel/rearm cannot race
        # with an already-claimed click.
        with self._lock:
            if generation != self._generation or self.completed:
                return None
            self.completed = True
            try:
                x, y, sent_at = self.click_action(self.expected_window)
                self.triggered = True
                measured_at = time.monotonic_ns()
                actual, _, _ = self.clock.snapshot(mode)
                delta = ((actual - target_utc).total_seconds() - (measured_at - sent_at) / 1e9) * 1000 if actual else None
                suffix = f" | 전송 시작: 목표 대비 약 {delta:+.1f}ms" if delta is not None else ""
                self.status = f"입력 전송 완료: ({x}, {y}){suffix}"
            except OSError as error:
                self.status = f"입력 전송 실패: {error}"

        try:
            with Path(__file__).with_name("click-history.log").open("a", encoding="utf-8") as log:
                log.write(f"{datetime.now().astimezone().isoformat(timespec='milliseconds')} | 기준={mode} | 목표={target_utc.isoformat()} | 지연={delay_ms}ms | {self.status}\n")
        except OSError:
            pass
        return None

    def run(self, should_run):
        while should_run():
            remaining_seconds = self.check()

            if remaining_seconds is None:
                time.sleep(0.02)
            elif remaining_seconds > 1:
                time.sleep(min(0.1, remaining_seconds - 0.5))
            elif remaining_seconds > 0.004:
                time.sleep(min(0.002, remaining_seconds - 0.003))
            else:
                # Brief final spin, bounded to the last 4ms.
                pass


class ServerClock:
    def __init__(self, url):
        self.url = url
        self._lock = threading.Lock()
        self._url_generation = 0
        self._server_utc = None
        self._synced_monotonic = None
        self._latency_ms = None
        self._ntp_offset_seconds = None
        self._site_phase_seconds = 0.0
        self._site_phase_history = []
        self._status = "시간 동기화 대기 중"
        self._last_ntp_monotonic = None
        self._anchor_wall_seconds = None
        self._site_valid_at = None
        self._site_width_ms = None
        self._site_status = "사이트 추정 대기 중"

    def set_url(self, url):
        with self._lock:
            self.url = url
            self._url_generation += 1
            self._server_utc = None
            self._synced_monotonic = None
            self._latency_ms = None
            self._site_phase_seconds = 0.0
            self._site_phase_history = []
            self._site_valid_at = None
            self._site_status = "사이트 추정 대기 중"
            self._status = "새 대상 서버 동기화 대기 중"

    def get_url(self):
        with self._lock:
            return self.url

    def _fetch_ntp_sample(self, ntp_server):
        packet = bytearray(b"\x23" + 47 * b"\0")
        transmit = time.time() + NTP_EPOCH_DELTA
        sec = int(transmit)
        fraction = int((transmit - sec) * 2**32)
        struct.pack_into("!II", packet, 40, sec, fraction)

        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(NTP_TIMEOUT_SECONDS)
            started = time.time()
            client.sendto(packet, (ntp_server, 123))
            data, _ = client.recvfrom(48)
            finished = time.time()

        if len(data) < 48:
            raise ValueError("NTP 응답 길이가 올바르지 않습니다.")

        if data[0] >> 6 == 3 or (data[0] & 7) != 4 or not 1 <= data[1] <= 15:
            raise ValueError("NTP 서버 응답 상태가 올바르지 않습니다.")
        if data[24:32] != packet[40:48]:
            raise ValueError("NTP 응답이 요청과 일치하지 않습니다.")
        values = struct.unpack("!12I", data[:48])
        received = (
            values[8] - NTP_EPOCH_DELTA + values[9] / 2**32
        )
        transmitted = (
            values[10] - NTP_EPOCH_DELTA + values[11] / 2**32
        )
        offset_seconds = (
            (received - started) + (transmitted - finished)
        ) / 2
        network_delay_seconds = (
            (finished - started) - (transmitted - received)
        )

        return {
            "server": ntp_server,
            "offset_seconds": offset_seconds,
            "delay_seconds": max(0.0, network_delay_seconds),
        }

    def _fetch_sample(self, target_url):
        started_wall_ns = time.time_ns()
        started_monotonic_ns = time.perf_counter_ns()

        request = Request(
            target_url,
            method="HEAD",
            headers={
                "User-Agent": "Mozilla/5.0 ServerTimeViewer/1.0",
                "Cache-Control": "no-cache",
            },
        )
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            if error.code not in (405, 501):
                raise
            request = Request(
                target_url,
                method="GET",
                headers={
                    "User-Agent": "Mozilla/5.0 ServerTimeViewer/1.0",
                    "Cache-Control": "no-cache",
                    "Range": "bytes=0-0",
                },
            )
            response = urlopen(request, timeout=5)

        with response:
            date_header = response.headers.get("Date")
            age_header = response.headers.get("Age", "0")
            if age_header.isdigit() and int(age_header) > 0:
                raise ValueError("캐시된 응답 시간은 사용할 수 없습니다.")

        finished_monotonic_ns = time.perf_counter_ns()
        finished_wall_ns = time.time_ns()
        if abs((finished_wall_ns - started_wall_ns) - (finished_monotonic_ns - started_monotonic_ns)) > 50_000_000:
            raise ValueError("측정 중 PC 시계가 변경되었습니다.")
        if not date_header:
            raise ValueError("응답에 Date 헤더가 없습니다.")

        server_utc = parsedate_to_datetime(date_header)
        if server_utc.tzinfo is None:
            server_utc = server_utc.replace(tzinfo=timezone.utc)
        else:
            server_utc = server_utc.astimezone(timezone.utc)

        return {
            "server_second": int(server_utc.timestamp()),
            "started_wall_ns": started_wall_ns,
            "midpoint_wall_ns": (
                started_wall_ns + finished_wall_ns
            ) // 2,
            "latency_ns": finished_monotonic_ns - started_monotonic_ns,
            "finished_wall_ns": finished_wall_ns,
            "finished_monotonic_ns": finished_monotonic_ns,
        }

    def _estimate_site_phase(self, samples, ntp_offset_seconds):
        # Each Date value gives an interval, not a millisecond timestamp.
        # Assume Date is generated during the request and truncated to seconds.
        # This is conditional on no proxy/cache skew and is not a guaranteed bound.
        if len(samples) < 5 or len({x["server_second"] for x in samples}) < 2:
            return None, None
        low = max(x["server_second"] - (x["finished_wall_ns"] / 1e9 + ntp_offset_seconds) for x in samples)
        high = min(x["server_second"] + 1 - (x["started_wall_ns"] / 1e9 + ntp_offset_seconds) for x in samples)
        width = (high - low) * 1000
        if width <= 0 or width > SITE_PHASE_MAX_RANGE_MS:
            return None, width
        return (low + high) / 2, width

    def sync(self):
        with self._lock:
            target_url, generation = self.url, self._url_generation
        ntp_samples = []
        for server in NTP_SERVERS:
            try:
                sample = self._fetch_ntp_sample(server)
                if sample["delay_seconds"] <= 0.3:
                    ntp_samples.append(sample)
            except (OSError, ValueError, TimeoutError):
                pass
        if len(ntp_samples) < 2:
            with self._lock:
                if generation == self._url_generation:
                    self._status = "NTP 측정 부족: 정상 응답 2개 이상 필요"
            return
        offsets = [x["offset_seconds"] for x in ntp_samples]
        if max(offsets) - min(offsets) > 0.2:
            with self._lock:
                if generation == self._url_generation:
                    self._status = "NTP 불안정: 서버 간 시간차 200ms 초과"
                    self._last_ntp_monotonic = None
                    self._site_valid_at = None
            return
        offset = median(offsets)
        wall_ns, mono_ns = time.time_ns(), time.monotonic_ns()
        with self._lock:
            if generation != self._url_generation:
                return
            self._server_utc = datetime.fromtimestamp(wall_ns / 1e9 + offset, tz=timezone.utc)
            self._synced_monotonic = mono_ns / 1e9
            self._anchor_wall_seconds = wall_ns / 1e9
            self._last_ntp_monotonic = mono_ns / 1e9
            self._ntp_offset_seconds = offset
            self._status = f"NTP 기준: {len(offsets)}개 서버 | 범위 {(max(offsets)-min(offsets))*1000:.1f}ms"

        samples = []
        for i in range(SYNC_SAMPLE_COUNT):
            with self._lock:
                if generation != self._url_generation:
                    return
            try:
                sample = self._fetch_sample(target_url)
                # Discard measurements affected by a system clock step.
                samples.append(sample)
            except (OSError, HTTPError, URLError, ValueError, TimeoutError):
                pass
            if i + 1 < SYNC_SAMPLE_COUNT:
                time.sleep(0.15)
        phase, width = self._estimate_site_phase(samples, offset)
        with self._lock:
            if generation != self._url_generation:
                return
            self._latency_ms = min((x["latency_ns"] for x in samples), default=0) / 1e6 if samples else None
            if phase is None:
                self._site_valid_at = None
                self._site_status = "사이트 추정 불가: 초 경계 부족 또는 응답 불안정"
            else:
                self._site_phase_seconds = phase
                self._site_width_ms = width
                self._site_valid_at = time.monotonic()
                self._site_status = f"사이트 추정 {phase*1000:+.0f}ms | 조건부 측정 범위 폭 {width:.0f}ms"

    def snapshot(self, mode="ntp"):
        with self._lock:
            now = time.monotonic()
            if self._server_utc is None or self._last_ntp_monotonic is None or now - self._last_ntp_monotonic > MAX_SYNC_AGE_SECONDS:
                return None, "NTP 동기화 불가 또는 만료", self._latency_ms
            elapsed = now - self._synced_monotonic
            if self._anchor_wall_seconds is None or abs(time.time() - (self._anchor_wall_seconds + elapsed)) > 0.1:
                return None, "PC 시계 변경 또는 절전 감지: 재동기화 필요", self._latency_ms
            current_utc = self._server_utc + timedelta(seconds=elapsed)
            if mode == "site":
                if self._site_valid_at is None or now - self._site_valid_at > MAX_SYNC_AGE_SECONDS:
                    return None, self._site_status + " (예약 불가)", self._latency_ms
                return current_utc + timedelta(seconds=self._site_phase_seconds), self._site_status, self._latency_ms
            return current_utc, self._status, self._latency_ms


class ServerTimeViewer(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"실시간 서버 시간 v{APP_VERSION}")
        self.geometry("760x665")
        self.resizable(False, False)
        self.overrideredirect(True)

        saved_target_parts, saved_target_url = load_settings()
        saved_target_text = target_text_from_parts(saved_target_parts)
        self.clock = ServerClock(saved_target_url)
        self.click_scheduler = ScheduledLeftClick(
            self.clock,
            saved_target_text,
            click_current_position,
        )
        self._running = True
        self._timer_period_set = ctypes.windll.winmm.timeBeginPeriod(1) == 0
        self._last_move_refresh_ns = 0
        self._drag_offset_x = 0
        self._drag_offset_y = 0
        self._restore_override_pending = False
        self._sync_requested = threading.Event()

        self.url_text = tk.StringVar(value=saved_target_url)
        self.mode_text = tk.StringVar(value="ntp")
        self.site_text = tk.StringVar(value="사이트 추정 대기 중")
        self.test_text = tk.StringVar(value="")
        self.time_text = tk.StringVar(value="--:--:--.---")
        self.date_text = tk.StringVar(value="----년 --월 --일")
        self.status_text = tk.StringVar(value="서버 시간 동기화 대기 중")
        self.latency_text = tk.StringVar(value="응답 지연: -- ms")
        self.target_part_text = {
            name: tk.StringVar(value=saved_target_parts[name])
            for name in TARGET_PART_NAMES
        }
        self.preset_text = tk.StringVar(value="")
        self.delay_text = tk.StringVar(value=str(CLICK_NOT_BEFORE_MS))
        self.schedule_text = tk.StringVar(
            value=self.click_scheduler.status
        )
        self.cursor_text = tk.StringVar(
            value="현재 마우스 좌표: X=--, Y=--"
        )

        self._build_ui()
        self._applied_inputs = self._current_schedule_inputs()
        for value in (*self.target_part_text.values(), self.delay_text):
            value.trace_add("write", self._on_schedule_input_changed)
        self._update_schedule_indicator()
        self.bind("<Map>", self._restore_after_minimize)
        self.after(10, self._show_in_taskbar)
        self.protocol("WM_DELETE_WINDOW", self._close)

        threading.Thread(target=self._sync_loop, daemon=True).start()
        threading.Thread(
            target=self.click_scheduler.run,
            args=(lambda: self._running,),
            daemon=True,
        ).start()
        self._update_display()

    def _build_ui(self):
        outer = tk.Frame(
            self,
            background="#d9d9d9",
            borderwidth=1,
            relief="solid",
        )
        outer.pack(fill="both", expand=True)

        title_bar = tk.Frame(
            outer,
            height=32,
            background="#f0f0f0",
        )
        title_bar.pack(fill="x")
        title_bar.pack_propagate(False)

        title_label = tk.Label(
            title_bar,
            text=f"  ◒  실시간 서버 시간 v{APP_VERSION}",
            background="#f0f0f0",
            foreground="#555555",
            anchor="w",
        )
        title_label.pack(side="left", fill="both", expand=True)

        close_button = tk.Button(
            title_bar,
            text="×",
            command=self._close,
            borderwidth=0,
            background="#f0f0f0",
            activebackground="#e81123",
            activeforeground="white",
            width=5,
        )
        close_button.pack(side="right", fill="y")

        minimize_button = tk.Button(
            title_bar,
            text="—",
            command=self._minimize,
            borderwidth=0,
            background="#f0f0f0",
            activebackground="#dddddd",
            width=5,
        )
        minimize_button.pack(side="right", fill="y")

        for drag_widget in (title_bar, title_label):
            drag_widget.bind("<ButtonPress-1>", self._start_drag)
            drag_widget.bind("<B1-Motion>", self._drag_window)

        frame = ttk.Frame(outer, padding=18)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text="대상 서버").pack(anchor="w")
        server_frame = ttk.Frame(frame)
        server_frame.pack(fill="x", pady=(2, 14))
        server_entry = ttk.Entry(
            server_frame,
            textvariable=self.url_text,
        )
        server_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        server_entry.bind("<Return>", self._apply_server_url)
        ttk.Button(
            server_frame,
            text="주소 적용",
            command=self._apply_server_url,
        ).pack(side="right")

        ttk.Label(
            frame,
            textvariable=self.time_text,
            font=("Consolas", 30, "bold"),
        ).pack()
        ttk.Label(
            frame,
            textvariable=self.date_text,
            font=("맑은 고딕", 11),
        ).pack(pady=(2, 14))

        ttk.Label(frame, textvariable=self.site_text).pack(anchor="w")
        basis = ttk.Frame(frame)
        basis.pack(fill="x", pady=(2, 2))
        ttk.Label(basis, text="예약 기준:").pack(side="left")
        ttk.Radiobutton(basis, text="NTP 기준", variable=self.mode_text, value="ntp", command=self._cancel_schedule).pack(side="left")
        ttk.Radiobutton(basis, text="사이트 추정", variable=self.mode_text, value="site", command=self._cancel_schedule).pack(side="left")
        ttk.Button(basis, text="예약 타이밍 시험", command=self._test_timing).pack(side="right")
        ttk.Label(frame, textvariable=self.test_text).pack(anchor="w")
        schedule_frame = ttk.Frame(frame)
        schedule_frame.pack(fill="x", pady=(0, 10))
        ttk.Label(schedule_frame, text="목표 클릭 시각 (PC 현지 시간)").pack(anchor="w")
        presets = ttk.Frame(schedule_frame)
        presets.pack(fill="x", pady=(4, 3))
        ttk.Button(presets, text="오늘 날짜", command=lambda: self._set_target_date(0)).pack(side="left", padx=(0, 5))
        ttk.Button(presets, text="내일 날짜", command=lambda: self._set_target_date(1)).pack(side="left", padx=(0, 5))
        ttk.Button(presets, text="현재 시각", command=self._set_target_time_now).pack(side="left", padx=(0, 5))
        ttk.Label(presets, text="날짜와 시간을 직접 입력하거나 화살표로 조절하세요.").pack(side="left")
        target_input_frame = ttk.Frame(schedule_frame)
        target_input_frame.pack(fill="x", pady=(2, 0))

        target_fields = (
            ("year", "년", 5, 1, 9999),
            ("month", "월", 3, 1, 12),
            ("day", "일", 3, 1, 31),
            ("hour", "시", 3, 0, 23),
            ("minute", "분", 3, 0, 59),
            ("second", "초", 3, 0, 59),
            ("millisecond", "밀리초", 4, 0, 999),
        )
        for name, label, width, minimum, maximum in target_fields:
            target_entry = ttk.Spinbox(
                target_input_frame, from_=minimum, to=maximum,
                textvariable=self.target_part_text[name], width=width,
                justify="center", wrap=True,
            )
            target_entry.pack(side="left", padx=(0, 2))
            target_entry.bind("<Return>", self._apply_click_schedule)
            ttk.Label(target_input_frame, text=label).pack(side="left", padx=(0, 4))

        self.apply_schedule_button = tk.Button(
            target_input_frame, text="예약 적용", command=self._apply_click_schedule,
            bg="#e9e9e9", fg="#222222", activebackground="#d6d6d6", relief="raised", padx=6)
        self.apply_schedule_button.pack(side="right")
        ttk.Label(schedule_frame, text="밀리초: 000 = 정각, 850 = 해당 초에서 0.850초 뒤 (1초 = 1000밀리초)").pack(anchor="w", pady=(4, 0))

        preset_frame = ttk.Frame(frame)
        preset_frame.pack(fill="x", pady=(0, 6))
        ttk.Label(preset_frame, text="시간 프리셋").pack(side="left")
        preset_entry = ttk.Entry(preset_frame, textvariable=self.preset_text)
        preset_entry.pack(side="left", fill="x", expand=True, padx=5)
        preset_entry.bind("<Return>", lambda event: self._apply_time_preset())
        ttk.Button(preset_frame, text="입력값 적용", command=self._apply_time_preset).pack(side="right")
        ttk.Button(preset_frame, text="프리셋 붙여넣기", command=self._paste_time_preset).pack(side="right", padx=5)

        self.edit_warning_text = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.edit_warning_text, foreground="#b42318").pack(anchor="w")
        controls = ttk.Frame(frame)
        controls.pack(fill="x", pady=(0, 5))
        ttk.Label(controls, text="목표 후 지연(ms)").pack(side="left")
        ttk.Entry(controls, textvariable=self.delay_text, width=5).pack(side="left", padx=4)
        ttk.Button(controls, text="예약 취소", command=self._cancel_schedule).pack(side="right")
        ttk.Label(controls, text="목표 시각 전에 클릭할 위치에 마우스를 올려두세요").pack(side="left", padx=5)
        ttk.Separator(frame).pack(fill="x", pady=(0, 5))
        ttk.Label(frame, textvariable=self.status_text).pack(anchor="w")
        ttk.Label(frame, textvariable=self.latency_text).pack(anchor="w")
        ttk.Label(frame, textvariable=self.schedule_text).pack(anchor="w")
        ttk.Label(frame, textvariable=self.cursor_text).pack(anchor="w")

    def _current_schedule_inputs(self):
        return tuple(value.get().strip() for value in self.target_part_text.values()) + (self.delay_text.get().strip(),)

    def _on_schedule_input_changed(self, *_):
        self._update_schedule_indicator()

    def _update_schedule_indicator(self):
        changed = self._current_schedule_inputs() != self._applied_inputs
        if changed:
            self.apply_schedule_button.configure(text="● 예약 적용 필요", bg="#e54b32", fg="white", activebackground="#ba3220", activeforeground="white")
            self.edit_warning_text.set("변경 사항 미적용: 기존 예약이 있다면 기존 시각에 실행됩니다.")
        else:
            self.apply_schedule_button.configure(text="예약 적용", bg="#e9e9e9", fg="#222222", activebackground="#d6d6d6", activeforeground="#222222")
            self.edit_warning_text.set("")

    def _test_timing(self):
        self.test_text.set("타이밍 시험 중: 실제 클릭 없음")
        def worker():
            delays = []
            for _ in range(5):
                deadline = time.monotonic_ns() + 300_000_000
                while self._running:
                    remaining = (deadline - time.monotonic_ns()) / 1e9
                    if remaining <= 0:
                        break
                    if remaining > 0.004:
                        time.sleep(min(0.002, remaining - 0.003))
                delays.append((time.monotonic_ns() - deadline) / 1e6)
            if self._running:
                msg = f"대기 시험(실제 클릭 없음): 중앙값 +{median(delays):.2f}ms / 최대 +{max(delays):.2f}ms"
                try:
                    self.after(0, lambda: self.test_text.set(msg))
                except RuntimeError:
                    pass
        threading.Thread(target=worker, daemon=True).start()

    def _preset_now(self):
        server_utc, _, _ = self.clock.snapshot()
        return server_utc.astimezone() if server_utc is not None else datetime.now().astimezone()

    def _set_target_date(self, days):
        value = self._preset_now() + timedelta(days=days)
        for name, number in (("year", value.year), ("month", value.month), ("day", value.day)):
            self.target_part_text[name].set(str(number) if name == "year" else f"{number:02d}")

    def _set_target_time_now(self):
        value = self._preset_now()
        for name, number in (("hour", value.hour), ("minute", value.minute), ("second", value.second)):
            self.target_part_text[name].set(f"{number:02d}")
        self.target_part_text["millisecond"].set("000")

    def _paste_time_preset(self):
        try:
            self.preset_text.set(self.clipboard_get())
        except tk.TclError:
            self.schedule_text.set("프리셋 오류: 클립보드에 텍스트가 없습니다.")
            return
        self._apply_time_preset()

    def _apply_time_preset(self):
        text = self.preset_text.get().strip()
        prefix = "CLICKTIME1:"
        try:
            number = text.removeprefix(prefix)
            if not text.startswith(prefix) or not number.isascii() or not number.isdigit() or len(number) > 15:
                raise ValueError("프리셋 형식이 올바르지 않습니다.")
            local = datetime.fromtimestamp(int(number) / 1000, tz=timezone.utc).astimezone()
            parts = target_parts_from_text(local.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3])
        except (ValueError, OverflowError, OSError) as error:
            self.schedule_text.set(f"프리셋 오류: {error}")
            return
        self._cancel_schedule()
        for name, value in parts.items():
            self.target_part_text[name].set(value)
        self.schedule_text.set("목표 시각 적용됨 · 예약 적용 버튼을 눌러 예약하세요.")

    def _apply_server_url(self, _event=None):
        try:
            target_url = normalize_server_url(self.url_text.get())
            saved_target_parts, _ = load_settings()
            save_settings(saved_target_parts, target_url)
        except (OSError, TypeError, ValueError) as error:
            self.status_text.set(f"대상 서버 주소 오류: {error}")
            return

        self.url_text.set(target_url)
        self._cancel_schedule()
        self.clock.set_url(target_url)
        self.status_text.set(self.clock.snapshot()[1])
        self._sync_requested.set()

    def _apply_click_schedule(self, _event=None):
        self._cancel_schedule()
        entered_parts = {
            name: value.get().strip()
            for name, value in self.target_part_text.items()
        }
        try:
            target_text = target_text_from_parts(entered_parts)
            normalized_parts = target_parts_from_text(target_text)
            save_settings(normalized_parts, self.clock.get_url())
        except (OSError, OverflowError, TypeError, ValueError) as error:
            self.click_scheduler.reject(
                f"좌클릭 예약 오류: 날짜/시간 또는 설정 파일 확인 ({error})"
            )
            self.schedule_text.set(self.click_scheduler.status)
            return

        for name, value in normalized_parts.items():
            self.target_part_text[name].set(value)

        try:
            delay_ms = int(self.delay_text.get())
            if not 0 <= delay_ms <= 1000:
                raise ValueError("지연은 0~1000ms 범위여야 합니다.")
        except ValueError as error:
            self.click_scheduler.reject(f"예약 오류: {error}")
            return
        if self.click_scheduler.arm(target_text, None, delay_ms, self.mode_text.get()):
            self._applied_inputs = self._current_schedule_inputs()
            self._update_schedule_indicator()
        self.schedule_text.set(self.click_scheduler.status)

    def _cancel_schedule(self):
        self.click_scheduler.reject("예약 취소됨")
        self.schedule_text.set(self.click_scheduler.status)

    def _sync_loop(self):
        while self._running:
            self.clock.sync()
            self._sync_requested.wait(SYNC_INTERVAL_SECONDS)
            self._sync_requested.clear()
            if not self._running:
                return

    def _render_display(self):
        server_utc, status, latency_ms = self.clock.snapshot()
        self.status_text.set(status)
        site, site_status, _ = self.clock.snapshot("site")
        self.site_text.set(("사이트 추정 " + site.astimezone().strftime("%H:%M:%S.%f")[:-3] + " | " if site else "") + site_status)
        self.schedule_text.set(self.click_scheduler.status)

        cursor_position = get_cursor_position()
        if cursor_position is not None:
            x, y = cursor_position
            self.cursor_text.set(f"현재 마우스 좌표: X={x}, Y={y}")

        self.latency_text.set(f"HTTP 왕복 지연: {latency_ms:.1f} ms" if latency_ms is not None else "HTTP 왕복 지연: -- ms")

        if server_utc is None:
            self.time_text.set("--:--:--.---")
            self.date_text.set("----년 --월 --일")
        else:
            local_time = server_utc.astimezone()
            self.time_text.set(local_time.strftime("%H:%M:%S.%f")[:-3])
            self.date_text.set(local_time.strftime("%Y년 %m월 %d일"))

    def _update_display(self):
        self._render_display()

        if self._running:
            self.after(DISPLAY_INTERVAL_MS, self._update_display)

    def _start_drag(self, event):
        self._drag_offset_x = event.x_root - self.winfo_x()
        self._drag_offset_y = event.y_root - self.winfo_y()

    def _drag_window(self, event):
        x = event.x_root - self._drag_offset_x
        y = event.y_root - self._drag_offset_y
        self.geometry(f"+{x}+{y}")

        now_ns = time.perf_counter_ns()
        if now_ns - self._last_move_refresh_ns < 10_000_000:
            return

        self._last_move_refresh_ns = now_ns
        self._render_display()
        self.update_idletasks()

    def _minimize(self):
        self._restore_override_pending = True
        self.overrideredirect(False)
        self.iconify()

    def _restore_after_minimize(self, _event):
        if not self._restore_override_pending or self.state() != "normal":
            return

        self._restore_override_pending = False
        self.after_idle(self._restore_custom_frame)

    def _restore_custom_frame(self):
        self.overrideredirect(True)
        self._show_in_taskbar()

    def _show_in_taskbar(self):
        self.update_idletasks()
        user32 = ctypes.windll.user32
        user32.GetParent.argtypes = [ctypes.c_void_p]
        user32.GetParent.restype = ctypes.c_void_p
        user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_long,
        ]

        window_handle = user32.GetParent(self.winfo_id())
        extended_style = user32.GetWindowLongW(window_handle, -20)
        extended_style &= ~0x00000080
        extended_style |= 0x00040000
        user32.SetWindowLongW(window_handle, -20, extended_style)

        self.withdraw()
        self.after(10, self.deiconify)

    def _close(self):
        self._cancel_schedule()
        self._running = False
        if self._timer_period_set:
            ctypes.windll.winmm.timeEndPeriod(1)
            self._timer_period_set = False
        self._sync_requested.set()
        self.destroy()


if __name__ == "__main__":
    app = ServerTimeViewer()
    app.mainloop()
