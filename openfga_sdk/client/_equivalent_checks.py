"""
Merge equivalent checks in BatchCheck (the `merge_equivalent_checks` option).

Checks that are certain to get the same answer are sent once, and the answer is
copied back to every original check. Rules: https://github.com/openfga/rfcs/pull/40
"""

import math
import re
import struct
import uuid

from collections import Counter
from dataclasses import dataclass

from openfga_sdk.client.models.batch_check_item import ClientBatchCheckItem
from openfga_sdk.client.models.batch_check_single_response import (
    ClientBatchCheckSingleResponse,
)
from openfga_sdk.exceptions import FgaValidationException
from openfga_sdk.models.authorization_model import AuthorizationModel
from openfga_sdk.models.batch_check_single_result import BatchCheckSingleResult
from openfga_sdk.models.check_error import CheckError
from openfga_sdk.models.userset import Userset


# Same rule the server applies to BatchCheckItem.correlation_id:
# https://github.com/openfga/api/blob/c0650ce2169bcb39a72d73841fb531c200e32248/openfga/v1/openfga_service.proto#L1447
CORRELATION_ID_PATTERN = re.compile(r"^[\w\d-]{1,36}$", re.ASCII)

_MISSING = ("missing",)
_UNCOMPARABLE = ("uncomparable",)

# Values nested deeper than this are sent as is, so comparing them can't run out of stack.
_MAX_DEPTH = 100


class _Unmergeable(Exception):
    """A value the SDK can't compare exactly, so the check is sent as is."""


@dataclass
class EquivalentCheckGroup:
    """
    A check to send, and the original checks it answers.
    """

    check: ClientBatchCheckItem
    members: list[ClientBatchCheckItem]


def merge_enabled(options: dict | None) -> bool:
    """
    Return whether the `merge_equivalent_checks` option is on. Missing or None means off,
    like other options. Raise for any other non-bool, so "true" can't silently leave it off.
    """
    value = (options or {}).get("merge_equivalent_checks")
    if value is not None and not isinstance(value, bool):
        raise FgaValidationException(
            f"merge_equivalent_checks must be a bool, got {type(value).__name__}"
        )
    return value is True


def prepare_checks(
    checks: list[ClientBatchCheckItem], authorization_model_id: str | None
) -> None:
    """
    Check what merging needs before anything is sent: a model ID, and correlation IDs
    that are valid and unique. Checks without a correlation ID get a generated one.
    """
    if authorization_model_id is None:
        raise FgaValidationException(
            "authorization_model_id is required when merge_equivalent_checks is on"
        )

    for check in checks:
        if check.correlation_id is None:
            check.correlation_id = str(uuid.uuid4())
    validate_correlation_ids(checks)


def validate_correlation_ids(checks: list[ClientBatchCheckItem]) -> None:
    """
    Raise if a correlation ID doesn't match the API rule, or is used twice.
    """
    seen: set[str] = set()
    for check in checks:
        correlation_id = check.correlation_id
        # fullmatch, since `$` alone would also accept a trailing newline
        if not isinstance(correlation_id, str) or not CORRELATION_ID_PATTERN.fullmatch(
            correlation_id
        ):
            raise FgaValidationException(
                f"correlation_id ({correlation_id}) is invalid: it must match {CORRELATION_ID_PATTERN.pattern}"
            )
        if correlation_id in seen:
            raise FgaValidationException(
                f"Duplicate correlation_id ({correlation_id}) provided"
            )
        seen.add(correlation_id)


def unmerged(checks: list[ClientBatchCheckItem]) -> list[EquivalentCheckGroup]:
    """
    One group per check, sent as is.
    """
    return [EquivalentCheckGroup(check=check, members=[check]) for check in checks]


class ModelAliases:
    """
    Where every relation in a model ends after following its aliases. Worked out once
    per model and kept in the model cache, so a call only looks relations up.
    """

    def __init__(self, model: AuthorizationModel | None) -> None:
        if model is None:
            raise ValueError("The authorization model response is empty")

        # type -> relation -> where it ends, or None if its chain points to a missing
        # relation or loops.
        self._types: dict[str, dict[str, _ResolvedRelation | None]] = {}
        for type_definition in model.type_definitions or []:
            self._types[type_definition.type] = _resolve_aliases(
                type_definition.relations or {}
            )

    def final_relation(self, check: ClientBatchCheckItem) -> str | None:
        """
        Return the relation to send the check with, or None to send it as is.
        """
        if not all(
            isinstance(value, str)
            for value in (check.user, check.relation, check.object)
        ):
            return None

        object_type, separator, object_id = check.object.partition(":")
        relations = self._types.get(object_type)
        if not separator or relations is None or check.relation not in relations:
            return None

        user_type, separator, user_rest = check.user.partition(":")
        if not separator or user_type not in self._types:
            return None

        user_id, userset_separator, user_relation = user_rest.partition("#")
        if userset_separator and user_relation not in self._types[user_type]:
            return None

        resolved = relations[check.relation]
        if resolved is None:
            return None

        # The legacy Check algorithm says a userset always has its own relation on its
        # own object, at every step of a chain, so a merged check could get a different
        # answer. The weighted graph algorithm drops this rule, so this check can go once
        # supported servers no longer use the legacy one:
        # https://openfga.dev/blog/weighted-graph-upcoming-changes#5-self-referential-usersets
        if (
            userset_separator
            and (user_type, user_id) == (object_type, object_id)
            and resolved.passes_through(relations[user_relation])
        ):
            return None

        # The server's answer can depend on which of these tuples it reads first.
        # https://github.com/openfga/openfga/pull/3410 makes the server reject copies
        # with different conditions, but servers without it still accept them.
        tuple_keys = [
            (contextual_tuple.user, contextual_tuple.relation, contextual_tuple.object)
            for contextual_tuple in check.contextual_tuples or []
        ]
        if len(set(tuple_keys)) != len(tuple_keys):
            return None

        return resolved.final


def resolve(
    aliases: ModelAliases, checks: list[ClientBatchCheckItem]
) -> list[EquivalentCheckGroup]:
    """
    Group checks that are certain to get the same answer, and build the checks to send.

    The result is deterministic: the same model and checks, in the same order, give the
    same groups and IDs. Each group is placed at the position of its first check.
    """
    checks_with_finals = [(aliases.final_relation(check), check) for check in checks]

    # Comparing context and contextual tuples is the slow part, so only do it for checks
    # that share a final relation, user and object with another check.
    shared = Counter(
        (final_relation, check.user, check.object)
        for final_relation, check in checks_with_finals
        if final_relation is not None
    )

    entries: list[tuple[str, ClientBatchCheckItem | tuple]] = []
    groups: dict[tuple, list[ClientBatchCheckItem]] = {}

    for position, (final_relation, check) in enumerate(checks_with_finals):
        if final_relation is None:
            entries.append(("as_is", check))
            continue

        key = (final_relation, check.user, check.object)
        if shared[key] > 1:
            try:
                key += (
                    _context_key(check.context),
                    _contextual_tuples_key(check.contextual_tuples),
                )
            except _Unmergeable:
                # It can't be compared with the others, so it's a group of its own.
                key += (_UNCOMPARABLE, position)

        if key not in groups:
            groups[key] = []
            entries.append(("group", key))
        groups[key].append(check)

    caller_ids = {check.correlation_id for check in checks}
    next_number = 1
    result: list[EquivalentCheckGroup] = []

    for kind, entry in entries:
        if kind == "as_is":
            result.append(EquivalentCheckGroup(check=entry, members=[entry]))
            continue

        members = groups[entry]
        first = members[0]
        if len(members) == 1:
            correlation_id = first.correlation_id
        else:
            while f"merged-{next_number}" in caller_ids:
                next_number += 1
            correlation_id = f"merged-{next_number}"
            next_number += 1

        result.append(
            EquivalentCheckGroup(
                check=ClientBatchCheckItem(
                    user=first.user,
                    relation=entry[0],
                    object=first.object,
                    correlation_id=correlation_id,
                    contextual_tuples=first.contextual_tuples,
                    context=first.context,
                ),
                members=members,
            )
        )

    return result


def expand(
    checks: list[ClientBatchCheckItem],
    groups: list[EquivalentCheckGroup],
    results: dict[str, BatchCheckSingleResult],
) -> list[ClientBatchCheckSingleResponse]:
    """
    Copy each group's answer to every check in the group, in the order of `checks`.

    A group with no answer gives an error for every check in it. Answers with unknown
    correlation IDs are ignored.
    """
    responses: dict[str, ClientBatchCheckSingleResponse] = {}

    for group in groups:
        sent_id = group.check.correlation_id
        result = results.get(sent_id)
        allowed = result.allowed if result is not None else None
        error = (
            result.error
            if result is not None
            else CheckError(
                message=f"No result returned for correlation_id ({sent_id})"
            )
        )

        for member in group.members:
            responses[member.correlation_id] = ClientBatchCheckSingleResponse(
                allowed=allowed,
                request=member,
                correlation_id=member.correlation_id,
                error=error,
            )

    return [responses[check.correlation_id] for check in checks]


def _alias_target(rewrite: Userset | None) -> str | None:
    """
    Return the relation an alias points to, or None if the rewrite isn't a lone computedUserset.
    """
    if rewrite is None or rewrite.computed_userset is None:
        return None

    if (
        rewrite.this is not None
        or rewrite.tuple_to_userset is not None
        or rewrite.union is not None
        or rewrite.intersection is not None
        or rewrite.difference is not None
    ):
        return None

    target = rewrite.computed_userset
    if target.object or not target.relation:
        return None

    return target.relation


@dataclass(frozen=True)
class _ResolvedRelation:
    """
    Where a relation ends after following its aliases.

    The relations that end at the same final relation form a tree, with each relation
    under the one it aliases. A depth-first walk of the tree gives each relation a
    `start` when the walk reaches it, and an `end` when the walk has finished
    everything under it. So the relations under a relation, and only those, have a
    `start` in its [start, end).

    For example, with `define owner: [user]`, `define writer: owner`,
    `define admin: owner` and `define member: writer`, the walk gives:

        owner          [0, 4)
            admin      [1, 2)
            writer     [2, 4)
                member [3, 4)

    Following member's aliases reaches writer, because 2 <= 3 < 4, and owner, because
    0 <= 3 < 4. It doesn't reach admin, because 3 isn't in [1, 2).
    """

    final: str
    start: int
    end: int

    def passes_through(self, other: "_ResolvedRelation | None") -> bool:
        """
        Return whether following this relation's aliases reaches `other`.
        """
        return other is not None and other.start <= self.start < other.end


def _resolve_aliases(
    relations: dict[str, Userset],
) -> dict[str, _ResolvedRelation | None]:
    """
    Follow the aliases of every relation of a type. A relation is None if its chain
    points to a missing relation or loops.

    It works in two steps:

    1. Find each relation's final relation. Each chain is followed only until it
       reaches a relation whose final relation is already known, so every relation is
       followed once, whatever order the relations are in.
    2. Walk each final relation's tree of aliases to number it, as described in
       `_ResolvedRelation`. Relations whose chain is broken aren't in any tree.

    Each relation is visited a fixed number of times and nothing recurses, so a long
    chain can't make this slow or run out of stack.
    """
    targets = {
        relation: _alias_target(rewrite) for relation, rewrite in relations.items()
    }

    # Step 1: follow each chain until it reaches a relation that's already been
    # followed, then give every relation on the way the same final relation.
    finals: dict[str, str | None] = {}
    for relation in relations:
        path: set[str] = set()
        current = relation
        while current not in finals:
            if current not in relations or current in path:
                break
            path.add(current)
            if targets[current] is None:
                finals[current] = current
                break
            current = targets[current]
        final = finals.get(current)
        for step in path:
            finals[step] = final

    # The aliases of each relation, leaving out broken chains.
    aliased_by: dict[str, list[str]] = {}
    for relation, target in targets.items():
        if target is not None and finals[relation] is not None:
            aliased_by.setdefault(target, []).append(relation)

    # Step 2: walk each tree depth-first from its final relation to set each
    # relation's [start, end). A relation stays on the stack until everything under
    # it is done, so it's seen twice: first to set its start, then its end.
    resolved: dict[str, _ResolvedRelation | None] = dict.fromkeys(relations)
    starts: dict[str, int] = {}
    position = 0
    for final in relations:
        if finals[final] != final:
            continue
        stack = [final]
        while stack:
            relation = stack[-1]
            if relation in starts:
                # Everything under it is done.
                stack.pop()
                resolved[relation] = _ResolvedRelation(
                    final, starts[relation], position
                )
            else:
                starts[relation] = position
                position += 1
                stack.extend(aliased_by.get(relation, []))

    return resolved


def _context_key(context) -> tuple:
    if context is None:
        return _MISSING

    if not isinstance(context, dict):
        raise _Unmergeable()

    return _canonical(context)


def _contextual_tuples_key(contextual_tuples) -> tuple | frozenset:
    if contextual_tuples is None:
        return _MISSING

    items = []
    for contextual_tuple in contextual_tuples:
        condition = contextual_tuple.condition
        condition_key = _MISSING
        if condition is not None:
            condition_key = (condition.name, _context_key(condition.context))

        items.append(
            (
                contextual_tuple.user,
                contextual_tuple.relation,
                contextual_tuple.object,
                condition_key,
            )
        )

    return frozenset(Counter(items).items())


def _canonical(value, depth: int = 0) -> tuple:
    """
    A hashable form of a JSON value, equal only for values the server sees as equal.
    Numbers compare as doubles, including the sign of zero.
    """
    if depth > _MAX_DEPTH:
        raise _Unmergeable()

    if value is None:
        return ("null",)

    if isinstance(value, bool):
        return ("bool", value)

    if isinstance(value, int | float):
        try:
            number = float(value)
        except OverflowError as err:
            raise _Unmergeable() from err

        if not math.isfinite(number):
            raise _Unmergeable()

        return ("number", struct.pack(">d", number))

    if isinstance(value, str):
        return ("string", value)

    if isinstance(value, list):
        return ("list", tuple(_canonical(item, depth + 1) for item in value))

    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise _Unmergeable()

        return (
            "object",
            frozenset(
                (key, _canonical(item, depth + 1)) for key, item in value.items()
            ),
        )

    raise _Unmergeable()
