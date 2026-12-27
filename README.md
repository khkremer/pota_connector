# POTA connector

A small HTTP service that lets a POTA browser extension log contacts to your logging
program and tune your radio. It runs on your own machine and talks to nothing else.

Contacts go out over UDP in the N1MM format, which [RUMlogNG](https://www.dl2rum.de/rumsoft/RUMLog.html)
and several other loggers read, and are also appended to an ADIF file you can import
directly. The radio is driven through [hamlib](https://hamlib.github.io/)'s `rigctl`.

Its client is [**POTA Hunter Helper**](https://github.com/khkremer/pota_hunter_helper), a browser extension for the
[POTA](https://pota.app) spotting page: its LOG button sends the contact here, and its
QSY links tune the radio. Any client that speaks [the API](CONTRACT.md) works, and the
older POTAPlus extension can too (see [Older clients](#older-clients)).

**Standard library only.** No install step, no dependency tree — anywhere Python 3 is
already present, which on macOS and Linux is everywhere.

## Requirements

- **Python 3.9 or later.** macOS ships it as `/usr/bin/python3` (it may ask to install the
  Command Line Tools the first time); most Linux distributions include it.
- **hamlib**, for rig control: it provides `rigctl`, and `rigctld` if you share the
  radio with other programs. Not needed if you only log.
  - macOS with Homebrew: `brew install hamlib` (installs to `/opt/homebrew/bin` on Apple
    Silicon, `/usr/local/bin` on Intel)
  - macOS with MacPorts: `sudo port install hamlib` (installs to `/opt/local/bin`)
  - Debian, Ubuntu, Raspberry Pi OS: `sudo apt install libhamlib-utils`
- **A logging program that takes contacts over UDP**, for logging. The connector sends
  each contact as an ADIF record in N1MM Logger+'s UDP wrapper
  (`<command:3>Log<parameters:N> …`), which [RUMlogNG](https://www.dl2rum.de/rumsoft/RUMLog.html)
  reads. Turn on your logger's UDP input and point `loggerAddr`/`loggerPort` at it. If
  your logger has no such input, set `logFileName` and import the ADIF file instead.

## Setup

```bash
cp config.json.example config.json     # then edit it
python3 pota_connector.py
```

| Key | Meaning |
|---|---|
| `port` | HTTP port (default `8073`) |
| `bindAddr` | `127.0.0.1` for this machine only; `0.0.0.0` to allow the whole network |
| `rigctlPath` | Path to `rigctl`. Homebrew on Apple Silicon: `/opt/homebrew/bin/rigctl`; MacPorts: `/opt/local/bin/rigctl` |
| `radios` | The radios it can tune — see below |
| `serialSpeed` | Default serial speed; must match the radio's own setting |
| `loggerAddr` / `loggerPort` | Where your logger listens for N1MM UDP |
| `logFileName` | ADIF output path, or empty to write no file |
| `allowedOrigins` | Web origins allowed to call it, e.g. `["https://pota.app"]`; normally empty — see below |

Each entry in `radios` is one radio:

| Key | Meaning |
|---|---|
| `id` | Short name a client sends to pick this radio, e.g. `kx3`. Don't change it once a client has saved it |
| `name` | What a client shows, e.g. `Elecraft KX3` |
| `model` | hamlib model number — `rigctl -l` lists them (`2045` is an Elecraft KX3, `1051` a Yaesu FTX-1); `2` for a running `rigctld` |
| `device` | Serial port, or `host:port` for a running `rigctld` |
| `serialSpeed`, `bandwidths` | Optional, overriding the top-level values for this radio |

`bandwidths` maps a radio mode to the passband, in Hz, the radio is set to when it is
tuned to that mode. A mode that is not listed keeps whatever filter the radio already has
for it — for example `PKTUSB` for FT8, unless you add it. `0` asks hamlib for its
"normal" passband, which is not always what you would expect (500 Hz for `PKTUSB` on an
FTX-1).

The first radio is the default, used when a client does not name one. A config from 1.0,
with a single `radio` and `device` at the top level instead of `radios`, still works: it
is one radio with the id `radio`.

**Sharing a radio with other programs.** Only one process can have a serial port open.
If a logger or a digital-mode program also controls the radio, run hamlib's `rigctld` for
it and point everything, this connector included, at `localhost:<port>` with model `2`:

```bash
rigctld -m 2045 -r /dev/cu.usbserial-XXXXXXXX -s 38400 -T 127.0.0.1 -t 4532
```

Leave `radios` empty if you only want logging. The connector then reports
itself as not offering rig control, and a client will hide the tuning control rather than
offering something that cannot work.

> **There is no authentication.** Anything that can reach this can retune your radio and
> write to your log. Keep `bindAddr` at `127.0.0.1` unless the browser is genuinely on
> another machine.

**Web pages are refused.** `127.0.0.1` keeps other machines out, but not the web pages
open in your own browser, and any of them could otherwise send a request to the
connector. So it serves only browser extensions and programs outside a browser (`curl`,
scripts), and answers any request a web page makes with `403`. The connector's log shows
each one it refuses. If a client of yours really does run inside a web page (an
extension's content script does), list that page's origin in `allowedOrigins`. Every
page from that origin can then reach the connector, so only allow a site you trust.

## Running it automatically

### macOS

```bash
./install-launchd.sh
```

Installs it as a login service: started when you log in, restarted whenever it exits for
any reason, no terminal window involved. launchd will not respawn faster than every ten
seconds, so a persistent failure throttles instead of spinning.

It uses `/usr/bin/python3` — Apple's — rather than whichever `python3` happens to be first
on your PATH, so the service does not break when Homebrew or MacPorts moves things. The
connector needs only the standard library, so the system interpreter is enough.

```
log        ~/Library/Logs/pota-connector.log
status     launchctl print gui/$(id -u)/net.khk.pota-connector | head -20
restart    launchctl kickstart -k gui/$(id -u)/net.khk.pota-connector
remove     ./install-launchd.sh --uninstall
```

### Linux

There is no installer for Linux. Run `python3 pota_connector.py config.json` by hand, or
as a systemd user service. This unit is a starting point, not something the connector
ships or has been tested with. Change the paths to where you put the connector:

```ini
# ~/.config/systemd/user/pota-connector.service
[Unit]
Description=POTA connector

[Service]
WorkingDirectory=%h/pota-connector
ExecStart=/usr/bin/python3 %h/pota-connector/pota_connector.py %h/pota-connector/config.json
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now pota-connector
journalctl --user -u pota-connector -f      # the log
```

On Linux the serial port is usually `/dev/ttyUSB0` or `/dev/ttyACM0`, and your user must
be in the `dialout` group to open it.

## Checking it works

```bash
curl http://localhost:8073/api/v1/health
```

## The API

[CONTRACT.md](CONTRACT.md) is the specification — it is the agreement between client and
connector, and is deliberately independent of the language either is written in.

In short: `GET /api/v1/health`, `POST /api/v1/qso`, `POST /api/v1/qsy`, JSON throughout,
frequencies in **hertz** everywhere, one ISO 8601 timestamp, and contacts as an array so
that several operators at one site need no change of shape.

### Older clients

The POTAPlus-shaped routes — `/log4om/log`, `/log4om/ping`, `/omnirig/qsy` — are served
alongside, so an existing POTAPlus installation can keep using this connector.

If POTAPlus makes its requests from the POTA page itself, rather than from its
extension background, the connector refuses them as it does any web page's. They show up
as `refused` in the log. Then add the page's origin, `"allowedOrigins": ["https://pota.app"]`,
and keep in mind that this lets every page on pota.app reach the connector.

That is where compatibility belongs: in the connector, which several clients talk to,
rather than in each client.

## Licence

[MIT](LICENSE).
