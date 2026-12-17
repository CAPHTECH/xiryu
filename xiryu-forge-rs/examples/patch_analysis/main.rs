//! Reproducible patch analysis experiments for #173–175.
mod laws;
mod model;

fn main() -> Result<(), String> {
    laws::run()?;
    let m = model::bank();
    println!("API = 0, bank = 1, unrelated devices = 2,3. Bit i means device i has updated.");
    println!(
        "Initial counterexample: {:?}",
        model::verify(&m.spec(m.size()))?
    );
    Ok(())
}
