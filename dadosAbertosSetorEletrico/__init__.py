import asyncio
import json
import logging
from typing import Any, Dict, Optional
import httpx
import pandas as pd
import requests


logger = logging.getLogger(__name__)


class dadosAbertosSetorEletrico:

    DEFAULT_HEADERS = {
        # User-Agent identificando a biblioteca para os portais de dados abertos
        'User-Agent': 'DadosAbertosSetorEletrico/1.0',

        # Negociação de conteúdo
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
        'Accept-Language': 'pt-BR,pt;q=0.9,en;q=0.8,en-US;q=0.7',

        # Controle de conexão e cache
        'Connection': 'keep-alive',
        'Cache-Control': 'max-age=0',

        # Headers adicionais comuns em navegadores
        'Upgrade-Insecure-Requests': '1',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'none',
        'Sec-Fetch-User': '?1',
    }

    def __init__(self, instituicao: str):
        """
        Inicializa a classe com a instituição desejada: CCEE, ONS ou ANEEL.
        Define a URL base (host) de onde os dados serão buscados.
        """
        self.api = '/api/3/action/'  # Caminho comum da API CKAN usada por todas as instituições

        # Define a URL base dependendo da instituição informada
        if str.lower(instituicao) == "ccee":
            self.host = 'https://dadosabertos.ccee.org.br'
        elif str.lower(instituicao) == "ons":
            self.host = 'https://dados.ons.org.br'
        elif str.lower(instituicao) == "aneel":
            self.host = 'https://dadosabertos.aneel.gov.br'
        else:
            raise ValueError("Instituição não encontrada!")  # Gera erro se a instituição for inválida

        self.headers = self.DEFAULT_HEADERS.copy()

    def listar_produtos_disponiveis(self):
        """
        Retorna uma lista com todos os produtos disponíveis na API.
        Cada produto representa um conjunto de dados públicos que pode ser consultado.
        """
        r = requests.get(self.host + self.api + "package_list", headers=self.headers)
        return r.json()

    def __buscar_resource_ids_por_produto(self, produto: str):
        """
        Retorna os IDs dos arquivos (resources) relacionados a um produto.
        Cada resource_id representa uma tabela acessível via API.
        """
        r = requests.get(self.host + self.api + f"package_show?id={produto}", headers=self.headers)
        return [item['id'] for item in r.json()['result']['resources'] if 'id' in item]

    async def __fetch_offset(self, client, resource_id, offset, limit):
        """
        Função assíncrona que busca um pedaço (pagina) dos dados de um resource_id específico.
        Trabalha com paginação (offset) e número máximo de registros (limit).
        """
        url = f"{self.host}{self.api}datastore_search?resource_id={resource_id}&limit={limit}&offset={offset}"
        try:
            resp = await client.get(url, timeout=30)  # Realiza a requisição de forma assíncrona
            data = resp.json()
            return data.get("result", {}).get("records", [])  # Retorna apenas os dados (registros)
        except Exception as e:
            print(f"[{resource_id}] Offset {offset} falhou: {e}")
            return []  # Retorna lista vazia em caso de erro

    async def __baixar_resource_completo(self, client, resource_id, limit=10000):
        """
        Função assíncrona que baixa todos os dados de um único resource_id, lidando com paginação.
        """
        offset = 0
        todos_registros = []

        # Laço que busca página por página (de 10 mil em 10 mil)
        while True:
            registros = await self.__fetch_offset(client, resource_id, offset, limit)
            if not registros:
                break  # Para quando não houver mais dados
            todos_registros.extend(registros)  # Junta os dados
            offset += limit  # Vai para a próxima página

        return todos_registros

    @staticmethod
    def __serializar_filtros(filtros: Optional[Dict[str, Any]]) -> Optional[str]:
        """Valida e serializa os filtros para o parâmetro CKAN filters."""
        if filtros is None:
            return None
        if not isinstance(filtros, dict) or any(
            not isinstance(coluna, str) or not coluna for coluna in filtros
        ):
            raise ValueError("filtros deve ser um dicionário com nomes de colunas.")
        if not filtros:
            return None
        try:
            return json.dumps(filtros, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("Os valores de filtros devem ser serializáveis em JSON.") from exc

    async def __consultar_ckan_filtrado(
        self, client: httpx.AsyncClient, action: str, params: Dict[str, Any], contexto: str
    ) -> Dict[str, Any]:
        """Não confunde falhas da API com uma consulta sem resultados."""
        try:
            resp = await client.get(self.host + self.api + action, params=params, timeout=30)
            data = resp.json()
            if (action == "datastore_search" and isinstance(data, str)
                    and "Action name not known: datastore_search" in data):
                raise NotImplementedError(
                    f"O portal {self.host} não disponibiliza datastore_search; "
                    "o parâmetro filtros não é suportado."
                )
            if not isinstance(data, dict):
                raise ValueError(f"Resposta CKAN inválida (HTTP {resp.status_code}).")
            if resp.is_error or data.get("success") is not True:
                raise RuntimeError(
                    f"Erro da API CKAN (HTTP {resp.status_code}): "
                    f"{data.get('error', 'resposta sem sucesso')}"
                )
            resultado = data.get("result")
            if not isinstance(resultado, dict):
                raise ValueError("Resposta CKAN sem resultado válido.")
            return resultado
        except NotImplementedError:
            raise
        except (httpx.HTTPError, ValueError, RuntimeError) as exc:
            raise RuntimeError(f"Falha no download filtrado ({contexto}): {exc}") from exc

    async def __baixar_resource_filtrado(
        self, client: httpx.AsyncClient, resource_id: str, filtros_json: str
    ) -> list:
        offset = 0
        registros = []
        colunas = set(json.loads(filtros_json))
        while True:
            resultado = await self.__consultar_ckan_filtrado(
                client,
                "datastore_search",
                {"resource_id": resource_id, "limit": 10000, "offset": offset,
                 "filters": filtros_json},
                f"recurso {resource_id}, offset {offset}, colunas {sorted(colunas)}",
            )
            # Confirma que nenhuma coluna filtrada foi ignorada pela API.
            fields = resultado.get("fields")
            if not isinstance(fields, list) or any(
                not isinstance(field, dict) or "id" not in field for field in fields
            ):
                raise RuntimeError(f"Esquema CKAN inválido no recurso {resource_id}.")
            ausentes = colunas - {field["id"] for field in fields}
            if ausentes:
                raise ValueError(
                    f"Colunas de filtro ausentes no recurso {resource_id}: "
                    f"{', '.join(sorted(ausentes))}."
                )
            pagina = resultado.get("records")
            if not isinstance(pagina, list) or any(
                not isinstance(registro, dict) for registro in pagina
            ):
                raise RuntimeError(f"Registros CKAN inválidos no recurso {resource_id}.")
            if not pagina:
                return registros
            registros.extend(pagina)
            # O servidor pode limitar a página a menos de 10 mil registros.
            offset += len(pagina)

    async def __baixar_produto_filtrado(
        self, produto: str, filtros_json: str
    ) -> Optional[pd.DataFrame]:
        async with httpx.AsyncClient(headers=self.headers) as client:
            dados = await self.__consultar_ckan_filtrado(
                client, "package_show", {"id": produto}, f"produto {produto}"
            )
            recursos = dados.get("resources")
            if not isinstance(recursos, list) or any(
                not isinstance(recurso, dict) or not recurso.get("id") for recurso in recursos
            ):
                raise RuntimeError(f"Recursos CKAN inválidos para o produto {produto}.")
            # PDFs e formatos alternativos sem DataStore não suportam filters.
            ids = [recurso["id"] for recurso in recursos
                   if recurso.get("datastore_active") is not False]
            if not ids:
                raise NotImplementedError(
                    f"O produto {produto} não possui recursos com DataStore disponíveis; "
                    "o parâmetro filtros não é suportado."
                )
            ignorados = len(recursos) - len(ids)
            if ignorados:
                logger.info("Produto %s: %s recurso(s) sem DataStore ignorado(s).",
                            produto, ignorados)
            tarefas = [asyncio.create_task(
                self.__baixar_resource_filtrado(client, rid, filtros_json)
            ) for rid in ids]
            try:
                resultados = await asyncio.gather(*tarefas)
            except BaseException:
                # Não retorna um DataFrame parcial nem deixa downloads ativos
                # quando um dos recursos falha, inclusive em notebooks.
                for tarefa in tarefas:
                    tarefa.cancel()
                await asyncio.gather(*tarefas, return_exceptions=True)
                raise
        registros = [registro for resultado in resultados for registro in resultado]
        return pd.DataFrame(registros) if registros else None

    async def baixar_dados_produto_completo_async(
        self, produto: str, filtros: Optional[Dict[str, Any]] = None
    ) -> Optional[pd.DataFrame]:

        """
        Função principal assíncrona para baixar todos os dados de um produto.
        Acessa vários resource_ids em paralelo e junta os dados num único DataFrame (tabela).
        Se filtros for um dicionário não vazio, usa o parâmetro filters do CKAN.
        Recursos sem DataStore são ignorados; falhas e colunas inválidas geram erros.
        """
        filtros_json = self.__serializar_filtros(filtros)
        if filtros_json is not None:
            return await self.__baixar_produto_filtrado(produto, filtros_json)

        print("Iniciando download assíncrono...")
        ids = self.__buscar_resource_ids_por_produto(produto)  # Busca os IDs dos arquivos (resources)

        # Cria um cliente HTTP assíncrono
        async with httpx.AsyncClient(headers=self.headers) as client:
            # Cria uma lista de tarefas assíncronas, uma para cada resource_id
            tarefas = [self.__baixar_resource_completo(client, rid) for rid in ids]
            # Executa todas as tarefas ao mesmo tempo
            resultados = await asyncio.gather(*tarefas)

        # Junta todos os registros em uma única lista
        todos_registros = [item for sublist in resultados for item in sublist]

        # Retorna um DataFrame com os dados (ou None se não houver nada)
        return pd.DataFrame(todos_registros) if todos_registros else None

    def baixar_dados_produto_completo(
        self, produto: str, filtros: Optional[Dict[str, Any]] = None
    ) -> Optional[pd.DataFrame]:
        """
        Versão compatível com ambientes normais (como scripts Python).
        Em ambientes com loop ativo, orienta o uso do método assíncrono.
        filtros é um dicionário opcional de condições aplicadas pelo DataStore.
        """
        try:
            # Detecta um loop ativo para orientar o uso do método assíncrono.
            asyncio.get_running_loop()
        except RuntimeError:
            # Caso contrário, executa o método assíncrono do zero
            if filtros is None:
                return asyncio.run(self.baixar_dados_produto_completo_async(produto))
            return asyncio.run(self.baixar_dados_produto_completo_async(produto, filtros=filtros))

        raise RuntimeError(
            "Um event loop assíncrono já está em execução. "
            "Execute `await cliente.baixar_dados_produto_completo_async("
            "'nome_do_produto')`."
        )
