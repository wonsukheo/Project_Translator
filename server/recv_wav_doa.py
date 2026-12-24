import csv
import datetime
import socket
import struct
import threading
import time
import wave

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

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2  # 16-bit PCM

PKT_AUDIO = 0x01       # stereo 16-bit PCM (L, R)
PKT_DOA = 0x02
PKT_AUDIO_MONO = 0x03  # mono 16-bit PCM (R)
HDR_FMT = "<2sBBI"
HDR_SIZE = struct.calcsize(HDR_FMT)   # 8 bytes
DOA_FMT = "<IHHff"
DOA_SIZE = struct.calcsize(DOA_FMT)   # 16 bytes
ENERGY_THRESHOLD = 0.0  # Keep 0.0 because XVF3800 sometimes reports energy=0 during speech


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
        print(
            f"[UDP] Discovery listening on {HOST}:{UDP_DISCOVERY_PORT} "
            f"-> {DISCOVER_REPLY.decode('ascii')}"
        )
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
                    print(
                        f"[UDP] Discovery ping from {addr[0]}:{addr[1]} "
                        f"-> replied {DISCOVER_REPLY.decode('ascii')}"
                    )

def open_wav(wav_path, channels):
    wf = wave.open(wav_path, "wb")
    wf.setnchannels(channels)
    wf.setsampwidth(SAMPLE_WIDTH)
    wf.setframerate(SAMPLE_RATE)
    return wf


def main():
    stop_event = threading.Event()
    disc_thread = threading.Thread(target=udp_discovery_loop, args=(stop_event,), daemon=True)
    disc_thread.start()

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((HOST, PORT))
            srv.listen(1)
            srv.settimeout(1.0)
            print(f"[TCP] Listening on {HOST}:{PORT} ... (Ctrl+C to stop)")

            while True:
                try:
                    conn, addr = srv.accept()
                except socket.timeout:
                    continue

                conn.settimeout(1.0)
                stamp = datetime.datetime.now().strftime("%H%M%S")
                wav_path = f"wifi_{stamp}.wav"
                csv_path = f"wifi_{stamp}_doa.csv"
                print(f"[TCP] Connected from {addr} -> {wav_path} + {csv_path}")

                audio_bytes = 0
                channels = None
                bytes_per_sec = None
                wf = None
                pending_doa = []
                t0 = time.monotonic()

                try:
                    with conn, open(csv_path, "w", newline="") as cf:
                        writer = csv.writer(cf)
                        writer.writerow(["audio_sec", "esp_ms", "doa_deg", "speech", "auto_az_deg", "auto_energy"])

                        while True:
                            hdr = read_header(conn)
                            if hdr is None:
                                break
                            ptype, plen = hdr
                            if plen == 0:
                                continue
                            if plen > 65536:
                                print(f"Bad packet length: {plen}, resyncing")
                                continue
                            payload = read_exact(conn, plen)
                            if payload is None:
                                break

                            if ptype in (PKT_AUDIO, PKT_AUDIO_MONO):
                                pkt_ch = 1 if ptype == PKT_AUDIO_MONO else 2
                                if wf is None:
                                    channels = pkt_ch
                                    bytes_per_sec = SAMPLE_RATE * channels * SAMPLE_WIDTH
                                    wf = open_wav(wav_path, channels)
                                    mode = "MONO-R" if channels == 1 else "STEREO"
                                    print(f"[AUDIO] Detected {mode} ({SAMPLE_RATE} Hz, {channels} ch, {bytes_per_sec} B/s)")
                                    for row in pending_doa:
                                        writer.writerow(["0.000", *row])
                                    pending_doa.clear()
                                    cf.flush()
                                elif pkt_ch != channels:
                                    print(f"[WARN] Mixed audio packet type ({pkt_ch} ch vs {channels} ch), skipping")
                                    continue

                                wf.writeframes(payload)
                                audio_bytes += len(payload)

                            elif ptype == PKT_DOA and plen == DOA_SIZE:
                                esp_ms, doa_deg, speech, auto_az, auto_en = struct.unpack(DOA_FMT, payload)
                                row_rest = [esp_ms, doa_deg, speech, f"{auto_az:.1f}", f"{auto_en:.0f}"]
                                if bytes_per_sec is None:
                                    pending_doa.append(row_rest)
                                    continue

                                sec = audio_bytes / bytes_per_sec
                                writer.writerow([f"{sec:.3f}", *row_rest])
                                cf.flush()
                                if speech == 1 and doa_deg <= 359 and auto_en >= ENERGY_THRESHOLD:
                                    print(f"[{sec:6.2f}s] DOA={doa_deg:3d} deg | az={auto_az:5.1f} | energy={auto_en:.0f}")
                finally:
                    if wf is not None:
                        wf.close()
                    elapsed = time.monotonic() - t0
                    rate = audio_bytes / elapsed if elapsed > 0 else 0
                    mode = f"{channels}ch" if channels else "no-audio"
                    print(f"Saved {wav_path} ({audio_bytes} B, {rate:.0f} B/s, {mode}) & {csv_path}")
    except KeyboardInterrupt:
        print("\nStopped cleanly.")
    finally:
        stop_event.set()
        disc_thread.join(timeout=1.0)


if __name__ == "__main__":
    main()