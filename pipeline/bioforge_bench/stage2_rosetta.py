"""
Stage 2b — Rosetta cartesian ΔΔG (PyRosetta).

Pipeline role and *why this baseline matters most*: Rosetta is a physics-based
energy function, not a learned model. It has no training set, so unlike ESM-1v
(trained on UniProt sequences) and ProteinMPNN (trained on PDB structures) it
*cannot* have memorised S669. In the write-up Rosetta is the leakage-free anchor:
if the cascade's ranking agrees with Rosetta, that agreement isn't explained by
data leakage.

It is also the only component that predicts ΔΔG in physical units, so it is the
only one for which RMSE-against-experiment is meaningful.

SIGN CONVENTION (no flip needed):
    rosetta_ddg = E(mutant) - E(wild-type)
A stabilising mutation lowers the energy, so E(mut) < E(wt) => rosetta_ddg < 0,
which already matches the schema convention (ddG < 0 == stabilising) and the
orientation of esm1v_score / mpnn_score (lower = more stabilising).

UNITS: Rosetta reports Rosetta Energy Units (REU). We also store an approximate
kcal/mol by dividing by 2.94 (Park et al. 2016, J. Chem. Theory Comput. — the
reported REU->kcal/mol scaling for the cartesian_ddg protocol). Rank metrics are
scale-free; RMSE uses the kcal/mol column.

PROTOCOL (a PyRosetta implementation of the cartesian_ddg protocol, Park 2016):
  * score function: ref2015_cart
  * once per structure: optional cartesian FastRelax of the WT (cached)
  * per variant, for both the WT and the mutant state, from the same relaxed
    start: mutate (MutateResidue), then cartesian-minimise + repack a
    neighbourhood shell around the site; record total energy. Repeat `iters`
    times; ΔΔG = mean(mut) - mean(wt).
This is faithful to the published protocol but is our own PyRosetta driver, so we
say so plainly in the methods and validate it on Colab before the full subset.

COMPUTE: cartesian ΔΔG is CPU-bound and slow (minutes per variant). We therefore
run it on a *stratified, structure-limited subset* (~150) rather than all 669,
and CHECKPOINT every result to a CSV (on Drive) so a Colab recycle never costs
more than the variant in flight. Re-running resumes where it left off.

Install (Colab, no license account needed — non-commercial use is free):
    !pip -q install pyrosetta-installer
    import pyrosetta_installer; pyrosetta_installer.install_pyrosetta()
"""

from __future__ import annotations

import csv
import os
import random
from typing import Dict, List, Optional, Tuple

from .schema import Variant
from .datasets.s669 import wt_pdb_path

# Park et al. 2016 cartesian_ddg REU -> kcal/mol scaling.
REU_PER_KCAL = 2.94

AA1TO3 = {
    "A": "ALA", "R": "ARG", "N": "ASN", "D": "ASP", "C": "CYS", "Q": "GLN",
    "E": "GLU", "G": "GLY", "H": "HIS", "I": "ILE", "L": "LEU", "K": "LYS",
    "M": "MET", "F": "PHE", "P": "PRO", "S": "SER", "T": "THR", "W": "TRP",
    "Y": "TYR", "V": "VAL",
}


# --------------------------------------------------------------------------
# Subset selection (no PyRosetta needed) — one fixed, seeded, stratified set.
# --------------------------------------------------------------------------
def stratified_subset(
    variants: List[Variant],
    target_n: int = 150,
    max_structures: int = 30,
    seed: int = 0,
) -> List[Variant]:
    """Pick a reproducible subset that is DIVERSE across folds and REPRESENTATIVE
    of the natural stabiliser ratio.

    Diversity matters: a subset drawn from only a few proteins can't support a
    generalisation claim. Representativeness matters too: over-enriching
    stabilisers would inflate precision@K and make it non-comparable to the
    full-set numbers. So we random-sample variants (seeded) with a per-structure
    cap — this spreads across many folds and preserves the ~12.7% stabiliser rate —
    then, only if we fell below a floor of 20 stabilisers (needed for a stable
    precision@K), swap the most-destabilising picks for unused stabilisers.
    Deterministic given `seed`; typically ~65 structures, ~13-15% stabilisers.
    """
    by_struct: Dict[Tuple[str, str], List[Variant]] = {}
    for v in variants:
        by_struct.setdefault((v.pdb_id, v.chain), []).append(v)

    per_struct_cap = max(1, -(-target_n // max_structures))  # ceil
    rng = random.Random(seed)

    # Random sample with a per-structure cap: preserves the natural stabiliser
    # ratio and spreads across many folds, without any stabilising-end bias.
    pool = list(variants)
    rng.shuffle(pool)
    counts: Dict[Tuple[str, str], int] = {}
    chosen: List[Variant] = []
    for v in pool:
        if len(chosen) >= target_n:
            break
        s = (v.pdb_id, v.chain)
        if counts.get(s, 0) >= per_struct_cap:
            continue
        counts[s] = counts.get(s, 0) + 1
        chosen.append(v)

    # Floor: guarantee enough stabilisers for a meaningful precision@K by swapping
    # the most-destabilising picks for unused stabilisers if we fell short.
    MIN_STAB = 20
    in_set = set(id(v) for v in chosen)
    stabs_in = [v for v in chosen if v.measured_ddg < -0.5]
    if len(stabs_in) < MIN_STAB:
        spare_stabs = [v for v in variants
                       if v.measured_ddg < -0.5 and id(v) not in in_set]
        rng.shuffle(spare_stabs)
        swap_out = sorted([v for v in chosen if v.measured_ddg >= -0.5],
                          key=lambda m: -m.measured_ddg)     # most destabilising first
        need = MIN_STAB - len(stabs_in)
        for s, d in zip(spare_stabs[:need], swap_out[:need]):
            chosen[chosen.index(d)] = s
    return chosen


# --------------------------------------------------------------------------
# PyRosetta scoring (Colab).
# --------------------------------------------------------------------------
STANDARD_AA3 = set(AA1TO3.values())


def _init_pyrosetta():
    import pyrosetta
    # -ignore_unrecognized_res / -ignore_zero_occupancy: survive messy raw PDBs
    # instead of crashing the kernel on a ligand, water, or altloc.
    pyrosetta.init(
        "-mute all -ignore_unrecognized_res -ignore_zero_occupancy false "
        "-ex1 -ex2 -use_input_sc"
    )
    return pyrosetta


def _prepare_chain_pdb(pdb_path: str, chain_id: str, out_dir: str) -> str:
    """Write a clean, single-chain, standard-residue-only PDB (first model, altloc A/'').

    S669's raw PDBs are multi-chain with ligands/waters and can be large; feeding
    the whole thing to a cartesian relax risks OOM / segfault. We keep only the
    target chain's 20-standard residues, preserving PDB residue numbers so
    pdb2pose(chain, pos_pdb) still resolves.
    """
    from Bio.PDB import PDBParser, PDBIO, Select

    structure = PDBParser(QUIET=True).get_structure("s", pdb_path)
    model = next(iter(structure))
    present = [c.id for c in model]
    use_chain = chain_id if chain_id in present else present[0]

    class _Keep(Select):
        def accept_model(self, m):
            return m.id == model.id
        def accept_chain(self, c):
            return c.id == use_chain
        def accept_residue(self, r):
            return r.id[0] == " " and r.resname in STANDARD_AA3
        def accept_atom(self, a):
            return (not a.is_disordered()) or a.get_altloc() in (" ", "", "A")

    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, f"{os.path.basename(pdb_path)}.{use_chain}.clean.pdb")
    io = PDBIO()
    io.set_structure(structure)
    io.save(out_path, _Keep())
    return out_path, use_chain


def _relax_wt(pyrosetta, pdb_path: str, scorefxn, do_relax: bool):
    """Load the (already single-chain-cleaned) structure; optionally cartesian-relax once."""
    pose = pyrosetta.pose_from_pdb(pdb_path)
    if do_relax:
        from pyrosetta.rosetta.protocols.relax import FastRelax
        fr = FastRelax(scorefxn, 1)
        fr.cartesian(True)
        fr.constrain_relax_to_start_coords(True)   # stay near native
        fr.max_iter(200)
        fr.apply(pose)
    return pose


def _optimise_shell(pyrosetta, pose, resno: int, sfxn_min, sfxn_score, radius: float):
    """Repack + cartesian-min of residues within `radius` of `resno`, with the
    BACKBONE (Cα) coordinate-restrained to its starting positions.

    CRITICAL (and twice-corrected): the restraint must hold the *backbone* only.
      * No restraint at all -> mutations to small residues over-relax the fold into
        spurious low energies (the -20/-50 kcal/mol monsters).
      * Restraining *every* atom -> side chains can't repack to reveal genuine
        (de)stabilisation, so ddG collapses to rigid-clash energy and correlation
        goes flat.
    Cα-only restraint is the middle ground the cartesian_ddg protocol needs: the
    fold can't drift/collapse, but side chains relax freely. The returned energy
    uses sfxn_score (no constraint term) so ddG reflects physical energy, not the
    restraint penalty.
    """
    from pyrosetta.rosetta.core.select.residue_selector import (
        ResidueIndexSelector, NeighborhoodResidueSelector, NotResidueSelector,
    )
    from pyrosetta.rosetta.core.kinematics import MoveMap
    from pyrosetta.rosetta.protocols.minimization_packing import (
        MinMover, PackRotamersMover,
    )
    from pyrosetta.rosetta.core.pack.task import TaskFactory
    from pyrosetta.rosetta.core.pack.task.operation import (
        RestrictToRepacking, OperateOnResidueSubset, PreventRepackingRLT,
    )
    from pyrosetta.rosetta.protocols.constraint_generator import (
        CoordinateConstraintGenerator, AddConstraints,
    )
    from pyrosetta.rosetta.utility import (
        vector1_std_shared_ptr_const_protocols_constraint_generator_ConstraintGenerator_t as _CGVec,
    )

    focus = ResidueIndexSelector(str(resno))
    nbr = NeighborhoodResidueSelector(focus, radius, True)   # include focus
    subset = nbr.apply(pose)

    # anchor the BACKBONE (Cα) to its current position: stops the fold drifting
    # during cartesian min (no over-relaxation) while leaving side chains free to
    # repack/relax (so real ddG signal survives). set_ca_only(True) is the switch.
    # AddConstraints takes a vector1 of generators, not a bare generator.
    cg = CoordinateConstraintGenerator()
    cg.set_ca_only(True)
    _gens = _CGVec()
    _gens.append(cg)
    AddConstraints(_gens).apply(pose)

    # repack only the shell
    tf = TaskFactory()
    tf.push_back(RestrictToRepacking())
    tf.push_back(OperateOnResidueSubset(PreventRepackingRLT(), NotResidueSelector(nbr)))
    task = tf.create_task_and_apply_taskoperations(pose)
    PackRotamersMover(sfxn_min, task).apply(pose)

    # constrained cartesian-minimise the shell
    mm = MoveMap()
    for i in range(1, pose.total_residue() + 1):
        if subset[i]:
            mm.set_bb(i, True)
            mm.set_chi(i, True)
    mn = MinMover(mm, sfxn_min, "lbfgs_armijo_nonmonotone", 0.0001, True)
    mn.cartesian(True)
    mn.max_iter(200)
    mn.apply(pose)

    pose.remove_constraints()
    return float(sfxn_score(pose))


def _ddg_one(pyrosetta, relaxed, resno: int, wt_aa: str, mut_aa: str,
             sfxn_min, sfxn_score, iters: int, radius: float) -> float:
    """cartesian ΔΔG in REU for one variant, from a relaxed WT pose."""
    from pyrosetta.rosetta.protocols.simple_moves import MutateResidue

    wt_scores, mut_scores = [], []
    for _ in range(iters):
        # WT state: re-optimise the shell without changing identity.
        pw = relaxed.clone()
        wt_scores.append(_optimise_shell(pyrosetta, pw, resno, sfxn_min, sfxn_score, radius))
        # Mutant state: mutate, then re-optimise the same shell.
        pm = relaxed.clone()
        MutateResidue(resno, AA1TO3[mut_aa]).apply(pm)
        mut_scores.append(_optimise_shell(pyrosetta, pm, resno, sfxn_min, sfxn_score, radius))
    return sum(mut_scores) / iters - sum(wt_scores) / iters


def _load_checkpoint(path: str) -> Dict[str, float]:
    done: Dict[str, float] = {}
    if path and os.path.isfile(path):
        with open(path, newline="") as fh:
            for r in csv.DictReader(fh):
                try:
                    done[r["key"]] = float(r["rosetta_ddg_reu"])
                except (KeyError, ValueError):
                    pass
    return done


def _append_checkpoint(path: str, key: str, reu: float):
    if not path:
        return
    new = not os.path.isfile(path)
    with open(path, "a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["key", "rosetta_ddg_reu", "rosetta_ddg_kcal"])
        w.writerow([key, f"{reu:.4f}", f"{reu / REU_PER_KCAL:.4f}"])
        fh.flush()


def score_variants(
    variants: List[Variant],
    pdb_root: str,
    checkpoint_path: Optional[str] = None,
    iters: int = 3,
    radius: float = 6.0,
    prerelax: bool = True,
    verbose: bool = True,
) -> List[Variant]:
    """Fill `rosetta_ddg` (kcal/mol) on each variant in place, resumable.

    Pass `checkpoint_path` to a CSV on Drive so progress survives a recycle; the
    function skips keys already present there. `variants` should normally be the
    output of `stratified_subset(...)`. `prerelax=True` (default) does the one-time
    constrained cartesian relax of each WT chain the protocol requires for valid
    ΔΔG; set False only for a quick signal check, not for final numbers.
    """
    import tempfile
    from pyrosetta.rosetta.core.scoring import ScoreType

    pyrosetta = _init_pyrosetta()
    from pyrosetta.rosetta.core.scoring import ScoreFunctionFactory
    scorefxn = ScoreFunctionFactory.create_score_function("ref2015_cart")
    # minimisation score fn carries the coordinate-restraint term; scoring fn does not.
    sfxn_min = ScoreFunctionFactory.create_score_function("ref2015_cart")
    sfxn_min.set_weight(ScoreType.coordinate_constraint, 1.0)

    clean_dir = tempfile.mkdtemp(prefix="rose_clean_")
    done = _load_checkpoint(checkpoint_path)
    if verbose and done:
        print(f"resuming: {len(done)} variants already in checkpoint")

    by_struct: Dict[Tuple[str, str], List[Variant]] = {}
    for v in variants:
        by_struct.setdefault((v.pdb_id, v.chain), []).append(v)

    n_done = 0
    n_fail = 0
    for (pdb_id, chain), members in by_struct.items():
        # skip whole structure if every member is already checkpointed
        pending = [m for m in members if m.key not in done]
        for m in members:  # fill in already-done scores
            if m.key in done:
                m.rosetta_ddg = done[m.key] / REU_PER_KCAL
        if not pending:
            continue

        pdb_path = wt_pdb_path(pdb_root, members[0])
        if verbose:
            print(f"[{pdb_id}/{chain}] preparing + loading WT ({len(pending)} variants)...")
        try:
            clean_pdb, use_chain = _prepare_chain_pdb(pdb_path, chain, clean_dir)
            relaxed = _relax_wt(pyrosetta, clean_pdb, sfxn_min, prerelax)
            pdb_info = relaxed.pdb_info()
        except Exception as e:  # noqa: BLE001
            n_fail += len(pending)
            if verbose:
                print(f"  prepare/relax/load failed: {e}")
            continue

        for v in pending:
            try:
                resno = pdb_info.pdb2pose(use_chain, v.pos_pdb)
                if resno == 0:
                    raise ValueError(f"pdb2pose({use_chain},{v.pos_pdb})=0 (not found)")
                got = relaxed.residue(resno).name1()
                if got != v.wt_aa:
                    raise ValueError(
                        f"WT mismatch at pose {resno}: pose has {got}, expected {v.wt_aa}"
                    )
                reu = _ddg_one(pyrosetta, relaxed, resno, v.wt_aa, v.mut_aa,
                               sfxn_min, scorefxn, iters, radius)
                v.rosetta_ddg = reu / REU_PER_KCAL
                _append_checkpoint(checkpoint_path, v.key, reu)
                n_done += 1
                if verbose:
                    print(f"  {v.key}: {reu:+.2f} REU ({v.rosetta_ddg:+.2f} kcal/mol)")
            except Exception as e:  # noqa: BLE001
                n_fail += 1
                if verbose:
                    print(f"  {v.key}: FAILED ({e})")

    if verbose:
        print(f"Rosetta scored {n_done} new ({len(done)} resumed), {n_fail} failed")
    return variants


if __name__ == "__main__":
    # Subset selection + stabiliser accounting (no PyRosetta needed).
    import sys
    from .datasets.s669 import load_s669

    root = sys.argv[1] if len(sys.argv) > 1 else "S669"
    vs = load_s669(root)
    sub = stratified_subset(vs)
    n_struct = len({(v.pdb_id, v.chain) for v in sub})
    n_stab = sum(1 for v in sub if v.measured_ddg < -0.5)
    print(f"stratified subset: {len(sub)} variants across {n_struct} structures")
    print(f"  stabilisers (ddg < -0.5): {n_stab} ({100*n_stab/len(sub):.1f}%)")
    print(f"  full-set base rate was 12.7%")
