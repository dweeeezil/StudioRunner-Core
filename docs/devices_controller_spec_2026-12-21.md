# Devices and channel colours: the controller's spec (2026-12-21)

**Who this is for:** whoever builds device discovery and channel colours into a controller (StudioRunner, D6). It describes everything a controller sends and receives about devices, endpoints and colours, and what the mixer guarantees. The normative summary is in `FPGA Mixer OSC Standard.md` (*Devices*, *I/O patch*, *Channel colours*, *Config changed*); this document is the full version, with examples and a checklist.

**Background, not needed to implement:** `discovery_proposal_2026-12-15.md` (§5 routing by device, §7 the API, §13 the D1 plan, §13.3a colours, §14 the D2 plan: AVB devices). In short: the board finds every sound device by itself (any class-compliant USB audio device, the computer, every AVB device on the network), gives it ports, and the controller routes **by device**, never by port.

**Firmware state:** the reference server implements this contract: D1 (USB devices, colours) on the board since image `d1-devices-20261221`; D2 (AVB devices, §5a) in the server and the simulator (§9), not on the board yet.

---

## 1. Discovery

A mixer with devices lists `"devices"` in the config's `capabilities` and adds a top-level `devices` array to the config reply. Both are additive; `schemaVersion` stays 1.

**Show the device UI only if `capabilities` has `"devices"`.** Without it, the patch pickers work exactly as today: their options and labels come from the config.

Nothing else is new for the patch itself: `source`, `destination` and `system/timecodeSource` are still enums whose `options` and `optionLabels` the config lists. What changed is what the numbers mean (endpoints, §2), and that the list can change while you're connected (§6). A controller that already takes the options from the config, and re-reads it on `config/changed`, keeps working with flat lists.

## 2. Endpoints

An **endpoint** is one channel of one device in one direction: "Scarlett 18i20 · Analogue 3" (an input), "Computer (USB) · 1" (an output). A channel's `source` and an output's `destination` hold an endpoint number.

- **Never assume a numbering.** Numbers are given in the order the mixer first sees each device, inputs and outputs in one series. They don't say anything about the device.
- **Stable:** an endpoint keeps its number across power cycles, unplugging and replugging, and other devices coming and going. Only *forget* (§5) ends it.
- **The option labels are "Device · channel"** (a middle dot, U+00B7, with a space either side), using the device's alias and the channel's label when the user set them. Use them as they are in a flat list. For the grouped picker (§3), take the device and channel from the `devices` block instead of splitting the label.

## 3. The `devices` block and the grouped picker

```json
"devices": [
  { "id": "computer", "kind": "usbDevice", "name": "Computer (USB)", "alias": "", "state": "connected",
    "supported": true, "clock": { "mode": "board" }, "room": "ok",
    "inputs":  [ { "endpoint": 1, "label": "1", "ownLabel": "1", "active": true }, ... ],
    "outputs": [ { "endpoint": 9, "label": "1", "ownLabel": "1", "active": true }, ... ] },
  { "id": "avb:001b92fffe0a1c3d", "kind": "avb", "name": "StudioRunner AVB", "alias": "MacBook Pro",
    "state": "connected", "clock": { "mode": "board" }, "streams": [ ... ], ... },
  { "id": "usb:1235:8215:P9X4A1B2", "kind": "usbHost", "name": "Scarlett 18i20 USB", "alias": "Drum rack",
    "state": "connected", "supported": true, "clock": { "mode": "resampled" }, "room": "short",
    "inputs":  [ { "endpoint": 33, "label": "Kick", "ownLabel": "Analogue 1", "active": true }, ...,
                 { "endpoint": 37, "label": "Analogue 5", "ownLabel": "Analogue 5", "active": false }, ... ],
    "outputs": [ ... ] },
  { "id": "usb:1a2b:0002:port-1-1.1", "kind": "usbHost", "name": "Studio Mic", "alias": "", "state": "missing",
    "supported": true, "inputs": [ { "endpoint": 61, "label": "1", "ownLabel": "1", "active": false } ], "outputs": [] }
]
```

The keys are in the OSC Standard's *Devices* table. What a controller does with them:

**The source and destination pickers, grouped by device:**

- One group per device in `devices`, in that order. The heading is the alias if there is one, else the name. An input picker shows the device's `inputs`, an output picker its `outputs`. Skip devices with none in that direction, and devices with `supported: false`.
- Each row shows the endpoint's `label`. Its value is `endpoint`. **None** (0) stays first, above the groups.
- **Inactive endpoints** (`active: false`) stay pickable, shown dimmed, with the reason on the group: "disconnected" (`state: missing`), "no room" (`room: none`), "some channels have no room" (`room: short`, on the inactive rows), or for an AVB device "not connected" (`state: available`; picking one connects it, §5a). Picking one is allowed. The channel stays silent until the endpoint is active; the routing then works with no change.
- A channel whose current source is inactive should say so on its strip, for example a dimmed source name with "disconnected".
- **Outputs are unique** (unchanged): picking an output another output channel holds moves it. The echo for the other channel comes after yours (*I/O patch*). With AVB, two devices' endpoints can be one output (§5a, shared outputs): the move happens the same way, so just follow the echoes.
- The timecode source picker is the input picker with "Off" in place of None.

**A Devices panel** (settings or a sheet) lists the devices:

- Each device: its alias or name, its kind ("USB device", "Computer", "Network"), and its state: connected, available (AVB: on the network, not connected), disconnected (`missing`), or "not supported" with `reason`. The clock (`resampled`: its own clock, converted; `board`: the mixer's; AVB `own` and `mismatch`, §5a), and the device's own `rate` if it has one.
- `room`: "no room" means another device of the same kind has the ports (today the board has 4 USB-host ports; one USB device at a time fits). `short` means only the first channels have ports.
- Rename a device: `device/alias` (§5). Rename a channel: `device/label` from the device's channel list. Show `ownLabel` as the placeholder, so clearing restores it.
- Forget a device: only on a disconnected one (§5).

## 4. Channel colours

Each input, bus and output channel has a module `color`, an enum (the config's `modules.color`):

| Value | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 |
|---|---|---|---|---|---|---|---|---|---|---|
| Label | None | Red | Orange | Yellow | Green | Cyan | Blue | Purple | Pink | White |

```
/<name>/set/inputChannel/3/color    6.0      input 4: Blue
/<name>/set/inputChannel/3/color    0.0      input 4: no colour
```

- An ordinary parameter, like `name`: set, echo to every controller, get, kept across a power cycle, carried by snapshots. **Never linked:** each channel of a virtual group keeps its own colour.
- The mixer stores the colour's name, not RGB. **Draw each in your own shade** (one for light mode, one for dark; a control surface later maps them to its LEDs). Take the names from `optionLabels`. A value you don't know (a newer firmware's colour) shows as None. Colours are only added at the end, never renumbered.
- None means your normal look, not "white" or "grey".
- **Where to show it:** the channel strip (a band or the fader cap), the channel's row in a source, destination or bus picker, and the matrix's row and column headers. A colour picker on the strip's menu, next to rename.
- Absent from the zone's `modules` (older firmware): show no colour UI.

## 5. The device commands

Controller → mixer over TCP. Each accepted one is echoed to **every** controller exactly as stored, then `config/changed`:

```
/<name>/device/alias   "usb:1235:8215:P9X4A1B2" "Drum rack"     → echo, then config/changed
/<name>/device/alias   "usb:1235:8215:P9X4A1B2" ""              clear: back to the device's name
/<name>/device/label   33 "Kick"                                → echo /<name>/device/label 33 "Kick"
/<name>/device/label   33 ""                                    back to the device's label ("Analogue 1")
/<name>/device/forget  "usb:1a2b:0002:port-1-1.1"
```

- The endpoint number may be an OSC int or float. The echo carries an int.
- **Text:** at most 32 UTF-8 bytes (the `name` module's `maxLength`), no control characters. Limit the text field the same way.
- **Refused with an Error reply** (`/<name>/error "device/alias" "<reason>"`, and so on): an unknown device or endpoint, text too long, wrong arguments, forget of a device that is present. Nothing changes and nothing is echoed. Show the reason.
- **Forget** (only `state: missing`): the device and its endpoints go for good. The echo order is:
  1. `/<name>/device/forget "<id>"`;
  2. a `set` to 0 for every channel that used one of its endpoints, and for the timecode source if it did;
  3. `config/changed`.

  If the device is plugged in again, it is a new device with new endpoint numbers. Ask before forgetting: "Forget Studio Mic? Channels using it will be unpatched."
- Aliases and labels are kept across power cycles. Snapshots don't carry them: they belong to the devices, not to a mix.

## 5a. AVB devices (D2)

The board is its own AVDECC controller: every AVB device on the network is listed (`kind: "avb"`), with what it calls itself (`name`; macOS's side of its pairing with the board calls itself "StudioRunner AVB", so suggest an alias such as "MacBook Pro"). The board has **one AVB input stream and one AVB output stream** (8 channels each) until D5, and that shapes the UI:

- **States:** `connected` (one of its streams is connected to the board), `available` (on the network, not connected), `missing`.
- **The same device when it comes back.** macOS gives itself a new AVDECC entity id and model id each time the board is enabled on the Mac. The board recognises a returning AVB device by its MAC address, so it keeps its `id`, endpoints, alias and routing. Nothing for the app to do. AVB is wired-only, and wired adapters keep their MAC (the private, random addresses are Wi-Fi's). But a Mac on a **different adapter** is a new device, to be routed again.
- **`streams`**, one row each in the Devices panel: `direction` `input` (it sends to the mixer: its channels are the device's `inputs`) or `output` (the mixer sends to it), `index`, `name`, `connected` (`"board"`, `"other"`: another device has it, `null`) and `reason` (why it can't be connected; show it, and no connect button): `"format"`, or `"own controller"`. The second means the device refused the mixer's connect: connect it from its own controller instead. For a Mac, that's Audio MIDI Setup's Network Device Browser. So before `device/disconnect` of a Mac's stream, warn: "the mixer can't connect it again; reconnect it on the Mac".
- **Routing connects.** Pick an endpoint of an `available` device and the board connects its stream within a second or two, then `config/changed`: the endpoint becomes active. You don't need `device/connect` for that.
  - **One device heard at a time.** Picking an input of a second talker moves the board's input to it **only if no channel of the current one is routed**. Otherwise the new one stays "no room" (`room: "none"`) until the user unroutes the first or takes it (below).
  - **A listener connected to another device is "busy"** (`connected: "other"`): routing to it doesn't take it. Offer "Take" (below).
- **`device/connect` / `device/disconnect`** for the Devices panel's buttons:

  ```
  /<name>/device/connect    "avb:02000000000000a1" "input" 0          connect its stream 0 to the mixer
  /<name>/device/connect    "avb:02000000000000a1" "output" 0 "take"  take it from another device
  /<name>/device/disconnect "avb:02000000000000a1" "output" 0
  ```

  Echoed as sent to every controller; the `config/changed` follows when it's done. Refused with the reason (show it): not an AVB device or not there, no such stream, connected already, its `reason`, the mixer's input in use by a routed device ("take it with \"take\""), busy, or (disconnect) not connected. Ask before "Take": "Stop hearing MacBook Pro?" / "Take Speaker from its other source?"
- **A disconnect sticks.** The channels stay routed and go silent (the endpoints inactive, the device `available`), and the board doesn't connect the stream again by itself until the user connects it, or unroutes its channels and routes them again. Show those channels as "not connected", with the Connect button nearby.
- **Shared outputs:** every AVB listener the board feeds hears the **same 8 outputs**: channel 3 of each is the board's AVB output 3. `sharesOutputsWith` lists the others. Show it on the device ("Shares outputs with Speaker"), and in the output picker mark rows that are shared. Routing "Speaker · In 3" moves the output channel that had "MacBook Pro · In 3" (one output), as the echoes show. If a second listener connects later and two output channels then share an output, the lower one plays; the other stays routed and silent.
- **Clock:** `board` (follows the board), `own` (its own clock; the board doesn't hear it), `mismatch` (the board hears it but it doesn't follow: warn, "clock mismatch: expect clicks"). The board sets a device to follow it where the device can.

## 6. When devices come and go

Plugging in, unplugging, or a device getting or losing ports changes the config: the `devices` block, and the patch's `options` and `optionLabels`. The mixer then sends `config/changed`, with no `set` before it. **Do what you already do for `config/changed`:** send `get/system/config`, discard `set`s until the reply, apply the reply (*Connect ordering*).

- An unplugged device's endpoints stay in the options, so a channel's value never becomes invalid because of a cable. Only *forget* removes options.
- Several changes in a row (unplugging a device, then the next one taking its ports) may arrive as several `config/changed`s. Each re-read gives a complete picture.
- Hotplug is rare. A full re-read is fine.
- The patch values themselves don't change on hotplug. A channel keeps its source while the device is away.

## 7. Snapshots

Snapshots store endpoint numbers. A recall puts "18i20 · Analogue 3" back on its channel whatever port the 18i20 has that day. An endpoint the mixer no longer knows (a forgotten device, or a snapshot from another mixer) is recalled as None, not refused. Colours are recalled like names.

## 8. What it doesn't do (yet)

- AVB: more than one stream each way (D5). Then each listener gets its own outputs and sharing goes, with no change to this API.
- A device's own settings (gain, phantom power, internal routing): never. Those belong on the device or its maker's app (decision U10).
- Today's ports: one USB device at a time gets the 4 USB-host ports, the computer 8 each way, the AVB devices 8 each way (one heard, every fed one sharing the outputs). D3 (the new link and a 192-port pool) lifts that. The config tells you, so nothing in the controller should depend on these numbers.

## 9. Testing without the board

The simulator (`tools/osc_mixer_server.py` without `--hw`) has made-up devices that behave as the board's do. Today's pool is used, so a second USB device gets "no room":

```
python3 osc_mixer_server.py --tcp-port 8000 --udp-port 8001 --sim-devices sim:mac,sim:interface
```

| Id | What | Endpoints |
|---|---|---|
| (always) `computer` | Computer (USB) 8 × 8 | |
| `sim:mac` | Sim Computer (AVB), 8 × 8, connected both ways as macOS connects the Mac (plugged in by default) | Out 1–8, In 1–8 |
| `sim:avb-interface` | Sim AVB Interface, 8 × 8, follows the board's clock | Mic 1–8, Monitor 1–8 |
| `sim:avb-stagebox` | Sim AVB Stage Box, 8 in, can't follow: `mismatch` when heard | Stage 1–8 |
| `sim:avb-speaker` | Sim AVB Speaker, 8 out | Left, Right, In 3–8 |
| `sim:avb-busy` | Sim AVB Speaker (in use), 8 out, fed by another device | "busy" |
| `sim:avb-24bit` | Sim AVB 24-bit Device, 8 × 8, another format | `reason: "format"` |
| `sim:interface` | Sim USB Interface, 4 in × 4 out (plugged in by default) | |
| `sim:big` | Sim 20-channel Interface, 20 × 20 | "short" (4) or "no room" |
| `sim:mic` | Sim USB Mic, 1 in | |
| `sim:unsupported` | Sim MIDI Keyboard | not supported, "no audio streams" |

Plug and unplug them while the app is connected. These commands are the simulator's only, not part of the standard:

```
/<name>/sim/plug    "sim:big"
/<name>/sim/unplug  "sim:interface"
```

`--sim-devices ''` starts with none plugged in. A state file keeps what the simulated mixer has seen, as the board does. Delete it to start fresh.

Scenarios worth trying:

1. Patch an input to Sim USB Interface · Input 1, unplug it: the channel shows "disconnected"; plug it in again: it plays, same value.
2. With the interface plugged in, plug `sim:big`: its group shows "no room". Unplug the interface: `sim:big` becomes "short", Analogue 1–4 active.
3. Forget a disconnected device: the channels using it go to None, and the device leaves the panel.
4. Rename a device and a channel; the picker and the strips follow, on a second controller too.
5. Colour a grouped channel: only that channel changes; save and recall a snapshot.
6. Plug `sim:avb-interface`: available. Route Mic 1 to a channel: it connects, Sim Computer (AVB)'s inputs go inactive (none routed), and its Monitor outputs are fed too (it follows the board's clock).
7. Route a Sim Computer (AVB) input first, then Mic 1: "no room". Connect it from the Devices panel: refused ("in use"); "Take" works.
8. Plug `sim:avb-speaker`, connect its output stream: both it and Sim Computer (AVB) show "shares outputs". Route output 1 to "In 1" of one and output 2 to "Left" of the other: output 1 goes to None.
9. `sim:avb-busy`: routing doesn't connect it; "Take" does. `sim:avb-24bit`: "format", no connect button. `sim:avb-stagebox` heard: "clock mismatch".

## 10. Checklist

- [ ] Device UI only with the `"devices"` capability; colour UI only with the `color` module.
- [ ] Pickers grouped by device from the `devices` block, in order, None first; rows by `label`, value `endpoint`.
- [ ] Inactive endpoints dimmed but pickable; the reason shown (disconnected, no room, short).
- [ ] A strip whose source is inactive says so.
- [ ] Devices panel: name/alias, kind, state, clock, room, unsupported with reason.
- [ ] `device/alias` and `device/label`: 32-byte limit, `ownLabel` as placeholder, "" clears.
- [ ] `device/forget` only on missing devices, with a confirmation; handles the zeroing `set`s.
- [ ] Error replies for device commands shown.
- [ ] `config/changed` with no preceding `set` handled (hotplug).
- [ ] Colours: own shades for light and dark, unknown value = None, never linked, on strips, pickers and the matrix.
- [ ] AVB (§5a): `available` state, stream rows with connect / disconnect / take, the reasons, "busy", "no room" while another routed talker is heard, shared outputs marked, `mismatch` warned.
- [ ] Tested against the simulator's scenarios (§9).
