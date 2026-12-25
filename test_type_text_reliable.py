"""type_text 可靠输入专项测试：焦点还原、Electron 适配、UIA/剪贴板真实校验与诚实失败。"""
from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import importlib.util
import logging
import os
import sys
import threading
import time
import unittest
from typing import Any, Optional

from skill_runtime import SkillDispatcher, SkillRegistry, default_skills_dir

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLER_PATH = os.path.join(HERE, "skills", "type_text", "handler.py")


def _load_type_text_module():
    spec = importlib.util.spec_from_file_location("_test_type_text_handler", HANDLER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


tt = _load_type_text_module()


class _FakePlatformOps(tt.PlatformOps):
    """可编排的模拟 Win32/UIA/Clipboard 平台环境，用于确定性覆盖各种 Electron 与焦点故障场景。"""

    def __init__(
        self,
        *,
        fg: Optional[tt.WindowInfo],
        windows: Optional[dict[int, tt.WindowInfo]] = None,
        focus_succeeds: bool = True,
        uia_mode: str = "value",  # "value" | "none" | "readonly" | "unchanged"
        initial_field_text: str = "",
        accept_paste: bool = True,
        clipboard_initial: Optional[str] = "user-original-clip",
        lose_focus_after_paste: bool = False,
        pet_window: Optional[tt.WindowInfo] = None,
    ) -> None:
        self.fg = fg
        self.windows = dict(windows or {})
        if fg is not None:
            self.windows[fg.hwnd] = fg
        self.focus_succeeds = focus_succeeds
        self.uia_mode = uia_mode
        self.field_text = initial_field_text
        self.accept_paste = accept_paste
        self.clipboard: Optional[str] = clipboard_initial
        self.lose_focus_after_paste = lose_focus_after_paste
        self.pet_window = pet_window or tt.WindowInfo(
            hwnd=9999,
            pid=9000,
            title="小鱼儿桌宠",
            class_name="Chrome_WidgetWin_1",
            exe_name="electron.exe",
        )
        self.focus_calls: list[int] = []
        self.control_focus_calls: list[tt.WindowInfo] = []
        self.control_focus_result: tuple[bool, str] = (True, "uia_setfocus")
        self.paste_calls: int = 0
        self.readback_calls: int = 0
        self.sleeps: list[float] = []

    def is_supported_platform(self) -> bool:
        return True

    def get_foreground_window(self) -> Optional[tt.WindowInfo]:
        return self.fg

    def get_window_info(self, hwnd: int) -> Optional[tt.WindowInfo]:
        return self.windows.get(hwnd)

    def focus_hwnd(self, hwnd: int, timeout_sec: float = 0.25) -> bool:
        self.focus_calls.append(hwnd)
        if not self.focus_succeeds:
            return False
        win = self.windows.get(hwnd)
        if win is None:
            return False
        self.fg = win
        return True

    def restore_control_focus(self, target: tt.WindowInfo, timeout_sec: float = 0.25) -> tuple[bool, str]:
        self.control_focus_calls.append(target)
        return self.control_focus_result

    def inspect_focused_element(self) -> tt.FocusElementInfo:
        if self.uia_mode == "readonly":
            return tt.FocusElementInfo(
                available=True,
                pid=self.fg.pid if self.fg else 0,
                control_type=50004,
                control_type_name="Edit",
                class_name="Edit",
                has_keyboard_focus=True,
                is_enabled=True,
                is_read_only=True,
                supports_value=True,
                text_value=self.field_text,
                text_source="uia_value",
            )
        if self.uia_mode in ("value", "unchanged"):
            return tt.FocusElementInfo(
                available=True,
                pid=self.fg.pid if self.fg else 0,
                control_type=50004,
                control_type_name="Edit",
                class_name="Chrome_RenderWidgetHostHWND",
                has_keyboard_focus=True,
                is_enabled=True,
                is_read_only=False,
                supports_value=True,
                text_value=self.field_text,
                text_source="uia_value",
            )
        return tt.FocusElementInfo(
            available=True,
            pid=self.fg.pid if self.fg else 0,
            control_type=50030,
            control_type_name="Document",
            class_name="Chrome_RenderWidgetHostHWND",
            has_keyboard_focus=True,
            is_enabled=True,
            is_read_only=None,
            supports_value=False,
            supports_text=False,
            text_value=None,
            text_source="",
        )

    def read_clipboard(self) -> tuple[bool, Optional[str]]:
        return True, self.clipboard

    def write_clipboard(self, text: str) -> bool:
        self.clipboard = text
        return True

    def release_modifiers(self) -> None:
        return

    def send_paste(self) -> bool:
        self.paste_calls += 1
        if self.accept_paste and self.uia_mode != "unchanged" and self.clipboard is not None:
            self.field_text += self.clipboard
        if self.lose_focus_after_paste:
            self.fg = self.pet_window
        return True

    def send_select_all_and_copy(self, *, wait_after_select: float = 0.04, wait_after_copy: float = 0.12) -> bool:
        self.readback_calls += 1
        if self.accept_paste and self.field_text:
            self.clipboard = self.field_text
        # 若不接受粘贴（光标不在输入框内），Ctrl+C 不会改动剪贴板（保持探针不变）
        return True

    def sleep(self, sec: float) -> None:
        self.sleeps.append(sec)


class TestReliableTypeText(unittest.IsolatedAsyncioTestCase):
    def _zcode_win(self) -> tt.WindowInfo:
        return tt.WindowInfo(
            hwnd=12345,
            pid=4567,
            title="ZCode - main.py",
            class_name="Chrome_WidgetWin_1",
            exe_name="ZCode.exe",
        )

    def _pet_win(self) -> tt.WindowInfo:
        return tt.WindowInfo(
            hwnd=9999,
            pid=9000,
            title="小鱼儿桌宠",
            class_name="Chrome_WidgetWin_1",
            exe_name="electron.exe",
        )

    def test_pet_window_detection_does_not_misclassify_zcode(self) -> None:
        self.assertTrue(tt.is_pet_window(self._pet_win()))
        self.assertTrue(tt.is_pet_window(tt.WindowInfo(hwnd=1, pid=2, title="小鱼儿桌宠 · 设置", exe_name="XiaoYuErPet.exe")))
        self.assertFalse(tt.is_pet_window(self._zcode_win()))
        self.assertTrue(tt.is_chromium_window(self._zcode_win()))

    def test_restore_focus_from_pet_to_zcode_and_verify_via_uia(self) -> None:
        zcode = self._zcode_win()
        pet = self._pet_win()
        ops = _FakePlatformOps(
            fg=pet,
            windows={zcode.hwnd: zcode, pet.hwnd: pet},
            uia_mode="value",
            initial_field_text="",
            clipboard_initial="original-user-clipboard",
        )
        ok, used, reason, details = tt.reliable_type_text(
            "我喜欢你",
            method="auto",
            remembered_window=zcode.to_dict(),
            ops=ops,
        )
        self.assertTrue(ok)
        self.assertEqual(used, "clipboard")
        self.assertEqual(reason, "ok")
        self.assertTrue(details["focus_restored"])
        self.assertTrue(details["verified"])
        self.assertEqual(details["verify_method"], "uia_value")
        self.assertEqual(ops.focus_calls, [zcode.hwnd])
        self.assertEqual(ops.field_text, "我喜欢你")
        # 验证完成后原剪贴板被安全恢复
        self.assertEqual(ops.clipboard, "original-user-clipboard")
        # Electron/Chromium 粘贴等待时间必须充裕（>= 0.2s），避免竞态
        self.assertTrue(any(s >= 0.20 for s in ops.sleeps), f"expected >=0.2s wait for Chromium, got {ops.sleeps}")

    def test_electron_without_uia_value_verifies_via_clipboard_readback(self) -> None:
        zcode = self._zcode_win()
        ops = _FakePlatformOps(
            fg=zcode,
            uia_mode="none",
            initial_field_text="",
            accept_paste=True,
            clipboard_initial="keep-my-clipboard",
        )
        ok, used, reason, details = tt.reliable_type_text("hello ZCode", method="auto", ops=ops)
        self.assertTrue(ok)
        self.assertEqual(used, "clipboard")
        self.assertEqual(reason, "ok")
        self.assertTrue(details["verified"])
        self.assertEqual(details["verify_method"], "clipboard_readback")
        self.assertEqual(ops.readback_calls, 1)
        self.assertEqual(ops.clipboard, "keep-my-clipboard")

    def test_honest_failure_when_focus_stuck_on_pet(self) -> None:
        zcode = self._zcode_win()
        pet = self._pet_win()
        ops = _FakePlatformOps(
            fg=pet,
            windows={zcode.hwnd: zcode, pet.hwnd: pet},
            focus_succeeds=False,
        )
        ok, _used, reason, details = tt.reliable_type_text(
            "我喜欢你",
            remembered_window=zcode.to_dict(),
            ops=ops,
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "focus_lost_to_pet")
        self.assertFalse(details["verified"])
        # 绝不向桌宠自身盲目发送 Ctrl+V
        self.assertEqual(ops.paste_calls, 0)

    def test_honest_failure_when_paste_not_reflected_in_uia(self) -> None:
        zcode = self._zcode_win()
        ops = _FakePlatformOps(
            fg=zcode,
            uia_mode="unchanged",
            initial_field_text="已有内容",
            accept_paste=False,
            clipboard_initial="keep-clip",
        )
        ok, _used, reason, details = tt.reliable_type_text("我喜欢你", ops=ops)
        self.assertFalse(ok)
        self.assertEqual(reason, "paste_not_reflected")
        self.assertFalse(details["verified"])
        self.assertEqual(ops.clipboard, "keep-clip")

    def test_honest_failure_when_unverified_by_both_uia_and_clipboard(self) -> None:
        zcode = self._zcode_win()
        ops = _FakePlatformOps(
            fg=zcode,
            uia_mode="none",
            initial_field_text="",
            accept_paste=False,
            clipboard_initial="keep-clip",
        )
        ok, _used, reason, details = tt.reliable_type_text("我喜欢你", ops=ops)
        self.assertFalse(ok)
        self.assertEqual(reason, "unverified_input")
        self.assertFalse(details["verified"])
        self.assertEqual(ops.clipboard, "keep-clip")

    def test_honest_failure_when_readonly_target(self) -> None:
        zcode = self._zcode_win()
        ops = _FakePlatformOps(fg=zcode, uia_mode="readonly", initial_field_text="readonly")
        ok, _used, reason, _details = tt.reliable_type_text("我喜欢你", ops=ops)
        self.assertFalse(ok)
        self.assertEqual(reason, "readonly_target")
        self.assertEqual(ops.paste_calls, 0)

    def test_honest_failure_when_focus_lost_during_input(self) -> None:
        zcode = self._zcode_win()
        ops = _FakePlatformOps(fg=zcode, lose_focus_after_paste=True)
        ok, _used, reason, details = tt.reliable_type_text("我喜欢你", ops=ops)
        self.assertFalse(ok)
        self.assertEqual(reason, "focus_lost_during_input")
        self.assertFalse(details["verified"])

    async def test_dispatcher_captures_pre_confirm_window_and_passes_to_skill(self) -> None:
        reg = SkillRegistry.from_directory(default_skills_dir())
        zcode_snap = self._zcode_win().to_dict()
        captured_in_handler: list[Any] = []

        # 模拟确认弹窗弹出前前台是 ZCode，确认期间前台被桌宠抢走
        state = {"fg": zcode_snap}

        def fake_capture():
            return state["fg"]

        async def confirm_cb(_req: dict[str, Any]) -> tuple[bool, str, bool]:
            # 确认期间桌宠被点击
            state["fg"] = None
            return True, "ok", False

        def spy_typer(text: str, method: str):
            return True, "clipboard", "ok", {"verified": True, "verify_method": "uia_value", "target_window": zcode_snap}

        disp = SkillDispatcher(
            reg,
            confirm_callback=confirm_cb,
            foreground_capture=fake_capture,
            text_typer=spy_typer,
        )
        # 替换 handler 侧检查 ctx.target_window 是否正确透传
        orig_skill = reg.get("type_text")
        assert orig_skill is not None
        orig_handler = orig_skill.handler

        def wrapped_handler(args: dict[str, Any], ctx: Any = None) -> dict[str, Any]:
            captured_in_handler.append(getattr(ctx, "target_window", None))
            return orig_handler(args, ctx)

        orig_skill.handler = wrapped_handler
        try:
            res = await disp.dispatch("type_text", {"text": "我喜欢你"}, source="local_fastpath")
        finally:
            orig_skill.handler = orig_handler

        self.assertTrue(res.ok)
        self.assertEqual(len(captured_in_handler), 1)
        self.assertEqual(captured_in_handler[0]["hwnd"], zcode_snap["hwnd"])
        self.assertEqual(captured_in_handler[0]["exe_name"], "ZCode.exe")

    def test_shell_main_confirm_dialog_does_not_steal_focus(self) -> None:
        with open(os.path.join(HERE, "shell", "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()

        # 桌宠主窗必须以非激活模式创建（focusable: false -> Win32 WS_EX_NOACTIVATE，show: false + showInactive）
        c_start = main_js.index("function createPetWindow()")
        c_end = main_js.index("function registerShortcuts()")
        create_block = main_js[c_start:c_end]
        self.assertIn("focusable: false", create_block)
        self.assertIn("show: false", create_block)
        self.assertIn("showInactive", create_block)
        self.assertNotIn("mainWindow.focus()", create_block)

        # 确认弹层打开/隐藏绝不抢占前台焦点
        start = main_js.index('ipcMain.on("pet:confirm-active"')
        end = main_js.index('ipcMain.on("pet:toggle-passthrough"')
        block = main_js[start:end]
        self.assertIn("showInactive", block)
        self.assertNotIn("mainWindow.focus()", block)
        self.assertIn("mainWindow.blur()", block)

        # second-instance 唤醒桌宠主窗同样不抢焦点
        s_start = main_js.index('app.on("second-instance"')
        s_end = main_js.index("app.whenReady()")
        second_block = main_js[s_start:s_end]
        self.assertIn("mainWindow.showInactive", second_block)
        self.assertNotIn("mainWindow.focus()", second_block)

    def test_restore_exact_input_control_focus_when_caret_lost_in_zcode(self) -> None:
        """
        模拟用户点击 ZCode 输入框出现光标后，窗口仍在或被切走但内部输入框失焦：
        reliable_type_text 必须还原顶层窗口并调用 restore_control_focus 精确还原输入控件后再粘贴校验。
        """
        zcode_remembered = tt.WindowInfo(
            hwnd=12345,
            pid=4567,
            tid=888,
            title="ZCode - main.py",
            class_name="Chrome_WidgetWin_1",
            exe_name="ZCode.exe",
            focus_hwnd=12399,
            caret_hwnd=12399,
            caret_rect=(420, 680, 422, 700),
            uia_control_type=50004,
            uia_control_type_name="Edit",
            uia_name="聊天输入框",
            uia_automation_id="chat-input",
            uia_rect=(400, 660, 900, 720),
            uia_has_keyboard_focus=True,
        )
        ops = _FakePlatformOps(
            fg=zcode_remembered,
            windows={zcode_remembered.hwnd: zcode_remembered},
            uia_mode="value",
            initial_field_text="",
            clipboard_initial="orig-clip",
        )
        ops.control_focus_result = (True, "uia_setfocus")

        ok, used, reason, details = tt.reliable_type_text(
            "你好 ZCode",
            method="auto",
            remembered_window=zcode_remembered.to_dict(),
            ops=ops,
        )
        self.assertTrue(ok)
        self.assertEqual(used, "clipboard")
        self.assertEqual(reason, "ok")
        self.assertTrue(details["verified"])
        self.assertTrue(details["control_focus_restored"])
        self.assertEqual(details["control_focus_method"], "uia_setfocus")
        self.assertEqual(len(ops.control_focus_calls), 1)
        self.assertEqual(ops.control_focus_calls[0].focus_hwnd, 12399)
        self.assertEqual(ops.control_focus_calls[0].uia_automation_id, "chat-input")
        self.assertEqual(ops.field_text, "你好 ZCode")
        self.assertEqual(ops.clipboard, "orig-clip")

    def test_dispatcher_preserves_exact_control_hint_across_secondary_capture(self) -> None:
        """
        ASR 前捕获到完整控件信息（focus_hwnd/caret_rect/uia_rect），若确认前二次捕获同窗口
        暂缺控件线索，SkillDispatcher 必须保留 ASR 前记住的精确输入控件。
        """
        reg = SkillRegistry.from_directory(default_skills_dir())
        snaps = [
            {
                "hwnd": 12345,
                "pid": 4567,
                "title": "ZCode",
                "exe_name": "ZCode.exe",
                "focus_hwnd": 12399,
                "caret_hwnd": 12399,
                "caret_rect": [420, 680, 422, 700],
                "uia_control_type": 50004,
                "uia_control_type_name": "Edit",
                "uia_automation_id": "chat-input",
                "uia_rect": [400, 660, 900, 720],
            },
            {
                "hwnd": 12345,
                "pid": 4567,
                "title": "ZCode",
                "exe_name": "ZCode.exe",
                "focus_hwnd": 0,
                "caret_hwnd": 0,
                "caret_rect": None,
            },
        ]
        idx = {"n": 0}

        def fake_cap():
            i = min(idx["n"], len(snaps) - 1)
            idx["n"] += 1
            return snaps[i]

        disp = SkillDispatcher(reg, foreground_capture=fake_cap)
        first = disp.capture_foreground_window()
        second = disp.capture_foreground_window()
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(second["focus_hwnd"], 12399)
        self.assertEqual(second["caret_hwnd"], 12399)
        self.assertEqual(second["uia_automation_id"], "chat-input")
        self.assertEqual(second["uia_rect"], [400, 660, 900, 720])

    @unittest.skipUnless(sys.platform == "win32", "Windows-only WS_EX_NOACTIVATE test")
    def test_live_windows_ws_ex_noactivate_style_helper(self) -> None:
        """真实 Windows 验证 WS_EX_NOACTIVATE 样式检测与附加。"""
        user32 = ctypes.windll.user32
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND
        hwnd = user32.CreateWindowExW(
            0, "STATIC", "xye_noactivate_probe",
            0x00000000,
            0, 0, 100, 100,
            None, None, None, None,
        )
        self.assertTrue(hwnd)
        try:
            self.assertFalse(tt.window_has_noactivate(hwnd))
            self.assertTrue(tt.ensure_window_noactivate(hwnd))
            self.assertTrue(tt.window_has_noactivate(hwnd))
        finally:
            user32.DestroyWindow(hwnd)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only live UIA/Win32 test")
    def test_live_windows_win32_edit_uia_and_clipboard_evidence(self) -> None:
        """
        真实 Windows 验证：创建原生 Win32 EDIT 控件，实测纯 ctypes UIA COM 读取 ValuePattern
        与剪贴板读写恢复，输出真实日志证据（不修改用户其他窗口）。
        """
        user32 = ctypes.windll.user32
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND

        # 验证真实剪贴板保存/写入/回读/恢复
        ok_orig, orig_clip = tt.read_clipboard_safe()
        self.assertTrue(ok_orig, "clipboard should be readable on Windows")
        probe = "__xye_live_clip_probe_我喜欢你__"
        try:
            self.assertTrue(tt.write_clipboard_safe(probe))
            ok_chk, val_chk = tt.read_clipboard_safe()
            self.assertTrue(ok_chk)
            self.assertEqual(val_chk, probe)
        finally:
            if orig_clip is not None:
                tt.write_clipboard_safe(orig_clip)

        # 验证真实 Win32 EDIT 窗口信息与 UIA ValuePattern COM 接口
        hwnd = user32.CreateWindowExW(
            0, "EDIT", "初始内容_小鱼儿",
            0x00CF0000 | 0x00000004,
            120, 120, 320, 90,
            None, None, None, None,
        )
        self.assertTrue(hwnd, "failed to create native Win32 EDIT window")
        try:
            winfo = tt.get_window_info(hwnd)
            self.assertIsNotNone(winfo)
            self.assertEqual(winfo.class_name, "Edit")
            self.assertEqual(winfo.title, "初始内容_小鱼儿")
            self.assertFalse(tt.is_pet_window(winfo))

            # 用 ElementFromHandle 直接验证 COM ValuePattern 读写（无需抢占用户桌面焦点）
            ole32 = ctypes.windll.ole32
            oleaut32 = ctypes.windll.oleaut32
            oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
            co_hr = int(ole32.CoInitializeEx(None, tt._COINIT_APARTMENTTHREADED)) & 0xFFFFFFFF
            co_inited = co_hr in (0, 1)
            uia = ctypes.c_void_p()
            elem = ctypes.c_void_p()
            vp = ctypes.c_void_p()
            try:
                hr = int(
                    ole32.CoCreateInstance(
                        ctypes.byref(tt._CLSID_CUIAutomation),
                        None,
                        tt._CLSCTX_INPROC_SERVER,
                        ctypes.byref(tt._IID_IUIAutomation),
                        ctypes.byref(uia),
                    )
                ) & 0xFFFFFFFF
                self.assertEqual(hr, 0)
                vt = tt._com_vtable(uia)
                elem_from_hwnd = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))(vt[6])
                self.assertEqual(int(elem_from_hwnd(uia, hwnd, ctypes.byref(elem))) & 0xFFFFFFFF, 0)
                ev = tt._com_vtable(elem)
                get_pattern = ctypes.WINFUNCTYPE(
                    ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(tt._GUID), ctypes.POINTER(ctypes.c_void_p)
                )(ev[14])
                self.assertEqual(
                    int(get_pattern(elem, tt._UIA_VALUE_PATTERN_ID, ctypes.byref(tt._IID_IUIAutomationValuePattern), ctypes.byref(vp))) & 0xFFFFFFFF,
                    0,
                )
                self.assertTrue(vp.value)
                vv = tt._com_vtable(vp)
                b_before = ctypes.c_void_p()
                ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(vv[4])(vp, ctypes.byref(b_before))
                before_str = tt._bstr_to_str(b_before, oleaut32)
                self.assertEqual(before_str, "初始内容_小鱼儿")

                # 模拟写入新内容后 UIA 实时读出并校验通过
                user32.SetWindowTextW(hwnd, "初始内容_小鱼儿我喜欢你")
                b_after = ctypes.c_void_p()
                ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(vv[4])(vp, ctypes.byref(b_after))
                after_str = tt._bstr_to_str(b_after, oleaut32)
                self.assertEqual(after_str, "初始内容_小鱼儿我喜欢你")
                self.assertTrue(tt.text_appeared_in_target("我喜欢你", after_str, before_str))
            finally:
                tt._com_release(vp)
                tt._com_release(elem)
                tt._com_release(uia)
                if co_inited:
                    ole32.CoUninitialize()
        finally:
            user32.DestroyWindow(hwnd)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    unittest.main()
