#!/usr/bin/env python3
"""Host-side GPS receiver for the stock-init VM: NMEA 0183 at 1 Hz on the VM's ttyS3 (/dev/ttyGPS).

The firmware (AppNavi CDriverSerial, LocationManager) opens /dev/ttyGPS and parses
$GPGGA/$GPRMC/$GPGSA/$GPGSV.  Default position: Copenhagen.
Usage: sudo python3 gps_feed.py [lat lon] [--run DIR]
"""
import socket, sys, time, datetime
a = [x for x in sys.argv[1:] if not x.startswith("--")]
lat, lon = (float(a[0]), float(a[1])) if len(a) >= 2 else (55.6761, 12.5683)
import os
run = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run")
if "--run" in sys.argv: run = sys.argv[sys.argv.index("--run") + 1]

def nmea(body):
    c = 0
    for ch in body: c ^= ord(ch)
    return f"${body}*{c:02X}\r\n".encode()

def dm(v, pos, neg, w):
    h = pos if v >= 0 else neg; v = abs(v); d = int(v); m = (v - d) * 60
    return f"{d:0{w}d}{m:07.4f},{h}"

while True:
    try:
        s = socket.socket(socket.AF_UNIX); s.connect(f"{run}/gps.sock")
        print("gps feed connected", flush=True)
        while True:
            t = datetime.datetime.now(datetime.timezone.utc)
            hms, dmy = t.strftime("%H%M%S.00"), t.strftime("%d%m%y")
            la, lo = dm(lat, "N", "S", 2), dm(lon, "E", "W", 3)
            out = nmea(f"GPGGA,{hms},{la},{lo},1,09,0.9,12.0,M,40.0,M,,")
            out += nmea("GPGSA,A,3,02,05,07,09,13,15,18,21,26,,,,1.6,0.9,1.3")
            out += nmea("GPGSV,3,1,09,02,45,120,42,05,60,210,44,07,30,060,40,09,70,300,45")
            out += nmea("GPGSV,3,2,09,13,25,150,38,15,50,270,43,18,35,330,40,21,15,030,36")
            out += nmea("GPGSV,3,3,09,26,55,090,44")
            out += nmea(f"GPRMC,{hms},A,{la},{lo},0.0,0.0,{dmy},,,A")
            s.sendall(out); time.sleep(1)
    except (OSError, ConnectionError):
        time.sleep(1)
