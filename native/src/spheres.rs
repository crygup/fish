use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::collections::HashMap;

const CELLS: usize = 25;
const BOARD: u32 = (1 << CELLS) - 1;

#[derive(Clone, Copy, Default)]
struct Layouts {
    count: u64,
    blue: [u64; CELLS],
}

impl Layouts {
    fn add(&mut self, other: Self) {
        self.count += other.count;
        for (sum, n) in self.blue.iter_mut().zip(other.blue) {
            *sum += n;
        }
    }
}

struct Board {
    // A nonzero tag is the bit for a particular colour. Unseen rare
    // colours are interchangeable, so only their remaining count matters.
    starts: Vec<Vec<(u32, u8)>>,
    required: u32,
    cache: HashMap<(u32, u8, u8), Layouts>,
}

impl Board {
    // Fill the first free cell, either with blue or a line starting there.
    // Equivalent partial boards share all suffix counts, including the
    // number of layouts with blue in each cell. No sampling or cutoff.
    fn solve(&mut self, free: u32, colours: u8, rares: u8) -> Layouts {
        if free == 0 {
            return Layouts {
                count: u64::from(colours == 0 && rares == 0),
                ..Layouts::default()
            };
        }
        let key = (free, colours, rares);
        if let Some(result) = self.cache.get(&key) {
            return *result;
        }
        let index = free.trailing_zeros() as usize;
        let mut result = Layouts::default();
        if self.required & (1 << index) == 0 {
            result = self.solve(free & (free - 1), colours, rares);
            result.blue[index] = result.count;
        }
        for i in 0..self.starts[index].len() {
            let (line, tag) = self.starts[index][i];
            if free & line != line {
                continue;
            }
            if tag == 0 && rares > 0 {
                result.add(self.solve(free ^ line, colours, rares - 1));
            } else if colours & tag != 0 {
                result.add(self.solve(free ^ line, colours ^ tag, rares));
            }
        }
        self.cache.insert(key, result);
        result
    }
}

#[pyfunction]
fn ot_counts(
    py: Python<'_>,
    starts: Vec<Vec<(u32, u8)>>,
    required: u32,
    colours: u8,
    rares: u8,
) -> PyResult<(u64, Vec<u64>)> {
    if starts.len() != CELLS
        || colours.count_ones() + u32::from(rares) > 8
        || starts.iter().enumerate().any(|(i, lines)| {
            lines.len() > 16
                || lines
                    .iter()
                    .any(|&(line, tag)| line.trailing_zeros() as usize != i || tag.count_ones() > 1)
        })
    {
        return Err(PyValueError::new_err("Invalid OT board"));
    }
    let result = py.detach(move || {
        let mut board = Board {
            starts,
            required,
            cache: HashMap::new(),
        };
        board.solve(BOARD, colours, rares)
    });
    Ok((result.count, result.blue.to_vec()))
}

#[pyfunction]
fn oq_counts(
    py: Python<'_>,
    targets: u32,
    unknown: u32,
    clues: Vec<(u32, u32)>,
    neighbors: [u32; CELLS],
) -> PyResult<Vec<Vec<u32>>> {
    if (targets | unknown) & !BOARD != 0 || targets & unknown != 0 {
        return Err(PyValueError::new_err("Invalid OQ board"));
    }
    Ok(py.detach(move || {
        let mut counts = [[0u32; 6]; CELLS];
        // All 4-cell combinations, in increasing order of their bit mask.
        // Bins 0..4 count adjacent targets; bin 5 is a direct hit.
        let mut mask = 0b1111u32;
        while mask <= BOARD {
            if mask & targets == targets
                && mask & !(unknown | targets) == 0
                && clues
                    .iter()
                    .all(|&(adjacent, n)| (mask & adjacent).count_ones() == n)
            {
                let mut pending = unknown;
                while pending != 0 {
                    let i = pending.trailing_zeros() as usize;
                    let bin = if mask & (1 << i) != 0 {
                        5
                    } else {
                        (mask & neighbors[i]).count_ones() as usize
                    };
                    counts[i][bin] += 1;
                    pending &= pending - 1;
                }
            }
            let low = mask.isolate_lowest_one();
            let next = mask + low;
            mask = next | (((next ^ mask) >> 2) / low);
        }
        counts.into_iter().map(Vec::from).collect()
    }))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(ot_counts, m)?)?;
    m.add_function(wrap_pyfunction!(oq_counts, m)?)
}
