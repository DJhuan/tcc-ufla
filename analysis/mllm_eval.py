#!/usr/bin/env python3
"""Avalia as respostas do LLM multimodal e compara com o CLIP nos mesmos quadros.

Cruza <run-dir>/results/run1.jsonl (e run2.jsonl) com <run-dir>/private/mapping.csv.
Para cada condição (m1, m2):
  * acurácia top-1/top-2, precisão, revocação e F1 por estado, F1 macro e
    matriz de confusão (CSV + PNG), com a função evaluate() do clip_eval.py;
  * IC 95% de Wilson para a revocação de cada estado;
  * estados com revocação top-1 ≥ 50%, com a precisão ao lado;
  * comparação pareada com o CLIP (ViT-B-32 e ViT-L-14, conjuntos D e S, crop)
    nos mesmos quadros: métricas do CLIP refeitas no subconjunto e teste de
    McNemar exato no acerto top-1;
  * consistência entre rodadas (concordância do top-1 e kappa de Cohen);
  * respostas inválidas e quadros sem resposta.

As métricas usam os quadros com resposta válida. Quadros com resposta inválida
ou sem resposta são contados à parte, e a acurácia "inválida = erro" também é
informada.

Saídas em <out>/ (padrão sandbox/mllm/), com um resumo em RESUMO.md.

Uso (no ambiente sandbox/.venv-clip):
    python analysis/mllm_eval.py
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from clip_eval import evaluate
from protvr_log import STATES

REPO = Path(__file__).resolve().parents[1]
CLIP_CONFIGS = [(m, s) for m in ("ViT-B-32", "ViT-L-14") for s in ("D", "S")]


def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    den = 1 + z * z / n
    center = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, center - half), min(1.0, center + half))


def mcnemar_exact(a_right: np.ndarray, b_right: np.ndarray) -> dict:
    from scipy.stats import binomtest

    b = int(np.sum(a_right & ~b_right))   # só A acerta
    c = int(np.sum(~a_right & b_right))   # só B acerta
    p = 1.0 if b + c == 0 else float(binomtest(b, b + c, 0.5).pvalue)
    return {"only_llm_correct": b, "only_clip_correct": c, "p_value": p}


def load_jsonl(path: Path) -> pd.DataFrame:
    """Última linha com status ok/invalid de cada quadro."""
    if not path.exists():
        return pd.DataFrame(columns=["anon", "status", "top1", "top2"])
    recs = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    recs = [r for r in recs if r.get("status") in ("ok", "invalid")]
    df = pd.DataFrame(recs)
    if df.empty:
        return pd.DataFrame(columns=["anon", "status", "top1", "top2"])
    return df.drop_duplicates("anon", keep="last")


def one_hot(top1: pd.Series, top2: pd.Series) -> np.ndarray:
    """Pseudo-probabilidades (1 para top1, 0,5 para top2) para reaproveitar evaluate()."""
    probs = np.zeros((len(top1), len(STATES)))
    for i, (a, b) in enumerate(zip(top1, top2)):
        probs[i, STATES.index(a)] = 1.0
        probs[i, STATES.index(b)] = 0.5
    return probs


def fmt_pct(x: float) -> str:
    return "—" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{100 * x:.1f}%"


def md_table(df: pd.DataFrame) -> str:
    cols = list(df.columns)
    lines = ["| " + " | ".join(map(str, cols)) + " |", "|" + "|".join("---" for _ in cols) + "|"]
    for row in df.itertuples(index=False):
        lines.append("| " + " | ".join(str(v) for v in row) + " |")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-dir", type=Path, default=Path.home() / "protvr_mllm_run")
    parser.add_argument("--clip-results", type=Path, default=REPO / "sandbox/real/results",
                        help="resultados do CLIP no modo crop (padrão: sandbox/real/results)")
    parser.add_argument("--out", type=Path, default=REPO / "sandbox/mllm")
    args = parser.parse_args()

    run_dir = args.run_dir.expanduser().resolve()
    mapping = pd.read_csv(run_dir / "private/mapping.csv")
    mapping["condition"] = mapping["condition"].astype(str)
    run1 = load_jsonl(run_dir / "results/run1.jsonl")
    run2 = load_jsonl(run_dir / "results/run2.jsonl")
    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    df = mapping.merge(run1[["anon", "status", "top1", "top2"]], on="anon", how="left")
    df["status"] = df["status"].fillna("missing")

    summary_rows, crit_rows, mcnemar_rows, clip_rows, count_rows = [], [], [], [], []
    for cond in sorted(df["condition"].unique()):
        sub = df[df["condition"] == cond].copy()
        valid = sub[sub["status"] == "ok"].sort_values("frame").reset_index(drop=True)
        n_inv = int((sub["status"] == "invalid").sum())
        n_miss = int((sub["status"] == "missing").sum())
        count_rows.append({"condition": cond, "sample": len(sub), "valid": len(valid),
                           "invalid": n_inv, "missing": n_miss})
        if valid.empty:
            continue

        labels = valid[["frame", "file", "video_time_s", "state"]]
        metrics = evaluate(labels, one_hot(valid["top1"], valid["top2"]), out / cond,
                           f"LLM | {cond} (n={len(valid)})")
        per_state = pd.read_csv(out / cond / "per_state.csv")
        rows = []
        for r in per_state.itertuples():
            k = int(((valid["state"] == r.state) & (valid["top1"] == r.state)).sum())
            lo, hi = wilson(k, int(r.support))
            rows.append({"state": r.state, "recall": r.recall, "recall_ci_low": lo, "recall_ci_high": hi,
                         "precision": r.precision, "f1": r.f1, "support": int(r.support),
                         "meets_criterion": bool(r.meets_criterion)})
        ci = pd.DataFrame(rows)
        ci.to_csv(out / cond / "per_state_ci.csv", index=False)
        for r in rows:
            crit_rows.append({"condition": cond, **r})

        summary_rows.append({
            "classifier": "LLM", "condition": cond, "n_frames": metrics["n_frames"],
            "accuracy_top1": metrics["accuracy_top1"], "accuracy_top2": metrics["accuracy_top2"],
            "f1_macro": metrics["f1_macro"],
            "accuracy_top1_invalid_as_error": float((sub["top1"] == sub["state"]).sum() / len(sub)),
            "states_meeting_criterion": " ".join(metrics["states_meeting_criterion"]),
        })

        # Comparação pareada com o CLIP nos mesmos quadros
        llm_right = (valid["top1"] == valid["state"]).to_numpy()
        for model, pset in CLIP_CONFIGS:
            pred_path = args.clip_results / model / pset / cond / "predictions.csv"
            if not pred_path.exists():
                print(f"aviso: {pred_path} não encontrado; pulando.", file=sys.stderr)
                continue
            clip = pd.read_csv(pred_path)
            paired = valid[["file", "frame", "video_time_s", "state"]].merge(
                clip.drop(columns=["frame", "video_time_s"]), on="file", how="left", suffixes=("", "_clip"))
            if paired["pred_top1"].isna().any():
                print(f"erro: quadros da amostra ausentes em {pred_path}", file=sys.stderr)
                return 1
            if not (paired["state"] == paired["state_clip"]).all():
                print(f"erro: rótulos divergentes entre mapping e {pred_path}", file=sys.stderr)
                return 1
            probs = paired[[f"p_{s}" for s in STATES]].to_numpy()
            cdir = out / "clip_subset" / model / pset / cond
            cm = evaluate(paired[["frame", "file", "video_time_s", "state"]], probs, cdir,
                          f"{model} | {pset} | {cond} | subconjunto (n={len(paired)})")
            clip_rows.append({"classifier": f"CLIP {model} {pset}", "condition": cond, "n_frames": cm["n_frames"],
                              "accuracy_top1": cm["accuracy_top1"], "accuracy_top2": cm["accuracy_top2"],
                              "f1_macro": cm["f1_macro"], "accuracy_top1_invalid_as_error": float("nan"),
                              "states_meeting_criterion": " ".join(cm["states_meeting_criterion"])})
            clip_right = (paired["pred_top1"] == paired["state"]).to_numpy()
            mc = mcnemar_exact(llm_right, clip_right)
            mcnemar_rows.append({"condition": cond, "clip": f"{model} {pset}", "n": len(paired),
                                 "llm_top1": llm_right.mean(), "clip_top1": clip_right.mean(), **mc})

    summary = pd.DataFrame(summary_rows + clip_rows)
    summary.to_csv(out / "summary.csv", index=False)
    crit = pd.DataFrame(crit_rows)
    crit.to_csv(out / "criterion.csv", index=False)
    mcn = pd.DataFrame(mcnemar_rows)
    mcn.to_csv(out / "mcnemar.csv", index=False)
    counts = pd.DataFrame(count_rows)
    counts.to_csv(out / "counts.csv", index=False)

    # Consistência entre rodadas
    rep = mapping[mapping["in_run2"]].merge(run1[["anon", "status", "top1"]], on="anon", how="left") \
        .merge(run2[["anon", "status", "top1"]] if not run2.empty else pd.DataFrame(columns=["anon", "status", "top1"]),
               on="anon", how="left", suffixes=("_r1", "_r2"))
    both = rep[(rep["status_r1"] == "ok") & (rep["status_r2"] == "ok")]
    consistency = {"n_run2_sample": int(len(rep)), "n_both_valid": int(len(both)),
                   "n_run2_invalid": int((rep["status_r2"] == "invalid").sum()),
                   "n_run2_missing": int(rep["status_r2"].isna().sum())}
    if len(both):
        from sklearn.metrics import cohen_kappa_score

        consistency["agreement_top1"] = float((both["top1_r1"] == both["top1_r2"]).mean())
        consistency["cohen_kappa"] = float(cohen_kappa_score(both["top1_r1"], both["top1_r2"], labels=STATES))
        consistency["accuracy_top1_run1"] = float((both["top1_r1"] == both["state"]).mean())
        consistency["accuracy_top1_run2"] = float((both["top1_r2"] == both["state"]).mean())
    (out / "consistency.json").write_text(json.dumps(consistency, indent=2), encoding="utf-8")

    # Metadados
    sessions_path = run_dir / "results/sessions.jsonl"
    sessions = [json.loads(l) for l in sessions_path.read_text().splitlines() if l.strip()] if sessions_path.exists() else []
    sessions = [s for s in sessions if s.get("mode") != "pilot"]
    allrecs = pd.concat([run1.assign(_run="run1"), run2.assign(_run="run2")], ignore_index=True) \
        if not run2.empty else run1.assign(_run="run1")
    reported = sorted({m for att in allrecs.get("attempts", []) for a in att for m in a.get("models_reported", [])}) \
        if "attempts" in allrecs else []
    meta = {
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "model_requested": sorted(allrecs["model"].dropna().unique().tolist()) if "model" in allrecs else [],
        "models_reported_by_api": reported,
        "claude_versions": sorted(allrecs["claude_version"].dropna().unique().tolist()) if "claude_version" in allrecs else [],
        "effort": sorted(allrecs["effort"].dropna().unique().tolist()) if "effort" in allrecs else [],
        "template_sha256": sorted(allrecs["template_sha256"].dropna().unique().tolist()) if "template_sha256" in allrecs else [],
        "system_prompt_sha256": sorted(allrecs["system_prompt_sha256"].dropna().unique().tolist()) if "system_prompt_sha256" in allrecs else [],
        "first_call": allrecs["started_at"].min() if "started_at" in allrecs and len(allrecs) else None,
        "last_call": allrecs["finished_at"].max() if "finished_at" in allrecs and len(allrecs) else None,
        "n_sessions": len(sessions),
        "run1_completed": int((run1["status"].isin(["ok", "invalid"])).sum()) if len(run1) else 0,
        "run1_total": int(len(mapping)),
        "run2_completed": int((run2["status"].isin(["ok", "invalid"])).sum()) if len(run2) else 0,
        "run2_total": int(mapping["in_run2"].sum()),
    }
    (out / "metadata.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    # RESUMO.md — ordem pedida para o texto do TCC; o resto vai para o apêndice.
    main_clip = "CLIP ViT-B-32 S"

    def criterion_cell(per_state_csv: Path) -> str:
        if not per_state_csv.exists():
            return "—"
        ps = pd.read_csv(per_state_csv)
        hits = ps[ps["meets_criterion"].astype(bool)]
        if hits.empty:
            return "nenhum"
        return ", ".join(f"{r.state} (rev. {fmt_pct(r.recall)}, prec. {fmt_pct(r.precision)})" for r in hits.itertuples())

    md = ["# Análise complementar com LLM multimodal (Claude)", ""]
    md.append(f"Gerado em {meta['generated_at']} por `analysis/mllm_eval.py`.")

    # 1. Quadros classificados e inválidos
    n_valid, n_inv, n_miss = int(counts["valid"].sum()), int(counts["invalid"].sum()), int(counts["missing"].sum())
    md += ["", "## 1. Quadros classificados", ""]
    md.append(f"- Classificados: **{n_valid} de {meta['run1_total']}**")
    md.append(f"- Respostas inválidas (após 2 novas tentativas): {n_inv}")
    md.append(f"- Sem resposta (execução não concluída ou erro): {n_miss}")
    md += ["", md_table(counts.rename(columns={"condition": "condição", "sample": "amostra", "valid": "classificados",
                                                "invalid": "inválidas", "missing": "sem resposta"})), ""]

    # 2. Tabela principal
    md += ["## 2. Resultado principal", "",
           f"Claude e {main_clip} (crop) nos mesmos quadros. Critério do TCC: revocação top-1 ≥ 50% "
           "(acaso = 20%), com a precisão ao lado.", ""]
    rows = []
    for cond in sorted(df["condition"].unique()):
        for clf, ps_path in (("Claude", out / cond / "per_state.csv"),
                             (main_clip, out / "clip_subset" / "ViT-B-32" / "S" / cond / "per_state.csv")):
            r = summary[(summary["classifier"] == ("LLM" if clf == "Claude" else clf)) & (summary["condition"] == cond)]
            if r.empty:
                continue
            r = r.iloc[0]
            rows.append({"condição": cond, "classificador": clf, "n": int(r["n_frames"]),
                         "top-1": fmt_pct(r["accuracy_top1"]), "top-2": fmt_pct(r["accuracy_top2"]),
                         "F1 macro": f"{r['f1_macro']:.3f}", "estados com revocação ≥ 50%": criterion_cell(ps_path)})
    md += [md_table(pd.DataFrame(rows)) if rows else "Sem respostas válidas.", ""]

    # 3. Precisão e revocação por estado (Claude)
    if not crit.empty:
        md += ["## 3. Precisão e revocação por estado (Claude)", ""]
        wide = pd.DataFrame({"estado": STATES})
        for cond in sorted(crit["condition"].unique()):
            c = crit[crit["condition"] == cond].set_index("state")
            wide[f"{cond} precisão"] = [fmt_pct(c.loc[s, "precision"]) for s in STATES]
            wide[f"{cond} revocação"] = [fmt_pct(c.loc[s, "recall"]) for s in STATES]
        md += [md_table(wide), ""]

    # 4. Matriz de confusão (Claude)
    md += ["## 4. Matriz de confusão (Claude)", "", "Linhas = estado real; colunas = top-1 predito.", ""]
    for cond in sorted(df["condition"].unique()):
        cm_path = out / cond / "confusion.csv"
        if not cm_path.exists():
            continue
        cm = pd.read_csv(cm_path, index_col=0)
        cm.index = [i.replace("true_", "") for i in cm.index]
        cm.columns = [c.replace("pred_", "") for c in cm.columns]
        cm.insert(0, "real \\ predito", cm.index)
        md += [f"### {cond}", "", md_table(cm), "", f"Figura: `{cond}/confusion.png`", ""]

    # 5. Rodada dupla
    md += ["## 5. Rodada dupla (m1, 10 quadros por estado)", ""]
    if "agreement_top1" in consistency:
        md.append(f"Respostas top-1 iguais entre as duas rodadas: **{fmt_pct(consistency['agreement_top1'])}** "
                  f"({consistency['n_both_valid']} quadros com resposta válida nas duas).")
    else:
        md.append("Rodada 2 não concluída.")
    md.append("")

    # 6. Metadados
    md += ["## 6. Metadados", ""]
    md.append(f"- Modelo: {', '.join(meta['model_requested']) or '—'} "
              f"(informado pela API: {', '.join(meta['models_reported_by_api']) or '—'}); esforço: {', '.join(meta['effort']) or '—'}")
    md.append(f"- Claude Code: {', '.join(meta['claude_versions']) or '—'}")
    md.append(f"- Chamadas entre {meta['first_call']} e {meta['last_call']}")
    md.append(f"- SHA-256 da pergunta (modelo, com as 5 linhas de estado): `{', '.join(meta['template_sha256']) or '—'}`")
    md.append(f"- SHA-256 do system prompt: `{', '.join(meta['system_prompt_sha256']) or '—'}`")
    md.append(f"- Amostra concluída: rodada 1 {meta['run1_completed']}/{meta['run1_total']}; "
              f"rodada 2 {meta['run2_completed']}/{meta['run2_total']}")
    md.append("")

    # Apêndice
    md += ["---", "", "## Apêndice: análises adicionais não usadas no texto", ""]
    if not crit.empty:
        md += ["### A.1 Revocação por estado com IC 95% de Wilson (Claude)", ""]
        t = pd.DataFrame({
            "condição": crit["condition"], "estado": crit["state"], "revocação": crit["recall"].map(fmt_pct),
            "IC 95%": [f"{fmt_pct(a)} – {fmt_pct(b)}" for a, b in zip(crit["recall_ci_low"], crit["recall_ci_high"])],
            "n": crit["support"],
        })
        md += [md_table(t), ""]
    if not mcn.empty:
        t = mcn.copy()
        t["llm_top1"] = t["llm_top1"].map(fmt_pct)
        t["clip_top1"] = t["clip_top1"].map(fmt_pct)
        t["p_value"] = t["p_value"].map(lambda p: f"{p:.4f}" if p >= 0.001 else f"{p:.1e}")
        t = t.rename(columns={"condition": "condição", "clip": "CLIP (crop)", "llm_top1": "Claude top-1",
                              "clip_top1": "CLIP top-1", "only_llm_correct": "só Claude acerta",
                              "only_clip_correct": "só CLIP acerta", "p_value": "p (McNemar exato)"})
        md += ["### A.2 McNemar no acerto top-1 (Claude × CLIP, mesmos quadros)", "", md_table(t), ""]
    md += ["### A.3 Kappa de Cohen entre as rodadas", ""]
    md.append(f"κ = {consistency['cohen_kappa']:.3f}" if "cohen_kappa" in consistency else "Rodada 2 não concluída.")
    md.append("")
    (out / "RESUMO.md").write_text("\n".join(md), encoding="utf-8")
    print(f"resultados em {out}; resumo em {out / 'RESUMO.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
