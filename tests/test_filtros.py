"""Testes do contrato público de filtros usando respostas HTTP CKAN simuladas."""
import json

import httpx
import pandas as pd
import pytest

from dadosAbertosSetorEletrico import dadosAbertosSetorEletrico


def resposta_ckan(resultado):
    return httpx.Response(200, json={"success": True, "result": resultado})


def pagina(registros, colunas=("MES_REFERENCIA", "SUBMERCADO")):
    return resposta_ckan({
        "records": registros,
        "fields": [{"id": coluna} for coluna in colunas],
    })


@pytest.fixture
def simular_http(monkeypatch):
    cliente_real = httpx.AsyncClient

    def instalar(handler):
        transporte = httpx.MockTransport(handler)

        def criar_cliente(*args, **kwargs):
            return cliente_real(*args, transport=transporte, **kwargs)

        monkeypatch.setattr("dadosAbertosSetorEletrico.httpx.AsyncClient", criar_cliente)

    return instalar


def recursos(*ids):
    return resposta_ckan({
        "resources": [{"id": rid, "datastore_active": True} for rid in ids],
    })


def test_filtros_sincrono_com_paginacao_e_recursos(simular_http):
    filtros = {"MES_REFERENCIA": "202611", "SUBMERCADO": ["NORTE", "SUDESTE & CENTRO-OESTE"]}
    chamadas = []
    registros = [
        {"MES_REFERENCIA": "202611", "SUBMERCADO": "NORTE"},
        {"MES_REFERENCIA": "202611", "SUBMERCADO": "SUDESTE & CENTRO-OESTE"},
    ]

    def handler(req):
        params = req.url.params
        if req.url.path.endswith("package_show"):
            assert params["id"] == "pld_horario"
            return resposta_ckan({"resources": [
                {"id": "a", "datastore_active": True},
                {"id": "b", "datastore_active": True},
                {"id": "dicionario", "datastore_active": False},
            ]})
        assert req.url.path.endswith("datastore_search")
        assert json.loads(params["filters"]) == filtros
        assert params["limit"] == "10000"
        rid, offset = params["resource_id"], int(params["offset"])
        chamadas.append((rid, offset))
        # O servidor retorna menos registros do que o limit solicitado.
        return pagina(registros[offset:offset + 1] if rid == "a" else [])

    simular_http(handler)
    df = dadosAbertosSetorEletrico("ccee").baixar_dados_produto_completo(
        "pld_horario", filtros=filtros
    )
    pd.testing.assert_frame_equal(df, pd.DataFrame(registros))
    assert sorted(chamadas) == [("a", 0), ("a", 1), ("a", 2), ("b", 0)]


@pytest.mark.asyncio
async def test_filtros_async_and_valores_numericos(simular_http):
    filtros = {"NumCPFCNPJ": "00123456000199", "AnoReferenciaBalanco": 2026}
    chamadas = []

    def handler(req):
        if req.url.path.endswith("package_show"):
            return recursos("a")
        assert json.loads(req.url.params["filters"]) == filtros
        offset = int(req.url.params["offset"])
        chamadas.append(offset)
        dados = [filtros] if offset == 0 else []
        return pagina(dados, colunas=tuple(filtros))

    simular_http(handler)
    df = await dadosAbertosSetorEletrico("aneel").baixar_dados_produto_completo_async(
        "samp-balanco", filtros=filtros
    )
    assert df.to_dict("records") == [filtros]
    assert chamadas == [0, 1]


@pytest.mark.asyncio
async def test_filtros_sem_correspondencia_retorna_none(simular_http):
    simular_http(lambda req: recursos("a") if req.url.path.endswith("package_show") else pagina([]))
    assert await dadosAbertosSetorEletrico("ccee").baixar_dados_produto_completo_async(
        "pld_horario", filtros={"MES_REFERENCIA": "190001"}
    ) is None


@pytest.mark.parametrize("filtros", [None, {}])
def test_sem_filtro_preserva_fluxo_anterior(monkeypatch, simular_http, filtros):
    cliente = dadosAbertosSetorEletrico("ccee")
    chamadas = []
    monkeypatch.setattr(cliente, "_dadosAbertosSetorEletrico__buscar_resource_ids_por_produto",
                        lambda produto: ["a"])

    def handler(req):
        assert "filters" not in req.url.params
        offset = int(req.url.params["offset"])
        chamadas.append(offset)
        return pagina([{"MES_REFERENCIA": "202611"}] if offset == 0 else [])

    simular_http(handler)
    df = cliente.baixar_dados_produto_completo("pld_horario", filtros=filtros)
    assert df["MES_REFERENCIA"].tolist() == ["202611"]
    assert chamadas == [0, 10000]


@pytest.mark.parametrize("filtros", [[], "MES_REFERENCIA", {1: "x"}, {"": "x"},
                                   {"a": object()}, {"a": float("nan")}])
def test_filtros_invalidos_antes_da_rede(simular_http, filtros):
    def handler(req):
        pytest.fail("Nenhuma chamada HTTP deveria ocorrer.")
    simular_http(handler)
    with pytest.raises(ValueError, match="filtros"):
        dadosAbertosSetorEletrico("aneel").baixar_dados_produto_completo("produto", filtros=filtros)


def test_produto_sem_datastore(simular_http):
    def handler(req):
        assert req.url.path.endswith("package_show")
        return resposta_ckan({"resources": [
            {"id": "csv", "datastore_active": False},
            {"id": "pdf", "datastore_active": False},
        ]})
    simular_http(handler)
    with pytest.raises(NotImplementedError, match="DataStore"):
        dadosAbertosSetorEletrico("ons").baixar_dados_produto_completo("produto", filtros={"ano": 2026})


@pytest.mark.parametrize("status", [200, 409, 503])
def test_erro_ckan_nao_e_resultado_vazio(simular_http, status):
    def handler(req):
        if req.url.path.endswith("package_show"):
            return recursos("a")
        return httpx.Response(status, json={"success": False, "error": {"message": "unknown field"}})

    simular_http(handler)
    with pytest.raises(RuntimeError, match="recurso a.*COLUNA_ERRADA.*unknown field"):
        dadosAbertosSetorEletrico("ccee").baixar_dados_produto_completo(
            "produto", filtros={"COLUNA_ERRADA": 1}
        )


def test_coluna_ausente_em_um_dos_recursos(simular_http):
    def handler(req):
        if req.url.path.endswith("package_show"):
            return recursos("a", "b")
        if req.url.params["resource_id"] == "b":
            return pagina([], colunas=("OUTRA_COLUNA",))
        return pagina([])
    simular_http(handler)
    with pytest.raises(ValueError, match="recurso b.*MES_REFERENCIA"):
        dadosAbertosSetorEletrico("ccee").baixar_dados_produto_completo(
            "produto", filtros={"MES_REFERENCIA": 202611}
        )


@pytest.mark.parametrize("tipo", ["timeout", "json_invalido", "records_ausente"])
def test_falha_em_pagina_posterior_nao_retorna_parcial(simular_http, tipo):
    def handler(req):
        if req.url.path.endswith("package_show"):
            return recursos("a")
        if req.url.params["offset"] == "0":
            return pagina([{"MES_REFERENCIA": "202611"}])
        if tipo == "timeout":
            raise httpx.ReadTimeout("tempo excedido", request=req)
        if tipo == "json_invalido":
            return httpx.Response(200, text="<html>erro</html>")
        return resposta_ckan({"fields": [{"id": "MES_REFERENCIA"}]})

    simular_http(handler)
    with pytest.raises(RuntimeError, match="recurso a"):
        dadosAbertosSetorEletrico("ccee").baixar_dados_produto_completo(
            "produto", filtros={"MES_REFERENCIA": "202611"}
        )


def test_falha_na_consulta_de_metadados(simular_http):
    simular_http(lambda req: httpx.Response(404, json={"success": False, "error": "not found"}))
    with pytest.raises(RuntimeError, match="produto inexistente.*HTTP 404"):
        dadosAbertosSetorEletrico("ccee").baixar_dados_produto_completo(
            "inexistente", filtros={"MES_REFERENCIA": "202611"}
        )


def test_ons_action_indisponivel_e_metadado_sem_datastore_active(simular_http):
    def handler(req):
        if req.url.path.endswith("package_show"):
            return resposta_ckan({"resources": [{"id": "a"}]})
        return httpx.Response(400, json="Requisição incorreta - Action name not known: datastore_search")

    simular_http(handler)
    with pytest.raises(NotImplementedError, match="não disponibiliza datastore_search"):
        dadosAbertosSetorEletrico("ons").baixar_dados_produto_completo(
            "produto", filtros={"ano": 2026}
        )
