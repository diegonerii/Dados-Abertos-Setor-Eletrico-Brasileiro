"""Tests for dados_abertos_setor_eletrico (ckanapi-based client).

The ``ckan`` dependency is injected as an in-memory fake implementing
``call_action(action, data_dict)``, which is the only surface the client uses.
Platform-level correctness of the HTTP layer belongs to ckanapi's own tests;
ours verify the behavior we layered on top: routing, pagination, DataFrame
assembly and backward compatibility.

Install test dependencies: pytest
Run with: pytest -q
"""

from __future__ import annotations

import pytest

from dados_abertos_setor_eletrico import DadosAbertosSetorEletrico

PAGE_SIZE = 3  # small so pagination loops actually loop


class FakeCKAN:
    """In-memory stand-in for RemoteCKAN, keyed by (action, params)."""

    def __init__(self, host: str = "", **responses):
        self.host = host
        self.calls: list[tuple[str, dict]] = []
        self.responses = responses  # action -> list of payloads, popped in order

    def call_action(self, action: str, data_dict: dict | None = None):
        self.calls.append((action, data_dict or {}))
        queue = self.responses.get(action, [])
        if not queue:
            raise AssertionError(f"unexpected call: {action} {data_dict}")
        payload = queue.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return payload


def make_pages(prefix: str, total: int, page_size: int) -> list[dict]:
    """datastore_search results split into pages of ``page_size`` records.

    Mirrors the real server: when the last page is exactly full, CKAN still
    serves an empty page at the next offset, which is how a client that stops
    on a short page detects the end. So an empty EOF page is appended in
    that case.
    """
    records = [{"hora": i, "valor": f"{prefix}-{i}"} for i in range(total)]
    chunks = [
        records[i : i + page_size] for i in range(0, len(records), page_size)
    ] or [[]]
    pages = [{"result": {"records": list(chunk)}} for chunk in chunks]
    if len(chunks[-1]) == page_size:
        pages.append({"result": {"records": []}})
    return pages


def make_client(fake: FakeCKAN) -> DadosAbertosSetorEletrico:
    return DadosAbertosSetorEletrico("ons", page_size=PAGE_SIZE, ckan=fake)


# ----------------------------------------------------------------- routing


def test_invalid_institution_raises_value_error():
    with pytest.raises(ValueError, match="não encontrada"):
        DadosAbertosSetorEletrico("ibge")


def test_institution_is_normalized_and_hosts_are_ckan_portals():
    for name, host in [
        # ("ccee", "https://dadosabertos.ccee.org.br"),
        ("ons", "https://dados.ons.org.br"),
        ("aneel", "https://dadosabertos.aneel.gov.br"),
    ]:
        client = DadosAbertosSetorEletrico(name.upper())  # case-insensitive routing
        assert client.ckan.address == host


# --------------------------------------------------------------- discovery


def test_list_products_returns_result_field():
    fake = FakeCKAN(package_list=[{"result": ["co", "cvu", "pld"]}])
    client = make_client(fake)
    assert client.list_products() == ["co", "cvu", "pld"]
    assert fake.calls == [("package_list", {})]


def test_listar_produtos_disponiveis_alias_matches():
    fake = FakeCKAN(package_list=[{"result": ["x"]}])
    client = make_client(fake)

    # Bound-method objects are rebuilt on each attribute access, so `is`
    # between two accesses is always False; `==` compares (function, instance).
    assert client.listar_produtos_disponiveis == client.list_products
    assert client.listar_produtos_disponiveis() == ["x"]
    assert fake.calls == [("package_list", {})]  # one call, not one per name


def test_resource_ids_reads_package_show():
    fake = FakeCKAN(
        package_show=[
            {
                "result": {
                    "resources": [{"id": "rid-1"}, {"name": "no-id"}, {"id": "rid-2"}]
                }
            }
        ]
    )
    client = make_client(fake)
    assert client.resource_ids("produto") == ["rid-1", "rid-2"]
    assert fake.calls == [("package_show", {"id": "produto"})]


# ------------------------------------------------------------- pagination


def test_download_resource_paginates_until_short_page():
    fake = FakeCKAN(datastore_search=make_pages("p", 7, PAGE_SIZE))
    client = make_client(fake)
    frame = client.download_resource("rid")

    assert frame is not None and len(frame) == 7
    assert frame["valor"].tolist() == [f"p-{i}" for i in range(7)]
    offsets = [
        call[1]["offset"] for call in fake.calls if call[0] == "datastore_search"
    ]
    assert offsets == [0, 3, 6]  # third page short (1 record) -> stop, no 4th call


def test_download_resource_empty_records_returns_none():
    fake = FakeCKAN(datastore_search=[{"result": {"records": []}}])
    client = make_client(fake)
    assert client.download_resource("rid") is None


def test_download_resource_does_not_rely_on_total_field():
    # Portals sometimes omit 'total'; pagination must work without it.
    fake = FakeCKAN(datastore_search=make_pages("p", 5, PAGE_SIZE))
    for payload in fake.responses["datastore_search"]:
        payload["result"].pop("total", None)
    client = make_client(fake)
    assert len(client.download_resource("rid")) == 5  # ty: ignore[invalid-argument-type]


def test_download_resource_full_last_page_needs_eof_probe():
    # 6 records with page_size 3: two FULL pages; the client must probe
    # offset 6, receive [], and stop. make_pages() serves that empty page.
    fake = FakeCKAN(datastore_search=make_pages("p", 6, PAGE_SIZE))
    client = make_client(fake)
    frame = client.download_resource("rid")

    assert frame is not None and len(frame) == 6
    offsets = [
        call[1]["offset"] for call in fake.calls if call[0] == "datastore_search"
    ]
    assert offsets == [0, 3, 6]


def test_download_resource_falls_back_to_file_on_datastore_error():
    from ckanapi import NotFound

    fake = FakeCKAN(
        datastore_search=[NotFound("ckan: resource not found")],
        # record without a 'url': the file path finds nothing and yields None,
        # so the whole chain runs inside the fake — no monkeypatching needed.
        resource_show=[{"result": {"id": "rid"}}],
    )
    client = make_client(fake)

    assert client.download_resource("rid") is None

    actions = [action for action, _ in fake.calls]
    assert actions == ["datastore_search", "resource_show"]  # fallback was tried


# ------------------------------------------------------- product assembly


def test_download_product_concatenates_all_resources():
    fake = FakeCKAN(
        package_show=[{"result": {"resources": [{"id": "a"}, {"id": "b"}]}}],
        datastore_search=make_pages("a", 4, PAGE_SIZE) + make_pages("b", 5, PAGE_SIZE),
    )
    client = make_client(fake)
    frame = client.download_product("produto")

    assert len(frame) == 9  # ty: ignore[invalid-argument-type]
    assert frame["valor"].str.startswith(("a-", "b-")).all()  # ty: ignore[not-subscriptable]

    # Each resource needs 2 pages here (full 3-record page, then a short one),
    # so each id appears twice in the call log; distinct order must be a, b.
    searched = [
        call[1]["resource_id"] for call in fake.calls if call[0] == "datastore_search"
    ]
    assert list(dict.fromkeys(searched)) == ["a", "b"]
    assert len(searched) == 4


def test_download_product_without_records_returns_none():
    fake = FakeCKAN(
        package_show=[{"result": {"resources": [{"id": "a"}]}}],
        datastore_search=[{"result": {"records": []}}],
    )
    client = make_client(fake)
    assert client.download_product("produto") is None


def test_download_product_skips_empty_resource_but_uses_others():
    fake = FakeCKAN(
        package_show=[{"result": {"resources": [{"id": "empty"}, {"id": "full"}]}}],
        # 'empty': immediate EOF. 'full': 3 records = exactly one full page,
        # so the client probes the next offset and gets the served [] page.
        datastore_search=[{"result": {"records": []}}] + make_pages("b", 3, PAGE_SIZE),
    )
    client = make_client(fake)
    frame = client.download_product("produto")
    assert len(frame) == 3  # ty: ignore[invalid-argument-type]


def test_baixar_dados_produto_completo_alias_matches():
    fake = FakeCKAN(
        package_show=[{"result": {"resources": [{"id": "a"}]}}],
        datastore_search=make_pages("a", 3, PAGE_SIZE),
    )
    client = make_client(fake)

    old = client.baixar_dados_produto_completo("produto")

    # Refill BOTH queues: the alias call consumed one package_show payload
    # and every datastore_search page, including the EOF probe.
    fake.responses["package_show"] = [{"result": {"resources": [{"id": "a"}]}}]
    fake.responses["datastore_search"] = make_pages("a", 3, PAGE_SIZE)

    new = client.download_product("produto")
    assert old is not None and old.equals(new)


# ------------------------------------------------------------- page_size


def test_page_size_is_passed_to_every_call():
    # 60 records with limit 50: one full page (50), one short page (10) -> stop.
    fake = FakeCKAN(datastore_search=make_pages("p", 60, 50))
    client = DadosAbertosSetorEletrico("ons", page_size=50, ckan=fake)
    client.download_resource("rid")
    limits = [call[1]["limit"] for call in fake.calls if call[0] == "datastore_search"]
    assert limits == [50, 50]


def test_page_size_larger_than_dataset_means_single_call():
    fake = FakeCKAN(datastore_search=make_pages("p", 4, 50))
    client = DadosAbertosSetorEletrico("ons", page_size=50, ckan=fake)
    client.download_resource("rid")
    limits = [call[1]["limit"] for call in fake.calls if call[0] == "datastore_search"]
    assert limits == [50]


def test_custom_ckan_client_is_used_unchanged():
    fake = FakeCKAN(package_list=[{"result": []}])
    client = DadosAbertosSetorEletrico("ons", ckan=fake)
    client.list_products()
    assert fake.calls == [("package_list", {})]
