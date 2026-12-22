"""Normalização: lê o output de cada scanner e converte pro schema unificado.

Cada scanner emite um formato próprio (colunas, moeda e convenção de margem
diferentes). Este módulo traduz tudo pra UMA tabela com as mesmas colunas.

DECISÕES DE DESIGN (documentadas porque as fontes divergem):

1. MARGEM SOBRE A VENDA = (referência − compra) / referência, em PERCENT.
   "Referência" = preço de mercado no TCGPlayer; "compra" = preço na fonte.
   É a ÚNICA base do corte de 30% (decisão do dono: padronizar sobre a venda).
   ROI sobre a aquisição = (referência − compra) / compra é uma métrica
   SEPARADA (`roi_pct` / coluna "ROI aquisição %"), exibida à parte e NUNCA
   usada no corte: 30% de margem sobre a venda ≠ 30% de ROI (equivale a
   42,86% de ROI). As quatro fontes já cortam sobre a venda, mas em unidades
   diferentes (fração ou inteiro): aqui recomputamos sempre dos preços brutos.
   Os dois números são sempre DERIVADOS dos preços da linha (propriedades de
   `Deal`), nunca armazenados à parte — não há como divergirem do preço.
   Preço de compra ou referência ausente/zero → None ("sem referência"),
   nunca uma margem calculada com zero.

2. FX (câmbio USD→BRL) é EXPLÍCITO por linha (coluna FX):
     - CardTrader: implícito na própria linha (TCG BRL ÷ TCG USD)
     - Liga: coluna exchange_rate do report
     - MYP e COMC: FX global (flag --fx ou consulta nova). SEM câmbio não há
       cotação presumida: COMC fica sem preço em R$, marcado "câmbio ausente"

3. VALORIZAÇÃO (0-100): o CardTrader scanner v2.13 já emite o score; pra
   MYP/COMC/Liga replicamos AQUI a MESMA heurística (funções portadas de
   `card-trader-scanner/cardtrader_scanner.py` — crédito no bloco abaixo).
   É heurística de triagem SEM série histórica de preços; a nota de cada
   linha explica os componentes. Pokémon notório NÃO infla o score — vira
   flag explícito (coluna Notório) e nota.

4. NM-only é invariante das próprias fontes (cada scanner já filtra NM);
   aqui apenas registramos a condição quando a fonte informa.
"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from notorious import match_notorious

UNIFIED_COLUMNS = [
    "Fonte", "Carta", "Set", "Nº", "Raridade", "Chase Tier", "Notório",
    "Compra (R$)", "Compra (US$)", "FX", "Ref TCG (R$)", "Ref TCG (US$)",
    "Margem venda %", "ROI aquisição %", "Lucro (R$)", "Qtd",
    "Notas", "Link oferta", "Link TCG",
    "Variante", "Condição", "Idioma", "Fonte preço", "Status referência",
    "Validação", "Coletado em", "Revisão",
]


@dataclass
class Deal:
    fonte: str
    carta: str
    set_name: str = ""
    numero: str = ""
    raridade: str = ""
    chase_tier: str = ""
    notorio: str = ""            # "⭐ <nome>" ou ""
    compra_brl: float = 0.0
    compra_usd: float = 0.0
    fx: float = 0.0
    ref_brl: float = 0.0
    ref_usd: float = 0.0
    lucro_brl: float = 0.0
    qtd: Optional[int] = None    # None = fonte não informa
    valorizacao: Optional[int] = None
    notas: list[str] = field(default_factory=list)
    link_oferta: str = ""
    link_tcg: str = ""
    variant: str = ""
    condition: str = ""
    language: str = ""
    price_source: str = ""
    price_status: str = "unknown"  # real | fallback | unknown
    validation_status: str = ""
    scanned_at: str = ""
    review_reasons: list[str] = field(default_factory=list)
    data_issue: str = ""         # "" | "cambio_ausente" | "chaves_ausentes" (conta no status da fonte)

    @property
    def margem_venda_pct(self) -> Optional[float]:
        """Margem sobre a venda (percent) — a base do corte. None = sem preços."""
        return sale_margin_pct(self.ref_brl, self.compra_brl)

    @property
    def roi_aquisicao_pct(self) -> Optional[float]:
        """ROI sobre a aquisição (percent) — métrica separada, nunca no corte."""
        return roi_pct(self.ref_brl, self.compra_brl)

    def to_row(self) -> dict[str, Any]:
        margem, roi = self.margem_venda_pct, self.roi_aquisicao_pct
        return {
            "Fonte": self.fonte,
            "Carta": self.carta,
            "Set": self.set_name,
            "Nº": self.numero,
            "Raridade": self.raridade,
            "Chase Tier": self.chase_tier,
            "Notório": self.notorio,
            "Compra (R$)": round(self.compra_brl, 2),
            "Compra (US$)": round(self.compra_usd, 2),
            "FX": round(self.fx, 3) if self.fx else "",
            "Ref TCG (R$)": round(self.ref_brl, 2),
            "Ref TCG (US$)": round(self.ref_usd, 2),
            "Margem venda %": floor_pct(margem) if margem is not None else "",
            "ROI aquisição %": round(roi, 1) if roi is not None else "",
            "Lucro (R$)": round(self.lucro_brl, 2),
            "Qtd": self.qtd if self.qtd is not None else "—",
            "Notas": "; ".join(self.notas),
            "Link oferta": self.link_oferta,
            "Link TCG": self.link_tcg,
            "Variante": self.variant,
            "Condição": self.condition,
            "Idioma": self.language,
            "Fonte preço": self.price_source,
            "Status referência": self.price_status,
            "Validação": self.validation_status,
            "Coletado em": self.scanned_at,
            "Revisão": "; ".join(self.review_reasons),
        }


def _num(value: Any, default: float = 0.0) -> float:
    """Converte célula pra float, tolerando NaN/None/string."""
    if value is None:
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(f):
        return default
    return f


def _clean_str(value: Any) -> str:
    """Célula → str, com NaN do pandas (célula vazia) virando ""."""
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    s = str(value).strip()
    return "" if s.lower() == "nan" else s


def _clean_number(value: Any) -> str:
    """Número de coleção → str. Coluna só com números e alguma célula vazia chega do
    pandas como float: 161.0 é a carta "161" (nunca "161.0", que viraria "1610")."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return _clean_str(value)


def _valid_prices(ref_brl: float, compra_brl: float) -> bool:
    return all(isinstance(v, (int, float)) and math.isfinite(v) and v > 0
               for v in (ref_brl, compra_brl))


def sale_margin_pct(ref_brl: float, compra_brl: float) -> Optional[float]:
    """Margem sobre a VENDA: (referência − compra)/referência ×100. Zero taxas.

    ÚNICA função de margem do ecossistema integrado; é ela que alimenta o corte
    de 30%. None quando falta preço (nunca devolve margem calculada com zero)."""
    if not _valid_prices(ref_brl, compra_brl):
        return None
    # round(…, 9): tira ruído de float (ref 1.9/compra 1.33 dava 29.999999999999993)
    return round((ref_brl - compra_brl) / ref_brl * 100.0, 9)


def floor_pct(value: float, decimals: int = 1) -> float:
    """Arredonda para BAIXO (exibição): 29,96% nunca vira 30,0%, que contradiria o corte.
    O round(…, 9) antes só tira ruído de float (40.0 calculado como 39.99999999)."""
    scale = 10 ** decimals
    return math.floor(round(value, 9) * scale) / scale


def roi_pct(ref_brl: float, compra_brl: float) -> Optional[float]:
    """ROI sobre a AQUISIÇÃO: (referência − compra)/compra ×100. Só informativo:
    nunca entra no corte nem substitui a margem sobre a venda."""
    if not _valid_prices(ref_brl, compra_brl):
        return None
    return (ref_brl - compra_brl) / compra_brl * 100.0


def _flag_notorious(deal: Deal) -> None:
    hit = match_notorious(deal.carta)
    if hit:
        deal.notorio = f"⭐ {hit}"
        deal.notas.append("⭐ Pokémon notório (ícone de demanda histórica)")


# ══════════════════════════════════════════════════════════════════════
# VALORIZAÇÃO — heurística PORTADA de card-trader-scanner v2.13
# (cardtrader_scanner.py: CHASE_TIER_PATTERNS, classify_chase_tier,
#  _valorization_age_component, compute_valorization). Mesmos pesos e notas,
# pra que o score de MYP/COMC/Liga seja comparável ao que o CT já emite.
# Honestidade: SEM série histórica de preços — é triagem, não previsão.
# ══════════════════════════════════════════════════════════════════════
CHASE_TIER_PATTERNS = {
    "TOP": [
        "special illustration rare", "sir", "illustration rare",
        "special art rare", "sar", "hyper rare", "ultra hyper rare",
        "secret rare", "rara secreta",
    ],
    "MID": [
        "full art", "alt art", "alternate art", "alternative art",
        "rainbow rare", "gold rare", "trainer gallery", "double rare",
        "rara hiper", "ultra rare",
    ],
    "MODEST": [
        "holo rare", "reverse holo", "reverse foil", "promo",
        "rare holo",
    ],
    "BULK": [
        "common", "comum", "uncommon", "incomum",
    ],
}


def classify_chase_tier(rarity: Optional[str]) -> str:
    """Portado do CT scanner: TOP/MID/MODEST/BULK a partir da raridade."""
    if not rarity:
        return ""
    r = str(rarity).lower().strip()
    for tier, patterns in CHASE_TIER_PATTERNS.items():
        if any(p in r for p in patterns):
            return tier
    return "MODEST"  # raridade presente mas não mapeada → conservador


def _valorization_age_component(set_release_date: Optional[str],
                                now: Optional[datetime] = None) -> tuple[int, str]:
    """Portado do CT scanner: componente de maturidade do set (0-35)."""
    if not set_release_date:
        return 10, "idade do set desconhecida (sem data na fonte)"
    now = now or datetime.now()
    parsed = None
    for fmt in ("%Y/%m/%d", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(set_release_date, fmt)
            break
        except (ValueError, TypeError):
            continue
    if parsed is None:
        return 10, "idade do set desconhecida (data ilegível)"
    age_years = (now - parsed).days / 365.25
    if age_years < 0.5:
        return 12, f"set recém-lançado (~{age_years:.1f} anos) — preço ainda instável"
    if age_years < 1.5:
        return 22, f"set jovem (~{age_years:.1f} anos) — saindo do dip pós-lançamento"
    if age_years <= 4.0:
        return 35, f"set maduro (~{age_years:.1f} anos) — janela clássica de valorização"
    if age_years <= 6.0:
        return 24, f"set antigo (~{age_years:.1f} anos) — fora de circulação, demanda residual"
    return 16, f"set muito antigo (~{age_years:.1f} anos) — vintage, líquido só em chase"


def compute_valorization(rarity: Optional[str],
                         set_release_date: Optional[str],
                         tcg_market_usd: float,
                         now: Optional[datetime] = None) -> tuple[int, str]:
    """Portado do CT scanner v2.13: score 0-100 + nota explicativa."""
    tier = classify_chase_tier(rarity)
    rarity_pts = {"TOP": 45, "MID": 30, "MODEST": 12, "BULK": 0}.get(tier, 8)
    rarity_note = {
        "TOP": "raridade top (chase forte)",
        "MID": "raridade média-alta (alt/ultra/rainbow)",
        "MODEST": "raridade modesta (holo/promo)",
        "BULK": "bulk (common/uncommon — baixo potencial)",
    }.get(tier, "raridade desconhecida")
    age_pts, age_note = _valorization_age_component(set_release_date, now=now)
    if tcg_market_usd < 15:
        price_pts, price_note = 4, "preço-âncora baixo (<$15)"
    elif tcg_market_usd < 40:
        price_pts, price_note = 10, "preço-âncora médio ($15-40)"
    elif tcg_market_usd < 100:
        price_pts, price_note = 16, "preço-âncora alto ($40-100)"
    else:
        price_pts, price_note = 20, "preço-âncora premium (>$100)"
    score = rarity_pts + age_pts + price_pts
    note = f"{rarity_note}; {age_note}; {price_note} (heurística — sem série histórica)"
    return score, note


# ══════════════════════════════════════════════════════════════════════
# CONTRATOS DE ENTRADA — arquivo identificado pelo CONTEÚDO, nunca pelo nome.
# Cada fonte tem colunas/chaves obrigatórias; arquivo que não as tem é REJEITADO
# com mensagem clara (SourceFormatError) e nunca vira dado. Antes, um relatório
# processado do postprocess era lido como scan cru: `_col("TCG Market (BRL)")`
# devolvia vazio, a referência virava 0 e saíam linhas sem sentido, em silêncio.
# ══════════════════════════════════════════════════════════════════════

class SourceFormatError(ValueError):
    """Arquivo de entrada não cumpre o contrato da fonte (nunca vira dado)."""


CT_RAW_REQUIRED = ("Card Name", "Set", "Scan R$ (raw)", "TCG Market (BRL)",
                   "TCG Market (USD)", "Link CardTrader")
CT_RAW_SHEET = "Oportunidades"
MYP_REQUIRED = ("Card Name", "Edition", "MYP EN NM (R$)", "TCG Player (R$)", "URL")
MYP_SHEET = "All EN Cards"
COMC_REQUIRED = ("card", "set", "comc_price", "tcg_reference", "comc_url")
LIGA_REQUIRED = ("card_name", "set_name", "price_liga_brl", "price_tcg_brl", "liga_url")

# Colunas que só o RELATÓRIO PROCESSADO do postprocess do CT tem (diagnóstico).
# "Preço CT (R$)" é o nome antigo; o relatório atual diz "Preço CT validado (R$)" e
# "Preço usado na conta (R$)". Qualquer um + "TCG (R$)" = processado.
_CT_PROCESSED_MARKERS = ("Preço CT (R$)", "Preço CT validado (R$)", "Preço usado na conta (R$)")
_CT_PROCESSED_TCG = "TCG (R$)"


def _missing_columns(columns, required) -> list[str]:
    have = {str(c).strip().casefold() for c in columns}
    return [c for c in required if c.casefold() not in have]


def _find_sheet(path: Path, required, label: str, preferred: str = "") -> str:
    """Nome da primeira aba (preferida primeiro) com TODAS as colunas obrigatórias.
    Nenhuma → SourceFormatError dizendo o que faltou em cada aba."""
    import pandas as pd
    try:
        book = pd.ExcelFile(path)
    except Exception as exc:  # noqa: BLE001 — arquivo ilegível também é rejeição visível
        raise SourceFormatError(f"{Path(path).name}: não foi possível abrir como XLSX "
                                f"({type(exc).__name__}: {exc})") from exc
    with book:
        names = list(book.sheet_names)
        order = ([preferred] if preferred in names else []) + [n for n in names if n != preferred]
        report, seen_columns = [], set()
        for name in order:
            cols = list(pd.read_excel(book, sheet_name=name, nrows=0).columns)
            seen_columns.update(str(c) for c in cols)
            missing = _missing_columns(cols, required)
            if not missing:
                return name
            report.append(f"aba '{name}': faltam " + ", ".join(f"'{m}'" for m in missing))
    hint = ""
    if _CT_PROCESSED_TCG in seen_columns and any(m in seen_columns for m in _CT_PROCESSED_MARKERS):
        hint = (" Parece um relatório processado do postprocess (relatório, não scan cru): "
                "não é lido como scan.")
    raise SourceFormatError(
        f"{Path(path).name}: não é um {label} (nenhuma aba tem as colunas obrigatórias). "
        + "; ".join(report) + "." + hint)


def _require_keys(rows: list[dict], required, label: str, name: str) -> None:
    keys = {k for r in rows if isinstance(r, dict) for k in r}
    missing = [k for k in required if k not in keys]
    if missing:
        raise SourceFormatError(f"{name}: não é um {label}: nenhuma linha tem as chaves "
                                + ", ".join(f"'{m}'" for m in missing) + ".")


def _flag_missing_prices(deal: "Deal") -> None:
    """Preço ausente/zero nunca vira margem: a linha fica explicitamente marcada."""
    if deal.data_issue == "cambio_ausente":   # motivo já registrado: o problema é o câmbio
        return
    if deal.ref_brl <= 0:
        deal.review_reasons.append("sem referência de preço — margem não calculada")
    if deal.compra_brl <= 0:
        deal.review_reasons.append("sem preço de compra — margem não calculada")


# ══════════════════════════════════════════════════════════════════════
# ROW MAPPERS — um por fonte. Recebem a linha como dict (testável sem xlsx).
# ══════════════════════════════════════════════════════════════════════

def _col(row: dict[str, Any], *candidates: str) -> Any:
    """Acha a primeira coluna cujo nome contém o trecho pedido (tolerante a
    acento/mojibake — outputs antigos podem ter encoding variado)."""
    for cand in candidates:
        if cand in row:
            return row[cand]
    low = {str(k).lower(): v for k, v in row.items()}
    for cand in candidates:
        c = cand.lower()
        for k, v in low.items():
            if c in k:
                return v
    return None


CT_MAX_REF_AGE_DAYS = 7   # mesmo limite do CT (--max-ref-age-days; provisório, é do dono)


def _ct_ref_age_issue(row: dict[str, Any]) -> str:
    """Mesmo crivo de idade do postprocess do CT ('' = referência em dia). Só vale a data
    do DADO; "buscado em" é a hora da busca e não diz a idade. Coluna ausente = XLSX antigo."""
    if "Rótulo Data Ref." not in row:
        return ""
    def day(value: Any) -> Optional[datetime]:
        try:
            return datetime.strptime(_clean_str(value)[:10], "%Y-%m-%d")
        except ValueError:
            return None
    data = day(row.get("Data Ref.")) if _clean_str(row["Rótulo Data Ref."]) == "dado de" else None
    age = ((day(row.get("Scanned At")) or datetime.now()) - data).days if data else -1
    if age < 0:
        return "idade da referência desconhecida (o CT não informou a data do dado)"
    return f"referência desatualizada ({age} dias)" if age > CT_MAX_REF_AGE_DAYS else ""


def ct_row_to_deal(row: dict[str, Any], fx_global: float) -> Deal:
    """CardTrader chase_*.xlsx (33 colunas, v2.13). Margens da fonte vêm em
    FRAÇÃO e base=revenda; aqui recomputamos dos preços brutos."""
    ref_brl = _num(_col(row, "TCG Market (BRL)"))
    ref_usd = _num(_col(row, "TCG Market (USD)"))
    live = _num(_col(row, "LIVE R$ (real)"))
    compra_brl = live if live > 0 else _num(_col(row, "Scan R$ (raw)"))
    fx = ref_brl / ref_usd if ref_usd > 0 else fx_global
    deal = Deal(
        fonte="CardTrader",
        carta=_clean_str(_col(row, "Card Name")),
        set_name=_clean_str(_col(row, "Set")),
        numero=_clean_number(_col(row, "Nº", "N°")),
        raridade=_clean_str(_col(row, "Rarity")),
        chase_tier=_clean_str(_col(row, "Chase Tier")),
        compra_brl=compra_brl,
        compra_usd=compra_brl / fx if fx else 0.0,
        fx=fx,
        ref_brl=ref_brl,
        ref_usd=ref_usd,
        lucro_brl=ref_brl - compra_brl,
        qtd=int(_num(_col(row, "Qtd"), 0)) or None,
        link_oferta=_clean_str(_col(row, "Link CardTrader")),
        link_tcg=_clean_str(_col(row, "Link TCG")),
    )
    # Nome atual da coluna primeiro. Sem ela, a busca por trecho pegaria a coluna de NOTAS
    # ("Valorização — Notas", texto) e gravaria 0 para toda carta.
    val = next((row[c] for c in ("Score heurístico (raridade+idade+preço, 0-100)",
                                 "Valorização (0-100)") if c in row), None)
    if val is not None and not (isinstance(val, float) and math.isnan(val)):
        deal.valorizacao = int(_num(val))
    val_notes = _col(row, "Valorização — Notas")
    if val_notes and str(val_notes) != "nan":
        deal.notas.append(str(val_notes))
    status = _col(row, "Validation Status")
    if status and str(status) != "nan":
        deal.notas.append(f"validação CT: {status}")
    deal.variant = _clean_str(row.get("Variant"))
    deal.condition = _clean_str(row.get("Condição"))
    deal.language = _clean_str(row.get("Idioma"))
    deal.price_source = _clean_str(row.get("Fonte Preço"))
    deal.price_status = "real" if deal.price_source in {"tcgcsv", "pokemontcg", "justtcg"} else "unknown"
    deal.validation_status = _clean_str(status)
    deal.scanned_at = _clean_str(row.get("Scanned At"))
    if _clean_str(row.get("Variante Baixa Confiança")).lower() in {"sim", "yes", "true", "1"}:
        deal.review_reasons.append("variante de baixa confiança na fonte")
    # Mesmos crivos do postprocess do CT: sem referência da MESMA edição/acabamento a
    # margem pode ser de outra versão da carta. Coluna ausente = XLSX antigo (nada muda).
    if "Ref Compatível" in row and _clean_str(row["Ref Compatível"]).lower() != "sim":
        motivo = _clean_str(row.get("Acabamento Inferido (motivo)"))
        deal.review_reasons.append(
            "referência de variante/edição não certificada pelo CT: "
            + (_clean_str(row["Ref Compatível"]) or "sem informação") + (f" ({motivo})" if motivo else ""))
    idade = _ct_ref_age_issue(row)
    if idade:
        deal.review_reasons.append(idade)
    alerta = _clean_str(row.get("Alerta Descrição"))
    if alerta:
        deal.review_reasons.append(f"a descrição do vendedor contradiz a oferta: {alerta}")
    versao = _clean_str(row.get("Alerta Versão"))
    if versao:
        deal.review_reasons.append(f"o preço pode ser de outra impressão da mesma carta: {versao}")
    menor = _clean_str(row.get("Alerta Menor Anúncio"))
    if menor:
        deal.review_reasons.append(f"preço a validar: {menor}")
    if re.match(r"(?:TG|GG)\d", deal.numero, re.IGNORECASE):
        deal.review_reasons.append("número TG/GG (gallery): o CT não aprova pela referência, validar")
    elif re.match(r"\d+[A-Za-z]", deal.numero):
        deal.review_reasons.append(f"número {deal.numero} com letra (promo/League): referência pode ser da versão comum")
    if deal.validation_status == "OUTRO_ANUNCIO":
        deal.review_reasons.append("o preço conferido é de outro anúncio do mesmo vendedor, bem abaixo do visto "
                                   "no scan: conferir se é a mesma carta")
    elif deal.validation_status not in {"VALIDATED_REAL", "VALIDATED_MARKUP"}:
        deal.review_reasons.append("oferta CT sem validação atual: " + (deal.validation_status or "não informada"))
    elif live <= 0:  # VALIDATED_* sem LIVE (ex.: API mudou): nunca presumir o raw como checkout
        deal.review_reasons.append("preço de checkout não validado (LIVE ausente)")
        deal.notas.append("margem sobre preço NÃO validado (Scan R$ raw, sem LIVE)")
    _flag_notorious(deal)
    _flag_missing_prices(deal)
    return deal


# Aceita também a numeração com letras: "(TG12/TG30)", "(GG44/GG70)", "(SV107/SV122)".
_MYP_NUMBER_RE = re.compile(r"\(([A-Za-z]{0,5}\d+[a-zA-Z]?)\s*/\s*[A-Za-z]{0,5}\d+\)\s*$")

# O catálogo do MYP concatena nome PT + nome EN da edição SEM separador
# ("Escarlate e Violeta: Máscaras do CrepúsculoSV06: Twilight Masquerade").
# Pra display unificado mantemos o lado EN (consistente com CT/COMC).
# Boundary conservador: só divide quando o lado direito começa com um
# prefixo de era EN conhecido — título EN-only ou vintage fica intacto.
# NÃO mexer no Edition cru do MYP (é load-bearing no filtro --editions e no
# mapa de setcodes de lá); isto é só cosmético da tabela unificada.
_MYP_EDITION_EN_BOUNDARY = re.compile(
    r"(?<=[a-záéíóúâêôãõàçü0-9!?.)])"
    r"(?=(?:SV\d|ME[\d:]|SM\d|SWSH\d|XY\d"
    r"|Scarlet & Violet|Sword & Shield|Sun & Moon|Mega Evolution|Pokémon GO))")

_TCG_SEARCH_BASE = "https://www.tcgplayer.com/search/pokemon/product?productLineName=pokemon&q="


def clean_myp_edition(title: str) -> str:
    """Lado EN do título de edição bilíngue concatenado do MYP (display)."""
    title = title or ""
    m = _MYP_EDITION_EN_BOUNDARY.search(title)
    return title[m.start():].strip() if m else title


def _myp_tcg_search_fallback(card_name: str) -> str:
    """URL de busca TCGplayer pelo nome (mesma lógica do tcg_search_url do
    MYP) — fallback pra XLSX antigo sem a coluna 'TCG URL' (pré-v5.11.2)."""
    from urllib.parse import quote_plus
    base = re.sub(r"\s*\([^)]*\)\s*$", "", card_name or "").strip()
    return _TCG_SEARCH_BASE + quote_plus(base) if base else ""


def myp_row_to_deal(row: dict[str, Any], fx_global: float) -> Deal:
    """MYP results/*.xlsx (15 colunas, v5.11). Preços já em BRL; 'Margin %'
    da fonte é FRAÇÃO sobre a venda — recomputamos mesmo assim (uniformidade).
    Atenção conhecida: raridade do MYP é pouco confiável (SIR/HR podem vir
    como 'Comum') — fica em nota."""
    name_raw = _clean_str(_col(row, "Card Name"))
    m = _MYP_NUMBER_RE.search(name_raw)
    numero = m.group(1) if m else ""
    carta = _MYP_NUMBER_RE.sub("", name_raw).strip()
    compra_brl = _num(_col(row, "MYP EN NM (R$)"))
    ref_brl = _num(_col(row, "TCG Player (R$)"))
    fx = fx_global
    rarity = _clean_str(_col(row, "Rarity"))
    # Honestidade (espelha MYP v5.16): o preço TCG do MYP pode ser REAL
    # (pokemontcg.io OU tcgcsv) ou FALLBACK (`.estat-tcg`, uma estimativa do
    # próprio MYP). O fallback às vezes mapeia a carta errada e infla o "preço
    # TCG" → margem ILUSÓRIA (ex.: Darumaka R$2867 vs R$60). Fonte canônica =
    # coluna "TCG Source"; XLSX antigo (pré-v5.14) infere por "TCG US$" (que só
    # o preço real preenche). Um fallback tem de ir FLAGADO, nunca silencioso.
    # MYP v5.15+ marca o source como "real (tcgcsv)" / "real (pokemontcg)" /
    # "fallback (.estat-tcg)" — logo real = qualquer string que NÃO seja fallback
    # (checar por "pokemontcg" sozinho perdia o tcgcsv real, bug corrigido).
    _tcg_src = str(_col(row, "TCG Source") or "").strip().lower()
    tcg_is_real = _tcg_src in {"real (tcgcsv)", "real (pokemontcg)", "real (pokemontcg.io)"} \
        if _tcg_src else _num(_col(row, "TCG US$")) > 0
    ref_usd = _num(_col(row, "TCG US$")) if tcg_is_real else 0.0
    if ref_usd > 0 and ref_brl > 0:
        fx = ref_brl / ref_usd  # preserve the source's actual conversion
    score, note = compute_valorization(rarity, None, ref_usd)
    deal = Deal(
        fonte="MYP",
        carta=carta,
        set_name=clean_myp_edition(_clean_str(_col(row, "Edition"))),
        numero=numero,
        raridade=rarity,
        chase_tier=classify_chase_tier(rarity),
        compra_brl=compra_brl,
        compra_usd=compra_brl / fx if fx else 0.0,
        fx=fx,
        ref_brl=ref_brl,
        ref_usd=ref_usd,
        lucro_brl=ref_brl - compra_brl,
        qtd=None,  # MYP não informa estoque da oferta mais barata
        valorizacao=score,
        link_oferta=_clean_str(row.get("URL")),
        # v5.11.2 do MYP exporta "TCG URL" (texto plano); XLSX antigo não
        # tem a coluna → fallback de busca por nome (sem duplicar setcodes).
        link_tcg=_clean_str(_col(row, "TCG URL")),
    )
    if not tcg_is_real:
        # Nota em PRIMEIRO lugar (insert(0)) — é a ressalva mais importante:
        # a margem desta linha vem de um preço ESTIMADO, pode ser ilusória.
        deal.notas.insert(0, "⚠️ MARGEM NÃO-CONFIÁVEL: preço TCG é FALLBACK "
                             "(`.estat-tcg`, estimativa do MYP — NÃO é o preço real "
                             "do TCGplayer); pode estar inflado → validar no Link TCG "
                             "ou re-rodar o MYP local (myp_enrich.py) antes de operar")
    deal.condition = "NM"  # source exports EN/NM only
    deal.language = "EN"
    deal.price_source = _tcg_src
    deal.price_status = "real" if tcg_is_real else "fallback"
    deal.scanned_at = _clean_str(row.get("Updated"))
    # Acabamento da referência usada na margem (MYP v5.20: "TCG Finish"). Só vale como
    # variante identificada quando o MYP marcou o casamento como VERIFIED.
    if _clean_str(row.get("Match Status")).upper() == "VERIFIED":
        deal.variant = _clean_str(row.get("TCG Finish"))
    if numero and re.search(r"\((\d+)\s*/\s*(\d+)\)", name_raw):
        n, total = map(int, re.search(r"\((\d+)\s*/\s*(\d+)\)", name_raw).groups())
        if n > total and rarity == "Comum":
            deal.review_reasons.append("supranumerário com raridade Comum — validar")
    # MYP v5.20 (pendencias#10): "Match Status" = REVIEW quando o join tcgcsv
    # não identificou UM produto/acabamento (variante Poké Ball/Master Ball sem
    # nome exato, acabamento da oferta sem subtype no produto, denominador
    # divergente). O preço é real, mas da versão mais barata (conservador) —
    # a variante precisa de conferência. XLSX antigo sem a coluna → nada muda.
    if _clean_str(_col(row, "Match Status")).upper() == "REVIEW":
        motivo = _clean_str(_col(row, "Match Reason"))
        deal.review_reasons.append(
            "variante TCG a validar" + (f": {motivo}" if motivo else ""))
    elif _clean_str(row.get("Match Reason")):   # ex.: "há oferta mais barata em OUTRO acabamento"
        deal.notas.append("MYP: " + _clean_str(row["Match Reason"]))
    deal.notas.append(note)
    deal.notas.append("raridade MYP pouco confiável (SIR/HR podem vir 'Comum')")
    sellers = _num(_col(row, "NM Sellers"))
    if sellers:
        deal.notas.append(f"{int(sellers)} sellers NM")
    for warn in ("⚠️ EN Trunc", "⚠️ TCG Suspect", "⚠️ Single Seller", "⚠️ COLLECTOR#"):
        v = _col(row, warn)
        if v is not None and str(v) not in ("", "nan", "NaN"):
            label = warn.replace("⚠️ ", "")
            value = str(v).replace("⚠️", "").strip()
            deal.notas.append(f"alerta {label}: {value}")
            deal.review_reasons.append(f"{label}: {value}")
    if _clean_str(row.get("⚠️ Possível Lixo")):
        deal.review_reasons.append("preço a validar: oferta abaixo da metade da referência")
    if _clean_str(row.get("⚠️ Ref Volátil")):
        low = _num(row.get("TCG Low US$"))
        deal.review_reasons.append("preço a validar: referência instável, o menor anúncio no TCGplayer "
                                   + (f"(US$ {low:.2f}) " if low else "") + "está a mais de 2× dela")
    _flag_notorious(deal)
    _flag_missing_prices(deal)
    return deal


# Crivos do relatório do próprio COMC (reporter.classify_row), que o CSV não traz prontos.
COMC_TRUST_CONFIDENCE = 0.90
COMC_EXTREME_DISCOUNT_PCT = 60


COMC_UNCHECKED = "sem comparação com vendas reais: a referência é só o preço do TCGplayer"


def _comc_plain(reasons: str) -> str:
    """Sinais de preço do COMC 0.6 em palavras comuns; o resto passa como veio."""
    for code, text in (("market÷médio", "a referência passa de 1,4× o preço médio dos anúncios"),
                       ("market÷menor-anúncio", "a referência passa de 2× o menor anúncio")):
        reasons = re.sub(re.escape(code) + r"\(([\d.,]+)\)", rf"preço a validar: {text} no TCGplayer (US$ \1)", reasons)
    return reasons


def _comc_price_notes(deal: Deal, row: dict[str, Any]) -> None:
    """Avisos do COMC 0.6 que não mudam o balde (coluna ausente = versão anterior)."""
    if _clean_str(row.get("raw_check")) in ("missing", "error"):
        deal.notas.append(COMC_UNCHECKED)
    low = _num(row.get("tcg_low"))
    if 0 < low <= deal.compra_usd:
        deal.notas.append(f"no TCGplayer já há anúncio por US$ {low:.2f}, de qualquer condição")


def _comc_quality(deal: Deal, row: dict[str, Any]) -> None:
    """Leva para o integrado o que o COMC já sabe da linha: tipo (solta NM / LP / slab),
    fonte da referência e motivos de MATCH_REVIEW."""
    kind = _clean_str(row.get("listing_type"))
    cond = deal.condition.lower().replace("near mint", "nm")
    if (kind and kind.lower().replace("near mint", "nm") != "raw nm") or (cond and cond != "nm"):
        deal.validation_status = "rejected"   # invariante NM: nunca vira deal nem "mais barata"
        deal.review_reasons.append(f"fora do padrão Near Mint: {kind or deal.condition}")
    if deal.price_source == "tcgplayer":
        field_used = _clean_str(row.get("price_field"))
        if field_used in ("", "market"):
            deal.price_status = "real"
        else:
            deal.review_reasons.append(f"TCGplayer sem preço market (usado: {field_used})")
    if _clean_str(row.get("status")) not in ("", "OK"):
        deal.review_reasons.append("COMC pede revisão: "
                                   + (_comc_plain(_clean_str(row.get("review_reasons"))) or _clean_str(row.get("status"))))
    conf = row.get("confidence")
    if conf is not None and _num(conf) < COMC_TRUST_CONFIDENCE:
        deal.review_reasons.append(f"casamento carta×referência com confiança {_num(conf):.2f}")
    margin = sale_margin_pct(deal.ref_usd, deal.compra_usd)
    if margin is not None and margin >= COMC_EXTREME_DISCOUNT_PCT:
        deal.review_reasons.append(f"desconto extremo (≥{COMC_EXTREME_DISCOUNT_PCT}%) — revisar")


def comc_row_to_deal(row: dict[str, Any], fx_global: float) -> Deal:
    """COMC results/comc_deals_*.csv (19 colunas). Preços em USD; margin_pct
    da fonte é PERCENT base=revenda — recomputamos (uniformidade)."""
    compra_usd = _num(_col(row, "comc_price"))
    ref_usd = _num(_col(row, "tcg_reference"))
    fx = fx_global
    no_fx = not (math.isfinite(fx) and fx > 0)
    # Sem câmbio NÃO se calcula (nem se presume): R$ fica 0 = "sem preço", USD preservado.
    compra_brl = 0.0 if no_fx else compra_usd * fx
    ref_brl = 0.0 if no_fx else ref_usd * fx
    rarity = _clean_str(_col(row, "rarity"))
    name_raw = _clean_str(row.get("card"))
    carta = re.sub(r"\s*-\s*[A-Za-z]{0,5}\d+[a-zA-Z]?/[A-Za-z]{0,5}\d+\s*$", "", name_raw).strip()
    score, note = compute_valorization(rarity, None, ref_usd)
    deal = Deal(
        fonte="COMC",
        carta=carta or name_raw,
        set_name=_clean_str(row.get("set")),
        numero=_clean_number(row.get("number")),
        raridade=rarity,
        chase_tier=classify_chase_tier(rarity),
        compra_brl=compra_brl,
        compra_usd=compra_usd,
        fx=fx,
        ref_brl=ref_brl,
        ref_usd=ref_usd,
        lucro_brl=ref_brl - compra_brl,
        data_issue="cambio_ausente" if no_fx else "",
        qtd=int(_num(_col(row, "quantity"), 0)) or None,
        valorizacao=score,
        link_oferta=_clean_str(_col(row, "comc_url")),
        # A referência clicável é a que sustenta o preço: LP/slab usam vendas (ref_url).
        link_tcg=(_clean_str(row.get("ref_url"))
                  if _clean_str(row.get("ref_source")).startswith("pricecharting") else "")
        or _clean_str(row.get("tcg_url")),
    )
    if no_fx:
        deal.review_reasons.append("câmbio ausente — USD→BRL não calculado (informe --fx); "
                                   "preço em R$ e margem indisponíveis")
    deal.notas.append(note)
    cond = _col(row, "condition")
    deal.condition = _clean_str(cond)
    deal.language = _clean_str(row.get("language"))
    deal.variant = _clean_str(row.get("sub_type")) or _clean_str(row.get("variant"))
    deal.price_source = _clean_str(row.get("ref_source"))
    deal.scanned_at = _clean_str(row.get("scanned_at"))
    _comc_quality(deal, row)
    _comc_price_notes(deal, row)
    if cond and str(cond) != "nan":
        deal.notas.append(f"condição {cond}")
    conf = _num(_col(row, "confidence"))
    if conf:
        deal.notas.append(f"match conf {conf:.2f}")
    _flag_notorious(deal)
    _flag_missing_prices(deal)
    return deal


# Câmbio que o scanner da Liga usa quando ninguém informa um (currency.DEFAULT_USD_BRL_RATE).
LIGA_FIXED_FX = 5.20


def liga_row_to_deal(row: dict[str, Any], fx_global: float) -> Deal:
    """Liga reports/report_*.json. margin_percent da fonte é PERCENT
    sobre a venda; exchange_rate explícito por linha. Sem raridade/Qtd.
    card_number e match_score existem desde o report com número na coluna Carta."""
    compra_brl = _num(_col(row, "price_liga_brl"))
    ref_brl = _num(_col(row, "price_tcg_brl"))
    ref_usd = _num(_col(row, "price_tcg_usd"))
    fx = _num(_col(row, "exchange_rate")) or fx_global
    score, note = compute_valorization(None, None, ref_usd)
    deal = Deal(
        fonte="Liga",
        carta=_clean_str(_col(row, "card_name")),
        set_name=_clean_str(_col(row, "set_name")),
        numero=_clean_number(row.get("card_number")),
        compra_brl=compra_brl,
        compra_usd=compra_brl / fx if fx else 0.0,
        fx=fx,
        ref_brl=ref_brl,
        ref_usd=ref_usd,
        lucro_brl=ref_brl - compra_brl,
        qtd=None,
        valorizacao=score,
        link_oferta=_clean_str(_col(row, "liga_url")),
        link_tcg=_clean_str(_col(row, "tcg_url")),
    )
    deal.notas.append(note)
    deal.notas.append("Liga sem raridade no output — score só por preço-âncora")
    # O coletor da Liga só grava oferta EN + NM (invariante de lá); o report não repete.
    deal.condition = _clean_str(row.get("condition")) or "NM"
    deal.language = _clean_str(row.get("language")) or "EN"
    deal.variant = _clean_str(row.get("variant"))
    deal.validation_status = _clean_str(row.get("status"))
    deal.price_source = _clean_str(row.get("price_source"))
    if deal.price_source in ("tcgcsv", "pokemontcg"):
        deal.price_status = "real"   # Liga de 22/12/2026 em diante: preço da versão da carta
        if deal.price_source == "pokemontcg":
            deal.variant = ""   # é a versão do PREÇO, não a do anúncio: não serve para casar entre lojas
            deal.notas.append("Liga usou a fonte reserva: preço da versão mais barata da carta")
    else:
        deal.review_reasons.append("Liga não informa a fonte nem o acabamento da referência")
    if _clean_str(row.get("finish")):
        deal.notas.append(f"versão anunciada na Liga: {_clean_str(row['finish'])}")
    score_match = row.get("match_score")
    if _clean_str(row.get("match_note")):
        deal.review_reasons.append(f"Liga pede conferência: {_clean_str(row['match_note'])}")
    elif score_match is not None and _num(score_match) < 1.0:
        # mesmo crivo do report da Liga: abaixo de 1.0 a referência pode ser de outra versão
        deal.review_reasons.append(f"match aproximado na Liga ({_num(score_match):.2f}): "
                                   "referência pode ser de outra versão da carta")
    if fx == LIGA_FIXED_FX and fx_global != LIGA_FIXED_FX:
        deal.review_reasons.append(f"câmbio fixo de R${fx:.2f} da Liga: não é a cotação do dia")
    _flag_notorious(deal)
    _flag_missing_prices(deal)
    return deal


# ══════════════════════════════════════════════════════════════════════
# FILE READERS — descobrem e leem o output mais recente de cada fonte.
# ══════════════════════════════════════════════════════════════════════

_REPO_NAMES = {
    "ct": ("card-trader-scanner",),
    "myp": ("myp-arbitrage-scanner",),
    "comc": ("scanner-comc",),
    "liga": ("liga-pokemon-scanner", "liga-cards-scanner"),   # nome local vs. nome no GitHub
}


def _search_bases() -> list[Path]:
    """Pastas onde procurar as fontes, em ordem: ao lado deste repo; `~/tcg` (pasta oficial
    do operador desde 2026-12-01, `C:\\Users\\mathe\\tcg`); `~` (layout antigo).
    `SCANNERS_BASE` (env) substitui todas."""
    env = os.environ.get("SCANNERS_BASE")
    if env:
        return [Path(env)]
    home, legacy = Path.home(), Path(r"C:\Users\mathe")
    return [Path(__file__).resolve().parent.parent, home / "tcg", legacy / "tcg", home, legacy]


def _resolve_repo(*names: str) -> Path:
    """Primeira pasta que existe, CADA fonte por si: uma só pasta base fazia sumir as outras
    três (bastava `C:\\Users\\mathe` existir, mesmo sem scanner nenhum dentro). Nenhuma →
    o caminho esperado, para o erro dizer onde deveria estar.

    `names` aceita aliases porque o nome local do repo pode divergir do nome no
    GitHub (ex.: Liga = `liga-pokemon-scanner` local vs `liga-cards-scanner` clone)."""
    bases = _search_bases()
    return next((b / n for b in bases for n in names if (b / n).is_dir()), bases[0] / names[0])


REPOS = {src: _resolve_repo(*names) for src, names in _REPO_NAMES.items()}
COMC_ERAS = ("recent", "middle", "vintage")   # eras do scanner-comc (config.VALID_ERAS)


@dataclass
class Located:
    """Arquivo escolhido por conteúdo + avisos sobre arquivos mais novos REJEITADOS
    (nunca pulados em silêncio). `sheet` é a aba validada pelo contrato."""
    path: Optional[Path] = None
    sheet: str = ""
    notes: list[str] = field(default_factory=list)


def _stamp(p: Path) -> str:
    return datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")


def _locate_conforming(candidates, required, label: str, preferred: str) -> Located:
    """Mais novo arquivo que cumpre o CONTRATO de conteúdo; o nome não conta.
    Cada arquivo mais novo que o escolhido e rejeitado vira uma nota com o motivo."""
    rejected: list[tuple[Path, str]] = []
    for p in sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            sheet = _find_sheet(p, required, label, preferred)
        except SourceFormatError as exc:
            rejected.append((p, str(exc)))
            continue
        notes = [f"{r.name} (de {_stamp(r)}) rejeitado, mais novo que o usado: {why} "
                 f"→ usado {p.name} (de {_stamp(p)})" for r, why in rejected]
        return Located(p, sheet, notes)
    return Located(None, "", [f"{r.name} (de {_stamp(r)}) rejeitado: {why}" for r, why in rejected])


def _warn_rejected(found: Located) -> Optional[Path]:
    import warnings
    for note in found.notes:
        warnings.warn(note, UserWarning, stacklevel=3)
    return found.path


def locate_ct_output(repo: Path = REPOS["ct"]) -> Located:
    """xlsx de scan CRU mais recente, reconhecido pelo conteúdo (abas/colunas
    obrigatórias), não pelo nome: relatório processado nunca é escolhido."""
    return _locate_conforming((repo / "outputs").glob("*.xlsx"), CT_RAW_REQUIRED,
                              "scan cru do CardTrader", CT_RAW_SHEET)


def locate_myp_output(repo: Path = REPOS["myp"]) -> Located:
    candidates = list((repo / "results").glob("*.xlsx"))
    candidates += list(repo.glob("myp_arbitrage_*.xlsx"))
    candidates = [p for p in candidates if not p.name.endswith(".bak")]
    return _locate_conforming(candidates, MYP_REQUIRED, "resultado do MYP", MYP_SHEET)


def latest_ct_output(repo: Path = REPOS["ct"]) -> Optional[Path]:
    """Só o caminho; arquivo mais novo rejeitado emite UserWarning (use locate_* p/ as notas)."""
    return _warn_rejected(locate_ct_output(repo))


def latest_myp_output(repo: Path = REPOS["myp"]) -> Optional[Path]:
    return _warn_rejected(locate_myp_output(repo))


def latest_comc_outputs(repo: Path = REPOS["comc"]) -> list[Path]:
    """COMC mantém um *_latest.csv por era; pega os não-vazios."""
    out = []
    for era in COMC_ERAS:
        p = repo / "results" / f"comc_deals_{era}_latest.csv"
        if p.exists() and p.stat().st_size > 0:
            out.append(p)
    return out


def comc_run_summaries(repo: Path = REPOS["comc"]) -> dict[str, dict]:
    """Sidecar JSON por era (results/comc_deals_{era}_latest.json).

    É a MARCA de run bem-sucedido do COMC: um scan que terminou com 0 deals
    gera CSV de 0 bytes (que latest_comc_outputs descarta) mas o JSON traz
    {'era', 'generated_utc', 'count': 0, ...}. Distingue "rodou e achou 0"
    de "nunca rodou/sem output". Tolerante a JSON ilegível (era ignorada)."""
    import json
    out: dict[str, dict] = {}
    for era in COMC_ERAS:
        p = repo / "results" / f"comc_deals_{era}_latest.json"
        if not p.exists():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            continue
        if isinstance(data, dict) and "count" in data:
            out[era] = data
    return out


def read_ct(path: Path, fx_global: float) -> list[Deal]:
    import pandas as pd
    sheet = _find_sheet(Path(path), CT_RAW_REQUIRED, "scan cru do CardTrader", CT_RAW_SHEET)
    df = pd.read_excel(path, sheet_name=sheet)
    return [ct_row_to_deal(row, fx_global) for row in df.to_dict("records")]


def read_myp(path: Path, fx_global: float) -> list[Deal]:
    import pandas as pd
    sheet = _find_sheet(Path(path), MYP_REQUIRED, "resultado do MYP", MYP_SHEET)
    df = pd.read_excel(path, sheet_name=sheet)
    return [myp_row_to_deal(row, fx_global) for row in df.to_dict("records")]


def read_comc(path: Path, fx_global: float) -> list[Deal]:
    import pandas as pd
    try:
        df = pd.read_csv(path, dtype={"number": str})  # "012" e "161" nunca viram número
    except pd.errors.EmptyDataError as exc:
        raise SourceFormatError(f"{Path(path).name}: CSV do COMC vazio (sem cabeçalho).") from exc
    missing = _missing_columns(df.columns, COMC_REQUIRED)
    if missing:
        raise SourceFormatError(f"{Path(path).name}: não é um CSV do COMC: faltam "
                                + ", ".join(f"'{m}'" for m in missing) + ".")
    return [comc_row_to_deal(row, fx_global) for row in df.to_dict("records")]


def read_liga(path: Path, fx_global: float) -> list[Deal]:
    """Lê o report da Liga mantendo SÓ as linhas status=="approved".

    O pipeline da Liga já aplica o piso R$50 + margem 30% e marca cada linha
    ("approved"/"rejected"). Ignorar o status deixava carta de centavos
    entrar na tabela unificada com margem absurda (e2e 2026-06-10: Applin
    R$0,08 a "487%" — rejected na fonte, exibida aqui). Piso é invariante
    POR FONTE; o integrado respeita o veredito dela."""
    import json
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SourceFormatError(f"{path.name}: JSON da Liga ilegível ({exc}).") from exc
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise SourceFormatError(f"{path.name}: report da Liga deve ser uma lista de linhas "
                                f"(objetos); veio {type(rows).__name__}.")
    if rows:
        _require_keys(rows, LIGA_REQUIRED, "report da Liga", path.name)
    deals = [liga_row_to_deal(row, fx_global) for row in rows]
    for deal, row in zip(deals, rows):
        absent = [k for k in LIGA_REQUIRED if k not in row]
        if absent:  # basta UMA linha ter as chaves para passar o contrato: as outras são marcadas
            deal.data_issue = "chaves_ausentes"
            deal.review_reasons.append("linha sem chaves obrigatórias da fonte: " + ", ".join(absent))
    for deal in deals:
        if deal.validation_status != "approved":
            deal.review_reasons.append("rejeitada pela Liga: " + (deal.validation_status or "sem status"))
    return deals


def infer_fx_from_ct(repo: Path = REPOS["ct"]) -> Optional[float]:
    """FX implícito no output CT mais recente (mediana de TCG BRL ÷ TCG USD)."""
    found = locate_ct_output(repo)
    if not found.path:
        return None
    try:
        import pandas as pd
        df = pd.read_excel(found.path, sheet_name=found.sheet)  # a aba que o contrato validou
        brl = df.get("TCG Market (BRL)")
        usd = df.get("TCG Market (USD)")
        if brl is None or usd is None:
            return None
        ratios = (brl / usd).dropna()
        ratios = ratios[(ratios > 2) & (ratios < 12)]  # sanity
        return float(ratios.median()) if len(ratios) else None
    except Exception:
        return None
