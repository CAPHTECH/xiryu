use serde_json::{json, Value};
use xiryu_testing::{serve, Service};

struct Payment {
    phase: &'static str,
    retries: u32,
    limit: u32,
}
impl Service for Payment {
    fn reset(&mut self) {
        self.phase = "received";
        self.retries = 0;
    }
    fn step(&mut self, action: &str) -> bool {
        match (self.phase, action) {
            ("received", "submit_payment") => self.phase = "fraud_screening",
            ("fraud_screening", "dispatch_async_checks") => self.phase = "gateway_retry",
            ("gateway_retry", "retry_gateway_timeout") if self.retries < self.limit => {
                self.retries += 1
            }
            _ => return false,
        }
        true
    }
    fn snapshot(&self) -> Value {
        json!({"state":self.phase,"auth_retries":self.retries,"risk_passed":false,"gateway_authed":false})
    }
}
fn main() -> std::io::Result<()> {
    serve(Payment {
        phase: "received",
        retries: 0,
        limit: std::env::var("PAYMENT_LIMIT")
            .unwrap_or_else(|_| "2".into())
            .parse()
            .unwrap(),
    })
}
