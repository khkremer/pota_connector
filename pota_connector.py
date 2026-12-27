#!/usr/bin/env python3
"""
POTA connector — bridges a POTA browser extension to a logging program and a radio.

Serves the v1 API described in CONTRACT.md, and the older POTAPlus-shaped routes
alongside it so an existing installation keeps working.

Standard library only, deliberately: no install step, and it runs anywhere Python 3 is
already present. Contacts go to a logger over UDP in the N1MM format (RUMlogNG reads
this) and are appended to an ADIF file; the radio is driven through hamlib's rigctl.

    python3 pota_connector.py [config.json]
"""

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

VERSION = "1.2.0"
NAME = "pota-connector"

DEFAULTS = {
    "port": 8073,
    # No authentication, so anything that can reach this can retune the radio and write
    # to the log. Loopback unless the browser is genuinely on another machine.
    "bindAddr": "127.0.0.1",
    "rigctlPath": "/usr/local/bin/rigctl",
    # The radios this connector can tune, each
    #   {"id": "kx3", "name": "Elecraft KX3", "model": "2045", "device": "/dev/cu.…"}
    # with optional "serialSpeed" and "bandwidths" overriding the values below. A client
    # names one by id; the first is the default. See radios_from_config().
    "radios": [],
    # A single radio, the way 1.0 configured it. Used only when "radios" is empty.
    "radio": "",            # hamlib model number; see `rigctl -l`
    "device": "",           # serial port, or host:port for a running rigctld
    "serialSpeed": "38400",
    "loggerAddr": "127.0.0.1",
    "loggerPort": 5555,
    "logFileName": "./adif.log",
    # Web origins (e.g. "https://pota.app") allowed to call the connector, for a client
    # that runs inside a web page rather than in an extension's service worker. Browser
    # extensions are always allowed; every other web page is refused. See web_request_refused().
    "allowedOrigins": [],
    # Passbands rigctl is asked for, by radio mode. A mode not listed leaves the radio's
    # current filter alone (hamlib's RIG_PASSBAND_NOCHANGE, -1). 0 is not "leave it": it is
    # hamlib's "normal" passband for the mode, which is the first filter the backend lists
    # and can be surprising - 500 Hz for PKTUSB on the FTX-1.
    "bandwidths": {"CW": 300, "CWR": 300, "USB": 2500, "LSB": 2500},
}


# hamlib's RIG_PASSBAND_NOCHANGE: set the mode, keep whatever filter the radio has.
PASSBAND_NOCHANGE = -1


def load_config(path):
    cfg = dict(DEFAULTS)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            cfg.update(json.load(fh))
    else:
        print(f"  no {path}; using defaults (rig control will not work without one)")
    return cfg


# --- ADIF ---------------------------------------------------------------------

def adif_field(name, value):
    """ADIF is length-prefixed: <CALL:5>K5KHK."""
    s = "" if value is None else str(value)
    return f"<{name}:{len(s)}>{s}"


def adif_record(fields):
    """Fields with no value are omitted entirely rather than written empty."""
    out = "".join(adif_field(k, v) for k, v in fields.items() if v not in (None, ""))
    return out + "<eor>"


def hz_to_mhz(hz):
    """ADIF FREQ is megahertz. Trailing zeros trimmed, nothing rounded away."""
    return f"{float(hz) / 1_000_000:.9f}".rstrip("0").rstrip(".")


def utc_parts(iso):
    """'2026-07-31T14:05:09Z' -> ('20260731', '140509'), which is what ADIF wants."""
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)
    return dt.strftime("%Y%m%d"), dt.strftime("%H%M%S")


# --- duplicate detection ------------------------------------------------------

class DupeBuffer:
    """
    The connector is the thing that knows what it has already sent, so this is its job.

    A short window is enough: the case being caught is a double submission, not a
    genuine repeat contact hours later.
    """

    def __init__(self, size=20):
        self.size = size
        self.items = []
        self.lock = threading.Lock()

    @staticmethod
    def key(rec):
        # ADIF field names, matching the record actually built. Reading lowercase names
        # here silently keyed every contact to the same empty tuple, so the first was
        # logged and every one after it was rejected as a duplicate.
        return (str(rec.get("CALL", "")).upper(), rec.get("QSO_DATE"), rec.get("TIME_ON"),
                str(rec.get("MODE", "")).upper(), str(rec.get("FREQ")))

    def seen_before(self, rec):
        k = self.key(rec)
        with self.lock:
            if k in self.items:
                return True
            self.items.append(k)
            del self.items[:-self.size]
            return False


# --- outputs ------------------------------------------------------------------

class Logger:
    """Sends a contact to the logging program and appends it to an ADIF file."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.dupes = DupeBuffer()

    def send(self, fields):
        """Returns 'logged' or 'duplicate'. Raises on transport failure."""
        if self.dupes.seen_before(fields):
            return "duplicate"

        record = adif_record(fields)

        # N1MM's wrapper. Note the single space after the length prefix - RUMlogNG
        # expects it, and there is none after "Log".
        message = f"<command:3>Log<parameters:{len(record)}> {record}".encode("utf-8")
        self.sock.sendto(message, (self.cfg["loggerAddr"], int(self.cfg["loggerPort"])))

        # The plain record, with no N1MM wrapper, so the file can be imported directly.
        path = self.cfg["logFileName"]
        if path:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(record + "\n")
        return "logged"


class Radio:
    """Drives one radio through hamlib's rigctl."""

    def __init__(self, cfg, entry):
        self.cfg = cfg
        self.id = str(entry["id"])
        self.name = str(entry.get("name") or self.id)
        self.model = str(entry.get("model") or "")
        self.device = str(entry.get("device") or "")
        self.speed = str(entry.get("serialSpeed") or cfg["serialSpeed"])
        self.bandwidths = {**cfg["bandwidths"], **(entry.get("bandwidths") or {})}
        # One command at a time: two rigctl processes collide on the serial port.
        self.lock = threading.Lock()

    @property
    def available(self):
        return bool(self.model and self.device)

    def describe(self):
        return f"{self.id} ({self.name}): model {self.model} on {self.device}"

    def tune(self, hz, mode, bandwidth=None):
        if bandwidth is None:
            bandwidth = self.bandwidths.get(mode.upper(), PASSBAND_NOCHANGE)
        args = [
            self.cfg["rigctlPath"],
            "-m", self.model,
            "-r", self.device,
            "-s", self.speed,
            # Frequency and mode in one invocation. Two calls race on the port, and the
            # mode must be set with the frequency because some rigs carry an offset.
            "F", str(int(round(float(hz)))),
            "M", mode.upper(), str(int(bandwidth)),
        ]
        with self.lock:
            try:
                proc = subprocess.run(args, capture_output=True, text=True, timeout=15)
            except FileNotFoundError:
                raise RuntimeError(f"rigctl not found at {self.cfg['rigctlPath']}")
            except subprocess.TimeoutExpired:
                raise RuntimeError(f"{self.name}: rigctl did not respond within 15 seconds")
        if proc.returncode != 0:
            # rigctl's own stderr names the actual fault - no such device, port busy,
            # unsupported mode - where any summary of ours would lose it. The radio's name
            # goes in front, since with two of them "port busy" alone does not say which.
            raise RuntimeError(f"{self.name}: " + (proc.stderr or proc.stdout or "rigctl failed").strip())


def radios_from_config(cfg):
    """
    The configured radios that can actually be driven, in order; the first is the default.

    A 1.0 config has a single "radio"/"device" pair and no "radios" list. It keeps working
    as one radio with the id "radio", so upgrading the connector needs no config change.
    """
    entries = cfg.get("radios") or []
    if not entries and cfg.get("radio") and cfg.get("device"):
        entries = [{"id": "radio", "name": cfg.get("radioName") or "Radio",
                    "model": cfg["radio"], "device": cfg["device"]}]
    radios, seen = [], set()
    for i, entry in enumerate(entries):
        if not entry.get("id"):
            raise ValueError(f"radios[{i}] has no id")
        if str(entry["id"]) in seen:
            raise ValueError(f"radio id {entry['id']!r} is used twice")
        seen.add(str(entry["id"]))
        radio = Radio(cfg, entry)
        if radio.available:
            radios.append(radio)
        else:
            print(f"  radio {radio.id}: no model or device; skipped")
    return radios


# --- who may call --------------------------------------------------------------

# Origins that belong to a browser extension, not to a web page. A browser puts one of
# these in the Origin header of a request an extension makes; no web page can.
EXTENSION_SCHEMES = ("chrome-extension://", "moz-extension://", "safari-web-extension://")


def web_request_refused(headers, allowed_origins):
    """
    Why a request must be refused because a web page sent it, or None to serve it.

    The connector has no authentication, and binding to 127.0.0.1 keeps out other
    machines but not the pages open in this machine's own browser: any of them can send
    a request to localhost, even a plain <img src> that needs no script at all. Left
    open, any page could retune the radio or put contacts in the log. So a request from
    a web page is refused unless its origin is listed in allowedOrigins.

    What is served: a browser extension (its Origin is chrome-extension:// or the like),
    and programs outside a browser - curl, scripts, a logger - which send none of the
    headers below. A browser marks every request a page makes, with Origin (a script's
    request, any POST), with Sec-Fetch-Site (all requests, in every current browser) or
    at least with a Referer, and any of these is enough to tell.
    """
    origin = headers.get("Origin")
    if origin:
        if origin.startswith(EXTENSION_SCHEMES) or origin in allowed_origins:
            return None
        return f"requests from web pages are refused (Origin: {origin})"
    # No Origin: a page's plain GET (an image, a link), or not a browser at all.
    # "none" is what a browser sends for a request no page initiated, such as one an
    # extension makes or a URL typed into the address bar.
    site = headers.get("Sec-Fetch-Site")
    if site and site != "none":
        return f"requests from web pages are refused (Sec-Fetch-Site: {site})"
    referer = headers.get("Referer") or ""
    if referer.startswith(("http://", "https://")):
        return "requests from web pages are refused (sent with a Referer)"
    return None


# --- request handling ---------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = f"{NAME}/{VERSION}"
    cfg = None
    logger = None
    radios = []
    allowed_origins = ()

    def _radio(self, rid):
        """The radio a request names, or the default. None if the id is unknown."""
        if not self.radios:
            return None
        if rid in (None, ""):
            return self.radios[0]
        return next((r for r in self.radios if r.id == str(rid)), None)

    # -- plumbing --

    def _send(self, status, payload, content_type="application/json; charset=utf-8"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # CORS headers name the caller's own origin, and only an origin that is allowed
        # to call at all; never "*", which would let any web page read the answers. An
        # extension's service worker with host permission does not need them; a content
        # script, or an extension without that permission, does.
        origin = self.headers.get("Origin")
        if origin and web_request_refused(self.headers, self.allowed_origins) is None:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Vary", "Origin")
            if self.headers.get("Access-Control-Request-Private-Network"):
                # Chrome's Private Network Access asks this before a public page may
                # reach localhost; only an allowed origin gets here.
                self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        self.wfile.write(body)

    def _ok(self, **fields):
        self._send(200, {"ok": True, **fields})

    def _fail(self, status, message):
        self._send(status, {"ok": False, "error": message})

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def log_message(self, fmt, *args):
        print(f"  {self.address_string()} {fmt % args}")

    def _refused(self):
        """Refuse a request a web page sent, before anything acts on it. True if refused."""
        why = web_request_refused(self.headers, self.allowed_origins)
        if why is None:
            return False
        print(f"  refused {self.command} {urlparse(self.path).path}: {why}")
        self._fail(403, why + "; add the origin to allowedOrigins in config.json to allow it")
        return True

    def do_OPTIONS(self):
        if self._refused():
            return
        self._send(204, b"")

    # -- routing --

    def do_GET(self):
        if self._refused():
            return
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/api/v1/health":
            return self._health()
        if path == "/":
            return self._send(200, b"pota-connector is running\n", "text/plain; charset=utf-8")
        # Older POTAPlus-shaped routes, kept so an existing installation keeps working.
        if path in ("/log4om/ping", "/dxlab/dxkeeper/ping"):
            return self._send(200, b"PING", "text/plain; charset=utf-8")
        if path == "/log4om/log":
            return self._legacy_log()
        if path == "/omnirig/qsy":
            return self._legacy_qsy()
        self._fail(404, f"no such route: {path}")

    def do_POST(self):
        if self._refused():
            return
        path = urlparse(self.path).path.rstrip("/")
        try:
            if path == "/api/v1/qso":
                return self._qso()
            if path == "/api/v1/qsy":
                return self._qsy()
        except json.JSONDecodeError:
            return self._fail(400, "body is not valid JSON")
        except Exception as err:                      # noqa: BLE001 - reported, not swallowed
            # Into the log too: the client shows the reason, but only the log says which
            # request it was after the fact.
            print(f"  failed POST {path}: {err}")
            return self._fail(502, str(err))
        self._fail(404, f"no such route: {path}")

    # -- v1 --

    def _health(self):
        caps = ["qso"] + (["qsy"] if self.radios else [])
        self._ok(name=NAME, version=VERSION, api=1, capabilities=caps,
                 logger=f"UDP {self.cfg['loggerAddr']}:{self.cfg['loggerPort']} (N1MM format)",
                 rig="hamlib rigctl" if self.radios else "not configured",
                 radios=[{"id": r.id, "name": r.name} for r in self.radios])

    def _qso(self):
        body = self._body()

        started = body.get("startedAt")
        hz = body.get("frequencyHz")
        mode = (body.get("mode") or "").strip()
        contacts = body.get("contacts") or []
        for name, value in (("startedAt", started), ("frequencyHz", hz), ("mode", mode)):
            if not value:
                return self._fail(400, f"{name} is required")
        if not isinstance(contacts, list) or not contacts:
            return self._fail(400, "contacts must be a non-empty array")

        try:
            date, tm = utc_parts(started)
        except ValueError:
            return self._fail(400, f"startedAt is not an ISO 8601 timestamp: {started!r}")

        park = body.get("park") or {}
        my_park = body.get("myPark") or {}
        regions = park.get("regions") or []

        results = []
        for contact in contacts:
            call = (contact.get("call") or "").strip().upper()
            if not call:
                return self._fail(400, "every contact needs a call")

            fields = {
                "CALL": call,
                "QSO_DATE": date,
                "TIME_ON": tm,
                "FREQ": hz_to_mhz(hz),
                "MODE": mode.upper(),
                "RST_SENT": contact.get("rstSent"),
                "RST_RCVD": contact.get("rstRcvd"),
                # The first region only: ADIF STATE holds one. The rest stay in SIG_INFO
                # and the comment, where a multi-region park is not misrepresented.
                "STATE": regions[0].split("-")[-1] if regions else None,
                "SIG": "POTA" if park.get("reference") else None,
                "SIG_INFO": park.get("reference"),
                "QTH": park.get("reference"),
                "MY_SIG": "POTA" if my_park.get("reference") else None,
                "MY_SIG_INFO": my_park.get("reference"),
                "TX_PWR": body.get("txPowerW"),
                "COMMENT": body.get("comment"),
            }
            # Unknown extras are passed through rather than rejected.
            for key, value in (body.get("fields") or {}).items():
                fields.setdefault(key.upper(), value)

            results.append({"call": call, "status": self.logger.send(fields)})

        self._ok(results=results)

    def _qsy(self):
        body = self._body()
        hz = body.get("frequencyHz")
        mode = (body.get("mode") or "").strip()
        if not hz:
            return self._fail(400, "frequencyHz is required")
        if not mode:
            return self._fail(400, "mode is required")
        if not self.radios:
            return self._fail(400, "no radio is configured on this connector")
        radio = self._radio(body.get("radio"))
        if radio is None:
            known = ", ".join(r.id for r in self.radios)
            return self._fail(400, f"no radio {body.get('radio')!r} on this connector; it has {known}")
        radio.tune(hz, mode, body.get("bandwidthHz"))
        self._ok(frequencyHz=hz, mode=mode.upper(), radio=radio.id)

    # -- legacy, for POTAPlus --

    def _legacy_log(self):
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        park = region = None
        try:
            blob = json.loads(q.get("APP_L4ONG_QSO_AWARD_REFERENCES", "[]"))
            park = blob[0].get("R")
            region = (blob[0].get("G") or "").split(",")[0]
        except Exception:                              # noqa: BLE001
            pass                                       # a contact without park info still logs

        fields = {
            "CALL": q.get("CALL"), "QSO_DATE": q.get("QSO_DATE"), "TIME_ON": q.get("TIME_ON"),
            "FREQ": q.get("FREQ"), "MODE": q.get("MODE"),
            "RST_SENT": q.get("RST_SENT"), "RST_RCVD": q.get("RST_RCVD"),
            "STATE": region.split("-")[-1] if region else None,
            "SIG": "POTA" if park else None, "SIG_INFO": park, "QTH": park,
            "TX_PWR": q.get("TX_PWR"), "COMMENT": q.get("COMMENT"),
        }
        try:
            status = self.logger.send(fields)
        except Exception as err:                       # noqa: BLE001
            return self._send(500, str(err).encode(), "text/plain; charset=utf-8")
        self._send(200, b"DUPE" if status == "duplicate" else b"OK", "text/plain; charset=utf-8")

    def _legacy_qsy(self):
        q = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        try:
            hz, mode = int(q.get("freq", 0)), (q.get("mode") or "").upper()
        except ValueError:
            hz, mode = 0, ""
        if not hz or not mode:
            return self._send(400, b"Invalid or missing freq/mode", "text/plain; charset=utf-8")
        radio = self._radio(q.get("radio"))
        if radio is None:
            return self._send(400, b"No such radio, or none configured", "text/plain; charset=utf-8")
        try:
            radio.tune(hz, mode)
        except Exception as err:                       # noqa: BLE001
            return self._send(500, f"rigctl failed: {err}".encode(), "text/plain; charset=utf-8")
        self._send(200, b"OK", "text/plain; charset=utf-8")


def main():
    # Line by line, also when stdout is a file, as under launchd: otherwise the log lags
    # by a buffer's worth, and a refused request does not show up when it happens.
    sys.stdout.reconfigure(line_buffering=True)
    cfg = load_config(sys.argv[1] if len(sys.argv) > 1 else "config.json")
    Handler.cfg = cfg
    Handler.logger = Logger(cfg)
    Handler.allowed_origins = tuple(o.rstrip("/") for o in cfg.get("allowedOrigins") or [])
    try:
        Handler.radios = radios_from_config(cfg)
    except ValueError as err:
        sys.exit(f"config: {err}")

    addr, port = cfg["bindAddr"], int(cfg["port"])
    print(f"{NAME} {VERSION}")
    print(f"  listening on http://{addr}:{port}")
    print(f"  logger  UDP {cfg['loggerAddr']}:{cfg['loggerPort']}, file {cfg['logFileName']}")
    for i, radio in enumerate(Handler.radios):
        print(f"  radio   {radio.describe()}{'  [default]' if i == 0 else ''}")
    if not Handler.radios:
        print("  radio   not configured — /api/v1/qsy will refuse")
    print("  callers browser extensions and local programs"
          + (", and " + ", ".join(Handler.allowed_origins) if Handler.allowed_origins else "")
          + "; other web pages are refused")
    if addr not in ("127.0.0.1", "localhost", "::1"):
        print("  WARNING: reachable beyond this machine, and there is no authentication")

    try:
        ThreadingHTTPServer((addr, port), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
