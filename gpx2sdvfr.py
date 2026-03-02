"""
gpx2sdvfr.py - Lecteur GPX vers SDVFR via protocole XGPS2/XATT2

Lit un fichier GPX et envoie les positions en UDP sur le port 49002,
en reproduisant le protocole utilise par SDVfrSimLinkerNext.
Affiche la trace sur une carte OpenStreetMap avec le point courant.

Usage:
    python gpx2sdvfr.py trace.gpx
    python gpx2sdvfr.py trace.gpx --ip 192.168.0.126
    python gpx2sdvfr.py trace.gpx --speed 5 --hz 10
"""

import argparse
import json
import math
import socket
import sys
import threading
import time
import tkinter as tk
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from dataclasses import dataclass

import tkintermapview

EARTH_RADIUS_M = 6_371_000
KNOTS_TO_MS = 0.514444
DEFAULT_PORT = 49002
DEFAULT_HZ = 10


# ─── Modele de donnees ───────────────────────────────────────────────────────

@dataclass
class TrackPoint:
    lat: float
    lon: float
    alt: float
    timestamp: float
    speed_kts: float
    course: float
    magvar: float
    ground_ele: float


# ─── Parsing GPX ─────────────────────────────────────────────────────────────

def detect_namespace(root) -> str:
    tag = root.tag
    if "}" in tag:
        return tag.split("}")[0] + "}"
    return ""


def parse_gpx(filepath: str) -> list[TrackPoint]:
    tree = ET.parse(filepath)
    root = tree.getroot()
    ns = detect_namespace(root)

    points = []
    for tag in [f"{ns}trkpt", f"{ns}rtept", f"{ns}wpt"]:
        for el in root.iter(tag):
            points.append(parse_point(el, ns))
        if points:
            break
    return points


def parse_point(el, ns: str) -> TrackPoint:
    lat = float(el.get("lat"))
    lon = float(el.get("lon"))

    ele_el = el.find(f"{ns}ele")
    alt = float(ele_el.text) if ele_el is not None and ele_el.text else 0.0

    time_el = el.find(f"{ns}time")
    ts = 0.0
    if time_el is not None and time_el.text and time_el.text.strip():
        ts = parse_iso_time(time_el.text)

    magvar_el = el.find(f"{ns}magvar")
    magvar = float(magvar_el.text) if magvar_el is not None and magvar_el.text else 0.0

    speed_kts = -1.0
    course = -1.0
    ground_ele = 0.0

    desc_el = el.find(f"{ns}desc")
    if desc_el is not None and desc_el.text:
        try:
            desc = json.loads(desc_el.text)
            if "spd" in desc:
                # Le champ spd de SDVFR est en m/s, on convertit en knots
                speed_ms = float(desc["spd"])
                speed_kts = speed_ms / KNOTS_TO_MS
            if "crs" in desc:
                course = float(desc["crs"])
            if "ele" in desc:
                ground_ele = float(desc["ele"])
        except (json.JSONDecodeError, ValueError):
            pass

    return TrackPoint(lat, lon, alt, ts, speed_kts, course, magvar, ground_ele)


def parse_iso_time(text: str) -> float:
    text = text.strip()
    for fmt in (
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
    ):
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return 0.0


# ─── Calculs geometriques ────────────────────────────────────────────────────

def haversine_distance(lat1, lon1, lat2, lon2):
    rlat1, rlon1 = math.radians(lat1), math.radians(lon1)
    rlat2, rlon2 = math.radians(lat2), math.radians(lon2)
    dlat = rlat2 - rlat1
    dlon = rlon2 - rlon1
    a = math.sin(dlat / 2) ** 2 + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2
    return EARTH_RADIUS_M * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def bearing(lat1, lon1, lat2, lon2):
    rlat1, rlon1 = math.radians(lat1), math.radians(lon1)
    rlat2, rlon2 = math.radians(lat2), math.radians(lon2)
    dlon = rlon2 - rlon1
    x = math.sin(dlon) * math.cos(rlat2)
    y = math.cos(rlat1) * math.sin(rlat2) - math.sin(rlat1) * math.cos(rlat2) * math.cos(dlon)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def lerp(a, b, t):
    return a + (b - a) * t


def lerp_angle(a, b, t):
    diff = ((b - a) + 180) % 360 - 180
    return (a + diff * t) % 360


def angle_diff(a, b):
    return ((b - a) + 180) % 360 - 180


# ─── Preparation des segments ────────────────────────────────────────────────

def ensure_timestamps(points):
    if points[0].timestamp > 0 and points[1].timestamp > 0:
        return
    default_speed_ms = 50.0
    cumul = 0.0
    points[0].timestamp = 0.0
    for i in range(1, len(points)):
        d = haversine_distance(points[i - 1].lat, points[i - 1].lon,
                               points[i].lat, points[i].lon)
        cumul += d / default_speed_ms
        points[i].timestamp = cumul


def build_segments(points):
    segments = []
    for i in range(len(points) - 1):
        p1, p2 = points[i], points[i + 1]
        seg_duration = p2.timestamp - p1.timestamp
        if seg_duration <= 0:
            continue

        dist = haversine_distance(p1.lat, p1.lon, p2.lat, p2.lon)

        hdg1 = p1.course if p1.course >= 0 else bearing(p1.lat, p1.lon, p2.lat, p2.lon)
        if p2.course >= 0:
            hdg2 = p2.course
        elif i + 2 < len(points):
            hdg2 = bearing(p2.lat, p2.lon, points[i + 2].lat, points[i + 2].lon)
        else:
            hdg2 = hdg1

        if p1.speed_kts >= 0 and p2.speed_kts >= 0:
            spd1_ms = p1.speed_kts * KNOTS_TO_MS
            spd2_ms = p2.speed_kts * KNOTS_TO_MS
        else:
            spd_ms = dist / seg_duration if seg_duration > 0 else 0.0
            spd1_ms = spd2_ms = spd_ms

        alt_diff = p2.alt - p1.alt
        horiz = max(dist, 1.0)
        pitch = max(-30.0, min(30.0, math.degrees(math.atan2(alt_diff, horiz))))

        hdg_change = angle_diff(hdg1, hdg2)
        turn_rate = hdg_change / seg_duration if seg_duration > 0 else 0.0
        avg_speed = (spd1_ms + spd2_ms) / 2
        if avg_speed > 1.0 and abs(turn_rate) > 0.1:
            omega_rad = math.radians(turn_rate)
            bank_target = max(-30.0, min(30.0, math.degrees(math.atan(avg_speed * omega_rad / 9.81))))
        else:
            bank_target = 0.0

        segments.append({
            "p1": p1, "p2": p2,
            "duration": seg_duration,
            "hdg1": hdg1, "hdg2": hdg2,
            "spd1_ms": spd1_ms, "spd2_ms": spd2_ms,
            "pitch": pitch, "bank_target": bank_target,
        })
    return segments


def interpolate_at(seg, t):
    p1, p2 = seg["p1"], seg["p2"]
    lat = lerp(p1.lat, p2.lat, t)
    lon = lerp(p1.lon, p2.lon, t)
    alt = lerp(p1.alt, p2.alt, t)
    speed_ms = lerp(seg["spd1_ms"], seg["spd2_ms"], t)
    magvar = lerp(p1.magvar, p2.magvar, t)
    true_hdg = lerp_angle(seg["hdg1"], seg["hdg2"], t)
    mag_hdg = (true_hdg - magvar) % 360

    bank_target = seg["bank_target"]
    if t < 0.2:
        bank = bank_target * (t / 0.2)
    elif t > 0.8:
        bank = bank_target * ((1.0 - t) / 0.2)
    else:
        bank = bank_target

    return {
        "lat": lat, "lon": lon, "alt": alt,
        "heading": mag_hdg, "true_heading": true_hdg,
        "speed_ms": speed_ms, "pitch": seg["pitch"], "bank": bank,
    }


# ─── Utilitaires ─────────────────────────────────────────────────────────────

def format_time_hms(seconds):
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h > 0:
        return f"{h}h{m:02d}m{s:02d}s"
    return f"{m}m{s:02d}s"


# ─── Interface graphique ─────────────────────────────────────────────────────

class MapApp:
    def __init__(self, points, segments, hz, speed_factor, sock, dest, loop):
        self.points = points
        self.segments = segments
        self.hz = hz
        self.speed_factor = speed_factor
        self.sock = sock
        self.dest = dest
        self.loop = loop

        self.running = False
        self.paused = False
        self.stop_event = threading.Event()
        self.current_state = None
        self.marker = None

        self._build_ui()

    def _build_ui(self):
        self.root = tk.Tk()
        self.root.title("gpx2sdvfr - Replay GPX vers SDVFR")
        self.root.geometry("900x700")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # Carte
        self.map_widget = tkintermapview.TkinterMapView(self.root, corner_radius=0)
        self.map_widget.pack(fill=tk.BOTH, expand=True)
        self.map_widget.set_tile_server("https://tile.openstreetmap.org/{z}/{x}/{y}.png")

        # Trace GPX en bleu
        path_coords = [(p.lat, p.lon) for p in self.points]
        self.map_widget.set_path(path_coords, color="blue", width=3)

        # Centrer sur la trace
        lats = [p.lat for p in self.points]
        lons = [p.lon for p in self.points]
        center_lat = (min(lats) + max(lats)) / 2
        center_lon = (min(lons) + max(lons)) / 2

        # Zoom adapte
        lat_range = max(lats) - min(lats)
        lon_range = max(lons) - min(lons)
        span = max(lat_range, lon_range)
        if span > 2:
            zoom = 7
        elif span > 1:
            zoom = 8
        elif span > 0.5:
            zoom = 9
        elif span > 0.2:
            zoom = 10
        elif span > 0.1:
            zoom = 11
        else:
            zoom = 13
        self.map_widget.set_position(center_lat, center_lon)
        self.map_widget.set_zoom(zoom)

        # Marqueur de depart
        self.map_widget.set_marker(self.points[0].lat, self.points[0].lon,
                                   text="DEP", marker_color_circle="green",
                                   marker_color_outside="darkgreen")
        self.map_widget.set_marker(self.points[-1].lat, self.points[-1].lon,
                                   text="ARR", marker_color_circle="orange",
                                   marker_color_outside="darkorange")

        # Barre d'info en bas
        self.info_frame = tk.Frame(self.root, bg="#2b2b2b", height=80)
        self.info_frame.pack(fill=tk.X, side=tk.BOTTOM)
        self.info_frame.pack_propagate(False)

        # Ligne 1 : donnees de vol
        self.flight_label = tk.Label(
            self.info_frame, text="Pret",
            font=("Consolas", 13), fg="white", bg="#2b2b2b", anchor="w"
        )
        self.flight_label.pack(fill=tk.X, padx=10, pady=(8, 0))

        # Ligne 2 : progression et boutons
        bottom_row = tk.Frame(self.info_frame, bg="#2b2b2b")
        bottom_row.pack(fill=tk.X, padx=10, pady=(4, 8))

        self.progress_label = tk.Label(
            bottom_row, text="",
            font=("Consolas", 11), fg="#aaaaaa", bg="#2b2b2b", anchor="w"
        )
        self.progress_label.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self.pause_btn = tk.Button(
            bottom_row, text="Pause", command=self._toggle_pause,
            font=("Arial", 10), width=8
        )
        self.pause_btn.pack(side=tk.RIGHT, padx=(5, 0))

        self.restart_btn = tk.Button(
            bottom_row, text="Redemarrer", command=self._restart,
            font=("Arial", 10), width=10
        )
        self.restart_btn.pack(side=tk.RIGHT, padx=(5, 0))

        self.start_btn = tk.Button(
            bottom_row, text="Demarrer", command=self._start,
            font=("Arial", 10, "bold"), width=10, bg="#4CAF50", fg="white"
        )
        self.start_btn.pack(side=tk.RIGHT)

    def _on_close(self):
        self.stop_event.set()
        self.root.quit()

    def _toggle_pause(self):
        self.paused = not self.paused
        self.pause_btn.config(text="Reprendre" if self.paused else "Pause")

    def _restart(self):
        """Arrete le replay en cours et remet a zero, pret a redemarrer."""
        if self.running:
            self.stop_event.set()
            self.root.after(100, self._restart_after_stop)
        else:
            self._reset_ui()

    def _restart_after_stop(self):
        """Callback appele apres l'arret pour remettre a zero."""
        if self.running:
            self.root.after(100, self._restart_after_stop)
            return
        self._reset_ui()

    def _reset_ui(self):
        """Remet l'interface dans l'etat initial, pret a demarrer."""
        self.stop_event.clear()
        self.paused = False
        self.pause_btn.config(text="Pause")
        self.start_btn.config(state=tk.NORMAL, text="Demarrer")
        self.flight_label.config(text="Pret")
        self.progress_label.config(text="")
        if self.marker is not None:
            self.marker.delete()
            self.marker = None

    def _start(self):
        if self.running:
            return
        self.running = True
        self.stop_event.clear()
        self.start_btn.config(state=tk.DISABLED, text="En cours...")
        thread = threading.Thread(target=self._send_loop, daemon=True)
        thread.start()

    def _update_marker(self, state, pct, remaining):
        """Met a jour la carte et l'info (appele depuis le thread via root.after)."""
        lat, lon = state["lat"], state["lon"]

        # Deplacer le marqueur courant
        if self.marker is not None:
            self.marker.delete()
        self.marker = self.map_widget.set_marker(
            lat, lon, text="",
            marker_color_circle="red", marker_color_outside="darkred"
        )

        spd_kts = state["speed_ms"] / KNOTS_TO_MS
        alt_ft = state["alt"] * 3.28084

        self.flight_label.config(
            text=(
                f"Lat: {lat:9.5f}  Lon: {lon:10.5f}  |  "
                f"Alt: {state['alt']:.0f}m ({alt_ft:.0f}ft)  |  "
                f"Hdg: {state['heading']:03.0f}  |  "
                f"GS: {spd_kts:.0f} kts ({state['speed_ms']:.1f} m/s)"
            )
        )
        self.progress_label.config(
            text=f"{pct:.1f}%  |  ETA: {format_time_hms(remaining)}  |  x{self.speed_factor}"
        )

    def _send_loop(self):
        """Boucle d'envoi UDP avec timing absolu."""
        gpx_total = sum(s["duration"] for s in self.segments)
        replay_total = gpx_total / self.speed_factor
        gpx_base = self.segments[0]["p1"].timestamp

        run = 0
        while not self.stop_event.is_set():
            run += 1
            t0_real = time.monotonic()
            frame_index = 0
            total_frames = max(1, int(replay_total * self.hz))

            for seg in self.segments:
                if self.stop_event.is_set():
                    break

                seg_replay_dur = seg["duration"] / self.speed_factor
                if seg_replay_dur <= 0:
                    continue

                seg_gpx_offset = seg["p1"].timestamp - gpx_base
                seg_start_real = t0_real + seg_gpx_offset / self.speed_factor
                num_frames = max(1, round(seg_replay_dur * self.hz))

                for f_idx in range(num_frames):
                    if self.stop_event.is_set():
                        break

                    # Gestion pause
                    pause_start = None
                    while self.paused and not self.stop_event.is_set():
                        if pause_start is None:
                            pause_start = time.monotonic()
                        time.sleep(0.05)
                    if pause_start is not None:
                        pause_dur = time.monotonic() - pause_start
                        t0_real += pause_dur
                        seg_start_real += pause_dur

                    t = f_idx / num_frames
                    state = interpolate_at(seg, t)

                    # Timing absolu
                    target_real = seg_start_real + (f_idx * seg_replay_dur / num_frames)
                    now = time.monotonic()
                    wait = target_real - now
                    if wait > 0:
                        time.sleep(wait)

                    # Envoi UDP
                    # XGPS2: longitude, latitude, altitude, heading, groundspeed
                    xgps = "XGPS2,{:.6f},{:.6f},{:.1f},{:.1f},{:.1f}".format(
                        state["lon"], state["lat"], state["alt"],
                        state["heading"], state["speed_ms"]
                    )
                    self.sock.sendto(xgps.encode("utf-8"), self.dest)

                    xatt = "XATT2,{:.1f},{:.1f},{:.1f}".format(
                        state["true_heading"], state["pitch"], state["bank"]
                    )
                    self.sock.sendto(xatt.encode("utf-8"), self.dest)

                    # Mise a jour UI (pas a chaque frame pour ne pas surcharger)
                    frame_index += 1
                    if frame_index % max(1, int(self.hz / 2)) == 0 or frame_index <= 1:
                        pct = frame_index / total_frames * 100
                        elapsed = time.monotonic() - t0_real
                        remaining = max(0, replay_total - elapsed)
                        self.root.after(0, self._update_marker, state, pct, remaining)

            if not self.loop or self.stop_event.is_set():
                break

        # Fin
        def _on_done():
            self.start_btn.config(state=tk.NORMAL, text="Demarrer")
            self.running = False
            self.flight_label.config(text="Termine.")
            self.progress_label.config(text="100%")
        self.root.after(0, _on_done)

    def run(self):
        self.root.mainloop()


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Lit un fichier GPX et envoie les positions vers SDVFR "
                    "via UDP (protocole XGPS2/XATT2)."
    )
    parser.add_argument("gpx_file", help="Fichier GPX a lire")
    parser.add_argument("--ip", default="<broadcast>",
                        help="IP de destination (defaut: broadcast)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"Port UDP (defaut: {DEFAULT_PORT})")
    parser.add_argument("--hz", type=float, default=DEFAULT_HZ,
                        help=f"Frequence d'envoi en Hz (defaut: {DEFAULT_HZ})")
    parser.add_argument("--speed", type=float, default=1.0,
                        help="Facteur de vitesse : 2 = deux fois plus vite (defaut: 1.0)")
    parser.add_argument("--loop", action="store_true",
                        help="Boucler la trace indefiniment")
    args = parser.parse_args()

    # Lecture GPX
    print(f"Lecture de {args.gpx_file}...")
    points = parse_gpx(args.gpx_file)
    if not points:
        print("Erreur : aucun point trouve dans le fichier GPX.", file=sys.stderr)
        sys.exit(1)

    has_sdvfr = points[0].speed_kts >= 0
    has_time = points[0].timestamp > 0 and points[-1].timestamp > 0

    print(f"  {len(points)} points charges")
    print(f"  Format : {'SDVFR enrichi (spd/crs/magvar)' if has_sdvfr else 'GPX standard'}")

    if has_time:
        duration = points[-1].timestamp - points[0].timestamp
        print(f"  Duree originale : {format_time_hms(duration)}")
        print(f"  Duree replay :    {format_time_hms(duration / args.speed)} (x{args.speed})")

    total_dist = sum(
        haversine_distance(points[i].lat, points[i].lon,
                           points[i + 1].lat, points[i + 1].lon)
        for i in range(len(points) - 1)
    )
    print(f"  Distance totale : {total_dist / 1000:.1f} km ({total_dist / 1852:.1f} NM)")

    alt_min = min(p.alt for p in points)
    alt_max = max(p.alt for p in points)
    print(f"  Altitude : {alt_min:.0f}m - {alt_max:.0f}m")

    if has_sdvfr:
        speeds = [p.speed_kts for p in points if p.speed_kts > 0]
        if speeds:
            print(f"  Vitesse : {min(speeds):.0f} - {max(speeds):.0f} kts")

    # Segments
    ensure_timestamps(points)
    segments = build_segments(points)
    if not segments:
        print("Erreur : aucun segment valide.", file=sys.stderr)
        sys.exit(1)
    print(f"  {len(segments)} segments prets")

    # Socket UDP
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    if args.ip == "<broadcast>":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        dest = ("255.255.255.255", args.port)
        print(f"\nEnvoi UDP broadcast sur le port {args.port}")
    else:
        dest = (args.ip, args.port)
        print(f"\nEnvoi UDP vers {args.ip}:{args.port}")

    print(f"Frequence : {args.hz} Hz | x{args.speed}")
    print("Ouverture de la carte...")

    # Lancement GUI
    app = MapApp(points, segments, args.hz, args.speed, sock, dest, args.loop)
    try:
        app.run()
    finally:
        sock.close()
        print("Termine.")


if __name__ == "__main__":
    main()
