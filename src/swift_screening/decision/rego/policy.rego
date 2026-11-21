# swift-screening decision policy (Agent.md Phase 3, task 7).
#
# Mirrors swift_screening/decision/policy.py (the Python PolicyEngine) rule for rule; the
# parity test (tests/unit/test_opa_policy.py) runs both on the regression suite and the golden
# corpus and requires identical decisions, hit actions, geo actions and reason sets.
#
# Input (built by swift_screening.decision.opa.policy_input):
#   input.tenant   {review, block, pep_action, internal_list_action, identifier_hit_action,
#                   stale_action}
#   input.hits     [{score, list_type, exact_id, truncated, blockable}]
#   input.geo      [{kind, action}]
#   input.context  {parse_errors, missing_lists, stale_lists, forced_reasons, possible_duplicate,
#                   flags}
#
# Fail-closed rules are not configurable away: parse errors, missing lists, stale lists under
# "hold" and forced reasons always put the decision at REVIEW or above.
package swift_screening.policy

import rego.v1

version := "rules-rego-1.0"

severity := {"PASS": 0, "REVIEW": 1, "BLOCK": 2}

# ------------------------------------------------------------------ per-hit action
hit_action(h) := "PASS" if {
	h.score < input.tenant.review
} else := input.tenant.pep_action if {
	h.list_type == "pep"
} else := input.tenant.internal_list_action if {
	h.list_type == "internal"
} else := input.tenant.identifier_hit_action if {
	h.exact_id
} else := "BLOCK" if {
	h.score >= input.tenant.block
	h.blockable
} else := "REVIEW"

hit_actions := [hit_action(h) | some h in input.hits]

geo_actions := [g.action | some g in input.geo]

hit_reason(h) := "HIT_PEP" if {
	h.list_type == "pep"
} else := "HIT_INTERNAL" if {
	h.list_type == "internal"
} else := "HIT_SANCTIONS"

# ------------------------------------------------------------------ reasons
reasons contains hit_reason(h) if {
	some h in input.hits
	h.score >= input.tenant.review
}

reasons contains "HIT_IDENTIFIER" if {
	some h in input.hits
	h.score >= input.tenant.review
	h.exact_id
}

reasons contains "TRUNCATION_SUSPECTED" if {
	some h in input.hits
	h.score >= input.tenant.review
	h.truncated
}

reasons contains "EMBARGO_COUNTRY" if {
	some g in input.geo
	g.kind == "country"
}

reasons contains "EMBARGO_REGION" if {
	some g in input.geo
	g.kind != "country"
}

reasons contains "PARSE_FAILED" if input.context.parse_errors

reasons contains "LIST_UNAVAILABLE" if count(input.context.missing_lists) > 0

reasons contains "LIST_STALE" if count(input.context.stale_lists) > 0

reasons contains r if some r in input.context.forced_reasons

reasons contains "POSSIBLE_DUPLICATE" if input.context.possible_duplicate

reasons contains r if some r in input.context.flags

# ------------------------------------------------------------------ fail-closed floors
floors contains "REVIEW" if input.context.parse_errors

floors contains "REVIEW" if count(input.context.missing_lists) > 0

floors contains "REVIEW" if {
	count(input.context.stale_lists) > 0
	input.tenant.stale_action == "hold"
}

floors contains "REVIEW" if count(input.context.forced_reasons) > 0

# ------------------------------------------------------------------ decision
all_actions := array.concat(array.concat(hit_actions, geo_actions), [a | some a in floors])

max_severity := max([severity[a] | some a in all_actions]) if {
	count(all_actions) > 0
} else := 0

decision := d if {
	some d, s in severity
	s == max_severity
}

reason_list := array.concat(["NO_MATCH"], sort([r | some r in reasons])) if {
	decision == "PASS"
} else := sort([r | some r in reasons])

result := {
	"version": version,
	"decision": decision,
	"reasons": reason_list,
	"hit_actions": hit_actions,
	"geo_actions": geo_actions,
}
