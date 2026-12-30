# Desenvolvimento e testes

## Ambiente local

Requer Python 3.10 ou posterior. Na raiz do repositório, crie um ambiente virtual e instale o pacote em modo editável:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
```

As dependências diretas são declaradas só em [`pyproject.toml`](../pyproject.toml), fonte única (o `requirements.txt` duplicado foi removido na auditoria de 2026-12-30); o `pip-audit` da CI audita o ambiente instalado a partir dele. O pacote instala os comandos `mesh-alerts-validate`, `mesh-alerts-service` e `mesh-alerts-inmet`.

## Testes locais

Execute a suíte completa com a biblioteca padrão `unittest`:

```bash
python -m unittest discover -s tests -v
```

Para compilar os módulos e testes sem executá-los:

```bash
python -m compileall -q src tests
```

A suíte automatizada usa dados de teste e fixtures versionados. Ela não deve transmitir mensagens pelo Meshtastic nem depender de consultas externas ao vivo. Os testes e fixtures estão organizados em [`tests/`](../tests/).

## Verificações no GitHub Actions

O workflow [`ci.yml`](../.github/workflows/ci.yml) concentra testes e segurança de cada push na `main` e de cada PR: instala o pacote, compila o código, executa os testes e verifica consistência das dependências em Python 3.10, 3.11, 3.12 e 3.13; constrói as distribuições, instala o wheel, verifica os comandos de terminal e executa a suíte contra a instalação construída; e roda Ruff, Bandit e pip-audit (ferramentas pinadas por versão), valida sintaxe e expressões dos workflows com actionlint, audita riscos de GitHub Actions com zizmor e verifica segredos no histórico com Gitleaks. O actionlint é baixado com verificação de SHA-256; as referências de Actions são fixadas em revisões imutáveis. O zizmor bloqueia achados de alta severidade, enquanto os resultados de menor severidade precisam ser avaliados separadamente.

O workflow [`security-scheduled.yml`](../.github/workflows/security-scheduled.yml) roda CodeQL e OpenSSF Scorecard em cadência semanal (CodeQL também a cada push na `main`), fora do caminho de cada PR.

O workflow [`live-cap-validation.yml`](../.github/workflows/live-cap-validation.yml) valida o feed CAP atual usando o GeoJSON municipal versionado em [`tests/fixtures/`](../tests/fixtures/), só por agendamento (a cada 6 horas) ou disparo manual — não a cada push. A consulta de disponibilidade ao vivo do IBGE é um job separado no mesmo workflow, e seus erros são avisos. A validação com fixture e a sondagem ao vivo respondem a perguntas diferentes.

Esses checks devem ser confirmados como obrigatórios nas regras da branch principal quando o plano e a visibilidade do repositório permitirem essa configuração.

## Releases e dependências

O workflow [`release.yml`](../.github/workflows/release.yml) é acionado por tags cujo nome começa com `v`. Na própria revisão apontada pela tag, ele executa testes em Python 3.10 a 3.13, Ruff, Bandit, pip-audit, actionlint, zizmor e Gitleaks. A publicação só começa quando os testes e a auditoria de segurança passam. Depois, constrói wheel e distribuição de fontes e anexa os artefatos a uma GitHub Release. A versão tem fonte única: `mesh_alerts.__version__` em `src/mesh_alerts/__init__.py`, lida pelo `pyproject.toml` via dynamic version do setuptools; o workflow de release reescreve essa linha a partir da tag (`vX.Y.Z`, com sufixo opcional de pré-lançamento) antes de compilar, então o pacote publicado sempre carrega a versão da tag. Após uma release, atualize `__version__` no repositório para a próxima versão de desenvolvimento. Tags contendo `alpha`, `beta` ou `rc`, sem diferenciar maiúsculas de minúsculas, geram releases marcadas como pré-lançamento. Esse fluxo publica na GitHub Release, não no PyPI.

O [Renovate](../renovate.json) é o único bot de dependências: agenda atualizações semanais (segunda de manhã, horário de São Paulo) para dependências Python (`pep621`) e GitHub Actions, agrupadas em um PR por ecossistema, sem automerge. Os PRs gerados ainda devem passar pelos mesmos checks de CI. Não há Dependabot nem bot de stale neste repositório.

## Pontos de entrada

Os comandos instalados são definidos em [`pyproject.toml`](../pyproject.toml):

- `mesh-alerts-validate` chama `mesh_alerts.region:main`.
- `mesh-alerts-service` chama `mesh_alerts.service:main`.
- `mesh-alerts-inmet` chama `mesh_alerts.inmet_cli:main`.

Os módulos também podem ser invocados com `python -m mesh_alerts.region`, `python -m mesh_alerts.service` e `python -m mesh_alerts.inmet_cli`, respectivamente.

## Configuração e implantação

Use [`config.yaml`](../config.yaml) como referência da configuração geral e [`deploy/config.example.yaml`](../deploy/config.example.yaml) como exemplo completo de implantação. O passo-a-passo de systemd (usuário, diretórios, units CAP/INMET simulação/INMET envio, atualização e remoção) está em [`deploy.md`](deploy.md).

O serviço CAP pode transmitir mensagens reais quando executado. O agendador INMET simula por padrão e requer a opção explícita `--send` para transmissão. Confira o [README principal](../README.md) antes de executar comandos que enviam mensagens.
