# Lume — regras do projeto

Helpdesk por e-mail: uma LLM local classifica os e-mails, acha casos parecidos e redige
respostas; um humano revisa. Cada app tem o próprio `AGENTS.md` (`apps/api/`, `apps/mailer/`):
leia o do app antes de mexer nele. Ele diz se o agente abre na pasta do app ou na raiz.

## Comandos (da raiz)

| Comando | Para quê |
|---|---|
| `bun install` | dependências de todos os apps |
| `bun run db:up` | sobe o Postgres local |
| `bun run typecheck` | typecheck de todos os workspaces |
| `bun run test` | testes da api (precisa do banco no ar) |
| `uv run pytest` (de `apps/mailer/`) | testes do mailer |
| `bun run test:index [arquivo]` | lista só as descrições dos testes (o que cada um especifica) |

## Proibido

- **Ler o `.env`** (nem `cat`, nem `--env-file`). A config do banco local está no `.env.example`.
  Não procure senha por outro caminho (`docker inspect`, variáveis do container).
- **Mudar ou apagar teste** para ele passar. Teste errado: pare e explique por quê.
- **Mudar uma decisão de `docs/data-model/`** (a fonte da verdade do banco). Discorda: pergunte.
- **Commit, branch, dependência nova.** Precisa de um deles: pergunte.
- **Se um comando for bloqueado, pare e pergunte.** Não contorne.

## Como trabalhar

1. Leia o doc da área antes de mexer (o cabeçalho `globs` diz quais pastas cada doc cobre).
2. Tarefa com testes prontos: eles são a especificação; implemente até passarem. Comece pelo
   `bun run test:index <arquivo de teste>`, que lista o que eles pedem.
   Sem testes: escreva o teste primeiro, veja falhar pelo motivo certo, depois o código.
3. Caminhos nos docs são a partir da raiz do repositório. Mapa das pastas (e onde fica o teste de
   cada arquivo): `docs/architecture.md` e o `AGENTS.md` do app.

## Antes de dizer que terminou

Rode, **depois da sua última mudança**, `bun run typecheck` e todos os testes (`bun run test` e o
`uv run pytest` do mailer). No relatório, **copie a última linha da saída de cada comando**.
Se não rodou um comando, escreva "não rodei". Nunca diga que um teste passa sem ter visto a saída.

## Nomes

- Identificadores (tabelas, colunas, valores, código, arquivos) **em inglês**; comentários e docs em português.
- Atendente é `staff` (inclui a LLM). **Nunca** `agent`, `operator` nem tabela `user`.
- Nenhum identificador pode ser palavra-chave do Postgres, TypeScript ou Python, nem as não reservadas.
- Detalhes e commits: `docs/conventions.md`.

## Fatos do ambiente (valem mais que a sua memória)

- Lockfiles (`bun.lock`, `uv.lock`) são commitados, nunca vão para o `.gitignore`.
- Postgres 18: o volume monta em `/var/lib/postgresql`, sem `/data`.
