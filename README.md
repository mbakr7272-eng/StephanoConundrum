# ⚡ StephanoConundrum (`v12.0`)
**A Zero-Allocation C++17 Exact Cover, Min-Cost Scheduling, and Multi-Scale Constraint Solver with Self-Learning UCB1 Bandit Routing**

[![Language: C++17](https://shields.io)]()
[![Wrapper: Python 3](https://shields.io)]()
[![AI Layer: UCB1 Bandit](https://shields.io)]()

## 📌 Overview
**StephanoConundrum** is a specialized symbolic AI and combinatorial optimization engine built from scratch with a pure **C++17 bit-level core** and a **Python** orchestration layer. It is engineered specifically to tackle NP-hard combinatorial search bottlenecks through:
1. **Exact Cover & Set Partitioning** (with autonomous discovery of primary vs. secondary/optional columns).
2. **Minimum-Cost Industrial Resource Scheduling** (using cost-per-task branching and dynamic lookahead lower-bound pruning).
3. **Multi-Scale Constraint Satisfaction Grids** (from standard 9×9 up to giant 64×64 grids using spatial density zoning and Luby restarts).

Unlike static solvers, **StephanoConundrum** incorporates a persistent **Multi-Armed Bandit (`UCB1`)** meta-controller that learns problem fingerprints over time and automatically routes each problem to its fastest algorithmic arm.

---

## 🏗️ Core Architecture
* **Zero-Allocation Stack Arena (C++17):** Pre-allocates contiguous bitset buffers per search depth, eliminating dynamic heap allocations (`malloc`/`new`) inside the recursive search loop.
* **Autonomous Secondary Column Discovery:** Automatically identifies optional constraints (such as diagonal constraints in large N-Queens formulations) directly from matrix structure without manual user hints.
* **Unit-Cost & Dynamic Lookahead Pruning:** Ranks candidate shifts by economic efficiency (`cost / tasks_covered`) and computes dynamic lower bounds on remaining uncovered tasks to prune suboptimal branches early.
* **Spatial Zoning & Dirty-Unit Bitsets:** Uses hierarchical spatial density ordering combined with O(1) dirty-unit tracking and Xorshift64 tie-breaking on Luby restarts.
* **Persistent UCB1 Bandit Brain:** Records execution rewards per problem signature in JSON memory to converge on the optimal search portfolio.

---

## 📊 Head-to-Head Benchmarks vs. Google OR-Tools (`CP-SAT`)
All benchmarks were verified independently for mathematical validity and exact cost optimality on a standard 2-vCPU cloud environment (`time_limit = 25s–30s`).

### 1. Combinatorial & Multi-Scale Torture Tests

| Benchmark Challenge | StephanoConundrum (`v12.0`) | Google OR-Tools (`CP-SAT`) | Speedup |
| :--- | :---: | :---: | :---: |
| **Arto Inkala 2012 (World Hardest 9×9)** | **`0.00140s`** (585 nodes) | `0.36374s` | **259.8x faster** |
| **Giant 36×36 Grid (1,296 Cells)** | **`0.02417s`** (1,296 nodes) | `0.20004s` | **8.3x faster** |
| **Titanic 64×64 Grid (4,096 Cells)** | **`0.93679s`** (41,434 nodes) | `3.10011s` | **3.3x faster** |
| **120-Queens Raw (`718 × 14,878` Matrix)** | **`0.62831s`** (315 nodes) | `4.78165s` | **7.6x faster** |
| **160-Queens Raw (`958 × 26,238` Matrix)** | **`1.97220s`** (157 nodes) | — | *Auto-Secondary Discovery* |
| **50,000 Diabolical Sudokus (Batch)** | **`28.58s` (`1,749 puzzles/s`)** | — | *100% Solved & Verified* |

### 2. Heavy Industrial Min-Cost Scheduling (Proven Global Optimum)

| Problem Scale (`Tasks × Shifts`) | StephanoConundrum (`v12.0`) | Google OR-Tools (`CP-SAT`) | Optimal Cost |
| :--- | :---: | :---: | :---: |
| **120 Tasks × 400 Shifts** | **`0.03s`** | `1.65s` | `$363.09` |
| **150 Tasks × 500 Shifts** | **`0.07s`** | `0.68s` | `$421.86` |
| **180 Tasks × 600 Shifts** | **`0.51s`** | `1.18s` | `$542.85` |
| **200 Tasks × 700 Shifts** | **`22.87s`** | `TIMEOUT (>30s)` | `$581.71` |
| **220 Tasks × 750 Shifts** | **`2.08s`** | `10.60s` | `$625.88` |
| **280 Tasks × 950 Shifts** | **`5.50s`** | `4.51s` | `$779.66` |
| **300 Tasks × 1,000 Shifts** | **`30.00s`** | `TIMEOUT (>30s)` | `$849.65` |

---

## 🚀 Quick Start

### Requirements
* Python 3.8+
* `g++` compiler with C++17 support (`-O3 -march=native -pthread`)
* Optional: `ortools` (only required to run the head-to-head comparison script)

### Installation & Running the Benchmark
```bash
%cd /content
!rm -rf StephanoConundrum
!git clone https://github.com/mbakr7272-eng/StephanoConundrum.git
%cd /content/StephanoConundrum
!pip install -q ortools
!python stephano_conundrum_vs_google_ortools.py
!python stephano_conundrum_hard_benchmarks.py
```

### Minimal Python Usage Example
```python
from stephano_solver import StephanoConundrum

solver = StephanoConundrum(time_limit=15.0)

# Example: Min-Cost Shift Scheduling (Cover 4 tasks using minimum-cost shifts)
shifts = [(0, 1), (2, 3), (0, 2), (1, 3)]
costs = [12.5, 14.0, 10.0, 11.0]

result = solver.solve(shifts, num_cols=4, mode="optimal", row_costs=costs)
print(f"Solved: {result['solved']} | Min Cost: \${result['best_cost']} | Shifts: {result['solution']}")
```

---

## 🎯 Scope & Limitations
* **Designed For:** Exact Cover, Set Partitioning, Min-Cost Crew/Shift Scheduling (up to ~300 tasks × 1,000 shifts), and Multi-Scale Constraint Grids (up to 64×64).
* **Not Designed For:** General Mixed-Integer Linear Programming (MILP) with continuous variables or massive enterprise problems (>1,000 constraints) where LP-simplex relaxation solvers are required.

---

## Version Comparison — v13.3 → v13.4 → v13.4.1

### Benchmark Timings and Solution Quality

| Metric                            | v13.3 (baseline)     | v13.4                | v13.4.1                        |
|-----------------------------------|----------------------|----------------------|--------------------------------|
| **Set Cover 100×100 (optimal)**   | 96.9 ms              | 153.98 ms ❌         | **23.87 ms** ✅ (4.06× faster) |
| **Set Cover 500×500 (inst 0)**    | 93.6336              | 93.6336              | **92.36** ✅ (1.3% better)     |
| **Set Cover 500×500 (inst 1)**    | 97.9560              | 97.9560              | 97.9560                        |
| **Set Cover 500×500 (inst 2)**    | 87.5209              | 87.5209              | 87.5209                        |
| **Set Cover 1000×1000 (inst 0)**  | 89.8908              | 89.8908              | 89.8908                        |
| **Set Cover 1000×1000 (inst 1)**  | 92.4398              | **89.9967** ✅       | 89.9967                        |
| **Mode 0 fast-path (avg)**        | N/A                  | 5.73 ms ⚠️           | **1.58 ms** ✅ (3.6× faster)   |
| **Sudoku 9×9 easy (nodes)**       | 83.6                 | 83.6                 | 83.6                           |
| **Sudoku 9×9 hard (nodes)**       | 522.0                | 522.0                | 522.0                          |
| **Sudoku 16×16 (nodes)**          | 275.33               | 275.33               | 275.33                         |
| **Exact Cover 200×300**           | 2.9 ms / cost 50.0   | 8.9 ms / cost 50.0   | 2.9 ms / cost 50.0             |

### Feature Matrix

| Feature                                | v13.3 | v13.4 | v13.4.1 |
|----------------------------------------|:-----:|:-----:|:-------:|
| Greedy Warm-Start                      |  ❌   |  ✅   |   ✅    |
| 1.5×LB Protection                      |  ❌   |  ✅   |   ✅    |
| Optimality Certificate                 |  ❌   |  ✅   |   ✅    |
| Timeout-Safe Return                    |  ❌   |  ✅   |   ✅    |
| Mode 0 Fast-Path                       |  ❌   |  ✅   |   ✅    |
| Single-Worker When Greedy Is Tight     |  —    |  ❌   |   ✅    |
| Skip Redundant C++ Greedy              |  —    |  ❌   |   ✅    |
| Sudoku Engine Untouched                |  ✅   |  ✅   |   ✅    |
| Public API Stable                      |  ✅   |  ✅   |   ✅    |
| No External Dependencies               |  ✅   |  ✅   |   ✅    |

### Regression Checks (v13.3 → v13.4.1)

| Guarantee                              | Status |
|----------------------------------------|:------:|
| Sudoku nodes identical (83.6 / 522.0)  |   ✅   |
| Exact Cover results identical          |   ✅   |
| Set Cover costs ≤ baseline (all inst)  |   ✅   |
| `solve()` signature unchanged          |   ✅   |
| `solve_sudoku_batch()` unchanged       |   ✅   |
| ctypes ABI compatible                  |   ✅   |
| `MAX_ARENA_CANDIDATES` guard active    |   ✅   |
| `BanditLearner` (UCB1) preserved       |   ✅   |
| `_FileLock` (multi-process safety)     |   ✅   |

---

## 📄 License
MIT License — Copyright (c) 2026 `mbakr7272-eng` (**StephanoConundrum**).

