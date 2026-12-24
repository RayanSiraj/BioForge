"""
Canonical variant record for the BioForge stability benchmark.

Every stage of the pipeline (ESM-1v, ProteinMPNN, Rosetta cartesian_ddg,
ESMFold RMSD) and every benchmark dataset (S669, Ssym) is normalised into ONE
table with the columns below, keyed by (protein_id, wt_aa, pos, mut_aa). That
shared key is what makes the predictors comparable against the measured values.

--------------------------------------------------------------------------
SIGN CONVENTION  (read this before touching any score)
--------------------------------------------------------------------------
We fix a single convention for the whole project and convert everything into
it on load:

    ddG < 0  ==  STABILISING          (more negative = more stable)
    ddG > 0  ==  destabilising

This matches the project's definition of a "stabiliser" as ddG < -0.5 kcal/mol.

Datasets do NOT all agree on sign. S669, Ssym and FireProtDB each ship their own
convention; `measured_convention` records what the raw file used, and the loader
is responsible for flipping the raw value into `measured_ddg` so that negative
means stabilising. NEVER assume — verify against each dataset's README and store
what you did.

Predictor scores live in their own columns and are ORIENTED the same way:
"lower = predicted more stabilising", i.e. aligned with measured_ddg. Because
ESM-1v and ProteinMPNN emit log-likelihoods where *higher* = more favourable,
their raw scores are negated at scoring time so the column is aligned. Only
`rosetta_ddg` is a real energy (Rosetta Energy Units, ~kcal/mol but NOT
identical); the language-model columns are rank scores, not kcal/mol.
--------------------------------------------------------------------------
"""

from __future__ import annotations

from dataclasses import dataclass, asdict, fields
from typing import Optional

# Canonical convention tag to store in `measured_convention` once converted.
CANON_CONVENTION = "ddG(fold): negative = stabilising"

# Default threshold (kcal/mol, canonical convention) for calling a mutation a
# stabiliser. Precision@K scores against this positive class.
STABILISER_THRESHOLD = -0.5


@dataclass
class Variant:
    # --- identity / key -------------------------------------------------
    dataset: str                 # "S669" | "Ssym" | ...
    protein_id: str              # stable id used as the join key (e.g. UniProt or dataset id)
    pdb_id: Optional[str] = None # 4-letter PDB used for structure-based stages
    chain: Optional[str] = None
    wt_aa: str = ""              # 1-letter wild-type residue
    mut_aa: str = ""             # 1-letter mutant residue
    # Numbering is the #1 source of silent bugs: keep BOTH and reconcile.
    pos_pdb: Optional[int] = None      # residue number as it appears in the PDB file
    pos_uniprot: Optional[int] = None  # residue number in the UniProt/canonical sequence

    # --- measured ground truth -----------------------------------------
    measured_ddg: Optional[float] = None       # kcal/mol, CANONICAL convention (neg = stabilising)
    measured_convention: str = ""              # what the raw file used, before conversion

    # --- predictor outputs (all oriented: lower = more stabilising) -----
    esm1v_score: Optional[float] = None    # negated ESM-1v masked-marginal log-ratio
    mpnn_score: Optional[float] = None     # negated ProteinMPNN delta log-odds
    rosetta_ddg: Optional[float] = None    # cartesian_ddg, Rosetta Energy Units
    esmfold_rmsd: Optional[float] = None   # WT vs mutant ESMFold CA-RMSD (self-consistency)

    # --- pipeline bookkeeping ------------------------------------------
    stage1_pass: Optional[bool] = None     # survived ESM-1v triage?
    combined_score: Optional[float] = None # final cascade score (lower = more stabilising)
    predicted_rank: Optional[int] = None   # 1 = most stabilising

    # --- provenance -----------------------------------------------------
    is_reverse: bool = False               # Ssym: True for the B->A reverse mutation
    pair_id: Optional[str] = None          # links a forward/reverse Ssym pair

    @property
    def key(self) -> str:
        """Stable join key across stages."""
        return f"{self.protein_id}:{self.wt_aa}{self.pos_pdb}{self.mut_aa}"

    def as_row(self) -> dict:
        return asdict(self)


# Column order for the on-disk table (CSV/Parquet). Keep in sync with Variant.
COLUMNS = [f.name for f in fields(Variant)]


def variants_to_frame(variants):
    """List[Variant] -> pandas.DataFrame with the canonical column order."""
    import pandas as pd
    return pd.DataFrame([v.as_row() for v in variants], columns=COLUMNS)


if __name__ == "__main__":
    v = Variant(
        dataset="S669", protein_id="P0A7Y4", pdb_id="1STN", chain="A",
        wt_aa="I", mut_aa="V", pos_pdb=92, pos_uniprot=92,
        measured_ddg=-1.2, measured_convention="raw: destabilising>0 (flipped)",
    )
    print("key:", v.key)
    print("columns:", COLUMNS)
    assert v.key == "P0A7Y4:I92V"
    print("schema OK")
