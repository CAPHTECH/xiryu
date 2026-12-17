//! Reproducible patch analysis experiments for #173–177.
mod composition;
mod laws;
mod model;
mod reduction;
mod replay;
mod synthesis;

fn main() -> Result<(), String> {
    laws::run()?;
    let m = model::bank();
    println!("API = 0, bank = 1, unrelated devices = 2,3. Bit i means device i has updated.");
    println!("Fixed dependencies");
    reduction::compare(&m)?;
    println!("Hidden prerequisite (device 2 before bank)");
    let mut hidden = m.clone();
    hidden.before.push((2, 1));
    reduction::compare(&hidden)?;
    println!("Safe order (API before bank)");
    let mut ordered = m.clone();
    ordered.before.push((0, 1));
    reduction::compare(&ordered)?;
    synthesis::run(&m)?;
    composition::run()?;
    replay::run()
}
