"""Crédito que o banco lista com data futura (salário, INSS) e depois chega de verdade com outra data/descrição.

O Pluggy já traz o crédito agendado (ex.: "REMUNERACAO/SALARIO" em 30/11). Se o banco paga antes (28/11) e a entrada real
vem com outro id e outra descrição, o banco de dados fica com os dois e a renda é contada em dobro. Aqui a linha futura
que sobrou é identificada para ser removida. Função pura; quem acessa o banco é o `pluggy_service`."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

JANELA_DIAS = 7


def hoje_sp() -> date:
    return datetime.now(ZoneInfo("America/Sao_Paulo")).date()


def _dia(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def ids_duplicados(novas: list[dict], existentes: list[dict], hoje: date, janela: int = JANELA_DIAS) -> list:
    """`novas`: linhas de entrada prestes a ser inseridas. `existentes`: entradas já gravadas com data de hoje em diante.
    Devolve os ids das existentes que são o mesmo crédito já recebido (mesmo valor, até `janela` dias antes dele,
    outro id do Pluggy). Cada entrada real cobre no máximo uma linha futura."""
    usados: set = set()
    saida: list = []
    for n in sorted(novas, key=lambda r: str(r.get("purchase_date"))):
        dn = _dia(n.get("purchase_date"))
        if dn is None or dn > hoje or n.get("payment_method") == "credito":
            continue
        for e in existentes:
            de = _dia(e.get("purchase_date"))
            if e.get("id") in usados or de is None or de < hoje or de <= dn or (de - dn).days > janela:
                continue
            if e.get("payment_method") == "credito":
                continue
            if str(e.get("pluggy_transaction_id") or "") == str(n.get("pluggy_transaction_id") or ""):
                continue
            try:
                if round(abs(float(e["amount"])), 2) != round(abs(float(n["amount"])), 2):
                    continue
            except (TypeError, ValueError, KeyError):
                continue
            usados.add(e.get("id"))
            saida.append(e.get("id"))
            break
    return saida


# ── Mesmo salário vindo do Pluggy com duas descrições ───────────────────────────────────────────────────────
# O Itaú lista o crédito como "REMUNERACAO/SALARIO" e o Pluggy também o entrega com o nome do pagador
# ("GFT BRASIL CONSULTORIA INFORMA"), com outro id. Sem tratar, o salário é contado duas vezes (mesma data ou datas próximas).
_GENERICAS_SALARIO = {"salario", "remuneracao", "liquido", "vencimento", "de", "pagamento", "entrada", "pix", "recebido",
                      "recebida", "cnpj", "proventos", "folha"}
JANELA_SALARIO_DIAS = 3


def _norm(txt: str) -> list[str]:
    import re
    import unicodedata
    t = unicodedata.normalize("NFKD", txt or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", t).split()


def _eh_salario(r: dict) -> bool:
    toks = _norm(r.get("subcategory") or "")
    return bool(toks) and toks[0] == "salario" and r.get("payment_method") != "credito"


def _descricao_generica(descricao: str) -> bool:
    """True se a descrição só tem palavras de salário genéricas (não diz quem pagou)."""
    toks = [t for t in _norm(descricao) if not t.isdigit()]
    return bool(toks) and all(t in _GENERICAS_SALARIO for t in toks)


def _mesmo_credito(a: dict, b: dict, janela: int) -> bool:
    if not (_eh_salario(a) and _eh_salario(b)):
        return False
    da, db_ = _dia(a.get("purchase_date")), _dia(b.get("purchase_date"))
    if da is None or db_ is None or abs((da - db_).days) > janela:
        return False
    if str(a.get("account_id") or "") != str(b.get("account_id") or ""):
        return False
    if str(a.get("pluggy_transaction_id") or "") == str(b.get("pluggy_transaction_id") or ""):
        return False
    try:
        if round(abs(float(a["amount"])), 2) != round(abs(float(b["amount"])), 2):
            return False
    except (TypeError, ValueError, KeyError):
        return False
    # Só é o mesmo crédito se UMA descrição é genérica e a outra traz o pagador. Dois pagadores diferentes são entradas reais.
    return _descricao_generica(a.get("description") or "") != _descricao_generica(b.get("description") or "")


def salarios_duplicados(novas: list[dict], existentes: list[dict], janela: int = JANELA_SALARIO_DIAS) -> tuple[list[dict], list]:
    """Devolve (novas sem as duplicadas, ids das linhas já gravadas a apagar). Fica a descrição com o nome do pagador."""
    mantidas: list[dict] = []
    apagar: list = []
    for n in sorted(novas, key=lambda r: str(r.get("purchase_date"))):
        dup = next((e for e in existentes if e.get("id") not in apagar and _mesmo_credito(n, e, janela)), None)
        if dup is not None:
            if _descricao_generica(n.get("description") or ""):
                continue                       # a nova é a genérica: não grava
            apagar.append(dup.get("id"))       # a nova traz o pagador: a genérica já gravada sai
            mantidas.append(n)
            continue
        dup_nova = next((m for m in mantidas if _mesmo_credito(n, m, janela)), None)
        if dup_nova is not None:
            if _descricao_generica(n.get("description") or ""):
                continue
            mantidas.remove(dup_nova)          # as duas chegaram juntas: fica a do pagador
        mantidas.append(n)
    ordem = {id(r): i for i, r in enumerate(novas)}
    mantidas.sort(key=lambda r: ordem.get(id(r), 0))
    return mantidas, apagar
