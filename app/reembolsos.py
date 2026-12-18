# app/reembolsos.py
# Reembolso recebido na conta (ex.: o pai devolve o valor de uma compra feita para ele): a entrada deixa de contar como
# receita e a compra original deixa de contar como gasto. O banco já sabe fazer isso com estorno de cartão
# (finbot_pair_refunds: o par vira "Transferências › Estorno Compensado"); aqui o pareamento é pedido pelo usuário,
# ao responder "Reembolso e Estorno" na revisão de uma entrada, pela função finbot_parear_reembolso (supabase_reembolso.sql).
import logging
from datetime import date, timedelta

logger = logging.getLogger(__name__)

SUB_REEMBOLSO = "Reembolso e Estorno"
JANELA_ANTES_DIAS = 60     # a compra costuma vir antes do reembolso (mesma janela do pareamento de estornos do banco)
JANELA_DEPOIS_DIAS = 5     # ... e raramente depois


def _data(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


def escolher(candidatos: list[dict], data_receita: date) -> tuple[dict | None, bool]:
    """(gasto escolhido, ambíguo). Entre vários de mesmo valor, o mais próximo da data do reembolso, preferindo os que
    vieram ANTES dele; empate: o mais antigo (id menor). `ambiguo` = havia mais de um possível."""
    validos = [c for c in candidatos if _data(c.get("purchase_date"))]
    if not validos:
        return None, False

    def chave(c):
        d = _data(c["purchase_date"])
        return (0 if d <= data_receita else 1, abs((data_receita - d).days), int(c.get("id") or 0))

    validos.sort(key=chave)
    return validos[0], len(validos) > 1


def _brl(v: float) -> str:
    return f"R$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _fmt(d: date | None) -> str:
    return d.strftime("%d/%m") if d else ""


def buscar_candidatos(user_phone: str, valor: float, data_receita: date, db) -> list[dict]:
    """Gastos do usuário com o MESMO valor, ainda sem par, pagos fora do cartão de crédito.
    Cartão fica de fora de propósito: tirar a compra do total da fatura deixaria o app diferente do que o banco cobra."""
    ini = (data_receita - timedelta(days=JANELA_ANTES_DIAS)).isoformat()
    fim = (data_receita + timedelta(days=JANELA_DEPOIS_DIAS)).isoformat()
    res = (db.get_db().table("finbot_expenses")
           .select("id, description, amount, purchase_date, payment_method")
           .ilike("user_phone", db._q(user_phone))
           .eq("movement", "expense").is_("refunded_by", "null")
           .gte("amount", round(valor - 0.005, 2)).lte("amount", round(valor + 0.005, 2))
           .gte("purchase_date", ini).lte("purchase_date", fim)
           .limit(50).execute())
    return [r for r in (res.data or []) if (r.get("payment_method") or "").lower() != "credito"]


def parear(user_phone: str, receita_id: int) -> str:
    """Liga a entrada (já marcada como Reembolso e Estorno) à compra de mesmo valor e neutraliza o par.
    Devolve a frase para o usuário; nunca levanta erro (a resposta da revisão já foi gravada)."""
    try:
        import app.database as db
        r = (db.get_db().table("finbot_expenses")
             .select("id, amount, purchase_date, movement, refund_of, description")
             .ilike("user_phone", db._q(user_phone)).eq("id", receita_id).limit(1).execute().data or [None])[0]
        if not r:
            return ""
        if r.get("refund_of"):
            return ""   # já tinha par
        valor = abs(float(r.get("amount") or 0))
        dt = _data(r.get("purchase_date")) or date.today()
        gasto, ambiguo = escolher(buscar_candidatos(user_phone, valor, dt, db), dt)
        if not gasto:
            return (f"ℹ️ Não achei um gasto de {_brl(valor)} nos últimos {JANELA_ANTES_DIAS} dias para compensar. "
                    "Por enquanto essa entrada segue somando como receita; se a compra aparecer depois, me avise.")
        ok = db.get_db().rpc("finbot_parear_reembolso", {"p_receita": int(receita_id), "p_gasto": int(gasto["id"])}).execute()
        if ok.data is not True:
            return "ℹ️ Não consegui ligar o reembolso à compra. Ele segue como entrada."
        nome = (gasto.get("description") or "").strip()[:45]
        txt = f"🔗 Liguei ao gasto *{nome}* ({_brl(valor)}, {_fmt(_data(gasto.get('purchase_date')))}): os dois saem do total do mês."
        if ambiguo:
            txt += " Havia mais de um gasto com esse valor; usei o mais próximo da data."
        return txt
    except Exception as e:
        logger.warning(f"Reembolso: não consegui parear {receita_id} ({e}).")
        return "ℹ️ Não consegui ligar o reembolso à compra agora. Ele segue como entrada."
