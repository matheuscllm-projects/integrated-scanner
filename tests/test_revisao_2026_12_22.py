"""Revisão 2026-12-22: o integrado lê o que os quatro scanners exportam HOJE."""
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_integrated
from cross_source import canonical_set_of, group_cross_source
from delivery import bucket_for
from normalize import (REPOS, Deal, comc_row_to_deal, ct_row_to_deal, liga_row_to_deal,
                       myp_row_to_deal, read_comc, read_ct)
from set_registry import SetEntry, entries, resolve_scope, to_comc, to_ct_sets, to_liga_codes

LIMPO, VALIDAR = "Deals limpos — referência real", "Validar manualmente"
REJEITADO = "Rejeitados / sem referência"

CT = {"Card Name": "Umbreon ex", "Set": "Prismatic Evolutions (pre)", "Nº": "161",
      "Condição": "Near Mint", "Idioma": "EN", "Scan R$ (raw)": 90, "LIVE R$ (real)": 100,
      "TCG Market (BRL)": 200, "TCG Market (USD)": 40, "Validation Status": "VALIDATED_REAL",
      "Fonte Preço": "tcgcsv", "Variant": "holofoil", "Ref Compatível": "Sim",
      "Link CardTrader": "https://ct/x", "Link TCG": "https://www.tcgplayer.com/product/1"}
COMC = {"card": "Umbreon ex - 161/131", "number": "161/131", "set": "SV: Prismatic Evolutions",
        "rarity": "Special Illustration Rare", "listing_type": "Raw NM", "condition": "NM",
        "language": "en", "sub_type": "Holofoil", "price_field": "market",
        "ref_source": "tcgplayer", "confidence": 0.97, "status": "OK", "review_reasons": "",
        "comc_price": 20.0, "tcg_reference": 40.0, "quantity": 1,
        "comc_url": "https://www.comc.com/x", "tcg_url": "https://www.tcgplayer.com/product/1"}
MYP = {"Card Name": "Umbreon ex (161/131)", "Edition": "SV: Prismatic Evolutions", "Rarity": "Rara",
       "MYP EN NM (R$)": 120, "TCG Player (R$)": 200, "TCG US$": 40, "TCG Source": "real (tcgcsv)",
       "TCG Finish": "Holofoil", "Match Status": "VERIFIED", "URL": "https://myp/x",
       "TCG URL": "https://www.tcgplayer.com/product/1"}
LIGA = {"card_name": "Umbreon ex", "card_number": "161", "set_name": "Prismatic Evolutions",
        "price_liga_brl": 110.0, "price_tcg_brl": 200.0, "price_tcg_usd": 40.0, "exchange_rate": 5.0,
        "status": "approved", "match_score": 1.0, "liga_url": "https://liga/x",
        "tcg_url": "https://prices.pokemontcg.io/tcgplayer/x"}


# ── COMC ─────────────────────────────────────────────────────────────────────
def test_comc_command_asks_only_near_mint_singles():
    cmd = run_integrated._comc_cmd("recent", ["PRE"])
    assert "--raw-only" in cmd
    assert cmd[cmd.index("--conditions") + 1] == "NM"


@pytest.mark.parametrize("extra", [
    {"listing_type": "Raw LP", "condition": "LP", "ref_source": "pricecharting-sales-lp"},
    {"listing_type": "PSA 9", "condition": "", "ref_source": "pricecharting-sales"},
    {"listing_type": "Raw EX-NM", "condition": "EX-NM"}])
def test_comc_non_near_mint_is_rejected_and_says_what_it_is(extra):
    d = comc_row_to_deal(dict(COMC, **extra), 5.0)
    assert bucket_for(d) == REJEITADO
    assert any(extra["listing_type"] in r for r in d.review_reasons)


def test_comc_real_reference_can_be_a_clean_deal():
    d = comc_row_to_deal(COMC, 5.0)
    assert d.review_reasons == [] and bucket_for(d) == LIMPO


@pytest.mark.parametrize("extra", [
    {"status": "MATCH_REVIEW", "review_reasons": "TCG÷vendas-raw(12.00)"},
    {"confidence": 0.8}, {"price_field": "low"}, {"comc_price": 12.0},
    {"ref_source": "pricecharting-sales"}])
def test_comc_doubtful_row_needs_validation(extra):
    assert bucket_for(comc_row_to_deal(dict(COMC, **extra), 5.0)) == VALIDAR


def test_comc_csv_number_and_blanks_survive_pandas(tmp_path):
    p = tmp_path / "c.csv"
    pd.DataFrame([dict(COMC, card="A", number="161", tcg_url=""),
                  dict(COMC, card="B", number="", rarity="")]).to_csv(p, index=False)
    a, b = read_comc(p, 5.0)
    assert (a.numero, b.numero) == ("161", "")          # era "161.0" (casava como 1610) e "nan"
    assert a.link_tcg == "" and b.raridade == ""        # era "nan"


def test_comc_real_row_builder_matches_reader():
    """Linha produzida pelo código do scanner-comc de hoje → deal limpo."""
    if not (REPOS["comc"] / "comc_scanner" / "models.py").exists():
        pytest.skip("scanner-comc não está neste ambiente")
    sys.path.insert(0, str(REPOS["comc"]))
    try:
        from comc_scanner.models import ComcListing, Deal as CDeal, TcgPrice, TcgProduct  # noqa: F401
    finally:
        sys.path.remove(str(REPOS["comc"]))
    import types
    listing = ComcListing(raw_name="Umbreon ex", price=20.0, url="https://www.comc.com/x", condition="NM")
    product = types.SimpleNamespace(name="Umbreon ex - 161/131", number="161/131", rarity="SIR",
                                    set_name="SV: Prismatic Evolutions",
                                    url="https://www.tcgplayer.com/product/1")
    row = CDeal(listing=listing, product=product, price=types.SimpleNamespace(low=30.0, mid=41.0), tcg_reference=40.0,
                price_field_used="market", sub_type_used="Holofoil", margin=0.5,
                match_confidence=0.97, match_reason="x").as_row()
    d = comc_row_to_deal(row, 5.0)
    assert bucket_for(d) == LIMPO and d.variant == "Holofoil"


# ── CardTrader ───────────────────────────────────────────────────────────────
def test_ct_certified_reference_is_clean():
    assert bucket_for(ct_row_to_deal(CT, 5.0)) == LIMPO


@pytest.mark.parametrize("extra", [
    {"Ref Compatível": "Não"}, {"Ref Compatível": "Inferido"}, {"Ref Compatível": float("nan")},
    {"Nº": "TG12"}, {"Nº": "GG44"}, {"Nº": "153a"}])
def test_ct_row_the_source_does_not_approve_is_never_clean(extra):
    d = ct_row_to_deal(dict(CT, **extra), 5.0)
    assert bucket_for(d) == VALIDAR and d.review_reasons


def test_ct_numeric_column_with_blank_keeps_number(tmp_path):
    p = tmp_path / "ct.xlsx"
    with pd.ExcelWriter(p) as w:
        pd.DataFrame([dict(CT, **{"Nº": 161}), dict(CT, **{"Nº": None})]).to_excel(
            w, sheet_name="Oportunidades", index=False)
    a, b = read_ct(p, 5.0)
    assert (a.numero, b.numero) == ("161", "")


# ── MYP ──────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name,num", [("Umbreon V (TG22/TG30)", "TG22"), ("Mewtwo VSTAR (GG44/GG70)", "GG44"),
                                      ("Umbreon ex (161/131)", "161"), ("Pikachu (Promo)", "")])
def test_myp_gallery_number_is_read(name, num):
    d = myp_row_to_deal(dict(MYP, **{"Card Name": name}), 5.0)
    assert d.numero == num
    assert ("(" in d.carta) == (num == "")


def test_myp_finish_only_counts_when_verified():
    assert myp_row_to_deal(MYP, 5.0).variant == "Holofoil"
    assert myp_row_to_deal(dict(MYP, **{"Match Status": "REVIEW"}), 5.0).variant == ""


def test_myp_exit2_without_file_is_failure(tmp_path, monkeypatch):
    monkeypatch.setitem(run_integrated.REPOS, "myp", tmp_path)
    monkeypatch.setattr(run_integrated, "LOG_DIR", tmp_path)
    monkeypatch.setattr(run_integrated, "_run_step", lambda *a, **k: ("parcial", "exit 2", 1.0))
    status, detail, _, out = run_integrated.scan_myp(resolve_scope("PRE"), "t", 5)
    assert status == "falhou" and out is None and "sem saída" in detail


# ── Liga ─────────────────────────────────────────────────────────────────────
def test_liga_number_and_match_score_are_used():
    d = liga_row_to_deal(LIGA, 5.0)
    assert d.numero == "161"
    assert not any("match aproximado" in r for r in d.review_reasons)
    d = liga_row_to_deal(dict(LIGA, match_score=0.8), 5.0)
    assert any("match aproximado" in r for r in d.review_reasons)


def test_every_liga_code_is_accepted_by_the_liga_collector():
    """Código fora do catálogo da Liga derruba a coleta do escopo INTEIRO."""
    f = REPOS["liga"] / "src" / "collectors" / "set_catalog.py"
    if not f.exists():
        pytest.skip("repo da Liga ausente ou anterior a 22/12/2026")
    import re
    found = re.findall(r'_(?:live|official)\((None|"[^"]+"), "([^"]+)"', f.read_text(encoding="utf-8"))
    names = {(name if code == "None" else code.strip('"')): name for code, name in found}
    for e in entries():
        if e.liga:
            assert names.get(e.liga) == e.name, e.canonical


def test_group2_swsh_covered_by_liga_and_comc():
    codes, skipped = to_liga_codes(resolve_scope("group2"))
    assert {"SIT", "CRZ", "LOR", "ASR", "BRS", "FST", "EVS", "BLK", "WHT"} <= set(codes)
    assert skipped == []
    groups, skipped = to_comc(resolve_scope("group2"))
    assert skipped == ["BLK", "WHT"]
    assert "Silver Tempest" in groups[0][1] and "Silver Tempest Trainer Gallery" in groups[0][1]


def test_comc_names_exist_in_the_comc_catalog():
    f = REPOS["comc"] / "comc_scanner" / "comc_set_slugs.json"
    if not f.exists():
        pytest.skip("scanner-comc não está neste ambiente")
    import json
    import re
    norm = lambda s: re.sub(r"[^a-z0-9]+", " ", re.sub(r"^[a-z0-9]{2,6}:\s*", "", s.lower())).strip()
    known = {norm(k) for k, v in json.loads(f.read_text(encoding="utf-8")).items()
             if isinstance(v, dict) and v.get("slug")
             and (v.get("validated") or v.get("provisional"))}   # mesma regra do is_scannable do COMC
    from set_registry import entries
    for e in entries():
        if e.comc and e.era == "SWSH":
            for name in e.comc[1:]:
                assert norm(name) in known, name


# ── comparação entre lojas ───────────────────────────────────────────────────
@pytest.mark.parametrize("name,canon", [
    ("SV08: Surging Sparks", "SSP"), ("SV: Scarlet & Violet 151", "MEW"),
    ("SWSH12: Silver Tempest Trainer Gallery", "SIT"), ("SWSH: Crown Zenith: Galarian Gallery", "CRZ"),
    ("SV01: Scarlet & Violet Base Set", None), ("SWSH: Sword & Shield Promo Cards", None)])
def test_comc_tcgplayer_set_name_resolves(name, canon):
    assert canonical_set_of(Deal(fonte="COMC", carta="x", set_name=name)) == canon


def test_same_card_in_four_stores_shares_one_row_and_names_the_cheapest():
    deals = [ct_row_to_deal(CT, 5.0), comc_row_to_deal(dict(COMC, comc_price=19.0), 5.0),
             myp_row_to_deal(MYP, 5.0)]
    [card] = group_cross_source(deals)
    assert card.sources == ["MYP", "CardTrader", "COMC"]
    assert card.cheapest_source == "COMC" and not card.validar, card.motivo
    [card] = group_cross_source(deals + [liga_row_to_deal(LIGA, 5.0)])
    assert "Liga" in card.sources and card.number == "161"


# ── 2ª parte da revisão: pasta, câmbio, limites e avisos das fontes ──────────
import json  # noqa: E402
import normalize  # noqa: E402


def _mkrepos(base, *names):
    for n in names:
        (base / n).mkdir(parents=True)


def test_each_source_is_found_where_it_really_is(tmp_path, monkeypatch):
    """Repos em ~/tcg com ~ existindo: antes escolhia ~ (vazio) e TODA fonte falhava."""
    monkeypatch.delenv("SCANNERS_BASE", raising=False)
    monkeypatch.setattr(normalize.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(normalize, "__file__", str(tmp_path / "outro" / "integrated-scanner" / "normalize.py"))
    _mkrepos(tmp_path / "tcg", "card-trader-scanner", "liga-pokemon-scanner")
    find = lambda src: normalize._resolve_repo(*normalize._REPO_NAMES[src])
    assert find("ct") == tmp_path / "tcg" / "card-trader-scanner"
    assert find("liga") == tmp_path / "tcg" / "liga-pokemon-scanner"
    _mkrepos(tmp_path / "outro", "card-trader-scanner")   # um clone ao lado não esconde os outros
    assert find("ct") == tmp_path / "outro" / "card-trader-scanner"
    assert find("liga") == tmp_path / "tcg" / "liga-pokemon-scanner"
    assert find("myp") == tmp_path / "outro" / "myp-arbitrage-scanner"   # nenhuma: caminho esperado
    monkeypatch.setenv("SCANNERS_BASE", str(tmp_path / "x"))
    assert find("ct") == tmp_path / "x" / "card-trader-scanner"


@pytest.mark.parametrize("label,date,ok", [
    ("dado de", "2026-12-20 17:05", True), ("dado de", "2026-12-15", True),
    ("dado de", "2026-12-14", False), ("dado de", "2026-12-25", False),
    ("dado de", "", False), ("buscado em", "2026-12-22 10:00", False)])
def test_ct_old_or_undated_reference_is_never_clean(label, date, ok):
    d = ct_row_to_deal(dict(CT, **{"Rótulo Data Ref.": label, "Data Ref.": date,
                                   "Scanned At": "2026-12-22 11:00"}), 5.0)
    assert (bucket_for(d) == LIMPO) is ok, d.review_reasons


def test_special_printing_is_not_called_the_cheapest_copy_of_the_base_card():
    [card] = group_cross_source([
        ct_row_to_deal(dict(CT, **{"Card Name": "Aerodactyl", "Nº": "1"}), 5.0),
        comc_row_to_deal(dict(COMC, card="Aerodactyl (Prerelease)", number="1/62"), 5.0)])
    assert card.validar and "impressão especial" in card.motivo


def test_art_description_does_not_ask_for_validation():
    [card] = group_cross_source([
        ct_row_to_deal(dict(CT, **{"Card Name": "Rayquaza VMAX", "Nº": "218"}), 5.0),
        comc_row_to_deal(dict(COMC, card="Rayquaza VMAX (Alternate Art Secret)", number="218/203"), 5.0)])
    assert not card.validar, card.motivo


def test_myp_cheaper_offer_in_other_finish_is_told():
    d = myp_row_to_deal(dict(MYP, **{"Match Reason": "há oferta mais barata em OUTRO acabamento"}), 5.0)
    assert bucket_for(d) == LIMPO and any("OUTRO acabamento" in n for n in d.notas)


def test_liga_collection_limit_grows_with_the_scope():
    assert run_integrated.source_timeout("liga-collect", resolve_scope("PRE")) == run_integrated.LIGA_COLLECT_TIMEOUT
    assert run_integrated.source_timeout("liga-collect", resolve_scope("group2")) == 14 * 15 * 60


def test_ct_heuristic_score_is_read_from_its_current_column():
    row = dict(CT, **{"Score heurístico (raridade+idade+preço, 0-100)": 72, "Valorização — Notas": "set jovem"})
    assert ct_row_to_deal(row, 5.0).valorizacao == 72                       # era 0 (lia a coluna de notas)
    assert ct_row_to_deal(dict(CT, **{"Valorização — Notas": "x"}), 5.0).valorizacao is None


def test_ct_seller_description_alert_needs_validation():
    d = ct_row_to_deal(dict(CT, **{"Alerta Descrição": "LP"}), 5.0)
    assert bucket_for(d) == VALIDAR and any("LP" in r for r in d.review_reasons)
    assert bucket_for(ct_row_to_deal(dict(CT, **{"Alerta Descrição": float("nan")}), 5.0)) == LIMPO


def test_ct_version_alert_and_other_listing_need_validation():
    d = ct_row_to_deal(dict(CT, **{"Alerta Versão": "impressão Staff só na oferta"}), 5.0)
    assert bucket_for(d) == VALIDAR and any("Staff" in r for r in d.review_reasons)
    d = ct_row_to_deal(dict(CT, **{"Validation Status": "OUTRO_ANUNCIO"}), 5.0)
    assert bucket_for(d) == VALIDAR and any("outro anúncio" in r for r in d.review_reasons)


def test_every_ct_code_has_a_price_reference_in_the_ct_scanner():
    src = REPOS["ct"] / "cardtrader_scanner.py"
    if not src.exists():
        pytest.skip("repo do CT ausente")
    text = src.read_text(encoding="utf-8")
    block = text.split("CT_SET_TO_TCGCSV_GROUP_IDS", 1)[1].split("\n}", 1)[0]
    missing = [c for c in to_ct_sets(entries())[0] if f'"{c}":' not in block]
    assert missing == []


def test_ct_validates_every_candidate(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setitem(run_integrated.REPOS, "ct", tmp_path)
    monkeypatch.setattr(run_integrated, "_run_step", lambda n, cmd, *a, **k: (calls.append(cmd) or ("falhou", "", 0)))
    run_integrated.scan_ct(resolve_scope("PRE"), "t", 60)
    assert "--validate-top" not in calls[0]


def _liga_repo(tmp_path, monkeypatch, notes=None):
    monkeypatch.setitem(run_integrated.REPOS, "liga", tmp_path)
    monkeypatch.setattr(run_integrated, "LOG_DIR", tmp_path)
    monkeypatch.setattr(run_integrated, "OUT_DIR", tmp_path)
    envs = []

    def step(name, cmd, repo, t, log, env_extra=None, **k):
        if name == "liga-collect":
            (tmp_path / "data").mkdir()
            (tmp_path / "data" / "liga_offers.csv").write_text("card_name,set_name\n", encoding="utf-8")
            if notes is not None:
                (tmp_path / "data" / "liga_offers.csv.status.json").write_text(
                    json.dumps({"notes": notes}), encoding="utf-8")
        else:
            envs.append(env_extra)
            (tmp_path / "reports").mkdir()
            (tmp_path / "reports" / "report_1.json").write_text("[]", encoding="utf-8")
        return "ok", "", 1.0
    monkeypatch.setattr(run_integrated, "_run_step", step)
    return envs


def test_liga_gets_todays_exchange_rate_not_the_fixed_one(tmp_path, monkeypatch):
    envs = _liga_repo(tmp_path, monkeypatch)
    status, _, _, out = run_integrated.scan_liga(resolve_scope("PRE"), "t", 60, collect=True, fx=5.8123)
    assert envs[0]["LIGA_USD_BRL_RATE"] == "5.8123" and status == "ok" and out


def test_liga_without_rate_asks_for_the_live_one(tmp_path, monkeypatch):
    envs = _liga_repo(tmp_path, monkeypatch)
    run_integrated.scan_liga(resolve_scope("PRE"), "t", 60, collect=True)
    assert envs[0]["LIGA_USD_BRL_RATE"] == "auto"


def test_liga_unread_cards_make_the_run_partial_but_keep_the_rows(tmp_path, monkeypatch):
    _liga_repo(tmp_path, monkeypatch, notes=["3 carta(s) da Liga NÃO foram lidas"])
    status, detail, _, out = run_integrated.scan_liga(resolve_scope("PRE"), "t", 60, collect=True, fx=5.5)
    assert status == "parcial" and "3 carta(s)" in detail and out


def test_liga_fixed_rate_row_needs_validation():
    fixed = dict(LIGA, exchange_rate=5.20)
    assert any("câmbio fixo" in r for r in liga_row_to_deal(fixed, 5.8).review_reasons)
    assert not any("câmbio fixo" in r for r in liga_row_to_deal(fixed, 5.20).review_reasons)


def test_liga_blocked_collection_is_failure_not_partial(tmp_path, monkeypatch):
    monkeypatch.setitem(run_integrated.REPOS, "liga", tmp_path)
    monkeypatch.setattr(run_integrated, "_run_step", lambda *a, **k: ("parcial", "exit 2", 1.0))
    status, _, _, out = run_integrated.scan_liga(resolve_scope("PRE"), "t", 60, collect=True)
    assert status == "falhou (coleta)" and out is None


def test_liga_without_covered_set_is_out_of_scope():
    no_liga = [SetEntry("XXX", "Fora da Liga", "ME", None, None, None, None)]
    assert run_integrated.collect_liga(no_liga, "t")[0] == "pulado (escopo)"


def test_myp_exit0_with_gaps_is_partial_with_the_reason(tmp_path, monkeypatch):
    monkeypatch.setitem(run_integrated.REPOS, "myp", tmp_path)
    monkeypatch.setattr(run_integrated, "LOG_DIR", tmp_path)

    def step(name, cmd, *a, **k):
        out = Path(cmd[cmd.index("-o") + 1])
        out.parent.mkdir()
        out.write_bytes(b"x")
        Path(str(out) + ".status.json").write_text(
            json.dumps({"status": "incomplete", "reason": "edições não achadas: Twilight"}), encoding="utf-8")
        return "ok", "", 1.0
    monkeypatch.setattr(run_integrated, "_run_step", step)
    status, detail, _, out = run_integrated.scan_myp(resolve_scope("TWM"), "t", 60)
    assert status == "parcial" and "Twilight" in detail and out


def _comc_repo(tmp_path, monkeypatch, per_era):
    """per_era: {era: (status do passo, funil, cobertura, linhas CSV)}"""
    monkeypatch.setitem(run_integrated.REPOS, "comc", tmp_path)
    monkeypatch.setattr(run_integrated, "LOG_DIR", tmp_path)
    (tmp_path / "results").mkdir()
    seen = []

    def step(name, cmd, *a, **k):
        era = name.removeprefix("comc-")
        seen.append((era, cmd))
        status, funnel, coverage, csv = per_era[era]
        if csv is not None:
            (tmp_path / "results" / f"comc_deals_{era}_latest.csv").write_text(csv, encoding="utf-8")
            (tmp_path / "results" / f"comc_deals_{era}_latest.json").write_text(json.dumps(
                {"count": len(csv.splitlines()), "funnel": funnel, "coverage": {era: coverage}}), encoding="utf-8")
        return status, "exit 2" if status != "ok" else "", 1.0
    monkeypatch.setattr(run_integrated, "_run_step", step)
    return seen


def test_file_time_a_tick_before_the_step_is_still_fresh(tmp_path):
    """Windows grava a hora do arquivo em passos de ~16 ms; sobra de run antigo segue recusada."""
    import os
    f = tmp_path / "x.json"
    f.write_text("{}", encoding="utf-8")
    os.utime(f, (1000.0, 1000.0))
    assert run_integrated._fresh(f, 1000.016) == f
    assert run_integrated._fresh(f, 1001.0) is None


def test_comc_skipped_set_is_not_ok(tmp_path, monkeypatch):
    _comc_repo(tmp_path, monkeypatch, {"recent": ("ok", {"sets_wrong_path": 1}, {}, "")})
    status, detail, *_ = run_integrated.scan_comc(resolve_scope("SIT"), "t", 600)
    assert status == "parcial" and "caminho errado" in detail       # era "ok (0 deals)"


def test_comc_set_without_path_is_named(tmp_path, monkeypatch):
    _comc_repo(tmp_path, monkeypatch, {"recent": ("ok", {}, {"without_validated_path": ["SWSH12: Silver Tempest"]}, "a\n1\n")})
    status, detail, _, outs = run_integrated.scan_comc(resolve_scope("SIT"), "t", 600)
    assert status == "parcial" and "Silver Tempest" in detail and len(outs) == 1


def test_comc_clean_zero_is_still_ok(tmp_path, monkeypatch):
    _comc_repo(tmp_path, monkeypatch, {"recent": ("ok", {"ok": 0}, {"without_validated_path": []}, "")})
    assert run_integrated.scan_comc(resolve_scope("PRE"), "t", 600)[0] == "ok (0 deals)"


def test_comc_full_reads_all_eras_and_one_failure_does_not_hide_the_others(tmp_path, monkeypatch):
    good = ("ok", {}, {"without_validated_path": ["x"]}, "a\n1\n")
    seen = _comc_repo(tmp_path, monkeypatch, {"recent": good, "middle": good, "vintage": ("falhou", {}, {}, None)})
    status, detail, _, outs = run_integrated.scan_comc(resolve_scope("full"), "t", 600)
    assert [e for e, _ in seen] == ["recent", "middle", "vintage"]
    assert status == "parcial" and "vintage" in detail and len(outs) == 2


def test_comc_stops_by_itself_before_our_limit():
    cmd = run_integrated._comc_cmd("recent", ["PRE"], 540)
    assert cmd[cmd.index("--max-run-seconds") + 1] == "540" and "--interval" in cmd


def test_partial_collection_does_not_demote_a_good_row_and_rejected_rows_are_not_counted(tmp_path, monkeypatch):
    stores = []
    csv = tmp_path / "c.csv"
    pd.DataFrame([COMC, dict(COMC, listing_type="PSA 9", condition="")]).to_csv(csv, index=False)
    monkeypatch.setattr(run_integrated, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(run_integrated, "fresh_fx", lambda: 5.0)
    monkeypatch.setattr(run_integrated, "save_store", lambda data, **k: stores.append(data))
    monkeypatch.setattr(run_integrated, "scan_comc", lambda *a: ("parcial", "1 set não lido", 1.0, [csv]))
    monkeypatch.setattr(sys, "argv", ["run", "--sets", "PRE", "--sources", "comc"])
    assert run_integrated.main() == 2
    [store] = stores
    assert [d["bucket"] for d in store["deals"]] == [LIMPO, REJEITADO]
    assert store["sources"][0]["deals_raw"] == 2 and store["sources"][0]["deals_kept"] == 1
