import { Ledger } from "./store.ts"

export class Orders {
  store = new Ledger()
  receipt = 0

  submit(order: number) {
    if (this.store.saved) return false
    this.store.persist()
    this.receipt = order
    return true
  }

  cancel() {
    if (!this.store.saved) return false
    this.store.saved = false
    this.store.queued = false
    this.receipt = 0
    return true
  }
}
