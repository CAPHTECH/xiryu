const outbox: number[] = []
let receipt = 0
export function submit(order: number) {
  outbox.push(order)
  return order
}
function step() { receipt = submit(7) }
function snapshot() { return {queued: outbox.length === 1, receipt: receipt === 7} }
class Orders { cancel() { this.saved = false } saved = true }
