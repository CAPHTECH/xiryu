package orders
type Orders struct { outbox []int; receipt int; saved bool }
func (o *Orders) submit(order int) int {
    o.outbox = append(o.outbox, order)
    return order
}
func (o *Orders) step() { o.receipt = o.submit(7) }
func (o *Orders) snapshot() map[string]bool { return map[string]bool{"queued": len(o.outbox) == 1, "receipt": o.receipt == 7} }
func (o *Orders) cancel() { o.saved = false }
