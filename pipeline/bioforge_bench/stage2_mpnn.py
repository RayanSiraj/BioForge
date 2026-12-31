"""
Stage 2a — ProteinMPNN Δ log-odds as a structure-based ΔΔG proxy.

Pipeline role: structural validation of Stage-1 survivors. ProteinMPNN reads the
wild-type backbone and gives, for every position, a log-probability over the 20
amino acids conditioned on the fold. A mutation the fold "likes" (mutant log-prob
close to wild-type) tends to be tolerated/stabilising; one the fold rejects is
destabilising. We orient the stored score exactly like Stage 1:

    mpnn_score = logP(wt | backbone) - logP(mut | backbone)

so that LOWER = predicted more stabilising, aligned with measured ddG
(schema convention: ddG < 0 == stabilising).

Why this is a leakage story worth stating plainly: ProteinMPNN was trained on
PDB *structures*. S669's wild-type structures are in the PDB, so MPNN has seen
these folds (not the ddG labels, but the backbones). We disclose this; Rosetta
(physics, no training set) is the leakage-free anchor in the write-up.

------------------------------------------------------------------------
IMPLEMENTATION
------------------------------------------------------------------------
We shell out to the official `protein_mpnn_run.py --unconditional_probs_only`,
which writes per-position log-probs to an .npz. The CLI is far more stable across
ProteinMPNN versions than its internal featurize API. One structure = one
subprocess; 94 structures total for S669. Unconditional probabilities are
deterministic (encoder only, no autoregressive decoding order), so no averaging
is needed.

Numbering: we reuse Stage 1's `extract_chain_residues` to build the chain
sequence and locate the mutation by PDB residue number, ASSERTING the wild-type
residue — same discipline as Stage 1. If MPNN's parsed sequence disagrees we try
a single realignment, else we drop the variant rather than score the wrong site.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from typing import List, Optional, Tuple

from .schema import Variant
from .datasets.s669 import wt_pdb_path
from .stage1_esm import extract_chain_residues

# ProteinMPNN's fixed alphabet (index -> amino acid), 'X' = unknown/gap.
MPNN_ALPHABET = "ACDEFGHIKLMNPQRSTVWYX"
MPNN_REPO = "https://github.com/dauparas/ProteinMPNN.git"


def ensure_proteinmpnn(mpnn_dir: str = "ProteinMPNN") -> str:
    """Clone ProteinMPNN if it isn't already present; return its path."""
    if not os.path.isdir(mpnn_dir):
        subprocess.run(
            ["git", "clone", "--depth", "1", MPNN_REPO, mpnn_dir], check=True
        )
    run_py = os.path.join(mpnn_dir, "protein_mpnn_run.py")
    if not os.path.isfile(run_py):
        raise FileNotFoundError(
            f"{run_py} missing — is {mpnn_dir!r} a ProteinMPNN checkout?"
        )
    return mpnn_dir


def _locate(variant: Variant, pdb_root: str) -> Tuple[str, int, bool, str]:
    """Full-chain WT sequence and 0-based index of the mutation (no windowing).

    Returns (sequence, index, ok, reason). Asserts the WT residue, like Stage 1.
    """
    try:
        residues = extract_chain_residues(wt_pdb_path(pdb_root, variant), variant.chain)
    except Exception as e:  # noqa: BLE001
        return "", -1, False, f"parse error: {e}"
    if not residues:
        return "", -1, False, "no residues extracted"
    seq = "".join(aa for _, aa in residues)
    for i, (num, _) in enumerate(residues):
        if num == variant.pos_pdb and seq[i] == variant.wt_aa:
            return seq, i, True, ""
    j = (variant.pos_uniprot or 0) - 1
    if 0 <= j < len(seq) and seq[j] == variant.wt_aa:
        return seq, j, True, ""
    return seq, -1, False, f"WT {variant.wt_aa}{variant.pos_pdb} not found"


def _run_unconditional(
    mpnn_dir: str, pdb_path: str, chain: str, out_dir: str, model_name: str
):
    """Run ProteinMPNN unconditional-probs on one chain; load the resulting npz."""
    import numpy as np

    # absolute: we run with cwd=mpnn_dir, so a relative path would double up.
    run_py = os.path.abspath(os.path.join(mpnn_dir, "protein_mpnn_run.py"))
    cmd = [
        sys.executable, run_py,
        "--pdb_path", os.path.abspath(pdb_path),
        "--pdb_path_chains", chain,
        "--out_folder", os.path.abspath(out_dir),
        "--unconditional_probs_only", "1",
        "--model_name", model_name,
        "--batch_size", "1",
    ]
    # cwd=mpnn_dir so the relative "vanilla_model_weights/..." path resolves.
    subprocess.run(cmd, check=True, cwd=mpnn_dir, capture_output=True, text=True)
    name = os.path.splitext(os.path.basename(pdb_path))[0]
    npz = os.path.join(out_dir, "unconditional_probs_only", name + ".npz")
    if not os.path.isfile(npz):
        raise FileNotFoundError(f"expected MPNN output {npz} not found")
    return np.load(npz)


def score_variants(
    variants: List[Variant],
    pdb_root: str,
    mpnn_dir: str = "ProteinMPNN",
    model_name: str = "v_48_020",
    verbose: bool = True,
) -> List[Variant]:
    """Fill `mpnn_score` on each variant in place.

    One subprocess per (pdb_id, chain). Variants that fail numbering alignment get
    mpnn_score=None (excluded, never silently zeroed).
    """
    import numpy as np

    ensure_proteinmpnn(mpnn_dir)

    groups: dict = {}
    for v in variants:
        groups.setdefault((v.pdb_id, v.chain), []).append(v)

    tmp = tempfile.mkdtemp(prefix="mpnn_out_")
    n_ok = 0
    n_struct_fail = 0
    for gi, ((pdb_id, chain), members) in enumerate(groups.items()):
        pdb_path = wt_pdb_path(pdb_root, members[0])
        try:
            d = _run_unconditional(mpnn_dir, pdb_path, chain, tmp, model_name)
        except subprocess.CalledProcessError as e:  # noqa: PERF203
            n_struct_fail += 1
            if verbose:
                tail = (e.stderr or "")[-300:]
                print(f"  MPNN failed on {pdb_id}/{chain}: {tail}")
            continue
        except FileNotFoundError as e:
            n_struct_fail += 1
            if verbose:
                print(f"  MPNN output missing for {pdb_id}/{chain}: {e}")
            continue

        # ProteinMPNN's --unconditional_probs_only saves the array as "log_p"
        # (older/other builds used "log_probs"); accept either.
        lp_key = "log_p" if "log_p" in d.files else "log_probs"
        lp = d[lp_key]
        if lp.ndim == 3:
            lp = lp[0]
        S = d["S"]
        if S.ndim == 2:
            S = S[0]
        mpnn_seq = "".join(MPNN_ALPHABET[int(i)] for i in S)

        for v in members:
            seq, idx, ok, _ = _locate(v, pdb_root)
            if not ok:
                continue
            # MPNN's parsed sequence should equal our extracted chain sequence.
            if idx >= len(mpnn_seq) or mpnn_seq[idx] != v.wt_aa:
                probe = seq[:30] if len(seq) >= 30 else seq
                off = mpnn_seq.find(probe)
                if off >= 0 and off + idx < len(mpnn_seq) and mpnn_seq[off + idx] == v.wt_aa:
                    idx = off + idx
                else:
                    continue  # refuse to score a misaligned position
            lp_wt = float(lp[idx, MPNN_ALPHABET.index(v.wt_aa)])
            lp_mut = float(lp[idx, MPNN_ALPHABET.index(v.mut_aa)])
            v.mpnn_score = lp_wt - lp_mut            # lower = more stabilising
            n_ok += 1

        if verbose and gi % 10 == 0:
            print(f"  {gi}/{len(groups)} structures; {n_ok} variants scored")

    if verbose:
        print(f"MPNN scored {n_ok}/{len(variants)} variants "
              f"({n_struct_fail} structures failed)")
    return variants


if __name__ == "__main__":
    # Dry-run: alignment only (no GPU / no MPNN needed) over the real S669 chains.
    import sys as _sys
    from .datasets.s669 import load_s669

    root = _sys.argv[1] if len(_sys.argv) > 1 else "S669"
    vs = load_s669(root)
    ok = 0
    fails = []
    for v in vs:
        _, _, good, why = _locate(v, root)
        if good:
            ok += 1
        else:
            fails.append((v.key, why))
    print(f"MPNN numbering dry-run: located {ok}/{len(vs)} "
          f"({100*ok/len(vs):.1f}%)")
    if fails:
        print(f"{len(fails)} failures (first 15):")
        for k, why in fails[:15]:
            print("  ", k, "->", why)
