#!/usr/bin/env python3
"""MeshCom BLE <-> ext-UDP hub.

Connects to a MeshCom 4.x node (e.g. Heltec T114, nRF52) over BLE like the
phone app does and emulates the node's ext-UDP interface (port 1799, JSON)
so that MeshcomWebDesk can talk to it. Also emulates the NET console (TCP 2323).

Runs on Windows (WinRT) and Raspberry Pi / Linux (BlueZ) via `bleak`.

Protocol facts (from MeshCom-Firmware src/phone_commands.cpp, nrf52_ble.cpp):
  phone -> node frames: [len][type][payload...]   (len = whole frame length)
    0x10 hello : [36][0x10][0x20][0x30][sha256("%06d" % pin)]  (32 bytes)
    0x20 time  : [6][0x20][uint32 LE unix UTC]
    0xA0 text  : [2+n][0xA0][text]   ("--cmd" = command, else sent as ":"+text)
  node -> phone notifications: one frame per notification
    0x40 + APRS payload (0x3A msg / 0x21 pos ...), 0x44 + JSON, 0x91 MH list
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import struct
import queue
import re
import sys
import threading
import time

from bleak import BleakClient, BleakScanner

__version__ = "1.0.4"
BUILD_DATE = "2026-12-27"
GITHUB_URL = "https://github.com/DH1FR/MeshComUDPBluetoothHub"
RELEASES_URL = GITHUB_URL + "/releases/latest"
WEBDESK_URL = "https://github.com/DH1FR/MeshcomWebDesk"
MESHCOM_URL = "https://icssw.org/meshcom/"
PAYPAL_URL = "https://paypal.me/DH1FR"
RELEASE_API = "https://api.github.com/repos/DH1FR/MeshComUDPBluetoothHub/releases/latest"
UPDATE_CHECK_EVERY = 6 * 3600       # seconds between automatic update checks

# Nordic UART Service (Bluefruit BLEUart)
NUS_RX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # phone -> node (write)
NUS_TX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # node -> phone (notify)


ui_queue = None  # set when --gui is used


def emit(kind: str, text: str):
    """Log to console and (optionally) to the GUI window."""
    print(f"[{kind}] {text}", flush=True)
    if ui_queue is not None:
        ui_queue.put((kind, time.strftime("%H:%M:%S"), text))


def hello_frame(pin: int) -> bytes:
    h = hashlib.sha256(("%06d" % pin).encode()).digest()
    body = bytes([0x10, 0x20, 0x30]) + h
    return bytes([len(body) + 1]) + body


def time_frame() -> bytes:
    return bytes([6, 0x20]) + struct.pack("<I", int(time.time()))


def text_frame(text: str) -> bytes:
    data = text.encode("utf-8")
    return bytes([len(data) + 2, 0xA0]) + data


def log_frame(data: bytes):
    kind = {0x40: "APRS", 0x44: "JSON", 0x91: "MH"}.get(data[0], "?") if data else "-"
    printable = data[1:].decode("utf-8", "replace") if data and data[0] == 0x44 else ""
    emit("RAW", f"{kind:4} len={len(data):3} {data.hex(' ')}  {printable}")


LOCAL_COMMANDS = ("--mheard", "--mh", "--help", "--h", "--?", "--info", "--pos")

HELP_LINES = [
    # WebDesk's help popup shows only lines that start with "--", are empty or contain
    # "commands" - keep every line in that shape.
    "-- MeshCom BLE hub: the node does not send its --help over Bluetooth (USB serial only).",
    "-- Available commands handled by the hub itself:",
    "--help           this text",
    "--mheard, --mh   heard list from the node's BLE MH frames (no lat/lon/alt)",
    "--info           node info (callsign, ext UDP, LoRa, name, ...) in the firmware's wording, from the BLE status frames",
    "--pos            GPS fix, satellites, position, beacon timing",
    "-- Every other --command is sent to the node over BLE, e.g.:",
    "--gps on|off     GPS on / off",
    "--sendpos        send position now",
    "--display on|off node display on / off",
    "--msgwake on|off a received message turns on a switched-off display (newer firmware); off: stays dark, messages are stored",
    "--beep on|off    node beeper on / off (T114, newer firmware); --beeptest <Hz> [ms] plays a test tone",
    "--track on|off   TRACK mode (SmartBeaconing, position to MeshCom every 5 min)",
    "--reboot         restart the node (Bluetooth drops, the hub reconnects)",
    "--btcode NNNNNN  set BLE PIN (0 = off)",
    "-- Debug commands (sent to the node; its debug output goes to USB serial, only the echo comes back here):",
    "--loradebug on|off  LoRa RX frame debug",
    "--debug on|off      general debug output",
    "--bledebug on|off   BLE debug",
    "--all / --msg       display mode: all frames / messages only",
    "-- More commands of newer firmware (also sent to the node):",
    "--board led off|on|steady  board LED: off, flash or steady",
    "--gpio list         free GPIOs and levels (ESP32; --gpiocontrol on/off = master switch)",
    "--aprswx on|off     APRS-IS weather, needs WiFi (--aprswxint, --aprswxcall, --sendaprswx)",
    "-- The node answers only commands it replies to over BLE; others run silently,",
    "-- output like --info is visible on USB only.",
    "-- Full list of commands: https://github.com/icssw-org/MeshCom-Firmware",
]


def make_udp_socket(port: int):
    """Non-blocking UDP socket on all interfaces.

    Windows reports ICMP "port unreachable" (e.g. WebDesk not running yet) as WSAECONNRESET on the
    receive side, and asyncio's proactor loop then stops receiving for good. Switch that off with
    WSAIoctl(SIO_UDP_CONNRESET) - Python's socket module has no constant or ioctl for it.
    """
    import socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if sys.platform == "win32":
        try:
            import ctypes
            SIO_UDP_CONNRESET = 0x9800000C
            flag = ctypes.c_ulong(0)
            ret = ctypes.c_ulong(0)
            r = ctypes.windll.ws2_32.WSAIoctl(
                ctypes.c_size_t(sock.fileno()), SIO_UDP_CONNRESET,
                ctypes.byref(flag), ctypes.sizeof(flag), None, 0, ctypes.byref(ret), None, None)
            if r != 0:
                emit("SYS", f"could not disable UDP connreset (WSAIoctl error {ctypes.windll.ws2_32.WSAGetLastError()})")
        except Exception as e:
            emit("SYS", f"could not disable UDP connreset: {e!r}")
    sock.setblocking(False)
    sock.bind(("0.0.0.0", port))
    return sock


class UdpSide(asyncio.DatagramProtocol):
    """ext-UDP emulation. Stage 1: remember WebDesk peer, forward msg to BLE."""

    def __init__(self, hub):
        self.hub = hub
        self.transport = None
        self.peer = hub.default_peer  # WebDesk address; learned from its packets
        self.last_rx = None           # time.monotonic() of last datagram from WebDesk
        self.rx_count = 0

    def connection_made(self, transport):
        self.transport = transport

    def error_received(self, exc):
        emit("SYS", f"UDP error: {exc!r}")

    def datagram_received(self, data, addr):
        try:
            j = json.loads(data)
        except ValueError:
            emit("UDP", f"invalid JSON from {addr}")
            return
        self.last_rx = time.monotonic()
        self.rx_count += 1
        if self.peer != addr:
            self.peer = addr
            self.hub.remember_peer(addr)
        t = j.get("type")
        emit("UDP", f"<- {addr[0]}:{addr[1]} {j}")
        if t == "info":
            return  # registration only
        if t == "msg":
            dst, msg = j.get("dst", "*"), j.get("msg", "")
            # A text starting with "--" is a console command only when it is not addressed to another
            # station: a direct message to a callsign (or a group) is always a message, whatever it says.
            own = (self.hub.own_call or "").upper()
            is_cmd_dst = dst in ("", "*", "none") or dst.upper() == own
            if msg.startswith("--") and is_cmd_dst:  # console command: sent as is, no {dst}
                asyncio.ensure_future(self.hub.command(msg))
            else:
                asyncio.ensure_future(self.hub.send(text_frame("{%s}%s" % (dst, msg))))
        # "tele" etc.: not implemented yet

    def send_json(self, obj):
        if self.peer and self.transport:
            self.transport.sendto(json.dumps(obj).encode(), self.peer)


class Hub:
    def __init__(self, args):
        self.args = args
        self.target = getattr(args, 'address', None)  # BLE address to connect to
        self.pin = getattr(args, 'pin', 0)
        self.loop = None
        self.cfg = {}
        self.console_writer = None
        self.mh_full = {}     # call -> (monotonic time received, MH json from the node)
        p = getattr(args, 'peer', None)
        self.default_peer = (p.rsplit(':', 1)[0], int(p.rsplit(':', 1)[1])) if p else None
        self.client = None
        self.udp = None
        self.mh = {}          # call -> (rssi, snr) from MH frames
        self.own_call = ""
        self.fw_str = ""
        self.batt = 0
        self.status = {}      # TYP -> last JSON status frame from the node (I, SN, SE, G, W, ...)
        self.status_ts = {}   # TYP -> time.monotonic() when received
        self.own_pos_sent = None  # (lat, lon, monotonic) of the last own position given to WebDesk
        self.ble_rssi = None      # (dBm, time.monotonic()) of the last advertisement of the selected node

    def reset_node_data(self):
        """Forget everything learned from the node (switches, settings, call, firmware, battery, MHeard)."""
        self.ble_rssi = None
        self.status.clear()
        self.status_ts.clear()
        self.mh.clear()
        self.mh_full.clear()
        self.own_call = ""
        self.fw_str = ""
        self.batt = 0
        self.own_pos_sent = None

    async def send(self, frame: bytes):
        if self.client and self.client.is_connected:
            emit("RAW", f"TX {frame.hex(' ')}")
            await self.client.write_gatt_char(NUS_RX, frame, response=False)
        else:
            emit("SYS", "not connected - message not sent to node")

    def on_notify(self, _char, data: bytearray):
        data = bytes(data)
        log_frame(data)
        try:
            out = self.decode(data)
        except Exception as e:  # never let a bad frame kill the link
            emit("SYS", f"decode error {e!r}")
            return
        for o in (out if isinstance(out, list) else [out] if out else []):
            emit("UDP", f"-> {o}" if self.udp.peer else f"(no WebDesk peer yet) {o}")
            self.udp.send_json(o)

    def decode(self, d: bytes):
        """BLE notification -> ext-UDP JSON dict (or None)."""
        if not d:
            return None
        if d[0] == 0x44:  # JSON; strip firmware's NUL padding
            j = json.loads(d[1:].rstrip(b"\x00"))
            typ = j.get("TYP")
            if typ == "MH":  # remember RSSI/SNR per station
                self.mh[j.get("CALL", "")] = (j.get("RSSI", 0), j.get("SNR", 0))
                self.mh_full[j.get("CALL", "")] = (time.monotonic(), j)
                emit("MH", f"{j.get('CALL')} rssi={j.get('RSSI')} snr={j.get('SNR')} "
                           f"age={j.get('AGE')}min role={j.get('ROLE')} nb={j.get('NB')}")
            elif typ == "I":
                self.own_call = j.get("CALL", self.own_call)
                self.fw_str = str(j.get("FWVER", "")).split(" ")[0]
                self.batt = j.get("BATP", 0)
                emit("SYS", f"Node {j.get('CALL')} FW {j.get('FWVER')} batt {j.get('BATP')}%")
            elif typ == "CONFFIN":
                emit("SYS", "config burst complete")
            if typ and typ not in ("MH", "CONFFIN"):
                self.status[typ] = j
                self.status_ts[typ] = time.monotonic()
                if typ == "G":
                    return self.own_pos_from_gps(j)
                if typ == "W" and self.own_call and self.has_sensors():
                    return {"src_type": "node", "type": "tele", "src": self.own_call,
                            "temp1": j.get("TEMP", 0), "temp2": j.get("TOUT", 0), "hum": j.get("HUM", 0),
                            "qfe": j.get("PRES", 0), "qnh": j.get("QNH", 0),
                            "gas": j.get("GAS", 0), "co2": j.get("CO2", 0)}
            return None
        if d[0] != 0x40 or len(d) < 2:
            return None  # 0x91 MH list etc.: not needed for ext-UDP
        f = d[1:]  # strip BLE text tag 0x40
        if f[0] == 0x41 and len(f) >= 7:  # ack: 41 id(4 LE) status n call
            msg_id = struct.unpack_from("<I", f, 1)[0]
            n = f[6]
            emit("ACK", f"msg_id={msg_id:08X} status={f[5]} from={f[7:7 + n].decode('ascii', 'replace')}")
            return {"type": "ack", "msg_id": "%08X" % msg_id, "status": f[5],
                    "from": f[7:7 + n].decode("ascii", "replace"), "via": "udp"}
        if f[0] in (0x3A, 0x21) and len(f) > 16:
            return self.decode_msg(f)
        # 0x40/0x21 (position) and 0x91: TODO once real frames are captured
        return None

    def signal_for(self, src: str):
        """RSSI/SNR of the last radio hop of a path "ORIGIN,RELAY1,RELAY2".

        The node only reports signal values in its MH frames, per station it heard directly. The values of a
        packet belong to the LAST hop (the relay that was heard), not to the origin, so look up the path from
        the end; for a direct packet the path is just the origin. (0, 0) if none of them is in the MH list.
        """
        for call in reversed([p.strip().rstrip("*") for p in src.split(",") if p.strip()]):
            rssi, snr = self.mh.get(call, (0, 0))
            if rssi:
                return rssi, snr
        return 0, 0

    def decode_msg(self, f: bytes):
        """LoRa APRS msg frame: 3A id(4 LE) flags SRC>DST:payload 00 hw mod fcs(2) fw hw2 sub"""
        msg_id = struct.unpack_from("<I", f, 1)[0]
        max_hop = f[5] & 0x0F
        gt = f.index(b">", 6)
        src = f[6:gt].decode("ascii")
        colon = f.index(bytes([f[0]]), gt)  # 0x3A ':' (msg) or 0x21 '!' (position)
        dst = f[gt + 1:colon].decode("ascii")
        end = f.index(b"\x00", colon + 1)
        msg = f[colon + 1:end].decode("utf-8", "replace")
        hw, mod = f[end + 1], f[end + 2]
        fw = f[end + 5] if len(f) > end + 5 else 0
        sub = chr(f[end + 7]) if len(f) > end + 7 and f[end + 7] not in (0, 0x7E) else "#"
        rssi, snr = self.signal_for(src)
        if f[0] == 0x21:
            return self.build_pos(src, msg, msg_id, max_hop, fw, sub, hw, mod, rssi, snr)
        if src == "response":  # console output of a "--command" sent over BLE
            for line in msg.splitlines():
                if line.strip():
                    emit("CMD", line)
                    self.console_write(line)
            return None
        emit("MSG", f"{src} > {dst}: {msg}   (id {msg_id:08X}, hop {max_hop}, rssi {rssi})")
        out = {"src_type": "lora", "type": "msg", "src": src, "dst": dst, "msg": msg,
               "msg_id": "%08X" % msg_id, "firmware": fw, "fw_sub": sub,
               "rssi": rssi, "snr": snr, "hw_id": hw, "lora_mod": mod & 0x0F,
               "max_hop": max_hop}
        if src == self.own_call:
            # Echo of a message sent by this node: the firmware reports it as
            # src_type "node" with its firmware string and battery (WebDesk relies on it).
            out["src_type"] = "node"
            out["firmware"] = self.fw_str or fw
            out["batt"] = self.batt
        return out

    def build_pos(self, src, payload, msg_id, max_hop, fw, sub, hw, mod, rssi, snr):
        """Position payload: ddmm.mmN/dddmm.mmE#text#name/B=..(tags). -> pos (+ tele) JSON."""
        m = re.match(r"\s*([\d.]+)([NS])(.)([\d.]+)([EW])(.)", payload)
        if not m:
            emit("SYS", f"unparsable position: {payload!r}")
            return None

        def deg(v):  # ddmm.mm -> decimal degrees, truncated to 4 digits like the firmware
            v = float(v)
            return int((int(v / 100) + (v % 100) / 60) * 10000) / 10000.0

        tags = {k: v for k, v in re.findall(r"/([A-Z])=([^/ ]*)", payload)}

        def num(k, cast=float, default=0):
            try:
                return cast(tags[k])
            except (KeyError, ValueError):
                return default

        sym = m.group(6)
        grp = m.group(3)
        own = src == self.own_call
        pos = {"src_type": "node" if own else "lora", "type": "pos", "src": src, "msg": "",
               "lat": deg(m.group(1)), "lat_dir": m.group(2),
               "long": deg(m.group(4)), "long_dir": m.group(5),
               "aprs_symbol": sym * 2 if sym == "\\" else sym,
               "aprs_symbol_group": grp * 2 if grp == "\\" else grp,
               "hw_id": hw, "msg_id": "%08X" % msg_id, "alt": num("A", int),
               "lora_mod": mod & 0x0F, "max_hop": max_hop,
               "batt": self.batt if own else num("B", int),
               "firmware": (self.fw_str or fw) if own else fw, "fw_sub": sub,
               "rssi": rssi, "snr": snr}
        emit("POS", f"{src}: {pos['lat']}{pos['lat_dir']} {pos['long']}{pos['long_dir']} "
                    f"alt {pos['alt']} batt {pos['batt']}  [{payload.split('/')[0][-40:]}]")
        out = [pos]
        if own:
            return out  # own telemetry would come from the node's sensors (none on a T114)
        if any(k in tags for k in "THPOQFGC"):
            out.append({"src_type": "lora", "type": "tele", "src": src, "batt": pos["batt"],
                        "temp1": num("T"), "temp2": num("O"), "hum": num("H"),
                        "qfe": num("P"), "qnh": num("Q"), "pressure_alt": num("F", int),
                        "gas": num("G"), "co2": num("C")})
        return out

    # ---- connection control (used by CLI and GUI) -------------------------

    HW_NAMES = ["no info", "TLORA_V2", "TLORA_V1", "TLORA_V2_1_1p6", "TBEAM", "TBEAM_1268",
                "TBEAM_0p7", "T_ECHO", "TDECK", "RAK4631", "HELTEC_V2_1", "HELTEC_V1",
                "TBEAM_AXP2101", "EBYTE_E22", "HELTEC_V3", "HELTEC_E290", "TBEAM_1262",
                "TDECK_PLUS", "TBEAM_SUPREME", "ESP_S3_E22", "TRACK_V3", "STICK_V3", "T5_EPAPER",
                "TPAGER", "TDECKpro", "TBEAM_1W", "HELTEC_V4", "T_ETH_ELITE", "HELTEC_T114",
                "T3_S3_V13", "T_CON_PRO", "WIRELESS_PAPER", "HELTEC_E213", "ESP32_LORAPRS_E22",
                "ESP32_LORAPRS_RA01", "T_WATCH_S3"]
    HW_LEGACY = [13, 22, 20, 21, 14, 15, 16, 17, 18, 19, 23, 24,
                 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35]  # firmware ids 39..61

    def mheard_lines(self):
        """Firmware 4.40a '--mheard' output, built from the MH frames the node sent."""
        now = time.monotonic()
        rows = []
        for call, (t, j) in self.mh_full.items():
            age = int(j.get("AGE", 0) + (now - t) / 60)
            if age <= 720:
                rows.append((age, call, j))
        rows.sort(key=lambda r: r[0])
        out = [f"[MH] window=720min rows={len(rows)}"]
        for age, call, j in rows:
            hw = j.get("HW", 0)
            if 39 <= hw <= 61:
                hw = self.HW_LEGACY[hw - 39]
            hw_name = self.HW_NAMES[hw] if 0 <= hw < len(self.HW_NAMES) else self.HW_NAMES[0]
            typ = {58: "TXT", 33: "POS", 64: "HEY"}.get(j.get("PLT"), "???")
            mod = j.get("MOD", 0)

            def opt(k, unit=""):
                v = j.get(k)
                return "NA" if v is None else f"{v}{unit}"

            dist = j.get("DIST", -1)
            dist_s = "NA" if dist is None or dist < 0 else f"{dist:.1f}"
            date = str(j.get("DATE", "")).replace("-", ".")
            out.append(
                f"[MH] call={call} {date} {j.get('TIME', '')} typ={typ} hw={hw_name} "
                f"mod={mod >> 4:X}/{mod & 15:X} rssi={opt('RSSI')}dBm snr={opt('SNR')}dB "
                f"dist={dist_s}km ncnt={j.get('NCNT', 0)} age={age}min hm={opt('HM')}dB "
                f"role={j.get('ROLE') or '-'} ex={j.get('EX', 0)} nb={j.get('NB', 0)} "
                f"gw={'Y' if j.get('GW') else 'N'} lat=NA lon=NA alt=NAm")
        return out

    async def rebind_udp(self, port: int):
        """Listen on another UDP port without a restart; keeps the learned WebDesk peer."""
        if self.udp is not None and port == self.args.udp_port:
            return
        try:
            sock = make_udp_socket(port)
        except OSError as e:
            emit("SYS", f"UDP port {port} not available: {e}")
            return
        old = self.udp
        peer = old.peer if old is not None else self.default_peer
        if old is not None and old.transport is not None:
            old.transport.close()
        _, self.udp = await self.loop.create_datagram_endpoint(lambda: UdpSide(self), sock=sock)
        self.udp.peer = peer
        self.args.udp_port = port
        emit("SYS", f"UDP listening on :{port}")
        self.cfg["udp_port"] = port
        save_config(self.cfg)

    # ---- node status (own position, battery, GPS, sensors) from the node's BLE JSON frames ----

    SENSOR_KEYS = ("BME", "BMP", "BMP3", "AHT", "680", "811", "SS", "LPS33", "OW", "SHT")

    def has_sensors(self) -> bool:
        return any(self.status.get(t, {}).get(k) for t in ("SE", "S1") for k in self.SENSOR_KEYS)

    @staticmethod
    def fmt_pos(lat, lon):
        return f"{abs(lat):.4f}{'N' if lat >= 0 else 'S'} {abs(lon):.4f}{'E' if lon >= 0 else 'W'}"

    def age_text(self, typ):
        ts = self.status_ts.get(typ)
        if ts is None:
            return ""
        age = int(time.monotonic() - ts)
        return "" if age < 120 else f" ({age // 60} min old)"

    def status_text(self) -> str:
        """One line for the window's status bar."""
        i, g, sn, w, ch = (self.status.get(k) for k in ("I", "G", "SN", "W", "IS2"))
        if not self.status:
            return "no node data yet"
        parts = []
        if i:
            b = f"Batt {i.get('BATP', '--')}%"
            if isinstance(i.get("BATV"), (int, float)):
                b += f" {i['BATV']:.2f} V"
            if ch and ch.get("CHG"):
                b += f" {ch['CHG']}"
            parts.append(b + self.age_text("I"))
        else:
            parts.append("Batt --")
        gps_on = None if sn is None else bool(sn.get("GPS"))
        gtxt = "GPS " + ("--" if gps_on is None else "on" if gps_on else "off")
        if g:
            gtxt += f"  {'fix' if g.get('SFIX') else 'no fix'}  {g.get('SAT', 0)} sat"
            if g.get("HDOP"):
                gtxt += f"  HDOP {g['HDOP']}"
            gtxt += f"  {self.fmt_pos(g.get('LAT', 0), g.get('LON', 0))}  {g.get('ALT', 0)} m"
            gtxt += self.age_text("G")
        parts.append(gtxt)
        if w and self.has_sensors():
            s = f"T {w.get('TEMP', 0):.1f} C  H {w.get('HUM', 0):.0f} %  QNH {w.get('QNH', 0):.1f} hPa"
            if w.get("TOUT"):
                s += f"  Tout {w['TOUT']:.1f} C"
            if w.get("GAS"):
                s += f"  gas {w['GAS']}"
            if w.get("CO2"):
                s += f"  CO2 {w['CO2']}"
            parts.append("Sensors: " + s + self.age_text("W"))
        else:
            parts.append("Sensors: none")
        return "   |   ".join(parts)

    def own_pos_from_gps(self, g):
        """Own position as ext-UDP 'node' pos JSON (once, then when moved or every 30 min)."""
        try:
            lat, lon = float(g["LAT"]), float(g["LON"])
        except (KeyError, TypeError, ValueError):
            return None
        if not g.get("SFIX") or (lat == 0 and lon == 0) or not self.own_call:
            return None
        now = time.monotonic()
        last = self.own_pos_sent
        if last and abs(lat - last[0]) < 0.0005 and abs(lon - last[1]) < 0.0005 and now - last[2] < 1800:
            return None
        self.own_pos_sent = (lat, lon, now)
        sa, i = self.status.get("SA", {}), self.status.get("I", {})
        sym, grp = sa.get("SYMCD") or "#", sa.get("SYMID") or "/"
        fwv = str(i.get("FWVER", "")).split(" ")
        t4 = lambda v: int(abs(v) * 10000) / 10000.0
        emit("POS", f"{self.own_call} (own): {self.fmt_pos(lat, lon)} alt {g.get('ALT', 0)} m  [GPS frame]")
        return {"src_type": "node", "type": "pos", "src": self.own_call, "msg": "",
                "lat": t4(lat), "lat_dir": "N" if lat >= 0 else "S",
                "long": t4(lon), "long_dir": "E" if lon >= 0 else "W",
                "aprs_symbol": sym * 2 if sym == "\\" else sym,
                "aprs_symbol_group": grp * 2 if grp == "\\" else grp,
                "hw_id": i.get("HWID", 0), "msg_id": "00000000",
                "alt": int(round(float(g.get("ALT", 0)) * 3.28084)),  # feet, like the position frames
                "lora_mod": 0, "max_hop": 0, "batt": self.batt,
                "firmware": self.fw_str or fwv[0], "fw_sub": fwv[1] if len(fwv) > 1 else "",
                "rssi": 0, "snr": 0}

    def info_lines(self):
        i, sn, sn1, sa = (self.status.get(k) for k in ("I", "SN", "SN1", "SA"))
        if not i:
            return ["[hub] no node data yet - wait for the node's config frames"]
        groups = ";".join(str(i.get("GCB%d" % n)) for n in range(6) if i.get("GCB%d" % n))
        # Lines in the firmware's own --info format, so WebDesk's connection check can read them
        # ("Call: <X>" and "...EXTUDP on ...EXT IP a.b.c.d ...NOPMOTHER off"). The hub IS the ext-UDP
        # counterpart: ext UDP is always on and its target is WebDesk's address.
        udp = getattr(self, "udp", None)
        peer = udp.peer if udp is not None and udp.peer else self.default_peer
        # More values in the firmware's own --info wording, taken from the node's BLE status frames. WebDesk's
        # console helper reads them by pattern (FREQ, TXPWR, NAME, ...). Only what the node really reported is
        # printed; KISS and the node's web server are not known to the hub, so they are left out.
        fw = []
        if sa and sa.get("NAME"):
            fw.append(f"NAME: {sa.get('NAME')}")
        if sn:
            if sn.get("MQRG") is not None:
                fw.append(f"FREQ {sn.get('MQRG')} MHz")
            if sn.get("TXP") is not None:
                fw.append(f"TXPWR {sn.get('TXP')} dBm")
            if sn.get("UTCOF") is not None:
                fw.append(f"UTC-OFF {sn.get('UTCOF'):g}")
            if sn.get("MSH") is not None:
                fw.append(f"...MESH {'on' if sn.get('MSH') else 'off'}")
            if sn.get("GW") is not None:
                fw.append(f"...Gateway {'on' if sn.get('GW') else 'off'}")
        if i.get("MAXV") is not None:
            fw.append(f"MAXV {i.get('MAXV')} V")
        if sn1:
            if sn1.get("MHOP") is not None:
                fw.append(f"[MAXHOP];text;{sn1.get('MHOP')}")
            if sn1.get("VIA") is not None:
                fw.append(f"...VIA {'on' if sn1.get('VIA') else 'off'}")
        if sa and sa.get("ATXT"):
            fw.append(f"ATXT: {sa.get('ATXT')}")
        console_port = getattr(self.args, "console_port", 0)
        if console_port:
            fw.append(f"...NETConsole on (port {console_port})")
        out = [f"Call: <{i.get('CALL')}>",
               f"...EXTUDP on ...EXT IP {peer[0] if peer else 'none'} ...NOPMOTHER off",
               # hub-specific (the firmware has no such lines): the two UDP ports WebDesk has to match -
               # the port the hub sends to (WebDesk's "Listen Port") and the port it listens on ("Device Port")
               f"...EXT PORT {peer[1] if peer else 'none'}",
               f"...UDP PORT {self.args.udp_port}",
               *fw,
               f"[hub] Node {i.get('CALL')}  FW {i.get('FWVER')}  build {self.status.get('IS1', {}).get('BDATE', '?')}"
               f"  HW id {i.get('HWID')}  country {i.get('CTRY')}",
               f"[hub] Battery {i.get('BATP')} % / {i.get('BATV', 0):.2f} V (max {i.get('MAXV')} V)"
               f"  BLE {i.get('BLE')}  groups {groups}"]
        if sn:
            out.append(f"[hub] LoRa {sn.get('MQRG')} MHz  SF{sn.get('MSF')} CR{sn.get('MCR')} BW{sn.get('MBW')}"
                       f"  TX {sn.get('TXP')} dBm  UTC{sn.get('UTCOF', 0):+g}")
            out.append(f"[hub] Gateway {'on' if sn.get('GW') else 'off'}  Mesh {'on' if sn.get('MSH') else 'off'}"
                       f"  GPS {'on' if sn.get('GPS') else 'off'}  Track {'on' if sn.get('TRACK') else 'off'}"
                       f"  Display {'off' if sn.get('DISP') else 'on'}"
                       + (f"  Message wake {'on' if sn1.get('MWAKE') else 'off'}" if sn1 and "MWAKE" in sn1 else ""))
        if sn1:
            out.append(f"[hub] Max hop {sn1.get('MHOP')}  MTU {sn1.get('MTU')}  Via {'on' if sn1.get('VIA') else 'off'}"
                       f"  TZ {sn1.get('TZ') or '-'}")
        if sa:
            out.append(f"[hub] APRS symbol {sa.get('SYMID', '')}{sa.get('SYMCD', '')}  name '{sa.get('NAME', '')}'"
                       f"  comment '{sa.get('ATXT', '')}'")
        out += self.pos_lines()[:1]
        out.append("[hub] Sensors: " + ("see status bar" if self.has_sensors() else "none"))
        out.append("[hub] (built from the node's BLE status frames; the firmware prints --info on USB only)")
        return out

    def pos_lines(self):
        g = self.status.get("G")
        if not g:
            return ["[hub] no GPS data yet"]
        return [f"[hub] GPS {'fix' if g.get('SFIX') else 'no fix'}  {g.get('SAT', 0)} sat  HDOP {g.get('HDOP')}"
                f"  {self.fmt_pos(g.get('LAT', 0), g.get('LON', 0))}  alt {g.get('ALT', 0)} m  {g.get('DATE', '')}",
                f"[hub] position beacon every {g.get('RATE')} s, next in {g.get('NEXT')} s"]

    def switch_state(self, name):
        """True/False/None (unknown) for the node switches gps, track, display (from the SN frame)."""
        sn = self.status.get("SN")
        if sn is None or self.client is None or not self.client.is_connected:
            return None
        if name == "display":
            return not sn.get("DISP")        # DISP = bDisplayOff
        if name == "msgwake":
            # newer firmware only (SN1 frame, key MWAKE); absent key = not supported
            sn1 = self.status.get("SN1") or {}
            return bool(sn1["MWAKE"]) if "MWAKE" in sn1 else None
        if name == "beep":
            # T114 / newer firmware only (SN1 frame, key BEEP); absent key = not supported
            sn1 = self.status.get("SN1") or {}
            return bool(sn1["BEEP"]) if "BEEP" in sn1 else None
        return bool(sn.get({"gps": "GPS", "track": "TRACK"}[name]))

    def has_msgwake(self):
        sn1 = self.status.get("SN1")
        return bool(sn1) and "MWAKE" in sn1 and bool(self.client and self.client.is_connected)

    def has_beep(self):
        sn1 = self.status.get("SN1")
        return bool(sn1) and "BEEP" in sn1 and bool(self.client and self.client.is_connected)

    async def refresh_after_switch(self, sent):
        """The node pushes its settings after a switch command; if that does not arrive, ask for them."""
        await asyncio.sleep(1.5)
        # SN and SN1 both count: --msgwake / --via answer with the settings frames only, no text echo
        ts = max(self.status_ts.get("SN", 0), self.status_ts.get("SN1", 0))
        if ts < sent and self.client and self.client.is_connected:
            await self.send(text_frame("--info"))

    async def refresh_status(self):
        """Ask the node for fresh GPS (every 60 s), sensors (60 s, if any) and info (5 min)."""
        n = 0
        while self.client and self.client.is_connected:
            await asyncio.sleep(60)
            n += 1
            if not (self.client and self.client.is_connected):
                break
            await self.send(text_frame("--pos"))
            if self.has_sensors():
                await self.send(text_frame("--weather"))
            if n % 5 == 0:
                await self.send(text_frame("--info"))

    async def command(self, text: str):
        """Run a console command on the node (BLE text starting with '--')."""
        if text.strip().lower() in ("--mheard", "--mh"):
            # The node prints this list only on USB; the phone-app MH frames carry the
            # same data, so answer from them (lat/lon/alt are not in the BLE frames).
            emit("CMD", f"> {text}")
            for line in self.mheard_lines():
                emit("CMD", line)
                self.console_write(line)
            return
        if text.strip().lower() in ("--info", "--pos"):
            emit("CMD", f"> {text}")
            for line in (self.info_lines() if text.strip().lower() == "--info" else self.pos_lines()):
                emit("CMD", line)
                self.console_write(line)
            return
        if text.strip().lower() in ("--help", "--h", "--?"):
            # The firmware prints its help on USB only, so answer here with a hint.
            emit("CMD", f"> {text}")
            for line in HELP_LINES:
                emit("CMD", line)
                self.console_write(line)
            return
        if not (self.client and self.client.is_connected):
            emit("SYS", "not connected - command not sent")
            return
        # never write passwords to the log / NET console
        emit("CMD", "> " + re.sub(r"^(--(?:setpwd|webpwd|passwd))\s+.*", r"\1 ********", text, flags=re.I))
        await self.send(text_frame(text))
        if text.strip().lower() in ("--gps on", "--gps off", "--track on", "--track off",
                                    "--display on", "--display off", "--msgwake on", "--msgwake off",
                                    "--beep on", "--beep off"):
            asyncio.ensure_future(self.refresh_after_switch(time.monotonic()))

    # ---- NET console emulation (WebDesk "NET Console", firmware net_console.cpp) ----
    # TCP, single client:  <- "NONCE: <32 hex>\r\n"  -> "<64 hex HMAC-SHA256(pw, nonce)>\r\n"
    #                      <- "OK\r\n<banner>" or "FAIL\r\n"; then plain text lines.
    # Each received line is run as a "--command" on the node over BLE; the node's
    # replies (BLE frames from "response") are written back to the client.

    async def start_console(self):
        host, port, pw = self.args.console_host, self.args.console_port, self.args.console_password
        if port == 0:
            return
        if host not in ("127.0.0.1", "localhost", "::1") and not pw:
            emit("SYS", "NET console NOT started: non-local --console-host needs --console-password")
            return
        try:
            await asyncio.start_server(self.console_client, host, port)
            emit("SYS", f"NET console on {host}:{port} ({'password' if pw else 'open, local only'})")
        except OSError as e:
            emit("SYS", f"NET console not started: {e}")

    def console_write(self, text: str):
        w = self.console_writer
        if w is not None and not w.is_closing():
            w.write((text + "\r\n").encode("utf-8", "replace"))

    async def console_client(self, reader, writer):
        pw = self.args.console_password
        peer = writer.get_extra_info("peername")
        try:
            if pw:
                nonce = os.urandom(16)
                writer.write(b"NONCE: " + nonce.hex().encode() + b"\r\n")
                await writer.drain()
                line = await asyncio.wait_for(reader.readline(), 10)
                expected = hmac.new(pw.encode(), nonce, hashlib.sha256).hexdigest()
                if not hmac.compare_digest(line.strip().decode("ascii", "replace").lower(), expected):
                    writer.write(b"FAIL\r\n")
                    await writer.drain()
                    emit("SYS", f"NET console: authentication failed from {peer}")
                    return
            if self.console_writer is not None:  # a new client takes over, like the firmware
                self.console_writer.close()
            self.console_writer = writer
            emit("SYS", f"NET console client connected {peer}")
            writer.write(b"OK\r\nMeshCom Console (BLE hub)\r\nType --help for commands\r\n")
            await writer.drain()
            while True:
                line = await reader.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                if not text.startswith("--"):
                    text = "--" + text
                if text.lower() not in LOCAL_COMMANDS and not (
                        self.client and self.client.is_connected):
                    self.console_write("[hub] node not connected")
                    continue
                await self.command(text)
        except (asyncio.TimeoutError, ConnectionError):
            pass
        finally:
            if self.console_writer is writer:
                self.console_writer = None
                emit("SYS", "NET console client disconnected")
            writer.close()

    def set_peer(self, addr):
        """Set where WebDesk listens by hand (the hub also learns it from WebDesk's packets)."""
        self.default_peer = addr
        if self.udp is not None:
            self.udp.peer = addr
        self.remember_peer(addr)

    def remember_peer(self, addr):
        emit("SYS", f"WebDesk peer: {addr[0]}:{addr[1]}")
        self.cfg["peer"] = f"{addr[0]}:{addr[1]}"
        save_config(self.cfg)

    def set_state(self, text: str):
        if ui_queue is not None:
            ui_queue.put(("STATE", "", text))

    def set_target(self, address):
        """Connect to this BLE address (None = disconnect). Safe from any thread."""
        self.target = address

    async def scan(self, timeout: float = 8.0):
        """Return [(name, address, rssi)] of nearby MeshCom nodes (names 'MC-...')."""
        emit("SYS", "Scanning ...")
        found = await BleakScanner.discover(timeout=timeout, return_adv=True)
        devs = []
        for addr, (d, ad) in found.items():
            name = d.name or ad.local_name or ""
            if name.startswith("MC-"):
                devs.append((name, addr, ad.rssi))
        devs.sort(key=lambda x: -x[2])
        emit("SYS", "Scan done: " + (", ".join(f"{n} ({r} dBm)" for n, _, r in devs) or "no MeshCom node found"))
        return devs

    async def find_by_name(self, name):
        emit("SYS", f"Scanning for BLE device with name containing '{name}' ...")
        dev = await BleakScanner.find_device_by_filter(
            lambda d, ad: name.lower() in ((d.name or ad.local_name or "").lower()),
            timeout=20)
        if not dev:
            emit("SYS", "Device not found (is the phone app disconnected?)")
            return None
        emit("SYS", f"Found {dev.name} {dev.address}")
        return dev.address

    async def run(self):
        self.loop = asyncio.get_running_loop()
        sock = make_udp_socket(self.args.udp_port)
        _, self.udp = await self.loop.create_datagram_endpoint(lambda: UdpSide(self), sock=sock)
        emit("SYS", f"UDP listening on :{self.args.udp_port}")
        await self.start_console()
        if self.target is None and self.args.name and not self.args.gui:
            self.target = await self.find_by_name(self.args.name)
            if self.target is None:
                raise SystemExit(1)
        while True:
            addr = self.target
            if not addr:
                self.set_state("disconnected")
                await asyncio.sleep(0.3)
                continue
            self.set_state("connecting")
            client = None
            try:
                # Scan for the node first: this refreshes Windows' device cache (a plain connect to a stale
                # address often fails) and waits until the node advertises again after a disconnect.
                def is_node(d, ad):
                    if d.address.upper() != addr.upper():
                        return False
                    self.ble_rssi = (ad.rssi, time.monotonic())
                    return True

                dev = await self.guarded(addr, BleakScanner.find_device_by_filter(is_node, timeout=10.0))
                if self.target == addr:
                    if dev is None:
                        emit("SYS", "Node not seen - out of range, or still connected to the phone app?")
                    else:
                        client = BleakClient(dev, timeout=20.0)

                        async def go():
                            await client.connect()
                            return True

                        if await self.guarded(addr, go()):
                            emit("SYS", "BLE connected")
                            self.set_state("connected")
                            self.client = client
                            await client.start_notify(NUS_TX, self.on_notify)
                            await self.send(hello_frame(self.pin))
                            await asyncio.sleep(0.3)
                            await self.send(time_frame())
                            await self.send(text_frame("--wifiset"))   # WiFi / network frames (SW, S2) for the settings dialog
                            self.status.clear()
                            self.status_ts.clear()
                            refresher = asyncio.ensure_future(self.refresh_status())
                            rssi_task = asyncio.ensure_future(self.watch_rssi(addr))
                            try:
                                while client.is_connected and self.target == addr:
                                    await asyncio.sleep(0.5)
                            finally:
                                refresher.cancel()
                                rssi_task.cancel()
            except Exception as e:  # reconnect loop
                emit("SYS", f"BLE {e!r}")
            finally:
                self.client = None
                if client is not None:
                    try:
                        await asyncio.wait_for(client.disconnect(), 5)
                    except Exception:
                        pass
                self.reset_node_data()       # same state as after a hub restart
            if self.target == addr:  # lost or not reachable, not user-initiated: retry
                self.set_state("retry in 5 s")
                for _ in range(10):
                    if self.target != addr:
                        break
                    await asyncio.sleep(0.5)
            else:
                emit("SYS", "BLE disconnected")
                self.set_state("disconnected")
                await asyncio.sleep(2)   # give the node time to release the link before the next connect

    async def watch_rssi(self, addr):
        """Keep the BLE signal strength of the connected node up to date from its advertisements (if it
        still sends any while connected; otherwise the value from connect time stays)."""
        def cb(d, ad):
            if d.address.upper() == addr.upper():
                self.ble_rssi = (ad.rssi, time.monotonic())
        try:
            async with BleakScanner(detection_callback=cb):
                while True:
                    await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            emit("SYS", f"BLE signal strength not available while connected: {e!r}")

    async def guarded(self, addr, coro):
        """Run coro, but give up (and return None) as soon as the user picks another target, so a
        stuck connect attempt never blocks Disconnect / switching to another node."""
        task = asyncio.ensure_future(coro)
        while not task.done():
            if self.target != addr:
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass
                return None
            await asyncio.sleep(0.2)
        return task.result()


COLORS = {"CMD": "#00838f", "POS": "#c2185b", "MSG": "#0a7d28", "ACK": "#0b5cad", "MH": "#666666", "UDP": "#8a4fb3",
          "SYS": "#b36b00", "RAW": "#999999"}


class CmdHistory:
    """Up / Down in a command entry walks through the commands sent before (newest first). What was being
    typed is kept as a draft and comes back when you go past the newest entry. The list is stored in the
    config (cfg[key]) so it survives a restart."""
    MAX = 50

    def __init__(self, entry, var, cfg: dict, key: str):
        self.var, self.cfg, self.key = var, cfg, key
        self.items = [t for t in cfg.get(key, []) if isinstance(t, str)][-self.MAX:]
        self.pos = len(self.items)
        self.draft = ""
        entry.bind("<Up>", lambda _e: self.step(-1))
        entry.bind("<Down>", lambda _e: self.step(1))
        entry.bind("<Escape>", lambda _e: self.reset(clear=True))
        self.entry = entry

    def add(self, text: str):
        text = text.strip()
        if text:
            if text in self.items:
                self.items.remove(text)           # no duplicates: the command moves to the newest position
            self.items.append(text)
            del self.items[:-self.MAX]
            self.cfg[self.key] = list(self.items)
            save_config(self.cfg)
        self.reset()

    def reset(self, clear=False):
        self.pos = len(self.items)
        self.draft = ""
        if clear:
            self.var.set("")
        return "break"

    def step(self, d: int):
        if not self.items:
            return "break"
        if self.pos == len(self.items):
            self.draft = self.var.get()            # remember what was being typed
        self.pos = max(0, min(len(self.items), self.pos + d))
        self.var.set(self.items[self.pos] if self.pos < len(self.items) else self.draft)
        self.entry.icursor("end")
        return "break"


def run_gui(hub: "Hub", cfg: dict):
    """Optional monitor window (tkinter, stdlib): choose the node, see what it
    receives, independent of WebDesk."""
    import tkinter as tk
    from tkinter import ttk, scrolledtext

    root = tk.Tk()
    update_info["cfg"] = cfg
    root.title(f"MeshCom BLE <-> UDP Hub v{version_text()}")
    # default size, but never larger than the screen (small PC displays); the rows below wrap or shrink
    root.geometry(f"{min(1000, root.winfo_screenwidth() - 60)}x{min(620, root.winfo_screenheight() - 120)}")
    root.minsize(720, 380)

    # --- connection bar
    top = ttk.Frame(root, padding=4)
    top.pack(fill="x")
    ttk.Label(top, text="Node:").pack(side="left")
    devs = {}  # label -> address
    if cfg.get("address"):
        devs[cfg.get("label") or cfg["address"]] = cfg["address"]
    combo = ttk.Combobox(top, width=34, state="readonly", values=list(devs))
    combo.pack(side="left", padx=4)
    if devs:
        combo.current(0)
    scan_btn = ttk.Button(top, text="Scan")
    scan_btn.pack(side="left")
    ttk.Label(top, text="PIN:").pack(side="left", padx=(10, 2))
    pin_var = tk.StringVar(value=str(hub.pin))
    ttk.Entry(top, textvariable=pin_var, width=8, show="*").pack(side="left")
    conn_btn = ttk.Button(top, text="Connect")
    conn_btn.pack(side="left", padx=8)
    state_lbl = ttk.Label(top, text="disconnected", foreground="#b00020")
    state_lbl.pack(side="left", padx=4)
    top2 = ttk.Frame(root, padding=(4, 0, 4, 4))     # second row: UDP port, WebDesk address, contact
    top2.pack(fill="x")
    ttk.Label(top2, text="UDP port:").pack(side="left", padx=(10, 2))
    udp_var = tk.StringVar(value=str(hub.args.udp_port))
    udp_entry = ttk.Entry(top2, textvariable=udp_var, width=6)
    udp_entry.pack(side="left")

    def apply_udp_port(_e=None):
        try:
            port = int(udp_var.get())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            emit("SYS", "UDP port must be a number 1-65535")
            udp_var.set(str(hub.args.udp_port))
            return
        if port != hub.args.udp_port and hub.loop is not None:
            asyncio.run_coroutine_threadsafe(hub.rebind_udp(port), hub.loop)

    udp_entry.bind("<Return>", apply_udp_port)
    ttk.Button(top2, text="Set", width=4, command=apply_udp_port).pack(side="left", padx=(2, 0))
    ttk.Label(top2, text="WebDesk:").pack(side="left", padx=(12, 2))
    peer_var = tk.StringVar()
    peer_entry = ttk.Entry(top2, textvariable=peer_var, width=17)
    peer_entry.pack(side="left")
    peer_shown = {"v": None}

    def apply_peer(_e=None):
        import ipaddress
        txt = peer_var.get().strip()
        try:
            host, port = txt.rsplit(":", 1)
            ipaddress.IPv4Address(host)
            port = int(port)
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            emit("SYS", "WebDesk address must be IP:port, e.g. 127.0.0.1:1799")
            peer_shown["v"] = None  # show the current address again
            return
        hub.set_peer((host, port))
        peer_shown["v"] = txt
        root.focus_set()

    def peer_editing():
        try:
            return root.focus_get() is peer_entry
        except KeyError:
            return False

    peer_entry.bind("<Return>", apply_peer)
    ttk.Button(top2, text="Set", width=4, command=apply_peer).pack(side="left", padx=(2, 0))
    wd_lbl = ttk.Label(top2, text="no contact", foreground="#b00020")
    wd_lbl.pack(side="left", padx=12)

    # --- filters
    bar = ttk.Frame(root, padding=(4, 0))
    bar.pack(fill="x")
    show = {}
    for k, default in (("CMD", True), ("MSG", True), ("POS", True), ("ACK", True), ("MH", True), ("SYS", True),
                       ("UDP", False), ("RAW", False)):
        v = tk.BooleanVar(value=default)
        show[k] = v
        tk.Checkbutton(bar, text=k, variable=v, fg=COLORS[k]).pack(side="left")
    status_frame = ttk.Frame(root, relief="sunken", padding=(6, 2))
    status_frame.pack(side="bottom", fill="x")
    line1 = ttk.Frame(status_frame)
    line1.pack(fill="x")
    ind_frame = ttk.Frame(status_frame)       # switches and the BLE / GPS indicators, right-aligned
    ind_frame.pack(fill="x")
    batt_canvas = tk.Canvas(line1, width=34, height=16, highlightthickness=0, bd=0)
    batt_canvas.pack(side="left", padx=(0, 6))
    sat_canvas = tk.Canvas(ind_frame, width=96, height=16, highlightthickness=0, bd=0)
    sat_canvas.pack(side="right", padx=(6, 0))
    ble_canvas = tk.Canvas(ind_frame, width=112, height=16, highlightthickness=0, bd=0)
    ble_canvas.pack(side="right", padx=(6, 6))
    status_bar = ttk.Label(line1, text="no node data yet", anchor="w", justify="left")
    status_bar.pack(side="left", fill="x", expand=True)
    # the text wraps to the window width instead of forcing the window wider
    status_bar.bind("<Configure>", lambda e: status_bar.config(wraplength=max(100, e.width - 4)))
    batt_state = {"pct": "unset", "sat": "unset", "ble": "unset"}

    def draw_ble(dbm, stale):
        """BLE signal strength: label, 5 rising bars and the dBm value. Green / amber / red by level,
        grey when the value is old (a connected node often stops advertising, so it may be from connect time)."""
        c = ble_canvas
        c.delete("all")
        c.config(bg=str(root.cget("bg")))
        if dbm is None:
            lvl, col = 0, "#9e9e9e"
        else:
            lvl = 5 if dbm >= -60 else 4 if dbm >= -70 else 3 if dbm >= -80 else 2 if dbm >= -90 else 1
            col = "#9e9e9e" if stale else "#2e9e46" if lvl >= 4 else "#e0a000" if lvl >= 2 else "#c62828"
        c.create_text(1, 8, text="BLE", anchor="w", fill=col, font=("Segoe UI", -11, "bold"))
        for i in range(5):
            h = 5 + 2 * i
            x = 28 + i * 5
            c.create_rectangle(x, 15 - h, x + 3, 15, outline="", fill=col if i < lvl else "#d0d0d0")
        c.create_text(56, 8, text="" if dbm is None else f"{dbm} dBm", anchor="w", fill=col, font=("Segoe UI", -11))

    def draw_sats(sat, fix):
        """Satellite bars: one bar per satellite (max 16), green with a fix, amber without."""
        c = sat_canvas
        c.delete("all")
        c.config(bg=str(root.cget("bg")))
        n = max(0, min(16, int(sat or 0)))
        on = "#2e9e46" if fix else "#e0a000"
        pin = on if sat else "#9e9e9e"
        # "GPS" label, coloured like the bars (a drawn symbol is too small to recognise)
        c.create_text(1, 8, text="GPS", anchor="w", fill=pin, font=("Segoe UI", -11, "bold"))
        for i in range(16):
            h = 4 + int(10 * i / 15)
            x = 28 + i * 4
            c.create_rectangle(x, 15 - h, x + 2, 15, outline="", fill=on if i < n else "#d0d0d0")

    def draw_battery(pct):
        """Battery symbol: outline, fill level and colour by charge (green / amber / red)."""
        c = batt_canvas
        c.delete("all")
        c.config(bg=str(root.cget("bg")))
        edge = "#555555"
        c.create_rectangle(1, 2, 29, 14, outline=edge, width=2)       # body
        c.create_rectangle(30, 5, 33, 11, outline=edge, fill=edge)    # terminal
        if isinstance(pct, (int, float)):
            pct = max(0, min(100, pct))
            colour = "#2e9e46" if pct >= 50 else "#e0a000" if pct >= 20 else "#c62828"
            w = int(round(24 * pct / 100))
            if w > 0:
                c.create_rectangle(3, 4, 3 + w, 12, outline="", fill=colour)

    cmdbar = ttk.Frame(root, padding=4)
    cmdbar.pack(side="bottom", fill="x")
    box = scrolledtext.ScrolledText(root, font=("Consolas", 10), wrap="word")
    box.pack(fill="both", expand=True)
    for k, c in COLORS.items():
        box.tag_config(k, foreground=c)
    history = []
    state = {"connected": False}

    def render(item):
        kind, ts, text = item
        if show[kind].get():
            box.insert("end", f"{ts} {kind:3} {text}\n", kind)

    def refilter(*_):
        box.delete("1.0", "end")
        for it in history:
            render(it)
        box.see("end")

    for v in show.values():
        v.trace_add("write", refilter)

    def save_cfg():
        label = combo.get()
        cfg.update(address=devs.get(label), label=label, pin=hub.pin)
        save_config(cfg)

    def do_scan():
        if hub.loop is None:
            emit("SYS", "The hub is not running (see the message above) - restart it")
            return
        scan_btn.state(["disabled"])

        def work():
            try:
                res = asyncio.run_coroutine_threadsafe(hub.scan(), hub.loop).result()
            except Exception as e:
                emit("SYS", f"scan failed: {e!r}")
                res = []
            ui_queue.put(("SCAN", "", res))

        threading.Thread(target=work, daemon=True).start()

    def do_connect():
        if hub.target:       # connected, connecting or retrying: this click means Disconnect
            hub.set_target(None)
            conn_btn.config(text="Connect")
            return
        label = combo.get()
        if label not in devs:
            emit("SYS", "Select a node first (Scan)")
            return
        try:
            hub.pin = int(pin_var.get() or 0)
        except ValueError:
            emit("SYS", "PIN must be a number")
            return
        save_cfg()
        hub.set_target(devs[label])
        conn_btn.config(text="Disconnect")

    def run_cmd(text):
        text = text.strip()
        if not text:
            return
        if not text.startswith("--"):
            text = "--" + text
        if hub.loop is None or not state["connected"]:
            emit("SYS", "not connected - command not sent")
            return
        asyncio.run_coroutine_threadsafe(hub.command(text), hub.loop)

    cmd1 = ttk.Frame(cmdbar)
    cmd1.pack(fill="x")
    cmd2 = ttk.Frame(cmdbar)
    cmd2.pack(fill="x", pady=(4, 0))
    ttk.Label(cmd1, text="Command:").pack(side="left")
    cmd_var = tk.StringVar()
    cmd_entry = ttk.Entry(cmd1, textvariable=cmd_var)
    cmd_entry.pack(side="left", fill="x", expand=True, padx=4)

    cmd_hist = CmdHistory(cmd_entry, cmd_var, cfg, "cmd_history")

    def send_entry(_e=None):
        text = cmd_var.get()
        run_cmd(text)
        cmd_hist.add(text)
        cmd_var.set("")

    cmd_entry.bind("<Return>", send_entry)
    ttk.Button(cmd1, text="Send", command=send_entry).pack(side="left")
    def do_reboot():
        from tkinter import messagebox
        if messagebox.askyesno("Reboot node", "Restart the node now? The Bluetooth connection drops "
                               "and the hub reconnects by itself."):
            run_cmd("--reboot")

    _probe = tk.Button(root)
    default_bg = _probe.cget("bg")
    _probe.destroy()
    # switch buttons: show the node's state (from its SN frame), a click switches it
    toggles = {}

    def toggle(name):
        st = hub.switch_state(name)
        run_cmd(f"--{name} {'off' if st else 'on'}")     # unknown state -> switch on

    # the switches sit in the status bar (right side, left of the satellite bars); packed from the
    # right, so GPS ends up leftmost
    sw_font = ("Segoe UI", -11)
    for name, label in (("display", "Display"), ("track", "Track"), ("gps", "GPS")):
        b = tk.Button(ind_frame, text=f"{label}: ?", width=10, relief="raised", font=sw_font,
                      bd=1, padx=2, pady=0, command=lambda n=name: toggle(n))
        b.pack(side="right", padx=2)
        toggles[name] = (b, label, "unset")

    # "Message wake": only for firmware that reports MSGWAKE; hidden otherwise, dimmed (not blocked)
    # while the display is on, because the setting has no effect then
    wake_b = tk.Button(ind_frame, text="Wake: ?", width=10, relief="raised", font=sw_font,
                       bd=1, padx=2, pady=0, command=lambda: toggle("msgwake"))
    toggles["msgwake"] = (wake_b, "Wake", "unset")
    beep_b = tk.Button(ind_frame, text="Beep: ?", width=10, relief="raised", font=sw_font,
                      bd=1, padx=2, pady=0, command=lambda: toggle("beep"))
    toggles["beep"] = (beep_b, "Beep", "hidden")      # shown only when the node reports BEEP (T114)
    wake_tip = ("A received message turns on a display that is switched off.\n"
                "Off: the display stays dark, messages are stored and can be read with the button.")
    tip = {"w": None}

    def tip_show(_e=None):
        tip_hide()
        t = tk.Toplevel(root)
        t.wm_overrideredirect(True)
        t.wm_geometry(f"+{max(0, wake_b.winfo_rootx() - 260)}+{wake_b.winfo_rooty() - 48}")
        tk.Label(t, text=wake_tip, justify="left", bg="#ffffe0", relief="solid", bd=1, padx=4, pady=2).pack()
        tip["w"] = t

    def tip_hide(_e=None):
        if tip["w"] is not None:
            tip["w"].destroy()
            tip["w"] = None

    wake_b.bind("<Enter>", tip_show)
    wake_b.bind("<Leave>", tip_hide)

    def update_toggles():
        for name, (b, label, shown) in list(toggles.items()):
            st = hub.switch_state(name)
            dim = False
            if name in ("msgwake", "beep"):
                if not (hub.has_msgwake() if name == "msgwake" else hub.has_beep()):
                    if shown != "hidden":
                        b.pack_forget()
                        toggles[name] = (b, label, "hidden")
                    continue
                dim = name == "msgwake" and hub.switch_state("display") is True       # display on: no effect
                if shown == "hidden":
                    b.pack(side="right", padx=2, before=toggles["display"][0])
                    shown = "unset"
            key = (st, dim)
            if key == shown:
                continue
            toggles[name] = (b, label, key)
            if st is None:
                b.config(text=f"{label}: ?", bg=default_bg, fg="black", activebackground=default_bg)
            elif st:
                b.config(text=f"{label}: ON", bg="#a9d6b3" if dim else "#2e9e46",
                         fg="#555555" if dim else "white", activebackground="#2e9e46")
            else:
                b.config(text=f"{label}: off", bg="#e8e8e8" if dim else "#d0d0d0",
                         fg="#888888" if dim else "black", activebackground="#d0d0d0")

    for label, c in (("Send position", "--sendpos"), ("Send telemetry", "--sendtele"), ("Info", "--info")):
        ttk.Button(cmd2, text=label, command=lambda c=c: run_cmd(c)).pack(side="left", padx=2)
    ttk.Button(cmd2, text="Reboot", command=do_reboot).pack(side="left", padx=2)

    def run_cmds(cmds):
        async def seq():
            for c in cmds:
                await hub.command(c)
                await asyncio.sleep(0.6)       # the node handles one console command at a time
        if hub.loop is not None:
            asyncio.run_coroutine_threadsafe(seq(), hub.loop)

    ttk.Button(cmd2, text="Settings...",
               command=lambda: open_settings(root, hub, cfg, run_cmds)).pack(side="left", padx=2)
    ttk.Button(cmd2, text="USB console...",
               command=lambda: open_serial_window(root, cfg)).pack(side="left", padx=2)
    upd_b = tk.Button(cmd2, text="", bg="#2e9e46", fg="white", activebackground="#237a36", activeforeground="white",
                      relief="flat", padx=10, pady=2, cursor="hand2", command=lambda: start_update())
    upd_shown = {"v": None}

    def start_update():
        lat = update_info["latest"]
        if not lat or update_info["busy"]:
            return
        from tkinter import messagebox
        why = can_self_update()
        if why:
            messagebox.showinfo("Update", f"Version {lat['label']} is available.\n\n{why}\n\n{lat['url']}")
            return
        notes = lat["notes"][:700] + ("..." if len(lat["notes"]) > 700 else "")
        if not messagebox.askyesno(
                "Update", f"Install version {lat['label']} now? (you have {version_text()})\n\n{notes}\n\n"
                "The hub restarts; the Bluetooth connection drops and reconnects by itself.\n"
                "Your settings (hub_config.json) are kept."):
            return
        update_info["busy"] = True
        upd_b.config(state="disabled", text="Updating ...")

        def work():
            try:
                v = install_update(lat, lambda t: emit("SYS", t))
                ui_queue.put(("UPDATE", "", ("ok", v)))
            except Exception as e:
                ui_queue.put(("UPDATE", "", ("error", str(e))))

        threading.Thread(target=work, daemon=True).start()

    ttk.Button(cmd2, text="About...",
               command=lambda: open_about_window(root, start_update)).pack(side="right", padx=2)

    scan_btn.config(command=do_scan)
    conn_btn.config(command=do_connect)

    def on_node_selected(_e=None):
        """Picking another node while connected (or connecting / retrying): drop the old link and
        connect to the new node. The hub loop notices the changed target and disconnects by itself."""
        new = devs.get(combo.get())
        if not hub.target or not new or new == hub.target:
            return
        try:
            hub.pin = int(pin_var.get() or 0)
        except ValueError:
            emit("SYS", "PIN must be a number")
            return
        emit("SYS", f"Switching node: disconnecting, then connecting to {combo.get()}")
        save_cfg()
        hub.set_target(new)
        conn_btn.config(text="Disconnect")

    combo.bind("<<ComboboxSelected>>", on_node_selected)

    def on_scan(res):
        keep_addr = devs.get(combo.get())
        for name, addr, rssi in res:
            # one entry per address: drop the old label (same node, older RSSI or the saved one) first
            for k in [k for k, a in devs.items() if a == addr]:
                del devs[k]
            devs[f"{name}  ({rssi} dBm)"] = addr
        combo["values"] = list(devs)
        label = next((k for k, a in devs.items() if a == (keep_addr or cfg.get("address"))), None)
        if label:
            combo.set(label)                # same node, new label (RSSI changed)
        elif not combo.get() and devs:
            combo.current(0)
        scan_btn.state(["!disabled"])

    def poll():
        # follow the log only while the view is at the end; scrolled up = reading, so leave it alone
        follow = box.yview()[1] >= 0.999
        added = False
        try:
            while True:
                it = ui_queue.get_nowait()
                kind = it[0]
                if kind == "SCAN":
                    on_scan(it[2])
                elif kind == "STATE":
                    state["connected"] = it[2] == "connected"
                    state_lbl.config(text=it[2],
                                     foreground="#0a7d28" if state["connected"] else "#b00020")
                    if not hub.target:
                        conn_btn.config(text="Connect")
                elif kind == "UPDATE":
                    from tkinter import messagebox
                    update_info["busy"] = False
                    if it[2][0] == "ok":
                        emit("SYS", f"Updated to version {it[2][1]} - restarting")
                        messagebox.showinfo("Update", f"Updated to version {it[2][1]}. The hub restarts now.")
                        restart_hub(root)
                    else:
                        emit("SYS", f"Update failed: {it[2][1]}")
                        messagebox.showerror("Update failed", it[2][1] + "\n\nThe old version is still in place.")
                else:
                    history.append(it)
                    del history[:-5000]
                    render(it)
                    added = True
        except queue.Empty:
            pass
        if added and follow:
            box.see("end")
        lat = update_info["latest"]
        if (lat and lat["label"]) != upd_shown["v"]:
            upd_shown["v"] = lat and lat["label"]
            if lat:
                upd_b.config(text=f"\u2b06 Update {lat['label']}", state="normal")
                upd_b.pack(side="right", padx=2)
            else:
                upd_b.pack_forget()
        update_toggles()
        txt = hub.status_text()
        if status_bar.cget("text") != txt:
            status_bar.config(text=txt)
        cur = hub.udp.peer if hub.udp is not None else hub.default_peer
        curtxt = f"{cur[0]}:{cur[1]}" if cur else ""
        if curtxt != peer_shown["v"] and not peer_editing():
            peer_var.set(curtxt)
            peer_shown["v"] = curtxt
        gps = hub.status.get("G") or {}
        satkey = (gps.get("SAT"), bool(gps.get("SFIX")))
        if batt_state["sat"] != satkey:
            batt_state["sat"] = satkey
            draw_sats(*satkey)
        br = hub.ble_rssi
        blekey = (None, False) if br is None else (br[0], time.monotonic() - br[1] >= 30)
        if batt_state["ble"] != blekey:
            batt_state["ble"] = blekey
            draw_ble(*blekey)
        pct = (hub.status.get("I") or {}).get("BATP")
        if batt_state["pct"] != pct:
            batt_state["pct"] = pct
            draw_battery(pct)
        u = hub.udp
        if u is not None and u.last_rx is not None:
            age = int(time.monotonic() - u.last_rx)
            con = " + NET console" if hub.console_writer else ""
            wd_lbl.config(text=f"UDP {age}s ago ({u.rx_count} pkts){con}",
                          foreground="#0a7d28" if age < 120 else "#b36b00")
        elif hub.console_writer:
            wd_lbl.config(text="NET console only", foreground="#b36b00")
        root.after(100, poll)

    def hub_thread():
        try:
            asyncio.run(hub.run())
        except Exception as e:
            hub.loop = None                  # the loop is gone: Scan / Connect must not use it any more
            if isinstance(e, OSError):
                emit("SYS", f"Hub could not start: {e} - is another hub window still running "
                            f"(UDP port {hub.args.udp_port} / NET console port {hub.args.console_port})? "
                            "Close it and start the hub again.")
            else:
                emit("SYS", f"Hub stopped: {e!r}")

    threading.Thread(target=hub_thread, daemon=True).start()
    if cfg.get("check_updates", True):
        threading.Thread(target=update_loop, daemon=True).start()
    poll()
    do_scan_later = lambda: do_scan()
    root.after(800, do_scan_later)          # list nodes nearby right away
    if cfg.get("address") and cfg.get("autoconnect", True):
        root.after(900, do_connect)         # reconnect to last node
    root.mainloop()


# ---- USB serial console window (optional, needs pyserial) -------------------------------------------------
# Talks to the node over its USB serial port (COM / ttyACM): a plain terminal, independent of the BLE link.
# The firmware reads lines that start with "--" (command), ":" (message) or "{" (JSON), ends them at CR/LF and
# echoes every received character itself, so there is no local echo. It prints --help, --info, debug output
# etc. on USB only - that is what this window shows.
SERIAL_BAUDS = ("115200", "9600", "19200", "38400", "57600", "230400", "460800", "921600")  # never 1200: the
# nRF52 bootloader treats opening the port at 1200 baud as "reboot into DFU"
SERIAL_MAX_LINES = 5000


def list_serial_ports():
    """[(device, label)] of the serial ports, USB devices first, Bluetooth serial profiles left out."""
    from serial.tools import list_ports
    found = []
    for p in list_ports.comports():
        if "BTHENUM" in (p.hwid or "").upper():
            continue
        found.append((0 if p.vid else 1, p.device, f"{p.device} - {p.description}"))
    found.sort()
    return [(dev, label) for _, dev, label in found]


class SerialLink:
    """One open serial port plus a reader thread. Items for the GUI land in `q`:
    ("line", time, text) for every received line, ("lost", time, reason) when the port vanishes."""

    def __init__(self):
        self.q = queue.Queue()
        self.ser = None
        self.port = None
        self._stop = threading.Event()
        self._thread = None

    @property
    def is_open(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def open(self, port: str, baud: int):
        import serial
        self.close()
        # DTR/RTS stay at pyserial's defaults (asserted): the nRF52 firmware only talks while DTR is set,
        # and with both asserted a classic ESP32 auto-reset circuit does not reset the board either.
        ser = serial.Serial(port, baud, timeout=0.2, write_timeout=2)
        self.ser, self.port = ser, port
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, args=(ser,), daemon=True)
        self._thread.start()

    def close(self):
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None and t is not threading.current_thread():
            t.join(1.0)
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None

    def write(self, text: str):
        if not self.is_open:
            raise OSError("port not open")
        # LF only: the firmware ends the line at CR or LF and drops a second terminator
        self.ser.write((text + "\n").encode("utf-8", "replace"))

    def _run(self, ser):
        import codecs
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        buf, last = "", time.monotonic()
        try:
            while not self._stop.is_set():
                data = ser.read(ser.in_waiting or 1)
                if data:
                    buf += dec.decode(data).replace("\r", "")
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        self.q.put(("line", time.strftime("%H:%M:%S"), line))
                    last = time.monotonic()
                elif buf and time.monotonic() - last > 0.3:   # output without a newline (e.g. the echo)
                    self.q.put(("line", time.strftime("%H:%M:%S"), buf))
                    buf = ""
        except Exception as e:
            if not self._stop.is_set():
                self.q.put(("lost", time.strftime("%H:%M:%S"), str(e) or repr(e)))
        finally:
            try:
                ser.close()
            except Exception:
                pass


# ---- update check and one-click update ----------------------------------------------------------------
# Looks at the latest GitHub release of the hub (channel "stable") or, for a hub that comes from the dev
# branch, at the newest commit of dev (channel "dev"). "Install" downloads it (zip), replaces the program
# files in the hub's folder (hub_config.json is kept), installs changed requirements and restarts the hub.
# A git checkout is never touched (update it with git pull).
# The channel is "dev" if hub_config.json says update_channel "dev", the folder is a git checkout on the
# dev branch, or the installer / updater left a marker (.update_state.json) for dev.
APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(APP_DIR, ".update_state.json")
DEV_API = "https://api.github.com/repos/DH1FR/MeshComUDPBluetoothHub"
DEV_RAW = "https://raw.githubusercontent.com/DH1FR/MeshComUDPBluetoothHub/dev/hub.py"
update_info = {"latest": None, "checked": None, "error": None, "busy": False, "checking": False,
               "channel": None, "cfg": {}}   # shared with the GUI


def read_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(**kw):
    st = read_state()
    st.update(kw)
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f)
    except OSError:
        pass


def git_head():
    """(branch, commit) of a git checkout, (None, None) otherwise."""
    if not os.path.exists(os.path.join(APP_DIR, ".git")):
        return None, None
    import subprocess

    def git(*a):
        r = subprocess.run(["git", "-C", APP_DIR] + list(a), capture_output=True, text=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.stdout.strip() if r.returncode == 0 else None
    try:
        return git("rev-parse", "--abbrev-ref", "HEAD"), git("rev-parse", "HEAD")
    except Exception:
        return None, None


def update_channel(cfg=None) -> str:
    ch = (cfg or {}).get("update_channel")
    if ch in ("stable", "dev"):
        return ch
    if git_head()[0] == "dev" or read_state().get("channel") == "dev":
        return "dev"
    return "stable"


def version_text() -> str:
    """The version for display: "1.0.1", or "1.0.1-dev" when this hub comes from the dev branch."""
    if update_info["channel"] is None:
        update_info["channel"] = update_channel(update_info["cfg"])
    return __version__ + ("-dev" if update_info["channel"] == "dev" else "")


def http_get(url: str) -> bytes:
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": f"MeshComHub/{__version__}",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read()


def parse_version(text):
    m = re.match(r"v?(\d+)\.(\d+)\.(\d+)", str(text).strip())
    return tuple(int(x) for x in m.groups()) if m else None


def check_update(channel="stable"):
    """Ask GitHub for something newer than this hub. Returns {"version", "label", "notes", "zip", "url",
    "channel", "sha"} or None. Raises on network errors."""
    if channel == "dev":
        return check_dev()
    data = json.loads(http_get(RELEASE_API).decode("utf-8"))
    latest, mine = parse_version(data.get("tag_name", "")), parse_version(__version__)
    if latest is None or mine is None or latest <= mine:
        return None
    ver = ".".join(map(str, latest))
    return {"version": ver, "label": ver, "notes": (data.get("body") or "").strip(),
            "zip": data.get("zipball_url"), "url": data.get("html_url") or RELEASES_URL,
            "channel": "stable", "sha": None}


def check_dev():
    """Newest commit of the dev branch, if it is ahead of this hub (higher version, or - when the commit of
    this hub is known - GitHub says dev is ahead of it)."""
    import urllib.error
    head = json.loads(http_get(f"{DEV_API}/commits/dev").decode("utf-8"))
    sha = head["sha"]
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', http_get(DEV_RAW).decode("utf-8", "replace"), re.M)
    rver, mine = (parse_version(m.group(1)) if m else None), parse_version(__version__)
    local = git_head()[1] or read_state().get("sha")
    newer = bool(rver and mine and rver > mine)
    if not newer and local and local != sha:
        try:
            cmp = json.loads(http_get(f"{DEV_API}/compare/{local}...{sha}").decode("utf-8"))
            newer = cmp.get("status") == "ahead"
        except urllib.error.HTTPError:        # 404: the local commit is not on GitHub (unpushed work)
            newer = False
    if not newer:
        return None
    ver = ".".join(map(str, rver)) if rver else __version__
    return {"version": ver, "label": f"{ver}-dev ({sha[:7]})", "channel": "dev", "sha": sha,
            "notes": (head.get("commit", {}).get("message") or "").strip(),
            "zip": f"{DEV_API}/zipball/{sha}", "url": GITHUB_URL + "/tree/dev"}


def run_update_check():
    """Check once and store the result in update_info (never raises)."""
    update_info["checking"] = True
    try:
        update_info["channel"] = ch = update_channel(update_info["cfg"])
        update_info["latest"] = check_update(ch)
        update_info["error"] = None
    except Exception as e:
        update_info["error"] = str(e)
    update_info["checked"] = time.time()
    update_info["checking"] = False


def check_update_now():
    """Manual check (About window); does nothing while a check is running."""
    if not update_info["checking"]:
        update_info["checking"] = True        # set here so the window shows it at once
        threading.Thread(target=run_update_check, daemon=True).start()


def update_loop():
    while True:
        run_update_check()
        time.sleep(UPDATE_CHECK_EVERY)


def can_self_update():
    """None if the hub may replace its own files, else the reason why not."""
    if os.path.exists(os.path.join(APP_DIR, ".git")):
        return "This hub runs from a git checkout - update it with 'git pull'."
    if not os.access(APP_DIR, os.W_OK):
        return f"No write access to {APP_DIR}."
    return None


def install_update(info, log):
    """Download the release and replace the program files. Returns the new version; raises on any problem
    (the old files are restored if copying fails half way)."""
    import shutil
    import tempfile
    import urllib.request
    import zipfile
    why = can_self_update()
    if why:
        raise RuntimeError(why)
    tmp = tempfile.mkdtemp(prefix="meshcomhub-update-")
    try:
        log(f"Downloading version {info['version']} ...")
        req = urllib.request.Request(info["zip"], headers={"User-Agent": f"MeshComHub/{__version__}"})
        zpath = os.path.join(tmp, "release.zip")
        with urllib.request.urlopen(req, timeout=30) as r, open(zpath, "wb") as f:
            total = 0
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > 50 * 1024 * 1024:
                    raise RuntimeError("Download is unexpectedly large - aborted.")
                f.write(chunk)
        src = os.path.join(tmp, "src")
        with zipfile.ZipFile(zpath) as z:
            z.extractall(src)               # zipfile drops absolute paths and ".." parts
        tops = [d for d in os.listdir(src) if os.path.isdir(os.path.join(src, d))]
        root = os.path.join(src, tops[0]) if len(tops) == 1 else src
        new_hub = os.path.join(root, "hub.py")
        if not os.path.isfile(new_hub):
            raise RuntimeError("The download does not contain hub.py.")
        import py_compile
        py_compile.compile(new_hub, cfile=os.path.join(tmp, "check.pyc"), doraise=True)
        m = re.search(r'^__version__\s*=\s*"([^"]+)"', open(new_hub, encoding="utf-8").read(), re.M)
        if not m or (parse_version(m.group(1)) != parse_version(info["version"]) if info.get("channel") != "dev"
                     else parse_version(m.group(1)) is None):
            raise RuntimeError("The downloaded hub.py does not match the release version.")

        keep = {"hub_config.json", ".git", "__pycache__", ".update_backup", ".update_state.json"}
        files = []
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d not in keep]
            rel = os.path.relpath(dp, root)
            for fn in fns:
                r = os.path.normpath(os.path.join(rel, fn))
                if fn not in keep and not fn.endswith(".pyc"):
                    files.append(r)
        files.sort(key=lambda r: r == "hub.py")           # hub.py last
        req_old = os.path.join(APP_DIR, "requirements.txt")
        old_req = open(req_old, encoding="utf-8").read() if os.path.isfile(req_old) else ""
        backup = os.path.join(tmp, "backup")
        done = []
        try:
            for r in files:
                dst = os.path.join(APP_DIR, r)
                if os.path.isfile(dst):
                    os.makedirs(os.path.dirname(os.path.join(backup, r)), exist_ok=True)
                    shutil.copy2(dst, os.path.join(backup, r))
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(os.path.join(root, r), dst)
                done.append(r)
        except Exception:
            for r in done:                                  # put the old state back
                b = os.path.join(backup, r)
                if os.path.isfile(b):
                    shutil.copy2(b, os.path.join(APP_DIR, r))
            raise
        write_state(channel=info.get("channel", "stable"), sha=info.get("sha"))
        log(f"{len(files)} files updated.")
        new_req = open(req_old, encoding="utf-8").read() if os.path.isfile(req_old) else ""
        if new_req != old_req:
            log("Installing changed requirements ...")
            cmd = [sys.executable, "-m", "pip", "install", "-r", req_old]
            if sys.executable.lower().endswith("pythonw.exe"):
                cmd[0] = sys.executable[:-len("pythonw.exe")] + "python.exe"
            import subprocess
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=600,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if res.returncode != 0:
                log("pip install failed - run it by hand: pip install -r requirements.txt\n" + res.stderr[-400:])
        return info["version"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def restart_hub(root):
    """Start a fresh hub (same arguments) after this one has released its ports, then quit."""
    import subprocess
    args = [sys.executable, os.path.join(APP_DIR, "hub.py")] + sys.argv[1:]
    code = "import subprocess,sys,time;time.sleep(3);subprocess.Popen(sys.argv[1:])"
    kw = {"cwd": APP_DIR}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200       # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([sys.executable, "-c", code] + args, **kw)
    try:
        root.destroy()
    finally:
        os._exit(0)


_about_win = None


def open_about_window(root, on_update=None):
    """Open (or raise) the About window: version, download, links and the coffee donation."""
    global _about_win
    import tkinter as tk
    import webbrowser
    from tkinter import ttk
    if _about_win is not None and _about_win.winfo_exists():
        _about_win.deiconify()
        _about_win.lift()
        return
    win = _about_win = tk.Toplevel(root)
    win.title("About - MeshCom UDP Bluetooth Hub")
    win.resizable(False, False)
    win.transient(root)
    wrap = 400
    body = ttk.Frame(win, padding=(24, 18))
    body.pack(fill="both", expand=True)

    def label(text, font=None, pady=(0, 0), fg=None):
        tk.Label(body, text=text, font=font, fg=fg, wraplength=wrap, justify="center",
                 bg=str(win.cget("bg"))).pack(pady=pady)

    def link(text, url):
        b = tk.Label(body, text=text, fg="#0b5cad", cursor="hand2", font=("Segoe UI", 10, "underline"),
                     bg=str(win.cget("bg")))
        b.pack(pady=1)
        b.bind("<Button-1>", lambda _e: webbrowser.open(url))

    label("MeshCom UDP Bluetooth Hub", ("Segoe UI", 15, "bold"))
    label("BLE ↔ ext-UDP bridge for MeshcomWebDesk", ("Segoe UI", 10), fg="#555555")
    label(f"Version {version_text()}", ("Segoe UI", 11, "bold"), pady=(8, 0))
    label(f"Build {BUILD_DATE}", ("Segoe UI", 9), fg="#777777")
    upd_lbl = tk.Label(body, font=("Segoe UI", 9), wraplength=wrap, bg=str(win.cget("bg")))
    upd_lbl.pack(pady=(4, 0))
    upd_btn = ttk.Button(body, text="Install update", command=lambda: on_update and on_update())
    chk_btn = ttk.Button(body, text="Check for updates", command=check_update_now)

    def refresh_upd():
        if not win.winfo_exists():
            return
        lat = update_info["latest"]
        busy = update_info["checking"]
        chk_btn.state(["disabled"] if busy else ["!disabled"])
        when = "" if update_info["checked"] is None else time.strftime(" (checked %H:%M)",
                                                                       time.localtime(update_info["checked"]))
        if busy:
            upd_lbl.config(text="Checking for updates ...", fg="#777777", font=("Segoe UI", 9))
        elif update_info["error"] and not lat:
            upd_lbl.config(text="Update check failed (no internet?)", fg="#b36b00", font=("Segoe UI", 9))
        elif lat:
            upd_lbl.config(text=f"Version {lat['label']} is available", fg="#2e7d32",
                           font=("Segoe UI", 9, "bold"))
        elif update_info["checked"] is None:
            upd_lbl.config(text="Not checked yet", fg="#777777", font=("Segoe UI", 9))
        else:
            upd_lbl.config(text="You have the latest version" + when, fg="#777777", font=("Segoe UI", 9))
        if lat and on_update:
            if not upd_btn.winfo_ismapped():
                upd_btn.pack(pady=(4, 0), after=upd_lbl)
        elif upd_btn.winfo_ismapped():
            upd_btn.pack_forget()
        win.after(500, refresh_upd)

    chk_btn.pack(pady=(4, 0))
    refresh_upd()
    ttk.Separator(body).pack(fill="x", pady=10)
    label("Connects a MeshCom node over Bluetooth LE and presents it to MeshcomWebDesk "
          "as a node with the ext-UDP interface and the NET console.", ("Segoe UI", 10))
    label("© Ralf Altenbrand (DH1FR)  ·  dh1fr@darc.de", ("Segoe UI", 10), pady=(8, 0))
    label("Free for licensed radio amateurs, use at your own risk (see LICENSE).",
          ("Segoe UI", 9), fg="#777777")
    ttk.Separator(body).pack(fill="x", pady=10)
    link("⬇ Download the latest release", RELEASES_URL)
    link("GitHub repository", GITHUB_URL)
    link("MeshcomWebDesk", WEBDESK_URL)
    link("MeshCom project", MESHCOM_URL)
    ttk.Separator(body).pack(fill="x", pady=10)
    label("💛 Do you like my work? Buy me a coffee!", ("Segoe UI", 10, "bold"))
    tk.Button(body, text="PayPal · paypal.me/DH1FR", bg="#003087", fg="white", activebackground="#00206a",
              activeforeground="white", relief="flat", padx=14, pady=4, cursor="hand2",
              command=lambda: webbrowser.open(PAYPAL_URL)).pack(pady=(6, 0))
    ttk.Button(body, text="Close", command=win.destroy).pack(pady=(14, 0))
    win.update_idletasks()
    x = root.winfo_rootx() + max(0, (root.winfo_width() - win.winfo_width()) // 2)
    y = root.winfo_rooty() + max(0, (root.winfo_height() - win.winfo_height()) // 3)
    win.geometry(f"+{x}+{y}")


_serial_win = None


def open_serial_window(root, cfg: dict):
    """Open (or raise) the USB serial console window."""
    global _serial_win
    try:
        import serial  # noqa: F401
        from serial.tools import list_ports  # noqa: F401
    except ImportError:
        from tkinter import messagebox
        messagebox.showinfo("USB serial console", "The serial console needs the pyserial package:\n\n"
                            "    pip install pyserial\n\nThen restart the hub.")
        return
    if _serial_win is not None and _serial_win.alive():
        _serial_win.win.deiconify()
        _serial_win.win.lift()
        return
    _serial_win = SerialWindow(root, cfg)


# colour rules for the node's USB output: first match wins (tag, regex); the colours are set in SerialWindow
SERIAL_COLOUR_RULES = (
    ("err", re.compile(r"\[(ERR|ERROR|FAIL)[^\]]*\]|\b(error|failed|failure|panic|assert\w*|fatal|exception)\b", re.I)),
    ("warn", re.compile(r"\[MC-WARN\]|\b(warn(ing)?|timeout|timed out|suppressed|retry|retries)\b", re.I)),
    ("cmd", re.compile(r"^\s*--\S")),                                        # echo of a typed command
    ("rx", re.compile(r"\bRX\b|\[RX\]|\bRX-", re.I)),
    ("tx", re.compile(r"\bTX\b|\[TX\]|\bTX-", re.I)),
    ("pos", re.compile(r"\[POS[A-Z]*\]|\bPOSINFO\b|\bGPS\b|\bSATS?\b", re.I)),
    ("mh", re.compile(r"\[(MH|NBR|MESH\w*|PATH|TOPO)\]", re.I)),
    ("dbg", re.compile(r"\[(MC-DBG|INSTR[-\w]*|BATTPROBE|DISP|TFT|ANALOG)\]", re.I)),
)


# structured log lines of firmware 4.41 and newer: "~1 <uptime> <number> <E|W|I|D> <area>.<event> name=value ..."
SERIAL_LOG_LINE = re.compile(r"^\s*~1 [\d.]+ \d+ ([EWID]) ([a-z0-9_]+)\.([a-z0-9_]*)")
SERIAL_AREA_COLOURS = {"rx": "rx", "tx": "tx", "gps": "pos", "pos": "pos", "nbr": "mh", "hey": "mh"}


def serial_tag(text: str):
    m = SERIAL_LOG_LINE.match(text)
    if m:  # level and event decide; words inside a quoted message text must not colour the line
        level, area, event = m.groups()
        if level != "I":
            return {"E": "err", "W": "warn", "D": "dbg"}[level]
        return SERIAL_AREA_COLOURS.get(area) or (event if event in ("rx", "tx") else None)
    for tag, rx in SERIAL_COLOUR_RULES:
        if rx.search(text):
            return tag
    return None


class SerialWindow:
    def __init__(self, root, cfg: dict):
        import tkinter as tk
        from tkinter import ttk, scrolledtext
        self.tk, self.cfg = tk, cfg
        self.link = SerialLink()
        self.history = []            # (time, kind, text); kind "line" (from the node) or "sys"
        self.want_open = False       # the user opened the port (auto-reconnect only then)
        self.last_try = 0.0
        self.state_txt = None

        self.win = win = tk.Toplevel(root)
        win.title("MeshCom node - USB serial console")
        win.geometry(f"{min(960, win.winfo_screenwidth() - 60)}x520")
        win.protocol("WM_DELETE_WINDOW", self.on_close)

        top = ttk.Frame(win, padding=4)
        top.pack(fill="x")
        ttk.Label(top, text="Port:").pack(side="left")
        self.port_cb = ttk.Combobox(top, width=40)
        self.port_cb.pack(side="left", padx=4)
        ttk.Button(top, text="Refresh", width=8, command=self.refresh_ports).pack(side="left")
        ttk.Label(top, text="Baud:").pack(side="left", padx=(10, 2))
        self.baud_cb = ttk.Combobox(top, width=8, state="readonly", values=SERIAL_BAUDS)
        self.baud_cb.set(str(cfg.get("com_baud", 115200)) if str(cfg.get("com_baud", 115200)) in SERIAL_BAUDS
                         else "115200")
        self.baud_cb.pack(side="left")
        self.open_btn = ttk.Button(top, text="Open", width=8, command=self.toggle_open)
        self.open_btn.pack(side="left", padx=8)
        self.state_lbl = ttk.Label(top, text="closed", foreground="#b00020")
        self.state_lbl.pack(side="left")

        opts = ttk.Frame(win, padding=(4, 0))
        opts.pack(fill="x")
        self.v_scroll = tk.BooleanVar(value=True)
        self.v_time = tk.BooleanVar(value=True)
        self.v_prefix = tk.BooleanVar(value=cfg.get("com_prefix", True))
        self.v_reconnect = tk.BooleanVar(value=cfg.get("com_reconnect", True))
        self.v_pause = tk.BooleanVar(value=False)
        self.v_colour = tk.BooleanVar(value=cfg.get("com_colour", True))
        for text, var in (("Autoscroll", self.v_scroll), ("Time", self.v_time), ("Pause", self.v_pause)):
            tk.Checkbutton(opts, text=text, variable=var).pack(side="left")
        tk.Checkbutton(opts, text="Colour", variable=self.v_colour,
                       command=lambda: (self.save_opts(), self.refilter())).pack(side="left", padx=(8, 0))
        tk.Checkbutton(opts, text="Add '--' to commands", variable=self.v_prefix,
                       command=self.save_opts).pack(side="left", padx=(8, 0))
        tk.Checkbutton(opts, text="Reconnect", variable=self.v_reconnect,
                       command=self.save_opts).pack(side="left")
        ttk.Button(opts, text="Clear", width=6, command=self.clear).pack(side="right", padx=2)
        ttk.Button(opts, text="Save log...", command=self.save_log).pack(side="right", padx=2)
        self.v_filter = tk.StringVar()
        ttk.Entry(opts, textvariable=self.v_filter, width=20).pack(side="right", padx=2)
        ttk.Label(opts, text="Filter:").pack(side="right")

        cmdbar = ttk.Frame(win, padding=4)
        cmdbar.pack(side="bottom", fill="x")
        ttk.Label(cmdbar, text="Command:").pack(side="left")
        self.v_cmd = tk.StringVar()
        entry = ttk.Entry(cmdbar, textvariable=self.v_cmd)
        entry.pack(side="left", fill="x", expand=True, padx=4)
        entry.bind("<Return>", self.send)
        self.hist = CmdHistory(entry, self.v_cmd, cfg, "com_history")
        ttk.Button(cmdbar, text="Send", command=self.send).pack(side="left")
        self.entry = entry

        self.box = scrolledtext.ScrolledText(win, font=("Consolas", 10), wrap="none", state="disabled")
        self.box.pack(fill="both", expand=True)
        self.box.tag_config("sys", foreground="#b36b00")
        self.box.tag_config("time", foreground="#999999")
        # node output colours (switch off with the "Colour" check box)
        for tag, kw in (("err", {"foreground": "#c62828", "font": ("Consolas", 10, "bold")}),
                        ("warn", {"foreground": "#b36b00"}),
                        ("cmd", {"foreground": "#00838f", "font": ("Consolas", 10, "bold")}),
                        ("rx", {"foreground": "#0a7d28"}),
                        ("tx", {"foreground": "#0b5cad"}),
                        ("pos", {"foreground": "#c2185b"}),
                        ("mh", {"foreground": "#8a4fb3"}),
                        ("dbg", {"foreground": "#8a8a8a"})):
            self.box.tag_config(tag, **kw)

        for v in (self.v_time, self.v_filter, self.v_pause):
            v.trace_add("write", lambda *_: self.refilter())
        self.refresh_ports()
        entry.focus_set()
        self.poll()

    def alive(self) -> bool:
        try:
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    # ---- port handling
    def refresh_ports(self):
        try:
            ports = list_serial_ports()
        except Exception as e:
            self.sys(f"cannot list serial ports: {e}")
            ports = []
        self.port_cb["values"] = [label for _, label in ports]
        cur = self.port_cb.get().split(" - ")[0].strip() or self.cfg.get("com_port", "")
        match = next((label for dev, label in ports if dev == cur), None)
        if match:
            self.port_cb.set(match)
        elif cur and not self.port_cb.get():
            self.port_cb.set(cur)
        elif not self.port_cb.get() and ports:
            self.port_cb.set(ports[0][1])

    def port_name(self) -> str:
        return self.port_cb.get().split(" - ")[0].strip()

    def toggle_open(self):
        if self.link.is_open or self.want_open:
            self.want_open = False
            self.link.close()
            self.sys(f"{self.link.port or 'port'} closed")
            return
        port = self.port_name()
        if not port:
            self.sys("choose a port first")
            return
        if self.try_open(port, verbose=True):
            self.want_open = True
            self.cfg.update(com_port=port, com_baud=int(self.baud_cb.get()))
            save_config(self.cfg)

    def try_open(self, port: str, verbose: bool) -> bool:
        try:
            self.link.open(port, int(self.baud_cb.get()))
        except Exception as e:
            if verbose:
                msg = str(e)
                hint = ""
                if any(s in msg.lower() for s in ("permission", "denied", "zugriff", "busy", "(13")):
                    hint = " - in use by another program (terminal, flasher, Arduino monitor)? On Linux: user needs group 'dialout'."
                self.sys(f"cannot open {port}: {msg}{hint}")
            return False
        self.sys(f"{port} open at {self.baud_cb.get()} baud")
        return True

    def save_opts(self):
        self.cfg.update(com_prefix=self.v_prefix.get(), com_reconnect=self.v_reconnect.get(),
                        com_colour=self.v_colour.get())
        save_config(self.cfg)

    # ---- input
    def send(self, _e=None):
        text = self.v_cmd.get().strip()
        if not text:
            return
        if self.v_prefix.get() and text[0] not in "-:{":
            text = "--" + text
        if not self.link.is_open:
            self.sys("port not open - nothing sent")
            return
        try:
            self.link.write(text)
        except Exception as e:
            self.sys(f"send failed: {e}")
            return
        self.hist.add(text)
        self.v_cmd.set("")

    # ---- output
    def sys(self, text: str):
        self.add(("sys", time.strftime("%H:%M:%S"), text))

    def add(self, item):
        self.history.append(item)
        del self.history[:-SERIAL_MAX_LINES]
        if not self.v_pause.get():
            follow = self.at_bottom()
            self.render([item])
            self.finish_render(follow)

    def at_bottom(self) -> bool:
        return self.box.yview()[1] >= 0.999

    def visible(self, item) -> bool:
        flt = self.v_filter.get().strip().lower()
        return item[0] == "sys" or not flt or flt in item[2].lower()

    def render(self, items):
        box = self.box
        box.config(state="normal")
        for kind, ts, text in items:
            if not self.visible((kind, ts, text)):
                continue
            if self.v_time.get():
                box.insert("end", ts + " ", "time")
            tag = "sys" if kind == "sys" else (serial_tag(text) if self.v_colour.get() else None)
            box.insert("end", text + "\n", tag or ())
        box.config(state="disabled")

    def finish_render(self, follow=True):
        n = int(self.box.index("end-1c").split(".")[0])
        if n > SERIAL_MAX_LINES:
            self.box.config(state="normal")
            self.box.delete("1.0", f"{n - SERIAL_MAX_LINES + 1}.0")
            self.box.config(state="disabled")
        if self.v_scroll.get() and follow:       # scrolled up = reading: do not pull the view away
            self.box.see("end")

    def refilter(self):
        if self.v_pause.get():
            return
        self.box.config(state="normal")
        self.box.delete("1.0", "end")
        self.box.config(state="disabled")
        self.render(self.history)
        self.finish_render()

    def clear(self):
        self.history.clear()
        self.refilter()

    def save_log(self):
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(parent=self.win, defaultextension=".txt",
                                            initialfile=time.strftime("node-serial-%Y%m%d-%H%M%S.txt"))
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                for kind, ts, text in self.history:
                    f.write(f"{ts} {text}\n")
        except OSError as e:
            self.sys(f"cannot save log: {e}")

    def poll(self):
        if not self.alive():
            return
        new = []
        try:
            while len(new) < 500:                       # keep the window responsive during a debug flood
                kind, ts, text = self.link.q.get_nowait()
                if kind == "lost":
                    new.append(("sys", ts, f"connection lost: {text}"))
                else:
                    new.append((kind, ts, text))
        except queue.Empty:
            pass
        if new:
            self.history.extend(new)
            del self.history[:-SERIAL_MAX_LINES]
            if not self.v_pause.get():
                follow = self.at_bottom()
                self.render(new)
                self.finish_render(follow)
        # the node reboots / the cable is replugged: the port comes back, so try again every 2 s
        if (self.want_open and not self.link.is_open and self.v_reconnect.get()
                and time.monotonic() - self.last_try > 2.0):
            self.last_try = time.monotonic()
            self.try_open(self.port_name() or self.link.port or "", verbose=False)
        is_open = self.link.is_open
        txt = f"open ({self.link.port})" if is_open else ("reconnecting..." if self.want_open and
                                                          self.v_reconnect.get() else "closed")
        if txt != self.state_txt:
            self.state_txt = txt
            self.state_lbl.config(text=txt, foreground="#0a7d28" if is_open else "#b00020")
            self.open_btn.config(text="Close" if (is_open or self.want_open) else "Open")
        self.win.after(100, self.poll)

    def on_close(self):
        self.want_open = False
        self.link.close()
        self.win.destroy()


# ---- node settings dialog + XML import/export -------------------------------------------------------------
# One row per setting: (section, key, label, kind, source in the node's BLE status frames, console command).
# The command is sent to the node as "--cmd value"; a bool is sent as on/off. Settings are only sent when
# they differ from what the node reports, and an empty field is never sent.
NODE_FIELDS = [
    ("Identity", "call", "Callsign", "call", ("I", "CALL"), "--setcall"),
    ("Identity", "name", "Name", "text", ("SA", "NAME"), "--setname"),
    ("Identity", "atxt", "APRS comment", "text", ("SA", "ATXT"), "--atxt"),
    ("Identity", "symid", "APRS symbol table", "symtab", ("SA", "SYMID"), "--symid"),
    ("Identity", "symcd", "APRS symbol code", "symcode", ("SA", "SYMCD"), "--symcd"),
    ("Identity", "asym", "APRS symbol mode (GPS)", "autosym", ("SN1", "ASYM"), "--gps"),
    ("Identity", "groups", "Groups (a;b;c, max 6)", "groups", None, "--setgrc"),
    ("Position", "lat", "Latitude (deg)", "lat", ("G", "LAT"), "--setlat"),
    ("Position", "lon", "Longitude (deg)", "lon", ("G", "LON"), "--setlon"),
    ("Position", "alt", "Altitude (m)", "alt", ("G", "ALT"), "--setalt"),
    ("Radio / mesh", "txpower", "TX power (dBm)", "txp", ("SN", "TXP"), "--txpower"),
    ("Radio / mesh", "utcoff", "UTC offset (h)", "float", ("SN", "UTCOF"), "--utcoff"),
    ("Radio / mesh", "maxhop", "Max hop", "hop", ("SN1", "MHOP"), "--maxhop"),
    ("Radio / mesh", "gateway", "Gateway", "bool", ("SN", "GW"), "--gateway"),
    ("Radio / mesh", "mesh", "Mesh", "bool", ("SN", "MSH"), "--mesh"),
    ("Radio / mesh", "via", "Via", "bool", ("SN1", "VIA"), "--via"),
    ("Switches", "gps", "GPS", "bool", ("SN", "GPS"), "--gps"),
    ("Switches", "track", "Track", "bool", ("SN", "TRACK"), "--track"),
    ("Switches", "display", "Display", "bool", None, "--display"),
    ("Switches", "beep", "Beeper (T114, newer firmware)", "bool", ("SN1", "BEEP"), "--beep"),
    ("Switches", "msgwake", "Message wake (newer firmware)", "bool", ("SN1", "MWAKE"), "--msgwake"),
    # WiFi (nodes with WiFi, e.g. ESP32 boards). Values come from the node's "--wifiset" answer (SW/S2 frames),
    # SN (WS) and SN1 (WSPWD); SSID/PW/--passwd are never reported back. The ORDER matters (checked against
    # the firmware): "--extudp on" is refused until an ext-UDP IP is set, "--webserver on" until an SSID is set.
    ("WiFi", "ssid", "WiFi name (SSID)", "ssid", ("SW", "SSID"), "--setssid"),
    ("WiFi", "wifipwd", "WiFi password", "pwd", None, "--setpwd"),
    ("WiFi", "ownip", "Fixed IP (empty = DHCP)", "ip", ("S2", "OWNIP"), "--setownip"),
    ("WiFi", "owngw", "Gateway", "ip", ("S2", "OWNGW"), "--setowngw"),
    ("WiFi", "ownms", "Subnet mask", "ip", ("S2", "OWNMS"), "--setownms"),
    ("WiFi", "extudpip", "Ext. UDP target IP (hub PC)", "ip", ("S2", "EUDPIP"), "--extudpip"),
    ("WiFi", "extudp", "Ext. UDP", "bool", ("S2", "EUDP"), "--extudp"),
    ("WiFi", "passwd", "Remote/console password (--passwd)", "rmpass", None, "--passwd"),
    ("WiFi", "webpwd", "Web server password", "secret", ("SN1", "WSPWD"), "--webpwd"),
    ("WiFi", "webserver", "Web server", "bool", ("SN", "WS"), "--webserver"),
]
# hub-side settings (hub_config.json), not sent to the node: key, label, kind, config key
HUB_FIELDS = [
    ("pin", "BLE PIN", "int", "pin"),
    ("udp_port", "Hub UDP port", "port", "udp_port"),
    ("peer", "WebDesk (IP:port)", "peer", "peer"),
    ("console_host", "NET console host", "text", "console_host"),
    ("console_port", "NET console port (0 = off)", "port0", "console_port"),
]
REBOOT_CMDS = ("--setssid", "--setpwd", "--setownip", "--setowngw", "--setownms", "--setcall")
CONFIG_TAG = "meshcom-node-config"
# APRS symbols to pick from (the field also accepts any single character typed by hand)
APRS_TABLES = ["/ - Primary table", "\\ - Alternate table"]
APRS_SYMBOLS = {
    "/": [("#", "Digipeater"), ("&", "Gateway"), ("-", "House / QTH"), (">", "Car"), ("[", "Person / hiker"),
          ("<", "Motorcycle"), ("b", "Bicycle"), ("k", "Truck"), ("u", "Bus"), ("v", "Van"), ("j", "Jeep"),
          ("R", "Recreational vehicle"), ("Y", "Yacht"), ("s", "Ship"), ("a", "Ambulance"), ("f", "Fire truck"),
          ("'", "Small aircraft"), ("^", "Large aircraft"), ("X", "Helicopter"), ("O", "Balloon"),
          ("_", "Weather station"), ("r", "Antenna"), ("y", "Yagi at QTH"), ("`", "Dish antenna"),
          ("n", "Node"), ("I", "TCP/IP station"), ("?", "Server / file server"), ("$", "Phone"),
          ("h", "Hospital"), ("P", "Police"), (":", "Fire"), ("K", "School"), ("H", "Hotel"),
          (";", "Campground"), ("=", "Railroad engine"), ("e", "Horse"), ("g", "Glider"), ("/", "Red dot")],
    "\\": [("#", "Digipeater (green star)"), ("&", "Gateway (diamond)"), ("-", "House (HF)"), (">", "Car (overlay)"),
            ("_", "Weather station (blue)"), ("n", "Node (blue)"), ("r", "Repeater tower"),
            ("a", "ARES / RACES"), ("0", "Circle (overlay)"), ("W", "Weather service site"),
            ("y", "House with yagi"), ("I", "TCP/IP (overlay)"), ("I", "Igate"), ("^", "Aircraft (overlay)"),
            ("s", "Ship (overlay)"), ("k", "Truck (overlay)"), ("u", "Bus (overlay)"), ("h", "Ham store"),
            ("m", "Mic-E repeater"), ("$", "Bank / ATM"), ("'", "Crash site"), ("!", "Emergency")],
}


def _num(text):
    return float(str(text).strip().replace(",", "."))


def check_value(kind, text):
    """Return the cleaned value as a string, or raise ValueError(message)."""
    t = str(text).strip()
    if kind == "bool":
        if t.lower() not in ("on", "off"):
            raise ValueError("on or off")
        return t.lower()
    if kind == "call":
        if not re.fullmatch(r"[A-Za-z0-9/]{3,10}(-\d{1,2})?", t):
            raise ValueError("callsign like DH1FR-4")
        return t.upper()
    if kind in ("symtab", "symcode"):
        if len(t) > 2 and t[1:3] == " -":      # "c - description" picked from the list
            t = t[0]
        if len(t) != 1:
            raise ValueError("a single character")
        if kind == "symtab" and not (t in "/\\" or t.isdigit() or ("A" <= t <= "Z")):
            raise ValueError("table: slash, backslash, 0-9 or A-Z")
        if kind == "symcode" and not ("!" <= t <= "}"):
            raise ValueError("code: a character from ! to }")
        return t
    if kind == "autosym":
        if t.lower() not in ("auto", "fixed"):
            raise ValueError("auto or fixed")
        return t.lower()
    if kind == "rmpass":
        if not 1 <= len(t) <= 14 or not all(" " <= c <= "~" for c in str(text).rstrip(" ")) or str(text)[:1] == " ":
            raise ValueError("1 to 14 printable ASCII characters, no leading blank")
        return t
    if kind == "groups":
        if not re.fullmatch(r"\d{1,5}(;\d{1,5}){0,5}", t):
            raise ValueError("numbers separated by ';', e.g. 262;20")
        return t
    if kind == "ssid":
        if not 1 <= len(t.encode("utf-8")) <= 32 or t.startswith("--"):
            raise ValueError("1 to 32 characters")
        return t
    if kind == "pwd":
        if not 8 <= len(t) <= 63 or "\n" in t:
            raise ValueError("8 to 63 characters")
        return t
    if kind == "secret":
        if not 1 <= len(t) <= 63 or "\n" in t or t.startswith("--"):
            raise ValueError("1 to 63 characters")
        return t
    if kind == "ip":
        import ipaddress
        try:
            return str(ipaddress.IPv4Address(t))
        except ValueError:
            raise ValueError("IPv4 address like 192.168.1.5")
    if kind == "text":
        if t.startswith("--") or "\n" in t:
            raise ValueError("plain text, not starting with '--'")
        return t
    if kind == "peer":
        import ipaddress
        host, _, port = t.rpartition(":")
        ipaddress.IPv4Address(host)
        if not 1 <= int(port) <= 65535:
            raise ValueError("port 1-65535")
        return t
    n = _num(t)
    lo, hi = {"lat": (-90, 90), "lon": (-180, 180), "txp": (0, 30), "hop": (1, 15), "float": (-14, 14),
              "int": (-1000, 1000000), "alt": (0, 40000), "port": (1, 65535), "port0": (0, 65535)}[kind]
    if not lo <= n <= hi:
        raise ValueError(f"{lo} to {hi}")
    if kind in ("lat", "lon", "float"):
        return f"{n:g}" if kind == "float" else f"{n:.6f}".rstrip("0").rstrip(".")
    return str(int(n))


def node_values(hub) -> dict:
    """Current node settings (key -> text) as far as the BLE status frames report them."""
    out = {}
    st = hub.status
    for _sec, key, _lbl, kind, src, _cmd in NODE_FIELDS:
        if key == "groups":
            i = st.get("I") or {}
            g = [str(i.get("GCB%d" % n)) for n in range(6) if i.get("GCB%d" % n)]
            if g:
                out[key] = ";".join(g)
        elif key == "display":
            if st.get("SN") is not None and "DISP" in st["SN"]:
                out[key] = "off" if st["SN"]["DISP"] else "on"
        elif src and src[1] in (st.get(src[0]) or {}):
            v = st[src[0]][src[1]]
            if key == "ssid" and (st.get("SW") or {}).get("AP"):
                continue                     # access-point mode reports the BLE name here, not an SSID
            if kind in ("ip",) and v in ("0.0.0.0", "none"):
                continue
            if kind == "bool":
                v = "on" if v else "off"
            elif kind == "autosym":
                v = "auto" if v else "fixed"
            elif kind == "float":
                v = f"{float(v):g}"
            if v not in (None, ""):
                try:
                    v = check_value(kind, v)
                except (ValueError, TypeError):
                    v = str(v)
                out[key] = v
    return out


def settings_to_xml(node: dict, hubcfg: dict) -> str:
    import xml.etree.ElementTree as ET
    root = ET.Element(CONFIG_TAG, version="1")
    n = ET.SubElement(root, "node")
    for _sec, key, _lbl, kind, *_ in NODE_FIELDS:
        if node.get(key, "") != "" and kind not in ("pwd", "secret", "rmpass"):        # passwords stay out of the file
            ET.SubElement(n, key).text = node[key]
    h = ET.SubElement(root, "hub")
    for key, *_ in HUB_FIELDS:
        if hubcfg.get(key, "") != "":
            ET.SubElement(h, key).text = hubcfg[key]
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def settings_from_xml(text: str):
    """Parse an exported file -> (node dict, hub dict). Unknown tags are ignored, bad values raise ValueError."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(text.encode("utf-8") if text.lstrip().startswith("<?xml") else text)
    except ET.ParseError as e:
        raise ValueError(f"not valid XML: {e}")
    if root.tag != CONFIG_TAG:
        raise ValueError(f"not a MeshCom node config (root <{root.tag}>)")
    node, hubd = {}, {}
    for sec, tab, spec in (("node", node, {k: kind for _s, k, _l, kind, *_ in NODE_FIELDS}),
                           ("hub", hubd, {k: kind for k, _l, kind, _c in HUB_FIELDS})):
        el = root.find(sec)
        for ch in (el if el is not None else []):
            if ch.tag in spec and spec[ch.tag] not in ("pwd", "secret", "rmpass") and (ch.text or "").strip():
                try:
                    tab[ch.tag] = check_value(spec[ch.tag], ch.text)
                except (ValueError, TypeError) as e:
                    raise ValueError(f"<{ch.tag}>: {e}")
    return node, hubd


def plan_commands(values: dict, current: dict):
    """Console commands for every non-empty value that differs from the node's current one."""
    cmds = []
    for _sec, key, _lbl, kind, _src, cmd in NODE_FIELDS:
        v = values.get(key, "")
        if not str(v).strip() or v == current.get(key):
            continue
        if kind == "autosym":                 # "--gps autosymbol" / "--gps fixsymbol", no on/off
            cmds.append("--gps autosymbol" if v == "auto" else "--gps fixsymbol")
        else:
            cmds.append(f"{cmd} {v}")
    # --setcall / WiFi / IP commands restart the node by themselves ~15 s later: send them last
    return sorted(cmds, key=lambda c: c.split(" ", 1)[0] in REBOOT_CMDS)


def open_settings(root, hub, cfg: dict, run_cmds):
    """Modal-less dialog with all node + hub settings; run_cmds(list_of_commands) sends them to the node."""
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    win = tk.Toplevel(root)
    win.title("Node settings")
    win.transient(root)
    vars_, widgets = {}, {}
    cols = ttk.Frame(win, padding=8)
    cols.pack(fill="both", expand=True)
    frames, row = {}, {}
    secs = []
    for sec, *_ in NODE_FIELDS:
        if sec not in secs:
            secs.append(sec)
    order = secs + ["Hub"]

    def frame(sec):
        if sec not in frames:
            i = order.index(sec)
            f = ttk.LabelFrame(cols, text=sec, padding=6)
            f.grid(row=i // 2, column=i % 2, sticky="nsew", padx=4, pady=4)
            frames[sec] = f
            row[sec] = 0
        return frames[sec]

    def add(sec, key, label, kind):
        f = frame(sec)
        ttk.Label(f, text=label).grid(row=row[sec], column=0, sticky="w", padx=(0, 8), pady=1)
        v = tk.StringVar()
        if kind == "bool":
            w = ttk.Combobox(f, textvariable=v, values=("", "on", "off"), width=8, state="readonly")
        elif kind == "autosym":
            w = ttk.Combobox(f, textvariable=v, values=("", "auto", "fixed"), width=8, state="readonly")
        elif kind == "symtab":
            w = ttk.Combobox(f, textvariable=v, values=APRS_TABLES, width=24)
        elif kind == "symcode":
            w = ttk.Combobox(f, textvariable=v, width=34)      # list depends on the table, see fill_symbols
        elif kind in ("pwd", "secret", "rmpass"):
            w = ttk.Entry(f, textvariable=v, width=26, show="*")
        else:
            w = ttk.Entry(f, textvariable=v, width=26)
        w.grid(row=row[sec], column=1, sticky="w", pady=1)
        row[sec] += 1
        vars_[(sec == "Hub", key)] = v
        widgets[(sec == "Hub", key)] = (w, kind, label)

    for sec, key, label, kind, *_ in NODE_FIELDS:
        add(sec, key, label, kind)
    for key, label, kind, _c in HUB_FIELDS:
        add("Hub", key, label, kind)

    def fill_symbols(*_):
        table = vars_[(False, "symid")].get().strip()[:1]
        lst = APRS_SYMBOLS.get(table if table in APRS_SYMBOLS else "/")
        widgets[(False, "symcd")][0]["values"] = [f"{c} - {d}" for c, d in lst]

    vars_[(False, "symid")].trace_add("write", fill_symbols)

    note = ttk.Label(win, foreground="#666666", justify="left", wraplength=640,
                     text="Empty fields and fields equal to the node's value are not sent; to clear a text value "
                          "(comment, name, SSID, passwords) type none. Commands and value limits follow the MeshCom "
                          "firmware. Hub settings are saved in hub_config.json (the NET console needs a restart). "
                          "Passwords (WiFi, remote, web) and the node's BLE PIN are not part of the XML file; the "
                          "WiFi password and --passwd cannot be read back from the node.")
    note.pack(fill="x", padx=12)
    bar = ttk.Frame(win, padding=8)
    bar.pack(fill="x")

    def put(node, hubd):
        for (is_hub, key), v in vars_.items():
            src = hubd if is_hub else node
            if key in src:
                v.set(src[key])
        # show the picked symbol with its description
        for key, lst in (("symid", {t[0]: t for t in APRS_TABLES}),):
            v = vars_[(False, key)]
            if v.get() in lst:
                v.set(lst[v.get()])
        fill_symbols()
        sc = vars_[(False, "symcd")]
        d = dict(APRS_SYMBOLS.get(vars_[(False, "symid")].get()[:1], APRS_SYMBOLS["/"]))
        if sc.get() in d:
            sc.set(f"{sc.get()} - {d[sc.get()]}")

    def hub_now():
        return {"pin": str(hub.pin), "udp_port": str(hub.args.udp_port),
                "peer": cfg.get("peer", ""), "console_host": str(hub.args.console_host),
                "console_port": str(hub.args.console_port)}

    def collect():
        """Validated values from the form -> (node, hub); shows the first error and returns None."""
        out = ({}, {})
        for (is_hub, key), v in vars_.items():
            w, kind, label = widgets[(is_hub, key)]
            if not v.get().strip():
                continue
            try:
                out[is_hub][key] = check_value(kind, v.get())
            except (ValueError, TypeError) as e:
                messagebox.showerror("Node settings", f"{label}: {e}", parent=win)
                w.focus_set()
                return None
        return out

    def read_node():
        def show():
            cur = node_values(hub)
            if not cur:
                messagebox.showinfo("Node settings", "No node data yet - connect to a node first.", parent=win)
            put(cur, hub_now())

        if hub.client and hub.client.is_connected:
            run_cmds(["--wifiset"])          # the node answers with its WiFi / network frames (SW, S2)
            win.after(1500, show)
        else:
            show()

    def apply():
        got = collect()
        if got is None:
            return
        node, hubd = got
        cmds = plan_commands(node, node_values(hub))
        changed_hub = {k: v for k, v in hubd.items() if v != hub_now().get(k)}
        if not cmds and not changed_hub:
            messagebox.showinfo("Node settings", "Nothing to change.", parent=win)
            return
        if cmds and not (hub.client and hub.client.is_connected):
            messagebox.showerror("Node settings", "Not connected - node settings cannot be sent.", parent=win)
            return
        kinds = {c: k for _s, _key, _l, k, _src, c in NODE_FIELDS}
        shown = [c.split(" ", 1)[0] + (" ********" if kinds.get(c.split(" ", 1)[0]) in ("pwd", "secret", "rmpass") else " " + c.split(" ", 1)[1])
                 for c in cmds]
        lines = ["Node: " + c for c in shown] + [f"Hub: {k} = {v}" for k, v in changed_hub.items()]
        if any(c.split(" ", 1)[0] in REBOOT_CMDS for c in cmds):
            lines.append("\nThe node restarts by itself about 15 s after callsign / WiFi / IP changes; "
                         "the hub reconnects.")
        if not messagebox.askokcancel("Apply settings", "\n".join(lines), parent=win):
            return
        apply_hub(changed_hub)
        if cmds:
            run_cmds(cmds + ["--info"])

    def apply_hub(ch):
        if "pin" in ch:
            hub.pin = int(ch["pin"])
            cfg["pin"] = hub.pin
        if "peer" in ch:
            h, p = ch["peer"].rsplit(":", 1)
            hub.set_peer((h, int(p)))
        if "udp_port" in ch and hub.loop is not None:
            asyncio.run_coroutine_threadsafe(hub.rebind_udp(int(ch["udp_port"])), hub.loop)
        for k in ("console_host", "console_port"):
            if k in ch:
                cfg[k] = int(ch[k]) if k == "console_port" else ch[k]
        save_config(cfg)

    def export_xml():
        got = collect()
        if got is None:
            return
        call = got[0].get("call") or node_values(hub).get("call") or ""
        call = re.sub(r"[^A-Za-z0-9_-]", "_", call)          # callsign, e.g. DH1FR-4; "/" is not allowed in file names
        path = filedialog.asksaveasfilename(parent=win, defaultextension=".xml",
                                            initialfile=f"node-config-{call}.xml" if call else "node-config.xml",
                                            filetypes=[("XML", "*.xml"), ("All files", "*.*")])
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(settings_to_xml(*got))
                emit("SYS", f"settings saved to {path}")
            except OSError as e:
                messagebox.showerror("Node settings", str(e), parent=win)

    def import_xml():
        path = filedialog.askopenfilename(parent=win, filetypes=[("XML", "*.xml"), ("All files", "*.*")])
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                node, hubd = settings_from_xml(f.read())
        except (OSError, ValueError) as e:
            messagebox.showerror("Import", str(e), parent=win)
            return
        put(node, hubd)
        emit("SYS", f"settings loaded from {path} - check them, then press Apply")

    for text, cmd in (("Read from node", read_node), ("Import XML...", import_xml), ("Export XML...", export_xml)):
        ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=2)
    ttk.Button(bar, text="Close", command=win.destroy).pack(side="right", padx=2)
    ttk.Button(bar, text="Apply", command=apply).pack(side="right", padx=2)
    put(node_values(hub), hub_now())
    fill_symbols()


CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hub_config.json")


def load_config() -> dict:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError as e:
        emit("SYS", f"cannot save config: {e}")


def main():
    cfg = load_config()
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--name", help="BLE name substring (CLI mode), e.g. MC-a4c5 or DH1FR-4")
    p.add_argument("--address", help="BLE MAC (Linux) / address (Windows), skips scan")
    p.add_argument("--pin", type=int, default=cfg.get("pin", 0), help="node BLE PIN (bt_code)")
    p.add_argument("--udp-port", type=int, default=cfg.get("udp_port", 1799),
                   help="hub UDP port; use 1798 if WebDesk runs on the same PC (it binds 1799 itself)")
    p.add_argument("--peer", default=cfg.get("peer", "127.0.0.1:1799"),
                   help="where WebDesk listens (used until it registers itself); default 127.0.0.1:1799")
    p.add_argument("--console-port", type=int, default=cfg.get("console_port", 2323),
                   help="NET console (WebDesk) TCP port, 0 = off; default 2323")
    p.add_argument("--console-host", default=cfg.get("console_host", "127.0.0.1"),
                   help="bind address of the NET console; non-local needs a password")
    p.add_argument("--console-password", default=cfg.get("console_password", ""),
                   help="NET console password (HMAC auth); empty = open, local only")
    p.add_argument("--gui", action="store_true", help="monitor window with node selection")
    args = p.parse_args()
    hub = Hub(args)
    hub.cfg = cfg
    if args.gui:
        global ui_queue
        ui_queue = queue.Queue()
        cfg["udp_port"] = args.udp_port
        save_config(cfg)
        run_gui(hub, cfg)
    else:
        if not (args.name or args.address):
            p.error("give --name or --address (or use --gui to pick a node)")
        asyncio.run(hub.run())


if __name__ == "__main__":
    main()
