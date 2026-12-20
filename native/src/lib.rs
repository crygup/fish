use pyo3::prelude::*;

mod art;
mod connectfour;
mod effects;
mod magik;
mod spheres;

#[pymodule]
fn fish_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    art::register(m)?;
    connectfour::register(m)?;
    effects::register(m)?;
    magik::register(m)?;
    spheres::register(m)?;
    Ok(())
}
