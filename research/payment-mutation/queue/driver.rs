use qtrial::Queue;
use serde_json::{json, Value};
use xiryu_testing::{serve, Service};
#[derive(Default)]
struct App(Queue<char>, Option<char>);

impl Service for App {
    fn reset(&mut self) { *self = App::default(); }
    fn step(&mut self, op: &str) -> bool {
        self.1 = None;
        match op {
            "push_a" => self.0.enqueue('a'),
            "push_b" => self.0.enqueue('b'),
            "pop" => self.1 = self.0.dequeue(),
            "clear" => self.0.drain(),
            _ => panic!("unknown action"),
        }
        true
    }
    fn snapshot(&self) -> Value {
        let n = self.0.len();
        let (first,last) = (self.0.peek_front(),self.0.peek_back());
        let mut state = json!({"occupied":n>0,"pair":n==2,"front_b":first==Some(&'b'),
            "back_b":last==Some(&'b'),"bad":n>2 || self.0.is_empty()!=(n==0)
            || first.is_none()!=(n==0) || last.is_none()!=(n==0)});
        if std::env::var("ARM").unwrap()=="D" {
            state["returned"] = json!(self.1.is_some());
            state["value_b"] = json!(self.1==Some('b'));
        }
        state
    }
}
fn main() { serve(App::default()).unwrap(); }
