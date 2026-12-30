# Implantação com systemd

Guia completo para rodar o `mesh-alerts` como serviço numa máquina
Linux com systemd, sem adivinhar caminho nenhum. O layout usado
pelas units em [`deploy/`](../deploy/) é este:

| Caminho | Conteúdo |
| --- | --- |
| `/opt/mesh-alerts/venv/` | Ambiente virtual com o pacote instalado |
| `/etc/mesh-alerts/config.yaml` | Configuração (municípios, fontes, canais) |
| `/etc/mesh-alerts/mesh-alerts.env` | Sobrescritas de ambiente (opcional no CAP/simulação; obrigatório no envio INMET) |
| `/var/lib/mesh-alerts/` | Estado: bancos SQLite, saída de texto e cache da malha IBGE |
| Usuário/grupo `mesh-alerts` | Usuário de sistema que executa os serviços |

## 1. Usuário e diretórios

```bash
sudo useradd --system --home-dir /var/lib/mesh-alerts \
  --shell /usr/sbin/nologin mesh-alerts
sudo install -d -o mesh-alerts -g mesh-alerts /opt/mesh-alerts
sudo install -d -o root -g mesh-alerts -m 0750 /etc/mesh-alerts
```

O `/var/lib/mesh-alerts` é criado e mantido pelo systemd
(`StateDirectory=mesh-alerts` nas units); não precisa criar na mão.

## 2. Instalar o pacote

A partir do wheel de uma [GitHub Release](https://github.com/marcelositr/mesh-alerts/releases)
(recomendado; o projeto não é publicado no PyPI):

```bash
sudo python3 -m venv /opt/mesh-alerts/venv
sudo /opt/mesh-alerts/venv/bin/pip install \
  https://github.com/marcelositr/mesh-alerts/releases/download/vX.Y.Z/mesh_alerts-X.Y.Z-py3-none-any.whl
```

Troque `vX.Y.Z`/`X.Y.Z` pela versão da release. Sem release
publicada ainda, instale a partir do código-fonte:

```bash
git clone https://github.com/marcelositr/mesh-alerts.git
sudo /opt/mesh-alerts/venv/bin/pip install ./mesh-alerts
```

Confira os comandos:

```bash
/opt/mesh-alerts/venv/bin/mesh-alerts-validate --help
/opt/mesh-alerts/venv/bin/mesh-alerts-service --help
/opt/mesh-alerts/venv/bin/mesh-alerts-inmet --help
```

## 3. Configuração

```bash
sudo install -o root -g mesh-alerts -m 0640 \
  deploy/config.example.yaml /etc/mesh-alerts/config.yaml
sudoedit /etc/mesh-alerts/config.yaml
```

O [`deploy/config.example.yaml`](../deploy/config.example.yaml) é um
exemplo completo e válido no carregador único de configuração.
Edite pelo menos:

- `municipios` (nome, `codigo_ibge` de sete dígitos como string,
  `uf`) e `regiao`;
- `meshtastic.host`/`porta` do seu nó e `meshtastic.canal`
  (alertas CAP; padrão 2);
- `inmet.canal` (boletins; padrão 1).

Chave desconhecida dentro de uma seção é erro na partida — typo não
vira padrão silencioso. Valide sem transmitir nada:

```bash
sudo -u mesh-alerts /opt/mesh-alerts/venv/bin/mesh-alerts-validate \
  --config /etc/mesh-alerts/config.yaml
```

Arquivo de ambiente (sobrescritas e host do envio INMET):

```bash
sudo install -o root -g mesh-alerts -m 0640 \
  deploy/mesh-alerts.env.example /etc/mesh-alerts/mesh-alerts.env
sudoedit /etc/mesh-alerts/mesh-alerts.env
```

## 4. Units systemd

```bash
sudo install -m 0644 deploy/mesh-alerts.service \
  deploy/systemd/mesh-alerts-inmet.service \
  deploy/systemd/mesh-alerts-inmet-send.service \
  /etc/systemd/system/
sudo systemctl daemon-reload
```

São três units:

| Unit | O que faz |
| --- | --- |
| `mesh-alerts.service` | Serviço CAP contínuo; **transmite** alertas pelo canal configurado |
| `mesh-alerts-inmet.service` | Agendador INMET em **simulação** (não transmite) |
| `mesh-alerts-inmet-send.service` | Agendador INMET com **envio real** (`--send`) |

Simulação e envio INMET têm `Conflicts=` entre si: nunca rodam
juntos, porque escrevem no mesmo banco de boletins.

Comece pela simulação e confira os logs antes de transmitir:

```bash
sudo systemctl enable --now mesh-alerts-inmet.service
journalctl -u mesh-alerts-inmet.service -f
```

Serviço CAP (transmite de verdade; confirme host/canal antes):

```bash
sudo systemctl enable --now mesh-alerts.service
journalctl -u mesh-alerts.service -f
```

## 5. Habilitar o envio real do INMET

1. Defina `MESH_ALERTS_TCP_HOST` (e, se precisar,
   `MESH_ALERTS_TCP_PORT`) em `/etc/mesh-alerts/mesh-alerts.env`.
   Sem o host, a unit de envio não parte.
2. Confirme `inmet.canal` no `config.yaml`.
3. Troque a unit:

```bash
sudo systemctl disable --now mesh-alerts-inmet.service
sudo systemctl enable --now mesh-alerts-inmet-send.service
journalctl -u mesh-alerts-inmet-send.service -f
```

Para voltar à simulação, faça o caminho inverso.

## 6. Operação

```bash
# Fila CAP: pendentes e incertos, com idade (não transmite)
sudo -u mesh-alerts /opt/mesh-alerts/venv/bin/mesh-alerts-service \
  --config /etc/mesh-alerts/config.yaml --status

# Boletins INMET registrados (não transmite)
sudo -u mesh-alerts /opt/mesh-alerts/venv/bin/mesh-alerts-inmet \
  --config /etc/mesh-alerts/config.yaml \
  --database /var/lib/mesh-alerts/inmet-bulletins.sqlite3 --status
```

Resolução manual de itens incertos/presos está no
[README](../README.md#despacho-sent-e-wantack).

## 7. Atualizar

```bash
sudo /opt/mesh-alerts/venv/bin/pip install --upgrade \
  https://github.com/marcelositr/mesh-alerts/releases/download/vX.Y.Z/mesh_alerts-X.Y.Z-py3-none-any.whl
sudo systemctl restart mesh-alerts.service
# e a unit INMET que estiver ativa
```

Migrações do banco SQLite são versionadas e aplicadas na partida;
faça backup de `/var/lib/mesh-alerts/` antes de atualizar entre
versões maiores.

## 8. Remover

```bash
sudo systemctl disable --now mesh-alerts.service \
  mesh-alerts-inmet.service mesh-alerts-inmet-send.service
sudo rm /etc/systemd/system/mesh-alerts.service \
  /etc/systemd/system/mesh-alerts-inmet.service \
  /etc/systemd/system/mesh-alerts-inmet-send.service
sudo systemctl daemon-reload
sudo rm -rf /opt/mesh-alerts /etc/mesh-alerts
# Estado (bancos/cache): apague só se não precisar do histórico
sudo rm -rf /var/lib/mesh-alerts
sudo userdel mesh-alerts
```

## Release (para quem mantém)

O caminho de release está pronto e documentado em
[`development.md`](development.md#releases-e-dependências): criar a
tag `vX.Y.Z` dispara testes completos e, passando, publica a GitHub
Release com wheel e sdist anexados. Criar a tag é decisão de quem
mantém o projeto.
