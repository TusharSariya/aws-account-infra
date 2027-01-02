"use strict";

const fs = require("node:fs");
const path = require("node:path");
const Database = require("better-sqlite3");
const { createHash } = require("node:crypto");
const { isDeepStrictEqual } = require("node:util");
const { initializeRecoveryBudget, trialBudget } = require("./cluster/recovery-budget.ts");

function sync(target) {
  const fd = fs.openSync(target, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW);
  try {
    fs.fsyncSync(fd);
  } finally {
    fs.closeSync(fd);
  }
}

function verifyMount(directory, volumeDirectory, info) {
  const matches = info.split("\n").map((line) => line.split(" "))
    .filter((fields) => fields[4] === directory);
  if (matches.length !== 1 ||
      !matches[0][3].endsWith(`/${volumeDirectory}/recovery-budget`) ||
      !matches[0][5].split(",").includes("rw")) {
    throw Error("Recovery budget mount did not verify");
  }
}

function install(directory, plan, expected, now = Date.now) {
  const cap = trialBudget(plan);
  if (!isDeepStrictEqual(cap, expected) || !plan.incremental ||
      now() >= cap.ends || cap.starts - now() > 86_400_000 ||
      !fs.lstatSync(directory).isDirectory() || fs.readdirSync(directory).length !== 0) {
    throw Error("Recovery budget input or empty directory did not verify");
  }
  fs.accessSync(directory, fs.constants.W_OK | fs.constants.X_OK);
  // Keep an interrupted staging directory for inspection. Publishing the final
  // file via a hard link is atomic and fails if any entry already owns its name.
  const staging = path.join(directory, ".initialize");
  fs.mkdirSync(staging, { mode: 0o700 });
  const stagedLedger = path.join(staging, "ledger.sqlite");
  initializeRecoveryBudget(stagedLedger, plan);
  const db = new Database(stagedLedger, { fileMustExist: true, readonly: true });
  try {
    const row = db.prepare("SELECT * FROM trial").all();
    const zero = ["bytes", "puts", "generations", "states", "chunk_bytes", "chunk_puts"];
    if (db.pragma("quick_check", { simple: true }) !== "ok" || row.length !== 1 ||
        row[0].singleton !== 1 || zero.some((key) => row[0][key] !== 0) ||
        !isDeepStrictEqual(JSON.parse(row[0].plan), plan) ||
        db.prepare("SELECT count(*) FROM reusable_frames").pluck().get() !== 0) {
      throw Error("New ledger readback did not verify");
    }
  } finally {
    db.close();
  }
  const stat = fs.lstatSync(stagedLedger);
  if (!stat.isFile() || stat.mode % 0o1000 !== 0o600 || stat.nlink !== 1 ||
      fs.readdirSync(staging).length !== 1 || now() >= cap.ends) {
    throw Error("Staged recovery ledger did not verify");
  }
  sync(stagedLedger);
  fs.linkSync(stagedLedger, path.join(directory, "ledger.sqlite"));
  sync(directory);
  fs.unlinkSync(stagedLedger);
  fs.rmdirSync(staging);
  sync(directory);
}

function main() {
  try {
    process.umask(0o077);
    const [payload, expectedHash] = process.argv.slice(1);
    const body = Buffer.from(payload, "base64");
    if (createHash("sha256").update(body).digest("hex") !== expectedHash) {
      throw Error("Reviewed payload did not verify");
    }
    const { volumeDirectory, budget, limits } = JSON.parse(body.toString("utf8"));
    const directory = "/recovery-budget";
    verifyMount(directory, volumeDirectory, fs.readFileSync("/proc/self/mountinfo", "utf8"));
    install(directory, budget, limits);
    fs.writeFileSync("/dev/termination-log", "ledger-installed:" + expectedHash);
  } catch {
    process.exitCode = 1;
  }
}

module.exports = { install, verifyMount };
