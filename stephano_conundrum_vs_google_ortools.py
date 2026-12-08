"""
Benchmark Suite: StephanoConundrum (v12.0) vs Google OR-Tools (CP-SAT)
Dynamically generates all benchmark instances on the fly and compares execution
speed and exactness across 5 combinatorial optimization domains:
1. Sparse 9x9 Sudoku (Auto-Generated)
2. Giant 16x16 Hexadoku (Auto-Generated)
3. Exact Cover Set Partitioning (120 Columns, 450 Subsets)
4. Cost-Optimal Industrial Shift Scheduling
5. N-Queens All-Solutions Enumeration (N=10)
"""

import random
import time

try:
    from ortools.sat.python import cp_model
    HAS_ORTOOLS = True
except ImportError:
    HAS_ORTOOLS = False
    print("[WARNING] Google OR-Tools is not installed. Run: pip install ortools")

from stephano_solver import StephanoConundrum


def generate_valid_sudoku(N, holes_ratio=0.62, seed=42):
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


def solve_sudoku_ortools(grid, time_limit=15.0):
    t0 = time.time()
    N = len(grid)
    B = int(N ** 0.5)
    model = cp_model.CpModel()
    cells = [[model.NewIntVar(1, N, f"c_{r}_{c}") for c in range(N)] for r in range(N)]

    for r in range(N):
        for c in range(N):
            if grid[r][c] != 0:
                model.Add(cells[r][c] == grid[r][c])

    for i in range(N):
        model.AddAllDifferent([cells[i][c] for c in range(N)])
        model.AddAllDifferent([cells[r][i] for r in range(N)])

    for br in range(B):
        for bc in range(B):
            box = [
                cells[br * B + dr][bc * B + dc]
                for dr in range(B)
                for dc in range(B)
            ]
            model.AddAllDifferent(box)

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_search_workers = 1
    status = solver.Solve(model)
    elapsed = time.time() - t0
    solved = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    return solved, elapsed


def solve_exact_cover_ortools(num_cols, rows, row_costs=None, time_limit=15.0):
    t0 = time.time()
    model = cp_model.CpModel()
    num_rows = len(rows)
    x = [model.NewBoolVar(f"r_{r}") for r in range(num_rows)]

    col_to_rows = [[] for _ in range(num_cols)]
    for r_idx, cols in enumerate(rows):
        for c in cols:
            col_to_rows[c].append(x[r_idx])

    for c in range(num_cols):
        model.Add(sum(col_to_rows[c]) == 1)

    if row_costs is not None:
        scaled_costs = [int(round(c * 1000)) for c in row_costs]
        model.Minimize(sum(x[r] * scaled_costs[r] for r in range(num_rows)))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.num_search_workers = 1
    status = solver.Solve(model)
    elapsed = time.time() - t0
    solved = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    best_cost = (solver.ObjectiveValue() / 1000.0) if (solved and row_costs is not None) else None
    return solved, elapsed, best_cost


def solve_nqueens_all_ortools(N, time_limit=15.0):
    t0 = time.time()
    model = cp_model.CpModel()
    queens = [model.NewIntVar(0, N - 1, f"q_{i}") for i in range(N)]
    model.AddAllDifferent(queens)
    model.AddAllDifferent([queens[i] + i for i in range(N)])
    model.AddAllDifferent([queens[i] - i for i in range(N)])

    class SolutionCounter(cp_model.CpSolverSolutionCallback):
        def __init__(self):
            super().__init__()
            self.count = 0

        def on_solution_callback(self):
            self.count += 1

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit
    solver.parameters.enumerate_all_solutions = True
    cb = SolutionCounter()
    solver.Solve(model, cb)
    elapsed = time.time() - t0
    return cb.count, elapsed


def generate_exact_cover_instance(num_cols=120, extra_rows=420, seed=42):
    rng = random.Random(seed)
    all_cols = list(range(num_cols))
    rng.shuffle(all_cols)
    rows = []
    costs = []

    idx = 0
    while idx < num_cols:
        size = min(rng.randint(4, 7), num_cols - idx)
        rows.append(sorted(all_cols[idx : idx + size]))
        costs.append(round(rng.uniform(10.0, 25.0), 2))
        idx += size

    for _ in range(extra_rows):
        size = rng.randint(4, 8)
        rows.append(sorted(rng.sample(range(num_cols), size)))
        costs.append(round(rng.uniform(8.0, 30.0), 2))

    combined = list(zip(rows, costs))
    rng.shuffle(combined)
    rows, costs = zip(*combined)
    return list(rows), list(costs)


def build_nqueens_exact_cover(N):
    num_primary = 2 * N
    num_diag = 4 * N - 2
    num_cols = num_primary + num_diag
    rows = []

    for r in range(N):
        for c in range(N):
            d1 = 2 * N + (r + c)
            d2 = 2 * N + (2 * N - 1) + (r - c + N - 1)
            rows.append([r, N + c, d1, d2])

    for d in range(num_primary, num_cols):
        rows.append([d])

    return num_cols, rows


def run_benchmark():
    engine = StephanoConundrum(time_limit=20.0)
    results = []

    print("=" * 82)
    print("BENCHMARK: StephanoConundrum (v12.0) vs Google OR-Tools (CP-SAT)")
    print("=" * 82)

    # 1. Auto-Generated Sparse 9x9 Sudoku (~24 Clues)
    sudoku_9 = generate_valid_sudoku(9, holes_ratio=0.70, seed=101)
    res1 = engine.solve(sudoku_9, mode="first")
    _, t_go1 = solve_sudoku_ortools(sudoku_9) if HAS_ORTOOLS else (False, 0.0)
    results.append(("1. Sparse Sudoku 9x9", res1["time"], t_go1, res1["solved"]))

    # 2. Auto-Generated Giant 16x16 Hexadoku (~102 Clues)
    hexadoku_16 = generate_valid_sudoku(16, holes_ratio=0.60, seed=202)
    res2 = engine.solve(hexadoku_16, mode="first")
    _, t_go2 = solve_sudoku_ortools(hexadoku_16) if HAS_ORTOOLS else (False, 0.0)
    results.append(("2. Giant Sudoku 16x16", res2["time"], t_go2, res2["solved"]))

    # 3. Exact Cover Set Partitioning (120 Columns, 450 Rows)
    ec_rows, ec_costs = generate_exact_cover_instance(num_cols=120, extra_rows=420, seed=42)
    res3 = engine.solve(ec_rows, num_cols=120, mode="first")
    _, t_go3, _ = solve_exact_cover_ortools(120, ec_rows) if HAS_ORTOOLS else (False, 0.0, None)
    results.append(("3. Exact Cover (120 Cols)", res3["time"], t_go3, res3["solved"]))

    # 4. Cost-Optimal Industrial Scheduling (80 Columns, 280 Shifts)
    opt_rows, opt_costs = generate_exact_cover_instance(num_cols=80, extra_rows=260, seed=99)
    res4 = engine.solve(opt_rows, num_cols=80, mode="optimal", row_costs=opt_costs)
    _, t_go4, go_cost = solve_exact_cover_ortools(80, opt_rows, opt_costs) if HAS_ORTOOLS else (False, 0.0, None)
    if HAS_ORTOOLS and res4["solved"] and go_cost is not None:
        assert abs(res4["best_cost"] - go_cost) < 1e-4, f"Cost mismatch: {res4['best_cost']} vs {go_cost}"
    results.append(("4. Cost-Optimal Scheduling", res4["time"], t_go4, res4["solved"]))

    # 5. N-Queens All-Solutions Enumeration (N=10 -> 724 Solutions)
    nq_cols, nq_rows = build_nqueens_exact_cover(10)
    res5 = engine.solve(nq_rows, num_cols=nq_cols, mode="all", max_solutions=1000)
    go_cnt, t_go5 = solve_nqueens_all_ortools(10) if HAS_ORTOOLS else (0, 0.0)
    if HAS_ORTOOLS:
        assert res5["solutions_count"] == go_cnt == 724
    results.append(("5. N-Queens All (N=10, 724)", res5["time"], t_go5, res5["solved"]))

    print(f"\n{'Benchmark Task':<30} | {'Stephano (ms)':>14} | {'OR-Tools (ms)':>14} | {'Speedup':>10}")
    print("-" * 82)
    for name, t_st, t_go, ok in results:
        st_ms = t_st * 1000.0
        if HAS_ORTOOLS and t_go > 0:
            go_ms = t_go * 1000.0
            speedup = f"{(t_go / max(1e-9, t_st)):.2f}x"
        else:
            go_ms = 0.0
            speedup = "N/A"
        status_tag = "" if ok else " [FAIL]"
        print(f"{name + status_tag:<30} | {st_ms:14.3f} | {go_ms:14.3f} | {speedup:>10}")
    print("=" * 82)


if __name__ == "__main__":
    run_benchmark()
