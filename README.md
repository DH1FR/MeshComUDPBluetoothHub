# MeshCom UDP Bluetooth Hub

[Deutsche Version → README.de.md](README.de.md)

A small gateway that connects to a [MeshCom](https://github.com/icssw-org/MeshCom-Firmware)
node over **Bluetooth LE** (like the phone app does) and presents itself to
[MeshcomWebDesk](https://github.com/DH1FR/MeshcomWebDesk) as a node with the **ext-UDP interface** and the
**NET console**.

## Why this exists

I own a **Heltec T114** (nRF52840). It has no WiFi and no Ethernet, so the firmware's ext-UDP
interface (UDP 1799) and NET console (TCP 2323) are not available on it. WebDesk talks only
these two network interfaces, so it could not reach the node. The T114 does have Bluetooth,
and the phone app already shows that the node can deliver everything over BLE. This hub bridges
the gap:

```
 MeshcomWebDesk ──UDP/JSON──►  Hub (PC / Raspberry Pi)  ──BLE──►  Node (e.g. Heltec T114)
   (ext-UDP, NET console)  ◄──                            ◄──
```

It is just as useful with **any other MeshCom node that has Bluetooth** (Heltec V3/V4, T-Beam,
RAK4631, ...) if you cannot or do not want to use WiFi: on the road, in a hotel, portable, or
because the node must not join your network. Notes:

- **Tested only with the Heltec T114** (firmware 4.40a). Other nodes use the same BLE protocol,
  so they should work, but that is an assumption.
- Sensor telemetry of nodes that have sensors is forwarded to WebDesk, but not yet verified with real sensors.
- A node serves **one BLE client at a time**: while the hub is connected, the phone app cannot use the node.
- The hub is **not an internet gateway**. Messages still go over LoRa to a gateway in range.

> Unofficial community project. Not affiliated with or endorsed by the MeshCom project or the
> WebDesk author. Built against MeshCom firmware **4.40a**.

![Hub window](docs/screenshot.png)

*The hub window: node, UDP port and WebDesk address on top, log in the middle, command line and buttons below it, status bar with battery, GPS, sensor values, the switches and the BLE signal strength at the bottom (own position and message texts of other stations blacked out).*

## Features

- Messages in both directions, including the node's echo and delivery acknowledgements
  (the ticks in WebDesk)
- Positions (`pos`) and sensor telemetry (`tele`) of heard stations
- WebDesk **NET console** emulation (HMAC-SHA256 challenge/response, same as the firmware)
  - `--help` answered by the hub with a short command list and a hint (the node sends its help on USB only)
  - `--mheard` / `--mh` answered from the node's BLE MH frames, in the firmware's `[MH] key=value` format
  - `--info` and `--pos` answered from the node's BLE status frames (the firmware prints them on USB only)
  - `--info` starts with the lines WebDesk's connection check reads, in the firmware's own format: `Call: <CALL-SSID>` and
    `...EXTUDP on ...EXT IP <WebDesk address> ...NOPMOTHER off` (the hub is the ext-UDP counterpart, so ext UDP is always on).
    It continues with the values the node reported over BLE, in the firmware's wording so WebDesk can read them: `NAME:`, `FREQ … MHz`,
    `TXPWR … dBm`, `UTC-OFF`, `...MESH`, `...Gateway`, `MAXV … V`, `[MAXHOP];text;N`, `...VIA`, `ATXT:` and `...NETConsole on (port …)`.
    A value the node did not report is left out. KISS and the node's web server are not known to the hub and are not printed.
    Two hub-specific lines report the UDP ports WebDesk has to match: `...EXT PORT <port the hub sends to>` (WebDesk's Listen Port) and
    `...UDP PORT <port the hub listens on>` (WebDesk's Device Port).
    Restart the hub after updating it.
  - other `--commands` are sent to the node over BLE (see limitations)
- Optional monitor window (`--gui`): pick the node from a list of nearby nodes, live view of
  messages, positions, acks and MHeard, command line, switch buttons for *GPS*, *Track* and *Display* (plus *Wake* and *Beep*, shown only when the firmware reports them; *Beep* is T114 only) that show the node's state (green = on, grey = off,
  ? = unknown) and toggle it on click, plus *Send position*, *Send telemetry*, *Info* and *Reboot* (asks first)
- The window fits small screens (default 1000x620, minimum 720x380): controls sit in rows and the status text wraps. Signal strength of the node's Bluetooth link (BLE bars) is shown in the status bar (Windows only receives the value while scanning, so it is taken when the connection is made and is not live: the bars turn grey once the value gets old); picking another node while connected switches over by itself.
- The command line of the main window has the same history: ↑/↓ walks through the last 50 commands (what you were typing comes back after the newest one), Esc clears the line.
- **About window** (`About...` button): version, link to the latest release, GitHub and a PayPal coffee button.
- **Update check:** the hub asks GitHub every 6 hours for a newer release (only the hub's version is sent, no personal data). If there is one, a green **Update x.y.z** button appears; a click downloads the release, replaces the program files (your `hub_config.json` is kept), installs changed requirements and restarts the hub. A git checkout is never touched (use `git pull`). *About...* has a **Check for updates** button for a manual check. A hub that comes from the **dev** branch (git checkout on `dev`, installed with `install.ps1 -Branch dev`, or `"update_channel": "dev"` in `hub_config.json`) is offered the newest dev commit instead of releases. Turn the automatic check off with `"check_updates": false` in `hub_config.json`.
- Settings dialog (`Settings...` button): edit callsign, name, APRS comment/symbol, groups, position, TX power, UTC offset, max hop, gateway/mesh/via and the GPS/Track/Display/Message-wake/Beeper switches plus the hub's own ports, load them from the node, apply only what changed, and import/export everything as XML (`meshcom-node-config`). Console password is never exported.
- **USB serial console** (`USB console...` button, needs `pyserial`): a terminal window for the node's USB serial port (COM / `ttyACM`), independent of the BLE link.
  Type a command, see everything the node prints on USB (`--help`, `--info`, debug output, ...). Port and baud rate are picked in the window (Bluetooth serial ports are hidden),
  colour-coded output (errors red, warnings amber, RX green, TX blue, positions pink, ...; switch off with *Colour*), command history (↑/↓, also saved across restarts), filter, pause, clear, save log, automatic reconnect after a node reboot or re-plugging the cable. The firmware echoes what you type, so there is no local echo.
  `--` is added to commands automatically (switch it off to send raw lines such as `::text` or `{...}`). Passwords typed here show up in the echo.
  Only one program can hold the port: close other terminals and flashers first (and never open it at 1200 baud, that reboots an nRF52 into its bootloader).
- Status bar: battery symbol with level, GPS state, own position and sensor values, the node's switches, BLE signal strength (bars) and satellites (bar graph)
- The node's own position and, if it has sensors, its own telemetry are passed to WebDesk (`src_type: "node"`)
- Both UDP ports are visible and editable in the window without a restart: **UDP port** (where the hub listens,
  WebDesk's "Device Port") and **WebDesk** (IP:port where the hub sends, WebDesk's "Listen Port")
- Remembers the node, PIN and WebDesk's address between runs
- Runs on **Windows** (WinRT) and **Linux / Raspberry Pi** (BlueZ) via [bleak](https://github.com/hbldh/bleak)

## Requirements

- Python 3.10+
- `pip install -r requirements.txt` (`bleak`, and `pyserial` for the optional USB console window)
- A Bluetooth LE adapter. On Linux/Raspberry Pi BlueZ must be running; for the monitor window
  `sudo apt install python3-tk`
- A MeshCom node with BLE, firmware 4.40a (other 4.x versions are untested)

## Install on Windows (PowerShell)

One line, downloads the hub from GitHub and installs it. If Python 3.10+ is missing it is installed first
(winget, or the installer from python.org). Running it again updates; your `hub_config.json` is kept.

```
irm https://raw.githubusercontent.com/DH1FR/MeshComUDPBluetoothHub/main/install.ps1 | iex
```

It installs to `%LOCALAPPDATA%\MeshComHub` (own virtual environment) and adds a Start menu entry and a desktop shortcut
"MeshCom BLE UDP Hub". Options (download `install.ps1` and run it): `-InstallDir`, `-NoDesktopShortcut`,
`-Start`, `-Branch dev` (install the dev branch, which then also gets dev updates), `-Uninstall`.

**Alternative without the one-liner** (e.g. if `raw.githubusercontent.com` is blocked): download the
[zip of the repository](https://github.com/DH1FR/MeshComUDPBluetoothHub/archive/refs/heads/main.zip),
unpack it, then in PowerShell inside the unpacked folder:

```
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

## Quick start

```
pip install -r requirements.txt
python hub.py --gui
```

Pick your node in the window (names look like `MC-xxxx-CALL`), enter the BLE PIN and press
**Connect**. **Disconnect the phone app first** – the node accepts only one BLE client.

Without the window:

```
python hub.py --name MC-a4c5 --pin 123456
```

(`--name` is a part of the BLE name, `--address` takes the BLE address; both skip the picker.)

### WebDesk settings

Run WebDesk on the same PC (or point it to the hub's IP):

| WebDesk setting | Value |
|---|---|
| Device IP | `127.0.0.1` (or the hub's IP) |
| Device Port | `1798` (hub UDP port) |
| Listen IP / Listen Port | `127.0.0.1` / `1799` |
| Callsign | **the node's callsign** (e.g. `DH1FR-4`) |
| KISS/TCP | off |
| NET Console | enabled, Device IP as above, port `2323` |

Notes:

- WebDesk binds UDP 1799 itself, so the hub uses **1798** by default when both run on one PC.
- The callsign in WebDesk **must match the node**. Otherwise WebDesk does not recognise the
  node's echo of your own messages and shows a warning triangle.
- The hub learns WebDesk's address from its packets and stores it; it is shown in the **WebDesk** field of the
  window and can be edited there. Until the first packet it sends to `127.0.0.1:1799` (`--peer` changes that).

## Options

| Option | Meaning |
|---|---|
| `--gui` | monitor window with node selection |
| `--name TEXT` / `--address ADDR` | node by (part of) BLE name / by address |
| `--pin N` | BLE PIN of the node (app-layer hello) |
| `--udp-port N` | hub UDP port (default 1799; use 1798 next to WebDesk on the same PC) |
| `--peer IP:PORT` | where WebDesk listens until it registers |
| `--console-port N` | NET console TCP port (default 2323, `0` = off) |
| `--console-host IP` | bind address (default `127.0.0.1`) |
| `--console-password PW` | NET console password (HMAC); empty = open, local only |

Settings chosen in the window are saved in `hub_config.json` (see `hub_config.example.json`).
That file contains the PIN in plain text and is git-ignored.

## Limitations

- **Console output:** the firmware sends only some command replies over BLE. `--help`, `--info`
  and most text output go to the USB serial port only, so they do not appear in the NET console
  (the **USB console** window shows them if the node is plugged in).
  The hub answers `--help` itself with a short list and this hint.
  `--mheard` is answered by the hub from the MH frames; it has **no positions** (`lat/lon/alt = NA`).
- RSSI/SNR of messages and positions come from the last MHeard entry of that station (0 if unknown);
  BLE frames do not carry them.
- The satellite bars show only the number of satellites and the fix; the node does not send per-satellite
  data (sky plot) over Bluetooth.
- Telemetry from WebDesk to the node is not possible: the firmware accepts those values only on its own
  ext-UDP interface, and Bluetooth has no command to set them.
- The node's own telemetry is implemented, but its forwarding to WebDesk is not yet verified with real sensors.
- One BLE client at a time (phone app **or** hub).
- Tested with a Heltec T114, firmware 4.40a, Windows 11. Not yet tested on a Raspberry Pi.

## Security

- The NET console listens on `127.0.0.1` only unless you set `--console-host`; a non-local bind
  is **refused without `--console-password`**, because the console can run any command on the node
  (including reboot).
- The UDP port listens on all interfaces; use a firewall if the PC is on an untrusted network.
- ext-UDP itself has no authentication in the firmware either.

## How it works (short)

- BLE: Nordic UART service. The hub sends the app-layer hello (`0x10`, SHA-256 of the 6-digit PIN)
  and the time (`0x20`); the node answers with its configuration, the MH list and later live frames.
- Node → hub: `0x40` frames carry APRS-style messages (`0x3A`), positions (`0x21`) and acks (`0x41`);
  `0x44` frames carry JSON (config, MH).
- Hub → WebDesk: the same JSON the firmware sends on its ext-UDP port (`msg`, `pos`, `tele`, `ack`).
- WebDesk → node: `msg` becomes a BLE text frame (`0xA0`); text starting with `--` runs as a console command.

## License

© 2026 Ralf Altenbrand (DH1FR) · All rights reserved. Free for **licensed radio amateurs** for
**private, non-commercial use**; commercial use needs written permission. Same terms as
MeshcomWebDesk. Provided without warranty, **use at your own risk**. See [LICENSE](LICENSE).

## Credits

[MeshCom firmware](https://github.com/icssw-org/MeshCom-Firmware) (protocol reference) and
[MeshcomWebDesk](https://github.com/DH1FR/MeshcomWebDesk) (the client this hub was built for).
Protocols, data tables and dependencies are listed in [NOTICE.md](NOTICE.md), including the MIT license
text of the MeshCom firmware.
