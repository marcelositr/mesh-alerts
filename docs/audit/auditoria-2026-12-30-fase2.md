# Auditoria 2026-12-30 — achados da Fase 2 corrigidos

Registro dos achados médios M3–M5 e dos baixos de config/código da
auditoria profunda de 2026-12-30 (commit auditado `a5338ea`), corrigidos
nesta branch sobre a Fase 1 já mergeada. Restam M9/M10 e os baixos de
repositório (topic, bot stale) para a Fase 3.

- **M3 — `boundaries.py` morto e hardcoded.** Módulo apagado; os testes
  que o importavam exercitam `region.py` (código de produção), com os
  municípios vindos do loader de config.
- **M4 — Dois loaders de config divergentes.** `inmet_config.py`
  apagado; CAP e INMET usam o mesmo `load_config` (mesmos padrões e
  validação de URL HTTPS, fuso horário, `uf` por município e
  intervalos). `uf` ausente herda a da região, então o `config.yaml`
  atual e configs antigos só-CAP continuam válidos; erro aponta a
  chave e o motivo. `inmet.horarios` substitui o padrão em vez de
  mesclar com ele.
- **M5 — Banco sem migração/retenção, durabilidade parcial.**
  Migrações versionadas com `PRAGMA user_version` (v1 tabelas
  originais; v2 formaliza `referenced_sent` e as colunas de prioridade,
  com backfill), testadas a partir de banco em formato antigo.
  Retenção configurável `servico.retencao_payload_dias` (padrão: 90
  dias) apaga payload de alerta inativo e texto de item
  `sent`/`failed` antigos preservando as chaves de deduplicação.
  `synchronous=FULL` em todas as conexões (CAP e INMET) e
  `list_outbox` com `limit`/`offset`.
- **Baixo — chaves YAML desconhecidas e tetos.** Chave desconhecida
  dentro de uma seção (ou de um município) é erro claro, não padrão
  silencioso (**quebra intencional**: typo agora falha na partida).
  Timeout limitado a 300s e tentativas a 10.
- **Baixo — rótulo multi-UF.** Cada cidade sai com a própria `uf`.
- **Baixo — `requirements.txt` duplicado.** Apagado (**quebra
  intencional** para quem instalava por ele); `pyproject.toml` é a
  fonte única e o `pip-audit` da CI audita o ambiente instalado.
- **Baixo — versão fixa `0.1.0`.** Fonte única em
  `mesh_alerts.__version__` (dynamic version do setuptools, sem
  dependência nova); o workflow de release injeta a tag nesse atributo
  antes de compilar.
- **Baixo — tipagem e nomes.** Anotações completas em `region.py` e
  `service.py`; nomes internos padronizados em inglês. Chaves de
  config, CLI e mensagens ao operador continuam em português.
