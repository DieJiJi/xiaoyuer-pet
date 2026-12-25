# whitelist.py
"""
小鱼儿桌宠 包2 —— open_app 动作执行器（白名单）。

安全原则：
  - 只允许 config.json 中 whitelist.apps 显式登记的软件；名字不做模糊匹配。
  - 只接受绝对路径的 .exe；拒绝 .lnk/.bat/.cmd/.ps1/.vbs 等需要解释器或 shell 的目标。
  - 内置禁区（命令行、脚本宿主、注册表、系统设置、磁盘工具等）即使被配置也会拒绝。
  - 启动参数只能来自配置（固定列表），云端传来的 name 绝不拼进命令行。
  - 永远 subprocess.Popen([...], shell=False)。

配置示例（config.json -> whitelist）：
  {
    "apps": {
      "记事本": "C:\\Windows\\System32\\notepad.exe",
      "steam": {"path": "C:\\Program Files (x86)\\Steam\\steam.exe", "args": ["-silent"]}
    },
    "aliases": {"notepad": "记事本"},
    "cooldown_sec": 3.0
  }
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import ntpath
import os
import subprocess
import sys
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional

log = logging.getLogger("whitelist")

ACTION_TYPE_OPEN_APP = "open_app"
ACTION_TYPE_CLOSE_APP = "close_app"
ACTION_TYPE_FOCUS_APP = "focus_app"
ACTION_TYPE_MINIMIZE_APP = "minimize_app"
MAX_NAME_LEN = 64
DEFAULT_GRACEFUL_CLOSE_TIMEOUT_SEC = 3.0
DEFAULT_TERMINATE_WAIT_SEC = 1.0
DEFAULT_CLOSE_POLL_INTERVAL_SEC = 0.15

# 即使写进配置也拒绝执行的可执行文件（小写文件名）。
# 对应 DESIGN.md 红线：支付/设置/删除禁区，以及任何可执行任意命令的宿主。
DENY_EXE_NAMES = frozenset({
    "cmd.exe", "powershell.exe", "powershell_ise.exe", "pwsh.exe", "wt.exe",
    "bash.exe", "wsl.exe", "conhost.exe",
    "wscript.exe", "cscript.exe", "mshta.exe", "rundll32.exe", "regsvr32.exe",
    "msiexec.exe", "installutil.exe", "msbuild.exe", "certutil.exe", "bitsadmin.exe",
    "regedit.exe", "regedt32.exe", "reg.exe", "gpedit.exe", "mmc.exe",
    "control.exe", "systemsettings.exe", "sysdm.cpl", "taskmgr.exe", "taskkill.exe",
    "diskpart.exe", "format.com", "format.exe", "cipher.exe", "vssadmin.exe",
    "bcdedit.exe", "shutdown.exe", "schtasks.exe", "sc.exe", "net.exe", "net1.exe",
    "netsh.exe", "icacls.exe", "takeown.exe", "explorer.exe",
})
ALLOWED_SUFFIXES = (".exe",)


@dataclass(slots=True)
class AppEntry:
    name: str
    path: str
    args: tuple[str, ...] = ()
    cwd: Optional[str] = None


@dataclass(slots=True)
class OpenResult:
    ok: bool
    name: str
    reason: str = ""
    pid: Optional[int] = None


@dataclass(slots=True)
class ProcessRecord:
    pid: int
    ppid: int
    exe_name: str
    exe_path: Optional[str] = None


@dataclass(slots=True)
class CloseResult:
    ok: bool
    name: str
    reason: str = ""
    method: str = ""
    closed_pids: tuple[int, ...] = ()
    remaining_pids: tuple[int, ...] = ()


@dataclass(slots=True)
class WindowResult:
    ok: bool
    name: str
    reason: str = ""
    hwnd_count: int = 0


class WindowsProcessController:
    """
    纯标准库 ctypes Win32 进程控制器（不依赖 psutil，不经由系统命令行或 taskkill.exe）：
    - CreateToolhelp32Snapshot + QueryFullProcessImageNameW 枚举并匹配白名单应用进程树；
    - EnumWindows + PostMessageW(WM_CLOSE) 优雅关闭顶层窗口；
    - TerminateProcess 终止超时仍存活的进程树。
    """

    _TH32CS_SNAPPROCESS = 0x00000002
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_SYNCHRONIZE = 0x00100000
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _WM_CLOSE = 0x0010
    _SW_SHOW = 5
    _SW_MINIMIZE = 6
    _SW_RESTORE = 9
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    def list_processes(self) -> list[ProcessRecord]:
        if sys.platform != "win32":
            return []

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        snap = kernel32.CreateToolhelp32Snapshot(self._TH32CS_SNAPPROCESS, 0)
        if not snap or snap == self._INVALID_HANDLE_VALUE:
            return []

        records: list[ProcessRecord] = []
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                ppid = int(entry.th32ParentProcessID)
                exe_name = str(entry.szExeFile or "")
                exe_path = self._query_process_path(pid) if pid > 0 else None
                records.append(ProcessRecord(pid=pid, ppid=ppid, exe_name=exe_name, exe_path=exe_path))
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)
        return records

    def _query_process_path(self, pid: int) -> Optional[str]:
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = kernel32.OpenProcess(self._PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            buf_len = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(buf_len.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                return buf.value or None
            return None
        finally:
            kernel32.CloseHandle(handle)

    def request_graceful_close(self, pids: set[int]) -> int:
        if sys.platform != "win32" or not pids:
            return 0
        user32 = ctypes.windll.user32
        sent = 0
        enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd: int, _lparam: int) -> bool:
            nonlocal sent
            proc_id = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
            if int(proc_id.value) in pids:
                if user32.PostMessageW(hwnd, self._WM_CLOSE, 0, 0):
                    sent += 1
            return True

        cb = enum_proc_type(_cb)
        user32.EnumWindows(cb, 0)
        return sent

    def terminate_pid(self, pid: int) -> bool:
        if sys.platform != "win32" or pid <= 0:
            return False
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = kernel32.OpenProcess(self._PROCESS_TERMINATE | self._PROCESS_SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            return bool(kernel32.TerminateProcess(handle, 1))
        finally:
            kernel32.CloseHandle(handle)

    def _find_top_windows(self, pids: set[int], *, visible_only: bool = True) -> list[int]:
        if sys.platform != "win32" or not pids:
            return []
        user32 = ctypes.windll.user32
        scored: list[tuple[tuple[int, int, int, int, int], int]] = []
        enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        GWL_EXSTYLE = -20
        WS_EX_TOOLWINDOW = 0x00000080
        GW_OWNER = 4

        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", wintypes.LONG),
                ("top", wintypes.LONG),
                ("right", wintypes.LONG),
                ("bottom", wintypes.LONG),
            ]

        def _cb(hwnd: int, _lparam: int) -> bool:
            proc_id = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
            if int(proc_id.value) in pids:
                is_vis = bool(user32.IsWindowVisible(hwnd))
                if not visible_only or is_vis:
                    title_len = int(user32.GetWindowTextLengthW(hwnd) or 0)
                    if title_len > 0 or is_vis:
                        ex_style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE) or 0)
                        is_tool = bool(ex_style & WS_EX_TOOLWINDOW)
                        has_owner = bool(user32.GetWindow(hwnd, GW_OWNER))
                        rect = _RECT()
                        area = 0
                        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                            w = max(0, int(rect.right - rect.left))
                            h = max(0, int(rect.bottom - rect.top))
                            area = w * h
                        # 优先选择可见、有标题、非工具窗、无 owner、面积更大的主窗口（适配 Electron 多窗口）
                        score = (
                            1 if is_vis else 0,
                            1 if (not is_tool and not has_owner) else 0,
                            1 if title_len > 0 else 0,
                            1 if not user32.IsIconic(hwnd) else 0,
                            area,
                        )
                        scored.append((score, int(hwnd)))
            return True

        cb = enum_proc_type(_cb)
        user32.EnumWindows(cb, 0)
        scored.sort(key=lambda item: item[0], reverse=True)
        return [hwnd for _score, hwnd in scored]

    def focus_pids(self, pids: set[int]) -> int:
        if sys.platform != "win32" or not pids:
            return 0
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnds = self._find_top_windows(pids, visible_only=True)
        if not hwnds:
            hwnds = self._find_top_windows(pids, visible_only=False)
        if not hwnds:
            return 0

        hwnd = hwnds[0]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, self._SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, self._SW_SHOW)

        def _is_target_foreground() -> bool:
            fg = int(user32.GetForegroundWindow() or 0)
            if not fg:
                return False
            if fg == hwnd:
                return True
            fg_pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid))
            return int(fg_pid.value) in pids

        def _attempt_set_foreground() -> None:
            fg_hwnd = user32.GetForegroundWindow()
            cur_tid = kernel32.GetCurrentThreadId()
            fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
            target_tid = user32.GetWindowThreadProcessId(hwnd, None)

            attached_fg = False
            attached_target = False
            try:
                if hasattr(user32, "AllowSetForegroundWindow"):
                    user32.AllowSetForegroundWindow(0xFFFFFFFF)
                if fg_tid and fg_tid != cur_tid:
                    attached_fg = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
                if target_tid and target_tid != cur_tid:
                    attached_target = bool(user32.AttachThreadInput(target_tid, cur_tid, True))
                user32.BringWindowToTop(hwnd)
                user32.SetForegroundWindow(hwnd)
            finally:
                if attached_target:
                    user32.AttachThreadInput(target_tid, cur_tid, False)
                if attached_fg:
                    user32.AttachThreadInput(fg_tid, cur_tid, False)

        _attempt_set_foreground()
        if not _is_target_foreground():
            # 若受 Windows 前台锁阻挡，发一次零副作用 ALT 轻触再重试
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 0x0002, 0)
            _attempt_set_foreground()

        deadline = time.monotonic() + 0.18
        while time.monotonic() < deadline:
            if _is_target_foreground():
                return 1
            time.sleep(0.02)
        return 1 if _is_target_foreground() else 0

    def minimize_pids(self, pids: set[int]) -> int:
        if sys.platform != "win32" or not pids:
            return 0
        user32 = ctypes.windll.user32
        hwnds = self._find_top_windows(pids, visible_only=True)
        if not hwnds:
            return 0
        minimized = 0
        for hwnd in hwnds:
            user32.ShowWindow(hwnd, self._SW_MINIMIZE)
            minimized += 1
        return minimized


def _is_path_under_dir(path: str, parent_dir: str) -> bool:
    if not path or not parent_dir:
        return False
    norm_p = os.path.normcase(ntpath.normpath(path))
    norm_d = os.path.normcase(ntpath.normpath(parent_dir))
    if norm_p == norm_d:
        return True
    sep = "\\" if "\\" in norm_d or ":" in norm_d else os.sep
    prefix = norm_d if norm_d.endswith(sep) else norm_d + sep
    return norm_p.startswith(prefix)


_SHARED_SYSTEM_DIR_NAMES = frozenset({
    "windows", "system32", "syswow64", "program files", "program files (x86)",
    "programdata", "users", "temp", "tmp", "bin", "usr", "local", "sbin",
})


def _is_dedicated_app_dir(parent_dir: str) -> bool:
    """
    判断目录是否为独立应用安装目录（如 D:\\DaMoXin\\Doubao），
    排除系统公共目录（C:\\Windows\\System32、Program Files 根、盘符根等），
    避免把同目录下无关的系统工具误判为目标应用的子进程。
    """
    if not parent_dir:
        return False
    norm_d = os.path.normcase(ntpath.normpath(parent_dir)).rstrip("\\/")
    if not norm_d or len(norm_d) <= 3:  # 如 C: 或 /
        return False
    base = ntpath.basename(norm_d).casefold()
    if not base or base in _SHARED_SYSTEM_DIR_NAMES:
        return False
    parent_base = ntpath.basename(ntpath.dirname(norm_d)).casefold()
    if parent_base in ("windows", "system32", "syswow64"):
        return False
    return True


def _find_matching_process_tree(
    entry: AppEntry,
    procs: list[ProcessRecord],
    *,
    exclude_pids: set[int],
) -> list[int]:
    """
    从进程快照中定位白名单应用的进程及其后代进程树：
    - 精确路径匹配（norm_proc_path == target_path）；
    - 安装目录（含子目录，如 Doubao\\Doubao.exe -> Doubao\\app\\Doubao.exe）同名 exe 匹配；
    - 独立应用安装目录内的同包辅助进程（helper/updater/renderer 等，排除内置禁区）；
    - 路径不可读（权限受限 exe_path is None）但 exe 名匹配时仍纳入候选，以便如实汇报 access_denied。
    返回按“子进程优先、父进程在后”排序的 PID 列表，绝不包含 exclude_pids。
    """
    target_path = os.path.normcase(ntpath.normpath(entry.path))
    target_dir = os.path.normcase(ntpath.dirname(target_path))
    target_exe = ntpath.basename(target_path).casefold()
    dedicated_dir = _is_dedicated_app_dir(target_dir)

    children_map: dict[int, list[int]] = {}
    for p in procs:
        if p.pid <= 0 or p.pid in exclude_pids:
            continue
        children_map.setdefault(p.ppid, []).append(p.pid)

    root_pids: list[int] = []
    for p in procs:
        if p.pid <= 0 or p.pid in exclude_pids:
            continue
        proc_exe = p.exe_name.casefold()
        if proc_exe in DENY_EXE_NAMES:
            continue
        exe_matches = proc_exe == target_exe
        if p.exe_path:
            norm_proc_path = os.path.normcase(ntpath.normpath(p.exe_path))
            if norm_proc_path == target_path:
                root_pids.append(p.pid)
            elif exe_matches and _is_path_under_dir(norm_proc_path, target_dir):
                root_pids.append(p.pid)
            elif dedicated_dir and _is_path_under_dir(norm_proc_path, target_dir):
                root_pids.append(p.pid)
        elif exe_matches:
            root_pids.append(p.pid)

    if not root_pids:
        return []

    # 广度优先收集完整进程树，并反转顺序使后代进程排在父进程之前
    ordered: list[int] = []
    seen: set[int] = set()
    queue = list(root_pids)
    while queue:
        pid = queue.pop(0)
        if pid in seen or pid in exclude_pids:
            continue
        seen.add(pid)
        ordered.append(pid)
        for child_pid in children_map.get(pid, ()):
            if child_pid not in seen and child_pid not in exclude_pids:
                queue.append(child_pid)

    ordered.reverse()
    return ordered


def normalize_name(name: Any) -> str:
    """NFKC + casefold + 去空白；不做任何模糊/拼音匹配。"""
    if not isinstance(name, str):
        return ""
    s = unicodedata.normalize("NFKC", name).casefold()
    return "".join(s.split())


def _is_abs_windows_or_posix(path: str) -> bool:
    return ntpath.isabs(path) or os.path.isabs(path)


def validate_exe_path(path: Any, *, check_exists: bool = True) -> Optional[str]:
    """返回拒绝原因；合法时返回 None。"""
    if not isinstance(path, str) or not path.strip():
        return "path must be a non-empty string"
    p = path.strip()
    if any(c in p for c in ('"', "\n", "\r", "\x00", "|", "&", "<", ">", "^")):
        return "path contains forbidden characters"
    if not _is_abs_windows_or_posix(p):
        return "path must be absolute"
    base = ntpath.basename(p).casefold()
    if not base.endswith(ALLOWED_SUFFIXES):
        return "only .exe targets are allowed"
    if base in DENY_EXE_NAMES:
        return f"{base} is in the built-in deny list"
    if check_exists and not os.path.isfile(p):
        return "file does not exist"
    return None


def _default_creationflags() -> int:
    if sys.platform == "win32":
        return getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200
        )
    return 0


@dataclass
class AppWhitelist:
    entries: dict[str, AppEntry] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    cooldown_sec: float = 3.0
    check_exists: bool = True
    popen: Callable[..., Any] = subprocess.Popen
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    process_controller: Any = field(default_factory=WindowsProcessController)
    _last_open: dict[str, float] = field(default_factory=dict)
    _last_close: dict[str, float] = field(default_factory=dict)

    # ---------- 构建 ----------

    @classmethod
    def from_config(
        cls,
        cfg: Optional[Mapping[str, Any]],
        *,
        popen: Callable[..., Any] = subprocess.Popen,
        check_exists: bool = True,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        process_controller: Any = None,
    ) -> "AppWhitelist":
        cfg = cfg or {}
        wl = cls(
            cooldown_sec=float(cfg.get("cooldown_sec", 3.0) or 0.0),
            check_exists=check_exists,
            popen=popen,
            clock=clock,
            sleep=sleep,
            process_controller=process_controller or WindowsProcessController(),
        )
        apps = cfg.get("apps") or {}
        if not isinstance(apps, Mapping):
            log.warning("whitelist.apps must be an object, ignored")
            apps = {}
        for raw_name, spec in apps.items():
            wl.add(raw_name, spec)
        aliases = cfg.get("aliases") or {}
        if isinstance(aliases, Mapping):
            for alias, target in aliases.items():
                a, t = normalize_name(alias), normalize_name(target)
                if a and t in wl.entries:
                    wl.aliases[a] = t
                else:
                    log.warning("alias %r -> %r ignored (target not whitelisted)", alias, target)
        return wl

    def add(self, raw_name: Any, spec: Any) -> bool:
        key = normalize_name(raw_name)
        if not key or len(key) > MAX_NAME_LEN:
            log.warning("whitelist entry %r ignored: bad name", raw_name)
            return False
        if isinstance(spec, str):
            path, args, cwd = spec, [], None
        elif isinstance(spec, Mapping):
            path, args, cwd = spec.get("path"), spec.get("args") or [], spec.get("cwd")
        else:
            log.warning("whitelist entry %r ignored: bad spec", raw_name)
            return False
        if not isinstance(args, (list, tuple)) or not all(isinstance(a, str) for a in args):
            log.warning("whitelist entry %r ignored: args must be a list of strings", raw_name)
            return False
        if cwd is not None and not isinstance(cwd, str):
            log.warning("whitelist entry %r ignored: cwd must be a string", raw_name)
            return False
        reason = validate_exe_path(path, check_exists=self.check_exists)
        if reason:
            log.warning("whitelist entry %r ignored: %s", raw_name, reason)
            return False
        self.entries[key] = AppEntry(str(raw_name), path.strip(), tuple(args), cwd)
        return True

    # ---------- 查询 ----------

    def resolve(self, name: Any) -> Optional[AppEntry]:
        key = normalize_name(name)
        if not key or len(key) > MAX_NAME_LEN:
            return None
        key = self.aliases.get(key, key)
        return self.entries.get(key)

    def names(self) -> list[str]:
        return [e.name for e in self.entries.values()]

    # ---------- 执行 ----------

    def open_app(self, name: Any) -> OpenResult:
        shown = name if isinstance(name, str) else repr(name)
        entry = self.resolve(name)
        if entry is None:
            log.warning("open_app rejected: %r not in whitelist", shown)
            return OpenResult(False, shown, "not_whitelisted")

        # 执行前再校验一次（防止配置加载后文件被替换/删除）
        reason = validate_exe_path(entry.path, check_exists=self.check_exists)
        if reason:
            log.warning("open_app rejected: %r %s", entry.name, reason)
            return OpenResult(False, entry.name, f"invalid_path: {reason}")

        key = normalize_name(entry.name)
        now = self.clock()
        last = self._last_open.get(key)
        if last is not None and self.cooldown_sec > 0 and now - last < self.cooldown_sec:
            return OpenResult(False, entry.name, "cooldown")

        argv = [entry.path, *entry.args]
        cwd = entry.cwd or ntpath.dirname(entry.path) or None
        try:
            proc = self.popen(
                argv,
                shell=False,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=_default_creationflags(),
            )
        except (OSError, ValueError) as exc:
            log.error("open_app failed: %r %s", entry.name, exc)
            return OpenResult(False, entry.name, f"launch_failed: {type(exc).__name__}")
        self._last_open[key] = now
        pid = getattr(proc, "pid", None)
        log.info("open_app ok: %r pid=%s", entry.name, pid)
        return OpenResult(True, entry.name, "ok", pid)

    def close_app(
        self,
        name: Any,
        *,
        graceful_timeout_sec: float = DEFAULT_GRACEFUL_CLOSE_TIMEOUT_SEC,
        terminate_wait_sec: float = DEFAULT_TERMINATE_WAIT_SEC,
        poll_interval_sec: float = DEFAULT_CLOSE_POLL_INTERVAL_SEC,
    ) -> CloseResult:
        """
        安全关闭白名单中的应用：
        1. 严格校验应用在白名单中且不在内置禁区，绝不关闭自身或父进程；
        2. 先向匹配进程树的顶层窗口发送 WM_CLOSE 优雅关闭并等待退出；
        3. 超时（或纯后台无窗口驻留）后终止剩余进程树，并复核是否真正退出；
        4. 诚实返回实际结果（closed_gracefully / terminated / not_running / still_running / access_denied）。
        """
        shown = name if isinstance(name, str) else repr(name)
        entry = self.resolve(name)
        if entry is None:
            log.warning("close_app rejected: %r not in whitelist", shown)
            return CloseResult(False, shown, "not_whitelisted")

        reason = validate_exe_path(entry.path, check_exists=False)
        if reason:
            log.warning("close_app rejected: %r %s", entry.name, reason)
            return CloseResult(False, entry.name, f"invalid_path: {reason}")

        key = normalize_name(entry.name)
        now = self.clock()
        last = self._last_close.get(key)
        if last is not None and self.cooldown_sec > 0 and now - last < self.cooldown_sec:
            return CloseResult(False, entry.name, "cooldown")

        exclude_pids = {os.getpid()}
        try:
            ppid = os.getppid()
            if ppid > 0:
                exclude_pids.add(ppid)
        except Exception:
            pass

        ctrl = self.process_controller
        initial_procs = ctrl.list_processes()
        target_pids = _find_matching_process_tree(entry, initial_procs, exclude_pids=exclude_pids)
        if not target_pids:
            log.info("close_app %r: not running", entry.name)
            return CloseResult(False, entry.name, "not_running")

        all_seen: list[int] = list(target_pids)
        all_seen_set: set[int] = set(target_pids)

        # 阶段 1：尝试优雅关闭顶层窗口
        sent_windows = ctrl.request_graceful_close(set(target_pids))
        graceful_timeout = max(0.0, float(graceful_timeout_sec))
        poll = max(0.01, float(poll_interval_sec))

        if sent_windows > 0 and graceful_timeout > 0:
            deadline = self.clock() + graceful_timeout
            while True:
                alive = _find_matching_process_tree(entry, ctrl.list_processes(), exclude_pids=exclude_pids)
                if not alive:
                    self._last_close[key] = self.clock()
                    log.info("close_app ok (graceful): %r pids=%s", entry.name, all_seen)
                    return CloseResult(
                        ok=True,
                        name=entry.name,
                        reason="closed_gracefully",
                        method="graceful",
                        closed_pids=tuple(all_seen),
                        remaining_pids=(),
                    )
                if self.clock() >= deadline:
                    break
                self.sleep(min(poll, max(0.0, deadline - self.clock())))

        # 阶段 2：优雅关闭超时或纯后台无窗口驻留 -> 终止剩余进程树
        remaining_before_kill = _find_matching_process_tree(entry, ctrl.list_processes(), exclude_pids=exclude_pids)
        if not remaining_before_kill:
            self._last_close[key] = self.clock()
            log.info("close_app ok (graceful): %r pids=%s", entry.name, all_seen)
            return CloseResult(
                ok=True,
                name=entry.name,
                reason="closed_gracefully",
                method="graceful",
                closed_pids=tuple(all_seen),
                remaining_pids=(),
            )

        for pid in remaining_before_kill:
            if pid not in all_seen_set:
                all_seen_set.add(pid)
                all_seen.append(pid)

        terminate_failures = 0
        remaining_after: list[int] = remaining_before_kill
        wait_sec = max(0.0, float(terminate_wait_sec))

        # 最多 2 轮终止：应对第一轮刚杀完主进程时守护进程拉起新子进程的情况
        for _round in range(2):
            for pid in remaining_after:
                if pid not in all_seen_set:
                    all_seen_set.add(pid)
                    all_seen.append(pid)
                if not ctrl.terminate_pid(pid):
                    terminate_failures += 1

            term_deadline = self.clock() + wait_sec
            while True:
                remaining_after = _find_matching_process_tree(entry, ctrl.list_processes(), exclude_pids=exclude_pids)
                if not remaining_after or self.clock() >= term_deadline:
                    break
                self.sleep(min(poll, max(0.0, term_deadline - self.clock())))

            if not remaining_after:
                break
            # 若所有残留进程都已确认权限拒绝，无需重复尝试
            if terminate_failures >= len(remaining_after) and _round == 0:
                break

        self._last_close[key] = self.clock()
        rem_set = set(remaining_after)
        closed = tuple(p for p in all_seen if p not in rem_set)

        if not remaining_after:
            log.info("close_app ok (terminated): %r pids=%s", entry.name, closed)
            return CloseResult(
                ok=True,
                name=entry.name,
                reason="terminated",
                method="terminated",
                closed_pids=closed,
                remaining_pids=(),
            )

        fail_reason = "access_denied" if terminate_failures > 0 else "still_running"
        log.warning(
            "close_app incomplete: %r reason=%s closed=%s remaining=%s",
            entry.name,
            fail_reason,
            closed,
            remaining_after,
        )
        return CloseResult(
            ok=False,
            name=entry.name,
            reason=fail_reason,
            method="terminated",
            closed_pids=closed,
            remaining_pids=tuple(remaining_after),
        )

    def _exclude_self_pids(self) -> set[int]:
        exclude_pids = {os.getpid()}
        try:
            ppid = os.getppid()
            if ppid > 0:
                exclude_pids.add(ppid)
        except Exception:
            pass
        return exclude_pids

    def focus_app(self, name: Any) -> WindowResult:
        """将白名单中正在运行的应用窗口置前聚焦（ctypes user32，绝不操作白名单外应用）。"""
        shown = name if isinstance(name, str) else repr(name)
        entry = self.resolve(name)
        if entry is None:
            log.warning("focus_app rejected: %r not in whitelist", shown)
            return WindowResult(False, shown, "not_whitelisted", 0)

        reason = validate_exe_path(entry.path, check_exists=False)
        if reason:
            log.warning("focus_app rejected: %r %s", entry.name, reason)
            return WindowResult(False, entry.name, f"invalid_path: {reason}", 0)

        ctrl = self.process_controller
        procs = ctrl.list_processes()
        target_pids = _find_matching_process_tree(entry, procs, exclude_pids=self._exclude_self_pids())
        if not target_pids:
            log.info("focus_app %r: not running", entry.name)
            return WindowResult(False, entry.name, "not_running", 0)

        focused = int(ctrl.focus_pids(set(target_pids)) or 0)
        if focused <= 0:
            log.info("focus_app %r: no visible window", entry.name)
            return WindowResult(False, entry.name, "no_window", 0)

        log.info("focus_app ok: %r count=%d", entry.name, focused)
        return WindowResult(True, entry.name, "ok", focused)

    def minimize_app(self, name: Any) -> WindowResult:
        """最小化白名单中正在运行的应用窗口（ctypes user32，绝不操作白名单外应用）。"""
        shown = name if isinstance(name, str) else repr(name)
        entry = self.resolve(name)
        if entry is None:
            log.warning("minimize_app rejected: %r not in whitelist", shown)
            return WindowResult(False, shown, "not_whitelisted", 0)

        reason = validate_exe_path(entry.path, check_exists=False)
        if reason:
            log.warning("minimize_app rejected: %r %s", entry.name, reason)
            return WindowResult(False, entry.name, f"invalid_path: {reason}", 0)

        ctrl = self.process_controller
        procs = ctrl.list_processes()
        target_pids = _find_matching_process_tree(entry, procs, exclude_pids=self._exclude_self_pids())
        if not target_pids:
            log.info("minimize_app %r: not running", entry.name)
            return WindowResult(False, entry.name, "not_running", 0)

        minimized = int(ctrl.minimize_pids(set(target_pids)) or 0)
        if minimized <= 0:
            log.info("minimize_app %r: no visible window", entry.name)
            return WindowResult(False, entry.name, "no_window", 0)

        log.info("minimize_app ok: %r count=%d", entry.name, minimized)
        return WindowResult(True, entry.name, "ok", minimized)

    def execute_action(self, action: Any) -> OpenResult:
        """执行桥协议 done.action；只认 {"type": "open_app", "name": str}。"""
        if not isinstance(action, Mapping):
            return OpenResult(False, "", "bad_action")
        if action.get("type") != ACTION_TYPE_OPEN_APP:
            return OpenResult(False, str(action.get("name", "")), "unsupported_action")
        return self.open_app(action.get("name"))
