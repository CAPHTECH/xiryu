const {serve} = require(process.env.ROOT + "/sdk/typescript/dist/index.js")
const Queue = require("./out/Queue.js").default
let q, result, refused
serve({
  reset() { q = new Queue(); result = undefined; refused = false },
  step(op) {
    result = undefined
    if (op === "pop") result = q.dequeue()
    else if (op === "clear") q.clear()
    else if (op === "push_a" || op === "push_b") refused = !q.enqueue(op.at(-1))
    else throw Error(op)
    return "applied"
  },
  snapshot() {
    const n = q.size(), first = q.peek()
    let last
    q.forEach(x => {last = x})
    const state = {occupied:n>0, pair:n===2, front_b:first==="b", back_b:last==="b",
      bad:refused || n>2 || q.isEmpty()!==(n===0) || (first===undefined)!==(n===0)
          || (last===undefined)!==(n===0)}
    if (process.env.ARM==="D") Object.assign(state,{returned:result!==undefined,value_b:result==="b"})
    return state
  }
})
