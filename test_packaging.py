# test_packaging.py
"""
Packaging Phase 1 离线单元测试与打包安全契约校验。
覆盖：
1. shell/user-data.js：首次运行种子初始化、升级不覆盖用户文件、配置读写与向导判定；
2. shell/runtime-manager.js：外部 GPT-SoVITS HTTP 状态探测与启动命令解析；
3. build/electron-builder.yml 与 scripts/*.ps1：NSIS 用户级配置、排除 config.json 与 *.webm 硬规则。
"""
from __future__ import annotations

import http.server
import os
import shutil
import subprocess
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SHELL_DIR = os.path.join(HERE, "shell")
BUILD_YML = os.path.join(HERE, "build", "electron-builder.yml")
PACKAGING_MD = os.path.join(HERE, "PACKAGING.md")


class TestPackagingContracts(unittest.TestCase):
    def test_packaging_files_and_hard_rules_present(self) -> None:
        self.assertTrue(os.path.isfile(BUILD_YML), "missing build/electron-builder.yml")
        self.assertTrue(os.path.isfile(PACKAGING_MD), "missing PACKAGING.md")
        for script_name in ("prepare-stage.ps1", "prepare-python-embed.ps1", "build-installer.ps1"):
            self.assertTrue(os.path.isfile(os.path.join(HERE, "scripts", script_name)), f"missing {script_name}")

        with open(BUILD_YML, "r", encoding="utf-8") as f:
            yml = f.read()
        for token in (
            "perMachine: false",
            "allowToChangeInstallationDirectory: true",
            "createDesktopShortcut: true",
            "createStartMenuShortcut: true",
            "deleteAppDataOnUninstall: false",
            "electronDist: ./node_modules/electron/dist",
            "!web/motions/sample/clips/*.webm",
            "!config.json",
            "python-embed",
            "- shortcut-scanner.js",
        ):
            self.assertIn(token, yml)

        with open(os.path.join(SHELL_DIR, "main.js"), "r", encoding="utf-8") as f:
            main_js = f.read()
        self.assertIn("requestSingleInstanceLock", main_js)
        self.assertIn("second-instance", main_js)
        self.assertIn("setLoginItemSettings", main_js)
        self.assertIn("openSetupWindow", main_js)
        self.assertNotIn("config.json", main_js)

        import re
        for rel_mod in re.findall(r"""require\(\s*['"]\./([^'"]+)['"]\s*\)""", main_js):
            mod_file = rel_mod if rel_mod.endswith(".js") else f"{rel_mod}.js"
            self.assertIn(
                f"- {mod_file}",
                yml,
                f"main.js requires ./{rel_mod} but {mod_file} is missing from build/electron-builder.yml files",
            )

    def test_user_data_seed_upgrade_and_wizard_logic(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not available")

        with tempfile.TemporaryDirectory() as tmpdir:
            js = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const ud = require(path.join(process.env.PET_SHELL_DIR, "user-data.js"));

const tmp = process.env.PET_TEST_TMP;
const userDir = path.join(tmp, "appdata", "XiaoYuErPet");
const srcDir = path.join(tmp, "defaults");
fs.mkdirSync(path.join(srcDir, "skills", "tell_time"), { recursive: true });
fs.mkdirSync(path.join(srcDir, "motions", "sample", "clips"), { recursive: true });

fs.writeFileSync(path.join(srcDir, "config.example.json"), JSON.stringify({
  bridge: { url: "ws://<CLOUD_HOST>:18765", token: "<PET_BRIDGE_TOKEN>" },
  asr: { provider: "openai_compatible", openai_compatible: { api_key: "<ASR_API_KEY>" } },
  tts: { base_url: "http://127.0.0.1:9880" },
}), "utf8");
fs.writeFileSync(path.join(srcDir, "skills", "tell_time", "skill.json"), '{"id":"tell_time"}', "utf8");
fs.writeFileSync(path.join(srcDir, "motions", "sample", "manifest.json"), '{"pack_id":"sample","clips":[]}', "utf8");
fs.writeFileSync(path.join(srcDir, "motions", "sample", "README.md"), "# sample", "utf8");
fs.writeFileSync(path.join(srcDir, "motions", "sample", "clips", "blocked.webm"), "fake-webm", "utf8");

const paths = {
  userDataDir: userDir,
  configPath: path.join(userDir, "config.json"),
  skillsDir: path.join(userDir, "skills"),
  motionsDir: path.join(userDir, "motions"),
  logsDir: path.join(userDir, "logs"),
  shellStatePath: path.join(userDir, "pet-shell-state.json"),
};
const sources = {
  isPackaged: true,
  exampleConfigPath: path.join(srcDir, "config.example.json"),
  skillsDir: path.join(srcDir, "skills"),
  motionsDir: path.join(srcDir, "motions"),
  backendDir: tmp,
  pythonExe: "python",
};

// 1. 首次种子初始化
const first = ud.seedUserData(null, { paths, sources });
assert.strictEqual(first.configCreated, true);
assert.ok(fs.existsSync(paths.configPath));
assert.ok(fs.existsSync(path.join(paths.skillsDir, "tell_time", "skill.json")));
assert.ok(fs.existsSync(path.join(paths.motionsDir, "sample", "manifest.json")));
assert.ok(fs.existsSync(path.join(paths.motionsDir, "sample", "README.md")));
assert.strictEqual(fs.existsSync(path.join(paths.motionsDir, "sample", "clips", "blocked.webm")), false);

// 2. 占位配置应触发首次运行向导
const initialCfg = ud.readUserConfig(paths.configPath);
assert.strictEqual(ud.needsFirstRunSetup(initialCfg, {}), true);

// 3. 保存向导配置（含白名单）后不再触发首次运行向导，且白名单同步写入同一 %APPDATA% config.json
ud.applyWizardSettings(paths.configPath, {
  bridgeUrl: "wss://cloud.example:18765",
  bridgeToken: "real-secret-token",
  asrProvider: "openai_compatible",
  asrApiKey: "sk-real-asr-key",
  gptSovitsDir: "D:\\GPT-SoVITS",
  whitelist: {
    entries: [
      { name: "记事本", path: "C:\\Windows\\System32\\notepad.exe", enabled: true },
      { name: "UU加速器", path: "C:\\Program Files\\Netease\\UU\\uu.exe", enabled: true },
    ],
    aliases: { notepad: "记事本" },
    cooldownSec: 3.0,
  },
});
const updatedCfg = ud.readUserConfig(paths.configPath);
assert.strictEqual(ud.needsFirstRunSetup(updatedCfg, {}), false);
assert.strictEqual(updatedCfg.bridge.url, "wss://cloud.example:18765");
assert.strictEqual(updatedCfg.gptsovits.dir, "D:\\GPT-SoVITS");
assert.strictEqual(updatedCfg.whitelist.apps["UU加速器"], "C:\\Program Files\\Netease\\UU\\uu.exe");

// 4. 验证模式持久化（local <-> cloud）以及本地模式下无需云端占位配置即可跳过桥接校验
const localCfg = ud.saveServiceMode(paths.configPath, "local");
assert.strictEqual(ud.resolveServiceMode(localCfg), "local");
assert.strictEqual(localCfg.mode, "local");
assert.strictEqual(localCfg.bridge.enabled, false);

// 即便 bridge 为占位符，只要 ASR 已配置且处于 local 模式，不需要弹出首次向导
ud.writeUserConfig(paths.configPath, {
  bridge: { url: "ws://<CLOUD_HOST>:18765", token: "<PET_BRIDGE_TOKEN>" },
});
assert.strictEqual(ud.needsFirstRunSetup(ud.readUserConfig(paths.configPath), {}), false);

// 切回 cloud 模式后持久化生效，且占位 bridge 会触发向导校验
const cloudCfg = ud.saveServiceMode(paths.configPath, "cloud");
assert.strictEqual(ud.resolveServiceMode(cloudCfg), "cloud");
assert.strictEqual(cloudCfg.bridge.enabled, true);
assert.strictEqual(ud.needsFirstRunSetup(cloudCfg, {}), true);

// 恢复真实 bridge 配置以继续升级不覆盖测试
ud.applyWizardSettings(paths.configPath, {
  mode: "cloud",
  bridgeUrl: "wss://cloud.example:18765",
  bridgeToken: "real-secret-token",
});

// 5. 模拟升级：新增模板文件（如 close_app）应补充，但绝不覆盖用户修改过的 config.json 与 skill.json
fs.writeFileSync(path.join(paths.skillsDir, "tell_time", "skill.json"), '{"id":"tell_time","custom":true}', "utf8");
fs.mkdirSync(path.join(srcDir, "skills", "close_app"), { recursive: true });
fs.writeFileSync(path.join(srcDir, "skills", "close_app", "skill.json"), '{"id":"close_app","tier":"sensitive"}', "utf8");
fs.writeFileSync(path.join(srcDir, "skills", "close_app", "handler.py"), 'def run(args, ctx=None): return {"ok": False}\n', "utf8");

const second = ud.seedUserData(null, { paths, sources });
assert.strictEqual(second.configCreated, false);
const afterUpgradeCfg = ud.readUserConfig(paths.configPath);
assert.strictEqual(afterUpgradeCfg.bridge.token, "real-secret-token");
assert.strictEqual(
  JSON.parse(fs.readFileSync(path.join(paths.skillsDir, "tell_time", "skill.json"), "utf8")).custom,
  true
);
assert.ok(fs.existsSync(path.join(paths.skillsDir, "close_app", "skill.json")));
assert.ok(fs.existsSync(path.join(paths.skillsDir, "close_app", "handler.py")));

console.log("USER_DATA_OK");
"""
            env = dict(os.environ, PET_SHELL_DIR=SHELL_DIR, PET_TEST_TMP=tmpdir)
            proc = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=10, env=env)
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("USER_DATA_OK", proc.stdout)

    def test_gptsovits_sidecar_probe_and_launch_resolution(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime not available")

        class DummyHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), DummyHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                js = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const rm = require(path.join(process.env.PET_SHELL_DIR, "runtime-manager.js"));

(async () => {
  const sidecar = new rm.GptSovitsSidecar({ logsDir: process.env.PET_TEST_TMP });
  const alive = await sidecar.checkStatus(`http://127.0.0.1:${process.env.PET_TEST_PORT}`);
  assert.strictEqual(alive.running, true);
  assert.strictEqual(alive.statusCode, 404);

  const dead = await sidecar.checkStatus("http://127.0.0.1:1");
  assert.strictEqual(dead.running, false);

  // 验证标准 GPT-SoVITS 目录解析
  const fakeDir = path.join(process.env.PET_TEST_TMP, "gpt-sovits");
  fs.mkdirSync(path.join(fakeDir, "runtime"), { recursive: true });
  fs.writeFileSync(path.join(fakeDir, "runtime", "python.exe"), "", "utf8");
  fs.writeFileSync(path.join(fakeDir, "api_v2.py"), "", "utf8");

  const spec = sidecar.resolveLaunchSpec(fakeDir, "", "http://127.0.0.1:9880");
  assert.ok(spec);
  assert.ok(spec.exe.endsWith(path.join("runtime", "python.exe")));
  assert.ok(spec.args.some((a) => a.endsWith("api_v2.py")));
  assert.strictEqual(sidecar.resolveLaunchSpec(path.join(process.env.PET_TEST_TMP, "missing"), "", "http://127.0.0.1:9880"), null);

  console.log("SIDECAR_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
                env = dict(
                    os.environ,
                    PET_SHELL_DIR=SHELL_DIR,
                    PET_TEST_TMP=tmpdir,
                    PET_TEST_PORT=str(port),
                )
                proc = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=10, env=env)
                self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
                self.assertIn("SIDECAR_OK", proc.stdout)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_shortcut_scanner_resilience_broken_and_real_dirs(self) -> None:
        """验证 shortcut-scanner 在损坏快捷方式、超时、图标异常及真实桌面/开始菜单下永不崩溃并返回部分结果与错误计数。"""
        node = shutil.which("node") or (r"D:\DongMan\Node.js\node.exe" if os.path.isfile(r"D:\DongMan\Node.js\node.exe") else None)
        if not node:
            self.skipTest("node runtime not available")

        with tempfile.TemporaryDirectory() as tmpdir:
            js = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const scanner = require(path.join(process.env.PET_SHELL_DIR, "shortcut-scanner.js"));

(async () => {
  const tmp = process.env.PET_TEST_TMP;
  const rootDir = path.join(tmp, "shortcuts");
  fs.mkdirSync(rootDir, { recursive: true });

  // 1. 构造合法 .lnk 二进制缓冲（含 LinkHeader + EnvironmentVariableDataBlock）
  function buildMinimalLnk(targetPath) {
    const header = Buffer.alloc(0x4c, 0);
    header.writeUInt32LE(0x4c, 0);
    Buffer.from([0x01,0x14,0x02,0x00,0x00,0x00,0x00,0x00,0xc0,0x00,0x00,0x00,0x00,0x00,0x00,0x46]).copy(header, 4);
    header.writeUInt32LE(0x00000280, 20); // IsUnicode | HasExpString

    const envBlock = Buffer.alloc(788, 0);
    envBlock.writeUInt32LE(788, 0);
    envBlock.writeUInt32LE(0xa0000001, 4);
    Buffer.from(targetPath, "ascii").copy(envBlock, 8, 0, 259);
    Buffer.from(targetPath, "utf16le").copy(envBlock, 268, 0, 518);

    const terminal = Buffer.alloc(4, 0);
    return Buffer.concat([header, envBlock, terminal]);
  }

  const fakeExe = path.join(tmp, "Doubao.exe");
  fs.writeFileSync(fakeExe, "MZ", "utf8");
  const goodLnk = path.join(rootDir, "豆包.lnk");
  fs.writeFileSync(goodLnk, buildMinimalLnk(fakeExe));

  // 2. 构造多种损坏的 .lnk 文件（空文件、截断头、随机垃圾）
  fs.writeFileSync(path.join(rootDir, "BrokenEmpty.lnk"), Buffer.alloc(0));
  fs.writeFileSync(path.join(rootDir, "BrokenTruncated.lnk"), Buffer.from([0x4c, 0x00, 0x00, 0x00, 0x01, 0x02]));
  fs.writeFileSync(path.join(rootDir, "BrokenGarbage.lnk"), Buffer.alloc(128, 0xff));

  // 3. 使用内置纯 JS 安全解析器扫描（包含损坏快捷方式与失败/超时图标）
  const r1 = await scanner.scanInstalledShortcuts({
    roots: [{ dir: rootDir, source: "desktop" }],
    checkExists: true,
    includeIcons: true,
    iconTimeoutMs: 80,
    getFileIcon: async () => {
      throw new Error("simulated icon crash");
    },
  });
  assert.strictEqual(r1.ok, true);
  assert.strictEqual(r1.scannedCount, 4);
  assert.strictEqual(r1.items.length, 1);
  assert.strictEqual(r1.items[0].name, "豆包");
  assert.strictEqual(r1.items[0].exeName, "Doubao.exe");
  assert.ok(r1.errorCount >= 4, `expected >=4 errors (3 broken lnks + 1 icon), got ${r1.errorCount}`);

  // 4. 验证异步解析器超时 + 抛错时仍返回部分结果与 errorCount
  const r2 = await scanner.scanInstalledShortcuts({
    roots: [{ dir: rootDir, source: "desktop" }],
    checkExists: false,
    includeIcons: false,
    itemTimeoutMs: 60,
    chunkSize: 2,
    readShortcutLink: async (p) => {
      if (p.endsWith("BrokenEmpty.lnk")) {
        throw new Error("sync-like boom");
      }
      if (p.endsWith("BrokenGarbage.lnk")) {
        return await new Promise(() => {}); // 永不 resolve，触发单条超时
      }
      return { target: fakeExe };
    },
  });
  assert.strictEqual(r2.ok, true);
  assert.strictEqual(r2.items.length, 1);
  assert.strictEqual(r2.errorCount, 2);

  // 5. 针对真实桌面与开始菜单运行纯 JS 安全扫描（不依赖 Electron 原生 shell.readShortcutLink）
  const rReal = await scanner.scanInstalledShortcuts({
    checkExists: true,
    includeIcons: false,
    totalTimeoutMs: 8000,
  });
  assert.strictEqual(rReal.ok, true);
  assert.ok(Array.isArray(rReal.items));
  assert.ok(typeof rReal.errorCount === "number");

  console.log(`SCANNER_OK real_scanned=${rReal.scannedCount} real_items=${rReal.items.length} real_errors=${rReal.errorCount}`);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
            env = dict(os.environ, PET_SHELL_DIR=SHELL_DIR, PET_TEST_TMP=tmpdir)
            proc = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=20, env=env)
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("SCANNER_OK", proc.stdout)

    def test_prepare_stage_copies_skills_to_backend_and_defaults(self) -> None:
        stage_ps1 = os.path.join(HERE, "scripts", "prepare-stage.ps1")
        with open(stage_ps1, "r", encoding="utf-8") as f:
            src = f.read()
        self.assertIn("backendSkillsDir", src)
        self.assertIn("@($defaultsSkillsDir, $backendSkillsDir)", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
