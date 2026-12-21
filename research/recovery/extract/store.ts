export class Ledger {
  saved = false
  queued = false

  persist() {
    this.saved = true
    const target = this
    target.queued = true
  }
}
export class Preview {
  saved = false
  persist() { this.saved = true }
}
