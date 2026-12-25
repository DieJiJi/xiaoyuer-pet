"""内置敏感技能：type_text（向目标窗口可靠输入文字，纯标准库 ctypes，支持焦点还原、剪贴板粘贴/SendInput Unicode 与 UIA/剪贴板真实校验）。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import logging
import os
import secrets
import sys
import time
from typing import Any, Mapping, Optional
import uuid

log = logging.getLogger("skills.type_text")

MAX_TYPE_CHARS = 2000

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_MENU = 0x12
VK_RIGHT = 0x27
VK_A = 0x41
VK_C = 0x43
VK_V = 0x56

SW_SHOW = 5
SW_RESTORE = 9
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
INPUT_MOUSE = 0

# Windows UI Automation 常量
_COINIT_APARTMENTTHREADED = 0x2
_CLSCTX_INPROC_SERVER = 0x1
_RPC_E_CHANGED_MODE = 0x80010106
_UIA_VALUE_PATTERN_ID = 10002
_UIA_TEXT_PATTERN_ID = 10014

_UIA_CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50004: "Edit",
    50020: "Text",
    50030: "Document",
    50032: "Window",
    50033: "Pane",
    50003: "ComboBox",
}

_CHROMIUM_CLASS_HINTS = ("chrome_widgetwin", "chromium")
_ELECTRON_EXE_HINTS = ("zcode.exe", "code.exe", "electron.exe", "doubao.exe", "feishu.exe", "dingtalk.exe", "discord.exe")


@dataclass
class WindowInfo:
    hwnd: int
    pid: int = 0
    tid: int = 0
    title: str = ""
    class_name: str = ""
    exe_name: str = ""
    focus_hwnd: int = 0
    caret_hwnd: int = 0
    caret_rect: Optional[tuple[int, int, int, int]] = None
    uia_control_type: int = 0
    uia_control_type_name: str = ""
    uia_name: str = ""
    uia_automation_id: str = ""
    uia_class_name: str = ""
    uia_rect: Optional[tuple[int, int, int, int]] = None
    uia_has_keyboard_focus: bool = False

    def has_control_hint(self) -> bool:
        return bool(
            self.focus_hwnd > 0
            or self.caret_hwnd > 0
            or self.caret_rect is not None
            or self.uia_rect is not None
            or self.uia_automation_id
            or self.uia_control_type > 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "tid": self.tid,
            "title": self.title,
            "class_name": self.class_name,
            "exe_name": self.exe_name,
            "focus_hwnd": self.focus_hwnd,
            "caret_hwnd": self.caret_hwnd,
            "caret_rect": list(self.caret_rect) if self.caret_rect else None,
            "uia_control_type": self.uia_control_type,
            "uia_control_type_name": self.uia_control_type_name,
            "uia_name": self.uia_name,
            "uia_automation_id": self.uia_automation_id,
            "uia_class_name": self.uia_class_name,
            "uia_rect": list(self.uia_rect) if self.uia_rect else None,
            "uia_has_keyboard_focus": self.uia_has_keyboard_focus,
        }


@dataclass
class FocusElementInfo:
    available: bool = False
    pid: int = 0
    control_type: int = 0
    control_type_name: str = ""
    name: str = ""
    automation_id: str = ""
    class_name: str = ""
    bounding_rect: Optional[tuple[int, int, int, int]] = None
    has_keyboard_focus: bool = False
    is_enabled: bool = True
    is_read_only: Optional[bool] = None
    supports_value: bool = False
    supports_text: bool = False
    text_value: Optional[str] = None
    text_source: str = ""
    error: str = ""


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", wintypes.BYTE * 8),
    ]


def _make_guid(guid_str: str) -> _GUID:
    g = _GUID()
    ctypes.memmove(ctypes.byref(g), uuid.UUID(guid_str).bytes_le, 16)
    return g


_CLSID_CUIAutomation = _make_guid("{FF48DBA4-60EF-4201-AA87-54103EEF594E}")
_IID_IUIAutomation = _make_guid("{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}")
_IID_IUIAutomationValuePattern = _make_guid("{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}")
_IID_IUIAutomationTextPattern = _make_guid("{32EBA289-3583-42C9-9C59-3B6D9A1E9B6A}")


def is_pet_window(info: Optional[WindowInfo]) -> bool:
    """判断窗口是否属于桌宠自身覆盖层或设置向导窗口（绝不误判 ZCode 等第三方 Electron 应用）。"""
    if info is None or info.hwnd <= 0:
        return False
    title = info.title or ""
    low_title = title.casefold()
    low_exe = (info.exe_name or "").casefold()
    if "小鱼儿桌宠" in title or "xiaoyuerpet" in low_title:
        return True
    if low_exe in ("xiaoyuerpet.exe", "小鱼儿桌宠.exe"):
        return True
    return False


def is_chromium_window(info: Optional[WindowInfo]) -> bool:
    if info is None:
        return False
    cls = (info.class_name or "").casefold()
    exe = (info.exe_name or "").casefold()
    return any(h in cls for h in _CHROMIUM_CLASS_HINTS) or exe in _ELECTRON_EXE_HINTS


def _query_process_exe_name(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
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
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return ""
    try:
        n = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(n.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(n)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _get_foreground_hwnd() -> int:
    if sys.platform != "win32":
        return 0
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = wintypes.HWND
    return int(user32.GetForegroundWindow() or 0)


def _get_window_exstyle(hwnd: int) -> int:
    if sys.platform != "win32" or not hwnd:
        return 0
    user32 = ctypes.windll.user32
    fn = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
    fn.restype = ctypes.c_ssize_t
    fn.argtypes = [wintypes.HWND, ctypes.c_int]
    return int(fn(hwnd, GWL_EXSTYLE))


def window_has_noactivate(hwnd: int) -> bool:
    """检测指定 Win32 窗口是否设置了 WS_EX_NOACTIVATE 扩展样式。"""
    if sys.platform != "win32" or not hwnd:
        return False
    return bool(_get_window_exstyle(hwnd) & WS_EX_NOACTIVATE)


def ensure_window_noactivate(hwnd: int) -> bool:
    """确保指定 Win32 窗口带有 WS_EX_NOACTIVATE（不抢占前台焦点）。"""
    if sys.platform != "win32" or not hwnd:
        return False
    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd):
        return False
    cur = _get_window_exstyle(hwnd)
    if cur & WS_EX_NOACTIVATE:
        return True
    setter = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    setter.restype = ctypes.c_ssize_t
    setter.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    setter(hwnd, GWL_EXSTYLE, cur | WS_EX_NOACTIVATE)
    return window_has_noactivate(hwnd)


def get_gui_thread_focus(hwnd: int) -> dict[str, Any]:
    """通过 Win32 GetGUIThreadInfo 查询目标窗口线程当前的键盘焦点控件与光标位置。"""
    result: dict[str, Any] = {
        "tid": 0,
        "focus_hwnd": 0,
        "caret_hwnd": 0,
        "caret_rect": None,
    }
    if sys.platform != "win32" or not hwnd:
        return result
    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd):
        return result
    pid_dw = wintypes.DWORD(0)
    tid = int(user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw)) or 0)
    result["tid"] = tid
    if not tid:
        return result
    gti = _GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
    if not user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
        return result
    result["focus_hwnd"] = int(gti.hwndFocus or 0)
    result["caret_hwnd"] = int(gti.hwndCaret or 0)
    if gti.hwndCaret:
        rc = gti.rcCaret
        if rc.right >= rc.left and rc.bottom >= rc.top and (rc.right > rc.left or rc.bottom > rc.top):
            pt1 = wintypes.POINT(rc.left, rc.top)
            pt2 = wintypes.POINT(rc.right, rc.bottom)
            if user32.ClientToScreen(gti.hwndCaret, ctypes.byref(pt1)) and user32.ClientToScreen(
                gti.hwndCaret, ctypes.byref(pt2)
            ):
                result["caret_rect"] = (int(pt1.x), int(pt1.y), int(pt2.x), int(pt2.y))
    return result


def get_window_info(hwnd: int) -> Optional[WindowInfo]:
    if sys.platform != "win32" or not hwnd:
        return None
    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd):
        return None
    pid_dw = wintypes.DWORD(0)
    tid = int(user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw)) or 0)
    pid = int(pid_dw.value)
    title_len = int(user32.GetWindowTextLengthW(hwnd) or 0)
    tbuf = ctypes.create_unicode_buffer(max(1, title_len + 1))
    if title_len > 0:
        user32.GetWindowTextW(hwnd, tbuf, len(tbuf))
    cbuf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, cbuf, len(cbuf))
    gti = get_gui_thread_focus(hwnd)
    return WindowInfo(
        hwnd=int(hwnd),
        pid=pid,
        tid=tid,
        title=tbuf.value,
        class_name=cbuf.value,
        exe_name=_query_process_exe_name(pid),
        focus_hwnd=int(gti["focus_hwnd"]),
        caret_hwnd=int(gti["caret_hwnd"]),
        caret_rect=gti["caret_rect"],
    )


def capture_foreground_snapshot(*, include_uia: bool = True) -> Optional[WindowInfo]:
    """捕获当前前台窗口及精确的焦点输入控件快照（供 ASR 开始前记忆使用）。"""
    info = get_foreground_window_info()
    if info is None or is_pet_window(info):
        return None
    if include_uia:
        uia = inspect_focused_element_uia()
        if uia.available and (uia.pid <= 0 or uia.pid == info.pid):
            info.uia_control_type = uia.control_type
            info.uia_control_type_name = uia.control_type_name
            info.uia_name = uia.name
            info.uia_automation_id = uia.automation_id
            info.uia_class_name = uia.class_name
            info.uia_rect = uia.bounding_rect
            info.uia_has_keyboard_focus = uia.has_keyboard_focus
    return info


def get_foreground_window_info() -> Optional[WindowInfo]:
    hwnd = _get_foreground_hwnd()
    return get_window_info(hwnd) if hwnd else None


def focus_hwnd(hwnd: int, *, timeout_sec: float = 0.25) -> bool:
    """将指定 HWND 切回前台并验证 GetForegroundWindow() 确实命中目标窗口或同进程窗口。"""
    if sys.platform != "win32" or not hwnd:
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetForegroundWindow.restype = wintypes.HWND
    if not user32.IsWindow(hwnd):
        return False

    target_pid_dw = wintypes.DWORD(0)
    target_tid = int(user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid_dw)) or 0)
    target_pid = int(target_pid_dw.value)

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, SW_SHOW)

    def _is_focused() -> bool:
        fg = int(user32.GetForegroundWindow() or 0)
        if not fg:
            return False
        if fg == hwnd:
            return True
        if target_pid > 0:
            fg_pid_dw = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid_dw))
            if int(fg_pid_dw.value) == target_pid:
                return True
        return False

    def _try_switch() -> None:
        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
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

    _try_switch()
    if not _is_focused():
        # 若受 Windows 前台锁限制，轻触一次 ALT 键释放前台锁再重试
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        _try_switch()

    deadline = time.monotonic() + max(0.05, float(timeout_sec))
    while time.monotonic() < deadline:
        if _is_focused():
            return True
        time.sleep(0.02)
    return _is_focused()


def _send_inputs(inputs: list[_INPUT]) -> int:
    if not inputs or sys.platform != "win32":
        return 0
    user32 = ctypes.windll.user32
    arr = (_INPUT * len(inputs))(*inputs)
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    return int(user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT)))


def _make_vk_input(vk: int, *, key_up: bool = False) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki.wVk = vk
    inp.union.ki.wScan = 0
    inp.union.ki.dwFlags = KEYEVENTF_KEYUP if key_up else 0
    inp.union.ki.time = 0
    inp.union.ki.dwExtraInfo = 0
    return inp


def _make_unicode_input(code_unit: int, *, key_up: bool = False) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki.wVk = 0
    inp.union.ki.wScan = code_unit
    inp.union.ki.dwFlags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if key_up else 0)
    inp.union.ki.time = 0
    inp.union.ki.dwExtraInfo = 0
    return inp


def _release_stuck_modifiers() -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.windll.user32
    ups: list[_INPUT] = []
    for vk in (VK_CONTROL, VK_SHIFT, VK_MENU):
        if user32.GetAsyncKeyState(vk) & 0x8000:
            ups.append(_make_vk_input(vk, key_up=True))
    if ups:
        _send_inputs(ups)
        time.sleep(0.015)


def _send_ctrl_combo(vk: int) -> bool:
    sent = _send_inputs([
        _make_vk_input(VK_CONTROL, key_up=False),
        _make_vk_input(vk, key_up=False),
        _make_vk_input(vk, key_up=True),
        _make_vk_input(VK_CONTROL, key_up=True),
    ])
    return sent == 4


def _send_vk_tap(vk: int) -> bool:
    sent = _send_inputs([
        _make_vk_input(vk, key_up=False),
        _make_vk_input(vk, key_up=True),
    ])
    return sent == 2


def _open_clipboard_with_retry(user32: Any, retries: int = 8) -> bool:
    for _ in range(max(1, retries)):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def _prepare_clipboard_apis() -> tuple[Any, Any]:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    return user32, kernel32


def _read_clipboard_text(user32: Any, kernel32: Any) -> Optional[str]:
    if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return None
    handle = user32.GetClipboardData(CF_UNICODETEXT)
    if not handle:
        return None
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        return None
    try:
        return ctypes.wstring_at(ptr)
    finally:
        kernel32.GlobalUnlock(handle)


def _write_clipboard_text(user32: Any, kernel32: Any, text: str) -> bool:
    raw = (text + "\x00").encode("utf-16le")
    hglobal = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(raw))
    if not hglobal:
        return False
    ptr = kernel32.GlobalLock(hglobal)
    if not ptr:
        kernel32.GlobalFree(hglobal)
        return False
    try:
        ctypes.memmove(ptr, raw, len(raw))
    finally:
        kernel32.GlobalUnlock(hglobal)
    if not user32.EmptyClipboard():
        kernel32.GlobalFree(hglobal)
        return False
    if not user32.SetClipboardData(CF_UNICODETEXT, hglobal):
        kernel32.GlobalFree(hglobal)
        return False
    return True


def read_clipboard_safe() -> tuple[bool, Optional[str]]:
    if sys.platform != "win32":
        return False, None
    user32, kernel32 = _prepare_clipboard_apis()
    if not _open_clipboard_with_retry(user32):
        return False, None
    try:
        return True, _read_clipboard_text(user32, kernel32)
    finally:
        user32.CloseClipboard()


def write_clipboard_safe(text: str) -> bool:
    if sys.platform != "win32":
        return False
    user32, kernel32 = _prepare_clipboard_apis()
    if not _open_clipboard_with_retry(user32):
        return False
    try:
        return _write_clipboard_text(user32, kernel32, text)
    finally:
        user32.CloseClipboard()


# =====================================================================
# 纯 ctypes Windows UI Automation COM 读取（零外部依赖）
# =====================================================================

def _com_vtable(ptr: ctypes.c_void_p) -> Any:
    return ctypes.cast(
        ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p)).contents,
        ctypes.POINTER(ctypes.c_void_p),
    )


def _com_release(ptr: ctypes.c_void_p) -> None:
    if ptr and ptr.value:
        try:
            vt = _com_vtable(ptr)
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vt[2])(ptr)
        except Exception:
            pass
        ptr.value = None


def _bstr_to_str(bstr_ptr: ctypes.c_void_p, oleaut32: Any) -> str:
    if not bstr_ptr or not bstr_ptr.value:
        return ""
    try:
        return ctypes.wstring_at(bstr_ptr.value)
    finally:
        oleaut32.SysFreeString(bstr_ptr.value)
        bstr_ptr.value = None


def inspect_focused_element_uia() -> FocusElementInfo:
    """
    通过 Windows UI Automation COM 查询当前键盘焦点元素及其文本值：
    - 优先读取 ValuePattern.CurrentValue 与 CurrentIsReadOnly；
    - 其次读取 TextPattern.DocumentRange.GetText(8192)；
    - 所有异常安全捕获并返回 available=False，绝不中断主流程。
    """
    if sys.platform != "win32":
        return FocusElementInfo(available=False, error="unsupported_platform")

    ole32 = ctypes.windll.ole32
    oleaut32 = ctypes.windll.oleaut32
    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]

    co_hr = int(ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)) & 0xFFFFFFFF
    co_inited = co_hr in (0, 1)
    if not co_inited and co_hr != _RPC_E_CHANGED_MODE:
        return FocusElementInfo(available=False, error=f"coinit_failed:0x{co_hr:x}")

    uia = ctypes.c_void_p()
    elem = ctypes.c_void_p()
    vp = ctypes.c_void_p()
    tp = ctypes.c_void_p()
    doc_range = ctypes.c_void_p()
    try:
        hr = int(
            ole32.CoCreateInstance(
                ctypes.byref(_CLSID_CUIAutomation),
                None,
                _CLSCTX_INPROC_SERVER,
                ctypes.byref(_IID_IUIAutomation),
                ctypes.byref(uia),
            )
        ) & 0xFFFFFFFF
        if hr != 0 or not uia.value:
            return FocusElementInfo(available=False, error=f"cocreate_failed:0x{hr:x}")

        vt = _com_vtable(uia)
        # IUIAutomation::GetFocusedElement = vtable[8]
        get_focused = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(vt[8])
        hr_f = int(get_focused(uia, ctypes.byref(elem))) & 0xFFFFFFFF
        if hr_f != 0 or not elem.value:
            return FocusElementInfo(available=False, error=f"get_focused_failed:0x{hr_f:x}")

        ev = _com_vtable(elem)
        pid = ctypes.c_int(0)
        ct = ctypes.c_int(0)
        b_name = ctypes.c_void_p()
        b_aid = ctypes.c_void_p()
        b_cls = ctypes.c_void_p()
        hkf = ctypes.c_int(0)
        en = ctypes.c_int(1)
        rect = wintypes.RECT()

        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ev[20])(elem, ctypes.byref(pid))
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ev[21])(elem, ctypes.byref(ct))
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(ev[23])(elem, ctypes.byref(b_name))
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ev[26])(elem, ctypes.byref(hkf))
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ev[28])(elem, ctypes.byref(en))
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(ev[29])(elem, ctypes.byref(b_aid))
        ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(ev[30])(elem, ctypes.byref(b_cls))
        hr_rect = int(
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(wintypes.RECT))(ev[43])(
                elem, ctypes.byref(rect)
            )
        ) & 0xFFFFFFFF
        bounding_rect: Optional[tuple[int, int, int, int]] = None
        if hr_rect == 0 and rect.right > rect.left and rect.bottom > rect.top:
            bounding_rect = (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))

        info = FocusElementInfo(
            available=True,
            pid=int(pid.value),
            control_type=int(ct.value),
            control_type_name=_UIA_CONTROL_TYPE_NAMES.get(int(ct.value), str(ct.value)),
            name=_bstr_to_str(b_name, oleaut32),
            automation_id=_bstr_to_str(b_aid, oleaut32),
            class_name=_bstr_to_str(b_cls, oleaut32),
            bounding_rect=bounding_rect,
            has_keyboard_focus=bool(hkf.value),
            is_enabled=bool(en.value),
        )

        # IUIAutomationElement::GetCurrentPatternAs = vtable[14]
        get_pattern_as = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )(ev[14])

        # 1) ValuePattern (10002)
        hr_vp = int(get_pattern_as(elem, _UIA_VALUE_PATTERN_ID, ctypes.byref(_IID_IUIAutomationValuePattern), ctypes.byref(vp))) & 0xFFFFFFFF
        if hr_vp == 0 and vp.value:
            info.supports_value = True
            vv = _com_vtable(vp)
            b_val = ctypes.c_void_p()
            ro = ctypes.c_int(0)
            hr_val = int(ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(vv[4])(vp, ctypes.byref(b_val))) & 0xFFFFFFFF
            hr_ro = int(ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(vv[5])(vp, ctypes.byref(ro))) & 0xFFFFFFFF
            if hr_ro == 0:
                info.is_read_only = bool(ro.value)
            if hr_val == 0:
                info.text_value = _bstr_to_str(b_val, oleaut32)
                info.text_source = "uia_value"

        # 2) TextPattern (10014)（若 ValuePattern 未提供文本）
        if info.text_value is None:
            hr_tp = int(get_pattern_as(elem, _UIA_TEXT_PATTERN_ID, ctypes.byref(_IID_IUIAutomationTextPattern), ctypes.byref(tp))) & 0xFFFFFFFF
            if hr_tp == 0 and tp.value:
                info.supports_text = True
                tv = _com_vtable(tp)
                # IUIAutomationTextPattern::get_DocumentRange = vtable[7]
                hr_dr = int(ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(tv[7])(tp, ctypes.byref(doc_range))) & 0xFFFFFFFF
                if hr_dr == 0 and doc_range.value:
                    rv = _com_vtable(doc_range)
                    b_txt = ctypes.c_void_p()
                    # IUIAutomationTextRange::GetText = vtable[12]
                    hr_tx = int(ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(rv[12])(doc_range, 8192, ctypes.byref(b_txt))) & 0xFFFFFFFF
                    if hr_tx == 0:
                        info.text_value = _bstr_to_str(b_txt, oleaut32)
                        info.text_source = "uia_text"

        return info
    except Exception as exc:
        return FocusElementInfo(available=False, error=f"uia_exception:{type(exc).__name__}")
    finally:
        _com_release(doc_range)
        _com_release(tp)
        _com_release(vp)
        _com_release(elem)
        _com_release(uia)
        if co_inited:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def _uia_matches_target(cur: FocusElementInfo, target: WindowInfo) -> bool:
    if not cur.available or not cur.has_keyboard_focus:
        return False
    if target.pid > 0 and cur.pid > 0 and cur.pid != target.pid:
        return False
    if target.uia_automation_id:
        return cur.automation_id == target.uia_automation_id
    if target.uia_control_type > 0:
        if cur.control_type != target.uia_control_type:
            return False
        if target.uia_name and cur.name and cur.name != target.uia_name:
            return False
        return True
    # 若只知道需要可编辑控件，避免把外层 Window/Pane 当成输入框
    return cur.control_type in (50004, 50030, 50003)


def _point_inside_window(hwnd: int, x: int, y: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    user32 = ctypes.windll.user32
    rc = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
        return False
    return rc.left <= x <= rc.right and rc.top <= y <= rc.bottom


def _rect_center(rect: Optional[tuple[int, int, int, int]]) -> Optional[tuple[int, int]]:
    if not rect or len(rect) != 4:
        return None
    l, t, r, b = rect
    if r <= l or b <= t:
        return None
    return (int((l + r) // 2), int((t + b) // 2))


def _uia_set_focus_at_point(x: int, y: int, expected_pid: int = 0) -> bool:
    """通过 UIA ElementFromPoint(pt) 找到精确输入控件并调用 IUIAutomationElement::SetFocus()。"""
    if sys.platform != "win32":
        return False
    ole32 = ctypes.windll.ole32
    co_hr = int(ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)) & 0xFFFFFFFF
    co_inited = co_hr in (0, 1)
    if not co_inited and co_hr != _RPC_E_CHANGED_MODE:
        return False
    uia = ctypes.c_void_p()
    elem = ctypes.c_void_p()
    try:
        hr = int(
            ole32.CoCreateInstance(
                ctypes.byref(_CLSID_CUIAutomation),
                None,
                _CLSCTX_INPROC_SERVER,
                ctypes.byref(_IID_IUIAutomation),
                ctypes.byref(uia),
            )
        ) & 0xFFFFFFFF
        if hr != 0 or not uia.value:
            return False
        vt = _com_vtable(uia)
        # IUIAutomation::ElementFromPoint = vtable[7]
        elem_from_pt = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, wintypes.POINT, ctypes.POINTER(ctypes.c_void_p)
        )(vt[7])
        hr_pt = int(elem_from_pt(uia, wintypes.POINT(int(x), int(y)), ctypes.byref(elem))) & 0xFFFFFFFF
        if hr_pt != 0 or not elem.value:
            return False
        ev = _com_vtable(elem)
        if expected_pid > 0:
            pid = ctypes.c_int(0)
            ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int))(ev[20])(
                elem, ctypes.byref(pid)
            )
            if int(pid.value) != expected_pid:
                return False
        # IUIAutomationElement::SetFocus = vtable[3]
        hr_sf = int(ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(ev[3])(elem)) & 0xFFFFFFFF
        return hr_sf == 0
    except Exception:
        return False
    finally:
        _com_release(elem)
        _com_release(uia)
        if co_inited:
            try:
                ole32.CoUninitialize()
            except Exception:
                pass


def _click_point_and_restore_cursor(x: int, y: int) -> bool:
    """在确认目标窗口处于前台的前提下，轻点输入框坐标唤回光标并立即还原鼠标原位。"""
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    orig = wintypes.POINT()
    has_orig = bool(user32.GetCursorPos(ctypes.byref(orig)))
    try:
        if not user32.SetCursorPos(int(x), int(y)):
            return False
        down = _INPUT()
        down.type = INPUT_MOUSE
        down.union.mi.dwFlags = MOUSEEVENTF_LEFTDOWN
        up = _INPUT()
        up.type = INPUT_MOUSE
        up.union.mi.dwFlags = MOUSEEVENTF_LEFTUP
        return _send_inputs([down, up]) == 2
    finally:
        if has_orig:
            user32.SetCursorPos(int(orig.x), int(orig.y))


def restore_focus_control(target: WindowInfo, *, timeout_sec: float = 0.25) -> tuple[bool, str]:
    """
    将键盘焦点精确还原到 ASR 前记住的输入控件：
    1. 若当前 Win32 焦点控件与 UIA 焦点元素已命中目标输入控件，直接返回 already_focused；
    2. 优先使用 AttachThreadInput + Win32 SetFocus(focus_hwnd)；
    3. 其次使用 UIA ElementFromPoint + IUIAutomationElement::SetFocus()；
    4. 最后针对 Electron/Chromium 自定义输入框（如 ZCode），在目标窗口确居前台且坐标在窗口内时，
       使用受控单点点击唤回 DOM 光标（caret）并还原鼠标位置。
    """
    if sys.platform != "win32" or not target.hwnd:
        return False, "unsupported_platform"
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if not user32.IsWindow(target.hwnd):
        return False, "window_closed"

    cur_gti = get_gui_thread_focus(target.hwnd)
    cur_uia = inspect_focused_element_uia()
    if _uia_matches_target(cur_uia, target):
        if not target.focus_hwnd or cur_gti["focus_hwnd"] == target.focus_hwnd:
            return True, "already_focused"

    # 策略 A：Win32 子控件 SetFocus
    want_child = target.caret_hwnd or target.focus_hwnd
    if want_child and user32.IsWindow(want_child) and cur_gti["focus_hwnd"] != want_child:
        cur_tid = int(kernel32.GetCurrentThreadId())
        target_tid = int(user32.GetWindowThreadProcessId(want_child, None) or 0)
        attached = False
        try:
            if target_tid and target_tid != cur_tid:
                attached = bool(user32.AttachThreadInput(target_tid, cur_tid, True))
            user32.SetFocus(want_child)
        finally:
            if attached:
                user32.AttachThreadInput(target_tid, cur_tid, False)
        time.sleep(0.04)
        post_gti = get_gui_thread_focus(target.hwnd)
        post_uia = inspect_focused_element_uia()
        if post_gti["focus_hwnd"] == want_child and (
            _uia_matches_target(post_uia, target) or not target.uia_control_type
        ):
            return True, "win32_setfocus"

    # 策略 B：UIA ElementFromPoint + SetFocus
    pt = _rect_center(target.caret_rect) or _rect_center(target.uia_rect)
    if pt is not None and _point_inside_window(target.hwnd, pt[0], pt[1]):
        if _uia_set_focus_at_point(pt[0], pt[1], expected_pid=target.pid):
            time.sleep(0.05)
            post_uia = inspect_focused_element_uia()
            if _uia_matches_target(post_uia, target) or post_uia.has_keyboard_focus:
                return True, "uia_setfocus"

    # 策略 C：仅当前台确为目标窗口且存在有效输入框坐标时，受控轻点唤回 Electron/DOM 光标
    if pt is not None and _point_inside_window(target.hwnd, pt[0], pt[1]):
        fg_now = _get_foreground_hwnd()
        fg_info = get_window_info(fg_now) if fg_now else None
        if fg_info is not None and (fg_info.hwnd == target.hwnd or (target.pid > 0 and fg_info.pid == target.pid)):
            if _click_point_and_restore_cursor(pt[0], pt[1]):
                time.sleep(min(0.08, max(0.03, float(timeout_sec) / 3.0)))
                return True, "rect_click_refocus"

    return False, "control_focus_unrestored"


# =====================================================================
# 文本验证与平台操作抽象（便于单元测试注入与真实 Windows 运行）
# =====================================================================

def _norm_for_verify(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def text_appeared_in_target(expected: str, after_text: Optional[str], before_text: Optional[str]) -> bool:
    """判定目标文本是否真实出现在输入框的新内容中。"""
    if after_text is None:
        return False
    exp = _norm_for_verify(expected)
    after = _norm_for_verify(after_text)
    if not exp:
        return False
    if before_text is not None:
        before = _norm_for_verify(before_text)
        if after == before:
            return False
        if exp in after:
            if after.count(exp) > before.count(exp):
                return True
            if len(after) > len(before):
                return True
            # 处理选中替换场景（原文本被替换后长度可能不变或变短，但内容已变更且包含目标文本）
            return True
        return False
    return exp in after


class PlatformOps:
    """封装底层 Win32 / UIA / Clipboard 操作，默认对接真实 Windows，可在测试中替换。"""

    def is_supported_platform(self) -> bool:
        return sys.platform == "win32"

    def get_foreground_window(self) -> Optional[WindowInfo]:
        return get_foreground_window_info()

    def get_window_info(self, hwnd: int) -> Optional[WindowInfo]:
        return get_window_info(hwnd)

    def focus_hwnd(self, hwnd: int, timeout_sec: float = 0.25) -> bool:
        return focus_hwnd(hwnd, timeout_sec=timeout_sec)

    def restore_control_focus(self, target: WindowInfo, timeout_sec: float = 0.25) -> tuple[bool, str]:
        return restore_focus_control(target, timeout_sec=timeout_sec)

    def inspect_focused_element(self) -> FocusElementInfo:
        return inspect_focused_element_uia()

    def read_clipboard(self) -> tuple[bool, Optional[str]]:
        return read_clipboard_safe()

    def write_clipboard(self, text: str) -> bool:
        return write_clipboard_safe(text)

    def release_modifiers(self) -> None:
        _release_stuck_modifiers()

    def send_paste(self) -> bool:
        return _send_ctrl_combo(VK_V)

    def send_select_all_and_copy(self, *, wait_after_select: float = 0.04, wait_after_copy: float = 0.12) -> bool:
        if not _send_ctrl_combo(VK_A):
            return False
        self.sleep(wait_after_select)
        if not _send_ctrl_combo(VK_C):
            return False
        self.sleep(wait_after_copy)
        _send_vk_tap(VK_RIGHT)
        return True

    def send_unicode_text(self, text: str) -> tuple[bool, str]:
        return type_via_sendinput_unicode(text)

    def sleep(self, sec: float) -> None:
        if sec > 0:
            time.sleep(sec)


def type_via_clipboard_paste(text: str) -> tuple[bool, str]:
    """底层剪贴板写入 + Ctrl+V 粘贴（保留兼容接口，不单独作为已验证成功依据）。"""
    if sys.platform != "win32":
        return False, "unsupported_platform"
    ok_read, prev_text = read_clipboard_safe()
    if not ok_read:
        return False, "clipboard_busy"
    if not write_clipboard_safe(text):
        return False, "clipboard_write_failed"
    _release_stuck_modifiers()
    if not _send_ctrl_combo(VK_V):
        if prev_text is not None:
            write_clipboard_safe(prev_text)
        return False, "send_paste_failed"
    if prev_text is not None:
        time.sleep(0.18)
        write_clipboard_safe(prev_text)
    return True, "ok"


def type_via_sendinput_unicode(text: str) -> tuple[bool, str]:
    """通过 Win32 SendInput + KEYEVENTF_UNICODE 逐字发送任意 Unicode 文本。"""
    if sys.platform != "win32":
        return False, "unsupported_platform"
    encoded = text.encode("utf-16le")
    code_units = [
        int.from_bytes(encoded[i : i + 2], "little")
        for i in range(0, len(encoded), 2)
    ]
    if not code_units:
        return False, "empty_text"
    inputs: list[_INPUT] = []
    for cu in code_units:
        inputs.append(_make_unicode_input(cu, key_up=False))
        inputs.append(_make_unicode_input(cu, key_up=True))
    sent = _send_inputs(inputs)
    if sent != len(inputs):
        return False, "sendinput_incomplete"
    return True, "ok"


def _coerce_rect(raw: Any) -> Optional[tuple[int, int, int, int]]:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            vals = (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
            if vals[2] > vals[0] and vals[3] > vals[1]:
                return vals
        except (TypeError, ValueError):
            return None
    return None


def _coerce_window_info(raw: Any) -> Optional[WindowInfo]:
    if isinstance(raw, WindowInfo):
        return raw if raw.hwnd > 0 else None
    if isinstance(raw, Mapping):
        hwnd = int(raw.get("hwnd") or 0)
        if hwnd <= 0:
            return None
        return WindowInfo(
            hwnd=hwnd,
            pid=int(raw.get("pid") or 0),
            tid=int(raw.get("tid") or 0),
            title=str(raw.get("title") or ""),
            class_name=str(raw.get("class_name") or ""),
            exe_name=str(raw.get("exe_name") or ""),
            focus_hwnd=int(raw.get("focus_hwnd") or 0),
            caret_hwnd=int(raw.get("caret_hwnd") or 0),
            caret_rect=_coerce_rect(raw.get("caret_rect")),
            uia_control_type=int(raw.get("uia_control_type") or 0),
            uia_control_type_name=str(raw.get("uia_control_type_name") or ""),
            uia_name=str(raw.get("uia_name") or ""),
            uia_automation_id=str(raw.get("uia_automation_id") or ""),
            uia_class_name=str(raw.get("uia_class_name") or ""),
            uia_rect=_coerce_rect(raw.get("uia_rect")),
            uia_has_keyboard_focus=bool(raw.get("uia_has_keyboard_focus")),
        )
    return None


def reliable_type_text(
    text: str,
    *,
    method: str = "auto",
    remembered_window: Any = None,
    explicit_app: str = "",
    ops: Optional[PlatformOps] = None,
) -> tuple[bool, str, str, dict[str, Any]]:
    """
    可靠文字输入主流程（焦点还原 + 精确输入控件还原 + 粘贴/Unicode输入 + UIA/剪贴板真实校验 + 诚实失败）：
    返回 (ok, used_method, status_reason, details)。
    """
    p = ops or PlatformOps()
    details: dict[str, Any] = {
        "verified": False,
        "verify_method": "",
        "focus_restored": False,
        "control_focus_restored": False,
        "control_focus_method": "",
        "target_window": None,
        "uia_before": None,
        "uia_after": None,
    }

    if not p.is_supported_platform():
        return False, method, "unsupported_platform", details

    rem_win = _coerce_window_info(remembered_window)
    fg = p.get_foreground_window()
    log.info(
        "type_text start: len=%d method=%s explicit_app=%r fg=%s remembered=%s",
        len(text),
        method,
        explicit_app,
        fg.to_dict() if fg else None,
        rem_win.to_dict() if rem_win else None,
    )

    # 1. 顶层窗口焦点诊断与还原：如果当前前台是桌宠窗口、无窗口、或已偏离 ASR 前记住的外部窗口，则切回
    if not explicit_app and rem_win is not None and not is_pet_window(rem_win):
        need_window_restore = (fg is None) or is_pet_window(fg) or (fg.hwnd != rem_win.hwnd)
        if need_window_restore and p.get_window_info(rem_win.hwnd) is not None:
            log.info(
                "type_text restoring focus from %s to remembered hwnd=%d (%s / %s)",
                fg.title if fg else "None",
                rem_win.hwnd,
                rem_win.exe_name,
                rem_win.title,
            )
            restored = p.focus_hwnd(rem_win.hwnd, timeout_sec=0.28)
            details["focus_restored"] = bool(restored)
            fg = p.get_foreground_window()
            if not restored or fg is None or is_pet_window(fg):
                reason = "focus_lost_to_pet" if (fg is not None and is_pet_window(fg)) else "focus_restore_failed"
                details["target_window"] = fg.to_dict() if fg else rem_win.to_dict()
                log.warning(
                    "type_text abort: focus restore failed reason=%s fg=%s",
                    reason,
                    fg.to_dict() if fg else None,
                )
                return False, method, reason, details
            # 给 Electron/Chromium 渲染进程留出激活焦点的时间
            p.sleep(0.15 if is_chromium_window(fg) else 0.08)

        # 1b. 精确输入控件焦点还原（防止顶层窗口在前台但 ZCode/Electron 输入框光标丢失）
        if (
            fg is not None
            and not is_pet_window(fg)
            and rem_win.has_control_hint()
            and (fg.hwnd == rem_win.hwnd or (rem_win.pid > 0 and fg.pid == rem_win.pid))
        ):
            ctrl_ok, ctrl_method = p.restore_control_focus(rem_win, timeout_sec=0.25)
            details["control_focus_restored"] = bool(ctrl_ok)
            details["control_focus_method"] = str(ctrl_method or "")
            log.info(
                "type_text control focus restore: ok=%s method=%s target_focus_hwnd=%d target_uia=%s/%s",
                ctrl_ok,
                ctrl_method,
                rem_win.focus_hwnd,
                rem_win.uia_control_type_name,
                rem_win.uia_automation_id or rem_win.uia_name,
            )
            if ctrl_ok and ctrl_method not in ("", "already_focused"):
                p.sleep(0.08 if is_chromium_window(fg) else 0.04)

    if fg is None or fg.hwnd <= 0:
        log.warning("type_text abort: no_focused_window")
        return False, method, "no_focused_window", details

    if is_pet_window(fg):
        details["target_window"] = fg.to_dict()
        log.warning("type_text abort: focus_lost_to_pet fg=%s", fg.to_dict())
        return False, method, "focus_lost_to_pet", details

    details["target_window"] = fg.to_dict()
    chromium = is_chromium_window(fg)

    # 2. 输入前 UIA 探查（对 Chromium 还能触发无障碍树就绪）
    before_uia = p.inspect_focused_element()
    details["uia_before"] = {
        "available": before_uia.available,
        "control_type": before_uia.control_type_name,
        "class_name": before_uia.class_name,
        "has_keyboard_focus": before_uia.has_keyboard_focus,
        "is_enabled": before_uia.is_enabled,
        "is_read_only": before_uia.is_read_only,
        "text_source": before_uia.text_source,
        "text_len": len(before_uia.text_value) if before_uia.text_value is not None else None,
        "error": before_uia.error,
    }
    log.info("type_text uia_before=%s chromium=%s", details["uia_before"], chromium)

    if before_uia.available and before_uia.is_read_only is True:
        log.warning("type_text abort: readonly_target control=%s", before_uia.control_type_name)
        return False, method, "readonly_target", details

    before_text = before_uia.text_value
    used_method = "clipboard" if method in ("auto", "clipboard") else "sendinput"

    # 3. 执行输入（先保存原剪贴板，在验证完成后再恢复，避免 Electron 异步粘贴竞态）
    prev_clip_known = False
    prev_clip_text: Optional[str] = None
    paste_wait = 0.22 if chromium else 0.12

    try:
        if used_method == "clipboard":
            ok_read, prev_clip_text = p.read_clipboard()
            prev_clip_known = ok_read
            if not ok_read:
                if method == "clipboard":
                    return False, "clipboard", "clipboard_busy", details
                used_method = "sendinput"
            else:
                if not p.write_clipboard(text):
                    if method == "clipboard":
                        return False, "clipboard", "clipboard_write_failed", details
                    used_method = "sendinput"
                else:
                    # 回读确认剪贴板确实已写入目标文本
                    ok_chk, chk_val = p.read_clipboard()
                    if not ok_chk or chk_val != text:
                        log.warning("type_text clipboard write verification mismatch")
                        if method == "clipboard":
                            return False, "clipboard", "clipboard_write_failed", details
                        used_method = "sendinput"

        if used_method == "clipboard":
            p.release_modifiers()
            if not p.send_paste():
                if method == "clipboard":
                    return False, "clipboard", "send_paste_failed", details
                used_method = "sendinput"
            else:
                p.sleep(paste_wait)

        if used_method == "sendinput":
            p.release_modifiers()
            ok_si, reason_si = p.send_unicode_text(text)
            if not ok_si:
                return False, "sendinput", reason_si, details
            p.sleep(0.18 if chromium else 0.10)

        # 4. 事后验证（绝不虚假成功！）
        fg_after = p.get_foreground_window()
        if fg_after is None or is_pet_window(fg_after):
            log.warning(
                "type_text verify failed: focus lost during input fg_after=%s",
                fg_after.to_dict() if fg_after else None,
            )
            return False, used_method, "focus_lost_during_input", details

        # 4a. UIA 读取验证（优先，零侵入；针对 Electron 允许短暂轮询等待 DOM/UIA 刷新）
        after_uia = FocusElementInfo()
        uia_retries = 3 if chromium else 2
        for attempt in range(uia_retries):
            after_uia = p.inspect_focused_element()
            if after_uia.text_value is not None and text_appeared_in_target(text, after_uia.text_value, before_text):
                details["uia_after"] = {
                    "available": after_uia.available,
                    "control_type": after_uia.control_type_name,
                    "text_source": after_uia.text_source,
                    "text_len": len(after_uia.text_value),
                }
                details["verified"] = True
                details["verify_method"] = after_uia.text_source or "uia"
                log.info(
                    "type_text verified via %s (target=%s, len=%d)",
                    details["verify_method"],
                    fg.exe_name or fg.title,
                    len(text),
                )
                return True, used_method, "ok", details
            if attempt + 1 < uia_retries:
                p.sleep(0.08)

        details["uia_after"] = {
            "available": after_uia.available,
            "control_type": after_uia.control_type_name,
            "text_source": after_uia.text_source,
            "text_len": len(after_uia.text_value) if after_uia.text_value is not None else None,
            "error": after_uia.error,
        }

        # 如果 UIA 明确可读输入前与输入后文本，且文本纹丝不动 -> 确定输入未生效！
        if before_text is not None and after_uia.text_value is not None:
            if _norm_for_verify(after_uia.text_value) == _norm_for_verify(before_text):
                log.warning(
                    "type_text verify failed: UIA text unchanged (before_len=%d after_len=%d target=%s)",
                    len(before_text),
                    len(after_uia.text_value),
                    fg.exe_name or fg.title,
                )
                return False, used_method, "paste_not_reflected", details

        # 4b. 剪贴板回读验证（当 UIA 无法读出文本时，例如部分 Electron/Chromium 自定义编辑器）
        probe = f"__xye_verify_{secrets.token_hex(6)}__"
        if not prev_clip_known:
            ok_r2, prev_clip_text = p.read_clipboard()
            prev_clip_known = ok_r2
        if p.write_clipboard(probe):
            p.release_modifiers()
            copied_ok = p.send_select_all_and_copy(
                wait_after_select=0.05 if chromium else 0.03,
                wait_after_copy=0.14 if chromium else 0.08,
            )
            if copied_ok:
                ok_c, copied_text = p.read_clipboard()
                if ok_c and copied_text is not None and copied_text != probe:
                    if text_appeared_in_target(text, copied_text, before_text=None):
                        details["verified"] = True
                        details["verify_method"] = "clipboard_readback"
                        log.info(
                            "type_text verified via clipboard_readback (target=%s, copied_len=%d)",
                            fg.exe_name or fg.title,
                            len(copied_text),
                        )
                        return True, used_method, "ok", details
                    log.warning(
                        "type_text verify failed: clipboard_readback mismatch (copied_len=%d target=%s)",
                        len(copied_text),
                        fg.exe_name or fg.title,
                    )
                    return False, used_method, "paste_not_reflected", details

        log.warning(
            "type_text verify failed: unverified_input (target=%s uia_before=%s uia_after=%s)",
            fg.exe_name or fg.title,
            details["uia_before"],
            details["uia_after"],
        )
        return False, used_method, "unverified_input", details
    finally:
        # 始终尽力恢复用户原有剪贴板文本
        if prev_clip_known and prev_clip_text is not None:
            p.write_clipboard(prev_clip_text)


def default_type_text(
    text: str,
    method: str = "auto",
    *,
    remembered_window: Any = None,
    explicit_app: str = "",
    ops: Optional[PlatformOps] = None,
) -> tuple[bool, str, str]:
    """兼容三元组返回签名，内部走完整可靠焦点还原 + 真实校验链路。"""
    ok, used_method, reason, _details = reliable_type_text(
        text,
        method=method,
        remembered_window=remembered_window,
        explicit_app=explicit_app,
        ops=ops,
    )
    return ok, used_method, reason


def run(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {
            "ok": False,
            "status": "invalid_args",
            "message": "参数无效",
            "speak": "输入文字的参数不对哦。",
        }

    raw_text = args.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        return {
            "ok": False,
            "status": "missing_arg",
            "message": "请告诉我要输入什么文字",
            "speak": "你还没有告诉我要输入什么文字哦。",
        }

    text = raw_text.strip()
    if len(text) > MAX_TYPE_CHARS:
        return {
            "ok": False,
            "status": "text_too_long",
            "message": f"文字过长（最多 {MAX_TYPE_CHARS} 字）",
            "speak": "要输入的文字太长啦，分段告诉我吧。",
        }

    method = str(args.get("method") or "auto").strip().lower()
    if method not in ("auto", "clipboard", "sendinput"):
        method = "auto"

    target_app = ""
    raw_app = args.get("app")
    if isinstance(raw_app, str) and raw_app.strip():
        wl = getattr(ctx, "whitelist", None) if ctx is not None else None
        if wl is not None and hasattr(wl, "focus_app"):
            focus_res = wl.focus_app(raw_app.strip())
            if not focus_res.ok:
                shown = focus_res.name or raw_app.strip()
                reason = focus_res.reason or "focus_failed"
                if reason == "not_running":
                    speak = f"{shown}还没有运行，我没法往里面输入文字哦。"
                elif reason == "not_whitelisted":
                    speak = f"{shown}不在白名单里，我没法切换到它里面输入文字哦。"
                else:
                    speak = f"没能切换到{shown}窗口，所以没有输入文字哦。"
                return {
                    "ok": False,
                    "status": reason,
                    "message": f"无法聚焦 {shown}（{reason}）",
                    "speak": speak,
                    "data": {"app": shown, "reason": reason, "verified": False},
                }
            target_app = focus_res.name
            time.sleep(0.18)

    remembered_window = getattr(ctx, "target_window", None) if ctx is not None else None
    typer = getattr(ctx, "text_typer", None) if ctx is not None else None
    details: dict[str, Any] = {}

    if callable(typer):
        raw_res = typer(text, method)
        if isinstance(raw_res, tuple) and len(raw_res) >= 4:
            ok, used_method, reason = bool(raw_res[0]), str(raw_res[1]), str(raw_res[2])
            if isinstance(raw_res[3], Mapping):
                details = dict(raw_res[3])
        elif isinstance(raw_res, tuple) and len(raw_res) == 3:
            ok, used_method, reason = bool(raw_res[0]), str(raw_res[1]), str(raw_res[2])
        elif isinstance(raw_res, tuple) and len(raw_res) == 2:
            ok, used_method, reason = bool(raw_res[0]), method, str(raw_res[1])
        else:
            ok, used_method, reason = bool(raw_res), method, ("ok" if raw_res else "input_failed")
    else:
        ok, used_method, reason, details = reliable_type_text(
            text,
            method=method,
            remembered_window=remembered_window,
            explicit_app=target_app,
        )

    preview = text if len(text) <= 20 else text[:20] + "…"
    target_win_dict = details.get("target_window") if isinstance(details.get("target_window"), Mapping) else None
    resolved_label = target_app or (
        str(target_win_dict.get("title") or target_win_dict.get("exe_name") or "") if target_win_dict else ""
    )

    if ok:
        where = f"向 {target_app} " if target_app else (f"向 {resolved_label} " if resolved_label else "向当前窗口")
        verify_method = str(details.get("verify_method") or "")
        verify_note = f"，校验：{verify_method}" if verify_method else ""
        return {
            "ok": True,
            "status": "ok",
            "message": f"已{where}输入文字（{len(text)}字，方式：{used_method}{verify_note}）",
            "speak": f"已经帮你输入「{preview}」啦。",
            "data": {
                "text_len": len(text),
                "method": used_method,
                "target_app": target_app,
                "target_window": target_win_dict,
                "verified": bool(details.get("verified", True)),
                "verify_method": verify_method,
                "focus_restored": bool(details.get("focus_restored", False)),
                "control_focus_restored": bool(details.get("control_focus_restored", False)),
                "control_focus_method": str(details.get("control_focus_method") or ""),
            },
        }

    if reason == "no_focused_window":
        speak = "当前没有聚焦的输入窗口，我没能输入文字哦。"
    elif reason == "focus_lost_to_pet":
        speak = "刚才焦点还在桌宠自己身上，没能切回你要输入的软件窗口，请点一下输入框再试哦。"
    elif reason == "focus_restore_failed":
        speak = "没能把焦点切回刚才的软件窗口，所以没有输入文字哦。"
    elif reason == "focus_lost_during_input":
        speak = "输入过程中窗口焦点丢失了，没法确认文字是否输入成功，请再试一次哦。"
    elif reason == "readonly_target":
        speak = "当前光标所在的位置是只读的，没法往里面输入文字哦。"
    elif reason in ("paste_not_reflected", "unverified_input"):
        speak = "我尝试输入文字了，但没有检测到文字进入输入框，请先点一下输入框再试一次哦。"
    elif reason == "unsupported_platform":
        speak = "当前系统不支持自动输入文字哦。"
    else:
        speak = "没能把文字输入到当前窗口，请确认光标已经在输入框里再试一次哦。"

    return {
        "ok": False,
        "status": reason or "input_failed",
        "message": f"输入文字失败（{reason or 'input_failed'}）",
        "speak": speak,
        "data": {
            "method": used_method,
            "reason": reason or "input_failed",
            "target_app": target_app,
            "target_window": target_win_dict,
            "verified": False,
            "verify_method": str(details.get("verify_method") or ""),
            "focus_restored": bool(details.get("focus_restored", False)),
        },
    }
