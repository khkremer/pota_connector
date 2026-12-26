# POTA connector API — v1

The interface between a POTA browser extension and a connector running on the operator's
own machine. The connector forwards contacts to a logging program and tunes a radio.

This document is the agreement. The implementation language is irrelevant to it; a port
to anything that can serve HTTP and run a subprocess should need nothing else.

## Principles

Four things went wrong in the interface this replaces, and each has a rule here.

- **Names describe what a thing does**, not which product first happened to speak the
  format. The old routes were named for Log4OM and OmniRig, neither of which was ever
  involved.
- **One unit for frequency: hertz.** Everywhere, in both directions. The old interface
  used kilohertz in the feed, megahertz for logging and hertz for tuning, and left every
  party to remember which.
- **One timestamp field**, ISO 8601 with an explicit `Z`. Not a separate date and time in
  two formats whose timezone is implied.
- **State-changing operations are POSTs with JSON bodies.** Structured data does not have
  to be smuggled through a query string inside a vendor-specific blob.

## Transport

`http://<host>:<port>` — localhost by default. No authentication, so a connector should
bind to `127.0.0.1` unless the browser is genuinely on another machine.

All requests and responses are `application/json; charset=utf-8`.

**Connectors must refuse requests from web pages.** Binding to `127.0.0.1` keeps other
machines out, but not the pages open in the operator's own browser, and any of those can
send a request to localhost — a plain `<img src>` is enough. With no authentication, an
open connector lets any page retune the radio or write to the log. So a connector:

- **serves** a request whose `Origin` is a browser extension's (`chrome-extension://…`,
  `moz-extension://…`, `safari-web-extension://…`), and a request with no `Origin`, no
  `Sec-Fetch-Site` other than `none`, and no `http(s)` `Referer`: that is a program
  outside a browser, such as `curl` or a script;
- **refuses with 403** a request that carries any other `Origin` (including `null`), a
  `Sec-Fetch-Site` of `cross-site`, `same-site` or `same-origin`, or an `http(s)`
  `Referer`, before acting on it — unless the operator has explicitly allowed that web
  origin.

A connector **must** answer `OPTIONS` for preflight. It sends CORS headers only to a
caller it serves, naming that caller's origin and never `*`:

```
Access-Control-Allow-Origin: chrome-extension://<id>
Access-Control-Allow-Headers: Content-Type
Access-Control-Allow-Methods: GET, POST, OPTIONS
Vary: Origin
```

**Clients should call from an extension's service worker** (or background page), with
host permission for the connector's address. Such a request needs no CORS headers at all.
A content script's request carries the web page's origin, and is refused unless the
operator allows that origin.

## `GET /api/v1/health`

Answers "what are you, and what can you do?" A client should call this before showing any
feature that depends on the connector.

```json
{
  "ok": true,
  "name": "pota-connector",
  "version": "1.1.0",
  "api": 1,
  "capabilities": ["qso", "qsy"],
  "logger": "RUMlogNG via N1MM UDP",
  "rig": "hamlib rigctl",
  "radios": [                                // since 1.1; the first is the default
    { "id": "kx3",  "name": "Elecraft KX3" },
    { "id": "ftx1", "name": "Yaesu FTX-1" }
  ]
}
```

`capabilities` is the useful part: a client should hide the tuning control entirely when
`qsy` is absent, rather than offering something that will fail. `logger` and `rig` are
free text for display and diagnosis.

`radios` lists the radios `qsy` can tune, in the connector's order, and is empty when
`qsy` is absent. `id` is what a client sends back; `name` is for display. A client may
keep the operator's choice by `id` across sessions, so a connector should not change ids
it has already handed out. A connector predating `radios` has exactly one radio, and a
client should treat a missing list that way.

A client that receives 404 here is talking to a connector predating this API and should
say so plainly — "your connector is too old" is actionable where a bare failure is not.

## `POST /api/v1/qso`

Log one or more contacts. All fields optional unless marked.

```jsonc
{
  "startedAt": "2026-07-31T14:05:09Z",   // REQUIRED, ISO 8601, UTC
  "frequencyHz": 14032400,                // REQUIRED, number, may be fractional
  "mode": "CW",                           // REQUIRED, as operated: CW, SSB, FT8, …

  "contacts": [                           // REQUIRED, at least one
    { "call": "K5KHK",                    //   REQUIRED
      "rstSent": "599",
      "rstRcvd": "599" }
  ],

  "park": {                               // the park being activated
    "reference": "US-1234",
    "regions": ["US-NY"],                 // several for a park spanning state lines
    "name": "Some Park"
  },
  "myPark": {                             // set only for park-to-park
    "reference": "US-9999",
    "regions": ["US-MA"]
  },

  "txPowerW": 100,
  "comment": "…",
  "fields": { "MY_GRIDSQUARE": "FN13" }   // extra ADIF fields, passed through verbatim
}
```

**`contacts` is an array even when it holds one entry.** Several operators at one site is
a normal situation, and a shape that has to change later is worse than one that looks
slightly heavy now.

**`regions` is an array** because a park may lie in several. A client must not join them
into one string; a connector must not split one.

### Response

```jsonc
// 200 — the request was understood; per-contact outcomes are inside
{
  "ok": true,
  "results": [
    { "call": "K5KHK", "status": "logged" },
    { "call": "W1AW",  "status": "duplicate" }
  ]
}
```

`status` is `logged` or `duplicate`. **A duplicate is not an error** — it means the
contact is already in the log, which the operator needs told plainly.

```jsonc
// 400 — the request itself was wrong; nothing was logged
{ "ok": false, "error": "frequencyHz is required" }

// 502 — the connector understood, but the logging program failed
{ "ok": false, "error": "UDP send failed: network unreachable" }
```

The distinction between 400 and 502 matters: one is the client's fault and one is not,
and they need different things from the operator.

## `POST /api/v1/qsy`

Tune the radio.

```jsonc
{
  "frequencyHz": 14032400,   // REQUIRED
  "mode": "USB",             // REQUIRED, a RADIO mode: USB, LSB, CW, CWR, PKTUSB, DATA-U…
  "bandwidthHz": 2500,       // optional; omit to use the connector's setting for the mode,
                             // or keep the radio's current filter if it has none
  "radio": "ftx1"            // optional, an id from /health's radios; omit for the default
}
```

**`mode` here is a radio mode, not a POTA mode.** Deciding that `SSB` on 40 m means `LSB`,
or that this rig wants `PKTUSB` for FT8, is the client's job — it is the only party that
knows the band and the operator's preferences. A connector passes the mode through.

```jsonc
// 200 — radio is the id of the one that was tuned
{ "ok": true, "frequencyHz": 14032400, "mode": "USB", "radio": "ftx1" }

// 400 — malformed request, or a radio id this connector does not have
{ "ok": false, "error": "mode is required" }

// 502 — the radio or its control program refused
{ "ok": false, "error": "rigctl failed: open: No such file or directory" }
```

A 502 **must carry the underlying error text**. `rigctl`'s own stderr names the actual
fault — no such device, port busy, unsupported mode — where any summary loses it.

## Notes for implementers

**Which radio a contact was made on** is not a field of its own. A client that knows it
sends ADIF `MY_RIG` in `fields`, like any other extra.

**Duplicate detection** is the connector's job, since it is the thing that knows what it
has already sent. Comparing callsign, date, time, mode and frequency over a short window
is sufficient.

**Frequency conversion** happens in the connector. ADIF wants megahertz; `rigctl` wants
integer hertz. Both derive from the one hertz value in the request, and neither belongs
in the client.

**Sub-hertz precision** may be discarded. `frequencyHz` permits a fractional value because
the source data does, but no logging format or radio preserves it.

**Unknown fields must be ignored, not rejected.** A client sending something a connector
does not understand should still get its contact logged.

## Compatibility with earlier interfaces

A connector may serve older routes alongside these. That is where compatibility belongs —
in the connector, which is the thing multiple clients talk to. A client should implement
only this version, and detect an old connector via `/api/v1/health`.
