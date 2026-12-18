import asyncio
import requests
import base64
import json   
import logging
import os
import time
from datetime import date, timedelta
import app.database as db
from app.config import get_settings
from app.categorizer import categorizar_gasto_hibrido
from app import mcc as mcc_mod
from app.billing import _add_months
from app.utils import _normalize, parse_mes_fatura, get_lookup_prefix
from app.classificador import classificar, classificar_receita, Decisao
from app.taxonomia import A_CLASSIFICAR, traduzir
from app.merchant import normalizar_merchant, familia_ambigua
from app import revisao
from app import faturas as fat

logger = logging.getLogger(__name__)

# Quantos dias para trás buscar na Pluggy. 45 dias cortava compras de faturas JÁ FECHADAS
# (a fatura que venceu em 01/10 cobre compras desde 26/08). 120 cobre ~4 ciclos.
JANELA_TRAS_DIAS = 120   # padrão; conta corrente pode mudar com FINBOT_JANELA_DIAS (cartão nunca fica abaixo disto)


def _deduplicar_salarios(user_phone: str, rows: list[dict]) -> None:
    """O mesmo salário chega do Pluggy como "REMUNERACAO/SALARIO" e como "<PAGADOR>", com ids diferentes: grava só um (o do
    pagador) para a renda não ser contada em dobro. Altera `rows` no lugar e nunca derruba a sincronização."""
    try:
        from app import creditos_futuros as cf
        novas = [r for r in rows if r.get("transaction_type") == "income" and r.get("payment_method") != "credito"
                 and cf._eh_salario(r)]
        if not novas:
            return
        datas = [d for d in (cf._dia(r.get("purchase_date")) for r in novas) if d]
        if not datas:
            return
        ini = (min(datas) - timedelta(days=cf.JANELA_SALARIO_DIAS)).isoformat()
        fim = (max(datas) + timedelta(days=cf.JANELA_SALARIO_DIAS)).isoformat()
        res = (db.get_db().table("finbot_expenses")
               .select("id, amount, purchase_date, payment_method, pluggy_transaction_id, description, subcategory, account_id")
               .ilike("user_phone", db._q(user_phone)).eq("transaction_type", "income")
               .gte("purchase_date", ini).lte("purchase_date", fim).limit(300).execute())
        existentes = [r for r in (res.data or []) if r.get("pluggy_transaction_id")]
        mantidas, apagar = cf.salarios_duplicados(novas, existentes)
        descartadas = [r for r in novas if r not in mantidas]
        if apagar:
            db.get_db().table("finbot_expenses").delete().in_("id", apagar).execute()
        if descartadas or apagar:
            ids_desc = {id(r) for r in descartadas}
            rows[:] = [r for r in rows if id(r) not in ids_desc]
            logger.info(f"Salário duplicado tratado: {len(descartadas)} não gravado(s), {len(apagar)} já gravado(s) removido(s).")
    except Exception as e:
        logger.warning(f"Não consegui checar salário duplicado ({e}).")


def _limpar_creditos_futuros(user_phone: str, rows: list[dict]) -> None:
    """Remove a linha futura que o banco listava (ex.: salário de 30/11) quando o mesmo crédito chega de verdade
    antes, com outro id (28/11). Sem isso a renda é contada duas vezes. Nunca derruba a sincronização."""
    try:
        from app import creditos_futuros as cf
        novas = [r for r in rows if r.get("transaction_type") == "income" and r.get("payment_method") != "credito"]
        if not novas:
            return
        hoje = cf.hoje_sp()
        res = (db.get_db().table("finbot_expenses")
               .select("id, amount, purchase_date, payment_method, pluggy_transaction_id, description")
               .ilike("user_phone", db._q(user_phone)).eq("transaction_type", "income")
               .gte("purchase_date", hoje.isoformat()).limit(200).execute())
        ids = cf.ids_duplicados(novas, [r for r in (res.data or []) if r.get("pluggy_transaction_id")], hoje)
        if ids:
            db.get_db().table("finbot_expenses").delete().in_("id", ids).execute()
            logger.info(f"Crédito futuro duplicado removido ({len(ids)}): o valor já foi recebido antes da data agendada.")
    except Exception as e:
        logger.warning(f"Não consegui checar créditos futuros duplicados ({e}).")


def _cartao_historico_completo(user_phone: str) -> bool:
    """Por padrão TODOS (inclusive o dono) importam do cartão só a última fatura fechada + a aberta + parcelas
    futuras. Só o dono, com FINBOT_CARTAO_HISTORICO=1, importa também as faturas mais antigas da janela."""
    return os.getenv("FINBOT_CARTAO_HISTORICO") == "1" and fat._pode_descobrir_itens(user_phone)


def janela_dias() -> int:
    """Quantos dias para trás buscar na CONTA CORRENTE (dono e usuário antigo). Env FINBOT_JANELA_DIAS, 1 a 365."""
    import os
    try:
        v = int(os.getenv("FINBOT_JANELA_DIAS", "").strip() or JANELA_TRAS_DIAS)
    except ValueError:
        return JANELA_TRAS_DIAS
    return max(1, min(v, 365))
settings = get_settings()

# Mapa das categorias oficiais da Pluggy (docs.pluggy.ai/docs/transaction-categories)
# para a taxonomia em português do FinBot (SISTEMA_CATEGORIAS em app/utils.py).
# Cobre tanto os nomes de nível 1 (ex: "Housing") quanto os de nível 2/3
# (ex: "Eating out"), já que a Pluggy pode retornar qualquer nível como `category`.
# Categorias sem correspondência clara caem em "Outros" e acionam o classificador
# por texto (categorizar_gasto_hibrido) como fallback.
CATEGORIA_PLUGGY_PARA_PT = {
    # Income
    "Income": "Financeiro",
    "Salary": "Financeiro",
    "Retirement": "Financeiro",
    "Entrepreneurial activities": "Empresa",
    "Government aid": "Financeiro",
    "Non-recurring income": "Financeiro",
    # Loans and Financing
    "Loans and Financing": "Financeiro",
    "Late payment and overdraft costs": "Financeiro",
    "Interests charged": "Financeiro",
    "Loans": "Financeiro",
    "Financing": "Financeiro",
    "Real estate financing": "Moradia",
    "Vehicle Financing": "Transporte",
    "Student loan": "Educação",
    # Investments
    "Investments": "Financeiro",
    "Automatic investment": "Financeiro",
    "Fixed income": "Financeiro",
    "Mutual funds": "Financeiro",
    "Variable income": "Financeiro",
    "Margin": "Financeiro",
    "Proceeds interests and dividends": "Financeiro",
    "Pension": "Financeiro",
    # Same person transfer / Transfers
    "Same person transfer": "Financeiro",
    "Same person transfer - Cash": "Financeiro",
    "Same person transfer - PIX": "Financeiro",
    "Same person transfer - TED": "Financeiro",
    "Transfers": "Financeiro",
    "Transfer": "Financeiro",
    "Transfer - Bank slip (Boleto)": "Financeiro",
    "Transfer - Cash": "Financeiro",
    "Transfer - Check": "Financeiro",
    "Transfer - DOC": "Financeiro",
    "Transfer - Foreign exchange": "Financeiro",
    "Transfer - Internal": "Financeiro",
    "Transfer - PIX": "Financeiro",
    "Transfer - TED": "Financeiro",
    "Credit card payment": "Financeiro",
    "Third-party transfers": "Financeiro",
    "Bank slip": "Financeiro",
    "Debt card": "Financeiro",
    "DOC": "Financeiro",
    "PIX": "Financeiro",
    "TED": "Financeiro",
    # Legal obligations
    "Legal obligations": "Financeiro",
    "Blocked balances": "Financeiro",
    "Alimony": "Família e Dependentes",
    # Services
    "Services": "Outros",
    "Telecommunications": "Moradia",
    "Internet": "Moradia",
    "Mobile": "Moradia",
    "TV": "Lazer",
    "Education": "Educação",
    "Online Courses": "Educação",
    "University": "Educação",
    "School": "Educação",
    "Kindergarten": "Educação",
    "Wellness and fitness": "Saúde",
    "Gyms and fitness centers": "Saúde",
    "Sports practice": "Lazer",
    "Wellness": "Saúde",
    "Tickets": "Lazer",
    "Stadiums and arenas": "Lazer",
    "Landmarks and museums": "Lazer",
    "Cinema, theater and concerts": "Lazer",
    # Shopping
    "Shopping": "Outros",
    "Online shopping": "Outros",
    "Electronics": "Outros",
    "Pet supplies and vet": "Pets",
    "Clothing": "Vestuário e Beleza",
    "Kids and toys": "Família e Dependentes",
    "Bookstore": "Educação",
    "Sports goods": "Lazer",
    "Office Supplies": "Empresa",
    "Cashback": "Financeiro",
    # Digital services
    "Digital services": "Lazer",
    "Gaming": "Lazer",
    "Video streaming": "Lazer",
    "Music streaming": "Lazer",
    # Groceries / Food and drinks
    "Groceries": "Alimentação",
    "Food and drinks": "Alimentação",
    "Eating out": "Alimentação",
    "Food delivery": "Alimentação",
    # Travel
    "Travel": "Lazer",
    "Airport and airlines": "Lazer",
    "Accommodation": "Lazer",
    "Mileage programs": "Lazer",
    "Bus tickets": "Transporte",
    # Donations / Gambling
    "Donations": "Presentes e Doações",
    "Gambling": "Lazer",
    "Lottery": "Lazer",
    "Online bet": "Lazer",
    # Taxes
    "Taxes": "Financeiro",
    "Income taxes": "Financeiro",
    "Taxes on investments": "Financeiro",
    "Tax on financial operations": "Financeiro",
    # Bank fees
    "Bank fees": "Financeiro",
    "Account fees": "Financeiro",
    "Wire transfer fees and ATM fees": "Financeiro",
    "Credit card fees": "Financeiro",
    # Housing
    "Housing": "Moradia",
    "Rent": "Moradia",
    "Houseware": "Moradia",
    "Urban land and building tax": "Moradia",
    "Utilities": "Moradia",
    "Water": "Moradia",
    "Electricity": "Moradia",
    "Gas": "Moradia",
    # Healthcare
    "Healthcare": "Saúde",
    "Dentist": "Saúde",
    "Pharmacy": "Saúde",
    "Optometry": "Saúde",
    "Hospital clinics and labs": "Saúde",
    # Transportation
    "Transportation": "Transporte",
    "Taxi and ride-hailing": "Transporte",
    "Public transportation": "Transporte",
    "Car rental": "Transporte",
    "Bicycle": "Transporte",
    "Automotive": "Transporte",
    "Gas stations": "Transporte",
    "Parking": "Transporte",
    "Tolls and in-vehicle payment": "Transporte",
    "Vehicle ownership taxes and fees": "Transporte",
    "Vehicle maintenance": "Transporte",
    "Traffic tickets": "Transporte",
    # Insurance
    "Insurance": "Financeiro",
    "Life insurance": "Financeiro",
    "Home Insurance": "Moradia",
    "Health insurance": "Saúde",
    "Vehicle insurance": "Transporte",
    # Leisure / Other
    "Leisure": "Lazer",
    "Other": "Outros",
}

class PluggyService:
    async def obter_dia_corte_real(self, item_id: str, account_id: str) -> int | None:
        """
        Busca o dia de fechamento REAL da fatura direto da Pluggy
        (creditData.balanceCloseDate), em vez de depender só do dia_corte
        configurado manualmente no FinBot — que pode estar desatualizado ou
        errado. Retorna None se a conta não for de crédito ou o campo não
        vier preenchido (banco não suporta esse dado).
        """
        try:
            contas = await self.listar_contas(item_id)
            for conta in contas:
                if conta.get("id") == account_id:
                    credit_data = conta.get("creditData") or {}
                    close_date_str = credit_data.get("balanceCloseDate")
                    if close_date_str:
                        return date.fromisoformat(close_date_str[:10]).day
            return None
        except Exception as e:
            logger.warning(f"Não foi possível obter balanceCloseDate real da Pluggy: {e}")
            return None

    async def listar_faturas(self, account_id: str) -> list[dict]:
        """Busca as faturas (Bills) de uma conta de cartão de crédito na Pluggy."""
        resp = requests.get(
            f"{self.base_url}/bills",
            headers=self.headers,
            params={"accountId": account_id},
            timeout=30
        )
        resp.raise_for_status()
        return resp.json().get("results", [])

    async def obter_ultima_fatura_fechada_id(self, account_id: str, faturas: list[dict] | None = None) -> str | None:
        """
        Identifica o billId da última fatura JÁ FECHADA (billClosingDate
        preenchido, ou dueDate mais recente que já passou). Retorna None se
        a instituição não suportar a entidade Bills (nem toda instituição
        Direct suporta — só Regulado é obrigatório).
        """
        try:
            if faturas is None:
                faturas = await self.listar_faturas(account_id)
            if not faturas:
                return None
            logger.info(
                "Faturas retornadas pela Pluggy para account %s: %s",
                account_id,
                [
                    {
                        "id": f.get("id"),
                        "dueDate": f.get("dueDate"),
                        "billClosingDate": f.get("billClosingDate"),
                        "totalAmount": f.get("totalAmount"),
                    }
                    for f in faturas
                ],
            )
            fechadas = [f for f in faturas if f.get("billClosingDate")]
            candidatas = fechadas or faturas
            candidatas.sort(key=lambda f: f.get("billClosingDate") or f.get("dueDate") or "", reverse=True)
            escolhida = candidatas[0] if candidatas else None
            if escolhida:
                logger.info(
                    "Fatura escolhida como 'última fechada': id=%s dueDate=%s billClosingDate=%s",
                    escolhida.get("id"), escolhida.get("dueDate"), escolhida.get("billClosingDate"),
                )
            return escolhida["id"] if escolhida else None
        except Exception as e:
            logger.warning(f"Não foi possível obter Bills da Pluggy (instituição pode não suportar): {e}")
            return None

    @staticmethod
    def _fatura_ja_fechou(purchase_date: date, dia_corte: int) -> bool:
        """
        Calcula se a fatura que contém essa compra já fechou de verdade,
        usando o dia de corte configurado — em vez de confiar no campo
        `status` da Pluggy, que pode demorar dias para ser atualizado
        depois que o banco já fechou a fatura de fato.
        """
        if purchase_date.day <= dia_corte:
            corte = date(purchase_date.year, purchase_date.month, dia_corte)
        else:
            proximo_mes = _add_months(date(purchase_date.year, purchase_date.month, 1), 1)
            corte = date(proximo_mes.year, proximo_mes.month, dia_corte)
        return date.today() > corte

    @staticmethod
    def _mes_vencimento_fatura(purchase_date: date, dia_corte: int) -> date:
        """
        Primeiro dia do mês de vencimento da fatura que contém essa compra,
        calculado pelo dia de corte — usado como billing_date quando a
        instituição (ex: C6 Bank) não preenche creditCardMetadata.billId
        nem creditCardDate de forma confiável. Mesma lógica de corte usada
        em `_fatura_ja_fechou`, só que devolvendo o mês de vencimento em
        vez de um booleano.
        """
        if purchase_date.day <= dia_corte:
            mes_fechamento = date(purchase_date.year, purchase_date.month, 1)
        else:
            mes_fechamento = _add_months(date(purchase_date.year, purchase_date.month, 1), 1)
        return _add_months(mes_fechamento, 1)

    def __init__(self):
        # 🔹 Autenticação via clientId/clientSecret

        auth_resp = requests.post(
            "https://api.pluggy.ai/auth",
            json={
                "clientId": settings.pluggy_client_id,
                "clientSecret": settings.pluggy_client_secret
            },
            timeout=30
        )
        auth_resp.raise_for_status()
        api_key = auth_resp.json()["apiKey"]

# --- INÍCIO DO LOG DE DEBUG PARA JWT ---
        if api_key and '.' in api_key:
            try:
                parts = api_key.split('.')
                if len(parts) >= 2:
                    payload = parts[1]
                    # Adiciona padding para base64 válido
                    payload += '=' * (-len(payload) % 4)
                    decoded_payload = json.loads(base64.urlsafe_b64decode(payload))
                    
            except Exception as e:
                logger.error(f"Erro ao decodificar JWT para debug: {e}")
        # --- FIM DO LOG DE DEBUG ---

        self.base_url = "https://api.pluggy.ai"
        self.headers = {
            "X-API-KEY": api_key,
            "accept": "application/json"
        }

    async def listar_itens(self):
        resp = requests.get(
            f"{self.base_url}/items",
            headers=self.headers,
            timeout=30
        )
        resp.raise_for_status()
        return resp.json().get("results", [])

    async def obter_item(self, item_id: str) -> dict:
        resp = requests.get(f"{self.base_url}/items/{item_id}", headers=self.headers, timeout=30)
        resp.raise_for_status()
        return resp.json()

    async def atualizar_item(self, item_id: str) -> dict:
        """Pede à Pluggy para buscar dados novos no banco (PATCH /items/{id}). Assíncrono no lado deles."""
        resp = requests.patch(f"{self.base_url}/items/{item_id}", headers=self.headers, json={}, timeout=30)
        resp.raise_for_status()
        return resp.json()

    async def listar_contas(self, item_id: str):
        resp = requests.get(
            f"{self.base_url}/accounts",
            headers=self.headers,
            params={"itemId": item_id},
            timeout=30
        )
        resp.raise_for_status()
        return resp.json().get("results", [])

    async def verificar_status_sincronizacao(self, item_id: str):
        """Consulta o Pluggy para saber se o item terminou de processar."""
        logger.info(f"[DEBUG] item_id recebido: {item_id!r}")
        response = requests.get(
            f"{self.base_url}/items/{item_id}",
            headers=self.headers,
            timeout=30
        )
        response.raise_for_status()
        data = response.json()
        logger.info(f"Status do item {item_id}: {data.get('status')}")
        return data.get("status")

    async def _eh_cartao(self, item_id: str, account_id: str) -> bool:
        try:
            for c in await self.listar_contas(item_id):
                if c.get("id") == account_id:
                    return c.get("type") == "CREDIT"
        except Exception as e:
            logger.warning(f"Não consegui saber se {account_id} é cartão ({e}).")
        return False

    def _inicio_janela(self, user_phone: str) -> date:
        """Desde quando buscar na Pluggy (CONTA CORRENTE). Número novo (nada importado ainda) começa no 1º dia do
        MÊS ATUAL, sem puxar meses antigos. Depois disso a janela nunca recua além do mês da 1ª importação de conta
        (usuário antigo continua com os últimos JANELA_TRAS_DIAS dias). Cartão tem regra própria (piso por fatura)."""
        hoje = date.today()
        padrao = hoje - timedelta(days=janela_dias())
        try:
            res = (db.get_db().table("finbot_expenses").select("purchase_date, pluggy_transaction_id, payment_method")
                   .ilike("user_phone", db._q(user_phone)).order("purchase_date").limit(500).execute())
            # Só conta corrente: parcela antiga de cartão (compra em agosto, fatura em novembro) não pode fazer a conta recuar.
            datas = [str(r["purchase_date"])[:10] for r in (res.data or [])
                     if r.get("pluggy_transaction_id") and r.get("purchase_date") and r.get("payment_method") != "credito"]
        except Exception as e:
            logger.warning(f"Não consegui checar a 1ª importação ({e}); usando a janela padrão.")
            return padrao
        if not datas:
            return hoje.replace(day=1)
        primeira = date.fromisoformat(min(datas)).replace(day=1)
        return max(padrao, primeira)

    async def sync_user_transactions(
        self, user_phone: str, account_id: str, item_id: str, billing_month_input: str | int | None = None,
        iniciar_revisao: bool = True,
    ):
        # 1. Converte o mês informado (ex: "outubro" -> "2026-10-01") se houver
        billing_date_override = parse_mes_fatura(billing_month_input) if billing_month_input else None

        # 2. Verifica status do item
        status = await self.verificar_status_sincronizacao(item_id)
        if status != "UPDATED":
            return f"A sincronização ainda está em andamento (Status: {status}). Aguarde um pouco e tente novamente.", None

        # 3. Busca transações
        # BUG CORRIGIDO: dateTo = hoje cortava qualquer parcela futura (2ª, 3ª,
        # 4ª parcela de compras parceladas), já que essas têm data posterior a
        # hoje. A parcela 1 sempre aparecia (é recente por natureza, no momento
        # da compra), mas as seguintes nunca eram buscadas na Pluggy. Estende
        # a janela 60 dias pra frente pra capturar parcelas futuras já
        # disponíveis na Pluggy, sem perder o histórico recente de trás.
        eh_cartao = await self._eh_cartao(item_id, account_id)
        if eh_cartao:
            # cartão: parcelas antigas ainda abertas; nunca abaixo de 120 dias. O corte vem depois, por fatura.
            inicio = date.today() - timedelta(days=max(JANELA_TRAS_DIAS, janela_dias()))
        elif fat._pode_descobrir_itens(user_phone):
            inicio = date.today() - timedelta(days=janela_dias())          # dono: conta corrente com FINBOT_JANELA_DIAS (padrão 120)
        else:
            inicio = self._inicio_janela(user_phone)
        params = {
            "accountId": account_id,
            "dateFrom": inicio.isoformat(),
            "dateTo": (date.today() + timedelta(days=60)).isoformat()
        }
        
        tx_resp = requests.get(
            f"{self.base_url}/v2/transactions",
            headers=self.headers,
            params=params,
            timeout=30
        )
        tx_resp.raise_for_status()
        transactions = tx_resp.json().get("results", [])
        if not fat._pode_descobrir_itens(user_phone) and not eh_cartao:
            antes = len(transactions)
            transactions = fat.filtrar_desde(transactions, inicio.isoformat())   # conta de usuário novo: nada antes do início
            if len(transactions) != antes:
                logger.info(f"Conta {account_id}: {antes - len(transactions)} lançamento(s) anteriores a {inicio} descartados.")
        
        # 4. Repassa o billing_date_override para o processamento
        return await self._process_transactions(
            user_phone, transactions, item_id=item_id, account_id=account_id,
            billing_date_override=billing_date_override, iniciar_revisao=iniciar_revisao,
        )

    async def _process_transactions(
        self, 
        user_phone: str, 
        transactions: list[dict], 
        item_id: str | None = None, 
        account_id: str | None = None,
        billing_date_override: str | None = None,  # <--- Adicionar este parâmetro
        iniciar_revisao: bool = True,  # False = quem chama junta várias contas e pergunta uma vez só no fim
    ) -> tuple[str, list[dict] | None]:
        """
        Converte transações da Pluggy para o formato padrão e insere em lote no banco,
        com logs detalhados e tratamento de campos opcionais.
        """
        if not transactions:
            logger.info("Nenhuma transação recebida da Pluggy.")
            return "✅ Sincronização concluída. Nenhuma nova transação encontrada.", None

        rows = []
        pendentes_ignoradas = 0
        # Busca a última fatura FECHADA via Bills API (critério exato, quando suportado)
        # As faturas são buscadas UMA vez: servem ao critério antigo (billId) e aos ciclos reais.
        faturas_pluggy: list[dict] = []
        if account_id:
            try:
                faturas_pluggy = await self.listar_faturas(account_id)
            except Exception as e:
                logger.warning(f"Faturas indisponíveis para a conta {account_id} ({e}); usando dia de corte.")
        _cartoes_cache: list = []

        async def _quita_fatura(descricao: str, valor: float, data_iso: str) -> bool:
            """Carrega (1x por sincronização) os cartões do usuário com suas faturas e confere."""
            if not _cartoes_cache:
                key = get_lookup_prefix(user_phone)
                contas = (db.get_db().table("finbot_contas").select("account_id, banco_nome, nome")
                          .eq("user_key", key).eq("tipo", "CREDIT").execute().data or [])
                for c in contas:
                    try:
                        bills = await self.listar_faturas(c["account_id"])
                    except Exception:
                        continue
                    _cartoes_cache.append({"banco": c.get("banco_nome") or c.get("nome") or "", "bills": bills})
                if not _cartoes_cache:
                    _cartoes_cache.append({"banco": "", "bills": []})   # marca "já carregado, sem cartões"
            return fat.pagamento_de_fatura(descricao, valor, date.fromisoformat(data_iso), _cartoes_cache)

        ciclos = fat.montar_ciclos(faturas_pluggy)
        if ciclos and account_id:
            try:
                r = db.get_db().table("finbot_contas").select("nome, apelido").eq("account_id", account_id).limit(1).execute()
                linha = (r.data or [{}])[0]
                ciclos = fat.aplicar_fechamento_fixo(ciclos, f"{linha.get('apelido') or ''} {linha.get('nome') or ''}")
            except Exception as e:
                logger.warning(f"Fechamento fixo não aplicado ({e}); usando o informado pela Pluggy.")
        if ciclos:
            logger.info(f"Ciclos reais de fatura: {[(str(c.fechamento), str(c.vencimento)) for c in ciclos[-4:]]}")
        bill_id_fatura_fechada = (
            await self.obter_ultima_fatura_fechada_id(account_id, faturas=faturas_pluggy) if account_id else None)
        if bill_id_fatura_fechada:
            logger.info(f"Última fatura fechada identificada via Bills API: billId={bill_id_fatura_fechada}")

# Prioridade absoluta: usa o dia de corte configurado no Supabase do usuário.
        # Só recorre à Pluggy se o Supabase não tiver o dado configurado.
        dia_corte_configurado, _dia_vencimento = db.get_card_settings(user_phone)
        
        if dia_corte_configurado:
            dia_corte = dia_corte_configurado
            logger.info(f"Usando dia de corte configurado no Supabase: {dia_corte}")
        elif not bill_id_fatura_fechada and item_id and account_id:
            dia_corte_real = await self.obter_dia_corte_real(item_id, account_id)
            dia_corte = dia_corte_real if dia_corte_real else 25 # Fallback de segurança
            logger.info(f"Usando dia de corte obtido da Pluggy: {dia_corte}")
        else:
            dia_corte = 25
            logger.info(f"Usando dia de corte padrão: {dia_corte}")
        # ── Fase 1: prepara as transações válidas (rápido, sem I/O) ──────────
        preparadas = []
        for tx in transactions:
            logger.info(f"Transação recebida da Pluggy: {tx}")

            payment_method_raw = (tx.get("paymentMethod") or "").upper()
            credit_card_metadata = tx.get("creditCardMetadata") or {}
            eh_credito = bool(credit_card_metadata) or payment_method_raw not in ("", "OTHER", "PIX", "BOLETO", "TED", "DOC")

            purchase_date_str = (tx.get("date") or tx.get("transactionDate", ""))[:10]
            tx_bill_id = credit_card_metadata.get("billId")
            ciclo_info = None
            if eh_credito and ciclos and purchase_date_str:
                try:
                    ciclo_info = fat.ciclo_da_transacao(date.fromisoformat(purchase_date_str), tx_bill_id,
                                                       tx.get("status") == "PENDING", ciclos)
                except ValueError:
                    ciclo_info = None
            if ciclo_info is not None:
                # Régua exata: datas de fechamento/vencimento reais do banco.
                is_forecast = not ciclo_info[1]
            elif eh_credito and tx_bill_id and bill_id_fatura_fechada:
                # Critério exato: só é "fechada" se o billId bater com a última
                # fatura fechada identificada via Bills API. Algumas instituições
                # (ex: C6 Bank) não preenchem creditCardMetadata.billId — nesse
                # caso tx_bill_id vem None e caímos no cálculo por dia de corte
                # abaixo, em vez de comparar None contra um billId real (o que
                # sempre dava is_forecast=True, incorretamente, pra essas instituições).
                is_forecast = tx_bill_id != bill_id_fatura_fechada
            elif eh_credito and purchase_date_str:
                try:
                    purchase_date_obj = date.fromisoformat(purchase_date_str)
                    # Não confia no status da Pluggy (pode estar atrasado em relação
                    # ao fechamento real do banco) — calcula pelo dia de corte.
                    is_forecast = not self._fatura_ja_fechou(purchase_date_obj, dia_corte)
                except ValueError:
                    is_forecast = tx.get("status") == "PENDING"
            else:
                # Débito/PIX/boleto não têm ciclo de fatura — mantém o status da Pluggy
                is_forecast = tx.get("status") == "PENDING"

            if is_forecast:
                pendentes_ignoradas += 1  # mantém a contagem no log, agora não bloqueia mais

            descricao = tx.get("description") or tx.get("title")
            if not tx.get("amount") or not descricao:
                logger.warning(f"Transação descartada por falta de campos obrigatórios: {tx}")
                continue

            # Pagamento da própria fatura não é gasto real nem receita —
            # é só o registro administrativo de quitação, frequentemente
            # duplicado (boleto + confirmação de recebimento pelo mesmo valor).
            desc_lower_check = descricao.lower()
            if any(p in desc_lower_check for p in ["pagamento de fatura", "pagamento recebido", "pagto fatura", "pag fatura",
                                                   "pagamento com saldo"]):
                logger.info(f"Ignorando pagamento de fatura (não é gasto real): {descricao}")
                continue
            # No cartão, um CRÉDITO que começa com "pagamento" é a quitação da fatura (Itaú: "PAGAMENTO COM SALDO",
            # "PAGAMENTO EFETUADO"...). Não é estorno: se entrasse, abateria os gastos do mês como se fosse devolução.
            if eh_credito and (tx.get("type") or "").upper() == "CREDIT" and desc_lower_check.startswith(("pagamento", "pagto", "pgto")):
                logger.info(f"Ignorando crédito de pagamento de fatura no cartão: {descricao}")
                continue

            moeda = tx.get("currencyCode", "BRL")
            if moeda != "BRL" and tx.get("amountInAccountCurrency") is not None:
                raw_amount = float(tx["amountInAccountCurrency"])
                logger.info(f"Conversão de moeda: {tx['amount']} {moeda} -> {raw_amount} BRL ({descricao})")
            else:
                if moeda != "BRL":
                    logger.warning(f"Transação em {moeda} sem amountInAccountCurrency — gravando valor bruto sem conversão: {tx}")
                raw_amount = float(tx["amount"])

            tipo_pluggy = (tx.get("type") or "").upper()
            # Para transações que não são de crédito, o sinal do valor é mais confiável que o campo 'type'.
            # Valores positivos são receitas (income), negativos são despesas (expense).
            if not eh_credito:
                tipo = "income" if raw_amount > 0 else "expense"
            elif tipo_pluggy == "DEBIT":
                tipo = "expense"
            elif tipo_pluggy == "CREDIT":
                tipo = "income"
            else:
                tipo = "expense" # Assume despesa como padrão para crédito sem tipo

            # C6 manda o type invertido nas tarifas: "Estorno Tarifa" vem como DEBIT e "Tarifa/Anuidade" como CREDIT.
            # No cartão, a descrição manda: estorno é crédito (abate a fatura), tarifa/anuidade é gasto.
            if eh_credito:
                if "estorno" in desc_lower_check:
                    tipo = "income"
                elif desc_lower_check.startswith(("tarifa", "anuidade")):
                    tipo = "expense"

            # Quitação de fatura pela conta corrente: o gasto já está nas compras do cartão.
            if tipo == "expense" and not eh_credito:
                try:
                    if await _quita_fatura(descricao, abs(raw_amount), (tx.get("date") or tx.get("transactionDate", ""))[:10]):
                        logger.info(f"Ignorando pagamento de fatura do cartão (valor e banco conferem): {descricao}")
                        continue
                except Exception as e:
                    logger.warning(f"Não consegui checar se '{descricao}' quita fatura ({e}); mantendo o lançamento.")

            categoria_pluggy = tx.get("category")
            categoria_dica = CATEGORIA_PLUGGY_PARA_PT.get(categoria_pluggy)

            preparadas.append({
                "tx": tx, "descricao": descricao, "raw_amount": raw_amount,
                "tipo": tipo, "categoria_dica": categoria_dica, "is_forecast": is_forecast,
                "mcc": credit_card_metadata.get("payeeMCC"),
                "eh_credito": eh_credito, "purchase_date_str": purchase_date_str,
                "ciclo_info": ciclo_info,
                "installment_number": credit_card_metadata.get("installmentNumber"),
                "installment_total": credit_card_metadata.get("totalInstallments"),
            })

        # ── Fase 1.5: descarta o que já está no banco ANTES de classificar ───
        # A janela é de 105 dias (45 atrás + 60 à frente): sem isso, cada
        # sincronização reclassificava (e pagava LLM) por centenas de lançamentos
        # que o banco depois rejeitava como duplicados.
        try:
            ids_existentes = db.filtrar_transacoes_existentes(
                user_phone,
                list({str(i["tx"]["id"]).strip().lower() for i in preparadas if i["tx"].get("id")}),
            )
        except Exception as e:
            logger.warning(f"Pré-filtro de duplicadas falhou ({e}); o índice único do banco segue como defesa.")
            ids_existentes = set()
        # Lançamentos antigos (importados antes da migration 005) não têm account_id e, por já
        # existirem, eram descartados aqui sem nunca receber o cartão. Preenche só o que está vazio.
        if account_id and ids_existentes:
            existentes_orig = [str(i["tx"]["id"]) for i in preparadas
                               if str(i["tx"].get("id") or "").strip().lower() in ids_existentes]
            try:
                # Os antigos também foram atribuídos à fatura pelo dia de corte fixo. Reatribui pela
                # régua real do banco (só os sem cartão; com creditCardDate ficam).
                alvo_fatura = {str(i["tx"]["id"]).strip().lower(): i for i in preparadas
                               if i.get("ciclo_info") is not None and i["eh_credito"]
                               and not i["tx"].get("creditCardDate")}
                if alvo_fatura and not billing_date_override:
                    for k in range(0, len(existentes_orig), 100):
                        gravados = (db.get_db().table("finbot_expenses")
                                    .select("pluggy_transaction_id, billing_date, account_id, is_forecast")
                                    .in_("pluggy_transaction_id", existentes_orig[k:k + 100]).execute().data or [])
                        for r in gravados:
                            # só mexe no que é desta conta (ou ainda sem conta) e cuja fatura difere da régua real
                            if r.get("account_id") not in (None, account_id):
                                continue
                            it = alvo_fatura.get(str(r["pluggy_transaction_id"]).strip().lower())
                            if not it:
                                continue
                            alvo = it["ciclo_info"][0].mes_ref.isoformat()
                            # Fatura certa E já fechada/aberta como antes: nada a fazer. Se só a "previsão" mudou (a fatura
                            # fechou desde o último sync), atualiza o is_forecast — antes ele ficava true para sempre.
                            if str(r.get("billing_date") or "")[:10] == alvo and bool(r.get("is_forecast")) == bool(it["is_forecast"]):
                                continue
                            (db.get_db().table("finbot_expenses")
                             .update({"billing_date": alvo, "is_forecast": it["is_forecast"]})
                             .eq("pluggy_transaction_id", r["pluggy_transaction_id"]).execute())
            except Exception as e:
                logger.warning(f"Não consegui reatribuir a fatura dos lançamentos antigos ({e})")
            try:
                for k in range(0, len(existentes_orig), 100):
                    (db.get_db().table("finbot_expenses").update({"account_id": account_id})
                     .in_("pluggy_transaction_id", existentes_orig[k:k + 100]).is_("account_id", "null").execute())
            except Exception as e:
                logger.warning(f"Não consegui preencher account_id dos lançamentos antigos ({e})")
        preparadas = [i for i in preparadas
                      if str(i["tx"].get("id") or "").strip().lower() not in ids_existentes]
        if not preparadas:
            return "✅ Seu extrato está atualizado. Nenhuma transação nova detectada.", None

        # ── Fase 2: classifica em paralelo — agrupado por merchant ÚNICO ─────
        # Merchants repetidos no mesmo lote (comum: assinaturas, mercado
        # frequentado, etc.) categorizam só UMA vez cada, evitando chamadas
        # redundantes à LLM/keyword quando duas ocorrências do mesmo merchant
        # são processadas em paralelo antes da primeira salvar o aprendizado.
        semaforo = asyncio.Semaphore(8)

        async def _classificar_uma(descricao: str, categoria_dica: str | None,
                                   valor: float | None, data: str | None, mcc=None) -> Decisao:
            async with semaforo:
                try:
                    fallback = mcc_mod.por_mcc(mcc)   # MCC da bandeira: tipo do estabelecimento, mais confiável que a categoria da Pluggy
                    if fallback is None and categoria_dica:
                        fallback = traduzir(categoria_dica, "Outros")   # dica da Pluggy na taxonomia v2
                    return await classificar(user_phone, descricao, fallback=fallback, valor=valor, data=data)
                except Exception as e:
                    logger.warning(f"Falha ao classificar '{descricao}': {e}")
                    return Decisao(*A_CLASSIFICAR, "revisar", 0.0, normalizar_merchant(descricao), [])

        def _chave_grupo(item: dict) -> str:
            # Marketplace: a decisão depende da descrição exata.
            # Demais: "PADARIA X 123" e "PADARIA X 456" são o mesmo estabelecimento.
            d = item["descricao"]
            return _normalize(d) if familia_ambigua(d) else normalizar_merchant(d)

        grupos: dict[str, list[int]] = {}
        for idx, item in enumerate(preparadas):
            if item["tipo"] == "income":   # receita: regra fixa em "Receitas", sem IA e sem pergunta
                continue
            grupos.setdefault(_chave_grupo(item), []).append(idx)

        chaves_unicas = list(grupos.keys())
        resultados_unicos = await asyncio.gather(*[
            _classificar_uma(preparadas[grupos[c][0]]["descricao"], preparadas[grupos[c][0]]["categoria_dica"],
                             preparadas[grupos[c][0]]["raw_amount"], preparadas[grupos[c][0]]["purchase_date_str"],
                             preparadas[grupos[c][0]].get("mcc"))
            for c in chaves_unicas
        ])

        resultados: list[Decisao] = [None] * len(preparadas)
        for chave, decisao in zip(chaves_unicas, resultados_unicos):
            for idx in grupos[chave]:
                resultados[idx] = decisao
        for idx, item in enumerate(preparadas):
            if item["tipo"] == "income":
                resultados[idx] = classificar_receita(item["descricao"])

        # ── Fase 3: monta as linhas para inserção ────────────────────────────
        cache_sub_id: dict[str, int | None] = {}
        for item, dec in zip(preparadas, resultados):
            tx, descricao, raw_amount, tipo = item["tx"], item["descricao"], item["raw_amount"], item["tipo"]
            categoria_pt, subcategoria_pt = dec.categoria, dec.subcategoria
            if subcategoria_pt not in cache_sub_id:
                cache_sub_id[subcategoria_pt] = (
                    db.get_subcategory_id_by_name(subcategoria_pt) if subcategoria_pt != "Outros" else None)
            subcategory_id = cache_sub_id[subcategoria_pt]

            # 💡 AQUI É ONDE O OVERRIDE É APLICADO:
            if billing_date_override:
                billing_date_calculada = billing_date_override
            else:
                # Lógica normal de cálculo por dia de corte caso nenhum mês tenha sido informado
                billing_date_calculada = tx.get("creditCardDate")
                installment_number = item.get("installment_number")
                if not billing_date_calculada and item["eh_credito"] and item["purchase_date_str"]:
                    try:
                        data_ref = date.fromisoformat(item["purchase_date_str"])
                        if item.get("ciclo_info") is not None:
                            # Régua real do banco, também para parcelas 2+: a data que a Pluggy dá à parcela cai
                            # DENTRO do ciclo que a cobra (a soma bate com o total da fatura fechada).
                            billing_date_calculada = item["ciclo_info"][0].mes_ref.isoformat()
                        elif installment_number and installment_number > 1:
                            billing_date_calculada = date(data_ref.year, data_ref.month, 1).isoformat()
                        else:
                            billing_date_calculada = self._mes_vencimento_fatura(data_ref, dia_corte).isoformat()
                    except ValueError:
                        pass
                billing_date_calculada = (billing_date_calculada or item["purchase_date_str"] or tx.get("date") or tx.get("transactionDate", ""))[:10]
                if tipo == "income" and not item["eh_credito"]:
                    # Salário de fim de mês pode contar no mês seguinte (FINFLOW_RECEITA_CORTE; só para quem está configurado)
                    from app.competencia import billing_receita
                    billing_date_calculada = billing_receita(
                        user_phone, subcategoria_pt, (tx.get("date") or tx.get("transactionDate", ""))[:10], billing_date_calculada)

            # BUG CORRIGIDO: 'installmentNumber'/'totalInstallments' eram lidos da
            # Pluggy (usados só pra calcular billing_date_calculada acima), mas
            # nunca gravados na linha final — por isso compras parceladas nunca
            # mostravam o indicativo "(N/T)" na fatura, mesmo sincronizando certo.
            installment_of_final = item.get("installment_number")
            installment_total_final = item.get("installment_total")
            row = {
                "user_phone": user_phone,
                "amount": abs(raw_amount),
                "category": categoria_pt,
                "subcategory": subcategoria_pt,
                "description": descricao,
                "pluggy_transaction_id": tx.get("id"),
                "transaction_type": tipo,
                # BUG CORRIGIDO: antes usava o campo bruto da Pluggy (paymentMethod,
                # ex: "PIX", "TED", "OTHER") direto como payment_method — que quase
                # nunca vira "credito" depois do .lower(), mesmo pra transações de
                # cartão de crédito de verdade. Isso as tornava invisíveis pro
                # consultar_fatura, que filtra estritamente por payment_method =
                # "credito". Usa a flag 'eh_credito' já calculada acima (considera
                # creditCardMetadata), que é o sinal correto.
                "payment_method": "credito" if item["eh_credito"] else "debito",
                "purchase_date": (tx.get("date") or tx.get("transactionDate", ""))[:10],
                "billing_date": billing_date_calculada,
                "is_forecast": item["is_forecast"],
                "account_id": account_id,
                "merchant_key": dec.merchant_key,
                # Receita só entra na fila quando a regra pede (Pix/TED de pessoa: reembolso, presente ou renda?)
                "review_status": "auto" if tipo == "income" and dec.status != "revisar" else dec.status,
                "confidence": dec.confidence,
            }
            if installment_of_final and installment_total_final and installment_total_final > 1:
                row["installment_of"] = installment_of_final
                row["installment_total"] = installment_total_final
            if subcategory_id:
                row["subcategory_id"] = subcategory_id
            if row["transaction_type"] == "income" and row["payment_method"] != "credito":
                from app import creditos_futuros as cf
                if row["purchase_date"] and row["purchase_date"] > cf.hoje_sp().isoformat():
                    # Crédito agendado (salário, INSS): o banco pode pagar antes e com outro id/descrição, e aí ficariam
                    # dois lançamentos. Só entra quando a data chega; o Fluxo projeta pela recorrência.
                    continue
            rows.append(row)
            
        # Cartão (por padrão de todos, inclusive o dono): só entra o que ainda pesa em fatura aberta/futura (inclui parcelas
        # de compras antigas e as compras do ciclo aberto), sem despejar faturas já fechadas.
        # Piso = 1ª fatura já importada deste cartão; se não há nenhuma, a última fatura fechada.
        if account_id and not _cartao_historico_completo(user_phone) and any(r["payment_method"] == "credito" for r in rows):
            piso = None
            try:
                ja = (db.get_db().table("finbot_expenses").select("billing_date")
                      .ilike("user_phone", db._q(user_phone)).eq("account_id", account_id)
                      .order("billing_date").limit(1).execute().data or [])
                if ja and ja[0].get("billing_date"):
                    piso = str(ja[0]["billing_date"])[:10]
            except Exception as e:
                logger.warning(f"Não consegui ler o piso de fatura do cartão ({e}).")
            if piso is None:
                piso = fat.piso_cartao_novo(ciclos, date.today())   # última fatura fechada + a aberta + parcelas futuras
            if piso:
                antes = len(rows)
                rows = fat.aplicar_piso_fatura(rows, piso)
                if len(rows) != antes:
                    logger.info(f"Cartão {account_id}: {antes - len(rows)} lançamento(s) de faturas anteriores a {piso} não importados.")

        _deduplicar_salarios(user_phone, rows)
        _limpar_creditos_futuros(user_phone, rows)

        # Contar ANTES: inserir_gastos_em_lote criptografa user_phone dentro das rows.
        n_revisar = sum(1 for r in rows if r["review_status"] == "revisar")
        n_auto = len(rows) - n_revisar

        inseridos = db.inserir_gastos_em_lote(rows)
        logger.info(f"Sincronização finalizada: {inseridos} novas transações inseridas.")

        if inseridos == -1:
            return "❌ Tive um problema ao salvar suas transações. Tente sincronizar novamente.", None
        if inseridos == 0:
            return "✅ Seu extrato está atualizado. Nenhuma transação nova detectada.", None

        resumo = f"📌 *Novas transações encontradas:* {inseridos} lançamentos registrados."
        if bill_id_fatura_fechada:
            resumo += " (última fatura fechada)"
        if n_revisar:
            resumo += f"\n✨ {n_auto} já classificados sozinhos · 🤔 {n_revisar} para você confirmar (sem pressa)."
        else:
            resumo += "\n✨ Tudo classificado automaticamente."

        # Só puxa a conversa se ESTA sincronização gerou dúvidas; as antigas ficam em "revisar".
        if n_revisar and iniciar_revisao:
            try:
                pergunta = revisao.iniciar(user_phone)
                if pergunta:
                    resumo += "\n\n" + pergunta
            except Exception as e:
                logger.error(f"Falha ao iniciar revisão após sincronização: {e}")
        return resumo, rows
