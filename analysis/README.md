# Scripts de análise do ProtVR

Scripts em Python 3 para os dois experimentos do TCC:

- avaliação zero-shot com CLIP dos quadros gravados no Quest Pro;
- resumo de desempenho a partir das amostras por quadro gravadas pela própria
  aplicação (`?perf=1`).

O passo a passo completo, com os parâmetros de URL e o formato do log, está em
[`docs/INSTRUMENTACAO.md`](../docs/INSTRUMENTACAO.md).

## Instalação

```bash
cd analysis
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt        # CLIP (torch, open_clip, ...)
# ou, só para o desempenho:
pip install -r requirements-perf.txt   # pandas e numpy
```

O `ffmpeg` e o `ffprobe` precisam estar no `PATH`. O `torch` instalado pelo
`pip` é a versão padrão. Para GPU NVIDIA, siga as instruções em
<https://pytorch.org> antes de instalar o resto. Na primeira execução, o
`open_clip` baixa os pesos da OpenAI: cerca de 350 MB para o ViT-B/32 e 900 MB
para o ViT-L/14.

## Arquivos

| Arquivo | Função |
|---|---|
| `protvr_log.py` | Leitura do JSON do log (módulo usado pelos outros scripts) |
| `extract_frames.py` | Extrai quadros do vídeo a N fps e grava o horário de cada um |
| `label_frames.py` | Alinha pelo `sync`, rotula com E1–E5, descarta quadros perto de mudanças e balanceia |
| `prompts.json` | Descrições por estado: conjunto `D` (descritivo) e `S` (semântico), 3 paráfrases cada |
| `clip_eval.py` | Classificação zero-shot com CLIP e métricas por conjunto × condição × modelo |
| `perf_summary.py` | Desempenho por cenário × condição × fase (FPS, dt, cpu, quadros perdidos, chamadas de desenho) e tempos de carga |

## Experimento 1: CLIP

```bash
# 1. Quadros (2 fps por padrão)
python extract_frames.py videos/m1.mp4 --out frames/m1
python extract_frames.py videos/m2.mp4 --out frames/m2

# 2. Rótulos. --sync-video-time: instante (s) do toque no B/Y visto no vídeo
python label_frames.py --video videos/m1.mp4 --frames frames/m1 \
    --log ../logs/protvr-log-AAAA.json --sync-video-time 8.5 --out labels/m1
python label_frames.py --video videos/m2.mp4 --frames frames/m2 \
    --log ../logs/protvr-log-BBBB.json --sync-video-time 6.0 --out labels/m2

# 3. CLIP (ViT-B/32 por padrão; acrescente ViT-L-14 se quiser)
python clip_eval.py --labels labels/m1/labels.csv labels/m2/labels.csv \
    --models ViT-B-32 ViT-L-14 --out results/clip
```

Detalhes do `label_frames.py`:

- Só entram quadros dentro de uma sessão XR, entre `session-start` e
  `session-end`.
- São descartados os quadros a menos de `--guard` segundos (padrão 0,5) de uma
  mudança de estado ou do início ou fim da sessão.
- O sorteio usa `--seed 42`, salvo indicação contrária.
- A condição (`m1`/`m2`) vem do cenário registrado no log, ou de `--condition`.

O `clip_eval.py` grava os resultados em `results/clip/<modelo>/<D|S>/<m1|m2>/`:

- `metrics.json`, `per_state.csv`, `confusion.csv`, `confusion.png` e
  `predictions.csv`;
- um `results/clip/summary.csv` geral.

A coluna `meets_criterion` e o campo `states_meeting_criterion` indicam os
estados com revocação top-1 ≥ 50% (o acaso é 20%).

`--fit` controla como cada quadro chega ao CLIP:

- `crop` (padrão, usado nos resultados): o pré-processamento original do
  open_clip, que redimensiona o lado menor para 224 px e faz um corte central
  quadrado. Num vídeo 16:9, isso descarta cerca de 22% da largura de cada lado.
- `pad`: completa o quadro com preto até ficar quadrado, sem cortar nada.

`pad` serve só de controle: mostra se um estado não é reconhecido por ficar
fora do corte ou por ser pequeno demais na resolução de 224 px. O
`summary.csv` registra o modo usado na coluna `fit`.

## Análise complementar com LLM multimodal

O CLIP não reconheceu E2–E4. A hipótese é de escala: o laser tem cerca de
3 px num quadro de 1920 px e some na redução para 224 px. Esta análise envia
os mesmos quadros, em resolução original, a um LLM multimodal (Claude, via
`claude -p` do Claude Code, pelo plano de assinatura), uma chamada por quadro.
A API pode reduzir imagens grandes antes de o modelo vê-las, mas a resolução
efetiva continua muito acima dos 224 px do CLIP.

| Arquivo | Função | Ambiente |
|---|---|---|
| `mllm_prepare.py` | Sorteio estratificado, cópia anônima e mapeamento (roda uma vez) | `sandbox/.venv-clip` |
| `mllm_run.py` | Chamadas ao `claude -p`, com retomada, limite de uso e horário de corte | só biblioteca padrão |
| `mllm_eval.py` | Métricas, IC de Wilson, McNemar contra o CLIP, consistência e `RESUMO.md` | `sandbox/.venv-clip` |

### Desenho

- **Dados:** os quadros dos `labels.csv` balanceados do CLIP (m1: 46 por
  estado; m2: 51), sem o pré-processamento do CLIP.
- **Amostra:** 30 quadros por estado por condição (300), sorteados com
  `DataFrame.sample(random_state=42)`. Na amostra do m1, 10 por estado (50),
  com semente 43, para uma segunda rodada independente.
- **Cegamento:** os quadros são copiados byte a byte para
  `~/protvr_mllm_run/frames/<8 hex>.jpg`, com nomes aleatórios. O mapeamento
  fica em `~/protvr_mllm_run/private/mapping.csv`, fora da pasta de trabalho.
  A imagem vai em base64 dentro da mensagem (`--input-format stream-json`), e a
  chamada roda sem nenhuma ferramenta (`--tools ""`, além de
  `--disallowedTools` com as ferramentas de arquivo, shell e web). O modelo não
  tem como ler arquivos.
- **Configuração local:** `--safe-mode` (sem CLAUDE.md, skills, plugins, hooks
  e MCP), `--disable-slash-commands` (sem as skills e comandos embutidos),
  `--strict-mcp-config` sem servidores e `--no-session-persistence`.
  Cada chamada é um processo novo, sem `--continue`/`--resume`.
- **Modelo e prompt:**
  - `--model claude-sonnet-5-5` e `--effort medium`;
  - system prompt neutro e fixo (`--system-prompt`), no lugar do padrão do
    Claude Code, que é voltado para programação e muda entre versões;
  - pergunta fixa, com a ordem dos estados embaralhada por quadro (semente =
    nome anônimo em hexadecimal). A ordem fica registrada, e a rodada 2 usa a
    mesma ordem da rodada 1.
  - O texto completo está em `mllm_run.py` (`PROMPT_TEMPLATE`, `STATE_LINES`,
    `SYSTEM_PROMPT`), e os hashes SHA-256 vão para cada linha de resultado.
- **Proteção contra cobrança:** o script aborta se `ANTHROPIC_API_KEY` ou
  `ANTHROPIC_AUTH_TOKEN` estiver definida. Também aborta se a mensagem de
  inicialização do Claude Code indicar uma credencial de API
  (`apiKeySource` diferente de `none`).

### Execução

```bash
# 1. Preparação (uma vez; recusa-se a refazer se mapping.csv já existir)
sandbox/.venv-clip/bin/python analysis/mllm_prepare.py

# 2. Conferência e piloto
python3 analysis/mllm_run.py --dry-run
python3 analysis/mllm_run.py --pilot 5          # → results/pilot.jsonl e results/raw/pilot/

# 3. Noite inteira: rodada 1 e, se terminar, rodada 2; para às 08:00
systemd-inhibit --what=sleep:idle:handle-lid-switch --why="ProtVR MLLM" \
    python3 analysis/mllm_run.py --runs 1 2 --stop-at 08:00

# 4. Avaliação
sandbox/.venv-clip/bin/python analysis/mllm_eval.py
```

O `mllm_run.py` grava em `~/protvr_mllm_run/results/`:

- `run1.jsonl` e `run2.jsonl`: uma linha por quadro, gravada assim que a
  chamada termina. Cada linha tem o nome anônimo, a ordem dos estados, a
  resposta bruta, `top1`, `top2`, as tentativas, os horários, a duração, os
  hashes, o modelo e a versão do Claude Code. Nunca o rótulo;
- `sessions.jsonl` (metadados de cada execução);
- `raw/` (saída bruta das chamadas com erro e de todo o piloto).

O log legível fica em `~/protvr_mllm_run/run.log`.

Regras de execução:

- **Fila:** rodízio condição × estado (m1-E1, m2-E1, m1-E2, …), para que uma
  execução interrompida continue balanceada.
- **Retomada:** quadros já presentes no JSONL com status `ok` ou `invalid`
  são pulados.
- **Respostas inválidas:** até 2 novas tentativas; depois disso, o quadro é
  registrado como `invalid`.
- **Limite do plano:** é detectado pelo `is_error` da resposta e pela
  mensagem de erro. O script espera 20 minutos e tenta de novo,
  indefinidamente. Três erros seguidos de outro tipo também levam a uma
  espera de 20 minutos.
- **Horário de corte:** com `--stop-at`, o script termina a chamada atual e
  para.
- **Rodada 2:** só começa quando a rodada 1 tem todos os 300 quadros.

O `mllm_eval.py` grava em `sandbox/mllm/`:

| Saída | Conteúdo |
|---|---|
| `m1/`, `m2/` | mesmos arquivos do `clip_eval.py`, mais `per_state_ci.csv` (IC 95% de Wilson) |
| `clip_subset/<modelo>/<D\|S>/<cond>/` | métricas do CLIP (crop) refeitas nos mesmos quadros |
| `summary.csv`, `criterion.csv`, `mcnemar.csv` | resumo, critério do TCC (revocação ≥ 50% com a precisão ao lado) e McNemar exato LLM × CLIP |
| `consistency.json`, `counts.csv`, `metadata.json` | rodada dupla (concordância e kappa de Cohen), inválidas/ausentes e metadados |
| `RESUMO.md` | tabelas e metadados |

As métricas usam os quadros com resposta válida. As inválidas e as ausentes
são contadas à parte, e a acurácia top-1 que as conta como erro também é
informada. Para reaproveitar o `evaluate()` do `clip_eval.py`, a resposta vira
uma pseudo-probabilidade: 1 para o top-1 e 0,5 para o top-2. Por isso, as
colunas `p_E*` do `predictions.csv` do LLM não são probabilidades.

## Experimento 2: desempenho

Requer logs exportados com `?perf=1` (formato v2, com o campo `frames`) e as
fases marcadas pelo botão A/X (ver `docs/INSTRUMENTACAO.md`, §8).

```bash
pip install -r requirements-perf.txt
python perf_summary.py ../logs/protvr-log-*.json --out results/perf
# opcional: --drop-factor 1.5  (quadro perdido se dt > fator × 1000/frameRate)
# opcional: --max-phase-s 60   (recorta nos primeiros 60 s as fases mais longas)
```

Com `--max-phase-s N`, cada fase mais longa que N segundos entra só com os
seus primeiros N segundos, e as janelas de FPS passam a ser exatamente N. Isso
corrige toques tardios no A/X. As colunas `duration_raw_s` e `trimmed` do
`perf_runs.csv` registram a duração original e se houve recorte.

Saídas em `results/perf/`:

| Arquivo | Conteúdo |
|---|---|
| `runs/<log>.csv` | uma linha por repetição (ciclo do A/X) × fase de cada execução |
| `perf_runs.csv` | todas as repetições juntas |
| `perf_summary.csv` | cenário × condição × fase (`stabilization`, `static`, `interaction`): média e desvio padrão entre repetições, com `n_reps` |
| `loads.csv` / `loads_summary.csv` | tempos de carga (parse, bonds, build e total) por molécula |

Métricas por fase, usando só quadros com `presenting = 1`:

- FPS em janelas de 1 s: média, desvio padrão e mínimo;
- `dt` e `cpu`: média e percentil 95;
- percentual de quadros perdidos;
- média de `calls` e `triangles`, por quadro e somando os dois olhos.
