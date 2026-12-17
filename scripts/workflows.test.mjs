import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "..");
const WORKFLOWS_DIR = path.join(REPO_ROOT, ".github", "workflows");

const require = createRequire(path.join(REPO_ROOT, "frontend", "package.json"));
const yaml = require("js-yaml");

function loadWorkflows() {
  const files = fs
    .readdirSync(WORKFLOWS_DIR)
    .filter((f) => f.endsWith(".yml") || f.endsWith(".yaml"))
    .sort();
  assert.ok(files.length > 0, "Expected at least one workflow file");
  return files.map((file) => {
    const fullPath = path.join(WORKFLOWS_DIR, file);
    const raw = fs.readFileSync(fullPath, "utf8");
    const doc = yaml.load(raw);
    return { file, fullPath, raw, doc };
  });
}

test("every workflow job sets an explicit timeout-minutes <= 30", () => {
  for (const { file, doc } of loadWorkflows()) {
    assert.ok(doc && typeof doc.jobs === "object", `${file} must define jobs`);
    for (const [jobId, job] of Object.entries(doc.jobs)) {
      assert.equal(
        typeof job["timeout-minutes"],
        "number",
        `${file} job '${jobId}' must declare numeric timeout-minutes`
      );
      assert.ok(
        job["timeout-minutes"] >= 1 && job["timeout-minutes"] <= 30,
        `${file} job '${jobId}' timeout-minutes (${job["timeout-minutes"]}) must be between 1 and 30`
      );
    }
  }
});

test("every workflow concurrency cancels in-progress runs only on pull_request", () => {
  for (const { file, doc } of loadWorkflows()) {
    assert.ok(
      doc.concurrency && typeof doc.concurrency === "object",
      `${file} must configure top-level concurrency`
    );
    assert.equal(
      typeof doc.concurrency.group,
      "string",
      `${file} concurrency must define a group`
    );
    assert.equal(
      doc.concurrency["cancel-in-progress"],
      "${{ github.event_name == 'pull_request' }}",
      `${file} must only cancel in-progress runs on pull_request`
    );
  }
});

test("every workflow enforces read-only permissions and disables checkout credential persistence", () => {
  for (const { file, doc } of loadWorkflows()) {
    assert.deepEqual(
      doc.permissions,
      { contents: "read" },
      `${file} must declare least-privilege top-level permissions: { contents: read }`
    );
    for (const [jobId, job] of Object.entries(doc.jobs)) {
      for (const step of job.steps ?? []) {
        if (typeof step.uses === "string" && step.uses.startsWith("actions/checkout@")) {
          assert.equal(
            step.with?.["persist-credentials"],
            false,
            `${file} job '${jobId}' checkout step must set persist-credentials: false`
          );
        }
      }
    }
  }
});

test("e2e backend startup captures logs and exits non-zero when readiness times out", () => {
  const e2e = loadWorkflows().find((w) => w.file === "e2e.yml");
  assert.ok(e2e, "e2e.yml must exist");
  const startStep = e2e.doc.jobs.e2e.steps.find(
    (s) => s.name === "Start FastAPI Backend"
  );
  assert.ok(startStep && typeof startStep.run === "string", "Start FastAPI Backend step must exist");
  assert.match(
    startStep.run,
    />\s*\/tmp\/backend\.log\s+2>&1\s*&/,
    "Start FastAPI Backend must redirect uvicorn output to /tmp/backend.log in background"
  );
  assert.match(
    startStep.run,
    /\bexit\s+1\b/,
    "Start FastAPI Backend must exit 1 if /readyz never succeeds"
  );
});

test("every workflow uses pinned ubuntu-24.04 runners and supports workflow_dispatch", () => {
  for (const { file, doc } of loadWorkflows()) {
    assert.ok(
      doc.on && Object.prototype.hasOwnProperty.call(doc.on, "workflow_dispatch"),
      `${file} must support workflow_dispatch for manual runs`
    );
    for (const [jobId, job] of Object.entries(doc.jobs)) {
      assert.equal(
        job["runs-on"],
        "ubuntu-24.04",
        `${file} job '${jobId}' must pin runs-on to ubuntu-24.04`
      );
    }
  }
});

test("e2e pins exact @playwright/test version and caches Playwright browsers", () => {
  const e2e = loadWorkflows().find((w) => w.file === "e2e.yml");
  const steps = e2e.doc.jobs.e2e.steps;
  const installStep = steps.find(
    (s) => typeof s.run === "string" && s.run.includes("@playwright/test")
  );
  assert.ok(installStep, "e2e.yml must install @playwright/test");
  assert.doesNotMatch(
    installStep.run,
    /@playwright\/test@[\^~]/,
    "e2e.yml must pin an exact @playwright/test version without ^ or ~"
  );
  const cacheStep = steps.find(
    (s) =>
      typeof s.uses === "string" &&
      s.uses.startsWith("actions/cache@") &&
      String(s.with?.path ?? "").includes("ms-playwright")
  );
  assert.ok(cacheStep, "e2e.yml must cache ~/.cache/ms-playwright");
});

test("ci.yml runs the workflow contract tests and actionlint", () => {
  const ci = loadWorkflows().find((w) => w.file === "ci.yml");
  assert.ok(ci, "ci.yml must exist");
  const allSteps = Object.values(ci.doc.jobs).flatMap((j) => j.steps ?? []);
  const runsContractTests = allSteps.some(
    (s) => typeof s.run === "string" && s.run.includes("workflows.test.mjs")
  );
  assert.ok(runsContractTests, "ci.yml must run scripts/workflows.test.mjs");
  const runsActionlint = allSteps.some(
    (s) =>
      (typeof s.run === "string" && s.run.includes("actionlint")) ||
      (typeof s.uses === "string" && s.uses.includes("actionlint"))
  );
  assert.ok(runsActionlint, "ci.yml must lint workflows with actionlint");
});
