"""
Stage 1 — ESM-1v masked-marginal scoring.

Pipeline role: fast sequence-only triage of candidate mutations. Higher
ESM-1v log-likelihood ratio = mutant more favoured = tends to be less
destabilising, so we ORIENT the stored score as:

    esm1v_score = -( logP(mut | masked context) - logP(wt | masked context) )

so that LOWER = predicted more stabilising, aligned with measured ddG.

Two parts:
  1. Sequence + numbering reconciliation (no GPU; validated here).
  2. ESM-1v inference (GPU; run on Colab via `fair-esm`).

------------------------------------------------------------------------
NUMBERING RECONCILIATION (the part that silently breaks everything)
------------------------------------------------------------------------
ESM scores a position in the SEQUENCE, but S669 gives residue numbers from the
PDB. We extract the chain's sequence from the structure's CA atoms, keyed by PDB
residue number, locate the mutation by `pos_pdb`, and ASSERT that the residue we
find is the expected wild-type amino acid. If the assertion fails we do NOT
score that variant — a silent off-by-one is worse than a dropped row.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

from .schema import Variant
from .datasets.s669 import wt_pdb_path

AA3TO1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C", "GLN": "Q",
    "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I", "LEU": "L", "LYS": "K",
    "MET": "M", "PHE": "F", "PRO": "P", "SER": "S", "THR": "T", "TRP": "W",
    "TYR": "Y", "VAL": "V",
    # common modified residues seen in PDBs, mapped to parent
    "MSE": "M", "SEC": "C", "PYL": "K", "HYP": "P", "SEP": "S", "TPO": "T",
}

ESM1V_MAX_LEN = 1022  # ESM-1v context window (minus BOS/EOS)


def extract_chain_residues(pdb_path: str, chain_id: str) -> List[Tuple[int, str]]:
    """Ordered [(pdb_resnum, one_letter_aa)] for the chain, first model only."""
    from Bio.PDB import PDBParser  # imported lazily so the module loads without biopython

    structure = PDBParser(QUIET=True).get_structure("s", pdb_path)
    model = next(iter(structure))
    if chain_id not in [c.id for c in model]:
        # some S669 chains are blank/space; fall back to the first chain
        chain = next(iter(model))
    else:
        chain = model[chain_id]
    out: List[Tuple[int, str]] = []
    for res in chain:
        if res.id[0] != " ":           # skip HETATM/water (keep only standard positions)
            # allow modified residues that we can map and that carry CA
            if res.resname not in AA3TO1:
                continue
        aa = AA3TO1.get(res.resname)
        if aa is None or "CA" not in res:
            continue
        out.append((res.id[1], aa))
    return out


@dataclass
class SeqHit:
    sequence: str          # the WT chain sequence fed to ESM
    index: int             # 0-based index of the mutated residue in `sequence`
    ok: bool
    reason: str = ""


def reconcile(variant: Variant, pdb_root: str) -> SeqHit:
    """Build the WT sequence and locate the mutation, asserting the WT residue."""
    try:
        residues = extract_chain_residues(wt_pdb_path(pdb_root, variant), variant.chain)
    except Exception as e:  # noqa: BLE001
        return SeqHit("", -1, False, f"parse error: {e}")
    if not residues:
        return SeqHit("", -1, False, "no residues extracted")

    seq = "".join(aa for _, aa in residues)
    # Primary: match by PDB residue number.
    idx_by_pdb = [i for i, (num, _) in enumerate(residues) if num == variant.pos_pdb]
    for i in idx_by_pdb:
        if seq[i] == variant.wt_aa:
            return _window(seq, i)
    # Fallback: match by sequence position (1-indexed) if it lands on the WT aa.
    j = (variant.pos_uniprot or 0) - 1
    if 0 <= j < len(seq) and seq[j] == variant.wt_aa:
        return _window(seq, j)
    # Last resort: unique WT-aa occurrence near the expected spot (rarely needed).
    return SeqHit(seq, -1, False,
                  f"WT {variant.wt_aa}{variant.pos_pdb} not found "
                  f"(pdb#={variant.pos_pdb}, seq#={variant.pos_uniprot})")


def _window(seq: str, idx: int) -> SeqHit:
    """Crop to ESM's context window, centred on the mutation if the chain is long."""
    if len(seq) <= ESM1V_MAX_LEN:
        return SeqHit(seq, idx, True)
    half = ESM1V_MAX_LEN // 2
    start = max(0, idx - half)
    end = min(len(seq), start + ESM1V_MAX_LEN)
    start = max(0, end - ESM1V_MAX_LEN)
    return SeqHit(seq[start:end], idx - start, True, "windowed")


# --------------------------------------------------------------------------
# ESM-1v inference (GPU — run on Colab with `pip install fair-esm`)
# --------------------------------------------------------------------------
def score_variants(
    variants: List[Variant],
    pdb_root: str,
    model_name: str = "esm1v_t33_650M_UR90S_1",
    device: Optional[str] = None,
    verbose: bool = True,
) -> List[Variant]:
    """
    Fill `esm1v_score` and `stage1_pass` on each variant (in place) using the
    masked-marginal score. Variants whose numbering fails reconciliation get
    esm1v_score=None and stage1_pass stays None (excluded, not silently zeroed).

    Groups work by (protein, position): one masked forward pass per unique
    (sequence, position) serves every mutant amino acid at that site.
    """
    import torch
    import esm

    device = device or ("cuda" if torch.cuda.is_available() else "cpu")
    model, alphabet = esm.pretrained.load_model_and_alphabet(model_name)
    model = model.to(device).eval()
    bc = alphabet.get_batch_converter()
    tok = {aa: alphabet.get_idx(aa) for aa in "ACDEFGHIKLMNPQRSTVWY"}
    mask_idx = alphabet.mask_idx

    # Group variants that share the same (sequence, masked index).
    groups: dict = {}
    hits: dict = {}
    for v in variants:
        h = reconcile(v, pdb_root)
        hits[id(v)] = h
        if h.ok:
            groups.setdefault((h.sequence, h.index), []).append(v)

    n_ok = sum(h.ok for h in hits.values())
    if verbose:
        print(f"reconciled {n_ok}/{len(variants)} variants; "
              f"{len(groups)} unique (sequence,site) forward passes")

    with torch.no_grad():
        for gi, ((sequence, idx), members) in enumerate(groups.items()):
            _, _, toks = bc([("wt", sequence)])
            toks = toks.to(device)
            toks[0, idx + 1] = mask_idx           # +1 for the prepended BOS token
            logits = model(toks)["logits"]
            logp = torch.log_softmax(logits[0, idx + 1], dim=-1)
            for v in members:
                s = (logp[tok[v.mut_aa]] - logp[tok[v.wt_aa]]).item()
                v.esm1v_score = -s                # orient: lower = more stabilising
            if verbose and gi % 50 == 0:
                print(f"  {gi}/{len(groups)} sites scored")
    return variants


# --------------------------------------------------------------------------
# Reconciliation self-test (no GPU) — run against the real S669 structures.
# --------------------------------------------------------------------------
if __name__ == "__main__":
    import sys
    from .datasets.s669 import load_s669

    root = sys.argv[1] if len(sys.argv) > 1 else "S669"
    variants = load_s669(root)
    pdb_root = root
    ok = 0
    fails = []
    for v in variants:
        h = reconcile(v, pdb_root)
        if h.ok:
            ok += 1
        else:
            fails.append((v.key, h.reason))
    print(f"reconciled {ok}/{len(variants)} variants "
          f"({100*ok/len(variants):.1f}%)")
    windowed = sum(reconcile(v, pdb_root).reason == "windowed" for v in variants)
    print(f"windowed (chain > {ESM1V_MAX_LEN} aa): {windowed}")
    if fails:
        print(f"\n{len(fails)} failures (first 15):")
        for k, why in fails[:15]:
            print("  ", k, "->", why)
