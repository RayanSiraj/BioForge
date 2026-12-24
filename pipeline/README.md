# BioForge stability benchmark pipeline

A retrospective benchmark of the BioForge two-stage variant-triage pipeline on
experimentally measured ΔΔG datasets (S669, Ssym), with per-component baselines.

**Honesty notes (keep these on the board):**
- This pipeline and its structural stages were built in **January 2026**. The
  IsPETase predictions it produces are locked in January 2026 and are
  *prospective* (no mutant wet-lab data yet). The S669/Ssym benchmark is
  *retrospective method validation* — it tests whether the pipeline ranks known
  stabilisers, not whether it predicted PETase in advance.
- **Leakage differs per model** and is reported per-model, not hidden:
  Rosetta (physics, no training — leakage-free anchor), ESM-1v (self-supervised
  on UniProt *sequences*), ProteinMPNN (trained on PDB *structures*).

## Sign convention (fixed project-wide)
`ddG < 0` = stabilising. All datasets are converted into this on load; all
predictor columns are oriented "lower = more stabilising". See `schema.py`.

## Which metric for which predictor
- **spearman, precision@K** — valid for every predictor (rank-based). **P@K is
  the headline**: the job is finding rare stabilisers.
- **rmse** — only for Rosetta (real energy units). Language-model scores are not
  kcal/mol; RMSE on them needs cross-validated calibration.

## Layout
```
bioforge_bench/
  schema.py        canonical Variant record + columns          [done, tested]
  metrics.py       spearman/pearson/rmse/precision@K/antisym    [done, tested]
  datasets/        s669.py, ssym.py loaders                     [todo — needs downloads]
  stage1_esm.py    ESM-1v masked-marginal (local, free)         [todo]
  stage2_mpnn.py   ProteinMPNN Δlog-odds                        [todo]
  stage2_rosetta.py PyRosetta cartesian_ddg                     [todo — needs license]
  esmfold_rmsd.py  WT/mutant fold self-consistency              [stretch]
  combine.py       cascade + combined score                     [todo]
  plots.py         scatter / precision@K / antisymmetry figures [todo]
notebooks/         Colab drivers, one per phase
```

## Run the tested pieces
```bash
pip install -r requirements.txt
python -m bioforge_bench.schema      # schema smoke test
python -m bioforge_bench.metrics     # metric self-tests on synthetic data
```

## Data sources
- **S669** — Zenodo 7568094 (`S669.zip`; WT + mutant structures). Pancotti et al. 2022, *Brief. Bioinform.* bbab555.
- **Ssym** — VariBench stability page (`bty348_dataset`; 171 fwd + 171 rev). Pucci et al. 2018, *Bioinformatics* bty348.
