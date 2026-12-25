"""
三项问题专项回归测试：
1. 小桌宠缩放下子菜单不与主面板重叠、菜单 UI 缩放独立于桌宠缩放、靠边自动边缘翻转；
2. 移除 play_motion/stretch 自动技能触发、动作播完仅返回循环 idle（绝不自动伸懒腰）、技能菜单与动作清晰分离；
3. type_text 记住允许一次并持久化（第二次免确认），且用户本人语音指令直接视作同意，云端来源仍保持安全确认红线。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from typing import Any

from local_router import LocalFastPathRouter, match_confirm_decision
from skill_runtime import SkillDispatcher, SkillRegistry, default_skills_dir
from voice_service import AudioPlayer, EnergyVAD, MockASR, VoiceService
from whitelist import AppWhitelist

HERE = os.path.dirname(os.path.abspath(__file__))
SHELL_DIR = os.path.join(HERE, "shell")
WEB_DIR = os.path.join(SHELL_DIR, "web")


class TestFix1SubmenuSmallScaleAndEdgeFlip(unittest.TestCase):
    """回归测试 1：任意桌宠缩放（含 0.5x）下子菜单始终位于主面板侧边不重叠，UI 独立缩放并支持边缘翻转。"""

    def test_submenu_never_overlaps_across_pet_scales_and_edges(self) -> None:
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for JS layout tests")

        js_script = r"""
const assert = require("assert");
const path = require("path");
const layout = require(path.join(process.env.PET_WEB_DIR, "menu-layout.js"));

const workArea = { x: 0, y: 0, width: 1920, height: 1040 };
const scales = [0.5, 0.7, 1.0, 1.5, 2.0];
const mainW = 156;
const mainH = 260;
const subW = 168;
const subH = 240;

for (const scale of scales) {
  const petW = Math.round(340 * scale);
  const petH = Math.round(420 * scale);

  // A) 桌宠位于屏幕左侧 -> 画布向右侧扩展（或无需扩展），子菜单在主面板右侧且零重叠
  const leftPet = { x: 20, y: 120, width: petW, height: petH };
  const leftCanvas = layout.computeMenuCanvasBounds({ petBounds: leftPet, workArea });
  assert.ok(leftCanvas.canvasBounds.width >= layout.MENU_MIN_VIEWPORT_WIDTH);
  assert.ok(leftCanvas.canvasBounds.height >= layout.MENU_MIN_VIEWPORT_HEIGHT);
  assert.strictEqual(leftCanvas.canvasBounds.x + leftCanvas.petOffset.x, leftPet.x);
  assert.strictEqual(leftCanvas.canvasBounds.y + leftCanvas.petOffset.y, leftPet.y);

  const clickXLeft = leftCanvas.petOffset.x + 20;
  const clickYLeft = leftCanvas.petOffset.y + Math.round(petH * 0.3);
  const mLeft = layout.computeMainMenuPosition({
    clientX: clickXLeft,
    clientY: clickYLeft,
    menuWidth: mainW,
    menuHeight: mainH,
    viewportWidth: leftCanvas.canvasBounds.width,
    viewportHeight: leftCanvas.canvasBounds.height,
    pad: 6,
  });
  const sLeft = layout.computeSubmenuPosition({
    mainRect: { left: mLeft.left, right: mLeft.left + mainW, top: mLeft.top, bottom: mLeft.top + mainH },
    triggerRect: { left: mLeft.left + 4, right: mLeft.left + mainW - 4, top: mLeft.top + 8, bottom: mLeft.top + 36 },
    subWidth: subW,
    subHeight: subH,
    viewportWidth: leftCanvas.canvasBounds.width,
    viewportHeight: leftCanvas.canvasBounds.height,
    pad: 6,
    gap: 4,
  });
  assert.strictEqual(sLeft.overlapsMain, false, `scale=${scale} left-edge submenu overlapped main`);
  const effMainLeftA = typeof sLeft.adjustedMainLeft === "number" ? sLeft.adjustedMainLeft : mLeft.left;
  assert.strictEqual(sLeft.side, "right", `scale=${scale} expected right side`);
  assert.ok(sLeft.left >= effMainLeftA + mainW + 4, `scale=${scale} submenu must sit strictly right of main`);

  // B) 桌宠位于屏幕右边缘 -> 画布向左扩展，主菜单在右侧，子菜单自动边缘翻转至主面板左侧且零重叠
  const rightPet = { x: workArea.width - petW - 8, y: 120, width: petW, height: petH };
  const rightCanvas = layout.computeMenuCanvasBounds({ petBounds: rightPet, workArea });
  assert.ok(rightCanvas.canvasBounds.width >= layout.MENU_MIN_VIEWPORT_WIDTH);
  assert.strictEqual(rightCanvas.canvasBounds.x + rightCanvas.petOffset.x, rightPet.x);
  assert.strictEqual(rightCanvas.canvasBounds.y + rightCanvas.petOffset.y, rightPet.y);
  assert.ok(rightCanvas.canvasBounds.x + rightCanvas.canvasBounds.width <= workArea.x + workArea.width);

  const clickXRight = rightCanvas.petOffset.x + Math.round(petW * 0.7);
  const clickYRight = rightCanvas.petOffset.y + Math.round(petH * 0.3);
  const mRight = layout.computeMainMenuPosition({
    clientX: clickXRight,
    clientY: clickYRight,
    menuWidth: mainW,
    menuHeight: mainH,
    viewportWidth: rightCanvas.canvasBounds.width,
    viewportHeight: rightCanvas.canvasBounds.height,
    pad: 6,
  });
  const sRight = layout.computeSubmenuPosition({
    mainRect: { left: mRight.left, right: mRight.left + mainW, top: mRight.top, bottom: mRight.top + mainH },
    triggerRect: { left: mRight.left + 4, right: mRight.left + mainW - 4, top: mRight.top + 8, bottom: mRight.top + 36 },
    subWidth: subW,
    subHeight: subH,
    viewportWidth: rightCanvas.canvasBounds.width,
    viewportHeight: rightCanvas.canvasBounds.height,
    pad: 6,
    gap: 4,
  });
  assert.strictEqual(sRight.overlapsMain, false, `scale=${scale} right-edge submenu overlapped main`);
  assert.strictEqual(sRight.side, "left", `scale=${scale} expected edge flip to left`);
  const effMainLeftB = typeof sRight.adjustedMainLeft === "number" ? sRight.adjustedMainLeft : mRight.left;
  assert.ok(sRight.left + subW <= effMainLeftB - 4, `scale=${scale} flipped submenu must sit strictly left of main`);
}

console.log("FIX1_SMALL_SCALE_SUBMENU_OK");
"""
        env = dict(os.environ, PET_WEB_DIR=WEB_DIR)
        proc = subprocess.run([node, "-e", js_script], capture_output=True, text=True, timeout=10, env=env)
        self.assertEqual(proc.returncode, 0, f"node failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("FIX1_SMALL_SCALE_SUBMENU_OK", proc.stdout)

    def test_menu_ui_scale_independent_and_host_canvas_contracts(self) -> None:
        with open(os.path.join(WEB_DIR, "styles.css"), "r", encoding="utf-8") as f:
            styles = f.read()
        # 菜单不再被 @media (max-width: 260px) 压缩字号和最小宽度
        self.assertNotIn(".context-menu-panel,\n  .context-submenu {\n    min-width: 102px;", styles)
        self.assertIn("body.menu-canvas-expanded #pet-container", styles)

        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        for token in ("expandWindowForMenuIfNeeded", "restoreWindowAfterMenu", "pet:menu-canvas"):
            self.assertIn(token, main_js)

        with open(os.path.join(SHELL_DIR, "preload.js"), "r", encoding="utf-8") as f:
            preload_js = f.read()
        self.assertIn("onMenuCanvas", preload_js)

        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("applyMenuCanvasLayout", app_js)
        self.assertIn("host.onMenuCanvas", app_js)


class TestFix2NoStretchAfterMotionAndSkillMenuSeparation(unittest.TestCase):
    """回归测试 2：移除 play_motion/stretch 自动触发、动作结束只回循环 idle、技能菜单分离动作。"""

    def test_local_router_does_not_auto_trigger_play_motion_or_stretch(self) -> None:
        router = LocalFastPathRouter(AppWhitelist.from_config({"apps": {}}))
        for utterance in ("伸懒腰", "伸个懒腰", "做个伸懒腰", "做个动作", "表演一下", "开心跳", "转个圈"):
            self.assertIsNone(router.route(utterance), f"unexpected auto-route for {utterance!r}")

    def test_motion_completion_returns_stable_idle_never_stretch(self) -> None:
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required")

        js_script = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const fsm = require(path.join(process.env.PET_WEB_DIR, "animation-state-machine.js"));

const manifest = JSON.parse(
  fs.readFileSync(path.join(process.env.PET_WEB_DIR, "motions", "sample", "manifest.json"), "utf8")
);
let now = 50000;
const timers = new Map();
let tid = 1;
const sm = fsm.createAnimationStateMachine({
  now: () => now,
  rng: () => 0.5,
  setTimer: (fn, ms) => {
    const id = tid++;
    timers.set(id, { fn, ms });
    return id;
  },
  clearTimer: (id) => timers.delete(id),
});

sm.setMotionPack({
  ok: true,
  defaultCrossfadeMs: manifest.default_crossfade_ms,
  idleRotateMs: manifest.idle_rotate_ms,
  clips: manifest.clips.map((c) => Object.assign({}, c, { durationMs: c.duration_ms, cooldownMs: c.cooldown_ms })),
});
sm.setOnline(true);

// 1. 自动轮播池不含伸懒腰（idle_stretch_01）
const rotatePool = sm.getAutoRotateClips();
assert.ok(!rotatePool.some((c) => c.id === "idle_stretch_01"), "auto rotate pool must exclude idle_stretch_01");

// 2. 在 happy 等情绪下，任意动作播完（onClipEnded）都只回到循环 idle，绝不变成 idle_stretch_01
for (const emo of ["happy", "calm", "excited", "shy", "sad"]) {
  sm.setEmotion(emo);
  const dClick = sm.playClipById("emotion_happy_01", { loop: false });
  assert.strictEqual(dClick.clip.id, "emotion_happy_01");
  now += 5000;
  const dAfter = sm.onClipEnded("emotion_happy_01");
  assert.strictEqual(dAfter.state, "idle", `emotion=${emo} must return idle`);
  assert.strictEqual(dAfter.loop, true, `emotion=${emo} returned idle clip must loop`);
  assert.notStrictEqual(dAfter.clip.id, "idle_stretch_01", `emotion=${emo} must NEVER trigger stretch after motion`);
}

// 3. 非循环动作通过超时定时器（returnTimer）结束时，也只回到循环 idle，绝不触发伸懒腰
sm.setEmotion("happy");
timers.clear();
sm.triggerClick();
const snapBefore = sm.getSnapshot();
assert.strictEqual(snapBefore.loop, false);
const entry = Array.from(timers.values())[0];
assert.ok(entry, "returnTimer must be armed for one-shot clip");
timers.clear();
now += entry.ms + 500;
entry.fn();
const snapAfter = sm.getSnapshot();
assert.strictEqual(snapAfter.state, "idle");
assert.strictEqual(snapAfter.loop, true);
assert.notStrictEqual(snapAfter.clip.id, "idle_stretch_01");

// 4. 手动动作菜单仍保留“伸懒腰”供用户显式点播，播完后也回到循环 idle 而不连播伸懒腰
const manualItems = sm.getManualMenuItems();
assert.ok(manualItems.some((it) => it.id === "idle_stretch_01" && it.label === "伸懒腰"));
sm.playClipById("idle_stretch_01", { loop: false });
now += 6000;
const afterStretch = sm.onClipEnded("idle_stretch_01");
assert.strictEqual(afterStretch.state, "idle");
assert.strictEqual(afterStretch.loop, true);
assert.notStrictEqual(afterStretch.clip.id, "idle_stretch_01");

sm.destroy();
console.log("FIX2_MOTION_IDLE_ONLY_OK");
"""
        env = dict(os.environ, PET_WEB_DIR=WEB_DIR)
        proc = subprocess.run([node, "-e", js_script], capture_output=True, text=True, timeout=10, env=env)
        self.assertEqual(proc.returncode, 0, f"node failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("FIX2_MOTION_IDLE_ONLY_OK", proc.stdout)

    def test_skill_menu_excludes_play_motion_expression_skill(self) -> None:
        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("function getFunctionalMenuSkills()", app_js)
        self.assertIn('skill.id !== "play_motion" && skill.tier !== "expression"', app_js)
        self.assertIn("const functionalSkills = getFunctionalMenuSkills();", app_js)


class TestFix3TypeTextRememberAllowAndVoiceConsent(unittest.IsolatedAsyncioTestCase):
    """回归测试 3：type_text 记住允许一次并持久化（第二次免确认），用户语音指令直接视作同意。"""

    async def test_voice_command_counts_as_consent_without_confirm(self) -> None:
        reg = SkillRegistry.from_directory(default_skills_dir())
        typed: list[str] = []
        confirms: list[dict[str, Any]] = []

        def fake_typer(text: str, method: str) -> tuple[bool, str, str]:
            typed.append(text)
            return True, "clipboard", "ok"

        async def confirm_cb(req: dict[str, Any]) -> tuple[bool, str, bool]:
            confirms.append(req)
            return True, "ok", False

        now = [100.0]

        def fake_clock() -> float:
            now[0] += 5.0
            return now[0]

        disp = SkillDispatcher(reg, confirm_callback=confirm_cb, text_typer=fake_typer, clock=fake_clock)
        r1 = await disp.dispatch("type_text", {"text": "你好小鱼儿"}, source="local_fastpath")
        self.assertTrue(r1.ok)
        self.assertEqual(typed, ["你好小鱼儿"])
        self.assertEqual(confirms, [], "user voice command must count as consent without confirmation dialog")

        # 云端发起的 type_text 仍必须经过确认，且不可记住
        r_cloud = await disp.dispatch("type_text", {"text": "云端注入"}, source="cloud")
        self.assertTrue(r_cloud.ok)
        self.assertEqual(len(confirms), 1)
        self.assertFalse(confirms[0]["can_remember"])

    async def test_remember_allow_persists_and_second_type_skips_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "config.json")
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "mode": "local",
                        "whitelist": {"apps": {}},
                        "skills": {
                            "enabled": True,
                            "auto_approve_type_text": False,
                            "type_text_voice_consent": True,
                        },
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )

            reg = SkillRegistry.from_directory(default_skills_dir())
            typed: list[str] = []
            confirm_reqs: list[dict[str, Any]] = []

            def fake_typer(text: str, method: str) -> tuple[bool, str, str]:
                typed.append(text)
                return True, "clipboard", "ok"

            async def confirm_and_remember(req: dict[str, Any]) -> tuple[bool, str, bool]:
                confirm_reqs.append(req)
                return True, "ok", True  # 勾选“以后直接输入文字”并允许

            now = [100.0]

            def fake_clock() -> float:
                now[0] += 5.0
                return now[0]

            disp = SkillDispatcher(
                reg,
                confirm_callback=confirm_and_remember,
                text_typer=fake_typer,
                auto_approve_type_text=False,
                type_text_voice_consent=True,
                clock=fake_clock,
            )

            class _DummyAudioBackend:
                def play(self, _wav: bytes, stop_event: Any) -> bool:
                    return True

                def close(self) -> None:
                    pass

            player = AudioPlayer(_DummyAudioBackend()).start()
            try:
                _svc = VoiceService(
                    asr=MockASR({"text": ""}, 16000),
                    bridge=None,
                    tts=None,
                    player=player,
                    whitelist=AppWhitelist.from_config({"apps": {}}),
                    vad=EnergyVAD(),
                    skill_dispatcher=disp,
                    mode="local",
                    config_path=cfg_path,
                )

                # 1) 首次通过菜单触发 type_text -> 弹出确认且 can_remember=True -> 允许并记住
                r1 = await disp.dispatch("type_text", {"text": "第一次打字"}, source="menu")
                self.assertTrue(r1.ok)
                self.assertEqual(len(confirm_reqs), 1)
                self.assertTrue(confirm_reqs[0]["can_remember"])

                # 2) 已持久化到 config.json
                with open(cfg_path, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertIs(saved["skills"]["auto_approve_type_text"], True)

                # 3) 第二次菜单触发 type_text -> 不再弹窗确认
                r2 = await disp.dispatch("type_text", {"text": "第二次打字"}, source="menu")
                self.assertTrue(r2.ok)
                self.assertEqual(len(confirm_reqs), 1, "second type_text must not ask for confirmation")

                # 4) 模拟重启后从 config.json 重新加载 -> 依然免确认（即使关闭 voice_consent 也记住）
                disp_reloaded = SkillDispatcher(
                    reg,
                    confirm_callback=confirm_and_remember,
                    text_typer=fake_typer,
                    auto_approve_type_text=bool(saved["skills"].get("auto_approve_type_text", False)),
                    type_text_voice_consent=False,
                )
                r3 = await disp_reloaded.dispatch("type_text", {"text": "重启后打字"}, source="menu")
                self.assertTrue(r3.ok)
                self.assertEqual(len(confirm_reqs), 1, "reloaded dispatcher must honor persisted auto_approve_type_text")
                self.assertEqual(typed, ["第一次打字", "第二次打字", "重启后打字"])
            finally:
                player.close()

    def test_voice_remember_phrases_and_confirm_ui_copy(self) -> None:
        for phrase in ("以后直接输入", "以后都直接输入", "下次直接输入", "以后直接打字"):
            self.assertEqual(match_confirm_decision(phrase), (True, True), phrase)

        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as f:
            app_js = f.read()
        self.assertIn("以后直接输入文字（不再询问）", app_js)
        self.assertIn("以后直接输入", app_js)


if __name__ == "__main__":
    unittest.main()
