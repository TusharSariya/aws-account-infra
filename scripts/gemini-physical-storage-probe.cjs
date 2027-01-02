"use strict";

const { createHash } = require("node:crypto");
const { execFile } = require("node:child_process");
const { readFile } = require("node:fs/promises");
const { createRequire } = require("node:module");
const { promisify } = require("node:util");

const ACCOUNT = "992382747916";
const REGION = "us-east-1";
const BUCKET = `homelab-gemini-active-${ACCOUNT}-${REGION}-an`;
const WORKERS = new Set(["talos-worker-01", "talos-worker-02"]);
const UUID = "[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}";
const SIGNER = "/usr/local/bin/aws_signing_helper";
const DENIED = (status) => status === 403;

function signerArguments(config) {
  const [profile, region, command, ...extra] = config.trimEnd().split("\n");
  const args = command?.split(" ");
  const arn = "arn:aws:rolesanywhere:" + REGION + ":" + ACCOUNT + ":";
  if (profile !== "[default]" || region !== "region = " + REGION || extra.length ||
      !args || args.length !== 16 || args[0] !== "credential_process" || args[1] !== "=" ||
      args[2] !== SIGNER || args[3] !== "credential-process" ||
      args[4] !== "--certificate" || args[5] !== "/objects/tls.crt" ||
      args[6] !== "--private-key" || args[7] !== "/objects/tls.key" ||
      args[8] !== "--trust-anchor-arn" || !new RegExp("^" + arn + "trust-anchor/" + UUID + "$").test(args[9]) ||
      args[10] !== "--profile-arn" || !new RegExp("^" + arn + "profile/" + UUID + "$").test(args[11]) ||
      args[12] !== "--role-arn" || args[13] !== `arn:aws:iam::${ACCOUNT}:role/homelab/homelab-gemini-active-web` ||
      args[14] !== "--session-duration" || args[15] !== "900") {
    throw new Error("unapproved credential configuration");
  }
  return args.slice(3);
}

function credentials(payload, now = Date.now()) {
  const { AccessKeyId, SecretAccessKey, SessionToken, Expiration, Version } = payload;
  const expiration = Date.parse(Expiration);
  if (Version !== 1 || !/^[A-Z0-9]{16,128}$/.test(AccessKeyId ?? "") ||
      typeof SecretAccessKey !== "string" || !SecretAccessKey ||
      typeof SessionToken !== "string" || !SessionToken ||
      !(expiration > now + 60_000 && expiration <= now + 960_000)) {
    throw new Error("invalid short-lived credentials");
  }
  return {
    accessKeyId: AccessKeyId, secretAccessKey: SecretAccessKey,
    sessionToken: SessionToken, expiration: new Date(expiration),
  };
}

async function probe({ run, expectedWorker, actualWorker, bucket, config, sdk, sign }) {
  if (!/^[a-f0-9]{32}$/.test(run ?? "") || !WORKERS.has(expectedWorker) ||
      expectedWorker !== actualWorker || bucket !== BUCKET) {
    throw new Error("unexpected fixture scope");
  }
  const args = signerArguments(config);
  const input = Buffer.from(`GS-04 disposable storage canary ${run} ${actualWorker}\n`);
  const checksum = createHash("sha256").update(input).digest("base64");
  const options = {
    region: REGION, endpoint: `https://s3.${REGION}.amazonaws.com`,
    maxAttempts: 1,
  };
  const first = credentials(await sign(args));
  const writer = new sdk.S3Client({ ...options, credentials: first });
  const Key = `v1/active/canary/${run}/${actualWorker}`;
  const put = await writer.send(new sdk.PutObjectCommand({
    Bucket: bucket, Key, Body: input, ContentLength: input.length,
    ServerSideEncryption: "AES256", StorageClass: "STANDARD", IfNoneMatch: "*",
    ChecksumSHA256: checksum,
  }), { abortSignal: AbortSignal.timeout(12_000) });
  if (typeof put.VersionId !== "string" || !put.VersionId || put.VersionId === "null" ||
      put.ChecksumSHA256 !== checksum || put.ServerSideEncryption !== "AES256") {
    throw new Error("invalid upload receipt");
  }

  const fresh = credentials(await sign(args));
  if (fresh.accessKeyId === first.accessKeyId) throw new Error("new session not observed");
  const reader = new sdk.S3Client({ ...options, credentials: fresh });
  const obj = await reader.send(new sdk.GetObjectCommand({
    Bucket: bucket, Key, VersionId: put.VersionId, ChecksumMode: "ENABLED",
  }), { abortSignal: AbortSignal.timeout(12_000) });
  if (obj.VersionId !== put.VersionId || obj.ContentLength !== input.length ||
      obj.ChecksumSHA256 !== checksum || obj.ServerSideEncryption !== "AES256" || !obj.Body) {
    obj.Body?.destroy();
    throw new Error("invalid exact-version receipt");
  }
  const received = Buffer.alloc(input.length);
  let size = 0;
  for await (const piece of obj.Body) {
    const chunk = Buffer.from(piece);
    if (size + chunk.length > received.length) throw new Error("invalid object length");
    chunk.copy(received, size);
    size += chunk.length;
  }
  if (size !== input.length || !input.equals(received)) throw new Error("exact-version payload mismatch");
  const deny = async (command) => {
    try {
      await reader.send(command, { abortSignal: AbortSignal.timeout(12_000) });
    } catch (error) {
      if (DENIED(error?.$metadata?.httpStatusCode)) return;
      throw new Error("unexpected denial response");
    }
    throw new Error("out-of-scope operation was unexpectedly permitted");
  };
  await deny(new sdk.ListObjectsV2Command({ Bucket: bucket, MaxKeys: 0, Prefix: `canary-denied/${run}/` }));
  await deny(new sdk.HeadObjectCommand({ Bucket: bucket, Key: `canary-denied/${run}/${actualWorker}` }));
  return { run, worker: actualWorker, exactVersion: true, integrity: true, freshSession: true, listDenied: true, outsidePrefixRefused: true };
}

async function main() {
  const sdk = createRequire("/app/package.json")("@aws-sdk/client-s3");
  const runtime = await promisify(execFile)(SIGNER, ["version"], {
    timeout: 3_000, maxBuffer: 1024, env: { PATH: "/usr/local/bin:/usr/bin:/bin", HOME: "/tmp" },
  });
  if (!/\b1\.8\.5\b/.test(runtime.stdout)) throw new Error("unexpected signer version");
  const sign = async (args) => {
    const { stdout } = await promisify(execFile)(SIGNER, args, {
      timeout: 10_000, maxBuffer: 8192,
      env: { PATH: "/usr/local/bin:/usr/bin:/bin", HOME: "/tmp", AWS_EC2_METADATA_DISABLED: "true" },
    });
    return JSON.parse(stdout);
  };
  const result = await probe({
    run: process.env.CANARY_RUN, expectedWorker: process.env.EXPECTED_NODE,
    actualWorker: process.env.SCHEDULED_NODE, bucket: process.env.CANARY_BUCKET,
    config: await readFile("/objects/config", "utf8"), sdk, sign,
  });
  process.stdout.write(JSON.stringify(result) + "\n");
}

if (require.main === module) {
  main().catch(() => {
    process.stderr.write("Studio physical storage canary failed. No credential or storage identifiers were logged.\n");
    process.exitCode = 1;
  });
}
module.exports = { probe, signerArguments, credentials };
