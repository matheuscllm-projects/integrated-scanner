"""Rodada 2 de 2026-12-22: raridades descartadas em silêncio e aviso de coleção nova."""
import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

import new_sets
import run_integrated as run
from cross_source import canonical_set_of
from delivery import bucket_for, build_markdown
from normalize import COMC_UNCHECKED, Deal, comc_row_to_deal, ct_row_to_deal, liga_row_to_deal, myp_row_to_deal
from set_registry import entries, resolve_scope, to_ct_sets, to_myp_editions

HOJE = date(2026, 12, 22)


def _g(name, day):
    return {"groupId": 1, "name": name, "publishedOn": f"{day}T00:00:00"}


GROUPS = [_g("ME07: Flowing Fists", "2027-02-06"), _g("ME06: Delta Reign", "2026-11-06"),
          _g("ME: 30th Celebration", "2026-09-16"), _g("ME: 30th Celebration Classic Collection", "2026-09-16"),
          _g("ME05: Pitch Black", "2026-07-17"), _g("ME04: Chaos Rising", "2026-05-22"),
          _g("First Partner Pack", "2026-11-23"), _g("ME: Mega Evolution Promo", "2026-01-01"),
          _g("MEE: Mega Evolution Energies", "2025-09-26"), _g("ME01: Mega Evolution", "2025-09-26"),
          _g("SV08: Surging Sparks", "2024-11-08"), {"name": "ME99: Sem Data"}, "lixo"]


# ── coleção nova ─────────────────────────────────────────────────────────────
def test_unknown_recent_sets_are_announced():
    msg = new_sets.new_sets_notice(GROUPS, today=HOJE)
    assert "ME06: Delta Reign (lançada em 06/11/2026)" in msg
    assert "ME07: Flowing Fists (sai em 06/02/2027)" in msg and "30th Celebration (" in msg
    for quiet in ("Classic Collection", "Promo", "Energies", "First Partner", "Surging", "Sem Data",
                  "Chaos Rising", "Pitch Black"):
        assert quiet not in msg


def test_known_recent_sets_outside_a_profile_are_told_with_the_command():
    codes = {e.canonical for e in resolve_scope("quick")}
    msg = new_sets.new_sets_notice(GROUPS, codes, today=HOJE)
    assert "fora desta busca: ME05: Pitch Black, ME01: Mega Evolution (para pesquisar só estas: --sets PBL,MEG)" in msg


def test_ignored_and_fully_covered_lists_stay_quiet(monkeypatch):
    monkeypatch.setattr(new_sets, "IGNORED_NEW_SETS", frozenset({"ME06: Delta Reign"}))
    assert new_sets.new_sets_notice([_g("ME06: Delta Reign", "2026-11-06"), _g("ME04: Chaos Rising", "2026-05-22")],
                                    today=HOJE) == ""


@pytest.mark.parametrize("groups", [None, [{"nome": "x"}], [_g("SV08: Surging Sparks", "2024-11-08")]])
def test_a_check_that_could_not_be_made_is_said(groups):
    assert "não consegui conferir" in new_sets.new_sets_notice(groups, today=HOJE)


def test_fetch_groups_never_raises(monkeypatch):
    import requests

    def boom(*a, **k):
        raise requests.ConnectionError("sem rede")
    monkeypatch.setattr(requests, "get", boom)
    assert new_sets.fetch_groups() is None


def test_notice_reaches_the_top_of_the_delivery():
    md = build_markdown([], [], 5.0, notice="⚠️ Coleção nova fora da lista")
    assert "⚠️ Coleção nova fora da lista" in md


# ── registro ─────────────────────────────────────────────────────────────────
def test_mega_evolution_sets_are_available_but_not_in_quick():
    scope = resolve_scope("MEG,PFL,PBL")
    assert to_ct_sets(scope) == (["meg", "pfl"], ["PBL"])
    assert to_myp_editions(scope) == (["Mega Evolution", "Phantasmal Flames", "Pitch Black"], [])
    assert not {"MEG", "PFL", "PBL"} & {e.canonical for e in resolve_scope("quick")}


@pytest.mark.parametrize("title,canon", [
    ("Megaevolução: Fogo FantasmagóricoMega Evolution: Phantasmal Flames", "PFL"),
    ("Mega Evolution: Chaos Rising", "CHR"), ("MegaevoluçãoME01: Mega Evolution", "MEG"),
    ("Mega Evolution Black Star Promos", None), ("Mega Evolution Energies", None), ("Mega Evolution Energy", None), ("Mega Evolution: Delta Reign", None)])
def test_era_name_does_not_swallow_other_myp_sets(title, canon):
    assert canonical_set_of(Deal(fonte="MYP", carta="x", set_name=title)) == canon


def test_no_two_sets_share_a_code():
    for pick in (lambda e: e.canonical, lambda e: e.name, lambda e: e.ct, lambda e: e.myp):
        used = [pick(e) for e in entries() if pick(e)]
        assert len(used) == len(set(used))


# ── raridades ────────────────────────────────────────────────────────────────
def _ct(monkeypatch, tmp_path, dropped):
    cmds = []
    monkeypatch.setitem(run.REPOS, "ct", tmp_path)

    def step(name, cmd, *a, **k):
        cmds.append(cmd)
        out = Path(cmd[cmd.index("--output") + 1])
        out.parent.mkdir(parents=True, exist_ok=True)
        with pd.ExcelWriter(out) as w:
            pd.DataFrame({"x": []}).to_excel(w, sheet_name="Oportunidades", index=False)
            pd.DataFrame(dropped, columns=["Métrica", "Valor"]).to_excel(w, sheet_name="Stats", index=False)
        return "ok", "", 1.0
    monkeypatch.setattr(run, "_run_step", step)
    return cmds


def test_ct_brings_every_rarity_by_default(monkeypatch, tmp_path):
    cmds = _ct(monkeypatch, tmp_path, [["skipped_non_chase", 0]])
    assert run.scan_ct(resolve_scope("PRE"), "t", 60)[:2] == ("ok", "") and "--chase-only" not in cmds[0]


@pytest.mark.parametrize("stats,said", [([["skipped_non_chase", 37]], "37 anúncio(s)"),
                                        ([["outra", 1]], "quantidade não informada")])
def test_ct_filter_on_request_says_how_many_were_left_out(monkeypatch, tmp_path, stats, said):
    cmds = _ct(monkeypatch, tmp_path, stats)
    status, detail, *_ = run.scan_ct(resolve_scope("PRE"), "t", 60, chase_only=True)
    assert "--chase-only" in cmds[0] and status == "ok" and said in detail


def test_ct_names_what_the_filter_hid_and_survives_a_broken_file(monkeypatch, tmp_path):
    _ct(monkeypatch, tmp_path, [["skipped_non_chase", 5], ["fora_das_procuradas", "Zapdos 1/2 (pre) 41%"]])
    assert "Zapdos 1/2 (pre) 41%" in run.scan_ct(resolve_scope("PRE"), "t", 60, chase_only=True)[1]
    broken = tmp_path / "x.xlsx"
    broken.write_bytes(b"nada")
    assert "não informada" in run._ct_chase_note(broken) and "não informada" in run._chase_note(float("nan"))


# ── sinais de preço das fontes ───────────────────────────────────────────────
def test_myp_price_signals_leave_the_clean_bucket():
    base = {"Card Name": "Umbreon ex (161/131)", "Edition": "SV: Prismatic Evolutions", "Rarity": "Rara",
            "MYP EN NM (R$)": 120, "TCG Player (R$)": 200, "TCG US$": 40, "TCG Source": "real (tcgcsv)",
            "Match Status": "VERIFIED", "TCG URL": "https://www.tcgplayer.com/product/1",
            "⚠️ Possível Lixo": float("nan"), "⚠️ Ref Volátil": ""}
    assert bucket_for(myp_row_to_deal(base, 5.0)).startswith("Deals limpos")
    d = myp_row_to_deal(dict(base, **{"⚠️ Possível Lixo": "⚠️ LIXO?"}), 5.0)
    assert bucket_for(d) == "Validar manualmente" and "metade da referência" in d.review_reasons[0]
    d = myp_row_to_deal(dict(base, **{"⚠️ Ref Volátil": "⚠️ VOLÁTIL", "TCG Low US$": 12.5}), 5.0)
    assert bucket_for(d) == "Validar manualmente" and "US$ 12.50" in d.review_reasons[0]


def test_ct_low_listing_alert_leaves_the_clean_bucket():
    base = {"Card Name": "Umbreon ex", "Set": "Prismatic Evolutions (pre)", "Nº": "161", "Condição": "Near Mint",
            "Scan R$ (raw)": 90, "LIVE R$ (real)": 100, "TCG Market (BRL)": 200, "TCG Market (USD)": 40,
            "Validation Status": "VALIDATED_REAL", "Fonte Preço": "tcgcsv", "Ref Compatível": "Sim",
            "Link TCG": "https://www.tcgplayer.com/product/1", "Alerta Menor Anúncio": float("nan")}
    assert bucket_for(ct_row_to_deal(base, 5.0)).startswith("Deals limpos")
    d = ct_row_to_deal(dict(base, **{"Alerta Menor Anúncio": "já há anúncio no TCGplayer por US$ 18.00"}), 5.0)
    assert bucket_for(d) == "Validar manualmente" and "US$ 18.00" in d.review_reasons[0]


COMC = {"card": "Umbreon ex - 161/131", "number": "161/131", "set": "SV: Prismatic Evolutions",
        "listing_type": "Raw NM", "condition": "NM", "language": "en", "price_field": "market",
        "ref_source": "tcgplayer", "confidence": 0.97, "status": "OK", "review_reasons": "", "comc_price": 20.0,
        "tcg_reference": 40.0, "comc_url": "https://www.comc.com/x", "tcg_url": "https://www.tcgplayer.com/product/1"}


def test_comc_doubtful_reference_is_explained_in_plain_words():
    d = comc_row_to_deal(dict(COMC, status="MATCH_REVIEW",
                              review_reasons="market÷médio(25.00); market÷menor-anúncio(12.50)"), 5.0)
    assert bucket_for(d) == "Validar manualmente"
    assert "1,4× o preço médio" in d.review_reasons[0] and "(US$ 12.50)" in d.review_reasons[0]
    assert "÷" not in d.review_reasons[0]


def test_comc_price_without_sales_check_is_noted_not_demoted():
    d = comc_row_to_deal(dict(COMC, raw_check="missing", tcg_low=18.0), 5.0)
    assert bucket_for(d).startswith("Deals limpos") and COMC_UNCHECKED in d.notas
    assert any("US$ 18.00" in n for n in d.notas)
    clean = comc_row_to_deal(dict(COMC, raw_check="ok", tcg_low=float("nan")), 5.0)
    assert COMC_UNCHECKED not in clean.notas and not any("já há anúncio" in n for n in clean.notas)


LIGA = {"card_name": "Umbreon", "card_number": "059", "set_name": "Prismatic Evolutions", "price_liga_brl": 100.0,
        "price_tcg_brl": 200.0, "price_tcg_usd": 40.0, "exchange_rate": 5.0, "status": "approved", "match_score": 1.0,
        "liga_url": "https://liga/x", "tcg_url": "https://www.tcgplayer.com/product/1", "finish": "",
        "variant": "Holofoil", "price_source": "tcgcsv", "match_note": ""}


def test_liga_price_of_the_right_version_can_be_clean():
    d = liga_row_to_deal(LIGA, 5.0)
    assert bucket_for(d).startswith("Deals limpos") and d.variant == "Holofoil" and not d.review_reasons
    d = liga_row_to_deal(dict(LIGA, price_source="pokemontcg"), 5.0)
    assert bucket_for(d).startswith("Deals limpos") and any("fonte reserva" in n for n in d.notas) and d.variant == ""


def test_liga_doubt_goes_to_validation_with_its_reason():
    d = liga_row_to_deal(dict(LIGA, finish="Master Ball", match_score=0.8,
                              match_note="preço da versão Master Ball; a mais barata vale US$3.00"), 5.0)
    assert bucket_for(d) == "Validar manualmente"
    assert len(d.review_reasons) == 1 and "a mais barata vale US$3.00" in d.review_reasons[0]
    assert "versão anunciada na Liga: Master Ball" in d.notas


def test_liga_old_report_without_source_still_needs_validation():
    old = {k: v for k, v in LIGA.items() if k not in ("finish", "variant", "price_source", "match_note")}
    assert bucket_for(liga_row_to_deal(old, 5.0)) == "Validar manualmente"


@pytest.mark.parametrize("notes,status", [
    (["COLEÇÃO NOVA no TCGplayer, fora da lista do scanner: ME06: Delta Reign (DLR)."], "ok"),
    (["Código da Liga ainda não confirmado para: Black Bolt (BLK)."], "ok"),
    (["COLEÇÃO NOVA no TCGplayer: X.", "Set(s) que não abriram na Liga, fora desta tabela: SSP."], "parcial"),
    (["Tabela de preços por versão não carregou para: SSP. Usei a fonte reserva."], "parcial"),
    (["A tabela de preços do TCGplayer está parada desde 01/12/2026: as margens podem não valer hoje."], "parcial")])
def test_liga_report_warnings_reach_the_summary(monkeypatch, tmp_path, notes, status):
    envs = []
    monkeypatch.setitem(run.REPOS, "liga", tmp_path)
    for name in ("LOG_DIR", "OUT_DIR"):
        monkeypatch.setattr(run, name, tmp_path)

    def step(name, cmd, repo, t, log, env_extra=None, **k):
        folder, file = ("data", "liga_offers.csv") if name == "liga-collect" else ("reports", "report_1.json")
        (tmp_path / folder).mkdir()
        (tmp_path / folder / file).write_text("[]", encoding="utf-8")
        envs.append(env_extra)
        log.write_text("".join(f"> ⚠️ {n}\n\n" for n in notes), encoding="utf-8")
        return "ok", "", 1.0
    monkeypatch.setattr(run, "_run_step", step)
    got, detail, _, out = run.scan_liga(resolve_scope("PRE"), "t", 60, collect=True, fx=5.0)
    assert (got, bool(out)) == (status, True) and all(n in detail for n in notes)
    assert envs[-1]["LIGA_TCG_SOURCE"] == "tcgplayer"


def test_liga_rows_priced_with_a_stopped_table_are_not_clean(monkeypatch, tmp_path):
    report, stores = tmp_path / "report_1.json", []
    report.write_text(json.dumps([LIGA]), encoding="utf-8")
    monkeypatch.setattr(run, "OUT_DIR", tmp_path)
    monkeypatch.setattr(run, "fresh_fx", lambda: 5.0)
    monkeypatch.setattr(run, "save_store", lambda store, **k: stores.append(store))
    monkeypatch.setattr("sys.argv", ["x", "--sets", "PRE", "--sources", "liga", "--collect-liga"])
    for detail in ("", f"A tabela de preços do TCGplayer {run.LIGA_STALE_PRICES} 01/12/2026"):
        monkeypatch.setattr(run, "scan_liga", lambda *a, _d=detail, **k: ("ok", _d, 1.0, report))
        run.main()
    assert [s["deals"][0]["bucket"][:7] for s in stores] == ["Deals l", "Validar"]


def test_a_profile_given_as_sets_is_still_a_profile(monkeypatch, tmp_path):
    """A API manda sempre --sets, até para "quick"."""
    seen, stores = [], []
    monkeypatch.setattr(run, "OUT_DIR", tmp_path)
    monkeypatch.setattr(run, "save_store", lambda store, **k: stores.append(store))
    monkeypatch.setattr(run, "fresh_fx", lambda: 5.0)
    monkeypatch.setattr(run, "scan_ct", lambda *a, **k: ("falhou", "", 0.0, None))
    monkeypatch.setattr(run, "new_sets_notice", lambda g, codes: seen.append(codes) or "AVISO")
    for spec in ("quick", "PRE"):
        monkeypatch.setattr("sys.argv", ["x", "--sets", spec, "--sources", "ct"])
        run.main()
    assert "PRE" in seen[0] and "ASH" in seen[0] and seen[1] is None
    assert stores[0]["new_sets_notice"] == "AVISO" and stores[0]["chase_only"] is False


def test_comc_filter_is_optional_and_counted(monkeypatch, tmp_path):
    assert "--chase-only" not in run._comc_cmd("recent", ["PRE"])
    monkeypatch.setitem(run.REPOS, "comc", tmp_path)
    monkeypatch.setattr(run, "LOG_DIR", tmp_path)
    (tmp_path / "results").mkdir()
    cmds = []

    def step(name, cmd, *a, env_extra=None, **k):
        cmds.append(cmd)
        assert env_extra["CHASE_ONLY"] == ("true" if "--chase-only" in cmd else "false")
        base = tmp_path / "results" / "comc_deals_recent_latest"
        base.with_suffix(".csv").write_text("a\n1\n", encoding="utf-8")
        base.with_suffix(".json").write_text(json.dumps({"count": 1, "funnel": {"skip_rarity": 12}}), encoding="utf-8")
        return "ok", "", 1.0
    monkeypatch.setattr(run, "_run_step", step)
    status, detail, *_ = run.scan_comc(resolve_scope("PRE"), "t", 60, chase_only=True)
    assert "--chase-only" in cmds[0] and status == "ok" and "12 anúncio(s)" in detail
    status, detail, *_ = run.scan_comc(resolve_scope("PRE"), "t", 60)
    assert "--chase-only" not in cmds[1] and (status, detail) == ("ok", "")


