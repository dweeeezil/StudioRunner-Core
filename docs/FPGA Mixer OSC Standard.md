Alexander Kelly
18 Aug 2026 (revised 4 Oct 2026: amendments A–H folded in; 8 Oct 2026: snapshots, virtual groups, channel names, I/O patch, channel counts, config changed; 31 Oct 2026: inserts; 21 Dec 2026: devices and endpoints, channel colours)

This is the one source of truth for the mixer's OSC protocol. The 4 Oct 2026 revision merges the amendments agreed for the StudioRunner controller (A: name and alias, B: config, C: metering, D: TCP framing, E: discovery, F: value encoding, G: error reply, H: ping) and the device rules decided with them. The change log is at the end.

## Command Structure

All OSC commands operate under a set/get structure. Set commands pass a value which is then echoed back to the controller to confirm. Get commands just retrieve a value, useful for synchronization.

Set commands can be sent by controllers to set mixer values, but are also sent by the mixer itself to all network controllers on a value change to ensure synchronization.

The mixer hardware should never need to send get commands. It is the overarching authority on any value conflict.

Set/Get commands follow the same naming convention:
```
	/<mixer name>/set/<zone>/<index>/<module>     <value>
	/<mixer name>/get/<zone>/<index>/<module>
```

Mixer name: Host device name (see *Mixer name and the `/mixer/` alias*)

Zone: Where the value exists:
- inputChannel
- busChannel
- outputChannel
- inputMatrix (input-> bus matrix)
- busMatrix (bus -> output matrix)
- system

Index: Which part of the corresponding zone you're referring to. This can be a channel index or a matrix crosspoint written as "rowIndex_columnIndex". See matrix controls below.

Module: The actual value you're setting/getting. Can be as simple as level, but can also refer to more complex DSP values such as "eq_band4_freq"

Value: In most cases is a float, but can also be used for config strings:
```
/mixer/set/system/deviceName     "FOHmixer"
/FOHmixer/set/inputChannel/0/level     -6.0
```

NOTE: changing settings like deviceName will require you to change your OSC address space to reflect the change. This may cause issues with device/controller sync if controllers don't know to start listening to the new address space they just assigned. (See *The `system` zone* for how a rename is confirmed.)

### Command kinds

The segment after the mixer name is the command kind:

| Kind | Direction | Form | Section |
|---|---|---|---|
| `set` | both | `/<name>/set/<zone>/<index>/<module> <value>` | above; *Set and get* |
| `get` | controller → mixer | `/<name>/get/<zone>/<index>/<module>` | *Set and get* |
| `meter` | both | `/<name>/meter/subscribe ...` (controller), `/<name>/meter/<zone> <blob>` (mixer) | *Metering* |
| `error` | mixer → controller | `/<name>/error <path> <reason>` | *Error reply* |
| `ping` / `pong` | controller → mixer / mixer → controller | `/<name>/ping <token>`, `/<name>/pong <token>` | *Ping* |
| `snapshot` | both | `/<name>/snapshot/<request> ...` (controller), `/<name>/snapshot/list|data|loaded ...` (mixer) | *Snapshots* |
| `config` | mixer → controller | `/<name>/config/changed` | *Config changed* |
| `timecode` | both | `/<name>/timecode/subscribe <port>` (controller), `/<name>/timecode ...` (mixer) | *Timecode* |
| `device` | both | `/<name>/device/alias|label|forget ...` (controller; echoed by the mixer) | *Devices* |

A message with any other kind is ignored.

### Transports

- **TCP** (two-way): every command; `snapshot` is TCP only. The mixer's replies, echoes and broadcasts go to TCP controllers. Framing: see *TCP framing*.
- **UDP control** (write-only): `set` only, one OSC message per datagram. Nothing is ever sent back over it: no reply, no error. An accepted UDP `set` is broadcast to the TCP controllers like any other.
- **UDP meters** (mixer → controller): see *Metering*.

The reference server listens on TCP 8000 and UDP 8001.

## Channel Control Examples

```
/<mixer name>/set/inputChannel/0/level     -6.0
/<mixer name>/set/inputChannel/10/compressor_threshold     -16.4
```

## Matrix Control Examples
```
/mixer/set/inputMatrix/5_8/level     -24.0
/mixer/set/inputMatrix/5_8/delay     2.39
```
Sets the level of input 5 going to bus 8 to -24db, and delays it by 2.39ms

## Mixer name and the `/mixer/` alias

- The mixer answers to its current name **and** to the reserved alias `mixer`: `/mixer/set/...` and `/FOHmixer/set/...` are the same request to a mixer named `FOHmixer`, on TCP and UDP. Messages under any other name are ignored.
- A mixer that has never been named is called `mixer` (the factory state). It answers to `/mixer/` only, and reports `mixer` as its `deviceName`.
- **Name rules:** letters, digits, `-`, `_` and `.`; 1 to 63 bytes (a Bonjour label); not `mixer`. Spaces and `/` would break addresses. A rename that breaks a rule is refused (see *The `system` zone*).
- Everything the mixer sends is addressed under its current name.
- Controllers don't require the first segment of an **incoming** message to match a known name: the TCP connection is the identity. For **outgoing** messages a controller uses the mixer's current name if it knows it, otherwise `/mixer/`. On a `system/deviceName` set (echo or broadcast) a controller switches its outgoing prefix to the new name.

## Values

- **Kinds.** Each module has a type, published in the config (*Config*): `float`, `int`, `bool`, `enum` or `string`.
- **Encoding.** Numbers of every type (including `bool`, `int` and `enum`) travel as OSC float `f`. The mixer also accepts `i`, `T` and `F` for them. Strings travel as OSC string `s`.
- **The mixer applies, then echoes what it applied:**
  - numbers are clamped to the module's `min`/`max` (for `level`: ≤ −90 dB is −90, which means off; the ceiling is the hardware's, +6.02 dB for today's Q2.16 gains);
  - `bool` values snap to 0 or 1 (≥ 0.5 is 1); `int` values round to the nearest integer;
  - non-finite numbers are remapped before clamping: NaN and −inf to −99.9, +inf to +99.9;
  - an `enum` value must be one of the module's `options`; anything else is refused.

  Clamping and snapping are **not** errors: the echo carries the applied value, and a controller takes that value as the truth.
- A value of the wrong kind (a string for a number, a number for a string, or an OSC type other than `f i T F s`) is refused.

## Set and get

- Every accepted `set`, from any TCP controller or from UDP, is broadcast to **all** TCP controllers, including the sender. That broadcast is the echo: there is no separate confirmation.
- A refused `set` is neither applied, stored nor echoed. The sender gets an *Error reply* (TCP only).
- A `get` is answered with a `set` message carrying the current value, to the requesting controller only. Nothing is broadcast, since nothing changed.
- `set` and `get` only work on parameters the mixer has: the zones, indices and modules its config lists, plus the `system` settings. Anything else is refused with an *Error reply*.
- The mixer keeps every parameter across a power cycle.

## The `system` zone

`system` has no index: its addresses are `/<name>/<set|get>/system/<setting>`. A trailing slash is allowed and means the same (`system/deviceName/` is `system/deviceName`); controllers send it without one.

- **`deviceName`** (string): the mixer name. A rename is confirmed by a broadcast of the new name under the **old** name (the name the mixer had when the request arrived, even if the request used `/mixer/`); from then on, every message uses the new name. A refused rename (the name breaks a rule, or the value is not a string) is answered to the **sender only** with a `set` carrying the name that stands, followed by an *Error reply*; nobody else hears anything.
- **`config`**: not a setting but a request; see *Config*.
- Other settings the mixer has are listed in the config's `system` block. A setting marked `readOnly` refuses every `set` with an *Error reply*.

## Config

A controller learns everything about the mixer, including its topology, module metadata and current values, from one request:

```
/<name>/get/system/config
```

The reply goes to the requesting controller only, on the same TCP connection, as a `set` whose value is UTF-8 JSON in an OSC string (or an OSC blob):

```
/<name>/set/system/config     "<json>"
```

Shape:

```json
{
  "schemaVersion": 1,
  "deviceName": "FOHmixer",
  "firmware": "0.5.0",
  "sampleRate": 48000,
  "zones": {
    "inputChannel":  { "count": 8, "modules": ["level", "mute"] },
    "busChannel":    { "count": 8, "modules": ["level"] },
    "outputChannel": { "count": 8, "modules": ["level"] },
    "inputMatrix":   { "rows": 8, "cols": 8, "modules": ["level"] },
    "busMatrix":     { "rows": 8, "cols": 8, "modules": ["level"] }
  },
  "modules": {
    "level": { "type": "float", "unit": "dB", "min": -90, "max": 6.02, "default": 0, "group": "level" },
    "mute":  { "type": "bool", "default": 0, "group": "level" }
  },
  "system": {
    "deviceName": { "type": "string", "default": "mixer" },
    "sampleRate": { "type": "enum", "unit": "Hz", "options": [48000], "default": 48000, "readOnly": true }
  },
  "values": {
    "inputChannel/0/level": -6.0,
    "inputMatrix/5_8/level": -24.0,
    "system/deviceName": "FOHmixer"
  }
}
```

Rules:

- **`schemaVersion`** (required) is a breaking-change number. A controller refuses a newer version than it supports. Additive changes (new optional keys, new module types) don't bump it.
- **`zones`** (required): channel zones have `count`, matrix zones `rows` and `cols`, and every zone lists its `modules`. With *Channel counts* these are the current counts, not the hardware's maximum. For a matrix, row = source, column = destination. A zone absent from `zones` does not exist on the mixer; a module absent from a zone's list is not implemented there. `system` is never listed here.
- **`modules`** (required) is metadata, keyed by module name: `type` (`float`, `int`, `bool`, `enum`, `string`), and optionally `unit`, `min`, `max`, `default`, `options` (for `enum`), `group` and `linked`. `group` is for UI clustering (`level`, `eq`, `dynamics`, `delay`, ...); grouping is never inferred from underscores in module names. `linked: true` means the module follows virtual groups (*Virtual groups*); absent means it doesn't. `maxLength` (strings) is the longest value the mixer accepts, in UTF-8 bytes; longer is refused. `optionLabels` (enums) is a list of strings, the same length as `options`: the label to show for each option, in the same order (`"optionLabels": ["None", "Analog 1", ...]` beside `"options": [0, 1, ...]`). Absent: a controller shows the numbers. The value sent and stored is always the number, never the label.
- **`system`**: the mixer's settings, keyed by setting name, with the same metadata fields as `modules` plus optional `readOnly`. Absent: the mixer has only `deviceName`.
- **`level`** has the mixer's real range: `min` −90 (off) and `max` the hardware ceiling.
- **`values`** keys are `<zone>/<index>/<module>`, the same as the address tail of a `set`, so applying the snapshot reuses the path for incoming sets. For `system` the key is `system/<setting>`. Values are **sparse**: an absent entry is its module's `default`. `system/deviceName` is always present.
- Numbers in `values` should be float32-representable: OSC carries float32, and controllers store values at that precision.
- `deviceName` (top level) is the current name, `firmware` a version string, `sampleRate` in Hz.
- **`capabilities`** (optional): a list of optional features the mixer implements: `"snapshots"` (*Snapshots*), `"inserts"` (*Inserts*), `"timecode"` (*Timecode*), `"devices"` (*Devices*; with it the config has a top-level `devices` array). Absent or empty: none. A mixer ignores a command kind it doesn't implement without a reply, so controllers check this list before offering a feature.
- Tolerance (controllers): unknown keys are ignored, unknown module types are shown as a plain number, missing optional fields get defaults. A missing or invalid required field (`schemaVersion`, `zones`, `modules`) fails the connection.

### Connect ordering

No revision counters: TCP ordering is the mechanism.

1. The controller opens TCP and starts reading.
2. The controller sends `get/system/config`.
3. Any `set` that arrives before the config reply is older than the snapshot; the controller discards it.
4. The controller applies the config reply (topology and `values`).
5. Everything after it is processed normally.

This requires the mixer to serialize the snapshot into the **same TCP stream** as its broadcast `set`s: no broadcast may be sent between reading the state for the snapshot and sending it.

### Config changed

When the mixer's topology changes (a zone's count, rows or columns; a zone or module appearing or going; with *Devices*, a device arriving, leaving, being renamed or getting ports, which changes the patch's options and the `devices` block), `set`s can't describe it. The mixer then sends, to **every** TCP controller:

```
/<name>/config/changed
```

(no arguments). A controller answers by running *Connect ordering* again from step 2: send `get/system/config`, discard every `set` that arrives before the reply, apply the reply. Nothing is lost: the reply holds every value, and it is serialized into the same stream as the broadcasts.

- It follows the broadcast of the `set` or `device` command that caused it (a *Channel counts* setting, a `device/alias`, ...), so every controller first sees the echo, then `config/changed`. A device plugged in or unplugged sends it with no echo before it. A `set` that doesn't change the value is echoed as usual but sends no `config/changed`.
- Until the new config is applied, a controller may receive `set`s or meter blobs for the new topology: it discards the `set`s (as above) and sizes a meter blob by its length (*Metering*).
- A controller that doesn't know the `config` kind ignores it (the rule for unknown kinds) and keeps the old topology until it reconnects.

## Error reply

The mixer answers a refused request with

```
/<name>/error     <path:string> <reason:string>
```

to the requesting TCP controller only. `path` is the request's address tail after the command, without a trailing slash (`inputChannel/99/level`, `system/deviceName`, `meter/subscribe`). `reason` is human-readable, for logs and the UI; controllers don't parse it.

Refused requests:

- a `get` or `set` of a path the mixer doesn't have (unknown zone, index out of range (including a channel beyond a *Channel counts* setting), module not implemented there, unknown setting);
- a `set` without a value, or with a value of the wrong kind;
- a string longer than its module's `maxLength`, or containing a control character;
- a `set` of a `readOnly` setting;
- an `enum` value outside its `options`;
- an invalid `deviceName` (after the current-name reply, see *The `system` zone*);
- a malformed `meter/subscribe` (see *Metering*);
- a refused `snapshot` request (see *Snapshots*).

Clamping is never an error. UDP requests never get an error reply. A message under an unknown name, or with an unknown command kind, is ignored without one.

## Metering

Meters stream over UDP, mixer → controller, separate from TCP control. The controller chooses the UDP port it listens on.

**Subscribe** (controller → mixer, TCP):

```
/<name>/meter/subscribe     <port:int> <rateHz:int> <zoneMask:int>
```

- `zoneMask`: bit 0 `inputChannel`, bit 1 `busChannel`, bit 2 `outputChannel`, bit 3 `dyn` (the dynamics' gain reductions, below). Bits for zones the mixer doesn't have are ignored.
- The mixer streams to the **source IP of the TCP connection**, at `port`.
- `rateHz` is clamped to 1–120. Controllers default to 30.
- **Lease:** a subscription expires 5 s after the last `subscribe`. Controllers re-send every 2 s while connected. `zoneMask` 0 unsubscribes at once. Closing the TCP connection ends the subscription.
- Re-subscribing with a new port moves the stream; with the same port it renews the lease and updates the rate and zones.
- A `subscribe` that isn't three integers (`i`, or `f` with an integral value), or whose port is 0 or above 65535, is refused with an *Error reply*.

**Stream** (mixer → controller, UDP), one message per subscribed zone per tick:

```
/<name>/meter/<zone>     <blob>
```

- Blob, big-endian: `uint32 sequence`, then `N × int16` peaks in units of 0.01 dBFS; `-32768` is silence / no signal. `N` is the zone's channel `count` from the config. After a count change (*Channel counts*) blobs carry the new count at once, possibly before the controller has the new config: a controller takes `N` from the blob's length, (length − 4) / 2, and ignores peaks for channels it doesn't show.
- `sequence` is per zone per subscriber: it starts at 0 when the subscription starts, increments by 1 per message and wraps at 2³². A message that is dropped still uses its number, so gaps are visible.
- The peak is the highest since the previous message for that zone (nothing between two ticks is lost).
- Tap point: post-DSP of that zone. Reserved for later: `meter/<zone>_pre`.
- **The zone `dyn`** (with the insert type `dyn`): one value per dynamics **slot** (`N` = the pool's `count`), the gain reduction in 0.01 dB, 0 or more (0 = none), without the makeup; never `-32768`. The highest since the previous message, as for peaks.

## Channel names

Optional (the channel zones list the module `name`). Each channel has a nickname, a `string` module: `""` (the default) means none, and a controller then shows its own label ("Input 1"). It's an ordinary parameter (set, get, echo to every controller, kept across a power cycle, carried by snapshots); it never links. Longer than the module's `maxLength` (the reference server: 32 bytes) or containing a control character is refused with an *Error reply* (no string module accepts control characters).

## Channel colours

Optional (the channel zones list the module `color`). Each channel has a colour, an `enum` from a fixed, named palette: **0 = None** (the default: the controller's own look), 1 Red, 2 Orange, 3 Yellow, 4 Green, 5 Cyan, 6 Blue, 7 Purple, 8 Pink, 9 White. The config lists them (`options`, `optionLabels`); a controller draws each in its own shade (light and dark themes, a control surface with few LED colours), so the mixer stores the name, never an RGB value. Colours are only ever added at the end, never renumbered; a controller shows a number it doesn't know as None. An ordinary parameter, like `name`: set, get, echo, kept across a power cycle, carried by snapshots; it never links (each channel of a virtual group keeps its own).

```
/<name>/set/inputChannel/3/color  6.0      input 4 is blue
```

## Virtual groups

Optional (the channel zones list the module `vgroup`). Channels of one zone can be grouped, so that a change to one member applies to all of them (stereo and surround from mono channels).

- **`vgroup`** (`int`): 0 = not grouped, 1 … `max` = the group number (`max` from the config; the reference server: 64). Groups are per zone: input group 1 and bus group 1 are unrelated. It's an ordinary parameter (set, get, echo, kept across a power cycle, carried by snapshots). It is never linked itself.
- **Linked modules** carry `linked: true` in their config metadata (today `level`). A `set` of a linked module, over TCP or UDP, on a grouped channel applies **the same value to that module on every member** (below), with the usual value rules (all members end up with the same applied value). A refused `set` changes nothing.
- **Echo:** every changed parameter is broadcast as a `set`, **the requested one first**, then the others in index order. A controller treats the others as device-originated sets.
- **Channels:** a set on a channel with `vgroup` g ≠ 0 applies to every channel of the zone whose `vgroup` is g.
- **Matrix crosspoints never link**, whatever the groups of their row and column channels: grouped channels stay independently routable (a stereo pair can go to different buses and outputs instead of being summed). Linking applies to channel zones only, even for a module like `level` that matrices share.
- **Joining or leaving a group changes no other value**; the next set of a linked module brings the members together.
- **A snapshot recall** sets each parameter to its stored value; linking doesn't apply to it.

## I/O patch (sources and destinations)

Optional (`inputChannel` lists the module `source`, `outputChannel` lists `destination`). The mixer's channels are generic; the patch says which **endpoint** each one uses. With *Devices*, an endpoint is one channel of one device in one direction ("Scarlett 18i20 · Analogue 3", "Computer (USB) · 1"), whatever ports the device gets that day; a mixer without *Devices* has fixed I/O ports instead, and the rules are the same.

- **`source`** (`enum`, on `inputChannel`): the input endpoint the channel takes its signal from. **0 = None** (silence). Several input channels may use the same input.
- **`destination`** (`enum`, on `outputChannel`): the output endpoint the channel feeds. **0 = None** (it feeds nothing). An output belongs to **at most one** output channel: a `set` of a destination that another output channel has **moves it**: that channel's `destination` becomes 0. The echo is the requested `set` first, then `outputChannel/<other>/destination 0`; both take effect together. To send one mix to several outputs, route a bus to several output channels.
- **One output, several endpoints:** two endpoints can be the same output of the mixer: on the reference server, every AVB listener fed by the mixer's one AVB talker stream hears the same 8 outputs, so "MacBook Pro · In 3" and "Speaker · In 3" are one output (*Devices*, `sharesOutputsWith`). The move rule takes them as one while both are active: routing one moves the other, and both play the same channel. An inactive endpoint is its own output until it is active. If two output channels come to share an output later (a second listener connected), the lower channel plays it and the other is silent, its `destination` kept, until the user routes one of them again.
- **Options:** the config lists them (`options`) with their labels (`optionLabels`, *Config*), grouped by device, each labelled "Device · channel"; controllers show the labels in a picker and **never assume a numbering**. An endpoint's number is stable: it keeps it across power cycles, unplugging and replugging, and other devices coming and going, until the device is forgotten (*Devices*). Input and output endpoints are numbered in one series, so a number names one endpoint.
- **Silent endpoints:** an endpoint of a missing device, or one the mixer has no port for (`active` false in the `devices` block), stays a valid value: the channel keeps it and is silent until the device and its port return, when it plays again with no change to the patch.
- **Default: 0 for every channel.** A mixer that has never been patched is silent; nothing is patched for you.
- Ordinary parameters: set, get, echo, kept across a power cycle, carried by snapshots (a recall sets the patch; a recall that would leave two output channels on one destination resolves in index order like a run of `set`s: the later channel keeps it, the earlier is echoed as 0; an endpoint the mixer doesn't know, such as a forgotten device's, is recalled as 0). Never linked (*Virtual groups*).

In the config (shortened; `destination` is described the same way, with the output endpoints):

```json
"modules": {
  "source": { "type": "enum", "options": [0, 1, 2, ..., 17, ..., 33, 34, 35, 36],
              "optionLabels": ["None", "Computer (USB) · 1", "Computer (USB) · 2", ...,
                               "MacBook Pro · Out 1", ..., "M2 · In 1", "M2 · In 2", ...],
              "default": 0, "group": "patch" }
}
```

```
/<name>/set/inputChannel/0/source        17.0     input 1 ← MacBook Pro · Out 1
/<name>/set/outputChannel/2/destination  11.0     output 3 → Computer (USB) · 3
```

## Devices

Optional: a mixer that lists `"devices"` in `capabilities`. The config's top-level **`devices`** array lists every device the mixer has seen, in the order it first saw them, and then any device present now that the mixer can't use. The patch's options (*I/O patch*) and the timecode source (*Timecode*) are these devices' endpoints. When the list changes (a device arrives, leaves, is renamed, gets ports or loses them) the mixer sends `config/changed` (*Config changed*).

```json
"devices": [
  { "id": "computer", "kind": "usbDevice", "name": "Computer (USB)", "alias": "", "state": "connected",
    "supported": true, "clock": { "mode": "board" }, "room": "ok",
    "inputs":  [ { "endpoint": 1, "label": "1", "ownLabel": "1", "active": true }, ... ],
    "outputs": [ { "endpoint": 9, "label": "1", "ownLabel": "1", "active": true }, ... ] },
  { "id": "usb:1235:8215:P9X4A1B2", "kind": "usbHost", "name": "Scarlett 18i20 USB", "alias": "Drum rack",
    "state": "connected", "supported": true, "clock": { "mode": "resampled" }, "room": "short",
    "inputs":  [ { "endpoint": 41, "label": "Kick", "ownLabel": "Analogue 1", "active": true }, ...,
                 { "endpoint": 45, "label": "Analogue 5", "ownLabel": "Analogue 5", "active": false }, ... ],
    "outputs": [ ... ] },
  { "id": "avb:001b92fffe0a1c3d", "kind": "avb", "name": "StudioRunner AVB", "alias": "MacBook Pro",
    "state": "connected", "supported": true, "clock": { "mode": "board" },
    "streams": [ { "direction": "input",  "index": 0, "name": "Output 1-8", "connected": "board", "reason": null },
                 { "direction": "output", "index": 0, "name": "Input 1-8",  "connected": "board", "reason": null } ],
    "sharesOutputsWith": [ "avb:02000000000000a1" ],
    "inputs":  [ { "endpoint": 17, "label": "Out 1", "ownLabel": "Out 1", "active": true }, ... ],
    "outputs": [ { "endpoint": 25, "label": "In 1", "ownLabel": "In 1", "active": true }, ... ] },
  { "id": "usb:1a2b:0001:port-1-1.3", "kind": "usbHost", "name": "USB MIDI Keyboard", "alias": "", "state": "connected",
    "supported": false, "reason": "no audio streams", "inputs": [], "outputs": [] }
]
```

| Key | |
|---|---|
| `id` | the device's identity, stable across power cycles and replugging (opaque to controllers; the commands below take it). An `avb` device keeps its id when it comes back with another AVDECC entity id, as macOS does each time the mixer is enabled on a Mac: it is recognised by its (wired) MAC address. Another network adapter is another device |
| `kind` | `usbHost` (a USB audio device plugged into the mixer), `usbDevice` (a computer the mixer is a USB sound card for), `avb` (a device on the network, found by the mixer's own AVDECC controller) |
| `name`, `alias` | the device's own name, and the user's (`""` = none). Show the alias if there is one, else the name |
| `state` | `connected`; `available` (`avb` only: on the network, none of its streams connected to the mixer; its endpoints are inactive, and routing one connects it, see below); or `missing`: seen before, not there now. A missing device's endpoints stay pickable and silent |
| `supported` | `false`: present, but the mixer can't use it (`reason` says why); it has no endpoints and isn't remembered |
| `clock` | while present: `{"mode": "board"}` (runs on the mixer's clock), `{"mode": "resampled"}` (its own clock, resampled), and for `avb`: `{"mode": "own"}` (its own clock; the mixer doesn't hear it) or `{"mode": "mismatch"}` (the mixer hears it, but it doesn't follow the mixer's clock: expect clicks) |
| `room` | while present: `ok`, `short` (the mixer had ports for only some of its channels: the rest are inactive) or `none` (for none of them: often another device of the same kind has them) |
| `rate` | the device's own sample rate in Hz, when it isn't the mixer's |
| `inputs`, `outputs` | its endpoints: `endpoint` (the number the patch uses), `label` (to show: the user's, else the device's), `ownLabel` (the device's), `active` (it has a port now; false while the device is missing, or without room, or for `avb` while its stream isn't connected) |
| `streams` | `avb`, while present: its streams. `direction` (`input`: it sends to the mixer, its channels are `inputs`; `output`: the mixer sends to it), `index` (per direction, from 0), `name` (the device's), `connected` (`"board"`: to the mixer, `"other"`: to another device, `null`: not connected) and `reason` (`null`, or why it can't be connected to the mixer: `"format"`, a format the mixer doesn't take; `"own controller"`, it refused the mixer's connect and takes connections only from its own controller, as macOS does for a Mac, until it restarts; it isn't shown while the stream is connected) |
| `sharesOutputsWith` | `avb`, while the mixer feeds it and others: the ids of the devices that hear the same outputs (*I/O patch*, one output, several endpoints) |

The commands, controller → mixer over TCP; each is echoed to **every** controller as sent (the text as stored), then `config/changed`, and refused with an *Error reply* (path `device/alias` etc.) when it can't happen:

```
/<name>/device/alias   "<id>" "<text>"     rename a device (stored; "" = its own name)
/<name>/device/label   <endpoint:int> "<text>"    rename one endpoint (stored; "" = the device's label)
/<name>/device/forget  "<id>"              drop a missing device and its endpoints
/<name>/device/connect    "<id>" "input"|"output" <stream:int> ["take"]    an avb stream to the mixer
/<name>/device/disconnect "<id>" "input"|"output" <stream:int>             and away from it
```

- **Text** follows *Channel names* (at most `maxLength` bytes of the `name` module, 32 on the reference server; no control characters).
- **`connect` / `disconnect`** (`avb` devices). Usually not needed: **routing an endpoint of an `available` device connects its stream**, and a stream whose channels are routed stays connected. **`disconnect` sticks:** the routing stays, silent, and the mixer doesn't connect that stream again by itself until a `connect`, or until its channels are unrouted and routed again. The echo is as sent; the `config/changed` comes when the connection is made (on the reference server within a second or two). Refused with the reason when:
  - the device isn't present, isn't `avb`, or has no such stream;
  - the stream can't be connected (its `reason`), is connected already, or (`disconnect`) isn't connected to the mixer;
  - the mixer hears one device at a time, and the one it hears has routed channels; or the device's stream is connected to another device (`connected` `"other"`).

  `"take"` takes it anyway: the mixer stops hearing the other device, or the stream leaves the device it was connected to. Routing never takes a stream connected to another device; on the reference server, routing does take the mixer's input from a device none of whose channels are routed.
- **`forget`** is refused while the device is present (the computer always is). It frees the endpoint numbers for good: every channel using one is set to 0 (each echoed as a `set`, after the `device/forget` echo), and so is the timecode source; if the device comes back it is a new device with new endpoints.
- Aliases and labels are kept across a power cycle; snapshots don't carry them (they belong to the devices, not the mix).

Reference implementation (informative): the board's server takes the devices from the device service (`devd`, FPGAmixer `docs/discovery_proposal_2026-12-15.md` §13); the simulator has made-up devices, plugged and unplugged with `/<name>/sim/plug "<id>"` and `/<name>/sim/unplug "<id>"` (not part of this standard; a refusal lists the ids). The controller's spec is FPGAmixer `docs/devices_controller_spec_2026-12-21.md`.

## Channel counts

Optional (the config's `system` block lists `inputCount`, `busCount` and `outputCount`). They set how many input channels, buses and output channels the mixer has, up to the hardware's maximum.

- **`system/inputCount`**, **`system/busCount`**, **`system/outputCount`** (`int`, `min` 1, `max` the hardware's maximum (the reference server: 20), `default` the maximum).
- The config follows them: `inputChannel.count` = inputs, `inputMatrix` inputs × buses, `busChannel.count` = buses, `busMatrix` buses × outputs, `outputChannel.count` = outputs; so do the meter blobs.
- A change is echoed like any `set`, then `config/changed` goes to every TCP controller (*Config changed*).
- **Channels beyond a count are hidden**, not deleted: they aren't in the config, a `get` or `set` of them is refused, snapshots don't hold them and virtual groups don't reach them. They keep their values and are silent: nothing reaches an output through a hidden channel. Raising the count brings them back with their values. A hidden output channel's `destination` can be taken by a visible one (it becomes 0; nobody is told, since no controller has it).
- Counts are `system` settings, so snapshots don't carry them; a snapshot from a mixer with more channels counts the extra entries as skipped.

```json
"system": {
  "inputCount":  { "type": "int", "min": 1, "max": 20, "default": 20 },
  "busCount":    { "type": "int", "min": 1, "max": 20, "default": 20 },
  "outputCount": { "type": "int", "min": 1, "max": 20, "default": 20 }
}
```

```
/<name>/set/system/inputCount  8.0        (echo to every controller, then:)
/<name>/config/changed
```

## Inserts

Optional (config `capabilities` contains `"inserts"`). DSP processors live in **pools**, one per processor type, each with a fixed number of **slots** (instances). Any input channel, bus or output channel can run through any number of them, up to K, pre-fader, in any order, several of a type. The full controller-facing description, with examples and a checklist, is `docs/inserts_controller_spec_2026-10-31.md`; the rules:

- **Config:**
  - top-level `"inserts": { "maxPerChannel": K, "types": [...], "delayFrames": n }`;
  - one zone per type, named by it, `{ "count": <slots>, "modules": [...], "kind": "pool" }`, indexed by slot like a channel zone (a controller accepts unknown zone names that say `"kind": "pool"`);
  - the channel zones list the module `inserts` (`string`, `linked`).
  - A processor module's `default` is its identity (no effect on the audio). Today: type `gain`, module `gain_level` (dB, default 0); and type `eq` (since 17 Nov 2026), an 8-band parametric EQ: `eq_on`, and per band `eq_bandN_on`, `_type` (Peak, Low shelf, High shelf, High-pass, Low-pass), `_freq`, `_gain`, `_q`, all flat by default (the controller spec, §13); and type `dyn` (since 22 Dec 2026), a compressor, expander or gate: `dyn_on`, `dyn_mode`, `dyn_threshold`, `dyn_ratio`, `dyn_knee`, `dyn_attack`, `dyn_hold`, `dyn_release`, `dyn_range`, `dyn_makeup`, `dyn_key` (the sidechain: Self, an input or a bus, by their hardware numbers; never linked), `dyn_key_hpf`; identity by default (a compressor at 1:1; the controller spec, §14).
- **`inserts`** is the chain in signal order: entries `<type>:<slot>` separated by spaces; `""` = none. Canonical form (echo, get, config, snapshots): every entry with its slot, one space apart.
- **A set replaces the whole chain:**
  - an entry with a slot keeps that insert (it must be this channel's);
  - a bare `<type>` is a new insert, and the mixer picks a free slot;
  - an insert left out is removed and its slot goes free.
- **The echo**, to every controller, is the canonical chain, followed by every parameter of each newly assigned slot. A new slot starts at identity, or at a group's values.
- **A processor's parameters** are `/<name>/set/<type>/<slot>/<module>`, ordinary parameters. A set or get on a slot no channel holds is refused.
- **Refused, nothing changed, error reply:** a malformed entry, an unknown type, a slot out of range, the same slot twice, more than K, a slot that isn't the channel's, **no free slot of a type** (`no free <type> slot`). A slot freed by a set is not reused within the same set.
- **Virtual groups:** a set of `inserts` on a grouped channel gives every member the same types in the same order, each member its own slots.
  - A member position keeps its slot when the request kept the slot at that position and the member has the same type there.
  - Afterwards the members' processors equal the requester's, position by position.
  - A processor parameter set on a grouped channel's slot at position p goes to every member's slot at p with the same type.
  - All members or none (`no free <type> slot (the group needs n, m free)`).
  - Echo: the requested `inserts` first, then the members', then the new slots' parameters, then changed kept ones.
- **Snapshots** carry every chain and the in-use slots' parameters (never a free slot's). A recall restores exactly those slots, and is refused whole if an entry has no slot or a slot is on two channels.
- **Audio (informational):**
  - every channel at every insert point is `delayFrames` samples late, inserted or not;
  - front-of-chain edits are click-free;
  - other edits dip that channel briefly.

## Snapshots

Optional (config `capabilities` contains `"snapshots"`). A snapshot is every parameter of the mixer, stored on the mixer under a name, or held by a controller as a file. TCP only: a `snapshot` message over UDP is ignored.

**Requests** (controller → mixer):

| Request | Effect |
|---|---|
| `/<name>/snapshot/list` | the list of stored snapshots, to the requester |
| `/<name>/snapshot/save <name:string>` | stores the live state under that name; replaces a snapshot of the same name |
| `/<name>/snapshot/load <name:string>` | recalls a stored snapshot |
| `/<name>/snapshot/delete <name:string>` | deletes a stored snapshot |
| `/<name>/snapshot/fetch` | the live state as snapshot JSON, to the requester |
| `/<name>/snapshot/fetch <name:string>` | a stored snapshot's JSON, to the requester |
| `/<name>/snapshot/apply <json:string>` | recalls a snapshot sent by the controller |
| `/<name>/snapshot/store <name:string> <json:string>` | stores a snapshot sent by the controller, under that name, without recalling it; replaces one of the same name |

**Replies and broadcasts** (mixer → controller):

| Message | Sent |
|---|---|
| `/<name>/snapshot/list <json:string>` | to the requester of `list`; **to every TCP controller after an accepted `save`, `store` or `delete`** (the confirmation, as a `set`'s broadcast is) |
| `/<name>/snapshot/data <name:string> <json:string>` | to the requester of `fetch`; `name` is `""` for the live state |
| `/<name>/snapshot/loaded <name:string> <applied:int> <skipped:int>` | to every TCP controller after an accepted `load` or `apply`, after the `set`s it caused |

A refused request gets an *Error reply* with `path` `snapshot/<request>` (`snapshot/load`, …): an unknown snapshot name, a name that breaks the rules, a malformed snapshot, a missing or wrong-kind argument, a limit reached. A refused request changes nothing.

The list is a JSON array, sorted by name: `[{"name": "Song A", "savedAt": "2026-10-08T17:02:11Z"}, ...]`. An entry with `"auto": true` was made by the mixer (below). `applied` and `skipped` travel as OSC `i`; controllers also accept `f`.

**Snapshot JSON** (the same on the mixer and in a controller's file):

```json
{
  "snapshotVersion": 1,
  "name": "Song A",
  "savedAt": "2026-10-08T17:02:11Z",
  "source": { "deviceName": "FOHmixer", "firmware": "0.5.0" },
  "zones": { "inputChannel": { "count": 8, "modules": ["level"] } },
  "values": { "inputChannel/0/level": -6.0, "inputMatrix/5_8/level": -24.0 }
}
```

- `snapshotVersion` (required) is a breaking-change number; a mixer refuses a newer one. Unknown keys are ignored.
- `values` (required) uses the config's `values` keys. A mixer writes **every** parameter (not sparse) and never `system/*`.
- `name`, `savedAt` (UTC, ISO 8601), `source` and `zones` (the topology it was saved from) are informational. On `store`, the name in the request replaces the file's.

**Names:** 1–63 bytes of UTF-8; spaces allowed; no `/`, `\` or control characters; no leading `.`; no leading or trailing space; case-sensitive. A mixer may limit how many snapshots it stores and their size (the reference server: 128, 1 MiB each); past a limit `save`/`store` is refused.

**Recall** (`load`, `apply`):

1. The snapshot is checked first. If it isn't JSON, lacks `values` or a supported `snapshotVersion`, or has a value of the wrong kind, the request is refused and nothing changes.
2. Entries the mixer doesn't have (zone, index or module) are skipped and counted; `system/*` entries are ignored. Numbers are clamped and snapped as for a `set` (*Values*).
3. Parameters the snapshot doesn't mention keep their current value.
4. Just before recalling, the mixer stores the live state as the snapshot **`Before load`** (`"auto": true`), replacing the previous one, so a recall can be undone by loading it. This store is not announced with a `list` broadcast; the next `list` shows it.
5. Every value that changed is broadcast as a `set` to every TCP controller, then `snapshot/loaded`. A controller that ignores `snapshot/loaded` stays in sync through the `set`s. `applied` counts the snapshot's entries the mixer has, `skipped` those it doesn't.
6. The recalled state is kept across a power cycle like any other change.

A recall changes many parameters at once and may be audible (a click), since the mixer doesn't smooth gain changes.

## Timecode

Optional: the mixer decodes LTC from one input and streams the time to controllers. A mixer that has it lists `"timecode"` in `capabilities` and `timecodeSource` in the config's `system` block. The full version, with examples, is FPGAmixer `docs/timecode_controller_spec_2026-11-18.md`.

- **`system/timecodeSource`** (enum): 0 = Off, else an input endpoint (*I/O patch*; a mixer without *Devices*: an I/O port), with `optionLabels`. Default 0. Kept across a power cycle; not part of snapshots. The endpoint needs no patch; a missing one decodes nothing until it returns.
- **Subscribe** (controller → mixer, TCP): `/<name>/timecode/subscribe <port:int>`. The stream goes to the source IP of the TCP connection. Port 0 unsubscribes. The lease is 5 s: controllers re-send every 2 s while connected. Closing the TCP connection ends the subscription. A malformed `subscribe` is refused with an *Error reply*.
- **Stream** (mixer → controller, UDP): `/<name>/timecode <seq:i> <state:i> <hours:i> <minutes:i> <seconds:i> <frames:i> <fps:f> <dropFrame:i>`.
  - `seq`: per subscriber, from 0, +1 per message, wraps from 2³¹−1 to 0.
  - `state`: 0 = no source selected, 1 = no timecode (the last time is held), 2 = running.
  - `fps`: 23.976, 24, 25, 29.97 or 30; 0 if no timecode has been decoded yet. Valid whenever `state` is 2.
  - `dropFrame`: 1 only with `fps` 29.97.
  - Sent once per decoded frame while running, otherwise twice a second.
- The time is the last decoded frame. Any latency offset is the controller's own display preference.

## Ping

Optional: a mixer may not implement it, and controllers then fall back to TCP state and meter sequence gaps.

- Controller → mixer: `/<name>/ping <token:int>`.
- Mixer → that controller: `/<name>/pong <token:int>`, with the same token.

## TCP framing

- **OSC 1.0 stream framing:** each packet is preceded by its size as a 4-byte big-endian integer. Packets may be messages or bundles (`#bundle`); the messages of a bundle are handled in order.
- **Unframed** (older firmware): OSC messages back to back, self-delimiting by parsing, no bundles. A truncated message corrupts the parse of what follows. Controllers keep supporting it for older images.
- A mixer serves one framing per port and advertises it (Bonjour TXT `framing`, below). The reference server has `--tcp-framing len32|none`, default `len32`.

## Discovery

- Bonjour service type `_studiorunner._tcp`, port = the OSC TCP port, instance name = the mixer name.
- TXT: `name` (current mixer name), `v` (protocol/schema version, today `1`), `framing` (`len32` or `none`).
- The mixer updates the advertisement when it is renamed.

## Change log

- **18 Aug 2026:** first version (set/get, zones, matrix and channel examples, `deviceName`).
- **4 Oct 2026:** amendments A–H folded in (from the StudioRunner controller's `OSC_Amendments_Proposed.md`, agreed 4 Oct 2026), with the device rules decided alongside them (controller `DECISIONS.md` D33, D37, D38, D39, D50) and in the firmware session: `mixer` is the factory name; the error `path` has no trailing slash; UDP never replies; a malformed `meter/subscribe` gets an error. The `deviceName` example lost its trailing slash (both forms are accepted). Wording fix: a rename is confirmed under the old *name*, also when the request came through `/mixer/`.
- **8 Oct 2026:** *Snapshots* (the `snapshot` command kind, the snapshot JSON, recall rules) and the config's optional `capabilities`; additive, `schemaVersion` stays 1. Decided in FPGAmixer `docs/phase14_status_2026-10-08.md` (S1–S8).
- **8 Oct 2026 (later):** *Virtual groups* (the `vgroup` module, linking rules, the echo order) and the module metadata key `linked`; additive, `schemaVersion` stays 1. Decided in the same doc (V1–V8). Revised the same day before any controller shipped it: matrix crosspoints never link (V5 changed by the user).
- **8 Oct 2026 (later still):** *Channel names* (the `name` module on channel zones) and the string metadata key `maxLength`; strings with control characters are refused. Additive, `schemaVersion` stays 1.
- **8 Oct 2026 (channel sources):** *I/O patch* (`source` on `inputChannel`, `destination` on `outputChannel`, the move rule and its echo), *Channel counts* (`system/inputCount`, `busCount`, `outputCount`, hidden channels), *Config changed* (the `config` command kind, `/<name>/config/changed`), the enum metadata key `optionLabels`, meter blobs sized by their length. Additive, `schemaVersion` stays 1. Decided in FPGAmixer `docs/phase15_status_2026-10-08.md` (CS1–CS13; no default patch).
- **31 Oct 2026:** *Inserts*:
  - the `inserts` string module on the channel zones;
  - pool zones (`"kind": "pool"`, one per processor type, indexed by slot);
  - the config's top-level `inserts` object and the `"inserts"` capability;
  - group linking by structure;
  - the type `gain` (`gain_level`).

  Additive, `schemaVersion` stays 1. Decided in FPGAmixer `docs/insert_architecture_proposal_2026-10-31.md` (§12: the whole-list set, `gain` exposed, free slots refused, inserts follow groups); the controller's spec is `docs/inserts_controller_spec_2026-10-31.md`.
- **17 Nov 2026:** *Inserts*: the type `eq` (41 modules; the controller spec, §13). Additive, `schemaVersion` stays 1.
- **18 Nov 2026:** *Timecode* (the `timecode` command kind, `system/timecodeSource`, the `"timecode"` capability). Additive, `schemaVersion` stays 1. Decided in FPGAmixer `docs/timecode_proposal_2026-11-18.md`; the controller's spec is `docs/timecode_controller_spec_2026-11-18.md`.
- **21 Dec 2026:** *Devices* (the config's `devices` array, the `"devices"` capability, the `device` command kind: `device/alias`, `device/label`, `device/forget`), *I/O patch* and *Timecode* by endpoint instead of by port (still enum options with labels, so a controller that follows the config needs no change), `config/changed` when the devices change, *Channel colours* (the `color` module). Additive, `schemaVersion` stays 1. Decided in FPGAmixer `docs/discovery_proposal_2026-12-15.md` (§5, §7, §13; colours §13.3a); the controller's spec is `docs/devices_controller_spec_2026-12-21.md`.
- **21 Dec 2026 (AVB devices):** *Devices*: `avb` devices from the mixer's own AVDECC controller; the state `available`; the keys `streams` and `sharesOutputsWith`; the clock modes `own` and `mismatch`; `device/connect` and `device/disconnect`. *I/O patch*: endpoints that are one output (AVB listeners of the mixer's one talker stream) count as one for the move rule. The reference server's "Network (AVB)" device is gone: its ports belong to whichever AVB devices are connected. Additive, `schemaVersion` stays 1. Decided in FPGAmixer `docs/discovery_proposal_2026-12-15.md` §14 (DQ1, DQ2).
- **22 Dec 2026:** *Inserts*: the type `dyn` (12 modules, a sidechain key; the controller spec, §14). *Metering*: the zone `dyn`, mask bit 3, a gain reduction per slot. Additive, `schemaVersion` stays 1. Decided in FPGAmixer `docs/dynamics_proposal_2026-11-22.md` (Q-C2, Q-C3, §11.6).
