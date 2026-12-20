struct Orders { outbox: Vec<i32>, receipt: i32, saved: bool }
impl Orders {
    fn submit(&mut self, order: i32) -> i32 {
        self.outbox.push(order);
        order
    }
    fn step(&mut self) { self.receipt = self.submit(7); }
    fn snapshot(&self) -> State { State { queued: self.outbox.len() == 1, receipt: self.receipt == 7 } }
    fn cancel(&mut self) { self.saved = false; }
}
struct State { queued: bool, receipt: bool }
