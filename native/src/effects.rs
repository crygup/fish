use pyo3::{exceptions::PyValueError, prelude::*, types::PyBytes};

pub(super) fn validate(rgba: &[u8], w: usize, h: usize) -> PyResult<()> {
    if w == 0 || h == 0 || w > 25_000_000 / h || rgba.len() != w * h * 4 {
        return Err(PyValueError::new_err("Invalid RGBA frame"));
    }
    Ok(())
}

// Match ImageDraw.floodfill: compare with the original corner, not the
// previous pixel. Mark visited pixels immediately so each is queued once.
#[pyfunction]
fn clear_corners<'py>(
    py: Python<'py>,
    rgba: &[u8],
    w: usize,
    h: usize,
) -> PyResult<Bound<'py, PyBytes>> {
    validate(rgba, w, h)?;
    let pixels = py.detach(|| {
        let mut out = rgba.to_vec();
        let mut stack = Vec::new();
        for start in [0, w - 1, (h - 1) * w, w * h - 1] {
            let i = start * 4;
            if out[i + 3] == 0 {
                continue;
            }
            let seed = [out[i], out[i + 1], out[i + 2]];
            out[i..i + 4].fill(0);
            stack.push(start as u32);
            while let Some(index) = stack.pop() {
                let i = index as usize;
                let mut visit = |j: usize| {
                    let p = &mut out[j * 4..j * 4 + 4];
                    if p[3] != 0 && (0..3).map(|k| p[k].abs_diff(seed[k]) as u16).sum::<u16>() <= 12
                    {
                        p.fill(0);
                        stack.push(j as u32);
                    }
                };
                if i % w != 0 {
                    visit(i - 1);
                }
                if i % w + 1 < w {
                    visit(i + 1);
                }
                if i >= w {
                    visit(i - w);
                }
                if i + w < w * h {
                    visit(i + w);
                }
            }
        }
        out
    });
    Ok(PyBytes::new(py, &pixels))
}

// Pillow supplies the exact rasterized dot so even tiny blocks match its
// ellipse rounding. Read the centre colour before drawing each stud.
#[pyfunction]
fn lego_studs<'py>(
    py: Python<'py>,
    rgba: &[u8],
    w: usize,
    h: usize,
    size: usize,
    dot: &[u8],
) -> PyResult<Bound<'py, PyBytes>> {
    validate(rgba, w, h)?;
    let r = (size / 4).max(1);
    if !(3..=64).contains(&size) || dot.len() != (2 * r + 1).pow(2) {
        return Err(PyValueError::new_err("Invalid stud mask"));
    }
    let pixels = py.detach(|| {
        let mut out = rgba.to_vec();
        for y in (size / 2..h).step_by(size) {
            for x in (size / 2..w).step_by(size) {
                let i = (y * w + x) * 4;
                let p = &rgba[i..i + 4];
                if p[3] == 0 {
                    continue;
                }
                let color = [
                    p[0].saturating_add(35),
                    p[1].saturating_add(35),
                    p[2].saturating_add(35),
                    p[3],
                ];
                for dy in 0..(2 * r + 1).min(h - y + r) {
                    for dx in 0..(2 * r + 1).min(w - x + r) {
                        if dot[dy * (2 * r + 1) + dx] != 0 {
                            let j = ((y - r + dy) * w + x - r + dx) * 4;
                            out[j..j + 4].copy_from_slice(&color);
                        }
                    }
                }
            }
        }
        out
    });
    Ok(PyBytes::new(py, &pixels))
}

// Sample only the visible surface. Keep NumPy's horizontal float32 blend,
// vertical float64 blend and wrapped longitude without four full pixel arrays.
#[pyfunction]
fn globe_pixels<'py>(
    py: Python<'py>,
    rgba: &[u8],
    w: usize,
    h: usize,
    samples: &[u8],
) -> PyResult<Bound<'py, PyBytes>> {
    validate(rgba, w, h)?;
    if samples.len() % 16 != 0 || samples.len() / 16 > 512 * 512 {
        return Err(PyValueError::new_err("Invalid globe map"));
    }
    let pixels = py.detach(|| {
        let mut out = Vec::with_capacity(samples.len() / 4);
        for sample in samples.chunks_exact(16) {
            let read =
                |offset: usize| f32::from_le_bytes(sample[offset..offset + 4].try_into().unwrap());
            let x = read(0);
            let y = read(4);
            let x0 = (x as usize) % w;
            let x1 = (x0 + 1) % w;
            let y0 = (y as usize).min(h - 1);
            let y1 = (y0 + 1).min(h - 1);
            let dx = x - x.floor();
            let dy = y as f64 - y0 as f64;
            for c in 0..4 {
                let blend = |row: usize| {
                    let a = rgba[(row * w + x0) * 4 + c] as f32;
                    let b = rgba[(row * w + x1) * 4 + c] as f32;
                    (a * (1. - dx) + b * dx) as f64
                };
                let factor = if c == 3 { read(12) } else { read(8) };
                out.push(((blend(y0) * (1. - dy) + blend(y1) * dy) * factor as f64) as u8);
            }
        }
        out
    });
    Ok(PyBytes::new(py, &pixels))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(globe_pixels, m)?)?;
    m.add_function(wrap_pyfunction!(clear_corners, m)?)?;
    m.add_function(wrap_pyfunction!(lego_studs, m)?)
}
