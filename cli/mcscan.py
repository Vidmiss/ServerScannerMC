#!/usr/bin/env python3
"""mcscan - Minecraft server scanner for the terminal.

Terminal companion to the MC Server Scanner Android app. It sweeps a range of
IPv4 addresses, asks every open port for its Minecraft status (the same Server
List Ping the multiplayer menu uses, with a fallback to the pre-1.7 ping) and
saves every server it finds.

Only scan networks you own or have permission to scan.
"""

import argparse
import asyncio
import ipaddress
import json
import os
import re
import socket
import struct
import sys
import time

__version__ = "1.1.0"

DEFAULT_PORT = 25565
SECTION = "§"

SOFTWARE = ["Paper", "Spigot", "Purpur", "Pufferfish", "Folia", "Leaf", "Bukkit", "CraftBukkit",
            "Velocity", "BungeeCord", "Waterfall", "FlameCord", "Travertine", "Sponge", "Forge",
            "NeoForge", "Fabric", "Mohist", "Arclight", "Magma", "Cuberite", "Geyser", "Lilypad"]

COLOR_NAMES = ["black", "dark_blue", "dark_green", "dark_aqua", "dark_red", "dark_purple", "gold",
               "gray", "dark_gray", "blue", "green", "aqua", "red", "light_purple", "yellow", "white"]
COLOR_CODES = "0123456789abcdef"
ANSI_FG = {"0": 30, "1": 34, "2": 32, "3": 36, "4": 31, "5": 35, "6": 33, "7": 37,
           "8": 90, "9": 94, "a": 92, "b": 96, "c": 91, "d": 95, "e": 93, "f": 97}
ANSI_FMT = {"l": 1, "o": 3, "n": 4, "m": 9, "k": 0}


# ----------------------------------------------------------------- storage

def data_dir():
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    path = os.path.join(base, "mcscan")
    os.makedirs(path, exist_ok=True)
    return path


def _load(name, default):
    try:
        with open(os.path.join(data_dir(), name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(name, obj):
    path = os.path.join(data_dir(), name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def load_servers():
    servers = _load("servers.json", [])
    return servers if isinstance(servers, list) else []


def save_server(server, cache):
    """Replace any earlier entry for the same ip:port and write the file."""
    cache[:] = [s for s in cache if s.get("ip") != server["ip"]]
    cache.append(server)
    _save("servers.json", cache)


# ----------------------------------------------------------------- protocol

def varint(value):
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


async def read_varint(reader):
    result = shift = 0
    while True:
        b = (await reader.readexactly(1))[0]
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            break
        shift += 7
        if shift > 35:
            raise ValueError("VarInt too big")
    if result & 0x80000000:
        result -= 1 << 32
    return result


def packet(pid, payload=b""):
    body = varint(pid) + payload
    return varint(len(body)) + body


def _flatten(comp, style, out):
    if comp is None:
        return
    if isinstance(comp, list):
        for c in comp:
            _flatten(c, style, out)
    elif isinstance(comp, dict):
        st = dict(style)
        for k in ("color", "bold", "italic", "underlined", "strikethrough"):
            if k in comp:
                st[k] = comp[k]
        text = comp.get("text", "") or comp.get("translate", "")
        _emit(out, st, str(text))
        _flatten(comp.get("extra"), st, out)
    else:
        _emit(out, style, str(comp))


def _emit(out, st, text):
    if not text:
        return
    out.append(SECTION + "r")
    color = st.get("color")
    if isinstance(color, str):
        if color.startswith("#") and len(color) == 7:
            out.append(SECTION + "x" + "".join(SECTION + ch for ch in color[1:]))
        elif color in COLOR_NAMES:
            out.append(SECTION + COLOR_CODES[COLOR_NAMES.index(color)])
    for key, code in (("bold", "l"), ("italic", "o"), ("underlined", "n"), ("strikethrough", "m")):
        if st.get(key):
            out.append(SECTION + code)
    out.append(text)


def motd_to_text(desc):
    out = []
    _flatten(desc, {}, out)
    return "".join(out)


def guess_software(version):
    low = (version or "").lower()
    for s in SOFTWARE:
        if s.lower() in low:
            return s
    return None


def _base(host, port, status, ping_type):
    return {"ip": f"{host}:{port}", "host": host, "port": port, "status": status, "pingType": ping_type}


async def modern_ping(host, port, connect_timeout, read_timeout, reachable):
    t0 = time.monotonic()
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), connect_timeout)
    connect_ms = int((time.monotonic() - t0) * 1000)
    reachable[0] = True
    try:
        hb = host.encode("utf-8")
        handshake = varint(-1) + varint(len(hb)) + hb + struct.pack(">H", port) + varint(1)
        writer.write(packet(0x00, handshake) + packet(0x00))
        await writer.drain()

        async def read_status():
            t1 = time.monotonic()
            length = await read_varint(reader)
            if length <= 0 or length > 4 * 1024 * 1024:
                return None, 0
            if await read_varint(reader) != 0x00:
                return None, 0
            slen = await read_varint(reader)
            if slen <= 0 or slen > length:
                return None, 0
            data = await reader.readexactly(slen)
            return json.loads(data.decode("utf-8", "replace")), int((time.monotonic() - t1) * 1000)

        root, status_ms = await asyncio.wait_for(read_status(), read_timeout)
        if not isinstance(root, dict):
            return None

        ping_ms = -1
        try:
            async def do_ping():
                writer.write(packet(0x01, struct.pack(">q", int(time.time() * 1000))))
                await writer.drain()
                t2 = time.monotonic()
                await read_varint(reader)
                if await read_varint(reader) == 0x01:
                    await reader.readexactly(8)
                    return int((time.monotonic() - t2) * 1000)
                return -1
            ping_ms = await asyncio.wait_for(do_ping(), read_timeout)
        except Exception:
            pass
        return parse_modern(root, host, port, connect_ms, ping_ms if ping_ms >= 0 else status_ms)
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


def parse_modern(root, host, port, connect_ms, ping_ms):
    o = _base(host, port, "online", "modern")
    o["connectMs"] = connect_ms
    o["pingMs"] = ping_ms
    ver = root.get("version")
    if isinstance(ver, dict):
        o["version"] = str(ver.get("name", ""))
        o["protocol"] = ver.get("protocol", -1)
    pl = root.get("players")
    if isinstance(pl, dict):
        o["online"] = pl.get("online", -1)
        o["max"] = pl.get("max", -1)
        sample = pl.get("sample") or []
        o["players"] = [{"name": p.get("name", ""), "id": p.get("id", "")}
                        for p in sample[:200] if isinstance(p, dict)]
    if "description" in root:
        o["motd"] = motd_to_text(root["description"])
    fav = root.get("favicon")
    if isinstance(fav, str) and fav.startswith("data:image/png;base64,"):
        o["favicon"] = fav
    for k in ("enforcesSecureChat", "previewsChat", "preventsChatReports"):
        if k in root:
            o[k] = bool(root[k])

    mods, loader = [], None
    mi = root.get("modinfo")
    if isinstance(mi, dict):
        loader = mi.get("type", "modded")
        for m in (mi.get("modList") or [])[:300]:
            if isinstance(m, dict):
                mods.append(f"{m.get('modid', '?')} {m.get('version', '')}".strip())
    fd = root.get("forgeData")
    if isinstance(fd, dict):
        loader = "forge"
        for m in (fd.get("mods") or [])[:300]:
            if isinstance(m, dict):
                mods.append(str(m.get("modId", m.get("modmarker", "?"))))
    mp = root.get("modpackData")
    if isinstance(mp, dict):
        o["modpack"] = f"{mp.get('name', '')} {mp.get('version', '')}".strip()
    if loader:
        o["modLoader"] = loader
    if mods:
        o["mods"] = mods
    sw = guess_software(o.get("version"))
    if sw:
        o["software"] = sw
    raw = {k: v for k, v in root.items() if k != "favicon"}
    o["raw"] = json.dumps(raw, indent=2, ensure_ascii=False)
    return o


async def legacy_ping(host, port, connect_timeout, read_timeout):
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), connect_timeout)
    try:
        t0 = time.monotonic()
        writer.write(b"\xfe\x01")
        await writer.drain()

        async def read():
            if (await reader.readexactly(1))[0] != 0xFF:
                return None
            n = struct.unpack(">H", await reader.readexactly(2))[0]
            if n <= 0 or n > 4096:
                return None
            return (await reader.readexactly(n * 2)).decode("utf-16-be", "replace")

        s = await asyncio.wait_for(read(), read_timeout)
        if s is None:
            return None
        o = _base(host, port, "online", "legacy")
        o["pingMs"] = int((time.monotonic() - t0) * 1000)
        if s.startswith(SECTION + "1\0"):
            p = s.split("\0")
            if len(p) < 6:
                return None
            o.update(protocol=_int(p[1]), version=p[2], motd=p[3], online=_int(p[4]), max=_int(p[5]))
        else:
            p = s.split(SECTION)
            if len(p) < 3:
                return None
            o.update(motd=p[0], online=_int(p[1]), max=_int(p[2]), version="Beta 1.8 – 1.3 (legacy)")
        sw = guess_software(o.get("version"))
        if sw:
            o["software"] = sw
        o["raw"] = s.replace("\0", "\\0")
        return o
    finally:
        writer.close()


def _int(s):
    try:
        return int(s.strip())
    except ValueError:
        return -1


async def query(host, port, connect_timeout=1.0, read_timeout=3.0, rdns=True, open_ports=True):
    """Return a dict describing the server, or None when nothing answers."""
    reachable = [False]
    result = None
    try:
        result = await modern_ping(host, port, connect_timeout, read_timeout, reachable)
    except Exception:
        pass
    if result is None and reachable[0]:
        try:
            result = await legacy_ping(host, port, connect_timeout, read_timeout)
        except Exception:
            pass
    if result is None and reachable[0] and open_ports:
        result = _base(host, port, "open", "none")
    if result is not None:
        result["foundAt"] = int(time.time() * 1000)
        if rdns:
            try:
                loop = asyncio.get_running_loop()
                name = (await asyncio.wait_for(loop.run_in_executor(None, socket.gethostbyaddr, host), 2))[0]
                if name and name != host:
                    result["hostname"] = name
            except Exception:
                pass
    return result


# ----------------------------------------------------------------- output

class Out:
    def __init__(self, color):
        self.color = color

    def c(self, code, text):
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def motd(self, text, one_line=False):
        text = str(text or "")
        if one_line:
            text = re.sub(r"\s*\n\s*", " | ", text)
        if not self.color:
            return re.sub(SECTION + "x(" + SECTION + "[0-9a-fA-F]){6}|" + SECTION + ".", "", text)
        out, k = [], 0
        while k < len(text):
            ch = text[k]
            if ch == SECTION and k + 1 < len(text):
                code = text[k + 1].lower()
                hx = text[k + 2:k + 14]
                if code == "x" and re.fullmatch("(" + SECTION + "[0-9a-fA-F]){6}", hx):
                    r, g, b = (int(hx[1::2][i:i + 2], 16) for i in (0, 2, 4))
                    out.append(f"\033[0;38;2;{r};{g};{b}m")
                    k += 14
                    continue
                if code in ANSI_FG:
                    out.append(f"\033[0;{ANSI_FG[code]}m")
                elif code in ANSI_FMT and ANSI_FMT[code]:
                    out.append(f"\033[{ANSI_FMT[code]}m")
                elif code == "r":
                    out.append("\033[0m")
                k += 2
                continue
            out.append(ch)
            k += 1
        out.append("\033[0m")
        return "".join(out)

    def summary(self, s):
        if s.get("status") == "open":
            return f"{self.c('33;1', s['ip']):<22}  {self.c('33', 'port open, no Minecraft response')}"
        parts = [self.c("32;1", s["ip"])]
        if s.get("pingMs") is not None:
            parts.append(self.c("2", f"{s['pingMs']}ms"))
        if s.get("version"):
            parts.append(self.c("36", s["version"]))
        if isinstance(s.get("online"), int) and s["online"] >= 0:
            parts.append(self.c("35", f"{s['online']}/{s.get('max', '?')} players"))
        if s.get("motd"):
            parts.append(self.motd(s["motd"], one_line=True).strip())
        return "  ".join(parts)

    def details(self, s):
        lines = [self.summary(s)]

        def row(label, value):
            if value not in (None, "", []):
                lines.append(f"  {self.c('2', label + ':'):<{23 if self.color else 15}} {value}")

        if s.get("hostname"):
            row("Hostname", s["hostname"])
        if s.get("motd"):
            motd = self.motd(s["motd"]).strip("\n").split("\n")
            row("MOTD", motd[0])
            for extra in motd[1:]:
                lines.append(" " * 18 + extra)
        row("Version", s.get("version"))
        if isinstance(s.get("protocol"), int) and s["protocol"] >= 0:
            row("Protocol", s["protocol"])
        row("Software", s.get("software"))
        if isinstance(s.get("online"), int) and s["online"] >= 0:
            row("Players", f"{s['online']} / {s.get('max', '?')}")
        names = [p.get("name") for p in s.get("players") or [] if p.get("name")]
        row("Player list", ", ".join(names))
        row("Mod loader", s.get("modLoader"))
        row("Modpack", s.get("modpack"))
        if s.get("mods"):
            row(f"Mods ({len(s['mods'])})", ", ".join(s["mods"]))
        for key, label in (("enforcesSecureChat", "Secure chat"), ("preventsChatReports", "No reports")):
            if key in s:
                row(label, "yes" if s[key] else "no")
        row("Query type", {"modern": "modern (1.7+)", "legacy": "legacy (pre-1.7)"}.get(s.get("pingType")))
        if s.get("foundAt"):
            row("Found", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s["foundAt"] / 1000)))
        return "\n".join(lines)


# ----------------------------------------------------------------- targets

def parse_target(text, default_port):
    """'1.2.3.4', '1.2.3.4:25566', '1.2.3.0/24' or 'host.name[:port]' -> (start, count|None, port, net)."""
    text = text.strip()
    port = default_port
    if text.count(":") == 1:
        text, p = text.split(":")
        port = int(p)
    if not 1 <= port <= 65535:
        raise ValueError(f"bad port {port}")
    if "/" in text:
        net = ipaddress.IPv4Network(text, strict=False)
        return int(net.network_address), net.num_addresses, port, True
    try:
        return int(ipaddress.IPv4Address(text)), None, port, False
    except ipaddress.AddressValueError:
        return int(ipaddress.IPv4Address(socket.gethostbyname(text))), None, port, False


def ip_str(n):
    return str(ipaddress.IPv4Address(n))


# ----------------------------------------------------------------- commands

async def run_scan(start, count, port, args, out):
    count = max(0, min(count, (1 << 32) - start))
    servers = load_servers()
    state = {"next": ip_str(start), "port": port}
    sem = asyncio.Semaphore(args.concurrency)
    done = found = 0
    t0 = time.monotonic()
    tty = sys.stderr.isatty() and not args.quiet
    last_draw = 0.0
    issued = 0
    inflight = set()

    def progress(force=False):
        nonlocal last_draw
        if not tty:
            return
        now = time.monotonic()
        if not force and now - last_draw < 0.2:
            return
        last_draw = now
        rate = done / max(now - t0, 1e-6)
        eta = (count - done) / rate if rate > 0 else 0
        cur = ip_str(start + max(issued - 1, 0))
        sys.stderr.write(f"\r\033[K{out.c('2', f'[{done}/{count}] {cur}  {rate:.0f} ip/s  ETA {eta:.0f}s  found {found}')}")
        sys.stderr.flush()

    async def worker(addr):
        nonlocal done, found
        try:
            info = await query(ip_str(addr), port, args.timeout, args.read_timeout,
                               rdns=not args.no_rdns, open_ports=args.show_open)
            if info:
                found += 1
                save_server(info, servers)
                if tty:
                    sys.stderr.write("\r\033[K")
                if args.json:
                    print(json.dumps({k: v for k, v in info.items() if k != "favicon"}, ensure_ascii=False))
                else:
                    print(out.summary(info))
                sys.stdout.flush()
        finally:
            inflight.discard(addr)
            done += 1
            sem.release()
            progress()

    if not args.quiet:
        sys.stderr.write(out.c("1", f"Scanning {count} addresses from {ip_str(start)} on port {port} "
                                     f"({args.concurrency} at a time)\n"))
    tasks = set()
    try:
        while issued < count:
            await sem.acquire()
            addr = start + issued
            issued += 1
            inflight.add(addr)
            t = asyncio.ensure_future(worker(addr))
            tasks.add(t)
            t.add_done_callback(tasks.discard)
            if issued % 256 == 0:
                state["next"] = ip_str(min(inflight))
                _save("state.json", state)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        # Resume from the lowest address that has not finished yet.
        nxt = min(inflight) if inflight else start + issued
        state["next"] = ip_str(min(nxt, (1 << 32) - 1))
        _save("state.json", state)
        if tty:
            sys.stderr.write("\r\033[K")
        if not args.quiet:
            el = time.monotonic() - t0
            sys.stderr.write(out.c("1", f"Checked {done} addresses in {el:.1f}s, found {found}. "
                                         f"Resume with: mcscan resume  (next: {state['next']}:{port})\n"))
    return found


def cmd_scan(args, out):
    start, cidr_count, port, is_net = parse_target(args.target, args.port)
    count = args.count if args.count is not None else (cidr_count if is_net else 256)
    asyncio.run(run_scan(start, count, port, args, out))
    return 0


def cmd_resume(args, out):
    state = _load("state.json", None)
    if not state:
        sys.exit("mcscan: nothing to resume yet; start with: mcscan scan <ip>")
    start, _, port, _ = parse_target(state["next"], state.get("port", DEFAULT_PORT))
    port = args.port or port
    asyncio.run(run_scan(start, args.count, port, args, out))
    return 0


def cmd_ping(args, out):
    rc = 0
    for target in args.targets:
        start, _, port, _ = parse_target(target, args.port)
        info = asyncio.run(query(ip_str(start), port, args.timeout, args.read_timeout,
                                 rdns=not args.no_rdns, open_ports=True))
        if info is None:
            print(out.c("31", f"{ip_str(start)}:{port}  no response (closed or filtered)"))
            rc = 1
        elif args.json:
            print(json.dumps({k: v for k, v in info.items() if k != "favicon"}, ensure_ascii=False))
        else:
            print(out.details(info))
            if args.raw and info.get("raw"):
                print(info["raw"])
        if info and args.save:
            save_server(info, load_servers())
    return rc


def cmd_list(args, out):
    servers = load_servers()
    if args.online_only:
        servers = [s for s in servers if s.get("status") == "online"]
    servers.sort(key=lambda s: s.get("foundAt", 0))
    if args.json:
        print(json.dumps([{k: v for k, v in s.items() if k != "favicon"} for s in servers],
                         indent=2, ensure_ascii=False))
        return 0
    if not servers:
        print("No servers saved yet.")
        return 0
    for s in servers:
        print(out.details(s) if args.verbose else out.summary(s))
        if args.verbose:
            print()
    if not args.verbose:
        print(out.c("2", f"{len(servers)} server(s) - stored in {os.path.join(data_dir(), 'servers.json')}"))
    return 0


def cmd_clear(args, out):
    _save("servers.json", [])
    if args.all:
        try:
            os.remove(os.path.join(data_dir(), "state.json"))
        except OSError:
            pass
    print("Cleared saved servers." + (" Resume point reset." if args.all else ""))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="mcscan",
        description="Find Minecraft servers on a range of IPv4 addresses and show what they report.",
        epilog="Only scan networks you own or have permission to scan.")
    p.add_argument("-V", "--version", action="version", version=f"mcscan {__version__}")
    p.add_argument("--no-color", action="store_true", help="disable colors (also honours NO_COLOR)")
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")

    def net_opts(sp):
        sp.add_argument("-p", "--port", type=int, default=None, help=f"port (default {DEFAULT_PORT})")
        sp.add_argument("-t", "--timeout", type=float, default=1.0, help="connect timeout in seconds (default 1)")
        sp.add_argument("--read-timeout", type=float, default=3.0, help="status reply timeout (default 3)")
        sp.add_argument("--no-rdns", action="store_true", help="skip reverse-DNS lookup of found servers")
        sp.add_argument("--json", action="store_true", help="print results as JSON")

    def scan_opts(sp):
        sp.add_argument("-c", "--concurrency", type=int, default=256,
                        help="addresses probed at the same time (default 256)")
        sp.add_argument("--show-open", action="store_true",
                        help="also report open ports that do not answer as Minecraft")
        sp.add_argument("-q", "--quiet", action="store_true", help="only print found servers")

    sp = sub.add_parser("scan", help="scan a range of addresses",
                        description="Scan COUNT addresses starting at TARGET, or a whole CIDR block.")
    sp.add_argument("target", help="start address (1.2.3.4[:port]) or CIDR block (1.2.3.0/24)")
    sp.add_argument("-n", "--count", type=int, default=None,
                    help="how many addresses to check (default: the whole CIDR block, or 256)")
    net_opts(sp)
    scan_opts(sp)
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("resume", help="continue from where the last scan stopped")
    sp.add_argument("-n", "--count", type=int, default=10000, help="how many addresses (default 10000)")
    net_opts(sp)
    scan_opts(sp)
    sp.set_defaults(func=cmd_resume)

    sp = sub.add_parser("ping", help="show full details for one or more servers")
    sp.add_argument("targets", nargs="+", metavar="HOST[:PORT]")
    sp.add_argument("--raw", action="store_true", help="also print the raw status JSON")
    sp.add_argument("-s", "--save", action="store_true", help="add the result to the saved servers")
    net_opts(sp)
    sp.set_defaults(func=cmd_ping)

    sp = sub.add_parser("list", help="show saved servers")
    sp.add_argument("-v", "--verbose", action="store_true", help="show every detail")
    sp.add_argument("--online-only", action="store_true", help="hide open-port-only entries")
    sp.add_argument("--json", action="store_true", help="print as JSON")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("clear", help="delete saved servers")
    sp.add_argument("--all", action="store_true", help="also reset the resume point")
    sp.set_defaults(func=cmd_clear)

    args = p.parse_args(argv)
    if not args.cmd:
        p.print_help()
        return 0
    if getattr(args, "port", None) is None and args.cmd != "resume" and hasattr(args, "port"):
        args.port = DEFAULT_PORT
    if hasattr(args, "concurrency") and args.concurrency < 1:
        p.error("--concurrency must be at least 1")
    color = not args.no_color and "NO_COLOR" not in os.environ and sys.stdout.isatty()
    try:
        return args.func(args, Out(color)) or 0
    except KeyboardInterrupt:
        sys.stderr.write("\nInterrupted.\n")
        return 130
    except (ValueError, OSError) as e:
        sys.stderr.write(f"mcscan: {e}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
