import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
import xml.etree.ElementTree as ET
from collections import Counter
import threading
import json
import os
import re
import sys

IS_WINDOWS = (sys.platform == "win32")
if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

SENTENCE_END_CHARS = ('。', '！', '？', '!', '?', '」', '』', '）', ')', '】', '］')
EXCLUDE_TYPES = ('柱', 'ノンブル', 'ページ番号', 'ヘッダ', 'フッタ')
CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ocr_combiner_config.json")


def natural_sort_key(path):
    basename = os.path.basename(path)
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', basename)]


def smart_join(prev_text, next_text):
    if not prev_text:
        return next_text
    if not next_text:
        return prev_text
    if re.search(r'[A-Za-z0-9]$', prev_text) and re.match(r'^[A-Za-z0-9]', next_text):
        return prev_text + " " + next_text
    return prev_text + next_text


def format_non_body_line(line_type, text, char_size, avg_char_size, output_format="markdown"):
    clean_text = text.strip()
    if output_format != "markdown":
        return f"【{line_type}】{clean_text}"

    if any(k in line_type for k in ('大見出し', 'タイトル', '表題', '書名')):
        return f"# {clean_text}"

    if any(k in line_type for k in ('小見出し', '節見出し', '項見出し')):
        return f"### {clean_text}"

    if '見出し' in line_type:
        if avg_char_size > 0 and char_size >= avg_char_size * 1.35:
            return f"## {clean_text}"
        elif avg_char_size > 0 and char_size >= avg_char_size * 1.12:
            return f"### {clean_text}"
        return f"## {clean_text}"

    if any(k in line_type for k in ('キャプション', '図', '表', '写真', '挿絵')):
        return f"*{clean_text}*"

    if any(k in line_type for k in ('注', '脚注', '割注', '備考', '引用')):
        return f"> {clean_text}"

    return f"**[{line_type}]** {clean_text}"


def enable_windows_dnd(tk_window, callback):
    if not IS_WINDOWS:
        return False

    try:
        hwnd = tk_window.winfo_id()
        parent = ctypes.windll.user32.GetParent(hwnd)
        if parent:
            hwnd = parent

        GWL_WNDPROC = -4
        WM_DROPFILES = 0x0233

        LRESULT = ctypes.c_ssize_t
        WPARAM = ctypes.c_size_t
        LPARAM = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32

        user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        user32.CallWindowProcW.restype = LRESULT
        shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        shell32.DragQueryFileW.restype = wintypes.UINT
        shell32.DragFinish.argtypes = [wintypes.HANDLE]

        set_window_long = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        set_window_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
        set_window_long.restype = ctypes.c_void_p

        old_proc = None

        def wnd_proc(h, msg, wparam, lparam):
            if msg == WM_DROPFILES:
                hdrop = wintypes.HANDLE(wparam)
                count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                paths = []
                for i in range(count):
                    length = shell32.DragQueryFileW(hdrop, i, None, 0) + 1
                    buf = ctypes.create_unicode_buffer(length)
                    shell32.DragQueryFileW(hdrop, i, buf, length)
                    paths.append(buf.value)
                shell32.DragFinish(hdrop)
                tk_window.after(10, lambda: callback(paths))
                return 0
            return user32.CallWindowProcW(old_proc, h, msg, wparam, lparam)

        tk_window._dnd_proc = WNDPROC(wnd_proc)
        shell32.DragAcceptFiles(hwnd, True)
        old_proc = set_window_long(hwnd, GWL_WNDPROC, tk_window._dnd_proc)
        return True
    except Exception:
        return False
def is_header_or_footer(line, page_width, page_height, margin_ratio, custom_excludes):
    line_type = line.get('TYPE', '本文')
    text = line.get('STRING', '').strip()

    if line_type in EXCLUDE_TYPES:
        return True

    for word in custom_excludes:
        if word and word in text:
            return True

    x = int(line.get('X', 0))
    y = int(line.get('Y', 0))
    w = int(line.get('WIDTH', 0))
    h = int(line.get('HEIGHT', 0))

    is_top_margin = (y + h) < (page_height * margin_ratio)
    is_bottom_margin = y > (page_height * (1.0 - margin_ratio))

    if is_top_margin or is_bottom_margin:
        if re.fullmatch(r'[\d０-９\-－・\(\)（）pP\.]+', text) or len(text) <= 15:
            return True

    is_left_or_right_edge = (x < page_width * 0.05) or ((x + w) > page_width * 0.95)
    if is_left_or_right_edge and re.fullmatch(r'[\d０-９\-－・]+', text):
        return True

    return False


def process_ruby_lines(lines, is_vertical, ruby_mode="remove"):
    if ruby_mode == "keep" or len(lines) <= 1:
        return lines

    sizes = sorted([int(l.get('WIDTH' if is_vertical else 'HEIGHT', 0)) for l in lines])
    median_size = sizes[len(sizes) // 2]

    if median_size <= 0:
        return lines

    ruby_map = {}
    ruby_indices = set()

    for i, line in enumerate(lines):
        text = line.get('STRING', '').strip()
        w = int(line.get('WIDTH', 0))
        h = int(line.get('HEIGHT', 0))
        x = int(line.get('X', 0))
        y = int(line.get('Y', 0))

        char_size = w if is_vertical else h
        is_small = char_size <= (median_size * 0.62)
        is_kana_only = bool(re.fullmatch(r'[ぁ-んァ-ヶー・]+', text))

        if is_small and is_kana_only:
            best_parent = None
            min_dist = float('inf')
            for j, other in enumerate(lines):
                if i == j:
                    continue
                ow = int(other.get('WIDTH', 0))
                oh = int(other.get('HEIGHT', 0))
                ox = int(other.get('X', 0))
                oy = int(other.get('Y', 0))
                o_size = ow if is_vertical else oh

                if o_size > (median_size * 0.75):
                    if is_vertical:
                        x_dist = x - (ox + ow)
                        y_overlap = (y < oy + oh) and (y + h > oy)
                        if -ow * 0.5 <= x_dist <= median_size * 0.8 and y_overlap:
                            if abs(x_dist) < min_dist:
                                min_dist = abs(x_dist)
                                best_parent = j
                    else:
                        y_dist = oy - (y + h)
                        x_overlap = (x < ox + ow) and (x + w > ox)
                        if -oh * 0.5 <= y_dist <= median_size * 0.8 and x_overlap:
                            if abs(y_dist) < min_dist:
                                min_dist = abs(y_dist)
                                best_parent = j

            if best_parent is not None:
                ruby_indices.add(i)
                ruby_map.setdefault(best_parent, []).append((y if is_vertical else x, text))

    result_lines = []
    for i, line in enumerate(lines):
        if i in ruby_indices:
            continue
        if ruby_mode == "parens" and i in ruby_map:
            sorted_rubies = [t for _, t in sorted(ruby_map[i], key=lambda item: item[0])]
            ruby_str = "".join(sorted_rubies)
            new_line = ET.Element(line.tag, line.attrib)
            new_line.set('STRING', f"{line.get('STRING', '')}（{ruby_str}）")
            result_lines.append(new_line)
        else:
            result_lines.append(line)

    return result_lines


def get_block_geometry(block):
    lines = block.findall('LINE')
    if not lines:
        return 0, 0, 0, 0, True

    xs = [int(l.get('X', 0)) for l in lines]
    ys = [int(l.get('Y', 0)) for l in lines]
    x2s = [int(l.get('X', 0)) + int(l.get('WIDTH', 0)) for l in lines]
    y2s = [int(l.get('Y', 0)) + int(l.get('HEIGHT', 0)) for l in lines]

    max_line = max(lines, key=lambda l: max(int(l.get('WIDTH', 0)), int(l.get('HEIGHT', 0))))
    is_vertical = int(max_line.get('HEIGHT', 0)) > int(max_line.get('WIDTH', 0))

    return min(xs), min(ys), max(x2s), max(y2s), is_vertical


def sort_text_blocks(blocks, page_width, page_height):
    if len(blocks) <= 1:
        return blocks

    block_infos = []
    vertical_votes = 0
    for b in blocks:
        x1, y1, x2, y2, is_v = get_block_geometry(b)
        if is_v:
            vertical_votes += 1
        block_infos.append((b, x1, y1, x2, y2))

    is_page_vertical = vertical_votes >= (len(blocks) / 2.0)

    if is_page_vertical:
        mid_y = page_height * 0.5

        def vert_key(info):
            _, x1, y1, x2, y2 = info
            tier = 0 if y2 <= mid_y + (page_height * 0.08) else (1 if y1 >= mid_y - (page_height * 0.08) else 0)
            return (tier, -x2, y1)

        sorted_infos = sorted(block_infos, key=vert_key)
    else:
        mid_x = page_width * 0.5

        def horiz_key(info):
            _, x1, y1, x2, y2 = info
            col = 0 if x2 <= mid_x + (page_width * 0.08) else (1 if x1 >= mid_x - (page_width * 0.08) else 0)
            return (col, y1, x1)

        sorted_infos = sorted(block_infos, key=horiz_key)

    return [info[0] for info in sorted_infos]
def extract_paragraphs_from_xml(
    xml_path,
    exclude_hf=True,
    ruby_mode="remove",
    margin_ratio=0.06,
    custom_excludes=None,
    indent_char="　",
    output_format="markdown"
):
    if custom_excludes is None:
        custom_excludes = []

    tree = ET.parse(xml_path)
    root = tree.getroot()
    items = []

    for page in root.findall('PAGE'):
        page_width = int(page.get('WIDTH', 1000))
        page_height = int(page.get('HEIGHT', 1500))

        blocks = sort_text_blocks(page.findall('TEXTBLOCK'), page_width, page_height)

        page_body_sizes = []
        for b in blocks:
            for l in b.findall('LINE'):
                if l.get('TYPE', '本文') == '本文':
                    w = int(l.get('WIDTH', 0))
                    h = int(l.get('HEIGHT', 0))
                    is_v = h > w
                    page_body_sizes.append(w if is_v else h)
        page_avg_size = (sum(page_body_sizes) / len(page_body_sizes)) if page_body_sizes else 0

        for block in blocks:
            raw_lines = block.findall('LINE')

            if exclude_hf:
                valid_lines = [
                    line for line in raw_lines
                    if not is_header_or_footer(line, page_width, page_height, margin_ratio, custom_excludes)
                ]
            else:
                valid_lines = raw_lines

            if not valid_lines:
                continue

            max_line = max(valid_lines, key=lambda l: max(int(l.get('WIDTH', 0)), int(l.get('HEIGHT', 0))))
            is_vertical = int(max_line.get('HEIGHT', 0)) > int(max_line.get('WIDTH', 0))

            valid_lines = process_ruby_lines(valid_lines, is_vertical, ruby_mode=ruby_mode)

            if not valid_lines:
                continue

            start_coords = [int(line.get('Y' if is_vertical else 'X', 0)) for line in valid_lines]
            rounded_coords = [round(c, -1) for c in start_coords]
            base_start = Counter(rounded_coords).most_common(1)[0][0]

            char_sizes = [int(line.get('WIDTH' if is_vertical else 'HEIGHT', 0)) for line in valid_lines]
            avg_char_size = sum(char_sizes) / len(char_sizes) if char_sizes else 0
            ref_body_size = page_avg_size if page_avg_size > 0 else avg_char_size

            prev_line_pos = None
            prev_line_type = None

            for idx, line in enumerate(valid_lines):
                line_type = line.get('TYPE', '本文')
                text = line.get('STRING', '')
                start_pos = int(line.get('Y' if is_vertical else 'X', 0))
                line_pos = int(line.get('X' if is_vertical else 'Y', 0))
                curr_char_size = int(line.get('WIDTH' if is_vertical else 'HEIGHT', 0))

                if line_type != '本文':
                    if (
                        items
                        and prev_line_type == line_type
                        and items[-1]["type"] == line_type
                        and prev_line_pos is not None
                        and abs(prev_line_pos - line_pos) <= curr_char_size * 2.2
                    ):
                        if output_format == "markdown" and any(k in line_type for k in ('キャプション', '図', '表', '写真', '挿絵')):
                            raw_prev = items[-1]["text"].strip("*")
                            items[-1]["text"] = f"*{smart_join(raw_prev, text.strip())}*"
                        else:
                            items[-1]["text"] = smart_join(items[-1]["text"], text.strip())
                    else:
                        formatted_non_body = format_non_body_line(
                            line_type,
                            text,
                            curr_char_size,
                            ref_body_size,
                            output_format=output_format
                        )
                        items.append({
                            "text": formatted_non_body,
                            "type": line_type,
                            "is_indented": False,
                            "is_block_start": (idx == 0),
                            "add_blank_before": True
                        })
                    prev_line_pos = line_pos
                    prev_line_type = line_type
                    continue

                is_large_gap = False
                if prev_line_pos is not None and avg_char_size > 0:
                    gap = abs(prev_line_pos - line_pos)
                    if gap > avg_char_size * 2.2:
                        is_large_gap = True

                is_indented = (start_pos - base_start) > (avg_char_size * 0.7) if avg_char_size > 0 else False

                if idx == 0 or is_large_gap or is_indented or prev_line_type != '本文':
                    formatted_text = (indent_char if is_indented else "") + text
                    items.append({
                        "text": formatted_text,
                        "type": line_type,
                        "is_indented": is_indented,
                        "is_block_start": (idx == 0),
                        "add_blank_before": is_large_gap or (prev_line_type is not None and prev_line_type != '本文')
                    })
                else:
                    items[-1]["text"] = smart_join(items[-1]["text"], text)

                prev_line_pos = line_pos
                prev_line_type = line_type

    return items


def merge_and_format_items(items, merge_blocks=True, output_format="markdown"):
    output_lines = []

    for item in items:
        if not output_lines:
            output_lines.append(item["text"])
            continue

        last_text = ""
        for prev in reversed(output_lines):
            if prev != "":
                last_text = prev
                break

        if item["is_block_start"]:
            if merge_blocks:
                is_prev_body = (
                    not last_text.startswith("【")
                    and not last_text.startswith("#")
                    and not last_text.startswith(">")
                    and not (last_text.startswith("*") and last_text.endswith("*"))
                )
                is_curr_body = (item["type"] == "本文")
                is_unclosed_sentence = (len(last_text) > 0 and not last_text.endswith(SENTENCE_END_CHARS))

                if is_prev_body and is_curr_body and is_unclosed_sentence and not item["is_indented"]:
                    output_lines[-1] = smart_join(output_lines[-1], item["text"])
                    continue

            if output_lines[-1] != "":
                output_lines.append("")
            output_lines.append(item["text"])
            continue

        if item["add_blank_before"] and output_lines[-1] != "":
            output_lines.append("")

        output_lines.append(item["text"])

        if output_format == "markdown" and item["type"] != "本文":
            output_lines.append("")

    return "\n".join(output_lines).strip()
class NdlOcrConverterApp:
    def __init__(self, root):
        self.root = root
        self.root.title("NDLOCR-Lite XML テキスト整形ツール（Markdown対応版）")
        self.root.geometry("940x830")
        self.target_files = []
        self._debounce_timer = None
        self._is_converting = False

        self.load_config()
        self.setup_ui()
        self.bind_auto_preview()

        self.root.update_idletasks()
        self.dnd_enabled = enable_windows_dnd(self.root, self.on_drop_paths)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def load_config(self):
        self.config = {
            "output_format": "markdown",
            "merge_blocks": True,
            "exclude_hf": True,
            "ruby_mode": "remove",
            "indent": True,
            "margin": 6.0,
            "custom_exclude": "",
            "auto_save_same_dir": True,
            "batch_individual_save": False
        }
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    self.config.update(saved)
            except Exception:
                pass

    def save_config(self):
        data = {
            "output_format": self.var_output_format.get(),
            "merge_blocks": self.var_merge_blocks.get(),
            "exclude_hf": self.var_exclude_hf.get(),
            "ruby_mode": self.var_ruby_mode.get(),
            "indent": self.var_indent.get(),
            "margin": self.var_margin.get(),
            "custom_exclude": self.var_custom_exclude.get(),
            "auto_save_same_dir": self.var_auto_save.get(),
            "batch_individual_save": self.var_batch_individual.get()
        }
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def on_close(self):
        self.save_config()
        self.root.destroy()

    def get_output_extension(self):
        return ".md" if self.var_output_format.get() == "markdown" else ".txt"

    def setup_ui(self):
        file_frame = ttk.LabelFrame(self.root, text="1. 入力XMLファイルの選択（自然順自動ソート）", padding=10)
        file_frame.pack(fill="x", padx=10, pady=5)

        btn_frame = ttk.Frame(file_frame)
        btn_frame.pack(fill="x")

        ttk.Button(btn_frame, text="XMLファイルを選択（複数可）", command=self.select_files).pack(side="left", padx=(0, 5))
        ttk.Button(btn_frame, text="フォルダ内の全XMLを選択", command=self.select_folder).pack(side="left", padx=5)
        ttk.Button(btn_frame, text="選択項目を削除", command=self.remove_selected_files).pack(side="left", padx=5)
        ttk.Button(btn_frame, text="↑ 上へ", width=6, command=lambda: self.move_selected_file(-1)).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="↓ 下へ", width=6, command=lambda: self.move_selected_file(1)).pack(side="left", padx=2)
        ttk.Button(btn_frame, text="すべてクリア", command=self.clear_files).pack(side="right")

        hint_text = (
            "※このウィンドウにXMLファイルやフォルダを直接ドラッグ＆ドロップできます"
            if IS_WINDOWS else
            "※ボタンからファイルまたはフォルダを選択してください"
        )
        ttk.Label(file_frame, text=hint_text, foreground="#0066cc" if IS_WINDOWS else "gray").pack(anchor="w", pady=(5, 3))

        list_container = ttk.Frame(file_frame)
        list_container.pack(fill="x")

        scrollbar = ttk.Scrollbar(list_container, orient="vertical")
        self.file_listbox = tk.Listbox(list_container, height=4, selectmode=tk.EXTENDED, yscrollcommand=scrollbar.set)
        scrollbar.config(command=self.file_listbox.yview)
        self.file_listbox.pack(side="left", fill="x", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.file_label = ttk.Label(file_frame, text="選択中のファイル: なし", foreground="gray")
        self.file_label.pack(anchor="w", pady=(3, 0))
        opt_frame = ttk.LabelFrame(self.root, text="2. 整形・保存オプション（変更するとプレビューに自動反映）", padding=10)
        opt_frame.pack(fill="x", padx=10, pady=5)

        fmt_frame = ttk.Frame(opt_frame)
        fmt_frame.pack(fill="x", pady=(0, 5))

        ttk.Label(fmt_frame, text="出力形式:", font=("Yu Gothic UI", 9, "bold")).pack(side="left")
        self.var_output_format = tk.StringVar(value=self.config["output_format"])
        ttk.Radiobutton(
            fmt_frame,
            text="Markdown形式 (.md) [見出し→# / キャプション→*斜体* / 注釈→>引用]",
            variable=self.var_output_format,
            value="markdown"
        ).pack(side="left", padx=(8, 15))
        ttk.Radiobutton(
            fmt_frame,
            text="プレーンテキスト (.txt)",
            variable=self.var_output_format,
            value="plain"
        ).pack(side="left")

        chk_frame1 = ttk.Frame(opt_frame)
        chk_frame1.pack(fill="x", pady=(2, 5))

        self.var_merge_blocks = tk.BooleanVar(value=self.config["merge_blocks"])
        ttk.Checkbutton(chk_frame1, text="ブロック・ページ間の文を連結する", variable=self.var_merge_blocks).pack(side="left", padx=(0, 15))

        self.var_exclude_hf = tk.BooleanVar(value=self.config["exclude_hf"])
        ttk.Checkbutton(chk_frame1, text="ヘッダー・フッター（柱・ページ番号）を除外", variable=self.var_exclude_hf).pack(side="left", padx=(0, 15))

        self.var_indent = tk.BooleanVar(value=self.config["indent"])
        ttk.Checkbutton(chk_frame1, text="段落頭に全角スペース", variable=self.var_indent).pack(side="left")

        param_frame = ttk.Frame(opt_frame)
        param_frame.pack(fill="x", pady=(3, 5))

        ttk.Label(param_frame, text="ルビ処理:").pack(side="left")
        self.var_ruby_mode = tk.StringVar(value=self.config["ruby_mode"])
        ruby_combo = ttk.Combobox(
            param_frame,
            textvariable=self.var_ruby_mode,
            values=["remove", "parens", "keep"],
            state="readonly",
            width=10
        )
        ruby_combo.pack(side="left", padx=(3, 2))
        ttk.Label(param_frame, text="(remove=除去 / parens=括弧書き / keep=残す)", foreground="gray").pack(side="left", padx=(0, 15))

        ttk.Label(param_frame, text="上下除外マージン(%):").pack(side="left")
        self.var_margin = tk.DoubleVar(value=self.config["margin"])
        margin_spin = ttk.Spinbox(param_frame, from_=0.0, to=20.0, increment=0.5, textvariable=self.var_margin, width=5)
        margin_spin.pack(side="left", padx=(5, 0))

        exclude_frame = ttk.Frame(opt_frame)
        exclude_frame.pack(fill="x", pady=(3, 5))

        ttk.Label(exclude_frame, text="追加除外ワード（カンマ区切り）:").pack(side="left")
        self.var_custom_exclude = tk.StringVar(value=self.config["custom_exclude"])
        ttk.Entry(exclude_frame, textvariable=self.var_custom_exclude).pack(side="left", padx=5, fill="x", expand=True)

        autosave_frame = ttk.Frame(opt_frame)
        autosave_frame.pack(fill="x", pady=(3, 0))

        self.var_auto_save = tk.BooleanVar(value=self.config["auto_save_same_dir"])
        ttk.Checkbutton(
            autosave_frame,
            text="変換時に自動的に入力ファイルと同じ場所へ保存する",
            variable=self.var_auto_save
        ).pack(side="left", padx=(0, 15))

        self.var_batch_individual = tk.BooleanVar(value=self.config["batch_individual_save"])
        ttk.Checkbutton(
            autosave_frame,
            text="複数ファイル時は1ファイルずつ個別出力する（オフなら先頭ファイル名で結合保存）",
            variable=self.var_batch_individual
        ).pack(side="left")

        action_frame = ttk.Frame(self.root, padding=(10, 5))
        action_frame.pack(fill="x")

        self.btn_run = ttk.Button(action_frame, text="▶ 再変換・自動保存実行", command=lambda: self.run_conversion(trigger_autosave=True))
        self.btn_run.pack(side="left", padx=(0, 8))

        ttk.Button(action_frame, text="📋 クリップボードにコピー", command=self.copy_to_clipboard).pack(side="left", padx=(0, 8))
        ttk.Button(action_frame, text="💾 別名で保存...", command=self.save_text).pack(side="left", padx=(0, 15))

        self.progress_var = tk.DoubleVar(value=0)
        self.progress_bar = ttk.Progressbar(action_frame, variable=self.progress_var, maximum=100, length=160)
        self.progress_bar.pack(side="right", padx=(5, 0))

        self.status_label = ttk.Label(action_frame, text="待機中", foreground="gray")
        self.status_label.pack(side="right", padx=5)

        preview_frame = ttk.LabelFrame(self.root, text="3. 変換結果プレビュー（直接編集もできます）", padding=10)
        preview_frame.pack(fill="both", expand=True, padx=10, pady=(5, 10))

        self.preview_text = scrolledtext.ScrolledText(preview_frame, wrap="word", font=("Yu Gothic UI", 10))
        self.preview_text.pack(fill="both", expand=True)

    def bind_auto_preview(self):
        vars_to_watch = [
            self.var_output_format,
            self.var_merge_blocks,
            self.var_exclude_hf,
            self.var_ruby_mode,
            self.var_indent,
            self.var_margin,
            self.var_custom_exclude
        ]
        for v in vars_to_watch:
            v.trace_add("write", self._schedule_preview_update)

    def _schedule_preview_update(self, *args):
        if not self.target_files:
            return
        if self._debounce_timer is not None:
            self.root.after_cancel(self._debounce_timer)
        self._debounce_timer = self.root.after(350, lambda: self.run_conversion(trigger_autosave=False))

    def refresh_file_list(self):
        self.file_listbox.delete(0, tk.END)
        for f in self.target_files:
            self.file_listbox.insert(tk.END, f"{os.path.basename(f)}   ({os.path.dirname(f)})")

        count = len(self.target_files)
        if count == 0:
            self.file_label.config(text="選択中のファイル: なし", foreground="gray")
        elif count == 1:
            self.file_label.config(text=f"選択中のファイル: {os.path.basename(self.target_files[0])}", foreground="black")
        else:
            first_name = os.path.basename(self.target_files[0])
            last_name = os.path.basename(self.target_files[-1])
            self.file_label.config(text=f"選択中のファイル: {count}件 （{first_name} 〜 {last_name}）", foreground="black")
    def on_drop_paths(self, raw_paths):
        collected_xmls = []
        for p in raw_paths:
            if os.path.isdir(p):
                for f in os.listdir(p):
                    if f.lower().endswith(".xml"):
                        collected_xmls.append(os.path.join(p, f))
            elif os.path.isfile(p) and p.lower().endswith(".xml"):
                collected_xmls.append(p)

        if not collected_xmls:
            messagebox.showwarning("警告", "ドロップされた中にXMLファイルが見つかりませんでした。")
            return

        self.target_files = sorted(list(set(collected_xmls)), key=natural_sort_key)
        self.refresh_file_list()
        self.run_conversion(trigger_autosave=True)

    def select_files(self):
        files = filedialog.askopenfilenames(
            title="NDLOCRのXMLファイルを選択",
            filetypes=[("XMLファイル", "*.xml"), ("すべてのファイル", "*.*")]
        )
        if files:
            self.target_files = sorted(list(files), key=natural_sort_key)
            self.refresh_file_list()
            self.run_conversion(trigger_autosave=True)

    def select_folder(self):
        folder = filedialog.askdirectory(title="XMLファイルが入ったフォルダを選択")
        if folder:
            files = sorted([
                os.path.join(folder, f) for f in os.listdir(folder)
                if f.lower().endswith(".xml")
            ], key=natural_sort_key)
            if not files:
                messagebox.showwarning("警告", "選択したフォルダ内にXMLファイルが見つかりませんでした。")
                return
            self.target_files = files
            self.refresh_file_list()
            self.run_conversion(trigger_autosave=True)

    def remove_selected_files(self):
        selected = list(self.file_listbox.curselection())
        if not selected:
            return
        for idx in reversed(selected):
            del self.target_files[idx]
        self.refresh_file_list()
        if self.target_files:
            self.run_conversion(trigger_autosave=False)
        else:
            self.preview_text.delete("1.0", tk.END)
            self.status_label.config(text="待機中", foreground="gray")

    def move_selected_file(self, direction):
        selected = list(self.file_listbox.curselection())
        if len(selected) != 1:
            return
        idx = selected[0]
        new_idx = idx + direction
        if 0 <= new_idx < len(self.target_files):
            self.target_files[idx], self.target_files[new_idx] = self.target_files[new_idx], self.target_files[idx]
            self.refresh_file_list()
            self.file_listbox.selection_set(new_idx)
            self.run_conversion(trigger_autosave=False)

    def clear_files(self):
        self.target_files = []
        self.refresh_file_list()
        self.preview_text.delete("1.0", tk.END)
        self.progress_var.set(0)
        self.status_label.config(text="待機中", foreground="gray")

    def run_conversion(self, trigger_autosave=True):
        if not self.target_files:
            messagebox.showwarning("警告", "先にXMLファイルまたはフォルダを選択してください。")
            return
        if self._is_converting:
            return

        self._is_converting = True
        self.btn_run.config(state="disabled")
        self.status_label.config(text="変換処理中...", foreground="#0066cc")
        self.progress_var.set(0)

        try:
            margin_ratio = float(self.var_margin.get()) / 100.0
        except Exception:
            margin_ratio = 0.06

        params = {
            "files": list(self.target_files),
            "output_format": self.var_output_format.get(),
            "output_ext": self.get_output_extension(),
            "exclude_hf": self.var_exclude_hf.get(),
            "ruby_mode": self.var_ruby_mode.get(),
            "margin_ratio": margin_ratio,
            "custom_words": [w.strip() for w in self.var_custom_exclude.get().split(",") if w.strip()],
            "indent_char": "　" if self.var_indent.get() else "",
            "merge_blocks": self.var_merge_blocks.get(),
            "auto_save": trigger_autosave and self.var_auto_save.get(),
            "batch_individual": self.var_batch_individual.get()
        }

        thread = threading.Thread(target=self._worker_convert, args=(params,), daemon=True)
        thread.start()

    def _worker_convert(self, params):
        files = params["files"]
        total = len(files)
        all_items = []
        saved_paths = []
        ext = params["output_ext"]

        try:
            for idx, xml_path in enumerate(files):
                items = extract_paragraphs_from_xml(
                    xml_path,
                    exclude_hf=params["exclude_hf"],
                    ruby_mode=params["ruby_mode"],
                    margin_ratio=params["margin_ratio"],
                    custom_excludes=params["custom_words"],
                    indent_char=params["indent_char"],
                    output_format=params["output_format"]
                )
                all_items.extend(items)

                if params["auto_save"] and params["batch_individual"]:
                    single_text = merge_and_format_items(
                        items,
                        merge_blocks=params["merge_blocks"],
                        output_format=params["output_format"]
                    )
                    out_path = os.path.splitext(xml_path)[0] + ext
                    with open(out_path, "w", encoding="utf-8") as f:
                        f.write(single_text)
                    saved_paths.append(out_path)

                progress = ((idx + 1) / total) * 100
                self.root.after(0, lambda p=progress: self.progress_var.set(p))

            result_text = merge_and_format_items(
                all_items,
                merge_blocks=params["merge_blocks"],
                output_format=params["output_format"]
            )

            if params["auto_save"] and not params["batch_individual"]:
                first_xml = files[0]
                out_path = os.path.splitext(first_xml)[0] + ext
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(result_text)
                saved_paths.append(out_path)

            self.root.after(0, lambda: self._on_convert_done(result_text, saved_paths, None))

        except Exception as e:
            self.root.after(0, lambda err=e: self._on_convert_done("", [], err))

    def _on_convert_done(self, result_text, saved_paths, error):
        self._is_converting = False
        self.btn_run.config(state="normal")

        if error is not None:
            self.status_label.config(text="エラー発生", foreground="red")
            messagebox.showerror("エラー", f"変換中にエラーが発生しました:\n{error}")
            return

        self.preview_text.delete("1.0", tk.END)
        self.preview_text.insert("1.0", result_text)

        if saved_paths:
            if len(saved_paths) == 1:
                self.status_label.config(text=f"自動保存完了: {os.path.basename(saved_paths[0])}", foreground="green")
            else:
                self.status_label.config(text=f"自動保存完了: {len(saved_paths)}件を出力", foreground="green")
        else:
            self.status_label.config(text="変換完了", foreground="green")

    def copy_to_clipboard(self):
        content = self.preview_text.get("1.0", tk.END).strip()
        if not content:
            messagebox.showwarning("警告", "コピーするテキストがありません。")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(content)
        self.status_label.config(text="クリップボードにコピーしました", foreground="#0066cc")

    def save_text(self):
        content = self.preview_text.get("1.0", tk.END).strip()
        if not content:
            messagebox.showwarning("警告", "保存するテキストがありません。先に変換を実行してください。")
            return

        ext = self.get_output_extension()
        initial_dir = ""
        default_name = f"output{ext}"
        if self.target_files:
            initial_dir = os.path.dirname(self.target_files[0])
            base = os.path.splitext(os.path.basename(self.target_files[0]))[0]
            default_name = f"{base}{ext}"

        filetypes = (
            [("Markdownファイル", "*.md"), ("テキストファイル", "*.txt"), ("すべてのファイル", "*.*")]
            if ext == ".md" else
            [("テキストファイル", "*.txt"), ("Markdownファイル", "*.md"), ("すべてのファイル", "*.*")]
        )

        save_path = filedialog.asksaveasfilename(
            title="ファイルを保存",
            initialdir=initial_dir,
            initialfile=default_name,
            defaultextension=ext,
            filetypes=filetypes
        )
        if save_path:
            with open(save_path, "w", encoding="utf-8") as f:
                f.write(content)
            self.status_label.config(text=f"保存完了: {os.path.basename(save_path)}", foreground="green")
            messagebox.showinfo("完了", f"保存しました:\n{save_path}")


if __name__ == "__main__":
    root = tk.Tk()
    app = NdlOcrConverterApp(root)
    root.mainloop()
