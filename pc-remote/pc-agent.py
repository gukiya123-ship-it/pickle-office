"""PC 원격제어 에이전트 (Windows / Python 3.10+)

PC에서 이 파일 하나만 실행하면,
  1) 127.0.0.1:8765 에서 화면/조작 요청을 받고
  2) cloudflared 퀵 터널을 스스로 띄워 공개 주소를 만들고
  3) 그 주소를 주소 동기화 저장소(ntfy.sh 비공개 토픽)에 올려
     휴대폰의 'PC 원격제어' 미니앱이 열리자마자 자동으로 접속하게 한다.

터널이 끊기면 자동으로 다시 띄우고 새 주소를 다시 올린다(자가 복구).
cloudflared 가 없으면 안내만 남기고 로컬 서버는 계속 돈다.

준비:  pip install mss pillow pyautogui pyperclip
실행:  python pc-agent.py          (install-startup.bat 을 한 번 실행하면 부팅 때 자동 실행)

모든 요청은 Authorization: Bearer <토큰> 헤더가 있어야 한다. /health 도 예외가 아니다.
토큰은 PC_AGENT_TOKEN 환경변수 > pc-agent-token.txt > 내장 기본값 순으로 쓴다.

3.1 (직통 PWA 모드)
  - CORS 전면 허용(브라우저 GitHub Pages 앱에서 바로 호출)
  - /ws        순수 표준라이브러리 WebSocket: 화면 프레임 푸시 + 조작 이벤트 0-오버헤드
  - /frame.jpg raw JPEG · /act 조작 후 raw JPEG 즉시 반환(1왕복)
  - /upload_raw raw 바이너리 직통 업로드(4MB 청크, 진행률) → Downloads\\PickleRemote
  - /files/raw PC→폰 직통 바이너리 다운로드, /ai/step · /ai/models
  - /screenshot JSON(mode · since 해시로 "화면 그대로" 스킵)
  - /sysinfo /windows /window_action /clipboard /files/list /files/open /quick /shell
  - 조작 직후 0.12초 뒤 새 화면을 같은 응답에 담음(2왕복 → 1왕복)
"""

import argparse
import base64
import binascii
import hashlib
import hmac
import io
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

APP_NAME = "pickle-pc-agent"
VERSION = "3.1"
PORT = 8765
MAX_JPEG_BYTES = 170 * 1024  # 미니앱 응답 상한(192KB) 안쪽으로 유지

# 화면 모드: 폰에서 고르는 화질/속도. max 는 JPEG 바이트 상한.
MODE_PRESETS = {
    "turbo": {"width": 1280, "quality": 35, "max": 45_000},     # 초고속 720p
    "balanced": {"width": 1600, "quality": 55, "max": 110_000},  # 균형 900p
    "sharp": {"width": 1920, "quality": 75, "max": 168_000},    # 고화질 1080p
}
MODE_ALIASES = {
    "fast": "turbo", "low": "turbo", "q": "turbo",
    "std": "balanced", "standard": "balanced", "normal": "balanced",
    "high": "sharp", "hd": "sharp", "full": "sharp",
}
SHOT_WAIT = 0.12  # 조작 뒤 화면이 반영될 시간
_FRAME_LOCK = threading.Lock()
CAPTURE = {"error": ""}
# 입력 장치가 없는 환경(헤드리스 테스트)에서 조작을 성공으로 시뮬레이트한다.
DRY_RUN = os.environ.get("PC_AGENT_DRY_RUN", "").strip().lower() in ("1", "true", "yes")
TOKEN_FILE = "pc-agent-token.txt"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
KEY_RE = re.compile(r"^[A-Za-z0-9]{1,12}$")
KST = timezone(timedelta(hours=9))

# 미니앱(mini-apps/pc-remote/app.py)의 기본 토큰과 같은 값.
# 사용자는 pc-agent-token.txt 를 지우거나 고쳐서 언제든 바꿀 수 있고,
# 그때는 미니앱 '연결 설정'에 같은 토큰을 한 번 넣으면 된다.
DEFAULT_TOKEN = "3EvSGuDhlG1AumjiIjE2_O1Jbkao-4oBM0rI9fIewFc"

# 주소 동기화 저장소: ntfy.sh 의 비공개 토픽(이름을 아는 쪽만 읽고 쓸 수 있다).
# 미니앱 app.py 의 SYNC_TOPIC 과 같은 값이어야 한다.
SYNC_BASE = os.environ.get("PC_AGENT_SYNC_BASE", "https://ntfy.sh").rstrip("/")
SYNC_TOPIC = os.environ.get("PC_AGENT_SYNC_TOPIC") or (
    "picklepc-12d8482474ea5078d2ced3191557ec316d06"
)
SYNC_HEARTBEAT = 15 * 60  # 15분마다 현재 주소를 다시 올린다(주소 저장소 보관 12시간)
TUNNEL_URL_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

TOKEN = ""
TOKENS = []  # 지금 허용하는 토큰들(토큰 파일 값 + 내장 기본값)

# ---------------------------------------------------------------- 파일 받기
# 휴대폰 미니앱이 90KB 조각으로 나눠 보낸 파일을 이어 붙여 Downloads\PickleRemote 에 둔다.
DOWNLOAD_SUBDIR = ("Downloads", "PickleRemote")
UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
UPLOAD_DIR_NAME = ".incoming"
MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 파일 하나 상한
MAX_TOTAL_CHUNKS = 8000
MAX_CHUNK_B64 = 200_000  # 조각 하나(base64) 상한
PART_TTL = 24 * 60 * 60  # 하루 지난 임시 조각은 지운다
UPLOADS = {}  # upload_id -> 진행 상태(메모리)
COMPLETED = {}  # upload_id -> 끝난 업로드 결과(응답 유실 뒤 재시도 대비)
UPLOAD_LOCK = threading.Lock()
WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *{"COM%d" % i for i in range(1, 10)},
    *{"LPT%d" % i for i in range(1, 10)},
}
SCREEN = {"w": 0, "h": 0}
RUNNER = None
STARTUP_VBS_NAME = "PicklePCRemote.vbs"

TUNNEL = {
    "url": "",
    "state": "off",
    "since": 0.0,
    "restarts": 0,
    "last_error": "",
    "cloudflared": "",
}
SYNC = {"ok": None, "at": 0.0, "error": "", "sent": 0}


def log(*args):
    print(time.strftime("[%H:%M:%S]"), *args, flush=True)


def init_console():
    """콘솔이 없으면(pythonw 로 숨김 실행) pc-agent.log 로 출력을 돌린다."""
    try:
        if sys.stdout is None or sys.stderr is None:
            path = os.path.join(SCRIPT_DIR, "pc-agent.log")
            stream = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
            if sys.stdout is None:
                sys.stdout = stream
            if sys.stderr is None:
                sys.stderr = stream
    except Exception:
        pass
    try:
        sys.stdout.reconfigure(errors="replace", line_buffering=True)
        sys.stderr.reconfigure(errors="replace")
    except Exception:
        pass


def enable_dpi_awareness():
    """고해상도(DPI 150% 등)에서도 캡처 좌표와 클릭 좌표가 같아지도록."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def load_token(token_file):
    env = os.environ.get("PC_AGENT_TOKEN", "").strip()
    if env:
        return env, "환경변수 PC_AGENT_TOKEN"
    path = token_file
    if not os.path.isabs(path):
        path = os.path.join(SCRIPT_DIR, path)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
        if token:
            return token, path
    except FileNotFoundError:
        pass
    token = DEFAULT_TOKEN or secrets.token_urlsafe(32)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
    except OSError as exc:
        log("토큰 파일을 쓰지 못했습니다:", exc)
    return token, path + " (새로 만듦)"


# ------------------------------------------------------------------ 주소 동기화
def now_iso():
    return datetime.now(KST).strftime("%Y-%m-%dT%H:%M:%S%z")


def publish_endpoint(url, state="ok", note=""):
    """현재 터널 주소를 동기화 저장소에 올린다. 실패해도 에이전트는 계속 돈다."""
    payload = {
        "url": url or "",
        "state": state,
        "updated_at": now_iso(),
        "host": socket.gethostname(),
        "agent": VERSION,
        "port": PORT,
    }
    if note:
        payload["note"] = note
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "{}/{}".format(SYNC_BASE, SYNC_TOPIC),
        data=body,
        method="POST",
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "Title": "pc-remote-endpoint",
            "Tags": "desktop_computer",
            "Priority": "default",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            ok = 200 <= int(resp.status) < 300
    except (urllib.error.URLError, OSError, ValueError) as exc:
        SYNC.update(ok=False, at=time.time(), error=str(exc))
        log("[!] 주소 동기화 실패:", exc)
        return False
    SYNC.update(ok=ok, at=time.time(), error="", sent=SYNC.get("sent", 0) + 1)
    if url:
        log("[sync] 주소를 올렸습니다:", url)
    else:
        log("[sync] 주소를 비웠습니다(state={}).".format(state))
    return ok


def heartbeat_loop(stop_event):
    while not stop_event.wait(SYNC_HEARTBEAT):
        if TUNNEL.get("url"):
            publish_endpoint(TUNNEL["url"], state=TUNNEL.get("state", "ok"))


# ------------------------------------------------------------------ 터널
def find_cloudflared():
    exe = shutil.which("cloudflared")
    if exe:
        return exe
    candidates = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        profile = os.environ.get("USERPROFILE", "")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        candidates += [
            os.path.join(local, "Microsoft", "WinGet", "Links", "cloudflared.exe"),
            os.path.join(pf, "cloudflared", "cloudflared.exe"),
            os.path.join(pf86, "cloudflared", "cloudflared.exe"),
            os.path.join(profile, "cloudflared.exe"),
            os.path.join(SCRIPT_DIR, "cloudflared.exe"),
            r"C:\cloudflared\cloudflared.exe",
        ]
    else:
        candidates += [
            "/usr/local/bin/cloudflared",
            "/usr/bin/cloudflared",
            "/opt/homebrew/bin/cloudflared",
            "/snap/bin/cloudflared",
        ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return ""


class TunnelRunner(threading.Thread):
    """cloudflared 퀵 터널을 띄우고, 주소가 뜨면 알리고, 끊기면 다시 띄운다."""

    def __init__(self, local_url, on_url, stop_event):
        super().__init__(daemon=True, name="cloudflared")
        self.local_url = local_url
        self.on_url = on_url
        self.stop_event = stop_event
        self.proc = None
        self.tail = []

    def _note(self, line):
        line = ANSI_RE.sub("", line).strip()
        if not line:
            return
        self.tail.append(line)
        del self.tail[:-40]

    def _pump(self):
        """cloudflared 출력을 읽으며 터널 주소를 찾는다."""
        assert self.proc is not None and self.proc.stdout is not None
        found = ""
        for line in self.proc.stdout:
            if self.stop_event.is_set():
                return
            self._note(line)
            clean = ANSI_RE.sub("", line)
            match = TUNNEL_URL_RE.search(clean)
            if match:
                url = match.group(0)
                # 같은 주소가 반복 출력되면 무시한다.
                if url != found:
                    found = url
                    self.on_url(url)
            low = clean.lower()
            if "failed to request quick tunnel" in low or ("error" in low and "conn" in low):
                TUNNEL["last_error"] = clean.strip()[:200]
                self._note("[cloudflared] " + clean.strip()[:200])

    def run(self):
        backoff = 5
        while not self.stop_event.is_set():
            exe = find_cloudflared()
            TUNNEL["cloudflared"] = exe
            if not exe:
                TUNNEL["state"] = "missing"
                log("[!] cloudflared 를 찾지 못했습니다. 로컬 서버만 계속 실행합니다.")
                log("    관리자 PowerShell 에서 한 번만: winget install --id Cloudflare.cloudflared -e")
                log("    설치하면 다음 점검(최대 5분)에서 자동으로 터널을 켭니다.")
                if self.stop_event.wait(300):
                    return
                continue

            cmd = [exe, "tunnel", "--url", self.local_url, "--no-autoupdate"]
            log("[tunnel] cloudflared 실행:", " ".join(cmd))
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                self.proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    bufsize=1,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creationflags,
                )
            except OSError as exc:
                TUNNEL["state"] = "error"
                TUNNEL["last_error"] = str(exc)
                log("[!] cloudflared 실행 실패:", exc)
                if self.stop_event.wait(backoff):
                    return
                backoff = min(60, backoff * 2)
                continue

            TUNNEL["state"] = "starting"
            TUNNEL["last_error"] = ""
            self._pump()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            code = self.proc.returncode
            self.proc = None
            if self.stop_event.is_set():
                return

            TUNNEL["state"] = "restarting"
            TUNNEL["restarts"] = int(TUNNEL.get("restarts", 0)) + 1
            TUNNEL["url"] = ""
            TUNNEL["since"] = time.time()
            why = self.tail[-1] if self.tail else ""
            log("[tunnel] cloudflared 가 끝났습니다(code={}). {}초 뒤 다시 켭니다.".format(code, backoff))
            if why:
                log("          마지막 출력:", why[:200])
            if self.stop_event.wait(backoff):
                return
            backoff = min(60, backoff * 2)


def on_tunnel_url(url):
    TUNNEL.update(url=url, state="ok", since=time.time(), last_error="")
    log("=" * 62)
    log(" 터널 주소:", url)
    log(" 이 주소는 자동으로 휴대폰 미니앱에 동기화됩니다.")
    log("=" * 62)
    publish_endpoint(url)


# ------------------------------------------------------------------ 화면
def screen_size():
    global SCREEN
    try:
        import mss

        with mss.mss() as sct:
            mon = sct.monitors[1]
            if mon["width"] and mon["height"]:
                SCREEN = {"w": int(mon["width"]), "h": int(mon["height"])}
                return SCREEN
    except Exception as exc:
        log("화면 크기를 읽지 못했습니다:", exc)
    try:
        import tkinter

        root = tkinter.Tk()
        SCREEN = {"w": root.winfo_screenwidth(), "h": root.winfo_screenheight()}
        root.destroy()
    except Exception:
        pass
    return SCREEN


# 마우스 커서 모양(0~1 좌표, 왼쪽 위 끝점이 핫스팟). 화살표 + 꼬리.
CURSOR_SHAPE = (
    (0.00, 0.00),
    (0.00, 0.88),
    (0.21, 0.66),
    (0.34, 1.00),
    (0.50, 0.92),
    (0.37, 0.60),
    (0.62, 0.60),
)

_CURSOR_GET = {"fn": None, "tried": False}


def cursor_getter():
    """현재 마우스 좌표를 읽는 함수. Windows 는 ctypes(빠름), 그 밖에는 pyautogui."""
    if _CURSOR_GET["tried"]:
        return _CURSOR_GET["fn"]
    _CURSOR_GET["tried"] = True
    fn = None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            point = wintypes.POINT()

            def _win_pos():
                if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
                    return (int(point.x), int(point.y))
                return None

            fn = _win_pos
        except Exception as exc:
            log("Windows 커서 읽기를 준비하지 못했습니다:", exc)
            fn = None
    if fn is None:
        try:
            import pyautogui

            def _pag_pos():
                pos = pyautogui.position()
                return (int(pos[0]), int(pos[1]))

            fn = _pag_pos
        except Exception as exc:
            log("커서 위치를 읽을 수 없습니다(화면만 보냅니다):", exc)
            fn = None
    _CURSOR_GET["fn"] = fn
    return fn


def cursor_fraction(origin=(0, 0), mon_size=(1, 1)):
    """주 모니터 기준 커서 위치를 0~1 비율로 돌려준다. 모니터 밖이면 None."""
    fn = cursor_getter()
    if fn is None:
        return None
    try:
        pos = fn()
    except Exception:
        return None
    if not pos:
        return None
    mon_w = float(mon_size[0] or 1)
    mon_h = float(mon_size[1] or 1)
    fx = (float(pos[0]) - float(origin[0])) / mon_w
    fy = (float(pos[1]) - float(origin[1])) / mon_h
    if not (-0.02 <= fx <= 1.02 and -0.02 <= fy <= 1.02):
        return None  # 다른 모니터에 있으면 이 화면에는 안 그린다
    return min(1.0, max(0.0, fx)), min(1.0, max(0.0, fy))


def draw_cursor(img, fx, fy):
    """이미지 위에 흰 테두리 + 주황 마우스 포인터를 그린다(제자리 수정)."""
    from PIL import ImageDraw

    width, height = img.size
    size = max(22.0, min(64.0, width / 26.0))
    x = min(max(0.0, float(fx)), 1.0) * (width - 1)
    y = min(max(0.0, float(fy)), 1.0) * (height - 1)
    # 오른쪽/아래 가장자리에서 화살표가 잘리지 않게 안쪽으로 당긴다
    x = max(0.0, min(x, width - 1 - size * 0.66))
    y = max(0.0, min(y, height - 1 - size * 1.02))
    points = [(x + px * size, y + py * size) for px, py in CURSOR_SHAPE]
    closed = points + [points[0]]
    draw = ImageDraw.Draw(img)
    draw.line(
        closed,
        fill=(255, 255, 255),
        width=max(3, int(round(size / 5.0))),
        joint="curve",
    )
    draw.polygon(points, fill=(255, 122, 0))
    draw.line(closed, fill=(16, 16, 16), width=1, joint="curve")
    return img


def _encode_jpeg(img, q0, fx=None, fy=None, cap=None):
    """커서를 그린 뒤 품질을 낮춰 가며 cap 바이트 이하 JPEG 를 만든다."""
    limit = int(cap or MAX_JPEG_BYTES)
    frame = img
    if fx is not None and fy is not None:
        frame = img.copy()
        draw_cursor(frame, fx, fy)
    data = b""
    for q in (q0, q0 - 10, q0 - 20, q0 - 30, 30, 25):
        q = max(20, min(95, q))
        buf = io.BytesIO()
        frame.save(buf, format="JPEG", quality=q, optimize=False, progressive=False)
        data = buf.getvalue()
        if len(data) <= limit:
            return data
    return data


def grab_jpeg(quality=55, width=1280, cursor=True, max_bytes=None):
    """주 모니터를 캡처해 width 폭 JPEG 로 만든다. max_bytes 를 넘지 않게 품질/폭을 낮춘다.

    mss 는 마우스 커서를 담지 않으므로, 캡처 뒤에 현재 커서 위치를 읽어
    리사이즈된 이미지 위에 직접 그려 넣는다(폰에서 커서 위치가 바로 보이게).
    """
    import mss
    from PIL import Image

    cap = int(max_bytes or MAX_JPEG_BYTES)

    with mss.mss() as sct:
        monitor = sct.monitors[1]
        shot = sct.grab(monitor)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        origin = (int(monitor.get("left") or 0), int(monitor.get("top") or 0))
        mon_size = (
            int(monitor.get("width") or img.width),
            int(monitor.get("height") or img.height),
        )

    spot = cursor_fraction(origin, mon_size) if cursor else None
    fx, fy = spot if spot else (None, None)

    if width < 320:
        width = 320
    if img.width > width:
        height = max(1, round(img.height * width / img.width))
        img = img.resize((width, height), Image.LANCZOS)

    q0 = max(20, min(90, int(quality)))
    while True:
        data = _encode_jpeg(img, q0, fx, fy, cap)
        if len(data) <= cap:
            return data, img.width, img.height
        new_w = int(img.width * 0.8)
        if new_w < 480 or new_w >= img.width:
            return data, img.width, img.height
        height = max(1, round(img.height * new_w / img.width))
        img = img.resize((new_w, height), Image.LANCZOS)
        q0 = 60


def mode_preset(name):
    """화면 모드 이름을 (이름, 최대폭, 품질, 바이트상한) 으로 바꿔 준다."""
    key = str(name or "balanced").strip().lower()
    key = MODE_ALIASES.get(key, key)
    if key not in MODE_PRESETS:
        key = "balanced"
    p = MODE_PRESETS[key]
    return key, p["width"], p["quality"], p["max"]


def grab_frame(mode="balanced", cursor=True, max_bytes=None):
    """모드별 캡처 한 장 → (jpeg bytes, w, h, hash, mode).

    캡처가 불가능한 환경(헤드리스·잠금 화면 등)에서는 오류 대신 안내 그림을
    돌려주고 이유를 CAPTURE["error"] 에 남긴다(앱이 계속 동작하게).
    """
    name, width, quality, cap = mode_preset(mode)
    if max_bytes:
        cap = min(cap, int(max_bytes))
    try:
        with _FRAME_LOCK:
            data, w, h = grab_jpeg(quality, width, cursor=cursor, max_bytes=cap)
        CAPTURE["error"] = ""
    except Exception as exc:
        CAPTURE["error"] = "{}: {}".format(type(exc).__name__, str(exc)[:150])
        data, w, h = placeholder_jpeg(text=CAPTURE["error"])
    digest = hashlib.sha1(data).hexdigest()[:16]
    return data, w, h, digest, name


def placeholder_jpeg(w=800, h=450, text=""):
    """화면을 캡처할 수 없을 때 보여 줄 안내 이미지(진짜 JPEG)."""
    try:
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (w, h), (12, 15, 20))
        draw = ImageDraw.Draw(img)
        draw.rectangle([0, 0, w - 1, h - 1], outline=(52, 60, 74))
        draw.text((28, 24), "PC screen unavailable", fill=(210, 218, 230))
        draw.text((28, 46), (text or "capture failed")[:90], fill=(150, 160, 175))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=40)
        return buf.getvalue(), w, h
    except Exception:
        raw = base64.b64decode(
            "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
            "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAA"
            "AAAAAAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q=="
        )
        return raw, 1, 1


def attach_shot(result, body, default_shot=True):
    """조작 응답에 새 화면을 함께 담는다. 0.12초 기다렸다가 한 번만 캡처.

    body.since(직전 해시)와 같으면 image_b64 없이 unchanged=true 만 담아
    "화면 그대로"일 때 전송량을 0 으로 만든다.
    """
    if not isinstance(result, dict):
        return result
    want = body.get("shot")
    if want is None:
        want = default_shot
    if not want:
        return result
    try:
        time.sleep(SHOT_WAIT)
        data, w, h, digest, name = grab_frame(body.get("mode") or "turbo")
        since = str(body.get("since") or "").strip()
        result.update(w=w, h=h, hash=digest, image_bytes=len(data), shot_mode=name)
        if since and since == digest:
            result["unchanged"] = True
        else:
            result["unchanged"] = False
            result["image_b64"] = base64.b64encode(data).decode("ascii")
    except Exception as exc:  # 화면 캡처 실패가 조작 성공을 가리지 않게
        log("조작 뒤 화면 캡처 실패:", exc)
        result["shot_error"] = str(exc)[:180]
    return result


# ------------------------------------------------------------------ 입력
def _pyautogui():
    import pyautogui

    pyautogui.FAILSAFE = False
    pyautogui.PAUSE = 0.02
    return pyautogui


def _point(rx, ry):
    size = screen_size()
    w = size.get("w") or 1
    h = size.get("h") or 1
    x = int(max(0.0, min(1.0, float(rx))) * (w - 1))
    y = int(max(0.0, min(1.0, float(ry))) * (h - 1))
    return x, y


def do_click(rx, ry, button="left"):
    if DRY_RUN:
        return {"ok": True, "dry_run": True, "x": 0, "y": 0, "button": button}
    pyautogui = _pyautogui()
    x, y = _point(rx, ry)
    pyautogui.moveTo(x, y, duration=0)
    time.sleep(0.05)
    if button == "right":
        pyautogui.click(button="right")
    elif button == "double":
        pyautogui.click(clicks=2, interval=0.08)
    else:
        pyautogui.click()
    return {"ok": True, "x": x, "y": y, "button": button}


def do_scroll(dy, rx=None, ry=None):
    if DRY_RUN:
        return {"ok": True, "dry_run": True, "dy": int(dy)}
    pyautogui = _pyautogui()
    if rx is not None and ry is not None:
        pyautogui.moveTo(*_point(rx, ry), duration=0)
        time.sleep(0.03)
    pyautogui.scroll(int(dy))
    return {"ok": True, "dy": int(dy)}


def do_move(dx=None, dy=None, rx=None, ry=None):
    """마우스 이동. rx·ry(0~1 비율)가 있으면 그 지점으로, 없으면 현재 위치에서 dx·dy 만큼.

    상대 이동도 화면 밖으로 나가지 않게 하고, 실제로 놓인 좌표를 돌려준다
    (휴대폰에서 커서를 바로 그려 주는 데 쓴다).
    """
    if DRY_RUN:
        size = screen_size()
        return {
            "ok": True, "dry_run": True, "mode": "abs" if rx is not None else "rel",
            "x": 0, "y": 0, "screen": {"w": size.get("w") or 0, "h": size.get("h") or 0},
        }
    pyautogui = _pyautogui()
    size = screen_size()
    w = size.get("w") or 1
    h = size.get("h") or 1
    try:
        pos = pyautogui.position()
        cur_x, cur_y = int(pos[0]), int(pos[1])
    except Exception:
        cur_x, cur_y = w // 2, h // 2

    if rx is not None and ry is not None:
        x, y = _point(rx, ry)
        mode = "abs"
        pyautogui.moveTo(x, y, duration=0)
    else:
        step_x = max(-6000.0, min(6000.0, float(dx or 0)))
        step_y = max(-6000.0, min(6000.0, float(dy or 0)))
        pyautogui.moveRel(step_x, step_y, duration=0)
        mode = "rel"
        try:
            pos = pyautogui.position()
            x, y = int(pos[0]), int(pos[1])
        except Exception:
            x = max(0, min(w - 1, cur_x + int(round(step_x))))
            y = max(0, min(h - 1, cur_y + int(round(step_y))))
    return {
        "ok": True,
        "mode": mode,
        "x": x,
        "y": y,
        "from": {"x": cur_x, "y": cur_y},
        "screen": {"w": w, "h": h},
    }


def do_drag(rx1=None, ry1=None, rx2=None, ry2=None, state=None, dx=None, dy=None):
    """드래그.

    두 지점(rx1·ry1 → rx2·ry2)을 주면 화면 터치 드래그처럼 그 사이를 끈다.
    state(down|move|up)를 주면 트랙패드처럼 왼쪽 버튼을 누른 채 상대 이동한다.
    """
    if DRY_RUN:
        return {"ok": True, "dry_run": True, "mode": "rel", "state": state, "x": 0, "y": 0}
    pyautogui = _pyautogui()
    if rx1 is not None and ry1 is not None and rx2 is not None and ry2 is not None:
        x1, y1 = _point(rx1, ry1)
        x2, y2 = _point(rx2, ry2)
        pyautogui.moveTo(x1, y1, duration=0)
        time.sleep(0.08)
        pyautogui.mouseDown(button="left")
        time.sleep(0.08)
        # 중간 지점을 거쳐 가야 Windows 가 '끌기'로 받아 준다
        steps = 8
        for i in range(1, steps + 1):
            pyautogui.moveTo(
                x1 + (x2 - x1) * i / steps,
                y1 + (y2 - y1) * i / steps,
                duration=0,
            )
            time.sleep(0.012)
        time.sleep(0.06)
        pyautogui.mouseUp(button="left")
        return {
            "ok": True,
            "mode": "abs",
            "x": x2,
            "y": y2,
            "from": {"x": x1, "y": y1},
            "to": {"x": x2, "y": y2},
        }

    action = str(state or "move").strip().lower()
    if action == "move":
        moved = do_move(dx=dx or 0, dy=dy or 0)
        return {
            "ok": True,
            "mode": "rel",
            "state": "move",
            "x": moved["x"],
            "y": moved["y"],
        }
    if action == "down":
        pyautogui.mouseDown(button="left")
    elif action == "up":
        pyautogui.mouseUp(button="left")
    else:
        raise ValueError("state 는 down, move, up 중 하나여야 합니다.")
    try:
        pos = pyautogui.position()
        x, y = int(pos[0]), int(pos[1])
    except Exception:
        x = y = 0
    return {"ok": True, "mode": "rel", "state": action, "x": x, "y": y}


def do_mouse_btn(button="left", action="click"):
    """버튼 하나: click / double / down(누르고 있기) / up(놓기)."""
    if DRY_RUN:
        return {"ok": True, "dry_run": True, "button": button, "action": action, "x": 0, "y": 0}
    pyautogui = _pyautogui()
    name = str(button or "left").strip().lower()
    if name not in ("left", "right", "middle"):
        name = "left"
    how = str(action or "click").strip().lower()
    if how == "double":
        pyautogui.click(button=name, clicks=2, interval=0.08)
    elif how == "down":
        pyautogui.mouseDown(button=name)
    elif how == "up":
        pyautogui.mouseUp(button=name)
    elif how == "click":
        pyautogui.click(button=name)
    else:
        raise ValueError("action 은 click, double, down, up 중 하나여야 합니다.")
    try:
        pos = pyautogui.position()
        x, y = int(pos[0]), int(pos[1])
    except Exception:
        x = y = 0
    return {"ok": True, "button": name, "action": how, "x": x, "y": y}


def set_clipboard_text(text):
    try:
        import pyperclip

        pyperclip.copy(text)
        return "pyperclip"
    except Exception as exc:
        log("pyperclip 실패:", exc)
    if os.name != "nt":
        # Windows 가 아니면 파일로 대신 보관한다(테스트·리눅스 서버용).
        path = os.path.join(SCRIPT_DIR, "pc-agent-clipboard.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return "file"
    import ctypes
    from ctypes import wintypes

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    u32 = ctypes.windll.user32
    k32 = ctypes.windll.kernel32
    u32.OpenClipboard(None)
    try:
        u32.EmptyClipboard()
        data = text.encode("utf-16-le") + b"\x00\x00"
        handle = k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        ptr = k32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        k32.GlobalUnlock(handle)
        u32.SetClipboardData(CF_UNICODETEXT, wintypes.HANDLE(handle))
    finally:
        u32.CloseClipboard()
    return "ctypes"


def do_type(text, enter=False):
    if DRY_RUN:
        return {"ok": True, "dry_run": True, "chars": len(str(text)), "enter": bool(enter)}
    pyautogui = _pyautogui()
    text = str(text)
    method = ""
    try:
        method = set_clipboard_text(text)
        time.sleep(0.06)
        pyautogui.hotkey("ctrl", "v")
    except Exception as exc:
        log("클립보드 붙여넣기 실패:", exc)
        if all(ord(ch) < 128 for ch in text):
            pyautogui.write(text, interval=0.01)
            method = "write"
        else:
            raise RuntimeError("클립보드에 복사하지 못해 한글을 입력할 수 없습니다.")
    if enter:
        time.sleep(0.12)
        pyautogui.press("enter")
    return {"ok": True, "chars": len(text), "enter": bool(enter), "method": method}


def do_hotkey(keys):
    if not isinstance(keys, list) or not keys:
        raise ValueError("keys 배열이 필요합니다.")
    clean = []
    for key in keys:
        key = str(key).strip().lower()
        if not KEY_RE.match(key):
            raise ValueError(f"허용되지 않는 키: {key}")
        clean.append("win" if key in ("cmd", "super", "meta") else key)
    if DRY_RUN:
        return {"ok": True, "dry_run": True, "keys": clean}
    pyautogui = _pyautogui()
    if len(clean) == 1:
        pyautogui.press(clean[0])
    else:
        pyautogui.hotkey(*clean)
    return {"ok": True, "keys": clean}


def _decode(raw):
    if not raw:
        return ""
    for enc in ("utf-8", "cp949", "mbcs", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def do_exec(cmd, bg=False):
    if bg:
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        proc = subprocess.Popen(cmd, shell=True, creationflags=flags)
        return {"ok": True, "bg": True, "pid": proc.pid}
    kwargs = {"shell": True, "capture_output": True, "timeout": 8}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        done = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "error": "8초 안에 끝나지 않았습니다. 백그라운드 실행을 쓰거나 명령을 나눠 주세요.",
            "stdout": _decode(exc.stdout)[-4000:],
            "stderr": _decode(exc.stderr)[-2000:],
            "exit_code": None,
        }
    return {
        "ok": True,
        "stdout": _decode(done.stdout)[-12000:],
        "stderr": _decode(done.stderr)[-6000:],
        "exit_code": done.returncode,
    }


# ------------------------------------------------------------------ 파일 받기
def downloads_dir():
    """저장 폴더: ~/Downloads/PickleRemote (없으면 만든다).

    PC_AGENT_DOWNLOAD_DIR 환경변수로 바꿀 수 있다(테스트·다른 드라이브).
    """
    override = os.environ.get("PC_AGENT_DOWNLOAD_DIR", "").strip()
    folder = os.path.abspath(override) if override else os.path.join(
        os.path.expanduser("~"), *DOWNLOAD_SUBDIR
    )
    os.makedirs(folder, exist_ok=True)
    return folder

def incoming_dir():
    """조각을 잠시 모아 두는 폴더. 같은 드라이브라 마지막 이동이 빠르다."""
    folder = os.path.join(downloads_dir(), UPLOAD_DIR_NAME)
    os.makedirs(folder, exist_ok=True)
    return folder

def safe_filename(raw):
    """경로 탈출과 윈도우 금지 문자를 막은 파일명만 남긴다."""
    name = str(raw or "")
    # 브라우저가 경로를 붙여 보내는 경우까지 대비해 구분자 뒤만 쓴다.
    name = name.replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ord(ch) >= 32)
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    name = name.strip().strip(".")
    if not name:
        name = "upload"
    stem, ext = os.path.splitext(name)
    if stem.upper() in WINDOWS_RESERVED:
        stem = "_" + stem
    # 한글 파일명이 잘리지 않게 넉넉히 두되, 너무 길면 확장자를 살려 자른다.
    stem = stem[:120]
    ext = ext[:20]
    return (stem or "upload") + ext

def unique_path(folder, name):
    """같은 이름이 있으면 'name (1).ext' 식으로 비켜 간다."""
    stem, ext = os.path.splitext(name)
    candidate = os.path.join(folder, name)
    index = 1
    while os.path.exists(candidate):
        candidate = os.path.join(folder, "{} ({}){}".format(stem, index, ext))
        index += 1
        if index > 9999:
            candidate = os.path.join(folder, "{}-{}{}".format(stem, time.time_ns(), ext))
            break
    return candidate

def _cleanup_parts(folder):
    """오래된 임시 조각을 정리한다(업로드 시작 시 한 번)."""
    limit = time.time() - PART_TTL
    try:
        for entry in os.listdir(folder):
            if not entry.endswith(".part"):
                continue
            path = os.path.join(folder, entry)
            try:
                if os.path.getmtime(path) < limit:
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass

def upload_init(body):
    """새 업로드 시작: 이름을 정리하고 남은 조각을 지운다."""
    upload_id = str(body.get("upload_id") or "").strip()
    if not UPLOAD_ID_RE.match(upload_id):
        raise ValueError("upload_id 형식이 올바르지 않습니다.")
    try:
        total_chunks = int(body.get("total_chunks") or 0)
    except (TypeError, ValueError):
        raise ValueError("total_chunks 가 올바르지 않습니다.")
    if not 1 <= total_chunks <= MAX_TOTAL_CHUNKS:
        raise ValueError("total_chunks 범위를 벗어났습니다.")

    folder = incoming_dir()
    _cleanup_parts(folder)
    part = os.path.join(folder, upload_id + ".part")
    try:
        if os.path.exists(part):
            os.remove(part)
    except OSError:
        pass
    name = safe_filename(body.get("filename"))
    with UPLOAD_LOCK:
        UPLOADS[upload_id] = {
            "filename": name,
            "total_chunks": total_chunks,
            "next": 0,
            "size": 0,
            "part": part,
            "at": time.time(),
        }
    return {
        "ok": True,
        "upload_id": upload_id,
        "filename": name,
        "dir": downloads_dir(),
        "total_chunks": total_chunks,
        "done": False,
    }

def upload_chunk(body):
    """조각 하나를 이어 붙이고, 마지막 조각이면 최종 파일로 옮긴다."""
    upload_id = str(body.get("upload_id") or "").strip()
    if not UPLOAD_ID_RE.match(upload_id):
        raise ValueError("upload_id 형식이 올바르지 않습니다.")
    try:
        index = int(body.get("chunk_index"))
        total = int(body.get("total_chunks"))
    except (TypeError, ValueError):
        raise ValueError("chunk_index/total_chunks 가 올바르지 않습니다.")
    if not 1 <= total <= MAX_TOTAL_CHUNKS:
        raise ValueError("total_chunks 범위를 벗어났습니다.")
    if not 0 <= index < total:
        raise ValueError("chunk_index 범위를 벗어났습니다.")

    data_b64 = body.get("data_b64")
    if not isinstance(data_b64, str):
        raise ValueError("data_b64 가 비어 있습니다.")
    if len(data_b64) > MAX_CHUNK_B64:
        raise ValueError("조각이 너무 큽니다(조각을 더 작게 나눠 주세요).")
    try:
        chunk = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("data_b64 를 풀지 못했습니다.")

    with UPLOAD_LOCK:
        done_before = COMPLETED.get(upload_id)
        if done_before is not None:
            # 마지막 조각 응답이 유실돼 같은 조각을 다시 보낸 경우.
            return dict(done_before, duplicate=True)
        state = UPLOADS.get(upload_id)
        if state is None:
            # 에이전트가 다시 뜬 경우: 첫 조각부터 다시 보내야 한다.
            raise ValueError("업로드 상태가 없습니다. 처음부터 다시 보내 주세요.")
        if state["total_chunks"] != total:
            raise ValueError("total_chunks 가 처음 보낸 값과 다릅니다.")
        if index == 0:
            # 첫 조각이면 무조건 새로 쓴다(같은 upload_id 재사용 대비).
            state["next"] = 0
            state["size"] = 0
            try:
                if os.path.exists(state["part"]):
                    os.remove(state["part"])
            except OSError:
                pass
        elif index == state["next"] - 1:
            # 바로 앞 조각이 다시 온 경우(응답 유실 후 재시도): 쓰지 않고 넘긴다.
            return {
                "ok": True,
                "done": False,
                "duplicate": True,
                "upload_id": upload_id,
                "filename": state["filename"],
                "received": state["next"],
                "total_chunks": total,
                "size": state["size"],
                "dir": downloads_dir(),
            }
        elif index != state["next"]:
            raise ValueError(
                "조각 순서가 맞지 않습니다({}번을 기다리는 중).".format(state["next"])
            )
        if state["size"] + len(chunk) > MAX_UPLOAD_BYTES:
            UPLOADS.pop(upload_id, None)
            raise ValueError("파일이 너무 큽니다(512MB 제한).")

        with open(state["part"], "ab") as fh:
            fh.write(chunk)
        state["size"] += len(chunk)
        state["next"] = index + 1
        state["at"] = time.time()

        if index < total - 1:
            return {
                "ok": True,
                "done": False,
                "upload_id": upload_id,
                "filename": state["filename"],
                "received": state["next"],
                "total_chunks": total,
                "size": state["size"],
                "dir": downloads_dir(),
            }

        # 마지막 조각: 최종 이름으로 옮긴다.
        target = unique_path(downloads_dir(), state["filename"])
        size = state["size"]
        part = state["part"]
        UPLOADS.pop(upload_id, None)

    try:
        os.replace(part, target)
    except OSError as exc:
        raise RuntimeError("파일을 저장하지 못했습니다: {}".format(exc))
    log("[upload] 저장:", target, "({} bytes)".format(size))
    result = {
        "ok": True,
        "done": True,
        "upload_id": upload_id,
        "filename": os.path.basename(target),
        "saved_path": target,
        "size": size,
        "total_chunks": total,
        "dir": downloads_dir(),
    }
    with UPLOAD_LOCK:
        COMPLETED[upload_id] = result
        while len(COMPLETED) > 200:
            COMPLETED.pop(next(iter(COMPLETED)), None)
    return result

def do_open_downloads():
    """PC에서 PickleRemote 폴더를 탐색기로 연다."""
    folder = downloads_dir()
    try:
        if os.name == "nt":
            os.startfile(folder)  # noqa: S606 - 사용자가 누른 버튼으로만 실행된다
        elif sys.platform == "darwin":
            subprocess.Popen(["open", folder])
        else:
            subprocess.Popen(["xdg-open", folder])
    except Exception as exc:
        log("폴더를 열지 못했습니다:", exc)
        return {"ok": True, "opened": False, "path": folder, "note": str(exc)[:200]}
    return {"ok": True, "opened": True, "path": folder}


# ------------------------------------------------------------------ 시스템 정보
_U32_READY = {"done": False}
_GB = 1024.0 ** 3
_SYSCACHE = {"sample": None, "cpu": None, "cpu_at": 0.0, "cpu_name": "", "cpu_name_at": 0.0}


def _u32():
    """user32 를 64비트 안전한 시그니처로 준비해 돌려준다."""
    import ctypes
    from ctypes import wintypes

    u32 = ctypes.windll.user32
    if not _U32_READY["done"]:
        _U32_READY["done"] = True
        try:
            u32.GetForegroundWindow.restype = wintypes.HWND
            u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            u32.GetWindowTextLengthW.restype = ctypes.c_int
            u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            u32.GetWindowTextW.restype = ctypes.c_int
            u32.IsWindowVisible.argtypes = [wintypes.HWND]
            u32.IsIconic.argtypes = [wintypes.HWND]
            u32.IsWindow.argtypes = [wintypes.HWND]
            u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            u32.SetForegroundWindow.argtypes = [wintypes.HWND]
            u32.BringWindowToTop.argtypes = [wintypes.HWND]
            u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(ctypes.c_ulong)]
            u32.GetWindowThreadProcessId.restype = ctypes.c_ulong
        except Exception as exc:
            log("user32 시그니처 준비 실패:", exc)
    return ctypes, wintypes, u32


def _cpu_times():
    if os.name != "nt":
        return None
    try:
        ctypes, wintypes, _win = _u32()
        k32 = ctypes.windll.kernel32
        idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        if not k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return (
            (idle.dwHighDateTime << 32) | idle.dwLowDateTime,
            (kernel.dwHighDateTime << 32) | kernel.dwLowDateTime,
            (user.dwHighDateTime << 32) | user.dwLowDateTime,
        )
    except Exception:
        return None


def _cpu_percent():
    """CPU 사용률(%). psutil 없이 GetSystemTimes 두 표본의 차이로 계산한다."""
    if os.name != "nt":
        try:
            import psutil

            return round(float(psutil.cpu_percent(interval=None)), 1)
        except Exception:
            return None
    cur = _cpu_times()
    if cur is None:
        return None
    now = time.time()
    prev = _SYSCACHE.get("sample")
    if prev is None:
        _SYSCACHE["sample"] = (cur[0], cur[1], cur[2], now)
        time.sleep(0.22)
        cur = _cpu_times()
        if cur is None:
            return None
        prev = _SYSCACHE.get("sample")
        now = time.time()
    elapsed = now - float(prev[3] or 0)
    if elapsed < 0.2:
        return _SYSCACHE.get("cpu")
    idle_d = cur[0] - prev[0]
    total_d = (cur[1] - prev[1]) + (cur[2] - prev[2])
    _SYSCACHE["sample"] = (cur[0], cur[1], cur[2], now)
    if total_d <= 0:
        return _SYSCACHE.get("cpu")
    value = max(0.0, min(100.0, 100.0 * (1.0 - idle_d / float(total_d))))
    _SYSCACHE.update(cpu=round(value, 1), cpu_at=now)
    return _SYSCACHE["cpu"]


def _cpu_name():
    now = time.time()
    if _SYSCACHE["cpu_name"] and now - _SYSCACHE["cpu_name_at"] < 600:
        return _SYSCACHE["cpu_name"]
    name = ""
    if os.name == "nt":
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            )
            name = str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).strip()
            winreg.CloseKey(key)
        except Exception:
            name = ""
    if not name:
        name = platform.processor() or ""
    _SYSCACHE.update(cpu_name=name[:90], cpu_name_at=now)
    return _SYSCACHE["cpu_name"]


def _ram_info():
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                total = st.ullTotalPhys
                free = st.ullAvailPhys
                return {
                    "total_gb": round(total / _GB, 1),
                    "used_gb": round((total - free) / _GB, 1),
                    "free_gb": round(free / _GB, 1),
                    "percent": int(st.dwMemoryLoad),
                }
        except Exception:
            pass
    try:
        import psutil

        vm = psutil.virtual_memory()
        return {
            "total_gb": round(vm.total / _GB, 1),
            "used_gb": round((vm.total - vm.available) / _GB, 1),
            "free_gb": round(vm.available / _GB, 1),
            "percent": int(vm.percent),
        }
    except Exception:
        pass
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            info = {}
            for line in fh:
                parts = line.split(":")
                if len(parts) == 2:
                    info[parts[0].strip()] = parts[1].strip().split()[0]
        total = int(info.get("MemTotal", 0)) * 1024
        free = int(info.get("MemAvailable", info.get("MemFree", 0))) * 1024
        if total:
            return {
                "total_gb": round(total / _GB, 1),
                "used_gb": round((total - free) / _GB, 1),
                "free_gb": round(free / _GB, 1),
                "percent": int(round(100.0 * (total - free) / total)),
            }
    except OSError:
        pass
    return {}


def _disk_info():
    path = (os.environ.get("SystemDrive", "C:") + os.sep) if os.name == "nt" else "/"
    try:
        use = shutil.disk_usage(path)
    except OSError:
        path = os.path.expanduser("~")
        try:
            use = shutil.disk_usage(path)
        except OSError:
            return {}
    return {
        "path": path,
        "total_gb": round(use.total / _GB, 1),
        "free_gb": round(use.free / _GB, 1),
        "used_gb": round((use.total - use.free) / _GB, 1),
        "percent": int(round(100.0 * (use.total - use.free) / use.total)) if use.total else 0,
    }


def _battery_info():
    """배터리(노트북). 데스크톱이면 present=false."""
    try:
        import psutil

        bat = psutil.sensors_battery()
        if bat is not None:
            return {
                "present": True,
                "percent": int(round(bat.percent)),
                "plugged": bool(bat.power_plugged),
                "minutes": int(round(bat.secsleft / 60)) if bat.secsleft and bat.secsleft > 0 else None,
            }
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes

            class SYSTEM_POWER_STATUS(ctypes.Structure):
                _fields_ = [
                    ("ACLineStatus", ctypes.c_byte),
                    ("BatteryFlag", ctypes.c_byte),
                    ("BatteryLifePercent", ctypes.c_byte),
                    ("Reserved1", ctypes.c_byte),
                    ("BatteryLifeTime", ctypes.c_ulong),
                    ("BatteryFullLifeTime", ctypes.c_ulong),
                ]

            st = SYSTEM_POWER_STATUS()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
                flag = int(st.BatteryFlag)
                pct = int(st.BatteryLifePercent)
                if pct == 255 or flag == 128:
                    return {
                        "present": False,
                        "percent": None,
                        "plugged": st.ACLineStatus == 1,
                        "minutes": None,
                    }
                return {
                    "present": True,
                    "percent": pct,
                    "plugged": st.ACLineStatus == 1,
                    "minutes": int(st.BatteryLifeTime // 60) if st.BatteryLifeTime not in (0, 0xFFFFFFFF) else None,
                }
        except Exception:
            pass
    return {"present": False, "percent": None, "plugged": None, "minutes": None}


def _proc_name(pid):
    """PID → 실행 파일 이름(app.exe)."""
    if os.name != "nt" or not pid:
        return ""
    try:
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
        ]
        handle = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return ""
    return ""


def _window_title(hwnd):
    if os.name != "nt" or not hwnd:
        return ""
    try:
        ctypes, wintypes, u32 = _u32()
        length = int(u32.GetWindowTextLengthW(hwnd) or 0)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        u32.GetWindowTextW(hwnd, buf, length + 1)
        return " ".join(buf.value.split())[:160]
    except Exception:
        return ""


def _window_pid(hwnd):
    if os.name != "nt" or not hwnd:
        return 0
    try:
        ctypes, wintypes, u32 = _u32()
        pid = ctypes.c_ulong(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def active_window():
    if os.name != "nt":
        return {"title": "", "proc": "", "pid": 0}
    try:
        _ctypes, _wintypes, u32 = _u32()
        hwnd = u32.GetForegroundWindow()
        if not hwnd:
            return {"title": "", "proc": "", "pid": 0}
        pid = _window_pid(hwnd)
        return {"title": _window_title(hwnd), "proc": _proc_name(pid), "pid": pid}
    except Exception:
        return {"title": "", "proc": "", "pid": 0}


def _uptime_seconds():
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.windll.kernel32
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            return int(k32.GetTickCount64() // 1000)
        except Exception:
            pass
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            return int(float(fh.read().split()[0]))
    except OSError:
        return None


def _monitor_count():
    try:
        import mss

        with mss.mss() as sct:
            return max(0, len(sct.monitors) - 1)
    except Exception:
        return 0


def sys_info():
    """CPU·RAM·디스크·배터리·활성 창·호스트 정보 한 번에(외부 패키지 없이)."""
    return {
        "ok": True,
        "agent": VERSION,
        "ts": now_iso(),
        "host": socket.gethostname(),
        "os": "{} {}".format(platform.system(), platform.release()),
        "os_name": platform.platform(terse=True) if hasattr(platform, "platform") else "",
        "python": platform.python_version(),
        "uptime": _uptime_seconds(),
        "cpu": {"percent": _cpu_percent(), "name": _cpu_name(), "cores": os.cpu_count() or 0},
        "ram": _ram_info(),
        "disk": _disk_info(),
        "battery": _battery_info(),
        "window": active_window(),
        "screen": screen_size(),
        "monitors": _monitor_count(),
    }


# ------------------------------------------------------------------ 창 목록/조작
WINDOW_SKIP_TITLES = {
    "program manager", "windows input experience", "microsoft text input application",
    "default ime", "msctfime ui",
}
WINDOW_ACTIONS = ("focus", "minimize", "maximize", "restore", "close")


def list_windows(limit=80):
    """열려 있는(보이는) 창 목록. 최대 80개, 활성 창이 맨 앞."""
    if os.name != "nt":
        return {"ok": True, "windows": [], "count": 0, "foreground": 0, "note": "Windows 에서만 지원합니다."}
    try:
        ctypes, wintypes, u32 = _u32()
        dwm = ctypes.windll.dwmapi
    except Exception as exc:
        return {"ok": False, "error": "창 목록을 읽을 수 없습니다: {}".format(exc)}

    fore = int(u32.GetForegroundWindow() or 0)
    items = []

    def _cloaked(hwnd):
        try:
            value = ctypes.c_int(0)
            if dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                return value.value != 0
        except Exception:
            pass
        return False

    def _cb(hwnd, _lparam):
        try:
            if not u32.IsWindowVisible(hwnd):
                return True
            if _cloaked(hwnd):
                return True
            title = _window_title(hwnd)
            if not title or title.lower() in WINDOW_SKIP_TITLES:
                return True
            pid = _window_pid(hwnd)
            proc = _proc_name(pid)
            items.append(
                {
                    "id": int(hwnd),
                    "title": title,
                    "proc": proc,
                    "pid": pid,
                    "min": bool(u32.IsIconic(hwnd)),
                    "fore": int(hwnd) == fore,
                }
            )
        except Exception:
            pass
        return True

    try:
        EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        u32.EnumWindows(EnumProc(_cb), 0)
    except Exception as exc:
        return {"ok": False, "error": "창 목록을 읽지 못했습니다: {}".format(exc)}

    items.sort(key=lambda w: (0 if w["fore"] else 1, 0 if not w["min"] else 1, w["title"].lower()))
    try:
        limit = max(1, min(150, int(limit)))
    except (TypeError, ValueError):
        limit = 80
    return {"ok": True, "windows": items[:limit], "count": len(items), "foreground": fore, "truncated": len(items) > limit}


def do_window_action(win_id, action):
    """창 전환/최소화/최대화/복원/닫기."""
    if os.name != "nt":
        raise ValueError("Windows 에서만 지원합니다.")
    action = str(action or "").strip().lower()
    if action not in WINDOW_ACTIONS:
        raise ValueError("action 은 {} 중 하나여야 합니다.".format(", ".join(WINDOW_ACTIONS)))
    try:
        hwnd = int(win_id)
    except (TypeError, ValueError):
        raise ValueError("창 id 가 올바르지 않습니다.")
    ctypes, wintypes, u32 = _u32()
    if not u32.IsWindow(hwnd):
        raise ValueError("그 창이 이미 닫혔습니다.")
    title = _window_title(hwnd)

    if action == "close":
        WM_CLOSE = 0x0010
        u32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        return {"ok": True, "action": action, "id": hwnd, "title": title}
    if action == "minimize":
        u32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
        return {"ok": True, "action": action, "id": hwnd, "title": title}
    if action == "maximize":
        u32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
        return {"ok": True, "action": action, "id": hwnd, "title": title}
    if action == "restore":
        u32.ShowWindow(hwnd, 9)  # SW_RESTORE
        return {"ok": True, "action": action, "id": hwnd, "title": title}

    # focus: 최소화면 복원하고 맨 앞으로. 포그라운드 제한을 스레드 입력 연결로 풀어 준다.
    if u32.IsIconic(hwnd):
        u32.ShowWindow(hwnd, 9)
    ok = bool(u32.SetForegroundWindow(hwnd))
    if not ok:
        try:
            k32 = ctypes.windll.kernel32
            fg = u32.GetForegroundWindow()
            fg_thread = u32.GetWindowThreadProcessId(fg, None) if fg else 0
            my_thread = k32.GetCurrentThreadId()
            attached = False
            if fg_thread and fg_thread != my_thread:
                attached = bool(u32.AttachThreadInput(fg_thread, my_thread, True))
            ok = bool(u32.SetForegroundWindow(hwnd))
            u32.BringWindowToTop(hwnd)
            if attached:
                u32.AttachThreadInput(fg_thread, my_thread, False)
        except Exception:
            pass
    return {"ok": True, "action": "focus", "id": hwnd, "title": title, "foreground": ok}


# ------------------------------------------------------------------ 클립보드
CLIPBOARD_MAX = 200_000


def get_clipboard_text():
    """PC 클립보드의 텍스트를 읽는다(pyperclip 있으면 그것부터)."""
    text = None
    method = ""
    try:
        import pyperclip

        text = pyperclip.paste()
        method = "pyperclip"
    except Exception:
        text = None
    if text is None:
        if os.name != "nt":
            path = os.path.join(SCRIPT_DIR, "pc-agent-clipboard.txt")
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    text = fh.read()
                method = "file"
            except OSError:
                text = ""
                method = "file"
        else:
            import ctypes
            from ctypes import wintypes

            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            k32.GlobalLock.restype = ctypes.c_void_p
            u32.GetClipboardData.restype = wintypes.HANDLE
            opened = False
            for _ in range(6):
                if u32.OpenClipboard(None):
                    opened = True
                    break
                time.sleep(0.05)
            if not opened:
                raise RuntimeError("다른 프로그램이 클립보드를 쓰고 있어요. 잠시 뒤 다시 시도해 주세요.")
            try:
                handle = u32.GetClipboardData(13)  # CF_UNICODETEXT
                if not handle:
                    text = ""
                else:
                    ptr = k32.GlobalLock(handle)
                    if not ptr:
                        text = ""
                    else:
                        try:
                            text = ctypes.wstring_at(ptr)
                        finally:
                            k32.GlobalUnlock(handle)
            finally:
                u32.CloseClipboard()
            method = "ctypes"
    text = str(text or "")
    truncated = len(text) > CLIPBOARD_MAX
    return {
        "ok": True,
        "text": text[:CLIPBOARD_MAX],
        "length": len(text),
        "truncated": truncated,
        "method": method,
    }


def do_write_clipboard(text, paste=False):
    text = str(text if text is not None else "")
    if len(text) > CLIPBOARD_MAX:
        raise ValueError("클립보드에 넣을 내용이 너무 깁니다.")
    method = set_clipboard_text(text)
    pasted = False
    if paste:
        time.sleep(0.08)
        do_hotkey(["ctrl", "v"])
        pasted = True
    return {"ok": True, "chars": len(text), "method": method, "pasted": pasted}


# ------------------------------------------------------------------ PC 파일 탐색
MAX_LIST = 300
MAX_DL_CHUNK = 400_000


def _pick_dir(*candidates):
    home = os.path.expanduser("~")
    for name in candidates:
        path = os.path.join(home, *str(name).split("/"))
        if os.path.isdir(path):
            return path
    return ""


def file_roots():
    return {
        "desktop": _pick_dir("Desktop", "OneDrive/Desktop", "OneDrive/바탕 화면", "바탕 화면"),
        "downloads": _pick_dir("Downloads", "OneDrive/Downloads", "다운로드"),
        "documents": _pick_dir("Documents", "OneDrive/Documents", "OneDrive/문서", "문서"),
        "pickleremote": downloads_dir(),
        "home": os.path.expanduser("~"),
    }


def _resolve_path(root, rel):
    roots = file_roots()
    key = str(root or "downloads").strip().lower()
    base = roots.get(key)
    if not base:
        raise ValueError("그 폴더를 찾을 수 없습니다: {}".format(root))
    base = os.path.abspath(base)
    raw = str(rel or "").replace("\\", "/")
    if "\x00" in raw:
        raise ValueError("경로가 올바르지 않습니다.")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError("상위 폴더로는 이동할 수 없습니다.")
    path = os.path.abspath(os.path.join(base, *parts)) if parts else base
    if path != base and not path.startswith(base + os.sep):
        raise ValueError("폴더 밖 경로는 열 수 없습니다.")
    return path, key, base


def list_files(root="downloads", rel="", limit=MAX_LIST):
    path, key, base = _resolve_path(root, rel)
    if not os.path.isdir(path):
        raise ValueError("폴더가 아닙니다: {}".format(rel or root))
    try:
        limit = max(1, min(MAX_LIST, int(limit)))
    except (TypeError, ValueError):
        limit = MAX_LIST
    entries = []
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    is_dir = entry.is_dir()
                    st = entry.stat()
                    name = entry.name
                    if name in (".incoming",) or name.startswith("$"):
                        continue
                    entries.append(
                        {
                            "name": name[:160],
                            "dir": bool(is_dir),
                            "size": 0 if is_dir else int(st.st_size),
                            "mtime": datetime.fromtimestamp(st.st_mtime, KST).strftime("%Y-%m-%d %H:%M"),
                            "ext": ("" if is_dir else os.path.splitext(name)[1].lower().lstrip("."))[:8],
                        }
                    )
                except OSError:
                    continue
    except PermissionError:
        raise ValueError("이 폴더를 읽을 권한이 없습니다.")
    entries.sort(key=lambda e: (0 if e["dir"] else 1, e["name"].lower()))
    return {
        "ok": True,
        "root": key,
        "path": rel or "",
        "abs": path,
        "roots": {k: v for k, v in file_roots().items() if v},
        "entries": entries[:limit],
        "count": len(entries),
        "truncated": len(entries) > limit,
    }


def read_file_chunk(root="downloads", rel="", offset=0, length=90_000):
    path, _key, _base = _resolve_path(root, rel)
    if not os.path.isfile(path):
        raise ValueError("파일이 아닙니다.")
    size = os.path.getsize(path)
    try:
        off = max(0, int(offset or 0))
        ln = max(1, min(MAX_DL_CHUNK, int(length or 90_000)))
    except (TypeError, ValueError):
        raise ValueError("offset/length 가 올바르지 않습니다.")
    with open(path, "rb") as fh:
        fh.seek(off)
        data = fh.read(ln)
    nxt = off + len(data)
    return {
        "ok": True,
        "name": os.path.basename(path),
        "size": size,
        "offset": off,
        "read": len(data),
        "next": nxt,
        "done": nxt >= size,
        "data_b64": base64.b64encode(data).decode("ascii"),
    }


def do_open_path(root, rel):
    path, _key, _base = _resolve_path(root, rel)
    if not os.path.exists(path):
        raise ValueError("그 파일이나 폴더가 없습니다.")
    if os.name == "nt":
        os.startfile(path)  # noqa: S606 - 사용자가 누른 버튼으로만 실행된다
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])
    return {"ok": True, "opened": True, "path": path, "name": os.path.basename(path)}


# ------------------------------------------------------------------ 퀵 리모컨
VK = {
    "volume_mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "next": 0xB0,
    "prev": 0xB1,
    "play_pause": 0xB3,
}
LAUNCH = {
    "explorer": "explorer.exe",
    "chrome": "chrome",
    "edge": "msedge",
    "notepad": "notepad",
    "calc": "calc",
    "paint": "mspaint",
    "taskmgr": "taskmgr",
    "powershell": "powershell",
    "cmd": "cmd",
    "settings": "ms-settings:",
    "terminal": "wt",
    "camera": "microsoft.windows.camera:",
}
QUICK_CMDS = tuple(VK) + ("lock", "screen_off", "show_desktop") + tuple(LAUNCH)


def _press_vk(vk, times=1):
    import ctypes

    u32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    for _ in range(max(1, int(times))):
        u32.keybd_event(vk, 0, 0, 0)
        u32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.03)


def _start_app(target):
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(["cmd", "/c", "start", "", target], creationflags=flags)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen([target])


def do_quick(cmd):
    """볼륨·미디어·잠금·화면 끄기·앱 실행(허용 목록만)."""
    name = str(cmd or "").strip().lower()
    if name not in QUICK_CMDS:
        raise ValueError("지원하지 않는 빠른 명령입니다: {}".format(name or "(없음)"))
    if os.name != "nt":
        raise ValueError("Windows 에서만 지원합니다.")
    if name in VK:
        times = 5 if name in ("volume_up", "volume_down") else 1
        _press_vk(VK[name], times)
        return {"ok": True, "quick": name}
    if name == "lock":
        import ctypes

        ctypes.windll.user32.LockWorkStation()
        return {"ok": True, "quick": name}
    if name == "screen_off":
        import ctypes

        # WM_SYSCOMMAND / SC_MONITORPOWER 2 = 모니터 끄기(마우스·키로 다시 켜짐)
        ctypes.windll.user32.SendMessageW(0xFFFF, 0x0112, 0xF170, 2)
        return {"ok": True, "quick": name}
    if name == "show_desktop":
        do_hotkey(["win", "d"])
        return {"ok": True, "quick": name}
    _start_app(LAUNCH[name])
    return {"ok": True, "quick": name, "target": LAUNCH[name]}


# ------------------------------------------------------------------ URL 열기
URL_RE = re.compile(r"^https?://[^\s<>\"']{4,2000}$", re.I)


def do_open_url(url):
    """PC 기본 브라우저로 URL 을 연다(단축 버튼용)."""
    url = str(url or "").strip()
    if not URL_RE.match(url):
        raise ValueError("주소는 http:// 또는 https:// 로 시작해야 합니다.")
    if DRY_RUN:
        return {"ok": True, "dry_run": True, "url": url}
    ok = webbrowser.open(url, new=2)
    return {"ok": bool(ok), "opened": bool(ok), "url": url}


# ------------------------------------------------------------------ 셸
SHELL_MAX_OUT = 12_000


def do_shell(cmd, shell="cmd", timeout=8.0):
    """cmd / PowerShell 단발 명령 + 출력(8초 제한)."""
    cmd = str(cmd or "").strip()
    if not cmd:
        raise ValueError("cmd 가 비어 있습니다.")
    if len(cmd) > 4000:
        raise ValueError("명령이 너무 깁니다(4000자).")
    kind = str(shell or "cmd").strip().lower()
    try:
        secs = float(timeout or 8.0)
    except (TypeError, ValueError):
        secs = 8.0
    secs = max(1.0, min(8.0, secs))
    if os.name == "nt":
        if kind in ("powershell", "ps", "pwsh"):
            argv = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", cmd]
        else:
            argv = ["cmd", "/c", cmd]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        argv = ["/bin/sh", "-c", cmd]
        flags = 0
    t0 = time.monotonic()
    try:
        done = subprocess.run(argv, capture_output=True, timeout=secs, creationflags=flags)
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "error": "{}초 안에 끝나지 않았습니다. 백그라운드 실행이나 짧은 명령을 쓰세요.".format(secs),
            "stdout": _decode(exc.stdout)[-SHELL_MAX_OUT:],
            "stderr": _decode(exc.stderr)[-SHELL_MAX_OUT:],
            "exit_code": None,
            "elapsed": round(time.monotonic() - t0, 2),
            "shell": kind,
        }
    out = _decode(done.stdout)
    err = _decode(done.stderr)
    return {
        "ok": True,
        "stdout": out[-SHELL_MAX_OUT:],
        "stderr": err[-SHELL_MAX_OUT:],
        "exit_code": done.returncode,
        "elapsed": round(time.monotonic() - t0, 2),
        "shell": kind,
        "truncated": len(out) > SHELL_MAX_OUT or len(err) > SHELL_MAX_OUT,
    }


# ------------------------------------------------------------------ 공통 액션
ACTION_TIMEOUT_MSG = "조작 시간이 너무 오래 걸렸습니다."


def perform_action(body):
    """{type: ...} 하나를 실행한다. /act, WebSocket, AI 스텝이 같이 쓴다."""
    if not isinstance(body, dict):
        raise ValueError("요청 형식이 올바르지 않습니다.")
    kind = str(body.get("type") or body.get("action") or "").strip().lower()
    if kind == "click":
        try:
            rx = float(body.get("rx") or 0)
            ry = float(body.get("ry") or 0)
        except (TypeError, ValueError):
            raise ValueError("좌표가 올바르지 않습니다.")
        button = str(body.get("button") or "left").lower()
        if button not in ("left", "right", "double"):
            button = "left"
        return do_click(rx, ry, button)
    if kind == "move":
        if body.get("rx") is not None and body.get("ry") is not None:
            return do_move(rx=body.get("rx"), ry=body.get("ry"))
        return do_move(dx=body.get("dx") or 0, dy=body.get("dy") or 0)
    if kind == "drag":
        return do_drag(
            rx1=body.get("rx1"), ry1=body.get("ry1"),
            rx2=body.get("rx2"), ry2=body.get("ry2"),
            state=body.get("state"), dx=body.get("dx"), dy=body.get("dy"),
        )
    if kind == "mouse_btn":
        return do_mouse_btn(body.get("button") or "left", body.get("action") or "click")
    if kind == "scroll":
        return do_scroll(int(body.get("dy") or 0), body.get("rx"), body.get("ry"))
    if kind == "type":
        text = str(body.get("text") or "")
        if not text:
            raise ValueError("입력할 내용이 없습니다.")
        if len(text) > 4000:
            raise ValueError("입력이 너무 깁니다(4000자).")
        return do_type(text, bool(body.get("enter")))
    if kind == "hotkey":
        keys = body.get("keys") or []
        if isinstance(keys, str):
            keys = [k for k in keys.replace("+", " ").split() if k]
        return do_hotkey(keys)
    if kind == "key":
        key = str(body.get("key") or body.get("keys") or "").strip()
        if not key:
            raise ValueError("key 가 비어 있습니다.")
        return do_hotkey([key])
    if kind == "quick":
        return do_quick(body.get("cmd") or body.get("name"))
    if kind == "window_action":
        return do_window_action(body.get("id") or body.get("hwnd"), body.get("action"))
    if kind == "exec":
        cmd = str(body.get("cmd") or "").strip()
        if not cmd:
            raise ValueError("실행할 명령을 입력해 주세요.")
        return do_exec(cmd, bool(body.get("bg")))
    if kind == "open_url":
        return do_open_url(body.get("url") or body.get("cmd"))
    if kind == "shell":
        return do_shell(body.get("cmd"), body.get("shell") or "cmd", body.get("timeout") or 8)
    raise ValueError("알 수 없는 조작입니다: {}".format(kind or "(없음)"))


# ------------------------------------------------------------------ WebSocket
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_MAX_FPS = 12.0


def _recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        try:
            chunk = conn.recv(n - len(buf))
        except OSError:
            return None
        if not chunk:
            return None
        buf += chunk
    return buf


def _ws_read_frame(conn):
    """클라이언트 프레임 하나 → (opcode, payload, fin)."""
    head = _recv_exact(conn, 2)
    if not head or len(head) < 2:
        return None
    b1, b2 = head[0], head[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        ext = _recv_exact(conn, 2)
        if not ext:
            return None
        length = int.from_bytes(ext, "big")
    elif length == 127:
        ext = _recv_exact(conn, 8)
        if not ext:
            return None
        length = int.from_bytes(ext, "big")
    if length > 8 * 1024 * 1024:
        return None
    mask = _recv_exact(conn, 4) if masked else b""
    payload = _recv_exact(conn, length) if length else b""
    if payload is None:
        return None
    if masked and mask:
        payload = bytes(payload[i] ^ mask[i % 4] for i in range(len(payload)))
    return opcode, payload, fin


def serve_websocket(h):
    """RFC 6455 WebSocket — 화면 프레임 푸시 + 조작 이벤트 수신."""
    import select

    key = h.headers.get("Sec-WebSocket-Key", "")
    if not key:
        return h._fail(400, "WebSocket 키가 없습니다.")
    accept = base64.b64encode(
        hashlib.sha1((key.strip() + WS_GUID).encode("ascii")).digest()
    ).decode("ascii")
    h.send_response(101, "Switching Protocols")
    h.send_header("Upgrade", "websocket")
    h.send_header("Connection", "Upgrade")
    h.send_header("Sec-WebSocket-Accept", accept)
    h.send_header("Access-Control-Allow-Origin", "*")
    h.end_headers()
    h.close_connection = True
    conn = h.connection
    try:
        conn.settimeout(5.0)
    except OSError:
        pass

    send_lock = threading.Lock()
    state = {
        "mode": "turbo",
        "fps": 5.0,
        "paused": False,
        "dirty": threading.Event(),
        "stop": threading.Event(),
        "sent": 0,
    }

    def send(data, opcode=0x2):
        if isinstance(data, str):
            data = data.encode("utf-8")
            opcode = 0x1
        n = len(data)
        head = bytearray([0x80 | opcode])
        if n < 126:
            head.append(n)
        elif n < 65536:
            head.append(126)
            head += n.to_bytes(2, "big")
        else:
            head.append(127)
            head += n.to_bytes(8, "big")
        with send_lock:
            try:
                conn.sendall(bytes(head) + data)
                return True
            except OSError:
                state["stop"].set()
                return False

    send(
        json.dumps(
            {
                "t": "hello",
                "version": VERSION,
                "agent_version": AGENT_VERSION,
                "host": socket.gethostname(),
                "modes": sorted(MODE_PRESETS.keys()),
            },
            ensure_ascii=False,
        )
    )

    def reader():
        while not state["stop"].is_set():
            try:
                ready, _, _ = select.select([conn], [], [], 0.25)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            frame = _ws_read_frame(conn)
            if frame is None:
                break
            opcode, payload, _fin = frame
            if opcode == 0x8:  # close
                break
            if opcode == 0x9:  # ping
                send(payload, 0xA)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode not in (0x1, 0x2):
                continue
            try:
                msg = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(msg, dict):
                continue
            kind = str(msg.get("t") or "").lower()
            if kind == "act":
                t0 = time.monotonic()
                try:
                    result = perform_action(msg)
                    out = {
                        "t": "act_result",
                        "ok": bool(result.get("ok", True)),
                        "result": result,
                        "ms": int((time.monotonic() - t0) * 1000),
                        "id": msg.get("id"),
                    }
                except Exception as exc:
                    out = {
                        "t": "act_result",
                        "ok": False,
                        "error": str(exc)[:220] or type(exc).__name__,
                        "id": msg.get("id"),
                        "ms": int((time.monotonic() - t0) * 1000),
                    }
                send(json.dumps(out, ensure_ascii=False))
                state["dirty"].set()
            elif kind == "cfg":
                mode = str(msg.get("mode") or "").strip().lower()
                if mode:
                    state["mode"] = mode_preset(mode)[0]
                try:
                    state["fps"] = max(0.5, min(WS_MAX_FPS, float(msg.get("fps") or state["fps"])))
                except (TypeError, ValueError):
                    pass
                if "paused" in msg:
                    state["paused"] = bool(msg.get("paused"))
                state["dirty"].set()
                send(json.dumps({"t": "cfg", "mode": state["mode"], "fps": state["fps"], "paused": state["paused"]}))
            elif kind == "pause":
                state["paused"] = True
            elif kind == "resume":
                state["paused"] = False
                state["dirty"].set()
            elif kind == "ping":
                send(json.dumps({"t": "pong", "ts": msg.get("ts"), "server": time.time()}))

    reader_thread = threading.Thread(target=reader, daemon=True, name="ws-reader")
    reader_thread.start()

    last_hash = ""
    last_frame_at = 0.0
    last_stat = 0.0
    while not state["stop"].is_set():
        now = time.time()
        gap = 1.0 / max(0.5, float(state["fps"]))
        if state["paused"] and not state["dirty"].is_set():
            time.sleep(0.05)
            continue
        if now - last_frame_at < gap and not state["dirty"].is_set():
            time.sleep(0.01)
            continue
        state["dirty"].clear()
        try:
            data, w, hh, digest, mode_name = grab_frame(state["mode"])
        except Exception as exc:
            log("[ws] 프레임 실패:", exc)
            time.sleep(0.2)
            continue
        if digest != last_hash:
            if not send(data, 0x2):
                break
            last_hash = digest
            state["sent"] += 1
        last_frame_at = time.time()
        if time.time() - last_stat >= 2.0:
            last_stat = time.time()
            try:
                bat = _battery_info()
                ram = _ram_info()
                win = active_window()
                send(
                    json.dumps(
                        {
                            "t": "stat",
                            "cpu": _cpu_percent(),
                            "ram": ram.get("percent"),
                            "ram_used": ram.get("used_gb"),
                            "ram_total": ram.get("total_gb"),
                            "battery": bat.get("percent"),
                            "plugged": bat.get("plugged"),
                            "battery_present": bat.get("present"),
                            "window": win.get("title") or "",
                            "proc": win.get("proc") or "",
                            "mode": mode_name,
                            "capture_error": CAPTURE.get("error") or "",
                        },
                        ensure_ascii=False,
                    )
                )
            except Exception:
                pass
    state["stop"].set()
    try:
        send(b"", 0x8)
    except Exception:
        pass


# ------------------------------------------------------------------ 직통 업로드/다운로드
RAW_UPLOAD_MAX = 1024 * 1024 * 1024  # 요청 한 건 상한(청크 단위로 보낸다)


def handle_upload_raw(h):
    """POST /upload_raw — application/octet-stream 본문을 PC 에 바로 저장.

    X-Filename, X-Upload-Id(선택), X-Offset, X-Total 헤더로 4MB 쌤크를 이어 붙인다.
    마지막 조각이면 Downloads\\PickleRemote 에 최종 이름으로 옮긴다.
    """
    from urllib.parse import unquote

    raw_name = h.headers.get("X-Filename") or ""
    try:
        raw_name = unquote(raw_name)
    except Exception:
        pass
    name = safe_filename(raw_name)
    try:
        total = int(h.headers.get("X-Total") or 0)
    except ValueError:
        total = 0
    try:
        offset = int(h.headers.get("X-Offset") or 0)
    except ValueError:
        offset = 0
    try:
        length = int(h.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length <= 0:
        raise ValueError("보낼 데이터가 없습니다.")
    if length > RAW_UPLOAD_MAX:
        raise ValueError("한 번에 보낼 수 있는 크기를 넘었습니다.")
    if total > RAW_UPLOAD_MAX:
        raise ValueError("파일이 너무 큽니다(1GB 제한).")
    upload_id = (h.headers.get("X-Upload-Id") or "").strip()
    if not UPLOAD_ID_RE.match(upload_id):
        upload_id = hashlib.sha1((name + "|" + str(total)).encode("utf-8")).hexdigest()[:32]

    part = os.path.join(incoming_dir(), upload_id + ".part")
    have = os.path.getsize(part) if os.path.exists(part) else 0
    if offset <= 0:
        have = 0
        offset = 0
    elif have > offset:
        raise ValueError("이미 더 많이 받았습니다(received={}).".format(have))
    elif have < offset:
        raise ValueError("조각이 비어 있습니다(received={}).".format(have))

    mode = "r+b" if os.path.exists(part) else "wb"
    received = have
    with open(part, mode) as fh:
        fh.seek(offset)
        fh.truncate()
        remaining = length
        while remaining > 0:
            chunk = h.rfile.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            fh.write(chunk)
            remaining -= len(chunk)
            received += len(chunk)
        fh.flush()
        os.fsync(fh.fileno())

    done = bool(total) and received >= total
    out = {"ok": True, "name": name, "received": received, "total": total, "done": done}
    if done or not total:
        target = unique_path(downloads_dir(), name)
        os.replace(part, target)
        out.update(done=True, size=received, saved_path=target, dir=downloads_dir())
        log("[upload_raw] 저장:", target, "({} bytes)".format(received))
    return out


def serve_file_raw(h, query):
    """GET /files/raw — PC 파일을 그대로 이어 보낸다(직통 다운로드)."""
    from urllib.parse import quote
    import mimetypes

    root = (query.get("root") or ["downloads"])[0]
    rel = (query.get("path") or query.get("rel") or [""])[0]
    path, _key, _base = _resolve_path(root, rel)
    if not os.path.isfile(path):
        raise ValueError("파일이 아닙니다.")
    size = os.path.getsize(path)
    name = os.path.basename(path)
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    h.send_response(200)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(size))
    h.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name))
    h.send_header("Cache-Control", "no-store")
    h.send_header("Access-Control-Allow-Origin", "*")
    h.send_header(
        "Access-Control-Expose-Headers",
        "Content-Disposition, Content-Length, X-Image-Hash, X-Image-W, X-Image-H, X-Act-Ms, X-Unchanged",
    )
    h.end_headers()
    if h.command == "HEAD":
        return
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.wfile.write(chunk)


# ------------------------------------------------------------------ 자기 업데이트
AGENT_VERSION = "3.1.0"
UPDATE_BASE = os.environ.get(
    "PC_AGENT_UPDATE_BASE", "https://gukiya123-ship-it.github.io/pickle-office/pc-remote"
).rstrip("/")
UPDATE_STATE = {"checked_at": 0.0, "remote": "", "error": "", "applied": ""}


def _ver_tuple(value):
    out = []
    for part in str(value or "0").split("."):
        digits = re.sub(r"\D", "", part)
        out.append(int(digits) if digits else 0)
    return tuple(out[:4] + [0] * (4 - len(out[:4])))


def _http_json(url, payload=None, headers=None, timeout=15.0):
    body = None
    hdrs = {"Accept": "application/json", "User-Agent": "pickle-pc-agent/" + VERSION}
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST" if body else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return {"raw": raw[:2000].decode("utf-8", "replace")}


def _http_bytes(url, timeout=30.0):
    req = urllib.request.Request(
        url, headers={"User-Agent": "pickle-pc-agent/" + VERSION, "Cache-Control": "no-cache"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def self_update(force=False):
    """GitHub Pages 의 agent-version.json 을 보고 더 새 버전이면 자기 자신을 교체 후 재시작."""
    import py_compile

    meta = None
    try:
        meta = _http_json(UPDATE_BASE + "/agent-version.json?t=" + str(int(time.time())), timeout=8)
    except Exception as exc:
        UPDATE_STATE.update(checked_at=time.time(), error="버전 확인 실패: " + str(exc)[:120])
        return {"ok": False, "error": UPDATE_STATE["error"]}
    remote = str((meta or {}).get("version") or "").strip()
    UPDATE_STATE.update(checked_at=time.time(), remote=remote, error="")
    if not remote:
        return {"ok": False, "error": "버전 정보를 읽지 못했습니다."}
    if _ver_tuple(remote) <= _ver_tuple(AGENT_VERSION) and not force:
        return {"ok": True, "updated": False, "current": AGENT_VERSION, "remote": remote}

    url = str((meta or {}).get("url") or "").strip() or (UPDATE_BASE + "/pc-agent.py")
    try:
        data = _http_bytes(url, timeout=30)
    except Exception as exc:
        UPDATE_STATE["error"] = "내려받기 실패: " + str(exc)[:120]
        return {"ok": False, "error": UPDATE_STATE["error"]}
    if len(data) < 20_000 or b"AGENT_VERSION" not in data or b"def serve_websocket" not in data:
        return {"ok": False, "error": "받은 파일이 올바른 에이전트가 아닙니다."}

    target = os.path.abspath(__file__)
    tmp = os.path.join(SCRIPT_DIR, ".pc-agent.update.py")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        py_compile.compile(tmp, doraise=True)
    except py_compile.PyCompileError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": "새 파일 구문 검사 실패: " + str(exc)[:160]}
    except OSError as exc:
        return {"ok": False, "error": "업데이트 파일을 쓰지 못했습니다: " + str(exc)[:120]}
    try:
        shutil.copy2(target, target + ".bak")
    except OSError:
        pass
    try:
        os.replace(tmp, target)
    except OSError as exc:
        return {"ok": False, "error": "교체 실패: " + str(exc)[:120]}
    UPDATE_STATE["applied"] = remote
    log("[update] {} → {} 로 교체했습니다. 재시작합니다.".format(AGENT_VERSION, remote))

    def _restart():
        time.sleep(0.5)
        try:
            os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as exc:
            log("[update] 재시작 실패:", exc)

    threading.Thread(target=_restart, daemon=True, name="self-restart").start()
    return {"ok": True, "updated": True, "from": AGENT_VERSION, "to": remote, "restarting": True}


def update_loop(stop_event):
    """시작 3초 뒤 한 번, 이후 6시간마다 새 버전을 확인한다(실패는 무시)."""
    if stop_event.wait(3):
        return
    while not stop_event.is_set():
        try:
            res = self_update()
            if res.get("updated"):
                return
        except Exception as exc:
            UPDATE_STATE["error"] = str(exc)[:120]
        if stop_event.wait(6 * 3600):
            return


# ------------------------------------------------------------------ AI 자동 조작
AI_DEFAULT_URL = "https://api.cheaperinference.com/v1/chat/completions"
AI_DEFAULT_KEY = "ci_live_5454f4587719a4fc786ed9b45c78b6e7ba2e8bb5c97f489b"
AI_DEFAULT_MODEL = "claude-haiku-5.5"
AI_MODELS_PREFERRED = [
    "claude-haiku-5.5", "claude-sonnet-5.5", "claude-opus-5.5-fast",
    "gpt-4o-mini", "gpt-4.1-mini-fast", "gpt-5.4-mini-fast",
    "gpt-6.2-sol-fast", "gpt-6.2-astra-fast",
    "gemini-2.5-flash-lite", "gemini-3.8-flash", "gemini-4-neon-fast",
    "deepseek-v4.1-flash-1017-fast", "glm-5.3-flash",
    "grok-4.1-fast-non-reasoning", "qwen3.8-flash", "kimi-k3-fast",
]
AI_MODEL_RE = re.compile(r"^[A-Za-z0-9._:\-/]{1,80}$")
AI_CONFIG_PATH = os.path.join(SCRIPT_DIR, "pc-agent-ai.json")
AI_CONFIG = {}
AI_MODELS_CACHE = {"at": 0.0, "ids": [], "error": ""}

AI_SYSTEM_PROMPT = """You are the brain of a remote PC control agent. You see a screenshot of a Windows PC and decide ONE action per step.

Return ONLY one JSON object, no prose, no markdown fence. Exactly one of these shapes:
{"thought":"한국어 한 줄 이유","action":"click","rx":0.42,"ry":0.35,"button":"left"}
{"thought":"...","action":"type","text":"검색어","enter":true}
{"thought":"...","action":"hotkey","keys":["win","d"]}
{"thought":"...","action":"scroll","dy":-300}
{"thought":"...","action":"exec","cmd":"start chrome","bg":true}
{"thought":"...","action":"done","message":"완료 요약"}

Rules:
- rx, ry are fractions from 0.0 to 1.0 of the screenshot size (image top-left = 0,0; bottom-right = 1,1). Never pixels.
- button is "left", "right" or "double".
- keys are lowercase key names, e.g. ["ctrl","t"], ["win","d"], ["enter"].
- dy negative scrolls up, positive scrolls down.
- Use "exec" to launch programs, e.g. start chrome / start notepad.
- Use "done" when the goal is achieved, or when it is clearly impossible; explain briefly in message.
- Do not repeat a step that already failed. Look at the screenshot and the history.
- If your last action did not change the screen, do something different next.
- The goal is usually Korean. Write "thought" and "message" in Korean, one short sentence."""


def ai_config():
    global AI_CONFIG
    if not AI_CONFIG:
        cfg = {}
        try:
            with open(AI_CONFIG_PATH, "r", encoding="utf-8") as fh:
                cfg = json.load(fh) or {}
        except (OSError, ValueError):
            cfg = {}
        AI_CONFIG = {
            "url": str(cfg.get("url") or AI_DEFAULT_URL),
            "key": str(cfg.get("key") or AI_DEFAULT_KEY),
            "model": str(cfg.get("model") or AI_DEFAULT_MODEL),
            "custom_key": bool(cfg.get("key")),
        }
    return AI_CONFIG


def save_ai_config(key=None, model=None):
    global AI_CONFIG
    cfg = dict(ai_config())
    if model is not None:
        model = str(model).strip()
        if model and not AI_MODEL_RE.match(model):
            raise ValueError("모델 이름 형식이 올바르지 않습니다.")
        cfg["model"] = model or AI_DEFAULT_MODEL
    if key is not None:
        key = str(key).strip()
        if key and (len(key) > 300 or any(ch.isspace() for ch in key)):
            raise ValueError("API 키 형식이 올바르지 않습니다.")
        cfg["key"] = key or AI_DEFAULT_KEY
        cfg["custom_key"] = bool(key)
    try:
        with open(AI_CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(
                {"url": cfg["url"], "model": cfg["model"],
                 "key": cfg["key"] if cfg.get("custom_key") else ""},
                fh, ensure_ascii=False, indent=2,
            )
    except OSError as exc:
        log("AI 설정을 저장하지 못했습니다:", exc)
    AI_CONFIG = cfg
    return cfg


def ai_models(force=False):
    cfg = ai_config()
    now = time.time()
    if not force and AI_MODELS_CACHE["ids"] and now - AI_MODELS_CACHE["at"] < 6 * 3600:
        return AI_MODELS_CACHE
    ids = []
    err = ""
    try:
        url = re.sub(r"/chat/completions$", "/models", cfg["url"])
        data = _http_json(url, headers={"Authorization": "Bearer " + cfg["key"]}, timeout=20)
        items = data.get("data") if isinstance(data, dict) else data
        for item in items or []:
            if not isinstance(item, dict):
                continue
            caps = item.get("capabilities") or {}
            mid = str(item.get("id") or "")
            if mid and caps.get("vision"):
                ids.append(mid)
        ids = sorted(set(ids))
    except Exception as exc:
        err = str(exc)[:140]
    preferred = [m for m in AI_MODELS_PREFERRED if m in ids]
    rest = [m for m in ids if m not in preferred]
    AI_MODELS_CACHE.update(at=now, ids=(preferred + rest) if preferred else (ids or AI_MODELS_PREFERRED), error=err)
    return AI_MODELS_CACHE


def _short(value, limit=160):
    text = " ".join(str(value if value is not None else "").split())
    return text[:limit]


def _as_float(value, default=None):
    try:
        if isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _extract_json(text):
    if not text:
        return None
    raw = str(text).strip()
    if "```" in raw:
        for chunk in raw.split("```"):
            piece = chunk.strip()
            if piece.lower().startswith("json"):
                piece = piece[4:].strip()
            if piece.startswith("{"):
                raw = piece
                break
    start = raw.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(raw)):
        ch = raw[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(raw[start : i + 1])
                except ValueError:
                    return None
    return None


def _normalize_action(obj, img_w=0, img_h=0):
    if not isinstance(obj, dict):
        return None
    params = obj.get("parameters") if isinstance(obj.get("parameters"), dict) else {}
    args = obj.get("args") if isinstance(obj.get("args"), dict) else {}

    def pick(*names):
        for src in (obj, params, args):
            for name in names:
                if name in src and src[name] is not None:
                    return src[name]
        return None

    kind = str(pick("action", "action_type", "type", "name") or "").strip().lower()
    thought = _short(pick("thought", "reason", "why"), 200)
    if kind in ("click", "left_click", "double_click", "right_click", "tap"):
        rx = _as_float(pick("rx", "x", "rel_x"))
        ry = _as_float(pick("ry", "y", "rel_y"))
        point = pick("point", "coordinates", "position", "coord")
        if (rx is None or ry is None) and isinstance(point, (list, tuple)) and len(point) >= 2:
            rx, ry = _as_float(point[0]), _as_float(point[1])
        if rx is None or ry is None:
            return None
        if (rx > 1.5 or ry > 1.5) and img_w and img_h:
            if rx > 1.5:
                rx = rx / float(img_w)
            if ry > 1.5:
                ry = ry / float(img_h)
        button = str(pick("button") or "left").lower()
        if kind == "double_click":
            button = "double"
        elif kind == "right_click":
            button = "right"
        if button not in ("left", "right", "double"):
            button = "left"
        return {
            "type": "click",
            "rx": round(min(1.0, max(0.0, rx)), 4),
            "ry": round(min(1.0, max(0.0, ry)), 4),
            "button": button,
            "thought": thought,
        }
    if kind in ("type", "text", "write", "input", "type_text"):
        text = pick("text", "content", "value", "input")
        if text is None or not str(text):
            return None
        return {"type": "type", "text": str(text)[:4000], "enter": bool(pick("enter", "submit", "press_enter")), "thought": thought}
    if kind in ("hotkey", "key", "press", "keypress", "shortcut"):
        keys = pick("keys", "key", "combo", "shortcut")
        if isinstance(keys, str):
            keys = [k for k in re.split(r"[+\s]+", keys) if k]
        if not isinstance(keys, list) or not keys:
            return None
        keys = [str(k).strip().lower() for k in keys if str(k).strip()][:4]
        return {"type": "hotkey", "keys": keys, "thought": thought} if keys else None
    if kind in ("scroll", "wheel"):
        dy = int(max(-3000, min(3000, _as_float(pick("dy", "amount", "delta", "y"), 0.0) or 0)))
        return {"type": "scroll", "dy": dy, "thought": thought} if dy else None
    if kind in ("exec", "run", "shell", "command", "cmd"):
        cmd = pick("cmd", "command", "text", "shell")
        if cmd is None or not str(cmd).strip():
            return None
        return {"type": "exec", "cmd": str(cmd).strip()[:2000], "bg": bool(pick("bg", "background")), "thought": thought}
    if kind in ("done", "finish", "finished", "complete", "end"):
        return {"type": "done", "message": _short(pick("message", "summary", "text", "thought"), 300) or "완료했어요.", "thought": thought}
    return None


def _action_label(act):
    if not isinstance(act, dict):
        return _short(act, 40)
    kind = act.get("type") or act.get("action") or "?"
    if kind == "click":
        return "click {},{} ({})".format(act.get("rx"), act.get("ry"), act.get("button"))
    if kind == "type":
        return "type '{}'".format(_short(act.get("text"), 40))
    if kind == "hotkey":
        return "hotkey " + "+".join(act.get("keys") or [])
    if kind == "scroll":
        return "scroll {}".format(act.get("dy"))
    if kind == "exec":
        return "exec " + _short(act.get("cmd"), 60)
    return _short(kind, 40)


def _history_text(history):
    rows = []
    for item in (history or [])[-5:]:
        if not isinstance(item, dict):
            continue
        rows.append(
            "- {} -> {} | thought: {}".format(
                _action_label(item.get("action")),
                _short(item.get("result"), 120) or "(결과 없음)",
                _short(item.get("thought"), 80),
            )
        )
    return "\n".join(rows)


def ai_step(body):
    """AI 자동 조작 한 스텝: 화면 → CheaperInference 판단 → PC 실행 → 새 화면."""
    t0 = time.monotonic()
    goal = str(body.get("goal") or "").strip()
    if not goal:
        raise ValueError("목표를 입력해 주세요.")
    if len(goal) > 400:
        raise ValueError("목표가 너무 깁니다(400자).")
    cfg = ai_config()
    model = str(body.get("model") or cfg["model"]).strip() or AI_DEFAULT_MODEL
    if not AI_MODEL_RE.match(model):
        model = AI_DEFAULT_MODEL
    try:
        step = max(1, min(15, int(body.get("step") or 1)))
    except (TypeError, ValueError):
        step = 1
    history = body.get("history") if isinstance(body.get("history"), list) else []

    img, img_w, img_h, _digest, _mode = grab_frame("turbo")
    data_url = "data:image/jpeg;base64," + base64.b64encode(img).decode("ascii")
    user_text = "Goal: {}\nStep {} of 15.\n".format(goal, step)
    hist = _history_text(history)
    user_text += ("Previous steps:\n" + hist + "\n") if hist else "No previous steps yet.\n"
    if img_w and img_h:
        user_text += "Screenshot size: {}x{} px.\n".format(img_w, img_h)
    user_text += "Reply with the single next JSON action only."

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": AI_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ],
        "temperature": 0.1,
        "max_tokens": 400,
    }
    ai_t0 = time.monotonic()
    resp = _http_json(
        cfg["url"], payload=payload,
        headers={"Authorization": "Bearer " + cfg["key"]}, timeout=30,
    )
    ai_elapsed = round(time.monotonic() - ai_t0, 2)
    if not isinstance(resp, dict):
        raise RuntimeError("AI 응답을 해석하지 못했습니다.")
    if resp.get("error"):
        err = resp.get("error")
        if isinstance(err, dict):
            err = err.get("message") or err.get("code")
        raise RuntimeError("AI 호출 실패: " + _short(err, 160))
    try:
        choice = (resp.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
    except (AttributeError, IndexError, TypeError):
        content = ""
    if isinstance(content, list):
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    parsed = _extract_json(content)
    act = _normalize_action(parsed, img_w, img_h) if parsed else None
    if not act:
        return {
            "ok": False,
            "error": "AI가 실행할 수 있는 JSON 액션을 주지 않았습니다.",
            "raw": _short(content, 300),
            "model": resp.get("model") or model,
            "ai_elapsed": ai_elapsed,
            "retry": True,
        }
    if act["type"] == "done":
        time.sleep(SHOT_WAIT)
        nd, nw, nh, nhash, _m = grab_frame("turbo")
        return {
            "ok": True, "done": True, "thought": act.get("thought") or "",
            "action": act, "message": act.get("message") or "완료했어요.",
            "image_b64": base64.b64encode(nd).decode("ascii"), "w": nw, "h": nh, "hash": nhash,
            "model": resp.get("model") or model, "ai_elapsed": ai_elapsed,
            "elapsed": round(time.monotonic() - t0, 2),
        }
    try:
        exec_result = perform_action(act)
        ok = bool(exec_result.get("ok", True))
        err = exec_result.get("error") if not ok else None
    except Exception as exc:
        exec_result = {"ok": False, "error": str(exc)[:200]}
        ok = False
        err = str(exc)[:200]
    time.sleep(SHOT_WAIT)
    nd, nw, nh, nhash, _m = grab_frame("turbo")
    return {
        "ok": ok, "done": False, "thought": act.get("thought") or "",
        "action": act, "exec_result": exec_result, "error": err,
        "image_b64": base64.b64encode(nd).decode("ascii"), "w": nw, "h": nh, "hash": nhash,
        "model": resp.get("model") or model, "ai_elapsed": ai_elapsed,
        "tokens": (resp.get("usage") or {}).get("total_tokens"),
        "elapsed": round(time.monotonic() - t0, 2),
    }


# ------------------------------------------------------------------ HTTP
def _wants_cursor(query):
    """?cursor=0 이면 커서를 안 그린다(기본은 그린다)."""
    raw = (query.get("cursor") or ["1"])[0].strip().lower()
    return raw not in ("0", "false", "no", "off")


# 조작 뒤 화면을 같은 응답에 담는 경로들(/move 는 요청이 잦아 body.shot=true 일 때만)
SHOT_PATHS = {
    "/click": True,
    "/mouse_btn": True,
    "/drag": True,
    "/scroll": True,
    "/type": True,
    "/hotkey": True,
    "/key": True,
    "/quick": True,
    "/window_action": True,
}


class Handler(BaseHTTPRequestHandler):
    server_version = "PicklePCAgent/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log(self.address_string(), fmt % args)

    def _send(self, status, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header(
            "Access-Control-Expose-Headers",
            "Content-Disposition, Content-Length, X-Image-Hash, X-Image-W, X-Image-H, X-Act-Ms, X-Unchanged",
        )
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, data, status=200):
        self._send(status, json.dumps(data, ensure_ascii=False), "application/json; charset=utf-8")

    def _fail(self, status, message, close=False):
        if close:
            self.close_connection = True
        self._json({"ok": False, "error": message}, status)

    def _authed(self):
        """Authorization 헤더 또는 ?token= (WebSocket·video 태그용) 로 토큰 확인."""
        given = ""
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            given = header[7:].strip()
        if not given:
            try:
                given = (parse_qs(urlparse(self.path).query).get("token") or [""])[0].strip()
            except Exception:
                given = ""
        if not given:
            return False
        # 이전 버전이 만들어 둔 토큰 파일이 남아 있어도 새 기본 토큰으로 바로 붙게 둘 다 받는다.
        return any(hmac.compare_digest(given, t) for t in TOKENS if t)

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ValueError("요청 본문이 너무 큽니다.")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("JSON 본문이 올바르지 않습니다.")
        return data if isinstance(data, dict) else {}

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type, X-Filename, X-Upload-Id, X-Offset, X-Total, X-Chunk-Index",
        )
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if not self._authed():
            return self._fail(401, "토큰이 필요합니다 (Authorization: Bearer <token>).", close=True)

        if path == "/ws":
            return serve_websocket(self)

        if path in ("/", "/health"):
            size = screen_size()
            return self._json(
                {
                    "ok": True,
                    "agent": APP_NAME,
                    "version": VERSION,
                    "host": socket.gethostname(),
                    "os": f"{platform.system()} {platform.release()}",
                    "python": platform.python_version(),
                    "screen": {"w": size.get("w", 0), "h": size.get("h", 0)},
                    "downloads": downloads_dir(),
                    "caps": ["sysinfo", "windows", "clipboard", "files", "quick", "shell", "open_url", "screenshot", "action_shot", "ws", "frame", "raw_upload", "raw_download", "ai"],
                    "modes": sorted(MODE_PRESETS.keys()),
                    "agent_version": AGENT_VERSION,
                    "update": {"remote": UPDATE_STATE.get("remote") or "", "error": UPDATE_STATE.get("error") or ""},
                    "ai_model": ai_config()["model"],
                    "capture_error": CAPTURE.get("error") or "",
                    "tunnel": {
                        "url": TUNNEL.get("url", ""),
                        "state": TUNNEL.get("state", ""),
                        "restarts": TUNNEL.get("restarts", 0),
                        "cloudflared": bool(TUNNEL.get("cloudflared")),
                    },
                    "sync": {
                        "ok": SYNC.get("ok"),
                        "at": SYNC.get("at") or 0,
                        "sent": SYNC.get("sent", 0),
                    },
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
            )

        if path == "/frame.jpg":
            try:
                data, cw, ch, digest, mode_name = grab_frame(
                    (query.get("mode") or ["turbo"])[0], cursor=_wants_cursor(query)
                )
            except Exception as exc:
                return self._fail(500, "화면을 캡처하지 못했습니다: {}".format(exc))
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Image-Width", str(cw))
            self.send_header("X-Image-Height", str(ch))
            self.send_header("X-Image-Hash", digest)
            self.send_header("X-Shot-Mode", mode_name)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header(
                "Access-Control-Expose-Headers",
                "Content-Disposition, Content-Length, X-Image-Hash, X-Image-W, X-Image-H, X-Act-Ms, X-Unchanged",
            )
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return

        if path == "/files/raw":
            try:
                return serve_file_raw(self, query)
            except ValueError as exc:
                return self._fail(400, str(exc))

        if path == "/update_check":
            out = {
                "ok": True,
                "current": AGENT_VERSION,
                "remote": UPDATE_STATE.get("remote") or "",
                "error": UPDATE_STATE.get("error") or "",
                "checked_at": UPDATE_STATE.get("checked_at") or 0,
                "update_base": UPDATE_BASE,
            }
            if (query.get("check") or [""])[0] in ("1", "true", "yes"):
                try:
                    meta = _http_json(UPDATE_BASE + "/agent-version.json?t=" + str(int(time.time())), timeout=8)
                    remote = str((meta or {}).get("version") or "")
                    UPDATE_STATE.update(checked_at=time.time(), remote=remote, error="")
                    out.update(remote=remote, newer=_ver_tuple(remote) > _ver_tuple(AGENT_VERSION))
                except Exception as exc:
                    UPDATE_STATE["error"] = str(exc)[:140]
                    out.update(error=UPDATE_STATE["error"], newer=False)
            return self._json(out)

        if path == "/ai/models":
            force = (query.get("force") or [""])[0] in ("1", "true", "yes")
            cache = ai_models(force=force)
            cfg = ai_config()
            return self._json(
                {
                    "ok": True,
                    "models": cache["ids"],
                    "count": len(cache["ids"]),
                    "preferred": AI_MODELS_PREFERRED,
                    "default": AI_DEFAULT_MODEL,
                    "model": cfg["model"],
                    "error": cache.get("error") or "",
                    "cached_at": cache.get("at") or 0,
                }
            )

        if path == "/ai/config":
            cfg = ai_config()
            return self._json(
                {
                    "ok": True,
                    "model": cfg["model"],
                    "custom_key": bool(cfg.get("custom_key")),
                    "key_masked": ("••••" + cfg["key"][-4:]) if cfg.get("custom_key") else "기본 키",
                    "default_model": AI_DEFAULT_MODEL,
                }
            )

        if path == "/screen":
            try:
                mode = (query.get("mode") or [""])[0]
                if mode:
                    _name, mw, mq, _cap = mode_preset(mode)
                    default_q, default_w = mq, mw
                else:
                    default_q, default_w = 55, 1280
                q = int(float((query.get("q") or [str(default_q)])[0]))
            except ValueError:
                q = default_q
            try:
                w = int(float((query.get("w") or [str(default_w)])[0]))
            except ValueError:
                w = default_w
            try:
                data, cw, ch = grab_jpeg(q, w, cursor=_wants_cursor(query), max_bytes=MAX_JPEG_BYTES)
            except ImportError as exc:
                return self._fail(500, f"필수 패키지가 없습니다: {exc}. pip install mss pillow")
            except Exception as exc:
                log("화면 캡처 실패:", exc)
                return self._fail(500, f"화면을 캡처하지 못했습니다: {exc}")
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Image-Width", str(cw))
            self.send_header("X-Image-Height", str(ch))
            self.send_header("X-Image-Hash", hashlib.sha1(data).hexdigest()[:16])
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/screenshot":
            mode = (query.get("mode") or ["turbo"])[0]
            since = (query.get("since") or [""])[0].strip()
            started = time.monotonic()
            try:
                data, cw, ch, digest, name = grab_frame(mode, cursor=_wants_cursor(query))
            except ImportError as exc:
                return self._fail(500, f"필수 패키지가 없습니다: {exc}. pip install mss pillow")
            except Exception as exc:
                log("화면 캡처 실패:", exc)
                return self._fail(500, f"화면을 캡처하지 못했습니다: {exc}")
            body = {
                "ok": True,
                "mode": name,
                "hash": digest,
                "w": cw,
                "h": ch,
                "bytes": len(data),
                "ms": int((time.monotonic() - started) * 1000),
            }
            if since and since == digest:
                body["unchanged"] = True
            else:
                body["unchanged"] = False
                body["image_b64"] = base64.b64encode(data).decode("ascii")
            return self._json(body)

        if path == "/sysinfo":
            return self._json(sys_info())

        if path == "/windows":
            try:
                limit = int(float((query.get("limit") or ["80"])[0]))
            except ValueError:
                limit = 80
            return self._json(list_windows(limit))

        if path == "/clipboard":
            try:
                return self._json(get_clipboard_text())
            except RuntimeError as exc:
                return self._fail(500, str(exc))

        if path == "/files/list":
            root = (query.get("root") or ["downloads"])[0]
            rel = (query.get("path") or query.get("rel") or [""])[0]
            try:
                limit = int(float((query.get("limit") or [str(MAX_LIST)])[0]))
            except ValueError:
                limit = MAX_LIST
            return self._json(list_files(root, rel, limit))

        if path == "/files/download":
            root = (query.get("root") or ["downloads"])[0]
            rel = (query.get("path") or query.get("rel") or [""])[0]
            try:
                offset = int(float((query.get("offset") or ["0"])[0]))
                length = int(float((query.get("len") or ["90000"])[0]))
            except ValueError:
                return self._fail(400, "offset/len 이 올바르지 않습니다.")
            return self._json(read_file_chunk(root, rel, offset, length))

        return self._fail(404, "없는 경로입니다.")

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if not self._authed():
            return self._fail(401, "토큰이 필요합니다 (Authorization: Bearer <token>).", close=True)

        if path == "/upload_raw":
            try:
                return self._json(handle_upload_raw(self))
            except ValueError as exc:
                return self._fail(400, str(exc))
            except Exception as exc:
                log("upload_raw 실패:", exc)
                return self._fail(500, "{}: {}".format(type(exc).__name__, exc))

        try:
            body = self._body()
        except ValueError as exc:
            return self._fail(400, str(exc))

        if path == "/act":
            t0 = time.monotonic()
            try:
                res = perform_action(body)
            except ValueError as exc:
                return self._fail(400, str(exc))
            except Exception as exc:
                return self._fail(500, "{}: {}".format(type(exc).__name__, exc))
            fmt = (parse_qs(urlparse(self.path).query).get("fmt") or ["jpeg"])[0].lower()
            if fmt == "json":
                res = attach_shot(res, body, default_shot=True)
                res["act_ms"] = int((time.monotonic() - t0) * 1000)
                return self._json(res)
            time.sleep(SHOT_WAIT)
            data, cw, ch, digest, mode_name = grab_frame(body.get("mode") or "turbo")
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Image-Width", str(cw))
            self.send_header("X-Image-Height", str(ch))
            self.send_header("X-Image-Hash", digest)
            self.send_header("X-Shot-Mode", mode_name)
            self.send_header("X-Act-Ms", str(int((time.monotonic() - t0) * 1000)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header(
                "Access-Control-Expose-Headers",
                "Content-Disposition, Content-Length, X-Image-Hash, X-Image-W, X-Image-H, X-Act-Ms, X-Unchanged",
            )
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/self_update":
            try:
                return self._json(self_update(force=bool(body.get("force"))))
            except Exception as exc:
                return self._fail(500, "업데이트 실패: {}".format(exc))

        if path == "/ai/step":
            try:
                return self._json(ai_step(body))
            except ValueError as exc:
                return self._fail(400, str(exc))
            except Exception as exc:
                log("AI 스텝 실패:", exc)
                return self._fail(502, str(exc)[:240] or type(exc).__name__)

        if path == "/ai/config":
            try:
                cfg = save_ai_config(
                    key=body.get("key") if "key" in body else None,
                    model=body.get("model") if "model" in body else None,
                )
            except ValueError as exc:
                return self._fail(400, str(exc))
            return self._json(
                {
                    "ok": True,
                    "model": cfg["model"],
                    "custom_key": bool(cfg.get("custom_key")),
                    "key_masked": ("••••" + cfg["key"][-4:]) if cfg.get("custom_key") else "기본 키",
                }
            )


        try:
            if path == "/click":
                result = do_click(
                    body.get("rx", 0), body.get("ry", 0), (body.get("button") or "left")
                )
            elif path == "/move":
                result = do_move(
                    dx=body.get("dx"),
                    dy=body.get("dy"),
                    rx=body.get("rx"),
                    ry=body.get("ry"),
                )
            elif path == "/drag":
                result = do_drag(
                    rx1=body.get("rx1"),
                    ry1=body.get("ry1"),
                    rx2=body.get("rx2"),
                    ry2=body.get("ry2"),
                    state=body.get("state"),
                    dx=body.get("dx"),
                    dy=body.get("dy"),
                )
            elif path == "/mouse_btn":
                result = do_mouse_btn(
                    body.get("button") or "left", body.get("action") or "click"
                )
            elif path == "/scroll":
                result = do_scroll(body.get("dy", 0), body.get("rx"), body.get("ry"))
            elif path == "/type":
                result = do_type(body.get("text", ""), bool(body.get("enter")))
            elif path == "/hotkey":
                result = do_hotkey(body.get("keys") or [])
            elif path == "/key":
                key = str(body.get("key") or body.get("keys") or "").strip()
                if not key:
                    return self._fail(400, "key 가 비어 있습니다.")
                result = do_hotkey([key])
            elif path == "/window_action":
                result = do_window_action(body.get("id") or body.get("hwnd"), body.get("action"))
            elif path == "/clipboard":
                result = do_write_clipboard(body.get("text", ""), bool(body.get("paste")))
            elif path == "/files/open":
                result = do_open_path(
                    body.get("root") or "downloads", body.get("path") or body.get("rel") or ""
                )
            elif path == "/quick":
                result = do_quick(body.get("cmd") or body.get("action"))
            elif path == "/open_url":
                result = do_open_url(body.get("url") or body.get("cmd"))
            elif path == "/shell":
                result = do_shell(
                    body.get("cmd"), body.get("shell") or "cmd", body.get("timeout") or 8
                )
            elif path == "/exec":
                cmd = str(body.get("cmd") or "").strip()
                if not cmd:
                    return self._fail(400, "cmd 가 비어 있습니다.")
                result = do_exec(cmd, bool(body.get("bg")))
            elif path == "/upload_init":
                result = upload_init(body)
            elif path == "/upload_chunk":
                result = upload_chunk(body)
            elif path == "/open_downloads":
                result = do_open_downloads()
            elif path == "/sync":
                # 휴대폰에서 부른 즉시 동기화(수동). 현재 주소를 바로 다시 올린다.
                ok = publish_endpoint(TUNNEL.get("url", ""), state=TUNNEL.get("state", "ok"))
                result = {"ok": ok, "url": TUNNEL.get("url", ""), "sent": SYNC.get("sent", 0)}
            else:
                return self._fail(404, "없는 경로입니다.")
        except ValueError as exc:
            return self._fail(400, str(exc))
        except ImportError as exc:
            return self._fail(
                500, f"필수 패키지가 없습니다: {exc}. pip install pyautogui pyperclip"
            )
        except Exception as exc:
            log("처리 실패", path, exc)
            return self._fail(500, f"{type(exc).__name__}: {exc}")
        # 조작 직후 한 번만 캡처해 같은 응답에 담는다(클릭+새로고침 2왕복 → 1왕복).
        if isinstance(result, dict) and (SHOT_PATHS.get(path) or body.get("shot")):
            result = attach_shot(result, body, default_shot=bool(SHOT_PATHS.get(path)))
        return self._json(result)


def _agent_already_running(host, port):
    """같은 포트에 이미 (토큰이 맞는) 에이전트가 떠 있는지."""
    url = "http://{}:{}/health".format("127.0.0.1" if host in ("0.0.0.0", "") else host, port)
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + TOKEN})
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            return 200 <= int(resp.status) < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def wait_for_exit(message):
    """콘솔 창이 있을 때만 키 입력을 기다린다(숨김 실행에서 멈추지 않게)."""
    try:
        if sys.stdin and sys.stdin.isatty():
            input(message)
    except (EOFError, KeyboardInterrupt):
        pass


# ------------------------------------------------------------------ 시작프로그램
def startup_dir():
    appdata = os.environ.get("APPDATA", "")
    if os.name != "nt" or not appdata:
        return ""
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup")


def pythonw_path():
    """같은 설치 폴더의 pythonw.exe(콘솔 없는 실행기). 없으면 현재 실행기."""
    exe = sys.executable or "python"
    folder, name = os.path.split(exe)
    if name.lower() == "python.exe":
        candidate = os.path.join(folder, "pythonw.exe")
        if os.path.isfile(candidate):
            return candidate
    if name.lower() == "pythonw.exe":
        return exe
    return exe


def install_startup():
    """로그인 때 콘솔 창 없이 에이전트가 돌도록 Startup 폴더에 VBS 를 둔다."""
    target = startup_dir()
    if not target:
        print("[X] Windows 시작프로그램 폴더를 찾지 못했습니다(Windows 에서만 등록됩니다).")
        return 1
    if not os.path.isfile(os.path.join(SCRIPT_DIR, "start-pc-remote.bat")):
        print("[!] start-pc-remote.bat 이 보이지 않습니다(자동 실행에는 필요 없지만, 수동 실행용으로 같이 두세요).")

    base = SCRIPT_DIR.rstrip("\\/") + os.sep
    prog = pythonw_path()
    script = os.path.join(base, "pc-agent.py")
    # VBS 문자열 안에서는 "" 가 따옴표 하나다. 경로에 공백이 있어도 그대로 전달된다.
    run_args = '"{prog}" "{script}" --quiet'.format(prog=prog, script=script)
    vbs = (
        "' Pickle PC Remote - auto start at Windows logon (generated)\n"
        "Set sh = CreateObject(\"WScript.Shell\")\n"
        'sh.CurrentDirectory = "{base}"\n'
        'sh.Run "{run}", 0, False\n'
    ).format(base=base, run=run_args.replace('"', '""'))
    try:
        os.makedirs(target, exist_ok=True)
        path = os.path.join(target, STARTUP_VBS_NAME)
        # wscript 는 BOM 이 있는 UTF-16 .vbs 를 그대로 읽는다(한글 경로 안전).
        with open(path, "w", encoding="utf-16") as fh:
            fh.write(vbs)
    except OSError as exc:
        print("[X] 시작프로그램을 등록하지 못했습니다: " + str(exc))
        return 1
    print("[O] Windows 로그인 때 자동 실행을 등록했습니다.")
    print("    등록 파일: " + path)
    print("    실행 내용: " + run_args)
    print("    로그 파일: " + os.path.join(base, "pc-agent.log"))
    return 0


def uninstall_startup():
    target = startup_dir()
    if not target:
        print("[X] Windows 시작프로그램 폴더를 찾지 못했습니다.")
        return 1
    path = os.path.join(target, STARTUP_VBS_NAME)
    if not os.path.isfile(path):
        print("[i] 등록된 자동 실행이 없습니다.")
        return 0
    try:
        os.remove(path)
    except OSError as exc:
        print("[X] 지우지 못했습니다: " + str(exc))
        return 1
    print("[O] 자동 실행을 해제했습니다: " + path)
    return 0


def main():
    global TOKEN, TOKENS
    init_console()
    enable_dpi_awareness()

    parser = argparse.ArgumentParser(description="Pickle PC 원격제어 에이전트")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--token-file", default=TOKEN_FILE)
    parser.add_argument("--print-token", action="store_true", help="토큰만 출력하고 종료")
    parser.add_argument("--no-tunnel", action="store_true", help="cloudflared 터널을 켜지 않는다")
    parser.add_argument("--no-sync", action="store_true", help="주소 동기화를 하지 않는다")
    parser.add_argument("--no-update", action="store_true", help="시작할 때 자기 업데이트를 확인하지 않는다")
    parser.add_argument("--quiet", action="store_true", help="시작 배너를 줄인다(자동 시작용)")
    parser.add_argument("--install-startup", action="store_true", help="로그인 때 자동 실행을 등록하고 끝낸다")
    parser.add_argument("--uninstall-startup", action="store_true", help="자동 실행 등록을 해제하고 끝낸다")
    args = parser.parse_args()

    if args.install_startup:
        sys.exit(install_startup())
    if args.uninstall_startup:
        sys.exit(uninstall_startup())

    TOKEN, token_path = load_token(args.token_file)
    TOKENS = [t for t in dict.fromkeys([TOKEN, DEFAULT_TOKEN]) if t]
    if args.print_token:
        print(TOKEN)
        return

    if _agent_already_running(args.host, args.port):
        log("이미 실행 중인 에이전트가 {}:{} 에서 응답합니다. 새로 띄우지 않습니다.".format(args.host, args.port))
        return

    size = screen_size()
    if not args.quiet:
        print("=" * 62)
        print(" Pickle PC 원격제어 에이전트 " + VERSION)
        print("=" * 62)
        print(f" 듣는 주소 : http://{args.host}:{args.port}")
        print(f" 화면 크기 : {size.get('w')} x {size.get('h')}")
        print(f" 토큰 파일 : {token_path}")
        if len(TOKENS) > 1:
            print(" 토큰      : 기본값과 토큰 파일 값을 둘 다 받습니다(바꿔도 바로 붙게)")
        else:
            print(" 토큰      : 미니앱에 내장된 기본값과 같아 입력할 필요 없음")
        print("-" * 62)
        print(" 이 창 하나만 켜 두면 터널과 주소 동기화를 알아서 합니다.")
        print(" 종료       : Ctrl + C")
        print("=" * 62, flush=True)

    server = None
    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        log(f"[X] {args.host}:{args.port} 에서 시작하지 못했습니다: {exc}")
        log("    이미 다른 에이전트가 떠 있다면 그 창을 쓰시면 됩니다.")
        wait_for_exit("Enter 를 누르면 종료합니다...")
        return
    server.daemon_threads = True

    stop_event = threading.Event()
    global RUNNER
    if not args.no_tunnel:
        local = "http://127.0.0.1:{}".format(args.port)
        RUNNER = TunnelRunner(local, on_tunnel_url, stop_event)
        RUNNER.start()
    if not args.no_sync:
        threading.Thread(target=heartbeat_loop, args=(stop_event,), daemon=True, name="sync").start()
    if not args.no_update:
        threading.Thread(target=update_loop, args=(stop_event,), daemon=True, name="update").start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n에이전트를 종료합니다.")
    finally:
        stop_event.set()
        if TUNNEL.get("url") and not args.no_sync:
            publish_endpoint("", state="offline", note="PC 종료")
        if RUNNER is not None and RUNNER.proc is not None:
            try:
                RUNNER.proc.terminate()
            except Exception:
                pass
        server.server_close()


if __name__ == "__main__":
    main()
