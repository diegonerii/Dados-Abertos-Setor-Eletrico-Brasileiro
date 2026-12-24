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

import pandas as pd
from ckanapi import RemoteCKAN
from ckanapi.errors import CKANAPIError, NotAuthorized, NotFound

USER_AGENT = "DadosAbertosSetorEletrico/1.1"

HOSTS: dict[str, str] = {
    # FIXME returning 403
    # "ccee": "https://dadosabertos.ccee.org.br",
    "ons": "https://dados.ons.org.br",
    "aneel": "https://dadosabertos.aneel.gov.br",
}


class PortalError(RuntimeError):
    """A portal answered with a CKAN error envelope (``success: false``)."""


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
            _hosts = tuple(map(str.upper, HOSTS.keys()))
            raise ValueError(
                f"Instituição não encontrada: {instituicao!r}. Use {_hosts}"
            )
        self.institution = str.lower(instituicao)
        self.page_size = page_size
        self.ckan = ckan or RemoteCKAN(host, user_agent=USER_AGENT)

    # ------------------------------------------------------------ discovery

    def _call(self, action: str, params: dict | None = None):
        """Call an action and normalize to the inner value, whatever the flavor:
        standard envelope, bare list/dict (ONS, CCEE, ANEEL), or error envelope."""
        payload = self.ckan.call_action(action, params or {})
        if isinstance(payload, dict):
            if payload.get("success") is False:
                raise PortalError(f"{action} failed: {payload.get('error')}")
            if "result" in payload:
                return payload["result"]
        return payload

    @staticmethod
    def _extract_names(payload: object) -> list[str]:
        if isinstance(payload, dict):
            payload = payload.get("results") or payload.get("packages") or []
        if not isinstance(payload, list):
            return []
        return [
            item if isinstance(item, str) else item["name"]
            for item in payload
            if isinstance(item, str) or (isinstance(item, dict) and "name" in item)
        ]

    def list_products(self) -> list[str]:
        return self._extract_names(self._call("package_list"))

    # Backward-compatible alias kept from the original library.
    listar_produtos_disponiveis = list_products

    def resource_ids(self, product: str) -> list[str]:
        """IDs of the datastore resources attached to a product.

        Normalized because portals wrap package_show inconsistently (same
        variation observed on package_list).
        """
        payload = self.ckan.call_action("package_show", {"id": product})
        if isinstance(payload, dict):
            if payload.get("success") is False:
                raise RuntimeError(f"package_show failed: {payload.get('error')}")
            payload = payload.get("result", payload)
        resources = payload.get("resources", []) if isinstance(payload, dict) else []
        return [r["id"] for r in resources if isinstance(r, dict) and "id" in r]

    # ------------------------------------------------------------ download

    def _resource_record(self, resource_id: str) -> dict:
        payload = self.ckan.call_action("resource_show", {"id": resource_id})
        return payload.get("result", payload) if isinstance(payload, dict) else {}

    def download_resource_file(self, resource_id: str) -> pd.DataFrame | None:
        """Download a resource's source file (CSV/XLSX) directly.

        Fallback for portals without the DataStore plugin (ONS returns
        'Action name not known: datastore_search').
        """
        record = self._resource_record(resource_id)
        url = record.get("url") or ""
        fmt = (record.get("format") or url.rsplit(".", 1)[-1]).lower()
        if not url:
            return None
        match fmt:
            case "parquet":
                return pd.read_parquet(url)
            case "csv" | "txt":
                # sep=None + python engine lets pandas detect the delimiter —
                # Brazilian portals mix ',' and ';'.
                return pd.read_csv(url, sep=None, engine="python")
            case "xlsx" | "xls":
                return pd.read_excel(url)
            case "zip" | "pdf":
                raise ValueError("Requires special treatment")
            case _:
                print(
                    f"resource {resource_id}: unsupported file format {fmt!r} ({url})"
                )
        return None

    def download_resource(self, resource_id: str) -> pd.DataFrame | None:
        """Download one resource table page by page into a DataFrame.

        Returns ``None`` when the resource has no datastore records.
        """
        try:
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
        except CKANAPIError as exc:
            print(f"resource {resource_id}: datastore unavailable ({exc}); trying file")
            return self.download_resource_file(resource_id)

    def download_product(self, product: str) -> pd.DataFrame | None:
        """Download every DataStore-backed resource and concatenate them.

        Resources without a DataStore table (plain file uploads) are skipped:
        CKAN signals this with 404/NotAuthorized from datastore_search, and the
        portals mix those freely with API-enabled resources.
        """
        frames = []
        for resource_id in self.resource_ids(product):
            try:
                frame = self.download_resource(resource_id)
            except (NotFound, NotAuthorized, CKANAPIError) as exc:
                print(f"resource {resource_id}: datastore error ({exc}); trying file")
                frame = self.download_resource_file(resource_id)
            if frame is not None:
                frames.append(frame)
        if not frames:
            return None
        return pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]

    # Backward-compatible alias kept from the original library.
    baixar_dados_produto_completo = download_product
