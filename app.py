#!/usr/bin/env python3
"""
auto_webterm.py — self-bootstrapping web shell with auto-proot.

On startup it:
  - creates writable workspace (/var/tmp/work, fallback /tmp/webterm)
  - sets HOME/TMPDIR/PYTHONPATH/PIP_TARGET/PATH + drops pip/python shims
  - attempts proot + Alpine rootfs setup:
      * finds/downloads proot binary
      * finds/downloads Alpine minirootfs + extracts
      * tests `proot -r rootfs /bin/sh -c 'echo ok'`
      * if works -> launches persistent FIFO-based proot session (24/7)
      * if fails -> falls back to per-command subprocess in host env
  - serves auth-protected web shell (mode indicator in header)

Deploy:
    pip install flask
    WEBTERM_USER=admin WEBTERM_PASS=strongpass WEBTERM_SECRET=$(openssl rand -hex 32) \
        python3 auto_webterm.py
"""

from __future__ import annotations

import os
import re
import sys
import time
import shlex
import subprocess
import threading
import signal
import secrets
from html import escape as html_escape

try:
    from flask import Flask, request, Response, session
except ImportError:
    print("[fatal] flask missing: pip install flask", file=sys.stderr)
    sys.exit(1)


# ── config ──────────────────────────────────────────────────────────────
APP_USER   = os.environ.get("WEBTERM_USER", "destroyer")
APP_PASS   = os.environ.get("WEBTERM_PASS", "IPxKINGYT")
SECRET     = os.environ.get("WEBTERM_SECRET") or secrets.token_hex(32)
PORT       = int(os.environ.get("WEBTERM_PORT", "5000"))
TIMEOUT    = int(os.environ.get("WEBTERM_TIMEOUT", "30"))
OUTPUT_CAP = 200_000

PRIMARY_WORKSPACE  = "/var/tmp/work"
FALLBACK_WORKSPACE = "/tmp/webterm"


# ── workspace ───────────────────────────────────────────────────────────
def _pick_workspace() -> str:
    for c in (PRIMARY_WORKSPACE, FALLBACK_WORKSPACE):
        try:
            os.makedirs(c, exist_ok=True)
            p = os.path.join(c, ".w")
            open(p, "w").close()
            os.remove(p)
            return c
        except OSError:
            continue
    raise RuntimeError("no writable workspace")

WORK = _pick_workspace()

for sub in (".cache", ".cache/pip", ".pylibs", ".local", ".local/bin",
            "tmp", "scripts", "bin"):
    os.makedirs(os.path.join(WORK, sub), exist_ok=True)

WORK_BIN = os.path.join(WORK, "bin")
PYLIBS   = os.path.join(WORK, ".pylibs")
PYUSER   = os.path.join(WORK, ".local")
CACHE    = os.path.join(WORK, ".cache")
PIPCACHE = os.path.join(CACHE, "pip")
TMPDIR   = os.path.join(WORK, "tmp")

for name, body in {
    "pip":    "#!/bin/sh\nexec python3 -m pip \"$@\"\n",
    "pip3":   "#!/bin/sh\nexec python3 -m pip \"$@\"\n",
    "python": "#!/bin/sh\nexec python3 \"$@\"\n",
    "py":     "#!/bin/sh\nexec python3 \"$@\"\n",
}.items():
    p = os.path.join(WORK_BIN, name)
    try:
        with open(p, "w") as f: f.write(body)
        os.chmod(p, 0o755)
    except OSError:
        pass

BASE_ENV = {
    **os.environ,
    "TERM": "xterm-256color",
    "HOME": WORK,
    "TMPDIR": TMPDIR,
    "XDG_CACHE_HOME": CACHE,
    "PIP_CACHE_DIR": PIPCACHE,
    "PIP_TARGET": PYLIBS,
    "PYTHONUSERBASE": PYUSER,
    "PYTHONPATH": PYLIBS,
    "PATH": WORK_BIN + ":" + os.environ.get("PATH", "/usr/bin:/bin"),
}


# ── proot setup ─────────────────────────────────────────────────────────
PROOT_BIN = None
ROOTFS    = None

PROOT_URLS = [
    "https://raw.githubusercontent.com/foxytouxxx/freeroot/main/proot-x86_64",
    "https://raw.githubusercontent.com/foxytouxxx/freeroot/master/proot-x86_64",
]
ALPINE_URLS = [
    "https://mirror.leaseweb.com/alpine/v3.20/releases/x86_64/alpine-minirootfs-3.20.3-x86_64.tar.gz",
    "https://dl-cdn.alpinelinux.org/alpine/v3.20/releases/x86_64/alpine-minirootfs-3.20.3-x86_64.tar.gz",
    "https://mirrors.edge.kernel.org/alpine/v3.20/releases/x86_64/alpine-minirootfs-3.20.3-x86_64.tar.gz",
]


def _find_proot() -> str | None:
    for c in (
        os.path.join(WORK, "freeroot", "proot-x86_64"),
        os.path.join(WORK, "proot-x86_64"),
        "/usr/bin/proot",
        "/usr/local/bin/proot",
        "/usr/sbin/proot",
    ):
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    try:
        r = subprocess.run(["which", "proot"], capture_output=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.decode().strip()
    except Exception:
        pass
    # download
    target = os.path.join(WORK, "proot-x86_64")
    for url in PROOT_URLS:
        try:
            r = subprocess.run(
                ["curl", "-sSL", "--max-time", "60", "-o", target, url],
                capture_output=True, timeout=90,
            )
            if r.returncode == 0 and os.path.getsize(target) > 500_000:
                os.chmod(target, 0o755)
                return target
        except Exception:
            continue
    return None


def _find_rootfs() -> str | None:
    for c in (
        os.path.join(WORK, "freeroot", "rootfs"),
        os.path.join(WORK, "rootfs"),
        os.path.join(WORK, "alpine-rootfs"),
    ):
        if os.path.isdir(c) and os.path.isfile(os.path.join(c, "bin", "sh")):
            return c

    tarball = os.path.join(WORK, "alpine.tgz")
    target_dir = os.path.join(WORK, "rootfs")

    for url in ALPINE_URLS:
        try:
            r = subprocess.run(
                ["curl", "-L", "--max-time", "90", "-o", tarball, url],
                capture_output=True, timeout=120,
            )
            if r.returncode == 0 and os.path.getsize(tarball) > 1_000_000:
                break
        except Exception:
            continue
    else:
        return None

    try:
        os.makedirs(target_dir, exist_ok=True)
        # GNU tar uses openat2() which many sandboxes don't implement (ENOSYS
        # "Function not implemented"). Python's tarfile avoids it.
        subprocess.run(
            ["python3", "-c",
             "import tarfile,sys; tarfile.open(sys.argv[1]).extractall(sys.argv[2])",
             tarball, target_dir],
            check=True, capture_output=True, timeout=180,
        )
        if not os.path.isfile(os.path.join(target_dir, "bin", "sh")):
            return None
        # DNS inside guest
        try:
            os.makedirs(os.path.join(target_dir, "etc"), exist_ok=True)
            with open(os.path.join(target_dir, "etc", "resolv.conf"), "w") as f:
                f.write("nameserver 1.1.1.1\nnameserver 8.8.8.8\n")
        except OSError:
            pass
        return target_dir
    except Exception:
        return None


def _ptrace_available() -> bool:
    probe = (
        "import ctypes,sys\n"
        "libc=ctypes.CDLL('libc.so.6',use_errno=True)\n"
        "libc.ptrace(0,0,0,0)\n"
        "sys.exit(0 if ctypes.get_errno() in (0,1) else 1)\n"
    )
    try:
        r = subprocess.run(["python3", "-c", probe],
                           capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def setup_proot() -> bool:
    global PROOT_BIN, ROOTFS
    if not _ptrace_available():
        print("[proot] ptrace blocked by seccomp (SIGSYS) — proot cannot run here",
              file=sys.stderr)
        return False
    print("[proot] locating binary...", file=sys.stderr)
    PROOT_BIN = _find_proot()
    if not PROOT_BIN:
        print("[proot] binary not available", file=sys.stderr)
        return False
    print(f"[proot] binary: {PROOT_BIN}", file=sys.stderr)

    print("[proot] locating rootfs...", file=sys.stderr)
    ROOTFS = _find_rootfs()
    if not ROOTFS:
        print("[proot] rootfs not available", file=sys.stderr)
        return False
    print(f"[proot] rootfs: {ROOTFS}", file=sys.stderr)

    try:
        r = subprocess.run(
            [PROOT_BIN, "-r", ROOTFS, "/bin/sh", "-c", "echo proot-ok"],
            capture_output=True, timeout=20,
        )
        if b"proot-ok" not in r.stdout:
            print(f"[proot] self-test failed: {r.stderr.decode(errors='replace')[:200]}",
                  file=sys.stderr)
            return False
    except Exception as e:
        print(f"[proot] self-test error: {e}", file=sys.stderr)
        return False

    print("[proot] self-test OK", file=sys.stderr)
    return True


# ── persistent proot session ────────────────────────────────────────────
class ProotSession:
    def __init__(self, workdir: str, proot_bin: str, rootfs: str):
        self.workdir    = workdir
        self.proot_bin  = proot_bin
        self.rootfs     = rootfs
        self.fifo_host  = os.path.join(workdir, "session.cmd.fifo")
        self.log_host   = os.path.join(workdir, "session.out.log")
        self.pidfile    = os.path.join(workdir, "session.pid")
        self.daemon     = os.path.join(workdir, "session_daemon.sh")
        self._lock      = threading.Lock()
        self.pid        = self._load_pid()
        self.current_cwd = "/root"

    def _load_pid(self):
        try:
            with open(self.pidfile) as f:
                return int(f.read().strip())
        except Exception:
            return None

    def is_alive(self) -> bool:
        if not self.pid:
            return False
        try:
            os.kill(self.pid, 0)
        except OSError:
            return False
        try:
            with open(f"/proc/{self.pid}/cmdline", "rb") as f:
                return b"proot" in f.read()
        except Exception:
            return True

    def _write_daemon(self):
        body = (
            "#!/bin/sh\n"
            "set +e\n"
            'FIFO="/host/session.cmd.fifo"\n'
            'LOG="/host/session.out.log"\n'
            'exec > "$LOG" 2>&1\n'
            'echo "__SESSION_START__ $(pwd)"\n'
            'while true; do\n'
            '  if read -r line < "$FIFO"; then\n'
            '    eval "$line"\n'
            '    rc=$?\n'
            '    printf "\\n__CMD_DONE__%s:%s\\n" "$rc" "$(pwd)"\n'
            '  fi\n'
            'done\n'
        )
        with open(self.daemon, "w") as f:
            f.write(body)
        os.chmod(self.daemon, 0o755)

    def start(self) -> bool:
        self._kill_existing()
        for p in (self.fifo_host, self.log_host, self.pidfile):
            try: os.unlink(p)
            except FileNotFoundError: pass

        os.mkfifo(self.fifo_host)
        self._write_daemon()

        cmd = [
            self.proot_bin,
            "-r", self.rootfs,
            "-0",
            "-w", "/root",
            "-b", f"{self.workdir}:/host",
            "-b", "/dev", "-b", "/proc", "-b", "/sys",
            "/bin/sh", "/host/session_daemon.sh",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except Exception as e:
            print(f"[proot-session] spawn failed: {e}", file=sys.stderr)
            return False

        self.pid = proc.pid
        try:
            with open(self.pidfile, "w") as f:
                f.write(str(proc.pid))
        except OSError:
            pass

        time.sleep(1.0)
        if not os.path.exists(self.log_host):
            print("[proot-session] log not created — spawn likely failed",
                  file=sys.stderr)
            return False
        return True

    def _kill_existing(self):
        if self.pid:
            try:
                os.kill(self.pid, signal.SIGKILL)
                time.sleep(0.2)
            except OSError:
                pass
        # also sweep stale proot daemons tied to this daemon path
        try:
            r = subprocess.run(
                ["pkill", "-f", self.daemon], capture_output=True, timeout=5,
            )
        except Exception:
            pass

    def run(self, command: str, timeout: int = 30) -> dict:
        if not self.is_alive():
            return {"ok": False, "exit": None, "out": "[proot session dead]\n",
                    "cwd": self.current_cwd, "ms": 0}

        started = time.time()
        try:
            offset = os.path.getsize(self.log_host)
        except OSError:
            offset = 0

        with self._lock:
            try:
                with open(self.fifo_host, "w") as f:
                    f.write(command + "\n")
            except Exception as e:
                return {"ok": False, "exit": None,
                        "out": f"[fifo write error] {e}\n",
                        "cwd": self.current_cwd, "ms": 0}

        buf = ""
        deadline = time.time() + timeout
        marker = "__CMD_DONE__"
        while time.time() < deadline:
            time.sleep(0.1)
            try:
                with open(self.log_host, "rb") as f:
                    f.seek(offset)
                    buf = f.read().decode("utf-8", errors="replace")
            except OSError:
                continue
            if marker in buf:
                break
        else:
            return {"ok": False, "exit": None,
                    "out": (buf or "") + "\n[timeout]\n",
                    "cwd": self.current_cwd,
                    "ms": int((time.time() - started) * 1000)}

        idx = buf.rfind(marker)
        body = buf[:idx].rstrip("\n")
        tail = buf[idx + len(marker):].strip()
        rc_str, _, cwd_str = tail.partition(":")
        try:
            rc = int(rc_str)
        except ValueError:
            rc = None
        if cwd_str:
            self.current_cwd = cwd_str

        return {
            "ok": True,
            "exit": rc,
            "out": (body + "\n") if body else "",
            "cwd": self.current_cwd,
            "ms": int((time.time() - started) * 1000),
        }


SESSION: ProotSession | None = None


# ── fallback runner (per-command) ───────────────────────────────────────
def _fallback_run(command: str, cwd: str) -> dict:
    started = time.time()
    try:
        proc = subprocess.run(
            command, shell=True, cwd=cwd,
            capture_output=True, timeout=TIMEOUT, env=BASE_ENV,
        )
        raw = (proc.stdout or b"") + (proc.stderr or b"")
        out = raw.decode("utf-8", errors="replace")
        if len(out) > OUTPUT_CAP:
            out = out[:OUTPUT_CAP] + f"\n... [truncated, {len(out)} chars]\n"
        return {"ok": True, "exit": proc.returncode, "out": out,
                "cwd": cwd, "ms": int((time.time() - started) * 1000)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit": None,
                "out": f"[timeout {TIMEOUT}s]\n",
                "cwd": cwd, "ms": int((time.time() - started) * 1000)}
    except Exception as e:
        return {"ok": False, "exit": None, "out": f"[error] {e}\n",
                "cwd": cwd, "ms": int((time.time() - started) * 1000)}


# ── flask app ───────────────────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = SECRET


def _auth_gate():
    a = request.authorization
    if not (a and a.username == APP_USER and a.password == APP_PASS):
        return Response("auth required", 401,
                        {"WWW-Authenticate": 'Basic realm="webterm"'})
    return None


def _session_cwd() -> str:
    if SESSION and SESSION.is_alive():
        return SESSION.current_cwd
    cwd = session.get("cwd") or WORK
    if not os.path.isdir(cwd):
        cwd = WORK
        session["cwd"] = cwd
    return cwd


def _apply_cd_fallback(command: str) -> str | None:
    s = command.strip()
    if s != "cd" and not s.startswith("cd "):
        return None
    # Only intercept a *pure* "cd [dir]". Anything chained
    # ("cd X && cmd", "cd X; cmd", pipes, redirects, subshells) must fall
    # through so the shell runs the whole line instead of silently dropping it.
    if any(tok in s for tok in ("&&", "||", ";", "|", ">", "<", "`", "$(")):
        return None
    try:
        parts = shlex.split(s)
    except ValueError:
        return "cd: parse error\n"
    if not parts or parts[0] != "cd":
        return None
    if len(parts) > 2:
        return None
    target = os.path.expanduser(parts[1] if len(parts) > 1 else WORK)
    new = os.path.abspath(os.path.join(_session_cwd(), target))
    if os.path.isdir(new):
        session["cwd"] = new
        return ""
    return f"cd: no such directory: {target}\n"


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>webterm</title>
<style>
:root{--bg:#0b0f14;--fg:#c8d3e0;--pane:#0f1620;--bd:#1f2a37;--accent:#7aa2f7;--ok:#9ece6a;--err:#f7768e;--dim:#565f89;--warn:#e0af68;}
*{box-sizing:border-box}
body{background:var(--bg);color:var(--fg);font-family:ui-monospace,Menlo,Consolas,monospace;margin:0;padding:16px;font-size:14px}
#hdr{display:flex;gap:10px;align-items:center;margin-bottom:10px;flex-wrap:wrap;font-size:12px}
#cwd{color:var(--accent)}
.badge{padding:2px 8px;border-radius:10px;font-size:11px;font-weight:700;letter-spacing:.5px}
.badge.proot{background:#1f6feb;color:#fff}
.badge.fallback{background:#5a4a2a;color:#e0af68}
#out{background:var(--pane);border:1px solid var(--bd);border-radius:6px;padding:14px;height:66vh;overflow:auto;white-space:pre-wrap;word-break:break-word;font-size:13px;line-height:1.45}
#inp{display:flex;gap:8px;margin-top:10px}
#cmd{flex:1;background:var(--pane);color:var(--fg);border:1px solid var(--bd);border-radius:6px;padding:10px;font-family:inherit;font-size:14px}
button{background:#1f6feb;color:#fff;border:none;border-radius:6px;padding:10px 16px;font-family:inherit;font-size:14px;cursor:pointer}
button:hover{background:#2a7bf0}
button.sec{background:var(--bd)}button.sec:hover{background:#2a3544}
.cmd-ok{color:var(--ok)}.cmd-err{color:var(--err)}.prompt{color:#bb9af7}
code{background:#121a24;padding:1px 4px;border-radius:3px}
</style></head><body>
<div id="hdr">
  <strong>webterm</strong>
  <span class="badge" id="mode">...</span>
  <span>cwd:</span><span id="cwd">...</span>
  <span style="margin-left:auto">ws: <code>__WORK__</code></span>
  <button class="sec" id="clr">clear</button>
</div>
<div id="out"></div>
<form id="inp" autocomplete="off">
  <input id="cmd" placeholder="type command + enter" autofocus>
  <button type="submit">run</button>
</form>
<script>
const out=document.getElementById('out'),cwd=document.getElementById('cwd'),
      cmd=document.getElementById('cmd'),form=document.getElementById('inp'),
      clr=document.getElementById('clr'),modeEl=document.getElementById('mode');
let hist=[],hi=0,mode='unknown';
function add(t,c){const s=document.createElement('span');if(c)s.className=c;s.textContent=t;out.appendChild(s);out.scrollTop=out.scrollHeight;}
function setMode(m){mode=m;modeEl.textContent=m.toUpperCase();modeEl.className='badge '+m;}
async function refreshMeta(){
  try{const r=await fetch('/meta');if(r.ok){const j=await r.json();cwd.textContent=j.cwd;setMode(j.mode);}}catch(e){}
}
async function prime(){
  try{const r=await fetch('/tail');if(r.ok){const j=await r.json();if(j.data)add(j.data,'');refreshMeta();}}catch(e){}
}
form.addEventListener('submit',async e=>{
  e.preventDefault();const c=cmd.value;if(!c.trim())return;
  cmd.value='';hist.push(c);hi=hist.length;
  add('$ '+c+'\n','prompt');
  if(c.trim()==='clear'){out.textContent='';refreshMeta();return;}
  try{
    const r=await fetch('/run',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({command:c})});
    const j=await r.json();
    if(j.out)add(j.out+(j.out.endsWith('\n')?'':'\n'),j.ok&&j.exit===0?'cmd-ok':'cmd-err');
    if(!j.ok||(j.exit!==0&&j.exit!==null))add('[exit '+j.exit+']\n','cmd-err');
    refreshMeta();
  }catch(err){add('[net] '+err+'\n','cmd-err');}
});
cmd.addEventListener('keydown',e=>{
  if(e.key==='ArrowUp'){if(hi>0){hi--;cmd.value=hist[hi];}e.preventDefault();}
  if(e.key==='ArrowDown'){if(hi<hist.length-1){hi++;cmd.value=hist[hi];}else{hi=hist.length;cmd.value='';}e.preventDefault();}
});
clr.addEventListener('click',()=>{out.textContent='';refreshMeta();});
prime();setInterval(refreshMeta,10000);
</script></body></html>
""".replace("__WORK__", WORK)


@app.route("/")
def index():
    g = _auth_gate()
    return g or PAGE


@app.route("/meta")
def meta():
    g = _auth_gate()
    if g: return g
    return {
        "mode": "proot" if (SESSION and SESSION.is_alive()) else "fallback",
        "cwd": _session_cwd(),
        "workspace": WORK,
    }


@app.route("/tail")
def tail():
    g = _auth_gate()
    if g: return g
    if SESSION and SESSION.is_alive():
        try:
            size = os.path.getsize(SESSION.log_host)
            with open(SESSION.log_host, "rb") as f:
                f.seek(max(0, size - 6000))
                return {"mode": "proot",
                        "data": f.read().decode("utf-8", errors="replace")}
        except Exception:
            pass
    return {"mode": "fallback", "data": ""}


@app.route("/run", methods=["POST"])
def run():
    g = _auth_gate()
    if g: return g
    data = request.get_json(silent=True) or {}
    command = str(data.get("command", "")).strip()
    if not command:
        return {"ok": True, "exit": 0, "out": "", "cwd": _session_cwd(), "ms": 0}

    if SESSION and SESSION.is_alive():
        return SESSION.run(command, timeout=TIMEOUT)

    # fallback path
    cd_msg = _apply_cd_fallback(command)
    if cd_msg is not None:
        if cd_msg == "":
            return {"ok": True, "exit": 0, "out": "",
                    "cwd": _session_cwd(), "ms": 0}
        return {"ok": False, "exit": 1, "out": cd_msg,
                "cwd": _session_cwd(), "ms": 0}

    return _fallback_run(command, _session_cwd())


@app.route("/health")
def health():
    g = _auth_gate()
    if g: return g
    return {
        "ok": True,
        "mode": "proot" if (SESSION and SESSION.is_alive()) else "fallback",
        "workspace": WORK,
        "proot_bin": PROOT_BIN,
        "rootfs": ROOTFS,
        "session_alive": SESSION.is_alive() if SESSION else False,
        "ts": time.time(),
    }


# ── startup ─────────────────────────────────────────────────────────────
def _banner():
    print("=" * 60, file=sys.stderr)
    print("auto_webterm — ready", file=sys.stderr)
    print(f"  workspace : {WORK}", file=sys.stderr)
    print(f"  pylibs    : {PYLIBS}", file=sys.stderr)
    print(f"  auth user : {APP_USER}", file=sys.stderr)
    print(f"  auth pass : {'(env)' if APP_PASS != 'changeme' else 'changeme — CHANGE'}", file=sys.stderr)
    print(f"  listen    : 0.0.0.0:{PORT}", file=sys.stderr)
    print(f"  timeout   : {TIMEOUT}s", file=sys.stderr)
    print(f"  mode      : {'PROOT (persistent)' if SESSION else 'FALLBACK (per-command)'}",
          file=sys.stderr)
    print("=" * 60, file=sys.stderr)


def _boot():
    global SESSION
    print("[boot] starting...", file=sys.stderr)

    if setup_proot():
        print("[boot] proot ready, launching persistent session...", file=sys.stderr)
        SESSION = ProotSession(WORK, PROOT_BIN, ROOTFS)
        if SESSION.is_alive():
            print(f"[boot] reattached to existing session (pid={SESSION.pid})",
                  file=sys.stderr)
        elif SESSION.start():
            print(f"[boot] session started (pid={SESSION.pid})", file=sys.stderr)
        else:
            print("[boot] session failed to start, using fallback", file=sys.stderr)
            SESSION = None
    else:
        print("[boot] proot unavailable, using fallback", file=sys.stderr)
        SESSION = None


if __name__ == "__main__":
    _boot()
    _banner()
    app.run(host="0.0.0.0", port=PORT, debug=False, threaded=True)