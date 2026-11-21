"""UK Sanctions List (FCDO) and OFAC Consolidated (non-SDN) connectors, end to end.

The XML samples follow the structure of the live files (checked 2026-11-17) but every name,
number and vessel is invented.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from swift_screening.cli import main
from swift_screening.config.models import AppConfig, ListSettings, TenantConfig
from swift_screening.decision.models import Decision
from swift_screening.lists.connectors.base import ListFormatError
from swift_screening.lists.connectors.official import (
    OfacConsolidatedConnector,
    OfacSdnConnector,
    UkSanctionsListConnector,
    _registration_numbers,
)
from swift_screening.lists.registry import FORMATS, connector_for, refresh_list
from swift_screening.lists.store import ListStore
from swift_screening.matching.index import WatchlistIndex
from swift_screening.service import EntityRequest, ScreeningService
from swift_screening.synth.generator import PartySpec, mt103
from tests.conftest import make_config

UK_XML = """<?xml version="1.0" encoding="utf-8"?>
<Designations xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <DateGenerated>16/11/2026</DateGenerated>
  <Designation>
    <LastUpdated>01/10/2026</LastUpdated>
    <DateDesignated>15/03/2022</DateDesignated>
    <UniqueID>FIC0001</UniqueID>
    <OFSIGroupID>99001</OFSIGroupID>
    <Names>
      <Name><Name1>Dragomir</Name1><Name2>Petrovich</Name2><Name6>ZELENKOV</Name6>
        <NameType>Primary Name</NameType></Name>
      <Name><Name1>Dragomir</Name1><Name6>ZELENKOFF</Name6>
        <NameType>Primary name variation</NameType></Name>
      <Name><Name1>Drago</Name1><Name6>Zelen</Name6>
        <NameType>ALias</NameType><AliasStrength>Good quality a.k.a</AliasStrength></Name>
      <Name><Name6>The Gardener</Name6>
        <NameType>Alias</NameType><AliasStrength>Low quality a.k.a</AliasStrength></Name>
    </Names>
    <NonLatinNames><NonLatinName>
      <NameNonLatinScript>Драгомир Петрович Зеленков</NameNonLatinScript>
      <NonLatinScriptType>Cyrillic</NonLatinScriptType>
    </NonLatinName></NonLatinNames>
    <Titles><Title>Colonel</Title></Titles>
    <RegimeName>The Fictonia (Sanctions) (EU Exit) Regulations 2019</RegimeName>
    <IndividualEntityShip>Individual</IndividualEntityShip>
    <DesignationSource>UK</DesignationSource>
    <SanctionsImposed>Asset freeze|Travel Ban</SanctionsImposed>
    <OtherInformation>Fictional test entry.</OtherInformation>
    <Addresses><Address><AddressLine6>Fictograd</AddressLine6>
      <AddressCountry>Fictonia</AddressCountry></Address></Addresses>
    <IndividualDetails><Individual>
      <DOBs><DOB>dd/mm/1961</DOB><DOB>04/07/1962</DOB></DOBs>
      <Nationalities><Nationality>Fictonia</Nationality></Nationalities>
      <Genders><Gender>Male</Gender></Genders>
      <PassportDetails><Passport><PassportNumber>FP4455661</PassportNumber>
        <PassportAdditionalInformation>Fictonia</PassportAdditionalInformation></Passport>
      </PassportDetails>
      <NationalIdentifierDetails><NationalIdentifier>
        <NationalIdentifierNumber>77120054321</NationalIdentifierNumber></NationalIdentifier>
      </NationalIdentifierDetails>
      <Positions><Position>Deputy Minister</Position></Positions>
    </Individual></IndividualDetails>
  </Designation>
  <Designation>
    <UniqueID>FIC0002</UniqueID>
    <Names>
      <Name><Name6>OOO VERDANTEX HOLDINGS</Name6><NameType>Primary Name</NameType></Name>
      <Name><Name6>VERDANTEX HOLDINGS LLC</Name6><NameType>Primary Name Variation</NameType></Name>
    </Names>
    <RegimeName>The Fictonia (Sanctions) (EU Exit) Regulations 2019</RegimeName>
    <IndividualEntityShip>Entity</IndividualEntityShip>
    <Addresses><Address><AddressCountry>Fictonia</AddressCountry></Address>
      <Address><AddressCountry>Fictonia</AddressCountry></Address></Addresses>
    <EntityDetails><Entity>
      <BusinessRegistrationNumbers>
        <BusinessRegistrationNumber>Tax ID No. 7799001122 (Fictonia); Registration Number 1159900887766 (Fictonia)</BusinessRegistrationNumber>
      </BusinessRegistrationNumbers>
      <TypeOfEntities><TypeOfEntity>Limited Liability Company</TypeOfEntity></TypeOfEntities>
    </Entity></EntityDetails>
  </Designation>
  <Designation>
    <UniqueID>FIC0003</UniqueID>
    <Names><Name><Name6>NORTHERN FABLE</Name6><NameType>Primary Name</NameType></Name></Names>
    <RegimeName>The Fictonia (Sanctions) (EU Exit) Regulations 2019</RegimeName>
    <IndividualEntityShip>Ship</IndividualEntityShip>
    <ShipDetails><Ship>
      <IMONumbers><IMONumber>IMO9876543</IMONumber></IMONumbers>
      <CurrentBelievedFlagOfShips><CurrentBelievedFlagOfShip>Fictonia</CurrentBelievedFlagOfShip>
      </CurrentBelievedFlagOfShips>
    </Ship></ShipDetails>
  </Designation>
  <Designation>
    <UniqueID>FIC0004</UniqueID>
    <Names>
      <Name><Name1>Yaqub</Name1><Name6>Fictari</Name6><NameType>Alias</NameType></Name>
    </Names>
    <IndividualEntityShip>Individual</IndividualEntityShip>
  </Designation>
</Designations>
""".encode()

OFAC_CONS_XML = b"""<?xml version="1.0" standalone="yes"?>
<sdnList xmlns="https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/XML">
  <publshInformation><Publish_Date>11/04/2026</Publish_Date><Record_Count>1</Record_Count></publshInformation>
  <sdnEntry>
    <uid>95001</uid><lastName>FICTOPETROL PJSC</lastName><sdnType>Entity</sdnType>
    <programList><program>FICTION-EO1</program></programList>
  </sdnEntry>
</sdnList>"""


def _uk() -> list:  # type: ignore[type-arg]
    return UkSanctionsListConnector().snapshot(UK_XML, "test").entries


# ------------------------------------------------------------------ UK connector mapping
@pytest.mark.scenario("F.1")
def test_uk_snapshot_metadata() -> None:
    snap = UkSanctionsListConnector().snapshot(UK_XML, "test")
    assert snap.list_id == "UK_SANCTIONS"
    assert snap.published_at == datetime(2026, 11, 16, tzinfo=UTC)
    assert snap.version.startswith("2026-11-16T00:00:00Z#")
    assert [e.entry_id for e in snap.entries] == ["FIC0001", "FIC0002", "FIC0003", "FIC0004"]
    assert [e.entry_type for e in snap.entries] == [
        "individual",
        "organisation",
        "vessel",
        "individual",
    ]


def test_uk_individual_names_and_aliases() -> None:
    person = _uk()[0]
    assert person.name == "Dragomir Petrovich ZELENKOV"
    # name-type casing varies in the live file ("Primary name variation", "ALias")
    assert person.aliases == [
        "Dragomir ZELENKOFF",
        "Drago Zelen",
        "Драгомир Петрович Зеленков",
    ]
    assert person.weak_aliases == ["The Gardener"]


def test_uk_individual_details() -> None:
    person = _uk()[0]
    assert person.dates_of_birth == ["dd/mm/1961", "04/07/1962"]
    assert person.nationalities == ["Fictonia"]
    assert person.countries == ["Fictonia"]
    assert person.programs == ["The Fictonia (Sanctions) (EU Exit) Regulations 2019"]
    assert person.remarks == "Fictional test entry."
    assert {(i.type, i.value) for i in person.identifiers} == {
        ("PASSPORT", "FP4455661"),
        ("NATIONAL_ID", "77120054321"),
    }
    # descriptive data is kept, but never as an identifier
    assert person.attributes["Gender"] == ["Male"]
    assert person.attributes["Title"] == ["Colonel"]
    assert person.attributes["Position"] == ["Deputy Minister"]
    assert person.attributes["OFSI group ID"] == ["99001"]


def test_uk_entity_registration_numbers_and_countries() -> None:
    org = _uk()[1]
    assert org.name == "OOO VERDANTEX HOLDINGS"
    assert org.aliases == ["VERDANTEX HOLDINGS LLC"]
    assert org.countries == ["Fictonia"]  # deduplicated
    values = {i.value for i in org.identifiers if i.type == "OTHER"}
    assert {"7799001122", "1159900887766"} <= values  # both numbers, label stripped
    assert org.attributes["Type of entity"] == ["Limited Liability Company"]


def test_uk_ship_imo_and_flag() -> None:
    ship = _uk()[2]
    assert ship.entry_type == "vessel"
    assert [(i.type, i.value) for i in ship.identifiers] == [("IMO", "IMO9876543")]
    assert ship.attributes["Flag"] == ["Fictonia"]


def test_uk_designation_without_primary_name_keeps_first_name() -> None:
    only_alias = _uk()[3]
    assert only_alias.name == "Yaqub Fictari" and only_alias.aliases == []


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("UK Company no. 06527449", ["UK Company no. 06527449", "06527449"]),
        ("BY100104937 ", ["BY100104937"]),
        ("OGRN - 1022502117505", ["OGRN - 1022502117505", "1022502117505"]),
        ("Ma.Bko.2013.M.1610", ["Ma.Bko.2013.M.1610"]),  # short fragments are not split out
        ("   ", []),
    ],
)
def test_registration_number_extraction(raw: str, expected: list[str]) -> None:
    assert _registration_numbers(raw) == expected


@pytest.mark.scenario("F.4")
@pytest.mark.parametrize(
    "data",
    [
        UK_XML[: len(UK_XML) // 2],  # truncated download
        b"<html>Service unavailable</html>",
        b"<Designations><DateGenerated>16/11/2026</DateGenerated></Designations>",
        b"<Designations><Designation><Names><Name><Name6>X</Name6></Name></Names>"
        b"</Designation></Designations>",  # no UniqueID
        b"<Designations><Designation><UniqueID>A1</UniqueID><Names/></Designation>"
        b"</Designations>",  # no name
        b'<!DOCTYPE x [<!ENTITY e "x">]><Designations/>',
    ],
)
def test_uk_malformed_sources_fail_closed(data: bytes) -> None:
    with pytest.raises(ListFormatError):
        UkSanctionsListConnector().snapshot(data, "test")


# ------------------------------------------------------------------ OFAC consolidated
@pytest.mark.scenario("F.1")
def test_ofac_consolidated_connector() -> None:
    snap = OfacConsolidatedConnector().snapshot(OFAC_CONS_XML, "test")
    assert snap.list_id == "OFAC_CONSOLIDATED"
    assert snap.entries[0].name == "FICTOPETROL PJSC"
    assert snap.entries[0].programs == ["FICTION-EO1"]
    assert snap.published_at == datetime(2026, 11, 4, tzinfo=UTC)
    # Distinct list identity and source from the SDN list it shares a format with
    assert OfacConsolidatedConnector.default_url != OfacSdnConnector.default_url
    assert OfacSdnConnector.list_id == "OFAC_SDN"


# ------------------------------------------------------------------ registry / CLI
@pytest.mark.parametrize(
    "fmt,list_id",
    [
        ("uk", "UK_SANCTIONS"),
        ("ofac-consolidated", "OFAC_CONSOLIDATED"),
        ("ofac", "OFAC_SDN"),
        ("un", "UN_CONSOLIDATED"),
        ("eu", "EU_FSF"),
    ],
)
def test_registry_formats(fmt: str, list_id: str) -> None:
    assert fmt in FORMATS
    assert connector_for(fmt).list_id == list_id
    assert connector_for(fmt, "TENANT_COPY").list_id == "TENANT_COPY"
    # the override is per instance: the class default stays intact
    assert connector_for(fmt).list_id == list_id


def test_cli_loads_new_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SWIFT_SCREENING_LIST_STORE", str(tmp_path / "store"))
    monkeypatch.setenv("SWIFT_SCREENING_DATABASE_URL", f"sqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setenv("SWIFT_SCREENING_LOG_JSON", "false")
    for fmt, data, list_id, added in (
        ("uk", UK_XML, "UK_SANCTIONS", 4),
        ("ofac-consolidated", OFAC_CONS_XML, "OFAC_CONSOLIDATED", 1),
    ):
        src = tmp_path / f"{fmt}.xml"
        src.write_bytes(data)
        assert main(["lists", "load", "--format", fmt, "--source", str(src)]) == 0
        out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert out["list_id"] == list_id and out["added"] == added
    # a malformed file is rejected and the last good snapshot is kept (exit code 2)
    bad = tmp_path / "bad.xml"
    bad.write_bytes(b"<html>maintenance</html>")
    assert main(["lists", "load", "--format", "uk", "--source", str(bad)]) == 2
    status = ListStore(tmp_path / "store").status("UK_SANCTIONS", 36)
    assert status.last_error and status.entries == 4 and status.version


# ------------------------------------------------------------------ end to end screening
@pytest.fixture(scope="module")
def uk_service(tmp_path_factory: pytest.TempPathFactory) -> tuple[ScreeningService, TenantConfig]:
    folder = tmp_path_factory.mktemp("uk")
    src = folder / "uk.xml"
    src.write_bytes(UK_XML)
    cons = folder / "cons.xml"
    cons.write_bytes(OFAC_CONS_XML)
    store = ListStore(folder / "store")
    refresh_list(store, connector_for("uk"), str(src))
    refresh_list(store, connector_for("ofac-consolidated"), str(cons))
    base = make_config().tenant("t1")
    assert base is not None
    t = base.model_copy(
        update={"lists": ListSettings(enabled=["UK_SANCTIONS", "OFAC_CONSOLIDATED"])}
    )
    return ScreeningService(store, AppConfig(tenants=[t])), t


def _ids(r) -> set[tuple[str, str]]:  # type: ignore[no-untyped-def]
    return {(h.matched_entry.list, h.matched_entry.id) for h in r.hits}


@pytest.mark.scenario("C.1")
def test_uk_primary_name_is_screened(uk_service) -> None:  # type: ignore[no-untyped-def]
    svc, t = uk_service
    r = svc.screen_mt(mt103(beneficiary=PartySpec(name="Dragomir Petrovich Zelenkov")), t)
    assert ("UK_SANCTIONS", "FIC0001") in _ids(r)
    assert r.decision == Decision.BLOCK
    assert "UK_SANCTIONS" in r.list_versions


@pytest.mark.scenario("C.11")
def test_uk_non_latin_name_is_screened(uk_service) -> None:  # type: ignore[no-untyped-def]
    svc, t = uk_service
    r = svc.screen_mt(mt103(beneficiary=PartySpec(name="Зеленков Драгомир")), t)
    assert ("UK_SANCTIONS", "FIC0001") in _ids(r) and r.decision != Decision.PASS


@pytest.mark.scenario("C.13")
def test_uk_entity_legal_form_variant(uk_service) -> None:  # type: ignore[no-untyped-def]
    svc, t = uk_service
    r = svc.screen_mt(mt103(beneficiary=PartySpec(name="Verdantex Holdings Ltd")), t)
    assert ("UK_SANCTIONS", "FIC0002") in _ids(r) and r.decision != Decision.PASS


@pytest.mark.scenario("D.8")
def test_uk_registration_number_exact_hit(uk_service) -> None:  # type: ignore[no-untyped-def]
    svc, t = uk_service
    req = EntityRequest(
        name="Unrelated Name", identifiers=[{"type": "OTHER", "value": "1159900887766"}]
    )
    r = svc.screen_entity(req, t)
    assert ("UK_SANCTIONS", "FIC0002") in _ids(r) and r.decision == Decision.BLOCK


@pytest.mark.scenario("D.10")
def test_uk_vessel_by_imo_in_free_text(uk_service) -> None:  # type: ignore[no-untyped-def]
    svc, t = uk_service
    r = svc.screen_mt(mt103(remittance="FREIGHT MV NORTHERN FABLE IMO 9876543"), t)
    assert ("UK_SANCTIONS", "FIC0003") in _ids(r) and r.decision != Decision.PASS


def test_uk_vessel_name_alone_is_not_a_party_hit(uk_service) -> None:  # type: ignore[no-untyped-def]
    """Vessel names only match in vessel context (lesson from live OFAC validation)."""
    svc, t = uk_service
    r = svc.screen_mt(mt103(beneficiary=PartySpec(name="Northern Fable Bakery")), t)
    assert ("UK_SANCTIONS", "FIC0003") not in _ids(r)


def test_ofac_consolidated_entity_is_screened(uk_service) -> None:  # type: ignore[no-untyped-def]
    svc, t = uk_service
    r = svc.screen_mt(mt103(beneficiary=PartySpec(name="Fictopetrol PJSC")), t)
    assert ("OFAC_CONSOLIDATED", "95001") in _ids(r) and r.decision != Decision.PASS


def test_clean_payment_passes_against_uk_lists(uk_service) -> None:  # type: ignore[no-untyped-def]
    svc, t = uk_service
    for seed in range(10):
        r = svc.screen_mt(mt103(seed=seed, remittance=f"INVOICE {seed} OFFICE SUPPLIES"), t)
        assert r.decision == Decision.PASS, [h.explanation for h in r.hits]
        assert set(r.list_versions) == {"UK_SANCTIONS", "OFAC_CONSOLIDATED"}


def test_uk_index_builds_with_all_identifier_types() -> None:
    snap = UkSanctionsListConnector().snapshot(UK_XML, "test")
    idx = WatchlistIndex([snap])
    assert idx.lookup_identifier("IMO", "9876543")
    assert idx.lookup_identifier("PASSPORT", "FP4455661")
    assert idx.lookup_identifier("OTHER", "7799001122")
