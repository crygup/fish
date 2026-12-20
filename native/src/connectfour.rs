//! Hard-mode search. The Python wrapper handles board conversion, tactical
//! labels and tie breaking. Only the search tree runs without the GIL.
use pyo3::{exceptions::PyValueError, prelude::*};
use std::collections::HashMap;
use std::time::{Duration, Instant};

const WIN: i32 = 1_000_000;
const INF: i32 = WIN + 100_000;
const ORDER: [u8; 7] = [3, 2, 4, 1, 5, 0, 6];
// Each column occupies six bits plus a spacer. Adding the bottom bit in
// each column locates all playable squares without carrying between columns.
const BOTTOM: u64 = ((1 << 49) - 1) / 127;
const BOARD: u64 = BOTTOM * 63;

fn column(c: u8) -> u64 {
    63 << (7 * c)
}

fn won(bits: u64) -> bool {
    [1, 7, 6, 8].into_iter().any(|shift| {
        let pair = bits & (bits >> shift);
        pair & (pair >> (2 * shift)) != 0
    })
}

fn winning_moves(bits: u64, mut playable: u64) -> u64 {
    let mut wins = 0;
    while playable != 0 {
        let bit = playable.isolate_lowest_one();
        if won(bits | bit) {
            wins |= bit;
        }
        playable &= playable - 1;
    }
    wins
}

#[derive(Clone, Copy)]
struct Position {
    own: u64,
    other: u64,
    red: bool,
}

impl Position {
    fn play(self, bit: u64) -> Self {
        Self {
            own: self.other,
            other: self.own | bit,
            red: !self.red,
        }
    }

    fn playable(self) -> u64 {
        ((self.own | self.other) + BOTTOM) & BOARD
    }

    fn heuristic(self, windows: &[u64], playable: u64, threats: u64) -> i32 {
        // The caller already returned for an immediate win or a double threat.
        let mut score = ((self.own & column(3)).count_ones() as i32
            - (self.other & column(3)).count_ones() as i32)
            * 18;
        if threats != 0 {
            score -= 2_200;
        }
        for &window in windows {
            let own = self.own & window;
            let other = self.other & window;
            if (own == 0) == (other == 0) {
                continue;
            }
            let occupied = own | other;
            let value = match occupied.count_ones() {
                1 => 4,
                2 => 36,
                3 => {
                    let empty = window ^ occupied;
                    let owner_red = (own != 0) == self.red;
                    if empty & playable != 0 {
                        1_200
                    } else if (empty.trailing_zeros() % 7).is_multiple_of(2) == owner_red {
                        190
                    } else {
                        120
                    }
                }
                _ => 0,
            };
            score += if own != 0 { value } else { -value };
        }
        score.clamp(-100_000, 100_000)
    }
}

#[derive(Clone, Copy)]
enum BoundKind {
    Exact,
    Lower,
    Upper,
}

#[derive(Clone, Copy)]
struct Entry {
    depth: u8,
    score: i32,
    bound: BoundKind,
    best: u8,
}

struct Search<'a> {
    windows: &'a [u64],
    deadline: Option<Instant>,
    nodes: usize,
    table: HashMap<(u64, u64), Entry>,
}

impl Search<'_> {
    fn negamax(
        &mut self,
        pos: Position,
        depth: u8,
        ply: i32,
        mut alpha: i32,
        mut beta: i32,
    ) -> Option<i32> {
        self.nodes += 1;
        if self.nodes & 1023 == 0 && self.deadline.is_some_and(|end| Instant::now() >= end) {
            return None;
        }
        if won(pos.other) {
            return Some(-WIN + ply);
        }
        let playable = pos.playable();
        if playable == 0 {
            return Some(0);
        }
        if winning_moves(pos.own, playable) != 0 {
            return Some(WIN - ply - 1);
        }
        let forced = winning_moves(pos.other, playable);
        if forced.count_ones() > 1 {
            return Some(-WIN + ply + 2);
        }
        if depth == 0 {
            return Some(pos.heuristic(self.windows, playable, forced));
        }

        // Each search has a single starting color; identical boards always
        // have the same number of moves and therefore the same turn.
        let key = (pos.own, pos.other);
        let mut order = ORDER;
        if let Some(entry) = self.table.get(&key) {
            if entry.depth >= depth {
                match entry.bound {
                    BoundKind::Exact => return Some(entry.score),
                    BoundKind::Lower => alpha = alpha.max(entry.score),
                    BoundKind::Upper => beta = beta.min(entry.score),
                }
                if alpha >= beta {
                    return Some(entry.score);
                }
            }
            if let Some(i) = order.iter().position(|&c| c == entry.best) {
                order[..=i].rotate_right(1);
            }
        }
        let search_alpha = alpha;
        let legal = if forced != 0 { forced } else { playable };
        let mut best = 0;
        let mut score = -INF;
        for c in order {
            let bit = legal & column(c);
            if bit == 0 {
                continue;
            }
            let value = -self.negamax(pos.play(bit), depth - 1, ply + 1, -beta, -alpha)?;
            if value > score {
                best = c;
                score = value;
            }
            alpha = alpha.max(value);
            if alpha >= beta {
                break;
            }
        }
        let bound = if score >= beta {
            BoundKind::Lower
        } else if score <= search_alpha {
            BoundKind::Upper
        } else {
            BoundKind::Exact
        };
        if self.table.len() < 262_144 {
            self.table.insert(
                key,
                Entry {
                    depth,
                    score,
                    bound,
                    best,
                },
            );
        }
        Some(score)
    }

    fn score(&mut self, pos: Position, max_depth: u8) -> (u8, Vec<(u8, i32)>) {
        let playable = pos.playable();
        let wins = winning_moves(pos.own, playable);
        let threats = winning_moves(pos.other, playable);
        let mut completed = (0, Vec::new());
        'depth: for d in 1..=max_depth {
            let mut moves = Vec::with_capacity(7);
            for c in ORDER {
                let bit = playable & column(c);
                if bit == 0 {
                    continue;
                }
                let score = if bit & wins != 0 {
                    WIN - 1
                } else if threats != 0 && bit & threats == 0 {
                    -WIN + 2
                } else {
                    let Some(score) = self.negamax(pos.play(bit), d - 1, 1, -INF, INF) else {
                        // Never mix scores from incomplete and completed depths.
                        break 'depth;
                    };
                    -score
                };
                moves.push((c, score));
            }
            completed = (d, moves);
            if wins != 0 || completed.1.iter().all(|(_, v)| v.abs() >= WIN - 42) {
                break;
            }
        }
        completed
    }
}

#[pyfunction]
fn connect_four(
    py: Python<'_>,
    ai_bits: u64,
    opponent_bits: u64,
    ai_is_red: bool,
    max_depth: u8,
    windows: Vec<u64>,
    time_limit: Option<f64>,
) -> PyResult<(u8, Vec<(u8, i32)>)> {
    let mask = ai_bits | opponent_bits;
    let pos = Position {
        own: ai_bits,
        other: opponent_bits,
        red: ai_is_red,
    };
    if mask & !BOARD != 0
        || ai_bits & opponent_bits != 0
        || won(ai_bits)
        || won(opponent_bits)
        || pos.playable() == 0
        || !(1..=42).contains(&max_depth)
        || windows.len() != 69
        || windows
            .iter()
            .any(|w| w.count_ones() != 4 || w & !BOARD != 0)
    {
        return Err(PyValueError::new_err(
            "Invalid Connect Four search parameters.",
        ));
    }
    let deadline = match time_limit {
        Some(s) if (0.0..=86_400.0).contains(&s) => {
            Some(Instant::now() + Duration::from_secs_f64(s.max(0.01)))
        }
        Some(_) => {
            return Err(PyValueError::new_err(
                "Invalid Connect Four search deadline.",
            ));
        }
        None => None,
    };
    Ok(py.detach(|| {
        Search {
            windows: &windows,
            deadline,
            nodes: 0,
            table: HashMap::new(),
        }
        .score(pos, max_depth)
    }))
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(connect_four, m)?)
}
