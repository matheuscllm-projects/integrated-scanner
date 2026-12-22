"""Orquestrador do scanner integrado de singles Pokémon.

Roda os 4 scanners existentes (MYP, CardTrader, COMC, Liga) como SUBPROCESS
caixa-preta — cada um com o PRÓPRIO venv (ambiente Python isolado) e as
PRÓPRIAS flags canônicas — e depois unifica os outputs numa tabela única
(normalize.py → delivery.py). NÃO edita nada dentro dos 4 repos.

ATENÇÃO às convenções de threshold DIFERENTES entre as fontes (armadilha real):
  - CardTrader:  FRAÇÃO   → 0.30 sobre a VENDA (passar 30 = 3000%, zero deals!)
  - MYP e Liga:  PERCENT  → 30 sobre a VENDA (MYP #107 e Liga #59 já cortam sobre a venda)
  - COMC:        INTEIRO  → --min-discount 20 sobre a VENDA (MIN_DISCOUNT_PERCENT = 20;
                 a variável de ambiente do COMC pode apertar, por isso passamos 20 explícito)
Todos são iguais ou mais frouxos que o corte de 30% sobre a venda deste integrado, que
reaplica o corte. Este orquestrador já passa o valor certo pra cada um; não mexa sem ler isto.

Uso típico:
  python run_integrated.py --profile quick                  # principais sets SV
  python run_integrated.py --skip-scan                      # só re-normaliza outputs existentes
  python run_integrated.py --sources ct,comc --profile quick
  python run_integrated.py --skip-scan --notorious-only

Notas operacionais:
  - Execução SEQUENCIAL (uma fonte por vez). COMC é HEADFUL: abre uma janela
    do Chrome de verdade (necessário pra furar o Cloudflare) — não feche.
  - Falha/timeout de uma fonte NÃO derruba as outras: cada fonte tem timeout
    e log próprios (outputs/logs/), e o status honesto vai no cabeçalho.
  - Liga: roda a partir do data/liga_offers.csv do repo da Liga, gerado
    pelo coletor AO VIVO de lá (src/collect_liga_live.py, headful — rodar
    antes do integrado). Sem o CSV é pulada com aviso. Reports antigos da
    Liga vêm de dados MOCK (demonstração) e NUNCA entram na tabela.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

# Console Windows pode estar em cp1252; a tabela tem ⭐/acentos.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from normalize import (COMC_ERAS, COMC_UNCHECKED, REPOS, comc_run_summaries, latest_comc_outputs,
                       read_comc, read_ct, read_liga, read_myp)
from delivery import (MIN_MARGEM_VENDA_PCT_DEFAULT, SourceStatus, bucket_for,
                      build_cross_source_markdown, build_markdown,
                      filter_deals, write_xlsx)
from cross_source import group_cross_source
from new_sets import fetch_groups, new_sets_notice
from set_registry import (PROFILES, UnknownSetError, is_full, resolve_scope, to_comc,
                          to_ct_sets, to_liga_codes, to_liga_names,
                          to_myp_editions)
from api_store import build_store, save_store

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "outputs"
LOG_DIR = OUT_DIR / "logs"

def _venv_python(repo: Path) -> str:
    """Interpreter Python a usar pra rodar o scanner de `repo`.

    Preferência: venv do PRÓPRIO repo (caixa-preta, como o operador roda no
    Windows) — layout Windows `.venv\\Scripts\\python.exe` OU POSIX
    `.venv/bin/python`. Se o repo não tem venv (ex.: sessão Claude Code na
    nuvem, onde os deps são instalados no interpreter do container), cai pro
    `sys.executable` que está rodando o orquestrador."""
    win = repo / ".venv" / "Scripts" / "python.exe"
    posix = repo / ".venv" / "bin" / "python"
    if win.exists():
        return str(win)
    if posix.exists():
        return str(posix)
    return sys.executable


VENV_PY = {src: _venv_python(repo) for src, repo in REPOS.items()}

# A varredura coordenada por set vive em set_registry.py: um código canônico
# (PRE, SSP, ...) traduzido pra convenção de cada fonte. O escopo é resolvido UMA
# vez em main() (profile "quick"/"full" OU lista livre --sets PRE,SSP) e passado
# pra cada scan_*. As listas quick antigas (CT_QUICK_SETS / MYP_QUICK_EDITIONS)
# viraram o profile "quick" do registry — reprodução byte-a-byte travada em testes.

# Timeouts (segundos) por fonte × profile — generosos mas finitos.
TIMEOUTS = {
    "ct":   {"quick": 45 * 60, "full": 4 * 3600},
    "myp":  {"quick": 2 * 3600, "full": 8 * 3600},
    "comc": {"quick": 30 * 60, "full": 75 * 60},     # ~8 min/era + margem
    "liga": {"quick": 15 * 60, "full": 30 * 60},
}

# Timeout próprio da COLETA ao vivo da Liga (modo --collect-liga, headful). É um
# passo à parte: se estourar, a Liga vira "timeout (coleta)" mas o run continua
# com as outras fontes (isolamento — uma fonte frágil não derruba a entrega).
LIGA_COLLECT_TIMEOUT = 90 * 60

# Corte de ORIGEM de cada fonte (o que ela mesma filtra antes do integrado). Aparece no
# resumo por fonte; o corte do integrado (30% sobre a venda) é reaplicado por cima.
COMC_MIN_DISCOUNT_PERCENT = 20   # inteiro, sobre a venda (padrão do scanner COMC)
ORIGIN_CUTS = {
    "myp": "30% sobre a venda (--threshold 30, percent inteiro)",
    "ct": "30% sobre a venda (--threshold 0.30, fração)",
    "comc": f"{COMC_MIN_DISCOUNT_PERCENT}% sobre a venda (--min-discount {COMC_MIN_DISCOUNT_PERCENT}, inteiro)",
    "liga": "30% sobre a venda (pipeline da Liga)",
}


def source_timeout(source: str, scope: object, override: int | None = None) -> int:
    """Give larger set groups time to finish while preserving explicit limits."""
    if override is not None:
        return override
    budget = LIGA_COLLECT_TIMEOUT if source == "liga-collect" else TIMEOUTS[source]["full" if is_full(scope) else "quick"]
    if is_full(scope):
        return budget
    if source == "myp":
        budget = max(budget, len(to_myp_editions(scope)[0]) * 30 * 60)
    elif source == "ct":
        # O CT dá até 8 min a cada set e só grava o XLSX no fim: um limite menor que a soma
        # mata o processo e perde TODAS as ofertas já lidas (14 sets não cabem em 45 min).
        budget = max(budget, (len(to_ct_sets(scope)[0]) * 8 + 30) * 60)
    elif source == "comc":
        budget = max(budget, sum(len(n) for _, n in to_comc(scope)[0]) * 5 * 60)
    elif source == "liga-collect":   # também só grava o CSV no fim
        budget = max(budget, len(to_liga_codes(scope)[0]) * 15 * 60)
    return budget


def _skip_note(skipped: list[str], reason: str) -> str:
    """Nota honesta p/ o status quando parte do escopo não é coberta pela fonte."""
    return f"sets fora do escopo desta fonte ({reason}): {', '.join(skipped)}" if skipped else ""

# Idade máxima (horas) do data/liga_offers.csv antes de avisar o operador —
# a coleta da Liga é manual/headful; preços mudam diário, então acima disso
# a margem calculada deixa de ser confiável. AVISO, nunca bloqueio.
LIGA_CSV_MAX_AGE_H = 48.0


def _staleness_warning(mtime: float, now: float | None = None,
                       max_hours: float = LIGA_CSV_MAX_AGE_H) -> str | None:
    """Texto de aviso se o arquivo passou de max_hours; None se fresco."""
    age_h = ((now if now is not None else time.time()) - mtime) / 3600.0
    if age_h <= max_hours:
        return None
    return (f"⚠️ CSV da Liga com {age_h:.0f}h (> {max_hours:.0f}h) — "
            f"considere re-coletar (collect_liga_live.py)")


def _liga_csv_set_names(csv_path: Path) -> set[str]:
    """Nomes de set presentes no liga_offers.csv (coluna set_name). O CSV guarda
    o nome COMPLETO ('Prismatic Evolutions'), não o código — por isso a cobertura
    é checada por nome (que o registry conhece exatamente)."""
    try:
        with csv_path.open(encoding="utf-8", newline="") as fh:
            return {(r.get("set_name") or "").strip()
                    for r in csv.DictReader(fh) if (r.get("set_name") or "").strip()}
    except (OSError, csv.Error):
        return set()


def _liga_coverage_note(csv_path: Path, wanted_names: list[str]) -> str:
    """Aviso se o CSV da Liga NÃO cobre parte do escopo pedido (modo sem coleta).
    Honesto: não finge cobertura. None/'' se cobre tudo (ou nada foi pedido)."""
    if not wanted_names:
        return ""
    have = _liga_csv_set_names(csv_path)
    missing = [n for n in wanted_names if n not in have]
    if not missing:
        return ""
    return (f"⚠️ CSV da Liga não cobre {', '.join(missing)} — rode a coleta ao "
            f"vivo desses sets (--collect-liga ou collect_liga_live.py) p/ a Liga "
            f"entrar no escopo")


def _comc_phase2_status(summaries: dict[str, dict]) -> tuple[str, str]:
    """Status honesto do COMC quando não há CSV com deals pra ler.

    O sidecar results/comc_deals_{era}_latest.json com count==0 prova que o
    scan RODOU e terminou sem deals (CSV de 0 bytes é descartado pelo
    latest_comc_outputs) — isso é "ok (0 deals)", não "indisponível"."""
    zero = [(era, s) for era, s in summaries.items() if s.get("count") == 0]
    if zero:
        detail = "; ".join(
            f"{era}: 0 deals (run {s.get('generated_utc', '?')})" for era, s in zero)
        return "ok (0 deals)", detail
    return "indisponível", "nenhum output encontrado"


def _mark_no_output(status_obj) -> None:
    if not status_obj.status.startswith(("falhou", "timeout", "parcial")):
        status_obj.status = "indisponível"
    status_obj.detail = "; ".join(filter(None, [status_obj.detail, "nenhum output desta execução"]))


def assess_coverage(status: str, deals: list) -> tuple[str, str]:
    """Status honesto de uma fonte cujo arquivo FOI lido (contrato válido).

    Distingue: ok com linhas | ok (fonte sem linhas) | sem cobertura (nenhuma linha
    com referência e compra, ou câmbio ausente) | parcial (parte das linhas sem
    preço ou fora do contrato, com a contagem). Arquivo inválido nem chega aqui
    (vira "falhou"). Devolve (status, detalhe)."""
    if not status.startswith("ok"):
        return status, ""
    n = len(deals)
    if n == 0:
        return ("ok (fonte sem linhas)",
                "arquivo válido, mas sem linhas: a fonte não trouxe nada (não é falha)")
    priced = [d for d in deals if d.compra_brl > 0 and d.ref_brl > 0]
    no_fx = sum(d.data_issue == "cambio_ausente" for d in deals)
    bad_keys = sum(d.data_issue == "chaves_ausentes" for d in deals)
    notes = []
    if bad_keys:
        notes.append(f"{bad_keys} linha(s) sem chaves obrigatórias da fonte")
    if no_fx:
        notes.append(f"{no_fx} linha(s) sem câmbio (informe --fx)")
    if not priced:
        why = "câmbio ausente" if no_fx == n else "nenhuma linha com referência e preço de compra"
        return f"sem cobertura ({n} linhas; {why})", "; ".join(notes)
    bad = n - sum(1 for d in priced if not d.data_issue)
    if bad:
        return (f"parcial ({bad} de {n} linhas sem referência/compra ou fora do contrato)",
                "; ".join(notes))
    return status, ""


def run_outcome(statuses: list[SourceStatus]) -> str:
    """Frase do resumo final: o código de saída e quais fontes não estão ok."""
    code = run_exit_code(statuses)
    bad = [f"{s.source}: {s.status}" for s in statuses
           if not s.status.startswith(("ok", "pulado (escopo)"))]
    meaning = {0: "todas as fontes ativas ok",
               2: "resultado PARCIAL: alguma fonte falhou, ficou sem cobertura ou parcial",
               1: "FALHA: nenhuma fonte entregou dados utilizáveis"}[code]
    return f"Código de saída {code} — {meaning}" + (f" ({'; '.join(bad)})" if bad else "") + "."


def run_exit_code(statuses: list[SourceStatus]) -> int:
    """0 = todas as fontes ativas ok (inclui "ok (fonte sem linhas)"); 2 = alguma fonte
    falhou/timeout/indisponível/sem cobertura/parcial, mas ao menos uma está ok (ou há
    parcial); 1 = nenhuma fonte ok. Nunca 0 com fonte falha ou sem cobertura."""
    active = [s for s in statuses if not s.status.startswith("pulado (escopo)")]
    ok = [s for s in active if s.status.startswith("ok")]
    if active and len(ok) == len(active):
        return 0
    return 2 if ok or any(s.status.startswith("parcial") for s in active) else 1


def fresh_fx() -> float:
    """Fresh conversion only; 0 means unavailable, never an invented quote."""
    import requests
    try:
        response = requests.get("https://api.frankfurter.app/latest?from=USD&to=BRL", timeout=15)
        response.raise_for_status()
        value = float(response.json()["rates"]["BRL"])
        import math
        return value if math.isfinite(value) and value > 0 else 0.0
    except Exception:
        return 0.0


def _run_step(name: str, cmd: list[str], cwd: Path, timeout_s: int,
              log_path: Path, env_extra: dict[str, str] | None = None,
              exit_map: dict[int, tuple[str, str]] | None = None) -> tuple[str, str, float]:
    """Roda um subprocess com log + timeout. Retorna (status, detalhe, duração).
    exit_map = significado dos exit codes DESTA fonte (código → (status, detalhe));
    sem ele vale o padrão (0 ok, 2 parcial, resto falhou)."""
    import os
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    if env_extra:
        env.update(env_extra)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"[{name}] rodando: {' '.join(str(c) for c in cmd)}")
    print(f"[{name}] log: {log_path}  (timeout {timeout_s//60} min)")
    t0 = time.time()
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            proc = subprocess.run(cmd, cwd=str(cwd), env=env, stdout=log,
                                  stderr=subprocess.STDOUT, timeout=timeout_s)
        dur = time.time() - t0
        if proc.returncode == 0:
            return "ok", "", dur
        if exit_map and proc.returncode in exit_map:
            st, why = exit_map[proc.returncode]
            return st, f"{why} (exit {proc.returncode}; log {log_path.name})", dur
        if exit_map is None and proc.returncode == 2:
            return "parcial", f"fonte interrompida/incompleta (exit 2; log {log_path.name})", dur
        return "falhou", f"exit code {proc.returncode} (log {log_path.name})", dur
    except subprocess.TimeoutExpired:
        return "timeout", f"excedeu {timeout_s//60} min", time.time() - t0
    except FileNotFoundError as exc:
        return "falhou", f"executável não encontrado: {exc}", time.time() - t0


# Códigos do scanner CardTrader. Em 20-23 o XLSX é gravado completo e válido.
CT_EXIT: dict[int, tuple[str, str]] = {
    1: ("falhou", "erro fatal do scanner CT"),
    2: ("falhou", "argumentos/run-guard do CT; nada foi escrito"),
    20: ("parcial", "validação de preço parcial: algumas ofertas com erro de API/moeda não suportada"),
    21: ("parcial", "nenhum preço de checkout validado"),
    22: ("parcial", "API de validação falhou em todas as ofertas"),
    23: ("parcial", "set(s) não avaliados por falha operacional"),
    130: ("falhou", "interrompido (Ctrl-C)"),
}


# No Windows a hora do arquivo anda em passos de ~16 ms e pode sair um pouco ANTES do início
# do passo; sem a folga, um arquivo recém-escrito passava por sobra de run antigo.
CLOCK_SLACK_S = 0.1


def _fresh(path: Path, since: float) -> Path | None:
    """O arquivo só vale se existir e tiver sido escrito neste passo (mtime >= início)."""
    return path if path.exists() and path.stat().st_mtime >= since - CLOCK_SLACK_S else None


def _ct_chase_note(xlsx: Path | None) -> str:
    """Quantas ofertas o --chase-only do CT descartou (aba Stats do XLSX)."""
    stats: dict = {}
    if xlsx is not None:
        import pandas as pd
        try:
            sheet = pd.read_excel(xlsx, sheet_name="Stats").dropna()
            stats = dict(zip(sheet.iloc[:, 0], sheet.iloc[:, 1]))
        except Exception:   # é só um aviso: não pode derrubar uma planilha boa
            pass
    note = _chase_note(stats.get("skipped_non_chase"))
    if stats.get("fora_das_procuradas"):   # CT de 22/12/2026 em diante cita as que passariam no corte
        note += f"; passariam no corte do CT: {stats['fora_das_procuradas']}"
    return note


def _chase_note(count: object) -> str:
    try:
        n = f"{int(count)} anúncio(s)"
    except (TypeError, ValueError):
        n = "quantidade não informada de anúncios"
    return f"só raridades mais procuradas (--chase-only): {n} de outras raridades ficaram de fora, com ou sem margem"


def scan_ct(scope: object, stamp: str, timeout_s: int, provider: str = "tcgcsv",
            chase_only: bool = False) -> tuple[str, str, float, Path | None]:
    repo = REPOS["ct"]
    out = repo / "outputs" / f"integrated_{stamp}.xlsx"
    cmd = [str(VENV_PY["ct"]), str(repo / "cardtrader_scanner.py")]
    note = ""
    if is_full(scope):
        cmd += ["--all-sets"]
    else:
        ct_sets, skipped = to_ct_sets(scope)
        if not ct_sets:  # escopo só tem sets que o CT não cobre
            return ("pulado (escopo)",
                    _skip_note(skipped, "CT não cobre"),
                    0.0, None)
        cmd += ["--sets", *ct_sets]
        note = _skip_note(skipped, "CT não cobre")
    # THRESHOLD EM FRAÇÃO (0.30 = 30%) — convenção do CT, não mudar!
    # Sem --validate-top: o CT confere o preço de checkout de TODAS as candidatas (padrão
    # dele desde o Lote 3). Com o teto de 30, da 31ª em diante nenhuma saía como limpa.
    # --chase-only só a pedido: além das comuns, ele derruba raridades que o CT não mapeia
    # como procuradas (Mega Attack, Black White, Shiny, Radiant Rare...), sem aviso.
    cmd += ["--threshold", "0.30", *(["--chase-only"] if chase_only else []),
            "--max-consecutive-misses", "40", "--output", str(out),
            "--provider", provider, "--no-cache", "--state-dir", str(OUT_DIR / "state" / stamp / "ct")]
    t0 = time.time()
    status, detail, dur = _run_step("ct", cmd, repo, timeout_s,
                                    LOG_DIR / f"ct_{stamp}.log", exit_map=CT_EXIT)
    if note:
        detail = f"{detail}; {note}" if detail else note
    fresh = _fresh(out, t0)
    if status == "parcial" and fresh is None:  # parcial sem XLSX deste run = sem dado
        status, detail = "falhou", f"{detail}; sem saída deste run"
    if chase_only:
        detail = "; ".join(filter(None, [detail, _ct_chase_note(fresh)]))
    return status, detail, dur, fresh


def scan_myp(scope: object, stamp: str, timeout_s: int, provider: str = "auto",
             max_products: int = 0, delay_s: float = 3.0) -> tuple[str, str, float, Path | None]:
    repo = REPOS["myp"]
    out = repo / "results" / f"integrated_{stamp}.xlsx"
    cmd = [str(VENV_PY["myp"]), str(repo / "myp_arbitrage_scanner.py"),
           # THRESHOLD EM PERCENT INTEIRO (30 = 30%) — convenção do MYP!
           "--threshold", "30", "--min-price", "50", "-o", str(out),
           "--tcg-source", provider, "--delay", str(delay_s)]
    if max_products:
        cmd += ["--max-products", str(max_products)]
    note = ""
    if not is_full(scope):  # full = sem --editions (varre catálogo inteiro)
        myp_eds, skipped = to_myp_editions(scope)
        if not myp_eds:
            return ("pulado (escopo)", _skip_note(skipped, "MYP não cobre"), 0.0, None)
        cmd += ["--editions", *myp_eds]
        note = _skip_note(skipped, "MYP não cobre")
    status, detail, dur = _run_step("myp", cmd, repo, timeout_s,
                                    LOG_DIR / f"myp_{stamp}.log")
    if status == "parcial" and not out.exists():  # exit 2 sem XLSX (ex.: --editions não casou)
        status, detail = "falhou", f"{detail}; sem saída deste run"
    sidecar = Path(str(out) + ".status.json")
    if status in ("ok", "parcial") and sidecar.exists():
        # O MYP também sai 0 com ressalvas (edição não achada, preço TCG que não carregou):
        # o sidecar é o único lugar que diz isso, e "ok" seria falso.
        try:
            reason = str(json.loads(sidecar.read_text(encoding="utf-8")).get("reason", ""))
        except (OSError, ValueError, AttributeError):
            reason = "status da coleta ilegível"
        status, detail = "parcial", "; ".join(filter(None, [detail, reason]))
    if note:
        detail = f"{detail}; {note}" if detail else note
    return status, detail, dur, (out if out.exists() else None)


def _comc_cmd(era: str, abbrevs: list[str] | None, max_run_s: int = 0,
              chase_only: bool = False) -> list[str]:
    # `scan` é o único subcomando de varredura do CLI do COMC (não existe `targeted`,
    # --fetch-mode nem --no-sheets); --restart é aceita e ignorada. Ver test_comc_command.
    cmd = [str(VENV_PY["comc"]), "-m", "comc_scanner", "scan",
           "--era", era, "--restart", *(["--chase-only"] if chase_only else []),
           # Só carta solta NM: o padrão do COMC hoje é NM+LP+EX-NM e mais slabs.
           "--raw-only", "--conditions", "NM"]
    if abbrevs:  # allowlist do COMC: nomes/abrevs separados por vírgula
        cmd += ["--sets", ",".join(abbrevs)]
    # corte de origem EXPLÍCITO (inteiro, sobre a venda): a env MIN_DISCOUNT_PERCENT do
    # COMC não pode apertá-lo sem o integrado saber. Piso $10 = default do COMC.
    cmd += ["--min-discount", str(COMC_MIN_DISCOUNT_PERCENT)]
    # O COMC só grava ao terminar (ou a cada hora). Parar sozinho um pouco antes do nosso
    # limite, gravando a cada 5 min, preserva o que já leu; morto pelo timeout, perdia tudo.
    if max_run_s:
        cmd += ["--interval", "300", "--max-run-seconds", str(max_run_s)]
    return cmd


# Chaves do funil do COMC (results/*_latest.json) que significam "não vi tudo".
COMC_GAPS = {
    "reference_errors": "fonte de preço fora do ar",
    "comc_aborted": "run abortado",
    "run_stopped_early": "parou no tempo máximo",
    "comc_errors": "set(s) bloqueado(s) ou que não carregaram",
    "comc_partial_sets": "set(s) lido(s) pela metade",
    "sets_wrong_path": "set(s) com caminho errado no catálogo, não varridos",
    "sets_without_reference": "set(s) sem nenhuma fonte de preço",
    "listing_errors": "oferta(s) com erro de leitura, puladas",
}


def _comc_gaps(summary: dict, scoped: bool) -> list[str]:
    """O que o COMC diz não ter visto. Ele sai com código 0 mesmo com set bloqueado ou
    pulado; sem ler isto, "não achei" e "não olhei" ficariam iguais no resumo."""
    funnel = summary.get("funnel") if isinstance(summary.get("funnel"), dict) else {}
    gaps = [f"{text} ({funnel[k]})" for k, text in COMC_GAPS.items() if funnel.get(k)]
    coverage = summary.get("coverage") if isinstance(summary.get("coverage"), dict) else {}
    missing = [n for era in coverage.values() if isinstance(era, dict)
               for n in era.get("without_validated_path") or []]
    if missing and scoped:   # em full a lista é o catálogo inteiro sem caminho: não é falha
        gaps.append("sem caminho validado na COMC: " + ", ".join(map(str, missing)))
    return gaps


def _comc_cli_rejected(log_path: Path) -> bool:
    """True se o argparse do COMC recusou a linha de comando (exit 2 de uso, que
    _run_step leria como "parcial"): é falha operacional, não scan interrompido."""
    try:
        # raiz: "comc_scanner: error:"; subparser: "comc_scanner scan: error:"
        return bool(re.search(r"comc_scanner( \w[\w-]*)?: error:",
                              log_path.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return False


def _comc_no_coverage(log_path: Path) -> bool:
    """True se o COMC não escaneou nada: nenhum set validado cruza a era/allowlist
    (pipeline.run_scan loga isso, grava CSV vazio e sai 0). É falta de COBERTURA,
    não ausência de oportunidades."""
    try:
        return "Nenhum set validado intersecta a era" in log_path.read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return False


def scan_comc(scope: object, stamp: str, timeout_s: int,
              chase_only: bool = False) -> tuple[str, str, float, list[Path]]:
    repo = REPOS["comc"]
    # O COMC scaneia por ERA mas aceita allowlist --sets DENTRO da era. Em modo
    # escopo, varremos só as eras necessárias filtrando pelos abbrevs pedidos
    # (mais coerente E mais rápido que varrer a era inteira). Em full, as três eras
    # sem allowlist ("middle", 2004-2019, ficava de fora sem aviso).
    skipped: list[str] = []
    if is_full(scope):
        era_groups: list[tuple[str, list[str] | None]] = [(e, None) for e in COMC_ERAS]
    else:
        groups, skipped = to_comc(scope)
        if not groups:  # escopo só tem sets que o COMC não cobre (ex.: só ME)
            return ("pulado (escopo)",
                    _skip_note(skipped, "COMC não cobre — ex.: era ME sem slug"),
                    0.0, [])
        era_groups = [(era, abbrevs) for era, abbrevs in groups]
    print("[comc] ATENÇÃO: o COMC é HEADFUL — vai abrir uma janela do Chrome "
          "de verdade (necessário pro Cloudflare). Não feche a janela.")
    t_start = time.time()  # p/ não confundir CSV deste run com sobra de run antigo
    results, details, total_dur = [], [], 0.0   # results: status por era
    uncovered: list[str] = []
    max_run_s = max(60, int(timeout_s * 0.9)) if timeout_s > 120 else 0
    for era, abbrevs in era_groups:
        cmd = _comc_cmd(era, abbrevs, max_run_s, chase_only)
        era_start = time.time()
        status, detail, dur = _run_step(f"comc-{era}", cmd, repo, timeout_s,
                                        LOG_DIR / f"comc_{era}_{stamp}.log",
                                        # CHASE_ONLY=true no .env da COMC filtraria sem ninguém saber
                                        env_extra={"CHASE_ONLY": "true" if chase_only else "false"})
        total_dur += dur
        if status == "ok" and _comc_no_coverage(LOG_DIR / f"comc_{era}_{stamp}.log"):
            uncovered.append(era)
            results.append(status)
            details.append(f"{era}: COMC não cobre os sets pedidos: "
                           f"{', '.join(abbrevs) if abbrevs else 'era inteira'}")
            continue
        if status != "ok" and _comc_cli_rejected(LOG_DIR / f"comc_{era}_{stamp}.log"):
            status, detail = "falhou", "falha operacional: comando COMC indisponível (CLI recusou a linha de comando)"
        sidecar = _fresh(repo / "results" / f"comc_deals_{era}_latest.json", era_start)
        summary = comc_run_summaries(repo).get(era, {}) if sidecar else {}
        gaps = _comc_gaps(summary, abbrevs is not None)
        if chase_only:
            funnel = summary.get("funnel")
            details.append(f"{era}: " + _chase_note(funnel.get("skip_rarity", 0) if isinstance(funnel, dict) else None))
        if max_run_s and dur >= max_run_s and not any(COMC_GAPS["run_stopped_early"] in g for g in gaps):
            gaps.append(COMC_GAPS["run_stopped_early"])   # versão do COMC que para calada
        if status == "ok" and gaps:
            status = "parcial"
        if status != "ok":
            details.append(f"{era}: " + "; ".join(filter(None, [detail, *gaps])))
        results.append(status)
    note = _skip_note(skipped, "COMC não cobre")
    if note:
        details.append(note)
    # IMPORTANTE: o COMC mantém um *_latest.csv FIXO por era (sobrescrito). Só
    # devolvemos os das eras VARRIDAS neste run E escritos AGORA (mtime>=t_start)
    # — senão um vintage_latest.csv de um run --full anterior vazaria deals fora
    # do escopo (ex.: WotC vintage numa run --sets PRE,SSP que só varreu recent).
    bad = [s for s in results if s != "ok"]
    # Uma era que falhou não apaga as que deram certo: vira parcial, com o motivo.
    overall = "ok" if not bad else bad[0] if len(set(results)) == 1 else "parcial"
    scanned_eras = {era for era, _ in era_groups}
    outs = [p for p in latest_comc_outputs(repo)
            if any(f"comc_deals_{e}_latest" in p.name for e in scanned_eras)
            and _fresh(p, t_start)]
    if overall == "ok" and len(uncovered) == len(era_groups):
        return "sem cobertura", "; ".join(details), total_dur, []
    if overall == "ok" and not outs:
        summaries = comc_run_summaries(repo)
        fresh_zero = all(
            summaries.get(era, {}).get("count") == 0
            and _fresh(repo / "results" / f"comc_deals_{era}_latest.json", t_start)
            for era in scanned_eras)
        if fresh_zero:
            overall = "ok (0 deals)"
    return overall, "; ".join(details), total_dur, outs


def collect_liga(scope: object, stamp: str) -> tuple[str, str]:
    """Dispara a COLETA ao vivo da Liga pros sets do escopo (HEADFUL — abre
    Chrome). Passo à parte, com timeout próprio: se falhar/estourar, devolve o
    status mas o run da Liga continua tentando ler o CSV que houver. NÃO roda em
    full (coletar o catálogo inteiro ao vivo é inviável)."""
    repo = REPOS["liga"]
    if is_full(scope):
        return "pulado (coleta)", "--collect-liga não se aplica a full (coleta ao vivo do catálogo inteiro é inviável)"
    liga_codes, _ = to_liga_codes(scope)
    if not liga_codes:
        return "pulado (escopo)", "nenhum set do escopo existe na Liga"
    cmd = [str(VENV_PY["liga"]), str(repo / "src" / "collect_liga_live.py"),
           "--sets", *liga_codes, "--no-report"]
    print("[liga-collect] ATENÇÃO: coleta ao vivo HEADFUL — abre janela do Chrome "
          "(patchright fura o Cloudflare). Não feche a janela.")
    limit = source_timeout("liga-collect", scope)
    status, detail, _dur = _run_step("liga-collect", cmd, repo, limit,
                                     LOG_DIR / f"liga_collect_{stamp}.log")
    if status == "timeout":
        return "timeout (coleta)", f"coleta da Liga excedeu {limit//60} min"
    if status == "parcial":   # exit 2 do coletor = bloqueado/página mudou: nenhum CSV novo
        return "falhou (coleta)", detail
    if status != "ok":
        return f"{status} (coleta)", detail
    return "ok (coleta)", f"coletou {', '.join(liga_codes)}"


def _liga_csv_notes(csv_path: Path) -> str:
    """Ressalvas da coleta (cartas não lidas, preço ilegível) que o coletor da Liga grava
    em `<csv>.status.json`. '' = sem ressalva, ou versão que ainda não grava o arquivo."""
    side = Path(str(csv_path) + ".status.json")
    if not side.exists() or side.stat().st_mtime < csv_path.stat().st_mtime - 1:
        return ""
    try:
        return " ".join(str(n) for n in json.loads(side.read_text(encoding="utf-8")).get("notes") or [])
    except (OSError, ValueError, AttributeError, TypeError):
        return "status da coleta da Liga ilegível"


LIGA_STALE_PRICES = "está parada desde"
# Avisos que não significam carta por ler: não rebaixam a coleta para "parcial".
_LIGA_INFO_NOTE = re.compile(r"cole[çc][ãa]o nova|edi[çc][ãa]o nova|ainda n[ãa]o confirmado", re.IGNORECASE)


def _liga_report_notes(log_path: Path) -> list[str]:
    """Ressalvas ("> ⚠️ ...") que o relatório da Liga imprime: o JSON dela só traz as linhas."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [m.strip() for m in re.findall(r"^> ⚠️ (.+)$", text, re.MULTILINE)]


def scan_liga(scope: object, stamp: str, timeout_s: int, collect: bool = False,
              fx: float = 0.0) -> tuple[str, str, float, Path | None]:
    """Liga roda a partir do data/liga_offers.csv do repo da Liga.

    Dois modos:
      - collect=False (padrão): consome o CSV mais recente (gerado pelo coletor
        ao vivo de lá, headful) e AVISA se ele não cobre os sets do escopo. Não
        dispara coleta — ela é headful/lenta e não roda sozinha de madrugada.
      - collect=True (--collect-liga): dispara a coleta ao vivo dos sets do
        escopo ANTES de ler (passo headful com timeout próprio; se falhar, segue
        lendo o CSV que houver). É opt-in justamente por ser headful."""
    repo = REPOS["liga"]
    collect_note = ""
    started = time.time()
    if not collect:
        return "indisponível", "coleta nova da Liga exige --collect-liga", 0.0, None
    if collect:
        cstatus, cdetail = collect_liga(scope, stamp)
        collect_note = f"coleta: {cstatus} ({cdetail})" if cdetail else f"coleta: {cstatus}"
        if not cstatus.startswith("ok"):
            return cstatus, cdetail, 0.0, None
    csv_real = repo / "data" / "liga_offers.csv"
    if not csv_real.exists():
        base = ("sem data/liga_offers.csv; rode o coletor ao vivo no repo da Liga "
                "(src/collect_liga_live.py --sets ... --no-report) ou use "
                "--collect-liga, e re-rode")
        return ("indisponível", f"{base}; {collect_note}" if collect_note else base, 0.0, None)
    if not _fresh(csv_real, started):
        return "falhou", "coleta não produziu CSV novo", 0.0, None
    stale = _staleness_warning(csv_real.stat().st_mtime)
    wanted = [] if is_full(scope) else to_liga_names(scope)
    coverage = "" if collect else _liga_coverage_note(csv_real, wanted)
    cmd = [str(VENV_PY["liga"]), str(repo / "src" / "main.py")]
    log_path = LOG_DIR / f"liga_{stamp}.log"
    status, detail, dur = _run_step(
        "liga", cmd, repo, timeout_s, log_path,
        # Sem LIGA_USD_BRL_RATE a Liga usa R$5,20 FIXO e todas as margens saem erradas:
        # vai o câmbio desta execução (ou "auto", a cotação do dia que ela mesma busca).
        env_extra={"LIGA_OFFERS_SOURCE": "csv", "LIGA_TCG_SOURCE": "tcgplayer",   # preço da versão certa da carta
                   "LIGA_OFFERS_CSV": str(csv_real),
                   "LIGA_USD_BRL_RATE": f"{fx:.4f}" if fx > 0 else "auto"})
    # O relatório repete as ressalvas da coleta e acrescenta as do preço.
    notes = _liga_report_notes(log_path)
    unread = [n for n in notes if not _LIGA_INFO_NOTE.search(n)]
    if not notes and _liga_csv_notes(csv_real):
        notes = unread = [_liga_csv_notes(csv_real)]
    if notes:
        detail = " ".join(filter(None, [*notes, detail]))
    if status == "ok" and unread:
        status = "parcial"
    for extra in (collect_note, coverage, stale):  # avisos — nunca bloqueiam o run
        if extra:
            detail = f"{extra}; {detail}" if detail else extra
    reports = sorted((repo / "reports").glob("report_*.json"),
                     key=lambda p: p.stat().st_mtime)
    out = reports[-1] if status in ("ok", "parcial") and reports and _fresh(reports[-1], started) else None
    if out:  # sidecar marcando que ESTE report veio de CSV real (não mock)
        (OUT_DIR / "liga_trusted.json").write_text(
            json.dumps({"report": str(out), "stamp": stamp}), encoding="utf-8")
    return status, detail, dur, out


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Scanner integrado de singles Pokémon (MYP+CT+COMC+Liga)")
    ap.add_argument("--profile", choices=["quick", "full", "group2"], default=None,
                    help="quick = principais sets SV+ME; full = catálogo inteiro "
                         "(HORAS). Default quick. Mutuamente exclusivo com --sets.")
    ap.add_argument("--sets", type=str, default=None,
                    help="ESCOPO COORDENADO: códigos canônicos de set separados "
                         "por vírgula (ex.: PRE,SSP,SCR) — os 4 scanners varrem "
                         "EXATAMENTE esses sets, cada um na sua convenção. Também "
                         "aceita um profile (quick/full). Mutuamente exclusivo com "
                         "--profile.")
    ap.add_argument("--collect-liga", action="store_true",
                    help="coleta nova obrigatória para executar a Liga (HEADFUL, abre Chrome)")
    ap.add_argument("--sources", default="myp,ct",
                    help="fontes, separadas por vírgula (myp,ct,comc,liga)")
    ap.add_argument("--skip-scan", action="store_true",
                    help="NÃO roda scanners; só normaliza os outputs já existentes")
    ap.add_argument("--min-margin", type=float, default=MIN_MARGEM_VENDA_PCT_DEFAULT,
                    help="corte unificado em percent de MARGEM SOBRE A VENDA ((ref − compra)/ref), nunca ROI; fontes preservam seus cortes próprios. Linhas abaixo do corte ficam no diagnóstico.")
    ap.add_argument("--notorious-only", action="store_true",
                    help="só cartas de Pokémon notórios (lista curada)")
    ap.add_argument("--chase-only", action="store_true",
                    help="CardTrader e COMC trazem só as raridades mais procuradas (o resumo diz "
                         "quantas ficaram de fora). Padrão: todas, como MYP e Liga, que não têm esse filtro")
    ap.add_argument("--fx", type=float, default=None,
                    help="câmbio explícito para fontes sem FX próprio; padrão = consulta nova, nunca cotação antiga")
    ap.add_argument("--timeout", type=int, default=None,
                    help="sobrescreve o timeout (segundos) de CADA fonte")
    ap.add_argument("--liga-report", type=str, default=None,
                    help="(skip-scan) caminho de um report da Liga vindo de CSV REAL; "
                         "sem isso a Liga é pulada (reports antigos são mock)")
    ap.add_argument("--ct-provider", choices=["tcgcsv", "pokemontcg", "justtcg"], default="tcgcsv")
    ap.add_argument("--myp-provider", choices=["auto", "tcgcsv", "pokemontcg"], default="auto")
    ap.add_argument("--myp-max-products", type=int, default=0,
                    help="diagnóstico: limite de produtos por edição, 0 = todos")
    ap.add_argument("--myp-delay", type=float, default=3.0,
                    help="intervalo entre consultas MYP em segundos (default: 3); Retry-After continua sendo respeitado")
    ap.add_argument("--ct-output", type=Path, help="arquivo explícito para releitura histórica (--skip-scan)")
    ap.add_argument("--myp-output", type=Path, help="arquivo explícito para releitura histórica (--skip-scan)")
    args = ap.parse_args()

    sources = list(dict.fromkeys(s.strip().lower() for s in args.sources.split(",") if s.strip()))
    import math
    if not sources or not math.isfinite(args.min_margin) or args.min_margin < 0:
        ap.error("fontes não podem ser vazias; margem deve ser finita e não negativa")
    if args.fx is not None and (not math.isfinite(args.fx) or args.fx <= 0):
        ap.error("--fx deve ser finito e positivo")
    if args.myp_max_products < 0 or (args.timeout is not None and args.timeout <= 0):
        ap.error("limite de produtos deve ser não negativo; timeout deve ser positivo")
    if not math.isfinite(args.myp_delay) or args.myp_delay <= 0:
        ap.error("--myp-delay deve ser finito e positivo")
    if not args.skip_scan and (args.ct_output or args.myp_output or args.liga_report):
        ap.error("arquivos explícitos só podem ser usados com --skip-scan (histórico)")
    bad = [s for s in sources if s not in REPOS]
    if bad:
        ap.error(f"fontes desconhecidas: {bad} (válidas: myp, ct, comc, liga)")

    # ── ESCOPO COORDENADO: --sets e --profile são mutuamente exclusivos ──────
    if args.sets and args.profile:
        ap.error("--sets e --profile são mutuamente exclusivos (escolha um)")
    scope_spec = args.sets or args.profile or "quick"  # default histórico
    try:
        scope = resolve_scope(scope_spec)
    except UnknownSetError as exc:
        ap.error(str(exc))
    scope_label = ("full (catálogo inteiro)" if is_full(scope)
                   else ", ".join(e.canonical for e in scope))
    print(f"Escopo de sets: {scope_label}")
    if args.collect_liga and "liga" in sources and not is_full(scope) \
            and not args.skip_scan:
        print("[liga] --collect-liga ATIVO: a coleta ao vivo (headful) será "
              "disparada pros sets do escopo.")
    if args.skip_scan and args.sets:
        # Honesto: --skip-scan re-lê o output MAIS RECENTE de cada fonte, que pode
        # ter sido gerado com OUTRO escopo. Não filtramos as linhas pelo escopo
        # aqui (as fontes não expõem código de set por linha uniformemente).
        print("[aviso] --sets é IGNORADO em --skip-scan: a tabela reflete os "
              "outputs mais recentes de cada fonte, no escopo em que foram "
              "gerados (não há filtro por set na releitura).")
    if args.skip_scan and args.collect_liga:
        print("[aviso] --collect-liga é IGNORADO em --skip-scan (a fase de scan "
              "não roda; nenhuma coleta é disparada).")
    if args.skip_scan and args.chase_only:
        print("[aviso] --chase-only é IGNORADO em --skip-scan (vale só para a coleta).")
        args.chase_only = False
    # Mostrar o limite ampliado em escopos grandes.
    if not is_full(scope) and not args.skip_scan and not args.timeout \
            and len(scope) > len(resolve_scope("quick")):
        limits = ", ".join(f"{s.upper()} {source_timeout(s, scope)//60} min" for s in sources)
        print(f"[aviso] escopo com {len(scope)} sets; limite por fonte: {limits}. "
              f"Ajuste --timeout <segundos> se necessário.")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f") + "_" + uuid.uuid4().hex[:6]
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    fx_global = args.fx or (fresh_fx() if not args.skip_scan else 0.0)
    fx_origin = "--fx" if args.fx else "consulta atual" if fx_global else "indisponível; sem fallback"
    print(f"FX global USD→BRL: {fx_global:.3f} ({fx_origin})")

    statuses: list[SourceStatus] = []
    deals = []

    # ── fase 1: scan (ou descoberta de outputs, se --skip-scan) ─────────
    produced: dict[str, object] = {}
    for src in sources:
        if args.skip_scan:
            continue
        timeout_s = source_timeout(src, scope, args.timeout)
        try:
            if src == "ct":
                st, det, dur, out = scan_ct(scope, stamp, timeout_s, args.ct_provider, args.chase_only)
            elif src == "myp":
                st, det, dur, out = scan_myp(scope, stamp, timeout_s, args.myp_provider,
                                            args.myp_max_products, args.myp_delay)
            elif src == "comc":
                st, det, dur, out = scan_comc(scope, stamp, timeout_s, args.chase_only)
            else:
                st, det, dur, out = scan_liga(scope, stamp, timeout_s,
                                              collect=args.collect_liga, fx=fx_global)
        except Exception as exc:  # isolamento: 1 fonte quebrada não derruba o run
            st, det, dur, out = "falhou", f"{type(exc).__name__}: {exc}", None, None
            traceback.print_exc(file=sys.stderr)
        produced[src] = out
        statuses.append(SourceStatus(source=src.upper(), status=st, detail=det,
                                     collected_at=datetime.now().astimezone().isoformat(),
                                     duration_s=dur,
                                     output_path=str(out) if out and not isinstance(out, list)
                                     else "; ".join(str(p) for p in out) if out else ""))

    # ── fase 2: normalizar ───────────────────────────────────────────────
    readers = {"ct": read_ct, "myp": read_myp}
    for src in sources:
        status_obj = next((s for s in statuses if s.source == src.upper()), None)
        if status_obj is None:
            status_obj = SourceStatus(source=src.upper(), status="pulado (skip-scan)",
                                      mode="historical", detail="RELEITURA HISTÓRICA, não é coleta atual")
            statuses.append(status_obj)
        # Fonte fora do escopo desta run NÃO lê output antigo (senão a tabela
        # mostraria deals stale de um scan anterior, fora do escopo pedido).
        if status_obj.status.startswith("pulado (escopo)"):
            continue
        read_ok = False   # True = um arquivo foi lido e cumpriu o contrato
        try:
            src_deals = []
            if src in readers:
                reader = readers[src]
                path = ({"ct": args.ct_output, "myp": args.myp_output}.get(src)
                        if args.skip_scan else produced.get(src))
                if not args.skip_scan and not status_obj.status.startswith(("ok", "parcial")):
                    continue
                if path:
                    src_deals = reader(Path(path), fx_global)
                    read_ok = True
                    status_obj.output_path = str(path)
                    if args.skip_scan:
                        from datetime import timezone
                        status_obj.collected_at = datetime.fromtimestamp(Path(path).stat().st_mtime, timezone.utc).isoformat()
                    if status_obj.status.startswith("pulado"):
                        status_obj.status = "ok (histórico explícito)"
                else:
                    _mark_no_output(status_obj)
            elif src == "comc":
                paths = produced.get(src) or []
                if paths:
                    for p in paths:
                        src_deals += read_comc(Path(p), fx_global)
                    read_ok = True
                    status_obj.output_path = "; ".join(str(p) for p in paths)
                    if status_obj.status.startswith("pulado"):
                        status_obj.status = "ok (output existente)"
                else:
                    # CSV vazio ≠ scan ausente: o sidecar JSON com count==0
                    # prova run bem-sucedido sem deals ("ok (0 deals)").
                    if status_obj.status not in ("ok (0 deals)", "sem cobertura"):
                        _mark_no_output(status_obj)
            elif src == "liga":
                path = produced.get(src)
                if not path and args.liga_report:
                    path = Path(args.liga_report)
                if path and Path(path).exists():
                    src_deals = read_liga(Path(path), fx_global)
                    read_ok = True
                    status_obj.output_path = str(path)
                    if status_obj.status.startswith("pulado"):
                        status_obj.status = "ok (histórico explícito)"
                elif status_obj.status.startswith("pulado"):
                    status_obj.status = "indisponível"
                    status_obj.detail = (
                        "sem report de CSV real neste run; rode o coletor ao vivo "
                        "no repo da Liga (src/collect_liga_live.py --sets ...) e o "
                        "integrado SEM --skip-scan, ou aponte --liga-report pra um "
                        "report gerado de CSV real (reports MOCK não entram)")
            status_obj.deals_raw = len(src_deals)
            no_price = sum(1 for d in src_deals if d.ref_brl <= 0 or d.compra_brl <= 0)
            if no_price:  # nunca margem com zero: a linha fica, marcada, e o status avisa
                status_obj.detail = "; ".join(filter(None, [
                    status_obj.detail,
                    f"{no_price} linha(s) sem preço de compra/referência — margem não calculada"]))
            for deal in src_deals:
                # CT parcial (exit 20-23): o motivo por linha já vem de ct_row_to_deal
                if status_obj.status.startswith(("parcial", "timeout", "falhou")) and src != "ct":
                    # Nota, não motivo de revisão: o que falta são OUTRAS cartas; o preço
                    # desta linha foi lido inteiro. O resumo por fonte diz o que faltou.
                    deal.notas.append("coleta parcial — outras cartas desta fonte podem faltar")
                if args.skip_scan:
                    deal.review_reasons.append("releitura histórica — preço não renovado")
            if read_ok:
                new_status, note = assess_coverage(status_obj.status, src_deals)
                status_obj.status = new_status
                status_obj.detail = "; ".join(filter(None, [status_obj.detail, note]))
            if src == "liga" and LIGA_STALE_PRICES in status_obj.detail:
                for deal in src_deals:
                    deal.review_reasons.append("tabela de preços do TCGplayer parada há mais de 3 dias")
            unchecked = sum(COMC_UNCHECKED in d.notas for d in src_deals)
            if unchecked:
                status_obj.detail = "; ".join(filter(None, [
                    status_obj.detail, f"{unchecked} de {len(src_deals)} carta(s) sem comparação com vendas reais"]))
            kept = [d for d in filter_deals(src_deals, args.min_margin, args.notorious_only)
                    if not bucket_for(d, args.min_margin).startswith("Rejeitados")]
            status_obj.deals_kept = len(kept)
            deals.extend(src_deals)
        except Exception as exc:  # uma fonte quebrada não derruba a entrega
            status_obj.status = "falhou (normalização)"
            status_obj.detail = f"{type(exc).__name__}: {exc}"
            traceback.print_exc(file=sys.stderr)

    for s in statuses:
        s.origin_cut = ORIGIN_CUTS.get(s.source.lower(), "")
        if args.skip_scan and s.origin_cut:
            s.origin_cut += " (releitura: corte real do arquivo desconhecido)"

    # ── fase 3: entrega ─────────────────────────────────────────────────
    visible = [d for d in deals if not args.notorious_only or d.notorio]
    title = "Scanner integrado — formato MyP Cards"
    if args.skip_scan:
        title += " — RELEITURA HISTÓRICA (não é coleta atual)"
    if args.myp_max_products:
        title += f" — DIAGNÓSTICO LIMITADO ({args.myp_max_products} produtos/edição MYP)"
    outcome = run_outcome(statuses)
    # Escopo full varre o catálogo da própria fonte, não a lista do integrado: nada a avisar.
    sets_notice = "" if args.skip_scan or is_full(scope) else new_sets_notice(
        fetch_groups(), {e.canonical for e in scope} if scope_spec.strip().lower() in PROFILES else None)
    md = build_markdown(visible, statuses, fx_global, args.min_margin,
                        args.notorious_only, title=title, outcome=outcome, notice=sets_notice)
    # Seção ADITIVA: a mesma carta em ≥2 fontes, preço lado a lado (não substitui
    # a tabela plana acima — regra do operador é mostrar TODOS os deals).
    cross = group_cross_source([d for d in visible if d.compra_brl > 0 and d.ref_brl > 0
                               and d.validation_status not in {"STALE", "API_ERROR", "PRICE_CHANGED", "rejected"}])
    md += "\n" + build_cross_source_markdown(cross, args.min_margin)
    md_path = OUT_DIR / f"integrated_{stamp}.md"
    md_path.write_text(md, encoding="utf-8")
    xlsx_path = OUT_DIR / f"integrated_{stamp}.xlsx"
    write_xlsx(visible, xlsx_path)
    # ── ALIMENTA o store JSON que a API HTTP expõe (api.py). Falha aqui NUNCA
    # derruba a entrega no chat — é subproduto pra integração via API.
    try:
        scope_json = "historical: unknown" if args.skip_scan else "full" if is_full(scope) else [e.canonical for e in scope]
        store = build_store(visible, statuses, scope=scope_json, fx=fx_global,
                            min_margin=args.min_margin, stamp=stamp,
                            notorious_only=args.notorious_only)
        store.update(run_status={0: "done", 1: "failed", 2: "partial"}[run_exit_code(statuses)],
                     mode="historical" if args.skip_scan else "scan",
                     run_note=outcome, new_sets_notice=sets_notice, chase_only=args.chase_only,
                     diagnostic_limit=args.myp_max_products, myp_delay_s=args.myp_delay)
        if args.skip_scan:
            store_path = OUT_DIR / f"historical_store_{stamp}.json"
            save_store(store, path=store_path)
        else:
            store_path = OUT_DIR / 'deals_store.json'
            save_store(store)
        print(f"(store gravado: {store_path})")
    except Exception as exc:  # pragma: no cover — best-effort
        print(f"[aviso] não consegui alimentar o store da API: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
    print()
    print(md)
    print(f"(apoio local: {md_path} e {xlsx_path} — a entrega oficial é a "
          f"tabela acima, no chat)")
    print(outcome)
    return run_exit_code(statuses)


if __name__ == "__main__":
    raise SystemExit(main())
