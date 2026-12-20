class Orders {
    var outbox: [Int] = []
    var receipt = 0
    var saved = true
    func submit(_ order: Int) -> Int {
        outbox.append(order)
        return order
    }
    func step() { receipt = submit(7) }
    func snapshot() -> [String: Bool] { return ["queued": outbox.count == 1, "receipt": receipt == 7] }
    func cancel() { saved = false }
}
