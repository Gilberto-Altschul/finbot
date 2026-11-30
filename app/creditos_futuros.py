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
