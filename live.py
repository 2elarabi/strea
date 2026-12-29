#!/usr/bin/env python3
"""Preview HLS via GitHub Codespaces port 8888. GitHub controls who can open the port.

python3 live.py restart --ask            # prompt without echo
python3 live.py start                    # STREAM_URL or a silent test pattern
python3 live.py init                     # create optional dev container auto-start config
python3 live.py status                   # player and playlist addresses
python3 live.py check-public             # verify unauthenticated access without changing settings
python3 live.py stop                     # stop this preview only
"""
from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import http.client
import http.server
import json
import os
import io
import tarfile
import zipfile
import re
import secrets
import shutil
import signal
import subprocess as sp
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

SCRIPT = Path(__file__).resolve()
CACHE = Path.home() / ".cache" / "codespace-hls"
ROOT = CACHE / hashlib.sha256(os.fsencode(SCRIPT)).hexdigest()[:12]
MEDIA = ROOT / "media"
STATE, LOCK, STOP, LOG = [ROOT / x for x in ("state.json", "lock", "stop", "events.log")]
PORT = 8888
LOCAL = f"http://127.0.0.1:{PORT}"
PLAYLIST = "stream.m3u8"
SEGMENT = re.compile(r"s[a-f0-9]{12}_\d+\.ts")
PLAYER_VERSION = "1.7.5"
PLAYER_PATH = CACHE / f"hls-{PLAYER_VERSION}.min.js"
PLAYER_LOCK = threading.Lock()
PLAYER_RETRY_AT = 0.0
STALE_AFTER = 75
MAX_RETRIES = 3
QUITTING = threading.Event()


def event(msg):
    # Log controlled messages only. FFmpeg can print the input URL on errors.
    with LOG.open("a", encoding="utf8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S  ") + msg + "\n")


def init():
    os.umask(0o077)
    MEDIA.mkdir(mode=0o700, parents=True, exist_ok=True)


def init_codespace():
    """Generate the same configuration that ships with the ZIP. Never overwrite a project."""
    base = SCRIPT.parent
    config = base / ".devcontainer" / "devcontainer.json"
    if SCRIPT.name != "live.py":
        raise RuntimeError("Rename the downloaded file to live.py before using init.")
    if ((base / ".devcontainer.json").exists() or config.exists()
            or any(config.parent.glob("*/devcontainer.json"))):
        print("An existing dev container was left unchanged. See the README for integration.")
        return
    config.parent.mkdir(exist_ok=True)
    data = {
        "name": "HLS preview",
        "image": "mcr.microsoft.com/devcontainers/python:1-3.12-bookworm",
        "forwardPorts": [PORT],
        "portsAttributes": {str(PORT): {"label": "HLS preview", "onAutoForward": "notify"}},
        "otherPortsAttributes": {"onAutoForward": "ignore"},
        "postCreateCommand": ["python3", "live.py", "setup"],
        "postStartCommand": ["python3", "live.py", "start", "--background"],
        "remoteUser": "vscode",
    }
    with config.open("x", encoding="utf8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    print("Created .devcontainer/devcontainer.json. Commit it with live.py, then rebuild the container.")


def write_state(info):
    tmp = STATE.with_suffix(".new")
    tmp.write_text(json.dumps(info), encoding="utf8")
    tmp.replace(STATE)


def read_state():
    try:
        return json.loads(STATE.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}


def running():
    with LOCK.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def preview_base():
    name = os.getenv("CODESPACE_NAME")
    domain = os.getenv("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN") or "app.github.dev"
    return f"https://{name}-{PORT}.{domain}" if name else LOCAL


def ffmpeg_setup():
    if shutil.which("ffmpeg"):
        return
    sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
    if not shutil.which("apt-get") or (sudo and not shutil.which("sudo")):
        raise RuntimeError("Install FFmpeg first. This script targets Debian/Ubuntu Codespaces.")
    print("Installing FFmpeg with apt-get …", flush=True)
    sp.run([*sudo, "apt-get", "update", "-qq"], check=True)
    sp.run([*sudo, "apt-get", "install", "-y", "--no-install-recommends", "ffmpeg"], check=True)
    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg is not on PATH after installation.")


def download_player():
    """Fetch a pinned player distribution once. Never unpack arbitrary archive paths."""
    name = f"hls.js-{PLAYER_VERSION}"
    sources = [
        f"https://github.com/video-dev/hls.js/releases/download/v{PLAYER_VERSION}/release.zip",
        f"https://registry.npmjs.org/hls.js/-/{name}.tgz",
    ]
    for url in sources:
        try:
            with urllib.request.urlopen(url, timeout=12) as r:
                raw = r.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024:
                continue
            if url.endswith(".zip"):
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    js_name = next(n for n in z.namelist() if n == "dist/hls.min.js" or n.endswith("/dist/hls.min.js"))
                    with z.open(js_name) as f:
                        js = f.read(3_000_001)
                    licenses = [n for n in z.namelist() if n.rsplit("/", 1)[-1] in ("LICENSE", "LICENSE.txt")]
                    license_text = z.read(licenses[0]) if licenses and z.getinfo(licenses[0]).file_size < 100000 else b""
            else:
                with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
                    js = tar.extractfile("package/dist/hls.min.js").read(3_000_001)
                    license_text = tar.extractfile("package/LICENSE").read(100000) if "package/LICENSE" in tar.getnames() else b""
            if not (30000 <= len(js) <= 3_000_000) or b"Hls" not in js or b"<html" in js[:512].lower():
                continue
            if not license_text:
                license_url = f"https://raw.githubusercontent.com/video-dev/hls.js/v{PLAYER_VERSION}/LICENSE"
                with urllib.request.urlopen(license_url, timeout=8) as r:
                    license_text = r.read(100000)
            if not license_text.strip() or b"*/" in license_text:
                continue
            return b"/*! HLS.js " + PLAYER_VERSION.encode() + b"\n" + license_text + b"\n*/\n" + js
        except (OSError, ValueError, EOFError, RuntimeError, StopIteration, KeyError,
                zipfile.BadZipFile, tarfile.TarError, http.client.HTTPException):
            continue
    return None


def get_player():
    global PLAYER_RETRY_AT
    with PLAYER_LOCK:
        if PLAYER_PATH.is_file():
            return PLAYER_PATH.read_bytes()
        if time.monotonic() < PLAYER_RETRY_AT:
            return None
        data = download_player()
        if not data:
            PLAYER_RETRY_AT = time.monotonic() + 60
            event("Could not download HLS.js. Check outbound HTTPS and retry python3 live.py setup.")
            return None
        temp = PLAYER_PATH.with_suffix("." + secrets.token_hex(6) + ".part")
        try:
            temp.write_bytes(data)
            temp.replace(PLAYER_PATH)
        finally:
            temp.unlink(missing_ok=True)
        return data


def command(source, transcode, generation):
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    if source:
        # Only trusted live HTTP(S) sources. Do not allow input playlists to read local files.
        cmd += ["-protocol_whitelist", "http,https,tcp,tls,crypto",
                "-rw_timeout", "15000000", "-reconnect", "1",
                "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
                "-reconnect_on_http_error", "429,5xx", "-reconnect_delay_max", "5",
                "-i", source, "-map", "0:v:0", "-map", "0:a:0?"]
    else:
        cmd += ["-re", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25",
                "-re", "-f", "lavfi", "-i", "anullsrc=cl=stereo:r=48000",
                "-map", "0:v:0", "-map", "1:a:0"]
    if transcode or not source:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-threads", "2",
                "-pix_fmt", "yuv420p", "-crf", "24", "-sc_threshold", "0",
                "-force_key_frames", "expr:gte(t,n_forced*4)"]
    else:
        cmd += ["-c:v", "copy"]
    return cmd + ["-c:a", "aac", "-ac", "2", "-ar", "48000", "-b:a", "128k",
                  "-f", "hls", "-hls_time", "4", "-hls_list_size", "6",
                  "-hls_delete_threshold", "2", "-hls_start_number_source", "epoch",
                  "-hls_flags", "delete_segments+omit_endlist+temp_file",
                  "-hls_segment_filename", f"s{generation}_%d.ts", PLAYLIST]


def clear_media():
    # Never remove arbitrary files or touch the repository.
    for p in MEDIA.iterdir():
        if p.name.removesuffix(".tmp") == PLAYLIST or SEGMENT.fullmatch(p.name.removesuffix(".tmp")):
            p.unlink(missing_ok=True)


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "HLSPreview"
    sys_version = ""

    def log_message(self, *_):
        pass

    def headers_for(self, code, mime, size):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Range, Content-Type")
        self.send_header("Cache-Control", "no-store, no-cache, max-age=0, must-revalidate")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def do_OPTIONS(self):
        self.headers_for(204, "text/plain", 0)

    def do_HEAD(self):
        self.respond(False)

    def do_GET(self):
        self.respond(True)

    def respond(self, body):
        path = self.path.partition("?")[0]
        try:
            if path in ("/", "/index.html"):
                self.headers_for(200, "text/html; charset=utf-8", len(PAGE))
                if body:
                    self.wfile.write(PAGE)
                return
            if path == "/hls.min.js":
                js = get_player()
                self.headers_for(200 if js else 503, "application/javascript", len(js or b""))
                if body and js:
                    self.wfile.write(js)
                return
            name = path[1:]
            if name == PLAYLIST:
                mime = "application/vnd.apple.mpegurl"
            elif SEGMENT.fullmatch(name):
                mime = "video/mp2t"
            else:
                self.headers_for(404, "text/plain", 0)
                return
            # Only the two explicitly allowed media file formats can be read.
            with (MEDIA / name).open("rb") as f:
                self.headers_for(200, mime, os.fstat(f.fileno()).st_size)
                if body:
                    shutil.copyfileobj(f, self.wfile)
        except FileNotFoundError:
            self.headers_for(503 if name == PLAYLIST else 404, "text/plain", 0)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass


def probe(base, generation, timeout=6, measure=False):
    """Verify this generation's HLS playlist and actual MPEG-TS bytes."""
    try:
        with urllib.request.urlopen(base + "/" + PLAYLIST, timeout=timeout) as res:
            manifest = res.read(16384).decode("utf8")
            if res.status != 200 or not manifest.startswith("#EXTM3U") or "#EXTINF:" not in manifest:
                return False
        segments = [s for s in manifest.splitlines() if SEGMENT.fullmatch(s)]
        if not segments or not segments[-1].startswith("s" + generation + "_"):
            return False
        started = time.monotonic()
        with urllib.request.urlopen(base + "/" + segments[-1], timeout=timeout) as res:
            b = res.read(377)
            if res.status != 200 or len(b) != 377 or b[::188] != b"GGG":
                return False
            if measure:
                size = len(b)
                while chunk := res.read(65536):
                    size += len(chunk)
                seconds = max(0.000001, time.monotonic() - started)
                print(f"{len(segments)} segment(s) listed. Downloaded {size:,} bytes in "
                      f"{seconds:.3f} s ({size * 8 / seconds / 1e6:.2f} Mbps).")
            return True
    except (OSError, ValueError, EOFError, http.client.HTTPException):
        return False


def check_stream(public=False):
    data = read_state()
    if not running() or data.get("phase") != "ready":
        raise RuntimeError("The stream is not ready. Run python3 live.py status.")
    lines = (MEDIA / PLAYLIST).read_text(encoding="utf8").splitlines()
    segments = [s for s in lines if SEGMENT.fullmatch(s)]
    if not segments:
        raise RuntimeError("No media segment yet. Run python3 live.py wait.")
    generation = segments[-1][1:13]
    if public:
        base = preview_base()
        if base == LOCAL or not re.fullmatch(r"https://[A-Za-z0-9.-]+", base):
            raise RuntimeError("Run check-public inside GitHub Codespaces.")
        print("Checking anonymous access to the GitHub forwarded port. Visibility will not be changed.")
        if not probe(base, generation, timeout=12, measure=True):
            raise RuntimeError("No public HLS response. Check Ports > 8888, visibility, and network access. Private ports require sign-in.")
        print("Verified public HLS URL  " + base + "/" + PLAYLIST)
    else:
        print("Checking local HLS on port 8888.")
        if not probe(LOCAL, generation, timeout=12, measure=True):
            raise RuntimeError("Failed to read the local playlist or segment. Run python3 live.py logs.")


def child_env():
    # Neither child needs the user's GitHub token or other Codespaces secrets.
    return {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")
            if k in os.environ}


def terminate(p):
    if p is not None and p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=4)
        except sp.TimeoutExpired:
            p.kill()
            p.wait()


def read_errors(p, hints):
    rules = (
        (r"40[13]|unauthorized|forbidden", "Source rejected access (401/403). Check the URL and access rules."),
        (r"404 not found|http error 404", "Source not found (404). Check the URL."),
        (r"resolve hostname|name or service not known", "Cannot resolve the source host."),
        (r"connection refused|timed out|unreachable", "Source network connection failed."),
        (r"invalid data|does not contain any stream|matches no streams", "No readable video. Use a direct live URL."),
        (r"unknown encoder|encoder .* not found", "FFmpeg needs libx264 and AAC support."),
        (r"no space left", "The Codespace is out of disk space."),
    )
    for line in p.stderr:
        for regex, hint in rules:
            if re.search(regex, line, re.I):
                hints[:] = [hint]
                break


def stopping():
    return QUITTING.is_set() or STOP.exists()


def supervise(info, source, transcode):
    ff = None
    server = None
    error = None

    def update(phase, note=""):
        new = dict(phase=phase, note=note)
        if any(info.get(k) != v for k, v in new.items()):
            info.update(new)
            write_state(info)
            event(phase.upper() + (" — " + note if note else ""))

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: QUITTING.set())
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        try:
            server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
        except OSError:
            raise RuntimeError("Port 8888 is busy. Stop its owner or use a fresh Codespace.") from None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        attempts = 0
        while not stopping():
            clear_media()
            generation = secrets.token_hex(6)
            update("starting", "Waiting for the first HLS segment.")
            ff = sp.Popen(command(source, transcode, generation), cwd=MEDIA, env=child_env(),
                          stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.PIPE, text=True, errors="replace")
            hints = []
            reader = threading.Thread(target=read_errors, args=(ff, hints), daemon=True)
            reader.start()
            since, verified, stalled = time.monotonic(), False, False
            while not stopping() and ff.poll() is None:
                manifest = MEDIA / PLAYLIST
                if manifest.exists():
                    age = time.time() - manifest.stat().st_mtime
                    if not verified and probe(LOCAL, generation, 2):
                        verified = True
                else:
                    age = time.monotonic() - since
                if age > STALE_AFTER or (not verified and time.monotonic() - since > STALE_AFTER):
                    stalled = True
                    break
                if verified:
                    if time.monotonic() - since > 120:
                        attempts = 0
                    update("ready")
                QUITTING.wait(0.6)
            terminate(ff)
            reader.join(timeout=1)
            if stopping():
                break
            problem = hints[0] if hints else ("No fresh segment for 75 s." if stalled else "FFmpeg exited.")
            if attempts >= MAX_RETRIES or "401/403" in problem or "404" in problem:
                raise RuntimeError(problem + " Check the source, then run python3 live.py restart.")
            delay = 2 ** (attempts + 1)
            attempts += 1
            update("retrying", f"{problem} Retry {attempts}/{MAX_RETRIES} in {delay}s.")
            for _ in range(2 * delay):
                if stopping():
                    break
                QUITTING.wait(0.5)
    except RuntimeError as exc:
        error = str(exc)
    except Exception as exc:
        error = f"Worker failure ({type(exc).__name__}). Check FFmpeg, permissions and disk space."
    finally:
        terminate(ff)
        if server is not None:
            server.shutdown()
            server.server_close()
        clear_media()
        update("error" if error else "stopped", error or "")


def report(wait=False):
    deadline, previous = time.monotonic() + 420, None
    while True:
        alive = running()
        data = read_state()
        phase = data.get("phase", "stopped")
        if not alive and phase != "error":
            phase = "stopped"
        if (phase, data.get("note")) != previous:
            print(f"HLS {phase.upper()}  |  {data.get('mode', '')}  |  Port {PORT}", flush=True)
            if data.get("note") and phase != "stopped":
                print(data["note"], flush=True)
            if phase == "ready":
                print("Player     " + data["base"] + "/")
                print("HLS        " + data["base"] + "/" + PLAYLIST)
                if data["base"] != LOCAL:
                    print("GitHub controls the port's visibility. Open Ports > 8888 to check it.")
                sys.stdout.flush()
            previous = phase, data.get("note")
        if not alive or phase in ("stopped", "error"):
            return 1
        if not wait or phase == "ready":
            return 0
        if time.monotonic() >= deadline:
            print("The wait ended. Check python3 live.py status")
            return 1
        time.sleep(0.5)


def stop():
    if running():
        STOP.touch()
        for _ in range(160):
            if not running():
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Shutdown in progress. Check python3 live.py status in a few seconds.")
    print("Preview stopped.")


def start(args):
    if args.private:
        print("Check Ports > 8888 > Port Visibility > Private in GitHub. This option does not change access.")
    if args.action == "start" and running():
        print("Already running. Use restart to change the source or options.")
        return report()
    source = "" if args.demo else os.getenv("STREAM_URL", "").strip()
    if args.ask:
        if not sys.stdin.isatty():
            raise RuntimeError("Run --ask in an interactive terminal or set STREAM_URL as a Codespaces secret.")
        source = getpass.getpass("Live HTTP(S) URL (hidden): ").strip()
        if not source:
            raise RuntimeError("The link was empty. No change made.")
    if source:
        try:
            u = urllib.parse.urlsplit(source)
            valid = u.scheme in ("https", "http") and u.hostname and not any(c.isspace() for c in source)
        except ValueError:
            valid = False
        if not valid:
            raise RuntimeError("Use a direct HTTP(S) live stream URL without spaces.")
    ffmpeg_setup()
    transcode = args.transcode or os.environ.get("TRANSCODE") == "1"
    if args.action == "restart":
        stop()
    with LOCK.open("a+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another launch is in progress. Run python3 live.py status.") from None
        STOP.unlink(missing_ok=True)
        LOG.write_text("", encoding="utf8")
        mode = ("demo (silent)" if not source else ("source (H.264)" if transcode else "source (video copy)"))
        info = dict(phase="starting", base=preview_base(), mode=mode, note="Waiting for the first HLS segment.")
        write_state(info)
        # The worker inherits this lock and its own session, without a terminal or unrelated secrets.
        env = dict(child_env(), STREAM_URL=source, HLS_TRANSCODE=str(int(transcode)))
        sp.Popen([sys.executable, str(SCRIPT), "_worker", str(lock.fileno())],
                 env=env, pass_fds=(lock.fileno(),), stdin=sp.DEVNULL, stdout=sp.DEVNULL,
                 stderr=sp.DEVNULL, start_new_session=True, cwd=ROOT)
    if args.background:
        print("Preview launched. Run python3 live.py wait to see the verified link.")
        return 0
    return report(wait=True)


def main():
    init()
    if len(sys.argv) == 3 and sys.argv[1] == "_worker":
        with os.fdopen(int(sys.argv[2]), "a+") as lock:
            if not os.path.samefile(lock.fileno(), LOCK):
                raise RuntimeError("Missing worker lock.")
            supervise(read_state(), os.environ.pop("STREAM_URL"), os.environ["HLS_TRANSCODE"] == "1")
        return 0
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("init", "setup", "start", "restart", "status", "wait", "check", "check-public", "logs", "stop"))
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--ask", action="store_true", help="enter the source privately in this terminal")
    source.add_argument("--demo", action="store_true", help="use the silent test pattern")
    parser.add_argument("--private", action="store_true", help="compatibility option, port visibility is set in GitHub")
    parser.add_argument("--transcode", action="store_true", help="re-encode video to H.264")
    parser.add_argument("--background", action="store_true", help="return without waiting for the first segment")
    args = parser.parse_args()
    if args.action == "init":
        init_codespace()
    elif args.action == "setup":
        ffmpeg_setup()
        print("FFmpeg is available.")
        print("HLS.js is cached." if get_player() else "HLS.js unavailable. The playlist and native HLS still work.")
    elif args.action == "stop":
        stop()
    elif args.action in ("check", "check-public"):
        check_stream(public=args.action == "check-public")
    elif args.action == "logs":
        print(LOG.read_text(encoding="utf8").strip() if LOG.is_file() else "No log yet.")
    elif args.action in ("wait", "status"):
        return report(wait=args.action == "wait")
    else:
        return start(args)
    return 0


PAGE = r"""<!doctype html>
<html lang="ar" dir="rtl"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>معاينة البث</title>
<style>
*{box-sizing:border-box}body{background:#10151c;color:#f0f4f9;margin:0;font:16px/1.55 system-ui,sans-serif}
main{width:min(940px,93%);margin:clamp(20px,6vh,65px) auto}
header,.row{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
h1{font-size:clamp(22px,4vw,30px);margin:0}#status{color:#9cb3c7;font-size:14px}#status.ok{color:#6be4bf}
video{display:block;width:100%;aspect-ratio:16/9;background:#050708;border-radius:12px;margin:18px 0}
button,input{font:inherit;border:0;border-radius:9px;padding:12px 15px}
button{cursor:pointer;background:#64e0bd;color:#071d19;font-weight:650}
button:hover{filter:brightness(1.1)}#retry{background:#253443;color:#f3f7fa}
input{width:100%;min-width:0;flex:1 1 280px;background:#1b2734;color:#d3e1ef;font:15px/1.8 monospace}
label{display:block;font-size:14px;color:#aac0d4;margin:8px 0}
</style></head><body><main>
<header><h1>معاينة البث</h1><span id="status" role="status">بانتظار أول مقطع…</span></header>
<video id="player" controls autoplay muted playsinline></video>
<label for="url">رابط قائمة HLS</label>
<div class="row">
<input dir="ltr" readonly id="url" aria-label="رابط قائمة HLS">
<button id="copy">نسخ الرابط</button><button id="retry">إعادة المحاولة</button>
</div></main>
<script src="/hls.min.js" crossorigin="anonymous" referrerpolicy="no-referrer"></script>
<script>
const el = id => document.getElementById(id), v=el('player'), url=el('url'), badge=el('status');
url.value=new URL('/stream.m3u8',location.href).href;
const note=(text,ok=false)=>{badge.textContent=text;badge.classList.toggle('ok',ok)};
el('retry').onclick=()=>location.reload();
el('copy').onclick=async()=>{
  url.focus();url.select();
  try{await navigator.clipboard.writeText(url.value);el('copy').textContent='تم النسخ'}
  catch{el('copy').textContent='انسخ النص المحدد'}
  setTimeout(()=>el('copy').textContent='نسخ الرابط',2300)
};
v.onplaying=()=>note('●  مباشر',true);
v.onpause=()=>note('متوقف مؤقتًا');
v.onwaiting=()=>note('جارٍ تحميل المقطع…');
v.oncanplay=()=>{if(v.paused)note('اضغط على زر التشغيل')};
const failed=()=>note('تعذّر التشغيل. تحقّق من المصدر وأعد المحاولة.');
v.onerror=failed;
async function load(){
  for(let i=0;i<45;i++){
    try{
      const res=await fetch(url.value,{cache:'no-store'});
      if(res.ok && (await res.text()).startsWith('#EXTM3U')){
        if(window.Hls && Hls.isSupported()){
          const hls=new Hls({liveSyncDurationCount:3});
          hls.on(Hls.Events.ERROR,(_,data)=>{if(data.fatal)failed()});
          hls.loadSource(url.value);hls.attachMedia(v);
        }else if(v.canPlayType('application/vnd.apple.mpegurl')){v.src=url.value}
        else{note('تعذّر تحميل المشغّل. تحقّق من اتصالك ثم أعد المحاولة.')}
        return;
      }
    }catch{}
    await new Promise(r=>setTimeout(r,2000));
  }
  failed();
}
load();
</script></body></html>""".encode("utf8")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped waiting. Use python3 live.py status to check the background service.")
        sys.exit(130)
    except (RuntimeError, OSError, sp.CalledProcessError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
