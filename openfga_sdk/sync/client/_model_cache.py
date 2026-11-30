"""
In-memory cache of authorization models for the sync client, used by BatchCheck's
`merge_equivalent_checks` option. Calls for the same model share one in-flight read.
"""

import threading

from concurrent.futures import Future

from openfga_sdk.client._batch_check_merge import (
    TokenWatch,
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
from openfga_sdk.sync.open_fga_api import OpenFgaApi


class ModelCache(ModelCacheBase):
    """
    Model cache for the sync client. Safe to share across threads.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._lock = threading.Lock()
        self._loading: dict[ModelCacheKey, Future] = {}

    def get(
        self,
        api: OpenFgaApi,
        store_id: str,
        authorization_model_id: str,
        options: dict[str, int | str | dict[str, int | str]] | None = None,
    ) -> ModelLookup:
        """
        Return the aliases of an authorization model, reading the model with `api` if
        it isn't cached. If the read fails, the lookup has its error.
        :param header(options) - Custom headers to send alongside the model read
        """
        key = (store_id, authorization_model_id)
        with self._lock:
            cached = self._cached(key)
            if cached is not None:
                return cached

            future = self._loading.get(key)
            owner = future is None
            if owner:
                future = Future()
                self._loading[key] = future

        if not owner:
            try:
                return ModelLookup(aliases=future.result())
            except Exception as error:
                return ModelLookup(error=error)

        try:
            aliases = self._read(api, store_id, authorization_model_id, options)
        except Exception as error:
            with self._lock:
                self._loading.pop(key, None)
            future.set_exception(error)
            return ModelLookup(error=error)
        except BaseException:
            with self._lock:
                self._loading.pop(key, None)
            future.set_exception(
                RuntimeError("Reading the authorization model was interrupted")
            )
            raise

        with self._lock:
            self._store(key, aliases)
            self._loading.pop(key, None)
        future.set_result(aliases)
        return ModelLookup(aliases=aliases)

    def _read(
        self,
        api: OpenFgaApi,
        store_id: str,
        authorization_model_id: str,
        options: dict[str, int | str | dict[str, int | str]] | None,
    ) -> ModelAliases:
        """
        Read the model and work out its aliases. The read is never retried. If it fails
        because the SDK couldn't get an access token, the error is a TokenRequestFailed.
        """
        token = TokenWatch(api._oauth2_client)
        try:
            response = api.read_authorization_model(
                authorization_model_id, **model_read_kwargs(options)
            )
            return ModelAliases(response.authorization_model)
        except Exception as error:
            if token.token_request_failed():
                raise TokenRequestFailed(error) from error
            log_model_read_failure(error, store_id, authorization_model_id)
            raise
