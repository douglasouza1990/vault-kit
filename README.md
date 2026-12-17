# vault-kit

Documenta procedures, funções, tabelas e views de bancos PostgreSQL em notas Markdown
(uma por objeto), mantém as descrições em dia com o Claude e audita as que ficaram erradas.
Funciona em macOS e Windows (Linux deve funcionar; não testado).

Cada pessoa usa **os bancos a que tem acesso**: nenhum host, usuário ou senha vive no código.

## Requisitos
- Python 3.11 ou mais novo (usa `tomllib`)
- `pip install psycopg2-binary`
- Claude Code instalado e logado (`claude` no PATH): só para descrever e auditar. Sem ele, tudo funciona exceto `refresh`/`audit`.

## Começar
```
python vk.py init            # cria a pasta de dados e um targets.toml de exemplo
# edite o targets.toml: um bloco [targets.<nome>] por banco que você acessa
python vk.py targets         # confere
python vk.py vault --target <nome> full-coverage   # primeira cobertura (só leitura no banco, não usa o Claude)
python vk.py weekly --only <nome>                  # relink + refresh + audit + lint
python vk.py schedule install                      # agenda toda segunda 07:00
```
Pasta de dados: `$VAULT_KIT_HOME`; senão `~/Library/Application Support/vault-kit` (Mac),
`%APPDATA%\vault-kit` (Windows), `~/.config/vault-kit` (Linux).

## Senha
Em cada target, use `password_env` (nome de variável de ambiente) ou `password_file`. Sem nenhum dos dois, o
libpq usa `~/.pgpass` (Mac) ou `%APPDATA%\postgresql\pgpass.conf` (Windows). Nunca coloque senha no `targets.toml`
se ele puder ir para o git. `read_only = true` (padrão) força `default_transaction_read_only=on`.

## Custo
- `full-coverage`, `relink`, `index`, `lint`, `html`: só leitura do catálogo do banco, sem Claude.
- `refresh` e `audit` chamam `claude -p` (Sonnet) e gastam cota. `weekly --skip-refresh` pula os dois.

## Limites conhecidos
- Objeto cujo nome não vira arquivo seguro (separador, `..`, caractere proibido no Windows ou nome reservado como `con`, `aux`, `nul`) é ignorado com um aviso, e não ganha nota.
- O agendamento no Windows usa `schtasks`; não foi testado fora do Mac.
- `lint_standards.py` traz as regras de padrão do time de origem (PK, cabeçalho, `sp_` x tabela); ajuste ao seu padrão.

Processo para o Claude seguir: veja `CLAUDE.md`.
