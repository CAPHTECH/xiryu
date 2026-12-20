//! Reference serial adapter for the shared payment test plan.
use std::io::{self, BufRead, Write};
use xiryu_forge_rs::json::{parse_json, Json};

struct Payment {
    state: &'static str,
    risk: bool,
    authorized: bool,
    retries: u32,
}

impl Payment {
    fn new() -> Self {
        Self {
            state: "received",
            risk: false,
            authorized: false,
            retries: 0,
        }
    }

    fn apply(&mut self, action: &str, limit: u32) -> bool {
        match (self.state, action) {
            ("received", "submit_payment") => self.state = "fraud_screening",
            ("fraud_screening", "dispatch_async_checks") => self.state = "gateway_retry",
            ("gateway_retry", "pass_fraud_check") => self.risk = true,
            ("gateway_retry", "retry_gateway_timeout") if self.retries < limit => self.retries += 1,
            ("gateway_retry", "receive_auth_webhook") => self.authorized = true,
            ("gateway_retry", "complete_authorization") if self.risk && self.authorized => {
                self.state = "auth_webhook_ok"
            }
            ("auth_webhook_ok", "enqueue_settlement") => self.state = "settlement_queued",
            ("settlement_queued", "settle_capture") => self.state = "settled",
            _ => return false,
        }
        true
    }

    fn snapshot(&self) -> Json {
        Json::Object(vec![
            ("state".into(), Json::Str(self.state.into())),
            ("risk_passed".into(), Json::Bool(self.risk)),
            ("gateway_authed".into(), Json::Bool(self.authorized)),
            ("auth_retries".into(), Json::Int(self.retries.into())),
        ])
    }
}

fn main() -> Result<(), String> {
    let limit = std::env::args()
        .nth(1)
        .unwrap_or_else(|| "2".into())
        .parse()
        .map_err(|_| "expected retry count")?;
    let mut payment = Payment::new();
    for line in io::stdin().lock().lines() {
        let request = parse_json(&line.map_err(|e| e.to_string())?)?;
        let response = match request.get("op").and_then(Json::as_str) {
            Some("handshake") => Json::Object(vec![
                ("protocol".into(), Json::Str("xiryu-stdio/v1".into())),
                ("env".into(), Json::Array(vec![])),
                ("parallel".into(), Json::Bool(false)),
            ]),
            Some("reset") => {
                payment = Payment::new();
                Json::Object(vec![("state".into(), payment.snapshot())])
            }
            Some("step") => {
                let action = request
                    .get("action")
                    .and_then(Json::as_str)
                    .ok_or("missing action")?;
                let outcome = if payment.apply(action, limit) {
                    "applied"
                } else {
                    "rejected"
                };
                Json::Object(vec![
                    ("outcome".into(), Json::Str(outcome.into())),
                    ("state".into(), payment.snapshot()),
                ])
            }
            _ => return Err("unsupported operation".into()),
        };
        println!("{}", response.to_json_string());
        io::stdout().flush().map_err(|e| e.to_string())?;
    }
    Ok(())
}
