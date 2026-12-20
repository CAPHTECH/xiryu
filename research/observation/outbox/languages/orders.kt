class Orders {
    val outbox = mutableListOf<Int>()
    var receipt = 0
    var saved = true
    fun submit(order: Int): Int {
        outbox.add(order)
        return order
    }
    fun step() { receipt = submit(7) }
    fun snapshot() = mapOf("queued" to (outbox.size == 1), "receipt" to (receipt == 7))
    fun cancel() { saved = false }
}
