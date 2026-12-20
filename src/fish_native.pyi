def pixel_sort(
    rgba: bytes,
    size: tuple[int, int],
    keys: bytes,
    slope: float,
    bounds: tuple[int, int],
    reverse: bool,
) -> bytes: ...
def quad_art(
    rgba: bytes, size: tuple[int, int], detail: int, circles: bool
) -> bytes: ...
def globe_pixels(rgba: bytes, w: int, h: int, samples: bytes) -> bytes: ...
def clear_corners(rgba: bytes, w: int, h: int) -> bytes: ...
def lego_studs(rgba: bytes, w: int, h: int, size: int, dot: bytes) -> bytes: ...
def ot_counts(
    starts: list[list[tuple[int, int]]], required: int, colours: int, rares: int
) -> tuple[int, list[int]]: ...
def oq_counts(
    targets: int, unknown: int, clues: list[tuple[int, int]], neighbors: tuple[int, ...]
) -> list[list[int]]: ...
def carve_map(
    rgba: bytes, width: int, height: int, target_width: int, target_height: int
) -> bytes: ...
def connect_four(
    ai_bits: int,
    opponent_bits: int,
    ai_is_red: bool,
    max_depth: int,
    windows: tuple[int, ...],
    time_limit: float | None,
) -> tuple[int, list[tuple[int, int]]]: ...
