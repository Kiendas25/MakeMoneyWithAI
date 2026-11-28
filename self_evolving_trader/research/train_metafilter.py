"""Train and validate the meta-filter; export it for pure-Python inference.

Splits are by time AND by genome:
  train : entries before T1 (first 60% of time), genome pool A
  val   : T1..T2 (next 20%), pool A            -> picks the threshold
  test  : after T2 (last 20%), pool B          -> genomes never seen, future never seen

The exported JSON carries the validation/test numbers, so whoever loads it
can see what it was trusted on.

    python research/train_metafilter.py --data meta_1h.csv --out metafilter_1h.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.ensemble import GradientBoostingClassifier, GradientBoostingRegressor
from sklearn.metrics import roc_auc_score

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crypto_agent.strategy.metafilter import FEATURES  # noqa: E402


def keep_stats(df, p, thr):
    kept = df[p >= thr]
    return {
        "n": int(len(df)), "kept": int(len(kept)),
        "kept_frac": round(len(kept) / max(1, len(df)), 4),
        "mean_pnl_all": round(float(df.pnl_pct.mean()), 6),
        "mean_pnl_kept": round(float(kept.pnl_pct.mean()), 6) if len(kept) else None,
        "win_all": round(float(df.win.mean()), 4),
        "win_kept": round(float(kept.win.mean()), 4) if len(kept) else None,
        "sum_pnl_all": round(float(df.pnl_pct.sum()), 4),
        "sum_pnl_kept": round(float(kept.pnl_pct.sum()), 4),
    }


def export_trees(model, X0=None):
    trees = []
    for est in model.estimators_[:, 0]:
        t = est.tree_
        leaf = t.children_left == -1
        trees.append({
            "f": [int(-1 if leaf[n] else t.feature[n]) for n in range(t.node_count)],
            "t": [float(t.threshold[n]) for n in range(t.node_count)],
            "l": [int(t.children_left[n]) for n in range(t.node_count)],
            "r": [int(t.children_right[n]) for n in range(t.node_count)],
            "v": [float(t.value[n][0][0] * model.learning_rate) for n in range(t.node_count)],
        })
    if hasattr(model.init_, "class_prior_"):
        prior = model.init_.class_prior_[1]
        base = float(np.log(prior / (1 - prior)))
    else:
        base = float(model._raw_predict_init(X0[:1])[0, 0])
    return base, trees


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--trees", type=int, default=300)
    ap.add_argument("--depth", type=int, default=3)
    ap.add_argument("--max-train", type=int, default=400_000)
    ap.add_argument("--kind", choices=["classifier", "regression"], default="regression")
    ap.add_argument("--min-keep", type=float, default=0.10)
    a = ap.parse_args()

    df = pd.read_csv(a.data)
    ts = df.entry_ts
    t1, t2 = ts.quantile(0.6), ts.quantile(0.8)
    tr = df[(ts < t1) & (df["pool"] == "A")]
    va = df[(ts >= t1) & (ts < t2) & (df["pool"] == "A")]
    te_b = df[(ts >= t2) & (df["pool"] == "B")]
    te_a = df[(ts >= t2) & (df["pool"] == "A")]
    if len(tr) > a.max_train:
        tr = tr.sample(a.max_train, random_state=0)
    print(f"rows train {len(tr)} val {len(va)} testB {len(te_b)} testA {len(te_a)}; "
          f"base win rate train {tr.win.mean():.3f}", flush=True)

    t0 = time.time()
    if a.kind == "classifier":
        model = GradientBoostingClassifier(n_estimators=a.trees, max_depth=a.depth,
                                           learning_rate=0.05, subsample=0.5,
                                           min_samples_leaf=200, random_state=0)
        model.fit(tr[FEATURES].values, tr.win.values)
        pred = lambda d: model.predict_proba(d[FEATURES].values)[:, 1]  # noqa: E731
    else:
        # Predict the trade's net return itself. A win-probability model learns
        # to pick tight-target trades that win often and earn little.
        model = GradientBoostingRegressor(loss="huber", n_estimators=a.trees, max_depth=a.depth,
                                          learning_rate=0.05, subsample=0.5,
                                          min_samples_leaf=300, random_state=0)
        model.fit(tr[FEATURES].values, tr.pnl_pct.clip(-0.05, 0.05).values)
        pred = lambda d: model.predict(d[FEATURES].values)  # noqa: E731
    print(f"fit {time.time() - t0:.0f}s", flush=True)

    p_va, p_tb, p_ta = pred(va), pred(te_b), pred(te_a)

    # Threshold: most total net return on validation while keeping enough trades.
    best = None
    for q in np.linspace(0.0, 1.0 - a.min_keep, 46):
        thr = float(np.quantile(p_va, q))
        s = keep_stats(va, p_va, thr)
        if s["mean_pnl_kept"] is None:
            continue
        if best is None or s["sum_pnl_kept"] > best[1]["sum_pnl_kept"]:
            best = (thr, s)
    thr = best[0]
    report = {
        "kind": a.kind,
        "auc_val": round(float(roc_auc_score(va.win, p_va)), 4),
        "auc_test_new_genomes": round(float(roc_auc_score(te_b.win, p_tb)), 4),
        "auc_test_seen_genomes": round(float(roc_auc_score(te_a.win, p_ta)), 4),
        "spearman_pnl_test_new": round(float(spearmanr(p_tb, te_b.pnl_pct).correlation), 4),
        "threshold": thr,
        "val": best[1],
        "test_new_genomes": keep_stats(te_b, p_tb, thr),
        "test_seen_genomes": keep_stats(te_a, p_ta, thr),
        "split_ts": [int(t1), int(t2)],
        "rows": {"train": len(tr), "val": len(va), "test_b": len(te_b)},
    }
    imp = sorted(zip(FEATURES, model.feature_importances_), key=lambda x: -x[1])[:10]
    report["top_features"] = [[k, round(float(v), 4)] for k, v in imp]
    print(json.dumps(report, indent=2), flush=True)

    base, trees = export_trees(model, tr[FEATURES].values)
    spec = {"kind": a.kind, "features": FEATURES, "base_score": base, "threshold": thr, "trees": trees,
            "validation": report, "trained_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "source": Path(a.data).name}
    Path(a.out).write_text(json.dumps(spec))
    # Self-check: the pure-Python evaluator must agree with sklearn.
    from crypto_agent.strategy.metafilter import MetaFilter
    mf = MetaFilter(spec)
    sample = te_b.head(500)
    py = np.array([mf.score(dict(zip(FEATURES, row))) for row in sample[FEATURES].values])
    sk = pred(sample)
    err = float(np.max(np.abs(py - sk)))
    print(f"pure-python vs sklearn max abs diff: {err:.2e}", flush=True)
    assert err < 1e-6, "exported trees disagree with sklearn"


if __name__ == "__main__":
    main()
