# vault-kit — como o Claude deve usar o vault

O vault é a documentação do banco, uma nota `.md` por objeto. Ele existe para o Claude não chutar sobre o banco.

## Primeiro uso (usuário sem conhecimento técnico)
Se o usuário disser "configura", "primeiro uso", "instala o vault" ou ainda não existe `targets.toml`, conduza você mesmo, em português simples, sem jargão, **uma pergunta por vez**. O usuário só responde; você roda os comandos.

0. Rode todos os `python vk.py ...` abaixo de dentro da pasta do vault-kit (`cd` para ela primeiro).
1. `python vk.py doctor` (no Windows, `python` pode ser `py`). Faltou Python 3.11+ ou `psycopg2`: instale (`pip install psycopg2-binary`) e rode de novo. Python ausente: explique como instalar em uma frase e pare.
2. Pergunte, com exemplo, só o que falta: nome curto do banco (ex.: `producao`), endereço do servidor (host), nome do banco, usuário, porta se não for 5432. Peça que copiem esses dados de quem administra o banco.
3. `python vk.py add-target <nome> --host ... --dbname ... --user ...`
4. **Senha: nunca peça nem aceite a senha no chat.** Rode `python vk.py set-password <nome>`: abre uma caixa de diálogo no computador dele e guarda em arquivo só dele. Se a caixa não abrir, peça que rode o comando no terminal.
5. `python vk.py check-connection <nome>`. Traduza o erro: senha errada, VPN desligada, SSL recusado (pergunte ao administrador qual `sslmode`).
6. `python vk.py vault --target <nome> full-coverage` (só lê o catálogo; pode demorar; avise isso antes). Rode em segundo plano se passar de alguns minutos.
7. Pergunte se quer atualização automática toda segunda. Se sim: `python vk.py schedule install`. Avise que as descrições gastam a cota do Claude dele e que `--skip-refresh` evita isso.
8. Pergunte: "Quer que qualquer conversa sua com o Claude saiba usar essa documentação?" (isso edita o arquivo de regras global dele). Se sim: `python vk.py install-rules`. Ele só acrescenta um bloco marcado, sem tocar no resto.
9. Feche com 3 linhas: onde estão as notas (`python vk.py targets`), como pedir ("explica a procedure X") e que toda resposta sobre o banco termina com `Fonte:`.

Regras: não edite `targets.toml` na mão; use `add-target`. Nunca leia `secrets/`. Nunca grave senha em arquivo do repo. Banco de produção: mantenha `read_only` (padrão).

## Regras
1. **Antes** de analisar, consultar ou criar objeto em um banco com vault: leia a nota do objeto (`procedures/`, `tables/`, `views/`): descrição, "Referenciado por" e "Erros já cometidos ao usar esta nota". Se a nota avisar que a definition mudou, confie no SQL, não no texto. Objeto sem nota: `python vk.py vault --target <nome> <objeto>`.
2. **Depois** de criar ou alterar objeto no banco: `python vk.py vault --target <nome> <objeto>`, depois `relink` e `index`.
3. **Se errar por causa de uma nota** (ambígua, incompleta, mal interpretada): corrija o `text` em `descriptions.json`, registre em `errata.json` (`{"<chave>": [{"date","error","clarification"}]}`) e regenere a nota. O próximo leitor vê o erro e não repete.
4. Descrições são 100% fiéis ao código, sem inferência.
5. **Fonte na resposta:** toda resposta sobre um banco com vault termina com uma linha:
   - leu nota: `Fonte: <vault>/<tipo>/<objeto>.md (documentado em AAAA-MM-DD)`
   - consultou o banco: `Fonte: query em <banco>` (mostrar o SQL)
   - nenhum dos dois: `Fonte: nenhuma — resposta de memória, não verificada`
   Se a nota estava defasada ou tinha errata, diga isso.
6. Nomeie o banco pelo nome do target (o de `targets.toml`), não por porta ou IP.

## Comandos
`python vk.py targets` lista os bancos declarados. `python vk.py vault|refresh|lint|html ...` repassa para os scripts. `python vk.py weekly` faz a manutenção. Detalhes e instalação: `README.md`.

## Anti-chute
Não afirme existência, estrutura ou conteúdo de objeto sem verificar na sessão (nota lida ou query). Sem fonte: verifique ou diga que não sabe.
