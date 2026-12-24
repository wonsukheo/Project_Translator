import csv
import datetime
import socket
import struct
import time
import wave

HOST = "0.0.0.0"
PORT = 5000
SAMPLE_RATE = 16000
CHANNELS = 2
SAMPLE_WIDTH = 2  # 16-bit PCM
BYTES_PER_SEC = SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH  # 64,000 B/s

PKT_AUDIO = 0x01
PKT_DOA = 0x02
HDR_FMT = "<2sBBI"
HDR_SIZE = struct.calcsize(HDR_FMT)   # 8 bytes
DOA_FMT = "<IHHff"
DOA_SIZE = struct.calcsize(DOA_FMT)   # 16 bytes
ENERGY_THRESHOLD = 150000.0           # Ignore soft breaths/clicks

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

with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, PORT))
    srv.listen(1)
    srv.settimeout(1.0)
    print(f"Listening on {HOST}:{PORT} ... (Ctrl+C to stop)")

    try:
        while True:
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue

            conn.settimeout(1.0)
            stamp = datetime.datetime.now().strftime("%H%M%S")
            wav_path = f"wifi_{stamp}.wav"
            csv_path = f"wifi_{stamp}_doa.csv"
            print(f"Connected from {addr} -> {wav_path} + {csv_path}")

            audio_bytes = 0
            t0 = time.monotonic()

            with conn, wave.open(wav_path, "wb") as wf, open(csv_path, "w", newline="") as cf:
                wf.setnchannels(CHANNELS)
                wf.setsampwidth(SAMPLE_WIDTH)
                wf.setframerate(SAMPLE_RATE)
                writer = csv.writer(cf)
                writer.writerow(["audio_sec", "esp_ms", "doa_deg", "speech", "auto_az_deg", "auto_energy"])

                while True:
                    hdr = read_header(conn)
                    if hdr is None:
                        break
                    ptype, plen = hdr
                    if plen > 65536:
                        print(f"Bad packet length: {plen}, resyncing")
                        continue
                    payload = read_exact(conn, plen)
                    if payload is None:
                        break

                    if ptype == PKT_AUDIO:
                        wf.writeframes(payload)
                        audio_bytes += len(payload)
                    elif ptype == PKT_DOA and plen == DOA_SIZE:
                        esp_ms, doa_deg, speech, auto_az, auto_en = struct.unpack(DOA_FMT, payload)
                        sec = audio_bytes / BYTES_PER_SEC
                        writer.writerow([f"{sec:.3f}", esp_ms, doa_deg, speech, f"{auto_az:.1f}", f"{auto_en:.0f}"])
                        if speech == 1 and doa_deg <= 359 and auto_en >= ENERGY_THRESHOLD:
                            print(f"[{sec:6.2f}s] DOA={doa_deg:3d} deg | az={auto_az:5.1f} | energy={auto_en:.0f}")

            elapsed = time.monotonic() - t0
            rate = audio_bytes / elapsed if elapsed > 0 else 0
            print(f"Saved {wav_path} ({audio_bytes} B, {rate:.0f} B/s) & {csv_path}")
    except KeyboardInterrupt:
        print("\nStopped cleanly.")