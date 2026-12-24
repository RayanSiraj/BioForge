"""
Benchmark metrics for the BioForge stability pipeline.

All predictor scores passed in here are assumed ORIENTED so that
"lower = predicted more stabilising" (aligned with measured ddG, where
negative = stabilising). See schema.py for the convention.

Which metric is valid for which predictor (this matters — don't skip it):

  * spearman, precision_at_k  -> valid for EVERY predictor (rank-based,
    scale-free). These are the fair cross-predictor comparison, and
    precision_at_k is the headline metric: the pipeline's job is finding the
    rare stabilisers, not fitting the whole distribution.

  * pearson                   -> fine for any predictor as a linear-correlation
    read, but remember ESM-1v / ProteinMPNN are not in kcal/mol.

  * rmse                      -> ONLY meaningful for a predictor already in the
    same units as measured ddG (i.e. Rosetta). For a language-model score,
    RMSE requires fitting a calibration, which must be cross-validated or it is
    cheating. Report RMSE for Rosetta; lead with rank metrics elsewhere.

Implemented with numpy only (no scipy), so it runs anywhere including a bare
Colab runtime. NaNs are dropped pairwise.
"""

from __future__ import annotations

from typing import Optional
import numpy as np

from .schema import STABILISER_THRESHOLD


def _clean(a, b):
    """Return paired arrays with any row containing a NaN removed."""
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    if a.shape != b.shape:
        raise ValueError(f"shape mismatch: {a.shape} vs {b.shape}")
    ok = ~(np.isnan(a) | np.isnan(b))
    return a[ok], b[ok]


def _rankdata(x):
    """Average ranks, ties shared (like scipy.stats.rankdata, method='average')."""
    x = np.asarray(x, dtype=float)
    order = np.argsort(x, kind="mergesort")
    ranks = np.empty(len(x), dtype=float)
    ranks[order] = np.arange(1, len(x) + 1, dtype=float)
    # Average tied groups.
    _, inv, counts = np.unique(x, return_inverse=True, return_counts=True)
    sums = np.zeros(len(counts))
    np.add.at(sums, inv, ranks)
    ranks = (sums / counts)[inv]
    return ranks


def pearson(measured, pred) -> float:
    m, p = _clean(measured, pred)
    if len(m) < 2 or np.std(m) == 0 or np.std(p) == 0:
        return float("nan")
    return float(np.corrcoef(m, p)[0, 1])


def spearman(measured, pred) -> float:
    m, p = _clean(measured, pred)
    if len(m) < 2:
        return float("nan")
    return pearson(_rankdata(m), _rankdata(p))


def rmse(measured, pred) -> float:
    """Only call this when `pred` is in the same units as `measured` (Rosetta)."""
    m, p = _clean(measured, pred)
    if len(m) == 0:
        return float("nan")
    return float(np.sqrt(np.mean((m - p) ** 2)))


def precision_at_k(
    measured,
    pred,
    k: int,
    threshold: float = STABILISER_THRESHOLD,
) -> float:
    """
    Fraction of the K most-stabilising PREDICTIONS that are truly stabilising.

    A "true stabiliser" is measured_ddg < threshold (default -0.5 kcal/mol,
    canonical convention). `pred` is oriented lower = more stabilising, so we
    sort ascending and take the first K.
    """
    m, p = _clean(measured, pred)
    n = len(m)
    if n == 0 or k <= 0:
        return float("nan")
    k = min(k, n)
    top_idx = np.argsort(p, kind="mergesort")[:k]
    return float(np.mean(m[top_idx] < threshold))


def base_rate(measured, threshold: float = STABILISER_THRESHOLD) -> float:
    """Fraction of the set that are true stabilisers (report this next to P@K)."""
    m = np.asarray(measured, dtype=float)
    m = m[~np.isnan(m)]
    if len(m) == 0:
        return float("nan")
    return float(np.mean(m < threshold))


def antisymmetry(pred_forward, pred_reverse) -> dict:
    """
    Antisymmetry diagnostics for Ssym forward/reverse pairs.

    A thermodynamically consistent predictor satisfies pred(A->B) = -pred(B->A),
    so (pred_fwd + pred_rev) should be ~0 for every pair. We report:

      bias           mean(pred_fwd + pred_rev)   ideal 0  (systematic shift)
      bias_std       std(pred_fwd + pred_rev)    ideal 0  (scatter)
      r_fwd_rev      corr(pred_fwd, pred_rev)    ideal -1 (perfect antisymmetry)

    Pass predictor scores in the SAME orientation for both directions.
    """
    f, r = _clean(pred_forward, pred_reverse)
    s = f + r
    if len(f) < 2:
        return {"bias": float("nan"), "bias_std": float("nan"),
                "r_fwd_rev": float("nan"), "n": int(len(f))}
    return {
        "bias": float(np.mean(s)),
        "bias_std": float(np.std(s, ddof=1)),
        "r_fwd_rev": float(np.corrcoef(f, r)[0, 1]) if np.std(r) > 0 else float("nan"),
        "n": int(len(f)),
    }


def summarize(measured, pred, ks=(10, 20, 50), rosetta_units=False) -> dict:
    """One predictor's full scorecard against measured ddG."""
    out = {
        "n": int(len(_clean(measured, pred)[0])),
        "base_rate": base_rate(measured),
        "spearman": spearman(measured, pred),
        "pearson": pearson(measured, pred),
    }
    for k in ks:
        out[f"precision@{k}"] = precision_at_k(measured, pred, k)
    if rosetta_units:
        out["rmse"] = rmse(measured, pred)
    return out


# --------------------------------------------------------------------------
# Self-test: synthetic data with known answers.
# --------------------------------------------------------------------------
if __name__ == "__main__":
    rng = np.random.default_rng(0)
    n = 400
    measured = rng.normal(1.0, 1.5, n)          # mostly destabilising, few stabilisers
    measured[:40] = rng.normal(-1.5, 0.4, 40)   # plant 40 real stabilisers up front

    # A perfect predictor (== measured) and a noisy one.
    perfect = measured.copy()
    noisy = measured + rng.normal(0, 1.0, n)
    random_pred = rng.normal(0, 1, n)

    assert abs(spearman(measured, perfect) - 1.0) < 1e-9, "perfect spearman"
    assert spearman(measured, noisy) > spearman(measured, random_pred), "noisy beats random"

    # Perfect predictor: the 40 most-stabilising predictions are all real stabilisers.
    p_at_40 = precision_at_k(measured, perfect, 40)
    assert p_at_40 == 1.0, f"perfect P@40 should be 1.0, got {p_at_40}"
    assert precision_at_k(measured, perfect, 10) == 1.0

    # Random predictor's P@K should sit near the base rate.
    br = base_rate(measured)
    pr = precision_at_k(measured, random_pred, 50)
    assert abs(pr - br) < 0.2, f"random P@50 ~ base rate {br:.3f}, got {pr:.3f}"

    # Antisymmetry: a perfectly antisymmetric predictor -> bias 0, r = -1.
    fwd = rng.normal(0, 1, 171)
    rev = -fwd
    a = antisymmetry(fwd, rev)
    assert abs(a["bias"]) < 1e-9 and abs(a["r_fwd_rev"] + 1.0) < 1e-9, a
    # A biased predictor (reverse not negated) -> nonzero bias.
    biased = antisymmetry(fwd, fwd)
    assert abs(biased["bias"]) > 0.1, biased

    print("base rate:", round(br, 3))
    print("perfect   :", summarize(measured, perfect))
    print("noisy     :", summarize(measured, noisy))
    print("random    :", summarize(measured, random_pred))
    print("antisym perfect:", a)
    print("antisym biased :", biased)
    print("\nall metric self-tests passed")
