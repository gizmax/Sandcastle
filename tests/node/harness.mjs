/**
 * Shared harness for the Node-level runner tests
 * (`node --test tests/node/*.test.mjs`; Node 26 also accepts the directory).
 *
 * The runners import `openai` and `@anthropic-ai/claude-agent-sdk`, which the
 * repo does not install (the runner images do). Point
 * SANDCASTLE_RUNNER_NODE_MODULES at a node_modules directory that holds both
 * (for example one made with `npm install openai@7.71.0
 * @anthropic-ai/claude-agent-sdk@0.3.337`, the versions Dockerfile.runner pins).
 * Without it the tests skip.
 *
 * SANDCASTLE_RUNNER_DIR overrides the directory the runner files are copied
 * from (default: src/sandcastle/engine), which lets the same tests run against
 * an older copy of a runner.
 *
 * Each run copies the runner into a fresh temp directory next to a symlinked
 * node_modules and starts it with a minimal environment: nothing from the host
 * environment except PATH, so no real API key can reach a runner under test.
 */
import { spawn } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, rmSync, symlinkSync } from "node:fs";
import http from "node:http";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO = resolve(HERE, "..", "..");

export const RUNNER_DIR = process.env.SANDCASTLE_RUNNER_DIR
  ? resolve(process.env.SANDCASTLE_RUNNER_DIR)
  : join(REPO, "src", "sandcastle", "engine");

const NODE_MODULES = process.env.SANDCASTLE_RUNNER_NODE_MODULES
  ? resolve(process.env.SANDCASTLE_RUNNER_NODE_MODULES)
  : join(REPO, "node_modules");

/** Return a skip reason if `pkg` is not installed where the harness looks. */
export function missingPackage(pkg) {
  if (existsSync(join(NODE_MODULES, pkg, "package.json"))) return undefined;
  return `${pkg} not found in ${NODE_MODULES}; set SANDCASTLE_RUNNER_NODE_MODULES`;
}

/**
 * Start a JSON/SSE stub. `handler(req, body, res)` answers each request; every
 * request is recorded with its arrival time in `stub.requests`.
 */
export async function startStub(handler) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      let body = {};
      try {
        body = raw ? JSON.parse(raw) : {};
      } catch {
        body = { _raw: raw };
      }
      const entry = { at: Date.now(), method: req.method, url: req.url, headers: req.headers, body };
      requests.push(entry);
      handler(req, body, res, requests.length);
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    requests,
    close: () => new Promise((r) => server.close(r)),
  };
}

export function sendJson(res, status, payload, headers = {}) {
  res.writeHead(status, { "content-type": "application/json", ...headers });
  res.end(JSON.stringify(payload));
}

/**
 * Run `runnerFile` with `env` (plus PATH and a temp HOME) and resolve with the
 * parsed stdout events, raw stderr and exit code.
 */
export async function runRunner(runnerFile, env, { timeoutMs = 60_000 } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "sc-runner-test-"));
  try {
    cpSync(join(RUNNER_DIR, runnerFile), join(dir, runnerFile));
    symlinkSync(NODE_MODULES, join(dir, "node_modules"), "dir");
    const home = join(dir, "home");
    mkdirSync(home);
    const child = spawn(process.execPath, [join(dir, runnerFile)], {
      cwd: dir,
      env: { PATH: process.env.PATH || "", HOME: home, ...env },
      stdio: ["ignore", "pipe", "pipe"],
    });
    let out = "";
    let err = "";
    child.stdout.on("data", (c) => (out += c));
    child.stderr.on("data", (c) => (err += c));
    const timer = setTimeout(() => child.kill("SIGKILL"), timeoutMs);
    const code = await new Promise((r) => child.on("close", r));
    clearTimeout(timer);
    const events = out
      .split("\n")
      .filter((l) => l.trim())
      .map((l) => {
        try {
          return JSON.parse(l);
        } catch {
          return { type: "_unparsed", line: l };
        }
      });
    return { events, stderr: err, code };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
