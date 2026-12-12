# Painel de licenças

Controla quem pode usar o Boa Safra Acesso Remoto. Cada computador precisa de um
**serial** ativado; o serial fica preso àquele computador e vale **1 ano** (ou o
prazo que você definir). Sem licença válida, o aplicativo abre, mas não aceita
nem faz conexões remotas.

O painel também guarda a **marca de cada cliente** (nome, empresa, logos) e gera,
pelo GitHub Actions, um instalador do Windows inteiro com a marca dele.

## Como funciona

```
 cliente (app)                         painel                       GitHub Actions
 ─────────────                         ──────                       ──────────────
 digita o serial ──── /api/v1/activate ──▶ vincula ao computador,
                                          começa a contar 1 ano
                 ◀── status assinado ───  (Ed25519)
 guarda o status
 a cada 1 hora  ──── /api/v1/validate ──▶ ativa? vencida? revogada?
                 ◀── status assinado ───
                                          Marcas → Gerar instalador ──▶ baixa o pacote da marca,
                                                                        troca nomes e ícones,
                                                                        publica MSI + EXE
```

- **Validação somente online.** O serviço do app pergunta ao painel a cada hora.
  Se o painel ficar inacessível, a última resposta vale por até **24 horas**;
  depois disso o computador fica bloqueado até conseguir verificar de novo.
- **Respostas assinadas.** O painel assina cada resposta com a sua chave
  Ed25519, e o app só aceita as que conferem com a chave pública embutida no
  build e citam aquele serial e aquele computador. Copiar a configuração de uma
  máquina para outra não funciona, e um servidor falso não libera nada.
- **Bloqueio.** Sem licença, o computador recusa quem tenta acessá-lo
  ("o computador remoto não tem uma licença válida") e não inicia conexões.
  O aviso de vencimento aparece 30 dias antes.

## Instalação

Requer Docker e um domínio com HTTPS, porque os clientes e o GitHub Actions
acessam o painel pela internet.

```bash
cd license-panel
cp .env.example .env      # preencha senha, domínio e (opcional) GitHub
docker compose --profile https up -d --build
```

O perfil `https` sobe um Caddy que emite o certificado sozinho; para isso o DNS de
`PANEL_DOMAIN` precisa apontar para o servidor e as portas 80/443 precisam estar
abertas. Se você já tem Nginx/Traefik, suba só o painel (`docker compose up -d`)
e encaminhe para `127.0.0.1:8000`, ajustando `PANEL_TRUSTED_PROXIES`.

Pode rodar no mesmo servidor do `hbbs`/`hbbr`.

### Primeiro acesso

1. Entre em `https://seu-dominio` com `PANEL_ADMIN_USER` / `PANEL_ADMIN_PASSWORD`
   e troque a senha em **Configurações**.
2. Em **Configurações**, copie a **chave pública** e o endereço do painel.
3. Coloque os dois no build padrão, por um destes caminhos:
   - nas **variáveis do repositório** no GitHub (*Settings → Secrets and variables
     → Actions → Variables*): `BOASAFRA_LICENSE_PUBLIC_KEY` e
     `BOASAFRA_LICENSE_SERVER` (recomendado: não precisa de commit);
   - ou em `src/branding.rs`, nas constantes `LICENSE_PUBLIC_KEY` e
     `LICENSE_SERVER`.
4. Gere um novo instalador. **Um build sem a chave bloqueia tudo** e mostra
   "Esta versão não tem servidor de licenças configurado".

> A chave privada fica em `/data/license_signing_key`, no volume
> `license-data`. **Faça backup do volume.** Se a chave se perder, todos os
> clientes precisam ser recompilados e reinstalados com a chave nova.

## Uso no dia a dia

| Tarefa | Onde |
| --- | --- |
| Cadastrar cliente | **Clientes** → Novo cliente |
| Gerar seriais | página do cliente → *Gerar seriais* (quantidade, validade, início na ativação ou hoje) |
| Ver vencimentos | **Início** mostra as que vencem em 30 dias e as vencidas |
| Renovar | página da licença → *Renovar* (soma 365 dias ao vencimento atual) |
| Mudar a data | página da licença → *Definir vencimento* |
| Bloquear um computador | página da licença → *Revogar* (vale na próxima verificação, até 1 hora) |
| Trocar o computador do cliente | página da licença → *Trocar de computador*: o antigo é bloqueado e o serial pode ser ativado no novo |
| Exportar | **Licenças** → Exportar CSV (abre no Excel) |
| Auditoria | **Eventos**, e o histórico na página de cada licença |
| Cobrar e receber | página do cliente → *Cobrar* → envie o link ao cliente (veja *Cobranças e pagamentos*) |

No computador do cliente: na tela inicial aparece o quadro **Licença**; clique em
**Ativar licença** e digite o serial. No Android, fica em *Configurações →
Licença*.

## Cobranças e pagamentos

Na página do cliente, **Cobrar** cria uma cobrança de **seriais novos** ou da
**renovação** das licenças marcadas, com o valor total. O painel mostra um link
(`PANEL_PUBLIC_URL/pagar/...`) para enviar ao cliente. Nesse link, sem login, o
cliente **escolhe como pagar** entre as formas configuradas:

| Forma | Como o cliente paga | Confirmação |
| --- | --- | --- |
| Pix (`manual`) | Pix copia e cola na chave `PIX_KEY` | você, em **Cobranças** → *Marcar como paga* |
| Mercado Pago | Pix, cartão, boleto ou saldo, na página do Mercado Pago | automática |
| PayPal | saldo PayPal ou cartão, na página do PayPal | automática |
| PicPay | QR Code lido no app PicPay | automática |

Confirmado o pagamento, os seriais são gerados (ou as licenças renovadas) e
aparecem na mesma página do link. Se o cliente trocar de forma, a cobrança
anterior é conferida: se já tinha sido paga, vale; se não, é cancelada (o PicPay
só cancela QR Code não pago, nunca estorna).

A página do link aparece em português e em inglês, chinês simplificado, hindi,
espanhol, árabe (da direita para a esquerda), francês, bengali e russo: o idioma
vem de `?lang=xx` (guardado num cookie), senão do navegador, senão português, e
pode ser trocado no seletor da página. As traduções ficam em
`panel/i18n/<código>.json`, com o texto em português como chave; texto sem
tradução sai em português. O painel administrativo continua só em português.

Quando o PayPal é oferecido, a página mostra também o valor aproximado na moeda
do idioma (USD; EUR em espanhol e francês; CNY em chinês; INR em hindi, com USD
ao lado). É só exibição: o pedido no PayPal continua em reais e o PayPal converte
pela cotação dele. As cotações de referência do BCE vêm da Frankfurter
(`api.frankfurter.dev`, sem chave; a consulta leva só os códigos das moedas) e
ficam 6 horas em memória; se a consulta falhar, a conversão não aparece.

A notificação de cada gateway só dispara a conferência: o status, o valor e a
cobrança são sempre lidos na API do gateway. Para não depender só dela, a página
do link confere o pagamento ao ser aberta, e **Cobranças → Conferir pagamentos**
confere todas as pendentes.

**Os gateways precisam alcançar o painel pela internet, com HTTPS.** Numa
instalação de rede local, publique só as páginas de pagamento com
`deploy/rede-local/publicar-internet.ps1` (grava `PAY_PUBLIC_URL`), ou use apenas
o Pix (`PAY_METHODS=manual`).

Webhooks a cadastrar em cada gateway:

| Gateway | URL | Onde |
| --- | --- | --- |
| Mercado Pago | `PANEL_PUBLIC_URL/webhooks/pagamento/mercadopago` | Suas integrações → aplicação → Webhooks, evento *Pagamentos*; a *assinatura secreta* vai em `MERCADOPAGO_WEBHOOK_SECRET` |
| PayPal | `PANEL_PUBLIC_URL/webhooks/pagamento/paypal` | developer.paypal.com → app → Webhooks, eventos `CHECKOUT.ORDER.APPROVED` e `PAYMENT.CAPTURE.COMPLETED`; o id do webhook vai em `PAYPAL_WEBHOOK_ID` |
| PicPay | `PANEL_PUBLIC_URL/webhooks/pagamento/picpay` | painel-empresas.picpay.com → Ajustes → Meu checkout → URL de notificação; o token mostrado vai em `PICPAY_WEBHOOK_TOKEN` |

O PicPay exige CPF/CNPJ e e-mail no cadastro do cliente. O endereço do sandbox
do PicPay (`ecommerce-api.svcp.ppay.me`) foi tirado da documentação; confirme-o
na homologação.

## Marcas por cliente (white-label)

1. **Marcas → Nova marca**: identificador (uma palavra, ex. `AcmeRemoto`), nome
   exibido (`Acme Acesso Remoto`), empresa, cor e os logos para fundo claro e
   escuro (SVG ou PNG). O ícone quadrado é opcional: sem ele, o ícone é recortado
   do logo, a parte à esquerda do maior espaço vazio entre símbolo e texto.
2. Na página do cliente, escolha a marca em **Marca do instalador**.
3. Na página da marca, **Gerar instalador**. O painel dispara o workflow
   `brand-build.yml` no GitHub; em cerca de 1 hora o MSI e o EXE aparecem em
   *Releases*, e a página da marca mostra o link.

O que muda no instalador de marca: nome do executável (`acmeremoto.exe`), do
serviço do Windows, da pasta de configuração e do link `acmeremoto://`, nome
exibido no atalho, na janela e em *Adicionar/remover programas*, fabricante,
ícones e as imagens do instalador. Ele já sai apontando para este painel e com a
chave pública dele.

Para isso o painel precisa de:

- `PANEL_PUBLIC_URL` com `https://` (o GitHub baixa o pacote da marca dali);
- `GITHUB_REPO` e `GITHUB_TOKEN`: um token *fine-grained* com acesso só ao
  repositório e permissão **Actions: Read and write**.

Atenção: o repositório é **público**, então as execuções e as releases (com os
instaladores e logos de cada marca) ficam visíveis para qualquer pessoa. Se isso
for um problema, torne o fork privado antes de gerar instaladores de marca.

Hoje o build de marca gera o instalador do **Windows** (x64 e ARM64). As demais
plataformas continuam com a marca padrão.

O mesmo rebrand pode ser feito à mão, num clone descartável:

```bash
pip install cairosvg pillow numpy
python3 res/branding/apply_brand.py pacote-da-marca.zip   # ou uma pasta com brand.json + logos
```

## Configuração

| Variável | Para quê |
| --- | --- |
| `PANEL_ADMIN_USER`, `PANEL_ADMIN_PASSWORD` | usuário criado no primeiro início |
| `PANEL_PUBLIC_URL` | endereço público, embutido nos instaladores de marca |
| `PANEL_DOMAIN` | domínio do Caddy (perfil `https`) |
| `PANEL_TRUSTED_PROXIES` | quantos proxies reversos estão na frente (para o IP real nos logs e limites) |
| `PANEL_VALIDITY_DAYS` | validade padrão dos seriais (365) |
| `PANEL_TZ` | fuso das datas na tela (`America/Sao_Paulo`) |
| `GITHUB_REPO`, `GITHUB_TOKEN`, `GITHUB_REF`, `GITHUB_WORKFLOW` | builds de marca |
| `PANEL_SECURE_COOKIES` | `0` só para testar sem HTTPS |
| `PANEL_SECRET_KEY`, `PANEL_SIGNING_KEY` | opcionais; por padrão gerados e guardados em `/data` |
| `PAY_METHODS` | formas que o cliente pode escolher, ex.: `manual,mercadopago,paypal,picpay`; só aparecem as que têm credenciais (padrão `manual`) |
| `PAY_REF_PREFIX` | prefixo da referência enviada aos gateways (`BS-12`); use outro num painel de testes que use a mesma conta |
| `PAY_DUE_DAYS` | prazo do link de pagamento, em dias (7) |
| `PAY_PUBLIC_URL` | endereço HTTPS dos links de pagamento e dos webhooks, quando difere de `PANEL_PUBLIC_URL` (ex.: painel só na rede local com as páginas de pagamento publicadas; veja `deploy/rede-local/publicar-internet.ps1`) |
| `PIX_KEY`, `PIX_NAME`, `PIX_CITY` | Pix copia e cola |
| `MERCADOPAGO_ACCESS_TOKEN`, `MERCADOPAGO_WEBHOOK_SECRET` | Mercado Pago (Checkout Pro) |
| `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, `PAYPAL_ENV`, `PAYPAL_WEBHOOK_ID` | PayPal; `PAYPAL_ENV` é `sandbox` ou `producao` |
| `PICPAY_CLIENT_ID`, `PICPAY_CLIENT_SECRET`, `PICPAY_ENV`, `PICPAY_WEBHOOK_TOKEN`, `PICPAY_EXPIRY_MIN` | PicPay Checkout; `PICPAY_ENV` é `sandbox` ou `producao` |

## API

Os clientes chamam, com JSON
`{"serial", "machine", "id", "hostname", "platform", "version", "app"}`:

- `POST /api/v1/activate`: vincula o serial ao computador, se ainda estiver livre;
- `POST /api/v1/validate`: só confere;
- `GET /api/v1/health`.

A resposta é `{"state", "token"}`, em que `token` é o base64 de
`assinatura || JSON` com `serial`, `machine`, `state` (`active`, `expired`,
`revoked`, `bound_elsewhere`, `invalid`), `customer`, `expires_at` e
`checked_at`. `machine` é o SHA-256 do identificador da máquina com o nome do
app, não o identificador em si. Limite: 30 requisições por minuto por IP.

## Desenvolvimento

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
PANEL_DATA_DIR=./data PANEL_ADMIN_PASSWORD=dev PANEL_SECURE_COOKIES=0 flask --app wsgi run
```
