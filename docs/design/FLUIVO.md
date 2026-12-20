# Design system do Fluivo

Referências que governam a interface (herdadas do BrightBean Chat):
- [Handoff do redesign](HANDOFF.md) e [protótipo navegável](brightbean-redesign.html).
- [CSS e tokens em uso](../../apps/theme/static_src/src/styles.css).
- [Catálogo de componentes](../../templates/ui_demo.html), disponível em `/ui/` na instância.
- Base de comparação do fork: `7bf959b30cc7f345f84d2be59e68a0a05c327e4f`.

## Tokens e medidas

| Uso | Regra existente |
| --- | --- |
| Títulos de página | `--font-display` (Inter), `--fs-display` (28 px), peso 700 |
| Subtítulos de seção | `--fs-title` (17 px) |
| Texto e controles | `--font-body` (Inter); `--fs-body-lg` (15 px), `--fs-body` (13 px) |
| Metadados e etiquetas | `--fs-sm` (12 px), `--fs-xs` (11 px), `--fs-2xs` (10 px) |
| Cor | `--primary` (laranja #FF7638), superfícies `--surface-*`, texto `--text-*`, bordas `--border-*`; tokens semânticos de estado |
| Raios | `--radius-sm` 4, `--radius-md` 6, `--radius-lg` 8, `--radius-control` 10, `--radius-xl` 12, `--radius-tile` 14, `--radius-2xl` 16 px |
| Cabeçalho | `.page-header`, gap 16/24 px, margem inferior 24 px; título e ações; lede com margem superior 6 px quando necessária |
| Listagens | largura máxima 1060 px; `.list-toolbar` alinhada ao centro, gap 8 px; busca e filtro com 36 px de altura e raio 10 px |
| Abas | `.tabs`, 44 px de altura, sublinhado de 2 px na aba ativa |
| Resumo | `.summary-cards` gap 12 px; `.summary-card` padding 14/16 px, número e rótulo, raio 14 px |
| Métricas | `.an-panel` com borda e raio 8 px, padding e margem superior 16 px; cabeçalho `.an-panel-head`, gap 8 px e margem inferior 12 px; `.an-table` 13 px, cabeçalho 11 px |
| Navegação | barra lateral 240 px aberta, 60 px recolhida; navegação branca, texto espresso e seleção neutra de tom suave |

Os valores de espaçamento estão principalmente nos componentes e nas utilidades existentes; não há uma escala independente de tokens de espaçamento do produto. Reutilizar as classes compartilhadas.

## Uso dos componentes

- Reaproveitar primeiro os tokens, estilos, ícones, componentes, estruturas e telas já existentes. Criar um componente ou tela somente se uma necessidade comprovada não for atendida por nenhuma composição existente.
- Uma ação primária por página ou etapa. Usar a cor da marca nos papéis previstos pelo redesign.
- Listas usam a busca, `components/filter_popover.html`, chips de filtros e as tabelas ou linhas já existentes. Controles da mesma linha devem ter os mesmos eixos.
- Métricas usam os cartões de resumo e painéis de tabela originais, com seletores de período no cabeçalho apropriado e números alinhados à direita.
- Texto de apoio só quando a ação ou o estado precisa de esclarecimento. Usar os locais previstos pelo componente: lede de página, dica de campo, estado vazio, mensagem de erro ou tooltip. Evitar parágrafos que repitam os títulos, colunas e rótulos. Estados sem medição continuam distintos de zero.
- Telas novas devem seguir os padrões do catálogo e do protótipo. Conferir a renderização em largura normal e estreita antes de publicar.

## Origem das telas

Fluxos, Sequências, Modelos, Envios em massa (Broadcasts), Contatos (CRM) e Métricas (Insights) já existiam na base. O relatório de funis do Instagram e os recursos específicos da migração foram acrescentados no Fluivo. A estrutura das telas existentes continua sendo a referência.

## Identidade atualizada

A referência de marca é a aplicação do produto em espresso e tangerina no [Figma](https://www.figma.com/design/xAQg7WJ2LIhFuVVm7FU3HO/Sem-titulo?node-id=36-52). A assinatura clara e a versão invertida foram exportadas dos vetores do próprio arquivo. O favicon usa o balão tangerina extraído do vetor oficial, mantendo o recorte vazado do fluxo. Ocupa toda a largura disponível e é legível em abas claras e escuras. A fonte Inter é servida pelo aplicativo com a licença OFL que acompanha o arquivo.

A paleta foi aplicada aos tokens existentes, preservando a estrutura e os controles do BrightBean. Os botões primários usam tangerina com texto escuro. Toggles, caixas de seleção e controles selecionados usam espresso. A navegação permanece branca, com seleção em tom neutro suave. Os indicadores de conclusão e progresso usam tangerina. As cores semânticas continuam reservadas aos estados. O menu de conta permite alternar a aparência clara e escura, com a preferência persistida no navegador e os mesmos tokens semânticos nos componentes.

### Papéis das cores

| Cor | Token e valor no tema claro | Aplicação |
| --- | --- | --- |
| Tangerina | `--brand-500` · `#FF7638` | Ações primárias, progresso, conclusão e foco |
| Espresso | `--control-selected` · `#33221C` | Controles ativos, seleção, identidade e navegação |
| Verde-oliva | `--success-500` · `#94A43F` | Publicado e ativo, conectado, entrega bem-sucedida |
| Âmbar | `--warning-500` · `#EAB308` | Inativo, pausado, pendente e atenção |
| Cinza | `--neutral-400` · `#A8A29E` | Rascunho, arquivado e estado neutro |
| Azul | `--info-500` · `#3B82F6` | Informação, agendamento e operação em andamento |
| Vermelho | `--error-500` · `#EF4444` | Erro, bloqueio e falha |

As bolinhas e os rótulos de estado usam os mesmos tokens em cartões, cabeçalhos de grupo e linhas de Fluxos. Seu texto é legível independentemente da cor, usando os tokens de texto semântico. O tema escuro ajusta contraste e superfícies, mantendo os mesmos significados. Os indicadores dos grupos ficam centralizados verticalmente junto do título e da contagem em um único cabeçalho.
