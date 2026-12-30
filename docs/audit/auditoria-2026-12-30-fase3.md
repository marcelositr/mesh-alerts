# Auditoria 2026-12-30 — achados da Fase 3 corrigidos

Registro dos achados médios M9–M10 e dos baixos de repositório da
auditoria profunda de 2026-12-30 (commit auditado `a5338ea`),
corrigidos nesta branch sobre a Fase 2 já mergeada. Com esta fase,
os 21 apontamentos do plano estão tratados; restam decisões do
mantenedor (merge, tag de release, topic do repositório).

- **M9 — CI desproporcional.** De 8 para 5 workflows: `ci.yml`
  junta testes e segurança (mesmos nomes de job/check de antes:
  `unit-tests`, `build-package`, `Python static analysis`,
  `GitHub Actions workflow analysis`, `Gitleaks secret scan`),
  rodando em push na `main` e PR, sem duplicar push de branch +
  PR; `security-scheduled.yml` concentra CodeQL (push na `main` +
  semanal) e Scorecard (semanal/manual); `live-cap-validation.yml`
  só agendado/manual, com `persist-credentials: false` em todos os
  checkouts; `release.yml` e `release-drafter.yml` completam os
  cinco. Ferramentas de CI pinadas por versão
  (ruff/bandit/pip-audit/build/zizmor). Um bot só: Renovate cobre
  Python e GitHub Actions; `dependabot.yml` removido e
  `docs/development.md` corrigido (afirmava o contrário do real).
- **Release-drafter v8.** O job `update_release_draft` quebrou após
  o bump para a v8.0.0 porque a v8 rejeita `$TITLE`/`$AUTHOR`/
  `$NUMBER` em `change-template`. Config migrada para o schema v8:
  `$CHANGE_TITLE`/`$CHANGE_REFERENCE`/`$CHANGE_AUTHORS`,
  categorias com `when.labels` e resolução de versão por
  categorias `type: version-resolver` com `semver-increment`
  (fallback patch), sem os campos depreciados.
- **M10 — Deploy reproduzível.** Guia completo em
  [`docs/deploy.md`](../deploy.md): usuário de sistema, layout
  (`/opt/mesh-alerts/venv`, `/etc/mesh-alerts/config.yaml`,
  `/var/lib/mesh-alerts`), instalação por wheel de GitHub Release
  ou do código-fonte, validação sem transmitir, units, operação,
  atualização e remoção. Exemplo de configuração completo em
  `deploy/config.example.yaml`, conferido contra o carregador real.
  Units sem caminho mágico: CAP e INMET apontam explicitamente
  para config/venv/estado documentados; nova unit
  `mesh-alerts-inmet-send.service` habilita o envio real do INMET
  via systemd (`--send`, host vindo do arquivo de ambiente), com
  `Conflicts=` contra a unit de simulação. Caminho de release com
  wheel pronto e documentado; criar a tag continua decisão do
  mantenedor, e não há publicação no PyPI.
- **Baixo — bot stale.** Workflow removido: issue não fecha mais
  automaticamente por inatividade.
- **Baixo — topic `wheather`.** Correção para `weather` depende de
  escrita nas configurações do repositório, fora do alcance do
  agente: `gh repo edit marcelositr/mesh-alerts --remove-topic
  wheather --add-topic weather`.

Nota de processo: o GitHub App do agente não tem permissão
`workflows`, então as alterações em `.github/workflows/**` desta
fase foram entregues como patch para o mantenedor aplicar com um
push, como na Fase 2. O restante (Renovate, release-drafter config,
deploy, docs) entrou pelo caminho normal do PR.
