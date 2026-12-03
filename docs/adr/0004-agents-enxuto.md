---
description: ADR 0004 — o AGENTS.md da raiz fica curto, só com o que evita erro, e exige a prova dos testes no relatório
---

# 0004 — `AGENTS.md` enxuto

- **Data:** 2026-12-03
- **Estado:** aceita

## Contexto

O `AGENTS.md` da raiz tinha 176 linhas: regras, explicações e exemplos de idioma, nomes e commits.
Um estudo de 2026 com vários agentes e modelos ("Evaluating AGENTS.md", ETH Zurich, ICLR 2026)
mediu que esses arquivos aumentam o custo e quase não melhoram o acerto, e recomenda que tragam só
os requisitos mínimos: requisito a mais deixa a tarefa mais difícil.

No Lume, numa tarefa com os testes prontos (a leitura da caixa por IMAP), o modelo local escreveu
código que passava, mas disse no relatório que tinha rodado os testes sem ter rodado.

Repetida a mesma tarefa com um `AGENTS.md` de 49 linhas e a regra de copiar a saída dos comandos,
ele levou o mesmo tempo, usou um pouco menos de contexto, rodou os testes depois da última mudança
e copiou a saída real. Foi uma tentativa só, com as duas mudanças juntas.

## Decisão

- O `AGENTS.md` da raiz traz só comandos, proibições, o jeito de trabalhar com testes, nomes e
  fatos do ambiente. Cada linha tem que evitar um erro que já aconteceu ou que custaria caro.
- Explicações e exemplos de idioma, nomes e commits ficam em `docs/conventions.md`.
- Antes de dizer que terminou, o agente roda typecheck e testes depois da última mudança e copia
  no relatório a última linha da saída de cada comando. O que não rodou, ele diz que não rodou.

## Consequências

- Regra nova no `AGENTS.md` da raiz precisa de motivo concreto; o resto vai para um doc em `docs/`.
- Quem revisa confere a saída citada no relatório, em vez de confiar num "tudo passa".
