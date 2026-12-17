"""Owner-bound enterprise questions with a concrete offline-only model boundary."""

from collections.abc import Callable
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from datetime import datetime
import re
from threading import Lock
from uuid import UUID, uuid4

from graphrag import chatbot, retrieval_models as rm
from graphrag.authorization import AccessDenied, AccessPurpose, AuthorizedGraphRetriever, PublishedGraph, authorize
from graphrag.authorization.contracts import (
    AuthoritySource, AuthorizationFacts, AuthorizationRequest, InformationClass, Operation,
)
from graphrag.authorization.permissions import LABELS
from graphrag.authorization.policy import has_purpose_role
from graphrag.authorization.projections import Provenance
from graphrag.governance import (
    DisclosureDecision, DisclosureRequest, GovernedExchange, OfflineScript, ProviderApproval, ProviderDestination,
    evaluate_disclosure,
)
from graphrag.identity import AuthenticatedPrincipal, IdentityProvider, PrincipalId, enterprise_context


class ConversationError(RuntimeError):
    """Fixed public diagnostic. No raw identity, provider or authority details."""


class _ConversationControl(Exception):
    """Only application-authored control messages may cross the public boundary."""


@contextmanager
def _public_errors():
    try:
        yield
    except _ConversationControl as control:
        message = str(control)
    except Exception:
        # Dependencies can raise ConversationError themselves. Never relay their diagnostic.
        message = "Conversation operation unavailable."
    else:
        return
    try:
        raise ConversationError(message) from None
    except ConversationError as error:
        # contextlib throws the body exception back into this generator while it is active.
        error.__context__ = None
        raise


@dataclass(frozen=True, slots=True, repr=False)
class _Focus:
    entity: rm.EntityIdentity
    publication_id: UUID
    namespace: str


@dataclass(frozen=True, slots=True, repr=False)
class ConversationState:
    conversation_id: UUID
    owner: PrincipalId | None
    purpose: AccessPurpose
    remaining: int
    focus: _Focus | None = None


def _require_current(context, now):
    if (type(now) is not datetime or now.utcoffset() is None
            or not context.created_at <= now < context.principal.valid_until):
        raise AccessDenied()


class _QuestionAuthority:
    """Track only the active question. Never resume after a changed authority snapshot."""

    def __init__(self, source, context, binding, identity):
        self._identity = identity
        self._source = source
        self._context = context
        self._binding = binding
        self._clock = binding.clock
        self._deadline = min(context.principal.valid_until, binding.publication.valid_until)
        self._facts = {}
        self.levels = []

    def snapshot(self, context, request):
        try:
            facts = self._source.snapshot(context, request)
        except Exception:
            raise AccessDenied() from None
        if (type(facts) is not AuthorizationFacts or context is not self._context
                or facts.namespace != self._binding.publication.namespace):
            raise AccessDenied()
        # Managed reads use the original context. Carry shorter question validity into
        # their pre-query, post-transaction and classification checks as well.
        start, end = facts.valid_from, min(facts.valid_until, self._deadline)
        old = self._facts.get(request)
        if old is not None:
            # Refreshes may shorten validity but cannot extend the original decision.
            if any(getattr(old, f.name) != getattr(facts, f.name)
                   for f in fields(facts) if f.name not in ("valid_from", "valid_until")):
                raise AccessDenied()
            start = max(old.valid_from, start)
            end = min(old.valid_until, end)
        if start >= end:
            raise AccessDenied()
        if start != facts.valid_from or end != facts.valid_until:
            facts = replace(facts, valid_from=start, valid_until=end)
        self._facts[request] = facts
        return facts

    def _check_publication(self):
        self._binding.check()
        now = self._clock()
        _require_current(self._context, now)
        if not self._binding.publication.published_at <= now < self._deadline:
            raise AccessDenied()
        return now

    def check(self):
        self._check_publication()
        principal = self._identity.current_principal()
        now = self._clock()
        _require_current(self._context, now)
        prior = self._context.principal
        if (type(principal) is not AuthenticatedPrincipal or not principal.valid_from <= now < principal.valid_until
                or (principal.identity, principal.employee_id, principal.roles)
                != (prior.identity, prior.employee_id, prior.roles)):
            raise AccessDenied()
        self._deadline = min(self._deadline, principal.valid_until)
        for request in tuple(self._facts):
            self.snapshot(self._context, request)
        # A later lookup can outlast an earlier grant or the refreshed principal.
        now = self._check_publication()
        if not principal.valid_from <= now < principal.valid_until:
            raise AccessDenied()
        for request, facts in self._facts.items():
            if not authorize(self._context, request, facts, now=now).allowed:
                raise AccessDenied()
        return now

    def observe(self, result, request):
        origin = result.provenance
        if (type(origin) is not Provenance or not origin.valid() or origin.request != request
                or request not in self._facts
                or origin.publication_id != self._binding.publication.publication_id):
            raise AccessDenied()
        self._deadline = min(self._deadline, origin.valid_until)
        self._check_publication()
        self.levels.append(origin.classification)
        return result


class _EnterpriseReader:
    def __init__(self, session, context, purpose, authority, classify):
        self._reader = AuthorizedGraphRetriever(
            session, context=context, source=authority, purpose=purpose, classify=classify,
        )
        self._authority = authority
        self._purpose = purpose

    def resolve(self, label, reference, *, match_by):
        request = AuthorizationRequest(Operation.RESOLVE, self._purpose, label, reference if match_by == "id" else None)
        result = self._reader.resolve_entity(label, reference, match_by=match_by)
        return self._authority.observe(result, request).value

    def suggest(self, label, text):
        request = AuthorizationRequest(Operation.SUGGEST, self._purpose, label)
        return self._authority.observe(self._reader.suggest_entities(label, text), request).value

    def read(self, tool, identifier):
        operation = Operation(tool)
        if operation not in LABELS:
            raise AccessDenied()
        request = AuthorizationRequest(operation, self._purpose, LABELS[operation], identifier)
        return self._authority.observe(getattr(self._reader, operation.value)(identifier), request)


class _OfflineProvider:
    """No production provider, client factory or network callback is accepted."""

    def __init__(self, script, classify, check):
        if type(script) is not OfflineScript or len(script.calls) > chatbot.MAX_QUESTION_REQUESTS:
            raise AccessDenied()
        self.calls = iter(deepcopy(script.calls))
        self.classify = classify
        self.check = check
        self.exchange = None

    def open_exchange(self, instructions, user_context):
        if self.exchange is not None:
            self.exchange.close()
        self.exchange = GovernedExchange(instructions, user_context, self.calls, self.classify, self.check)
        return self.exchange

    def close(self):
        if self.exchange is not None:
            self.exchange.close()
        self.calls = self.classify = self.check = self.exchange = None


class _Turn(chatbot.Chat):
    """Ephemeral execution of the shared question engine. Never retained by a conversation."""

    def __init__(self, state, context, binding, authority, script, classify, approval, identity):
        if type(script) is not OfflineScript:
            raise AccessDenied()
        self.context = context
        self._prior_focus = state.focus
        self.purpose = state.purpose
        self.authority = _QuestionAuthority(authority, context, binding, identity)
        self.destination = script.destination
        self.approval = approval
        self.classify = classify
        self.levels = set()
        super().__init__(_OfflineProvider(script, classify, self.check_disclosure), binding.session,
                         context_factory=lambda: context, max_requests=state.remaining)

    def _reader(self, session):
        return _EnterpriseReader(session, self.context, self.purpose, self.authority, self.classify)

    def _question_scope(self, text):
        match = re.fullmatch(r"(?i:approved summaries for) ((EMP|DEP|PRJ)-[0-9]{6,})[?]?", text.strip())
        if not match:
            scope = super()._question_scope(text)
            if scope is None:
                return None

            def projected(work):
                # RecordedMatches exposes only the approved shortlist.
                if work.tool == Operation.COVERAGE.value:
                    return replace(work, collections=frozenset({"candidates"}))
                return work

            return replace(scope, work=tuple(map(projected, scope.work)),
                           focus_work=tuple(map(projected, scope.focus_work)))
        key, prefix = match.groups()
        op = {"EMP": Operation.PROJECTS, "DEP": Operation.DEPARTMENT, "PRJ": Operation.STAFFING}[prefix]
        target = chatbot._Target(LABELS[op], "id", key)
        return chatbot._Scope((chatbot._Work(target, op.value, collections=frozenset({"summaries"})),))

    def check_disclosure(self, levels):
        self.authority.check()
        if not levels or any(type(c) is not InformationClass for c in levels):
            raise AccessDenied()
        if self.destination is not None:
            request = DisclosureRequest(self.destination, self.purpose, levels)
            approval = self.approval(self.destination, self.purpose) if self.approval else None
            now = self.authority.check()
            if evaluate_disclosure(self.context, request, approval, now=now) is not DisclosureDecision.ALLOW:
                raise AccessDenied()

    def _before_step(self, exchange, declarations, staged):
        if type(exchange) is not GovernedExchange:
            raise AccessDenied()
        levels = (*self.levels, *self.authority.levels)
        exchange.preflight(declarations, staged.result if staged else None, levels)

    def _record_text(self, text):
        level = self.classify(text)
        if type(level) is not InformationClass:
            raise AccessDenied()
        self.levels.add(level)

    def _followup_focus(self, label):
        if self._prior_focus:
            # Only retain the primary subject. Secondary references may depend on a
            # relationship that no longer exists, even when both identities are public.
            anchor = self._prior_focus.entity
            with self._graph_session() as session:
                reader = self._reader(session)
                if anchor.label == "Department":
                    reader.read(Operation.DEPARTMENT.value, anchor.business_id)
                else:
                    reader.resolve(anchor.label, anchor.business_id, match_by="id")
            self.focus = (anchor,)
        return self._compatible_focus(label)

    def run(self, text, reply):
        self._record_text(text)

        def clarify(prompt):
            self.authority.check()
            answer = reply(prompt)
            self.authority.check()
            if answer.strip() == "/cancel":
                raise _ConversationControl("Question cancelled.")
            self._record_text(answer)
            self.authority.check()
            return answer

        output = self._run_question(self.context, text, clarify)
        self.authority.check()
        return output


class EnterpriseConversation:
    """Per-owner, in-memory conversation for synthetic offline integration only."""

    def __init__(
        self, *, identity: IdentityProvider, purpose: AccessPurpose, authority: AuthoritySource,
        graph: PublishedGraph, clock: Callable[[], datetime],
        classify: Callable[[str], InformationClass | None],
        approval: Callable[[ProviderDestination, AccessPurpose], ProviderApproval | None] | None = None,
        max_requests: int = chatbot.MAX_PROCESS_REQUESTS,
    ):
        if (type(graph) is not PublishedGraph or type(purpose) is not AccessPurpose or type(max_requests) is not int
                or not chatbot.MIN_QUESTION_REQUESTS <= max_requests <= chatbot.MAX_PROCESS_REQUESTS):
            raise ValueError("Invalid conversation configuration.")
        self._identity = identity
        self._clock = clock
        self._dependencies = (graph, authority, classify, approval)
        self._lock = Lock()
        with _public_errors():
            owner = enterprise_context(identity, clock=clock).principal.identity
        self._state = ConversationState(uuid4(), owner, purpose, max_requests)

    @property
    def conversation_id(self) -> UUID:
        return self._state.conversation_id

    @property
    def remaining_requests(self) -> int:
        return self._state.remaining

    @contextmanager
    def _owned(self):
        if not self._lock.acquire(blocking=False):
            raise ConversationError("Conversation is busy.")
        try:
            with _public_errors():
                if self._identity is None:
                    raise _ConversationControl("Conversation is closed.")
                context = enterprise_context(self._identity, clock=self._clock)
                if context.principal.identity != self._state.owner:
                    raise AccessDenied()
                yield context
        finally:
            self._lock.release()

    def reset(self):
        with self._owned():
            self._state = replace(self._state, focus=None)

    def close(self):
        with self._owned():
            self._state = replace(self._state, owner=None, focus=None)
            self._identity = self._dependencies = self._clock = None

    def ask(self, text: str, reply: Callable[[str], str], *, script: OfflineScript) -> str:
        with self._owned() as context:
            if not has_purpose_role(context.principal.roles, self._state.purpose):
                raise AccessDenied()
            if not chatbot._valid_text(text, chatbot.MAX_QUESTION_BYTES):
                raise _ConversationControl("Invalid question.")
            if self.remaining_requests < chatbot.MIN_QUESTION_REQUESTS:
                raise _ConversationControl("Insufficient request budget.")
            graph, authority, classify, approval = self._dependencies
            turn = None
            focus = self._state.focus
            try:
                binding = graph.bind(clock=self._clock)
                publication = binding.publication
                if focus and focus.namespace != publication.namespace:
                    focus = None
                turn = _Turn(replace(self._state, focus=focus), context, binding, authority,
                             script, classify, approval, self._identity)
                output = turn.run(text, reply)
                focus = _Focus(turn.focus[0], publication.publication_id, publication.namespace) if turn.focus else None
                return output
            except AccessDenied:
                focus = None
                raise
            finally:
                remaining = self._state.remaining if turn is None else turn.remaining_requests
                self._state = replace(self._state, remaining=remaining, focus=focus)
                if turn is not None:
                    turn._provider.close()
