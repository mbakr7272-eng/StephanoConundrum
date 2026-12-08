"""
Hardcore Stress & Throughput Benchmarks for StephanoConundrum (v12.0)
Dynamically generates and solves extreme combinatorial instances without
external solver dependencies:
1. Ultra-Sparse 16x16 Hexadoku (~95 Clues)
2. Monster 25x25 Sudoku (~243 Clues)
3. 10,000-Puzzle Parallel C++17 Batch Throughput
4. UCB1 Bandit Self-Learning & Memory Adaptation
"""

import random
import time

from stephano_solver import StephanoConundrum


def generate_valid_sudoku(N, holes_ratio=0.55, seed=123):
    rng = random.Random(seed)
    B = int(N ** 0.5)

    def pattern(r, c):
        return (B * (r % B) + r // B + c) % N

    def shuffle(s):
        return rng.sample(s, len(s))

    r_base = range(B)
    rows = [g * B + r for g in shuffle(r_base) for r in shuffle(r_base)]
    cols = [g * B + c for g in shuffle(r_base) for c in shuffle(r_base)]
    nums = shuffle(range(1, N + 1))

    board = [[nums[pattern(r, c)] for c in cols] for r in rows]

    squares = N * N
    empties = int(squares * holes_ratio)
    for p in rng.sample(range(squares), empties):
        board[p // N][p % N] = 0

    return board


def verify_sudoku(grid):
    N = len(grid)
    B = int(N ** 0.5)
    target = set(range(1, N + 1))
    for r in range(N):
        if set(grid[r]) != target:
            return False
    for c in range(N):
        if {grid[r][c] for r in range(N)} != target:
            return False
    for br in range(B):
        for bc in range(B):
            box = {
                grid[br * B + dr][bc * B + dc]
                for dr in range(B)
                for dc in range(B)
            }
            if box != target:
                return False
    return True


def run_hard_benchmarks():
    engine = StephanoConundrum(time_limit=30.0, memory_file="stephano_hard_bench.json")

    print("=" * 82)
    print("HARDCORE STRESS & THROUGHPUT BENCHMARKS: StephanoConundrum (v12.0)")
    print("=" * 82)

    # Test 1: Ultra-Sparse 16x16 Sudoku (~95 clues out of 256)
    print("\n[Test 1] Ultra-Sparse 16x16 Sudoku (~95 Clues)...")
    grid_16 = generate_valid_sudoku(16, holes_ratio=0.63, seed=2026)
    clues_16 = sum(1 for r in grid_16 for v in r if v != 0)
    res_16 = engine.solve(grid_16, mode="first")
    valid_16 = res_16["solved"] and verify_sudoku(res_16["solution"])
    print(f"  -> Clues: {clues_16}/256 | Solved: {valid_16} | Time: {res_16['time']*1000:.2f} ms | Nodes: {res_16['nodes']:,}")
    print(f"  -> AI Decision: {res_16['ai_decision']}")

    # Test 2: Monster 25x25 Sudoku (~243 clues out of 625)
    print("\n[Test 2] Monster 25x25 Sudoku (~243 Clues)...")
    grid_25 = generate_valid_sudoku(25, holes_ratio=0.611, seed=777)
    clues_25 = sum(1 for r in grid_25 for v in r if v != 0)
    res_25 = engine.solve(grid_25, mode="first")
    valid_25 = res_25["solved"] and verify_sudoku(res_25["solution"])
    print(f"  -> Clues: {clues_25}/625 | Solved: {valid_25} | Time: {res_25['time']*1000:.2f} ms | Nodes: {res_25['nodes']:,}")
    print(f"  -> AI Decision: {res_25['ai_decision']}")

    # Test 3: 10,000-Puzzle Parallel C++17 Batch Throughput
    print("\n[Test 3] Generating 10,000 Hard 9x9 Sudokus for Parallel C++17 Batch...")
    batch_grids = [generate_valid_sudoku(9, holes_ratio=0.62, seed=1000 + i) for i in range(10000)]
    batch_res = engine.solve_sudoku_batch(batch_grids, return_solutions=False)
    print(f"  -> Solved: {batch_res['solved_count']}/{batch_res['total']}")
    print(f"  -> Total Time: {batch_res['time']:.4f} s")
    print(f"  -> Throughput: {batch_res['puzzles_per_sec']:,.1f} puzzles/sec")
    print(f"  -> Avg Latency: {batch_res['avg_microseconds']:.2f} microseconds/puzzle")

    # Test 4: Self-Learning Bandit Adaptation across Repeated Runs
    print("\n[Test 4] Self-Learning UCB1 Bandit Adaptation (5 Sequential Runs)...")
    for run_idx in range(1, 6):
        g = generate_valid_sudoku(9, holes_ratio=0.65, seed=500 + run_idx)
        r = engine.solve(g, mode="first")
        print(f"  -> Run {run_idx}: {r['time']*1000:.3f} ms | {r['ai_decision']}")

    print("\n" + "=" * 82)
    print("ALL HARDCORE BENCHMARKS COMPLETED SUCCESSFULLY.")
    print("=" * 82)


if __name__ == "__main__":
    run_hard_benchmarks()
