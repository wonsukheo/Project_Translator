import collections
import io
import math
import os
import queue
import socket
import struct
import threading
import time
import wave
from pathlib import Path

import numpy as np
import webrtcvad
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

load_dotenv(Path(__file__).with_name(".env"))

# --- Network & Protocol ---
HOST = "0.0.0.0"
PORT = 5000
UDP_DISCOVERY_PORT = 5001
PROJECT_TAG = "RESPEAKER_FLEX"
SERVER_HOST = (
    "".join(ch for ch in socket.gethostname() if 32 <= ord(ch) < 127 and ch != "|")[:24]
    or "PC"
)
DISCOVER_MAGIC = "RESPEAKER_DISCOVER"
DISCOVER_REPLY = f"RESPEAKER_SERVER:{PORT}|{PROJECT_TAG}|{SERVER_HOST}".encode("ascii")

PKT_AUDIO = 0x01       # stereo 16-bit PCM (L, R)
PKT_DOA = 0x02
PKT_AUDIO_MONO = 0x03  # mono 16-bit PCM (R)
HDR_FMT = "<2sBBI"
HDR_SIZE = struct.calcsize(HDR_FMT)
DOA_FMT = "<IHHff"
DOA_SIZE = struct.calcsize(DOA_FMT)

# --- Audio & VAD Settings ---
SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
FRAME_MS = 30
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000         # 480 samples
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH             # 960 bytes (mono)
VAD_MODE = 2                                           # 0 (permissive) ~ 3 (aggressive)
PRE_ROLL_FRAMES = 10                                   # ~300 ms before speech starts
END_SILENCE_FRAMES = 20                                # ~600 ms silence ends utterance
MIN_SPEECH_FRAMES = 8                                  # ~240 ms minimum speech to send
MAX_UTTERANCE_FRAMES = 400                             # ~12 s hard cap per chunk

MODEL_NAME = "gemini-3.5-flash-lite"


class TranslationResult(BaseModel):
    language: str
    transcript: str
    english: str


def circular_mean_deg(angles_deg):
    """Wrap-safe average so 355° and 5° average to 0° instead of 180°."""
    if not angles_deg:
        return None
    sin_sum = sum(math.sin(math.radians(a)) for a in angles_deg)
    cos_sum = sum(math.cos(math.radians(a)) for a in angles_deg)
    if abs(sin_sum) < 1e-6 and abs(cos_sum) < 1e-6:
        return None
    deg = math.degrees(math.atan2(sin_sum, cos_sum))
    return deg + 360.0 if deg < 0 else deg


def normalize_to_wav_bytes(pcm_mono_bytes):
    samples = np.frombuffer(pcm_mono_bytes, dtype=np.int16).astype(np.float32)
    peak = float(np.max(np.abs(samples))) if samples.size > 0 else 0.0
    if peak > 0:
        samples = np.clip(samples * (23000.0 / peak), -32768, 32767)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(samples.astype(np.int16).tobytes())
    return buf.getvalue()


def read_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = conn.recv(n - len(buf))
        except socket.timeout:
            continue
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def read_header(conn):
    while True:
        b = read_exact(conn, 1)
        if b is None:
            return None
        if b != b"\xAA":
            continue
        b2 = read_exact(conn, 1)
        if b2 is None:
            return None
        if b2 != b"\x55":
            continue
        rest = read_exact(conn, HDR_SIZE - 2)
        if rest is None:
            return None
        _, ptype, _, plen = struct.unpack(HDR_FMT, b"\xAA\x55" + rest)
        return ptype, plen


def udp_discovery_loop(stop_event):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        udp.bind((HOST, UDP_DISCOVERY_PORT))
        udp.settimeout(0.5)
        last_log = {}
        print(f"[UDP] Discovery on {HOST}:{UDP_DISCOVERY_PORT} -> {DISCOVER_REPLY.decode('ascii')}")
        while not stop_event.is_set():
            try:
                data, addr = udp.recvfrom(256)
            except socket.timeout:
                continue
            except OSError:
                break
            msg = data.decode("ascii", errors="ignore").strip()
            if msg == DISCOVER_MAGIC or msg == f"{DISCOVER_MAGIC}|{PROJECT_TAG}":
                udp.sendto(DISCOVER_REPLY, addr)
                now = time.monotonic()
                if now - last_log.get(addr[0], 0.0) >= 5.0:
                    last_log[addr[0]] = now
                    print(f"[UDP] Replied to {addr[0]}:{addr[1]}")


def ai_worker(task_q, stop_event, api_key):
    client = genai.Client(api_key=api_key)
    while not stop_event.is_set() or not task_q.empty():
        try:
            item = task_q.get(timeout=0.5)
        except queue.Empty:
            continue

        utter_id, duration_s, doa_deg, pcm_bytes = item
        angle_str = f"{doa_deg:3.0f}°" if doa_deg is not None else " -- "
        t0 = time.monotonic()
        try:
            wav_bytes = normalize_to_wav_bytes(pcm_bytes)
            resp = client.models.generate_content(
                model=MODEL_NAME,
                contents=[
                    types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                    "Transcribe the speech accurately and translate it to natural English. "
                    "If there is no intelligible speech, return empty strings.",
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=TranslationResult,
                    thinking_config=types.ThinkingConfig(
                        thinking_level=types.ThinkingLevel.MINIMAL
                    ),
                ),
            )
            dt = time.monotonic() - t0
            res = resp.parsed
            if isinstance(res, TranslationResult) and (res.transcript.strip() or res.english.strip()):
                print(
                    f"\n[#{utter_id:03d} | {angle_str} | {duration_s:.1f}s | {dt:.2f}s] "
                    f"({res.language}) {res.transcript}\n"
                    f"   -> EN: {res.english}",
                    flush=True,
                )
        except Exception as e:
            print(f"[AI ERROR #{utter_id:03d}] {e}", flush=True)
        finally:
            task_q.task_done()


def main():
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("Missing GEMINI_API_KEY in server\\.env")
        return

    stop_event = threading.Event()
    task_q = queue.Queue()

    disc_thread = threading.Thread(target=udp_discovery_loop, args=(stop_event,), daemon=True)
    worker_thread = threading.Thread(target=ai_worker, args=(task_q, stop_event, api_key), daemon=True)
    disc_thread.start()
    worker_thread.start()

    vad = webrtcvad.Vad(VAD_MODE)
    utter_id = 0

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((HOST, PORT))
            srv.listen(1)
            srv.settimeout(1.0)
            print(f"[TCP] Live translator listening on {HOST}:{PORT} ... (Ctrl+C to stop)")

            while True:
                try:
                    conn, addr = srv.accept()
                except socket.timeout:
                    continue

                conn.settimeout(1.0)
                print(f"[TCP] Connected from {addr}")

                pcm_tail = bytearray()
                pre_roll = collections.deque(maxlen=PRE_ROLL_FRAMES)
                speech_frames = []
                speech_doa_angles = []
                in_speech = False
                speech_count = 0
                silence_count = 0
                latest_doa = None
                latest_speech_flag = 0

                with conn:
                    while True:
                        hdr = read_header(conn)
                        if hdr is None:
                            break
                        ptype, plen = hdr
                        if plen == 0:
                            continue
                        if plen > 65536:
                            continue
                        payload = read_exact(conn, plen)
                        if payload is None:
                            break

                        if ptype == PKT_DOA and plen == DOA_SIZE:
                            _, doa_deg, speech_flag, _, _ = struct.unpack(DOA_FMT, payload)
                            latest_speech_flag = speech_flag
                            latest_doa = doa_deg if (speech_flag == 1 and doa_deg <= 359) else None
                            if in_speech and latest_doa is not None:
                                speech_doa_angles.append(latest_doa)

                        elif ptype in (PKT_AUDIO, PKT_AUDIO_MONO):
                            if ptype == PKT_AUDIO:
                                # Stereo -> extract Channel R (index 1)
                                stereo = np.frombuffer(payload, dtype=np.int16)
                                mono_chunk = stereo[1::2].tobytes()
                            else:
                                mono_chunk = payload

                            pcm_tail.extend(mono_chunk)
                            while len(pcm_tail) >= FRAME_BYTES:
                                frame = bytes(pcm_tail[:FRAME_BYTES])
                                del pcm_tail[:FRAME_BYTES]
                                is_sp = vad.is_speech(frame, SAMPLE_RATE)

                                if not in_speech:
                                    pre_roll.append(frame)
                                    if is_sp:
                                        in_speech = True
                                        speech_frames = list(pre_roll)
                                        speech_doa_angles = [latest_doa] if (latest_speech_flag == 1 and latest_doa is not None) else []
                                        speech_count = 1
                                        silence_count = 0
                                else:
                                    speech_frames.append(frame)
                                    if is_sp:
                                        speech_count += 1
                                        silence_count = 0
                                    else:
                                        silence_count += 1

                                    if silence_count >= END_SILENCE_FRAMES or len(speech_frames) >= MAX_UTTERANCE_FRAMES:
                                        if speech_count >= MIN_SPEECH_FRAMES:
                                            utter_id += 1
                                            pcm_data = b"".join(speech_frames)
                                            dur = len(speech_frames) * FRAME_MS / 1000.0
                                            avg_deg = circular_mean_deg(speech_doa_angles)
                                            task_q.put((utter_id, dur, avg_deg, pcm_data))
                                        in_speech = False
                                        speech_frames = []
                                        speech_doa_angles = []
                                        speech_count = 0
                                        silence_count = 0
                                        pre_roll.clear()

                print(f"[TCP] Disconnected from {addr}")
    except KeyboardInterrupt:
        print("\nStopping live translator...")
    finally:
        stop_event.set()
        disc_thread.join(timeout=1.0)
        worker_thread.join(timeout=2.0)
        print("Stopped cleanly.")


if __name__ == "__main__":
    main()