# Piloto de handoff no GitHub Actions

O piloto da [#157](https://github.com/gentests-ai/gentests-os/issues/157) usa uma revisão Git isolada e o journal Git `gt-handoff-157-state`. A política externa e o workflow vêm desativados por padrão. A regra de entrada atende rotas configuráveis conforme a [#158](https://github.com/gentests-ai/gentests-os/issues/158). O GitHub Actions conduz as fases por um único disparo manual. O parecer vem do AGT-QA por meio de um serviço com identidade própria.

## Integração

1. Revisar o diff e o SHA com AGT-QA. Confirmar a decisão para o piloto, agente habilitado, identidade do operador, ref, revisão, critérios, vigências, acesso Git e política de custo zero. GitHub requer que o arquivo do workflow esteja na branch padrão para habilitar `workflow_dispatch`. Integrá-lo exige a autorização aplicável. Usar como alvo a ref Git exata permitida na decisão.
2. Provisionar somente com autorização a branch de estado `gt-handoff-157-state`, com `gt-handoff-157.json` inicial contendo `{"schema":1,"transfers":{}}`. Restringir atualizações ao controlador, bloquear exclusão e force push e impedir que o workflow altere branches de trabalho ou a principal. O controlador usa `contents:write` para o CAS do journal. Os jobs que publicam na #157 e na caixa de entrada da #158 recebem `issues:write`. Se as permissões efetivas do GitHub não permitirem impor essa fronteira, manter o piloto desligado. O executor do especialista precisa apenas de leitura da revisão e acesso ao seu ledger privado.
3. Restringir o runner Linux dedicado ao workflow e à ref autorizados por configuração externa ao YAML. Usar um UID distinto para cada serviço de especialista e para o runner. Limitar egress do especialista, sem acesso a segredos do Actions, escrita em repositório, execução arbitrária por dados do handoff ou consumo pago. O piloto usa o Git para isolamento da revisão e persistência do controlador. Requer um runner com canal para o especialista, sem depender de um GitHub Environment separado.
4. Instalar `/etc/gt-handoff-157/policy.json` sob controle da autoridade, diretório e arquivo protegidos contra escrita pelo runner. Campos de topo: `enabled`, `environment: "git-pilot"`, `paid_execution: false`, `repository`, `ref`, `workflow_ref`, `publishers` (IDs GitHub como strings), `routes` (triplas remetente/destinatário/competência), `agents` e `decisions`. Cada agente declara `enabled`, `competencies`, `permissions`, contrato (`path`, `version`, `sha256`, `authorized`, `not_before`, `expires`), UID e socket para quem recebe. Opcionalmente usar `max_active`. Cada decisão declara `approved`, `revoked`, `actor_id`, validade Unix e o objeto `request` com `repository`, `issue: 157`, `mission`, `task`, `revision`, `sender`, `recipient`, `authority`, `scope: "read-only"`, `competency`, `artifact`, `criteria`, `next_action` e `depends_on`. Fixar uma decisão positiva para uma etapa de baixo risco, com dados publicáveis. Um contrato em proposta exige habilitação expressa atestada pela autoridade na política.
5. Executar `python -m scripts.gt_handoff_recipient CONFIG` com o UID de AGT-QA. O arquivo protegido do serviço define `agent`, `runner_uid`, `socket`, `db`, `binding_sha256` e `handlers`. O binding é o JSON canônico de `request`, `contracts` (caminho, versão e SHA-256 por agente) e `delivery` (SHA-256, revisão, caminho e URL do artefato), conforme `dispatch` em `scripts/gt_handoff_actions.py`. O diretório do socket deve ser controlado pelo serviço ou administrador, com acesso restrito ao runner. Cada handler é um argv fixo, com executável absoluto, que recebe o envelope em JSON pela entrada padrão. O handler recebe o ID para correlacionar seu próprio registro, e emite `received`, `accepted` ou `returned`, `started` e `completed`, conforme a fase. A devolução inclui `reason` e `next_action`. A conclusão inclui `verdict` (`approved` ou `changes_required`), `delivery`, uma lista `checks` com `criterion`, `result` e `finding`, e `next_action`. Configurar verificações do QA para o artefato fixado. O runtime autentica o UID pelas credenciais do socket e persiste o aceite antes de liberar início e revisão.
6. Após autorização operacional, habilitar a flag do workflow e a política da ref aprovada. O operador autorizado inicia uma execução com `issue=157` e `authority` igual à decisão. Conferir a correspondência do SHA, run, journal, recibos de AGT-QA e registro da issue.

## Recuperação e reversão

Uma reserva Git é persistida antes de cada submissão. Uma resposta incerta bloqueia a repetição automática da fase. Retomar a transferência com a mesma decisão vigente para consultar o recibo existente. Se ele continuar ausente, encaminhar o ID e as reservas ao Scrum Master para reconciliação por quem opera o especialista. A perda ou corrupção do journal exige recuperação da evidência histórica antes de reativar. O controlador exige um arquivo previamente provisionado. Consultas transitórias ao journal têm até três tentativas, com timeout de rede de cinco segundos por tentativa. Ao esgotar as tentativas, restabelecer o acesso e reconciliar com o histórico Git. Resultado sem evidência íntegra fica registrado como não verificado, com publicação possível e sem repetir a etapa.

Se apenas a publicação falhar, usar `recover_publication` com o ID observado e a mesma ref/SHA. Essa opção usa o resultado persistido. Depois de uma criação de comentário incerta, a recuperação procura o corpo exato publicado pelo bot. Se o comentário continuar ausente, preservar a reserva até confirmação administrativa. Uma falha explícita de permissão ou validação libera a publicação para uma tentativa posterior.

Para reverter, desabilitar o fluxo e preservar o journal, os recibos e o registro canônico. Se o código já tiver sido integrado, preparar um revert do commit pela trilha de revisão aplicável.

## Entrada por label e caixa de entrada de QA

Na rota por label, Dev disponibiliza o artefato no commit autorizado e aplica a label existente `gt47-agent:AGT-QA` na #157 aberta. O workflow de `issues:labeled` precisa estar registrado na branch padrão. O job `inbox` roda em `ubuntu-latest` e lê a variável de repositório `GT_HANDOFF_INBOX_POLICY` com uma projeção JSON da política aprovada, administrada fora da issue e sem segredos. Pode omitir o caminho do socket. A projeção e a política do runner dedicado fixam `label_route.controller_sha` para o SHA do controlador na branch padrão e `label_route.authority` para a decisão provisionada, cujo `request.revision` é o SHA da entrega. O evento deve vir do operador autorizado na decisão. O corpo da issue e suas demais labels são tratados como dados.

O controlador reserva o handoff no journal e publica na #158 o ID, a revisão, a referência do artefato e o run original. O job hospedado confirma o comentário pela API e grava a URL no journal. O job dedicado revalida a política local e confere o mesmo ID e a URL da #158 no journal antes de acionar o especialista. O job hospedado exige `issues:write` para a caixa de entrada e `contents:write` para o journal. O job dedicado de execução tem apenas `contents:write` para suas transições. A publicação final na #157 vincula a caixa de entrada e os eventos de recebimento e aceite registrados a partir do serviço autenticado de AGT-QA.

Em timeout de publicação, a reserva permanece. A retomada procura o comentário original do bot com corpo idêntico antes de permitir a execução. Uma falha explícita de acesso ou validação na #158 pode ser retomada após correção. O comentário comprova a entrega à caixa de entrada. O evento `received` comprova o recebimento do destinatário e o evento `accepted` comprova a troca do responsável.


### Habilitação por etapa

Após autorização e comprovação das permissões do journal, o cenário assistido usa
`GT_HANDOFF_PILOT_ENABLED=true` com `GT_HANDOFF_REMOTE_ENABLED` ausente ou
diferente de `true`. O job hospedado registra a entrega na #158 e grava o vínculo.
O job dedicado é pulado, inclusive quando houver um `workflow_dispatch` manual
para iniciar a execução.

A execução pelo serviço autenticado de QA exige também
`GT_HANDOFF_REMOTE_ENABLED=true`, decisão vigente para essa etapa e verificação
do runner e do canal. O sucesso da publicação hospedada é evidência de entrega
à caixa de entrada. O recebimento e o aceite de QA exigem evidências próprias.
A recuperação explícita de um resultado já persistido, por
`recover_publication`, continua disponível sob a autorização vigente de
publicação, com o piloto habilitado.
