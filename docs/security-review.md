# Revisão de segurança e desempenho

Data: 27/11/2026.

## Escopo e conclusão

Foram revisados os dois repositórios, as rotas antigas e Extracta, uploads, renderização PDF, chamadas NVIDIA, persistência, concorrência, exportação e dependências instaladas. As correções foram aplicadas ao código local. Esta rodada não é um pentest independente nem uma certificação de segurança corporativa.

O sistema continua sendo um MVP de uso individual no computador local. Não possui login corporativo, permissões por usuário ou segregação por empresa. Os nomes de conferentes são informados pelo operador e não constituem identidade autenticada. Não disponibilize a API por proxy ou rede compartilhada como se essas proteções já existissem.

## Problemas encontrados e correções

1. O comando local escutava em todas as interfaces. Agora `python run.py` utiliza 127.0.0.1 e não confia em cabeçalhos de proxy. O middleware rejeita conexões remotas e hosts diferentes de localhost ou endereços de loopback permitidos.
2. CORS restringia leitura no navegador, mas não impedia sozinho o envio de ações por uma página externa. A API agora rejeita explicitamente Origin fora da lista configurada, inclusive em uploads. A validação de Host também impede o uso simples de DNS rebinding para contornar o endereço local.
3. Havia limite por arquivo, mas não por requisição completa, lote ou quantidade de lotes na fila. Os padrões agora são 55 MB por requisição, 50 MB por lote e três lotes admitidos por processo. A fila cheia retorna 429 e Retry After. O tamanho é conferido pelo Content Length e durante leitura em fluxo, incluindo uploads sem esse cabeçalho.
4. Uma página PDF muito grande poderia consumir memória excessiva na renderização apesar de o arquivo ser pequeno. PDFs são inspecionados antes de serem armazenados para processamento e o OCR confere o limite de 25 milhões de pixels. PDFs protegidos por senha e excesso de páginas são rejeitados.
5. O fluxo antigo podia enviar documentos à NVIDIA enquanto a permissão Extracta estava desabilitada. A mesma permissão agora é exigida tanto no endpoint quanto no serviço antigo. A configuração local permanece desabilitada. Os testes desse caminho usam extração simulada e permissão explícita somente dentro do teste.
6. A exportação antiga gravava textos de documento como possíveis fórmulas. Agora todos os campos textuais são células literais, como no Excel Extracta. O download GET antigo permanece compatível, mas não altera status. O frontend usa POST para a exportação que registra mudança de estado.
7. Erros internos podiam revelar detalhes no resultado antigo. As falhas não previstas retornam mensagem genérica. A API inclui um identificador de requisição, sem registrar seu corpo, e o banco omite parâmetros SQL nas mensagens de erro. O processamento antigo também deixa de expor diretamente o texto de exceções.
8. A listagem de lotes carregava relatórios completos e só depois descartava evidências e auditoria. O PostgreSQL agora projeta somente os metadados necessários à listagem. A resposta detalhada ao navegador omite cache e snapshots internos, que continuam preservados no servidor. Tentativas anteriores são resumidas na resposta.
9. A consulta inicial de histórico no frontend podia terminar depois de um novo processamento e substituir seu resultado. A combinação agora preserva os pedidos já presentes. O polling também remove seus listeners de cancelamento ao concluir cada espera.

As respostas incluem no store, nosniff, política de referência restrita e bloqueio de enquadramento. Esses cabeçalhos não substituem autorização nem tornam o processamento de arquivos hostis completamente isolado.

## Auditoria das dependências

A primeira execução de pip audit encontrou 42 avisos conhecidos associados ao Pillow 12.3.0 instalado. Isso não significa que todas as falhas eram exploráveis pelas rotas atuais. O Pillow foi atualizado para 13.0.0 e a faixa declarada no projeto passou a exigir essa versão ou superior dentro da série 13.

A segunda execução de pip audit não encontrou vulnerabilidades conhecidas nas dependências públicas analisadas. O pacote interno adi backend não existe no PyPI e foi excluído da consulta de vulnerabilidades públicas; seu código foi revisado e testado nesta rodada. Npm audit também retornou zero vulnerabilidades conhecidas. Esses resultados representam a base consultada na data da revisão e precisam ser repetidos futuramente.

A ferramenta Python foi instalada em um ambiente isolado em `tmp/security-audit`, ignorado no Git. Somente nomes e versões de pacotes foram consultados. Nenhum PDF, chave de API ou conteúdo de configuração foi enviado pelas auditorias.

## Verificação

Os testes adversariais cobrem conexão remota com cabeçalho forjado, Host externo, Origin não permitida, requisição excessiva com e sem Content Length, limite total de lote, fila cheia, liberação de capacidade após erro, PDF com dimensões extremas, PDF criptografado, bloqueio do provedor externo e fórmulas na exportação antiga.

Também verificam que erros não expõem uma chave simulada, que o identificador de requisição é correlacionável ao log e que snapshots internos não chegam ao navegador nem são apagados da persistência. Os testes existentes de PDF real, aprovação, Excel e PostgreSQL continuam sendo executados para detectar regressões.

Na validação final, sessenta e quatro testes do backend passaram com OCR real e PostgreSQL habilitados. Os dezesseis testes do frontend passaram, assim como Ruff, ESLint, build e verificação de compatibilidade das dependências. A recuperação NVIDIA permaneceu simulada nos testes; os PDFs reais não foram enviados ao provedor.

## Antes de uso corporativo compartilhado

1. Integrar login corporativo e permissões verificadas no servidor para consultar, corrigir, aprovar e exportar.
2. Definir isolamento dos documentos por empresa, equipe e usuário. UUID não é autorização.
3. Tornar a trilha de auditoria apropriada ao negócio, com identidade autenticada, restrições de alteração e política de retenção.
4. Processar PDFs em ambiente isolado com limites de CPU, memória e tempo, além de análise de arquivos conforme a política da empresa. Threads e limites de pixels não equivalem a uma sandbox.
5. Validar transporte, armazenamento, credenciais de banco com menor privilégio, backups e restauração. A cópia de PDFs locais também precisa de uma estratégia de recuperação.
6. Implantar verificações contínuas de dependências, processos de atualização, versões reproduzíveis e testes de segurança independentes antes da exposição em rede.

Não foram criadas contas, escolhidos fornecedores de identidade, alteradas permissões do Supabase ou publicadas mudanças nos serviços em nuvem durante esta revisão.

## Referências

[OWASP File Upload Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/File_Upload_Cheat_Sheet.html) orienta limites, validação e isolamento de arquivos. A [documentação do Starlette](https://www.starlette.io/middleware/) diferencia CORS e validação de host. As [notas oficiais do Pillow 13](https://pillow.readthedocs.io/en/stable/releasenotes/13.0.0.html) registram as correções da dependência atualizada.
