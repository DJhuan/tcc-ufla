#!/usr/bin/env python3
"""Prepara a análise complementar com LLM multimodal (sorteio e cópia anônima).

Roda uma única vez, antes de qualquer chamada ao modelo:

  * lê os labels.csv BALANCEADOS já usados no CLIP (m1: 46/estado; m2: 51/estado);
  * sorteia --per-state quadros por estado em cada condição (padrão 30,
    semente 42, via DataFrame.sample como no label_frames.py);
  * dentro da amostra da condição --repeat-condition (padrão m1), sorteia
    --repeat-per-state quadros por estado (padrão 10, semente 43) para a
    segunda rodada (consistência);
  * copia os bytes de cada quadro, sem recodificar, para
    <run-dir>/frames/<8 hex>.jpg (nome anônimo e aleatório);
  * grava em <run-dir>/private/:
        mapping.csv      anon → quadro original, condição, rótulo, sha256
        queue_run1.csv   ordem das chamadas da rodada 1 (rodízio condição × estado)
        queue_run2.csv   idem, rodada 2
        prepare.json     parâmetros e data

Se <run-dir>/private/mapping.csv já existir, o script se recusa a rodar: a
amostra é fixada antes das chamadas e não pode ser alterada depois.

Uso (no ambiente sandbox/.venv-clip):
    python analysis/mllm_prepare.py
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import secrets
import shutil
import sys
from pathlib import Path

import pandas as pd

from protvr_log import STATES

REPO = Path(__file__).resolve().parents[1]
DEFAULT_LABELS = [REPO / "sandbox/real/labels/m1/labels.csv", REPO / "sandbox/real/labels/m2/labels.csv"]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def round_robin(groups: list[tuple[str, list[str]]]) -> list[tuple[str, str]]:
    """Intercala as listas: g1[0], g2[0], ..., g1[1], g2[1], ..."""
    out = []
    longest = max(len(items) for _, items in groups)
    for i in range(longest):
        for name, items in groups:
            if i < len(items):
                out.append((name, items[i]))
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--labels", type=Path, nargs="+", default=DEFAULT_LABELS)
    parser.add_argument("--run-dir", type=Path, default=Path.home() / "protvr_mllm_run")
    parser.add_argument("--per-state", type=int, default=30)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--repeat-condition", default="m1")
    parser.add_argument("--repeat-per-state", type=int, default=10)
    parser.add_argument("--repeat-seed", type=int, default=43)
    args = parser.parse_args()

    run_dir = args.run_dir.expanduser().resolve()
    frames_dir = run_dir / "frames"
    private_dir = run_dir / "private"
    if (private_dir / "mapping.csv").exists():
        print(f"erro: {private_dir / 'mapping.csv'} já existe. A amostra não pode ser refeita.\n"
              "Se tiver certeza de que nenhuma chamada foi feita, apague a pasta à mão.", file=sys.stderr)
        return 1
    if frames_dir.exists() and any(frames_dir.iterdir()):
        print(f"erro: {frames_dir} não está vazia.", file=sys.stderr)
        return 1
    try:
        run_dir.relative_to(REPO)
        print(f"erro: {run_dir} está dentro do repositório; use uma pasta fora dele.", file=sys.stderr)
        return 1
    except ValueError:
        pass

    labels = pd.concat([pd.read_csv(p) for p in args.labels], ignore_index=True)
    labels["condition"] = labels["condition"].astype(str)
    conditions = sorted(labels["condition"].unique())

    # 1. Sorteio principal
    parts = []
    for cond in conditions:
        for state in STATES:
            pool = labels[(labels["condition"] == cond) & (labels["state"] == state)]
            if len(pool) < args.per_state:
                print(f"erro: {cond}/{state} tem só {len(pool)} quadros (< {args.per_state}).", file=sys.stderr)
                return 1
            parts.append(pool.sample(n=args.per_state, random_state=args.seed))
    sample = pd.concat(parts, ignore_index=True)

    # 2. Sorteio da segunda rodada, dentro da amostra
    rep_parts = []
    for state in STATES:
        pool = sample[(sample["condition"] == args.repeat_condition) & (sample["state"] == state)]
        rep_parts.append(pool.sample(n=args.repeat_per_state, random_state=args.repeat_seed))
    repeat_files = set(pd.concat(rep_parts)["file"])
    sample["in_run2"] = sample["file"].isin(repeat_files)

    # 3. Nomes anônimos (aleatórios de verdade, sem relação com a semente)
    names: set[str] = set()
    anon = []
    for _ in range(len(sample)):
        while (name := secrets.token_hex(4)) in names:
            pass
        names.add(name)
        anon.append(name)
    sample["anon"] = anon

    # 4. Cópia
    frames_dir.mkdir(parents=True, exist_ok=True)
    private_dir.mkdir(parents=True, exist_ok=True)
    hashes = []
    for row in sample.itertuples():
        src = Path(row.file)
        if src.suffix.lower() not in {".jpg", ".jpeg"}:
            print(f"erro: formato inesperado: {src}", file=sys.stderr)
            return 1
        dst = frames_dir / f"{row.anon}.jpg"
        shutil.copyfile(src, dst)
        h = sha256_file(dst)
        if h != sha256_file(src):
            print(f"erro: cópia divergente: {src}", file=sys.stderr)
            return 1
        hashes.append(h)
    sample["sha256"] = hashes

    mapping = sample[["anon", "file", "frame", "video_time_s", "condition", "state", "in_run2", "sha256"]]
    mapping.sort_values(["condition", "state", "anon"]).to_csv(private_dir / "mapping.csv", index=False)

    # 5. Filas em rodízio: m1-E1, m2-E1, m1-E2, m2-E2, ...
    def queue(df: pd.DataFrame, conds: list[str]) -> pd.DataFrame:
        groups = []
        for state in STATES:
            for cond in conds:
                items = sorted(df[(df["condition"] == cond) & (df["state"] == state)]["anon"])
                groups.append((f"{cond}-{state}", items))
        rows = round_robin(groups)
        return pd.DataFrame([{"position": i, "anon": a, "group": g} for i, (g, a) in enumerate(rows)])

    q1 = queue(sample, conditions)
    q2 = queue(sample[sample["in_run2"]], [args.repeat_condition])
    q1.to_csv(private_dir / "queue_run1.csv", index=False)
    q2.to_csv(private_dir / "queue_run2.csv", index=False)

    meta = {
        "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "labels": [str(p) for p in args.labels],
        "per_state": args.per_state,
        "seed": args.seed,
        "repeat_condition": args.repeat_condition,
        "repeat_per_state": args.repeat_per_state,
        "repeat_seed": args.repeat_seed,
        "n_run1": len(q1),
        "n_run2": len(q2),
        "pool_sizes": labels.groupby(["condition", "state"]).size().rename("n").reset_index().to_dict("records"),
    }
    (private_dir / "prepare.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

    # 6. Conferência da pasta de trabalho
    extras = [p.name for p in frames_dir.iterdir() if p.suffix != ".jpg" or not p.is_file()]
    if extras:
        print(f"erro: {frames_dir} contém arquivos que não são imagens: {extras}", file=sys.stderr)
        return 1

    print("amostra por condição × estado (rodada 1):")
    print(sample.groupby(["condition", "state"]).size().unstack(fill_value=0).to_string())
    print("\nrodada 2 (consistência):")
    print(sample[sample["in_run2"]].groupby(["condition", "state"]).size().unstack(fill_value=0).to_string())
    print(f"\n{len(q1)} quadros copiados para {frames_dir}")
    print(f"mapeamento e filas em {private_dir}")
    print("primeiras posições da fila 1:", ", ".join(q1["group"].head(6)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
