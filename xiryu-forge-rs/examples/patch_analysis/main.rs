//! Reproducible patch analysis experiments for #173–175.
mod laws;
mod model;
mod reduction;

fn main() -> Result<(), String> {
    laws::run()?;
    let m = model::bank();
    println!("API = 0, bank = 1, unrelated devices = 2,3. Bit i means device i has updated.");
    reduction::compare(&m)?;
    let mut hidden = m.clone();
    hidden.before.push((2, 1));
    reduction::compare(&hidden)
}
