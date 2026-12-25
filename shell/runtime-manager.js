"use strict";

const fs = require("fs");
const http = require("http");
const https = require("https");
const net = require("net");
const path = require("path");
const { spawn } = require("child_process");
const { URL } = require("url");

function probeTcpPort(host, port, timeoutMs) {
  return new Promise((resolve) => {
    const socket = new net.Socket();
    let settled = false;
    const done = (ok) => {
      if (settled) {
        return;
      }
      settled = true;
      try {
        socket.destroy();
      } catch (_err) {
        // ignore
      }
      resolve(ok);
    };
    socket.setTimeout(timeoutMs || 800);
    socket.once("connect", () => done(true));
    socket.once("timeout", () => done(false));
    socket.once("error", () => done(false));
    try {
      socket.connect(port, host);
    } catch (_err) {
      done(false);
    }
  });
}

/**
 * 探测外部 GPT-SoVITS HTTP 服务是否存活。
 * 只要本地端口返回任意 HTTP 状态码（200/400/404/405/422 等）即认为服务正在运行。
 */
function probeHttpAlive(baseUrl, timeoutMs) {
  return new Promise((resolve) => {
    let parsed;
    try {
      parsed = new URL(baseUrl || "http://127.0.0.1:9880");
    } catch (_err) {
      resolve({ running: false, url: String(baseUrl || ""), reason: "invalid_url" });
      return;
    }

    const client = parsed.protocol === "https:" ? https : http;
    let settled = false;
    const finish = (result) => {
      if (settled) {
        return;
      }
      settled = true;
      resolve(result);
    };

    const req = client.request(
      {
        hostname: parsed.hostname,
        port: parsed.port || (parsed.protocol === "https:" ? 443 : 80),
        path: parsed.pathname || "/",
        method: "GET",
        timeout: timeoutMs || 1500,
      },
      (res) => {
        res.resume();
        finish({
          running: true,
          url: parsed.origin,
          statusCode: res.statusCode || 0,
        });
      }
    );

    req.on("timeout", () => {
      req.destroy();
      finish({ running: false, url: parsed.origin, reason: "timeout" });
    });

    req.on("error", (err) => {
      finish({ running: false, url: parsed.origin, reason: err && err.code ? err.code : "unreachable" });
    });

    req.end();
  });
}

/**
 * 本地语音服务进程管理器（由打包后的嵌入式 Python 运行 voice_service.py）。
 */
class VoiceServiceManager {
  constructor(options) {
    this.pythonExe = options.pythonExe;
    this.backendDir = options.backendDir;
    this.configPath = options.configPath;
    this.logsDir = options.logsDir;
    this.wsHost = options.wsHost || "127.0.0.1";
    this.wsPort = Number(options.wsPort) || 18766;
    this.child = null;
    this.logStream = null;
    this.lastError = "";
    this.externalDetected = false;
  }

  getScriptPath() {
    return path.join(this.backendDir, "voice_service.py");
  }

  async getStatus() {
    const portOpen = await probeTcpPort(this.wsHost, this.wsPort, 600);
    const managedRunning = Boolean(this.child && this.child.exitCode === null && !this.child.killed);
    return {
      running: managedRunning || portOpen,
      managed: managedRunning,
      external: !managedRunning && portOpen,
      pid: managedRunning ? this.child.pid : null,
      wsPort: this.wsPort,
      lastError: this.lastError,
    };
  }

  async start() {
    if (this.child && this.child.exitCode === null && !this.child.killed) {
      return { ok: true, status: "already_running", pid: this.child.pid };
    }

    // 如果端口已在监听（例如用户在外部手动启动了 voice_service.py），不重复拉起
    const portOpen = await probeTcpPort(this.wsHost, this.wsPort, 600);
    if (portOpen) {
      this.externalDetected = true;
      return { ok: true, status: "external_running", pid: null };
    }

    const scriptPath = this.getScriptPath();
    if (!fs.existsSync(scriptPath)) {
      this.lastError = `未找到语音服务入口：${scriptPath}`;
      return { ok: false, error: this.lastError };
    }
    if (!fs.existsSync(this.configPath)) {
      this.lastError = `未找到配置文件：${this.configPath}`;
      return { ok: false, error: this.lastError };
    }

    if (this.pythonExe && this.pythonExe.includes(path.sep) && !fs.existsSync(this.pythonExe)) {
      this.lastError = `未找到嵌入式 Python：${this.pythonExe}`;
      return { ok: false, error: this.lastError };
    }

    fs.mkdirSync(this.logsDir, { recursive: true });
    const logFile = path.join(this.logsDir, "voice-service.log");
    this.logStream = fs.createWriteStream(logFile, { flags: "a" });
    this.logStream.write(`\n===== VoiceService start ${new Date().toISOString()} =====\n`);

    const env = Object.assign({}, process.env, {
      PYTHONUTF8: "1",
      PYTHONIOENCODING: "utf-8",
      PYTHONPATH: this.backendDir,
    });

    try {
      const child = spawn(this.pythonExe, [scriptPath, "--config", this.configPath], {
        cwd: this.backendDir,
        env,
        windowsHide: true,
        stdio: ["ignore", "pipe", "pipe"],
      });
      this.child = child;
      this.lastError = "";
      this.externalDetected = false;

      if (child.stdout && this.logStream) {
        child.stdout.pipe(this.logStream, { end: false });
      }
      if (child.stderr && this.logStream) {
        child.stderr.pipe(this.logStream, { end: false });
      }

      child.on("error", (err) => {
        this.lastError = err ? err.message : "spawn error";
      });

      child.on("exit", (code, signal) => {
        if (this.logStream) {
          this.logStream.write(
            `\n===== VoiceService exited code=${code} signal=${signal} at ${new Date().toISOString()} =====\n`
          );
        }
        if (this.child === child) {
          this.child = null;
        }
      });

      return { ok: true, status: "started", pid: child.pid };
    } catch (err) {
      this.lastError = err ? err.message : "failed to spawn voice service";
      return { ok: false, error: this.lastError };
    }
  }

  stop() {
    const child = this.child;
    this.child = null;
    if (child && child.exitCode === null && !child.killed) {
      try {
        child.kill();
      } catch (_err) {
        // ignore
      }
    }
    if (this.logStream) {
      try {
        this.logStream.end();
      } catch (_err) {
        // ignore
      }
      this.logStream = null;
    }
  }

  async restart() {
    this.stop();
    await new Promise((r) => setTimeout(r, 350));
    return this.start();
  }
}

/**
 * GPT-SoVITS 外部 Sidecar 控制器（仅做状态检测与外部启动，绝不打包进安装包）。
 */
class GptSovitsSidecar {
  constructor(options) {
    this.logsDir = options.logsDir;
    this.child = null;
  }

  async checkStatus(baseUrl) {
    return probeHttpAlive(baseUrl || "http://127.0.0.1:9880", 1500);
  }

  resolveLaunchSpec(sidecarDir, startScript, baseUrl) {
    const trimmedDir = typeof sidecarDir === "string" ? sidecarDir.trim() : "";
    const trimmedScript = typeof startScript === "string" ? startScript.trim() : "";

    let parsedUrl;
    try {
      parsedUrl = new URL(baseUrl || "http://127.0.0.1:9880");
    } catch (_err) {
      parsedUrl = new URL("http://127.0.0.1:9880");
    }
    const host = parsedUrl.hostname || "127.0.0.1";
    const port = parsedUrl.port || "9880";

    // 1. 优先支持用户显式指定的本地启动脚本（.ps1 / .bat / .cmd）
    if (trimmedScript) {
      const absScript = path.isAbsolute(trimmedScript)
        ? trimmedScript
        : trimmedDir
          ? path.resolve(trimmedDir, trimmedScript)
          : "";
      if (absScript && fs.existsSync(absScript) && fs.statSync(absScript).isFile()) {
        const ext = path.extname(absScript).toLowerCase();
        const cwd = trimmedDir && fs.existsSync(trimmedDir) ? trimmedDir : path.dirname(absScript);
        if (ext === ".ps1") {
          return {
            exe: "powershell.exe",
            args: ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", absScript],
            cwd,
            label: absScript,
          };
        }
        if (ext === ".bat" || ext === ".cmd") {
          return {
            exe: "cmd.exe",
            args: ["/c", absScript],
            cwd,
            label: absScript,
          };
        }
      }
    }

    if (!trimmedDir || !fs.existsSync(trimmedDir) || !fs.statSync(trimmedDir).isDirectory()) {
      return null;
    }

    // 2. 标准 GPT-SoVITS 整合包目录：runtime/python.exe + api_v2.py
    const runtimePy = path.join(trimmedDir, "runtime", "python.exe");
    const apiV2 = path.join(trimmedDir, "api_v2.py");
    if (fs.existsSync(runtimePy) && fs.existsSync(apiV2)) {
      const args = [apiV2, "-a", host, "-p", String(port)];
      const customYaml = path.join(trimmedDir, "tts_infer_phoebe.yaml");
      if (fs.existsSync(customYaml)) {
        args.push("-c", customYaml);
      }
      return {
        exe: runtimePy,
        args,
        cwd: trimmedDir,
        label: `${runtimePy} api_v2.py`,
      };
    }

    // 3. 回退检测常见批处理脚本
    for (const candidate of ["go-api.bat", "start_api.bat", "start-gptsovits.ps1"]) {
      const p = path.join(trimmedDir, candidate);
      if (fs.existsSync(p) && fs.statSync(p).isFile()) {
        const ext = path.extname(p).toLowerCase();
        if (ext === ".ps1") {
          return {
            exe: "powershell.exe",
            args: ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", p],
            cwd: trimmedDir,
            label: p,
          };
        }
        return {
          exe: "cmd.exe",
          args: ["/c", p],
          cwd: trimmedDir,
          label: p,
        };
      }
    }

    return null;
  }

  async start(options) {
    const opts = options || {};
    const baseUrl = opts.baseUrl || "http://127.0.0.1:9880";
    const status = await this.checkStatus(baseUrl);
    if (status.running) {
      return { ok: true, status: "already_running", message: `GPT-SoVITS 已在 ${status.url} 运行` };
    }

    const spec = this.resolveLaunchSpec(opts.dir, opts.startScript, baseUrl);
    if (!spec) {
      return {
        ok: false,
        error: "未找到有效的 GPT-SoVITS 目录或启动脚本，请先在设置中指定 GPT-SoVITS 安装目录。",
      };
    }

    fs.mkdirSync(this.logsDir, { recursive: true });
    const logFile = path.join(this.logsDir, "gptsovits-sidecar.log");
    const outFd = fs.openSync(logFile, "a");
    fs.writeSync(outFd, `\n===== GPT-SoVITS Sidecar start ${new Date().toISOString()} (${spec.label}) =====\n`);

    try {
      const child = spawn(spec.exe, spec.args, {
        cwd: spec.cwd,
        detached: true,
        windowsHide: true,
        stdio: ["ignore", outFd, outFd],
      });
      child.unref();
      this.child = child;
      fs.closeSync(outFd);
      return {
        ok: true,
        status: "starting",
        pid: child.pid,
        message: "已启动 GPT-SoVITS 外部服务，首次加载模型可能需要 15~60 秒，请稍后刷新状态。",
      };
    } catch (err) {
      try {
        fs.closeSync(outFd);
      } catch (_e) {
        // ignore
      }
      return {
        ok: false,
        error: `启动 GPT-SoVITS 失败：${err ? err.message : "unknown error"}`,
      };
    }
  }
}

module.exports = {
  probeTcpPort,
  probeHttpAlive,
  VoiceServiceManager,
  GptSovitsSidecar,
};
