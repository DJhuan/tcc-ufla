#!/usr/bin/env python3
"""Classifica os quadros anônimos com um LLM multimodal via `claude -p`.

Só biblioteca padrão. Uma chamada por quadro, cada uma num processo novo e
independente (sem --continue/--resume, com --no-session-persistence).

Isolamento de cada chamada:
  * imagem enviada em base64 na própria mensagem (--input-format stream-json);
  * --tools "" (nenhuma ferramenta) e --disallowedTools com todas as
    ferramentas de arquivo, shell e web, por redundância;
  * --safe-mode (sem CLAUDE.md, skills, plugins, hooks, MCP locais),
    --disable-slash-commands (sem a lista de skills/comandos embutidos),
    --strict-mcp-config sem servidores, --no-session-persistence;
  * --system-prompt neutro e fixo; pasta de trabalho = <run-dir>/frames/;
  * ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN definidas → aborta (cobrança
    pela API em vez do plano). Elas também são removidas do ambiente filho.

Saídas em <run-dir>/results/:
    run1.jsonl / run2.jsonl / pilot.jsonl   uma linha por quadro (SEM o rótulo)
    sessions.jsonl                          metadados de cada execução
    raw/<run>/<anon>_<tentativa>.txt        stdout/stderr bruto quando há erro
                                            (e sempre no piloto)
e log legível em <run-dir>/run.log.

Uso:
    python analysis/mllm_run.py --dry-run          # mostra comando e pergunta
    python analysis/mllm_run.py --pilot 5          # piloto → pilot.jsonl
    python analysis/mllm_run.py --runs 1 2         # noite: rodada 1, depois 2
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

STATES = ["E1", "E2", "E3", "E4", "E5"]

# Textos fixos da metodologia. NÃO ALTERAR: o hash vai para os resultados.
STATE_LINES = {
    "E1": "- E1: Idle. Blue laser pointer, no element highlighted.",
    "E2": "- E2: Aiming. Orange laser pointer touching the 3D transform gizmo attached to a molecule.",
    "E3": "- E3: Translating. Green laser pointer dragging a gizmo with colored arrows attached to a molecule.",
    "E4": "- E4: Rotating. Green laser pointer dragging a gizmo with colored rings around a molecule.",
    "E5": "- E5: Using the menu. Laser pointer on a floating menu panel with a highlighted button.",
}

PROMPT_TEMPLATE = (
    "This image is a single frame captured from the user's point of view inside a virtual reality "
    "molecular viewer. The user holds VR controllers that cast laser pointers. Your task is to classify "
    "which interaction state the frame shows, using only what is visible in the image.\n"
    "\n"
    "The possible states are:\n"
    "{LISTA}\n"
    "\n"
    "Answer with a JSON object only, no other text, in the form:\n"
    '{"top1": "<state id>", "top2": "<state id>"}\n'
    "where top1 is the most likely state and top2 is the second most likely, different from top1."
)

SYSTEM_PROMPT = (
    "You are an image classification assistant. Follow the user's instructions exactly "
    "and answer only in the requested format."
)

EFFORT = "medium"
DENIED_TOOLS = "Bash,Edit,Write,Read,Glob,Grep,WebFetch,WebSearch,NotebookEdit,Agent"

LIMIT_PATTERN = re.compile(
    r"usage limit|rate.?limit|limit reached|hit your limit|reached your limit|limit will reset|"
    r"resets? (at|in)|\b429\b|too many requests|quota|overloaded|\b529\b",
    re.IGNORECASE,
)
LIMIT_WAIT_S = 20 * 60
ERROR_WAIT_S = 60
MAX_INVALID_RETRIES = 2          # novas tentativas após resposta inválida
MAX_ERRORS_PER_FRAME = 5         # erros de infraestrutura antes de pular (fica para a próxima execução)
CALL_TIMEOUT_S = 300


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


TEMPLATE_SHA256 = sha256_text(PROMPT_TEMPLATE + "\n" + "\n".join(STATE_LINES[s] for s in STATES))
SYSTEM_SHA256 = sha256_text(SYSTEM_PROMPT)


def state_order(anon: str) -> list[str]:
    order = STATES.copy()
    random.Random(int(anon, 16)).shuffle(order)
    return order


def build_prompt(order: list[str]) -> str:
    return PROMPT_TEMPLATE.replace("{LISTA}", "\n".join(STATE_LINES[s] for s in order))


def now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def parse_stop_at(value: str, start: dt.datetime) -> dt.datetime:
    """HH:MM → próxima ocorrência; ou 'AAAA-MM-DD HH:MM'."""
    if re.fullmatch(r"\d{1,2}:\d{2}", value):
        h, m = map(int, value.split(":"))
        target = start.replace(hour=h, minute=m, second=0, microsecond=0)
        if target <= start:
            target += dt.timedelta(days=1)
        return target
    return dt.datetime.strptime(value, "%Y-%m-%d %H:%M").astimezone()


# --------------------------------------------------------------------------

class Logger:
    def __init__(self, path: Path):
        self.path = path

    def __call__(self, msg: str) -> None:
        line = f"[{now():%Y-%m-%d %H:%M:%S}] {msg}"
        print(line, flush=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def build_command(claude: str, model: str, output_format: str) -> list[str]:
    cmd = [
        claude, "-p",
        "--model", model,
        "--effort", EFFORT,
        "--system-prompt", SYSTEM_PROMPT,
        "--tools", "",
        "--disallowedTools", DENIED_TOOLS,
        "--input-format", "stream-json",
        "--output-format", output_format,
        "--safe-mode",
        "--disable-slash-commands",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--permission-mode", "dontAsk",
        "--permission-prompts", "none",
    ]
    if output_format == "stream-json":
        cmd.append("--verbose")
    return cmd


def build_input(image_path: Path, prompt: str) -> str:
    data = base64.b64encode(image_path.read_bytes()).decode("ascii")
    message = {
        "type": "user",
        "message": {
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}},
                {"type": "text", "text": prompt},
            ],
        },
    }
    return json.dumps(message) + "\n"


def parse_output(stdout: str) -> tuple[dict | None, dict | None]:
    """Retorna (mensagem 'result', mensagem 'system/init') do stdout.

    Aceita --output-format json (um objeto) ou stream-json (um por linha).
    """
    result, init = None, None
    candidates = []
    text = stdout.strip()
    if not text:
        return None, None
    try:
        obj = json.loads(text)
        candidates = obj if isinstance(obj, list) else [obj]
    except json.JSONDecodeError:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                candidates.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    for obj in candidates:
        if not isinstance(obj, dict):
            continue
        if obj.get("type") == "result":
            result = obj
        elif obj.get("type") == "system" and obj.get("subtype") == "init":
            init = obj
    return result, init


def validate_answer(text: str) -> tuple[str | None, str | None, bool, str]:
    """Retorna (top1, top2, formato_estrito, motivo_se_inválida)."""
    raw = (text or "").strip()
    strict = True
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        strict = False
        stripped = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw)
        match = re.search(r"\{[^{}]*\}", stripped)
        if not match:
            return None, None, False, "sem JSON"
        try:
            obj = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None, None, False, "JSON malformado"
    if not isinstance(obj, dict):
        return None, None, strict, "JSON não é objeto"
    top1, top2 = obj.get("top1"), obj.get("top2")
    if top1 not in STATES or top2 not in STATES:
        return None, None, strict, f"id inválido: top1={top1!r} top2={top2!r}"
    if top1 == top2:
        return None, None, strict, "top1 == top2"
    return top1, top2, strict, ""


def is_limit_error(result: dict | None, stdout: str, stderr: str) -> bool:
    blob = " ".join([
        str(result.get("result", "")) if result else "",
        str(result.get("subtype", "")) if result else "",
        " ".join(map(str, result.get("errors", []) or [])) if result else "",
        stderr[-4000:],
        "" if result else stdout[-4000:],
    ])
    return bool(LIMIT_PATTERN.search(blob))


# --------------------------------------------------------------------------

class Runner:
    def __init__(self, args, log: Logger):
        self.args = args
        self.log = log
        self.run_dir: Path = args.run_dir
        self.frames_dir = self.run_dir / "frames"
        self.results_dir = self.run_dir / "results"
        self.results_dir.mkdir(parents=True, exist_ok=True)
        self.claude = args.claude
        self.cmd = build_command(self.claude, args.model, args.output_format)
        self.env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        self.version = subprocess.run([self.claude, "--version"], capture_output=True, text=True,
                                      env=self.env).stdout.strip()
        self.stop_at: dt.datetime = args.stop_at_dt
        self.consecutive_errors = 0

    # -- utilidades ---------------------------------------------------------

    def time_left(self) -> float:
        return (self.stop_at - now()).total_seconds()

    def sleep_until_or_stop(self, seconds: float, reason: str) -> bool:
        """Dorme; retorna False se o horário de corte chegar antes."""
        left = self.time_left()
        if left <= 0:
            return False
        wait = min(seconds, left)
        self.log(f"espera de {wait / 60:.1f} min ({reason})")
        time.sleep(wait)
        return self.time_left() > 0

    def save_raw(self, run: str, anon: str, attempt: int, proc_info: str) -> None:
        d = self.results_dir / "raw" / run
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{anon}_{attempt}.txt").write_text(proc_info, encoding="utf-8")

    def done_set(self, jsonl: Path) -> set[str]:
        done = set()
        if jsonl.exists():
            for line in jsonl.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("status") in ("ok", "invalid"):
                    done.add(rec["anon"])
        return done

    # -- uma chamada --------------------------------------------------------

    def call_once(self, image: Path, prompt: str) -> dict:
        started = now()
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                self.cmd, input=build_input(image, prompt), capture_output=True, text=True,
                cwd=self.frames_dir, env=self.env, timeout=CALL_TIMEOUT_S,
            )
            stdout, stderr, code = proc.stdout, proc.stderr, proc.returncode
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = (exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")) + "\n[timeout]"
            code = -999
        duration = time.monotonic() - t0
        result, init = parse_output(stdout)
        return {
            "started_at": started.isoformat(timespec="seconds"),
            "duration_s": round(duration, 2),
            "exit_code": code,
            "stdout": stdout,
            "stderr": stderr,
            "result": result,
            "init": init,
        }

    # -- um quadro ----------------------------------------------------------

    def process_frame(self, run: str, anon: str, jsonl: Path, keep_raw: bool) -> str:
        """Retorna 'ok', 'invalid', 'error' ou 'stop'."""
        image = self.frames_dir / f"{anon}.jpg"
        order = state_order(anon)
        prompt = build_prompt(order)
        attempts = []
        invalid_count = 0
        error_count = 0

        while True:
            if self.time_left() <= 0:
                return "stop"
            call = self.call_once(image, prompt)
            res, init = call["result"], call["init"]
            attempt_no = len(attempts) + 1

            # Guarda contra cobrança pela API: confere a origem da credencial.
            if init is not None:
                src = init.get("apiKeySource")
                if src not in (None, "none"):
                    self.log(f"ABORTADO: a chamada usou credencial de API (apiKeySource={src!r}). "
                             "O script não continua com créditos de API.")
                    self.save_raw(run, anon, attempt_no, json.dumps(init, indent=2))
                    sys.exit(3)

            text = res.get("result") if isinstance(res, dict) else None
            is_err = (res is None) or bool(res.get("is_error")) or call["exit_code"] != 0
            info = {
                "attempt": attempt_no,
                "started_at": call["started_at"],
                "duration_s": call["duration_s"],
                "exit_code": call["exit_code"],
                "is_error": is_err,
                "subtype": res.get("subtype") if res else None,
                "raw_response": text,
                "session_id": res.get("session_id") if res else None,
                "num_turns": res.get("num_turns") if res else None,
                "usage": res.get("usage") if res else None,
                "models_reported": sorted((res.get("modelUsage") or {}).keys()) if res else [],
                "init_model": init.get("model") if init else None,
                "init_tools": init.get("tools") if init else None,
                "init_mcp_servers": init.get("mcp_servers") if init else None,
                "api_key_source": init.get("apiKeySource") if init else None,
            }
            if keep_raw or is_err:
                self.save_raw(run, anon, attempt_no,
                              f"exit={call['exit_code']}\n--- stdout ---\n{call['stdout']}\n--- stderr ---\n{call['stderr']}")

            if is_err:
                info["error_kind"] = "limit" if is_limit_error(res, call["stdout"], call["stderr"]) else "other"
                attempts.append(info)
                error_count += 1
                msg = (text or call["stderr"] or call["stdout"])[-300:].replace("\n", " ")
                if info["error_kind"] == "limit":
                    self.log(f"{anon}: limite de uso detectado (exit={call['exit_code']}): {msg}")
                    error_count -= 1   # limite não conta como falha do quadro
                    if not self.sleep_until_or_stop(LIMIT_WAIT_S, "limite do plano"):
                        return "stop"
                    continue
                self.consecutive_errors += 1
                self.log(f"{anon}: erro (exit={call['exit_code']}, {self.consecutive_errors} seguidos): {msg}")
                if error_count >= MAX_ERRORS_PER_FRAME:
                    self.write(jsonl, run, anon, order, prompt, attempts, None, None, "error", "")
                    return "error"
                wait = LIMIT_WAIT_S if self.consecutive_errors >= 3 else ERROR_WAIT_S
                if not self.sleep_until_or_stop(wait, "erro repetido" if wait == LIMIT_WAIT_S else "erro"):
                    return "stop"
                continue

            top1, top2, strict, why = validate_answer(text)
            if top1 is None and LIMIT_PATTERN.search(str(text or "")):
                # Mensagem de limite devolvida como resposta "normal".
                info["error_kind"] = "limit"
                attempts.append(info)
                self.save_raw(run, anon, attempt_no,
                              f"exit={call['exit_code']}\n--- stdout ---\n{call['stdout']}\n--- stderr ---\n{call['stderr']}")
                self.log(f"{anon}: limite de uso detectado no texto da resposta: {str(text)[:300]!r}")
                if not self.sleep_until_or_stop(LIMIT_WAIT_S, "limite do plano"):
                    return "stop"
                continue
            self.consecutive_errors = 0
            info["valid"] = top1 is not None
            info["strict_json"] = strict
            info["invalid_reason"] = why
            attempts.append(info)
            if top1 is not None:
                self.write(jsonl, run, anon, order, prompt, attempts, top1, top2, "ok", text)
                return "ok"
            invalid_count += 1
            self.log(f"{anon}: resposta inválida ({why}): {str(text)[:200]!r}")
            if invalid_count > MAX_INVALID_RETRIES:
                self.write(jsonl, run, anon, order, prompt, attempts, None, None, "invalid", text)
                return "invalid"
            time.sleep(random.uniform(2, 5))

    def write(self, jsonl, run, anon, order, prompt, attempts, top1, top2, status, raw) -> None:
        last = attempts[-1]
        rec = {
            "anon": anon,
            "run": run,
            "status": status,
            "top1": top1,
            "top2": top2,
            "raw_response": raw,
            "state_order": order,
            "prompt_sha256": sha256_text(prompt),
            "template_sha256": TEMPLATE_SHA256,
            "system_prompt_sha256": SYSTEM_SHA256,
            "model": self.args.model,
            "effort": EFFORT,
            "claude_version": self.version,
            "started_at": attempts[0]["started_at"],
            "finished_at": now().isoformat(timespec="seconds"),
            "duration_s": last["duration_s"],
            "n_attempts": len(attempts),
            "attempts": attempts,
        }
        with jsonl.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    # -- uma rodada ---------------------------------------------------------

    def run_queue(self, run: str, queue: list[dict], jsonl: Path, keep_raw: bool = False) -> bool:
        """Retorna True se a fila foi concluída (ok/invalid em todos)."""
        totals: dict[str, int] = {}
        for q in queue:
            totals[q["group"]] = totals.get(q["group"], 0) + 1
        done = self.done_set(jsonl)
        pending = [q for q in queue if q["anon"] not in done]
        self.log(f"rodada {run}: {len(queue) - len(pending)}/{len(queue)} já feitos; {len(pending)} pendentes")

        def progress() -> str:
            d = self.done_set(jsonl)
            counts = {g: 0 for g in totals}
            for q in queue:
                if q["anon"] in d:
                    counts[q["group"]] += 1
            return " ".join(f"{g}:{counts[g]}/{totals[g]}" for g in totals)

        for i, q in enumerate(pending):
            if self.time_left() <= 0:
                self.log(f"horário de corte ({self.stop_at:%Y-%m-%d %H:%M}) atingido; parando.")
                return False
            status = self.process_frame(run, q["anon"], jsonl, keep_raw)
            if status == "stop":
                self.log(f"horário de corte ({self.stop_at:%Y-%m-%d %H:%M}) atingido; parando.")
                return False
            n_done = len(self.done_set(jsonl))
            self.log(f"[{run}] {q['anon']} → {status} | {n_done}/{len(queue)} | {progress()}")
            if i < len(pending) - 1:
                time.sleep(random.uniform(2, 5))
        complete = len(self.done_set(jsonl) & {q["anon"] for q in queue}) == len(queue)
        self.log(f"rodada {run} {'concluída' if complete else 'terminou com quadros pendentes (erros)'}: {progress()}")
        return complete


def read_queue(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    rows.sort(key=lambda r: int(r["position"]))
    return [{"anon": r["anon"], "group": r["group"]} for r in rows]


def check_frames_dir(frames_dir: Path) -> list[str]:
    return [p.name for p in frames_dir.iterdir() if not (p.is_file() and p.suffix == ".jpg")]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run-dir", type=Path, default=Path.home() / "protvr_mllm_run")
    parser.add_argument("--model", default="claude-sonnet-5-5")
    parser.add_argument("--claude", default=shutil.which("claude") or "claude", help="executável do Claude Code")
    parser.add_argument("--output-format", choices=["json", "stream-json"], default="stream-json",
                        help="stream-json (padrão; necessário com --input-format stream-json) ou json")
    parser.add_argument("--runs", nargs="+", choices=["1", "2"], default=["1", "2"])
    parser.add_argument("--pilot", type=int, metavar="N", help="roda só os N primeiros da fila 1 → pilot.jsonl")
    parser.add_argument("--stop-at", default="08:00", help="HH:MM (próxima ocorrência) ou 'AAAA-MM-DD HH:MM'")
    parser.add_argument("--dry-run", action="store_true", help="mostra o comando e a pergunta do 1º quadro e sai")
    args = parser.parse_args()

    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        if os.environ.get(var):
            print(f"ABORTADO: a variável {var} está definida. Com ela o Claude Code usa a API, cobrada à parte,\n"
                  f"em vez do plano. Rode 'unset {var}' e tente de novo.", file=sys.stderr)
            return 2

    args.run_dir = args.run_dir.expanduser().resolve()
    private = args.run_dir / "private"
    frames_dir = args.run_dir / "frames"
    if not (private / "queue_run1.csv").exists():
        print(f"erro: {private / 'queue_run1.csv'} não existe; rode mllm_prepare.py antes.", file=sys.stderr)
        return 1
    extras = check_frames_dir(frames_dir)
    if extras:
        print(f"erro: {frames_dir} deve conter só as imagens; encontrado: {extras[:5]}", file=sys.stderr)
        return 1

    start = now()
    args.stop_at_dt = parse_stop_at(args.stop_at, start)
    queue1 = read_queue(private / "queue_run1.csv")
    queue2 = read_queue(private / "queue_run2.csv")

    if args.dry_run:
        anon = queue1[0]["anon"]
        cmd = build_command(args.claude, args.model, args.output_format)
        print("comando:", " ".join(repr(c) if (" " in c or c == "") else c for c in cmd))
        print(f"cwd: {frames_dir}")
        print(f"ordem dos estados para {anon}: {state_order(anon)}")
        print("--- pergunta ---")
        print(build_prompt(state_order(anon)))
        print("--- fim ---")
        print(f"sha256 do modelo de pergunta: {TEMPLATE_SHA256}")
        print(f"sha256 do system prompt:      {SYSTEM_SHA256}")
        print(f"horário de corte: {args.stop_at_dt:%Y-%m-%d %H:%M}")
        return 0

    log = Logger(args.run_dir / "run.log")
    runner = Runner(args, log)
    session = {
        "started_at": start.isoformat(timespec="seconds"),
        "mode": "pilot" if args.pilot else "runs " + " ".join(args.runs),
        "model": args.model,
        "effort": EFFORT,
        "claude_version": runner.version,
        "claude_path": args.claude,
        "command": runner.cmd,
        "template_sha256": TEMPLATE_SHA256,
        "system_prompt": SYSTEM_PROMPT,
        "system_prompt_sha256": SYSTEM_SHA256,
        "stop_at": args.stop_at_dt.isoformat(timespec="minutes"),
    }
    with (runner.results_dir / "sessions.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(session, ensure_ascii=False) + "\n")
    log(f"início | modelo {args.model} | {runner.version} | effort {EFFORT} | corte {args.stop_at_dt:%Y-%m-%d %H:%M}")
    log(f"sha256 pergunta (modelo) {TEMPLATE_SHA256[:16]}… | system prompt {SYSTEM_SHA256[:16]}…")

    try:
        if args.pilot:
            runner.run_queue("pilot", queue1[: args.pilot], runner.results_dir / "pilot.jsonl", keep_raw=True)
            log("piloto terminado. Confira results/pilot.jsonl e results/raw/pilot/.")
            return 0

        if "1" in args.runs:
            ok1 = runner.run_queue("run1", queue1, runner.results_dir / "run1.jsonl")
        else:
            ok1 = runner.done_set(runner.results_dir / "run1.jsonl") >= {q["anon"] for q in queue1}
        if "2" in args.runs:
            if not ok1:
                log("rodada 2 não iniciada: a rodada 1 ainda não está completa.")
            elif runner.time_left() > 0:
                runner.run_queue("run2", queue2, runner.results_dir / "run2.jsonl")
    except KeyboardInterrupt:
        log("interrompido pelo usuário (Ctrl-C). A chamada em curso será refeita na retomada.")
        return 130
    log("fim.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
