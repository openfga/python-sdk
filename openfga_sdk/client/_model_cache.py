"""
In-memory cache of authorization models for the async client, used by BatchCheck's
`merge_equivalent_checks` option. Calls for the same model share one in-flight read.
"""

import asyncio
import copy

from openfga_sdk.api.open_fga_api import OpenFgaApi
from openfga_sdk.client._batch_check_merge import (
    log_model_read_failure,
    model_read_kwargs,
)
from openfga_sdk.client._equivalent_checks import ModelAliases
from openfga_sdk.client._model_cache_base import (
    ModelCacheBase,
    ModelCacheKey,
    ModelLookup,
    TokenRequestFailed,
)


class AsyncModelCache(ModelCacheBase):
    """
    Model cache for the async client.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._loading: dict[ModelCacheKey, asyncio.Task] = {}

    async def get(
        self,
        api: OpenFgaApi,
        store_id: str,
        authorization_model_id: str,
        options: dict[str, int | str | dict[str, int | str]] | None = None,
    ) -> ModelLookup:
        """
        Return the aliases of an authorization model, reading the model with `api` if
        it isn't cached. If the read fails, the lookup has its error. Calls that overlap
        share one read, sent with the options of the call that started it.
        :param header(options) - Custom headers to send alongside the model read
        """
        key = (store_id, authorization_model_id)
        cached = self._cached(key)
        if cached is not None:
            return cached

        task = self._loading.get(key)
        if task is None:
            task = asyncio.ensure_future(self._load(key, api, options))
            task.add_done_callback(_retrieve_exception)
            # An eager task can finish before it's registered, so don't keep a done one.
            if not task.done():
                self._loading[key] = task

        # Shielded, so a cancelled caller doesn't cancel the read other callers share.
        try:
            return ModelLookup(aliases=await asyncio.shield(task))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return ModelLookup(error=error)

    async def close(self) -> None:
        """
        Cancel in-flight reads.
        """
        tasks = list(self._loading.values())
        self._loading.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _load(
        self,
        key: ModelCacheKey,
        api: OpenFgaApi,
        options: dict[str, int | str | dict[str, int | str]] | None,
    ) -> ModelAliases:
        try:
            aliases = await self._read(api, *key, options)
            self._store(key, aliases)
            return aliases
        finally:
            if self._loading.get(key) is asyncio.current_task():
                del self._loading[key]

    async def _read(
        self,
        api: OpenFgaApi,
        store_id: str,
        authorization_model_id: str,
        options: dict[str, int | str | dict[str, int | str]] | None,
    ) -> ModelAliases:
        """
        Read the model and work out its aliases. The read is never retried. If the SDK
        can't get an access token for it, the error is a TokenRequestFailed.
        """
        try:
            response = await _model_reader(api).read_authorization_model(
                authorization_model_id, **model_read_kwargs(options)
            )
            return ModelAliases(response.authorization_model)
        except TokenRequestFailed:
            raise
        except Exception as error:
            log_model_read_failure(error, store_id, authorization_model_id)
            raise


class _TokenRequests:
    """
    Gets access tokens with an OAuth2 client, and raises a TokenRequestFailed if it
    can't, so the failure isn't mistaken for a failed model read.
    """

    def __init__(self, oauth2_client) -> None:
        self._oauth2_client = oauth2_client

    async def get_authentication_header(self, client):
        try:
            return await self._oauth2_client.get_authentication_header(client)
        except Exception as error:
            raise TokenRequestFailed(error) from error


def _model_reader(api: OpenFgaApi) -> OpenFgaApi:
    """
    Return a copy of `api` that gets its access token through _TokenRequests. It shares
    the OAuth2 client, and so the token, with `api`.
    """
    if api._oauth2_client is None:
        return api
    reader = copy.copy(api)
    reader._oauth2_client = _TokenRequests(api._oauth2_client)
    return reader


def _retrieve_exception(task: asyncio.Task) -> None:
    # Marks the error as seen, so asyncio doesn't warn that it was never retrieved
    # when every caller timed out before the shared read failed.
    if not task.cancelled():
        task.exception()
