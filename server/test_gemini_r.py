import io
import os
import sys
import wave
from pathlib import Path

import numpy as np
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel

# Load server/.env regardless of current working directory
load_dotenv(Path(__file__).with_name(".env"))


class TranslationResult(BaseModel):
    language: str
    transcript: str
    english: str


if len(sys.argv) < 2:
    print("Usage: python server\\test_gemini_r.py <path_to_wav>")
    sys.exit(1)

api_key = os.getenv("GEMINI_API_KEY")
if not api_key:
    print("Missing GEMINI_API_KEY in server\\.env")
    sys.exit(1)

wav_in = sys.argv[1]

# Stereo면 Channel R(index 1)만 추출, Mono면 그대로 사용 후 -3 dBFS로 peak normalize
with wave.open(wav_in, "rb") as wf:
    rate = wf.getframerate()
    channels = wf.getnchannels()
    raw = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16)

ch_r = (raw[1::2] if channels == 2 else raw).astype(np.float32)
peak = float(np.max(np.abs(ch_r))) if ch_r.size > 0 else 0.0
if peak > 0:
    ch_r = np.clip(ch_r * (23000.0 / peak), -32768, 32767)
mono_bytes = ch_r.astype(np.int16).tobytes()

buf = io.BytesIO()
with wave.open(buf, "wb") as out:
    out.setnchannels(1)
    out.setsampwidth(2)
    out.setframerate(rate)
    out.writeframes(mono_bytes)

client = genai.Client(api_key=api_key)
resp = client.models.generate_content(
    model="gemini-3.5-flash-lite",
    contents=[
        types.Part.from_bytes(data=buf.getvalue(), mime_type="audio/wav"),
        "Transcribe the speech accurately and translate it to natural English.",
    ],
    config=types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=TranslationResult,
        thinking_config=types.ThinkingConfig(
            thinking_level=types.ThinkingLevel.MINIMAL
        ),
    ),
)

result = resp.parsed
if isinstance(result, TranslationResult):
    print(f"[{result.language}] {result.transcript}")
    print(f"EN: {result.english}")
    print(result.model_dump_json(indent=2))
else:
    print("Fallback raw text:", resp.text)