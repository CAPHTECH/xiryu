//! Thin stdio target and one process-local plan shared by integration tests.
use serde_json::{json, Value};
use std::{
    io::{self, BufRead, Write},
    process::Command,
    sync::OnceLock,
};

pub trait Service {
    fn reset(&mut self);
    fn step(&mut self, action: &str) -> bool;
    fn snapshot(&self) -> Value;
}
pub fn serve(mut service: impl Service) -> io::Result<()> {
    for line in io::stdin().lock().lines() {
        let req: Value = serde_json::from_str(&line?)?;
        let reply = match req["op"].as_str() {
            Some("handshake") => json!({"protocol":"xiryu-stdio/v1"}),
            Some("reset") => {
                service.reset();
                json!({"state":service.snapshot()})
            }
            Some("step") => {
                let name = req["action"].as_str().ok_or(io::ErrorKind::InvalidData)?;
                let applied = service.step(name);
                json!({"state":service.snapshot(),"outcome":if applied {"applied"}else{"rejected"}})
            }
            _ => return Err(io::ErrorKind::InvalidData.into()),
        };
        writeln!(io::stdout().lock(), "{reply}")?;
    }
    Ok(())
}

#[derive(Default)]
pub struct Suite(OnceLock<Result<Value, String>>);
impl Suite {
    pub const fn new() -> Self {
        Self(OnceLock::new())
    }
    pub fn check(&self, bridge: &str, config: &str, driver: &[&str], id: &str) {
        let report = self
            .0
            .get_or_init(|| {
                let out = Command::new(
                    std::env::var("XIRYU_PYTHON").unwrap_or_else(|_| "python3".into()),
                )
                .args([bridge, "run", config])
                .args(driver)
                .output()
                .map_err(|e| e.to_string())?;
                if !out.status.success() {
                    return Err(String::from_utf8_lossy(&out.stderr).into_owned());
                }
                serde_json::from_slice(&out.stdout).map_err(|e| e.to_string())
            })
            .as_ref()
            .unwrap_or_else(|msg| panic!("{msg}"));
        let row = &report["cases"][id];
        assert!(row["status"] == "PASS", "{id}: {}", row["message"]);
    }
}
