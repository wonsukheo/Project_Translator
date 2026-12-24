import collections
import datetime
import io
import json
import math
import os
import queue
import socket
import struct
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
TCP_PORT = 5000
UDP_DISCOVERY_PORT = 5001
WEB_PORT = 8080

PROJECT_TAG = "RESPEAKER_FLEX"
SERVER_HOST = (
    "".join(ch for ch in socket.gethostname() if 32 <= ord(ch) < 127 and ch != "|")[:24]
    or "PC"
)
DISCOVER_MAGIC = "RESPEAKER_DISCOVER"
DISCOVER_REPLY = f"RESPEAKER_SERVER:{TCP_PORT}|{PROJECT_TAG}|{SERVER_HOST}".encode("ascii")

PKT_AUDIO = 0x01
PKT_DOA = 0x02
PKT_AUDIO_MONO = 0x03
HDR_FMT = "<2sBBI"
HDR_SIZE = struct.calcsize(HDR_FMT)
DOA_FMT = "<IHHff"
DOA_SIZE = struct.calcsize(DOA_FMT)

# --- Audio & VAD Settings ---
SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
FRAME_MS = 30
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * SAMPLE_WIDTH
VAD_MODE = 2
PRE_ROLL_FRAMES = 10
END_SILENCE_FRAMES = 20
MIN_SPEECH_FRAMES = 8
MAX_UTTERANCE_FRAMES = 400

MODEL_NAME = "gemini-3.5-flash-lite"

# --- SSE Broadcast State ---
clients_lock = threading.Lock()
sse_clients = []
history_lock = threading.Lock()
caption_history = collections.deque(maxlen=50)

TOPIC_INTERVAL_SEC = 45.0
TOPIC_MIN_NEW_CAPTIONS = 2
topic_lock = threading.Lock()
current_topic = {"text": "Waiting for conversation...", "time": ""}

control_lock = threading.Lock()
is_paused = False
muted_quadrants = set()  # e.g. {1} mutes RIGHT (45°–135°)


class TranslationResult(BaseModel):
    language: str
    transcript: str
    english: str
    korean: str


def broadcast_event(event_type, payload):
    msg = f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
    with clients_lock:
        dead = []
        for q in sse_clients:
            try:
                q.put_nowait(msg)
            except queue.Full:
                dead.append(q)
        for q in dead:
            sse_clients.remove(q)


def angle_to_quadrant(deg):
    if deg is None:
        return None
    a = deg % 360.0
    if a >= 315.0 or a < 45.0:
        return 0  # Front (0°)
    if a < 135.0:
        return 1  # Right (90°)
    if a < 225.0:
        return 2  # Back (180°)
    return 3      # Left (270°)


def circular_mean_deg(angles_deg):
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


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1" />
<title>ReSpeaker Live Translator</title>
<style>
  :root {
    --bg: #0b0f17;
    --card: #151c29;
    --text: #f3f6fc;
    --muted: #8b98b0;
    --led-on: #10b981;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    display: flex;
    flex-direction: column;
    height: 100dvh;
    overflow: hidden;
  }
  header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 12px 16px;
    border-bottom: 1px solid #1e293b;
  }
  header h1 { font-size: 16px; font-weight: 600; }
  #status {
    font-size: 12px;
    color: #94a3b8;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .dot {
    width: 8px; height: 8px; border-radius: 50%;
    background: #ef4444;
  }
  .dot.on { background: #22c55e; box-shadow: 0 0 8px #22c55e; }
  .controls {
    display: flex;
    gap: 8px;
    padding: 8px 16px;
    border-bottom: 1px solid #1e293b;
  }
  .ctrl-btn {
    flex: 1;
    background: #151c29;
    color: #94a3b8;
    border: 1px solid #334155;
    border-radius: 10px;
    padding: 8px 10px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }
  .ctrl-btn.active {
    color: #ffffff;
    border-color: var(--led-on);
    background: rgba(16, 185, 129, 0.18);
  }
  .topic-banner {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 10px 16px;
    background: rgba(16, 185, 129, 0.12);
    border-bottom: 1px solid rgba(16, 185, 129, 0.35);
    flex-shrink: 0;
  }
  .topic-label {
    background: var(--led-on);
    color: #06281e;
    font-size: 10px;
    font-weight: 800;
    padding: 2px 6px;
    border-radius: 6px;
    letter-spacing: 0.5px;
    flex-shrink: 0;
  }
  #topicText {
    font-size: 13px;
    font-weight: 500;
    color: #e2f8ef;
    line-height: 1.3;
  }
  .radar-wrap {
    display: flex;
    justify-content: center;
    align-items: center;
    padding: 16px 0 8px;
    flex-shrink: 0;
  }
  svg { width: 220px; height: 220px; overflow: visible; }
  .quad-arc {
    fill: none;
    stroke: #1f2937;
    stroke-width: 28;
    stroke-linecap: butt;
    transition: stroke 0.15s ease, filter 0.15s ease, opacity 0.15s ease;
    opacity: 0.45;
    cursor: pointer;
  }
  .quad-arc.lit {
    stroke: var(--led-on);
    opacity: 1;
    filter: drop-shadow(0 0 12px var(--led-on));
  }
  .quad-arc.muted {
    stroke: #ef4444 !important;
    opacity: 0.35 !important;
    stroke-dasharray: 6 6;
    filter: none !important;
  }
  .q-label { fill: #64748b; font-size: 11px; font-weight: 600; text-anchor: middle; dominant-baseline: central; }
  .center-deg { fill: #f8fafc; font-size: 28px; font-weight: 700; text-anchor: middle; dominant-baseline: central; }
  .center-sub { fill: #94a3b8; font-size: 11px; text-anchor: middle; }
  #feed {
    flex: 1;
    overflow-y: auto;
    padding: 12px 16px 24px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }
  .card {
    background: var(--card);
    border-radius: 14px;
    padding: 12px 14px;
    border-left: 4px solid var(--led-on);
    animation: fadeIn 0.2s ease;
  }
  .meta {
    display: flex;
    justify-content: space-between;
    font-size: 12px;
    color: var(--muted);
    margin-bottom: 6px;
  }
  .badge {
    font-weight: 700;
    color: #06281e;
    background: var(--led-on);
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
  }
  .english {
    font-size: 19px;
    font-weight: 600;
    line-height: 1.35;
    color: #ffffff;
  }
  @keyframes fadeIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: translateY(0); } }
</style>
</head>
<body>
<header>
  <h1>ReSpeaker Translator</h1>
  <div id="status"><span class="dot" id="dot"></span><span id="statusText">Connecting...</span></div>
</header>

<div class="controls">
  <button id="pauseBtn" class="ctrl-btn">Pause</button>
  <button id="ttsModeBtn" class="ctrl-btn">Earbud: OFF</button>
  <button id="ttsLangBtn" class="ctrl-btn active">Voice: EN</button>
</div>

<div class="topic-banner">
  <span class="topic-label">TOPIC</span>
  <span id="topicText">Waiting for conversation...</span>
</div>

<div class="radar-wrap">
  <svg viewBox="0 0 240 240">
    <!-- Q0: Front (315° -> 45°, top) -->
    <path id="q0" class="quad-arc" d="M 63.4 63.4 A 80 80 0 0 1 176.6 63.4" />
    <!-- Q1: Right (45° -> 135°, right) -->
    <path id="q1" class="quad-arc" d="M 176.6 63.4 A 80 80 0 0 1 176.6 176.6" />
    <!-- Q2: Back (135° -> 225°, bottom) -->
    <path id="q2" class="quad-arc" d="M 176.6 176.6 A 80 80 0 0 1 63.4 176.6" />
    <!-- Q3: Left (225° -> 315°, left) -->
    <path id="q3" class="quad-arc" d="M 63.4 176.6 A 80 80 0 0 1 63.4 63.4" />

    <text class="q-label" x="120" y="16">0° FRONT</text>
    <text class="q-label" x="224" y="120">90°</text>
    <text class="q-label" x="120" y="224">180° BACK</text>
    <text class="q-label" x="16" y="120">270°</text>

    <circle cx="120" cy="120" r="56" fill="#0f172a" stroke="#1e293b" stroke-width="2" />
    <text id="degText" class="center-deg" x="120" y="114">--°</text>
    <text id="qName" class="center-sub" x="120" y="140">LISTENING</text>
  </svg>
</div>

<div id="feed"></div>

<script>
const NAMES = ["FRONT", "RIGHT", "BACK", "LEFT"];
const feed = document.getElementById("feed");
const dot = document.getElementById("dot");
const statusText = document.getElementById("statusText");
const degText = document.getElementById("degText");
const qName = document.getElementById("qName");
const topicText = document.getElementById("topicText");
const pauseBtn = document.getElementById("pauseBtn");
const ttsModeBtn = document.getElementById("ttsModeBtn");
const ttsLangBtn = document.getElementById("ttsLangBtn");

let fadeTimer = null;
let mutedSet = new Set();

const TTS_MODES = ["OFF", "ON", "A"];
let ttsModeIdx = 0;          // 0=OFF, 1=ON, 2=A (Auto with cooldown)
let ttsLang = "en";          // "en" or "ko"
let lastSpeakMs = 0;
const AUTO_COOLDOWN_MS = 3500;

pauseBtn.addEventListener("click", () => fetch("/toggle-pause"));

for (let i = 0; i < 4; i++) {
  document.getElementById("q" + i).addEventListener("click", () => {
    fetch(`/toggle-mute?q=${i}`);
  });
}

ttsModeBtn.addEventListener("click", () => {
  ttsModeIdx = (ttsModeIdx + 1) % TTS_MODES.length;
  const mode = TTS_MODES[ttsModeIdx];
  ttsModeBtn.textContent = `Earbud: ${mode}`;
  ttsModeBtn.classList.toggle("active", mode !== "OFF");

  if (mode === "OFF") {
    window.speechSynthesis.cancel();
  } else {
    window.speechSynthesis.resume();
  }
});

ttsLangBtn.addEventListener("click", () => {
  ttsLang = ttsLang === "en" ? "ko" : "en";
  ttsLangBtn.textContent = `Voice: ${ttsLang.toUpperCase()}`;
  window.speechSynthesis.cancel();
});

function applyMuteStyles() {
  for (let i = 0; i < 4; i++) {
    const el = document.getElementById("q" + i);
    if (mutedSet.has(i)) el.classList.add("muted");
    else el.classList.remove("muted");
  }
}

function speakCaption(c) {
  const mode = TTS_MODES[ttsModeIdx];
  if (mode === "OFF" || !("speechSynthesis" in window)) return;

  const now = Date.now();
  if (mode === "A" && now - lastSpeakMs < AUTO_COOLDOWN_MS) return;

  const text = ttsLang === "ko" ? (c.korean || c.english) : c.english;
  if (!text) return;

  lastSpeakMs = now;
  window.speechSynthesis.cancel();
  const utt = new SpeechSynthesisUtterance(text);
  utt.lang = ttsLang === "ko" ? "ko-KR" : "en-US";
  utt.rate = 1.1;

  const voices = window.speechSynthesis.getVoices();
  const match = voices.find(v => v.lang.toLowerCase().startsWith(ttsLang));
  if (match) utt.voice = match;

  window.speechSynthesis.speak(utt);
}

function lightQuadrant(q, deg, holdMs = 900) {
  for (let i = 0; i < 4; i++) {
    const el = document.getElementById("q" + i);
    el.className.baseVal = "quad-arc" + (i === q ? " lit" : "");
  }
  applyMuteStyles();

  if (q !== null && q !== undefined) {
    degText.textContent = deg !== null ? Math.round(deg) + "°" : "--°";
    qName.textContent = NAMES[q];
    clearTimeout(fadeTimer);
    fadeTimer = setTimeout(() => {
      for (let i = 0; i < 4; i++) {
        document.getElementById("q" + i).className.baseVal = "quad-arc";
      }
      applyMuteStyles();
      qName.textContent = "LISTENING";
    }, holdMs);
  }
}

function addCaption(c) {
  const q = c.quadrant;
  const div = document.createElement("div");
  div.className = "card";
  const label = q !== null ? `${NAMES[q]} ${Math.round(c.doa_deg)}°` : "UNKNOWN";
  div.innerHTML = `
    <div class="meta">
      <span class="badge">${label}</span>
      <span>#${c.id} · ${c.lang} · ${c.time}</span>
    </div>
    <div class="english">${c.english}</div>
  `;
  feed.prepend(div);
  while (feed.children.length > 40) feed.removeChild(feed.lastChild);
}

const es = new EventSource("/events");
es.onopen = () => { dot.classList.add("on"); statusText.textContent = "Live"; };
es.onerror = () => { dot.classList.remove("on"); statusText.textContent = "Reconnecting..."; };

es.addEventListener("doa", (e) => {
  const d = JSON.parse(e.data);
  if (d.speech === 1 && d.quadrant !== null) {
    lightQuadrant(d.quadrant, d.doa_deg, 700);
  }
});

es.addEventListener("caption", (e) => {
  const c = JSON.parse(e.data);
  addCaption(c);
  if (!c.replay) speakCaption(c);
  if (c.quadrant !== null) lightQuadrant(c.quadrant, c.doa_deg, 1400);
});

es.addEventListener("topic", (e) => {
  const t = JSON.parse(e.data);
  if (t.text) topicText.textContent = t.text;
});

es.addEventListener("state", (e) => {
  const s = JSON.parse(e.data);
  pauseBtn.textContent = s.paused ? "Resume" : "Pause";
  pauseBtn.classList.toggle("active", s.paused);
  mutedSet = new Set(s.muted || []);
  applyMuteStyles();
});
</script>
</body>
</html>
"""


class QuietHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class WebHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return  # Keep terminal clean

    def do_GET(self):
        if self.path == "/" or self.path.startswith("/index"):
            data = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if self.path == "/toggle-pause":
            global is_paused
            with control_lock:
                is_paused = not is_paused
                state = {"paused": is_paused, "muted": sorted(muted_quadrants)}
            print(f"[STATE] Paused={state['paused']}", flush=True)
            broadcast_event("state", state)
            self.send_response(200)
            self.end_headers()
            return

        if self.path.startswith("/toggle-mute?q="):
            try:
                q_idx = int(self.path.split("q=")[1].split("&")[0])
                if q_idx in (0, 1, 2, 3):
                    with control_lock:
                        if q_idx in muted_quadrants:
                            muted_quadrants.remove(q_idx)
                        else:
                            muted_quadrants.add(q_idx)
                        state = {"paused": is_paused, "muted": sorted(muted_quadrants)}
                    print(f"[STATE] Muted quadrants={state['muted']}", flush=True)
                    broadcast_event("state", state)
            except ValueError:
                pass
            self.send_response(200)
            self.end_headers()
            return

        if self.path == "/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q = queue.Queue(maxsize=100)
            with clients_lock:
                sse_clients.append(q)
            try:
                with topic_lock:
                    init_topic = dict(current_topic)
                self.wfile.write(
                    f"event: topic\ndata: {json.dumps(init_topic, ensure_ascii=False)}\n\n".encode("utf-8")
                )
                with control_lock:
                    init_state = {"paused": is_paused, "muted": sorted(muted_quadrants)}
                self.wfile.write(
                    f"event: state\ndata: {json.dumps(init_state)}\n\n".encode("utf-8")
                )
                with history_lock:
                    past = list(caption_history)
                for item in past:
                    replay_item = dict(item, replay=True)
                    msg = f"event: caption\ndata: {json.dumps(replay_item, ensure_ascii=False)}\n\n".encode("utf-8")
                    self.wfile.write(msg)
                self.wfile.flush()

                while True:
                    try:
                        msg = q.get(timeout=15.0)
                        self.wfile.write(msg)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                with clients_lock:
                    if q in sse_clients:
                        sse_clients.remove(q)
            return

        self.send_response(404)
        self.end_headers()


def get_local_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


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


def ai_worker(task_q, stop_event, api_key):
    client = genai.Client(api_key=api_key)
    while not stop_event.is_set() or not task_q.empty():
        try:
            item = task_q.get(timeout=0.5)
        except queue.Empty:
            continue

        utter_id, duration_s, doa_deg, pcm_bytes = item
        t0 = time.monotonic()
        try:
            wav_bytes = normalize_to_wav_bytes(pcm_bytes)
            resp = client.models.generate_content(
                model=MODEL_NAME,
                contents=[
                    types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                    "Transcribe the speech accurately and translate it into both natural English and natural Korean. "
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
            if isinstance(res, TranslationResult) and res.english.strip():
                quad = angle_to_quadrant(doa_deg)
                angle_str = f"{doa_deg:3.0f}°" if doa_deg is not None else " -- "
                print(
                    f"[#{utter_id:03d} | {angle_str} | {duration_s:.1f}s | {dt:.2f}s] "
                    f"({res.language}) {res.english}",
                    flush=True,
                )
                payload = {
                    "id": utter_id,
                    "lang": res.language,
                    "english": res.english.strip(),
                    "korean": res.korean.strip(),
                    "doa_deg": round(doa_deg, 1) if doa_deg is not None else None,
                    "quadrant": quad,
                    "time": datetime.datetime.now().strftime("%H:%M:%S"),
                }
                with history_lock:
                    caption_history.append(payload)
                broadcast_event("caption", payload)
        except Exception as e:
            print(f"[AI ERROR #{utter_id:03d}] {e}", flush=True)
        finally:
            task_q.task_done()


def topic_worker(stop_event, api_key):
    client = genai.Client(api_key=api_key)
    last_summarized_id = 0
    last_run = time.monotonic()

    while not stop_event.is_set():
        time.sleep(2.0)
        if time.monotonic() - last_run < TOPIC_INTERVAL_SEC:
            continue

        with history_lock:
            recent = list(caption_history)[-12:]

        new_count = sum(1 for c in recent if c["id"] > last_summarized_id)
        if new_count < TOPIC_MIN_NEW_CAPTIONS:
            continue

        lines = "\n".join(f"- {c['english']}" for c in recent if c.get("english"))
        try:
            resp = client.models.generate_content(
                model=MODEL_NAME,
                contents=[
                    "Summarize what the people in this conversation are currently talking about "
                    "in ONE short, natural sentence (under 15 words). No bullet points or quotes.\n\n"
                    f"{lines}"
                ],
                config=types.GenerateContentConfig(
                    thinking_config=types.ThinkingConfig(
                        thinking_level=types.ThinkingLevel.MINIMAL
                    ),
                ),
            )
            summary = (resp.text or "").strip().replace("\n", " ")
            if summary:
                last_summarized_id = recent[-1]["id"]
                last_run = time.monotonic()
                payload = {
                    "text": summary,
                    "time": datetime.datetime.now().strftime("%H:%M:%S"),
                }
                with topic_lock:
                    current_topic.update(payload)
                print(f"[TOPIC] {summary}", flush=True)
                broadcast_event("topic", payload)
        except Exception as e:
            print(f"[TOPIC ERROR] {e}", flush=True)
            last_run = time.monotonic()


def main():
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("Missing GEMINI_API_KEY in server\\.env")
        return

    stop_event = threading.Event()
    task_q = queue.Queue()

    web_server = QuietHTTPServer((HOST, WEB_PORT), WebHandler)
    web_thread = threading.Thread(target=web_server.serve_forever, daemon=True)
    web_thread.start()

    disc_thread = threading.Thread(target=udp_discovery_loop, args=(stop_event,), daemon=True)
    worker_thread = threading.Thread(target=ai_worker, args=(task_q, stop_event, api_key), daemon=True)
    topic_thread = threading.Thread(target=topic_worker, args=(stop_event, api_key), daemon=True)
    topic_thread.start()
    disc_thread.start()
    worker_thread.start()

    local_ip = get_local_ip()
    print(f"[WEB] Open on phone browser -> http://{local_ip}:{WEB_PORT}")
    print(f"[TCP] Listening on {HOST}:{TCP_PORT} ... (Ctrl+C to stop)")

    vad = webrtcvad.Vad(VAD_MODE)
    utter_id = 0

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((HOST, TCP_PORT))
            srv.listen(1)
            srv.settimeout(1.0)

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
                        if plen == 0 or plen > 65536:
                            continue
                        payload = read_exact(conn, plen)
                        if payload is None:
                            break

                        if ptype == PKT_DOA and plen == DOA_SIZE:
                            _, doa_deg, speech_flag, _, _ = struct.unpack(DOA_FMT, payload)
                            latest_speech_flag = speech_flag
                            latest_doa = doa_deg if (speech_flag == 1 and doa_deg <= 359) else None
                            if latest_doa is not None:
                                broadcast_event("doa", {
                                    "speech": speech_flag,
                                    "doa_deg": doa_deg,
                                    "quadrant": angle_to_quadrant(doa_deg),
                                })
                            if in_speech and latest_doa is not None:
                                speech_doa_angles.append(latest_doa)

                        elif ptype in (PKT_AUDIO, PKT_AUDIO_MONO):
                            if ptype == PKT_AUDIO:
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
                                            avg_deg = circular_mean_deg(speech_doa_angles)
                                            quad = angle_to_quadrant(avg_deg)
                                            with control_lock:
                                                skip = is_paused or (quad in muted_quadrants)
                                            if not skip:
                                                utter_id += 1
                                                pcm_data = b"".join(speech_frames)
                                                dur = len(speech_frames) * FRAME_MS / 1000.0
                                                task_q.put((utter_id, dur, avg_deg, pcm_data))
                                        in_speech = False
                                        speech_frames = []
                                        speech_doa_angles = []
                                        speech_count = 0
                                        silence_count = 0
                                        pre_roll.clear()

                print(f"[TCP] Disconnected from {addr}")
    except KeyboardInterrupt:
        print("\nStopping live web translator...")
    finally:
        stop_event.set()
        web_server.shutdown()
        topic_thread.join(timeout=2.0)
        disc_thread.join(timeout=1.0)
        worker_thread.join(timeout=2.0)
        print("Stopped cleanly.")


if __name__ == "__main__":
    main()