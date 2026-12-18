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
