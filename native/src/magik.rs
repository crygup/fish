//! Compute one seam map for a still image or a whole animation.
use pyo3::{exceptions::PyValueError, prelude::*, types::PyBytes};

const EDGE: u32 = 1_000_000;

#[derive(Clone, Copy)]
struct Pixel {
    rgb: [u8; 3],
    source: u32,
}

fn difference(a: Pixel, b: Pixel) -> u32 {
    let [r, g, b1] = a.rgb;
    let [rr, gg, b2] = b.rgb;
    u32::from(r.abs_diff(rr)) + u32::from(g.abs_diff(gg)) + u32::from(b1.abs_diff(b2))
}

// Keep a fixed stride while removing seams, so each row only has to
// shift pixels after its seam. Reuse the cost and parent buffers.
fn shrink(pixels: &mut [Pixel], stride: usize, target: usize) {
    if target >= stride {
        return;
    }
    let height = pixels.len() / stride;
    let mut parent = vec![0u16; pixels.len()];
    let mut previous = vec![EDGE; stride + 2];
    let mut current = previous.clone();
    for width in (target + 1..=stride).rev() {
        previous.fill(EDGE);
        // Sentinel columns avoid branches when picking an edge's parent.
        for costs in [&mut previous, &mut current] {
            costs[0] = u32::MAX;
            costs[width + 1] = u32::MAX;
        }
        for y in 1..height {
            for x in 0..width {
                let i = y * stride + x;
                let energy = if x == 0 || x + 1 == width || y + 1 == height {
                    EDGE
                } else {
                    difference(pixels[i - 1], pixels[i + 1])
                        + difference(pixels[i - stride], pixels[i + stride])
                };
                // Match NumPy's argmin: the leftmost minimum wins all ties.
                let mut best = x;
                if previous[x + 1] < previous[best] {
                    best = x + 1;
                }
                if previous[x + 2] < previous[best] {
                    best = x + 2;
                }
                parent[i] = (best - 1) as u16;
                current[x + 1] = previous[best] + energy;
            }
            std::mem::swap(&mut previous, &mut current);
        }
        let mut x = (0..width).min_by_key(|x| previous[x + 1]).unwrap();
        for y in (0..height).rev() {
            let i = y * stride + x;
            pixels.copy_within(i + 1..y * stride + width, i);
            x = parent[i] as usize;
        }
    }
}

fn carve(rgba: &[u8], w: usize, h: usize, tw: usize, th: usize) -> Vec<u8> {
    let mut pixels: Vec<_> = rgba
        .as_chunks::<4>()
        .0
        .iter()
        .enumerate()
        .map(|(i, pixel)| Pixel {
            rgb: [pixel[0], pixel[1], pixel[2]],
            source: i as u32,
        })
        .collect();
    shrink(&mut pixels, w, tw);
    // Transpose only the remaining pixels and carve the other axis.
    let mut transposed = Vec::with_capacity(tw * h);
    for x in 0..tw {
        for y in 0..h {
            transposed.push(pixels[y * w + x]);
        }
    }
    shrink(&mut transposed, h, th);
    let mut indices = Vec::with_capacity(tw * th * 4);
    for y in 0..th {
        for x in 0..tw {
            indices.extend_from_slice(&transposed[x * h + y].source.to_le_bytes());
        }
    }
    indices
}

#[pyfunction]
fn carve_map<'py>(
    py: Python<'py>,
    rgba: &[u8],
    width: usize,
    height: usize,
    target_width: usize,
    target_height: usize,
) -> PyResult<Bound<'py, PyBytes>> {
    // Fishie's working images are at most 320x320. Bound allocation,
    // predecessor indices and cumulative seam costs even for direct callers.
    if !(1..=512).contains(&width)
        || !(1..=512).contains(&height)
        || rgba.len() != width * height * 4
        || !(width.min(2)..=width).contains(&target_width)
        || !(height.min(2)..=height).contains(&target_height)
    {
        return Err(PyValueError::new_err(
            "Invalid Magik working image or target size.",
        ));
    }
    let map = py.detach(|| carve(rgba, width, height, target_width, target_height));
    Ok(PyBytes::new(py, &map))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(carve_map, m)?)
}
