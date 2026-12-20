use crate::effects::validate;
use pyo3::{exceptions::PyValueError, prelude::*, types::PyBytes};

// Each scan line is a discrete shear, so sorting at an angle never resamples
// the source or blurs a pixel outside the selected interval.
#[pyfunction]
fn pixel_sort<'py>(
    py: Python<'py>,
    rgba: &[u8],
    size: (usize, usize),
    keys: &[u8],
    slope: f64,
    bounds: (u8, u8),
    reverse: bool,
) -> PyResult<Bound<'py, PyBytes>> {
    let (w, h) = size;
    validate(rgba, w, h)?;
    if keys.len() != w * h || !(0.0..=1.0).contains(&slope) || w > 32768 {
        return Err(PyValueError::new_err("Invalid pixel sort parameters"));
    }
    let output = py.detach(|| {
        let mut out = rgba.to_vec();
        let pixels = rgba.as_chunks::<4>().0;
        let offsets: Vec<_> = (0..w)
            .map(|x| (x as f64 * slope + 0.5).floor() as isize)
            .collect();
        let mut run: Vec<(u8, [u8; 4])> = Vec::new();
        for y in -offsets[w - 1]..h as isize {
            let left = offsets.partition_point(|&v| v + y < 0);
            let right = offsets.partition_point(|&v| v + y < h as isize);
            let index = |x: usize| (y + offsets[x]) as usize * w + x;
            for x in left..=right {
                if x < right {
                    let i = index(x);
                    let key = keys[i];
                    if pixels[i][3] != 0 && (bounds.0..=bounds.1).contains(&key) {
                        run.push((if reverse { 255 - key } else { key }, pixels[i]));
                        continue;
                    }
                }
                if run.len() > 1 {
                    run.sort_by_key(|&(key, _)| key);
                    for (n, &(_, pixel)) in run.iter().enumerate() {
                        let dest = 4 * index(x - run.len() + n);
                        out[dest..dest + 4].copy_from_slice(&pixel);
                    }
                }
                run.clear();
            }
        }
        out
    });
    Ok(PyBytes::new(py, &output))
}

// Split only regions with visible detail. Streaming moments avoid an integral
// image per colour channel, particularly expensive on large photos.
#[pyfunction]
fn quad_art<'py>(
    py: Python<'py>,
    rgba: &[u8],
    size: (usize, usize),
    detail: u8,
    circles: bool,
) -> PyResult<Bound<'py, PyBytes>> {
    let (w, h) = size;
    validate(rgba, w, h)?;
    let output = py.detach(|| {
        let mut out = vec![0; rgba.len()];
        let pixels = rgba.as_chunks::<4>().0;
        let mut blocks = vec![(0, 0, w, h)];
        while let Some((x0, y0, x1, y1)) = blocks.pop() {
            let (width, height) = (x1 - x0, y1 - y0);
            let count = (width * height) as u64;
            let mut sum = [0u64; 4];
            let mut squares = [0u64; 4];
            for y in y0..y1 {
                for p in &pixels[y * w + x0..y * w + x1] {
                    for c in 0..4 {
                        let sample = p[c] as u64;
                        sum[c] += sample;
                        squares[c] += sample * sample;
                    }
                }
            }
            if width >= 6
                && height >= 6
                && (0..4).any(|c| {
                    let mean = sum[c] as f64 / count as f64;
                    squares[c] as f64 / count as f64 - mean * mean > (detail as f64).powi(2)
                })
            {
                let mid_x = x0 + width / 2;
                let mid_y = y0 + height / 2;
                blocks.extend([
                    (x0, y0, mid_x, mid_y),
                    (mid_x, y0, x1, mid_y),
                    (x0, mid_y, mid_x, y1),
                    (mid_x, mid_y, x1, y1),
                ]);
                continue;
            }
            let color = sum.map(|v| ((v + count / 2) / count) as u8);
            for y in y0..y1 {
                let dy = (2 * (y - y0) + 1) as f64 / height as f64 - 1.;
                for x in x0..x1 {
                    if circles {
                        let dx = (2 * (x - x0) + 1) as f64 / width as f64 - 1.;
                        if dx * dx + dy * dy > 1. {
                            continue;
                        }
                    }
                    let i = 4 * (y * w + x);
                    out[i..i + 4].copy_from_slice(&color);
                }
            }
        }
        out
    });
    Ok(PyBytes::new(py, &output))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(pixel_sort, m)?)?;
    m.add_function(wrap_pyfunction!(quad_art, m)?)
}
