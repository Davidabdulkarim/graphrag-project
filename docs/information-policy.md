# Information classification and authorization policy

WP6.1 proposal under [ADR 0004](adr/0004-security-architecture.md). These are target read permissions. They do not describe controls already deployed. See the [acceptance catalog](authorization-acceptance.md) for examples and pending approvals.

## Reading the matrices

Each cell lists alternative complete grants. **E** is Employee, **P** Project Manager, **D** Department Manager, **H** HR Specialist and **A** Platform Administrator. Columns show only the rights of that assignment. Add E only for a separately assigned Employee. A dash denies that role a grant. All unlisted access is denied. A classification describes sensitivity, never sufficient authority by itself.

| Class | Meaning | External model processing |
| --- | --- | --- |
| C1 | Published internal information | Requires an approved provider agreement covering the use |
| C2 | Restricted collaboration | Also requires explicit organizational approval for the data and purpose |
| C3 | Confidential personnel or commercial information | Denied pending a separate policy decision |
| C4 | Highly confidential, dedicated purpose | Denied |
| Unclassified | No authorized use | Denied |

Apply the strictest applicable restriction to combined content, including prompts, evidence, conversation history and answers. No provider is approved by this document.

### Conversation processing

Only the current owner may continue, reset or close a conversation. A platform role grants no conversation access. Reassess retained focus under the current identity and purpose before reuse. Keep evidence, corrections and exchange history question-local.

[WP6.4](adr/0007-conversation-ownership-and-provider-governance.md) evaluates the entire simulated outbound exchange before every step. A processing approval binds provider, model, deployment, class, purpose and effective interval. The approval must cover every class present. Unclassified content and C3/C4 information are denied external processing. An authorized local read, billing consent or a previous approval cannot substitute for this decision.

In the offline implementation a complete product inherits the highest applicable sensitivity. Detailed assignments, assessments, approved aggregates, named matches, client-bearing context and nonpublic employee records are conservatively handled as C3. A narrow project roster without individual allocations is at least C2. Identity and decision metadata remain internal. No enterprise network transport is enabled.

## Scopes and accountable sources

| Scope | Authorized population | Accountable owner and source |
| --- | --- | --- |
| SELF | Principal's own employee record | Identity management and HR, verified account mapping |
| DIR | Published employee, department and office directory | HR and workplace management, approved current directory |
| CAT | Published skill and technology catalog | Competence management, approved catalog |
| MEM | Current project assignment | Resource management, effective assignment register |
| PM | Managed project | Project management office, current management mandate |
| DEPT | Led department and projects it owns | Organizational management and project office, current leadership and ownership records |
| TEAM | Current members of a led department covered by a personnel mandate | HR, approved supervision population intersected with department membership |
| HR | Assigned personnel population for a specified HR purpose | HR, authorized case or population register |
| OPS | Approved operational duties | Platform owner, privileged assignment register |

Identity management owns account eligibility and role assignments. Commercial owners approve client disclosure, Finance owns financial data, professional development owns assessments and resource management owns candidate populations and workload summaries. Security governance owns audit access. The named sources are required business authorities, not claims about existing integrations. Each owner must approve a freshness window and publication process before use. Unverified authority grants nothing.

## Entity and property matrix

Each entity's identity row defines its visibility. Additional fields require matching entity visibility. The schema discriminator `entity_type` inherits that visibility. IDs may appear only with an authorized identity. Free text must be approved at the stated class or receive stricter handling.

| Entity and fields | Class | E | P | D | H | A |
| --- | --- | --- | --- | --- | --- | --- |
| Employee `employee_id`, `first_name`, `last_name`, `job_title` | C1 published, C3 otherwise | DIR, SELF | — | TEAM | HR | — |
| Employee `email`, `hire_date`, `employment_status` | C3 | SELF | — | — | HR | — |
| Employee `termination_date` | C4 | — | — | — | HR case only | — |
| Department `department_id`, `name`, `description` | C1 | DIR | — | — | — | — |
| Project `project_id`, `name`, `status`, `description`, `start_date`, `end_date` | C2 | MEM | PM | DEPT | — | — |
| Project `priority` | C3 | — | PM | DEPT | — | — |
| Project `budget`, `currency` | C4 | — | — | — | — | — |
| Skill `skill_id`, `name`, `category`, `description` | C1 | CAT | — | — | — | — |
| Technology `technology_id`, `name`, `category`, `description` | C1 | CAT | — | — | — | — |
| Client `client_id`, `name`, `industry`, `country` | C3 | — | PM with commercial approval | — | — | — |
| Office `office_id`, `name`, `city`, `country` | C1 | DIR | — | — | — | — |

Client approval is project-specific and covers only fields necessary for delivery. Industry and country require explicit inclusion. Employee email remains confidential until its source and publication status are confirmed. The [existing projections](neo4j-retrieval.md) exclude employee email, budget and currency. Classification does not add fields to retrieval.

## Relationship and property matrix

Require both visible endpoints and the relationship grant, in either traversal direction. A property additionally requires the corresponding edge. An edge reveals no unrelated relationships. C1 directory links apply only to published records. Nonpublic HR placement is C3.

| Relationship or additional fields | Class | E | P | D | H | A |
| --- | --- | --- | --- | --- | --- | --- |
| Employee → Department `WORKS_IN` | C1/C3 | DIR | — | TEAM | HR | — |
| Employee → Employee `REPORTS_TO` | C2 | SELF upward | — | TEAM | HR | — |
| Employee → Project `WORKS_ON`, `role` | C2 | SELF, MEM | PM | TEAM | — | — |
| `WORKS_ON` `allocation_percentage`, `start_date`, `end_date` | C3 | SELF | PM | TEAM | — | — |
| Employee → Project `MANAGES` | C2 | MEM | PM | DEPT | — | — |
| Employee → Department `LEADS` | C1 | DIR | — | — | — | — |
| Employee → Skill `HAS_SKILL`, `proficiency`, `years_experience` | C3 | SELF | — | TEAM | — | — |
| Employee → Office `BASED_AT` | C2 | SELF | — | TEAM | HR | — |
| Employee → Technology `HAS_EXPERIENCE_WITH`, `years_experience` | C3 | SELF | — | TEAM | — | — |
| Project → Skill `REQUIRES_SKILL`, `required_proficiency` | C2 | MEM | PM | DEPT | — | — |
| Project → Technology `USES_TECHNOLOGY` | C2 | MEM | PM | DEPT | — | — |
| Project → Project `DEPENDS_ON` | C2 | MEM | PM | DEPT | — | — |
| Project → Client `DELIVERED_FOR` | C3 | — | PM with commercial approval | — | — | — |
| Department → Project `OWNS` | C2 | MEM | PM | DEPT | — | — |
| Department → Office `LOCATED_AT` | C1 | DIR | — | — | — | — |
| Skill → Technology `RELATED_TO` | C1 | CAT | — | — | — | — |

For detailed TEAM assignments, the same led department must cover supervision of the employee and ownership of the project. Apply this check before ranking or limiting employee projects. Ordinary membership on an external project retains the separate MEM roster view. It cannot extend TEAM to individual external assignments. SELF and PM remain independent grants within their permitted purposes.

For dependencies require a permitted source project, independently visible target and approved link. Reporting authority covers the subordinate's scope. An outside manager can appear only as an approved directory summary. Stop at that boundary, except for the employee's own authorized upward chain. Reporting links never grant recursive personnel rights.

## Retrieval matrix

These are upper bounds for the [existing Python operations](neo4j-retrieval.md). Always intersect with permitted facts above. A narrower derived result below is a separate product. If a permitted projection cannot be produced, withhold the result.

| Operation | E | P | D | H | A | Result constraint |
| --- | --- | --- | --- | --- | --- | --- |
| `resolve_entity` | DIR, SELF, MEM | PM | TEAM, DEPT | HR | — | Employee or project identities only |
| `suggest_entities` | DIR, SELF, MEM | PM | TEAM, DEPT | HR | — | Same population for discovery |
| `get_employee_projects` | SELF | PM | TEAM | — | — | Only authorized assignments |
| `get_employee_skills` | SELF | — | TEAM | — | — | Recorded assessments |
| `get_employee_technologies` | SELF | — | TEAM | — | — | Recorded experience |
| `get_project_staffing` | MEM | PM | DEPT | — | — | Roster for members, allocations for PM, ownership and approved planning summary for DEPT |
| `get_project_dependencies` | MEM | PM | DEPT | — | — | Approved links in both directions |
| `get_project_context` | MEM | PM | DEPT | — | — | Separate priority and client decisions |
| `get_management_chain` | SELF | — | TEAM | HR | — | Authorized hops only |
| `get_direct_reports` | — | — | TEAM | HR | — | Authorized subordinates only |
| `get_employee_organization` | DIR, SELF | — | TEAM | HR | — | Base office separately restricted |
| `get_department_organization` | DIR | — | DEPT | — | — | Published roster and independently authorized projects |
| `get_recorded_skill_coverage` | — | PM | DEPT and TEAM | — | — | Approved candidate product only |

## Derived information and evidence

| Product | Class | Complete grant and output |
| --- | --- | --- |
| Published department roster | C1 | DIR, published members only |
| Personal chain and project roster | C2 | SELF upward chain or MEM roster with roles, respectively |
| Reporting structure | C2 | TEAM or HR within authorized reporting scope |
| Personal assessments and workload | C3 | SELF, own evidence only |
| Project staffing | C3 | PM, assignments on managed projects only |
| External commitments | C3 | TEAM, approved total workload for the employee over the planning period, no project names, IDs, roles or individual assignment dates |
| Department staffing and skill distribution | C3 | DEPT staffing or TEAM skills, respectively, only after owners approve population and aggregation rules |
| Named recorded skill matches | C3 | PM within the project's approved staffing population, or DEPT intersected with TEAM and that population |
| Client portfolio | C3 | PM, approved client links on managed projects only |
| Organization-wide rankings, workforce analytics and financial comparisons | C4 | Denied to all five roles |

For named matches release only approved directory identities and the fact of meeting the visible recorded requirements. No raw assessments, employment status, scores or claims about availability or suitability. Missing candidate population approval means no candidate disclosure. Never treat the evidence-rich coverage result as the approved projection. Withhold summaries when aggregation rules are absent.

`lookup`, suggestions, ambiguity, issue counts, `rejected_collections`, `truncated`, chain termination and coverage assessments may describe only authorized evidence. Do not equate withheld information with missing, invalid or negative evidence. Preserve identity validation, deterministic ordering and data-quality rules. Never assert global completeness from a scoped answer. Edge evidence including `source_type`, `source_id`, `relationship_type`, `target_type`, `target_id` and `properties` inherits the underlying permissions.

Authorization constraints must define the eligible population for user-visible result limiting, ranking, aggregation and associated metadata. Unauthorized information must not contribute to these computations. Existing identity validation and evidence integrity requirements must remain enforced, including checks that require a broader data scope. Such checks must not disclose unauthorized information.

Operational metrics and minimized ingestion status are C2 OPS. Relationship `revision`, internal identifiers, detailed diagnostics and audit records are C3 operational information requiring explicit task approval under OPS. No raw business content or conversation text is included.

## Lifecycle

- Active employment requires current account eligibility. On leave requires explicit identity and HR policy approval. Inactive and terminated employees receive no employee-derived rights. Retained HR records do not restore account access.
- Planned and active projects require current approved mandates. MEM uses inclusive assignment dates on the agreed organizational business date. Without an agreed calendar or verified effective dates, withhold membership grants.
- Completed and cancelled projects and expired assignments grant no continuing access. A separately approved C2 historical summary may contain project ID, name and recorded status for SELF, historical PM or historical DEPT within the approved retention period. No current project context follows from history. Without owner approval and a retention rule, deny historical disclosure.
