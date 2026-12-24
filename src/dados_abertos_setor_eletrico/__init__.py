"""Thin open-data client for the CCEE, ONS and ANEEL CKAN portals.

Built on top of the maintained ``ckanapi`` package (see docs/rationale.md for
the rationale). Everything CKAN already provides — HTTP transport, URL
building, action-API calls and error taxonomy — is delegated to ``ckanapi``.
This module only adds what is specific to our use case:

* institution routing (CCEE / ONS / ANEEL),
* offset pagination over ``datastore_search``,
* assembly of the result into a pandas DataFrame,
* backward-compatible Portuguese method names.

Example:
    >>> from dados_abertos import DadosAbertosSetorEletrico
    >>> ons = DadosAbertosSetorEletrico('ons')
    >>> ons.list_products()[:3]
    >>> df = ons.download_product('ear-curveio-br')
    >>> df = ons.download_resource('some-resource-id')  # single table
"""

from __future__ import annotations

import pandas as pd
from ckanapi import RemoteCKAN

USER_AGENT = "DadosAbertosSetorEletrico/1.1"

HOSTS: dict[str, str] = {
    "ccee": "https://dadosabertos.ccee.org.br",
    "ons": "https://dados.ons.org.br",
    "aneel": "https://dadosabertos.aneel.gov.br",
}


class DadosAbertosSetorEletrico:
    """Open-data client for one institution's CKAN portal.

    Parameters
    ----------
    instituicao:
        ``'CCEE'``, ``'ONS'`` or ``'ANEEL'`` (case-insensitive).
    page_size:
        Records requested per ``datastore_search`` page.
    ckan:
        Optional pre-built client (anything exposing ``call_action(action,
        data_dict)``). Useful for tests or for advanced CKAN options.
    """

    def __init__(self, instituicao: str, page_size: int = 10_000, ckan=None):
        host = HOSTS.get(str.lower(instituicao))
        if host is None:
            raise ValueError(
                f"Instituição não encontrada: {instituicao!r}. Use CCEE, ONS or ANEEL."
            )
        self.institution = str.lower(instituicao)
        self.page_size = page_size
        self.ckan = ckan or RemoteCKAN(host, user_agent=USER_AGENT)

    # ------------------------------------------------------------ discovery

    def list_products(self) -> list[str]:
        """Names of every dataset published by the institution."""
        return self.ckan.call_action("package_list")["result"]

    # Backward-compatible alias kept from the original library.
    listar_produtos_disponiveis = list_products

    def resource_ids(self, product: str) -> list[str]:
        """IDs of the datastore resources attached to a product."""
        package = self.ckan.call_action("package_show", {"id": product})
        return [r["id"] for r in package["result"]["resources"] if "id" in r]

    # ------------------------------------------------------------ download

    def download_resource(self, resource_id: str) -> pd.DataFrame | None:
        """Download one resource table page by page into a DataFrame.

        Returns ``None`` when the resource has no datastore records.
        """
        records: list[dict] = []
        offset = 0
        while True:
            page = self.ckan.call_action(
                "datastore_search",
                {
                    "resource_id": resource_id,
                    "limit": self.page_size,
                    "offset": offset,
                },
            )["result"]["records"]
            records.extend(page)
            if len(page) < self.page_size:
                # Short page (or empty first page) means we have everything;
                # no reliance on the 'total' field, which some portals omit.
                return pd.DataFrame.from_records(records) if records else None
            offset += self.page_size

    def download_product(self, product: str) -> pd.DataFrame | None:
        """Download every resource of a product and concatenate them.

        Resources with differing columns are concatenated with NaNs in the
        missing ones (standard ``pd.concat`` semantics). Returns ``None``
        when no resource yields records.
        """
        frames = [
            frame
            for resource_id in self.resource_ids(product)
            if (frame := self.download_resource(resource_id)) is not None
        ]
        if not frames:
            return None
        return pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]

    # Backward-compatible alias kept from the original library.
    baixar_dados_produto_completo = download_product
