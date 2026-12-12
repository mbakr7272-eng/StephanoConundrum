import atexit
from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
import glob
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

# v13.7.3: Version identifier (P2 fixes: 5D fingerprint + magic number docs + Bandit tests)
__version__ = "13.7.3"

_CPP_SOURCE = r"""
#include <cstdint>
#include <cstring>
#include <vector>
#include <algorithm>
#include <cmath>
#include <thread>
#include <atomic>
#include <chrono>
#include <functional>

extern "C" {

struct SolveStats {
    int solved;
    int solutions_count;
    long long nodes;
    double best_cost;
};

static inline int popcnt64(uint64_t x) { return __builtin_popcountll(x); }
static inline int ctz64(uint64_t x) { return __builtin_ctzll(x); }

static inline int atomic_load_int(const volatile int* ptr) {
    return __atomic_load_n(ptr, __ATOMIC_RELAXED);
}

static inline void atomic_store_int(volatile int* ptr, int val) {
    __atomic_store_n(ptr, val, __ATOMIC_RELAXED);
}

void trigger_abort(volatile int* ptr) {
    if (ptr) {
        __atomic_store_n(ptr, 1, __ATOMIC_SEQ_CST);
    }
}

static inline double atomic_load_double(const volatile double* ptr) {
    double res;
    __atomic_load(const_cast<double*>(ptr), &res, __ATOMIC_RELAXED);
    return res;
}

static inline void update_atomic_min(volatile double* target, double val) {
    double prev = atomic_load_double(target);
    while (val < prev && !__atomic_compare_exchange(
        const_cast<double*>(target), &prev, &val, true, __ATOMIC_RELEASE, __ATOMIC_RELAXED)) {
    }
}

struct Cand { double key; int r_idx; };

struct EngineState {
    int num_cols, num_rows, mode, cover_mode, strategy, max_solutions, sol_stride;
    int c_words, r_words;
    std::vector<uint64_t> primary_mask;
    std::vector<int> dummy_row_for_col;
    std::vector<uint64_t> row_cols;
    std::vector<uint64_t> col_rows;
    std::vector<uint64_t> row_conf;
    std::vector<double> row_cost;
    std::vector<double> row_unit_cost;
    std::vector<double> col_min_cost;
    std::vector<int> row_static_w;
    std::vector<double> col_w;
    long long nodes, conflicts;
    int sol_count, best_sol_len;
    double local_best_cost;
    std::vector<int> best_sol;
    int* all_sols_out;
    int* all_sol_lens;
    volatile int* abort_flag;
    volatile double* shared_best_cost;

    std::vector<uint64_t> avail_arena;
    std::vector<uint64_t> cov_arena;
    std::vector<Cand> cand_arena;

    // v13.7: Scratch buffers for zero-alloc Dual-Ascent LB
    mutable std::vector<double> lb_slack;
    mutable std::vector<double> lb_uc;
    mutable std::vector<int> lb_row_uncov;
};
"""
_CPP_SOURCE += r"""
bool propagate_ec(EngineState& st, uint64_t* avail, uint64_t* cov, int* cur_sol, int& cur_len, double& cur_cost) {
    int c_words = st.c_words;
    int r_words = st.r_words;
    while (true) {
        bool changed = false;
        for (int cw = 0; cw < c_words; ++cw) {
            uint64_t rem = (~cov[cw]) & st.primary_mask[cw];
            while (rem) {
                int bit = ctz64(rem);
                rem &= (rem - 1ULL);
                int c_idx = (cw << 6) + bit;
                int total_r = 0, last_r = -1;
                const uint64_t* col_ptr = &st.col_rows[c_idx * r_words];
                for (int rw = 0; rw < r_words; ++rw) {
                    uint64_t v = avail[rw] & col_ptr[rw];
                    if (v) {
                        total_r += popcnt64(v);
                        if (total_r == 1) last_r = (rw << 6) + ctz64(v);
                        else break;
                    }
                }
                if (total_r == 0) {
                    st.conflicts++;
                    st.col_w[c_idx] += 1.0;
                    // v13.7.3 DOC: 127 -> period mask for column weight decay (every 128 conflicts).
                    // Rationale: amortized O(N) decay is cheap enough and tracks changing column difficulty.
                    if ((st.conflicts & 127) == 0) {
                        // v13.7.3 DOC: 0.9 -> 10% multiplicative decay to forget stale weight and bound growth.
                        for (int k = 0; k < st.num_cols; ++k) st.col_w[k] *= 0.9;
                    }
                    return false;
                }
                if (total_r == 1) {
                    cur_sol[cur_len++] = last_r;
                    cur_cost += st.row_cost[last_r];
                    if (st.mode == 2 && cur_cost >= atomic_load_double(st.shared_best_cost)) return false;
                    const uint64_t* r_cols_ptr = &st.row_cols[last_r * c_words];
                    for (int k = 0; k < c_words; ++k) cov[k] |= r_cols_ptr[k];
                    if (st.cover_mode == 0) {
                        const uint64_t* r_conf_ptr = &st.row_conf[last_r * r_words];
                        for (int k = 0; k < r_words; ++k) avail[k] &= ~r_conf_ptr[k];
                    } else {
                        avail[last_r >> 6] &= ~(1ULL << (last_r & 63));
                    }
                    changed = true;
                    break;
                }
            }
            if (changed) break;
        }
        if (!changed) break;
    }
    return true;
}

void finalize_solution_rows(EngineState& st, const uint64_t* cov, const int* cur_sol, int cur_len, std::vector<int>& out_full) {
    out_full.assign(cur_sol, cur_sol + cur_len);
    if (st.cover_mode == 0) {
        for (int c = 0; c < st.num_cols; ++c) {
            if (st.dummy_row_for_col[c] != -1) {
                if (!(cov[c >> 6] & (1ULL << (c & 63)))) {
                    out_full.push_back(st.dummy_row_for_col[c]);
                }
            }
        }
    }
}

// v13.4: Helper additive lower bound over uncovered primary columns
double compute_lb(const EngineState& st, const std::vector<uint64_t>& cov) {
    double lb = 0.0;
    for (int cw = 0; cw < st.c_words; ++cw) {
        uint64_t rem = (~cov[cw]) & st.primary_mask[cw];
        while (rem) {
            int bit = ctz64(rem);
            rem &= (rem - 1ULL);
            int c_idx = (cw << 6) + bit;
            lb += st.col_min_cost[c_idx];
        }
    }
    return lb;
}

// v13.7: Mathematically valid Dual-Ascent Lower Bound (guaranteed <= OPT for non-negative costs)
double compute_disjoint_lb_ptr(
    const EngineState& st,
    const uint64_t* avail,
    const uint64_t* cov
) {
    if ((int)st.lb_slack.size() < st.num_rows) {
        st.lb_slack.resize(st.num_rows);
        st.lb_row_uncov.resize(st.num_rows);
    }
    if ((int)st.lb_uc.size() < st.num_cols) {
        st.lb_uc.resize(st.num_cols);
    }

    int c_words = st.c_words;
    int r_words = st.r_words;

    for (int rw = 0; rw < r_words; ++rw) {
        uint64_t a = avail[rw];
        while (a) {
            int bit = ctz64(a);
            a &= (a - 1ULL);
            int r_id = (rw << 6) + bit;
            if (st.row_cost[r_id] < -1e-9) return 0.0;
            st.lb_slack[r_id] = st.row_cost[r_id];
            int uncov_cnt = 0;
            const uint64_t* rc_ptr = &st.row_cols[r_id * c_words];
            for (int k = 0; k < c_words; ++k) {
                uncov_cnt += popcnt64(rc_ptr[k] & ~cov[k] & st.primary_mask[k]);
            }
            st.lb_row_uncov[r_id] = uncov_cnt;
        }
    }

    double total_lb = 0.0;

    // Pass 0: Fractional dual initialization (ensures LB >= dynamic naive LB)
    for (int cw = 0; cw < c_words; ++cw) {
        uint64_t rem = (~cov[cw]) & st.primary_mask[cw];
        while (rem) {
            int bit = ctz64(rem);
            rem &= (rem - 1ULL);
            int c_idx = (cw << 6) + bit;

            const uint64_t* col_ptr = &st.col_rows[c_idx * r_words];
            double min_uc = 1e18;
            bool any_row = false;
            for (int rw = 0; rw < r_words; ++rw) {
                uint64_t v = avail[rw] & col_ptr[rw];
                while (v) {
                    int rb = ctz64(v);
                    v &= (v - 1ULL);
                    int r_id = (rw << 6) + rb;
                    any_row = true;
                    int ucnt = st.lb_row_uncov[r_id];
                    if (ucnt > 0) {
                        double uc = st.row_cost[r_id] / (double)ucnt;
                        if (uc < min_uc) min_uc = uc;
                    }
                }
            }
            if (!any_row) return 1e18;

            double u_c = (min_uc < 1e17) ? min_uc : 0.0;
            st.lb_uc[c_idx] = u_c;
            total_lb += u_c;
            if (u_c > 0.0) {
                for (int rw = 0; rw < r_words; ++rw) {
                    uint64_t v = avail[rw] & col_ptr[rw];
                    while (v) {
                        int rb = ctz64(v);
                        v &= (v - 1ULL);
                        int r_id = (rw << 6) + rb;
                        st.lb_slack[r_id] -= u_c;
                    }
                }
            }
        }
    }

    // Pass 1: Greedy dual ascent consuming remaining positive row slacks
    for (int cw = 0; cw < c_words; ++cw) {
        uint64_t rem = (~cov[cw]) & st.primary_mask[cw];
        while (rem) {
            int bit = ctz64(rem);
            rem &= (rem - 1ULL);
            int c_idx = (cw << 6) + bit;

            const uint64_t* col_ptr = &st.col_rows[c_idx * r_words];
            double delta = 1e18;
            for (int rw = 0; rw < r_words; ++rw) {
                uint64_t v = avail[rw] & col_ptr[rw];
                while (v) {
                    int rb = ctz64(v);
                    v &= (v - 1ULL);
                    int r_id = (rw << 6) + rb;
                    if (st.lb_slack[r_id] < delta) delta = st.lb_slack[r_id];
                }
            }
            if (delta > 1e-12 && delta < 1e17) {
                total_lb += delta;
                for (int rw = 0; rw < r_words; ++rw) {
                    uint64_t v = avail[rw] & col_ptr[rw];
                    while (v) {
                        int rb = ctz64(v);
                        v &= (v - 1ULL);
                        int r_id = (rw << 6) + rb;
                        st.lb_slack[r_id] -= delta;
                    }
                }
            }
        }
    }

    return total_lb;
}

double compute_disjoint_lb(
    const EngineState& st,
    const std::vector<uint64_t>& avail,
    const std::vector<uint64_t>& cov
) {
    return compute_disjoint_lb_ptr(st, avail.data(), cov.data());
}

// v13.7.1: Reduced-Cost Fixing at root (LB covers only columns NOT already covered by row r)
void reduced_cost_fixing(
    EngineState& st,
    std::vector<uint64_t>& avail,
    const std::vector<uint64_t>& cov,
    double incumbent_cost
) {
    if (incumbent_cost >= 1e17) return;
    std::vector<uint64_t> current_avail = avail;
    std::vector<uint64_t> test_avail = avail;
    std::vector<uint64_t> cov_with_r(st.c_words);
    int r_words = st.r_words;

    for (int rw = 0; rw < r_words; ++rw) {
        uint64_t a = avail[rw];
        while (a) {
            int bit = ctz64(a);
            a &= (a - 1ULL);
            int r = (rw << 6) + bit;
            if (st.row_cost[r] < -1e-9) continue;

            test_avail = current_avail;
            test_avail[rw] &= ~(1ULL << bit);

            // v13.7.1 FIX: LB must cover only columns NOT already covered by row r
            const uint64_t* rc_ptr = &st.row_cols[r * st.c_words];
            for (int k = 0; k < st.c_words; ++k) {
                cov_with_r[k] = cov[k] | rc_ptr[k];
            }
            double lb_if_excluded = compute_disjoint_lb(st, test_avail, cov_with_r);
            if (lb_if_excluded >= 1e17) continue;

            if (st.row_cost[r] + lb_if_excluded > incumbent_cost + 1e-9) {
                current_avail[rw] &= ~(1ULL << bit);
            }
        }
    }
    avail = std::move(current_avail);
}

// v13.4: Greedy warm-start heuristic on local copies (used by Mode 0 fast-path)
bool greedy_warm_start(
    EngineState& st,
    const std::vector<uint64_t>& init_avail,
    const std::vector<uint64_t>& init_cov,
    double& out_cost,
    std::vector<int>& out_sol
) {
    std::vector<uint64_t> avail = init_avail;
    std::vector<uint64_t> cov = init_cov;
    std::vector<int> sol;
    double total_cost = 0.0;
    int c_words = st.c_words;
    int r_words = st.r_words;

    while (true) {
        int target = -1;
        for (int cw = 0; cw < c_words; ++cw) {
            uint64_t rem = (~cov[cw]) & st.primary_mask[cw];
            if (rem) {
                target = (cw << 6) + ctz64(rem);
                break;
            }
        }
        if (target == -1) break;

        int best_r = -1;
        double best_score = 1e18;
        const uint64_t* col_ptr = &st.col_rows[target * r_words];

        for (int rw = 0; rw < r_words; ++rw) {
            uint64_t v = avail[rw] & col_ptr[rw];
            while (v) {
                int bit = ctz64(v);
                v &= (v - 1ULL);
                int r_idx = (rw << 6) + bit;

                int uncov_cnt = 0;
                const uint64_t* rc_ptr = &st.row_cols[r_idx * c_words];
                for (int k = 0; k < c_words; ++k) {
                    uncov_cnt += popcnt64(rc_ptr[k] & ~cov[k] & st.primary_mask[k]);
                }
                if (uncov_cnt <= 0) continue;

                double score = st.row_cost[r_idx] / (double)uncov_cnt;
                if (best_r == -1 || score < best_score - 1e-12 || (std::abs(score - best_score) <= 1e-12 && r_idx < best_r)) {
                    best_score = score;
                    best_r = r_idx;
                }
            }
        }

        if (best_r == -1) return false;

        sol.push_back(best_r);
        total_cost += st.row_cost[best_r];
        if (total_cost >= 1e17) return false;

        const uint64_t* best_rc_ptr = &st.row_cols[best_r * c_words];
        for (int k = 0; k < c_words; ++k) {
            cov[k] |= best_rc_ptr[k];
        }

        if (st.cover_mode == 0) {
            const uint64_t* r_conf_ptr = &st.row_conf[best_r * r_words];
            for (int k = 0; k < r_words; ++k) {
                avail[k] &= ~r_conf_ptr[k];
            }
        } else {
            avail[best_r >> 6] &= ~(1ULL << (best_r & 63));
        }
    }

    for (int cw = 0; cw < c_words; ++cw) {
        if ((cov[cw] & st.primary_mask[cw]) != st.primary_mask[cw]) {
            return false;
        }
    }

    out_cost = total_cost;
    out_sol = std::move(sol);
    return true;
}

// v13.5: Single-heuristic greedy (0: cost/uncov, 1: -uncov, 2: cost)
bool greedy_warm_start_with_heuristic(
    EngineState& st,
    const std::vector<uint64_t>& init_avail,
    const std::vector<uint64_t>& init_cov,
    int heuristic_id,
    double& out_cost,
    std::vector<int>& out_sol
) {
    std::vector<uint64_t> avail = init_avail;
    std::vector<uint64_t> cov = init_cov;
    std::vector<int> sol;
    double total_cost = 0.0;
    int c_words = st.c_words;
    int r_words = st.r_words;

    while (true) {
        int target = -1;
        for (int cw = 0; cw < c_words; ++cw) {
            uint64_t rem = (~cov[cw]) & st.primary_mask[cw];
            if (rem) {
                target = (cw << 6) + ctz64(rem);
                break;
            }
        }
        if (target == -1) break;

        int best_r = -1;
        double best_score = 1e18;
        const uint64_t* col_ptr = &st.col_rows[target * r_words];

        for (int rw = 0; rw < r_words; ++rw) {
            uint64_t v = avail[rw] & col_ptr[rw];
            while (v) {
                int bit = ctz64(v);
                v &= (v - 1ULL);
                int r_idx = (rw << 6) + bit;

                int uncov_cnt = 0;
                const uint64_t* rc_ptr = &st.row_cols[r_idx * c_words];
                for (int k = 0; k < c_words; ++k) {
                    uncov_cnt += popcnt64(rc_ptr[k] & ~cov[k] & st.primary_mask[k]);
                }
                if (uncov_cnt <= 0) continue;

                double score;
                if (heuristic_id == 0) {
                    score = st.row_cost[r_idx] / (double)uncov_cnt;
                } else if (heuristic_id == 1) {
                    score = -(double)uncov_cnt;
                } else {
                    score = st.row_cost[r_idx];
                }

                if (best_r == -1 || score < best_score - 1e-12 || (std::abs(score - best_score) <= 1e-12 && r_idx < best_r)) {
                    best_score = score;
                    best_r = r_idx;
                }
            }
        }

        if (best_r == -1) return false;

        sol.push_back(best_r);
        total_cost += st.row_cost[best_r];
        if (total_cost >= 1e17) return false;

        const uint64_t* best_rc_ptr = &st.row_cols[best_r * c_words];
        for (int k = 0; k < c_words; ++k) {
            cov[k] |= best_rc_ptr[k];
        }

        if (st.cover_mode == 0) {
            const uint64_t* r_conf_ptr = &st.row_conf[best_r * r_words];
            for (int k = 0; k < r_words; ++k) {
                avail[k] &= ~r_conf_ptr[k];
            }
        } else {
            avail[best_r >> 6] &= ~(1ULL << (best_r & 63));
        }
    }

    for (int cw = 0; cw < c_words; ++cw) {
        if ((cov[cw] & st.primary_mask[cw]) != st.primary_mask[cw]) {
            return false;
        }
    }

    out_cost = total_cost;
    out_sol = std::move(sol);
    return true;
}

// v13.5: Multi-heuristic greedy (runs heuristics 0, 1, 2 and keeps cheapest)
bool greedy_warm_start_multi(
    EngineState& st,
    const std::vector<uint64_t>& init_avail,
    const std::vector<uint64_t>& init_cov,
    double& out_cost,
    std::vector<int>& out_sol
) {
    double best_cost = 1e18;
    std::vector<int> best_sol;
    bool found = false;

    for (int h = 0; h < 3; ++h) {
        double c = 0.0;
        std::vector<int> s;
        if (greedy_warm_start_with_heuristic(st, init_avail, init_cov, h, c, s)) {
            if (!found || c < best_cost - 1e-9) {
                best_cost = c;
                best_sol = std::move(s);
                found = true;
            }
        }
    }

    if (!found) return false;
    out_cost = best_cost;
    out_sol = std::move(best_sol);
    return true;
}

// v13.5: GRASP (Greedy Randomized Adaptive Search Procedure) warm-start
bool grasp_warm_start(
    EngineState& st,
    const std::vector<uint64_t>& init_avail,
    const std::vector<uint64_t>& init_cov,
    int iterations,
    uint64_t rng_seed,
    double& out_cost,
    std::vector<int>& out_sol
) {
    double best_cost = 1e18;
    std::vector<int> best_sol;
    bool found = false;

    uint64_t rng = rng_seed ? rng_seed : 0x9E3779B97F4A7C15ULL;
    auto next_rand = [&]() -> uint64_t {
        rng ^= rng << 13;
        rng ^= rng >> 7;
        rng ^= rng << 17;
        return rng;
    };

    int c_words = st.c_words;
    int r_words = st.r_words;
    std::vector<Cand> cands;
    cands.reserve(st.num_rows);

    for (int iter = 0; iter < iterations; ++iter) {
        std::vector<uint64_t> avail = init_avail;
        std::vector<uint64_t> cov = init_cov;
        std::vector<int> sol;
        double total_cost = 0.0;
        bool failed = false;

        while (true) {
            int target = -1;
            for (int cw = 0; cw < c_words; ++cw) {
                uint64_t rem = (~cov[cw]) & st.primary_mask[cw];
                if (rem) {
                    target = (cw << 6) + ctz64(rem);
                    break;
                }
            }
            if (target == -1) break;

            cands.clear();
            const uint64_t* col_ptr = &st.col_rows[target * r_words];
            for (int rw = 0; rw < r_words; ++rw) {
                uint64_t v = avail[rw] & col_ptr[rw];
                while (v) {
                    int bit = ctz64(v);
                    v &= (v - 1ULL);
                    int r_idx = (rw << 6) + bit;

                    int uncov_cnt = 0;
                    const uint64_t* rc_ptr = &st.row_cols[r_idx * c_words];
                    for (int k = 0; k < c_words; ++k) {
                        uncov_cnt += popcnt64(rc_ptr[k] & ~cov[k] & st.primary_mask[k]);
                    }
                    if (uncov_cnt <= 0) continue;

                    double score = st.row_cost[r_idx] / (double)uncov_cnt;
                    cands.push_back({score, r_idx});
                }
            }

            if (cands.empty()) {
                failed = true;
                break;
            }

            int k_short = std::min((int)cands.size(), 3);
            std::partial_sort(
                cands.begin(),
                cands.begin() + k_short,
                cands.end(),
                [](const Cand& a, const Cand& b) {
                    if (std::abs(a.key - b.key) > 1e-12) return a.key < b.key;
                    return a.r_idx < b.r_idx;
                }
            );

            int pick = (int)(next_rand() % (uint64_t)k_short);
            int chosen_r = cands[pick].r_idx;

            sol.push_back(chosen_r);
            total_cost += st.row_cost[chosen_r];
            if (total_cost >= 1e17) {
                failed = true;
                break;
            }

            const uint64_t* chosen_rc_ptr = &st.row_cols[chosen_r * c_words];
            for (int k = 0; k < c_words; ++k) {
                cov[k] |= chosen_rc_ptr[k];
            }

            if (st.cover_mode == 0) {
                const uint64_t* r_conf_ptr = &st.row_conf[chosen_r * r_words];
                for (int k = 0; k < r_words; ++k) {
                    avail[k] &= ~r_conf_ptr[k];
                }
            } else {
                avail[chosen_r >> 6] &= ~(1ULL << (chosen_r & 63));
            }
        }

        if (failed) continue;

        bool all_ok = true;
        for (int cw = 0; cw < c_words; ++cw) {
            if ((cov[cw] & st.primary_mask[cw]) != st.primary_mask[cw]) {
                all_ok = false;
                break;
            }
        }
        if (!all_ok) continue;

        if (!found || total_cost < best_cost - 1e-9) {
            best_cost = total_cost;
            best_sol = std::move(sol);
            found = true;
        }
    }

    if (!found) return false;
    out_cost = best_cost;
    out_sol = std::move(best_sol);
    return true;
}

// v13.7: Optimality certificate check using Dual-Ascent LB
bool optimality_gap_check(
    const EngineState& st,
    const std::vector<uint64_t>& init_avail,
    const std::vector<uint64_t>& init_cov,
    double greedy_cost,
    double gap_tolerance
) {
    double lb = compute_disjoint_lb(st, init_avail, init_cov);
    if (lb >= greedy_cost) return true;
    double gap = (greedy_cost - lb) / std::max(1e-9, greedy_cost);
    return (gap <= gap_tolerance);
}

struct ECFrame {
    int cur_len;
    double cur_cost;
    int cand_idx;
    int n_cands;
    bool expanded;
};

void search_cpp_iterative(EngineState& st, const uint64_t* avail_init, const uint64_t* cov_init) {
    int c_words = st.c_words;
    int r_words = st.r_words;
    int max_frames = st.num_cols + st.num_rows + 8;

    std::vector<ECFrame> stack(max_frames);
    std::vector<int> cur_sol(st.sol_stride);

    int sp = 0;
    stack[0] = {0, 0.0, 0, 0, false};
    std::memcpy(&st.avail_arena[0], avail_init, r_words * sizeof(uint64_t));
    std::memcpy(&st.cov_arena[0], cov_init, c_words * sizeof(uint64_t));

    while (sp >= 0) {
        if (atomic_load_int(st.abort_flag)) return;

        ECFrame& fr = stack[sp];
        uint64_t* avail = &st.avail_arena[sp * r_words];
        uint64_t* cov = &st.cov_arena[sp * c_words];
        Cand* cands = &st.cand_arena[sp * st.num_rows];

        if (!fr.expanded) {
            if (st.mode == 2 && fr.cur_cost >= atomic_load_double(st.shared_best_cost)) {
                sp--;
                continue;
            }

            int len = fr.cur_len;
            double cost = fr.cur_cost;
            if (!propagate_ec(st, avail, cov, cur_sol.data(), len, cost)) {
                sp--;
                continue;
            }
            fr.cur_len = len;
            fr.cur_cost = cost;
"""
_CPP_SOURCE += r"""
            bool all_cov = true;
            int best_c = -1;
            double best_score = 1e18;
            double rem_lb = 0.0;
            bool dead_end = false;

            for (int cw = 0; cw < c_words; ++cw) {
                uint64_t rem = (~cov[cw]) & st.primary_mask[cw];
                if (rem) all_cov = false;
                while (rem) {
                    int bit = ctz64(rem);
                    rem &= (rem - 1ULL);
                    int c_idx = (cw << 6) + bit;

                    int cnt = 0;
                    double dyn_min_uc = 1e18;
                    const uint64_t* col_ptr = &st.col_rows[c_idx * r_words];

                    for (int rw = 0; rw < r_words; ++rw) {
                        uint64_t v = avail[rw] & col_ptr[rw];
                        if (v) {
                            cnt += popcnt64(v);
                            if (st.mode == 2) {
                                while (v) {
                                    int rb = ctz64(v);
                                    v &= (v - 1ULL);
                                    int r_id = (rw << 6) + rb;
                                    double uc = st.row_unit_cost[r_id];
                                    if (st.cover_mode == 1) {
                                        int uncov_cnt = 0;
                                        const uint64_t* rc_ptr = &st.row_cols[r_id * c_words];
                                        for (int k = 0; k < c_words; ++k) {
                                            uncov_cnt += popcnt64(rc_ptr[k] & ~cov[k] & st.primary_mask[k]);
                                        }
                                        if (uncov_cnt > 0) uc = st.row_cost[r_id] / (double)uncov_cnt;
                                    }
                                    if (uc < dyn_min_uc) dyn_min_uc = uc;
                                }
                            }
                        }
                    }
                    if (cnt == 0) { dead_end = true; break; }
                    if (st.mode == 2) rem_lb += dyn_min_uc;

                    // v13.7.3 DOC: 0.001 -> small column-weight scaling for tie-breaking in fail-first strategy (strategy == 1).
                    double score = (st.strategy == 1) ? (cnt - st.col_w[c_idx] * 0.001) : (double)cnt;
                    if (score < best_score) {
                        best_score = score;
                        best_c = c_idx;
                    }
                }
                if (dead_end) break;
            }

            if (dead_end) {
                sp--;
                continue;
            }

            // v13.7.3 DOC: sp <= 3 -> use Dual-Ascent LB only at shallow depths 0..3 (deeper nodes incur too much cost).
            // st.nodes < 100000 -> switch to fast naive LB after 100K nodes to preserve search throughput.
            bool use_disjoint = (st.mode == 2) && !all_cov && (sp <= 3) && (st.nodes < 100000);
            if (use_disjoint) {
                double disjoint_lb = compute_disjoint_lb_ptr(st, avail, cov);
                if (disjoint_lb >= 1e17) {
                    sp--;
                    continue;
                }
                if (disjoint_lb > rem_lb) rem_lb = disjoint_lb;
            }

            if (st.mode == 2 && !all_cov && (fr.cur_cost + rem_lb) >= (atomic_load_double(st.shared_best_cost) - 1e-9)) {
                sp--;
                continue;
            }

            if (all_cov) {
                st.sol_count++;
                std::vector<int> full_sol;
                finalize_solution_rows(st, cov, cur_sol.data(), fr.cur_len, full_sol);
                int full_len = std::min((int)full_sol.size(), st.sol_stride);

                if (st.mode == 0) {
                    std::memcpy(st.best_sol.data(), full_sol.data(), full_len * sizeof(int));
                    st.best_sol_len = full_len;
                    st.local_best_cost = fr.cur_cost;
                    atomic_store_int(st.abort_flag, 1);
                } else if (st.mode == 1) {
                    if (st.sol_count <= st.max_solutions && st.all_sols_out) {
                        std::memcpy(st.all_sols_out + (st.sol_count - 1) * st.sol_stride, full_sol.data(), full_len * sizeof(int));
                        st.all_sol_lens[st.sol_count - 1] = full_len;
                    }
                    if (st.sol_count >= st.max_solutions) atomic_store_int(st.abort_flag, 1);
                } else if (st.mode == 2 && fr.cur_cost < atomic_load_double(st.shared_best_cost)) {
                    update_atomic_min(st.shared_best_cost, fr.cur_cost);
                    if (fr.cur_cost < st.local_best_cost) {
                        st.local_best_cost = fr.cur_cost;
                        std::memcpy(st.best_sol.data(), full_sol.data(), full_len * sizeof(int));
                        st.best_sol_len = full_len;
                    }
                }
                sp--;
                continue;
            }

            int n_cands = 0;
            const uint64_t* best_col_ptr = &st.col_rows[best_c * r_words];

            for (int rw = 0; rw < r_words; ++rw) {
                uint64_t v = avail[rw] & best_col_ptr[rw];
                while (v) {
                    int bit = ctz64(v);
                    v &= (v - 1ULL);
                    int r_idx = (rw << 6) + bit;
                    double key = 0.0;
                    if (st.mode == 2) {
                        if (st.cover_mode == 1) {
                            int uncov_cnt = 0;
                            const uint64_t* rc_ptr = &st.row_cols[r_idx * c_words];
                            for (int k = 0; k < c_words; ++k) {
                                uncov_cnt += popcnt64(rc_ptr[k] & ~cov[k] & st.primary_mask[k]);
                            }
                            if (uncov_cnt == 0) {
                                avail[r_idx >> 6] &= ~(1ULL << (r_idx & 63));
                                continue;
                            }
                            key = st.row_cost[r_idx] / (double)uncov_cnt;
                        } else {
                            key = st.row_unit_cost[r_idx];
                        }
                    } else if (st.strategy == 0) {
                        int imp = 0;
                        const uint64_t* r_conf_ptr = &st.row_conf[r_idx * r_words];
                        for (int k = 0; k < r_words; ++k) imp += popcnt64(avail[k] & r_conf_ptr[k]);
                        key = (st.cover_mode == 0) ? (imp * 10000.0 + st.row_static_w[r_idx]) : (-imp * 10000.0 + st.row_static_w[r_idx]);
                    } else {
                        key = st.row_static_w[r_idx];
                    }
                    cands[n_cands++] = {key, r_idx};
                }
            }
"""
_CPP_SOURCE += r"""
            if (st.cover_mode == 1 && st.mode == 2 && n_cands > 1) {
                int filtered = 0;
                for (int i = 0; i < n_cands; ++i) {
                    int ri = cands[i].r_idx;
                    const uint64_t* cols_i = &st.row_cols[ri * c_words];
                    double cost_i = st.row_cost[ri];
                    bool dominated = false;
                    for (int j = 0; j < n_cands; ++j) {
                        if (i == j) continue;
                        int rj = cands[j].r_idx;
                        double cost_j = st.row_cost[rj];
                        if (cost_i < cost_j - 1e-12) continue;
                        const uint64_t* cols_j = &st.row_cols[rj * c_words];
                        bool is_subset = true;
                        bool is_equal = true;
                        for (int k = 0; k < c_words; ++k) {
                            uint64_t eff_i = cols_i[k] & ~cov[k] & st.primary_mask[k];
                            uint64_t eff_j = cols_j[k] & ~cov[k] & st.primary_mask[k];
                            if ((eff_i & eff_j) != eff_i) { is_subset = false; break; }
                            if (eff_i != eff_j) is_equal = false;
                        }
                        if (is_subset) {
                            if (cost_i > cost_j + 1e-12 || !is_equal || ri > rj) {
                                dominated = true;
                                break;
                            }
                        }
                    }
                    if (!dominated) {
                        cands[filtered++] = cands[i];
                    } else {
                        avail[ri >> 6] &= ~(1ULL << (ri & 63));
                    }
                }
                n_cands = filtered;
            }

            std::sort(cands, cands + n_cands, [](const Cand& a, const Cand& b) { return a.key < b.key; });
            fr.n_cands = n_cands;
            fr.cand_idx = 0;
            fr.expanded = true;
        } else {
            if (st.cover_mode == 1 && fr.cand_idx > 0) {
                int prev_r = cands[fr.cand_idx - 1].r_idx;
                avail[prev_r >> 6] &= ~(1ULL << (prev_r & 63));
            }
        }

        bool pushed = false;
        while (fr.cand_idx < fr.n_cands) {
            if (atomic_load_int(st.abort_flag)) return;
            int r_idx = cands[fr.cand_idx++].r_idx;
            if (st.mode == 2 && (fr.cur_cost + st.row_cost[r_idx]) >= (atomic_load_double(st.shared_best_cost) - 1e-9)) {
                if (st.cover_mode == 1) avail[r_idx >> 6] &= ~(1ULL << (r_idx & 63));
                continue;
            }

            st.nodes++;
            uint64_t* nxt_avail = &st.avail_arena[(sp + 1) * r_words];
            uint64_t* nxt_cov = &st.cov_arena[(sp + 1) * c_words];
            const uint64_t* r_cols_ptr = &st.row_cols[r_idx * c_words];
            for (int k = 0; k < c_words; ++k) nxt_cov[k] = cov[k] | r_cols_ptr[k];

            if (st.cover_mode == 0) {
                const uint64_t* r_conf_ptr = &st.row_conf[r_idx * r_words];
                for (int k = 0; k < r_words; ++k) nxt_avail[k] = avail[k] & ~r_conf_ptr[k];
            } else {
                for (int k = 0; k < r_words; ++k) nxt_avail[k] = avail[k];
                nxt_avail[r_idx >> 6] &= ~(1ULL << (r_idx & 63));
            }

            cur_sol[fr.cur_len] = r_idx;
            stack[sp + 1] = {fr.cur_len + 1, fr.cur_cost + st.row_cost[r_idx], 0, 0, false};
            sp++;
            pushed = true;
            break;
        }

        if (!pushed) {
            sp--;
        }
    }
}

void run_cpp_solver(
    int num_cols, int num_rows, const int* flat_rows, const int* row_sizes,
    const double* row_costs, int mode, int cover_mode, int strategy, int max_solutions,
    volatile int* abort_flag, volatile double* shared_best_cost, SolveStats* out_stats,
    int* out_best_sol, int* out_best_len, int* out_all_sols, int* out_all_lens
) {
    if (num_cols <= 0 || num_rows <= 0) {
        out_stats->solved = 0; out_stats->solutions_count = 0;
        out_stats->nodes = 0; out_stats->best_cost = -1.0;
        *out_best_len = 0;
        return;
    }

    EngineState st;
    st.num_cols = num_cols; st.num_rows = num_rows; st.mode = mode;
    st.cover_mode = cover_mode; st.strategy = strategy; st.max_solutions = max_solutions;
    st.sol_stride = num_cols + num_rows;
    st.c_words = (num_cols + 63) >> 6; st.r_words = (num_rows + 63) >> 6;
    st.nodes = 0; st.conflicts = 0; st.sol_count = 0; st.best_sol_len = 0;
    st.local_best_cost = 1e18; st.all_sols_out = out_all_sols;
    st.all_sol_lens = out_all_lens; st.abort_flag = abort_flag;
    st.shared_best_cost = shared_best_cost;

    st.primary_mask.assign(st.c_words, ~0ULL);
    if (st.num_cols & 63) {
        st.primary_mask[st.c_words - 1] = (1ULL << (st.num_cols & 63)) - 1ULL;
    }
    st.dummy_row_for_col.assign(num_cols, -1);

    st.row_cols.assign(num_rows * st.c_words, 0ULL);
    st.col_rows.assign(num_cols * st.r_words, 0ULL);
    st.row_conf.assign(num_rows * st.r_words, 0ULL);
    st.row_cost.resize(num_rows); st.row_unit_cost.resize(num_rows);
    st.row_static_w.assign(num_rows, 0); st.col_w.assign(num_cols, 1.0);
    st.best_sol.resize(st.sol_stride); st.col_min_cost.assign(num_cols, 1e18);

    int max_depth = num_cols + num_rows + 12;
    st.avail_arena.resize((size_t)max_depth * st.r_words, 0ULL);
    st.cov_arena.resize((size_t)max_depth * st.c_words, 0ULL);
    st.cand_arena.resize((size_t)max_depth * num_rows);
    st.lb_slack.resize(num_rows);
    st.lb_uc.resize(num_cols);
    st.lb_row_uncov.resize(num_rows);
"""
_CPP_SOURCE += r"""
    std::vector<int> col_freq(num_cols, 0);
    std::vector<uint64_t> init_avail(st.r_words, 0ULL);
    for (int r = 0; r < num_rows; ++r) init_avail[r >> 6] |= (1ULL << (r & 63));

    int pos = 0;
    for (int r = 0; r < num_rows; ++r) {
        double rc = row_costs ? row_costs[r] : 1.0;
        st.row_cost[r] = rc;
        double avg_c_cost = rc / (double)std::max(1, row_sizes[r]);
        st.row_unit_cost[r] = avg_c_cost;
        int first_c = -1;
        for (int k = 0; k < row_sizes[r]; ++k) {
            int c = flat_rows[pos++];
            if (c < 0 || c >= num_cols) continue;
            if (first_c == -1) first_c = c;
            st.row_cols[r * st.c_words + (c >> 6)] |= (1ULL << (c & 63));
            st.col_rows[c * st.r_words + (r >> 6)] |= (1ULL << (r & 63));
            col_freq[c]++;
            if (avg_c_cost < st.col_min_cost[c]) st.col_min_cost[c] = avg_c_cost;
        }
        // v13.7.2 ASSUMPTION: dummy_row_for_col[c] = r only when r_size == 1,
        // i.e., r covers exactly column c and nothing else. If a row covers
        // exactly one column c, it is safe to treat c as "dummy" — r will be
        // added to the final solution automatically. The condition
        // `row_sizes[r] == 1` guarantees r is not shared with other columns.
        if (cover_mode == 0 && mode != 2 && row_sizes[r] == 1 && first_c >= 0 && st.dummy_row_for_col[first_c] == -1) {
            st.primary_mask[first_c >> 6] &= ~(1ULL << (first_c & 63));
            st.dummy_row_for_col[first_c] = r;
            init_avail[r >> 6] &= ~(1ULL << (r & 63));
        }
    }

    if (cover_mode == 1 && mode == 2) {
        for (int i = 0; i < num_rows; ++i) {
            if (row_sizes[i] == 0) {
                init_avail[i >> 6] &= ~(1ULL << (i & 63));
                continue;
            }
            const uint64_t* cols_i = &st.row_cols[i * st.c_words];
            for (int j = 0; j < num_rows; ++j) {
                if (i == j || row_sizes[j] < row_sizes[i]) continue;
                if (st.row_cost[i] < st.row_cost[j] - 1e-12) continue;
                const uint64_t* cols_j = &st.row_cols[j * st.c_words];
                bool is_sub = true;
                bool is_eq = (row_sizes[i] == row_sizes[j]);
                for (int k = 0; k < st.c_words; ++k) {
                    if ((cols_i[k] & cols_j[k]) != cols_i[k]) { is_sub = false; break; }
                    if (cols_i[k] != cols_j[k]) is_eq = false;
                }
                if (is_sub) {
                    if (st.row_cost[i] > st.row_cost[j] + 1e-12 || !is_eq || i > j) {
                        init_avail[i >> 6] &= ~(1ULL << (i & 63));
                        break;
                    }
                }
            }
        }
    }

    for (int c = 0; c < num_cols; ++c) {
        if (st.col_min_cost[c] > 1e17) st.col_min_cost[c] = 0.0;
    }

    pos = 0;
    for (int r = 0; r < num_rows; ++r) {
        int w = 0;
        for (int k = 0; k < row_sizes[r]; ++k) {
            int c = flat_rows[pos++];
            if (c < 0 || c >= num_cols) continue;
            w += col_freq[c];
            if (cover_mode == 0) {
                uint64_t* r_conf_ptr = &st.row_conf[r * st.r_words];
                const uint64_t* c_rows_ptr = &st.col_rows[c * st.r_words];
                for (int rw = 0; rw < st.r_words; ++rw) r_conf_ptr[rw] |= c_rows_ptr[rw];
            }
        }
        st.row_static_w[r] = w;
    }

    std::vector<uint64_t> init_cov(st.c_words, 0ULL);
    bool skip_search = false;

    // v13.5: Multi-Heuristic Greedy + GRASP warm-start (Mode 2 + Set Cover only)
    if (mode == 2 && cover_mode == 1) {
        bool all_positive = true;
        for (int r = 0; r < num_rows; ++r) {
            if (st.row_cost[r] < -1e-9) { all_positive = false; break; }
        }
        if (all_positive) {
            double ext_bound = atomic_load_double(shared_best_cost);
            if (ext_bound >= 1e17) {
                bool found = false;
                double g_cost = 0.0;
                std::vector<int> g_sol;

                if (greedy_warm_start_multi(st, init_avail, init_cov, g_cost, g_sol)) {
                    found = true;
                }

                if (num_cols >= 200) {
                    int grasp_iters = (num_cols >= 500) ? 20 : 10;
                    double grasp_cost = 0.0;
                    std::vector<int> grasp_sol;
                    uint64_t grasp_seed = 0x9E3779B97F4A7C15ULL
                                        ^ ((uint64_t)num_cols << 32)
                                        ^ (uint64_t)num_rows;
                    if (grasp_warm_start(st, init_avail, init_cov, grasp_iters, grasp_seed, grasp_cost, grasp_sol)) {
                        if (!found || grasp_cost < g_cost - 1e-9) {
                            found = true;
                            g_cost = grasp_cost;
                            g_sol = std::move(grasp_sol);
                        }
                    }
                }

                if (found) {
                    double lb = compute_disjoint_lb(st, init_avail, init_cov);
                    int g_len = std::min((int)g_sol.size(), st.sol_stride);

                    // v13.7.3 DOC: 1.5 -> greedy acceptance margin. Accept greedy as pruning bound
                    // only if greedy_cost <= 1.5 * LB; otherwise keep bound loose (1e18).
                    if (g_cost > 1.5 * std::max(1e-9, lb)) {
                        st.local_best_cost = g_cost;
                        std::memcpy(st.best_sol.data(), g_sol.data(), g_len * sizeof(int));
                        st.best_sol_len = g_len;
                    } else {
                        st.local_best_cost = g_cost;
                        std::memcpy(st.best_sol.data(), g_sol.data(), g_len * sizeof(int));
                        st.best_sol_len = g_len;
                        update_atomic_min(shared_best_cost, g_cost);

                        // v13.7.3 DOC: 0.01 -> 1% gap tolerance for optimality certificate short-circuit.
                        if (optimality_gap_check(st, init_avail, init_cov, g_cost, 0.01)) {
                            st.sol_count = 1;
                            atomic_store_int(abort_flag, 1);
                            skip_search = true;
                        }
                    }
                }
            } else if (num_cols >= 200) {
                int grasp_iters = (num_cols >= 500) ? 20 : 10;
                double grasp_cost = 0.0;
                std::vector<int> grasp_sol;
                uint64_t grasp_seed = 0x9E3779B97F4A7C15ULL
                                    ^ ((uint64_t)num_cols << 32)
                                    ^ (uint64_t)num_rows;
                if (grasp_warm_start(st, init_avail, init_cov, grasp_iters, grasp_seed, grasp_cost, grasp_sol)) {
                    if (grasp_cost < atomic_load_double(shared_best_cost) - 1e-9) {
                        int g_len = std::min((int)grasp_sol.size(), st.sol_stride);
                        st.local_best_cost = grasp_cost;
                        std::memcpy(st.best_sol.data(), grasp_sol.data(), g_len * sizeof(int));
                        st.best_sol_len = g_len;
                        update_atomic_min(shared_best_cost, grasp_cost);

                        // v13.7.3 DOC: 0.01 -> 1% gap tolerance for optimality certificate short-circuit.
                        if (optimality_gap_check(st, init_avail, init_cov, grasp_cost, 0.01)) {
                            st.sol_count = 1;
                            atomic_store_int(abort_flag, 1);
                            skip_search = true;
                        }
                    }
                }
            }
        }
    }

    // v13.7: Reduced-Cost Fixing at root (once per solve)
    if (mode == 2 && cover_mode == 1 && !skip_search) {
        double incumbent = atomic_load_double(shared_best_cost);
        if (incumbent < 1e17) {
            reduced_cost_fixing(st, init_avail, init_cov, incumbent);
        }
    }

    // v13.4: Mode 0 fast-path (Set Cover only)
    if (mode == 0 && cover_mode == 1) {
        bool all_positive = true;
        for (int r = 0; r < num_rows; ++r) {
            if (st.row_cost[r] < -1e-9) { all_positive = false; break; }
        }
        if (all_positive) {
            double g_cost = 0.0;
            std::vector<int> g_sol;
            if (greedy_warm_start(st, init_avail, init_cov, g_cost, g_sol)) {
                int g_len = std::min((int)g_sol.size(), st.sol_stride);
                st.sol_count = 1;
                st.local_best_cost = g_cost;
                std::memcpy(st.best_sol.data(), g_sol.data(), g_len * sizeof(int));
                st.best_sol_len = g_len;
                skip_search = true;
            }
        }
    }

    if (!skip_search && !atomic_load_int(abort_flag)) {
        search_cpp_iterative(st, init_avail.data(), init_cov.data());
    }

    // v13.4: Timeout-safe return using Greedy/GRASP solution if search found none
    if (st.sol_count == 0 && st.best_sol_len > 0 && st.local_best_cost < 1e17) {
        st.sol_count = 1;
    }

    out_stats->solved = (st.sol_count > 0) ? 1 : 0;
    out_stats->solutions_count = st.sol_count;
    out_stats->nodes = st.nodes;
    out_stats->best_cost = (st.sol_count > 0) ? st.local_best_cost : -1.0;
    *out_best_len = st.best_sol_len;
    if (st.sol_count > 0 && st.best_sol_len > 0) {
        std::memcpy(out_best_sol, st.best_sol.data(), st.best_sol_len * sizeof(int));
    }
}
"""

_CPP_SOURCE += r"""
struct BoxRect { int r0, c0, h, w, clues; };

void compute_spatial_weights_cpp(int N, const int* grid, std::vector<int>& weights) {
    int B = (int)std::round(std::sqrt((double)N));
    if (N < 1 || N > 64 || B * B != N) return;
    int half = N / 2;
    int b_half = std::max(1, B / 2);
    weights.assign(N * N, 0);
    int rank = 0;

    auto count_clues = [&](int r0, int c0, int h, int w) -> int {
        int cnt = 0;
        int r_end = std::min(r0 + h, N), c_end = std::min(c0 + w, N);
        for (int r = r0; r < r_end; ++r)
            for (int c = c0; c < c_end; ++c)
                if (grid[r * N + c] != 0) cnt++;
        return cnt;
    };

    auto add_box = [&](int r0, int c0, int h, int w) {
        int r_end = std::min(r0 + h, N), c_end = std::min(c0 + w, N);
        for (int r = r0; r < r_end; ++r)
            for (int c = c0; c < c_end; ++c) {
                int idx = r * N + c;
                if (weights[idx] == 0) weights[idx] = ++rank;
            }
    };

    int p_size = b_half, b_size = std::max(1, B - 1), e_off = half - b_half / 2;
    std::vector<BoxRect> purple = {{half - p_size / 2, half - p_size / 2, p_size, p_size, 0}};
    std::vector<BoxRect> blue = {
        {std::max(0, half - b_size + 1), half - 1, b_size, b_size, 0},
        {std::max(0, half - b_size + 1), std::max(0, half - b_size + 1), b_size, b_size, 0},
        {half - 1, std::max(0, half - b_size + 1), b_size, b_size, 0},
        {half - 1, half - 1, b_size, b_size, 0}
    };
    std::vector<BoxRect> red = {{0, N - b_half, b_half, b_half, 0}, {0, 0, b_half, b_half, 0}, {N - b_half, 0, b_half, b_half, 0}, {N - b_half, N - b_half, b_half, b_half, 0}};
    std::vector<BoxRect> cyan = {{0, N - B, B, B, 0}, {0, 0, B, B, 0}, {N - B, 0, B, B, 0}, {N - B, N - B, B, B, 0}};
    std::vector<BoxRect> yellow = {{e_off, N - b_half, b_half, b_half, 0}, {0, e_off, b_half, b_half, 0}, {e_off, 0, b_half, b_half, 0}, {N - b_half, e_off, b_half, b_half, 0}};
    std::vector<BoxRect> brown = {{e_off, N - B, b_half, b_half, 0}, {b_half, e_off, b_half, b_half, 0}, {e_off, b_half, b_half, b_half, 0}, {N - B, e_off, b_half, b_half, 0}};

    auto sort_boxes = [&](std::vector<BoxRect>& list) {
        for (auto& b : list) b.clues = count_clues(b.r0, b.c0, b.h, b.w);
        std::stable_sort(list.begin(), list.end(), [](const BoxRect& a, const BoxRect& b) { return a.clues > b.clues; });
    };
    sort_boxes(blue); sort_boxes(red); sort_boxes(cyan); sort_boxes(yellow); sort_boxes(brown);

    int c_r0 = std::max(0, half - (B + b_half) / 2);
    double d_center = (double)count_clues(c_r0, c_r0, B + b_half, B + b_half) / (double)((B + b_half) * (B + b_half));
    int c_sum = 0; for (auto& b : cyan) c_sum += b.clues;
    double d_corners = (double)c_sum / (4.0 * B * B);
    int y_sum = 0; for (auto& b : yellow) y_sum += b.clues; for (auto& b : brown) y_sum += b.clues;
    double d_edges = (double)y_sum / (8.0 * b_half * b_half);

    struct Zone { double density; int id; };
    Zone zones[3] = {{d_center, 0}, {d_corners, 1}, {d_edges, 2}};
    std::stable_sort(zones, zones + 3, [](const Zone& a, const Zone& b) { return a.density > b.density; });

    for (int z = 0; z < 3; ++z) {
        if (zones[z].id == 0) { for (auto& b : blue) add_box(b.r0, b.c0, b.h, b.w); for (auto& b : purple) add_box(b.r0, b.c0, b.h, b.w); }
        else if (zones[z].id == 1) { for (auto& b : red) add_box(b.r0, b.c0, b.h, b.w); for (auto& b : cyan) add_box(b.r0, b.c0, b.h, b.w); }
        else { for (auto& b : yellow) add_box(b.r0, b.c0, b.h, b.w); for (auto& b : brown) add_box(b.r0, b.c0, b.h, b.w); }
    }

    std::vector<BoxRect> rem;
    for (int r = 0; r < N; r += b_half)
        for (int c = 0; c < N; c += b_half)
            rem.push_back({r, c, b_half, b_half, count_clues(r, c, b_half, b_half)});
    std::stable_sort(rem.begin(), rem.end(), [](const BoxRect& a, const BoxRect& b) { return a.clues > b.clues; });
    for (auto& b : rem) add_box(b.r0, b.c0, b.h, b.w);
}
"""
_CPP_SOURCE += r"""
struct TrailEntry {
    int idx;
    uint64_t old_val;
};

struct SudokuCppState {
    int N, B, SIZE, mode, max_solutions, threshold, restart_count;
    uint64_t ALL_MASK, rng_state;
    bool use_naked_pairs;
    long long nodes, conflicts, restart_limit;
    bool hit_restart;
    int sol_count;
    std::vector<uint64_t> board;
    std::vector<int> spatial_w;
    std::vector<std::vector<int>> units;
    std::vector<int> cell_u0, cell_u1, cell_u2;
    std::vector<std::vector<int>> peers;
    std::vector<double> unit_w;
    std::vector<TrailEntry> trail;
    uint64_t dirty_units[4] = {0ULL, 0ULL, 0ULL, 0ULL};
    int* out_sols;
    volatile int* abort_flag;

    // v13.6.1: Diagonal / Sudoku X variant support
    int variant = 0;
    std::vector<uint8_t> cell_u3;

    // v13.6.2: propagate counter for advanced techniques throttling
    int propagate_counter = 0;
    int s2_s4_s5_interval = 50;

    inline uint64_t next_rand() {
        uint64_t x = rng_state;
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        return rng_state = x;
    }
};

inline long long luby_seq(int i) {
    int k = 1;
    while ((1LL << k) - 1 < i) k++;
    if ((1LL << k) - 1 == i) return 1LL << (k - 1);
    return luby_seq(i - ((1LL << (k - 1)) - 1));
}

inline void mark_cell_dirty(SudokuCppState& st, int cell_idx) {
    int u0 = st.cell_u0[cell_idx];
    int u1 = st.cell_u1[cell_idx];
    int u2 = st.cell_u2[cell_idx];
    st.dirty_units[u0 >> 6] |= (1ULL << (u0 & 63));
    st.dirty_units[u1 >> 6] |= (1ULL << (u1 & 63));
    st.dirty_units[u2 >> 6] |= (1ULL << (u2 & 63));
    if (st.variant == 1) {
        int u3 = st.cell_u3[cell_idx];
        if (u3 & 1) {
            int di = 3 * st.N;
            st.dirty_units[di >> 6] |= (1ULL << (di & 63));
        }
        if (u3 & 2) {
            int di = 3 * st.N + 1;
            st.dirty_units[di >> 6] |= (1ULL << (di & 63));
        }
    }
}

inline void sdk_undo(SudokuCppState& st, size_t saved_len) {
    while (st.trail.size() > saved_len) {
        TrailEntry e = st.trail.back();
        st.trail.pop_back();
        st.board[e.idx] = e.old_val;
    }
}

inline void sdk_record_fail(SudokuCppState& st, int cell_idx) {
    st.conflicts++;
    st.unit_w[st.cell_u0[cell_idx]] += 1.0;
    st.unit_w[st.cell_u1[cell_idx]] += 1.0;
    st.unit_w[st.cell_u2[cell_idx]] += 1.0;
    if (st.variant == 1) {
        int u3 = st.cell_u3[cell_idx];
        if (u3 & 1) st.unit_w[3 * st.N] += 1.0;
        if (u3 & 2) st.unit_w[3 * st.N + 1] += 1.0;
    }
    // v13.7.3 DOC: 255 -> Sudoku unit weight decay period (every 256 conflicts).
    if ((st.conflicts & 255) == 0) {
        // v13.7.3 DOC: 0.92 -> 8% decay toward baseline 1.0 to keep unit weights bounded.
        for (double& w : st.unit_w) w = 1.0 + (w - 1.0) * 0.92;
    }
    if (st.conflicts >= st.restart_limit) {
        st.hit_restart = true;
    }
}

bool sdk_elim(SudokuCppState& st, int i, uint64_t bit) {
    uint64_t cur = st.board[i];
    if (!(cur & bit)) return true;
    st.trail.push_back({i, cur});
    uint64_t rem = cur & ~bit;
    st.board[i] = rem;
    mark_cell_dirty(st, i);
    if (rem == 0ULL) {
        sdk_record_fail(st, i);
        return false;
    }
    if ((rem & (rem - 1ULL)) == 0ULL) {
        st.nodes++;
        for (int p : st.peers[i]) {
            if (!sdk_elim(st, p, rem)) return false;
        }
    }
    return true;
}

bool sdk_assign(SudokuCppState& st, int i, uint64_t bit) {
    uint64_t cur = st.board[i];
    if (cur == bit) return true;
    if (!(cur & bit)) {
        sdk_record_fail(st, i);
        return false;
    }
    st.trail.push_back({i, cur});
    st.board[i] = bit;
    mark_cell_dirty(st, i);
    st.nodes++;
    for (int p : st.peers[i]) {
        if (!sdk_elim(st, p, bit)) return false;
    }
    return true;
}

bool sdk_propagate(SudokuCppState& st) {
    st.propagate_counter++;
    bool allow_s2_s4_s5 = (st.N == 9) && (((st.propagate_counter - 1) % st.s2_s4_s5_interval) == 0);

    bool ch = true;
    while (ch) {
        if (atomic_load_int(st.abort_flag) || st.hit_restart) return false;
        ch = false;

        int n_w = (st.variant == 1) ? 4 : 3;
        for (int w = 0; w < n_w; ++w) {
            uint64_t mask = st.dirty_units[w];
            if (!mask) continue;
            st.dirty_units[w] = 0ULL;

            while (mask) {
                int bit = ctz64(mask);
                mask &= (mask - 1ULL);
                int u_idx = (w << 6) + bit;
                const auto& u = st.units[u_idx];

                uint64_t once = 0ULL, more = 0ULL;
                for (int i : u) {
                    uint64_t m = st.board[i];
                    more |= (once & m);
                    once |= m;
                }
                if ((once | more) != st.ALL_MASK) {
                    st.conflicts++;
                    st.unit_w[u_idx] += 1.0;
                    if (st.conflicts >= st.restart_limit) st.hit_restart = true;
                    return false;
                }
                uint64_t uniq = once & ~more;
                if (uniq) {
                    for (int i : u) {
                        uint64_t hit = st.board[i] & uniq;
                        if (hit && st.board[i] != hit) {
                            if ((hit & (hit - 1ULL)) != 0ULL || !sdk_assign(st, i, hit)) {
                                return false;
                            }
                            ch = true;
                        }
                    }
                }
            }
        }

        if (!ch && st.use_naked_pairs) {
            for (const auto& u : st.units) {
                int n_u = (int)u.size();
                for (int a = 0; a < n_u; ++a) {
                    uint64_t m1 = st.board[u[a]];
                    if ((m1 & (m1 - 1ULL)) != 0ULL && popcnt64(m1) == 2) {
                        for (int b = a + 1; b < n_u; ++b) {
                            if (st.board[u[b]] == m1) {
                                uint64_t b1 = m1 & -m1;
                                uint64_t b2 = m1 ^ b1;
                                for (int c = 0; c < n_u; ++c) {
                                    if (c != a && c != b) {
                                        int idx = u[c];
                                        if (st.board[idx] & m1) {
                                            if ((st.board[idx] & b1) && !sdk_elim(st, idx, b1)) return false;
                                            if ((st.board[idx] & b2) && !sdk_elim(st, idx, b2)) return false;
                                            ch = true;
                                        }
                                    }
                                }
                                if (ch) break;
                            }
                        }
                    }
                    if (ch) break;
                }
                if (ch) break;
            }
        }

        if (!ch && allow_s2_s4_s5) {
            for (const auto& u : st.units) {
                int n_u = (int)u.size();
                for (int v1 = 0; v1 < 9; ++v1) {
                    for (int v2 = v1 + 1; v2 < 9; ++v2) {
                        uint64_t mask = (1ULL << v1) | (1ULL << v2);
                        int count = 0;
                        int last_i1 = -1, last_i2 = -1;
                        for (int a = 0; a < n_u; ++a) {
                            int cell = u[a];
                            uint64_t b = st.board[cell];
                            if ((b & (b - 1ULL)) != 0ULL && (b & mask)) {
                                count++;
                                if (count == 1) last_i1 = cell;
                                else if (count == 2) last_i2 = cell;
                                else break;
                            }
                        }
                        if (count == 2 && last_i1 != -1 && last_i2 != -1) {
                            uint64_t b1 = st.board[last_i1];
                            uint64_t b2 = st.board[last_i2];
                            if ((b1 & mask) == mask && (b2 & mask) == mask) {
                                uint64_t extra1 = b1 & ~mask;
                                uint64_t extra2 = b2 & ~mask;
                                if (extra1) {
                                    if (!sdk_elim(st, last_i1, extra1)) return false;
                                    ch = true;
                                }
                                if (extra2) {
                                    if (!sdk_elim(st, last_i2, extra2)) return false;
                                    ch = true;
                                }
                            }
                        }
                        if (ch) break;
                    }
                    if (ch) break;
                }
                if (ch) break;
            }
        }

        if (!ch && allow_s2_s4_s5) {
            for (int br = 0; br < 3; ++br) {
                for (int bc = 0; bc < 3; ++bc) {
                    int box_u_idx = 18 + br * 3 + bc;
                    const auto& box = st.units[box_u_idx];
                    for (int v = 0; v < 9; ++v) {
                        uint64_t vbit = 1ULL << v;
                        int only_row = -1, only_col = -1;
                        bool same_row = true, same_col = true;
                        bool any_found = false;
                        for (int cell : box) {
                            if (st.board[cell] & vbit) {
                                any_found = true;
                                int r = st.cell_u0[cell];
                                int c = st.cell_u1[cell];
                                if (only_row == -1) only_row = r;
                                else if (only_row != r) same_row = false;
                                if (only_col == -1) only_col = c;
                                else if (only_col != c) same_col = false;
                            }
                        }
                        if (!any_found) continue;

                        if (same_row && only_row != -1) {
                            const auto& row_unit = st.units[only_row];
                            for (int cell : row_unit) {
                                int cell_box = st.cell_u2[cell] - 18;
                                if (cell_box != br * 3 + bc) {
                                    if (st.board[cell] & vbit) {
                                        if (!sdk_elim(st, cell, vbit)) return false;
                                        ch = true;
                                    }
                                }
                            }
                        }
                        if (same_col && only_col != -1) {
                            const auto& col_unit = st.units[only_col];
                            for (int cell : col_unit) {
                                int cell_box = st.cell_u2[cell] - 18;
                                if (cell_box != br * 3 + bc) {
                                    if (st.board[cell] & vbit) {
                                        if (!sdk_elim(st, cell, vbit)) return false;
                                        ch = true;
                                    }
                                }
                            }
                        }
                        if (ch) break;
                    }
                    if (ch) break;
                }
                if (ch) break;
            }
        }

        if (!ch && allow_s2_s4_s5) {
            for (int r = 0; r < 9; ++r) {
                const auto& row_unit = st.units[r];
                for (int v = 0; v < 9; ++v) {
                    uint64_t vbit = 1ULL << v;
                    int only_box = -1;
                    bool same_box = true, any_found = false;
                    for (int cell : row_unit) {
                        if (st.board[cell] & vbit) {
                            any_found = true;
                            int b = st.cell_u2[cell];
                            if (only_box == -1) only_box = b;
                            else if (only_box != b) same_box = false;
                        }
                    }
                    if (any_found && same_box && only_box != -1) {
                        const auto& box_unit = st.units[only_box];
                        for (int cell : box_unit) {
                            if (st.cell_u0[cell] != r) {
                                if (st.board[cell] & vbit) {
                                    if (!sdk_elim(st, cell, vbit)) return false;
                                    ch = true;
                                }
                            }
                        }
                    }
                    if (ch) break;
                }
                if (ch) break;
            }
            if (!ch) {
                for (int c = 0; c < 9; ++c) {
                    const auto& col_unit = st.units[9 + c];
                    for (int v = 0; v < 9; ++v) {
                        uint64_t vbit = 1ULL << v;
                        int only_box = -1;
                        bool same_box = true, any_found = false;
                        for (int cell : col_unit) {
                            if (st.board[cell] & vbit) {
                                any_found = true;
                                int b = st.cell_u2[cell];
                                if (only_box == -1) only_box = b;
                                else if (only_box != b) same_box = false;
                            }
                        }
                        if (any_found && same_box && only_box != -1) {
                            const auto& box_unit = st.units[only_box];
                            for (int cell : box_unit) {
                                if (st.cell_u1[cell] != 9 + c) {
                                    if (st.board[cell] & vbit) {
                                        if (!sdk_elim(st, cell, vbit)) return false;
                                        ch = true;
                                    }
                                }
                            }
                        }
                        if (ch) break;
                    }
                    if (ch) break;
                }
            }
        }
    }
    return true;
}
"""
_CPP_SOURCE += r"""
struct SdkCand {
    int impact;
    uint64_t bit;
};

struct SdkFrame {
    int best_i;
    size_t trail_mark;
    int cand_idx;
    int n_cands;
    SdkCand cands[64];
    bool expanded;
};

void sdk_search_iterative(SudokuCppState& st) {
    std::vector<SdkFrame> stack(st.SIZE + 4);
    int sp = 0;
    stack[0].expanded = false;

    bool use_wdeg_base = (st.N == 9);
    bool use_jitter = (st.restart_count > 0);

    while (sp >= 0) {
        if (atomic_load_int(st.abort_flag) || st.hit_restart) return;

        SdkFrame& fr = stack[sp];
        if (!fr.expanded) {
            if (!sdk_propagate(st)) {
                sp--;
                continue;
            }

            int best_i = -1;
            double best_primary = 1e18;
            int best_secondary = 1000000000;
            bool use_wdeg = use_wdeg_base ? (st.conflicts >= 1) : (st.conflicts >= st.threshold);

            for (int i = 0; i < st.SIZE; ++i) {
                uint64_t m = st.board[i];
                if (m & (m - 1ULL)) {
                    int cnt = popcnt64(m);
                    // v13.7.3 DOC: 1023 -> 10-bit random jitter range (0..1023) used on Luby restarts.
                    int sp_w = use_jitter ? (int)(st.next_rand() & 1023ULL) : st.spatial_w[i];
                    double wsum = st.unit_w[st.cell_u0[i]] + st.unit_w[st.cell_u1[i]] + st.unit_w[st.cell_u2[i]];
                    if (st.variant == 1) {
                        int u3 = st.cell_u3[i];
                        if (u3 & 1) wsum += st.unit_w[3 * st.N];
                        if (u3 & 2) wsum += st.unit_w[3 * st.N + 1];
                    }
                    double pri = use_wdeg ? ((double)cnt / wsum) : (double)cnt;
                    if (pri < best_primary - 1e-12 || (std::abs(pri - best_primary) <= 1e-12 && sp_w < best_secondary)) {
                        best_primary = pri;
                        best_secondary = sp_w;
                        best_i = i;
                    }
                }
            }

            if (best_i == -1) {
                if (st.sol_count < st.max_solutions && st.out_sols) {
                    int offset = st.sol_count * st.SIZE;
                    for (int i = 0; i < st.SIZE; ++i) {
                        st.out_sols[offset + i] = ctz64(st.board[i]) + 1;
                    }
                }
                st.sol_count++;
                if (st.mode == 0 || st.sol_count >= st.max_solutions) {
                    atomic_store_int(st.abort_flag, 1);
                    return;
                }
                sp--;
                continue;
            }

            fr.best_i = best_i;
            fr.n_cands = 0;
            fr.cand_idx = 0;
            uint64_t mask = st.board[best_i];
            const auto& cell_peers = st.peers[best_i];

            while (mask) {
                uint64_t bit = mask & -mask;
                mask ^= bit;
                int imp = 0;
                for (int p : cell_peers) {
                    if (st.board[p] & bit) imp++;
                }
                int sc = use_jitter ? (imp * 8 + (int)(st.next_rand() & 7ULL)) : imp;
                fr.cands[fr.n_cands++] = {sc, bit};
            }

            std::sort(fr.cands, fr.cands + fr.n_cands, [](const SdkCand& a, const SdkCand& b) {
                return a.impact < b.impact;
            });
            fr.expanded = true;
        } else {
            sdk_undo(st, fr.trail_mark);
        }

        bool pushed = false;
        while (fr.cand_idx < fr.n_cands) {
            if (atomic_load_int(st.abort_flag) || st.hit_restart) return;
            uint64_t bit = fr.cands[fr.cand_idx++].bit;
            fr.trail_mark = st.trail.size();
            std::memset(st.dirty_units, 0, sizeof(st.dirty_units));

            if (sdk_assign(st, fr.best_i, bit)) {
                stack[sp + 1].expanded = false;
                sp++;
                pushed = true;
                break;
            }
            sdk_undo(st, fr.trail_mark);
        }

        if (!pushed) {
            sp--;
        }
    }
}

void _run_cpp_sudoku_impl(
    int variant,
    int N, const int* raw_grid, const int* spatial_weights_in,
    int mode, int max_solutions, int threshold,
    volatile int* abort_flag, SolveStats* out_stats, int* out_sols
) {
    int B = (int)std::round(std::sqrt((double)N));
    if (N < 1 || N > 64 || B * B != N) {
        out_stats->solved = 0; out_stats->solutions_count = 0;
        out_stats->nodes = 0; out_stats->best_cost = 0.0;
        return;
    }

    SudokuCppState st;
    st.N = N; st.B = B; st.SIZE = N * N; st.mode = mode;
    st.max_solutions = max_solutions; st.threshold = threshold;
    st.restart_count = 0;
    st.variant = variant;

    uint64_t thread_hash = (uint64_t)std::hash<std::thread::id>{}(
        std::this_thread::get_id()
    );
    st.rng_state = 0x9E3779B97F4A7C15ULL
                 ^ (uint64_t)threshold
                 ^ thread_hash;
    if (st.rng_state == 0ULL) st.rng_state = 0x9E3779B97F4A7C15ULL;

    st.ALL_MASK = (N == 64) ? ~0ULL : ((1ULL << N) - 1ULL);
    st.use_naked_pairs = (N >= 9 && N <= 25);
    st.propagate_counter = 0;
    st.s2_s4_s5_interval = 50;

    st.nodes = 0; st.conflicts = 0; st.sol_count = 0;
    st.out_sols = out_sols; st.abort_flag = abort_flag;

    if (spatial_weights_in != nullptr) {
        st.spatial_w.assign(spatial_weights_in, spatial_weights_in + st.SIZE);
    } else {
        compute_spatial_weights_cpp(N, raw_grid, st.spatial_w);
    }

    int base_units = 3 * N;
    int total_units = base_units + ((variant == 1) ? 2 : 0);
    st.units.resize(total_units);
    st.cell_u0.resize(st.SIZE); st.cell_u1.resize(st.SIZE); st.cell_u2.resize(st.SIZE);
    st.peers.resize(st.SIZE);

    for (int r = 0; r < N; ++r)
        for (int c = 0; c < N; ++c) st.units[r].push_back(r * N + c);
    for (int c = 0; c < N; ++c)
        for (int r = 0; r < N; ++r) st.units[N + c].push_back(r * N + c);
    for (int br = 0; br < st.B; ++br) {
        for (int bc = 0; bc < st.B; ++bc) {
            int u_idx = 2 * N + br * st.B + bc;
            for (int dr = 0; dr < st.B; ++dr)
                for (int dc = 0; dc < st.B; ++dc)
                    st.units[u_idx].push_back((br * st.B + dr) * N + (bc * st.B + dc));
        }
    }

    if (variant == 1) {
        for (int i = 0; i < N; ++i) st.units[base_units].push_back(i * N + i);
        for (int i = 0; i < N; ++i) st.units[base_units + 1].push_back(i * N + (N - 1 - i));
    }
    st.unit_w.assign(total_units, 1.0);

    st.cell_u3.assign(st.SIZE, 0);
    if (variant == 1) {
        for (int i = 0; i < N; ++i) st.cell_u3[i * N + i] |= 1;
        for (int i = 0; i < N; ++i) st.cell_u3[i * N + (N - 1 - i)] |= 2;
    }

    for (int i = 0; i < st.SIZE; ++i) {
        int r = i / N, c = i % N;
        int br = r / st.B, bc = c / st.B;
        st.cell_u0[i] = r; st.cell_u1[i] = N + c; st.cell_u2[i] = 2 * N + br * st.B + bc;

        std::vector<int> p;
        for (int k = 0; k < N; ++k) {
            if (r * N + k != i) p.push_back(r * N + k);
            if (k * N + c != i) p.push_back(k * N + c);
        }
        for (int dr = 0; dr < st.B; ++dr) {
            for (int dc = 0; dc < st.B; ++dc) {
                int idx = (br * st.B + dr) * N + (bc * st.B + dc);
                if (idx != i) p.push_back(idx);
            }
        }
        if (variant == 1) {
            if (st.cell_u3[i] & 1) {
                for (int k = 0; k < N; ++k) {
                    int idx = k * N + k;
                    if (idx != i) p.push_back(idx);
                }
            }
            if (st.cell_u3[i] & 2) {
                for (int k = 0; k < N; ++k) {
                    int idx = k * N + (N - 1 - k);
                    if (idx != i) p.push_back(idx);
                }
            }
        }
        std::sort(p.begin(), p.end());
        p.erase(std::unique(p.begin(), p.end()), p.end());
        st.peers[i] = std::move(p);
    }

    int restart_idx = 1;
    long long base_unit = (N == 16 || N == 25 || N == 36) ? 5000LL : ((N >= 64) ? 50000LL : 1000000000LL);

    while (!atomic_load_int(st.abort_flag)) {
        st.board.assign(st.SIZE, st.ALL_MASK);
        st.trail.clear();
        std::memset(st.dirty_units, 0, sizeof(st.dirty_units));
        for (int u = 0; u < total_units; ++u) st.dirty_units[u >> 6] |= (1ULL << (u & 63));

        st.hit_restart = false;
        st.restart_limit = st.conflicts + luby_seq(restart_idx) * base_unit;

        bool valid_init = true;
        for (int i = 0; i < st.SIZE; ++i) {
            int val = raw_grid[i];
            if (val < 0 || val > N) { valid_init = false; break; }
            if (val != 0) {
                if (!sdk_assign(st, i, 1ULL << (val - 1))) { valid_init = false; break; }
            }
        }

        if (!valid_init) break;
        sdk_search_iterative(st);
        if (!st.hit_restart || mode != 0) break;

        for (double& w : st.unit_w) w = 1.0 + (w - 1.0) * 0.85;
        st.restart_count++;
        restart_idx++;
    }

    out_stats->solved = (st.sol_count > 0) ? 1 : 0;
    out_stats->solutions_count = st.sol_count;
    out_stats->nodes = st.nodes;
    out_stats->best_cost = 0.0;
}

void run_cpp_sudoku(
    int N, const int* raw_grid, const int* spatial_weights_in,
    int mode, int max_solutions, int threshold,
    volatile int* abort_flag, SolveStats* out_stats, int* out_sols
) {
    _run_cpp_sudoku_impl(0, N, raw_grid, spatial_weights_in, mode,
                         max_solutions, threshold, abort_flag, out_stats, out_sols);
}

void run_cpp_sudoku_variant(
    int N, const int* raw_grid, const int* spatial_weights_in,
    int mode, int max_solutions, int threshold, int variant,
    volatile int* abort_flag, SolveStats* out_stats, int* out_sols
) {
    _run_cpp_sudoku_impl(variant, N, raw_grid, spatial_weights_in, mode,
                         max_solutions, threshold, abort_flag, out_stats, out_sols);
}

void run_cpp_sudoku_batch(
    int N, int num_puzzles, const int* batch_grids, int threshold,
    int num_threads, volatile int* global_abort_flag,
    int* out_solved_count, long long* out_total_nodes, int* out_batch_sols
) {
    int B = (int)std::round(std::sqrt((double)N));
    if (N < 1 || N > 64 || B * B != N || num_puzzles <= 0) {
        *out_solved_count = 0; *out_total_nodes = 0;
        return;
    }

    int SIZE = N * N;
    std::atomic<int> next_idx(0);
    std::atomic<int> total_solved(0);
    std::atomic<long long> total_nodes(0);

    int workers = std::max(1, num_threads);
    std::vector<std::thread> pool;

    for (int t = 0; t < workers; ++t) {
        pool.emplace_back([&]() {
            while (!atomic_load_int(global_abort_flag)) {
                int idx = next_idx.fetch_add(1);
                if (idx >= num_puzzles) break;

                volatile int local_abort = 0;
                SolveStats stats;
                int* sol_ptr = out_batch_sols ? (out_batch_sols + idx * SIZE) : nullptr;
                run_cpp_sudoku(
                    N, batch_grids + idx * SIZE, nullptr,
                    0, 1, threshold, &local_abort, &stats, sol_ptr
                );

                if (stats.solved) total_solved.fetch_add(1);
                total_nodes.fetch_add(stats.nodes);
            }
        });
    }

    for (auto& th : pool) th.join();
    *out_solved_count = total_solved.load();
    *out_total_nodes = total_nodes.load();
}

}
"""
def _get_storage_dir():
    data_dir = os.path.join(os.path.expanduser("~"), ".stephano_conundrum")
    try:
        os.makedirs(data_dir, exist_ok=True)
        test_file = os.path.join(data_dir, ".write_test")
        with open(test_file, "w") as f:
            f.write("ok")
        os.remove(test_file)
        return data_dir
    except Exception:
        return tempfile.gettempdir()

class _FileLock:
    """Cross-Platform OS-level file lock to prevent multi-process JSON & DLL corruption."""
    def __init__(self, lock_path):
        self.lock_path = lock_path
        self.fp = None

    def __enter__(self):
        self.fp = open(self.lock_path, "w")
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self.fp.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(self.fp.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.fp:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fp.fileno(), fcntl.LOCK_UN)
            self.fp.close()

class _SolveStats(ctypes.Structure):
    _fields_ = [
        ("solved", ctypes.c_int),
        ("solutions_count", ctypes.c_int),
        ("nodes", ctypes.c_longlong),
        ("best_cost", ctypes.c_double),
    ]

def _compile_and_load(lib_path):
    if shutil.which("g++") is None:
        raise RuntimeError(
            "C++ compiler 'g++' was not found in system PATH. "
            "Please install g++ (e.g., 'sudo apt install g++' or MinGW on Windows) to compile the native core."
        )

    base_dir = os.path.dirname(lib_path)
    ext = ".dll" if os.name == "nt" else ".so"
    unique_id = f"{os.getpid()}_{uuid.uuid4().hex[:8]}"
    cpp_tmp = os.path.join(base_dir, f"stephano_core_{unique_id}.cpp")
    lib_tmp = os.path.join(base_dir, f"stephano_core_{unique_id}{ext}")

    try:
        with open(cpp_tmp, "w", encoding="utf-8") as f:
            f.write(_CPP_SOURCE)
        cmd = ["g++", "-O3", "-std=c++17", "-pthread", "-shared"]
        # v13.7.2: -march=native is opt-in (was opt-out) for cross-platform safety
        if os.environ.get("STEPHANO_NATIVE_BUILD") == "1":
            cmd.append("-march=native")
        if os.environ.get("STEPHANO_PORTABLE_BUILD") == "1":
            cmd = [c for c in cmd if c != "-march=native"]
        if os.name != "nt":
            cmd.append("-fPIC")
        cmd.extend([cpp_tmp, "-o", lib_tmp])
        subprocess.run(cmd, check=True)
        os.replace(lib_tmp, lib_path)
    finally:
        for p in (cpp_tmp, lib_tmp):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
    return ctypes.CDLL(lib_path)

def _load_cpp_lib():
    storage_dir = _get_storage_dir()
    ext = ".dll" if os.name == "nt" else ".so"
    src_hash = hashlib.sha256(_CPP_SOURCE.encode("utf-8")).hexdigest()[:16]
    build_tag = (
        "native"
        if (os.environ.get("STEPHANO_NATIVE_BUILD") == "1" and os.environ.get("STEPHANO_PORTABLE_BUILD") != "1")
        else "portable"
    )
    lib_path = os.path.join(storage_dir, f"stephano_core_v13_7_3_{build_tag}_{src_hash}{ext}")
    compile_lock = lib_path + ".compile.lock"

    with _FileLock(compile_lock):
        lib = None
        if os.path.exists(lib_path):
            try:
                lib = ctypes.CDLL(lib_path)
            except OSError:
                try:
                    os.remove(lib_path)
                except OSError:
                    pass
                lib = None

        if lib is None:
            lib = _compile_and_load(lib_path)

        for old_bin in glob.glob(os.path.join(storage_dir, f"stephano_core_v13_*{ext}")):
            if old_bin != lib_path:
                try:
                    os.remove(old_bin)
                except OSError:
                    pass

    lib.trigger_abort.argtypes = [ctypes.POINTER(ctypes.c_int)]
    lib.run_cpp_solver.argtypes = [
        ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_double), ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_double), ctypes.POINTER(_SolveStats),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
    ]
    lib.run_cpp_sudoku.argtypes = [
        ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(_SolveStats), ctypes.POINTER(ctypes.c_int),
    ]
    lib.run_cpp_sudoku_variant.argtypes = [
        ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(_SolveStats), ctypes.POINTER(ctypes.c_int),
    ]
    lib.run_cpp_sudoku_batch.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
        ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_longlong), ctypes.POINTER(ctypes.c_int),
    ]
    return lib

_CPP_LIB = _load_cpp_lib()

class BanditLearner:
    """
    Self-Learning AI Layer (Discounted UCB1 Multi-Armed Bandit with Write-Behind Cache).
    """
    def __init__(self, memory_file="stephano_brain.json", discount=0.95):
        self.memory_path = os.path.join(_get_storage_dir(), memory_file)
        self.lock_path = self.memory_path + ".lock"
        self.discount = discount
        self._thread_lock = threading.RLock()
        self.memory = self._load_unsafe()
        self._dirty = False
        self._update_count = 0
        self._flush_interval = 10
        atexit.register(self._flush)

    def _load_unsafe(self):
        if os.path.exists(self.memory_path):
            try:
                with open(self.memory_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def _save_unsafe(self):
        try:
            tmp_file = f"{self.memory_path}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(self.memory, f, indent=2)
            os.replace(tmp_file, self.memory_path)
        except Exception:
            pass

    def _flush_unlocked(self):
        if not self._dirty:
            return
        try:
            with _FileLock(self.lock_path):
                self._save_unsafe()
            self._dirty = False
        except Exception:
            pass

    def _flush(self):
        with self._thread_lock:
            self._flush_unlocked()

    def select_arm(self, fingerprint, arms):
        with self._thread_lock:
            if fingerprint not in self.memory:
                self.memory[fingerprint] = {
                    arm: {"pulls": 0.0, "reward_sum": 0.0} for arm in arms
                }
                self._dirty = True
            stats = self.memory[fingerprint]
            total_pulls = sum(stats[a]["pulls"] for a in arms)

            for arm in arms:
                if stats[arm]["pulls"] < 0.5:
                    return arm

            best_arm, best_ucb = None, -1e9
            for arm in arms:
                pulls = stats[arm]["pulls"]
                avg_reward = stats[arm]["reward_sum"] / pulls
                bonus = math.sqrt(2.0 * math.log(max(1.0, total_pulls)) / pulls)
                ucb = avg_reward + bonus
                if ucb > best_ucb:
                    best_ucb, best_arm = ucb, arm
            return best_arm

    def update(self, fingerprint, arm, elapsed_time, solved):
        with self._thread_lock:
            if fingerprint not in self.memory:
                self.memory[fingerprint] = {}
            if arm not in self.memory[fingerprint]:
                self.memory[fingerprint][arm] = {"pulls": 0.0, "reward_sum": 0.0}

            for a in self.memory[fingerprint]:
                self.memory[fingerprint][a]["pulls"] *= self.discount
                self.memory[fingerprint][a]["reward_sum"] *= self.discount

            reward = 0.0 if not solved else (1.0 / (1.0 + elapsed_time * 10.0))
            self.memory[fingerprint][arm]["pulls"] += 1.0
            self.memory[fingerprint][arm]["reward_sum"] += reward
            self._dirty = True
            self._update_count += 1

            if self._update_count % self._flush_interval == 0:
                self._flush_unlocked()

class StephanoConundrum:
    """
    StephanoConundrum (v13.7.3) — Cloud-Hardened Zero-Recursion C++17 Constraint Engine
    """
    # v13.7.2: First solve() call per (num_cols, num_rows) shape can be
    # 1.5-2.0x slower than subsequent calls due to BanditLearner
    # exploration (UCB1 requires initial samples). This is expected.
    # See docs/cold_start.md for details.
    MAX_ARENA_CANDIDATES = 50_000_000

    @staticmethod
    def _bucket(value, thresholds):
        """v13.7.3: Bucket a value into [0..len(thresholds)] groups."""
        for i, t in enumerate(thresholds):
            if value < t:
                return i
        return len(thresholds)

    def __init__(self, time_limit=15.0, memory_file="stephano_brain.json"):
        if time_limit <= 0:
            raise ValueError("time_limit must be greater than 0.")
        self.time_limit = time_limit
        self.brain = BanditLearner(memory_file=memory_file)

    def _validate_sudoku_grid(self, grid):
        if not isinstance(grid, (list, tuple)) or len(grid) == 0:
            raise ValueError("Sudoku grid must be a non-empty 2D sequence.")
        N = len(grid)
        B = math.isqrt(N)
        if N < 1 or N > 64 or B * B != N:
            raise ValueError(f"Grid size N={N} is invalid. N must be a perfect square between 1 and 64.")
        for r_idx, row in enumerate(grid):
            if not isinstance(row, (list, tuple)) or len(row) != N:
                raise ValueError(f"Row {r_idx} must have length {N}.")
            for c_idx, val in enumerate(row):
                if not isinstance(val, int) or isinstance(val, bool) or val < 0 or val > N:
                    raise ValueError(f"Cell ({r_idx}, {c_idx}) has invalid value {val}. Allowed range: 0..{N}.")
        return N

    def _validate_diagonal_initial(self, grid, N):
        """Ensure no duplicate non-zero values on main/anti-diagonal."""
        seen_main, seen_anti = set(), set()
        for i in range(N):
            v1 = grid[i][i]
            if v1 != 0:
                if v1 in seen_main:
                    raise ValueError(f"Duplicate value {v1} on main diagonal")
                seen_main.add(v1)
            v2 = grid[i][N - 1 - i]
            if v2 != 0:
                if v2 in seen_anti:
                    raise ValueError(f"Duplicate value {v2} on anti-diagonal")
                seen_anti.add(v2)

    def solve(
        self,
        problem,
        num_cols=None,
        mode="first",
        row_costs=None,
        max_solutions=100,
        cover_type="exact",
        variant=None,
    ):
        t0 = time.time()
        if max_solutions < 1:
            raise ValueError("max_solutions must be >= 1.")

        if (
            num_cols is None
            and isinstance(problem, (list, tuple))
            and len(problem) > 0
            and isinstance(problem[0], (list, tuple))
        ):
            N = self._validate_sudoku_grid(problem)
            if variant is None or variant == "classic":
                variant_id = 0
            elif variant in ("diagonal", "x"):
                variant_id = 1
            else:
                raise ValueError(f"Unknown sudoku variant: {variant!r}")

            if variant_id == 1:
                self._validate_diagonal_initial(problem, N)

            fp = f"sudoku_{N}x{N}_mode_{mode}"
            arms = ("cpp_spatial_portfolio", "spatial_lcv_th12", "conflict_wdeg_th3")
            chosen_arm = self.brain.select_arm(fp, arms)
            res = self._solve_sudoku_cpp(problem, mode, max_solutions, chosen_arm, t0, variant_id)
            actual_arm = res.pop("winner_arm", chosen_arm)
            self.brain.update(fp, actual_arm, res["time"], res["solved"])
            res["ai_decision"] = f"Bandit Selected '{chosen_arm}' (Winner: '{actual_arm}') for [{fp}]"
            return res

        if num_cols is not None:
            if variant is not None and variant != "classic":
                raise ValueError("variant only applies to Sudoku, not Cover problems")
            if not isinstance(num_cols, int) or isinstance(num_cols, bool) or num_cols <= 0:
                raise ValueError("num_cols must be a positive integer.")
            if not isinstance(problem, (list, tuple)):
                raise ValueError("problem must be a sequence of rows.")

            num_rows = len(problem)
            arena_cells = (num_cols + num_rows + 12) * num_rows
            if arena_cells > self.MAX_ARENA_CANDIDATES:
                raise MemoryError(
                    f"Problem dimensions ({num_rows} rows x {num_cols} cols) exceed safe RAM arena limits "
                    f"({arena_cells:,} > {self.MAX_ARENA_CANDIDATES:,} entries)."
                )

            if row_costs is not None and len(row_costs) != num_rows:
                raise ValueError(f"row_costs length ({len(row_costs)}) must match number of rows ({num_rows}).")

            cleaned_problem = list()
            for r_idx, r in enumerate(problem):
                seen = set()
                clean_r = list()
                for c in r:
                    if not isinstance(c, int) or isinstance(c, bool) or c < 0 or c >= num_cols:
                        raise ValueError(f"Row {r_idx} contains out-of-bounds column index {c} (valid: 0..{num_cols - 1}).")
                    if c not in seen:
                        seen.add(c)
                        clean_r.append(c)
                cleaned_problem.append(clean_r)

            density = sum(len(r) for r in cleaned_problem) / max(1, num_cols * num_rows)
            ctype = "set" if cover_type in ("set", "set_cover", ">=") else "exact"
            mode_bucket = {"first": 0, "all": 1, "optimal": 2}.get(mode, 0)
            # v13.7.3: Refined fingerprint (5-dimensional bucketing)
            size_bucket_c = self._bucket(num_cols, [100, 300, 1000])
            size_bucket_r = self._bucket(num_rows, [100, 300, 1000])
            dens_bucket = self._bucket(int(density * 1000), [20, 50, 100, 200])
            fp = f"{ctype}_c{size_bucket_c}_r{size_bucket_r}_d{dens_bucket}_m{mode_bucket}"

            arms = ("cpp_parallel_portfolio", "cpp_lcv_only", "cpp_fail_first_only")
            chosen_arm = self.brain.select_arm(fp, arms)
            res = self._run_cpp_engine(
                num_cols, cleaned_problem, mode, ctype, row_costs, max_solutions, chosen_arm, t0
            )
            actual_arm = res.pop("winner_arm", chosen_arm)
            self.brain.update(fp, actual_arm, res["time"], res["solved"])
            res["ai_decision"] = f"Bandit Selected '{chosen_arm}' (Winner: '{actual_arm}') for [{fp}]"
            return res

        raise ValueError("Invalid problem format.")

    def solve_sudoku_batch(self, grids_list, num_threads=None, return_solutions=False, variant=None):
        if variant is None or variant == "classic":
            variant_id = 0
        elif variant in ("diagonal", "x"):
            variant_id = 1
        else:
            raise ValueError(f"Unknown sudoku variant: {variant!r}")

        if variant_id == 1:
            raise NotImplementedError(
                "solve_sudoku_batch with diagonal variant is not supported in v13.7.3. "
                "Use solve() with variant='diagonal' for individual puzzles."
            )

        t0 = time.time()
        num_puzzles = len(grids_list)
        if num_puzzles == 0:
            return {"solved_count": 0, "total": 0, "time": 0.0, "puzzles_per_sec": 0.0}

        N = self._validate_sudoku_grid(grids_list[0])
        for idx, g in enumerate(grids_list[1:], start=1):
            if self._validate_sudoku_grid(g) != N:
                raise ValueError(f"Puzzle at index {idx} has a different grid size than {N}x{N}.")

        SIZE = N * N
        flat_all = [cell for grid in grids_list for row in grid for cell in row]
        c_batch = (ctypes.c_int * len(flat_all))(*flat_all)

        out_solved = ctypes.c_int(0)
        out_nodes = ctypes.c_longlong(0)
        out_sols = (ctypes.c_int * (num_puzzles * SIZE))() if return_solutions else None
        workers = num_threads if num_threads is not None else (os.cpu_count() or 2)

        abort_flag = ctypes.c_int(0)
        abort_ptr = ctypes.byref(abort_flag)
        timer = threading.Timer(self.time_limit, lambda: _CPP_LIB.trigger_abort(abort_ptr))
        timer.daemon = True

        try:
            timer.start()
            _CPP_LIB.run_cpp_sudoku_batch(
                N,
                num_puzzles,
                c_batch,
                3,
                workers,
                abort_ptr,
                ctypes.byref(out_solved),
                ctypes.byref(out_nodes),
                out_sols,
            )
        finally:
            timer.cancel()

        elapsed = time.time() - t0
        solutions = None
        if return_solutions:
            solutions = list()
            for p in range(num_puzzles):
                base = p * SIZE
                solutions.append([[out_sols[base + r * N + c] for c in range(N)] for r in range(N)])

        return {
            "solved_count": out_solved.value,
            "total": num_puzzles,
            "timed_out": bool(abort_flag.value),
            "total_nodes": out_nodes.value,
            "time": elapsed,
            "puzzles_per_sec": out_solved.value / max(1e-7, elapsed),
            "avg_microseconds": (elapsed / max(1, out_solved.value)) * 1_000_000,
            "solutions": solutions,
        }

    def _solve_sudoku_cpp(self, raw_grid, mode, max_solutions, chosen_arm, t0, variant_id=0):
        N = len(raw_grid)
        SIZE = N * N
        mode_id = 0 if mode == "first" else 1
        eff_max = 1 if mode_id == 0 else max_solutions

        flat_grid = [raw_grid[r][c] for r in range(N) for c in range(N)]
        c_grid = (ctypes.c_int * SIZE)(*flat_grid)
        abort_flag = ctypes.c_int(0)
        abort_ptr = ctypes.byref(abort_flag)

        rem_time = max(0.05, self.time_limit - (time.time() - t0))
        timer = threading.Timer(rem_time, lambda: _CPP_LIB.trigger_abort(abort_ptr))
        timer.daemon = True

        def worker(th):
            stats = _SolveStats()
            out_sols = (ctypes.c_int * (eff_max * SIZE))()
            if variant_id == 0:
                _CPP_LIB.run_cpp_sudoku(
                    N, c_grid, None, mode_id, eff_max, th,
                    abort_ptr, ctypes.byref(stats), out_sols,
                )
            else:
                _CPP_LIB.run_cpp_sudoku_variant(
                    N, c_grid, None, mode_id, eff_max, th, variant_id,
                    abort_ptr, ctypes.byref(stats), out_sols,
                )
            all_grids = list()
            if stats.solved:
                count = min(stats.solutions_count, eff_max)
                for s in range(count):
                    base = s * SIZE
                    g = [[out_sols[base + r * N + c] for c in range(N)] for r in range(N)]
                    all_grids.append(g)
            return {
                "solved": bool(stats.solved),
                "solution": all_grids[0] if all_grids else None,
                "all_solutions": all_grids if mode_id == 1 else None,
                "solutions_count": stats.solutions_count,
                "nodes": stats.nodes,
                "winner_arm": "spatial_lcv_th12" if th == 12 else "conflict_wdeg_th3",
            }

        try:
            timer.start()
            vlabel = "Diagonal" if variant_id == 1 else "Spatial"
            if chosen_arm == "cpp_spatial_portfolio" and mode_id == 0:
                with ThreadPoolExecutor(max_workers=4) as ex:
                    futs = [
                        ex.submit(worker, 12),
                        ex.submit(worker, 12),
                        ex.submit(worker, 3),
                        ex.submit(worker, 3),
                    ]
                    winner = None
                    for fut in as_completed(futs):
                        r = fut.result()
                        if r["solved"]:
                            _CPP_LIB.trigger_abort(abort_ptr)
                            winner = r
                            break
                    if winner is None:
                        winner = futs[0].result()
                        winner["winner_arm"] = chosen_arm
                    winner["time"] = time.time() - t0
                    winner["engine"] = f"C++17 Iterative {vlabel} Portfolio 4W ({N}x{N})"
                    return winner
            else:
                th = 12 if chosen_arm != "conflict_wdeg_th3" else 3
                res = worker(th)
                res["time"] = time.time() - t0
                res["engine"] = f"C++17 Iterative {vlabel} Sudoku ({N}x{N}, th={th})"
                return res
        finally:
            timer.cancel()

    def _greedy_warm_start_py_h(self, num_cols, rows_list, row_costs, cover_type, heuristic_id):
        """Single-heuristic greedy. Returns (cost, sol) or (None, None)."""
        if cover_type != "set":
            return None, None
        num_rows = len(rows_list)
        if num_cols <= 0 or num_rows == 0:
            return None, None
        if row_costs is None:
            costs = [1.0] * num_rows
        else:
            costs = row_costs
            for c in costs:
                if c < -1e-9:
                    return None, None

        col_to_rows = [[] for _ in range(num_cols)]
        row_sets = []
        for r_idx, row in enumerate(rows_list):
            s = set(row)
            row_sets.append(s)
            for c in s:
                col_to_rows[c].append(r_idx)

        uncovered = set(range(num_cols))
        avail = [True] * num_rows
        sol = []
        total_cost = 0.0

        while uncovered:
            target = min(uncovered)
            best_r = -1
            best_score = float("inf")
            for r_idx in col_to_rows[target]:
                if not avail[r_idx]:
                    continue
                uncov_cnt = len(row_sets[r_idx] & uncovered)
                if uncov_cnt <= 0:
                    continue
                if heuristic_id == 0:
                    score = costs[r_idx] / uncov_cnt
                elif heuristic_id == 1:
                    score = -uncov_cnt
                else:
                    score = costs[r_idx]
                if best_r == -1 or score < best_score - 1e-12 or (abs(score - best_score) <= 1e-12 and r_idx < best_r):
                    best_score = score
                    best_r = r_idx

            if best_r == -1:
                return None, None

            avail[best_r] = False
            sol.append(best_r)
            total_cost += costs[best_r]
            if total_cost >= 1e17:
                return None, None
            uncovered -= row_sets[best_r]

        return total_cost, sol

    def _greedy_warm_start_py(self, num_cols, rows_list, row_costs, cover_type):
        """Single-heuristic greedy (heuristic 0: cost / uncovered)."""
        return self._greedy_warm_start_py_h(
            num_cols, rows_list, row_costs, cover_type, 0
        )

    def _run_cpp_engine(self, num_cols, rows_list, mode, cover_type, row_costs, max_solutions, chosen_arm, t0):
        num_rows = len(rows_list)
        if num_cols <= 0 or num_rows == 0:
            return {
                "solved": False, "solution": None, "all_solutions": None,
                "solutions_count": 0, "best_cost": None, "nodes": 0,
                "optimal_proven": False,
                "search_status": "infeasible",
                "time": time.time() - t0, "engine": "C++17 Zero-Alloc Iterative Arena (Empty Input Guard)",
                "winner_arm": chosen_arm,
            }

        mode_id = {"first": 0, "all": 1, "optimal": 2}.get(mode, 0)
        cover_mode_id = 1 if cover_type == "set" else 0
        sol_stride = num_cols + num_rows

        flat_list, sizes_list = list(), list()
        for r in rows_list:
            sizes_list.append(len(r))
            flat_list.extend(r)

        c_flat = (ctypes.c_int * len(flat_list))(*flat_list)
        c_sizes = (ctypes.c_int * num_rows)(*sizes_list)
        c_costs = (ctypes.c_double * num_rows)(*row_costs) if row_costs is not None else None
        abort_flag = ctypes.c_int(0)
        abort_ptr = ctypes.byref(abort_flag)
        shared_best_cost = ctypes.c_double(1e18)

        greedy_tight = False
        g_cost, g_sol = None, None
        if mode_id == 2 and cover_type == "set":
            g_cost, g_sol = self._greedy_warm_start_py(
                num_cols, rows_list, row_costs, cover_type
            )
            if g_cost is not None:
                lb_estimate = 0.0
                if row_costs is not None:
                    col_min = [float("inf")] * num_cols
                    for r_idx, row in enumerate(rows_list):
                        for c in row:
                            if row_costs[r_idx] < col_min[c]:
                                col_min[c] = row_costs[r_idx]
                    lb_estimate = sum(c for c in col_min if c < float("inf"))

                if g_cost <= 1.5 * max(1e-9, lb_estimate):
                    shared_best_cost = ctypes.c_double(g_cost)
                    greedy_tight = True

        rem_time = max(0.05, self.time_limit - (time.time() - t0))
        timer = threading.Timer(rem_time, lambda: _CPP_LIB.trigger_abort(abort_ptr))
        timer.daemon = True

        def worker(strat_id):
            stats = _SolveStats()
            best_sol = (ctypes.c_int * sol_stride)()
            best_len = ctypes.c_int(0)
            all_sols = (ctypes.c_int * (max_solutions * sol_stride))() if mode_id == 1 else None
            all_lens = (ctypes.c_int * max_solutions)() if mode_id == 1 else None
            _CPP_LIB.run_cpp_solver(
                num_cols, num_rows, c_flat, c_sizes, c_costs, mode_id, cover_mode_id,
                strat_id, max_solutions, abort_ptr, ctypes.byref(shared_best_cost),
                ctypes.byref(stats), best_sol, ctypes.byref(best_len), all_sols, all_lens,
            )
            solved = bool(stats.solved)
            sol_rows = sorted(best_sol[: best_len.value]) if solved else None
            best_cost = stats.best_cost if solved else None
            sols_count = stats.solutions_count

            # v13.7.1 FIX: Determine search_status accurately
            search_status = "unknown"
            if not solved:
                if greedy_tight and g_sol is not None:
                    solved = True
                    sol_rows = sorted(g_sol)
                    best_cost = g_cost
                    sols_count = max(1, sols_count)
                    search_status = "greedy_shortcut"
                elif abort_flag.value == 1 and stats.nodes > 0:
                    search_status = "timeout"
                else:
                    search_status = "infeasible"
            else:
                if mode_id == 0:
                    search_status = "first_solution"
                elif stats.nodes == 0 and abort_flag.value == 1:
                    search_status = "gap_1pct"
                elif stats.nodes == 0 and abort_flag.value == 0:
                    search_status = "unknown"
                elif abort_flag.value == 0:
                    search_status = "exhaustive"
                else:
                    search_status = "timeout_with_solution"

            # v13.7.1: optimal_proven is True ONLY when search was exhaustive
            opt_proven = (search_status == "exhaustive") and (stats.nodes > 0) and solved

            all_list = (
                [sorted(all_sols[i * sol_stride : i * sol_stride + all_lens[i]]) for i in range(min(stats.solutions_count, max_solutions))]
                if (mode_id == 1 and stats.solved) else None
            )
            return {
                "solved": solved, "solution": sol_rows, "all_solutions": all_list,
                "solutions_count": sols_count, "best_cost": best_cost,
                "nodes": stats.nodes,
                "optimal_proven": opt_proven,
                "search_status": search_status,
                "winner_arm": "cpp_fail_first_only" if strat_id == 1 else "cpp_lcv_only",
            }

        try:
            timer.start()
            if chosen_arm == "cpp_parallel_portfolio" and mode_id in (0, 2) and not greedy_tight:
                with ThreadPoolExecutor(max_workers=2) as ex:
                    futs = [ex.submit(worker, 0), ex.submit(worker, 1)]
                    results, winner = list(), None
                    for fut in as_completed(futs):
                        r = fut.result()
                        results.append(r)
                        if mode_id == 0 and r["solved"]:
                            _CPP_LIB.trigger_abort(abort_ptr)
                            winner = r
                            break
                    if mode_id == 2:
                        solved_res = [r for r in results if r["solved"]]
                        if solved_res:
                            winner = min(solved_res, key=lambda x: x["best_cost"])
                            winner["nodes"] = sum(r["nodes"] for r in results)
                        else:
                            winner = results[0]
                            winner["winner_arm"] = chosen_arm
                    elif winner is None:
                        winner = results[0]
                        winner["winner_arm"] = chosen_arm
                    winner["time"] = time.time() - t0
                    winner["engine"] = f"C++17 Iterative Arena Parallel Portfolio ({cover_type})"
                    return winner
            else:
                strat = 1 if chosen_arm == "cpp_fail_first_only" else 0
                res = worker(strat)
                res["time"] = time.time() - t0
                res["engine"] = f"C++17 Iterative Arena Single-Arm ({cover_type}, strat={strat})"
                return res
        finally:
            timer.cancel()
