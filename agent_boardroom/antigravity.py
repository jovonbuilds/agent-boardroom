"""Antigravity CLI (`agy`) backend. See docs/DESIGN.md, "Antigravity backend".

How an Antigravity session is reached (all observed on agy 1.5.23):

  identity   The shell commands a session runs get ANTIGRAVITY_CONVERSATION_ID, plus the address
             of that agy process's own local "language server" (ANTIGRAVITY_LS_ADDRESS, loopback)
             and a per-process CSRF token (ANTIGRAVITY_CSRF_TOKEN).
  liveness   While a conversation is open in an agy process, that process holds a POSIX lock on
             <app dir>/presence/<conversation id>.lock. F_GETLK reads that without taking it.
  delivery   POST <ls>/exa.language_server_pb.LanguageServerService/SendAgentMessage (Connect
             HTTP+JSON, CSRF header) with {"recipient": <conversation id>, "content": <text>}. The
             session gets the text as a system-message step, idle or mid-turn.

Two facts shape everything below:

  1. The address and token exist ONLY in the environment of commands the session itself runs.
     Nothing on disk or in a hook's environment has them. So a session is reachable only after it
     has run an agent-boardroom command, which records them in a private registry file (D44).
  2. A language server accepts a message for ANY conversation id, answers 200, and if that
     conversation isn't open in its own process it loads it from disk and runs it headless, behind
     the back of whichever process really has it open. Sending through the wrong process is
     therefore harmful, not merely useless. Before every send we prove that the process listening
     on the registered address is the one holding that conversation's presence file (D45).
"""
import fcntl
import http.client
import json
import os
import re
import shutil
import socket
import stat
import struct
import sys
import time
from pathlib import Path

from . import common
from .common import (BoardroomError, DeliveryUnknown, Observation, Session, run_bounded, safe_text,
                     utc_now, validate_routing_id)

TESTED_CLI_VERSION = "1.5.23"
SUPPORTED_LEVELS = ("recorded",)
HTTP_TIMEOUT = 5.0
LIST_HTTP_TIMEOUT = 1.5
MAX_RESPONSE = 256 * 1024
MAX_PRESENCE = 5000            # presence files inspected per listing
SCAN_MAX_BYTES = 256 * 1024 * 1024
LINE_MAX = 16 * 1024 * 1024
SEND_PATH = "/exa.language_server_pb.LanguageServerService/SendAgentMessage"
CONV_PATH = "/product.v1.ConversationService/"
# The registry is same-user-writable like everything else here, so an address read from it is
# only ever used if it is loopback: the token and message never leave the machine.
_ADDRESS = re.compile(r"(?:localhost|127\.0\.0\.1):(\d{1,5})")
_TOKEN = re.compile(r"[A-Za-z0-9_.~+/=-]{8,256}")


def supported_levels():
    return SUPPORTED_LEVELS


def app_dir():
    return Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or Path.home() / ".gemini" / "antigravity-cli")


def registry_dir():
    return common.BOARDROOM_HOME / "antigravity"


# ---------------------------------------------------------------- presence (who is live)

def _lock_held(path):
    """True/False: whether another process holds a POSIX lock on `path`. None if it can't be told
    (file missing, unreadable, or a platform whose `struct flock` layout we don't know).

    F_GETLK only asks; it never takes the lock, so this can't disturb the session that owns it.
    """
    if sys.platform == "darwin":
        fmt, order = "qqihh", ("start", "len", "pid", "type", "whence")
    elif sys.platform.startswith("linux"):
        fmt, order = "hhqqi", ("type", "whence", "start", "len", "pid")
    else:
        return None
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        values = dict(zip(order, (0,) * 5))
        values["type"] = fcntl.F_WRLCK
        query = struct.pack(fmt, *(values[k] for k in order))
        answer = dict(zip(order, struct.unpack(fmt, fcntl.fcntl(fd, fcntl.F_GETLK, query))))
        return answer["type"] != fcntl.F_UNLCK
    except (OSError, struct.error):
        return None
    finally:
        os.close(fd)


def _presence_path(session_id):
    return app_dir() / "presence" / f"{session_id}.lock"


def _live_ids():
    """Conversation ids whose presence lock is held right now. Bounded; unreadable dir = none."""
    out = []
    try:
        with os.scandir(app_dir() / "presence") as it:
            for n, entry in enumerate(it):
                if n >= MAX_PRESENCE:
                    break
                name = entry.name
                if not name.endswith(".lock"):
                    continue
                sid = name[:-len(".lock")]
                if common.ROUTING_ID.fullmatch(sid) and _lock_held(entry.path):
                    out.append(sid)
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- registry (how to reach it)

def _registry_path(session_id):
    return registry_dir() / f"{validate_routing_id(session_id, 'Antigravity conversation id')}.json"


def _read_registration(session_id):
    """The recorded address and token for a conversation, or None. Malformed files count as absent."""
    try:
        path = _registry_path(session_id)
        with open(path, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            data = json.loads(fh.read(16384).decode("utf-8"))
    except (OSError, ValueError, BoardroomError):
        return None
    if not isinstance(data, dict) or data.get("id") != session_id:
        return None
    address, token = data.get("ls_address"), data.get("csrf_token")
    if not (isinstance(address, str) and _ADDRESS.fullmatch(address)
            and isinstance(token, str) and _TOKEN.fullmatch(token)):
        return None
    cwd = data.get("cwd")
    return {"id": session_id, "ls_address": address, "csrf_token": token,
            "cwd": cwd if isinstance(cwd, str) else ""}


def _write_registration(session_id, address, token, cwd):
    directory = registry_dir()
    common._ensure_home()
    directory.mkdir(mode=0o700, exist_ok=True)
    path = _registry_path(session_id)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    data = json.dumps({"id": session_id, "ls_address": address, "csrf_token": token, "cwd": cwd,
                       "registered_at": utc_now()}).encode()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _forget(session_id):
    try:
        os.unlink(_registry_path(session_id))
    except (OSError, BoardroomError):
        pass


# ---------------------------------------------------------------- language server HTTP

class _Rejected(BoardroomError):
    """The server answered with a definite refusal (status is on .status)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _post(reg, path, payload, timeout=HTTP_TIMEOUT, mutating=False):
    """One Connect HTTP+JSON call to a session's language server; returns the decoded object.

    Failure before the request is written is a plain error (nothing was sent). For a mutating call,
    anything that goes wrong after the request is on the wire is DeliveryUnknown: the server may
    have acted on it.
    """
    port = int(_ADDRESS.fullmatch(reg["ls_address"]).group(1))
    body = json.dumps(payload).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        try:
            conn.connect()
        except OSError as e:
            raise BoardroomError(f"can't connect to the Antigravity session's local server ({e})") from e
        try:
            conn.request("POST", path, body=body, headers={
                "Content-Type": "application/json", "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": reg["csrf_token"]})
            resp = conn.getresponse()
            raw = resp.read(MAX_RESPONSE + 1)
        except (OSError, http.client.HTTPException) as e:
            if mutating:
                raise DeliveryUnknown(f"the request was written but no answer came back ({e}); do not retry") from e
            raise BoardroomError(f"the Antigravity session's local server didn't answer ({e})") from e
    finally:
        conn.close()
    if resp.status != 200:
        code = ""
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            code = parsed.get("code", "") if isinstance(parsed, dict) else ""
        except ValueError:
            pass
        if mutating and resp.status >= 500:
            raise DeliveryUnknown(f"the server answered HTTP {resp.status}; do not retry")
        raise _Rejected(resp.status, f"the Antigravity session's local server refused the request "
                                     f"(HTTP {resp.status} {code})".rstrip())
    if len(raw) > MAX_RESPONSE:
        raise BoardroomError("the Antigravity session's local server sent an oversized answer")
    try:
        data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
    except ValueError as e:
        if mutating:
            raise DeliveryUnknown("the server's answer wasn't JSON; do not retry") from e
        raise BoardroomError("the Antigravity session's local server sent a malformed answer") from e
    return data if isinstance(data, dict) else {}


def _conversation(reg, timeout=HTTP_TIMEOUT):
    return _post(reg, CONV_PATH + "GetConversation", {"conversationId": reg["id"]}, timeout)


def _describe(session_id, reg, conv):
    ann = conv.get("annotations") if isinstance(conv.get("annotations"), dict) else {}
    state = conv.get("state") if isinstance(conv.get("state"), dict) else {}
    name = ann.get("title") or state.get("summary") or ""
    run = state.get("runState")
    status = {"RUN_STATE_IDLE": "idle", "RUN_STATE_RUNNING": "busy",
              "RUN_STATE_CANCELLING": "busy"}.get(run, "live")
    return Session("antigravity", session_id, name if isinstance(name, str) else "", status,
                   reg.get("cwd", ""), detail=dict(reg))


# ---------------------------------------------------------------- ownership proof (D45)

def _pids(argv, deadline):
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        out = run_bounded([lsof] + argv, deadline, seconds=5.0, limit=65536)
    except BoardroomError:
        return set()  # lsof exits 1 when nothing matches; "no pids" is the conservative reading
    except OSError as e:
        raise BoardroomError(f"`lsof` is needed to verify which process owns an Antigravity session ({e})") from e
    return {int(ln[1:]) for ln in out.splitlines() if ln.startswith("p") and ln[1:].isdigit()}


def _verify_owner(reg, deadline=None):
    """Prove the process listening on the registered address has this conversation open.

    Without this, a registration left over from a process that has since switched conversations
    (or a port reused by another agy) would make that process run a hidden second copy of the
    conversation. Refusing is always safe; a wrong send is not.
    """
    deadline = time.monotonic() + 10 if deadline is None else deadline
    port = _ADDRESS.fullmatch(reg["ls_address"]).group(1)
    listeners = _pids(["-nP", "-iTCP:" + port, "-sTCP:LISTEN", "-Fp"], deadline)
    holders = _pids(["-nP", "-Fp", "--", str(_presence_path(reg["id"]))], deadline)
    if not listeners or not (listeners & holders):
        raise BoardroomError(
            f"antigravity:{reg['id']} is registered at {reg['ls_address']}, but the process there "
            "doesn't have that conversation open any more; nothing was sent. In that session, run "
            "`agent-boardroom register` again.")


# ---------------------------------------------------------------- backend interface

def _unregistered(session_id):
    return BoardroomError(
        f"antigravity:{session_id} is running but hasn't registered with agent-boardroom, so it "
        "can't be reached yet. In that session, ask it to run `agent-boardroom register` "
        "(any agent-boardroom command it runs does this).")


def list_sessions():
    """Every conversation whose presence lock is held. One that never registered, or whose
    registration no longer answers, is listed as `unregistered`: visible, but not sendable."""
    live = _live_ids()
    out = []
    for sid in live:
        reg = _read_registration(sid)
        if reg is None:
            out.append(Session("antigravity", sid, "", "unregistered", ""))
            continue
        try:
            out.append(_describe(sid, reg, _conversation(reg, LIST_HTTP_TIMEOUT)))
        except (BoardroomError, OSError):
            out.append(Session("antigravity", sid, "", "unregistered", reg.get("cwd", "")))
    # Registrations for conversations that are no longer open are dead weight holding a token.
    try:
        with os.scandir(registry_dir()) as it:
            for entry in it:
                sid = entry.name[:-len(".json")] if entry.name.endswith(".json") else None
                if sid and sid not in live and _lock_held(_presence_path(sid)) is False:
                    _forget(sid)
    except OSError:
        pass
    return out


def refresh(session):
    """Re-verify a target right before use: live, registered, answering, and owned by the process
    we would send through. Raises with the reason otherwise."""
    validate_routing_id(session.id, "Antigravity conversation id")
    held = _lock_held(_presence_path(session.id))
    if held is False:
        raise BoardroomError(f"antigravity:{session.id} is no longer running")
    reg = _read_registration(session.id)
    if reg is None:
        raise _unregistered(session.id)
    try:
        conv = _conversation(reg)
    except _Rejected as e:
        if e.status in (401, 403):
            raise _unregistered(session.id) from e
        raise
    _verify_owner(reg)
    return _describe(session.id, reg, conv)


def whoami():
    """The Antigravity conversation this command runs in, or None. Running any command from inside
    a session records how to reach it: that is the only place the address and token exist."""
    env = os.environ
    cid = env.get("ANTIGRAVITY_CONVERSATION_ID")
    if cid is None:
        return None
    # A subagent's commands carry the subagent's own conversation id; the conversation the user
    # is looking at, and the one holding the presence lock, is the root.
    try:
        meta = json.loads(env.get("ANTIGRAVITY_SOURCE_METADATA") or "{}")
        root = meta.get("rootConversationId") if isinstance(meta, dict) else None
        if isinstance(root, str) and common.ROUTING_ID.fullmatch(root):
            cid = root
    except ValueError:
        pass
    validate_routing_id(cid, "ANTIGRAVITY_CONVERSATION_ID")
    address, token = env.get("ANTIGRAVITY_LS_ADDRESS"), env.get("ANTIGRAVITY_CSRF_TOKEN")
    cwd = os.getcwd()
    if not (address and token and _ADDRESS.fullmatch(address) and _TOKEN.fullmatch(token)):
        # e.g. a hook: it knows the conversation but can't be reached through this environment.
        return Session("antigravity", cid, "", "unregistered", cwd)
    reg = {"id": cid, "ls_address": address, "csrf_token": token, "cwd": cwd}
    try:
        conv = _conversation(reg)
    except (BoardroomError, OSError) as e:
        raise BoardroomError(f"this Antigravity session's local server at {address} didn't verify: {e}") from e
    _write_registration(cid, address, token, cwd)
    return _describe(cid, reg, conv)


def send(session, text, msg_id, sender_address):
    reg = (session.detail or {}) if isinstance(session.detail, dict) else {}
    if not reg.get("ls_address"):
        raise _unregistered(session.id)
    _post(reg, SEND_PATH, {"recipient": session.id, "content": text}, mutating=True)
    return {"transport": "antigravity-ls", "confirmation": "server-accepted"}


def rename(session, new_name):
    current = refresh(session)
    reg = current.detail
    _post(reg, CONV_PATH + "UpdateConversation",
          {"conversationId": session.id, "annotations": {"title": new_name}}, mutating=True)
    try:
        after = _describe(session.id, reg, _conversation(reg))
    except (BoardroomError, OSError) as e:
        raise DeliveryUnknown(f"rename sent but read-back failed ({e}); do not retry") from e
    if after.name != new_name:
        raise DeliveryUnknown(f"rename sent but the session still shows {after.name!r}; do not retry")
    return after


# ---------------------------------------------------------------- receipts
#
# Evidence is the receiver's own transcript, <app dir>/brain/<id>/.system_generated/logs/
# transcript_full.jsonl (transcript.jsonl as a fallback): one JSON object per step. A delivered
# peer message is a step of type SYSTEM_MESSAGE whose content carries our header line. Only
# `recorded` is offered: a later model step is not tied to our message by anything in the record
# (a busy session's next output usually belongs to the turn it was already in), so `responded`
# would be a guess.

def _transcript(session_id):
    logs = app_dir() / "brain" / session_id / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        path = logs / name
        if path.is_file():
            return path
    return None


def observe(session, msg_id, level, deadline):
    src = {"backend": "antigravity", "session_id": session.id}

    def obs(state, reason=None, reached=None, evidence=None):
        return Observation(state, reached, utc_now(), dict(src), evidence, reason)

    if level not in SUPPORTED_LEVELS:
        return obs("unavailable", "unsupported_level")
    if time.monotonic() >= deadline:
        return obs("incomplete", "bound_reached")
    try:
        validate_routing_id(msg_id, "msg id")
        validate_routing_id(session.id, "Antigravity conversation id")
        path = _transcript(session.id)
    except (BoardroomError, OSError):
        return obs("error", "probe_failed")
    if path is None:
        return obs("unavailable", "history_missing")
    needle = f"[agent-boardroom msg-id={msg_id} ".encode()
    marker = needle.decode()
    read, complete, torn = 0, False, False
    try:
        with open(path, "rb") as fh:
            while True:
                if time.monotonic() > deadline or read >= SCAN_MAX_BYTES:
                    break
                raw = fh.readline(LINE_MAX)
                if not raw:
                    complete = True
                    break
                read += len(raw)
                if needle not in raw:
                    if not raw.endswith(b"\n") and len(raw) >= LINE_MAX:
                        torn = True  # an over-long record we only saw part of
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    torn = True  # names our id but can't be parsed: not proof either way
                    continue
                if (isinstance(rec, dict) and rec.get("type") == "SYSTEM_MESSAGE"
                        and isinstance(rec.get("content"), str) and marker in rec["content"]):
                    step = rec.get("step_index")
                    if isinstance(step, int) and not isinstance(step, bool):
                        src["item_id"] = f"step-{step}"
                    ts = rec.get("created_at")
                    return obs("observed", reached="recorded",
                               evidence=ts if isinstance(ts, str) and len(ts) <= 64 else None)
    except OSError:
        return obs("error", "probe_failed")
    if not complete or torn:
        return obs("incomplete", "bound_reached")
    return obs("not_observed")


# ---------------------------------------------------------------- doctor

def doctor(deadline):
    """Read-only diagnostics. Never sends, registers or touches a presence lock."""
    rows = []

    def add(check, status, detail):
        rows.append({"check": "antigravity." + check, "status": status,
                     "detail": safe_text(str(detail)[:4096], one_line=True)})

    if not app_dir().is_dir():
        add("cli", "info", f"Antigravity CLI hasn't been used on this machine (no {app_dir()}); nothing to check")
        return rows
    executable = shutil.which("agy")
    if executable is None:
        add("cli", "warn", "`agy` not found on PATH")
    else:
        try:
            version = run_bounded([executable, "--version"], deadline, seconds=3.0)
            add("cli", "ok" if version == TESTED_CLI_VERSION else "info",
                f"{version}; reviewed CLI: {TESTED_CLI_VERSION}")
        except (BoardroomError, OSError):
            add("cli", "warn", "version probe unavailable or bounded")
    try:
        from . import setup as _setup
        dest = _setup.destinations()["antigravity"]["dest"]
        state, detail = _setup.inspect("antigravity", dest, deadline)
        add("skill", _setup.DOCTOR_STATUS[state],
            f"{state}: {detail}" + (" (run `agent-boardroom setup`)" if state in ("missing", "outdated") else ""))
    except (BoardroomError, OSError) as e:
        add("skill", "warn", f"could not inspect: {type(e).__name__}")
    if shutil.which("lsof") or os.path.exists("/usr/sbin/lsof"):
        add("lsof", "ok", "available (used to verify which process owns a session before a send)")
    else:
        add("lsof", "error", "`lsof` not found: sends to Antigravity sessions will be refused")
    if sys.platform != "darwin" and not sys.platform.startswith("linux"):
        add("presence", "warn", "can't read presence locks on this platform; sessions won't be listed")
    live = _live_ids()
    registered = [sid for sid in live if _read_registration(sid) is not None]
    add("sessions", "ok" if live else "info",
        f"{len(live)} running, {len(registered)} registered" if live else
        "no live sessions (start `agy` and send a first message)")
    if len(registered) < len(live):
        add("registration", "info",
            f"{len(live) - len(registered)} running session(s) can't be reached until they run "
            "`agent-boardroom register`")
    return rows
