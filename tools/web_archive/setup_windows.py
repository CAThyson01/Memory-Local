"""Windows setup and packaged Chrome native messaging entry point."""
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import locale
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
import time

FROZEN = getattr(sys, "frozen", False)
SOURCE = Path(sys._MEIPASS) if FROZEN else Path(__file__).resolve().parents[2]
if __name__ == "__main__" and not FROZEN:
    sys.path.insert(0, str(SOURCE))

from memory import exchange
from tools.web_archive.host import serve
from tools.web_archive.prepare import launcher_bytes, prepare
from tools.web_archive.register import register

EXT = Path("tools/web_archive/extension")
MANIFEST = "org.memory.archive.json"
TOOL_NAMES = {"codex": "Codex", "claude": "Claude Code", "antigravity": "Antigravity", "opencode": "OpenCode"}
GITHUB_REPO = "CAThyson01/Memory-Local"
MODEL_FILES = (
    "embedding/encoder.onnx",
    "embedding/tokenizer.json",
    "relevance/reranker.onnx",
    "relevance/tokenizer.json",
)
_VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:(a|b|rc|post)(\d+))?$", re.IGNORECASE)
_STAGE_RANK = {"a": 0, "b": 1, "rc": 2, None: 3, "post": 4}


def has_valid_models(folder):
    """Return True if folder contains all four required local ONNX model files."""
    if not folder:
        return False
    base = Path(folder)
    if base.is_symlink() or not base.is_dir():
        return False
    for rel in MODEL_FILES:
        asset = base / rel
        if asset.is_symlink() or not asset.is_file() or asset.stat().st_size <= 0:
            return False
    return True


def _source_has_models():
    return FROZEN and has_valid_models(SOURCE / "models")


def _source_has_onnx_runtime():
    if not FROZEN:
        return False
    if _source_has_models():
        return True
    return (SOURCE / "onnxruntime").is_dir() or any(SOURCE.glob("onnxruntime*"))


def _copy_or_link_models(src_dir, dst_dir):
    """Preserve existing ONNX model weights via NTFS hardlinks when possible, else copy."""
    src_base = Path(src_dir).resolve(strict=True)
    dst_base = Path(dst_dir)
    for rel in MODEL_FILES:
        src = src_base / rel
        dst = dst_base / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            dst.unlink()
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy2(src, dst)


def parse_version(text):
    """Parse PEP-440-like release tags (e.g. v0.5.0a15, 0.5.0) into a comparable tuple."""
    match = _VERSION_RE.match(str(text or "").strip())
    if not match:
        return (0, 0, 0, -1, 0)
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    patch = int(match.group(3) or 0)
    stage = match.group(4).lower() if match.group(4) else None
    stage_num = int(match.group(5) or 0)
    return (major, minor, patch, _STAGE_RANK[stage], stage_num)


def is_newer_version(candidate, current):
    return parse_version(candidate) > parse_version(current)


def read_installed_version(root):
    """Read the installed Memory version from app/version.txt or Windows Uninstall registry."""
    root = Path(root).expanduser().resolve()
    vfile = root / "app/version.txt"
    if vfile.is_file() and not vfile.is_symlink():
        try:
            val = vfile.read_text(encoding="ascii").strip()
            if val:
                return val
        except OSError:
            pass
    if os.name == "nt" and "MEMORY_HOME" not in os.environ:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Uninstall\MemoryDesktop") as key:
                loc = winreg.QueryValueEx(key, "InstallLocation")[0]
                ver = winreg.QueryValueEx(key, "DisplayVersion")[0]
                if loc and ver and _same_path(Path(loc).resolve(), root):
                    return str(ver).strip()
        except OSError:
            pass
    return None


def is_existing_install(root):
    """Only an active install may be updated without fresh setup consent."""
    root = Path(root).expanduser().resolve()
    return (
        (root / ".memory-desktop").is_file()
        and (root / "app").is_dir()
        and (root / "data/permit.json").is_file()
    )


def extension_path(root):
    return root / "app" / ("_internal" if FROZEN else "") / EXT


def extension_id(path):
    # Chrome derives the ID of unpacked extensions from the absolute Windows path.
    name = str(path.resolve())
    digest = sha256((name[0].upper() + name[1:]).encode("utf-16le")).hexdigest()
    return digest[:32].translate(str.maketrans("0123456789abcdef", "abcdefghijklmnop"))


def copy_app(dest):
    if FROZEN:
        dest.mkdir()
        exe_dir = Path(sys.executable).parent
        shutil.copy2(sys.executable, dest / "Memory.exe")
        for filename in ("MemoryGUI.exe", "LICENSE", "PRIVACY.md"):
            if (exe_dir / filename).is_file():
                shutil.copy2(exe_dir / filename, dest / filename)
        shutil.copytree(exe_dir / "_internal", dest / "_internal")
        return
    for folder in ("memory", "tools/web_archive", "tools/prompt_recall", "tools/session_start"):
        (dest / folder).mkdir(parents=True)
        for module in (SOURCE / folder).glob("*.py"):
            if "smoke" not in module.name:
                shutil.copy2(module, dest / folder)
    opencode_js = SOURCE / "memory/opencode.js"
    if opencode_js.is_file():
        shutil.copy2(opencode_js, dest / "memory/opencode.js")
    ico = SOURCE / "tools/web_archive/memory.ico"
    if ico.is_file():
        shutil.copy2(ico, dest / "tools/web_archive/memory.ico")
    shutil.copytree(SOURCE / EXT, dest / EXT)


_VALID_UI_LANGS = ("auto", "zh-CN", "en")
_ACTIVE_UI_LANG = None


def _normalize_ui_lang(value):
    val = str(value or "").strip()
    low = val.lower()
    if low == "en" or low.startswith("en-"):
        return "en"
    if low.startswith(("zh", "chinese")):
        return "zh-CN"
    if low == "auto":
        return "auto"
    return None


def read_ui_language(root=None):
    """Return persisted UI language preference ('auto', 'zh-CN', or 'en')."""
    env_lang = _normalize_ui_lang(os.environ.get("MEMORY_LANG"))
    if env_lang in ("zh-CN", "en"):
        return env_lang
    if root is not None:
        try:
            lang_file = Path(root).expanduser().resolve() / "data/ui-language"
            if lang_file.is_file() and not lang_file.is_symlink():
                saved = _normalize_ui_lang(lang_file.read_text(encoding="utf8"))
                if saved in ("zh-CN", "en"):
                    return saved
        except OSError:
            pass
    return "auto"


def save_ui_language(root, lang):
    """Persist UI language ('zh-CN', 'en', or remove file for 'auto') inside root/data."""
    norm = _normalize_ui_lang(lang)
    if norm not in _VALID_UI_LANGS:
        raise ValueError("Unsupported UI language")
    if root is None:
        return False
    data_dir = Path(root).expanduser().resolve() / "data"
    if data_dir.is_symlink() or not data_dir.is_dir():
        return False
    lang_file = data_dir / "ui-language"
    if lang_file.is_symlink():
        return False
    try:
        if norm == "auto":
            lang_file.unlink(missing_ok=True)
        else:
            lang_file.write_text(norm, encoding="utf8")
        return True
    except OSError:
        return False


def _system_is_chinese():
    if os.name == "nt":
        try:
            import ctypes
            lang_id = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            if isinstance(lang_id, int) and lang_id > 0:
                return (lang_id & 0x3FF) == 0x04
        except Exception:
            pass
    return (locale.getlocale()[0] or "").lower().startswith(("zh", "chinese"))


def _is_chinese():
    env_lang = _normalize_ui_lang(os.environ.get("MEMORY_LANG"))
    if env_lang in ("zh-CN", "en"):
        return env_lang == "zh-CN"
    return _system_is_chinese()


def _resolve_chinese(root=None, lang=None):
    override = _normalize_ui_lang(lang)
    if override in ("zh-CN", "en"):
        return override == "zh-CN"
    if override == "auto":
        env_lang = _normalize_ui_lang(os.environ.get("MEMORY_LANG"))
        if env_lang in ("zh-CN", "en"):
            return env_lang == "zh-CN"
        return _system_is_chinese()
    saved = read_ui_language(root)
    if saved in ("zh-CN", "en"):
        return saved == "zh-CN"
    return _is_chinese()


def _msg(zh, en):
    if _ACTIVE_UI_LANG in ("zh-CN", "en"):
        return zh if _ACTIVE_UI_LANG == "zh-CN" else en
    return zh if _is_chinese() else en


@contextmanager
def _use_ui_lang(chinese):
    global _ACTIVE_UI_LANG
    prev = _ACTIVE_UI_LANG
    _ACTIVE_UI_LANG = "zh-CN" if chinese else "en"
    try:
        yield
    finally:
        _ACTIVE_UI_LANG = prev


def _should_auto_run_update(auto_update, had_models, can_keep_models):
    return bool(auto_update and not (had_models and not can_keep_models))


def _make_lang_picker(parent, pref, chinese, on_change):
    from tkinter import ttk
    choices = ("auto", "zh-CN", "en")
    labels = ("跟随系统" if chinese else "Auto", "中文", "English")
    picker = ttk.Combobox(parent, state="readonly", width=9, values=labels)
    idx = choices.index(pref) if pref in choices else 0
    picker.current(idx)
    picker.bind("<MouseWheel>", lambda _e: "break")

    def selected(_event):
        pos = picker.current()
        if 0 <= pos < len(choices):
            next_lang = choices[pos]
            if next_lang != pref:
                on_change(next_lang)

    picker.bind("<<ComboboxSelected>>", selected)
    return picker


def _launch_installed_dashboard(target_root, *, initial_status="", lang=None):
    """Launch the installed Memory.exe Control Center detached so a temp installer can exit and clean up."""
    target_root = Path(target_root).expanduser().resolve()
    exe = target_root / "app/Memory.exe"
    if FROZEN and exe.is_file() and not _same_path(Path(sys.executable).resolve().parent, exe.parent):
        cmd = [str(exe), "--open", str(target_root)]
        if initial_status:
            cmd.extend(["--status", initial_status])
        if lang in ("zh-CN", "en"):
            cmd.extend(["--lang", lang])
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        subprocess.Popen(
            cmd,
            cwd=str(exe.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
        return True
    dashboard(target_root, initial_status=initial_status, lang=lang)
    return False


def _same_path(left, right):
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _stop_installed_processes(app_dir):
    """Stop only background processes whose executable lives inside this app directory."""
    if os.name != "nt":
        return 0
    try:
        target = Path(app_dir).resolve(strict=True)
    except OSError:
        return 0
    executables = {"memory.exe", "memorygui.exe"}
    if not any((target / name).is_file() for name in executables):
        return 0
    import ctypes as ct
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_TERMINATE = 0x0001
    SYNCHRONIZE = 0x00100000

    class PROCESSENTRY32W(ct.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ct.c_void_p),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    k32 = ct.windll.kernel32
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == wintypes.HANDLE(-1).value:
        return 0
    stopped = 0
    self_pid = os.getpid()
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ct.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ct.byref(entry))
        while ok:
            pid = entry.th32ProcessID
            if pid and pid != self_pid and entry.szExeFile.lower() in executables:
                h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_TERMINATE | SYNCHRONIZE, False, pid)
                if h:
                    try:
                        buf = ct.create_unicode_buffer(32768)
                        size = wintypes.DWORD(len(buf))
                        if k32.QueryFullProcessImageNameW(h, 0, buf, ct.byref(size)):
                            try:
                                proc_path = Path(buf.value).resolve()
                                if _same_path(proc_path.parent, target) and proc_path.name.lower() in executables:
                                    if k32.TerminateProcess(h, 0):
                                        k32.WaitForSingleObject(h, 3000)
                                        stopped += 1
                            except (OSError, ValueError):
                                pass
                    finally:
                        k32.CloseHandle(h)
            ok = k32.Process32NextW(snap, ct.byref(entry))
    finally:
        k32.CloseHandle(snap)
    if stopped:
        time.sleep(0.25)
    return stopped


def _start_menu_dir():
    if os.name == "nt" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs"
    return None


def create_start_menu_shortcut(root):
    """Create a Windows Start Menu shortcut pointing to the installed Memory Control Center."""
    if os.name != "nt" or "MEMORY_HOME" in os.environ:
        return None
    menu = _start_menu_dir()
    if menu is None:
        return None
    return create_desktop_shortcut(root, desktop=menu)


def remove_start_menu_shortcut(root):
    if os.name != "nt" or "MEMORY_HOME" in os.environ:
        return False
    menu = _start_menu_dir()
    return remove_desktop_shortcut(root, desktop=menu) if menu else False


def _register_windows_uninstall(root):
    """Register per-user Windows Installed Apps entry so Memory appears in Settings."""
    if os.name != "nt" or "MEMORY_HOME" in os.environ:
        return
    resolved = Path(root).resolve()
    exe = resolved / "app/Memory.exe"
    if not exe.is_file():
        return
    gui = resolved / "app/MemoryGUI.exe"
    uninstall_exe = gui if gui.is_file() else exe
    import winreg
    from memory import __version__
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\MemoryDesktop"
    icon = _shortcut_icon(resolved)
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "Memory")
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, __version__)
            winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, "Memory")
            winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(resolved))
            winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'"{uninstall_exe}" --uninstall')
            if icon:
                winreg.SetValueEx(key, "DisplayIcon", 0, winreg.REG_SZ, str(icon))
            winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)
    except OSError:
        pass


def _remove_windows_uninstall(root):
    if os.name != "nt" or "MEMORY_HOME" in os.environ:
        return
    import winreg
    try:
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\MemoryDesktop"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            location = winreg.QueryValueEx(key, "InstallLocation")[0]
            if not isinstance(location, str) or not _same_path(Path(location).resolve(), root):
                return
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
    except OSError:
        pass


def _rename_retry(src, dst):
    for delay in (0.05, 0.1, 0.2, 0.35, 0.5):
        try:
            src.rename(dst)
            return
        except PermissionError:
            time.sleep(delay)
    src.rename(dst)


def owned(root, *, create=False):
    marker = root / ".memory-desktop"
    if create:
        root.mkdir(parents=True, exist_ok=True)
        if not any(root.iterdir()):
            marker.write_text("MemoryDesktop/1", encoding="ascii")
    if (root.is_symlink() or not _same_path(root, root.resolve())
            or marker.is_symlink() or not marker.is_file() or marker.read_bytes() != b"MemoryDesktop/1"
            or any(p.is_symlink() or not _same_path(p, p.resolve()) for p in (root / "app", root / "data"))):
        raise ValueError(_msg("未找到向导创建的独立目录，拒绝更改。",
                              "Refusing to modify a folder not created by Memory setup."))


def _verify_database(db_path):
    if not db_path.is_file():
        raise ValueError(_msg("未找到现有资料库 personal.db。请先放回备份，或选择重建空白资料库。",
                              "Existing personal.db is missing. Restore your backup or choose to create a fresh archive."))
    try:
        with closing(sqlite3.connect(db_path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            check = db.execute("PRAGMA quick_check").fetchone()
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not check or check[0] != "ok" or not {"conversations", "messages"} <= tables:
                raise ValueError(_msg("现有资料库 personal.db 损坏或结构异常，请先恢复备份。",
                                      "Existing personal.db failed integrity checks. Restore your backup first."))
    except sqlite3.Error as exc:
        raise ValueError(_msg("现有资料库 personal.db 无法读取或已损坏，请先恢复备份。",
                              "Existing personal.db cannot be read or is corrupted. Restore your backup first.")) from exc


def active_coding_connections():
    """Inspect active global and workspace coding grants without changing files."""
    base = exchange.home() / "coding"
    global_clients = []
    workspaces = 0
    if not base.is_dir():
        return dict(global_clients=global_clients, workspaces=workspaces)
    for path in sorted(base.glob("grant-*.json")):
        name = path.name.removeprefix("grant-").removesuffix(".json")
        if not exchange.CLIENT_ID.fullmatch(name):
            continue
        try:
            data = json.loads(path.read_bytes())
            if isinstance(data, dict) and not data.get("disabled"):
                global_clients.append(name)
        except (OSError, ValueError):
            continue
    for root in base.glob("*"):
        if not re.fullmatch("[0-9a-f]{64}", root.name) or not root.is_dir():
            continue
        active = False
        for path in root.glob("grant-*.json"):
            try:
                data = json.loads(path.read_bytes())
                if isinstance(data, dict) and not data.get("disabled"):
                    active = True
                    break
            except (OSError, ValueError):
                continue
        if active:
            workspaces += 1
    return dict(global_clients=global_clients, workspaces=workspaces)


def disconnect_all_coding():
    """Revoke all active global and per-workspace coding grants while preserving archives."""
    base = exchange.home() / "coding"
    revoked_global = 0
    revoked_workspace = 0
    if not base.is_dir():
        return dict(global_revoked=0, workspace_revoked=0)
    failures = 0
    for path in base.glob("grant-*.json"):
        name = path.name.removeprefix("grant-").removesuffix(".json")
        if not exchange.CLIENT_ID.fullmatch(name):
            continue
        try:
            path.unlink()
            revoked_global += 1
        except OSError:
            failures += 1
    for root in base.glob("*"):
        if (not re.fullmatch("[0-9a-f]{64}", root.name) or not root.is_dir()
                or not _same_path(root, root.resolve())):
            continue
        for path in root.glob("grant-*.json"):
            name = path.name.removeprefix("grant-").removesuffix(".json")
            if not exchange.CLIENT_ID.fullmatch(name):
                continue
            try:
                data = json.loads(path.read_bytes())
                if isinstance(data, dict) and not data.get("disabled"):
                    if path.is_symlink():
                        raise ValueError("Linked grant")
                    exchange.write_grant(path, {"disabled": True})
                    revoked_workspace += 1
            except (OSError, ValueError):
                failures += 1
    if failures:
        raise OSError(_msg(f"仍有 {failures} 项编程授权无法撤销。请关闭编程工具后重试，部分连接可能仍在工作。",
                           f"Could not revoke {failures} coding grants. Close your tools and retry. Some connections may still be active."))
    return dict(global_revoked=revoked_global, workspace_revoked=revoked_workspace)


def desktop_dir():
    """Resolve the active Windows Desktop folder (including OneDrive-redirected Desktops)."""
    if os.name == "nt":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            if ctypes.windll.shell32.SHGetFolderPathW(0, 0x0010, 0, 0, buf) == 0 and buf.value:
                return Path(buf.value)
        except Exception:
            pass
    return Path.home() / "Desktop"


def _shortcut_icon(root):
    for candidate in (
        root / "app/_internal/tools/web_archive/memory.ico",
        root / "app/tools/web_archive/memory.ico",
        SOURCE / "tools/web_archive/memory.ico",
    ):
        if candidate.is_file():
            return candidate
    return None


def _shell_link(lnk, *, target=None, args="", workdir=None, icon=None):
    """Read or write Unicode paths directly, independent of the Windows code page."""
    import ctypes as ct
    from uuid import UUID

    # IShellLinkW (ShObjIdl_core.h) and IPersistFile (ObjIdl.h). The ctypes
    # COM prototype takes the interface pointer as its implicit first argument.
    ptr, text, integer = ct.c_void_p, ct.c_wchar_p, ct.c_int
    link, file = ptr(), ptr()

    def check(hr):
        if hr < 0:
            raise ct.WinError(hr)

    def call(obj, slot, name, types, *values):
        check(ct.WINFUNCTYPE(ct.c_long, *types)(slot, name)(obj, *values))

    ole = ct.windll.ole32
    init = ole.CoInitializeEx(None, 2)
    if init != -2147417850:  # RPC_E_CHANGED_MODE means this thread already has a COM apartment.
        check(init)
    try:
        clsid = UUID("00021401-0000-0000-c000-000000000046").bytes_le
        shell_link_w = UUID("000214f9-0000-0000-c000-000000000046").bytes_le
        persist_file = UUID("0000010b-0000-0000-c000-000000000046").bytes_le
        check(ole.CoCreateInstance(clsid, None, 1, shell_link_w, ct.byref(link)))
        call(link, 0, "QueryInterface", (ptr, ptr), persist_file, ct.byref(file))
        if target is None:
            call(file, 5, "Load", (text, integer), str(lnk), 0)
            path = ct.create_unicode_buffer(32768)
            call(link, 3, "GetPath", (text, integer, ptr, integer), path, len(path), None, 4)
            return path.value
        call(link, 20, "SetPath", (text,), str(target))
        call(link, 11, "SetArguments", (text,), args)
        call(link, 9, "SetWorkingDirectory", (text,), str(workdir))
        call(link, 7, "SetDescription", (text,), "Memory · Local AI Memory")
        if icon:
            call(link, 17, "SetIconLocation", (text, integer), str(icon), 0)
        call(file, 6, "Save", (text, integer), str(lnk), 1)
    finally:
        for obj in (file, link):
            if obj:
                ct.WINFUNCTYPE(ct.c_ulong)(2, "Release")(obj)
        if init >= 0:
            ole.CoUninitialize()


def _owns_shortcut(lnk, root):
    if lnk.is_symlink() or not lnk.is_file():
        return False
    target = os.path.normcase(_shell_link(lnk))
    return target in {os.path.normcase(root / part) for part in ("app/MemoryGUI.exe", "app/Memory.exe", "data/open-app.cmd")}


def create_desktop_shortcut(root, *, desktop=None):
    """Create a Windows Desktop shortcut (Memory.lnk) that opens the Memory Desktop Control Center."""
    if os.name != "nt":
        return None
    root = Path(root).expanduser().resolve()
    desk = Path(desktop).expanduser().resolve() if desktop else desktop_dir()
    desk.mkdir(parents=True, exist_ok=True)
    lnk = desk / "Memory.lnk"
    if lnk.is_symlink() or (lnk.exists() and not _owns_shortcut(lnk, root)):
        raise FileExistsError(_msg("桌面上已有其他程序的 Memory 快捷方式。", "Another Memory shortcut already exists."))
    gui = root / "app/MemoryGUI.exe"
    exe = root / "app/Memory.exe"
    if gui.is_file():
        target = gui
        args = "--open"
        workdir = gui.parent
    elif exe.is_file():
        target = exe
        args = "--open"
        workdir = exe.parent
    else:
        script = root / "app/tools/web_archive/setup_windows.py"
        if not script.is_file():
            script = Path(__file__).resolve()
        py = Path(sys.executable).resolve()
        pyw = py.with_name("pythonw.exe")
        runner = pyw if pyw.is_file() else py
        launcher = root / "data/open-app.cmd"
        launcher.parent.mkdir(parents=True, exist_ok=True)
        cmd_text = (
            f'@echo off\r\nchcp 65001 >nul\r\nsetlocal DisableDelayedExpansion\r\n'
            f'start "" /b "{runner}" -X utf8 -I -B "{script}" --open "{root}"\r\n'
        )
        launcher.write_bytes(cmd_text.encode("utf-8"))
        target = launcher
        args = ""
        workdir = root / "app" if (root / "app").is_dir() else root
    _shell_link(lnk, target=target, args=args, workdir=workdir, icon=_shortcut_icon(root))
    return lnk


def remove_desktop_shortcut(root, *, desktop=None):
    """Remove Desktop Memory.lnk only if it points inside this Memory installation."""
    if os.name != "nt":
        return False
    try:
        root = Path(root).expanduser().resolve()
        desk = Path(desktop).expanduser().resolve() if desktop else desktop_dir()
        lnk = desk / "Memory.lnk"
        if _owns_shortcut(lnk, root):
            lnk.unlink(missing_ok=True)
            return True
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return False


@contextmanager
def _install_stage(root):
    """Do not let automatic temp cleanup erase a backup Windows could not restore."""
    stage = Path(mkdtemp(prefix=".memory-setup-", dir=root))
    try:
        yield stage
    except BaseException as exc:
        if any(stage.glob("old-*")):
            raise OSError(_msg(f"未能完全恢复旧文件，备份保留在 {stage}",
                               f"Could not restore all previous files. Backups retained at {stage}")) from exc
        shutil.rmtree(stage)
        raise
    else:
        shutil.rmtree(stage)


def install(root, email, auto_profile, targets, *, semantic=False, repair=False, connect_coding=(),
            desktop_shortcut=False, configure_clients_home=None, sync_coding_history=True,
            issues=None, _previous_root=None):
    owned(root, create=True)
    data = root / "data"
    app = root / "app"
    old_data = _previous_root / "data" if _previous_root else None
    existing = old_data or data
    if FROZEN and Path(sys.executable).parent == app:
        raise ValueError(_msg("请从解压的安装包运行向导。", "Run setup from the extracted installer folder."))
    clean_email = (email or "").strip() or None
    effective_auto = bool(auto_profile and clean_email)
    effective_targets = [t for t in targets if t != "gemini" or clean_email]
    with _install_stage(root) as stage:
        new = stage / "data"
        manifest = prepare(new, extension_id(extension_path(root)), "home", "personal",
                           continuous=True, gemini_email=clean_email, profile_to=effective_targets,
                           auto_profile=effective_auto, manage=True)
        policy = json.loads((new / "permit.json").read_bytes())
        recreate_db = False
        prev_policy = {}
        was_existing = data.exists() and (data / "personal.db").is_file()
        if existing.exists():
            previous = existing / "permit.json"
            if not previous.exists():
                previous = existing / "disabled.json"
            prev_policy = json.loads(previous.read_bytes()) if previous.exists() else {}
            if not isinstance(prev_policy, dict):
                raise ValueError(_msg("原安装的账号设置无效。", "Invalid existing account settings."))
            prev_digest = prev_policy.get("gemini_digest")
            if not previous.exists() and not old_data:
                raise ValueError(_msg("未找到旧版绑定配置，请先恢复备份。", "Missing account settings. Restore your backup first."))
            new_digest = policy.get("gemini_digest")
            if prev_digest and new_digest and prev_digest != new_digest:
                raise ValueError(_msg("此资料库已绑定其他账号。请使用原账号，或先备份并移走旧资料库。",
                                      "This archive is bound to a different account. Use the original account or move the old archive first."))
            if prev_digest and not new_digest:
                policy["gemini_digest"] = prev_digest
                if auto_profile:
                    policy["auto_profile"] = True
                if "gemini" in targets and "gemini" not in policy.get("profile_to", []):
                    policy.setdefault("profile_to", []).append("gemini")
            prev_req = prev_policy.get("require_binding")
            if isinstance(prev_req, list):
                merged_req = sorted(
                    set(policy.get("require_binding") or ())
                    | {site for site in prev_req if site in ("chatgpt", "gemini")}
                )
                if merged_req:
                    policy["require_binding"] = merged_req
            db_path = existing / "personal.db"
            if db_path.exists():
                _verify_database(db_path)
            elif repair and not old_data:
                if any(existing.glob("personal.db-*")):
                    raise ValueError(_msg("资料库仍有待恢复的辅助文件，请先从备份恢复。",
                                          "Database sidecars still exist. Restore the archive from a backup."))
                recreate_db = True
            else:
                _verify_database(db_path)
        if not policy.get("gemini_digest"):
            policy["pending_gemini"] = {"auto_profile": bool(auto_profile), "share": "gemini" in targets}
        existing_models = None
        for cand_root in (_previous_root, root):
            if cand_root is not None:
                cand = Path(cand_root) / "app/_internal/models"
                if has_valid_models(cand):
                    existing_models = cand
                    break
        # Even a Lite refresh must not discard the user's local model files.
        reuse_existing_models = existing_models is not None and not _source_has_models()
        if semantic:
            if _source_has_models():
                policy["models"] = str(app / "_internal/models")
            elif _source_has_onnx_runtime() and existing_models is not None:
                policy["models"] = str(app / "_internal/models")
            else:
                raise ValueError(_msg("缺少本机语义模型。", "Local semantic models are missing."))
        policy["database"] = str(data / "personal.db")
        (new / "permit.json").write_text(json.dumps(policy, indent=2), encoding="utf8")
        config = json.loads(manifest.read_bytes())
        config["path"] = str(data / "launch.cmd")
        manifest.write_text(json.dumps(config, indent=2), encoding="utf8")
        (new / "launch.cmd").write_bytes(launcher_bytes(data / "permit.json", desktop=True))
        copy_app(stage / "app")
        if reuse_existing_models:
            _copy_or_link_models(existing_models, stage / "app/_internal/models")
        from memory import __version__
        (stage / "app/version.txt").write_text(__version__, encoding="ascii")
        # Never replace an existing database or its SQLite sidecars.
        items = [Path("app")]
        if data.exists():
            items.extend(Path("data") / name for name in ("launch.cmd", MANIFEST, "permit.json"))
            if recreate_db:
                items.append(Path("data/personal.db"))
        else:
            items.append(Path("data"))
        replaced = []
        suspended = False
        try:
            if old_data and old_data.is_dir():
                # The old host stays active until all validation and application
                # copying succeed. Freeze new writes only for the final backup.
                if (old_data / "permit.json").exists():
                    _rename_retry(old_data / "permit.json", old_data / "disabled.json")
                    suspended = True
                old_db = old_data / "personal.db"
                with closing(sqlite3.connect(old_db.as_uri() + "?mode=ro", uri=True)) as src:
                    with closing(sqlite3.connect(new / "personal.db")) as dst:
                        src.backup(dst)
                _verify_database(new / "personal.db")
                for name in ("chatgpt.sha256", "sharing-group", "sharing-group.previous", "ui-language"):
                    if (old_data / name).is_file():
                        shutil.copy2(old_data / name, new / name)
            if (root / "app").exists():
                _stop_installed_processes(root / "app")
            for rel in items:
                current = root / rel
                old = stage / ("old-" + rel.name)
                if current.exists():
                    _rename_retry(current, old)
                replaced.append((current, old))
                _rename_retry(stage / rel, current)
            if old_data:
                register(data, desktop=True, replace_from=old_data)
            else:
                register(data, desktop=True)
        except Exception:
            restore_error = None
            for current, old in reversed(replaced):
                try:
                    if current.exists():
                        _rename_retry(current, stage / ("failed-" + current.name))
                    if old.exists():
                        _rename_retry(old, current)
                except OSError as exc:
                    restore_error = exc
            if suspended:
                _rename_retry(old_data / "disabled.json", old_data / "permit.json")
            if restore_error:
                raise restore_error
            raise
        (data / "disabled.json").unlink(missing_ok=True)
    warnings = issues if issues is not None else []
    if _previous_root:
        remove_desktop_shortcut(_previous_root)
        remove_start_menu_shortcut(_previous_root)
        if configure_clients_home is not None:
            from memory.client_config import migrate_client_configs
            results = migrate_client_configs(root, home=configure_clients_home)
            _report_config_errors(results, warnings)
    if connect_coding:
        _connect_coding(root, connect_coding, configure_clients_home, sync_coding_history, warnings)
    if was_existing:
        try:
            from memory.archive import Archive
            from memory import backfill
            web_arch = Archive(data / "personal.db")
            with closing(web_arch._connect()) as wdb, wdb:
                wdb.execute("BEGIN IMMEDIATE")
                backfill._resolve_containers(wdb, ("", ()))
            if connect_coding and sync_coding_history and "MEMORY_HOME" not in os.environ:
                for cdb in backfill._authorized_coding_dbs(exchange.home() / "coding"):
                    arch = Archive(cdb)
                    with closing(arch._connect()) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        backfill._resolve_containers(db, ("", ()))
        except Exception:
            warnings.append(_msg("旧数据自动补全未完全结束，可在控制台手动同步重试。",
                                 "Automatic metadata backfill was incomplete. Retry syncing in Control Center."))
    if desktop_shortcut:
        try:
            create_desktop_shortcut(root)
        except (OSError, subprocess.SubprocessError):
            warnings.append(_msg("桌面快捷方式未创建。", "Desktop shortcut was not created."))
    try:
        create_start_menu_shortcut(root)
    except (OSError, subprocess.SubprocessError):
        pass
    _register_windows_uninstall(root)
    if warnings and issues is None:
        raise ValueError(_msg("本机程序已安装，以下项目未完成。\n", "Local app installed with pending tasks.\n") + "\n".join(warnings))
    return extension_path(root)


def _report_config_errors(results, issues):
    failed = ", ".join(k for k, v in results.items() if v == "error" or v.startswith("error:"))
    if failed:
        issues.append(_msg(f"{failed} 配置未完成。请检查冲突或文件权限后重试。",
                           f"Could not update {failed}. Check configuration conflicts or permissions and retry."))


def _connect_coding(root, names, home, sync, issues):
    """Grant only successfully configured tools. Existing scopes stay intact on upgrades."""
    from uuid import uuid4
    from memory.client_config import CLIENTS, configure_clients
    from tools.web_archive.manager import _client_status
    base = exchange.home() / "coding"
    modes = names if isinstance(names, dict) else {name: "capture" for name in names}
    selected = []
    for name in CLIENTS:
        if name not in modes:
            continue
        path = base / f"grant-{name}.json"
        if modes[name] not in ("recall", "capture") or (
                (path.exists() or path.is_symlink()) and _client_status(path)["mode"] != modes[name]):
            issues.append(_msg(f"{name} 保留原有授权范围，未改变采集设置。",
                               f"Kept the existing {name} permissions. Capture settings were not changed."))
            continue
        selected.append(name)
    if home is not None or "MEMORY_HOME" not in os.environ:
        results = configure_clients(selected, install_root=root, home=home)
        _report_config_errors(results, issues)
        selected = [name for name in selected if results.get(name) == "configured"]
    enabled = []
    for name in selected:
        grant = base / f"grant-{name}.json"
        if not grant.exists():
            capture = modes[name] == "capture"
            policy = dict(save=capture, auto=True, capture=capture, archive=None, project=None, sources=None,
                          revision=uuid4().hex)
            try:
                base.mkdir(mode=0o700, parents=True, exist_ok=True)
                exchange.write_grant(grant, policy)
            except OSError:
                issues.append(_msg(f"{name} 未获授权，请在设置中重试。",
                                   f"Could not authorize {name}. Retry in Settings."))
                continue
        if modes[name] == "capture":
            enabled.append(name)
    if enabled and sync and "MEMORY_HOME" not in os.environ:
        from memory.discovery import sync_authorized_history
        try:
            errors = sync_authorized_history(platforms=enabled).get("errors")
        except (OSError, ValueError, sqlite3.Error):
            errors = True
        if errors:
            issues.append(_msg("部分历史未能同步，可在控制台重试。", "Some history could not be synced. Retry in Control Center."))


def _defer_runtime_removal(root, retired):
    """Windows keeps the running EXE and its DLLs locked until this process exits."""
    owned(root)
    if (not re.fullmatch(r"\.memory-uninstall-[0-9a-f]{32}", retired.name)
            or not _same_path(retired.resolve(strict=True), root / retired.name)
            or not (retired / "Memory.exe").is_file()):
        raise ValueError(_msg("无法确认待删除的程序目录。", "Cannot verify the retired app folder."))
    # The working directory is passed literally. Only an integer PID and the
    # validated random basename enter the command, never a user-selected path.
    script = (
        f"Wait-Process -Id {os.getpid()} -ErrorAction SilentlyContinue; "
        f"$dir = Join-Path (Get-Location).Path '{retired.name}'; "
        "if (!(Test-Path -LiteralPath '.memory-desktop' -PathType Leaf)) { exit 1 }; "
        "for ($i = 0; $i -lt 10; $i++) { "
        "$item = Get-Item -LiteralPath $dir -Force -ErrorAction SilentlyContinue; "
        "if (!$item -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) { exit 1 }; "
        "try { [IO.Directory]::Delete($item.FullName, $true); exit 0 } "
        "catch { Start-Sleep -Milliseconds 300 } }; exit 1"
    )
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return subprocess.Popen(
        [str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
        cwd=root, creationflags=subprocess.CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def uninstall(root, *, disconnect_coding=False):
    owned(root)
    data = root / "data"
    # Hooks and MCP commands point into this app directory. Keeping
    # their grants but deleting the runtime breaks every connected client.
    keep_runtime = (not disconnect_coding
                    and any((root / name).is_file() for name in ("app/Memory.exe", "app/memory/coding.py"))
                    and any(active_coding_connections().values()))
    coding_result = disconnect_all_coding() if disconnect_coding else dict(global_revoked=0, workspace_revoked=0)
    if disconnect_coding and "MEMORY_HOME" not in os.environ:
        from memory.client_config import CLIENTS, configure_clients
        results = configure_clients(CLIENTS, install_root=root, enabled=False)
        warnings = []
        _report_config_errors(results, warnings)
        if warnings:
            raise ValueError(_msg("编程授权已撤销，以下工具可能仍有配置残留。\n",
                                  "Coding grants revoked. Some tool settings may remain.\n") + "\n".join(warnings))
    app = root / "app"
    retired = None
    permit = data / "permit.json"
    suspended = False
    try:
        if not keep_runtime and app.exists():
            _stop_installed_processes(app)
            if FROZEN and os.name == "nt" and _same_path(Path(sys.executable).resolve().parent, app):
                from uuid import uuid4
                # The GUI launcher starts us in app, locking that directory on Windows.
                if Path.cwd().resolve().is_relative_to(app):
                    os.chdir(root)
                retired = root / (".memory-uninstall-" + uuid4().hex)
                _rename_retry(app, retired)
                _defer_runtime_removal(root, retired)
        if permit.exists():
            _rename_retry(permit, data / "disabled.json")
            suspended = True
        register(data, remove=True)
    except Exception:
        if retired and retired.exists():
            _rename_retry(retired, app)
        if suspended:
            _rename_retry(data / "disabled.json", permit)
        raise
    remove_desktop_shortcut(root)
    remove_start_menu_shortcut(root)
    for name in (MANIFEST, "launch.cmd", "open-app.cmd"):
        (data / name).unlink(missing_ok=True)
    if not keep_runtime:
        if retired is None and app.exists():
            shutil.rmtree(app)
        _remove_windows_uninstall(root)
    return dict(web_removed=True, runtime_retained=keep_runtime, **coding_result)


def resolve_install_root(chosen):
    """Normalize a user-chosen directory into a dedicated MemoryDesktop folder."""
    raw = str(chosen or "").strip()
    if not raw or any(c in raw for c in '%"\r\n'):
        raise ValueError(_msg("安装路径无效，不能包含百分号、引号或换行。",
                              "Invalid install path. Avoid percent signs, quotes or line breaks."))
    path = Path(raw).expanduser().resolve()
    if path.is_symlink():
        raise ValueError(_msg("安装路径不能是符号链接。", "Install path cannot be a symlink."))
    if path.exists() and not path.is_dir():
        raise ValueError(_msg("请选择一个文件夹作为安装路径。", "Please select a folder as the install path."))
    if path.exists() and not (path / ".memory-desktop").is_file():
        try:
            has_items = any(path.iterdir())
        except OSError:
            has_items = True
        if has_items:
            path = path / "MemoryDesktop"
    if FROZEN and (_same_path(path, Path(sys.executable).parent)
                   or Path(sys.executable).resolve().is_relative_to(path)):
        raise ValueError(_msg("请不要把安装目录设在安装包自身目录内。",
                              "Choose an install folder outside the extracted installer folder."))
    return path


def registered_memory_root():
    """Return the currently registered MemoryDesktop folder (or stale Memory manifest root), if any."""
    if os.name != "nt":
        return None
    import winreg
    for key in (
        r"Software\Google\Chrome\NativeMessagingHosts\org.memory.archive",
        r"Software\Microsoft\Edge\NativeMessagingHosts\org.memory.archive",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as entry:
                manifest = Path(winreg.QueryValueEx(entry, "")[0]).resolve()
                candidate = manifest.parent.parent
                if (candidate / ".memory-desktop").is_file():
                    return candidate
                # Recognize a dangling MemoryDesktop registration whose folder was deleted manually.
                if manifest.name == MANIFEST and manifest.parent.name == "data" and not manifest.exists():
                    return candidate
        except OSError:
            continue
    return None


def detect_installed_root():
    """Find an existing MemoryDesktop installation via Chrome/Edge registry, or fall back to LOCALAPPDATA."""
    if FROZEN:
        app = Path(sys.executable).resolve().parent
        if app.name.lower() == "app" and (app.parent / ".memory-desktop").is_file():
            return app.parent
    default = Path(os.environ.get("LOCALAPPDATA") or Path.home()).resolve() / "MemoryDesktop"
    found = registered_memory_root()
    if found is not None and (found / ".memory-desktop").is_file():
        return found
    return default


def relocate_from_existing(old_root, new_root, *, configure_clients_home=None, **options):
    """Install and switch registrations only after the destination is ready."""
    old_root = Path(old_root).expanduser().resolve()
    new_root = Path(new_root).expanduser().resolve()
    if _same_path(old_root, new_root):
        return
    if old_root.is_relative_to(new_root) or new_root.is_relative_to(old_root):
        raise ValueError(_msg("不能在原安装目录内或其上层迁移。", "Choose a separate destination folder."))
    if (new_root / "data").exists() or (new_root / "app").exists():
        raise ValueError(_msg("目标目录已有安装或资料库。请选择空目录。", "Destination already has an application or archive. Choose an empty folder."))
    old_data = old_root / "data"
    previous = {}
    if old_root.exists():
        marker = old_root / ".memory-desktop"
        if not marker.is_file() or marker.read_bytes() not in (b"1", b"MemoryDesktop/1"):
            raise ValueError(_msg("无法确认原安装目录。", "Cannot verify the previous installation."))
        if (not old_data.is_dir() or not _same_path(old_data, old_data.resolve())
                or any((old_data / name).is_symlink() for name in (
                    "permit.json", "disabled.json", "personal.db", "sharing-group", "sharing-group.previous", "chatgpt.sha256"))):
            raise ValueError(_msg("旧资料库目录不完整或指向其他位置。", "The old archive directory is missing or linked."))
        policy = old_data / "permit.json"
        if not policy.exists():
            policy = old_data / "disabled.json"
        if policy.exists():
            previous = json.loads(policy.read_bytes())
            if not isinstance(previous, dict):
                raise ValueError(_msg("原安装的账号设置无效。", "Invalid existing account settings."))
        elif marker.read_bytes() != b"1":
            raise ValueError(_msg("未找到旧版绑定配置，请先恢复备份。", "Missing account settings. Restore your backup first."))
    options.setdefault("email", "")
    prior_auto, prior_targets = _profile_defaults(previous)
    options.setdefault("auto_profile", prior_auto)
    options.setdefault("targets", prior_targets)
    return install(new_root, configure_clients_home=configure_clients_home, _previous_root=old_root, **options)


def update_existing(root=None, *, issues=None, configure_clients_home=None, sync_coding_history=True):
    """Update an existing MemoryDesktop installation in place without reinstalling or wiping settings."""
    from memory import __version__
    from memory.client_config import CLIENTS
    from tools.web_archive.manager import _client_status

    target = Path(root).expanduser().resolve() if root else detect_installed_root()
    if not is_existing_install(target):
        raise ValueError(_msg(f"未在 {target} 找到已安装的 Memory，请先运行首次安装。",
                              f"No existing Memory installation found at {target}. Run initial setup first."))
    prev_ver = read_installed_version(target)
    prior_auto, prior_targets, _ = _setup_defaults(target)
    permit_file = target / "data/permit.json"
    if not permit_file.exists():
        permit_file = target / "data/disabled.json"
    prev_policy = json.loads(permit_file.read_bytes()) if permit_file.exists() else {}
    had_models = bool(prev_policy.get("models"))
    existing_models_ok = has_valid_models(target / "app/_internal/models")
    warnings = issues if issues is not None else []

    if had_models:
        if _source_has_models() or (_source_has_onnx_runtime() and existing_models_ok):
            semantic = True
        else:
            semantic = False
            warnings.append(_msg(
                "当前安装包未包含本地语义模型运行库，本次更新后将暂用关键词检索；改用 ONNX 更新包即可恢复。",
                "This package does not include the local ONNX runtime; keyword search will be used until updated with an ONNX package.",
            ))
    else:
        semantic = _source_has_models()

    retained_coding = {}
    base = exchange.home() / "coding"
    for name in CLIENTS:
        grant = base / f"grant-{name}.json"
        if grant.exists() or grant.is_symlink():
            mode = _client_status(grant)["mode"]
            if mode in ("recall", "capture"):
                retained_coding[name] = mode

    refresh_shortcut = False
    if os.name == "nt" and "MEMORY_HOME" not in os.environ:
        try:
            refresh_shortcut = _owns_shortcut(desktop_dir() / "Memory.lnk", target)
        except Exception:
            refresh_shortcut = False

    ext_path = install(
        target,
        email="",
        auto_profile=prior_auto,
        targets=prior_targets,
        semantic=semantic,
        connect_coding=retained_coding,
        desktop_shortcut=refresh_shortcut,
        configure_clients_home=configure_clients_home,
        sync_coding_history=sync_coding_history,
        issues=warnings,
    )
    if warnings and issues is None:
        raise ValueError(_msg("程序已更新，以下项目未完成。\n", "Memory updated with pending tasks.\n") + "\n".join(warnings))
    return dict(
        root=str(target),
        extension=str(ext_path),
        previous_version=prev_ver,
        version=__version__,
        semantic_kept=semantic,
        warnings=list(warnings),
    )


def _select_release_asset(assets, *, use_onnx=False):
    """Pick the most compact compatible Windows installer/updater asset from GitHub release assets."""
    by_name = {a.get("name", ""): a for a in assets if isinstance(a, dict) and isinstance(a.get("name"), str)}
    candidates = []
    if use_onnx:
        candidates.extend([
            lambda n: re.fullmatch(r"Memory-Update-[^-]+-ONNX\.exe", n, re.I),
            lambda n: re.fullmatch(r"Memory-Setup-[^-]+-Local-ONNX\.exe", n, re.I),
        ])
    else:
        candidates.extend([
            lambda n: re.fullmatch(r"Memory-Setup-[^-]+-Lite\.exe", n, re.I),
            lambda n: re.fullmatch(r"Memory-Update-[^-]+-ONNX\.exe", n, re.I),
        ])
    for matcher in candidates:
        for name, asset in by_name.items():
            url = asset.get("browser_download_url", "")
            if matcher(name) and url.startswith(f"https://github.com/{GITHUB_REPO}/releases/download/"):
                sha_asset = by_name.get(name + ".sha256")
                sha_url = (sha_asset.get("browser_download_url", "")
                           if isinstance(sha_asset, dict) else "")
                if sha_url and not sha_url.startswith(f"https://github.com/{GITHUB_REPO}/releases/download/"):
                    sha_url = ""
                return dict(
                    name=name,
                    url=url,
                    size=int(asset.get("size") or 0),
                    sha256_url=sha_url,
                )
    return None


def _check_latest_via_web(*, use_onnx=False, open_fn=None, user_agent="Memory-Desktop"):
    """Fallback using GitHub's non-API /releases/latest redirect (no 60/hr API rate limit)."""
    import urllib.error
    import urllib.request
    from memory import __version__

    open_fn = open_fn or urllib.request.urlopen
    latest_url = f"https://github.com/{GITHUB_REPO}/releases/latest"
    final_url = ""
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(latest_url, headers={"User-Agent": user_agent}, method=method)
        try:
            with open_fn(req, timeout=10) as resp:
                final_url = resp.geturl() or ""
                if method == "GET":
                    resp.read(1024)
            break
        except urllib.error.HTTPError as exc:
            if exc.code == 405 and method == "HEAD":
                continue
            raise
    m = re.fullmatch(
        r"https://github\.com/" + re.escape(GITHUB_REPO) + r"/releases/tag/([^/?#]+)",
        final_url.strip(),
    )
    if not m or not _VERSION_RE.fullmatch(m.group(1)):
        raise ValueError(_msg("GitHub 暂无可用的发布版本。可稍后再试，或选择可信的本地安装包。",
                              "No GitHub releases are available yet. Try again later or choose a trusted local installer."))
    tag = m.group(1)
    latest = tag.lstrip("vV")
    names = (
        [f"Memory-Update-{latest}-ONNX.exe", f"Memory-Setup-{latest}-Local-ONNX.exe"]
        if use_onnx else
        [f"Memory-Setup-{latest}-Lite.exe", f"Memory-Update-{latest}-ONNX.exe"]
    )
    prefix = f"https://github.com/{GITHUB_REPO}/releases/download/{tag}/"
    asset = None
    for name in names:
        url = prefix + name
        sha_url = url + ".sha256"
        try:
            sha_req = urllib.request.Request(sha_url, headers={"User-Agent": user_agent}, method="HEAD")
            with open_fn(sha_req, timeout=10):
                pass
            exe_req = urllib.request.Request(url, headers={"User-Agent": user_agent}, method="HEAD")
            with open_fn(exe_req, timeout=10) as resp:
                try:
                    size = int(resp.headers.get("Content-Length") or 0)
                except (AttributeError, TypeError, ValueError):
                    size = 0
            asset = dict(name=name, url=url, size=size, sha256_url=sha_url)
            break
        except (urllib.error.HTTPError, urllib.error.URLError, OSError):
            continue
    return dict(
        current=__version__,
        latest=latest,
        tag=tag,
        has_update=is_newer_version(latest, __version__),
        html_url=f"https://github.com/{GITHUB_REPO}/releases/tag/{tag}",
        notes="",
        asset=asset,
    )


def check_latest_release(*, use_onnx=False, opener=None):
    """Explicitly check GitHub Releases for a newer Memory version (never called in background)."""
    import urllib.error
    import urllib.request
    from memory import __version__

    user_agent = f"Memory-Desktop/{__version__}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": user_agent,
    }
    open_fn = opener or urllib.request.urlopen

    def fetch_json(url):
        req = urllib.request.Request(url, headers=headers)
        with open_fn(req, timeout=10) as resp:
            return json.loads(resp.read(512 * 1024).decode("utf8"))

    data = None
    try:
        data = fetch_json(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest")
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            try:
                return _check_latest_via_web(use_onnx=use_onnx, open_fn=open_fn, user_agent=user_agent)
            except Exception as web_exc:
                raise ValueError(_msg(
                    "GitHub 当前网络受限，暂时无法在线检查新版。可稍后再试，或点「从本地安装包原地更新」。",
                    "GitHub rate-limited this network. Try again later or choose Update from local installer.",
                )) from web_exc
        if exc.code != 404:
            raise
        # /releases/latest returns 404 when only pre-releases (e.g. alpha/beta) exist.
        try:
            releases = fetch_json(f"https://api.github.com/repos/{GITHUB_REPO}/releases?per_page=10")
        except urllib.error.HTTPError as list_error:
            if list_error.code in (403, 429):
                return _check_latest_via_web(use_onnx=use_onnx, open_fn=open_fn, user_agent=user_agent)
            if list_error.code != 404:
                raise
            releases = []
        if isinstance(releases, list):
            published = [
                r for r in releases
                if isinstance(r, dict) and not r.get("draft") and str(r.get("tag_name") or "").strip()
            ]
            if published:
                data = max(published, key=lambda r: parse_version(str(r.get("tag_name") or "").lstrip("vV")))
        if data is None:
            raise ValueError(_msg("GitHub 暂无可用的发布版本。可稍后再试，或选择可信的本地安装包。",
                                  "No GitHub releases are available yet. Try again later or choose a trusted local installer."))
    if not isinstance(data, dict):
        raise ValueError(_msg("无法解析更新信息。", "Invalid release metadata."))
    tag = str(data.get("tag_name") or "").strip()
    latest = tag.lstrip("vV")
    if not _VERSION_RE.fullmatch(tag):
        raise ValueError(_msg("未找到有效版本号。", "No release version found."))
    asset = _select_release_asset(data.get("assets") or [], use_onnx=use_onnx)
    return dict(
        current=__version__,
        latest=latest,
        tag=tag,
        has_update=is_newer_version(latest, __version__),
        html_url=f"https://github.com/{GITHUB_REPO}/releases/tag/{tag}",
        notes=str(data.get("body") or "").strip()[:1200],
        asset=asset,
    )


def download_update_asset(release_info, dest_dir, *, on_progress=None, opener=None):
    """Download a verified GitHub release updater .exe into dest_dir."""
    import urllib.request
    from memory import __version__

    asset = release_info.get("asset") if isinstance(release_info, dict) else None
    if not asset or not asset.get("url"):
        raise ValueError(_msg("该版本未附带 Windows 自动更新包，请前往 GitHub 发布页手动下载。",
                              "No Windows update package attached to this release. Download manually from GitHub Releases."))
    prefix = f"https://github.com/{GITHUB_REPO}/releases/download/"
    url = asset["url"]
    name = asset.get("name", "")
    tag = release_info.get("tag", "")
    if (not _VERSION_RE.fullmatch(tag) or not re.fullmatch(r"Memory-(Setup|Update)-[a-zA-Z0-9.-]+\.exe", name)
            or url != f"{prefix}{tag}/{name}"):
        raise ValueError(_msg("拒绝从不受信任的地址下载更新包。", "Refusing to download update from an untrusted URL."))

    open_fn = opener or urllib.request.urlopen
    sha_url = asset.get("sha256_url") or ""
    if sha_url != url + ".sha256":
        raise ValueError(_msg("未找到此更新包对应的 SHA-256 校验文件，已取消自动更新。",
                              "No matching SHA-256 checksum file. Automatic update cancelled."))
    req = urllib.request.Request(sha_url, headers={"User-Agent": f"Memory-Desktop/{__version__}"})
    with open_fn(req, timeout=15) as resp:
        raw = resp.read(4097)
    fields = raw.split()
    if (len(raw) > 4096 or len(fields) not in (1, 2) or not re.fullmatch(b"[0-9a-fA-F]{64}", fields[0])
            or (len(fields) == 2 and fields[1].removeprefix(b"*") != name.encode("ascii"))):
        raise ValueError(_msg("SHA-256 校验文件格式无效，已取消自动更新。",
                              "Invalid SHA-256 checksum file. Automatic update cancelled."))
    expected_sha = fields[0].decode("ascii").lower()

    dest = Path(dest_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    final_path = dest / name
    req = urllib.request.Request(url, headers={"User-Agent": f"Memory-Desktop/{__version__}"})
    hasher = sha256()
    total = int(asset.get("size") or 0)
    done = 0
    with TemporaryDirectory(dir=dest) as temp:
        part_path = Path(temp) / (name + ".part")
        with open_fn(req, timeout=60) as resp, part_path.open("xb") as out:
            if not total:
                try:
                    total = int(resp.headers.get("Content-Length") or 0)
                except (AttributeError, TypeError, ValueError):
                    total = 0
            while True:
                chunk = resp.read(131072)
                if not chunk:
                    break
                out.write(chunk)
                hasher.update(chunk)
                done += len(chunk)
                if total and done > total:
                    raise ValueError(_msg("更新包大小异常，已取消下载。", "Unexpected download size. Update cancelled."))
                if on_progress and total > 0:
                    on_progress(min(100, int(done * 100 / total)))
        if not done or (total and done != total) or hasher.hexdigest() != expected_sha:
            raise ValueError(_msg("更新包 SHA-256 校验不匹配，已自动取消。",
                                  "Downloaded update failed SHA-256 verification and was discarded."))
        part_path.replace(final_path)
    return final_path


def _profile_defaults(policy):
    pending = policy.get("pending_gemini", {})
    auto = policy.get("auto_profile", pending.get("auto_profile", False)) is True
    targets = [t for t in policy.get("profile_to", []) if t in ("chatgpt", "gemini")]
    if pending.get("share") is True and "gemini" not in targets:
        targets.append("gemini")
    return auto, targets


def _setup_defaults(root):
    """An upgrade must not silently widen capture or preference sharing."""
    path = root / "data/permit.json"
    if not path.exists():
        path = root / "data/disabled.json"
    if not path.exists():
        return False, [], set()
    try:
        policy = json.loads(path.read_bytes())
        auto, targets = _profile_defaults(policy)
    except (OSError, ValueError, AttributeError, TypeError):
        return False, [], set()
    clients = {grant.stem.removeprefix("grant-") for grant in (exchange.home() / "coding").glob("grant-*.json")}
    return auto, targets, clients


def _mode_labels(ui):
    return {"off": ui("关闭", "Off"), "recall": ui("仅召回", "Recall only"),
            "capture": ui("保存并同步", "Save & sync"), "manual": ui("手动调用", "Manual"),
            "unknown": ui("配置不可读", "Unavailable")}


def _coding_help(ui):
    return ui("仅召回会按需带入同组记忆，不自动保存对话。保存并同步还会导入本机历史，保存新对话和工具操作。单独设置的项目优先。",
              "Recall only uses relevant memories from the same group without saving chats automatically. Save & sync also imports local history and saves new chats and tool activity. Project settings take priority.")


def _mode_picker(parent, labels, choices, initial):
    from tkinter import ttk
    picker = ttk.Combobox(parent, state="readonly", width=14, values=[labels[key] for key in choices])
    picker.set(labels[initial])
    # Scrolling the settings page must not change permissions.
    picker.bind("<MouseWheel>", lambda _event: "break")
    return picker


def _window_content(win, padding):
    """Keep every control reachable when the window is capped by screen size."""
    import tkinter as tk
    from tkinter import ttk
    from tools.web_archive.ui_style import BG

    canvas = tk.Canvas(win, bg=BG, highlightthickness=0, width=1, height=1)
    vbar = ttk.Scrollbar(win, orient="vertical", command=canvas.yview)
    hbar = ttk.Scrollbar(win, orient="horizontal", command=canvas.xview)
    canvas.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
    win.rowconfigure(0, weight=1)
    win.columnconfigure(0, weight=1)
    canvas.grid(row=0, column=0, sticky="nsew")
    frame = ttk.Frame(canvas, padding=padding)
    item = canvas.create_window(0, 0, anchor="nw", window=frame)

    def layout(_event=None):
        w, h = frame.winfo_reqwidth(), frame.winfo_reqheight()
        width, height = canvas.winfo_width(), canvas.winfo_height()
        content_width = max(w, width)
        canvas.configure(width=w, height=h, scrollregion=(0, 0, content_width, h))
        canvas.itemconfigure(item, width=content_width)
        if h > height:
            vbar.grid(row=0, column=1, sticky="ns")
        else:
            vbar.grid_remove()
        if w > width:
            hbar.grid(row=1, column=0, sticky="ew")
        else:
            hbar.grid_remove()

    def reveal(event):
        child = event.widget
        if not str(child).startswith(str(frame) + "."):
            return
        for axis, extent, viewport, scroll in (
            ("x", frame.winfo_width(), canvas.winfo_width(), canvas.xview_moveto),
            ("y", frame.winfo_height(), canvas.winfo_height(), canvas.yview_moveto),
        ):
            pos = child.winfo_rootx() if axis == "x" else child.winfo_rooty()
            start = canvas.winfo_rootx() if axis == "x" else canvas.winfo_rooty()
            size = child.winfo_width() if axis == "x" else child.winfo_height()
            if pos < start or pos + size > start + viewport:
                origin = frame.winfo_rootx() if axis == "x" else frame.winfo_rooty()
                scroll((pos - origin - viewport / 2) / extent)

    frame.bind("<Configure>", layout)
    canvas.bind("<Configure>", layout)
    win.bind("<MouseWheel>", lambda event: canvas.yview_scroll(-1 if event.delta > 0 else 1, "units"))
    win.bind("<FocusIn>", reveal)
    return frame, canvas


def wizard(remove, *, _capture_screenshot=None, auto_update=False, reopen_dashboard=False,
           force_full=False, lang=None):
    root = detect_installed_root()
    lang_pref = _normalize_ui_lang(lang) or read_ui_language(root)
    chinese = _resolve_chinese(root, lang)
    with _use_ui_lang(chinese):
        return _wizard_window(
            remove, root=root, lang_pref=lang_pref, chinese=chinese,
            _capture_screenshot=_capture_screenshot, auto_update=auto_update,
            reopen_dashboard=reopen_dashboard, force_full=force_full,
        )


def _wizard_window(remove, *, root, lang_pref, chinese, _capture_screenshot=None, auto_update=False,
                   reopen_dashboard=False, force_full=False):
    from queue import SimpleQueue
    from threading import Thread
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from memory import __version__
    from tools.web_archive.ui_style import (
        WARN_BORDER, add_header, apply_style, center_and_lift, enable_hidpi,
        hide_console_window, make_button, make_card, make_divider, make_toggle_row,
    )

    hide_console_window()
    enable_hidpi()

    def ui(zh, en):
        return zh if chinese else en

    existing_mode = not remove and not force_full and is_existing_install(root)
    win = tk.Tk()
    win.withdraw()
    win.resizable(False, False)
    win_title = (ui("Memory · 原地更新", "Memory · Update")
                 if existing_mode else ui("Memory · 本机记忆安装", "Memory · Local Memory Setup"))
    ui_ctx = apply_style(win, title=win_title, root=SOURCE, chinese=chinese)

    if remove:
        if not (root / ".memory-desktop").is_file():
            picked = filedialog.askdirectory(
                parent=win,
                title=ui("请选择 Memory 安装目录", "Select your Memory install folder"),
                initialdir=str(root.parent if root.parent.exists() else Path.home()),
            )
            if not picked:
                win.destroy()
                return
            root = resolve_install_root(picked)
        active = active_coding_connections()
        has_coding = bool(active["global_clients"] or active["workspaces"])
        scope_note = ui(
            f"安装目录：{root}\n此卸载默认移除浏览器本机程序与 Chrome / Edge 宿主注册，保留个人资料库。",
            f"Install folder: {root}\nThis removes the browser native host and app for Chrome & Edge while keeping your archive.",
        )
        if has_coding:
            scope_note += "\n\n" + ui(
                f"检测到仍在生效的编程工具授权：全局 {len(active['global_clients'])} 个，工作区 {active['workspaces']} 个。",
                f"Active coding tool grants found: {len(active['global_clients'])} global, {active['workspaces']} workspace(s).",
            )
        if messagebox.askyesno(ui("卸载 Memory", "Uninstall Memory"),
                               ui("请先关闭已启用 Memory 的浏览器窗口。\n\n", "Close browser windows using Memory first.\n\n") + scope_note):
            stop_coding = False
            if has_coding:
                stop_coding = messagebox.askyesno(
                    ui("停用编程工具连接", "Disconnect coding tools"),
                    ui("是否一并停用所有编程工具的自动采集与共享授权？选择「否」会保留编程连接及所需运行组件。各项目的资料库都会保留。",
                       "Disconnect coding tool capture and sharing? No keeps the connections and required runtime. Project archives are kept either way."))
            try:
                summary = uninstall(root, disconnect_coding=stop_coding)
            except (OSError, ValueError) as exc:
                messagebox.showerror(ui("未能完成卸载", "Uninstall failed"), str(exc))
            else:
                detail = ui("请在浏览器中移除扩展，网页资料保留在 ",
                            "Remove the extension in your browser. Browser archive retained at ") + str(root / "data")
                if stop_coding:
                    detail += "\n" + ui(
                        f"已停用编程工具授权：全局 {summary['global_revoked']} 项，工作区 {summary['workspace_revoked']} 项（历史资料已保留）。",
                        f"Disconnected coding grants: {summary['global_revoked']} global, {summary['workspace_revoked']} workspace (archives kept).")
                elif has_coding:
                    detail += "\n" + ui("编程工具授权保持原样。要停用并移除运行组件，请再次运行卸载程序并选择停用编程工具。",
                                        "Coding tool grants were retained. To remove the runtime, run uninstall again and disconnect the coding tools.")
                messagebox.showinfo(ui("已卸载", "Uninstalled"), detail)
        win.destroy()
        return

    px = ui_ctx["px"]
    wrap = ui_ctx["wrap"]
    frame, canvas = _window_content(win, px(24))
    prior_auto, prior_targets, _ = _setup_defaults(root)
    from tools.web_archive.manager import _client_status

    def show_done(folder, target_root, *, upgraded=False, prev_version=None):
        for child in frame.winfo_children():
            child.destroy()
        if upgraded:
            ver_note = (ui(f"已从 v{prev_version} 更新到 v{__version__}。", f"Updated from v{prev_version} to v{__version__}.")
                        if prev_version and prev_version != __version__
                        else ui(f"当前版本 v{__version__} 已完成原地刷新。", f"Refreshed v{__version__} in place."))
            add_header(
                frame,
                ui(f"Memory 已更新到 v{__version__}", f"Memory Updated to v{__version__}"),
                ver_note + ui(" 历史记忆、账号绑定和编程工具权限均已自动保留。",
                              " All memories, account links, and coding tool permissions were preserved."),
                ui_ctx,
                root=target_root,
            )
            done_card, done_body = make_card(frame, px(18))
            done_card.pack(fill="x", pady=(0, px(14)))
            ttk.Label(
                done_body,
                text=ui("只需一步让浏览器扩展生效", "One quick step for the browser extension"),
                style="Section.TLabel",
            ).pack(anchor="w", pady=(0, px(6)))
            ttk.Label(
                done_body,
                text=ui(
                    "打开 Chrome 的 chrome://extensions（或 Edge 的 edge://extensions），给 Memory 点一下刷新图标即可生效——无需重新加载目录，也无需重新绑定账号。",
                    "Open chrome://extensions (or edge://extensions) and click the Reload button on Memory — no need to re-select the folder or re-link accounts.",
                ),
                style="Card.TLabel",
                wraplength=wrap(560),
            ).pack(anchor="w", pady=(0, px(10)))
            url_row = ttk.Frame(done_body, style="Card.TFrame")
            url_row.pack(fill="x", pady=(0, px(10)))

            def copy_ext_page():
                win.clipboard_clear()
                win.clipboard_append("chrome://extensions")
                copy_page_btn.button.config(text=ui("已复制扩展页地址", "Copied URL"))

            copy_page_btn = make_button(url_row, ui("复制 chrome://extensions", "Copy chrome://extensions"),
                                        copy_ext_page, ui_ctx, small=True)
            copy_page_btn.pack(side="left")

            def copy_folder():
                win.clipboard_clear()
                win.clipboard_append(str(folder))
                copy_dir_btn.button.config(text=ui("已复制扩展目录", "Copied folder"))

            copy_dir_btn = make_button(url_row, ui("复制扩展目录", "Copy Extension Folder"),
                                       copy_folder, ui_ctx, small=True)
            copy_dir_btn.pack(side="left", padx=(px(8), 0))
            make_divider(done_body, pady=px(6))
            ttk.Label(done_body, text=ui("安装目录：", "Install folder: ") + str(target_root),
                      style="CardMuted.TLabel", wraplength=wrap(560)).pack(anchor="w")
            ttk.Label(done_body, text=ui("当前版本：v", "Current version: v") + __version__,
                      style="CardMuted.TLabel", wraplength=wrap(560)).pack(anchor="w", pady=(px(2), 0))
        else:
            add_header(
                frame,
                ui("本机程序已安装", "Local App Installed"),
                ui("重启已接入的编程工具。在浏览器加载扩展并绑定账号后，网页端才开始采集。",
                   "Restart connected coding tools. Web capture starts after loading the extension and linking an account."),
                ui_ctx,
                root=target_root,
            )
            done_card, done_body = make_card(frame, px(18))
            done_card.pack(fill="x", pady=(0, px(14)))
            for s in (
                ui("1. 打开 Chrome 的 chrome://extensions（或 Edge 的 edge://extensions），打开右上角「开发者模式」。",
                   "1. Open chrome://extensions (or edge://extensions) and enable Developer mode."),
                ui("2. 点「加载已解压的扩展程序」，粘贴下面的路径。升级时同路径点刷新，换目录需重新加载。",
                   "2. Click Load unpacked and select this folder. Reload in place after upgrades. Load the new path after moving."),
            ):
                ttk.Label(done_body, text=s, style="Card.TLabel", wraplength=wrap(560)).pack(anchor="w", pady=(0, px(6)))
            path_row = ttk.Frame(done_body, style="Card.TFrame")
            path_row.pack(fill="x", pady=(px(2), px(10)))
            box = ttk.Entry(path_row, width=48)
            box.insert(0, str(folder))
            box.configure(state="readonly")
            box.pack(side="left", fill="x", expand=True)

            def copy():
                win.clipboard_clear()
                win.clipboard_append(str(folder))
                copy_wrap.button.config(text=ui("已复制路径", "Copied"))

            copy_wrap = make_button(path_row, ui("复制扩展路径", "Copy Path"), copy, ui_ctx, primary=True, small=True)
            copy_wrap.pack(side="left", padx=(px(8), 0))
            ttk.Label(
                done_body,
                text=ui("3. 点浏览器右上角 Memory 图标，在设置中核对并绑定个人账号和工作区。",
                        "3. Click the Memory toolbar icon and confirm your personal account and workspace in Settings."),
                style="Card.TLabel",
                wraplength=wrap(560),
            ).pack(anchor="w", pady=(0, px(10)))
            make_divider(done_body, pady=px(6))
            ttk.Label(done_body, text=ui("安装目录：", "Install folder: ") + str(target_root),
                      style="CardMuted.TLabel", wraplength=wrap(560)).pack(anchor="w")
            ttk.Label(done_body, text=ui("扩展 ID：", "Extension ID: ") + extension_id(folder),
                      style="CardMuted.TLabel", wraplength=wrap(560)).pack(anchor="w", pady=(px(2), 0))

        btn_bar = ttk.Frame(frame)
        btn_bar.pack(fill="x")

        def open_center():
            win.destroy()
            _launch_installed_dashboard(target_root, lang=lang_pref if lang_pref in ("zh-CN", "en") else None)

        make_button(btn_bar, ui("打开本机记忆控制台", "Open Control Center"), open_center, ui_ctx, primary=True).pack(side="left")
        make_button(btn_bar, ui("完成", "Done"), win.destroy, ui_ctx).pack(side="right")
        canvas.yview_moveto(0)
        center_and_lift(win, min_w=px(640))

    if existing_mode:
        prev_ver = read_installed_version(root)
        permit_file = root / "data/permit.json"
        if not permit_file.exists():
            permit_file = root / "data/disabled.json"
        prev_policy = json.loads(permit_file.read_bytes()) if permit_file.exists() else {}
        had_models = bool(prev_policy.get("models"))
        can_keep_models = _source_has_models() or (_source_has_onnx_runtime() and has_valid_models(root / "app/_internal/models"))

        ver_line = (
            ui(f"已检测到本机安装（v{prev_ver} → v{__version__}），将直接原地更新，无需重新安装。",
               f"Existing installation detected (v{prev_ver} → v{__version__}). Updating in place without reinstalling.")
            if prev_ver and prev_ver != __version__
            else ui(f"已检测到本机安装（v{prev_ver or __version__}），可直接原地更新/修复程序文件。",
                    f"Existing installation detected (v{prev_ver or __version__}). Refreshing app files in place.")
        )
        def switch_wizard_lang(next_lang):
            if upd_busy:
                return
            save_ui_language(root, next_lang)
            win.destroy()
            wizard(False, auto_update=False, reopen_dashboard=reopen_dashboard,
                   force_full=force_full, lang=next_lang)

        add_header(
            frame,
            ui(f"Memory · 更新到 v{__version__}", f"Memory · Update to v{__version__}"),
            ver_line,
            ui_ctx,
            root=SOURCE,
            right_widget_factory=lambda box: _make_lang_picker(box, lang_pref, chinese, switch_wizard_lang).pack(side="right"),
        )

        upd_card, upd_body = make_card(frame, px(16))
        upd_card.pack(fill="x", pady=(0, px(12)))
        ttk.Label(upd_body, text=ui("原地更新说明", "In-place Update Details"), style="Section.TLabel").pack(anchor="w", pady=(0, px(6)))
        ttk.Label(upd_body, text=ui("安装目录：", "Install folder: ") + str(root),
                  style="CardBold.TLabel", wraplength=wrap(560)).pack(anchor="w", pady=(0, px(8)))
        for line in (
            ui("✔ 完整保留全部网页与编程记忆库、账号绑定和编程工具权限",
               "✔ Preserves all web & coding memory databases, account links, and tool permissions"),
            ui("✔ 自动停止旧后台程序并替换新版文件，扩展 ID 不变、无需重装",
               "✔ Stops old background processes and replaces app files in place (same extension ID)"),
            ui("✔ 自动迁移最新数据结构并保留已有本地语义模型",
               "✔ Automatically migrates metadata schema and preserves existing local semantic models")
            if (had_models and can_keep_models) or _source_has_models()
            else ui("✔ 自动迁移最新数据结构并刷新已接入的编程工具配置",
                    "✔ Automatically migrates metadata schema and refreshes connected coding tool configs"),
        ):
            ttk.Label(upd_body, text=line, style="Card.TLabel", wraplength=wrap(560)).pack(anchor="w", pady=(0, px(4)))

        if had_models and not can_keep_models:
            warn_box = tk.Frame(frame, bg=WARN_BORDER, bd=0)
            warn_box.pack(fill="x", pady=(0, px(12)))
            warn_in = ttk.Frame(warn_box, style="Banner.TFrame", padding=px(12))
            warn_in.pack(fill="x", padx=1, pady=1)
            ttk.Label(
                warn_in,
                text=ui("提示：你当前启用了本地语义模型，但本安装包为轻量版（Lite）。继续更新将改为仅关键词检索；如需保留语义检索，请改用 ONNX 更新包。",
                        "Note: Your current install uses local ONNX semantic models, but this is the Lite package. Updating will switch to keyword search; use the ONNX updater to keep semantic search."),
                style="Banner.TLabel",
                wraplength=wrap(560),
            ).pack(anchor="w")

        upd_progress = tk.StringVar(value="")
        upd_busy = False
        win.protocol("WM_DELETE_WINDOW", lambda: None if upd_busy else win.destroy())

        upd_footer = ttk.Frame(frame)
        upd_footer.pack(fill="x", pady=(px(4), 0))
        ttk.Label(upd_footer, textvariable=upd_progress, style="StatusOk.TLabel",
                  wraplength=wrap(300)).pack(side="left", fill="x", expand=True)

        def switch_to_full():
            if upd_busy:
                return
            win.destroy()
            wizard(False, force_full=True, lang=lang_pref)

        def run_update():
            nonlocal upd_busy
            if upd_busy:
                return
            upd_busy = True
            upd_btn.button.configure(state="disabled")
            full_btn.button.configure(state="disabled")
            upd_progress.set(ui("正在原地更新程序、升级数据结构并同步历史，请稍候…",
                                "Updating app in place, migrating schema, and syncing history…"))
            win.update_idletasks()
            q = SimpleQueue()
            warnings = []

            def worker():
                try:
                    info = update_existing(root, issues=warnings)
                    q.put(("ok", info))
                except Exception as exc:
                    q.put(("err", exc))

            def poll():
                nonlocal upd_busy
                if q.empty():
                    win.after(100, poll)
                    return
                kind, val = q.get()
                upd_busy = False
                if kind == "ok":
                    upd_progress.set("")
                    if reopen_dashboard:
                        win.destroy()
                        note = ui(
                            f"已原地更新到 v{__version__}！如使用网页扩展，请在浏览器扩展页点一次刷新。",
                            f"Updated in place to v{__version__}! Click Reload on Memory in your browser extensions page.",
                        )
                        _launch_installed_dashboard(
                            root,
                            initial_status=note,
                            lang=lang_pref if lang_pref in ("zh-CN", "en") else None,
                        )
                        return
                    show_done(Path(val["extension"]), root, upgraded=True, prev_version=val.get("previous_version"))
                    if warnings:
                        messagebox.showwarning(ui("更新完成（有提醒）", "Updated with notes"),
                                               "\n".join(warnings), parent=win)
                    return
                upd_btn.button.configure(state="normal")
                full_btn.button.configure(state="normal")
                upd_progress.set("")
                messagebox.showerror(
                    ui("更新未完成", "Update failed"),
                    ui("请关闭正在占用文件的窗口后重试。", "Close windows locking files and retry.") + "\n" + str(val),
                    parent=win,
                )

            Thread(target=worker, daemon=True).start()
            win.after(100, poll)

        full_btn = make_button(upd_footer, ui("更改目录 / 完整选项…", "Change Folder / Options…"),
                               switch_to_full, ui_ctx, small=True)
        full_btn.pack(side="right", padx=(px(8), 0))
        upd_btn = make_button(upd_footer, ui("一键原地更新", "Update Now"), run_update, ui_ctx, primary=True)
        upd_btn.pack(side="right")
        center_and_lift(win, min_w=px(640))
        if _should_auto_run_update(auto_update, had_models, can_keep_models):
            win.after(150, run_update)
        if _capture_screenshot is not None:
            win.after(250, lambda: _capture_screenshot(win))
        win.mainloop()
        return

    def switch_full_lang(next_lang):
        if busy:
            return
        save_ui_language(root, next_lang)
        win.destroy()
        wizard(False, force_full=force_full, lang=next_lang)

    add_header(
        frame,
        ui("Memory · 一键本机安装", "Memory · One-click Local Setup"),
        ui("选择每个工具可以使用的记忆。安装后可在本机控制台随时更改。",
           "Choose how each tool uses memory. You can change this in Control Center anytime."),
        ui_ctx,
        root=SOURCE,
        right_widget_factory=lambda box: _make_lang_picker(box, lang_pref, chinese, switch_full_lang).pack(side="right"),
    )

    install_dir_var = tk.StringVar(value=str(root))
    progress_var = tk.StringVar(value="")
    busy = False
    win.protocol("WM_DELETE_WINDOW", lambda: None if busy else win.destroy())

    def choose_install_dir():
        current = Path(install_dir_var.get() or str(root))
        start = current if current.exists() else (current.parent if current.parent.exists() else Path.home())
        picked = filedialog.askdirectory(
            parent=win,
            title=ui("选择安装目录", "Choose install folder"),
            initialdir=str(start),
        )
        if not picked:
            return
        try:
            install_dir_var.set(str(resolve_install_root(picked)))
        except ValueError as err:
            messagebox.showerror(ui("目录不可用", "Invalid folder"), str(err), parent=win)

    # Card 1: Location & optional Gemini email
    path_card, path_body = make_card(frame, px(16))
    path_card.pack(fill="x", pady=(0, px(12)))
    ttk.Label(path_body, text=ui("1. 安装目录", "1. Install Folder"), style="Section.TLabel").pack(anchor="w")
    ttk.Label(path_body, text=ui("可装到 D 盘等任意本地位置；更换目录会自动把旧记录安全搬过来并保留备份。",
                                 "Install to any local drive; relocating safely copies your existing archive and keeps a backup."),
              style="CardMuted.TLabel", wraplength=wrap(560)).pack(anchor="w", pady=(px(2), px(8)))
    dir_row = ttk.Frame(path_body, style="Card.TFrame")
    dir_row.pack(fill="x", pady=(0, px(12)))
    ttk.Entry(dir_row, textvariable=install_dir_var, width=52).pack(side="left", fill="x", expand=True)
    make_button(dir_row, ui("选择目录…", "Browse…"), choose_install_dir, ui_ctx, small=True).pack(side="left", padx=(px(8), 0))

    make_divider(path_body, pady=px(6))
    ttk.Label(path_body, text=ui("Gemini 账号邮箱（选填）", "Gemini Email (Optional)"), style="CardBold.TLabel").pack(anchor="w")
    ttk.Label(path_body, text=ui("留空可保留现有绑定，或在安装后打开网页管理页连接 Gemini。",
                                 "Leave blank to keep an existing account or connect Gemini in the web manager later."),
              style="CardMuted.TLabel", wraplength=wrap(560)).pack(anchor="w", pady=(px(2), px(6)))
    email = ttk.Entry(path_body, width=58)
    email.pack(fill="x")

    # Card 2: Smart defaults with clear descriptions
    opt_card, opt_body = make_card(frame, px(16))
    opt_card.pack(fill="x", pady=(0, px(12)))
    ttk.Label(opt_body, text=ui("2. 编程工具授权", "2. Coding tool permissions"),
              style="Section.TLabel").pack(anchor="w")
    ttk.Label(opt_body, text=_coding_help(ui),
              style="CardMuted.TLabel", wraplength=wrap(560)).pack(anchor="w", pady=(px(2), px(8)))
    coding_grid = ttk.Frame(opt_body, style="Card.TFrame")
    coding_grid.pack(fill="x", pady=(0, px(6)))
    labels = _mode_labels(ui)
    choices = ("off", "recall", "capture")
    coding_pickers = {}
    retained = {}
    for idx, (key, label) in enumerate(TOOL_NAMES.items()):
        col = (idx % 2) * 2
        coding_grid.columnconfigure(col + 1, weight=1)
        ttk.Label(coding_grid, text=label, style="Card.TLabel").grid(row=idx // 2, column=col, sticky="w")
        grant = exchange.home() / "coding" / f"grant-{key}.json"
        if grant.exists() or grant.is_symlink():
            mode = _client_status(grant)["mode"]
            retained[key] = mode
            control = ttk.Label(coding_grid, text=labels[mode] + ui("（保留）", " (kept)"), style="CardMuted.TLabel")
        else:
            control = coding_pickers[key] = _mode_picker(coding_grid, labels, choices, "off")
        control.grid(row=idx // 2, column=col + 1, sticky="w", pady=px(3), padx=(px(8), px(12)))
    if retained:
        ttk.Label(opt_body, text=ui("已有授权会原样保留。要停用或更改，请在安装后打开本机控制台的「开关与设置」。",
                                    "Existing permissions are kept. To change or turn them off, open Settings in Control Center after setup."),
                  style="CardMuted.TLabel", wraplength=wrap(560)).pack(anchor="w", pady=(0, px(6)))

    can_semantic = _source_has_models() or (_source_has_onnx_runtime() and has_valid_models(root / "app/_internal/models"))
    semantic = tk.BooleanVar(value=can_semantic)
    if can_semantic:
        make_toggle_row(
            opt_body,
            ui("启用离线语义检索", "Enable offline semantic search"),
            ui("即使换了说法、没有相同关键词，也能在本地跨月找回相关旧对话。",
               "Find past discussions across months even when phrased differently, fully offline."),
            semantic, None, ui_ctx, desc_width=540,
        )

    auto = tk.BooleanVar(value=prior_auto)
    make_toggle_row(
        opt_body,
        ui("自动整理并带入个人偏好记忆", "Auto-organize & share personal preferences"),
        ui("识别你明确说出的偏好（如“我常用 Windows 11”），并在 ChatGPT / Gemini 提问时按需带入背景。",
           "Saves clear preferences (e.g. “I use Windows 11”) and surfaces relevant ones in ChatGPT / Gemini."),
        auto, None, ui_ctx, desc_width=540,
    )
    shortcut_var = tk.BooleanVar(value=True)
    make_toggle_row(
        opt_body,
        ui("在桌面创建 Memory 快捷方式", "Create Memory shortcut on Desktop"),
        ui("方便随时双击打开本机记忆控制台，调整开关、一键同步或迁移。",
           "Quickly launch the Desktop Control Center to manage settings, sync, or transfer data."),
        shortcut_var, None, ui_ctx, desc_width=540,
    )

    footer_row = ttk.Frame(frame)
    footer_row.pack(fill="x", pady=(px(4), 0))
    ttk.Label(footer_row, textvariable=progress_var, style="StatusOk.TLabel",
              wraplength=wrap(380)).pack(side="left", fill="x", expand=True)

    def finish():
        nonlocal busy
        if busy:
            return
        selected_coding = {k: mode for k, mode in retained.items() if mode in ("recall", "capture")}
        for key, picker in coding_pickers.items():
            mode = choices[picker.current()]
            if mode != "off":
                selected_coding[key] = mode
        try:
            target_root = resolve_install_root(install_dir_var.get())
            install_dir_var.set(str(target_root))
        except ValueError as err:
            messagebox.showerror(ui("目录不可用", "Invalid folder"), str(err), parent=win)
            return
        existing_root = registered_memory_root()
        if existing_root is not None and not _same_path(existing_root, target_root):
            has_old_files = (existing_root / ".memory-desktop").is_file()
            prompt = (
                ui(
                    f"检测到旧版 Memory 已安装在：\n{existing_root}\n\n"
                    f"是否一键迁移到新目录：\n{target_root}\n\n"
                    "旧目录中的个人资料库与绑定配置会安全复制到新目录，同时保留旧目录原件作为备份。",
                    f"An existing Memory installation was found at:\n{existing_root}\n\n"
                    f"Relocate to the new folder?\n{target_root}\n\n"
                    "Your archive and bindings will be safely copied while keeping the old folder as backup.",
                )
                if has_old_files else
                ui(
                    f"检测到指向已删除目录的残留 Memory 注册：\n{existing_root}\n\n是否清理旧注册并安装到新目录？",
                    f"Found a stale Memory registration pointing to a removed folder:\n{existing_root}\n\nClean it up and install to the new folder?",
                )
            )
            if not messagebox.askyesno(ui("迁移安装目录", "Relocate Memory installation"), prompt, parent=win):
                return

        busy = True
        install_wrap.button.configure(state="disabled")
        progress_var.set(ui("正在安装程序、自动配置编程工具并同步本机历史，请稍候…",
                            "Installing, configuring coding tools, and syncing local history…"))
        win.update_idletasks()
        result_q = SimpleQueue()
        email_val = email.get().strip()
        auto_val = auto.get()
        site_vals = prior_targets if auto_val == prior_auto else (["chatgpt", "gemini"] if auto_val else [])
        sem_val = semantic.get()
        sc_val = shortcut_var.get()
        warnings = []

        def worker(repair_flag=False):
            try:
                options = dict(email=email_val, auto_profile=auto_val, targets=site_vals,
                               semantic=sem_val, repair=repair_flag, connect_coding=selected_coding,
                               desktop_shortcut=sc_val, issues=warnings)
                if existing_root is not None and not _same_path(existing_root, target_root):
                    home = Path.home() if "MEMORY_HOME" not in os.environ else None
                    folder = relocate_from_existing(existing_root, target_root, configure_clients_home=home, **options)
                else:
                    folder = install(target_root, **options)
                save_ui_language(target_root, lang_pref)
                result_q.put(("ok", folder))
            except Exception as exc:
                result_q.put(("err", exc))

        def poll():
            nonlocal busy
            if result_q.empty():
                win.after(100, poll)
                return
            kind, val = result_q.get()
            busy = False
            install_wrap.button.configure(state="normal")
            progress_var.set("")
            if kind == "ok":
                show_done(val, target_root)
                if warnings:
                    messagebox.showwarning(ui("部分接入未完成", "Some Setup Tasks Are Pending"),
                                           "\n".join(warnings), parent=win)
                return
            exc = val
            if "personal.db" in str(exc) and (target_root / "data").exists() and not (target_root / "data/personal.db").exists():
                if messagebox.askyesno(
                        ui("缺少现有资料库", "Missing archive database"),
                        ui("检测到已有配置，但未找到 personal.db。\n选择「是」将新建空白资料库继续安装；选择「否」取消以便先恢复备份。",
                           "Existing configuration was found without personal.db.\nChoose Yes to create a fresh empty database, or No to restore your backup first."),
                        parent=win):
                    busy = True
                    install_wrap.button.configure(state="disabled")
                    progress_var.set(ui("正在重建空白资料库并完成安装…", "Creating fresh archive and finishing setup…"))
                    Thread(target=worker, args=(True,), daemon=True).start()
                    win.after(100, poll)
                    return
                return
            messagebox.showerror(
                ui("安装未完成", "Installation failed"),
                ui("请检查路径、邮箱，关闭已启用 Memory 的浏览器窗口后重试。",
                   "Check the folder and email, close browser windows using Memory and retry.")
                + "\n" + str(exc),
                parent=win,
            )

        Thread(target=worker, args=(False,), daemon=True).start()
        win.after(100, poll)

    install_wrap = make_button(footer_row, ui("一键安装并自动配置", "Install & Auto-Configure"), finish, ui_ctx, primary=True)
    install_wrap.pack(side="right")
    center_and_lift(win, min_w=px(660))
    if _capture_screenshot is not None:
        win.after(250, lambda: _capture_screenshot(win))
    win.mainloop()


def _installed_browsers():
    browsers = {}
    for name, suffix in (("Chrome", "Google/Chrome/Application/chrome.exe"),
                         ("Edge", "Microsoft/Edge/Application/msedge.exe")):
        for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            folder = os.environ.get(key)
            if folder and (Path(folder) / suffix).is_file():
                browsers[name] = Path(folder) / suffix
                break
    return browsers


def _sharing_status(info, ui):
    """Report permissions separately from evidence of a working connection."""
    group = info.get("group")
    if group == "private":
        return ui("已隔离", "Isolated"), ui("网页与编程分开", "Web separate")
    ps = info.get("profile_settings", {})
    if not (ps.get("chatgpt_bound") or ps.get("gemini_bound")):
        return ui("待绑定", "Link account"), ui("打开网页管理页", "Open manager")
    if not (info.get("workspaces") or any(c.get("mode") in ("capture", "recall")
                                         for c in info.get("clients", {}).values())):
        return ui("待授权", "Set access"), ui("选择编程工具", "Choose tools")
    if not info.get("workspaces"):
        return ui("待验证", "Pending"), ui("暂无同组项目", "No projects yet")
    return ui("已授权", "Allowed"), ui("仅限同组", "Same group only")


def dashboard(root=None, *, _capture_screenshot=None, initial_status="", lang=None):
    """HiDPI Windows 11 Desktop Control Center with spacious tabs and plain-language descriptions."""
    target = Path(root).expanduser().resolve() if root else detect_installed_root()
    lang_pref = _normalize_ui_lang(lang) or read_ui_language(target)
    chinese = _resolve_chinese(target, lang)
    with _use_ui_lang(chinese):
        return _dashboard_window(
            target, lang_pref=lang_pref, chinese=chinese,
            _capture_screenshot=_capture_screenshot, initial_status=initial_status,
        )


def _dashboard_window(target, *, lang_pref, chinese, _capture_screenshot=None, initial_status=""):
    from datetime import datetime
    from queue import SimpleQueue
    from threading import Thread
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from memory import __version__
    from memory.client_config import CLIENTS, configure_clients
    from memory.discovery import sync_authorized_history
    from memory.export import export_zip
    from memory.sync import import_sync_bundle, sync_folder
    from memory.web_sync import import_detected_export, migrate_legacy_chatgpt
    from tools.web_archive.host import Permit
    from tools.web_archive.manager import _coding_status, _resolve_authorized_containers, manage
    from tools.web_archive.ui_style import (
        WARN_BORDER, add_header, apply_style, center_and_lift, enable_hidpi,
        hide_console_window, make_action_row, make_button, make_card, make_tab_bar, make_toggle_row,
    )

    hide_console_window()
    enable_hidpi()
    ui = lambda zh, en: zh if chinese else en

    win = tk.Tk()
    win.withdraw()
    win.resizable(False, False)
    ui_ctx = apply_style(win, title=ui("Memory · 本机记忆控制台", "Memory · Desktop Control Center"),
                         root=target, chinese=chinese)
    px = ui_ctx["px"]
    wrap = ui_ctx["wrap"]

    frame, canvas = _window_content(win, px(18))

    status_var = tk.StringVar(value=initial_status)
    last_info = {}
    syncing_ui = False

    def load_permit():
        permit_path = target / "data/permit.json"
        if not permit_path.is_file():
            return None
        pol = json.loads(permit_path.read_bytes())
        return Permit(permit_path, pol["origin"])

    menu = tk.Menu(win, tearoff=False)

    def open_browser():
        ext_dir = extension_path(target)
        if not ext_dir.is_dir():
            ext_dir = target / "app/_internal" / EXT if (target / "app/_internal" / EXT).is_dir() else target / "app" / EXT
        ext_id = extension_id(ext_dir)
        url = f"chrome-extension://{ext_id}/options.html"
        def launch(name, path):
            try:
                subprocess.Popen([str(path), url])
            except OSError:
                status_var.set(ui(f"无法启动 {name}，请在已加载扩展的浏览器中打开 Memory 图标。",
                                  f"Could not start {name}. Click Memory in the browser where you loaded the extension."))
                return
            status_var.set(ui(f"已请求 {name} 打开管理页。若未打开，请切换到已加载 Memory 的浏览器个人资料，点击扩展图标。",
                              f"Sent a request to {name}. If the manager does not open, switch to the profile with Memory and click the extension icon."))

        def copy(text):
            win.clipboard_clear()
            win.clipboard_append(text)
            status_var.set(ui("已复制管理页地址，请粘贴到已加载 Memory 的浏览器地址栏。", "Paste the copied URL in a browser with Memory installed.")
                           if text == url else ui("已复制扩展目录。请在浏览器的扩展管理页选择「加载已解压的扩展程序」。",
                                                 "Extension path copied. Choose Load unpacked on the browser extensions page."))

        menu.delete(0, "end")
        browsers = _installed_browsers()
        if not browsers:
            menu.add_command(label=ui("未找到 Chrome 或 Edge", "Chrome or Edge not found"), state="disabled")
        for name, path in browsers.items():
            menu.add_command(label=ui(f"用 {name} 打开", f"Open in {name}"), command=lambda n=name, p=path: launch(n, p))
        menu.add_separator()
        menu.add_command(label=ui("复制管理页地址", "Copy manager URL"), command=lambda: copy(url))
        menu.add_command(label=ui("复制扩展目录", "Copy extension path"), command=lambda: copy(str(ext_dir)))
        try:
            menu.tk_popup(*win.winfo_pointerxy())
        finally:
            menu.grab_release()

    def run_bg(working_msg, task_fn, on_ok, btn_wrap=None, on_error=None):
        status_var.set(working_msg)
        if btn_wrap is not None:
            btn_wrap.button.configure(state="disabled")
        q = SimpleQueue()

        def worker():
            try:
                q.put(("ok", task_fn()))
            except Exception as exc:
                q.put(("err", exc))

        def poll():
            if q.empty():
                win.after(100, poll)
                return
            kind, val = q.get()
            if btn_wrap is not None and btn_wrap.winfo_exists():
                btn_wrap.button.configure(state="normal")
            if kind == "err":
                status_var.set("")
                if on_error:
                    on_error()
                messagebox.showerror(ui("操作未完成", "Action failed"), str(val), parent=win)
                return
            on_ok(val)

        Thread(target=worker, daemon=True).start()
        win.after(100, poll)

    def switch_dashboard_lang(next_lang):
        save_ui_language(target, next_lang)
        next_zh = _resolve_chinese(target, next_lang)
        note = (
            ("已切换为跟随系统语言。" if next_zh else "Language set to Auto (system).")
            if next_lang == "auto"
            else ("已切换为中文。" if next_zh else "Switched to English.")
        )
        win.destroy()
        dashboard(target, initial_status=note, lang=next_lang)

    # Top Header with right-side Language, Refresh & Open Browser buttons
    add_header(
        frame,
        ui("Memory · 本机记忆", "Memory · Local AI Memory"),
        f"v{__version__} · {target}",
        ui_ctx,
        root=target,
        right_widget_factory=lambda box: (
            _make_lang_picker(box, lang_pref, chinese, switch_dashboard_lang).pack(side="left", padx=(0, px(8))),
            make_button(box, ui("刷新", "Refresh"), lambda: refresh_stats(announce=True), ui_ctx, small=True).pack(side="left", padx=(0, px(8))),
            make_button(box, ui("打开网页管理页 ▾", "Open Web Manager ▾"), open_browser, ui_ctx, primary=True, small=True).pack(side="left"),
        ),
    )

    # 4 Clean Stat Cards
    stat_row = ttk.Frame(frame)
    stat_row.pack(fill="x", pady=(0, px(12)))
    stat_vars = {}
    stat_sub_vars = {}
    for idx, (key, title_txt) in enumerate((
        ("web", ui("网页对话", "Web chats")),
        ("coding", ui("编程对话", "Coding chats")),
        ("profiles", ui("个人记忆", "Memories")),
        ("group", ui("互通授权", "Sharing access")),
    )):
        stat_row.columnconfigure(idx, weight=1)
        c_out, c_in = make_card(stat_row, px(12))
        c_out.grid(row=0, column=idx, sticky="ew", padx=(0 if idx == 0 else px(8), 0))
        ttk.Label(c_in, text=title_txt, style="StatLbl.TLabel").pack(anchor="w")
        v = tk.StringVar(value="—")
        sub = tk.StringVar(value="")
        stat_vars[key] = v
        stat_sub_vars[key] = sub
        ttk.Label(c_in, textvariable=v, style="StatNum.TLabel").pack(anchor="w", pady=(px(3), 0))
        ttk.Label(c_in, textvariable=sub, style="CardMuted.TLabel").pack(anchor="w", pady=(px(1), 0))

    binding_var = tk.StringVar()
    ttk.Label(frame, textvariable=binding_var, style="Muted.TLabel", wraplength=wrap(620)).pack(anchor="w", pady=(0, px(8)))

    # Dynamic Smart Action Banner (only rendered when legacy ChatGPT or Downloads ZIP detected)
    notice_frame = ttk.Frame(frame)
    notice_frame.pack(fill="x")

    # 3 Spacious Segmented Tabs
    tab_pages = {}
    tab_container = ttk.Frame(frame)

    def switch_tab(key):
        for k, page in tab_pages.items():
            if k == key:
                page.pack(fill="both", expand=True)
            else:
                page.pack_forget()
        win.update_idletasks()
        canvas.yview_moveto(0)
        w = min(max(win.winfo_width(), px(680)), max(480, win.winfo_screenwidth() - 60))
        h = min(win.winfo_reqheight(), max(460, win.winfo_screenheight() - 80))
        win.geometry(f"{w}x{h}")

    _, select_tab = make_tab_bar(
        frame,
        [
            ("actions", ui("常用操作", "Quick Actions")),
            ("settings", ui("开关与设置", "Settings")),
            ("sync", ui("多设备同步与备份", "Sync & Backup")),
        ],
        switch_tab,
        ui_ctx,
    )
    tab_container.pack(fill="both", expand=True)

    # ---------------- TAB 1: Quick Actions (every action explained in 1 clear sentence) ----------------
    page_actions = ttk.Frame(tab_container)
    tab_pages["actions"] = page_actions
    act_card, act_body = make_card(page_actions, px(13))
    act_card.pack(fill="x")

    def do_sync_local():
        def task():
            val = sync_authorized_history()
            permit = load_permit()
            if permit is not None:
                val["containers_resolved"] = _resolve_authorized_containers(permit)
            return val

        run_bg(
            ui("正在扫描并同步本机全部编程历史，请稍候…", "Scanning and syncing local coding history…"),
            task,
            lambda val: (
                refresh_stats(),
                status_var.set(ui(
                    f"编程历史新增 {val['imported']} 条，未变 {val['unchanged']} 条，跳过 {val['skipped']} 条，失败 {val['errors']} 项。",
                    f"Coding history: {val['imported']} new, {val['unchanged']} unchanged, {val['skipped']} skipped, {val['errors']} failed.",
                )),
            ),
            btn_wrap=btn_sync_local,
        )

    def do_repair_clients():
        clients = [k for k, info in last_info.get("clients", {}).items() if info.get("enabled")]
        if not clients:
            status_var.set(ui("没有已启用的编程工具。", "No coding tools are enabled."))
            return

        def work():
            return configure_clients(clients, install_root=target, enabled=True)

        def done(res):
            lock_client_controls(False)
            ok = [k for k, v in res.items() if v == "configured"]
            issues = []
            _report_config_errors(res, issues)
            if issues:
                messagebox.showwarning(ui("配置未完成", "Configuration Incomplete"), "\n".join(issues), parent=win)
            status_var.set(ui(
                f"已重新写入配置：{', '.join(ok) or '无需更新'}（重启对应编程工具后生效）。",
                f"Updated configs for: {', '.join(ok) or 'no changes'} (restart those tools to apply).",
            ))

        lock_client_controls(True)
        run_bg(ui("正在写入编程工具配置…", "Writing coding tool configs…"), work, done,
               on_error=lambda: lock_client_controls(False))

    def open_data_folder():
        data_dir = target / "data"
        if data_dir.is_dir() and hasattr(os, "startfile"):
            os.startfile(str(data_dir))
            status_var.set(ui("已打开本机数据文件夹。", "Opened local data folder."))

    def make_shortcut():
        try:
            lnk = create_desktop_shortcut(target)
            status_var.set(ui("已更新桌面快捷方式：", "Updated Desktop shortcut: ") + str(lnk))
        except Exception as exc:
            messagebox.showerror(ui("创建失败", "Failed"), str(exc), parent=win)

    update_menu = tk.Menu(win, tearoff=False)

    def launch_updater_exe(exe_path):
        exe = Path(exe_path).expanduser().resolve()
        if not exe.is_file() or exe.suffix.lower() != ".exe":
            raise ValueError(_msg("请选择有效的 Memory 更新包（.exe）。", "Select a valid Memory updater (.exe)."))
        if _same_path(exe.parent, target / "app"):
            raise ValueError(_msg("请选择新下载的 Memory 更新包，而不是当前正在运行的程序本身。",
                                  "Choose a newly downloaded Memory updater instead of the installed executable itself."))
        subprocess.Popen([str(exe), "--update", "--reopen"], cwd=str(exe.parent))
        win.destroy()

    def do_update_from_local():
        chosen = filedialog.askopenfilename(
            parent=win,
            title=ui("选择新版 Memory 安装包或更新包 (.exe)", "Select a Memory Setup or Update package (.exe)"),
            filetypes=[("Memory Installer / Updater", "Memory-*.exe"), ("Windows Executable", "*.exe")],
        )
        if not chosen:
            return
        if not messagebox.askyesno(
            ui("原地更新 Memory", "Update Memory in Place"),
            ui(f"即将使用所选更新包原地升级：\n{Path(chosen).name}\n\n全部记忆、账号绑定和本地模型都会保留，升级完成后会自动重新打开本控制台。继续？",
               f"Update Memory in place using:\n{Path(chosen).name}\n\nAll memories, links, and local models will be preserved, and Control Center will reopen automatically. Continue?"),
            parent=win,
        ):
            return
        try:
            launch_updater_exe(chosen)
        except Exception as exc:
            messagebox.showerror(ui("无法启动更新", "Could not start update"), str(exc), parent=win)

    def do_check_github_update():
        use_onnx = has_valid_models(target / "app/_internal/models")
        if not use_onnx:
            try:
                p = load_permit()
                use_onnx = bool(p and p.policy.get("models"))
            except Exception:
                use_onnx = False

        def on_checked(info):
            if not info.get("has_update"):
                status_var.set(ui(f"当前已是最新版本（v{info['current']}）。",
                                  f"You are already on the latest version (v{info['current']})."))
                return
            asset = info.get("asset")
            if not asset:
                if messagebox.askyesno(
                    ui("发现新版本", "Update Available"),
                    ui(f"发现新版本 v{info['latest']}（当前 v{info['current']}），但该发布页未附带 Windows 自动更新包。\n\n是否在浏览器打开发布页手动下载？",
                       f"Version v{info['latest']} is available (current: v{info['current']}), with no automatic Windows package attached.\n\nOpen GitHub Releases in your browser?"),
                    parent=win,
                ):
                    import webbrowser
                    webbrowser.open(info["html_url"])
                return
            size_mb = f"{asset['size'] / (1024 * 1024):.1f} MB" if asset.get("size") else ""
            prompt = ui(
                f"发现新版本 v{info['latest']}（当前 v{info['current']}）。\n"
                f"更新包：{asset['name']}" + (f"（{size_mb}）" if size_mb else "") + "\n\n"
                "现在自动下载校验并原地更新吗？（保留全部记忆、绑定与模型）",
                f"Version v{info['latest']} is available (current: v{info['current']}).\n"
                f"Package: {asset['name']}" + (f" ({size_mb})" if size_mb else "") + "\n\n"
                "Download, verify, and update in place now? (All memories, links, and models are preserved.)",
            )
            if not messagebox.askyesno(ui("发现新版本", "Update Available"), prompt, parent=win):
                status_var.set(ui(f"发现新版本 v{info['latest']}，随时可再点更新。",
                                  f"Version v{info['latest']} is available whenever you're ready."))
                return
            import tempfile
            dl_dir = Path(tempfile.gettempdir()) / "MemoryUpdates"
            run_bg(
                ui(f"正在下载更新包 {asset['name']}，请稍候…", f"Downloading {asset['name']}…"),
                lambda: download_update_asset(
                    info, dl_dir,
                    on_progress=lambda pct: win.after(0, lambda p=pct: status_var.set(
                        ui(f"正在下载更新包 {asset['name']}（{p}%）…", f"Downloading {asset['name']} ({p}%)…")
                    )),
                ),
                lambda path: launch_updater_exe(path),
                btn_wrap=btn_update,
            )

        run_bg(
            ui("正在检查 GitHub 最新版本…", "Checking GitHub Releases…"),
            lambda: check_latest_release(use_onnx=use_onnx),
            on_checked,
            btn_wrap=btn_update,
        )

    def open_update_menu():
        update_menu.delete(0, "end")
        update_menu.add_command(label=ui("在线检查 GitHub 新版", "Check GitHub Releases"), command=do_check_github_update)
        update_menu.add_command(label=ui("从本地安装包原地更新…", "Update from local installer…"), command=do_update_from_local)
        try:
            update_menu.tk_popup(*win.winfo_pointerxy())
        finally:
            update_menu.grab_release()

    make_action_row(
        act_body,
        ui("查看与搜索全部记忆", "Browse & Search All Memories"),
        ui("打开浏览器里的 Memory 管理页，搜聊天记录、编辑个人记忆，或连接 ChatGPT / Gemini。",
           "Open Memory Manager in your browser to search chats, edit memories, and connect ChatGPT or Gemini."),
        ui("选择浏览器 ▾", "Choose browser ▾"),
        open_browser, ui_ctx, primary=True, divider=False,
    )
    btn_update = make_action_row(
        act_body,
        ui("检查与原地更新", "Check & Install Updates"),
        ui(f"当前版本 v{__version__}。在线检查 GitHub 新版，或直接选新版安装包原地升级，不重装、不删数据。",
           f"Current v{__version__}. Check GitHub Releases or pick a local update package to upgrade in place without reinstalling."),
        ui("检查 / 更新 ▾", "Update ▾"),
        open_update_menu, ui_ctx,
    )
    def do_import_history_files():
        from memory.history_dialog import show as show_history_importer
        try:
            show_history_importer("zh-CN" if chinese else "en", parent=win)
            refresh_stats()
            status_var.set(ui("已完成历史文件导入检查。", "Finished history file import."))
        except Exception as exc:
            messagebox.showerror(ui("打开失败", "Failed"), str(exc), parent=win)

    btn_sync_local = make_action_row(
        act_body,
        ui("同步本机编程历史", "Sync Local Coding History"),
        ui("仅同步允许保存的工具和项目。关闭或仅召回期间的对话会跳过。",
           "Sync only tools and projects with permission to save. Skip chats from periods when saving was off."),
        ui("立即同步", "Sync Now"),
        do_sync_local, ui_ctx,
    )
    make_action_row(
        act_body,
        ui("手动导入历史文件 (JSON / ZIP)", "Import History Files (JSON / ZIP)"),
        ui("手动选择 ChatGPT / Gemini 导出的 JSON 或 ZIP，或 Codex / Claude / Antigravity / OpenCode 本地历史文件。",
           "Manually pick ChatGPT/Gemini export JSON/ZIP files or local Codex, Claude Code, Antigravity, and OpenCode transcripts."),
        ui("导入 JSON / ZIP", "Import JSON / ZIP"),
        do_import_history_files, ui_ctx,
    )
    btn_repair = make_action_row(
        act_body,
        ui("重新接入编程工具", "Reconnect Coding Tools"),
        ui("新装了编程工具或换过安装目录后，点此把 Memory 插件重新自动写进它们的配置文件。",
           "Automatically re-write Memory MCP & hook configs into your enabled coding tools."),
        ui("自动修复", "Repair Configs"),
        do_repair_clients, ui_ctx,
    )
    make_action_row(
        act_body,
        ui("打开本机数据目录", "Open Local Data Folder"),
        ui("查看本机数据库和配置文件所在文件夹（所有记录都存在你电脑本地，不会自动上传云端）。",
           "Open the folder holding your local SQLite database and settings on this PC."),
        ui("打开目录", "Open Folder"),
        open_data_folder, ui_ctx,
    )
    make_action_row(
        act_body,
        ui("更新桌面快捷方式", "Update Desktop Shortcut"),
        ui("在桌面重新生成清晰的 Memory 图标，方便随时双击打开本窗口。",
           "Create or refresh the Memory shortcut icon on your Windows Desktop."),
        ui("更新图标", "Update Icon"),
        make_shortcut, ui_ctx,
    )

    # ---------------- TAB 2: Settings (clean vertical toggle rows, zero cramped boxes) ----------------
    page_settings = ttk.Frame(tab_container)
    tab_pages["settings"] = page_settings

    # Sub-card A: Coding tools 2x2
    c_card, c_body = make_card(page_settings, px(13))
    c_card.pack(fill="x", pady=(0, px(8)))
    ttk.Label(c_body, text=ui("编程工具 · 全局授权", "Coding tools · Global permissions"), style="Section.TLabel").pack(anchor="w")
    ttk.Label(c_body, text=_coding_help(ui),
              style="CardMuted.TLabel", wraplength=wrap(580)).pack(anchor="w", pady=(px(2), px(8)))

    labels = _mode_labels(ui)
    client_pickers = {}
    client_notes = {}
    updating_client = False
    coding_grid = ttk.Frame(c_body, style="Card.TFrame")
    coding_grid.pack(fill="x")

    def lock_client_controls(locked):
        # A late enable callback must not reinstate capture after a newer
        # disconnect. Serialize changes that also rewrite client settings.
        nonlocal updating_client
        updating_client = locked
        for key, control in client_pickers.items():
            unknown = last_info.get("clients", {}).get(key, {}).get("mode", "unknown") == "unknown"
            control.configure(state="disabled" if locked or unknown else "readonly")
        btn_repair.button.configure(state="disabled" if locked else "normal")

    def on_toggle_client(client_key):
        if syncing_ui:
            return
        info = last_info["clients"][client_key]
        mode = next(key for key, label in labels.items() if label == client_pickers[client_key].get())
        if mode == info["mode"]:
            return
        enabled = mode != "off"
        permit = load_permit()
        if permit is None:
            client_pickers[client_key].set(labels[info["mode"]])
            return

        def work():
            payload = dict(action="toggleCoding", client=client_key, enabled=enabled, sync=mode == "capture")
            if enabled and mode != info["resume_mode"]:
                payload["mode"] = mode
            return manage(permit, payload)

        def refresh_clients():
            lock_client_controls(False)
            refresh_stats()

        def done(_res):
            refresh_clients()
            issues = []
            _report_config_errors(_res.get("configured", {}), issues)
            if not issues and _res["clients"][client_key]["mode"] != mode:
                issues.append(ui("授权状态未能按要求更改。请核对后重试。",
                                 "Access settings did not change as requested. Verify them and retry."))
            errors = _res.get("synced", {}).get("errors", 0)
            if errors:
                issues.append(ui(f"{errors} 项历史未同步，请在常用操作中重试。",
                                 f"{errors} history items failed to sync. Retry in Quick Actions."))
            if issues:
                status_var.set("")
                messagebox.showwarning(ui("配置未完成", "Configuration Incomplete"), "\n".join(issues), parent=win)
                return
            if not enabled:
                status_var.set(ui(f"已关闭 {client_key} 全局授权。单独设置的项目除外。",
                                  f"Global access for {client_key} is off. Project-specific grants still apply."))
            elif _res.get("configured", {}).get(client_key) == "configured":
                status_var.set(ui(f"{TOOL_NAMES[client_key]} 已设为「{labels[mode]}」，请重启该工具。",
                                  f"{TOOL_NAMES[client_key]} is set to {labels[mode]}. Restart the tool to apply."))
            else:
                status_var.set(ui("已保存授权。自定义环境需自行配置客户端。",
                                  "Access saved. Configure the client in your custom environment."))

        lock_client_controls(True)
        run_bg(
            ui(f"正在更新 {TOOL_NAMES[client_key]} 的授权…", f"Updating {TOOL_NAMES[client_key]} permissions…"),
            work, done, on_error=refresh_clients,
        )

    coding_grid.columnconfigure(2, weight=1)
    for idx, (key, label) in enumerate(TOOL_NAMES.items()):
        ttk.Label(coding_grid, text=label, style="Card.TLabel").grid(row=idx, column=0, sticky="w")
        picker = client_pickers[key] = _mode_picker(coding_grid, labels, (), "unknown")
        picker.configure(state="disabled")
        picker.bind("<<ComboboxSelected>>", lambda _event, k=key: on_toggle_client(k))
        picker.grid(row=idx, column=1, sticky="w", pady=px(3), padx=px(12))
        client_notes[key] = tk.StringVar()
        ttk.Label(coding_grid, textvariable=client_notes[key], style="CardMuted.TLabel",
                  wraplength=wrap(290)).grid(row=idx, column=2, sticky="w")

    # Sub-card B: Sharing & Personal Memory vertical toggles
    s_card, s_body = make_card(page_settings, px(13))
    s_card.pack(fill="x")
    ttk.Label(s_body, text=ui("跨库共享与个人记忆", "Sharing & Personal Memories"), style="Section.TLabel").pack(anchor="w")

    web_share_var = tk.BooleanVar(value=False)
    group_note = tk.StringVar()
    auto_prof_var = tk.BooleanVar(value=False)
    share_gpt_var = tk.BooleanVar(value=False)
    share_gem_var = tk.BooleanVar(value=False)

    def on_toggle_sharing():
        if syncing_ui:
            return
        enabled = web_share_var.get()
        try:
            permit = load_permit()
            if permit is None:
                web_share_var.set(not enabled)
                return
            result = manage(permit, dict(action="setWebGroup", enabled=enabled))
            refresh_stats()
            status_var.set(ui(
                f"已恢复互通组「{result['group']}」。" if enabled else "已关闭与编程工具互通。授权的网页之间仍可接续。",
                f"Restored sharing group “{result['group']}”." if enabled else "Coding tools are isolated. Authorized web chats can still share.",
            ))
        except Exception as exc:
            web_share_var.set(not web_share_var.get())
            messagebox.showerror(ui("设置失败", "Failed"), str(exc), parent=win)

    def on_toggle_profile():
        if syncing_ui:
            return
        try:
            permit = load_permit()
            if permit is None:
                return
            targets = []
            if share_gpt_var.get():
                targets.append("chatgpt")
            if share_gem_var.get():
                targets.append("gemini")
            payload = dict(action="updateProfileSettings", profile_to=targets)
            if permit.gemini_digest:
                payload["auto_profile"] = auto_prof_var.get()
            manage(permit, payload)
            refresh_stats()
            status_var.set(ui("已保存个人记忆设置。", "Saved personal memory preferences."))
        except Exception as exc:
            refresh_stats()
            messagebox.showerror(ui("保存失败", "Save failed"), str(exc), parent=win)

    web_share_cb = make_toggle_row(
        s_body,
        ui("网页与同组编程项目互通", "Share with coding projects in the same group"),
        ui("关闭后网页和编程工具不再相互引用，已授权的网页之间仍可接续。",
           "Turn off to separate coding tools from web chats. Authorized websites can still share with each other."),
        web_share_var, on_toggle_sharing, ui_ctx, divider=False,
    )
    web_share_cb.configure(state="disabled")
    ttk.Label(s_body, textvariable=group_note, style="CardMuted.TLabel", wraplength=wrap(540)).pack(anchor="w")
    auto_prof_cb = make_toggle_row(
        s_body,
        ui("从对话自动整理个人记忆", "Auto-organize personal preferences"),
        ui("自动识别你明确说出的习惯（如“我常用 Windows 11”）；需先在浏览器管理页连接 Gemini。",
           "Extracts clear preferences (e.g. “I use Windows 11”); requires Gemini connected in Browser Manager."),
        auto_prof_var, on_toggle_profile, ui_ctx,
    )
    make_toggle_row(
        s_body,
        ui("在 ChatGPT 自动带入相关个人记忆", "Include matching memories in ChatGPT"),
        ui("在 ChatGPT 提问前，自动附带相关的个人偏好背景，不用每次重复说明。",
           "Automatically attaches relevant personal preferences before sending in ChatGPT."),
        share_gpt_var, on_toggle_profile, ui_ctx,
    )
    share_gem_cb = make_toggle_row(
        s_body,
        ui("在 Gemini 自动带入相关个人记忆", "Include matching memories in Gemini"),
        ui("在 Gemini 提问前，自动附带相关的个人偏好背景（需先连接 Gemini）。",
           "Automatically attaches relevant personal preferences before sending in Gemini (requires Gemini connected)."),
        share_gem_var, on_toggle_profile, ui_ctx,
    )

    # ---------------- TAB 3: Sync & Backup (every transfer mode explained clearly) ----------------
    page_sync = ttk.Frame(tab_container)
    tab_pages["sync"] = page_sync
    sync_card, sync_body = make_card(page_sync, px(13))
    sync_card.pack(fill="x")

    def show_transfer(res):
        refresh_stats()
        totals = res.get("merged", res)
        prefix = ""
        if "merged" in res:
            count = len(res["imported_devices"])
            prefix = ui(f"已导出本机并合并 {count} 台设备。", f"Exported and merged {count} device(s). ")
        status_var.set(prefix + ui(
            f"新增 {totals['imported']} 条消息、{totals['profiles_added']} 条个人记忆。"
            f"跳过 {totals['skipped']} 条消息、{totals['profiles_skipped']} 条个人记忆。",
            f"Added {totals['imported']} messages and {totals['profiles_added']} memories. "
            f"Skipped {totals['skipped']} messages and {totals['profiles_skipped']} memories.",
        ))
        if totals.get("tombstones_deferred"):
            messagebox.showwarning(
                ui("部分撤销未应用", "Pending revocations"),
                ui("有撤销记录待原账号或授权恢复后再次同步。",
                   "Some revocations are pending. Sync again after restoring the original account or permissions."),
                parent=win,
            )

    def do_export():
        stamp = datetime.now().strftime("%Y%m%d")
        chosen = filedialog.asksaveasfilename(
            parent=win,
            title=ui("导出 Memory 迁移包（未加密）", "Export Memory transfer bundle (unencrypted)"),
            defaultextension=".zip",
            initialfile=f"memory-sync-{stamp}.zip",
            filetypes=[("Memory ZIP", "*.zip")],
        )
        if not chosen:
            return
        run_bg(
            ui("正在打包导出已授权的记忆与对话…", "Exporting authorized chats and memories…"),
            lambda: export_zip(chosen, permit=load_permit()),
            lambda m: status_var.set(ui(
                f"已导出未加密迁移包，共 {m['counts']['conversations']} 段对话、{m['counts']['messages']} 条消息、{m['counts']['profile_entries']} 条个人记忆。",
                f"Exported: {m['counts']['conversations']} conversations, {m['counts']['messages']} messages, {m['counts']['profile_entries']} memories.",
            )),
            btn_wrap=btn_export,
        )

    def do_import_sync():
        chosen = filedialog.askopenfilename(
            parent=win,
            title=ui("选择其他设备的 Memory 同步包 (ZIP)", "Select Memory sync bundle (ZIP)"),
            filetypes=[("Memory ZIP", "*.zip")],
        )
        if not chosen:
            return
        run_bg(
            ui("正在合并其他设备的记录…", "Merging records from device bundle…"),
            lambda: import_sync_bundle(chosen, permit=load_permit(), apply=True),
            show_transfer,
            btn_wrap=btn_import_sync,
        )

    def do_sync_folder():
        chosen = filedialog.askdirectory(
            parent=win,
            title=ui("选择共享同步文件夹（OneDrive / Syncthing / U 盘 / 局域网）",
                     "Choose shared sync folder (OneDrive, Syncthing, USB, LAN)"),
            mustexist=False,
        )
        if not chosen:
            return
        run_bg(
            ui("正在与共享文件夹双向同步…", "Running two-way folder sync…"),
            lambda: sync_folder(chosen, permit=load_permit()),
            show_transfer,
            btn_wrap=btn_folder_sync,
        )

    btn_export = make_action_row(
        sync_body,
        ui("导出迁移包 (ZIP)", "Export a Transfer Bundle (ZIP)"),
        ui("ZIP 未加密，可能含有对话、个人记忆和附件。请仅保存在本人信任的设备上。",
           "ZIP files are unencrypted and may contain chats, preferences and attachments. Keep them on trusted devices only."),
        ui("导出 ZIP", "Export ZIP"),
        do_export, ui_ctx, primary=True, divider=False,
    )
    btn_import_sync = make_action_row(
        sync_body,
        ui("导入另一台电脑的同步包 (ZIP)", "Import Bundle from Another Device (ZIP)"),
        ui("只导入你自己的可信迁移包。账号或授权不匹配时会跳过相关记录。",
           "Import only your own trusted ZIP. Records without matching accounts or permissions may be skipped."),
        ui("选择 ZIP 导入", "Import ZIP"),
        do_import_sync, ui_ctx,
    )
    btn_folder_sync = make_action_row(
        sync_body,
        ui("用共享文件夹双向同步", "Two-Way Sync via Shared Folder"),
        ui("每次点击同步一次。请选择仅在自己设备间共享的私有目录，其中会存放未加密的记录。",
           "Runs once per click. Choose a folder shared only between your devices. Files are unencrypted."),
        ui("选择同步目录", "Sync Folder"),
        do_sync_folder, ui_ctx,
    )

    # Dynamic notice actions (async so migrating 1,490 chats never freezes UI!)
    def do_migrate_legacy(btn_wrap=None):
        legacy = last_info.get("legacy_chatgpt") or {}
        permit = load_permit()
        if not permit or not (permit.chatgpt_digest or "").startswith("scope:"):
            messagebox.showwarning(ui("请先核对账号", "Verify Account First"),
                                   ui("请先在浏览器设置中锁定 ChatGPT 个人邮箱和工作区。",
                                      "First lock the personal ChatGPT email and workspace in browser settings."),
                                   parent=win)
            return
        if not messagebox.askyesno(
            ui("合并旧版 ChatGPT 记录", "Link legacy ChatGPT chats"),
            ui(
                f"确认把这 {legacy.get('conversations', 0)} 段旧版 ChatGPT 记录（{legacy.get('messages', 0)} 条消息）"
                "归属到当前已锁定的 ChatGPT 账号和工作区吗？\n\n"
                "授权的同组工具可能会使用这些记录。如含其他账号、学校或其他工作区的内容，请取消。",
                f"Link all {legacy.get('conversations', 0)} legacy ChatGPT chats ({legacy.get('messages', 0)} messages) "
                "to your currently locked ChatGPT account and workspace?\n\n"
                "Authorized tools in the same group may use these chats. Cancel if they include another account, a school or a different workspace.",
            ),
            parent=win,
        ):
            return
        run_bg(
            ui(f"正在合并 {legacy.get('conversations', 0)} 段旧版 ChatGPT 记录，大约需要 10 秒，请稍候…",
               f"Linking {legacy.get('conversations', 0)} legacy ChatGPT chats (about 10 seconds)…"),
            lambda: migrate_legacy_chatgpt(permit),
            lambda res: (
                refresh_stats(),
                status_var.set(ui(
                    f"已将 {res['conversations']} 段旧版 ChatGPT（{res['migrated']} 条消息）归属到当前账号和工作区。",
                    f"Done! Linked {res['conversations']} legacy ChatGPT chats ({res['migrated']} messages) to your locked account.",
                )),
            ),
            btn_wrap=btn_wrap,
        )

    def do_import_detected(file_path, platform, btn_wrap=None):
        run_bg(
            ui("正在自动导入检测到的导出包…", "Importing detected export archive…"),
            lambda: import_detected_export(load_permit(), file_path, platform),
            lambda res: (
                refresh_stats(),
                status_var.set(ui(
                    f"导出包新增 {res.get('imported', 0)} 条消息，未变 {res.get('unchanged', 0)} 条，跳过 {res.get('skipped', 0)} 条。",
                    f"Imported {res.get('imported', 0)} messages, {res.get('unchanged', 0)} unchanged, {res.get('skipped', 0)} skipped.",
                )),
            ),
            btn_wrap=btn_wrap,
        )

    def rebuild_notices(info):
        for child in notice_frame.winfo_children():
            child.destroy()
        legacy = info.get("legacy_chatgpt") or {}
        if legacy.get("conversations", 0) > 0 and legacy.get("scoped"):
            box = tk.Frame(notice_frame, bg=WARN_BORDER, bd=0)
            box.pack(fill="x", pady=(0, px(10)))
            row = ttk.Frame(box, style="Banner.TFrame", padding=px(12))
            row.pack(fill="x", padx=1, pady=1)
            tcol = ttk.Frame(row, style="Banner.TFrame")
            tcol.pack(side="left", fill="x", expand=True, padx=(0, px(12)))
            ttk.Label(
                tcol,
                text=ui(f"发现 {legacy['conversations']} 段旧版 ChatGPT 对话待归属",
                        f"{legacy['conversations']} legacy ChatGPT chats ready to link"),
                style="BannerBold.TLabel",
            ).pack(anchor="w")
            ttk.Label(
                tcol,
                text=ui(f"共 {legacy['messages']} 条消息缺少身份标识。请先核对是否全部属于当前账号与工作区。",
                        f"{legacy['messages']} messages lack identity information. Verify all belong to this account and workspace."),
                style="Banner.TLabel",
                wraplength=wrap(430),
            ).pack(anchor="w", pady=(px(2), 0))
            btn_ref = [None]
            btn_ref[0] = make_button(row, ui("一键合并到当前账号", "Link to Account"),
                                     lambda: do_migrate_legacy(btn_ref[0]), ui_ctx, primary=True, small=True)
            btn_ref[0].pack(side="right", anchor="center")
        for item in (info.get("detected_exports") or [])[:2]:
            box = tk.Frame(notice_frame, bg=WARN_BORDER, bd=0)
            box.pack(fill="x", pady=(0, px(10)))
            row = ttk.Frame(box, style="Banner.TFrame", padding=px(12))
            row.pack(fill="x", padx=1, pady=1)
            site_name = "ChatGPT" if item["platform"] == "chatgpt" else "Gemini"
            tcol = ttk.Frame(row, style="Banner.TFrame")
            tcol.pack(side="left", fill="x", expand=True, padx=(0, px(12)))
            ttk.Label(
                tcol,
                text=ui(f"在下载目录检测到 {site_name} 导出包", f"Detected {site_name} export in Downloads"),
                style="BannerBold.TLabel",
            ).pack(anchor="w")
            description = ui("请核对账号和工作区，文件可能包含私聊。", "Check account and workspace. Private chats may be included.")
            ttk.Label(tcol, text=item["name"] + "\n" + description, style="Banner.TLabel",
                      wraplength=wrap(430)).pack(anchor="w", pady=(px(2), 0))
            btn_ref = [None]
            btn_ref[0] = make_button(row, ui("一键导入", "Import"),
                                     lambda p=item["path"], pl=item["platform"], b=btn_ref: do_import_detected(p, pl, b[0]),
                                     ui_ctx, primary=True, small=True)
            btn_ref[0].pack(side="right", anchor="center")

    def refresh_stats(announce=False):
        nonlocal syncing_ui
        try:
            permit = load_permit()
            if permit is None:
                status_var.set(ui("尚未检测到有效的浏览器许可，请先运行安装向导。",
                                  "No active browser permit found. Run setup first."))
                return
            info = _coding_status(permit)
            last_info.clear()
            last_info.update(info)
            s = info.get("stats") or {}
            g = info.get("group", "default")
            stat_vars["web"].set(ui(f"{s.get('web_conversations', 0)} 段", str(s.get("web_conversations", 0))))
            stat_sub_vars["web"].set(ui(f"{s.get('web_messages', 0)} 条消息", f"{s.get('web_messages', 0)} msgs"))
            stat_vars["coding"].set(ui(f"{s.get('coding_conversations', 0)} 段", str(s.get("coding_conversations", 0))))
            stat_sub_vars["coding"].set(ui(f"{info.get('workspaces', 0)} 个项目", f"{info.get('workspaces', 0)} projects"))
            stat_vars["profiles"].set(ui(f"{s.get('profiles', 0)} 条", str(s.get("profiles", 0))))
            stat_sub_vars["profiles"].set(ui("长期偏好", "preferences"))
            title, desc = _sharing_status(info, ui)
            stat_vars["group"].set(title)
            stat_sub_vars["group"].set(desc)

            syncing_ui = True
            try:
                clients = info.get("clients") or {}
                for k in CLIENTS:
                    tool = clients[k]
                    mode, previous = tool["mode"], tool["resume_mode"]
                    choices = ["off", "recall", "capture"]
                    if previous == "manual":
                        choices.insert(1, "manual")
                    client_pickers[k].configure(values=[labels[m] for m in choices])
                    client_pickers[k].set(labels[mode])
                    details = []
                    if mode == "off" and previous:
                        details.append(ui(f"上次：{labels[previous]}", f"Last: {labels[previous]}"))
                    if tool.get("manual_save"):
                        details.append(ui("允许手动保存", "Manual saves allowed"))
                    on, off = tool["project_enabled"], tool["project_disabled"]
                    if on or off:
                        details.append(ui(f"项目例外：{on} 开 / {off} 关", f"Overrides: {on} on / {off} off"))
                    client_notes[k].set(" · ".join(details))
                lock_client_controls(updating_client)
                web_share_var.set(g != "private")
                resume = info["resume_group"]
                web_share_cb.configure(state="disabled" if resume == "private" else "normal")
                if resume == "private":
                    group_note.set(ui("原分组无法读取，已保持隔离。请检查分组设置。",
                                      "Previous group is unreadable. Sharing stays off. Check group settings."))
                elif g == "private":
                    group_note.set(ui(f"重新开启将恢复「{resume}」组。", f"Turning this on restores group “{resume}”."))
                else:
                    group_note.set(ui(f"当前互通组：{g}", f"Current group: {g}"))
                ps = info.get("profile_settings") or {}
                has_gem = bool(ps.get("gemini_bound"))
                gpt = (ui("已绑定账号和工作区", "Account and workspace linked") if ps.get("chatgpt_bound")
                       else ui("仅锁定资料，待绑定工作区", "Profile only, link workspace") if ps.get("chatgpt_profile")
                       else ui("未绑定", "Not linked"))
                gem = ui("已绑定", "Linked") if has_gem else ui("未绑定", "Not linked")
                binding_var.set(ui(f"ChatGPT：{gpt}　·　Gemini：{gem}。请在网页管理页查看采集状态。",
                                   f"ChatGPT: {gpt}  ·  Gemini: {gem}. Check capture status in the web manager."))
                targets = ps.get("profile_to") or []
                auto_prof_var.set(bool(ps.get("auto_profile")))
                share_gpt_var.set("chatgpt" in targets)
                share_gem_var.set("gemini" in targets)
                auto_prof_cb.configure(state="normal" if has_gem else "disabled")
                share_gem_cb.configure(state="normal" if has_gem else "disabled")
            finally:
                syncing_ui = False
            rebuild_notices(info)
            if announce:
                status_var.set(ui("状态已刷新。", "Status refreshed."))
        except Exception as exc:
            status_var.set(ui("读取状态失败：", "Status unavailable: ") + str(exc))

    # Bottom status bar
    ttk.Label(frame, textvariable=status_var, style="StatusOk.TLabel", wraplength=wrap(620)).pack(anchor="w", pady=(px(10), 0))

    refresh_stats()
    select_tab("actions")
    center_and_lift(win, min_w=px(680))
    if _capture_screenshot is not None:
        win.after(250, lambda: _capture_screenshot(win, select_tab))
    win.mainloop()


if __name__ == "__main__":
    if sys.argv[1:] == ["history"]:
        from memory.history_dialog import show
        show()
    elif sys.argv[1:2] == ["coding"]:
        from memory.coding import main
        main(sys.argv[2:])
    elif sys.argv[1:2] == ["--open"]:
        open_root = None
        open_status = ""
        open_lang = None
        i = 2
        while i < len(sys.argv):
            arg = sys.argv[i]
            if arg == "--status" and i + 1 < len(sys.argv):
                open_status = sys.argv[i + 1]
                i += 2
            elif arg == "--lang" and i + 1 < len(sys.argv):
                open_lang = sys.argv[i + 1]
                i += 2
            elif not arg.startswith("--") and open_root is None:
                open_root = arg
                i += 1
            else:
                i += 1
        dashboard(open_root, initial_status=open_status, lang=open_lang)
    elif sys.argv[1:2] == ["--shortcut"]:
        lnk = create_desktop_shortcut(sys.argv[2] if len(sys.argv) > 2 else detect_installed_root())
        print(lnk)
    elif len(sys.argv) > 1 and sys.argv[1].startswith("chrome-extension://"):
        serve(Path(sys.executable).resolve().parent.parent / "data/permit.json",
              sys.argv[1], sys.stdin.buffer, sys.stdout.buffer)
    elif sys.argv[1:] == []:
        # Launching the installed Memory.exe opens the Desktop Control Center;
        # launching the extracted installer Memory.exe opens the setup wizard.
        installed_root = Path(sys.executable).resolve().parent.parent
        if FROZEN and (installed_root / ".memory-desktop").is_file() and (installed_root / "app").is_dir():
            dashboard(installed_root)
        else:
            wizard(False)
    elif sys.argv[1:2] == ["--update"]:
        flags = set(sys.argv[2:])
        positional = [a for a in sys.argv[2:] if not a.startswith("--")]
        target_arg = positional[0] if positional else None
        if "--quiet" in flags:
            try:
                res = update_existing(target_arg)
                print(json.dumps(res, ensure_ascii=False))
            except Exception as exc:
                print(str(exc), file=sys.stderr)
                raise SystemExit(1)
        else:
            wizard(False, auto_update=True, reopen_dashboard="--reopen" in flags)
    elif sys.argv[1:] == ["--uninstall"]:
        wizard(True)
    else:
        raise SystemExit(2)
