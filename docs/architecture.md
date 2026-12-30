# Arquitetura

O `mesh-alerts` contém três fluxos operacionais: validação pontual de alertas CAP, processamento contínuo de CAP com saída Meshtastic e geração agendada de previsões INMET.

## Fluxos

### Alertas CAP

1. `region.py` obtém o feed CAP e os limites municipais do IBGE, ou recebe um arquivo GeoJSON local para os limites. No serviço contínuo, a malha é renovada em segundo plano a cada `servico.renovacao_malha_ibge_dias` (padrão: 30 dias), fora do caminho crítico do ciclo de alertas, com troca aplicada no ciclo seguinte; falha de renovação mantém a malha anterior, registra aviso visível no log e tenta de novo no dia seguinte. O cache de fallback da inicialização só é aceito com idade até `servico.idade_maxima_cache_malha_dias` (padrão: 90 dias), e a idade do cache aparece em `mesh-alerts-service --status`.
2. `cap.py` interpreta os dados CAP, valida a vigência temporal e determina a interseção geográfica com os municípios configurados.
3. O comando `mesh-alerts-validate` apresenta o resultado sem transmitir mensagens.

No serviço contínuo, `service.py` usa o mesmo processamento regional, registra o ciclo de vida dos alertas e prepara mensagens separadas para os municípios atingidos. Um alerta inválido (por exemplo, `sent` futuro ou payload corrompido no banco) é rejeitado isoladamente, com contador por motivo (`rejected`/`rejected_<motivo>`) e aviso no log do ciclo, sem impedir o processamento dos demais alertas do feed. Só alertas com `scope=Public` são retransmitidos; `Private`/`Restricted` (ou `scope` ausente) são registrados para ciclo de vida/auditoria, contados em `non_public`, e nunca enfileirados. Em alertas com vários blocos `info`, a seleção é determinística: bloco que casa a região monitorada primeiro, com preferência por pt-BR e desempate pela ordem no documento; headline e cidades vêm sempre do mesmo bloco: identificação municipal (`MESH ALERTS | MUNICÍPIO/UF`), headline CAP sem o rótulo redundante inicial `Defesa Civil:` e classificação CAP (`severity / urgency / certainty`). Uma quarta mensagem de orientação só é acrescentada quando a instrução contém frases acionáveis que não aparecem no headline/description; links e orientações repetidas não são enviados como mensagem extra. Os campos CAP completos continuam preservados no estado persistente para auditoria.

### Saída do serviço CAP

1. `state.py` mantém o estado dos alertas e a fila de saída em SQLite, com migrações versionadas (`PRAGMA user_version`), `synchronous=FULL` em todas as conexões e retenção de payloads por `servico.retencao_payload_dias` (padrão: 90 dias, aplicada na inicialização e diariamente) que preserva as chaves de deduplicação.
2. `service.py` grava mensagens preparadas no diretório de saída configurado e despacha itens pendentes pelo transporte TCP do Meshtastic, no máximo `servico.max_mensagens_por_ciclo` por ciclo (padrão: 5), em ordem de severidade/urgência do CAP e depois idade. `intervalo_entre_mensagens_segundos` tem piso validado de 5 segundos. Como `sendText()` apenas enfileira o pacote, o serviço mantém a interface aberta e aguarda o intervalo configurado após cada envio, inclusive o último, antes de fechar a conexão.
3. `wantAck` fica desligado no canal público: `sent` significa aceito pelo nó local via TCP, não entregue na malha. Quando o resultado de uma tentativa de envio fica incerto, o item é registrado como incerto e não é reenviado silenciosamente. Isso reduz duplicações, mas não garante entrega exatamente uma vez. Pendentes/incertos aparecem no log de cada ciclo e em `mesh-alerts-service --status` (com idade); a resolução manual é `--resolve-uncertain ID --resolution sent|retry`. Boletins INMET em `failed`/`reserved` têm o equivalente `mesh-alerts-inmet --resolve-bulletin DATA PERIODO CODIGO_IBGE --resolution sent|retry`.

### Previsão INMET

1. `config.py` é o loader único de configuração (CAP e INMET): mesmos padrões e mesma validação (URL HTTPS, fuso horário, `uf` por município, intervalos e tetos de timeout/tentativas); chave desconhecida dentro de uma seção é erro, não padrão silencioso.
2. `inmet.py` consulta a API de previsão do INMET e formata cada boletim em uma única linha: município/UF, período, resumo, temperaturas máxima/mínima, umidades máxima/mínima e intensidade do vento.
3. `inmet_scheduler.py` controla os horários e o estado persistente dos boletins. A reserva de cada boletim é atômica (`INSERT ... ON CONFLICT DO NOTHING`), então dois agendadores no mesmo banco não duplicam nem quebram. Falha de transporte é retryable com limite de 3 tentativas (estado `unavailable` enquanto restam tentativas, depois `failed` para resolução manual); falha de preparo libera a reserva sem consumir tentativa.
4. `inmet_cli.py` oferece execução pontual ou contínua. A simulação é o padrão; a transmissão exige `--send` e um host TCP. No `--loop --send`, a `TCPInterface` é criada sob demanda e reconectada com backoff (1s, 2s; até 3 tentativas por mensagem) quando o nó cai, em vez de condenar os boletins seguintes. O agendador aguarda `inmet.intervalo_entre_mensagens_segundos` após cada envio; o intervalo total entre municípios continua respeitando `inmet.intervalo_entre_municipios_segundos`.
5. O índice do canal INMET vem de `inmet.canal` (padrão `1`), com sobrescrita por `--channel-index`. O serviço CAP usa `meshtastic.canal` (padrão `2`), com sobrescritas próprias por CLI ou variável de ambiente.

Os índices separam os envios automáticos do projeto: previsões INMET no canal `1` e alertas CAP no canal `2`. Isso não bloqueia mensagens manuais de outros participantes que tenham acesso aos canais.

O projeto usa o INMET para **previsão do tempo**, não para receber alertas meteorológicos.

## Componentes principais

| Módulo | Responsabilidade |
| --- | --- |
| [`config.py`](../src/mesh_alerts/config.py) | Loader único de configuração do CAP e do INMET. |
| [`cap.py`](../src/mesh_alerts/cap.py) | Interpretar alertas CAP, tempos, referências e geometrias. |
| [`region.py`](../src/mesh_alerts/region.py) | Obter o feed, carregar limites municipais e validar interseções. |
| [`service.py`](../src/mesh_alerts/service.py) | Orquestrar o serviço CAP e o envio TCP. |
| [`state.py`](../src/mesh_alerts/state.py) | Persistir estado dos alertas e fila de saída. |
| [`inmet.py`](../src/mesh_alerts/inmet.py) | Consultar e formatar previsões. |
| [`inmet_scheduler.py`](../src/mesh_alerts/inmet_scheduler.py) | Controlar agenda e estado dos boletins. |
| [`inmet_cli.py`](../src/mesh_alerts/inmet_cli.py) | Expor os comandos de boletins INMET. |

## Configuração e implantação

A configuração de referência está em [`config.yaml`](../config.yaml). Os exemplos de implantação estão em [`deploy/`](../deploy/). O README principal descreve os comandos disponíveis e distingue as operações que podem transmitir mensagens.

Os testes automatizados estão em [`tests/`](../tests/); a forma de executá-los e a cobertura da CI estão em [Desenvolvimento e testes](development.md).
