const path = require("node:path");
const {suite} = require("./dist/index.js");
module.exports = suite(path.resolve(__dirname, "../bridge.py"),
  process.env.XIRYU_SUITE ?? path.resolve(__dirname, "../contracts/payment.json"),
  [process.execPath, path.resolve(__dirname, "driver.mjs")]);
