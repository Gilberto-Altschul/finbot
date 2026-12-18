# app/classificador.py
# Decide COMO uma transação entra no banco: confirmada, automática ou "a revisar".
# Nunca bloqueia a importação esperando o usuário.
import re
from dataclasses import dataclass, field

from app.merchant import normalizar_merchant, familia_ambigua, chave_generica
from app.taxonomia import A_CLASSIFICAR, COMPRAS_ONLINE
from app.merchant_stats import (
    Historico, e_consistente, ler_historico, ler_historico_destinatario, chave_familia, MIN_AMOSTRAS, MIN_AMOSTRAS_FAMILIA,
)

SEMPRE = "sempre:"         # prefixo da chave de quem nunca se classifica sozinho (ver revisao.agrupar_pendentes)
CONF_HISTORICO = 0.95   # usuário respondeu o mesmo, de forma consistente
CONF_REGRA = 0.75       # keyword/LLM sem ambiguidade
CONF_DUVIDA = 0.5       # termo ambíguo ou histórico dividido
CONF_NENHUMA = 0.0      # Outros / sem palpite útil


@dataclass
class Decisao:
    categoria: str
    subcategoria: str
    status: str                      # 'auto' | 'revisar'
    confidence: float
    merchant_key: str                # chave usada para aprender (família OU estabelecimento)
    sugestoes: list[tuple[str, str]] = field(default_factory=list)  # até 3, para os botões


def _top3(h: Historico, extra: tuple[str, str] | None = None) -> list[tuple[str, str]]:
    out = [(c, s) for c, s, _ in h.ranking]
    if extra and extra not in out and extra != A_CLASSIFICAR:
        out.append(extra)
    return out[:3]


def decidir(base: tuple[str, str], familia: str | None, hist_familia: Historico,
            hist_merchant: Historico, termo_ambiguo: bool, merchant_key: str) -> Decisao:
    """Função pura: toda a política de classificação num lugar só (testável sem banco)."""
    if familia:
        chave, h = chave_familia(familia), hist_familia
    else:
        chave, h = merchant_key, hist_merchant

    if e_consistente(h, MIN_AMOSTRAS_FAMILIA if familia else MIN_AMOSTRAS):
        return Decisao(*h.top, "auto", CONF_HISTORICO, chave, _top3(h))

    if h.total > 0:  # histórico existe mas é dividido: o que ELE já usou vem primeiro
        return Decisao(*h.top, "revisar", CONF_DUVIDA, chave, _top3(h, base))

    if familia:      # marketplace sem histórico: nunca confiar no palpite da loja; vai para Compras Online (sem pergunta)
        return Decisao(*COMPRAS_ONLINE, "auto", CONF_REGRA, chave, [COMPRAS_ONLINE])
    if base == A_CLASSIFICAR:   # dúvida real: pergunta ao usuário (a taxonomia v2 não chuta)
        return Decisao(*A_CLASSIFICAR, "revisar", CONF_NENHUMA, chave, [])
    # Comer fora é sempre Alimentação: não pergunta.
    return Decisao(base[0], base[1], "auto", CONF_REGRA, chave, [base])


def tem_termo_ambiguo(descricao: str) -> bool:
    """Marketplace (Mercado Livre, Amazon...): o palpite existe, mas a loja vende de tudo.
    Usa as mesmas regras do categorizer sem exigir nenhuma função nova nele."""
    from app.categorizer import _tem_termo, _AMBIGUOUS_TERMS
    from app.utils import _normalize
    d = re.sub(r"\bcod(igo)?\s*bar(ra)?[a-z]*\b", "", _normalize(descricao))
    return _tem_termo(d, _AMBIGUOUS_TERMS)


_RE_TRANSFERENCIA = re.compile(r"^(?:pix|ted|doc|transf\w*)\b")


def eh_transferencia_para_pessoa(descricao: str) -> bool:
    from app.utils import _normalize
    return bool(_RE_TRANSFERENCIA.match(_normalize(descricao or "")))


def sem_verificacao_indevida(d: Decisao, valor: float | None) -> Decisao:
    """"Verificação (≤ R$ 1)" só faz sentido para centavos. Um mapeamento aprendido com o pagamento de R$ 1,00
    não pode valer para o de R$ 4.467,57: acima de R$ 1 vira "a classificar" (o movimento da conta decide o resto)."""
    if valor is not None and d.subcategoria.startswith("Verificação") and abs(valor) > 1.00:
        return Decisao(A_CLASSIFICAR[0], A_CLASSIFICAR[1], "revisar", CONF_NENHUMA, d.merchant_key, [])
    return d


async def classificar(user_phone: str, descricao: str,
                      fallback: tuple[str, str] | None = None,
                      valor: float | None = None, data: str | None = None) -> Decisao:
    """Classificação com a trava de 'Verificação' (valor acima de R$ 1) aplicada em qualquer caminho de entrada."""
    return sem_verificacao_indevida(await _classificar_base(user_phone, descricao, fallback, valor, data), valor)


async def _classificar_base(user_phone: str, descricao: str,
                            fallback: tuple[str, str] | None = None,
                            valor: float | None = None, data: str | None = None) -> Decisao:
    """Orquestra: histórico do usuário → categorizador híbrido (modo melhor-esforço).
    `valor` e `data` ficam na assinatura por compatibilidade (antes serviam à pergunta rotina x lazer, que deixou de existir)."""
    from app.categorizer import categorizar_gasto_hibrido

    merchant_key = normalizar_merchant(descricao)
    # Processadora de pagamento / estabelecimento "sempre perguntar": cada lançamento é decisão do usuário. Vem ANTES do histórico
    # (nada aprendido se aplica sozinho). O prefixo "sempre:" na chave faz a revisão tratar um a um e não aprender a resposta.
    from app.categorizer import so_intermediario
    from app.utils import _normalize
    if so_intermediario(_normalize(descricao)):
        return Decisao(A_CLASSIFICAR[0], A_CLASSIFICAR[1], "revisar", CONF_NENHUMA, SEMPRE + merchant_key, [])
    # Regra fixa (concessionária, IPTU, IOF): vale antes do histórico, para um erro de resposta antigo não se repetir todo mês.
    from app.categorizer import regra_fixa
    fixa = regra_fixa(_normalize(descricao))
    if fixa:
        return Decisao(fixa[0], fixa[1], "auto", CONF_REGRA, merchant_key, [fixa])
    familia = familia_ambigua(descricao)
    hist_familia = ler_historico(user_phone, chave_familia(familia)) if familia else Historico()
    hist_merchant = Historico() if (familia or chave_generica(merchant_key)) else ler_historico(user_phone, merchant_key)
    if not familia and not hist_merchant.total and eh_transferencia_para_pessoa(descricao):
        hist_merchant = ler_historico_destinatario(user_phone, merchant_key)   # nome cortado pelo banco: busca por prefixo

    # Atalho: com histórico consistente não gasta keyword/LLM
    d = decidir(A_CLASSIFICAR, familia, hist_familia, hist_merchant, False, merchant_key)
    if d.status == "auto" and d.confidence == CONF_HISTORICO:
        return d

    from app.categorizer import ORIGEM_PALPITE, CERTEZA_IA
    base = await categorizar_gasto_hibrido(
        user_phone, descricao, fallback=fallback, permitir_melhor_esforco=True)
    d = decidir(base, familia, hist_familia, hist_merchant,
                tem_termo_ambiguo(descricao), merchant_key)
    if ORIGEM_PALPITE.get() == "llm" and d.status == "auto":
        # Lugar inédito classificado só por chute da IA (ex.: "Salute Prime" -> Saúde): pergunta antes de valer.
        return Decisao(d.categoria, d.subcategoria, "revisar", CONF_DUVIDA, d.merchant_key, [(d.categoria, d.subcategoria)])
    certeza_ia = CERTEZA_IA.get()
    if certeza_ia is not None and d.status == "auto":
        # A IA decidiu sozinha com mais de 50% de certeza: grava a certeza dela, para dar para achar e conferir depois.
        d = Decisao(d.categoria, d.subcategoria, d.status, certeza_ia, d.merchant_key, d.sugestoes)
    return d


# ── Receitas: categoria-pai sempre "Receitas", sem IA e sem pergunta ─────────
_REGRAS_RECEITA = [
    ("Salário e Pró-labore", ("salario", "folha de pagamento", "proventos", "remuneracao", "pro labore", "prolabore",
                              "liquido de vencimento")),
    ("Aposentadoria e Benefícios", ("inss", "aposentadoria", "beneficio", "pensao do inss")),
    ("Rendimentos", ("rendimento", "rendimentos", "juros", "dividendo", "dividendos", "jcp", "cdb", "resgate", "lci", "lca")),
    ("Reembolso e Estorno", ("estorno", "reembolso", "devolucao", "cashback", "reversao", "chargeback")),
    ("Freelance e Bônus", ("freela", "freelance", "bonus", "premio", "comissao")),
    ("Transferências de Terceiros", ("pix", "ted", "doc", "transferencia", "transf")),
]


def classificar_receita(descricao: str) -> Decisao:
    """Toda entrada fica em Receitas (nunca categoria de gasto, ex.: "Família e Dependentes").
    A subcategoria vem de palavras-chave simples; sem palavra, fica "Outras Receitas". Nunca pergunta, nunca chuta com IA.
    Transferência entre contas próprias e investimento NÃO são receita: o banco (movement) reclassifica na gravação."""
    from app.utils import _normalize
    palavras = set(_normalize(descricao or "").split())
    sub = "Outras Receitas"
    if palavras & {"aplicacao", "aplicacoes", "rendimento", "rendimentos"}:
        # "REMUNERACAO APLICACAO AUTOMATICA" é rendimento do dinheiro parado, não salário (a palavra "remuneracao" enganava a regra de salário)
        sub = "Rendimentos"
    else:
        for nome, termos in _REGRAS_RECEITA:
            if any((t in palavras) if " " not in t else (t in _normalize(descricao or "")) for t in termos):
                sub = nome
                break
    # Pix/TED de pessoa, sem nada que diga o que é: pode ser reembolso (o pai devolvendo uma compra), presente ou renda.
    # Só o usuário sabe: vai para o Revisar com opções de entrada. Rendimento, salário, estorno etc. seguem automáticos.
    status = "revisar" if sub == "Transferências de Terceiros" else "auto"
    return Decisao("Receitas", sub, status, CONF_REGRA, normalizar_merchant(descricao or ""), [])
