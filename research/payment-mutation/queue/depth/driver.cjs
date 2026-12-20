const {serve} = require(process.env.ROOT + "/sdk/typescript/dist/index.js")
const Queue = require("./out/Queue.js").default
let q
serve({
  reset() { q = new Queue() },
  step(op) { if(op!=="push_a") throw Error(op); q.enqueue("a"); return "applied" },
  snapshot() { const n = q.size(); return {one:n===1,two:n===2,three:n===3} }
})
