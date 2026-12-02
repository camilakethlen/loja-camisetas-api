import os
import uuid
import httpx
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import List, Optional
from supabase import create_client, Client

app = FastAPI(title="API Loja Camisetas")

from fastapi.middleware.cors import CORSMiddleware

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
ASAAS_API_KEY = os.environ.get("ASAAS_API_KEY", "")
ASAAS_URL = os.environ.get("ASAAS_URL", "https://sandbox.asaas.com/api/v3")
MELHOR_ENVIO_TOKEN = os.environ.get("MELHOR_ENVIO_TOKEN", "")
MELHOR_ENVIO_URL = os.environ.get("MELHOR_ENVIO_URL", "https://sandbox.melhorenvio.com.br/api/v2/me/shipment/calculate")
CEP_ORIGEM = os.environ.get("CEP_ORIGEM", "")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)


class FreteRequest(BaseModel):
    cep_destino: str
    quantidade_camisetas: int = 1


class EstampaItem(BaseModel):
    local_id: str
    local_nome: str
    arte_url: str
    observacao: Optional[str] = ""


class ItemPedido(BaseModel):
    modelo_id: str
    modelo_nome: str
    cor: str
    tamanho: str
    quantidade: int
    estampas: List[EstampaItem]


class PedidoRequest(BaseModel):
    cliente_nome: str
    cliente_cpf: str
    cliente_whatsapp: str
    cliente_email: Optional[str] = ""
    cep: str
    endereco_completo: str
    servico_frete: str
    valor_frete: float
    forma_pagamento: str  # PIX ou CREDIT_CARD
    itens: List[ItemPedido]


@app.get("/")
def home():
    return {"status": "online", "loja": "Camisetas Personalizadas"}


@app.get("/catalogo")
def obter_catalogo():
    modelos = supabase.table("modelos_camiseta").select("*").eq("ativo", True).execute().data
    estoque = supabase.table("estoque_liso").select("*").gt("quantidade", 0).execute().data
    locais = supabase.table("locais_estampa").select("*").execute().data
    return {
        "modelos": modelos,
        "estoque": estoque,
        "locais_estampa": locais,
    }


@app.post("/upload-arte")
async def upload_arte(file: UploadFile = File(...)):
    extensao = file.filename.split(".")[-1] if "." in file.filename else "png"
    nome_arquivo = f"{uuid.uuid4()}.{extensao}"
    conteudo = await file.read()

    supabase.storage.from_("artes-clientes").upload(
        path=nome_arquivo,
        file=conteudo,
        file_options={"content-type": file.content_type or "image/png"},
    )
    url_publica = supabase.storage.from_("artes-clientes").get_public_url(nome_arquivo)
    return {"arte_url": url_publica}


@app.post("/calcular-frete")
async def calcular_frete(dados: FreteRequest):
    cep_limpo = "".join(filter(str.isdigit, dados.cep_destino))
    if len(cep_limpo) != 8:
        raise HTTPException(status_code=400, detail="CEP inválido")

    peso_total = max(0.25 * dados.quantidade_camisetas, 0.25)
    altura_total = min(4 * dados.quantidade_camisetas, 30)

    payload = {
        "from": {"postal_code": CEP_ORIGEM},
        "to": {"postal_code": cep_limpo},
        "packages": [
            {
                "height": altura_total,
                "width": 25,
                "length": 30,
                "weight": peso_total,
            }
        ],
    }

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {MELHOR_ENVIO_TOKEN}",
        "User-Agent": "LojaCamisetas/1.0",
    }

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(MELHOR_ENVIO_URL, json=payload, headers=headers)
        if resp.status_code != 200:
            raise HTTPException(status_code=400, detail="Erro ao calcular frete no Melhor Envio")
        opcoes = resp.json()

    resultados = []
    for op in opcoes:
        if "error" not in op and op.get("price"):
            resultados.append({
                "id": op["id"],
                "nome": f"{op['name']} ({op['company']['name']})",
                "valor": float(op["price"]),
                "prazo_dias": op.get("delivery_time"),
            })
    return {"opcoes": resultados}


@app.post("/criar-pedido")
async def criar_pedido(pedido: PedidoRequest):
    modelos_db = {
        m["id"]: m
        for m in supabase.table("modelos_camiseta").select("*").execute().data
    }
    locais_db = {
        l["id"]: l
        for l in supabase.table("locais_estampa").select("*").execute().data
    }

    valor_produtos = 0.0
    itens_salvos = []

    for item in pedido.itens:
        if item.modelo_id not in modelos_db:
            raise HTTPException(status_code=400, detail="Modelo de camiseta inválido")

        ids_locais = [e.local_id for e in item.estampas]
        if "frente" in ids_locais and "peito" in ids_locais:
            raise HTTPException(
                status_code=400,
                detail="Não é permitido combinar estampa na Frente e no Peito na mesma camiseta.",
            )

        preco_unitario = float(modelos_db[item.modelo_id]["preco_base"])
        for est in item.estampas:
            if est.local_id in locais_db:
                preco_unitario += float(locais_db[est.local_id]["preco_adicional"])

        subtotal = preco_unitario * item.quantidade
        valor_produtos += subtotal
        itens_salvos.append({
            **item.model_dump(),
            "preco_unitario": preco_unitario,
            "subtotal": subtotal,
        })

    valor_total = round(valor_produtos + pedido.valor_frete, 2)
    cpf_limpo = "".join(filter(str.isdigit, pedido.cliente_cpf))

    headers_asaas = {
        "accept": "application/json",
        "content-type": "application/json",
        "access_token": ASAAS_API_KEY,
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        # 1. Busca ou cria cliente no Asaas
        busca = await client.get(f"{ASAAS_URL}/customers?cpfCnpj={cpf_limpo}", headers=headers_asaas)
        lista_clientes = busca.json().get("data", [])

        if lista_clientes:
            customer_id = lista_clientes[0]["id"]
        else:
            novo_cli = await client.post(
                f"{ASAAS_URL}/customers",
                json={
                    "name": pedido.cliente_nome,
                    "cpfCnpj": cpf_limpo,
                    "mobilePhone": "".join(filter(str.isdigit, pedido.cliente_whatsapp)),
                    "email": pedido.cliente_email or None,
                },
                headers=headers_asaas,
            )
            if novo_cli.status_code not in (200, 201):
                raise HTTPException(status_code=400, detail="Erro ao cadastrar cliente no Asaas")
            customer_id = novo_cli.json()["id"]

        # 2. Cria cobrança no Asaas (Pix ou Cartão via link oficial)
        billing_type = "PIX" if pedido.forma_pagamento == "PIX" else "CREDIT_CARD"
        cobranca = await client.post(
            f"{ASAAS_URL}/payments",
            json={
                "customer": customer_id,
                "billingType": billing_type,
                "value": valor_total,
                "dueDate": "2026-12-31",
                "description": f"Pedido Loja Camisetas - {pedido.cliente_nome}",
            },
            headers=headers_asaas,
        )
        if cobranca.status_code not in (200, 201):
            raise HTTPException(status_code=400, detail="Erro ao gerar cobrança no Asaas")

        dados_cobranca = cobranca.json()
        payment_id = dados_cobranca["id"]
        invoice_url = dados_cobranca.get("invoiceUrl")

        pix_payload = None
        pix_qr_base64 = None
        if billing_type == "PIX":
            qr_resp = await client.get(f"{ASAAS_URL}/payments/{payment_id}/pixQrCode", headers=headers_asaas)
            if qr_resp.status_code == 200:
                qr_data = qr_resp.json()
                pix_payload = qr_data.get("payload")
                pix_qr_base64 = qr_data.get("encodedImage")

    # 3. Salva pedido no Supabase
    registro = supabase.table("pedidos").insert({
        "cliente_nome": pedido.cliente_nome,
        "cliente_cpf": cpf_limpo,
        "cliente_whatsapp": pedido.cliente_whatsapp,
        "cliente_email": pedido.cliente_email,
        "cep": pedido.cep,
        "endereco_completo": pedido.endereco_completo,
        "itens": itens_salvos,
        "valor_produtos": valor_produtos,
        "valor_frete": pedido.valor_frete,
        "servico_frete": pedido.servico_frete,
        "valor_total": valor_total,
        "asaas_payment_id": payment_id,
        "status_pagamento": "AGUARDANDO_PAGAMENTO",
    }).execute()

    return {
        "pedido_id": registro.data[0]["id"],
        "valor_total": valor_total,
        "invoice_url": invoice_url,
        "pix_copia_cola": pix_payload,
        "pix_qr_base64": pix_qr_base64,
    }
