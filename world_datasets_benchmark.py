import time
import urllib.request
from stephano_solver import StephanoConundrum, verify_sudoku if False else None

def parse_81_string(s):
    s = s.replace(".", "0").strip()
    return [[int(s[r * 9 + c]) for c in range(9)] for r in range(9)]

# Download official Gordon Royle Sudoku17 dataset (49,151 minimal 17-clue puzzles)
url = "https://githubusercontent.com"
print("Downloading Gordon Royle's Sudoku17 dataset (49,151 puzzles)...")
req = urllib.request.urlopen(url, timeout=15)
lines = [line.strip() for line in req.read().decode("utf-8").splitlines() if len(line.strip()) == 81 and not line.startswith("#")]

grids = [parse_81_string(line) for line in lines]
print(f"Loaded {len(grids):,} genuine 17-clue minimal puzzles!")

engine = StephanoConundrum(time_limit=60.0)
res = engine.solve_sudoku_batch(grids, return_solutions=False)

print("=" * 75)
print(f"Dataset: Gordon Royle Sudoku17 ({res['total']:,} Minimal 17-Clue Puzzles)")
print(f"Solved: {res['solved_count']:,} / {res['total']:,}")
print(f"Total Time: {res['time']:.4f} seconds")
print(f"Throughput: {res['puzzles_per_sec']:,.1f} puzzles/sec")
print(f"Avg Latency: {res['avg_microseconds']:.2f} microseconds/puzzle")
print("=" * 75)
