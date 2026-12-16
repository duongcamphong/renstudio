import os
import sys
import subprocess
import threading
import importlib.util
import math
import traceback
import random
import builtins
import shutil
import tempfile
import concurrent.futures
import gc
import re
import queue
import hashlib
import multiprocessing
multiprocessing.freeze_support()

# Khi chạy dạng .exe: luôn làm việc ngay trong thư mục chứa file .exe
# (để thư mục Render_Workspace/Output nằm cạnh app, không phụ thuộc nơi bấm mở)
if getattr(sys, 'frozen', False):
    try: os.chdir(os.path.dirname(sys.executable))
    except Exception: pass

# Nạp sẵn các thư mục DLL CUDA/cuDNN do pip cài (nvidia-cublas-cu12, nvidia-cudnn-cu12...) để Whisper chạy được bằng GPU.
# pip chỉ chép DLL vào site-packages\nvidia\<gói>\bin, Windows không tự tìm ở đó nên phải khai báo thủ công.
def _nap_dll_cuda():
    if os.name != 'nt':
        return
    try:
        import site
        goc = list(site.getsitepackages()) + [site.getusersitepackages()] + [q for q in sys.path if q.endswith('site-packages')]
        if getattr(sys, 'frozen', False):    # bản .exe: DLL nằm trong thư mục đóng gói của PyInstaller
            goc += [getattr(sys, '_MEIPASS', ''), os.path.dirname(sys.executable), os.path.join(os.path.dirname(sys.executable), '_internal')]
        for g in dict.fromkeys(goc):
            nv = os.path.join(g, 'nvidia')
            if not os.path.isdir(nv):
                continue
            for sub in os.listdir(nv):
                b = os.path.join(nv, sub, 'bin')
                if os.path.isdir(b):
                    try: os.add_dll_directory(b)
                    except Exception: pass
                    os.environ['PATH'] = b + os.pathsep + os.environ.get('PATH', '')
    except Exception:
        pass
_nap_dll_cuda()

# =========================================================================
# 1. KÍCH HOẠT GHOST MODE (TÀNG HÌNH TASKBAR VÀ MÀN HÌNH ĐEN)
# =========================================================================
if os.name == 'nt' and sys.executable.lower().endswith('python.exe'):
    pythonw_path = sys.executable[:-10] + "pythonw.exe"
    if os.path.exists(pythonw_path):
        subprocess.Popen([pythonw_path] + sys.argv, creationflags=0x08000000)
        sys.exit()

class DummyOutput:
    def write(self, *args, **kwargs): pass
    def flush(self, *args, **kwargs): pass
    def isatty(self): return False

if sys.stdout is None: sys.stdout = DummyOutput()
if sys.stderr is None: sys.stderr = DummyOutput()

# =========================================================================
# 1.5 CHẾ ĐỘ "WORKER" MỞ HỘP THOẠI CHỌN FILE/THƯ MỤC TRONG TIẾN TRÌNH RIÊNG
#     Được chính app tự gọi lại (dùng sys.executable + cờ --pick-dialog) để
#     mở hộp thoại tkinter độc lập, không đụng main-thread của NiceGUI/webview.
#     QUAN TRỌNG: khối này phải nằm TRƯỚC phần auto-installer & import
#     moviepy/nicegui bên dưới, và phải sys.exit() ngay sau khi xong — nếu
#     không, khi đã đóng gói thành .exe, lệnh gọi lại chính mình sẽ chạy
#     tiếp xuống dưới và mở luôn 1 bản NiceGUI thứ hai (tranh cổng 8080),
#     khiến hộp thoại không bao giờ hiện ra (bị treo chờ tiến trình con).
# =========================================================================
if len(sys.argv) >= 2 and sys.argv[1] == "--pick-dialog":
    try:
        import tkinter as tk
        from tkinter import filedialog
        out_path = sys.argv[2]
        is_dir = sys.argv[3] == "1"
        multiple = sys.argv[4] == "1"
        title = sys.argv[5]
        ext_clean = sys.argv[6] if len(sys.argv) > 6 else "*.*"

        root = tk.Tk()
        root.withdraw()
        root.lift()
        root.attributes('-topmost', True)
        root.focus_force()
        try:
            if is_dir:
                res = filedialog.askdirectory(title=title)
                out = res if res else ""
            elif multiple:
                res = filedialog.askopenfilenames(title=title, filetypes=[("Media Files", ext_clean), ("All Files", "*.*")])
                out = "|||".join(res) if res else ""
            else:
                res = filedialog.askopenfilename(title=title, filetypes=[("Media Files", ext_clean), ("All Files", "*.*")])
                out = res if res else ""
            with open(out_path, 'w', encoding='utf-8') as f:
                f.write(out)
        finally:
            root.destroy()
    except Exception:
        sys.stderr.write(traceback.format_exc())
        sys.exit(1)
    sys.exit(0)

# =========================================================================
# 2. HỆ THỐNG BÙA CHỐNG LỖI METADATA
# =========================================================================
if getattr(sys, 'frozen', False):
    import importlib.metadata
    _orig_version = importlib.metadata.version
    def _patch_version(name):
        try: return _orig_version(name)
        except Exception: return "9.9.9"
    importlib.metadata.version = _patch_version
    
    _orig_dist = importlib.metadata.distribution
    class _DummyDist:
        version = "9.9.9"
        metadata = {"Name": "dummy"}
    def _patch_dist(name):
        try: return _orig_dist(name)
        except Exception: return _DummyDist()
    importlib.metadata.distribution = _patch_dist

# =========================================================================
# 3. HỆ THỐNG SMART AUTO-INSTALLER LÕI MỚI
# =========================================================================
REQUIRED_PACKAGES = {
    "moviepy": "moviepy",
    "nicegui": "nicegui",
    "imageio-ffmpeg": "imageio_ffmpeg",
    "selenium": "selenium",
    "pywebview": "webview" 
}

def get_missing_packages():
    missing = []
    for pip_name, module_name in REQUIRED_PACKAGES.items():
        if importlib.util.find_spec(module_name) is None:
            missing.append(pip_name)
    return missing

missing_packages = [] if getattr(sys, 'frozen', False) else get_missing_packages()

if missing_packages:
    import tkinter as tk
    from tkinter import ttk
    import time

    def install_and_restart():
        try:
            flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            cmd = [sys.executable, "-m", "pip", "install"] + missing_packages
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, check=True)
            lbl_status.config(text="Cài đặt hoàn tất. Đang khởi động...", fg="#38bdf8")
            root.update()
            time.sleep(1)
            root.destroy()
            subprocess.Popen([sys.executable] + sys.argv, creationflags=flags)
            sys.exit()
        except Exception as e:
            lbl_status.config(text="Lỗi mạng: Không thể tải thư viện.", fg="#ef4444")
            pb.stop()

    root = tk.Tk()
    root.title("System Setup")
    width, height = 400, 150
    root.update_idletasks()
    x = (root.winfo_screenwidth() // 2) - (width // 2)
    y = (root.winfo_screenheight() // 2) - (height // 2)
    root.geometry(f'{width}x{height}+{x}+{y}')
    root.overrideredirect(True) 
    root.configure(bg="#0f172a")
    
    tk.Label(root, text="RENDER STUDIO PRO", font=("Segoe UI", 14, "bold"), bg="#0f172a", fg="#f8fafc").pack(pady=(20, 5))
    lbl_status = tk.Label(root, text=f"Đang thiết lập {len(missing_packages)} thư viện. Vui lòng chờ...", font=("Segoe UI", 9), bg="#0f172a", fg="#94a3b8")
    lbl_status.pack(pady=(0, 15))
    
    style = ttk.Style()
    style.theme_use('clam')
    style.configure("Horizontal.TProgressbar", troughcolor='#1e293b', background='#38bdf8', bordercolor='#0f172a', lightcolor='#38bdf8', darkcolor='#38bdf8')
    pb = ttk.Progressbar(root, style="Horizontal.TProgressbar", mode="indeterminate", length=300)
    pb.pack()
    pb.start(15)

    threading.Thread(target=install_and_restart, daemon=True).start()
    root.mainloop()
    sys.exit()

# =========================================================================
# 4. LÕI PHẦN MỀM CHÍNH 
# =========================================================================
if len(sys.argv) >= 3 and sys.argv[1] == "--khuc":      # tiến trình phụ dựng 1 khúc video: không cần giao diện -> thay bằng bản rỗng để mở nhanh, nhẹ RAM
    class _Rong(type(os)):
        def __getattr__(self, n):
            if n.startswith('__'): raise AttributeError(n)
            return _Rong(n)
        def __call__(self, *a, **k): return self
        def __enter__(self): return self
        def __exit__(self, *a): pass
    for _n in ('moviepy', 'moviepy.video', 'moviepy.video.fx', 'nicegui'): sys.modules[_n] = _Rong(_n); sys.modules[_n].__path__ = []
try:
    from moviepy import VideoFileClip, AudioFileClip, concatenate_audioclips, concatenate_videoclips
    from moviepy.video.fx import CrossFadeIn, FadeIn, FadeOut, MultiplySpeed
    IS_V2 = True
except ImportError:
    from moviepy.editor import VideoFileClip, AudioFileClip, concatenate_audioclips, concatenate_videoclips
    import moviepy.video.fx.all as vfx
    IS_V2 = False

try:
    from imageio_ffmpeg import get_ffmpeg_exe
    FFMPEG_EXE = get_ffmpeg_exe()
except:
    FFMPEG_EXE = "ffmpeg"

from nicegui import ui, run, app

WORKSPACE_DIR = "Render_Workspace"
TEMP_DIR = os.path.join(WORKSPACE_DIR, "Temp")
os.makedirs(TEMP_DIR, exist_ok=True)

def xoa_am_thanh(clip):
    if IS_V2: return clip.without_audio()
    return clip.set_audio(None)

# =========================================================================
# PIPELINE XỬ LÝ VIDEO BẰNG FFMPEG NATIVE (THAY MOVIEPY -> ÍT RAM HƠN, ĐẨY GPU KHI XUẤT)
# =========================================================================
def _run_ffmpeg(cmd, flags):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)

def _run_ffmpeg_with_progress(cmd, flags, total_duration=0, on_percent=None, cwd=None, bom=None):
    """Chạy ffmpeg với '-progress pipe:1' để đọc tiến độ % theo thời gian thực.
    Trả về (returncode, stderr_bytes) tương thích với _run_ffmpeg."""
    full_cmd = cmd + ["-progress", "pipe:1", "-nostats"]
    try:
        proc = subprocess.Popen(full_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 creationflags=flags, universal_newlines=True, bufsize=1,
                                 encoding='utf-8', errors='ignore', cwd=cwd, **({'stdin': subprocess.PIPE} if bom else {}))
    except Exception:
        if bom: return 1, b"khong khoi dong duoc ffmpeg"
        # Fallback nếu Popen lỗi vì lý do nào đó -> chạy kiểu cũ không có %
        result = _run_ffmpeg(cmd, flags)
        return result.returncode, result.stderr

    stderr_chunks = []
    def _read_stderr():
        try:
            for line in proc.stderr:
                stderr_chunks.append(line)
        except Exception:
            pass

    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_err.start()
    if bom:      # bom(f): ghi khung hình sóng nhạc vào stdin của ffmpeg ở luồng riêng
        threading.Thread(target=bom, args=(proc.stdin.buffer,), daemon=True).start()

    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            if line.startswith("out_time=") and total_duration and total_duration > 0 and on_percent:
                m = re.match(r"(\d+):(\d+):(\d+(?:\.\d+)?)", line.split("=", 1)[1])
                if m:
                    h, mi, s = m.groups()
                    secs = int(h) * 3600 + int(mi) * 60 + float(s)
                    pct = (secs / total_duration) * 100.0
                    on_percent(min(99.0, max(0.0, pct)))
            elif line.startswith("progress=") and "end" in line and on_percent:
                on_percent(100.0)
    except Exception:
        pass

    proc.wait()
    t_err.join(timeout=2)
    return proc.returncode, "".join(stderr_chunks).encode("utf-8", errors="ignore")

def get_video_duration(path):
    """Lấy thời lượng video bằng ffmpeg -i (không cần ffprobe riêng)."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    try:
        result = subprocess.run([FFMPEG_EXE, "-i", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
        stderr_txt = result.stderr.decode(errors='ignore')
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", stderr_txt)
        if m:
            h, mi, s = m.groups()
            return int(h) * 3600 + int(mi) * 60 + float(s)
    except Exception:
        pass
    return 0.0

def run_ffmpeg_gpu_first(inputs, filter_complex, map_label, output_path, fps, chat_luong, update_status_func=None, index=0, total_duration=0, ten_hien_thi=""):
    """Chạy ffmpeg xuất video, ưu tiên GPU (h264_nvenc), tự rớt về CPU (libx264) nếu GPU lỗi.
    total_duration: thời lượng ước tính (giây) của đoạn đang xuất, dùng để tính % tiến độ."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    base_cmd = [FFMPEG_EXE, "-y", "-nostdin"]
    for inp in inputs:
        if isinstance(inp, (tuple, list)):
            base_cmd += list(inp[1]) + ["-i", inp[0]]
        else:
            base_cmd += ["-i", inp]
    filt = ["-filter_complex", filter_complex] if filter_complex else []
    map_args = ["-map", map_label] if map_label else []
    common_tail = ["-an", "-pix_fmt", "yuv420p", "-r", str(fps)]

    def _on_pct_gpu(pct):
        if update_status_func: update_status_func(index, "Đang dựng bằng GPU (NVENC)", "blue-400", pct)

    cmd_nvenc = base_cmd + filt + map_args + common_tail + ["-c:v", "h264_nvenc", "-preset", "p4", "-rc:v", "vbr", "-b:v", chat_luong, output_path]
    if update_status_func: update_status_func(index, "Đang dựng bằng GPU (NVENC)", "blue-400", 0)
    returncode, stderr_bytes = _run_ffmpeg_with_progress(cmd_nvenc, flags, total_duration, _on_pct_gpu)
    if returncode == 0 and os.path.exists(output_path):
        if update_status_func: update_status_func(index, "Đang dựng bằng GPU (NVENC)", "blue-400", 100)
        print(f"✅ [DỰ ÁN {ten_hien_thi}] Dựng xong '{os.path.basename(output_path)}' bằng GPU (NVENC)")
        return

    print(f"⚠️ [GPU LỖI -> {os.path.basename(output_path)}] {stderr_bytes.decode(errors='ignore')[-500:]}\nChuyển sang CPU (libx264).")
    if update_status_func: update_status_func(index, "GPU lỗi, chạy tạm CPU", "orange-400", 0)

    def _on_pct_cpu(pct):
        if update_status_func: update_status_func(index, "Đang dựng bằng CPU (libx264)", "orange-400", pct)

    cmd_x264 = base_cmd + filt + map_args + common_tail + ["-c:v", "libx264", "-preset", "superfast", "-b:v", chat_luong, output_path]
    returncode2, stderr_bytes2 = _run_ffmpeg_with_progress(cmd_x264, flags, total_duration, _on_pct_cpu)
    if returncode2 != 0 or not os.path.exists(output_path):
        raise Exception(f"FFmpeg lỗi khi xuất {os.path.basename(output_path)}")
    if update_status_func: update_status_func(index, "Đang dựng bằng CPU (libx264)", "orange-400", 100)
    print(f"✅ [DỰ ÁN {ten_hien_thi}] Dựng xong '{os.path.basename(output_path)}' bằng CPU (libx264)")

def build_audio_track(song_paths, output_path):
    """Nối nhiều file nhạc (mp3/wav/m4a...) thành 1 track duy nhất bằng ffmpeg concat filter.
    Nhanh hơn nhiều so với MoviePy vì chỉ 1 lần decode+encode cho cả danh sách, thay vì
    mở từng AudioFileClip rồi ghép tuần tự. Xuất ra WAV (pcm) để tránh nén-giải nén 2 lần
    (bước ghép cuối với video sẽ encode AAC 1 lần duy nhất)."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    n = len(song_paths)

    if n == 1:
        cmd = [FFMPEG_EXE, "-y", "-nostdin", "-i", song_paths[0],
               "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", output_path]
        result = _run_ffmpeg(cmd, flags)
        if result.returncode != 0 or not os.path.exists(output_path):
            raise Exception("FFmpeg lỗi khi chuẩn hoá audio.")
        return

    base_cmd = [FFMPEG_EXE, "-y", "-nostdin"]
    for p in song_paths:
        base_cmd += ["-i", p]

    filter_lines, labels = [], []
    for i in range(n):
        filter_lines.append(f"[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo[a{i}]")
        labels.append(f"[a{i}]")
    filter_lines.append(f"{''.join(labels)}concat=n={n}:v=0:a=1[outa]")
    filter_complex = ";".join(filter_lines)

    cmd = base_cmd + ["-filter_complex", filter_complex, "-map", "[outa]", "-c:a", "pcm_s16le", output_path]
    result = _run_ffmpeg(cmd, flags)
    if result.returncode != 0 or not os.path.exists(output_path):
        raise Exception("FFmpeg lỗi khi nối audio.")

def _num_bc(bc, key, default, lo, hi):
    try: v = float((bc or {}).get(key, default))
    except Exception: v = float(default)
    return max(lo, min(hi, v))

def _frame_filter(idx, w, h, in_label, out_label, bo_cuc=None):
    """Phóng khung PNG cho khớp khung hình rồi đè lên video, làm CHUNG 1 lần trong filter_complex
    (không cần thêm lượt render riêng -> không tốn thêm thời gian)."""
    # Bố cục khung: tâm khung nằm ở (khung_x %, khung_y %) của video, cỡ khung = khung_scale % (mặc định 50/50/100 = phủ kín như cũ)
    ks = _num_bc(bo_cuc, 'khung_scale', 100, 20, 300) / 100.0
    kx = _num_bc(bo_cuc, 'khung_x', 50, -100, 200) / 100.0
    ky = _num_bc(bo_cuc, 'khung_y', 50, -100, 200) / 100.0
    fw, fh = max(2, int(w * ks) // 2 * 2), max(2, int(h * ks) // 2 * 2)
    x = f"main_w*{kx:.4f}-overlay_w/2"
    y = f"main_h*{ky:.4f}-overlay_h/2"
    return f"[{idx}:v]scale={fw}:{fh},format=rgba[frm];[{in_label}][frm]overlay={x}:{y}:shortest=1[{out_label}]"

def _logo_filter(idx, w, in_label, out_label, pos="tr", pct=12, bo_cuc=None):
    """Đè logo kênh (đã thu nhỏ theo % chiều rộng video) vào 1 trong 4 góc, làm CHUNG 1 lượt ffmpeg."""
    try: pct = float(pct)
    except Exception: pct = 12.0
    lw = max(16, int(w * max(1.0, min(60.0, pct)) / 100.0) // 2 * 2)
    m = max(6, int(w * 0.02))
    x = f"{m}" if pos in ("tl", "bl") else f"main_w-overlay_w-{m}"
    y = f"{m}" if pos in ("tl", "tr") else f"main_h-overlay_h-{m}"
    if bo_cuc and bo_cuc.get('logo_tuy_chinh'):
        # Vị trí tự chỉnh: tâm logo ở (logo_x %, logo_y %) của video, luôn giữ logo nằm trọn trong khung hình
        lx = _num_bc(bo_cuc, 'logo_x', 90, 0, 100) / 100.0
        ly = _num_bc(bo_cuc, 'logo_y', 10, 0, 100) / 100.0
        x = f"min(max(main_w*{lx:.4f}-overlay_w/2\\,0)\\,main_w-overlay_w)"
        y = f"min(max(main_h*{ly:.4f}-overlay_h/2\\,0)\\,main_h-overlay_h)"
    return f"[{idx}:v]scale={lw}:-1,format=rgba[lgo];[{in_label}][lgo]overlay={x}:{y}:shortest=1[{out_label}]"

def build_normalized_clip(input_path, target_size, fps, v_speed, output_path, chat_luong, update_status_func=None, index=0, ten_hien_thi="", file_khung=""):
    """Chuẩn hoá 1 clip đơn lẻ (dùng cho intro/outro): resize + fps + tốc độ, không hiệu ứng."""
    w, h = target_size
    parts = []
    if v_speed != 1.0:
        parts.append(f"setpts={1/v_speed:.6f}*PTS")
    parts.append(f"scale={w}:{h}:force_original_aspect_ratio=disable,setsar=1,fps={fps}")
    inputs = [input_path]
    if file_khung:
        filter_complex = "[0:v]" + ",".join(parts) + "[vn];" + _frame_filter(1, w, h, "vn", "outv")
        inputs.append((file_khung, ["-loop", "1"]))
    else:
        filter_complex = "[0:v]" + ",".join(parts) + "[outv]"
    goc_dur = get_video_duration(input_path)
    total_dur = (goc_dur / v_speed) if v_speed else goc_dur
    run_ffmpeg_gpu_first(inputs, filter_complex, "[outv]", output_path, fps, chat_luong, update_status_func, index, total_dur, ten_hien_thi)

def build_bridge(path_a, path_b, hieu_ung, T, fps, output_path, chat_luong, update_status_func=None, index=0, ten_hien_thi=""):
    """Nối 2 clip đã chuẩn hoá (A rồi B) kèm chuyển cảnh tại điểm nối. Dùng cho intro->video nền và video nền->outro.
    Trả về thời lượng thực của file bridge."""
    da, db = get_video_duration(path_a), get_video_duration(path_b)
    T = max(0.1, min(T, da / 2.5, db / 2.5))
    pre_a = f"setpts=PTS-STARTPTS,format=yuv420p,fps={fps}"
    if la_xfade(hieu_ung):
        offset = max(0.0, da - T)
        fc = (f"[0:v]{pre_a}[a];[1:v]{pre_a}[b];"
              f"[a][b]xfade=transition={ten_xfade(hieu_ung)}:duration={T:.3f}:offset={offset:.3f}[outv]")
        total = da + db - T
    else:
        color = "black" if hieu_ung == 'Tối thui' else "white"
        fc = (f"[0:v]{pre_a},fade=t=out:st={max(0.0, da - T):.3f}:d={T:.3f}:color={color}[a];"
              f"[1:v]{pre_a},fade=t=in:st=0:d={T:.3f}:color={color}[b];"
              f"[a][b]concat=n=2:v=1:a=0[outv]")
        total = da + db
    run_ffmpeg_gpu_first([path_a, path_b], fc, "[outv]", output_path, fps, chat_luong, update_status_func, index, total, ten_hien_thi)
    return get_video_duration(output_path)

def build_phoi_video(segments, target_size, fps, v_speed, hieu_ung, T, output_path, chat_luong, update_status_func=None, index=0, ten_hien_thi="", file_khung="", loop_mode=False, file_logo="", logo_pos="tr", logo_size=12, bo_cuc=None, hieu_ung_video=None):
    """
    Nối nhiều clip lại (segments) kèm hiệu ứng chuyển cảnh, toàn bộ bằng filter native của ffmpeg
    (scale/xfade/fade/concat) thay vì MoviePy -> ram nhẹ hơn hẳn. Bước encode cuối ưu tiên GPU (NVENC).
    segments: list các dict {"path": str, "trim": (start, end) hoặc None}
    """
    w, h = target_size
    inputs = [seg['path'] for seg in segments]
    n = len(segments)
    filter_lines = []
    durations = []

    for i, seg in enumerate(segments):
        parts = []
        if seg.get('trim'):
            s, e = seg['trim']
            parts.append(f"trim=start={s}:end={e},setpts=PTS-STARTPTS")
            base_dur = e - s
        else:
            base_dur = get_video_duration(seg['path'])
        if v_speed != 1.0:
            parts.append(f"setpts={1/v_speed:.6f}*PTS")
        parts.append(f"scale={w}:{h}:force_original_aspect_ratio=disable,setsar=1,fps={fps}")
        durations.append(base_dur / v_speed)
        filter_lines.append(f"[{i}:v]{','.join(parts)}[v{i}]")

    if loop_mode and n == 1 and la_xfade(hieu_ung) and durations[0] - 2 * T > 0.1:
        # Clip lặp liền mạch: đoạn cuối hoà vào đoạn đầu -> điểm lặp có chuyển cảnh mượt, không giật
        D = durations[0]
        filter_lines.append("[v0]split=3[s1][s2][s3]")
        filter_lines.append(f"[s1]trim=start={T:.3f}:end={D - T:.3f},setpts=PTS-STARTPTS,fps={fps}[mid]")
        filter_lines.append(f"[s2]trim=start={D - T:.3f}:end={D:.3f},setpts=PTS-STARTPTS,fps={fps}[tl]")
        filter_lines.append(f"[s3]trim=start=0:end={T:.3f},setpts=PTS-STARTPTS,fps={fps}[hd]")
        filter_lines.append(f"[tl][hd]xfade=transition={ten_xfade(hieu_ung)}:duration={T:.3f}:offset=0[bl]")
        filter_lines.append("[mid][bl]concat=n=2:v=1:a=0[outv]")
        final_label = "outv"
        total_dur_est = D - T

    elif la_xfade(hieu_ung) and not (loop_mode and n == 1):
        cur_label, cur_dur = "v0", durations[0]
        for i in range(1, n):
            out_label = f"x{i}"
            offset = max(0.0, cur_dur - T)
            filter_lines.append(f"[{cur_label}][v{i}]xfade=transition={ten_xfade(hieu_ung)}:duration={T:.3f}:offset={offset:.3f}[{out_label}]")
            cur_dur = cur_dur + durations[i] - T
            cur_label = out_label
        final_label = cur_label
        total_dur_est = cur_dur

    elif hieu_ung in ('Tối thui', 'Chớp sáng'):
        color = "black" if hieu_ung == 'Tối thui' else "white"
        faded_labels = []
        for i in range(n):
            dur_i = durations[i]
            fade_parts = []
            if loop_mode and n == 1:
                fade_parts.append(f"fade=t=in:st=0:d={T:.3f}:color={color}")
                fade_parts.append(f"fade=t=out:st={max(0.0, dur_i - T):.3f}:d={T:.3f}:color={color}")
            elif i == 0:
                fade_parts.append(f"fade=t=out:st={max(0.0, dur_i - T):.3f}:d={T:.3f}:color={color}")
            elif i == n - 1:
                fade_parts.append(f"fade=t=in:st=0:d={T:.3f}:color={color}")
            else:
                fade_parts.append(f"fade=t=in:st=0:d={T:.3f}:color={color}")
                fade_parts.append(f"fade=t=out:st={max(0.0, dur_i - T):.3f}:d={T:.3f}:color={color}")
            filter_lines.append(f"[v{i}]{','.join(fade_parts)}[f{i}]")
            faded_labels.append(f"[f{i}]")
        filter_lines.append(f"{''.join(faded_labels)}concat=n={n}:v=1:a=0[outv]")
        final_label = "outv"
        total_dur_est = sum(durations)

    else:
        raw_labels = "".join([f"[v{i}]" for i in range(n)])
        filter_lines.append(f"{raw_labels}concat=n={n}:v=1:a=0[outv]")
        final_label = "outv"
        total_dur_est = sum(durations)

    # Hiệu ứng video (màu phim, tuyết, mưa...) nằm dưới khung PNG và logo
    if hieu_ung_video:
        dong_hu, inp_hu, final_label = them_hieu_ung(hieu_ung_video, final_label, len(inputs), w, h, fps, total_dur_est)
        filter_lines += dong_hu
        inputs += inp_hu

    # Đè khung PNG ngay trong cùng 1 lượt ffmpeg (sau chuyển cảnh nên khung đứng yên xuyên suốt)
    if file_khung:
        filter_lines.append(_frame_filter(len(inputs), w, h, final_label, "outk", bo_cuc))
        inputs.append((file_khung, ["-loop", "1"]))
        final_label = "outk"

    # Logo kênh nằm trên cùng (đè lên cả khung PNG)
    if file_logo:
        filter_lines.append(_logo_filter(len(inputs), w, final_label, "outl", logo_pos, logo_size, bo_cuc))
        inputs.append((file_logo, ["-loop", "1"]))
        final_label = "outl"

    filter_complex = ";".join(filter_lines)
    run_ffmpeg_gpu_first(inputs, filter_complex, f"[{final_label}]", output_path, fps, chat_luong, update_status_func, index, total_dur_est, ten_hien_thi)
    return get_video_duration(output_path)

def _stage_status(base_func, start_pct, end_pct):
    """Bọc update_status_func để chuyển % cục bộ (0-100 của 1 bước ffmpeg) thành % tổng thể
    của cả dự án (nằm trong khoảng start_pct -> end_pct)."""
    def _inner(i, text, color, percent=None):
        if percent is None:
            real_pct = start_pct
        else:
            real_pct = start_pct + (max(0.0, min(100.0, percent)) / 100.0) * (end_pct - start_pct)
        if base_func: base_func(i, text, color, real_pct)
    return _inner

# =========================================================================
# LỜI BÀI HÁT CHẠY THEO NHẠC (LYRIC TỪNG CÂU)
# Quy trình: tìm / nhận diện lời có mốc thời gian từng chữ -> tạo phụ đề ASS
# (hiệu ứng tô màu dần \kf) -> ffmpeg đốt thẳng vào video ở bước đóng gói cuối.
# Mỗi "dòng lời" là list các từ: [[bắt_đầu, kết_thúc, "chữ"], ...] (giây, tính từ đầu bài).
# =========================================================================
LYRICS_CACHE_DIR = os.path.join(WORKSPACE_DIR, "LyricsCache")
os.makedirs(LYRICS_CACHE_DIR, exist_ok=True)
FONTS_DIR = os.path.join(WORKSPACE_DIR, "Fonts")        # thả file .ttf/.otf vào đây là có thêm font trong danh sách
PREVIEW_DIR = os.path.join(WORKSPACE_DIR, "Preview")    # video xem thử kiểu lời
os.makedirs(FONTS_DIR, exist_ok=True)
os.makedirs(PREVIEW_DIR, exist_ok=True)
_WHISPER_LOCK = threading.Lock()      # chỉ cho 1 luồng nhận diện tại 1 thời điểm (tránh nạp model nhiều lần, tràn RAM)
_LOI_TIEN_DO = {'mo_ta': '', 'pct': 0.0}   # tiến độ tạo lời đang chạy nền (đang nhận diện bài nào, %), để bước đóng gói hiển thị thay vì đứng yên ở "Chờ tạo lời bài hát"
_WHISPER_MODELS = {}
_VAD_LAST = {'ok': False}     # lần siết mốc gần nhất có chạy được VAD hay không
_DUR_CACHE = {}
_ASS_OK = None
_LOI_LY_DO = {'v': ''}

def ffmpeg_co_loc_ass():
    """Kiểm tra bản ffmpeg đang dùng có bộ lọc 'ass' (libass) hay không."""
    global _ASS_OK
    if _ASS_OK is None:
        try:
            flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            r = subprocess.run([FFMPEG_EXE, "-hide_banner", "-filters"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
            out = (r.stdout + r.stderr).decode(errors='ignore')
            _ASS_OK = bool(re.search(r'\sass\s+V->V', out))
        except Exception:
            _ASS_OK = False
    return _ASS_OK

def do_dai_chinh_xac(path):
    """Độ dài THỰC của bài nhạc (giải mã thật) để lời của các bài sau không bị lệch dần.
    Metadata của mp3 VBR đôi khi sai vài trăm ms mỗi bài -> cộng dồn nhiều bài sẽ lệch lời."""
    if path in _DUR_CACHE:
        return _DUR_CACHE[path]
    dur = 0.0
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        r = subprocess.run([FFMPEG_EXE, "-nostdin", "-progress", "pipe:1", "-i", path, "-vn", "-ac", "1", "-ar", "44100", "-f", "null", "-"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
        us = re.findall(rb"out_time_us=(\d+)", r.stdout or b"")      # tới micro giây: ghép mấy chục bài lời vẫn không trôi dần
        if us: dur = int(us[-1]) / 1e6
        ts = [] if dur > 0 else re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr.decode(errors='ignore'))
        if ts:
            h, m, s = ts[-1]
            dur = int(h) * 3600 + int(m) * 60 + float(s)
    except Exception:
        pass
    if dur <= 0:
        dur = get_video_duration(path)
    _DUR_CACHE[path] = dur
    return dur

def _doc_text_file(path):
    raw = open(path, 'rb').read()
    for enc in ('utf-8-sig', 'utf-16', 'cp1258', 'cp1252'):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode('utf-8', errors='ignore')

def _la_cjk(ch):
    o = ord(ch)
    return (0x3040 <= o <= 0x30FF) or (0x4E00 <= o <= 0x9FFF) or (0x3400 <= o <= 0x4DBF)

def _chia_thoi_gian(tokens, s, e):
    """Chia khoảng [s, e] cho các từ, từ dài được nhiều thời gian hơn."""
    if not tokens:
        return []
    e = max(e, s + 0.1 * len(tokens))
    trong_so = [max(1, len(t)) + 0.6 for t in tokens]
    tong, cur, out = sum(trong_so), s, []
    for t, w in zip(tokens, trong_so):
        d = (e - s) * w / tong
        out.append([cur, cur + d, t])
        cur += d
    return out

# ---------------------------- LRC / SRT ----------------------------
_RE_LRC_LINE = re.compile(r'^\s*((?:\[\d+:\d+(?:[.:]\d+)?\])+)(.*)$')
_RE_LRC_T = re.compile(r'\[(\d+):(\d+(?:[.:]\d+)?)\]')
_RE_LRC_W = re.compile(r'(<\d+:\d+(?:[.:]\d+)?>)')
_RE_LRC_W1 = re.compile(r'<(\d+):(\d+(?:[.:]\d+)?)>')

def _t_lrc(m, s):
    return int(m) * 60 + float(s.replace(':', '.'))

def _tu_lrc_nang_cao(st, body, nxt):
    """Dòng LRC có mốc từng chữ: [00:12.00]<00:12.00>Xin <00:12.40>chào<00:12.90>"""
    parts = _RE_LRC_W.split(body)
    toks = []
    if parts[0].strip():
        toks.append((st, parts[0]))
    for k in range(1, len(parts), 2):
        m = _RE_LRC_W1.match(parts[k])
        txt = parts[k + 1] if k + 1 < len(parts) else ''
        toks.append((_t_lrc(*m.groups()), txt))
    words = []
    for i, (t, txt) in enumerate(toks):
        w = txt.strip()
        if not w:
            continue
        if i + 1 < len(toks):
            e = toks[i + 1][0]
        else:
            e = min(nxt, t + 1.5) if nxt is not None else t + 1.0
        e = max(e, t + 0.05)
        words.extend(_chia_thoi_gian(w.split(), t, e))
    return words

def parse_lrc(text):
    mo = re.search(r'^\s*\[offset:\s*([+-]?\d+)\s*\]', text, re.I | re.M)
    offset = int(mo.group(1)) / 1000.0 if mo else 0.0
    entries = []
    for raw in text.splitlines():
        m = _RE_LRC_LINE.match(raw)
        if not m:
            continue
        body = m.group(2).strip()
        for tm in _RE_LRC_T.finditer(m.group(1)):
            entries.append((max(0.0, _t_lrc(*tm.groups()) - offset), body))
    entries.sort(key=lambda x: x[0])
    lines = []
    for i, (st, body) in enumerate(entries):
        if not body:
            continue
        nxt = entries[i + 1][0] if i + 1 < len(entries) else None
        if _RE_LRC_W.search(body):
            words = _tu_lrc_nang_cao(st, body, nxt)
        else:
            tokens = body.split()
            if nxt is None:
                dur = max(2.0, 0.6 * len(tokens))
            else:
                gap = nxt - st
                # bài hát liền mạch -> hát gần hết khoảng đến câu sau; quãng nghỉ dài -> chỉ tô trong thời gian hát ước tính
                dur = max(0.3, gap - 0.1) if gap <= 7 else min(gap - 0.1, max(2.0, 0.6 * len(tokens)))
            words = _chia_thoi_gian(tokens, st, st + dur)
        if words:
            lines.append(words)
    return lines

_RE_SRT_T = re.compile(r'(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)')

def parse_srt(text):
    def _sec(h, m, s, ms):
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, '0')[:3]) / 1000.0
    lines = []
    for block in re.split(r'\n\s*\n', text.replace('\r\n', '\n').replace('\r', '\n')):
        rows = block.strip().split('\n')
        for k, r in enumerate(rows):
            m = _RE_SRT_T.search(r)
            if not m:
                continue
            g = m.groups()
            s, e = _sec(*g[0:4]), _sec(*g[4:8])
            tokens = re.sub(r'<[^>]+>|\{[^}]*\}', '', ' '.join(rows[k + 1:])).split()
            tokens = [x[2] for x in _be_tu_cjk([[0, 1, t] for t in tokens])]
            words = _chia_thoi_gian(tokens, s, max(e, s + 0.2))
            if words:
                lines.append(words)
            break
    lines.sort(key=lambda L: L[0][0])
    return lines

def _tag_lrc(t):
    t = max(0.0, t)
    m = int(t // 60)
    return f"{m:02d}:{t - m * 60:05.2f}"

def viet_lrc(lines, meta="", da_sua=False):
    out = ["[by:Render Studio Pro - da chinh sua tay, app se khong tu nhan dien lai file nay]" if da_sua else
           "[by:Render Studio Pro - tu nhan dien, ban co the sua chu sai roi luu lai; xoa file nay de nhan dien lai]"]
    if meta:
        out.append(f"[re:rsp-auto v2 {meta}]")   # ghi nho ngon ngu da nhan dien: doi ngon ngu thi app tu nhan dien lai
    for words in lines:
        seg = [f"[{_tag_lrc(words[0][0])}]"]
        for ws, we, tx in words:
            seg.append(f"<{_tag_lrc(ws)}>{tx} ")
        seg.append(f"<{_tag_lrc(words[-1][1])}>")
        out.append("".join(seg))
    return "\n".join(out) + "\n"

def _tag_srt(t):
    t = max(0.0, t)
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    sec, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"

def noi_chu(words):
    t = ''
    for w in words: t += ('' if not t or (_la_cjk(t[-1]) and _la_cjk(w[2][0])) else ' ') + w[2]
    return t

def viet_srt(lines):
    """Mỗi dòng lời = 1 phụ đề SRT chuẩn (số thứ tự, mốc giờ, chữ). Mở bằng Notepad sửa chữ sai rồi lưu lại là xong."""
    out = []
    for i, words in enumerate(lines, 1):
        s0, e0 = words[0][0], max(words[-1][1], words[0][0] + 0.2)
        out.append(f"{i}\n{_tag_srt(s0)} --> {_tag_srt(e0)}\n{noi_chu(words)}\n")
    return "\n".join(out)

def _khoa_cache(song_path):
    try:
        st = os.stat(song_path)
        key = f"{os.path.abspath(song_path)}|{st.st_size}|{int(st.st_mtime)}"
    except Exception:
        key = os.path.abspath(song_path)
    return hashlib.md5(key.encode('utf-8', errors='ignore')).hexdigest()

def tim_file_loi(song_path, suffix=""):
    """suffix='' -> file lời GỐC (bai1.srt); suffix='.en' -> file lời ĐÃ DỊCH sang tiếng Anh (bai1.en.srt).
    Hai loại để riêng file để bản dịch không bao giờ đè / bị nhầm với lời gốc."""
    base = os.path.splitext(song_path)[0] + suffix
    for ext in ('.srt', '.lrc'):     # ưu tiên .srt (.lrc chỉ còn để đọc file cũ bạn đã có sẵn)
        if os.path.exists(base + ext):
            return base + ext
    for ext in ('.srt', '.lrc'):
        p = os.path.join(LYRICS_CACHE_DIR, _khoa_cache(song_path + suffix) + ext)
        if os.path.exists(p):
            return p
    return ""

def doc_file_loi(path):
    text = _doc_text_file(path)
    return _ap_moc_chu(path, parse_srt(text)) if path.lower().endswith('.srt') else parse_lrc(text)

def luu_file_loi(song_path, lines, meta="", da_sua=False, suffix=""):
    """Lưu lời nhận diện được cạnh file nhạc (để bạn sửa chữ sai, lần sau dùng lại luôn). Không ghi được thì lưu vào Render_Workspace.
    suffix='.en' -> lưu thành bai1.en.srt (file lời DỊCH), không đè file lời gốc bai1.srt."""
    ext = ".srt"
    content = viet_srt(lines)
    if not da_sua:
        # Dòng đánh dấu ở khối đầu tiên (không có mốc giờ nên trình đọc phụ đề của app tự bỏ qua):
        # nhờ dấu này app biết file do CHÍNH APP tạo + phiên bản bộ lọc, để tự nhận diện lại khi bản cũ hay làm mất câu hát.
        # md5 = dấu vân tay của lời: bạn sửa chữ / giờ trong file là app biết ngay, từ đó giữ nguyên bản sửa, không nhận diện đè lên
        content = f"Render Studio Pro - tu nhan dien [rsp-auto v4 {meta} md5={_md5_than('x' + chr(10) * 2 + content)}]\n\n" + content
    p = os.path.splitext(song_path)[0] + suffix + ext
    try:
        with open(p, 'w', encoding='utf-8') as f:
            f.write(content)
        _ghi_moc_chu(p, lines)
        return p
    except Exception:
        p = os.path.join(LYRICS_CACHE_DIR, _khoa_cache(song_path + suffix) + ext)
        with open(p, 'w', encoding='utf-8') as f:
            f.write(content)
        _ghi_moc_chu(p, lines)
        return p

# ---------------------------- WHISPER (nhận diện lời) ----------------------------
def _dam_bao_faster_whisper():
    try:
        import faster_whisper  # noqa
        return True
    except ImportError:
        pass
    if getattr(sys, 'frozen', False):
        return False  # bản .exe đóng gói không tự pip được
    print("📥 Đang cài thư viện nhận diện lời (faster-whisper, ~200MB) - chỉ cài 1 lần, vui lòng chờ...")
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        subprocess.run([sys.executable, "-m", "pip", "install", "faster-whisper"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, check=True)
        importlib.invalidate_caches()
        import faster_whisper  # noqa
        return True
    except Exception:
        return False

def _lam_muot_thoi_gian(words):
    prev_e = 0.0
    for w in words:
        w[0] = max(w[0], prev_e)
        w[1] = max(w[1], w[0] + 0.08)
        prev_e = w[1]
    return words

def _chia_dong_hat(words, max_words=8, max_gap=1.2):
    """Cắt chuỗi từ thành từng dòng hiển thị: ngắt ở quãng lặng dài, dòng quá dài thì chia đều."""
    nhom, cur = [], []
    for w in words:
        if cur and w[0] - cur[-1][1] > max_gap:
            nhom.append(cur)
            cur = []
        cur.append(w)
    if cur:
        nhom.append(cur)
    out = []
    for g in nhom:
        if len(g) <= max_words:
            out.append(g)
            continue
        size = math.ceil(len(g) / math.ceil(len(g) / max_words))
        for i in range(0, len(g), size):
            out.append(g[i:i + size])
    return out

def _giai_ma_16k(path):
    """Giải mã bài nhạc -> mảng float32 mono 16kHz bằng ffmpeg của app (không phụ thuộc thư viện 'av' của máy, hay bị lỗi phiên bản)."""
    import numpy as np
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    r = subprocess.run([FFMPEG_EXE, "-nostdin", "-i", path, "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError("ffmpeg không giải mã được bài nhạc để nhận diện lời")
    return np.frombuffer(r.stdout, dtype=np.float32).copy()

_AO_GIAC = ('subscribe', 'đăng ký kênh', 'đăng kí kênh', 'ghiền mì gõ', 'cảm ơn các bạn đã', 'hẹn gặp lại các bạn', 'like và share',
            'thanks for watching', 'thank you for watching', 'amara.org', 'subtitles by', 'phụ đề', 'bỏ lỡ những video')

def _la_chu_ao_giac(text, nsp, alp):
    """Whisper hay 'bịa' chữ khi gặp nhạc không lời: câu lặp một cụm ngắn nhiều lần, hoặc câu quảng cáo quen thuộc."""
    t = re.sub(r'[^\w\s]', ' ', text.lower()).split()
    low = ' '.join(t)
    if any(k in low for k in _AO_GIAC):
        return True
    for n in (1, 2, 3, 4):
        if len(t) >= 3 * n:
            gram = t[:n]
            lap = 0
            for i in range(0, len(t) - n + 1, n):
                if t[i:i + n] == gram: lap += 1
                else: break
            if lap >= 3 and (lap * n >= len(t) - n) and (nsp > 0.6 and alp < -1.0):
                return True   # chỉ kết luận "bịa" khi CẢ HAI tín hiệu đều rất xấu — điệp khúc hát lặp thật (nsp/alp vừa) vẫn được giữ
    return False

def _siet_moc_theo_giong(lines, audio, nhan=""):
    """Whisper hay đặt mốc BẮT ĐẦU câu sớm hơn lúc hát thật (dính phần nhạc dạo) và mốc KẾT THÚC trễ (kéo sang quãng nhạc nghỉ).
    Dùng Silero VAD (có sẵn trong faster-whisper) dò đoạn có GIỌNG thật rồi kéo đầu/cuối từng câu về sát đoạn đó,
    để chữ chỉ hiện khi bắt đầu hát và tắt khi hết câu. Lỗi bất kỳ -> giữ nguyên mốc cũ (không bao giờ làm mất lời)."""
    _VAD_LAST['ok'] = False
    if not lines:
        return lines
    try:
        if not _dam_bao_faster_whisper():      # bộ OpenAI Whisper gốc không kèm VAD -> dùng VAD của faster-whisper (tự cài nếu thiếu)
            print(f"⚠️ [{nhan}] Thiếu thư viện faster-whisper nên KHÔNG siết được mốc theo giọng hát (chữ có thể hiện sớm lúc nhạc dạo). Hãy chạy: pip install faster-whisper")
            return lines
        from faster_whisper.vad import get_speech_timestamps, VadOptions
        ts = get_speech_timestamps(audio, VadOptions(threshold=0.35, min_speech_duration_ms=150,
                                                     min_silence_duration_ms=300, speech_pad_ms=60))
        sp = [(t['start'] / 16000.0, t['end'] / 16000.0) for t in ts]
    except Exception as _e:
        print(f"⚠️ [{nhan}] Không siết được mốc theo giọng hát (giữ mốc gốc của Whisper): {str(_e)[:120]}")
        return lines
    _VAD_LAST['ok'] = True
    if not sp:
        return lines
    n = _sua_chu_dau_cuoi(lines, sp)
    try: _VAD_LAST['sp'] = _do_giong(audio); _ngan_dai(lines, sp)
    except Exception: pass
    print(f"🎯 [{nhan}] Đã canh lại đầu / cuối câu theo giọng hát thật ({n} chỗ), các chữ ở giữa giữ đúng mốc AI nghe được.")
    return lines

def _thu_muc_model():
    """Thư mục chứa model Whisper cạnh app (Render_Workspace/Models) - đường dẫn cố định, ghi được, không phụ thuộc user Windows của từng máy."""
    d = os.path.abspath(os.path.join(WORKSPACE_DIR, "Models"))
    try: os.makedirs(d, exist_ok=True)
    except Exception: pass
    return d

def _nguon_model(model_size):
    """Tìm model đã có sẵn trên máy (ưu tiên thư mục Models cạnh app, rồi cache HuggingFace mặc định) để chạy OFFLINE.
    Không có -> trả về tên model để faster-whisper tự tải vào thư mục Models (cần Internet, lần đầu)."""
    roots = [_thu_muc_model()]
    try:
        from huggingface_hub.constants import HF_HUB_CACHE
        roots.append(HF_HUB_CACHE)
    except Exception:
        pass
    for goc in roots:
        ung_vien = [os.path.join(goc, model_size), os.path.join(goc, f"faster-whisper-{model_size}")]
        snap = os.path.join(goc, f"models--Systran--faster-whisper-{model_size}", "snapshots")
        try:
            if os.path.isdir(snap):
                ung_vien += [os.path.join(snap, s) for s in sorted(os.listdir(snap))]
        except Exception:
            pass
        for c in ung_vien:
            if os.path.isfile(os.path.join(c, "model.bin")):
                return c
    return model_size

def _nhan_dien_whisper(song_path, ngon_ngu, model_size, nhan, on_pct=None, task='transcribe', ep_gpu=False, tt=None):
    """task='transcribe' = nhận diện nguyên bản; task='translate' = DỊCH lời sang tiếng Anh (khả năng dịch gốc của Whisper, mọi ngôn ngữ nguồn đều ra tiếng Anh).
    ep_gpu=True = ÉP chạy GPU: không dùng được GPU thì BÁO LỖI và dừng bài đó, tuyệt đối không âm thầm rơi về CPU (large-v3 trên CPU chậm gấp nhiều lần)."""
    if task not in ('transcribe', 'translate'):
        task = 'transcribe'
    if not _dam_bao_faster_whisper():
        raise RuntimeError("Chưa có thư viện nhận diện lời (faster-whisper). Hãy chạy: pip install faster-whisper (hoặc đặt file .srt cạnh bài nhạc).")
    from faster_whisper import WhisperModel
    key = f"faster:{model_size}:{'gpu' if ep_gpu else 'auto'}"
    model = _WHISPER_MODELS.get(key)
    if model is None:
        print(f"🧠 [{nhan}] Đang nạp model Whisper '{model_size}' (lần đầu sẽ tải về vài trăm MB, cần Internet)...")
        def _tao_model(dev, ct, **kw2):
            try:
                return WhisperModel(_nguon_model(model_size), device=dev, compute_type=ct, download_root=_thu_muc_model(), **kw2)
            except ValueError as _ve:
                if model_size == 'large-v3-turbo' and 'model size' in str(_ve).lower():
                    print(f"ℹ️ [{nhan}] Bản faster-whisper cũ chưa có large-v3-turbo -> dùng large-v3 (hãy chạy: pip install -U faster-whisper)")
                    return WhisperModel(_nguon_model('large-v3'), device=dev, compute_type=ct, download_root=_thu_muc_model(), **kw2)
                raise
        model = None
        loi_gpu = None
        try:
            # Thử GPU NVIDIA trước (large-v3 chạy trên CPU rất chậm); thử chạy 1 đoạn câm ngắn để chắc chắn CUDA/cuDNN dùng được
            import numpy as _np
            if not _ai_co_gpu() and not ep_gpu: raise _KhoiThuCard(_GPU_AI['ly_do'])      # đã biết card không dùng được (hoặc đang tải thư viện) -> khỏi thử lại
            if ep_gpu and _CUDA_TAI['luong'] is not None and _CUDA_TAI['luong'].is_alive(): raise RuntimeError("đang tải thư viện CUDA, chờ tải xong rồi render lại")
            _nv = (_xem_card()['nv'] or [('', '', 99999)])[0]; _cac = ("float16", "int8_float16", "int8")
            if re.search(r'GTX 16\d\d|MX4\d\d', _nv[0]): _cac = ("int8_float32", "int8")      # dòng GTX 16xx hay ra kết quả hỏng khi tính float16
            elif _nv[2] < 5500: _cac = ("int8_float16", "int8")                                  # 4 GB: float16 vừa đủ nạp nhưng hết bộ nhớ giữa bài
            for _kieu in _cac:      # card ít bộ nhớ (4 GB) hoặc đời cũ: thử bản nén nhẹ hơn trước khi rơi về CPU
                try:
                    m_gpu = _tao_model("cuda", _kieu)
                    list(m_gpu.transcribe(_np.zeros(16000, dtype=_np.float32), beam_size=1)[0])
                    break
                except Exception as _eg:
                    m_gpu = None
                    if _kieu == "int8" or not re.search(r"memory|float16|compute type", str(_eg), re.I): raise
            model = m_gpu
            print(f"🚀 [{nhan}] Whisper '{model_size}' đang chạy bằng GPU (CUDA, {_kieu})")
        except Exception as _e:
            loi_gpu = _e
            _thay = _ai_co_gpu(); _GPU_AI['ok'] = False
            if not isinstance(_e, _KhoiThuCard): _GPU_AI['ly_do'] = _ly_do_card(_e)
            print(f"🖥️ [{nhan}] AI chưa chạy được bằng card: {_GPU_AI['ly_do']}")
            print(f"ℹ️ [{nhan}] Không dùng được GPU cho Whisper ({str(_e)[:120]})" + (" -> DỪNG vì đang bật 'Ép chạy GPU'" if ep_gpu else " -> chạy bằng CPU (large-v3 sẽ khá chậm)"))
            model = None
        if model is None and ep_gpu:
            raise RuntimeError(f"Đang bật ÉP GPU nhưng không dùng được: {_GPU_AI['ly_do'][:200]}. "
                               "Kiểm tra: máy có card NVIDIA + driver mới, và cài bản faster-whisper/ctranslate2 hỗ trợ CUDA (pip install -U faster-whisper). "
                               "App KHÔNG tự chạy CPU ở chế độ này. Muốn chạy CPU thì tắt 'Ép chạy bằng GPU'.")
        if model is None and _thay and model_size.startswith('large') and 'turbo' not in model_size: raise _DoiCachCPU()
        if model is None:
            try:
                model = _tao_model("cpu", "int8", cpu_threads=min(8, os.cpu_count() or 4))
            except Exception as _em:
                raise RuntimeError(f"Không nạp được model Whisper '{model_size}' (máy chưa có model và không tải được từ Internet). "
                                   f"Hãy chép thư mục model vào: {_thu_muc_model()}  hoặc kiểm tra mạng. Chi tiết: {str(_em)[:100]}")
        _WHISPER_MODELS[key] = model
    audio = _giai_ma_16k(song_path)
    # no_speech_threshold/log_prob_threshold = None: không để Whisper tự bỏ cả đoạn hát vì nhạc nền lớn (nguyên nhân mất lời từng đoạn)
    # VAD (ngưỡng thấp) chỉ để loại đoạn nhạc không lời, tránh Whisper "ảo giác" ra chữ
    # Chỉ hiện lyric từng câu: word_timestamps=False -> Whisper khỏi căn mốc từng chữ (phần karaoke đã xoá;
    # đó là bước chậm và dễ treo nhất), chỉ lấy mốc từng ĐOẠN hát là đủ hiện lyric, nhanh hơn hẳn.
    # Ưu tiên KHÔNG MẤT CÂU HÁT: VAD nới lỏng (giọng hát nhỏ/mềm vẫn được giữ), no_speech_threshold cao,
    # và KHÔNG dùng hallucination_silence_threshold (tham số này từng làm mất câu hát sau quãng nhạc dài).
    kw = dict(language=None if ngon_ngu == 'auto' else ngon_ngu, task=task,
              word_timestamps=WHISPER_WORD_TS, condition_on_previous_text=False, beam_size=5,
              vad_filter=True, vad_parameters=dict(threshold=0.2, min_silence_duration_ms=500, speech_pad_ms=600),
              no_speech_threshold=None, log_prob_threshold=-1.2, compression_ratio_threshold=2.4)
    try:      # bài có đoạn dạo dài / nói đầu bài: nghe nhiều đoạn rồi mới kết luận ngôn ngữ (bản faster-whisper cũ chưa có thì bỏ qua)
        import inspect
        if ngon_ngu == 'auto' and 'language_detection_segments' in inspect.signature(model.transcribe).parameters: kw['language_detection_segments'] = 4
    except Exception: pass
    segs, info = model.transcribe(audio, **kw)
    if ngon_ngu == 'auto' and getattr(info, 'language', '') != 'vi' and float(getattr(info, 'language_probability', 1) or 0) < .6 and re.search('[ăđơưĂĐƠƯ\u1ea0-\u1ef9]', os.path.basename(song_path)):
        print(f"🇻🇳 [{nhan}] AI phân vân ngôn ngữ ({info.language}), tên bài là tiếng Việt -> nghe bằng tiếng Việt.")
        kw['language'] = 'vi'; segs, info = model.transcribe(audio, **kw)
    if tt is not None:
        tt['lang'] = getattr(info, 'language', '') or ''
    print(f"🌐 [{nhan}] Ngôn ngữ nguồn: {getattr(info, 'language', '?')} (độ tin cậy {float(getattr(info, 'language_probability', 0) or 0):.0%}, bạn chọn: {ngon_ngu})"
          + (" -> ĐÃ DỊCH sang tiếng Anh (translate)" if task == 'translate' else ""))
    total = float(getattr(info, 'duration', 0) or 0)
    # Khi dịch, lời ra là tiếng Anh nên không áp giới hạn chữ CJK theo ngôn ngữ nguồn
    lines = _segs_thanh_dong(segs, total, 'en' if task == 'translate' else ngon_ngu, 'en' if task == 'translate' else getattr(info, 'language', ''), on_pct)
    if task == 'transcribe':
        try: lines = _nghe_lai_cho_trong(lambda d: model.transcribe(d, **{**{k: v for k, v in kw.items() if k not in ('vad_parameters', 'language_detection_segments')}, 'vad_filter': False, 'language': getattr(info, 'language', None)})[0], audio, lines, getattr(info, 'language', None), nhan)
        except Exception as e: print(f"ℹ️ [{nhan}] Bỏ qua bước nghe lại quãng trống: {str(e)[:120]}")
    return _siet_moc_theo_giong(lines, audio, nhan)

# True = Whisper căn mốc từng chữ rồi lấy chữ đầu/chữ cuối làm đầu/cuối câu (khớp giọng hát hơn, chậm hơn một chút). False = mốc theo đoạn như cũ.
WHISPER_WORD_TS = True

def _segs_thanh_dong(segs, total, ngon_ngu, ngon_ngu_that, on_pct=None):
    """Lọc đoạn 'ảo giác' rồi gom thành các dòng lời. Dùng chung cho faster-whisper và OpenAI Whisper gốc.
    Giữ nguyên mốc TỪNG CHỮ, cắt câu ở chỗ ca sĩ nghỉ / dấu câu."""
    lines = []
    for seg in segs:
        if on_pct and total > 0:
            on_pct(min(99.0, seg.end / total * 100.0))
        # bỏ đoạn nhạc không lời bị Whisper "ảo giác" ra chữ — ngưỡng NỚI LỎNG để không bỏ nhầm câu hát thật
        # (giọng hát nhỏ sau nhạc nền lớn, hoặc điệp khúc hát lặp, từng bị các ngưỡng cũ cắt mất)
        nsp, alp = (getattr(seg, 'no_speech_prob', 0) or 0), (getattr(seg, 'avg_logprob', 0) or 0)
        if nsp > 0.95 and alp < -1.5:
            continue
        ps = [float(getattr(w, 'probability', None) or 0) for w in (getattr(seg, 'words', None) or [])]      # 'la la la', 'yeah yeah' hát lặp thật thì AI nghe chắc từng chữ -> giữ
        if (getattr(seg, 'compression_ratio', 0) or 0) > 3.4 and not (ps and sum(ps) / len(ps) > .55):
            continue
        if _la_chu_ao_giac(seg.text or '', nsp, alp):
            continue
        words = []
        for w in (getattr(seg, 'words', None) or []):
            tx = (w.word or '').strip()
            if tx and words and w.word[:1] in "'’-" and w.end is not None:      # "don" + "'t" -> "don't"
                words[-1][1], words[-1][2] = float(w.end), words[-1][2] + tx
            elif tx and w.start is not None and w.end is not None:
                words.append(_Tu([float(w.start), float(w.end), tx])); words[-1].p = float(getattr(w, 'probability', None) or 1.0)
        if not words:
            words = _chia_thoi_gian((seg.text or '').split(), float(seg.start), float(seg.end))
        if words:
            lines.extend(_don_chu_cau(g) for g in _ngat_cau_hat(_lam_muot_thoi_gian(words)))
    return lines

def _dam_bao_openai_whisper():
    try:
        import whisper  # noqa
        return hasattr(whisper, 'load_model')
    except ImportError:
        pass
    if getattr(sys, 'frozen', False):
        return False
    print("📥 Đang cài OpenAI Whisper (openai-whisper + PyTorch, vài GB) - chỉ cài 1 lần, vui lòng chờ...")
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        subprocess.run([sys.executable, "-m", "pip", "install", "-U", "openai-whisper"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, check=True)
        importlib.invalidate_caches()
        import whisper  # noqa
        return True
    except Exception:
        return False

def _nhan_dien_openai_whisper(song_path, ngon_ngu, model_size, nhan, on_pct=None, task='transcribe', ep_gpu=False, tt=None):
    """Nhận diện / DỊCH bằng thư viện OpenAI Whisper gốc (github.com/openai/whisper): chạy PyTorch, có GPU thì dùng fp16.
    Dùng được file large-v3.pt BẢN GỐC bạn đã tải tay (đặt trong ~/.cache/whisper) - load_model('large-v3') sẽ dùng đúng file đó.
    task='translate' = dịch lời sang tiếng Anh. ep_gpu=True = không thấy CUDA thì BÁO LỖI, không âm thầm chạy CPU."""
    if task not in ('transcribe', 'translate'):
        task = 'transcribe'
    if not _dam_bao_openai_whisper():
        raise RuntimeError("Chưa có thư viện OpenAI Whisper. Hãy chạy: pip install -U openai-whisper (hoặc chọn bộ nhận diện faster-whisper).")
    import whisper
    from types import SimpleNamespace as NS
    import torch
    if model_size == 'large-v3-turbo': model_size = 'turbo'
    co_cuda = bool(torch.cuda.is_available())
    if ep_gpu and not co_cuda:
        raise RuntimeError("Đang bật ÉP GPU nhưng PyTorch không thấy GPU CUDA nào. App KHÔNG tự chạy CPU ở chế độ này. "
                           "Hãy cài PyTorch bản có CUDA (ví dụ: pip install torch --index-url https://download.pytorch.org/whl/cu121) "
                           "và cập nhật driver NVIDIA, hoặc tắt 'Ép chạy bằng GPU'.")
    dev = "cuda" if co_cuda else "cpu"
    key = f"openai:{model_size}:{dev}"
    model = _WHISPER_MODELS.get(key)
    if model is None:
        print(f"🧠 [{nhan}] Đang nạp OpenAI Whisper '{model_size}' trên {dev.upper()} (lần đầu tải model, cần Internet)..."
              + (" 🚀 GPU (CUDA, fp16)" if dev == "cuda" else ""))
        if dev == "cpu":
            print(f"ℹ️ [{nhan}] PyTorch không thấy GPU CUDA -> chạy CPU, rất chậm với large-v3 (muốn dùng GPU hãy cài bản PyTorch có CUDA).")
        model = whisper.load_model(model_size, device=dev)
        _WHISPER_MODELS[key] = model
    audio = _giai_ma_16k(song_path)
    total = len(audio) / 16000.0
    if on_pct: on_pct(2.0)
    use_fp16 = (next(model.parameters()).device.type == "cuda")
    kw = dict(language=None if ngon_ngu == 'auto' else ngon_ngu, task=task, word_timestamps=WHISPER_WORD_TS, condition_on_previous_text=False,
              beam_size=5, fp16=use_fp16, verbose=None,
              no_speech_threshold=None, logprob_threshold=-1.2, compression_ratio_threshold=2.4)
    res = model.transcribe(audio, **kw)   # không dùng hallucination_silence_threshold: từng làm mất câu hát sau quãng nhạc dài
    lang = res.get('language', '?')
    if tt is not None:
        tt['lang'] = '' if lang == '?' else lang
    print(f"🌐 [{nhan}] (OpenAI Whisper) Ngôn ngữ nguồn: {lang} (bạn chọn: {ngon_ngu})"
          + (" -> ĐÃ DỊCH sang tiếng Anh (translate)" if task == 'translate' else ""))
    segs = []
    for sg in res.get('segments', []):
        words = [NS(word=w.get('word', ''), start=w.get('start'), end=w.get('end'), probability=w.get('probability')) for w in (sg.get('words') or [])]
        segs.append(NS(text=sg.get('text', ''), start=sg.get('start', 0.0), end=sg.get('end', 0.0), words=words,
                       no_speech_prob=sg.get('no_speech_prob', 0), avg_logprob=sg.get('avg_logprob', 0),
                       compression_ratio=sg.get('compression_ratio', 0)))
    out = _segs_thanh_dong(segs, 0, 'en' if task == 'translate' else ngon_ngu, 'en' if task == 'translate' else lang, None)
    if task == 'transcribe':
        def _nghe(d):
            k3 = dict(kw, language=lang if lang != '?' else None); kq = []
            for sg in model.transcribe(d, **k3).get('segments', []):
                ws = [NS(word=w.get('word', ''), start=w.get('start'), end=w.get('end'), probability=w.get('probability')) for w in (sg.get('words') or [])]
                kq.append(NS(text=sg.get('text', ''), start=sg.get('start', 0.0), end=sg.get('end', 0.0), words=ws, no_speech_prob=sg.get('no_speech_prob', 0), avg_logprob=sg.get('avg_logprob', 0), compression_ratio=sg.get('compression_ratio', 0)))
            return kq
        try: out = _nghe_lai_cho_trong(_nghe, audio, out, lang, nhan)
        except Exception as e: print(f"ℹ️ [{nhan}] Bỏ qua bước nghe lại quãng trống: {str(e)[:120]}")
    out = _siet_moc_theo_giong(out, audio, nhan)
    if on_pct: on_pct(100.0)
    return out

# ---------------------------- DỊCH LỜI SANG NHIỀU NGÔN NGỮ ----------------------------
# Whisper tự nó CHỈ dịch được sang tiếng Anh (task='translate'). Muốn dịch sang tiếng Việt / Hàn / Pháp...
# thì app làm 2 bước: (1) nhận diện lời gốc bằng large-v3 trên GPU (ngôn ngữ nguồn TỰ NHẬN DIỆN nếu để 'auto'),
# (2) dịch từng DÒNG lời sang ngôn ngữ đích bằng Google Dịch (thư viện deep-translator, không cần API key,
# cần Internet) rồi chia lại mốc thời gian của dòng cho các từ đã dịch -> lyric dịch vẫn hiện đúng từng câu.
NGON_NGU_DICH = {
    'vi': 'Tiếng Việt', 'en': 'English', 'ko': '한국어 (Hàn)', 'ja': '日本語 (Nhật)', 'zh-CN': '中文 giản thể (Trung)',
    'zh-TW': '中文 phồn thể (Đài Loan)', 'th': 'ไทย (Thái)', 'fr': 'Français (Pháp)', 'de': 'Deutsch (Đức)',
    'es': 'Español (Tây Ban Nha)', 'pt': 'Português (Bồ Đào Nha)', 'ru': 'Русский (Nga)', 'it': 'Italiano (Ý)',
    'nl': 'Nederlands (Hà Lan)', 'pl': 'Polski (Ba Lan)', 'tr': 'Türkçe (Thổ Nhĩ Kỳ)', 'uk': 'Українська (Ukraine)',
    'ar': 'العربية (Ả Rập)', 'hi': 'हिन्दी (Ấn Độ)', 'id': 'Bahasa Indonesia', 'ms': 'Bahasa Melayu (Malaysia)',
    'fil': 'Filipino', 'sv': 'Svenska (Thụy Điển)', 'cs': 'Čeština (Séc)', 'el': 'Ελληνικά (Hy Lạp)',
}
_MAP_WHISPER_SANG_GOOGLE = {'zh': 'zh-CN', 'iw': 'he', 'jw': 'jv', 'nn': 'no', 'nb': 'no'}

def _ma_google(ma):
    """Đổi mã ngôn ngữ (kiểu Whisper: 'zh', 'vi'...) sang mã Google Dịch ('zh-CN', 'vi'...)."""
    if not ma:
        return 'auto'
    ma = str(ma).strip()
    return _MAP_WHISPER_SANG_GOOGLE.get(ma, ma)

def _dam_bao_cong_cu_dich():
    try:
        import deep_translator  # noqa
        return True
    except ImportError:
        pass
    if getattr(sys, 'frozen', False):
        return False  # bản .exe đóng gói không tự pip được
    print("📥 Đang cài thư viện dịch lời (deep-translator, rất nhẹ) - chỉ cài 1 lần, vui lòng chờ...")
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        subprocess.run([sys.executable, "-m", "pip", "install", "deep-translator"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, check=True)
        importlib.invalidate_caches()
        import deep_translator  # noqa
        return True
    except Exception:
        return False

def _tach_tu_ban_dich(text, sang):
    """Tách câu đã dịch thành các 'từ' để chia thời gian: tiếng Nhật/Trung không có dấu cách -> tách từng ký tự;
    tiếng Thái cũng gần như không có dấu cách giữa các từ -> tách theo cụm ngắn; còn lại tách theo dấu cách."""
    text = (text or '').strip()
    if not text:
        return []
    if sang in ('ja', 'zh-CN', 'zh-TW'):
        return [c for c in text if not c.isspace()]
    if sang == 'th':
        khoi = [k for k in text.split() if k]
        if len(khoi) <= 1 and len(text) > 12:   # cả câu dính liền -> tách từng 4 ký tự cho chữ vẫn chạy được
            return [text[i:i + 4] for i in range(0, len(text), 4)]
        return khoi
    return text.split()

def _dich_cac_dong(lines, sang, tu_lang, nhan):
    """Dịch từng dòng lời sang ngôn ngữ 'sang' (mã Google). tu_lang = ngôn ngữ nguồn đã nhận diện được (''/'auto' = để Google tự nhận diện).
    Giữ nguyên mốc bắt đầu/kết thúc của từng dòng, chia lại thời gian cho các từ đã dịch theo độ dài từ."""
    if not lines:
        return lines
    dich_sang_ten = NGON_NGU_DICH.get(sang, sang)
    src = _ma_google(tu_lang) if tu_lang and tu_lang != 'auto' else 'auto'
    if src != 'auto' and src.split('-')[0].lower() == sang.split('-')[0].lower():
        print(f"ℹ️ [{nhan}] Bài hát đã là {dich_sang_ten} rồi -> không cần dịch, giữ nguyên lời gốc.")
        return lines
    if not _dam_bao_cong_cu_dich():
        raise RuntimeError("Chưa có thư viện dịch lời (deep-translator). Hãy chạy: pip install deep-translator (dịch online cần Internet).")
    from deep_translator import GoogleTranslator
    print(f"🌍 [{nhan}] Đang dịch {len(lines)} dòng lời: {src if src != 'auto' else 'tự nhận diện'} -> {dich_sang_ten} (Google Dịch, cần Internet)...")
    tr = GoogleTranslator(source=src, target=sang)
    texts = [' '.join(w[2] for w in line) for line in lines]
    kq = None
    try:
        kq = tr.translate_batch(texts)     # dịch cả lô 1 lần gọi
    except Exception:
        kq = None
    if not kq or len(kq) != len(texts):
        kq = []
        for t in texts:                     # lô lỗi -> dịch từng dòng, dòng nào lỗi thì giữ nguyên câu gốc
            try:
                kq.append(tr.translate(t) or t)
            except Exception:
                kq.append(t)
    out, so_doi = [], 0
    for line, txt_dich in zip(lines, kq):
        txt_dich = (txt_dich or '').strip()
        if not txt_dich or txt_dich == ' '.join(w[2] for w in line):
            out.append(line)
            continue
        so_doi += 1
        toks = _tach_tu_ban_dich(txt_dich, sang)
        out.append(_chia_thoi_gian(toks, line[0][0], line[-1][1]) or line)
    print(f"✅ [{nhan}] Đã dịch {so_doi}/{len(lines)} dòng sang {dich_sang_ten}. (Mốc thời gian của dòng giữ nguyên như lời gốc; trong dòng, thời gian được chia lại theo độ dài từ đã dịch.)")
    return out

def _loi_can_lam_lai(path, cfg, ngon_ngu):
    """File lời (.srt/.lrc) do CHÍNH APP tạo ra (có dòng đánh dấu) nhưng thuộc thế hệ bộ lọc CŨ (trước v3,
    hay làm MẤT câu hát) hoặc khác ngôn ngữ đang chọn -> nhận diện lại 1 lần. Bản cũ luôn được lưu thành .bak.
    File KHÔNG có dòng đánh dấu của app = file của bạn tự đặt/sửa -> KHÔNG bao giờ bị đụng tới."""
    if cfg.get('nguon') != 'auto' or not path.lower().endswith(('.lrc', '.srt')):
        return False
    if trang_thai_file_loi(path)[0] != 'app':
        return False          # file của bạn, hoặc file app tạo mà bạn ĐÃ SỬA -> không đụng tới
    try:
        head = _doc_text_file(path)[:600]
    except Exception:
        return False
    if 'Render Studio Pro - tu nhan dien' not in head:
        return False
    m = re.search(r'rsp-auto v(\d+)', head)
    if not m or int(m.group(1)) < 3:
        return True          # file do bản app cũ tạo (bộ lọc cũ hay cắt mất câu hát / chữ bịa) -> làm lại 1 lần
    m2 = re.search(r'lang=(\w+)', head)
    return ngon_ngu != 'auto' and bool(m2) and m2.group(1) != ngon_ngu

def _doc_loi_va_siet(song_path, p, suffix, nhan):
    """Đọc file lời. Nếu là file do CHÍNH APP tạo (có dòng đánh dấu) mà chưa được siết mốc theo giọng hát
    (chưa có 'vad=1') thì siết 1 lần: chữ không còn hiện sớm lúc nhạc dạo. Bản gốc lưu thành .bak, file sau đó
    mang dấu 'vad=1' nên lần sau không làm lại. File bạn tự đặt/không có dòng đánh dấu của app -> KHÔNG bị đụng tới."""
    lines = doc_file_loi(p)
    try:
        head = _doc_text_file(p)[:600]
    except Exception:
        return lines
    if not lines or 'Render Studio Pro - tu nhan dien' not in head or 'vad=1' in head:
        return lines
    try:
        moi = _siet_moc_theo_giong(lines, _giai_ma_16k(song_path), nhan)
        if not _VAD_LAST['ok']:
            return lines
        m = re.search(r'\[rsp-auto v\d+ ([^\]]*)\]', head)
        meta = ((m.group(1) if m else '') + ' vad=1').strip()
        try: shutil.copy2(p, p + ".bak")
        except Exception: pass
        luu_file_loi(song_path, moi, meta, suffix=suffix)
        print(f"🎯 [{nhan}] Đã siết lại mốc thời gian file lời cũ '{os.path.basename(p)}' theo giọng hát thật (bản gốc: {os.path.basename(p)}.bak)")
        return moi
    except Exception as e:
        print(f"⚠️ [{nhan}] Không siết được mốc file lời cũ (giữ nguyên): {str(e)[:120]}")
        return lines

_LOI_DA_LAM_MOI = set()       # (bài, hậu tố) đã xoá file lời cũ trong lượt render này -> mỗi bài chỉ xoá + nhận diện lại 1 lần mỗi lượt
_LOI_DA_LAM_MOI_LOCK = threading.Lock()

def _xoa_loi_cu_cua_app(song_path, suffixes, cfg, nhan):
    """Mỗi lượt render (chế độ tự nhận diện): XOÁ file lời cũ do CHÍNH APP tạo (có dòng đánh dấu) rồi nhận diện lại,
    nên chỉ còn đúng 1 file .srt mới. File bạn tự đặt/tự sửa (không có dòng đánh dấu) thì KHÔNG bao giờ bị xoá."""
    if cfg.get('nguon') != 'auto':
        return
    for sfx in suffixes:
        key = (os.path.abspath(song_path), sfx)
        with _LOI_DA_LAM_MOI_LOCK:
            if key in _LOI_DA_LAM_MOI:
                continue
            _LOI_DA_LAM_MOI.add(key)
        base = os.path.splitext(song_path)[0] + sfx
        cac_file = [base + e for e in ('.srt', '.lrc')]
        cac_file += [os.path.join(LYRICS_CACHE_DIR, _khoa_cache(song_path + sfx) + e) for e in ('.srt', '.lrc')]
        for f in cac_file:
            if not os.path.exists(f):
                continue
            try:
                tt, mt = trang_thai_file_loi(f)
                if tt == 'ban':
                    continue      # file do bạn tự đặt -> giữ nguyên
                if tt == 'sua':
                    print(f"✍️ [{nhan}] '{os.path.basename(f)}' đã được bạn sửa -> dùng đúng bản sửa, không nhận diện lại."); continue
                can = dict(x.split('=', 1) for x in _meta_loi(song_path, cfg, cfg.get('ngon_ngu', 'auto')).split())
                if not cfg.get('lam_lai') and mt['v'] >= 4 and not sfx and all(mt.get(k) == v for k, v in can.items()):
                    continue      # cùng bài, cùng bộ nhận diện, cùng lời chuẩn -> kết quả y hệt, khỏi chờ nghe lại
                if mt['v'] < 4: shutil.move(f, f + '.bak')      # file đời cũ không biết bạn có sửa hay chưa -> cất lại chứ không xoá
                else: os.remove(f)
                print(f"♻️ [{nhan}] Nhận diện lại lời '{os.path.basename(f)}'" + (" (bản cũ cất thành .bak)." if mt['v'] < 4 else "."))
            except Exception as e:
                print(f"⚠️ [{nhan}] Không xoá được file lời cũ '{os.path.basename(f)}': {str(e)[:100]}")

def _goi_whisper(song_path, cfg, ngon_ngu, nhan, on_pct, task, tt=None):
    _VAD_LAST.pop('sp', None)
    if task == 'transcribe' and not cfg.get('ep_gpu') and not _ai_co_gpu():
        try: co = _loi_san_theo_gio(song_path, cfg, nhan)
        except Exception as e: co = None; print(f"ℹ️ [{nhan}] Bỏ qua lời có sẵn: {str(e)[:120]}")
        if co: return co
        if cfg.get('cpu_nhanh', True) and cfg.get('model', 'large-v3') in ('large-v3', 'large-v2', 'large'):
            print(f"🐢 [{nhan}] AI không chạy bằng card được -> tự dùng model nhanh large-v3-turbo thay cho {cfg.get('model', 'large-v3')} (lần đầu phải tải khoảng 1,6 GB).")
            try: return _goi_whisper(song_path, dict(cfg, model='large-v3-turbo', cpu_nhanh=False), ngon_ngu, nhan, on_pct, task, tt)
            except Exception as e: print(f"ℹ️ [{nhan}] Không dùng được large-v3-turbo ({str(e)[:100]}) -> dùng {cfg.get('model', 'large-v3')}, sẽ lâu hơn nhiều.")
    ham = _nhan_dien_openai_whisper if cfg.get('engine') == 'openai' else _nhan_dien_whisper
    try: lines = ham(song_path, ngon_ngu, cfg.get('model', 'large-v3'), nhan, on_pct, task=task, ep_gpu=bool(cfg.get('ep_gpu')), tt=tt)
    except _DoiCachCPU: return _goi_whisper(song_path, cfg, ngon_ngu, nhan, on_pct, task, tt)      # lần này đã biết card không chạy được
    except RuntimeError as e:
        if not (re.search(r'out of memory|CUDA', str(e), re.I) and _GPU_AI['ok'] and not cfg.get('ep_gpu') and cfg.get('engine') != 'openai'): raise
        _GPU_AI['ok'] = False; _GPU_AI['ly_do'] = _ly_do_card(e)      # hết bộ nhớ card giữa bài -> làm lại bài này bằng CPU chứ không bỏ lời
        for k in [k for k in _WHISPER_MODELS if k.startswith('faster:')]: _WHISPER_MODELS.pop(k, None)
        print(f"🖥️ [{nhan}] Card lỗi giữa bài: {_GPU_AI['ly_do']}. Làm lại bài này bằng CPU.")
        return _goi_whisper(song_path, cfg, ngon_ngu, nhan, on_pct, task, tt)
    if task == 'transcribe':
        try:
            moi = _ap_loi_chuan(song_path, lines, nhan)
            if moi is lines and lines:
                moi = _tim_loi_that(song_path, lines, cfg, nhan)
                if not moi:
                    moi = lines; n = _bau_diep_khuc(lines)
                    if n: print(f"🗳️ [{nhan}] Đối chiếu các lần hát điệp khúc: sửa {n} chữ nghe chưa rõ.")
            lines = moi
            con = _cho_chua_co_loi(lines, _VAD_LAST.get('sp') or [])
            if con: print(f"🔎 [{nhan}] '{os.path.basename(song_path)}': còn {len(con)} chỗ nghe như có giọng mà chưa có lời: " + ', '.join(f"{int(a // 60)}:{int(a % 60):02d}-{int(b_ // 60)}:{int(b_ % 60):02d}" for a, b_ in con[:8]) + ". Nếu đúng là có hát, hãy bấm 'Dán lời chuẩn' cho bài này.")
        except Exception as e: print(f"⚠️ [{nhan}] Không ghép được lời chuẩn, dùng lời AI nghe: {str(e)[:150]}")
    return lines

def lay_loi_cho_bai(song_path, cfg, nhan, on_pct=None):
    """Ưu tiên file .lrc/.srt cạnh bài nhạc; không có thì (nếu bật) nhận diện bằng Whisper rồi lưu lại.
    DỊCH (cfg['dich_sang'] = mã ngôn ngữ đích, vd 'vi', 'ko', 'en'; cfg cũ task='translate' = dịch sang 'en'):
    - Mỗi ngôn ngữ đích dùng / lưu MỘT file riêng: bai1.vi.srt, bai1.en.srt... KHÔNG đè lời gốc bai1.srt.
    - Đích 'en': Whisper dịch trực tiếp (task='translate', mốc từng chữ xịn nhất).
    - Đích khác: nhận diện lời gốc trước (ngôn ngữ nguồn TỰ NHẬN DIỆN khi để 'auto'; cũng dịch được từ
      file lời gốc .srt có sẵn cạnh bài) rồi dịch từng dòng bằng _dich_cac_dong."""
    ngon_ngu = cfg.get('ngon_ngu', 'auto')
    dich_sang = (cfg.get('dich_sang') or '').strip()
    if not dich_sang and cfg.get('task') == 'translate':
        dich_sang = 'en'      # tương thích cfg cũ
    if dich_sang and dich_sang not in NGON_NGU_DICH:
        print(f"⚠️ [{nhan}] Mã ngôn ngữ dịch '{dich_sang}' lạ -> coi như không dịch.")
        dich_sang = ''
    ep_gpu = bool(cfg.get('ep_gpu'))
    suffix = ('.' + re.sub(r'[^a-z0-9-]', '', dich_sang.lower())) if dich_sang else ''
    # dịch sang ngôn ngữ khác tiếng Anh dùng cả lời gốc lẫn lời dịch -> xoá cả hai; còn lại chỉ xoá file đang dùng
    _xoa_loi_cu_cua_app(song_path, ['', suffix] if (dich_sang and dich_sang != 'en') else [suffix], cfg, nhan)
    p = tim_file_loi(song_path, suffix)
    if p and not dich_sang and _loi_can_lam_lai(p, cfg, ngon_ngu):
        try:
            shutil.copy2(p, p + ".bak")
            os.remove(p)
            print(f"♻️ [{nhan}] File lời do bản app cũ tạo (có thể thiếu câu hát) -> nhận diện lại (bản cũ lưu thành {os.path.basename(p)}.bak)")
        except Exception:
            pass
        p = tim_file_loi(song_path, suffix)
    if p:
        print(f"🎤 [{nhan}] Dùng file lời{' DỊCH ' + NGON_NGU_DICH.get(dich_sang, '') if suffix else ''}: {os.path.basename(p)}")
        return _doc_loi_va_siet(song_path, p, suffix, nhan)

    # --- Đích dịch KHÁC tiếng Anh: cần lời GỐC trước (file có sẵn hoặc Whisper nhận diện, nguồn tự nhận diện) ---
    if dich_sang and dich_sang != 'en':
        base, nguon_lang = None, (ngon_ngu if ngon_ngu != 'auto' else '')
        p0 = tim_file_loi(song_path, '')
        if p0:
            print(f"🎤 [{nhan}] Dịch từ file lời gốc có sẵn: {os.path.basename(p0)}")
            base = doc_file_loi(p0)
        elif cfg.get('nguon') != 'auto':
            return None
        else:
            with _WHISPER_LOCK:
                p = tim_file_loi(song_path, suffix)
                if p:
                    return doc_file_loi(p)
                tt = {}
                print(f"🎤 [{nhan}] Đang nhận diện lời gốc để dịch sang {NGON_NGU_DICH.get(dich_sang, dich_sang)}: {os.path.basename(song_path)} "
                      f"(model {cfg.get('model', 'large-v3')}{' + ÉP GPU' if ep_gpu else ''}, ngôn ngữ nguồn: {ngon_ngu}, có thể mất vài phút)...")
                base = _goi_whisper(song_path, cfg, ngon_ngu, nhan, on_pct, 'transcribe', tt)
                nguon_lang = tt.get('lang') or nguon_lang
                if base:
                    luu_file_loi(song_path, base, f"lang={nguon_lang} model={cfg.get('model', 'large-v3')}")   # lưu luôn lời gốc, lần sau khỏi nhận diện lại
        if not base:
            print(f"ℹ️ [{nhan}] Không có lời gốc để dịch cho '{os.path.basename(song_path)}' (nhạc không lời?) -> không có lời.")
            luu_file_loi(song_path, [], f"lang={nguon_lang} task=dich-{dich_sang}", suffix=suffix)
            return base
        lines = _dich_cac_dong(base, dich_sang, nguon_lang, nhan)
        saved = luu_file_loi(song_path, lines or [], f"lang={nguon_lang} dich_sang={dich_sang}", suffix=suffix)
        print(f"💾 [{nhan}] Đã lưu lời DỊCH ({NGON_NGU_DICH.get(dich_sang, dich_sang)}) -> {saved} (mở sửa rồi lưu, lần sau app dùng luôn bản đã sửa)")
        return lines

    # --- Không dịch, hoặc dịch sang tiếng Anh bằng chính Whisper ---
    if cfg.get('nguon') != 'auto':
        return None
    task = 'translate' if dich_sang == 'en' else 'transcribe'
    with _WHISPER_LOCK:
        p = tim_file_loi(song_path, suffix)   # luồng khác có thể vừa nhận diện / dịch xong bài này
        if p:
            return doc_file_loi(p)
        print(f"🎤 [{nhan}] Đang {'DỊCH lời sang tiếng Anh' if task == 'translate' else 'nhận diện lời'}: {os.path.basename(song_path)} "
              f"(model {cfg.get('model', 'large-v3')}{' + ÉP GPU' if ep_gpu else ''}, có thể mất vài phút)...")
        lines = _goi_whisper(song_path, cfg, ngon_ngu, nhan, on_pct, task)
        if not lines:
            print(f"ℹ️ [{nhan}] Không nghe thấy giọng hát trong '{os.path.basename(song_path)}' (nhạc không lời?) -> không có lời. Xoá file {suffix + '.srt' if suffix else '.srt'} cạnh bài để làm lại.")
        saved = luu_file_loi(song_path, lines or [], _meta_loi(song_path, cfg, ngon_ngu, task, True), suffix=suffix)
        print(f"💾 [{nhan}] Đã lưu lời{' DỊCH' if suffix else ''} -> {saved} (file .srt: mở sửa chữ sai rồi lưu, lần sau app dùng luôn bản đã sửa)")
        return lines

# =========================================================================
# LỜI BÀI HÁT: GIỮ ĐÚNG MỐC TỪNG CHỮ + GHÉP LỜI CHUẨN + BỐ CỤC NHIỀU DÒNG
# =========================================================================
# 4 font có đủ dấu tiếng Việt gắn sẵn (giấy phép mở SIL OFL, đổi tên từ Montserrat / Lora / Anton) -> máy nào cũng ra chữ giống nhau
_FONT_NHUNG = {
    'RSPModernBold': 'c-q9h34BvU_cuN>X&bsXP1CeZnlwqXbkEW>-S;+Kpp=$UC~GNDc3Fx**%1(A6I2ip+;G7S6+u)4Ma2abANLja<?(S}9#LuXo|$`dbJG^|_xpd|_phJf-hO90bLPyMGiPRQ5Jm_^q18x&Cb_F?YTf&W&PM3yy$Injck}Spyqce45qjhpLMu<ZTiYs?@5dD*oVOaGpq0a0bL=CZO4UHx=}^j~t~s6adUpSND?-ulAS8|I?p!zz@E9oX06d3u&t5w1nXDhiA(Z?pLf0LeKDBd-Wz_F&5ce&Fyy*Z8IT5-9%1ed6Q>V}AS@PS0>&)=?^FU<G?8~}3KfmFm4x#w3q5QBpolE9Pu0;<)d>y1uncF#MYFW($IYNhle)875%NF){Z$fsce;tiSw5_2CZCK~|c4Bn#Zzx;><skIIf6=}4`Bm*hH+$1OUj)AxQ~`g6AcDC6AfM!UZ!ki^?|akwGJ{{_^7;RhtYc}`p)ruF9R;(R{Qm{P-$CRSd^N-%aupd3SR?nu6ObL(h!fw8&~SM8>PBrtD^k#tC?(|{j)tH%{4C_VhQ<*MInG)pA&tl)iS_>c|2mL9?itkR4-$-Oh43MYWKTH?qfhc4(qAk{f{>9t3sG(G`&^*!LTL2%`QC%#p<MRv{g(WW;)AC_`e|Gmax>KPe>3btT6kJWg7+;kF0n&9HX<1dS3sJzfYY$gds;%ET^9>V$hY15Cwota_iMf9B_=4(jfSu%7p$Up7H}(+{Wi*>Pu%ML0>Ybo*ahK72<N#t7XKVP<GFMwlwo^OIli2}dw;;wyyr<4@R9}_gdd^o{^5K6IT`qW8}}r05Mj>&!TY(ymu8{&Ysq6kvnT{Th019gf?EUIG$0tgr-OR=cQa}h@Fw8XUnrSAh2TcofWQAQ2awh9i^T<94)LEr+xZ}Q0!6YXjh_Q?p9B7ng7<fFB~tv;Ac;feWEp6i!9uU-{aX~}dzZvQU(k@?{Y7~Hp9cL!!eD8~pv3+d@qjKl;{BRFB|}gN`x`>g%_!z#fqdfi2;m6G?8U<SqIb$u-}{}&aLLevH2;4E$yfeB9sz!c!zpMleU3${i-y(w^D)SOsqhF=1wkD_AHw@w&|7OE&;RRC;QgKyp;){N1<^pB0_<WT-}?)Dz5*c+_;3vP@HGEC=6xQXChqC|4BiVk9F^b#WPw1Rg}A``6NFFrunEFn5dOoZ@jeF61U}6L9)mdVYh)?BmwRsw2y?uTklUe-+fgC89qQ%Yxo{6ErcYnJWVZJ=JRe1Ke|w*2&u>^<0sQ?oluz-maW{&=9p3kY6sSZTd~K1`z&JVP|63d+=Lf-W0ABsy3cLT8`SyX#nc>-Awz;4pN0ACY4*cMPhI@KH5@A^ovLVFcw^1}PpxA#LPC|al<C7q7&!GtR3<%yog!iYoCwUkZ{eKG2UL^dJydXEeAUO^;&?N$y1!KV%MEM4UyZilpx%W@@%tX3N1x{9(oW4fh0=}FD{@j9;_yH70wxeVWHW{R=#aUp>fgMEWWH!EOzut%R_&O9q+M%wo-V0#6s>nn%glvNOa0yaUnSl2gd_Ssz5D6g)LI^tHO$$mwHGGH)h&O;OOoIyKMTOM-QzhwuC(yv?X!HI-+E50r0$XVnglAD0%-u44llOfH|3VLg4gDOHu?|@=tW2nNPoFSWi}8G~2k!@bKgh{?XxDlaL3BX3PN+*w#zPy&qc~UvX(7bnS5O-I8KvP}-Uovsplv@w{L?6$D3M$uh4~)>@JvN{#rQ?_^l=o==5VT$4?_3}=BG~38C+-<y^BK@drn3<l)sWSC>~m}5JESEWe`U5?=SGr1_%=%ya?fC2=gJVfR<+RX?=mN=kDUeL<n8|LU+GF)6q3sBA=Irv;4a53n*U(&tjgA5Bc<Z2$LanKqwdG>*k+b{b(BfziZooGWxeuT%Wkz9e>m2>-)9&EZ@!-_`HpLyXYGD7@u|--~Mi%Mll_}I^Ke?nWvwIHGIA;+&j*Mb>l(^4G><0&<)`(2n%oqN+qLlCY3vW1u20L2mfOB3<~)Zp0z+#FpR1kRDf2Zd+`-`3%(ZLg73fw@uT=Rl0po`L0qJi43`8+A|-N(LZXtSNDP|2n*EwTQsPn)Q<78kDW;Tryk55Yw4y>-w%(67;B9ypJ^<z1i=V{jiJq9CoI+9|L6Q(jv``L$a&AtMrzE7P{pG;y7x16wVgI}LfbbfNWGDg+0s7IWQy`rD^jQdZeY*csH?*>r$<#NPkbB87@(he}L_Q$@l}wU6AOSyt<VDGAlJ6z|6|LNXBf;5$HIozMS@IcqiTotN<SX(yd6T?F&XC{8Q{-RdN%Ar|MV=;qkw3_v<T>&s)M`NK$bqWRROrVZkhvY`TC^8r=st8Dr2iWj1;1knj>cA;hf8od9!B0JuaNhMm%Jfaj@$5JyaIT)6F-O#;}iIK{2u-Ye}#X;e-J6jhQ4r;ax#pJCW}cgSxeTFo#buu9eIcJk(1;!`GNdGek8w=@5#R<%g8t6Ch`&SkpD<ll5Yv<Sn`Bqg#?kW$qSNI<Z*H{`ItNkym^c~588sDFr)>Js-PFM&`4B`>d^?a5v@XN(K=L#9z(C76X+EB7`*_i>~mOyV{jZ+;tKR{(uil`QFsDgh^OLtxCgJsx8ZB>_4sD|8h#PKjL+g7B$z145E4!-B$k{9X_!XFka1)p*+A?tJ0#*cNP^o@5}pg%c_nD(wV-LQK$)PW^YE20(_Dqx@g1P;uSG4OF+1=<(3sbu+4vDO6CXiy@uO%CK8BX!r_myqrMH76uo=IJR^u~h3w{f2z%QVc_+7LUe~5PDPx0qyAO0HMg1<vI;s2mp@%QLX(DR4zpXed%K@Z>y_%HN02|@3Gc0Wl%(OX1|J||h|JCcWfAo=Kf;zH+11?nTU=mM!hf08O3LYi?f8IFTU6V4(%*h1#vSkeKbbRjm8xj3CH!1-i3t|V9DD%?b_!6V2nJe*uhhT>(&1hd3)&<Hk|drCn=mf>w^9O^`4VN`#CF2gpo6>UR%@E7<S{BQ759VHU<6nd2;qOXY!H{b{|3P<4-G971N2X>P!cqG{aBVY=CfZR%MBe#$P$cZYz^K>J+9sh*xM~@H!EB^6l4SoqdNy4z4jKyj)1t*Y6IEhTgD$<4T1Dk3ZQs5adPhAdr<v5y!kD^`p6ZAewMIR6&>cWTc2PhZ(2iwsM{4hE~FwBSZ!9G}oJ|bqA!>51^JsUOSo6snHJGuhq#H;Wd=y@VTZ<7@CBPl??k`f$GCSWtU40(tf4<RjRA$|fa2Ak_q^aNNDa<J0eup)So$kAsc1Dzpp=p~}S^<*2;fZuFA+K)rgJp35g<udF<6Y$;W8hj4@hvcIFk}}*#u9k#K!X+`1c+fmB_ezLFD~XdtNo0}~uvHeIRJ;Uigr&%gd%>1m18alLs0eQX`(`V0;f*LCZ$e}6U1&7E6E)%+&?I~>s>8d{H2e^n54PtruqBq`)2J6egO=b^=yLodx*ETO*5g;vb@*d+J^l>cfWJhy;UCZe{3E&p|BP<N-=c%~zvyoKJGuv-M~AT&Jq*hF7zsiT;y&~VNkgBKbo3tBs_zm#`jX_JuZR`>L<-T*uul4g6r<lrDe{s!j7UBDgH)owNHxZ!0f&*1IGnWMNYaj_WCTtmoj8YFjum7)&L)d+8kvuC$x>`5OK>q+ja_6JE+8v#Az6uw$SPb$*5Oie1+FHWa5K3Mw~*bqm0XXXBduf&*^V#6zc4#TiD#j3JP~ZLPO!ly!<wcG?4wCw3ywx1xC2S?STqEWL&10qYQ?vrHhch0#P^^Eyax@#H=-uI4-E&KYAE=iHsRONmH1!iWfG6hk_7ZLi9pYiD0G@cqvuErdWJ-ze~~2gI#HuHNHThpXwYj!g_FrttR>x8M`mCHnT1oyY-}WRu%67swPZ7{Ay?r#vK0>{JD6IJgBh;~xxqi%jTWOT(Qb4bI)qNby!{dS0eNva=ruEpqB1-jkHy`f*H+=pcsFRZL-=)kj)W2g(UFm45}8eokf&fy(@93c%raZDSh7K~Q?g(3WsokYCTK)ZXV9FWB|+<gwg>GEx-;mLpzngt2dje3!LH!S;IYBo!3%>|1z#1sC;0Z@Bf(Dv|10>D;GaTpNMuN2h%v+#QW8=h(iYMgGCyQZ$kvcILcWvgq*c-;X@~R%>8;ZHr5{Ou9fF1!hKwIFW5}W*Yldtca{Z74Lw*d^g=U4$2|XP8a_D!Ve}n~xm4-EhjS8C_HaDy{?B=k0!;XbL6ZUG@2Vq}_oevKRj|o?YTf%e0%flPPXNIo`-xPjb_(S0*!at1&iin9&N0=iV5o05|BQB3v8?i0oK*XVl$0JThycTgT;`<0sWLTskGB>h3a%kk}$Q_XfBacKr75Q@HyOEzq{up^7YDiRGRBcpCR8Q2ZsC%Nmh|Y}8kFJhxjvgI7CAueiUG%ll2cjR2elq%{=nta5jy@j~6cZDpj+q<N8?zy1XUzVXgE2>9o{D)n=EIopWNulj>`K{A*)6hrWyfVN$v%jUiFL(R#SV|%68n&x$VbZ8$hXS($PdULkRO*nFMmh=x%|ht)VQf}^W)aUZH?O(cURoQaVO)>#JwH&mBOZ|RCFk&DdsCyC^jl?Rot(5OmR-}O?*UrdVF5|*!b@Fh4HK6H^=Xezb*c7{K@#U@gK$i5dW7_s+23W${b~xa=3D$a;~yhxk0&8d8_i1gro#hf-RvUVOYZCgqsrXNq9Tq(}eSh%0xqAPGV7_JFzu!V&a;_t%-XQ4=0{XJd^l#;%A9JB>t78OUg<rNSd0oA!$d_-APB2P9?pP^j^}JNk6M%Rn4lgs%ff4s&%SsRJW=gR2^46r+Q2Eh3Z$eL>;S6R$J6Ab)~vVJzhOsy->YUy-9tY`eyY#>Z9sY>X(yU$yLe2leZ-APQESqQ1UMtmu8w~zGk`RO3ihen>F`nzSo+xleKfTOSS8@JG3`y@6tZ3J)aT;c3o@Awv;_72T~5DJeKl&%IhhgrhK2$r;E_3bm=;$u3XosYu8QI&CxB<U7_2lyG8exzD(bsAElq5-=jaEe@EYE2sMl}Of<|iEHbP%Y&PsNJZpG0Ri8RF^{UjPsi#t3G0Kd|#x$eTSYaGy9AlhnoNruV++@7Yc#H8q;}gc0jqe)2F#crhGewvZOcqnIsm|18y3Dl9bg$_}(_5xbP2ZXRFe}Y&bE|oxd6xM`^C9zN=F{fa%;(JCnE$kdS&}VjmR!qRORr^vWvAt+<tfX{mUk?lTYj+onHG{JOVg#*rnRJvPrEwpRNBjF@1%W}_I+AkdPKS^Jw3f3y*hn(`h@fu=}XerrEgEaA^ofLpVK`Vp&4-*YcjTE?9R9~<H3w4Gh;K8GcB2UnH8DMnG-YTW<H#il+~U!IcrYV@vJ|yUD>O$Z^*tq`+@A^+0SLamVGY!yX^Bhi8+NiOLDHr*_pF1=iZ!0a!%#Eobyi3=Q+Pv3$5d<E3J20AF@7SeZl&M^&{&y*8kelZLPK?wkvGgY<p}6Y!BETx1F}VY5T<Xqs?oNvM1S%cB{SE-e@0dpJ`ue-)O(azTbY(e$4)i{jB{x`@ikKIfgjm99l=IqroxCG1)QK(d*dY*y(uCaoq8o<44C|xgoi-Ty?G`*OA+uyC8Q(?#A3>xliYQko#5c&$)fhA<j5winGkw=p5yo>|Een={)BAJdfms<;CY|@`mSa%X=d4OIL!+;%alPbKT;4Ek7yWmcKUth5U~Th7{x#j3}5`Ft1=u!Onuc1qTZ5WB)&0@JYdU1%DKV7Mcrd3Rf3CUih!V?~0T~1x0m5?L~8nt|;1Gw72NaqQgZm7kyQnT-;LJRoqj&x_C?R-Nnxrzft^g@sA~_B%&m#L|?ME<j2y8(uJjOmSvYsDw|WbrtFdO@bcF3{pBx||5OoFA*)EMXseiBv8-Zy#lecR6(3dnQt?-1TjjFKD=V+5ys7e@%2SoERDMwTb>(kWxGJ(rSCw5=Ue!`Hp=xQ>?N#qod8@;#mDPsooa*B0y6TbDld9KNZ>zqw`u^(YtG}orHDNWTnw*;anvpe2YxdRLQFFNFshU@7KB)P+=GR(O8&R83n_6qFEvT)nZLOVDJE!*Y+AC_e)b6Rhwf0c$@!Dr=U#We+_Uqc;+{7L3PH^ko+3q5Dox9CF!QJiN=HBbR%YDRs!hOd5j{6Ju_wGOIBy|yWadpXcrn;QE;<|>qF?I9mw$~l0d#Ucdy07Z~s1L6<)eo&7Q{P*EbNxg0&(xo5kTk?Jq&4I<ls42hG&PKBn9#7kVQa&|h7Z`v&;tJ$z~>-AQdm^WbTXq(rnBI`JZ*Ta=XP?uueug24&wb8R!Aw3PKv@|feMqOLE?~@T{>kHc0P^sUirD{XPpC&a?l)PY~Sr0ckc9hxm=R1Attu&luE+Uc(hBvcMG^2@SA;jP!x}wC703k5I-A@$95X;jTGfGga2gwg$MpY{#m~KEM7MtegVX5g!s$>@$(?Qc98bS0@~xpV??-3@|IBE9AA5IIr>v*&(;C$i3uooVE$RY{4D;L0r3m41pO$q$2cIKwx?_mx^)5d?htSy#)DKsc{2dN7UJhadBcQ!$Ao-RUq0GSa$JmGcwmt7W<vTs1IqK$7aBm{SpnCgVQ7nh?-FoBK>8j5R|#~*N%BQ>WrEd-g!CT^cpRh`<T)r;z!g5+^F=`WApM11NCM?Q2CELjMoo0!xCw^$DD1i$=O6B?z97rOUD=+;@#yKEyVww#-go`AD_6cJsk?AYpyztN{1C~=@v!|*(I7f@LtyP5OFe#2zQW+bE|*RrmFW~Pk`>sgQ$*pF&)&7zb1V+yDb>X2xe3qptOKj~_@3sztuRnG!kg#vJvi~&Yq`3D42<U~+?d7ld^`laN5EAS2Mq$A7Vsn-2j78#X%Kt7A}%Dv;IhZl7lYYh&vWLQ3<js~r4~=SYGXmSJFa1F$u(P#-r;aM9S`ra!+$`?)Rw#vIo7PUlCe{_8&XpZoAi3U4!lCF7A9E+UV=tYs!**rlGZN9VFXD~Byj9FP!$E#!nu!Dlc|(AfIIq-ka(s1A5dAJqK?R$+L)e|s2LI&dkLCxQ+iitvvpsB#hU1ud5IQy-2s%UfYP%-X&AKZXU4xolp*4v*`*<rG^5j@1j41t0VIy$iIM|RJGXjVdyS_~85iH_r)?8QO$N!r*+9><19QX1geRsO&FRZ^KosKqWUTiTtY#1yQ7w!!wPcKE7T4bQmv7y<jU3<ZnQSnorf!@zYvybyK@a=0uaXxL6j!6qCeB=7v^`!aHJJ?hC}@EO{>*bJLqhOvty{Yb3%j?rcJ6Vk)Q_-d)H#xq9d#M@5&D&mJyFid>zkX`Pj*(9FR-Mmoef!84Ni5sWkFdDaF5j@*&1X54;wd=EMWcLAD0Pu9HlCR!$Tw)3y=>LQky7xiLzn>@M8ilr8r2w5q7AD!Q2voz;9S#cIM{g(RPP~DDWj2L0-EpcjQ!?MQ%>?yxzKHdO^YTtu2%%x)yteJ6EmFb!XUHbifl*i)WO#T5#N&At6bLeN7i<5uMBR-p7DW0y1Sp;4X7u*Colg8*iNDS-SO-ol;8`Q2r&VW#eCx01_0&%MdrBxFJPFiH-Qio(H<R9_U%WqIitmKBjmDIX>#f*|YYI+Mm^4Trw&PaU(qVMRFXt?4Vr6!z8&#z*(<Q+|1#$rzKN44M6K>`pUseKm~_;ey4Qtc!(suik0Tg5}~w@t1i3(+N}>tN#k%CO+DoyB$RzjNG<i14fC0}6e*PA(>lL0t&>Q-{DWwn0lew2XZmxhzj_(SH?KQ@78THP7FzTz*Dpf*r`$qi1ZD~H08kh~d#h7#0-<#{oUo{q868fbQxO-BbFbXJam_29Wu(q?-CcJ%9FF-jx)v<o(O13wdW&A4$@j@{e_xTEZ~_Yn`0u{H;&9ei7B;UA!exF2S>m%T7m6mX+JMQ5pQ8AB$P(7)RlGLH^2q|=y9Hbh_|1c)m-*6zK3Kx&sp7N*&(SzhDJF_uqO2Hy-4e`fwJP4$%HnOk7;39g$rIJZ@=?iSGnl_TY6E8RHlV*vdj~0Zmakk!&o2Yw7ogXv4amha8!#|_9_*W!4bmQ6055k4I0?Xy3Aj|?Wn@76SUUzOKQy46vjVO~$<&79@m&IL2uR-};3_fBY<jMJ^L>0rDY)hm@w33cTf_JE)grnx@jQ0YQwv&uKg?@3I<J}NK*@6`*$b~wvk4v7Fktu*PT%;MZrNowj&Mz>3N9a$<r=rJ)V<k}mss1Bs(0zqvLARtpRKGLT7J2$*m+%4-sG~prVNv_CCkxZRVJ&iiHeVmN=Zu6?vQB|hP345o!V62I<3PuMmp(ug&=`II{IFLA#yWGJqq??%^rN!9?$q|5%#_X^p^qsT9^y;CbKJ^QfHQ!pc%gD0BDxSN0D{*aVZ7L^jK9E4#p+3YjQhM3gR<jV|0ojY^rRJN={xci`JNN=!ofd_8yU}_WWMn;Yy<WinTE7Y-6(yvvKLXV-}6!eR#txPwy%JNM=(??O@~idSM)n<j0{YK%z#1L=|urha?(WmdRTjP>asR=CxAzBbVzJshM^YHKC#i-qUi`6c;J-3@cY=m#3$fXC)*%YSXpuiiAbF$%{(cw$I4VpRy^+*|n)Pb#YEcwJj;hR+V8)cRSRvM%8kID}_yg8#<koE*WqZG%-x%w<F<iD&h2Rrd=XI!Z-<92z{m%NsvQoX5=aroU-*v%(%-oSCuUvn>XfV679Jn_T|x~h1L0abFwO&yP~RQmK0BL=ABu-$9-mXYD%g}qrO&`>eHOFpoU<2nwis_W?paJ5{0XP$$cOGxMvT~;aP0dPUS~u8nt1(r@eNvlFe9fy4&rFhiQow1GAKgc3)w(Dm$5^dTuT6UW#LJ)x#UZgEVS#WKZ9xbrZ4(KE7uUvpjx=T})~N8vo7;beUxie4uq37#-8Mw{_j<See@D$ZE(<PR^~*%p93<S@Hh&4jmGV!OGGFX0zH^pPkv@Oingz&d45<gohyBDtnLVmFfH(utc!d-ecN(IzI<2VS2lNdRahvKOW=5J-^d7@i^EIv;DOm6H-fQYLI;@lWm|=C<pBSga=}CQStW-xhA)5ip?BnO8Ohld@;dqFLr<yfL(2}0(u6{SS$pBf|$_}I6Q(Bicd9GmsM*l)@e$d^4;pGYpP4;jdf~mPMh|ATUEARV^(R>6tM<%i@nyMF6=0=R$0xa9Nj*FBRv8~R3eTf@-mV3cO0QoEB$-P7>XASzoc+{+}nF)5(YJdz308#$YtaO*y}-U=28i5xKwI(fr<!V0cVj(&3W`CiVPXIx2G&ICuMi!7JW{VOs`V4P020FSg@*W^gLJT^zzVQi>t>R_+r6rVTq}^hIsXmA%?vvLlhc?EGarxuiTlCq0ViwI$QIj&2hTXW$w$GvZ#*aS6LEXf6E-;X>-UV&}x!&x^LR)DA*pR%YF!0cHjWLDKG?-Yq^joIxv@!=1f1`*9|$-`d+0@3_f?*{{3I~_A>36!>>1c_;JvE;ay=Ry;Z<vunPufEs+)GL5{{G*i+SW^#uzv2U`@n98$(FvxxWyl5%5{B2!{jN<~7tsw>Kt*1p5no^K;U8$*V~L_|c+Ee^J-t@+;yEgXcB7)ptN?+|bjfFBcZsSg)?00Isc6kFTEzBp|W=thUE_B5>=v{epB>@L7#U?-4jW?u^-4Tu7U2d-<oI=9X?!&>J)-MZUz?dhmY<JDT-@K$`KXWi`UhT(R+(6g0q1K!Nqu!7S<-WAMSLeDzQVOog8<$zNU<(q)75T%##>HFg`JiZI?(IQ;O<39pEnem9j36Gx#d~T42$H7BKacT{DSKvyX-U!A+E}xXkM|ntjCB~VD?m3p;Uw<f{9@Y^!j#+OUuJz7k9yqSuy9C_8r-%6o*E21_;Y);i<8Yc#Z-`{No!VaI-e2$m<`Y3RHad0Et`X)+MgHWX(*{+fCdR05h)f^Xh|hb}sfN%YJEEiMtVrvc>-T9xcY>&nKJEDrp320}Ovi`!2T0Y$Yz~g1)j$zlqn!7e@NBlW@!=b&)#3ft`!oKINsZs0a>@)&I#+%)Y(?5^b+K;r&-mz7QBM2nRO2+9wZ~Jt=}Nj1qd6H5ckq4tC7XKzC&fNF98e}5UjgMli2D_doxQz?(=HOiTLG{FT}=0`rBsY{5*PkG9A~}fd1J2UyJv9h=WB5N-gCIh^Y}u~1;z{ARh~BAN|!JiujOac7GYH*#$`SnR@a2}+qK;6*n;?Vu^*))v4yRRX(?gkJopHhow3*~=jT3w%<m)rDw@-2Y>Us1@B0r==}jMEWtmB3T&@_R?0ZEZmtXUW>rp{HXL)Z{2jc|mcd&#`!%3UteV^>(sQWo+GV9sBG#A=I7Wr1Kq=U6_uYU}K9KlfxGSzQgIe3e91eDpg4{u@RQehIxAphpefHQ8Zcy9xxM<_W4rE+UNur2&Ja4*$ghLD=Pir0EC@cK<$iWEwrWAk&0voW=oUpc0-m7_`+TTV%@B$aQk8NW{^v;5uoJ;Zws0?JiEe(E{+nzJe?&Q|GD@A`t{t)vII5zTmk4cH;4zHA7x+S{;x6i&L093|S<N55+#$33a|1L&?hJ^S%w&lp~gdKi!I;^pfBLB4vJKDvu<+XI4!rH9cV;7q5NLm&166<}vpz(4_YV1R+cJp?Twyue#f?@4viqEVw4ClsY@7`<%k>1t;|-RaWY)ch1GQ3rH2LtBQ1G!EOj1>fuGs3@zf!#C1ra)}j=r-(eH;e5NHY-l@e^V(sjZu6`h2CdD;uR&{H^JH^U7A$8{b{{8Ya7!t0w!4q#fOuB(<1%4ZOXFv?`*_)zcHu={cKkTVPB#je8}GZw+<2dVZXBf6P-X>SwjTHbthQufHQ-Q~*^*HqGstqO;iO=TgTic>?VmJgd)t?9K3!8-)Koh4@}pOVhG>$=(T7rpHt)aIGac_7S~s-Cv(h~=n{e_N)WYQPK29Ea?@%{+NRUS{ttz0Ej_PJ_DWi$b);<ypBD#o%)_?j*LrU+c6`N0yk*ro&IdXLL-66F1dVy;ryV?55>tuZ^rDu0(?@FO(m4OyP6ro+64ITYj!F2tYxNN04`&4@U1lsN2&^|wtlDtkPcjS^Q`nC?8S&_`GhhQ)1MI=XNvE|FHM$L4Y%2uhI35@R?xot*a;f!q~+qO<GDw@8v%~C^sur(I`8I{+yZuszZU3u)eesbOc>VwU$cdDuFOMS6)7D)E~mz-ncGdaL#!CSay&V=Lq6!9(^>vV7nQ1$}z>WW$W+uQfgnoa+m-PqRFXsa`s>TF#*nx3vMDz18_X-8P$?1sA8MMbmg8fF(>U1+!EC+6t%)}#+}r?`8U+H!MkOMBf@a=BH3B$LV4abDV&`Bqzi?-p=5;5QGFUdE?~HMGP6tFRDq2SS6SixHJOoO#KP^IooHy!UMa^OEU7pZN1pUAc_+vWe*$n17a#pT_?(AbtVXF)tg7XI{3z_<3+Luxt>zbpiG65O5;K+0N*3ey4RAztg&m?u_#JjtTjs7s)ph@I3+fBB^AG^D%wUpT5ul`pyct7R`e5=e&eV#=*JO!hp3Mw^E?vhi)Fxk#tF+pSiQ$)uGp?MGTn}BcC@Rv)TA@W`%L^F|fXg%6_C)E7OFV6}c%RMur6^Yevl~5rzaE3ceu`(56@W$sm=5aRNS&2d`d)2e0~hAmG>YIOvpRgGp#qKq<Qf+z^2G2)HVsCv`$k&i6?)oOZ6cMEoo`M_I#qD30l%3{=Ln0aXSrHc^Vz5iEUahxlx3N&jwoy0*zs=M0NU2oo!*nnm@t;v}_7rj1C5EiCNUSKn6T8cOW3`IzKQUe6R3eYS6&m=J9+#>o>yLt4Tj@!I}MjN6~%dGWrV7cc{agQa|o+heTYwWz_TrF{g`HGCd+wQgnmX|SDTU!iZYWx6Rz?o3;YeuaGxdC})Os3{BF$||qs`tC8PpYS{lkxWbUqrM(BQFMStyI#m6k^;64<9cVF(0j|+I*f~V42Yi*5U&~#&&DzJu7Hc6iS64aQ?7Ih{zacFnt7!~epq~v+gQ3|e^H0s-chvQ4qiRpB|B>0EVidKs-(C*Yrn`f%Xt`|fO;ZPLcs2x!6kDFo93=sTs~>@(4m_ry*7IE>C%#t($k~K@zO=j!+Xj`d44%RHqUCy8_UnaPcTk?!H>uq!3KJQX|pf*5n020NOV7K5A#l{=}daj{j@-8`fsTXpsoL&T7OD~c0U0#xDwVYPVufdS7k8R2A}Pw<?X(WE8p|v>ACyztk%4JWj)Qq7nRK=PxMtG<_T+;G&5^JkMaiE14{Uts!4|(Mj-w><KXJ7rp6KWvxydSe4%wzz31kO8Vmf`+bd76bLJY;V{Ow$<Fdgl2ff!Oxret_T>rpc0qYNp2bbAQt?YOgzM^6EB$sQ_>V}5J?KwH^i%sb@cD2f0o1R{4SHY8H7hFEML>U`=Iw?JI0DU6O%{@I2#pBHJb^A`fe?^}=Avq+JU*p2f8@g{919wzJ=S-mM9cG8pC>F+oJ-4&|{?GldAM#ZAC35qU;R{PzJ-@&rpYLd1_RcVw{Fax=N<k*YxXg!x{e6a6so!$;cjaKE=mJVPCg4&Z4tBY}6ozwlImMX<{Fb*<D!DaXKzX}_d<LOBcR+cN9&G0z@9zP8(_Wf$Y|r%~+yn2)x<NSTnLvFI7%4zQF8~?J5_{C3*z9252o-jm;xxg`+AJP*lf5EmSxK5*nOWP`R-0LKRd>z$+!Fib>@<6Ph8v)anoUs|`kfkcbfPRl9UH68s?RT*R;txpqf*J#u}YN;_N?k%CEcaK0Y(Aqf#3OlR58vlJjll5X3)SYrb%bQeUFks^2q}7nT33Fg?uXPVDWLZ#e6*M9jnkFrN#J41E~?GP8X#<CZv`Mbw`R)Gn`2W!-e!_4)^8bR>yGv%eQAK^4!wdQLZ%k)=vDoK&g<L{VN3gMOLF$Eq5f?>~?FcAzJ_MX!A%%OWWy@w=T?_I6CFgp)tnz>dWiudZQvDc85loO-6HYa0`xHnW!2+%5w!?JN268Xia?2n=^ufoL%nPE+>_YAdtYtY>fr72d*ucmEM1wEQBjn`}XyHLRVq_6yg3fR2Eq}&nbL_ON+xfUkgi5d5k4|kHs>s1woH2relEN&?B)dHTYosDD9D0=7R}>9ucQbk7cyLZsz6ui9LZ9dRFh#b7aAXp11IZnVw#b9JZ0^r{|bZgH)g=GN5L_nGYih(OY=O>3X(PrsO6wDVy5p&Y%o8nwP0G(x})iI+({MyYUa63t6O8n~-Kps!5;RIl{V6+jokU?+z$m1?8V*ZOCT)jAZ^(rmdMnBtDOgaN;gnHMjb7TuMfK-}hwUJ#hVFViU>hI}@)C8xldP_U+>(={4R1+uySif;a8G|FpZbwD#%yqwc;Duk)<!Xlm-fD?Q6^yc_6Zd0GEN^CNL0^LPFNHccukQ!!|%)JoZW!~LggS;>7bOKby5r!G&ShTTF9a;V|vL28!Kng_vS1U!qjQj9a%=$~E}P|gkkCt{phdkm+mwTZm7H<4L$<=%{ddLZA0mxX*4LO#Oh1G;g;CCZ&8luP4P0rA`_aUxsom4gI|>y<*i4-C@2(17-x6>u$lfocnfORDIKiO0=wvunSAZx!lixUa{#`bGKt@gh0~%`c({;?E9<52Wk*e(_*~Peg;XGAf{zy9C@2fcFTvDxi1mLM`+8UI1>x{Z~3x;@DV8@3+qCFW><yEqu3o7_6)$5eX5#!8D`IRiad>W!mt>*h0F9Dt5#cU>rCGmS3w=m~=9J6$P~?0uSguA=t+i3In%`$*uA7TvUCrDVIAN0Sj}dq<l`Ay>P~smX@tE3hilg@VK(tWP42-n2+k(GID&MrN>>rbhOnvy0_lF(6Vo5%KYjqw>>e@?#`;2uiYu|>0^OUalj8h?(2<!UJ%Lfya8jw6d<D`K{n`q3qA83!Oa_;)Yl9;7$<w)eCxtWOrG()0nXc7$pqNX!``pGHrS~@&iUH713E4_oUWGe?k%ugVM|1=k+4~=Gk26jpX*Y*`i$qlkzmCp%VU#GxwbIR_iw!{w`OZ>BhQ-a9BEBMN2KF>`o2>Y6yzl+5)$GPT!l^rQG42qP0b_H91SM^Tszw}!&ZKLwK5G~!nEhR)KU%5b9C#Oty7_!fEc`ic6~`%O{~VOFcmK8E<YsFcqfulqJqOW#!J)2HNA4<-M(|_5sbrDj>D}ekW&@(d^z~$@y9sxt-e*BzNc{p+Zvt#+&T`F!R}Si)w~y90$i1|K)v{qUp{;3WcLe4Pjo%|#Ak2ZT5yo(Fyk_j^z}hsvD|D#<?(03Q`rdVkH-YyI|Q5r;Ku}9>chQ}LF_D+A7^@^fBB&_J+#~dGwJ7CYr3fKRxX8pcd|3~1lzIay^oGheDp2PdpPg&lVgwLgIn><o}Vy|@l4<1X$EQf40y`QU^JHSx|yv>dHk4wb8Ave&sCBaeER`P%=m|0vfr~k&;9GurJp_Nc|H?c7L#z#dc3Ufx5b`!xU-mW>z>kI&d-S1td9P8OaQ(^z)1jpOu(f+9Q6DPjBf(Yc8L0yA4=16ZIDRd9zU2o6?7L);sT?PYYWJxL{gNLE&DLzG&Jee&z3xCn%qsE-z<wzdp1LJe2uHButy`Ij<Z4?T3BUl5%3-XSFyV3d9fSWiiF-+Nb0|~7M9jZ5YGEvrb~~PUt{YLSY7|;!0WfK+~a~3_KjC9X<ksel1laz9O|Kq98teS2lfoLD`@XL{YK?m4?*vE^2v)hZZXk%*5FlrpDgx#i+^T2!W_ld^AyAA%0}#)4v3u=p#AN{N*%RQ%wQGb8xuTjWUOaO0)Bcq{&(%Z<sM}%+h=4s7}tmKy=`OC-5-}-1dj>8j|sTcheL1gV!iFd9c+{sz#bIiD!{2d=x;%EU>hiB0@~5{E`HnJ7Phwu`8Dw6xdOP$FQeypI-O?Uf`Z?E2@dc*iDtNsk*;EMv${NcP5HVVo<kKKIgXhlS5M0}nsi!6L{fD7)WpZKY>Dw}G`gj0Jg<jl4$ZOGo4YiLi5hK6ZGHjeC0F<F(55!lC*hHUp>jVeS;C_x$z_p<%`=hcMiv_($^&aB?}ZD8{wD7%Auo;H+%I+k#BLN~clC>%2eA(fLaS`h7Q_hXCz5iZq&a*Gene9)(E@+oWdrig67v2|+>-JAVi%yps6%MM_I|On1qTPARVQk}Ujj-*d|WS-G$Yc(?9oW{h!Cq6@<{nSv|VN%m2&MGq^y~dlKy3hs0tO;UnQVg5sC!VAZo!m0afv692p^^CKJBB;V+{}NWJ#$!O%ESeYXmzf<rxD1hg{_+PP~G>f$4*-T_qd5{$ZGf>kLVV9tO+sALc3&zHjBmhvau6wD87_nD(6vjfh;hRt0G!*Kaz7>0&StE(t&IE>KM<s+A<hnZG36i#o>#>6ubt1>ipttMBaE6FexCr`2T)R)d3tr{<Hm=ro`SdQB=MU#-EwOQt6+SvduD8hLqCU<v5bW->fl^KrX<(ZQ$g<568^o%ThV{v6eGS^aQ6YaAeUNau@@fPrN0<NMs%oQcTnH%BDI?*s!m<H}?8eyW4Dito@WeVQ&jd#{}S{;*X8kV}<OFf+@!tjz5hgR!IVgH5}FYlbVytsPBsP+{#q2x=?hldZ3-=--_ODoW53ewVwG?XG%Gn3TCoTPShXauE)N4eefLkxEZ;M~r2kk<pH+$qqX{?A)L74*JKwZd}{-~IP3!KbE7p=SvL`S{Q2kkCnDd(9-fv$Lw9*X{20Or~_`=$TBNp8A`IoxuMNEn3_$VM$R%Z)<CBrH_tHngWw4U#rbGnF=)cljX~)Osjy7W{~OR01EuBK|xw^OUKsc=B*v$HmI+W=j(KNT5X<AmoL9Yy&<%2RZGiCcayu(WPnzt7itWqMt2kR0#`bfF77N@INQDHkIHy7j#46^86wn|)<n^ZmJ{PgnVfK_G?C7j6g^3P1Fvhk?`D{tJL)UBWV1>0b=kwlW~as);yo8-0NxpVu(a7MUnLDmRQ5eRI6F8h9s!DHayvwq<~Q|lU4rMHuW|Bl&u155eK|SYNB5+t9$UerOgq?UHTM%PrIVh6mf^I9rFC^n8)`f4)=9b)heqQ_(b0de$6+TzYgV+6T2WoRd}8PF;@x7=-ZuX5VQlD2;<d*}i5&W10~>wO@U5YArf(TNJPsbdI!@PQiBM{7)iIwBrT(}G&xY?^y~N`ySPyfhNWb^ZS>jTpPzpC^xdU(&;GhYZMDz;0N&n~E0d0<r^>pmj*LFIrlk_4bKsn?|z+ayTtz0^?wYQ>Z@wo9z3U_D<%$EG*<a~>{K(mo&6PXDkkZVoQS@LBNPak|i>@lAP4tj>(++sM~+#-iK8x_9ANHwtx=pPE-eO7`sX%3VoZuctSj0rSAVm2zVs(DFe{<NB$wuGRO8(LP+J<u_9<LK;y+;j-5^!QGFXyHtERac%mF@O3P?Xa}1hr2qiY`8i%!(ycYx4WOJ^XZLl&>I7#icNQU1E)JYX43ZI!#1`xuWKUM(~9fraI!<Mcc^ux8I}U|6!U`6`c)%Fta4YZ><EJ?OKr^4Xk12N%JPlvZZ_g~a{5Fu7%CqWl_`Asq?>6O4$TmuzO*KaUbLJT0sV&Ac3h4*3eGP4gV}Z}kZ6A`RH7A3qE#TH{<7$9fr7Iag)-L-D07xjCeXp`MRDu`^f<E@x!CRfV&{Qh_uwFH(1}|1mw*yK%0?H5N_jLQphb-GK}rr4l~E<2S`mr_)F7hboPerCX*Ub)na}fg2s(7p*jX?V4l&teeGFf1<Lxw`we=6AG|(gXe9drIj!Kc8cxllMRfK0-W3@@qDc~n8`nJ-Q))c1<4!(pqhslR%ZDx7An)4ZQGebAb41;N+i_yxah`$|GuuTXv#pjnET-<~)NFT-Xy<rLH{dkmc;Z>pUEWoMzkzXrVMEc0ZZi4Z9kGwXO`fcM7T*4^F_jw+vS2M!(C5&)OZ&lgCj@+gVp_MD)ihTH#WFt&}u2hYsP@_}=$wv2#>Xwyt;3fDT&J3EU48oVe*+_qj(h>_k$QHuxO>q0?1Fw29s$5Di!QI7kM>{sHb&h%t|LNJII6bMruE|Z&)>Nr#4egW8std-JbuD&%w0uwXM=Q*!n$(!6B-u_yij3PU!-vTa+#bq8*vRwG=L&_A`8rw`%`sFfb0Rd+8eOpG7rcoiOkNZfwLuzcNHq`lOv1~zZR2*W@L>rZ2@mqCu1^p>Gp~a7tpj<Eg|^rO_7P!5a#BCG`ERB!T-&tOUZbCC9abHNkKFNS-O~E{rFAuv9gfKfdZ$+F)a$8jaVFKUUZt%nFTZ|Im#5~2Yrm>k)ZDzN+||?3(UZShZP)4O=>hmx&HA2FMMwT&P8VCzAgFv$R5mCY<3}Y00-7p9^#UrjQa|f2U{s~T*9cPr?^5~i5z(tuuP9QCDT)M(Qtwt=mprkjsCr35f-&8s%+9W`rl#l>%9NPY)Zz9jUFMi-OJTM-&2Gr{(|1m&Q)NZWZg9faOHIsMX5vnd4D1i5QDOYMKB*qI&03Q(HMhPN`sB8|@m5bqQ%^-j&#>yL1^LsWQ(?vCOij&$b=w)Eeq~ZhMP>O-v|o1bey9mIO)HsIQ!}$TclwCt>5lbqKPn|VF)=$OB`1-3VZ9Eb0*Qh9nC)inepSFtt3fVWfjW^+-#bc{n!Gr2p4udjRL2`HE6+7`&d#gvayUB*q~+bk>wkRthDfc=6r+les<x?z#3jk1lu@b4TjNX#SwpjJ4Yp{5T-#FAzPOtD+@W_?f`t{&oz?ekZ2L|v!@hUPiA?S6>auA?Cvws?b~P+i_Gc9p!D86+B32eURry&SdR>lremAm`k}g^n9cXnYGBtCcyuuUNv^>vweD|Pbl4e+iu~lL!r4V}f1ix#U%f3DEJf&Q6Sioi8c`y<QGQrHkwJ7VNbVvukpw+Lbiw54&8kEuj_q7D-?h&Yq0qPzG{4<6h5^%!d@GW7Aza`*O9;a((aqFefdf(bvjH>{LTL|>VGmep@0{#MbO5Drc%ckD=zd+OSx4KGB5KZ5wkRHyV;+1TCzrf$(n8)t(`~<jLgkR3%aP$DTi||Dk!Fzao6X1;^T*u>o0bWA>6!3*S{vW_QB^!C1-o%>6;%CG2UfMoygs6RHzI}{elrP@L=%<fG^@Vcf(sOt?o>@CD@HekS?PPN)hcD&v3xF3hz48Ko^NK6S0ynP`2GkEXuyj7^hlxsC%$N3>*MescLUp`%A)BKupsz;IGyVbbaMmBb70-GRJ;=(r)$8PIf1mH&CA4=LE`i>S^4*9Mc27;FnnY`oE>U};=S+0ul`(oFiSGNc>vCUd6B)1G=lgOA8Vv7YwMe{=0NyD{Ww((u18Sl-uO!^3G1!hok*PKzhpYJ}JpN#Ad3mn0ygYyieBYEQcu8SKMxiSstB888U=%zEW7l^l%LOA-N;ftfW*2@x_`^?r>-79~;?+AY$MI7>d%Lgcb@F9j(yKc?`#DJ_53&*Wks!$r^CR&=rYAn~>j^r7V4eFQ8$lm&>)be>ugZ_o@fHWxzmGD_|9~<WUz9S)3tw(0hsZB1ugaHK3HfxOkwkZULlo}?(Soj^rFa@oSgJ>6X0~ebBGTj4SzM{KM3SC2%o-mTyJ|>;+KhNzAf{ObG@lj5{FkCJ|0P@bvoX&&@|D0TuwlHvvAN(UW+j0`rj?#`g4;@FGbN51gi58vAcqy|?%Yvz$>*OwBu$GjYI7{*>W-`DK6+$98eU@|Kk1rkVE^<%#U!;_y;7O<L9b^jernXsZPd3yuNY5e6p8K_jyVByKr5vUr%$1)D4-jkWuA$zxLaXK>9ilcS$H06<ySt9%GPVpkF=Enp3aX{TFN(U&CYOgmhOU5P3w(-Z~yw!`!vVfpjkR4J9*s9;p|?RPZRsb=vM>BCd_|dd)@HOUs2nFp=~86Jm2Bzv~7=0n})bOS$vY(k7TIdeuUa#q~TQ@RqXay&fa&p9+bQXHiDUzs1UoY11B`mbbTaMGrhe2GI?q8qM>D71t&61s?3BF8D@1xBGK&5C@g9m9$DEa%wS2*bg*`PFC5>XPCEL3<Gsya`uHh%k6CxW@gsxBy%Cf~5q|E%A;GdR^Ol8TFw5eIA;7ZG+%RBj<?1Ee4D|<R!{#FHww)xL{19X!=U$@UJ^BN_^o<5dEz9L-v{G7ll&<x2F8qtv0e&2GK(0^*Ybl3HbCEC;`^yk!;(j%T@~NGYSDCc@!QUc0#^2hqa`Q3V&f>XKBkDyFpYW56D<^zRI)&f$Sw;e*h6t8`pDv#zz_kJibj9a#^*UL-I-gC<^!K0yz)6c+e6vR&DZZ%$4;etwJ216yp4?SXOLV|jJT7Kr4;ypU@ZndD8MC>mY4aH7#ME(n4xHoEy|SfcRo(9XdktJ2bVVuU<U%_bDjyV;4T{DH=r7d6!%*<jXqo+i3Gd;F5aprXAuZ<}67p^xkaw1l7wV(lp@7&0=vl!#w2FF%0%GR@2M-QHt4`E{zXX){QMv=jmo!7m?Ivp34j>n+7xG94%`;Og3CKfRZRTU8T&oA6DpXWfm4IrsNRWw>@P)73K$!@*{1n39P`S9EY#Ec3W{62njtrd>6K5M!pmM~o7%>6l2V|z7<OBs9;9OXkB|bOB-k25=)TZ4qroSi!v?7s{Bpnjke3D0Ln|1x#%%u+11-6+(wK~MS0u)88%|ri}t(NP#dpZWrAw&I24)DqRV_vkz8`KHmvN-s`gnTP|k5SO~{{fHii}D1yI<bCKY$7a%YTF0t`6yA(BLOvtr1YGCszhlw3lcY<8)sl!9=d4kELhVWVzLy+^b3FULVS8Kz$q7aNvoeU&4zDFxpSqF2@!(+>1uW4Db(s1<|8Z-sUkR6s4uZbWnhV*lg4h;fh`m(PvS0S^$yfeaeS*&16utEpyLEySVR2i??P(<rE;hqjHmG;?rjuu%;UMIWve7Ec3;2P83D2D`^B=c&i14J%hu1)aC^vlu^X}ccEz9<Vw=WqY;4##VdBPm_?O*vwdLpA+E&y&lVP!BK3%;ctaMRJ{j8#*S@kW8O1G8go1Dqz`T6C4*eBKOyvAX(Ij-3Wo2UHv35ww7k=nnXNrDIQ$qurqj~m)I4IjR#ee|lDnpJJ0UdI2LxUtT?dgSnR!(lfce$XRL<<J`($-43kW1+g+viRaN(r(^$yJAda;voAXY*)S%c9YE)+m(m4ghHy6$p`Gpg9p&sS<mlhAHiXliFf5omQCthR$Q}U)Tou!kCKna9e&vJ8E)1Trll2XxPO_2Kx?MbmCfn5GUP+qJiwvSGC!5SF^=c{J;x<La{on40LcqP)D8~|JCRmBG9!y$(`1JhEt@c@x2S6QsFBO7uhSG*ICffK>pPFOgna87W{Z#KS2_Z9UtWTTvcKoyiLguXP;!^&gMm!sWU&<XBF+DFpH?noen#IeWWyw@qf;ZQb~`u}L#tPg8nvRPcv<J9WhJ}C6?z`P$qyeM*O$W8oK61A*PQbY_CPrYXFL^k@Tp&t0=v;@X>X}CUz`#LCF5O#I%-XfG|t-O;w*c77o$h8>=nE(z2t~0VfL^{d3a$R(d^GEDY=K>GWQ?8_1GIs3Z0x3o@P6!fSwkiGKPX(PHW&%x~5~_9Pxg{YWAnro%WS{7n5WTm7eD9^?)*@-bHNw&I0@qrk9=kI&TrP;8ZLZJ-m37X<M!=!)a=}#KPK+Yq5M_o27J}=WqAF;WvatO{eQVe&zej#Y&*xr5eMP5EoWh2g~8{;v${^M=0GZ`JKSELi)91@hzqPSH*;zVx;B@OMz*c&1y6hRM!;fOD=CKSY#=%G^bk4dJb6}nv$?qsfv@uL=Op*8H%%WN8~7#Ym~D1m>5}TXsn?q+um#iu5fizzH?_h!#_qoRI-;xO_JFkQ$El1euM5DB#%s#XNQnyE}!RPw2#Hc(KZTsGW>Z&CB<;4=l6iL>7w%W0xIRv2vJ%p3m-FCV7QRl%;8)vwpRL`+zz`&wtlzs=&9R0-=4kyUKqPV;PPDyyG>K0h=UU;YO^vo$C;g%ZOO<zF>Gy9+mf<0cY9`L^P-B1g`uI+YeGU~I;Fw5ljN9FGaXh>7(Un0TT;+joYUx3H|LD4teKokC5U+rfEr$c0`{=LkK#~FynHs>!Ab^$(DTb-(f(E6H+1)k-EsOI_Q7^@-xCs@v1hX)Jw25(z2`(qqCO!fq1JN<Zwl?6j{oJcCF^ACW1{g5TepHXihwd6=gWv6v=r+2z<JXbp3o-g60C`}pv*RUR^qXNrLEt#?GDbvPpNuI5)HjDjP+TsmP6wxtpdu)0^Cc(9}6h;0)6bemllwkNrU$f+Fp8^nn%forF?ydncQ-ylt&{(CGaxB^Xv%u6|A8YzO{kVT_6LqyL(LKO=-p&RZh4jD#6r`nNwWgx{HarA|y1~<T>c)1n?E^rQs(p$=AVp$a4lyAJ9vEM?vXeROF?1^)!5GCh_-u9Nbrcu&#0jcwaKq*>rKQo*9~ZSsTvr{8*NkQ~;kf?fZ03MsX4FhAWAVz|q|JXD2=Sqw+yf*`R0)kJ4L)8Xon3-M4>gov4hz1eEwuW(kkxR=Zi8C7i`<-6C&hKn+A(1N9d3xk#4p3&#&%w9HvTnKX92D3)7aXR)<%5$F_gjr5DYhX!d=sEGP10o4lVo8*L0hMC?^7I0q~W)7$QVL*J%{#?G;Kne!S9cmED7AWz@YDKYVKy18Wu-=UlwG9cVLDY-q1XLwTd!xY9`B~hGB@5ldV&T_uMLf;Kmmz<yCZVjjLF<hlR8HpglM_oouf>Ch@KxAZ`Hg*LTf=<1+|3`!8y`LW(B#LDd`vW+BK$1fMf3g!oL|Cn`%buqF`qKa%_!l{!^Vfv-5UBm?~_pGAh(H5JoWINQ8(SXXXO4npE|ZSe*;$sR}Wt7*~EVh{3PRbFYljyNcc*)7>^0S{}ON_#@XE0%hSx`;LknD+9KerE&a<64JfBcz~d;+-!huZwX#btl{l1AmqX%|8_Y^6`6K9uw>C6yd*O%wzPqJ)D|XMuRVRa<_B=D)bM&R~rx1USXfC6AEjQM~1eDRtp;G!Y5WsyW>m#N&{a<Y^Bf!)s;sO@mkkPKHlx4+hQzH|jj~)3&T|Xx7ho>Jnql#Z2EmLdC<oLP1muiQnJWQOP2G*anMB3K%-1uTG?T^NY(7yzf_)$hFhe~<WCnxK9-agIANxzaqk*{4xK^~LXZktWquu{Ul12{<YWLK*@X60KGED`q(Y~{RqH`Z>9h)(v5>EBv5^10fzqIR7VP?e}%O#&Lnb_V|hbOql7N#Z_mxs*aDP%HN)5v3{j-~UZ={ph$Kjvw^gOC}3sV*I|)8F?qVx`bMhP-{H%p@WMJep67>|BjIkTT?ub;Lki~Q}Eb%ctXk6%RIM~ZlgMY%R%|fpH2LJFjO`u8skS<zwQ*BYt=!&Dp<erC-1yJGL5SP-@F)C0Z#80`6=&rw}|p6fPRk)@AJ3eQ?@_G?O<tyU1oj<3+z?cn-*~2o;2Hg7Nz#>In(?1_pu#{2iXqA3wR&@ox@1vyPv;<?yztto!}RBcd_5TQo?T?FJfn@=(lD1-)mAx`Cmr}yw%hfrZ*`avFVyNbNj?|<>d{-n~ReYm2vW9sVvlm?<kI%t5QWrHp}Dcn;r@-OwV$ZMn^@#DkKvesRVvA^A>y~vwcAdTQByFHmL61!qE=LnEb-gcKhf;jme}*Hk<J+8AGkM#*B<cn{{Z$B%@w$H0pIGDnZGxrk@Y~1hA;v!6Jg+a)6aH{I4)5=y!m=J_G-qp#Pl0+MTUCajfTicz8bHzPncnzrp$?96$e#{|;X%{*vxD(!XK9@jLhpbBY_mejLKSd;TnwTK+re{LYB@7>d)y<Unc`zAceC^m<oC_B>}%RYB>5*JYknME?AQym8CQDz`+X>aJC5Oz>gzRcGq<t~ldzPAD#!$-bP!fBg+wr3w6owExRAE}cdq(Pc~M*J<#9k=v)!uSbs@xs5)zjnoz97(zYQgzBw@JMdJg&RUqFE6UMvUlS95ghp=4gHvfHIS$v@405@_26~@6>8J6Z5E!(5w0VEjZ_BMrpO#%v<}4X?QtsJ@e|vPYbKQpWb!SY5EgGFYJvD8~dnMN`f6uviV%gjp-@aKdl%7a?te-v0f8Gi<x~<Hjy-O8lD^E$QP*_fpk3~l9b#ac8B%LPT^D5%M!oC@}_0RUI+B-HkH*fA3L;oF<VpFSaDJiz(WLwmzTYGwL9mV~7t7S}m!)S|TbVL0ZdLW1X+BW^7Dt*EoOZuhSjcsqkud6O<*~9K)(*soWR|nKo8yMLUF#nk1PJl^4J7{o-S{0g=WvWzMW4^X~L~l*3!~UucFI)awl0_G#H|g~)mCd=6D)d#2*-yf?N(^5@{h5?N&6-O}8xyvO`W<<7>D@L*vAv-6xZHCC{_}We-W69?Yyeri4rI-sHLf^Qy=VCu*P?O7AZmn;Mwp@K9cp?e!byL`fG+=BFp5;T@MX{03B=%eJLK^VYw!_Iqk7+l4f_^*rcsUz0lMl2p$iC;)8n5K{~%D-?R2^`rrPbL359tl4ETg+<5cC;z0+3~`Y1CS;DcRw&z^SAx9vq;rKNMK`F>r>zJ6vM>>da7rc!jmj_+uppQlaUF=FDKbBpGf>NFMl5uI3Kk1H5%tDIBWuzZX<Bf*)GoROH28P#;d{N8&yR0-P@(UT|0jPf+2J;~Ko1@7&w@fMZE3jZXTm9)k14;jmT@dtjUS*dfe?~F;dV42giZ^S`T{X1DWa_n<Bba~&CpnEky{Yoa4Dq)x7qFPTbdRO*KhnvQ395!rIN5`gNLpP1J78F=%FlFZ$joI18mKAm2%x+x)E^QdyRh8pyw(*s4wP160nk6U4l9r8g%=%Q5DOGQtm)%}c*5Pn;l$Eq+Q-1_d*zM!5c%<i=xsez^M!(&cp9^Q38Dl3&Y_Ww+cE;DCU6kjx<jjPGOpQ7{(HS)uUz_$U0FL7uIL^kK)fOvomnw&qaDyd+jv$AW4l+3T=TOwF(HCBQPT$jM#g)!Z&rWM6?F)KUa5MZaHT{06)0LMOIETg2(FV@BJ5(_$O;UP9r*cAFOQ+VhO8M*X?eWPGF_0wJVs{s63Nz+pcF}LsfR5h<wGXQE4B}DtV&1frEX`2(iL+!w#q#L$c-)G@)RFBO9ifSF6Jp~Ou`zMO7iM%0UudXx87eHmXR14Hg0lHB2IdruF)1Bmijbq*9x29kk4G&W+JdpiE9)9Mw5#lUYJG#=$Gf<%xYOUydmEqI?$Ohm-!LNquOx75C&*0T%q&iZdn=Eyv*A+mFqzHfEJzU)K4^-ge2OR`#gU7osKIVbPbf-R8E!x#0ohD`0OVmFiNd8oB~3$1adW5Bkr%x~ZMt^RVY02(%1SGQ&~lrjq{Lw>r@g55cCobd+v0MiC^ht-rBP)sudvz5gQB9#_Tiw}MfTj{5=WHUqT9*upMec!4l$D_p{U^~ggzPG)enD)$A6cUqIY0+f0Etwc@neV^CM4^GG-O=vpnz{EV{+8k`o_=YczgpYP6S^+wEm#Ui^fo%5%OnBeSR|GozHtI}P%hxxDSL8WiU>8F!oJ^LcN;k9yqrr{avvl9J2}daR6kxJWviIbfn$%pI=|m^$EewYa!9*g<QX*-{aAo%!0i@Vg9f%-WbR##RoT1?qGTi%y#&*T7uTTs0zNWQn;j)2L5X22z~i9Ye+e#jIBT>mfl-2d&J%-zusVJ6J_&ri6zA>R-w??9PnVVsl}JQI{H@VrK-Xbtc{Lsu9>DG#10&$GupNw^P|zEGqmKTSWz>{oXQ%qqNlFC_^kQ`~o}tVtO=78=#6#S}M%u3X7%EY_8m7tV&O>Fd8e;)2oa$Ul{y)`Qu;_g0^mTDd9Y}!b~4<D*+x(3MdasqL&n`U0bjuTCxCM3)ikKgjYO#eQ4dJT8(>BedvY_q4ks8n%YTqq3c1H%lL0B2){|OkPc$%D1|3=>Md{I*!~OI<#`95o(!^^j??SbthtVTy#0<fYhXOT@4XSfB59!G*$v~_h#L-ij!u!>f1!nr_J2X_GhA#9y>O!P96g8|xM)m&a{xVzpQn6l74faZVz*l$;5diHY`2>&4wkkNel=d+KW$e=ett$~em-u@&x8jANNYuJ;E{M5t#vW9!irPh*twJa*5()ZS3HX1i|D%M*DvPJM;tEs+K)@V_Tk>^@vrQ@9BO0fr%#_w@nW#37eZfv-fQPBsyNu>p?spWs;cy8MR9S(sg9pEZThLB=kw*uKks2)2gu{(^0=8^H#@k!U{YCBRC%<lva;+Hmzv8->#;(f9gv5+5##j#T%>;?!<32>>}T$Wt8nv-nF(^eUY;;>Mn#mts4mLMDN-8^QKzPj->Zz@sf^z{e%cPBVYS_r5EK`b;Igka7<bURBA~80TwU$HI`Ui!`g=^m*F1zD$D-95BBK4}M_1B%bvjz_sR89f-SNtu@k*$het{ioS^_mmsijQ6$L4^q6xw@wPD$?C(bv0!r=^rn;dHPcP>AU1!S+)-$c7ykMpLba=aXQzrumR*yAN>)(}rr?3phJ{$MAC$r`j9Or)MjvMsDR#Wq{Mi%&Bl&MQ~J9`C_J+@qDI>Q?Bt`m|f^_lu&Js;WKrx#-n*JuFWH(%W*GL=X4&3N;d20H<Yxffz;tQfu2toJ)fZ87@cu|moofQhJQ+N`WsWI0k`5e=`S8EHp6LL<=vY%AH4F)hSSeJdz!{WK3vboyWne&(zq+HJh){G7Z2s8;p_43^lSCxb5`!>=mS<R;D{UPs1@b_XT;5skTTWt0j$FxgwxY-2MHA86^Q$Os8#X}c^>7XIyAcfDvkRP7JpU6_fbgF|L1@HX0bv-=RUl;re@92%Vr%~SyR|m*4U0iZ%c}mt79A!)-^Y;o9M7lSleuyYBOf7zN~0!Y01>$iqV<rqmq&{laex%)me#&S+CZvxNGv{JD1m1UVhWqajPraN9ygj4)vVXCuyn+>Xx+U<W5-CICS-dT!nI0eA4r!^M?+dS6Xse)3Es^8<TR4Mn{s$ZcNQp@xSc#7CBAtI@Dlx+snVaVJCHjyIwx)(dAnTv3+e!=6NRRGZb+9wW2dGr?WBJm5^lB6;5_X?ulP`XLs|;dRuq1vp7+$PS%C%G<bdlUZ}~>PtF^WWf_{AJ+xdaH<=UT^zwqaP1)Tyv^zTTU8CxB%2b_9k)(-_Owy}7#}NB+@{RnRY#2K{r8?N@Gsr$KnOs;pzY#CFVd@lo65B=>m5i}oI7*)FD}s4Z?!AW4b-ocbGW(_9HZAQm-~O!Y|Frid@KqJp|99r*tyv(+%N}0#5RwoeBw-bZA_xIQHp33G$`Tb(DGDyNRs|7|A9bPBQi>~-+KT)vrPfkgL2)TXWYZ!DYGe&jw)g(ubMCyG`(746vHkV)`DZfc&7FNaXSOqES_TRF3^~3%n}1`!<kFl8`8nAcCFMOzGJ0G!E;%iuw7k4Dqr>zL<5JQx%DThc`L5wD`om}5;QV%ZX=Ocnl%{u|3Avy5C$>oO#KuKN#AbFX>@+OC(vcaDN9!UzSzTI}3~lGX(HZ#eTv#@wo!is={)E`%xaio($hcgb`VKRC=mp4$`V&jIz4qb~ZaXwBo8W<p`^J@)jk~|1;{LIvW#jLw=rW;itGw$bbnP;+Z(d%XiG8|{>)3Hz_wJ)SGa@tNJQ;Cu8J@Vz$QhndI(+x-d*Ar7(sB19^!T!V1r?LKbeYt*RerxoojXsi$nW2NM3*ij+IMKzCD9X`ot&H<>q+d=wj=Pjt_%q{IWIG$dIy(-5j><UxI}I|<eL>|N?NK{g0M03#=H|!iiv9njU0JH`+}6Tw3LE+8DF(z$*{V-PwYZ@A13Bk^yt}p>KiGENy)UP7L&z8z!Kh%7<>^Ff4|+}cI^fgw;u%9J}EaoJ~t_mpqN}Vu(;j8Hf;vBD;`)hA|W?1sbze8%fzHyUW=-|E22}hi_&Wy28HvL#@h}77mNyn>A@;?U$;&?EXMd&UD!a7Iq)8al!WD%A|=5=eEy9~Nmw<f5djIe=uzjfg=W{{{io#``4G2Z3iH6=ozzJot!Tr{3{Qk72<V)UTIxXdqf5v1&dckKCjpILU-iv1r%juAbCtNhYFd@=wY1_i{CkVN-r_UUs-~5<>NUEwbToOT-(IcyO|P0EDypW>ys&rXjH)|ZwDWq^e~XW1%$$xoi9?;t!aKXI>v0S;D$kee=F(*PF2Cy%rTR|OUp_wsPs(Bs;a2$vred+Ub)8SVE%i92Xuj2`428HLDHFaoWgp*;5K$ApXT-09#7+Ek>{#J#NaTdPe(YGHDp(`)3!(IW6K-YQ6&<`S!`CJ#?RhsmIiuT@mYvgjXZ9KB+asr4SS}qgV!^nFdMCs`8Pn|QYkarGJoS{wnKcV15G0$;rlfVnvV>SA{jfuHj(Yh`#1;8o_y=C}5`Xc%Sm;|QGcW9ynWA`(lq_}5H^;ZV-}v#5jvtS<?5y1?TjGue<H2314vOL6)4omO>s!TMU-qwgrrTM>K}h0rJl@l@kK$_)2M2^7sNExDz*WNGCv^~xSkY35mnZvHPo6AB;pd(yV)PW>uNc5rXDtuuE#oy{iV>T`G6%9QrjSZ)tBxI8Su~~kby-1vNlAV|nOIwvUr<s~kYC2-_!;8OQTVKwGZ2F>7I|H^WXXjkG!yKsjfAi9TvoakTWW)!4ZgnO>yb;J8S>214Nq&qz9!|so2}F)TT(>63i0a54Nq?%zg!j#{#FOx?Ym3eg%M^AQkZ?>Z@y0ZmMjr>FIa%MTWhCeiP%Q#u1O6uJTJ>EEy#&U^2$5p@N2V53$kOAyy6Zq{8Um}QclK%Y52*_m@u95c{8^PW^a@Dk!D=mT`Ru6dF>M4o5tF3p=^(P7*yI=<2|M}uPuLV@iT*-StwTfMu|Io3j!RH*lWhlJ-w!610DKCpN`R8M-L+^)P;8P+6%pjojK8j+aqHCVqfOK_JfLw2DJz0Rht`1k~1=r6SK0Uz2t_Xq8myK%cRWAB(kK%V0lqx*RBv3k2eP@i^dj}mKKrr-KeZ@>}s{9et5eaBM!-PXb046xuq9nS(oR_Gm45bpiiq`Ii?^htFSODt03@8^)W?`68q=`9p~}}KZM3-=Xb;YgvEY_vagh5@W3s2Ea*&>xhpj0u9zZ6!2eI!zri`7f%8~k<~&+Fu4hu8vF211(&7_Zj_y!c(4j*?VFx2OBULQZG~E(QUpZDRf|N#`WC*oS5cW-*AChCAe3HV9k(0#{4l~{DpfK14qA*+KSmH2aJjQZh>qDD2Q4oZ97qOinULh_O$uV~`ciU}<=^V#2qn2ZW{cEW2d5Eby$3${P5myGZxUt)d6Md_?zc`6vMOK6;l&Rn<`hs(b{Yp{zNRmu__g&<r5;16q!NGY+z^mtu$_G|IF#oZt$0+o?c_DsKM!LYfn|;iG0DkVd=Si;p$*6sB+Cc`pk#kKW8P!weFmW7VBe|Aoc^ts7!XY#9dRS|805MyiDTfWKNXyDfs~AT8=y`d)Sg#K-s8e}UJ-#rfYgSg*oZK!1lhQL16Eia8^_iWsvO8sEb;{1_oY^ZqDJdg8IVl~bN4zptU&ZmJH61gL;tj<<xAMNxjifLm^(Vbh=CQI;oIzDH4m3zz=BBjDOpWp+%F*(g&MEmBEh0ThVzlTfD}%2-P%oMwhl|t1U9TIrcyCty-LQYyw4dIH{fr>{pP2T69y~?P5ht*+R-?)k@u-|*+#Z}FXQDTPONRX#DZgaeFEH(=V}JHH4cO0sGzPkx_q^;Y*67#JNLk)eZGT%%n?#Q;Ej&q{7A;zOyR~T9HM6bk+c_$=c}%>gPh4zzSw=2N4#<{cwUs#k=Uldr%bqL8zWOS9N)j+;kBI^3of(9MH%@x7yKmLR7rPl4fV@ow)i|y%M&52Q`{xSopJQRKQU4rl%nY&&c?eVWnM0_D3XrJQQjV=a2lZxWdlBY6^yx?RPPAS#C<k4!ZK<e7o1*Y$?Iv|jDr!?Chvj%9Gm|QR-aRYL%lm!R2>ELjQf>Wbbue}x#C05UVyC3mZHn|x2$_)_2#Ne3LdcbnfnnEkaKTQ9Xt73oAvbeOrNIw6iRjG4jBr;~^Vo^Q#hN*M;fCH~8axW|boH0WR{pob9I{rEzBJgp4Nk<z{U6wgKSblZl>5Nlc(?zr6!+i`*1Zvj<Ez5BmU;O(Ir+}W9N#yObkFj7bCA`n#A~RX!4dFl+&Yf0cls9)c_17~rP0ZeX)NR*CwW3tQQok6@(lR(a1VC8Ta)~h8w2-kthZ}k?FG5qCA|yU$E6t8X9A+QTgPUm2jp&}Y&U@$;k^HSJ8@X)#9^h45cdn8I2h>dBgATP|AYzro~gD+9F*O7f3c-VxUYwp)P2uz;T}P~1UF_<<tSdkU<{rr#tifQs*n8j1%91mDvwBW%)Uh!w?d6z$1V2LmA%my7nt_503T)y9R&<sZrT%`u4mdhR_>sCet5CWi2pOb;YapW7W?TI`_6RpPub7X*6^J_rsH(yPuWxabldNCStAaCb~||FT+TT^DfU4gcuU54Lz=zDlECkV%ZVVD8Oo&+uUcr3li$*a#TbEELjDwa9AQ#a7(@2G#<K6<mZvZVZ#4RzO8JEHOBni;#cyAES}cMDUI+6lE$8v|yg0&sr(-<)xiP}B->vdAIIYQVxbpihLZ843BQ3dgj5k8u{I<w#h~*r|GQ(eM!~z$JWgcSb&ap(PSSn$ou}yP}O%)_*wB$Nnu3F)&a@i5&GQ;Ac;T^g<7qkSwKu0c}@q%5Q3$@+xpp>J{l+Pm;oE`CqYm`XiS5KzOTJ*1<*-3hd#&0fAdmayqg5O&#?ODuzsXeVOGnC5&xSS3vw75_%d#NzT@v2#!3wp4iyFbs%e_`DI)b3zTt)+&Ij14P+O&r+}2FkC+1^vk;M#p<n3NpRTVnNzv&#tNYS>7m&j$<%7ejS?>>rK3F1b$j1^d4@Ej>nM8_V$+Cn+=KoMt?M1ycU-kK`tp4mp~tzqDKLfXWQvsv+9q!j`}IKx8yM`5P!Mpl3{VdILNQQ)px;2$SzOHonpEEUKmLPIgU5_Xk0suac#L}Ts!^CU&3b+`s*HU?+lfbsjxW?>OgNH7&dAg!kCav`_Cd;_7q>>B?sc*)%fj)xA9{1<Ngm7Z6{hX0xu_DU}}#=JIV0ZDnv^eDSjECh!x^ZL#8xSM42QfSt#ODJ@!<J;^A<+6>qSt1*R*Cc&m7Owy%Tn+6r7ZV$S_6a#e3`O>#L(dUTf~Ofei(2YwIU$|<6gs~b(}Y;lSg{rRrfUDFM6Y7?Skq7u`pdz7^w3T~UWNuH$e>*HyzNb7-pkR#Fbnqz5tK|wlnby{IzT6$rj9F?D**{W4$dVb)Sa<UIIx4Xf8UoYQ*l}crPR(3%_b{6}dg1N&2x!0WgyH>qEO^(Hs8E!n2H{58B|L(Ncf5}dP+4RRjGwvU+`tiMwOnpR-ojVuX7Q&cK%TKK{?mg_|-XF`!@G_TYE*M4RCk@T42hXro>20#J+vrtcGv%n>T|G%jp02$qUpxymBrpYGUtQ?AEn0a~qGIDwfNMJDw#$i)O%S6*xg6d+u6dHDd#~h_<k;@LjPhf?C%0Q?jx)zI$HPuJR4mhVmR%n*<D=^A+uGASCMqt`8`~zSby<NN+A2KG8PP1FEFz+HZh9MP)dg5dzAMjOq*WhGD=0`y%g^7get9KXVAYhH+fbCl!E2n`rawD<-ffd_GuJp)KdQ#}vX6Pw;b-1FtfI90fo~sK)-uLDRIc$p<HarMsj2C=h;h7<$;siBj6m<K#46Uh7KqC#2~aznVcW%RiRj$!X3a)+EJ?~$CRyo8j%|^0{lM7d*p%e{11YA3n5Vx}H&0(Edhk4*^EFm{6g-DDRx$SrTtggZ<V?+A!KBFR!9HTG-mGptcz=xS^VVBD7vL3qnBpuBtZ&1ZOPEJiUb}`VF6F@LAxv@X2IheHF5ok&S)lfxH%aYhrRF9lL`6p-;m)04PK?5}5}1kFd%Q_~D^UljiM=Z+_H3NSIdBqam;0R>mm{!FL^+JPW~s@|Nb5CPxpk4((+VxUx3O9yJ_dC<X56x|NEQke)n~{VDkZrTNtsDrtI)pNpB9e<#0$Bsviqtg+$nqGj*W(yF!l;H5k~Ws^?V9PW=IX!)+@8b%4xeY>)>VHtIS~*KiCP<YL(e;@e?UBMT9a(X=S)qdyRIBcB}Ryq<S-6ik_;?M(K)iZr%<mT^j<MN%-v#UsZ6s9bdDc#<RbHFx{d}gWUxFF4ykB?^M{$g3oktUQm3q5&!Mj@oED#1*wpaJG7fXyC=ZsOxX6t_YAm9g4=j)D9qzw+fbUV@Jjt)q-*48BD+-K>uP+>!1o~7OyStZ!^QAx^%?LtjK6P3nzwNHcF0XzF73^n^Ij_Lbi{CrHW{Y7I7X@q!w2Pe0=}y_e-mMI2h2t~>0HK19J&vrDx~98qg&apHRgUnF_84ZhH^zZ-IBB5bOX5=uiXiKGne}&KytZD)it?Ny5-spY@Us_NUzs2x2POWR{0A~r-<8h%6AOKd=vENUqO;58~798i|_*@1@~@^--dsKR_eq7&8Okrcy2KYaEwO015**RK#KJC&1UTg;Fkii2wj8&Lf8S|Jn>_|pNPePOT}8i-w3Q##c#zQ05{75O~}@=FJM23b-nz#T&YRCNPb9zs4~pob-lUX3b3`_8nB%{0q|~pKJkX~ZO7)6Uk*jD;R!Jlzf@A1=Yx40x6>s($3iOs#MDxYL>%LB@+vf&o~O4$yf-0EtDhY9Gmc*NU~UvQ%KV@f*0Wc?AzJQ)AI+Mf<xZJ3X}Xp?WBlwYq!Gro>ZkfM%{p^?;kMrNNwcc7WQN%@$IqIs70#TFQ=qQg9#W+s*+gep2m!ib$7tqcdlym<*Aj17G3deZZ%yxb*N1Z#&fRi%*xmi^-oT}oT7-jR5g&5e2j%N>7b*K(l*g&ZG@`mTsJ;zSa|0&Z``<^|wR&o2kh0r%+GaK2s|gjBY?>EC&22E{8DU++`i527o7*yNZEXW=GmwhiHmAwlu4^>U-&xsq+G=cP8&Yt!+nd{q?EUQbLCuAJ6lyW*WG_jm#F&9wGE7Y|Z-)xQTiEZTe|!mL2bM+QzC~M6ti_5FQKH3*GSL<HE_#SQnpaeaep;RwDt@Bni=T?0Y9kr@Mgi|$(dLNP#p~K!u^HT6cZ+w$d)h<d1MvZP;dY1}+M{Bp*r_cLyTmSSq1Y{UYmbSq#8=uPaY`m?kIOXhGQKJ+aO$-aQh5hyyYQOkEbU{tST5Ff%U{T6vHJL%{2S)v+vGNFzuY7DXrIV^;0^ke@%mr#7)I~|@)Ts<eTJSs1$-?Vv`VB?2}y#LVlVVQ%%l&&-c4sc;$7T3*{&5Mp9$i9=pE4ig#HM6pB61U5$0n)n+r<tuGT^Bz^F$dTOnjALY5<B3PR=rOLT<JL})KU7a(M`)(k#N;IkM$yTWHKd=`rj{66@mw6ftlSM0?1N2t+{@w-oJjgYDGD*sU}4X=fz;1!b;v_lG7AqDc|QbY&nj?kT;J41JY?h4%ltyB(uHS{&mJ)y6K?giZ&`a0-7&=t`Aptm6>?`mz4t0LqkA2}&PPA(uPMaano&3SPjsNV$CZ-RK;e;jq3fI3b<9aGIEppFwjb8gil&>teuW|)`AU*L@KS?F!3#bSDMLqM*h_z^TMF6pTW$PyLA_X?g@K}ThOA*lt>e<djm(0_x5JVmh;dK)xEuOW{b>K79Gz`=zJ73ggm@~eq|kh}-ze?pV6=Z~OwL4OQQavbQ2JxL7(XO@6eRDn0F1tiLmbUgv-Zh~ZK;#61QHjN;b=3~&up-EyV*a9TRI$1%~7UlAyTwavR%e}4xYNZ2e1cDi%_d@SO-#G+(2alH<5W{Y*6G^v(s|Ht1(hJ(?X^{IVP{N;Uk+^9V2cCmC`BUhJp&x;M6nX*lLg>e!7ePM`y%>54_C~2q3K4%H+T>fLQHV4OkwziXC`1~Ch#fAR4;TEo;Kv0&F8Fc5j|+ZW<cCH-z%cfI9KC-b^0=7x2ochQkRF8eAfyK&JqYPRNDsTVhiiMdwuftbxVDFDd$_jO!sT6%?K21ZN6>Sj?}okydLGIAfxZ{|KIr?g??&lE>N(nwFpAbF+qDr|G-}6zw$DS`=b`Oez;-^`z7TES0d4O<+jm2l9JG5e+TDS$rD%5t+TDSiWCFiBaNIGVblcEp-i6=y5br;sKhl!m2jhSF5gPTb9@J|YW?aL9r!#cp)HHtyjo#xw7Ubi+f1fg))0+Cr@V`mE8+1zxwV>OlMkwt&{}G=8WX^hm?7r3hlYfo|a#>ryrY)}L8Vl(^qkjKM^;*|P{?CKz&uF!pKpOsIBqN+c8SNO_X7o~H<9TG0^n+@UOh`KOhv_WC1EAun&IyvNU(4?W)fxu?qeENC@MHeDLsHfK2aKHgYYmg>eyG8`9yUtrKLKg9ZsgVB-&NP@lv~u;2}+YB2y@<4-Kx9>>UCRCz1DC&)~flx+o)6j*MXd(-i_F{aT|O^Hb(9*(nn9I@T-y6kGVF!wYI%~dr0jB+)f4M^>9#LtEu(Pyw+htU0#h=qIUcozH8|X_KWq~x_nR{LF`eXy$A95EMI3E>_?6UOXF+2@70fkN*(Z9M~eb!tGK8J&N8g#daUK%Z*?>9Er-9|_40DYij&}U_cfU(pS1=l9Vkkzk=FO0Gx|2la)Mr(V)JMIef~rK-7tO3KF%3=hTiJm?LTPti8R{pVe?1a4|k(4fX~bSx_^uE;RepEWG^0yPx)SHXvU1w{vH1HY^Jw$wsZMQ*jwg*fGT<}!RFE^{s{}+`wUokih2k}sH31fwcK0W{%;KIKnnp60{sUe|7D3t@|YyK_Hr3}d}?*c<B@+S-F-s~pFz8jO*+dE*rU;1SugveRdX}+_9R6Y>rwYc@Ixax7V1wA>G$W%kdB7&$e=&<DXH1B-PUnEG*57kysX-;Q91rsi2Y|xjd|vHx8I;b4UcM#rn%ozAIGh;5VIZMrm+dQw4X2uU)7Kn{WW^QK?8^Iea8Q1*wy+!f$th4_uNz7hW|P$N4{;Kth@NriyLq!5D$%WJX`VqQA;ppKA`ku6OX=i%Kr)|ftTwsTD5^AP-c=lO*VD)9#n!_qc3ue)&|@xy}_(=71C(S0t*eQQ6m+P1qMY5_^<1A+-m38{|WTq8Z{Qw;QJK!frLhJOXZLIPOYlT(_BwF>O4142F5Ln)c!Bj9OFdLn58Hm=RXOUL^&~9z23}#ZMd9_iP5SrB`GQ$#dvq6|J;qveQJIP;)gakYZ<@vI_xwt#n%Y6xDZ4q9V(AfnWIfxcfD|Rbl@8cwXMTcgN8+2eCATG-pWGecC|r%624zsT+ZAdn0lD|;%Csifw?v4!Fyo)1^51gq~Yr@T#up`AMk$=SRaJUGQZ)u=WeF>e6tC@iFzDUWpkLLIhR)9(_5Gux>eg9Fndvcqve#Lvs&b8x5A-=bv1#sYd|><2F*^Y8?1p{4fo>j-CvKX)N4RTYq)$gANz*B%-K^l*Dv|FP=__31>qs}dchojspih0bTqs3gv`sU*~V?m{g`sdkhz|l)4mWoCv18xb9ru-mB5yZ`Z;aR^L%PuP{Zqj+Qw4=Wj>?Ib1X16!2e(T{Bi<G<J4TLuBp!7v()R^AUZ(jZ3!x-Fa0~&w=r{wQMHw7(&HF>#fIec2txUIWbidgvCg0u_>7owA9f$td^5D(H^4As<<rb8$9ey!DmUl2jcY?_RxYj3h+d)BT);T4vprKFNUF?LVZXo)i}O6I(lG)@gEo12h8>OGkceN0nr9un#9n;pJN12E@cjKULpQQNVvLJw3_q=Y&lqz&nD+W##XO`I{o?~whXFtTYnko(P-C&y`Lq9h#7okJ*76+RSiwj((^>U<ffit!KN%Q_R6g~;z~;5QE}-^l&HfS_q57d~vs&DAJ>B5!p|+v<J?QQ^V<j3qUIcawRGjtKvF<v1wyibRdX41kZDVE)brQYxbIKv+eQt~k2biMOpdR)bGcVNCvAP*8Lhd)yk7iRma#_u@5HHqOK7^=7-!uB_`*eRQ&|mSB2Or<~*RjdVbJQd*y_-0@+23m+_3^EL3+m(oa<dOHZ}tBP<JU>7){Y?`2blUCM|!WZc{l39g;olL-2z;!tE-P0S9Ys9@j~*!3E=iF{~<+Re}}wcM;5c-?QG*gUcd0K#JH8KMWX&A73H-B*7Zz-Xia&c>HbYKM6)GqjZ@c<Z<~o*)fc79%|gdLBW=!S#AWVhX&2wmGWTghauz&O_}(L{Nt3X0-D#|Fc$Gq<VlCDt*d5?~yIoA#YuL|0wCXnWJI&b7GH7^ktSFmQ^MPpU1Hr4Tz}%&dHe<}FMJpexn?>+WMz=<CeMC{CV|DmTJq0=QvHhvQJ{j*D0e95S7=?6))S_LrOteb(RD=6O$1Ifi0OAO&8=`sSAlxdwgz-H)uy+RiS7nzJLZhYG{<T=&)y;<^)IOAhOZ2|EXTWPb|5k*nHCHNoto<gi<De*+8!@$PXs(UePn%=rG5<ek$CAhBJ-p}Oz<jn=_17BZ-&n^U#~SoBDBQo`C#Ww_Z!z}<t-DnpfDWGHRyt&k9hRL|v!*Hi-CUYa)E?D=2G=B4?7W}}x3urI-l{g&U1_QZ{wuJrfO5H2i6eNF`8XtaNrQ2|74)_HN}my2!M|o#C?5NN^*PKB|0l25sBqRgQ&e=tt!P<7Q~d=q##*K<#=I~R)F@7!ro=;zf4;HX04kQn^z10zq&8Nb%(at_n04TAJian`9vIJ98HpL*p(grkT*Et7++%uPv_BTA-xj7#_eQIxtZw(K-e32N?I>XUJj;}>hQ~<$0!6i%6!iqVo;AN~%z0@I@7o)Hc?PWj&E3OmFSl_v#Pr*v=x)3k6_2uw7o%GZXoL%8H+BeIYG>A=DAO(;4Weo7ul|x7*qM*9m>b`<4}`p~9{n2DXqaNlN+R@cSfg!mv2~L>w8yBK)`f;gkDz&Ro|-vZ>YP_RRvWJwd$cm=@oe=xB*uN&IAwzC1tZ<MGat+BHAA^w2+p5c16WJc7BgkC8whT~b{ww{;d`odI-6m8a_?-1vAi1oy70@983>gGSuI6c`=EH+T?V0u2r1j~e;ci<Hx|?zH7~aBvd5ffecaF-_J{m4&VtPoHO(@Y{O*4VSK>6QK7C~x<guLR`MB?RRqdvkSU~eiH+)84d@XcE^Xj??)#Z6H@BAGMu4Aljg8N7Mcio@+&VP%LA8UPC&Hn>lV5@C#?-+ks>0DmVQhRmu;%3kZnX%u1vtOnwX*4!-`_h^q#ZvG3C7rJY*S7bH_18D)3<r=ne|F)Q_DT+z@q>d5>)1C<pI-kz{%x&&`F|-*_D1&)n6ln54}>zmuX5s6`%Y2D&V^+?e>5oMcD0XV>0!n$n1zc&^&8NbRCBGSV<hFZk>VGy?6vb;sixjK{Y3Ej1acE-c@Nupc&;<2-iUnBz8Jg%@4xQ{8X0^Rn&{w~ni%9EC&b^S;Jf3B;Z`H(1!`CKlR9b~dS1{(iN9=ghI!>{w>E^^p|QQ<CRUYA^qVV_$8+YML9MaVg?*QAgLl6|_oyym+>$>?g}Q^*+qI0<{jD4w!6$-^(X5McU|d;>Mzo3d^Nxn}?n9SE2Wo$q{)*k-(>%wg9jt#~<T@Of?<<N*-^LE*E;^44oL^i<U;LiCJdK?Bp0e&+^7-*$^jEiK{kl82&Kf>13yJ;8?PWAFe^qBW4bNYtTCMLk=dT{sBP3J)1hwmH^Z*afhF=Tx7uv~Yzb>XV3799Po3q|%;-Cns57$LY@ag}_-KNy0=L_Gdt=<Xx+J1#{n*HCjiHDPwx0w2G$DVZt?-U*M|IPnrV^l{k>lNTBRcEHr7e9aY-x>7v{P)V=nTE%1!g5|0MDU)S3}8usUm4gE-}t`$55F!5+A)wOze}x}tJH>!u@{;?b#8c<{|D(02h20)!vVe?^Bm@Qun)~R$J<pu4)#^w{%~XCn>l|zpmv@Phj1wE2%3$@;k@XWg<tO&pCI`H?P;;~S-7W<S$ACmemGAVxchoFe;o_Vc`;hIGULhNy}4E@R2Q{Rm%+S=8R&D?a<yuNHtA}NI%=K`R-5w^U5&G6F3w37vM%^ur?VI5MyK=qhR(3e6SE8d5t{Y2WhS`N#N#|wr}4b{I%AHcp5R$vBQtN$6{G_{^j~}vUzhtAeTCZOc*EyI#61!^9}l{X;BII~&T@;P`aAL2yD!3RANM_W`mRiU@i`as3w%@WOzYHTbL?HYeWaM6x=UtUI)w9ngMa)jlUf;^56@Y5UK*S8hnyW(YybbR{uq8sgYIAbM{;#ZdvE60eKaKWCk^w|Ub*>u&~B8}47mu>GSiYl?v1<sQ2P{(<$F8tU>)N%_us((c034UY}hHjz;h=bW(l~d5_0$K%S+&Pi2p(J{|%pO)CTtu)nktS2eGKOAqr&9QBDT;9PDrT{(XCZp?f@N;{%FsxmGJNxan2h<#S2y0DUyZL<jL+VqRk%yZT&wPxA`$!5^}4Iek=b#T0s4V19$gGO)MR{9^n3-;q9@GDc^=@4tY?pVTgQKGv}we~kU|Pf#=~x5IY{_5J5r4s)L6s5d)s)SG8H8ku>yFM(bsT~e-#n{20p|AD^o@uklf{~f7>{6%X29e+t??}%nOQ<`?Ccto3xHyPLBosr+jr^HK;{Pe6`E>}Z6EnkqY$Y=1@-ZuGb`L6s>{#NdgAIaC`$MRFWaPgU}mVbflnbUCl7HS9NuwJ0o>UAMM((l*rhipfwy~>iVoS=r8=($-~_eX$&7o*3whtk1?REpe`X(VsBI}}O8D#z`htD$sAavO<IqgY1PXsD5plr;`E<DqoOsF;A*CPFz_s!svSX=~21eL8BlL7G-`$n3fuen`TXfIKmha5x{zuHDO0M<0XA#CiWBaJoOPL8g|r1hQG}+7nQ@kkI=y^8E}{GGt`0fc?+4)iAHoo&$VdgY+$J9h4o?y{ViVppvwW8YFQ+h8Mj@^+zZ>WO;oC^Fb(wb_jC4va~Ot`mo#~UHb}ZtX8ejndmoyUh|Rya;R7yQL1PrnnPkow1|exoEVV?bGk^!J6RbbALas402xGuq7BR>xhN7MNZZ3q@{1xxsVId+8<JuaDXtRTA=ijx8MP37MPDV+sD<b+hCl+yP;onCj?5N!YBq5fWYUDOoUsJ)pm-26Mt%aRM+xE~@erh?knE!p^p;0pULY0$J`P!A;bMtcqFoP}NG~IXwUCSy#&XFzi1lK<Hkzd*wPGnr9mOBTA7Q^4Qf;L8JLH<U#8yZtaf$t6zZN4tfi#*7yn1~EHeZM@v^L^P@g?j@Vp55yhAbMFI0;EKE^$hnLf&fdhFuIKdD<bZ#Q}LrVUX17g*>4&SqO7$*;=#7B1o+XlO?i5%a^5)wv;G)KtftPWG+>}z8@qn70UjyzZNA2$N^dmWaHlm^He!gE0TA~`!%<GKt8B7lRtqJ8n;{ssW5HjV~{-KmP_SRknge*($ZWksp)FM9LQsSLB61s%NON~+F<#Td`TNFUzRUJ2Gd%(RvRSO$#vQd@;CA~+I4chT(8{-%=)c%6|n6Ugn9#SU*^a+<zFB_W{cbc^I!4$#X$KMUMK3tlAwmlzvBh7UU=PbD<sg6RH$O$;Jc80xE)fPI?4Cs``Weg1Nk9bcR+g62>DO>Pi+WZ0o$ov0}TF1>kJ(J7;v}Tt@UGxQl)Y)q_p;Cxl*NaKjdrnmY+bXYIorJr-<h>ytdYk<xRDccyC)vlZWMDtwJ7=NAND^7kE=)nEX<H1^a4Qt@US_R9)n8c^s0DPCzPcS9wyN)CRDWsveM#U89W$<p5_S(GEb+4$Y&}K%1?j>uWuUf&kYga1C<MK|!)u%3Ll~HaO*5(z|a^f~koPTGEByE`-VkA054H*A1$GY03c56p~&(5-OajNeiYX*E2N{7HZOhsYy7f3CZJ|0u{qFMQ55)$TUS~nljj=DFHg-Fe%6r*zH`#uRg4VD$srbiUFzc+Dm{hLpeY>0`wvVZx0013kT>0$+p}F)nD7Mk&O03+F|%P0+r3Q1CjwjHFQvo(=Zd&NMx$vW?6xeA_5XIvmr4s3TC1p4$zK#K%y4|nO+!@&Z3!KIGA2UTj)hJ(~D+IFOryE2&NZFOfTX=FYW{e-USI(Vd8FaH{^-kqo~GOU^QXBmofha#{5k2JMq7;C;TrIe-N8sCMwVgRA4hg{Ym@@F}wj<5GLLhZ-asmMF@kew0*#Bq6?it7e0f{K}f8(i9?_cVN4yem^w5EbvOwdq6nEx5t=hauz@1923;tU?O-luD$pKOK!OT%gH3nPg62#MJQiAz30iQY7Aq^|op^_q@IQj_KN<MHL`z|uPhbg&v5fQW8RrKv&bMNmzlL$Xf^oht<9s>ed=JL?R*ds~80XtE&R@+qpUya+%Q&CTINzOdz8&LyZ^rpD#`!45`L2xf`Hb_e8RttG=c5?s`!UX6%Q)YQBp8C05zb%5IA6p#pT{`gfpI>MalQlNd=%q+G2?s=<9rO`d>rF^7smOXjPutq&c`v%cVnDSW1LTAoNvQ8pT^iel(9XEu{{dd?$e?e+dDG0moT;uQ4$<U5@jaKU%VPJ>vXk~#_J~9VdIlSy#5TFdj?px68QD3_DgM*_A89e7@KtmBwUiTNWw~?lgw`k$&{^lha+Cm5i12TXoo>H3`$|p1%nD$@!Y_01GlYMZQ!$k$p)?(SjzZm;7>?CoJKh#AEa_dZjE{XbgUK6?#b0{?siJ!PG;b4kM-QyvVxVonp~%NJKX9fqA^#OR_RIxPjjg3r69>mmn?NDD2B!*dR>AnFYK69D`^sMb4gBWLm>xAV;*|r_A6d+H@M)LmthmHf^2+FbaP<u6eTAA?kjs2uioio?In~?Hno#!NF!4GP1Pi)1UD+&%&V~l<CnE%;#HYXse75|9cbSS^pzCz?2GPfL?T9y%A4dn1s)4uL>*5A?X0|}xP&i<8^YQzI$3TbT<WfqR5x{Z)ty(XSaMhbSpmDAQ)}Biv|tY1>Q?7V4({~{$YHwLS#hHdY^DU>*O<rUP4t+q=*L;8)8Em(agsfNTeJHZYhK0c*>5V`$q)3{Ite|9!Jsmat2+h8?)y-*NGC`MgDc`}qwW$&gM*Q7VB)^Ved@H)p=3-Q;9A}Sy`B5x!jK)9K>N0_+*4@ieB7b-j8l{hk7(5c9H^TN=I1$M-uQPJ_xywI_?tKUFZp(VgvpbMyV%BQZKzDTz+LOhynpSs+{`@?vPV_j6wWB=FpceBI=HvI-AD~K$jM~ckxdHl$AyHE!5lA^yv0~{%j;yW)rOSQ;2Ar>?E{Ej7lpcY(9KM=+EKO7?_k*&4wL7BsB(nar%AdV-=PnpJtr;Hys;a|vO(E^)y5eka#MYoJ8hS@*Of|px8{xgPp!LMj49Ot9wOe2^$@3*DJk$B9_QRY90xUc2i`)@-iEs0Mz?4Ee?#wC&m26)`Asx#&YxlF6E(z-<NqVK;rlE@;a7@h$DwZd7F+Jye_5ZJnLWy&W?B$6`zze@Ez~R??d(ys!N#HOio?3L0jWKKmUkO>&>CushIV{WvV9n7zu=y~zD~xJ!Bb(#6XA1}x4DNnxcB~9Q`{6R!zD;=i+07iR&nOA$?Prf(2JIqozhfOqM6sk(_N^&wwC^v0V?NhLUxd+-VSKA<vb`_-ES{e?G(?{*In;sq9Jq5(IoZ0_}*;NrJPZR$S1ha5T6Nd9G)|6c?Lw>k7!93&;Q~X+XB1<G&^#0tR6!SrzvmbuyGoJnN%vc#xAgrf7iW>T#Sa%m%!)hZh)68BS7cqMuYVpgXIo`d4u6nZZGh-<_T&mw`G^t-LSN#hHl<j&r<1B6O?5;ZrOY3><Z>R2#>pguqPP~r->?&v;|;jypbMU{$%0NYsP)xESE0kQqHnM`qGJpd;+V@-lO<QYOQ=HA(X^j|7^LD+xuRVQx5VKIUYB+;_d$VpobpD0C4x#oywVcbF=@me3s_md&h*K2?_@en&X{^<zJkHshDR(=3D~y(ZT!P9Jkl9_J}ucPD||IVW%4g>~v#K4?Er18^lgGR<YRW##)@#!FgB#S7Wt}{cfztX%*X%_pCb6emAWjvHBkl>XU(WWiF^v8dA+MUPW%=R7uAg(8;eeH^)3a!6K(E965|P@3dy3z9P7PrGT;|vW_-6DDAu+PR2?yn_o>xRi_d*%sX13r?hHxMH8p;?LrQ6k>6B~Kbylf{zrGCi3Zw`W;5h1mQzho`PPiLF92Jj9x^!BiO^1zfwWMkokqTCMV^MTOMV%H{=!fnk$}-Cw@|TZW~_p_l45vwfL72VX&K@cNvp6|FOdhqIj6TZTJYN%SMl2#Blv9%deLPb-to8>tN1xs#c$Fc#a`QP?RVH|JA#)0zQR7*Ufw}F#jkCgr(JL{jb7Ujw~@Smd}D7*JVmc<h^Mi8^|AQ1_(T?nKhv8Vcn=6~ZpcE~F_H7+d|Puvh4})e`d=a6VGP~S@vKUqQt{qGo~;O`9zm)z^fX&9sA;xJTR+<%{vBhRh~HbG?sSGI+da-{K{i2Owg+qv+sCnKk!_jdNvK@g(@-y)>RISDu!Y&-vFF=fad=FX+`#J(8%@(@+ZNkaHtl7#6Kb#RfO@&%2=q~Y)uDzUzvB?WD#o5@O~cT3FMiVr+OzFlmC9$>*8C2rwhfp9sx0X1YDZ5}_Ur5e?7LVEQILK|K#vPjlUYx8tTdE;hJB8G7Jld0=L0?u^&rFN@dkzQyIB1$SHD)1p;p*eDbqUp8}|M7-`iiu?;G}aO!b!i9hJ}hruxt{?P7S`R0r)}+K)S&hO*ZNO!dElzwPIhNkT`lGU`9wksG3lp*lJW)o(ZCtgmCB<E9Wb%rPqHJLt<9#=lb?3msL70}}^2<_4+R(4RZ*b36nXP`e$UIyQtV=VsHi1$rw?3t26NdJ=84n%$N;Uc~Qu^6lKrVKyPnHywXxwVmVNp;9q4sZXJ+ondv#ankx#XXEfeeap}n>cgVk&gQJ*ovF@Ds3KN*3es<hv$L~bkQ&5#P~t%R_F$V{Y)7`0&M_8jo*42wtzn#px>fz&<6P!^0D6(B9%i_V)f!VhZ81L!z0p)JJ6{3Z?A+qqnm7=<o{#wZV|4k2e-N2{^uog<{My4{eqU!EyAD_8-hhh@Gs9I3iDy}aJ;CN%{CNFX+^NhIwnCXH>@Dnb7~9;(a5($_hEt!WZ1CQac#6$K89qtzh+i0HhEMouZ}<hW*IuNs+8!Qf{=o1B_A{SD%~xhheI%O)a*6}lb)d2#*YRxLYe3HVBsM>-QpB#aSk30=IBZwL%yq@7;AE0))-bGMKUExaZ?@^pHr+V&tJtQSvLQc@vCRT@UEt4U*q<TBew@~@tMWtjb1%F8lx^<i)VV~`DA5Qbb;HbXEZdCbw8pYc9@}i>n$P2Q&tv;fjPj~d_h(3<u4S9q{=o#5xj#d4rI$m6zLViLb}eV0<?N?i+2E~Y!Dj~|m*FTb%XBu6^Ir?tgUvlSR41dBlud7Xr<2=v1;vbWe#6|G_w}g;+y>;Z)hf>Z3@L}>REpG&6>Q(%fNambRJLIABmSX)%h|k)q46fxFS)<{lFgeq-9NIchhYSlH$s^y<``w}&AoasL$a^sIv=ijJJm@U+wV6Z+m|ss#x^yEnPDp1q;j08ss<=mPcas(Ky2oWtNB8jaWy}P85GUlE;i%Zgc%pTX7(DtW_Ez*S7&K{1ryD$Zo~ZQF)@eu2=FE~&9Z*Xv#ek6EbCd!vJQ%u#OIi0eaN${M4n}p@ht17^mdtiST3~nv?bdL0ZI4dU+Y&-TRL>Eaw!Jv2;Ggp``QNDhS^5h{%*SodMb1k^g`Qg+gt_jvpodU2HR5GleU%k-C$d7dl7Iwn>X3sgnyrHyX{jbpMpLGN$s%h=I_q|tCihJ#|pr2Z9aRL-HlhP;_a#SOo!K=hxe<XU@Eb9w)e32a(Eqyr0r)(<87-N{BE{Sv#+s_VYS&l2)Yt_jC~^DE9`o!{Z9Km_J{2cKtF9?WM2kosLl3g5%y*L2GlF|jeuM5PS#fY`}A5CQaE5gg4B+}RKsa&4m<J@;fMho;<(Py7Rn1fgteivq4U|))=|d34ATI%>#BTpbzIGE1Jw5jXQ5-9v!i3OV}@gv^Crg}$9(5a_<a!iQ8M9og<~=Fa%cmtV*NVQ^9)~itaJQcnQ9&HINor4$f_3VErtR0p<@^OFigkUZa>3=jxUXGr_(vr>2#cTN|@4}QO;ba$C(UMuCvft?Cc2FZq9+up3c574TK)%9EDs?byhhaa?W<ng}M(WDAy6^O6NjAXj0Bi&KCh+R9`EdO97u$=GD#@o$J}W!MTC`zUlnCbGvi5a|iTp=eN$!ou4wScAj*88-CJM)dZbBSD34_E7j$8mEhOy$^-1IAlWx}#q)0_?25?Fy$+E4_HgxTmhFyl^>Yn!Rl3HwCc37%Zgt)1y2l;idI0)>>tWX-*D}}B?g)Hs4*%A*#<h{v8rQS<+Kk_q@%0K!8(o{-cGniyR@eJbJK=w?>i~y4!tki8#&woVN@;F8V2nG_o$vO#vjGRVuXeX}4{?{l)Rn)k0~`RG5$<*FN8RJx&$}1HM0y?DOa`2x%(L9P+;dpZcRz^l#qQ<G-*Wc~_bP-nzJBk1-Tj99E%!U_58->4`@H+0dq2Z30gt<D-RHw)cyhQCItn^D+yk9Xx><I3xA0tOLluS>19pU78a_L`XZXVKxoqkSxHNnqL;4;TJ}Ues)>Ff)@I5#DK6ZHsA?Wu_s3*hMhi?d98NNFFMK*1M-QUBvN3V~`jVX+-jXqB%=;Rnrj5B;kOcYvvclf8_pBsGu>RVFHvZHGeA~(iEqmI6m;Sz=$89v5v3&YtAw-S__*t{Gg)(SGq6%-bb{LG`Uaya{0%y1>gypm&E$uX}o><NY~F(A9nWH^~!XL3A!3^V%~0*)<$dngsQAI>ok=R6PRn1^!=!#U5xIX}~s&*cQ!{1n4Z24w%&vU#WhIiA%V^J;co%{ISa*M1CFbIeary4nj0Ze;ivL!_?#ihOE+VE6*1uDya20gTEVXAH+PpHrF7HuK3we^~jam*0P{%t%YO>tSSOo7Xw)UJkpL^R|~;VFK5ZQLZQ0bt(4c$-I#vrSc4?vY%oTPb;5PGfx=hV)z`_=W`tDIS%z4*XMIw>aNPqQic@vIZmDPFK*+W(4WoEGhD;4iv3q{Y*id{701?_?R&F*Z}!=nUAwW(RczDEuwnCK3>R<?7jW1G>~jI<Z~@1;R{7b=kaD<yZGOt|UbeZH^E{AqJCI@nr2aNg*;AaisS+(=NO>5+DUM*95z6K<hFcg?>Qx+SgaJ9N(Hv?t`y9=oMynq94~8FdKeVy=2%C%8ydSV5IC99QkZq{v?;$JzJi>4nx1fz%(91n}55pr2DTZs=^;&Y(|H<%e_EXNOmvidn?5CVVm2>Ll9JZX}FIWC4{vHe^+l*rKC=NA>V;iOHDeNe`>q?Mf&Q(4UoAw;|iZD|IpAew_62spx{D|#8WO#&airBoB;eNIuELd$oiW89RH&QBa{Vl_vab0=Yyqe~+oYqDoUHu8z?Bf_#kd27c|4cJ@GRqiBSH@6mFjJnZ8IJVR+qvVoEaS+JK8i7D9J`L=Qcq@c1=m9b*J=g(ui*OZ&$ZN_&E4651>00`UG?R9zK&zKPT3oNytFD{`{@dj>vWEJI+aT-WBdMG-jfsxkZSKF*U3q)^OIalC)sBd!w8Nif>Vj$JVY4w9O`xXGon{|1;hDFuc!`RA$w5Ke=z)z>FVPQsa)4{4A*na*DISn?DGgiN~MxZI-L9SaOLXdHX`$W_OqX3-p^&+&#wD9hW#9>O!+52W$dRN+a$A}WR549<4I=MWTPhlnky5%8?8+64*DYA+a^wO4LoAc;fweyn_(UD9(JF1V$U}doRyzphnl#rTZ2b3AMbk-Uu0kAh#UZJ=f&V>CNAX>%zHRdd=9R|o562*Qk%g%hIcT(@txo_F3=tZWgM#gkGv5)gDaUsaI^N7SOoPnt7Yo9PCYALR%(rDx^(plaZZYj48NP&0v^j?^*-LI-7AiW1JJ?hs70NHs$pnR*u1xYFBKyrpo3N7_fp<qh4FJIW7P(x&@VCE#A8Aw!;uV`x=S9b<wFb~V7QIKf)Dd^+GS!`!LhaH9-7B6i{VXd-;3dmDn+s%%w`Tnxr3P~r7h5Nwe64wiqi-5Ux{;(7(l$#3BR5AjKog;T6=}}5{ea%0EZKFx&rLua~0#=?vU`HXDYmiWLj7ZSeI@Dui#U0ijH@_^<2FrUh~E&3*ylYS>$pQ^f1_c$oLk<r<oM<UgY1-?}fYhTqc6^m<$fK;J3hS>U=#lNTcp}-=UC8LnlNr&{Qw&{iS5j`xk}0D^ZBuoIpyFQ_2LKi1%<CerFsvPGIZMU3$141(#?&R`=*}dc2;Zr|Ic>hMuKo>p6NSy_?=czgq95SLprqLHZEA67+vG;=mpy?d$y8^?>gfZp8mFJ;Y*W4twr9;~DD;74%}ysE5{zIqPo)e{H4KPa6bPiT$IA+BCL%1?nE{0nqb@`IgQizLWDTIB#Eu3&ldCMIny|g*<u{@>o*HqeUT)NrgPy7!Ph`vN^(VKie;1xRK#fhL17a%5XWu*$ipkKVG>;neW&aBDXrfWAEX2>^=N~y~ljD-r#1I6DG{ORg0Q&^OW(-@#A2O4pXnvyVwuEN)H-Pi_^xoSlNVutNTlRO;{NBdpqJRLQRc9jVw~P5e4u?Fi)~^E=qT4c3WI#nJ)CQa-IDMi@nwV)fW4m7W;gQ{Rf7<?5NzhbQTP3$rw1E`Kt|VrII!W$Nt;6P4<jjA!rt3Lry=yShEZ1Q|WNmiBINrrh=r6`qkMchVMoMY$WGn2vZ<yNR7F&1)qOw%o%Egd_aY?QAptX1pcne+bFF7ww?7ZdRP4_P=oHE2j!p$*XTX<Ynd+eW6CfXv|*?|OurEnVz@p+AIWrLj6PN$r;jHpr(drR&~MNO>euPL^}c!^;_x=>B?0x4q-SVxM0YeVXe>^~nG-w%G_tjpiCXIjx@FE|aHq@(n%NPp(hsdpJE_ay>PF7vwN#?$plm1;C>!bobPl(l^c14by3;hd*~GM8$EX5&7-_o2&^MdnC@xFfNgQ_qpwtsN?qm){oC;C6q2p!uRCaGc?v!Jb+D3!U#&fEHk~o=DpIU7f^-+|z&MgmT`~$%CKLXtLleHNr<s972dl0Aci?!w0hhGKm`gQOZ&9?+;Hb-{9hTUttTYOZU5a(oI)N79&cY@awluH@X4)rs*kpqbP5rF7(61)0jvzE-_A@T_bpW?85k09CW_lq+ypJ6}01qKm3Y-ynZ#H9}kP*-!MTr*`{XB`03(56z4xA<tsK8o2#d-hSnK7d8&C9&`ssIg>q3j%E?e@^vAB@~Cb9)GK8{|^fdL?H',
    'RSPModern': 'c-q9h2Y6FQ);B&gvMqO8$dYVJF0!g6S+*oga__x2uuZc8W5CAr1Pp-yfrJ(yA!U=0Mtbj^-4L=VWRq-`^xYIf8c7yN&ytO$@66n*E6Fw_@B4qg@1H!wz5d;qGiT16Idi58VT4dD+K5D`zqYEnruO=#2814e5+NK}+t%7S^=(px&=Y?}=)$(z&Z!lOe<c(l>`p)^WJ7Cbw!Q11Rs?Yu0+s%GBXgFmy85e25sG^cA#v=2IV+a|9uM>$glG7I#iN70cdhsap_CsHy7HZc^XCj0n}4Z<Z~uniS_nY+V-b6So)-SrE*x34=HTrwt%JW`1}5VdFP%5%=lnOGMo4}F=tqvsS+h)Z1$r31*FpUBC38mR7iY}ekI*BpB1HbWZ0X8X-W!n}^509pBU;u7gq9Y!uIP&^`UypefDS?*{EY6U&o65pzQtSM`6cwhkYxBX3=zcr2kAsFdqWWleZ^ZaHZ}A?E}j2B(H0hG3+jbb-6)jh<o_=O{th9#@m~0X$PUs2SR?nuvymN_1xCIJp;mbK@<vme%G1#yl%9SM$3w_e`~sxgN52s{Imk*TB8|vMPI~|Q|2%xfJwpusK+d4qz96~}DcLgyO<~yU$a2>39m=IoQ30AA`U)55yAY~SnDBlIDY<vZ?=(_}wm|$AE)KZ?^7+3RE<$#AI`9wP4+C+L4a%?vsaRNta>#nXX}H{bToeN3I$MZ`bT!^%>|F=%%e~)=OhB&`MX)Cq3IpC*z@<R@C~AZ!1n>6{j`86(zz75}gdQ$<--oA(i-)E_XvNzBpN^sd8^c{FoWyy5U_l1qeV{!)9O0kcXm-d5dp43ekgl7<f&-Lc1OGn9J0^Mtcn%05M^FzfLuh_*nI;5__jt&B{yh^d67U9))0fCfpF(IxSwVmQUk;$F^0R#l8HVrgK-u{q+6nF89gc6&a`^Ty!2eM2ddPW5^GAb7gnGzyur`y0X#wx|gO2j=A{o>L4RY^)g!lhxNIy%MEN%}<7>|+np&ei8{f<7tR!n1mLkL-elxGX%F%%($E4{y*HT*f?oyyerel^NGXXt}^`u{12KJf>rtB#=X46DBmQjPRy4ZZyHf!_)DBYntW2rt0<Y@{Yj;Q9YLq<Bw~45Y@(Q4|g2alp<Nq!5=r4?##oapXRb!_y!S`n=D36rL9D>HQJj8#o+wU^Oa-K%d1}4fam${e}-$0~Q6(Gh7_+-{7g?;-C-+CGh?Wgbzs_d^dP+2?|raPl2uPfKW`<LB8BO7tTY?^y$l&Q~;fJ6vzGTJ<6VUux}0U_h&$#;wN!El4F<mR7eWy2n@cmkZ)PpIwlLEw<f{2f~@{;g>C=Kbi0r-B$Mf1$0R{d?m>EdE69TjS=<x)F7EGE2&H^T#s@(UL`e3B!@WR*%J@#G_j^z*dj^LP;r(vzN$x@||DVERX9<5KZ3WmuK8UUcdwq^Tioq88LWTGAS;Nk8e>Z_n(Psk4{v3hRRn{gxBv*i3_JMr<1a0?r=J%xHY_P9U;G4)%A@zf3pUm1ft=F581+NExp@s!a?m!u!^D$&4wAp@04>|$wiTHlh41qr75G3dkZ$U^LYUYDH=sS!=uoQgYACVD)iGLcwH!xBj7$4OjmuhJDDpZ79A>4%G$xBFqS9*^_cn@uZ^p^phO~{R5WJ0}r`ouF(7oG`utN?rkl7O#18-fHzBSr|myi7#FLMpBW|Ed<A*P}f20m{S6z4wPiLfH;OUve#^^P)siGT3wo_!eZKvSRY0cKRTcpZ4L@CSQh9$v>cfYC+|Em>2LK7+mbxiYlmlMKh5aO0oySW(Ze67=dshgwOfsAcWNrV0?x?hOiyN^-xj^A9o}m%@cfB17Y2`aN)S{7YNx9>;c$U5dI6{SD>E=&sv_3Zy`Ja!2w|u!dwV$p0_}n>&Edk^1mzF1RCSZ8JJ&SxrcwJ%#V*N^H+R1Kj+iV<jY0Ve!#z9!IytC&to7TzC1pGa65#H`S2$QmqWObd&d?SH|~Kj2;n^l7eaUh!VZjK%+Z6*RPXo^B#g~b0{n~FGb9Y^0@a{07>9-d@A+s0x))!Bci}7W&G>eF7k&!=MAC_dIEb5+kXBKMC`Kd|$wW#~x=53HUFr>~XVMeWlhRYtGt%|x_jtW*^qGSSVAy&;z8LSuSK(WM&b{~${tw9@dZ1H4%0);NCW;g2AfR(ox->m8UFD}kMuW%Ho=5%f-dly&DPRwxQ8@6Ajt@Y1_V^1B?mT|O@meTl4b!KuF(LPoC&^#QKY{KC<Y!U8=s^+86Np|B9TlAt{TwiI2Z@AQgL5W-Auo_m$*bf$5hh=f&&b>49r8Ew6M2sOgB&8Sk;CM90;62=D|v~00l8|x7C2BPnvWKuRcJlfk}J@4=uUJWItbeEHOy}Of<-tE=U^8u#$~vfyiZ;y|0G`WmgoXJ6|ctYL3Wqphwvl#FZgBrPy8|d690tH5HYbrT{uY@X(l~nHCanGlda@(@-8_^-Xmk=S@I$|O@1KXk{`(_@|9>E`I_8FJ|-UWjc5b;H~EbmB!3pI7a?+j91&eeo*_4pW8^82&C}#%BnKUdL}?&VCDdXT>Oxhh9<_r#ybv^W3#vd*qt~HrA4bQ}5%LTA2&dwBoPZU$9DPL^@erPdXXBN4K3;}b;f?qfybu2g--M6iSMY22@AxtjN)#lVL=hvILjD8VFi3jIOwva#CU)=~lJE!;;cn=`mmo9VfU@ysl!Gq<>v$n@;Y(0H-hsNIXQ{?lK#zShnvU;6HTX)j7(aoA@MCBRehQ7?C($T=9-W7uMSJkOXeWLfZNz^=yYM^cVtfQ`!0)5W@rUSYd>ns<uE!_P&G;m`5r2aY;8W-hu=5Y#U(v(ZgC4}c;s2s%NEoy#HF}mrpm#_b`ix|ulf;EilRR{axY2(|IU0lB>o>64zmiHEM%r*FX~iL=1!s{}*hrS)DP%gd(v=vzTWlgLa2~k;SCC6^C2k@6a67pQw~{MJ6JCe(C=*|RK14RW1(l#8@Mm^|-I#-BpatY}v=rOWrD!+027ivf#$UlK)#Kp5Jcr&ON$3Qz;RYN{rr}teP8LF|ci>vG3wM!gpal%z2gw0)3%Qxxik#rJ?nV32ZTLHMKYD@?6oF@<P54!Gh(uy3nSoVg04I`uoJ{6oC7FlsgZY6$B*TkP20kCH0RL(jKaQ@#pP+vcE&71y&^-JA{s85oGQ0;Z!jGcI2u3RK-PQO!^f57@csv08^J3J7Z$#7ZZRjHWI@qVT(91-E-X-biTau4{B*j=xW@7_ciaewihm#Jp68{;k#?PUr(4UC~N$~<yi?2ej5GneUn9<+B19_Fma6Q?LQeoa~E4l$kpk?@J=#M4X3BBpvXdnIveM555&!iMLlD(n`QIsfNBnQhQ6^TVelqO0L#fl^_Hcf#(U5nQs9Ug_gcrCI*|6hQ2g3quEe1%J)&))`p_;%C_{$CIH>5ceW)Q|5)b@*yDh#yAF@iS;0%*9=RUqoy1U(p(T7@dy~p}qJ$v=zUBuEfXCpYW&XTKomN1)oN@;&0LI_<M8{{x`Y{|BUX&zo2{Yf6yb~7d#5a`biRk9>Qbj6OxIJ6BGI;(V+KXT=WIWMqiQ~^c^Wc-;+Z011Um3krL!3br_L)bcR%*|B@<<Ndt}~T{wzN#WAECi%C09B6DyyIUmc&ENms`;Y_j|=aNxuCu?vK*@)d_9nL4~aRJ$Y3(1AJlx)Ez<RV-}w&ON(CGH?s<4*D?{1WLTo5&u#6#sw{V76C*hr#dbLos*`_|J1;OfwJWk@~@J?m=NNrz8g7DI9#KP~3|;@c}dy{PaHXwHxp?;JfWdE#M=y;u}yCz7B22Z=y@^KhSGLj{Xi~y5~tWdV$2E7fBp?iNvG7k{I+4l8oLYD)bgfL2r{(bd)G@3Ym}7$O5b;i?D_aV=Y;Xbz}r*kRe<{cH(NX1J{vDaTEAci1mLt(8B6a4_N6nVB`LTZbc8m%<3Cp-M+;LN8?0n#JOOf+we@hkXf`{V9##F58}7+F%nG@iI#Med1NW=TR@jIqG_VJq9vkH(KgW)qMJlthGc})gmi?=4OtR08nQKHZ^-_TJ423#oC-M;stPrR=7m;<&J0}`x+-*I=+4k<LvIg#JoIqr(a__e--nT~*s$a<eV9G0B&;E9TG-sM6=9phc89$kc1oNft`fJ3XNa#8-y(iMd`$dvI0@H=&ki37KR<kP`0ns)!fy-zE+Qks8nGnev53D%oR0W!q&TuHvMI7Bav*Y9<OPujBJYoUI`YNHqmds)ejWL1R9MuMsMIJ^lq;$tsyS+L)P+$yqpps6H0n^)XVGENQ=(I&Gozi+v!jQiN29k!Ulx5w^dr&FM!ypMPW18U?_)?zY)n#2eoS>td(5nut77htc{=9Bn4>Wt#e5a>Q!I{+i7kw6jO~scjolLaQ0zBxj=0je#<=ddzPRDIb#Xi6u8X@T?wPok;@*t=H12eqH$Ey}5wD3qFMd<}rSaFq-xmL1{K5E_<KK$^EdEDHi)6ZFx8xehosvf+&r9Bvd^$xjrDRIOlxb7;O?gThA)PM0M7mFUqx5d+<I=;@*QFmxzn1=-U`iNHSe<Z5!oGxC67ElUI^l(ce<XaEa8l-$)yev0i)E{27s+<Z?vy<$J0$x|_N{!1JV#z6pCccUkIJ{oFOy#{zf1m<`~~^j^3UZzDX=0&k)+TmoQi72RK<M7D#b>{F2$b|cPhS2Oi#2Vx)W;?I};Zr-k$hy;zx;JC84DBBui3WQdLr0(#)iVNjs9RN;;7A=cFS^Zzp|{bTa8oa%i$S*_~XOyfpc;<o(HyB|n$^TJrnJpC^BpJf=)h&QK02mn%0a_b6{r-m82@`J(b4%45pYN{=c=rBWGGc2&8mN!6oTpjx3?uiB>Cr@B#fx9Ty~A=Rs@cT*}-T2iK`T%B?t<^GhXQ#`2^smoI@NWCQW^3<DB?@4_;^-P*AZ6s|pZA;qTwEby!q&<@MY`Q2tE<G)McKS8xx28Xk{&e~a>2IcglzuY(j5=JcQ0vuBb(y+RJxx7VJ)&NtzDT`WeZBhLjIfM`jHwxOG8Sdrn(;u!r<!n0f~HS1q&ZKsQL|HXmF8y68=8M<v$V^!S85MwU)8>+Q|b&lhptrDsO#3v(=FAl(_Nz5r@K*ikM0TGOS*S;pXyHQ{;L=3<@yZ0U0<W`(2wXx^;`9i>)+OYqCctsk0HdMF?1RF4T}wH40jn08eTHIY53Uijo}xg*r+gO8lA>6<67gz#><U27!Mm?Grnj1)OgzXYi4MsBvX}X$!yP@mANqUy3E%y-^=_o^Hk;;Q@BZC(wm&7DpRXzx@nPVmFXhW9@Dj^+f3h^#>^4s1aq2sm-%Y*0rP$4gXX_kQY=P`!%}W(vdpjySw=0-X6dr#W{qU6$$H5eYOS#Du-;~U(E5z^CF@b^ht{vG|H&3*YqP7fFUsDXeSP+w*-vC2&VDWXz3fl3PiK2_s&f|PY|nW(=g&DW=e(8kan3h6zt}`Jx2@l{)wb7mo$YqpL$*KLUbekyJ8nB=8?#5-m3D*OZZEdi+k5N_?W^q<+po0WWWUG$xcvqDKkOgazqJ4CAP$*B?XWl+9o>$3j-`%uj!PW-95*`t;yB`X%Q2Q4o-55w&CSep=9cBI%DpgmNA8umFXX<F`&I6bxn5_aQ|44Vvz$%N9_KvgQs;%voz54X-@D>ni7u_n;+o~!@A{kTN4MVXau2xoxgT&J%QNPc=IzaUFYk1IVt#G@-27$voANKuza{_P{KxYD!v23N|GWILf{22o0#`v-!R~@11s@muw@_DDSJ+)RSa?C<<%KsC-d*^3;o-s$3V$xL6wN7GQFKw!o}%lDo+^5`=+mOpMc(4LVr6k=v90*-VsDAEWOK=9r6r}yO4pZOR{Bzzs%)U_{<8PWNx7^%qr9Meuza+9SNTolPnUmE{#`|AMNGwlic2f5skp7;p^86Oyj5|m;#9@2mEuZiWm=`9vaGVBa-ecq<<80{D!;ChRHam9RynK6t6Hk2R}EIJsJf!+rm9D)4psfL>X+(-YE^Y!b$N9|^<eeR>IbTytbU>T&FbUTr>cLg39XUTq|{{AIBUvl8fv<025OeqY^b@U=8Br@YwoUjq~=h~Yc=oGd|dPInlrUwwbEKuZDy^#wzRgXwzqb$c4_UJ+8b-{t$nKY#oE8ueo*^W?a#H|x~RH@x|BLyowd$gS60_tH=}N-Zd2V&buZR^Soclcf9fOaRrT)rS@lEpJL?~+f4=_h`qK>w4eEx1hT4YKhVF*Gh6N2v8?I>B-|%F^H*92Rgnu+J=O992gjPz_5}jJ2Hsb$!rs5f%+sMJOsv7V(h!@81<a>xGMo|cyJ_pu7aJ$utP+YhX7j5%=m+SdHN`u#GXd1G5Z2N)1L9drfC)yCEXCqIsC<-;8s|0+TfJ*_tNx;A5af4_njSt@!gU6tv-@W#LbOw<aHT?F{A4os!OV7T0CwyN4-y?kAL&7I~Uk2Z8laxmiR31MbAB4Xs&>QiU2Zy5Xh4O5eP@dmQKkQ4-zJD~~`wH|fIw5@jZNhh29^E8-tAp|#6>t)SpBCsX0(=jAUk>yf!uLHwI<YSuEhjk`i2wG|B=m+L{?!xc`T2_o;^R>PPlGY)E&<;v;F_TLeFCl&_)>`?0{F7vpJ0~37yoYpo&fQ$5cESX;4&ZX`6Z})5dXK^kqGENO-_OIXuF9U-*OxnTF(Wz=pxT)yXV_DHC~_LS%VkM_FT&v(fYBA?wB>}q^Rz<CnuCFOw<M2GeRgT`Vrb?7>wViz&M`fAk(;M1~RckErZr9!|)!8uiCu4)w8!C1b11m*K-lx=^4U!COJ5gH#Q1w^#HtiQb(|Lc$hE0=tm~^bgtcEL5_g;3AmEtU`J*Hcdr5;5|{&_cEm21C4_}(+;%yA(HI<dmorzd(KvlCvvJ*qExFx}DTTA$JGTAvXnjjd{RfAu>g%hXBnRhp=Czu&=8od&1A{rvT-*Gd99s^|4Y6F9c4>GmYNcGE*`QsoGU*FAv?3AAW+2f<;3^ilh1t1Iy}pDvKt35^VRD7^4{$k8t0ktX6~)DAnsBLNDz4>tE}BJoezU&0x&A|rXS`V3Grh^WB-NIe<mos^3A|lFoGO9ScYxC=P_mDi{F0D)G70LO4h3*7R!rb=1t-Z|Y2j?wj!QgMyOUpjIk}TD_rY^j4Gp|NTQarg&Z6lHZk!1dNcpy0r*p0qcmi$m)t!vx3n~+k1<QLjv3k0=8ajR9wp|yKgM*%Uo7-udKX>861wg^#{TW6=FVb1(>I^G!=7N~*a)ns0*JQ*JSwbrO>2fQ=!tjB%?ep{U2Di0O+imO8&vv_KRO)n<Gu-ak`Yzk<Navg_EiGH-I139}Gc&an(_OCV71~TwTYeG9j^!fS5Tb`!Hm)yO#%g~&E)j4Q<tmKB!$js~$cGBC^%Ok^t@t2(kARCQ4tk&K{aI8e>V%m{m^&;t(2_&3!@^|voN^$CR%X>rx2P34>7H-ew-4m!&)?oYbx#fziEBocPFFR<MMaXchqROS{3auj%!!Q9q>Oc)T|&T(1+2}JU~NQ5hhV}C?94g2xEpWm_iVcQoK;do%}>!ea|Qho#e)7s@*2cxEZ3Z<BC*zPUvY1L|Gg_7yt`#pY3Zt#yUD?x{X>hc?^#l`xUPP<2yv}D^g(hEWK35C#JE{xM*`03gyIGcr}ZqF&b5A;KeJU1zWy6|tHAi;@i398g;De72B5TtTYh^RaF|CHC31KqjXiKT5oqrbVv7aZ_8=-^pyIPQhndAmLfT0!&IH+vw=p)Kq*_;&mac5Qd%S6xC^v6c5HCvL<sIHu2bO=}Mgp}3ZItW<4x?#p&B@R^b6pMxc=_P^Ih??!EJ2R#7hb-7%W=<KlIpqt=+WlpmX!<U4&SwStZMLsJe#A8uahi)U6IRS4;B*e6TZ6Qa8_5z?E55A=6jD}pLe;^*KIk~ve|rBHOzV{fB(d#V0B)}+XA~!7XaTT;8MVEnk2r&7ay#_Fyp6^vk`XWLj@{&ik^d3d_dmMGheNe_qFW2@A_}*t5MAh$cv?8nn!ytKRxOL+Ib%^uuK!_4*Te`?;lP0z5+c<eL(*EZxg;RgPBv^B;`>D<vS|iBnaOl;9^0R_Mq~ya!f)$B8bkT0-gr8b(er|6>v>Z{5}C!2I3(^DBp5H?%CLSj_<=Lm-`O2y*Yqy3#>xWy`FZk`4^KHkd5|gdfHH24h4JR4XTyUb`1@NZ{hTf@8^~bURv*-=?cwlvsl~a=apaN(xucjYfV*|<;Az%n^mQqKD%yhmMQ1*NLOD`UaLu+)0%Cs%T}bR7Q`pUBxLE#mO;5yZ7<ZM&(mhoks7ooSpDJK$Q;^UA&4N5vauiVF3)D{UG2FA&l<tUM?A}i5%zuv{7ax$PJ_N6LvL`)DR%~u9*W`X4uEH=JeI67wWSyoR)yAyL$G5;p}9q+S7ghiCRGU57u7~8lV?tmWM<>inqG@CdDaw3tWN8BuB6Q(p(~5Cq1PE^y$<tnX}@C#Xv4elx>=r!cl%p1>r!eaYtLJScG$(YLwAryb%93Ja{h)W6iQ~{{SC-P?PmR23H*`E)r;6bt0@&ayjX&-X}x%^i_9PU!IV)l&FP$0lCCT7aTr>vl`ZNSBZckT23)RrTOwU^FK$a8EX<oxrpYMlamPD)%C%Fpsvfm18M?sc){Ex2C|@d&Y!mPmMs7pG-&Dit-^{v*LBn7b7Vti(v$OyWa)=F#U4@J@wmyw%pSQ83c+GT!>m&S~XL<BTwNpE~n=4istXY>w77r8_&2;Ebbq~8w_2uU{3iRoNS~KD;=Pbw}l<sHdET_n4H={6o85w&BM=x38lkqIpZs+suGn@J_-s4^;8DV`Ec%ij!Idn{n5Xemmv{EyYbJ8h2TU+1Tc-B*MBf>T5<R2qr*A=v768tU@C(J)O#5_RV@A-gkgT#Sv>)1Y+m$zU?NADh6M`mBXdp31?X6EJ2u{5|ZdwJbD!4)jXYs)lHm%}-|QmZ!1v1Ij1a2Vo!vO~<SEadxu6@ssJh*|H2d>^oa+3oT1B|-81c)WlkS|%O`|6$0V>mDJtn8pU(xA2}Im4N+^$RNO3l>NRuhM2#Yn4SJRf;rvl_ZC~gig}MgtrtMeWPpA^jv>tH2yPxBGTC9RyEIR0Z#Eek%M^p^zLmuVLsM;<{E|HFE%xectu{L&(~&H*WK?CBq^t6}@@-W%gVC<JPLN2SAQ5GNL=?PEWd5E+XrmDSzGhV7;r??f$NT;L8zopwOa8rgA1R0YVQ)sQp+rOrE*2ZyU?PG<z<Fe1gNwezlJKxacdafp)>!t2ugR)2C)thZ)8;ucvqzS@+85YLhAKi^*3?YB?%k2au{uYES!;-lR1c}5)3eoynMqT0$^9v&M0=~n)!~j;NmJTODu&t|%u4d3ED>+PB@UQvbFkJ*8a9tzzBvkC$cFt8ux05|dRhS5w8$l-i3?7pqba*KkL`n$8^-PtWeKUxBO^!p`+57xjW$>DEn(4b9}DB?4FWDfi=f6rP$Be$9FNJcuA0H+7b^4}Y*6TSh?&F;0nGm`Ia{iTS4&e8lT_y9>R4A+!)jl7K8uPh3=dC;kDD@>7n+@JaeO9}a1u`9DJKFxD&Qmt-y`5+A1=%Q2srpqY;22;u@ZrGbVz1zrkR7iY6P8K3wS)N22$JXD<Q-IWx(*jwT+u{Y*~w((`IaL-tKvHb7ZD^ero!>LFjAOE!tC$tMMk!g|rNfpltJ58P;=l$h(rwm3$9)6SG4cE(M&<Q68hGJp$rO`1s@Tcpis71zQ7fHHXuEJ-CR;h{FkwQ{``9{?2-Cj*jBgAM&nb{ti8L@&%J2mrl&5>+#xQjrm|8&gSUehrfOZ$UlOQPe;OI%zxwXH1A?I2gj9rtAK0x_*3YfC1xi$d<~DcdR4Gb$Cq!IXkjAtzIwbr<2`If1XbH;=SizZ=q=;2yK*;MQYE@6nv{x2Lq{2j8T-X(h>Glwm(qSQ8c4MG=e0RiUA*}?Y`>t|=kDvHvs_~kt2}_yjldDD(QvODR*UKA#)og9euwu5;OPmbHGYrEDbav0mJs&0%H`UIl<LfpGkD!-WUj5(XxxN{Mm#wetc9Ft%BPqNFXQX>b=LO+4m)FbJ)A(3G95(s8oVNyG%kmd@Ydxc-Vca@?QaHf!a%dYT3|OmD#lAM_x!!?r_FfK^W!w!a@)0dz2{)7=Upa@(mu~zUt9c$@puK_pEe6^E)bXaa4*Y~$Dx00Mtn>3qqHS9vyt&^HpBHJ%n~p^12}ZKXh#qx#yp#Eh_Twx-K8l~<R^Kw0<YKOxjE^Ql&R9tw6U86hWWX)z?_tj(>wfpRtu8_t9kH-Hsd9b@L|pi^8OqmV|9BSO@%Il-R^uVCM~R#*ZEs9Xi_-fJ$?_%!F#ofHsK{>58{=KF0W5~&YuW0;^@9Te&pA}IK7Uya%O(yhXQbrpxIAFh)v$WySyG=vVl~@K!vu??<vmO)ph*%(agq=O1^zTFCZ!wh43Xd;D5nc9GZRs?62YH4}$0_A^kgC>!2m4I2)_afALdJx*`~i)7}WAL1(k28WDR+W)EX~9?lxZ>u|Cc6?lG2B?mnid!fqcg3>*nP<}>bCX@4>yp}yA%;L;sR_RW@bPowLEi)Mx0?sTu*oP20X8`_YIW!kA3L0oW+(WPx!VA2G3~!Jq*L3x)k!e#do;JE`^YqHb{>@V>>@8NRRlB7nwXGGR%En#W@k5@j?)I)ed^3IO+Dc%{S-?DL6kl?n&6oNK=cZv#y%WfMPL$9IE5|<PHSH6oY4>rO2IrN6`@H*j2?X|Seq18-Z5e#ub|0@j3x9i_*B(C(+Or4+^^o_SrH8!F-$PE4YXtKJFdG%T3EoqRFeY%w3~cBqlV~Kl)Pa)GAwsGeh6n4_>WgNq-@SQ8bLT=^>+GlIL_}!P$kBUboz2(m^~}S6>YFupfv1lS82E8rh?Z&OeVj&$N;r)qcM2LA$g2`~r7e4rw}iX_JkdVe$ATt+FVZrzsdM4x4H+4fo5N%}%l15SkYi-*W}&=W1*vr{V&f>zQ-WGb;%ZlngFGLqN3n!fbsAJO4t4cslqia{xvov=h0|!g-%Kn0h)z2*Ikmi;Ts5|~qQ5j1aU&y9D)1~thCm;f8<!gBfR&9`IcFH(-mwF`-@zU2%nKge-r<~Hq0?1NcRG73=`+$b=c1Mt7>2UvmVVa?ZDp^^)my2hPwEBJ-oOfb#-CzsG$m;Eg7<X|oGZu8SjeUHtJA>^McE7VuPf$W-qv>c-1+q1ff<Vy%`EK6&h9CkwWVfrcWZ0Urkbr01&ixzVB&awP5t76p@!1Z26c(aRGfiR9djxc3>H^c7Y{C|nB(BbOrlh#V+VPSAN7sA0N*CyQowJTB))`?p9OdtjL5>s?PxN(@j-N7<Z(LVHOjBL=CT<x3)mEYI%+XT`5Cu!rymy5)9)Wm_`U)LrYD5&zfJhQ40fpMCgEEhl<%m3lOX)GKyMM?+^Xv+T_xqe?-A08&ysEk@T-H;*{N;@reii?Jbw{E^d1%PG#Kga^69v!8+Nf41da2!F#~NwbQy`Zrn9L1ZS7R;7wqaRm~Jp-M~64X#`jHC*QDKOYcK`10`3W|U`sO{|HW!DrliHFq&do}#_$lSYWm6w3a{|R^)-s1GQBZQ2dOS}3;0ACym1y8yy2IDfN$k-uq&gJX=rQ^m8}A<3BvmXTp5TnpZ*{}hskR+?2@&f<NGk|O0}{YQZXxJMy1RiP;=mBon@dwf?+VN5TBPV8edJ16j!B`JHw-;5$)R-Kz(gzW~yei!CIzPCri?!Wm0?QxVrkRFejzJk&uP4Z_rMky}M@1Vzib-MRJ6=I5Gw|X)C8Y1I-w>Qpd~UUw&CYFCYh>`2e@tSkBu~jn7j17^dTS7q)OqTie_Cr7hP?y0kUZ#Vu`-7kwNR<xg1FV);J}`TJxVCK{CbQD2SfDLTQTZ57f4XhA^jEE8&PG@$mx6TUAB{2tJbecxF-rZX)tS>R?XxG7XBbA-7@-?TKFp$?dn#dmXyOb7NipI2IXUh{r6_VClQvwE&yIK<YM>g$G!mIO@Ga<h$hLOwAlF=(Yv<CZvu#dG&;oIY!7UES7M?-djroz~qw?PvixShTFUd0A1h=ggVX`ijarehrD-$t3wX-y%x|Kj=<o%|7Q_WGS0ZQu3Z>EK<?F^sH-Z!Q6~rUP}{rdvj`c_tZBF#;>o9=QN<)Qlx;9i!*S2oXav4{DbEoqh)>U8IHc^*yc4$X!<2ZOIv{68aDC3X2lkW%9%fqfm{<k0tNg{&7{K)EfD{nd$3PeU0G+|p>pITS38PoJa<ntl)SspzlFIAdnATZt5%nlkXP4<@%To^@s}$)!22uiKj5*1(fN0`!9X2txf@^IymhYIJ$Gw!)5h5j$Lx(Iu3o<xhWv=#+Sg)>kHeeOY)LTRzPY7&i=Vv}<2mwtG(}`=$-not7q1?(rfDJ~_>ttJYy~r(>V$u<1XR4*;85rSRWWVXjjXnD-9tMc_E`K1x#hg(rG<r_Gak>Gl7;|{e3WVAzj=+U6f`mrm-uim<Ale-1FuAr#8wAU*(2a$fr>qV3d1?ioZ`&>{hRkvD!Fl85WTHJI*mZDD~KM%2k$w=>j{!u+PNjits<O7ddKn9Nd)Mr@9(GMBn{Z-4$z>iz?n55YYpX{P+{#UAvKhFo9>RQELo-t%H37z*81MwdTa6e{?ZGqnb`wYS7lmO{q)}Ytl|xk*}C~^OJZhnx<QekG}q<j_vNRj&Q~duP0DnGT$XIAbLaKtg9I1{tOkDJ>oJi@hT$QhJZ=E{o5<|w5S(wxoFttjFrDZZA>9%oT_RSp?<!hi{yVH9C!$HH#S7F>P;65`>^(wku@KuH5S!slI~Xp+H*mNw9XCFP(`qmB{(ry>F6|qo3cYXi#E%OUGO@uwLcs4B>e3Pv`Ke`f^`){*iQ+_@VMgx2g3ZnQ1}(kqsV}=E23gh8ii(wy(J_l6qx0PEys*$h9MP>(4G(zE!@K);HN~YWIzDL#4YBvtRQ1`ZW`uwSPGh4i&^?&qf<EcrCrHN$(z0a9*u!+R<c|^Mk3)Mb7SD4EAK>C*8|WHHfyJjX#v;DPFq2vc)W|g21{e-Cf>~^shw-DdMlhR)3Gt$!*e1+)fpyIee(#>Z3*EJM@+;EvmB&NZHMer?uq91DKYN56!~#F|pqv3`vluFf4|`$gh<1)d!F6R~*0IqwLJ2NQ-lBm`UrE!n8l2ftg5UCZlgNNvom-HUr|Io&v@Vg4?Pv76g6J!O{yVG;EMMrc={#y!m~S3c?s8M9lGN;>*@c^v3^s))mUP^qjLzsNC!=FKRT(i6vE*u4+v7Cp&-_g6__>uZymRj@n`cd(I&<SKkq52;4`S`&xpNoei#_LEbAZh$Lt0ipaePbcXY-!_0gony(UeU}mHH?<_5kIssk1ITF!qs1H-S2x`V?~5CgdQ69B!H<X9>-D5<FhOb7?69ai$yN<Ew+{j0!jj#Hp{xa5`4&=Y73?ZuZ?<8k7$S%qJvSNJsc|z&Ey^gYK|Em-2Hu=sPz?>}O*=nB5P`R}A^SG)eg)g39-(fTzK_!7dIL=|$57+yE#1ZWr(kLjDZ*)i{@bKsx{T06r#7AHWZMe{{n4V7|7F`wkvBvlHV>85>l}tpctI!uteV8C1JsA(!QREi9t7z}kw6wH1?plqH*FN-}tyg>PfyswjDsuPqI9<rgc|$?<ABqM{?He1{B1P{B=L-QHALreO*{grfE}0b~G6fYduKmua~5Om2kda#Qogx?FCT1PsfaqN+W)1$5_MD~#p}9eZ$1YnQg1j)KayU9IHc66>b6rVD4<?K3ZIYTIO8GHATG&DC3)kx|;~YQNYpD9Gt=f}9dS9#>3|Yfvo&=<u=$ZNnX;qg|jIblv5@{OShu8*}&_)HuuY`lVRXjuSR}{tmwNC1ACx=&J8`UI(1{KFH0sahrAAQU{I|@e^F&yTam#G*!g<xkgi^G1X#@{$aD{>qwJ1HAOB<QR?;4o-Z!_E?Q?uHdMW)Ej4D;*H<RvlVh(dTzR>2X>zhu>d4PeBsPyUv7(_N!&s{0_qen52%N*Wurg-jr!o8aHuY75EFE2jX5&<-C}0L}<LzCt$&skH4)>Sb8esE|rR$=j<7cPDrFYhTea!*i9`%oyjB_{{m!V);l`~0cFr31-U+OvC?)hdDwy{;>QIOX`sxiP*$SiI)e~t)d@}(@mfkuZ2i%wkf_sVzI{G<G>3r_5KR(qJ2GLtkZ9D9M*C`-@Um5bjeE@ACtJRTo}j|w;m!uJTc*oS-Vl)pfnS&Q-XBWQdm53JFU`}oxfEQ5L$L)|+uEl&hCc)r~CkD|X{>iG(1UiCrY`}nH4c$?=Vj5VGMXL}alT+getOpFHOv6#2e*^Czs-y`7M{u%5A|BKwftqVXOj+q28^xcsuo;P;>*z)s6&l{;&)`ow9(e;&{h&InRwDwpkR)R9VXG~+Oz2outAbeE7Nf5qAz{NfswDATeIRR&@MdRs5(D-~Q#>h`}ZLXZI%8A_I9CD=r4JBi4MWOuL)Xl6+&Hq&Q%p|W&PYBm}mOy!Yr5nyO$NJ0msE|h*jGK1}c%OhPS>AL9*?u-Mp(hxU$B(du0d^=T=xuM(5y+eGv2h8Ev2oqQJ0ICL+)z<bzl04)wo&~az~P?%fS2K~nYeLvL;VX{Kij^q{9!%Rk7t<Nf#IZclxI4=ee9<;j~D;QJWQVFtvt`r%F<}Np<D7c@M}R%tWZ;W2DK~`|258&OUgY(@%WQ&Vze#k9(&Km)*V?2CiiB(zKu+)#^aK+;PFBD9sw8oaH#JMtiFA?g|(DS@C*ZSCE(OE^p_wmxC~S_LFE`bgP-=7g{^h68O1ZOyHEul98j9$H28)V{8CJ4&>U1iUw56jqB5&H)n;B@w(3I9@uKNA^W669E-$mVa;)|7vMI9`EB@>*Rwd0)tCz0wyd=)7w`SFuIx|x<jHb-S>|Aa>jpls<$~2YLNz~Y6sML>&rt_#?v~&!yy%1yQV)oS*kOoFk-d}!u@psY=3u)=sML}P~L@UNt3g1?YOSueEUN;G+l1cfG7tlST9D&jZ$3J=!%{&MH{<QW9X@`Zhl*hVpUss?Vs6+TVIPNPg!JbKYRR@&dQvoFbQtTBdEgCyR{ZgQGy^!XNkVed>q2*HXsF*9)B(#Rc@B~_Zt|9{RHwtK40I#P7R1<(65m4or@61SM05=vaLw?F`A@=4sCqokgxY#V9G7g1vV}a#NfO6h0@bQfhTTZvCP*n5`w7F)%y9{hz&Y&i!U=KE{FNUTqcJXsAY&O`=PyXv+#T<6Wh77KNMtJRIrCDxUX-!3im9@{(8Ost1)$3Xc<~3wu;;F)`tk_ax(AQ>JTAf)nsa3kARV5=GiH)(1^TadjP1UB3OqJGHp1YcFzf~0>#npzofuiVy@D62el~!BhOvq_4s#2TH7F|mTu4+!>$_k~TwYG}4jCc5?3-}QMS5h2$iw=;@cDQc`ZUBQ7rwOZ@I_N6I3Ypt?z=EFv$7`#Gic5#fTSseaM?KruM~2*zRckWUW`T7v)rpHnXU$$yShcpZb8WSleBpU?_wEe?#wJH@qtV!y>u54kj<}quuCC^EwT(k<lph|YmbZ=RY6n=}KwJqp%)`N${0zBL;NSGeOF#|uB~`;kCBqdhYinxOdUil54lw?+SXn$z;Vr*k68vp@JKbFvEXP02hlq9(Yb%GTG+Wlz)^dFC(zMclm#)XpiVH_)&Z2yDbgZrN@iEWXWOp=XW;QzPuuE0L%@^u{4>M?WN)QMBNkTziac$Q{4GkA{wX9C-Ppmdt8%(AKtFbz<KW(+R_JY>7bv32Md3r6B63VL8=M|MhEpXJSc5%DQqN33xsDwvVloJ6p2cW*VdWxQvPJ94*MnJ{Uw8y0A9pqb>e>DZ46%(Da)Wp2pT+^AEtgxnhcGmLao5<bnS}lp69ubz2GWNja;^4S=2zZ;%trVSG-gK_(95VO(h*gcA&(0$HI`ZgP6SP)Z>X}T-(k5%IhH=WJaMHce5}ez-uBK*PbLCJ;(U2>v)@+7`O8@<PXygUrYO35-g==Qd8Z8<QRPBKcyLaQJv1G0e;I^MAsDq2Sy;yLMl!@Vp^26gW*XQDD%n^W6Z_D-DTYODE5P)0ZMxvK^d?u@5j*2*pqhbr9A_giiGQ2AYR{~BgL9lF0e_T3X&wUcA7%DAZ<PI<bZ-hjy_mtyj*NeHfSGZ=@%+bOjXnDB}nVAi_(DLT-Vj>rFv#7vF$N}<22+tqfEA{~L;rr=nE{4NtF1Uq~`KV+Ev&3reuW*0YzrnlL_{ZCvHgT(1LAy<$03w4<fs-4T7v~LDyJsgx^unpb#Rqz-H?)*AHk1@MH1wz7O(|jd3#%*Vxy;(~(M8%k+tp9Zh1wpdDJZC|E-0+U+ln77_Sua(up1M#>TDezZtmS$U%S2ytS82vO1#d7jn!G!YJ;UMH>*xnsU6{!x$1(h@PvrYWNVGlSewK5S*9#s+pc3R{&LQqL`{ZDCq*SuK6_HftPF>m15jUFJw?w-Ctg6WXWku`VkC<53}0m49o1-mE>xqVc#XCN(4y-GQJlx<&uIe9VSy(7S~u?N3b;Y3L-;y4?&~rbVeFZt4C;WAeJY?N06in1;wU6=?k^GJd=knL0VOdCXj%Z}(*mjqK#vHhGJwKjp*+iZ`9`2Wo%QQ5tWN)l=_adVxXX?A)O`NdAJEd^xxuH4sxwV`g+qC6)eTRGvg9NPQ-;NMU9(Ce4nK!FM@|XXI4x2oKYhsc40X^mOlFDB#w+V0ez#S5ehBO-&eFKJ4nwGoZ-m;A^R?j$s(m?%{_R~Mb_z)9e&n|bDFOD#%}$5$tB|}k75ly8Fr3@6t{P)}&~vfPP@R=kW3aTkvT9POe_Ot|)m*zlT)n=Nv7A+FG}dJ&*y=f!jr9Y?ZR=`bmf$4JTq3H2<PNT-|Aq3R2A+%IHnR-hI{L)pUyLg^b;9$U18vr=8?~-?@Q0plvNu~h8%))in)<rb-1Mn^uOz#s7S1`}_-prw?bqJITyw4>K26q_q?1C;f$HJQ$w_WCWhE@>`TKL3Ou_cP&zm<>U6_y&tCbpzA#dXWlG`;uHg0xQl-XRA=c&N=4-8N#GfJXoK*|sC<E}U1)<@clyU76P^AsqHJ!nM{dL$>E(Kh@}*M+MZF3rl*47+<eB12YRvA=0uZSA_Is>S8yi*4DoW6I8^j^Po5Zgz^My}fUAbhD@MvhAOguWD&tRpwgJ+q=>|M60J-r=$NGSlv^uXv=?uv&9-T2`Zfwl}w7p`%zJbfNBHco)J*7hR(O1gnzz+n+(%~&sX`+7SZEXFD2^D`oxR^jiooGKecCpqikt)lEGp~Qrc=AdW|7D&5~#^lxF5B&C@E3g%*P)-=Os8c|^!lsX@$daFd5vZBWnMHF<qFbu!)W)k$T;E~t~CJXR<Bw&O*f%`I!ItJk(vj#N~PWardpX4dEA(At4|nU$h#Z|`4A>t*kbs~d6C!s4ZMbtA>OLtR}Xj(NIrv$;&CD>IwRb)frk-XeSoZs>!(N!<qS%vI3ot4R)D!Q!WQ#r}>Ymt`n=QI=gM(WjXg=WC4J-KL^myRD~yxCY8b-}&pj1Z#PAl1Un^nxl%*ni3K+<i?a)iCU??&StC3ic`cZn~PhP!_CsD16<yI@UZ0E-hJN^w{HhCtbli{SE`0<%H|iWuPm}u>0qF8lf~h-FKG9?jx%a&w6!kJ_r8_s#f(z&S!vOR*0)}%TwGl~P_VwD*ixx`4{w>2B<X5zXJf=H${*D4U-;F_EV>%#Jxci&-7Vk}?|f*7Y#$$Ao~*NSA)fre*0_S!Dzm4^CF#<Xq-2#TxhmFWZJd<R3Fo&2?yeQMiwEu=2K+~cUn$^(!{Lq`ir*vPVjia>=fKj7q4d6yb0Dq+98M&la(XMWC<O2$+<tNId}i~Zmf^-ox$l%$$9f_k`x@d?H?f<w?j!t}j`_%U?nf7ZpU>lPCl=g<>BrAI3%-iSuLe9l09SK3v!V)eT)<cI@z1amTZ?&|p3LG-;x2|K^(o4|wt(^(`0_D%QMq{kMsJl4$S;D=kKQHoGxK$h@F%eX%XwPBNBQ`m%Q%%;l_UH~EDkU6s?c{6@`n>yVtytZn_0iirCQDB@}bv-t0&=F4qU&>O64Zubhm%dci8oh)m$yY9%4%87Oxx5rBOQn;%j$^)-J=}hT4twosbe%QI(ofxi-a;p<h4eNL>6Znb|}%W5;?H@YLXD(-Q)<^C-1R@Kr1qk@qRUYv7l6=;@@?2|3Z0E#fZAU@H<f$XTb#%FwOv-;9f|(O9h-O_n8y3H(rdJHFVGmTt~WQ)kh6D`*Alq3!z4Xt}W?j?e=|1~-0EgcVnvtoU+0mOtN$qgP*#$tm}D<cqQ7?*=^gAWoObde-JX7IgVxzAdh2mf~Z-rC@D{<;LSM&W-cURryic;^M&j_wgqGpYR4vjPVAkVLp<qA*WbsC6`((RzOlUSfzjyzhSaRD6LZ!_dVZ&V>}(}GxBQm<}Rfx-kzkk@q{T+;<nXT5|ZTIaT09~;w?fT-%8;79iioa5zz9#V55K5@|je=6r=@y3|r0Vf!~Ruo)Vn&=%hQJV0F-7pzKknP@xcMq%caoB&)t835RTYIm9S2XXF~~%9fiOUmR^s#cNZ@>6GfCu?O&5aWf1V+8K)ES7&(g@b`_EHh_hO)f6~n_(kx^!=d%>VFzUmJ7MmPmIq>8%w{LPWVI9bi;32y*8yu#UkF@-U1ei7s7qQ(0XOmOl~TE#joTSc{*F@_-T-#wy@2>W`|+9AhD${2c-+9@?4+2_9{XDAmlInktf!syPK8^81Ii|bvURLK4i`>C+3sm*02<KK;_ImgNt*l~B;<Vx@LG;1cA6~viGOnSC;B^K`*~Li2YD2ebZP+|_G+1OK}F-zDYoP_t!4A_)|V7ymTI_viF~&y*VWJ{DXR1LVl^($cft!NHOP}%fS>sJ<}ZBG1pJJEi+#A)MtKatKLe@xd<zxtTgWE!Emq5dd<*&B3EeA~FVLa<oZ-A!I?urR(gWmVh@O1(3ZVE*1)3zTB#YzFNjc$BI@Y(c{*u}NKMpn^%TMEsfQqw_&=>n@2z~Lm93%MHZn)`~YRVb@OyPa}39dx0M~0JHylkoi>M%e`_){j6^*#|D#-I6IBSB2jf-m6b%jXMle0?MECC}pWb+dfcKA)Ib@JShf9T&GVD-QifFe|>!1ZPj+=&#VZa5K4mkV{<9%^qiSvMV|^HZ*MP=-gCazp2w&mzi0|&64xO;hMGWtrye|k6&xx@}MJ1F{c%>$x!K}sAN(!UO?}lGdv81SsEEPtMLXu!($6bLuZF%-0YB_;)JxrLR$K@Zrs-u=zuUg)JJEBg1#;TJG^HSUey65_*6hi02jRirA0Efo(Pn#7t)*&(ugNbGbF=7X=tfc{8uqo>PfhY2%u#Y&@>qmbmAen^(!}6CxQ+^h4Cj<&aNn%I+OL91f4oMqA6yIu_0HgOK54C4VnW}yqR^@tN_gsh3HlM@h5XxMu?~|b?fx;suWa;Bu<m$NGS6|JW9(fA6I5Bc7!~*%p95~NBrD=ANhurx#@pdYH0>{UPr@C$k2Hu2h7R*VOb0-GEx$w6BM`z=bGgjc$X%EgO~e1kP-f`RGE;jDyd6IPDoW2)K60Lu>tycT0k`c=n(-`258A*LF1P5?My1n9!~r^412f##B@o;><fPaBjB`F@T6SuVXbl6)L&esDsx1{Cq)bPXGW8=K+fg}6Q<bnnJMCg_*tPfwIEk&z#`rzt!wMqqL!PD(nS7%R^3GVq~c4h4J!3RfOZJ7$npBo6GCYLrFtm!OYa*Yg?v)!E#svp3y|LOabFh&eeE6hm9=%yStFc{9bjuND)=3Mvz(3Pmn$Yc8e84Hv8Hn4^y!<bYBzP)cj{_$>f77vJ64r!tSKq2-B@~FM9K1|`bC9>Lv@WSN(Q^Cva0l5l~rB1(B4<Mc0+MRMe&BUm9Qb6wV#j>z8|Ui{hlQB53X|X9S*GhzzR@6E#n`1H&s`yX>DZ_wKaIT85^ptS=B~Mo6}OKs?seH3)MfqjSQcAVMN4w{OznPldj6c1}>RcA(2j4l`kJIEgq`kSLIiSL|#Ans{FdDXUKc7Y~?wO_2cXtmowEaD`(%zkbs^MP;nU&xID!qp8NX}7Xi!ThcH1b&kEpnS!5&(XlivZpmD}KU_c`-TsxCvzhhn1P$n$EF|O@Rnb=87Le2z^as=+aIEM@+zc0h}k>`-1=uXeW6NSjx@)B5!RQ=I)TB(H1Gx}B`s}~iQ4&?@{LcRhMisGtuXIZE9{1cbJc7QQH=Un(LA};6b-_P02O>oMos>7W6IXNgdC+g}e9I0pLB$2Z5s#Oy|JBB2fDziAh9$&)v5&U`?e_W<xb!_5-=I~f?Z5NU6GrRIu6WrP18RN%d4>K)va$0zZY9Vz>?+HL9hdAA2Iq)bQ&vA1T-?N<kvDJrsqr6L)CUdBmp{+2M3#1|T4zd2b6!2@9U3T(gydmbnDOoBw{R>}D3$!$csPB>t<2tUy(urkeV?2MkAH&X|qQj_<ANAgNHVSmbV`z1(VqtSc3{ZFv7Y9-J1ct;I$>4W4zXA&8z}pHZ9vbtV8T+Mjoi;~1U@vrP3u<c%v;~XmTuZb$`euE;8<3hpZQ)|ECaF)6ny!>9q9Y~hJS*%xNtE{~BpJzxiLnt=((<zG4VhFbT;5df+#b)UqXH^g%A<PG;-gf~L*5V2zDd$Z0@BP8(k$WA97S8%R~0Rzkj8v;vfSf&6a~dK1;jlgpkf}i1;nMgaFpo+hx=k1IGjtx#!6?%C9rB_8+T5R?z?sQ*6jT!#Mog1x9@=1-qbRMB*Bzw%ujDAb5}H#6_nMluU_5Iw75W9Sglc)Ehs8oDvl5@5Qin%G`a2txZIUpP*>xL!e32WRp6RgV6C$$9oC+*3VJq-aPtPh4X;5#YgjOc;*gEZo0VQD)5L0|I>TF61*~6<z0Ovz=sFlkXCM4}B)efKV6Q#v73uCNWl#TlgT|!N$je|1J|Ldai$C^g^(J}mlqvWrAR<DsK;tT&hI~>gp_Ec;FeT6RI6s)$V*>*(b8|h6D-niTXl8Y`*2|$P%Bz5y-{w#UJ|v)Y2Iy@z0~7_?5E$F^Hg}$lQtlOE6YqKGd?ClB0xlMCTL2Y`zYY4p$?Zz$6;*T<i<LOI%L^7_;?(|hSEWW>qR__br7G(<f$p%?nqj%1H#|yf^IYJU2E88??96TFl<j1-<T;INC)Cu~Ens&rY5^VYhIval-){um_v7Gh1;V*i3k%kl7g@^b0AIOK>{!%>ZJuLwwc0u-jvf1YuO-(Fvf(JvR@lSY06m%nl}?IECPm|U)ImAqQ93uHXEi!LwmN{urvgg+DD#GUxDl_O^M>`z-)-@h1?2$a2R1{(rP?B-B6@CrxgPC5E6rhnCjHtQ@Rb{5>)Cj@1;&nnIf^027bhuGL;&|j0ZkLo2g!p14Ffub{J4*Xfx~His1TpCKb7xmFb9*Rj!+4-1y1~5)BIoANF?~HTs2wk#s<{aX#v#)phpB$86bz{f=rj|xlxNx;wtz(F~3YL@XKlbRBnM*LO>4R2&jBgJy|wRPh3H@CP#+f-sMjW)j%7fbGqCaAkneUH@{H!>YC4q+>?plrE6($y2(akL27=NtM?~1r_81PhR1=EpZJr$qJ2O!PM|5AD|-2_=iiz4;G%on_bq*4&3@gDTpnCLaN|}Vw>|}_sjS!XGql(H)~$l@_#pgK0VhHD837mjaG25E$I2q$Onb)Dj|im0>R>H@%I$hK%SlfJIrvga#Uh6S7F$Jbsm7oXM|?w$?Y!Q3!zIV@*O%UwdjQ)jvEk@Z&-<00*FP4&=R0TQU|etJ+WPl?^o)Rt>FTrhG|X$#I%0Oy?;n*C5Na%OgNQd6T9WP3oTLoXl(fiK*8G}O+*tnI=D!|ER?L(nWEgAW@Oxv=7S*U8Cz&3)hRac;W!=iPuM=nzG(G_RR6t1pdPYFSJnGYvt-NfvF+CYiIpTz`Tvw4ccHb!Kwgnc9+Z`*Oq<B&HD5`txhQzEXuO^i=j4S0ncWFfG%$S%=kFlsaC8)Hl<#V~G1(e{3fGYhct8ETVI6>D3e+0CVuYu&iI&ixcLM6~USuYCUH1?&{za|$0iyNQ!yiQC4o1ysMP#GM1X$R>}0G^j`gk0q(*ls5H=Lg7j+&LpXu2*<&$A9rWk%Wg^@ow`#t7nCo?cm{3P&xDa6OT=XN+w0)1JE-9Dn7=~7gA1ml(zrReS2Gja3$dMe375?ap#MujDq<04B*B7GMr%hBDfVSxv<vEuV8U2)B^5XnPw}{0kM56&mc9@$yO;IVyhHK@JfC?>s{YEJ>02&lK(D--`ZWyeiaLT#T@R=ru(VrN!syen`C1CR};paY>E!c%uLBkNLRKSnmhhnT2|3GuUn_iNKG|G#zYq4yUU`NYt&QX@)8tPHBW`OGflY;nKVHrPsow8o8nZE>kj4t!y0Pm+3swE4Bv8f<m7bbx;nD6J6sm0(_)6Zj&3(Kz<wRGxjrYm!Bp!one2{ClY{C|Dva!>!>j`M)!pC|!LK~P_!<6}X=L<Pps|nPzxBu9zr#3h(fLDgO!EDq^A~wu=5FFEf#2Nx0(POF<ZtFH!S~V?NBTFcIG&_;GXY)*dmH}6ZbW~9Sw{Ybbbfs#a65|A%``!55bl~Vw_a|w8qP0koz_0B>VqiHGW`8N3k)+>7nf{|G;0Ub^#zWc{F$d*BR!`Kj+sS;1I2XKfWHe4N|hRXyR`qF8n-%CBvM;N^sX9wd;7SX^>W(FOyQp7a8p^wbNJ&hQ(3#!3J|+njNVD(yBunT%H5Qc)8tlRtEt+dQaP&Wt}nLVPww9-FlqT{@lG{uw^(%}g$->@Q!D-v>)C<dJ5p`fy18idh($kNV=BwD7j^&FI^1(cw`x}Lf)d~A*-W6GL~CrEN6TM!1xwu(%%?psAug{f!`UKFK1|*VaBKIZS#lL7qZ#Uvzn}d)kk%htv1;qw+SIhQvx^F%%SI;<ZP|1ySY+4DD_7p!#r?b7xuk3Ah|@VTwQGr!avjcgmC)a!g7KSz-e9{w|26n!-yMY`a5S5JCkEg_#q0sw2<C59+&(Zd*ar=kYcirL${d}kGctEhYg%4B#h!CoiLdF#;cB~Cn&Z^!YTU)P=_MJJ4c1TLbS2QnP(FH}MCv*9jj3CB!=*WS`o)DcEp=^WFH1bz@P{u~88&SyS{G^7&rj3m+j8=HPuWJgPZ?KEr^-g?{!Ox<ovEgKBb@XH4uGQ54eclc_wMxETTaZshOE7DI)2_$oUr7^8<$+_83e9kfUC?&xB|AMbQ7q^-v|<bE4O~6u)0;<S$CHfU+1~9N?CR3!V3$1d==Q#_GG+%q{Q=Sv3pKQ@n8vGuQS+PXgQOe=78E%1njfpD_W@M8GYO8y04q>oRg80QmLD_ii8=bly*C+7nfD7YBiQ<n#xS2x{UJ3_G_1~xqX^kF;^P5cD2-zY{_)1oO8;n2lEC~Tv~TonoE=JN=N*CCPnPGfZ+VKLhY8(YX{&r<<%LUl_jGj-SaKkR#5u*=iOu1fmdY&?gyAwDuuO<vsyiAz`J5xJT@s`wXqlGw_#GguB)rAuA`%_q^_Z;sIIoSeN}1s`OPioSCpO~ncG)Z)?>BymX`J94i-6ci;8lcMYz<Nm7SZLo#kvZcNP?N=j3!36?B?GzKOtLtxvu|E#1Ji#2_}tt-*Zj?APR^RB4%DC1ulct47MI&a3Ueq^|qgTvM4gqb!>WIdXzv;a*Kn<oJR#cZS-Tp5oNG>FIvD(*~apzoi{b+mJ&{n;Gl@bjX@-$T3{{T+ZIwT)fy&>sggsOJmcEv^T=<rqer3oo<&axF1X4+MDGOIPaU4;fgO!>M3sTNy)hyjz;J0Pu0XL(&X|i@K&6ud8RGtjG`Q73bsQ2zi;=BxaKM~$xSAEPF7CtmKe`}as8Iel=i8nPO(Z>DV3)sD^m-$t84SNB~`gKMLKGw;D#A|HBjf<8Msxxb|#ZNKko$-Zaom*HnRXncz%hgojJ3%`CGa_4DOu7qud?u^!N2%#2?M^WYA;a&@X|!MDz|`1A+as7<Pq|C)hr5F`PG_!+I_n<3E$ec$|+R7h*himKe>r7M~Bjq?plw{orsfR4v{}P6F~MkI3Qoq_?s-lnVV76C?DQuc8~N7t$TDwQOxhPEG~{akf^Um8I8aQ@NYGi&$KG^SE0P5F6^yRv^)2XJ=@vArX;|t3PZo>-1SxU8EvaaVg}>a)G%)1A(btIFA-apA26#4u6iv&yZ))jnKm%VrPC1A-3;=9D-l`rgg;k^dN2U>sG^fP8`6^^u#M*wvTRxvsg~RWkr_L*7WqOtn_p%OF0NBRb0w$7!d|;sH;evm(;+gycWOg$s?*P*fy7?PRru%Vmd>@S>FLm2CKPk)<K;I?6MAI<RiA>x+>q@uAF1qHmiO~3Egg;SgOg&V!Y|{EO1&a$&_o<mFAb5+Y5|ESq8l&HIUz8?@aIxRa~C@T_Pb)2hGaA>Kc$Iwl^#(PBNGcNf)x*D+}Bm$^Dtz7G_wj8Cr|wR&$%%SOEE&Q?zcgPHRlm*)z3}J<$tA#qi7I&!b~_h-$^^0OGr;R%or(=dF63)vD855sP~lmg3E<CdQefJ5=_R6uT<bmXcz-OJz$>v#C_Jv~-(_ri;gecrSQ_aGPPLTLHVWWd{0yvkCBUQb2Jxj@f9u<PzgXxSJElY%*MYv0+mT#)Esrja3cuhU%v9y?eu(s^PV&QM?CiInaXHlYrl<SV@~Noi2qZOzSDOchBg4jjZu_rp=h<X@}pUr%m+k88hx?ce+0@V+LZkPVdM2MGdqq*FsxP#SP0mj}M6M|BWt!c;ADsmvdjM>A{l>&*RH*1NRxO?7~{K4c|*8*BKzWsuY7E1p?L@RrFP5WN|ytW%$JSxb<l!Q(9VPChjn&t4$_#x*6iS(Q({>S+1+0JZ>yKzHlM?70#3RM_fwr^Jp*k<H-)nCB;Q2{J7|Z5BENbe`M$8&{P(`si}$LUEot!Lv4V~>*fxuI9T_gc)hT+v~YECetz-c8K-yb_^x-!=bJWtzJ#;GC0NX-VRqf%;MRoYCHeU!tBXoXiVkzJd%xSU<202mazmOqkcK-M<MjWEq<=8O42lyxXzoX?aCX<UM44JGOPtnam+5o~=8Oz;f=(wp+|~Mel43A1@%6UO0i*UWMvE*oK16OY{zYpXpm|9kuOcq5ZeJd76%xHGQn=Sc_~9&?twti#>trUi+9cEIW%jAl5)(2q5)!9PJ<QRUhs1}<IQpG!uO}uBDw1Ar?V`7`Lr%?*lbHF+GP=cU_URQX4vX#_7)$r@g1meTC-tEn63O!Arw$L0V*|hSFq?-T#5b@}&4<j^eTd#-w$Oy1fP=Mc4<5rmqBynO_(AjvP>lC!4@?3;<KfJ=)+&mOaJCi1gEhksTD8%#RK@O(8Z9~<+o1+D!S0@9Y0qlOMG=v?_z5nNRU4&9QS4^?z^~$-!LI>7pD=ztp?3`fo(lL$h9776adrnWX7MxeYxI{8RvUmr#gn^tFW<Sd;km<ypJO9K_@2Ulcf<XU;?$ixm+#)qeFwUE_zpau-e6BYV{|`5&oR1yqg%Niw-b7Rvhc+b5L4#)2FBv|!#-*_iv*_eBILVI^kWzm=Ak<J%Olm}E*z#;WAR5;eAh&h@jngpJHr(cHgx}ns;Ubg9A0qm`fBUc;*$E1h^1*VrC#b@aOu?U-Ggq|{9WDFL95cbroDP`X~{@+<v^ZmAje!`FjSZ=^itqgt1h@>-n`q_R+XQ3Q~$K}6%94{`I}dG?$xK6Ittph^f}xE+uJ*L%yY{WZHmMf%U3owtSl>B*3q$|aE`9dX0O)iYjSKg26{J)_b0G~e?|G!O0iR4{s9i#u_K)M^7)T$-(ZNH@x^4=vkYdB>@$n=JF`u_4em0Prp#Qns4jlKY{6Bt>Q_}*`Wp)?l_t0=J0>F?uZY4M)p<^ptua$qonxvk(<pOtQc^5Q`765A^Dk@3>2llK>UHpY_3~6*rdpD2O!HjNwT%6wi0wCkw!?F(h7~`J<kR9l7o5Vy)eCkG;CHdLGcUh0>$k_rzsC}oS9~S@f;<nuz0k;fmvPIr|EIk#fsd-l_O7a%UeXCk2%SCYtU!PyKnObsVUvA{h=>fk%9sEOs2~Wgh={lh`W$5t9p!V}260>l9r5w0BMzb>A|g>IE+9rRfEgA|fB$oC_3hi84xqx!d%xe8N}aA-`>k8&)Tyddr|6>v_G!De4pIFXwvGF3Va34Ymbue9ly=YS)*pOepR%F(#d+Na^zWY6Wk#>z1todi`@`LB*0Ais{gYd^tSIW;D;Hkf^7>RJWH$dzT5hY{w5-JV7J1!^x{pXa$JI7BJ-bD`7mpoB6g8aVYKP~<1aEG)qE5q$Vv-XsO2Mh9l&t3QNiBO8cN%H-(4W+I;CV>n?Z8uOyzP2&9R(|gT{oq3mnqi|8+QHV&RwQnH@t7vn4+Rlm3{lp8dY30x@u_eDNuLYyZZ$xLz;K+<#fu<?v&%}(0oYB1qNb6ZU-w5Q<ft2)Gl31#?0>1r)qR@aYYq=D~czTP3+ZcVp;pb4(X|w6141`m6~4CrUURd_zo%9LGNN}`3`*#M)0tA!C`Xqir@SsOZ97`H^`ngZrXo`y~Wr^Mvfmpa-<yEwxp!(&_*?1^I!jUad_n~mMez#DIdJxrIxw51;o>}mRHI}z!P4RIPVll{$7U>#l<5!v>#bqGQ2}pae8`jR%S^?Mv1(#cz8+s;l(EGmr<OR)jmDF#Ftf)F3iz^)~|?C(Mrmsc^DT!^ZCYyKnTW#^GHsg!{^PD%jKkohktsWAj{${hrWbWr=u^y#n(nPsV`yam?l&uTwyqWJdV{&teTxr531|<D`v1X3>NS%4*QM{aAyXrgl!ovl|%lMx=tO^w(XFqUAvjT4R4=2_gwtXl{W%3Y%UqzzWwl$5^A%b;N7!u@Z>ICCetbp{}%QgcEvC`{)%B&{8S4tq1}*n#Y5Y*8(Iv9EI=5wUOrl-!YG4$OUKjI^2@DrdYXQhjyX+Tzq5@ee;kV|XYrM;COr)-J&=!auOx!>6y2HDq&|hD5RDU%&B|-|DopJ}!)CcUMD@fC0|$N^N&AGFFmNFH6)o!Ch&c=0?Sz^5)y+efW>~O>O1@>tZPR;CDQuH_Ui)$5zfog<dQ$FBkdL0XsDDc8Wy#G)k8GHbFl(0VOkAXSf@P1^+tosAH8by&Z{AYh3MUJ*8aA$wEub9n#)gf)h8I-APv5Hq*>NoP(65p!8gj=ryfbsqpcR7#(YGuY*Qz+x$HauI(HxY=p~{9Y<lEQEEe+@V8GH8<$^?s4oV=6Ae1w<Fw`GwjbunGsBfnLx&GZ*{m97@DwUmzyZ1`*c{_@;`4KLj@L=G9!@B#zGDi_01-sL<G%rJAaPu=WODwMJ>tFSQ3S6JxNzf|gHZL)J(x6a9KBkyUGon2T6mYv_@S>zk7F<J|1AcuxdsOzIMW*jo#LtKei=kmMK5!ucT#90ruZ*N~Yb8U~cGoP&zp|LJ*iD-__4i!fkk$$)<pRIb9;_|x)#9J7+)sI@wp+BqHf|TZU`Im;_ug{nvXHB1uyu0AGvsC#q&6vs~3qP+c=u+G|*_WqAtC775x)v2CW#`LLa->w51)0UICydW3fY`-^@n%gI<Gb8NJlw^6jkEk?!&>?F;%8<w(6L3)PpneSAOlJ7+k)?EGWtDx$;N4GJFi_O*ELMRO<*?$<R!7@j1_#kXUT!H>&J|q7~>7}GNMF1X+^J-G)}TYCr=W#N`5k}A+NCG@V0G-ckDE*ZQEg;+7uVJY2CiPJY@GQEGa33C(jA{cNo{B$G8q1&hH60s87$Hefsw3(YN7p?agoyc~KDc#5>ewa;y3rUxM2<*pKq<)AZZZ^7GSRKi0qMvfPY}yu6Hz+`uoj#|`Qd`8w^TV~5_9j1atwz8d}?+Wf1u|16aK4M|&I_t})Q5G-f0R85v2kt7A;n=%vvyT=meI4f~`*fHug_L|Bf>d(G5ZB%8U*|k~Pda1ft=W>~lwp=bj?$=>E)*y{Sol>Ot>EGR=Cf|B1rMX&7m+x_!%9tqDl6I8S>_(bHW}5RbDcF6>@1CY4NbxB`J|wvzek;;%?qONCTanY}oKsaj=LG*hpuPV9$?aC06KNYoUb(RH!qL}OHq?x{wu*8^RU{}!Chqe4C)X0Ima=Gig35gTb<|}RO8f>nxVSDUxEI|uYuVgomoA^OoKnx57Z#^A@3FfMbBs%uA<o>nw{q*xK<h*9&X}!hF2v19yHt&rA0cfsZe^Mz2XL%t$W)_3m4S(p6~<IGeq_J=!ovK1BdH&~pvK5`Mpu(Qm7lD~x6AG9%Pz~!>+JJ&&dV$)$V_ippvHi!%juk*-8m<_EW1-dMrO-`tc(J@J>~m@aRcX@ee#^U(nuaD_j!G;=-WgIS0>Fb#XB!Rdwqse8BNod`Khh5GvkudRe#mJV`^b`X0xOW*<bchlS2<eP%m1frpRiNTESTzQ(ndF@1}p1<zLx^e^rS8g_eJy2QO7i@P)Pp#+9XVf?6_cnAzvALZ7FSuLvpG^sln~E0H#me-&;#AYCl4sA2LhqmV|+^45A0+_vi^ySK?o%SiEMWh9rS=XA<!r-qfpWw-FAw&;?OkXD@Cx)<_jk6Qw7G-AzKc1mhLR!w^PY4ns*wDn6C2B3G+H45^=s%ytI)Kp$O+Qa~^+ceZ|8tOL3>YvN_?Li%I9u@ubJd-=fH?<=yHKq=s9xB1+mnk*5|A-O&^V_t^N1CtEr{@@XG;1>{M{w~$7UkweN4FVRoRE{Br^fqIV$!`6R~2Wbre@JtZ~`f>*D3V|K)zmskmuy)xjlu0IHi&2OO8!Tns^6Nrex8#IF6LpK_iCKXo<5MQl`qk$t`LF=hQj$nkSi>l${+DJt8h)^dR}S3kxz6b7C_SJ7f+VjeO4ak5^v*%TX>>FPsfU@c9yQ1@ruyog^tD_*~`pkae8tf1dIVT_JI~P82lD%*oBj%yD{h{9<8oR!XWbJ0&J7k#s#g3yDhHZlz@bBdI`;@fju7MYY)(1LBI>4Q-^~06BF+PF~DzlL9OAJX;U0`u+v_y8D%NZPzI^Oh<Ri76k=ft&kh<wh(d&|MYKhlB|^^St~J3u9WrilR$5uCRfXq=IUTqaTsf|sl3XF^T(BCvQ?+UgFfY5mrHPdCP`KBECyrnC34c3hKEO~hklwYtiCnD>RW_y%Odz!hWP(h`$J=?n8)}z4fr|NicMJh08`e<>MlC-hg;0d+&A%QKk_fL`B&Qf<LMNj_Ma<m=ktF|#p(Q?_NV;m<lh~JkXxbG*u~@Ky*%>%C|`$`@Yam+rjC2T`oUKt<in7VDjhNlxqJid`K`@d%<-4?<}X!0;B61;G^R#;!5Z<uG^CsdO}gCkxa6hkgpN!2`CqoUmmrtxppBPg!pyi=t78~lDQ+dk@cYg2mE-P4+(R5UM#udWJ|E)Vk=Fce%$q|zeB%gCs9<EJT&n!_W-bV!T>hYbP^~zZIGxKZ<nj&sBm{l%4c>6J<~F@oe}zLj<gSpAs$d9m`Oy|~IcbT|Y2tCKT`+{c-Tsi0n_DFxhtI#9t$DmP-$?LXC`;8*wBd3m=`s;~6NBmVJ>t%>eb3B@AyqnL5kjh?+_n&^Wk)NG-xe|#A<+nVL4Ao)`yWn{&l9YLo_v0YN`_Ao`2dqD)%U3P%_kWf7iD1CKOs3?4w1dfGTEJm&AguK`{az|R_VRRBxNSGOzSnq92@IVOP8}X_h$1R0JA@uA<7m~We?#m9ta8av89F=Z#LOUXPk9^G-BmPoc|SJ`I{li7J^Z*i4cr~9P+&SP~K|%C5rTe9L0%#8r6QlsCKh$RQuu1I}x)K-}@#0-nkZL5Ek9+q#F`UA3X|TL@1y&XqgHgaSQHuAW2@qH$r^rF9l_PRa17-nplao;cxugoTS-bkY;}|QI^Rc<>~-EoG91HGE*xk(ZknOZ<8L%l&a41!p?^WN(V`jEW*t!PXN<3JzONW&1mRs-ob*<y=t~x3{4)5IBVYgD=t#AEu|d1E0QS=-~?;)0IfGyFHM>B^`*T_JGX6_nwHo+p+))^-P^aT$S=t4lA4_1>ER_#k!Az0tB+1G<G3v~FE2GEKYu6vrsd|UOLEgvb92e5f2k(lgNL1|_BO6}V4gA~*PNqp>>EH&uTeWK&OiOWWpmZ!E3c$5=HtyU;_yG6yX-y=3h>fzh49<ATz<>UWs|^5S5}^XKF0wst=_To+ebLY%v;n9M5$!H1!D+Gh`?75p6ncLV2!2B810y%ruFKQl97?pr5DwUc|i3cjnE<37fgL+dh48wxa1@`Kz8qt+rD*+Bpi#D-PDwX<b?F(E<H2S)04_r`y+FEdJjVLjaSinh7|u)<KzwCFA^K`d(@nLbG$9Q2}vo*32nTsiwo4aJWonYT=UqrF`l-$S-ji49&@ve*hM+{S6!$--!uAGRp#L{<)x?R27akFXji!-bcVBR_T{su%^5exn&H^v1X`S9Oq-23^X6d=CGG>hy=t4um}gSC#ruqvBU<I=wi+SF@;nA?BF$r@xEuMt5i%1<$}bC0JM3gTWo1f!MsjRILcb2}QuDNnX93w+<pVJb$WHG=w`zz7!KME-$fZ9h)0s=>dQC>XLO57+4s)Lz+b2*nJO7H=;262Wkipp?j^2&guz`31bN(LXq*0tlU7p?IIhvpK%oWcu!sL8-?tteEe%2fyp4;(0)e2Di?IF}Y<o(fhmFWd(Db3;&&Mj@9QIL_+EH2?(Sqf60m6VrVJ|ZbAInUQ;By#S6UArCF33RGYoW%dO!#h08Geo?D$z^u7<QX#yT4v<a>`aa6oS&YV-#Mp@=4mAFtar!ElQuRTL*Xj>OpQaW^7|&Sej~f`zNz!&jDVt{a=Q}0ZsRXiSJRRl{-SX!DOjQ?;#M~BJ{-AmLkylwx56o$*R<OJuI$k6C|eu{F!c-VcG}`JlX>E}cE^b>kdf#w<_Nl#axQL<zEsQ<^YMPAkeTWTlOx8$=VJVhK&;san}?^lFjG0+Xt?Hx%iuSipRx9a-<j|OXNu=S&Tl^QpNIQp+rwOnQYgliVj5O@rz7Sp_zuN$6+$jX*i>;o+*9EjsmwMwQ+XcBHET43LuSM8V&r@!r<<!|*u%&1?>v-1Ip*NaO7MpCZolPv4$>v%Amto!30zlmPW0wx465C9JkRFZ%z)38aGUw(@EcvssfR$DLXH@PH@=ul3g$dKB!?pSM5-0p99zvo%MH|Ks<;aFxBR}-04d~Z-Le!)<(7*v?4FO7&uR1>=I9z;qU#r0P6>a(OMhW1gZr`YuOWSt5&lT#(+~WU+>-_04*x3LY4FK{&4%t(Df)_ud~-WVW6ngr66L*2YXV|F-~owTq#<Jfo5^bcua!3f-i&o_Desm~0sdM38SokT65uNe@*t{M;p7>lo7VvTL9G=^eW|__(oo>k4I{y516XX}OuW(2m=3teSi;h;3OfM_R9{X-XJn)tCYTPAGyqA=<4iiZ8qP@|r`Dnw@|Y?}pQ6JkG}<8FX~@$arzOXk!aCqc_QZpCzDYz47&LsWXf=J|T%7*7bneBKBE4$r{MjfYid)rB?Ps|Smh3V_ROQ8UXNz=(1+%8ktrSJGDrZ$f&WI?8(j_Q%(S8+DfJQhmZn@b%8l~f|#W8CtZkqZ=<+ueC7bPqjylDBNcNh2Iw^t(8#kt5GT=o}gliE$jc@5sjZ6r2fdPOuxL(DY+m*d@EW1OOq*%e}(&RveV5n`RhU|t$<-wAU~#FDF`dPNP58t+VS<T*MxMmnlciqo;+q_usz$vXdH<Jjdm;y513Ak^thaF#fSJFkPe26hF^ooJK2eBL9S&c!edmB8@J@rB=oae%u%0R2^ljKc|w4zg6V0MB0rdB`rZmq>wB<PhPL&?XA0n)Bt&kdL_qn%Xa7?3)O@+b9;uO>&dCM!q876pOHx^Nv_1-;?i&Tjfr<Q>>7?<SucW+%0#Dm2!{VBW{=9$Zy0doIXhfN0E)4t><uZXSmpfdo(M+L(Elk#YgH+b*I>a-PU!GN&LI|yQo(GQ2!90sE^gh;Ge4@1N0f=^*_}?a5pvTusSS0M^C>L6!&>C4&{u42ElQ1FKo3KhnV9qbN>hI+rlfii&E6nBj1JH3Ht%;hp^QmMs<e-rBvGqAJp5T7+iEAr%Xl4LZlpqlwPFF2bM%5bsMDiA+=9+2Y$sPX0eVr2r<(TvrxY0uS0AvVkaSXn%sqFq>vxsw_4;QWxVR`-zTzhS6Ca_5w;Yz47LkwSJ-Z_-C=vc_Jr*P+ZQF3!}f#i4?6&MAnYL6b72R=4uKs8I~?{OsL9)?_d6(O2Yx@m?=JsA)Fc}<IVjwxj)C?~Li;AkO;}CYgWr!~_rg|-B(!l7XwKzGw+Zj`chEdTJtzwC4GZz@3en~`gD4k}JTNTI>dD2hq>7njTuJ0<3+(@eeGL{TRpcA6e}}~(2?;f8sGpGAVBdz_4*QO9pnU~;n~-#9{(V@;fT7+3y-uLs0{u?Nk6@vhP<{pr*(?b;EcrPsZm^cnB1ii4Bpv9YEjirED@kiGX~a7SOG3<buyoLmj=~QkYK!;s;k|r#FCX{1_Gp#%Xp#14k@jej_GppzXp#0DDiA6V+KIGUB2*w$D7rrzJ<b0)DDImW#hc-5S(I7^dkgGx*jr&&z}^PC683i3Rj`og1b#%RyMV>?O>&WcF22bjl#z=va#2Pu%E(0-xyT(MT#t0bOGlh^#7Re-bi_$VoOFtVT@Q+Rj3MslLWu&U2u|rmN-t7+k<yElUZnIQrI$nV5SoY3JcQ;UG!LP92+adNT@8&s3t$(*UIV)bb}{U=uuEW<!d?e^J@(G2<a(j-4H={Gyj@HX&CxoN`{p)5@^YE*U4U<&i*Mf^-=4;+a-_+|ckhVrE|In;zPrSCm#B#o_*Kkr=mMqt2k`H0<o}L^_wf`*sPg?Z>h-G_v>N=@xKMTmwF<h?Q~V!?`r+vaG%1>{I&rc;uYWVeju;jf?m_2w%~awS|M_dVP9ZsvE|dS@pNvpT-J0NcBE7@mrczqz-l2B2eE0dk2x&j~z#a^w@z+wTP%7O%C&F_5DPk?^Z7v7rcz}1~$>%7;8uRPx+-n0*`nO(}Rs-k>|4L!~#uHYm$6urSS-t79!oP`F*E-T?%)ieeZ5_*JAGbnLTmK$}p-lhRx)f>ezgD|`6w<DT_^ktRJ!Vg`wd+2e+eiEjz9t_%<2`vF)n)o0LR~-R);Mm*0sr>MSf$%JP}fgF>RQVw>w|qpV?wa5W@<<eL-%See2$&E-v;YJeG<7F;k^g>*q+UP(WoEEh;MVE>Au%E55kl{++dnO**Y(3frIp3c)w%12kQFq^HJS)*&Nr?s4hoB+V?~_o`lz*XrsLyVCqBj4U1o|W7g4nAiKZBdEr`rwWhHr%sBk6+Ys`VRl8hT-C_3!+z+b}kM!$q^1r5Ic+i&~(loc)D)S-JGG-k1@A7Y8_a^FNT+gl?E#*Hz6}_k7b9xlN&PMmX1Qs6UHvSy`HQbutVy)|#i5+NP;DP@KE9IxQjEJ)3g3^&+zNV8*?daqHwK;tQ+-3SNU^)5FEY|_*<b%JD<B?B1-#1`l_`e#}H8Oq#DSjBuM~x3#DP?3lLfC7OD5=$VLTGE~IL_fetKFFbQa-!F{NFm+m}lYC*CrJT3-zC(%&%?j@ui&$vA*M0{{e(m`#&R0!c#4t4>Hx;r>Udg{~E`^m<782sWmQaMf^JZxQVZ~&%c`=eIgC95Arydt1-uCVi#hPPa3eU-v1n^i;vsUqrZU+ytDtGdOWlG0%@NPy6Mi2;FmGq&ej`*?s<WfX8s**G^I|rz~%szYs`~@?$v4PNd3PaZ&Vu?HFZDtHHljRnq~DJwB={qP7?e;LNE+@VWb9sZ@x)j<oP!E{Q*7PzVA~_^;eH+G{(gQ+L7Peqx(|4rqTvu*_r<HG|BtaoekoL);ek%zhtlv1V^7Hsf9Nj&%lv5tQ9vA;<Bgn*m-&@mmsE^eZV+1=hCR%(!+SWP#P2c>%PU$;r)TB`%Egq)Zid6okoEgli%bpqW^>gG#=KNcuw3`7?(-h!cUsw*Kl7y%+w?BeXw3>VMD#enQg_F@aWVvRxc`U@;x1)oE_s^wdUOR1zQ4T*J+#!QqtOpEwH<(dEBq;ueHQCa{c_~c*}47Jv~|66UX5g^)`xHOS^F)?drGQmU$h#9dUPF?GtOI)AW?*FZIFJvUoiYx7EMwbf#&1`(<G^I{4Zt;~Wn1je1_deJ+U85z-trwN_aa@(@$T4cvZ`+sUQ*!4tvxmL9w8bil=YpPAD^|NGp|CjxYn-Dy_4#^b4ZfOFC{rP1;jW5tOkDONpVF;9$GyZj$;jpI?LqnK-bXO5hDj!5&ik9BS8>{QL7IQcX~<8hH@B1hOyniL3MHD9L%Z-ua2Zi{{B0XWCN^A_;BICXjgzICDV-cx*`Z+=nVKNiZr|IE})wdc3CG5oNVKl6BS?Ez15f=BA@`r8NMykO&YY20?(`Dc82#vA{7=JCxLjDy|a^!@Jzz5x4}9K(L5l;*r(J<kiIH7{s>I_oF=b>qW%7CZM4&flZYoX`|5WW3;hUK`{$8qH%pw(+qxFt>|L37Hx*XU(P>b6%Rkeo9osq|JCMiFOX~F7?5=08)NtmG5C!nqEU8PT$M1X+$ym>sEvw4)j<26mpCw*yUp$HJ;zz6KDbdGhyv<2)t<xzV#lO*J0+j8RORx;8;ECQN!V1qP$J)u12|SsaFJefB%QJw)&WBT&>&0hw|%ywYxPn75L6+{yn_Tv7LRqsB5kNA&gu3aMe?9;<yfL-u#iCQ~vAZ{hMgG^(7olQ`fL(i>5dJijA->K78B@&iVth<I`Tx5~p6zves$BY8J{V{OXbQo8T-5+I*=UzvEfTVWzkrV;);gl#=Z}e9gW3cRN-B^xP;oKeCP22k6Z-jjf|Mwa>Bwyh{-KKsoBU2UuJL(O16ZEK;ox=&$yJEeGns`xqmS5p^@y$*BJm?gZ9KkkS*@iqcy1+a0mTSmUEbiEDTS2y%;(ajVy9jPEJ7_0hj*zuYhy?XdADX*Pa1Uav!W`HkKW_Fu-!4+v+>{IpMPI7h508TQTSp2WtyHjjkCG4p*|v1D#yH*o6{w9`Rai49pn{4_9&1iknIPtyNmNRIF8@{a{ukA1dtulUyb4qnc!rqP&3<yX@jmiym}k$eA{+%GsuSlq9gZ`E4!u3X&%Kc&?IO*K6>Zi&}qL;ku(9$zBO(a+o-!5RE>ouPc1|F7PMIs1Q(Gd3z5wR4IA`lzug>ty{!uW=i6qXgqq8tv#a)~4YkezDGnZUcztFVxq<%VLu+N9=vr9W5qJLwHUzIT~<ywI}JXQH@s#tsc{_Q6<CIn{)MVqUF=O$);%+A-_|l^4K`iqk0A29IuY@S94etwJxwWqn{62V^5uJR$FM&3XIW26&uXah+`bqeAfHmv+DIo<7G~a=<WN!#CVQ-!r!1*W~HV~yLmM5(E6GFYZ;-X5>C>JA|xe5Lm_Eq{<XD2<~Et8)Hag{|C`(7w>Z_j$rIjVG^bU65<bssYvmwcS7^<6>^?p#caL@#GPimJr_=W}O_>m?XA;3ZA8XV<VevurVSHn4BOEB!oa<=f^*LXfbCv6Ix>{+=xrKck+lRO%{GOxnex;BjDG15e_cI7Z*jlK4b^I*<H5v>2Z~n}6mw#F<j+CK%%h~=j_kyh*wO_sR7~#8l#TnuUn3j5N`*|mLN6M#LH`glJ!?eX4x}x5M?8TX^tLqe0*Ad{|?Q5DQ-xbzB@_*_2+%NvS$TpJ*?*S97@x&9McO;(0HSGW&Q5Dt(dVNff@wqfM^ISJR<QsY#t^NB?gLe4NSbyD2@*aRB`Li3pv{q7M<?o}lJiYcrF@0ftbiMeW^p|wf-l)!E$<dKzAcFHcu8BvFG={a`=GUWET}aC9Ve_^$JxASblj6|*1~-YPSv;W!^uuGyq}aHq-4?HOu+codE^J4m-um)h_VaT31&!rePSqDfSK$2%&(g?n%tjL>x73VCbvuRhjOPr_?&PWW3-mflZIBv=?-!ipjSn_nWjkx*Zhe@vLsM(TCz(~Aq~DyGI-am&60e*c4Bd&vit5qRdDpWuH*8{NQ>(ey8l04IH?<?!)JSwH35+vb*E*Ywfc)8Xp#JRiS6Xvr9)BONhVJH_Vw=PrKbw?qH|<A;&M!`@FM5CNF6>F$gV!y2Pjnypr^hybtqxm_+jkndpSiV+Ciqu91B=YRI`qCswZ*@Bb&qf`<@f11pV<Sv%nfg_Xmh=ubGw+<K#E86Iu!1s72J^aIOXctuUy+ZTYqV1Mrz_DYnt27P)+;(Z(78|-q=>nGePQK@8NG}?!&_pV1w*3ujqB2rdAr7;#PQX@R!%m9~qN*?~wQ8xo0>6SYnOup0FPCZ=M%~tS>n%$(DM}tJH^$vGqS+^6Ko&9ZV@wYuBhob1{yfEMG8&F!%9xH_n4&HTK`v)LU5mbB$hk+7~9F^l3=^W}36A3$9sNy)@Cjl4X}-2uhdQSG%~~y<!U8WTShOPmkK^Rz5!NXX!dsp&o@zs_PBNW$3^3CivgLe4{QX2@pEhrhTu|;0HFHx!u_&R!hQSMCzH=j@f@?{%Xpd1;<#8$A!90(|Gpfw?<NL=xEVIoxNv}4*Yw^!n89f3;K({$#;?0b;9I`JmFH>?D95oTH?gdp7nT}cq{KI_GHfHKH|ydhDRFDt*vt#KSyHk%;8~tNZVzaD;fT6nx1a8q;O67>OX~12YDKNR;~E|e~rJ}l#`x~`#0C>bk^RiF|_V<B!<Gc0neFOv#_X)!`#)hI4ws=c++8LYn`I0dT%ExiS-oXthPY@?Yj_+arnP6rBe9Z!U;avcglHe*or{fS*`yu+c~r2zm|VJD_CS}PitlCNNCT&`qqhm-x^@}8c%?;B}r*>$J9C<TFh@UTc02Gvb5p}l2o*%AARa`3TIFbUQ6rwzt^WI%)dMldAGoNh7?~w&aX&_Uv)a7Df-l4p2GO|?xX&~+Wz#jqQ^9rApyUeAb$1^im*#N{E}3^p3jmNpCub{2eJ{LC7a;9Jf}ggPY;Jne~Ik+S?wEdo_5S{{~e`-{k8aC!bZhgJCw~?&y)~X$y>#Id7FF+cZ&R3{a!u+%}?ua-}NIf_p3jtjp_mQD)i1gs@_&R)H7<Q`cS=~K2o2lm(=H~R{dY-p7{Y`M`3oVAJtFl0|RP4)rZFQ#`VxTsl;=v>B<e=TzTlP`B*=Qh2#;*w{(IbiL}nBO&93GG9Zc8hc#lA1H1dd7|_~w5mHTL9a+DDxd@uFrod+^i~$`L(~;W@7#C~xX~#O*5?HrSH*p0dloFt^YaZf|elH1aV%GvLfpLnZtY7qYm^`rxrWG{rLZ_CvOWcjn-@&wkKGyqD?+0Mg#TpnV^npJD_j>Vv03Q?3z9pW9af(0ldp-}7CSDZK#04E*r1|l0Fiz<5`W)^rU|ix$==I7MU&9Pxy+elh24=FT6|{cxFX;QqkV--i73(9)l<_hF8atZH=AxBMl-Y3S$Q;~?l`GrA-A=ZH4x%F29&XZH)C|f-JHbu*i<-&KvNJT=kQSq6vN!H~Yr(pVviPnzQ=?Iqgi1ze7dapIPAfTIUIlG3S3@UF6zdsFkvGYkL=m)&K|`TjCYM3m59vNCLvOhi?%U)lz&oIeEJogi8y-eMC(@J1;VEcFiekNFU2$*O2Jsu#lGKK^Bz1#c?!UqR6==0l@=fS9iI#6cOG&i+1X`yP<)_d_lZ$(<_rvFF`8Bkg9FPa#Pa2cTWG!^jM9V|aL=!C!<G#lt+;4XTp+6{SFHtV&Q;Je)$_JfA*{TTcVpS|0ssvhVqEwkG6Kz#zXj@9ft%*ZLGITBtga2@7UMf-})Cdu$Myin_QH@d;z&%sV5+&+tb-nPY8`MqEPjoZ1(0J5JXocyZZinU>kGfm^9{OF@LR(riYijC8m?I_ubN(dC)#K`Mah`fYJs~bsPpT)yc=eQeN>r$))ze}OZiD%=7>s+kHi!#=S<i^xz_yJ@^(yYUY^k>3W{XbhHQYYbQoWAb$wsR;a8t`UtO@FT^`?4L;9hv>N%gW;s8ZnI+t72k9a@{Zt9R79VxW3YLEjRva;KP}K2RTsv1*svCHez{KNLNH!yf_eQG0OL32Bt-toA~)>$$8~s<Zk8H_4r=K2@KJKEU<Qkk9A1TdgDOn`)!J!aX+GYM<IChN=C~_}N;0t-gkasRPjDnGLE?D@L$RDySq@-$V0JovIVP)FE|9jASiUebo_lL`((c_yIYCb^wBQ2(Llnjs*s~z8F9h1h}q%YZ5r>2G+FX`{r9g7jA38_n5&*rX~hxNl(6SvKK;o!$?q+b3hS@ri=tlnE;=QU}Bh>WHB`v#neRFs7V%6lNeAF(#LlxOd``1gK0_;(-ebg%6S$|3D6OjML~Xt{j1e{cfeYhcDNOFJ=~9pCjg&>ae;CK=tZJ<A&g$QKri;fT@5ore8T!IzZClrXFp5<(++3`1l2G=HGY7bs75MN4G-%IY$ju6tSErSz&N;xg1A6C+5!^27|ry;)O6OI>4l5wMROayXwLK^p6Nvz(+kP;B8}-qGU&xsz`(1a!72*MjThmjti_sYJO!*K%=a<ok73Nulh4Y(!k_TJNWO%dWfW6^?w|s%Ak}8M89BTPS`a0-%B`RvL=mE(E3F#1O?06L=)&jl`9gky&@Vw9qL@15Gj&J+bvOhcq6m3R5fYdpI6x7KK^IC?N4QIw3UmS$P@n?mz^4yrK?2hPuZ<SuffigKTBz~rD(Foj{Eub)PY3?rB{CT2Q&>Y{3&#0QjPn(Y^KBUC`!miDW1Jt#IA6{<-<NT|4deU}#`zA6^Zgj-a~S7aG0x{O&i7%Q@5nfRF5`R`#`!qL`Cg3kZ5ii_8Rt7Q&c`v%4`-Yo$T&ZUG#G-G5zhB!oG)RVFJzqW$~a%hINz0VK8|s|lySZ#<9s6Hd=le)PsaHHjPrvT=aU%c&taU;W}MGtoNv!KpUv2QK4W_vV|yI1y+On=ws&J}FJo*Ut2H>f`9||7=J3Z0!#ok=?`p|q_T^Y{z_|y2Wov<7>%>FiVev<d&KR2wm(hl`MG{s@gS2}qXr^q#dLffF9kEjolXjR?!=w}@T`;MD9nVb+H*wpJ)h0fhm~7&ziKUF6CjNxg!)?B2vzzEWo4plx1L#;AelJ>w@mQ;!4)aW=O?y&xgc+=Z=f_Xz6(o;7iD<5cIPBV$^h`QT_fm-FrPJ2B6q3W{)7mF#LYEh5oX{)1Te&tz#AM#F@UW%_$@zP<+(k7%Nxe!@=U)(5JLOYUo<M!YSvtpYQt9Orr&=%LcRXsXxzth1qwdAr>JIED_X_zkY38XTeNxj)y#wF3P@lsv_h0DDhS${C!gX_ygoNI8Gvy+JG7+@0vO!A;{~T!ud%r0Cc`MUqo$P1%>}RjIF57v=>EW}5^jFA|p*~AWQ1Vyzp@#W-56i>5ivdjtn^?wWGkQ!fI<Z2hVoCag_eVGL8AbsOV5M+Z2X!y7w5g?`Cx8+D<@!v4S-Z*jBBfZ5B-zzXy3Gr@%}_U%govjWW;p<9?!$2J^TEf*(vcp}4XsTgtQ`w&=M*CCj|Vhud9~&ak9JE_s|@K>uulBD%ya%BXZ)=b{-=GqKi-nbtf95lNIL1P6B0k~{I$onTU8V33|><>6QZG{K2jT@w`^^q1tUr_*>;cP1M+d<>nfo;F}AwJ+g8hMZ4&mLrp#Cke;+{fx>(WxMJF@ql&-FgWF22#ixQAVykMWM=hN2px<rSyM(c=p>crlzj!4oRrbZw0Joc&S^siX!N~5(~>%@Mwo!a|vw*0s2vB}HlVgs52gEahXtt0KmDgHW~UYC4&77{$@J?mM5$K1d1;N*NQk41Gfn&Qc?!`>%72rRQB^{LfT+j;wajj5T{qfBZhLa5o_5ngPgW@#+1W~OrRuUku4*GJIWQ)|~k5GJV`z~B>+WQ2%5a6ie1HWB-2rrqW_ee{qTe%B+qo;Bt>vStX@;c^yt{5`zqu-WP@Tls{o*ESZu7AAE-V`09fNyp1HwRwaZdTf0(K4Ms!RRh{{FV)}4JmuI(LQ3mglP9I#r(T<lKb<{lf2e+f`bg`qke3Q-C1ehWIf5F{v3=Zb+ikK0#2uO1E4-#2PD|H9Ko{gzkz$US5qN;J^_S1>d}=vYPXt*qucalVUSnjM?Y%7Bi{=T2(>cAMM_v23@-(rQ?+F{V;v<e5j=-)aD9d(~>SKO_<c2+bHt;*v-EbI`<u$bV0n|Osl#D~jW}A#&yvaTC+r^*GURGFNs*4oU)KM9xRlz2A64u{5jduZ>*wgd{^}3Lr9`ifk&9C(@(R%S{w2Ke!*V?qJQ2e9*EzDKb@!O{b&bC={VKr#0-8?U;0mgdmyaczb2-VSG)hIAd1x`*Ytl(j#8xE{=V@(e$-B=sMN;hV)Sn0-GoaVuWm;u*fwvF{}%*bgL+l|+(y3=|$%^xxQzYseCxtLeB!m4pLN@!``fZXIC&1~H;bQ5y|a3IB^9CS-TGTlO?ImJBGnsi{r;tX~)?rJ6*IBV(TQ@s)^(ot9)BHEP6{>{+u;;^EX$n(lbe+sMcX1$|PgI1_-Cg)$k=}tBia-fzjz;wJ}9^O&vJuHttXJ}H$)@X-Zu5~J`8}Hy|4mQD7Z<>*3<J}eCj3M~cxPiJy;r$B3_QRykHwo_)rB@1MI^`|XTVbtUp$?L3PIqf$@!cA|`EHE~e76SO-f}H&@mPvk`~uA4UluE{*0x7Hi<P$hxC!7JtfTGa6|}>A+s2Qy3NA0B+cxACr0*ZkSlg1nr`tB<{aC&FNIoh*Rqf<|)14c*XBl^Hs3KZ1QP-*^js(+0H3VFZpTeG_7<yon*_6R#;=YAKM~S1%wa0E8Jz!@z`ohd`R5%7XhV$=u$0Yn-=D5tA=eQxvT<*9k<T><dv8&eYVb^lUD#vQaYS%R94(ATXla{$3cAaBAxt%^|qGKaqz{EP<YGhutT(7w1J6>bgE;e*4#4g8P$9HUw!`3+V1MX*t`yE_fGJK<htqg4wVN+du01KSGv}wz*gY_IR9U`~_rc20EKj&aJBb{TNpRk#rA^lE)y(Gj`v8_sb*fh?$&IM_Y;dg;^3E*QeH!*w+cTkwWck17J^{?G!nl;Xcwd-l;tIjW+e{pWY@2k#jmU#nq2b(V}v)gig!m!>l2b|wK>s@iCasC)^HGT?vR{GZs%U{Bk4wK_*<thp@17NzjO7-tKfJ0rQT{FYXIM>9G=g_BV3}?F@am`QNnYz<;U5L2`w$`=GwGuF3K68ELdO6&<_gbzR*!^(b&E`IswaEQ(4qNBifZyjSwtFw9*@80PbZuv|lk?xBOEE2(uV4?kJwf9-YJal%M7g6}4Fq94O_~IEGMh|yp1TmHj7^D#^xMPT*F7l23}-t$b*Fohy8?ESd%SxF|ITn<=Dys$$}(5!-^Kd(1}o$STP!lm_3vu;I`{psPg-U@!;NfSv&@S&_bafwEc2H8UBJEW8u$Lxomlm}%8%RZ)oOnQxf>b?@@)^T`F@>69NIy<F95v5bTj-T!KmBVeT{!4;BxJzRPD8!QeDF_hq2EjjyZ|rG~;q7X@A_bB!AEDP7Lp*IP!jWN0~kh@9`JW$}WZCX3z>=+2z~iICLSWTBzMr`UPC#1?+zT`(MERQ`ue3HJPq+rZ^93H^sR}yRqsl*R%Ukj?>X}b6Zuio1w~K_rnb5aLhTJ&j9urz&^!XpJMH%P_qqJvj0jhYbA%S^y3aH?ACIqjzg_f#i6&dPZgKjo8O{0`&`6um|42%W;mXG#&e0|*(aZUp5?EQ&tE^^Y!ilyO~`Q;bE<CaGtGY<!x;?8e;WB4n;CB6I9)kTSB}%y^wIu(cwda%%n`{^{6?3s`$GSPfIZpWlhYQmyNmWgS>jLpt?#1zv5RNA$^QXvhXfOH+BG`Q84RhO7wWH1EnLq2{Y=RI<(xK~-8X^%mDoim_stB=b${-Yg8QL(j>~<T-3=z>+*qTpl-vSRyUD+Wc2i9%IJCk)jUj~|<F8P`aVn^lWG?&Xvd>m_v&6FGvqADX_Ay)gIfl*Ir#a`}T(=C>_7298yO5{Fk0l%;eysUW@K?m!or)iO8T=UCb@l?^bymaN*Ky*$;3Dqp3UFVy%LOE5Ag^a0>_+Cn9%LSD9eA)W<P-8M@L)Tb2TNrhtPAsCx6sXIYPnkJ7~n{E6akVQz`ypV0gfElRyw2<up8_-{5;e#+A+>C(J|jK4R$8%Y{z_8tm7KTbtZHybF75xdB@$3`y6ZW`@G{3$K!w-*!{9&i{njalw-T&GskE6Wk|mS*|pQLhyA|-tkr&p97h2g;P&7~t7Ols?jm<LXJ2QgGmlMQXCdynDs%R5_I0H?2f-dEi<_^G;P(~hWzO}^No-zmR=|#jo#dPWxRFCIcV6XO>|E}=0rr09D(7lI)4bwbhqO=PH()k8Uj%#&w`jfPe3$OhLJ2j_{V44_xQ=ky!sT?Ox?)|4fFoV~Ty0_I!j5EX8Xs%{yV|-sa4gd`nEkrwSY2GbIBc+f9_yOmn&P^|RfYT(xTm?6xNdS!!|w{%JIRILhh6u=u7Ne-V{A9UJk4-ZVuI^0rps0D+U9!IwS!GP%o_{?W`}Dx$1q*rv)?BSzi=HepWSZvOt;(hqg%n1<BoH;a(mtBaJ9lWDs^{5=sE7u?g8$haE*o?=bngK&UDXqFLTd#UjuU;Tx7PmA91e)BunOQ_XfZX`soq(eSmAV`*HX`&+eCDwz%JPZ+Gu>?{R<S{tWi3=qUFgcP+!C?uO{7=mg7n7$!$&Mo)_F5nULahu^~JL4cDqB>$4=GXCugzv1jx0XrUcM)YOzD?A;dFOR+|dU5m((aWP(MX!#&KYE>~ZS;CiTaPdL$>@#IFGjxtciZTi*cs7pMek+vR`hFls=@EOc-jTm-sl=nLG=FU@1l>u97hV_@liUDlVPkU(UZz9)A&3EfE_$tJcB*GJpBOYdM@#d^o;dPfNKgrRRPZREbuJx?DqV{bCYL<XA@jxceBr(fcI+mni%DIn5^e9&(nC`<at%cd)4!XXPak-e)`1oh3A0hdr!UR#~20EDkd(*&Cm;&9+LxD6f+>E6t)}efS7Y&hmwt75i>JpG^}aH#Y_a82D>HZk(k*r^J5-o*EN7!Vy<II&&y&~#@x;JzL>RmemrIahddwiGXK5_vpwdknA(_~F?(V@W7naWqcIJ!QL%ZknX#VOgxF+u<;51pmc*9D_K58pJ1KTh?C{u%*zs_YnL#FgMdHN7yJ4;)p3GRva3RAx7%pM>7{kd7pCgF7jLCgHMlyCQPOHo~izuz?z;W(ixQO8z&VLQ(xrX!qBl$-yGa>t5&F~72e>LaR&UAB}K`NQyU*U5-`%mILCvlx8ah{Vnhe=%LNnD=`IcB+ze?38V|DItd6LPAxoZDLMrrhr5PzS@coZDJ<KgjSNDpx$H;T;T@FhuEs^A}Gse2~f&k3+6hisKyTIOnjCOI*k$E+ijgypF$=xDf3|x$0ZUYS7)r<nuVEt>(1VT+eF$3e&ii3Uu8lbT#%a$bAPxDrFs)vXgR?YjjL%lY7|xD7WOJ9RE>{|0uWQqx|k2b)2OPDb=G~ZYBF`$f1?|?Q+;>J;R3?&f(BGobwzmWe(>&fc*!s{{W6TfJ2Mfr`U9}|7{Fcay?gas+AmPCD(H$=k}zI^BhB}=Sudum0=b8RB_FFbHD9PxdBq0duxBn^CFIa5tnrl*I^i!IE;OUX`dwwA7e<R&*4<VOvq)8<y2!i=2%WOmP6aBXBqyL;YNl#8EzwJB(i%8@r7o5BbI%V8Eyi6pWW|s{2d%;G3T(D{kw6_-8i%x=hKZtyK!hKyGzM!yu|Q%j^9<oXBlo}xRW8})0J!0m2>ODCHCdqx^jKGvbzgGae(s~#Xh4r?I_N3l=k1k@H>W-zmsE*<R1P9NGXAvgrpImaX-V=44+{CjSRQ3Pa?aYX1IkRVamN4CNtc^n7EVUKR_Hm``=~UPP{Ld@+Y%IV-b8_<g|COkKeeL_<nM$L@E(*C&OgMpk$^n^hOh~uR!jd3=z{9z*u&njzjG;mEGms4&|JxoLjh@Q<Zbu_T#qd$L>Cys+@hwxyAZ&oA=>-`e=VMPBP6a*uP4{Z47rZ{EFrn?B9>yy_QM`+{Tbv<{NJLT5hXajv2)<8#qn_$8X@!2JKI&9#JF>^^j4>kfZ}!aC<&P{<4DKw1VHXg5R{lIG-WC-C!<dFxPXi_SwWSw=vwp@MVr4%Wg9?nZKF|$!9Ca+{*cH<@epnp<6kht(?}!K0c1)<2YVU<z*kQ_SwdeVtTngUM}6sIix8s`%sCo95a^RE0*(#<s4$oeg$aFf{bo73o-^nvYb}g`?9Xb2O!I;Skf~dbDnpw4!#Sk&v}sX{2XiLBnMs$Y0b8xge5eGvTWu^$X(wF$!e09p1@L&Gvrs0fBY>Z9}kHtmUg_7C7-WCKWHbGLwfOiagVwH(u-?ZR`C__hFk@6KbzJ1H)z($C$(8`xlZ3~BpFWmBEw&1UW2q}sCgGR=I)jIWeseo`OapJ!yI8~Gs>yNuQIX7AvVk;{wk9iYA{ysV7z>pd)Y>Yf8+6IKErtoFK5V{6m9}0css*qDJ`T%0i(`kSkAd+aQ}^C7|pOJ`{y(KZ}ur+cRS7@oqg_u+Y#uqV!IdsxEDQFVQ(f8FcH5}nYV8{sYi>4cqK#WT}@6WX@`f_eZ1D);bG}P5d-P{Oj8wLu-sT)C&<KI^|))?Xl1m<jpEqpK|Y45;ag3F9S6T^#<VDw6Q!K*LH(V4XSpdS7|Ug(Ly9i+K5{B6S)bDmT5uP<x>3Y$L%URous&Wp8&CecR#L=kA4OP83Y4U{q&&bGxRW>XUFSIU0$-OAZNwOH2x)G#FuX>Rk!)lb*+!0$YvdaRMoXi+agNc~=w}Qvh8ZJ_3S+D>-k50o26>!^s!jP1*pa_5-Gu*PcC5`!(!3M6?@VBPE7Fkm9{WN!+Er{8i{YXI6364QMm0lR28n<2dlBXau^j7Jt6*32si1X`{e4nwL<r@wk>O5;e`QGHUlETVMLcqt^O+*%S|&hVoBX#i+`|3~8Q#HgDZ?cUpJRAE!^sS3jxoUuB`%8hT#Ha^W5A%{V}*D6!nsw#TQzn5Y+z%QmW(i^s@3%Avo05LRlmJ-s>sp%%nEUwaJl(}qvZYDRM3HX?0R;Pm#HX7mme_JM@4bpcOuUcwALiF%PM_SffV#kE44(7<TE{cY$0>45W3+x=s&^cZ;#*4=D*A4-`3{;p6Rc;=`emf8y2=^ES$=6-U(XzRl(%|Z*V_Ow5`D%&7cpc>3bMycB6cHJDj;PwKX#(Bx~+G8|;(FXEXvnit90!sgOOTVCitl`|w0l0x56MDIJs&IL~_mwz^Fe?cm$P=xOvadV?bL0Zk|eRp@UFFa|Ph7|zt;JkW>pjd8{Wpb{4v6O4<PR$#_!OfjYsr87nuBaJb}Xk)N(t})aYLXzfIyQH99(u`b@M6^fvKxeT-&l2gmpp(TS53SY>w9DdRumbG{-Ry?1G8|u>)@)ZJ)PtHQi%bJ_7}O2#1nP!10j<L+EF*&`wBfc~9(FPP2SyN0Y-WWe(lfh~C@)*yX`FWopfXZ9?{rQ@5)*MaDdgkuOb*YYaH_FIahrqICUdEQH*xcc0s3mYsgL4qgJC2!HWH@~CP3={66n{R3+aF*;wDH3+==!0H8@%Dn4p<Pb3Uy|yd3#G3cnY4UHUs&Cr_xr$k$1ZU^t4Px|<=bg+G8j1wfqB0F*Q$KE*yyky|dKn1F~W_o;UXlD~1iJO=kMj`IvKh~Pfk7aEBihyny#t~0kx7jCnzfZ6z_%1E}w=*TfjIYuXrQN}TVMd&3h_(pXz_jG+41K&>lf!dAUQ10V)d`5`>2Y~??1O',
    'RSPSerifItalic': 'c-pjm2cR8A)$q>j-rjq!dwYMkzTQic_g-F-m)?5<2?PjLgwUibs34$-iUKzD6H7oL*btC_K$L(Dkg9;xAT9U(XJ+^Ay)OjI=l7%YZtmIL*>ldEIdx_(gBXU<Gv_cYvwm!NWHk7K{|gLr?c)Ib%h-acY4w$3$1==ycQVXLzZ{!hGT8I`nv+4=a~KA{F*ThpZk{$>&M;^@+`oR)aT`u}XyK{b7)EtF!*HM9wqf@P05?K^55uQ&+s-q#K4>-dGK_fv!<;|5eanW;>9e$OKl3uQ>UIDqey9M9Pz1h5wjX!$>8h`nehuI6V;IG2J9ll`Fn(<Yp4TsC81}v6Hk^I}Rx^Kt>vQ1#;PD%d+cNT%je!5v*TQxC3A=WmJaau$g!lgsxy}$;S*(5gu2;3|4BdwqmVFT*%+sH=+(kZL7`^RlGndq#=M-EUe3dhp5&nbc*uU5R4u9W<>m8f|o+~pg|Dg}aJ@9uIBV*2BIQpjMf8;xdSD-85DuXY@%V$1d#>ppRMr)ZO%Cz46Wrmq*{XVo}(FpTXCK!wfIB-8gF#vy-zV|JBC#8(VCdP-an0fR6S7X05^CG^GiQ?}uv7@$E;F{2!v>gxs{=aDNGaYy<W27wy-{1V`#yV#=v<p7X!sox;zB=<JY4~>Nv(XkGwZ+)mnE;EJ_)#0nB>vAEW|Fj#f4>bl?1Z)%Xylj#{v7<fwM{bFqqbi$ZhQd~_)vS5$^W0W+ZZSN3gbJn;cqi~{AtGiPup6+v9(3vx&L47DaHcR+>U<71di5lTT4?iA@n%F|1a7jj2bPUxfClH(?_-*CWMC>FMO(@Y0*N4`%fCa7(Qz=S2r5;8EG_>V3M=i&Co^}%pS)mL8gx0RzZ_7!T%4<Dz+eNh3~zL7RzQ{#wy^`uNmd6c01!dTEo}QTtfJX&SfmnkoZX(%vJP%+O#t>tPiZg5e)}HM}=l){#irMg3fPg_y&-H^8oLwnF>0dDL3>Tkq<l#-?uYqv<K#d23i=J1>SF9{GbaH=zhk7OH2;_T}1cIJi!K;Jm{W0yMoChGqls7&mHi25sa+@tOYdYuV5_>L3@v>Aw5%Nf#*mDHu81GgPvw`==Y3*d7f!QXM;{>m>k>3*znaeudsF|i~h(|aVI>3pt+bnlmz}JXI@21pzkF!FQYR-f1Ww>Jo+5;eF60ON2bR7hAE*p7%O^<@uMkb6fD^&87Ec&^Xc1+3p+q3=|PX4!tkWQcoo2+Cz-?W-18u-DW(l)K%Yh7-k&lBYzBITwov>`LJLAmiQma*imfpf!aw#zhFI4cv>dcFw5-@phqgfcw^zJASNuN0Ff-tHFdLxp(BdMTJil4IzqM(hb%>wlmUocWDfY1vnnk=$?gPJs;&x<Tt<Qq5!%U$|fuAan0}G77ZfL#q8u3n8Xjb@(=qJZr2%m#YKlmA#$pc1bGv7uvv<F>*K7+o3{s-+v524?pzoJ*s4EEpvuCW}eWzDRI<^7-V-{5~YXbrl8zF;^Qo0*}WMFH^tGV>kOLHqbJ`Y!bGAUc4aMSn+i?8JWPgJI=jALl?HUk+M=&Y-u^2WS=XzxpkVi+-Ln%R6G~57WOtum8CIeelM>7kv7nr#}hpq^Gw7WrJ{WEy!dY8_9k6TKswV`+0mlz5#z7e-nQjYz>2N!#@^!11VwfeY3o?ivjm<pw9v3ze2a7Z=x@v8_?D0$LKP29l8`<gDyv(L_bCQ(B0_M=-co{7vl!XBf!5-W&mVi5wn<C#;gG>HZx~2d%#=1fVqshlKC2Q6Z1{xTg>-?x7VT@(J#^U=pAM+$o#|1W6bZFSD3%UTzePEkqT*%8Cj4Ul~4s$Q70NiV`vpxjW(c-=vee6^nKv%&(S65O7uf?JNgm21N{Ja{SO$k6VNT_7wCKFJ#-uT8Ttge5WS1;LEk~2Mem~v(23~l=sa{TIv;%oBnvZY#sMC;opCZgrj3a*36SeaW(*{I9!TLv@KCof+n6(%<ItVpsb0f;nz@R(n)x<!HtJ{YV{V7}`5^NvW<T=~bAWk)`2+K3=2;M~_hCNPnJ17FMUe;jP#faWT_}&{qd90CO`uJvjJALT{u*TQ4#vhjz<8KP7(eq{Ccyj-r20`N#2jS8%;QW6G*ApQL!NmKeCWTy%=#141KOvHd6ns7-UNw%gBfPtfl+^(S%^50e$32aK42CgmKg`FH455l8Y!8jNW&~gI%Xv@Fe^ZltwKg-H8L^lkd@hh9L#!TM>b{?axtf)9J3X9nbS~~`8X;v=b{>OKI&l3L+#8bP#1GC%%_V`4|5^vW<G^Rm`|c%=5jQ|d=;%^zKoVJpFwk(8_^2pOK2(c6||hW1$_2f(Prj5%nv}j{s<k%{1EL#1I&pi&RmBUFe>J5=Cf!X%)+;rZss*+2~sod5aE0b6_`s<A9DrFh#}@5=zjETm`RVIN6~N4edu18QxBsD&_m2O(0b-(w1)XQTF01}dqHR1&uEyRF*@cK5UKr=F);Ul{`fgW6+ea;<xbGocQHz4AI$lmz-)aU^va7&g?R~d=#!wYo(3KB7tj~aFe&CKW<Em91T(`N4-wW05JzlBe&$#dWOkqsvlE4xV^DxO3H*VRQHnVQrI}M9HrWk&{&Q%Oxfb;I=fSVI9!)b}M2ndlK<|G6En@x$ZDYQRwld#?DDXCP44rZ|m@(^_ouFec2Ko9j$k$%L_#qhUzcPmqLOSFENoqqqXf9fU)}u#pCq4zAi$964!#CmY;dfaXt7BKQx3YJz_plGMe_&r=-{vr<=iFS3D{{TuJZ>qskvpC{gFBbIgu9A+R@N>XmMxI2mTi}vEPGhqCjY$rX8CRMXXUTS-&e>LCWTj#P?QwCig}8qiVce66yH(Yq4X<L%Bu1h<;lu(l$R^7RUTB0s;*IeRrOufPgM7+d(~&EFH(P2{U!Cc)IU+*t3IH9QvH(p9~xF;(0DXyO_yd|vr4l=bDHLS%|XpG8VD=3Kh&vp8+8YCPwM`rds{!IpVqI{AFDq_f3E&_2Bl%pFlks}*kbs;;cmkNhJ%J@46hpAH!6%4W5Ad<_8F&)>x{dMXBsaue%AOU<F|}&nwFV1nRc1ZG+ktR!8~A|G_NpkF`sBY%Y2FXYV*&`51Jo0KWiyl`YjWd<(BQ1lP%|1F1K7`xzX|+tH&C%7OlP3xz;7t4c6nVXIMXB{j~LZThw-r?WeZ=wu836*j}-{Yu{i$&i-dd!LiG6rsG1#rybWjZgH|sz0>84IP=af=csd`bG37u^Cah4&WoK-xdvVHT`OFhT_?Cc?t0EW?!Lo)kNXk#A3Zit(3AF@;5pNCiRUWMmptF}-0t~>=P}RI-l+E!@2lSTeRAKZZ=r9EZ@ceg-);UO|E>Nz{P*}D@&C#HVqj(9Gl3fd-w6C5a5vbXKrj`o1p9*%!R5hC!Ck>U!7GAa3VtVeSMa{zfsikh43$H-g!SPw!oTLNe1K2!75;Mm8vaK9R{nPW7m=lruSfnI`D^4*l!<DhCq>VWUK+hR`sL`iqI;vii2f$}hv-Yu_hXuvCzgs;Vgs?s*oxTZ*uHpYd^El&zBYbr{I`kr#BgFNu`;nWaZ=)}#Kno%67MJFNptcmDO+ko>dMq_)0Xsk>3cJ>Oe%9)<}X=8c3t+a?B8<pa<}Aul>1fgvE1`{WqvaMt^A|(e}60J3+_U!P%W%0TvYgL+eF)vwv*caP}CQF#cZ*=I9^;?++Mt*_@k1pw5fD@>GINVN`EY)vbvlq&nvGj?<nsszg;<|a&gsHy|k97Ev{{>onE`U-P(S9`=2_7I#zUS>o}+5%8r{l?&x^1<B3kxY3Yo2<~wif{B`GFI^XLucXf6x?%LM%v97DTe%bZ6u6Mc%-SfKFcAwgPW%nK3Pj<i3<Lnvgxw7Z}o|k%cy$gEJ>AkskU+-hRhx-hDZGF>y=l9*ycd+kJf3SbN|APMC^nWlA9auPU%)prg=MP*q@Y#Vc41AS(CEy8zfAJPr0`NDdLu{y4vhX!@ySqN;)C1N7=&ic88+{z^oOu)e?7<I#t$=*bfW>aN)f9ZKSdGQw3WZ#*5WZDw7V<?=ipOH;q@T!*-R%2pz=@T%7u<4-Y96<r^+Y`Sr{r>nsr$}?+KeAMe9+YEU<YgNlzo^RGNn!Ia7VBb!hx^a`jgjxE<D1_%m{C1e=Ltt?@5841AC1m_}3)(D_|ofIOmk$uYy*)hrnlgTkeme$3Rbi_&J~S+}|6|QFxmKf4vpX)+P9Bv*34$a5;K;Z4=vl67+?g&39^~KK=?`$^#Ov`;NeM_EQ1rsTaZDX=3V^;4d+^wP18eg8yw6rZ-9OXP7SvoFH$<4@q$P_M?o%v&@YxBe7S4AAo+E{a-1;A7#EE!0WHi>i-GUIr9(c{(}<y4d%No{of?<?#&Gdq!Mz1?8hOmHV7UQvxy2IBElF_@YPsMq0nQH#a>)13E#tVo`|P|+*eYBYH+1S#1$Hdvjt=y9sq@!j+xLg=7NDmZ*Vo1Zx5C|0RvWU)0>s3S6gG9`Jl$8Q6U+=j_;1MHPhjLu&$s9v8A2mggIiK;ud|=h;$COwHD0V(bHf>2k-3Yu)?P?nfScg8FIXoj;av4!;{q^??C%++mSvN8A2?oxpL6YAkrgj3q?FIGowKHMtnDTXKmo&G6PjRA<JebA3UYO0^|^?t3^vVOsOf_t0e#e&1{$uSgaB*z*jVW>iH^`A1ZEL&9Xzsjn?mGJwZLTVGbL!I<9}us5@y>Avrcj!n(n^EF0_3+I>c>GWhj{4iCcND&B{dukv^1v`DjMsDF8`hRo?Wy3CW)5i(KzQ+O|-3gNlE#V#jm*T!NuAsp+AX4<SIKO38Q4I+a5gsy?2-BF6e;KX8l7>JVF?GAgj<^aONIb7>y(RJB1NrXqW?aCG7l_h;V#}zk^^q$)mE*`fvHSw_}DFCd#5byW6b1yDilb_z%v*J>4oVt3${e#ZhhI7Y9F5Ec)ax1)*%B@?_AmBM734WIZf0_BA0Iwe+SW57>z%y(1vrmG*0P~{R&#e;tKJXsz0S!w=Z$G{ZeEc+_*N+u?cJ`>rV(^!xgJv%k>8PRQ>n>lD!MJVX=eE^f5l2XdO&L9hl)kV5+YpEKd_+HWTo;y|h3_h_{n+ThxySU^kSQHQSGa_+Xh+6GyuOQ$%)(DheEKthC&h=-8x-lihT`uO@RZAG{L41J!@s=X|1;AtrPzNHdnbqHbNc^?0#sWxfzJ6isQ?)wRP@2Thq!#8WvV-*scygoxt4j}z!z6!RhIAYSKL9E(OdOq6`9f4nF}S=v*xompvQJZP}Z^d&gSgB4hhpYrbL)dUk^;**%&h-pZlo1MMR7BF6FZT|C$7Ug}J^3ewPRbi*Za7x=(_>a9RU;0<{<s(PHc+7K4d`&TigKEXMOkJk>`nMntq2yND*H@VV4tL_~{mmjv&l79%2BjN4n_H%ahkm~XUDaH|Br4`Ql&8d%{wB{;?EC>(kgqO@i|dnNb*=)d{iD<$}&%q;@E{`Rc?pFqBu4?ct^Sd8OH?;S8t{{Zt^j!vRj7~%V7cv=qG8tFR=y^-%^9F{SnyyZVEZ>^?9P`thPNO{W>3(^rNxIv!O>$Q4nL9iq3SDBQ=g6R0LhO0jh@@7Csk+<k=Aa3@TQc*QRUln!i5z<ER1FZi7I<+0rVc}Q|G-nCsql2i{9B!yqIz4M5UL}~x3I!jQ1J-EAv7enQXN#*pvCKa*>_(t&x#Gf7d1+6C<MNy5*xK7|a?BFcxOcJ5V^UzH(@_nE78+N5W$VaA#|>!hrp$|7^OJ=|$96BjY)WC&Z1EIL0<L-&@A#rlqc%}l06eMmcZ$;gk}&2JewPG)8Dy;q-zULefP4pq*Pkc!O7Me_&0wVaZ<XNp0eh$x2KcMM9~Po~W{W~rQ~c*#f)47B;g$beRy`Z%(r^7I>}tr}`yh8+MD74TqG+qthU+3zw0><!T!@Nhs6hgLpLK<dpl=1ys=tf9po~@ZM^p{SJ5<*R>RHDk1-LR`@KIhRI0Yb$HDrh<1Qm=0>H7xv&6aPHEW(Y6_*ZY1Boj*%u#hnV8f3NT|CWxo@Zmm;@B6Q*3FWxr7yh>tiF)OIDysvctllQ+t@o*{4v4b)Qy4)yhG-#hz;m=QY!HhUvcw?STB$Ig1{GukjDYV6N5fE*dsc_<<YFWn4zb)KsE>-cqBE(E9iiInx!oeB=u>nS3eZ;^4d{97-4gWeXB*HHsTLKW&+rZCLORbzL|wnDq3a2)(%p}ZG1A>lES^m^``9b>aR59IQO~38RL_rydOj@b`PXOl{e<ry;@wxW-<0ltWaed<@d)CV*U$~X^>~Bp#HWNgPdpU6%_>*GOc(hdrUP&T>kgT)QC3(s5bg*g6!L{V94E8N^$r8|k9DDdhNE*K7Og+B{*<aC?ek{9v$ZSCN|gc`QZaO;r(_n#gko?n<>w-SpGi>~@U4Is$jI&wOM9tB@xWJ5P7XhI5cL#?h&nFDFGPBxvjn6e=Hr{q36qi6;+L?mqcgPK9?))drc-wAa#c8D*r*TcWo}JlsvIfkAYos+&Ql}b25Q)tFML5CwtSW^IH4>N%-cR^OKQ+}1PN@+gIno5SS-$i%O%}>D;=lBqHg{H)6iwzK)LT|l(T}nRwIOwSPK}=iiEj?M(QnI(=*1^Oh+PZO2z9Z5jSk%;^!JzbyHbeCP@7D#@y_t_F@^uX+Pp;_KCQ5Q(TvcxSlWhCav&Gkr(pR5W4`p2WW_jQl+Q~j%G_dsp!LvIlYMDF8i+RyBZ1q!|zf0<O{e38j(gKQ$WVfb61~pFO8fQEPjrXxw&&q=R+-4J}~n(`x$sUte_cTK_qxFb|vz_x3aVZ`56ZZ0I7dM<eRlNl}@ErE>|nOf<>RbOlh%zAIq_TCTj-m_&DbZ7+5It(s1ynR~TJdr1$CkeSQ81SV!1Q?uGlf`UfQ7#R#YGQ=>C%U8B+R`pf}W!9dlMA;zPt$rnJpeoA&>EI7wMdc~(kYx;PyevC6CC^3C9HKQwby0_Nb2zBw9xA7Z5T>+>=AnZJQRMHS3&C)teSlm~?Pw&%XJpv-Y@cxc<2aL#qIb?)ypGFBguSaGv#QiNM_Q9`4Kd_{1^)GvhMgiq$0A1}CjBtHhpkznKyR%IhJN#Ra3W_0>t+iqdS)vjz!0(daFGID7!a=&;pi;C}l&&YJbP4z0B*EVVPZqKnaKFF-H&jo+OA$0yrB!25-$d~ra_2HumYHggcL%YL>NM7_b;g`nCHv30Hg{s($z@N@<Bj2l-m_--?@#}y%p{&c0(`Qk!6&m&9WBO|LfG%1zL+1EiX>~1!|2+Td*+8R&ab*~<(hLQLo9AvbK$(&!iop6mi&UAcK8>@j?xs~KXB~XeZA-J8tyx0Pv7t-b`Es4uh?E}J8peXZTa@%z{$(ofdBN(bR0K}<5-~MCBVNX!C!%zSQEZag1;c-qy#vP!#0a?*xzX!mVk(-c|XKqQ0w~ea{=kO7sW_Mfcqu*OHh%N;4~83EJk9lw!m+a;LkwS2sPeMwVeQ`?>`FN&q7_VN#9-xegOJu_RmW2-=XW7UrO+YB>E^EuKyb9d-q86vmd%X8;=J+bp3u<^>ELJ@M&J3jn_9nbo~+L>n+!RC*l17#K%qel@k0>sF>aZo@sLCMu-~Zkm*Q}wSvpyH7bP=95`wY1xd7lU_zoBkvNY=2@Wclu{cb(8~ggQRXZjUxhyw7*frGMS!8ix<wYx#qkcI`ID2C?DxS7GI*7nxlcoL#du45UV`TktRU)Eh<Lb=X>b3KT*y^<xqDP&OH3O+F?Y^1_ZEZ`kUNu<&e*w=s0RJ;Yxh=QwvndB}68%G?o>$p>VTM(y#h^6RfToX3jw)J{qjGs1QgK9;z%?N>LOZrxH7Vl?D=%5=8VjNuJ}Nh=wu`yZt_0*#>cg?QI8gC8AuMwDh30JQ;JCsjBU*jKrqK&`4I-7|sHsszvWVC-*#29Uaug|4=%6!a)<ar!>Jy7rTr}B;EsllEXcQ<Uc~LS@5QxW*8i-em4w?#Wq^UrwOs(28Aj6TlCoeSl^>Px62ZL(1{!)u;rRN6D>v4kW)9Ri2+JX#=UD+CBK=bRz;|m5;813*LEha}@h6MitM)C1#TW?4!;<^%ady>THNBBQPlNU=8{v-)aG<)1$1XKy8JODrB@bO`p!KYufXOP3u@sk%B>>7+&L@su#Et+MkIo6YJck4X*BV8tNT2X4n+}K2K47<Y)u>XUPqXpyn4xd`k%Q2P(sY#GnS=7r48wr&CEQku2q<BtJ)NrX)PhYok&lKqCQ2*LqZ#L_RWZd99$I_LIH`tcS23DOl5yZH(`l5O53&@nP<cRLBx-qslba#2@rU?sDIz8c(P0=oQxc!x+qkp@g%zIIF`L<%)&UM|@W!s7ayO*|!oIMxs1HR6s8D*Lt_p_qs4A>ISSssq@M;D8#Bo-nK3s-%tOU5P^3}{RSgR;#M;9cz1=BOE>cAeU8Q7S-CGy$KAt-mo#PzKNMAvqq6&aH1BhXtUnR0Z$LtQbp9cAJz2gH<;jNZL@%P!8?3MPVo|KDy+fE@Og!0AUmyu4LN-8qpg)m*k|FbHrTY8w@MK?-t>ZtJ=hhJ}vM=y89q#MdDv&K}+yd8;~4P+`-pMWaNZ0L0r;!jckaVX5;-Va1(iB>tbj`-N6;63eoNe#)XMw$GQs8SY194UmHflnszQRR%#o;C_LO2n?D$5@!)Qw!<l%dV>0H+`xBL@+1b6M&o|H>akx{@Ri@JI$#7fJW=vG(wso#75<NySr1t3ok<O>7eG=eziEyBE5rsmAo~Kss0x?5>Ez|5}pLF*N>xH|YpLO>^$h#7*xMyC)H^aOXxl)s|*m0g_f#NaZJcC4u<xOBxNTI0GS%JP>oFB^AtG*B@I(F_<1)pwDId2?VATxrS%zmHsxmC!(X6A10LJoFcX?_WGV19gsF%si#=HOWS$b1yN#+$Zbv~g4Y5hb5a8!E1x4|#_+4Fr3iM10r0cx`c~kNEyD))xrTlbC^|9$-_RNie|I@CEXA?5w1EJRqf7Dy6S;;MZZ#K-VDGVZwL*seNt))y+~W(F|ehi)jAhKasiLcnb?_fN0L&@=xA%J&UH;>;C!s&|pUuo%Yf1gpr}|q@#P8FuFU)cm-xyf{6%Kz&hL?(9sRRIJUwMLLHNgV;)BRH6eNsA~VsMtj&%xLE`PzYBM|g8kxdaC(Dd)ADG_RZRK>BWl5R{sW_65(X-}Mf2wCmo-@LQmT2v*sne$txuvJiech8ai19NYtiRQ>qRWq~+a{1!oX~(X#f{4Km7?A5rgAO7zb3(75&bs-ewPG)nYpzEzE6U`0IP_a@S7y~Gq8e5fcFxfNbtvCEf#YWe4Yh;((Gri1U~@%+#|r*Vd~Eb@ZaGA^#cX?Ln1sbz^NbT5ufXAd9HcA1rNCX;D@f?5347e@7?>M>$CB?=|k7wWd5gxp5IA$KLEA5dnEXk68urfLQ^=zU#<Llf_Z{g5{~TWVI*(qr^$EvUihDL<{hY=-APuA4iKZGm%#*rNUmY+9gb#r-Vnt7Y^><gdHs=8InZ;z)?n~zIizP(ylH{itwTDm(Z&aK28+^^(^DDDbp!_HEZ%a)ICh3R%z^|abI;}{BY`>5($cx1NL&L}WDxN2&Ah`YpqAH1@&*zfVG$2-3N6iq0Xr-8%@Vw6o`FTOYcxiqTgxH~mkDaBN+V=c%@!l~@sSN`lM-v3T7%PKQYmbDGobi;)*AG<b@vQy*XiY0Wzl_7iCuh6Kr~W(J~os$lsfYow6y-o*i<4g98C>(lw9__i6C9WT6c~={4zQzGbb4857*Bk@<Qoge**lzNt{P_!5V-D{B8;U0<08l!f%$~&%pXWe3X8kg<22>KIuUdk(^;S@z6-54YU*AK^!(n#?4O85%vj56=5BW7?JDQNO$bK^t_<Otu~l}VL>(#=8S7rIC+6JoV%^)IsV&5pW0~Bvh^3)s8gxmxzXk~The;ArmVKz)U!3~%{j#cbkKFt$-#t<GKLM7`OE)qOIpbnOVD!7dES^AW11hb1OB%F{vD!+S!)h9RA~ve;1bbw0aWw^LgaFq!XnE3m(-t;-DI*ET{;d-RyfWXO>wi#WRYQ|+hpQRa<g4!%Imp<Y`i0Ug&Y<NP^C{*`g-K|wu@B^YuxW23aW#=-k1;iyZoA9NKLPB<<7S+_B1os6lbc7z9o*Sp3YqXzE6U`z<ja=ev<@$23Av2IOw`t=-mC5SY>>iIa>eEiuHN{zE^@DfPU^dO8;*%=g~P0Red}Rymb)XBGED6fwN@230bsIQn)#^+!nIj-##h>HoU{tzhh6?_IE9Wtlt27%AW-@KWF+tZ#@yH*fAQLK0xrJ{ZjnCFZw(}MNEL-CBnffu4+PWmF~U|YN@2Y<(oN#LkKcUB)TB0D)g+)N<0}@OF?4SO1WC&#eel;l3t;gVYb7PkU8FYF}cB@QfhPoeU`O`3c+wj#$jtFm$TO<;uE`K;cCp{a5^&)uNf)*XhyBhoUm)P%VLcdbk=eqkZLn$Y?YCie(9RgGuKz!ljGa_+qw#iwj5JnWpu^?eyj@c-b?ZRHLN^l8gTqQ3H}@Ax+a{Rmf(Mo;Jq#PlM44&kMi7d>A647g722#f0_mFkl=rw1=ovkIeO^CCR8UuA6(FYE@JzoKAvR01S7(Uxc&^*{pLXPLPl>Ou87x44#j^qJZ#Ypa}+MYtVKWm*x8P2RhNG1KOM0)rw;-Om(!2H32y7|if`Yt=06(4!>>hLE}nO}A|K+i96fbXgAWyUvBZa`fe%ft6(smyT6v70mwLJPENO(%jC400VW}6T1izp8UP~`;Nbm#9r7iFWB>1DSx|zbk#<%wW1oI1O<Awf>68vGvp)~t>PQvn$MPzl1W#%pXQ<!f9u>W(F5GC74kYE+V2eN`mPAx|`CfZan#R3Z_VKhnc8Ix$MT4hNHO_x2zVwNz~#PM=0h6Ax0Z%&PG>GI@#(5boL8=HvMhTWO<*^v<lqNleML5H%MP|%gqf_V=3Twa9Bt2zpUdf&pk{oMsWLP?u%&?e*l63KhH%48CmU1-J<%((b!+@t826SC&wuD%gBO2)GxG+N8`#f(VnwFSxnWVI-5N=pRs&Tw}ml8z<o&$4Pe?+JJja@qYAgxcokRDpuu?oflg+h-1;-^0$%H0%&yrhygk|B_H(C!C>agQjyqL#Z%OZl_{iiNy|bN(IIWr3{;snUuM$+Z*WLKF?U`aLE)(m5eyw2_2X13@OgHCwY$%sd-(bEohV>KYr6Ucf@8No`~eSg1XAm;?Nmu$}){=>1F3#ywIAk0Gs+%dU^fs^t|;uYjQ=jciy}}S4F6(9D*GjkXaKl2asilVI#9qSdeBD7NiN|8KaXES+ZlPfIHxl$+@6ClJjV>C+oJAiq@iMWHPyYhp&4zn(<d69v;OED!bZX$_!72yXJ%-!PS;`_RaC5V|TS3yQ-5$GvxhLsvj2h;?+<&6yQInn&x3a|I8PlEWuWSK0e;)<6c%PK_ARCdbl0GAoYA7a~nW0f#WQUQ-$ONmy!BH8GIIyMA0Fj*+1g5;-hFNOfOeO_7ENR-M0Qf&)MtLK^3Qvv8JSs%fS%kR2GfGpi-%IK7Ed}1oJ^Y!*STv-OG6j39V8sQ%AJXa>%0aYD!D1>#tr4g{1D3Rvf9ZFRdBevo&ZjOPa|MagI)SCptHFM;7HdS+r-)n75-}q#oZ)HT7d+W$!k+evQD}fKC>?p$TE-0sCK5i`&@xwVda_r5W$&<a!TZ`rl9vBN>7bhMJ9-{d6b<6+}x$#E1ZqP$C426QfxT2hlB}RjGh}L4{nUI++aht?n!?t9UyW*CKfn>(99R+G^IefF?WQwnWO_RMr#s8WrXk>rPjryFN8N@$u#P{N{z_EsKiCZ4Hg}nCInsG)A@)S+w=%x;J+%+!(0#5BV}92`X)G!A>sFqL57#XV{0dq+s%>;sZT^T*;wWX?lIuo%O)1vJ||-6UjAO{XJ_dv4V@M&PyQhKU~#xvNP(Gb&dE;xumma#EVWiw!C9yd#$oCt>OzlkB`a*yq$U-zZYlMCxjdVfm1Ky_jJbmW~&6Hk|aPM>TN)8r!!H2KIjvn*iUV~0DW=?vG@U4{jir>{0OX>>}s|6|C;bwcK*UM&URd*zVy<6&5I>YKSm)ZSauX?SoVK|JBMFwvF8Hi%Oz@_>TA%5s67{;Pw!}QsUSiB(&Qbr<pT8Hc}?hx694amwc-N2mq>+l_hZL5dsa%&`_FFn@rDFFu&fDvK!QHHM92-jJ*(d*5+8{7{(@R?0s2UQ+^dFr50KGDCkvwurF}GWDXcO1B7R56d=qm(O*PDaFjXazQ&Q+TK|fR>oKo0n;v38w1X5rcMp8Mo(`NIsNF%qnj7si8`T49|spRAqe_<q_&Z%8in}=0u93H(&1`ErS?6h)`I=>XZ6ZNay78pm2An7;Ccj4%|t?Og8ElUS@-mh^(c_irM+7@js$JT9G8$o>&Cl3=HU;=y}h51#4eR#|?<h$a6ezRGnI!D8^q~cbhz9*<VR&XwP!PT^X*WZzGBfZ<^gt`x}&z9W^g-(sEschDf=;cFWyT<(scvh)W%aolvYtD4UV`f!8L$Z@MX`S`gHO{C@AF%p82E9sCTvD#BNmoXqhV*pz@EL2W;Ax(E&c_PtE}Da;h(DQUWvR){U7-@4OOysW8~-l)^1>{oa5^9VE{xEc2J|4Ej{@|;?&iHosgK{nUb$x9FG}$HU~e9=4g~%r@QoE~V{}E}|C)Q~NwP9f{$KI1E6cV0_J7SrM63a>fW4bb^VkGiqUA-q<q(_~>VAnvPfyD_B}x>L^QQenH<x2dwNjzi+cL?Z1;e&gBvYu>GT1ph3Z^co%(7|~i$Snu*xl3T>#J$?VD|j_3}=h9X*!Dj@rC0)y<MA|zkX{@pU@f&>f{M$er!j=nliD(%z5XH+H}>yLC@%fZ{a{{!z$ir6fGW+YA?{zO>Ot2V7bxJC@TN^6rG6cw_<cfC8koT6b4;`F3c%a8W}6&fUFL%;H+BBBDqq<ArB=>rz2$PvOrc5Z-N0j{F(obIHGrGl=NGW$U{^jADa0S^DBUBDg1y0e{kkb3g^JekKtDV{vMV0L+!+GrBE90Gt)(CTaNHwD6>cr2b}J!+LCIWMyrAm%5rwT7%ZnWdbL`uh3~9AT0}EFCHI1rQ!bMp@U)flf%Z~(;q-*R6>s`RYD)z?ew}AT=med+0`xaVGJe9nI>0Xf@8DO9^VCfKD?Gn*3Od{ORmG+M8sEMh+Y(>BMdIG`5`Oo-C1Bm#!qXV#DOjNnMxs+GJ#l|Rf>J9aKo6iM^Z^O_=nRF{-#JR}Pdr~2pE!=%BH@Wg?iZeT9WTMJa;;CqkplMb5=l6OE~h)Mt_GdOk$&mf5FiO%#9{%Ic^f1lOF8YZ%Rg+PIG7~hV2~^>aQnJK8bQuVW)4*sb;iqJTWo%rTw@D5Olqisb4a7o`gA$Y%7b8Zl?xXP)lNHpd6^GtJz#~xJ~lVLe954(@7%1>hy;EIA*)KT8-Ov-LS*r8V$vA*{{W+#ccZhsUr}8AZ(}A%0?1?pIR6IdlsU|_Q0b$&T?JJWt;$4-3doWNxu{O4J|SDK9JGE!{5Q5(CF+PQu0yA#YHpp)BvZ>3DvVCToI;~hVFhPOiJ<`mqnunTL$1zlUo>ZrO^?Q-u)^D{*4Z^#MX>m%g$v|*owb<Jbj}H<Wf<e&lwSwAQ=`f>z5Bw8dhD@A6dRl~H&R@k?i%uX3xU9RuO6Y8#}>0AUrZP3OCinVu+CvXZOcKfD9!BSATcUI*MLU-HG$WkC%h2ha&&Mj(J4u|8)9kLdoIN9+^i`ZKY~AhWt9q6WzZ-&l}hi|<zz5n!?6OAtF$^fSc*op4#9bMyKDaWJEnVVW)jvo%6VV95L|iei6@pEakEGkUEOjBb(5?-(h4g#%UFbdiu!3<A--ciPc3^AXz)`Sgu4$a81e2i@ta)Z?n{|R=(<fz`UcvFz65Vg(P|yUcu!Fi963VVJMkT|6Tw!fV11lOSsN!CmrZe6jT($#7K|W%v;O0`OBSuz6=)$Vu%cXERZDMLJ*KC&fbdm0bBNsvGxYe6u*_vi8@51bDW<6+i3}>Nt>V}!nN3>o@5)h?S|!)(?diDBOoUOXQ5vkaOgsRrJ`uAj8K;ng{RX8<qSRc_6|o{Yi#^@FUOsDMIqd1|@uW%)ok2}BagMV`inDF{=Bz$uGWwLMwQHu_Hg|q%{g$j?2rb2-RJ=1CP@4>*Cbp+}J8uR{=r4!#ZVQC6(ZTd=gHJhxA!$Oa{YUvON8^Y5Bbb2pSE4|*+@P}yhW;dsWJ;M#A;T&l2{efr=ype8O35hU{#41S)2oGRv&n5Gt}>dAwI_W|;v8At9yX6n`i`UtB$3iY>?N{@vFAfnZUy*B9PF5c(}NCSIk_&u_0s(hF&7DNsCTa>F^vd6C}vgZ{lt<`I9QVHRMzV6VJ~oUT8IWJ4S!bNbZBQu+EF<>Te`sAJsbefR_C!gL!4acGR6Bc8l~DCauqY7kK%45OJu5V&|mKHXcdNm<Ld8e9Z{FTZwq+juxwN_b>)WPU6E2pD}!sJnP@HPZ8A95=8Rc^zonI($zy7}Z&^jWiy+Kp;=3DQUqB;kC+Ef7jspr^Hd^HuSM#{qS5&%p%^zBx?mnS6T=pWRE#e8Jp`?lwmMEGjZyKArbh>9-?}CdKwxf>qoxzdr7)lM!3;Bk-qlDA+eRL$<;z)j)k>JGlp>XhhPHNt*lb{bKMJP^@e1Qmk@-&h!2!bE-B+VDtAp==CB46;)M9oSSd`3tWeD0spS$6thM}yM^`F|-(@Xskf{CXon(4=a)g#T0H4XSh`Lm)z*KCO9gL4y9J$rs{@iO_qO3ea9MmJ)9tBWEQ_eJCaP{bE*M=;aNmmjjy`cp%&(-Tgb}m6>`2E{$AVfX^Di-j?T@*ITfF=anD2-hvH0|Hcv5XJhr;hps-7Zc=EJD0!fxN#6q!^wA9@TD8u6AH9ZaP<!Ob$yWnpO{yRtLViz}<_@}ujfhB@>=dDnjRg{Fdpmk<P7saGRDZ7D<LW+PvLj>vp*Cm_=Dd2uZiuu8Wbz+rcw9>@^^WI3CY&o{s{)G)AQzr1X3Taf6PDD49qT%sMJG~Poq#FDiSjlt&WhF%dQPGMs09iLFW!PVn}dqUWJ@NnHNQ?O1bicbDP(Cu3&|R?FD@~R!c(+hfET8Q;%y7p=aDz-u$4=eqIY;Q>FOw(u(iF*JG3;}v2!xHz=5sR{`$di(S?*|-s4Nch6cnLBPbNkd)Rny+JVAo#!<;6J7W%c&oERs%(;{ca%QG<luuiP`H`yzvkqyJ#QWxkJ;QxTjLHkra=Sm_@RPzU#Bc~Zfyy$8!k1Nw|4OxzDI6CTd)inrFDq<AB>Fn!cB-)&5=Ar!C2BPvjAX!Kxw?8ih5lgQp7lzr3J%|4jZrO%R(PvQ>#{hKyj#V}vCcJ9@wWMQ-14zWlax-*741>W*toa2w0-^6OAzWDOByihN9kDioKbJ0=1q=o?RA#CaMB!}d3gq*KZDOyBh*aOBspxbZmsAvRy^2vk=9w|9X;1l-H}0@Emx4@PC8>N^mu}U+vh4=;1aW(DWZGP?NTGTMy-~^5?0Z3RGw!`1l=Z96V}9vL8BZ6@tcKBS-xi=h4S4YZE0y~?2J_<gf<vUP+9M<fIqzP=Id`<W6oO}6`!A?=+K(o19Ew+Z{C=<yPamF5qb*Eh*@*8s+H8=TFIa}A4v=wrCOm>-fyY4+hkfDAkJ~7sP=_`Q^|2^8FIJR-1*)>?>URJ-Ml{JvL~ZnGgbxB3@4Y3TzCC-bBslbWn^w=YE7blz+PTjTyxFJ8Y)b!&GmQX=WpIwg2O?H4TnDuQ7K|}H(WtnskTay<oS?-6?jZB!Je;!$U`QF^o1lbxnMMd<TC8(>hkcJkjEOd0%EXlhnm|t>Fi)yYnG&=V$S;(O#5R&N6c;KvI{nD&FZ3B>TM95=xnbF(f=t;s9u6TloLG`g1-bk=x6Afs6%ju+YC7+Ppmq%IwnN&<C4G9AWN*nQB_7lFEVBB$<1#AL*`>SdDfCo1&iKfmp=n><Gh03?F6ubw;6e-F%b@r6-p~Lo)YinLw1Exskf#A_E5m+%(R6f{Yh6L<m7{PrCy=a8$1@H(`&V6yV9BAI5`c0U`y%k6zJW|h|nu3y#n+huK;BUWfJu9!N$Fxqkez@eeit>1>UsYd$5zl@RvaRe->n&cfbk4Edlea>@tkIzyQT8cJN2#C1oXDToxBMHp67pV_znxp&4jaBeOV-Di-ozYHnJwSe+YPUX0J{j<{1!e?cGT13mG=l3H#eC$c(W$%bpuMAhp~W-L}00-fv4_e9Jbr%*x~P}R1y{yOBTJr<Iu#+dIMi)2pSb8-gtjc)4o8N!uVuoySn<8Hm%@33S#6Ts%#Bje9HT$!9Zkd1`Q=1jmJw<JfFW|M0-ZC;liKXtGrH(&cuZk`sK>6ASpF)uqxV&3J`a}aDRRE1?j&5XRoWl*uKjPCP3N>0AKvSa5jzF3?%b*Pz*=ex!tt~raBFCKG>`FI5D0uG_waF#20rqe>fz$Vpv#K8i*=uXGiEf>o!;neU#t6k-f7}LS!m15b9<!bq~V(y3$Uwl;;jxAX<VmE}HDv!_8)twrSMmC;ULw%EDAWKMi7s%2em8IW*@fm;;48BcPv`{FCmv3j%6wc1N`*G@TSU?_Ip$F+sJm?uuz+9bZR)~+VVnW_qtR==vVuIwTt6K1*$+APQ*Qj(PhXa|^U@4)}kTk3{O@q>tAPiH=NhuW~FdwA)NK_imL;T?G=+Z!FmEN!_WNw569VOr7qIqt;T}LAaLtKa)#xl|NcuV8}h0~;SY%(D52~W_uJSKW7->04mg;W21OsqRx)r8YoJ|@iaolU4tf<8E}*~jw|^xo41XfNTP)bnF-`d_mTr3Am9tTB^%c|(F9AZye`_%7<7j*0uPR#Cr}!X=900(=%_y)Dl*ueai{OTwdhy%nEb5<boAv+;WFi0k0%O*W}CN<4XBRg=aCBw8L7ciJLYkJHMlCz#jidYsw4ko7n>wD9UVsdsoMJs;{2EGVC$XACrU62?f*3eV0NNRmr^6}q-l)Eem6NZF@S$Pz;<YniGODjsqwvRM{t8X-Pz0)WhDan}m4`w+=>TBTiYis=GqCN{7jRoJ$&Jvx{PjF0zO1sN<Ag5I`ZVE%#;r`B&nk^bqtJ{t8aR9d$m0OS-apyXY^dDSeOYoZ?eNX%R390dt`(aNpF;EzX2ex+QNox8RgYqQ7<)uC{26*g<CA)_VELOx+qXcU}5@6CqoS{Cod2$CjdkEgR7kzpAS=+K#Cx}ZQ{ar=rYKa?vD1{V$n=8gATqzUP33kDY~8ntUZmdyB?%{g<M*<@42)~sFVv8GY9e{q9u4{Rg0l2c|0-Bfy43-b}q`(z}zPJ%xuN;8GiIVQmGg;ny+`;`*>emG5(XfGqcIpFI!)n0;ebkJ2C!WMdwqhvX3!zUO0aM<6}P+nwrwVquWPK4}E2W!pvO?Iu?sMUM8JnV-q#o|eWLaTD5;~{-87<5=|3biX>H~4%Wt<fgWVZArUyCQ**6WQX?sD}4?!?2`w(Td!V$8JEOqRdt;hq7^VB+xk&R`VWv*r=5Gy36sgj!-D0fNY}Qn3&tqI}ZLAk#DelB+CzH988M_-ysHjIW{h=EQ<>jN@0<&usyLM5K;<TkGG|A5o=M#Dp^Y+>Qg9vv6MyOFdLk>p!2sy!`Xn^7z?YBBjSKKNzEx`jzHYbr_6y`IJIg6;E@dYLKU!yzEoOQ-hImPIa3tHa-5^R9169$5+|S6m*21^VaRAO3fKa^WN)an=i-5>Gls~@CPD`t`;DzpqX^fDaL}$H2}(y^fZjV_f>MpKQQXzAtfdd71iv3v?lyaQL+a(gswVU~3HnHc$c`EG$UVSk62HZX2Z3u)tPu7?*{lwQ6q<@=PN)$`5b)B;TAPMr1`l<_okMd2fqce=`HI~Z;jI>rJSCTVD^YJphfkY#!Y<2hf9HxQ)crlKMAT|=LuiqfDLs{_ufHG4!x}!kVs$K5OuK_-q|<ubCbPj9weejMgHa7hp5cl3+~u)=Rj+e6)Hb!=5V66EJ)=<#bA-}E`F*V5$I>;H0#q+SAF4=DQY)uWQY*iXoDoU<E_@aEU43vCal=1t7Re<K6=s;|p~gvdMRd%>MH3huMW@X!3;Mtrb6PB3#Hke28<QzjN^X&Ik$KOFfuZiG)@5}BpiZRCMG9R$<teh=9AvtQ>xrH!r=W1C77K@wVyKXWxLG572lY*TQ@6!!l|g(N=^72?Pd)48Eb2S|9ApUO0y?h+`Rqos)q#>L=XK$(vp;rBZ2Z(A#2r~zJhJX6c%}Gs;Ldb|H<U1|Vm504NXRT5;UUEZC!O$$9HZ7?7O=wO22QBe7PkT7OC^+~ff1IIb|#0sTAMm&a+{Sxx>{zV#R;U;85OJ&TiQM8ikC1)2Gt8ronKaeJ>s+RZY!3vT%>!9&z*ACZg9)bJI|(2UH-f4cknIMi};BbTsmm)v>PobMHtb0?ipM8@zaJ#Zli*Bql;koU<6KuruDrRQgGARYxv-Fu@kjSvDjPYZWpIf%Vjd9Mdf2{QJ=@dVPqofT`TFOaTjmJdc85=GGUpW9L?pMH{NU1YOMjKIUDi@G+?p{=JxJ^?cHe<pX~OBQD*KU*rZDED#MxEs{t=P*%>!ooSiof%O&?4?Bf&F$;8}Jw$qmwPx_)ths6Q;FO?1NpBgQ#>PU?y%PXqs`8~l}DA5<@t0CxJJS_}%!(~WqBFEOEWbZ58{#GJ;CIrJxikUJ<QlVWF$InZsm2jqlyRxXGxU@^tt{IUBrsn(BpEKcSxzeihhYNE`ep&q#?8whGX6A1>xr;4tn8?QFRsWc?I5d6R&l#BWiDP=ZP=0Dd8PzsVW~fc0r<9TNN9ZoamW`VVX`3S1ji4a-U{qQ8`L>K}U|}gazowA+=JZs!^WANp{p}+hY)$yP?BVe>ak*mY9^=$_G}IpS40Pn?KoK_f8DGvU>{9p>?%!A&TUQ`jk*<{zEb6p$h7P2lg?N)-0UMNK3UOP>KU0`A(?WOX-q*V<34x;50ZA@w)5N@80~lG`i&`~AV3w#cm`}S<q@gkuX_*34rmwxztIfM&H(TST@inmfx_evw?aV;Xn?T6o(Shyrt)HKn$iXIBN7nk0D)Uiy+Jd^)*9MR61?tK$gEO#uG()L_y-=)h3K;p9)!riFun&s<wbI(tu80HkJN2wK67m+!)*V)?(<v=lmnNEX26;KE4e$lnKd8gVU4Olj!8g_ql_t_&8@ix=t;rAbH>?l9mab7g)U|!m>PmyOrD2qZ>4_MLk2n#7m3CTB&e_mzhvPX%w~tJ0s##e!KDK=@R*P7`JJosfkys^YVp-1FhW8KdJg2Ys+~bA@;Ir?%okN|4Mcdm`E0>HU3e($aJtwbi7xoUJ1@Lb8#e;#_CsaX-8O43%%plnJQ-6*1ge}N+vgc2D|KVS`vcgd=#$*hAW2E>caTgML5qfHC?j9Gm$k1a2q{Z+&T@0_F=AuRxR$CL3-8_pN#ifJ2L(01XZC+e9)F)uWQ-5e|j2x+!3Y0Y}B|?Fq*NXxji|~GHdaUf~7+6>?EcD8d!WaBPdC_o}ukVC1-=7HBG(NQjPHpfwDg{5m3{GTv7cdi7J~!mpDhaZ%@3}_z-8Yb=SPE9HA~;wi+d%)mFb`x9^B$W^gFr`j1PAAFNbPUWXu}#-WmM+-VK2Nf6Sv2`a+QoM4fA+$+xpS2bu|u!M>^IoW!ZVB8?(b9Z;T4C%BgWW7xX$SIWI<iDApB<b_R`3o!X-W_Zmgr{;^Vca=<%K)fu)84zFut=)N`b+fw`CM1N;v-&d%HN@TCTa4<7#;T8K>HxISC`YRmTRd#HWZDbM4PH?yB(QjabSt{k9LcgqcPxV;6dUgP*5&VJxV*J3bSMXt?@nIDf5eYh;jf1r4i3RWmP)34KQqyiBoJ7wW>kn8RqkQkOiW775PZ=0kkw%17ZVlLQ1?!8O((O=<k~zyc`#?D2d?%Sj`0zFIpQ#Pe{sozdZRK=-(33!Bk51`O8*Lht8Hu`jI->?#0L^vB8z;z+lL|5<t2iK(goyzX&#d4S1g$2<y&T<NA#W&8m__q@CnK;i#uIcQg;E~(^Tmi=hxM6uU&nmVgzV7qqsuo%;56J=|3<sB5Y-@sJsFG_92j$^INqP^@wsAAi_)diyWm8ep1Jb^Mjs@>cnEuXkLg={-FAM{v1>Z(-*QB4@nsW*<Z#s0+fB|e_5g1mrf2;y%Nk`^EU9riXMX6h8zE&|9g062$>O3O-NMB>b7_|nj_C<ljfIK!)b39%fa#F>%JkR;7hE~*$&gx0PUK1mR$ui{t3~}->AXYXcm()M&i4Q&kX<TryM+oom3MN|hcY^UAcoo0Py~(wW79)Z@zSbx7ALv`ky^xr**Uv9OMNVyiB^f_Gg#KUHP(h@9qC}32Tlv97|rpaLSk-@HMK5T7|S`pxbXvJQy`x$Mf(>ex>0Y|l};q=;bp<<Fgnpa*I(=O=Dgl2(Sk+5UxgoRj4ByFt|4(nakj!(l8uc5X^taDH8r%nXa<E5>EAHYPtFYrd4f))QYs^%aG7^%tdm(7UJJ|h?i}EAE~xRD6TCAQQA2?vh4+`&o;4?X%+{r)cux>Ka*NWf)VpC!JLgPB97)U%EY1yX>*-Dn#hiUzF?+<;wsI^*qO>PqOb^jhCZR@$;%Hy3?kM5?>BCcTakucBct5O7xqxO(&JlMFe*)c9e^k8w*sSZHrPnV)=hhF1yPb3N`i0{47scyO)DMsy@NkOJYw&gx*||^8iGo@(E1WH&7{v}7)()C30olP=<A!xg1s*v=FGTs3^`GcnO8DUj=%Ye@Cj|NsR+9m<g$Re72~#1;n|P~YDWWAyUwtIl5kdBNHE8uJjyF0CaW&XfSeKgdAg|NlfgkC!InB0UA1LfB?@7hd9+MA*$Yee)+h2A>`>j5|K`l4QwE>sKmJieY{3wCoNDz|InWlyATCr7AQ`O9ini?<?wpPInd`wi+LJ<xAeyeK$b}ZQ(W~5Na0=jS#HsVD53X2>BOYVoGh<!ej6Hr7}hsB2c-I>}bMs4A?EJBM>vLk8@BCk<qRp@kCpEY7fSzw#q6GcXa!X(rBkkevK2g*fXNu{jCEAv2tlPHIl0PaT6$--Dvc;ZdKaU=>dD!k%q?6Bi6;y(v;ow!q$W>3<f<4}%A_Mol}$?NZ-wqBIH?y^e=CxSDt!7taG2fr)AoYqqKKgI`|E8+7;U<1i{X}>>BnsEOd=11_`H}LM$s?>BryoD<b)wneo$M#e(r1M!J)$HVP{Nt!S=^q=9xQvw^*g_WY`skX+8oc*c*bee`sY6&x<waKkybAq4Na2^+1vpRPfG7N7-Ff7GDxa6aPF{K)d+Bctz`SOj0IsOu7e@r?BD>40mKK_>bNSS4XNM6*I6n_`d4SD0jrY4_w)$pty}x#NZ#qCI4Wvnro|y#m3(N^UQj1PDvdh_ULs!V<tHd60MCJodW!#<^M(M}haVxsMzS&>HbEOV3(VXZvfMJE4&Ul)btQXErZ#V*=H5+^P?8L&z1^-ak=+}7ZQ|7o6n-c+7+J~_r8Mj6~a<u{>1N`m=tixzu-!ru$%(D5x0gy3^O<_`LA(umGb$ek{Q+xG(mpPR5Itrb!P$i(Zs#Siq&I8GE-V+|q7RHmXS-z06=)gqfw5od{C6h||{3)P8F_S=F2cA$GrbTt%a<VPO9ySLxjbcqKEecbtF%*X^F*j^>iv?X7D4Q5kQCrj_gHtXc`(^RMW>O$xJ|QAEI0(lHneB43O6w>(+=RUzFAQD^^#B#7aKdLVbWtj7Dz#sw_n2{n5;2kZ2qHk1+F*_APtbK7kuH;X^5SD?1N<7EL83}PA3u;Dj>E}tbJFRND8|{jSdkb>r$-ZsQGg`i$sGKC4e^f#Bp*RRtGslHDjiiwrNO@%d;P)Hi^ar!U*uSvDoqs%HX61(nK>9!J>Tsxg*|db!sQxB1u_P;jx)JpI;~e@3>ge5IQ7V=Hn)Y715Tq)r_i=J9UVcnLIJ_1J!Etb#2r3}hqV@;57NxYnYHSIeyz!4wfDs1-B749Y5f76HRr@|m(c^M0AQUxKHxTn>@dbQSW#HO_riH)LE@Q}Y@k<&x5w9LtCeUg!D*r_T)=k}Zn53mevAF4?3&!(?ApT3_OEq*-F|a%S>eaU(I2<(#rN(-laEe*2mYIUbpGDGd+YB%3fAlu(BWUkhZ@!lFBw04c^^Jh`XHYrrwPH;r^KspJ}Cam;mgPI_WJAWBc%_LaJ>q@U~mg$l2~yC|1GlmRWfw!a&9#vT!kF1bQN=4y*m5q{+6rzxx>ddulCKHj&GhJYgw6PGDWB#Z$*bcU*s0i`Ws~RN|22Kg*6SqIs_XIGD+bys3-Y(-8?5NjxUM(L#3DtmI<;(Ptsd|J$%fCpP!z-;nJPqKyu5@o$I2}HQSHb1T@UN3ccyY-iXJ<f+B_K0vXpK=q=1~rFpcssM~;8nckc5;def=H~7`G*Fl2c5zcas2`-C5SXNBzEZJ*XBd326u`UZ0e;7s~ETJZ?h&Hf=nu`Sk4hxHVv*{XaE|Mc_Imc?P>Y<4Mh8hL(rea()9fAZc`~*XE$%xj1->KomSV5C2=JmBsJvQ`Kb@}$PIX#v}mG({jhH_`s7)$rX5~@t4XqdCP479%t*iH)A4%JBPR?g8>RfYPI6|$STRxFl^67r=IJty006~ZOR2v~8OfGtI~3VuIeYb$42twl35;U^^)>`zi`A!tRh#bX*6KL|GG<ON*2blBKiX~A{lfT7ei3)f8*dips+pMsSt3c^_hnAwm8eTw^e^<J+2a2I}akp19Vc911!+&m9=P6>C8)oPY_EyTL%ji}HyGsv>r*})I=FvDt)1-=Ns2R1ZG*1ixuLy`cthK4UmAVmXoQ6hnnEgc|+RiTnQBM2qFn2aN2PXWwpMGCdd#UpSFe?{%>1n)9bdmzs9`+SKHLx>hE!mrfr!SB+wqGtSYu%(wV_roV5_%RPr{Emj*(NH<sTgf|0=oio@oQDE^Tkx4cyA|@l592gLb?pdSK@Nq@0iI2bd?NjO$RGaA|E#;^r~K)gG)NEHIsP7cE%P(uJ^pXQFY;lC8sC7O;0fXRX>h6HwMty!uqnvrQ}5OPB0Y{1^*2oQzaH`YD0&HXP%oN}r=ZkOhjpH;+cuZO`=5sY$Xti}m~RT+_B7n_P1_W`2&sK>r2zbv#VgeF2+UlMpT}oIR(}OKCs0V)fqD>Zolp%Dci{`xULhW9XBX=B3VHLeJ0Y(NOMz}&^6>@mb0oQ;F`pxBk;#MO(R2rg!#yk7?cIL4L9a%v&gDr3prk)^#$?})sXWW27VPMXFIy6}w_h=}>Y`-{jw^4te4Q^Jw!mR{7JD}7<&-WAKZmjIw4R~09S+P|`7%E~Fg#vbH<4AT!t>`3*t~g+!|g-CEf@4-+`jtMfyq;*63Cj3y1Tmpu<6`6{TG}#`g5EboQx#0ookQDu_R020{`sC5LZn#ej@-&&OoCECM~!T!znm}u=P~@u;5BIN*|y?1M^NBK`1xfK0E|VuD17eF3ANvup?D2S0{Xdwg5&dPa&q&YS~DlD``h;YEFD)Ng873w9Drybfv?6;h-^;i(-HOvBva@k-~JRRzI)Uvn-23wXiehbt>HogC$stTGDYB{05yfS@D*~_{y>ZoJ!+QBn-Nc*PC>4i4~It;gmas9)q|VWN(>;hKHpP%UcxeMbS_f567>KMv=O_uCTf=gFhn+_7sbQp$|sbJ?Mk;sHAw&UqS0FX0|qSL{!Hqn(-wO9nq7L7NS$7U9Hg^2<0AB;i&6P4|TMV7zNA*y~I9MT?n}lzsKfOBOM2aDnrH)vz}bd?W<*-aCT_i2D>_(ZIiX?!VDDAJXTm82aEO{A#)@Tt5JN#4tKUcgq;bu-hq*$ZT@_%9{Ec>U3U0Hfl_zZv$39lJAo`Njm@OBY20y}KOYO3tf^9eBC(2hSNxv-&Pco~<ceXlORa&WgI0|<X$!T*d2^s^wCL>VbXY49Z*P@HlcshnUr9$IR&$N~Bg(^^<7a-#uE4LuN|!46?WHZk?<o*ZsUrTKkB~`lh{6&U4;U0CU$K!e63+QWw~rj#&a&ZwwcWuUSHG&tjb<W4aM)&KtS!9A9|=#*&8+&&))FThIr-WZD?YuY414xY{oK^Vo;4MYOD;KMVqy>E)VRdrGdB$E8qTa72cOhr3EkRT$t<iEV5@p85=$2>U+F&nsufGFI<de1#H*JqzG_!rwSD8BIb-K;>L9ab&Yq3!uqwMj89A4D6?5#rJe#=X=ORErN;Kc35X!Lh_(>2L@$kuNk^D-Uc+w=@d<4}?iJB!6g^ML>7DyD<pYYhR4sl2e0gbP(-`Bk;&LLMRr8BC00f!N<*Ln?hr&gwMs5!8?+K>w0`B}A5<uAgKo57sb4W~rC-k`g|hiZfF1|JUp4Y}hpW<NQAwGCRJr{Jz6wF;}DSkR+{f_En}b|so`4niKb@G_WfTPhfh!J1lM80Jp_ewFnUT8(j2KfURuJBV*UgQarp4|5lCxG<h6jKG8}jK?A+l#IpO5aeD~4Q0oY$+0XPveDBOkJq~5Nn+uXu*+>9%uAx{VK(pUTm@d<`|olJcxMT&{fb^w2v;r8e&t+g>T|9z;&<xjqq7d5QojHZyBV4JINFC#Ao+~}#fQ)PXs$;lM}qP-VcTyFew{&E><hU4aOj6DXp7`Mki>M8Q$I@9Vq|Suw@^DY<t$B<H28#5)IAyL=nr#d1djfg3rByL;pmS=^OR?vt>3;byM9@Z`c%Liey1G04kuEPImDa>E4gVUr{)kAKMO|>lkAH^DCEa$M@*X?uv3S{7IQ~m!Bz?QOV--|tL{wTqpHsSf6q+zb+Yd}ArNHW3<!#{h@w)ofQSnSwN*f?))lp@f9rxvq0qjqMGD$t#2qDVX<7vl5W^A(D4;Qr$s{ugBn&f|B=i5CXKs=~u*LWNzwhV$GyKln+`0GMbI<d8p7Wf&?2>qTf0E)yjUSvkDldOT@*U~<$t=7TX3I%S&0}LP6%vnKzI4b%Ib+i&4ZS2TAtCOP;gd2h%*nYh?b4y+<KpAv@^c0bONlQn$;>P%jZYaiFh@MB@6mxcQO}E?rK?4H@z9=@n38~}O@$+9GnKHQ^+UtMzY5E{ESGJ(Mu*LrI{Gq;rQc;GB~#1ttd^8P*Nh3D9zhLAO=K&T{ELU@56Oad6NdGfI<^pYTz_%IZ=ViHN$C64tm`fs+;?bkLQ?64mk-V!Kf15=fyY9VY^8Oht{y;3Q{m9kjD-FpCJ!EV-N=Zi1Ld9a!Nn`Yl1pR%C>He`-dleU*zJ*{dP_ZqoHL3((ETApM5Na?ko%&rQ!`VQ1&3cnO%J&!gi*lbZXPvmGK0qR=mm&U5m6yIX+<;-Tf;+tAM!#-On!EHA6sgPEu%C!KHEAX{GySCV{+2RW<?FQ<tAqjj47Qv?6UOH1y}rFbpNu9%)Ttp6CIry6`fdmalwG8g%?|jCyq&r42zD4PR+@kG&?^jj=fk%=yHz2&hii0`7Y4ruWNkaqti-)R(uOu@GWSyHyN=Ik8SE+uI`8>BhO~NC**GHy&;nxX6?6hS^I57VR~Y5LRdm#SZH!t|FER)b>I4x73P*@&$8ZS{h{@TiroN)#)XVlv3*M}8>J?y9XX=|E5KO>T~IJSKQgZ{zIfr~!K=RwUohknDvTGa^Z^NaCkfr|!d|;AmMPu4P=*&MG<cZW9MW~Eicg=EuAZJmhs337v()CNuw&)ZVhOl%sM>7hm!~J`c)r7)wmU3&W;{%w4aM7Du1be@RjWI?-X2JWCa-JDP<4^&`f!N4$gk%kJffN{-^Igzl69t@(XCeO6ug&NS$`4Fu|IQb+tARSl<ChXd1hE3eRY!-Op;bNV;V8_XD*L%ZK&SnrnpRP4Cxvfs&43d$I}19?`)g>>tAzSDc5-e*DWk&Gn~*+^+gxmMms{g)~RXJ0@q2(44o&8#;A~1G}6<xN$%gPoa_>xrpsKjzbeo%qnD7<n>j7%JFKKMw_jOyXhB)Ok|BNiWc9f$D>QZ7-n5*w?BoTRSt;4t-AG%Ink(_GB0m?fBeAh?bSPW#s8u0d%R*IU^r{CeGp!#7T7}=W=oXYPnW0p~zSx$BkG9>TF1=p$QSW|sKqYlG=(>d2lS&$XM4Cg53s`^rDm+fBl%=CZ6H62mE&|?Xpd(oO0wcSPT5_)C>%WTYWC^UslxtZt$}(qM=jY?5(>XEZyJN>+)7NSlHFHQ>9{ae3*|Jj83lb5#En8JwG`$#ak4vU=$;eql^NMU-k)4u}&qC!KB#g4WGNx<e=vhMtUw;vea<c}Fm`nF^DV^{``={qzFwmAfWI$HelF_q<44$Jem_2AX7Yw>2BW+0kjNA(b#-|J^&C+#6%Z+M=<v8uL$Yg@<%p4UMqhAzstdi67RbRaTTc6E6N0uA=X62R!L+AD&%RJ*Xi(R+(UK`XP_rome^u<|O1<F!lv6tjz_3M|FQ^NHFEMtt%tr6@dZd_}&T(MH+J9oy#gvG?<<V0U>8FNQ`er|M>vL*ded&pd0Z;cFGA7}@o`D;e;cVqH%qhdniY?d*Fzf4N7L`CNo>bmei%Vf36YNM4k*}Nl7TgcE7U8?I_>vHeN8W9&2nwHRYyw44B#1gF%5-d|oewY)R5SyDFJ-={iatezpWar28{0A&WMw>NG-j7B{3KKEK|522l5E?OqrM^OjS&A|*m~wHREio&(|95nrOt*|z|H15XT_ZGSjjJC$qMpcmBYe4Kd|-~ZezS4vUSbZHbfyib1pViVK98u!^VVC&y;8F1&XV<9m2DZxT;Mm^qg(eZm@7W(68}$qzmw8GepFGP5ea=WrddV~y)ZGYPjQ;9Y`C^j+!aqQ#Or;Wt}W~v)EQh7=sJ_~<2RYZ@>Id7oUEbwEXXr58GCI>PmHIJDa|r6eQ;sH@Z7Y4eTs(X45MeHpipIH<`$Etsg?z5t>u`sjF$v@R%M=f&p5Js2gFav&nwPPXN%GS$(K;&DNKzmu`FPwu1ZZIuCy^jQc{zo24s0iO}6Y13rRUJFhr$TEf0N1kCQbfS%#{CmXk6*Juua!r!&W_40m^(@c+*$J2rwfWOGt8vMkUiDW0)umaO50WfxggRzfU2Nkfy<V<M7ck~5McRBU8SVrEK8N#?MU%<R~x#7Np(wp+@K?^*k^2fA@BwE#UHghz}Wke#YRZlSTtk~_@Wzp!-7h<v&_6SBvRC5`h`g-W(utY?>8D_a7^S>{FeDG0qOV$c<;qHI`Z$+!ajE=B(Ftd{nk=FzMmJ-H=ls^iq2IgEOLnXcokT3jt@p%$wJkML%gX$hwrcv#o*f&ru@CB8c?0~s}+2=mirJRsFR`ez}Z+2|8z9Tu8U+K;}$tfH7c#S`=6`o-s!V3;OP?Hp*0rXwsdIwCURf$u~_78Mi>%1zMPO6N`@t!gQOel0y4K*ma$9DH`rD693-+b*;gUEEJ)q}hrRGBc)hwT~P+Z03Z-VRTIArDogW3Imp6fhu6VqdDD@USL(zLsUW8NLfQgv)p<uEKmD7&r3?WTfc?zwvi^|`{qrF%%mqfEJ?VZS`7Cu9C1(f4-;Z75wQajdSab@?pUR^jOjTu){+~NtnpFl=@AoxV|`$DVreYnq-;OziS-_09dcHz|CXg^K5fXq=WI|a9!XBqV|G$BeHkzqpzrX$S=lj~zGliMSj$LR(b?}CG_I*fPtQ!v^L=7RWoG7PB_(7>_pyykPb<hth{+F5!EaLw2P7t@B_|CnNldiqIfRzM>TT<I%352`eBfSzsjLSdO<xuHl**eDm6;wHAD(C#EVFsbw3Jk2KuTq3`45oNnQ?TBM_nFRL^S6n5llwpW#)|FX*VR5#%Y=SNYXKs`AgRkN59@U&MA!UR!6DMn(50{S<&H9%95Fynqi5GR0(m3>B@59kddRAk!_3CmO~ynIVm|NA}K04jp92dJUSsgIeQobr?aBj98>3iBB_{c9b)LcS$f~(Tp6zl0&jKl+*uxY-0fe_?Sa-bb+vVEpzOX@`bPs}42JiP<qTV>3+&AFJXQQ$dS2hmjGSU?THl=93;Jc}ToCxC<5k;Tnx3qizE%!@@oYj8y*D`p@%LE#v!b(eVq(H$;(ugbAJKiiDd4d1D|46H3UVSMEy+n1fB*a9xjHr{E1I;9vBs*`tzTe`lD<|B%bcgM@P^F$^G3!*MrI~<)t6kAG$<)n+2X9R0~TaNB**1sL|&19e@<q6R8D@Jww~5dwaNN7)2EXHb@f}D5<iWtu!hc_+2@5{@x(dg{^Qm;-^8OI1Y})wW3n|qIz1zzn@86Ok5ruPUgAiy4B$DJoDs*!UOpEFq}FSB21pba_Zpr50TyVkKW)AKUvWJ=`RiOy>E`+Xl^vtGj`IoEqf}yi5?miMY;+kz|7<Y{=2Isor$F_X<n$z{9vPLGk(@hXNO4AXOk`pN@?g&(R`L9+)E|m)UPh<2$5mv!QNcKt6~%Mr6lr^Zfi+XzZ~ddRs~7g|HAZok?fK(}#SOKM>0df7X<$;>CDzQ;L4BF+Sdg06cTlSF-)y=6J4%`VS*sg(k3~Fj@cETM!9+Oo=|fdkfDS3?nVJp>Hf{RKdg&09jz^PH;Y2i?z<r8{PSBhf+Q;OC_Ppy<sday^&sowvKNiI=k(r+1GQ_z&Z%nZ&9+Q__#%RZ~?8Ka$bXJ74)Mbq5-*<Fg#)#6s7v@}0ls{mQ8kAWgy|>m3*tS;tHP;6E{)dmswe$>i9b|bud2sT8)GG?JO7aVmQgJ*IFBp`XUR+pcot~PTHDb6*NTvTfZSe3!TdM3-%Wf<x9ov*C-j%g`P=WYLX+6GDe|#ldY;;CM-#$|d;!9%-=(-<v`LwQ6L#(lkb&rpY42xfS4cS*xP%x}8nRv%r=F&ga{Po(<<GIC3kA7j?<N!-^X?|X5X<mLQ*I$EGebKr(*seYN)2DM^i&|yz-+V*g6|3~fmOzaygc&6=lgO+=@%P7p9b^JEB>vuR{w*FgfA2AOm=Uj#zgc5m{zV#h<ApJGf#W7wVNf6IR)Hq-*kZ)7CQ;y+J=IwqA#fZLbWNy{%AD!Iaahnbu`E$A%{-1XMp>2^m$BdKUF-sOxA6mJWqjYbmsp13Jq_iPPw&O|jfJ{Jf~)Q}=5aKg?>lMBUTEAZ*G@2g#P|2*_j~xepTu!5ao)qu$%FaaM$Gz(9~tv$i@2357jyPjdFDdmT*R*ra{WTic0Xqz=?bK25uYD$b$>?j<s0{#apkiU>O!8dkZbNET)>&h+`B~5bTu(7mUI{P#8}9)XE3*7I%lty`+h*rOg=q%_evV{GjyD{k<LY&x!b(D_uAkqXUf@oIM&b1C$9#PXF9ijAi2<+mTNis9!K{}oH|W`D+2K><f?nj^#6$C1rl$*yyHT-dn#{`Pfy!ja&2(T)6R%N=gzrOrI8<$vNNCCotk;%;ylUic}QuI{L-7(^W?b`Xcg1P_afK)v!r|vvFd!fi?jFe%zGrZL6ZBo@%uHzFzr8im(~Kq-wA%F_f0>?KP5XI#LHfFdaRfp5BY{3-@=(R*>gdUOdmrpjAEzEhY5dd=oXBpXsc7~-NC-|%vk+|u!`Lt6zjXP?~UP7HiKbRSR)$g)lkAw>S9B0tu=>muDXSAK0ARZwS--gDRtQw#;QJHcC1x>ru3?l+V<M8jigJiVZBAJzQ+8Xz&CHE{TV&h-O%$h=yT*AtHfmx*FGau;)<2us^wh`JiYNq%sO%MwCjxITOYi8k&(P;-n~nhQxl@I!>`vP)p=nJ`r8QneaFJPml&B67A~H5_Z>#R#dj>eL$?wJMt}!$Q$ma6ypAIjD-t(1=H}yfF1Yj8ckBKc{bo_uB$B3fd4|X8I{Oo24_O+vrswn5z$eE3^-tKzh_=8dGW8svOZYs_XJ_{(Dl=wL&u9HvAA4+KoZa@gt=#<7_I?s#%+G!2`0PyHkhV0VLVq&vH9y<T&zhbiSAJDia`uZopBg@n{HmPn{3^mZI+UYTIqiW@Zhmfl|IPh3=iUUK&_{f~C7*4%+xpuBpS-BN>v}%R@}u&$vFS<oXIlQU{HlVu!sUJDn4elct0k;0?$b9+J{O$hGqdk=eck>0$>(W4bHL{Q_R_G@%S$&8Fb1R!xM;u?18%us{RP_wMh*Jw;KZR5hn^h1Z`9<n^086l7F?2e>4%s7dg42iemnV{$+edomv5iC{ECfN&Az%8et1ldMZw@i+VoOjaT;vTK;N?Puyc%DEJXpfw+Lny({kGno(;w(4QEY~GW2mQ<I2ZlStc?cbqcob3T6gfh1O3O>w6s*ZI&^cu@-ZTxyFrX?#;$6Vxbm@rCyAkxZikylHy@wDdSWhH6BB+f5HgYpE1Au7slhPeD(x-{uJ%;%Zz8S3eOuaFgJgNv68jVRvRy|iu78ve?7WiZfszd@H@u4jCg&Il@2zs=lWJ-o3Y*4VeG^*>@q&ZHtaU`7<<{vRqqLN5G(PSahRPy_3o$jMuXvCl!%KRRZp-B)+utw%PO2cqtoa@p%@yj!stkdP?0KH#i&>nuM$)u)+Je`s8rgr)3GsGDn}KmVnzlJV*K<_HH;SWkyxG4iY0^87&Vq2hjD5=eIA!!g(j)V^kH1Crm8E|G<CI_sb;C!>UwnpwrL)g=~lH+-LCFXix?7&^-=e!`_%*LLG_S&SS?kLs7KXfjIDi6y`X-jR;ZO~mHLhPz50WCN&Qi+RqNEtjJx}j`m<WE%GGP?P4zZ%Oh=k){Tq#S{>|iDi1Dfaw6Wjc#{O2VDiI9#*E5H|LCy6ys(IM4`{+Bn-|tlq;Cnp8c%Y@Mq5X*eEA=Sn9s|$&Yt;(>4z-edSNS)n-|+j3+`F1M*7!eB>-c^dyyEvMb{|yhIWFhEH~r1pg8NVD6&cyX@RVK;SI^kivrqNNBR#fJ?<HZRfpmW>y?AYmEN)|c<2IuZ6oEdV7?gm1U=SD#hJxW>1SkU&z(g<!OaW8D72ry66}SdW2Q&OW<63YX$1}k!FdJMC=7722MsO3j8QcQqf%)JO@F@5(_zCza_!)T0?>3$R%fPeXIltF<9=rgSgB4&U_ybrCUIJ^tTE87BIgIuGFN|0Hbw)YZ0N&=ecfh+~BXA-?FKKQEKF|re$ZZ2yfE9%Kn^ic70Ey&&5=aIqAQhy6bTHh1LXF~kG`J9yflI+eFbPZsQ;6?!Fcn-0rh%)$OfU<~2G@fdz+5noXU=CN*sWk8xZUqocYsA;F<9b1t?mR5;TNy;?}0`2Fvt#rj>Dim%t{_Ev7Ay5()+anPOkJHg=g)Qsp+hld?Vag>pxCj*~zP;Fj`-ILOn^GEB${XzGK99ocQXAZx<Fu`Kw@E6|Ad*bycvg3f5J@x++*#1?#F{T@|ta1xB2N5ht-Qq1c#EtW2o!p8ufnKG*~*!B(&hYzI5QPVfoXh2%cPqE`7oGj@YLU@zDQ_VfDzzH7iiztcFx_h;ZRI0EXxF;EX0fCHT3josih@BlBCx*hmHC+IR#DER4T09Fu&w8B9IpqEEQp~KN22E>9m5D#oXSKa;<Gcx_3sVtBKia;?K2nK<{U?>;{h9l7tM%q~{8iN$Zf{Va7FdkeCruaKxQwMD7fK45+sRK53z@`q^)B&41U{eQ7>J+Kojy<{qECP$QZ8CDPO;&7^S3P2+BXx&*UU*WB^f#zgMl@XUs@04hU&HUO_&e}@)}oi|z<Pdp$cX34eQ@L?9BG3iO_Yec(A0zeCet1^^ZaIc{tDi2CFkHDadk4sCLP{=itl>R??M8h+~Fh#;<(GpT^`~8Bjo;*{QWd|1}3lcR}w=9sfs35iNvxCKJVwr2mK9b@NqP_nV9OxM+Y$-A*RE`)Wy3d5u25CG!cW7yRD?dt8FW-fouJ5Ys+q?+QnTbc)u(xb{&@5p?>9G#-0D<`6tkew~4{UdpGgkO<LEm)?Z+)zf{`hEN4g5Q_QS5rB`9syB{&0^OP|Lj0NMsc(4F01h;|3;7)KqcmO;I9tKOnW8gW~hIt;m0G5LlU?uniSPfnRYrtA$v<|%L_h9urSUnFq*M`oup>u8MTpK#qhR(I2b8YBc8#>p9&b5(`UTp!;ITt$TLg!rQoC}?Ek-yF8oC}?Ek<TsYoC}?Ep>r;D&V|mo&^Z@6=R)UP=$s4d>M~9dpBtP89^mz#z}lX`+MYmGCy><%tnCS`?Fp>y3G~i^-Z{`ahl<1+MS*A#17blOhzB;1021MG5=aIqK+jH11L+_W31xvCPy~v>Krjdl21CIxFq~(NAg)o|!+ag|t_8hoLGL{1od>=1pm!eh&V$~0u<A~%x)ZDJ#Hu^d!xr?g1wCv*4_nZ~7WA+MJ#0Y_ThPN6^soh1oe);d<5}~0?yX=UxShZ60E@t4u!M7Wf)&Dcht@%K<Wt&50(xSQ;zsl&k{I2@c*?Zd9q33qI^yN7YEwtTVR<BXr~8j#?N7mv2Kd34U;kG<*8U;%;7Q&~YgV8HsW*L)y-IT_io1N=<>UFCJiCeKw#joJk`l$vvrcn$C-wOAFCTu3SK`Af@!^&D@Jf7mB|f|oA6|(Muf&H};=?QP;g$ICN_==FKD-hiUWpH{#D`bn!z=OOmH6;Ve0U{3yb>Q?i4U*DhgagG4630Fs=+Jq;g$ICN_==FKD-hiUWpH{#7Dk(@k)GnB|f|oA6|(Muf&H};=?QP;g$ICN_==FKD-j06P@JW33SYhj(O2BFFMwQjy0iUP3Tw?I@W}aHKAio=vWgv)`X5ViH=oK>h1=6z+SKq?5CVOz;_M6pG3b}(XUqYs}=ofMZa3nuU7P{75!>OzgppUEBtPS->vYw6@ItE?^gKT3cp+7cPspEg~y%nxDy_C!sAYO+zF36#V@$uNW>;4BL6S3`?*N-6{Oh-2i$PrBvNglwxRrABGoUE>X%6MOQiZGQvDLCeu-4SM5<pR)i06iUZmQJR9lg1D^hJms$Qhpid0!S9P|UE5UI8z)mEh1id0*XYAaH0MXIexwH2wd4+ppcTnVlM*MR9@2G6<{T*vWDFbm8E*Mm7=F3`TsP2gs53z!GygGa!l;K$%6;HThc;5nrFJa_>t2P?oz@CUFOyaY7I*ZS*C-|`<Y;By%8ISlw5k0KP0A{37z6ptcQ$}`6A;8CzXCzygRUJj;$E5S5yHJAxzf!W}Ca07Zh*N715%%_aI6)Xf#qLC~88%>|A!7O)nb9I=poS9zB*$;TRdJ3&yX<V#cWQ^BpV+`6qg}O^P9?x1lrFCFE?{E-(9WLc-C#7Np@t!8$M&hNk=ecYApX-uQG{2p@+Qqx=^-8tJ8O~h?<PPm|XCnI@u=^NxDg`$0<{9<m0o``QpCC4?9h;TH-EFWg3$NoVn3u+TIq^C|VP6q3zJ=Ej2?OzA@h#TSmb=ynQR|4~6;e>H>oz>;AWuo=3AzmN^Au{9q$lu{6Feo^Olvz&YvC#JJjHE#5ZVWMpQnTi&jU|Mqt>hZo8b5+I8JXOuz^I73{pTUNCWBqUsJj}DBT^D?hZ<K2c^4%(%nJn?x1vcP`W$ds0)s|DCHfL@(xOQ2c^7&Qr<x+@1T@-P|7<f<sFpr4oZ24@pE$f7vOR5f4~#qm*6Sdpq>HCz_Va2xv-9whxPa^uX0=tHh{M&?cV|Kf{jx0Q=bQ$Kqc4;wt?+n2iOTd0lWNfk)wmKOchwB3M^9vmZ<{ERDmqt$1+u5nJUQf<5;E&EK>!RsRGONPb|}BEK>!RsRGMXfn}<o<agk47vXUi;c*w?aTihYw^H)AQu4Q=AIV59SLt<=ELbQj2&2Rc2N58WF}+dnAsWO0`mpf0i}1LM@VJYRbUY>h9!mZ_l>B=r`S(!r@1f-1L&?7f%UFSBtiUpE#xicjGFD(2E3k|eSjGx0;|?ri1#H;`TLw|`@1f-1L&?8~l79~tb0ZdWBNnp?i@6btxe<%Gk&^#7CI4|s{^OMV$0_;uQ}XYp<lj%pzn_wSKPCTuN`BVU0<*#O;0AvUY-H}G|3gatLzMi7DESXj@_$Il{~;y+hm`yuQt~?}`5n@7@DTSb754U*7K118L!ZV<KSK=;+XRbOz~Veu+=8~J!{lO^JVbQm<sN-Gq+UbM-$d`<hT)Ykyb^|2!thEMUJ1i1VR$7BuY}>1FuW3m{|<&X!SE&+-UP#&V0aS@Z-U`XFuVzdH^J~`7~TxSn_zeo3~z$rO)$I(hBv|RCK%oX!<%4u6AW*H;a(W-h2dTp?uFrA816j>!;@inlF9I77@iEnlVNlvjIM;yl`xuiDzFV~2Rpz{@Cn$(&OZT0SHkE@7+ndYD`9jcjIM;yl`y&zMjwOGl`y&zMpwe<N*G-Uqbp%_C5*0w(Us@P=)8Zy==}3wbTy2whSAk9x*A4T!{}-lT@9lvVRR*ot~42438O1vbR~?gG#On9qdzqnT@9nFVRSW&u7=T-FuD>(?}pKpFuD>(SHkEz7+nXW>tJ*pjIM#vH88pcM%TdT8W>#zqibMv4UDdV(KRso5R9&Y(K})E5g2_0MjwIE+hO!}7`+`vZx3QLekP^LQoaL>_Q2@lFuE2-e*vSl|M^>!(I?Mfbb!q#Ve{uEn_X~(F^Ia)S@#1{PGw^av#AYcBZq7(VK(it+1T}LTJ7>-^HJD*6gD4)%|~JLQP_MGHXnt}M`80(T3w@Qca4V4M`80(*nAW=ABD|FVe?Vgd=xexh0RA{^HJD*l=i76+NYXmpK79gs>$>X^hyIU_y!&L1|9eY9kA95YrU}63v0cw)(dOBu+|G}y|C5`YrU|x6V_T_tq0b6V66w%dSI;w)_P#A2iAIEZ8NO(z*-Ni^}t#Wto6WJ53KdTS`V!Cz}i!=v<{Zm!O}WP%Q|XYE!4Q`U}+sJt%IfYu(TeQ*2BO?7}y8{8)0B03~YpfjWDng26|wi2L^gzpa%weV4w#EdSIXj26|wi$E<lb!oEh>$1FtfO&;i_)YK<}NnkRV0)s9GQ^A#B8n_zF1hc?wa6PyIJ2)5rVIJPjeE$~Mw*~fXfo-Q?+bMjS1XvcvIP@5pbpl2;!=$k8mQ?IQI^Nq_*s%`2XdAQ3zk!@DC1<}NH{T~W-$tix=yWDJ%?vy|mIS=89BTeW{=e|HTY1y>(6v(DYA0{>0ja7aRhvoGU*P{{INuECcf)xXsVO$CxC_o7h4Y6=S%=xql1&O5;CwQiFCe8CV8uh=eK;xBZN3Lg-aFvuTKKh2TAe$Q=PBfQij;i8)9pOH!7LkeE6ZtWerxf{)=`gJ!J7x#nfK$foie>VyLt_#p6jYlgRZLi#;XnlUFDLi=2Ob}C}n(<GCoQfAEk_sQpQIq<D-=EQOfuzWqe40wl_GR4+=mb2-Fq4)D^tc6};3HywnxE)D^tc6};3HywnxE)D^tc6};3HywnxE)D^tc6};3HywnxE)D^tc6};3Hyp&R1lu}*P6};3HywnxE)D^tc6};3HywnxE)D_yPD|o3Zc&RIRsVjJ?D|o3Zc&RIRsVjJ?D|o3Zc&RIRDaE=d#kwfPx+ulED8;%c#k#Nur?3a7um`8G2dBP8d$q&#&D*}#UfqsA*N#8ejz8Bf{`&K<Ccqrs4t2t;scA2~h1$B8HYhJ`P+t0iZzR^WcxUVU9})9mVm?3&9%9h8_A~CTGFyus+`WUlJ>1<%&&FD~vrataR*`CqXxfwVbdM?j9o%1QwhkXR+X_1M{Yuv`;(2-t@w`tw|1fmV#XRZp(5-;FZTX<dv9HX#ztAlW+}&~BcONwG*0rGHXWX4me_0XQJrnJofp$+vv&W(@UbMLkZSI5Cj^S-isb{I5JWuU+1@>YkHf0s_p>>Pri+ry(zKbT#LK7p=#3bGNsj%zRrn1n58?nG^@e9`ZKPG)Gq|Hm3_L3$SX>yUKdfp<?Tl6<w=b|0)Q?AmjI(DAr<m!KLwUet`&Gy3<-ry8(;3m(*DbsG0+U7B0sFV1$C0oh+zK9G067S&3(0_L&)@u#*D}7}sSDxU?Q)UaUmZKLd7w88l=j?l&Jt^%xy8ih*X<9*=SCYf4ka(cp*=Y7oX|{NTYl$%b0L(uC^AEuM1H|^ODLc)XW@&TPDO%<Kd(c}~1u?c=-a3vu-{{G+|H_@ML3ipJbE}zW&D`lTxzZtb+DuJ(hr27eTl?v5_|Z-*PLpw;5X(P_Wk0dh63e#W=l`c-*z#>+V64G^F@~Nrd>j<R=V!!lK3caUNN2a6p>^}H{4H4i7A$`YmcK=>w~6I%!Sc6Y`CIhLfmr?)EPo4@zX8kNfaPz%@;6}l8?gKhSpEhqe*>1k0n6Wj<!`|9H(>c2u>1{J{st_61D3x5%in<IZ@}_5VEG%c{0&(C1}uLAmcJpWN3sFS-+<+B!16a>`5UnO4OspL-nbFV-+<+B!16a>`5UnO4OspLEPn%*zX8kNfaPz%@;7{Q{e>2wXTUP>EO-w6e;&L5mV*_5QW?u%kL9n&^4A;MMyy5S)=`UIPaEZ{_#owA19+R#;2rQT*ogcBcDn^BR3U|rkiwTp;VYAgy;ArgQfNmC?MR^=DZmSm2$DexNCjyi9b^!DCOMP^vOx~Wl~!3Nl5rv#Cz5d@87Go)A{i%=aUvNfl5rv#Cz5d@87Go);#2$ZseSm=K74B3O6x>YP9)_-Qcfi0L{d&9<wR0WB;`a>P9)?+LQW*)L_$s^<U~SFB;*uJdlTO`gImBnFdr-+{)ON+K&v@^x(`3yhoA1lPxs-c`|#6sE3OksI`P+aORf`XI+3OmX*$2Tz2&TOyb)<OBF#pm*@!e7k!B;(Y($!kNV5@XHX_X}NOQX`5s>D)Nb_B!`7Y8tjWkaq&C^KpG%a?EXt7&Fi`^nx>oSojeQ1<1t7#8g!`P7o-ufu9eNJpgi0vc%(++9?r*$bt3t>1dgrU-3x6=Qrl*78UKTsAQ6U*?5Y1g&2|GVh{=oah0z@&E5uD6+9z&7rz<<4gD;)2=qZDTlgmQ}crI!HTp5XOT5AL!KOFmGW13$TJP%9L;r0TRidB#;bJKq^QB>C$HDq;7GVy2WYg7N@COoTd)ZP9371Iz&5lh<54_9_kPt>JT345FY9f9_kPt>JT345FY9f9_kPt{N>YTAEWM#IZPemFm;H-)FIlbL$vdDt-M_=Z`Vfd`plAD=TU=Mg0%C7KJf*7<k2DW=ridRU5Q=>d?Tmn3+$Da)Q`C0Q`3X;n*Q5Pvt-g`+CEC72=Ut*xVnO?KP0}rVuf|@&hylPSCYR0EBuA2|698KE_$&Q{izmU1yR5T5<xOZ0jVGj=ziD#>{Fh`YPinXK9tY-0#FF(Z^LT1uo^C`h6}6V!fLp%8ZNAc3#;M6YPhf(uCv;eCU9;dm;|PPso)B5CAbP)1Ez!Pz)Ua;%m&wkIbbf(yuFF<o53w$9+)q!vFF!T^$6EK3Ur&*kNN%y_$l}qcnU^81D1hj!E=<m^blhm99Rbj*1>^wa9|xASO*8z!GU$qW%I}6_AYY!6neA?>#zyyu<2X04(PrkH!TBhS_a&-47h0-aEo0yz;})GySr%_aMLp2re(lQUDi!q)=kTRo0b7LEdy>^2He!<-PGpY)Mwq)XWi81-PGpY)aKpP=H1k9-PGpY|Dx}xjkcan+Il*v>vq!CqidZFu;!52f7GolRn#AD6x;Y$-hQj;nfOeuoswRJRkXtfEJz)9Y?nLS-0_Ll7@c2wZxp#pymammFJ0;`dSuFhZ+*wM^YX7xiPs!%Ua9Nd&5Q%6<f>+Q%h#wY*}la{EZzUwEG<N@Qu>sG4M49AVUy9aR-i`|+GJFrUis2STb7NsEE{cEdNi$#8cibYREgiBZmH9KLPo5;%G1li24IsBj20Qi$aq$HKC^`M+Ep@o*kb5a^3p&$n86j-g5Yrlp~USb?$ew-!Pyg>J%K%ZiW<Z-U>SH81Zua9T-Cr;4P4d0Grt~_mutM7J<ZwEoITAm6(yhrSV0u9fkcoDQa~z51L^c%%%DbdtsXOmANveg2A&1ak?QBc3t%}|0ak)PfYsn7utwWw+6mXuBD5Ym`YQFua<Bn>icPM<UhW2az+SKq><0%x4LAfo1Bby8PzR2Ide8tI;1uz=!D--;9;*migd=DXj-W-DsVg83!~>i3nMI(bcC^%vmfF!$J6dW-OYLZ>9WAw^rFOK`PJK24zI)8_%=7h;J}`I&IeslzOHFSbcon&ngAG74*iAmW$!9nD>?WVx<g=T6c9YL;^4U#3yUAy_8N-<}UqpG}raW*{9=ItF+>{4y?7ADf?#8aWvFmPZuN&Lz#`e0gy>4u;8{6x~_PVjXZfvg`+v~>Wy5W!m4mseE0}eT0dmC(TgY9jwy$!av!S*)T-Ui#-V0#;EZzFZJr0zJWt0#5!q^|zowx*s>OR5*N10U!FUF5O>EWiqa$BQNMcM?bjDIgW3fpl>Gt*GsIIvzY751x((Pe+eC@!;ur@N_(QIvzZoPCT7XJe^KFolZQRPCT7XJe^KFolZQRPCT7Xb2L>aUQP>MP77WR^)YhPNsc<nQ71X-BuAa(sFNIZlA}&?)Jcvy$<Z2e^bk3^j~v}cj_zZu?|6LJ5%{np@L@-&CH#FSqnV$E2X*kE4j$COgF1Ln2M_AtK^;7(g9ml+pbj3?!Gk(@PzMj{;6WWcsDlS}@SqMJ)WL%~cyI_F9D)aj;K3nMT}`U1Np&@;t|ryhq`I0^SCi^$Qe91|tIhU@3hl3w>c5cczfjJ)C}&-ivo6Y67v-#ra@IvT>!O@>QO>$3XI+%DCm0*k3U3<WO(VQ%gg1@wrV-vW!kb2T(@0s{2zMIcP9xlDggcFJrxETn!ktFA(+GDO$*oexLA5ass*Q0_ZH$9zgHJB_<bqEw_{69l%1Z-SfE9!ph2(A_xm(CMs5ZtywJ{E=jd4(IjDu=p98??QpxPJ*)y6oeHW`1M1d>4tNCjyiUB-zt!nsB`*9hkt;anq}YlL%+aIO)~HNrVY6cNuTt{)991Z6UIq?z)+nexAx^1qq#znSvC87?-!#Rj<802dqJq6;p%;GzpIy5OP<F1p~N3og3gq6;p%%#n327*h&kN{s<{lXg5uJD#H*&(V(OXvcH3<2l;#9PN0Hc05Nro}(Sl(T?Y6$8)sfIok0Q?RbiIJViU6q8(4sj;CnHQ?%nL+VK?ac#3vBMLV9N9Z%7Yr)bAhwBsq-@f7WNiFUk1J6@t4FVT*dXvh1r<New3{Oovsc04~jo}ZoZ_6lF#0<7An2R4uhl0gbc1!*AN|0Zwd;mtg}nTI!{#}M=Z=sa)c;mtg}nTI#?@Ma#~%)^^`cry=g=HbmeyqSkL^YCUK-ps?Bd3ZAqZ|336Jd}E0Q0jfb8+v#{4{zw<4L!V}hd1=_h910^)4ZjJxAgFq9^TT!TY7j)4{zz=Ej_%Yhqv_bmLBF0L^6XQk~svC%p!<n9zi7I%_-NJ$?yzV2A&14VyDZ&2B627yaV0^8^QUHIrMykPwNiyX*<rxr$x`K=k3>CN*#J4m;@$+CER-_<>T*=@CQiv10?(b68-=Qe}IHPK*Ap&;SZ4T2T1q>B>ZQrU5nm>0BhHRwQJFPJz(uxuy!q2yB4fn3lchog!E|77DHR!+kh^U?*#XQ2f%~iVL*RBR<DJejw7ez$muw8Iu0Ku79S=SA0`$bCKewi79S=SA0`$bCKewi79WN&KFl~-$IO%Uv{ApxY=v^L0lY`g&HG>zs03TVHn1J+06W1aGJdB9f2R);*^NY)@d5UNeL#=tIRI+FA@CVE432<0a17Lg2H*hry!bn5_&aHaUj0|MN9a~cdW6iLH5+a5EMfrgd+~?T@Q2dyhtlwe((s2^Cl$m4ykGnw=8NK;CxK*;0#ZR5NC%npv}J)DPy~v>Krjdl21CIxpvU))z^abop3&e!PzJ`(8aftS1jd2!;9_w082<CMbb5?rEB@GVO5W3yyr(I7Pve`_;+xgto7Li*)iRex;iFi96+{6WNCe3s1*C#BKrbvdr5e_i!@6=<R}SmSVO=?PrW!j_jh(5+&QxP(s<AWG*qLhVOf`0<8aq>sovFsoRAXnVu`|`MwH&sV!`5=xT8`bR#_m*OcdD^F)!3bC>`payry9Fcjoqon?o`9-T3B6+-KoazRAYClu{+h+ooeh(HFl>OyHkVRsmAV9V|S{tJJr~oYBZr7O(;hb%F%>!G@%?#C`S{@(S&j|p&U&p$39hKpQ_P_a%@yJHmVvMRgI0RrsZxQEqD89x!Xs}-9B3G_R(^;4}ak${DqhB7hb|&cnN>uW&DMg@fTjkUw9dR;br`Vm+==~#$R|Df8k~Pg_rRceuBU76g9_M?Amhd+H&mLa$4?cXt}GQ<*tU7yBaiUE1I+wP1=ekZAFuqDFwEJ9bhN;1ni<F`YEWQ|7|ze1NMS_U_Y(v2l%c52WhK6#P?_5FgOANBdRu|O`FlC&1lnRY}*pUMLo9}oB$`mDQdcIa2j}kmv*{#-~*kYiyjjLSb!CTu_{nFhyanaL`8vU5CdXC9Eb-tkN^_tp-KYDAO)m?G(g`u+O`>O+iZ@o+KjesM%y-{ZJW`y&1l<Zv~9DD<{!oNqrrus42)r1$XIX@7zf6Ki@~Lg$eIWyfyrPBZH<?Mso+X54O|Uof>~fTxE|a9=1RMy9#O?Abzl)#43-#r?&%Wd(w%=Tz43pjU%C|yYW;uQFa1ru6ZL3CJz7zZR@9>v9cV=dTG4@4bf6U-XhjEF(ScTUpcNfxMF(1O0<AcSR=Cg#J6d5!E9_{+Nwnf5T5%GsIBBpZAGu}$RuBbjfYBu6ZX>zdNbWY0yN%?oZab{Ue$`{Y>akz-*spr*P(6029y?Tz9jXs1HS4hz_1KDfY(+h`q8?jOkFBW3R@7rF>ai8|*ob=GzLmFc<?UN}`&Qn*mA9v76W?W>Zv9~NL^;?1-os~lA8Z1ZU@O=Lwu2pDC-?;Hq7L#YEg)6cmfc_v*bDZ7{rrA_?;3EBv>xL7GjJFj0d?RQs0R(eAvLGFC>i4@8RIA!<0u*9&aPWh(iyZ~_0%nmThZHF(c4=oC8H@N<0vKdN(gb3l5v!hag>sAl#+4gTqFm2>p*WE=&b|2b)dHn^p<sLX=Tm=IiLs>gMnZW7z~DjVPFKk5_<m3XmBAY1JvWt+dA~N4!x~IZ|l(8I`r0#-rCVyJ9=wJZ=L9^6TNk!w@&odiQYQVTPJ$!L~otwt<#(vq<a}1=&c>SwWGIo^wy5v-lg>F46nj02h4K7EC<YTz$^#Ma=<JH%yPgi2h4K7tfv1)X0^bq7MRrnvsz$Q3(V4fS~z}MIDT3<ep)zwngu`2f}du=PqW~sS@6>=_-PjWGz)&31wYLKBhz4HB7Rx|Z<qlqGhk%~to#aAeg!MPf|Xyv%CBJMSFrLcSosyK{0dfnWsbAXft9tevKCg>!pd4$Sqm#`VP!3>tc8)aFtQd#*22hI7+DJ=Yhh$9jI4!`wJ`D#N|shimR3rZR!Wvu7@7b>6JTfp3{5z@|Aui8%&hP2zd>5zAOf(u1`JJrp$RZF0fr{P&;%Ho07DaCsO8`IakVhC7KYZs&{`N;3qxyRXe|t_g`u@Dv=)ZuoWqAZ4nvQ_(Bm-lI1D`wLyw=Mw%QCsn_*}(3~h#?%`mhXhBm{{W*FKGLz{zqI2U8_Ll}!6!dQIv+`xyt11th?2ev)}TOUD=iuQer-d6)e0UJmJ$sh%!f;5nhZ;;6h%`A`&azHK^1IB`JU_6)stFHwMI9>>D1B=0(;C}D`cn~}cmV(E?&#}<I0FQ(J1D*iC1WzH!XTUP>EO-tt{CV&KSPoWzmEaFxHFycE0c+VeW*s$)_0%k0WgdGu*Z|(6xAT3l2~>iuU>n#Dc7UDW6R-;eY86{x>lWC$1-5R1ty^I0R@k})wr(-&d0SxY78tt)#%_VJTVU)K7`p|=Zh^5|VC-Ws_B4z=4P#Hk*wZjJ1IA{+*bEq(aSofBY>v(CwyF2R*n45@y)ZTf#%93S3>cdMV>4iE28_*su^BKn6vpm^u{&YxP8hor#_oi%J7Mfj7`p|=Zh^5|VC)tcy9LH>fw5a)>=qci1;%cHv3+3dP8hor#_oi%J7MfcF!m!D+XQ1jg0UaL*pFcBZWy~8#_oo(yJ2h<jIDyPRWP;+##X`DDi~V@W2<0n6^yNdv3p?bZW#M1j17gcp)i(xU+AN~11zGyb}`>ejK^T?V}{<P#06trFxCZQT`<-KV_h)T1!G+>)&*l-F!l&+?1YV--?GQbhtz#Y-G|hDNZp6jPa$<5QrC0JbPKExsr!(+52^c*x(})Qkh%}4`;fYiT=tR6K62SdF8j!3AGz!!mwn{2k6iYV%ghGT`>yattOulLqXHYi;_yaIyipTx)WjP#$qeYVSZ(baNbd+O^W|Uzc#jmm4>o~HuoY|r+rbX76MO=8$$ZIkwJ)Ct8m)VtZOr&3?Z5{*K^JAc0W81@&bRG&1Xgwoy=!B^MPM8l4=zT(%KlUGeu^A<1}p>50-am`n>jG~TX5j$|1u6(;eZtmSmA&*;0pr1E{;{&x6Y3P-z5KNS>GnGx{Y2-C$It!`_<}oiS>G_vKkNT(CJmpM3>HYG%wbd`13&lC<H~I4=4sDpdT0n27{qsI2fTh2_}GvU=m<nJGG_`YE2!~nmVX8bx>>Spw`q8G^VSAT2lwLrVeUN9n_jSs5Ny^YwD2R+MD>k8QcOGyGpI8gIZGuwWbbgO&!#lI;b^uP;2U-cGN=csD;{53$>#bv)0o}t>^UDYCUJpt{O(}tS5KYlRN9lo%Q6-dU9tyxwD?!Sx@e)CwJD%Y}fa=<9)CRRD!Kw8`utZfSuqI5NHu?hfVFUsU0@8!=`pwY2*OkH9(JLJ;e8C;4nA>>cBBj4;p}j9;8f=1#&<UC<X(;ATSsV1;e;jzloDKp#>F00UJmJ$sh%!f;6D@<$v>=T>d{&cmG#)_HR>PUrTPT!v_yA?I27$2-6N?1;Vic;aGuitUx$cAYAG7>)DwQD-h0H(n#i#MlzQ)lDVXj%q5LvE@>olNh6s{8p&MJNam6<Kb%ryF5mN6rQ%kwkT&8!eGA)IizgMr+|Cr*lT&0~O%BKf`J68Rg?g_S{6oF^Rxv06{lFkF7z_o&!3a<W#&EA*w|N{G4<>MKBA5iGfT`dLa3#13Tmz<qp4JkMXM$N^Hn<+l0ds-$bMSpLxCP7uc<rp1l){=xDa>O|Vcnz@R!&M`?W7cXb5dA8DTNi3QdmPN1^+#Sb(BKzic(nVB!tzJLRe2JgcX%Suo1_x5y!C+$FUK|k=zkea`i}VFOu7f<o04CT-XQ~Ho}FCaItPuI4dWGvvyKAt0#rCeo{CqD1{pbKn*wu4uQ|WVQ>W0fn%T^Gyn(i8hJ1x4@Ts{h&*$ySsskYgAsZ7vuXIVY522gtg4u$l0Y&*aw-+1fpm}wd$K?dC<4V`AQ%J&gP~v;7%r<QW~tHOLQn?AFv?&oxCo2`;{hv-!^Q&GSO6OfU}FJnEP#y#u(1F(7Qn^=*jNA?`@qH`)<%kjk%M96U>G@=Jqlyh9e|ZXSy3)l=8&B4NMh&zXZo&3!Zhhof@h3S@G^d>9r!>ekoq-XRb8YTgLK)K9YpAw2+~Oc$sh%!f;5mWQVT_D;YckUsf8moZ7brCP8`ySLppItCl2YvA)Pp+6Nhx-kPd6EFb`rb{V?<K9&ZH;sUb$5vBrUudF5yJ`d>^P;$p)Ro~YNsiztt(LI2Za)xFN{<q5I%hW`{^QqMU*t1bE6epUjZJy8GcGSB-YJl1``U;9OYU)BaMc<68SJJ9r4zsKLgZqbeYW`76A+vPXb4fVfA%(~qzO3pZVI%{Tdl~ckKIz47gjsDZz+eAFBo-?d>;s3(lASu>sLlHyIb4jmX*Ead(>&r0e*v+H5o}<5;2XSXz?dUoBqUY#u=0Q|<3Q1dw<V1VWogHUBMbg>PdtSdo&rw6q(Q)&D1;PDx^W4eaUvy6U_v+k}zsk*TzxmxO&0{@ByL*ma?M-*jIiDG)Pp7>{^3=wWd^-}6{9_ba;7a)&Yihoq|Euo&Wz6h3|CwCrJmZ|?fZzKy*+h%XT0oop{uc?g3|~k3PDa1R1ehb~J;k>$M6T%0k7nVO69#xh9>;?j5Rj#u@0IG?dS{H@+zXP<$)2NAJx49_6^_2aGBc+d<Ua4$-?^7DI;LKo`da>Ydh+r__kDr)*1ABeQzzUy{k40T`33(w<tS9n>?NRg$p4}FoU{PDOy>05uX9Y_C2^ZMg5I5wb52utJUp?LoIKpEEh72$pd4%$Nx6HpA*@$NbUtwZ2Re7q)liW$?3AnZUpwSN8?8wJi_;#gjb?6~4&)4<O=rCK>s*sZ+;3`b_&57qFm$tM$`OAJvtjgDrf~n?<$X?=>1+?uAdke_Eh%eI%-%C}r#bk%d9=$sh!3(ef!wI?(e8$Bjb?sRk4=^H_=toJ!i3ZEwC*@gXx-PmBG&@CVyDMYViXB}u36N>s3zppsq+$x6@8YjdB4uUAlb+FT=qlby#EE|Nw2N^^j!9Y_vi?)OMW@pqfcLU$K+qro9{iAEjR}~Vo$nr@HO*W^QND?#VGPZ=jSCLM}EANQcNr*9;R53AUjiVUN5LvIrH4>gPzaopx<t7(0{!$=(k-H^n6wW4PFcM0AB2WZ7tBa^IQ$|Tq}WI%4TW*Y9-LK)&WH(b7kdWJ>oeq<~cCxIWX>7k9N*PHnB*jh;v#JNg|6Rq%nc}v_!1PMDMdU6{%Q}%T<J0Hdc{NF7mk!4}B(|JmfTo(tj?WI3zV6ebG`1M^3j9F6I-CyzV5tABlw{vxf<PjKq?W*)P$?r}(5Gv1j#|P2?3K5(`0QD+&LA%tAzJnaFJe;oHb970GSFF0w`jA)^!sxA6%@ik}ef;-lAl-pAYT=aY{d55UJ7KKUX~B@$I4Q-xIP3AJPuvSluq$Tv+SoQ8}~!DJ7gLS*ejb2?>B9^KRwp(RcjhR2wN%p>(07=cwV0zE^tv=_ht-8-cFhBOn>S@91BP;bqlo)QTUiU?VopKu_xlt}n6lyDd|6}>KX8EZw1p(YXoA1-As{X|A~_0_!KcnW@Rm}Umy)%d+(@Pj=nG&`t`zz=$n7UJvXz>>wZ^)JDzjbOdlI}N>u!ffG6sBk4zxDqN{2}L^Tgc*9yjWEVazUe)vv?eRjWhLv#E7530-M36u;U3GCnom~YlM+5D;gb?RDdCe6J}Kc-s_;p{CRW}SCMjW(5++%NNmgN!RhVQICRs)Mt+Fz(qDK1|$C_0th*hz|s#sxFgs>_?SQR0xiV#*M3ab)@RdK?qFkw}guqsSg6$Yzz5q`=iL|A2!Re~+TB#SV~B22OflPtm{i!dokm=rHeiWh4UA{>em4n+xvqJ%?H!l7h1lt2$$qSSXZODw_?i?GBZEU^enEZS-ij-Wj}L|76Y#1b1UnM^n((1sFdK?$^>NXv<4Mv5>aMVOHw)+0$)|5kz-vi5f$<3()bA%hXQJZZeTPCd^0!JAc!>arwTGA(^9V=Q-Bp0vDg*=lLCva6MKl=TwpWb16}eCtx{3)WTEHP$z*8?D>)zN+7_O7T;&M)9wERw;gwb&6L9tyJ8*PVrmpWL3cqk6|*qCNPVu$y`%d&)Pl+w|_;yCUY0f8G|Ryxo1u4E&6dQDCxq?D+23u23Ga7o4*8B{i>EZalLC_eo1~kq}P#?S#8JowV7X=&G|p|dX^lqHzSLO$nll_{nSz)BDR$>U;YHwwdiLcnTKR`m{d~VN-CUO@j7$zV<aUnBE{9rkz{_PdY9)`;EjY!Jin4zMElKDIeStSCMy=Kq_=Ao@%5(n2r=GAnjRttmdeb0x6I0ak^BG1Ea$ag9Ww!6W}S{dbF5d!werg^_~jRz`332}pZ9!#Ug!tuO@4$~*^lCbDZPp!Z+Snt{D`6J>-Xt3Qb`%BcycC1t?b%J8^?YAH@W{~?mxu+A9KYf^)P*YOIc6k5q~*x{f+gZ|7Je_F?oI%cbw)9R`R8F{}JT(sK~E{7QXvPgI;I)LDK&a>0&i8er+NSy((mztPu5k?$9IqttK0EJ{;}2*J;MA*XXI2`}L};kMjK(J>S3Q>ObiALNj++IaRMj!o4-zdxU$P-0R@pUEEv4y&2s5CHK~G?@^`a!Rfp?NZt^#M%`=j_hBUZB){u5iC-a&<$C5aZ+$}PH3(oEX%AfgI@hc+*8u9!?2%u(?+lz(dd{ib@78N5klOo&QOESV@ascZy^z3q+>%!v<l+e}EjelvZ4PL54CR>BcmcZ+yc@xOb2ox`@fVb|bLhPl(qwOiQL?wfY}s4kKG|F0$FjG=Z)9(U7iDjSf5_en+u2(o#5jyKvtc##4hw$0!vfo^vcm$lj2#x(aFrbvSm&G_78s$-eo8h{XTu-1(OYAqhsMSpPB!)*wCUfL0roJkv8AnT48W7M(F2yS&9KCWnZE~vT_tQYz*6&Xyj<H&U;$VT*sa@k7r4*-U0?T8@WeUd(%1i1eJ6rFjU(p<hvD|_<A^@tE;-XCVY{3+g02tiy)q(3juRzJmoPWz*HSqiBH^f@7%r9YatY^f<@e0+>Yn54%rm!0c(*i#ERyi<ppac+BetFqJ`i;LXwUJQh@Z>xlM+5B;jbn9UC=dulH&~$z7rHrrGz`>iF+i?H4;*5iD)syBSFW3urBDBdVQqD4BfrQkrz;1m$tH)wSnU^!UzfDy3a%=M`p@#zJz^)t{f)eg|aD6Ae;!Uh#W6r;COoE%*eUl7%t(Od(Ciu(DC<!j@L#Wiu~dn;X^&g>mz?G$B#?+w1h7N{klqyHwNANV$iQ|1pWF~3I8eKHVLVD_k{c83~fA-C(ZD9?{O5m7Znu<BR$>6kzK*(qtM5wLNm1W9H*LR7DU|_we*azU(oTOp5sfRM#%9r^UMswF%s(IOQI&r@iYnVl5n<Mc~ekqw@Y}Jgg=#Pba42Dgv%uSEqMQoaCy)1>Zq6HxLm@wB-|`_1;P&{ls4CB^fCI<s459RmvDd2ak_3!;J8*oyM!(Y+azq)p~PTb8675JjD(3nzvjwu9|=o)&R-fmO2UgIypC{D^yLy>EulU$C;ApS{+<qj=z4D$jXp;2jDA4EM<x8Zgiq=)_6a%G*Ze8^IXV8dgujzt+vIpn&@~(6_#Fu=dd}~R-YOyb9$gbHt%1=;B$O7AXlb#CmUh5sX#opd6GKmZOn!{k+_;!zInI=DF5&lM`bv0#gu^7fP{Q#N>T4#(Tp`EPC7juF{`)cWB}5ZrejIbJgbzvhG~o*|k4qRhUKR6V%-U}ZH*(ECW7bO;IDRAO_^%RrVhdyY#hjFIn}oY0+$SNw#&pFTlH)HVJT75V@2{~T`ZzYK`%F)4XZ;$REul@qR2{}iJ7TP~nVG**O2%FiJ4nJ25(dst3dSyooh;!r3H6y7v9o)QDI;U=ioNfw@b<uQ?EA6XW2<79OSn|RpGx?Igv%t<*ZekiwH&|PbEf;Qvw!_i!g2}U3c7xC(69UD?LL=K+R<aBEi6|0HFOTd_0c&%*sep}Awj6m$HXPdak_-L5|+wcLnIs};YERVEj2$RO~PymhY;Rs?IOH|T`*arC`5Z&^Fr7YT|F-0&DK+dH?d2eQrYY^tkihxd-`7X>{RMT>&t{QEc)Jg)&p`Sdr+(QB(|kp`rbdwukTt}zf?UTY50x&`m~(CLyp(Ta~I1KpO^3sdG77<+}q{ei{<H8$kUg|(|;gOze(b`U7kBt;$LC;E8&$AUT@W5g*@ebiKkqyUo2O?Bj;a{Gmnb@Sf`(89Me}alAb3TAL=I>cKt+t<%vd(zTP-)eUrO#<=$ly&rjrdmc;Xk9Di4BB<w5CdReYnC+S=zzb=*YhvePY%3FUd;Tn1Om*m}lBJcZq>nHMF@}`mx&s#s2*fz=aIwgO!?j>9;dGZ^1_m}juEH}&Xz4EMu)=Hg1%ineW$eHUTRl`J5lO_I(<@{nfKf!O+9FX(Z$obdh{A-f7XC!TZmbA^2RQ+C3^`=gh<%B%<4N28&lB$;^o;R%f2scRDTIHHMbj+4Q%Vxqs)^&t&R@QS?kI7T+k-LUU{5Q)Je<pAJnB?SGN!4_@=0-`|T#@n=_JSwP?8*r%EN|&+*jrhLwBxYbExW&}ne51_)Xycn#>xy6_7$b2MoqJ7y|_}x!1z=B+_6@zHP=|$Gy^SP>ReLnAf>Ld>Rr~RS)7Dnl9D2MZYjI8vmdrPO$-Mm4~NN9`dM6>IdWy4#E>l4r$`DjB~?XoWwxYeqNFE7(vvRtekAD$m-J*ydeS64F%nybPKmKw;<xD7j018!LgFuz_%D_C$Fd)}QloX8YJk4icva`W@s<u%sBpMKOUn3XNH}4aoY^Q>ZkC++yN;7<F45P>nde1c-qdL`w(7JQ|IleOHdyS0A4uAMC-J-~XWp0C-j^62?b2^|)T(!|tFru)G(^gkzmZh!lq=WEyUdjwyH(!hI(h5)lK+>=uLbg^gXJCP2J&2Ta=PSXvE*bQi6LLYbcwl1ay3bEwV&i_Uu(RUh2(9q#Q%nJbER9JVwHQNB!_(x!#^aoCnX=ea=uFBuH@|;a?N46W~)ALI4nhk`y{r@B+Zx08%>uqPnP&6NSGvP8!2g<Drvi1(l$xbRwg-cx$tm`PNyYTr&Hxf%xmP=^%Bn}iTQOoeo<mem*WySpCiXMx&C!|VvJmqFHg*s9H<DqyId13*C$Gv<6%*ltVa?hZ^(L+go(7O2KEHhBNoF5Z<Sx!J&^Gi<9qH<W{q7LSEwI<!~TI5S`*GZTSq(0adn*0GIqsCC*|V0979`LykGi43<Lky(EZ@}zO?We27a%?`!uxYtNmX5T|<|;p9jtd!_XzLUC+cZ|JJ3j_CF|lRcT-wL#^+OHV@pRucQ1`xo5{E*ALM;A{@9~!etUZF5wXgn<d;O;eSZzl<++X-<2>{!qvjVPXgz){WRW?aG`|9C3MNJuc(u9y*_S}^Z$_WWjXUlIo4LXh*5V}(?&gqeyH!U7RcT7K0Qi1^OLkJ*U|R-Yg&7MM~m{G=s(&(&r*f-DD9*VsYZH@97YRz(V^2X{J&2u)stcemdP2XFg8qd;d9ZB*Ts6Q*Ss~_#WMU;Y{eF_8@bv#8SiO}O<An1%3-a=#zC#c#y_Nt{+*P|9_vAEovgZTy-DJKTkE*7kDaWw4b<<rQSRNS%L3voljB9&)>$<-J1LvGxo8PuZ@Rf_Wnj<B0B=8#oYQ~bPMgr#dswC$+6u9n%Y-?T@{RGAO}I{nGjw?6ggJy)T{Dev#x++FUMIg^H{(h|8LMFl>{}^Evg75gw=TYm_;r}S=m)pWlbtRD?Oayr;ScRO4jhHaYM4uCmztw0EMb-lf?CC{mOe9mCQ4Q$%2r2dJ=?CnApBUdKZx3^Y6*7-UGbS*@wr@aSgtrCSLi)KKT)4b4}S>#3i-60-7Y=n3LVt_B+A^gQ=if65#>w2N?@N(-9zBl{fH7zwd@*d3D$4D11P$qMEAO5(lSw6)66p#u^b!Czm@FjIfOp8cB7sC$#C@*CG0V5M7?TKPIXeXs%EUj30n3Wuo;a?_l2c&r-Y|}%$x4u`McDos!Hv~#(b_0t0U^D`a*q4&V=<m<q2}p2DFq$5r%O0N7{Si4HPkuKipj_(p03QRgS`Bgtjt2hVZF-x6;60-SPLMx8mQYzWcdG&~roNxsj5xfYhU;wX=5@SKVvl)giVkq^B<=(|mFmEv`%W_R5~HF_J!~Vf<ePQ2!A',
    'RSPPoster': 'c-o|W2S8NE)A;VbD-=bJUZj_!DE$EGT`XY3f?ZJ5#1?xawj{<LdyN{S28q4J*kX@87VH{J)DUAqqfvo-_n+PO?%f0N_xrx@kJ-Gtd0S>@XJ=<;X7><A2w9<th(kS_W@KjRC%k!%&?aAmIRB=tTeb79>bDZ1tt}Dq>e;ki`?SS#iZ>v1aU;C1Zq+U{V&%$~#}LB(pq8G61A7e#_B=8PDl9`tjr#T)HU!|-P+voMn)Mwprl_&1Z*znic138`?S6fF^$uuOQ3~&#LW=GOfCep;Q=vX+ANlqhIDB*i<oXkQKZ#I%ivfcRdu>>Du0BHcP`~QyfxSi#;o6|p@ID*zdk*R~uuo!s=l%$l#v(+H3>iFZIDY{ZA+)iYzDKmL#BKYJtsi~Sqd~$O)W8hUzgvb&d+GDftnF*{3-x`>np?)fR}~^i_=9rh{q^0U3&ZsbtB0C3XEn+GxHJmk(ou7yM0t>EzUSb(f-A+}z#F8DRGb6YGT}+ip(5@Jd1mNND~hM_`=CCfhNDBs)AL6G2g?Mq22h$$-zjga?y;V69FKA_eC8e?ccq7+%$Vr+|6{WF|0wIum7!c?QidU=_!)6$P>Pr$YkyX_i{D?NTy>m~;4=p)p28p{h~MewTxBb$m*zDS64ydXF<c9SLHryfevX8v9@4+UXJay4g{QTwtTAQP`2JjczD8Pj`g0j5iG8Q|v_Kw^+~8fXm?F7wc*m0A33ng*MAKp9D1MF*lK`(majfqZC`^LEcq%l2D?A~kLGl-$xyFPqpd{rCl!PxBDj^j@3KkQAlmICm^5}#_^B@;^4u$jsq@QScVuh6Oxdlz!K4^oc-yr=8Z3rn%_E|_FC|C6tds=fLhTHTzJYTct3gJC`|4ErGer|7gqkISBB}=LX0I!B|`$>3;DNgoTOop>6hgz_QC`B0o^n<4?Mb~=jYQ3*t>wC@g=SR|iDsu*S;bZS)^iui)pZ<fQ70v*^05BnW3s1v)8BCrKw+(pLlpLkc<xr3OyD<eJJ0Tga*L)(C^sd}c#q9vzHGV&hn$V=M23`|B2bdDf8}a>rN{aZpQ=R$mq0kRtbY9RjM|>VePRi}b^<#;<D@*f0PJJw`mwlcqKC_XhkPMYVGJY4+?<ny9n#gq21tEitkodg-)6|tuc?0<yQ|)((K;*;f>V(GDct^+MCGh-8<g0oD<4^N)s3n(#T=71XL_Zr7*@HaD&nSR^Y=Gp$y+s27pHa2a&N`lj;&VDp_*ayn;0)WzMHsW^AbTOvyc8FBro$rDo<5E5<cXxPJW1S56b5{sU@B81O_V)H$iI^x4gXU4#61Q1b_K=Y7bpWiL@_|yOh`>&)%#rhoT)5=xkTG7M~y)~Btdx>nv^L}zPgUo5H*7Nl?Hjb7!%nDb<lU)k+;GIb;f@qz{8LuPih;KL=&`=@Ly6y9WbXl^S(wQ^r<X`HA@CpOadAf!)HCprr+UnB7>_@xGY~Bqs;{<`v7E-kRnME3Q&wk0jfceMgt$v?_t0{(3T<&z7GI?dW~#IA+o{08DbS?0RKqhUVu!7b%}lk{!Wzf_dYTY=@kBuZ#D9V6sNF6*$PX;cJY}GPY>Z~$P-`)^fUu#H--qKX2mT;t)Z?fG|~RzS11cVKnnc8FaT1Nm@FY>3JLf@NSyFAj8oL3WegkfE5ibK=E1WoaY5e1#V|lf@cA3)%QK+mGgOazW=Ie}XTzMzHh#v{ENQr{h>(dO598=}Ln?*CdM~~=?16s!C>+@5pSgJCN9jv)4SJOZWs{qX&-c|%^qnzrf1?a?0(g*)ElY+T@XUaeW`c?7HHua_)`Tf~fZTWw<NrTP4t2qmf1xlkl;Wyi_`j%2N@N{!#@j(o|Aw4YQ_x)cS$gjSeQOMJ;6IcHIh9Ql=sq4K4~0YWrQgklqaa)cJbe$f0Y2#ksVipyx?Tqw{|;kloWoRCdI@wG1iZW(*8H6)0^di`_!c~OgZw-JWmq!&3eTqSTxo)#WF|9wQ8bLrDq{k;734cj-oZL?7Ut6bG%Y~^_+J>i*Pt`Pc!5lI1Noi6^zqXu2<qNVK0{tKan{0<d}cT-KIa(UvG*^aZ=hq6(MYShissWN$nShnHnYU?y+(0l1dIbD&;>JODP2tTvrDaabtc6(b*I|-$Wx$sU3F{)9)kp9RYaf4c_{2-iQ9<Gq_h?E$GXx^p#O((bM|yV4TWTQD<tvzYmjg7L=Bl-A#B%$kR985(WgR1_n0a0Pf6DfJPA+73-EV%9o~R{#&3u#@gzPZlEjcC(uz}X^*LM4mGg05=)Tx}rTcqNJ5Og%H&1U*f6pHc2Dax~jlaUP@glqyYS@Sm;djKHcoTo9A&#VSh*NP5SPh8Pu-ens)5)`;tOn_i-%(??Xl?pv(9qTRVaNLy>9+?P9(;d)#QoFv1E5bSsG1xkC&(pI4&5#12seP+&h6&*K*uj|*SXhRwZejyQdqH_VwCc+yb<yU^H6>qzC^a;q2wspLbl?uWDowCgp(cQ4=#nQAl2j_QjeIE2jo6}PDbKA<R0k){d6Py@i?HdFYtCGN=3a<Uo;#Qqq%4ST8>K4CbSPdMCIrSdV?{x!l5_{$Kxd29Dj*F2da(coQX4Ti;M9Rd<5Sj9BDwjNCe3s%}5*4iwq>=$wso593y3<oESI{&W8))8gp@Y3Z8(!z+(``2E3j;#)r8`ypY_*XYnuOd*VU5lZWIiDZppQ&x9xc;$GxavYG6}YsqS|7Djj#SxMfI1IPt-_g2UU*&`3&kjAJjXah}Q-~Bb3fF`3aP<ON!oks`J5p)log7xxu?1md)TkL?7u_bZ9gK#_C1&_x?cm)0wuf|XDZG0d9MG}C6qDd^SBxA`OQcNb2AIMaEfvf|5f{h~ZL<o7sg&{Zm8B*gs<c^1-V7wHC;x#A?e~%jBRUrG0!@7PFwZ|_}I=+Ki<0mK|zXkp0cQk<5qECnh4I=hvAhAPZh(8)ZywMzzhGu}yHIYQ2nIsi`MdH!tBpJ;kS!gk7NpjJ*q%Hc6bVRE_XIlf(=?BsiZ6Sluc31_rk|AU;>I5?EI$4T-A)lkGWHH)LW}?5zarBJ*ik^aO{Fht-p1X-E$qn?5T*C_TH|EF_Ovqoj5!VoFIY+GFFb?Kiu^(rT134EQ&H3RJE)=KY7F;~e<&tnqE`jvGi;x!GLE-oZkidzcHCLg|sEAmiA*er^g=V9rq!q~{?a)TF8zkUibb-u8f0CcD1$l|<V-KzY4#MF$lhffgV0-C>3JJlx@NT>l|AcfX1>Zy~&^po;ZAL$lQK&xdj3yBsIz%R58;)RC&JsIvYV6FJV;9Z>>yZQQ3+ve@uooVPh7ou4DX~F|NDFj}e1~p>y`_L)l8K^FGQNTO5o@#y<gO<k33|!^beF70cDN5}h=;(Qyd33$t~!Oppy{9&oFreNYh(#}PEMj%<RZ4`l-M8Sl%CweD)J1CBEINnbb$Pb9KnW`iSMG*<ZJW?DMe?<G<23s$4$8y<PB@uA+!>!(PzXF1!8L)iMrwUusUR;zsNrHnq0=&Tr6?H1-O*FC%y4Bd<CB;LF6|QidS%6_$Xe6=i>u-FY>~pkRP6i{P84MwI-tw{2hwNr(m@@4cgR26pK%wCZPFu#Q&fUpp7-df1sYA`DDRr)`zIkP~wEfkpMKF1fsD-i$)VaG?MtBZ%8`&k~BdJNprM><e+7wHTs_9qqU?nT2H#6)uaR3K>DFl(jWauK0!OkFtn2lM|;Q^v<+6Y`=kUtAREw4vK-wY%g`gT2|Xs;&<k=3Rglx@B{_rsA(s$OZX*M^gWi&>=smfP5&0dPkr&vURN#7~3M<J|?8KSj5Y8RjaSGg+bHf3g6OQ1#aTw=`<G4Vq<9u-p=Z|AKEpEaE;6$zwPT+!Z8W)apxJ2BFOUA9aROE#F!|rM@YJj^U4ek!wat~ySdm?Mx4VmHg$O3mnmbeqDhx3s+?tt3BuAv=%hI-&C&<-D<7Wffri65gJ{3mJ-yO(Js5ltm==p5|Ieglp4D4B$glPTx~`2zh)zC_2!WONa<%gbZ|DkBTg6|x9jBJ*)Wt{!&htgt6%jlDS=?8Dh&U(ODDaT=V#Md5TV0%vj2xEa?3zrn9Tya&L)beKyc&?J~oOVK*C3ue(dbOSv?FOeSRkTdp!8I*{d;e6Z&e+KK}EW8v}!)?GNr|=E@h*%Owl0))IAF`foClw%rL%DdaDc6xJ<OXvk+@A`y!dBs<2v)=>(iN=~9TkO&!HT7db&73@!-|`V$BI`9UTL9pQTi(*lu625WoKoPa;Wli<#gpD<r?K?<zD3p<t60<<tvqq%1zZ>HA=NW^^@wJ>Z$6TIzSzz?yVlH{z|=0eO>*~%*`y&OlOvAmSdK0HqGpqS%q1(d5n20^I_%_%x9P{Hvisyi}^nDU(L(R@0mX}e`levu(oJu5nvH(kzvu=qN_zei{Ta%EoNA(w%BcP#Nxcg3yUgCKg%S`=9V2S3oHj&j<lR?InQ#XWvS(E%fpuEEN@sovV2(&*Q;O8xt^|Gn|j^q^{+Rg-iCUI>Yc53z23um74@p?o7K0g?^!>oe)IYr>W{AfMg5KSZ(B9A3b2Z@O0jBb)yb;2)o`ncRx_=ZSgp0%YIVr!tkrF+a;w)3P=lBT=?z*n=+dBXgJBIOG?>v~af2Tk{M6uRgUi+`>tyQ|)*Y?;T92}xYF%o*+xm!gg~ne~sF|Z#uK7W;L-UK~jOLo=Pt89XgH4#t5S#HfGi{dGJhORk8)6%0n`PV9w!7^h+ljU-Y)fo++8(k!Yx}qDTRYCq)2^vqJG+5)bL^JeowK`P_sH(0o!;Ku-rnBNKHPqQ{doJC_Dk&7+HbYLW&fxBKlTO(ONUMly&Z-)jCYvnu-M@@hg%MRI=pq{9333J9a9~1919#LI?i-l;<(mvtK)vhla7xZUpnfY?47)v8ap*{%5-Yu)Xk~bX`0hQr`=9RoNhWjc6#N+J6kwAID0#%J5O?+<-EkX#CebNG3N`;x1GzK|8X|BG;ncs(Yi#sq`I_n>E<%j<#U(mF3VijyKHwk;u`3xb4_*4am{z_<NBHF3D--m4_zxj<*V1wvte$-5e@G(eCp=u7V4JZmhG13*3)gV+c~$pZZF+6?xF6j+y}ZZaNp<thliy{s>c|QpFQ4rI(kNXw)FhkbCu^s&pTcUFK4gDUddi<y}Ehz_Zs8%rPo}qZC)3>&Ad~*^St|ef9^fcd$adR?}y&JPk>JwpD%rO`CRq+!{@D!!Pnl`-#5m$nQv#`PkqPxmigKGwf6hMZ@J%gzk`0K{jU0J{N4Nm{ag9>_8;Rv+y6WNgZ`(r^|d+LF53RuQQ9xH^R=tATeRic*D!JG1vmu+1Vja-1hfq38qhCbc)-MfnE^`z)&^`1*dK5*utA_}pe`^quuWjEz(IlI0@nv_4?GcM8PqbUQ&8`qZ-aIQoeruDRs}}~cL**B9vVD3cy{oz;IiO*jVv1lHp*z!uF=9q-!<CQ=;ubq8(nO4r?GY8gvQy8J2ozAJfiW8#;Y3t6=D?<7SbkUY{*w3^FmgJl!ojMITCU{<VmPH)IC%e+A_2-bZqF<&~HOGgzgGG9C|MFM(Cr^H(|;!n=tpVps?t$w6NT;&S6DiL&Fw?tq$85b|UO$xMjFwxKDU!czk&K@G;?EhR+LM8GbhWdiWpVFT$%L)DgB3J`u4I84;}`dPR(hm=|#>;%dYn5fu^oNSnxj$f(Ga$d-`<Bd11gh};!<IPzTNjmSrlFC+C)=21CO`BCGezK&WDbuy|Vs#<5Jv(tI%8tD>r*}6PkPu&3BXx-Pk1-iAmt<fmjJvt#eJ324=tLS;rE2B%JcSj$IJ|BHE`f>EXF{&8%7+p+eO#7GtF{5L?jyWFlcdTb@quAKk?AT7R{bE<eUW~mH`>u&|lei{XP1ZEo(&RvsGfi&9*~V$((&9$OZH;>v?;IZ%-y*(W{FwL|@yp`3#~+M89e*|cLHzUh$^?sqf`qRVHYHq2c$>&2Hb@Lh{3LN?;#Z0D67MHIOMIWCOwuH|B{fc(l(al)e=<sLkn9Nm@{)Tcf0ev5`B3uN<m<@~lPi*|Q_NDrQwmbnr`%6@nc65dFLhk%n$%ONSJEugV$+J!rl&1RTa&gqZExC%v`cBfr#(-rOpi%#n%*(JFnw_Pxb%|ro#}_t&!%5bf0$m8UY%i<;gsQ*5uTBl(JUiBqff?|j4w0hXROLNkZ~&GO2+++XBqD^m6<-7p_%cSoimFvhh~1BIX!bx=Kjo+na?vTvs78pS!r4MS$(oT%PP*AmbEbJNY?qR=djbth26+j@KJG~Z=0ifr~yKe8ZQmD^@8mcXp3sjE0-(aTb1$~$NljKY5pL+6z8e#z4uh46W7WNa-N*8?5$j(kGQOVM0a)WP~S1APmL_0CR;D42NuIf*kzTH_CN4DoXZ?SSLayM8gN7YA<=OY5HWz?N%0O!H9)oq`Cu=N=^rhv@o9upxwHHOY|U3-oqp7Bt%_GPQQhOu@Pqg(d^7$OzRP=YnCvtdgu2YmgWgT|mulP#U&aa}TwP&=lir{a16;tE<tIXZ^n(oktpuNH;7xGzMG|}_u7G_Y!1-a2e}V|t!tS*KE8zV#*d^H2QEs-e9D}cu;NR4M_m$xD<Zv0j%R$4bs~;sMxMH{23JJcc2EOwod>Nkb{zr<pST0dkZi}gXg{4`Q1m9Kz-=-3LhX}V|@KzH1sHuKvf1m_Ei-?TAsS;kl33LRVxq`Hp$`wiF%21_Hj`l}&PlDH^d#F_3Rat%MAJUCDqvJ9>B)my*4ZJr>?aY_M8Gi}+3(yw=TtAIFXTpoj!c%1QDwE*nV1FmoV;N_}ms}9}s1UydUlgrxxxAm`JkZ&W&OAdFw0}XELooAVBGr*>_W7uNVlbP5cyZFqqzGXawhNmXhOO9Ctf&ws<KDe&I!b+<FSYR&e3J^8H&j||hIwj@oMCTHB}IgTy}g}E?ciW<M^rvsWJI)17v<w)8vzf0A0LfFF1~YUOMaJ8ZBj~>f0-TLutjs9X^oRo9aQ)BUCSB2%*p-Esviw#wxU@}-M02sMU!v0=*SZSIIy<ZIQxp@e2&p4m+wJwkl@$wQD#e`o_h<x%^7xMjUXCA<85#6rHhJ=j{NUP;?kk~xo-PreFRtKg(Z0jQ%(>2Zy56xa?D7fh#3;8W{2ERFr}K0?!QycKGNRD-XS;lBlPRu-2opjS44gkrD^4}2(>~PD!8?(3b2MDrMJIMV{H=|0ZoEng+{zp_8L0}+A@5%Q{nPo{yOuh_~;ORO+Zk%cW^*sKV0y{`uSDZeIab!^`{y91*~Wl(=@(%PP2sO@i>v+QGSu~3u}eVp`aQvG!o#OWN@RbN`W~6SV{1;=sueh3@+u@;&rg6r0)yx%R1{b$~d9@A_>l9g3x<K0L%$LS??WzBQ&(<A0xr3JA>K;o|>DPUN;$ZpD*T*rFP`~>mUVfF^gLZEe0aw7~^kjGA5Gy7}0&awd(IubK0MI)HNq%X6w}EHCnyYJSBYZ`z8k_2yHvP<A06(esEpGV6z|Qs&O?pM>fXUsj(xJxpcH?pIrR#;Gr$IMke+O&DN^!T|QHNvJzI*nC{%nPLaZ#Q#(O<f3O--IyQ&s2_(Xc%+8B&tpKOv$sJ?#=Y)2N3hZ(;e>{BO#l|U89Cuq`?&^zKJ|lb|e#i1B@QB+jgKq%a396%B);~7RLcTIgB$*(u_Zlq^^q?}KKJ-Te_C%9Ji2Q&q_{U-Vxl3ho>L@qPOh`ChRg*+WoaM5%V3xl(;-;!J(T<Cg(XLQ^+DJPA&S-a-MJ~}k`9V2LLGv>H%O!{S^|&R!6MqJZ&PIL%zl$HpZ!l89k5M;OoNdDx6~On(HD?-2s;IG?W||M!vbiy`{L2m3#L<{WTbAH!(GLvcAb=-I_0U;3m%X0`YkFPvm5B90{}f}G#*iv%8arrx20e`KC|Nrjz{*A8|H7yZVH!xPsDbQd?|&59Vf7(deOrY3D4aXbG>}wL12MrPnFf+7Y9K=US1G;NN}eieAp2SUV8`b=GYv$5pEaBp=)&k*B*Dwj35m<(^tvYWqxN`!1~J!EkEvbIAcTHp0X&>(5UHXDvEP)RX%MNR1`#W(C&x%9&|G$)lT0Jni~o?`x2*l1xWfAfl*4!@w*G)_k2SEoaFoGpsq|6cUnVc-OYkRaa2~Jcop8wVuQ_$~H>!KpySNtbou0o!AMlBa%xX^gR%>|59ajATwt1xVBpO&~sl2mh>zWr`!o2N4%)w#@0uMehiKp{|C66c!=#E2ni|$SFk-zTo3!LH$2DDG<*D1+7C^Xd#_b;=<?$~V5%E7+gn`h&)2d|QJ$z2xq?!+Jas*7iA-_%}NKks?>FJRygQ(Q019530Hf#~&t_%oO|E&2825bg-{Z2|w!gAx#Vz_~(+dUUQ~Oml<9*GrRxBl&aW9RDLW)8o!yrYs_fI2>l3O-o)0lMZMIay<~_x-FZfRJSrU2>Mkn(ST~@W1O-2YS6BzVr81Rd-sAo66G1HPvwzG52zuFG_dgJwrC-jMIAeGzU8E>rYz!nmc!V1K#loKQxkaRy~s;$d=A&q#H-{Tn_CzK8(zVv-2+X8t%!6$=*S4Vht8Jv2Rqo<TNC{F&obOMFtL%Jdj9Zdyf@dEubff*!0MmM9Xnd*C-qGXzGuLn0Nb4AheYv}C;6BBU(hbC{|uYcy%=w=g!r{Z&~7BaPZ`?<Zn24B)VH+<HmS)SR_`Aa&)_SeJ@043=d1l1B?aKVWmeb`H#mt^QLsOX2C6PH+zU?Zo0Q*r$BxQ>L@8>;Rz8^&r80C49TAYA8~Ad5Q}qMme6?cpySF&M&r@x|@C2d`teAF-)EZ%Z7XI0(R1UgOV`W3m9>WPqS;~h(o%-KFGZZzg5>eCg)M)5Lun{MMwBqZ0=#Eya!aws<@z(7Jv-uK_@I<X&bgW-@ym?kaS8LLcyv5Jv@XwF0Xp+-5y!ywc`T5PNa9EXL!CIrHRl;OVUs3k22iysA1l%{M?t{O~i;b*5taC9joR=+Z0UW80sZw!(K$O2$r2=~6dt*!U6N0iUaobU&aNBon8i(YUj`j2N_4oJnJJx&4pq}MpE^zbp2S|GL$Qz^o>N#jjZycoa&-(h)PruIc*GZUsD`7I#pl6&H0q~7743~oyzAku)2u}f>poHmyeQW3hLj6S&ybQf(Ivqs*0w=wsoF55N2h>?ddrs&fOdeqp>1?U^(Zt=qu<%Z^Nd;*c8y5AOliGGpc=RXAar^h?M*YLjZ1n2F?iVAl^GIypChay}VmqXAJCf;)T45Y%3nrEE<HLD=?^hiHPR$3cacdnz`uctRq-9KPoL$GbLaSlWt4qK=4XK_Ikwk=sR7{lmGL@a~5;WK&Z&V9kuY}+LOMV{4XSSc~*lzVOuCGg8>73MpnD!y__|r!xzS*{kuUMg<W2B;5qAsirFN~To_ZHgIew<rlKs>P?f<UU1X+r{(J$gYW+qL@$=O*dO({LC+yPVG#dTG>8MO{ajsXm%q+<iUn&aYXox~HE(M!fgr++n7IUFcuX0I0mSMUJAp1R24SJtMtF0~q%F<P%mtKObsXzh0Si`vm;mt~^3(QG9xtt=v6DoozVdrLQs1cnl)Uxc!VLhl{-G!g$gjRy=wBb>KCuD}RZYU(ibjO7QdeoeW+i!LNW<yr#Z7T+}3ZCY@n@!t<Clj?pJcFtyQ^lMEHgwoJP$rX@hbxWIIqN+@xKVN@*01H&q&qd^=B8Odg+0H4bL%iys8B<p1Pmm9b`;Uyv*_W$@T(_sYoQB=<05NAlfVm%h%XL)9YG0>R9S>{zD9IQ7qKh;&h4>}k6p@aICGl~f1$_%d<MRa@*yqr-)fL}x9b@h)p8xFAiuzuoOCcH?nh}TePzZ=u7gnH(SaL{Z?IGYDT{sO}U2LDMv4d0O31>I&28wW!LejuzSY~ScbX9Rw*=PAw$_OrfmS(#CJp?xUL2|Em8ZscgTp0nxFty3qQ*QpbyDJOsGoy)6V(7v>QykD9vlyG><zrrdC=X1!HroKaTQ#s=Xf0(0_p>7*dq6=t52>V7AE*o`h81Cv9*a{a8I%3^**B3BByN1N}QnskPKJ(mQ$~91fVm71RT#;X&ve{2-z793J)UMgogBmR?U5X1kbg0n^nO=@>@Y-_yQrea{w}Fz>-bd@824rx5=Hjkval!HD{QN^Oxs%D^>YLSBTwe7?adzBb*ewut`Czb6h_g%%H_l4Bdlbe>fbSy~g8mJ&Ne;gTaSFzD{s!AUE<nben=BtGr1?b5>8@94)E#nhPyC7MUS&(ZjFmG~sJ61Xw_KQe5HpX&{eu(3bGbP8b}^p1E!1a(lRvRPS|s8VFTqv#+f9@!Uc>HakSRCpj<yNdLT_cYz`D3q>eUbvHe@$Bi*zCt<oT}&^%#DlaK`z|#a-4mVI@G-qAaRb5_N%8UxwH_N-cRW3RyX9cq3A)KBbmg69e>$fhSNcKOgrze;$8A&TDZR7%ugvI`aoR>yHB!1u82`jk-70OP~lxIfOVZm`~jJgQxjpS5^0_ep7^lcj0waJ(`66DoYuaOGGZIGRjtf7fJ9kqA<!<+KvRjMyiET1_??vUoX>~HX31!))+4x=n&piMZ%x0o`Ul`gf+(b{vo<XIG^9(JakN_FI^fBvA*@2GOKdug1%YG$jY55t%tN!dcODER?wquR;y+rH*J<QQM%1y(|~QUO16qSD^G4n^*17KsXu3<xk==$YH5@=vtDl!^}N&4igG~)Uk>ph6dng$w3GFElgLGHB`(@5gYSbFB2>e=D!{K0+gjGuO(GY)tqUL6<CZg>`K-9NgcvrCDqqG9+o_@^8~e<&jit&U_55pbUkRLdfpOj@k@Ko0&XeH)ocC57!7PAR&^?&aXi0;{?4zj?Xs;oiwT+Yg_>H)&<CrcBXYW-$Nom%hU1f#p-rmkbc5isU%Va^CFV+1PBE6{oY_yZsM@}MtL<zOpf!+*Xs5%L1^Q+5u?_9ZZ=kA5pxt#*64KKNj2Tz_nsNVn5fHRhJT_%57y}oTzYI%bAX{9BzJh_5K$Mi_BJ4rhVEbNP+O440lHskFYvXb9|)A<9qU-iF<G4V;!cr&+h`POFO;`#<$Tv~8(#VCe1OQ}AXMVEFFU%H<PVmm4w)%X2taI+n?ErZ&~G0U>Qu+hS=uHFs}&chu%qoX}>hrHm>+gC%q+`~HgS!2cDXA2ia4?B%d@!@%0yR^r@@iC`|MK3Bm`<#dVwQcq`w%M0&TIANW`0f+=vs7k@{Z@icg-AdOj|TWwS^nk7%9NjJ|NBH)c?XTIBY%l0zhV!w3GEYYOoEjS^apMW+js60rQ9pgmh?(0mn<u{MJz|*^_eYcpJ+>x;M`hfOWG&ek_32t25%+7kK%u1{T?X6&qAb{1ZUo?eWEw(mFRtX#k^T2%k@5Sm!p@J3zf=Um6fAjs}$(3jBY}IKO7gBrzd6gNqB=T>XpRzr_^7-zR^eEBg*%n39!Amnwcgj|CkKd_|^5B_sUuh!w#u2?QUL=aCeD{^z*dF%D=gcKmICqY|wv(cG%JC{eSaSIHOAn*Cn)FPHgr1%seA@r_9~}78e-Sg%AxjL+lM;A;IOnIc08Zgo8!vHQpe>*GlkUfagnal?1Pp<v(p+DD^%BeJLBYjS>~-%STgf;>rSfe)HzWQK6$DTH^k}_dfm}@D|_eZ`9!SS=a`(Hp10ArE;^mb#UrJEtaRYwhC^B%!?z<a!CqO@e*O9p)QO+E<M2oevJczyu*V6_%%b07C$=km-WSRoWmcDZ=TSM`z*d`Oe?+`ht2q@D_>zi)n!+o3o=FUT`*p7v=wC_b6#kui3&Uwwl#QRaPu*DFL!L3JTrIk&Fh2mbd@4E?8P1vt0+6zz2<)#%D-jY;ByW?|BxS`Me~l(@83l~&kH<D8khMJo!%N`v%*3t(Wz3H6_oyDxkUd<AH0WICwt$b_Ioy~dWim$^-M>x7yTzjyMiW?Sx=}7<>I^_n<uTBH^;7^QE+SUqD-z>zxvr^eN*nupig@b6xW#bYz{sYd-YISyVtY1{!pCj&)6KKUJ4FcwWoepFKTFz+!P-)kAIAhWv+^vSSa^ox2Eojnz%sS(S}U!H{cu%(|i1=dShDJ)Q*^%{!9bvz;)uw!y?b$xO@5X-Garuv%i<QM`V<zx$nL`^<O{X+WqnL=^xdbZWi~%Zn16sxtQ4ej!mi$`?QJ?_$NW(18up`Q!8v=A?Q=AMP{hcF~;?)!9)t52`4_&PR*M%F(_!_qz*;yxO-x{{z9maPiUmK_py{Yqqw%|<8IF8;%DC&*P+9TO1Gv-D?6ofQ&Ky&X<A*}w5>R9rOZy?DjPSo<a5*5f=FYdM;cC@9@?x=yL5hCau#Xd%(D^fs>j_~_{~Ny&6IxnBC;*VulkN6Z&lwEal{1O^NG01En*|-T?@Y4P$}(D1l{wAxI-aK2Y*lVGwJ(8Ts7`W93kkiPel8`T}ca**K>_<(oUz8$)zX4Do4avmKybKl*-MQ>Z_2~2Rk3mc!HhL%~7zXiT3D^(Jr?x>TxZ~$)>sqNOiU#m~qpACxRJAXpHt|sL)@lrAA6BwTyNrI|oNccLFL4u6TI`Hl872ex9weR&Kj^;?)^`S)fmlHX!~?Vo}mh))iQ_@pfWnY)YGfg=vd^xOV?3&-3rc_y&af`E`gr8aL_3aqsv)sV|GR&qnHvID#`6MHt+Cya?BV1i6L`@ct^kO48uHBfOt0E4SS6f<-_G<yyff3wkz*8nLm~%Q41F&HXRB=Yxy*eb2C4VIg*VHugXF)hq`S=-fTS*Iygn9sQqm+~~!d&eobYqIa(hA(^I2<0Pcrzkr}1cBp8u7PLkmsxiKXhycO`1vd8MS3bE!Lj=OT*9BO2-7_6dRcxXj=<;{v7oT6PE;AtTPGn@q?cUxhrVbjGP#QAKifdrD56*-kX{?GQcp04PVEKXT<@vAS+d_T{m-1@`IGaUf%*tU0-0i?((I{^-d*P#t9J#2Rjob2@D~BRk9_AZkz89KLNAq(I7w666S1(y|5!?rx`4)fatx3gSaEhTV%;@V-t}X2w#v*@gWw_b_)g9<e6X9#obS43=!~U$T488#`WPPv$TFCS7!zFC5qk@&u0oGz`x)L+&na>HHI!<+)yGWeD-_-3Qzq;LCE|0v%ZNb+BU7E`O!fK_xqLdM9EkmmW?0{nO)~-=3U>8>f`O5^)hnGg;1iE1Xlk@jDA(lnQkSHKsc553N3M0^uFpt_Iw*PZtlGi@+gGCEOM-t8-y{t4ncIDDJc5M@^BI97$d_CjMs->@I^SR_=!GfF-sSIzBQ!@Nu=g07aIIaXXO7%tkM;J_)YGlTq=X6K|+>hP3tXNOSwQ7)HnQKD1kF5zNok?(Y36UO;ZePG1EPMk3ec@!l1?#sJO7kjZqc%~IZ5t`7D&JPT1$>$qIT%}s(qjc(u?_#iuEB*x^mrIC(isifg7FMXjrkC>+ZT$8aEFb!Ls8KM{=CrUMraZLe47l{&!p)#-?ZW_ej~Jxf0Ww(R%&~yLC{SD0KP_s6If^JgqIlMz<FyJO|3-Ed&D@>K<lS#k_bPFAF=#Gy8|WoS;JcsoLY7nobF^EiMrQgX4!25yfs(W&N<o+IPisX%OSqh0=NWZj!|BMu=IjtTi4*UH44W(TvWXq7bVviEVC6<81n1h(Z4MpAGr^)1x@^sfGvBU`oa6&@V<Q=y}2e(tu{x%{%Ws`IubQuNAiftAb=|})x)V?Qkx5<T~;k_oCJHT-mPnMB<!rFEb*$^Z0wyP(`*p5<{|E*9t&9TJ!oqZT!ytgKc#{ZYego*+Czpl5%c!~y#Qh=Fsu<E6V%!yLMJ!%3^`g6?mzT~bZTDEBG4toZh>=rm+Yopviw~`?AANQbvgJ!FV*28jotloW4gu$1$hTXCk@Vc_shpRZlwR;bSEd$IfVK@rE%FPjn{lRH&cyC%wK?p%f_pjar{Xi#;tUx@QB#Z_aMhj;}3p;epIG}LaA*q?|qE%WHD3{SrL2Fe#~D>Ws?KjiB(*<-fJvg?ciYM6&2-W=HP%=kL`8M`pP*1$C(y@u-c@FoibUU7?qtJMUGCM605=O_{|IWWBRglS0rwuF`^>&=isE0skieb_*-#hWpKJb5_?rCo1@Daf8@xy8lnOoG5HGKHRe55feaUX#uYbkD;T0yH&pkl+A21`_n_-J%n8T^r9(yTx-XR;rFuYD4^}!l3W5nVphnoKxfj=Q?!;C&<=8>9HL5FBT{x|(p0X)!ylQuNTIFNfN7gp$OQ;yZaG%W_C%D^$>ZX7bjYfxx$;BJ|wn@YIZD7QI@1fXS)fP~OoOEt27A?yRd)fggas2@9)T<C@ckhn79^yN90%uy)21Q4jzzo@{dK<LP%Ch+!B}R*{WR$E8FA*cn1o%J+ewKQrC3ukpzXFyl1_x{OVn*>OQIo&HW@N4U;k503)@y)s$Dvy+dR`a`+IiOli*TndZE*gg{rrl-L%DTag8qBbt@>DX7qV5~TC9;f&M=D?eUN_{F#~v!1i!-Ki7|`Io(fbmqia5<EnyAz;s3<l3JP#nzMP~hzSVCec~yn_1I9S+sSM*JaV=yXv=87VhCgKRffD?z;ie3pB*Cv@!9ryL+%=U^DoNz7Q>c!1LE?TZ;lEY&oN8_i{}>QYuy<C&kvlK`FX%;(efM1pGn?3LAvucq`b~y$-!|tjH*c-?*YA+(WwI|xlzk^n_%Vr*Bub2~HR#23Bo5YlVRT@*hZcRtEGrryP;Nlcve6_RSKY=ZDEauf+q_av!TD0nZw;4N&7SlwH>1aZ9e#lSdE)u}0&<rxg0Q<3MOU1`pRHQL@2B;!{EQ;a#gQ1q{7&F2<%Y}P%W3^}z)SH@tfxXfMH0LW9Twm)68>x?nu{Z`mW_lbXlF7wXlHBL{5RsSq4?VZWdz?2r401rhkpB)(4MRsaCklK3qD_t*VFFs&CB^{=n<?pfgrb5D4&8h6(~ioK=_J|n%(Wa{G)_z3Eh!`MS<C%XlR5T&M%%47CmLy@2#@=wfOR*(FX_fD_lmWH1cfT)_VBqiPN?W(Y9PRrl7N#v-Q1w?bna3nzp@rZ|u-K7_V{f(&_M*v{$Tc^-btiTalWZk+lThAi`C6s#1cQn~6|*%HyrL0>8&A>3g7^sTAFlJQrgpt4y_;TS%?V68$Rze7OXlBZr%nOYpfe_)ZztD*$f&0bGSkY(%Ki%&e7^d!w-yz}A#o3!DM9un~W5Y(<eLE4SIyx?+gAR)TMpV<p3OyXd*;qSBCPh=B#GgRRa_(*@sBY3|<S*U`O)4cxf$OnAq^yXQ6EVR-k6{2e}A!h_T&{9YBDtu>nf?_ht2LHEFrgWpT0>(Ap`>c>l$^1-wkz)Hht*hRwXsEk%C)MF$#JxL+K%@QT5{3eVs=!S1`8>!q-soWJ~eRS-VPbIjFicnv$RNqxueaV2ozu~!Zz4AH4?<S*Wf@UGIzkdz>cN835RLL^h8JNmt^jSvI`J%GNrulLB<mKF@gLnD{Hi!9fe9wgGfdR9IAGtt?{%ufrBX8Wh>GtpXFY)kRiu-M7o$kOlr!&Xq<!|eL?&F`>w{7#bedx?NkO+TQt_<um)Bn==L2U<r-u}BsV|z4h){Wb>V$I+V)lXnP&2aC~Y0H;F%mMU9eHwcEspzkLh9tP^sS!?k!)+yX%s)6IFB=`R77{#IJ|on7Br4CB=T}ur`Fq3pcx#}pkKu2HCD=Q>AW}8jL|v^QWW?>N+7XmmmD<(|=*ZboN((j{j{1mWI3ViewfmYBrI`gKcUW3j@LkXT{d>j_o-sUkE5A{zouYOLvvv1#cXJ)xCosai#LJ$)yXw-+D7$_KdiPn8-@bJ6tb?6iEo^(E+a<nfkFX5oX_r3Z?K-r`NeZqyzdg|lFU{IQdjL9TsfmBU3-Aw{J!82OxI%fGYC^V5;Z*;WHUW<;;!ZrpLHyk}CLX&dmHiF;yb@I`qK&)<r-_X6>K!@D+MFuqSvXDfjI|knw{mNgEm)iE6dxDx5-)klFYV9)-Yl=~L)z&#LB0sM_v5KzCe<=vpP-fR6da|!0=b<vA}O&=L$?TrHLhuexvf7<k56`Tk8s%Snq0^QHFR=v@(SvZHaN}M#lglmB%#@qHWUY6@`xL&YC_i)Y^&D#`NcSLkz9<UQmNM3;x3I|497P7^Wo2f%Y7aX=bvHQ;eSFA9CF~~h=C_}U|;^hrjr9loZQXd5bRzB5XDh}Vo?U=0$+ckv$pZ|@>JM>wM&>mKHd^jfY(FR>7$6hk0;W=wLlTTBFq`)&0;7WxW(J}Gf%%f50{=a0QIojw(aNU&-AhB)wb}fblv9zvwQeyAA|*_H7dA&n7_gQ1~-$Kf4a(J+u{(fq^53Gek=Rl#l7`74*&A}DnFS2i@(kPI;LBfVbktT`sT&#oa8C`iMi<qcb~)BRs2Zs0<Yu0w}0S4w)cp^Uq^gCEPi-PX*R5q#_v6o-~_b<_^&K>NbnhH?dh5vZS-lYYC84Es!oHv_yu@?*NB1h$0SdwY~th;8|UI;-7$YP7{9u<>vnaM-hJ55pJK-$ZAtTXgFkDd-`(ajQD5~^{YfRX7xuz<H{S;jz{^yBzISGER2y-z`aAm8k;Stm=c(Vkvjn^ue(GYtyI9nhuOL?n2O0V+(=o(2Fu{Tj@CrE`EZBtcsfQthEL3|iTV@FLUixcw%%uTSoC-nOSG7CapgEF-2d{Pv?b<c8<JE)F?Gt-9Y0^8fee`}s`pOx&RqyT=$1S_{#;s<4o37yBC|q^?w4R?esb9azXTA7oI#&go70}vBp*2U1u^F*hjo6C4*lK{O31~K~OP8>YSNCH}s2Gpx#VQ`s3y*?|0ha#lOnzJMZkER_y7%U{%~+YvXqQ3yL0f8pc3_*-B$1%gr}wLG@qbo!1S2m7*_J_ajCn*G=jqcVXg_vVZotm({2<RjRV+7Ay_80gVJiD#yac}XVuBC9*>Zz}pxT_AI5=R0uc=}ed~a{xBtE{0g`M(;#R&7G_?~#W;SimLT+Q;dxU4j}#`j$Cy@PFRe0;2vg-})%i>C{1b9J=+pPQD-kNcmrt&06>zP)`?N=lNG<>G0eAB<9k;IGXsfcG2(?V%0~K%scHmDSQRrwK*kiu%Xz_w)DpbYo?J3af3W+8?(xUj(%|vfAu9CM#khh3X=i&2t?dd9`3c8}1;j?i6XW*zB|Z`ycTmvIfN)QA_%)X>HtW{WQutaC^r4)q!0K_Smn#_aCvd_0uWq!tNqm82JHyDUbH^EhYRM>dWz44w3{c9h{b~hCbeE9g`jq5c46j9-l;~^$88`)T4OTiuSc|9y8u9A)<%%POsw6Cd}pM){Xl*XbVp1+1AlkjgGLMsM5RxlN&Z{(j=!-uXd&mVGKQLlT+W%Bi>?&eQs7O2tSj$2F(e5D}=s%YgP`FhrNca(Y7UM0y5iHtq!hB=-*rC8SAvbr$_Ik{slV!aA#`Js;Jf1ZOoe0VSM8d!I;Gt*X*v;-@afwuB&}mV(RYm^v11PYMp{?2D@ap2+eIC5aC_iu=&GUo&Vh1+rcd^wVSthY(UmvzNB{VF+W|EjYp_Um^APgy*;4*_y|h@KZ`rQW#>_hpSFyT%TZ<9*?+%a@efK{i;T3i3|4v*9${wnKP$b-UMy{yk)ECbYf=WR22<E-0P>2)iBa!a22SP=<79;`H@kXh)lwE02Nw42;`(LuCDZjw4F866vHxWqTeb`j_~MH?)-q-J(jGmQZv5DCMlF1JK3SuPq4pOhEyXV4ehb&GUAS=FIy`^h;w5|cE?K;f=1u@Ce};XlmlQiAD3rznP{wltEMS*dR$p#?a{Kt>L;3mc5uE};LjCZkgO6BaFw>piUpc;0>9|LiqM8=#14D9JL{#&Y<F|FEXCrAFOrKsN?oa7S9wNv_v+JUKqZ{rIxpq4)+Er7?s;@F{VnI!|gq2Md!>xf`7`3(uh7Iie688mdukTA$4A>(6z;66NDwEUU>j5DrC*(X^M@CHAD^7E>Mf;tgwUYKNTj1Ct#c5G(rFCtAx~f?o>J;F-_;j%@zMs1K+BJTMNP$BV1yp#sJ3BK9+Vam#a~0^ajyyyXT*|E#;A|hF5Z>3Q4Xh!eZ(X2sfds$8eB?kG{WQ2y3sIi8_15YfME|Z<n3vD{_V7q>jYy9P|E|}kv-Q&g?poB>rN(~Kto_AqeP>a6CF!T35TQKxVfpI+Rvv{Jx^bISv)CDCoxi|jF}g^5!5mVP&FEyb$Lr5+Nd11^rUfTte0FTn_lq1cdVtTDR(x&s{d)Uf)*8?=iQDe~U2@ufvB1#~!|_BoF>T~%;rz>o&B?gBeWK6t??0)VvF%5#;GcfM$JS<URFm&&?=u)T4FqobgK`Rw@Bzbo(Hczi@#)5l@XDC6CVzgAQ&uI*nF={)OF6Y_S<X}lm)ddd8l7oSBd0MFeE!T9trT+OxV1R)d9^1i^KIwO>Hw_eZ@k2z{Kcb3q1;4uC^=!aLM#U^FJ+9EBQ57O6i4o_9{CLWKjZ%>EL2}Od-gk?pE^}&3(hYX+k*LJY-{*)9J#jY@qcP7M`{Z^Y{s^F@5hltt0U`bYXr14##{?4uOlr}YvnaI++Vh|S1-APyWZh{gZ7p3Rs9ui!v8Aa;c8a(u{uShhRPQ3>Jt)fKgieaIVOtW18lu^``CIdj^0PsXni}0Xdf)kUx@@1Fvk<ko5H&6`jK@R3)qit+^R)D?Uh)+!`KV6?ll+Ti>x0Qe8yR1m*9_fWZJxs;4T(FZ~6)TaNbV%+Y9$s24H_2K&<qy`0M;l{<{7N+Yw|LPX`IRsl2`FW$%ip7oJ5%-xF3=N6`@t?@x+ZST=S-9OG~4i3oPy2v%f>Kr2;L)?Sf|_+_|=y8u%9s@{$MpU%`6gFQss2GiN%D9H2S%nI?hQJNbv;V$caW^6uj8Wygwujq2x1l4Hl_2wy5f(=dd#b}E#i#ef=>8uWYu~-ST^SSB(er<M{Nd%#m&si-8q+0%aJDIA-kfZv89FN5u9PHrEDKnHWU^IN-rdH(V4ZFA~YPO&OI#xs*5iNu+h+F*_Q`nrnk6>mKPRxKHwj(=czSvP%xZ}l4<8$u4Nt5o){pS9pN%yDs`+U&&K3^ROX=v?eA9DDdJR5yZno}`%-itYNUd)?YF{ks$Pw?E&Cl~fv+9$`yjqmFaoVxJ)TY{#M#r+H;9Avy#LJ-Wh>|%*J)eRc1c`ELcZXldf<5Fj~%qy%Ror{|%hVH%B<lzP;qU&MAUkv&Fvkw#y%UzUD8e=`TS2-PKhL-B+F;vme#yGO*P)9X&^f{`vw8fZ+Xerp~$ignVsLl&J_8K#$SI0%2qoX@7%I`XUeAnweh7Re~eduRczo<*W@DaT_FX|K%-Em>(UL!{qbY9pgN;l_=Zas=8ckMQradri_m(3bx#|R<fFgS|GHEIN;;=%pKCfJUfKX8O69>6bfFAR?K@zBM&TetjbXJ0aN)75V6@Y?sDtJ-wOPHjISqjY@>;`Gy~2ZDD|Mc@WzErglC;TT&-F2?pafA`6quiri111~oX;JxD5|NnQn#j|@U^o$2S!ZeF-;Vy1=rVnC&_A;Bs5iwd&E5IRQ<B<%$0dDg|0xcA9svJfkpe8MJl4krLX;M;x2aFt9H(d@bZP8+BrJ^=z1njxJ%u;hiw00*mOHC43YUJ2o6R~W>eNSGfnt}%HSW}1A%6J3MT7CHN>hB<>w`h?LiTi%Xs+Bu;u3WiuSJ%|kt~5biX{uyyrn<jq;}_3PK#MFUM3qcM6BAE_?*ius*BPdnBpLmeEM$aN#*8#4lv`)4vsO-7l~T?aF{c==BITs9Cx}UsXJoo4LoG!qO1%;AJPb9(kbZm&4icm(zq!1eAI$1!6s(X_5NuijOyl%6%;Dy!=CGR;bpFC2eWo;Ov0%Fvv_C1V&=CtZY<oO${~Fx2SCBTDzrV7};?A3X+|Dl#@ec|r#7;^1r<Z)T(Bbx_n4o1*K1nIqYvs?qm-ezAGt%MtvDDy@AfJc={%PXoLF<ld=F@(4<~IU%2@ogfFPt&)HwJ|3yy!oP-C}C68}0hQ;t^i6XG~7xpJN-Gk(|u$ckQfg<n0z3<;q_mRW_r~6yv|AAL?BCLqWk0m1n+b*3ppH5g!igp0DGRO7*`yp{rdw>~A)}=^##^X*$q6R$Pk=IjUH+LwHAbK07{q7gzHg?0MKbz6aXDxWxEQ;0@uOGrUWezjKyG3QlP$Of#5^6Hh8p_&|EM3xjI~IJ?{B44VsdPq7*HhYiIWhy)6HYCvEbLuW)64i_noCVsm5VB3mIc&kGH&ca6<+Yt9|cl_VdfPmmo>(LKZkuDdn@tp>q$l!ku$cgBc`%U|jKZbF0PPb{Ak!Re+Y-YQgTVm|F0h!=SCHOSau1ewiWcgQ!C!^^uYBSqi-4b_K6(+b;58Yk8{EzjO8tVfY*noKwZ;2jA0UiOePTtN2xSLtH5vYf(9_mMZQM*1x7g>FqW$;nVGkHt&O!6kYm}l~q=$RDYPLwXp%XCZh4e~O2^_Sr1MemaUFOc9@jQQ!gIaxoh8T(OlJixmptKY1L1P@{w8HYj)&$tt+f5GnIOYa1rcV)1XUH&?gxrMIyG(gul|HUiA*gY$_@?BX<hc+31-+TNpA-_j#*}HC_!)m+r4A#X2*kZWyaKu;Z8+k1s7V_lEtydE^`iHOjY6M@+KU7RAiS6Axwxs&j^6y%A?%evj<r4P0q+U^9TYbP1^ho6}&;>=A7h?>4q-Q~K(U<H$Y!sz58S7F>6axR8oDwUIBTeCkV<P94ef&M6WEs_ruwIct9tpl>FZ%?A8P=DVBjF86k-dQfqT-uuKAPEWT-c2`M)6hiI3XB)p6HtRHVV{QP<7aDV6PRks`zNE%5JBa)~H33_CZzmmA8NCFy_z?RpTB#`f$#G|4zlEKqBCgtmtZ5N2riY1Sc$98^?{mcaNV$u_8>zqguQlwHFw*JmUeJ4@Cw$k7E=Y+Y@?%)QFErnc3`+Tym6V#)TFz>9O~5{Dak0e3(`9ce?QpYsrv$yA@3YDFT>;1I>Sj*cvy{`Ub8tiip2f4Z5E;#(`;lHlhJeI2}nB_3DkMIvl^5nc<tVt=-afbGyGU|FPZNPlt87w6;f|jxN@7aD!j4LhszU>##|Mb37h8o*z7^$9(?s&wSPXe@A2OEbKgW#feVCO!H=rM9cTmJj<y;<9AFh5EMsm7m*~br-oX>G=c(e3}$8lBz7uOVEYrkwSt(L`)Xs{_!U5^?+&!BI3FBZ8eok}fI8SauqC6;h6lq&-(Rg?ckvpw%*Z<pRH7}4dns{LA>NFx_{CYcD2u-b+<#YzD-FE2s7t`^X#wOOCfjM*M%u>EomSS(EM+sAt+E9zLQi|~)!Y{F_cj#tC)uF_xT1%}2XVp`JrCfDp5B3pX%6jL495+4ORlT_t1-Xx)&EqE8a2Gnie=MA>+w{qfh&6EMf2~^@Q-;GaYySvL1hv<00J_fm@~a265#uc?Xo+1IN^pQL1!~v(Sx4f9rKl*>&jc=2E$vlb4Y_LdU}_^i82@Lat5oT;nx?U`4{{c{pe}SR`eM@Y7|`2Lv1}k2wT-F8lBE|y}BsiDSKgvD4>68>Z_qy&SoA~xlI+*u%_sh+Z|<NA6x$Ks&N!=D6eP(<^9D|FC5(8FTzy;^c*pRYXvyGkAUA;GQJO!%9-A`F})|YG!9Cr7i4;>5IGG3`H567)W^zUkkNl~7a>N^pZSp?3f6dmk-%`w(<+D&VKa#<&%pWFL6!l*O?)l=gL?A^xTd_?B|l;G;x-;$z4keux`0)SLp#OhB;d}$d9ic35`OnP&+x8mua944*xgISk$WZUdm9m#K*L3n2HG~*MjWYik)crsZSCHCp6hApXWOm)EB3*rpi3xFH`t#X#rBNQ!TvV<-_?J;qTC7*u-tv<p#_V$7Xs2~EpTj^G}Ql#bBJ&E?s`BQZe_An?5XMkHj2MUA~%Ybg$i23FPpHkR8zENG4b|L7H9J3j^VV}SboRY4Qt3R`j(qE;119uY=|{fkj3Dg=jZ@<;gb+S*HGWdT8-XQd_sUTkHPGAr{{=hJTk~2#*QBzFB1fkbXxUxzl9^?$4r?5C!P0x`b9$2<Pn8~ZSlarujYjYM!C51)%MZhzvT|<G=Evq=1+<1n4kOgZoi?j(r}BMUV{0+4mlA#i7uccz;Ix*rh%wg2@*+wFO}fa2u5|~Uje^jQ5U>a4mZn@;QP^S!&oVQfds!o^Go+2RS5U6TFb8!m0yG;+$u`%Lc$x4lxMb?&`!JyN$1g`h4KqLpyb$y{@=K`KRdF}u$*3o)Ur+5yNt*SEn8N$lkO#Aa`pdkFA*uM>s}&$zOh$S8xVR0tGdvuM2Hk~5~9H{_(h2m^@6H2-Eo(jHDkr7*Yug}WzA?Y(_8pW8;=sYn}c8Y!kK0xP4QwJ<bmHvo8F1$Q{RDru_&=7xTWSK8LYIU_M;e$pC6dTbhrawO5#r9qF)Z-zWk4TfykE%2cQnS+tCj;;UDrN-6jc<B?8aJ)a1{ZXKL_e+n%0(T@+b1wN-;=0+)7M`a5M$yi{P%syJ)wrN_QyoEsE}|6YQ}Ge-Ra7?r?YM4>2BoCn-t{=pr0Sff;m58}%c%=0I4EJ-td!V381oRzS8EFC)q^c?9kT~nc^F~*u~1v-e2I2;Rw!CAu|P)E^}u|SrWd;$1>q|a2-0{;0`uzE(C0#KxjP_yw6x6!Rv%;pybHu4LGP?NrSZH}$0Dpm{#PfBT2H5W#8yI6y(>;@>43(!>4qD6Sf7hlL~6P$hD)v6G9FB@)yVzDH|OSlb+DA|dablMV)lNI4BuyBIL1N1t1{&o0%o%u_J{DwRRA1J}ki!tJi7Sxg=!mp4w%#xCAjCm2^*NBRp%4(%b#MWj#XvDFmwk2I=lvgFnP4Q4JLKTSq0qc}?9lm=vdBMOM1?lf_sT$y`>fdQ3J@s`N&vdA!wn)f<^BSF(s2bQGD4saFcrlGo!I1l!dc+60zpjznu>s9ZP-|5dmkGTQ=AYKqktX81{>~Hqw)J}+tFq$o-2r?%`hS?MS5#T}v@y4>n0rH=ng5r$KfW&@^kz=Hk=Yew_V6sh9xhlI-k((7uJol`L<55EGC3~9)fXUkXMuqtG=Z%L0(=@hod|G<^Cz2S`B%X2ywn9R72%c?A-Xda;YUR{{GukALwBYk{5(C=YlNG<72)*eE#VAsA^Mx0sRw%<Udz@I;r$i#QoL#FrF8e$TG0NayT^)*J*BevcN2#2YmF}j>j$)m=^j>u2Z<Pt19*|TM8a^sm_Li@om8KS5bk>sZh0`kZ<Uj1wid*THxmi<EP%VYb~B8H{IdmH2AyAIHr*SD`QMBAyTUzMi)8uVA>kHaZ_rH3*r;m6QI#|$sxS<K@qIkh-==|^6)u_}4D-8VE)~iE59NZ&k*jyJQRS=2V@89fqHG96b-_z1oZ9ecn?TL_qSshzZLic4UoCG#SWU=KhNp9FJmvRteQUyZ@L*gtcyLXeNoqOyRKKuXe~Q-1B(OqN<6bWMvqagrU?U!OAG`BY?!ui!Z;4Vrym~7+s!yaNRgacolC7D@+m*&!-)g{D7$uv&n6@Fo_fe0zAlYibufgdJ2`8Y=$8l2L)<a0JzFqZ2vPR$C)Q<`l4a%|$mtL@Y8Ev^!LNR`2&(o`8!!|;3u{+8zdRp~qdMZBw#5}{PLXHzyT_v3GPSf3c*?55Q?mgP#Q`YM?A~g)`+y<Nj<qiNwbY-H)9zgkrQ%`Wn8^*~Nb_5!_=yM#o|Lp;rPclodj`QHQ&p2=2C}8!E?LD)bDo!j-NX2&f8z<CXT79y8DE~Bn)92VzU&QW428NhUEsms3ns6^p3cDAFt|4&(T)0DQBh8)4BeIY6Nx*Oe5_D4-7yOG1z7JaqaHu6&szpt9k=1CBFkX14EdMp39>X5K2T7wb*9;Ce7^FvMjqhn3BIrxq1bxX*R5iNkPmnmi6n8iYzhAWyx9680`h~Sn&9OV5#FjHKv!oh+=Hb^EOfADN-wHMR;hzZ4U8Z+rfGh@u3jfM?CpX{(%O~6Q4~@IZAc$C~C+;eZJkdWj%l`Ur;f?7|a`qAaX+n18X1c0^o=Mt3#HwY@`^$z58-@pr7(q5R#@3CwV0}RdUlCIMtH>G3bD-t<3MZVSO|kfb0%9~B8I4HUxVzKvA)P0<1P<<7JXOapZ>|lp=9fE$1~jr(-rn4`pj}4uoKFvouiB%?ovX{$R-IAghIWr@A6RvVMMShC+u^q`#nmYQ*r46gr8Hh)ADphw6s*@&f2F!BUjeV+jjA2a6v`OiutM-g-2rE+U&!C6JHQ(vlrg(0`mi8AlD>b2Z|ToL7B6~qf-j@(*2+mWYnGF0&HD2+FV&iP+MK{y%5zK}3itmOaP^Q0ULe7*aF#|1L1`<&uW^DcA_Ht;yFo(O2>$FESG1|^GjP9#QL%2g55LT<S+l*WMOEiIH|^a@;Z^Cox@iZiEwqM4IF2miN|;YZOTCp~vjQ*Wg|+kN8~=j<4$~KLq?ujNPBzjtM^>-{@~fC#P%{51dWr@?ac;5rBQj8o*V@B4ya$C-i?s+J&Oai<AU{N-a|dPlSBU$^G_Z{CXOtNzTE-2=IW5FJiST{mK2&J8K!RTp>!I4EJpVOgJvH$pE;K*8F{XmM&GwZc##>xW1`cD4yp7SEMwkUq@Q8!;`R(9CBXK)(zo7UK=ib?KS0;2gwQ<k+_8tXCzUkH}$;mor+0cW&jXK4pCgNTpaU;q%Z^i0)#Z?D*-=FyMg9Y3l#WyGSZ#(-NK~g9$GD$H|yd6&1A!Zv?#xYXXWw#}rYT9fom7Qx^Ybz%StALy;aF$I@l{pgpy+{?X^(f-tEP^Y$DTPY=7<SN&ixkcPs@Z8bTl#B7F+To<J!Uo>w7eT`*lj)iU$^NE2P`Y(9~J&kICp)+^`LFeEyuU$1mgYRBhO(y&yh!SMUT+|=pFN(8t)&b7jm#uJ;rP3s`-@Xmo7i&lN)RE^0e0YBI#VF*O%$n^P$)-HG<rkGDYtbkt*6z575&!WV~p#(6e(P0(^r6p9Z!->pJqU0Qp=Oywn6&)@NKjUi9l!Oa2g3eyxz7abLCMr^%O<+bn~Rp#B>XzSRWh4p9G%2;VNk9T>ce1V35>-!T&WJbq(>)3aS7UccdL(f&})&UOjqhDznG$m^qLxWsZ-W#y8M{bl?#UYups%%2kmr=E7h*)DJJp+?JZlxAK)mD)>F^B|YD<}ohgfLG7~Upl1d2fP*h2JieL!@O|;n5-A~=#Onn+eP~F*^Cuz@MT~HL(iUk2YOtK|GRzLPg{Q7zU1L>xI-RJYqe=#eagfiVsvA3;Wv#jo7sMmG~xvUp6pfliykX`V6)4y{f337_s~zvp4xr)g1G7JhB)4ZMHlNA>Zcig`bb&+rBF7btE_D56rt>g`~=<{Ih_Yf@F2!F!o0Ywnh16T4~dHMYwGHlAGz#~x`LXMM7W@C?BUu|#fZ~oGf!xHt~6IVh+_+FOK=$vL;hYyIP1e=3BFi@(>}x+;p+Di{5`-w5#je_eGVlKG9KO|@zi`djp#`?F@NtGv|DN9Q3@A5X?n?%R>ymWH}#}}9!&a)XV0mmhw~=jMES?}^H|;3{tdCKvSqLiJDcgcrM>r{lGuq{#lwZ2g)Pkw2XEli)DrvVUZDe>e;`-6hR&Yr)Twb*{|cVgO66`<CCKw{sgHwL!7ue%K<j$0Go$8QkR+9`?!fyo6gw*-oD;0il`^^S1i#ldT<!mn*0_c>TT9SClg~%+#oa=^jd0agi3SWV&=6=rqgO1+U+QzhNo0YmfeN)xV%nPmAB2OJ?uGrdUisfowhfBspW+Qa&)LgAu3r@4;~byLS$6xbPtPyAwbTv_icW2<wynQy(Xu(!BgTj4{~qs+n>c1>&FD{W426~}q2+oso*SDaKMkBQayDMXuh{=X$$@P<($do5H<E|q-`Af#wSo8Eb>L1HlG(4HeqR@(C-H!4z3^)Q;7QaN9f|B(FKaL9CO=`m>`K`6{8EB0VrF9D06w{8O6Wc|W%m9#0Adhf(pVmU9eZgOoig=*!Ut=uFVK=1+{Z!INpohY#Jj5``oEX+sJTv}|9f#=D8zbvM&i-;AG`-SjgLt0n@aC1WpcQSw0_=()zio52Q=RGE8d9;zVq6$qPQ3j$jgJUm12{y7+W@ed>O|4{wY)7u)5*OxN%p;3L*omr%d7BgUBFE7dZ;6wT4P1N4f8qigHcO+Y+<I<8`SshRjQCAM5BC8|Ug;sk*vaI*zcFFCw_ci3F;V&^DN!wo!~@7f-&y@^Sz)5-Vz%7tbxyV`5;8AG@Pue&sSe>P2_X&F=WIrR!7P|Eg41zK2rbaAGVBPK<%fR{GOua%&qu;hY?tj|*G*XnZy1S|+!S->+VP|6g%m0$)Xut>0DMw{HR%!X8MBNkE7pK!gzX$Pz)>!3fAsNI<s8CL#iExUk43@DvaohEYUi01*)#WDsYNQH=B0M8@HvU{IbSZX_g~|98Ibdvg;4qW|}P@19?su6w%r)Y8>er>ah!GB%n6aFlgpzw^^|BksDizsHbB*_8<n^<56$9ysiMv&8hIwi~qTdrMDc7R^5Wj=DZ_NDr&^T_dhjmHn__d%kGXMyGIPX^ygjIXcXBNFVHfeH+%DdkLjHo5(3r+*4T28gChEq*uA8SLhg(QT#>m@m(M7egFOUK6<-RT0*<F_0xQ<%MoO^qK-WMu9|S**s%l7%6CsIyG@ch(=OxIwobjIHbuv-d`~oEWhI!}5Y&Wd<>@})PCuOcy##Wrr^D1wrGwz<8;!!b+0R@4fWFc5xc7ldclOG?q5558gH<hXZ-cr`zbm$_46n}p9qnY4$fR|Gb0Al*dZY4QYMm1Q$na-ou=Zs(i?7o%Eumhao#f4q%o&pT*;~cS0+n#kcwHr9@PLfs^W5c`sG8_4<{KPKQQ5Es=io2q<>lw)sV0K+^JE4K2L|l08X{cPvLQM4WN2p!rd!v!PdKA6?J9bWHndC6c{-jPV}$57V#ptw7u`E{^zcwM&-7-EM3=EpJ=<@1sXpTi1xZ?G4bu0Q>Ud%Xw8%<8JW-+}pu8QwWnwCCoYG1-b+Sf$Zl93&Qd$=uakVF%qJuAX=n@iT;m(d37t6(&g2^iPT#q=Z16N!@qrTvSb6%g;s>~wVlrw+E@l0dX-_;8hEv0R8+PeCW*j@jix!=x3jfwND5>`uqU82C@J`j_v;K;3|IS-?wA#P;JjVh~Lr{o`74@zWqF7<WVIwLQOPDQTWL|YwJw%I9E??K?HY&Ei{3KMK)>)FNg#Bnr<T|f_W7tnP<eeM?SB~4VaM+mYGxO&;1b~gILGEcdh;_>d~9x9A0o0q^=qEhW~#HU_$cOBITi6#((>{z!>sEt@jFWpV=vb0W=azP%|e0MIeMj&@?zPwoiEi!$T;4DEkZ+2i}y?NQmvxfRkyfiS&Ib0*Y=B3BnF{R$Y7JQ%AM?S_G0ZcBLokHkq)jUc<-HPW3{~-NsvDSp}>x2(i1onAjoq2&Vt9Iwf_jzNMd4Z9C89ql<Rnl(({R7Uo@AKrqd8PNUt`Vvm-_mIR>)P>+c#4%Ph}RFb8G2RC_}(ghQhKAbK06Z{Dj2_Pd3DwJk!I$j6K~C|R&|2&uIdS0h1t4J@0KyFV|KDG2+R8wjpP3)r*Uj2SD<n1JYW2Tk{NjNs&)ll<v0~Tv2oSPmtS7FV$&Oa+qCH`PB_`gDl3qxYvgo=G?CNB-^l5*G~vyo9_a$E%<S_<6s##F2Qd2@Qd2M+Qk60WWNn>~nqD(#9k#T#%VNZ=$&&+he(6#@9}5qGitqfKUwofux%x%4x$Zebo+^`Ue+$^(z%V#)T3j9Xpepr+gZaJ0<lg<;y*qgL1OJ$zwmXY&XwtLe=XXE#eWcoZ-<B3_@68(3<ms+!7e2hPztbzGO_R*N{hF@taqyKxpNoEz#L4gKkoUcDh0LXgE%WGN^Yv@b0@YbHu!85-s<Rx!yU$JL-m2zhZN6S>meR0h^G?8~;hL-D&!5ZvnFqwcVZqK{%Pez+)#(>G(mCX5>h3AcZAfl5Np2W^PMPp;do}{y@L56n;XrtdenZ0_RcA`+!SIdT@PYgIDifi}IsuwVO^r6L)s^_5Wn6A=4p`d2sLC^rD@EmZk19)Zk1CVz_V7n1RUh9dJT-dQvilY+nEckH{hv4=`-UYq8-Cx0=?fN4-Whj&ot&KJqiXE<a86QeY_qf*+r4tfV`Focj9uAx*Zw()aVcF|-uCQWkKR4@DNyvTm=?9`_pH~h$xR(3omgH`JE^~4$y;@Edxg$;Wk+2*E7aXDN-6Chx}sO#jgd0Gl2&QetG8+;^N(o%pwGE1a{PjhSx!}RX4f{epRT5U#+2BU)&H%!?iqjV5$8<tC(eIYJj)7wyU^Xkt^^V=P@`S7MOV>MS9|kgnNnSk$yVpJ@CJ=J*}D8WOt!w29@TGH<eZ{+)QLA$)b6Za&rb8^Tb<{dwUPN&r(n6tkSSKov?3?a8#C*>_B&cY*1le0>$H<Y^BpqU@>a@ieKXqw>;o|WWZx!Nu||O%31}1=N$23EGd`e(T)R$ut@_w9hxx6f_Pra1uYV%KU!&^3_AT4g-T7-wgX^PXVpL2)WnbSm`1<NL$jH8<bEEurv7@r%|NhpDPgmsjy7A^ZO`p0af8Jel>pNH#adznWICXYPa2;a@r2F}h9+eRf&9QFit7`{s!v?n1$#;pVC|k{5mXnjChUVl%B}CPzGB@&p2hEqTOa)=v`L5`-8)K~>tvVr`Vnb}YhHTQSRhDCRw#zd+JIGZ%pReKqjGdGD&KoXolq7hYnPF8hyOHni0V?^MN)|fi-|pqQSHAc4c4LeDSI0Xm$fLik=JKnHhiuR-g#NbJLqYf@Nc*SMIm!3tJ5#wb%REuHG2i>D+qrbe0HJ)23jbgkh;`^-X|l!lUsj;wYacs!Ypua$%k-(gI_KJk6sjlP|HVFw@nWpImUESHO1hdnIQPw^7^5ufoY^|c9i#Zaa5fD+@m6t@X}czF^G3*%IXGG5?%5BVMB1$EnU<bXJdbj8*C*oHK%;%GNt-axp#AdfAvLakhxCLFcU7)t4;eY2bt9O;QK!zTy<JE2xUKfTYW{q2=UZJzjk_;-$dgK`_Weez9N490m4wI(r<~+RUQTE*`NbK|MduXLq4#Uqd6?ws?Y0O>2Q~5BRMZcq!R;HG%%5|p){Sv>8l={2*``Ho-J|p7tMHpzcaDEV?_aij;-s6}wCYtit<SDzt%oHwuYcq6$DRD1*)`*4+`V?A)QG2XI#n;uoBcS^oj3c)n>TaUOB$IG`c{AP|6Hofh+j(;V!g}mVLt6&;z?u`*pJm~x<8QZ*@zw5t=qH_jXWE%b`NgS?U2)f7Gb;0l+$LN(M~UXGs|e-q(Xjwx&k|=*JbR$&F-O|b5nN(ZoOuVY8v3yed@5QBu=<B0k>h-nznm~2h8ExP0Aa;<(GM0zgPNYLKd4F)c5=hEw$)-au=94l=P}~bx$U={cLs9`#sd{);WD{Y&*zVtjxau*!kHHedqOQJuXq5%zX5d*9T;7{rKVZyPi8*r)~6Z6~6H2FV~!XcSM&(eVy&pkiv&M)T$|8ti;vIGl%BYl8|_6wI7?FKDu^7>hat^KD4BH@5b>RqEx+B(>L_&zF|s()FBUceCds)j}2KgB`tA4%6r1ujM76<8)IdD;J0%&qprd`18uCV8P_a(s$Fp1SdE+cVAIl-<Af2B*{{#EhJ~yh4;U<86!}ncD)DCA+?7<9{%nvw-?J#ug>#*y;n&K1Rt5A;9z6qX`!U~%ApK<>O?o}y&+(m0e=iW8@s1194|*q#lTMAV5^pW5z_aaENR6)yNN9UP;`vD8!T8R7?kUeAcm2yOa+?(vUeF|WM|THgzjB4?UreLiTV-El!Pcvk?BywjJ?a8C#k}9)visS%-_Og@j*uK3^-8YX8^c<5NXbz{&7~)Crja$pT53-gt>$tyrPPddNR5e0X<mN^R+AnW5mIZ8j_)*Rh!u|orR8g*3-e2JXf5?)ozkottUIx8$|c4iJtXC!;hFN-06lC@ke(Du_rDgT7nIV?10gwWR;KQ343^l_p>)mxlz7${Lrd)bz#DMsZk<yy`<vpd((jba4QQvN=ta&dh+*<1#vvi^#<gA;<d_$vf9$QayD3`|q!)yyAbd_R1qEITP?G9(mSit;XGlC3S*sPT;H-A7B*uFdZ2V%FW|SK9lkY@PZS!kao3S?P&}w<!4A@9NMs3?M_H)K+*d6fZTvw}9`#GIfe1OjgZ%M2B3|1xh40q^dA<puar%%73T8tj329CW$rM~GrF>yE&aNKMtuCRf5N6~BG$!Dd`n)SW>9bo>;(>Li4Lg?dy^n-eD2t6xEKO6`T&6+Icv%Xj3KB$O4YTO6R3+zCf8+`xb>Yr-@NI}ca3{y1<)ue|XRFxb@ML5qsv)F8?-xOPc#r2BA)r-zx@RVm?WZIIvw7D%Nc`|KDUfRMKS0rRYc~_{zbwqDCwUHYkWWvU;HZs3a1G8t~%*C&(-Z`r9i|B}|zPB%JvHBJqxpN@T-IS-9gC^ei{+Lk_eG~N4O6lW*^n>o%xgI?$NIx71U!3FBkS1OYdAGz4T7Ygtn{9G5a)=3N??B=q`}eQ^!8HSYVfCIpdvF$f)y-L(&53fXanTBRo$oQVa(P;@275GEGV3v4QmahKxRWk^(=8wCYm`r?YH#E<Y<S)K5d)-%s@L*uy|h^$dh;muaQC>Bb?3l99MUFuaU_M7hkW}UJ)3cBBiwr{QKHcph~3Slr{y9EFl*G1cQj-6z`kl=lbJ2mU4!nNyAp4zc0wXwmOh!UesHc6mtVB?&VlA7XQ8?`nCB(IcniEdqZKy85U<$3=Ki)?Krw2Dvlb==pI6zRnWt6Ek3|ifA0_n+&5~>Dz5O>h0>b`Wb4mz(t=e88eUnS~_+$m?hXZu94`F=!ZN0a@(3{UVZ+^%VA_HeRq*ll2J{7D<75@8&uf92V=EBLFnnt&8AKfgn@Efz<MHTM+a<S;lH-##rds8zfeb}({qBTvsGsg3wF+$>7Sf*UWu6E0SUF}+)UG11ZjNLs~O6c(kyPrfEsm=MS4~of|pYJ@1lEN?Cn2Od+S)x(5nKN19moslRdwz}nf3N2^p=+1t`K^#JKGgS9p5G1$bDc^sE_(h5BMn;NU5tB-$;SPNbsSC`zZ+*;$6>xKg)Yv>1SJR8PDU>7+yfkkGw!CsHy-rS4Bg4N7uUN%n`%tM|3q?`4zAN6|26}R1#by)uaSkBlhFt{iPU=lV~vU6G={vV<B4V=adq{mO+5}b8U2kr5Wl419)z8aC#QmzgZuY_&nW(r5TW-65KjXKH~lw*UkY<Jj_D1=5{D=6K}x0@_mPw2+YK=h*U|W&i+?%LJcvVVxws17IOZ&ePv36z#I+A{p2L_*Irl8XAsLj4QY9`fBxPme4Wwq2F#~QK^P9!ei$jXt5|+CXZzrQ4{nPOV;x2n1)4)~U_hgoMQ>J1fuJQ)Q;(i}+==nRJk{ZjO^AXCjq9694;QOg6y4W(eEkEccYj78hJ<$zr$@N)TrEP~%jqGw5D5Fz=GKK+^F~X32O4&%GLQTvCo(xb($#mcu#w)<D8E*i;2~AD~>w9kl?>0^Ve{P%s{@N%6E>dD(&s6xrR25YPI0AbClxnQ72B?~==D?{6RuolNH4->WWy5q#j>7t?nx>`!->WcVu4ZFKN2!MtX6Ilveg(p;Qmf#9MnRt!({rmqSqsg36I#{lfS*@?1bvfw9sXTv7w})yZs0v?59oVgnL=TuXdfu=s{`;K#Lf^?eWE@QgO%txP4y{kJ}aEO_#N=~u$rx4m;4vt0!ZIVU4n)MtQ(_8SJ*j=?_FEipQN>4`{55mkFIqkoW!klRb2~|DCqtxNEI=Lsbh64{P7y)0137UD9v;VaC43QL;6<Cbt!$j?giXe_Xp0@gMo)?ycazR8o>(k=U9ZlTaSl-lD-%CK8;e+_v=}}v-LvYCD5l*`akp<;6Lc~z<<)4fOl!UDZNks1NdW&c1wSvKZidbwk#CnM$Gx@OZpQ0B_`5r)-&V8<eC`|!-fea-j|tb-U8go>?}1+cKpcLQpT>L3vSE>%@p|&J5A)>uLEu@?-lQD5iI*Jh86#%u-LyG>ntnq&eq{Ay$Tyzn{oQ=7MwJ@4X4WPlD8%A2k+%Dd7<P`R?U#}96d&lMam11BAl`S&ZBYOz`}C8SCH>3mvR0WC)w50(csk>yz-D+?(l*XlW1U7DWhx8Oe13AsOh=*awKQoP9J_t=7gN7xdzl{r%o{HO`0%if|2MwEqWRZfoFUiP1;xo4ntp4$*65^v(Hq@uh}qWRm{2T+g?BMh841f39gcoFRC-+iNWFOzX|YFo>v2K)rd>;)IuA5qr$o5Yapw938;&yIfYZ=Tc{T3oguiE?7>Ujqf9sp&If11`QgIg!r`jGT?f~!<giMCyBV%ITx!X;swG?+Tr0TNaBbk)!lfhpEpQ#-I>B{@>jIYncPm_1xNdN_!(MV-><>AGbKFiDez-8WaJWivmEo$uT?ZEdR~0T2t{Pl*xEgRZ;cCIvhN}Y?1y>iY9$YkBOvx$L0#}XG=#J~zCI2a{OUaigofo(>ttqTnhKu|i_?3Ja;?FCQHJn4<zcXbU)snoRZ$}9AWJR3t?|At}x#UQ>|KElD(U>I*eTUNXMd9UD!rQB&t}_~_W@s-PqP=Vjt&?=Lmp7xm>}Ir9x2xN+BXxqBWVB;jn9i23qk2ibWZcTuuB-YCEm=3VWP{m~4Pi?*oGsZ1wqzsqBE87Sg4OzD_7c^Y8Wob7Fs4Q`HJYjMv-S3~c1auF7H2z4%1oxrWXepY$zqx;rpaQOEXE}DHi|K6#-xp9#?#=a&|6rH$wExcv7blc(BNK{uku=X;j6rs{j+OmwPz!*(ms}J8JQ*@zeXANDU4qwb-N+wp_S9gx{0(tphRO|b4!Gh9@JzHYNH43h-cOqFBz5j)kU$-tIIwwj{QwMdzu9HF^TA1jvF_z4`>Xl1^taww(@Cg<vXwizXd5=YV=_X-jC@Vz;q5`3qG9f^+>kV<Iqw^7~{=aXs>6Xy^cj2Y`L~oW90pz6-VogcFOl}X`AiMg8f^KM^W)2euJy|J6yeMaILS=#a)9-_FTgde}ztVL;hd6kUXVdi__Q*^S|xzbyPLwi}=u#Z)&9p*~=)jMIt$6LaNg*2v$YbS0WkMkVRBG6JLpb%Q{;6%|yL}uSV6aZ5+UNazn69tB<>#AY<M@88eMCW-G{;BXRD;9Ahcu-?st1DL?js{P+dVZW1|hI^@Kr#!|K`E6}doZmd!L(dRu6330r!85UKh7~3f)?xdXf7Uaa)#ye~U{=!xukFCHbYy}Rn6*$aR;0V95W0aEe`Hg+UZ|pq3u?xn<@Mm057Xm*1yBOkk1ZxYfQh=r-y=&9Up!Q{y7~%w-7^HM92dUn*ZIIHDcySr%8RG8`H;BIBdOX^z@p`hJfxNnRAJI>Sgk7Om>leaj0kVia&@aNhs<-K#{C5CuH{3q)c_H$=>k+to4^9xDa{rmOfd1CKRs@yWGQ^K?g+Z#pJL7*3m{C`NDsa`Wcvm3SY=D_K^cP`}UDf%poy3!fhoFWx3|}t(%8)nJ>%4oGl()iDiRIbXu|lql{BZOYDwcQsE=91qz^5*d=LPaiWSAer<eU1@KNk3hu<vC&5dM`=!eb<4_|3$Lf?Yo0=LA=>$VbLSry1kvunE9lhJQ-`B;q@T64nzuqZ!xf@CS&6!+uEv>aWoElk>$e=`nxtV;rcPz=|yVm97`;<5v&Mkb(yab}39@QFvq0r<Jw<)t5^PP$Nc0Kp1J8l!qH&+-X8uZh^Kydd=$WHEW^QOo!wnqwFY-HS2M#c>~9q4LH`k5o68ScycbF8RUaCm|1uZqtA92eZFRNH~x$<Xb+A-`(q5c3o(9f{M)z_((f6xH!=nt%rWQ$_QzA$AJ0VF5^LPAZbS>SfFsc*lx0>zis^u}%)6t7d4XflH`%uAW83mR$DsQ;20g&h=SP%64pIuqqx^B0J^c~(^hep#|BG$W=WL6<XIpfEZP8C`i+*NX^b5z41sq2fas+vaqsAf`H7br5l_j!*^63^jT}7Z3=&0)H&bqUTmhqyBk@2FsLB@-!fk+ankw_A%sf-s@ii{N1%`#F{sWMVj9b}{k)oQeXs-v`ls;{(x>JDiG)gWmD)nJh`)JPdAViq1_L^WPy4mDF`4)w5%4%H(vI#g?AT&Vsi<3hDv#)T-0z2@V9MdtDVScA%g`AivD2iQQ^QVur39Sp(_^Bv&5=6=G#Q1ERo3+5s3dfbCEK{y%WKL@xVU{wl$c@fUBEdGnE0BTz?mqA-V0&#gr4EmbFrH0(;2<U3{_n;^7AZxglZH+Gn`#hLz&9G)$j|Be<$iFA8#nuX3S6eRtUbJ3?f19-vcsIiw@Qt+cd?N*{6CrQ}E<XsT1pAVFN!GWeH~`j<aD_etejBceuevYF7t4DM;8LpQ`_g>90qu!<`#Sq>10ERynZCimbA4mr1SY~wg_{XC&$qz0)VGSTHU#7yt`B*y8;N%Tw!?iG0(;>8M&Cc}hIT{WF~I@weGd1f?`z+A-_P(Bfu`*+JHoDM$JzDpFOK1o3C-=jfbKzP4VP|b0Qa>Al!Kvkxgn5c-_5J=m`*G(E9iR&?s2%~ghg=A*z4>K_9mRgwb$NZzXRB7?*|;TPZAE<$AQn-=j;piMSpDp+wohtR^q=%xEOz;2MO*KW11Lg-OU*Pd71BWTYAAdg8qHP-|_BuUOyncM@iTi%wYe4AwMC#guPjjgw%zk*N`x<Tqk$GW&iL6{r?s^Y`_T5&%<67Kk0{D%)2YeA&ivM;hor1NyyWF>77oK{$DN*dm16XVq9O5a-R6C*FOulH%Te-zYP2{&JPm2M*1$;$440d{q%QW|2CC=^ji9y^ke#*EiwM=KTa&Y^bd9s!<=OAcaBdzkC2D`b7Za$d#{1n2i_tSQ!y{5U&f;jWBi4s;YdhT>_0%xZwQ5PIrbKzhpl6nC4!lfaPsWLoN96_b~*5=V!3M+NUrry5-$el@<x7^kjB>%qw&3jH_l6p#`g?=9%tIXFC1`J;=0M@!xHOA4#kpd!(lzCEF8?rOpjtt4dJGhM_EEF<y^#^{=~8^V%Zk4Y>T99)g_i^k&W3xJtpiPQg)IeWqXNvFJd_qv4o4Hgz+q9KGi(tdLDEAsH9)bW6A6wKI>wJNo5^q$2!oCZ^6fMD`5E-FjXZi{}O+`<i%IW9K9wptFVhC^o>GcTm@nGiyyk_5@rd*OI*iXOv+y2tUqAMe84i<&+-ZL%17>oF>QHF!%_N=Fbzi;%TaPW%6GAycejHQl%B#4iS!h91~b;$=oTD5xwG~+VGlwJKm*E9H&TX5qzskB(N$xPt~zsc)rB+o8C+qw4KmbHtevcY+?35(``MJ39^<V26C8ET=csEVC8o`knBJwt^gbn~4>=n9h_cdI%1YmH*8aTA+GDx{qcIrK#b`_=h{S|b8Xz&LMj|n(B$1d@vPevr&4GNRQbaydH;a6vT8VrFdux!7R1cAlR8NtQuxJPQNc9!@Nc9u>2(pPtK$$X2u7*+Gxrg%3bjmyTQQnzLdFLU@I}cOdnMZl&Dat#GDeo+$yz>I(oj+3E*+_Y36Xl&Ply|mK-q}TYXFuhgPblyFlk(0v$~!-ZyrV6VcXXt#ZYBRtXh__e&>XHiAl=H~wXc;GgaO1uLnv2*yRBR+*N(EL!_BgzT(BPhRd@()k@XB=Iq^DcM-Vnxn}Yr=aPN3<$b-Gs{-FOL-0}ZGI7c|?T?Nj-T`U6^+^esWfaUls*XN7$B?4*_C;DQ%Yl3(Eb!h5KCA2LA9SL14g#IDW6K?qLgh6oQ3E6P70h4_*c%AKg#JAdmCw+@~T@j>Q8D7ANx;p`{!fm5ZV7G7I6=1jL4)~4`^59PRegvF?!yXv=1qyA$1Fyc}Ji01De|5On|4(QDNFgM7SAjIUz1=$qo#Aft{9_22_F#LY=bvcL4Z>9KIx~cJb(m)_AS^8ds|aha02@PKy)Av&_r)Tae2*0~$YTzrGS0o7E0#XJ!0`(vr9kfLjW{Pusa>S+B7K*Gl|jXID^=pinrR8c_}Pc#yO?1d;i)SNMOS8ATghhw<J#&{c(;h$e&OA(dG{CI<vG=2k4|J5ax<AKu866R8S(`EEBWkNQdW8t2}#W+b((iiJJRQ#_9&9V|6=T)l5(DyT32cVW9K>Q>f7Qc1T&;2Pww>A(M(UGaCT3KfFE~Fzm$d<#xnVi@qR}>-!Vp>9jtAZ+eHcET9u?tJmuN^E0B=73i;Ctny$<AbmU!!JT1BFS>tjTZ@BkH<n9HQLkXWMA)O`c>RBqyyH(veSBB}tyGNPkPkHwYDZ@#bOP*6mr`9tlQV!9~d$g3QtL+EB<dIr<uKt=jLQG99wUBWw<Z5MLjpIv^H&iay2rR5&`?QT!Ys(Nz#gULSG_)HcFn3cAp(BvX2Sv{E%>tG+8+o=9CCB#MT^i}?gK_PoHdh^*mst(gyh`nf2s-7hfRP)t8e)ih1-U75lY7;<is7y(i&O+0Hi|3IVxx0@@CnT)F!P1EoTicrZ}s^ptPU^3s`FZ`3~&1lYs~epuy(!f3hUP3M_%PQVTBwk_H@RqQonxkDsFbE-+0KoJ`T6&8p1CR`c(;M?F>J$;h2Jp|01OcN_|L(y)jRg2{#ftC2OH|GS!%g8Mk@H0=lKfDp1!$KHO+*hOWYPNRE4qzrotwKaFF6&ry%Q7OfMUJP)2Cg_o4bNDS&$tLR@t|DTA*3PmJugy;LmS%>m2`w*{Xm`3zpBF-nJ8~uxk8D6C463X|W%mAiLZ%~@YU1Hd0LwZD}Hz?DC@}I$aVzQpx20X?Pjxkr%B&b-AAUdc+prH5V>LG~EL8y*_+=a#(%F{q8x^CW8t~04YacyCjmU9b&ew2&6>5>w=J4?jHCyArD5-2t}V=$gbgnm&f)?YeOx2V4{$QX_>f|Tnk#Qpd_XR-V~B;HOuj(8yPdWMv8>>e&9o94Zxjl4U})2|qBY$&5&QC)UuBj)f<gKv#9GP-oi6x?5Mk4}Sud-drF+`DH6aQ{BNfHN5;vwx2`u@48$3{9;I*C%a=IePS@$wp1$go)$EjzZqt*3R@aG7Q<DAN=Q1l&hy<Y%{iDY_dYFfaXqbJ>I0{Mzk&wXajTc^|^W=G8SviJSmS-6EVk-Zn!DJ7$w7P_pr_=?Ot`%j`?UaR<rGqR^mOcm2le|w|zi;RDJ1;Ab)A~luGv~?y9_2{emH6mc6|Z&APV;wRUN+#=eHyx)n8bH(EH<NVIQKUz_L@-A;EyyX4l}Xr^ponYQs&)buT=<z6b03rS}(Qi^=JsWsd)JSrjIZW*i=8z@YZ6-c%5q?bz3jj8*aQW!{GAcw7g=ks-cQ|{cHm9GCcM^2<4i<3SEdTAP3bka-4(8nH2<D5avj*kVU9^ZHtxMdqU$U~g8aSFO!QZFus@L$Ecm4dHsI(ytm#1(`7864G9!ci>&PExRd$8-fkEJBFUYB8wMYAJAIwH&xGB*d%av6(!!kjJ)iJYFM@Ka<B+@_3y*B&YM;b_}5dIY{HxhtjC&wi+-Ri`5F`$L6&k_WWR%FSXv9Q|pcGhBp5naKj%r',
}

_FONT_FILE, _FONT_DO = {}, {}

def bung_font_nhung():
    import base64, zlib
    os.makedirs(FONTS_DIR, exist_ok=True)
    for ten, z in _FONT_NHUNG.items():
        p = os.path.join(FONTS_DIR, ten + '.ttf')
        try:
            d = zlib.decompress(base64.b85decode(z))
            if not os.path.exists(p) or os.path.getsize(p) != len(d):
                with open(p, 'wb') as f: f.write(d)
        except Exception as e:
            print(f"⚠️ Không bung được font {ten}: {str(e)[:100]}")

def _cao_font(p):
    """(usWinAscent + usWinDescent) / em: libass lấy đúng số này làm chiều cao chữ, nên phải dùng nó mới đo ra bề rộng thật."""
    import struct
    d = open(p, 'rb').read(); o = struct.unpack('>I', d[12:16])[0] if d[:4] == b'ttcf' else 0; tb = {}
    for i in range(struct.unpack('>H', d[o + 4:o + 6])[0]):
        q = o + 12 + i * 16; tb[d[q:q + 4]] = struct.unpack('>I', d[q + 8:q + 12])[0]
    em = struct.unpack('>H', d[tb[b'head'] + 18:tb[b'head'] + 20])[0]; a, b_ = struct.unpack('>HH', d[tb[b'OS/2'] + 74:tb[b'OS/2'] + 78])
    return (a + b_) / float(em)

def _do_rong_that(text, size, font):
    """Đo bề rộng chữ bằng chính file font (chỉ với font trong thư mục Fonts). None = không đo được -> dùng cách ước lượng."""
    p = _FONT_FILE.get(font)
    if not p: return None
    try:
        if font not in _FONT_DO:
            from PIL import ImageFont
            f = ImageFont.truetype(p, 100); _FONT_DO[font] = (f, _cao_font(p) * 100 or float(sum(f.getmetrics())))
        f, cao = _FONT_DO[font]
        return f.getlength(text) / cao * size       # libass: cỡ chữ = chiều cao ascent + descent
    except Exception:
        _FONT_FILE.pop(font, None); return None

# ---------- mốc thời gian từng chữ ----------
def _bo_dau(t):
    import unicodedata
    t = unicodedata.normalize('NFKD', t.lower().replace('đ', 'd'))
    return re.sub(r'[\W_]+', '', ''.join(c for c in t if not unicodedata.combining(c)))

def _chuan_tu(t):
    import unicodedata
    return re.sub(r'[\W_]+', '', unicodedata.normalize('NFC', t.lower()))

def _be_tu_cjk(words):
    """Tiếng Nhật / Trung không có dấu cách: tách thành từng ký tự và chia giờ cho từng ký tự."""
    out = []
    for s, e, t in words:
        if len(t) > 1 and any(_la_cjk(c) for c in t):
            nh = []
            for c in t:
                if nh and not (_la_cjk(c) or _la_cjk(nh[-1][-1])): nh[-1] += c
                elif nh and not c.isalnum(): nh[-1] += c
                else: nh.append(c)
            d = (e - s) / len(nh)
            out += [[s + d * k, s + d * (k + 1), x] for k, x in enumerate(nh)]
        else: out.append([s, e, t])
    return out

def _dai_hien(words):
    return sum(sum(2 if _la_cjk(c) else 1 for c in w[2]) + (0 if _la_cjk(w[2][-1:] or ' ') else 1) for w in words)

def _ngat_cau_hat(words, toi_da=44):
    """Cắt 1 đoạn AI nghe được thành các câu hát: ngắt ở chỗ ca sĩ nghỉ, ở dấu câu; câu còn quá dài thì cắt ở chỗ nghỉ dài nhất gần giữa câu."""
    nhom, cur = [], []
    for w in words:
        if cur:
            nghi, cuoi = w[0] - cur[-1][1], cur[-1][2][-1:]
            if nghi > .65 or (len(cur) >= 2 and cuoi in '.?!;…。？！') or (_dai_hien(cur) >= 20 and cuoi in ',，、' and nghi > .05): nhom.append(cur); cur = []
        cur.append(w)
    if cur: nhom.append(cur)
    def cat(g):
        L = _dai_hien(g)
        if L <= toi_da or len(g) < 4: return [g]
        tot, vt, d = -1e9, len(g) // 2, 0
        for k in range(1, len(g)):
            d += _dai_hien([g[k - 1]]); lech = abs(d / float(L) - .5)
            if lech > .3 and L < toi_da * 2: continue
            diem = min(1.0, g[k][0] - g[k - 1][1]) * 2 + (.5 if g[k - 1][2][-1:] in ',，、' else 0) + (.25 if g[k][2][:1].isupper() else 0) - lech * 1.2
            if diem > tot: tot, vt = diem, k
        return cat(g[:vt]) + cat(g[vt:])
    return [x for g in nhom for x in cat(g)]

def _don_chu_cau(words):
    """Bỏ dấu chấm / phẩy thừa ở cuối câu, viết hoa chữ đầu câu cho gọn mắt."""
    w = words[-1]; t = w[2].rstrip('.,;、。，')
    if t and not w[2].endswith('...'): w[2] = t
    t = words[0][2]
    if t[:1].islower(): words[0][2] = t[:1].upper() + t[1:]
    for w in words:
        if re.match(r"i(['’](m|ll|ve|d)\b|$)", w[2]): w[2] = 'I' + w[2][1:]
    return words

def _sua_chu_dau_cuoi(lines, sp=None):
    """AI hay kéo chữ ĐẦU câu sang cả đoạn nhạc dạo và chữ CUỐI sang đoạn nghỉ. Chỉ sửa 2 chữ đó, các chữ giữa giữ nguyên mốc nghe được.
    sp = các đoạn có giọng hát [(đầu, cuối)] dò bằng VAD, hoặc None."""
    n = 0
    for L in lines:
        a, b_ = L[0][0], L[0][1]
        if sp:
            trong = [(x, y) for x, y in sp if y > a and x < b_]
            if trong and trong[0][0] > a + .08: L[0][0] = min(trong[0][0], b_ - .08); n += 1
        if L[0][1] - L[0][0] > 1.5: L[0][0] = L[0][1] - .8; n += 1
        a, b_ = L[-1][0], L[-1][1]
        if sp:
            trong = [(x, y) for x, y in sp if y > a and x < b_]
            if trong and trong[-1][1] + .15 < b_: L[-1][1] = max(a + .15, trong[-1][1] + .15); n += 1
        if L[-1][1] - L[-1][0] > 5: L[-1][1] = L[-1][0] + 5
    return n

# ---------- ghép LỜI CHUẨN (bạn dán) vào mốc giờ AI nghe được ----------
def tim_loi_chuan(song_path):
    p = os.path.splitext(song_path)[0] + '.txt'
    return p if os.path.exists(p) else ''

_RE_NHAN_DOAN = re.compile(r'^\W*(verse|chorus|bridge|intro|outro|hook|pre[- ]?chorus|post[- ]?chorus|refrain|instrumental|interlude|solo|điệp khúc|đk|phiên khúc|tiền điệp khúc|đoạn|lời|ver|rap)\s*[\divx]*\W*$', re.I)

def doc_loi_chuan(text):
    """Lời dán từ Suno / web -> list các câu. Bỏ [Verse], (Chorus), 'Điệp khúc:', mốc giờ LRC, dòng trống."""
    out = []
    for d in (text or '').replace('\r', '\n').split('\n'):
        d = re.sub(r'\[[^\]]*\]|<\d+:\d+[^>]*>|\{[^}]*\}|\*\*', ' ', d).strip()
        if not d or _RE_NHAN_DOAN.match(d) or not re.search(r'\w', d): continue
        t = [x for x in d.split() if re.search(r'\w', x)]
        if t: out.append([x[2] for x in _be_tu_cjk([[0, 1, x] for x in t])])
    return out

def _giong_tu(a, b_, nho={}):
    k = (a, b_)
    if k in nho: return nho[k]
    if a == b_: v = 2.0
    else:
        x, y = _bo_dau(a), _bo_dau(b_)
        if x and x == y: v = 1.5
        elif min(len(x), len(y)) >= 3 and abs(len(x) - len(y)) <= 3:
            import difflib
            q = difflib.SequenceMatcher(None, x, y).ratio(); v = 1.0 if q >= .75 else (.4 if q >= .6 else -1.0)
        else: v = -1.0
    if len(nho) > 300000: nho.clear()
    nho[k] = v
    return v

def _so_khop(A_, B_, cuc_bo=False):
    """So 2 dãy chữ (cuc_bo: B chỉ là 1 khúc của A, vd điệp khúc hát lại), trả về {vị trí trong A: vị trí trong B} cho các chữ khớp (giữ đúng thứ tự)."""
    n, m = len(A_), len(B_)
    if not n or not m: return {}
    GA, GB = -.5, -.25
    truoc, htr, tot = [0.0] * (m + 1), bytearray([3]) * (m + 1), (-1e9, n, m); vet = []
    for i in range(1, n + 1):
        cur, hg = [0.0 if cuc_bo else GA * i * .5] + [0.0] * m, bytearray([3]) * (m + 1); a = A_[i - 1]
        for j in range(1, m + 1):
            d = _giong_tu(a, B_[j - 1]); s = truoc[j - 1] + d + (.3 if d > 0 and htr[j - 1] == 0 else 0); u = truoc[j] + GA; l = cur[j - 1] + GB
            if s >= u and s >= l: cur[j] = s; hg[j] = 0
            elif u >= l: cur[j] = u; hg[j] = 1
            else: cur[j] = l; hg[j] = 2
        vet.append(hg); truoc, htr = cur, hg
        if cuc_bo or i == n:
            j = max(range(m + 1), key=lambda q: cur[q])
            if cur[j] > tot[0] or not cuc_bo: tot = (cur[j], i, j)
    i, j, kq = tot[1], tot[2], {}
    while i > 0 and j > 0:
        h = vet[i - 1][j]
        if h == 0:
            if _giong_tu(A_[i - 1], B_[j - 1]) > 0: kq[i - 1] = j - 1
            i -= 1; j -= 1
        elif h == 1: i -= 1
        else: j -= 1
    return kq

def _rai_gio(tu, moc, truoc, sau):
    """tu = các chữ của 1 câu, moc = {vị trí: (đầu, cuối)} đã biết. Chữ chưa biết giờ thì rải vào khoảng trống giữa các chữ đã biết."""
    n = len(tu); ks = sorted(moc); out = [None] * n
    for k in ks: out[k] = [moc[k][0], moc[k][1], tu[k]]
    toc = sorted((moc[k][1] - moc[k][0]) for k in ks)[len(ks) // 2]; toc = min(.6, max(.16, toc))
    if ks[0] > 0:
        e = moc[ks[0]][0]; s = max(truoc, e - toc * ks[0])
        if e - s < .05 * ks[0]: s = max(0.0, e - .05 * ks[0])
        for k, w in enumerate(_chia_deu(tu[:ks[0]], s, e)): out[k] = w
    for a, b_ in zip(ks[:-1], ks[1:]):
        if b_ - a > 1:
            s, e = moc[a][1], moc[b_][0]; can = b_ - a - 1
            if e - s < .08 * can: s = out[a][1] = max(moc[a][0] + .06, e - .16 * can)
            for k, w in enumerate(_chia_deu(tu[a + 1:b_], s, max(e, s + .05 * can))): out[a + 1 + k] = w
    if ks[-1] < n - 1:
        s = moc[ks[-1]][1]; can = n - 1 - ks[-1]; e = min(max(s + .1 * can, sau), s + toc * can * 1.15)
        for k, w in enumerate(_chia_deu(tu[ks[-1] + 1:], s, e)): out[ks[-1] + 1 + k] = w
    t = 0.0
    for w in out: w[0] = max(w[0], t); w[1] = max(w[1], w[0] + .04); t = w[0]
    return out

def _chia_deu(tu, s, e):
    ts = [len(t) + 1.5 for t in tu]; tong, cur, out = sum(ts), s, []
    for t, w in zip(tu, ts): out.append([cur, cur + (e - s) * w / tong, t]); cur = out[-1][1]
    return out

def _rai_theo_giong(tu, g):
    """Rải các chữ lần lượt lên những quãng có giọng hát g = [(đầu, cuối)], nhảy qua chỗ nghỉ. Hát chậm nhất 0,9 giây / chữ."""
    tong = sum(e - s for s, e in g); can = min(tong, .9 * len(tu)); q = _chia_deu(tu, 0, can)
    def that(x):
        for s, e in g:
            if x <= e - s + 1e-6: return s + x
            x -= e - s
        return g[-1][1]
    out = []
    for a, b_, t in q:
        s = that(a + 1e-4); out.append([s, max(s + .05, min(that(b_), s + (b_ - a) + .01)), t])
    return out

def ghep_loi_chuan(chuan, ai_lines, _sau=0, giong=None):
    """Giữ CHỮ + cách xuống dòng của lời chuẩn, lấy GIỜ từ các chữ AI nghe được. Điệp khúc hát lại mà lời chỉ ghi 1 lần vẫn được ghép.
    Trả về (các câu, tỉ lệ khớp 0..1, số câu phải bỏ vì không nghe thấy trong bài)."""
    ai = [w for L in ai_lines for w in _be_tu_cjk(L)]
    ai = [w for w in ai if _chuan_tu(w[2])]
    phang = [(i, t) for i, L in enumerate(chuan) for t in L]
    if not ai or not phang: return [], 0.0, len(chuan)
    khop = _so_khop([_chuan_tu(t) or t for _, t in phang], [_chuan_tu(w[2]) for w in ai], bool(_sau))
    dat, dung, p = {}, set(), 0
    for i, L in enumerate(chuan):
        mk = {k: khop[p + k] for k in range(len(L)) if p + k in khop}; p += len(L)
        if mk:          # bỏ các chữ khớp nhầm ở xa cụm chính của câu
            cum = []
            for k in sorted(mk):
                if cum and ai[mk[k]][0] - ai[mk[cum[-1][-1]]][1] < 4: cum[-1].append(k)
                else: cum.append([k])
            tot = max(cum, key=len); mk = {k: mk[k] for k in tot}
            ks = sorted(mk)      # "Người (ơi người) ở": AI sót chữ giữa mà chữ lặp lại -> bám vào chữ đầu nếu ngay sau nó có quãng trống
            if ks[0] > 0 and len(ks) > 1 and ai[mk[ks[1]]][0] - ai[mk[ks[0]]][1] > .5:
                for z in range(ks[0]):
                    if _chuan_tu(L[z]) == _chuan_tu(L[ks[0]]): mk[z] = mk.pop(ks[0]); break
        if len(mk) >= max(1, (.5 if _sau else .3) * len(L)): dat[i] = mk; dung.update(mk.values())
    ti_le = sum(len(m) for m in dat.values()) / float(len(phang))
    out, bo = [], 0
    ds = sorted(dat)
    for q, i in enumerate(ds):
        mk = dat[i]; tr_ = out[-1][-1][1] if out else 0.0; sa = ai[min(dat[ds[q + 1]].values())][0] if q + 1 < len(ds) else 1e9
        out.append(_rai_gio(chuan[i], {k: (ai[v][0], ai[v][1]) for k, v in mk.items()}, tr_, sa))
    if not _sau:         # câu có trong lời chuẩn mà AI nghe sót: đặt vào khoảng trống giữa 2 câu kề nếu vừa chỗ
        them, i = [], 0
        while i < len(chuan):
            if i in dat: i += 1; continue
            j = i
            while j < len(chuan) and j not in dat: j += 1
            run = chuan[i:j]; so = sum(len(L) for L in run)
            a = out[ds.index(i - 1)][-1][1] + .1 if (i - 1) in dat else (0.0 if i == 0 else None); c = out[ds.index(j)][0][0] - .1 if j in dat else (1e9 if j >= len(chuan) else None); e = None
            if a is not None and c is not None and c - a >= .16 * so:
                g = [(max(s, a), min(z_, c)) for s, z_ in (giong or []) if min(z_, c) - max(s, a) > .3]
                if g and sum(z_ - s for s, z_ in g) >= .2 * so:       # có giọng hát trong quãng trống này -> đặt lời đúng vào các đoạn có giọng
                    if j >= len(chuan) or i == 0: g = g[-40:] if i == 0 else g[:40]
                    e = True; moc = _rai_theo_giong([t for L in run for t in L], g)
                elif 0 < i and j < len(chuan) and c - a <= max(4.0, 1.3 * so):
                    e = min(c, a + .42 * so + .3 * len(run)); moc = _chia_deu([t for L in run for t in L], a, e)
            if e:
                z = 0
                for L in run: them.append(moc[z:z + len(L)]); z += len(L)
            else: bo += len(run)
            i = j
        out += them
    if _sau < 6:         # chữ AI nghe được nhưng chưa thuộc câu nào (điệp khúc hát lại, câu hát thêm)
        khoang = [(L[0][0], L[-1][1]) for L in out]
        ngoai = lambda w: not any(s - .15 < (w[0] + w[1]) / 2 < e + .15 for s, e in khoang)
        du, cur = [], []
        for L in ai_lines:
            for w in L:
                if _chuan_tu(w[2]) and ngoai(w):
                    if cur and any(cur[-1][0] < s < w[0] for s, _ in khoang): du.append(cur); cur = []
                    cur.append(w)
        if cur: du.append(cur)
        for g in du:
            if len(g) < 3: continue
            l2, _, _ = ghep_loi_chuan(chuan, [g], _sau + 1)
            if l2: out += l2
            else: out += [_don_chu_cau(x) for x in _ngat_cau_hat([list(w) for w in g]) if len(x) >= 2]
    out.sort(key=lambda L: L[0][0])
    return out, ti_le, bo

def _ap_loi_chuan(song_path, lines, nhan):
    p = tim_loi_chuan(song_path)
    if not p or not lines: return lines
    chuan = doc_loi_chuan(_doc_text_file(p))
    if len(chuan) < 2: return lines
    moi, tl, bo = ghep_loi_chuan(chuan, lines, giong=_VAD_LAST.get('sp'))
    if tl < .35 or not moi:
        print(f"⚠️ [{nhan}] File '{os.path.basename(p)}' chỉ khớp {tl:.0%} với giọng hát nghe được (nhầm bài / không phải lời?) -> vẫn dùng lời AI nghe.")
        return lines
    print(f"📝 [{nhan}] Đã ghép LỜI CHUẨN '{os.path.basename(p)}': {len(moi)} câu, {tl:.0%} số chữ bám đúng giọng hát" + (f", {bo} câu không nghe thấy trong bài nên bỏ qua." if bo else "."))
    return moi

# ---------- TỰ TÌM LỜI THẬT: lời gắn trong file nhạc -> kho lời mở LRCLIB (theo tên bài), rồi KIỂM CHỨNG bằng giọng AI nghe được ----------
class _Tu(list):
    """[đầu, cuối, chữ] kèm độ chắc chắn .p của AI (0..1)."""
    p = 1.0

def _doc_the_nhac(path):
    """Thẻ thông tin trong file nhạc: title, artist, lyrics..."""
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        r = subprocess.run([FFMPEG_EXE, "-nostdin", "-loglevel", "error", "-i", path, "-map_metadata", "0", "-f", "ffmetadata", "-"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags, timeout=30)
        txt = r.stdout.decode('utf-8', 'ignore').replace('\r', '\n')
    except Exception: return {}
    out, khoa, cho = {}, '', False
    for d in txt.split('\n'):
        noi = cho; cho = bool(re.search(r'(?<!\\)(\\\\)*\\$', d)); d = d[:-1] if cho else d
        if noi and khoa: out[khoa] += '\n' + d
        elif '=' in d and not d.startswith((';', '[')): khoa, v = d.split('=', 1); khoa = khoa.strip().lower(); out[khoa] = v
    return {k: re.sub(r'\\(.)', r'\1', v) for k, v in out.items()}

_RE_RAC_TEN = re.compile(r'[\(\[【][^)\]】]*(official|lyric|video|audio|mv|m/v|remaster|live|karaoke|cover|hd|4k|feat|ft\.|version|ver\.|visualizer|suno|lời)[^)\]】]*[\)\]】]|\b(official (music )?(video|audio)|lyrics? video|music video|lyrics|karaoke|320 ?kbps|128 ?kbps|mp3|hq|suno|v\d{1,2}|final|copy|ver ?\d+)\b', re.I)

def _ten_de_tim(path, the):
    """Các cặp (tên bài, ca sĩ) để tìm lời, đáng tin nhất đứng trước."""
    don = lambda t: re.sub(r'\s+', ' ', _RE_RAC_TEN.sub(' ', (t or '').replace('_', ' '))).strip(' -–|.,~')
    ds = []
    def them(a, b_=''):
        a, b_ = don(a), don(b_)
        if len(_bo_dau(a)) >= 2 and not re.fullmatch(r'(track|bài|bai|song|audio|untitled|nhac|nhạc)?\s*\d*', a, re.I) and (a, b_) not in ds: ds.append((a, b_))
    if the.get('title'): them(the['title'], the.get('artist', ''))
    ten = _ten_bai_dep(path); ph = [x for x in re.split(r'\s+[-–—|~]\s+|\s*[|]\s*', don(ten)) if x.strip()]
    mb = re.match(r'(.+?)\s+by\s+(.+)$', don(ten), re.I)
    if mb: them(mb.group(1), re.split(r'\s+[-–—|~]\s+', mb.group(2))[0])
    if len(ph) >= 2: them(ph[1], ph[0]); them(ph[0], ph[1])
    them(' '.join(ph) if ph else ten)
    if len(ph) >= 2: them(ph[0]); them(ph[1])
    return ds[:5]

_GPU_AI = {'ok': None, 'ly_do': '', 'card': None}
class _KhoiThuCard(Exception): pass
class _DoiCachCPU(Exception):
    """Card có mà không chạy được AI -> quay ra dùng cách nhanh cho CPU thay vì nghe bằng model nặng."""

def _xem_card():
    """{'nv': [(tên, driver, MB bộ nhớ)], 'khac': [tên card khác]} của máy này."""
    if _GPU_AI['card'] is None:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0; nv, khac = [], []
        def chay(c): return subprocess.run(c, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, creationflags=flags, timeout=25).stdout.decode('utf-8', 'ignore')
        for exe in ('nvidia-smi', os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'nvidia-smi.exe')):
            try:
                for d in chay([exe, '--query-gpu=name,driver_version,memory.total', '--format=csv,noheader,nounits']).splitlines():
                    p = [x.strip() for x in d.split(',')]
                    if len(p) == 3 and re.match(r'\d+', p[2]): nv.append((p[0], p[1], int(float(p[2]))))
                if nv: break
            except Exception: pass
        if os.name == 'nt':
            try: khac = [x.strip() for x in chay(['powershell', '-NoProfile', '-Command', '(Get-CimInstance Win32_VideoController).Name']).splitlines() if x.strip()]
            except Exception: pass
        _GPU_AI['card'] = {'nv': nv, 'khac': [x for x in khac if x not in [n[0] for n in nv]]}
    return _GPU_AI['card']

def _ly_do_card(loi=''):
    """Giải thích bằng tiếng Việt vì sao AI không chạy được bằng card."""
    c = _xem_card(); l = str(loi).lower()
    if not c['nv']:
        ds = [x for x in c['khac'] if not re.search('basic|remote|virtual|parsec|idd', x, re.I)]
        if any('nvidia' in x.lower() for x in ds): return f"máy có {[x for x in ds if 'nvidia' in x.lower()][0]} nhưng driver chưa chạy được -> cài lại driver từ trang nvidia.com rồi khởi động lại máy"
        return (f"card của máy là {', '.join(ds)}, không phải NVIDIA; AI nghe lời chỉ chạy được bằng card NVIDIA" if ds else "không tìm thấy card NVIDIA")
    ten, drv, mb = c['nv'][0]
    try: so = int(drv.split('.')[0])
    except Exception: so = 999
    if so < 528: return f"driver của {ten} quá cũ (bản {drv}, cần từ 528 trở lên) -> cập nhật driver từ nvidia.com rồi khởi động lại máy"
    if 'memory' in l: return f"{ten} chỉ có {mb / 1024:.0f} GB bộ nhớ, không đủ cho model đang chọn -> đóng bớt app khác hoặc chọn large-v3-turbo"
    if re.search(r'dll|cublas|cudnn|library|\.so', l): return f"máy có {ten} nhưng bản app này thiếu thư viện CUDA -> cài lại app bằng Setup.exe đầy đủ (chỉ chép renvideo.pyw là không đủ)"
    if re.search(r'compute type|no kernel|architecture|not support', l): return f"{ten} đời quá cũ, hoặc quá mới so với thư viện trong app -> build lại app để lấy thư viện mới"
    return f"máy có {ten} (driver {drv}) nhưng AI báo lỗi: {str(loi)[:140] or 'thư viện AI không thấy card'}"

def bao_tinh_trang_card():
    if _GPU_AI.get('da_bao'): return
    _GPU_AI['da_bao'] = True; c = _xem_card()
    print("🖥️ Card của máy: " + (', '.join([f"{n} {mb / 1024:.0f} GB, driver {d}" for n, d, mb in c['nv']] + c['khac']) or 'không tìm thấy'))
    print("🖥️ Nén video: " + ("bằng card NVIDIA ✅" if _co_nvenc() else "bằng CPU") + " • AI nghe lời: " + ("thấy card NVIDIA, sẽ thử chạy bằng card" if _ai_co_gpu() else f"bằng CPU, vì {_GPU_AI['ly_do'] or _ly_do_card()}"))
# ---------- Thư viện CUDA cho AI: thiếu thì tự tải 1 lần (chạy nền), khỏi phải cài lại app ----------
_CUDA_TAI, _CUDA_DLL = {'luong': None, 'hong': ''}, ('cublas64_12.dll', 'cudnn64_9.dll')

def _thu_dll_cuda():
    """Nạp sẵn 2 thư viện vào bộ nhớ (tìm cạnh app, rồi trong Render_Workspace/CUDA). True = đủ."""
    import ctypes
    rieng = os.path.abspath(os.path.join(WORKSPACE_DIR, 'CUDA'))
    if os.path.isdir(rieng):
        try: os.add_dll_directory(rieng)
        except Exception: pass
        if rieng not in os.environ.get('PATH', ''): os.environ['PATH'] = rieng + os.pathsep + os.environ.get('PATH', '')
    for ten in _CUDA_DLL:
        for p in (ten, os.path.join(rieng, ten)):
            try: ctypes.WinDLL(p); break
            except Exception: pass
        else: return False
    return True

def _tai_co_noi(url, dich, size, sha, bao):
    """Tải file lớn, đứt mạng thì nối tiếp chỗ dở; xong kiểm tra sha256."""
    import time
    tam = dich + '.part'
    for lan in range(8):
        co = os.path.getsize(tam) if os.path.exists(tam) else 0
        if co >= size: break
        try:
            req = urllib.request.Request(url, headers={'User-Agent': f'RenderStudioPro/{APP_VERSION}', **({'Range': f'bytes={co}-'} if co else {})})
            with urllib.request.urlopen(req, timeout=60) as r:
                noi = co and getattr(r, 'status', 200) == 206; co = co if noi else 0
                with open(tam, 'ab' if noi else 'wb') as f:
                    while True:
                        b = r.read(1 << 20)
                        if not b: break
                        f.write(b); co += len(b); bao(co)
        except Exception:
            if lan == 7: raise
            time.sleep(min(30, 3 * (lan + 1)))
    h = hashlib.sha256()
    with open(tam, 'rb') as f:
        for b in iter(lambda: f.read(1 << 22), b''): h.update(b)
    if h.hexdigest() != sha: os.remove(tam); raise RuntimeError('file tải về bị lỗi')
    os.replace(tam, dich)

def _tai_cuda():
    import zipfile
    d = os.path.abspath(os.path.join(WORKSPACE_DIR, 'CUDA')); ten_card = (_xem_card()['nv'] or [('card NVIDIA',)])[0][0]
    def bao(p): _GPU_AI['ly_do'] = f"đang tải thư viện cho {ten_card} ({p:.0f}%, chỉ 1 lần), tạm nghe bằng CPU"
    try:
        os.makedirs(d, exist_ok=True); bao(0); goi = []
        for ten, dau in (('nvidia-cublas-cu12', '12.'), ('nvidia-cudnn-cu12', '9.')):
            with urllib.request.urlopen(urllib.request.Request(f'https://pypi.org/pypi/{ten}/json', headers={'User-Agent': f'RenderStudioPro/{APP_VERSION}'}), timeout=30) as r: j = json.loads(r.read().decode('utf-8'))
            ban = [(tuple(int(x) for x in re.findall(r'\d+', v)), u) for v, us in (j.get('releases') or {}).items() if v.startswith(dau) for u in us if u['filename'].endswith('win_amd64.whl') and not u.get('yanked')]
            goi.append(max(ban, key=lambda x: x[0])[1])
        tong = sum(u['size'] for u in goi); trong = shutil.disk_usage(d).free
        if trong < tong * 3.2: raise RuntimeError(f"ổ đĩa chỉ còn {trong / 2 ** 30:.1f} GB trống, cần khoảng {tong * 3.2 / 2 ** 30:.0f} GB")
        print(f"📥 Máy có {ten_card} nhưng thiếu thư viện CUDA -> app tự tải về ({tong / 2 ** 30:.1f} GB, chỉ 1 lần). Vẫn render bình thường trong lúc tải, đừng tắt app.")
        xong, moc = 0, [0]
        for u in goi:
            def tien(c, x=xong):
                p = (x + c) * 98.0 / tong; bao(p)
                if p >= moc[0] + 10: moc[0] = int(p // 10) * 10; print(f"📥 Thư viện CUDA: {moc[0]}%")
            whl = os.path.join(d, u['filename'])
            _tai_co_noi(u['url'], whl, u['size'], u['digests']['sha256'], tien); xong += u['size']
            with zipfile.ZipFile(whl) as z:
                for n in z.namelist():
                    if n.lower().endswith('.dll'):
                        p = os.path.join(d, os.path.basename(n))
                        with z.open(n) as a, open(p + '.tam', 'wb') as b: shutil.copyfileobj(a, b, 1 << 22)
                        os.replace(p + '.tam', p)
            os.remove(whl)
        if not _thu_dll_cuda(): raise RuntimeError('tải xong nhưng Windows không nạp được thư viện')
        with _WHISPER_LOCK:
            for k in [k for k in _WHISPER_MODELS if k.startswith('faster:')]: _WHISPER_MODELS.pop(k, None)      # bỏ model đang chạy CPU để nạp lại lên card
            _GPU_AI.update(ok=None, ly_do='')
        print(f"✅ Đã có đủ thư viện CUDA -> từ bài tiếp theo AI sẽ chạy bằng {ten_card}.")
    except Exception as e:
        _CUDA_TAI['hong'] = str(e)[:140]; _GPU_AI['ly_do'] = f"máy có {ten_card} nhưng thiếu thư viện CUDA, tự tải không được ({str(e)[:100]})"
        print(f"⚠️ Không tải được thư viện CUDA: {str(e)[:160]}. Mở lại app để thử lại, hoặc cài lại bằng Setup.exe đầy đủ.")

def _du_cuda():
    """True = thư viện sẵn sàng. Thiếu -> bắt đầu tải nền (1 lần mỗi lần mở app) và trả về False."""
    if os.name != 'nt' or _thu_dll_cuda(): return True
    if _CUDA_TAI['luong'] is None:
        _CUDA_TAI['luong'] = threading.Thread(target=_tai_cuda, daemon=True); _CUDA_TAI['luong'].start()
    return False

def _ai_co_gpu():
    """Máy có chạy AI nghe lời bằng card NVIDIA được không (chỉ dò 1 lần)."""
    if _GPU_AI['ok'] is None:
        try:
            import ctranslate2
            _GPU_AI['ok'] = ctranslate2.get_cuda_device_count() > 0
            if _GPU_AI['ok'] and not _du_cuda():
                _GPU_AI['ok'] = False
                if not _GPU_AI['ly_do']: _GPU_AI['ly_do'] = 'đang tải thư viện cho card NVIDIA (chỉ 1 lần), tạm nghe bằng CPU'
        except Exception: _GPU_AI['ok'] = False
        if not _GPU_AI['ok'] and not _GPU_AI['ly_do']: _GPU_AI['ly_do'] = _ly_do_card()
    return _GPU_AI['ok']

def _loi_san_theo_gio(song_path, cfg, nhan):
    """Máy không có card: bài có sẵn trong kho lời, ĐÚNG tên bài + ca sĩ + độ dài (lệch không quá 2 giây) và có mốc giờ từng câu
    -> dùng luôn, khỏi chờ AI nghe (vài giây thay vì vài phút). Không chắc chắn thì trả None để AI nghe như thường."""
    if not cfg.get('tim_mang', True) or not cfg.get('cpu_nhanh', True) or tim_loi_chuan(song_path): return None
    the = _doc_the_nhac(song_path); dai = do_dai_chinh_xac(song_path)
    ten_day = _bo_dau(os.path.basename(song_path) + ' ' + the.get('title', '') + ' ' + the.get('artist', '')); tot = None
    try:
        for ten, cs in _ten_de_tim(song_path, the):
            for x in _tai_lrclib(ten, cs):
                if not isinstance(x, dict) or x.get('instrumental') or not x.get('syncedLyrics'): continue
                d = abs(float(x.get('duration') or 0) - dai); t = _bo_dau(re.sub(r'[\(\[].*?[\)\]]|\s-\s.*$', '', x.get('trackName') or '')); c = _bo_dau(re.split(r',|&| feat| ft', x.get('artistName') or '')[0])
                if d <= 2 and len(t) >= 3 and len(c) >= 3 and t in ten_day and c in ten_day and (tot is None or d < tot[0]): tot = (d, x)
            if tot: break
    except Exception as e:
        print(f"ℹ️ [{nhan}] Không tra được kho lời LRCLIB ({str(e)[:80]})."); return None
    if not tot: return None
    goc = [L for L in parse_lrc(tot[1]['syncedLyrics']) if L]; out = []
    for i, L in enumerate(goc):
        tu = [x[2] for x in _be_tu_cjk(L)]; s = L[0][0]; nx = goc[i + 1][0][0] if i + 1 < len(goc) else dai
        if tu and nx - s > .2 and s < dai: out.append(_chia_deu(tu, s, min(nx - .05, s + .5 * len(tu) + .8, dai)))
    if len(out) < 4: return None
    print(f"⚡ [{nhan}] AI không chạy bằng card được: dùng ngay lời có sẵn mốc giờ '{tot[1].get('trackName')}' - {tot[1].get('artistName')} ({len(out)} câu, độ dài lệch {tot[0]:.1f} giây), khỏi chờ AI nghe.")
    return out

_LOI_MANG_NHO, _MANG_HONG = {}, set()      # _MANG_HONG: bài không tra được vì lỗi mạng -> lần render sau tự tra lại
def _tai_lrclib(ten, ca_si):
    k = (ten.lower(), ca_si.lower())
    if k in _LOI_MANG_NHO: return _LOI_MANG_NHO[k]
    from urllib.parse import urlencode
    q = {'track_name': ten, 'artist_name': ca_si} if ca_si else {'q': ten}
    req = urllib.request.Request('https://lrclib.net/api/search?' + urlencode(q), headers={'User-Agent': f'RenderStudioPro/{APP_VERSION}'})
    with urllib.request.urlopen(req, timeout=15) as r: kq = json.loads(r.read(8 * 1024 * 1024).decode('utf-8'))
    _LOI_MANG_NHO[k] = kq if isinstance(kq, list) else []
    return _LOI_MANG_NHO[k]

def _bu_cau_sot(lines, lrc):
    """Lời có sẵn mốc giờ (LRC): câu nào AI không nghe thấy thì đặt theo mốc đó, sau khi trừ độ lệch giữa bản nhạc này và bản trong kho."""
    goc = parse_lrc(lrc); ten = lambda L: _bo_dau(''.join(w[2] for w in L)); lech, dung = [], set()
    for i, G in enumerate(goc):
        c = [L for L in lines if ten(L) == ten(G)]
        if c: L = min(c, key=lambda L: abs(L[0][0] - G[0][0])); lech.append(L[0][0] - G[0][0]); dung.add(i)
    if len(lech) < 4: return 0
    giua = sorted(lech)[len(lech) // 2]; sai = sorted(abs(x - giua) for x in lech)
    if sai[int(len(sai) * .7)] > .6: return 0          # bản nhạc khác nhịp / khác bố cục -> không dùng được mốc của kho
    n = 0
    for i, G in enumerate(goc):
        s = G[0][0] + giua; tu = [x[2] for x in _be_tu_cjk(G)]; e = min(s + .42 * len(tu) + .4, goc[i + 1][0][0] + giua - .05 if i + 1 < len(goc) else 1e9)
        if s < 0 or any(ten(L) == ten(G) and abs(L[0][0] - s) < 2 for L in lines): continue
        for L in lines:         # câu sau / câu trước đang chiếm chỗ thì nhường
            if L[0][0] < e and L[-1][1] > s:
                if L[0][0] >= s: e = min(e, L[0][0] - .03)
                else: s = max(s, L[-1][1] + .03)
        if e - s >= .12 * len(tu): lines.append(_chia_deu(tu, s, e)); n += 1
    lines.sort(key=lambda L: L[0][0])
    return n

def _tim_loi_that(song_path, ai, cfg, nhan):
    """Trả về các câu (lời thật + giờ theo giọng hát) hoặc None nếu không có lời nào khớp với giọng nghe được."""
    the = _doc_the_nhac(song_path); so_tu = sum(len(L) for L in ai)
    for k, v in the.items():
        if k.startswith('lyrics') or k in ('unsyncedlyrics', 'unsynced lyrics', 'syncedlyrics'):
            ch = doc_loi_chuan(v)
            if len(ch) >= 2:
                moi, tl, bo = ghep_loi_chuan(ch, ai, giong=_VAD_LAST.get('sp'))
                if tl >= .35 and moi:
                    print(f"📝 [{nhan}] Dùng LỜI GẮN SẴN trong file nhạc: {len(moi)} câu, khớp {tl:.0%} với giọng hát."); return moi
    if not cfg.get('tim_mang', True): return None
    _MANG_HONG.discard(song_path)
    dai, da, ung = do_dai_chinh_xac(song_path), set(), []
    try:
        for ten, cs in _ten_de_tim(song_path, the):
            for x in _tai_lrclib(ten, cs):
                if not isinstance(x, dict) or x.get('id') in da or x.get('instrumental'): continue
                da.add(x.get('id')); t = x.get('syncedLyrics') or x.get('plainLyrics') or ''
                if t: ung.append((abs(float(x.get('duration') or 0) - dai), x, t))
            if any(d <= 3 for d, _, _ in ung): break
    except Exception as e:
        print(f"ℹ️ [{nhan}] Không tra được kho lời LRCLIB ({str(e)[:80]}) -> dùng lời AI nghe, lần render sau sẽ tra lại.")
        _MANG_HONG.add(song_path)
        if not ung: return None
    tot, xem = None, set()
    for d, x, t in sorted(ung, key=lambda u: u[0])[:12]:
        ch = doc_loi_chuan(t); dau = _bo_dau(''.join(w for L in ch for w in L))
        if len(ch) < 3 or dau in xem: continue
        xem.add(dau); moi, tl, bo = ghep_loi_chuan(ch, ai, giong=_VAD_LAST.get('sp'))
        phu = sum(len(L) for L in moi) / float(max(1, so_tu))
        if moi and tl >= (.35 if d <= 3 else .5) and phu > .5 and (tot is None or tl > tot[0] + .02): tot = (tl, moi, x)
        if tot and tot[0] > .85: break
    if not tot:
        print(f"ℹ️ [{nhan}] " + ("Kho lời có bài trùng tên nhưng KHÔNG khớp giọng hát -> không dùng." if ung else "Không thấy bài này trong kho lời.")); return None
    tl, moi, x = tot; bu = _bu_cau_sot(moi, x['syncedLyrics']) if x.get('syncedLyrics') else 0
    print(f"🌐 [{nhan}] Đã tìm được LỜI THẬT: '{x.get('trackName')}' - {x.get('artistName')} ({len(moi)} câu, khớp {tl:.0%} với giọng hát" + (f", bù {bu} câu AI nghe sót)." if bu else ")."))
    return moi

# ---------- Không có lời thật: làm cho lời AI nghe đúng hơn ----------
def _bau_diep_khuc(lines):
    """Điệp khúc hát nhiều lần: chữ nào lần này AI nghe không chắc mà lần khác nghe rõ thì lấy chữ nghe rõ."""
    import difflib
    ch = [[_bo_dau(w[2]) for w in L] for L in lines]; thay = []
    for i, L in enumerate(lines):
        if len(L) < 4: continue
        for j, K in enumerate(lines):
            if i == j or len(K) < 4 or abs(len(K) - len(L)) > 3: continue
            m = difflib.SequenceMatcher(None, ch[i], ch[j], autojunk=False)
            if m.ratio() < .6: continue
            for op, a, b_, c, d in m.get_opcodes():
                cap = zip(range(a, b_), range(c, d)) if (op == 'equal' or (op == 'replace' and b_ - a == d - c)) else ()
                for x, y in cap:
                    p, q = getattr(L[x], 'p', 1.0), getattr(K[y], 'p', 1.0)
                    if _chuan_tu(L[x][2]) != _chuan_tu(K[y][2]) and p < .6 and q > p + .2: thay.append((q, i, x, K[y][2]))
    n = set()
    for q, i, x, t in sorted(thay, key=lambda u: u[0]):
        c = lines[i][x][2]; duoi = re.search(r'[\W_]*$', c).group(); t = re.sub(r'[\W_]+$', '', t)
        lines[i][x][2] = (t[:1].upper() + t[1:] if c[:1].isupper() else (t if t[:2].isupper() or t == 'I' else t[:1].lower() + t[1:])) + duoi; n.add((i, x))
    return len(n)

def _do_giong(audio, nguong=.15):
    """Các quãng có giọng người, dò ở mức RẤT NHẠY (giọng nhỏ, nhạc nền lớn vẫn bắt)."""
    from faster_whisper.vad import get_speech_timestamps, VadOptions
    ts = get_speech_timestamps(audio, VadOptions(threshold=nguong, min_speech_duration_ms=200, min_silence_duration_ms=400, speech_pad_ms=80))
    return [(x['start'] / 16000.0, x['end'] / 16000.0) for x in ts]

def _nghe_lai_cho_trong(nghe, audio, lines, lang, nhan):
    """MỌI quãng trống từ 3,5 giây đều được nghe lại riêng, không qua bộ lọc giọng. nghe(doan) -> list đoạn lời của AI.
    Dò thấy giọng hát thì nhận dễ hơn và thử 2 lần (lần 2 nghe kèm vài giây trước / sau); không thấy giọng thì AI phải rất chắc mới nhận (tránh bịa chữ lúc nhạc dạo)."""
    tong = len(audio) / 16000.0
    try: sp = _do_giong(audio)
    except Exception: sp = []
    moc = [0.0] + [x for L in sorted(lines, key=lambda L: L[0][0]) for x in (L[0][0], L[-1][1])] + [tong]; them = []
    for a, b_ in zip(moc[::2], moc[1::2]):
        if b_ - a < 3.5: continue
        co = sum(max(0, min(e, b_) - max(s, a)) for s, e in sp) >= .8; duoc = []
        for dem in ((.1, 2.5) if co else (.1,)):
            x, y = max(0.0, a - dem), min(tong, b_ + dem); segs = list(nghe(audio[int(x * 16000):int(y * 16000)]))
            tot = [s for s in segs if (s.avg_logprob or 0) > (-1.0 if co else -.55) and ((s.no_speech_prob or 0) < (.85 if co else .4))]
            for L in _segs_thanh_dong(tot, 0, lang, lang):
                for w in L: w[0] += x; w[1] += x
                L = [w for w in L if a - .15 <= (w[0] + w[1]) / 2 <= b_ + .15]
                if len(L) < (2 if co else 3) or sum(getattr(w, 'p', 0) for w in L) / len(L) < (.4 if co else .65): continue
                duoc.append(L)
            if duoc: break
        them += duoc
    if them: print(f"👂 [{nhan}] Nghe lại các quãng trống: tìm thêm được {len(them)} câu hát bị sót.")
    return sorted(lines + them, key=lambda L: L[0][0])

def _ngan_dai(lines, sp):
    """Ca sĩ ngân chữ cuối: giữ chữ tới khi hết giọng (tối đa thêm 3 giây, không lấn câu sau)."""
    for i, L in enumerate(lines):
        e = L[-1][1]; nx = lines[i + 1][0][0] - .05 if i + 1 < len(lines) else 1e9
        for x, y in sp:
            if x <= e + .1 and y > e + .25: L[-1][1] = max(e, min(y, e + 3.0, nx)); break

def _cho_chua_co_loi(lines, sp):
    out = []
    for s, e in sp:
        for L in lines:
            if L[0][0] - .6 <= s < L[-1][1] + .6: s = L[-1][1] + .6
        nx = min([L[0][0] for L in lines if L[0][0] > s] or [1e9]); e = min(e, nx)
        if e - s >= 2.0: out.append((s, e))
    return out

# ---------- nhớ mốc từng chữ + nhận biết file lời bạn đã sửa ----------
def _file_moc_chu(srt):
    return os.path.join(LYRICS_CACHE_DIR, hashlib.md5(os.path.abspath(srt).encode('utf-8', 'ignore')).hexdigest() + '.chu.json')

def _ghi_moc_chu(srt, lines):
    try:
        with open(_file_moc_chu(srt), 'w', encoding='utf-8') as f: json.dump([[[round(a, 3), round(b_, 3), t] for a, b_, t in L] for L in lines], f, ensure_ascii=False)
    except Exception: pass

def _ap_moc_chu(srt, lines):
    """File .srt chỉ ghi giờ của cả câu; giờ từng chữ app nhớ riêng. Bạn sửa chữ / dời giờ câu nào thì chỉ câu đó được tính lại."""
    try:
        with open(_file_moc_chu(srt), encoding='utf-8') as f: cu = json.load(f)
    except Exception: return lines
    out = []
    for L in lines:
        s, e = L[0][0], L[-1][1]; C = min(cu, key=lambda c: abs(c[0][0] - s), default=None)
        if C is None or abs(C[0][0] - s) > 1.5: out.append(L); continue
        tu, goc = [w[2] for w in L], [w[2] for w in C]; dich = s - C[0][0] if abs(s - C[0][0]) > .003 else 0.0
        C = [[a + dich, b_ + dich, t] for a, b_, t in C]
        if len(tu) == len(goc): moi = [[c[0], c[1], t] for c, t in zip(C, tu)]
        else:
            k = _so_khop([_chuan_tu(t) or t for t in tu], [_chuan_tu(t) or t for t in goc])
            if not k: out.append(L); continue
            moi = _rai_gio(tu, {a: (C[b_][0], C[b_][1]) for a, b_ in k.items()}, s, e + .05)
        out.append(moi if moi[-1][0] < e + .1 else L)
    return out

def _md5_than(text):
    than = re.split(r'\n\s*\n', text.replace('\r\n', '\n').replace('\r', '\n').lstrip('﻿'), maxsplit=1)
    return hashlib.md5(re.sub(r'\s+', ' ', than[1] if len(than) > 1 else '').strip().encode('utf-8')).hexdigest()[:12]

def trang_thai_file_loi(path):
    """('ban', {}) = file bạn tự đặt; ('sua', meta) = file app tạo nhưng bạn đã sửa; ('app', meta) = app tạo, còn nguyên."""
    try: text = _doc_text_file(path)
    except Exception: return 'ban', {}
    if 'Render Studio Pro - tu nhan dien' not in text[:600]: return 'ban', {}
    m = re.search(r'rsp-auto v(\d+)([^\]]*)\]', text[:600]); meta = dict(x.split('=', 1) for x in (m.group(2).split() if m else []) if '=' in x); meta['v'] = int(m.group(1)) if m else 0
    return ('sua' if meta.get('md5') and meta['md5'] != _md5_than(text) else 'app'), meta

def _meta_loi(song_path, cfg, ngon_ngu, task='transcribe', ghi=False):
    try: st = os.stat(song_path); aud = f"{st.st_size}-{int(st.st_mtime)}"
    except Exception: aud = '0'
    p = tim_loi_chuan(song_path); txt = hashlib.md5(open(p, 'rb').read()).hexdigest()[:8] if p else '0'
    return f"lang={ngon_ngu} model={cfg.get('model', 'large-v3')} engine={cfg.get('engine', 'faster')} task={task} nhanh={int(bool(cfg.get('cpu_nhanh', True)) and not cfg.get('ep_gpu') and not _ai_co_gpu())} aud={aud} txt={txt} mang={'hong' if ghi and song_path in _MANG_HONG else int(bool(cfg.get('tim_mang', True)))} bo=3 vad=1"

# ---------- phần nhìn: chữ sáng theo giọng + bố cục nhiều dòng ----------
BO_CUC_LOI = {'cau': 'Từng câu một', 'hai': '2 dòng: câu đang hát + câu sắp hát', 'cuon': '3 dòng cuộn lên (như app nghe nhạc)', 'sole': '2 dòng so le trái / phải (như karaoke)'}
CHU_THEO_GIONG = {'khong': 'Không (cả câu cùng một màu)', 'sang': 'Từng từ sáng lên khi hát tới', 'quet': 'Quét màu mượt từ trái sang phải', 'hien': 'Hát tới từ nào hiện từ đó'}

def _chu_theo_giong(words, cuts, hoa, t0, kieu, mau_hat, mau_cho, a_cho, a_hat='00'):
    """Ghép 1 câu có mốc từng chữ thành chuỗi ASS. t0 = giờ bắt đầu hiện của dòng phụ đề."""
    out, con = [], 0.0
    ms = lambda t: max(0, int(round((t - t0) * 1000)))
    for k, (s, e, tx) in enumerate(words):
        tx = tx.replace('{', '(').replace('}', ')').replace('\\', ''); tx = tx.upper() if hoa else tx
        if not tx: continue
        nx = words[k + 1][2] if k + 1 < len(words) else ''
        sep = '\\N' if k in cuts else ('' if not nx or (_la_cjk(tx[-1]) and _la_cjk(nx[0])) else ' ')
        if k + 1 < len(words): e = min(max(e, s + .05), max(s + .05, words[k + 1][0]))
        a = ms(s)
        if kieu == 'quet':
            c0, c1 = int(round(a / 10.0)), int(round(ms(e) / 10.0)); c0 = max(c0, int(con)); c1 = max(c1, c0 + 3)
            out.append((f'{{\\k{c0 - int(con)}}}​' if c0 > con else '') + f'{{\\kf{c1 - c0}}}{tx}' + sep); con = c1
        elif kieu == 'hien': out.append(f'{{\\alpha&HFF&\\t({a},{a + 160},\\alpha&H{a_hat}&)}}{tx}{sep}')
        elif kieu == 'sang': out.append(f'{{\\1c{mau_cho}\\1a&H{a_cho}&\\t({max(0, a - 40)},{a + 120},\\1c{mau_hat}\\1a&H{a_hat}&)}}{tx}{sep}')
        else: out.append(tx + sep)
    return ''.join(out)

def _bong_mem(size):
    return f'\\1c&H000000&\\1a&H58&\\3c&H000000&\\3a&H58&\\bord{size * .07:.1f}\\shad0\\blur{max(2.0, size * .13):.1f}'

def _ass_nhieu_dong(items, o):
    """Dựng phụ đề cho bố cục 'hai' / 'cuon' / 'sole'. o = thông số hình học + màu do tao_ass tính sẵn. Trả về list dòng Dialogue."""
    kieu, giong, w, h, size = o['bo_cuc'], o['giong'], o['w'], o['h'], o['size']; LEAD, TAIL, NGHI = max(.15, o['lead']), .9, 4.0
    out, ds = [], [it for it in items if it['words']]
    khoi, cur = [], []
    for it in ds:
        if cur and it['words'][0][0] - cur[-1]['words'][-1][1] > NGHI: khoi.append(cur); cur = []
        cur.append(it)
    if cur: khoi.append(cur)
    def trai(it, t0, kg, them_a='00', mem=False):
        return _chu_theo_giong(it['words'], it['cuts'], o['hoa'], t0, kg, o['mau_hat'], o['mau_cho'], o['a_cho'], '58' if mem else them_a)
    def ghi(a, b_, dau, it, t0, kg, a_mem=''):
        if b_ - a < .03: return
        ta, tb = _ass_time(a), _ass_time(b_); fs = size * it['scale']; co = f"\\fs{fs:.0f}" if it['scale'] < .999 else ''
        if o['mem']: out.append(f"Dialogue: 0,{ta},{tb},Lyric,,0,0,0,,{{{dau}{co}{_bong_mem(fs)}{a_mem}}}" + trai(it, t0, kg if kg == 'hien' else 'khong', mem=True))
        out.append(f"Dialogue: 1,{ta},{tb},Lyric,,0,0,0,,{{{dau}{co}{o['blur']}" + '%s}' % o['_mau'] + trai(it, t0, kg))
    cach = size * o['chung'] * (1.42 if o['vien'] == 'hop' else 1.30); x, y = o['x'], o['y']; kg = giong if giong != 'khong' else 'khong'
    truoc_het = 0.0
    for g in khoi:
        n = len(g); dau_ = [it['words'][0][0] for it in g]; cuoi_ = [it['words'][-1][1] for it in g]; c = []
        for k in range(n): c.append(max(truoc_het if not c else c[-1] + .12, dau_[k] - LEAD))
        het = max(cuoi_) + TAIL; c.append(het); truoc_het = het
        if kieu == 'sole':
            rong = o['rong'] / 2.0
            for k, it in enumerate(g):
                hien = c[0] if k < 2 else max(c[k - 1] + .1, min(max(cuoi_[k - 2] + .3, c[k - 1] + .1), c[k] - .05)); tat = min(cuoi_[k] + .3, het)
                if k + 2 < n: tat = min(tat, max(c[k + 1] + .05, cuoi_[k] + .02)) if c[k + 1] > cuoi_[k] + .3 else max(cuoi_[k] + .1, hien + .3)
                tr_ = k % 2 == 0; px, py, an = (x - rong, y - cach / 2, 4) if tr_ else (x + rong, y + cach / 2, 6)
                if n == 1: px, py, an = x, y, 5
                kg2 = 'quet' if kg == 'khong' else kg; o['_mau'] = o['dau_quet'] if kg2 == 'quet' else ''
                ghi(hien, max(tat, hien + .3), f"\\an{an}\\pos({px:.0f},{py:.0f})\\fad(220,180)", it, hien, kg2)
            continue
        z_phu, a_sap, a_qua = .80, '68', '98'
        for k, it in enumerate(g):
            T = lambda a, b_: int(1000 * min(.40, max(.05, (b_ - a) * .6)))
            def doan(a, b_, y0, y1, z0, z1, dau_a, cuoi_a, hat, vao):
                ra = b_ >= het - .01; t = T(a, b_); dk = f"\\an5\\move({x:.0f},{y0:.0f},{x:.0f},{y1:.0f},0,{t})\\fscx{z0}\\fscy{z0}\\t(0,{t},.6,\\fscx{z1}\\fscy{z1})" + (f"\\fad({240 if vao else 0},{280 if ra else 0})" if vao or ra else '')
                bm = lambda v: {'00': '58', 'FF': 'FF'}.get(v, 'C4')
                mem_a = f"\\alpha&H{bm(dau_a)}&\\t(0,{t},\\alpha&H{bm(cuoi_a)}&)"
                if hat and kg != 'khong':
                    o['_mau'] = (o['dau_quet'] if kg == 'quet' else '') + f"\\3a&H70&\\t(0,{t},\\3a&H{o['a_vien']}&)"; ghi(a, b_, dk, it, a, kg, mem_a if kg != 'hien' else '')
                else:
                    m0, m1 = (o['mau_cho'] if dau_a == a_sap else o['mau_hat']), (o['mau_hat'] if cuoi_a != a_sap else o['mau_cho'])
                    o['_mau'] = f"\\1c{m0}\\alpha&H{dau_a}&\\t(0,{t},\\1c{m1}\\alpha&H{cuoi_a}&" + (f"\\3a&H{o['a_vien']}&" if cuoi_a == '00' else '') + ')'; ghi(a, b_, dk, it, a, 'khong', mem_a)
            p, q = int(100 * z_phu), 100; an_truoc = kg == 'hien'       # hát tới đâu hiện tới đó -> không cho thấy trước câu sau
            if k > 0 and not an_truoc:
                a = c[k - 1]; dau_khoi = k == 1; doan(a, c[k], y + cach * (1.0 if dau_khoi else 1.55), y + cach, p, p, a_sap if dau_khoi else 'FF', a_sap, False, dau_khoi)
            doan(c[k], c[k + 1], y + (0 if k == 0 or an_truoc else cach), y, q if k == 0 else p, q, '00' if k == 0 else a_sap, '00', True, k == 0)
            if k + 1 < n:
                if kieu == 'cuon': doan(c[k + 1], c[k + 2], y, y - cach, q, p, '00', a_qua, False, False)
                else: doan(c[k + 1], min(c[k + 2], c[k + 1] + .40), y, y - cach * .8, q, p, '00', 'FF', False, False)
                if kieu == 'cuon' and k + 2 < n: doan(c[k + 2], min(c[k + 3], c[k + 2] + .4), y - cach, y - cach * 1.55, p, p, a_qua, 'FF', False, False)
    return out

# ---------------------------- TẠO PHỤ ĐỀ ASS ----------------------------
# Hiệu ứng chữ: MỘT danh sách duy nhất (mỗi hiệu ứng gồm cả lúc vào, lúc đang hiện và lúc ra)
HIEU_UNG_CHU = {
    'mo': 'Mờ dần vào / ra',
    'ngay': 'Hiện / ẩn ngay',
    'len': 'Trượt từ dưới lên',
    'xuong': 'Trượt từ trên xuống',
    'trai': 'Trượt từ trái sang',
    'phai': 'Trượt từ phải sang',
    'phongto': 'Phóng to dần',
    'thunho': 'Thu nhỏ vào',
    'nay': 'Nảy lò xo từ dưới lên',
    'nhoe': 'Từ nhòe thành nét',
    'lat3d': 'Lật 3D vào',
    'xoay': 'Xoay nghiêng vào',
    'rung': 'Rung giật lúc vào',
    'chop': 'Chớp tắt như bảng hiệu neon',
    'chopmau': 'Chớp trắng rồi về màu chữ',
    'gianchu': 'Giãn cách chữ ra dần',
    'quet': 'Quét hiện từ trái sang phải',
    'moman': 'Mở màn từ giữa ra hai phía',
    'viethay': 'Viết tay: hiện dần như đang viết',
    'gochu': 'Gõ chữ từng ký tự',
    'maychu': 'Máy đánh chữ cổ (ký tự + rung nhẹ)',
    'domino': 'Domino: ký tự rơi lần lượt',
    'songkt': 'Sóng ký tự nhấp nhô',
    'baytan': 'Ký tự bay tản rồi ráp thành câu',
    'tho': 'Thở: phồng / xẹp nhẹ liên tục',
    'nhun': 'Nhún nhảy theo nhịp',
    'dungdua': 'Đung đưa nhẹ',
    'baylen': 'Hát xong: bay lên rồi tan',
    'cuonlen': 'Hát xong: cuộn dẹp lên rồi tan',
    'phanchieu': 'Phản chiếu mờ như mặt nước',
}
HIEU_UNG_KY_TU = ('gochu', 'maychu', 'domino', 'songkt', 'baytan')     # hiệu ứng chạy theo từng ký tự
HIEU_UNG_DI_CHUYEN = ('len', 'xuong', 'trai', 'phai', 'nay')           # hiệu ứng tự dời vị trí (dùng \move)
HIEU_UNG_RA = ('baylen', 'cuonlen')                                     # hiệu ứng có phần biến mất riêng
KIEU_VIEN = {
    'mem': 'Bóng mềm (chữ sạch, đọc rõ trên mọi nền)',
    'vien': 'Viền (chọn màu viền)',
    'vien_day': 'Viền dày (chọn màu viền)',
    'bong': 'Bóng đổ, không viền (chọn màu bóng)',
    '3d': 'Khối 3D: viền + bóng đặc',
    'hop': 'Nền hộp phía sau chữ (màu hộp = màu viền)',
    'neon': 'Neon phát sáng (màu viền = màu sáng)',
    'rong': 'Chữ rỗng: chỉ viền, ruột trong suốt',
    'khong': 'Không viền',
}
_RAINBOW = ['#FF4D8D', '#FFD400', '#4ADE80', '#22D3EE', '#A78BFA', '#FF8A00']

def _p(vao, vien, mau, mv='#000000', mb='#000000', font='Arial', co=6.0, dam=True, hoa=False, ng=False, vt='duoi', het='khong', bc='cau', giong='khong'):
    return dict(bo_cuc=bc, giong=giong, vao=vao, kieu_vien=vien, mau=mau, mau_vien=mv, mau_bong=mb,
                font=font, co_chu=co, dam=dam, in_hoa=hoa, nghieng=ng, vi_tri=vt, het=het)

# Thư viện kiểu chữ: mỗi kiểu = 1 hiệu ứng chữ + viền + màu + font (cỡ chữ chỉ dùng 4.5 / 6 / 7 / 8)
MAU_CO_SAN = {
    'Trắng điện ảnh': _p('mo', 'mem', '#FFFFFF', font='RSP Modern Bold', dam=False, co=8.0),
    'Cuộn 3 dòng trắng': _p('mo', 'mem', '#FFFFFF', font='RSP Modern Bold', dam=False, bc='cuon', giong='sang', vt='giua', co=8.0),
    'Cuộn 3 dòng vàng': _p('mo', 'mem', '#FFD400', font='RSP Modern Bold', dam=False, bc='cuon', giong='quet', vt='giua', co=8.0),
    '2 dòng sáng từng từ': _p('mo', 'mem', '#FFD400', font='RSP Modern Bold', dam=False, bc='hai', giong='sang', co=8.0),
    '2 dòng trắng nhẹ': _p('mo', 'mem', '#FFFFFF', font='RSP Modern', dam=False, bc='hai', co=8.0),
    'Karaoke so le xanh': _p('mo', 'vien', '#22D3EE', mv='#0B1E3A', font='RSP Modern Bold', dam=False, bc='sole', giong='quet', co=8.0),
    'Quét vàng từng câu': _p('mo', 'mem', '#FFD400', font='RSP Modern Bold', dam=False, giong='quet', co=8.0),
    'Hiện từng từ': _p('ngay', 'mem', '#FFFFFF', font='RSP Modern Bold', dam=False, giong='hien', vt='giua', co=8.0),
    'Tình ca nghiêng': _p('mo', 'mem', '#FFE4EC', font='RSP Serif Italic', dam=False, co=8.0),
    'Tình ca 2 dòng hồng': _p('mo', 'mem', '#FF9FC2', font='RSP Serif Italic', dam=False, bc='hai', giong='quet', co=8.0),
    'Oldies vàng kem': _p('mo', 'mem', '#FDE6B0', font='RSP Serif Italic', dam=False, giong='sang', co=8.0),
    'Poster IN HOA': _p('phongto', 'mem', '#FFFFFF', font='RSP Poster', dam=False, hoa=True, vt='giua', giong='sang', co=10.0),
    'Neon cuộn hồng': _p('mo', 'neon', '#FF4D8D', mv='#FF2D95', font='RSP Modern Bold', dam=False, bc='cuon', giong='sang', vt='giua', co=8.0),
    'Mờ dần trắng': _p('mo', 'bong', '#FFFFFF', font='Segoe UI'),
    'Mờ dần vàng viền': _p('mo', 'vien', '#FFD400'),
    'Chữ rỗng xanh ngọc': _p('mo', 'rong', '#22D3EE', mv='#22D3EE', font='Segoe UI', co=7.0),
    'Hiện ngay nền hộp': _p('ngay', 'hop', '#FFFFFF', mv='#000000', font='Segoe UI', dam=False),
    'Hát xong biến mất (neon vàng)': _p('ngay', 'neon', '#FFD400', mv='#FFB000', font='Segoe UI', co=7.0, het='cau'),
    'Trượt lên trắng': _p('len', 'bong', '#FFFFFF', font='Segoe UI'),
    'Trượt xuống hồng': _p('xuong', 'vien_day', '#FF4D8D', mv='#FFFFFF', font='Trebuchet MS', co=7.0),
    'Trượt trái cam': _p('trai', 'vien_day', '#FF8A00', mv='#FFFFFF', font='Verdana'),
    'Trượt phải tím': _p('phai', 'vien', '#A78BFA', mv='#FFFFFF', font='Trebuchet MS', co=7.0, vt='giua'),
    'Phóng to vàng': _p('phongto', 'vien', '#FFD400', co=7.0),
    'Thu nhỏ vào 3D vàng': _p('thunho', '3d', '#FFD400', mv='#B45309', mb='#7C2D12', font='Arial Black', dam=False, co=7.0),
    'Nảy lò xo vàng': _p('nay', 'vien', '#FFD400', font='Trebuchet MS', co=7.0),
    'Nảy hồng viền trắng': _p('nay', 'vien_day', '#FF4D8D', mv='#FFFFFF', font='Comic Sans MS', co=7.0),
    'Từ nhòe thành nét': _p('nhoe', 'bong', '#FFFFFF', font='Georgia', dam=False, co=8.0, vt='giua'),
    'Lật 3D xanh ngọc': _p('lat3d', '3d', '#22D3EE', mv='#FFFFFF', mb='#0E7490', font='Arial Black', dam=False, co=7.0),
    'Xoay nghiêng hồng 3D': _p('xoay', '3d', '#FF4D8D', mv='#FFFFFF', mb='#9D174D', font='Arial Black', dam=False, co=7.0),
    'Rung giật đỏ': _p('rung', 'vien_day', '#FF3B3B', mv='#FFFFFF', font='Impact', dam=False, hoa=True, co=8.0),
    'Chớp neon hồng': _p('chop', 'neon', '#FF4D8D', mv='#FF4D8D', font='Segoe UI', co=7.0),
    'Chớp neon xanh ngọc': _p('chop', 'neon', '#22D3EE', mv='#22D3EE', font='Segoe UI', co=7.0),
    'Chớp trắng về vàng': _p('chopmau', 'vien', '#FFD400'),
    'Giãn chữ điện ảnh': _p('gianchu', 'bong', '#FFFFFF', font='Georgia', dam=False),
    'Quét hiện điện ảnh': _p('quet', 'bong', '#FFFFFF', font='Segoe UI'),
    'Mở màn từ giữa': _p('moman', 'vien', '#FFD400', vt='giua'),
    'Viết tay mềm': _p('viethay', 'bong', '#FFFFFF', font='Segoe Script', dam=False, co=7.0),
    'Gõ chữ CapCut': _p('gochu', 'vien', '#FFD400'),
    'Máy đánh chữ cổ': _p('maychu', 'bong', '#FFFFFF', font='Consolas', dam=False),
    'Domino xanh lá': _p('domino', 'vien', '#4ADE80', font='Segoe UI', co=7.0),
    'Sóng ký tự xanh ngọc': _p('songkt', 'bong', '#22D3EE', font='Segoe UI', co=7.0, vt='giua'),
    'Bay tản rồi ráp': _p('baytan', 'vien', '#A78BFA', mv='#FFFFFF', co=7.0),
    'Thở neon tím': _p('tho', 'neon', '#A78BFA', mv='#A78BFA', font='Segoe UI', co=7.0),
    'Nhún nhảy xanh dương': _p('nhun', 'vien_day', '#3B82F6', mv='#FFFFFF'),
    'Đung đưa nghiêng vàng': _p('dungdua', 'bong', '#FFD400', font='Georgia', dam=False, ng=True),
    'Bay lên tan': _p('baylen', 'bong', '#FFFFFF', font='Segoe UI'),
    'Cuộn dẹp lên': _p('cuonlen', 'vien', '#FFD400'),
    'Phản chiếu mặt nước': _p('phanchieu', 'bong', '#FFFFFF', font='Georgia', dam=False, vt='giua'),
}

FONT_GOI_Y = ['Arial', 'Segoe UI', 'Tahoma', 'Verdana', 'Trebuchet MS', 'Times New Roman', 'Georgia', 'Calibri', 'Cambria',
              'Candara', 'Corbel', 'Constantia', 'Comic Sans MS', 'Palatino Linotype', 'Century Gothic', 'Franklin Gothic Medium',
              'Lucida Sans Unicode', 'Arial Black', 'Bahnschrift', 'Segoe Print', 'Segoe Script', 'Ink Free', 'Gabriola',
              'Sitka Text', 'Nirmala UI', 'Microsoft Sans Serif', 'Courier New', 'Consolas']
_FONT_CUSTOM = set()
_RE_STYLE_END = re.compile(r'\s+(Bold Italic|Bold Oblique|Bold|Italic|Oblique|Regular)$', re.I)
_FONT_LOAI = ('symbol', 'wingdings', 'webdings', 'emoji', 'marlett', 'holo', 'mt extra', 'icons', 'mdl2', 'dingbats', 'bookshelf', 'segoe fluent')

def _ds_font_he_thong():
    # Đọc danh sách font đã cài trên Windows từ registry
    ten = set()
    if os.name != 'nt':
        return ten
    try:
        import winreg
    except Exception:
        return ten
    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            key = winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts")
        except OSError:
            continue
        i = 0
        while True:
            try:
                name = winreg.EnumValue(key, i)[0]
            except OSError:
                break
            i += 1
            name = re.sub(r'\s*\([^)]*\)\s*$', '', name).strip()
            for part in name.split(' & '):
                part = part.strip()
                for _ in range(2):
                    part = _RE_STYLE_END.sub('', part)
                if part and not any(x in part.lower() for x in _FONT_LOAI):
                    ten.add(part)
    return ten

def _ten_font_file(path):
    # Đọc tên họ font (nameID 1) trong file .ttf/.otf/.ttc
    import struct
    try:
        with open(path, 'rb') as f:
            d = f.read()
        off = 0
        if d[:4] == b'ttcf':
            off = struct.unpack('>I', d[12:16])[0]
        num = struct.unpack('>H', d[off + 4:off + 6])[0]
        for i in range(num):
            rec = off + 12 + i * 16
            if d[rec:rec + 4] == b'name':
                o, _l = struct.unpack('>II', d[rec + 8:rec + 16])
                cnt, so = struct.unpack('>HH', d[o + 2:o + 6])
                best = ''
                for j in range(cnt):
                    r = o + 6 + j * 12
                    pid, eid, lid, nid, ln, st = struct.unpack('>HHHHHH', d[r:r + 12])
                    if nid != 1:
                        continue
                    raw = d[o + so + st:o + so + st + ln]
                    txt = raw.decode('utf-16-be', errors='ignore') if pid in (0, 3) else raw.decode('latin-1', errors='ignore')
                    if txt.strip():
                        if pid == 3:
                            return txt.strip()
                        best = best or txt.strip()
                return best
    except Exception:
        pass
    return ''

def lay_ds_font():
    # Trả về {tên font: nhãn hiển thị}: font riêng (thả vào Render_Workspace/Fonts) -> font gợi ý đã cài -> các font còn lại
    custom = {}
    try:
        bung_font_nhung()
        for n in sorted(os.listdir(FONTS_DIR)):
            if n.lower().endswith(('.ttf', '.otf', '.ttc')):
                ten = _ten_font_file(os.path.join(FONTS_DIR, n))
                if ten:
                    custom[ten] = os.path.join(FONTS_DIR, n)
    except Exception:
        pass
    _FONT_CUSTOM.clear()
    _FONT_CUSTOM.update(custom.keys()); _FONT_FILE.clear(); _FONT_FILE.update(custom); _FONT_DO.clear()
    he_thong = _ds_font_he_thong()
    goi_y = [f for f in FONT_GOI_Y if f in he_thong] if he_thong else list(FONT_GOI_Y)
    con_lai = sorted(he_thong - set(goi_y) - set(custom), key=lambda s: s.lower())
    ds = list(dict.fromkeys(list(custom) + goi_y + con_lai))
    if 'Arial' not in ds:
        ds.insert(0, 'Arial')
    return {n: (n + '  (font riêng)' if n in custom else n) for n in ds}

def chon_fontsdir(font):
    if font and font in _FONT_CUSTOM:
        return os.path.abspath(FONTS_DIR)
    if os.name == 'nt':
        return os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'Fonts')
    return ''

def _vf_ass(ass_name, fontsdir=''):
    vf = f"ass=filename={ass_name}"
    if fontsdir:
        fd = fontsdir.replace('\\', '/').replace(':', '\\:')
        vf += f":fontsdir='{fd}'"
    return vf

def _ass_mau(hex_, a='00'):
    h = hex_.lstrip('#')
    return f"&H{a}{h[4:6]}{h[2:4]}{h[0:2]}".upper()

def _ass_c(hex_):
    h = hex_.lstrip('#')
    return f"&H{h[4:6]}{h[2:4]}{h[0:2]}&".upper()

def _ass_time(t):
    cs = int(round(max(0.0, t) * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, c = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"

CAU_DAI = {
    'thunho': 'Luôn 1 dòng: tự thu nhỏ chữ cho vừa (quá dài thì tách nhiều lần hiện, vẫn 1 dòng)',
    'chia': 'Cho phép xuống 2-3 dòng cân bằng (còn dài thì thu nhỏ chữ)',
    'tach': 'Tách câu dài thành nhiều lần hiện nối tiếp nhau',
    'cu': 'Như cũ (để trình phụ đề tự xuống dòng)',
}
_FONT_RONG = (('arial black', 1.22), ('impact', 0.88), ('courier', 1.12), ('consolas', 1.0), ('verdana', 1.15), ('comic', 1.1),
              ('georgia', 1.06), ('century gothic', 1.15), ('times', 0.95), ('calibri', 0.92), ('cambria', 0.98), ('bahnschrift', 0.92),
              ('ink free', 0.95), ('segoe print', 1.05))

def _rong_ky_tu(ch):
    """Bề rộng ước lượng của 1 ký tự (đơn vị: em). Hơi dư một chút cho an toàn."""
    if ch == ' ':
        return 0.28
    o = ord(ch)
    if _la_cjk(ch) or 0xAC00 <= o <= 0xD7AF or 0xFF00 <= o <= 0xFFEF:
        return 1.0
    if ch in "ilj.,;:!'|`":
        return 0.27
    if ch in 'tfrI1()[]-"':
        return 0.36
    if ch in 'mwMW@':
        return 0.88
    if ch.isupper():
        return 0.66
    if ch.isdigit():
        return 0.56
    return 0.54

def uoc_luong_rong(text, size, font, dam):
    that = _do_rong_that(text, size, font)
    if that is not None: return that * (1.06 if dam else 1.0)
    he = 1.05
    f = (font or '').lower()
    for k, v in _FONT_RONG:
        if k in f:
            he = v
            break
    return sum(_rong_ky_tu(c) for c in text) * size * he * (1.05 if dam else 1.0)

def _chia_k_dong(W, n, k):
    """Chia n từ thành k đoạn liên tiếp sao cho đoạn rộng nhất nhỏ nhất, các đoạn đều nhau nhất có thể. Trả về (vị trí cắt, độ rộng lớn nhất)."""
    INF = (float('inf'), float('inf'))
    dp = [[INF] * (n + 1) for _ in range(k + 1)]
    cut = [[0] * (n + 1) for _ in range(k + 1)]
    dp[0][0] = (0.0, 0.0)
    for j in range(1, k + 1):
        for i in range(j, n + 1):
            for t in range(j - 1, i):
                pr = dp[j - 1][t]
                if pr[0] == float('inf'):
                    continue
                wd = W(t, i)
                cand = (max(pr[0], wd), pr[1] + wd * wd)
                if cand < dp[j][i]:
                    dp[j][i] = cand
                    cut[j][i] = t
    pos, i = [], n
    for j in range(k, 0, -1):
        i = cut[j][i]
        pos.append(i)
    return sorted(p for p in pos if p > 0), dp[k][n][0]

def _xep_cau(words, mode, avail, size, font, dam, hoa, max_chu=0):
    """Xử lý câu dài: trả về list các phần cần hiện, mỗi phần {words, cuts (ngắt dòng sau từ thứ k), scale (hệ số thu nhỏ chữ)}."""
    n = len(words)
    nguyen = {'words': words, 'cuts': set(), 'scale': 1.0}
    if n == 0 or (mode == 'cu' and not max_chu):
        return [nguyen]
    toks = [(t[2].upper() if hoa else t[2]) for t in words]
    sp = uoc_luong_rong(' ', size, font, dam)
    pw, pg = [0.0], [0.0]
    for k in range(n):
        pw.append(pw[-1] + uoc_luong_rong(toks[k], size, font, dam))
    for k in range(n - 1):
        a, b = toks[k], toks[k + 1]
        pg.append(pg[-1] + (0.0 if (a and b and _la_cjk(a[-1]) and _la_cjk(b[0])) else sp))
    def W(i, j):
        return (pw[j] - pw[i]) + (pg[j - 1] - pg[i])
    full = W(0, n)
    if max_chu and max_chu >= 1 and n > max_chu:
        # người dùng chọn số từ tối đa mỗi dòng: chia đều số từ giữa các dòng, không bao giờ cắt giữa 1 từ (vd 11 từ, tối đa 6 -> 6 + 5)
        k = int(math.ceil(n / float(max_chu)))
        bien_c = [int(round(n * q / float(k))) for q in range(k + 1)]
        if mode == 'tach':            # mỗi phần hiện lần lượt, mỗi phần tối đa max_chu từ
            out = []
            for a, b in zip(bien_c[:-1], bien_c[1:]):
                wd = W(a, b)
                out.append({'words': words[a:b], 'cuts': set(), 'scale': max(0.5, min(1.0, avail / wd)) if wd > 0 else 1.0})
            return out
        mw = max(W(a, b) for a, b in zip(bien_c[:-1], bien_c[1:]))
        return [{'words': words, 'cuts': set(b - 1 for b in bien_c[1:-1]), 'scale': max(0.5, min(1.0, avail / mw)) if mw > 0 else 1.0}]
    if mode == 'cu' or full <= avail:
        return [nguyen]
    if mode == 'thunho':
        sc = avail / full
        if sc >= 0.6:
            return [{'words': words, 'cuts': set(), 'scale': sc}]
        mode = 'tach'                      # thu nhỏ quá nhiều thì đọc không nổi -> tách thành nhiều lần hiện, mỗi lần vẫn 1 dòng
    if mode == 'chia':
        kmax = min(3, n)
        for k in range(2, kmax + 1):
            pos, mw = _chia_k_dong(W, n, k)
            if mw <= avail:
                return [{'words': words, 'cuts': set(p - 1 for p in pos), 'scale': 1.0}]
        pos, mw = _chia_k_dong(W, n, kmax)
        return [{'words': words, 'cuts': set(p - 1 for p in pos), 'scale': max(0.5, avail / mw) if mw > 0 else 1.0}]
    # 'tach': mỗi phần vừa đúng 1 dòng, hiện lần lượt theo nhịp hát
    m = min(n, max(2, int(math.ceil(full / avail * 1.1))))
    while True:
        pos, mw = _chia_k_dong(W, n, m)
        if mw <= avail or m >= n:
            break
        m += 1
    bien = [0] + pos + [n]
    out = []
    for a, b in zip(bien[:-1], bien[1:]):
        wd = W(a, b)
        out.append({'words': words[a:b], 'cuts': set(), 'scale': max(0.5, min(1.0, avail / wd)) if wd > 0 else 1.0})
    return out

def _ky_tu_tags(plain, mode):
    # Hiệu ứng theo từng KÝ TỰ theo nhịp ĐỀU (không bám giọng hát, không tô màu): gõ chữ, domino, sóng...
    # plain có thể chứa '\N' (ngắt dòng) — giữ nguyên các điểm ngắt.
    rows = plain.split('\\N')
    n_tong = max(1, sum(len(r) for r in rows))
    out_rows, idx = [], 0
    for r in rows:
        parts = []
        for ch in r:
            if mode == 'gochu':
                step = max(16, min(55, int(850 / n_tong)))
                a = idx * step
                tg = '{\\alpha&HFF&\\t(%d,%d,\\alpha&H00&)}' % (a, a + 30)
            elif mode == 'maychu':
                step = max(20, min(65, int(950 / n_tong)))
                a = idx * step
                tg = '{\\alpha&HFF&\\frz%d\\t(%d,%d,\\alpha&H00&\\frz0)}' % (358 if idx % 2 else 2, a, a + 30)
            elif mode == 'domino':
                a = idx * 40
                tg = '{\\alpha&HFF&\\fscy12\\t(%d,%d,\\alpha&H00&\\fscy100)}' % (a, a + 170)
            elif mode == 'domino2':
                a = idx * 40
                tg = '{\\alpha&HFF&\\frz345\\t(%d,%d,\\alpha&H00&\\frz360)}' % (a, a + 190)
            elif mode == 'songkt':
                a = idx * 45
                tg = '{\\t(%d,%d,\\fscy114)\\t(%d,%d,\\fscy100)}' % (a, a + 170, a + 170, a + 340)
            elif mode == 'baytan':
                ang = ((idx * 47) % 50) - 25
                a = idx * 28
                tg = '{\\alpha&HFF&\\fscx165\\fscy165\\frz%d\\t(%d,%d,\\alpha&H00&\\fscx100\\fscy100\\frz0)}' % (ang, a, a + 210)
            else:
                tg = ''
            parts.append(tg + ch)
            idx += 1
        out_rows.append(''.join(parts))
    return '\\N'.join(out_rows)

def tao_ass(all_lines, cfg, w, h, ass_path):
    # --- lệch nhịp: dương (+) = lời chạy chậm lại, âm (-) = lời chạy sớm lên ---
    tre = float(cfg.get('lech', 0.0) or 0.0)
    if tre:
        moi = []
        for L in all_lines:
            nl = []
            for ws, we, tx in L:
                s2 = max(0.0, ws + tre)
                nl.append([s2, max(s2 + 0.05, we + tre), tx])
            moi.append(nl)
        all_lines = moi

    size = max(16, int(h * float(cfg.get('co_chu', 6.0)) / 100.0))
    hl = (cfg.get('mau') or '#FFD400').upper()
    chua = (cfg.get('mau_chua') or '#FFFFFF').upper()
    if chua == hl:
        chua = '#FFFFFF' if hl != '#FFFFFF' else '#B8B8B8'
    het = cfg.get('het', 'khong')            # sau khi hát xong: 'khong' = giữ đến câu sau, 'cau' = cả câu biến mất
    if het not in ('khong', 'cau'):
        het = 'khong'
    hu = cfg.get('vao', 'mo')                # hiệu ứng chữ (xem HIEU_UNG_CHU)
    if hu not in HIEU_UNG_CHU:
        hu = 'mo'
    if hu in HIEU_UNG_RA:
        het = 'khong'                        # hiệu ứng có phần biến mất riêng sẽ lo phần cuối câu
    bo_cuc, giong = cfg.get('bo_cuc', 'cau'), cfg.get('giong', 'khong')
    if bo_cuc not in BO_CUC_LOI: bo_cuc = 'cau'
    if giong not in CHU_THEO_GIONG: giong = 'khong'
    if giong != 'khong' and hu in HIEU_UNG_KY_TU + ('chopmau', 'chop'): hu = 'mo'      # hai thứ cùng đổi màu từng chữ thì ưu tiên chạy theo giọng hát
    che_do_ky_tu = hu if hu in HIEU_UNG_KY_TU else None
    vien = cfg.get('kieu_vien', 'vien')
    hoa = bool(cfg.get('in_hoa'))
    bold = -1 if cfg.get('dam', True) else 0

    # --- kiểu viền / nền ---
    mv_raw = (cfg.get('mau_vien') or '#000000').upper()
    mb_hex = (cfg.get('mau_bong') or '#000000').upper()
    ital = -1 if cfg.get('nghieng') else 0
    bstyle, outline, shadow, out_hex, out_a, back = 1, round(size * 0.07, 1), round(size * 0.03, 1), mv_raw, '00', '&H80000000'
    blur0 = 0
    fill_hl, fill_chua = hl, chua
    if vien == 'vien_day':
        outline = round(size * 0.12, 1)
    elif vien == 'bong':
        outline, shadow, back = 0, round(size * 0.07, 1), _ass_mau(mb_hex, '50')
    elif vien in ('khong', 'mem'):
        outline, shadow = 0, 0
    elif vien == '3d':
        outline, shadow, back = round(size * 0.05, 1), round(size * 0.09, 1), _ass_mau(mb_hex, '00')
    elif vien == 'hop':
        bstyle, outline, shadow, out_a = 3, round(size * 0.22, 1), 0, '80'
    elif vien == 'neon':
        outline, shadow, blur0 = round(size * 0.08, 1), 0, max(2, round(size * 0.05))
        out_hex = hl if mv_raw in ('#000000', '#111111') else mv_raw
        fill_hl = '#FFFFFF' if hl != '#FFFFFF' else '#FFFFFF'
        fill_chua = chua if chua not in ('#FFFFFF', hl) else '#9AA0AA'
    elif vien == 'rong':
        outline, shadow = round(size * 0.05, 1), 0


    if outline and vien not in ('hop',) and fill_chua == out_hex:
        fill_chua = '#B8B8B8' if out_hex == '#FFFFFF' else '#FFFFFF'    # chữ chưa hát trùng màu viền sẽ bị chìm mất
    if outline and vien not in ('hop', 'neon') and fill_hl == out_hex:
        out_hex = '#000000' if fill_hl != '#000000' else '#FFFFFF'
    align, mv = {'duoi': (2, int(h * 0.07)), 'giua': (5, 0), 'tren': (8, int(h * 0.07))}.get(cfg.get('vi_tri', 'duoi'), (2, int(h * 0.07)))
    mx = int(w * 0.06)
    ax, ay = w // 2, {2: h - mv, 5: h // 2, 8: mv}[align]
    lyric_tuy_chinh = cfg.get('lyric_x') is not None and cfg.get('lyric_y') is not None
    if lyric_tuy_chinh:
        # Vị trí tự chỉnh: tâm dòng lời nằm ở (lyric_x %, lyric_y %) của khung hình
        align = 5
        ax = int(w * max(0.0, min(100.0, float(cfg['lyric_x']))) / 100.0)
        ay = int(h * max(0.0, min(100.0, float(cfg['lyric_y']))) / 100.0)
    font = cfg.get('font') or 'Arial'
    primary = _ass_mau(fill_hl, 'FF' if vien == 'rong' else '00')   # 'rong': ruột chữ trong suốt, chỉ còn viền
    secondary = _ass_mau(fill_hl, 'FF' if vien == 'rong' else '00')
    outc = _ass_mau(out_hex, out_a)

    head = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {w}\nPlayResY: {h}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, "
        "StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Lyric,{font},{size},{primary},{secondary},{outc},{back},{bold},{ital},0,0,100,100,0,0,{bstyle},{outline},{shadow},{align},{mx},{mx},{mv},1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    # CHỈ hiện chữ khi đang hát: không hiện trước lúc hát (LEAD = 0), hát xong tắt sau TAIL giây.
    # NOI_LIEN: quãng nghỉ giữa 2 câu <= số giây này coi như hát liền mạch -> giữ câu đến khi câu sau vào (khỏi chớp tắt);
    # nghỉ lâu hơn (nhạc dạo, đoạn không lời) -> tắt chữ ngay sau TAIL, không giữ chữ suốt lúc nhạc dạo.
    try: LEAD = max(0.0, float(cfg.get('lead', 0.0) or 0.0))
    except Exception: LEAD = 0.0
    TAIL, NOI_LIEN = 0.9, 2.2
    # --- câu quá dài: chia dòng / thu nhỏ / tách thành nhiều lần hiện, để không tràn khỏi khung hay đè lên logo, khung ---
    mode_cd, max_chu_ = cfg.get('cau_dai', 'thunho'), int(cfg.get('max_chu', 0) or 0)
    if mode_cd not in CAU_DAI:
        mode_cd = 'chia'
    if bo_cuc != 'cau': mode_cd = 'tach' if max_chu_ else 'thunho'      # nhiều câu cùng hiện -> mỗi câu đúng 1 dòng
    try: pct_rong = float(cfg.get('max_rong', 85))
    except Exception: pct_rong = 85.0
    avail = w * max(30.0, min(100.0, pct_rong)) / 100.0
    if lyric_tuy_chinh:
        avail = min(avail, 2.0 * min(ax, w - ax) - 8)      # lời đặt lệch về mép nào thì chỉ được rộng tới mép đó
    avail -= 2.0 * (outline + shadow) + size * 0.15
    avail = max(avail, w * 0.2)
    try: max_chu = max(0, int(cfg.get('max_chu', 0) or 0))
    except Exception: max_chu = 0
    items = []
    # Một cỡ chữ CHUNG cho cả video: thu vừa đủ để hầu hết các câu nằm gọn 1 dòng (video dọc khỏi bị cắt vụn từng 2-3 từ)
    chung = 1.0
    if mode_cd == 'thunho' and (bo_cuc != 'cau' or vien == 'mem') and not max_chu:
        dai = sorted(uoc_luong_rong(noi_chu(L).upper() if hoa else noi_chu(L), size, font, bool(bold)) for L in all_lines if L)
        if dai: chung = max(.4, min(1.0, avail / max(1.0, dai[int(len(dai) * .9 - .01)])))
    for L in sorted(all_lines, key=lambda L: L[0][0]):
        items.extend(_xep_cau(L, mode_cd, avail, size * chung, font, bool(bold), hoa, max_chu))
    for it in items: it['scale'] *= chung
    lines = [it['words'] for it in items]

    mau_hat, mem = _ass_c(fill_hl), vien == 'mem'
    trang_ = fill_hl.upper() in ('#FFFFFF', '#FFE4EC', '#FDE6B0')
    mau_cho, a_cho = _ass_c(fill_hl if trang_ else fill_chua), ('74' if trang_ else '28')
    if vien == 'rong': a_cho = 'FF'
    dau_quet = f'\\2c{mau_cho}\\2a&H{a_cho}&\\1c{mau_hat}\\1a&H00&'
    if bo_cuc != 'cau':
        cach = size * chung * 1.3
        yd = {2: h - mv - size * .6 - cach * (1 if bo_cuc in ('hai', 'cuon') else .5), 8: mv + size * .6 + cach * (1 if bo_cuc == 'cuon' else (.5 if bo_cuc == 'sole' else 0)), 5: ay if lyric_tuy_chinh else (h - cach) / 2 if bo_cuc == 'hai' else h / 2}[align]
        out = _ass_nhieu_dong(items, dict(bo_cuc=bo_cuc, giong=giong, w=w, h=h, size=size, chung=chung, lead=LEAD, hoa=hoa, vien=vien, mem=mem, x=ax, y=yd, rong=avail, blur=f'\\blur{blur0}' if blur0 else '',
                                          mau_hat=mau_hat, mau_cho=mau_cho, a_cho=a_cho, dau_quet=dau_quet, a_vien=out_a))
        with open(ass_path, 'w', encoding='utf-8-sig') as f:
            f.write(head + "\n".join(out) + "\n")
        return len(items)
    out, prev_end, n = [], 0.0, len(lines)
    for i, words in enumerate(lines):
        it = items[i]
        fs, le = words[0][0], words[-1][1]
        nxt_fs = lines[i + 1][0][0] if i + 1 < n else None
        # Giữ câu đang hát hiện cho tới khi câu sau sắp vào (không chớp tắt giữa 2 câu); chỉ ẩn khi có đoạn nghỉ/nhạc dài
        if nxt_fs is None:
            end = le + TAIL
        elif nxt_fs - le <= NOI_LIEN:
            end = min(max(le + TAIL, nxt_fs - LEAD), nxt_fs)
        else:
            end = le + TAIL
        end = max(end, fs + 0.3)
        if het == 'cau':          # hát xong là biến mất, không giữ chữ chờ câu sau
            end = min(max(le + 0.6, fs + 0.3), nxt_fs if nxt_fs is not None else 1e9)
        if hu in HIEU_UNG_RA:     # có hiệu ứng biến mất riêng: hát xong là diễn hiệu ứng rồi ẩn
            end = min(max(le + 0.55, fs + 0.3), nxt_fs if nxt_fs is not None else 1e9)
        start = max(prev_end, fs - LEAD)
        if end - start < 0.2:
            # không bỏ câu: giữ nguyên mốc bắt đầu của chính câu này, hiện tối thiểu 0.3s (chồng nhẹ lên câu trước còn hơn mất lời)
            start = max(0.0, fs - LEAD)
            end = max(end, start + 0.3)
        prev_end = end

        # --- hình học của dòng chữ (tâm câu) cho các hiệu ứng cần toạ độ tuyệt đối ---
        dur_ms = int(round((end - start) * 1000))
        cao_dong = (len(it['cuts']) + 1) * size * 1.25 * it['scale']
        if lyric_tuy_chinh:
            cx, cy = ax, ay
        elif align == 2:
            cx, cy = ax, int(h - mv - cao_dong / 2)
        elif align == 8:
            cx, cy = ax, int(mv + cao_dong / 2)
        else:
            cx, cy = ax, h // 2
        can_pos = lyric_tuy_chinh or hu == 'phanchieu'
        mx_, my_ = (cx, cy) if can_pos else (ax, ay)

        # --- hiệu ứng chữ của cả câu (vào + đang hiện + ra) ---
        hd = ''
        if blur0:
            hd += '\\blur' + str(blur0)
        if hu == 'mo':
            hd += '\\fad(170,220)'
        elif hu == 'ngay':
            pass
        elif hu in ('len', 'xuong', 'trai', 'phai'):
            dy, dx = int(h * 0.05), int(w * 0.06)
            x1, y1 = mx_, my_
            if hu == 'len':
                y1 = my_ + dy
            elif hu == 'xuong':
                y1 = my_ - dy
            elif hu == 'trai':
                x1 = mx_ - dx
            else:
                x1 = mx_ + dx
            hd += f'\\fad(120,250)\\move({x1},{y1},{mx_},{my_},0,320)'
        elif hu == 'phongto':
            hd += '\\fad(120,250)\\fscx70\\fscy70\\t(0,300,\\fscx100\\fscy100)'
        elif hu == 'thunho':
            hd += '\\fad(120,250)\\fscx140\\fscy140\\t(0,300,\\fscx100\\fscy100)'
        elif hu == 'nay':
            hd += f'\\fad(90,250)\\move({mx_},{my_ + int(h * 0.07)},{mx_},{my_},0,300)\\fscx96\\fscy96\\t(0,180,\\fscx106\\fscy106)\\t(180,320,\\fscx97\\fscy97)\\t(320,430,\\fscx100\\fscy100)'
        elif hu == 'nhoe':
            hd += '\\fad(100,250)\\blur14\\t(0,350,\\blur' + str(blur0) + ')'
        elif hu == 'lat3d':
            hd += '\\fad(90,250)\\fry-78\\t(0,380,\\fry0)'
        elif hu == 'xoay':
            hd += '\\fad(110,250)\\frz350\\t(0,340,\\frz360)'
        elif hu == 'rung':
            hd += '\\fad(80,250)\\frz358\\t(0,55,\\frz2)\\t(55,110,\\frz359)\\t(110,165,\\frz1)\\t(165,230,\\frz360)'
        elif hu == 'chop':
            hd += '\\fad(0,250)\\alpha&HFF&'
            for k_c, t_c in enumerate((0, 70, 130, 190, 250, 320, 380)):      # tắt-sáng xen kẽ rồi sáng hẳn
                hd += '\\t(%d,%d,\\alpha&H%s&)' % (t_c, t_c + 1, '00' if k_c % 2 == 0 else 'FF')
        elif hu == 'chopmau':
            hd += '\\fad(80,250)\\1c' + _ass_c('#FFFFFF') + '\\t(0,450,\\1c' + _ass_c(fill_hl) + ')'
        elif hu == 'gianchu':
            hd += '\\fad(120,250)\\fsp' + str(max(2, int(size * 0.38))) + '\\t(0,520,\\fsp0)'
        elif hu == 'quet':
            hd += '\\clip(0,0,0,%d)\\t(0,450,\\clip(0,0,%d,%d))\\fad(60,250)' % (h, w, h)
        elif hu == 'moman':
            hd += '\\clip(%d,0,%d,%d)\\t(0,520,\\clip(0,0,%d,%d))\\fad(60,250)' % (w // 2, w // 2, h, w, h)
        elif hu == 'viethay':
            hd += '\\clip(0,0,0,%d)\\t(0,750,\\clip(0,0,%d,%d))\\fad(60,250)\\frz358\\t(0,500,\\frz360)' % (h, w, h)
        elif hu in HIEU_UNG_KY_TU:
            hd += '\\fad(0,250)'          # từng ký tự tự diễn trong _ky_tu_tags; cả câu chỉ mờ đi lúc ra
        elif hu == 'tho':
            hd += '\\fad(200,250)'
            t_n, dem = 500, 0
            while t_n + 1200 <= dur_ms and dem < 10:
                hd += '\\t(%d,%d,\\fscx103\\fscy103)\\t(%d,%d,\\fscx100\\fscy100)' % (t_n, t_n + 600, t_n + 600, t_n + 1200)
                t_n += 1200
                dem += 1
        elif hu == 'nhun':
            hd += '\\fad(120,250)'
            t_n, dem = 300, 0
            while t_n + 500 <= dur_ms and dem < 16:
                hd += '\\t(%d,%d,\\fscx103\\fscy97)\\t(%d,%d,\\fscx98\\fscy103)' % (t_n, t_n + 250, t_n + 250, t_n + 500)
                t_n += 500
                dem += 1
        elif hu == 'dungdua':
            hd += '\\fad(150,250)'
            t_n, dem = 450, 0
            while t_n + 1600 <= dur_ms and dem < 6:
                hd += '\\t(%d,%d,\\frz1.5)\\t(%d,%d,\\frz358.5)' % (t_n, t_n + 800, t_n + 800, t_n + 1600)
                t_n += 1600
                dem += 1
            if dem:
                hd += '\\t(%d,%d,\\frz0)' % (t_n, min(dur_ms, t_n + 300))
        elif hu in HIEU_UNG_RA:
            x0 = max(0, dur_ms - 460)
            hd += '\\fad(200,0)'
            if hu == 'baylen':
                hd += '\\t(%d,%d,\\fscx95\\fscy114\\alpha&HFF&)' % (x0, dur_ms)
            else:
                hd += '\\t(%d,%d,\\fscy8\\alpha&HFF&)' % (x0, dur_ms)
        elif hu == 'phanchieu':
            hd += '\\fad(200,250)'

        if het == 'cau':
            hd = re.sub(r'\\fad\([^)]*\)', '', hd) + '\\fad(%d,300)' % (0 if hu == 'ngay' else 150)
        if can_pos:
            hd = '\\an5' + hd
            if hu not in HIEU_UNG_DI_CHUYEN:
                hd += f'\\pos({cx},{cy})'

        if it['scale'] < 0.999:
            hd += '\\fs' + str(max(8, int(size * it['scale'])))
        txt = []
        for k, (ws, we, tx) in enumerate(words):
            tx = tx.replace('{', '(').replace('}', ')').replace('\\', '')
            if hoa:
                tx = tx.upper()
            if not tx:
                continue
            nxt_tx = words[k + 1][2] if k + 1 < len(words) else ''
            sep = '' if (nxt_tx == '' or (_la_cjk(tx[-1]) and _la_cjk(nxt_tx[0]))) else ' '
            if k in it['cuts']:
                sep = '\\N'        # ngắt xuống dòng ở đây
            txt.append(tx + sep)
        if not txt:
            continue
        plain = ''.join(txt)
        noi_dung = _ky_tu_tags(plain, che_do_ky_tu) if che_do_ky_tu else plain
        nen_mem = noi_dung
        if giong != 'khong':
            noi_dung = ('{' + dau_quet + '}' if giong == 'quet' else '') + _chu_theo_giong(words, it['cuts'], hoa, start, giong, mau_hat, mau_cho, a_cho)
            if giong == 'hien': nen_mem = _chu_theo_giong(words, it['cuts'], hoa, start, giong, mau_hat, mau_cho, a_cho, '58')
        t0s, t1s = _ass_time(start), _ass_time(end)
        if hu == 'phanchieu' and align != 8:
            ry = int(min(h - 8, cy + cao_dong + 4))
            fsr = f"\\fs{max(8, int(size * it['scale']))}" if it['scale'] < 0.999 else ''
            out.append(f"Dialogue: 0,{t0s},{t1s},Lyric,,0,0,0,,{{\\an5\\pos({cx},{ry})\\frx180\\blur3\\fad(200,250)\\alpha&H8C&{fsr}}}{plain}")
        if mem:
            out.append(f"Dialogue: 0,{t0s},{t1s},Lyric,,0,0,0,,{{{hd}{_bong_mem(size * it['scale'])}}}" + nen_mem)
        out.append(f"Dialogue: 1,{t0s},{t1s},Lyric,,0,0,0,," + ('{' + hd + '}' if hd else '') + noi_dung)
    with open(ass_path, 'w', encoding='utf-8-sig') as f:
        f.write(head + "\n".join(out) + "\n")
    return len(out)

def tao_loi_cho_du_an(ds_bai, cfg, w, h, ass_path, nhan, on_status=None):
    """Gom lời từng bài, dời đúng vị trí bài đó trong track nhạc đã ghép, rồi ghi ASS. Trả về số dòng lời."""
    all_lines, offset, cache_loi, tong = [], 0.0, {}, max(1, len(ds_bai))
    so_bai_co_loi = 0
    for i, song in enumerate(ds_bai):
        dur = do_dai_chinh_xac(song)
        if i == 0: t_bd, moi_xong = time.time(), 0
        con = f" (còn khoảng {int((time.time() - t_bd) / moi_xong * len({x for x in ds_bai[i:] if x not in cache_loi}) / 60) + 1} phút)" if moi_xong else ''
        _LOI_TIEN_DO['mo_ta'] = f"[{nhan}] đang tạo lời: bài {i + 1}/{tong}{con} — {os.path.basename(song)}"
        if song not in cache_loi:
            def _pct(p, i=i):
                if on_status: on_status((i + p / 100.0) / tong * 100.0)
            try:
                cache_loi[song] = lay_loi_cho_bai(song, cfg, nhan, _pct)
            except Exception as e:
                print(f"⚠️ [{nhan}] Không lấy được lời bài '{os.path.basename(song)}': {str(e)[:200]}")
                _LOI_LY_DO['v'] = str(e)[:80]
                cache_loi[song] = None
            moi_xong += 1
        lines = cache_loi[song]
        if lines:
            so_bai_co_loi += 1
            for words in lines:
                nw = [[ws + offset, max(min(we, dur), ws + 0.05) + offset, tx] for ws, we, tx in words if ws < dur]
                if nw:
                    all_lines.append(nw)
        else:
            print(f"ℹ️ [{nhan}] Bài '{os.path.basename(song)}' không có lời -> để trống đoạn này.")
        offset += dur
        if on_status: on_status((i + 1) / tong * 100.0)
    if not all_lines:
        return 0
    n = tao_ass(all_lines, cfg, w, h, ass_path)
    print(f"🎤 [{nhan}] Đã tạo {n} dòng lời cho {so_bai_co_loi}/{len(ds_bai)} bài.")
    return n

# =========================================================================
# DỰNG SONG SONG: chia video thành nhiều khúc, dựng cùng lúc rồi nối lại (không nén lại lần nữa)
# Từng khúc vẫn tính theo giờ của cả video nên sóng, lời, khung, nhịp khớp y như dựng 1 lượt.
# =========================================================================
_SO_DANG_GHEP, _KHOA_GHEP, _NVENC = [0], threading.Lock(), {'ok': None}

def _ram_trong_gb():
    try:
        if os.name == 'nt':
            import ctypes
            class M(ctypes.Structure):
                _fields_ = [('a', ctypes.c_ulong), ('b', ctypes.c_ulong)] + [(x, ctypes.c_ulonglong) for x in 'cdefghi']
            m = M(); m.a = ctypes.sizeof(M); ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)); return m.d / 2 ** 30
        return os.sysconf('SC_AVPHYS_PAGES') * os.sysconf('SC_PAGE_SIZE') / 2 ** 30
    except Exception: return 4.0

def _co_nvenc():
    """Thử nén 1 đoạn cực ngắn để biết máy có dùng được NVENC không (chỉ thử 1 lần mỗi lần mở app)."""
    if _NVENC['ok'] is None:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        try: _NVENC['ok'] = subprocess.run([FFMPEG_EXE, "-y", "-nostdin", "-f", "lavfi", "-i", "color=black:s=640x360:r=30", "-frames:v", "10", "-pix_fmt", "yuv420p", "-c:v", "h264_nvenc", "-f", "null", "-"],
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, timeout=40).returncode == 0
        except Exception: _NVENC['ok'] = False
    return _NVENC['ok']

def _so_khuc_cung_luc():
    c = os.cpu_count() or 4
    return int(max(1, min(8, c // 2, (_ram_trong_gb() - 1.0) / .6) / max(1, _SO_DANG_GHEP[0])))

def _chay_khuc(v, on_pct=None, con_song=None):
    """Dựng 1 khúc. v = dict(cmd, cwd, giay, song, i0, n). Dùng chung cho tiến trình phụ và luồng trong app."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    bom = None
    if v.get('song'):
        import numpy as np
        g = v['song']; an = dict(g['an_nho']); an.update({k: np.load(f, mmap_mode='r') for k, f in g['an_file'].items()})
        ng = NguonSong(g['cfg'], g['w'], g['h'], an, g['ds_bai'])
        def bom(f):
            try:
                for i in range(max(0, v['i0'] - 60), v['i0']): ng.ve.khung(i)      # chạy đà 2 giây cho các kiểu có quán tính (đỉnh rơi dần...)
                for q, i in enumerate(range(v['i0'], v['i0'] + v['n'] + 3)):
                    if con_song and q % 60 == 0 and not con_song(): break
                    f.write(memoryview(ng.ve.khung(i)).cast('B'))
            except (BrokenPipeError, OSError, ValueError): pass
            except Exception: ng.loi = traceback.format_exc()[-400:]
            finally:
                try: f.close()
                except Exception: pass
    rc, err = _run_ffmpeg_with_progress(v['cmd'], flags, v['giay'], on_pct, cwd=v['cwd'], bom=bom)
    if v.get('song') and ng.loi: return 1, ng.loi.encode('utf-8', 'ignore')
    return rc, err

def _tien_trinh_khuc(p):
    """Thân của tiến trình phụ '--khuc file.pkl': dựng 1 khúc, ghi tiến độ ra file. App chính tắt (hết 'nhịp tim') thì tự dừng."""
    import pickle, time
    with open(p, 'rb') as f: v = pickle.load(f)
    def ghi(ten, t):
        try:
            with open(p + ten, 'w', encoding='utf-8') as f: f.write(t)
        except Exception: pass
    def song_():
        try: return time.time() - os.path.getmtime(v['tim']) < 90
        except Exception: return False
    try: rc, err = _chay_khuc(v, lambda q: ghi('.pct', f'{q:.1f}'), song_); ghi('.err', err.decode('utf-8', 'ignore')[-1500:])
    except Exception: rc = 1; ghi('.err', traceback.format_exc()[-1500:])
    ghi('.xong', str(rc))

def _ghep_song_song(base, dong, cuoi_fc, f_loop, f_nhac, cwd, out_abs, chat_luong, tong, on_pct, nhan, song, fps, viec):
    """Trả về True nếu đã ra file. False -> bên gọi dùng cách dựng 1 lượt như trước."""
    import pickle, time
    with _KHOA_GHEP: _SO_DANG_GHEP[0] += 1
    tam, pp = os.path.join(cwd, f"khuc_{threading.get_ident()}_{int(time.time() * 1000) % 100000}"), {}
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    try:
        cung, tong = _so_khuc_cung_luc(), do_dai_chinh_xac(f_nhac) or tong
        N = int(math.ceil(tong * fps - 1e-3))
        if cung < 2 or tong < 60: return False
        os.makedirs(tam)
        # danh sách video nền có ghi độ dài từng đoạn -> ffmpeg nhảy thẳng tới giây bất kỳ, không phải giải mã lại từ đầu
        dl, ds2, dai = {}, [], 0.0
        for d in open(f_loop, encoding='utf-8'):
            m = re.match(r"file '(.+)'\s*$", d)
            if not m: continue
            f = m.group(1)
            if f not in dl: dl[f] = round(get_video_duration(f) * fps) / float(fps)
            if dl[f] <= 0: return False
            if dai > tong + 1: break
            ds2.append(f"file '{f}'\nduration {dl[f]:.6f}\n"); dai += dl[f]
        N = min(N, int(dai * fps + .5)); f_tua = os.path.join(tam, 'nen.txt')
        with open(f_tua, 'w', encoding='utf-8') as f: f.write(''.join(ds2))
        so = max(cung, min(cung * 3, int(N / fps // 45))); moc = [N * k // so for k in range(so + 1)]
        tim = os.path.join(tam, 'tim'); open(tim, 'w').close()
        goi = None
        if song:
            import numpy as np
            fl, nho = {}, {}
            for k, a in song.ve.an.items():
                if isinstance(a, np.ndarray) and a.size > 1000: fl[k] = os.path.join(tam, f'an_{k}.npy'); np.save(fl[k], a)
                else: nho[k] = a
            goi = dict(cfg=song.cfg_goc[0], w=song.cfg_goc[1], h=song.cfg_goc[2], ds_bai=song.cfg_goc[3], an_file=fl, an_nho=nho)
        gpu = _co_nvenc(); venc = ["-c:v", "h264_nvenc", "-preset", "p4", "-rc:v", "vbr", "-b:v", chat_luong] if gpu else ["-c:v", "libx264", "-preset", "superfast", "-threads", str(max(2, (os.cpu_count() or 4) // cung + 1)), "-b:v", chat_luong]
        dau = base.index('concat') - 1; duoi = base[dau + 8:]       # bỏ: -f concat -safe 0 -i <loop> -i <nhạc>
        def viec_khuc(k):
            i0, n = moc[k], moc[k + 1] - moc[k]; S = i0 / float(fps); vao, j = [], 0
            while j < len(duoi):
                if duoi[j:j + 2] == ['-f', 'rawvideo']:
                    i_ten = duoi.index('-i', j) + 1; ten = duoi[i_ten]
                    vao += (["-itsoffset", f"{S:.6f}"] if ten == 'pipe:0' else ["-ss", f"{S:.6f}", "-itsoffset", f"{S:.6f}"]) + duoi[j:i_ten + 1]; j = i_ten + 1
                else: vao.append(duoi[j]); j += 1
            fc = f"[0:v]fps={fps}:start_time=0,settb=1/{fps},setpts=N+{i0}[goc];" + ";".join(x.replace('[0:v]', '[goc]') for x in dong + [cuoi_fc.replace('[outv]', ',setpts=PTS-STARTPTS[outv]')])
            f_ra = os.path.join(tam, f'k{k:03d}.mp4')
            cmd = [FFMPEG_EXE, "-y"] + ([] if song else ["-nostdin"]) + (["-ss", f"{S - .25 / fps:.6f}"] if i0 else []) + ["-f", "concat", "-safe", "0", "-i", f_tua, "-f", "lavfi", "-t", "0.1", "-i", "anullsrc"] + vao
            cmd += ["-filter_complex", fc, "-map", "[outv]", "-an", "-frames:v", str(n), "-r", str(fps), "-pix_fmt", "yuv420p"] + venc + ["-video_track_timescale", "90000", f_ra]
            return dict(cmd=cmd, cwd=cwd, giay=n / float(fps), song=goi, i0=i0, n=n, tim=tim, ra=f_ra)
        ds = [viec_khuc(k) for k in range(so)]; pct, loi, hang, khoa = [0.0] * so, [], list(range(so)), threading.Lock(); gioi = [cung]; chay = [0]; tach = [bool(song)]
        ten = f"{'GPU (NVENC)' if gpu else 'CPU'} x{cung} luồng"
        am = {}
        def nen_nhac():
            p = os.path.join(tam, 'nhac.m4a'); am['rc'] = subprocess.run([FFMPEG_EXE, "-y", "-nostdin", "-i", f_nhac, "-vn", "-c:a", "aac", "-b:a", "192k", p], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags).returncode; am['p'] = p
        t_am = threading.Thread(target=nen_nhac, daemon=True); t_am.start()
        def mot(k):
            v = ds[k]
            if tach[0]:       # có vẽ sóng: mỗi khúc 1 tiến trình riêng để dùng được nhiều nhân CPU
                p = os.path.join(tam, f'k{k:03d}.pkl')
                for x in ('', '.pct', '.err', '.xong'):
                    if os.path.exists(p + x): os.remove(p + x)
                with open(p, 'wb') as f: pickle.dump(v, f)
                goi_ = [sys.executable] + ([] if getattr(sys, 'frozen', False) else [os.path.abspath(__file__)]) + ['--khuc', p]
                try: pr = subprocess.Popen(goi_, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags, env=dict(os.environ, RSP_KHUC='1'))
                except Exception: pr = None
                if pr:
                    pp[k] = pr; t0 = time.time()
                    while pr.poll() is None and not loi:
                        time.sleep(.4)
                        try: pct[k] = float(open(p + '.pct').read() or 0)
                        except Exception: pass
                        if pct[k] == 0 and time.time() - t0 > 90 and not os.path.exists(p + '.pct'): pr.kill(); break
                    pp.pop(k, None)
                    if loi: return 1, b''
                    try: rc = int(open(p + '.xong').read())
                    except Exception: rc = None
                    if rc is not None:
                        try: return rc, open(p + '.err', encoding='utf-8').read().encode('utf-8', 'ignore')
                        except Exception: return rc, b''
                if tach[0]: tach[0] = False; print(f"ℹ️ [{nhan}] Không mở được tiến trình phụ -> vẽ sóng ngay trong app (chậm hơn một chút).")
            return _chay_khuc(v, lambda q: pct.__setitem__(k, q), lambda: not loi)
        def tho():
            while not loi:
                with khoa:
                    if not hang or chay[0] >= gioi[0]: return
                    k = hang.pop(0); chay[0] += 1
                try: rc, err = mot(k)
                except Exception: rc, err = 1, traceback.format_exc().encode('utf-8', 'ignore')
                with khoa:
                    chay[0] -= 1
                    if rc == 0 and os.path.exists(ds[k]['ra']): pct[k] = 100.0
                    elif gioi[0] > 1 and not loi:       # card đồ họa giới hạn số luồng nén cùng lúc -> bớt luồng, làm lại khúc này sau
                        gioi[0] = max(1, min(gioi[0] - 1, max(1, chay[0]))); hang.insert(0, k); pct[k] = 0.0
                        print(f"ℹ️ [{nhan}] Khúc {k + 1} lỗi, giảm còn {gioi[0]} luồng rồi làm lại: {err.decode(errors='ignore')[-160:].strip()}")
                    else: loi.append(err.decode(errors='ignore')[-400:])
        print(f"⚡ [{nhan}] Dựng song song {so} khúc, {cung} khúc cùng lúc bằng {'GPU (NVENC)' if gpu else 'CPU (libx264)'}.")
        luong = [threading.Thread(target=tho, daemon=True) for _ in range(cung)]; t0 = time.time()
        for t in luong: t.start()
        while any(t.is_alive() for t in luong):
            time.sleep(.5); os.utime(tim, None); p_ = sum(q * v['n'] for q, v in zip(pct, ds)) / N; qua = time.time() - t0
            on_pct(ten + (f" • còn ~{int(qua * (100 - p_) / p_ // 60)}p{int(qua * (100 - p_) / p_ % 60):02d}s" if p_ > 3 and qua > 8 else ''), min(98.0, p_))
        t_am.join()
        if loi or hang or am.get('rc') != 0:
            print(f"⚠️ [{nhan}] Dựng song song lỗi -> chuyển sang dựng 1 lượt như cũ: {(loi or ['không nén được nhạc'])[0]}"); return False
        f_noi = os.path.join(tam, 'noi.txt')
        with open(f_noi, 'w', encoding='utf-8') as f: f.write(''.join("file '%s'\nduration %.6f\n" % (v['ra'].replace(chr(92), '/'), v['giay']) for v in ds))
        r = subprocess.run([FFMPEG_EXE, "-y", "-nostdin", "-f", "concat", "-safe", "0", "-i", f_noi, "-i", am['p'], "-map", "0:v", "-map", "1:a", "-c", "copy", out_abs], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags)
        if r.returncode != 0 or not os.path.exists(out_abs) or abs(get_video_duration(out_abs) - N / float(fps)) > 1.5:
            print(f"⚠️ [{nhan}] Nối các khúc lỗi -> dựng 1 lượt như cũ: {r.stderr.decode(errors='ignore')[-300:]}"); return False
        qua = time.time() - t0; print(f"✅ [{nhan}] Đã ghép {viec} bằng {ten}: {chu_tu_giay(tong)} video trong {chu_tu_giay(max(1, qua))} (nhanh gấp {tong / max(.1, qua):.1f} lần thời lượng)")
        return True
    except Exception:
        print(f"⚠️ [{nhan}] Dựng song song lỗi -> dựng 1 lượt như cũ:\n{traceback.format_exc()[-500:]}"); return False
    finally:
        for pr in list(pp.values()):
            try: pr.kill()
            except Exception: pass
        shutil.rmtree(tam, ignore_errors=True)
        with _KHOA_GHEP: _SO_DANG_GHEP[0] -= 1

def ghep_loi_vao_video(f_loop, f_nhac, f_ass, thu_muc_tam, output_path, chat_luong, flags, tong_dur, on_pct, nhan, font='', song=None, nhip=None, so_khung=0, kich_thuoc=(0, 0), fps_song=30, van_ban=None, khung=None, chan_loi=None, sub=None, fps_ra=0):
    """Dựng lại video cuối: lớp sáng theo nhịp -> sóng nhạc -> lời bài hát (ưu tiên GPU NVENC, lỗi thì CPU). on_pct(nhãn, %). Trả về True nếu xong.
    f_ass = '' -> không có lời. song = NguonSong (hoặc None). nhip = danh sách từ lop_nhip()."""
    cwd = os.path.abspath(thu_muc_tam)
    fd = chon_fontsdir(font) if f_ass else ''
    co_fd = bool(fd) or any(chon_fontsdir(f) for _, f in (van_ban or []))
    out_abs = os.path.abspath(output_path)
    base = [FFMPEG_EXE, "-y"] + ([] if song else ["-nostdin"]) + ["-f", "concat", "-safe", "0", "-i", os.path.abspath(f_loop), "-i", os.path.abspath(f_nhac)]
    dong, lb, idx = [], "0:v", 2
    if khung:      # nhiều khung theo thời gian, rồi tới logo (giữ đúng thứ tự: logo luôn trên khung)
        dong, inp, so_vao, lb = loc_khung_lich(khung['tt'], lb, idx)
        base += inp; idx += so_vao
        if khung['logo']:
            base += ["-i", os.path.abspath(khung['logo'])]
            lg, lb = loc_logo_em(idx, kich_thuoc[0], lb, khung['logo_pos'], khung['logo_size'], khung['bo_cuc'], khung['t0'], khung['t1'], khung['fps'], khung['co_dau'], khung['co_cuoi'])
            dong.append(lg); idx += 1
    if nhip:
        d2, inp, lb = loc_nhip(nhip, lb, idx, kich_thuoc[0], kich_thuoc[1], fps_song)
        dong += d2; base += inp; idx += len(nhip)
    if song:
        base += song.dau_vao()
        dong.append(song.bo_loc(idx, lb, "sng")); lb = "sng"; idx += 1
    if sub:
        d2, inp, lb = loc_sub(sub, lb, idx)
        dong.append(d2); base += inp; idx += 1
    def _fc(dung_font):
        thu_muc_font = fd if dung_font else ''
        # ffmpeg chạy trong thư mục tạm -> tên file .ass tương đối, không dính dấu ':' của ổ đĩa
        cuoi = (_vf_ass(os.path.basename(f_ass), thu_muc_font) + ",") if f_ass else ""
        bat = []
        if chan_loi and chan_loi[0] is not None: bat.append(f"lt(t,{chan_loi[0]:.3f})")
        if chan_loi and chan_loi[1] is not None: bat.append(f"gte(t,{chan_loi[1]:.3f})")
        if f_ass and bat: cuoi = f"split[lx][ly];[lx]{cuoi[:-1]}[lz];[lz][ly]overlay=0:0:enable='{'+'.join(bat)}',"
        if van_ban: cuoi = _loc_van_ban(van_ban, dung_font) + "," + cuoi      # văn bản nằm dưới lời bài hát
        return ";".join(dong + [f"[{lb}]{cuoi}format=yuv420p[outv]"])
    tail = ["-map", "[outv]", "-map", "1:a", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-shortest", out_abs]
    x264 = ["-c:v", "libx264", "-preset", "superfast", "-b:v", chat_luong]
    thu = [("GPU (NVENC)", True, ["-c:v", "h264_nvenc", "-preset", "p4", "-rc:v", "vbr", "-b:v", chat_luong]),
           ("CPU (libx264)", True, x264)]
    if co_fd:
        thu.append(("CPU (không chỉ định thư mục font)", False, x264))
    viec = " + ".join([t for t, c in (("khung", khung), ("hiệu ứng nhịp", nhip), ("sóng nhạc", song), ("subscribe", sub), ("văn bản", van_ban), ("lời", f_ass)) if c])
    if fps_ra:
        try:
            if os.path.exists(out_abs): os.remove(out_abs)
        except Exception: pass
        fc1 = _fc(True).split(";"); so_dong = len(";".join(dong).split(";")) if dong else 0
        if _ghep_song_song(base, dong, ";".join(fc1[so_dong:]), os.path.abspath(f_loop), os.path.abspath(f_nhac), cwd, out_abs, chat_luong, tong_dur, on_pct, nhan, song, int(fps_ra), viec): return True
    for ten, f_dir, venc in thu:
        try:
            if os.path.exists(out_abs): os.remove(out_abs)
        except Exception:
            pass
        bom = (lambda f: song.bom(f, so_khung)) if song else None
        rc, err = _run_ffmpeg_with_progress(base + ["-filter_complex", _fc(f_dir)] + venc + tail, flags, tong_dur, lambda p, t=ten: on_pct(t, p), cwd=cwd, bom=bom)
        if rc == 0 and os.path.exists(out_abs):
            print(f"✅ [{nhan}] Đã ghép {viec} vào video bằng {ten}")
            return True
        print(f"⚠️ [{nhan}] Ghép {viec} bằng {ten} lỗi: {err.decode(errors='ignore')[-400:]}")
    return False

# =========================================================================
# VĂN BẢN: chữ tự nhập (tên kênh, tiêu đề, lời kêu gọi...) với mẫu chữ + hiệu ứng VÀO / LẶP / RA
# Mỗi lớp chữ = 1 file phụ đề ASS, ffmpeg đốt vào video ở bước đóng gói cuối.
# =========================================================================
def _v(ten, nhom, mau, font='Segoe UI', **kw):
    return dict(ten=ten, nhom=nhom, mau=mau if isinstance(mau, list) else [mau], font=font, **kw)

# lop = các lớp viền từ trong ra ngoài (độ dày theo cỡ chữ, màu, độ nhoè); khoi = khối 3D (độ sâu, màu); lech = bản sao lệch (x, y, màu)
# bong = bóng đổ (độ xa, màu, độ trong 0-255); nen = hộp nền (màu, độ trong, lề); rong = chữ rỗng ruột
MAU_VAN_BAN = {
    'trang': _v('Trắng đơn giản', 'Cơ bản', '#FFFFFF', bong=(.05, '#000000', 110)),
    'trangvien': _v('Trắng viền đen', 'Cơ bản', '#FFFFFF', lop=[(.07, '#000000', 0)]),
    'vangvien': _v('Vàng viền đen', 'Cơ bản', '#FFD400', lop=[(.07, '#000000', 0)]),
    'dentrang': _v('Đen viền trắng', 'Cơ bản', '#111111', lop=[(.08, '#FFFFFF', 0)]),
    'dotrang': _v('Đỏ viền trắng', 'Cơ bản', '#EF2B2D', lop=[(.08, '#FFFFFF', 0)], bong=(.06, '#000000', 120)),
    'rongtrang': _v('Chữ rỗng trắng', 'Cơ bản', '#FFFFFF', rong=1, lop=[(.035, '#FFFFFF', 0)]),
    'mong': _v('Mảnh thanh lịch', 'Cơ bản', '#FFFFFF', 'Segoe UI Light', dam=0, gian=.12, bong=(.03, '#000000', 130)),
    'haivien': _v('Hai lớp viền hồng', 'Viền dày', '#FFFFFF', 'Segoe UI Black', lop=[(.07, '#FF2D78', 0), (.15, '#FFFFFF', 0)]),
    'haivienvang': _v('Hai lớp viền vàng', 'Viền dày', '#FFD400', 'Segoe UI Black', lop=[(.07, '#111111', 0), (.14, '#FFD400', 0)]),
    'haivienxanh': _v('Hai lớp viền xanh', 'Viền dày', '#FFFFFF', 'Segoe UI Black', lop=[(.08, '#1D4ED8', 0), (.15, '#93C5FD', 0)]),
    'bavien': _v('Ba lớp viền kẹo', 'Viền dày', '#FFF7C2', 'Segoe UI Black', lop=[(.06, '#FF4D8D', 0), (.12, '#FFFFFF', 0), (.18, '#7C3AED', 0)]),
    'nhandan': _v('Nhãn dán trắng', 'Viền dày', ['#FF4D8D', '#FF8A00'], 'Segoe UI Black', lop=[(.16, '#FFFFFF', 0)], bong=(.05, '#000000', 140)),
    'game': _v('Chữ game', 'Viền dày', ['#FFF176', '#FF9800'], 'Segoe UI Black', hoa=1, lop=[(.08, '#5D1A00', 0), (.13, '#FFE082', 0)], bong=(.09, '#000000', 60)),
    'neonhong': _v('Neon hồng', 'Neon', '#FFE3F1', lop=[(.03, '#FF2D95', 1), (.09, '#FF2D95', 8)], sang=1),
    'neonxanh': _v('Neon xanh ngọc', 'Neon', '#E6FFFF', lop=[(.03, '#00D5FF', 1), (.09, '#00D5FF', 8)], sang=1),
    'neonla': _v('Neon xanh lá', 'Neon', '#EFFFE8', lop=[(.03, '#39FF14', 1), (.09, '#39FF14', 8)], sang=1),
    'neontim': _v('Neon tím', 'Neon', '#F3E8FF', lop=[(.03, '#A855F7', 1), (.09, '#A855F7', 8)], sang=1),
    'neoncam': _v('Neon cam', 'Neon', '#FFF3E0', lop=[(.03, '#FF7A00', 1), (.09, '#FF5A00', 8)], sang=1),
    'neonrong': _v('Ống neon rỗng', 'Neon', '#FF2D95', rong=1, lop=[(.035, '#FFD6EC', 0), (.07, '#FF2D95', 7)], sang=1),
    'neonrongx': _v('Ống neon rỗng xanh', 'Neon', '#00D5FF', rong=1, lop=[(.035, '#D6FBFF', 0), (.07, '#00D5FF', 7)], sang=1),
    'cauvong': _v('Cầu vồng', 'Chuyển màu', ['#FF3B3B', '#FFB000', '#FFF000', '#4ADE80', '#22D3EE', '#818CF8', '#E879F9'], 'Segoe UI Black', lop=[(.06, '#FFFFFF', 0)]),
    'hoanghon': _v('Hoàng hôn', 'Chuyển màu', ['#FFD400', '#FF7A18', '#FF2D78'], 'Segoe UI Black', bong=(.05, '#000000', 90)),
    'daiduong': _v('Đại dương', 'Chuyển màu', ['#A5F3FC', '#38BDF8', '#2563EB'], 'Segoe UI Black', lop=[(.05, '#0B1F4D', 0)]),
    'lua': _v('Ngọn lửa', 'Chuyển màu', ['#FFF176', '#FF8A00', '#E11D1D', '#FF8A00', '#FFF176'], 'Segoe UI Black', lop=[(.04, '#4A0A00', 0), (.08, '#FF5A00', 7)]),
    'vangkim': _v('Vàng kim', 'Chuyển màu', ['#FFF3B0', '#E0A526', '#FFF8D6', '#C98A12', '#FFE88A'], 'Georgia', lop=[(.035, '#5A3A00', 0)], bong=(.05, '#000000', 80)),
    'bac': _v('Bạc ánh kim', 'Chuyển màu', ['#FFFFFF', '#9CA3AF', '#F9FAFB', '#6B7280', '#E5E7EB'], 'Georgia', lop=[(.035, '#1F2937', 0)], bong=(.05, '#000000', 80)),
    'keo': _v('Kẹo ngọt', 'Chuyển màu', ['#FF9FCF', '#FFD1E8', '#B5E8FF', '#C9B6FF'], 'Segoe UI Black', lop=[(.07, '#FFFFFF', 0), (.11, '#F472B6', 0)]),
    'tuonglai': _v('Tương lai', 'Chuyển màu', ['#22D3EE', '#6366F1', '#D946EF'], 'Bahnschrift', hoa=1, gian=.06, lop=[(.05, '#6366F1', 8)]),
    'nenden': _v('Nền đen mờ', 'Có nền', '#FFFFFF', nen=('#000000', 90, .24)),
    'nentrang': _v('Nền trắng chữ đen', 'Có nền', '#111111', nen=('#FFFFFF', 0, .22)),
    'nenvang': _v('Nền vàng chữ đen', 'Có nền', '#111111', 'Segoe UI Black', nen=('#FFD400', 0, .20)),
    'nendo': _v('Nền đỏ tin nóng', 'Có nền', '#FFFFFF', 'Segoe UI Black', hoa=1, nen=('#DC2626', 0, .20)),
    'nenhong': _v('Nền hồng', 'Có nền', '#FFFFFF', nen=('#EC4899', 0, .24)),
    'nenxanh': _v('Nền xanh dương', 'Có nền', '#FFFFFF', nen=('#2563EB', 0, .24)),
    'nentim': _v('Nền tím chữ vàng', 'Có nền', '#FDE047', 'Segoe UI Black', nen=('#6D28D9', 0, .22)),
    'khoivang': _v('Khối vàng', '3D & nổi', '#FFD400', 'Segoe UI Black', khoi=(.14, '#9A4D00'), lop=[(.03, '#FFF3B0', 0)]),
    'khoido': _v('Khối đỏ', '3D & nổi', '#FF4B4B', 'Segoe UI Black', khoi=(.14, '#7F1212'), lop=[(.03, '#FFC9C9', 0)]),
    'khoixanh': _v('Khối xanh', '3D & nổi', '#38BDF8', 'Segoe UI Black', khoi=(.14, '#0C3F73'), lop=[(.03, '#E0F6FF', 0)]),
    'khoitrang': _v('Khối trắng đen', '3D & nổi', '#FFFFFF', 'Segoe UI Black', khoi=(.16, '#111111'), lop=[(.03, '#111111', 0)]),
    'khoicauvong': _v('Khối cầu vồng', '3D & nổi', ['#FF4D8D', '#FFD400', '#4ADE80', '#22D3EE', '#A78BFA'], 'Segoe UI Black', khoi=(.14, '#312E81'), lop=[(.03, '#FFFFFF', 0)]),
    'glitch': _v('Lệch màu glitch', 'Nghệ thuật', '#FFFFFF', 'Segoe UI Black', hoa=1, lech=[(-.045, 0, '#00F0FF'), (.045, .015, '#FF003C')]),
    'lechrong': _v('Bóng rỗng lệch', 'Nghệ thuật', '#FFFFFF', 'Segoe UI Black', lechrong=(.07, .07, '#FFD400')),
    'cochu': _v('Cổ điển nghiêng', 'Nghệ thuật', '#FFE9B8', 'Georgia', dam=0, nghieng=1, bong=(.04, '#3B1D00', 40)),
    'viettay': _v('Viết tay', 'Nghệ thuật', '#FFFFFF', 'Segoe Print', bong=(.05, '#000000', 100)),
    'phim': _v('Tiêu đề phim', 'Nghệ thuật', '#F5E6C8', 'Georgia', dam=0, hoa=1, gian=.22, bong=(.03, '#000000', 60)),
    'maychu': _v('Máy đánh chữ', 'Nghệ thuật', '#1F1A14', 'Courier New', nen=('#F3EAD3', 0, .20)),
    'hacker': _v('Mã hacker', 'Nghệ thuật', '#39FF14', 'Consolas', lop=[(.05, '#0B7A00', 6)], sang=1),
    'kinhdi': _v('Kinh dị', 'Nghệ thuật', '#B30000', 'Georgia', hoa=1, lop=[(.03, '#000000', 0), (.10, '#5A0000', 9)]),
}
NHOM_VAN_BAN = ['Tất cả mẫu', 'Cơ bản', 'Viền dày', 'Neon', 'Chuyển màu', 'Có nền', '3D & nổi', 'Nghệ thuật']
VB_VAO = {'khong': 'Hiện ngay', 'mo': 'Mờ dần hiện', 'len': 'Trượt lên', 'xuong': 'Trượt xuống', 'trai': 'Bay từ trái', 'phai': 'Bay từ phải', 'phongto': 'Phóng to', 'thunho': 'Thu nhỏ vào',
          'nay': 'Nảy lò xo', 'roinay': 'Rơi xuống rồi nảy', 'nhoe': 'Nhòe thành nét', 'lat3d': 'Lật 3D ngang', 'latdoc': 'Lật 3D dọc', 'xoay': 'Xoay nghiêng vào', 'xoaytit': 'Xoay tít vào', 'rung': 'Rung giật vào',
          'chop': 'Chớp neon bật sáng', 'gianchu': 'Giãn chữ khép lại', 'quet': 'Quét ngang', 'quetlen': 'Quét từ dưới lên', 'moman': 'Mở màn từ giữa', 'gochu': 'Gõ từng chữ', 'tungtu': 'Hiện từng từ',
          'domino': 'Domino', 'baytan': 'Chữ bay ráp lại', 'nayky': 'Từng chữ nảy lên', 'latky': 'Từng chữ lật 3D', 'moky': 'Từng chữ mờ dần', 'ngaunhien': 'Chữ hiện lộn xộn'}
VB_LAP = {'khong': 'Đứng yên', 'tho': 'Thở phồng xẹp', 'nhun': 'Nhún nhảy', 'dapnhip': 'Đập theo nhịp nhạc', 'dungdua': 'Đung đưa', 'lac3d': 'Lắc 3D', 'troi': 'Trôi lên xuống', 'lacngang': 'Lắc ngang', 'naybong': 'Nảy như bóng',
          'song': 'Sóng từng chữ', 'nhayky': 'Từng chữ phóng to', 'chopneon': 'Đèn neon chập chờn', 'nhapnhay': 'Nhấp nháy', 'doimau': 'Đổi màu liên tục', 'cauvong': 'Cầu vồng chạy', 'sangquet': 'Vệt sáng quét chữ', 'phatsang': 'Phát sáng nhịp nhàng', 'runglac': 'Rung lắc'}
VB_RA = {'khong': 'Tắt ngay', 'mo': 'Mờ dần tắt', 'len': 'Trượt lên', 'xuong': 'Trượt xuống', 'trai': 'Bay sang trái', 'phai': 'Bay sang phải', 'phongto': 'Phóng to rồi tan', 'thunho': 'Thu nhỏ biến mất', 'nhoe': 'Nhòe đi',
         'lat3d': 'Lật 3D ngang', 'latdoc': 'Lật 3D dọc', 'xoaytit': 'Xoay tít biến mất', 'dep': 'Dẹp như tắt TV', 'gianchu': 'Giãn chữ rồi tan', 'quet': 'Quét ngang', 'xoachu': 'Xoá từng chữ', 'tanchu': 'Từng chữ bay tán', 'roi': 'Rơi từng chữ'}
VB_KHI = {'suot': 'Suốt video', 'dau': 'Chỉ lúc đầu video', 'cuoi': 'Chỉ lúc cuối video', 'lap': 'Lặp lại đều đặn'}
VB_MAU_CHU = {'': 'Theo mẫu', '#FFFFFF': 'Trắng', '#111111': 'Đen', '#FFD400': 'Vàng', '#FF8A00': 'Cam', '#FF3B3B': 'Đỏ', '#FF4D8D': 'Hồng', '#A78BFA': 'Tím', '#3B82F6': 'Xanh dương', '#22D3EE': 'Xanh ngọc', '#4ADE80': 'Xanh lá'}

def vb_mac_dinh(i=0):
    return {'chu': '', 'mau_chu': 'trangvien', 'mau': '', 'font': '', 'co': 8.0, 'vao': 'mo', 'lap': 'khong', 'ra': 'mo', 'khi': 'suot', 'hien': 6, 'moi': 60, 'x': 50.0, 'y': [15.0, 30.0, 45.0, 60.0][i % 4]}

def vb_co_chu(ds):
    """Chỉ giữ các lớp có chữ."""
    return [dict(v) for v in (ds or []) if (v.get('chu') or '').strip()]

def vb_ten_ngan(ds):
    t = ' / '.join(' '.join(v['chu'].split()) for v in ds)
    return t if len(t) <= 40 else t[:38] + '…'

def _vb_cac_lop(m, mau, size, lap):
    """Danh sách lớp vẽ từ dưới lên: dict(dx, dy, f=màu ruột|None, b=độ dày, c=màu viền, n=nhoè, s=bóng, g=dải màu từng chữ, hop)."""
    L, K = [], size / 60.0
    mau_ds = [mau] if mau else m['mau']
    vien = m.get('lop') or []
    v0 = vien[0] if vien else (0, '#000000', 0)
    if m.get('nen'):
        L.append(dict(hop=1, f=None, b=size * m['nen'][2], c=m['nen'][0], ca=m['nen'][1], n=0))
    if m.get('khoi'):
        sau, c = m['khoi']; px = max(3, int(size * sau)); buoc = max(1, px // 7)
        for i in range(px, 0, -buoc): L.append(dict(dx=i * .75, dy=i, f=c, b=size * v0[0], c=c, n=0))
    for dx, dy, c in m.get('lech', []): L.append(dict(dx=dx * size, dy=dy * size, f=c, b=0, c=c, n=0))
    if m.get('lechrong'):
        dx, dy, c = m['lechrong']; L.append(dict(dx=dx * size, dy=dy * size, f=None, b=max(1, size * .03), c=c, n=0))
    if lap == 'phatsang' and not any(v[2] for v in vien): L.append(dict(f=mau_ds[0], b=size * .07, c=mau_ds[0], n=7 * K, quang=1))
    for b, c, n in reversed(vien[1:]):
        L.append(dict(f=None if m.get('rong') else c, b=size * b, c=(mau if (mau and n) else c), n=n * K, quang=n > 3))
    L.append(dict(f=None if m.get('rong') else mau_ds[0], b=size * v0[0], c=(mau if (mau and m.get('rong')) else v0[1]), n=v0[2] * K, g=mau_ds if (len(mau_ds) > 1 and not m.get('rong')) else None, tren=1))
    if m.get('bong'): L[0 if not m.get('khoi') else -1]['s'] = (m['bong'][0] * size, m['bong'][1], m['bong'][2])
    return L

def _vb_thoi_diem(v, tong, ds_bai, khoang=None):
    """[(bắt đầu, kết thúc, chữ)] các lần xuất hiện. Chữ có {tenbai} thì tính riêng cho từng bài hát."""
    chu = unicodedata_nfc(v['chu']).strip()
    co_ten = '{tenbai}' in chu
    doan = [(a, min(tong, a + d), chu.replace('{tenbai}', t)) for a, d, t in (ds_bai or [(0.0, tong, 'Tên bài hát')])] if co_ten else [(0.0, tong, chu)]
    hien, moi = max(1.0, float(v.get('hien') or 6)), max(2.0, float(v.get('moi') or 60))
    out = []
    k0, k1 = khoang or (0.0, tong)      # chỉ hiện trong khoảng này (sau Intro, trước Outro)
    for a, b, c in doan:
        a, b = max(0.0, k0, a), min(b, k1)
        if b - a < .4: continue
        khi = v.get('khi', 'suot')
        if khi == 'dau': out.append((a, min(b, a + hien), c))
        elif khi == 'cuoi': out.append((max(a, b - hien), b, c))
        elif khi == 'lap':
            t, buoc = a, max(moi, hien + .5)
            while t < b - .5: out.append((t, min(b, t + hien), c)); t += buoc
        else: out.append((a, b, c))
    return out

def unicodedata_nfc(t):
    import unicodedata
    return unicodedata.normalize('NFC', t or '')

def ass_van_ban(v, w, h, tong, path, ds_bai=None, ds_nhip=None, khoang=None):
    """Ghi 1 lớp văn bản ra file ASS. ds_nhip = mốc giây các nhịp mạnh (cho kiểu 'Đập theo nhịp nhạc'). Trả về số sự kiện."""
    m = MAU_VAN_BAN.get(v.get('mau_chu')) or MAU_VAN_BAN['trangvien']
    vao, lap, ra = (v.get(k) if v.get(k) in d else 'khong' for k, d in (('vao', VB_VAO), ('lap', VB_LAP), ('ra', VB_RA)))
    font = v.get('font') or m['font']
    dam = m.get('dam', 1)
    size0 = max(10, int(min(h, w * .9) * max(1.5, min(40.0, float(v.get('co') or 8))) / 100.0))
    cx0, cy0 = w * max(0.0, min(100.0, float(v.get('x', 50)))) / 100.0, h * max(0.0, min(100.0, float(v.get('y', 15)))) / 100.0
    C = lambda c: _ass_c(c)
    ev, C_RB = [], ['#FF3B3B', '#FFB000', '#FFF000', '#4ADE80', '#22D3EE', '#818CF8', '#E879F9']
    for a, b, chu in _vb_thoi_diem(v, tong, ds_bai, khoang):
        rows = [x.strip().replace('{', '(').replace('}', ')').replace('\\', '/') for x in chu.split('\n')]
        rows = [x.upper() if m.get('hoa') else x for x in rows if x]
        if not rows: continue
        rong = max(uoc_luong_rong(x, size0, font, dam) + len(x) * size0 * m.get('gian', 0) for x in rows)
        size = max(8, int(size0 * min(1.0, w * .95 / max(rong, 1))))             # dài quá khung thì tự thu nhỏ
        rong = min(rong, w * .95); cao = len(rows) * size * 1.3
        L = _vb_cac_lop(m, v.get('mau') or '', size, lap)
        tong_chu = max(1, sum(len(x) for x in rows))
        tu_so, k = [], 0                                                            # chữ thứ mấy thuộc từ thứ mấy
        for x in rows:
            for ch in x:
                tu_so.append(k); k += ch == ' '
            k += 1
        so_tu = k
        xao = list(range(tong_chu)); random.Random(5).shuffle(xao)
        dai = b - a
        T_vao = 0 if vao == 'khong' else {'gochu': min(2.2, .06 * tong_chu + .1), 'tungtu': min(2.5, .22 * so_tu + .15), 'domino': min(2.0, .045 * tong_chu + .3), 'baytan': 1.1, 'nayky': min(2.0, .045 * tong_chu + .4),
                'latky': min(2.0, .045 * tong_chu + .4), 'moky': min(2.0, .045 * tong_chu + .4), 'ngaunhien': 1.2, 'chop': .7, 'gianchu': .8, 'roinay': .9, 'xoaytit': .7, 'nay': .6}.get(vao, .5)
        T_ra = 0 if ra == 'khong' else {'xoachu': min(1.6, .04 * tong_chu + .1), 'tanchu': .9, 'roi': min(1.5, .03 * tong_chu + .45), 'gianchu': .7}.get(ra, .5)
        if T_vao + T_ra > dai * .8:
            q = dai * .8 / (T_vao + T_ra); T_vao *= q; T_ra *= q

        def ghi(t0, t1, the, chu_the=None, pos=None, di=None):
            """the(lớp) -> tag cả câu; chu_the(lớp, i) -> tag từng chữ; di = (dx0, dy0, dx1, dy1) trong cả đoạn."""
            if t1 - t0 < .005: return
            for z, l in enumerate(L):
                X, Y = cx0 + l.get('dx', 0), cy0 + l.get('dy', 0)
                tg = f'\\an5\\fs{size}\\fsp{size * m.get("gian", 0):.1f}' + (f"\\move({X + di[0]:.1f},{Y + di[1]:.1f},{X + di[2]:.1f},{Y + di[3]:.1f})" if di else f"\\pos({X:.1f},{Y:.1f})")
                tg += f"\\bord{l['b']:.1f}\\3c{C(l['c'])}\\blur{l['n']:.1f}"
                tg += f"\\1c{C(l['f'])}" if l['f'] else '\\1a&HFF&'
                if l.get('ca'): tg += f"\\3a&H{l['ca']:02X}&"
                if l.get('s'): tg += f"\\shad{l['s'][0]:.1f}\\4c{C(l['s'][1])}\\4a&H{l['s'][2]:02X}&"
                tg += the(l) if the else ''
                o, i = [], 0
                for x in rows:
                    p = []
                    for ch in x:
                        t = ''
                        if not l.get('hop'):
                            if l.get('g'): t += '\\1c' + C('#%02X%02X%02X' % tuple(int(q) for q in _dai_mau(l['g'], i / max(1, tong_chu - 1))))
                            if chu_the: t += chu_the(l, i)
                        p.append(('{' + t + '}' if t and ch != ' ' else '') + ch); i += 1
                    o.append(''.join(p))
                ev.append(f"Dialogue: {z},{_ass_time(t0)},{_ass_time(t1)},{'Hop' if l.get('hop') else 'Chu'},,0,0,0,,{{{tg}}}" + '\\N'.join(o))

        def hien_(l):      # hiện lại đúng độ trong của từng lớp (chữ rỗng / hộp nền / bóng)
            return '\\alpha&H00&' + ('' if l['f'] else '\\1a&HFF&') + (f"\\3a&H{l['ca']:02X}&" if l.get('ca') else '') + (f"\\4a&H{l['s'][2]:02X}&" if l.get('s') else '')
        AN = '\\alpha&HFF&'
        hx0, hx1, hy0, hy1 = int(max(0, cx0 - rong / 2 - size * .6)), int(min(w, cx0 + rong / 2 + size * .6)), int(max(0, cy0 - cao / 2 - size * .5)), int(min(h, cy0 + cao / 2 + size * .5))

        # ---------------- VÀO ----------------
        t_giua, t_ra = a + T_vao, b - T_ra
        if T_vao:
            T = int(T_vao * 1000); the = ky = di = None
            mo = f"\\fad({min(T, 250)},0)"
            hop_mo = lambda l: mo if l.get('hop') else ''
            if vao == 'mo': the = lambda l: f"\\fad({T},0)"
            elif vao in ('len', 'xuong', 'trai', 'phai'):
                D = {'len': (0, h * .10), 'xuong': (0, -h * .10), 'trai': (-w * .22, 0), 'phai': (w * .22, 0)}[vao]
                for q in range(6):          # chia nhỏ cho chuyển động chậm dần thay vì đều đều
                    f0, f1 = (1 - q / 6.0) ** 3, (1 - (q + 1) / 6.0) ** 3
                    a0, a1 = int(255 * max(0, 1 - q / 3.0)), int(255 * max(0, 1 - (q + 1) / 3.0))
                    ghi(a + T_vao * q / 6, a + T_vao * (q + 1) / 6, lambda l: f"\\fade({a0},{a1},{a1},0,{T // 6},{T},{T})", None, di=(D[0] * f0, D[1] * f0, D[0] * f1, D[1] * f1))
            elif vao == 'roinay':
                y = lambda u: -h * .45 * (1 - (u / .5) ** 2) if u < .5 else (-h * .10 * math.sin((u - .5) / .28 * math.pi) if u < .78 else -h * .03 * math.sin((u - .78) / .22 * math.pi))
                for q in range(18): ghi(a + T_vao * q / 18, a + T_vao * (q + 1) / 18, None, None, di=(0, y(q / 18.0), 0, y((q + 1) / 18.0 - 1e-6)))
            elif vao == 'phongto': the = lambda l: mo + f"\\fscx20\\fscy20\\t(0,{T},.5,\\fscx100\\fscy100)"
            elif vao == 'thunho': the = lambda l: mo + f"\\fscx260\\fscy260\\t(0,{T},.5,\\fscx100\\fscy100)"
            elif vao == 'nay': the = lambda l: f"\\fscx0\\fscy0\\t(0,{T * 45 // 100},\\fscx122\\fscy122)\\t({T * 45 // 100},{T * 70 // 100},\\fscx92\\fscy92)\\t({T * 70 // 100},{T},\\fscx100\\fscy100)"
            elif vao == 'nhoe': the = lambda l: mo + f"\\blur{size * .5:.0f}\\t(0,{T},\\blur{l['n']:.1f})"
            elif vao == 'lat3d': the = lambda l: mo + f"\\fry90\\t(0,{T},.6,\\fry0)"
            elif vao == 'latdoc': the = lambda l: mo + f"\\frx90\\t(0,{T},.6,\\frx0)"
            elif vao == 'xoay': the = lambda l: mo + f"\\frz-25\\fscx70\\fscy70\\t(0,{T},.5,\\frz0\\fscx100\\fscy100)"
            elif vao == 'xoaytit': the = lambda l: mo + f"\\frz540\\fscx5\\fscy5\\t(0,{T},.6,\\frz0\\fscx100\\fscy100)"
            elif vao == 'rung': the = lambda l: "".join(f"\\t({T * q // 8},{T * (q + 1) // 8},\\frz{g}\\fscx{s_}\\fscy{s_})" for q, (g, s_) in enumerate(((5, 118), (-5, 108), (4, 114), (-4, 104), (3, 108), (-2, 102), (1, 103), (0, 100))))
            elif vao == 'chop': the = lambda l: AN + "".join(f"\\t({T * q // 10},{T * q // 10 + 1},{hien_(l) if z_ else AN})" for q, z_ in ((0, 1), (1, 0), (3, 1), (4, 0), (5, 1), (7, 0), (8, 1)))
            elif vao == 'gianchu': the = lambda l: f"\\fad({T // 2},0)\\fsp{size * .9:.0f}\\t(0,{T},.4,\\fsp{size * m.get('gian', 0):.1f})"
            elif vao == 'quet': the = lambda l: f"\\clip({hx0},0,{hx0},{h})\\t(0,{T},\\clip({hx0},0,{hx1},{h}))"
            elif vao == 'quetlen': the = lambda l: f"\\clip(0,{hy1},{w},{hy1})\\t(0,{T},\\clip(0,{hy0},{w},{hy1}))"
            elif vao == 'moman': the = lambda l: f"\\clip({int(cx0)},0,{int(cx0)},{h})\\t(0,{T},\\clip({hx0},0,{hx1},{h}))"
            else:
                the = hop_mo; n_ = float(tong_chu)
                def ky(l, i):
                    if vao == 'gochu': s_ = int(i / n_ * (T - 40)); return f"{AN}\\t({s_},{s_ + 1},{hien_(l)})"
                    if vao == 'tungtu': s_ = int(tu_so[i] / float(so_tu) * (T - 160)); return f"{AN}\\fscx70\\fscy70\\t({s_},{s_ + 150},{hien_(l)}\\fscx100\\fscy100)"
                    if vao == 'baytan': s_ = int((xao[i] / n_) * T * .45); return f"{AN}\\fscx260\\fscy260\\frz{(xao[i] * 53) % 160 - 80}\\t({s_},{T},.6,{hien_(l)}\\fscx100\\fscy100\\frz0)"
                    if vao == 'ngaunhien': s_ = int(xao[i] / n_ * (T - 200)); return f"{AN}\\t({s_},{s_ + 190},{hien_(l)})"
                    s_, d_ = int(i / n_ * (T - 330)), 320
                    if vao == 'domino': return f"{AN}\\frx-100\\t({s_},{s_ + d_},{hien_(l)}\\frx0)"
                    if vao == 'latky': return f"{AN}\\fry120\\t({s_},{s_ + d_},{hien_(l)}\\fry0)"
                    if vao == 'nayky': return f"{AN}\\fscy10\\t({s_},{s_ + 10},{hien_(l)})\\t({s_},{s_ + d_ // 2},\\fscy150)\\t({s_ + d_ // 2},{s_ + d_},\\fscy100)"
                    return f"{AN}\\t({s_},{s_ + d_},{hien_(l)})"
            if vao not in ('len', 'xuong', 'trai', 'phai', 'roinay'): ghi(a, t_giua, the, ky)

        # ---------------- LẶP (chia từng đoạn ngắn, đầu và cuối đoạn luôn ở trạng thái bình thường) ----------------
        P = {'tho': 2000, 'nhun': 700, 'dungdua': 2600, 'lac3d': 2800, 'troi': 3200, 'lacngang': 1800, 'naybong': 900, 'song': 1500, 'nhayky': 2200, 'chopneon': 2600, 'nhapnhay': 1000, 'doimau': 4200,
             'cauvong': 2100, 'sangquet': 2600, 'phatsang': 1800, 'runglac': 400}.get(lap, 0)
        t = t_giua
        if lap in ('troi', 'lacngang', 'naybong'):
            bien = {'troi': (0, size * .28), 'lacngang': (size * .35, 0), 'naybong': (0, -size * .45)}[lap]
            f_ = (lambda u: abs(math.sin(u * math.pi))) if lap == 'naybong' else (lambda u: math.sin(u * 2 * math.pi))
            while t + P / 1000.0 <= t_ra:
                for q in range(10):
                    f0, f1 = f_(q / 10.0), f_((q + 1) / 10.0)
                    ghi(t + P / 1e4 * q, t + P / 1e4 * (q + 1), None, None, di=(bien[0] * f0, bien[1] * f0, bien[0] * f1, bien[1] * f1))
                t += P / 1000.0
        elif lap == 'dapnhip':
            nh = [x for x in (ds_nhip if ds_nhip is not None else [q * .5 for q in range(int(tong * 2))]) if t_giua <= x < t_ra - .32]
            while t < t_ra - .01:
                e = min(t + 6.0, t_ra); cac = [x for x in nh if t <= x < e]
                if cac and cac[-1] + .3 > e: e = min(t_ra, cac[-1] + .3)
                o, truoc = '', -1
                for x in cac:
                    s_ = int((x - t) * 1000)
                    if s_ < truoc: continue
                    o += f"\\t({s_},{s_ + 50},\\fscx118\\fscy118)\\t({s_ + 50},{s_ + 280},\\fscx100\\fscy100)"; truoc = s_ + 280
                ghi(t, e, (lambda l, o=o: o)); t = e; nh = [x for x in nh if x >= e]
        elif P:
            while t + P / 1000.0 <= t_ra:
                so = max(1, min(int(6000 // P), int((t_ra - t) * 1000 // P)))
                def the(l):
                    o = ''
                    for q in range(so):
                        z_ = q * P; T_ = lambda u0, u1, x: f"\\t({int(z_ + P * u0)},{int(z_ + P * u1)},{x})"
                        if lap == 'tho': o += T_(0, .5, '\\fscx110\\fscy110') + T_(.5, 1, '\\fscx100\\fscy100')
                        elif lap == 'nhun': o += T_(0, .25, '\\fscx108\\fscy90') + T_(.25, .6, '\\fscx95\\fscy112') + T_(.6, 1, '\\fscx100\\fscy100')
                        elif lap == 'dungdua': o += T_(0, .25, '\\frz7') + T_(.25, .75, '\\frz-7') + T_(.75, 1, '\\frz0')
                        elif lap == 'lac3d': o += T_(0, .25, '\\fry42') + T_(.25, .75, '\\fry-42') + T_(.75, 1, '\\fry0')
                        elif lap == 'runglac': o += T_(0, .25, '\\frz2.5') + T_(.25, .5, '\\frz-2\\fscx103') + T_(.5, .75, '\\frz1.5') + T_(.75, 1, '\\frz0\\fscx100')
                        elif lap == 'nhapnhay': o += T_(.5, .501, AN) + T_(.97, .971, hien_(l))
                        elif lap == 'chopneon':
                            for u, s_ in ((.42, 0), (.45, 1), (.49, 0), (.51, 1), (.78, 0), (.84, 1)): o += T_(u, u + .0005, hien_(l) if s_ else '\\alpha&HB0&' + ('' if l['f'] else '\\1a&HFF&'))
                        elif lap == 'phatsang' and l.get('quang'): o += T_(0, .5, f"\\bord{l['b'] * 2.1:.1f}\\blur{l['n'] * 1.7:.1f}") + T_(.5, 1, f"\\bord{l['b']:.1f}\\blur{l['n']:.1f}")
                        elif lap == 'doimau' and not l.get('hop') and (l.get('tren') or l.get('quang')):
                            the_mau = '\\1c' if (l['f'] and l.get('tren') and not m.get('sang')) else '\\3c'
                            goc = l['f'] if the_mau == '\\1c' else l['c']
                            for j, c in enumerate(C_RB + [goc]): o += T_(j / 8.0, (j + 1) / 8.0, the_mau + C(c))
                    return o
                def ky(l, i):
                    if l.get('hop'): return ''
                    o, u = '', i / float(tong_chu)
                    for q in range(so):
                        z_ = q * P; T_ = lambda u0, u1, x: f"\\t({int(z_ + P * u0)},{int(z_ + P * u1)},{x})"
                        if lap == 'song': o += T_(u * .6, u * .6 + .2, '\\fscy135') + T_(u * .6 + .2, u * .6 + .4, '\\fscy100')
                        elif lap == 'nhayky': o += T_(u * .7, u * .7 + .12, '\\fscx130\\fscy130') + T_(u * .7 + .12, u * .7 + .28, '\\fscx100\\fscy100')
                        elif l.get('tren') and l['f']:
                            goc = C('#%02X%02X%02X' % tuple(int(q_) for q_ in _dai_mau(l['g'], i / max(1, tong_chu - 1)))) if l.get('g') else C(l['f'])
                            if lap == 'sangquet':
                                s_ = '#FFFFFF' if sum(_rgb(l['f'])) < 690 or l.get('g') else '#FFC400'
                                o += T_(u * .6, u * .6 + .08, '\\1c' + C(s_)) + T_(u * .6 + .08, u * .6 + .22, '\\1c' + goc)
                            elif lap == 'cauvong':
                                for j in range(1, 8): o += T_((j - 1) / 7.0, j / 7.0, '\\1c' + C(C_RB[(i + 7 * 99 - j) % 7]))
                    return ('\\1c' + C(C_RB[i % 7]) + o) if (lap == 'cauvong' and l.get('tren') and l['f']) else o
                ghi(t, t + so * P / 1000.0, the, ky if lap in ('song', 'nhayky', 'sangquet', 'cauvong') else None); t += so * P / 1000.0
        ghi(t, t_ra, None, (lambda l, i: '\\1c' + C(C_RB[i % 7]) if (l.get('tren') and l['f']) else '') if lap == 'cauvong' else None)

        # ---------------- RA ----------------
        if T_ra:
            T = int(T_ra * 1000); the = ky = None
            mo = f"\\fad(0,{T})"
            if ra == 'mo': the = lambda l: mo
            elif ra in ('len', 'xuong', 'trai', 'phai'):
                D = {'len': (0, -h * .10), 'xuong': (0, h * .10), 'trai': (-w * .22, 0), 'phai': (w * .22, 0)}[ra]
                for q in range(6):
                    f0, f1 = (q / 6.0) ** 2.5, ((q + 1) / 6.0) ** 2.5
                    a0, a1 = int(255 * max(0, (q - 2) / 4.0)), int(255 * max(0, (q - 1) / 4.0))
                    ghi(t_ra + T_ra * q / 6, t_ra + T_ra * (q + 1) / 6, lambda l: f"\\fade({a0},{a1},{a1},0,{T // 6},{T},{T})", None, di=(D[0] * f0, D[1] * f0, D[0] * f1, D[1] * f1))
            elif ra == 'phongto': the = lambda l: mo + f"\\t(0,{T},1.6,\\fscx230\\fscy230)"
            elif ra == 'thunho': the = lambda l: f"\\t(0,{T},1.6,\\fscx0\\fscy0)"
            elif ra == 'nhoe': the = lambda l: mo + f"\\t(0,{T},\\blur{size * .5:.0f})"
            elif ra == 'lat3d': the = lambda l: mo + f"\\t(0,{T},1.5,\\fry90)"
            elif ra == 'latdoc': the = lambda l: mo + f"\\t(0,{T},1.5,\\frx90)"
            elif ra == 'xoaytit': the = lambda l: mo + f"\\t(0,{T},1.6,\\frz-540\\fscx5\\fscy5)"
            elif ra == 'dep': the = lambda l: f"\\t(0,{T // 2},\\fscy4)\\t({T // 2},{T},\\fscx0)"
            elif ra == 'gianchu': the = lambda l: mo + f"\\t(0,{T},\\fsp{size * .9:.0f})"
            elif ra == 'quet': the = lambda l: f"\\clip({hx0},0,{hx1},{h})\\t(0,{T},\\clip({hx1},0,{hx1},{h}))"
            else:
                the = lambda l: mo if l.get('hop') else ''; n_ = float(tong_chu)
                def ky(l, i):
                    if ra == 'xoachu': s_ = int((1 - (i + 1) / n_) * (T - 20)); return f"\\t({s_},{s_ + 1},{AN})"
                    if ra == 'tanchu': s_ = int(xao[i] / n_ * T * .4); return f"\\t({s_},{T},{AN}\\fscx240\\fscy240\\frz{(xao[i] * 53) % 160 - 80})"
                    s_ = int(i / n_ * (T - 400)); return f"\\t({s_},{s_ + 390},1.5,{AN}\\frx100\\fscy30)"
            if ra not in ('len', 'xuong', 'trai', 'phai'): ghi(t_ra, b, the, ky)

    kieu = lambda ten, bs: f"Style: {ten},{font},{size0},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,{-1 if dam else 0},{-1 if m.get('nghieng') else 0},0,0,100,100,0,0,{bs},0,0,5,0,0,0,1\n"
    with open(path, 'w', encoding='utf-8-sig') as f:
        f.write(f"[Script Info]\nScriptType: v4.00+\nPlayResX: {w}\nPlayResY: {h}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n[V4+ Styles]\n"
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
                + kieu('Chu', 1) + kieu('Hop', 3) + "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n" + "\n".join(ev) + "\n")
    return len(ev)

def nhip_thanh_moc(an):
    """Mốc giây các nhịp mạnh, cách nhau tối thiểu 0.3 giây."""
    import numpy as np
    v = an['nhip']; out = []
    for i in np.flatnonzero(np.diff(v) > .25) + 1:
        t = i / float(an['fps'])
        if not out or t - out[-1] >= .3: out.append(float(t))
    return out

def tao_van_ban(ds, w, h, tong, thu_muc, ds_bai=None, an=None, ten='vb', khoang=None):
    """Ghi các lớp văn bản. Trả về [(tên file .ass, font)] để nối vào bộ lọc."""
    out = []
    for i, v in enumerate(vb_co_chu(ds)):
        f = f"{ten}_{i}.ass"
        if ass_van_ban(v, w, h, tong, os.path.join(thu_muc, f), ds_bai, nhip_thanh_moc(an) if an else None, khoang):
            out.append((f, v.get('font') or MAU_VAN_BAN.get(v.get('mau_chu'), MAU_VAN_BAN['trangvien'])['font']))
    return out

def _loc_van_ban(ds_ass, dung_font=True):
    return ",".join(_vf_ass(f, chon_fontsdir(font) if dung_font else '') for f, font in (ds_ass or []))

# =========================================================================
# NHIỀU KHUNG PNG TRONG 1 VIDEO (mỗi khung hiện ở 1 khoảng thời gian)
# lich = {'kieu': 'deu', 'giay': 0, 'ds': [...]}             chia đều cả video (giay = 0) hoặc đổi sau mỗi N giây; mỗi khung dùng 1 lần
#        {'kieu': 'bai', 'ds': [...]}                        mỗi bài hát 1 khung
#        {'kieu': 'moc', 'moc': [{'f', 'a', 'b'}, ...]}      tự đặt từ giây a đến giây b (b = None: tới mốc kế tiếp / hết video)
# Thời gian tính theo video hoàn chỉnh. Intro / Outro không bị đè khung.
# =========================================================================
KHUNG_KIEU = {'mot': 'Mỗi video 1 khung (xoay vòng)', 'deu': 'Nhiều khung: chia đều cả video', 'bai': 'Nhiều khung: đổi theo bài hát', 'moc': 'Nhiều khung: tự đặt thời điểm'}

def giay_tu_chu(s):
    """'1:30' -> 90, '1:02:03' -> 3723, '45' -> 45, rỗng -> None. Sai thì báo ValueError."""
    s = str(s if s is not None else '').strip().replace(',', '.')
    if not s: return None
    p = s.split(':')
    if len(p) > 3: raise ValueError(s)
    v = [float(x) for x in p]
    if any(x < 0 or x != x or x == float('inf') for x in v) or any(x >= 60 for x in v[1:]): raise ValueError(s)
    t = 0.0
    for x in v: t = t * 60 + x
    return t

def chu_tu_giay(t):
    if t is None: return ''
    t = round(float(t), 1); h, r = divmod(int(t), 3600); m, s = divmod(r, 60)
    le = f".{int(round((t - int(t)) * 10))}" if t != int(t) else ''
    return (f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}") + le

def khung_trong_lich(lich):
    """Danh sách khung (không trùng, còn tồn tại) của 1 lịch, đúng thứ tự hiện."""
    if not lich: return []
    ds = [m['f'] for m in sorted(lich.get('moc') or [], key=lambda m: m['a'])] if lich.get('kieu') == 'moc' else list(lich.get('ds') or [])
    return [f for f in dict.fromkeys(ds) if f and os.path.exists(f)]

def mo_ta_lich_khung(lich):
    if not lich: return ''
    if lich.get('kieu') == 'deu': return f"{len(lich.get('ds') or [])} khung, " + (f"mỗi khung ít nhất {chu_tu_giay(lich['giay'])}" if lich.get('giay') else 'chia đều cả video')
    if lich.get('kieu') == 'bai': return f"{len(lich.get('ds') or [])} khung, đổi theo bài hát"
    moc = sorted(lich.get('moc') or [], key=lambda m: m['a'])
    return f"{len(moc)} mốc (" + ', '.join(chu_tu_giay(m['a']) for m in moc[:5]) + ('...' if len(moc) > 5 else '') + ')'

# ---------- Khung đổi có hiệu ứng, mỗi khung chỉ dùng 1 lần trong video ----------
# tên hiển thị -> kiểu xfade (chỉ các kiểu giữ đúng phần trong suốt của khung PNG)
DOI_KHUNG = {
    'Mờ dần êm': 'fade', 'Ngẫu nhiên': '*', 'Đổi ngay': None, 'Tan hạt': 'dissolve',
    'Trượt sang trái': 'smoothleft', 'Trượt sang phải': 'smoothright', 'Trượt lên': 'smoothup', 'Trượt xuống': 'smoothdown',
    'Đẩy sang trái': 'slideleft', 'Đẩy sang phải': 'slideright', 'Đẩy lên': 'slideup', 'Đẩy xuống': 'slidedown',
    'Mở vòng tròn': 'circleopen', 'Khép vòng tròn': 'circleclose', 'Kim đồng hồ': 'radial', 'Mở cửa dọc': 'vertopen', 'Mở cửa ngang': 'horzopen', 'Khép cửa dọc': 'vertclose', 'Khép cửa ngang': 'horzclose',
    'Quét chéo': 'diagtl', 'Quét chéo ngược': 'diagbr', 'Rèm lá ngang': 'hlslice', 'Rèm lá dọc': 'vuslice', 'Gió thổi': 'hlwind',
}

def trang_thai_khung(lich, t0, t1, ds_bai=None):
    """Chia [t0, t1) thành các đoạn liền nhau [(a, b, (các khung đang hiện, dưới -> trên))]; () = không có khung."""
    if t1 - t0 < .05: return []
    kieu = lich.get('kieu')
    if kieu == 'moc':
        moc = sorted([m for m in lich.get('moc') or [] if m.get('f') and os.path.exists(m['f'])], key=lambda m: m['a'])
        iv = []
        for m in moc:
            b = m.get('b')
            if b is None: b = min([x['a'] for x in moc if x['a'] > m['a']] or [t1])
            a, b = max(t0, float(m['a'])), min(t1, float(b))
            if b - a >= .03: iv.append((m['f'], a, b))
        diem = sorted({t0, t1} | {x for _, a, b in iv for x in (a, b)})
        out = [(a, b, tuple(f for f, x, y in iv if x <= a + 1e-6 and y >= b - 1e-6)) for a, b in zip(diem, diem[1:]) if b - a > 1e-6]
    else:
        ds = khung_trong_lich(lich)
        if not ds: return []
        if kieu == 'bai' and ds_bai:      # nhiều bài hơn khung: chia đều số bài cho từng khung, không quay vòng
            bai = [(max(t0, bd), min(t1, bd + d)) for bd, d, _ in ds_bai]
            bai = [x for x in bai if x[1] - x[0] >= .05] or [(t0, t1)]
            M, K = len(bai), len(ds)
            out = [[a, b, (ds[i * K // M if M > K else i],)] for i, (a, b) in enumerate(bai)]
            out[0][0], out[-1][1] = t0, t1
            for x, y in zip(out, out[1:]): x[1] = y[0]
            out = [tuple(x) for x in out]
        else:                             # đổi sau mỗi N giây (khung cuối giữ tới hết video), hoặc chia đều cả video
            n = max(float(lich.get('giay') or 0), (t1 - t0) / len(ds))      # ít khung quá (2 khung x 5 phút cho video 70 phút) thì giãn đều ra, không để khung cuối đứng suốt phần còn lại
            out = [(t0 + i * n, min(t1, t0 + (i + 1) * n) if i < len(ds) - 1 else t1, (f,)) for i, f in enumerate(ds) if t0 + i * n < t1 - .05]
    gop = []
    for a, b, f in out:                   # gộp các đoạn liền nhau giống hệt nhau
        if gop and gop[-1][2] == f: gop[-1] = (gop[-1][0], b, f)
        else: gop.append((a, b, f))
    return gop if any(f for _, _, f in gop) else []

def chuan_bi_khung(lich, t0, t1, w, h, bo_cuc, thu_muc, ten, ds_bai=None, mo_cuoi=False, fps=30):
    """Vẽ sẵn ảnh cho từng lần đổi khung. mo_cuoi: có Outro -> khung cuối cũng rút ra êm.
    Trả về dict(file, a, b, so) cho loc_khung_lich, hoặc None nếu không có gì để hiện."""
    import numpy as np
    from PIL import Image
    tt = trang_thai_khung(lich, t0, t1, ds_bai)
    if not tt: return None
    co = _xfade_ho_tro()
    kieu = DOI_KHUNG.get(lich.get('doi') or 'Mờ dần êm', 'fade')
    Tm = max(.1, min(3.0, float(lich.get('tg_doi') or .8)))
    if mo_cuoi and tt[-1][2] and kieu:
        a, b, f = tt.pop(); T = min(Tm, (b - a) * .45)
        tt += [(a, b - T, f), (b - T, b, ())]
    elif not mo_cuoi: a, b, f = tt[-1]; tt[-1] = (a, b + 60, f)      # không có Outro: giữ khung cuối tới tận hết video
    ks = _num_bc(bo_cuc, 'khung_scale', 100, 20, 300) / 100.0
    kx, ky = _num_bc(bo_cuc, 'khung_x', 50, -100, 200) / 100.0, _num_bc(bo_cuc, 'khung_y', 50, -100, 200) / 100.0
    fw, fh = max(2, int(w * ks) // 2 * 2), max(2, int(h * ks) // 2 * 2)
    nho = {}
    def anh(fs):
        if fs not in nho:
            im = Image.new('RGBA', (w, h), (0, 0, 0, 0))
            for f in fs:
                lop = Image.new('RGBA', (w, h), (0, 0, 0, 0))
                try:
                    with Image.open(f) as g: lop.paste(g.convert('RGBA').resize((fw, fh), Image.LANCZOS), (int(round(w * kx - fw / 2.0)), int(round(h * ky - fh / 2.0))))
                except Exception as e: print(f"⚠️ Không đọc được khung {os.path.basename(f)}: {str(e)[:100]}"); continue
                im = Image.alpha_composite(im, lop)
            a = np.array(im)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (2, 0), (-2, 0), (0, 2), (0, -2)):      # loang màu ra ngoài mép -> viền khung không bị quầng đen
                s = np.roll(a, (dy, dx), (0, 1)); m = (a[..., 3] == 0) & (s[..., 3] > 0) & (a[..., :3].sum(-1) == 0)
                a[m, :3] = s[m, :3]
            nho.clear() if len(nho) > 3 else None
            nho[fs] = a
        return nho[fs]
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    def clip(i, A, B, T, k):
        """Đoạn hình động A -> B rất ngắn (nền trong suốt), khung hình cuối là ảnh B để giữ yên tới lần đổi sau."""
        goc = os.path.join(thu_muc, f"{ten}_{i}"); out_ = goc + ".mkv"
        n = int(math.ceil(T * fps)) + 2 if T else 1
        ds_png = [goc + "a.png", goc + "b.png"] if T else [goc + "b.png"]
        for p, x in zip(ds_png, (A, B) if T else (B,)): Image.fromarray(x, 'RGBA').save(p, compress_level=1)
        inp = []
        for p in ds_png: inp += ["-threads", "1", "-i", p]
        keo = f"format=yuva420p,loop=loop={n + 3}:size=1:start=0,settb=AVTB,setpts=N/{fps}/TB,fps={fps}"      # đọc ảnh đúng 1 lần
        fc = (f"[0:v]{keo}[a];[1:v]{keo}[b];[a][b]xfade=transition={k}:duration={T:.3f}:offset=0,format=yuva420p[o]" if T else "[0:v]format=yuva420p[o]")
        r = subprocess.run([FFMPEG_EXE, "-y", "-nostdin", "-v", "error"] + inp + ["-filter_complex", fc, "-map", "[o]", "-frames:v", str(n), "-c:v", "ffv1", "-level", "3", "-g", "1", "-slices", "4", out_],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags)
        for p in ds_png:
            try: os.remove(p)
            except Exception: pass
        if r.returncode != 0: raise RuntimeError("không dựng được hình đổi khung: " + r.stderr.decode(errors='ignore')[-200:])
        return os.path.basename(out_)
    out, truoc = [], ()
    for i, (a, b, f) in enumerate(tt):
        if i == 0 and not f: continue
        k = kieu
        if k == '*': k = random.choice([v for v in DOI_KHUNG.values() if v and v != '*' and v in co] or ['fade'])
        if k and k not in co: k = 'fade'
        T = 0 if (not k or (not out and a <= .01)) else min(Tm, (b - a) * .9 if not f else (b - a) * .45)      # khung có ngay từ giây 0 thì hiện luôn
        A, B = anh(truoc), anh(f)
        if T < .07: ten_clip = clip(i, None, B, 0, '')
        else:
            A2, B2 = A.copy(), B.copy()      # chỗ trong suốt mượn màu của ảnh kia -> lúc mờ dần không bị xám đen
            m = A[..., 3] == 0; A2[m, :3] = B[m, :3]
            m = (B[..., 3] == 0) & (B[..., :3].sum(-1) == 0); B2[m, :3] = A[m, :3]
            ten_clip = clip(i, A2, B2, T, k)
        out.append((a, b if f else min(b, a + T + .04), ten_clip))
        truoc = f
    if not out: return None
    # Gom thành 1 luồng duy nhất: ffmpeg chỉ giữ 1 khung trong RAM tại mỗi thời điểm, dù video dùng bao nhiêu khung
    ds_file = os.path.abspath(os.path.join(thu_muc, f"{ten}_ds.txt"))
    with open(ds_file, 'w', encoding='utf-8') as g:
        g.write("ffconcat version 1.0\n")
        for j, (a, b, t) in enumerate(out):
            g.write(f"file '{t}'\n" + (f"duration {out[j + 1][0] - a:.6f}\n" if j + 1 < len(out) else ''))
    return {'file': ds_file, 'a': out[0][0], 'b': out[-1][1], 'so': len(out)}

def loc_khung_lich(goi, vao, idx):
    """Bộ lọc đè luồng khung đã gom sẵn. Trả về (dòng lọc, tham số input, số input, nhãn cuối)."""
    if not goi: return [], [], 0, vao
    inp = ["-threads", "1", "-f", "concat", "-safe", "0", "-i", goi['file']]
    return [f"[{idx}:v]setpts=PTS-STARTPTS+{goi['a']:.3f}/TB[khl];[{vao}][khl]overlay=0:0:eof_action=repeat:enable='gte(t,{goi['a']:.3f})*lt(t,{goi['b']:.3f})'[khr]"], inp, 1, "khr"

def loc_logo_em(idx, w, vao, pos, pct, bo_cuc, t0, t1, fps, co_dau, co_cuoi):
    """Logo hiện / tắt mờ dần nửa giây ở sát Intro / Outro thay vì bật tắt đột ngột."""
    mau = _logo_filter(idx, w, "IN", "OUT", pos, pct, bo_cuc)
    phong = mau.split("format=rgba[lgo]")[0]; vt = mau.split("[lgo]overlay=")[1].split(":shortest=1")[0]
    n = int(fps * .5) + 3
    keo = lambda st: f"loop=loop={n}:size=1:start=0,settb=AVTB,setpts=N/{fps}/TB+{st:.3f}/TB"
    cuoi = t1 - .5 if co_cuoi else t1
    dong = [f"{phong}format=yuva420p" + (",split[lgA][lgB]" if co_cuoi else "[lgA]")]
    dong.append(f"[lgA]{keo(t0) + f',fade=t=in:st={t0:.3f}:d=0.5:alpha=1' if co_dau else 'null'}[lgC];[{vao}][lgC]overlay={vt}:eof_action=repeat:enable='gte(t,{t0:.3f})*lt(t,{cuoi:.3f})'[lgk]")
    if co_cuoi:
        dong.append(f"[lgB]{keo(cuoi)},fade=t=out:st={cuoi:.3f}:d=0.5:alpha=1[lgD];[lgk][lgD]overlay={vt}:eof_action=repeat:enable='gte(t,{cuoi:.3f})*lt(t,{t1:.3f})'[lgk2]")
        return ";".join(dong), "lgk2"
    return ";".join(dong), "lgk"

# =========================================================================
# NHÃN DÁN SÓNG NHẠC + HIỆU ỨNG VIDEO + CHUYỂN TIẾP
# - Sóng nhạc: phân tích NHẠC THẬT của video rồi vẽ từng khung hình, bơm thẳng vào ffmpeg ở bước đóng gói cuối.
# - Hiệu ứng video (màu phim, tuyết, mưa...): dựng 1 lần vào video nền nên gần như không tốn thêm thời gian.
# - Hiệu ứng "theo nhịp" : phải chạy theo cả bài nhạc nên dựng ở bước đóng gói cuối (như lời bài hát).
# =========================================================================
HIEU_UNG_DIR = os.path.join(WORKSPACE_DIR, "HieuUng")      # bộ nhớ đệm các lớp hạt (tuyết, mưa...)
THUMB_DIR = os.path.join(PREVIEW_DIR, "thumbs")
os.makedirs(HIEU_UNG_DIR, exist_ok=True)
os.makedirs(THUMB_DIR, exist_ok=True)
_HAT_LOCK = threading.Lock()

# ---------------------------- CHUYỂN TIẾP ----------------------------
# tên hiển thị -> tên kiểu xfade của ffmpeg (None = kiểu riêng có sẵn từ trước)
CHUYEN_TIEP = {
    'Mờ êm ái': 'fade', 'Tối thui': None, 'Chớp sáng': None, 'Cắt cái rụp': None, 'Ngẫu nhiên': '*',
    'Mờ nhanh': 'fadefast', 'Mờ chậm': 'fadeslow', 'Mờ qua đen trắng': 'fadegrays', 'Tan hạt': 'dissolve', 'Nhòe ngang': 'hblur', 'Vỡ ô vuông': 'pixelize',
    'Phóng to xuyên qua': 'zoomin', 'Khoảng cách màu': 'distance',
    'Đẩy sang trái': 'slideleft', 'Đẩy sang phải': 'slideright', 'Đẩy lên': 'slideup', 'Đẩy xuống': 'slidedown',
    'Lướt mềm sang trái': 'smoothleft', 'Lướt mềm sang phải': 'smoothright', 'Lướt mềm lên': 'smoothup', 'Lướt mềm xuống': 'smoothdown',
    'Gạt sang trái': 'wipeleft', 'Gạt sang phải': 'wiperight', 'Gạt lên': 'wipeup', 'Gạt xuống': 'wipedown',
    'Gạt chéo góc trên trái': 'wipetl', 'Gạt chéo góc trên phải': 'wipetr', 'Gạt chéo góc dưới trái': 'wipebl', 'Gạt chéo góc dưới phải': 'wipebr',
    'Vòng tròn mở': 'circleopen', 'Vòng tròn khép': 'circleclose', 'Tròn thu rồi bung': 'circlecrop', 'Khung thu rồi bung': 'rectcrop', 'Kim đồng hồ': 'radial',
    'Mở cửa dọc': 'vertopen', 'Khép cửa dọc': 'vertclose', 'Mở cửa ngang': 'horzopen', 'Khép cửa ngang': 'horzclose',
    'Chéo mềm trên trái': 'diagtl', 'Chéo mềm trên phải': 'diagtr', 'Chéo mềm dưới trái': 'diagbl', 'Chéo mềm dưới phải': 'diagbr',
    'Rèm lá sang trái': 'hlslice', 'Rèm lá sang phải': 'hrslice', 'Rèm lá lên': 'vuslice', 'Rèm lá xuống': 'vdslice',
    'Gió thổi trái': 'hlwind', 'Gió thổi phải': 'hrwind', 'Gió thổi lên': 'vuwind', 'Gió thổi xuống': 'vdwind',
    'Ép dẹp ngang': 'squeezeh', 'Ép dẹp dọc': 'squeezev',
    'Phủ từ phải': 'coverleft', 'Phủ từ trái': 'coverright', 'Phủ từ dưới': 'coverup', 'Phủ từ trên': 'coverdown',
    'Lật lộ sang trái': 'revealleft', 'Lật lộ sang phải': 'revealright', 'Lật lộ lên': 'revealup', 'Lật lộ xuống': 'revealdown',
}
_XFADE_CO = None

def _xfade_ho_tro():
    """Các kiểu xfade mà bản ffmpeg đang dùng thật sự có (bản cũ thiếu vài kiểu mới)."""
    global _XFADE_CO
    if _XFADE_CO is None:
        try:
            flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            r = subprocess.run([FFMPEG_EXE, "-hide_banner", "-h", "filter=xfade"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
            _XFADE_CO = set(re.findall(r'^\s{4,}(\w+)\s+-?\d+\s', (r.stdout + r.stderr).decode(errors='ignore'), re.M)) or {'fade'}
        except Exception:
            _XFADE_CO = {'fade'}
    return _XFADE_CO

def la_xfade(hieu_ung):
    return bool(CHUYEN_TIEP.get(hieu_ung))

def ten_xfade(hieu_ung):
    """Tên xfade để đưa vào ffmpeg. 'Ngẫu nhiên' -> mỗi lần gọi (mỗi điểm nối) bốc 1 kiểu; kiểu ffmpeg không có -> mờ."""
    co = _xfade_ho_tro()
    k = CHUYEN_TIEP.get(hieu_ung) or 'fade'
    if k == '*':
        k = random.choice([v for v in CHUYEN_TIEP.values() if v and v != '*' and v in co] or ['fade'])
    return k if k in co else 'fade'

# ---------------------------- PHÂN TÍCH NHẠC ----------------------------
SO_DAI = 64      # số dải tần

def phan_tich_nhac(path, fps, bat_dau=0.0, dai=None):
    """Đọc nhạc theo dòng (không nạp cả file vào RAM) -> độ lớn 64 dải tần, dạng sóng và nhịp trầm cho TỪNG khung hình."""
    import numpy as np
    sr, N = 22050, 2048
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    cmd = [FFMPEG_EXE, "-nostdin", "-v", "error"] + (["-ss", f"{bat_dau:.3f}"] if bat_dau > 0 else []) + ["-i", path]
    cmd += (["-t", f"{dai:.3f}"] if dai else []) + ["-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, creationflags=flags)
    hz = np.fft.rfftfreq(N, 1.0 / sr)
    tam = np.geomspace(45, 9000, SO_DAI + 2)
    M = np.zeros((len(hz), SO_DAI), np.float32)
    for b in range(SO_DAI):
        rong = max(tam[b + 2] - tam[b], 3 * hz[1]) / 2.0
        c = np.clip(1 - np.abs(hz - tam[b + 1]) / rong, 0, None)
        M[:, b] = c / max(c.sum(), 1e-6)
    nghieng = 3.0 * np.log2(tam[1:-1] / 200.0)           # bù cho dải cao vốn nhỏ hơn dải trầm
    han = np.hanning(N).astype(np.float32)
    hop = sr / float(fps)
    buf, goc = np.zeros(N // 2, np.float32), -(N // 2)    # goc = vị trí mẫu của buf[0]
    k, db_all, song_all, het = 0, [], [], False
    while not het:
        raw = proc.stdout.read(sr * 2 * 8)
        if len(raw) < 2:
            het = True
            buf = np.concatenate([buf, np.zeros(N // 2, np.float32)])
        else:
            buf = np.concatenate([buf, np.frombuffer(raw[:len(raw) // 2 * 2], '<i2').astype(np.float32) / 32768.0])
        vt = []
        while int(k * hop) - N // 2 - goc + N <= len(buf):
            vt.append(int(k * hop) - N // 2 - goc)
            k += 1
        if vt:
            kh = buf[np.asarray(vt)[:, None] + np.arange(N)[None, :]]
            mag = np.abs(np.fft.rfft(kh * han, axis=1)).astype(np.float32) @ M
            db_all.append((20 * np.log10(mag + 1e-4) + nghieng).astype(np.float32))
            song_all.append(np.clip(kh.reshape(len(vt), 256, N // 256).mean(2) * 127, -127, 127).astype(np.int8))
            bo = max(0, int(k * hop) - N // 2 - goc)
            buf, goc = buf[bo:].copy(), goc + bo
    try: proc.stdout.close(); proc.wait(timeout=5)
    except Exception: pass
    if not db_all:
        raise RuntimeError("không đọc được nhạc để vẽ sóng")
    db, song = np.concatenate(db_all), np.concatenate(song_all)
    F = len(db)
    # tự cân âm lượng: bài nhỏ hay bài to thì sóng vẫn nhảy đủ cao
    dinh, ref, cur = db.max(1), np.empty(F, np.float32), -200.0
    for i in range(F - 1, -1, -1):
        cur = max(float(dinh[i]), cur - 0.12); ref[i] = cur
    for i in range(F):
        cur = max(float(ref[i]), (cur if i else -200.0) - 0.12); ref[i] = cur
    ref = np.maximum(ref, -8.0)
    muc = np.clip((db - ref[:, None] + 38.0) / 38.0, 0, 1) ** 1.7
    out, truoc = np.empty((F, SO_DAI), np.uint8), np.zeros(SO_DAI, np.float32)
    len_, xuong = 1 - 0.28 ** (30.0 / fps), 1 - 0.80 ** (30.0 / fps)
    for i in range(F):                                    # lên nhanh, xuống êm
        m = muc[i]
        truoc = truoc + (m - truoc) * np.where(m > truoc, len_, xuong)
        out[i] = truoc * 255
    tram = muc[:, 1:12].mean(1)
    w = max(3, int(fps * 0.9))
    tb = np.convolve(np.pad(tram, (w, 0), mode='edge'), np.ones(w) / w, 'full')[w:w + F]
    dot = np.clip((tram - tb * 1.04) * 3.4, 0, 1)
    nhip, cur, giam = np.empty(F, np.float32), 0.0, 0.80 ** (30.0 / fps)
    for i in range(F):
        cur = max(float(dot[i]), cur * giam); nhip[i] = cur
    return {'fps': fps, 'n': F, 'dai': out, 'song': song, 'nhip': nhip}

def nhac_gia(n, fps):
    """Nhạc giả lập (lặp kín) dùng cho ảnh minh hoạ và khi chưa nạp bài nhạc nào."""
    import numpy as np
    rs = np.random.RandomState(7)
    t = np.arange(n) / float(n) * 2 * np.pi
    b = np.arange(SO_DAI)
    v = np.zeros((n, SO_DAI), np.float32)
    for k in range(1, 7):
        v += np.sin(t[:, None] * k + rs.rand(SO_DAI)[None, :] * 6.28) * rs.rand(SO_DAI)[None, :] / (0.6 + 0.35 * k)
    so_nhip = max(1, round(n / fps * 2))
    nhip = np.exp(-((np.arange(n) / float(n) * so_nhip) % 1.0) * 3.5).astype(np.float32)
    v = np.clip(0.40 + 0.20 * v + nhip[:, None] * 0.35 * np.exp(-b / 14.0)[None, :], 0.04, 1)
    x = np.linspace(0, 6.28, 256)
    song = sum(np.sin(x[None, :] * f + t[:, None] * s) * a for f, s, a in ((3, 2, .4), (7, -3, .3), (13, 5, .2)))
    return {'fps': fps, 'n': n, 'dai': (v * 255).astype(np.uint8), 'song': (song * (40 + 80 * nhip[:, None])).astype(np.int8), 'nhip': nhip}

# ---------------------------- CÁC KIỂU SÓNG NHẠC ----------------------------
MAU_SONG = {
    'goc': ('Theo mẫu', None), 'trang': ('Trắng', ['#FFFFFF']), 'xanhngoc': ('Xanh ngọc', ['#22D3EE']), 'vang': ('Vàng', ['#FFD400']),
    'hong': ('Hồng', ['#FF4D8D']), 'tim': ('Tím', ['#A78BFA']), 'xanhla': ('Xanh lá', ['#4ADE80']), 'do': ('Đỏ', ['#FF3B3B']), 'den': ('Đen', ['#111111']),
    'xanhtim': ('Xanh → tím', ['#22D3EE', '#6366F1', '#D946EF']), 'hoanghon': ('Hoàng hôn', ['#FFD400', '#FF7A18', '#FF2D78']),
    'lua': ('Lửa', ['#FFE066', '#FF8A00', '#E11D1D']), 'dai_duong': ('Đại dương', ['#A5F3FC', '#0EA5E9', '#1D4ED8']),
    'cauvong': ('Cầu vồng', ['#FF3B3B', '#FFB000', '#FFF000', '#4ADE80', '#22D3EE', '#6366F1', '#E879F9']),
}

def _s(ten, loai, mau, ti_le, rong, y=72, **kw):
    return dict(ten=ten, loai=loai, mau=mau, ti_le=ti_le, rong=rong, y=y, **kw)

_T, _CV = ['#FFFFFF'], MAU_SONG['cauvong'][1]
# loai: thanh = cột, tron = vòng tròn, duong = dải lụa, nui = mảng đầy, tim = điện tim, loa = chiếc loa.
# nut = thanh điều khiển trình phát phía dưới; the = thẻ có nền; dia = đĩa quay ở giữa / bên trái
KIEU_SONG = {
    'song_xanh':   _s('Sóng xanh mảnh', 'thanh', ['#0E7490', '#67E8F9', '#FFFFFF', '#67E8F9', '#0E7490'], .26, 50, n=61, day=.45, bop=1, rang=.5),
    'thanh_trang': _s('Thanh trắng đối xứng', 'thanh', _T, .26, 46, n=27, day=.5, tron=1, rang=.45),
    'nang_trang':  _s('Viên nang trắng', 'thanh', _T, .30, 48, n=17, day=.62, tron=1, bop=1, rang=.2),
    'nang_xam':    _s('Viên nang bạc', 'thanh', ['#9CA3AF', '#F3F4F6', '#9CA3AF'], .22, 46, n=31, day=.6, tron=1, rang=.5),
    'neon_xanh':   _s('Xung neon xanh', 'thanh', ['#06B6D4', '#22D3EE', '#A5F3FC', '#22D3EE', '#06B6D4'], .34, 56, n=71, day=.4, bop=1, rang=.6, sang=1),
    'neon_hong':   _s('Xung hồng tím nền đen', 'thanh', ['#D946EF', '#6366F1', '#22D3EE', '#6366F1', '#D946EF'], .36, 52, n=57, day=.4, bop=1, rang=.5, sang=1, nen='#05060A'),
    'vang_xanh':   _s('Vàng chuyển xanh', 'thanh', ['#FFB000', '#FFD400', '#2DD4BF', '#22D3EE'], .36, 54, n=53, day=.5, tron=1, rang=.7, hai=1),
    'soi_vang':    _s('Sợi vàng', 'thanh', ['#B45309', '#FBBF24', '#B45309'], .22, 46, n=75, day=.36, bop=1, rang=.8),
    'tia_xanh':    _s('Tia sáng ngang', 'thanh', ['#0891B2', '#67E8F9', '#FFFFFF', '#67E8F9', '#0891B2'], .16, 62, n=121, day=.7, bop=3, sang=1, rang=.3),
    'lua_chay':    _s('Cột lửa', 'thanh', MAU_SONG['lua'][1], .34, 48, n=37, day=.6, tron=1, rang=.5, doc=1),
    'cot_ngoc':    _s('Cột xanh ngọc', 'thanh', ['#2DD4BF'], .34, 46, n=22, day=.34, rang=.8),
    'ma_vach':     _s('Mã vạch', 'thanh', ['#E5E7EB', '#6B7280', '#F9FAFB', '#9CA3AF'], .40, 46, n=43, day=.72, rang=.9, toi_thieu=.12),
    'cot_xam':     _s('Cột đứng bạc', 'thanh', ['#D1D5DB'], .24, 46, n=36, day=.7, neo='duoi', tu='thuan'),
    'chan_lua':    _s('Chân sóng lửa', 'thanh', MAU_SONG['lua'][1], .16, 56, n=64, day=.7, neo='duoi', doc=1, y=90),
    'cot_neon':    _s('Cột neon cầu vồng', 'thanh', _CV, .30, 60, n=40, day=.6, neo='duoi', tu='thuan', sang=1, tron=1),
    'guong':       _s('Cột soi gương', 'thanh', ['#22D3EE', '#A78BFA', '#FF4D8D'], .32, 56, n=44, day=.62, neo='guong', tu='thuan'),
    'led':         _s('Đèn LED', 'thanh', ['#EF4444', '#FACC15', '#22C55E', '#22C55E'], .36, 44, n=26, day=.8, neo='duoi', tu='thuan', led=14, doc=1),
    'nui_xanh':    _s('Ngọn núi xanh', 'nui', ['#60A5FA', '#1D4ED8'], .28, 52, tu='thuan'),
    'nui_cauvong': _s('Cực quang', 'nui', _CV, .26, 70, ngang=1),
    'dai_lua':     _s('Dải lụa xanh tím', 'duong', ['#1D4ED8', '#22D3EE', '#A855F7', '#3B82F6'], .34, 66, so=4),
    'song_bien':   _s('Sóng mảnh uốn lượn', 'duong', ['#FFFFFF', '#93C5FD', '#FFFFFF'], .26, 60, so=3, manh=1),
    'nhip_tim':    _s('Nhịp tim', 'tim', ['#22C55E'], .34, 48),
    'vong_trang':  _s('Vòng tròn trắng', 'tron', _T, 1, 24, 45, n=72, day=.45, tam=.60),
    'vong_cv':     _s('Vòng cầu vồng', 'tron', _CV, 1, 26, 45, n=90, day=.55, tam=.62, sang=1),
    'tia_no':      _s('Tia nổ', 'tron', _T, 1, 26, 45, n=60, day=.62, tam=.34, rang=.5),
    'dia_mau':     _s('Đĩa than + vòng sóng', 'tron', ['#FF7A18', '#FF2D78', '#6366F1', '#22D3EE', '#FF7A18'], 1, 26, 45, n=80, day=.5, tam=.70, sang=1, dia='than'),
    'dia_cd':      _s('Đĩa CD ánh bạc', 'tron', ['#E5E7EB'], 1, 24, 45, n=96, day=.5, tam=.80, dia='cd'),
    'dia_phat':    _s('Đĩa than đang phát', 'dia_phat', _T, .30, 42, 78, dia='than'),
    'nut_led':     _s('LED + trình phát', 'thanh', _T, .62, 34, 70, n=24, day=.8, neo='duoi', led=12, tu='doi', nut=1),
    'nut_cot':     _s('Cột + trình phát', 'thanh', _T, .60, 34, 70, n=24, day=.5, neo='duoi', rang=.6, nut=1),
    'nut_song':    _s('Sóng + tiến độ bài', 'thanh', _T, .52, 36, 72, n=41, day=.5, tron=1, bop=1, rang=.5, nut=2),
    'nut_tim':     _s('Hồng + trái tim', 'thanh', ['#F472B6', '#E879F9'], .42, 40, 76, n=34, day=.7, neo='duoi', tu='doi', nut=3),
    'nut_toigian': _s('Tên bài + tiến độ', 'trong', _T, .30, 40, 80, nut=4),
    'the_kinh':    _s('Thẻ đang phát', 'thanh', _T, .40, 42, 76, n=34, day=.55, tron=1, rang=.6, the='#14161C'),
    'the_vang':    _s('Thẻ vàng kim', 'thanh', ['#FDE68A', '#F59E0B'], .40, 42, 76, n=34, day=.55, tron=1, rang=.6, the='#1C1404'),
    'loa':         _s('Chiếc loa', 'loa', _T, .80, 16, 50),
}
DO_NHAY_SONG = {0.7: 'Nhẹ', 1.0: 'Vừa', 1.3: 'Mạnh', 1.6: 'Rất mạnh'}

def _rgb(h):
    h = h.lstrip('#')
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))

def _dai_mau(stops, p):
    """Chuyển sắc: p (0..1, mảng bất kỳ) -> màu RGB uint8."""
    import numpy as np
    c = np.array([_rgb(s) for s in stops], np.float32)
    if len(c) == 1:
        c = np.repeat(c, 2, 0)
    x = np.linspace(0, 1, len(c))
    return np.stack([np.interp(p, x, c[:, k]) for k in range(3)], -1).astype(np.uint8)

def _font_song(co, dam=False, text=''):
    from PIL import ImageFont
    win = os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'Fonts')
    ds = []
    if any(0x0E00 <= ord(c) <= 0x0E7F for c in text): ds += ['LeelawUI.ttf', 'tahoma.ttf']
    if any(0xAC00 <= ord(c) <= 0xD7AF for c in text): ds += ['malgunbd.ttf' if dam else 'malgun.ttf', 'NotoSansCJK-Regular.ttc']
    if any(_la_cjk(c) for c in text): ds += ['YuGothB.ttc' if dam else 'YuGothR.ttc', 'msyh.ttc', 'meiryo.ttc', 'NotoSansCJK-Regular.ttc']
    ds += (['segoeuib.ttf', 'arialbd.ttf', 'DejaVuSans-Bold.ttf'] if dam else ['segoeui.ttf', 'arial.ttf', 'DejaVuSans.ttf'])
    for f in ds:
        for p in (os.path.join(win, f), f):
            try: return ImageFont.truetype(p, max(8, int(co)))
            except Exception: continue
    return ImageFont.load_default()

def _ten_bai_dep(p):
    t = os.path.splitext(os.path.basename(p))[0].replace('_', ' ').strip()
    return re.sub(r'^\d{1,3}\s*[-.)]\s*', '', t).strip() or t

def _ve_icon(d, ten, x, y, s, mau):
    """Vẽ 1 biểu tượng trình phát, tâm (x, y), cỡ s."""
    r, lw = s / 2.0, max(1, int(s * .11))
    if ten in ('truoc', 'sau'):
        k = 1 if ten == 'sau' else -1
        d.polygon([(x - k * r * .7, y - r * .7), (x - k * r * .7, y + r * .7), (x + k * r * .45, y)], fill=mau)
        d.rectangle(sorted_box(x + k * r * .48, y - r * .7, x + k * r * .74, y + r * .7), fill=mau)
    elif ten in ('dung_tron', 'dung_dac'):
        if ten == 'dung_dac':
            d.ellipse([x - r, y - r, x + r, y + r], fill=mau)
            m2 = (20, 20, 24, 255)
        else:
            d.ellipse([x - r, y - r, x + r, y + r], outline=mau, width=lw)
            m2 = mau
        for k in (-1, 1):
            d.rounded_rectangle(sorted_box(x + k * r * .12, y - r * .42, x + k * r * .38, y + r * .42), radius=r * .06, fill=m2)
    elif ten == 'tron_bai':
        d.line([(x - r * .8, y - r * .45), (x - r * .35, y - r * .45), (x + r * .3, y + r * .45), (x + r * .7, y + r * .45)], fill=mau, width=lw, joint='curve')
        d.line([(x - r * .8, y + r * .45), (x - r * .35, y + r * .45), (x + r * .3, y - r * .45), (x + r * .7, y - r * .45)], fill=mau, width=lw, joint='curve')
        for k in (-1, 1):
            d.polygon([(x + r * .6, y + k * r * .45 - r * .28), (x + r * .6, y + k * r * .45 + r * .28), (x + r, y + k * r * .45)], fill=mau)
    elif ten == 'lap':
        d.rounded_rectangle([x - r * .8, y - r * .5, x + r * .8, y + r * .5], radius=r * .45, outline=mau, width=lw)
        d.polygon([(x - r * .05, y - r * .85), (x - r * .05, y - r * .15), (x + r * .45, y - r * .5)], fill=mau)
    elif ten == 'tim':
        pts = []
        for i in range(60):
            a = i / 60.0 * 2 * math.pi
            pts.append((x + r * .058 * 16 * math.sin(a) ** 3, y - r * .058 * (13 * math.cos(a) - 5 * math.cos(2 * a) - 2 * math.cos(3 * a) - math.cos(4 * a))))
        d.polygon(pts, fill=mau)
    elif ten == 'cong':
        d.line([(x - r * .6, y), (x + r * .6, y)], fill=mau, width=lw)
        d.line([(x, y - r * .6), (x, y + r * .6)], fill=mau, width=lw)
    elif ten == 'not':
        d.ellipse([x - r * .75, y + r * .25, x - r * .15, y + r * .75], fill=mau)
        d.ellipse([x + r * .15, y + r * .1, x + r * .75, y + r * .6], fill=mau)
        d.line([(x - r * .2, y + r * .5), (x - r * .2, y - r * .6), (x + r * .7, y - r * .8), (x + r * .7, y + r * .35)], fill=mau, width=lw, joint='curve')
        d.line([(x - r * .2, y - r * .45), (x + r * .7, y - r * .65)], fill=mau, width=int(lw * 1.8))

def sorted_box(x0, y0, x1, y1):
    return [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]

def _ve_dia(dk, loai):
    """Ảnh đĩa than / đĩa CD (RGBA, dk x dk)."""
    import numpy as np
    from PIL import Image
    y, x = np.mgrid[0:dk, 0:dk].astype(np.float32)
    c = (dk - 1) / 2.0
    r, g = np.hypot(x - c, y - c) / (dk / 2.0), np.arctan2(y - c, x - c)
    if loai == 'cd':
        v = 175 + 70 * np.cos(2 * g + .6) ** 3 + 14 * np.sin(r * dk * .9)
        rgb = np.stack([v + 34 * np.cos(4 * g + p + r * 5) * (np.abs(np.cos(2 * g)) > .5) for p in (0, 2.1, 4.2)], -1)
        rgb[r < .30] = (226, 230, 236); rgb[r < .22] = (28, 30, 36); rgb[r < .13] = (236, 238, 242); rgb[r < .06] = (15, 16, 20)
    else:
        v = 24 + 9 * np.sin(r * dk * .8) + 46 * np.clip(np.cos(2 * g - .8), 0, 1) ** 12
        rgb = np.repeat(v[..., None], 3, -1)
        nh = r < .40
        rgb[nh] = _dai_mau(['#FF7A18', '#FF2D78', '#6366F1'], (np.sin(g[nh]) * r[nh] * 1.25 + .5).clip(0, 1))
        rgb[(r < .40) & (r > .375)] = (250, 250, 250); rgb[(r > .15) & (r < .165)] = (255, 255, 255)
        rgb[r < .055] = (15, 16, 20)
    a = np.clip((1 - r) * dk / 2.0, 0, 1) * 255
    return Image.fromarray(np.dstack([rgb.clip(0, 255), a]).astype(np.uint8), 'RGBA')

# ---------- Bộ sóng nhạc vẽ bằng nét (cassette, loa đài, kim VU, trái tim...) ----------
KIEU_SONG.update({
    'now_thanh':   _s('Now Playing + cột nhảy', 've', ['#22D3EE'], .20, 44, 84),
    'now_dam':     _s('Now Playing chữ lớn', 've', ['#FF4D8D', '#FFD400'], .34, 44, 74),
    'now_vien':    _s('Now Playing viên thuốc', 've', ['#4ADE80'], .15, 40, 88),
    'now_doc':     _s('Thẻ dọc Now Playing', 've', ['#A78BFA', '#F472B6'], 1.36, 24, 50),
    'ca_bai':      _s('Dạng sóng cả bài', 've', ['#FF7A18', '#FF2D78'], .26, 62, 80),
    'vong_tiendo': _s('Vòng tiến độ bài hát', 've', ['#22D3EE', '#A78BFA'], 1, 20, 45),
    'cassette':    _s('Băng cassette', 've', ['#FF7A18', '#FF2D78', '#6366F1'], .64, 34, 62),
    'loa_dai':     _s('Đài cát-xét', 've', ['#22D3EE', '#4ADE80'], .52, 42, 66),
    'kim_vu':      _s('Đồng hồ kim VU', 've', ['#FDE68A'], .42, 40, 74),
    'loa_thung':   _s('Cặp loa thùng', 've', ['#F59E0B'], .62, 36, 62),
    'tai_nghe':    _s('Tai nghe + sóng', 've', ['#FFFFFF', '#22D3EE'], .86, 24, 50),
    'micro':       _s('Micro phát sóng', 've', ['#FF4D8D', '#A78BFA'], .70, 28, 52),
    'tim_song':    _s('Trái tim tỏa sóng', 've', ['#FF4D8D', '#FF8FB8'], 1, 24, 46),
    'sao_song':    _s('Ngôi sao tỏa sóng', 've', ['#FFD400', '#FF8A00'], 1, 24, 46),
    'luc_giac':    _s('Lục giác nhảy nhịp', 've', ['#22D3EE', '#6366F1', '#D946EF'], 1, 24, 46),
    'ban_nguyet':  _s('Bán nguyệt mặt trời', 've', ['#FFD400', '#FF7A18', '#FF2D78'], .54, 46, 70),
    'vong_cung':   _s('Cung tròn lồng nhau', 've', ['#FF2D78', '#FFB000', '#4ADE80', '#22D3EE', '#A78BFA'], 1, 24, 46),
    'vong_kep':    _s('Vòng đôi trong ngoài', 've', ['#22D3EE', '#D946EF', '#22D3EE'], 1, 26, 46),
    'xoan_oc':     _s('Xoắn ốc', 've', ['#FFD400', '#FF2D78', '#6366F1'], 1, 24, 46),
    'dao_dong':    _s('Máy hiện sóng', 've', ['#39FF14'], .34, 50),
    'ba_soi':      _s('Ba sợi dao động', 've', ['#FF2D78', '#FFD400', '#22D3EE'], .30, 58),
    'dna':         _s('Chuỗi xoắn kép', 've', ['#22D3EE', '#FF4D8D'], .28, 58),
    'cham_luoi':   _s('Lưới chấm tròn', 've', ['#22D3EE', '#A78BFA', '#FF4D8D'], .36, 48),
    'cham_song':   _s('Hạt ngọc nhấp nhô', 've', ['#FFFFFF', '#FBCFE8', '#FFFFFF'], .24, 52),
    'cot_3d':      _s('Cột khối 3D', 've', ['#22D3EE', '#6366F1'], .42, 50, 74),
    'kim_cuong':   _s('Hình thoi nối nhau', 've', ['#A5F3FC', '#60A5FA', '#A5F3FC'], .24, 50),
    'dan_piano':   _s('Phím đàn piano', 've', ['#FF4D8D', '#FFD400'], .34, 48, 78),
    'cot_dinh':    _s('Cột có nắp rơi', 've', ['#4ADE80', '#FACC15'], .34, 48, 76),
    'thanh_pho':   _s('Thành phố đêm', 've', ['#FDE68A'], .32, 62, 86),
    'co_song':     _s('Cỏ lau theo nhạc', 've', ['#86EFAC', '#16A34A'], .24, 70, 90),
    'the_trang':   _s('Thẻ đang phát trắng', 'thanh', ['#111111', '#FF2D78'], .40, 42, 76, n=34, day=.55, tron=1, rang=.6, the='#FFFFFF'),
    'the_hong':    _s('Thẻ đang phát hồng', 'thanh', ['#FFFFFF', '#FFD1E3'], .40, 42, 76, n=34, day=.55, tron=1, rang=.6, the='#BE185D'),
    'the_xanh':    _s('Thẻ đang phát xanh', 'thanh', ['#FFFFFF', '#7DD3FC'], .40, 42, 76, n=34, day=.55, tron=1, rang=.6, the='#1E3A8A'),
    'neon_tim':    _s('Xung neon tím', 'thanh', ['#7C3AED', '#C4B5FD', '#FFFFFF', '#C4B5FD', '#7C3AED'], .34, 56, n=71, day=.4, bop=1, rang=.6, sang=1),
    'neon_do':     _s('Xung neon đỏ', 'thanh', ['#DC2626', '#FCA5A5', '#FFFFFF', '#FCA5A5', '#DC2626'], .34, 56, n=71, day=.4, bop=1, rang=.6, sang=1),
    'cot_day':     _s('Chân sóng trắng kín màn', 'thanh', _T, .14, 100, 93, n=96, day=.66, neo='duoi'),
    'cot_day_cv':  _s('Chân sóng cầu vồng kín màn', 'thanh', _CV, .14, 100, 93, n=96, day=.7, neo='duoi', sang=1),
    'vong_neon':   _s('Vòng neon hồng tím', 'tron', ['#FF2D95', '#7C3AED', '#00D5FF', '#FF2D95'], 1, 26, 45, n=120, day=.5, tam=.64, sang=1),
    'dia_vang':    _s('Đĩa than vòng vàng', 'tron', ['#FFF3B0', '#E0A526', '#FFF3B0'], 1, 26, 45, n=64, day=.6, tam=.72, dia='than'),
    'nui_hong':    _s('Đồi hoàng hôn', 'nui', ['#FFD400', '#FF2D78'], .28, 70, 86),
})

# ---------- Sóng nhạc theo thể loại ----------
_GO, _HH = ['#FDE68A', '#F59E0B', '#B45309'], ['#FFD400', '#FF7A18', '#FF2D78']
KIEU_SONG.update({
    'radio_go': _s('Radio gỗ cổ', 've', ['#FFB347', '#FF6A00'], .58, 38, 64), 'may_hat': _s('Máy hát loa kèn', 've', ['#F5C542', '#B7791F'], .92, 24, 52),
    'jukebox': _s('Máy jukebox', 've', ['#FF3B6B', '#FFB000', '#4ADE80', '#22D3EE'], 1.28, 19, 50), 'dia_45': _s('Đĩa nhạc xưa + bìa', 've', ['#E4572E', '#F3A712', '#A8C686', '#669BBC'], .40, 46, 74),
    'soc_retro': _s('Sóng sọc thập niên 70', 've', ['#E4572E', '#F3A712', '#F7E1A0', '#7FB7BE', '#2A6F7F'], .26, 70, 84), 'mic_co': _s('Micro cổ điển', 've', ['#FDE68A', '#F59E0B'], .86, 26, 52),
    'ampli': _s('Ampli guitar', 've', ['#FFB000', '#FF5A00'], .74, 30, 60), 'day_dan': _s('Sáu dây đàn rung', 've', ['#FDE68A', '#F59E0B', '#FCA5A5'], .26, 64, 76), 'guitar_dien': _s('Guitar điện', 've', ['#FF3B3B', '#FF8A00'], .40, 50, 72),
    'duong_chieu': _s('Con đường hoàng hôn', 've', _HH, .50, 46, 68), 'guitar_go': _s('Guitar gỗ', 've', _GO, .40, 52, 72),
    'nhan_tim': _s('Trái tim bằng cột sóng', 've', ['#FF8FB8', '#FF2D78', '#E11D48'], .92, 24, 48), 'tim_hang': _s('Hàng trái tim', 've', ['#FFC2D9', '#FF4D8D', '#FFC2D9'], .20, 56, 78), 'tim_doi': _s('Nhịp tim + trái tim', 've', ['#FF4D8D', '#FF9FC2'], .34, 56, 72),
    'thu_tinh': _s('Lá thư tình', 've', ['#FF4D8D', '#FFB3CF'], 1.0, 22, 50), 'hoa_hong': _s('Bông hồng nở', 've', ['#FF8FA9', '#E11D48', '#7F1D2E'], 1, 22, 48),
    'mu_cao_boi': _s('Mũ cao bồi', 've', ['#F59E0B', '#92400E'], .64, 32, 62), 'banh_xe': _s('Bánh xe gỗ', 've', _GO, 1, 24, 48), 'hang_rao': _s('Hàng rào gỗ', 've', ['#D6A26A', '#A9713D', '#D6A26A'], .26, 66, 86),
    'bien_go': _s('Biển gỗ Now Playing', 've', ['#FDE68A', '#F59E0B'], .50, 36, 34), 'xuong_rong': _s('Sa mạc xương rồng', 've', _HH, .36, 60, 82),
    'piano_song': _s('Phím piano lượn sóng', 've', ['#FDE68A', '#F59E0B'], .28, 62, 78), 'khuong_nhac': _s('Khuông nhạc nhảy nốt', 've', ['#FFFFFF', '#FDE68A'], .28, 62, 76), 'saxo': _s('Kèn saxophone', 've', ['#FFE08A', '#D69E2E'], 1.0, 22, 52),
    'ly_cafe': _s('Ly cà phê bốc khói', 've', ['#FDE2C4', '#F5B78A'], 1.0, 20, 54), 'cua_so': _s('Cửa sổ đêm mưa', 've', ['#FDE68A', '#F9A8D4', '#93C5FD'], .72, 32, 56),
    'ban_dj': _s('Bàn DJ', 've', ['#22D3EE', '#D946EF'], .44, 48, 74), 'synthwave': _s('Synthwave lưới neon', 've', ['#FFD400', '#FF2D95', '#00D5FF'], .50, 50, 68), 'cau_disco': _s('Quả cầu disco', 've', ['#F9A8D4', '#A5F3FC', '#FDE68A'], 1, 22, 44),
    'tia_set': _s('Tia sét', 've', ['#A5F3FC', '#60A5FA'], .30, 60, 72), 'graffiti': _s('Cột graffiti', 've', ['#FF2D78', '#FFD400', '#22D3EE', '#A3E635'], .36, 50, 76), 'lua_rock': _s('Ngọn lửa rock', 've', ['#FFF3B0', '#FFB000', '#FF4D00', '#B91C1C'], .34, 62, 84),
    'den_long': _s('Đèn lồng đung đưa', 've', ['#FF3B3B', '#FFB000'], .34, 60, 22), 'hoa_sen': _s('Hoa sen nở', 've', ['#FFE4EF', '#FF8FB8', '#EC4899'], .62, 30, 64), 'bien_dua': _s('Biển chiều hàng dừa', 've', _HH, .50, 46, 66),
    'den_day': _s('Dây đèn lấp lánh', 've', ['#FF3B3B', '#FFD400', '#4ADE80', '#60A5FA', '#F472B6'], .18, 96, 10), 'cay_thong': _s('Cây thông Noel', 've', ['#4ADE80', '#15803D'], 1.18, 19, 54), 'la_cay': _s('Cành lá xanh', 've', ['#BBF7D0', '#4ADE80', '#15803D'], .24, 62, 80),
    'reggae': _s('Cột reggae', 'thanh', ['#16A34A', '#FACC15', '#DC2626'], .32, 48, n=33, day=.62, tron=1, rang=.4), 'go_am': _s('Thanh gỗ ấm', 'thanh', ['#FDE68A', '#D97706', '#FDE68A'], .28, 50, n=37, day=.6, tron=1, rang=.5),
    'the_go': _s('Thẻ đang phát nâu cổ', 'thanh', ['#FDE68A', '#F59E0B'], .40, 42, 76, n=34, day=.55, tron=1, rang=.6, the='#3B2414'), 'the_kem': _s('Thẻ đang phát kem retro', 'thanh', ['#C2410C', '#E4572E'], .40, 42, 76, n=34, day=.55, tron=1, rang=.6, the='#FBF0D9'),
})
THE_LOAI_SONG = {
    'Oldies': ['radio_go', 'may_hat', 'jukebox', 'dia_45', 'soc_retro', 'mic_co', 'the_kem', 'the_go', 'cassette', 'loa_dai', 'kim_vu', 'dia_vang', 'dia_phat'],
    'Soft rock': ['ampli', 'day_dan', 'guitar_dien', 'duong_chieu', 'go_am', 'loa_thung', 'kim_vu', 'lua_chay', 'nui_hong', 'ban_nguyet', 'dia_mau'],
    'Love song': ['nhan_tim', 'tim_hang', 'tim_doi', 'thu_tinh', 'hoa_hong', 'tim_song', 'nut_tim', 'the_hong', 'cham_song', 'neon_hong', 'nhip_tim', 'now_dam'],
    'Country': ['guitar_go', 'mu_cao_boi', 'banh_xe', 'hang_rao', 'bien_go', 'xuong_rong', 'co_song', 'go_am', 'the_go', 'day_dan', 'duong_chieu', 'sao_song'],
    'Acoustic': ['guitar_go', 'la_cay', 'day_dan', 'go_am', 'co_song', 'ly_cafe', 'thanh_trang', 'cham_song', 'tai_nghe'],
    'Jazz & Blues': ['saxo', 'piano_song', 'mic_co', 'khuong_nhac', 'dan_piano', 'vang_xanh', 'soi_vang', 'the_vang', 'kim_vu', 'dia_vang'],
    'Pop': ['nhan_tim', 'cau_disco', 'now_dam', 'now_vien', 'now_doc', 'cot_neon', 'nang_trang', 'guong', 'vong_kep', 'cham_luoi', 'sao_song', 'ca_bai'],
    'Rock & Metal': ['tia_set', 'lua_rock', 'guitar_dien', 'ampli', 'neon_do', 'lua_chay', 'tia_no', 'loa_thung', 'cot_xam', 'graffiti'],
    'EDM & Dance': ['ban_dj', 'synthwave', 'cau_disco', 'neon_xanh', 'neon_hong', 'neon_tim', 'vong_neon', 'cot_neon', 'cot_day_cv', 'led', 'vong_cv', 'luc_giac', 'cot_3d', 'vong_cung'],
    'Hip hop & Rap': ['graffiti', 'loa_dai', 'cassette', 'ban_dj', 'micro', 'cot_dinh', 'ma_vach', 'dia_mau', 'led', 'now_thanh'],
    'Lofi & Chill': ['cua_so', 'ly_cafe', 'cassette', 'tai_nghe', 'bien_dua', 'dai_lua', 'song_bien', 'thanh_pho', 'nui_hong', 'the_kinh', 'vong_tiendo', 'dia_phat'],
    'Piano & Cổ điển': ['piano_song', 'dan_piano', 'khuong_nhac', 'soi_vang', 'song_bien', 'nang_xam', 'dna', 'vang_xanh', 'hoa_hong'],
    'Bolero & Trữ tình': ['den_long', 'hoa_sen', 'radio_go', 'may_hat', 'hoa_hong', 'dia_vang', 'soi_vang', 'the_go', 'cham_song', 'bien_dua'],
    'Reggae & Biển': ['reggae', 'bien_dua', 'song_bien', 'dai_lua', 'nui_xanh', 'day_dan', 'ban_nguyet'],
    'Giáng sinh': ['den_day', 'cay_thong', 'khuong_nhac', 'sao_song', 'vong_trang', 'den_long'],
    'Now Playing': ['now_thanh', 'now_dam', 'now_vien', 'now_doc', 'bien_go', 'dia_45', 'dia_phat', 'the_kinh', 'the_trang', 'the_hong', 'the_xanh', 'the_vang', 'the_go', 'the_kem', 'vong_tiendo', 'cassette', 'nut_led', 'nut_cot', 'nut_song', 'nut_tim', 'nut_toigian'],
}

def _song_cac_bai(an, ds_bai, so):
    """Độ lớn theo thời gian của từng bài (để vẽ dạng sóng cả bài)."""
    import numpy as np
    v = an['dai'][:, :40].mean(1).astype(np.float32); out = []
    for bd, dai, _ in ds_bai:
        a, b = bd * an['fps'], (bd + dai) * an['fps']
        ii = np.linspace(a, b, so + 1)
        o = []
        rs = np.random.RandomState(int(abs(dai) * 10) % 9999)
        for q in range(so):
            x0, x1 = int(ii[q]), max(int(ii[q]) + 1, int(ii[q + 1]))
            o.append(float(v[x0:x1].mean()) if 0 <= x0 and x1 <= len(v) else float('nan'))      # xem trước chỉ có 1 đoạn nhạc -> chỗ chưa biết thì phỏng theo
        o = np.array(o); co = ~np.isnan(o)
        tb = np.nanmean(o) if co.any() else 110.0
        o[~co] = tb * (.55 + .8 * rs.rand(int((~co).sum())))
        out.append(np.clip(o / max(o.max(), 1), .06, 1) ** 1.3)
    return out

def _ve_net(o, i, t):
    """Vẽ 1 khung của nhóm 've' (o = VeSong). Trả về ảnh RGBA cỡ o.W x o.H."""
    from PIL import Image, ImageDraw
    import numpy as np
    k, W0, H0, Q = o.kieu, o.W, o.H, 2
    W, H = W0 * Q, H0 * Q
    P = 2 * math.pi
    b = o.an['dai'][i].astype(np.float32) / 255.0
    nhip = float(o.an['nhip'][i])
    cos, sin = math.cos, math.sin
    bang = o.chu_nho_anh.get('bang')      # bảng 256 màu tính sẵn (tra nhanh hơn nội suy từng nét)
    if bang is None: bang = o.chu_nho_anh['bang'] = [tuple(int(v) for v in c) for c in _dai_mau(o.mau, np.linspace(0, 1, 256))]
    def muc(n, doi=False, m=1.0):
        p = np.abs(np.linspace(-1, 1, n)) * 44 + 1 if doi else np.linspace(1, 54, n)
        j = p.astype(int); f = p - j
        return np.clip((b[j] * (1 - f) + b[np.minimum(j + 1, SO_DAI - 1)] * f) * o.nhay * m, 0, 1)
    def mau(u, a=255, toi=1.0):
        c = bang[int(min(1.0, max(0.0, u)) * 255)]; return (int(c[0] * toi), int(c[1] * toi), int(c[2] * toi), int(a))
    im = Image.new('RGBA', (W, H), mau(.5, 0)); d = ImageDraw.Draw(im)
    tr, mo = (255, 255, 255, 255), (255, 255, 255, 95)
    j = o._bai(t); bd, dai, ten = o.ds_bai[j]; ti = max(0.0, min(1.0, (t - bd) / max(dai, .1)))
    def chu(tx, x, y, co, dam=True, neo='lm', f=tr, rong=0):
        kh = (tx, int(co), dam, int(rong))
        if kh not in o.chu_nho:
            ft = _font_song(co, dam, tx); s_ = tx
            if rong:
                while len(s_) > 2 and d.textlength(s_ + ('' if s_ == tx else '…'), font=ft) > rong: s_ = s_[:-1]
                if s_ != tx: s_ = s_.rstrip() + '…'
            o.chu_nho[kh] = (ft, s_)
            if len(o.chu_nho) > 300: o.chu_nho.clear(); o.chu_nho[kh] = (ft, s_)
        ft, s_ = o.chu_nho[kh]; d.text((x, y), s_, font=ft, fill=f, anchor=neo)
    def tron(x, y, r, f=None, vien=None, w=1): d.ellipse([x - r, y - r, x + r, y + r], fill=f, outline=vien, width=max(1, int(w)))
    def hop(x0, y0, x1, y1, r, f=None, vien=None, w=1):
        if x1 > x0 and y1 > y0: d.rounded_rectangle([x0, y0, x1, y1], radius=min(r, (x1 - x0) / 2, (y1 - y0) / 2), fill=f, outline=vien, width=max(1, int(w)))
    def day(pts, f, w): d.line(pts, fill=f, width=max(1, int(w)), joint='curve')
    def tiendo(x0, x1, y, r, f, nen=mo): hop(x0, y - r, x1, y + r, r, nen); xm = x0 + (x1 - x0) * ti; hop(x0, y - r, max(xm, x0 + 2 * r), y + r, r, f); tron(xm, y, r * 2.4, f)
    def tinh(ham):      # phần nền không đổi: chỉ vẽ 1 lần
        nonlocal im, d
        if 'nen' not in o.chu_nho_anh:
            im2 = Image.new('RGBA', (W, H), (0, 0, 0, 0)); ham(ImageDraw.Draw(im2)); o.chu_nho_anh['nen'] = im2
        im = o.chu_nho_anh['nen'].copy(); d = ImageDraw.Draw(im)
    g_, t_ = fmt_mmss(t - bd), fmt_mmss(dai)
    if k == 'now_thanh':
        hop(0, 0, W, H, H * .14, (12, 14, 20, 225)); hop(0, 0, H * .09, H, 2, mau(0))
        v = muc(5); x0 = H * .34
        for q in range(5): h_ = H * (.10 + .50 * v[q]); hop(x0 + q * H * .13, H * .78 - h_, x0 + q * H * .13 + H * .085, H * .78, H * .03, mau(.5))
        chu('NOW PLAYING', H * 1.25, H * .30, H * .20, True, f=mau(.5)); chu(ten, H * 1.25, H * .64, H * .33, True, rong=W - H * 1.5)
    elif k == 'now_dam':
        v = muc(26, True)
        chu('NOW', W * .355, H * .22, H * .30, True, 'rm'); chu('PLAYING', W * .375, H * .22, H * .30, True, 'lm', mau(0))
        x0, o_ = W * .04, W * .92 / 26
        for q in range(26): h_ = H * (.02 + .13 * v[q]); hop(x0 + q * o_ + o_ * .2, H * .56 - h_, x0 + (q + 1) * o_ - o_ * .2, H * .56 + h_, o_, mau(q / 25.0))
        chu(ten, W / 2, H * .86, H * .19, True, 'mm', rong=W * .96)
    elif k == 'now_vien':
        hop(0, 0, W, H, H, (255, 255, 255, 240)); tron(H * .5, H * .5, H * .36, (17, 17, 17, 255))
        v = muc(3)
        for q in range(3): h_ = H * (.06 + .17 * v[q]); hop(H * (.34 + q * .125), H * .5 - h_, H * (.41 + q * .125), H * .5 + h_, H * .03, mau(.5))
        chu('NOW PLAYING', H * 1.02, H * .29, H * .20, True, f=(110, 110, 120, 255)); chu(ten, H * 1.02, H * .64, H * .33, True, f=(17, 17, 17, 255), rong=W - H * 1.5)
    elif k == 'now_doc':
        hop(0, 0, W, H, W * .09, (16, 17, 24, 235))
        if 'dia' not in o.chu_nho_anh: o.chu_nho_anh['dia'] = _ve_dia(int(W * .64), 'than')
        n = max(30, int(o.an['fps'] * 4)); q_ = i % n
        if ('d', q_) not in o.chu_nho_anh: o.chu_nho_anh[('d', q_)] = o.chu_nho_anh['dia'].rotate(-360.0 * q_ / n, resample=Image.BILINEAR)
        tron(W * .5, W * .46, W * (.345 + .03 * nhip), mau(.2, 70)); a = o.chu_nho_anh[('d', q_)]; im.alpha_composite(a, (int(W * .5 - a.width / 2), int(W * .46 - a.height / 2)))
        chu('NOW PLAYING', W / 2, W * .875, W * .050, True, 'mm', mau(.8)); chu(ten, W / 2, W * .965, W * .076, True, 'mm', rong=W * .86)
        v = muc(22, True)
        for q in range(22): h_ = W * (.006 + .032 * v[q]); x = W * (.12 + q * .0362); hop(x - W * .009, W * 1.065 - h_, x + W * .009, W * 1.065 + h_, W * .01, mau(q / 21.0))
        tiendo(W * .10, W * .90, W * 1.145, W * .007, tr); chu(g_, W * .10, W * 1.19, W * .042, False); chu(t_, W * .90, W * 1.19, W * .042, False, 'rm')
        for tn, x, c in (('truoc', .30, .075), ('dung_dac', .5, .13), ('sau', .70, .075)): _ve_icon(d, tn, W * x, W * 1.27, W * c, tr)
    elif k == 'ca_bai':
        if o.ca_bai is None: o.ca_bai = _song_cac_bai(o.an, o.ds_bai, 90)
        v, o_ = o.ca_bai[j], W / 90.0
        for q in range(90):
            da = (q + .5) / 90.0 <= ti; gan = abs(q / 90.0 - ti) < .02; h_ = v[q] * H * .40 * (1 + (.35 * nhip if gan else 0))
            c = mau(q / 89.0) if da else (255, 255, 255, 150)
            hop(q * o_ + o_ * .18, H * .50 - h_, (q + 1) * o_ - o_ * .18, H * .50 - 1, o_ * .3, c); hop(q * o_ + o_ * .18, H * .50 + 2, (q + 1) * o_ - o_ * .18, H * .50 + h_ * .5, o_ * .3, c[:3] + (int(c[3] * .5),))
        for x, s_, neo in ((2, g_, 'lm'), (W - 2, t_, 'rm')): chu(s_, x, H * .90, H * .13, True, neo)
    elif k == 'vong_tiendo':
        c, R = W / 2, W * .36; v = muc(60, False); g = np.linspace(0, P, 60, endpoint=False)
        for q in range(60): r1 = R * 1.12 + W * .085 * v[min(q, 59 - q) * 2 % 60]; day([(c + R * 1.12 * sin(g[q]), c - R * 1.12 * cos(g[q])), (c + r1 * sin(g[q]), c - r1 * cos(g[q]))], mau(q / 59.0), W * .010)
        tron(c, c, R, (10, 12, 18, 170)); d.arc([c - R, c - R, c + R, c + R], 0, 360, fill=mo, width=int(W * .022))
        n = max(1, int(ti * 60))
        for q in range(n): d.arc([c - R, c - R, c + R, c + R], -90 + 360 * ti * q / n - .5, -90 + 360 * ti * (q + 1) / n + .5, fill=mau(q / 59.0), width=int(W * .022))
        x, y = c + R * .97 * sin(P * ti), c - R * .97 * cos(P * ti); tron(x, y, W * .026, tr)
        chu('NOW PLAYING', c, c - R * .42, W * .040, True, 'mm', mo[:3] + (190,)); chu(ten, c, c - R * .10, W * .068, True, 'mm', rong=R * 1.65); chu(g_ + ' / ' + t_, c, c + R * .28, W * .048, False, 'mm')
    elif k == 'cassette':
        def nen(e):
            e.rounded_rectangle([0, 0, W - 1, H - 1], radius=H * .07, fill=(38, 40, 50, 255), outline=(92, 96, 112, 255), width=int(H * .012))
            for q in range(60): e.line([(W * .06, H * (.08 + q * .0105)), (W * .94, H * (.08 + q * .0105))], fill=_rgb(o.mau[0]) if False else tuple(int(v) for v in _dai_mau(o.mau, q / 59.0)) + (255,), width=int(H * .013))
            e.rounded_rectangle([W * .09, H * .115, W * .91, H * .27], radius=H * .02, fill=(250, 246, 235, 255))
            e.rounded_rectangle([W * .18, H * .35, W * .82, H * .63], radius=H * .14, fill=(24, 25, 32, 255)); e.polygon([(W * .20, H), (W * .25, H * .79), (W * .75, H * .79), (W * .80, H)], fill=(58, 61, 74, 255))
            for x, y in ((.04, .06), (.96, .06), (.04, .94), (.96, .94), (.34, .90), (.66, .90)): e.ellipse([W * x - H * .018, H * y - H * .018, W * x + H * .018, H * y + H * .018], fill=(120, 124, 140, 255))
        tinh(nen); chu('A', W * .105, H * .193, H * .10, True, f=(190, 40, 60, 255)); chu(ten, W * .165, H * .193, H * .085, True, f=(30, 30, 36, 255), rong=W * .72)
        for q, x in enumerate((.28, .72)):
            r, cx, cy = H * (.105 + .03 * ((1 - ti) if q == 0 else ti)), W * x, H * .49; tron(cx, cy, r, (84, 56, 40, 255)); tron(cx, cy, H * .075, (240, 240, 244, 255))
            for e_ in range(6): g = e_ * P / 6 + t * 2.1; day([(cx + H * .03 * cos(g), cy + H * .03 * sin(g)), (cx + H * .07 * cos(g), cy + H * .07 * sin(g))], (38, 40, 50, 255), H * .018)
        v = muc(13, True)
        for q in range(13): h_ = H * (.01 + .09 * v[q]); x = W * (.385 + q * .0192); hop(x - W * .006, H * .49 - h_, x + W * .006, H * .49 + h_, W * .01, mau(q / 12.0))
    elif k in ('loa_dai', 'loa_thung'):
        def loa(x, y, r, m):
            tron(x, y, r, (20, 21, 27, 255), (120, 124, 138, 255), r * .05); r2 = r * (.80 + .10 * m); tron(x, y, r2, (46, 48, 58, 255), (78, 81, 94, 255), r * .04); tron(x, y, r2 * .78, (32, 33, 41, 255)); tron(x, y, r2 * (.38 + .10 * m), mau(.5, 255, .55 + .45 * m)); tron(x - r2 * .10, y - r2 * .12, r2 * .12, (255, 255, 255, 110))
        tram = min(1.0, (float(b[1:10].mean()) * .8 + nhip * .5) * o.nhay); cao_ = min(1.0, float(b[26:50].mean()) * 1.6 * o.nhay)
        if k == 'loa_dai':
            def nen(e):
                e.rounded_rectangle([W * .18, 2, W * .82, H * .40], radius=H * .10, outline=(128, 132, 148, 255), width=int(H * .045)); e.rounded_rectangle([0, H * .18, W - 1, H - 1], radius=H * .09, fill=(62, 65, 80, 255), outline=(140, 144, 160, 255), width=int(H * .012))
                e.rounded_rectangle([W * .335, H * .28, W * .665, H * .60], radius=H * .03, fill=(8, 12, 16, 255)); e.rounded_rectangle([W * .335, H * .67, W * .665, H * .90], radius=H * .03, fill=(30, 32, 40, 255))
                for q in range(5): e.ellipse([W * (.365 + q * .0675) - H * .03, H * .85 - H * .03, W * (.365 + q * .0675) + H * .03, H * .85 + H * .03], fill=(170, 174, 190, 255))
            tinh(nen); loa(W * .17, H * .60, H * .29, tram); loa(W * .83, H * .60, H * .29, tram); v = muc(12)
            for q in range(12):
                for e_ in range(int(1 + v[q] * 7)): x, y = W * (.350 + q * .0253), H * (.565 - e_ * .038); d.rectangle([x, y - H * .026, x + W * .019, y], fill=mau(e_ / 7.0))
            chu(ten, W * .5, H * .745, H * .075, True, 'mm', rong=W * .31)
        else:
            def nen(e):
                for x in (.02, .62): e.rounded_rectangle([W * x, 0, W * (x + .36), H - 1], radius=H * .05, fill=(70, 44, 28, 255), outline=(128, 84, 52, 255), width=int(H * .015)); e.rounded_rectangle([W * (x + .025), H * .04, W * (x + .335), H * .96], radius=H * .04, fill=(28, 24, 24, 255))
            tinh(nen)
            for x in (.20, .80): loa(W * x, H * .68, W * .135, tram); loa(W * x, H * .25, W * .075, cao_)
            for q in range(3):
                a = max(0.0, min(1.0, tram * 2.6 - q * .6))
                for kx, g0 in ((-1, 0), (1, 180)): pass
                r = W * (.03 + q * .028); d.arc([W * .5 - r, H * .5 - r * 1.6, W * .5 + r, H * .5 + r * 1.6], 0, 360, fill=mau(.5, 40 + 215 * a), width=int(W * .009))
    elif k == 'kim_vu':
        def nen(e):
            e.rounded_rectangle([0, 0, W - 1, H - 1], radius=H * .08, fill=(34, 30, 28, 255), outline=(110, 98, 84, 255), width=int(H * .02))
            for x0 in (.035, .52):
                e.rounded_rectangle([W * x0, H * .10, W * (x0 + .445), H * .90], radius=H * .05, fill=_rgb(o.mau[0]) + (255,)); cx, cy, r = W * (x0 + .2225), H * .98, H * .68
                for q in range(21):
                    g = math.radians(-48 + q * 4.8); r2 = r * (1.09 if q % 5 == 0 else 1.045); e.line([(cx + r * sin(g), cy - r * cos(g)), (cx + r2 * sin(g), cy - r2 * cos(g))], fill=(190, 30, 30, 255) if q > 14 else (40, 34, 28, 255), width=int(H * (.016 if q % 5 == 0 else .009)))
                e.arc([cx - r, cy - r, cx + r, cy + r], 270 - 48, 270 + 24, fill=(40, 34, 28, 255), width=int(H * .012)); e.arc([cx - r, cy - r, cx + r, cy + r], 270 + 24, 270 + 48, fill=(190, 30, 30, 255), width=int(H * .03)); e.text((cx, H * .66), 'VU', font=_font_song(H * .12, True), fill=(40, 34, 28, 255), anchor='mm')
        tinh(nen)
        for x0, m in ((.035, float(b[1:22].mean()) * 1.35), (.52, float(b[14:46].mean()) * 1.6)):
            g = math.radians(-46 + 92 * min(1.0, m * o.nhay)); cx, cy, r = W * (x0 + .2225), H * .98, H * .74; y0 = H * .88; day([(cx + (cy - y0) * math.tan(g), y0), (cx + r * sin(g), cy - r * cos(g))], (24, 18, 16, 255), H * .014)
            hop(W * (x0 + .1625), H * .84, W * (x0 + .2825), H * .90, H * .02, (34, 30, 28, 255)); tron(W * (x0 + .40), H * .20, H * .035, (255, 40, 40, 255) if m * o.nhay > .62 else (110, 20, 20, 255))
    elif k == 'tai_nghe':
        c, R, y0 = W / 2, W * .38, H * .56; f = mau(0); d.arc([c - R, y0 - R * 1.05, c + R, y0 + R * 1.05], 180, 360, fill=f, width=int(W * .055))
        for kx in (-1, 1): x = c + kx * R; hop(x - W * .07, y0 - H * .10, x + W * .07, y0 + H * .26, W * .05, f); hop(x + (kx * W * .02) - W * .05, y0 - H * .06, x + (kx * W * .02) + W * .05, y0 + H * .22, W * .04, mau(1.0))
        v = muc(11, True)
        for q in range(11): h_ = H * (.03 + .24 * v[q]); x = c + (q - 5) * W * .048; hop(x - W * .015, y0 + H * .06 - h_, x + W * .015, y0 + H * .06 + h_, W * .02, mau(1.0))
    elif k == 'micro':
        c, y0 = W / 2, H * .36; f = mau(.5); hop(c - W * .085, H * .06, c + W * .085, H * .60, W * .09, (245, 245, 250, 255))
        for q in range(5): day([(c - W * .06, H * (.16 + q * .075)), (c + W * .06, H * (.16 + q * .075))], (150, 152, 168, 255), W * .010)
        d.arc([c - W * .14, H * .26, c + W * .14, H * .74], 0, 180, fill=(245, 245, 250, 255), width=int(W * .026)); hop(c - W * .013, H * .72, c + W * .013, H * .88, 2, (245, 245, 250, 255)); hop(c - W * .10, H * .87, c + W * .10, H * .925, W * .02, (245, 245, 250, 255))
        v = muc(9)
        for kx in (-1, 1):
            for q in range(9): h_ = H * (.025 + .30 * v[q] * (1 - q / 14.0)); x = c + kx * W * (.19 + q * .036); hop(x - W * .011, y0 - h_, x + W * .011, y0 + h_, W * .012, mau(q / 8.0))
    elif k in ('tim_song', 'sao_song', 'luc_giac'):
        c, co = W / 2, W * .205 * (1 + .10 * nhip); n = 120
        g = np.linspace(0, P, n, endpoint=False)
        if k == 'tim_song': X, Y = 16 * np.sin(g) ** 3 / 13.5, -(13 * np.cos(g) - 5 * np.cos(2 * g) - 2 * np.cos(3 * g) - np.cos(4 * g)) / 13.5; Y -= .10
        else:
            m_ = 10 if k == 'sao_song' else 6
            dg = [((1.32 if (q % 2 == 0 or m_ == 6) else .62) * sin(q * P / m_), -(1.32 if (q % 2 == 0 or m_ == 6) else .62) * cos(q * P / m_)) for q in range(m_ + 1)]
            u = g / P * m_; a_ = u.astype(int); f_ = u - a_; dg = np.array(dg); X, Y = (dg[a_] * (1 - f_)[:, None] + dg[a_ + 1] * f_[:, None]).T
        v = muc(n // 2); v = np.concatenate([v[::-1], v])
        if k == 'luc_giac':
            for q, z in enumerate((1.0, 1.28, 1.60, 1.96)): m = float(b[2 + q * 10:12 + q * 10].mean()) * o.nhay; zz = z * (.80 + .28 * m); pts = [(c + x * co * zz, c + y * co * zz) for x, y in zip(X, Y)]; day(pts + pts[:2], mau(q / 3.0, 255 * min(1, .35 + m)), W * .016)
            return _thu_anh(im, o)
        L = np.hypot(X, Y) + 1e-3
        for q in range(0, n): r1, r2 = 1.16, 1.16 + .04 + 1.05 * v[q] / max(L[q], .6); day([(c + X[q] * co * r1, c + Y[q] * co * r1), (c + X[q] * co * r2, c + Y[q] * co * r2)], mau(q / float(n)), W * .0085)
        d.polygon([(c + x * co, c + y * co) for x, y in zip(X, Y)], fill=mau(.2))
    elif k == 'ban_nguyet':
        c, y0, R = W / 2, H * .97, H * .50; v = muc(61, True); d.pieslice([c - R * .88, y0 - R * .88, c + R * .88, y0 + R * .88], 180, 360, fill=mau(.0, 235))
        for q in range(5): yy = y0 - R * (.10 + q * .13); d.rectangle([c - R, yy - H * .010 * (5 - q) / 2, c + R, yy + H * .010 * (5 - q) / 2], fill=(0, 0, 0, 0))
        for q in range(61): g = math.pi * (q / 60.0) - math.pi / 2; r2 = R + H * (.02 + .42 * v[q]); day([(c + R * sin(g), y0 - R * cos(g)), (c + r2 * sin(g), y0 - r2 * cos(g))], mau(q / 60.0), H * .020)
    elif k == 'vong_cung':
        c = W / 2
        for q in range(7):
            r, m = W * (.46 - q * .056), min(1.0, float(b[1 + q * 7:8 + q * 7].mean()) * 1.5 * o.nhay); g = t * 60 * (1 if q % 2 else -1) / (1 + q * .3); d.arc([c - r, c - r, c + r, c + r], 0, 360, fill=(255, 255, 255, 34), width=int(W * .030)); d.arc([c - r, c - r, c + r, c + r], g, g + 14 + 330 * m, fill=mau(q / 6.0), width=int(W * .030))
    elif k == 'vong_kep':
        c, R = W / 2, W * .33; v = muc(45); v = np.concatenate([v[::-1], v]); d.arc([c - R, c - R, c + R, c + R], 0, 360, fill=mau(.5, 200), width=int(W * .008))
        for q in range(90): g = q * P / 90; r1, r2 = R * (.95 - .42 * v[q]), R * (1.05 + .44 * v[q]); day([(c + R * 1.05 * sin(g), c - R * 1.05 * cos(g)), (c + r2 * sin(g), c - r2 * cos(g))], mau(q / 89.0), W * .0105); day([(c + R * .95 * sin(g), c - R * .95 * cos(g)), (c + r1 * sin(g), c - r1 * cos(g))], mau(1 - q / 89.0, 190), W * .008)
    elif k == 'xoan_oc':
        c = W / 2; v = muc(130)
        for q in range(130): u = q / 129.0; g = u * P * 3.1 + t * .8; r = W * (.05 + .36 * u); e_ = W * (.003 + .017 * u * (.35 + 1.3 * v[q])); r += W * .05 * v[q]; tron(c + r * cos(g), c + r * sin(g), e_, mau(u))
    elif k in ('dao_dong', 'ba_soi'):
        s_ = o.an['song'][i].astype(np.float32) / 127.0; to = max(.12, float(np.abs(s_).max())); bien = min(1.0, .15 + float(b[1:40].mean()) * 2.0) * o.nhay
        if k == 'dao_dong':
            def nen(e):
                e.rounded_rectangle([0, 0, W - 1, H - 1], radius=H * .06, fill=(6, 16, 10, 215), outline=(60, 90, 70, 255), width=int(H * .012))
                for q in range(1, 10): e.line([(W * q / 10, 4), (W * q / 10, H - 4)], fill=(60, 120, 80, 80), width=1)
                for q in range(1, 4): e.line([(4, H * q / 4), (W - 4, H * q / 4)], fill=(60, 120, 80, 80), width=1)
            tinh(nen)
        for q in range(1 if k == 'dao_dong' else 3):
            n = 96; x = np.linspace(0, 1, n); y = np.interp(x * 180 + q * 24, np.arange(256), np.convolve(np.pad(s_, 2, mode='edge'), np.ones(5) / 5, 'valid')) / to * bien * np.sin(x * math.pi) ** .6 * (1 if q != 1 else -1)
            pts = [(W * (.02 + .96 * a_), H * (.5 - .42 * max(-1, min(1, b_)))) for a_, b_ in zip(x, y)]; c = mau(q / 2.0 if k == 'ba_soi' else 0)
            for w_, a_ in ((.045, 60), (.015, 255)): day(pts, c[:3] + (a_,), H * w_)
    elif k == 'dna':
        v = muc(40, True)
        pt = []
        for q in range(40): u = q / 39.0; g = u * P * 2.2 + t * 2.2; a_ = H * (.12 + .32 * v[q]); pt.append((W * (.02 + .96 * u), H / 2 + a_ * sin(g), H / 2 - a_ * sin(g), cos(g)))
        for x, y1, y2, z in pt: day([(x, y1), (x, y2)], (255, 255, 255, 80), H * .010)
        for dau in (-1, 1):      # sợi phía sau vẽ trước
            for x, y1, y2, z in pt:
                y, c = (y1, 0.0) if z * dau > 0 else (y2, 1.0); tron(x, y, H * (.032 + .018 * dau * abs(z)), mau(c, 255 if dau > 0 else 150))
    elif k == 'cham_luoi':
        C_, R_ = 28, 9; v = muc(C_, True); o_ = W / C_
        for q in range(C_):
            for e_ in range(R_): z = max(0.0, min(1.0, v[q] * 1.25 * (R_ / 2.0 + .8) - abs(e_ - (R_ - 1) / 2.0) + .5)); tron((q + .5) * o_, H * (.5 + (e_ - (R_ - 1) / 2.0) / R_ * .96), o_ * (.09 + .31 * z), mau(q / (C_ - 1.0), 70 + 185 * z))
    elif k == 'cham_song':
        v = muc(34, True)
        for q in range(34): y = H * (.5 + (.40 * v[q]) * sin(q * .62 - t * 5.2)); r = W * (.0065 + .0085 * v[q]); tron(W * (.02 + .96 * q / 33.0), y, r, mau(q / 33.0)); tron(W * (.02 + .96 * q / 33.0) - r * .3, y - r * .3, r * .3, (255, 255, 255, 220))
    elif k == 'cot_3d':
        n = 16; v = muc(n); o_, s_ = W * .93 / n, W * .022
        for q in range(n):
            x0, x1, y1 = W * .01 + q * o_, W * .01 + q * o_ + o_ * .60, H * .97; y0 = y1 - H * (.05 + .78 * v[q]); u = q / (n - 1.0)
            d.polygon([(x1, y0), (x1 + s_, y0 - s_ * .7), (x1 + s_, y1 - s_ * .7), (x1, y1)], fill=mau(u, 255, .50)); d.polygon([(x0, y0), (x0 + s_, y0 - s_ * .7), (x1 + s_, y0 - s_ * .7), (x1, y0)], fill=tuple(int(a_ + (255 - a_) * .5) for a_ in mau(u)[:3]) + (255,)); d.rectangle([x0, y0, x1, y1], fill=mau(u))
    elif k == 'kim_cuong':
        n = 23; v = muc(n, True); o_ = W / n
        for q in range(n): x, h_ = (q + .5) * o_, H * (.05 + .43 * v[q]); d.polygon([(x, H / 2 - h_), (x + o_ * .46, H / 2), (x, H / 2 + h_), (x - o_ * .46, H / 2)], fill=mau(q / (n - 1.0))); d.polygon([(x, H / 2 - h_), (x, H / 2 + h_), (x - o_ * .46, H / 2)], fill=mau(q / (n - 1.0), 255, .78))
    elif k == 'dan_piano':
        n = 21; v = muc(n, False, 1.15); o_ = W / n; y0 = H * .34
        for q in range(n):
            nh = v[q] > .46; hop(q * o_ + 1, y0 + (H * .02 if nh else 0), (q + 1) * o_ - 1, H - 1, o_ * .12, mau(q / (n - 1.0)) if nh else (250, 250, 252, 255)); h_ = H * .30 * v[q]; hop(q * o_ + o_ * .28, y0 - H * .03 - h_, (q + 1) * o_ - o_ * .28, y0 - H * .03, o_ * .2, mau(q / (n - 1.0), 230))
        for q in range(n - 1):
            if q % 7 not in (2, 6): hop((q + 1) * o_ - o_ * .28, y0, (q + 1) * o_ + o_ * .28, y0 + H * .38, o_ * .08, (20, 20, 26, 255))
    elif k == 'cot_dinh':
        n = 30; v = muc(n); o_ = W / n
        a_ = o.an['dai'][max(0, i - int(o.an['fps'] * .9)):i + 1].astype(np.float32) / 255.0; tg = np.arange(len(a_))[::-1] / float(o.an['fps']); j_ = np.linspace(1, 54, n).astype(int); dinh = np.clip((a_[:, j_] * o.nhay) - (tg[:, None] ** 2) * .9, 0, 1).max(0)
        for q in range(n): hop(q * o_ + o_ * .14, H * (.97 - .86 * v[q]), (q + 1) * o_ - o_ * .14, H, o_ * .08, mau(v[q])); y = H * (.93 - .86 * max(dinh[q], v[q])); hop(q * o_ + o_ * .14, y - H * .028, (q + 1) * o_ - o_ * .14, y, 2, tr)
    elif k == 'thanh_pho':
        n = 24; v = muc(n, True); o_ = W / n; rs = np.random.RandomState(4); rr = rs.uniform(.55, 1, n); cs = rs.rand(n, 14, 3)
        for q in range(n):
            y = H * (.94 - .80 * v[q] * rr[q]); d.rectangle([q * o_, y, (q + 1) * o_ - 1, H], fill=(18, 20, 38, 240))
            if q % 5 == 2: day([(q * o_ + o_ / 2, y), (q * o_ + o_ / 2, y - H * .07)], (18, 20, 38, 240), 3); tron(q * o_ + o_ / 2, y - H * .07, 3, (255, 60, 60, 255))
            e_ = 0; yy = y + H * .05
            while yy < H - H * .03 and e_ < 14:
                for z in range(3):
                    if cs[q, e_, z] > .42: d.rectangle([q * o_ + o_ * (.14 + z * .27), yy, q * o_ + o_ * (.31 + z * .27), yy + H * .032], fill=mau(0, 140 + 115 * cs[q, e_, z]))
                yy += H * .068; e_ += 1
    elif k == 'co_song':
        n = 110; v = muc(n, True); rs = np.random.RandomState(2); rr, gg = rs.uniform(.5, 1, n), rs.uniform(-.2, .2, n)
        for q in range(n):
            x, L = W * (q + .5) / n, H * (.16 + .80 * v[q]) * rr[q]; g = gg[q] + .22 * sin(t * 1.9 + q * .22); x2, y2 = x + L * sin(g), H - L * cos(g); day([(x, H), (x + L * .45 * sin(g * .4), H - L * .5), (x2, y2)], mau(1 - v[q]), W * .0045); tron(x2, y2, W * .0042, mau(0))
    elif k == 'radio_go':
        def nen(e):
            e.rounded_rectangle([0, H * .03, W - 1, H * .94], radius=H * .16, fill=(104, 58, 28, 255), outline=(60, 32, 14, 255), width=int(H * .018)); e.rounded_rectangle([W * .02, H * .065, W * .98, H * .90], radius=H * .13, outline=(168, 104, 56, 255), width=int(H * .014))
            for x in (.12, .80): e.rectangle([W * x, H * .94, W * (x + .08), H * .99], fill=(50, 26, 12, 255))
            e.rounded_rectangle([W * .055, H * .14, W * .47, H * .83], radius=H * .07, fill=(58, 36, 20, 255)); e.rounded_rectangle([W * .52, H * .14, W * .945, H * .47], radius=H * .05, fill=(252, 234, 190, 255), outline=(60, 32, 14, 255), width=int(H * .014))
            f1 = _font_song(H * .046, True)
            for q, n_ in enumerate(('88', '92', '96', '100', '104', '108')): x = W * (.555 + q * .071); e.text((x, H * .235), n_, font=f1, fill=(96, 48, 20, 255), anchor='mm')
            for q in range(26): x = W * (.555 + q * .0142); e.line([(x, H * .33), (x, H * (.40 if q % 5 == 0 else .37))], fill=(96, 48, 20, 255), width=2)
            for x in (.59, .875): e.ellipse([W * x - H * .085, H * .62, W * x + H * .085, H * .79], fill=(232, 200, 140, 255), outline=(60, 32, 14, 255), width=int(H * .014))
        tinh(nen); v = muc(13, True)
        for q in range(13): x = W * (.078 + q * .0293); h_ = H * (.03 + .27 * v[q]); hop(x, H * .19, x + W * .017, H * .78, W * .01, (150, 112, 70, 255)); hop(x, H * .485 - h_, x + W * .017, H * .485 + h_, W * .01, mau(q / 12.0))
        x = W * (.555 + .355 * ti); day([(x, H * .17), (x, H * .44)], (220, 38, 38, 255), H * .014)
        for x, g in ((.59, t * .5), (.875, -2 + 2.4 * float(v.mean()) * 2)): day([(W * x, H * .705), (W * x + H * .07 * sin(g), H * .705 - H * .07 * cos(g))], (90, 48, 20, 255), H * .018)
        chu(ten, W * .7325, H * .555, H * .075, True, 'mm', (253, 230, 180, 255), rong=W * .41)
    elif k == 'may_hat':
        v = muc(5); g = t * 3.4
        d.rounded_rectangle([W * .08, H * .72, W * .86, H * .95], radius=H * .03, fill=(112, 62, 30, 255), outline=(64, 34, 14, 255), width=int(H * .012)); d.rounded_rectangle([W * .13, H * .765, W * .81, H * .905], radius=H * .02, outline=(190, 126, 70, 255), width=int(H * .010)); d.rectangle([W * .04, H * .95, W * .90, H * .985], fill=(70, 38, 18, 255))
        cx, cy, rx, ry = W * .44, H * .675, W * .33, H * .075; d.ellipse([cx - rx, cy - ry + H * .015, cx + rx, cy + ry + H * .015], fill=(10, 10, 12, 255)); d.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=(30, 30, 36, 255))
        for q in (.85, .70, .55): d.ellipse([cx - rx * q, cy - ry * q, cx + rx * q, cy + ry * q], outline=(62, 62, 72, 255), width=2)
        for q in (0, math.pi): d.polygon([(cx, cy), (cx + rx * .97 * cos(g + q), cy + ry * .97 * sin(g + q)), (cx + rx * .97 * cos(g + q + .32), cy + ry * .97 * sin(g + q + .32))], fill=(74, 74, 86, 255))
        d.ellipse([cx - rx * .32, cy - ry * .32, cx + rx * .32, cy + ry * .32], fill=(200, 50, 40, 255)); tron(cx, cy, W * .010, (240, 240, 240, 255))
        day([(W * .30, H * .665), (W * .25, H * .54), (W * .33, H * .46), (W * .44, H * .455)], mau(.8), W * .030)
        z = 1 + .05 * nhip; ax, ay, px, py = .80, -.60, .60, .80; nx, ny = W * .42, H * .47; dai_ = W * .36 * (1 + .02 * nhip); tren, duoi = [], []
        for u in np.linspace(0, 1, 14): w_ = W * (.016 + .225 * u ** 2.3 * z); x, y = nx + ax * dai_ * u, ny + ay * dai_ * u; tren.append((x - px * w_, y - py * w_)); duoi.append((x + px * w_, y + py * w_))
        giua = [((x1 + x2) / 2, (y1 + y2) / 2) for (x1, y1), (x2, y2) in zip(tren, duoi)]; d.polygon(tren + duoi[::-1], fill=mau(.80)); d.polygon(tren + giua[::-1], fill=mau(.35)); mx, my = giua[-1]
        for R, e_, f in ((.243, .085, mau(0)), (.205, .064, mau(1, 255, .60)), (.10, .030, mau(1, 255, .32))): d.polygon([(mx + W * (e_ * cos(a_) * ax + R * z * sin(a_) * px), my + W * (e_ * cos(a_) * ay + R * z * sin(a_) * py)) for a_ in np.linspace(0, P, 40)], fill=f)
        m = float(b[1:30].mean()) * o.nhay
        for q in range(4): u = (t * .5 + q * .25) % 1.0; _ve_icon(d, 'not', W * (.80 + .15 * u + .02 * sin(u * 9 + q)), H * (.24 - .20 * u + .10 * (q % 2)), W * .075, mau(q % 2, 255 * min(1, u * 5) * (1 - u) * min(1, .25 + m * 3)))
    elif k == 'jukebox':
        v = muc(9); R = W * .46; c = W / 2
        def vom(r, f, y1, e): e.pieslice([c - r, W * .49 - r, c + r, W * .49 + r], 180, 360, fill=f); e.rectangle([c - r, W * .48, c + r, y1], fill=f)
        vom(R * 1.04, (70, 34, 18, 255), H * .95, d)
        for q in range(4): vom(R * (.98 - q * .075), mau(q / 3.0, 255, .45 + .55 * min(1, float(v[q * 2]) * 1.6)), H * (.93 - q * .012), d); vom(R * (.98 - q * .075 - .035), (70, 34, 18, 255), H * (.92 - q * .012), d)
        vom(R * .66, (18, 16, 26, 255), H * .46, d); n = 11; v2 = muc(n, True)
        for q in range(n): h_ = H * (.012 + .13 * v2[q]); x = c + (q - 5) * W * .052; hop(x - W * .017, H * .30 - h_, x + W * .017, H * .30 + h_, W * .02, mau(q / 10.0))
        hop(c - W * .33, H * .48, c + W * .33, H * .57, W * .02, (253, 244, 214, 255)); chu(ten, c, H * .525, W * .062, True, 'mm', (90, 30, 20, 255), rong=W * .60)
        hop(c - W * .33, H * .60, c + W * .33, H * .89, W * .03, (36, 20, 14, 255))
        for q in range(9): x = c + (q - 4) * W * .071; hop(x - W * .016, H * .62, x + W * .016, H * .87, W * .01, mau(q / 8.0, 255, .35 + .65 * float(v[q])))
        hop(W * .02, H * .94, W * .98, H * .995, W * .02, (50, 24, 12, 255))
    elif k == 'dia_45':
        if 'dia' not in o.chu_nho_anh: o.chu_nho_anh['dia'] = _ve_dia(int(H * .88), 'than')
        n = max(30, int(o.an['fps'] * 4)); q_ = i % n
        if ('d', q_) not in o.chu_nho_anh: o.chu_nho_anh[('d', q_)] = o.chu_nho_anh['dia'].rotate(-360.0 * q_ / n, resample=Image.BILINEAR)
        im.alpha_composite(o.chu_nho_anh[('d', q_)], (int(H * .48), int(H * .06))); hop(0, 0, H, H - 1, H * .03, (250, 240, 214, 255))
        for q in range(4): r = H * (.82 - q * .13); d.pieslice([-r, H - r, r, H + r], 270, 360, fill=mau(q / 3.0))
        d.pieslice([-H * .30, H * .70, H * .30, H * 1.30], 270, 360, fill=(250, 240, 214, 255)); chu('STEREO', H * .95, H * .08, H * .07, True, 'rm', (120, 60, 30, 255)); d.rectangle([0, H * .995, H, H], fill=(0, 0, 0, 0))
        x0 = H * 1.46; chu('NOW PLAYING', x0, H * .16, H * .10, True, f=mau(.33)); chu(ten, x0, H * .34, H * .112, True, rong=W - x0 - 4); v = muc(20, True); o_ = (W * .98 - x0) / 20
        for q in range(20): h_ = H * (.01 + .13 * v[q]); hop(x0 + q * o_ + o_ * .2, H * .62 - h_, x0 + (q + 1) * o_ - o_ * .2, H * .62 + h_, o_, mau(q / 19.0))
        tiendo(x0, W * .97, H * .84, H * .012, (250, 240, 214, 255)); chu(g_, x0, H * .94, H * .075, False); chu(t_, W * .97, H * .94, H * .075, False, 'rm')
    elif k == 'soc_retro':
        x = np.linspace(0, 1, 60); bien = np.clip(np.sin(x * math.pi) * 6, 0, 1); m = float(b[1:14].mean()) * o.nhay
        for q in range(5):
            y = H * (.20 + q * .15) + H * (.05 + .20 * min(1, m)) * np.sin(x * 9 + t * 1.9 + q * .28) * np.sin(x * math.pi) ** .7; day_ = H * .075 * (1 + .5 * float(b[4 + q * 9]))
            d.polygon([(W * a_, b_ - day_ * c_) for a_, b_, c_ in zip(x, y, bien)] + [(W * a_, b_ + day_ * c_) for a_, b_, c_ in zip(x[::-1], y[::-1], bien[::-1])], fill=mau(q / 4.0))
    elif k == 'mic_co':
        c, y0 = W / 2, H * .40; v = muc(41, True)
        for q in range(41): g = P * .5 * (q / 20.0 - 1) * .92; r = H * .39; r2 = r + H * (.01 + .17 * v[q]); day([(c + r * sin(g), y0 - r * cos(g)), (c + r2 * sin(g), y0 - r2 * cos(g))], mau(abs(q / 20.0 - 1)), W * .013)
        hop(c - W * .03, H * .66, c + W * .03, H * .90, 3, (150, 154, 168, 255)); hop(c - W * .17, H * .885, c + W * .17, H * .955, H * .03, (110, 114, 128, 255)); hop(c - W * .17, H * .10, c + W * .17, H * .70, W * .15, (206, 210, 222, 255), (96, 100, 114, 255), W * .010)
        for q in range(-3, 4): hop(c + q * W * .042 - W * .012, H * (.145 + .012 * q * q), c + q * W * .042 + W * .012, H * .385, W * .01, (58, 60, 72, 255)); hop(c + q * W * .042 - W * .012, H * .455, c + q * W * .042 + W * .012, H * (.655 - .012 * q * q), W * .01, (58, 60, 72, 255))
        hop(c - W * .185, H * .39, c + W * .185, H * .45, W * .01, mau(.6)); tron(c, H * .42, W * .022, (255, 246, 210, 255))
    elif k == 'ampli':
        def nen(e):
            e.rounded_rectangle([W * .40, 0, W * .60, H * .10], radius=H * .03, outline=(60, 62, 72, 255), width=int(H * .028)); e.rounded_rectangle([0, H * .05, W - 1, H * .97], radius=H * .05, fill=(26, 26, 32, 255), outline=(70, 72, 84, 255), width=int(H * .012)); e.rounded_rectangle([W * .03, H * .09, W * .97, H * .25], radius=H * .02, fill=(224, 196, 130, 255)); e.rounded_rectangle([W * .03, H * .28, W * .97, H * .93], radius=H * .02, fill=(48, 44, 44, 255))
            for q in range(0, 64): e.line([(W * (.035 + q * .0147), H * .285), (W * (.035 + q * .0147), H * .925)], fill=(64, 58, 56, 255), width=2)
            for x, y in ((.02, .07), (.98, .07), (.02, .95), (.98, .95)): e.ellipse([W * x - H * .03, H * y - H * .03, W * x + H * .03, H * y + H * .03], fill=(160, 164, 178, 255))
        tinh(nen); v = muc(6)
        for q in range(6): x = W * (.10 + q * .115); tron(x, H * .17, H * .048, (30, 30, 36, 255)); g = -2.3 + 4.6 * min(1, float(v[q]) * 1.4); day([(x, H * .17), (x + H * .042 * sin(g), H * .17 - H * .042 * cos(g))], tr, H * .012)
        tron(W * .90, H * .17, H * .030, (255, int(40 + 120 * nhip), 40, 255)); n = 23; v = muc(n, True)
        for q in range(n): h_ = H * (.012 + .25 * v[q]); x = W * (.5 + (q - 11) * .0385); hop(x - W * .0125, H * .59 - h_, x + W * .0125, H * .59 + h_, W * .012, mau(abs(q - 11) / 11.0))
        hop(W * .30, H * .84, W * .70, H * .915, H * .01, (224, 196, 130, 255)); chu(ten, W * .5, H * .878, H * .052, True, 'mm', (40, 30, 20, 255), rong=W * .37)
    elif k == 'day_dan':
        for q in range(1, 9): day([(W * q / 9.0, H * .06), (W * q / 9.0, H * .94)], (255, 255, 255, 46), H * .012)
        x = np.linspace(0, 1, 90)
        for q in range(6):
            m = min(1.0, float(b[2 + q * 7:9 + q * 7].mean()) * 1.7 * o.nhay); y0 = H * (.12 + q * .152); y = y0 + H * .085 * m * np.sin(x * math.pi) * np.sin(x * math.pi * (2 + q % 3)) * cos(t * (31 + q * 5)); c = mau(q / 5.0); pts = [(W * a_, b_) for a_, b_ in zip(x, y)]
            day(pts, c[:3] + (int(40 + 90 * m),), H * .050); day(pts, c, H * (.026 - q * .0026))
    elif k in ('guitar_go', 'guitar_dien'):
        go = k == 'guitar_go'; v = muc(30)
        if not go:
            for q in range(30): h_ = H * (.03 + .42 * v[q]); x = W * (.42 + q * .0192); hop(x - W * .005, H * .5 - h_, x + W * .005, H * .5 + h_, W * .006, mau(q / 29.0, 120))
        def nen(e):
            e.rectangle([W * .36, H * .455, W * .87, H * .565], fill=(74, 44, 24, 255))
            for q in range(13): x = W * (.87 - .50 * (1 - .5 ** (q / 7.0)) / (1 - .5 ** (12 / 7.0))); e.line([(x, H * .455), (x, H * .565)], fill=(206, 210, 220, 255), width=3)
            for q in (2, 4, 6, 8): x = W * (.852 - q * .038); e.ellipse([x - H * .014, H * .496, x + H * .014, H * .524], fill=(240, 240, 235, 255))
            e.polygon([(W * .87, H * .45), (W * .905, H * .40), (W * .995, H * .42), (W * .985, H * .60), (W * .905, H * .62), (W * .87, H * .57)], fill=(94, 54, 28, 255) if go else mau(.15, 255, .8))
            for q in range(3):
                for y in (.385, .635): e.ellipse([W * (.915 + q * .028) - H * .018, H * y - H * .018, W * (.915 + q * .028) + H * .018, H * y + H * .018], fill=(216, 220, 230, 255))
            if go:
                for z, f in ((1.0, (110, 60, 24, 255)), (.95, (222, 160, 86, 255)), (.90, (236, 180, 106, 255))): e.ellipse([W * .155 - H * .48 * z, H * .51 - H * .48 * z, W * .155 + H * .48 * z, H * .51 + H * .48 * z], fill=f) if False else None
                for z, f in ((0, (104, 56, 22, 255)), (H * .020, (228, 168, 92, 255))):
                    e.ellipse([z + W * .005, H * .03 + z, W * .005 + H * .96 - z, H * .99 - z], fill=f); e.ellipse([W * .22 + z, H * .13 + z, W * .22 + H * .76 - z, H * .89 - z], fill=f); e.rectangle([W * .18, H * (.17 if z == 0 else .20), W * .31, H * (.85 if z == 0 else .82)], fill=f)
                e.ellipse([W * .315 - H * .155, H * .355, W * .315 + H * .155, H * .665], fill=(120, 66, 28, 255)); e.ellipse([W * .315 - H * .125, H * .385, W * .315 + H * .125, H * .635], fill=(30, 18, 10, 255)); e.rounded_rectangle([W * .105, H * .38, W * .128, H * .64], radius=4, fill=(64, 36, 18, 255))
            else:
                pt = [(.03, .50), (.04, .22), (.12, .08), (.22, .12), (.30, .24), (.37, .18), (.43, .12), (.425, .24), (.385, .38), (.385, .64), (.42, .80), (.40, .90), (.33, .84), (.28, .80), (.20, .92), (.10, .93), (.04, .78)]
                a_ = np.array(pt + pt[:3]); u = np.linspace(1, len(pt) + 1, 160); j_ = np.minimum(u.astype(int), len(pt)); f_ = (u - j_)[:, None]; p0, p1, p2, p3 = a_[j_ - 1], a_[j_], a_[np.minimum(j_ + 1, len(a_) - 1)], a_[np.minimum(j_ + 2, len(a_) - 1)]
                cu = .5 * (2 * p1 + (p2 - p0) * f_ + (2 * p0 - 5 * p1 + 4 * p2 - p3) * f_ ** 2 + (3 * p1 - p0 - 3 * p2 + p3) * f_ ** 3); e.polygon([(W * x, H * y) for x, y in cu], fill=mau(.1), outline=(30, 10, 10, 255)); e.polygon([(W * x, H * y) for x, y in ((.13, .62), (.36, .60), (.37, .70), (.30, .74), (.20, .80))], fill=(250, 246, 236, 255))
                for x in (.20, .29): e.rounded_rectangle([W * x, H * .40, W * x + W * .022, H * .62], radius=4, fill=(24, 24, 28, 255), outline=(200, 204, 214, 255), width=3)
                e.rounded_rectangle([W * .115, H * .41, W * .135, H * .61], radius=4, fill=(190, 194, 206, 255)); e.rectangle([W * .36, H * .455, W * .42, H * .565], fill=(74, 44, 24, 255))
                for x in (.24, .28): e.ellipse([W * x - H * .025, H * .695, W * x + H * .025, H * .745], fill=(30, 30, 36, 255))
        if go: tinh(nen)
        else:
            if 'gt' not in o.chu_nho_anh: a = Image.new('RGBA', (W, H), (0, 0, 0, 0)); nen(ImageDraw.Draw(a)); o.chu_nho_anh['gt'] = a
            im.alpha_composite(o.chu_nho_anh['gt']); d = ImageDraw.Draw(im)
        x = np.linspace(0, 1, 50)
        for q in range(6): m = min(1, float(b[2 + q * 7:9 + q * 7].mean()) * 1.6 * o.nhay); y = H * (.470 + q * .016) + H * .030 * m * np.sin(x * math.pi) * cos(t * (37 + q * 6)); day([(W * (.118 + .76 * a_), b_) for a_, b_ in zip(x, y)], (245, 240, 225, 255), 3)
        if go:
            for q in range(3): r = H * (.17 + .10 * q); a_ = max(0.0, min(1, float(b[1:12].mean()) * 2.6 * o.nhay - q * .5)); lop = [W * .315 - r, H * .51 - r, W * .315 + r, H * .51 + r]; d.arc(lop, -62, -20, fill=mau(0, 255 * a_), width=int(H * .016)); d.arc(lop, 20, 62, fill=mau(0, 255 * a_), width=int(H * .016))
    elif k == 'duong_chieu':
        y0, c = H * .56, W / 2; R = H * .40; d.pieslice([c - R, y0 - R, c + R, y0 + R], 180, 360, fill=mau(0)); n = 36; v = muc(n, True, .9)
        for q in range(n): h_ = H * (.02 + .50 * v[q]) * (.45 + .55 * abs(q - 17.5) / 17.5); x = W * q / n; d.rectangle([x, y0 - h_, x + W / n * .72, y0], fill=mau(.35 + .6 * abs(q - 17.5) / 17.5))
        d.polygon([(c - W * .02, y0), (c + W * .02, y0), (W * .80, H), (W * .20, H)], fill=(34, 34, 44, 255)); d.line([(0, y0), (W, y0)], fill=mau(1), width=int(H * .012))
        for q in range(6): u = ((q / 6.0 + t * .45) % 1.0) ** 2.2; u2 = min(1, u + .02 + .10 * u); y1, y2 = y0 + (H - y0) * u, y0 + (H - y0) * u2; d.polygon([(c - W * .016 * u, y1), (c + W * .016 * u, y1), (c + W * .016 * u2, y2), (c - W * .016 * u2, y2)], fill=(255, 236, 150, 255))
        for k_ in (-1, 1): day([(c + k_ * W * .02, y0), (c + k_ * W * .30, H)], mau(.5), H * .012)
    elif k == 'nhan_tim':
        n = 25; v = np.convolve(np.pad(muc(n, True), 2, mode='edge'), np.array([1, 2, 3, 2, 1]) / 9.0, 'valid'); c, yc = W / 2, H * .48
        for q in range(n):
            x = abs(q - 12) / 12.4; top = .34 + .42 * math.sqrt(max(0, 1 - (2 * x - 1) ** 2)); bot = .95 - 1.12 * x ** 1.22; l = .52 + .48 * min(1, v[q] * 1.5) * (1 + .12 * nhip); X = c + (q - 12) / 12.4 * W * .46
            y1, y2 = yc - top * H * .58 * l, yc + bot * H * .52 * l; hop(X - W * .0125, y1, X + W * .0125, max(y2, y1 + W * .025), W * .02, mau(x * .7 + .1))
    elif k == 'tim_hang':
        n = 15; v = muc(n, True)
        for q in range(n): s_ = H * (.22 + .62 * v[q]); _ve_icon(d, 'tim', W * (q + .5) / n, H * .5 - H * .10 * v[q] * abs(sin(t * 3 + q)), min(s_, W / n * 1.12), mau(q / (n - 1.0)))
    elif k == 'tim_doi':
        s_ = o.an['song'][i].astype(np.float32) / 127.0; to = max(.12, float(np.abs(s_).max())); bien = min(1.0, .12 + float(b[1:40].mean()) * 2.2 * o.nhay); n = 60; y = np.interp(np.linspace(0, 200, n), np.arange(256), np.convolve(np.pad(s_, 2, mode='edge'), np.ones(5) / 5, 'valid')) / to * bien * np.sin(np.linspace(0, math.pi, n))
        for k_ in (-1, 1):
            pts = [(W / 2 + k_ * (H * .52 + (W / 2 - H * .54) * q / (n - 1.0)), H * .5 + H * .30 * y[q] * k_) for q in range(n)]; day(pts, mau(0, 70), H * .050); day(pts, mau(0), H * .022)
        z = H * (.70 + .22 * nhip); _ve_icon(d, 'tim', W / 2, H * .5, z * 1.12, mau(1, 110)); _ve_icon(d, 'tim', W / 2, H * .5, z, mau(0)); d.ellipse([W / 2 - z * .30, H * .5 - z * .26, W / 2 - z * .14, H * .5 - z * .12], fill=(255, 255, 255, 190))
    elif k == 'thu_tinh':
        for q in range(8):
            u = (t * .38 + q * .125) % 1.0; a_ = min(1, u * 6) * (1 - u); s_ = W * (.06 + .05 * (q % 3)) * (1 + .4 * nhip); _ve_icon(d, 'tim', W * (.5 + .36 * sin(q * 2.4 + u * 2.2)), H * (.58 - .55 * u), s_, mau(q % 2, 255 * min(1, a_ * 1.8)))
        d.polygon([(W * .10, H * .60), (W * .5, H * .36), (W * .90, H * .60)], fill=(236, 214, 190, 255)); hop(W * .17, H * .42, W * .83, H * .90, W * .02, (255, 255, 255, 255)); v = muc(13, True)
        for q in range(13): h_ = H * (.008 + .065 * v[q]); x = W * (.5 + (q - 6) * .043); hop(x - W * .012, H * .55 - h_, x + W * .012, H * .55 + h_, W * .02, mau(q % 2 * .5))
        d.polygon([(W * .10, H * .60), (W * .5, H * .80), (W * .10, H * .97)], fill=(250, 232, 212, 255)); d.polygon([(W * .90, H * .60), (W * .5, H * .80), (W * .90, H * .97)], fill=(250, 232, 212, 255)); d.polygon([(W * .10, H * .975), (W * .5, H * .70), (W * .90, H * .975)], fill=(255, 243, 228, 255)); day([(W * .10, H * .97), (W * .5, H * .705), (W * .90, H * .97)], (222, 196, 168, 255), W * .006); _ve_icon(d, 'tim', W * .5, H * .775, W * .13 * (1 + .15 * nhip), mau(0, 255, .9))
    elif k == 'hoa_hong':
        c = W / 2; cy = H * .46
        for k_ in (-1, 1): d.polygon([(c, H * .80), (c + k_ * W * .20, H * .72), (c + k_ * W * .40, H * .86), (c + k_ * W * .20, H * .95)], fill=(34, 120, 62, 255)); day([(c, H * .80), (c + k_ * W * .34, H * .855)], (22, 84, 42, 255), W * .008)
        for q, (so_, r0, rp) in enumerate(((9, .235, .175), (8, .190, .155), (7, .140, .135), (5, .090, .110), (3, .045, .080))):
            m = min(1.0, float(b[2 + q * 9:11 + q * 9].mean()) * 1.7 * o.nhay); r = W * r0 * (.92 + .28 * m)
            for e_ in range(so_): g = e_ * P / so_ + q * .5 + .10 * sin(t * .9 + q); x, y = c + r * cos(g), cy + r * sin(g); rr = W * rp; tron(x, y, rr, mau(1 - q * .22)); tron(x - rr * .05 * cos(g), y - rr * .05 * sin(g) , rr * .93, mau(.86 - q * .2))
        tron(c, cy, W * .045, mau(0))
    elif k == 'mu_cao_boi':
        n = 27; v = muc(n, True); c = W / 2
        for q in range(n): h_ = H * (.02 + .30 * v[q]); x = W * (.04 + .92 * q / (n - 1.0)); hop(x - W * .011, H * .97 - h_, x + W * .011, H * .97, W * .012, mau(abs(q - 13) / 13.0))
        dy = -H * .035 * nhip; y = lambda a_: H * a_ + dy
        d.polygon([(W * .02, y(.40)), (W * .10, y(.36)), (W * .24, y(.47)), (W * .40, y(.53)), (W * .60, y(.53)), (W * .76, y(.47)), (W * .90, y(.36)), (W * .98, y(.40)), (W * .86, y(.56)), (W * .66, y(.655)), (W * .50, y(.675)), (W * .34, y(.655)), (W * .14, y(.56))], fill=(146, 86, 40, 255))
        d.polygon([(W * .27, y(.50)), (W * .31, y(.16)), (W * .38, y(.06)), (W * .47, y(.10)), (W * .50, y(.15)), (W * .53, y(.10)), (W * .62, y(.06)), (W * .69, y(.16)), (W * .73, y(.50)), (W * .60, y(.56)), (W * .40, y(.56))], fill=(176, 108, 54, 255)); day([(W * .50, y(.15)), (W * .495, y(.28)), (W * .50, y(.36))], (126, 72, 32, 255), W * .010)
        d.polygon([(W * .277, y(.42)), (W * .40, y(.475)), (W * .60, y(.475)), (W * .723, y(.42)), (W * .73, y(.50)), (W * .60, y(.56)), (W * .40, y(.56)), (W * .27, y(.50))], fill=(70, 38, 18, 255)); s_ = W * .034; d.polygon([(c + s_ * (1 if q % 2 == 0 else .45) * sin(q * P / 10), y(.517) - s_ * (1 if q % 2 == 0 else .45) * cos(q * P / 10)) for q in range(10)], fill=(255, 214, 90, 255))
    elif k == 'banh_xe':
        c = W / 2; v = muc(30); v = np.concatenate([v[::-1], v]); g0 = t * .5
        for q in range(60): g = q * P / 60; r2 = W * (.375 + .11 * v[q]); day([(c + W * .37 * sin(g), c - W * .37 * cos(g)), (c + r2 * sin(g), c - r2 * cos(g))], mau(q % 30 / 29.0), W * .012)
        for q in range(12): g = q * P / 12 + g0; day([(c + W * .06 * sin(g), c - W * .06 * cos(g)), (c + W * .31 * sin(g), c - W * .31 * cos(g))], (176, 112, 58, 255), W * .026)
        for r, w_, f in ((.345, .050, (134, 80, 38, 255)), (.350, .010, (84, 48, 22, 255)), (.300, .008, (84, 48, 22, 255))): d.ellipse([c - W * r, c - W * r, c + W * r, c + W * r], outline=f, width=int(W * w_))
        tron(c, c, W * .085, (134, 80, 38, 255), (84, 48, 22, 255), W * .010); tron(c, c, W * (.030 + .015 * nhip), mau(0))
    elif k == 'hang_rao':
        n = 25; v = muc(n, True); o_ = W / n; rs = np.random.RandomState(6); m_ = rs.uniform(.82, 1.05, n)
        for y in (.62, .84): d.rectangle([0, H * y, W, H * (y + .060)], fill=(140, 92, 50, 255))
        for q in range(n): y = H * (.66 - .56 * v[q]); x0, x1 = q * o_ + o_ * .14, (q + 1) * o_ - o_ * .14; d.polygon([(x0, H), (x0, y + o_ * .34), ((x0 + x1) / 2, y), (x1, y + o_ * .34), (x1, H)], fill=mau(q / (n - 1.0), 255, min(1, m_[q])));  tron((x0 + x1) / 2, H * .65, o_ * .06, (80, 48, 24, 255)); tron((x0 + x1) / 2, H * .87, o_ * .06, (80, 48, 24, 255))
    elif k == 'bien_go':
        dx = W * .010 * sin(t * 1.7); y0 = H * .20
        for x in (.18, .82): day([(W * x, 0), (W * x + dx, y0 + H * .05)], (196, 160, 110, 255), W * .010)
        for q in range(3): hop(W * .03 + dx, y0 + q * H * .262, W * .97 + dx, y0 + q * H * .262 + H * .255, H * .03, [(150, 94, 48, 255), (138, 84, 42, 255), (146, 90, 46, 255)][q], (84, 48, 22, 255), H * .010)
        for q, (y, x1, x2) in enumerate(((.27, .10, .40), (.40, .55, .92), (.55, .08, .30), (.66, .62, .90), (.80, .20, .52), (.90, .60, .86))): day([(W * x1 + dx, H * y), (W * x2 + dx, H * (y + .012))], (116, 70, 34, 255), 3)
        for x in (.18, .82): tron(W * x + dx, y0 + H * .06, W * .012, (60, 36, 18, 255))
        chu('NOW PLAYING', W * .5 + dx, H * .325, H * .115, True, 'mm', mau(0)); chu(ten, W * .5 + dx, H * .575, H * .155, True, 'mm', (255, 250, 236, 255), rong=W * .84); v = muc(25, True)
        for q in range(25): h_ = H * (.010 + .085 * v[q]); x = W * (.5 + (q - 12) * .033) + dx; hop(x - W * .010, H * .845 - h_, x + W * .010, H * .845 + h_, W * .01, mau(abs(q - 12) / 12.0))
    elif k == 'xuong_rong':
        y0 = H * .90; R = H * .46; cx = W * .5; d.pieslice([cx - R, y0 - R * 1.1, cx + R, y0 + R * .9], 180, 360, fill=mau(0)); n = 44; v = muc(n, True)
        for q in range(n): h_ = H * (.03 + .62 * v[q]); x = W * q / n; d.rectangle([x, y0 - h_, x + W / n * .70, y0], fill=mau(.25 + .75 * abs(q - n / 2.0) / (n / 2.0)))
        d.rectangle([0, y0, W, H], fill=(60, 30, 34, 255))
        for x, s_ in ((.13, 1.0), (.86, .80), (.30, .48)):
            X, z, f = W * x, H * .60 * s_, (26, 74, 50, 255); w_ = z * .14; hop(X - w_, y0 - z, X + w_, y0 + 2, w_, f)
            for k_, yy, u in ((-1, .42, .30), (1, .56, .26)): hop(min(X, X + k_ * z * .34), y0 - z * yy - w_ * .7, max(X, X + k_ * z * .34), y0 - z * yy + w_ * .7, w_ * .7, f); hop(X + k_ * z * .34 - w_ * .7, y0 - z * (yy + u), X + k_ * z * .34 + w_ * .7, y0 - z * yy + w_ * .7, w_ * .7, f)
    elif k == 'piano_song':
        n = 35; v = muc(n); o_ = W / n; f_ = lambda x: H * (.20 + .11 * sin(x / W * 7.5 + t * 1.2) * (1 + 1.2 * nhip * .5)); cao = H * .56
        for q in range(n): x0, x1 = q * o_ + 1, (q + 1) * o_ - 1; nh = v[q] > .42; y0, y1 = f_(x0) + (H * .035 if nh else 0), f_(x1) + (H * .035 if nh else 0); d.polygon([(x0, y0), (x1, y1), (x1, y1 + cao), (x0, y0 + cao)], fill=mau(v[q]) if nh else (252, 251, 246, 255), outline=(70, 70, 80, 255))
        for q in range(n - 1):
            if q % 7 not in (2, 6): x = (q + 1) * o_; a_ = o_ * .29; d.polygon([(x - a_, f_(x - a_) - 1), (x + a_, f_(x + a_) - 1), (x + a_, f_(x + a_) + cao * .60), (x - a_, f_(x - a_) + cao * .60)], fill=(20, 20, 26, 255))
        pts = [(W * q / 40.0, f_(W * q / 40.0) - H * .012) for q in range(41)]; day(pts, mau(.7), H * .030)
    elif k == 'khuong_nhac':
        f_ = lambda x: H * .055 * sin(x * 5.5 + t * 1.3); x = np.linspace(0, 1, 40)
        for q in range(5): day([(W * a_, H * (.30 + q * .10) + f_(a_)) for a_ in x], mau(0, 200), H * .010)
        n = 16; v = muc(n, True)
        for q in range(n):
            u = (q + .5) / n; X, Y = W * u, H * (.74 - .48 * min(1, v[q] * 1.3)) + f_(u); c = mau(.2 + .8 * min(1, v[q] * 1.4)); rx, ry = H * .058, H * .042; len_ = Y > H * .5; d.ellipse([X - rx, Y - ry, X + rx, Y + ry], fill=c); y2 = Y - H * .25 if len_ else Y + H * .25; xs = X + rx * .9 if len_ else X - rx * .9; day([(xs, Y), (xs, y2)], c, H * .014)
            if q % 4 == 1: day([(xs, y2), (xs + H * .07, y2 + H * .07 * (1 if len_ else -1))], c, H * .020)
    elif k == 'saxo':
        a_ = float(b[2:20].mean()) * o.nhay
        for q in range(5): u = (t * .55 + q * .2) % 1.0; _ve_icon(d, 'not', W * (.83 + .12 * sin(u * 6 + q)), H * (.42 - .40 * u), W * .10 * (1 + .5 * nhip), mau(q % 2, 255 * min(1, u * 5) * (1 - u) * min(1, .3 + a_ * 3)))
        pt = [(.17, .10), (.24, .07), (.31, .10), (.34, .20), (.37, .45), (.41, .70), (.48, .84), (.59, .88), (.68, .80), (.71, .66), (.72, .52)]; a2 = np.array([pt[0]] + pt + [pt[-1]] * 2); u = np.linspace(1, len(pt), 70); j_ = np.minimum(u.astype(int), len(pt) - 1); f_ = (u - j_)[:, None]; p0, p1, p2, p3 = a2[j_ - 1], a2[j_], a2[j_ + 1], a2[j_ + 2]
        cu = .5 * (2 * p1 + (p2 - p0) * f_ + (2 * p0 - 5 * p1 + 4 * p2 - p3) * f_ ** 2 + (3 * p1 - p0 - 3 * p2 + p3) * f_ ** 3)
        for lop in (0, 1):
            for q, (x, y) in enumerate(cu): r = W * (.014 + .066 * (q / 69.0) ** 1.25); tron(x * W + (W * .012 if lop == 0 else 0), y * H + (W * .012 if lop == 0 else 0), r, mau(.95, 255, .75) if lop == 0 else mau(.55 - .45 * abs(q / 69.0 - .5)))
        z = 1 + .06 * nhip; d.ellipse([W * (.73 - .155 * z), H * (.47 - .065 * z), W * (.73 + .155 * z), H * (.47 + .065 * z)], fill=mau(0)); d.ellipse([W * (.73 - .115 * z), H * (.47 - .042 * z), W * (.73 + .115 * z), H * (.47 + .042 * z)], fill=mau(1, 255, .45)); d.polygon([(W * .10, H * .115), (W * .18, H * .08), (W * .19, H * .12), (W * .11, H * .145)], fill=(24, 24, 28, 255))
        for q in range(6): x, y = cu[16 + q * 6]; m = b[4 + q * 7]; tron(x * W, y * H, W * (.020 + .012 * min(1, m)), (255, 250, 230, 255), mau(1, 255, .7), W * .005)
    elif k == 'ly_cafe':
        for q in range(3):
            m = min(1.0, float(b[2 + q * 12:14 + q * 12].mean()) * 2 * o.nhay); u = np.linspace(0, 1, 26); x = W * (.36 + q * .13) + W * (.012 + .045 * m) * np.sin(u * 8 - t * 3 + q * 1.4) * u; y = H * (.44 - (.18 + .22 * m) * u); pts = list(zip(x, y))
            for s_ in range(0, 24, 3): day(pts[s_:s_ + 5], (255, 255, 255, int(215 * (1 - s_ / 25.0))), W * .026)
        d.ellipse([W * .10, H * .85, W * .86, H * .95], fill=(236, 224, 208, 255)); d.arc([W * .64, H * .50, W * .90, H * .76], -100, 110, fill=mau(.8), width=int(W * .04)); d.rounded_rectangle([W * .20, H * .46, W * .74, H * .88], radius=W * .10, fill=mau(.8)); d.rectangle([W * .20, H * .46, W * .74, H * .60], fill=mau(.8)); d.ellipse([W * .20, H * .425, W * .74, H * .505], fill=mau(.2)); d.ellipse([W * .225, H * .435, W * .715, H * .495], fill=(92, 52, 28, 255)); v = muc(9, True)
        for q in range(9): h_ = H * (.010 + .095 * v[q]); x = W * (.47 + (q - 4) * .045); hop(x - W * .013, H * .68 - h_, x + W * .013, H * .68 + h_, W * .02, (124, 66, 34, 255))
    elif k == 'cua_so':
        def nen(e):
            e.rounded_rectangle([0, 0, W - 1, H * .95], radius=H * .03, fill=(92, 60, 42, 255)); e.rectangle([W * .04, H * .05, W * .96, H * .89], fill=(24, 28, 58, 255)); e.ellipse([W * .70, H * .11, W * .70 + H * .19, H * .30], fill=(255, 244, 206, 255)); e.ellipse([W * .675, H * .09, W * .675 + H * .18, H * .27], fill=(24, 28, 58, 255)); e.rounded_rectangle([-2, H * .92, W, H - 1], radius=H * .02, fill=(120, 80, 56, 255))
        tinh(nen); n = 18; v = muc(n, True); rs = np.random.RandomState(3); rr = rs.uniform(.5, 1, n); cs = rs.rand(n, 12, 2); o_ = W * .92 / n
        for q in range(n):
            x0 = W * .04 + q * o_; y = H * (.84 - .52 * v[q] * rr[q]); d.rectangle([x0, y, x0 + o_ - 2, H * .89], fill=(46, 50, 92, 255)); yy, e_ = y + H * .03, 0
            while yy < H * .86 and e_ < 12:
                for z in range(2):
                    if cs[q, e_, z] > .45: d.rectangle([x0 + o_ * (.18 + z * .38), yy, x0 + o_ * (.42 + z * .38), yy + H * .030], fill=mau(cs[q, e_, z]))
                yy += H * .062; e_ += 1
        rs = np.random.RandomState(9)
        for q in range(46): x, p_, s_ = rs.rand(), rs.rand(), rs.uniform(.8, 1.5); y = (p_ + t * s_) % 1.0; X, Y = W * (.05 + .90 * x), H * (.05 + .78 * y); d.line([(X, Y), (X - W * .003, Y + H * .045)], fill=(170, 190, 235, 255), width=2)
        d.rectangle([W * .488, H * .05, W * .512, H * .89], fill=(92, 60, 42, 255)); d.rectangle([W * .04, H * .455, W * .96, H * .485], fill=(92, 60, 42, 255))
    elif k == 'ban_dj':
        def nen(e): e.rounded_rectangle([0, H * .02, W - 1, H * .98], radius=H * .07, fill=(24, 25, 34, 255), outline=(84, 88, 106, 255), width=int(H * .012)); e.rounded_rectangle([W * .375, H * .09, W * .625, H * .91], radius=H * .03, fill=(38, 40, 54, 255))
        tinh(nen)
        for x, s_, u in ((.19, 1, 0), (.81, -1, 1)):
            c, cy, R = W * x, H * .43, H * .31; g = t * 3.4 * s_; tron(c, cy, R * (1.06 + .05 * nhip), mau(u, 90)); tron(c, cy, R, (14, 14, 20, 255), mau(u), H * .016)
            for q in (.80, .62): d.ellipse([c - R * q, cy - R * q, c + R * q, cy + R * q], outline=(56, 58, 74, 255), width=3)
            tron(c, cy, R * .40, mau(u)); day([(c + R * .45 * sin(g), cy - R * .45 * cos(g)), (c + R * .92 * sin(g), cy - R * .92 * cos(g))], tr, H * .020); v = muc(4)
            for q in range(4): hop(c + (q - 2) * H * .155 + H * .012, H * .81, c + (q - 1) * H * .155 - H * .012, H * .91, H * .015, mau(u, 255, .25 + .75 * min(1, float(v[q]) * 1.7)))
        v = muc(10)
        for q in range(10):
            for e_ in range(9): d.rectangle([W * (.39 + q * .0225), H * (.53 - e_ * .045), W * (.407 + q * .0225), H * (.563 - e_ * .045)], fill=mau(q / 9.0) if e_ < v[q] * 9.5 else (58, 60, 78, 255))
        for q in range(3): x = W * (.42 + q * .08); d.rectangle([x - 3, H * .62, x + 3, H * .80], fill=(70, 72, 92, 255)); y = H * (.78 - .14 * min(1, float(v[q * 3]) * 1.4)); hop(x - W * .016, y - H * .022, x + W * .016, y + H * .022, H * .01, tr)
        x = W * (.5 + .07 * sin(t * 1.2)); d.rectangle([W * .41, H * .862, W * .59, H * .870], fill=(70, 72, 92, 255)); hop(x - W * .010, H * .83, x + W * .010, H * .902, H * .01, tr)
    elif k == 'synthwave':
        y0, c, R = H * .56, W / 2, H * .46
        for q in range(26): yy = y0 - R + R * q / 26.0; hw = math.sqrt(max(0, R * R - (y0 - yy) ** 2)); u = q / 25.0; (d.rectangle([c - hw, yy, c + hw, yy + R / 26.0 * (1.02 if u < .45 else 1.0 - (u - .45) * 1.1)], fill=mau(u * .5)) if hw > 1 else None)
        n = 40; v = muc(n, True)
        for q in range(n): h_ = H * (.012 + .44 * v[q]) * (.30 + .70 * abs(q - 19.5) / 19.5); x = W * q / n; d.rectangle([x, y0 - h_, x + W / n * .66, y0], fill=mau(.5 + .5 * abs(q - 19.5) / 19.5, 235))
        d.rectangle([0, y0, W, H], fill=(20, 8, 44, 220)); d.line([(0, y0), (W, y0)], fill=mau(.5), width=int(H * .014))
        for q in range(-9, 10): d.line([(c + q * W * .035, y0), (c + q * W * .16, H)], fill=mau(.5, 210), width=3)
        for q in range(7): u = ((q + t * 1.6) % 7 / 7.0) ** 2.3; d.line([(0, y0 + (H - y0) * u), (W, y0 + (H - y0) * u)], fill=mau(.5, 120 + 120 * u), width=int(2 + 4 * u))
    elif k == 'cau_disco':
        c, cy, R = W / 2, H * .52, W * .27; m = float(b[1:30].mean()) * o.nhay
        for q in range(14): g = q * P / 14 + t * .5; L = W * (.30 + .20 * min(1, float(b[2 + q * 3]) * 1.6)); d.polygon([(c + R * .6 * cos(g - .02), cy + R * .6 * sin(g - .02)), (c + L * cos(g - .07), cy + L * sin(g - .07)), (c + L * cos(g + .07), cy + L * sin(g + .07)), (c + R * .6 * cos(g + .02), cy + R * .6 * sin(g + .02))], fill=mau(q % 3 / 2.0, 130))
        d.line([(c, 0), (c, cy - R)], fill=(190, 194, 206, 255), width=int(W * .010)); hop(c - W * .03, cy - R - W * .02, c + W * .03, cy - R + W * .02, 4, (190, 194, 206, 255)); tron(c, cy, R, (60, 64, 84, 255)); nh = 11; rs = np.random.RandomState(8); ng = rs.rand(nh, 40)
        for e_ in range(nh):
            p0, p1 = math.pi * e_ / nh, math.pi * (e_ + 1) / nh; y1, y2 = cy - R * cos(p0), cy - R * cos(p1); r1, r2 = R * sin(p0), R * sin(p1); ns = max(6, int(20 * sin((p0 + p1) / 2)))
            for q in range(ns):
                a1, a2 = (q + t * 1.4) % ns / ns * math.pi, ((q + t * 1.4) % ns + .90) / ns * math.pi
                if a2 > math.pi: continue
                sg = .5 + .5 * sin(ng[e_, q] * 40 + t * 5 + q); l_ = .35 + .65 * sg ** 3 * (.6 + m); cl = mau(ng[e_, q]); z = min(1, l_); d.polygon([(c - r1 * cos(a1), y1 + 1), (c - r1 * cos(a2), y1 + 1), (c - r2 * cos(a2), y2 - 1), (c - r2 * cos(a1), y2 - 1)], fill=tuple(int(70 + (u_ - 70) * z) for u_ in cl[:3]) + (255,))
    elif k == 'tia_set':
        rs = np.random.RandomState(i // 3)
        for q in range(3):
            n = 34; m = .08 + .95 * min(1.0, float(b[1 + q * 10:14 + q * 10].mean()) * 1.6 * o.nhay); x = np.linspace(0, 1, n); y = rs.uniform(-1, 1, n) * np.where(np.arange(n) % 2 == 0, 1, -1) * np.sin(x * math.pi) ** .5 * m; y = np.abs(y) * np.where(np.arange(n) % 2 == 0, 1, -1) * .9; pts = [(W * a_, H * (.5 + .46 * b_)) for a_, b_ in zip(x, y)]
            c = mau(q / 2.0); d.line(pts, fill=c[:3] + (70,), width=int(H * .050)); d.line(pts, fill=c if q else (255, 255, 255, 255), width=int(H * (.018 if q == 0 else .012)))
    elif k == 'graffiti':
        n = 14; v = muc(n); o_ = W / n; den_ = (18, 18, 24, 255); y0 = H * .84; V = [(q * o_ + o_ * .10, (q + 1) * o_ - o_ * .10, y0 - H * (.07 + .72 * v[q])) for q in range(n)]; vi = H * .022
        for q, (x0, x1, y) in enumerate(V): hop(x0 - vi, y - vi, x1 + vi, y0 + vi, o_ * .22, den_); (hop((x0 + x1) / 2 - o_ * .10 - vi * .8, y0 - 6, (x0 + x1) / 2 + o_ * .10 + vi * .8, y0 + H * (.05 + .10 * ((q * 7) % 5) / 5.0) + vi, o_ * .2, den_) if q % 2 == 0 else None)
        for q, (x0, x1, y) in enumerate(V):
            c = mau(q / (n - 1.0)); hop(x0, y, x1, y0, o_ * .18, c); (hop((x0 + x1) / 2 - o_ * .10, y0 - 10, (x0 + x1) / 2 + o_ * .10, y0 + H * (.05 + .10 * ((q * 7) % 5) / 5.0), o_ * .2, c) if q % 2 == 0 else None); hop(x0 + o_ * .12, y + o_ * .14, x0 + o_ * .24, min(y0 - 4, y + o_ * .9), o_ * .1, (255, 255, 255, 225))
    elif k == 'lua_rock':
        n = 24; v = muc(n, True); o_ = W / (n + 1.0)
        for lop in range(4):
            z = 1 - lop * .24; c = mau(1 - lop / 3.0)
            for q in range(n): h_ = H * (.10 + .86 * v[q] * (.80 + .20 * sin(t * 11 + q * 1.7 + lop))) * z; x = (q + 1) * o_; w_ = o_ * 1.05 * (z * .6 + .4); g = o_ * .55 * sin(t * 7 + q * 1.3); d.polygon([(x - w_, H), (x - w_ * .85, H - h_ * .34), (x - w_ * .30 + g * .4, H - h_ * .70), (x + g, H - h_), (x + w_ * .42 + g * .3, H - h_ * .62), (x + w_ * .85, H - h_ * .30), (x + w_, H)], fill=c)
    elif k == 'den_long':
        n = 7; f_ = lambda u: H * (.05 + .13 * math.sin(u * math.pi)); day([(W * q / 30.0, f_(q / 30.0)) for q in range(31)], (120, 60, 30, 255), H * .014); v = muc(n, True)
        for q in range(n):
            u = (q + .5) / n; g = .13 * sin(t * 1.6 + q) * (1 + v[q]); x, y = W * u, f_(u); L = H * .10; X, Y = x + L * sin(g), y + L; R = min(H * .26, W / n * .40) * (.86 + .26 * v[q]); d.line([(x, y), (X, Y)], fill=(150, 80, 40, 255), width=int(H * .010)); cy = Y + R * .80
            d.ellipse([X - R * 1.10, cy - R * .90, X + R * 1.10, cy + R * .90], fill=mau(1, 30 + 90 * v[q])); d.ellipse([X - R, cy - R * .80, X + R, cy + R * .80], fill=mau(0, 255, .60 + .40 * min(1, float(v[q]) * 1.6)))
            for z in (.62, .24): d.ellipse([X - R * z, cy - R * .80, X + R * z, cy + R * .80], outline=mau(1), width=int(H * .010))
            hop(X - R * .42, cy - R * .92, X + R * .42, cy - R * .70, 4, mau(1)); hop(X - R * .42, cy + R * .70, X + R * .42, cy + R * .92, 4, mau(1))
            for z in (-.18, 0, .18): d.line([(X + R * z, cy + R * .92), (X + R * z * 1.5 + R * .25 * g * 4, cy + R * 1.45)], fill=mau(.6), width=int(H * .010))
    elif k == 'hoa_sen':
        c, y0 = W / 2, H * .86; m = min(1.0, float(b[1:22].mean()) * 1.8 * o.nhay)
        d.ellipse([W * .06, H * .80, W * .94, H * .99], fill=(30, 110, 74, 255)); d.ellipse([W * .14, H * .825, W * .86, H * .965], fill=(46, 140, 94, 255))
        for lop, (so_, L, w_, mo_) in enumerate(((9, .80, .105, 1.18), (7, .72, .100, .92), (5, .62, .092, .60), (3, .50, .080, .30))):
            for e_ in sorted(range(so_), key=lambda z: -abs(z - (so_ - 1) / 2.0)):
                u = (e_ - (so_ - 1) / 2.0) / max(1, (so_ - 1) / 2.0); l_ = H * L * (.82 + .22 * m + .10 * float(b[3 + (e_ * 5 + lop * 9) % 50])); g = u * mo_ * (.80 + .30 * m); pts = []
                for s_ in np.linspace(0, 1, 12): r = W * w_ * math.sin(s_ ** .8 * math.pi) ** .9; pts.append((s_ * l_, r))
                P1 = [(c + a_ * sin(g) + r * cos(g), y0 - a_ * cos(g) + r * sin(g)) for a_, r in pts] + [(c + a_ * sin(g) - r * cos(g), y0 - a_ * cos(g) - r * sin(g)) for a_, r in pts[::-1]]; d.polygon(P1, fill=mau(1 - lop * .27 - .10 * (1 - abs(u))), outline=mau(1, 255, .80))
        tron(c, y0 - H * .10, W * .035, (255, 214, 90, 255))
    elif k == 'bien_dua':
        y0, c, R = H * .60, W * .55, H * .38; tron(c, y0, R, mau(0)); d.rectangle([0, y0, W, H], fill=mau(1, 255, .38)); v = muc(9)
        for q in range(9): y = y0 + (H - y0) * (q + .5) / 9.0; w_ = W * (.05 + .34 * v[q]) * (1 - q * .04); dx = W * .02 * sin(t * 2.2 + q * 1.1); hop(c - w_ + dx, y - H * .010, c + w_ + dx, y + H * .010, H * .01, mau(q / 10.0))
        for x0, s_, k_ in ((.10, 1.0, 1), (.235, .74, 1), (.93, .86, -1)):
            f = (28, 20, 34, 255); bx, L = W * x0, H * .78 * s_; tx, ty = bx + k_ * H * .13 * s_, H * .94 - L; day([(bx, H * .99), (bx + k_ * H * .03 * s_, H * .94 - L * .5), (tx, ty)], f, H * .028 * s_)
            for q in range(7): g = -.35 + q * (math.pi + .7) / 6.0 + .07 * sin(t * 1.5 + q) * (1 + nhip); r = H * .27 * s_; px = [(tx + r * u * cos(g), ty - r * u * sin(g) * .72 + r * .50 * u * u) for u in (0, .35, .7, 1.0)]; d.line(px, fill=f, width=int(H * .034 * s_), joint='curve')
        d.rectangle([0, H * .965, W * .34, H], fill=(28, 20, 34, 255)); d.rectangle([W * .86, H * .965, W, H], fill=(28, 20, 34, 255))
    elif k == 'den_day':
        n = 15; v = muc(n); f_ = lambda u: H * (.10 + .20 * abs(math.sin(u * math.pi * 4))); day([(W * q / 96.0, f_(q / 96.0)) for q in range(97)], (34, 84, 54, 255), H * .030)
        for q in range(n):
            u = (q + .5) / n; x, y = W * u, f_(u) + H * .05; s_ = min(1.0, .25 + float(v[q]) * 1.5); r = H * .105; c = mau((q % 5) / 4.0); cy = y + H * .20; tron(x, cy, r * (1.25 + .45 * s_), c[:3] + (int(70 * s_),)); hop(x - r * .45, y, x + r * .45, y + H * .09, 3, (60, 64, 60, 255)); d.polygon([(x - r * .80, cy - r * .35), (x + r * .80, cy - r * .35), (x + r * .55, cy + r * .75), (x, cy + r * 1.55), (x - r * .55, cy + r * .75)], fill=mau((q % 5) / 4.0, 255, .40 + .60 * s_)); d.ellipse([x - r * .80, cy - r * .95, x + r * .80, cy + r * .55], fill=mau((q % 5) / 4.0, 255, .40 + .60 * s_)); d.ellipse([x - r * .42, cy - r * .55, x - r * .08, cy - r * .10], fill=(255, 255, 255, int(120 + 120 * s_)))
    elif k == 'cay_thong':
        c = W / 2; n = 13; v = muc(n); hop(c - W * .05, H * .90, c + W * .05, H * .99, 4, (112, 66, 34, 255)); bong_ = [(255, 70, 70), (255, 212, 60), (96, 165, 250), (244, 114, 182)]
        for q in range(n): y = H * (.16 + q * .058); w_ = W * (.05 + .034 * q) * (.62 + .60 * min(1, float(v[n - 1 - q]) * 1.3)); hop(c - w_, y, c + w_, y + H * .043, H * .022, mau(q / (n - 1.0))); u = sin(q * 2.3) * .72; tron(c + w_ * u, y + H * .022, W * .020, bong_[q % 4] + (255,)); (tron(c - w_ * u * .6, y + H * .022, W * .016, bong_[(q + 2) % 4] + (255,)) if q > 3 else None)
        s_ = W * .085 * (1 + .25 * nhip); tron(c, H * .085, min(s_ * 1.2, H * .083), (255, 226, 110, 60)); d.polygon([(c + s_ * (1 if q % 2 == 0 else .45) * sin(q * P / 10), H * .085 - s_ * (1 if q % 2 == 0 else .45) * cos(q * P / 10)) for q in range(10)], fill=(255, 220, 80, 255))
    elif k == 'la_cay':
        n = 22; v = muc(n, True); f_ = lambda u: H * (.5 + .07 * sin(u * 7 + t * .9)); day([(W * (.01 + .98 * q / 60.0), f_(q / 60.0)) for q in range(61)], mau(1, 255, .7), H * .026)
        for q in range(n):
            for k_ in (-1, 1): u = (q + .5 + .22 * k_) / n; x, y = W * (.02 + .96 * u), f_(u); L = H * (.10 + .34 * v[q]); g = .55 + .08 * sin(t * 2 + q); ex, ey = x + L * sin(g), y + k_ * L * cos(g); mx, my = (x + ex) / 2, (y + ey) / 2; nx, ny = -(ey - y) * .26, (ex - x) * .26; d.polygon([(x, y), (mx + nx - (ex - x) * .12, my + ny - (ey - y) * .12), (mx + nx * .8 + (ex - x) * .15, my + ny * .8 + (ey - y) * .15), (ex, ey), (mx - nx * .8 + (ex - x) * .15, my - ny * .8 + (ey - y) * .15), (mx - nx - (ex - x) * .12, my - ny - (ey - y) * .12)], fill=mau(.15 + .75 * ((q * 5 + k_) % 7) / 6.0)); d.line([(x, y), (ex, ey)], fill=mau(1, 160, .7), width=2)
    return _thu_anh(im, o)

def _thu_anh(im, o):
    """Thu nửa kích thước (khử răng cưa). PIL tự nhân sẵn alpha nên viền không bị lem màu nền."""
    import numpy as np
    return np.asarray(im.reduce(2))

class VeSong:
    """Vẽ từng khung hình của nhãn dán sóng nhạc (RGBA, nền trong suốt)."""
    def __init__(self, cfg, W, an, ds_bai=None):
        import numpy as np
        self.np, self.an = np, an
        k = cfg.get('kieu') if cfg.get('kieu') in KIEU_SONG else 'thanh_trang'
        self.s = s = KIEU_SONG[k]
        self.kieu, self.chu_nho, self.chu_nho_anh, self.ca_bai = k, {}, {}, None
        self.nhay = float(cfg.get('do_nhay') or 1.0)
        self.mau = MAU_SONG.get(cfg.get('mau') or 'goc', MAU_SONG['goc'])[1] or s['mau']
        self.W = W = max(32, int(W) // 2 * 2)
        self.H = H = max(16, int(W * s['ti_le']) // 2 * 2)
        self.ds_bai = ds_bai or [(0.0, 200.0, 'Song Title')]
        self.buf = np.zeros((H, W, 4), np.uint8)
        self.nen_khoa, self.dia_cache = None, {}
        x0, y0, w, h = 0, 0, W, H
        if s.get('nut'): h = int(H * {1: .60, 2: .46, 3: .42, 4: .1}[s['nut']])
        if s.get('the'): x0, y0, w, h = int(W * .33), int(H * .30), int(W * .61), int(H * .26)
        self.vung = (x0, y0, w, h)
        rs = np.random.RandomState(11)
        loai = s['loai']
        if loai in ('thanh', 'tron'):
            n = s['n']
            tu = s.get('tu', 'doi')
            p = np.linspace(2, 56, n) if tu == 'thuan' else np.abs(np.linspace(-1, 1, n)) * 46 + 1
            if loai == 'tron': p = np.abs((np.arange(n) + .5) / n * 2 - 1) * 48 + 1      # trầm ở dưới, cân hai bên
            i0 = np.floor(p).astype(int)
            self.i0, self.i1, self.fr = i0, np.minimum(i0 + 1, SO_DAI - 1), (p - i0).astype(np.float32)
            self.he = (1 - s.get('rang', 0) * rs.rand(n)).astype(np.float32)
            if loai == 'thanh' and s.get('bop'):
                self.he *= (np.cos(np.linspace(-1, 1, n) * np.pi / 2 * .97) ** s['bop']).astype(np.float32) * .92 + .08
            if s.get('hai'):      # hai cụm sóng
                self.he *= (.25 + .75 * np.abs(np.sin(np.linspace(.35, 2 * np.pi - .35, n)))).astype(np.float32)
        if loai == 'thanh':
            o = w / float(n)
            xs = np.arange(w) + .5
            self.cot = np.minimum((xs / o).astype(int), n - 1)
            lech = np.abs(xs - (self.cot + .5) * o)
            self.bk = max(.75, o * s['day'] / 2)
            neo = s.get('neo', 'giua')
            le = self.bk + 3 if not s.get('sang') else max(self.bk + 3, h * .10)
            ys = np.arange(h) + .5
            if neo == 'giua': v, self.cao = np.abs(ys - h / 2.0), h / 2.0 - le
            elif neo == 'duoi': v, self.cao = h - 1 - ys, h - le
            else:
                truc = h * .66
                v, self.cao = np.where(ys < truc, truc - ys, (ys - truc) * 2.0), truc - le
            self.v = v.astype(np.float32)[:, None]
            self.lech = lech.astype(np.float32)[None, :]
            pm = (np.clip(1 - self.v / max(self.cao, 1), 0, 1) if s.get('doc') else np.broadcast_to((xs / w)[None, :], (h, w)))
            self.rgb = _dai_mau(self.mau, np.broadcast_to(pm, (h, w)))
            self.che = None
            if s.get('led'):
                b = self.cao / s['led']
                self.che = ((self.v % b) < b * .68)
            if neo == 'guong':
                self.mo = np.where(ys < h * .66, 1.0, np.clip(.45 - (ys - h * .66) / h, 0, 1)).astype(np.float32)[:, None]
        elif loai == 'tron':
            yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
            c = (W - 1) / 2.0
            r, g = np.hypot(xx - c, yy - c), np.arctan2(xx - c, c - yy) / (2 * np.pi) % 1.0
            self.R = W / 2.0 * s['tam']
            self.cao = W / 2.0 - self.R - 4
            sel = np.flatnonzero((r > self.R - 6) & (r < W / 2.0))
            self.sel, r, g = sel, r.ravel()[sel], g.ravel()[sel]
            self.cot = (g * n).astype(int) % n
            goc = (g * n - self.cot - .5) / n * 2 * np.pi
            self.bk = max(.75, 2 * np.pi * self.R / n * s['day'] / 2)
            self.lech, self.v = np.abs(goc * r).astype(np.float32), (r - self.R).astype(np.float32)
            self.buf.reshape(-1, 4)[sel, :3] = _dai_mau(self.mau, g)
            if s.get('dia'):
                dk = int(self.R * 2 * .94) // 2 * 2
                self.dia, self.dia_vt = _ve_dia(dk, s['dia']), ((W - dk) // 2, (H - dk) // 2)
        elif loai == 'nui':
            p = np.linspace(2, 52, w) if s.get('tu') == 'thuan' else np.abs(np.linspace(-1, 1, w)) * 44 + 1
            tam = np.linspace(0, SO_DAI - 1, 24)
            K = np.exp(-((p[:, None] - np.arange(SO_DAI)[None, :]) / 1.9) ** 2)
            self.K = (K / K.sum(1, keepdims=True)).astype(np.float32)
            self.ria = np.clip(np.minimum(np.arange(w), w - 1 - np.arange(w)) / (w * .12), 0, 1).astype(np.float32)
            self.ys = np.arange(h, dtype=np.float32)[:, None]
            pm = np.broadcast_to((np.arange(w) / w)[None, :] if s.get('ngang') else (self.ys / h), (h, w))
            self.buf[:h, :w, :3] = _dai_mau(self.mau, pm)
            self.doc = np.clip(1.05 - self.ys / h * (.95 if s.get('ngang') else .45), 0, 1).astype(np.float32)
        elif loai in ('duong', 'tim'):
            self.ys = np.arange(h, dtype=np.float32)[:, None]
            self.xs = np.linspace(0, 1, w, dtype=np.float32)
            self.bao = np.clip(np.sin(self.xs * np.pi), 0, 1) ** 1.4
            if loai == 'tim': self.buf[..., :3] = _rgb(self.mau[0])
        elif loai == 'loa':
            yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
            xx, yy = (xx + .5) / H, (yy + .5) / H - .5
            than = np.maximum(np.maximum(.10 - xx, xx - .26), np.abs(yy) - .13)
            loe = np.maximum(np.maximum(.24 - xx, xx - .50), np.abs(yy) - (.13 + (xx - .24) * .85))
            self.than = np.clip(.5 - np.minimum(than, loe) * H, 0, 1) * 255
            r, g = np.hypot(xx - .50, yy), np.abs(np.arctan2(yy, xx - .50))
            self.cung = [np.clip(.5 + (.032 - np.abs(r - q)) * H, 0, 1) * np.clip((.80 - g) * 30, 0, 1) * 255 for q in (.20, .36, .52)]
            self.buf[..., :3] = _rgb(self.mau[0])
        elif loai == 'dia_phat':
            dk = int(H * .94) // 2 * 2
            self.dia, self.dia_vt = _ve_dia(dk, 'than'), (2, (H - dk) // 2)
        # bảng tra: khoảng cách tới mép cột -> độ đậm (kèm quầng sáng neon)
        e = np.arange(0, 2048) / 8.0 - 1.0
        lut = np.clip(.5 - e, 0, 1)
        if s.get('sang'):
            t = max(2.0, W * .006)
            lut = np.maximum(lut, np.where(e > -.5, .55 * np.exp(-np.clip(e, 0, None) / t), 1))
        self.lut = (lut * 255).astype(np.uint8)
        if s.get('nen') or s.get('the'):
            self.nen = np.array(_rgb(s.get('nen') or s['the']), np.int32)

    def _tra(self, d):
        np = self.np
        return self.lut[np.clip((d + 1.0) * 8.0, 0, 2047).astype(np.int16)]

    def _cot_cao(self, i):
        np = self.np
        b = self.an['dai'][i].astype(np.float32) / 255.0
        v = b[self.i0] * (1 - self.fr) + b[self.i1] * self.fr
        return np.clip(v * self.he * self.nhay, self.s.get('toi_thieu', .02), 1) * self.cao

    def _bai(self, t):
        for j in range(len(self.ds_bai) - 1, -1, -1):
            if t >= self.ds_bai[j][0] - 1e-6: return j
        return 0

    def _dan_dia(self, i):
        from PIL import Image
        np = self.np
        n = max(30, int(self.an['fps'] * 4))
        j = i % n
        if j not in self.dia_cache:
            self.dia_cache[j] = np.asarray(self.dia.rotate(-360.0 * j / n, resample=Image.BICUBIC))
        a = self.dia_cache[j]
        x, y = self.dia_vt
        o = self.buf[y:y + a.shape[0], x:x + a.shape[1]]
        np.copyto(o, a, where=(np.asarray(self.dia)[..., 3:] > 0))

    def _khung_tinh(self, t):
        """Phần ít thay đổi (nút bấm, tên bài, thời gian, thanh tiến độ): chỉ vẽ lại khi giây / vị trí đổi."""
        from PIL import Image, ImageDraw
        np, s, W, H = self.np, self.s, self.W, self.H
        j = self._bai(t)
        bd, dai, ten = self.ds_bai[j]
        ti = max(0.0, min(1.0, (t - bd) / max(dai, .1)))
        khoa = (j, int(t - bd), int(ti * W))
        if khoa == self.nen_khoa: return
        self.nen_khoa = khoa
        Q = 3
        im = Image.new('RGBA', (W * Q, H * Q), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        tr, mo = (255, 255, 255, 255), (255, 255, 255, 90)
        sang_ = bool(s.get('the')) and sum(_rgb(s['the'])) > 560
        if sang_: tr, mo = (17, 17, 17, 255), (205, 207, 214, 255)
        elif s.get('the'): mo = tuple(int(v + (255 - v) * .36) for v in _rgb(s['the'])) + (255,)     # trên thẻ phải là màu đặc, không nhìn xuyên xuống video
        nhan = _rgb(self.mau[-1] if s.get('nut') == 3 or s.get('the') else '#FFFFFF') + (255,)
        chu = []       # (text, x, y, cỡ, đậm, neo)
        def tien_do(x0, x1, y, day, mau):
            x0, x1, y, day = x0 * Q, x1 * Q, y * Q, day * Q
            d.rounded_rectangle([x0, y - day, x1, y + day], radius=day, fill=mo)
            xm = x0 + (x1 - x0) * ti
            d.rounded_rectangle([x0, y - day, max(xm, x0 + 2 * day), y + day], radius=day, fill=mau)
            d.ellipse([xm - day * 2.6, y - day * 2.6, xm + day * 2.6, y + day * 2.6], fill=mau)
        def nut(ds, y, co):
            for tn, x, k, m in ds: _ve_icon(d, tn, x * W * Q, y * Q, co * k * Q, m)
        day = max(1.0, W * .0045)
        g_, t_ = fmt_mmss(t - bd), fmt_mmss(dai)
        if s.get('the'):
            d.rounded_rectangle([1, 1, W * Q - 2, H * Q - 2], radius=H * Q * .12, fill=_rgb(s['the']) + (255,))
            b = H * .13
            d.rounded_rectangle([b * Q, b * Q, (H - b) * Q * .92, (H - b) * Q], radius=H * Q * .07, fill=nhan)
            _ve_icon(d, 'not', (b + (H - b) * .92) / 2 * Q, H / 2 * Q, H * .42 * Q, _rgb(s['the']) + (255,))
            chu.append((ten, W * .33, H * .19, H * .095, True, 'lm', W * .61))
            tien_do(W * .33, W * .94, H * .645, day, nhan)
            chu += [(g_, W * .33, H * .72, H * .06, False, 'lm', 0), (t_, W * .94, H * .72, H * .06, False, 'rm', 0)]
            nut([('tron_bai', .40, .8, mo), ('truoc', .52, .9, tr), ('dung_dac', .635, 1.5, nhan), ('sau', .75, .9, tr), ('lap', .87, .8, mo)], H * .835, H * .115)
        elif s['loai'] == 'dia_phat':
            x0 = H * 1.10
            chu.append(('NOW PLAYING', x0, H * .24, H * .10, False, 'lm', 0))
            chu.append((ten, x0, H * .44, H * .155, True, 'lm', W * .98 - x0))
            tien_do(x0, W * .97, H * .64, day, tr)
            chu += [(g_, x0, H * .80, H * .10, False, 'lm', 0), (t_, W * .97, H * .80, H * .10, False, 'rm', 0)]
        else:
            k, y0 = s['nut'], self.vung[3]
            cao = H - y0
            co = W * .085
            if k == 1:
                tien_do(W * .02, W * .98, y0 + cao * .24, day, tr)
                nut([('tron_bai', .08, .8, tr), ('truoc', .29, .9, tr), ('dung_dac', .5, 1.6, tr), ('sau', .71, .9, tr), ('lap', .92, .8, tr)], y0 + cao * .68, co)
            elif k == 2:
                tien_do(W * .02, W * .98, y0 + cao * .13, day, tr)
                chu += [(g_, W * .02, y0 + cao * .31, W * .036, False, 'lm', 0), (t_, W * .98, y0 + cao * .31, W * .036, False, 'rm', 0)]
                nut([('tron_bai', .10, .8, tr), ('truoc', .30, .9, tr), ('dung_tron', .5, 1.6, tr), ('sau', .70, .9, tr), ('lap', .90, .8, tr)], y0 + cao * .69, co)
            elif k == 3:
                tien_do(W * .02, W * .98, y0 + cao * .14, day, nhan)
                nut([('tim', .07, 1.0, (239, 68, 68, 255)), ('truoc', .30, .9, tr), ('dung_dac', .5, 1.75, tr), ('sau', .70, .9, tr), ('cong', .93, .9, tr)], y0 + cao * .62, co)
            else:
                chu.append((ten, W * .5, H * .22, W * .052, True, 'mm', W * .96))
                tien_do(W * .02, W * .98, H * .62, day, tr)
                chu += [(g_, W * .02, H * .84, W * .034, False, 'lm', 0), (t_, W * .98, H * .84, W * .034, False, 'rm', 0)]
        im = im.resize((W, H), Image.LANCZOS)
        d = ImageDraw.Draw(im)
        for tx, x, y, co, dam, neo, rong in chu:
            f = _font_song(co, dam, tx)
            if rong and d.textlength(tx, font=f) > rong:
                while len(tx) > 2 and d.textlength(tx + '…', font=f) > rong: tx = tx[:-1]
                tx = tx.rstrip() + '…'
            try: d.text((x, y), tx, font=f, fill=tr, anchor=neo)
            except Exception: d.text((x, y - co / 2), tx, font=f, fill=tr)
        self.buf[:] = np.asarray(im)

    def khung(self, i):
        np, s = self.np, self.s
        i = min(max(0, i), self.an['n'] - 1)
        t = i / float(self.an['fps'])
        if s.get('nut') or s.get('the') or s['loai'] == 'dia_phat': self._khung_tinh(t)
        x0, y0, w, h = self.vung
        loai = s['loai']
        if loai == 've':
            self.buf[:] = _ve_net(self, i, t)
        elif loai == 'thanh':
            H = self._cot_cao(i)
            if s.get('led'):
                b = self.cao / s['led']; H = np.maximum(1, np.round(H / b)) * b
            hc = H[self.cot][None, :]
            if s.get('tron'):
                dv = np.maximum(self.v - np.maximum(hc - self.bk, 0), 0)
                a = self._tra(np.sqrt(dv * dv + self.lech * self.lech) - self.bk)
            else:
                a = self._tra(np.maximum(self.v - hc, self.lech - self.bk))
            if self.che is not None: a = a * self.che
            if s.get('neo') == 'guong': a = (a * self.mo).astype(np.uint8)
            o = self.buf[y0:y0 + h, x0:x0 + w]
            if s.get('nen') or s.get('the'):
                o[..., :3] = self.nen + ((self.rgb.astype(np.int32) - self.nen) * a[..., None] >> 8)
                o[..., 3] = 255
            else:
                o[..., :3] = self.rgb
                o[..., 3] = a
        elif loai == 'tron':
            H = self._cot_cao(i)[self.cot]
            a = self._tra(np.maximum(np.maximum(self.v - H, -self.v), self.lech - self.bk))
            self.buf.reshape(-1, 4)[self.sel, 3] = a
            if s.get('dia'): self._dan_dia(i)
        elif loai == 'nui':
            b = self.K @ (self.an['dai'][i].astype(np.float32) / 255.0)
            top = h - 2 - np.clip(b * self.ria * self.nhay * 1.15, .01, .97) * (h - 4)
            self.buf[:h, :w, 3] = np.clip(self.ys - top[None, :] + .5, 0, 1) * self.doc * 255
        elif loai == 'duong':
            b = self.an['dai'][i].astype(np.float32) / 255.0
            n = s['so']
            acc, al = np.zeros((h, w, 3), np.float32), np.zeros((h, w), np.float32)
            chu_ky = 2 * np.pi / 6.0
            for q in range(n):
                m = float(b[3 + q * 9:14 + q * 9].mean()) * self.nhay
                f = 1.2 + q * .55
                y = np.sin(self.xs * f * 2 * np.pi + t * chu_ky * (2 + q) * (1 if q % 2 else -1) + q * 1.7)
                y = y + .35 * np.sin(self.xs * (f * 2.3) * 2 * np.pi - t * chu_ky * 3 + q)
                y = h / 2.0 + y * self.bao * h * .33 * min(1.0, .18 + m)
                if s.get('manh'): a = np.clip(1.6 - np.abs(self.ys - y[None, :]) * .8, 0, 1) * (1 if q == 0 else .55)
                else:
                    y2 = h / 2.0 + (y - h / 2.0) * -.45
                    lo, hi = np.minimum(y, y2)[None, :], np.maximum(y, y2)[None, :]
                    ria = np.exp(-np.abs(self.ys - y[None, :]) / (h * .022))
                    a = np.clip(np.minimum(self.ys - lo, hi - self.ys) + .5, 0, 1) * .34 + ria * .9
                    a = np.minimum(a, 1)
                a = a * np.clip(self.bao * 3, 0, 1)[None, :]
                mau = np.array(_rgb(self.mau[q % len(self.mau)]), np.float32)
                acc = acc * (1 - a[..., None]) + mau * a[..., None]
                al = al + a * (1 - al)
            self.buf[..., :3] = acc / np.maximum(al, 1e-3)[..., None]
            self.buf[..., 3] = al * 255
        elif loai == 'tim':
            tg = t - (1 - self.xs) * 2.4                       # cột bên phải = hiện tại, bên trái = quá khứ
            ii = np.clip((tg * self.an['fps']).astype(int), 0, self.an['n'] - 1)
            ph = (tg / .6) % 1.0
            mau = (-.18 * np.exp(-((ph - .40) / .025) ** 2) + np.exp(-((ph - .47) / .022) ** 2) - .55 * np.exp(-((ph - .54) / .022) ** 2)
                   + .16 * np.exp(-((ph - .74) / .05) ** 2))
            mk = np.floor(tg / .6)
            vt = np.clip(((mk * .6 + .28) * self.an['fps']).astype(int), 0, self.an['n'] - 1)
            bien = np.clip(.25 + self.an['dai'][:, 1:20][vt].mean(1) / 255.0 * 1.5 * self.nhay, 0, 1) * (tg > 0)
            y = h * .56 - mau * bien * h * .50
            y1 = np.append(y[1:], y[-1])
            lo, hi = np.minimum(y, y1)[None, :], np.maximum(y, y1)[None, :]
            dd = np.maximum(np.maximum(lo - self.ys, self.ys - hi), 0)
            dday = max(1.0, h * .008)
            self.buf[..., 3] = np.maximum(np.clip(dday + .5 - dd, 0, 1), .4 * np.exp(-dd / (h * .02))) * (np.clip(self.xs * 2.5, 0, 1))[None, :] * 255
        elif loai == 'loa':
            m = min(1.0, (float(self.an['dai'][i][1:16].mean()) / 255.0 * .9 + float(self.an['nhip'][i]) * .5) * self.nhay)
            a = self.than.copy()
            for q, c in enumerate(self.cung): a = np.maximum(a, c * min(1.0, max(.10, m * 3.2 - q * .8)))
            self.buf[..., 3] = a
        elif loai == 'dia_phat':
            self._dan_dia(i)
        return self.buf

def song_kich_thuoc(cfg, w, h):
    """(rộng, cao, x giữa %, y giữa %) của nhãn dán trên video w x h."""
    s = KIEU_SONG.get(cfg.get('kieu')) or KIEU_SONG['thanh_trang']
    mac_dinh = s['rong'] if w >= h else min(92, s['rong'] * 1.8)      # video dọc: phóng to hơn cho dễ nhìn
    sw = w * _num_bc(cfg, 'song_size', mac_dinh, 5, 100) / 100.0
    sh = sw * s['ti_le']
    if sh > h * .96: sw, sh = sw * h * .96 / sh, h * .96          # video dọc / sóng tròn: không cao quá khung hình
    return max(16, int(sw) // 2 * 2), max(8, int(sh) // 2 * 2), _num_bc(cfg, 'song_x', 50, 0, 100), _num_bc(cfg, 'song_y', s['y'], 0, 100)

class NguonSong:
    """Gói nhãn dán thành 1 đầu vào 'rawvideo' cho ffmpeg (bơm qua stdin)."""
    def __init__(self, cfg, w, h, an, ds_bai=None):
        self.sw, self.sh, self.x, self.y = song_kich_thuoc(cfg, w, h)
        self.cfg_goc = (cfg, w, h, ds_bai)
        s = KIEU_SONG.get(cfg.get('kieu')) or KIEU_SONG['thanh_trang']
        toi_da = (440 if s['ti_le'] > .7 else 720) if s['loai'] == 've' else 760 if s['loai'] == 'duong' else (720 if s['loai'] == 'tron' else 1200)
        self.ve = VeSong(cfg, min(self.sw, toi_da), an, ds_bai)
        self.fps = an['fps']
        self.loi = ''
        self.t0 = self.t1 = None      # chỉ hiện từ giây t0 đến giây t1 (None = không giới hạn)
    def dau_vao(self):
        return ["-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{self.ve.W}x{self.ve.H}", "-framerate", str(self.fps), "-thread_queue_size", "32", "-i", "pipe:0"]
    def bo_loc(self, idx, vao, ra):
        mo, bat = "", []
        if self.t0 is not None: mo += f",fade=t=in:st={self.t0:.3f}:d=0.5:alpha=1"; bat.append(f"gte(t,{self.t0:.3f})")
        if self.t1 is not None: mo += f",fade=t=out:st={max(0.0, self.t1 - .5):.3f}:d=0.5:alpha=1"; bat.append(f"lt(t,{self.t1:.3f})")
        bat = f":enable='{'*'.join(bat)}'" if bat else ""
        return (f"[{idx}:v]scale={self.sw}:{self.sh}:flags=bicubic,format=yuva420p{mo}[sng{idx}];"
                f"[{vao}][sng{idx}]overlay=x=main_w*{self.x / 100:.4f}-overlay_w/2:y=main_h*{self.y / 100:.4f}-overlay_h/2:eof_action=pass{bat}[{ra}]")
    def bom(self, f, so_khung):
        try:
            for i in range(so_khung): f.write(memoryview(self.ve.khung(i)).cast('B'))
        except (BrokenPipeError, OSError, ValueError):
            pass          # ffmpeg đã đủ hình và đóng ống -> bình thường
        except Exception as e:
            self.loi = str(e)[:200]
            print(f"⚠️ Lỗi vẽ sóng nhạc: {traceback.format_exc()[-400:]}")
        finally:
            try: f.close()
            except Exception: pass

# ---------------------------- HIỆU ỨNG VIDEO ----------------------------
# nhóm 'mau' = bộ lọc ffmpeg, 'hat' = lớp hạt bay vẽ sẵn (lặp kín), 'nhip' = chạy theo nhịp nhạc
HIEU_UNG_VIDEO = {
    'nhip_chop': ('Chớp sáng theo nhịp', 'nhip'), 'nhip_vien': ('Viền neon theo nhịp', 'nhip'), 'nhip_hon': ('Bóng ma phóng to theo nhịp', 'nhip'),
    'tuyet': ('Tuyết rơi', 'hat'), 'mua': ('Mưa rơi', 'hat'), 'bokeh': ('Đốm sáng bokeh', 'hat'), 'domdom': ('Đom đóm', 'hat'), 'laplanh': ('Lấp lánh', 'hat'),
    'timbay': ('Trái tim bay', 'hat'), 'canhhoa': ('Cánh hoa rơi', 'hat'), 'laroi': ('Lá thu rơi', 'hat'), 'confetti': ('Pháo giấy', 'hat'),
    'bongbong': ('Bong bóng', 'hat'), 'bui': ('Bụi bay trong nắng', 'hat'), 'anhsang': ('Ánh sáng rò phim', 'hat'), 'suong': ('Sương khói', 'hat'), 'saobang': ('Sao băng', 'hat'),
    'phimcu': ('Phim cũ', 'mau'), 'hatphim': ('Hạt phim', 'mau'), 'vhs': ('Băng VHS', 'mau'), 'glitch': ('Nhiễu glitch', 'mau'), 'lechmau': ('Lệch màu RGB', 'mau'),
    'momong': ('Mơ màng', 'mau'), 'dienanh': ('Điện ảnh (dải đen)', 'mau'), 'vientoi': ('Viền tối', 'mau'), 'dentrang': ('Đen trắng', 'mau'),
    'am': ('Tông ấm', 'mau'), 'lanh': ('Tông lạnh', 'mau'), 'rucro': ('Rực rỡ', 'mau'), 'cauvong': ('Đổi màu cầu vồng', 'mau'),
    'tho': ('Zoom thở nhẹ', 'mau'), 'rung': ('Rung máy', 'mau'), 'guong': ('Soi gương', 'mau'), 'sacnet': ('Siêu nét', 'mau'),
}
HIEU_UNG_VIDEO.update({
    'ngaunhien': ('Ngẫu nhiên mỗi video', 'ngau'),
    'khungtrang': ('Khung ảnh trắng', 'hat'), 'khungneon': ('Khung neon chạy', 'hat'), 'khungbo': ('Khung bo góc đen', 'hat'), 'khungphim': ('Khung cuộn phim', 'hat'),
    'densan': ('Đèn sàn nhảy', 'hat'), 'lac': ('Lắc lư', 'mau'), 'troi': ('Trôi ngang', 'mau'), 'giat': ('Zoom giật', 'mau'),
    'nghieng3d': ('Nghiêng 3D', 'mau'), 'kinh3d': ('Kính 3D đỏ xanh', 'mau'), 'noi3d': ('Khung nổi trên nền mờ', 'mau'),
    'tianang': ('Tia nắng', 'hat'), 'vetsang': ('Vệt sáng quét qua', 'hat'), 'nauco': ('Nâu hoài cổ', 'mau'), 'phaimau': ('Phai màu', 'mau'),
    'matsong': ('Mất sóng TV', 'mau'), 'songnuoc': ('Sóng nước', 'meo'), 'gonsong': ('Gợn sóng đồng tâm', 'meo'), 'uonluon': ('Uốn lượn', 'meo'), 'matca': ('Mắt cá', 'mau'),
    'dauchan': ('Dấu chân thú cưng', 'hat'), 'matmeo': ('Mèo con bay', 'hat'), 'buom': ('Bướm bay', 'hat'), 'ca': ('Đàn cá bơi', 'hat'),
    'mayquay': ('Màn hình máy quay', 'hat'), 'tvcong': ('TV màn cong', 'mau'), 'manled': ('Màn hình LED', 'mau'), 'pixel': ('Pixel game cũ', 'mau'),
    'kimtuyen': ('Kim tuyến vàng', 'hat'), 'xuoc': ('Xước phim', 'hat'), 'xuoccheo': ('Xước chéo', 'hat'), 'bulom': ('Bụi lốm đốm', 'hat'),
    'hoathinh': ('Hoạt hình', 'mau'), 'butchi': ('Phác thảo bút chì', 'mau'), 'chamin': ('Chấm in báo', 'hat'), 'tocdo': ('Tia tốc độ', 'hat'),
    'guongdoc': ('Soi gương trên dưới', 'mau'), 'vanhoa': ('Gương bốn góc', 'mau'), 'tach3': ('Tách 3 dọc', 'mau'), 'tach3n': ('Tách 3 ngang', 'mau'), 'tach4': ('Tách 4 ô', 'mau'), 'tach9': ('Tách 9 ô', 'mau'),
})
NHOM_HIEU_UNG = {'nhip': 'theo nhịp nhạc', 'hat': '', 'mau': '', 'meo': '', 'ngau': ''}
# Cột phân loại bên trái (1 hiệu ứng có thể nằm ở nhiều nhóm)
PHAN_LOAI_HIEU_UNG = {
    'Khung & ngẫu nhiên': ['ngaunhien', 'khungtrang', 'khungneon', 'khungbo', 'khungphim', 'dienanh'],
    'Tiệc tùng': ['nhip_chop', 'nhip_vien', 'nhip_hon', 'densan', 'confetti', 'cauvong'],
    'Chuyển động': ['tho', 'rung', 'lac', 'troi', 'giat'],
    '3D': ['nghieng3d', 'kinh3d', 'noi3d'],
    'Ánh sáng': ['anhsang', 'tianang', 'vetsang', 'bokeh', 'nhip_vien'],
    'Cổ điển': ['phimcu', 'nauco', 'phaimau', 'hatphim', 'dienanh', 'dentrang'],
    'Nhiễu sóng': ['glitch', 'vhs', 'matsong', 'lechmau'],
    'Làm méo': ['songnuoc', 'gonsong', 'uonluon', 'matca'],
    'Trang trí': ['timbay', 'canhhoa', 'laroi', 'bongbong', 'confetti'],
    'Thú cưng': ['dauchan', 'matmeo', 'buom', 'ca'],
    'Màn hình': ['mayquay', 'tvcong', 'manled', 'pixel', 'vhs'],
    'Lấp lánh': ['laplanh', 'kimtuyen', 'domdom', 'saobang', 'bui'],
    'Tạo xước': ['xuoc', 'xuoccheo', 'bulom', 'phimcu'],
    'Truyện tranh': ['hoathinh', 'butchi', 'chamin', 'tocdo'],
    'Tách': ['tach3', 'tach3n', 'tach4', 'tach9', 'guong', 'guongdoc', 'vanhoa'],
    'Thời tiết': ['tuyet', 'mua', 'suong'],
    'Cơ bản': ['vientoi', 'am', 'lanh', 'rucro', 'momong', 'sacnet', 'dentrang'],
}

HIEU_UNG_VIDEO.update({
    'khungvang': ('Khung vàng kim', 'hat'), 'khungden': ('Khung bóng đèn nháy', 'hat'), 'khungtron': ('Khung tròn', 'hat'), 'khungtim': ('Khung trái tim', 'hat'),
    'khungxe': ('Viền giấy xé', 'hat'), 'khunghoa': ('Khung hoa quanh viền', 'hat'), 'nhip_mau': ('Chớp màu theo nhịp', 'nhip'), 'nhip_day': ('Sáng chân màn hình theo nhịp', 'nhip'),
    'nhip_tam': ('Quầng sáng giữa theo nhịp', 'nhip'), 'laser': ('Tia laser', 'hat'), 'cauguong': ('Quả cầu gương', 'hat'), 'phaohoa': ('Pháo hoa', 'hat'),
    'dennhay': ('Đèn màu nhấp nháy', 'hat'), 'bongbay': ('Bóng bay', 'hat'), 'zoomvao': ('Zoom vào ra', 'mau'), 'nhunnhay': ('Nhún nhảy', 'mau'),
    'xoaynghieng': ('Xoay nghiêng mạnh', 'mau'), 'timdap': ('Zoom nhịp tim đập', 'mau'), 'troicheo': ('Trôi chéo', 'mau'), 'vetmo': ('Vệt mờ chuyển động', 'mau'),
    'rungmanh': ('Rung động đất', 'mau'), 'nghiengdoc': ('Nghiêng trước sau 3D', 'mau'), 'xoay3d': ('Xoay vòng 3D', 'mau'), 'kinh3dtim': ('Kính 3D tím xanh lá', 'mau'),
    'duongham': ('Đường hầm khung lồng', 'mau'), 'bong3d': ('Bóng đôi 3D', 'mau'), 'noi3dnghieng': ('Ba khung nổi', 'mau'), 'loesang': ('Lóe ống kính', 'hat'),
    'cucquang': ('Cực quang', 'hat'), 'toasang': ('Tỏa sáng rực', 'mau'), 'nangvang': ('Nắng vàng', 'hat'), 'dennhap': ('Đèn chập chờn', 'mau'),
    'vongsang': ('Vòng sáng lan tỏa', 'hat'), 'duongsang': ('Đường sáng chạy', 'hat'), 'phim8mm': ('Phim 8mm', 'mau'), 'phimam': ('Phim âm bản', 'mau'),
    'xanhco': ('Xanh cổ', 'mau'), 'bacphim': ('Bạc phim', 'mau'), 'nguocsang': ('Tráng ngược màu', 'mau'), 'chieuphim': ('Máy chiếu nháy', 'mau'),
    'thap90': ('Thập niên 90', 'mau'), 'nhieukhoi': ('Xé khối ngang', 'meo'), 'quetsong': ('Vạch nhiễu quét', 'hat'), 'nhieumau': ('Nhiễu màu', 'mau'),
    'troikhung': ('Trôi khung hình', 'mau'), 'bongluu': ('Bóng lưu sáng', 'mau'), 'songyeu': ('Sóng yếu', 'meo'), 'nhayrgb': ('Nháy tách màu', 'mau'),
    'xoaynuoc': ('Xoáy nước', 'meo'), 'phinhgiua': ('Phình giữa', 'meo'), 'hoinong': ('Hơi nóng', 'meo'), 'ziczac': ('Zíc zắc', 'meo'),
    'thuytinh': ('Kính gợn sọc', 'meo'), 'phapho': ('Cờ bay phấp phới', 'meo'), 'thatgiua': ('Hút vào giữa', 'meo'), 'ngoisao': ('Ngôi sao bay', 'hat'),
    'notnhac': ('Nốt nhạc bay', 'hat'), 'hoadao': ('Hoa năm cánh', 'hat'), 'bongtuyet': ('Bông tuyết pha lê', 'hat'), 'longvu': ('Lông vũ', 'hat'),
    'timto': ('Tim đập lớn', 'hat'), 'chocon': ('Cún con bay', 'hat'), 'thocon': ('Thỏ con bay', 'hat'), 'gautruc': ('Gấu trúc', 'hat'),
    'echxanh': ('Ếch xanh', 'hat'), 'gacon': ('Gà con', 'hat'), 'chim': ('Đàn chim', 'hat'), 'xuong': ('Khúc xương', 'hat'),
    'dienthoai': ('Quay dọc điện thoại', 'hat'), 'ongnhom': ('Ống nhòm', 'hat'), 'matran': ('Mưa mã số', 'hat'), 'camgiamsat': ('Camera giám sát', 'mau'),
    'gamexanh': ('Máy game xanh lá', 'mau'), 'manvo': ('Màn hình nứt', 'hat'), 'nhindem': ('Kính nhìn đêm', 'mau'), 'saomau': ('Sao nhiều màu', 'hat'),
    'kimcuong': ('Kim cương', 'hat'), 'kimtuyenbac': ('Kim tuyến bạc', 'hat'), 'buitien': ('Bụi tiên cầu vồng', 'hat'), 'thienha': ('Bầu trời sao', 'hat'),
    'xuocngang': ('Xước ngang', 'hat'), 'kinhxuoc': ('Kính trầy', 'hat'), 'giaynhau': ('Giấy nhàu', 'hat'), 'vienban': ('Viền ố bẩn', 'hat'),
    'chaysem': ('Cháy sém mép', 'hat'), 'popart': ('Màu pop art', 'mau'), 'maunuoc': ('Màu nước', 'mau'), 'phanbang': ('Phấn trên bảng', 'mau'),
    'neonve': ('Nét vẽ neon', 'mau'), 'netmuc': ('Mực đen trắng', 'mau'), 'gachcheo': ('Gạch chéo truyện', 'hat'), 'chuno': ('Chữ nổ BÙM RẦM', 'hat'),
    'tach2': ('Tách 2 dọc', 'mau'), 'tach2n': ('Tách 2 ngang', 'mau'), 'tach6': ('Tách 6 ô', 'mau'), 'tach16': ('Tách 16 ô', 'mau'),
    'tach4mau': ('4 ô khác màu', 'mau'), 'tach3mau': ('3 dải khác màu', 'mau'), 'giuaro': ('Giữa rõ hai bên mờ', 'mau'), 'tachzoom': ('3 dải zoom khác nhau', 'mau'),
    'baotuyet': ('Bão tuyết', 'hat'), 'mualon': ('Mưa xối xả', 'hat'), 'samset': ('Sấm chớp', 'hat'), 'giotnuoc': ('Giọt nước trên kính', 'hat'),
    'baocat': ('Gió bụi cát', 'hat'), 'cauvongtroi': ('Cầu vồng trên trời', 'hat'), 'suongthap': ('Sương là là mặt đất', 'hat'), 'movien': ('Mờ viền', 'mau'),
    'lammo': ('Làm mờ', 'mau'), 'sangtrong': ('Sáng trong', 'mau'), 'tuongphan': ('Tương phản cao', 'mau'), 'tongtim': ('Tông tím', 'mau'),
    'tongxanh': ('Tông xanh rêu', 'mau'), 'pastel': ('Hồng pastel', 'mau'), 'camxanh': ('Cam và xanh', 'mau'),
})
for _g, _ds in {
    'Khung & ngẫu nhiên': ['khungvang', 'khungden', 'khungtron', 'khungtim', 'khungxe', 'khunghoa'],
    'Tiệc tùng': ['nhip_mau', 'nhip_day', 'nhip_tam', 'laser', 'cauguong', 'phaohoa', 'dennhay', 'bongbay'],
    'Chuyển động': ['zoomvao', 'nhunnhay', 'xoaynghieng', 'timdap', 'troicheo', 'vetmo', 'rungmanh'],
    '3D': ['nghiengdoc', 'xoay3d', 'kinh3dtim', 'duongham', 'bong3d', 'noi3dnghieng'],
    'Ánh sáng': ['loesang', 'cucquang', 'toasang', 'nangvang', 'dennhap', 'vongsang', 'duongsang'],
    'Cổ điển': ['phim8mm', 'phimam', 'xanhco', 'bacphim', 'nguocsang', 'chieuphim', 'thap90'],
    'Nhiễu sóng': ['nhieukhoi', 'quetsong', 'nhieumau', 'troikhung', 'bongluu', 'songyeu', 'nhayrgb'],
    'Làm méo': ['xoaynuoc', 'phinhgiua', 'hoinong', 'ziczac', 'thuytinh', 'phapho', 'thatgiua'],
    'Trang trí': ['ngoisao', 'notnhac', 'hoadao', 'bongtuyet', 'longvu', 'timto'],
    'Thú cưng': ['chocon', 'thocon', 'gautruc', 'echxanh', 'gacon', 'chim', 'xuong'],
    'Màn hình': ['dienthoai', 'ongnhom', 'matran', 'camgiamsat', 'gamexanh', 'manvo', 'nhindem'],
    'Lấp lánh': ['saomau', 'kimcuong', 'kimtuyenbac', 'buitien', 'thienha'],
    'Tạo xước': ['xuocngang', 'kinhxuoc', 'giaynhau', 'vienban', 'chaysem'],
    'Truyện tranh': ['popart', 'maunuoc', 'phanbang', 'neonve', 'netmuc', 'gachcheo', 'chuno'],
    'Tách': ['tach2', 'tach2n', 'tach6', 'tach16', 'tach4mau', 'tach3mau', 'giuaro', 'tachzoom'],
    'Thời tiết': ['baotuyet', 'mualon', 'samset', 'giotnuoc', 'baocat', 'cauvongtroi', 'suongthap'],
    'Cơ bản': ['movien', 'lammo', 'sangtrong', 'tuongphan', 'tongtim', 'tongxanh', 'pastel', 'camxanh'],
}.items():
    PHAN_LOAI_HIEU_UNG[_g] += _ds

def chot_hieu_ung(ds):
    """Đổi mục 'Ngẫu nhiên mỗi video' thành 1 hiệu ứng thật (bốc riêng cho từng video)."""
    ds = [m for m in (ds or []) if m in HIEU_UNG_VIDEO]
    if 'ngaunhien' not in ds: return ds
    ds = [m for m in ds if m != 'ngaunhien']
    return ds + [random.choice([m for m, v in HIEU_UNG_VIDEO.items() if v[1] in ('mau', 'hat', 'meo') and m not in ds])]

def _chu_ky(D, goc):
    """Chu kỳ gần 'goc' giây nhưng chia hết độ dài D -> chỗ video nền lặp lại không bị giật."""
    return D / max(1, round(D / goc)) if D > 0 else goc

def _loc_goc(q, n, fps):
    return "perspective=" + ":".join(f"{t}='{e}'" for t, e in zip(('x0', 'y0', 'x1', 'y1', 'x2', 'y2', 'x3', 'y3'), q)) + ":interpolation=linear:sense=source:eval=frame"

def _loc_moi(ma, vao, ra, w, h, fps, D, k, px):
    """Các bộ lọc bổ sung. Trả về dòng lọc, hoặc None nếu không phải mã ở đây."""
    don = {
        'phimam': "negate", 'lammo': f"gblur=sigma={max(1.5, 9 * k):.1f}", 'sangtrong': "curves=all='0/0.03 0.5/0.60 1/1',eq=saturation=1.08",
        'tuongphan': "eq=contrast=1.35:saturation=1.1", 'tongtim': "colorbalance=rs=.10:bs=.18:rm=.08:gm=-.08:bm=.12",
        'tongxanh': "colorbalance=gs=.06:gm=.07:bm=-.08:rh=.04:bh=-.08,eq=saturation=.82", 'pastel': "curves=all='0/0.16 0.5/0.60 1/1',eq=saturation=.75,colorbalance=rs=.14:rm=.16:rh=.06:gm=-.05:bm=.04",
        'camxanh': "colorbalance=rs=-.14:gs=.02:bs=.16:rh=.16:gh=.03:bh=-.16,eq=contrast=1.06:saturation=1.15",
        'xanhco': "hue=s=0,curves=r='0/0.02 0.5/0.28 1/0.92':g='0/0.10 0.5/0.46 1/0.97':b='0/0.26 0.5/0.68 1/1'", 'bacphim': "eq=saturation=.35:contrast=1.4",
        'nguocsang': "curves=preset=cross_process,eq=saturation=1.15", 'nhieumau': "noise=c0s=20:c1s=70:c2s=70:allf=t+u",
        'thap90': f"curves=r='0/0.06 1/1':g='0/0.03 1/.95':b='0/0.12 1/.88',rgbashift=rh=-{px(4)}:bh={px(4)},eq=saturation=1.25,noise=alls=9:allf=t",
        'phim8mm': "colorchannelmixer=.50:.50:.12:0:.34:.56:.12:0:.24:.40:.22,eq=contrast=1.15:saturation=.9,noise=alls=26:allf=t+u,vignette=angle=PI/4.6",
        'bongluu': "lagfun=decay=0.93", 'vetmo': "tmix=frames=7",
        'popart': "eq=saturation=2.2:contrast=1.2,format=gbrp,lutrgb=r='round(val/85)*85':g='round(val/85)*85':b='round(val/85)*85',format=yuv420p",
        'maunuoc': f"scale={max(64, int(640 * w / max(w, h)) // 2 * 2)}:{max(64, int(640 * h / max(w, h)) // 2 * 2)},median=radius=3,median=radius=3,eq=saturation=1.35:brightness=.05:contrast=1.05,scale={w}:{h}:flags=lanczos,unsharp=7:7:1.3,setsar=1",
        'phanbang': "edgedetect=low=0.04:high=0.10,gblur=sigma=0.9,lutyuv=y='clip(val*3.2+6\\,38\\,225)':u=126:v=126,noise=alls=12:allf=t",
        'neonve': "eq=saturation=2.4,format=gbrp,sobel=scale=1.8,eq=contrast=1.35:saturation=1.8,format=yuv420p",
        'netmuc': "hue=s=0,gblur=sigma=1.1,lutyuv=y='clip((val-105)*7+128\\,16\\,235)'",
    }
    if ma in don: return f"[{vao}]{don[ma]}[{ra}]"
    T = lambda g: f"{_chu_ky(D, g):.4f}"
    N = lambda g: max(2, _chu_ky(D, g) * fps)
    P = lambda g, m=1: f"2*PI*{m}*on/{N(g):.3f}"
    def phang(z, dx='0', dy='0'):
        return _loc_goc([f"W*({z})+{dx}", f"H*({z})+{dy}", f"W*(1-({z}))+{dx}", f"H*({z})+{dy}", f"W*({z})+{dx}", f"H*(1-({z}))+{dy}", f"W*(1-({z}))+{dx}", f"H*(1-({z}))+{dy}"], 0, fps)
    v = None
    if ma == 'zoomvao': v = phang(f"0.081-0.08*cos({P(5.0)})")
    elif ma == 'nhunnhay': v = phang("0.05", dy=f"H*0.045*(2*abs(sin({P(2.0)}))-1)")
    elif ma == 'troicheo': v = phang("0.06", f"W*0.055*sin({P(9.0)})", f"H*0.055*sin({P(9.0)})")
    elif ma == 'timdap':
        n = N(1.2); m = f"mod(on,{n:.3f})/{n:.3f}"
        v = phang(f"0.001+0.045*exp(-pow(({m}-0.15)/0.06,2))+0.065*exp(-pow(({m}-0.36)/0.07,2))")
    elif ma == 'rungmanh':
        v = phang("0.045", f"W*0.020*(sin({P(2.0, 9)})+sin({P(2.0, 14)}))", f"H*0.021*(sin({P(2.0, 11)})+cos({P(2.0, 17)})-.5)")
    elif ma == 'xoaynghieng': v = f"rotate=a='0.11*sin(2*PI*t/{T(5.0)})':ow=iw:oh=ih:bilinear=1,crop=iw*0.70:ih*0.70,scale={w}:{h},setsar=1"
    elif ma in ('nghiengdoc', 'xoay3d'):
        g = 5.0
        c1 = f"W*0.10*(1+sin({P(g)}))"; c2 = f"W*0.10*(1-sin({P(g)}))"
        if ma == 'nghiengdoc': q = [c1, "H*0.03", f"W-{c1}", "H*0.03", c2, "H*0.97", f"W-{c2}", "H*0.97"]
        else:
            gk = lambda a: f"0.075*(1+cos({P(g)}-{a}))"
            q = [f"W*{gk(0)}", f"H*{gk(0)}", f"W-W*{gk(1.571)}", f"H*{gk(1.571)}", f"W*{gk(4.712)}", f"H-H*{gk(4.712)}", f"W-W*{gk(3.1416)}", f"H-H*{gk(3.1416)}"]
        v = _loc_goc(q, 0, fps)
    elif ma == 'kinh3dtim': v = f"rgbashift=gh={px(22)}:rh=-{px(8)}:bh=-{px(8)}:edge=smear,eq=saturation=1.1"
    elif ma == 'bong3d': return f"[{vao}]split[{ra}a][{ra}b];[{ra}b]scale={int(w * 1.12) // 2 * 2}:{int(h * 1.12) // 2 * 2},crop={w}:{h}:x='(iw-ow)/2*(1+sin(2*PI*t/{T(3.0)}))':y=(ih-oh)/2,hue=h=40:s=1.4[{ra}c];[{ra}a][{ra}c]blend=all_mode=average,format=yuv420p[{ra}]"
    elif ma == 'duongham':
        o, lb, ds = [], f"{ra}n", [.80, .62, .46, .32]
        o.append(f"[{vao}]split=5[{lb}]" + "".join(f"[{ra}s{q}]" for q in range(4)))
        for q, z in enumerate(ds):
            fw, fh, b = int(w * z) // 2 * 2, int(h * z) // 2 * 2, px(3) * 2
            o.append(f"[{ra}s{q}]scale={fw}:{fh},drawbox=c=white@0.85:t={max(1, b // 2)}[{ra}t{q}];[{lb}][{ra}t{q}]overlay=x='(W-w)/2+W*{.012 * (q + 1):.3f}*sin(2*PI*t/{T(5.0)}-{q * .5})':y='(H-h)/2+H*{.012 * (q + 1):.3f}*cos(2*PI*t/{T(5.0)}-{q * .5})'[{ra}o{q}]")
            lb = f"{ra}o{q}"
        return ";".join(o) + f";[{lb}]setsar=1[{ra}]"
    elif ma == 'noi3dnghieng':
        fw, fh, b = int(w * .56) // 2 * 2, int(h * .56) // 2 * 2, px(4) * 2
        nho = f"scale={int(fw * .74) // 2 * 2}:{int(fh * .74) // 2 * 2},eq=brightness=-0.10,drawbox=c=white@0.7:t={max(1, b // 2)}"
        return (f"[{vao}]split=4[{ra}a][{ra}b][{ra}c][{ra}d];[{ra}a]scale={w // 8 * 2}:{h // 8 * 2},gblur=sigma={max(2, 14 * k):.1f},eq=brightness=-0.2,scale={w}:{h}[{ra}n];[{ra}b]{nho}[{ra}l];[{ra}c]{nho}[{ra}r];"
                f"[{ra}d]scale={fw}:{fh},drawbox=c=white:t={max(1, b // 2)}[{ra}g];[{ra}n][{ra}l]overlay=x=W*0.03:y='(H-h)/2+H*0.025*sin(2*PI*t/{T(4.0)})'[{ra}1];[{ra}1][{ra}r]overlay=x=W*0.97-w:y='(H-h)/2-H*0.025*sin(2*PI*t/{T(4.0)})'[{ra}2];"
                f"[{ra}2][{ra}g]overlay=x=(W-w)/2:y='(H-h)/2+H*0.015*cos(2*PI*t/{T(4.0)})',setsar=1[{ra}]")
    elif ma == 'toasang': return f"[{vao}]format=gbrp,split[{ra}a][{ra}b];[{ra}b]curves=all='0/0 0.45/0.05 1/1',gblur=sigma={max(2, 34 * k):.1f}[{ra}c];[{ra}a][{ra}c]blend=all_mode=screen,eq=saturation=1.2,format=yuv420p[{ra}]"
    elif ma == 'dennhap':
        c = T(3.0); v = f"eq=eval=frame:brightness='-0.05-0.16*(lt(mod(t,{c}),0.08)+between(mod(t,{c}),0.18,0.24)+between(mod(t,{c}),1.3,1.36)+between(mod(t,{c}),1.42,1.60))':contrast=1.05"
    elif ma == 'chieuphim': v = f"colorchannelmixer=.45:.52:.12:0:.38:.54:.12:0:.28:.44:.16,eq=eval=frame:brightness='0.05*sin(2*PI*t*9/{T(1.0)})*(0.6+0.4*sin(2*PI*t/{T(1.0)}))',crop=iw*0.985:ih*0.985:x='(iw-ow)/2':y='(ih-oh)/2*(1+sin(2*PI*t*6/{T(1.0)}))',scale={w}:{h},setsar=1,vignette=angle=PI/5"
    elif ma == 'troikhung':
        c = T(4.0); v = f"split[{ra}a][{ra}b];[{ra}a][{ra}b]vstack,crop={w}:{h}:0:'mod(ih/2*pow(max(0,(mod(t,{c})/{c}-0.72)/0.28),2),ih/2)',noise=alls=12:allf=t,setsar=1"
    elif ma == 'nhayrgb':
        m = f"mod(t\\,{T(1.0)})"
        v = f"rgbashift=rh=-{px(30)}:bh={px(30)}:edge=smear:enable='lt({m}\\,0.10)',rgbashift=rv=-{px(22)}:gv={px(22)}:edge=smear:enable='between({m}\\,0.5\\,0.6)',rgbashift=rh=-{px(5)}:bh={px(5)}"
    elif ma == 'camgiamsat': v = f"hue=s=0,colorbalance=gm=.07:bm=.02,eq=contrast=1.12:brightness=-.03,noise=alls=14:allf=t,drawgrid=x=-2:y=0:w=iw+8:h={max(3, px(5))}:t=1:c=black@0.25,drawbox=x=iw*0.03:y=ih*0.05:w={px(26)}:h={px(26)}:c=red:t=fill:enable='lt(mod(t\\,1)\\,0.5)',vignette=angle=PI/5"
    elif ma == 'nhindem': v = "hue=s=0,eq=contrast=1.25:brightness=.06,noise=alls=24:allf=t+u,colorchannelmixer=.12:.05:0:0:.35:.65:.15:0:.10:.06:0,vignette=angle=PI/3.8"
    elif ma == 'gamexanh':
        o = max(3, int(round(min(w, h) / 110.0)))
        v = f"scale={max(8, w // o)}:{max(8, h // o)}:flags=area,hue=s=0,eq=contrast=1.25,format=gbrp,lutrgb=r='floor(val/64)*46+14':g='floor(val/64)*50+38':b='floor(val/64)*8+16',scale={w}:{h}:flags=neighbor,setsar=1,format=yuv420p"
    elif ma == 'movien': return f"[{vao}]split[{ra}a][{ra}b];[{ra}b]scale={w // 8 * 2}:{h // 8 * 2},gblur=sigma={max(2, 9 * k):.1f},scale={w}:{h}[{ra}c];[{ra}a]crop=iw*0.72:ih*0.72,format=yuva420p[{ra}d];[{ra}c][{ra}d]overlay=(W-w)/2:(H-h)/2,drawbox=x=iw*0.14:y=ih*0.14:w=iw*0.72:h=ih*0.72:c=white@0.55:t={px(3)},setsar=1[{ra}]"
    elif ma == 'giuaro':
        a = int(w * .42) // 2 * 2
        return f"[{vao}]split[{ra}a][{ra}b];[{ra}a]scale={w // 8 * 2}:{h // 8 * 2},gblur=sigma={max(2, 11 * k):.1f},eq=brightness=-.12,scale={w}:{h}[{ra}c];[{ra}b]crop={a}:{h},drawbox=x=-8:y=-8:w=iw+16:h=ih+16:c=white:t={8 + px(4)}[{ra}d];[{ra}c][{ra}d]overlay=(W-w)/2:0,setsar=1[{ra}]"
    elif ma in ('tach2', 'tach2n', 'tach6', 'tach16', 'tach4mau', 'tach3mau', 'tachzoom'):
        cot, hang = {'tach2': (2, 1), 'tach2n': (1, 2), 'tach6': (3, 2), 'tach16': (4, 4), 'tach4mau': (2, 2), 'tach3mau': (3, 1), 'tachzoom': (3, 1)}[ma]
        n, ow, oh = cot * hang, w // (2 * cot) * 2, h // (2 * hang) * 2
        rieng = {'tach4mau': ["hue=h=0:s=1.6", "hue=h=90:s=1.6", "hue=h=180:s=1.6", "hue=h=270:s=1.6"], 'tach3mau': ["hue=s=0", "eq=saturation=1.3", "colorchannelmixer=.393:.769:.189:0:.349:.686:.168:0:.272:.534:.131"]}.get(ma, ["null"] * n)
        o = [f"[{vao}]split={n}" + "".join(f"[{ra}i{q}]" for q in range(n))]
        for q in range(n):
            if ma == 'tach3mau': cat = f"crop={ow}:{h}:{q * ow}:0"
            elif ma == 'tachzoom':
                z = (1.0, 1.5, 2.1)[q]; cat = f"scale={int(w * z) // 2 * 2}:{int(h * z) // 2 * 2},crop={ow}:{h}"
            else: cat = f"scale={w}:{h},scale='max({ow},{oh}*{w}/{h})':'max({oh},{ow}*{h}/{w})',scale=trunc(iw/2)*2+2:trunc(ih/2)*2+2,crop={ow}:{oh}"
            o.append(f"[{ra}i{q}]{cat},{rieng[q]},drawbox=c=white:t={max(1, px(4) // 2)}[{ra}j{q}]")
        xep = "|".join("+".join(["w0"] * x or ["0"]) + "_" + "+".join(["h0"] * y or ["0"]) for y in range(hang) for x in range(cot))
        return ";".join(o) + ";" + "".join(f"[{ra}j{q}]" for q in range(n)) + f"xstack=inputs={n}:layout={xep},scale={w}:{h},setsar=1[{ra}]"
    if v is None: return None
    return f"[{vao}]{v}[{ra}]"

MATCA = 0.79      # phần giữa sau khi bẻ cong mắt cá (cắt bỏ viền đen)

def _loc_mau(ma, vao, ra, w, h, fps, D):
    k = w / 1920.0
    px = lambda v: max(1, int(round(v * max(k, .3))))
    moi = _loc_moi(ma, vao, ra, w, h, fps, D, k, px)
    if moi: return moi
    v = None
    if ma == 'phimcu':
        c = _chu_ky(D, 1.0)
        v = (f"colorchannelmixer=.42:.60:.15:0:.36:.55:.13:0:.27:.42:.11,eq=contrast=1.08:brightness='-0.02+0.022*sin(2*PI*t*7/{c:.4f})*sin(2*PI*t*3/{c:.4f})':eval=frame,"
             f"noise=alls=16:allf=t+u,vignette=angle=PI/6")
    elif ma == 'hatphim': v = "noise=alls=18:allf=t+u"
    elif ma == 'vhs': v = f"rgbashift=rh=-{px(6)}:bh={px(6)},eq=saturation=1.35:contrast=1.06,noise=alls=12:allf=t,drawgrid=x=-2:y=0:w=iw+8:h={max(3, px(5))}:t={max(1, px(1.6))}:c=black@0.22"
    elif ma == 'glitch':
        c = _chu_ky(D, 2.0)
        m = f"mod(t\\,{c:.4f})"
        v = (f"rgbashift=rh=-{px(26)}:bh={px(22)}:gv={px(8)}:edge=wrap:enable='lt({m}\\,0.12)+between({m}\\,0.2\\,0.28)',"
             f"rgbashift=rh={px(40)}:gh=-{px(30)}:edge=wrap:enable='between({m}\\,0.12\\,0.16)',noise=alls=40:allf=t:enable='lt({m}\\,0.28)'")
    elif ma == 'lechmau': v = f"rgbashift=rh=-{px(9)}:bh={px(9)}"
    elif ma == 'momong':
        return f"[{vao}]format=gbrp,split[{ra}a][{ra}b];[{ra}b]gblur=sigma={max(2, 26 * k):.1f}[{ra}c];[{ra}a][{ra}c]blend=all_mode=screen:all_opacity=0.5,eq=brightness=-0.05:saturation=1.1,format=yuv420p[{ra}]"
    elif ma == 'dienanh': v = f"colorbalance=rs=-.06:bs=.10:rh=.09:bh=-.08,eq=contrast=1.08:saturation=1.08,drawbox=x=0:y=0:w=iw:h=ih*0.095:c=black:t=fill,drawbox=x=0:y=ih*0.905:w=iw:h=ih*0.1:c=black:t=fill"
    elif ma == 'vientoi': v = "vignette=angle=PI/4.8"
    elif ma == 'dentrang': v = "hue=s=0,eq=contrast=1.15"
    elif ma == 'am': v = "colorbalance=rs=.08:rm=.08:bm=-.08:bh=-.06,eq=saturation=1.1"
    elif ma == 'lanh': v = "colorbalance=rm=-.07:rs=-.05:bs=.10:bm=.08,eq=saturation=.95"
    elif ma == 'rucro': v = "eq=saturation=1.5:contrast=1.08,unsharp=5:5:.5"
    elif ma == 'cauvong': v = f"hue=H='2*PI*t/{_chu_ky(D, 10.0):.4f}'"
    elif ma in ('tho', 'rung'):
        if ma == 'tho':
            n = max(2, _chu_ky(D, 6.0) * fps)
            z, dx, dy = f"(0.030-0.028*cos(2*PI*on/{n:.3f}))", "0", "0"
        else:
            n = max(2, _chu_ky(D, 4.0) * fps)
            z = "0.02"
            dx, dy = f"W*0.008*(sin(2*PI*on*7/{n:.3f})+.6*sin(2*PI*on*17/{n:.3f}))", f"H*0.009*(sin(2*PI*on*9/{n:.3f})+.6*cos(2*PI*on*19/{n:.3f}))"
        L, R, T_, B = f"W*{z}+{dx}", f"W*(1-{z})+{dx}", f"H*{z}+{dy}", f"H*(1-{z})+{dy}"
        v = f"perspective=x0='{L}':y0='{T_}':x1='{R}':y1='{T_}':x2='{L}':y2='{B}':x3='{R}':y3='{B}':interpolation=linear:sense=source:eval=frame"
    elif ma == 'guong': return f"[{vao}]crop=iw/2:ih:0:0,split[{ra}a][{ra}b];[{ra}b]hflip[{ra}c];[{ra}a][{ra}c]hstack,scale={w}:{h},setsar=1[{ra}]"
    elif ma == 'lac': v = f"rotate=a='0.028*sin(2*PI*t/{_chu_ky(D, 4.0):.4f})':ow=iw:oh=ih:bilinear=1,crop=iw*0.90:ih*0.90,scale={w}:{h},setsar=1"
    elif ma in ('troi', 'giat', 'nghieng3d'):
        n = max(2, _chu_ky(D, {'troi': 8.0, 'giat': 1.0, 'nghieng3d': 5.0}[ma]) * fps)
        if ma == 'nghieng3d':
            a, b = f"H*0.085*(1+sin(2*PI*on/{n:.3f}))", f"H*0.085*(1-sin(2*PI*on/{n:.3f}))"
            q = ["W*0.03", a, "W*0.97", b, "W*0.03", f"H-{a}", "W*0.97", f"H-{b}"]
        else:
            z, dx = (("0.045", f"W*0.042*sin(2*PI*on/{n:.3f})") if ma == 'troi' else (f"(0.002+0.075*exp(-5*mod(on,{n:.3f})/{n:.3f}))", "0"))
            q = [f"W*{z}+{dx}", f"H*{z}", f"W*(1-{z})+{dx}", f"H*{z}", f"W*{z}+{dx}", f"H*(1-{z})", f"W*(1-{z})+{dx}", f"H*(1-{z})"]
        v = "perspective=" + ":".join(f"{t}='{e}'" for t, e in zip(('x0', 'y0', 'x1', 'y1', 'x2', 'y2', 'x3', 'y3'), q)) + ":interpolation=linear:sense=source:eval=frame"
    elif ma == 'kinh3d': v = f"colorchannelmixer=.3:.59:.11:0:0:1:0:0:0:0:1,rgbashift=rh=-{px(16)}:gh={px(8)}:bh={px(8)}:edge=smear"
    elif ma == 'noi3d':
        c, fw, fh, b = _chu_ky(D, 5.0), int(w * .78) // 2 * 2, int(h * .78) // 2 * 2, px(5) * 2
        return (f"[{vao}]split[{ra}a][{ra}b];[{ra}a]scale={w // 8 * 2}:{h // 8 * 2},gblur=sigma={max(2, 12 * k):.1f},eq=brightness=-0.14,scale={w}:{h},drawbox=x={(w - fw) // 2 + b}:y={(h - fh) // 2 + b * 2}:w={fw + b}:h={fh + b}:c=black@0.35:t=fill[{ra}c];"
                f"[{ra}b]scale={fw}:{fh},pad={fw + b}:{fh + b}:{b // 2}:{b // 2}:white[{ra}d];[{ra}c][{ra}d]overlay=x='(W-w)/2+W*0.008*sin(2*PI*t/{c:.4f})':y='(H-h)/2+H*0.012*cos(2*PI*t/{c:.4f})',setsar=1[{ra}]")
    elif ma == 'nauco': v = "colorchannelmixer=.393:.769:.189:0:.349:.686:.168:0:.272:.534:.131,eq=contrast=1.04:brightness=-0.05,vignette=angle=PI/6"
    elif ma == 'phaimau': v = "curves=r='0/0.12 0.5/0.55 1/0.95':g='0/0.08 0.5/0.50 1/0.92':b='0/0.16 0.5/0.47 1/0.80',eq=saturation=.72"
    elif ma == 'matsong':
        m = f"mod(t\\,{_chu_ky(D, 3.0):.4f})"
        v = f"hue=s=0:enable='lt({m}\\,0.45)',noise=alls=100:allf=t+u:enable='lt({m}\\,0.45)',noise=alls=14:allf=t+u,drawgrid=x=-2:y=0:w=iw+8:h={max(3, px(5))}:t=1:c=black@0.25"
    elif ma == 'matca': v = f"lenscorrection=k1=0.34:k2=0.10:i=bilinear,crop=iw*{MATCA:.3f}:ih*{MATCA:.3f},scale={w}:{h},setsar=1"
    elif ma == 'tvcong': v = f"drawgrid=x=-2:y=0:w=iw+8:h={max(3, px(6))}:t={max(1, px(2))}:c=black@0.28,eq=saturation=1.25:contrast=1.08,lenscorrection=k1=0.12:k2=0.04:i=bilinear:fc=black,vignette=angle=PI/5"
    elif ma in ('manled', 'pixel'):
        o = max(4, int(round(min(w, h) / (90.0 if ma == 'manled' else 72.0))))
        v = f"scale={max(8, w // o)}:{max(8, h // o)}:flags=area,scale={max(8, w // o) * o}:{max(8, h // o) * o}:flags=neighbor," + (f"drawgrid=w={o}:h={o}:t={max(1, o // 4)}:c=black@0.75,eq=brightness=0.06:saturation=1.4," if ma == 'manled' else "eq=saturation=1.25,") + f"scale={w}:{h},setsar=1"
    elif ma == 'hoathinh':        # mảng màu phẳng + nét viền đen
        return (f"[{vao}]gblur=sigma=1.4,eq=saturation=1.45:contrast=1.08,format=gbrp,split[{ra}a][{ra}b];[{ra}a]lutrgb=r='round(val/34)*34':g='round(val/34)*34':b='round(val/34)*34'[{ra}c];"
                f"[{ra}b]edgedetect=low=0.06:high=0.14,negate,gblur=sigma={max(.8, 1.6 * k):.2f},eq=contrast=1.6:brightness=-0.15,format=gbrp[{ra}d];[{ra}c][{ra}d]blend=all_mode=multiply,format=yuv420p[{ra}]")
    elif ma == 'butchi': v = "gblur=sigma=0.8,edgedetect=low=0.04:high=0.10,negate,hue=s=0,gblur=sigma=0.6,eq=contrast=1.1"
    elif ma == 'guongdoc': return f"[{vao}]crop=iw:ih/2:0:0,split[{ra}a][{ra}b];[{ra}b]vflip[{ra}c];[{ra}a][{ra}c]vstack,scale={w}:{h},setsar=1[{ra}]"
    elif ma == 'vanhoa':
        return (f"[{vao}]scale={w // 4 * 2}:{h // 4 * 2},split=4[{ra}a][{ra}b][{ra}c][{ra}d];[{ra}b]hflip[{ra}e];[{ra}c]vflip[{ra}f];[{ra}d]hflip,vflip[{ra}g];"
                f"[{ra}a][{ra}e][{ra}f][{ra}g]xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0,scale={w}:{h},setsar=1[{ra}]")
    elif ma in ('tach3', 'tach3n', 'tach4', 'tach9'):
        vach = px(4)
        if ma == 'tach3': n, cat, xep = 3, f"crop={w // 6 * 2}:{h}", "0_0|w0_0|w0+w0_0"
        elif ma == 'tach3n': n, cat, xep = 3, f"crop={w}:{h // 6 * 2}", "0_0|0_h0|0_h0+h0"
        else:
            m = 2 if ma == 'tach4' else 3
            n, cat = m * m, f"scale={w // (2 * m) * 2}:{h // (2 * m) * 2}"
            xep = "|".join("+".join(["w0"] * x or ["0"]) + "_" + "+".join(["h0"] * y or ["0"]) for y in range(m) for x in range(m))
        return (f"[{vao}]{cat},drawbox=c=white:t={max(1, vach // 2)},split={n}" + "".join(f"[{ra}{q}]" for q in range(n)) + ";" + "".join(f"[{ra}{q}]" for q in range(n)) +
                f"xstack=inputs={n}:layout={xep},scale={w}:{h},setsar=1[{ra}]")
    elif ma == 'sacnet': v = "unsharp=5:5:1.1:5:5:0"
    return f"[{vao}]{v or 'null'}[{ra}]"

def _hinh_hat(ve, co, mau, Q=4):
    """Vẽ 1 hình nhỏ bằng PIL rồi trả về mảng RGBA nhân sẵn alpha (float)."""
    import numpy as np
    from PIL import Image, ImageDraw
    n = max(4, int(co))
    im = Image.new('RGBA', (n * Q, n * Q), tuple(mau) + (0,))
    ve(ImageDraw.Draw(im), n * Q, tuple(mau) + (255,))
    a = np.asarray(im.resize((n, n), Image.LANCZOS), np.float32) / 255.0
    a = a.copy(); a[..., :3] *= a[..., 3:]
    return np.pad(a, ((1, 1), (1, 1), (0, 0)))

def _dan_hat(acc, sp, x, y, m=1.0):
    """Dán hình vào khung (tâm x, y lẻ pixel -> chuyển động mượt)."""
    import numpy as np
    if m <= .004: return
    H, W = acc.shape[:2]
    h, w = sp.shape[:2]
    fx, fy = x - w / 2.0, y - h / 2.0
    ix, iy = int(math.floor(fx)), int(math.floor(fy))
    x0, y0, x1, y1 = max(0, ix), max(0, iy), min(W, ix + w), min(H, iy + h)
    if x1 <= x0 or y1 <= y0: return
    u, v = fx - ix, fy - iy
    q = sp.copy()
    if u > .02: q[:, 1:] = q[:, 1:] * (1 - u) + sp[:, :-1] * u
    if v > .02:
        q2 = q.copy(); q2[1:] = q[1:] * (1 - v) + q[:-1] * v; q = q2
    q = q[y0 - iy:y1 - iy, x0 - ix:x1 - ix] * m
    o = acc[y0:y1, x0:x1]
    o *= (1 - q[..., 3:]); o += q

def _hat_moi(ma, w, h, dt, K, rs, giay, ds, roi, mem, tron, xoay_hinh):
    """Các loại hạt bay bổ sung. Trả về True nếu đã xử lý."""
    import numpy as np
    from PIL import Image, ImageDraw
    trang = (255, 255, 255)
    def nhay(sp, so, kk=(1.2, 2.6), mu=3, toi=0.0):            # đứng yên một chỗ, sáng tối luân phiên
        for _ in range(so):
            s = sp[rs.randint(len(sp))]
            x, y, ph, q = rs.rand() * w, rs.rand() * h, rs.rand(), tron(giay / rs.uniform(*kk))
            ds.append(lambda p, s=s, x=x, y=y, ph=ph, q=q: (s, x, y, toi + (1 - toi) * max(0.0, math.sin(6.2832 * (p * q + ph))) ** mu))
    def sao4(co, mau):
        c = int(co) | 1
        yy, xx = np.abs(np.mgrid[0:c, 0:c] - c // 2) / (c / 2.0)
        a = np.clip(np.exp(-xx * 26) * (1 - yy) ** 2 + np.exp(-yy * 26) * (1 - xx) ** 2 + np.exp(-(xx ** 2 + yy ** 2) * 60), 0, 1)
        loi = np.exp(-(xx ** 2 + yy ** 2) * 90)
        return np.dstack([a * (v / 255.0 * (1 - loi) + loi) for v in mau] + [a]).astype(np.float32)
    nhieu = [(255, 120, 170), (120, 200, 255), (255, 220, 90), (150, 255, 170), (200, 150, 255)]
    def mat(loai):
        toi = (48, 38, 44, 255)
        def ve(d, c, f):
            E = lambda x, y, rx, ry, m: d.ellipse([c * (x - rx), c * (y - ry), c * (x + rx), c * (y + ry)], fill=m)
            for k in (-1, 1):
                if loai == 'cho': pass
                elif loai == 'tho': E(.5 + k * .17, .22, .095, .22, f); E(.5 + k * .17, .24, .05, .16, (255, 170, 190, 255))
                elif loai == 'gau': E(.5 + k * .33, .24, .15, .15, toi)
                elif loai == 'ech': E(.5 + k * .24, .26, .16, .16, f); E(.5 + k * .24, .25, .115, .115, (255, 255, 255, 255)); E(.5 + k * .24, .26, .06, .07, toi)
            if loai == 'ga': d.polygon([(c * .44, c * .14), (c * .5, c * .02), (c * .56, c * .14)], fill=(239, 68, 68, 255))
            E(.5, .60 if loai != 'ga' else .54, .42 if loai != 'tho' else .36, .34 if loai != 'ga' else .42, f)
            if loai == 'cho':
                for k in (-1, 1): E(.5 + k * .37, .52, .105, .25, tuple(int(v * .6) for v in f[:3]) + (255,))
                E(.5, .72, .19, .15, (255, 255, 255, 255))
            if loai == 'gau':
                for k in (-1, 1): E(.5 + k * .18, .56, .11, .12, toi); E(.5 + k * .17, .55, .04, .045, (255, 255, 255, 255))
            elif loai != 'ech':
                for k in (-1, 1): E(.5 + k * .16, .54, .048, .06, toi); E(.5 + k * .16 + .015, .52, .017, .02, (255, 255, 255, 255))
            if loai == 'ga': d.polygon([(c * .42, c * .63), (c * .58, c * .63), (c * .5, c * .75)], fill=(249, 115, 22, 255))
            elif loai == 'ech': d.arc([c * .28, c * .48, c * .72, c * .80], 15, 165, fill=toi, width=max(1, int(c * .025)))
            else:
                E(.5, .67, .052 if loai != 'tho' else .03, .036, toi if loai != 'tho' else (244, 114, 140, 255))
                d.arc([c * .40, c * .66, c * .5, c * .77], 10, 170, fill=toi, width=max(1, int(c * .02))); d.arc([c * .5, c * .66, c * .60, c * .77], 10, 170, fill=toi, width=max(1, int(c * .02)))
                if loai == 'cho': d.ellipse([c * .46, c * .745, c * .54, c * .86], fill=(251, 113, 133, 255))
            if loai in ('ech', 'ga', 'tho'):
                for k in (-1, 1): E(.5 + k * .27, .68, .05, .03, (255, 140, 150, 170))
        return ve
    thu = {'chocon': ('cho', [(222, 160, 98), (240, 205, 160), (170, 120, 85)]), 'thocon': ('tho', [(250, 250, 250), (235, 215, 200), (215, 215, 225)]),
           'gautruc': ('gau', [(250, 250, 250)]), 'echxanh': ('ech', [(110, 200, 90), (70, 180, 120)]), 'gacon': ('ga', [(255, 222, 80), (255, 205, 60)])}
    if ma in thu:
        l, mau = thu[ma]
        for _ in range(int(14 * dt) + 2):
            z = rs.rand()
            roi(_hinh_hat(mat(l), (42 + 44 * z) * K, mau[rs.randint(len(mau))]), tron(giay * (.10 + .10 * z)), 26 * K, tron(giay / 3), .97, di_len=ma != 'gacon')
    elif ma == 'xuong':
        def ve(d, c, f):
            d.rectangle([c * .25, c * .42, c * .75, c * .58], fill=f)
            for x in (.22, .78):
                for y in (.38, .62): d.ellipse([c * x - c * .13, c * y - c * .13, c * x + c * .13, c * y + c * .13], fill=f)
        bo = [xoay_hinh(ve, co * K, (250, 244, 228), dep=False) for co in (30, 46)]
        for _ in range(int(22 * dt) + 2): roi(bo[rs.randint(2)], tron(giay * rs.uniform(.12, .28)), 24 * K, tron(giay / 3), .95)
    elif ma == 'chim':
        hinh = []
        for g in range(24):
            im = Image.new('RGBA', (240, 160), (30, 30, 45, 0)); d = ImageDraw.Draw(im); q = math.sin(g / 24.0 * 6.2832) * 46
            for k in (-1, 1): d.line([(120, 88), (120 + k * 46, 74 - q * .7), (120 + k * 104, 88 - q * 1.2)], fill=(30, 30, 45, 235), width=15, joint='curve')
            d.ellipse([104, 78, 136, 102], fill=(30, 30, 45, 235)); hinh.append(im)
        for _ in range(int(16 * dt) + 2):
            co = int(rs.uniform(22, 54) * K)
            sp = []
            for im in hinh:
                a = np.asarray(im.resize((co, max(4, co * 2 // 3)), Image.LANCZOS), np.float32) / 255.0; a = a.copy(); a[..., :3] *= a[..., 3:]; sp.append(a)
            x0, y0, ph, vo = rs.rand(), rs.uniform(.05, .6) * h, rs.rand(), tron(giay * 1.8)
            ds.append(lambda p, sp=sp, x0=x0, y0=y0, ph=ph, vo=vo, co=co: (sp[int(((p * vo + ph) % 1.0) * 24) % 24], ((x0 + p * tron(giay / 7)) % 1.0) * (w + 2 * co) - co, y0 + 16 * K * math.sin(6.2832 * (p * 2 + ph)), .95))
    elif ma in ('ngoisao', 'hoadao', 'bongtuyet', 'longvu', 'notnhac', 'khunghoa', 'kimcuong'):
        def ve(d, c, f):
            dg = lambda r, g: (c * .5 + c * r * math.sin(g), c * .5 - c * r * math.cos(g))
            if ma == 'ngoisao': d.polygon([dg(.46 if q % 2 == 0 else .20, q * math.pi / 5) for q in range(10)], fill=f)
            elif ma in ('hoadao', 'khunghoa'):
                for q in range(5): x, y = dg(.25, q * 1.2566); d.ellipse([x - c * .19, y - c * .19, x + c * .19, y + c * .19], fill=f)
                d.ellipse([c * .40, c * .40, c * .60, c * .60], fill=(255, 214, 90, 255))
            elif ma == 'bongtuyet':
                lw = max(1, int(c * .045))
                for q in range(6):
                    g = q * math.pi / 3; d.line([dg(0, 0), dg(.46, g)], fill=f, width=lw)
                    for r_ in (.20, .33):
                        x, y = dg(r_, g)
                        for k in (-1, 1): d.line([(x, y), (x + c * .13 * math.sin(g + k * .9), y - c * .13 * math.cos(g + k * .9))], fill=f, width=lw)
            elif ma == 'longvu':
                d.polygon([(c * (.5 + k * .20 * math.sin(math.pi * q / 20.0) ** .75 * (1.0 if q % 5 else .72)), c * (.04 + .80 * q / 20.0)) for k, ds_ in ((1, range(21)), (-1, range(20, -1, -1))) for q in ds_], fill=f)
                d.line([(c * .5, c * .06), (c * .5, c * .99)], fill=(190, 190, 205, 255), width=max(1, int(c * .03)))
                for q in range(5): y = c * (.25 + q * .12); d.line([(c * .5, y + c * .06), (c * .68, y - c * .03)], fill=(205, 205, 218, 255), width=max(1, int(c * .015)))
            elif ma == 'notnhac': _ve_icon(d, 'not', c / 2, c / 2, c * .95, f)
            else:
                d.polygon([(c * .22, c * .18), (c * .78, c * .18), (c * .97, c * .40), (c * .5, c * .95), (c * .03, c * .40)], fill=f)
                sg = (255, 255, 255, 210)
                d.polygon([(c * .34, c * .40), (c * .5, c * .18), (c * .66, c * .40), (c * .5, c * .92)], fill=sg); d.line([(c * .03, c * .40), (c * .97, c * .40)], fill=(90, 160, 210, 255), width=max(1, int(c * .03)))
        mau = {'ngoisao': nhieu, 'hoadao': [(255, 190, 210), (255, 255, 255), (250, 150, 180)], 'khunghoa': [(255, 190, 210), (255, 255, 255), (250, 150, 180)], 'bongtuyet': [(235, 248, 255)], 'longvu': [(250, 250, 252)], 'notnhac': nhieu, 'kimcuong': [(150, 215, 250), (190, 235, 255)]}[ma]
        if ma == 'khunghoa':
            for _ in range(int(86 * dt)):
                t, sau = rs.rand() * 2 * (w + h), abs(rs.normal(0, 26)) * K
                x, y = (t, sau) if t < w else (w - sau, t - w) if t < w + h else (t - w - h, h - sau) if t < 2 * w + h else (sau, t - 2 * w - h)
                sp = xoay_hinh(ve, rs.uniform(34, 70) * K, mau[rs.randint(3)], dep=False)
                ph, q = rs.rand(), 1
                ds.append(lambda p, sp=sp, x=x, y=y, ph=ph, q=q: (sp[int(((p * q + ph) % 1.0) * 24) % 24], x, y + 5 * K * math.sin(6.2832 * (p * 2 + ph)), 1.0))
        elif ma in ('notnhac', 'kimcuong'):
            for _ in range(int(24 * dt) + 2):
                z = rs.rand(); sp = _hinh_hat(ve, (26 + 34 * z) * K, mau[rs.randint(len(mau))])
                if ma == 'kimcuong': nhay([sp], 1, (1.5, 3.5), 1)
                else: roi(sp, tron(giay * (.14 + .12 * z)), 30 * K, tron(giay / 2.5), .95, di_len=True)
            if ma == 'kimcuong': nhay([sao4(v * K, trang) for v in (26, 44)], int(22 * dt))
        else:
            bo = [xoay_hinh(ve, co * K, m, dep=ma != 'ngoisao') for m in mau for co in ((20, 34) if ma != 'longvu' else (50, 80))]
            for _ in range(int({'ngoisao': 36, 'hoadao': 34, 'bongtuyet': 46, 'longvu': 13}[ma] * dt) + 2):
                z = rs.rand(); roi(bo[rs.randint(len(bo))], tron(giay * ((.06 if ma == 'longvu' else .12) + .12 * z)), (24 + 34 * z) * K, tron(giay / 3), .92, di_len=ma == 'ngoisao')
    elif ma == 'timto':
        for _ in range(int(11 * dt) + 1):
            co, m = rs.uniform(70, 150), [(255, 77, 141), (244, 63, 94), (255, 140, 180)][rs.randint(3)]
            sp = [_hinh_hat(lambda d, c, f: _ve_icon(d, 'tim', c / 2, c / 2, c * .95, f), co * K * (.86 + .14 * max(0.0, math.cos(g / 12.0 * 6.2832)) ** 2), m) for g in range(12)]
            x, y, ph, q, dap = rs.rand() * w, rs.rand() * h, rs.rand(), tron(giay / 3.0), tron(giay * 1.6)
            ds.append(lambda p, sp=sp, x=x, y=y, ph=ph, q=q, dap=dap: (sp[int(((p * dap + ph) % 1.0) * 12) % 12], x, y, .8 * max(0.0, math.sin(6.2832 * (p * q + ph))) ** .6))
    elif ma == 'bongbay':
        for _ in range(int(15 * dt) + 2):
            co, m = int(rs.uniform(60, 120) * K), [(239, 68, 68), (59, 130, 246), (250, 204, 21), (236, 72, 153), (34, 197, 94), (168, 85, 247)][rs.randint(6)]
            im = Image.new('RGBA', (240, 400), m + (0,)); d = ImageDraw.Draw(im)
            d.line([(120, 250), (112, 300), (128, 345), (118, 398)], fill=(235, 235, 235, 220), width=5, joint='curve'); d.polygon([(106, 258), (134, 258), (120, 236)], fill=m + (240,))
            d.ellipse([28, 8, 212, 244], fill=m + (238,)); d.ellipse([66, 40, 104, 92], fill=(255, 255, 255, 170))
            a = np.asarray(im.resize((co, co * 5 // 3), Image.LANCZOS), np.float32) / 255.0; a = a.copy(); a[..., :3] *= a[..., 3:]
            roi(a, tron(giay * rs.uniform(.08, .2)), 18 * K, tron(giay / 3), 1.0, di_len=True)
    elif ma == 'phaohoa':
        for q in range(max(3, int(giay * 1.5))):
            m, x0, y0, st, R = nhieu[rs.randint(5)], rs.uniform(.12, .88) * w, rs.uniform(.12, .55) * h, (q + rs.rand() * .6) / max(3, int(giay * 1.5)), rs.uniform(95, 180) * K
            sp, dai = mem(9 * K, tuple(min(255, v + 30) for v in m), .8), 1.5 / giay
            for b in range(64):
                g, v = b / 64.0 * 6.2832 * (2 if b % 2 else 1) + rs.rand() * .1, rs.uniform(.45, 1.0) if b % 2 else 1.0
                for duoi in range(4):
                    def f(p, sp=sp, x0=x0, y0=y0, st=st, R=R, g=g, v=v, dai=dai, duoi=duoi):
                        u = ((p - st) % 1.0) / dai - duoi * .035
                        if u <= 0 or u >= 1: return sp, 0, 0, 0.0
                        r = R * v * (1 - (1 - u) ** 3)
                        return sp, x0 + r * math.cos(g), y0 + r * math.sin(g) + 46 * K * u * u, (1 - u) ** 1.2 * (1 - duoi * .22)
                    ds.append(f)
    elif ma == 'cauguong':
        sp = [mem(v * K, m, 1.1) for v in (14, 22) for m in [trang] + nhieu]
        for _ in range(int(120 * dt)):
            s, x0, y0, k, ph = sp[rs.randint(len(sp))], rs.rand(), rs.rand(), tron(giay / 9), rs.rand()
            ds.append(lambda p, s=s, x0=x0, y0=y0, k=k, ph=ph: (lambda u: (s, u * (w + 60) - 30, h * (y0 + .10 * math.sin(u * 3.14)), .35 + .6 * abs(math.sin(6.2832 * (p * 3 + ph)))))((x0 + p * k) % 1.0))
    elif ma == 'saomau': nhay([sao4(v * K, m) for v in (36, 64, 90) for m in nhieu], int(44 * dt))
    elif ma == 'kimtuyenbac':
        sp = [mem(v * K, m, .8) for v in (5, 8, 12) for m in (trang, (205, 220, 240))]
        for _ in range(int(240 * dt)):
            s, x0, y0, ph, q, vg = sp[rs.randint(6)], rs.rand() * w, rs.rand(), rs.rand(), tron(giay / rs.uniform(.5, 1.4)), tron(giay * .10)
            ds.append(lambda p, s=s, x0=x0, y0=y0, ph=ph, q=q, vg=vg: (s, x0, ((y0 + p * vg) % 1.0) * (h + 20) - 10, (.5 + .5 * math.sin(6.2832 * (p * q + ph))) ** 4))
    elif ma == 'buitien':            # dải bụi uốn lượn
        sp = [mem(v * K, m, 1.0) for v in (6, 10, 16) for m in nhieu]
        for _ in range(int(260 * dt)):
            s, u0, lech, ph, q = sp[rs.randint(15)], rs.rand(), rs.normal(0, 34) * K, rs.rand(), tron(giay / 1.2)
            def f(p, s=s, u0=u0, lech=lech, ph=ph, q=q):
                u = (u0 + p * tron(giay / 6)) % 1.0
                return s, u * (w + 80) - 40, h * (.5 + .26 * math.sin(u * 7.5)) + lech, .3 + .7 * max(0.0, math.sin(6.2832 * (p * q + ph)))
            ds.append(f)
    elif ma == 'thienha':
        nhay([mem(v * K, m, 1.0) for v in (4, 6, 9) for m in (trang, (200, 220, 255), (255, 235, 205))], int(230 * dt), (1.5, 4), 1, .25); nhay([sao4(40 * K, trang)], int(10 * dt))
    elif ma == 'baotuyet':
        sp = [mem(v * K, trang, 1.0) for v in (6, 10, 16, 24)]
        for _ in range(int(340 * dt)): roi(sp[rs.randint(4)], tron(giay * rs.uniform(.5, 1.1)), 10 * K, tron(giay / 2), rs.uniform(.5, .95), xien=-.75)
    elif ma == 'mualon':
        for _ in range(int(330 * dt)):
            z = rs.rand(); L, th = int((50 + 80 * z) * K) | 1, max(1.0, (1.1 + z) * K)
            yy, xx = np.mgrid[0:L, 0:int(L * .24) + 5].astype(np.float32)
            a = np.clip(th - np.abs(xx - 2 - (L - yy) * .22), 0, 1) * np.linspace(.1, 1, L)[:, None]
            roi(np.dstack([a * .85, a * .92, a, a]).astype(np.float32), tron(giay * (1.8 + z)), 0, 1, .22 + .34 * z, xien=-.22)
    elif ma == 'baocat':
        sp = [mem(v * K, m, 1.0) for v in (7, 12, 20) for m in ((214, 170, 110), (236, 200, 150))]
        for _ in range(int(300 * dt)):
            s, x0, y0, v, ph = sp[rs.randint(6)], rs.rand(), rs.rand() * h, tron(giay * rs.uniform(.5, 1.2)), rs.rand()
            ds.append(lambda p, s=s, x0=x0, y0=y0, v=v, ph=ph: (s, ((x0 + p * v) % 1.0) * (w + 40) - 20, y0 + 22 * K * math.sin(6.2832 * (p * 3 + ph)), .8))
    elif ma == 'giotnuoc':
        for _ in range(int(58 * dt)):
            c = int(rs.uniform(12, 46) * K) | 1
            yy, xx = np.mgrid[0:int(c * 1.15) | 1, 0:c].astype(np.float32)
            xx, yy = (xx - c // 2) / (c / 2.0), (yy - c * .57) / (c * .57)
            r_ = np.hypot(xx, yy)
            vo = np.clip((1 - r_) * c / 3, 0, 1)
            toi, sang = vo * .40 * np.clip(-yy * .9 + r_ ** 3 * .5, 0, 1), vo * np.clip(.42 * np.clip(yy, 0, 1) + .95 * np.exp(-((xx + .35) ** 2 + (yy + .45) ** 2) * 30), 0, 1)
            sp = np.dstack([sang] * 3 + [np.clip(toi + sang, 0, 1)]).astype(np.float32)
            x, y0, ph, chay = rs.rand() * w, rs.rand(), rs.rand(), rs.rand() < .25
            ds.append(lambda p, sp=sp, x=x, y0=y0, chay=chay, ph=ph: (sp, x + (2 * K * math.sin(40 * p) if chay else 0), ((y0 + (p if chay else 0)) % 1.0) * (h + 80) - 40, 1.0))
    else: return False
    return True

_VE_MOI = ('khungvang', 'khungden', 'khungtron', 'khungtim', 'khungxe', 'laser', 'dennhay', 'loesang', 'cucquang', 'nangvang', 'vongsang', 'duongsang', 'quetsong', 'dienthoai', 'ongnhom', 'matran', 'manvo',
           'xuocngang', 'kinhxuoc', 'giaynhau', 'vienban', 'chaysem', 'gachcheo', 'chuno', 'samset', 'cauvongtroi', 'suongthap')
_NET_MOI = ('khungvang', 'khungden', 'khungtron', 'khungtim', 'khungxe', 'dienthoai', 'manvo', 'gachcheo', 'kinhxuoc')

def _ve_thang_moi(ma, w, h, n, rs, K):
    """Các lớp bổ sung vẽ trực tiếp: khung viền, ánh sáng, màn hình, vết bẩn..."""
    import numpy as np
    from PIL import Image, ImageDraw
    P = 2 * math.pi
    giay = n / 30.0
    so = lambda c: max(1, int(round(giay / c)))
    def may(lw, lh, mu, hat=5):            # nhiễu mây khép kín, chuẩn hoá quanh 0
        r_ = np.random.RandomState(hat)
        ky, kx = np.fft.fftfreq(lh)[:, None] * lh, np.fft.fftfreq(lw)[None, :] * lw
        f = 1.0 / (1.0 + kx ** 2 + ky ** 2) ** (mu / 2.0); f[0, 0] = 0
        q = np.fft.fft2(r_.randn(lh, lw)) * f
        v = np.fft.ifft2(q).real
        return q / v.std(), kx
    def phong(C, A):
        return np.asarray(Image.fromarray(np.dstack([np.broadcast_to(C, A.shape + (3,)), A * 255]).clip(0, 255).astype(np.uint8), 'RGBA').resize((w, h), Image.BICUBIC))
    lw, lh = 240, max(16, int(240 * h / w))
    yy, xx = np.mgrid[0:lh, 0:lw].astype(np.float32)
    xx = (xx + .5) / lw; yy = (yy + .5) / lh; tl = w / float(h)
    tinh = None
    # ---- hình tĩnh
    if ma in ('khungvang', 'khungtron', 'khungtim', 'khungxe', 'ongnhom', 'manvo', 'kinhxuoc', 'giaynhau', 'vienban', 'chaysem', 'gachcheo', 'cauvongtroi', 'nangvang'):
        im = Image.new('RGBA', (w, h), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
        if ma == 'khungvang':
            for b, t in ((14, 7), (28, 2)):
                for q in range(int(t * K)):
                    v = .65 + .35 * math.sin(q / max(1, t * K) * math.pi); d.rectangle([b * K + q, b * K + q, w - 1 - b * K - q, h - 1 - b * K - q], outline=(int(255 * v), int(205 * v), int(95 * v), 255))
            for x, y in ((28, 28), (w / K - 28, 28), (28, h / K - 28), (w / K - 28, h / K - 28)):
                x, y, r_ = x * K, y * K, 17 * K; d.polygon([(x, y - r_), (x + r_, y), (x, y + r_), (x - r_, y)], fill=(255, 215, 110, 255)); r_ *= .5; d.polygon([(x, y - r_), (x + r_, y), (x, y + r_), (x - r_, y)], fill=(150, 95, 20, 255))
        elif ma in ('khungtron', 'khungtim', 'ongnhom'):
            che = Image.new('L', (w * 2, h * 2), 255); dc = ImageDraw.Draw(che); R = min(w, h) * .47
            if ma == 'khungtron': dc.ellipse([w - 2 * R, h - 2 * R, w + 2 * R, h + 2 * R], fill=0)
            elif ma == 'ongnhom':
                o = min(R * .72, w * .23)
                R = min(R, w * .27)
                for k in (-1, 1): dc.ellipse([w + k * 2 * o - 2 * R, h - 2 * R, w + k * 2 * o + 2 * R, h + 2 * R], fill=0)
            else: _ve_icon(dc, 'tim', w, h * 1.04, min(w, h) * 2.02, 0)
            che = che.resize((w, h), Image.LANCZOS); im = Image.new('RGBA', (w, h), (0, 0, 0, 255) if ma != 'khungtim' else (255, 214, 226, 255)); im.putalpha(che)
        elif ma == 'khungxe':
            tr = rs.rand(4, 400)
            def mep(L, q):
                x, o = 0.0, []
                i = 0
                while x < L + 20 * K: o.append((x, (12 + 24 * tr[q, i % 400]) * K)); x += (5 + 13 * tr[q, (i * 7 + 3) % 400]) * K; i += 1
                return o
            for day, m in ((7, (0, 0, 0, 70)), (4, (216, 206, 190, 255)), (0, (250, 246, 238, 255))):
                day *= K
                d.polygon([(0, 0)] + [(x, y + day) for x, y in mep(w, 0)] + [(w + 30 * K, 0)], fill=m); d.polygon([(0, h)] + [(x, h - y - day) for x, y in mep(w, 1)] + [(w + 30 * K, h)], fill=m)
                d.polygon([(0, 0)] + [(y + day, x) for x, y in mep(h, 2)] + [(0, h + 30 * K)], fill=m); d.polygon([(w, 0)] + [(w - y - day, x) for x, y in mep(h, 3)] + [(w, h + 30 * K)], fill=m)
        elif ma == 'manvo':
            cx, cy, L = w * .66, h * .36, math.hypot(w, h)
            goc = sorted(rs.rand(17) * P); diem = []
            for g in goc:
                o, r_ = [(cx, cy)], 0
                while r_ < L: r_ += rs.uniform(26, 90) * K; g += rs.uniform(-.09, .09); o.append((cx + r_ * math.cos(g), cy + r_ * math.sin(g)))
                diem.append(o); d.line([(x + 2 * K, y + 2 * K) for x, y in o], fill=(0, 0, 0, 110), width=max(1, int(2 * K))); d.line(o, fill=(255, 255, 255, 215), width=max(1, int(1.7 * K)))
            for v in range(1, 6):
                for a, b in zip(diem, diem[1:] + diem[:1]):
                    if rs.rand() < .78 and v < len(a) and v < len(b): d.line([a[v], b[v]], fill=(255, 255, 255, int(200 - v * 22)), width=max(1, int(1.4 * K)))
            d.ellipse([cx - 9 * K, cy - 9 * K, cx + 9 * K, cy + 9 * K], fill=(255, 255, 255, 200))
        elif ma == 'kinhxuoc':
            for _ in range(230):
                x, y, L, g = rs.rand() * w, rs.rand() * h, rs.uniform(10, 190) * K, rs.rand() * P
                d.arc([x, y, x + L * 3, y + L * 2.4], math.degrees(g), math.degrees(g) + rs.uniform(8, 40), fill=(255, 255, 255, rs.randint(30, 130)), width=max(1, int(rs.uniform(.8, 2) * K)))
        elif ma == 'gachcheo':
            o = 11 * K
            for q in range(int(-h / o), int(w / o) + 1): d.line([(q * o, h), (q * o + h, 0)], fill=(20, 12, 30, 135), width=max(1, int(2.2 * K)))
            d.rectangle([0, 0, w - 1, h - 1], outline=(255, 255, 255, 255), width=int(12 * K)); d.rectangle([12 * K, 12 * K, w - 1 - 12 * K, h - 1 - 12 * K], outline=(15, 12, 20, 255), width=max(2, int(5 * K)))
        else:
            Lw, Lh = min(w, 480), max(16, int(min(w, 480) * h / w))
            Y, X = np.mgrid[0:Lh, 0:Lw].astype(np.float32); X = (X + .5) / Lw; Y = (Y + .5) / Lh
            m1, m2 = np.fft.ifft2(may(Lw, Lh, 2.6, 4)[0]).real, np.fft.ifft2(may(Lw, Lh, 1.7, 9)[0]).real
            me = np.minimum(np.minimum(X, 1 - X) * tl, np.minimum(Y, 1 - Y))
            if ma == 'giaynhau':
                v = np.abs((m1 * 1.3) % 2 - 1); gx, gy = np.gradient(v); s_ = (gx + gy) * 5 + m2 * .06
                C, A = np.where(s_[..., None] > 0, 255.0, 25.0), np.clip(np.abs(s_), 0, .34)
            elif ma == 'vienban':
                A = np.clip(.95 - me * 5.2 + m2 * .30 + m1 * .10, 0, .88) * np.clip(1.5 - me * 4, 0, 1); C = np.array((46, 33, 20), np.float32)
            elif ma == 'chaysem':
                u = me * 7.0 + m1 * .22 + m2 * .10
                A = np.clip((1.05 - u) * 1.6, 0, 1); C = _dai_mau(['#050302', '#120905', '#7A2E08', '#F08A24', '#8A5A2B'], np.clip(u / 1.05, 0, 1)).astype(np.float32)
                A = np.where(u > .62, A * .9, np.maximum(A, .98))
            elif ma == 'cauvongtroi':
                r_ = np.hypot((X - .5) * tl, Y - 1.05); u = (r_ - .72 * min(1, tl)) / .15
                C = _dai_mau(['#8B5CF6', '#3B82F6', '#22C55E', '#FACC15', '#F97316', '#EF4444'], np.clip(u, 0, 1)).astype(np.float32); A = np.clip(np.minimum(u, 1 - u) * 5, 0, 1) * .50 * np.clip(1.25 - Y, 0, 1)
            else: A = np.clip(.62 - .55 * Y - .1 * X, 0, 1) * .85; C = np.array((255, 176, 60), np.float32)
            im = Image.fromarray(phong(C, A))
        tinh = np.asarray(im)
        for _ in range(n): yield tinh
        return
    if ma == 'khungden':
        o, b = 40 * K, 20 * K
        vt = [(x * (w - 2 * b) / max(1, round((w - 2 * b) / o)) + b, y) for y in (b, h - b) for x in range(int(round((w - 2 * b) / o)) + 1)] + [(x, y * (h - 2 * b) / max(1, round((h - 2 * b) / o)) + b) for x in (b, w - b) for y in range(1, int(round((h - 2 * b) / o)))]
        pha = []
        for k in range(3):
            im = Image.new('RGBA', (w, h), (255, 190, 70, 0)); d = ImageDraw.Draw(im)
            d.rectangle([0, 0, w - 1, h - 1], outline=(92, 16, 24, 255), width=int(2 * b))
            for q, (x, y) in enumerate(vt):
                sang = (q % 3) == k; rr = 8 * K
                if sang: d.ellipse([x - rr * 1.7, y - rr * 1.7, x + rr * 1.7, y + rr * 1.7], fill=(230, 120, 40, 255))
                d.ellipse([x - rr, y - rr, x + rr, y + rr], fill=(255, 246, 200, 255) if sang else (170, 105, 50, 255))
            pha.append(np.asarray(im))
        b3 = so(1.0) * 3
        for i in range(n): yield pha[int(i / float(n) * b3) % 3]
        return
    if ma in ('matran', 'dienthoai', 'chuno', 'quetsong', 'xuocngang'):
        if ma == 'matran':
            o = max(8, int(17 * K)); f = _font_song(o * .95, True); kt = "0123456789ABCDEFHKMNPRXYZ$#%&*+=<>"
            cot, hang = w // o + 1, h // o + 1
            bo = np.zeros((len(kt), o, o), np.float32)
            for q, c in enumerate(kt):
                im = Image.new('L', (o, o), 0); ImageDraw.Draw(im).text((1, -o * .12), c, font=f, fill=255); bo[q] = np.asarray(im)
            chu, st, vt = rs.randint(0, len(kt), (hang, cot)), rs.rand(cot), np.array([so(rs.uniform(2.0, 5.0)) for _ in range(cot)])
            for i in range(n):
                if i % 4 == 0: chu[rs.randint(0, hang, 40), rs.randint(0, cot, 40)] = rs.randint(0, len(kt), 40)
                dau = ((st + i / float(n) * vt) % 1.0) * (hang + 22)
                u = dau[None, :] - np.arange(hang)[:, None]
                m = np.where((u >= 0) & (u < 20), 1 - u / 20.0, 0)
                a = (bo[chu] * m[..., None, None]).transpose(0, 2, 1, 3).reshape(hang * o, cot * o)[:h, :w]
                tr = np.kron((u >= 0) & (u < 1), np.ones((o, o), bool))[:h, :w]
                k = np.zeros((h, w, 4), np.uint8); k[..., 1] = 255; k[..., 0] = np.where(tr, 210, 40); k[..., 2] = np.where(tr, 220, 90); k[..., 3] = a * .92; yield k
            return
        ty = ["BÙM!", "RẦM!", "ẦM!", "WOW!", "BỐP!"]
        mau = [(255, 214, 10), (239, 68, 68), (56, 189, 248), (244, 114, 182), (163, 230, 53)]
        dot = so(1.5); vi = [(rs.uniform(.2, .8) * w, rs.uniform(.22, .78) * h, rs.uniform(-14, 14)) for _ in range(dot)]
        for i in range(n):
            im = Image.new('RGBA', (w, h), (255, 255, 255, 0)); d = ImageDraw.Draw(im); t = i / 30.0
            if ma == 'dienthoai':
                tr = (255, 255, 255, 235); f, f2 = _font_song(20 * K, True), _font_song(15 * K, True)
                t_ = f"00:{int(t):02d}"; d.rounded_rectangle([w / 2 - 40 * K, 16 * K, w / 2 + 40 * K, 44 * K], radius=7 * K, fill=(239, 68, 68, 255)); d.text((w / 2, 30 * K), t_, font=f, fill=tr, anchor='mm')
                R = 30 * K; cy = h - 48 * K; d.ellipse([w / 2 - R, cy - R, w / 2 + R, cy + R], outline=tr, width=max(2, int(4 * K))); rr = 12 * K; d.rounded_rectangle([w / 2 - rr, cy - rr, w / 2 + rr, cy + rr], radius=4 * K, fill=(239, 68, 68, 255))
                for q, c in enumerate(("0.5", "1x", "2")): x = w / 2 + (q - 1) * 38 * K; d.ellipse([x - 15 * K, h - 112 * K, x + 15 * K, h - 82 * K], fill=(0, 0, 0, 120)); d.text((x, h - 97 * K), c, font=f2, fill=(250, 204, 21, 255) if q == 1 else tr, anchor='mm')
                for q in (1, 2): d.line([(w * q / 3, 0), (w * q / 3, h)], fill=(255, 255, 255, 70)); d.line([(0, h * q / 3), (w, h * q / 3)], fill=(255, 255, 255, 70))
            elif ma == 'chuno':
                j = int(i / float(n) * dot) % dot; u = (i / float(n) * dot % 1.0) * giay / dot
                if u < 1.0:
                    z = min(1.0, u / .10) * (1 + .25 * math.exp(-u * 9) * math.cos(u * 34)); a_ = 1 if u < .8 else (1 - u) / .2
                    R = 118 * K; nh = Image.new('RGBA', (int(R * 3), int(R * 3)), (255, 255, 255, 0)); e = ImageDraw.Draw(nh); c = R * 1.5
                    for m, t_ in (((20, 15, 20, 255), 1.08), ((255, 255, 255, 255), 1.0), (mau[j % 5] + (255,), .84)): e.polygon([(c + R * t_ * (1.32 if q % 2 == 0 else .82) * math.cos(q * P / 28) , c + R * t_ * (.98 if q % 2 == 0 else .60) * math.sin(q * P / 28)) for q in range(28)], fill=m)
                    e.text((c, c), ty[j % 5], font=_font_song(54 * K, True), fill=(255, 255, 255, 255), stroke_width=max(2, int(5 * K)), stroke_fill=(20, 15, 20, 255), anchor='mm')
                    s_ = max(2, int(nh.width * z)); nh = nh.rotate(vi[j][2], resample=Image.BICUBIC).resize((s_, s_), Image.BILINEAR)
                    if a_ < 1: nh.putalpha(nh.getchannel('A').point(lambda v: int(v * a_)))
                    im.paste(nh, (int(vi[j][0] - s_ / 2), int(vi[j][1] - s_ / 2)))
            elif ma == 'xuocngang':
                rr = np.random.RandomState(i // 2)
                for _ in range(rr.randint(5, 12)):
                    y, x = rr.rand() * h, rr.uniform(-.4, .8) * w; d.line([(x, y), (x + rr.uniform(.2, 1.0) * w, y + rr.uniform(-3, 3) * K)], fill=(255, 255, 255, rr.randint(50, 190)), width=max(1, int(rr.uniform(1, 3) * K)))
            else:
                rr = np.random.RandomState(i); k = np.zeros((h, w, 4), np.uint8)
                for q, bh in ((0, 70), (.45, 26)):
                    y0, H_ = int(((i / float(n) * so(2.5) + q) % 1.0) * (h + 160 * K) - 80 * K), int(bh * K)
                    a, b = max(0, y0), min(h, y0 + H_)
                    if b > a: k[a:b, :, :3] = np.repeat(rr.randint(60, 256, (b - a, w // 4 + 1, 1)), 4, 1)[:, :w]; k[a:b, :, 3] = np.repeat(rr.randint(0, 235, (b - a, w // 4 + 1)), 4, 1)[:, :w] * (rr.rand(b - a, 1) < .75)
                yield k; continue
            yield np.asarray(im)
        return
    # ---- ánh sáng mềm (tính ở cỡ nhỏ)
    if ma in ('cucquang', 'suongthap'): q1, kx = may(lw, lh, 2.6 if ma == 'suongthap' else 3.4, 4); q2, _ = may(lw, lh, 2.6, 8)
    for i in range(n):
        t = i / float(n); p = P * t
        C, A = np.zeros((lh, lw, 3), np.float32), np.zeros((lh, lw), np.float32)
        def cong(a, m):
            nonlocal C, A
            C = C + a[..., None] * np.array(m, np.float32); A = A + a
        if ma == 'laser':
            for q, m in enumerate(((60, 255, 110), (255, 50, 90), (60, 160, 255), (60, 255, 110), (255, 70, 230), (60, 220, 255))):
                trai = q % 2; g = .75 * math.sin(p * so(2.5 + q * .4) + q * 1.9) + .1; x0 = 1.02 if trai else -.02
                dx, dy = (xx - x0) * tl * (-1 if trai else 1), yy - 1.02
                d_ = np.abs(dx * math.sin(-g - .45) - dy * math.cos(-g - .45)); truoc = (dx * math.cos(-g - .45) + dy * math.sin(-g - .45)) > 0
                cong((np.clip(1 - d_ / .0055, 0, 1) + .30 * np.exp(-d_ / .016)) * truoc, m)
        elif ma == 'dennhay':
            for q, (m, cx, cy) in enumerate((((255, 30, 110), 0, 0), ((30, 110, 255), 1, 0), ((255, 190, 20), 1, 1), ((120, 40, 255), 0, 1))):
                cong(np.exp(-(((xx - cx) * tl) ** 2 + (yy - cy) ** 2) / .42) * .85 * max(0.0, math.sin(p * so(1.0) + q * P / 4)) ** 2, m)
        elif ma == 'loesang':
            sx, sy = .16 + .12 * math.sin(p), .18 + .05 * math.cos(p)
            r_ = np.hypot((xx - sx) * tl, yy - sy); g = np.arctan2(yy - sy, (xx - sx) * tl)
            cong(.95 * np.exp(-r_ / .07) + .35 * np.exp(-r_ / .32), (255, 225, 170)); cong(.28 * np.abs(np.sin(g * 4 + p * .0 + .4)) ** 18 * np.exp(-r_ / .35), (255, 240, 210)); cong(.5 * np.exp(-np.abs(yy - sy) / .008) * np.exp(-r_ / .6), (150, 190, 255))
            for v, R, m in ((.35, .05, (120, 255, 190)), (.62, .09, (150, 170, 255)), (.85, .035, (255, 150, 120)), (1.2, .13, (190, 130, 255)), (1.5, .06, (255, 210, 120))):
                e = np.hypot((xx - (sx + (.5 - sx) * 2 * v)) * tl, yy - (sy + (.5 - sy) * 2 * v)) / R; cong(np.clip((1 - e) * 8, 0, 1) * (.10 + .20 * np.clip(e, 0, 1) ** 4), m)
        elif ma == 'cucquang':
            b = np.fft.ifft2(q1 * np.exp(-1j * p * kx)).real; c = np.fft.ifft2(q2 * np.exp(1j * p * kx)).real
            for q, m in enumerate(((60, 255, 170), (80, 170, 255), (190, 90, 255))):
                y0 = .20 + q * .09 + .07 * np.sin(xx * (5 + q * 2) + p + q * 2) + .035 * b[lh // 2][None, :]
                u = yy - y0; a = np.where(u > 0, np.exp(-(u / .035) ** 2), np.exp(u / .16)) * (.55 + .28 * c[lh // 3][None, :]).clip(0, 1) * (.75 + .25 * np.sin(xx * 90 + p * 2 + b[0][None, :] * 3))
                cong(a * .62, m)
        elif ma == 'vongsang':
            r_ = np.hypot((xx - .5) * tl, yy - .5)
            for q in range(3): u = (t * so(3.0) + q / 3.0) % 1.0; cong(np.exp(-((r_ - u * .95) / (.012 + .02 * u)) ** 2) * (1 - u) ** .7 * .9, colorsys_rgb((.5 + q * .13) % 1, .45))
        elif ma == 'duongsang':
            for q in range(7):
                y0, hue = (q + .5) / 7.0 + .05 * np.sin(xx * 6 + q * 2), (q * .13 + .5) % 1; u = (t * so(1.6 + (q % 3) * .5) + q * .37) % 1.0 * 1.6 - .3
                d_ = u - xx if q % 2 == 0 else xx - (1 - u); cong(np.exp(-((yy - y0) / .006) ** 2) * np.where(d_ > 0, np.exp(-d_ / .16), 0) + .4 * np.exp(-(((yy - y0) / .02) ** 2 + (d_ / .015) ** 2)), colorsys_rgb(hue, .55))
        elif ma == 'samset':
            u = (t * so(3.0)) % 1.0 * giay / so(3.0); j = int(t * so(3.0))
            manh = max(math.exp(-u * 16), .9 * math.exp(-(u - .16) * 11) if u > .16 else 0)
            if manh > .02:
                rr = np.random.RandomState(50 + j); im = Image.new('L', (lw * 4, lh * 4), 0); d = ImageDraw.Draw(im)
                def nhanh(x, y, g, dai, day):
                    o = [(x, y)]
                    while dai > 0 and y < lh * 4:
                        b = rr.uniform(8, 24); g2 = g + rr.uniform(-.75, .75); x += b * math.sin(g2); y += b * math.cos(g2); dai -= b; o.append((x, y))
                        if day > 2 and rr.rand() < .16: nhanh(x, y, g + rr.choice([-1, 1]) * rr.uniform(.5, 1.0), dai * .4, day - 2)
                    d.line(o, fill=255, width=day, joint='curve')
                nhanh(rr.uniform(.2, .8) * lw * 4, -5, rr.uniform(-.2, .2), lh * 3.6, 5)
                s_ = np.asarray(im.resize((w, h), Image.BILINEAR), np.float32) / 255.0; nhoe = np.asarray(im.resize((lw // 3, lh // 3), Image.BOX).resize((w, h), Image.BICUBIC), np.float32) / 255.0
                a = np.clip(s_ * 1.2 + nhoe * 1.6, 0, 1) * min(1, manh * 1.5) + manh * .34
                k = np.empty((h, w, 4), np.uint8); k[..., :3] = (226, 234, 255); k[..., 3] = np.clip(a, 0, 1) * 255; yield k; continue
        else:
            v = np.fft.ifft2(q1 * np.exp(-1j * p * kx)).real + .7 * np.fft.ifft2(q2 * np.exp(1j * p * kx)).real
            cong(np.clip(.50 + .24 * v, 0, 1) * np.clip((yy - .45) / .45, 0, 1) ** 1.2 * .92, (236, 240, 246))
        yield phong(C / np.maximum(A, 1e-4)[..., None], np.clip(A, 0, .92))

def _hsv_rgb(h, s, v):
    """Đổi màu HSV -> RGB (tự viết để bản .exe cũ không có sẵn module colorsys vẫn chạy được)."""
    i = int(h * 6.0); f = h * 6.0 - i
    p, q, t = v * (1 - s), v * (1 - s * f), v * (1 - s * (1 - f))
    return ((v, t, p), (q, v, p), (p, v, t), (p, q, v), (t, p, v), (v, p, q))[i % 6]

def colorsys_rgb(hue, s):
    return tuple(int(v * 255) for v in _hsv_rgb(hue, s, 1))

_HAT_VE_THANG = ('khungtrang', 'khungneon', 'khungbo', 'khungphim', 'mayquay', 'chamin', 'xuoc', 'xuoccheo', 'bulom', 'tocdo', 'densan', 'tianang', 'vetsang')
_HAT_NET = ('khungtrang', 'khungneon', 'khungbo', 'khungphim', 'mayquay', 'chamin')       # nét mảnh / chữ: vẽ ở độ phân giải cao

def _khung_ve_thang(ma, w, h, n, rs, K):
    """Các lớp vẽ trực tiếp từng khung: khung viền, vết xước, tia sáng..."""
    import numpy as np
    from PIL import Image, ImageDraw
    T = (0, 0, 0, 0)
    if ma in ('densan', 'tianang', 'vetsang'):
        lw, lh = 240, max(16, int(240 * h / w))
        yy, xx = np.mgrid[0:lh, 0:lw].astype(np.float32)
        xx = (xx + .5) / lw; yy = (yy + .5) / lh; tl = w / float(h)
        for i in range(n):
            p = i / float(n) * 2 * math.pi
            C, A = np.zeros((lh, lw, 3), np.float32), np.zeros((lh, lw), np.float32)
            if ma == 'densan':
                for q, m in enumerate(((255, 60, 120), (60, 160, 255), (90, 255, 140), (255, 210, 60), (190, 90, 255))):
                    cx, g = .1 + q * .2, .55 * math.sin(p * (2 + q % 2) + q * 1.3)
                    a = np.exp(-((np.arctan2((xx - cx) * tl, yy + .06) - g) / .075) ** 2) * np.clip(1.15 - yy, 0, 1) * .62
                    C += a[..., None] * np.array(m, np.float32); A += a
            elif ma == 'tianang':
                g = np.arctan2((xx + .05) * tl, yy + .12)
                a = sum(np.sin(g * f + s * p + f) for f, s in ((17, 1), (29, -1), (43, 2))) / 3.0
                A = np.clip(a + .15, 0, 1) ** 1.3 * np.exp(-1.25 * np.hypot(xx * tl, yy)) * 1.25 + .45 * np.exp(-((xx * tl) ** 2 + yy ** 2) * 5)
                C = A[..., None] * np.array((255, 226, 160), np.float32)
            else:
                v = xx + yy * .35 - (i / float(n) * 2.4 - .5)
                A = .62 * np.exp(-(v / .05) ** 2) + .30 * np.exp(-((v + .16) / .022) ** 2)
                C = A[..., None] * np.array((255, 250, 235), np.float32)
            C /= np.maximum(A, 1e-4)[..., None]
            im = Image.fromarray(np.dstack([C, np.clip(A, 0, .85) * 255]).clip(0, 255).astype(np.uint8), 'RGBA')
            yield np.asarray(im.resize((w, h), Image.BICUBIC))
        return
    if ma in ('khungtrang', 'khungbo', 'khungphim', 'chamin'):
        im = Image.new('RGBA', (w, h), T); d = ImageDraw.Draw(im)
        if ma == 'khungtrang':
            b = int(26 * K); im.paste((250, 248, 243, 255), (0, 0, w, h)); d.rectangle([b, b, w - b, h - int(b * 2.6)], fill=T)
            d.rectangle([b, b, w - b, h - int(b * 2.6)], outline=(0, 0, 0, 60), width=max(1, int(2 * K)))
        elif ma == 'khungbo':
            b = int(18 * K); im.paste((0, 0, 0, 255), (0, 0, w, h))
            che = Image.new('L', (w * 2, h * 2), 255); ImageDraw.Draw(che).rounded_rectangle([b * 2, b * 2, (w - b) * 2, (h - b) * 2], radius=int(84 * K), fill=0)
            im.putalpha(che.resize((w, h), Image.LANCZOS))
        elif ma == 'chamin':
            o = max(5, int(round(7 * K)))
            y, x = np.mgrid[0:h, 0:w].astype(np.float32)
            u, v = (x + y) / 1.4142 / o * 2 * np.pi, (x - y) / 1.4142 / o * 2 * np.pi
            a = np.clip((np.cos(u) + np.cos(v) - .75) * 1.6, 0, 1) * 92
            im = Image.fromarray(np.dstack([np.full((h, w), c, np.float32) for c in (25, 10, 40)] + [a]).astype(np.uint8), 'RGBA')
        if ma != 'khungphim':
            a = np.asarray(im)
            for _ in range(n): yield a
            return
        b, o = int(44 * K), 48 * K
        so = max(1, round(n / 30.0 * 4))
        for i in range(n):
            im = Image.new('RGBA', (w, h), T); d = ImageDraw.Draw(im)
            for y0 in (0, h - b):
                d.rectangle([0, y0, w, y0 + b], fill=(12, 11, 12, 255))
                x = -o + (i / float(n) * so % 1.0) * o
                while x < w:
                    d.rounded_rectangle([x, y0 + b * .24, x + o * .52, y0 + b * .76], radius=b * .12, fill=(238, 232, 218, 255)); x += o
            yield np.asarray(im)
        return
    if ma == 'khungneon':
        y, x = np.mgrid[0:h, 0:w].astype(np.float32)
        b = 20 * K
        d = np.abs(np.minimum(np.minimum(x, w - 1 - x), np.minimum(y, h - 1 - y)) - b)
        a = np.maximum(np.clip(2.6 * K - d, 0, 1), .55 * np.exp(-d / (7 * K))); a[a < .01] = 0
        g = np.arctan2(y - h / 2.0, (x - w / 2.0) * h / w) / (2 * np.pi)
        bang = np.array([[int(c * 255) for c in _hsv_rgb(q / 256.0, .8, 1)] for q in range(256)], np.uint8)
        out = np.zeros((h, w, 4), np.uint8); out[..., 3] = a * 255
        sel = a > 0; gs = (g[sel] * 256).astype(int)
        so = max(1, round(n / 30.0 / 3))
        for i in range(n):
            out[sel, :3] = bang[(gs + int(i / float(n) * so * 256)) % 256]
            yield out
        return
    if ma == 'mayquay':
        tr, le, dai, day = (255, 255, 255, 235), int(34 * K), int(52 * K), max(2, int(3 * K))
        f = _font_song(22 * K, True)
        for i in range(n):
            im = Image.new('RGBA', (w, h), T); d = ImageDraw.Draw(im)
            for kx in (0, 1):
                for ky in (0, 1):
                    X, Y = (w - le if kx else le), (h - le if ky else le)
                    d.rectangle(sorted_box(X, Y, X + (-dai if kx else dai), Y + (-day if ky else day)), fill=tr)
                    d.rectangle(sorted_box(X, Y, X + (-day if kx else day), Y + (-dai if ky else dai)), fill=tr)
            cx, cy = w // 2, h // 2
            d.rectangle([cx - 14 * K, cy - 1, cx + 14 * K, cy + 1], fill=tr); d.rectangle([cx - 1, cy - 14 * K, cx + 1, cy + 14 * K], fill=tr)
            if (i / 30.0) % 1.0 < .6: d.ellipse([le + 18 * K, le + 20 * K, le + 34 * K, le + 36 * K], fill=(239, 38, 38, 255))
            d.text((le + 42 * K, le + 14 * K), "REC", font=f, fill=tr)
            bx, by = w - le - 70 * K, le + 18 * K
            d.rectangle([bx, by, bx + 44 * K, by + 20 * K], outline=tr, width=max(1, int(2 * K))); d.rectangle([bx + 45 * K, by + 6 * K, bx + 49 * K, by + 14 * K], fill=tr)
            for q in range(3): d.rectangle([bx + (5 + q * 12) * K, by + 5 * K, bx + (14 + q * 12) * K, by + 15 * K], fill=tr)
            d.text((le + 18 * K, h - le - 40 * K), "HD  60  F2.8", font=f, fill=tr)
            yield np.asarray(im)
        return
    # vết xước / bụi / tia tốc độ: đổi hình sau mỗi vài khung cho ra chất phim
    giu, a = {'xuoc': 2, 'xuoccheo': 4, 'bulom': 2, 'tocdo': 3}[ma], None
    for i in range(n):
        if i % giu == 0:
            im = Image.new('RGBA', (w * 2, h * 2), (255, 255, 255, 0)); d = ImageDraw.Draw(im); W, H = w * 2, h * 2
            def dom(so, lon):
                for _ in range(so):
                    x, y, r = rs.rand() * W, rs.rand() * H, rs.uniform(1.5, lon) * K
                    m = (20, 16, 12, 200) if rs.rand() < .55 else (255, 250, 235, 210)
                    if rs.rand() < .22: d.arc([x, y, x + r * 12, y + r * 9], rs.randint(0, 180), rs.randint(200, 340), fill=m, width=max(1, int(1.6 * K)))
                    else: d.polygon([(x + r * rs.uniform(.5, 1.3) * math.cos(q), y + r * rs.uniform(.5, 1.3) * math.sin(q)) for q in (0, 1, 2, 3, 4, 5)], fill=m)
            if ma == 'xuoc':
                for _ in range(rs.randint(3, 8)):
                    x, y0 = rs.rand() * W, rs.uniform(-.5, .5) * H
                    d.line([(x, y0), (x + rs.uniform(-8, 8) * K, y0 + rs.uniform(.5, 1.3) * H)], fill=((255, 252, 240, rs.randint(70, 190)) if rs.rand() < .7 else (20, 16, 12, 130)), width=max(1, int(rs.uniform(1, 3.4) * K)))
                dom(7, 5)
            elif ma == 'xuoccheo':
                for _ in range(rs.randint(16, 30)):
                    x, y, L, g = rs.rand() * W, rs.rand() * H, rs.uniform(40, 420) * K, rs.uniform(.6, 1.0)
                    d.line([(x, y), (x + L * math.cos(g), y + L * math.sin(g))], fill=(255, 255, 255, rs.randint(40, 170)), width=max(1, int(rs.uniform(1, 2.8) * K)))
            elif ma == 'bulom': dom(46, 8)
            else:
                cx, cy = W / 2.0, H / 2.0
                R = math.hypot(cx, cy) * 1.05
                for _ in range(120):
                    g, tr_, dg = rs.rand() * 6.2832, rs.uniform(.55, .92), rs.uniform(.003, .014)
                    e = math.hypot(math.cos(g) * cx, math.sin(g) * cy) / R
                    d.polygon([(cx + cx * 1.25 * tr_ * math.cos(g), cy + cy * 1.25 * tr_ * math.sin(g)), (cx + R * 1.3 * math.cos(g - dg), cy + R * 1.3 * math.sin(g - dg)), (cx + R * 1.3 * math.cos(g + dg), cy + R * 1.3 * math.sin(g + dg))],
                              fill=(255, 255, 255, 235) if rs.rand() < .6 else (15, 15, 20, 235))
            a = np.asarray(im.resize((w, h), Image.LANCZOS))
        yield a

# biên độ méo (theo cạnh ngắn của video), không ghi = .030
MEO_BIEN = {'xoaynuoc': .17, 'phinhgiua': .11, 'thatgiua': .11, 'hoinong': .012, 'ziczac': .035, 'thuytinh': .035, 'phapho': .050, 'nhieukhoi': .10, 'songyeu': .07}

def _khung_meo(ma, w, h, n):
    """Bản đồ xê dịch điểm ảnh (nửa trên = ngang, nửa dưới = dọc), 128 = đứng yên, lặp kín."""
    import numpy as np
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    xx = (xx + .5) / w; yy = (yy + .5) / h; tl = w / float(h)
    ria = np.clip(np.minimum(np.minimum(xx, 1 - xx) * tl, np.minimum(yy, 1 - yy)) * 12, 0, 1)      # mép đứng yên -> không hở viền
    giay, P = n / 30.0, 2 * np.pi
    so = lambda c: max(1, int(round(giay / c)))
    for i in range(n):
        p = P * i / float(n)
        if ma == 'songnuoc':
            X = .6 * np.sin(yy * 9 * P + p * so(1.5)) + .4 * np.sin(yy * 4 * P - p * so(2.5) + xx * 5)
            Y = .5 * np.sin(xx * tl * 6 * P + p * so(2.0)) + .3 * np.sin((xx + yy) * 5 * P - p * so(3.0))
            m = .45
        elif ma == 'gonsong':
            dx, dy = (xx - .5) * tl, yy - .5
            r = np.hypot(dx, dy) + 1e-4
            v = np.sin(r * 8 * P - p * so(1.0)) * np.exp(-r * 1.6)
            X, Y, m = v * dx / r, v * dy / r, .8
        elif ma in ('xoaynuoc', 'phinhgiua', 'thatgiua'):
            dx, dy = (xx - .5) * tl, yy - .5
            r = np.hypot(dx, dy) + 1e-4
            f = np.clip(1 - r / .5, 0, 1) ** 1.5
            if ma == 'xoaynuoc': g = 2.0 * f * np.sin(p * so(5.0)); X, Y, m = (dx * np.cos(g) - dy * np.sin(g) - dx) * 2.2, (dx * np.sin(g) + dy * np.cos(g) - dy) * 2.2, 1.0
            else:
                b = (.62 + .38 * np.sin(p * so(2.5))) * (-1 if ma == 'phinhgiua' else 1)
                X, Y, m = dx * f * b * 8, dy * f * b * 8, 1.0
        elif ma == 'hoinong':
            X, Y, m = .6 * np.sin(yy * 15 * P + p * so(.7) + 2 * np.sin(xx * 9)), .6 * np.sin(xx * tl * 11 * P + yy * 8 * P + p * so(.9)), .55
        elif ma == 'ziczac': X, Y, m = 2 * np.abs(2 * ((yy * 7 + i / float(n) * so(3.0)) % 1.0) - 1) - 1, yy * 0, .9
        elif ma == 'thuytinh': X, Y, m = 2 * ((xx * 16) % 1.0) - 1, yy * 0, 1.0
        elif ma == 'phapho': X, Y, m = .25 * np.sin(xx * 2 * P - p * so(2.0)), np.sin(xx * 1.6 * P - p * so(2.0)) * np.clip(xx * 1.4, .1, 1), 1.0
        elif ma in ('nhieukhoi', 'songyeu'):
            rr, ria = np.random.RandomState(i // 2), np.ones_like(yy)
            X, Y, m = np.zeros_like(yy), yy * 0, 1.0
            if ma == 'songyeu': X = .10 * np.sin(yy * 40 * P + p * so(.3)) + 1.0 * np.exp(-((yy - (i / float(n) * so(3.0) % 1.0) * 1.3 + .15) / .05) ** 2)
            elif (i / 30.0) % 1.5 < .45:
                for _ in range(7):
                    y0 = rr.randint(0, h); X[y0:y0 + rr.randint(2, max(3, h // 7))] = rr.uniform(-1, 1)
        else:
            X, Y, m = np.sin(yy * 1.3 * P + p * so(3.0)), .35 * np.sin(xx * 1.1 * P + p * so(4.0)), 1.0
        v = np.vstack([X * ria, Y * ria]) * m * 120 + 128
        yield np.repeat(v.clip(0, 255).astype(np.uint8)[..., None], 3, 2)

def _khung_hat(ma, w, h, n):
    """Sinh n khung RGBA (lặp kín) của lớp hạt."""
    import numpy as np
    from PIL import Image
    rs = np.random.RandomState(3)
    K = min(w, h) / 540.0
    dt = w * h / (960.0 * 540.0) / (K * K)
    tron = lambda m: max(1, int(round(m)))
    def mem(co, mau, mu=2.0):           # đốm mềm
        c = max(5, int(co)) | 1
        yy, xx = np.mgrid[0:c, 0:c]
        r = np.hypot(xx - c // 2, yy - c // 2) / (c / 2.0)
        a = np.clip(1 - r, 0, 1) ** mu
        return np.dstack([np.full((c, c), v / 255.0) * a for v in mau] + [a]).astype(np.float32)
    ds = []      # mỗi hạt: hàm p(0..1) -> (hình, x, y, độ đậm)
    giay = n / 30.0
    def roi(sp, vong, lac, so_lac, a, di_len=False, xien=0.0):
        hh = (sp[0] if isinstance(sp, list) else sp).shape[0]
        x0, y0, ph = rs.rand() * w, rs.rand(), rs.rand() * 6.28
        dao = tron(rs.uniform(.5, 1.6) * giay / 3)
        def f(p):
            q = (y0 + p * vong) % 1.0
            y = (1 - q if di_len else q) * (h + 2 * hh) - hh
            x = (x0 + xien * y + lac * math.sin(6.2832 * p * so_lac + ph)) % (w + hh) - hh / 2.0
            s = sp[int((ph / 6.28 + p * dao) % 1.0 * len(sp))] if isinstance(sp, list) else sp
            return s, x, y, a
        ds.append(f)
    def xoay_hinh(ve, co, mau, dep=True):
        out = []
        for g in range(24):
            im = _hinh_hat(ve, co, mau)
            a8 = Image.fromarray((np.clip(im, 0, 1) * 255).astype(np.uint8), 'RGBA')
            c = a8.width
            if dep:
                nw = max(2, int(c * (.3 + .7 * abs(math.cos(g / 24.0 * 2 * math.pi)))))
                b = Image.new('RGBA', (c, c)); b.paste(a8.resize((nw, c), Image.BILINEAR), ((c - nw) // 2, 0)); a8 = b
            out.append(np.asarray(a8.rotate(g * 15, resample=Image.BICUBIC), np.float32) / 255.0)
        return out
    trang = (255, 255, 255)
    if ma == 'tuyet':
        for _ in range(int(130 * dt)):
            z = rs.rand() ** 2
            roi(mem((5 + 15 * z) * K, trang, 1.1), tron(giay * (.10 + .22 * z)), (6 + 20 * z) * K, tron(giay / 3 * rs.uniform(.6, 1.6)), .45 + .5 * rs.rand())
    elif ma == 'mua':
        for _ in range(int(150 * dt)):
            z = rs.rand()
            L, th = int((26 + 46 * z) * K) | 1, max(1.0, (1 + .8 * z) * K)
            yy, xx = np.mgrid[0:L, 0:int(L * .16) + 5].astype(np.float32)
            a = np.clip(th - np.abs(xx - 2 - (L - yy) * .14), 0, 1) * np.linspace(.1, 1, L)[:, None]
            roi(np.dstack([a * .85, a * .92, a, a]).astype(np.float32), tron(giay * (1.1 + .8 * z)), 0, 1, .16 + .30 * z, xien=-.14)
    elif ma in ('bokeh', 'domdom', 'bui'):
        so, co, mau = {'bokeh': (20, (50, 150), [(255, 190, 110), (255, 120, 160), (140, 180, 255), (255, 235, 190)]),
                       'domdom': (34, (12, 30), [(214, 255, 110), (255, 236, 120)]), 'bui': (90, (4, 10), [(255, 240, 210)])}[ma]
        for _ in range(int(so * dt) + 4):
            m, c = mau[rs.randint(len(mau))], rs.uniform(*co) * K
            if ma == 'bokeh':
                d = int(c) | 1
                yy, xx = np.mgrid[0:d, 0:d]
                r = np.hypot(xx - d // 2, yy - d // 2) / (d / 2.0)
                a = np.clip((1 - r) * 9, 0, 1) * (.45 + .55 * r ** 4)
                sp = np.dstack([a * v / 255.0 for v in m] + [a]).astype(np.float32)
            else: sp = mem(c, m, 2.2 if ma == 'domdom' else 1.2)
            x0, y0, bx, by = rs.rand() * w, rs.rand() * h, rs.uniform(20, 90) * K, rs.uniform(20, 70) * K
            p1, p2, p3, k1, k2, k3 = *(rs.rand(3) * 6.28), *(tron(giay / 6 * v) for v in rs.randint(1, 3, 2)), tron(giay / rs.uniform(1.6, 3.5))
            am = {'bokeh': .34, 'domdom': 1.0, 'bui': .7}[ma]
            def f(p, sp=sp, x0=x0, y0=y0, bx=bx, by=by, p1=p1, p2=p2, p3=p3, k1=k1, k2=k2, k3=k3, am=am):
                return sp, x0 + bx * math.sin(6.2832 * p * k1 + p1), y0 + by * math.sin(6.2832 * p * k2 + p2), am * (.5 + .5 * math.sin(6.2832 * p * k3 + p3)) ** 1.3
            ds.append(f)
    elif ma == 'laplanh':
        def sao(co):
            c = int(co) | 1
            yy, xx = np.abs(np.mgrid[0:c, 0:c] - c // 2) / (c / 2.0)
            a = np.clip(np.exp(-xx * 26) * (1 - yy) ** 2 + np.exp(-yy * 26) * (1 - xx) ** 2 + np.exp(-(xx ** 2 + yy ** 2) * 60), 0, 1)
            return np.dstack([a, a * .97, a * .85, a]).astype(np.float32)
        for _ in range(int(46 * dt) + 4):
            sp, x, y, ph, kk = sao(rs.uniform(18, 60) * K), rs.rand() * w, rs.rand() * h, rs.rand(), tron(giay / rs.uniform(1.2, 2.6))
            ds.append(lambda p, sp=sp, x=x, y=y, ph=ph, kk=kk: (sp, x, y, max(0.0, math.sin(6.2832 * (p * kk + ph))) ** 3))
    elif ma == 'timbay':
        for _ in range(int(26 * dt) + 3):
            z = rs.rand()
            m = [(255, 77, 141), (255, 120, 170), (244, 63, 94), (255, 190, 210)][rs.randint(4)]
            sp = _hinh_hat(lambda d, c, f: _ve_icon(d, 'tim', c / 2, c / 2, c * .95, f), (16 + 34 * z) * K, m)
            roi(sp, tron(giay * (.12 + .12 * z)), (10 + 22 * z) * K, tron(giay / 3), .55 + .4 * z, di_len=True)
    elif ma in ('canhhoa', 'laroi', 'confetti'):
        mau = {'canhhoa': [(255, 183, 206), (255, 208, 222), (250, 160, 190)], 'laroi': [(217, 119, 6), (234, 88, 12), (202, 138, 4), (153, 60, 20)],
               'confetti': [(255, 77, 141), (255, 212, 0), (74, 222, 128), (34, 211, 238), (167, 139, 250)]}[ma]
        def ve(d, c, f):
            if ma == 'confetti': d.rectangle([c * .25, c * .1, c * .75, c * .9], fill=f)
            elif ma == 'laroi':
                d.polygon([(c * .5 + c * .30 * math.sin(a / 40.0 * 2 * math.pi) * (.55 + .45 * math.cos(a / 40.0 * 2 * math.pi)) * 1.4, c * .5 - c * .46 * math.cos(a / 40.0 * 2 * math.pi)) for a in range(40)], fill=f)
                d.line([(c * .5, c * .1), (c * .5, c * .97)], fill=tuple(int(v * .6) for v in f[:3]) + (255,), width=int(c * .035))
            else:
                d.ellipse([c * .2, c * .05, c * .8, c * .95], fill=f)
                d.polygon([(c * .40, 0), (c * .60, 0), (c * .5, c * .2)], fill=f[:3] + (0,))
        bo = [xoay_hinh(ve, co * K, m) for m in mau for co in ((13, 21) if ma == 'confetti' else (24, 38))]
        for _ in range(int({'canhhoa': 34, 'laroi': 24, 'confetti': 80}[ma] * dt) + 3):
            z = rs.rand()
            roi(bo[rs.randint(len(bo))], tron(giay * (.14 + (.3 if ma == 'confetti' else .12) * z)), (20 + 40 * z) * K, tron(giay / 4 * rs.uniform(.7, 1.6)), .7 + .3 * z, xien=.12)
    elif ma == 'bongbong':
        for _ in range(int(24 * dt) + 3):
            c = int(rs.uniform(18, 80) * K) | 1
            yy, xx = np.mgrid[0:c, 0:c]
            xx, yy = (xx - c // 2) / (c / 2.0), (yy - c // 2) / (c / 2.0)
            r = np.hypot(xx, yy)
            a = np.clip((1 - r) * c / 3, 0, 1) * (.10 + .75 * np.clip(r, 0, 1) ** 7) + .8 * np.exp(-((xx + .38) ** 2 + (yy + .42) ** 2) * 45)
            g = np.arctan2(yy, xx)
            a = np.clip(a, 0, 1)
            sp = np.dstack([a * (.8 + .2 * np.cos(g + q)) for q in (0, 2.1, 4.2)] + [a]).astype(np.float32)
            roi(sp, tron(giay * rs.uniform(.1, .22)), rs.uniform(10, 30) * K, tron(giay / 3), .85, di_len=True)
    elif ma == 'kimtuyen':
        for _ in range(int(240 * dt)):
            c = int(rs.uniform(4, 13) * K) | 1
            m = [(255, 215, 100), (255, 240, 180), (255, 190, 60)][rs.randint(3)]
            sp, x0, y0, ph, kk, vg = mem(c, m, .8), rs.rand() * w, rs.rand(), rs.rand(), tron(giay / rs.uniform(.5, 1.4)), tron(giay * .10)
            ds.append(lambda p, sp=sp, x0=x0, y0=y0, ph=ph, kk=kk, vg=vg: (sp, x0, ((y0 + p * vg) % 1.0) * (h + 20) - 10, (.5 + .5 * math.sin(6.2832 * (p * kk + ph))) ** 4))
    elif ma == 'matmeo':
        def ve(d, c, f):
            toi = (60, 45, 50, 255)
            for k in (-1, 1):
                d.polygon([(c * (.5 + k * .40), c * .06), (c * (.5 + k * .42), c * .50), (c * (.5 + k * .08), c * .28)], fill=f)
                d.polygon([(c * (.5 + k * .34), c * .16), (c * (.5 + k * .35), c * .36), (c * (.5 + k * .17), c * .28)], fill=(255, 170, 185, 255))
            d.ellipse([c * .06, c * .20, c * .94, c * .94], fill=f)
            for k in (-1, 1):
                d.ellipse([c * (.5 + k * .20) - c * .06, c * .48, c * (.5 + k * .20) + c * .06, c * .62], fill=toi)
                d.ellipse([c * (.5 + k * .20) - c * .01, c * .50, c * (.5 + k * .20) + c * .035, c * .545], fill=(255, 255, 255, 255))
                d.arc([c * (.5 + k * .06) - c * .06, c * .66, c * (.5 + k * .06) + c * .06, c * .77], 0, 180, fill=toi, width=int(c * .022))
                for q in (-1, 1): d.line([(c * (.5 + k * .28), c * (.70 + q * .02)), (c * (.5 + k * .47), c * (.70 + q * .06))], fill=toi, width=int(c * .014))
            d.polygon([(c * .465, c * .65), (c * .535, c * .65), (c * .5, c * .695)], fill=(244, 114, 140, 255))
        for _ in range(int(14 * dt) + 2):
            z = rs.rand()
            roi(_hinh_hat(ve, (38 + 40 * z) * K, [(255, 200, 130), (245, 245, 245), (190, 190, 200), (255, 224, 178)][rs.randint(4)]), tron(giay * (.10 + .10 * z)), 26 * K, tron(giay / 3), .95, di_len=True)
    elif ma == 'dauchan':
        def ve(d, c, f):
            d.ellipse([c * .27, c * .46, c * .73, c * .90], fill=f)
            for x, y in ((.13, .36), (.35, .14), (.65, .14), (.87, .36)): d.ellipse([c * x - c * .105, c * y - c * .01, c * x + c * .105, c * y + c * .27], fill=f)
        for q in range(max(3, int(round(4 * dt)))):            # vài chú đi ngang màn hình, dấu chân hiện dần rồi mờ
            m = [(255, 255, 255), (255, 214, 165), (255, 183, 206)][q % 3]
            g, x0, y0 = rs.uniform(-.45, .45) + (math.pi if q % 2 else 0), (w * 1.05 if q % 2 else -w * .05), h * ((q + .5) / max(3, int(round(4 * dt)))) + rs.uniform(-20, 20) * K
            a8 = Image.fromarray((np.clip(_hinh_hat(ve, 34 * K, m), 0, 1) * 255).astype(np.uint8), 'RGBA').rotate(-90 - math.degrees(g), resample=Image.BICUBIC)
            sp, n_b = np.asarray(a8, np.float32) / 255.0, int(1.15 * w / (46 * K))
            for b in range(n_b):
                le = 13 * K * (1 if b % 2 else -1)
                x, y, st = x0 + b * 46 * K * math.cos(g) - le * math.sin(g), y0 + b * 46 * K * math.sin(g) * .6 + le * math.cos(g), (q * .27 + b / n_b * .72) % 1.0
                ds.append(lambda p, sp=sp, x=x, y=y, st=st: (sp, x, y, (lambda u: min(1.0, u * 40) * max(0.0, 1 - u / .42) ** .7 * .9)((p - st) % 1.0)))
    elif ma in ('buom', 'ca'):
        def hinh(m, co):
            out = []
            for g in range(24):
                im = Image.new('RGBA', (240, 240), m + (0,))
                from PIL import ImageDraw
                d = ImageDraw.Draw(im)
                toi = tuple(int(v * .45) for v in m) + (255,)
                if ma == 'buom':
                    e = .30 + .70 * abs(math.cos(g / 24.0 * 2 * math.pi))
                    for k in (-1, 1):
                        for cx, cy, rx, ry in ((.23, .34, .20, .23), (.18, .66, .14, .16)):
                            X = 120 + k * 240 * cx * e; R = 240 * rx * e
                            d.ellipse([X - R, 240 * (cy - ry), X + R, 240 * (cy + ry)], fill=m + (235,), outline=toi, width=7)
                            d.ellipse([X - R * .4, 240 * (cy - ry * .4), X + R * .4, 240 * (cy + ry * .4)], fill=(255, 255, 255, 190))
                        d.line([(120, 70), (120 + k * 26, 22)], fill=toi, width=5)
                    d.ellipse([111, 62, 129, 188], fill=toi)
                else:
                    q = math.sin(g / 24.0 * 2 * math.pi) * 26
                    d.polygon([(70, 120), (14, 74 + q), (26, 120 + q * .6), (14, 166 + q)], fill=m + (255,))
                    d.polygon([(110, 84), (150, 46), (168, 86)], fill=m + (255,))
                    d.ellipse([52, 74, 226, 166], fill=m + (255,))
                    for x in (110, 146): d.arc([x - 40, 76, x, 164], -70, 70, fill=(255, 255, 255, 210), width=9)
                    d.ellipse([186, 100, 206, 120], fill=(255, 255, 255, 255)); d.ellipse([193, 105, 203, 115], fill=(20, 20, 30, 255))
                a = np.asarray(im.resize((co, co), Image.LANCZOS), np.float32) / 255.0
                a = a.copy(); a[..., :3] *= a[..., 3:]
                out.append(a)
            return out
        mau = [(251, 146, 60), (96, 165, 250), (244, 114, 182), (250, 204, 21), (167, 139, 250)]
        for q in range(int((11 if ma == 'buom' else 13) * dt) + 2):
            co = int(rs.uniform(34, 70) * K); sp = hinh(mau[q % 5], co)
            if ma == 'ca' and q % 2: sp = [a[:, ::-1] for a in sp]
            x0, y0, p1, p2, k1, k2, vo = rs.rand(), rs.uniform(.08, .92) * h, rs.rand() * 6.28, rs.rand() * 6.28, tron(giay / 6), tron(giay / rs.uniform(2, 3.5)), tron(giay * (2.4 if ma == 'buom' else 1.6))
            huong = -1 if q % 2 else 1
            def f(p, sp=sp, x0=x0, y0=y0, p1=p1, p2=p2, k1=k1, k2=k2, vo=vo, huong=huong, co=co):
                s = sp[int(p * vo * 24 + p1 * 4) % 24]
                if ma == 'ca': return s, ((x0 + huong * p * k1) % 1.0) * (w + 2 * co) - co, y0 + 12 * K * math.sin(6.2832 * p * k2 + p2), .95
                return s, x0 * w + 110 * K * math.sin(6.2832 * p * k1 + p1), y0 + 60 * K * math.sin(6.2832 * p * k2 + p2), .95
            ds.append(f)
    elif _hat_moi(ma, w, h, dt, K, rs, giay, ds, roi, mem, tron, xoay_hinh): pass
    elif ma == 'saobang':
        for _ in range(max(2, int(giay * 1.1))):
            L = int(rs.uniform(130, 240) * K)
            yy, xx = np.mgrid[0:L // 2, 0:L].astype(np.float32)
            d = np.abs(yy - xx * .45 - 4) * .91
            a = np.clip(1.7 * K ** .5 * (xx / L) ** .6 - d, 0, 1) * (xx / L) ** 2 + .9 * np.exp(-((xx - L + 8) ** 2 + (yy - L * .45) ** 2) / (12 * K))
            sp = np.dstack([a, a, a, a]).clip(0, 1).astype(np.float32)
            x0, y0, st = rs.uniform(-.1, .7) * w, rs.uniform(0, .35) * h, rs.rand()
            dai = .7 / giay
            def f(p, sp=sp, x0=x0, y0=y0, st=st, dai=dai):
                q = ((p - st) % 1.0) / dai
                return sp, x0 + q * w * .45, y0 + q * w * .45 * .45, math.sin(math.pi * q) if q < 1 else 0.0
            ds.append(f)
    if ma in _VE_MOI:
        yield from _ve_thang_moi(ma, w, h, n, rs, K)
        return
    if ma in _HAT_VE_THANG:
        yield from _khung_ve_thang(ma, w, h, n, rs, K)
        return
    if ma in ('anhsang', 'suong'):            # mảng sáng mềm: tính ở cỡ rất nhỏ rồi phóng lên
        lw, lh = 64, max(8, int(64 * h / w))
        yy, xx = np.mgrid[0:lh, 0:lw].astype(np.float32)
        xx /= lw; yy /= lh
        ky0, kx0 = np.fft.fftfreq(lh)[:, None] * lh, np.fft.fftfreq(lw)[None, :] * lw
        loc = 1.0 / (1.0 + (kx0 ** 2 + (ky0 * 1.6) ** 2)) ** 1.05
        loc[0, 0] = 0
        may = [(q, np.fft.ifft2(q).real.std(), c) for q, c in ((np.fft.fft2(rs.randn(lh, lw)) * loc, 1), (np.fft.fft2(rs.randn(lh, lw)) * loc, -1))]
        for i in range(n):
            p = i / float(n) * 2 * math.pi
            if ma == 'anhsang':
                A, C = np.zeros((lh, lw), np.float32), np.zeros((lh, lw, 3), np.float32)
                for q, (m, cx, cy, r) in enumerate((((255, 120, 40), 0.0, .3, .42), ((255, 60, 90), 1.0, .75, .40), ((255, 200, 90), .15, 1.0, .34))):
                    a = np.exp(-(((xx - cx - .12 * math.sin(p + q * 2)) / r) ** 2 + ((yy - cy - .2 * math.cos(p + q)) / (r * 1.5)) ** 2)) * (.46 + .20 * math.sin(p * 2 + q * 2))
                    C += a[..., None] * np.array(m, np.float32); A += a
                C /= np.maximum(A, 1e-4)[..., None]
                a = np.clip(A, 0, .8)
            else:
                # nhiễu mây khép kín, trôi ngang hai lớp ngược chiều
                v = sum(np.fft.ifft2(pho * np.exp(-1j * p * kx0 * c)).real / lech for pho, lech, c in may)
                a = np.clip(.25 + .13 * v, 0, .72) * np.clip(yy * 1.3, .18, 1)
                C = np.full((lh, lw, 3), 235, np.float32)
            im = Image.fromarray(np.dstack([C, a * 255]).clip(0, 255).astype(np.uint8), 'RGBA')
            yield np.asarray(im.resize((w, h), Image.BICUBIC))
        return
    acc = np.empty((h, w, 4), np.float32)
    for i in range(n):
        acc[:] = 0
        for f in ds: _dan_hat(acc, *f(i / float(n)))
        a = acc[..., 3:]
        yield np.dstack([acc[..., :3] / np.maximum(a, 1e-4), a]).clip(0, 1).__mul__(255).astype(np.uint8)

def lop_hat(ma, w, h, fps, D):
    """File lớp hạt (nền trong suốt) lặp kín, độ dài chia hết video nền. Có bộ nhớ đệm nên chỉ vẽ 1 lần."""
    meo = HIEU_UNG_VIDEO[ma][1] == 'meo'
    sc = min(1.0, (240.0 if meo else (1920.0 if ma in _HAT_NET + _NET_MOI else 960.0)) / max(w, h))
    lw, lh = int(w * sc) // 2 * 2, int(h * sc) // 2 * 2
    n = max(10, int(round(_chu_ky(D, 6.0) * fps)))
    p = os.path.abspath(os.path.join(HIEU_UNG_DIR, f"{ma}_{lw}x{lh}_{fps}_{n}.mov"))
    with _HAT_LOCK:
        if os.path.exists(p): return p
        tam = p[:-4] + ".tam.mov"
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        pr = subprocess.Popen([FFMPEG_EXE, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24" if meo else "rgba", "-s", f"{lw}x{lh * 2 if meo else lh}", "-framerate", str(fps), "-i", "pipe:0",
                               "-c:v", "qtrle", "-pix_fmt", "rgb24" if meo else "argb", tam], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        try:
            for k in (_khung_meo if meo else _khung_hat)(ma, lw, lh, n): pr.stdin.write(k.tobytes())
        finally:
            pr.stdin.close(); pr.wait()
        if pr.returncode != 0: raise RuntimeError("không tạo được lớp hiệu ứng " + ma)
        os.replace(tam, p)
        return p

def them_hieu_ung(ds_ma, vao, idx, w, h, fps, D):
    """Nối các hiệu ứng (màu + hạt) vào filter_complex. Trả về (các dòng lọc, các input thêm, nhãn cuối). Hiệu ứng 'nhip' bỏ qua ở đây."""
    dong, inp, lb = [], [], vao
    ds = [m for m in (ds_ma or []) if m in HIEU_UNG_VIDEO]
    for q, ma in enumerate([m for m in ds if HIEU_UNG_VIDEO[m][1] in ('mau', 'meo')] + [m for m in ds if HIEU_UNG_VIDEO[m][1] == 'hat']):
        ra = f"hu{q}"
        if HIEU_UNG_VIDEO[ma][1] == 'mau':
            dong.append(_loc_mau(ma, lb, ra, w, h, fps, D))
        else:
            try: f = lop_hat(ma, w, h, fps, D)
            except Exception as e:
                print(f"⚠️ Bỏ qua hiệu ứng {HIEU_UNG_VIDEO[ma][0]}: {str(e)[:150]}"); continue
            inp.append((f, ["-stream_loop", "-1"]))
            if HIEU_UNG_VIDEO[ma][1] == 'meo':
                # bản đồ 8-bit: thu biên độ theo cỡ video để 1080p và 720p méo giống nhau
                bd = max(.05, min(1.0, min(w, h) * MEO_BIEN.get(ma, .030) / 120.0))
                dong.append(f"[{idx + len(inp) - 1}:v]scale={w}:{h * 2}:flags=bicubic,format=gbrp,lutrgb=r='128+(val-128)*{bd:.4f}':g='128+(val-128)*{bd:.4f}':b='128+(val-128)*{bd:.4f}',split[mx{q}][my{q}];"
                            f"[mx{q}]crop={w}:{h}:0:0[mx{q}c];[my{q}]crop={w}:{h}:0:{h}[my{q}c];[{lb}]format=gbrp[mb{q}];[mb{q}][mx{q}c][my{q}c]displace=edge=smear,trim=duration={D:.4f},format=yuv420p[{ra}]")
                lb = ra
                continue
            dong.append(f"[{idx + len(inp) - 1}:v]scale={w}:{h}:flags=bilinear,format=yuva420p[hat{q}];[{lb}][hat{q}]overlay=0:0:shortest=1[{ra}]")
        lb = ra
    return dong, inp, lb

def lop_nhip(ds_ma, an, so_khung, thu_muc, ten='nhip', khoang=None):
    """Ghi các lớp sáng theo nhịp ra file thô cực nhỏ (16x9 điểm/khung), ffmpeg tự phóng to. Trả về [(mã, file)]."""
    import numpy as np
    out = []
    v = an['nhip'][np.minimum(np.arange(so_khung), an['n'] - 1)]
    mo = np.ones(so_khung, np.float32)      # 0 = tắt, 1 = bật, có nửa giây chuyển dần
    if khoang:
        tg = np.arange(so_khung) / float(an['fps'])
        if khoang[0] is not None: mo *= np.clip((tg - khoang[0]) / .5, 0, 1)
        if khoang[1] is not None: mo *= np.clip((khoang[1] - tg) / .5, 0, 1)
        v = v * mo
    so_nhip = np.cumsum(np.r_[0, (np.diff(v) > .25).astype(int)])      # đếm nhịp để đổi màu
    yy, xx = np.mgrid[0:9, 0:16]
    ria = np.clip(np.maximum(np.abs(xx - 7.5) / 7.5, np.abs(yy - 4) / 4.0), 0, 1) ** 5
    for ma in [m for m in (ds_ma or []) if HIEU_UNG_VIDEO.get(m, ('', ''))[1] == 'nhip']:
        p = os.path.join(thu_muc, f"{ten}_{ma}.raw")
        with open(p, 'wb') as f:
            if ma == 'nhip_hon':
                f.write(np.repeat((np.clip(v, 0, 1) * 130).astype(np.uint8)[:, None], 16 * 9 * 3, 1).tobytes())
            else:
                for i0 in range(0, so_khung, 4096):
                    vv = v[i0:i0 + 4096]
                    k = np.empty((len(vv), 9, 16, 4), np.uint8)
                    if ma == 'nhip_mau':
                        mau5 = np.array([(255, 40, 120), (40, 140, 255), (255, 200, 30), (60, 230, 130), (170, 70, 255)], np.uint8)
                        k[..., :3] = mau5[so_nhip[i0:i0 + 4096] % 5][:, None, None]; k[..., 3] = (vv ** 1.2 * 115)[:, None, None]
                    elif ma in ('nhip_day', 'nhip_tam'):
                        g_ = np.clip((yy - 3) / 5.0, 0, 1) ** 2 if ma == 'nhip_day' else np.exp(-(((xx - 7.5) / 4.5) ** 2 + ((yy - 4) / 2.8) ** 2))
                        bang = np.array([[int(c * 255) for c in _hsv_rgb((.55 + q / 64.0 * .45) % 1, .75, 1)] for q in range(64)], np.uint8)
                        pha = np.abs(((np.arange(i0, i0 + len(vv)) / an['fps'] / 9.0)[:, None, None] + xx / 30.0) % 2.0 - 1)
                        k[..., :3] = bang[(pha * 63).astype(int)]; k[..., 3] = g_[None] * (20 + 205 * vv)[:, None, None]
                    elif ma == 'nhip_chop':
                        k[..., :3] = 255; k[..., 3] = (vv ** 1.5 * 95)[:, None, None]
                    else:
                        bang = np.array([[int(c * 255) for c in _hsv_rgb(q / 64.0, .85, 1)] for q in range(64)], np.uint8)
                        pha = ((np.arange(i0, i0 + len(vv)) / an['fps'] / 8.0)[:, None, None] + (xx + yy) / 40.0) % 1.0
                        k[..., :3] = bang[(pha * 64).astype(int) % 64]
                        k[..., 3] = ria[None] * (40 + 200 * vv)[:, None, None]
                    if khoang: k[..., 3] = k[..., 3] * mo[i0:i0 + len(vv)][:, None, None]
                    f.write(k.tobytes())
        out.append((ma, os.path.abspath(p)))
    return out

def loc_nhip(lop, vao, idx, w, h, fps):
    """Bộ lọc ffmpeg cho các lớp theo nhịp. Trả về (dòng lọc, tham số input, nhãn cuối)."""
    dong, inp, lb = [], [], vao
    for q, (ma, f) in enumerate(lop):
        ra, pf = f"nh{q}", ('yuv444p' if ma == 'nhip_hon' else 'rgba')
        inp += ["-f", "rawvideo", "-pix_fmt", pf, "-s", "16x9", "-framerate", str(fps), "-i", f]
        if ma == 'nhip_hon':
            dong.append(f"[{lb}]format=yuv420p,split[{ra}a][{ra}b];[{ra}b]scale={int(w * 1.10) // 2 * 2}:{int(h * 1.10) // 2 * 2}:flags=bilinear,crop={w}:{h}[{ra}c];"
                        f"[{idx + q}:v]scale={w}:{h}:flags=neighbor,format=yuv420p[{ra}m];[{ra}a][{ra}c][{ra}m]maskedmerge[{ra}]")
        else:
            dong.append(f"[{idx + q}:v]scale={w}:{h}:flags=bicubic,format=yuva420p[{ra}s];[{lb}][{ra}s]overlay=0:0:eof_action=pass[{ra}]")
        lb = ra
    return dong, inp, lb

def _khong_dau(t):
    """Chữ thường, bỏ dấu, bỏ khoảng trắng: gõ 'song nhac' hay 'sóng nhạc' đều tìm ra."""
    import unicodedata
    t = unicodedata.normalize('NFKD', (t or '').lower().replace('đ', 'd'))
    return re.sub(r'[^a-z0-9]+', '', t)

# =========================================================================
# NHÃN DÁN SUBSCRIBE: nút đăng ký động. Vẽ sẵn 1 đoạn ngắn (nền trong suốt) rồi cho hiện lại theo lịch -> rất nhẹ.
# =========================================================================
KIEU_SUB = {      # mã: (tên, tỉ lệ cao/rộng, cỡ mặc định % bề ngang, màu gốc)
    'sub_do': ('Nút đỏ bấm chuột', .34, 30, '#FF0033'), 'sub_chuong': ('Nút + chuông rung', .30, 36, '#FF0033'), 'sub_bo3': ('Like • Subscribe • Chuông', .26, 46, '#FF0033'),
    'sub_the': ('Thẻ kênh + nút', .26, 48, '#FF0033'), 'sub_trang': ('Thẻ trắng bo tròn', .24, 46, '#FF0033'), 'sub_neon': ('Neon phát sáng', .36, 34, '#FF2D95'),
    'sub_3d': ('Nút 3D nhấn xuống', .40, 30, '#FF0033'), 'sub_vang': ('Vàng kim lấp lánh', .32, 34, '#E0A526'), 'sub_tim': ('Dễ thương + trái tim', .50, 30, '#FF4D8D'),
    'sub_go': ('Gõ từng chữ', .28, 36, '#FF0033'), 'sub_phao': ('Bấm nổ pháo giấy', .62, 32, '#FF0033'), 'sub_bangron': ('Băng rôn trượt vào', .20, 48, '#FF0033'),
    'sub_mui': ('Mũi tên chỉ xuống', .60, 28, '#FF0033'), 'sub_chuonglon': ('Chuông lớn báo mới', 1.0, 14, '#FFC400'), 'sub_vong': ('Huy hiệu chữ xoay', 1.0, 18, '#FF0033'),
    'sub_glitch': ('Nhiễu glitch', .30, 36, '#FFFFFF'), 'sub_chamsong': ('Nút lan sóng', .50, 30, '#FF0033'), 'sub_cot': ('Cột Like - Share - Sub', 2.1, 9, '#FF0033'),
    'sub_game': ('Phong cách game', .36, 34, '#22C55E'), 'sub_kinh': ('Kính mờ trong suốt', .28, 36, '#FFFFFF'),
}
SUB_CHU = {'en': ('SUBSCRIBE', 'SUBSCRIBED'), 'vi': ('ĐĂNG KÝ', 'ĐÃ ĐĂNG KÝ')}
SUB_KHI = {'lap': 'Lặp lại đều đặn', 'dau': '1 lần ở đầu video', 'cuoi': '1 lần ở cuối video'}

SUB_ANH = {'logo': 'Giống Logo kênh', 'rieng': 'Ảnh riêng', 'chu': 'Chữ cái đầu của tên'}

def sub_mac_dinh():
    return {'kieu': None, 'mau': '', 'chu': 'en', 'kenh': '', 'co': 0, 'khi': 'lap', 'hien': 5, 'moi': 60, 'x': 50.0, 'y': 30.0, 'anh_kieu': 'logo', 'anh': ''}

def sub_co(v):
    return dict(v) if v and v.get('kieu') in KIEU_SUB else None

def _em(x): x = min(1.0, max(0.0, x)); return 1 - (1 - x) ** 3
def _bat(x):      # vọt quá rồi về (nảy nhẹ)
    x = min(1.0, max(0.0, x)); c = 1.9
    return 1 + (c + 1) * (x - 1) ** 3 + c * (x - 1) ** 2

def _anh_chuong(co, mau, goc=0.0):
    from PIL import Image, ImageDraw
    n = max(8, int(co)); Q = 3; N = n * Q
    im = Image.new('RGBA', (N, N), tuple(mau[:3]) + (0,)); d = ImageDraw.Draw(im)
    d.ellipse([N * .45, N * .03, N * .55, N * .15], fill=mau); d.pieslice([N * .24, N * .10, N * .76, N * .66], 180, 360, fill=mau); d.rectangle([N * .24, N * .37, N * .76, N * .62], fill=mau)
    d.polygon([(N * .24, N * .58), (N * .76, N * .58), (N * .90, N * .76), (N * .10, N * .76)], fill=mau); d.pieslice([N * .39, N * .70, N * .61, N * .92], 0, 180, fill=mau)
    if goc: im = im.rotate(goc, resample=Image.BICUBIC, center=(N / 2, N * .08))
    return im.resize((n, n), Image.LANCZOS)

def _ve_tay_like(d, x, y, s, mau):
    d.rounded_rectangle([x - s * .48, y - s * .06, x - s * .24, y + s * .42], radius=s * .05, fill=mau)
    d.polygon([(x - s * .17, y + s * .0), (x + s * .02, y - s * .46), (x + s * .14, y - s * .46), (x + s * .16, y - s * .30), (x + s * .09, y - s * .08), (x + s * .20, y)], fill=mau)
    d.rounded_rectangle([x - s * .17, y - s * .08, x + s * .46, y + s * .42], radius=s * .13, fill=mau)

def _ve_chia_se(d, x, y, s, mau):
    d.polygon([(x + s * .06, y - s * .40), (x + s * .48, y - s * .02), (x + s * .06, y + s * .34), (x + s * .06, y + s * .13), (x - s * .20, y + s * .16), (x - s * .46, y + s * .38), (x - s * .34, y + s * .02), (x - s * .10, y - s * .17), (x + s * .06, y - s * .19)], fill=mau)

def _ve_con_tro(d, x, y, s):
    p = [(0, 0), (0, .80), (.19, .63), (.32, .93), (.46, .87), (.33, .58), (.58, .57)]
    q = [(x + a * s, y + b * s) for a, b in p]
    d.polygon(q, fill=(255, 255, 255, 255)); d.line(q + q[:2], fill=(15, 15, 20, 255), width=max(2, int(s * .055)), joint='curve')

def ve_sub(cfg, W, H, t, D, logo=None, nho=None):
    """Vẽ 1 khung (t giây trong đoạn dài D giây) -> ảnh RGBA W x H."""
    from PIL import Image, ImageDraw, ImageFilter
    nho = {} if nho is None else nho
    kieu = cfg['kieu']; goc = KIEU_SUB[kieu][3]
    mau_h = cfg.get('mau') or goc; m = _rgb(mau_h) + (255,)
    sang = sum(m[:3]) > 560 or (m[1] > 170 and m[0] > 200)
    tr, den = (255, 255, 255, 255), (17, 17, 22, 255)
    chu_nut = den if sang else tr
    c1, c2 = SUB_CHU.get(cfg.get('chu'), SUB_CHU['en'])
    kenh = (cfg.get('kenh') or '').strip() or ('Tên kênh của bạn' if cfg.get('chu') == 'vi' else 'Your Channel')
    Q = 2; w, h = W * Q, H * Q
    im = Image.new('RGBA', (w, h), m[:3] + (0,)); d = ImageDraw.Draw(im)
    tv, tr_ra, tc = .55, .40, min(1.9, max(.9, D * .42))      # lúc vào, lúc ra, lúc bấm
    da = t >= tc; sau = t - tc                                  # đã bấm chưa, bao lâu rồi
    nhan = max(0.0, 1 - abs(sau) / .13)                         # độ lún của nút lúc bấm
    P = 2 * math.pi
    def chu(tx, x, y, co, f=tr, neo='mm', dam=True, rong=0, **kw):
        k = (tx, int(co), dam, int(rong))
        if k not in nho:
            co_ = int(co); ft = _font_song(co_, dam, tx)
            while rong and d.textlength(tx, font=ft) > rong and co_ > 10: co_ -= 2; ft = _font_song(co_, dam, tx)
            nho[k] = ft
        d.text((x, y), tx, font=nho[k], fill=f, anchor=neo, **kw)
    def hop(x0, y0, x1, y1, r, f=None, vien=None, dv=1):
        if x1 - x0 > 1 and y1 - y0 > 1: d.rounded_rectangle([x0, y0, x1, y1], radius=min(r, (x1 - x0) / 2, (y1 - y0) / 2), fill=f, outline=vien, width=max(1, int(dv)))
    def nut(x0, y0, x1, y1, r=None, f=None, co=None, f_chu=None, xam=True):
        """Nút subscribe: lún khi bấm, bấm xong đổi màu + đổi chữ."""
        k = 1 - .07 * nhan; cx, cy = (x0 + x1) / 2, (y0 + y1) / 2; a, b = (x1 - x0) / 2 * k, (y1 - y0) / 2 * k
        hop(cx - a, cy - b, cx + a, cy + b, (r if r is not None else b) * 1.0, ((70, 72, 82, 255) if (da and xam) else (f or m)))
        chu(c2 if da else c1, cx, cy, (co or (y1 - y0) * .44) * k, tr if (da and xam) else (f_chu or chu_nut), rong=(x1 - x0) * .84)
        return cx, cy
    def chuong(x, y, co, f, t0=0.0):
        u = t - t0
        g = 26 * math.sin(u * 26) * math.exp(-u * 2.2) if u > 0 else 0
        a = _anh_chuong(co, f, g); im.alpha_composite(a, (max(0, int(x - co / 2)), max(0, int(y - co / 2))))
    def con_tro(x, y, s):
        u = _em((t - .55) / max(.2, tc - .65)); roi = _em((t - tc - .35) / .4)
        if t > .5 and roi < 1: _ve_con_tro(d, x + (1 - u) * w * .30 + roi * w * .1, y + (1 - u) * h * .7 + nhan * s * .04 + roi * h * .9, s * (1 - .12 * nhan))
    def phu(ham):      # vẽ phần bán trong suốt lên lớp riêng rồi chồng lên (vẽ thẳng sẽ đục lỗ hình bên dưới)
        l = Image.new('RGBA', (w, h), (255, 255, 255, 0)); ham(ImageDraw.Draw(l)); im.alpha_composite(l)
    def vong_bam(x, y, R, f=tr):
        if 0 < sau < .5: r = R * _em(sau / .5); phu(lambda e: e.ellipse([x - r, y - r, x + r, y + r], outline=f[:3] + (int(220 * (1 - sau / .5)),), width=max(2, int(R * .07))))
    def bong(r=.02):      # bóng đổ mềm dưới toàn bộ hình
        nonlocal im, d
        n = im.resize((w // 4, h // 4), Image.BILINEAR).getchannel('A').filter(ImageFilter.GaussianBlur(h * r / 4)).resize((w, h), Image.BILINEAR).point(lambda v: int(v * .42))
        b = Image.new('RGBA', (w, h), (0, 0, 0, 0)); b.putalpha(n); g = Image.new('RGBA', (w, h), (0, 0, 0, 0)); g.paste(b, (0, int(h * .025))); im = Image.alpha_composite(g, im); d = ImageDraw.Draw(im)
    truot = None      # (dx, dy) trượt vào thay vì phóng to
    if kieu == 'sub_do':
        x, y = nut(w * .08, h * .18, w * .92, h * .78); bong(); vong_bam(w * .74, h * .55, h * .4); con_tro(w * .74, h * .52, h * .42)
    elif kieu == 'sub_chuong':
        nut(w * .03, h * .16, w * .73, h * .84, r=h * .12); hop(w * .77, h * .16, w * .97, h * .84, h * .12, (245, 245, 248, 255) if not da else m); chuong(w * .87, h * .49, int(h * .46), den if not da else chu_nut, tc + .15)
        bong(); vong_bam(w * .58, h * .6, h * .4); con_tro(w * .58, h * .56, h * .42)
    elif kieu == 'sub_bo3':
        t1, t3 = tc - .5, tc + .55
        l = t > t1; hop(w * .02, h * .16, w * .19, h * .84, h, (59, 130, 246, 255) if l else (245, 245, 248, 255)); s = h * .40 * (1 + .35 * max(0, 1 - abs(t - t1 - .08) / .16)); _ve_tay_like(d, w * .105, h * .5, s, tr if l else (70, 72, 82, 255))
        nut(w * .22, h * .16, w * .78, h * .84); b_ = t > t3; hop(w * .81, h * .16, w * .98, h * .84, h, (255, 196, 0, 255) if b_ else (245, 245, 248, 255)); chuong(w * .895, h * .49, int(h * .42), tr if b_ else (70, 72, 82, 255), t3); bong()
        ds = [(.35, .9, 1.5), (t1, .125, .55), (tc, .58, .58), (t3, .91, .55), (t3 + .5, 1.05, 1.5)]      # con trỏ đi lần lượt qua 3 nút
        for (a, xa, ya), (b, xb, yb) in zip(ds, ds[1:]):
            if a <= t < b: u = (3 * ((t - a) / (b - a)) ** 2 - 2 * ((t - a) / (b - a)) ** 3); _ve_con_tro(d, w * (xa + (xb - xa) * u), h * (ya + (yb - ya) * u), h * .42)
    elif kieu in ('sub_the', 'sub_trang'):
        toi = kieu == 'sub_the'; hop(2, h * .08, w - 2, h * .92, h * .16 if toi else h, (18, 19, 26, 240) if toi else (255, 255, 255, 250))
        R = h * .30; cx, cy = h * .52, h * .5; d.ellipse([cx - R * 1.10, cy - R * 1.10, cx + R * 1.10, cy + R * 1.10], fill=m)
        if logo is not None:
            kk = ('logo', int(R))
            if kk not in nho:
                a = logo.convert('RGBA'); q = min(a.size); a = a.crop(((a.width - q) // 2, (a.height - q) // 2, (a.width + q) // 2, (a.height + q) // 2)).resize((int(R * 2), int(R * 2)), Image.LANCZOS)
                che = Image.new('L', a.size, 0); ImageDraw.Draw(che).ellipse([0, 0, a.width - 1, a.height - 1], fill=255); n_ = Image.new('RGBA', a.size, (255, 255, 255, 255)); n_.alpha_composite(a); n_.putalpha(che); nho[kk] = n_
            im.alpha_composite(nho[kk], (int(cx - R), int(cy - R)))
        else: chu(kenh[0].upper(), cx, cy, R * 1.15, chu_nut)
        f1 = tr if toi else den; chu(kenh, h * 1.0, h * .39, h * .22, f1, 'lm', rong=w * .60 - h * 1.0); chu('Like  •  Share  •  Subscribe' if cfg.get('chu') != 'vi' else 'Thích  •  Chia sẻ  •  Đăng ký', h * 1.0, h * .64, h * .125, (160, 163, 175, 255) if toi else (110, 112, 122, 255), 'lm', dam=False, rong=w * .60 - h * 1.0)
        nut(w * .63, h * .28, w * .955, h * .72, co=h * .19); bong(); vong_bam(w * .86, h * .56, h * .35); con_tro(w * .86, h * .54, h * .40); truot = (-.35, 0)
    elif kieu == 'sub_neon':
        s_ = .72 + .28 * math.sin(t * 5); tat = t < .9 and (int(t * 18) % 3 == 0)
        lop = Image.new('RGBA', (w, h), m[:3] + (0,)); e = ImageDraw.Draw(lop); e.rounded_rectangle([w * .08, h * .20, w * .92, h * .80], radius=h * .30, outline=m, width=int(h * .035)); ft = _font_song(h * .25, True, c2 if da else c1); e.text((w / 2, h * .5), c2 if da else c1, font=ft, fill=m, anchor='mm')
        q = lop.resize((w // 4, h // 4), Image.BILINEAR).filter(ImageFilter.GaussianBlur(h * .045 / 4)).resize((w, h), Image.BILINEAR)
        for _ in range(2): im.alpha_composite(q)
        im.alpha_composite(lop); im.putalpha(im.getchannel('A').point(lambda v: int(v * ((.35 if tat else 1) * s_ + (0 if tat else .0)))))
        l2 = Image.new('RGBA', (w, h), (255, 255, 255, 0)); e = ImageDraw.Draw(l2); e.rounded_rectangle([w * .08 + h * .010, h * .21, w * .92 - h * .010, h * .79], radius=h * .29, outline=(255, 255, 255, 235), width=int(h * .012)); e.text((w / 2, h * .5), c2 if da else c1, font=ft, fill=(255, 255, 255, 245), anchor='mm')
        if not tat: im.alpha_composite(l2)
        d = ImageDraw.Draw(im); truot = (0, 0)
    elif kieu == 'sub_3d':
        ha = h * .13 * max(0.0, 1 - abs(sau - .05) / .16); toi_ = tuple(int(v * .55) for v in ((70, 72, 82) if da else m[:3])) + (255,); f = (92, 95, 108, 255) if da else m
        hop(w * .07, h * .25, w * .93, h * .90, h * .20, toi_); hop(w * .07, h * .10 + ha, w * .93, h * .74 + ha, h * .20, f); hop(w * .10, h * .13 + ha, w * .90, h * .34 + ha, h * .16, tuple(min(255, int(v + (255 - v) * .30)) for v in f[:3]) + (255,))
        chu(c2 if da else c1, w / 2, h * .42 + ha, h * .28, tr if da else chu_nut, rong=w * .74, stroke_width=int(h * .012), stroke_fill=toi_); bong(); con_tro(w * .74, h * .50 + ha * .6, h * .36)
    elif kieu == 'sub_vang':
        import numpy as np
        if 'nen' not in nho:
            g = _dai_mau(['#FFF3B0', mau_h, '#FFF8D6', mau_h, '#FFE88A'], np.broadcast_to(((np.arange(w)[None, :] + np.arange(h)[:, None] * .6) / (w + h * .6)), (h, w))); nho['nen'] = Image.fromarray(g).convert('RGBA')
        che = Image.new('L', (w, h), 0); ImageDraw.Draw(che).rounded_rectangle([w * .06, h * .16, w * .94, h * .84], radius=h * .34, fill=255); im.paste(nho['nen'], (0, 0), che); d = ImageDraw.Draw(im)
        hop(w * .075, h * .21, w * .925, h * .79, h * .3, (22, 18, 10, 255)); chu(c2 if da else c1, w / 2, h * .5, h * .30, (255, 226, 140, 255), rong=w * .74)
        u = ((t - .7) % 1.6) / .7
        if u < 1:
            b = Image.new('L', (w, h), 0); x = w * (-.2 + 1.4 * u); ImageDraw.Draw(b).polygon([(x, 0), (x + w * .09, 0), (x + w * .09 - h * .4, h), (x - h * .4, h)], fill=150); from PIL import ImageChops; lop = Image.new('RGBA', (w, h), (255, 255, 255, 255)); lop.putalpha(ImageChops.multiply(b, che)); im.alpha_composite(lop)
        bong()
        for q, (x, y) in enumerate(((.10, .2), (.90, .28), (.80, .82), (.22, .84))):
            s = h * .17 * max(0.0, math.sin(t * 4 + q * 1.7)); d.polygon([(w * x + s * r * math.cos(a * P / 8), h * y + s * r * math.sin(a * P / 8)) for a, r in enumerate((1, .18) * 4)], fill=tr) if s > 2 else None
    elif kieu == 'sub_tim':
        nut(w * .08, h * .34, w * .92, h * .80, xam=False); bong()
        for q in range(9):
            u = (t * .55 + q * .111) % 1.0 if t > tc else 0
            if u > 0 and sau > q * .08: s = h * (.10 + .07 * (q % 3)) * min(1, u * 5); d_ = int(235 * (1 - u)); phu(lambda e: _ve_icon(e, 'tim', w * (.10 + .80 * ((q * 37) % 90) / 90.0) + w * .02 * math.sin(u * 9 + q), h * (.52 - .48 * u), s, (255, 130, 170, d_) if q % 2 else (255, 60, 110, d_)))
        vong_bam(w * .72, h * .62, h * .3); con_tro(w * .72, h * .58, h * .30)
    elif kieu == 'sub_go':
        hop(w * .02, h * .12, w * .98, h * .88, h * .14, (15, 16, 22, 235)); hop(w * .02, h * .12, w * .045, h * .88, 2, m); n_ = int(max(0, t - .45) / .075); s_ = (c1 if n_ < len(c1) + 8 else c1)[:n_]
        ft = _font_song(h * .36, True, c1); L = d.textlength(c1, font=ft); x0 = (w - L) / 2 + w * .01; d.text((x0, h * .5), s_, font=ft, fill=tr, anchor='lm')
        if int(t * 2.4) % 2 == 0 or n_ < len(c1): x = x0 + d.textlength(s_, font=ft) + h * .03; d.rectangle([x, h * .31, x + h * .035, h * .69], fill=m)
        if n_ > len(c1) + 3: u = _em((n_ - len(c1) - 3) / 5.0); d.rectangle([x0, h * .74, x0 + L * u, h * .78], fill=m)
        bong()
    elif kieu == 'sub_phao':
        nut(w * .08, h * .36, w * .92, h * .70); bong(.012); con_tro(w * .70, h * .56, h * .24)
        if sau > 0:
            rs = random.Random(4); lg = Image.new('RGBA', (w, h), (255, 255, 255, 0)); e = ImageDraw.Draw(lg)
            for q in range(46):
                g, v, c = rs.uniform(0, P), rs.uniform(.35, 1.0), ['#FF4D8D', '#FFD400', '#4ADE80', '#22D3EE', '#A78BFA'][q % 5]; r = v * _em(sau / .9); x, y = w / 2 + w * .50 * r * math.cos(g), h * .5 + h * .50 * r * math.sin(g) + h * .16 * sau ** 2; a = 255 * max(0, 1 - sau / 1.6); s = h * .022; z = abs(math.cos(sau * 7 + q)); 
                if a > 4: e.polygon([(x - s, y - s * 1.6 * z), (x + s, y - s * 1.6 * z + s * .5), (x + s, y + s * 1.6 * z + s * .5), (x - s, y + s * 1.6 * z)], fill=_rgb(c) + (int(a),))
            im.alpha_composite(lg)
    elif kieu == 'sub_bangron':
        u = _em(t / .6); L = w * u; d.polygon([(0, h * .12), (L, h * .12), (max(0, L - h * .30), h * .88), (0, h * .88)], fill=m); u2 = _em((t - .18) / .6); L2 = w * .30 * u2; d.polygon([(0, h * .12), (L2, h * .12), (max(0, L2 - h * .30), h * .88), (0, h * .88)], fill=(18, 19, 26, 255))
        a = int(255 * _em((t - .5) / .3)); ch = _anh_chuong(int(h * .50), tr, 24 * math.sin(t * 22) * math.exp(-((t - .9) % 1.8) * 2.6) if t > .9 else 0); 
        if a > 250: im.alpha_composite(ch, (int(w * .085), int(h * .24)))
        chu(c1, w * .33, h * .37, h * .33, tuple(int(p + (q - p) * a / 255.0) for p, q in zip(m, chu_nut)), 'lm', rong=w * .58); chu(kenh if (cfg.get('kenh') or '').strip() else ('for more videos' if cfg.get('chu') != 'vi' else 'để xem thêm video mới'), w * .33, h * .68, h * .18, tuple(int(p + (q - p) * a * .88 / 255.0) for p, q in zip(m[:3], chu_nut)) + (255,), 'lm', dam=False, rong=w * .56); truot = (0, 0)
    elif kieu == 'sub_mui':
        for q in range(3): y = h * (.05 + q * .12) + h * .05 * math.sin(t * 7); a = int(255 * (.35 + .65 * max(0, math.sin(t * 7 - q * .9)))); d.line([(w * .42, y), (w * .5, y + h * .10), (w * .58, y)], fill=m[:3] + (a,), width=int(h * .035), joint='curve')
        nut(w * .06, h * .52, w * .94, h * .90); bong(.012); con_tro(w * .74, h * .74, h * .25)
    elif kieu == 'sub_chuonglon':
        for q in range(2):
            u = ((t - .5) * .8 + q * .5) % 1.0
            if t > .6: r = w * (.26 + .22 * u); d.ellipse([w / 2 - r, h / 2 - r, w / 2 + r, h / 2 + r], outline=m[:3] + (int(190 * (1 - u)),), width=int(w * .014))
        R = w * .30; d.ellipse([w / 2 - R, h / 2 - R, w / 2 + R, h / 2 + R], fill=m); u = (t - .6) % 1.7; a = _anh_chuong(int(w * .36), chu_nut, 24 * math.sin(u * 26) * math.exp(-u * 2.4) if t > .6 else 0); im.alpha_composite(a, (int(w * .32), int(h * .33))); bong(.012)
        s = w * .115 * _bat((t - tc) / .35) if da else 0
        if s > 3: d.ellipse([w * .70 - s, h * .28 - s, w * .70 + s, h * .28 + s], fill=(255, 30, 50, 255), outline=tr, width=int(w * .012)); chu('1', w * .70, h * .28, s * 1.25)
    elif kieu == 'sub_vong':
        R = w * .46; c = w / 2; d.ellipse([c - R, c - R, c + R, c + R], fill=(16, 17, 24, 240), outline=m, width=int(w * .014)); tx = (c1 + ' • ') * (2 if len(c1) > 8 else 3); ft = _font_song(w * .085, True, tx)
        for q, k in enumerate(tx):
            g = q / len(tx) * 360 + t * 42; n_ = int(w * .13); kk = ('v', k)
            if kk not in nho: a = Image.new('RGBA', (n_, n_), (255, 255, 255, 0)); ImageDraw.Draw(a).text((n_ / 2, n_ / 2), k, font=ft, fill=tr, anchor='mm'); nho[kk] = a
            a = nho[kk].rotate(-g, resample=Image.BICUBIC); im.alpha_composite(a, (int(c + R * .80 * math.sin(math.radians(g)) - n_ / 2), int(c - R * .80 * math.cos(math.radians(g)) - n_ / 2)))
        r = w * (.23 + .012 * math.sin(t * 6)) * (1 - .1 * nhan); d.ellipse([c - r, c - r, c + r, c + r], fill=m)
        if da: s = _bat(sau / .35); d.line([(c - r * .42 * s, c + r * .02), (c - r * .10 * s, c + r * .34 * s), (c + r * .46 * s, c - r * .32 * s)], fill=chu_nut, width=int(w * .035), joint='curve')
        else: chuong(c, c, int(w * .24), chu_nut, .6)
        bong(.008)
    elif kieu == 'sub_glitch':
        tx = c2 if da else c1; ft = _font_song(h * .42, True, tx); manh = 1 if (t % 1.3) < .28 or abs(sau) < .15 else .12; rs = random.Random(int(t * 15)); d.rectangle([w * .02, h * .16, w * .98, h * .84], fill=(10, 10, 14, 225))
        for dx, c in ((-.022, (0, 240, 255, 230)), (.022, (255, 0, 60, 230)), (0, m)): d.text((w / 2 + w * dx * manh * rs.uniform(.6, 1.6), h * .5 + h * .05 * manh * rs.uniform(-1, 1) * (dx != 0)), tx, font=ft, fill=c, anchor='mm')
        if manh == 1:
            for _ in range(5): y0 = int(rs.uniform(.16, .78) * h); bh = int(rs.uniform(.03, .10) * h); a = im.crop((0, y0, w, y0 + bh)); im.paste((0, 0, 0, 0), (0, y0, w, y0 + bh)); im.paste(a, (int(rs.uniform(-.05, .05) * w), y0))
            d = ImageDraw.Draw(im)
    elif kieu == 'sub_chamsong':
        for q in range(3):
            u = ((t - .4) * .75 + q / 3.0) % 1.0
            if t > .5: ex, ey = w * .36 + w * .13 * u, h * .20 + h * .28 * u; hop(w / 2 - ex, h / 2 - ey, w / 2 + ex, h / 2 + ey, h, None, m[:3] + (int(200 * (1 - u)),), h * .016)
        nut(w * .14, h * .30, w * .86, h * .70); bong(.012); con_tro(w * .70, h * .54, h * .30)
    elif kieu == 'sub_cot':
        for q in range(3):
            u = _bat((t - .12 * q) / .45); tb = tc - .45 + q * .45; on = t > tb; R = w * .40 * max(0.0, u) * (1 + .16 * max(0, 1 - abs(t - tb - .06) / .14)); cy = w * .42 + q * w * .63; f = [(59, 130, 246, 255), (16, 185, 129, 255), m][q] if on else (28, 30, 38, 235)
            if R < 3: continue
            R *= .80; d.ellipse([w / 2 - R, cy - R, w / 2 + R, cy + R], fill=f, outline=(255, 255, 255, 230), width=int(w * .022))
            if q == 0: _ve_tay_like(d, w / 2, cy, R * 1.0, tr)
            elif q == 1: _ve_chia_se(d, w / 2, cy, R * 1.0, tr)
            else: chuong(w / 2, cy, max(8, int(R * 1.1)), chu_nut if on else tr, tb)
        bong(.006); truot = (0, 0)
    elif kieu == 'sub_game':
        o = h * .045; ha = h * .09 if 0 <= sau < .16 else 0; f = (92, 95, 108, 255) if da else m; toi_ = tuple(int(v * .5) for v in f[:3]) + (255,)
        def khoi(x0, y0, x1, y1, f): d.rectangle([x0 + o, y0, x1 - o, y1], fill=f); d.rectangle([x0, y0 + o, x1, y1 - o], fill=f)
        khoi(w * .05, h * .12, w * .95, h * .92, den); khoi(w * .05 + o, h * .12 + o + ha, w * .95 - o, h * .92 - o, toi_); khoi(w * .05 + o, h * .12 + o + ha, w * .95 - o, h * .74 + ha, f); d.rectangle([w * .05 + o * 2.2, h * .12 + o * 1.8 + ha, w * .95 - o * 2.2, h * .12 + o * 2.7 + ha], fill=(255, 255, 255, 110))
        chu(c2 if da else c1, w / 2, h * .47 + ha, h * .28, tr, rong=w * .74, stroke_width=int(h * .03), stroke_fill=den)
        if 0 < sau < .9: chu('+1', w * .86, h * (.34 - .28 * _em(sau / .9)), h * .22, (255, 226, 70, int(255 * (1 - sau / .9) ** .5)), stroke_width=int(h * .02), stroke_fill=den)
    else:      # sub_kinh
        hop(w * .03, h * .14, w * .97, h * .86, h, m[:3] + (70,)); hop(w * .03, h * .14, w * .97, h * .86, h, None, (255, 255, 255, 215), h * .022); u = _em(sau / .5) if da else 0
        if u: che = Image.new('L', (w, h), 0); ImageDraw.Draw(che).rounded_rectangle([w * .03, h * .14, w * .97, h * .86], radius=h * .36, fill=235); che.paste(0, (int(w * (.03 + .94 * u)), 0, w, h)); im.paste((255, 255, 255, 235), (0, 0), che); d = ImageDraw.Draw(im)
        chuong(h * .55, h * .48, int(h * .38), den if u > .2 else tr, tc); chu(c2 if da else c1, w * .57, h * .5, h * .28, den if u > .5 else tr, rong=w * .66); bong(.015)
    im = im.reduce(2)
    # ---- vào / ra chung cho mọi kiểu
    vao, ra = min(1.0, t / tv), min(1.0, max(0.0, (D - t) / tr_ra))
    z, mo, dx, dy = 1.0, 1.0, 0.0, 0.0
    if truot is None: z *= .93 * max(.02, _bat(vao)); mo *= min(1, vao * 3)
    elif truot != (0, 0): dx, dy = truot[0] * W * (1 - _em(vao)), truot[1] * H * (1 - _em(vao)); mo *= min(1, vao * 2)
    if ra < 1: z *= .25 + .75 * _em(ra); mo *= ra
    if abs(z - 1) > .004 or dx or dy:
        n = im.resize((max(2, int(W * z)), max(2, int(H * z))), Image.BILINEAR); im = Image.new('RGBA', (W, H), m[:3] + (0,)); x0, y0 = int((W - n.width) / 2 + dx), int((H - n.height) / 2 + dy)
        im.paste(n, (x0, y0))
    if mo < .995: im.putalpha(im.getchannel('A').point(lambda v: int(v * mo)))
    return im

def sub_kich_thuoc(cfg, vw, vh):
    _, tl, rong, _ = KIEU_SUB[cfg['kieu']]
    co = float(cfg.get('co') or 0) or (rong if vw >= vh else min(86, rong * 1.8))
    sw = vw * max(4.0, min(100.0, co)) / 100.0; sh = sw * tl
    if sh > vh * .9: sw, sh = sw * vh * .9 / sh, vh * .9
    return max(24, int(sw) // 2 * 2), max(16, int(sh) // 2 * 2)

def chuan_bi_sub(cfg, vw, vh, fps, t0, t1, thu_muc, ten, file_logo='', mot_lan=False):
    """Vẽ sẵn đoạn subscribe + lịch hiện. Trả về dict cho loc_sub, hoặc None nếu video quá ngắn."""
    D = max(3.0, min(20.0, float(cfg.get('hien') or 5)))
    if t1 - t0 < D + .3: D = t1 - t0 - .3
    if D < 2.4: return None
    khi, buoc = cfg.get('khi', 'lap'), max(D + .5, float(cfg.get('moi') or 60))
    if mot_lan: moc = [t0 + .2]
    elif khi == 'cuoi': moc = [max(t0, t1 - D - 1.0)]
    else:
        a = min(t0 + 3.0, t1 - D - .1); moc = [a]
        while khi == 'lap' and moc[-1] + buoc + D < t1: moc.append(moc[-1] + buoc)
    sw, sh = sub_kich_thuoc(cfg, vw, vh); k = min(1.0, 900.0 / max(sw, sh)); W, H = max(16, int(sw * k) // 2 * 2), max(16, int(sh * k) // 2 * 2)
    kieu_anh = cfg.get('anh_kieu', 'logo')      # ảnh tròn trong thẻ: theo logo kênh / ảnh riêng / chỉ chữ cái đầu
    file_logo = cfg.get('anh') or '' if kieu_anh == 'rieng' else (file_logo if kieu_anh == 'logo' else '')
    logo = None
    if file_logo and os.path.exists(file_logo):
        try:
            from PIL import Image
            with Image.open(file_logo) as g: logo = g.convert('RGBA')
        except Exception: logo = None
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    f_clip = os.path.join(thu_muc, f"{ten}.mkv")
    pr = subprocess.Popen([FFMPEG_EXE, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{W}x{H}", "-framerate", str(fps), "-i", "pipe:0", "-pix_fmt", "yuva420p", "-c:v", "ffv1", "-level", "3", "-g", "1", f_clip],
                          stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    nho = {}
    try:
        for i in range(int(D * fps)): pr.stdin.write(ve_sub(cfg, W, H, i / float(fps), D, logo, nho).tobytes())
        pr.stdin.write(bytes(W * H * 4))      # khung cuối trong suốt, giữ tới lần hiện sau
    finally:
        pr.stdin.close(); pr.wait()
    if pr.returncode != 0: raise RuntimeError("không dựng được nhãn dán subscribe")
    ds = os.path.abspath(os.path.join(thu_muc, f"{ten}_ds.txt"))
    with open(ds, 'w', encoding='utf-8') as g:
        g.write("ffconcat version 1.0\n")
        for j, a in enumerate(moc): g.write(f"file '{os.path.basename(f_clip)}'\n" + (f"duration {moc[j + 1] - a:.6f}\n" if j + 1 < len(moc) else ''))
    return {'file': ds, 'a': moc[0], 'b': moc[-1] + D + .1, 'w': sw, 'h': sh, 'x': float(cfg.get('x', 50)), 'y': float(cfg.get('y', 30)), 'so': len(moc)}

def loc_sub(goi, vao, idx):
    inp = ["-threads", "1", "-f", "concat", "-safe", "0", "-i", goi['file']]
    return (f"[{idx}:v]setpts=PTS-STARTPTS+{goi['a']:.3f}/TB,scale={goi['w']}:{goi['h']}:flags=bicubic,format=yuva420p[sbk];[{vao}][sbk]overlay=x='main_w*{goi['x'] / 100:.4f}-overlay_w/2':y='main_h*{goi['y'] / 100:.4f}-overlay_h/2'"
            f":eof_action=repeat:enable='gte(t,{goi['a']:.3f})*lt(t,{goi['b']:.3f})'[sbo]"), inp, "sbo"

def _gop_nhac_gia(tong, fps):
    return nhac_gia(max(2, int(math.ceil(tong * fps)) + 2), fps)

def _run_ffmpeg_bom(cmd, flags, nguon, so_khung, cwd=None, timeout=180):
    """Chạy ffmpeg có bơm khung sóng nhạc qua stdin (dùng cho xem trước)."""
    pr = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=flags, cwd=cwd)
    t = threading.Thread(target=nguon.bom, args=(pr.stdin, so_khung), daemon=True)
    t.start()
    err = pr.stderr.read()
    rc = pr.wait(timeout=timeout)
    t.join(timeout=5)
    return rc, err

# ---------------------------- ẢNH ĐỘNG MINH HOẠ ----------------------------
def _canh_mau(so, w=176, h=99):
    """2 khung cảnh vẽ sẵn để minh hoạ hiệu ứng / chuyển tiếp."""
    import numpy as np
    from PIL import Image, ImageDraw
    Q = 3
    troi = _dai_mau([['#1E1B4B', '#BE185D', '#FDBA74'], ['#0C4A6E', '#0EA5E9', '#BAE6FD']][so], np.linspace(0, 1, h * Q))
    im = Image.fromarray(np.repeat(troi[:, None], w * Q, 1))
    d = ImageDraw.Draw(im)
    W, H = w * Q, h * Q
    if so == 0:
        d.ellipse([W * .60, H * .36, W * .76, H * .64], fill=(255, 237, 190))
        lop = [((88, 28, 92), .62, .16, 3.1), ((46, 16, 60), .80, .12, 5.3)]
    else:
        d.ellipse([W * .16, H * .14, W * .27, H * .34], fill=(255, 250, 220))
        lop = [((21, 128, 110), .64, .12, 4.2), ((6, 78, 59), .82, .08, 6.4)]
    for m, y, a, f in lop:
        d.polygon([(0, H)] + [(x, H * (y - a * abs(math.sin(x / W * f + so)) - a * .3 * math.sin(x / W * f * 3))) for x in range(0, W + Q, Q)] + [(W, H)], fill=m)
    return im.resize((w, h), Image.LANCZOS)

def _luu_anh_dong(ds, p, fps):
    ds[0].save(p, 'WEBP', save_all=True, append_images=ds[1:], duration=int(1000 / fps), loop=0, quality=70, method=2)

def tao_thumb_dong(loai, ma):
    """Ảnh động minh hoạ: loai = 'song' | 'hieu_ung' | 'chuyen'. Lưu đệm nên chỉ dựng 1 lần. Trả về (mã, url|None)."""
    from PIL import Image
    ten = f"dg{3 if loai == 'song' else 2}_{loai}_" + hashlib.md5(str(ma).encode('utf-8')).hexdigest()[:10] + ".webp"
    p, url = os.path.abspath(os.path.join(THUMB_DIR, ten)), '/rsp_preview/thumbs/' + ten
    if os.path.exists(p): return ma, url
    W, H, fps = 176, 99, 12
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        if loai == 'sub':
            tl, Q, D = KIEU_SUB[ma][1], 2, 4.6
            w = W * Q * .92
            if w * tl > H * Q * .92: w = H * Q * .92 / tl
            w, h_ = int(w) // 2 * 2, int(w * tl) // 2 * 2
            ds, nho = [], {}
            for i in range(int(D * fps)):
                k = ve_sub({'kieu': ma}, w, h_, i / float(fps), D, None, nho); nen = Image.new('RGB', (W * Q, H * Q), (51, 58, 72))
                nen.paste(k, ((W * Q - w) // 2, (H * Q - h_) // 2), k); ds.append(nen.resize((W, H), Image.LANCZOS))
        elif loai.startswith('vb_'):
            v = {**vb_mac_dinh(), 'chu': 'Văn bản', 'mau_chu': 'vangvien', 'co': 30, 'x': 50, 'y': 50, 'vao': 'khong', 'ra': 'khong'}
            tg = {'vb_mau': 1.0 / fps, 'vb_vao': 2.2, 'vb_lap': 4.3, 'vb_ra': 1.9}[loai]
            if loai == 'vb_mau': v['mau_chu'] = ma
            else: v[loai[3:]] = ma
            if loai == 'vb_lap': v['mau_chu'] = {'chopneon': 'neonhong', 'phatsang': 'neonxanh', 'sangquet': 'haivienxanh'}.get(ma, 'vangvien')
            tam = tempfile.mkdtemp(prefix='rsp_')
            try:
                lop = tao_van_ban([v], W * 2, H * 2, max(.5, tg), tam)
                for co_font in (True, False):
                    r = subprocess.run([FFMPEG_EXE, "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"color=c=0x333a48:s={W * 2}x{H * 2}:r={fps}", "-vf", _loc_van_ban(lop, co_font) + f",scale={W}:{H},format=rgb24", "-t", f"{tg + (.4 if loai == 'vb_ra' else 0):.3f}", "-f", "rawvideo", "-"],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags, cwd=tam, timeout=60)
                    if r.returncode == 0 and r.stdout: break
                c = W * H * 3
                ds = [Image.frombytes('RGB', (W, H), r.stdout[i * c:(i + 1) * c]) for i in range(len(r.stdout) // c)]
                if not ds: raise RuntimeError(r.stderr.decode(errors='ignore')[-200:])
            finally:
                shutil.rmtree(tam, ignore_errors=True)
        elif loai == 'song':
            s = KIEU_SONG[ma]
            n, Q = fps * 4, 2
            w = W * Q * .90
            if w * s['ti_le'] > H * Q * .90: w = H * Q * .90 / s['ti_le']
            v = VeSong({'kieu': ma}, w, nhac_gia(n, fps), [(0.0, 5.0, 'Song Title')])
            ds = []
            for i in range(n):
                nen = Image.new('RGB', (W * Q, H * Q), (51, 58, 72))
                k = Image.fromarray(v.khung(i).copy(), 'RGBA')
                nen.paste(k, ((W * Q - k.width) // 2, (H * Q - k.height) // 2), k)
                ds.append(nen.resize((W, H), Image.LANCZOS))
        else:
            tam = tempfile.mkdtemp(prefix='rsp_')
            try:
                a, b = os.path.join(tam, 'a.png'), os.path.join(tam, 'b.png')
                _canh_mau(0, 352, 198).save(a); _canh_mau(1, 352, 198).save(b)
                loc = lambda i: f"[{i}:v]fps={fps},format=yuv420p,setsar=1,settb=1/{fps}[v{i}]"
                inp = ["-loop", "1", "-framerate", str(fps), "-t", "3", "-i", a]
                tw, th = 352, 198
                if loai == 'chuyen':
                    inp += ["-loop", "1", "-framerate", str(fps), "-t", "3", "-i", b]
                    k = CHUYEN_TIEP.get(ma)
                    if k and (k == '*' or k in _xfade_ho_tro()):
                        k = 'circleopen' if k == '*' else k
                        fc = loc(0) + ";" + loc(1) + f";[v0][v1]xfade=transition={k}:duration=1:offset=0.7,trim=duration=2.4[o]"
                    elif ma in ('Tối thui', 'Chớp sáng'):
                        m = 'black' if ma == 'Tối thui' else 'white'
                        fc = loc(0) + ";" + loc(1) + f";[v0]trim=duration=1.2,fade=t=out:st=0.6:d=0.6:color={m}[x];[v1]trim=duration=1.2,fade=t=in:st=0:d=0.6:color={m}[y];[x][y]concat=n=2:v=1:a=0[o]"
                    elif ma == 'Cắt cái rụp':
                        fc = loc(0) + ";" + loc(1) + ";[v0]trim=duration=1.2[x];[v1]trim=duration=1.2[y];[x][y]concat=n=2:v=1:a=0[o]"
                    else: return ma, None
                else:
                    fc, D = loc(0), 3.0
                    if HIEU_UNG_VIDEO[ma][1] == 'nhip':
                        lop = lop_nhip([ma], nhac_gia(36, fps), 36, tam)
                        dong, them, lb = loc_nhip(lop, 'v0', 1, tw, th, fps)
                    else:
                        dong, ex, lb = them_hieu_ung([ma], 'v0', 1, tw, th, fps, D)
                        them = []
                        for f_, ar in ex: them += list(ar) + ["-i", f_]
                    inp += them
                    fc += ";" + ";".join(dong) + f";[{lb}]null[o]"
                r = subprocess.run([FFMPEG_EXE, "-v", "error", "-nostdin"] + inp + ["-filter_complex", fc, "-map", "[o]", "-t", "3", "-s", f"{W}x{H}", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags, timeout=90)
                c = W * H * 3
                ds = [Image.frombytes('RGB', (W, H), r.stdout[i * c:(i + 1) * c]) for i in range(len(r.stdout) // c)]
                if not ds: raise RuntimeError(r.stderr.decode(errors='ignore')[-200:])
            finally:
                shutil.rmtree(tam, ignore_errors=True)
        _luu_anh_dong(ds, p, fps)
        return ma, url
    except Exception as e:
        print(f"⚠️ Không dựng được ảnh minh hoạ '{ma}': {str(e)[:160]}")
        return ma, None

def lay_kich_thuoc_video(path):
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    try:
        r = subprocess.run([FFMPEG_EXE, "-i", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
        m = re.search(r"Video:.*?,\s*(\d{2,5})x(\d{2,5})", r.stderr.decode(errors='ignore'))
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return 0, 0

def tao_preview_loi(cfg, text, video_path=''):
    # Dựng clip xem thử ngắn: dùng ĐÚNG bộ tạo phụ đề + ffmpeg như khi render thật nên nhìn thế nào ra thế đó.
    # Trả về (True, đường_dẫn_mp4) hoặc (False, thông_báo_lỗi).
    import time as _t
    if not ffmpeg_co_loc_ass():
        return False, "Bản ffmpeg đang dùng không có bộ lọc 'ass' (libass) nên không dựng được lời."
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    pw, ph = 960, 540
    co_video = bool(video_path) and os.path.exists(video_path)
    if co_video:
        w0, h0 = lay_kich_thuoc_video(video_path)
        if w0 and h0:
            sc = min(1.0, 960.0 / max(w0, h0))
            pw, ph = max(2, int(w0 * sc) // 2 * 2), max(2, int(h0 * sc) // 2 * 2)
        else:
            co_video = False
    dong = [l.strip() for l in (text or '').splitlines() if l.strip()][:3]
    if not dong:
        dong = ["Em ơi đừng đi xa anh nhé", "Mình cùng nhau hát khúc ca này"]
    lines, t = [], 0.6
    for l in dong:
        toks = l.split()
        d = max(2.0, 0.42 * len(toks))
        lines.append(_chia_thoi_gian(toks, t, t + d))
        t += d + 0.6
    tong = min(14.0, t + 0.2)

    cfg2 = dict(cfg)
    cfg2['lech'] = 0
    os.makedirs(PREVIEW_DIR, exist_ok=True)
    for f in os.listdir(PREVIEW_DIR):
        if f.startswith('pv_'):
            try: os.remove(os.path.join(PREVIEW_DIR, f))
            except Exception: pass
    stamp = int(_t.time() * 1000)
    ass_name, out_name = f"pv_{stamp}.ass", f"pv_{stamp}.mp4"
    tao_ass(lines, cfg2, pw, ph, os.path.join(PREVIEW_DIR, ass_name))

    if co_video:
        src = ["-stream_loop", "-1", "-i", os.path.abspath(video_path)]
    else:
        src = ["-f", "lavfi", "-i", f"color=c=0x1e293b:s={pw}x{ph}:r=30"]
    fd = chon_fontsdir(cfg.get('font'))
    thu = [fd, ''] if fd else ['']
    loi = ''
    for dd in thu:
        vf = f"scale={pw}:{ph},setsar=1," + _vf_ass(ass_name, dd)
        cmd = ([FFMPEG_EXE, "-y", "-nostdin"] + src + ["-t", f"{tong:.2f}", "-vf", vf, "-an", "-pix_fmt", "yuv420p", "-r", "30",
               "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-movflags", "+faststart", out_name])
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags, cwd=os.path.abspath(PREVIEW_DIR))
        if r.returncode == 0 and os.path.exists(os.path.join(PREVIEW_DIR, out_name)):
            return True, os.path.join(PREVIEW_DIR, out_name)
        loi = r.stderr.decode(errors='ignore')[-300:]
    return False, "ffmpeg không dựng được bản xem thử: " + loi


def tao_preview_tong(cfg, text, video_path='', khung='', logo='', logo_pos='tr', logo_size=12, bo_cuc=None, tag='pv', cfg_song=None, hieu_ung_video=None, nhac='', van_ban=None, cfg_sub=None):
    """Dựng bản XEM TRƯỚC TỔNG HỢP đúng như khi render: video nền + khung PNG + logo (+ lời nếu bật).
    Không bật lời -> ảnh tĩnh (rất nhanh). Có lời -> clip ngắn tự lặp.
    Trả về (True, đường_dẫn, 'img'|'video') hoặc (False, thông_báo_lỗi, '')."""
    import time as _t
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    pw, ph = 800, 450
    co_video = bool(video_path) and os.path.exists(video_path)
    if co_video:
        w0, h0 = lay_kich_thuoc_video(video_path)
        if w0 and h0:
            sc = min(1.0, 800.0 / max(w0, h0))
            pw, ph = max(2, int(w0 * sc) // 2 * 2), max(2, int(h0 * sc) // 2 * 2)
        else:
            co_video = False
    ds_khung_xem = [f for f in khung['ds'] if os.path.exists(f)][:8] if isinstance(khung, dict) else []
    doi_xem = {k: khung.get(k) for k in ('doi', 'tg_doi')} if isinstance(khung, dict) else {}
    if len(ds_khung_xem) == 1: khung, ds_khung_xem = ds_khung_xem[0], []
    khung_ok = khung if (isinstance(khung, str) and khung and os.path.exists(khung)) else ''
    logo_ok = logo if (logo and os.path.exists(logo)) else ''
    co_loi = bool(cfg)
    co_song = bool(cfg_song and cfg_song.get('kieu') in KIEU_SONG)
    ds_hu = [m for m in (hieu_ung_video or []) if m in HIEU_UNG_VIDEO]
    ds_vb = vb_co_chu(van_ban)
    dong_video = co_loi or co_song or bool(ds_hu) or bool(ds_vb) or bool(ds_khung_xem) or bool(sub_co(cfg_sub))      # có thứ chuyển động -> dựng clip ngắn thay vì ảnh tĩnh
    if (co_loi or ds_vb) and not ffmpeg_co_loc_ass():
        return False, "Bản ffmpeg đang dùng không có bộ lọc 'ass' (libass) nên không dựng được lời / văn bản.", ''

    os.makedirs(PREVIEW_DIR, exist_ok=True)
    for f in os.listdir(PREVIEW_DIR):
        if f.startswith(tag + '_'):
            try: os.remove(os.path.join(PREVIEW_DIR, f))
            except Exception: pass
    stamp = int(_t.time() * 1000)
    ass_name = f"{tag}_{stamp}.ass"
    out_name = f"{tag}_{stamp}.mp4" if dong_video else f"{tag}_{stamp}.jpg"

    tong = max(6.0, 2.2 * len(ds_khung_xem), min(20.0, float(cfg_sub.get('hien') or 5)) + 1.0 if sub_co(cfg_sub) else 0)
    if co_loi:
        dong = [l.strip() for l in (text or '').splitlines() if l.strip()][:3]
        if not dong:
            dong = ["Em ơi đừng đi xa anh nhé", "Mình cùng nhau hát khúc ca này"]
        lines, t = [], 0.5
        for l in dong:
            toks = l.split()
            d = max(2.0, 0.42 * len(toks))
            lines.append(_chia_thoi_gian(toks, t, t + d))
            t += d + 0.15
        tong = max(tong if sub_co(cfg_sub) else 0, min(14.0, max(4.0, t + 0.9)))
        cfg2 = dict(cfg); cfg2['lech'] = 0
        tao_ass(lines, cfg2, pw, ph, os.path.join(PREVIEW_DIR, ass_name))

    if co_video:
        inputs = ["-stream_loop", "-1", "-i", os.path.abspath(video_path)]
    else:
        inputs = ["-f", "lavfi", "-i", f"color=c=0x1e293b:s={pw}x{ph}:r=30"]
    fc = f"[0:v]scale={pw}:{ph},setsar=1,format=yuv420p[b0]"
    label, idx = "b0", 1
    fps_pv = 30
    if ds_hu:
        dong, ex, label = them_hieu_ung(ds_hu, label, idx, pw, ph, fps_pv, tong)
        if dong: fc += ";" + ";".join(dong)
        for f_, ar in ex: inputs += list(ar) + ["-i", f_]
        idx += len(ex)
    if ds_khung_xem:
        tt_k = chuan_bi_khung({'kieu': 'deu', 'ds': ds_khung_xem, **doi_xem}, 0.0, tong, pw, ph, bo_cuc, os.path.abspath(PREVIEW_DIR), f"{tag}_{stamp}_k")
        dong, ex, so_vao, label = loc_khung_lich(tt_k, label, idx)
        if dong: fc += ";" + ";".join(dong)
        inputs += ex; idx += so_vao
    if khung_ok:
        fc += ";" + _frame_filter(idx, pw, ph, label, "b1", bo_cuc)
        inputs += ["-loop", "1", "-i", os.path.abspath(khung_ok)]
        label, idx = "b1", idx + 1
    if logo_ok:
        fc += ";" + _logo_filter(idx, pw, label, "b2", logo_pos, logo_size, bo_cuc)
        inputs += ["-loop", "1", "-i", os.path.abspath(logo_ok)]
        label, idx = "b2", idx + 1

    # Sóng nhạc + hiệu ứng theo nhịp: dùng nhạc thật (đoạn giữa bài đầu tiên), chưa có nhạc thì giả lập
    nguon, so_khung = None, int(math.ceil(tong * fps_pv)) + 2
    ds_nhip = [m for m in ds_hu if HIEU_UNG_VIDEO[m][1] == 'nhip']
    vb_lop, vb_nhip = [], any(v.get('lap') == 'dapnhip' for v in ds_vb)
    an, ds_bai = None, None
    if co_song or ds_nhip or vb_nhip:
        if nhac and os.path.exists(nhac):
            try:
                dd = get_video_duration(nhac)
                bd = dd * .35 if dd > tong * 2 else 0.0
                an = phan_tich_nhac(nhac, fps_pv, bd, tong + .2)
                ds_bai = [(-bd, dd, _ten_bai_dep(nhac))]
            except Exception: an = None
        an = an or _gop_nhac_gia(tong, fps_pv)
        if ds_nhip:
            lop = lop_nhip(ds_nhip, an, so_khung, os.path.abspath(PREVIEW_DIR), f"{tag}_{stamp}")
            dong, ex, label = loc_nhip(lop, label, idx, pw, ph, fps_pv)
            fc += ";" + ";".join(dong); inputs += ex; idx += len(lop)
        if co_song:
            nguon = NguonSong(cfg_song, pw, ph, an, ds_bai)
            inputs += nguon.dau_vao()
            fc += ";" + nguon.bo_loc(idx, label, "sng"); label, idx = "sng", idx + 1
    if sub_co(cfg_sub):
        goi_s = chuan_bi_sub(cfg_sub, pw, ph, fps_pv, 0.0, tong, os.path.abspath(PREVIEW_DIR), f"{tag}_{stamp}_s", logo, mot_lan=True)
        if goi_s: d_s, ex, label = loc_sub(goi_s, label, idx); fc += ";" + d_s; inputs += ex; idx += 1

    if ds_vb:       # bản xem trước ngắn: luôn cho thấy đủ lúc vào - đang hiện - lúc ra
        ds_xem = [{**v, 'khi': 'suot'} if v.get('khi', 'suot') == 'suot' else {**v, 'khi': 'dau', 'hien': min(float(v.get('hien') or 6), tong - .6)} for v in ds_vb]
        vb_lop = tao_van_ban(ds_xem, pw, ph, tong - .25, os.path.abspath(PREVIEW_DIR), [(0.0, tong, _ten_bai_dep(nhac) if nhac else 'Tên bài hát')], an, f"{tag}_{stamp}_vb")
    fd = chon_fontsdir(cfg.get('font')) if co_loi else ''
    co_fd = bool(fd) or any(chon_fontsdir(f) for _, f in vb_lop)
    thu = [fd, None] if co_fd else [fd]
    loi = ''
    for dd in thu:
        chuoi = ([_loc_van_ban(vb_lop, dd is not None)] if vb_lop else []) + ([_vf_ass(ass_name, dd or '')] if co_loi else [])
        fc2 = fc + f";[{label}]{','.join(chuoi) or 'null'}[outv]"
        cmd = [FFMPEG_EXE, "-y"] + ([] if nguon else ["-nostdin"]) + inputs + ["-filter_complex", fc2, "-map", "[outv]"]
        if dong_video:
            cmd += ["-t", f"{tong:.2f}", "-an", "-pix_fmt", "yuv420p", "-r", "30", "-c:v", "libx264",
                    "-preset", "ultrafast", "-crf", "23", "-movflags", "+faststart", out_name]
        else:
            cmd += ["-frames:v", "1", "-q:v", "3", out_name]
        try:
            if nguon:
                rc, err = _run_ffmpeg_bom(cmd, flags, nguon, so_khung, os.path.abspath(PREVIEW_DIR))
            else:
                r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags, cwd=os.path.abspath(PREVIEW_DIR))
                rc, err = r.returncode, r.stderr
        except Exception as e:
            loi = str(e)[:300]; continue
        if rc == 0 and os.path.exists(os.path.join(PREVIEW_DIR, out_name)):
            return True, os.path.join(PREVIEW_DIR, out_name), ('video' if dong_video else 'img')
        loi = err.decode(errors='ignore')[-300:]
    return False, "ffmpeg không dựng được bản xem trước: " + loi, ''


def tao_thumb_mot(ten, p, ds_font):
    # Ảnh minh hoạ 1 kiểu chữ (chữ "Hôm nay" đang hát dở), lưu cache theo nội dung kiểu nên chỉ dựng 1 lần.
    import hashlib as _h, json as _j
    cfg = dict(p)
    if cfg.get('font') not in ds_font:
        cfg['font'] = 'Arial'
    nhieu = cfg.get('bo_cuc', 'cau') != 'cau'
    cfg.update(co_chu=15.0 if nhieu else 18.0, vi_tri='giua', lech=0, _v=4, max_rong=94)
    key = _h.md5(_j.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]
    tdir = os.path.abspath(os.path.join(PREVIEW_DIR, 'thumbs'))
    os.makedirs(tdir, exist_ok=True)
    png, ass = f"th_{key}.png", f"th_{key}.ass"
    url = '/rsp_preview/thumbs/' + png
    if os.path.exists(os.path.join(tdir, png)):
        return ten, url
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    tss = 2.75 if nhieu else 0.62
    mau = [[[0.2, 1.0, 'Hôm'], [1.0, 2.2, 'nay']]]
    if cfg.get('giong', 'khong') != 'khong': mau = [[[0.0, .3, 'Hôm'], [.3, .5, 'nay'], [1.4, 2.0, 'nhớ'], [2.0, 2.4, 'em']]]
    if nhieu: mau = [[[.2, 1, 'Ngày'], [1, 1.9, 'mưa'], [1.9, 2, 'rơi']], [[2, 2.3, 'Hôm'], [2.3, 2.6, 'nay'], [3.2, 3.6, 'nhớ'], [3.6, 4, 'em']], [[4.1, 5, 'Nhớ'], [5, 5.5, 'nhiều'], [5.5, 6, 'lắm']]]
    tao_ass(mau, cfg, 240, 135, os.path.join(tdir, ass))
    fd = chon_fontsdir(cfg.get('font'))
    for dd in ([fd, ''] if fd else ['']):
        cmd = [FFMPEG_EXE, "-y", "-nostdin", "-f", "lavfi", "-i", "color=c=0x0f172a:s=240x135:r=20",
               "-vf", _vf_ass(ass, dd), "-ss", str(tss), "-frames:v", "1", png]
        try:
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags, cwd=tdir)
        except Exception:
            continue
        if r.returncode == 0 and os.path.exists(os.path.join(tdir, png)):
            try: os.remove(os.path.join(tdir, ass))
            except Exception: pass
            return ten, url
    return ten, None

def tao_tat_ca_thumb(presets, ds_font):
    if not ffmpeg_co_loc_ass():
        return {}
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for ten, url in ex.map(lambda kv: tao_thumb_mot(kv[0], kv[1], ds_font), list(presets.items())):
            if url:
                out[ten] = url
    return out


def _chuan_hoa_ten_bai(path):
    """Tên bài để so khớp: bỏ đuôi file, bỏ dấu, bỏ ký tự lạ, chữ thường."""
    import unicodedata
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = unicodedata.normalize('NFKD', stem.replace('đ', 'd').replace('Đ', 'D'))
    stem = ''.join(c for c in stem if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', '', stem.lower())

def ghep_thu_tu_chuan(ds_chuan, ds_uu_tien):
    """Sắp Nhạc Ưu Tiên theo ĐÚNG thứ tự các bài trùng tên trong Nhạc Chuẩn.
    Trả về (danh_sach_da_sap, {bai_uu_tien: bai_chuan_tuong_ung}).
    Bài Ưu Tiên không trùng bài nào trong Chuẩn được đặt cuối (giữ thứ tự cũ)."""
    import difflib
    con_lai = list(ds_uu_tien)
    ket_qua, khop = [], {}
    for p_chuan in ds_chuan:
        if not con_lai: break
        ten_c = _chuan_hoa_ten_bai(p_chuan)
        if not ten_c: continue
        chon = None
        for p in con_lai:                       # 1) trùng tên tuyệt đối
            if _chuan_hoa_ten_bai(p) == ten_c: chon = p; break
        if chon is None:                        # 2) tên gần giống (vd: thêm "(v2)", "- Suno")
            tot_nhat, diem_max = None, 0.0
            for p in con_lai:
                ten_u = _chuan_hoa_ten_bai(p)
                if not ten_u: continue
                diem = difflib.SequenceMatcher(None, ten_c, ten_u).ratio()
                if diem > diem_max: tot_nhat, diem_max = p, diem
            if tot_nhat is not None and diem_max >= 0.8: chon = tot_nhat
        if chon is not None:
            ket_qua.append(chon); con_lai.remove(chon); khop[chon] = p_chuan
    return ket_qua + con_lai, khop

def sap_theo_thu_tu_chuan(ds_chuan, ds_uu_tien):
    return ghep_thu_tu_chuan(ds_chuan, ds_uu_tien)[0]

# bài Chuẩn -> thư mục gốc đã chọn (để trộn đều các thư mục Chuẩn với nhau)
CHUAN_NHOM = {}

def chon_mot_thu_muc_chuan(ds_chuan, idx=0):
    """Mỗi list nhạc chỉ lấy ĐÚNG 1 thư mục Nhạc Chuẩn (không trộn các thư mục với nhau).
    idx = thứ tự thư mục theo lúc thêm (0 = thư mục đầu); vượt số thư mục thì xoay vòng về đầu."""
    nhom, thu_tu = {}, []
    for p in (ds_chuan or []):
        k = CHUAN_NHOM.get(p, '')
        if k not in nhom: nhom[k] = []; thu_tu.append(k)
        nhom[k].append(p)
    if not thu_tu: return []
    return list(nhom[thu_tu[idx % len(thu_tu)]])

def tao_thu_tu_nhac(ds_chuan, ds_hay, ds_thuong):
    """Tạo thứ tự phát: Chuẩn (chỉ 1 thư mục, xáo) -> Ưu Tiên (theo thứ tự Chuẩn) -> Phụ (xáo).
    Dùng chung cho cả lúc render lẫn cửa sổ xem trước."""
    hay, thuong = list(ds_hay or []), list(ds_thuong or [])
    chuan = chon_mot_thu_muc_chuan(ds_chuan)
    random.shuffle(chuan); random.shuffle(thuong)
    if hay:
        if chuan: hay = sap_theo_thu_tu_chuan(chuan, hay)
        else: random.shuffle(hay)
    return chuan, hay, thuong

def fmt_mmss(total):
    h, rest = divmod(int(total), 3600)
    m, sec = divmod(rest, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"

def render_du_an_cach_ly(ten_file_xuat, ds_video, ds_nhac_hay, ds_nhac_thuong, ds_nhac_suno, file_intro, file_outro, target_seconds, output_dir, hieu_ung, tg_hieu_ung, v_speed, che_do_nhac, chat_luong, update_status_func=None, index=0, file_khung="", che_do_video="gop", cfg_loi=None, ds_nhac_chuan=None, file_logo="", logo_pos="tr", logo_size=12, bo_cuc=None, cfg_song=None, hieu_ung_video=None, van_ban=None, khung_lich=None, cfg_sub=None):
    project_temp = None
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        safe_name = "".join([c for c in ten_file_xuat if c.isalpha() or c.isdigit() or c==' ' or c=='_']).rstrip()
        if not safe_name: safe_name = f"Video_Render_{index}"

        tg_dau = time.time()
        print(f"🚀 [DỰ ÁN {safe_name}] Bắt đầu xử lý (luồng #{index+1})...")

        project_temp = os.path.join(TEMP_DIR, f"temp_{safe_name}_{index}")
        os.makedirs(project_temp, exist_ok=True)

        F_PHOI      = os.path.join(project_temp, "phoi.mp4")
        F_INTRO_TAM = os.path.join(project_temp, "intro.mp4")
        F_OUTRO_TAM = os.path.join(project_temp, "outro.mp4")
        F_NHAC_TAM  = os.path.join(project_temp, "audio.wav")
        F_LOOP      = os.path.join(project_temp, "loop.txt")
        F_ASS       = os.path.join(project_temp, "lyrics.ass")

        # Lời chạy theo nhạc (lyric): cần bộ lọc 'ass' của ffmpeg
        co_loi = bool(cfg_loi and cfg_loi.get('bat'))
        co_loi_yeu_cau, ly_do_khong_loi = co_loi, ""
        _LOI_LY_DO['v'] = ""
        if co_loi and not ffmpeg_co_loc_ass():
            ly_do_khong_loi = "ffmpeg thiếu bộ lọc ass"
            print(f"⚠️ [DỰ ÁN {safe_name}] Bản ffmpeg đang dùng không có bộ lọc 'ass' (libass) -> bỏ qua lời chạy theo nhạc.")
            co_loi = False
        loi_ok = False
        co_song = bool(cfg_song and cfg_song.get('kieu') in KIEU_SONG)
        ds_nhip = [m for m in (hieu_ung_video or []) if HIEU_UNG_VIDEO.get(m, ('', ''))[1] == 'nhip']
        ds_vb = vb_co_chu(van_ban)
        if ds_vb and not ffmpeg_co_loc_ass():
            print(f"⚠️ [DỰ ÁN {safe_name}] Bản ffmpeg đang dùng không có bộ lọc 'ass' -> bỏ qua văn bản."); ds_vb = []
        co_lop_nhac = co_song or bool(ds_nhip) or bool(ds_vb) or bool(khung_trong_lich(khung_lich)) or bool(sub_co(cfg_sub))      # sóng nhạc / hiệu ứng theo nhịp: phải dựng lại toàn bộ video ở bước cuối
        def _map(p):
            # Có lời / sóng nhạc: chừa 2-12% cho bước tạo lời và 50-99% cho bước dựng lại video cuối (rất tốn thời gian)
            return (12 + (p - 5) * 38.0 / 87.0) if (co_loi or co_lop_nhac) else p

        if update_status_func: update_status_func(index, "Đang ghép Audio", "blue-400", 0)

        if not ds_video or (not ds_nhac_hay and not ds_nhac_chuan and not ds_nhac_thuong and not ds_nhac_suno):
            raise Exception("Thiếu Video Nền hoặc Nhạc!")

        # -------------- XỬ LÝ ÂM THANH --------------
        ds_audio_chon = []
        tong_thoi_gian_nhac = 0
        ds_nhac_hay_goc = ds_nhac_hay.copy() if ds_nhac_hay else []
        ds_nhac_chuan_goc = ds_nhac_chuan.copy() if ds_nhac_chuan else []
        ds_nhac_thuong_goc = ds_nhac_thuong.copy() if ds_nhac_thuong else []
        ds_nhac_suno_goc = ds_nhac_suno.copy() if ds_nhac_suno else []
        loi_nhac = []

        # Nhạc Chuẩn phát trước; Nhạc Ưu Tiên đi theo đúng thứ tự các bài trùng tên bên Chuẩn
        ds_nhac_chuan_goc, ds_nhac_hay_goc, ds_nhac_thuong_goc = tao_thu_tu_nhac(ds_nhac_chuan_goc, ds_nhac_hay_goc, ds_nhac_thuong_goc)
        danh_sach_tong = ds_nhac_chuan_goc + ds_nhac_hay_goc + ds_nhac_thuong_goc

        def try_add_audio(song_path):
            nonlocal tong_thoi_gian_nhac
            if not os.path.exists(song_path):
                return False
            dur = get_video_duration(song_path)
            if dur <= 0:
                return False
            ds_audio_chon.append(song_path)
            tong_thoi_gian_nhac += dur
            return True

        if target_seconds > 0:
            if 'Không lặp' in che_do_nhac:
                # 1. Chạy hết nhạc Chuẩn, nhạc Ưu Tiên (theo thứ tự Chuẩn) và nhạc Phụ
                for song_path in danh_sach_tong:
                    if not try_add_audio(song_path): loi_nhac.append(os.path.basename(song_path))
                    if tong_thoi_gian_nhac >= target_seconds: break

                # 2. Nếu vẫn thiếu thời lượng, đắp bù bằng Nhạc Suno
                if tong_thoi_gian_nhac < target_seconds and ds_nhac_suno_goc:
                    random.shuffle(ds_nhac_suno_goc)
                    for song_path in ds_nhac_suno_goc:
                        if not try_add_audio(song_path): loi_nhac.append(os.path.basename(song_path))
                        if tong_thoi_gian_nhac >= target_seconds: break
            else:
                # Chế độ Lặp Vô Tận (Chỉ lặp Nhạc Chuẩn + Ưu Tiên + Phụ)
                while tong_thoi_gian_nhac < target_seconds:
                    added_any = False
                    for song_path in danh_sach_tong:
                        if try_add_audio(song_path):
                            added_any = True
                            if tong_thoi_gian_nhac >= target_seconds: break
                        else:
                            if not ds_audio_chon and not added_any:
                                loi_nhac.append(os.path.basename(song_path))
                    if not added_any: break
        else:
            for song_path in danh_sach_tong:
                if not try_add_audio(song_path): loi_nhac.append(os.path.basename(song_path))

        if loi_nhac:
            msg = f"{loi_nhac[0]}" if len(loi_nhac) == 1 else f"{loi_nhac[0]} và {len(loi_nhac) - 1} bài khác"
            print(f"⚠️ [DỰ ÁN {safe_name}] Bỏ qua {len(loi_nhac)} bài nhạc hỏng: {msg}")

        if not ds_audio_chon:
            raise Exception("Lỗi Nhạc: Tất cả file MP3 đều bị hỏng hoặc trống!")

        so_bai_nhac = len(ds_audio_chon)
        build_audio_track(ds_audio_chon, F_NHAC_TAM)
        print(f"🎵 [DỰ ÁN {safe_name}] Đã ghép xong {so_bai_nhac} bài nhạc, tổng {tong_thoi_gian_nhac:.1f}s")
        ds_audio_thu_tu = list(ds_audio_chon)   # giữ thứ tự bài để canh lời theo từng bài
        ds_audio_chon.clear()
        gc.collect()

        if update_status_func: update_status_func(index, "Đang đúc Video", "indigo-400", 2 if (co_loi or co_lop_nhac) else 5)

        try:
            c_goc = VideoFileClip(ds_video[0], audio=False)
            w_goc, h_goc = c_goc.size
            w = w_goc if w_goc % 2 == 0 else w_goc - 1
            h = h_goc if h_goc % 2 == 0 else h_goc - 1
            target_size = (w, h)
            chung_fps = int(c_goc.fps or 30)
            if chung_fps > 60: chung_fps = 30
            c_goc.close()
        except Exception:
            raise Exception(f"Video nền đầu tiên bị hỏng: {os.path.basename(ds_video[0])}")

        # -------------- TẠO LỜI BÀI HÁT (tìm file .lrc/.srt hoặc nhận diện bằng AI) -> file phụ đề ASS --------------
        # Chạy NỀN (song song với bước đúc/ghép video bên dưới) để khỏi phải đứng chờ nhận diện xong mới dựng video.
        loi_future, loi_executor = None, None
        if co_loi:
            def _lam_loi_nen(_bai=list(ds_audio_thu_tu), _cfg=cfg_loi, _w=w, _h=h, _ass=F_ASS, _nhan=safe_name):
                try:
                    _LOI_TIEN_DO['pct'] = 0.0
                    n_dong = tao_loi_cho_du_an(_bai, _cfg, _w, _h, _ass, _nhan, lambda p: _LOI_TIEN_DO.__setitem__('pct', float(p)))
                    ok = n_dong > 0 and os.path.exists(_ass)
                    ly = "" if ok else (_LOI_LY_DO['v'] or "nhạc không có lời hát / chưa có file .srt")
                    if not ok:
                        print(f"⚠️ [DỰ ÁN {_nhan}] Không có dòng lời nào ({ly}) -> xuất video KHÔNG có lời.")
                    return ok, ly
                except Exception:
                    print(f"⚠️ [DỰ ÁN {_nhan}] Lỗi tạo lời, xuất video KHÔNG có lời:\n{traceback.format_exc()[-600:]}")
                    return False, "lỗi tạo lời, xem log.txt"
            loi_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            loi_future = loi_executor.submit(_lam_loi_nen)
            print(f"🎤 [DỰ ÁN {safe_name}] Đang tạo lời bài hát chạy NỀN, song song với việc dựng video...")

        # -------------- XỬ LÝ RAW CLIP (BẰNG FFMPEG NATIVE, ÍT RAM, ƯU TIÊN GPU KHI XUẤT) --------------
        ds_video_hop_le = []
        loi_video = []
        for v_path in ds_video:
            if os.path.exists(v_path):
                ds_video_hop_le.append(v_path)
            else:
                loi_video.append(os.path.basename(v_path))

        if loi_video:
            msg = f"{loi_video[0]}" if len(loi_video) == 1 else f"{loi_video[0]} và {len(loi_video) - 1} video khác"
            print(f"⚠️ [DỰ ÁN {safe_name}] Bỏ qua {len(loi_video)} Video hỏng: {msg}")

        if not ds_video_hop_le:
            raise Exception("Lỗi đọc File! Tất cả Phôi Video đều hỏng.")

        # -------------- THUẬT TOÁN NỐI (giữ nguyên: chỉ 1 clip thì tách nửa sau + nửa đầu) --------------
        if len(ds_video_hop_le) == 1:
            v0 = ds_video_hop_le[0]
            full_dur = get_video_duration(v0)
            mid_point = full_dur / 2.0
            segments = [
                {"path": v0, "trim": (mid_point, full_dur)},
                {"path": v0, "trim": (0, mid_point)},
            ]
        else:
            segments = [{"path": v, "trim": None} for v in ds_video_hop_le]

        file_khung_ok = ""
        if file_khung:
            if os.path.exists(file_khung):
                file_khung_ok = file_khung
                print(f"🖼️ [DỰ ÁN {safe_name}] Dùng khung PNG (chỉ video nền, không đè Intro/Outro): {os.path.basename(file_khung)}")
            else:
                print(f"⚠️ [DỰ ÁN {safe_name}] Không tìm thấy file khung PNG, bỏ qua.")

        file_logo_ok = ""
        if file_logo:
            if os.path.exists(file_logo):
                file_logo_ok = file_logo
                try:
                    from PIL import Image
                    with Image.open(file_logo) as _lg:
                        if not getattr(_lg, 'is_animated', False):      # tên có dấu %, ảnh WebP / CMYK... ffmpeg đọc không chắc -> đổi về PNG chuẩn
                            _p = os.path.abspath(os.path.join(project_temp, 'logo_chuan.png')); _lg.convert('RGBA').save(_p); file_logo_ok = _p
                except Exception as _e: print(f"⚠️ Không đọc được logo '{os.path.basename(file_logo)}': {str(_e)[:100]}")
                print(f"🏷️ [DỰ ÁN {safe_name}] Dùng logo kênh (chỉ video nền): {os.path.basename(file_logo)}")
            else:
                print(f"⚠️ [DỰ ÁN {safe_name}] Không tìm thấy file logo, bỏ qua.")

        # Nhiều khung theo thời gian: khung + logo được đè ở bước ghép cuối (video nền lặp lại nên không gắn sẵn vào nền được)
        dung_lich_khung = bool(khung_trong_lich(khung_lich))
        logo_cuoi = ""
        if dung_lich_khung:
            file_khung_ok, logo_cuoi, file_logo_ok = "", file_logo_ok, ""
            print(f"🖼️ [DỰ ÁN {safe_name}] Nhiều khung trong 1 video: {mo_ta_lich_khung(khung_lich)}")
        elif khung_lich:
            print(f"⚠️ [DỰ ÁN {safe_name}] Không tìm thấy file khung nào trong lịch khung, bỏ qua.")

        T = tg_hieu_ung
        seg_durs_est = []
        for seg in segments:
            if seg["trim"]:
                seg_durs_est.append((seg["trim"][1] - seg["trim"][0]) / v_speed)
            else:
                seg_durs_est.append(get_video_duration(seg["path"]) / v_speed)
        if che_do_video == 'xuyen_suot':
            seg_durs_est = [get_video_duration(ds_video_hop_le[0]) / v_speed]
        min_dur = min(seg_durs_est) if seg_durs_est else 1.0
        if T >= (min_dur / 2.0):
            T = max(0.1, min_dur / 2.5)

        # -------------- NỐI CLIP + ÁP DỤNG HIỆU ỨNG CHUYỂN CẢNH (ffmpeg filter, GPU khi xuất) --------------
        if che_do_video == 'xuyen_suot':
            print(f"🎬 [DỰ ÁN {safe_name}] Chế độ 1 video chạy xuyên suốt (lặp liền mạch, không chuyển cảnh)...")
        else:
            print(f"🎬 [DỰ ÁN {safe_name}] Gộp {len(segments)} đoạn thành 1 video nền (hiệu ứng: {hieu_ung})...")
        stage_video = _stage_status(update_status_func, _map(5), _map(65))
        if che_do_video == 'xuyen_suot':
            # Dựng 1 "đơn vị lặp" có chuyển cảnh ngay điểm nối đầu-cuối, sau đó lặp bằng concat copy -> rất nhanh
            phoi_dur = build_phoi_video([{"path": ds_video_hop_le[0], "trim": None}], target_size, chung_fps, v_speed, hieu_ung, T, F_PHOI, chat_luong, stage_video, index, safe_name, file_khung_ok, loop_mode=True, file_logo=file_logo_ok, logo_pos=logo_pos, logo_size=logo_size, bo_cuc=bo_cuc, hieu_ung_video=hieu_ung_video)
        else:
            phoi_dur = build_phoi_video(segments, target_size, chung_fps, v_speed, hieu_ung, T, F_PHOI, chat_luong, stage_video, index, safe_name, file_khung_ok, file_logo=file_logo_ok, logo_pos=logo_pos, logo_size=logo_size, bo_cuc=bo_cuc, hieu_ung_video=hieu_ung_video)
        print(f"✅ [DỰ ÁN {safe_name}] Dựng xong video nền, thời lượng {phoi_dur:.1f}s")
        gc.collect()

        thoi_gian_intro_seq, thoi_gian_outro_seq = 0, 0
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0

        if file_intro:
            try:
                print(f"🎞️ [DỰ ÁN {safe_name}] Đang ghép Intro...")
                stage_intro = _stage_status(update_status_func, _map(65), _map(75))
                build_normalized_clip(file_intro, target_size, chung_fps, 1.0, F_INTRO_TAM, chat_luong, stage_intro, index, safe_name)
                thoi_gian_intro_seq = get_video_duration(F_INTRO_TAM)
            except Exception:
                print(f"❌ [LỖI INTRO] Hỏng file: {os.path.basename(file_intro)}. Bỏ qua ghép Intro.")
        if update_status_func: update_status_func(index, "Đóng gói Final", "orange-400", _map(75))

        if file_outro:
            try:
                print(f"🎞️ [DỰ ÁN {safe_name}] Đang ghép Outro...")
                stage_outro = _stage_status(update_status_func, _map(75), _map(85))
                build_normalized_clip(file_outro, target_size, chung_fps, 1.0, F_OUTRO_TAM, chat_luong, stage_outro, index, safe_name)
                thoi_gian_outro_seq = get_video_duration(F_OUTRO_TAM)
            except Exception:
                print(f"❌ [LỖI OUTRO] Hỏng file: {os.path.basename(file_outro)}. Bỏ qua ghép Outro.")
        if update_status_func: update_status_func(index, "Đóng gói Final", "orange-400", _map(85))

        co_intro = bool(file_intro) and os.path.exists(F_INTRO_TAM) and thoi_gian_intro_seq > 0
        co_outro = bool(file_outro) and os.path.exists(F_OUTRO_TAM) and thoi_gian_outro_seq > 0
        F_BRIDGE_IN  = os.path.join(project_temp, "bridge_in.mp4")
        F_BRIDGE_OUT = os.path.join(project_temp, "bridge_out.mp4")
        bridge_in_ok = bridge_out_ok = False
        bridge_in_dur = bridge_out_dur = 0.0
        stage_bridge = _stage_status(update_status_func, _map(85), _map(92))

        # Chuyển cảnh Intro -> Video nền và Video nền -> Outro (chỉ dựng lại đúng đoạn nối, phần còn lại vẫn copy nhanh)
        if hieu_ung != 'Cắt cái rụp':
            if co_intro:
                try:
                    print(f"✨ [DỰ ÁN {safe_name}] Tạo chuyển cảnh Intro → Video nền ({hieu_ung})...")
                    bridge_in_dur = build_bridge(F_INTRO_TAM, F_PHOI, hieu_ung, T, chung_fps, F_BRIDGE_IN, chat_luong, stage_bridge, index, safe_name)
                    bridge_in_ok = bridge_in_dur > 0 and os.path.exists(F_BRIDGE_IN)
                except Exception:
                    print(f"⚠️ [DỰ ÁN {safe_name}] Không tạo được chuyển cảnh Intro, dùng cắt thẳng.")
            if co_outro:
                try:
                    print(f"✨ [DỰ ÁN {safe_name}] Tạo chuyển cảnh Video nền → Outro ({hieu_ung})...")
                    bridge_out_dur = build_bridge(F_PHOI, F_OUTRO_TAM, hieu_ung, T, chung_fps, F_BRIDGE_OUT, chat_luong, stage_bridge, index, safe_name)
                    bridge_out_ok = bridge_out_dur > 0 and os.path.exists(F_BRIDGE_OUT)
                except Exception:
                    print(f"⚠️ [DỰ ÁN {safe_name}] Không tạo được chuyển cảnh Outro, dùng cắt thẳng.")

        # Bridge đã chứa sẵn 1 lượt video nền, nên tính thời lượng cố định theo file thực tế rồi mới tính số vòng lặp ở giữa
        fixed = (bridge_in_dur if bridge_in_ok else (thoi_gian_intro_seq if co_intro else 0)) + \
                (bridge_out_dur if bridge_out_ok else (thoi_gian_outro_seq if co_outro else 0))
        remaining = tong_thoi_gian_nhac - fixed
        mid_loops = math.ceil(remaining / phoi_dur) if (phoi_dur > 0 and remaining > 0) else 0
        if mid_loops < 1 and not (bridge_in_ok or bridge_out_ok):
            mid_loops = 1

        def _p(path): return os.path.abspath(path).replace(chr(92), '/')
        with open(F_LOOP, "w", encoding="utf-8") as f:
            if bridge_in_ok: f.write(f"file '{_p(F_BRIDGE_IN)}'\n")
            elif co_intro: f.write(f"file '{_p(F_INTRO_TAM)}'\n")
            for _ in range(mid_loops): f.write(f"file '{_p(F_PHOI)}'\n")
            if bridge_out_ok: f.write(f"file '{_p(F_BRIDGE_OUT)}'\n")
            elif co_outro: f.write(f"file '{_p(F_OUTRO_TAM)}'\n")

        output_path = os.path.join(output_dir, f"{safe_name}.mp4")

        cmd_final = [FFMPEG_EXE, "-y", "-nostdin", "-f", "concat", "-safe", "0", "-i", F_LOOP, "-i", F_NHAC_TAM]
        # Không cắt cứng theo target_seconds -> nhạc phát trọn vẹn hết bài, không đứt giữa chừng.
        # Video loop ở trên đã được dựng đủ dài để phủ hết tong_thoi_gian_nhac, nên "-shortest"
        # sẽ tự dừng đúng khi nhạc kết thúc, không cần ép "-t".
        cmd_final.extend(["-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-shortest", output_path])

        tg_nen = time.time()
        print(f"📦 [DỰ ÁN {safe_name}] Đang đóng gói file cuối cùng...")
        du_kien_tong_dur = max(tong_thoi_gian_nhac, phoi_dur)
        stage_final = _stage_status(update_status_func, _map(92), 99)
        def _on_pct_final(pct):
            stage_final(index, "Đóng gói Final", "orange-400", pct)

        if loi_future is not None:
            # Chờ lời theo kiểu "gõ cửa" mỗi 5 giây: thanh trạng thái luôn cập nhật (đang tạo lời bài nào, %,
            # đã chờ bao lâu) thay vì đứng yên ở "Chờ tạo lời bài hát". Quá 60 phút mà lời chưa xong thì
            # BỎ LỜI và xuất video không lời, để dự án không bao giờ treo mãi không ra video.
            cho_giay, dung_yen, dau_cu = 0, 0, None
            while True:
                try:
                    loi_ok, _ly = loi_future.result(timeout=5)
                    break
                except concurrent.futures.TimeoutError:
                    cho_giay += 5
                    _td_mota = _LOI_TIEN_DO.get('mo_ta') or 'đang nạp model / chờ lượt nhận diện'
                    _td_pct = float(_LOI_TIEN_DO.get('pct', 0.0) or 0.0)
                    stage_final(index, f"Chờ tạo lời ({cho_giay // 60}p{cho_giay % 60:02d}s) — {_td_mota}" + (f" — CHẬM vì {_GPU_AI['ly_do']}" if _GPU_AI['ok'] is False and _GPU_AI['ly_do'] else ''), "pink-400", _td_pct)
                    if cho_giay == 5 or cho_giay % 60 == 0:
                        print(f"🎤 [DỰ ÁN {safe_name}] Đang chờ tạo lời: {_td_mota} — {_td_pct:.0f}% (đã chờ {cho_giay // 60} phút)")
                    dau = (_td_mota, round(_td_pct, 1)); dung_yen = 0 if dau != dau_cu else dung_yen + 5; dau_cu = dau
                    if dung_yen >= (5400 if 'nạp model' in _td_mota else 3600):      # còn nhúc nhích thì còn chờ, chỉ bỏ khi đứng yên hẳn
                        loi_ok, _ly = False, "tạo lời đứng yên quá lâu -> xuất video KHÔNG lời"
                        print(f"⏰ [DỰ ÁN {safe_name}] Tạo lời đứng yên quá 60 phút -> BỎ LỜI, xuất video không lời để khỏi treo mãi. "
                              "Lời bài nào đã nhận diện xong vẫn nằm trong file .srt cạnh bài nhạc, lần render sau app dùng lại ngay.")
                        break
            if _ly: ly_do_khong_loi = _ly
            try: loi_executor.shutdown(wait=False)
            except Exception: pass

        tg_loi = time.time()
        # -------------- SÓNG NHẠC + HIỆU ỨNG THEO NHỊP: phân tích đúng track nhạc của video này --------------
        khung_lop = None
        # Khung, sóng nhạc, văn bản, lời và hiệu ứng theo nhịp chỉ hiện trong phần video nền: sau khi hết Intro và trước lúc chuyển sang Outro
        kt0 = thoi_gian_intro_seq if co_intro else 0.0
        kt1 = (bridge_in_dur if bridge_in_ok else kt0) + mid_loops * phoi_dur + ((bridge_out_dur - thoi_gian_outro_seq) if bridge_out_ok else 0.0)
        kt1 = min(kt1, tong_thoi_gian_nhac) if co_outro else tong_thoi_gian_nhac + 5
        khoang_vb = (kt0, min(kt1, tong_thoi_gian_nhac))
        chan_loi = (kt0 if co_intro else None, kt1 if co_outro else None)
        song_nguon, nhip_lop, vb_lop, so_khung, fps_song, ly_do_khong_song = None, [], [], 0, min(30, chung_fps), ""
        if co_lop_nhac:
            try:
                moc, ds_bai_t = 0.0, []
                for bai in (ds_audio_thu_tu if (co_song or (dung_lich_khung and khung_lich.get('kieu') == 'bai') or any('{tenbai}' in v['chu'] for v in ds_vb)) else []):
                    dd = do_dai_chinh_xac(bai)
                    ds_bai_t.append((moc, dd, _ten_bai_dep(bai))); moc += dd
                if dung_lich_khung:
                    doan_k = chuan_bi_khung(khung_lich, kt0, khoang_vb[1], w, h, bo_cuc, project_temp, 'khung', ds_bai_t, mo_cuoi=co_outro, fps=chung_fps)
                    if not doan_k: print(f"⚠️ [DỰ ÁN {safe_name}] Các mốc khung nằm ngoài thời lượng video ({chu_tu_giay(tong_thoi_gian_nhac)}) nên không hiện khung nào.")
                    for _a, _b, _f in trang_thai_khung(khung_lich, kt0, khoang_vb[1], ds_bai_t): print(f"🖼️ [DỰ ÁN {safe_name}] {chu_tu_giay(int(_a)) or '0:00'} - {chu_tu_giay(int(_b))}: " + (' + '.join(os.path.basename(x) for x in _f) or 'không có khung'))
                    print(f"🏷️ [DỰ ÁN {safe_name}] Logo: " + (f"hiện liên tục {chu_tu_giay(int(kt0)) or '0:00'} - {chu_tu_giay(int(min(kt1, tong_thoi_gian_nhac)))}, luôn nằm trên khung" if logo_cuoi else "KHÔNG có (chưa chọn logo lúc bấm Thêm vào hàng đợi, hoặc file logo không còn trên máy này)"))
                    if doan_k or logo_cuoi: khung_lop = {'tt': doan_k, 'fps': chung_fps, 'co_dau': co_intro, 'co_cuoi': co_outro, 'logo': logo_cuoi, 'logo_pos': logo_pos, 'logo_size': logo_size, 'bo_cuc': bo_cuc, 't0': kt0, 't1': kt1}
                if ds_vb and not any(v.get('lap') == 'dapnhip' for v in ds_vb):      # chữ không cần nhạc -> dựng trước, lỗi phân tích nhạc cũng không mất chữ
                    vb_lop = tao_van_ban(ds_vb, w, h, tong_thoi_gian_nhac, project_temp, ds_bai_t, khoang=khoang_vb)
                an = None
                if co_song or ds_nhip or (ds_vb and not vb_lop):
                    stage_final(index, "Đang phân tích nhạc", "emerald-400", 0)
                    an = phan_tich_nhac(F_NHAC_TAM, fps_song)
                if ds_vb and not vb_lop: vb_lop = tao_van_ban(ds_vb, w, h, tong_thoi_gian_nhac, project_temp, ds_bai_t, an, khoang=khoang_vb)
                if vb_lop: print(f"🔤 [DỰ ÁN {safe_name}] Văn bản: {vb_ten_ngan(ds_vb)}")
                so_khung = (an['n'] if an else 0) + fps_song
                if ds_nhip: nhip_lop = lop_nhip(ds_nhip, an, so_khung, project_temp, khoang=chan_loi if (co_intro or co_outro) else None)
                if co_song:
                    song_nguon = NguonSong(cfg_song, w, h, an, ds_bai_t)
                    song_nguon.t0, song_nguon.t1 = (kt0 if co_intro else None), (kt1 if co_outro else None)
                if an: print(f"🌊 [DỰ ÁN {safe_name}] Đã phân tích nhạc" + (f", nhãn dán: {KIEU_SONG[cfg_song['kieu']]['ten']}" if co_song else "") + (f", theo nhịp: {', '.join(HIEU_UNG_VIDEO[m][0] for m in ds_nhip)}" if ds_nhip else ""))
            except Exception as e:
                song_nguon, nhip_lop, ly_do_khong_song = None, [], str(e)[:80]
                print(f"⚠️ [DỰ ÁN {safe_name}] Không vẽ được sóng nhạc, xuất video không có sóng:\n{traceback.format_exc()[-600:]}")
        sub_goi = None
        if sub_co(cfg_sub):
            try:
                sub_goi = chuan_bi_sub(cfg_sub, w, h, chung_fps, khoang_vb[0], khoang_vb[1], project_temp, 'sub', file_logo)
                if sub_goi: print(f"🔔 [DỰ ÁN {safe_name}] Nút subscribe '{KIEU_SUB[cfg_sub['kieu']][0]}' hiện {sub_goi['so']} lần")
                else: print(f"⚠️ [DỰ ÁN {safe_name}] Video quá ngắn nên không hiện nút subscribe.")
            except Exception: print(f"⚠️ [DỰ ÁN {safe_name}] Không dựng được nút subscribe:\n{traceback.format_exc()[-400:]}")
        if ds_vb and not vb_lop:      # phân tích nhạc lỗi: vẫn giữ chữ, chỉ bỏ phần đập theo nhịp thật
            try: vb_lop = tao_van_ban(ds_vb, w, h, tong_thoi_gian_nhac, project_temp, khoang=khoang_vb)
            except Exception: print(f"⚠️ [DỰ ÁN {safe_name}] Không dựng được văn bản:\n{traceback.format_exc()[-400:]}")
        lop_nhac = bool(song_nguon or nhip_lop or vb_lop or khung_lop or sub_goi)

        def _dung_cuoi(dich, ass):
            """Dựng lại video cuối với sóng nhạc / hiệu ứng nhịp / lời. Sóng lỗi thì thử lại chỉ với lời. Trả về True nếu ra file."""
            nonlocal ly_do_khong_song
            nhan_buoc = " + ".join([t for t, c in (("khung", khung_lop), ("sóng nhạc", song_nguon or nhip_lop), ("subscribe", sub_goi), ("văn bản", vb_lop), ("lời", ass)) if c])
            def _on(ten, pct): stage_final(index, f"Ghép {nhan_buoc} - {ten}", "pink-400", pct)
            font_loi = (cfg_loi or {}).get('font') if ass else ''
            if lop_nhac:
                if ghep_loi_vao_video(F_LOOP, F_NHAC_TAM, ass, project_temp, dich, chat_luong, flags, du_kien_tong_dur, _on, safe_name, font_loi,
                                      song=song_nguon, nhip=nhip_lop, so_khung=so_khung, kich_thuoc=(w, h), fps_song=fps_song, van_ban=vb_lop, khung=khung_lop, chan_loi=chan_loi, sub=sub_goi, fps_ra=chung_fps):
                    if song_nguon and song_nguon.loi: ly_do_khong_song = song_nguon.loi
                    return True
                ly_do_khong_song = "ghép lỗi, xem log.txt"
                if vb_lop and (song_nguon or nhip_lop):      # thử lại không có sóng, vẫn giữ chữ
                    if ghep_loi_vao_video(F_LOOP, F_NHAC_TAM, ass, project_temp, dich, chat_luong, flags, du_kien_tong_dur, _on, safe_name, font_loi, van_ban=vb_lop, khung=khung_lop, kich_thuoc=(w, h), chan_loi=chan_loi, sub=sub_goi, fps_ra=chung_fps): return True
            return bool(ass or khung_lop or sub_goi) and ghep_loi_vao_video(F_LOOP, F_NHAC_TAM, ass, project_temp, dich, chat_luong, flags, du_kien_tong_dur, _on, safe_name, font_loi, khung=khung_lop, kich_thuoc=(w, h), chan_loi=chan_loi, sub=sub_goi, fps_ra=chung_fps)

        da_ghep_loi = False
        xuat_hai_ban = bool(loi_ok and cfg_loi and cfg_loi.get('xuat_ca_hai'))
        output_loi_path = os.path.join(output_dir, f"{safe_name}_co_loi.mp4")
        if loi_ok:
            print(f"🎤 [DỰ ÁN {safe_name}] Đang ghép lời vào video (phải dựng lại toàn bộ video nên lâu hơn bình thường)...")
            da_ghep_loi = _dung_cuoi(output_loi_path if xuat_hai_ban else output_path, F_ASS)
            if not da_ghep_loi:
                ly_do_khong_loi = "ghép lời lỗi, xem log.txt"
                print(f"⚠️ [DỰ ÁN {safe_name}] Ghép lời thất bại -> xuất video KHÔNG có lời.")
                if xuat_hai_ban:
                    try: os.remove(output_loi_path)
                    except Exception: pass

        if xuat_hai_ban or not da_ghep_loi:      # bản KHÔNG lời
            if not (lop_nhac and _dung_cuoi(output_path, '')):
                returncode_final, stderr_final = _run_ffmpeg_with_progress(cmd_final, flags, du_kien_tong_dur, _on_pct_final)
                if returncode_final != 0:
                    print(f"🚨 [LỖI GHÉP CUỐI] {stderr_final.decode(errors='ignore')[-500:]}")
                    raise Exception("Lỗi ghép Video ngầm FFmpeg.")

        if not os.path.exists(output_path):
            raise Exception("FFmpeg không tạo ra file Output!")

        if update_status_func:
            if xuat_hai_ban and da_ghep_loi:
                update_status_func(index, "Hoàn thành (2 bản: không lời + có lời)", "emerald-500", 100)
            elif co_loi_yeu_cau and not da_ghep_loi:
                update_status_func(index, f"Xong - KHÔNG có lời ({ly_do_khong_loi})", "amber-500", 100)
            elif ly_do_khong_song:
                update_status_func(index, f"Xong - thiếu khung / sóng nhạc / văn bản ({ly_do_khong_song})", "amber-500", 100)
            else:
                update_status_func(index, "Hoàn thành", "emerald-500", 100)
        print(f"⏱️ [DỰ ÁN {safe_name}] Tổng {chu_tu_giay(int(time.time() - tg_dau) or 1)}: dựng video nền {chu_tu_giay(int(tg_nen - tg_dau) or 1)} • chờ AI nghe lời {chu_tu_giay(int(tg_loi - tg_nen) or 1)} • ghép cuối {chu_tu_giay(int(time.time() - tg_loi) or 1)}")
        print(f"🎉 [DỰ ÁN {safe_name}] HOÀN THÀNH -> {output_path}" + (f"  và  {output_loi_path}" if (xuat_hai_ban and da_ghep_loi) else ""))
        return True

    except Exception as e:
        tb_text = traceback.format_exc()
        print(f"🚨 [LỖI DỰ ÁN {safe_name if 'safe_name' in locals() else index}]\n{tb_text}")
        err_msg = str(e)
        if len(err_msg) > 40: err_msg = err_msg[:37] + "..."
        if update_status_func: update_status_func(index, f"❌ {err_msg}", "red-500", 0)
        return False
    finally:
        try:
            if project_temp: shutil.rmtree(project_temp)
        except: pass


LAST_DIALOG_ERROR = ""

def get_file_safe_isolated(title, ext_list, multiple=True, is_dir=False):
    global LAST_DIALOG_ERROR
    LAST_DIALOG_ERROR = ""
    ext_clean = ext_list.replace(" ", ";")

    fd_out, temp_out = tempfile.mkstemp(suffix=".txt")
    os.close(fd_out)

    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        exe_path = sys.executable

        # CHỈ đổi sang pythonw.exe khi đang chạy ở dạng script .py/.pyw
        # thông thường (chưa đóng gói). Khi đã build .exe (sys.frozen),
        # exe_path CHÍNH LÀ file .exe của app -> gọi lại chính nó với cờ
        # --pick-dialog để nó tự nhận diện và chỉ mở hộp thoại, không mở
        # lại toàn bộ giao diện NiceGUI (tránh treo do tranh cổng 8080).
        if not getattr(sys, 'frozen', False) and os.name == 'nt' and exe_path.lower().endswith("python.exe"):
            pythonw_path = exe_path[:-10] + "pythonw.exe"
            if os.path.exists(pythonw_path): exe_path = pythonw_path

        # Chạy dạng script (.py/.pyw) thì BẮT BUỘC phải truyền đường dẫn file script,
        # nếu không Python báo "unknown option --pick-dialog" và hộp thoại không bao giờ hiện.
        # Dạng .exe đóng gói thì exe_path chính là app nên không cần.
        if getattr(sys, 'frozen', False):
            args = [exe_path]
        else:
            args = [exe_path, os.path.abspath(__file__)]
        args += ["--pick-dialog", temp_out, "1" if is_dir else "0", "1" if multiple else "0", title, ext_clean]
        proc = subprocess.run(args, creationflags=flags, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if proc.returncode != 0:
            LAST_DIALOG_ERROR = ((proc.stderr or "").strip().splitlines() or [f"mã thoát {proc.returncode}"])[-1][:200]

        with open(temp_out, 'r', encoding='utf-8') as f: out = f.read().strip()
        if not out: return [] if multiple else ""
        if is_dir: return out
        return out.split("|||") if multiple else out
    except Exception as e:
        LAST_DIALOG_ERROR = str(e)[:200]
        return [] if multiple else ""
    finally:
        try: os.remove(temp_out)
        except: pass

# =========================================================================
# GIAO DIỆN V8.0 (OCEAN SLATE + SUNO AI FILLER 🤖)
# =========================================================================
AUDIO_EXT = ('.mp3', '.wav', '.m4a', '.flac', '.aac', '.ogg', '.wma', '.opus')

def quet_nhac_trong_thu_muc(folder):
    """Quét file nhạc trong thư mục VÀ toàn bộ thư mục con (trước đây chỉ quét tầng ngoài cùng)."""
    files = []
    for root_dir, _, names in os.walk(folder):
        for n in sorted(names):
            if n.lower().endswith(AUDIO_EXT) and not n.startswith('.'):
                files.append(os.path.join(root_dir, n))
    return files

STATE_KEY = {'video': 'ds_video', 'nhac_hay': 'ds_nhac_hay', 'nhac_chuan': 'ds_nhac_chuan', 'nhac_thuong': 'ds_nhac_thuong', 'nhac_suno': 'ds_nhac_suno',
             'intro': 'ds_intro', 'outro': 'file_outro', 'khung': 'ds_khung', 'logo': 'file_logo', 'video_don': 'video_don', 'video_auto': 'ds_video'}
app_state = {
    'ds_video': [], 'ds_nhac_hay': [], 'ds_nhac_chuan': [], 'nhac_chuan_folders': [], 'ds_nhac_thuong': [], 'ds_nhac_suno': [], 'ds_intro': [], 'intro_hang_doi': [], 'intro_cuoi': "", 'intro_idx': 0, 'intro_mode': 'xoay', 'file_outro': "", 'ds_khung': [], 'khung_hang_doi': [], 'khung_cuoi': "", 'file_logo': "", 'logo_pos': 'tr', 'logo_size': 12, 'video_don': [],
    'output_dir': os.path.abspath(os.path.join(WORKSPACE_DIR, "Output")),
    'hang_doi': [], 'is_rendering': False
}
os.makedirs(app_state['output_dir'], exist_ok=True)

log_console = None
log_queue = queue.Queue()  # luồng render (worker thread) chỉ bỏ tin nhắn vào đây, KHÔNG đụng trực tiếp vào log_console
_original_print = builtins.print
def gui_print(*args, **kwargs):
    msg = " ".join(map(str, args))
    _original_print(*args, **kwargs)
    try:
        log_queue.put_nowait(msg)
    except Exception:
        pass
    try:
        import time as _t
        with open(os.path.join(WORKSPACE_DIR, "log.txt"), "a", encoding="utf-8") as _f:
            _f.write(_t.strftime("%H:%M:%S ") + msg + "\n")
    except Exception:
        pass
builtins.print = gui_print

def _drain_log_queue():
    """Chạy trên luồng UI chính (qua ui.timer) để đẩy tin nhắn từ hàng đợi vào log_console an toàn."""
    if log_console is None:
        return
    try:
        while True:
            msg = log_queue.get_nowait()
            log_console.push(msg)
    except queue.Empty:
        pass

if len(sys.argv) >= 3 and sys.argv[1] == "--khuc":
    _tien_trinh_khuc(sys.argv[2]); sys.stdout.flush(); os._exit(0)

# ===== BẮT ĐẦU: HỆ THỐNG CẬP NHẬT =====
import time, json, hashlib, asyncio, webbrowser, copy
import urllib.request
from urllib.parse import urljoin

APP_VERSION = "9.3.2"
# Link tới file version.json trên mạng (xem hướng dẫn: GitHub raw / hosting bất kỳ, phải là HTTPS)
UPDATE_URL = "https://raw.githubusercontent.com/duongcamphong/renstudio/main/version.json"
LAUNCHER_VERSION = int(os.environ.get('RSP_LAUNCHER_VERSION', '999'))   # 999 = chạy từ mã nguồn
SCRIPT_PATH = os.environ.get('RSP_APP_SCRIPT') or os.path.abspath(__file__)  # file sẽ bị thay khi cập nhật

def _ver_tuple(v):
    out = []
    for part in str(v).strip().lstrip('vV').split('.'):
        m = re.match(r'\d+', part)
        out.append(int(m.group()) if m else 0)
    return tuple(out)

def _sha_chuan(data):
    # chuẩn hoá xuống dòng để Git/Windows đổi CRLF<->LF cũng không làm sai mã kiểm tra
    return hashlib.sha256(data.replace(b'\r\n', b'\n')).hexdigest()

def _http_get(url, timeout=20, max_bytes=8 * 1024 * 1024):
    req = urllib.request.Request(url, headers={'User-Agent': 'RenderStudioPro-Updater'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise RuntimeError('File cập nhật quá lớn, đã huỷ để an toàn.')
    return data

def kiem_tra_cap_nhat():
    """Đọc version.json trên mạng. Trả về dict (có khoá _co_ban_moi). Lỗi thì raise."""
    if 'TEN_GITHUB' in UPDATE_URL:
        raise RuntimeError('Chưa cấu hình link cập nhật (UPDATE_URL) trong phần mềm.')
    sep = '&' if '?' in UPDATE_URL else '?'
    try:
        data = _http_get(f"{UPDATE_URL}{sep}t={int(time.time())}", 15, 256 * 1024)
    except Exception as e:
        raise RuntimeError(f'Không kết nối được máy chủ cập nhật (kiểm tra Internet). Chi tiết: {e}')
    m = json.loads(data.decode('utf-8-sig'))
    m['_co_ban_moi'] = _ver_tuple(m.get('version', '0')) > _ver_tuple(APP_VERSION)
    return m

def ap_dung_cap_nhat(m):
    """Tải mã mới -> kiểm tra toàn vẹn + cú pháp -> thay file an toàn (có bản sao lưu .bak)."""
    url, sha = m.get('url'), (m.get('sha256') or '').lower()
    if not url or not sha:
        raise RuntimeError('version.json thiếu "url" hoặc "sha256".')
    data = _http_get(urljoin(UPDATE_URL, url), 60)
    if _sha_chuan(data) != sha:
        raise RuntimeError('File tải về không khớp mã kiểm tra (sha256) - có thể tải lỗi hoặc chưa upload xong. Thử lại sau.')
    text = data.decode('utf-8')
    compile(text, 'renvideo.pyw', 'exec')   # lỗi cú pháp -> raise, KHÔNG ghi đè bản đang chạy
    if f'APP_VERSION = "{m.get("version")}"' not in text:
        raise RuntimeError('Số phiên bản trong file không khớp version.json.')
    target = SCRIPT_PATH
    os.makedirs(os.path.dirname(target) or '.', exist_ok=True)
    if os.path.exists(target):
        shutil.copy2(target, target + '.bak')
    tmp = target + '.new'
    with open(tmp, 'wb') as f:
        f.write(data)
    os.replace(tmp, target)
    return target

def khoi_dong_lai_app():
    """Mở bản mới sau vài giây (đợi bản cũ nhả cổng 8080) rồi tắt bản đang chạy."""
    exe = sys.executable
    if getattr(sys, 'frozen', False):
        cmd = f'ping -n 4 127.0.0.1 >nul & start "" "{exe}"'
    else:
        cmd = f'ping -n 4 127.0.0.1 >nul & start "" "{exe}" "{SCRIPT_PATH}"'
    if os.name == 'nt':
        subprocess.Popen(cmd, shell=True, close_fds=True, creationflags=0x08000000 | 0x00000008,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen([exe, SCRIPT_PATH] if not getattr(sys, 'frozen', False) else [exe])
    try:
        from nicegui import app as _ng_app
        _ng_app.shutdown()
    except Exception:
        pass
    threading.Timer(6, lambda: os._exit(0)).start()
# ===== KẾT THÚC: HỆ THỐNG CẬP NHẬT =====

def tat_phan_mem():
    ui.notify('Đang tắt hệ thống...', type='info', position='top')
    os._exit(0)


VT_LOI_MAC_DINH = {'duoi': (50, 90), 'giua': (50, 50), 'tren': (50, 8)}
VT_LOGO_GOC = {'tl': (8, 10), 'tr': (92, 10), 'bl': (8, 90), 'br': (92, 90)}

def _nhac_xem_thu(d):
    """Bài nhạc đầu tiên đang có (để sóng nhạc ở bản xem trước nhảy theo nhạc thật)."""
    for k in ('ds_nhac_chuan', 'ds_nhac_hay', 'ds_nhac_thuong', 'ds_nhac_suno'):
        if d.get(k): return d[k][0]
    return ''

def bc_mac_dinh():
    return {'loi': None, 'logo': None, 'khung': [50.0, 50.0, 100.0], 'loi_size': None, 'logo_size': None, 'song': None, 'song_size': None}

def tinh_handles(bc, vi_tri_loi, co_chu, show_loi, logo_file, logo_pos, logo_size, co_khung, kieu_song=None, van_ban=None, sub=None):
    """Dữ liệu các chấm kéo thả trên bản xem trước (x, y, size tính theo % khung hình)."""
    loi = bc.get('loi') or VT_LOI_MAC_DINH.get(vi_tri_loi, (50, 90))
    lg = bc.get('logo') or VT_LOGO_GOC.get(logo_pos, (92, 10))
    kh = bc.get('khung') or [50.0, 50.0, 100.0]
    co_logo = bool(logo_file) and os.path.exists(logo_file)
    try: ls = float(bc.get('logo_size') or logo_size or 12)
    except Exception: ls = 12.0
    try: cc = float(bc.get('loi_size') or co_chu or 6.0)
    except Exception: cc = 6.0
    s_ = KIEU_SONG.get(kieu_song or '')
    sg = bc.get('song') or (50, s_['y'] if s_ else 72)
    chu = {f'vb{i}': {'x': v['x'], 'y': v['y'], 'size': v['co'], 'show': bool((v.get('chu') or '').strip())} for i, v in enumerate(van_ban or [])}
    for i in range(len(chu), 4): chu[f'vb{i}'] = {'x': 50, 'y': 50, 'size': 8, 'show': False}
    sb = sub_co(sub)
    chu['sub'] = {'x': sb['x'], 'y': sb['y'], 'size': sb['co'] or KIEU_SUB[sb['kieu']][2], 'show': True} if sb else {'x': 50, 'y': 30, 'size': 30, 'show': False}
    return {**chu, 'song': {'x': sg[0], 'y': sg[1], 'size': float(bc.get('song_size') or (s_['rong'] if s_ else 50)), 'show': bool(s_)},
            'loi': {'x': loi[0], 'y': loi[1], 'size': cc, 'show': bool(show_loi)},
            'logo': {'x': lg[0], 'y': lg[1], 'size': ls, 'show': co_logo},
            'khung': {'x': kh[0], 'y': kh[1], 's': kh[2], 'show': bool(co_khung)}}

def bo_cuc_tu_bc(bc):
    lg, kh = bc.get('logo'), bc.get('khung') or [50.0, 50.0, 100.0]
    return {'logo_tuy_chinh': lg is not None, 'logo_x': float(lg[0]) if lg else 90.0, 'logo_y': float(lg[1]) if lg else 10.0,
            'khung_x': float(kh[0]), 'khung_y': float(kh[1]), 'khung_scale': float(kh[2])}

def ap_bc_vao_song(cfg, bc):
    """Ghi vị trí / cỡ kéo thả vào cấu hình sóng nhạc (chưa kéo thì dùng mặc định của từng kiểu)."""
    cfg = {k: v for k, v in (cfg or {}).items() if k not in ('song_x', 'song_y', 'song_size')}
    if bc.get('song'): cfg['song_x'], cfg['song_y'] = float(bc['song'][0]), float(bc['song'][1])
    if bc.get('song_size'): cfg['song_size'] = float(bc['song_size'])
    return cfg

def ap_bc_vao_du_an(d):
    """Ghi vị trí/cỡ đã kéo thả của 1 video trong hàng đợi vào các thông số sẽ dùng khi render."""
    bc = d.get('bc_state') or bc_mac_dinh()
    d['bo_cuc'] = bo_cuc_tu_bc(bc)
    if bc.get('logo_size'):
        d['logo_size'] = bc['logo_size']
    if d.get('cfg_song'):
        d['cfg_song'] = ap_bc_vao_song(d['cfg_song'], bc)
    cfg = d.get('cfg_loi')
    if cfg:
        if bc.get('loi'):
            cfg['lyric_x'], cfg['lyric_y'] = float(bc['loi'][0]), float(bc['loi'][1])
        else:
            cfg.pop('lyric_x', None); cfg.pop('lyric_y', None)
        if bc.get('loi_size'):
            cfg['co_chu'] = float(bc['loi_size'])

@ui.page('/')
def main_page():
    global log_console
    bc_state = bc_mac_dinh()   # vị trí kéo thả: lời/logo = [x%, y%] (None = mặc định), khung = [x%, y%, cỡ%], loi_size = cỡ chữ (% chiều cao)
    ui.colors(primary='#3b82f6', secondary='#6366f1', accent='#f43f5e', dark='#0f172a', positive='#10b981', negative='#ef4444')
    
    ui.add_head_html('''
        <script>
        (function(){
          var P = {}, DRAG = null;
          var COL = {sub:['Sub','#ef4444'], vb0:['Chữ 1','#c084fc'], vb1:['Chữ 2','#e879f9'], vb2:['Chữ 3','#a3e635'], vb3:['Chữ 4','#fb923c'], song:['Sóng','#34d399'], loi:['Lời','#f472b6'], logo:['Logo','#22d3ee'], khung:['Khung','#fbbf24']};
          var LIM = {sub:[4,100,1], vb0:[2,40,1], vb1:[2,40,1], vb2:[2,40,1], vb3:[2,40,1], song:[5,100,1], loi:[2,16,0.5], logo:[3,50,1], khung:[30,200,5]};
          function clamp(v,a,b){ return Math.max(a, Math.min(b, v)); }
          function wrapEl(id){ return document.getElementById(id==='main' ? 'rsp-pv-wrap' : 'rsp-pv-wrap-'+id); }
          function rect(id){
            var w = wrapEl(id); if(!w) return null;
            var br = w.getBoundingClientRect(); if(br.width < 10 || br.height < 10) return null;
            var cL = br.left, cT = br.top, cR = br.right, cB = br.bottom, p = w.parentElement;
            while(p && p !== document.body){
              var cs = getComputedStyle(p);
              if(/(auto|scroll|hidden|clip)/.test(cs.overflow + ' ' + cs.overflowX + ' ' + cs.overflowY)){
                var q = p.getBoundingClientRect(); cL = Math.max(cL,q.left); cT = Math.max(cT,q.top); cR = Math.min(cR,q.right); cB = Math.min(cB,q.bottom);
              }
              p = p.parentElement;
            }
            if(cR - cL < 10 || cB - cT < 10) return null;
            var nw = 0, nh = 0, els = w.querySelectorAll('img,video');
            for (var i=0;i<els.length;i++){ var c = els[i]; if(getComputedStyle(c).display === 'none') continue;
              nw = c.naturalWidth || c.videoWidth || 0; nh = c.naturalHeight || c.videoHeight || 0; if(nw && nh) break; }
            if(!nw || !nh){ nw = 16; nh = 9; }
            var s = Math.min(br.width/nw, br.height/nh), cw = nw*s, ch = nh*s;
            return {l: br.left + (br.width-cw)/2, t: br.top + (br.height-ch)/2, w: cw, h: ch, cL:cL, cT:cT, cR:cR, cB:cB};
          }
          function send(d){ var b = document.getElementById('rsp-bridge'); if(b) b.dispatchEvent(new CustomEvent('rsp_drag', {detail: d})); }
          function sizeKey(k){ return k === 'khung' ? 's' : 'size'; }
          function mk(id, k, kind){
            var e = document.createElement('div');
            var isR = (kind === 'r');
            if(isR){
              e.textContent = '⤡';
              e.style.cssText = 'position:fixed;z-index:9999;transform:translate(-50%,-50%);width:18px;height:18px;line-height:16px;text-align:center;border-radius:4px;font:700 12px Inter,sans-serif;color:#0f172a;cursor:nwse-resize;user-select:none;touch-action:none;box-shadow:0 2px 6px rgba(0,0,0,.6);border:2px solid #fff;background:'+COL[k][1];
              e.title = 'Kéo để phóng to / thu nhỏ ' + (k==='song' ? 'sóng nhạc' : k==='loi' ? 'chữ' : k==='logo' ? 'logo' : 'khung');
            } else {
              e.textContent = COL[k][0];
              e.style.cssText = 'position:fixed;z-index:9999;transform:translate(-50%,-50%);padding:2px 8px;border-radius:999px;font:700 11px Inter,sans-serif;color:#0f172a;cursor:grab;user-select:none;touch-action:none;box-shadow:0 2px 8px rgba(0,0,0,.6);border:2px solid #fff;background:'+COL[k][1];
              e.title = 'Kéo để dời';
            }
            e.addEventListener('pointerdown', function(ev){ DRAG = {id:id, k:k, kind:kind}; e.setPointerCapture(ev.pointerId); ev.preventDefault(); });
            e.addEventListener('pointermove', function(ev){
              if(!DRAG || DRAG.id !== id || DRAG.k !== k || DRAG.kind !== kind) return;
              var pn = P[id], r = rect(id); if(!pn || !pn.cfg || !r) return; var c = pn.cfg[k];
              if(!isR){
                c.x = clamp((ev.clientX - r.l)/r.w*100, 0, 100); c.y = clamp((ev.clientY - r.t)/r.h*100, 0, 100);
              } else {
                var cx = r.l + c.x/100*r.w, cy = r.t + c.y/100*r.h, lim = LIM[k];
                if(k === 'khung') c.s = clamp(Math.round(Math.max(Math.abs(ev.clientX-cx)/r.w, Math.abs(ev.clientY-cy)/r.h)*200), lim[0], lim[1]);
                else if(k === 'logo') c.size = clamp(Math.round(Math.abs(ev.clientX-cx)/r.w*200), lim[0], lim[1]);
                else c.size = clamp(Math.round((ev.clientY-cy)/r.h*100/1.2*2)/2, lim[0], lim[1]);
              }
              layout(id);
            });
            function end(ev){
              if(!DRAG || DRAG.id !== id || DRAG.k !== k || DRAG.kind !== kind) return; DRAG = null;
              var pn = P[id]; if(!pn || !pn.cfg) return; var c = pn.cfg[k], d = {id:id, k:k};
              if(!isR){ d.x = c.x; d.y = c.y; } else { d[sizeKey(k)] = c[sizeKey(k)]; }
              send(d);
            }
            e.addEventListener('pointerup', end); e.addEventListener('pointercancel', end);
            document.body.appendChild(e); return e;
          }
          function layout(id){
            var pn = P[id]; if(!pn) return; var r = pn.cfg ? rect(id) : null;
            for (var k in COL){
              var hs = pn.H[k], c = pn.cfg ? pn.cfg[k] : null;
              if(!hs){ if(!c) continue; hs = pn.H[k] = {m: mk(id,k,'m')}; }
              if(!c || !c.show || !r){ hs.m.style.display = 'none'; continue; }
              var cx = r.l + c.x/100*r.w, cy = r.t + c.y/100*r.h;
              var inside = cx >= r.cL && cx <= r.cR && cy >= r.cT && cy <= r.cB;
              hs.m.style.display = inside ? 'block' : 'none';
              hs.m.style.left = cx + 'px'; hs.m.style.top = cy + 'px';
            }
          }
          function layoutAll(){ for (var id in P) layout(id); }
          window.rspSet = function(c, id){
            id = id || 'main'; var pn = P[id] || (P[id] = {cfg:null, H:{}});
            if(DRAG && DRAG.id === id) return;
            pn.cfg = c; layout(id);
          };
          window.rspClearQ = function(){
            for (var id in P){ if(id === 'main') continue;
              for (var k in P[id].H){ P[id].H[k].m.remove(); }
              delete P[id]; }
          };
          window.addEventListener('resize', layoutAll); window.addEventListener('scroll', layoutAll, true);
        })();
        </script>
''')
    ui.add_head_html('''
        <style>
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');
        
        body { 
            background-color: #0f172a; 
            font-family: "Inter", sans-serif; 
            color: #f8fafc;
            overflow-x: hidden;
        }

        .text-glow {
            color: #60a5fa; 
            font-weight: 800;
            text-shadow: 0 0 15px rgba(96, 165, 250, 0.4);
            letter-spacing: 2px;
        }

        .marquee-container {
            width: 100%;
            overflow: hidden;
            background: #1e293b; 
            border-bottom: 1px solid #334155;
            padding: 8px 0;
            box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1);
        }
        .marquee-content {
            white-space: nowrap;
            animation: marquee 25s linear infinite;
            color: #38bdf8; 
            font-weight: 600;
            font-size: 14px;
            letter-spacing: 1px;
        }
        @keyframes marquee { 0% { transform: translateX(100%); } 100% { transform: translateX(-100%); } }

        .pro-card {
            background-color: #1e293b; 
            border: 1px solid #334155;
            border-radius: 16px;
            box-shadow: 0 10px 15px -3px rgba(0, 0, 0, 0.2);
            transition: border-color 0.3s ease;
        }
        .pro-card:hover { border-color: #475569; }
        
        .list-row {
            background-color: #0f172a; 
            border: 1px solid #334155;
            border-radius: 10px;
            transition: all 0.2s ease;
        }
        .list-row:hover {
            border-color: #60a5fa;
            background-color: #1e293b;
        }

        .btn-main {
            background: linear-gradient(135deg, #3b82f6, #6366f1) !important;
            border: none !important;
            color: white !important;
            font-weight: 700 !important;
            box-shadow: 0 4px 10px rgba(59, 130, 246, 0.3) !important;
            transition: all 0.3s ease !important;
        }
        .btn-main:hover {
            box-shadow: 0 6px 15px rgba(59, 130, 246, 0.5) !important;
            transform: translateY(-2px);
        }
        .btn-main:disabled {
            background: #334155 !important;
            color: #94a3b8 !important;
            box-shadow: none !important;
            transform: none !important;
        }

        .custom-scrollbar::-webkit-scrollbar { width: 8px; }
        .custom-scrollbar::-webkit-scrollbar-track { background: transparent; }
        .custom-scrollbar::-webkit-scrollbar-thumb { background: #475569; border-radius: 4px; }
        .custom-scrollbar::-webkit-scrollbar-thumb:hover { background: #60a5fa; }
        
        /* ===== KHUNG ỨNG DỤNG CỐ ĐỊNH TRONG CỬA SỔ: tiêu đề trên - nội dung giữa (cuộn riêng từng cột) - thanh nút dưới ===== */
        html, body { height: 100%; overflow: hidden !important; }
        .q-layout, .q-page-container, .q-page { height: 100vh !important; min-height: 0 !important; }
        .nicegui-content { padding: 0 !important; gap: 0 !important; height: 100vh !important; max-height: 100vh;
            overflow: hidden !important; display: flex !important; flex-direction: column !important;
            flex-wrap: nowrap !important; align-items: stretch !important; }
        .rsp-main { flex: 1 1 auto; min-height: 0; width: 100%; max-width: 1500px; margin: 0 auto; display: flex; gap: 18px; padding: 16px 16px 12px; overflow: hidden; }
        .rsp-col { flex: 1 1 0; min-width: 0; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 16px; padding-right: 6px; }
        .rsp-col > * { flex-shrink: 0; }
        .rsp-queue { flex: 1 0 300px !important; min-height: 300px; }
        .rsp-log { flex: 0 0 150px !important; }
        /* Cửa sổ hẹp: 2 cột xếp chồng, cuộn cả vùng giữa; thanh nút dưới vẫn luôn hiện */
        @media (max-width: 980px) {
            .rsp-main { flex-direction: column; overflow-y: auto; }
            .rsp-col { flex: 0 0 auto; overflow: visible; padding-right: 0; }
            .rsp-queue { flex: 0 0 auto !important; height: 340px; }
        }
        .q-field__control { background: #0f172a !important; border-radius: 8px !important; }
        .q-field__native { color: #f8fafc !important; font-family: "Inter", sans-serif; font-size: 14px; font-weight: 600;}
        .q-field--outlined .q-field__control:before { border: 1px solid #334155 !important; }
        .q-field--outlined .q-field__control:after { border: 1px solid #3b82f6 !important; }
        
        .q-menu { background: #1e293b !important; border: 1px solid #334155 !important; border-radius: 8px; box-shadow: 0 10px 25px rgba(0,0,0,0.5) !important; padding: 4px;}
        .q-item { color: #cbd5e1 !important; border-radius: 6px; margin: 2px; font-weight: 500;}
        .q-item:hover, .q-item.q-manual-focusable--focused { background: #3b82f6 !important; color: #ffffff !important; }
        </style>
    ''')

    ui.add_head_html('''
        <style>
        :root { --pv-h: clamp(230px, 34vh, 480px); }
        body {
            background:
                radial-gradient(1100px 520px at 8% -8%, rgba(59,130,246,.20), transparent 60%),
                radial-gradient(900px 480px at 100% 0%, rgba(99,102,241,.18), transparent 55%),
                #0b1220 !important;
        }
        .app-header { background: linear-gradient(90deg, rgba(30,41,59,.96), rgba(23,33,56,.96)); border-bottom: 1px solid rgba(71,85,105,.6); backdrop-filter: blur(6px); }
        .logo-badge { width: 40px; height: 40px; border-radius: 12px; display: flex; align-items: center; justify-content: center;
            background: linear-gradient(135deg, #3b82f6, #8b5cf6); box-shadow: 0 6px 18px rgba(99,102,241,.45); }
        .app-title { font-size: 17px; font-weight: 800; letter-spacing: 2.5px; line-height: 1.1;
            background: linear-gradient(90deg, #93c5fd, #c4b5fd); -webkit-background-clip: text; background-clip: text; color: transparent; }
        .ver-pill { font-size: 11px; font-weight: 700; letter-spacing: 1.5px; padding: 4px 12px; border-radius: 999px;
            color: #93c5fd; background: rgba(59,130,246,.12); border: 1px solid rgba(96,165,250,.35); }
        .btn-update { border-radius: 999px !important; }
        .marquee-container { background: rgba(15,23,42,.85); border-bottom: 1px solid rgba(51,65,85,.7); padding: 6px 0; box-shadow: none; }
        .marquee-content { animation-duration: 55s; font-size: 12.5px; font-weight: 500; letter-spacing: .3px; color: #7dd3fc; }
        .pro-card { background: linear-gradient(180deg, rgba(30,41,59,.94), rgba(22,32,50,.94)) !important; border: 1px solid rgba(71,85,105,.55) !important;
            border-radius: 18px !important; box-shadow: 0 14px 32px -14px rgba(0,0,0,.65), inset 0 1px 0 rgba(255,255,255,.04) !important; }
        .pro-card:hover { border-color: rgba(96,165,250,.45) !important; }
        .step-badge { width: 28px; height: 28px; border-radius: 9px; display: flex; align-items: center; justify-content: center;
            font-size: 13px; font-weight: 800; color: #fff; background: linear-gradient(135deg, #3b82f6, #6366f1); box-shadow: 0 4px 12px rgba(59,130,246,.4); }
        .list-row { border-radius: 12px; }
        .btn-main { border-radius: 12px !important; letter-spacing: .5px; }

        /* ===== Bố cục toàn màn hình: màn rộng = 3 cột, vừa = 2 cột, hẹp = 1 cột ===== */
        .rsp-main { display: grid !important; grid-template-columns: repeat(3, minmax(0, 1fr)); grid-template-rows: minmax(0, 1fr);
            max-width: 2400px; gap: 20px; padding: 18px 22px 16px; }
        .rsp-left { display: contents; }
        .rsp-col { padding-right: 6px; }
        .rsp-log { flex: 0 0 210px !important; }
        @media (max-width: 1499px) {
            .rsp-main { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; padding: 14px 14px 10px; }
            .rsp-left { display: flex; flex-direction: column; gap: 16px; min-height: 0; overflow-y: auto; padding-right: 6px; }
            .rsp-left > .rsp-col { flex: 0 0 auto; overflow: visible; padding-right: 0; }
        }
        @media (max-width: 980px) {
            .rsp-main { display: flex !important; flex-direction: column; overflow-y: auto; }
            .rsp-left { overflow: visible; padding-right: 0; flex: 0 0 auto; }
        }
        </style>
    ''')

    # ---------- CẬP NHẬT PHẦN MỀM ----------
    up_state = {'m': None, 'full': False}
    with ui.dialog() as dlg_up, ui.card().classes('pro-card p-6 min-w-[460px] max-w-[580px]'):
        ui.label('CẬP NHẬT PHẦN MỀM').classes('text-xs font-bold text-blue-400 tracking-widest uppercase mb-2')
        lbl_up_title = ui.label('').classes('text-base font-bold text-white')
        lbl_up_notes = ui.label('').classes('text-[13px] text-slate-300 whitespace-pre-line mb-2')
        up_progress = ui.linear_progress(show_value=False).props('indeterminate').classes('w-full')
        up_progress.set_visibility(False)
        with ui.row().classes('w-full justify-end gap-2 mt-2'):
            btn_up_close = ui.button('Đóng', on_click=dlg_up.close).props('flat no-caps')
            btn_up_go = ui.button('Cập nhật ngay', icon='system_update', on_click=lambda: thuc_hien_cap_nhat()).props('unelevated no-caps').classes('btn-main')
            btn_up_go.set_visibility(False)

    def _hien_dialog(tieu_de, noi_dung='', co_nut=False):
        lbl_up_title.text = tieu_de; lbl_up_notes.text = noi_dung
        up_progress.set_visibility(False); btn_up_go.set_visibility(co_nut)
        dlg_up.open()

    async def kiem_tra_cap_nhat_ui(chu_dong=True):
        btn_update.disable()
        try:
            m = await run.io_bound(kiem_tra_cap_nhat)
        except Exception as e:
            if chu_dong: _hien_dialog('Không kiểm tra được cập nhật', str(e))
            return
        finally:
            btn_update.enable()
        up_state['m'] = m
        if not m.get('_co_ban_moi'):
            if chu_dong: _hien_dialog(f'Bạn đang dùng bản mới nhất (V{APP_VERSION})')
            return
        btn_update.text = f"Cập nhật V{m.get('version')}"; btn_update.props('color=accent')
        ghi_chu = m.get('notes', '')
        if int(m.get('min_launcher', 0) or 0) > LAUNCHER_VERSION:
            up_state['full'] = True; btn_up_go.text = 'Mở trang tải'
            tieu_de = f"Có bản mới V{m.get('version')} - cần tải bộ cài đầy đủ"
            ghi_chu += "\n\n(Bản này thay đổi thành phần lõi nên không cập nhật nhanh được.)"
        else:
            up_state['full'] = False; btn_up_go.text = 'Cập nhật ngay'
            tieu_de = f"Có bản mới V{m.get('version')} (đang dùng V{APP_VERSION})"
        if chu_dong:
            _hien_dialog(tieu_de, ghi_chu, True)
        else:
            ui.notify(f"Có bản cập nhật mới V{m.get('version')} - bấm nút Cập nhật ở góc trên.", type='info', position='top', timeout=8000)

    async def thuc_hien_cap_nhat():
        m = up_state.get('m')
        if not m: return
        if up_state.get('full'):
            if m.get('full_url'): webbrowser.open(m['full_url'])
            return
        if app_state.get('is_rendering', False):
            ui.notify('Đang render - hãy đợi xong rồi cập nhật.', type='warning', position='top'); return
        btn_up_go.disable(); btn_up_close.disable()
        lbl_up_title.text = f"Đang tải V{m.get('version')}..."; up_progress.set_visibility(True)
        try:
            await run.io_bound(ap_dung_cap_nhat, m)
        except Exception as e:
            up_progress.set_visibility(False)
            lbl_up_title.text = 'Cập nhật thất bại (bản hiện tại vẫn giữ nguyên, dùng bình thường)'
            lbl_up_notes.text = str(e)
            btn_up_go.enable(); btn_up_close.enable()
            return
        lbl_up_title.text = 'Cập nhật xong! Đang khởi động lại...'
        await asyncio.sleep(1.5)
        khoi_dong_lai_app()

    with ui.row().classes('app-header w-full shrink-0 min-h-[64px] py-2 items-center justify-between px-4 sm:px-8 gap-2 flex-nowrap'):
        with ui.row().classes('items-center gap-3 flex-nowrap'):
            with ui.element('div').classes('logo-badge'):
                ui.icon('movie_filter', size='sm').classes('text-white')
            with ui.column().classes('gap-0'):
                ui.label('RENDER STUDIO PRO').classes('app-title whitespace-nowrap')
                ui.label('Dựng video nhạc hàng loạt • Lyric theo nhạc • Xuất bằng GPU').classes('hidden sm:block text-[11px] text-slate-400 whitespace-nowrap')
        with ui.row().classes('items-center gap-3 flex-nowrap'):
            ui.label(f'V{APP_VERSION}').classes('hidden md:block ver-pill whitespace-nowrap')
            btn_update = ui.button('Cập nhật', icon='system_update', on_click=lambda: kiem_tra_cap_nhat_ui(True)).props('unelevated dense no-caps size=sm color=primary').classes('px-3 btn-update')
            ui.button(icon='close', on_click=tat_phan_mem).props('flat round size="sm"').classes('text-slate-400 hover:bg-red-500/20 hover:text-red-400')

    with ui.element('div').classes('marquee-container shrink-0'):
        ui.label('✨ RENDER STUDIO PRO ✨ Ghép video nền, chuyển cảnh mượt, lyric chạy theo nhạc  •  Kéo thả Lời / Logo / Khung ngay trên khung xem trước, mỗi video trong hàng đợi có ô xem trước riêng  •  Ưu tiên dựng bằng GPU (NVENC), tự chuyển sang CPU khi cần  •  Chúc bạn lên xu hướng, triệu view! 🚀').classes('marquee-content')

    def tieu_de_buoc(so, tieu_de, mo_ta):
        with ui.row().classes('items-center gap-3 mb-4 flex-nowrap'):
            ui.label(str(so)).classes('step-badge shrink-0')
            with ui.column().classes('gap-0'):
                ui.label(tieu_de).classes('text-[13px] font-bold text-slate-100 tracking-wide uppercase')
                ui.label(mo_ta).classes('text-[11px] text-slate-500')

    # Khung ứng dụng: 2 cột (mỗi cột tự cuộn riêng) + thanh nút cố định ở đáy. Cửa sổ hẹp -> xếp chồng 1 cột.
    with ui.element('div').classes('rsp-main'):

        with ui.element('div').classes('rsp-left'):
            with ui.element('div').classes('rsp-col custom-scrollbar') as col_a:

                with ui.card().classes('w-full p-5 pro-card flex-col'):
                    tieu_de_buoc(1, 'Kho tài nguyên', 'Đặt tên, chọn thư mục lưu, video nền và nhạc')

                    input_ten = ui.input('Tên Video', value='video1').classes('w-full mb-3').props('dark outlined dense')
                    with ui.row().classes('w-full gap-2 mb-5 items-center flex-nowrap'):
                        lbl_out = ui.input('Thư mục lưu', value=app_state['output_dir']).classes('grow min-w-0').props('dark outlined dense readonly')
                        lbl_out.tooltip('Thư mục chứa video sau khi render')
                        async def pick_out_dir():
                            res = await run.io_bound(get_file_safe_isolated, "Chọn thư mục lưu", "", False, True)
                            if res: app_state['output_dir'] = res; lbl_out.value = res
                            elif LAST_DIALOG_ERROR: ui.notify(f'Không mở được hộp thoại chọn thư mục: {LAST_DIALOG_ERROR}', type='negative', position='top', timeout=8000)
                        ui.button(icon='folder_open', on_click=pick_out_dir).props('outline color="primary"').classes('h-[40px] w-[40px] border-[#334155] hover:border-blue-400')

                    row_refs = {}
                    def _reset_row(key):
                        if key in row_refs:
                            ls, ic = row_refs[key]
                            ls.text = "Chưa có dữ liệu"; ic.classes(replace='text-slate-500')

                    def cap_nhat_nhan_chuan(lbl):
                        fl = app_state['nhac_chuan_folders']
                        ten = ", ".join((os.path.basename(f_) or f_) for f_ in fl[:3]) + (f" +{len(fl) - 3}" if len(fl) > 3 else "")
                        lbl.text = f"Đã nạp {len(app_state['ds_nhac_chuan'])} bài • {len(fl)} thư mục: {ten}"

                    MUC_NHAC = {'nhac_chuan': ('Nhạc Chuẩn', 'text-cyan-400'), 'nhac_hay': ('Nhạc Ưu Tiên', 'text-amber-400'),
                                'nhac_thuong': ('Nhạc Phụ', 'text-emerald-400'), 'nhac_suno': ('Nhạc Suno', 'text-pink-400')}

                    def cap_nhat_muc_nhac(loai):
                        """Cập nhật dòng trạng thái + màu icon của 1 mục nhạc theo danh sách hiện tại."""
                        ds = app_state[STATE_KEY[loai]]
                        if not ds:
                            _reset_row(loai); return
                        lbl, icon_el = row_refs[loai]
                        if loai == 'nhac_chuan':
                            cap_nhat_nhan_chuan(lbl)
                        else:
                            thu_muc = list(dict.fromkeys(os.path.basename(os.path.dirname(f_)) for f_ in ds))
                            ten = ", ".join(thu_muc[:3]) + (f" +{len(thu_muc) - 3}" if len(thu_muc) > 3 else "")
                            lbl.text = f"Đã nạp {len(ds)} bài • {ten}"
                        icon_el.classes(replace=MUC_NHAC[loai][1])

                    def them_nhac(loai, thu_muc):
                        """Quét thư mục và CỘNG THÊM các bài chưa có vào mục nhạc (không thay danh sách cũ)."""
                        thu_muc = os.path.normpath(thu_muc)
                        files = [os.path.normpath(f_) for f_ in quet_nhac_trong_thu_muc(thu_muc)]
                        if not files:
                            ui.notify(f'Không thấy file nhạc nào trong "{thu_muc}" (đã quét cả thư mục con). Hỗ trợ: mp3, wav, m4a, flac, aac, ogg, wma, opus.', type='warning', position='top', timeout=6000)
                            return
                        key = STATE_KEY[loai]
                        da_co = set(app_state[key])
                        moi = [f_ for f_ in files if f_ not in da_co]
                        if not moi:
                            ui.notify('Các bài trong thư mục này đã có trong danh sách rồi.', type='info', position='top')
                            return
                        app_state[key] = app_state[key] + moi
                        if loai == 'nhac_chuan':
                            for f_ in moi: CHUAN_NHOM[f_] = thu_muc
                            if thu_muc not in app_state['nhac_chuan_folders']:
                                app_state['nhac_chuan_folders'].append(thu_muc)
                            app_state['chuan_idx'] = 0
                        cap_nhat_muc_nhac(loai)
                        ui.notify(f'Đã thêm {len(moi)} bài • Tổng {len(app_state[key])} bài', type='positive', position='top')

                    # ---------- Danh sách tên bài: xóa từng bài / nhiều bài đã tick ----------
                    ds_state = {'loai': None, 'chon': set()}
                    with ui.dialog() as dlg_ds, ui.card().classes('w-[720px] max-w-[95vw] p-0 pro-card gap-0'):
                        with ui.row().classes('w-full px-5 py-3 bg-[#1e293b] border-b border-[#334155] items-center justify-between flex-nowrap'):
                            lbl_ds_title = ui.label('').classes('text-xs font-bold text-blue-400 tracking-widest uppercase')
                            ui.button(icon='close', on_click=lambda: dlg_ds.close()).props('flat round size="sm" color="slate-400"')
                        inp_ds_tim = ui.input('Tìm tên bài', on_change=lambda e: ve_ds_nhac()).props('dark outlined dense clearable').classes('w-full px-4 pt-3')
                        ds_body = ui.column().classes('w-full max-h-[55vh] overflow-y-auto flex-nowrap custom-scrollbar gap-1 px-4 py-3')
                        with ui.row().classes('w-full px-4 py-3 border-t border-[#334155] justify-end gap-2'):
                            btn_ds_xoa = ui.button('Xóa bài đã chọn', icon='delete', on_click=lambda: xoa_bai(list(ds_state['chon']))).props('unelevated no-caps color="negative"')

                    def _cap_nhat_nut_xoa():
                        n = len(ds_state['chon'])
                        btn_ds_xoa.text = f'Xóa {n} bài đã chọn' if n else 'Xóa bài đã chọn'
                        btn_ds_xoa.set_enabled(n > 0)

                    def _tick_bai(path, co_chon):
                        if co_chon: ds_state['chon'].add(path)
                        else: ds_state['chon'].discard(path)
                        _cap_nhat_nut_xoa()

                    def ve_ds_nhac():
                        loai = ds_state['loai']
                        if not loai: return
                        ds = app_state[STATE_KEY[loai]]
                        tu_khoa = (inp_ds_tim.value or '').strip().lower()
                        lbl_ds_title.text = f'{MUC_NHAC[loai][0]} • {len(ds)} bài'
                        ds_body.clear()
                        with ds_body:
                            hien = [f_ for f_ in ds if tu_khoa in os.path.basename(f_).lower()]
                            if not hien:
                                ui.label('Không có bài nào.').classes('text-[12px] text-slate-400')
                            for stt, f_ in enumerate(hien, 1):
                                with ui.row().classes('w-full items-center gap-2 px-2 py-1 rounded-lg bg-[#0f172a] flex-nowrap'):
                                    ui.checkbox(value=f_ in ds_state['chon'], on_change=lambda e, p=f_: _tick_bai(p, e.value)).props('dark dense')
                                    ui.label(f'{stt:02d}').classes('font-mono text-[12px] text-slate-500 w-8 shrink-0')
                                    with ui.column().classes('gap-0 grow min-w-0'):
                                        ui.label(os.path.basename(f_)).classes('text-[13px] text-slate-100 w-full truncate')
                                        ui.label(os.path.dirname(f_)).classes('text-[10px] text-slate-500 w-full truncate')
                                    ui.button(icon='delete_outline', on_click=lambda p=f_: xoa_bai([p])).props('flat round size="sm" color="negative"').tooltip('Xóa bài này khỏi danh sách')
                        _cap_nhat_nut_xoa()

                    def xoa_bai(ds_xoa):
                        """Chỉ gỡ khỏi danh sách trong app, KHÔNG xóa file trên máy."""
                        loai = ds_state['loai']
                        if not loai or not ds_xoa: return
                        bo = set(ds_xoa)
                        key = STATE_KEY[loai]
                        app_state[key] = [f_ for f_ in app_state[key] if f_ not in bo]
                        ds_state['chon'] -= bo
                        if loai == 'nhac_chuan':
                            for f_ in bo: CHUAN_NHOM.pop(f_, None)
                            con = {CHUAN_NHOM.get(f_) for f_ in app_state[key]}
                            app_state['nhac_chuan_folders'] = [t for t in app_state['nhac_chuan_folders'] if t in con]
                            app_state['chuan_idx'] = 0
                        cap_nhat_muc_nhac(loai)
                        ui.notify(f'Đã gỡ {len(bo)} bài khỏi danh sách (file trên máy vẫn còn).', type='info', position='top')
                        ve_ds_nhac()

                    def mo_ds_nhac(loai):
                        if not app_state[STATE_KEY[loai]]:
                            ui.notify(f'{MUC_NHAC[loai][0]} chưa có bài nào.', type='warning', position='top')
                            return
                        ds_state['loai'] = loai
                        ds_state['chon'] = set()
                        inp_ds_tim.value = ''
                        ve_ds_nhac()
                        dlg_ds.open()

                    async def pick_file(loai, btn, lbl, icon_el):
                        btn.disable()
                        try:
                            if loai == 'video_auto':
                                loai = 'video_don' if tg_video.value == 'don' else 'video'
                            if loai == 'video':
                                res = await run.io_bound(get_file_safe_isolated, "Chọn Video Nền", "*.mp4 *.mov")
                                if res:
                                    app_state['ds_video'] = list(res); app_state['video_don'] = []; _reset_row('video_don')
                                    lbl.text = f"Đã nạp {len(res)} video (gộp thành 1)"; icon_el.classes(replace='text-blue-400')
                            elif loai == 'video_don':
                                res = await run.io_bound(get_file_safe_isolated, "Chọn 1 hoặc nhiều Video (mỗi video chạy xuyên suốt)", "*.mp4 *.mov")
                                if res:
                                    app_state['video_don'] = list(res); app_state['ds_video'] = []; _reset_row('video')
                                    lbl.text = (f"Xuyên suốt: {os.path.basename(res[0])}" if len(res) == 1
                                                else f"Đã nạp {len(res)} video • mỗi video = 1 dự án riêng")
                                    icon_el.classes(replace='text-blue-400')
                            elif loai in MUC_NHAC:
                                res = await run.io_bound(get_file_safe_isolated, f"Chọn Thư Mục {MUC_NHAC[loai][0]} (bấm + nhiều lần để thêm)", "", False, True)
                                if res: them_nhac(loai, res)
                            elif loai == 'intro':
                                res = await run.io_bound(get_file_safe_isolated, "Chọn Video Intro (chọn được nhiều intro cùng lúc)", "*.mp4 *.mov", True)
                                if res:
                                    cu = list(app_state.get('ds_intro', []))
                                    for f_ in res:
                                        if f_ not in cu: cu.append(f_)
                                    app_state['ds_intro'] = cu
                                    app_state['intro_hang_doi'] = []; app_state['intro_idx'] = 0
                                    lbl.text = (f"Đã nạp: {os.path.basename(cu[0])}" if len(cu) == 1 else f"Đã nạp {len(cu)} intro • mỗi video dùng 1 intro")
                                    icon_el.classes(replace='text-purple-400')
                            elif loai == 'outro':
                                res = await run.io_bound(get_file_safe_isolated, "Chọn Video Outro", "*.mp4 *.mov", False)
                                if res: app_state['file_outro'] = res; lbl.text = "Đã nạp Outro"; icon_el.classes(replace='text-purple-400')
                            elif loai == 'khung':
                                res = await run.io_bound(get_file_safe_isolated, "Chọn Khung PNG (chọn được nhiều khung cùng lúc)", "*.png", True)
                                if res:
                                    cu = list(app_state.get('ds_khung', []))
                                    for f_ in res:
                                        if f_ not in cu: cu.append(f_)
                                    app_state['ds_khung'] = cu
                                    lbl.text = (f"Đã nạp: {os.path.basename(cu[0])}" if len(cu) == 1 else f"Đã nạp {len(cu)} khung")
                                    icon_el.classes(replace='text-cyan-400')
                            elif loai == 'logo':
                                res = await run.io_bound(get_file_safe_isolated, "Chọn Logo kênh", "*.png *.jpg *.jpeg *.webp", False)
                                if res: app_state['file_logo'] = res; lbl.text = f"Đã nạp: {os.path.basename(res)}"; icon_el.classes(replace='text-cyan-400')
                        finally:
                            btn.enable()
                            if LAST_DIALOG_ERROR:
                                ui.notify(f'Không mở được hộp thoại chọn file: {LAST_DIALOG_ERROR}', type='negative', position='top', timeout=8000)

                    def nhom(title, icon_name):
                        """Khung nhóm: luôn nằm cạnh nhau, chia đều bề ngang và co giãn theo cửa sổ (không xuống hàng)."""
                        col = ui.column().classes('flex-1 basis-0 min-w-0 gap-2 p-3 rounded-xl border border-[#334155] bg-[#0f172a]/50')
                        with col:
                            with ui.row().classes('items-center gap-2 mb-1 flex-nowrap'):
                                ui.icon(icon_name, size='xs').classes('text-blue-400')
                                ui.label(title).classes('text-[11px] font-bold text-slate-300 tracking-widest uppercase')
                        return col

                    def media_row(title, type_key, icon_name, is_folder=False):
                        # Mỗi mục gọn trên 1 dòng: [icon] [tên + trạng thái] [nút chọn] [nút xoá]
                        with ui.row().classes('w-full items-center gap-3 px-3 py-2 list-row flex-nowrap'):
                            ic = ui.icon(icon_name, size='sm').classes('text-slate-500 transition-colors shrink-0')
                            with ui.column().classes('gap-0 grow min-w-0'):
                                ui.label(title).classes('font-semibold text-[13px] text-slate-100 w-full truncate')
                                lbl_status = ui.label('Chưa có dữ liệu').classes('text-[11px] text-slate-400 w-full truncate')
                            with ui.row().classes('gap-1 shrink-0 flex-nowrap'):
                                btn_chon = ui.button(icon='add').props('flat round color="primary" size="sm"').classes('bg-[#1e293b] border border-[#334155] hover:border-blue-400 hover:bg-blue-500/10').tooltip('Chọn')
                                btn_chon.on_click(lambda tk=type_key, bc=btn_chon, ls=lbl_status, i=ic: pick_file(tk, bc, ls, i))
                                if type_key in MUC_NHAC:
                                    ui.button(icon='list', on_click=lambda tk=type_key: mo_ds_nhac(tk)).props('flat round color="primary" size="sm"').classes('bg-[#1e293b] border border-[#334155]').tooltip('Xem tên bài / xóa từng bài')
                                def xoa_file(tk=type_key, ls=lbl_status, i=ic):
                                    key = STATE_KEY.get(tk, tk)
                                    if tk == 'video_auto': app_state['video_don'] = []
                                    if tk == 'khung': app_state['khung_moc'] = []
                                    if tk == 'nhac_chuan':
                                        app_state['nhac_chuan_folders'] = []; app_state['chuan_idx'] = 0
                                        for f_ in app_state['ds_nhac_chuan']: CHUAN_NHOM.pop(f_, None)
                                    app_state[key] = [] if key in ['ds_video', 'ds_nhac_hay', 'ds_nhac_chuan', 'ds_nhac_thuong', 'ds_nhac_suno', 'ds_khung', 'ds_intro'] else ""; ls.text = "Chưa có dữ liệu"; i.classes(replace='text-slate-500')
                                ui.button(icon='close').props('flat round color="slate-500" size="sm"').classes('hover:bg-red-500/20 hover:text-red-400').on_click(xoa_file).tooltip('Xoá tất cả')
                        row_refs[type_key] = (lbl_status, ic)
                        return lbl_status

                    # ---------- Xem trước: đối chiếu Nhạc Chuẩn <-> Nhạc Ưu Tiên ----------
                    with ui.dialog() as dlg_xem, ui.card().classes('w-[860px] max-w-[95vw] p-0 pro-card'):
                        with ui.row().classes('w-full px-5 py-3 bg-[#1e293b] border-b border-[#334155] items-center justify-between flex-nowrap'):
                            with ui.row().classes('items-center gap-2'):
                                ui.icon('compare_arrows', size='sm').classes('text-blue-400')
                                ui.label('ĐỐI CHIẾU NHẠC CHUẨN ↔ ƯU TIÊN').classes('text-xs font-bold text-blue-400 tracking-widest uppercase')
                            ui.button(icon='close', on_click=lambda: dlg_xem.close()).props('flat round size="sm" color="slate-400"')
                        lbl_xem_tom_tat = ui.label('').classes('px-5 pt-3 text-[12px] font-semibold text-slate-200')
                        lbl_xem_ghi_chu = ui.label('').classes('px-5 pb-1 text-[11px] text-slate-500 leading-snug')
                        xem_body = ui.column().classes('w-full max-h-[60vh] overflow-y-auto custom-scrollbar gap-1 px-4 pb-4')

                    def _ten_bai(pth):
                        return os.path.splitext(os.path.basename(pth))[0]

                    def mo_xem_truoc_nhac():
                        hay = list(app_state['ds_nhac_hay'])
                        # đối chiếu TẤT CẢ thư mục Chuẩn, mỗi thư mục một nhóm (theo thứ tự đã thêm)
                        so_tm = len({CHUAN_NHOM.get(p, '') for p in app_state['ds_nhac_chuan']})
                        cac_nhom = [sorted(chon_mot_thu_muc_chuan(app_state['ds_nhac_chuan'], i), key=lambda x: _ten_bai(x).lower()) for i in range(so_tm)]
                        chuan = [c for ds in cac_nhom for c in ds]
                        if not chuan and not hay:
                            ui.notify('Chưa có Nhạc Chuẩn / Ưu Tiên để xem. Hãy chọn thư mục nhạc trước.', type='warning', position='top')
                            return
                        ordered, khop = ghep_thu_tu_chuan(chuan, hay)
                        khop_nguoc = {c: u for u, c in khop.items()}
                        def dong(stt, trai, phai, lop_trai='text-[13px] text-slate-100', lop_phai='text-[13px] text-slate-100'):
                            with ui.row().classes('w-full items-center gap-3 px-3 py-1.5 rounded-lg bg-[#0f172a] flex-nowrap'):
                                ui.label(f'{stt:02d}').classes('font-mono text-[12px] text-slate-500 w-8 shrink-0')
                                ui.label(trai).classes(lop_trai + ' truncate basis-0 grow min-w-0')
                                ui.label(phai).classes(lop_phai + ' truncate basis-0 grow min-w-0')
                        vang = 'text-[12px] text-amber-400'
                        xem_body.clear()
                        with xem_body:
                            with ui.row().classes('w-full items-center gap-3 px-3 py-1 flex-nowrap'):
                                ui.label('#').classes('text-[10px] font-bold text-slate-500 w-8 shrink-0')
                                ui.label('NHẠC CHUẨN').classes('text-[10px] font-bold text-cyan-300 tracking-wider basis-0 grow min-w-0')
                                ui.label('NHẠC ƯU TIÊN (trùng)').classes('text-[10px] font-bold text-amber-300 tracking-wider basis-0 grow min-w-0')
                            for so, ds in enumerate(cac_nhom, 1):
                                tm = CHUAN_NHOM.get(ds[0], '') or os.path.dirname(ds[0])
                                ten_tm = os.path.join(os.path.basename(os.path.dirname(tm)), os.path.basename(tm))
                                ui.label(f'Thư mục Chuẩn {so}: {ten_tm} • {len(ds)} bài').classes('text-[11px] font-bold text-cyan-300 px-3 pt-2')
                                for stt, c in enumerate(ds, 1):
                                    u = khop_nguoc.get(c)
                                    if u: dong(stt, _ten_bai(c), _ten_bai(u))
                                    else: dong(stt, _ten_bai(c), '— không có bài trùng bên Ưu Tiên —' if hay else '', lop_phai=vang)
                            thua = [u for u in ordered if u not in khop]
                            if thua:
                                ui.label('Bài Ưu Tiên chưa có cặp').classes('text-[11px] font-bold text-amber-300 px-3 pt-2')
                                for stt, u in enumerate(thua, 1):
                                    dong(stt, '— không có bài trùng bên Chuẩn —' if chuan else '', _ten_bai(u), lop_trai=vang)
                        lbl_xem_tom_tat.text = f'Chuẩn {len(chuan)} bài / {so_tm} thư mục  •  Ưu Tiên {len(hay)} bài  •  Trùng khớp {len(khop)} cặp'
                        lbl_xem_ghi_chu.text = ('Mỗi nhóm xếp A→Z cho dễ đối chiếu. Khi render, mỗi list nhạc chỉ lấy 1 thư mục Chuẩn (list kế tiếp sang thư mục kế tiếp), '
                                                'bài Ưu Tiên đi theo đúng thứ tự của bài trùng tên bên Chuẩn. Dòng vàng = bài chưa có cặp.')
                        dlg_xem.open()

                    with ui.row().classes('w-full gap-3 items-stretch flex-nowrap'):
                        with nhom('Video nền', 'movie_creation'):
                            class _CheDoVideo:
                                value = 'gop'
                            tg_video = _CheDoVideo()
                            mode_cards = {}
                            MODE_INFO = {
                                'gop': ('Chọn nhiều video, hệ thống ghép nối thành 1 clip nền (có chuyển cảnh).', 'Chọn nhiều video (giữ Ctrl/Shift)'),
                                'don': ('Chọn 1 hoặc nhiều video. Mỗi video chạy lặp liền mạch (không chuyển cảnh) và thành 1 video riêng trong hàng đợi, đặt tên theo thứ tự.', 'Chọn 1 hoặc nhiều video'),
                            }
                            def _ve_lai_che_do():
                                for k, (card, ic, chk) in mode_cards.items():
                                    active = (tg_video.value == k)
                                    card.classes(replace='grow basis-[120px] min-w-0 gap-1 p-3 rounded-xl cursor-pointer transition-all relative border ' + ('border-blue-400 bg-blue-500/10' if active else 'border-[#334155] bg-[#0f172a] hover:border-slate-500'))
                                    ic.classes(replace='text-blue-400' if active else 'text-slate-500')
                                    chk.set_visibility(active)
                                lbl_mode_hint.text = MODE_INFO[tg_video.value][0]
                            def chon_che_do_video(k):
                                if tg_video.value == k: return
                                tg_video.value = k
                                app_state['video_don'] = []; app_state['ds_video'] = []; _reset_row('video_auto')
                                _ve_lai_che_do()
                            ui.label('CÁCH DÙNG VIDEO NỀN').classes('text-[10px] font-bold text-slate-400 tracking-wider')
                            with ui.row().classes('w-full gap-2'):
                                for _k, _icon, _title, _sub in [('gop', 'view_carousel', 'Gộp nhiều video', 'Ghép thành 1 clip'),
                                                                ('don', 'repeat_one', 'Video xuyên suốt', 'Mỗi video = 1 dự án')]:
                                    with ui.column().classes('grow basis-[120px] min-w-0 gap-1 p-3 rounded-xl cursor-pointer border border-[#334155] bg-[#0f172a]') as _card:
                                        _ic = ui.icon(_icon, size='sm').classes('text-slate-500')
                                        ui.label(_title).classes('text-[12px] font-bold text-slate-100 leading-tight')
                                        ui.label(_sub).classes('text-[10px] text-slate-400 leading-tight')
                                        _chk = ui.icon('check_circle', size='xs').classes('absolute top-2 right-2 text-blue-400')
                                    _card.on('click', lambda k=_k: chon_che_do_video(k))
                                    mode_cards[_k] = (_card, _ic, _chk)
                            lbl_mode_hint = ui.label('').classes('text-[11px] text-slate-500 mb-1 leading-snug')
                            _ve_lai_che_do()
                            media_row('Video Nền', 'video_auto', 'movie')
                            media_row('Video Intro (nhiều intro)', 'intro', 'play_circle')
                            def _doi_che_do_intro(e):
                                app_state['intro_mode'] = e.value or 'xoay'
                                app_state['intro_hang_doi'] = []; app_state['intro_idx'] = 0
                            with ui.row().classes('w-full items-center gap-2 px-1 flex-nowrap'):
                                ui.select({'xoay': 'Xoay vòng ngẫu nhiên', 'thu_tu': 'Lần lượt theo thứ tự đã chọn'}, value=app_state.get('intro_mode', 'xoay'),
                                          label='Cách chia intro cho các video', on_change=_doi_che_do_intro).props('dark outlined dense').classes('grow basis-0 min-w-0')
                            ui.label('Chọn được nhiều intro cùng lúc (Ctrl/Shift) và bấm + thêm nữa để bổ sung. Mỗi video trong hàng đợi nhận 1 intro; muốn đổi intro riêng cho từng video thì chỉnh ngay trong DANH SÁCH RENDER (trước khi bấm Bắt đầu).').classes('text-[11px] text-slate-500 leading-snug -mt-1')
                            media_row('Video Outro', 'outro', 'stop_circle')
                            media_row('Khung PNG (nhiều khung, chỉ video nền)', 'khung', 'filter_frames')
                            with ui.row().classes('w-full items-center gap-2 px-1'):
                                sel_khung_kieu = ui.select(KHUNG_KIEU, value=app_state.get('khung_kieu', 'mot'), label='Cách dùng khung', on_change=lambda e: _doi_khung_kieu(e.value)).props('dark outlined dense').classes('grow basis-[190px] min-w-0')
                                num_khung_giay = ui.number('Đổi sau (giây), trống = chia đều', value=app_state.get('khung_giay'), min=1, max=7200, step=5, format='%.0f',
                                                           on_change=lambda e: app_state.__setitem__('khung_giay', float(e.value) if e.value else None)).props('dark outlined dense').classes('grow basis-[110px] min-w-0')
                                btn_khung_moc = ui.button('Đặt thời điểm từng khung', icon='schedule', on_click=lambda: mo_lich_khung(None)).props('outline no-caps dense color="primary"').classes('border-[#334155] px-3')
                            hang_doi_khung = ui.row().classes('w-full items-center gap-2 px-1 flex-nowrap')
                            with hang_doi_khung:
                                ui.select(list(DOI_KHUNG), value=app_state.get('khung_doi', 'Mờ dần êm'), label='Hiệu ứng khi đổi khung', on_change=lambda e: app_state.__setitem__('khung_doi', e.value or 'Mờ dần êm')).props('dark outlined dense').classes('grow basis-0 min-w-0')
                                ui.number('Đổi trong (giây)', value=app_state.get('khung_tg_doi', 0.8), min=0.2, max=3, step=0.1, format='%.1f', on_change=lambda e: app_state.__setitem__('khung_tg_doi', float(e.value)) if e.value else None).props('dark outlined dense').classes('w-[120px] shrink-0')
                            lbl_khung_gc = ui.label('').classes('text-[11px] text-slate-500 leading-snug -mt-1')

                            def _doi_khung_kieu(k=None):
                                if k: app_state['khung_kieu'] = k
                                k = app_state.get('khung_kieu', 'mot')
                                num_khung_giay.set_visibility(k == 'deu'); btn_khung_moc.set_visibility(k == 'moc'); hang_doi_khung.set_visibility(k != 'mot')
                                lbl_khung_gc.text = {
                                    'mot': 'Chọn được nhiều khung cùng lúc (Ctrl/Shift) và bấm + thêm nữa để bổ sung. Mỗi video trong hàng đợi dùng 1 khung, xoay vòng không lặp liền nhau.',
                                    'deu': 'Mỗi khung hiện 1 lần, không lặp lại. Để trống ô giây thì các khung chia đều cả video. Có gõ giây mà số khung không đủ phủ hết video thì app tự giãn đều ra, không đổi sớm. Muốn đổi đúng phút nào thì chọn "tự đặt thời điểm".',
                                    'bai': 'Sang bài hát mới thì đổi sang khung kế tiếp. Nhiều bài hơn khung thì chia đều số bài cho từng khung, không khung nào lặp lại.',
                                    'moc': ('Đang đặt: ' + mo_ta_lich_khung({'kieu': 'moc', 'moc': app_state['khung_moc']}) + '.') if app_state.get('khung_moc') else 'Bấm nút để chọn khung nào hiện từ phút nào đến phút nào.',
                                }[k] + ('' if k == 'mot' else ' Bước cuối phải dựng lại cả video nên lâu hơn dùng 1 khung.')

                            def lay_lich_khung():
                                """Lịch khung áp cho video mới thêm (None = mỗi video 1 khung như cũ)."""
                                k, ds = app_state.get('khung_kieu', 'mot'), [f for f in app_state.get('ds_khung', []) if os.path.exists(f)]
                                if k == 'mot' or not ds: return None
                                doi = {'doi': app_state.get('khung_doi', 'Mờ dần êm'), 'tg_doi': float(app_state.get('khung_tg_doi') or .8)}
                                if k == 'moc': return {'kieu': 'moc', 'moc': copy.deepcopy(app_state['khung_moc']), **doi} if app_state.get('khung_moc') else None
                                return {'kieu': k, 'ds': ds, 'giay': float(app_state.get('khung_giay') or 0), **doi}

                            # ---------- Hộp thoại đặt thời điểm từng khung (dùng chung: cài đặt chính và từng video trong hàng đợi) ----------
                            lk = {'d': None, 'hang': [], 'ds': []}
                            with ui.dialog() as dlg_khung, ui.card().classes('w-[760px] max-w-[95vw] p-5 gap-3 pro-card'):
                                lbl_lk = ui.label('').classes('text-sm font-bold text-blue-300')
                                with ui.row().classes('w-full gap-2 items-center'):
                                    sel_lk = ui.select({k: v for k, v in KHUNG_KIEU.items() if k != 'mot'}, value='moc', label='Cách đổi khung', on_change=lambda e: _ve_lk()).props('dark outlined dense').classes('grow basis-[220px] min-w-0')
                                    num_lk = ui.number('Mỗi khung (giây), trống = chia đều', value=None, min=1, max=7200, step=5, format='%.0f').props('dark outlined dense').classes('grow basis-[110px] min-w-0')
                                    btn_lk_deu = ui.button('Điền nhanh tất cả khung', icon='auto_fix_high', on_click=lambda: _dien_nhanh_lk()).props('outline no-caps dense color="primary"').classes('border-[#334155] px-3')
                                row_lk_doi = ui.row().classes('w-full gap-2 items-center flex-nowrap')
                                with row_lk_doi:
                                    sel_lk_doi = ui.select(list(DOI_KHUNG), value='Mờ dần êm', label='Hiệu ứng khi đổi khung').props('dark outlined dense').classes('grow basis-0 min-w-0')
                                    num_lk_tg = ui.number('Đổi trong (giây)', value=0.8, min=0.2, max=3, step=0.1, format='%.1f').props('dark outlined dense').classes('w-[130px] shrink-0')
                                hang_lk = ui.column().classes('w-full gap-2 max-h-[50vh] overflow-y-auto custom-scrollbar')
                                lbl_lk_gc = ui.label('').classes('text-[11px] text-slate-400 leading-snug')
                                with ui.row().classes('w-full justify-between'):
                                    btn_lk_them = ui.button('Thêm mốc', icon='add', on_click=lambda: _them_lk()).props('flat no-caps dense color="primary"')
                                    with ui.row().classes('gap-2'):
                                        btn_lk_bo = ui.button('Dùng lại 1 khung', on_click=lambda: _bo_lk()).props('flat no-caps dense color="red-400"')
                                        ui.button('Huỷ', on_click=lambda: dlg_khung.close()).props('flat no-caps dense color="slate-400"')
                                        ui.button('Lưu', icon='check', on_click=lambda: _luu_lk()).props('no-caps dense color="primary"').classes('px-4')

                            def _ve_lk():
                                moc = sel_lk.value == 'moc'
                                num_lk.set_visibility(sel_lk.value in ('moc', 'deu')); btn_lk_deu.set_visibility(moc); btn_lk_them.set_visibility(moc); hang_lk.set_visibility(moc)
                                lbl_lk_gc.text = ('Thời gian tính theo video hoàn chỉnh, gõ dạng phút:giây (ví dụ 1:30). Bỏ trống ô "Đến" thì khung hiện tới khi khung kế tiếp bắt đầu, hoặc tới hết video. '
                                                  'Hai khung trùng giờ thì khung bắt đầu sau nằm trên. Khung không đè lên Intro/Outro.') if moc else 'Mỗi khung hiện 1 lần, không lặp lại trong video.'
                                hang_lk.clear()
                                if not moc: return
                                with hang_lk:
                                    for h in lk['hang']:
                                        opts = {f: os.path.basename(f) for f in dict.fromkeys(lk['ds'] + [h['f']])}
                                        with ui.row().classes('w-full gap-2 items-center flex-nowrap'):
                                            ui.select(opts, value=h['f'], label='Khung', on_change=lambda e, h=h: h.__setitem__('f', e.value)).props('dark outlined dense').classes('grow basis-0 min-w-0')
                                            ui.input('Từ', value=h['a'], on_change=lambda e, h=h: h.__setitem__('a', e.value or '')).props('dark outlined dense').classes('w-[90px] shrink-0')
                                            ui.input('Đến', value=h['b'], on_change=lambda e, h=h: h.__setitem__('b', e.value or '')).props('dark outlined dense').classes('w-[90px] shrink-0')
                                            ui.button(icon='close', on_click=lambda h=h: _xoa_lk(h)).props('flat round dense size="sm" color="slate-400"')

                            def _xoa_lk(h):
                                lk['hang'] = [x for x in lk['hang'] if x is not h]; _ve_lk()

                            def _them_lk():
                                con = [f for f in lk['ds'] if f not in {h['f'] for h in lk['hang']}]
                                if not con:
                                    ui.notify('Đã dùng hết các khung. Mỗi khung chỉ hiện 1 lần trong video; muốn thêm mốc hãy nạp thêm khung.', type='info', position='top'); return
                                a = 0.0
                                for h in lk['hang']:      # mốc mới nối tiếp sau mốc cuối
                                    try: a = max(a, giay_tu_chu(h['b']) or ((giay_tu_chu(h['a']) or 0) + float(num_lk.value or 30)))
                                    except ValueError: pass
                                lk['hang'].append({'f': con[0], 'a': chu_tu_giay(a), 'b': ''}); _ve_lk()

                            def _dien_nhanh_lk():
                                n = float(num_lk.value or 30)
                                lk['hang'] = [{'f': f, 'a': chu_tu_giay(i * n), 'b': ''} for i, f in enumerate(lk['ds'])]; _ve_lk()

                            def mo_lich_khung(d):
                                """d = None: cài đặt chung cho video thêm sau này; d = 1 video trong hàng đợi: chỉ sửa video đó."""
                                lich = (d.get('khung_lich') if d else {'kieu': 'moc', 'moc': app_state.get('khung_moc') or []}) or {}
                                lk['d'] = d
                                lk['ds'] = list(dict.fromkeys([f for f in app_state.get('ds_khung', []) if os.path.exists(f)] + khung_trong_lich(lich) + ([d['file_khung']] if d and d.get('file_khung') else [])))
                                if not lk['ds']:
                                    ui.notify('Hãy nạp khung PNG trước (bấm dấu + ở mục Khung PNG).', type='warning', position='top'); return
                                lbl_lk.text = f"Khung theo thời điểm • {d['ten_file']}" if d else 'Khung theo thời điểm • áp cho các video thêm vào sau'
                                lk['hang'] = [{'f': m['f'], 'a': chu_tu_giay(m['a']), 'b': chu_tu_giay(m.get('b'))} for m in sorted(lich.get('moc') or [], key=lambda m: m['a'])]
                                if not lk['hang']: lk['hang'] = [{'f': lk['ds'][0], 'a': '0:00', 'b': ''}]
                                num_lk.value = float(lich.get('giay') or app_state.get('khung_giay') or 0) or None
                                sel_lk_doi.value = lich.get('doi') or app_state.get('khung_doi', 'Mờ dần êm'); num_lk_tg.value = float(lich.get('tg_doi') or app_state.get('khung_tg_doi') or .8)
                                row_lk_doi.set_visibility(bool(d)); sel_lk.set_visibility(bool(d)); btn_lk_bo.set_visibility(bool(d and d.get('khung_lich')))
                                sel_lk.value = lich.get('kieu') or 'moc'
                                _ve_lk(); dlg_khung.open()

                            def _bo_lk():
                                d = lk['d']; d['file_khung'] = (khung_trong_lich(d.get('khung_lich')) or [''])[0]; d['khung_lich'] = None
                                dlg_khung.close(); ve_lai_hang_doi()

                            def _luu_lk():
                                d, kieu = lk['d'], sel_lk.value
                                if kieu == 'moc':
                                    moc = []
                                    for i, h in enumerate(lk['hang'], 1):
                                        try: a, b = giay_tu_chu(h['a']) or 0.0, giay_tu_chu(h['b'])
                                        except ValueError:
                                            ui.notify(f'Dòng {i}: thời gian không đúng. Hãy gõ dạng phút:giây, ví dụ 1:30.', type='warning', position='top'); return
                                        if b is not None and b <= a:
                                            ui.notify(f'Dòng {i}: ô "Đến" phải lớn hơn ô "Từ".', type='warning', position='top'); return
                                        if any(m['f'] == h['f'] for m in moc):
                                            ui.notify(f'Dòng {i}: khung "{os.path.basename(h["f"])}" đã dùng ở dòng trên. Mỗi khung chỉ hiện 1 lần, hãy chọn khung khác.', type='warning', position='top'); return
                                        moc.append({'f': h['f'], 'a': a, 'b': b})
                                    if not moc:
                                        ui.notify('Chưa có mốc nào. Bấm "Thêm mốc" trước khi lưu.', type='warning', position='top'); return
                                    lich = {'kieu': 'moc', 'moc': moc}
                                else: lich = {'kieu': kieu, 'ds': list(lk['ds']), 'giay': float(num_lk.value or 0)}
                                lich['doi'], lich['tg_doi'] = sel_lk_doi.value or 'Mờ dần êm', float(num_lk_tg.value or .8)
                                if d is None:
                                    app_state['khung_moc'] = lich['moc']; _doi_khung_kieu()
                                else:
                                    d['khung_lich'], d['file_khung'] = lich, ''
                                    ve_lai_hang_doi()
                                dlg_khung.close()

                            _doi_khung_kieu()
                            media_row('Logo kênh (chỉ video nền)', 'logo', 'verified')
                            with ui.row().classes('w-full items-center gap-2 px-1 flex-nowrap'):
                                ui.select({'tr': 'Trên phải', 'tl': 'Trên trái', 'br': 'Dưới phải', 'bl': 'Dưới trái'}, value=app_state.get('logo_pos', 'tr'), label='Vị trí logo',
                                          on_change=lambda e: app_state.__setitem__('logo_pos', e.value or 'tr')).props('dark outlined dense').classes('grow basis-0 min-w-0')
                                num_logo_size = ui.number('Cỡ logo (% bề ngang)', value=app_state.get('logo_size', 12), min=3, max=50, step=1, format='%.0f',
                                          on_change=lambda e: app_state.__setitem__('logo_size', e.value or 12)).props('dark outlined dense').classes('w-[150px] shrink-0')
                        with nhom('Âm nhạc', 'library_music'):
                            media_row('Nhạc Chuẩn (thêm nhiều thư mục, dùng 1)', 'nhac_chuan', 'music_note', True)
                            media_row('Nhạc Ưu Tiên (theo thứ tự Chuẩn)', 'nhac_hay', 'library_music', True)
                            media_row('Nhạc Phụ', 'nhac_thuong', 'queue_music', True)
                            media_row('Nhạc Suno (Đắp bù)', 'nhac_suno', 'smart_toy', True)
                            ui.label('Chọn thư mục nhạc (quét cả thư mục con). Bấm + nhiều lần để cộng dồn; bấm nút danh sách để xem tên và xóa từng bài. Mỗi list nhạc chỉ dùng 1 thư mục Chuẩn (list sau xoay sang thư mục kế). Phát hết Chuẩn → Ưu Tiên (cùng thứ tự với bài trùng tên bên Chuẩn) → Phụ → Suno đắp bù.').classes('text-[11px] text-slate-500 leading-snug')
                            ui.button('Xem trước Chuẩn ↔ Ưu Tiên', icon='format_list_numbered', on_click=mo_xem_truoc_nhac).props('outline no-caps size="sm" color="primary"').classes('w-full border-[#334155]')

            with ui.element('div').classes('rsp-col custom-scrollbar'):
                with ui.card().classes('w-full p-5 pro-card'):
                    tieu_de_buoc(2, 'Lời chạy theo nhạc', 'Lời đúng giọng hát, nhiều bố cục và kiểu chữ')

                    sw_loi = ui.switch('Hiện lời bài hát chạy theo nhạc', value=False).props('color="primary"').classes('text-[13px] font-semibold text-slate-100')
                    panel_loi = ui.column().classes('w-full gap-2 mt-2')
                    panel_loi.bind_visibility_from(sw_loi, 'value')
                    with panel_loi:
                        sw_hai_ban = ui.switch('Xuất cả 2 bản: KHÔNG lời + CÓ lời (file có lời thêm đuôi _co_loi)', value=False).props('color="primary"').classes('text-[13px] text-slate-100')
                        ui.label('Bản không lời xuất rất nhanh (chỉ ghép nhạc + video). Bản có lời phải dựng lại video nên lâu hơn.').classes('text-[11px] text-slate-500 leading-snug -mt-2')
                        sel_nguon_loi = ui.select({'auto': 'Tự nhận diện lời bằng AI (Whisper)', 'file': 'Chỉ dùng file lời có sẵn (.srt)'},
                                                  value='auto', label='Nguồn lời').classes('w-full').props('dark outlined dense')
                        ui.label('Có file lời cùng tên cạnh bài nhạc (vd: bai1.mp3 + bai1.srt) thì LUÔN dùng file đó trước.').classes('text-[11px] text-slate-500 leading-snug -mt-1')

                        with ui.column().classes('w-full gap-2 p-3 list-row') as cot_chuan:
                            ui.label('LỜI CHUẨN (chính xác 100% chữ)').classes('text-[11px] font-bold text-slate-300 tracking-widest uppercase')
                            ui.label('App tự tìm lời thật của bài hát. Bài nào không tìm được (nhạc tự sáng tác, Suno...) thì dán lời vào đây: app giữ đúng từng chữ và cách xuống dòng của bạn, AI chỉ dùng để canh giờ.').classes('text-[11px] text-slate-500 leading-snug')
                            with ui.row().classes('w-full items-center gap-3'):
                                ui.button('Dán lời chuẩn', icon='lyrics', on_click=lambda: mo_loi_chuan()).props('outline color="primary" no-caps').classes('h-[38px]')
                                lbl_chuan = ui.label('').classes('text-[11px] text-slate-400')
                            sw_tim_mang = ui.switch('Tự tìm lời thật trên mạng theo tên bài (kho mở LRCLIB)', value=True).props('color="primary" dense').classes('text-[12px] text-slate-100')
                            ui.label('Chỉ gửi tên bài + ca sĩ đi để tra. Lời tìm được phải khớp với giọng AI nghe mới được dùng, nên không lo nhầm bài. Đặt tên file kiểu "Ca sĩ - Tên bài.mp3" thì dễ tìm đúng nhất.').classes('text-[11px] text-slate-500 leading-snug')
                            sw_cpu_nhanh = ui.switch('AI không chạy bằng card được: tự dùng cách nhanh', value=True).props('color="primary" dense').classes('text-[12px] text-slate-100')
                            ui.label('Bài có sẵn lời kèm mốc giờ thì dùng ngay, bài còn lại nghe bằng model turbo. Máy chạy được bằng card NVIDIA không bị ảnh hưởng.').classes('text-[11px] text-slate-500 leading-snug')
                            sw_lam_lai = ui.switch('Nghe lại từ đầu dù bài đã có lời', value=False).props('color="primary" dense').classes('text-[12px] text-slate-100')
                        cot_chuan.bind_visibility_from(sel_nguon_loi, 'value', backward=lambda v: v == 'auto')
                        def _bai_co():
                            return list(dict.fromkeys(app_state['ds_nhac_hay'] + app_state['ds_nhac_chuan'] + app_state['ds_nhac_thuong'] + app_state.get('ds_nhac_suno', [])))
                        def _dem_chuan():
                            b = _bai_co(); n = sum(bool(tim_loi_chuan(x)) for x in b); lbl_chuan.text = f'{n}/{len(b)} bài đã có lời chuẩn' if b else 'Chưa chọn nhạc'
                        with ui.dialog() as dlg_chuan, ui.card().classes('w-[640px] max-w-full p-5 pro-card gap-3'):
                            ui.label('Dán lời chuẩn cho bài hát').classes('text-[15px] font-bold text-slate-100')
                            sel_chuan = ui.select({}, label='Bài hát').classes('w-full').props('dark outlined dense')
                            txt_chuan = ui.textarea('Dán lời vào đây, mỗi câu một dòng').classes('w-full').props('dark outlined dense rows=14')
                            ui.label('Tự bỏ các dòng [Verse], [Chorus], Điệp khúc... Điệp khúc hát lại nhiều lần chỉ cần ghi một lần. Lời được lưu thành file .txt cùng tên, cạnh bài nhạc.').classes('text-[11px] text-slate-500 leading-snug')
                            with ui.row().classes('w-full justify-end gap-2'):
                                ui.button('Đóng', on_click=dlg_chuan.close).props('flat no-caps')
                                ui.button('Lưu lời bài này', icon='save', on_click=lambda: luu_chuan()).props('color="primary" no-caps')
                        def _ten_chuan():
                            return {b: ('✓ ' if tim_loi_chuan(b) else '') + os.path.basename(b) for b in _bai_co()}
                        def nap_chuan(_e=None):
                            p = tim_loi_chuan(sel_chuan.value) if sel_chuan.value else ''
                            txt_chuan.value = _doc_text_file(p) if p else ''
                        sel_chuan.on_value_change(nap_chuan)
                        def mo_loi_chuan():
                            ds = _ten_chuan()
                            if not ds: ui.notify('Hãy chọn nhạc trước rồi mới dán lời.', type='warning', position='top'); return
                            v = sel_chuan.value if sel_chuan.value in ds else next((b for b in ds if not tim_loi_chuan(b)), next(iter(ds)))
                            sel_chuan.set_options(ds, value=v); nap_chuan(); dlg_chuan.open()
                        def luu_chuan():
                            b = sel_chuan.value; t = (txt_chuan.value or '').strip()
                            if not b: return
                            p = os.path.splitext(b)[0] + '.txt'
                            try:
                                if not t:
                                    if os.path.exists(p): os.replace(p, p + '.bak')
                                    ui.notify('Đã bỏ lời chuẩn của bài này (bản cũ cất thành .bak).', type='info', position='top')
                                elif len(doc_loi_chuan(t)) < 2:
                                    ui.notify('Lời cần ít nhất 2 câu, mỗi câu một dòng.', type='warning', position='top'); return
                                else:
                                    with open(p, 'w', encoding='utf-8') as f: f.write(t + '\n')
                                    cu = tim_file_loi(b)      # file .srt cũ được ưu tiên hơn nên phải cất đi thì lời vừa dán mới có tác dụng
                                    if cu: os.replace(cu, cu + '.bak')
                                    ui.notify(f'Đã lưu {len(doc_loi_chuan(t))} câu cho {os.path.basename(b)}' + ('. File .srt cũ cất thành .bak.' if cu else '.'), type='positive', position='top')
                            except Exception as e: ui.notify(f'Không lưu được lời: {e}', type='negative', position='top'); return
                            sel_chuan.set_options(_ten_chuan(), value=b); _dem_chuan()
                        ui.timer(2.0, _dem_chuan)
                        row_ai = ui.row().classes('w-full gap-3')
                        row_ai.bind_visibility_from(sel_nguon_loi, 'value', backward=lambda v: v == 'auto')
                        with row_ai:
                            sel_ngon_ngu_loi = ui.select({'vi': 'Tiếng Việt', 'en': 'English', 'ko': '한국어', 'ja': '日本語', 'zh': '中文', 'auto': 'Tự nhận diện'},
                                                         value='auto', label='Ngôn ngữ bài hát (chọn đúng để khỏi ra chữ lạ)').classes('grow basis-[150px] min-w-0').props('dark outlined dense')
                            # GỘP 1 ô duy nhất: "Bộ nhận diện" + "Độ chính xác AI" (giá trị dạng 'engine|model', tách ra khi lấy cfg)
                            sel_ai_loi = ui.select({_k: _v for _k, _v in {'faster|large-v3': 'Chính xác nhất — large-v3, faster-whisper (nhanh, nhẹ, khuyên dùng)',
                                                    'openai|large-v3': 'Chính xác nhất — large-v3, OpenAI Whisper gốc (dùng file .pt đã tải, nặng hơn)',
                                                    'faster|large-v3-turbo': 'Nhanh + chính xác — large-v3-turbo, faster-whisper',
                                                    'openai|large-v3-turbo': 'Nhanh + chính xác — large-v3-turbo, OpenAI Whisper gốc',
                                                    'faster|medium': 'Chính xác — medium, faster-whisper (chậm)',
                                                    'openai|medium': 'Chính xác — medium, OpenAI Whisper gốc (chậm)',
                                                    'faster|small': 'Cân bằng — small, faster-whisper',
                                                    'openai|small': 'Cân bằng — small, OpenAI Whisper gốc',
                                                    'faster|base': 'Nhanh — base, faster-whisper',
                                                    'openai|base': 'Nhanh — base, OpenAI Whisper gốc'}.items() if not (getattr(sys, 'frozen', False) and _k.startswith('openai|'))},   # bản .exe không có OpenAI Whisper/PyTorch -> ẩn các mục này
                                                   value='faster|large-v3', label='Bộ nhận diện AI (độ chính xác + engine)').classes('grow basis-[300px] min-w-0').props('dark outlined dense')
                            ui.label('Lần đầu cần Internet để app tự cài thư viện (~200MB) + tải model (large-v3 ~3GB); có GPU NVIDIA thì tự dùng GPU, không thì chạy CPU (chậm hơn nhiều).').classes('text-[11px] text-slate-500 leading-snug w-full')

                        # --- Ép chạy GPU cho bước nhận diện lyric (không dịch ngôn ngữ) ---
                        row_dich = ui.row().classes('w-full items-center gap-3 flex-nowrap')
                        row_dich.bind_visibility_from(sel_nguon_loi, 'value', backward=lambda v: v == 'auto')
                        with row_dich:
                            sw_ep_gpu_loi = ui.switch('Ép chạy bằng GPU (không tự rơi về CPU)', value=False).props('color="primary" dense').classes('text-[12px] text-slate-100')
                            ui.label('Bật: máy không dùng được GPU/CUDA thì báo lỗi, không âm thầm chạy CPU chậm. Lyric giữ nguyên ngôn ngữ gốc, lưu thành "tên-bài.srt" cạnh bài nhạc (sửa chữ sai rồi lưu, lần sau app dùng luôn; xoá file để nhận diện lại).').classes('text-[11px] text-slate-500 leading-snug')

                        ui.label('KIỂU CHỮ & HIỆU ỨNG').classes('text-[11px] font-bold text-slate-300 tracking-widest uppercase mt-2')
                        lbl_chon_mau = ui.label('Bấm vào một kiểu bên dưới (mỗi kiểu gồm cả hiệu ứng chạy chữ, viền, màu và font). Muốn chỉnh riêng từng thứ thì mở mục "Tùy chỉnh chi tiết".').classes('text-[11px] text-slate-500 leading-snug')
                        chon_ten = {'v': None}
                        thumbs_state = {'d': {}}
                        grid_mau = ui.element('div').classes('w-full grid grid-cols-3 sm:grid-cols-4 gap-2 max-h-[360px] overflow-y-auto pr-1 custom-scrollbar')

                        def ve_luoi():
                            grid_mau.clear()
                            with grid_mau:
                                for ten in MAU_CO_SAN:
                                    act = (chon_ten['v'] == ten)
                                    card = ui.element('div').classes('cursor-pointer rounded-lg p-1 border transition-all ' + ('border-blue-400 bg-blue-500/10' if act else 'border-[#334155] bg-[#0f172a] hover:border-slate-500'))
                                    with card:
                                        url = thumbs_state['d'].get(ten)
                                        if url:
                                            ui.image(url).classes('w-full rounded')
                                        else:
                                            ui.element('div').classes('w-full rounded bg-[#1e293b]').style('aspect-ratio: 16/9')
                                        ui.label(ten).classes('text-[10px] text-slate-300 leading-tight mt-1 text-center w-full')
                                    card.on('click', lambda t=ten: chon_mau(t))

                        MAU_OPT = {'#FFD400': 'Vàng', '#FF4D8D': 'Hồng', '#22D3EE': 'Xanh ngọc', '#4ADE80': 'Xanh lá', '#FFFFFF': 'Trắng',
                                   '#FF8A00': 'Cam', '#FF3B3B': 'Đỏ', '#A78BFA': 'Tím', '#3B82F6': 'Xanh dương', '#FFB000': 'Vàng cam', '#111111': 'Đen'}
                        MAU_PHU = dict(MAU_OPT)
                        MAU_PHU.update({'#000000': 'Đen tuyền', '#B8B8B8': 'Xám nhạt', '#FF6A00': 'Cam đậm', '#B45309': 'Nâu cam', '#7C2D12': 'Nâu đỏ',
                                        '#9D174D': 'Hồng đậm', '#0E7490': 'Xanh biển đậm', '#FF2D95': 'Hồng sốc', '#00E5FF': 'Xanh điện', '#C2410C': 'Cam cháy', '#FFE4EC': 'Hồng phấn', '#FF9FC2': 'Hồng nhạt', '#FDE6B0': 'Vàng kem', '#0B1E3A': 'Xanh đêm'})
                        font_opts = lay_ds_font()
                        font_state = {'ds': font_opts}

                        with ui.row().classes('w-full gap-3'):
                            sel_bo_cuc_loi = ui.select(BO_CUC_LOI, value='cau', label='Bố cục lời').classes('grow basis-[220px] min-w-0').props('dark outlined dense')
                            sel_giong_loi = ui.select(CHU_THEO_GIONG, value='khong', label='Chữ chạy theo giọng hát').classes('grow basis-[220px] min-w-0').props('dark outlined dense')
                        ui.label('Bố cục 2 hoặc 3 dòng luôn giữ mỗi câu trên một dòng và tự chuyển động, nên "Hiệu ứng chữ" và "Khi câu hát quá dài" chỉ dùng cho "Từng câu một".').classes('text-[11px] text-slate-500 leading-snug -mt-1')
                        with ui.row().classes('w-full gap-3'):
                            sel_cau_dai_loi = ui.select(CAU_DAI, value='thunho', label='Khi câu hát quá dài').classes('grow basis-[260px] min-w-0').props('dark outlined dense')
                            num_rong_loi = ui.number('Rộng tối đa của lời (% khung hình)', value=85, min=40, max=100, step=5, format='%.0f').props('dark outlined dense').classes('grow basis-[160px] min-w-0')
                            num_chu_dong = ui.number('Số từ tối đa mỗi dòng (0 = tự động)', value=0, min=0, max=30, step=1, format='%.0f').props('dark outlined dense').classes('grow basis-[160px] min-w-0')
                        ui.label('Điền "Số từ tối đa mỗi dòng" (ví dụ 5, tính theo từ cách nhau bởi dấu cách, không bao giờ cắt giữa từ) thì câu nào dài hơn sẽ được chia đều số từ giữa các dòng, hoặc tách thành nhiều lần hiện nếu chọn "Tách câu dài". Để 0 thì app tự chia theo độ rộng khung. Câu dài sẽ tự chia dòng / thu nhỏ / tách ra để không tràn khỏi khung hay đè lên logo. Nếu lời vẫn lấn vào logo hoặc khung, hãy giảm "Rộng tối đa" xuống 70-75%.').classes('text-[11px] text-slate-500 leading-snug -mt-1')

                        sel_het_loi = ui.select({'khong': 'Giữ câu hiện đến khi sang câu mới (như cũ)',
                                                 'cau': 'Hát xong cả câu là mờ biến mất ngay'},
                                                value='khong', label='Sau khi hát xong').classes('w-full').props('dark outlined dense')

                        with ui.expansion('Tùy chỉnh chi tiết (hiệu ứng xuất hiện, font, màu, viền...)', icon='tune').classes('w-full rounded-lg border border-[#334155] text-slate-200').props('dense dark'):
                            with ui.column().classes('w-full gap-3 p-3'):
                                sel_vao_loi = ui.select(HIEU_UNG_CHU, value='mo', label='Hiệu ứng chữ (vào / chạy / ra)').classes('w-full').props('dark outlined dense')
                                with ui.row().classes('w-full gap-3'):
                                    sel_kieu_vien_loi = ui.select(KIEU_VIEN, value='vien', label='Kiểu viền / nền chữ').classes('grow basis-[200px] min-w-0').props('dark outlined dense')
                                    sel_vi_tri_loi = ui.select({'duoi': 'Phía dưới', 'giua': 'Giữa màn hình', 'tren': 'Phía trên'},
                                                               value='duoi', label='Vị trí').classes('grow basis-[120px] min-w-0').props('dark outlined dense')
                                    sel_co_chu_loi = ui.select({4.0: 'Rất nhỏ', 4.5: 'Nhỏ', 6.0: 'Vừa', 7.0: 'Khá lớn', 8.0: 'Lớn', 10.0: 'Rất lớn'},
                                                               value=6.0, label='Cỡ chữ').classes('grow basis-[100px] min-w-0').props('dark outlined dense')
                                with ui.row().classes('w-full gap-3'):
                                    sel_mau_loi = ui.select(MAU_PHU, value='#FFD400', label='Màu chữ').classes('grow basis-[110px] min-w-0').props('dark outlined dense')
                                    sel_mau_vien_loi = ui.select(MAU_PHU, value='#000000', label='Màu viền / hộp / neon').classes('grow basis-[130px] min-w-0').props('dark outlined dense')
                                    sel_mau_bong_loi = ui.select(MAU_PHU, value='#000000', label='Màu bóng / khối 3D').classes('grow basis-[130px] min-w-0').props('dark outlined dense')
                                with ui.row().classes('w-full gap-2 items-center flex-nowrap'):
                                    sel_font_loi = ui.select(font_opts, value='Arial', label='Font chữ (gõ để tìm)', with_input=True).classes('grow min-w-0').props('dark outlined dense')
                                    def lam_moi_font():
                                        ds = lay_ds_font()
                                        font_state['ds'] = ds
                                        sel_font_loi.set_options(ds, value=sel_font_loi.value if sel_font_loi.value in ds else 'Arial')
                                        ui.notify(f'Đã nạp {len(ds)} font.', type='info', position='top')
                                    def mo_thu_muc_font():
                                        try:
                                            os.makedirs(FONTS_DIR, exist_ok=True)
                                            if os.name == 'nt':
                                                os.startfile(os.path.abspath(FONTS_DIR))
                                            else:
                                                ui.notify(f'Thư mục font riêng: {os.path.abspath(FONTS_DIR)}', type='info', position='top', timeout=8000)
                                        except Exception as e:
                                            ui.notify(f'Không mở được thư mục font: {e}', type='negative', position='top')
                                    ui.button(icon='refresh', on_click=lam_moi_font).props('outline color="primary"').classes('h-[40px] w-[40px] border-[#334155]').tooltip('Nạp lại danh sách font')
                                    ui.button(icon='folder_open', on_click=mo_thu_muc_font).props('outline color="primary"').classes('h-[40px] w-[40px] border-[#334155]').tooltip('Mở thư mục font riêng')
                                with ui.row().classes('w-full gap-6'):
                                    sw_dam = ui.switch('Chữ đậm', value=True).props('color="primary"').classes('text-[13px] text-slate-100')
                                    sw_nghieng = ui.switch('Chữ nghiêng', value=False).props('color="primary"').classes('text-[13px] text-slate-100')
                                    sw_hoa = ui.switch('IN HOA toàn bộ', value=False).props('color="primary"').classes('text-[13px] text-slate-100')
                                ui.label('Muốn thêm font mới: bấm nút thư mục, chép file .ttf / .otf vào rồi bấm nút làm mới. Nên chọn font có hỗ trợ tiếng Việt có dấu.').classes('text-[11px] text-slate-500 leading-snug')

                        with ui.column().classes('w-full gap-1 p-3 list-row'):
                            with ui.row().classes('w-full items-center justify-between'):
                                ui.label('Lệch nhịp lời so với giọng hát').classes('text-[12px] font-bold text-slate-100')
                                lbl_lech = ui.label('+0.00 giây').classes('text-[12px] font-mono text-blue-300')
                            sl_lech = ui.slider(min=-2.0, max=2.0, step=0.05, value=0).props('label color="primary"')
                            sl_lech.on_value_change(lambda e: setattr(lbl_lech, 'text', f'{e.value:+.2f} giây'))
                            ui.label('Thấy chữ chạy NHANH hơn giọng hát: kéo sang phải (+). Thấy chữ chạy CHẬM hơn: kéo sang trái (−). '
                                     'Nên thử với 1 video ngắn vài phút rồi mới render hàng loạt.').classes('text-[11px] text-slate-500 leading-snug')

                        def lay_cfg_loi():
                            _eng, _mdl = (sel_ai_loi.value or 'faster|large-v3').split('|', 1)
                            return {'bat': True, 'nguon': sel_nguon_loi.value, 'ngon_ngu': sel_ngon_ngu_loi.value, 'model': _mdl, 'engine': _eng, 'xuat_ca_hai': bool(sw_hai_ban.value),
                                    'dich_sang': '', 'task': 'transcribe', 'ep_gpu': bool(sw_ep_gpu_loi.value),
                                    'vao': sel_vao_loi.value, 'vi_tri': sel_vi_tri_loi.value, 'bo_cuc': sel_bo_cuc_loi.value or 'cau', 'giong': sel_giong_loi.value or 'khong', 'lead': 0.15, 'lam_lai': bool(sw_lam_lai.value), 'cpu_nhanh': bool(sw_cpu_nhanh.value), 'tim_mang': bool(sw_tim_mang.value),
                                    'kieu_vien': sel_kieu_vien_loi.value, 'co_chu': float(bc_state.get('loi_size') or sel_co_chu_loi.value), 'mau': sel_mau_loi.value,
                                    'mau_vien': sel_mau_vien_loi.value, 'mau_bong': sel_mau_bong_loi.value,
                                    'font': sel_font_loi.value or 'Arial', 'dam': bool(sw_dam.value), 'nghieng': bool(sw_nghieng.value),
                                    'in_hoa': bool(sw_hoa.value), 'lech': float(sl_lech.value or 0),
                                    'max_chu': int(num_chu_dong.value or 0), 'het': sel_het_loi.value or 'khong', 'cau_dai': sel_cau_dai_loi.value or 'thunho', 'max_rong': float(num_rong_loi.value or 85),
                                    **({'lyric_x': float(bc_state['loi'][0]), 'lyric_y': float(bc_state['loi'][1])} if bc_state.get('loi') else {})}

                        def chon_mau(ten):
                            p = MAU_CO_SAN.get(ten)
                            if not p:
                                return
                            chon_ten['v'] = ten
                            for sel, k in ((sel_vao_loi, 'vao'), (sel_vi_tri_loi, 'vi_tri'), (sel_kieu_vien_loi, 'kieu_vien'),
                                           (sel_co_chu_loi, 'co_chu'), (sel_mau_loi, 'mau'),
                                           (sel_mau_vien_loi, 'mau_vien'), (sel_mau_bong_loi, 'mau_bong'), (sel_bo_cuc_loi, 'bo_cuc'), (sel_giong_loi, 'giong')):
                                try: sel.value = p[k]
                                except Exception: pass
                            sw_dam.value, sw_hoa.value, sw_nghieng.value = p['dam'], p['in_hoa'], p['nghieng']
                            sel_het_loi.value = p.get('het', 'khong')
                            sel_font_loi.value = p['font'] if p['font'] in font_state['ds'] else 'Arial'
                            lbl_chon_mau.text = f'Đang dùng kiểu: {ten}. Xem ngay ở khung XEM TRƯỚC TRỰC TIẾP (tự cập nhật).'
                            ve_luoi()

                        chon_mau(next(iter(MAU_CO_SAN)))
                        async def nap_thumb():
                            try:
                                thumbs_state['d'] = await run.io_bound(tao_tat_ca_thumb, MAU_CO_SAN, list(font_state['ds'].keys()))
                            except Exception as e:
                                print(f"⚠️ Không dựng được ảnh minh hoạ kiểu chữ: {e}")
                                return
                            ve_luoi()
                        ui.timer(1.0, nap_thumb, once=True)

                        ui.label('CÂU MẪU XEM TRƯỚC').classes('text-[11px] font-bold text-slate-300 tracking-widest uppercase mt-2')
                        inp_pv = ui.textarea('Câu mẫu để xem thử (mỗi dòng 1 câu, tối đa 3 dòng)',
                                             value='Em ơi đừng đi xa anh nhé\nDù cho ngày mai có ra sao thì anh vẫn mãi bên em\nMình cùng nhau hát khúc ca này').classes('w-full').props('dark outlined dense autogrow')
                        ui.label('Bản xem trước nằm ở khung XEM TRƯỚC TRỰC TIẾP (cột bên phải) và tự cập nhật mỗi khi bạn đổi kiểu lời, khung, logo hay video nền - không cần bấm gì.').classes('text-[11px] text-slate-500 leading-snug')

                        ui.label('Lưu ý: khi bật lời, bước cuối phải dựng lại toàn bộ video (ưu tiên GPU) nên sẽ lâu hơn so với không có lời.').classes('text-[11px] text-amber-400/80 leading-snug')

                # ---------- NHÃN DÁN SÓNG NHẠC / HIỆU ỨNG / CHUYỂN TIẾP ----------
                with ui.card().classes('w-full p-5 pro-card'):
                    tieu_de_buoc(3, 'Văn bản • Nhãn dán • Hiệu ứng • Chuyển tiếp', 'Bấm vào ô để chọn, xem ngay ở khung xem trước')
                    fx = {'tab': 'song', 'loai': 'Tất cả', 'song': None, 'hu': [], 'url': {}, 'img': {}, 'dang_nap': set(), 'vb': [vb_mac_dinh(0)], 'vb_i': 0, 'vb_loai': 'Tất cả mẫu', 'vb_khoa': False, 'sub': sub_mac_dinh(), 'nd_loai': 'Sóng nhạc'}
                    VB_MUC = {'Hiệu ứng vào': 'vb_vao', 'Hiệu ứng lặp': 'vb_lap', 'Hiệu ứng ra': 'vb_ra'}
                    VB_KHOA = {'vb_mau': 'mau_chu', 'vb_vao': 'vao', 'vb_lap': 'lap', 'vb_ra': 'ra'}
                    TAB_FX = {'van_ban': ('Văn bản', 'title'), 'song': ('Nhãn dán', 'graphic_eq'), 'hieu_ung': ('Hiệu ứng', 'auto_awesome'), 'chuyen': ('Chuyển tiếp', 'compare_arrows')}
                    tab_fx_el = {}

                    def _kho(tab):
                        """Mục Văn bản gồm 4 kho ô chọn: mẫu chữ, hiệu ứng vào / lặp / ra."""
                        if tab == 'song' and fx['nd_loai'] == 'Subscribe': return 'sub'      # mục Nhãn dán gồm 2 kho: sóng nhạc và nút subscribe
                        return VB_MUC.get(fx['vb_loai'], 'vb_mau') if tab == 'van_ban' else tab

                    def _lop_vb(): return fx['vb'][fx['vb_i']]

                    def _ds_fx(tab):
                        """[(mã, tên hiển thị, từ khoá để tìm)]"""
                        if tab == 'vb_mau': return [(k, v['ten'], v['ten'] + ' ' + v['nhom']) for k, v in MAU_VAN_BAN.items()]
                        if tab in VB_KHOA: return [(k, v, v) for k, v in {'vb_vao': VB_VAO, 'vb_lap': VB_LAP, 'vb_ra': VB_RA}[tab].items()]
                        if tab == 'sub': return [(k, v[0], v[0] + ' subscribe đăng ký kênh nhãn dán nút') for k, v in KIEU_SUB.items()]
                        if tab == 'song': return [(k, v['ten'], v['ten'] + ' sóng nhạc nhãn dán ' + ' '.join(t for t, m in THE_LOAI_SONG.items() if k in m)) for k, v in KIEU_SONG.items()]
                        if tab == 'hieu_ung': return [(k, v[0], v[0] + ' hiệu ứng ' + NHOM_HIEU_UNG[v[1]] + ' ' + ' '.join(t for t, m in PHAN_LOAI_HIEU_UNG.items() if k in m)) for k, v in HIEU_UNG_VIDEO.items()]
                        return [(k, k, k + ' chuyển tiếp') for k in CHUYEN_TIEP]

                    def _dang_chon(tab, ma):
                        if tab in VB_KHOA: return _lop_vb()[VB_KHOA[tab]] == ma
                        if tab == 'sub': return fx['sub']['kieu'] == ma
                        if tab == 'song': return fx['song'] == ma
                        if tab == 'hieu_ung': return (ma in fx['hu']) if ma else not fx['hu']
                        return sel_hieu_ung.value == ma

                    def _gan_anh(el, url):
                        el._props.__setitem__('src', url) or el.update()

                    with ui.row().classes('w-full gap-2 flex-nowrap mb-2'):
                        for _t, (_ten, _ic) in TAB_FX.items():
                            with ui.element('div') as _el:
                                ui.icon(_ic, size='sm')
                                ui.label(_ten).classes('text-[12px] font-bold')
                            _el.on('click', lambda t=_t: doi_tab_fx(t))
                            tab_fx_el[_t] = _el
                    # ---------- Ô nhập chữ + thiết lập của lớp chữ đang chọn ----------
                    pan_vb = ui.column().classes('w-full gap-2 mb-2')
                    with pan_vb:
                        hang_lop = ui.row().classes('w-full gap-2 items-center')
                        inp_vb = ui.textarea('Nhập chữ (xuống dòng được). Gõ {tenbai} để tự hiện tên bài đang phát', on_change=lambda e: _ghi_vb('chu', e.value or '')).props('dark outlined dense autogrow debounce=300').classes('w-full')
                        with ui.row().classes('w-full gap-2'):
                            sel_vb_font = ui.select({'': 'Theo mẫu', **font_opts}, value='', label='Font chữ (gõ để tìm)', with_input=True, on_change=lambda e: _ghi_vb('font', e.value or '')).props('dark outlined dense').classes('grow basis-[130px] min-w-0')
                            sel_vb_mau = ui.select(VB_MAU_CHU, value='', label='Màu chữ', on_change=lambda e: _ghi_vb('mau', e.value or '')).props('dark outlined dense').classes('grow basis-[100px] min-w-0')
                            num_vb_co = ui.number('Cỡ chữ', value=8, min=2, max=40, step=1, format='%.0f', on_change=lambda e: _ghi_vb('co', float(e.value)) if e.value else None).props('dark outlined dense').classes('grow basis-[80px] min-w-0')
                        with ui.row().classes('w-full gap-2'):
                            sel_vb_khi = ui.select(VB_KHI, value='suot', label='Hiện lúc nào', on_change=lambda e: _ghi_vb('khi', e.value or 'suot')).props('dark outlined dense').classes('grow basis-[140px] min-w-0')
                            num_vb_hien = ui.number('Mỗi lần hiện (giây)', value=6, min=1, max=600, step=1, format='%.0f', on_change=lambda e: _ghi_vb('hien', float(e.value)) if e.value else None).props('dark outlined dense').classes('grow basis-[110px] min-w-0')
                            num_vb_moi = ui.number('Cứ cách (giây)', value=60, min=2, max=7200, step=5, format='%.0f', on_change=lambda e: _ghi_vb('moi', float(e.value)) if e.value else None).props('dark outlined dense').classes('grow basis-[110px] min-w-0')

                    def _ghi_vb(khoa, gt):
                        if fx['vb_khoa']: return          # đang nạp lại ô nhập khi đổi lớp chữ
                        _lop_vb()[khoa] = gt
                        if khoa == 'khi': _hien_o_giay()
                        if khoa == 'chu': _cap_nhat_nhan_fx()

                    def _hien_o_giay():
                        num_vb_hien.set_visibility(_lop_vb()['khi'] != 'suot'); num_vb_moi.set_visibility(_lop_vb()['khi'] == 'lap')

                    def ve_vb():
                        """Vẽ lại hàng lớp chữ và nạp thông số của lớp đang chọn vào các ô."""
                        hang_lop.clear()
                        with hang_lop:
                            for i in range(len(fx['vb'])):
                                lb_ = ui.label(f'Chữ {i + 1}').classes('px-3 py-1 rounded-full cursor-pointer text-[12px] font-bold border ' + ('border-blue-400 bg-blue-500/20 text-blue-200' if i == fx['vb_i'] else 'border-[#334155] text-slate-400'))
                                lb_.on('click', lambda i=i: chon_lop_vb(i))
                            if len(fx['vb']) < 4: ui.button('Thêm chữ', icon='add', on_click=them_lop_vb).props('flat no-caps dense size="sm" color="primary"')
                            ui.button('Xoá lớp này', icon='delete_outline', on_click=xoa_lop_vb).props('flat no-caps dense size="sm" color="red-400"')
                        v = _lop_vb()
                        fx['vb_khoa'] = True
                        try:
                            inp_vb.value, sel_vb_font.value, sel_vb_mau.value, num_vb_co.value = v['chu'], v['font'], v['mau'], v['co']
                            sel_vb_khi.value, num_vb_hien.value, num_vb_moi.value = v['khi'], v['hien'], v['moi']
                        finally: fx['vb_khoa'] = False
                        _hien_o_giay()

                    def chon_lop_vb(i):
                        fx['vb_i'] = i; ve_vb(); ve_fx()

                    def them_lop_vb():
                        fx['vb'].append(vb_mac_dinh(len(fx['vb']))); chon_lop_vb(len(fx['vb']) - 1)

                    def xoa_lop_vb():
                        fx['vb'].pop(fx['vb_i'])
                        if not fx['vb']: fx['vb'] = [vb_mac_dinh(0)]
                        chon_lop_vb(max(0, fx['vb_i'] - 1))

                    inp_fx_tim = ui.input('Tìm (ví dụ: neon, tuyết, vòng tròn...)', on_change=lambda e: ve_fx()).props('dark outlined dense clearable').classes('w-full mb-2')
                    with ui.row().classes('w-full gap-2 flex-nowrap items-start'):
                        cot_loai = ui.element('div').classes('w-[112px] shrink-0 max-h-[420px] overflow-y-auto custom-scrollbar flex flex-col flex-nowrap gap-0 pr-1 border-r border-[#334155]')
                        with cot_loai:
                            loai_el = {}
                            for _l in ['Tất cả'] + list(PHAN_LOAI_HIEU_UNG):
                                loai_el[_l] = ui.label(_l)
                                loai_el[_l].on('click', lambda l=_l: doi_loai_fx(l))
                        cot_vb = ui.element('div').classes('w-[112px] shrink-0 max-h-[420px] overflow-y-auto custom-scrollbar flex flex-col flex-nowrap gap-0 pr-1 border-r border-[#334155]')
                        with cot_vb:
                            vb_el = {}
                            for _l in list(VB_MUC) + NHOM_VAN_BAN:
                                vb_el[_l] = ui.label(_l)
                                vb_el[_l].on('click', lambda l=_l: doi_loai_vb(l))
                        cot_nd = ui.element('div').classes('w-[112px] shrink-0 max-h-[420px] overflow-y-auto custom-scrollbar flex flex-col flex-nowrap gap-0 pr-1 border-r border-[#334155]')
                        with cot_nd:
                            nd_el = {}
                            for _l in ['Subscribe', 'Sóng nhạc'] + list(THE_LOAI_SONG):
                                nd_el[_l] = ui.label(_l)
                                nd_el[_l].on('click', lambda l=_l: doi_loai_nd(l))
                        grid_fx = ui.element('div')
                    lbl_fx = ui.label('').classes('text-[12px] font-semibold text-blue-300 mt-2 leading-snug')
                    # ---------- Thiết lập nút subscribe ----------
                    def _ghi_sub(k, v):
                        fx['sub'][k] = v
                        if k == 'khi': num_sub_moi.set_visibility(v == 'lap')
                    pan_sub = ui.column().classes('w-full gap-2 mt-1')
                    with pan_sub:
                        with ui.row().classes('w-full gap-2'):
                            ui.input('Tên kênh (cho kiểu thẻ, băng rôn)', on_change=lambda e: _ghi_sub('kenh', e.value or '')).props('dark outlined dense debounce=300').classes('grow basis-[190px] min-w-0')
                            ui.select({'en': 'SUBSCRIBE', 'vi': 'ĐĂNG KÝ'}, value='en', label='Chữ trên nút', on_change=lambda e: _ghi_sub('chu', e.value or 'en')).props('dark outlined dense').classes('grow basis-[110px] min-w-0')
                            ui.select(VB_MAU_CHU, value='', label='Màu nút', on_change=lambda e: _ghi_sub('mau', e.value or '')).props('dark outlined dense').classes('grow basis-[100px] min-w-0')
                        with ui.row().classes('w-full gap-2'):
                            ui.select(SUB_KHI, value='lap', label='Hiện lúc nào', on_change=lambda e: _ghi_sub('khi', e.value or 'lap')).props('dark outlined dense').classes('grow basis-[140px] min-w-0')
                            num_sub_moi = ui.number('Cứ cách (giây)', value=60, min=5, max=7200, step=5, format='%.0f', on_change=lambda e: _ghi_sub('moi', float(e.value)) if e.value else None).props('dark outlined dense').classes('grow basis-[90px] min-w-0')
                            ui.number('Mỗi lần hiện (giây)', value=5, min=3, max=20, step=1, format='%.0f', on_change=lambda e: _ghi_sub('hien', float(e.value)) if e.value else None).props('dark outlined dense').classes('grow basis-[100px] min-w-0')
                            num_sub_co = ui.number('Cỡ %', value=30, min=4, max=100, step=2, format='%.0f', on_change=lambda e: _co_sub(e.value)).props('dark outlined dense').classes('grow basis-[70px] min-w-0')
                        with ui.row().classes('w-full gap-2 items-center flex-nowrap'):
                            sel_sub_anh = ui.select(SUB_ANH, value='logo', label='Ảnh trong thẻ kênh', on_change=lambda e: _doi_sub_anh(e.value)).props('dark outlined dense').classes('w-[180px] shrink-0')
                            btn_sub_anh = ui.button('Chọn ảnh', icon='image').props('outline no-caps dense color="primary"').classes('shrink-0 border-[#334155] px-3')
                            lbl_sub_anh = ui.label('').classes('grow min-w-0 truncate text-[11px] text-slate-400')
                    def _doi_sub_anh(k):
                        _ghi_sub('anh_kieu', k or 'logo'); k = fx['sub']['anh_kieu']; p = fx['sub'].get('anh')
                        btn_sub_anh.set_visibility(k == 'rieng')
                        lbl_sub_anh.text = {'logo': 'Lấy ảnh ở mục Logo kênh, chưa nạp logo thì hiện chữ cái đầu', 'chu': 'Không dùng ảnh', 'rieng': os.path.basename(p) if p else 'Chưa chọn ảnh'}[k]
                    async def _chon_sub_anh():
                        btn_sub_anh.disable()
                        try:
                            p = await run.io_bound(get_file_safe_isolated, "Chọn ảnh cho thẻ Subscribe", "*.png *.jpg *.jpeg *.webp", False)
                            if p: _ghi_sub('anh', p); _doi_sub_anh('rieng')
                        finally:
                            btn_sub_anh.enable()
                            if LAST_DIALOG_ERROR: ui.notify(f'Không mở được hộp thoại chọn file: {LAST_DIALOG_ERROR}', type='negative', position='top', timeout=8000)
                    btn_sub_anh.on_click(_chon_sub_anh)
                    _doi_sub_anh('logo')
                    def _co_sub(v):
                        k = fx['sub']['kieu']
                        fx['sub']['co'] = 0 if (not v or not k or float(v) == KIEU_SUB[k][2]) else float(v)      # 0 = cỡ mặc định của từng kiểu

                    row_fx_song = ui.row().classes('w-full gap-3 mt-1')
                    with row_fx_song:
                        sel_song_mau = ui.select({k: v[0] for k, v in MAU_SONG.items()}, value='goc', label='Màu sóng nhạc').classes('grow basis-[130px] min-w-0').props('dark outlined dense')
                        sel_song_nhay = ui.select(DO_NHAY_SONG, value=1.0, label='Độ nhảy theo nhạc').classes('grow basis-[130px] min-w-0').props('dark outlined dense')
                    lbl_fx_ghi_chu = ui.label('').classes('text-[11px] text-slate-500 leading-snug')

                    def _cap_nhat_nhan_fx():
                        tab = fx['tab']
                        kho = _kho(tab)
                        row_fx_song.set_visibility(kho == 'song'); pan_sub.set_visibility(kho == 'sub')
                        so_nd = {'Sóng nhạc': bool(fx['song']), 'Subscribe': bool(fx['sub']['kieu'])}
                        for l, el in nd_el.items():
                            el.text = {'Sóng nhạc': 'Tất cả sóng nhạc'}.get(l, l) + (' ✓' if so_nd.get(l, fx['song'] in THE_LOAI_SONG.get(l, ())) else '')
                            el.classes(replace='w-full px-2 py-[7px] rounded-md cursor-pointer text-[12px] leading-tight ' + ('font-bold text-cyan-300 bg-cyan-500/10' if l == fx['nd_loai'] else ('font-bold text-red-300' if l == 'Subscribe' else 'font-medium text-slate-300') + ' hover:bg-[#1e293b]'))
                        if tab == 'van_ban':
                            v = _lop_vb()
                            lbl_fx.text = (f"Chữ {fx['vb_i'] + 1}: {MAU_VAN_BAN[v['mau_chu']]['ten']} • Vào: {VB_VAO[v['vao']]} • Lặp: {VB_LAP[v['lap']]} • Ra: {VB_RA[v['ra']]}" if v['chu'].strip() else 'Lớp này chưa có chữ nên sẽ không hiện')
                            lbl_fx_ghi_chu.text = 'Thêm được tối đa 4 lớp chữ, mỗi lớp có mẫu, hiệu ứng và vị trí riêng. Kéo chấm "Chữ 1", "Chữ 2"... trên khung xem trước để dời chỗ. Có Intro/Outro thì chữ chỉ hiện sau khi hết Intro và ẩn trước Outro. Khi có chữ, bước cuối phải dựng lại cả video nên lâu hơn.'
                        elif kho == 'sub':
                            lbl_fx.text = f"Đang dùng: {KIEU_SUB[fx['sub']['kieu']][0]}" if fx['sub']['kieu'] else 'Chưa dùng nút subscribe nào'
                            lbl_fx_ghi_chu.text = ('Dùng cùng lúc với sóng nhạc được. Lần đầu hiện sau 3 giây, có Intro thì tính từ lúc hết Intro. Hai kiểu thẻ kênh có ảnh tròn, chọn ở ô "Ảnh trong thẻ kênh". '
                                                   'Kéo chấm "Sub" trên khung xem trước để dời chỗ. Khi bật, bước cuối phải dựng lại cả video nên lâu hơn.')
                        elif tab == 'song':
                            lbl_fx.text = f"Đang dùng: {KIEU_SONG[fx['song']]['ten']}" if fx['song'] else 'Chưa dùng nhãn dán nào'
                            lbl_fx_ghi_chu.text = ('Có Intro/Outro thì sóng chỉ hiện sau khi hết Intro và ẩn trước Outro. Sóng nhảy theo đúng bài nhạc của từng video; loại có trình phát tự hiện tên bài và tiến độ. Kéo chấm "Sóng" trên khung xem trước để dời chỗ. '
                                                   'Khi bật, bước cuối phải dựng lại cả video nên lâu hơn.')
                        elif tab == 'hieu_ung':
                            lbl_fx.text = ('Đang dùng: ' + ', '.join(HIEU_UNG_VIDEO[m][0] for m in fx['hu'])) if fx['hu'] else 'Chưa dùng hiệu ứng nào'
                            lbl_fx_ghi_chu.text = ('Chọn được tối đa 3 hiệu ứng cùng lúc, bấm lại để bỏ. Hiệu ứng không đè lên khung PNG và logo. '
                                                   'Ba hiệu ứng "theo nhịp" chạy theo nhạc nên phải dựng lại cả video, lâu hơn các loại khác. Không hiệu ứng nào đè lên Intro/Outro.')
                        else:
                            lbl_fx.text = f'Đang dùng: {sel_hieu_ung.value}'
                            lbl_fx_ghi_chu.text = 'Dùng ở chỗ nối giữa các video nền, Intro và Outro. "Ngẫu nhiên" đổi kiểu ở mỗi chỗ nối. Thời gian chuyển chỉnh ở mục Thông số render.'

                    def ve_fx():
                        tab = fx['tab']
                        kho = _kho(tab)
                        for t, el in tab_fx_el.items():
                            el.classes(replace='flex-1 basis-0 min-w-0 flex flex-col items-center gap-1 py-2 rounded-xl cursor-pointer border transition-all ' +
                                       ('border-blue-400 bg-blue-500/10 text-blue-300' if t == tab else 'border-[#334155] bg-[#0f172a] text-slate-400 hover:border-slate-500'))
                        tim = _khong_dau(inp_fx_tim.value)
                        co_cot = True          # cột phân loại kiểu CapCut
                        cot_nd.set_visibility(tab == 'song'); cot_loai.set_visibility(tab == 'hieu_ung'); cot_vb.set_visibility(tab == 'van_ban'); pan_vb.set_visibility(tab == 'van_ban')
                        for l, el in vb_el.items():
                            el.classes(replace='w-full px-2 py-[7px] rounded-md cursor-pointer text-[12px] leading-tight ' + ('font-bold text-cyan-300 bg-cyan-500/10' if l == fx['vb_loai'] else ('font-bold text-amber-300 hover:bg-[#1e293b]' if l in VB_MUC else 'font-medium text-slate-300 hover:bg-[#1e293b]')))
                        grid_fx.classes(replace='grow min-w-0 grid gap-2 overflow-y-auto pr-1 custom-scrollbar ' + ('grid-cols-2 sm:grid-cols-3 max-h-[420px]' if co_cot else 'grid-cols-3 sm:grid-cols-4 max-h-[380px]'))
                        if tab == 'chuyen': grid_fx.classes(replace='grow min-w-0 grid gap-2 overflow-y-auto pr-1 custom-scrollbar grid-cols-3 sm:grid-cols-4 max-h-[380px]')
                        for l, el in loai_el.items():
                            so = sum(1 for m in fx['hu'] if m in PHAN_LOAI_HIEU_UNG.get(l, ()))
                            el.text = f'{l} ({so})' if so else l
                            el.classes(replace='w-full px-2 py-[7px] rounded-md cursor-pointer text-[12px] leading-tight ' +
                                       ('font-bold text-cyan-300 bg-cyan-500/10' if (l == fx['loai'] and not tim) else 'font-medium text-slate-300 hover:bg-[#1e293b]'))
                        ds = [(ma, ten) for ma, ten, khoa in _ds_fx(kho) if tim in _khong_dau(khoa)]
                        if kho == 'vb_mau' and not tim and fx['vb_loai'] != 'Tất cả mẫu': ds = [(m, t_) for m, t_ in ds if MAU_VAN_BAN[m]['nhom'] == fx['vb_loai']]
                        if tab == 'hieu_ung' and not tim and fx['loai'] != 'Tất cả':      # đang gõ tìm kiếm thì tìm trong mọi nhóm
                            ten_hu = dict(ds); ds = [(m, ten_hu[m]) for m in PHAN_LOAI_HIEU_UNG[fx['loai']]]
                        if kho == 'song' and not tim and fx['nd_loai'] in THE_LOAI_SONG:
                            ten_s = dict(ds); ds = [(m, ten_s[m]) for m in THE_LOAI_SONG[fx['nd_loai']]]
                        if tab in ('song', 'hieu_ung') and not tim: ds.insert(0, (None, 'Không dùng'))
                        if tab == 'song' and tim:      # gõ tìm thì tìm trong cả sóng nhạc lẫn subscribe
                            ds = [(ma, ten) for k_ in ('song', 'sub') for ma, ten, khoa in _ds_fx(k_) if tim in _khong_dau(khoa)]
                        grid_fx.clear(); fx['img'] = {}
                        kho_goc = kho
                        with grid_fx:
                            if not ds: ui.label('Không tìm thấy mục nào.').classes('text-[12px] text-slate-400')
                            for ma, ten in ds:
                                kho = ('sub' if ma in KIEU_SUB else 'song') if (tab == 'song' and ma) else kho_goc
                                act = _dang_chon(kho, ma)
                                with ui.element('div').classes('cursor-pointer rounded-lg p-1 border transition-all ' + ('border-blue-400 bg-blue-500/10' if act else 'border-[#334155] bg-[#0f172a] hover:border-slate-500')) as card:
                                    if ma is None:
                                        with ui.element('div').classes('w-full rounded bg-[#1e293b] flex items-center justify-center').style('aspect-ratio: 16/9'):
                                            ui.icon('block', size='sm').classes('text-slate-500')
                                    elif ma == 'ngaunhien':
                                        with ui.element('div').classes('w-full rounded flex items-center justify-center').style('aspect-ratio: 16/9; background: linear-gradient(135deg, #3b82f6, #a855f7, #f43f5e)'):
                                            ui.icon('casino', size='md').classes('text-white')
                                    else:
                                        im = ui.element('img').classes('w-full rounded bg-[#1e293b]').style('aspect-ratio: 16/9; display: block').props('loading=lazy')
                                        fx['img'][(kho, ma)] = im
                                        if fx['url'].get((kho, ma)): _gan_anh(im, fx['url'][(kho, ma)])
                                    ui.label(ten).classes('text-[10px] text-slate-300 leading-tight mt-1 text-center w-full')
                                card.on('click', lambda m=ma, t=kho: chon_fx(t, m))
                        _cap_nhat_nhan_fx()

                    def chon_fx(tab, ma):
                        if tab in VB_KHOA:
                            _lop_vb()[VB_KHOA[tab]] = ma
                            if not _lop_vb()['chu'].strip():      # chưa gõ chữ thì đặt chữ mẫu để thấy ngay
                                _lop_vb()['chu'] = 'Nhập chữ của bạn'
                                ve_vb()
                        elif tab == 'sub':
                            fx['nd_loai'] = 'Subscribe'
                            fx['sub']['kieu'] = None if fx['sub']['kieu'] == ma else ma
                            fx['sub']['co'] = 0
                            if fx['sub']['kieu']: num_sub_co.value = KIEU_SUB[ma][2]
                        elif tab == 'song':
                            if fx['nd_loai'] == 'Subscribe': fx['nd_loai'] = 'Sóng nhạc'
                            fx['song'] = None if fx['song'] == ma else ma
                            bc_state['song_size'] = None
                            if fx['song']: n_song.value = KIEU_SONG[fx['song']]['rong']
                        elif tab == 'hieu_ung':
                            if ma is None: fx['hu'] = []
                            elif ma in fx['hu']: fx['hu'] = [m for m in fx['hu'] if m != ma]
                            elif len(fx['hu']) >= 3:
                                ui.notify('Tối đa 3 hiệu ứng cùng lúc. Hãy bỏ bớt 1 cái trước.', type='warning', position='top'); return
                            else: fx['hu'] = fx['hu'] + [ma]
                        else:
                            sel_hieu_ung.value = ma      # ô "Chuyển cảnh" đổi -> tự vẽ lại lưới
                            return
                        ve_fx()

                    async def nap_anh_fx(tab):
                        """Dựng ảnh động minh hoạ theo từng đợt nhỏ (chỉ lần đầu, sau đó lấy từ bộ nhớ đệm)."""
                        if tab in fx['dang_nap']: return
                        fx['dang_nap'].add(tab)
                        cho = [ma for ma, _, _ in _ds_fx(tab) if (tab, ma) not in fx['url'] and ma != 'ngaunhien']
                        def _dot(ds):
                            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
                                return list(ex.map(lambda m: tao_thumb_dong(tab, m), ds))
                        while cho:
                            if tab == 'hieu_ung': cho.sort(key=lambda m: m not in PHAN_LOAI_HIEU_UNG.get(fx['loai'], ()))      # nhóm đang mở thì dựng ảnh trước
                            if tab == 'song': cho.sort(key=lambda m: m not in THE_LOAI_SONG.get(fx['nd_loai'], ()))
                            dot, cho = cho[:6], cho[6:]
                            try: kq = await run.io_bound(_dot, dot)
                            except Exception as e:
                                print(f"⚠️ Không dựng được ảnh minh hoạ: {str(e)[:120]}"); break
                            for ma, url in kq or []:
                                if not url: continue
                                fx['url'][(tab, ma)] = url
                                im = fx['img'].get((tab, ma))
                                if im is not None: _gan_anh(im, url)

                    async def doi_loai_nd(l):
                        fx['nd_loai'] = l
                        if inp_fx_tim.value: inp_fx_tim.value = ''
                        ve_fx()
                        await nap_anh_fx(_kho('song'))

                    async def doi_loai_vb(l):
                        fx['vb_loai'] = l
                        if inp_fx_tim.value: inp_fx_tim.value = ''
                        ve_fx()
                        await nap_anh_fx(_kho('van_ban'))

                    def doi_loai_fx(l):
                        fx['loai'] = l
                        if inp_fx_tim.value: inp_fx_tim.value = ''
                        ve_fx()

                    async def doi_tab_fx(tab):
                        fx['tab'] = tab
                        if inp_fx_tim.value: inp_fx_tim.value = ''
                        ve_fx()
                        await nap_anh_fx(_kho(tab))

                    def lay_cfg_song():
                        if not fx['song']: return None
                        return ap_bc_vao_song({'kieu': fx['song'], 'mau': sel_song_mau.value or 'goc', 'do_nhay': float(sel_song_nhay.value or 1.0)}, bc_state)

                    ve_vb()
                    ve_fx()
                    ui.timer(2.0, lambda: nap_anh_fx('song'), once=True)
                    ui.timer(25.0, lambda: nap_anh_fx('sub'), once=True)

                with ui.card().classes('w-full p-5 pro-card'):
                    tieu_de_buoc(4, 'Thông số render', 'Chuyển cảnh, tốc độ, chất lượng và độ dài video')
                
                    with ui.row().classes('w-full gap-3 mb-5'):
                        sel_hieu_ung = ui.select(list(CHUYEN_TIEP), value='Mờ êm ái', label='Chuyển cảnh', on_change=lambda e: ve_fx() if fx['tab'] == 'chuyen' else None).classes('grow basis-[130px] min-w-0').props('dark outlined dense')
                        sel_tg_hieu_ung = ui.select({0.5: '0.5s', 1.0: '1.0s', 1.5: '1.5s', 2.0: '2.0s'}, value=1.0, label='Thời gian').classes('grow basis-[130px] min-w-0').props('dark outlined dense')
                        sel_toc_do = ui.select({0.8: '0.8x (Chậm)', 1.0: '1.0x (Gốc)', 1.2: '1.2x (Nhanh)'}, value=1.0, label='Tốc độ').classes('grow basis-[130px] min-w-0').props('dark outlined dense')
                        sel_chat_luong = ui.select({'5000k': 'Nhẹ (CapCut)', '10000k': 'Nét cao', '20000k': 'Siêu nét'}, value='5000k', label='Chất lượng').classes('grow basis-[130px] min-w-0').props('dark outlined dense')

                    with ui.column().classes('w-full mb-5 pt-5 border-t border-[#334155] gap-3'):
                        with ui.column().classes('gap-0'):
                            ui.label('ĐỘ DÀI VIDEO').classes('text-[12px] font-bold text-slate-200 tracking-wider')
                            ui.label('Chọn cách quyết định độ dài của mỗi video').classes('text-[11px] text-slate-500')

                        dur_mode = {'value': 'khoang'}
                        nhac_cache = {'key': None, 'giay': 0, 'dang_tinh': False}
                        dur_cards = {}

                        def _tong_giay(p_el, g_el):
                            try: p = max(0, int(p_el.value or 0))
                            except Exception: p = 0
                            try: g = max(0, int(g_el.value or 0))
                            except Exception: g = 0
                            return p * 60 + g

                        def _fmt_mmss(total):
                            h, rest = divmod(int(total), 3600)
                            m, s = divmod(rest, 60)
                            return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

                        def _ds_nhac_tat_ca():
                            return chon_mot_thu_muc_chuan(app_state['ds_nhac_chuan'], app_state.get('chuan_idx', 0)) + app_state['ds_nhac_hay'] + app_state['ds_nhac_thuong'] + app_state.get('ds_nhac_suno', [])

                        def lay_do_dai():
                            all_songs = _ds_nhac_tat_ca()
                            tong = 0
                            loi = []
                            for f in all_songs:
                                dur = get_video_duration(f) if os.path.exists(f) else 0.0
                                if dur > 0:
                                    tong += dur
                                else:
                                    loi.append(os.path.basename(f))

                            if loi:
                                msg = f"{loi[0]}" if len(loi) == 1 else f"{loi[0]} và {len(loi)-1} bài khác"
                                print(f"⚠️ Phát hiện {len(loi)} bài nhạc hỏng (Đã tự động bỏ qua): {msg}")

                            if tong == 0 and all_songs:
                                raise Exception("Tất cả nhạc đều hỏng!")

                            return tong

                        def cap_nhat_tom_tat(*_):
                            # tự đổi giây >= 60 thành phút (vd 90 giây -> 1 phút 30 giây)
                            for p_el, g_el in ((min_phut, min_giay), (max_phut, max_giay)):
                                try: g = int(g_el.value or 0)
                                except Exception: g = 0
                                if g >= 60 or g < 0:
                                    try: p = int(p_el.value or 0)
                                    except Exception: p = 0
                                    extra, g_new = divmod(g, 60)
                                    p_el.value = max(0, p + extra)
                                    g_el.value = g_new
                            lo, hi = _tong_giay(min_phut, min_giay), _tong_giay(max_phut, max_giay)
                            if lo > hi: lo, hi = hi, lo
                            if hi == 0:
                                lbl_tom_tat.text = 'Không giới hạn: video chạy hết toàn bộ nhạc đã nạp'
                            elif lo == hi:
                                lbl_tom_tat.text = f'Mỗi video dài đúng {_fmt_mmss(lo)} (phút:giây)'
                            else:
                                lbl_tom_tat.text = f'Mỗi video dài ngẫu nhiên từ {_fmt_mmss(lo)} đến {_fmt_mmss(hi)} (phút:giây)'

                        NUM_PROPS = 'dark outlined dense input-class="text-center font-bold text-[16px] text-white"'

                        def o_thoi_gian(tieu_de, mo_ta, icon_name, icon_color, phut, giay):
                            with ui.column().classes('grow basis-[240px] min-w-0 gap-2 p-3 list-row'):
                                with ui.row().classes('items-center gap-2'):
                                    ui.icon(icon_name, size='xs').classes(icon_color)
                                    with ui.column().classes('gap-0'):
                                        ui.label(tieu_de).classes('text-[12px] font-bold text-slate-100')
                                        ui.label(mo_ta).classes('text-[10px] text-slate-500')
                                with ui.row().classes('items-center gap-2 flex-nowrap'):
                                    p_el = ui.number(value=phut, min=0, max=999, step=1, format='%d', on_change=cap_nhat_tom_tat).classes('grow basis-[90px] min-w-[80px]').props(NUM_PROPS + ' suffix="phút"')
                                    ui.label(':').classes('text-slate-400 font-bold')
                                    g_el = ui.number(value=giay, min=0, max=59, step=1, format='%d', on_change=cap_nhat_tom_tat).classes('grow basis-[90px] min-w-[80px]').props(NUM_PROPS + ' suffix="giây"')
                            return p_el, g_el

                        def _ve_lai_dur_mode():
                            for k, (card, ic, chk) in dur_cards.items():
                                active = (dur_mode['value'] == k)
                                card.classes(replace='flex-1 basis-0 min-w-0 gap-1 p-3 rounded-xl cursor-pointer transition-all relative border ' + ('border-blue-400 bg-blue-500/10' if active else 'border-[#334155] bg-[#0f172a] hover:border-slate-500'))
                                ic.classes(replace='text-blue-400' if active else 'text-slate-500')
                                chk.set_visibility(active)
                            panel_khoang.set_visibility(dur_mode['value'] == 'khoang')
                            panel_nhac.set_visibility(dur_mode['value'] == 'nhac')

                        async def tinh_nhac(force=True):
                            """Tính tổng thời lượng toàn bộ nhạc đã nạp (chạy nền, có lưu tạm để không tính lại khi nhạc không đổi)."""
                            ds = _ds_nhac_tat_ca()
                            key = tuple(ds)
                            if not ds:
                                nhac_cache.update(key=key, giay=0)
                                lbl_nhac_tong.text = '--:--'
                                lbl_nhac_chi_tiet.text = 'Chưa nạp nhạc. Hãy chọn thư mục nhạc ở khung ÂM NHẠC.'
                                return 0
                            if not force and nhac_cache['key'] == key and nhac_cache['giay'] > 0:
                                return nhac_cache['giay']
                            if nhac_cache['dang_tinh']:
                                return 0
                            nhac_cache['dang_tinh'] = True
                            btn_tinh_nhac.disable()
                            lbl_nhac_chi_tiet.text = 'Đang tính thời lượng nhạc...'
                            try:
                                giay = await run.io_bound(lay_do_dai)
                            except Exception as e:
                                lbl_nhac_tong.text = '--:--'
                                lbl_nhac_chi_tiet.text = f'❌ {e}'
                                print(f"🚨 [LỖI TÍNH NHẠC]: {e}")
                                return 0
                            finally:
                                nhac_cache['dang_tinh'] = False
                                btn_tinh_nhac.enable()
                            nhac_cache.update(key=key, giay=giay)
                            lbl_nhac_tong.text = _fmt_mmss(giay)
                            lbl_nhac_chi_tiet.text = (f"{len(ds)} bài  •  Chuẩn {len(app_state['ds_nhac_chuan'])}  •  Ưu Tiên {len(app_state['ds_nhac_hay'])}  •  Phụ {len(app_state['ds_nhac_thuong'])}"
                                                      f"  •  Suno {len(app_state.get('ds_nhac_suno', []))}")
                            return giay

                        async def chon_dur_mode(k):
                            if dur_mode['value'] != k:
                                dur_mode['value'] = k
                                _ve_lai_dur_mode()
                            if k == 'nhac':
                                await tinh_nhac(force=False)

                        async def _theo_doi_nhac():
                            # đang ở chế độ "Khớp theo nhạc" mà người dùng đổi nhạc -> tự tính lại
                            if dur_mode['value'] == 'nhac' and not nhac_cache['dang_tinh'] and tuple(_ds_nhac_tat_ca()) != nhac_cache['key']:
                                await tinh_nhac(force=True)

                        with ui.row().classes('w-full gap-2 flex-nowrap'):
                            for _k, _icon, _title, _sub in [('khoang', 'tune', 'Tự chọn khoảng', 'Ngẫu nhiên từ … đến …'),
                                                            ('nhac', 'music_note', 'Khớp theo nhạc', 'Dài bằng toàn bộ nhạc đã nạp')]:
                                with ui.column().classes('flex-1 basis-0 min-w-0 gap-1 p-3 rounded-xl cursor-pointer border border-[#334155] bg-[#0f172a]') as _card:
                                    _ic = ui.icon(_icon, size='sm').classes('text-slate-500')
                                    ui.label(_title).classes('text-[12px] font-bold text-slate-100 leading-tight')
                                    ui.label(_sub).classes('text-[10px] text-slate-400 leading-tight')
                                    _chk = ui.icon('check_circle', size='xs').classes('absolute top-2 right-2 text-blue-400')
                                _card.on('click', lambda k=_k: chon_dur_mode(k))
                                dur_cards[_k] = (_card, _ic, _chk)

                        # ---------- Chế độ 1: tự chọn khoảng ----------
                        panel_khoang = ui.column().classes('w-full gap-3')
                        with panel_khoang:
                            ui.label('Mỗi video được chọn ngẫu nhiên một độ dài nằm trong khoảng bên dưới').classes('text-[11px] text-slate-500')
                            with ui.row().classes('w-full gap-3 items-stretch'):
                                min_phut, min_giay = o_thoi_gian('Ngắn nhất', 'Độ dài tối thiểu', 'south', 'text-emerald-400', 20, 0)
                                max_phut, max_giay = o_thoi_gian('Dài nhất', 'Độ dài tối đa', 'north', 'text-amber-400', 30, 0)

                            with ui.row().classes('w-full items-center gap-2 px-3 py-2 rounded-lg bg-blue-500/10 border border-blue-500/20 flex-nowrap'):
                                ui.icon('schedule', size='xs').classes('text-blue-400')
                                lbl_tom_tat = ui.label('').classes('text-[12px] font-semibold text-blue-300')
                            cap_nhat_tom_tat()

                            sel_che_do_nhac = ui.select(['Lặp vô tận', 'Không lặp (Báo lỗi)'], value='Lặp vô tận', label='Khi nhạc ngắn hơn độ dài video').classes('w-full').props('dark outlined dense')
                            ui.label('Lặp vô tận: nhạc tự phát lại cho đủ độ dài  •  Không lặp: chỉ dùng nhạc đã có (thiếu sẽ đắp bằng Nhạc Suno hoặc báo lỗi)').classes('text-[11px] text-slate-500 -mt-2')

                        # ---------- Chế độ 2: khớp theo nhạc ----------
                        panel_nhac = ui.column().classes('w-full gap-3')
                        with panel_nhac:
                            with ui.row().classes('w-full items-center gap-4 p-4 list-row flex-nowrap'):
                                ui.icon('music_note', size='md').classes('text-pink-400 shrink-0')
                                with ui.column().classes('gap-0 grow min-w-0'):
                                    ui.label('Tổng thời lượng nhạc').classes('text-[11px] text-slate-400')
                                    lbl_nhac_tong = ui.label('--:--').classes('text-2xl font-bold text-white font-mono')
                                    lbl_nhac_chi_tiet = ui.label('Chưa tính').classes('text-[11px] text-slate-400 truncate w-full')
                                btn_tinh_nhac = ui.button('Tính lại', icon='refresh', on_click=lambda: tinh_nhac(force=True)).props('outline no-caps size="sm" color="primary"').classes('shrink-0 border-[#334155]')
                            ui.label('Mỗi video dài đúng bằng tổng nhạc: phát hết Ưu Tiên → Phụ → Suno, không lặp và không bị cắt giữa bài. Đổi nhạc thì thời lượng tự cập nhật.').classes('text-[11px] text-slate-500 leading-snug')

                        _ve_lai_dur_mode()
                        ui.timer(1.5, _theo_doi_nhac)

                    def chon_khung_tiep_theo():
                        """Mỗi dự án lấy 1 khung: xáo trộn rồi lần lượt hết vòng mới sang vòng khác (không trùng khung liền trước)."""
                        ds = [f for f in app_state.get('ds_khung', []) if os.path.exists(f)]
                        if not ds: return ""
                        hq = [f for f in app_state.get('khung_hang_doi', []) if f in ds]
                        if not hq:
                            hq = ds.copy(); random.shuffle(hq)
                            if len(hq) > 1 and hq[0] == app_state.get('khung_cuoi'): hq.append(hq.pop(0))
                        f = hq.pop(0)
                        app_state['khung_hang_doi'] = hq; app_state['khung_cuoi'] = f
                        return f

                    def chon_intro_tiep_theo():
                        """Mỗi dự án lấy 1 intro: 'xoay' = xáo trộn rồi hết vòng mới sang vòng khác (không trùng intro liền trước); 'thu_tu' = lần lượt theo thứ tự đã chọn."""
                        ds = [f for f in app_state.get('ds_intro', []) if os.path.exists(f)]
                        if not ds: return ""
                        if app_state.get('intro_mode', 'xoay') == 'thu_tu':
                            i = app_state.get('intro_idx', 0) % len(ds)
                            app_state['intro_idx'] = i + 1
                            return ds[i]
                        hq = [f for f in app_state.get('intro_hang_doi', []) if f in ds]
                        if not hq:
                            hq = ds.copy(); random.shuffle(hq)
                            if len(hq) > 1 and hq[0] == app_state.get('intro_cuoi'): hq.append(hq.pop(0))
                        f = hq.pop(0)
                        app_state['intro_hang_doi'] = hq; app_state['intro_cuoi'] = f
                        return f

                    async def add_to_queue():
                        if not (app_state['ds_video'] or app_state.get('video_don')) or (not app_state['ds_nhac_hay'] and not app_state['ds_nhac_chuan'] and not app_state['ds_nhac_thuong'] and not app_state.get('ds_nhac_suno', [])):
                            ui.notify('Lỗi: Thiếu Video nền hoặc Nhạc!', type='negative')
                            return
                    
                        # --- Danh sách dự án cần tạo: chế độ xuyên suốt => MỖI video 1 dự án; chế độ gộp => 1 dự án chung ---
                        ds_don = list(app_state.get('video_don') or [])
                        ds_cac_du_an = [[v] for v in ds_don] if ds_don else [app_state['ds_video'].copy()]
                        so_du_an = len(ds_cac_du_an)
                        che_do_video_dung = 'xuyen_suot' if ds_don else 'gop'

                        che_do_nhac_dung = sel_che_do_nhac.value
                        tong_giay_nhac = None
                        lo = hi = 0
                        if dur_mode['value'] == 'nhac':
                            # KHỚP THEO NHẠC: video dài đúng bằng tổng toàn bộ nhạc, phát hết không lặp
                            tong_giay_nhac = await tinh_nhac(force=False)
                            if not tong_giay_nhac:
                                ui.notify('Không tính được thời lượng nhạc. Hãy kiểm tra lại thư mục nhạc.', type='negative', position='top', timeout=6000)
                                return
                            che_do_nhac_dung = 'Không lặp (Báo lỗi)'
                        else:
                            lo, hi = _tong_giay(min_phut, min_giay), _tong_giay(max_phut, max_giay)
                            if lo > hi: lo, hi = hi, lo
                            if 'Không lặp' in sel_che_do_nhac.value and hi > 0:
                                ui.notify('Đang đối chiếu thời gian nhạc...', type='info')
                                try:
                                    tong_giay_nhac = await run.io_bound(lay_do_dai)
                                except Exception as e:
                                    ui.notify(f"❌ KHÔNG THỂ THÊM: {str(e)}", type='negative', position='top', timeout=8000)
                                    return
                                if lo > tong_giay_nhac:
                                    ui.notify(f'Cảnh báo: Thời gian tối thiểu ({lo}s) vượt quá tổng thời lượng Nhạc ({int(tong_giay_nhac)}s).', type='negative', position='top', timeout=5000)
                                    return

                        def chon_t_secs():
                            if dur_mode['value'] == 'nhac':
                                return int(math.ceil(tong_giay_nhac))
                            if hi <= 0:
                                return 0
                            top = hi if tong_giay_nhac is None else max(lo, min(hi, int(tong_giay_nhac)))
                            return random.randint(lo, top)

                        # --- Cấu hình lời chạy theo nhạc ---
                        cfg_loi = None
                        if sw_loi.value:
                            cfg_loi = lay_cfg_loi()
                            _LOI_DA_LAM_MOI.clear()      # lượt render mới -> mỗi bài được xoá lời cũ + nhận diện lại 1 lần
                            if cfg_loi['nguon'] == 'file':
                                tat_ca_bai = app_state['ds_nhac_hay'] + app_state['ds_nhac_chuan'] + app_state['ds_nhac_thuong'] + app_state.get('ds_nhac_suno', [])
                                if not any(tim_file_loi(b) for b in tat_ca_bai):
                                    ui.notify('Bạn chọn "Chỉ dùng file lời có sẵn" nhưng chưa thấy file .srt nào cạnh bài nhạc (phải trùng tên với bài nhạc). '
                                              'Hãy đặt file lời vào hoặc đổi sang "Tự nhận diện lời bằng AI".', type='warning', position='top', timeout=9000)
                                    return

                        # --- Đặt tên theo thứ tự: video1, video2, video3... (tăng số cuối của tên bạn đặt) ---
                        ten_goc = (input_ten.value or "video1").strip() or "video1"
                        prefix_name = ten_goc.rstrip('0123456789')
                        co_so = prefix_name != ten_goc
                        so_bat_dau = 1
                        if co_so:
                            try: so_bat_dau = int(ten_goc[len(prefix_name):])
                            except Exception: co_so = False

                        lich_khung = lay_lich_khung()
                        if app_state.get('khung_kieu') == 'moc' and app_state.get('ds_khung') and not lich_khung:
                            ui.notify('Bạn chọn "tự đặt thời điểm" nhưng chưa đặt mốc khung nào. Hãy bấm "Đặt thời điểm từng khung", hoặc đổi cách dùng khung.', type='warning', position='top', timeout=8000)
                            return
                        ten_da_them = []
                        for idx, ds_v in enumerate(ds_cac_du_an):
                            if co_so: ten = f"{prefix_name}{so_bat_dau + idx}"
                            elif so_du_an > 1: ten = f"{ten_goc}{idx + 1}"
                            else: ten = ten_goc
                            du_an = {
                                "ten_file": ten,
                                "ds_video": ds_v,
                                "che_do_video": che_do_video_dung,

                                "ds_nhac_hay": app_state['ds_nhac_hay'].copy(),
                                "ds_nhac_chuan": chon_mot_thu_muc_chuan(app_state['ds_nhac_chuan'], app_state.get('chuan_idx', 0)),
                                "ds_nhac_thuong": app_state['ds_nhac_thuong'].copy(),
                                "ds_nhac_suno": app_state.get('ds_nhac_suno', []).copy(),
                                "file_intro": chon_intro_tiep_theo(), "file_outro": app_state.get('file_outro', ""),
                                "file_khung": "" if lich_khung else chon_khung_tiep_theo(), "khung_lich": copy.deepcopy(lich_khung),
                                "file_logo": app_state.get('file_logo', ""), "logo_pos": app_state.get('logo_pos', 'tr'), "logo_size": app_state.get('logo_size', 12), "bo_cuc": lay_bo_cuc(), "bc_state": copy.deepcopy(bc_state),
                                "target_seconds": chon_t_secs(), "output_dir": app_state['output_dir'],
                                "hieu_ung": sel_hieu_ung.value, "tg_hieu_ung": sel_tg_hieu_ung.value,
                                "v_speed": sel_toc_do.value,
                                "che_do_nhac": che_do_nhac_dung,
                                "chat_luong": sel_chat_luong.value,
                                "cfg_loi": dict(cfg_loi) if cfg_loi else None,
                                "cfg_song": lay_cfg_song(), "hieu_ung_video": chot_hieu_ung(fx['hu']), "van_ban": vb_co_chu(fx['vb']), "sub": sub_co(fx['sub']),
                                "trang_thai": "Chờ xử lý", "color": "slate-400", "progress": 0
                            }
                            ap_bc_vao_du_an(du_an)
                            app_state['hang_doi'].append(du_an)
                            app_state['chuan_idx'] = app_state.get('chuan_idx', 0) + 1   # list kế tiếp -> thư mục Chuẩn kế tiếp
                            ten_da_them.append(ten)
                        ve_lai_hang_doi()

                        # tên cho lần thêm tiếp theo
                        if co_so: input_ten.value = f"{prefix_name}{so_bat_dau + so_du_an}"
                        elif so_du_an > 1: input_ten.value = f"{ten_goc}{so_du_an + 1}"
                        if so_du_an > 1:
                            ui.notify(f'Đã thêm {so_du_an} video vào hàng đợi: {ten_da_them[0]} → {ten_da_them[-1]}', type='positive', position='top')

                    ui.button('THÊM VÀO HÀNG ĐỢI RENDER', icon='playlist_add', on_click=add_to_queue).classes('w-full h-[45px] rounded-lg btn-main')

        with ui.element('div').classes('rsp-col custom-scrollbar'):

            with col_a:   # thẻ xem trước nằm dưới Kho tài nguyên (cột 1), hàng đợi render riêng ở cột 3
                # ---------- XEM TRƯỚC TRỰC TIẾP: video nền + khung + logo (+ lời), tự cập nhật khi có thay đổi ----------
                with ui.card().classes('w-full pro-card p-4 gap-2'):
                    with ui.row().classes('w-full items-center justify-between flex-nowrap'):
                        with ui.row().classes('items-center gap-2 flex-nowrap'):
                            ui.icon('visibility', size='sm').classes('text-blue-400')
                            ui.label('XEM TRƯỚC TRỰC TIẾP').classes('text-xs font-bold text-blue-400 tracking-widest uppercase')
                        with ui.row().classes('items-center gap-2 flex-nowrap'):
                            btn_pv_reset = ui.button('Đặt lại vị trí', icon='restart_alt').props('outline no-caps dense size="sm" color="primary"').classes('border-[#334155] px-2')
                            lbl_pv_tt = ui.label('Tự cập nhật khi bạn thay đổi').classes('text-[11px] text-slate-500 text-right')
                    sel_pv_video = ui.select({'__first__': 'Video đầu tiên'}, value='__first__', label='Xem thử với video').props('dark outlined dense').classes('w-full')
                    sel_pv_khung = ui.select({'__none__': 'Không dùng khung'}, value='__none__', label='Xem thử với khung').props('dark outlined dense').classes('w-full')
                    with ui.element('div').classes('w-full rounded-lg border border-[#334155] bg-[#0f172a] overflow-hidden flex items-center justify-center').style('height:var(--pv-h)').props('id=rsp-pv-wrap'):
                        pv_img = ui.element('img').style('height:var(--pv-h);width:100%;object-fit:contain')
                        pv_video = ui.video('', controls=False, autoplay=True, muted=True, loop=True).style('height:var(--pv-h);width:100%;object-fit:contain')
                    pv_img.set_visibility(False); pv_video.set_visibility(False)
                    with ui.row().classes('w-full gap-2 flex-nowrap'):
                        def _doi_chu(e):
                            try: bc_state['loi_size'] = float(e.value) if e.value else None
                            except Exception: pass
                        def _doi_logo(e):
                            try:
                                if e.value: num_logo_size.value = int(e.value)
                            except Exception: pass
                        def _doi_khung_so(e):
                            try:
                                if e.value: bc_state['khung'] = [bc_state['khung'][0], bc_state['khung'][1], float(e.value)]
                            except Exception: pass
                        n_chu = ui.number('Cỡ chữ lời', value=float(sel_co_chu_loi.value), min=2, max=16, step=0.5, format='%.1f', on_change=_doi_chu).props('dark outlined dense').classes('grow basis-0 min-w-0')
                        n_logo = ui.number('Cỡ logo %', value=int(app_state.get('logo_size', 12)), min=3, max=50, step=1, format='%.0f', on_change=_doi_logo).props('dark outlined dense').classes('grow basis-0 min-w-0')
                        n_khung = ui.number('Cỡ khung %', value=100, min=30, max=200, step=5, format='%.0f', on_change=_doi_khung_so).props('dark outlined dense').classes('grow basis-0 min-w-0')
                        def _doi_song(e):
                            try:
                                v = float(e.value) if e.value else None
                                md = KIEU_SONG[fx['song']]['rong'] if fx['song'] else None
                                bc_state['song_size'] = None if (v is None or v == md) else v
                            except Exception: pass
                        n_song = ui.number('Cỡ sóng %', value=50, min=5, max=100, step=2, format='%.0f', on_change=_doi_song).props('dark outlined dense').classes('grow basis-0 min-w-0')
                        sel_co_chu_loi.on_value_change(lambda e: setattr(n_chu, 'value', float(e.value)))
                        num_logo_size.on_value_change(lambda e: setattr(n_logo, 'value', int(e.value or 12)))
                    ui.label('KÉO THẢ chấm "Sub", "Chữ", "Sóng", "Lời", "Logo", "Khung" trên video xem trước để đổi vị trí; gõ số vào các ô Cỡ để chỉnh kích thước chính xác. Intro/Outro không bị đè khung và logo.').classes('text-[11px] text-slate-500 leading-snug')

                    pv_state = {'done': None, 'pending': None, 'busy': False, 'ds_khung': None}

                    # ---------- KÉO THẢ NGAY TRÊN BẢN XEM TRƯỚC: lời / logo / khung (vị trí áp dụng cho cả lúc render) ----------
                    def lay_bo_cuc():
                        return bo_cuc_tu_bc(bc_state)

                    def _on_rsp_drag(e):
                        a = e.args
                        if isinstance(a, list) and a: a = a[0]
                        if isinstance(a, dict) and 'detail' in a: a = a['detail']
                        if not isinstance(a, dict): return
                        pid, k = str(a.get('id') or 'main'), a.get('k')
                        d = None
                        if pid == 'main':
                            tgt = bc_state
                        else:
                            try:
                                d = app_state['hang_doi'][int(pid[1:])]
                            except Exception:
                                return
                            tgt = d.setdefault('bc_state', bc_mac_dinh())
                        try:
                            if k == 'sub':
                                v_ = fx['sub'] if d is None else d.get('sub')
                                if v_: v_['x'], v_['y'] = round(float(a['x']), 1), round(float(a['y']), 1)
                                return
                            if str(k).startswith('vb'):
                                v_ = (fx['vb'] if d is None else d.get('van_ban') or [])[int(str(k)[2:])]
                                v_['x'], v_['y'] = round(float(a['x']), 1), round(float(a['y']), 1)
                                return
                            if k in ('loi', 'logo', 'song') and 'x' in a:
                                tgt[k] = [round(float(a['x']), 1), round(float(a['y']), 1)]
                            elif k == 'khung':
                                cu = tgt.get('khung') or [50.0, 50.0, 100.0]
                                tgt['khung'] = [round(float(a['x']), 1) if 'x' in a else cu[0], round(float(a['y']), 1) if 'y' in a else cu[1],
                                                round(float(a['s']), 0) if 's' in a else cu[2]]
                            if 'size' in a:
                                v = float(a['size'])
                                if k == 'loi':
                                    tgt['loi_size'] = round(v, 1)
                                elif k == 'logo':
                                    if pid == 'main': num_logo_size.value = int(round(v))
                                    else: tgt['logo_size'] = int(round(v))
                        except Exception:
                            return
                        if d is not None:
                            ap_bc_vao_du_an(d)
                    ui.element('div').props('id=rsp-bridge').style('display:none').on('rsp_drag', _on_rsp_drag, args=['detail'])

                    def dat_lai_bo_cuc():
                        bc_state.update(bc_mac_dinh())
                        n_chu.value = float(sel_co_chu_loi.value); n_khung.value = 100
                        if fx['song']: n_song.value = KIEU_SONG[fx['song']]['rong']
                        fx['sub']['x'], fx['sub']['y'] = sub_mac_dinh()['x'], sub_mac_dinh()['y']
                        for i_, v_ in enumerate(fx['vb']): v_['x'], v_['y'] = vb_mac_dinh(i_)['x'], vb_mac_dinh(i_)['y']
                        ui.notify('Đã đặt lại vị trí lời / logo / khung về mặc định.', type='info', position='top')
                    btn_pv_reset.on_click(dat_lai_bo_cuc)

                    def _pv_handles():
                        return tinh_handles(bc_state, sel_vi_tri_loi.value, float(sel_co_chu_loi.value), bool(sw_loi.value),
                                            app_state.get('file_logo', ''), app_state.get('logo_pos', 'tr'), app_state.get('logo_size', 12),
                                            sel_pv_khung.value not in (None, '__none__'), fx['song'], fx['vb'], fx['sub'])

                    def _pv_cap_nhat_ds_khung():
                        ds = list(app_state.get('ds_khung', []))
                        nhieu = app_state.get('khung_kieu', 'mot') != 'mot' and len(ds) > 1
                        if ds != pv_state['ds_khung'] or nhieu != pv_state.get('nhieu'):
                            pv_state['nhieu'] = nhieu
                            pv_state['ds_khung'] = ds
                            opts = {'__none__': 'Không dùng khung'}
                            if nhieu: opts['__lich__'] = 'Xem lần lượt các khung (lướt nhanh)'
                            for f_ in ds: opts[f_] = os.path.basename(f_)
                            sel_pv_khung.set_options(opts, value=('__lich__' if nhieu else ds[0] if ds else '__none__'))

                    def _pv_cap_nhat_ds_video():
                        ds = list(app_state['ds_video'] or app_state.get('video_don') or [])
                        if ds != pv_state.get('ds_video'):
                            pv_state['ds_video'] = ds
                            opts = {'__first__': 'Video đầu tiên'}
                            for f_ in ds: opts[f_] = os.path.basename(f_)
                            sel_pv_video.set_options(opts, value='__first__')

                    def _pv_lay_tham_so():
                        cfg = lay_cfg_loi() if sw_loi.value else None
                        vids = app_state['ds_video'] or app_state.get('video_don') or []
                        vpath = vids[0] if vids else ''
                        if sel_pv_video.value not in (None, '__first__') and sel_pv_video.value in vids: vpath = sel_pv_video.value
                        khung = '' if sel_pv_khung.value in (None, '__none__') else sel_pv_khung.value
                        if khung == '__lich__':
                            lich_ = lay_lich_khung()
                            khung = {'ds': khung_trong_lich(lich_), 'doi': lich_.get('doi'), 'tg_doi': lich_.get('tg_doi')} if lich_ else (app_state.get('ds_khung') or [''])[0]
                        text = inp_pv.value if cfg else ''
                        bc = lay_bo_cuc()
                        cfg_s, hu = lay_cfg_song(), list(fx['hu'])
                        vb = vb_co_chu(fx['vb'])
                        nhac = _nhac_xem_thu(app_state) if (cfg_s or hu or vb) else ''
                        sb = sub_co(fx['sub'])
                        sig = (repr(sb), repr(vb), repr(cfg_s), repr(hu), nhac, repr(sorted(cfg.items(), key=lambda kv: str(kv[0]))) if cfg else '', text, vpath, repr(khung),
                               app_state.get('file_logo', ''), app_state.get('logo_pos', 'tr'), app_state.get('logo_size', 12), repr(sorted(bc.items())))
                        return sig, (cfg, text, vpath, khung, app_state.get('file_logo', ''), app_state.get('logo_pos', 'tr'), app_state.get('logo_size', 12), bc, 'pv', cfg_s, hu, nhac, vb, sb)

                    async def _pv_tick():
                        if pv_state['busy']: return
                        try:
                            _pv_cap_nhat_ds_khung()
                            _pv_cap_nhat_ds_video()
                            ui.run_javascript('window.rspSet && rspSet(' + json.dumps(_pv_handles()) + ', "main")')
                            sig, tham_so = _pv_lay_tham_so()
                        except Exception:
                            return
                        if sig == pv_state['done']:
                            pv_state['pending'] = None; return
                        if sig != pv_state['pending']:      # còn đang thay đổi -> đợi nhịp sau cho ổn định rồi mới dựng
                            pv_state['pending'] = sig; return
                        pv_state['busy'] = True
                        lbl_pv_tt.text = 'Đang cập nhật xem trước...'
                        try:
                            ok, kq, loai = await run.io_bound(tao_preview_tong, *tham_so)
                        except Exception as e:
                            ok, kq, loai = False, str(e)[:200], ''
                        finally:
                            pv_state['busy'] = False
                        pv_state['done'] = sig
                        if not ok:
                            lbl_pv_tt.text = '❌ ' + str(kq)[:120]
                            return
                        url = f'/rsp_preview/{os.path.basename(kq)}?v={int(time.time() * 1000)}'
                        if loai == 'video':
                            pv_img.set_visibility(False); pv_video.set_source(url); pv_video.set_visibility(True)
                        else:
                            pv_video.set_visibility(False); pv_img._props.__setitem__('src', url) or pv_img.update(); pv_img.set_visibility(True)
                        lbl_pv_tt.text = 'Đã cập nhật • tự cập nhật khi bạn thay đổi'

                    ui.timer(0.8, _pv_tick)

            with ui.card().classes('w-full pro-card p-0 flex flex-col overflow-hidden rsp-queue'):
                with ui.row().classes('w-full px-4 sm:px-6 py-3 gap-2 border-b border-[#334155] items-center justify-between bg-[#1e293b] shrink-0'):
                    with ui.row().classes('items-center gap-2'):
                        ui.icon('format_list_bulleted', size='sm', color='slate-400')
                        ui.label('DANH SÁCH RENDER').classes('text-xs font-bold text-blue-400 tracking-widest uppercase')
                    with ui.row().classes('items-center gap-4'):
                        sel_parallel = ui.select(options={1: '1 Luồng', 2: '2 Luồng (Chuẩn)', 3: '3 Luồng', 4: '4 Luồng (Vắt kiệt)'}, value=2).props('dark outlined dense borderless').classes('w-[200px] min-w-[170px] text-[13px] font-semibold text-slate-200')
                        ui.button('XÓA TẤT CẢ', on_click=lambda: [app_state['hang_doi'].clear(), ve_lai_hang_doi()]).props('flat color="red-400" size="sm"').classes('hover:bg-red-500/10 font-medium')

                with ui.column().classes('w-full px-5 pt-3 pb-1 gap-1 bg-[#1e293b] border-b border-[#334155] shrink-0'):
                    with ui.row().classes('w-full items-center justify-between'):
                        ui.label('TỔNG TIẾN ĐỘ XỬ LÝ').classes('text-[10px] font-bold text-slate-400 tracking-wider')
                        overall_pct_lbl = ui.label('0%').classes('text-[11px] font-bold text-blue-400')
                    overall_progress = ui.linear_progress(value=0, show_value=False).props('rounded size="8px" color="blue-400" track-color="#0f172a"').classes('w-full')

                queue_container = ui.column().classes('w-full flex-1 overflow-y-auto p-4 gap-2 custom-scrollbar min-h-0 bg-[#0f172a]')

                def update_status(index, text, color, percent=None):
                    if index < len(app_state['hang_doi']):
                        app_state['hang_doi'][index]['trang_thai'] = text
                        app_state['hang_doi'][index]['color'] = color
                        if percent is not None:
                            app_state['hang_doi'][index]['progress'] = max(0, min(100, percent))

                ui_elements = {}

                def _phu_de(d):
                    return (f"Thời lượng: {d['target_seconds']//60} phút {d['target_seconds']%60:02d}s • Cân bằng phần cứng{' • Có lyric' if d.get('cfg_loi') else ''}{(' • Khung: ' + (mo_ta_lich_khung(d['khung_lich']) if d.get('khung_lich') else os.path.basename(d['file_khung']))) if (d.get('khung_lich') or d.get('file_khung')) else ''}{' • Có logo' if d.get('file_logo') else ''}{(' • Sub: ' + KIEU_SUB[d['sub']['kieu']][0]) if d.get('sub') else ''}{(' • Chữ: ' + vb_ten_ngan(d['van_ban'])) if d.get('van_ban') else ''}{(' • Sóng: ' + KIEU_SONG[d['cfg_song']['kieu']]['ten']) if d.get('cfg_song') else ''}{(' • Hiệu ứng: ' + ', '.join(HIEU_UNG_VIDEO[m][0] for m in d['hieu_ung_video'])) if d.get('hieu_ung_video') else ''}{(' • Intro: ' + os.path.basename(d['file_intro'])) if d.get('file_intro') else ''}")

                def dung_pane_hang_doi(i, d):
                    """Ô xem trước riêng của 1 video trong hàng đợi: kéo thả lời / logo / khung, kéo chấm vuông để đổi cỡ."""
                    pid = f'q{i}'
                    ps = {'done': None, 'pending': None, 'busy': False}
                    d.setdefault('bc_state', bc_mac_dinh())
                    with ui.expansion('Xem trước & chỉnh vị trí video này', icon='visibility').classes('w-full rounded-lg border border-[#334155] text-slate-200').props('dense dark') as exp:
                        with ui.column().classes('w-full gap-2 p-2'):
                            lbl_q = ui.label('Đang dựng xem trước...').classes('text-[11px] text-slate-500')
                            with ui.element('div').classes('w-full rounded-lg border border-[#334155] bg-[#0f172a] overflow-hidden flex items-center justify-center').style('height:220px').props(f'id=rsp-pv-wrap-{pid}'):
                                q_img = ui.element('img').style('height:220px;width:100%;object-fit:contain')
                                q_vid = ui.video('', controls=False, autoplay=True, muted=True, loop=True).style('height:220px;width:100%;object-fit:contain')
                            q_img.set_visibility(False); q_vid.set_visibility(False)
                            cfg0 = d.get('cfg_loi') or {}
                            with ui.row().classes('w-full gap-2 flex-nowrap'):
                                def _q_chu(e, dd=d):
                                    try: dd['bc_state']['loi_size'] = float(e.value) if e.value else None; ap_bc_vao_du_an(dd)
                                    except Exception: pass
                                def _q_logo(e, dd=d):
                                    try: dd['bc_state']['logo_size'] = int(e.value) if e.value else None; ap_bc_vao_du_an(dd)
                                    except Exception: pass
                                def _q_khung(e, dd=d):
                                    try:
                                        kh = dd['bc_state'].get('khung') or [50.0, 50.0, 100.0]
                                        if e.value: dd['bc_state']['khung'] = [kh[0], kh[1], float(e.value)]
                                        ap_bc_vao_du_an(dd)
                                    except Exception: pass
                                q_chu = ui.number('Cỡ chữ lời', value=float(d['bc_state'].get('loi_size') or cfg0.get('co_chu', 6.0)), min=2, max=16, step=0.5, format='%.1f', on_change=_q_chu).props('dark outlined dense').classes('grow basis-0 min-w-0')
                                q_logo = ui.number('Cỡ logo %', value=int(d['bc_state'].get('logo_size') or d.get('logo_size', 12)), min=3, max=50, step=1, format='%.0f', on_change=_q_logo).props('dark outlined dense').classes('grow basis-0 min-w-0')
                                q_khung = ui.number('Cỡ khung %', value=float((d['bc_state'].get('khung') or [50, 50, 100])[2]), min=30, max=200, step=5, format='%.0f', on_change=_q_khung).props('dark outlined dense').classes('grow basis-0 min-w-0')
                                song0 = d.get('cfg_song') or {}
                                rong0 = KIEU_SONG[song0['kieu']]['rong'] if song0 else 50
                                def _q_song(e, dd=d, md=rong0):
                                    try:
                                        v = float(e.value) if e.value else None
                                        dd['bc_state']['song_size'] = None if (v is None or v == md) else v
                                        ap_bc_vao_du_an(dd)
                                    except Exception: pass
                                q_song = ui.number('Cỡ sóng %', value=float(d['bc_state'].get('song_size') or rong0), min=5, max=100, step=2, format='%.0f', on_change=_q_song).props('dark outlined dense').classes('grow basis-0 min-w-0')
                                if not song0: q_song.disable()
                                if not cfg0: q_chu.disable()
                                if not d.get('file_logo'): q_logo.disable()
                                if not (d.get('file_khung') or d.get('khung_lich')): q_khung.disable()
                            ui.label('Kéo chấm Chữ / Sóng / Lời / Logo / Khung để dời; gõ số vào các ô Cỡ để chỉnh kích thước. Chỉ áp dụng cho video này.').classes('text-[11px] text-slate-500 leading-snug')
                            def _reset_q(dd=d):
                                dd['bc_state'] = bc_mac_dinh()
                                ap_bc_vao_du_an(dd)
                                q_chu.value = float(cfg0.get('co_chu', 6.0)); q_logo.value = int(dd.get('logo_size', 12)); q_khung.value = 100; q_song.value = float(rong0)
                            ui.button('Đặt lại vị trí video này', icon='restart_alt', on_click=_reset_q).props('outline no-caps dense size="sm" color="primary"').classes('border-[#334155]')

                    def _handles_q():
                        cfg = d.get('cfg_loi') or {}
                        return tinh_handles(d['bc_state'], cfg.get('vi_tri', 'duoi'), cfg.get('co_chu', 6.0), bool(cfg),
                                            d.get('file_logo', ''), d.get('logo_pos', 'tr'), d.get('logo_size', 12), bool(d.get('file_khung') or d.get('khung_lich')), (d.get('cfg_song') or {}).get('kieu'), d.get('van_ban'), d.get('sub'))

                    async def tick_q():
                        if ps['busy']: return
                        try:
                            ui.run_javascript('window.rspSet && rspSet(' + json.dumps(_handles_q()) + ', ' + json.dumps(pid) + ')')
                            cfg = d.get('cfg_loi')
                            vids = d.get('ds_video') or []
                            vpath = vids[0] if vids else ''
                            text = inp_pv.value if cfg else ''
                            khung = {'ds': khung_trong_lich(d['khung_lich']), 'doi': d['khung_lich'].get('doi'), 'tg_doi': d['khung_lich'].get('tg_doi')} if d.get('khung_lich') else (d.get('file_khung', '') or '')
                            bc = dict(d.get('bo_cuc') or {})
                            cfg_s, hu = d.get('cfg_song'), list(d.get('hieu_ung_video') or [])
                            vb = vb_co_chu(d.get('van_ban'))
                            nhac = _nhac_xem_thu(d) if (cfg_s or hu or vb) else ''
                            sb = sub_co(d.get('sub'))
                            sig = (repr(sb), repr(vb), repr(cfg_s), repr(hu), repr(sorted(cfg.items(), key=lambda kv: str(kv[0]))) if cfg else '', text, vpath, repr(khung), d.get('file_logo', ''),
                                   d.get('logo_pos', 'tr'), d.get('logo_size', 12), repr(sorted(bc.items())))
                        except Exception:
                            return
                        if sig == ps['done']:
                            ps['pending'] = None; return
                        if sig != ps['pending']:
                            ps['pending'] = sig; return
                        ps['busy'] = True
                        lbl_q.text = 'Đang cập nhật xem trước...'
                        try:
                            ok, kq, loai = await run.io_bound(tao_preview_tong, cfg, text, vpath, khung, d.get('file_logo', ''), d.get('logo_pos', 'tr'), d.get('logo_size', 12), bc, pid, cfg_s, hu, nhac, vb, sb)
                        except Exception as e:
                            ok, kq, loai = False, str(e)[:200], ''
                        finally:
                            ps['busy'] = False
                        ps['done'] = sig
                        if not ok:
                            lbl_q.text = '❌ ' + str(kq)[:120]
                            return
                        url = f'/rsp_preview/{os.path.basename(kq)}?v={int(time.time() * 1000)}'
                        if loai == 'video':
                            q_img.set_visibility(False); q_vid.set_source(url); q_vid.set_visibility(True)
                        else:
                            q_vid.set_visibility(False); q_img._props.__setitem__('src', url) or q_img.update(); q_img.set_visibility(True)
                        lbl_q.text = 'Đã cập nhật • tự cập nhật khi bạn kéo thả'

                    timer_q = ui.timer(0.8, tick_q, active=False)
                    def _toggle_q(e):
                        timer_q.active = bool(e.value)
                        if not e.value:
                            ui.run_javascript('window.rspSet && rspSet(null, ' + json.dumps(pid) + ')')
                    exp.on_value_change(_toggle_q)

                def dung_chon_intro_hang_doi(d, sub_lbl):
                    """Chọn intro riêng cho 1 video trong hàng đợi: đổi sang intro khác trong danh sách, bỏ intro, hoặc chọn 1 file bất kỳ."""
                    def _opts():
                        o = {'__none__': 'Không dùng intro'}
                        for f_ in app_state.get('ds_intro', []): o[f_] = os.path.basename(f_)
                        cur = d.get('file_intro') or ''
                        if cur and cur not in o: o[cur] = os.path.basename(cur)
                        return o
                    with ui.row().classes('w-full items-center gap-2 flex-nowrap'):
                        sel = ui.select(_opts(), value=d.get('file_intro') or '__none__', label='Intro của video này').props('dark outlined dense').classes('grow min-w-0')
                        def _doi_intro(e):
                            d['file_intro'] = '' if e.value in (None, '__none__') else e.value
                            sub_lbl.text = _phu_de(d)
                        sel.on_value_change(_doi_intro)
                        async def _chon_file_khac():
                            res = await run.io_bound(get_file_safe_isolated, "Chọn Intro riêng cho video này", "*.mp4 *.mov", False)
                            if res:
                                d['file_intro'] = res
                                sel.set_options(_opts(), value=res)
                                sub_lbl.text = _phu_de(d)
                            elif LAST_DIALOG_ERROR:
                                ui.notify(f'Không mở được hộp thoại chọn file: {LAST_DIALOG_ERROR}', type='negative', position='top', timeout=8000)
                        ui.button(icon='folder_open', on_click=_chon_file_khac).props('outline color="primary"').classes('h-[40px] w-[40px] border-[#334155]').tooltip('Chọn file intro khác chỉ cho video này')

                def ve_lai_hang_doi():
                    queue_container.clear()
                    ui_elements.clear()
                    try: ui.run_javascript('window.rspClearQ && rspClearQ()')
                    except Exception: pass
                    if not app_state['hang_doi']:
                        with queue_container:
                            with ui.column().classes('w-full h-full items-center justify-center opacity-40 mt-12'):
                                ui.icon('inbox', size='4xl')
                                ui.label('Hàng đợi trống').classes('text-sm mt-2 font-medium')
                        return
                        
                    for i, d in enumerate(app_state['hang_doi']):
                        with queue_container:
                            card_col = ui.column().classes(f'w-full gap-2 px-4 py-3 bg-[#1e293b] border-l-4 border-{d["color"]} rounded-lg shadow-sm hover:bg-[#334155] transition-colors')
                            with card_col:
                                with ui.row().classes('w-full items-center justify-between'):
                                    with ui.row().classes('items-center gap-4 w-[65%]'):
                                        ui.label(f"{i+1:02d}").classes('font-bold text-slate-400 text-lg font-mono')
                                        with ui.column().classes('gap-0'):
                                            ui.label(d['ten_file']).classes('font-semibold text-[14px] text-slate-100 truncate')
                                            sub_lbl = ui.label(_phu_de(d)).classes('text-[11px] text-slate-400')
                                    
                                    with ui.row().classes('items-center gap-3'):
                                        lbl = ui.label(d['trang_thai']).classes(f'text-[11px] font-bold text-{d["color"]} bg-{d["color"]}/10 px-2 py-1 rounded uppercase')
                                        
                                        btn_class = 'hidden' if app_state.get('is_rendering', False) else 'hover:text-red-400 hover:bg-red-500/10'
                                        btn = ui.button(icon='delete_outline', on_click=lambda idx=i: [app_state['hang_doi'].pop(idx), ve_lai_hang_doi()]).props('flat round size="sm" color="slate-400"').classes(btn_class)

                                with ui.row().classes('w-full items-center gap-2'):
                                    prog = ui.linear_progress(value=d.get('progress', 0) / 100, show_value=False).props(f'rounded size="6px" color="{d["color"]}" track-color="#0f172a"').classes('flex-grow')
                                    pct_lbl = ui.label(f"{int(d.get('progress', 0))}%").classes('text-[10px] font-mono text-slate-400 w-10 text-right')

                                # Cho phép đổi khung riêng từng video (hoặc bỏ khung) trước khi bấm render
                                if (not app_state.get('is_rendering', False)) and d.get('trang_thai') == 'Chờ xử lý' and (app_state.get('ds_khung') or d.get('file_khung') or d.get('khung_lich')):
                                    opts_khung = {'__none__': 'Không dùng khung'}
                                    for f_ in app_state.get('ds_khung', []): opts_khung[f_] = os.path.basename(f_)
                                    cur_khung = d.get('file_khung') or '__none__'
                                    if cur_khung not in opts_khung: opts_khung[cur_khung] = os.path.basename(cur_khung)
                                    def _doi_khung(e, dd=d, sl=sub_lbl):
                                        dd['file_khung'] = '' if e.value == '__none__' else e.value
                                        sl.text = _phu_de(dd)
                                    with ui.row().classes('w-full gap-2 items-center flex-nowrap'):
                                        if d.get('khung_lich'): ui.label('Nhiều khung: ' + mo_ta_lich_khung(d['khung_lich'])).classes('grow min-w-0 truncate text-[12px] text-cyan-300')
                                        else: ui.select(opts_khung, value=cur_khung, label='Khung của video này', on_change=_doi_khung).props('dark outlined dense').classes('grow min-w-0')
                                        ui.button('Sửa thời điểm khung' if d.get('khung_lich') else 'Nhiều khung', icon='schedule', on_click=lambda dd=d: mo_lich_khung(dd)).props('outline no-caps dense size="sm" color="primary"').classes('shrink-0 border-[#334155] px-2')
                                if (not app_state.get('is_rendering', False)) and d.get('trang_thai') == 'Chờ xử lý':
                                    dung_chon_intro_hang_doi(d, sub_lbl)
                                if (not app_state.get('is_rendering', False)) and d.get('trang_thai') == 'Chờ xử lý':
                                    dung_pane_hang_doi(i, d)
                            
                            ui_elements[i] = {'row': card_col, 'lbl': lbl, 'btn': btn, 'prog': prog, 'pct_lbl': pct_lbl}
                ve_lai_hang_doi()

                def sync_ui():
                    if app_state['hang_doi']:
                        for i, d in enumerate(app_state['hang_doi']):
                            if i in ui_elements:
                                el = ui_elements[i]
                                pct = d.get('progress', 0)
                                if el['lbl'].text != d['trang_thai']:
                                    el['lbl'].text = d['trang_thai']
                                    el['lbl'].classes(replace=f'text-[11px] font-bold text-{d["color"]} bg-{d["color"]}/10 px-2 py-1 rounded uppercase')
                                    el['row'].classes(replace=f'w-full gap-2 px-4 py-3 bg-[#1e293b] border-l-4 border-{d["color"]} rounded-lg shadow-sm hover:bg-[#334155] transition-colors')
                                    el['prog'].props(f'rounded size="6px" color="{d["color"]}" track-color="#0f172a"')
                                if el['prog'].value != pct / 100:
                                    el['prog'].value = pct / 100
                                    el['pct_lbl'].text = f"{int(pct)}%"

                        tong_pct = sum(d.get('progress', 0) for d in app_state['hang_doi']) / len(app_state['hang_doi'])
                    else:
                        tong_pct = 0

                    if overall_progress.value != tong_pct / 100:
                        overall_progress.value = tong_pct / 100
                        overall_pct_lbl.text = f"{int(tong_pct)}%"

                ui.timer(0.5, sync_ui)
                ui.timer(5, lambda: kiem_tra_cap_nhat_ui(False), once=True)
                ui.timer(0.3, _drain_log_queue)

                async def xu_ly_render_batch():
                    if not app_state['hang_doi']: return
                    if app_state.get('is_rendering', False): return 
                    
                    app_state['is_rendering'] = True
                    ve_lai_hang_doi() 
                    btn_start.disable()
                    btn_start.text = 'HỆ THỐNG ĐANG XỬ LÝ...'
                    
                    try: await run.io_bound(bao_tinh_trang_card)
                    except Exception: pass
                    max_w = sel_parallel.value
                    def thread_worker():
                        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as executor:
                            futures = []
                            for i, du_an in enumerate(app_state['hang_doi']):
                                if "Hoàn thành" in du_an["trang_thai"]: continue 
                                future = executor.submit(
                                    render_du_an_cach_ly, du_an["ten_file"], du_an["ds_video"], 
                                    du_an.get("ds_nhac_hay", []), du_an.get("ds_nhac_thuong", []), du_an.get("ds_nhac_suno", []),
                                    du_an["file_intro"], du_an["file_outro"], 
                                    du_an["target_seconds"], du_an["output_dir"], du_an["hieu_ung"], du_an["tg_hieu_ung"], 
                                    du_an.get("v_speed", 1.0), du_an.get("che_do_nhac", "Lặp vô tận"), du_an.get("chat_luong", "5000k"), update_status, i,
                                    file_khung=du_an.get("file_khung", ""), che_do_video=du_an.get("che_do_video", "gop"),
                                    cfg_loi=du_an.get("cfg_loi"), ds_nhac_chuan=du_an.get("ds_nhac_chuan", []),
                                    file_logo=du_an.get("file_logo", ""), logo_pos=du_an.get("logo_pos", "tr"), logo_size=du_an.get("logo_size", 12), bo_cuc=du_an.get("bo_cuc"),
                                    cfg_song=du_an.get("cfg_song"), hieu_ung_video=du_an.get("hieu_ung_video"), van_ban=du_an.get("van_ban"), khung_lich=du_an.get("khung_lich"), cfg_sub=du_an.get("sub")
                                )
                                futures.append(future)
                            
                            for future in concurrent.futures.as_completed(futures):
                                try: future.result()
                                except Exception as exc: print(f"\n[LỖI TIẾN TRÌNH NGẦM]: {exc}\n")

                    try:
                        await run.io_bound(thread_worker)
                        ui.notify('Hoàn tất toàn bộ hàng đợi!', type='positive', position='top-right')
                    except Exception as e: print(f"LỖI PHẦN MỀM: {e}")
                    finally:
                        app_state['is_rendering'] = False
                        btn_start.enable()
                        btn_start.text = 'BẮT ĐẦU XỬ LÝ'
                        ve_lai_hang_doi()


                with ui.row().classes('w-full p-4 border-t border-[#334155] bg-[#1e293b] shrink-0'):
                    btn_start = ui.button('BẮT ĐẦU XỬ LÝ', icon='play_arrow', on_click=xu_ly_render_batch).classes('w-full h-[45px] rounded-lg btn-main')

            with ui.card().classes('w-full p-0 pro-card flex flex-col overflow-hidden rsp-log'):
                with ui.row().classes('w-full px-5 py-2 bg-[#1e293b] border-b border-[#334155] items-center justify-between'):
                    ui.label('SYSTEM LOG').classes('text-[11px] font-bold text-slate-400 tracking-wider')
                
                log_console = ui.log(max_lines=200).classes('w-full flex-grow bg-[#0f172a] text-[#f8fafc] font-mono text-[12px] p-4 leading-relaxed focus:outline-none custom-scrollbar')
                log_console.push(f"[SYSTEM] Render Studio Pro V{APP_VERSION} đã khởi động.\n[READY] Đã sẵn sàng làm việc...")

def resource_path(name):
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)

app.add_static_files('/rsp_preview', os.path.abspath(PREVIEW_DIR))
_ico = resource_path('icon.ico')
ui.run(title="Render Studio Pro", port=8080, reload=False, dark=True, native=True, window_size=(1300, 850), favicon=_ico if os.path.exists(_ico) else None)