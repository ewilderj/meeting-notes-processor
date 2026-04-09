#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "rumps>=0.4.0",
#     "requests>=2.31.0",
#     "sounddevice>=0.5.0",
# ]
# ///
"""
Meeting Bar — macOS menu bar app for automatic meeting recording.

Sits in the menu bar showing recording state. Detects Zoom/Teams meetings
and automatically starts/stops recording via the VBAN → remote-transcriber pipeline.

States:
  🎙  Idle
  🔴 Recording
  ⚠️  Error

Meeting detection:
  - Zoom: checks for CptHost subprocess (reliable in-meeting indicator)
  - Teams (native app): two-tier detection because new Teams 2.x exposes no window
    titles and AVCaptureDevice doesn't see its mic usage:
    * Start: MSTeams process running + physical mic has active CoreAudio I/O
      (via compiled mic_active helper)
    * End: queries macOS audiomxd log for Teams audio session state, since
      our own VBAN sender keeps the mic active during recording
  - Teams PWA (Edge): queries audiomxd log for Edge helper audio sessions
    with isRecording state — works for both start and end detection

Usage:
  uv run meeting_bar.py
"""

import datetime
import logging
import os
import re
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import requests
import rumps
import sounddevice as sd
from PyObjCTools.AppHelper import callAfter

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

TRANSCRIBER_URL = os.getenv("TRANSCRIBER_URL", "http://remote-transcriber:8000")
PILOT_HOST = os.getenv("PILOT_HOST", "remote-transcriber")
VBAN_PORT = int(os.getenv("VBAN_PORT", "6980"))
POLL_INTERVAL = int(os.getenv("MEETING_POLL_INTERVAL", "5"))  # seconds
# All app detections require this many consecutive positive polls before
# triggering a recording start (each poll is POLL_INTERVAL seconds).
# Default 3 = 15 seconds of sustained detection, which filters out transient
# mic probes (Teams/Edge connectivity checks, PWA startup, etc.).
CONFIRM_POLLS = int(os.getenv("MEETING_CONFIRM_POLLS", "3"))

# Calendar org file for meeting title lookup (optional)
CALENDAR_ORG = os.getenv("MEETING_CALENDAR_ORG", os.path.expanduser("~/calendar.org"))

DEVICE_PREFERENCE = [
    "BlackHole 2ch",
    "ZoomAudioDevice",
    "Microsoft Teams",
]

VBAN_SEND_SCRIPT = Path(__file__).parent / "vban" / "vban_send.py"
PID_FILE = Path(os.getenv("MEETING_PID_FILE", "/tmp/meeting-vban-sender.pid"))
LOG_FILE = Path(os.getenv("MEETING_LOG_FILE", "/tmp/meeting-vban-sender.log"))

LOG_PATH = Path("/tmp/meeting-bar.log")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [meeting-bar] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
    handlers=[
        logging.FileHandler(LOG_PATH),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger("meeting-bar")

ICON_IDLE = "🎙"
ICON_RECORDING = "🔴"
ICON_ERROR = "⚠️"

# Compiled Swift helper for CoreAudio mic detection (Teams 2.x)
MIC_ACTIVE_BIN = Path(__file__).parent / "mic_active"


# ---------------------------------------------------------------------------
# Calendar Title Lookup
# ---------------------------------------------------------------------------


def lookup_calendar_title(now: datetime.datetime | None = None) -> str | None:
    """Find the best matching calendar entry title for the current time.

    Parses CALENDAR_ORG (org-mode format) and finds the meeting whose start
    time is closest to `now`, subject to these rules:
      - Nothing ever starts more than 5 minutes early
      - If we're more than 25 minutes past a meeting's start time, it's
        likely a spontaneous meeting (return None)
      - Only considers today's entries

    Returns the meeting title string, or None if no match.
    """
    cal_path = Path(CALENDAR_ORG)
    if not cal_path.exists():
        return None

    if now is None:
        now = datetime.datetime.now()

    today_str = now.strftime("%Y-%m-%d")

    try:
        content = cal_path.read_text(encoding="utf-8")
    except OSError as e:
        logger.debug(f"Cannot read calendar file: {e}")
        return None

    # Parse org entries: * Title <YYYY-MM-DD Day HH:MM-HH:MM>
    entry_re = re.compile(
        r'^\* (.+?) <(\d{4}-\d{2}-\d{2}) \w{3} (\d{2}:\d{2})-(\d{2}:\d{2})>',
        re.MULTILINE,
    )

    best_title = None
    best_delta = None  # seconds from meeting start to now (positive = we're late)

    for m in entry_re.finditer(content):
        date_str = m.group(2)
        if date_str != today_str:
            continue

        title = m.group(1).strip()
        start_str = m.group(3)

        try:
            start_time = datetime.datetime.strptime(
                f"{date_str} {start_str}", "%Y-%m-%d %H:%M"
            )
        except ValueError:
            continue

        delta_s = (now - start_time).total_seconds()

        # Skip if meeting hasn't started yet and we're more than 5 min early
        if delta_s < -300:
            continue
        # Skip if we're more than 25 min past the start
        if delta_s > 1500:
            continue

        abs_delta = abs(delta_s)
        if best_delta is None or abs_delta < best_delta:
            best_delta = abs_delta
            best_title = title

    return best_title

# ---------------------------------------------------------------------------
# Meeting Detection
# ---------------------------------------------------------------------------


def detect_zoom_meeting() -> bool:
    """Check for CptHost process (only runs during active Zoom meetings)."""
    try:
        result = subprocess.run(
            ["pgrep", "-x", "CptHost"], capture_output=True, timeout=3,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def _physical_mic_active() -> bool:
    """Check if any physical microphone has active CoreAudio I/O.

    Calls the compiled mic_active helper (Swift/CoreAudio) which checks
    kAudioDevicePropertyDeviceIsRunningSomewhere on physical input devices,
    ignoring virtual devices (BlackHole, ZoomAudioDevice, Teams Audio, etc.).

    AVCaptureDevice.isInUseByAnotherApplication() does NOT work for Teams 2.x
    because Teams uses CoreAudio directly, not AVCaptureDevice.
    """
    if not MIC_ACTIVE_BIN.exists():
        logger.warning(f"mic_active binary not found at {MIC_ACTIVE_BIN}")
        return False
    try:
        result = subprocess.run(
            [str(MIC_ACTIVE_BIN)], capture_output=True, text=True, timeout=3,
        )
        return result.stdout.strip() == "YES"
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.debug(f"mic_active check failed: {e}")
        return False


def detect_teams_meeting() -> bool:
    """Check if Teams is in an active call (for START detection).

    New Teams (2.x) doesn't expose meeting titles via CGWindowListCopyWindowInfo
    (all titles are empty) and maintains hundreds of UDP sockets even when idle.
    AVCaptureDevice.isInUseByAnotherApplication() also misses Teams calls because
    Teams uses CoreAudio directly.

    Instead, we detect active calls by checking two conditions:
      1. MSTeams process is running
      2. A physical microphone has active CoreAudio I/O (via mic_active helper)

    WARNING: This check is only reliable for START detection. Once our VBAN
    sender is running, it keeps the mic active, so this always returns True.
    For END detection while recording, use _teams_audio_session_active() instead.
    """
    try:
        # Check if MSTeams is running
        result = subprocess.run(
            ["pgrep", "-x", "MSTeams"], capture_output=True, timeout=3,
        )
        if result.returncode != 0:
            return False
        # Check if a physical microphone has active I/O
        return _physical_mic_active()
    except (subprocess.TimeoutExpired, OSError):
        return False


def _audiomxd_session_active(app_name: str, default_if_no_entries: bool = True) -> bool:
    """Check if an app has an active audio session via macOS audiomxd logs.

    Queries the system log for the most recent audio recording state for the
    given app name. The audiomxd daemon logs 'isRecording: true/false' whenever
    an app starts or stops an audio session (call join/leave).

    This is the only reliable signal for meeting END detection because:
      - mic_active always returns YES while our VBAN sender is running
      - Window titles are unreliable for Teams 2.x and PWAs
      - AVCaptureDevice doesn't see browser/Teams mic usage

    Takes ~1.5s to run, acceptable for 5s polling interval.

    Args:
        default_if_no_entries: Returned when no log entries are found in the
            window.  Use True for END detection (conservative: assume call
            is still active if no state change was logged recently, e.g.
            ongoing call >120s with no interruption).  Use False for START
            detection (no recent evidence of recording → not in a call).
    """
    try:
        result = subprocess.run(
            ["log", "show", "--last", "120s",
             "--predicate", f'process == "audiomxd" AND eventMessage CONTAINS "{app_name}" AND eventMessage CONTAINS "isRecording"',
             "--style", "compact"],
            capture_output=True, text=True, timeout=10,
        )
        # Find the last isRecording state
        lines = result.stdout.strip().splitlines()
        for line in reversed(lines):
            if "isRecording: true" in line:
                return True
            if "isRecording: false" in line:
                return False
        # No log entries found — use caller-specified default.
        return default_if_no_entries
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.debug(f"audiomxd log check failed: {e}")
        return True  # Fail-open: assume still active


def _teams_audio_session_active() -> bool:
    """Check if native Teams has an active audio session."""
    return _audiomxd_session_active("MSTeams")


def detect_edge_teams_meeting() -> bool:
    """Check if Teams PWA (running in Edge) is in an active call.

    The Teams PWA runs inside Microsoft Edge. We detect calls by querying
    the audiomxd system log for Edge helper audio sessions with active
    recording state — the same technique used for native Teams detection.

    Uses default_if_no_entries=False so that no recent audiomxd evidence
    means "not recording" rather than "assume still recording".  This avoids
    false positives from stale log entries (e.g. a call that ended >120s ago
    without logging isRecording: false).
    """
    if not _audiomxd_session_active("Microsoft Edge", default_if_no_entries=False):
        return False
    return _physical_mic_active()


def detect_meeting() -> str | None:
    """Returns "Zoom", "Teams", "EdgeTeams", or None."""
    if detect_zoom_meeting():
        return "Zoom"
    if detect_teams_meeting():
        return "Teams"
    if detect_edge_teams_meeting():
        return "EdgeTeams"
    return None


# ---------------------------------------------------------------------------
# Audio Device Discovery
# ---------------------------------------------------------------------------


def find_best_device() -> tuple[str | None, str | None]:
    devices = sd.query_devices()
    available = {d["name"]: d for d in devices if d["max_input_channels"] > 0}
    for pref in DEVICE_PREFERENCE:
        for name in available:
            if pref.lower() in name.lower():
                quality = "full" if "blackhole" in name.lower() else "partial"
                return name, quality
    return None, None


def find_mic_device() -> str | None:
    devices = sd.query_devices()
    default_idx = sd.default.device[0]
    if default_idx is not None and default_idx >= 0:
        d = devices[default_idx]
        if d["max_input_channels"] > 0 and not any(
            s in d["name"].lower() for s in ["blackhole", "zoom", "teams"]
        ):
            return d["name"]
    for d in devices:
        if d["max_input_channels"] > 0 and not any(
            s in d["name"].lower() for s in ["blackhole", "zoom", "teams"]
        ):
            return d["name"]
    return None


# ---------------------------------------------------------------------------
# VBAN Sender Management
# ---------------------------------------------------------------------------


def _sender_running() -> int | None:
    if not PID_FILE.exists():
        return None
    try:
        pid = int(PID_FILE.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (ProcessLookupError, ValueError):
        PID_FILE.unlink(missing_ok=True)
        return None


def start_sender(device: str, mic: str | None = None) -> int:
    existing = _sender_running()
    if existing:
        logger.info(f"VBAN sender already running (PID {existing})")
        return existing
    cmd = ["uv", "run", str(VBAN_SEND_SCRIPT), "-d", device, "-t", PILOT_HOST, "-p", str(VBAN_PORT)]
    if mic:
        cmd.extend(["--mic", mic])
    log_fh = open(LOG_FILE, "w")
    proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, start_new_session=True)
    PID_FILE.write_text(str(proc.pid))
    mode = f"mixed ({device} + {mic})" if mic else device
    logger.info(f"VBAN sender started (PID {proc.pid}) → {mode}")
    return proc.pid


def stop_sender():
    pid = _sender_running()
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(10):
                try:
                    os.kill(pid, 0)
                    time.sleep(0.2)
                except ProcessLookupError:
                    break
        except ProcessLookupError:
            pass
        PID_FILE.unlink(missing_ok=True)
        logger.info(f"VBAN sender stopped (PID {pid})")


# ---------------------------------------------------------------------------
# DNS pre-resolution (prevents getaddrinfo from stalling the poll loop)
# ---------------------------------------------------------------------------

_dns_ok = True  # track transitions for logging


def _resolve_host(hostname: str, timeout: float = 3.0) -> bool:
    """Resolve hostname with a timeout. Returns True if reachable."""
    result = [None]

    def resolve():
        try:
            result[0] = socket.getaddrinfo(hostname, None, socket.AF_INET)
        except socket.gaierror:
            pass

    t = threading.Thread(target=resolve, daemon=True)
    t.start()
    t.join(timeout)
    return result[0] is not None


def _check_pilot_dns() -> bool:
    """Pre-check DNS for remote-transcriber host; log transitions."""
    global _dns_ok
    from urllib.parse import urlparse
    hostname = urlparse(TRANSCRIBER_URL).hostname
    ok = _resolve_host(hostname)
    if ok and not _dns_ok:
        logger.info(f"remote-transcriber DNS reachable again ({hostname})")
    elif not ok and _dns_ok:
        logger.warning(f"remote-transcriber DNS unreachable ({hostname}) — skipping poll")
    _dns_ok = ok
    return ok


# ---------------------------------------------------------------------------
# Transcriber API
# ---------------------------------------------------------------------------


_pilot_connected = True  # track connection state for transition logging


def transcriber_status() -> dict | None:
    global _pilot_connected
    if not _check_pilot_dns():
        if _pilot_connected:
            logger.warning("Lost connection to remote-transcriber")
            _pilot_connected = False
        return None
    try:
        result = requests.get(f"{TRANSCRIBER_URL}/status", timeout=5).json()
        if not _pilot_connected:
            logger.info("Reconnected to remote-transcriber")
            _pilot_connected = True
        return result
    except requests.RequestException:
        if _pilot_connected:
            logger.warning("Lost connection to remote-transcriber")
            _pilot_connected = False
        return None


def transcriber_start(title: str) -> dict | None:
    try:
        r = requests.post(f"{TRANSCRIBER_URL}/start", json={"title": title}, timeout=10)
        if r.status_code == 409:
            logger.warning(f"Already recording: {r.json().get('detail', '')}")
            return r.json()
        r.raise_for_status()
        return r.json()
    except requests.RequestException as e:
        logger.error(f"Failed to start recording: {e}")
        return None


def transcriber_stop() -> dict | None:
    try:
        r = requests.post(f"{TRANSCRIBER_URL}/stop", timeout=10)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()
    except requests.RequestException as e:
        logger.error(f"Failed to stop recording: {e}")
        return None


# ---------------------------------------------------------------------------
# Menu Bar App
#
# THREADING MODEL:
#   - Main thread: NSApplication run loop. All Cocoa UI access here only.
#   - Poll thread: network I/O + meeting detection. Sets Python-only flags.
#   - Recording threads: short-lived start/stop. Sets Python-only flags.
#
# RULE: Background threads NEVER touch Cocoa objects (no set_callback,
# no .title=, no rumps.alert). They only set Python variables under _lock.
# The main thread reads those variables when the user opens the menu.
# ---------------------------------------------------------------------------


class MeetingBarApp(rumps.App):
    def __init__(self):
        super().__init__(name="Meeting Bar", title=ICON_IDLE, quit_button=None)

        self._lock = threading.Lock()
        self._recording = False
        self._recording_title: str | None = None
        self._recording_app: str | None = None
        self._recording_auto: bool = False
        self._started_at: datetime.datetime | None = None
        self._detection_enabled = True
        self._busy = False  # True while start/stop in progress
        self._suppress_auto = False  # True after manual stop of auto-started recording
        self._pilot_text = "remote-transcriber: checking…"
        self._confirm_app: str | None = None  # app being debounced
        self._confirm_count = 0  # consecutive detection count for debounce

        # Menu — all items always have callbacks via @rumps.clicked.
        # Keep refs so we can update visibility via callAfter.
        self._status_item = rumps.MenuItem("Status: Idle")
        self._start_item = rumps.MenuItem("Start Recording")
        self._stop_item = rumps.MenuItem("Stop Recording")
        self._pilot_item = rumps.MenuItem("remote-transcriber: checking…")
        self.menu = [
            self._status_item,
            None,
            self._start_item,
            self._stop_item,
            None,
            rumps.MenuItem("Auto-Detect Meetings"),
            self._pilot_item,
            rumps.MenuItem("View Log…"),
            None,
            rumps.MenuItem("Quit Meeting Bar"),
        ]
        self.menu["Auto-Detect Meetings"].state = 1

        # Initial UI state: hide Stop Recording
        self._stop_item.hidden = True

        # Start background polling
        threading.Thread(target=self._poll_loop, daemon=True).start()

    # -------------------------------------------------------------------
    # Helpers (main thread only)
    # -------------------------------------------------------------------

    @property
    def _duration(self) -> str:
        if not self._started_at:
            return "0:00"
        delta = datetime.datetime.now() - self._started_at
        m, s = divmod(int(delta.total_seconds()), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    # -------------------------------------------------------------------
    # Main-thread UI sync via callAfter
    # -------------------------------------------------------------------

    def _schedule_ui_update(self):
        """Schedule a UI state sync on the main thread."""
        try:
            callAfter(self._apply_ui_state)
        except Exception as e:
            logger.debug(f"callAfter UI update failed: {e}")

    def _apply_ui_state(self):
        """Apply current state to all UI elements. Runs on main thread."""
        try:
            with self._lock:
                recording = self._recording
                busy = self._busy
                rec_title = self._recording_title
                remote-transcriber = self._pilot_text

            # Icon
            if recording:
                self.title = ICON_RECORDING
            elif busy:
                self.title = "⏳"
            else:
                self.title = ICON_IDLE

            # Status text
            if recording:
                self._status_item.title = f"Recording: {rec_title} ({self._duration})"
            elif busy:
                self._status_item.title = "Starting…"
            else:
                self._status_item.title = "Status: Idle"

            # Show/hide Start and Stop mutually exclusively
            self._start_item.hidden = recording or busy
            self._stop_item.hidden = not recording

            # remote-transcriber status
            self._pilot_item.title = remote-transcriber
        except Exception as e:
            logger.error(f"_apply_ui_state error: {e}", exc_info=True)

    # -------------------------------------------------------------------
    # Background polling
    # -------------------------------------------------------------------

    def _poll_loop(self):
        time.sleep(2)
        logger.info("Detection loop active")
        while True:
            try:
                self._poll_work()
            except Exception as e:
                logger.error(f"Poll error: {e}", exc_info=True)
            time.sleep(POLL_INTERVAL)

    def _poll_work(self):
        # remote-transcriber status (network I/O)
        status = transcriber_status()
        pilot_text = "remote-transcriber: connected" if status else "remote-transcriber: unreachable"
        if status and status.get("recording"):
            pilot_text += f" — rec '{status['recording'].get('title', '?')}'"

        with self._lock:
            self._pilot_text = pilot_text

        # Schedule full UI update on main thread
        self._schedule_ui_update()

        # Meeting detection
        if not self._detection_enabled or self._busy:
            return

        meeting_app = detect_meeting()

        # Debounce all app types to filter transient mic probes.
        # Require CONFIRM_POLLS consecutive detections of the SAME app before
        # treating it as a real call.  Switching apps or going idle resets the
        # count immediately.
        if meeting_app is not None:
            if meeting_app == self._confirm_app:
                self._confirm_count += 1
            else:
                self._confirm_app = meeting_app
                self._confirm_count = 1
            if self._confirm_count < CONFIRM_POLLS:
                logger.debug(
                    f"{meeting_app} tentative detection {self._confirm_count}/{CONFIRM_POLLS}"
                )
                meeting_app = None  # not confirmed yet
        else:
            if self._confirm_count > 0:
                logger.debug(f"{self._confirm_app} detection reset (not sustained)")
            self._confirm_app = None
            self._confirm_count = 0

        with self._lock:
            is_recording = self._recording
            is_auto = self._recording_auto
            rec_app = self._recording_app

        if not is_recording and meeting_app:
            if self._suppress_auto:
                pass  # User manually stopped; wait for meeting to end
            else:
                logger.info(f"Meeting detected: {meeting_app}")
                cal_title = lookup_calendar_title()
                if cal_title:
                    title = cal_title
                    logger.info(f"Calendar match: '{cal_title}'")
                else:
                    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                    title = f"{meeting_app} Meeting {timestamp}"
                threading.Thread(
                    target=self._do_start, args=(title, meeting_app, True), daemon=True,
                ).start()

        elif is_recording and is_auto:
            # End detection is app-specific because our VBAN sender keeps
            # the physical mic active, making generic detect_meeting()
            # unreliable (it would see "Teams" even during a Zoom recording).
            if rec_app == "Zoom":
                still_active = detect_zoom_meeting()
            elif rec_app == "Teams":
                still_active = _teams_audio_session_active()
            elif rec_app == "EdgeTeams":
                still_active = _audiomxd_session_active("Microsoft Edge")
            else:
                still_active = meeting_app is not None

            if not still_active:
                logger.info(f"Meeting ended (was: {rec_app})")
                threading.Thread(target=self._do_stop, daemon=True).start()

        elif not meeting_app and self._suppress_auto:
            logger.info("Meeting ended, clearing auto-suppress")
            self._suppress_auto = False

    # -------------------------------------------------------------------
    # Recording pipeline (background threads)
    # -------------------------------------------------------------------

    def _do_start(self, title: str, app: str, auto: bool = False):
        with self._lock:
            if self._recording or self._busy:
                return
            self._busy = True

        try:
            logger.info(f"Starting recording: '{title}' ({app}, auto={auto})")

            device_name, quality = find_best_device()
            if not device_name:
                logger.error("No suitable audio device found")
                return

            mic_name = find_mic_device() if quality == "full" else None
            start_sender(device_name, mic=mic_name)
            time.sleep(3)

            result = transcriber_start(title)
            if not result:
                logger.error("Failed to start recording on remote-transcriber")
                stop_sender()
                return

            with self._lock:
                self._recording = True
                self._recording_title = title
                self._recording_app = app
                self._recording_auto = auto
                self._started_at = datetime.datetime.now()
                self._confirm_app = None  # reset for next detection cycle
                self._confirm_count = 0

            self._schedule_ui_update()
            logger.info(f"Recording started: '{title}'")

        except Exception as e:
            logger.error(f"Start failed: {e}", exc_info=True)
        finally:
            with self._lock:
                self._busy = False
            self._schedule_ui_update()

    def _do_stop(self):
        with self._lock:
            if not self._recording:
                return
            self._busy = True

        try:
            logger.info("Stopping recording")
            result = transcriber_stop()
            stop_sender()

            with self._lock:
                title = self._recording_title
                duration = self._duration
                self._recording = False
                self._recording_title = None
                self._recording_app = None
                self._recording_auto = False
                self._started_at = None

            self._schedule_ui_update()
            if result:
                logger.info(f"Recording stopped: '{title}' ({duration})")
            else:
                logger.warning("No active recording on remote-transcriber")

        except Exception as e:
            logger.error(f"Stop failed: {e}", exc_info=True)
            with self._lock:
                self._recording = False
                self._recording_title = None
        finally:
            with self._lock:
                self._busy = False
            self._schedule_ui_update()

    # -------------------------------------------------------------------
    # Menu callbacks — @rumps.clicked runs on main thread
    # -------------------------------------------------------------------

    @rumps.clicked("Start Recording")
    def on_start(self, sender):
        try:
            logger.info("on_start callback fired")
            with self._lock:
                if self._recording or self._busy:
                    logger.info("Already recording or busy")
                    return

            cal_title = lookup_calendar_title()
            if cal_title:
                title = cal_title
                logger.info(f"Manual start with calendar title: '{title}'")
            else:
                title = f"Meeting at {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}"
                logger.info(f"Manual start: '{title}'")
            self._schedule_ui_update()
            threading.Thread(
                target=self._do_start, args=(title, "Manual", False), daemon=True,
            ).start()
        except Exception as e:
            logger.error(f"on_start error: {e}", exc_info=True)

    @rumps.clicked("Stop Recording")
    def on_stop(self, sender):
        try:
            logger.info("on_stop callback fired")
            with self._lock:
                if not self._recording:
                    rumps.notification("Meeting Bar", "Not Recording",
                                      "No recording in progress.")
                    return
                was_auto = self._recording_auto
            # If meeting is still active, suppress auto-restart
            if was_auto and detect_meeting():
                self._suppress_auto = True
                logger.info("Suppressing auto-restart until meeting ends")
            threading.Thread(target=self._do_stop, daemon=True).start()
        except Exception as e:
            logger.error(f"on_stop error: {e}", exc_info=True)

    @rumps.clicked("Auto-Detect Meetings")
    def on_toggle_detection(self, sender):
        try:
            self._detection_enabled = not self._detection_enabled
            sender.state = 1 if self._detection_enabled else 0
            logger.info(f"Auto-detection {'enabled' if self._detection_enabled else 'disabled'}")
        except Exception as e:
            logger.error(f"on_toggle_detection error: {e}", exc_info=True)

    @rumps.clicked("View Log…")
    def on_view_log(self, sender):
        try:
            subprocess.Popen(["open", "-a", "Console", str(LOG_PATH)])
        except Exception as e:
            logger.error(f"on_view_log error: {e}", exc_info=True)

    @rumps.clicked("Quit Meeting Bar")
    def on_quit(self, sender):
        try:
            logger.info("Quit requested")
            if self._recording:
                logger.info("Stopping recording before quit")
                self._do_stop()
            logger.info("Meeting Bar exiting")
        except Exception as e:
            logger.error(f"on_quit error: {e}", exc_info=True)
        os._exit(0)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main():
    logger.info("Meeting Bar starting")
    logger.info(f"  Transcriber: {TRANSCRIBER_URL}")
    logger.info(f"  VBAN target: {PILOT_HOST}:{VBAN_PORT}")
    logger.info(f"  Poll interval: {POLL_INTERVAL}s")
    logger.info(f"  Calendar: {CALENDAR_ORG}")
    logger.info(f"  Log: {LOG_PATH}")
    logger.info("  Quit: use Quit menu item, or Ctrl-\\ from terminal")

    app = MeetingBarApp()
    app.run()


if __name__ == "__main__":
    main()
