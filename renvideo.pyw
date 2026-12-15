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
        r = subprocess.run([FFMPEG_EXE, "-nostdin", "-i", path, "-vn", "-f", "null", "-"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
        ts = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr.decode(errors='ignore'))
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
            words = _chia_thoi_gian(tokens, s, max(e - 0.05, s + 0.2))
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

def viet_srt(lines):
    """Mỗi dòng lời = 1 phụ đề SRT chuẩn (số thứ tự, mốc giờ, chữ). Mở bằng Notepad sửa chữ sai rồi lưu lại là xong."""
    out = []
    for i, words in enumerate(lines, 1):
        s0, e0 = words[0][0], max(words[-1][1], words[0][0] + 0.2)
        out.append(f"{i}\n{_tag_srt(s0)} --> {_tag_srt(e0)}\n{' '.join(w[2] for w in words)}\n")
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
    return parse_srt(text) if path.lower().endswith('.srt') else parse_lrc(text)

def luu_file_loi(song_path, lines, meta="", da_sua=False, suffix=""):
    """Lưu lời nhận diện được cạnh file nhạc (để bạn sửa chữ sai, lần sau dùng lại luôn). Không ghi được thì lưu vào Render_Workspace.
    suffix='.en' -> lưu thành bai1.en.srt (file lời DỊCH), không đè file lời gốc bai1.srt."""
    ext = ".srt"
    content = viet_srt(lines)
    if not da_sua:
        # Dòng đánh dấu ở khối đầu tiên (không có mốc giờ nên trình đọc phụ đề của app tự bỏ qua):
        # nhờ dấu này app biết file do CHÍNH APP tạo + phiên bản bộ lọc, để tự nhận diện lại khi bản cũ hay làm mất câu hát.
        content = f"Render Studio Pro - tu nhan dien [rsp-auto v3 {meta}]\n\n" + content
    p = os.path.splitext(song_path)[0] + suffix + ext
    try:
        with open(p, 'w', encoding='utf-8') as f:
            f.write(content)
        return p
    except Exception:
        p = os.path.join(LYRICS_CACHE_DIR, _khoa_cache(song_path + suffix) + ext)
        with open(p, 'w', encoding='utf-8') as f:
            f.write(content)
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
        ts = get_speech_timestamps(audio, VadOptions(threshold=0.5, min_speech_duration_ms=150,
                                                     min_silence_duration_ms=300, speech_pad_ms=60))
        sp = [(t['start'] / 16000.0, t['end'] / 16000.0) for t in ts]
    except Exception as _e:
        print(f"⚠️ [{nhan}] Không siết được mốc theo giọng hát (giữ mốc gốc của Whisper): {str(_e)[:120]}")
        return lines
    _VAD_LAST['ok'] = True
    if not sp:
        return lines
    out, da_sua = [], 0
    for words in lines:
        s0, e0 = words[0][0], words[-1][1]
        trong = [(a, b) for a, b in sp if b > s0 and a < e0]
        if not trong:
            out.append(words)
            continue
        ns, ne = max(s0, trong[0][0]), min(e0, trong[-1][1])
        if ne - ns < 0.4 or (abs(ns - s0) < 0.05 and abs(ne - e0) < 0.05):
            out.append(words)          # kết quả quá ngắn / không đổi gì -> giữ nguyên
            continue
        out.append(_chia_thoi_gian([w[2] for w in words], ns, ne))
        da_sua += 1
    print(f"🎯 [{nhan}] Đã siết mốc thời gian theo giọng hát thật cho {da_sua}/{len(lines)} câu (chữ không còn hiện sớm lúc nhạc dạo).")
    return out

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
            m_gpu = _tao_model("cuda", "float16")
            list(m_gpu.transcribe(_np.zeros(16000, dtype=_np.float32), beam_size=1)[0])
            model = m_gpu
            print(f"🚀 [{nhan}] Whisper '{model_size}' đang chạy bằng GPU (CUDA, float16)")
        except Exception as _e:
            loi_gpu = _e
            print(f"ℹ️ [{nhan}] Không dùng được GPU cho Whisper ({str(_e)[:120]})" + (" -> DỪNG vì đang bật 'Ép chạy GPU'" if ep_gpu else " -> chạy bằng CPU (large-v3 sẽ khá chậm)"))
            model = None
        if model is None and ep_gpu:
            raise RuntimeError(f"Đang bật ÉP GPU nhưng không dùng được GPU cho Whisper: {str(loi_gpu)[:160]}. "
                               "Kiểm tra: máy có card NVIDIA + driver mới, và cài bản faster-whisper/ctranslate2 hỗ trợ CUDA (pip install -U faster-whisper). "
                               "App KHÔNG tự chạy CPU ở chế độ này. Muốn chạy CPU thì tắt 'Ép chạy bằng GPU'.")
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
              vad_filter=True, vad_parameters=dict(threshold=0.3, min_silence_duration_ms=250, speech_pad_ms=500),
              no_speech_threshold=None, log_prob_threshold=-1.2, compression_ratio_threshold=2.4)
    segs, info = model.transcribe(audio, **kw)
    if tt is not None:
        tt['lang'] = getattr(info, 'language', '') or ''
    print(f"🌐 [{nhan}] Ngôn ngữ nguồn: {getattr(info, 'language', '?')} (độ tin cậy {float(getattr(info, 'language_probability', 0) or 0):.0%}, bạn chọn: {ngon_ngu})"
          + (" -> ĐÃ DỊCH sang tiếng Anh (translate)" if task == 'translate' else ""))
    total = float(getattr(info, 'duration', 0) or 0)
    # Khi dịch, lời ra là tiếng Anh nên không áp giới hạn chữ CJK theo ngôn ngữ nguồn
    lines = _segs_thanh_dong(segs, total, 'en' if task == 'translate' else ngon_ngu, 'en' if task == 'translate' else getattr(info, 'language', ''), on_pct)
    return _siet_moc_theo_giong(lines, audio, nhan)

# True = Whisper căn mốc từng chữ rồi lấy chữ đầu/chữ cuối làm đầu/cuối câu (khớp giọng hát hơn, chậm hơn một chút). False = mốc theo đoạn như cũ.
WHISPER_WORD_TS = True

def _segs_thanh_dong(segs, total, ngon_ngu, ngon_ngu_that, on_pct=None):
    """Lọc đoạn 'ảo giác' rồi gom thành các dòng lời. Dùng chung cho faster-whisper và OpenAI Whisper gốc.
    Mỗi ĐOẠN hát của Whisper = đúng 1 dòng lyric (không cắt nhỏ theo số từ, không karaoke)."""
    max_words = 100000
    lines = []
    for seg in segs:
        if on_pct and total > 0:
            on_pct(min(99.0, seg.end / total * 100.0))
        # bỏ đoạn nhạc không lời bị Whisper "ảo giác" ra chữ — ngưỡng NỚI LỎNG để không bỏ nhầm câu hát thật
        # (giọng hát nhỏ sau nhạc nền lớn, hoặc điệp khúc hát lặp, từng bị các ngưỡng cũ cắt mất)
        nsp, alp = (getattr(seg, 'no_speech_prob', 0) or 0), (getattr(seg, 'avg_logprob', 0) or 0)
        if nsp > 0.95 and alp < -1.5:
            continue
        if (getattr(seg, 'compression_ratio', 0) or 0) > 3.4:
            continue
        if _la_chu_ao_giac(seg.text or '', nsp, alp):
            continue
        words = []
        for w in (getattr(seg, 'words', None) or []):
            tx = (w.word or '').strip()
            if tx and w.start is not None and w.end is not None:
                words.append([float(w.start), float(w.end), tx])
        if words:
            # mốc từng chữ chính xác hơn mốc cả đoạn: lấy chữ đầu/chữ cuối làm đầu/cuối câu, vẫn giữ 1 đoạn = 1 dòng (để dịch nguyên câu)
            words = _chia_thoi_gian([x[2] for x in words], words[0][0], words[-1][1])
        else:
            words = _chia_thoi_gian((seg.text or '').split(), float(seg.start), float(seg.end))
        if words:
            lines.extend(_chia_dong_hat(_lam_muot_thoi_gian(words), max_words=max_words))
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
        words = [NS(word=w.get('word', ''), start=w.get('start'), end=w.get('end')) for w in (sg.get('words') or [])]
        segs.append(NS(text=sg.get('text', ''), start=sg.get('start', 0.0), end=sg.get('end', 0.0), words=words,
                       no_speech_prob=sg.get('no_speech_prob', 0), avg_logprob=sg.get('avg_logprob', 0),
                       compression_ratio=sg.get('compression_ratio', 0)))
    out = _segs_thanh_dong(segs, 0, 'en' if task == 'translate' else ngon_ngu, 'en' if task == 'translate' else lang, None)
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
                if 'Render Studio Pro - tu nhan dien' not in _doc_text_file(f)[:600]:
                    continue      # file do bạn tự đặt/sửa -> giữ nguyên
                os.remove(f)
                print(f"♻️ [{nhan}] Đã xoá file lời cũ '{os.path.basename(f)}' -> nhận diện lại, chỉ giữ bản mới.")
            except Exception as e:
                print(f"⚠️ [{nhan}] Không xoá được file lời cũ '{os.path.basename(f)}': {str(e)[:100]}")

def _goi_whisper(song_path, cfg, ngon_ngu, nhan, on_pct, task, tt=None):
    if cfg.get('engine') == 'openai':
        return _nhan_dien_openai_whisper(song_path, ngon_ngu, cfg.get('model', 'large-v3'), nhan, on_pct, task=task, ep_gpu=bool(cfg.get('ep_gpu')), tt=tt)
    return _nhan_dien_whisper(song_path, ngon_ngu, cfg.get('model', 'large-v3'), nhan, on_pct, task=task, ep_gpu=bool(cfg.get('ep_gpu')), tt=tt)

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
        saved = luu_file_loi(song_path, lines or [], f"lang={ngon_ngu} model={cfg.get('model', 'large-v3')} task={task}", suffix=suffix)
        print(f"💾 [{nhan}] Đã lưu lời{' DỊCH' if suffix else ''} -> {saved} (file .srt: mở sửa chữ sai rồi lưu, lần sau app dùng luôn bản đã sửa)")
        return lines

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

def _p(vao, vien, mau, mv='#000000', mb='#000000', font='Arial', co=6.0, dam=True, hoa=False, ng=False, vt='duoi', het='khong'):
    return dict(vao=vao, kieu_vien=vien, mau=mau, mau_vien=mv, mau_bong=mb,
                font=font, co_chu=co, dam=dam, in_hoa=hoa, nghieng=ng, vi_tri=vt, het=het)

# Thư viện kiểu chữ: mỗi kiểu = 1 hiệu ứng chữ + viền + màu + font (cỡ chữ chỉ dùng 4.5 / 6 / 7 / 8)
MAU_CO_SAN = {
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
        os.makedirs(FONTS_DIR, exist_ok=True)
        for n in sorted(os.listdir(FONTS_DIR)):
            if n.lower().endswith(('.ttf', '.otf', '.ttc')):
                ten = _ten_font_file(os.path.join(FONTS_DIR, n))
                if ten:
                    custom[ten] = os.path.join(FONTS_DIR, n)
    except Exception:
        pass
    _FONT_CUSTOM.clear()
    _FONT_CUSTOM.update(custom.keys())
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
    elif vien == 'khong':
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
    TAIL, NOI_LIEN = 0.35, 1.0
    # --- câu quá dài: chia dòng / thu nhỏ / tách thành nhiều lần hiện, để không tràn khỏi khung hay đè lên logo, khung ---
    mode_cd = cfg.get('cau_dai', 'thunho')
    if mode_cd not in CAU_DAI:
        mode_cd = 'chia'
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
    for L in sorted(all_lines, key=lambda L: L[0][0]):
        items.extend(_xep_cau(L, mode_cd, avail, size, font, bool(bold), hoa, max_chu))
    lines = [it['words'] for it in items]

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
            hd += '\\fad(250,250)'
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
        t0s, t1s = _ass_time(start), _ass_time(end)
        if hu == 'phanchieu' and align != 8:
            ry = int(min(h - 8, cy + cao_dong + 4))
            fsr = f"\\fs{max(8, int(size * it['scale']))}" if it['scale'] < 0.999 else ''
            out.append(f"Dialogue: 0,{t0s},{t1s},Lyric,,0,0,0,,{{\\an5\\pos({cx},{ry})\\frx180\\blur3\\fad(200,250)\\alpha&H8C&{fsr}}}{plain}")
        out.append(f"Dialogue: 0,{t0s},{t1s},Lyric,,0,0,0,," + ('{' + hd + '}' if hd else '') + noi_dung)
    with open(ass_path, 'w', encoding='utf-8-sig') as f:
        f.write(head + "\n".join(out) + "\n")
    return len(out)

def tao_loi_cho_du_an(ds_bai, cfg, w, h, ass_path, nhan, on_status=None):
    """Gom lời từng bài, dời đúng vị trí bài đó trong track nhạc đã ghép, rồi ghi ASS. Trả về số dòng lời."""
    all_lines, offset, cache_loi, tong = [], 0.0, {}, max(1, len(ds_bai))
    so_bai_co_loi = 0
    for i, song in enumerate(ds_bai):
        dur = do_dai_chinh_xac(song)
        _LOI_TIEN_DO['mo_ta'] = f"[{nhan}] đang tạo lời: bài {i + 1}/{tong} — {os.path.basename(song)}"
        if song not in cache_loi:
            def _pct(p, i=i):
                if on_status: on_status((i + p / 100.0) / tong * 100.0)
            try:
                cache_loi[song] = lay_loi_cho_bai(song, cfg, nhan, _pct)
            except Exception as e:
                print(f"⚠️ [{nhan}] Không lấy được lời bài '{os.path.basename(song)}': {str(e)[:200]}")
                _LOI_LY_DO['v'] = str(e)[:80]
                cache_loi[song] = None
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

def ghep_loi_vao_video(f_loop, f_nhac, f_ass, thu_muc_tam, output_path, chat_luong, flags, tong_dur, on_pct, nhan, font='', song=None, nhip=None, so_khung=0, kich_thuoc=(0, 0), fps_song=30, van_ban=None, khung=None, chan_loi=None):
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
        dong.append(song.bo_loc(idx, lb, "sng")); lb = "sng"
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
    viec = " + ".join([t for t, c in (("khung", khung), ("hiệu ứng nhịp", nhip), ("sóng nhạc", song), ("văn bản", van_ban), ("lời", f_ass)) if c])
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
    if lich.get('kieu') == 'deu': return f"{len(lich.get('ds') or [])} khung, " + (f"đổi sau mỗi {chu_tu_giay(lich['giay'])}" if lich.get('giay') else 'chia đều cả video')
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
            n = float(lich.get('giay') or 0) or (t1 - t0) / len(ds)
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
        if loai.startswith('vb_'):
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


def tao_preview_tong(cfg, text, video_path='', khung='', logo='', logo_pos='tr', logo_size=12, bo_cuc=None, tag='pv', cfg_song=None, hieu_ung_video=None, nhac='', van_ban=None):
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
    dong_video = co_loi or co_song or bool(ds_hu) or bool(ds_vb) or bool(ds_khung_xem)      # có thứ chuyển động -> dựng clip ngắn thay vì ảnh tĩnh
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

    tong = max(6.0, 2.2 * len(ds_khung_xem))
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
        tong = min(14.0, max(4.0, t + 0.9))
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
    cfg.update(co_chu=18.0, vi_tri='giua', lech=0, _v=3)
    key = _h.md5(_j.dumps(cfg, sort_keys=True).encode()).hexdigest()[:16]
    tdir = os.path.abspath(os.path.join(PREVIEW_DIR, 'thumbs'))
    os.makedirs(tdir, exist_ok=True)
    png, ass = f"th_{key}.png", f"th_{key}.ass"
    url = '/rsp_preview/thumbs/' + png
    if os.path.exists(os.path.join(tdir, png)):
        return ten, url
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    tss = 0.62
    mau = [[[0.2, 1.0, 'Hôm'], [1.0, 2.2, 'nay']]]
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

def render_du_an_cach_ly(ten_file_xuat, ds_video, ds_nhac_hay, ds_nhac_thuong, ds_nhac_suno, file_intro, file_outro, target_seconds, output_dir, hieu_ung, tg_hieu_ung, v_speed, che_do_nhac, chat_luong, update_status_func=None, index=0, file_khung="", che_do_video="gop", cfg_loi=None, ds_nhac_chuan=None, file_logo="", logo_pos="tr", logo_size=12, bo_cuc=None, cfg_song=None, hieu_ung_video=None, van_ban=None, khung_lich=None):
    project_temp = None
    try:
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        safe_name = "".join([c for c in ten_file_xuat if c.isalpha() or c.isdigit() or c==' ' or c=='_']).rstrip()
        if not safe_name: safe_name = f"Video_Render_{index}"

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
        co_lop_nhac = co_song or bool(ds_nhip) or bool(ds_vb) or bool(khung_trong_lich(khung_lich))      # sóng nhạc / hiệu ứng theo nhịp: phải dựng lại toàn bộ video ở bước cuối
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

        print(f"📦 [DỰ ÁN {safe_name}] Đang đóng gói file cuối cùng...")
        du_kien_tong_dur = max(tong_thoi_gian_nhac, phoi_dur)
        stage_final = _stage_status(update_status_func, _map(92), 99)
        def _on_pct_final(pct):
            stage_final(index, "Đóng gói Final", "orange-400", pct)

        if loi_future is not None:
            # Chờ lời theo kiểu "gõ cửa" mỗi 5 giây: thanh trạng thái luôn cập nhật (đang tạo lời bài nào, %,
            # đã chờ bao lâu) thay vì đứng yên ở "Chờ tạo lời bài hát". Quá 60 phút mà lời chưa xong thì
            # BỎ LỜI và xuất video không lời, để dự án không bao giờ treo mãi không ra video.
            cho_giay = 0
            while True:
                try:
                    loi_ok, _ly = loi_future.result(timeout=5)
                    break
                except concurrent.futures.TimeoutError:
                    cho_giay += 5
                    _td_mota = _LOI_TIEN_DO.get('mo_ta') or 'đang nạp model / chờ lượt nhận diện'
                    _td_pct = float(_LOI_TIEN_DO.get('pct', 0.0) or 0.0)
                    stage_final(index, f"Chờ tạo lời ({cho_giay // 60}p{cho_giay % 60:02d}s) — {_td_mota}", "pink-400", _td_pct)
                    if cho_giay == 5 or cho_giay % 60 == 0:
                        print(f"🎤 [DỰ ÁN {safe_name}] Đang chờ tạo lời: {_td_mota} — {_td_pct:.0f}% (đã chờ {cho_giay // 60} phút)")
                    if cho_giay >= 3600:
                        loi_ok, _ly = False, "tạo lời quá 60 phút -> xuất video KHÔNG lời"
                        print(f"⏰ [DỰ ÁN {safe_name}] Tạo lời quá 60 phút -> BỎ LỜI, xuất video không lời để khỏi treo mãi. "
                              "Lời bài nào đã nhận diện xong vẫn nằm trong file .srt cạnh bài nhạc, lần render sau app dùng lại ngay.")
                        break
            if _ly: ly_do_khong_loi = _ly
            try: loi_executor.shutdown(wait=False)
            except Exception: pass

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
        if ds_vb and not vb_lop:      # phân tích nhạc lỗi: vẫn giữ chữ, chỉ bỏ phần đập theo nhịp thật
            try: vb_lop = tao_van_ban(ds_vb, w, h, tong_thoi_gian_nhac, project_temp, khoang=khoang_vb)
            except Exception: print(f"⚠️ [DỰ ÁN {safe_name}] Không dựng được văn bản:\n{traceback.format_exc()[-400:]}")
        lop_nhac = bool(song_nguon or nhip_lop or vb_lop or khung_lop)

        def _dung_cuoi(dich, ass):
            """Dựng lại video cuối với sóng nhạc / hiệu ứng nhịp / lời. Sóng lỗi thì thử lại chỉ với lời. Trả về True nếu ra file."""
            nonlocal ly_do_khong_song
            nhan_buoc = " + ".join([t for t, c in (("khung", khung_lop), ("sóng nhạc", song_nguon or nhip_lop), ("văn bản", vb_lop), ("lời", ass)) if c])
            def _on(ten, pct): stage_final(index, f"Ghép {nhan_buoc} - {ten}", "pink-400", pct)
            font_loi = (cfg_loi or {}).get('font') if ass else ''
            if lop_nhac:
                if ghep_loi_vao_video(F_LOOP, F_NHAC_TAM, ass, project_temp, dich, chat_luong, flags, du_kien_tong_dur, _on, safe_name, font_loi,
                                      song=song_nguon, nhip=nhip_lop, so_khung=so_khung, kich_thuoc=(w, h), fps_song=fps_song, van_ban=vb_lop, khung=khung_lop, chan_loi=chan_loi):
                    if song_nguon and song_nguon.loi: ly_do_khong_song = song_nguon.loi
                    return True
                ly_do_khong_song = "ghép lỗi, xem log.txt"
                if vb_lop and (song_nguon or nhip_lop):      # thử lại không có sóng, vẫn giữ chữ
                    if ghep_loi_vao_video(F_LOOP, F_NHAC_TAM, ass, project_temp, dich, chat_luong, flags, du_kien_tong_dur, _on, safe_name, font_loi, van_ban=vb_lop, khung=khung_lop, kich_thuoc=(w, h), chan_loi=chan_loi): return True
            return bool(ass or khung_lop) and ghep_loi_vao_video(F_LOOP, F_NHAC_TAM, ass, project_temp, dich, chat_luong, flags, du_kien_tong_dur, _on, safe_name, font_loi, khung=khung_lop, kich_thuoc=(w, h), chan_loi=chan_loi)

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

# ===== BẮT ĐẦU: HỆ THỐNG CẬP NHẬT =====
import time, json, hashlib, asyncio, webbrowser, copy
import urllib.request
from urllib.parse import urljoin

APP_VERSION = "9.2.1"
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

def tinh_handles(bc, vi_tri_loi, co_chu, show_loi, logo_file, logo_pos, logo_size, co_khung, kieu_song=None, van_ban=None):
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
          var COL = {vb0:['Chữ 1','#c084fc'], vb1:['Chữ 2','#e879f9'], vb2:['Chữ 3','#a3e635'], vb3:['Chữ 4','#fb923c'], song:['Sóng','#34d399'], loi:['Lời','#f472b6'], logo:['Logo','#22d3ee'], khung:['Khung','#fbbf24']};
          var LIM = {vb0:[2,40,1], vb1:[2,40,1], vb2:[2,40,1], vb3:[2,40,1], song:[5,100,1], loi:[2,16,0.5], logo:[3,50,1], khung:[30,200,5]};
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
                                    'deu': 'Mỗi khung hiện 1 lần, không lặp lại. Để trống ô giây thì các khung chia đều cả video; có gõ giây thì khung cuối giữ tới hết video.',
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
                    tieu_de_buoc(2, 'Lời chạy theo nhạc', 'Hiện lyric từng câu theo bài hát (không karaoke tô chữ)')

                    sw_loi = ui.switch('Hiện lời bài hát chạy theo nhạc', value=False).props('color="primary"').classes('text-[13px] font-semibold text-slate-100')
                    panel_loi = ui.column().classes('w-full gap-2 mt-2')
                    panel_loi.bind_visibility_from(sw_loi, 'value')
                    with panel_loi:
                        sw_hai_ban = ui.switch('Xuất cả 2 bản: KHÔNG lời + CÓ lời (file có lời thêm đuôi _co_loi)', value=False).props('color="primary"').classes('text-[13px] text-slate-100')
                        ui.label('Bản không lời xuất rất nhanh (chỉ ghép nhạc + video). Bản có lời phải dựng lại video nên lâu hơn.').classes('text-[11px] text-slate-500 leading-snug -mt-2')
                        sel_nguon_loi = ui.select({'auto': 'Tự nhận diện lời bằng AI (Whisper)', 'file': 'Chỉ dùng file lời có sẵn (.srt)'},
                                                  value='auto', label='Nguồn lời').classes('w-full').props('dark outlined dense')
                        ui.label('Có file lời cùng tên cạnh bài nhạc (vd: bai1.mp3 + bai1.srt) thì LUÔN dùng file đó trước. Lyric hiện từng câu cho khán giả đọc (app chỉ còn chế độ này, không còn karaoke).').classes('text-[11px] text-slate-500 leading-snug -mt-1')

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
                                        '#9D174D': 'Hồng đậm', '#0E7490': 'Xanh biển đậm', '#FF2D95': 'Hồng sốc', '#00E5FF': 'Xanh điện', '#C2410C': 'Cam cháy'})
                        font_opts = lay_ds_font()
                        font_state = {'ds': font_opts}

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
                                lbl_lech = ui.label('+0.25 giây').classes('text-[12px] font-mono text-blue-300')
                            sl_lech = ui.slider(min=-2.0, max=2.0, step=0.05, value=0.25).props('label color="primary"')
                            sl_lech.on_value_change(lambda e: setattr(lbl_lech, 'text', f'{e.value:+.2f} giây'))
                            ui.label('Thấy chữ chạy NHANH hơn giọng hát: kéo sang phải (+). Thấy chữ chạy CHẬM hơn: kéo sang trái (−). '
                                     'Nên thử với 1 video ngắn vài phút rồi mới render hàng loạt.').classes('text-[11px] text-slate-500 leading-snug')

                        def lay_cfg_loi():
                            _eng, _mdl = (sel_ai_loi.value or 'faster|large-v3').split('|', 1)
                            return {'bat': True, 'nguon': sel_nguon_loi.value, 'ngon_ngu': sel_ngon_ngu_loi.value, 'model': _mdl, 'engine': _eng, 'xuat_ca_hai': bool(sw_hai_ban.value),
                                    'dich_sang': '', 'task': 'transcribe', 'ep_gpu': bool(sw_ep_gpu_loi.value),
                                    'vao': sel_vao_loi.value, 'vi_tri': sel_vi_tri_loi.value,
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
                                           (sel_mau_vien_loi, 'mau_vien'), (sel_mau_bong_loi, 'mau_bong')):
                                try: sel.value = p[k]
                                except Exception: pass
                            sw_dam.value, sw_hoa.value, sw_nghieng.value = p['dam'], p['in_hoa'], p['nghieng']
                            sel_het_loi.value = p.get('het', 'khong')
                            sel_font_loi.value = p['font'] if p['font'] in font_state['ds'] else 'Arial'
                            lbl_chon_mau.text = f'Đang dùng kiểu: {ten}. Xem ngay ở khung XEM TRƯỚC TRỰC TIẾP (tự cập nhật).'
                            ve_luoi()

                        ve_luoi()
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
                    fx = {'tab': 'song', 'loai': 'Tất cả', 'song': None, 'hu': [], 'url': {}, 'img': {}, 'dang_nap': set(), 'vb': [vb_mac_dinh(0)], 'vb_i': 0, 'vb_loai': 'Tất cả mẫu', 'vb_khoa': False}
                    VB_MUC = {'Hiệu ứng vào': 'vb_vao', 'Hiệu ứng lặp': 'vb_lap', 'Hiệu ứng ra': 'vb_ra'}
                    VB_KHOA = {'vb_mau': 'mau_chu', 'vb_vao': 'vao', 'vb_lap': 'lap', 'vb_ra': 'ra'}
                    TAB_FX = {'van_ban': ('Văn bản', 'title'), 'song': ('Nhãn dán', 'graphic_eq'), 'hieu_ung': ('Hiệu ứng', 'auto_awesome'), 'chuyen': ('Chuyển tiếp', 'compare_arrows')}
                    tab_fx_el = {}

                    def _kho(tab):
                        """Mục Văn bản gồm 4 kho ô chọn: mẫu chữ, hiệu ứng vào / lặp / ra."""
                        return VB_MUC.get(fx['vb_loai'], 'vb_mau') if tab == 'van_ban' else tab

                    def _lop_vb(): return fx['vb'][fx['vb_i']]

                    def _ds_fx(tab):
                        """[(mã, tên hiển thị, từ khoá để tìm)]"""
                        if tab == 'vb_mau': return [(k, v['ten'], v['ten'] + ' ' + v['nhom']) for k, v in MAU_VAN_BAN.items()]
                        if tab in VB_KHOA: return [(k, v, v) for k, v in {'vb_vao': VB_VAO, 'vb_lap': VB_LAP, 'vb_ra': VB_RA}[tab].items()]
                        if tab == 'song': return [(k, v['ten'], v['ten'] + ' sóng nhạc nhãn dán') for k, v in KIEU_SONG.items()]
                        if tab == 'hieu_ung': return [(k, v[0], v[0] + ' hiệu ứng ' + NHOM_HIEU_UNG[v[1]] + ' ' + ' '.join(t for t, m in PHAN_LOAI_HIEU_UNG.items() if k in m)) for k, v in HIEU_UNG_VIDEO.items()]
                        return [(k, k, k + ' chuyển tiếp') for k in CHUYEN_TIEP]

                    def _dang_chon(tab, ma):
                        if tab in VB_KHOA: return _lop_vb()[VB_KHOA[tab]] == ma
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
                        grid_fx = ui.element('div')
                    lbl_fx = ui.label('').classes('text-[12px] font-semibold text-blue-300 mt-2 leading-snug')
                    row_fx_song = ui.row().classes('w-full gap-3 mt-1')
                    with row_fx_song:
                        sel_song_mau = ui.select({k: v[0] for k, v in MAU_SONG.items()}, value='goc', label='Màu sóng nhạc').classes('grow basis-[130px] min-w-0').props('dark outlined dense')
                        sel_song_nhay = ui.select(DO_NHAY_SONG, value=1.0, label='Độ nhảy theo nhạc').classes('grow basis-[130px] min-w-0').props('dark outlined dense')
                    lbl_fx_ghi_chu = ui.label('').classes('text-[11px] text-slate-500 leading-snug')

                    def _cap_nhat_nhan_fx():
                        tab = fx['tab']
                        row_fx_song.set_visibility(tab == 'song')
                        if tab == 'van_ban':
                            v = _lop_vb()
                            lbl_fx.text = (f"Chữ {fx['vb_i'] + 1}: {MAU_VAN_BAN[v['mau_chu']]['ten']} • Vào: {VB_VAO[v['vao']]} • Lặp: {VB_LAP[v['lap']]} • Ra: {VB_RA[v['ra']]}" if v['chu'].strip() else 'Lớp này chưa có chữ nên sẽ không hiện')
                            lbl_fx_ghi_chu.text = 'Thêm được tối đa 4 lớp chữ, mỗi lớp có mẫu, hiệu ứng và vị trí riêng. Kéo chấm "Chữ 1", "Chữ 2"... trên khung xem trước để dời chỗ. Có Intro/Outro thì chữ chỉ hiện sau khi hết Intro và ẩn trước Outro. Khi có chữ, bước cuối phải dựng lại cả video nên lâu hơn.'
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
                        co_cot = (tab in ('hieu_ung', 'van_ban'))          # cột phân loại kiểu CapCut
                        cot_loai.set_visibility(tab == 'hieu_ung'); cot_vb.set_visibility(tab == 'van_ban'); pan_vb.set_visibility(tab == 'van_ban')
                        for l, el in vb_el.items():
                            el.classes(replace='w-full px-2 py-[7px] rounded-md cursor-pointer text-[12px] leading-tight ' + ('font-bold text-cyan-300 bg-cyan-500/10' if l == fx['vb_loai'] else ('font-bold text-amber-300 hover:bg-[#1e293b]' if l in VB_MUC else 'font-medium text-slate-300 hover:bg-[#1e293b]')))
                        grid_fx.classes(replace='grow min-w-0 grid gap-2 overflow-y-auto pr-1 custom-scrollbar ' + ('grid-cols-2 sm:grid-cols-3 max-h-[420px]' if co_cot else 'grid-cols-3 sm:grid-cols-4 max-h-[380px]'))
                        for l, el in loai_el.items():
                            so = sum(1 for m in fx['hu'] if m in PHAN_LOAI_HIEU_UNG.get(l, ()))
                            el.text = f'{l} ({so})' if so else l
                            el.classes(replace='w-full px-2 py-[7px] rounded-md cursor-pointer text-[12px] leading-tight ' +
                                       ('font-bold text-cyan-300 bg-cyan-500/10' if (l == fx['loai'] and not tim) else 'font-medium text-slate-300 hover:bg-[#1e293b]'))
                        ds = [(ma, ten) for ma, ten, khoa in _ds_fx(kho) if tim in _khong_dau(khoa)]
                        if kho == 'vb_mau' and not tim and fx['vb_loai'] != 'Tất cả mẫu': ds = [(m, t_) for m, t_ in ds if MAU_VAN_BAN[m]['nhom'] == fx['vb_loai']]
                        if tab == 'hieu_ung' and not tim and fx['loai'] != 'Tất cả':      # đang gõ tìm kiếm thì tìm trong mọi nhóm
                            ten_hu = dict(ds); ds = [(m, ten_hu[m]) for m in PHAN_LOAI_HIEU_UNG[fx['loai']]]
                        if tab in ('song', 'hieu_ung') and not tim: ds.insert(0, (None, 'Không dùng'))
                        grid_fx.clear(); fx['img'] = {}
                        with grid_fx:
                            if not ds: ui.label('Không tìm thấy mục nào.').classes('text-[12px] text-slate-400')
                            for ma, ten in ds:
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
                        elif tab == 'song':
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
                            dot, cho = cho[:6], cho[6:]
                            try: kq = await run.io_bound(_dot, dot)
                            except Exception as e:
                                print(f"⚠️ Không dựng được ảnh minh hoạ: {str(e)[:120]}"); break
                            for ma, url in kq or []:
                                if not url: continue
                                fx['url'][(tab, ma)] = url
                                im = fx['img'].get((tab, ma))
                                if im is not None: _gan_anh(im, url)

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
                                "cfg_song": lay_cfg_song(), "hieu_ung_video": chot_hieu_ung(fx['hu']), "van_ban": vb_co_chu(fx['vb']),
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
                    ui.label('KÉO THẢ chấm "Chữ", "Sóng", "Lời", "Logo", "Khung" trên video xem trước để đổi vị trí; gõ số vào các ô Cỡ để chỉnh kích thước chính xác. Intro/Outro không bị đè khung và logo.').classes('text-[11px] text-slate-500 leading-snug')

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
                        for i_, v_ in enumerate(fx['vb']): v_['x'], v_['y'] = vb_mac_dinh(i_)['x'], vb_mac_dinh(i_)['y']
                        ui.notify('Đã đặt lại vị trí lời / logo / khung về mặc định.', type='info', position='top')
                    btn_pv_reset.on_click(dat_lai_bo_cuc)

                    def _pv_handles():
                        return tinh_handles(bc_state, sel_vi_tri_loi.value, float(sel_co_chu_loi.value), bool(sw_loi.value),
                                            app_state.get('file_logo', ''), app_state.get('logo_pos', 'tr'), app_state.get('logo_size', 12),
                                            sel_pv_khung.value not in (None, '__none__'), fx['song'], fx['vb'])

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
                        sig = (repr(vb), repr(cfg_s), repr(hu), nhac, repr(sorted(cfg.items(), key=lambda kv: str(kv[0]))) if cfg else '', text, vpath, repr(khung),
                               app_state.get('file_logo', ''), app_state.get('logo_pos', 'tr'), app_state.get('logo_size', 12), repr(sorted(bc.items())))
                        return sig, (cfg, text, vpath, khung, app_state.get('file_logo', ''), app_state.get('logo_pos', 'tr'), app_state.get('logo_size', 12), bc, 'pv', cfg_s, hu, nhac, vb)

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
                    return (f"Thời lượng: {d['target_seconds']//60} phút {d['target_seconds']%60:02d}s • Cân bằng phần cứng{' • Có lyric' if d.get('cfg_loi') else ''}{(' • Khung: ' + (mo_ta_lich_khung(d['khung_lich']) if d.get('khung_lich') else os.path.basename(d['file_khung']))) if (d.get('khung_lich') or d.get('file_khung')) else ''}{' • Có logo' if d.get('file_logo') else ''}{(' • Chữ: ' + vb_ten_ngan(d['van_ban'])) if d.get('van_ban') else ''}{(' • Sóng: ' + KIEU_SONG[d['cfg_song']['kieu']]['ten']) if d.get('cfg_song') else ''}{(' • Hiệu ứng: ' + ', '.join(HIEU_UNG_VIDEO[m][0] for m in d['hieu_ung_video'])) if d.get('hieu_ung_video') else ''}{(' • Intro: ' + os.path.basename(d['file_intro'])) if d.get('file_intro') else ''}")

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
                                            d.get('file_logo', ''), d.get('logo_pos', 'tr'), d.get('logo_size', 12), bool(d.get('file_khung') or d.get('khung_lich')), (d.get('cfg_song') or {}).get('kieu'), d.get('van_ban'))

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
                            sig = (repr(vb), repr(cfg_s), repr(hu), repr(sorted(cfg.items(), key=lambda kv: str(kv[0]))) if cfg else '', text, vpath, repr(khung), d.get('file_logo', ''),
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
                            ok, kq, loai = await run.io_bound(tao_preview_tong, cfg, text, vpath, khung, d.get('file_logo', ''), d.get('logo_pos', 'tr'), d.get('logo_size', 12), bc, pid, cfg_s, hu, nhac, vb)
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
                                    cfg_song=du_an.get("cfg_song"), hieu_ung_video=du_an.get("hieu_ung_video"), van_ban=du_an.get("van_ban"), khung_lich=du_an.get("khung_lich")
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