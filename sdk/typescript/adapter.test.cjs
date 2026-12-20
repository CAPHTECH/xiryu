const {test} = require("node:test");
const assert = require("node:assert/strict");
const {spawnSync} = require("node:child_process");

test("a rejected Promise is not a business refusal or a successful snapshot", () => {
  const child = spawnSync(process.execPath, ["-e", `
    require("./dist/index.js").serve({
      reset() {},
      async step() { throw new Error("operation failed"); },
      snapshot() { return {unexpected: true}; }
    }).catch(() => { process.exitCode = 2; });
  `], {encoding: "utf8", input: '{"op":"step","action":"submit"}\n', timeout: 5000});
  assert.ifError(child.error);
  assert.equal(child.status, 2);
  assert.equal(child.stdout, "");
});
