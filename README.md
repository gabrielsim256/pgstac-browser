# pgSTAC Browser (plugin QGIS) — v0.5.3

Busca itens e carrega assets STAC **direto do banco pgSTAC** (PostgreSQL), sem
precisar de STAC API. Padrão configurado: servidor `10.7.16.32:30432`, banco
`pgstac`, schema `pgstac`, tabela `items`. Testado com pgSTAC 0.10.

Não usa nenhuma biblioteca Python externa (nada de pystac / pystac-client), então
não entra em conflito com o Python do QGIS.

## Instalação

1. QGIS › Complementos › Gerenciar e instalar complementos › **Instalar a partir do ZIP**
   e escolha `pgstac_browser.zip`. Se a versão 0.1 estiver instalada, ela é substituída.
2. Ative o **pgSTAC Browser**. Ele aparece na barra de ferramentas e no menu Banco de dados.

Requer QGIS 3.22 ou mais novo.

## Conexão com o banco

- **Botão +** no painel: cria a conexão “pgSTAC IGC” (10.7.16.32:30432 / pgstac)
  com o seu usuário. O QGIS pede a senha ao conectar.
- Ou **Navegador › PostgreSQL › Nova conexão**, usando uma *configuração de
  autenticação* para guardar a senha com segurança.

Escolha a conexão, confira o schema (`pgstac`) e clique em **Conectar**.

## Área de busca

Funciona como o Catálogo STAC da intranet:

- **Desenhar no mapa**: clique para adicionar vértices; **clique direito**,
  **duplo clique** ou **Enter** aplica; **Backspace** desfaz o último ponto;
  **Esc** cancela. Com um único clique (e depois clique direito ou Enter) a
  busca é por **ponto**: traz as folhas que contêm aquele local.
- **Máscara**: escolha uma camada vetorial do projeto (por exemplo, limites de
  subprefeituras), em qualquer SRC. Sem marcar nada, a busca usa a camada
  inteira; com **Só selecionadas**, usa apenas as feições selecionadas, e
  mudar a seleção refaz a busca automaticamente. Ao remover a seleção (ou a
  camada), a lista e os contornos dos resultados são limpos.
- **Filtro**: área desenhada, camada de máscara, extensão atual do mapa ou nenhum.

Ao terminar o desenho a busca roda sozinha (dá para desligar). Os contornos dos
resultados aparecem no mapa em verde, a área de busca em laranja tracejado e o
item selecionado na lista em amarelo. Nada disso cria camadas no projeto. Se
quiser os contornos como camada, use **Footprints**.

## Outros filtros e resultados

Coleções (nenhuma marcada = todas), período, cobertura de nuvens e parte do id.
**Mais resultados** traz a próxima página.

**Carregar** (ou duplo clique) carrega o asset; num item, carrega todos os assets
raster/vetoriais. **Carregar tudo** carrega os assets de todos os itens da lista
(pede confirmação acima de 20 assets ou se houver mais páginas não trazidas).
Imagens que já estão no projeto não são carregadas de novo.

Cada camada recebe o nome da própria imagem (ex.: `SF-23-Y-C-VI-2-NE-E_webp`) e
entra num grupo por coleção, no topo do painel de camadas:
`ortofotos-23-24 MinIO`. PDFs, planilhas e documentos abrem no programa padrão do
sistema (duplo clique ou botão direito › Abrir) quando o `href` é um caminho de
rede ou um link http. **Zoom** vai para os itens selecionados na lista; sem seleção (por exemplo,
depois de **Carregar tudo**), vai para as imagens da lista que estão no mapa,
pela extensão real de cada camada. Só se nenhuma estiver carregada ele usa todos
os itens da lista. **JSON** mostra o item
completo.

## SRC das ortofotos

Cada camada usa o SRC gravado no próprio arquivo (as ortofotos do MinIO já têm
o SRC definido).

## O que fica no PostgreSQL e o que fica no MinIO

O pgSTAC é o **catálogo**: cada linha de `pgstac.items` é um JSON com id, data,
geometria, propriedades e a lista de assets, mas cada asset é só um **link**
(`href`) para o arquivo. As imagens (COGs) ficam no MinIO. A busca usa apenas o
PostgreSQL; para **carregar** uma imagem, o QGIS precisa ler o arquivo no MinIO.

## Acesso ao MinIO

O plugin já vem configurado para o MinIO do IGC: endpoint `http://s3.igc.local`
e **Bucket público** marcado (os buckets permitem leitura anônima). Não é
preciso configurar nada. Para buckets privados, desmarque **Bucket público** e
preencha o grupo **Acesso ao MinIO**:

1. **Endpoint**: endereço da **API S3** do MinIO, por exemplo
   `http://minio-api.igc.local` ou `http://minio.igc.local:9000`. Não use o
   endereço do console (`minio.igc.local/browser`). Com `http://` ou `https://`
   na frente, o HTTPS é definido pelo endereço.
2. **Credenciais**: clique no **+** do seletor de autenticação, escolha o tipo
   **Básica** e preencha usuário = *access key* e senha = *secret key*. Uma chave
   pode ser criada no console do MinIO em *Access Keys*. A chave fica no banco
   cifrado do QGIS, não no plugin.

Os assets `s3://bucket/caminho` são lidos por `/vsis3/`. Assets com URL
`http(s)://` **do mesmo endpoint** também passam por `/vsis3/` (com assinatura),
então funcionam em buckets privados. Outras URLs http usam `/vsicurl/`. Em
todos os casos o QGIS lê só os blocos da imagem que está mostrando, sem baixar o
arquivo inteiro.

As opções do MinIO são aplicadas quando o QGIS abre, então projetos salvos com
essas camadas abrem normalmente. Pode aparecer o pedido da senha mestra do QGIS.

## Detalhe técnico: itens “desidratados”

Desde o pgSTAC 0.6, `items.content` não guarda o que já está no `base_item` da
coleção (por exemplo `type` e `roles` dos assets definidos em `item_assets`).
O plugin reconstrói o item completo em Python (mesma lógica do `pypgstac`)
antes de mostrar os assets.

O usuário do banco só precisa de `SELECT` em `pgstac.items` e
`pgstac.collections` (e `USAGE` no schema).

## Arquivos

- `pgstac_db.py`: SQL e hidratação (sem dependência do QGIS)
- `assets.py`: tipos de asset, MinIO/GDAL, footprints
- `dock.py`: painel
- `maptool.py`: ferramenta de desenho da área de busca
- `tasks.py`: consulta em segundo plano
- `plugin.py`, `__init__.py`, `metadata.txt`: registro no QGIS

## Desenvolvimento

O código do plugin fica em `pgstac_browser/`. Para gerar o ZIP de instalação:

```
python build_zip.py
```

Isso cria `pgstac_browser-<versão>.zip`, com a versão lida de
`pgstac_browser/metadata.txt`.

Para publicar uma versão nova:

1. Aumente `version=` em `pgstac_browser/metadata.txt`.
2. Gere o ZIP com `python build_zip.py`.
3. No GitHub, crie uma *Release* com a tag `v<versão>` e anexe o ZIP.

Durante o desenvolvimento, dá para ligar a pasta `pgstac_browser` direto à pasta
de complementos do QGIS (no Windows,
`%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\`) e recarregar com o
complemento *Plugin Reloader*.
