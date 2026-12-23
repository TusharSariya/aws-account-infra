"use strict";

const assert = require("node:assert/strict");
const { Readable } = require("node:stream");
const test = require("node:test");
const { probe, signerArguments, credentials } = require("../gemini-physical-storage-probe.cjs");

const config = "[default]\nregion = us-east-1\n" +
  "credential_process = /usr/local/bin/aws_signing_helper credential-process " +
  "--certificate /objects/tls.crt --private-key /objects/tls.key " +
  "--trust-anchor-arn arn:aws:rolesanywhere:us-east-1:992382747916:trust-anchor/11111111-1111-1111-1111-111111111111 " +
  "--profile-arn arn:aws:rolesanywhere:us-east-1:992382747916:profile/22222222-2222-2222-2222-222222222222 " +
  "--role-arn arn:aws:iam::992382747916:role/homelab/homelab-gemini-active-web --session-duration 900\n";

function fixture({ sameSession = false, denial = 403, corrupt = false } = {}) {
  const commands = [];
  let write;
  let signCalls = 0;
  const sdk = {};
  for (const name of ["PutObject", "GetObject", "ListObjectsV2", "HeadObject"]) {
    sdk[name + "Command"] = class { constructor(input) { this.name = name; this.input = input; } };
  }
  sdk.S3Client = class {
    constructor(options) { this.options = options; }
    async send(message) {
      commands.push(message);
      if (message.name === "PutObject") {
        assert.equal(this.options.credentials.accessKeyId, "A".repeat(20));
        write = message.input;
        return { VersionId: "synthetic-version", ChecksumSHA256: write.ChecksumSHA256, ServerSideEncryption: "AES256" };
      }
      assert.equal(this.options.credentials.accessKeyId, "B".repeat(20));
      if (message.name === "GetObject") {
        assert.equal(message.input.VersionId, "synthetic-version");
        const bytes = corrupt ? Buffer.alloc(write.Body.length) : write.Body;
        return { VersionId: "synthetic-version", ContentLength: bytes.length, Body: Readable.from([bytes]),
          ChecksumSHA256: write.ChecksumSHA256, ServerSideEncryption: "AES256" };
      }
      if (denial !== 200) throw Object.assign(new Error("synthetic response"), { $metadata: { httpStatusCode: denial } });
      return {};
    }
  };
  return { commands, options: {
    run: "a".repeat(32), expectedWorker: "talos-worker-01", actualWorker: "talos-worker-01",
    bucket: "homelab-gemini-active-992382747916-us-east-1-an", config, sdk,
    sign: async () => ({
      Version: 1, AccessKeyId: (++signCalls === 1 || sameSession ? "A" : "B").repeat(20),
      SecretAccessKey: "fixture-secret", SessionToken: "fixture-session",
      Expiration: new Date(Date.now() + 900_000).toISOString(),
    }),
  }};
}

test("requires conditional tiny Standard SSE-S3 writes and a refreshed exact-version read", async () => {
  const { commands, options } = fixture();
  const report = await probe(options);
  assert.equal(report.freshSession, true);
  assert.deepEqual(commands.map(c => c.name), ["PutObject", "GetObject", "ListObjectsV2", "HeadObject"]);
  assert.equal(commands[0].input.IfNoneMatch, "*");
  assert.equal(commands[0].input.StorageClass, "STANDARD");
  assert.equal(commands[0].input.ServerSideEncryption, "AES256");
  assert.ok(commands[0].input.ContentLength < 128);
  assert.equal(commands[2].input.MaxKeys, 0);
  assert.ok(!JSON.stringify(report).includes("synthetic-version"));
});

test("rejects wrong worker or wrong role before using any credentials", async () => {
  const { commands, options } = fixture();
  await assert.rejects(probe({ ...options, actualWorker: "talos-worker-02" }), /scope/);
  assert.throws(() => signerArguments(config.replace("gemini-active-web", "gemini-recovery")));
  assert.throws(() => signerArguments(config + "proxy=http://wrong.fixture\n"));
  assert.throws(() => credentials({ Version: 1, Expiration: new Date().toISOString() }));
  assert.deepEqual(commands, []);
});

test("rejects stale session, corrupt payloads and denial responses other than forbidden", async () => {
  await assert.rejects(probe(fixture({ sameSession: true }).options), /session/);
  await assert.rejects(probe(fixture({ corrupt: true }).options), /mismatch/);
  await assert.rejects(probe(fixture({ denial: 404 }).options), /unexpected denial/);
  await assert.rejects(probe(fixture({ denial: 200 }).options), /unexpectedly permitted/);
});
