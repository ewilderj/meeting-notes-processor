#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "sounddevice>=0.5.0",
#     "numpy>=1.26.0",
# ]
# ///
"""
VBAN Sender — streams audio from a macOS audio device over UDP.

Captures audio from Zoom/Teams virtual audio devices (or any input device)
and sends it as VBAN protocol packets to a remote receiver.

Supports dual-input capture: capture from a primary device (e.g., BlackHole 2ch
for remote participants) AND a microphone (for your voice), keep them as
separate mono channels, and send the combined stereo stream. This eliminates
the need for external audio routing software to capture both sides of a
conversation and preserves a reliable local-speaker channel for downstream
speaker labeling.

Usage:
  uv run vban_send.py                              # list devices, then start with defaults
  uv run vban_send.py -d ZoomAudioDevice -t transcriber.example.com   # stream Zoom audio to the remote transcriber
  uv run vban_send.py -d "BlackHole 2ch" --mic Yeti -t transcriber.example.com  # remote on left, mic on right
  uv run vban_send.py --list-devices                # just list available input devices

The VBAN protocol sends PCM audio in UDP packets with a 28-byte header.
Designed to pair with vban_recv.py on the transcription appliance.
"""

import argparse
import math
import logging
import queue
import signal
import socket
import struct
import sys
import threading
import time

import numpy as np
import sounddevice as sd

# ---------------------------------------------------------------------------
# VBAN Protocol Constants
# ---------------------------------------------------------------------------

VBAN_HEADER_MAGIC = b"VBAN"
VBAN_HEADER_SIZE = 28

# Sample rate indices (VBAN specification)
VBAN_SR_TABLE = [
    6000, 12000, 24000, 48000, 96000, 192000, 384000,
    8000, 16000, 32000, 64000, 128000, 256000, 512000,
    11025, 22050, 44100, 88200, 176400, 352800, 705600,
]

# Data format
VBAN_DATATYPE_INT16 = 0x01

# Protocol / codec
VBAN_PROTOCOL_AUDIO = 0x00
VBAN_CODEC_PCM = 0x00

# Default settings
DEFAULT_SAMPLE_RATE = 48000
DEFAULT_CHANNELS = 1
DEFAULT_PORT = 6980
DEFAULT_STREAM_NAME = "MeetingAudio"
SAMPLES_PER_PACKET = 256  # sweet spot for latency vs overhead

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [vban_send] %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("vban_send")

# ---------------------------------------------------------------------------
# VBAN Packet Builder
# ---------------------------------------------------------------------------


def sr_index(rate: int) -> int:
    """Look up the VBAN sample rate index."""
    try:
        return VBAN_SR_TABLE.index(rate)
    except ValueError:
        raise ValueError(
            f"Sample rate {rate} not in VBAN spec. "
            f"Supported: {VBAN_SR_TABLE}"
        )


def build_header(
    sr_idx: int,
    samples_per_frame: int,
    channels: int,
    frame_counter: int,
    stream_name: str,
) -> bytes:
    """Build a 28-byte VBAN header."""
    # Byte 4: SR index (5 bits) | protocol (3 bits)
    sr_sub_protocol = (sr_idx & 0x1F) | ((VBAN_PROTOCOL_AUDIO & 0x07) << 5)

    # Byte 5: samples per frame - 1 (0-255)
    n_samples = (samples_per_frame - 1) & 0xFF

    # Byte 6: channels - 1 (0-255)
    n_channels = (channels - 1) & 0xFF

    # Byte 7: data format (3 bits) | codec (5 bits)
    data_format = (VBAN_DATATYPE_INT16 & 0x07) | ((VBAN_CODEC_PCM & 0x1F) << 3)

    # Stream name: 16 bytes, null-padded
    name_bytes = stream_name.encode("ascii")[:16].ljust(16, b"\x00")

    # Frame counter: 4 bytes little-endian
    counter_bytes = struct.pack("<I", frame_counter & 0xFFFFFFFF)

    return (
        VBAN_HEADER_MAGIC
        + struct.pack("BBBB", sr_sub_protocol, n_samples, n_channels, data_format)
        + name_bytes
        + counter_bytes
    )


# ---------------------------------------------------------------------------
# Audio Helpers
# ---------------------------------------------------------------------------


def to_mono(data: np.ndarray) -> np.ndarray:
    """Downmix audio to mono. Input shape: (frames,) or (frames, channels).

    Returns shape (frames, 1) suitable for VBAN packetization.
    """
    if data.ndim == 1:
        return data.reshape(-1, 1)
    if data.shape[1] == 1:
        return data
    # Average all channels to mono
    return data.mean(axis=1, keepdims=True)


class AudioLevelMeter:
    """Track RMS and peak levels between periodic log snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sum_squares = 0.0
        self._peak = 0.0
        self._sample_count = 0

    def observe(self, data: np.ndarray) -> None:
        if data.size == 0:
            return
        arr = np.asarray(data, dtype=np.float32)
        peak = float(np.max(np.abs(arr)))
        sum_squares = float(np.sum(arr * arr))
        sample_count = int(arr.size)
        with self._lock:
            self._sum_squares += sum_squares
            self._peak = max(self._peak, peak)
            self._sample_count += sample_count

    def snapshot(self) -> tuple[float | None, float | None]:
        with self._lock:
            sample_count = self._sample_count
            if sample_count == 0:
                return None, None
            rms = math.sqrt(self._sum_squares / sample_count)
            peak = self._peak
            self._sum_squares = 0.0
            self._peak = 0.0
            self._sample_count = 0
        return linear_to_dbfs(rms), linear_to_dbfs(peak)


def linear_to_dbfs(value: float) -> float | None:
    if value <= 0:
        return None
    return 20.0 * math.log10(value)


def format_dbfs(dbfs: float | None) -> str:
    return "-inf dBFS" if dbfs is None else f"{dbfs:.1f} dBFS"


# ---------------------------------------------------------------------------
# Device Helpers
# ---------------------------------------------------------------------------


def list_input_devices():
    """List available macOS audio input devices."""
    devices = sd.query_devices()
    print("\nAvailable input devices:")
    print("-" * 60)
    for i, d in enumerate(devices):
        if d["max_input_channels"] > 0:
            marker = " ★" if "zoom" in d["name"].lower() or "teams" in d["name"].lower() else ""
            print(
                f"  [{i}] {d['name']} "
                f"(ch:{d['max_input_channels']}, "
                f"rate:{d['default_samplerate']:.0f}){marker}"
            )
    print()


def find_device(name: str) -> int:
    """Find device index by partial name match (case-insensitive)."""
    devices = sd.query_devices()
    matches = []
    for i, d in enumerate(devices):
        if d["max_input_channels"] > 0 and name.lower() in d["name"].lower():
            matches.append((i, d["name"]))

    if not matches:
        raise ValueError(f"No input device matching '{name}'. Run with --list-devices.")
    if len(matches) > 1:
        names = ", ".join(f"[{i}] {n}" for i, n in matches)
        raise ValueError(f"Ambiguous: multiple devices match '{name}': {names}")

    return matches[0][0]


# ---------------------------------------------------------------------------
# Main Sender Loop
# ---------------------------------------------------------------------------


def run_sender(
    target_host: str,
    target_port: int,
    device: str | int,
    sample_rate: int,
    channels: int,
    stream_name: str,
):
    """Capture audio and send VBAN packets."""
    # Resolve device
    if isinstance(device, str):
        device_idx = find_device(device)
    else:
        device_idx = device

    dev_info = sd.query_devices(device_idx)
    device_channels = dev_info["max_input_channels"]
    logger.info(f"Audio device: [{device_idx}] {dev_info['name']} ({device_channels}ch native)")
    logger.info(f"Target: {target_host}:{target_port} stream={stream_name}")
    logger.info(f"Format: {sample_rate}Hz, mono out, int16, {SAMPLES_PER_PACKET} samples/pkt")

    # Resolve target IP
    target_ip = socket.gethostbyname(target_host)
    logger.info(f"Resolved {target_host} → {target_ip}")

    # UDP socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sr_idx = sr_index(sample_rate)
    frame_counter = 0
    packets_sent = 0
    running = True
    level_meter = AudioLevelMeter()

    def signal_handler(sig, frame):
        nonlocal running
        logger.info("Shutting down...")
        running = False

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    def audio_callback(indata, frames, time_info, status):
        nonlocal frame_counter, packets_sent
        if status:
            logger.warning(f"Audio status: {status}")
        if not running:
            raise sd.CallbackAbort

        # Downmix to mono regardless of device channel count
        mono = to_mono(indata)
        level_meter.observe(mono)

        # Convert float32 → int16
        pcm = (mono * 32767).astype(np.int16)

        # Send in chunks of SAMPLES_PER_PACKET
        offset = 0
        while offset < len(pcm):
            chunk = pcm[offset : offset + SAMPLES_PER_PACKET]
            actual_samples = len(chunk)

            header = build_header(
                sr_idx, actual_samples, 1, frame_counter, stream_name
            )
            packet = header + chunk.tobytes()

            try:
                sock.sendto(packet, (target_ip, target_port))
                frame_counter = (frame_counter + 1) & 0xFFFFFFFF
                packets_sent += 1
            except OSError as e:
                logger.error(f"Send error: {e}")

            offset += SAMPLES_PER_PACKET

    # Start audio capture — use device's native channel count, downmix in callback
    try:
        with sd.InputStream(
            device=device_idx,
            samplerate=sample_rate,
            channels=device_channels,
            dtype="float32",
            blocksize=SAMPLES_PER_PACKET,
            callback=audio_callback,
        ):
            logger.info("🎙  Streaming... (Ctrl+C to stop)")
            last_report = time.time()
            while running:
                time.sleep(0.5)
                now = time.time()
                if now - last_report >= 10:
                    pps = packets_sent / (now - last_report)
                    rms_dbfs, peak_dbfs = level_meter.snapshot()
                    logger.info(
                        "Stats: %s packets sent (%.0f/s) levels: captured rms=%s peak=%s",
                        packets_sent,
                        pps,
                        format_dbfs(rms_dbfs),
                        format_dbfs(peak_dbfs),
                    )
                    packets_sent = 0
                    last_report = now

    except sd.PortAudioError as e:
        logger.error(f"Audio error: {e}")
        logger.error("Try running with --list-devices to see available devices")
        sys.exit(1)
    finally:
        sock.close()
        logger.info("Sender stopped.")


# ---------------------------------------------------------------------------
# Dual-Input Mixed Sender
# ---------------------------------------------------------------------------


def run_sender_mixed(
    target_host: str,
    target_port: int,
    primary_device: str | int,
    mic_device: str | int,
    sample_rate: int,
    channels: int,
    stream_name: str,
    mic_gain: float = 1.0,
):
    """Capture from two audio inputs and send a speaker-preserving stereo stream.

    This opens two InputStream objects simultaneously — one for the primary
    device (e.g., BlackHole 2ch carrying remote participant audio from
    Zoom/Teams) and one for the microphone (capturing the local user's voice).
    The two streams are each downmixed to mono, then packed into a stereo
    stream:
    - left channel: primary device (remote participants)
    - right channel: microphone (local speaker)

    This eliminates the need for external audio routing to combine mic input
    with app output while preserving a reliable local-speaker channel.
    """
    # Resolve devices
    if isinstance(primary_device, str):
        primary_idx = find_device(primary_device)
    else:
        primary_idx = primary_device

    if isinstance(mic_device, str):
        mic_idx = find_device(mic_device)
    else:
        mic_idx = mic_device

    primary_info = sd.query_devices(primary_idx)
    mic_info = sd.query_devices(mic_idx)
    primary_channels = primary_info["max_input_channels"]
    mic_channels = mic_info["max_input_channels"]

    logger.info(f"Primary device: [{primary_idx}] {primary_info['name']} ({primary_channels}ch native)")
    logger.info(f"Mic device:     [{mic_idx}] {mic_info['name']} ({mic_channels}ch native)")
    logger.info(f"Target: {target_host}:{target_port} stream={stream_name}")
    if channels != 2:
        logger.info(
            "Dual-input mode forces 2 output channels so downstream code can "
            "separate remote audio from the local mic."
        )
    logger.info(
        f"Format: {sample_rate}Hz, stereo out (left=remote, right=mic), int16, "
        f"{SAMPLES_PER_PACKET} samples/pkt, mic_gain={mic_gain}"
    )

    # Resolve target IP
    target_ip = socket.gethostbyname(target_host)
    logger.info(f"Resolved {target_host} → {target_ip}")

    # UDP socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sr_idx = sr_index(sample_rate)

    # Thread-safe queues for audio data from each stream
    primary_q: queue.Queue[np.ndarray] = queue.Queue(maxsize=200)
    mic_q: queue.Queue[np.ndarray] = queue.Queue(maxsize=200)

    frame_counter = 0
    packets_sent = 0
    running = True
    primary_meter = AudioLevelMeter()
    mic_meter = AudioLevelMeter()
    output_meter = AudioLevelMeter()

    def signal_handler(sig, frame):
        nonlocal running
        logger.info("Shutting down...")
        running = False

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    def primary_callback(indata, frames, time_info, status):
        if status:
            logger.debug(f"Primary audio status: {status}")
        if not running:
            raise sd.CallbackAbort
        try:
            # Downmix to mono immediately in the callback
            mono = to_mono(indata)
            primary_meter.observe(mono)
            primary_q.put_nowait(mono)
        except queue.Full:
            pass  # drop oldest data rather than blocking the audio thread

    def mic_callback(indata, frames, time_info, status):
        if status:
            logger.debug(f"Mic audio status: {status}")
        if not running:
            raise sd.CallbackAbort
        try:
            # Downmix to mono immediately in the callback
            mono = to_mono(indata)
            mic_meter.observe(mono)
            mic_q.put_nowait(mono)
        except queue.Full:
            pass

    def mixer_thread():
        """Read from both queues, align them, and send stereo VBAN packets."""
        nonlocal frame_counter, packets_sent

        while running:
            # Get primary audio (blocking with timeout so we can check running)
            try:
                primary_data = primary_q.get(timeout=0.1)
            except queue.Empty:
                continue  # no primary data yet, keep waiting

            # Get mic audio (non-blocking — use silence if mic is behind)
            try:
                mic_data = mic_q.get_nowait()
            except queue.Empty:
                mic_data = np.zeros_like(primary_data)

            # Both are mono (frames, 1) after downmix in callbacks.
            # Ensure same frame count (trim or pad mic to match primary)
            plen = len(primary_data)
            mlen = len(mic_data)
            if mlen < plen:
                mic_data = np.pad(mic_data, ((0, plen - mlen), (0, 0)))
            elif mlen > plen:
                mic_data = mic_data[:plen]

            # Preserve speaker separation: remote audio on the left channel,
            # local microphone on the right channel.
            primary_mono = primary_data[:, 0]
            mic_mono = np.clip(mic_data[:, 0] * mic_gain, -1.0, 1.0)
            output = np.column_stack((primary_mono, mic_mono))
            output_meter.observe(output)

            # Convert float32 → int16
            pcm = (output * 32767).astype(np.int16)

            # Send in chunks of SAMPLES_PER_PACKET
            offset = 0
            while offset < len(pcm):
                chunk = pcm[offset : offset + SAMPLES_PER_PACKET]
                actual_samples = len(chunk)

                header = build_header(
                    sr_idx, actual_samples, 2, frame_counter, stream_name
                )
                packet = header + chunk.tobytes()

                try:
                    sock.sendto(packet, (target_ip, target_port))
                    frame_counter = (frame_counter + 1) & 0xFFFFFFFF
                    packets_sent += 1
                except OSError as e:
                    logger.error(f"Send error: {e}")

                offset += SAMPLES_PER_PACKET

    # Start the mixer in a background thread
    mixer = threading.Thread(target=mixer_thread, daemon=True)

    # Open each device with its native channel count — downmix happens in callbacks
    try:
        with sd.InputStream(
            device=primary_idx,
            samplerate=sample_rate,
            channels=primary_channels,
            dtype="float32",
            blocksize=SAMPLES_PER_PACKET,
            callback=primary_callback,
        ), sd.InputStream(
            device=mic_idx,
            samplerate=sample_rate,
            channels=mic_channels,
            dtype="float32",
            blocksize=SAMPLES_PER_PACKET,
            callback=mic_callback,
        ):
            mixer.start()
            logger.info(
                "🎙  Streaming (speaker-preserving mode)... (Ctrl+C to stop)"
            )
            last_report = time.time()
            while running:
                time.sleep(0.5)
                now = time.time()
                if now - last_report >= 10:
                    pps = packets_sent / (now - last_report)
                    pq = primary_q.qsize()
                    mq = mic_q.qsize()
                    primary_rms, primary_peak = primary_meter.snapshot()
                    mic_rms, mic_peak = mic_meter.snapshot()
                    output_rms, output_peak = output_meter.snapshot()
                    warning = ""
                    if primary_rms is None:
                        warning = " WARNING: primary input is silent; check SoundSource/BlackHole routing"
                    elif primary_rms <= -55.0:
                        warning = " WARNING: primary input is very low; check SoundSource/BlackHole routing and app output level"
                    logger.info(
                        "Stats: %s pkts (%.0f/s) queues: primary=%s mic=%s "
                        "levels: primary rms=%s peak=%s mic rms=%s peak=%s "
                        "output rms=%s peak=%s%s",
                        packets_sent,
                        pps,
                        pq,
                        mq,
                        format_dbfs(primary_rms),
                        format_dbfs(primary_peak),
                        format_dbfs(mic_rms),
                        format_dbfs(mic_peak),
                        format_dbfs(output_rms),
                        format_dbfs(output_peak),
                        warning,
                    )
                    packets_sent = 0
                    last_report = now

    except sd.PortAudioError as e:
        logger.error(f"Audio error: {e}")
        logger.error("Try running with --list-devices to see available devices")
        sys.exit(1)
    finally:
        running = False
        mixer.join(timeout=2)
        sock.close()
        logger.info("Mixed sender stopped.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description="VBAN audio sender — streams from macOS audio device over UDP",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --list-devices
  %(prog)s -d ZoomAudioDevice -t transcriber.example.com
  %(prog)s -d "BlackHole 2ch" --mic Yeti -t transcriber.example.com    # mix app audio + mic
  %(prog)s -d "Microsoft Teams" -t transcriber.example.com -r 48000
  %(prog)s -d 9 -t 192.0.2.5 -p 6980
        """,
    )
    parser.add_argument(
        "-d", "--device",
        default="ZoomAudioDevice",
        help="Input device name (partial match) or index (default: ZoomAudioDevice)",
    )
    parser.add_argument(
        "--mic",
        default=None,
        help="Secondary mic device to mix with primary (enables dual-input mode)",
    )
    parser.add_argument(
        "--mic-gain",
        type=float,
        default=1.0,
        help="Gain multiplier for mic audio in mixed mode (default: 1.0)",
    )
    parser.add_argument(
        "-t", "--target",
        default="127.0.0.1",
        help="Target hostname or IP to send VBAN stream to (default: 127.0.0.1)",
    )
    parser.add_argument(
        "-p", "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"UDP port (default: {DEFAULT_PORT})",
    )
    parser.add_argument(
        "-r", "--rate",
        type=int,
        default=DEFAULT_SAMPLE_RATE,
        help=f"Sample rate in Hz (default: {DEFAULT_SAMPLE_RATE})",
    )
    parser.add_argument(
        "-c", "--channels",
        type=int,
        default=DEFAULT_CHANNELS,
        help=f"Number of channels (default: {DEFAULT_CHANNELS})",
    )
    parser.add_argument(
        "-s", "--stream-name",
        default=DEFAULT_STREAM_NAME,
        help=f"VBAN stream name (default: {DEFAULT_STREAM_NAME})",
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="List available input devices and exit",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )

    args = parser.parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    if args.list_devices:
        list_input_devices()
        sys.exit(0)

    # Allow device to be specified as integer index
    try:
        device = int(args.device)
    except ValueError:
        device = args.device

    # Dual-input mixed mode or single-device mode
    if args.mic:
        try:
            mic = int(args.mic)
        except ValueError:
            mic = args.mic

        run_sender_mixed(
            target_host=args.target,
            target_port=args.port,
            primary_device=device,
            mic_device=mic,
            sample_rate=args.rate,
            channels=args.channels,
            stream_name=args.stream_name,
            mic_gain=args.mic_gain,
        )
    else:
        run_sender(
            target_host=args.target,
            target_port=args.port,
            device=device,
            sample_rate=args.rate,
            channels=args.channels,
            stream_name=args.stream_name,
        )


if __name__ == "__main__":
    main()
