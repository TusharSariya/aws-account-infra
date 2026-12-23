const assert = require("node:assert/strict");
const { execFileSync, spawn, spawnSync } = require("node:child_process");
const { randomBytes } = require("node:crypto");
const { once } = require("node:events");
const { accessSync, constants } = require("node:fs");
const { createServer } = require("node:http");
const { createRequire } = require("node:module");
const { setTimeout: sleep } = require("node:timers/promises");

const runtime = createRequire("/app/package.json");
const token = randomBytes(32).toString("hex");
const local = "http://127.0.0.1:8080";
const env = {
  PATH: "/usr/local/bin:/usr/bin:/bin",
  HOME: "/tmp",
  NODE_ENV: "production",
  STUDIO_CLUSTER: "1",
  TSX_DISABLE_CACHE: "1",
  AWS_EC2_METADATA_DISABLED: "true",
};

function requireSigningHelper() {
  runtime("@aws-sdk/client-s3");
  const version = execFileSync("/usr/local/bin/aws_signing_helper", ["version"], {
    env, encoding: "utf8", timeout: 3000, maxBuffer: 1024,
  });
  assert.match(version, /\b1\.8\.5\b/);
}

async function poll(child) {
  for (let attempt = 0; attempt < 40 && child.exitCode === null; attempt++) {
    const response = await fetch(local + "/health", { signal: AbortSignal.timeout(200) }).catch(() => null);
    if (response?.ok) return response.json();
    await sleep(100);
  }
  throw Error("Legacy readiness did not succeed");
}

async function runtimeSmoke(entry, settings, verify) {
  const child = spawn(process.execPath, ["--import", "tsx", entry], {
    cwd: "/app", env: { ...env, ...settings }, stdio: "ignore",
  });
  const exited = once(child, "exit");
  const watchdog = setTimeout(() => child.kill("SIGKILL"), 14000);
  try {
    assert.equal(await poll(child), true);
    await verify();
    assert(child.kill("SIGTERM"));
    assert.deepEqual(await exited, [0, null]);
  } finally {
    if (child.exitCode === null && !child.signalCode) child.kill("SIGKILL");
    clearTimeout(watchdog);
  }
}

async function syncSmoke() {
  requireSigningHelper();
  accessSync("/usr/bin/mega-cmd-server", constants.X_OK);
  await runtimeSmoke("cluster/sync.ts", { SYNC_TOKEN: token, MEGA_CMD: "1" }, async () => {
    const blocked = await fetch(local + "/status", { method: "POST", signal: AbortSignal.timeout(500) });
    assert.equal(blocked.status, 403);
    const allowed = await fetch(local + "/status", {
      method: "POST", headers: { Authorization: "Bearer " + token },
      body: "{}", signal: AbortSignal.timeout(500),
    });
    assert.equal(allowed.status, 200);
    assert.deepEqual(await allowed.json(), { active: false });
  });
}

async function compressionSmoke() {
  for (const tool of ["cjxl", "djxl", "ssimulacra2"]) {
    accessSync("/usr/bin/" + tool, constants.X_OK);
  }
  let claims = 0;
  let unexpected = 0;
  const stub = createServer((req, res) => {
    if (req.url === "/claim" && req.method === "POST" && req.headers.authorization === "Bearer " + token) {
      claims++;
      res.writeHead(200, { "Content-Type": "application/json" }).end("null");
    } else {
      unexpected++;
      res.writeHead(500).end();
    }
  });
  try {
    await once(stub.listen(0, "127.0.0.1"), "listening");
    await runtimeSmoke("cluster/worker.ts", {
      CODEC_TOKEN: token, STUDIO_URL: "http://127.0.0.1:" + stub.address().port,
    }, () => {
      assert(claims > 0);
      assert.equal(unexpected, 0);
    });
  } finally {
    stub.close();
  }
}

function monitorSmoke() {
  requireSigningHelper();
  const run = spawnSync(
    process.execPath, ["--import", "tsx", "cluster/recovery-monitor.ts"],
    { cwd: "/app", env, encoding: "utf8", timeout: 5000, maxBuffer: 4096 },
  );
  assert.equal(run.status, 1);
  assert.equal(run.stderr.trim(), "Recovery monitor could not run");
}

async function main() {
  assert.equal(process.getuid(), 1000);
  runtime.resolve("tsx");
  switch (process.argv[1]) {
    case "sync": await syncSmoke(); break;
    case "compression": await compressionSmoke(); break;
    case "monitor": monitorSmoke(); break;
    default: throw Error("Unexpected smoke role");
  }
}

main().catch(() => {
  console.error("Studio image smoke failed");
  process.exitCode = 1;
});
