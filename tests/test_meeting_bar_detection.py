#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pytest>=8.0.0",
#     "rumps>=0.4.0",
#     "requests>=2.31.0",
#     "sounddevice>=0.5.0",
#     "pyobjc>=12.0",
# ]
# ///
"""Tests for meeting_bar.py meeting detection helpers."""

import subprocess
import sys
import importlib
import threading
import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "transcriber"))
import meeting_bar
import meeting


def test_sender_uses_running_interpreter_without_package_resolution(tmp_path, monkeypatch):
    monkeypatch.setattr(meeting_bar, "_SENDER_PROCESS", None)
    for module in (meeting_bar, meeting):
        monkeypatch.setattr(module, "_sender_running", lambda: None)
        monkeypatch.setattr(module, "PID_FILE", tmp_path / f"{module.__name__}.pid")
        monkeypatch.setattr(module, "LOG_FILE", tmp_path / f"{module.__name__}.log")
        monkeypatch.setattr(sys, "executable", "/prepared runtime/bin/python")
        with mock.patch.object(module.subprocess, "Popen") as popen:
            popen.return_value.pid = 1234
            assert module.start_sender("BlackHole 2ch", "Mic") == 1234
        args = popen.call_args.args[0]
        assert args[:2] == [sys.executable, str(module.VBAN_SEND_SCRIPT)]
        assert args[-2:] == ["--mic", "Mic"]
        assert "uv" not in args and "custom feed" not in args


class _FakeCompletedProcess:
    def __init__(self, stdout: str, returncode: int = 0, stderr: str = ""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


def test_default_transcriber_target_is_pilot(monkeypatch):
    """remote-transcriber remains the default HTTP and VBAN target."""
    monkeypatch.delenv("TRANSCRIBER_TARGET_HOST", raising=False)
    monkeypatch.delenv("TRANSCRIBER_URL", raising=False)
    monkeypatch.delenv("PILOT_HOST", raising=False)
    reloaded = importlib.reload(meeting_bar)
    try:
        assert reloaded.TRANSCRIBER_URL == "http://remote-transcriber:8000"
        assert reloaded.VBAN_TARGET_HOST == "remote-transcriber"
    finally:
        importlib.reload(meeting_bar)


def test_transcriber_target_host_configures_url_and_vban(monkeypatch):
    """A single target host setting should switch both HTTP and VBAN defaults."""
    monkeypatch.setenv("TRANSCRIBER_TARGET_HOST", "127.0.0.1")
    monkeypatch.delenv("TRANSCRIBER_URL", raising=False)
    monkeypatch.delenv("PILOT_HOST", raising=False)
    reloaded = importlib.reload(meeting_bar)
    try:
        assert reloaded.TRANSCRIBER_URL == "http://127.0.0.1:8000"
        assert reloaded.VBAN_TARGET_HOST == "127.0.0.1"
    finally:
        importlib.reload(meeting_bar)


def test_legacy_overrides_still_work(monkeypatch):
    """Existing TRANSCRIBER_URL/PILOT_HOST launchd config remains compatible."""
    monkeypatch.setenv("TRANSCRIBER_TARGET_HOST", "127.0.0.1")
    monkeypatch.setenv("TRANSCRIBER_URL", "http://remote-transcriber:8000")
    monkeypatch.setenv("PILOT_HOST", "remote-transcriber")
    reloaded = importlib.reload(meeting_bar)
    try:
        assert reloaded.TRANSCRIBER_URL == "http://remote-transcriber:8000"
        assert reloaded.VBAN_TARGET_HOST == "remote-transcriber"
    finally:
        importlib.reload(meeting_bar)


def _audiomxd_output(*states: tuple[str, bool]) -> str:
    lines = []
    for session_id, is_recording in states:
        state = "true" if is_recording else "false"
        lines.append(
            f"{{ sessionID: {session_id}, sessionType: 'prim', isRecording: {state} }},"
        )
    return "\n".join(lines)


def _audiomxd_transition_output(*states: tuple[str, bool]) -> str:
    lines = []
    for session_id, is_recording in states:
        transition = "starting" if is_recording else "stopping"
        lines.append(
            "MXCoreSession "
            f"sid:{session_id}, Microsoft Teams (27743), 'prim' "
            f"with category(PlayAndRecord)/mode(Default) {transition} recording"
        )
    return "\n".join(lines)


def test_audiomxd_start_detection_parses_mxcoresession_transition(monkeypatch):
    """Current Teams builds can emit transitions without bracketed state summaries."""
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    output = "\n".join(
        [
            _audiomxd_transition_output(("0x2e0074", True)),
            _audiomxd_transition_output(("0x2e0076", True)),
            _audiomxd_transition_output(("0x2e0076", False)),
        ]
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: _FakeCompletedProcess(output),
    )

    assert (
        meeting_bar._audiomxd_session_active(
            "Microsoft Teams",
            default_if_no_entries=False,
            use_cached_sessions=False,
        )
        is True
    )


def test_audiomxd_end_detection_keeps_cached_true_session(monkeypatch):
    """Unrelated Teams false side sessions should not stop a live call."""
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    monkeypatch.setattr(meeting_bar, "_AUDIOMXD_END_QUERY_TTL_SECONDS", 0)
    outputs = iter(
        [
            _audiomxd_output(("0x224002", True)),
            _audiomxd_output(("0x224004", False)),
        ]
    )

    def fake_run(*args, **kwargs):
        return _FakeCompletedProcess(next(outputs))

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert meeting_bar._audiomxd_session_active("Microsoft Teams") is True
    assert meeting_bar._audiomxd_session_active("Microsoft Teams") is True


def test_audiomxd_start_detection_ignores_cached_sessions(monkeypatch):
    """Start detection should not auto-start from an old cached true state."""
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    monkeypatch.setattr(meeting_bar, "_AUDIOMXD_END_QUERY_TTL_SECONDS", 0)
    meeting_bar._AUDIOMXD_SESSION_STATES["Microsoft Teams"] = {"0x224002": True}

    def fake_run(*args, **kwargs):
        return _FakeCompletedProcess("")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert (
        meeting_bar._audiomxd_session_active(
            "Microsoft Teams",
            default_if_no_entries=False,
            use_cached_sessions=False,
        )
        is False
    )


def test_audiomxd_same_session_false_ends_cached_session(monkeypatch):
    """The actual call session should become inactive when it reports false."""
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    monkeypatch.setattr(meeting_bar, "_AUDIOMXD_END_QUERY_TTL_SECONDS", 0)
    outputs = iter(
        [
            _audiomxd_output(("0x224002", True)),
            _audiomxd_output(("0x224002", False)),
        ]
    )

    def fake_run(*args, **kwargs):
        return _FakeCompletedProcess(next(outputs))

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert meeting_bar._audiomxd_session_active("Microsoft Teams") is True
    assert meeting_bar._audiomxd_session_active("Microsoft Teams") is False


def test_audiomxd_end_query_cache_throttles_log_show(monkeypatch):
    """End detection can throttle expensive unified-log queries while recording."""
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    monkeypatch.setattr(meeting_bar, "_AUDIOMXD_END_QUERY_TTL_SECONDS", 15)

    calls = 0

    def fake_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        return _FakeCompletedProcess(_audiomxd_output(("0x224002", True)))

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(meeting_bar.time, "monotonic", lambda: 1000)

    assert meeting_bar._audiomxd_session_active("Microsoft Teams") is True
    assert meeting_bar._audiomxd_session_active("Microsoft Teams") is True
    assert calls == 1


def test_audiomxd_start_detection_bypasses_query_cache(monkeypatch):
    """Start detection keeps 5s polling fidelity instead of reusing query results."""
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    monkeypatch.setattr(meeting_bar, "_AUDIOMXD_END_QUERY_TTL_SECONDS", 15)

    outputs = iter([
        _audiomxd_output(("0x224002", False)),
        _audiomxd_output(("0x224002", True)),
    ])
    calls = 0

    def fake_run(*args, **kwargs):
        nonlocal calls
        calls += 1
        return _FakeCompletedProcess(next(outputs))

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(meeting_bar.time, "monotonic", lambda: 1000)

    assert (
        meeting_bar._audiomxd_session_active(
            "Microsoft Teams",
            default_if_no_entries=False,
            use_cached_sessions=False,
        )
        is False
    )
    assert (
        meeting_bar._audiomxd_session_active(
            "Microsoft Teams",
            default_if_no_entries=False,
            use_cached_sessions=False,
        )
        is True
    )
    assert calls == 2


def test_manual_start_infers_teams_from_recent_audio_session(monkeypatch):
    """Manual starts during muted/listen-only Teams calls can still auto-stop."""
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    monkeypatch.setattr(meeting_bar, "detect_meeting", lambda: None)
    monkeypatch.setattr(meeting_bar, "MANUAL_START_AUDIO_LOOKBACK_SECONDS", 600)

    def fake_audiomxd(app_name, default_if_no_entries, use_cached_sessions, window_seconds=None):
        assert app_name == "Microsoft Teams"
        assert default_if_no_entries is False
        assert use_cached_sessions is False
        assert window_seconds == 600
        return True

    monkeypatch.setattr(meeting_bar, "_teams_process_running", lambda: True)
    monkeypatch.setattr(meeting_bar, "_audiomxd_session_active", fake_audiomxd)

    assert meeting_bar.infer_manual_start_app() == "Teams"


def test_manual_start_falls_back_to_manual_without_recent_audio(monkeypatch):
    """Ad hoc manual recordings should not get a fake app owner."""
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    monkeypatch.setattr(meeting_bar, "detect_meeting", lambda: None)
    monkeypatch.setattr(meeting_bar, "_teams_process_running", lambda: False)

    def fake_audiomxd(*args, **kwargs):
        return False

    monkeypatch.setattr(meeting_bar, "_audiomxd_session_active", fake_audiomxd)

    assert meeting_bar.infer_manual_start_app() == "Manual"


def test_on_start_attaches_manual_recording_to_inferred_app(monkeypatch):
    """The menu callback passes the inferred app and auto-stop flag to _do_start."""
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = False
    app._busy = False
    app._schedule_ui_update = lambda: None
    starts = []

    monkeypatch.setattr(meeting_bar, "infer_manual_start_app", lambda: "Teams")
    monkeypatch.setattr(meeting_bar, "current_calendar_meeting", lambda: None)
    monkeypatch.setattr(meeting_bar, "lookup_calendar_title", lambda: "Current Meeting")

    class ImmediateThread:
        def __init__(self, target, args=(), kwargs=None, daemon=None):
            self.target = target
            self.args = args
            self.kwargs = kwargs or {}

        def start(self):
            self.target(*self.args, **self.kwargs)

    monkeypatch.setattr(meeting_bar.threading, "Thread", ImmediateThread)
    app._do_start = lambda title, app_name, auto, **kwargs: starts.append(
        (title, app_name, auto, kwargs["calendar_meeting"])
    )

    meeting_bar.MeetingBarApp.on_start(app, None)

    assert starts == [("Current Meeting", "Teams", True, None)]


def test_native_teams_detection_accepts_teams2_helper_process(monkeypatch):
    """Teams 2.x runs WebView/helper processes, not an exact MSTeams binary."""
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["pgrep", "-x", "MSTeams"]:
            return _FakeCompletedProcess("", returncode=1)
        if args[:2] == ["pgrep", "-f"] and "com\\.microsoft\\.teams2" in args[2]:
            return _FakeCompletedProcess("123\n", returncode=0)
        raise AssertionError(f"unexpected subprocess call: {args}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    def fake_audio_active(app_name, **kwargs):
        assert app_name == "Microsoft Teams"
        assert kwargs["default_if_no_entries"] is False
        assert kwargs["use_cached_sessions"] is False
        return True

    monkeypatch.setattr(meeting_bar, "_audiomxd_session_active", fake_audio_active)

    assert meeting_bar.detect_teams_meeting() is True
    assert calls == [
        ["pgrep", "-x", "MSTeams"],
        ["pgrep", "-f", r"/Microsoft Teams\.app/.*com\.microsoft\.teams2"],
    ]


def test_native_teams_detection_requires_teams_process(monkeypatch):
    """Stale audiomxd state alone should not start recording when Teams is absent."""

    def fake_run(args, **kwargs):
        if args[0] == "pgrep":
            return _FakeCompletedProcess("", returncode=1)
        raise AssertionError(f"unexpected subprocess call: {args}")

    def fail_audiomxd(*args, **kwargs):
        raise AssertionError("audiomxd should not be queried without Teams")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(meeting_bar, "_audiomxd_session_active", fail_audiomxd)
    assert meeting_bar.detect_teams_meeting() is False


def test_native_teams_detection_ignores_stale_cached_session(monkeypatch):
    """An unmatched historical start must not latch ordinary start detection true."""
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    meeting_bar._AUDIOMXD_SESSION_STATES["Microsoft Teams"] = {"0x2e0074": True}
    monkeypatch.setattr(meeting_bar, "_teams_process_running", lambda: True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: _FakeCompletedProcess(""),
    )

    assert meeting_bar.detect_teams_meeting() is False


def test_native_teams_exit_clears_cached_audio_sessions(monkeypatch):
    """A closed Teams process invalidates replayed audio state."""
    meeting_bar._AUDIOMXD_SESSION_STATES["Microsoft Teams"] = {"0x2e0074": True}
    monkeypatch.setattr(meeting_bar, "_teams_process_running", lambda: False)

    assert meeting_bar.detect_teams_meeting() is False
    assert "Microsoft Teams" not in meeting_bar._AUDIOMXD_SESSION_STATES


def test_failed_audiomxd_query_is_not_cached(monkeypatch):
    meeting_bar._AUDIOMXD_SESSION_STATES.clear()
    meeting_bar._AUDIOMXD_QUERY_CACHE.clear()
    outputs = iter(
        [
            _FakeCompletedProcess("", returncode=1, stderr="log unavailable"),
            _FakeCompletedProcess(_audiomxd_transition_output(("0x2e0074", True))),
        ]
    )
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: next(outputs))

    assert meeting_bar._audiomxd_session_active(
        "Microsoft Teams", default_if_no_entries=False, use_cached_sessions=False
    ) is False
    assert meeting_bar._audiomxd_session_active(
        "Microsoft Teams", default_if_no_entries=False, use_cached_sessions=False
    ) is True


def test_sender_running_rejects_reused_pid(tmp_path, monkeypatch):
    pid_file = tmp_path / "sender.pid"
    pid_file.write_text("4242")
    monkeypatch.setattr(meeting_bar, "PID_FILE", pid_file)
    monkeypatch.setattr(meeting_bar.os, "kill", lambda _pid, _signal: None)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: _FakeCompletedProcess("/usr/bin/unrelated-process"),
    )

    assert meeting_bar._sender_running() is None
    assert not pid_file.exists()


def test_stop_sender_escalates_when_graceful_shutdown_stalls(tmp_path, monkeypatch):
    pid_file = tmp_path / "sender.pid"
    pid_file.write_text("4242")
    monkeypatch.setattr(meeting_bar, "PID_FILE", pid_file)
    monkeypatch.setattr(meeting_bar, "_sender_running", lambda: 4242)
    monkeypatch.setattr(meeting_bar, "_SENDER_PROCESS", None)
    monkeypatch.setattr(meeting_bar.time, "sleep", lambda _seconds: None)
    group_signals = []
    monkeypatch.setattr(
        meeting_bar.os,
        "killpg",
        lambda pid, sig: group_signals.append((pid, sig)),
    )
    liveness_checks = 0

    def fake_kill(_pid, _signal):
        nonlocal liveness_checks
        liveness_checks += 1
        if liveness_checks > 20:
            raise ProcessLookupError

    monkeypatch.setattr(meeting_bar.os, "kill", fake_kill)

    meeting_bar.stop_sender()

    assert group_signals == [
        (4242, meeting_bar.signal.SIGTERM),
        (4242, meeting_bar.signal.SIGKILL),
    ]
    assert not pid_file.exists()


def test_stop_sender_reaps_owned_process_after_sigterm(tmp_path, monkeypatch):
    pid_file = tmp_path / "sender.pid"
    pid_file.write_text("4242")
    monkeypatch.setattr(meeting_bar, "PID_FILE", pid_file)
    monkeypatch.setattr(meeting_bar, "_sender_running", lambda: 4242)
    group_signals = []
    monkeypatch.setattr(
        meeting_bar.os,
        "killpg",
        lambda pid, sig: group_signals.append((pid, sig)),
    )

    class FakeProcess:
        pid = 4242

        def wait(self, timeout):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(meeting_bar, "_SENDER_PROCESS", FakeProcess())
    monkeypatch.setattr(
        meeting_bar.os,
        "kill",
        lambda *_args: (_ for _ in ()).throw(ProcessLookupError),
    )

    meeting_bar.stop_sender()

    assert group_signals == [(4242, meeting_bar.signal.SIGTERM)]
    assert meeting_bar._SENDER_PROCESS is None
    assert not pid_file.exists()


def test_sender_running_reaps_owned_process_that_exited(tmp_path, monkeypatch):
    pid_file = tmp_path / "sender.pid"
    pid_file.write_text("4242")
    monkeypatch.setattr(meeting_bar, "PID_FILE", pid_file)

    class ExitedProcess:
        pid = 4242

        def poll(self):
            return 0

    monkeypatch.setattr(meeting_bar, "_SENDER_PROCESS", ExitedProcess())

    assert meeting_bar._sender_running() is None
    assert meeting_bar._SENDER_PROCESS is None
    assert not pid_file.exists()


def test_calendar_meeting_includes_start_end_and_stable_identity(tmp_path, monkeypatch):
    calendar = tmp_path / "outlook.org"
    calendar.write_text(
        "* Morning Sync <2026-08-13 Thu 09:00-09:30>\n"
        "  [[https://teams.microsoft.com/l/meetup-join/example][📹 Join Call]]\n"
        "* Focus Block <2026-08-13 Thu 09:05-10:00>\n"
        "  :PROPERTIES:\n"
        "  :ORGANIZER: organizer@example.com\n"
        "  :END:\n"
        "* Tomorrow <2026-08-14 Fri 09:00-09:30>\n"
    )
    monkeypatch.setattr(meeting_bar, "CALENDAR_ORG", str(calendar))
    now = datetime.datetime(2026, 8, 13, 9, 5)

    meetings = meeting_bar.read_calendar_meetings(now)

    assert len(meetings) == 2
    assert meetings[0].title == "Morning Sync"
    assert meetings[0].start == datetime.datetime(2026, 8, 13, 9, 0)
    assert meetings[0].end == datetime.datetime(2026, 8, 13, 9, 30)
    assert meetings[0].has_video_call is True
    assert meetings[1].has_video_call is False
    assert meeting_bar.current_calendar_meeting(now, meetings) == meetings[1]
    assert (
        meeting_bar.current_calendar_meeting(now, meetings, require_video_call=True)
        == meetings[0]
    )
    assert meetings[0].occurrence_id == (
        "2026-08-13T09:00:00|2026-08-13T09:30:00|Morning Sync"
    )


def test_recording_reminder_waits_until_more_than_two_minutes(monkeypatch):
    meeting = meeting_bar.CalendarMeeting(
        "Morning Sync",
        datetime.datetime(2026, 8, 13, 9, 0),
        datetime.datetime(2026, 8, 13, 9, 30),
        has_video_call=True,
    )
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = False
    app._busy = False
    app._pending_reminder = None
    app._handled_meeting_ids = set()
    app._snoozed_meeting_ids = {}
    app._schedule_ui_update = lambda: None
    scheduled = []

    monkeypatch.setattr(meeting_bar, "RECORDING_REMINDER_SECONDS", 120)
    monkeypatch.setattr(
        meeting_bar,
        "current_calendar_meeting",
        lambda now, require_video_call=False: meeting,
    )
    monkeypatch.setattr(
        meeting_bar, "callAfter", lambda callback, value: scheduled.append((callback, value))
    )

    app._check_recording_reminder(datetime.datetime(2026, 8, 13, 9, 2))
    assert app._pending_reminder is None

    app._check_recording_reminder(datetime.datetime(2026, 8, 13, 9, 2, 1))
    app._check_recording_reminder(datetime.datetime(2026, 8, 13, 9, 2, 6))

    assert app._pending_reminder == meeting
    assert scheduled == [(app._show_recording_reminder, meeting)]


def test_recording_reminder_ignores_time_block_without_video_call(tmp_path, monkeypatch):
    calendar = tmp_path / "outlook.org"
    calendar.write_text(
        "* Weekly review <2026-08-14 Fri 14:30-15:30>\n"
        "  :PROPERTIES:\n"
        "  :ORGANIZER: organizer@example.com\n"
        "  :END:\n"
    )
    monkeypatch.setattr(meeting_bar, "CALENDAR_ORG", str(calendar))
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = False
    app._busy = False
    app._pending_reminder = None
    app._handled_meeting_ids = set()
    app._snoozed_meeting_ids = {}
    scheduled = []
    app._schedule_ui_update = lambda: scheduled.append("ui")
    monkeypatch.setattr(
        meeting_bar,
        "callAfter",
        lambda callback, value: scheduled.append((callback, value)),
    )

    app._check_recording_reminder(datetime.datetime(2026, 8, 14, 14, 59))

    assert app._pending_reminder is None
    assert scheduled == []


def test_busy_start_does_not_dismiss_pending_reminder(monkeypatch):
    meeting = meeting_bar.CalendarMeeting(
        "Morning Sync",
        datetime.datetime(2026, 8, 13, 9, 0),
        datetime.datetime(2026, 8, 13, 9, 30),
        has_video_call=True,
    )
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = False
    app._busy = True
    app._pending_reminder = meeting
    app._handled_meeting_ids = set()
    app._snoozed_meeting_ids = {}

    monkeypatch.setattr(
        meeting_bar,
        "current_calendar_meeting",
        lambda now, require_video_call=False: meeting,
    )

    app._check_recording_reminder(datetime.datetime(2026, 8, 13, 9, 5))

    assert app._pending_reminder == meeting
    assert meeting.occurrence_id not in app._handled_meeting_ids


def test_room_recording_uses_only_physical_microphone(monkeypatch):
    meeting = meeting_bar.CalendarMeeting(
        "Tablet Meeting",
        datetime.datetime(2026, 8, 13, 9, 0),
        datetime.datetime(2026, 8, 13, 9, 30),
    )
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = False
    app._busy = False
    app._pending_reminder = meeting
    app._handled_meeting_ids = set()
    app._confirm_app = None
    app._confirm_count = 0
    app._schedule_ui_update = lambda: None
    sender_calls = []
    api_calls = []

    monkeypatch.setattr(meeting_bar, "find_mic_device", lambda: "Desk Microphone")
    monkeypatch.setattr(
        meeting_bar, "start_sender", lambda device, mic=None: sender_calls.append((device, mic))
    )
    monkeypatch.setattr(
        meeting_bar,
        "transcriber_start",
        lambda title, capture_mode: api_calls.append((title, capture_mode))
        or {"status": "recording"},
    )
    monkeypatch.setattr(meeting_bar.time, "sleep", lambda _seconds: None)

    app._do_start(
        meeting.title,
        "Room",
        True,
        capture_mode="room",
        expected_end=meeting.end,
        calendar_meeting=meeting,
    )

    assert sender_calls == [("Desk Microphone", None)]
    assert api_calls == [("Tablet Meeting", "room")]
    assert app._recording_capture_mode == "room"
    assert app._recording_expected_end == meeting.end
    assert meeting.occurrence_id in app._handled_meeting_ids


def test_standard_auto_recording_inherits_calendar_deadline(monkeypatch):
    meeting = meeting_bar.CalendarMeeting(
        "Back-to-back Call",
        datetime.datetime(2026, 8, 13, 9, 0),
        datetime.datetime(2026, 8, 13, 9, 30),
        has_video_call=True,
    )
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = False
    app._busy = False
    app._pending_reminder = None
    app._handled_meeting_ids = set()
    app._confirm_app = None
    app._confirm_count = 0
    app._schedule_ui_update = lambda: None

    monkeypatch.setattr(meeting_bar, "find_best_device", lambda: ("BlackHole 2ch", "full"))
    monkeypatch.setattr(meeting_bar, "find_mic_device", lambda: "Desk Microphone")
    monkeypatch.setattr(meeting_bar, "start_sender", lambda *_args, **_kwargs: 4242)
    monkeypatch.setattr(
        meeting_bar,
        "transcriber_start",
        lambda *_args, **_kwargs: {"status": "recording"},
    )
    monkeypatch.setattr(meeting_bar.time, "sleep", lambda _seconds: None)

    app._do_start(
        meeting.title,
        "Teams",
        True,
        calendar_meeting=meeting,
    )

    assert app._recording_expected_end == meeting.end


def test_manual_recording_does_not_inherit_calendar_deadline(monkeypatch):
    meeting = meeting_bar.CalendarMeeting(
        "Time Block",
        datetime.datetime(2026, 8, 13, 9, 0),
        datetime.datetime(2026, 8, 13, 9, 30),
    )
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = False
    app._busy = False
    app._pending_reminder = None
    app._handled_meeting_ids = set()
    app._confirm_app = None
    app._confirm_count = 0
    app._schedule_ui_update = lambda: None

    monkeypatch.setattr(meeting_bar, "find_best_device", lambda: ("BlackHole 2ch", "full"))
    monkeypatch.setattr(meeting_bar, "find_mic_device", lambda: "Desk Microphone")
    monkeypatch.setattr(meeting_bar, "start_sender", lambda *_args, **_kwargs: 4242)
    monkeypatch.setattr(
        meeting_bar,
        "transcriber_start",
        lambda *_args, **_kwargs: {"status": "recording"},
    )
    monkeypatch.setattr(meeting_bar.time, "sleep", lambda _seconds: None)

    app._do_start(
        meeting.title,
        "Manual",
        False,
        calendar_meeting=meeting,
    )

    assert app._recording_expected_end is None


def test_notification_action_starts_room_recording():
    meeting = meeting_bar.CalendarMeeting(
        "Tablet Meeting",
        datetime.datetime(2026, 8, 13, 9, 0),
        datetime.datetime(2026, 8, 13, 9, 30),
    )
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._pending_reminder = meeting
    started = []
    app._start_room_recording = lambda value: started.append(value)

    class Notification:
        data = {"kind": "recording_reminder", "occurrence_id": meeting.occurrence_id}
        activation_type = "action_button_clicked"

    app._on_notification(Notification())

    assert started == [meeting]


def test_room_recording_auto_stops_after_calendar_grace(monkeypatch):
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = True
    app._recording_auto = True
    app._recording_app = "Room"
    app._recording_capture_mode = "room"
    app._recording_expected_end = datetime.datetime.now() - datetime.timedelta(minutes=3)
    app._busy = False
    app._detection_enabled = False
    app._transcriber_text = ""
    app._pending_reminder = None
    app._schedule_ui_update = lambda: None
    app._check_recording_reminder = lambda _now: None
    stops = []

    class ImmediateThread:
        def __init__(self, target, args=(), kwargs=None, daemon=None):
            self.target = target
            self.args = args
            self.kwargs = kwargs or {}

        def start(self):
            self.target(*self.args, **self.kwargs)

    monkeypatch.setattr(meeting_bar, "ROOM_RECORDING_END_GRACE_SECONDS", 120)
    monkeypatch.setattr(meeting_bar, "transcriber_status", lambda: {"status": "ok"})
    monkeypatch.setattr(
        meeting_bar,
        "detect_meeting",
        lambda: (_ for _ in ()).throw(AssertionError("room mode should skip app detection")),
    )
    monkeypatch.setattr(meeting_bar.threading, "Thread", ImmediateThread)
    app._do_stop = lambda: stops.append(True)

    app._poll_work()

    assert stops == [True]


def test_poll_adopts_active_transcriber_recording_after_restart(monkeypatch):
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = False
    app._busy = False
    app._detection_enabled = True
    app._transcriber_text = ""
    app._pending_reminder = None
    app._handled_meeting_ids = set()
    app._confirm_app = None
    app._confirm_count = 0
    app._suppress_auto = False
    app._schedule_ui_update = lambda: None
    app._check_recording_reminder = lambda _now: None
    status = {
        "status": "ok",
        "recording": {
            "title": "Recovered Teams Call",
            "capture_mode": "standard",
            "meeting_start": "2026-08-18T16:00:00+00:00",
        },
    }

    monkeypatch.setattr(meeting_bar, "transcriber_status", lambda: status)
    monkeypatch.setattr(meeting_bar, "detect_meeting", lambda: "Teams")
    monkeypatch.setattr(meeting_bar, "_teams_audio_session_active", lambda: True)
    monkeypatch.setattr(meeting_bar, "current_calendar_meeting", lambda _now: None)
    monkeypatch.setattr(meeting_bar, "_sender_running", lambda: 123)

    app._poll_work()

    assert app._recording is True
    assert app._recording_title == "Recovered Teams Call"
    assert app._recording_app == "Teams"
    assert app._recording_auto is True
    expected_start = (
        datetime.datetime.fromisoformat(status["recording"]["meeting_start"])
        .astimezone()
        .replace(tzinfo=None)
    )
    assert app._recording_expected_end == expected_start + datetime.timedelta(
        seconds=meeting_bar.ADOPTED_RECORDING_MAX_SECONDS
    )


def test_adopted_room_recording_without_calendar_has_safety_deadline(monkeypatch):
    app = meeting_bar.MeetingBarApp.__new__(meeting_bar.MeetingBarApp)
    app._lock = threading.Lock()
    app._recording = False
    app._busy = False
    app._handled_meeting_ids = set()
    now = datetime.datetime(2026, 8, 18, 10, 0)
    status = {
        "recording": {
            "title": "Recovered Room Meeting",
            "capture_mode": "room",
            "meeting_start": "2026-08-18T09:00:00",
        }
    }
    monkeypatch.setattr(meeting_bar, "current_calendar_meeting", lambda _now: None)
    monkeypatch.setattr(meeting_bar, "detect_meeting", lambda: None)
    monkeypatch.setattr(meeting_bar, "_sender_running", lambda: 123)

    app._adopt_transcriber_recording(status, now)

    assert app._recording_app == "Room"
    assert app._recording_auto is False
    assert app._recording_expected_end == datetime.datetime(
        2026, 8, 18, 13, 0
    )
