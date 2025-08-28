import tkinter as tk
from tkinter import ttk, messagebox
import requests, re, threading, time, logging
from datetime import datetime
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
import matplotlib.pyplot as plt
from collections import deque
import winsound  # Windows beep
from PIL import Image, ImageTk
from io import BytesIO

# -------------------- Configuration YOUR IP--------------------
DEVICES = {
    "http://192.168.0.100": "PS3 1",
}

REFRESH_INTERVAL = 15.0      # seconds (used as baseline interval inside workers)
SLOW_THRESHOLD = 4.0         # seconds: response > this => backoff
BACKOFF_SECONDS = 60         # backoff when slow
PAUSE_AFTER_GAME_CHANGE = 20 # seconds: pause when a game change detected
HISTORY_LEN = 30
LOG_FILE = "ps3_monitor.log"

# -------------------- Logging --------------------
logging.basicConfig(filename=LOG_FILE,
                    level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")

# -------------------- Parsing functions --------------------
def fetch_cpursx_html(base_url, timeout=2):
    """Return HTML text from /cpursx.ps3 or raise."""
    r = requests.get(base_url.rstrip("/") + "/cpursx.ps3", timeout=timeout)
    r.raise_for_status()
    return r.text

def parse_cpursx(html):
    cpu_m = re.search(r"CPU[:\s]*([0-9]{1,3})", html)
    rsx_m = re.search(r"RSX[:\s]*([0-9]{1,3})", html)
    fan_m = re.search(r"([0-9]{1,3})\s*%", html)
    cpu = int(cpu_m.group(1)) if cpu_m else 0
    rsx = int(rsx_m.group(1)) if rsx_m else 0
    fan = int(fan_m.group(1)) if fan_m else 0
    return cpu, rsx, fan

def fetch_cpursx(base_url, timeout=2):
    try:
        html = fetch_cpursx_html(base_url, timeout=timeout)
        return parse_cpursx(html)
    except Exception as e:
        logging.debug(f"{base_url} fetch_cpursx error: {e}")
        return 0, 0, 0

def fetch_game_status(base_url, timeout=2):
    endpoints = ["/home.ps3mapi", "/index.ps3", "/index.html", "/"]
    headers = {"User-Agent": "ps3-monitor/1.0"}
    for ep in endpoints:
        url = base_url.rstrip("/") + ep
        try:
            r = requests.get(url, timeout=timeout, headers=headers)
            if r.status_code != 200:
                continue
            html = r.text
            id_match = re.search(r"\b(BL[USJE][A-Z0-9]{5}|BLES[A-Z0-9]{5}|BLUS[A-Z0-9]{5}|NP[UB][A-Z0-9]{7,9})\b", html, re.I)
            if id_match:
                return id_match.group(1).strip()
            # fallback to <title>
            title_m = re.search(r"<title[^>]*>([^<]+)</title>", html, re.I)
            if title_m:
                t = title_m.group(1).strip()
                if t and not re.search(r"webman|home|index", t, re.I):
                    return t
        except Exception as e:
            logging.debug(f"{base_url}{ep} fetch_game_status error: {e}")
            continue
    return "Idle / XMB"

def fetch_firmware(base_url, timeout=2):
    endpoints = ["/cpursx.ps3", "/home.ps3mapi", "/index.ps3"]
    headers = {"User-Agent": "ps3-monitor/1.0"}
    for ep in endpoints:
        url = base_url.rstrip("/") + ep
        try:
            r = requests.get(url, timeout=timeout, headers=headers)
            if r.status_code != 200: continue
            html = r.text
            m = re.search(r"Firmware[:\s]+([0-9\.]+)\s*(CEX|DEX)?\s*(HEN)?", html, re.I)
            if m:
                version = m.group(1)
                type_fw = m.group(2) or ""
                hen = m.group(3) or ""
                return f"{version} {type_fw} {hen}".strip()
        except Exception as e:
            logging.debug(f"{base_url}{ep} fetch_firmware error: {e}")
            continue
    return "Unknown"

def fetch_startup(base_url, timeout=2):
    try:
        html = fetch_cpursx_html(base_url, timeout=timeout)
        m = re.search(r'<label title="Startup">.*?</label>\s*(\d{2}:\d{2}:\d{2})', html)
        if m: return m.group(1)
    except Exception as e:
        logging.debug(f"{base_url} fetch_startup error: {e}")
    return "--:--:--"

def fetch_hdd_free(base_url, timeout=2):
    try:
        html = fetch_cpursx_html(base_url, timeout=timeout)
        m = re.search(r'HDD[:\s]+([0-9\.]+\s*GB free)', html)
        if m: return m.group(1)
        m2 = re.search(r'<a class="s".*?dev_hdd0.*?>(HDD:\s*[0-9\.]+\s*GB free)</a>', html)
        if m2: return m2.group(1)
    except Exception as e:
        logging.debug(f"{base_url} fetch_hdd_free error: {e}")
    return "Unknown"

def fetch_uptime_from_startup(base_url, timeout=2):
    """Parse Startup HH:MM:SS from cpursx and return seconds (if provided as hh:mm:ss)."""
    try:
        html = fetch_cpursx_html(base_url, timeout=timeout)
        m = re.search(r'<label title="Startup">.*?</label>\s*(\d{2}):(\d{2}):(\d{2})', html)
        if m:
            h, mm, s = map(int, m.groups())
            return h*3600 + mm*60 + s
    except Exception as e:
        logging.debug(f"{base_url} fetch_uptime_from_startup error: {e}")
    return 0

def format_duration(seconds):
    h = seconds // 3600; m = (seconds % 3600)//60; s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"

def get_color(value, kind="temp"):
    if kind=="temp":
        return "green" if value<60 else "orange" if value<80 else "red"
    elif kind=="fan":
        return "red" if value<40 else "orange" if value<70 else "green"
    return "gray"

def send_ps3_notify(ip, msg="Timer Habis", snd="3", icon=0):
    # try both common query styles
    try:
        params = {"msg": msg, "snd": snd, "icon": icon}
        requests.get(f"{ip.rstrip('/')}/notify.ps3mapi", params=params, timeout=2)
    except Exception:
        try:
            # fallback style (older implementations)
            requests.get(f"{ip.rstrip('/')}/notify.ps3mapi?text={msg.replace(' ','+')}&option={snd}", timeout=2)
        except Exception:
            logging.debug(f"{ip} failed to send notify")

# -------------------- ICON0 Fetch --------------------
def fetch_icon0(ip, game_id, width=120):
    """Fetch ICON0.PNG dari game_id di PS3, resize ke width x width, return PIL Image atau None."""
    if not game_id or game_id.lower() in ["idle / xmb", "--"]:
        return None
    url = f"{ip.rstrip('/')}/dev_hdd0/game/{game_id}/ICON0.PNG"
    try:
        r = requests.get(url, timeout=2)
        if r.status_code == 200 and r.headers.get("content-type","").startswith("image"):
            img = Image.open(BytesIO(r.content))
            img = img.resize((width, width), Image.ANTIALIAS)
            return img
    except Exception as e:
        logging.debug(f"{ip} fetch_icon0 {game_id} failed: {e}")
    return None

# -------------------- GUI App --------------------
class MonitorApp(tk.Tk):
    def __init__(self, devices):
        super().__init__()
        self.title("PS3 Monitor (workers + backoff) - Dark")
        self.configure(bg="#1e1e2f")
        self.geometry("1250x900")
        self.devices = {}         # maps ip -> widget dict
        self.worker_flags = {}    # per-device control flags (used by workers)
        self.alarm_flags = {}     # alarm control per-device

        container = tk.Frame(self, bg="#1e1e2f")
        container.pack(fill="both", expand=True, padx=10, pady=10)

        # build UI cards
        for idx, (ip, name) in enumerate(devices.items()):
            frame = tk.Frame(container, bg="#2c2c4c", bd=2, relief="ridge")
            frame.grid(row=idx//2, column=idx%2, padx=6, pady=6, sticky="nsew")
            frame.columnconfigure(0, weight=1)
            frame.columnconfigure(1, weight=1)
            frame.columnconfigure(2, weight=1)
            frame.columnconfigure(3, weight=1)
            frame.columnconfigure(4, weight=1)
            frame.columnconfigure(5, weight=1)

            # title + controls (shutdown/restart top-right)
            lbl_title = tk.Label(frame, text=f"{name} ({ip})", font=("Consolas",12,"bold"),
                                 fg="#d07fff", bg="#2c2c4c")
            lbl_title.grid(row=0, column=0, columnspan=4, sticky="w", padx=6, pady=4)
            btn_shutdown = ttk.Button(frame, text="Shutdown", command=lambda ip=ip: control_ps3(ip,"shutdown"))
            btn_shutdown.grid(row=0, column=4, sticky="e", padx=4)
            btn_restart = ttk.Button(frame, text="Restart", command=lambda ip=ip: control_ps3(ip,"restart"))
            btn_restart.grid(row=0, column=5, sticky="e", padx=4)

            # labels
            labels = {}
            row_offset = 1
            for i, key in enumerate(["status","cpu","rsx","fan","game","uptime","startup","firmware","hdd"], start=row_offset):
                lbl = tk.Label(frame, text=f"{key.capitalize()}: --", font=("Consolas",10,"bold"),
                               fg="#d07fff", bg="#2c2c4c", anchor="w")
                lbl.grid(row=i, column=0, columnspan=6, sticky="w", padx=6)
                labels[key] = lbl

            # ICON0 label
            icon_label = tk.Label(frame, bg="#2c2c4c")
            icon_label.grid(row=row_offset+4, column=5, sticky="w", padx=4, pady=2)

            # timer & alarm UI
            timer_lbl = tk.Label(frame, text="Timer: --:--", font=("Consolas",10,"bold"),
                                 fg="#d07fff", bg="#2c2c4c")
            timer_lbl.grid(row=10, column=0, columnspan=3, sticky="w", padx=6)
            timer_entry = tk.Entry(frame, width=6)
            timer_entry.grid(row=11, column=0, sticky="w", padx=6)
            timer_entry.insert(0, "30")
            btn_start_timer = ttk.Button(frame, text="Start Timer", command=lambda ip=ip: self.start_timer(ip))
            btn_start_timer.grid(row=11, column=1, sticky="w", padx=4)
            btn_stop_timer = ttk.Button(frame, text="Stop Timer", command=lambda ip=ip: self.stop_timer(ip))
            btn_stop_timer.grid(row=11, column=2, sticky="w", padx=4)
            btn_stop_alarm = ttk.Button(frame, text="Stop Alarm", command=lambda ip=ip: self.stop_alarm(ip))
            btn_stop_alarm.grid(row=11, column=3, sticky="w", padx=4)

            # stopwatch
            sw_lbl = tk.Label(frame, text="Stopwatch: 00:00:00", font=("Consolas",10,"bold"),
                              fg="#d07fff", bg="#2c2c4c")
            sw_lbl.grid(row=12, column=0, columnspan=3, sticky="w", padx=6)
            btn_sw_start = ttk.Button(frame, text="Start SW", command=lambda ip=ip: self.start_stopwatch(ip))
            btn_sw_start.grid(row=13, column=0, sticky="w", padx=4)
            btn_sw_pause = ttk.Button(frame, text="Pause SW", command=lambda ip=ip: self.pause_stopwatch(ip))
            btn_sw_pause.grid(row=13, column=1, sticky="w", padx=4)
            btn_sw_reset = ttk.Button(frame, text="Reset SW", command=lambda ip=ip: self.reset_stopwatch(ip))
            btn_sw_reset.grid(row=13, column=2, sticky="w", padx=4)

            # chart (dark)
            fig, ax = plt.subplots(figsize=(5,1.6))
            fig.patch.set_facecolor("#1e1e2f")
            ax.set_facecolor("#1e1e2f")
            ax.tick_params(colors="#d07fff")
            for spine in ax.spines.values():
                spine.set_color("#3a2a4a")
            ax.set_ylim(0, 100)
            ax.set_xlim(0, HISTORY_LEN)
            ax.set_xticks([])
            ax.set_yticks([0, 50, 100])
            line_cpu, = ax.plot([], [], label="CPU", color="#ff5fff", linewidth=2)
            line_rsx, = ax.plot([], [], label="RSX", color="#5fffef", linewidth=2)
            line_fan, = ax.plot([], [], label="Fan", color="#ffff5f", linewidth=2)
            canvas = FigureCanvasTkAgg(fig, master=frame)
            canvas.get_tk_widget().grid(row=14, column=0, columnspan=6, pady=6)

            # store widgets & state
            self.devices[ip] = {
                "labels": labels,
                "timer_label": timer_lbl, "timer_entry": timer_entry, "timer_running": False,
                "alarm_running": False,
                "sw_running": False, "sw_seconds": 0, "stopwatch_label": sw_lbl,
                "cpu_hist": deque(maxlen=HISTORY_LEN), "rsx_hist": deque(maxlen=HISTORY_LEN),
                "fan_hist": deque(maxlen=HISTORY_LEN), "lines": (line_cpu, line_rsx, line_fan),
                "canvas": canvas, "last_game": None,
                "icon_label": icon_label, "icon_image": None
            }
            self.worker_flags[ip] = {"running": True}
            self.alarm_flags[ip] = False

        # start per-device workers
        for ip in list(self.devices.keys()):
            t = threading.Thread(target=self.device_worker, args=(ip,), daemon=True)
            t.start()

    # -------------------- Worker (per-device) --------------------
    def device_worker(self, ip):
        last_game = None
        while self.worker_flags.get(ip, {}).get("running", False):
            start_time = time.time()
            data = {"online": False, "cpu": 0, "rsx": 0, "fan": 0,
                    "game": "Idle / XMB", "uptime": 0, "startup": "--:--:--",
                    "firmware": "Unknown", "hdd": "Unknown", "response_time": 0, "status_code": None}
            try:
                # quick cpursx fetch (fast)
                t0 = time.time()
                r = requests.get(ip.rstrip("/") + "/cpursx.ps3", timeout=2)
                rt = time.time() - t0
                data["response_time"] = rt
                data["status_code"] = r.status_code
                logging.info(f"{ip} cpursx status={r.status_code} rtime={rt:.3f}s")
                if r.status_code == 200:
                    data["online"] = True
                    cpu, rsx, fan = parse_cpursx(r.text)
                    data["cpu"], data["rsx"], data["fan"] = cpu, rsx, fan
                    # startup/hdd available in same page
                    m_startup = re.search(r'<label title="Startup">.*?</label>\s*(\d{2}:\d{2}:\d{2})', r.text)
                    if m_startup:
                        data["startup"] = m_startup.group(1)
                    m_hdd = re.search(r'HDD[:\s]+([0-9\.]+\s*GB free)', r.text)
                    if m_hdd:
                        data["hdd"] = m_hdd.group(1)
                else:
                    data["online"] = False
            except Exception as e:
                rt = time.time() - start_time
                data["response_time"] = rt
                logging.warning(f"{ip} cpursx request error: {e} (rtime={rt:.3f}s)")

            # game status (may be slower) - separate request
            try:
                t1 = time.time()
                game = fetch_game_status(ip, timeout=2)
                gt = time.time() - t1
                logging.info(f"{ip} game fetch rtime={gt:.3f}s game={game}")
                if game:
                    data["game"] = game
            except Exception as e:
                logging.debug(f"{ip} fetch_game_status error: {e}")

            # firmware/hdd/uptime (non-critical)
            try:
                data["firmware"] = fetch_firmware(ip, timeout=1)
            except Exception:
                pass
            try:
                data["hdd"] = fetch_hdd_free(ip, timeout=1)
            except Exception:
                pass
            try:
                data["uptime"] = fetch_uptime_from_startup(ip, timeout=1)
            except Exception:
                pass

            # push update to GUI thread
            try:
                self.after(0, lambda ip=ip, d=data: self.apply_update(ip, d))
            except Exception as e:
                logging.error(f"apply_update scheduling failed: {e}")

            # adaptive logic: backoff if slow
            if data["response_time"] > SLOW_THRESHOLD:
                logging.info(f"{ip} slow response ({data['response_time']:.2f}s). Backoff {BACKOFF_SECONDS}s.")
                time.sleep(BACKOFF_SECONDS)
                # continue loop after backoff
                last_game = data["game"]
                continue

            # pause when game changes (to avoid hammering during transitions)
            if self.devices[ip]["last_game"] is None:
                self.devices[ip]["last_game"] = data["game"]
            elif data["game"] != self.devices[ip]["last_game"]:
                logging.info(f"{ip} game changed {self.devices[ip]['last_game']} -> {data['game']}. Pause {PAUSE_AFTER_GAME_CHANGE}s")
                self.devices[ip]["last_game"] = data["game"]
                time.sleep(PAUSE_AFTER_GAME_CHANGE)
                continue

            # normal sleep interval
            elapsed = time.time() - start_time
            to_sleep = max(0.2, REFRESH_INTERVAL - elapsed)
            time.sleep(to_sleep)

    # -------------------- GUI apply update (runs in main thread) --------------------
    def apply_update(self, ip, data):
        dev = self.devices.get(ip)
        if not dev:
            return
        labels = dev["labels"]
        labels["status"].config(text=f"Status: {'ON' if data.get('online') else 'OFF'}",
                                fg="green" if data.get("online") else "red")
        if data.get("online"):
            cpu = data.get("cpu", 0)
            rsx = data.get("rsx", 0)
            fan = data.get("fan", 0)
            labels["cpu"].config(text=f"CPU: {cpu} °C", fg=get_color(cpu, "temp"))
            labels["rsx"].config(text=f"RSX: {rsx} °C", fg=get_color(rsx, "temp"))
            labels["fan"].config(text=f"Fan: {fan} %", fg=get_color(fan, "fan"))
            labels["game"].config(text=f"Game: {data.get('game','Idle / XMB')}")
            labels["uptime"].config(text=f"Uptime: {format_duration(data.get('uptime',0))}")
            labels["startup"].config(text=f"Startup: {data.get('startup','--:--:--')}")
            labels["firmware"].config(text=f"Firmware: {data.get('firmware','Unknown')}")
            labels["hdd"].config(text=f"HDD Free: {data.get('hdd','Unknown')}")
            # update histories & chart (then schedule draw idle)
            dev["cpu_hist"].append(data.get("cpu",0))
            dev["rsx_hist"].append(data.get("rsx",0))
            dev["fan_hist"].append(data.get("fan",0))
            x = list(range(len(dev["cpu_hist"])))
            for line, arr in zip(dev["lines"], [dev["cpu_hist"], dev["rsx_hist"], dev["fan_hist"]]):
                line.set_data(x, list(arr))
            try:
                ax = dev["lines"][0].axes
                ax.relim()
                ax.autoscale_view()
            except Exception:
                pass
            try:
                dev["canvas"].draw_idle()
            except Exception:
                try:
                    dev["canvas"].draw()
                except Exception:
                    pass

            # -------------------- Update ICON0.PNG --------------------
            def update_icon():
                img = fetch_icon0(ip, data.get("game"), width=50)
                if img:
                    tk_img = ImageTk.PhotoImage(img)
                    dev["icon_label"].config(image=tk_img)
                    dev["icon_image"] = tk_img  # simpan reference
                else:
                    dev["icon_label"].config(image=None)
                    dev["icon_image"] = None
            threading.Thread(target=update_icon, daemon=True).start()

        else:
            labels["cpu"].config(text="CPU: --", fg="gray")
            labels["rsx"].config(text="RSX: --", fg="gray")
            labels["fan"].config(text="Fan: --", fg="gray")
            labels["game"].config(text="Game: --")
            labels["uptime"].config(text="Uptime: --")
            labels["startup"].config(text="Startup: --")
            labels["firmware"].config(text="Firmware: --")
            labels["hdd"].config(text="HDD Free: --")
            dev["icon_label"].config(image=None)
            dev["icon_image"] = None

    # -------------------- Timer / Alarm --------------------
    def start_timer(self, ip):
        dev = self.devices.get(ip)
        if not dev:
            return
        try:
            minutes = int(dev["timer_entry"].get())
        except Exception:
            messagebox.showerror("Error", "Masukkan angka valid (menit)")
            return
        seconds = minutes * 60
        dev["timer_running"] = True
        dev["timer_label"].config(text=f"Timer: {minutes:02d}:00")

        def countdown():
            remaining = seconds
            while remaining > 0 and dev.get("timer_running", False):
                mins, secs = divmod(remaining, 60)
                self.after(0, lambda ip=ip, m=mins, s=secs: self.devices[ip]["timer_label"].config(text=f"Timer: {m:02d}:{s:02d}"))
                time.sleep(1)
                remaining -= 1
            if dev.get("timer_running", False):
                self.after(0, lambda ip=ip: self.devices[ip]["timer_label"].config(text="Timer: Finished"))
                dev["alarm_running"] = True
                self.alarm_flags[ip] = True
                threading.Thread(target=self.alarm_worker, args=(ip,), daemon=True).start()

        threading.Thread(target=countdown, daemon=True).start()

    def stop_timer(self, ip):
        dev = self.devices.get(ip)
        if dev:
            dev["timer_running"] = False

    def alarm_worker(self, ip):
        dev = self.devices.get(ip)
        if not dev:
            return
        end_time = time.time() + 180
        logging.info(f"{ip} alarm started")
        while time.time() < end_time and self.alarm_flags.get(ip, False):
            try:
                winsound.Beep(1200, 200); time.sleep(0.15)
                winsound.Beep(1200, 200); time.sleep(0.15)
                winsound.Beep(1200, 200)
            except Exception:
                pass
            try:
                send_ps3_notify(ip, msg="Timer Habis", snd="3", icon=0)
            except Exception:
                pass
            time.sleep(1.0)
        logging.info(f"{ip} alarm finished/cleared")
        self.alarm_flags[ip] = False
        if dev:
            dev["alarm_running"] = False

    def stop_alarm(self, ip):
        self.alarm_flags[ip] = False
        dev = self.devices.get(ip)
        if dev:
            dev["alarm_running"] = False

    # -------------------- Stopwatch --------------------
    def start_stopwatch(self, ip):
        dev = self.devices.get(ip)
        if not dev:
            return
        if not dev["sw_running"]:
            dev["sw_running"] = True
            threading.Thread(target=self.run_stopwatch, args=(ip,), daemon=True).start()

    def pause_stopwatch(self, ip):
        dev = self.devices.get(ip)
        if dev:
            dev["sw_running"] = False

    def reset_stopwatch(self, ip):
        dev = self.devices.get(ip)
        if dev:
            dev["sw_running"] = False
            dev["sw_seconds"] = 0
            dev["stopwatch_label"].config(text="Stopwatch: 00:00:00")

    def run_stopwatch(self, ip):
        dev = self.devices.get(ip)
        if not dev:
            return
        while dev["sw_running"]:
            dev["stopwatch_label"].config(text="Stopwatch: " + format_duration(dev["sw_seconds"]))
            time.sleep(1)
            dev["sw_seconds"] += 1

# -------------------- PS3 Control placeholders --------------------
def control_ps3(ip, action):
    # Placeholder: replace with actual shutdown/restart commands if applicable
    logging.info(f"PS3 {ip} action requested: {action}")
    messagebox.showinfo("PS3 Control", f"{action.capitalize()} sent to {ip}")

# -------------------- Run --------------------
if __name__ == "__main__":
    app = MonitorApp(DEVICES)
    app.mainloop()
