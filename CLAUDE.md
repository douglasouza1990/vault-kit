# vault-kit — como o Claude deve usar o vault

O vault é a documentação do banco, uma nota `.md` por objeto. Ele existe para o Claude não chutar sobre o banco.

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
