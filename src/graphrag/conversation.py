"""Owner-bound enterprise questions with a concrete offline-only model boundary."""

from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, fields, replace
from datetime import datetime
import re
from threading import Lock
from uuid import UUID, uuid4

from graphrag import chatbot, retrieval_models as rm
from graphrag.audit import AuditEventType as Kind, AuditOutcome as Outcome, AuditReason as Reason, AuditUnavailable
from graphrag.authorization import AccessDenied, AccessPurpose, AuthorizedGraphRetriever, PublishedGraph, authorize
from graphrag.authorization.contracts import (
    AuthoritySource, AuthorizationFacts, AuthorizationRequest, InformationClass, Operation, _ResourceLimit,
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


class _Cancelled(_ConversationControl):
    pass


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
        self._binding.check_time()
        try:
            facts = self._source.snapshot(context, request)
        except Exception:
            raise AccessDenied() from None
        self._binding.check_time()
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
        self._binding.check_time()
        _require_current(self._context, now)
        if not self._binding.publication.published_at <= now < self._deadline:
            raise AccessDenied()
        return now

    def check(self):
        self._check_publication()
        principal = self._identity.current_principal()
        self._binding.check_time()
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
        # Evaluating large populations can outlast an earlier grant. A refresh
        # can shorten a window beyond what was recorded in the original result.
        if self._facts:
            now = self._check_publication()
            if not principal.valid_from <= now < principal.valid_until:
                raise AccessDenied()
            if any(not f.valid_from <= now < f.valid_until for f in self._facts.values()):
                raise AccessDenied()
        # Disclosure approval must be tested at this final instant too.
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

    def __init__(self, state, question, binding, authority, script, classify, approval, identity):
        if type(script) is not OfflineScript:
            raise AccessDenied()
        self.question = question
        context = question.context
        self.context = context
        self._audit = binding.graph.audit
        self._conversation_id = state.conversation_id
        self._publication_id = binding.publication.publication_id
        self._prior_focus = state.focus
        self.purpose = state.purpose
        self.authority = _QuestionAuthority(authority, context, binding, identity)
        self.destination = script.destination
        self.approval = approval
        self.classify = classify
        self.levels = set()
        super().__init__(_OfflineProvider(script, classify, self.check_disclosure), binding.session,
                         context_factory=lambda: context, max_requests=state.remaining, clock=chatbot.monotonic)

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

    def _record(self, kind):
        return self._audit.record(kind, conversation_id=self._conversation_id, request_id=self.context.request_id,
                                  publication_id=self._publication_id, purpose=self.purpose)

    def check_disclosure(self, levels):
        with self._record(Kind.DISCLOSURE) as event:
            try:
                decision, approval = self._disclosure_decision(levels)
            except _ResourceLimit:
                event.finish(Outcome.DENIED, Reason.RESOURCE_LIMIT)
                raise
            except AccessDenied:
                event.finish(Outcome.DENIED, Reason.AUTHORITY)
                raise
            if decision is not DisclosureDecision.ALLOW:
                event.finish(Outcome.DENIED, Reason(decision.value))
                raise AccessDenied()
            event.finish(Outcome.SUCCESS, classification=max(levels))
        # A recorded preflight is not a request. Journal contention can outlast approval.
        now = self.authority.check()
        if approval is not None and not approval.valid_from <= now < approval.valid_until:
            raise AccessDenied()

    def _disclosure_decision(self, levels):
        self.authority.check()
        if not levels or any(type(c) is not InformationClass for c in levels):
            return DisclosureDecision.UNCLASSIFIED, None
        if self.destination is not None:
            request = DisclosureRequest(self.destination, self.purpose, levels)
            approval = self.approval(self.destination, self.purpose) if self.approval else None
            now = self.authority.check()
            return evaluate_disclosure(self.context, request, approval, now=now), approval
        return DisclosureDecision.ALLOW, None

    def _provider_step(self, question, exchange, declarations, staged):
        with self._record(Kind.PROVIDER_STEP) as event:
            try:
                step = super()._provider_step(question, exchange, declarations, staged)
            except _ResourceLimit:
                event.finish(Outcome.DENIED, Reason.RESOURCE_LIMIT)
                raise
            except AccessDenied:
                event.finish(Outcome.DENIED, Reason.AUTHORITY)
                raise
            event.finish(Outcome.SUCCESS)
            return step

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
                    self._time_left(self.question)
                    self.question.charge_retrieval()
                    reader.read(Operation.DEPARTMENT.value, anchor.business_id)
                else:
                    self._charge_resolution(self.question)
                    reader.resolve(anchor.label, anchor.business_id, match_by="id")
            self.focus = (anchor,)
        return self._compatible_focus(label)

    def _time_left(self, question):
        try:
            return super()._time_left(question)
        except chatbot.ChatError:
            raise _ResourceLimit() from None

    def _read_clarification(self, question, prompt, reply, expires, *, limit):
        # Only the caller's wait pauses active time. Charge the surrounding checks.
        self.authority.check()
        answer = super()._read_clarification(question, prompt, reply, expires, limit=limit)
        self.authority.check()
        if answer is None:
            return None
        if answer.strip() == "/cancel":
            raise _Cancelled("Question cancelled.")
        self._record_text(answer)
        self.authority.check()
        self._time_left(question)
        return answer

    def check_delivery(self):
        self.authority.check()
        self._time_left(self.question)

    def run(self, text, reply):
        self._time_left(self.question)
        self._record_text(text)
        self._time_left(self.question)
        output = self._run_question(self.question, text, reply)
        self.check_delivery()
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
        self._busy = False
        self._audit = graph.audit
        conversation_id = uuid4()
        with _public_errors():
            with self._audit.record(Kind.OPEN, conversation_id=conversation_id, purpose=purpose) as event:
                context = self._authenticate(conversation_id, purpose)
                event.finish(Outcome.SUCCESS, request_id=context.request_id)
        self._state = ConversationState(conversation_id, context.principal.identity, purpose, max_requests)

    def _authenticate(self, conversation_id, purpose):
        with self._audit.record(Kind.IDENTITY, conversation_id=conversation_id, purpose=purpose) as event:
            try:
                context = enterprise_context(self._identity, clock=self._clock)
            except Exception:
                event.finish(Outcome.DENIED, Reason.IDENTITY)
                raise
            event.finish(Outcome.SUCCESS, request_id=context.request_id)
            return context

    @property
    def conversation_id(self) -> UUID:
        return self._state.conversation_id

    @property
    def remaining_requests(self) -> int:
        return self._state.remaining

    @contextmanager
    def _owned(self, kind):
        # Reserve exclusive ownership, then release the mutex before journal I/O.
        with self._lock:
            if self._busy:
                raise ConversationError("Conversation is busy.")
            self._busy = True
        try:
            with _public_errors(), ExitStack() as release:
                if self._identity is None:
                    raise _ConversationControl("Conversation is closed.")
                with self._audit.record(kind, conversation_id=self.conversation_id, purpose=self._state.purpose) as event:
                    try:
                        if kind is Kind.QUESTION:
                            context = self._authenticate(self.conversation_id, self._state.purpose)
                        else:
                            # Reset and close must remain available when the journal is full.
                            context = enterprise_context(self._identity, clock=self._clock)
                        if context.principal.identity != self._state.owner:
                            raise AccessDenied()
                    except AuditUnavailable:
                        raise
                    except Exception:
                        event.finish(Outcome.DENIED, Reason.IDENTITY)
                        raise
                    event.finish(Outcome.UNKNOWN, request_id=context.request_id)
                    try:
                        yield context, event, release
                    except _Cancelled:
                        event.finish(Outcome.CANCELLED)
                        raise
                    except _ResourceLimit:
                        event.finish(Outcome.DENIED, Reason.RESOURCE_LIMIT)
                        raise
                    except (AccessDenied, _ConversationControl):
                        event.finish(Outcome.DENIED, Reason.SCOPE)
                        raise
                    if kind is not Kind.QUESTION:
                        event.finish(Outcome.SUCCESS)
        finally:
            with self._lock:
                self._busy = False

    def reset(self):
        with self._owned(Kind.RESET):
            self._state = replace(self._state, focus=None)

    def close(self):
        with self._owned(Kind.CLOSE):
            self._state = replace(self._state, owner=None, focus=None)
            self._identity = self._dependencies = self._clock = self._audit = None

    def _confirm_delivery(self, turn):
        # Completion of a question is observable before control returns to the caller.
        # Revalidate after the journal write while still holding conversation ownership.
        try:
            turn.check_delivery()
        except Exception as error:
            self._state = replace(self._state, focus=None)
            with turn._record(Kind.RELEASE_BLOCKED) as event:
                event.finish(Outcome.DENIED, Reason.RESOURCE_LIMIT if isinstance(error, _ResourceLimit)
                             else Reason.AUTHORITY)
            raise

    def ask(self, text: str, reply: Callable[[str], str], *, script: OfflineScript) -> str:
        deadline = chatbot.monotonic() + chatbot.ACTIVE_SECONDS
        with self._owned(Kind.QUESTION) as (context, event, release):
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
                # All reads observe the same deadline, including pauses for caller input.
                question = chatbot._Question(deadline, context)

                def check_time():
                    if chatbot.monotonic() >= question.deadline:
                        raise _ResourceLimit()

                binding = graph._bind(self._clock, context.request_id, self.conversation_id, check_time)
                publication = binding.publication
                event.finish(Outcome.UNKNOWN, publication_id=publication.publication_id)
                if focus and focus.namespace != publication.namespace:
                    focus = None
                turn = _Turn(replace(self._state, focus=focus), question, binding, authority,
                             script, classify, approval, self._identity)
                output = turn.run(text, reply)
                focus = _Focus(turn.focus[0], publication.publication_id, publication.namespace) if turn.focus else None
                event.finish(Outcome.PARTIAL if output.startswith(chatbot._PARTIAL_PREFIX) else Outcome.SUCCESS)
                def release_answer(error_type, error, traceback):
                    if error_type is not None:
                        # The journal failed after the question staged its new focus.
                        self._state = replace(self._state, focus=None)
                        return
                    self._confirm_delivery(turn)

                release.push(release_answer)
                return output
            except (AccessDenied, AuditUnavailable):
                focus = None
                raise
            finally:
                remaining = self._state.remaining if turn is None else turn.remaining_requests
                self._state = replace(self._state, remaining=remaining, focus=focus)
                if turn is not None:
                    turn._provider.close()
