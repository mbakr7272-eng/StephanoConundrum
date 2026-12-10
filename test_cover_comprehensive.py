import os
import random
import subprocess
import sys

print("Importing stephano_solver (compiling C++ if needed)...", flush=True)
from stephano_solver import StephanoConundrum, __version__
print(f"Ready: v{__version__}", flush=True)

_EASY_9X9_STRINGS = [
    "003020600900305001001806400008102900700000008006708200002609500800203009005010300",
    "200080300060070084030500209000105408000000000402706000301007040720040060004010003",
    "000000907000420180000705026100904000050000040000507009920108000034059000507000000",
    "030050040008010500460000012070502080000603000040109030250000098001020600080060020",
    "020810740700003100090002805009040087400208003160030200302700060005600008076051090",
    "100920000524010000000000070050008102000000000402700090060000000000030945000071006",
    "043080250600000000000001094900004070000608000010200003820500000000000005034090710",
    "480006902002008001900370060840010200003704100001060049020085007700900600609200018",
    "000900002050123400030000160908000000070000090000000205091000050007439020400007000",
    "001900003900700160030005007050000009004302600200000070600100030042007006500006800",
]

_HARD_9X9_STRINGS = [
    "85...24..72......9..4.........1.7..23.5...9...4...........8..7..17..........36.4.",
    "..53.....8......2..7..1.5..4....53...1..7...6..32...8..6.5....9..4....3......97..",
    "12..4......5.69.1...9...5.........7.7...52.9..3......2.9.6...5.4..9..8.1..3...9.4",
    "...57..3.1......2.7...234......8...4..7..4...49....6.5.42...3.....7..9....18.....",
    "7..1523........92....3.....1....47.8.......6............9...5.6.4.9.7...8....6.1.",
    "1....7.9..3..2...8..96..5....53..9...1..8...26....4...3......1..4......7..7...3..",
    "1...34.8....8..5....4.6..21.18......3..1.2..6......81.52..7.9....6..9....9.64...2",
    "..............3.85..1.2.......5.7.....4...1...9.......5......73..2.1........4...9",
    "1.......2.9.4...5...6...7...5.9.3.......7.......85..4.7.....6...3...9.8...2.....1",
    "4.....8.5.3..........7......2.....6.....8.4......1.......6.3.7.5..2.....1.4......",
]


def _parse_sudoku_81(s):
    return [[0 if s[r * 9 + c] in (".", "0") else int(s[r * 9 + c]) for c in range(9)] for r in range(9)]


def _is_valid_sudoku(grid):
    target = set(range(1, 10))
    for r in range(9):
        if set(grid[r]) != target:
            return False
    for c in range(9):
        if {grid[r][c] for r in range(9)} != target:
            return False
    for br in range(3):
        for bc in range(3):
            if {grid[br * 3 + dr][bc * 3 + dc] for dr in range(3) for dc in range(3)} != target:
                return False
    return True


def _gen_setcover(num_rows, num_cols, density, seed):
    rng = random.Random(seed)
    row_sets = []
    covered = set()
    for _ in range(num_rows):
        rs = {c for c in range(num_cols) if rng.random() < density}
        if not rs:
            rs.add(rng.randrange(num_cols))
        covered.update(rs)
        row_sets.append(rs)
    for c in range(num_cols):
        if c not in covered:
            row_sets[rng.randrange(num_rows)].add(c)
            covered.add(c)
    return {
        "num_cols": num_cols,
        "rows": [sorted(s) for s in row_sets],
        "row_costs": [round(rng.uniform(1.0, 10.0), 4) for _ in range(num_rows)],
    }


def _verify_set_cover(rows, sol_indices, num_cols):
    covered = set()
    for idx in sol_indices:
        covered.update(rows[idx])
    return len(covered) == num_cols


solver10 = StephanoConundrum(time_limit=10.0)
solver15 = StephanoConundrum(time_limit=15.0)
results = []


def log_test(tid, ok, note):
    st = "✅ PASS" if ok else "❌ FAIL"
    results.append((tid, st, note))
    print(f"{tid:<6} | {st:<8} | {note}", flush=True)


# 1) T1.10: Import sanity
proc = subprocess.run(
    [sys.executable, "-c", "from stephano_solver import StephanoConundrum; StephanoConundrum()"],
    capture_output=True, text=True,
    cwd=os.getcwd(),
    env={**os.environ, "PYTHONPATH": os.getcwd()},
)
log_test("T1.10", proc.returncode == 0, "clean subprocess import" if proc.returncode == 0 else proc.stderr.strip())

# 2) T1.11: Sudoku nodes unchanged
easy_nodes, easy_ok = [], True
for s in _EASY_9X9_STRINGS:
    r = solver10.solve(_parse_sudoku_81(s))
    easy_ok = easy_ok and bool(r["solved"]) and _is_valid_sudoku(r["solution"])
    easy_nodes.append(r["nodes"])
hard_nodes, hard_ok = [], True
for s in _HARD_9X9_STRINGS:
    r = solver10.solve(_parse_sudoku_81(s))
    hard_ok = hard_ok and bool(r["solved"]) and _is_valid_sudoku(r["solution"])
    hard_nodes.append(r["nodes"])
avg_en, avg_hn = sum(easy_nodes) / len(easy_nodes), sum(hard_nodes) / len(hard_nodes)
log_test("T1.11", easy_ok and hard_ok and abs(avg_en - 83.6) < 1e-6 and abs(avg_hn - 522.0) < 1e-6,
         f"easy_nodes={avg_en} (exp 83.6), hard_nodes={avg_hn} (exp 522.0)")

# 3) T1.12: 1.5xLB protection
rows_trap = [[0, 1, 2, 3], [4, 5, 6, 7], [0, 4], [1, 5], [2, 6], [3, 7]]
costs_trap = [4.04, 4.04, 1.98, 2.68, 3.98, 8.00]
r12 = solver10.solve(rows_trap, num_cols=8, mode="optimal", row_costs=costs_trap, cover_type="set")
log_test("T1.12", bool(r12["solved"]) and abs(r12["best_cost"] - 8.08) < 1e-6,
         f"final_cost={r12['best_cost']} (optimal=8.08, greedy_trap=16.64)")

# 4) T1.7 & T1.2
sc100 = [_gen_setcover(100, 100, 0.05, seed=42 + i) for i in range(5)]

t7_list, ok7 = [], True
for _ in range(3):
    r7 = solver10.solve(sc100[0]["rows"], num_cols=100, mode="first", row_costs=sc100[0]["row_costs"], cover_type="set")
    ok7 = ok7 and bool(r7["solved"]) and _verify_set_cover(sc100[0]["rows"], r7["solution"], 100)
    t7_list.append(r7["time"] * 1000.0)
log_test("T1.7", ok7 and (min(t7_list) < 5.0), f"times={[round(x,3) for x in t7_list]}ms (target<5.0ms)")

t100_runs, c100_last = [], []
for run_idx in range(3):
    tl, cl = [], []
    for inst in sc100:
        r = solver10.solve(inst["rows"], num_cols=100, mode="optimal", row_costs=inst["row_costs"], cover_type="set")
        tl.append(r["time"] * 1000.0)
        cl.append(round(r["best_cost"], 4))
    t100_runs.append(sum(tl) / len(tl))
    c100_last = cl
avg_100 = sum(t100_runs) / 3.0
ok2 = avg_100 <= 58.14 and c100_last == [123.6203, 113.262, 77.3184, 106.812, 109.2848]
log_test("T1.2", ok2, f"runs={[round(x,2) for x in t100_runs]}, avg={avg_100:.2f}ms (target<=58.14ms), costs={c100_last}")

# 5) T1.3: 500x500 + 1000x1000
sc500 = [_gen_setcover(500, 500, 0.05, seed=43 + i * 100) for i in range(3)]
sc1000 = [_gen_setcover(1000, 1000, 0.05, seed=44 + i * 100) for i in range(2)]
base_500 = [93.6336, 97.9560, 87.5209]
base_1000 = [89.8908, 92.4398]

t500_runs, c500_last, s500 = [], [], True
for r_i in range(3):
    tl, cl = [], []
    for idx, inst in enumerate(sc500):
        print(f"  [T1.3] 500x500 run {r_i+1}/3 inst {idx+1}/3...", flush=True)
        r = solver15.solve(inst["rows"], num_cols=500, mode="optimal", row_costs=inst["row_costs"], cover_type="set")
        s500 = s500 and bool(r["solved"]) and _verify_set_cover(inst["rows"], r["solution"], 500)
        tl.append(r["time"] * 1000.0)
        cl.append(round(r["best_cost"], 4))
    t500_runs.append(sum(tl) / len(tl))
    c500_last = cl

t1000_runs, c1000_last, s1000 = [], [], True
for r_i in range(3):
    tl, cl = [], []
    for idx, inst in enumerate(sc1000):
        print(f"  [T1.3] 1000x1000 run {r_i+1}/3 inst {idx+1}/2...", flush=True)
        r = solver15.solve(inst["rows"], num_cols=1000, mode="optimal", row_costs=inst["row_costs"], cover_type="set")
        s1000 = s1000 and bool(r["solved"]) and _verify_set_cover(inst["rows"], r["solution"], 1000)
        tl.append(r["time"] * 1000.0)
        cl.append(round(r["best_cost"], 4))
    t1000_runs.append(sum(tl) / len(tl))
    c1000_last = cl

avg_500 = sum(t500_runs) / 3.0
avg_1000 = sum(t1000_runs) / 3.0
ok500 = all(c500_last[i] <= base_500[i] + 1e-4 for i in range(3))
ok1000 = all(c1000_last[i] <= base_1000[i] + 1e-4 for i in range(2))
log_test("T1.3", s500 and s1000 and ok500 and ok1000,
         f"500={avg_500:.1f}ms {c500_last} (ok={ok500}) | 1000={avg_1000:.1f}ms {c1000_last} (ok={ok1000})")
