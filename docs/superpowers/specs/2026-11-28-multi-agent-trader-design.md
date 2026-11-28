# Design: sistema multi-agente de trading cripto com previsão e app local

Data: 2026-11-28 · Pedido por: lauro · Base: PR #4 (`self_evolving_trader/`)

## 1. Intenção e porquê

O objetivo do lauro é **ganhar dinheiro real** com cripto através de um sistema de agentes
autónomos. Começa em paper trading (preços reais, dinheiro simulado) mas tem de estar
**pronto para live** sem reescrita: mudar para live é uma decisão de configuração e de
aprovação, não de código.

Três coisas pedidas que o PR #4 ainda não tem:

1. **Agentes com identidade e permissões**: quem é cada agente e o que pode fazer.
2. **Previsão com IA** ("AI-enhanced prediction markets"): agentes que produzem
   probabilidades sobre o mercado, pontuadas pelo acerto real.
3. **App local ao vivo**, nativa, sem browser.

## 2. Objetivos, não-objetivos, anti-objetivos

**Objetivos**
- Separar o ciclo atual em agentes com nome, carta de permissões e mensagens auditáveis.
- Permissões aplicadas pelo código (capacidades), não só descritas em texto.
- Previsores probabilísticos com pontuação contínua (Brier score) e pesos que seguem o acerto.
- App desktop PySide6 com estado ao vivo, controlo (arrancar, parar, interruptor de emergência) e visibilidade de cada agente.
- Caminho para live com portões explícitos e visíveis na app.
- Manter os 266 testes atuais a passar (o comportamento de trading existente não regride).

**Não-objetivos (por agora)**
- Alavancagem, margem, futuros, shorts (`allow_short` continua `false`).
- Apostar em mercados do Polymarket. O Polymarket é só **fonte de informação**.
- Alojamento na cloud ou acesso remoto à app.

**Anti-objetivos (falha mesmo que "funcione")**
- Um LLM ou qualquer agente que não seja o Executor conseguir enviar ordens.
- Uma ordem que não passou pelo Oficial de Risco.
- Passar para live automaticamente, ou por um valor por omissão.
- Apresentar resultados de backtest como lucro esperado.
- Um previsor sem histórico de acerto influenciar dinheiro (ver §5.3, modo sombra).

## 3. Restrições

- Núcleo continua **só com a biblioteca padrão** do Python. `ccxt` opcional (live/outras
  exchanges). A app é um extra opcional: `pip install .[app]` → `PySide6`, `pyqtgraph`.
- SQLite (Brain 1) continua a ser a **única fonte de verdade**. A app lê-o; não guarda estado próprio.
- Tem de funcionar em Windows (o README do PR #4 já assume PowerShell).
- Chaves da exchange e da Anthropic só por variáveis de ambiente, nunca na config nem na base de dados.

## 4. Abordagens consideradas

**App (escolhida pelo lauro):** PySide6 + pyqtgraph. Alternativas: Tkinter (zero
dependências mas gráficos fracos) e pywebview (bonita mas é um motor de browser, contra o
pedido "não browser").

**Arquitetura dos agentes (minha escolha, a confirmar com o documento):**
- **A. Agentes como camada sobre os módulos existentes, num só processo, com barramento de mensagens persistido em SQLite.** Escolhida: reaproveita `rules`, `risk`, `broker`, `brain` e `evolution` sem os reescrever, mantém os testes, e o barramento dá auditoria e alimenta a app.
- B. Cada agente num processo separado (filas/sockets). Rejeitada: mais modos de falha (agentes dessincronizados a mexer em dinheiro), sem ganho real a esta escala.
- C. Framework externo (AutoGen, CrewAI, LangGraph). Rejeitada: dependências pesadas, LLM no caminho crítico das ordens, e dificulta impor permissões no código.

**Processo da app vs. motor:** o motor corre num **processo separado** que a app arranca e
vigia. A app lê a SQLite e envia comandos por uma tabela de controlo. Se a app fechar ou
falhar, o bot continua (ou para, se o lauro escolher "parar ao fechar"). Um motor dentro da
app (QThread) foi rejeitado porque um crash da interface derrubaria o bot com posições abertas.

## 5. O design

### 5.1 Os agentes (quem são e o que podem fazer)

Cada agente tem uma `Charter`: nome, papel, `can` (capacidades concedidas) e `cannot`
(proibições explícitas, só documentais). As capacidades são objetos que o orquestrador
entrega na construção. Um agente sem a capacidade não tem referência ao recurso, logo não
o pode usar.

| Agente | Papel | Pode | Não pode |
|---|---|---|---|
| **Batedor** (Scout) | Recolhe velas fechadas, saúde dos dados | `read_market` | decidir, ordenar |
| **Previsores** (Forecasters, vários) | Dão `P(subir)` num horizonte | `read_market`, `read_memory`, `call_llm` (só o de LLM), `read_external` (só o do Polymarket) | ordenar, ver saldo |
| **Agregador** (Forecast Desk) | Combina previsões por peso de acerto, resolve e pontua previsões antigas | `read_forecasts`, `write_scores` | ordenar |
| **Estratega** (Strategist) | Junta sinal do genoma campeão + previsão agregada + memória numa `Proposal` (direção, convicção, stop, alvo) | `read_market`, `read_memory`, `read_forecasts` | definir tamanho final, ordenar |
| **Oficial de Risco** (Risk Officer) | Aprova/veta e fixa o tamanho máximo. Pode parar tudo | `read_portfolio`, `veto`, `halt` | ordenar, desfazer um halt manual |
| **Executor** | Único que fala com a exchange. Só executa `OrderIntent` assinados pelo Risco | `place_order`, `reconcile` | escolher trades, alterar tamanhos para cima |
| **Evolucionista** (Evolver) | Faz evoluir genomas, promove só com prova fora da amostra | `read_history`, `promote_genome` | ordenar |
| **Auditor** | Verifica invariantes a cada ciclo (ordem sem aprovação, posições vs exchange, divergência live/backtest); pode pedir halt | `read_all`, `request_halt` | ordenar, aprovar |

Invariantes impostos em código e testados:
- Só o Executor recebe a referência ao `Broker`.
- O Executor só aceita um `OrderIntent` com `risk_approval_id` válido, emitido no mesmo ciclo, para o mesmo símbolo e lado, com `qty ≤ qty aprovada`.
- Um halt (do Risco, do Auditor ou do botão da app) bloqueia novas entradas. As saídas por stop continuam (nunca deixamos uma posição sem stop).
- Só uma pessoa, a partir da app ou da CLI, pode levantar um halt manual.

### 5.2 Barramento e ciclo

Mensagens tipadas (`dataclass`), todas gravadas numa tabela `agent_messages` (ts, ciclo,
remetente, tipo, símbolo, payload JSON):
`Observation → Forecast → AggregateForecast → Proposal → RiskVerdict → OrderIntent → Fill → AuditFinding`.

O `Orchestrator` substitui o corpo de `TradingAgent.cycle()` e corre os agentes por esta
ordem, por símbolo, uma vez por vela fechada. `TradingAgent` mantém a API pública
(`cycle`, `run`, `status`) e passa a delegar no orquestrador, para os testes existentes
continuarem válidos. Com os previsores todos em modo sombra, o comportamento tem de ser
**idêntico** ao do PR #4 (teste de paridade num histórico sintético fixo).

### 5.3 Previsão

Interface: `forecast(symbol, candles, now) -> Forecast(p_up, horizon_bars, source, rationale)`.
"Subir" = fecho daqui a `horizon_bars` acima do fecho atual mais o custo de ida e volta
(para "subir" significar "dar lucro depois de taxas"). Horizonte por omissão: 12 velas.

Previsores:
1. **Estatístico**: regressão logística online (stdlib) sobre os indicadores já calculados no `Frame`. Pode ser backtestado.
2. **Genoma**: converte a força do sinal do campeão em probabilidade (calibrada por histórico). Pode ser backtestado.
3. **Claude (LLM)**: resumo numérico do mercado + lições do Brain 2 → `p_up` em JSON. Opcional (`ANTHROPIC_API_KEY`), uma chamada por símbolo por vela com cache, timeout e orçamento diário de chamadas. Falha → abstém-se. **Não** pode ser backtestado (risco de o modelo "saber" o futuro dos dados históricos), por isso só ganha peso com previsões feitas ao vivo.
4. **Polymarket**: lê pela API pública (Gamma) os mercados cripto de preço que correspondem ao símbolo e horizonte (ex.: "BTC acima de X a data Y") e converte numa `p_up` aproximada. Abstém-se quando não houver mercado adequado ou liquidez suficiente. Só leitura.
   Os mercados do Polymarket resolvem em horas a meses, raramente no horizonte do bot. Por isso este previsor é pontuado no **seu próprio horizonte** e só entra na agregação quando esse horizonte estiver dentro de 2× do horizonte do bot. Fora disso, aparece na app como contexto (sentimento) sem influenciar ordens.

Agregação: média ponderada em log-odds; pesos por **Brier score** móvel de cada previsor
em previsões já resolvidas.
**Modo sombra:** um previsor novo tem peso 0 (é registado e pontuado mas não influencia)
até ter ≥ N=100 previsões resolvidas e Brier melhor que a referência ingénua (taxa-base de
subidas). Depois disso perde o peso automaticamente se piorar.

Como a previsão influencia o trade (no Estratega):
- Sem previsor ativo: igual ao PR #4.
- Com previsores ativos: entrada só se `p_up ≥ entry_threshold` (por omissão 0.55) a favor da direção do sinal. Tamanho multiplicado por `clamp(2·(p−0.5)/0.1, 0.5, 1.5)`. O Risco continua a ter a última palavra no tamanho.
- O limiar e o multiplicador entram como genes, para a evolução os afinar fora da amostra (só com previsores backtestáveis).

### 5.4 Prontidão para live

Já existe: `mode=live` + `CRYPTO_AGENT_CONFIRM_LIVE=I_UNDERSTAND_THE_RISK` + chaves + ccxt, arredondamento
ao step da exchange, reconciliação ao arrancar. Acrescenta-se:
- **Portão de prontidão** mostrado na app, com cada item verde/vermelho: ≥ 14 dias e ≥ 30 trades em paper, retorno em paper ≥ buy-and-hold, Auditor sem falhas em 7 dias, chaves sem permissão de levantamento (verificado pela API quando a exchange o permitir; senão, confirmação manual), limite de capital live definido.
- **Limite de capital live** (`live_capital_cap`): o bot só considera esse valor da conta, mesmo que haja mais.
- A app **não** troca para live sozinha. O lauro carrega em "Passar a live", escreve a frase de confirmação, e o motor reinicia em live. Se o portão não estiver verde, o botão fica desativado (a CLI continua a permitir, com aviso, para quem sabe o que faz).
- Teste de fumo live contra o **testnet** da Binance (`sandbox=True` no ccxt), opcional e sem dinheiro real.

### 5.5 App desktop (PySide6 + pyqtgraph)

`python -m crypto_agent app` (ou atalho). Atualiza a cada 1–2 s a partir da SQLite.

```
┌──────────────────────────────────────────────────────────────────────┐
│ ● PAPER   Equity 10 482 €  (+4.8%)  vs HODL +3.1%   Hoje −0.4%   [■ PARAR] [⛔ EMERGÊNCIA] │
├───────────────┬──────────────────────────────────────────────────────┤
│ Agentes       │  [Visão geral] [Mercados] [Previsões] [Trades] [Risco] [Live] │
│ ● Batedor  ok │                                                       │
│ ● Previsor×4  │   curva de equity + linha buy-and-hold                │
│ ● Estratega   │   velas por mercado com entradas/saídas e p_up        │
│ ● Risco  2 veto│                                                      │
│ ● Executor    │                                                       │
│ ● Auditor  ok │                                                       │
├───────────────┴──────────────────────────────────────────────────────┤
│ Feed: 14:05 Estratega→Risco BTC long conv 0.61 · Risco APROVOU 0.012 BTC · Executor FILL 64 210 │
└──────────────────────────────────────────────────────────────────────┘
```

- **Agentes**: cartão por agente com estado, última mensagem e a sua carta de permissões.
- **Previsões**: Brier por previsor, curva de calibração, peso atual e estado (sombra/ativo).
- **Risco**: utilização de cada limite e estado de halt.
- **Live**: o portão de prontidão e o botão de passagem.
- Comandos (parar, emergência, levantar halt, passar a live) escritos numa tabela `control_commands`, lidos pelo motor no início de cada ciclo e confirmados (ack) na mesma tabela. Emergência = halt + não abrir nada; opção "fechar todas as posições" pede confirmação.
- O dashboard HTML e o export Obsidian existentes ficam como estão.

## 6. Testes e verificação

- Os 266 testes existentes continuam a passar.
- Novos: permissões (agente sem capacidade não consegue ordenar; Executor rejeita intenção sem aprovação, expirada, ou com qty maior); paridade com o PR #4 com previsores em sombra; pontuação Brier e passagem sombra→ativo; Polymarket e LLM com respostas gravadas (sem rede); comandos de controlo; portão de live.
- App: teste de fumo com `QT_QPA_PLATFORM=offscreen` (abre, lê uma base de demo, desenha, envia um comando) e capturas de ecrã.
- Verificação final: `demo` sintético ponta a ponta e uma corrida curta em paper com dados reais (se a rede o permitir).

## 7. Decidido pelo lauro
- Objetivo: dinheiro real; começar em paper, pronto para live.
- App local nativa, não browser: PySide6 + gráficos ao vivo.
- Continuar a partir do PR #4.

## 8. Escolhas minhas (podem ser corrigidas)
- Arquitetura A (camada de agentes no mesmo processo, barramento em SQLite).
- Motor em processo separado da app.
- Polymarket só como fonte; Claude como previsor opcional; ambos em modo sombra até provarem valor.
- Horizonte 12 velas, limiar 0.55, N=100, critérios do portão de live em §5.4.
- Trabalho num ramo novo (`claude/multi-agent-trader`) por cima do ramo do PR #4.

## 9. Deixado a quem constrói
- Nomes exatos de módulos e tabelas, layout fino da app, cores.
- Features exatas da regressão logística.
- Como mapear os mercados do Polymarket (texto da pergunta → limiar e data).
