"""
The parts of the BatchCheck model cache that the async and sync clients share. Not
part of the public API.

A model never changes once it's written, so a cached model never goes stale. Only
successful reads are cached, so after a failure the next call reads again.
"""

import copy
import logging

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from openfga_sdk.client._equivalent_checks import ModelAliases
from openfga_sdk.configuration import RetryParams
from openfga_sdk.exceptions import ApiException


logger = logging.getLogger(__name__)

MAX_MODELS = 32
CREDENTIAL_FAILURE_STATUSES = frozenset({401, 403})
NOT_FOUND_CODES = frozenset({"authorization_model_not_found", "store_id_not_found"})

ModelCacheKey = tuple[str, str]


class TokenRequestError(Exception):
    """
    The model read failed because the SDK couldn't get an access token for it. The call
    fails with `error`, as it would with the option off.
    """

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error))
        self.error = error


def model_read_fails_call(error: Exception | None) -> bool:
    """
    Whether a model read error fails the BatchCheck call instead of sending the checks
    unmerged: the SDK couldn't get an access token, the model or store doesn't exist, or
    the credentials can't read the model (a 401 or 403).
    """
    if isinstance(error, TokenRequestError):
        return True
    return isinstance(error, ApiException) and (
        error.code in NOT_FOUND_CODES or error.status in CREDENTIAL_FAILURE_STATUSES
    )


def model_read_kwargs(
    options: dict[str, int | str | dict[str, int | str]] | None = None,
) -> dict[str, Any]:
    """
    Return the kwargs for the authorization model read of a BatchCheck call: the
    call's headers and store override, and no retries. A failed read either fails the call (see
    model_read_fails_call) or sends the checks unmerged right away.
    """
    kwargs: dict[str, Any] = {"_retry_params": RetryParams(max_retry=0)}
    if options is not None and options.get("headers"):
        kwargs["_headers"] = options["headers"]
    if options is not None and options.get("store_id"):
        kwargs["_store_id"] = options["store_id"]
    return kwargs


def log_model_read_failure(
    error: Exception, store_id: str, authorization_model_id: str
) -> None:
    """
    Warn that the checks go out unmerged, unless the error fails the call.
    """
    if model_read_fails_call(error):
        return
    logger.warning(
        "merge_equivalent_checks: couldn't read authorization model %s in store %s (status: %s). "
        "Sending checks unmerged.",
        authorization_model_id,
        store_id,
        getattr(error, "status", None),
    )


class _Api(Protocol):
    _oauth2_client: Any


ApiT = TypeVar("ApiT", bound=_Api)


def model_reader(api: ApiT, token_requests: Callable[[Any], Any]) -> ApiT:
    """
    Return a copy of `api` that gets its access token through `token_requests`, which
    wraps the OAuth2 client and raises a TokenRequestError if it can't get one. The copy
    shares the OAuth2 client, and so the token, with `api`.
    """
    if api._oauth2_client is None:
        return api
    reader = copy.copy(api)
    reader._oauth2_client = token_requests(api._oauth2_client)
    return reader


@dataclass
class ModelLookup:
    """
    The result of a cache lookup: the model's aliases, or the error from reading it.
    `hit` is True only when they were already in the cache.
    """

    aliases: ModelAliases | None = None
    hit: bool = False
    error: Exception | None = None


class ModelCacheBase:
    """
    The cached models. The async and sync caches add the reads.
    """

    def __init__(self, max_models: int = MAX_MODELS) -> None:
        self._max_models = max_models
        self._models: OrderedDict[ModelCacheKey, ModelAliases] = OrderedDict()

    def _cached(self, key: ModelCacheKey) -> ModelLookup | None:
        aliases = self._models.get(key)
        if aliases is None:
            return None
        self._models.move_to_end(key)
        return ModelLookup(aliases=aliases, hit=True)

    def _store(self, key: ModelCacheKey, aliases: ModelAliases) -> None:
        self._models[key] = aliases
        self._models.move_to_end(key)
        while len(self._models) > self._max_models:
            self._models.popitem(last=False)
