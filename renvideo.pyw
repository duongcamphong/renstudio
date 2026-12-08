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

def _run_ffmpeg_with_progress(cmd, flags, total_duration=0, on_percent=None, cwd=None):
    """Chạy ffmpeg với '-progress pipe:1' để đọc tiến độ % theo thời gian thực.
    Trả về (returncode, stderr_bytes) tương thích với _run_ffmpeg."""
    full_cmd = cmd + ["-progress", "pipe:1", "-nostats"]
    try:
        proc = subprocess.Popen(full_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 creationflags=flags, universal_newlines=True, bufsize=1,
                                 encoding='utf-8', errors='ignore', cwd=cwd)
    except Exception:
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
    if hieu_ung == 'Mờ êm ái':
        offset = max(0.0, da - T)
        fc = (f"[0:v]{pre_a}[a];[1:v]{pre_a}[b];"
              f"[a][b]xfade=transition=fade:duration={T:.3f}:offset={offset:.3f}[outv]")
        total = da + db - T
    else:
        color = "black" if hieu_ung == 'Tối thui' else "white"
        fc = (f"[0:v]{pre_a},fade=t=out:st={max(0.0, da - T):.3f}:d={T:.3f}:color={color}[a];"
              f"[1:v]{pre_a},fade=t=in:st=0:d={T:.3f}:color={color}[b];"
              f"[a][b]concat=n=2:v=1:a=0[outv]")
        total = da + db
    run_ffmpeg_gpu_first([path_a, path_b], fc, "[outv]", output_path, fps, chat_luong, update_status_func, index, total, ten_hien_thi)
    return get_video_duration(output_path)

def build_phoi_video(segments, target_size, fps, v_speed, hieu_ung, T, output_path, chat_luong, update_status_func=None, index=0, ten_hien_thi="", file_khung="", loop_mode=False, file_logo="", logo_pos="tr", logo_size=12, bo_cuc=None):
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

    if loop_mode and n == 1 and hieu_ung == 'Mờ êm ái' and durations[0] - 2 * T > 0.1:
        # Clip lặp liền mạch: đoạn cuối hoà vào đoạn đầu -> điểm lặp có chuyển cảnh mượt, không giật
        D = durations[0]
        filter_lines.append("[v0]split=3[s1][s2][s3]")
        filter_lines.append(f"[s1]trim=start={T:.3f}:end={D - T:.3f},setpts=PTS-STARTPTS,fps={fps}[mid]")
        filter_lines.append(f"[s2]trim=start={D - T:.3f}:end={D:.3f},setpts=PTS-STARTPTS,fps={fps}[tl]")
        filter_lines.append(f"[s3]trim=start=0:end={T:.3f},setpts=PTS-STARTPTS,fps={fps}[hd]")
        filter_lines.append(f"[tl][hd]xfade=transition=fade:duration={T:.3f}:offset=0[bl]")
        filter_lines.append("[mid][bl]concat=n=2:v=1:a=0[outv]")
        final_label = "outv"
        total_dur_est = D - T

    elif hieu_ung == 'Mờ êm ái' and not (loop_mode and n == 1):
        cur_label, cur_dur = "v0", durations[0]
        for i in range(1, n):
            out_label = f"x{i}"
            offset = max(0.0, cur_dur - T)
            filter_lines.append(f"[{cur_label}][v{i}]xfade=transition=fade:duration={T:.3f}:offset={offset:.3f}[{out_label}]")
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

    # Đè khung PNG ngay trong cùng 1 lượt ffmpeg (sau chuyển cảnh nên khung đứng yên xuyên suốt)
    if file_khung:
        filter_lines.append(_frame_filter(n, w, h, final_label, "outk", bo_cuc))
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
              word_timestamps=False, condition_on_previous_text=False, beam_size=5,
              vad_filter=True, vad_parameters=dict(threshold=0.3, min_silence_duration_ms=250, speech_pad_ms=500),
              no_speech_threshold=0.9, log_prob_threshold=-1.2, compression_ratio_threshold=2.4)
    segs, info = model.transcribe(audio, **kw)
    if tt is not None:
        tt['lang'] = getattr(info, 'language', '') or ''
    print(f"🌐 [{nhan}] Ngôn ngữ nguồn: {getattr(info, 'language', '?')} (độ tin cậy {float(getattr(info, 'language_probability', 0) or 0):.0%}, bạn chọn: {ngon_ngu})"
          + (" -> ĐÃ DỊCH sang tiếng Anh (translate)" if task == 'translate' else ""))
    total = float(getattr(info, 'duration', 0) or 0)
    # Khi dịch, lời ra là tiếng Anh nên không áp giới hạn chữ CJK theo ngôn ngữ nguồn
    lines = _segs_thanh_dong(segs, total, 'en' if task == 'translate' else ngon_ngu, 'en' if task == 'translate' else getattr(info, 'language', ''), on_pct)
    return _siet_moc_theo_giong(lines, audio, nhan)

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
        if not words:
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
    kw = dict(language=None if ngon_ngu == 'auto' else ngon_ngu, task=task, word_timestamps=False, condition_on_previous_text=False,
              beam_size=5, fp16=use_fp16, verbose=None,
              no_speech_threshold=0.9, logprob_threshold=-1.2, compression_ratio_threshold=2.4)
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
            continue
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

def ghep_loi_vao_video(f_loop, f_nhac, f_ass, thu_muc_tam, output_path, chat_luong, flags, tong_dur, on_pct, nhan, font=''):
    # Dựng lại video cuối + đốt lời (ưu tiên GPU NVENC, lỗi thì CPU). on_pct(nhãn, %). Trả về True nếu xong.
    cwd = os.path.abspath(thu_muc_tam)
    ass_name = os.path.basename(f_ass)      # ffmpeg chạy trong thư mục tạm -> tên file tương đối, không dính dấu ':' của ổ đĩa
    fd = chon_fontsdir(font)
    vf_font, vf_plain = _vf_ass(ass_name, fd), _vf_ass(ass_name, '')
    out_abs = os.path.abspath(output_path)
    base = [FFMPEG_EXE, "-y", "-nostdin", "-f", "concat", "-safe", "0", "-i", os.path.abspath(f_loop), "-i", os.path.abspath(f_nhac)]
    tail = ["-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-shortest", out_abs]
    x264 = ["-c:v", "libx264", "-preset", "superfast", "-b:v", chat_luong]
    thu = [("GPU (NVENC)", vf_font, ["-c:v", "h264_nvenc", "-preset", "p4", "-rc:v", "vbr", "-b:v", chat_luong]),
           ("CPU (libx264)", vf_font, x264)]
    if fd:
        thu.append(("CPU (không chỉ định thư mục font)", vf_plain, x264))
    for ten, vf, venc in thu:
        try:
            if os.path.exists(out_abs): os.remove(out_abs)
        except Exception:
            pass
        rc, err = _run_ffmpeg_with_progress(base + ["-vf", vf] + venc + tail, flags, tong_dur, lambda p, t=ten: on_pct(t, p), cwd=cwd)
        if rc == 0 and os.path.exists(out_abs):
            print(f"✅ [{nhan}] Đã ghép lời vào video bằng {ten}")
            return True
        print(f"⚠️ [{nhan}] Ghép lời bằng {ten} lỗi: {err.decode(errors='ignore')[-400:]}")
    return False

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


def tao_preview_tong(cfg, text, video_path='', khung='', logo='', logo_pos='tr', logo_size=12, bo_cuc=None, tag='pv'):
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
    khung_ok = khung if (khung and os.path.exists(khung)) else ''
    logo_ok = logo if (logo and os.path.exists(logo)) else ''
    co_loi = bool(cfg)
    if co_loi and not ffmpeg_co_loc_ass():
        return False, "Bản ffmpeg đang dùng không có bộ lọc 'ass' (libass) nên không dựng được lời.", ''

    os.makedirs(PREVIEW_DIR, exist_ok=True)
    for f in os.listdir(PREVIEW_DIR):
        if f.startswith(tag + '_'):
            try: os.remove(os.path.join(PREVIEW_DIR, f))
            except Exception: pass
    stamp = int(_t.time() * 1000)
    ass_name = f"{tag}_{stamp}.ass"
    out_name = f"{tag}_{stamp}.mp4" if co_loi else f"{tag}_{stamp}.jpg"

    tong = 6.0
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
    if khung_ok:
        fc += ";" + _frame_filter(idx, pw, ph, label, "b1", bo_cuc)
        inputs += ["-loop", "1", "-i", os.path.abspath(khung_ok)]
        label, idx = "b1", idx + 1
    if logo_ok:
        fc += ";" + _logo_filter(idx, pw, label, "b2", logo_pos, logo_size, bo_cuc)
        inputs += ["-loop", "1", "-i", os.path.abspath(logo_ok)]
        label, idx = "b2", idx + 1

    fd = chon_fontsdir(cfg.get('font')) if co_loi else ''
    thu = ([fd, ''] if fd else ['']) if co_loi else ['']
    loi = ''
    for dd in thu:
        if co_loi:
            fc2 = fc + f";[{label}]{_vf_ass(ass_name, dd)}[outv]"
        else:
            fc2 = fc + f";[{label}]null[outv]"
        cmd = [FFMPEG_EXE, "-y", "-nostdin"] + inputs + ["-filter_complex", fc2, "-map", "[outv]"]
        if co_loi:
            cmd += ["-t", f"{tong:.2f}", "-an", "-pix_fmt", "yuv420p", "-r", "30", "-c:v", "libx264",
                    "-preset", "ultrafast", "-crf", "23", "-movflags", "+faststart", out_name]
        else:
            cmd += ["-frames:v", "1", "-q:v", "3", out_name]
        try:
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags, cwd=os.path.abspath(PREVIEW_DIR))
        except Exception as e:
            loi = str(e)[:300]; continue
        if r.returncode == 0 and os.path.exists(os.path.join(PREVIEW_DIR, out_name)):
            return True, os.path.join(PREVIEW_DIR, out_name), ('video' if co_loi else 'img')
        loi = r.stderr.decode(errors='ignore')[-300:]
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

def render_du_an_cach_ly(ten_file_xuat, ds_video, ds_nhac_hay, ds_nhac_thuong, ds_nhac_suno, file_intro, file_outro, target_seconds, output_dir, hieu_ung, tg_hieu_ung, v_speed, che_do_nhac, chat_luong, update_status_func=None, index=0, file_khung="", che_do_video="gop", cfg_loi=None, ds_nhac_chuan=None, file_logo="", logo_pos="tr", logo_size=12, bo_cuc=None):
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
        def _map(p):
            # Có lời: chừa 2-12% cho bước tạo lời và 50-99% cho bước dựng lại video cuối (rất tốn thời gian)
            return (12 + (p - 5) * 38.0 / 87.0) if co_loi else p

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

        if update_status_func: update_status_func(index, "Đang đúc Video", "indigo-400", 2 if co_loi else 5)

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
            phoi_dur = build_phoi_video([{"path": ds_video_hop_le[0], "trim": None}], target_size, chung_fps, v_speed, hieu_ung, T, F_PHOI, chat_luong, stage_video, index, safe_name, file_khung_ok, loop_mode=True, file_logo=file_logo_ok, logo_pos=logo_pos, logo_size=logo_size, bo_cuc=bo_cuc)
        else:
            phoi_dur = build_phoi_video(segments, target_size, chung_fps, v_speed, hieu_ung, T, F_PHOI, chat_luong, stage_video, index, safe_name, file_khung_ok, file_logo=file_logo_ok, logo_pos=logo_pos, logo_size=logo_size, bo_cuc=bo_cuc)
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

        da_ghep_loi = False
        xuat_hai_ban = bool(loi_ok and cfg_loi and cfg_loi.get('xuat_ca_hai'))
        output_loi_path = os.path.join(output_dir, f"{safe_name}_co_loi.mp4")
        if xuat_hai_ban:
            # Bản KHÔNG lời trước (chỉ copy luồng nên rất nhanh), sau đó dựng thêm bản CÓ lời
            print(f"📦 [DỰ ÁN {safe_name}] Xuất bản KHÔNG lời -> {output_path}")
            rc0, err0 = _run_ffmpeg_with_progress(cmd_final, flags, du_kien_tong_dur, _on_pct_final)
            if rc0 != 0:
                print(f"🚨 [LỖI GHÉP CUỐI] {err0.decode(errors='ignore')[-500:]}")
                raise Exception("Lỗi ghép Video ngầm FFmpeg.")
        if loi_ok:
            dich_loi = output_loi_path if xuat_hai_ban else output_path
            print(f"🎤 [DỰ ÁN {safe_name}] Đang ghép lời vào video (phải dựng lại toàn bộ video nên lâu hơn bình thường)...")
            def _on_pct_loi(ten, pct):
                stage_final(index, f"Ghép lời - {ten}", "pink-400", pct)
            da_ghep_loi = ghep_loi_vao_video(F_LOOP, F_NHAC_TAM, F_ASS, project_temp, dich_loi, chat_luong, flags, du_kien_tong_dur, _on_pct_loi, safe_name, cfg_loi.get('font'))
            if not da_ghep_loi:
                ly_do_khong_loi = "ghép lời lỗi, xem log.txt"
                print(f"⚠️ [DỰ ÁN {safe_name}] Ghép lời thất bại -> xuất video KHÔNG có lời.")
                if xuat_hai_ban:
                    try: os.remove(output_loi_path)
                    except Exception: pass

        if not da_ghep_loi and not xuat_hai_ban:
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

APP_VERSION = "8.5.6"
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

def bc_mac_dinh():
    return {'loi': None, 'logo': None, 'khung': [50.0, 50.0, 100.0], 'loi_size': None, 'logo_size': None}

def tinh_handles(bc, vi_tri_loi, co_chu, show_loi, logo_file, logo_pos, logo_size, co_khung):
    """Dữ liệu các chấm kéo thả trên bản xem trước (x, y, size tính theo % khung hình)."""
    loi = bc.get('loi') or VT_LOI_MAC_DINH.get(vi_tri_loi, (50, 90))
    lg = bc.get('logo') or VT_LOGO_GOC.get(logo_pos, (92, 10))
    kh = bc.get('khung') or [50.0, 50.0, 100.0]
    co_logo = bool(logo_file) and os.path.exists(logo_file)
    try: ls = float(bc.get('logo_size') or logo_size or 12)
    except Exception: ls = 12.0
    try: cc = float(bc.get('loi_size') or co_chu or 6.0)
    except Exception: cc = 6.0
    return {'loi': {'x': loi[0], 'y': loi[1], 'size': cc, 'show': bool(show_loi)},
            'logo': {'x': lg[0], 'y': lg[1], 'size': ls, 'show': co_logo},
            'khung': {'x': kh[0], 'y': kh[1], 's': kh[2], 'show': bool(co_khung)}}

def bo_cuc_tu_bc(bc):
    lg, kh = bc.get('logo'), bc.get('khung') or [50.0, 50.0, 100.0]
    return {'logo_tuy_chinh': lg is not None, 'logo_x': float(lg[0]) if lg else 90.0, 'logo_y': float(lg[1]) if lg else 10.0,
            'khung_x': float(kh[0]), 'khung_y': float(kh[1]), 'khung_scale': float(kh[2])}

def ap_bc_vao_du_an(d):
    """Ghi vị trí/cỡ đã kéo thả của 1 video trong hàng đợi vào các thông số sẽ dùng khi render."""
    bc = d.get('bc_state') or bc_mac_dinh()
    d['bo_cuc'] = bo_cuc_tu_bc(bc)
    if bc.get('logo_size'):
        d['logo_size'] = bc['logo_size']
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
          var COL = {loi:['Lời','#f472b6'], logo:['Logo','#22d3ee'], khung:['Khung','#fbbf24']};
          var LIM = {loi:[2,16,0.5], logo:[3,50,1], khung:[30,200,5]};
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
              e.title = 'Kéo để phóng to / thu nhỏ ' + (k==='loi' ? 'chữ' : k==='logo' ? 'logo' : 'khung');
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
                                    lbl.text = (f"Đã nạp: {os.path.basename(cu[0])}" if len(cu) == 1 else f"Đã nạp {len(cu)} khung • mỗi video dùng 1 khung xoay vòng")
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
                            ui.label('Chọn được nhiều khung cùng lúc (Ctrl/Shift) và bấm + thêm nữa để bổ sung. Mỗi video trong hàng đợi dùng 1 khung, xoay vòng không lặp liền nhau.').classes('text-[11px] text-slate-500 leading-snug -mt-1')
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

                with ui.card().classes('w-full p-5 pro-card'):
                    tieu_de_buoc(3, 'Thông số render', 'Chuyển cảnh, tốc độ, chất lượng và độ dài video')
                
                    with ui.row().classes('w-full gap-3 mb-5'):
                        sel_hieu_ung = ui.select(['Mờ êm ái', 'Tối thui', 'Chớp sáng', 'Cắt cái rụp'], value='Mờ êm ái', label='Chuyển cảnh').classes('grow basis-[130px] min-w-0').props('dark outlined dense')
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
                                "file_khung": chon_khung_tiep_theo(),
                                "file_logo": app_state.get('file_logo', ""), "logo_pos": app_state.get('logo_pos', 'tr'), "logo_size": app_state.get('logo_size', 12), "bo_cuc": lay_bo_cuc(), "bc_state": copy.deepcopy(bc_state),
                                "target_seconds": chon_t_secs(), "output_dir": app_state['output_dir'],
                                "hieu_ung": sel_hieu_ung.value, "tg_hieu_ung": sel_tg_hieu_ung.value,
                                "v_speed": sel_toc_do.value,
                                "che_do_nhac": che_do_nhac_dung,
                                "chat_luong": sel_chat_luong.value,
                                "cfg_loi": dict(cfg_loi) if cfg_loi else None,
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
                        sel_co_chu_loi.on_value_change(lambda e: setattr(n_chu, 'value', float(e.value)))
                        num_logo_size.on_value_change(lambda e: setattr(n_logo, 'value', int(e.value or 12)))
                    ui.label('KÉO THẢ chấm "Lời", "Logo", "Khung" trên video xem trước để đổi vị trí; gõ số vào ô Cỡ chữ / Cỡ logo / Cỡ khung để chỉnh kích thước chính xác. Intro/Outro không bị đè khung và logo.').classes('text-[11px] text-slate-500 leading-snug')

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
                            if k in ('loi', 'logo') and 'x' in a:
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
                        ui.notify('Đã đặt lại vị trí lời / logo / khung về mặc định.', type='info', position='top')
                    btn_pv_reset.on_click(dat_lai_bo_cuc)

                    def _pv_handles():
                        return tinh_handles(bc_state, sel_vi_tri_loi.value, float(sel_co_chu_loi.value), bool(sw_loi.value),
                                            app_state.get('file_logo', ''), app_state.get('logo_pos', 'tr'), app_state.get('logo_size', 12),
                                            sel_pv_khung.value not in (None, '__none__'))

                    def _pv_cap_nhat_ds_khung():
                        ds = list(app_state.get('ds_khung', []))
                        if ds != pv_state['ds_khung']:
                            pv_state['ds_khung'] = ds
                            opts = {'__none__': 'Không dùng khung'}
                            for f_ in ds: opts[f_] = os.path.basename(f_)
                            sel_pv_khung.set_options(opts, value=(ds[0] if ds else '__none__'))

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
                        text = inp_pv.value if cfg else ''
                        bc = lay_bo_cuc()
                        sig = (repr(sorted(cfg.items(), key=lambda kv: str(kv[0]))) if cfg else '', text, vpath, khung,
                               app_state.get('file_logo', ''), app_state.get('logo_pos', 'tr'), app_state.get('logo_size', 12), repr(sorted(bc.items())))
                        return sig, (cfg, text, vpath, khung, app_state.get('file_logo', ''), app_state.get('logo_pos', 'tr'), app_state.get('logo_size', 12), bc)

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
                    return (f"Thời lượng: {d['target_seconds']//60} phút {d['target_seconds']%60:02d}s • Cân bằng phần cứng{' • Có lyric' if d.get('cfg_loi') else ''}{(' • Khung: ' + os.path.basename(d['file_khung'])) if d.get('file_khung') else ''}{' • Có logo' if d.get('file_logo') else ''}{(' • Intro: ' + os.path.basename(d['file_intro'])) if d.get('file_intro') else ''}")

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
                                if not cfg0: q_chu.disable()
                                if not d.get('file_logo'): q_logo.disable()
                                if not d.get('file_khung'): q_khung.disable()
                            ui.label('Kéo chấm Lời / Logo / Khung để dời; gõ số vào các ô Cỡ để chỉnh kích thước. Chỉ áp dụng cho video này.').classes('text-[11px] text-slate-500 leading-snug')
                            def _reset_q(dd=d):
                                dd['bc_state'] = bc_mac_dinh()
                                ap_bc_vao_du_an(dd)
                                q_chu.value = float(cfg0.get('co_chu', 6.0)); q_logo.value = int(dd.get('logo_size', 12)); q_khung.value = 100
                            ui.button('Đặt lại vị trí video này', icon='restart_alt', on_click=_reset_q).props('outline no-caps dense size="sm" color="primary"').classes('border-[#334155]')

                    def _handles_q():
                        cfg = d.get('cfg_loi') or {}
                        return tinh_handles(d['bc_state'], cfg.get('vi_tri', 'duoi'), cfg.get('co_chu', 6.0), bool(cfg),
                                            d.get('file_logo', ''), d.get('logo_pos', 'tr'), d.get('logo_size', 12), bool(d.get('file_khung')))

                    async def tick_q():
                        if ps['busy']: return
                        try:
                            ui.run_javascript('window.rspSet && rspSet(' + json.dumps(_handles_q()) + ', ' + json.dumps(pid) + ')')
                            cfg = d.get('cfg_loi')
                            vids = d.get('ds_video') or []
                            vpath = vids[0] if vids else ''
                            text = inp_pv.value if cfg else ''
                            khung = d.get('file_khung', '') or ''
                            bc = dict(d.get('bo_cuc') or {})
                            sig = (repr(sorted(cfg.items(), key=lambda kv: str(kv[0]))) if cfg else '', text, vpath, khung, d.get('file_logo', ''),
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
                            ok, kq, loai = await run.io_bound(tao_preview_tong, cfg, text, vpath, khung, d.get('file_logo', ''), d.get('logo_pos', 'tr'), d.get('logo_size', 12), bc, pid)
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
                                if (not app_state.get('is_rendering', False)) and d.get('trang_thai') == 'Chờ xử lý' and (app_state.get('ds_khung') or d.get('file_khung')):
                                    opts_khung = {'__none__': 'Không dùng khung'}
                                    for f_ in app_state.get('ds_khung', []): opts_khung[f_] = os.path.basename(f_)
                                    cur_khung = d.get('file_khung') or '__none__'
                                    if cur_khung not in opts_khung: opts_khung[cur_khung] = os.path.basename(cur_khung)
                                    def _doi_khung(e, dd=d, sl=sub_lbl):
                                        dd['file_khung'] = '' if e.value == '__none__' else e.value
                                        sl.text = _phu_de(dd)
                                    ui.select(opts_khung, value=cur_khung, label='Khung của video này', on_change=_doi_khung).props('dark outlined dense').classes('w-full')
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
                                    file_logo=du_an.get("file_logo", ""), logo_pos=du_an.get("logo_pos", "tr"), logo_size=du_an.get("logo_size", 12), bo_cuc=du_an.get("bo_cuc")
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