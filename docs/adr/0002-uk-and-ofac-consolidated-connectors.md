# ADR-0002: UK Sanctions List and OFAC Consolidated connectors; honorific surnames

Status: accepted (2026-11-18)

## Context

Phase 1 task 5 requires OFAC SDN **+ Consolidated**, UN, EU and **UK** connectors. ADR-0001
deferred the UK connector until its source format was verified (Agent.md section 9), and only
the OFAC SDN file had a connector.

## Source verification (Agent.md section 9, checked 2026-11-17)

| Question | Finding |
|---|---|
| Which UK list? | The OFSI Consolidated List of Asset Freeze Targets closed at 09:00 GMT on 28 Jan 2026 and is no longer updated. The FCDO **UK Sanctions List** is now the single source of UK designations. |
| UK download | `https://sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.xml` (also CSV, ODS, ODT, TXT, HTML, PDF; no JSON), linked from the GOV.UK publication "The UK sanctions list". |
| UK XML structure | Not documented field-by-field on GOV.UK (the format guide lists display headings only). Taken from the live file: root `Designations`, `DateGenerated` (dd/mm/yyyy), one `Designation` per record (6,449 on 2026-11-17) with `UniqueID`, `Names/Name/Name1..Name6` + `NameType` + optional `AliasStrength`, `NonLatinNames`, `IndividualEntityShip` (Individual / Entity / Ship), `RegimeName`, `Addresses/Address/AddressCountry`, and `IndividualDetails`, `EntityDetails` or `ShipDetails` blocks. |
| UK data quirks | `NameType` casing is inconsistent ("Primary Name", "Primary name", "Primary name variation", "ALias"); DOBs can be partial ("dd/mm/1961"); countries are names, not ISO codes (same as OFAC/UN); business registration numbers are free text, sometimes several in one value; some passport / national ID values are placeholders ("N/A") or 3-4 digits. |
| OFAC Consolidated | `https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/CONSOLIDATED.XML`, same legacy `sdnList/sdnEntry` schema as SDN.XML (486 records on 2026-11-04: SSI, NS-PLC, CMIC, ...). |

## Decisions

1. `UkSanctionsListConnector` (`--format uk`, list id `UK_SANCTIONS`).
   - Name = Name1..Name6 joined in order (Name6 is the surname or whole entity / ship name).
   - `NameType` is compared case-insensitively. The first "primary name" is the entry name;
     other primary names, "primary name variation", good-quality and **unknown** name types are
     strong aliases; "Low quality a.k.a" are weak aliases (same treatment as OFAC "weak").
     Non-Latin names are strong aliases. A designation with no primary name keeps its first
     name: names are never dropped.
   - Ship -> `vessel` (matched only in vessel context or by IMO, as for OFAC). Passport,
     national ID and IMO become identifiers. Each registration-number value is indexed raw and
     as every embedded number of 5+ characters ("Tax ID No. 7718989383 (Russia); Registration
     Number 1147746803049 (Russia)" -> both numbers). Implausible values are already ignored by
     the index (ADR-0001).
   - Gender, title, position, entity type, flag, designation source, UN reference and OFSI
     group ID are kept as descriptive `attributes`, never as identifiers.
   - Fails closed (`ListFormatError`) on a missing `UniqueID`, a designation without any name,
     a truncated / non-XML file, entity declarations, or zero records.
2. `OfacConsolidatedConnector` (`--format ofac-consolidated`, list id `OFAC_CONSOLIDATED`): a
   subclass of the SDN connector with its own id and URL.
3. **Default enabled lists are unchanged** (`OFAC_SDN`, `UN_CONSOLIDATED`, `EU_FSF`). An enabled
   list that is not loaded forces REVIEW (fail closed), so adding the new ids to the default
   would turn every result into REVIEW on deployments that have not loaded them. Tenants enable
   `UK_SANCTIONS` / `OFAC_CONSOLIDATED` explicitly. Whether they should become defaults is a
   governance decision.

## Recall finding: honorific words used as surnames

Benchmarking 40 random live UK designations (every obfuscation x MT:59 / MT:70 / MX:Cdtr /
MX:Ustrd) found 4 misses: "E. EL SHEIKH" for "ELSHAFEE EL SHEIKH". Normalisation dropped
"Sheikh" as a title, so the entry was indexed as "elshafee el" and the surname was invisible.
This affected every list, not only the UK one.

Changing the canonical normalisation in place was tried and rejected: list and query sides then
disagree for variants where "Sheikh" is in title position ("SHEIKH ELSHAFEE EL"), which turned
4 misses into 8. Instead the fix is **additive**:

- `normalize_name` (canonical form, C.8 "titles ignored") is unchanged.
- `normalize_name_variants` adds a second form that keeps an honorific used as a surname: any
  honorific right after an Arabic particle ("El Sheikh", "Al-Shaikh"), and a surname-type
  honorific (Sheikh / Shaikh / Haji / Mullah families, not Jr / Sr / III) as the last word of a
  name ("Zakwan Sheikh", "Ahmad Haji").
- The index stores both forms; the engine screens both query forms and keeps the best score per
  (entry, field). Free-text tokenisation treats such a word as a name token for retrieval.
  Recall can therefore only grow compared with the canonical form alone.

New fixture entry FX-0012 ("Zakwan Fadil El Sheikh", fictional) and frozen regression cases
R-053..R-056. **Sensitivity impact: increases only** (more candidates, no score lowered).

| Benchmark | Before | After |
|---|---|---|
| Fixture recall benchmark | 100% (3252/3252), FP 0/300, hard 0/55 | 100% (3381/3381 incl. FX-0012), FP 0/300, hard 0/59 |
| Public OFAC sample (200 real entries) | 100% (10815/10815), FP 0/200, hard 4/589 | unchanged |
| Live UK sample (40 entries) | 99.8% (2154/2158) | **100% (2158/2158)**, FP unchanged |

## Observed on the live UK list, not changed (needs governance)

Common-name check (same names as ADR-0001): 8 western names PASS; "Mohammed Ahmed", "Ali
Hassan" and "Abdul Rahman" REVIEW (genuine alias matches); **no BLOCK**. On 100 random
synthetic payee names, 15 reached REVIEW (none BLOCK). Most were "<word> Textiles Ltd" against
alias "TEKSTIL-SERVICE" (RUS3173), where "service" is generic so "tekstil" alone carries the
match, and one "Lobrotin Logistics" against "OBORONLOGISTICS". Reducing these means treating
words such as "textile" as generic or tightening joined-form fuzzy matching. Both lower
sensitivity, so per Agent.md (sections 0.8 and 8) they are left for the governance group and
the Phase 2 precision scorer.

## Contract

The API routes read raw bodies, so the generated OpenAPI described no request body and none of
the 401/413/415/429/503 responses the API returns (H.1-H.4, L.1). Routes now declare them
(documentation only, no behaviour change), and `tests/contract/test_api_conformance.py` runs
schemathesis against the **checked-in** `openapi/openapi.yaml`: no 5xx, every status code,
content type, header and body must match the spec.
