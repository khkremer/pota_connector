# POTA connector

A small HTTP service that lets a POTA browser extension log contacts to your logging
program and tune your radio. It runs on your own machine and talks to nothing else.

Contacts go out over UDP in the N1MM format, which [RUMlogNG](https://www.dl2rum.de/rumsoft/RUMLog.html)
and several other loggers read, and are also appended to an ADIF file you can import
directly. The radio is driven through [hamlib](https://hamlib.github.io/)'s `rigctl`.

**Standard library only.** No install step, no dependency tree — anywhere Python 3 is
already present, which on macOS and Linux is everywhere.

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
| `radio` | hamlib model number — `rigctl -l` lists them (`2045` is an Elecraft KX3) |
| `device` | Serial port, or `host:port` for a running `rigctld` |
| `serialSpeed` | Must match the radio's own setting |
| `loggerAddr` / `loggerPort` | Where your logger listens for N1MM UDP |
| `logFileName` | ADIF output path, or empty to write no file |

Leave `radio` and `device` empty if you only want logging. The connector then reports
itself as not offering rig control, and a client will hide the tuning control rather than
offering something that cannot work.

> **There is no authentication.** Anything that can reach this can retune your radio and
> write to your log. Keep `bindAddr` at `127.0.0.1` unless the browser is genuinely on
> another machine.

## Running it automatically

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
alongside, so an existing POTAPlus installation keeps working against this connector.

That is where compatibility belongs: in the connector, which several clients talk to,
rather than in each client.

## Licence

[MIT](LICENSE).
