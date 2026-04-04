"""
gpx2sdvfr.py - Lecteur GPX vers SDVFR via protocole XGPS2/XATT2

Lit un fichier GPX et envoie les positions en UDP sur le port 49002,
en reproduisant le protocole utilise par SDVfrSimLinkerNext.
Affiche la trace sur une carte avec profil vertical et controle de lecture.

Usage:
    python gpx2sdvfr.py trace.gpx
    python gpx2sdvfr.py trace.gpx --ip 192.168.0.126
    python gpx2sdvfr.py trace.gpx --speed 5 --hz 10
    python gpx2sdvfr.py trace.gpx --openaip-key YOUR_KEY
"""

import argparse
import json
import math
import socket
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from dataclasses import dataclass

import PIL.Image
if not hasattr(PIL.Image, "ANTIALIAS"):
    PIL.Image.ANTIALIAS = PIL.Image.LANCZOS

import tkintermapview

EARTH_RADIUS_M = 6_371_000
KNOTS_TO_MS = 0.514444
M_TO_FT = 3.28084
M_TO_NM = 1 / 1852.0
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


def compute_cumulative_distances_nm(points):
    distances = [0.0]
    for i in range(1, len(points)):
        d = haversine_distance(points[i - 1].lat, points[i - 1].lon,
                               points[i].lat, points[i].lon)
        distances.append(distances[-1] + d * M_TO_NM)
    return distances


# ─── Utilitaires ─────────────────────────────────────────────────────────────

def format_time_hms(seconds):
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    if h > 0:
        return f"{h}h{m:02d}m{s:02d}s"
    return f"{m}m{s:02d}s"


def nice_interval(range_val, target_lines):
    if range_val <= 0:
        return 1
    raw = range_val / max(target_lines, 1)
    magnitude = 10 ** math.floor(math.log10(max(raw, 1e-10)))
    normalized = raw / magnitude
    if normalized <= 1:
        nice = 1
    elif normalized <= 2:
        nice = 2
    elif normalized <= 5:
        nice = 5
    else:
        nice = 10
    return nice * magnitude


# ─── Interface graphique ─────────────────────────────────────────────────────

class MapApp:
    def __init__(self, hz, speed_factor, sock, dest, loop,
                 openaip_key=None, points=None, segments=None):
        self.hz = hz
        self.speed_factor = speed_factor
        self.sock = sock
        self.dest = dest
        self.loop = loop
        self.openaip_key = openaip_key

        # Etat de lecture
        self.running = False
        self.paused = False
        self.stop_event = threading.Event()
        self._seek_requested = threading.Event()
        self.start_offset = 0.0
        self.current_gpx_offset = 0.0
        self.marker = None
        self._updating_slider = False
        self._profile_cursor_id = None
        self._profile_dot_id = None
        self._prof = None
        self._map_path = None
        self._map_markers = []

        # Donnees GPX (peuvent etre None au demarrage)
        self.points = None
        self.segments = None
        self.cum_distances = None
        self.total_distance_nm = 0
        self.total_gpx_time = 0
        self.gpx_base = 0

        self._build_ui()

        # Charger le GPX si fourni en argument
        if points and segments:
            self._set_gpx_data(points, segments)

    def _set_gpx_data(self, points, segments):
        """Charge un nouveau jeu de donnees GPX dans l'interface."""
        # Arreter tout replay en cours
        if self.running:
            self.stop_event.set()
            time.sleep(0.15)

        self.points = points
        self.segments = segments
        self.cum_distances = compute_cumulative_distances_nm(points)
        self.total_distance_nm = self.cum_distances[-1]
        self.total_gpx_time = sum(s["duration"] for s in segments)
        self.gpx_base = segments[0]["p1"].timestamp

        self.running = False
        self.paused = False
        self.stop_event.clear()
        self._seek_requested.clear()
        self.start_offset = 0.0
        self.current_gpx_offset = 0.0

        # Nettoyer la carte
        if self._map_path:
            self._map_path.delete()
            self._map_path = None
        for m in self._map_markers:
            m.delete()
        self._map_markers.clear()
        if self.marker:
            self.marker.delete()
            self.marker = None

        # Tracer la nouvelle route
        path_coords = [(p.lat, p.lon) for p in points]
        self._map_path = self.map_widget.set_path(path_coords, color="#0066cc", width=3)

        # Centrer et zoomer
        lats = [p.lat for p in points]
        lons = [p.lon for p in points]
        center_lat = (min(lats) + max(lats)) / 2
        center_lon = (min(lons) + max(lons)) / 2
        span = max(max(lats) - min(lats), max(lons) - min(lons))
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

        # Marqueurs DEP / ARR
        m1 = self.map_widget.set_marker(points[0].lat, points[0].lon,
                                        text="DEP", marker_color_circle="green",
                                        marker_color_outside="darkgreen")
        m2 = self.map_widget.set_marker(points[-1].lat, points[-1].lon,
                                        text="ARR", marker_color_circle="orange",
                                        marker_color_outside="darkorange")
        self._map_markers = [m1, m2]

        # Mettre a jour l'UI
        self.start_btn.config(state=tk.NORMAL, text="Demarrer")
        self.pause_btn.config(text="Pause")
        self.flight_label.config(
            text="Pret  -  Cliquez sur la carte ou le profil pour positionner la lecture"
        )
        self.progress_label.config(text="")
        self._updating_slider = True
        self.seek_var.set(0)
        self._updating_slider = False
        self.seek_scale.config(state=tk.NORMAL)

        # Redessiner le profil
        self.root.after_idle(self._draw_profile)

    def _open_gpx_file(self):
        filepath = filedialog.askopenfilename(
            title="Ouvrir un fichier GPX",
            filetypes=[("Fichiers GPX", "*.gpx"), ("Tous les fichiers", "*.*")]
        )
        if not filepath:
            return

        print(f"Lecture de {filepath}...")
        points = parse_gpx(filepath)
        if not points:
            self.flight_label.config(text="Erreur : aucun point trouve dans le fichier GPX.")
            return

        has_sdvfr = points[0].speed_kts >= 0
        print(f"  {len(points)} points charges")
        print(f"  Format : {'SDVFR enrichi' if has_sdvfr else 'GPX standard'}")

        ensure_timestamps(points)
        segments = build_segments(points)
        if not segments:
            self.flight_label.config(text="Erreur : aucun segment valide.")
            return
        print(f"  {len(segments)} segments prets")

        total_dist = sum(
            haversine_distance(points[i].lat, points[i].lon,
                               points[i + 1].lat, points[i + 1].lon)
            for i in range(len(points) - 1)
        )
        print(f"  Distance : {total_dist / 1852:.1f} NM")

        self.root.title(f"gpx2sdvfr - {filepath.split('/')[-1].split(chr(92))[-1]}")
        self._set_gpx_data(points, segments)

    def _build_ui(self):
        self.root = tk.Tk()
        self.root.title("gpx2sdvfr - Replay GPX vers SDVFR")
        self.root.geometry("1100x850")
        self.root.configure(bg="#2b2b2b")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        # Layout en grid : carte / profil / slider / controles
        self.root.grid_rowconfigure(0, weight=3)
        self.root.grid_rowconfigure(1, weight=1, minsize=160)
        self.root.grid_rowconfigure(2, weight=0)
        self.root.grid_rowconfigure(3, weight=0)
        self.root.grid_columnconfigure(0, weight=1)

        # ── Carte ──
        self.map_widget = tkintermapview.TkinterMapView(
            self.root, width=1100, height=500, corner_radius=0
        )
        self.map_widget.grid(row=0, column=0, sticky="nsew")

        # Fond gris CartoDB Positron (gratuit)
        self.map_widget.set_tile_server(
            "https://a.basemaps.cartocdn.com/light_all/{z}/{x}/{y}.png"
        )

        # Overlay OpenAIP si cle fournie
        if self.openaip_key:
            self.map_widget.set_overlay_tile_server(
                "https://api.tiles.openaip.net/api/data/openaip/{z}/{x}/{y}.png"
                f"?apiKey={self.openaip_key}"
            )

        # Position initiale (France)
        self.map_widget.set_position(46.5, 2.5)
        self.map_widget.set_zoom(6)

        # Clic sur la carte pour positionner la lecture
        self.map_widget.add_left_click_map_command(self._on_map_click)

        # ── Profil vertical ──
        self.profile_canvas = tk.Canvas(self.root, bg="#1a1a2e", highlightthickness=0)
        self.profile_canvas.grid(row=1, column=0, sticky="nsew")
        self.profile_canvas.bind("<Button-1>", self._on_profile_click)
        self.profile_canvas.bind("<Configure>", lambda e: self.root.after_idle(self._draw_profile))

        # ── Slider de progression ──
        slider_frame = tk.Frame(self.root, bg="#2b2b2b")
        slider_frame.grid(row=2, column=0, sticky="ew")

        self.seek_var = tk.DoubleVar(value=0)
        self.seek_scale = tk.Scale(
            slider_frame, from_=0, to=1000, orient=tk.HORIZONTAL,
            variable=self.seek_var, showvalue=False,
            bg="#2b2b2b", fg="white", troughcolor="#555",
            highlightbackground="#2b2b2b", activebackground="#888",
            sliderrelief=tk.FLAT
        )
        self.seek_scale.pack(fill=tk.X, padx=10, pady=(2, 0))
        self.seek_scale.bind("<ButtonRelease-1>", self._on_seek_release)
        self.seek_scale.config(state=tk.DISABLED)

        # ── Barre d'info et controles ──
        self.info_frame = tk.Frame(self.root, bg="#2b2b2b")
        self.info_frame.grid(row=3, column=0, sticky="ew")

        self.flight_label = tk.Label(
            self.info_frame,
            text="Ouvrez un fichier GPX pour commencer",
            font=("Consolas", 12), fg="white", bg="#2b2b2b", anchor="w"
        )
        self.flight_label.pack(fill=tk.X, padx=10, pady=(6, 0))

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

        self.open_btn = tk.Button(
            bottom_row, text="Ouvrir GPX...", command=self._open_gpx_file,
            font=("Arial", 10), width=12
        )
        self.open_btn.pack(side=tk.RIGHT, padx=(0, 10))

    # ── Profil : dessin ──────────────────────────────────────────────────────

    def _draw_profile(self):
        c = self.profile_canvas
        c.delete("all")
        self._profile_cursor_id = None
        self._profile_dot_id = None

        w = c.winfo_width()
        h = c.winfo_height()
        if w < 100 or h < 50:
            return

        if not self.points:
            c.create_text(w // 2, h // 2, text="Aucun fichier GPX charge",
                          fill="#555", font=("Consolas", 12))
            return

        ml, mr, mt, mb = 55, 15, 12, 28
        pw = w - ml - mr
        ph = h - mt - mb
        if pw <= 0 or ph <= 0:
            return

        total_nm = self.total_distance_nm
        alts_ft = [p.alt * M_TO_FT for p in self.points]
        alt_min_data = min(alts_ft)
        alt_max_data = max(alts_ft)

        has_ground = any(p.ground_ele > 0 for p in self.points)
        if has_ground:
            ground_ft = [p.ground_ele * M_TO_FT for p in self.points]
            alt_min_data = min(alt_min_data, min(ground_ft))

        alt_range = max(alt_max_data - alt_min_data, 100)
        alt_min_disp = max(0, alt_min_data - alt_range * 0.1)
        alt_max_disp = alt_max_data + alt_range * 0.1
        alt_range_disp = alt_max_disp - alt_min_disp

        self._prof = {
            "ml": ml, "pw": pw, "mt": mt, "ph": ph,
            "total_nm": total_nm,
            "alt_min": alt_min_disp, "alt_range": alt_range_disp,
        }

        def x_px(nm):
            return ml + (nm / total_nm * pw) if total_nm > 0 else ml

        def y_px(ft):
            return mt + ph - ((ft - alt_min_disp) / alt_range_disp * ph)

        # Zone de traçage
        c.create_rectangle(ml, mt, ml + pw, mt + ph, fill="#1a1a2e", outline="#444")

        # Grille altitude (horizontale)
        alt_iv = nice_interval(alt_range_disp, 5)
        alt_g = math.ceil(alt_min_disp / alt_iv) * alt_iv
        while alt_g <= alt_max_disp:
            y = y_px(alt_g)
            if mt + 2 < y < mt + ph - 2:
                c.create_line(ml, y, ml + pw, y, fill="#333", dash=(2, 4))
                c.create_text(ml - 5, y, text=f"{int(alt_g)}", anchor="e",
                              fill="#888", font=("Consolas", 8))
            alt_g += alt_iv

        # Label axe Y
        c.create_text(8, mt + ph // 2, text="ft", anchor="w",
                      fill="#aaa", font=("Consolas", 9))

        # Grille distance (verticale)
        nm_iv = nice_interval(total_nm, 8)
        nm_g = nm_iv
        while nm_g < total_nm:
            x = x_px(nm_g)
            if ml + 2 < x < ml + pw - 2:
                c.create_line(x, mt, x, mt + ph, fill="#333", dash=(2, 4))
                label = f"{nm_g:.1f}" if nm_iv < 1 else f"{nm_g:.0f}"
                c.create_text(x, mt + ph + 10, text=label, anchor="n",
                              fill="#888", font=("Consolas", 8))
            nm_g += nm_iv

        # Label axe X
        c.create_text(ml + pw - 2, h - 3, text="NM", anchor="se",
                      fill="#aaa", font=("Consolas", 9))

        # Relief au sol (polygone vert fonce)
        if has_ground:
            ground_coords = []
            for i in range(len(self.points)):
                gft = self.points[i].ground_ele * M_TO_FT
                ground_coords.extend([x_px(self.cum_distances[i]), y_px(gft)])
            ground_coords.extend([x_px(total_nm), y_px(alt_min_disp),
                                  x_px(0), y_px(alt_min_disp)])
            c.create_polygon(ground_coords, fill="#2d4a2d", outline="#3d6a3d")

        # Ligne du profil altitude
        profile_coords = []
        for i in range(len(self.points)):
            profile_coords.extend([x_px(self.cum_distances[i]), y_px(alts_ft[i])])
        if len(profile_coords) >= 4:
            c.create_line(profile_coords, fill="#00bfff", width=2)

        # Redessiner le curseur si on a une position courante
        if self.current_gpx_offset > 0:
            self._draw_profile_cursor_at(self.current_gpx_offset)

    def _draw_profile_cursor_at(self, gpx_offset):
        p = self._prof
        if not p:
            return

        c = self.profile_canvas
        target_time = self.gpx_base + gpx_offset

        # Interpoler position sur le profil
        nm = self.cum_distances[-1]
        alt_ft = self.points[-1].alt * M_TO_FT
        for i in range(len(self.points) - 1):
            if target_time <= self.points[i + 1].timestamp:
                dt = self.points[i + 1].timestamp - self.points[i].timestamp
                t = (target_time - self.points[i].timestamp) / dt if dt > 0 else 0
                nm = lerp(self.cum_distances[i], self.cum_distances[i + 1], t)
                alt_ft = lerp(self.points[i].alt, self.points[i + 1].alt, t) * M_TO_FT
                break

        x = p["ml"] + (nm / p["total_nm"] * p["pw"]) if p["total_nm"] > 0 else p["ml"]
        y = p["mt"] + p["ph"] - ((alt_ft - p["alt_min"]) / p["alt_range"] * p["ph"])

        # Supprimer ancien curseur
        if self._profile_cursor_id:
            c.delete(self._profile_cursor_id)
        if self._profile_dot_id:
            c.delete(self._profile_dot_id)

        # Ligne verticale jaune
        self._profile_cursor_id = c.create_line(
            x, p["mt"], x, p["mt"] + p["ph"],
            fill="#ffff00", width=1, dash=(4, 2)
        )
        # Point rouge a l'altitude
        r = 4
        self._profile_dot_id = c.create_oval(
            x - r, y - r, x + r, y + r,
            fill="#ff4444", outline="white", width=1
        )

    # ── Seek : clic carte / profil / slider ──────────────────────────────────

    def _state_at_offset(self, gpx_offset):
        target_time = self.gpx_base + gpx_offset
        for seg in self.segments:
            seg_end = seg["p1"].timestamp + seg["duration"]
            if target_time <= seg_end:
                t = ((target_time - seg["p1"].timestamp) / seg["duration"]
                     if seg["duration"] > 0 else 0)
                return interpolate_at(seg, max(0.0, min(1.0, t)))
        return interpolate_at(self.segments[-1], 1.0)

    def _seek_to_offset(self, gpx_offset):
        gpx_offset = max(0.0, min(gpx_offset, self.total_gpx_time))
        self.start_offset = gpx_offset
        self.current_gpx_offset = gpx_offset

        state = self._state_at_offset(gpx_offset)
        pct = gpx_offset / self.total_gpx_time * 100 if self.total_gpx_time > 0 else 0
        remaining = (self.total_gpx_time - gpx_offset) / self.speed_factor

        self._update_marker(state, pct, remaining)
        self._draw_profile_cursor_at(gpx_offset)

        self._updating_slider = True
        self.seek_var.set(pct * 10)
        self._updating_slider = False

        if self.running:
            self._seek_requested.set()

    def _on_map_click(self, coords):
        if not self.points:
            return
        lat, lon = coords
        best_idx = 0
        best_dist = float("inf")
        for i in range(len(self.points)):
            d = haversine_distance(lat, lon, self.points[i].lat, self.points[i].lon)
            if d < best_dist:
                best_dist = d
                best_idx = i
        gpx_offset = self.points[best_idx].timestamp - self.gpx_base
        self._seek_to_offset(gpx_offset)

    def _on_profile_click(self, event):
        p = self._prof
        if not p or p["pw"] <= 0:
            return
        nm = (event.x - p["ml"]) / p["pw"] * p["total_nm"]
        nm = max(0, min(nm, p["total_nm"]))

        best_idx = 0
        best_diff = abs(self.cum_distances[0] - nm)
        for i in range(1, len(self.cum_distances)):
            diff = abs(self.cum_distances[i] - nm)
            if diff < best_diff:
                best_diff = diff
                best_idx = i

        gpx_offset = self.points[best_idx].timestamp - self.gpx_base
        self._seek_to_offset(gpx_offset)

    def _on_seek_release(self, event):
        if self._updating_slider:
            return
        pct = self.seek_var.get() / 1000.0
        gpx_offset = pct * self.total_gpx_time
        self._seek_to_offset(gpx_offset)

    # ── Controles de lecture ─────────────────────────────────────────────────

    def _on_close(self):
        self.stop_event.set()
        self.root.quit()

    def _toggle_pause(self):
        self.paused = not self.paused
        self.pause_btn.config(text="Reprendre" if self.paused else "Pause")

    def _restart(self):
        if self.running:
            self.stop_event.set()
            self.root.after(100, self._restart_after_stop)
        else:
            self._reset_ui()

    def _restart_after_stop(self):
        if self.running:
            self.root.after(100, self._restart_after_stop)
            return
        self._reset_ui()

    def _reset_ui(self):
        self.stop_event.clear()
        self._seek_requested.clear()
        self.paused = False
        self.start_offset = 0.0
        self.current_gpx_offset = 0.0
        self.pause_btn.config(text="Pause")
        self.start_btn.config(state=tk.NORMAL, text="Demarrer")
        self.flight_label.config(
            text="Pret  -  Cliquez sur la carte ou le profil pour positionner la lecture"
        )
        self.progress_label.config(text="")
        if self.marker is not None:
            self.marker.delete()
            self.marker = None
        self._updating_slider = True
        self.seek_var.set(0)
        self._updating_slider = False
        self._draw_profile()

    def _start(self):
        if self.running or not self.segments:
            return
        self.running = True
        self.stop_event.clear()
        self._seek_requested.clear()
        self.start_btn.config(state=tk.DISABLED, text="En cours...")
        thread = threading.Thread(target=self._send_loop, daemon=True)
        thread.start()

    def _update_marker(self, state, pct, remaining):
        lat, lon = state["lat"], state["lon"]

        if self.marker is not None:
            self.marker.delete()
        self.marker = self.map_widget.set_marker(
            lat, lon, text="",
            marker_color_circle="red", marker_color_outside="darkred"
        )

        spd_kts = state["speed_ms"] / KNOTS_TO_MS
        alt_ft = state["alt"] * M_TO_FT

        # Trouver la distance courante en NM
        cur_nm = 0.0
        target_time = self.gpx_base + self.current_gpx_offset
        for i in range(len(self.points) - 1):
            if target_time <= self.points[i + 1].timestamp:
                dt = self.points[i + 1].timestamp - self.points[i].timestamp
                t = (target_time - self.points[i].timestamp) / dt if dt > 0 else 0
                cur_nm = lerp(self.cum_distances[i], self.cum_distances[i + 1], t)
                break
        else:
            cur_nm = self.cum_distances[-1]

        self.flight_label.config(
            text=(
                f"Lat: {lat:9.5f}  Lon: {lon:10.5f}  |  "
                f"Alt: {alt_ft:.0f} ft  |  "
                f"Hdg: {state['heading']:03.0f}  |  "
                f"GS: {spd_kts:.0f} kts  |  "
                f"Dist: {cur_nm:.1f} NM"
            )
        )
        self.progress_label.config(
            text=f"{pct:.1f}%  |  ETA: {format_time_hms(remaining)}  |  x{self.speed_factor}"
        )

    # ── Boucle d'envoi UDP (avec support du seek) ────────────────────────────

    def _send_loop(self):
        gpx_total = self.total_gpx_time
        gpx_base = self.gpx_base
        replay_total = gpx_total / self.speed_factor

        while not self.stop_event.is_set():
            self._seek_requested.clear()
            start_offset = self.start_offset

            # Trouver le segment de depart
            start_gpx_time = gpx_base + start_offset
            seg_start_idx = 0
            initial_t = 0.0
            for i, seg in enumerate(self.segments):
                seg_end_time = seg["p1"].timestamp + seg["duration"]
                if start_gpx_time <= seg_end_time:
                    seg_start_idx = i
                    d = seg["duration"]
                    initial_t = (start_gpx_time - seg["p1"].timestamp) / d if d > 0 else 0
                    initial_t = max(0.0, min(1.0, initial_t))
                    break

            # t0_real : temps reel correspondant au debut GPX
            t0_real = time.monotonic() - start_offset / self.speed_factor
            total_frames = max(1, int(replay_total * self.hz))

            for seg_idx in range(seg_start_idx, len(self.segments)):
                if self.stop_event.is_set() or self._seek_requested.is_set():
                    break

                seg = self.segments[seg_idx]
                seg_gpx_offset = seg["p1"].timestamp - gpx_base
                seg_replay_dur = seg["duration"] / self.speed_factor
                if seg_replay_dur <= 0:
                    continue

                seg_start_real = t0_real + seg_gpx_offset / self.speed_factor
                num_frames = max(1, round(seg_replay_dur * self.hz))

                start_frame = 0
                if seg_idx == seg_start_idx and initial_t > 0:
                    start_frame = int(initial_t * num_frames)

                for f_idx in range(start_frame, num_frames):
                    if self.stop_event.is_set() or self._seek_requested.is_set():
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
                    elif wait < -0.5:
                        continue

                    # Envoi UDP
                    xgps = "XGPS2,{:.6f},{:.6f},{:.1f},{:.1f},{:.1f}".format(
                        state["lon"], state["lat"], state["alt"],
                        state["heading"], state["speed_ms"]
                    )
                    self.sock.sendto(xgps.encode("utf-8"), self.dest)

                    xatt = "XATT2,{:.1f},{:.1f},{:.1f}".format(
                        state["true_heading"], state["pitch"], state["bank"]
                    )
                    self.sock.sendto(xatt.encode("utf-8"), self.dest)

                    # Mise a jour UI
                    gpx_offset = seg_gpx_offset + t * seg["duration"]
                    self.current_gpx_offset = gpx_offset

                    if f_idx % max(1, int(self.hz / 2)) == 0 or f_idx == start_frame:
                        pct = gpx_offset / gpx_total * 100
                        remaining = max(0, (gpx_total - gpx_offset) / self.speed_factor)
                        self.root.after(0, self._update_marker, state, pct, remaining)
                        self.root.after(0, self._draw_profile_cursor_at, gpx_offset)
                        self.root.after(0, self._update_slider_from_playback, gpx_offset)

                # Reset initial_t pour les segments suivants
                initial_t = 0.0

            if self._seek_requested.is_set():
                continue

            if not self.loop or self.stop_event.is_set():
                break

        def _on_done():
            self.start_btn.config(state=tk.NORMAL, text="Demarrer")
            self.running = False
            if not self._seek_requested.is_set():
                self.flight_label.config(text="Termine.")
                self.progress_label.config(text="100%")
        self.root.after(0, _on_done)

    def _update_slider_from_playback(self, gpx_offset):
        self._updating_slider = True
        pct = gpx_offset / self.total_gpx_time * 100 if self.total_gpx_time > 0 else 0
        self.seek_var.set(pct * 10)
        self._updating_slider = False

    def run(self):
        self.root.mainloop()


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Lit un fichier GPX et envoie les positions vers SDVFR "
                    "via UDP (protocole XGPS2/XATT2)."
    )
    parser.add_argument("gpx_file", nargs="?", default=None,
                        help="Fichier GPX a lire (optionnel, peut etre ouvert depuis le GUI)")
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
    parser.add_argument("--openaip-key", default="ac62fe95eb5c2a64b31c602042fcdce9",
                        help="Cle API OpenAIP pour l'overlay aeronautique "
                             "(defaut: cle demo integree)")
    parser.add_argument("--no-openaip", action="store_true",
                        help="Desactiver l'overlay OpenAIP")
    args = parser.parse_args()

    # Lecture GPX (optionnel)
    points = None
    segments = None
    if args.gpx_file:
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
        print(f"  Altitude : {alt_min:.0f}m - {alt_max:.0f}m "
              f"({alt_min * M_TO_FT:.0f}ft - {alt_max * M_TO_FT:.0f}ft)")

        if has_sdvfr:
            speeds = [p.speed_kts for p in points if p.speed_kts > 0]
            if speeds:
                print(f"  Vitesse : {min(speeds):.0f} - {max(speeds):.0f} kts")

        ensure_timestamps(points)
        segments = build_segments(points)
        if not segments:
            print("Erreur : aucun segment valide.", file=sys.stderr)
            sys.exit(1)
        print(f"  {len(segments)} segments prets")
    else:
        print("Aucun fichier GPX specifie - utilisez le bouton 'Ouvrir GPX...' dans l'interface.")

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
    openaip_key = args.openaip_key if not args.no_openaip else None
    if openaip_key:
        print("Overlay OpenAIP active")
    print("Ouverture de la carte...")

    # Lancement GUI
    app = MapApp(args.hz, args.speed, sock, dest, args.loop,
                 openaip_key=openaip_key, points=points, segments=segments)
    try:
        app.run()
    finally:
        sock.close()
        print("Termine.")


if __name__ == "__main__":
    main()
