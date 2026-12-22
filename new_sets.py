"""Aviso de coleção nova fora da lista do integrado.

A lista de coleções (set_registry.py) é mantida à mão. Sem este aviso, um lançamento
ficava de fora e a entrega parecia completa. A fonte é a lista pública e gratuita da
tcgcsv.com, a mesma que o MYP e o CardTrader já usam para preço. Só AVISA: não muda o
escopo da busca, e uma falha aqui nunca derruba a execução.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Optional

from cross_source import _tcgplayer_set
from set_registry import IGNORED_NEW_SETS

GROUPS_URL = "https://tcgcsv.com/tcgplayer/3/groups"   # categoria 3 = Pokémon em inglês
PAST_DAYS, AHEAD_DAYS = 540, 60
# Não são coleções principais: promos, energias, galerias e produtos avulsos.
_SIDE_SET = re.compile(r"promo|energ|galler|classic collection|shiny vault|deck|championship|mcdonald"
                       r"|trick or trade|battle academy|prize pack|first partner|first battle|trainer kit"
                       r"|game classic", re.IGNORECASE)


def fetch_groups() -> Optional[list[dict]]:
    """Lista de coleções da tcgcsv, ou None se não deu para consultar."""
    import requests
    try:
        r = requests.get(GROUPS_URL, headers={"User-Agent": "integrated-scanner/1.0"}, timeout=15)
        r.raise_for_status()
        groups = r.json()["results"]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None
    return groups if isinstance(groups, list) and groups else None


def recent_main_sets(groups: list[dict], today: date) -> list[tuple[str, date, Optional[str]]]:
    """Coleções principais recentes ou prestes a sair: (nome, lançamento, código no registro)."""
    out = []
    for g in groups:
        name = str(g.get("name") or "").strip() if isinstance(g, dict) else ""
        if not name or _SIDE_SET.search(name):
            continue
        try:
            released = date.fromisoformat(str(g.get("publishedOn") or "")[:10])
        except ValueError:
            continue
        if today - timedelta(days=PAST_DAYS) <= released <= today + timedelta(days=AHEAD_DAYS):
            out.append((name, released, _tcgplayer_set(name)))
    return sorted(out, key=lambda s: s[1], reverse=True)


def new_sets_notice(groups: Optional[list[dict]], scope_codes: Optional[set[str]] = None,
                    today: Optional[date] = None) -> str:
    """Texto do aviso para o topo da entrega; '' = nada a avisar.

    `scope_codes`: códigos desta busca. Com ele, também lista as recentes que ESTÃO no
    registro mas ficaram fora da busca (None quando o usuário escolheu os sets à mão)."""
    if groups is None:
        return "Coleções novas: não consegui conferir se saiu alguma fora da lista (tcgcsv.com não respondeu)."
    today = today or date.today()
    recent = recent_main_sets(groups, today)
    if not recent:   # a lista sempre tem lançamentos recentes: vazio = o formato mudou
        return "Coleções novas: não consegui conferir (a tcgcsv.com respondeu num formato inesperado)."
    unknown = [f"{n} ({'sai em' if d > today else 'lançada em'} {d:%d/%m/%Y})"
               for n, d, code in recent if code is None and n not in IGNORED_NEW_SETS]
    parts = []
    if unknown:
        parts.append(f"⚠️ Coleção nova fora da lista do integrado, não pesquisada: {'; '.join(unknown)}.")
    if scope_codes is not None:
        left = [(n, code) for n, _, code in recent if code and code not in scope_codes]
        if left:
            parts.append("Coleções recentes que estão na lista, mas fora desta busca: "
                         + ", ".join(n for n, _ in left)
                         + f" (para pesquisar só estas: --sets {','.join(dict.fromkeys(c for _, c in left))}).")
    return " ".join(parts)
