use qtrial::Queue;
use serde_json::{json, Value};
use xiryu_testing::{serve, Service};
#[derive(Default)]
struct App(Queue<char>);
impl Service for App {
    fn reset(&mut self) { *self = App::default(); }
    fn step(&mut self, op: &str) -> bool {
        assert_eq!(op,"push_a");
        self.0.enqueue('a');
        true
    }
    fn snapshot(&self) -> Value {
        let n = self.0.len();
        json!({"one":n==1,"two":n==2,"three":n==3})
    }
}
fn main() { serve(App::default()).unwrap(); }
