# Implantação da versão brasileira

O Fluivo deriva do [BrightBean Chat](https://github.com/brightbeanxyz/brightbean-chat) e mantém sua licença GNU AGPL-3.0. O histórico de Git e o arquivo `LICENSE` preservam a origem e os direitos autorais. As modificações incluem a interface PT-BR, identidade da distribuição e extensões de integração.

## Construir e disponibilizar a versão

Use um commit do repositório publicado para construir a imagem. Siga as instruções de instalação em [self-hosting.md](self-hosting.md), incluindo PostgreSQL, configuração de canais e variáveis de ambiente. Antes de iniciar a aplicação, configure `SOURCE_CODE_URL` com o endereço público do commit ou da release usada na construção. A aplicação apresenta esse endereço nas telas de autenticação e na navegação.

Ao atualizar, publique as modificações, identifique a versão e atualize o endereço do código-fonte correspondente. É permitido cobrar pela implantação, hospedagem, suporte e manutenção. A licença deve acompanhar a distribuição, e usuários remotos da versão modificada devem poder obter o código-fonte correspondente gratuitamente, inclusive as instruções necessárias para construí-lo e executá-lo. Consulte os termos completos na seção 13 da AGPL-3.0 e demais seções aplicáveis.

Não inclua segredos de ambiente, tokens de canais, dados operacionais, registros de contatos ou bancos de dados no repositório. Use a configuração externa da sua instalação.

## Verificação local

```sh
python manage.py check
python manage.py export_flow_schema --check
npm ci
npm run typecheck:js
npm run test:js
npm run build
```

Para testar interações com dados persistidos, use um banco PostgreSQL de teste e execute `pytest`. Use conexões de canais e webhooks de homologação antes de permitir envios reais.

## Integração opcional com campanhas externas de Instagram

Uma instalação que já possui um roteador de campanhas pode transferir uma conversa ao Fluivo após a primeira interação privada autenticada. A integração está desabilitada por padrão. Configure `EXTERNAL_HANDOFF_CONNECTION_IDS` com os UUIDs das conexões de Instagram dedicadas a esse roteador. Nessas conexões, a ingestão de eventos e as regras de exclusão e consentimento continuam ativas. O início e a retomada automática do fluxo ficam sob controle da integração externa.

O roteador externo permanece responsável pela renovação do token de Instagram da conexão dedicada. Para sincronizar a credencial no banco criptografado do Fluivo, use o comando administrativo `sync_external_instagram_token` com um JSON privado pelo stdin contendo `workspace_id`, `connection_id`, `account_id`, `token` e `expires_at_ms`. A conexão precisa estar na allowlist. O comando só aceita credencial vigente e não renova nem exibe o token. Não passe o token como argumento de linha de comando e não armazene esse JSON em logs ou arquivos públicos.

O roteador deve escolher uma campanha e um destinatário, guardar a propriedade exclusiva da conversa e encaminhar a interação original pelo webhook de Instagram com assinatura válida. A versão publicada do fluxo precisa ter uma entrada única após a primeira interação. O piloto de material aceita verificação de seguidor, geração de link rastreado e mensagens de texto com um botão. Uma entrega usa o botão `open_material` e as etapas `follow` e `recheck` aguardam `S`.

O comando administrativo `python manage.py external_campaign_handoff` recebe JSON pelo stdin e responde JSON. As operações são:

| Operação | Campos de entrada |
| --- | --- |
| `resolve` | `workspace_id`, `connection_id`, `account_id`, `recipient_id`, `raw_json`, `raw_sha256` |
| `prepare` | `workspace_id`, `flow_id`, `flow_version_id`, `connection_id`, `account_id`, `recipient_id`, `source_job_id`, `source_message_id` e, opcionalmente, `variables` com `fluivo_first_name_suffix` |
| `arm` | `workspace_id`, `source_job_id`, `execution_id` |
| `prepare_resume` | `workspace_id`, `source_job_id`, `execution_id`, `source_message_id` |
| `arm_resume` | `workspace_id`, `source_job_id`, `execution_id` |

Cada `source_job_id` é um identificador estável de 64 caracteres hexadecimais, diferente para cada interação. `raw_json` deve conter o item de mensagem original do provedor e `raw_sha256` o hash desse texto em UTF-8. A preparação resolve o evento já persistido, confirma o contexto e cria um recibo durável. Antes de autorizar a ação, o integrador precisa vincular a execução ao serviço de rastreamento e assegurar que o roteador original não continuará enviando mensagens para o mesmo contato. Uma ação autorizada pode executar uma única vez. Resultado de envio desconhecido requer reconciliação administrativa.

O nó de geração de link usa `EXTERNAL_CAMPAIGN_TRACKING_SOCKET`, um socket Unix absoluto fornecido por um serviço de rastreamento separado. Em `POST /register`, envia os UUIDs de espaço de trabalho, fluxo, versão, execução e conexão, o ID do nó, a conta e o destinatário (`workspace_id`, `flow_id`, `flow_version_id`, `execution_id`, `connection_id`, `node_id`, `account_id`, `recipient_id`). O serviço deve conferir esse contexto previamente autorizado e responder com `{"url":"https://tracking.example.com/redirect/token"}` quando aceito. Configure `EXTERNAL_TRACKED_URL_PREFIXES` com os prefixos HTTPS exatos desse serviço para conservar os links originais.

Após o envio, o comando `project_external_tracking_ack` projeta as confirmações verificadas para `POST /confirm` no mesmo socket. A projeção exige um MID de provedor e destinatário confirmados na única tentativa de envio. O corpo JSON contém os mesmos IDs de contexto mais `source_message_id`, `provider_message_id`, `provider_recipient_id`, `confirmed_at_ms` e `send_attempts`. O serviço receptor deve validar esse contexto e a mensagem de origem, aceitar reexecuções idempotentes e responder `{"accepted":true}` somente quando a confirmação for persistida. O comando é somente simulação por padrão. Para aplicar, informe `--workspace`, `--flow`, os `--node-id` autorizados (repetíveis) e `--apply`. O processo de instalação deve proteger o socket e as credenciais do provedor, testar as respostas e acompanhar os recibos antes de ampliar o piloto.
