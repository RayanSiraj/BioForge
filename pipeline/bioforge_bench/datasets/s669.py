"""
S669 loader  (Pancotti et al. 2022, Brief. Bioinform. bbab555).

Source: Zenodo 7568094 -> S669.zip. Unzip and point `root` at the S669/ folder
that contains S669.csv and pdbs/.

====================  SIGN CONVENTION — verified empirically  ====================
S669's `Experimental_DDG_dir` is NEGATIVE for destabilising mutations:
74.6% of the 669 values are < 0 (mean -0.96), and random point mutations are
overwhelmingly destabilising, so negative == destabilising in this file.

Our project convention (schema.py) is the OPPOSITE: ddG < 0 == stabilising.

=> we FLIP the sign on load:   measured_ddg = -Experimental_DDG_dir
After flipping, a stabiliser has measured_ddg < 0, matching the rest of the
pipeline and the STABILISER_THRESHOLD = -0.5. Do not remove this flip.
=================================================================================

Notes:
- 669 variants across 94 unique WT structures.
- `Protein` = pdb+chain (e.g. "1a0fA"); `WT_PDB`="1a0f", `Chain`="A".
- `PDB_Mut` uses PDB residue numbering; `Seq_Mut` uses sequence numbering.
- S669's inverse DDG is just -direct (not independently measured), so S669 is
  NOT an antisymmetry test. Use Ssym for that.
"""

from __future__ import annotations

import csv
import os
import re
from typing import List

from ..schema import Variant

_MUT_RE = re.compile(r"^([A-Z])(-?\d+[A-Za-z]?)([A-Z])$")

RAW_CONVENTION = "S669 Experimental_DDG_dir: negative=destabilising (FLIPPED to canonical)"


def _parse_mut(s: str):
    """'S11A' -> ('S', 11, 'A'). Keeps insertion codes out of the int."""
    m = _MUT_RE.match(s.strip())
    if not m:
        raise ValueError(f"unparseable mutation {s!r}")
    wt, pos, mut = m.group(1), m.group(2), m.group(3)
    pos_int = int(re.match(r"-?\d+", pos).group())
    return wt, pos_int, mut


def load_s669(root: str) -> List[Variant]:
    """Parse S669.csv into canonical Variant records (sign flipped)."""
    csv_path = os.path.join(root, "S669.csv")
    if not os.path.isfile(csv_path):
        raise FileNotFoundError(
            f"{csv_path} not found. Unzip S669.zip and point root at the S669/ folder."
        )
    out: List[Variant] = []
    with open(csv_path, newline="") as fh:
        for r in csv.DictReader(fh):
            wt, pos_pdb, mut = _parse_mut(r["PDB_Mut"])
            _, pos_seq, _ = _parse_mut(r["Seq_Mut"])
            raw = float(r["Experimental_DDG_dir"])
            out.append(
                Variant(
                    dataset="S669",
                    protein_id=r["Protein"],          # pdb+chain, unique per structure
                    pdb_id=r["WT_PDB"],
                    chain=r["Chain"],
                    wt_aa=wt, mut_aa=mut,
                    pos_pdb=pos_pdb, pos_uniprot=pos_seq,
                    measured_ddg=-raw,                # <-- THE FLIP
                    measured_convention=RAW_CONVENTION,
                )
            )
    return out


def wt_pdb_path(root: str, v: Variant) -> str:
    """Path to the wild-type structure for a variant (for Rosetta / MPNN)."""
    return os.path.join(root, "pdbs", f"{v.pdb_id}.pdb")


if __name__ == "__main__":
    import sys
    root = sys.argv[1] if len(sys.argv) > 1 else "S669"
    vs = load_s669(root)
    stab = [v for v in vs if v.measured_ddg < -0.5]
    print(f"loaded {len(vs)} variants, {len(set(v.pdb_id for v in vs))} structures")
    print(f"stabilisers (canonical ddg < -0.5): {len(stab)} "
          f"({100*len(stab)/len(vs):.1f}%)")
    print("example:", vs[0].key, "measured_ddg=", round(vs[0].measured_ddg, 2))
