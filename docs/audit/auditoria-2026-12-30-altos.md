# Auditoria 2026-12-30 — achados altos corrigidos

Registro dos quatro achados altos da auditoria profunda de 2026-12-30
(commit auditado `a5338ea`) e das correções aplicadas nesta branch.

- **A1 — Alerta com `effective` futuro nunca era transmitido.** Gravado
  inativo na primeira leitura, ao ficar vigente só atualizava estado sem
  enfileirar. Agora a transição inativo→ativo (effective chegou ou passou
  a casar a região) enfileira exatamente uma vez; reprocessar é no-op.
- **A2 — Cancel/Update antes do Alert não protegia.** Nova coluna
  `cap_references.referenced_sent` (com migração para banco existente);
  Alert tardio já cancelado/atualizado com `sent` referenciado exato é
  suprimido, referência com `sent` divergente não suprime.
- **A3 — INMET desistia na primeira falha transitória.** Falha de preparo
  vira `retryable`, o slot não é marcado como feito e há nova tentativa a
  cada 300s dentro da janela de recuperação, sem duplicar boletim enviado.
- **A4 — Limite de mensagem em caracteres, não bytes.** Helper
  `truncate_message` com orçamento de 220 bytes UTF-8 sem quebrar
  caractere, aplicado aos caminhos CAP e INMET. A chave
  `limite_mensagem_caracteres` foi mantida por compatibilidade,
  documentada como bytes.

Achados médios/baixos da mesma auditoria seguem planejados em fases
seguintes; nada deles entra aqui.
