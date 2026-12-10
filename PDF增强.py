import ctypes
from ctypes import wintypes
import io
import multiprocessing
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor

try:
    import pymupdf as fitz
except ImportError:
    import fitz  # PyMuPDF

from PIL import Image, ImageFilter
import tkinter as tk
from tkinter import filedialog, messagebox, ttk


# 预建 256 级灰度查找表，避免逐像素调用 lambda
def make_lut(threshold: int):
    return [255 if i > threshold else 0 for i in range(256)]


def process_single_page(args):
    input_pdf, page_num, dpi, threshold = args
    doc = fitz.open(input_pdf)
    try:
        page = doc[page_num]
        rect = page.rect

        # 1. 渲染为灰度图
        pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csGRAY)
        img = Image.frombytes("L", [pix.width, pix.height], pix.samples)

        # 2. 轻微模糊 + 查表二值化
        img = img.filter(ImageFilter.GaussianBlur(radius=0.8))
        bw = img.point(make_lut(threshold), mode="1")

        # 3. 改用 compress_level=1 极速写入
        buf = io.BytesIO()
        bw.save(buf, format="PNG", compress_level=1)
        return page_num, rect.width, rect.height, buf.getvalue()
    finally:
        doc.close()


def build_output_path(input_pdf: str) -> str:
    """根据原文件名生成输出路径：原文件名（增强）.pdf，保存在原文件同目录"""
    abs_input = os.path.abspath(input_pdf)
    folder = os.path.dirname(abs_input)
    stem, ext = os.path.splitext(os.path.basename(abs_input))
    if not ext:
        ext = ".pdf"
    return os.path.join(folder, f"{stem}（增强）{ext}")


def save_pdf_safely(out_doc, target_path: str) -> tuple[str, bool]:
    """保存 PDF；若目标文件正被阅读器占用，自动顺延文件名避免结果丢失"""
    try:
        out_doc.save(target_path, deflate=True)
        return target_path, False
    except Exception as first_err:
        folder = os.path.dirname(target_path)
        stem, ext = os.path.splitext(os.path.basename(target_path))
        for idx in range(1, 100):
            alt_path = os.path.join(folder, f"{stem}_{idx}{ext}")
            try:
                out_doc.save(alt_path, deflate=True)
                return alt_path, True
            except Exception:
                continue
        raise first_err


def enhance_pdf_fast(
    input_pdf: str,
    output_pdf: str | None = None,
    dpi: int = 600,
    threshold: int = 180,
    progress_callback=None,
    cancel_event: threading.Event | None = None,
) -> tuple[str, bool]:
    """
    增强单个 PDF 文件。
    返回 (实际输出路径, 是否因占用使用了备用文件名)。
    """
    abs_input = os.path.abspath(input_pdf)
    if not os.path.isfile(abs_input):
        raise FileNotFoundError(f"找不到文件：{abs_input}")

    if output_pdf is None:
        output_pdf = build_output_path(abs_input)

    doc = fitz.open(abs_input)
    try:
        if doc.needs_pass:
            raise ValueError("PDF 文件受密码保护，请先解除密码后再增强。")
        total_pages = len(doc)
    finally:
        doc.close()

    if total_pages == 0:
        raise ValueError("PDF 文件没有页面（0页）。")

    if progress_callback:
        progress_callback(0, total_pages)

    tasks = [(abs_input, i, dpi, threshold) for i in range(total_pages)]
    # 默认留 1~2 个核心给系统，且不超过总页数
    workers = min(total_pages, max(1, (os.cpu_count() or 4) - 2))

    out_doc = fitz.open()
    try:
        if workers <= 1 or total_pages == 1:
            # 单页或单核直接当前进程处理，省去子进程启动开销
            for task in tasks:
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("已取消处理")
                page_num, w, h, img_bytes = process_single_page(task)
                new_page = out_doc.new_page(width=w, height=h)
                new_page.insert_image(fitz.Rect(0, 0, w, h), stream=img_bytes)
                if progress_callback:
                    progress_callback(page_num + 1, total_pages)
        else:
            with ProcessPoolExecutor(max_workers=workers) as executor:
                for page_num, w, h, img_bytes in executor.map(process_single_page, tasks):
                    if cancel_event and cancel_event.is_set():
                        executor.shutdown(wait=False, cancel_futures=True)
                        raise InterruptedError("已取消处理")
                    new_page = out_doc.new_page(width=w, height=h)
                    new_page.insert_image(fitz.Rect(0, 0, w, h), stream=img_bytes)
                    if progress_callback:
                        progress_callback(page_num + 1, total_pages)

        saved_path, used_fallback = save_pdf_safely(out_doc, output_pdf)
        return saved_path, used_fallback
    finally:
        out_doc.close()


def collect_pdf_files(paths: list[str]) -> list[str]:
    """收集传入的文件或文件夹中的所有 PDF 路径（去重并保持顺序）"""
    result = []
    seen = set()
    for raw in paths:
        if not raw:
            continue
        p = os.path.abspath(raw.strip().strip('"'))
        if os.path.isfile(p):
            if p.lower().endswith(".pdf"):
                norm = os.path.normcase(p)
                if norm not in seen:
                    seen.add(norm)
                    result.append(p)
        elif os.path.isdir(p):
            for name in sorted(os.listdir(p)):
                full = os.path.join(p, name)
                if (
                    os.path.isfile(full)
                    and name.lower().endswith(".pdf")
                    and not name.lower().endswith("（增强）.pdf")
                ):
                    norm = os.path.normcase(full)
                    if norm not in seen:
                        seen.add(norm)
                        result.append(full)
    return result


def enable_high_dpi():
    """开启 Windows 高分屏清晰渲染"""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class Win32FileDropHook:
    """纯 ctypes 实现 Windows 原生文件拖拽进入窗口（零第三方依赖，兼容 64 位 Windows）"""

    WM_DROPFILES = 0x0233
    GWLP_WNDPROC = -4
    MSGFLT_ALLOW = 1
    WM_COPYDATA = 0x004A
    WM_COPYGLOBALDATA = 0x0049

    def __init__(self, widget: tk.Tk, on_drop_callback):
        self.widget = widget
        self.on_drop_callback = on_drop_callback
        self._wndproc_ref = None
        self._old_wndproc = None
        self._hwnd = None
        self._install()

    def _install(self):
        if sys.platform != "win32":
            return
        try:
            self.widget.update_idletasks()
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32

            LRESULT = ctypes.c_ssize_t
            WPARAM = ctypes.c_size_t
            LPARAM = ctypes.c_ssize_t
            HWND = wintypes.HWND
            UINT = wintypes.UINT

            WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, UINT, WPARAM, LPARAM)

            frame_hex = self.widget.wm_frame()
            if frame_hex and frame_hex != "0x0":
                hwnd = int(frame_hex, 16)
            else:
                hwnd = self.widget.winfo_id()
            self._hwnd = hwnd

            # 允许跨权限拖拽消息（防止管理员/普通资源管理器间拖拽被拦截）
            try:
                change_filter = user32.ChangeWindowMessageFilterEx
                change_filter.argtypes = [HWND, UINT, wintypes.DWORD, ctypes.c_void_p]
                change_filter.restype = wintypes.BOOL
                for msg in (self.WM_DROPFILES, self.WM_COPYDATA, self.WM_COPYGLOBALDATA):
                    change_filter(hwnd, msg, self.MSGFLT_ALLOW, None)
            except Exception:
                pass

            shell32.DragAcceptFiles.argtypes = [HWND, wintypes.BOOL]
            shell32.DragAcceptFiles.restype = None

            shell32.DragQueryFileW.argtypes = [ctypes.c_void_p, UINT, wintypes.LPWSTR, UINT]
            shell32.DragQueryFileW.restype = UINT

            shell32.DragFinish.argtypes = [ctypes.c_void_p]
            shell32.DragFinish.restype = None

            set_wndproc = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
            set_wndproc.argtypes = [HWND, ctypes.c_int, WNDPROC]
            set_wndproc.restype = ctypes.c_void_p

            call_wndproc = user32.CallWindowProcW
            call_wndproc.argtypes = [ctypes.c_void_p, HWND, UINT, WPARAM, LPARAM]
            call_wndproc.restype = LRESULT

            def _wnd_proc(h_wnd, msg, w_param, l_param):
                if msg == self.WM_DROPFILES:
                    h_drop = ctypes.c_void_p(w_param)
                    files = []
                    try:
                        count = shell32.DragQueryFileW(h_drop, 0xFFFFFFFF, None, 0)
                        for idx in range(count):
                            length = shell32.DragQueryFileW(h_drop, idx, None, 0)
                            buf = ctypes.create_unicode_buffer(length + 1)
                            shell32.DragQueryFileW(h_drop, idx, buf, length + 1)
                            files.append(buf.value)
                    finally:
                        shell32.DragFinish(h_drop)
                    if files:
                        self.widget.after(10, lambda f=files: self.on_drop_callback(f))
                    return 0
                return call_wndproc(self._old_wndproc, h_wnd, msg, w_param, l_param)

            self._wndproc_ref = WNDPROC(_wnd_proc)
            self._old_wndproc = set_wndproc(hwnd, self.GWLP_WNDPROC, self._wndproc_ref)
            shell32.DragAcceptFiles(hwnd, True)
        except Exception:
            # 即使在特殊环境下注册失败，也绝不影响按钮选文件功能
            pass


class PDFEnhancerApp:
    def __init__(self, root: tk.Tk, initial_paths: list[str], launched_with_files: bool):
        self.root = root
        self.launched_with_files = launched_with_files
        self.is_processing = False
        self.cancel_event = threading.Event()
        self.last_output_path: str | None = None
        self.auto_close_after_id = None
        self.auto_close_remaining = 0

        self.root.title("PDF 高清黑白增强工具")
        self.root.geometry("560x430")
        self.root.minsize(520, 400)
        self.root.configure(bg="#F5F7FA")
        self._center_window(560, 430)

        self.dpi_var = tk.StringVar(value="600")
        self.threshold_var = tk.StringVar(value="180")
        self.status_var = tk.StringVar(value="就绪：请选择或拖入需要增强的 PDF 文件")
        self.detail_var = tk.StringVar(value="输出文件将自动命名为：原文件名（增强）.pdf（保存在原目录）")

        self._build_ui()
        self._drop_hook = Win32FileDropHook(self.root, self.on_files_dropped)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        if initial_paths:
            self.root.after(120, lambda: self.handle_incoming_paths(initial_paths, auto_launched=True))

    def _center_window(self, width: int, height: int):
        self.root.update_idletasks()
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, (sw - width) // 2)
        y = max(0, (sh - height) // 2)
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def _build_ui(self):
        font_family = "Microsoft YaHei UI"

        container = tk.Frame(self.root, bg="#F5F7FA", padx=22, pady=18)
        container.pack(fill="both", expand=True)

        # 标题栏
        title_lbl = tk.Label(
            container,
            text="PDF 高清黑白增强工具",
            font=(font_family, 15, "bold"),
            fg="#1F2937",
            bg="#F5F7FA",
        )
        title_lbl.pack(anchor="w")

        sub_lbl = tk.Label(
            container,
            text="无需改名 · 自动在原文件同目录输出「原文件名（增强）.pdf」",
            font=(font_family, 9),
            fg="#6B7280",
            bg="#F5F7FA",
        )
        sub_lbl.pack(anchor="w", pady=(2, 12))

        # 拖拽与选文件卡片区
        self.drop_card = tk.Frame(
            container,
            bg="#FFFFFF",
            highlightbackground="#93C5FD",
            highlightcolor="#3B82F6",
            highlightthickness=2,
            padx=18,
            pady=20,
            cursor="hand2",
        )
        self.drop_card.pack(fill="x")

        drop_icon_lbl = tk.Label(
            self.drop_card,
            text="📄 将 PDF 文件或文件夹直接拖入此窗口",
            font=(font_family, 11, "bold"),
            fg="#2563EB",
            bg="#FFFFFF",
            cursor="hand2",
        )
        drop_icon_lbl.pack()

        drop_hint_lbl = tk.Label(
            self.drop_card,
            text="也支持：直接把 PDF 拖到 exe 图标上，或右键 PDF → 打开方式选择本程序",
            font=(font_family, 8),
            fg="#6B7280",
            bg="#FFFFFF",
            cursor="hand2",
        )
        drop_hint_lbl.pack(pady=(4, 12))

        self.select_btn = tk.Button(
            self.drop_card,
            text="选择 PDF 文件（可多选）",
            font=(font_family, 10, "bold"),
            fg="#FFFFFF",
            bg="#2563EB",
            activeforeground="#FFFFFF",
            activebackground="#1D4ED8",
            relief="flat",
            padx=20,
            pady=7,
            cursor="hand2",
            command=self.choose_files,
        )
        self.select_btn.pack()

        for widget in (self.drop_card, drop_icon_lbl, drop_hint_lbl):
            widget.bind("<Button-1>", lambda _e: self.choose_files())

        # 参数调节栏（默认即为 2.py 的最佳参数）
        param_frame = tk.Frame(container, bg="#F5F7FA")
        param_frame.pack(fill="x", pady=(12, 8))

        tk.Label(
            param_frame,
            text="清晰度 DPI：",
            font=(font_family, 9),
            fg="#374151",
            bg="#F5F7FA",
        ).pack(side="left")

        self.dpi_combo = ttk.Combobox(
            param_frame,
            textvariable=self.dpi_var,
            values=["300", "450", "600"],
            width=6,
        )
        self.dpi_combo.pack(side="left", padx=(0, 16))

        tk.Label(
            param_frame,
            text="黑白阈值 (0-255)：",
            font=(font_family, 9),
            fg="#374151",
            bg="#F5F7FA",
        ).pack(side="left")

        self.threshold_spin = ttk.Spinbox(
            param_frame,
            from_=50,
            to=245,
            increment=5,
            textvariable=self.threshold_var,
            width=6,
        )
        self.threshold_spin.pack(side="left")

        tk.Label(
            param_frame,
            text="（默认 600 / 180；改 450 速度更快）",
            font=(font_family, 8),
            fg="#9CA3AF",
            bg="#F5F7FA",
        ).pack(side="left", padx=(8, 0))

        # 进度条与状态区
        progress_box = tk.Frame(
            container,
            bg="#FFFFFF",
            highlightbackground="#E5E7EB",
            highlightthickness=1,
            padx=14,
            pady=12,
        )
        progress_box.pack(fill="both", expand=True, pady=(4, 0))

        self.status_lbl = tk.Label(
            progress_box,
            textvariable=self.status_var,
            font=(font_family, 10, "bold"),
            fg="#1F2937",
            bg="#FFFFFF",
            anchor="w",
            justify="left",
            wraplength=480,
        )
        self.status_lbl.pack(fill="x")

        self.progressbar = ttk.Progressbar(
            progress_box, orient="horizontal", mode="determinate", maximum=100
        )
        self.progressbar.pack(fill="x", pady=(8, 8))

        self.detail_lbl = tk.Label(
            progress_box,
            textvariable=self.detail_var,
            font=(font_family, 8),
            fg="#6B7280",
            bg="#FFFFFF",
            anchor="w",
            justify="left",
            wraplength=480,
        )
        self.detail_lbl.pack(fill="x")

        # 底部操作按钮区
        self.btn_bar = tk.Frame(progress_box, bg="#FFFFFF")
        self.btn_bar.pack(fill="x", pady=(10, 0))

        self.open_dir_btn = tk.Button(
            self.btn_bar,
            text="打开输出文件位置",
            font=(font_family, 9),
            fg="#1F2937",
            bg="#E5E7EB",
            activebackground="#D1D5DB",
            relief="flat",
            padx=12,
            pady=4,
            cursor="hand2",
            state="disabled",
            command=self.open_last_output_location,
        )
        self.open_dir_btn.pack(side="left")

        self.stay_btn = tk.Button(
            self.btn_bar,
            text="留在窗口继续处理",
            font=(font_family, 9),
            fg="#2563EB",
            bg="#EFF6FF",
            activebackground="#DBEAFE",
            relief="flat",
            padx=12,
            pady=4,
            cursor="hand2",
            command=self.cancel_auto_close,
        )
        # 仅在外部打开自动关闭倒计时期间显示

        self.close_btn = tk.Button(
            self.btn_bar,
            text="关闭",
            font=(font_family, 9),
            fg="#4B5563",
            bg="#F3F4F6",
            activebackground="#E5E7EB",
            relief="flat",
            padx=14,
            pady=4,
            cursor="hand2",
            command=self.on_close,
        )
        self.close_btn.pack(side="right")

    def _get_params(self) -> tuple[int, int]:
        try:
            dpi = int(self.dpi_var.get().strip())
            if dpi < 72 or dpi > 1200:
                raise ValueError
        except ValueError:
            dpi = 600
            self.dpi_var.set("600")

        try:
            threshold = int(self.threshold_var.get().strip())
            threshold = max(1, min(254, threshold))
        except ValueError:
            threshold = 180
        self.threshold_var.set(str(threshold))
        return dpi, threshold

    def cancel_auto_close(self):
        if self.auto_close_after_id is not None:
            self.root.after_cancel(self.auto_close_after_id)
            self.auto_close_after_id = None
        self.stay_btn.pack_forget()
        if self.last_output_path:
            self.detail_var.set(f"输出路径：{self.last_output_path}")

    def choose_files(self):
        if self.is_processing:
            return
        self.cancel_auto_close()
        paths = filedialog.askopenfilenames(
            title="选择需要增强的 PDF 文件（可多选）",
            filetypes=[("PDF 文件", "*.pdf *.PDF"), ("所有文件", "*.*")],
        )
        if paths:
            self.handle_incoming_paths(list(paths), auto_launched=False)

    def on_files_dropped(self, paths: list[str]):
        if self.is_processing:
            messagebox.showinfo("提示", "当前正在处理文件，请稍候完成后再拖入。")
            return
        self.cancel_auto_close()
        self.handle_incoming_paths(paths, auto_launched=False)

    def handle_incoming_paths(self, raw_paths: list[str], auto_launched: bool):
        pdf_files = collect_pdf_files(raw_paths)
        if not pdf_files:
            self.status_lbl.configure(fg="#DC2626")
            self.status_var.set("未识别到有效的 PDF 文件")
            self.detail_var.set("请确认选择或拖入的是 .pdf 格式文件。")
            if not auto_launched:
                messagebox.showwarning("未找到 PDF", "请选择或拖入 .pdf 格式的文件！")
            return

        dpi, threshold = self._get_params()
        self.start_batch(pdf_files, dpi, threshold, auto_launched)

    def start_batch(self, pdf_files: list[str], dpi: int, threshold: int, auto_launched: bool):
        self.is_processing = True
        self.cancel_event.clear()
        self.select_btn.configure(state="disabled", bg="#93C5FD", text="正在增强处理中...")
        self.progressbar["value"] = 0
        self.status_lbl.configure(fg="#1D4ED8")

        worker = threading.Thread(
            target=self._run_batch_worker,
            args=(pdf_files, dpi, threshold, auto_launched),
            daemon=True,
        )
        worker.start()

    def _run_batch_worker(
        self, pdf_files: list[str], dpi: int, threshold: int, auto_launched: bool
    ):
        total_files = len(pdf_files)
        succeeded = []
        failed = []
        start_ts = time.time()

        for file_idx, pdf_path in enumerate(pdf_files, start=1):
            if self.cancel_event.is_set():
                break
            base_name = os.path.basename(pdf_path)
            prefix = f"[{file_idx}/{total_files}] " if total_files > 1 else ""

            def on_page_progress(done_pages: int, total_pages: int, pfx=prefix, bname=base_name):
                pct = (done_pages / total_pages * 100.0) if total_pages else 0.0
                self.root.after(
                    0,
                    self._update_progress_ui,
                    f"{pfx}正在增强：{bname}  ({done_pages}/{total_pages} 页)",
                    f"目标输出：{os.path.basename(build_output_path(pdf_path))}",
                    pct,
                )

            try:
                saved_path, used_fallback = enhance_pdf_fast(
                    pdf_path,
                    output_pdf=None,
                    dpi=dpi,
                    threshold=threshold,
                    progress_callback=on_page_progress,
                    cancel_event=self.cancel_event,
                )
                succeeded.append((saved_path, used_fallback))
            except InterruptedError:
                break
            except Exception as exc:
                failed.append((base_name, str(exc)))

        elapsed = time.time() - start_ts
        self.root.after(
            0, self._on_batch_finished, succeeded, failed, elapsed, auto_launched
        )

    def _update_progress_ui(self, status_text: str, detail_text: str, percent: float):
        self.status_var.set(status_text)
        self.detail_var.set(detail_text)
        self.progressbar["value"] = percent

    def _on_batch_finished(
        self,
        succeeded: list[tuple[str, bool]],
        failed: list[tuple[str, str]],
        elapsed: float,
        auto_launched: bool,
    ):
        self.is_processing = False
        self.select_btn.configure(state="normal", bg="#2563EB", text="选择 PDF 文件（可多选）")

        if succeeded:
            self.last_output_path = succeeded[-1][0]
            self.open_dir_btn.configure(state="normal")

        if succeeded and not failed:
            self.progressbar["value"] = 100
            self.status_lbl.configure(fg="#059669")
            if len(succeeded) == 1:
                out_path, fallback = succeeded[0]
                out_name = os.path.basename(out_path)
                self.status_var.set(f"✅ 增强完成！已生成：{out_name}（耗时 {elapsed:.1f} 秒）")
                if fallback:
                    self.detail_var.set(f"原同名文件正被占用，已自动另存为：{out_path}")
                else:
                    self.detail_var.set(f"输出路径：{out_path}")
            else:
                self.status_var.set(
                    f"✅ 批量增强完成！共成功输出 {len(succeeded)} 个文件（耗时 {elapsed:.1f} 秒）"
                )
                self.detail_var.set(f"最新输出：{self.last_output_path}")

            # 若是通过“打开方式”或直接拖拽到 exe 图标启动，完成后倒计时自动关闭，省去手动关窗口
            if auto_launched:
                self._start_auto_close_countdown(3)
        elif succeeded and failed:
            self.status_lbl.configure(fg="#D97706")
            self.status_var.set(f"⚠️ 部分完成：成功 {len(succeeded)} 个，失败 {len(failed)} 个")
            err_msg = "；".join(f"{name}: {err}" for name, err in failed[:2])
            self.detail_var.set(err_msg)
        else:
            self.progressbar["value"] = 0
            self.status_lbl.configure(fg="#DC2626")
            if failed:
                name, err = failed[0]
                self.status_var.set(f"❌ 处理失败：{name}")
                self.detail_var.set(err)
            else:
                self.status_var.set("已取消处理")

    def _start_auto_close_countdown(self, seconds: int):
        self.auto_close_remaining = seconds
        self.stay_btn.pack(side="left", padx=(8, 0))
        self._tick_auto_close()

    def _tick_auto_close(self):
        if self.auto_close_remaining <= 0:
            self.root.destroy()
            return
        base_info = os.path.basename(self.last_output_path) if self.last_output_path else ""
        self.detail_var.set(
            f"已保存在原目录：{base_info}  |  窗口将在 {self.auto_close_remaining} 秒后自动关闭"
        )
        self.auto_close_remaining -= 1
        self.auto_close_after_id = self.root.after(1000, self._tick_auto_close)

    def open_last_output_location(self):
        self.cancel_auto_close()
        if not self.last_output_path or not os.path.exists(self.last_output_path):
            return
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(self.last_output_path)])
        else:
            folder = os.path.dirname(self.last_output_path)
            os.startfile(folder)  # type: ignore[attr-defined]

    def on_close(self):
        self.cancel_auto_close()
        if self.is_processing:
            if not messagebox.askyesno("确认退出", "正在增强 PDF，确定要中止并退出吗？"):
                return
            self.cancel_event.set()
        self.root.destroy()


def run_cli_mode(raw_paths: list[str], dpi: int = 600, threshold: int = 180) -> int:
    """无界面命令行模式（通过 --cli 触发）"""
    pdf_files = collect_pdf_files(raw_paths)
    if not pdf_files:
        print("未找到有效的 PDF 文件。")
        return 1

    exit_code = 0
    for pdf_path in pdf_files:
        total_reported = [0]

        def on_prog(done: int, total: int):
            total_reported[0] = total
            if done > 0:
                print(f"已完成: {done}/{total}")

        try:
            saved_path, _ = enhance_pdf_fast(
                pdf_path, dpi=dpi, threshold=threshold, progress_callback=on_prog
            )
            print("全部完成，输出文件：", saved_path)
        except Exception as exc:
            print(f"处理失败 [{pdf_path}]: {exc}")
            exit_code = 1
    return exit_code


def main():
    raw_args = sys.argv[1:]
    if "--cli" in raw_args:
        cli_paths = [a for a in raw_args if a != "--cli"]
        sys.exit(run_cli_mode(cli_paths))

    enable_high_dpi()
    root = tk.Tk()
    app = PDFEnhancerApp(
        root,
        initial_paths=raw_args,
        launched_with_files=bool(raw_args),
    )
    root.mainloop()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
