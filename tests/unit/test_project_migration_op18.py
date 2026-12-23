"""Project migration against OpenProject 18 (inventory groups G4, G5, G7, G11).

* G5: OpenProject 18 accepts identifiers made only of ``A-Z0-9_``, with a
  leading letter and at most 10 characters, and compares them
  case-insensitively. Pre-created projects must be found under either rule,
  and names must match despite stray whitespace (Jira's ``"User Experience "``).
* G4: when one project gets created, the projects that already existed must
  stay in the mapping and in the post-setup.
* G7: the creation script wrote the Jira key/id of *another* project (loop
  leftovers) through custom field ids that never resolved.
* G11: ``Project#types`` is gone; types are enabled through ``ProjectType``.

The Ruby fragments run against a real ``ruby`` with minimal fakes (skipped
when ``ruby`` is not installed).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from typing import Any
from unittest.mock import MagicMock

import pytest

from src import config as cfg
from src.application.components import project_migration as pm_mod
from src.application.components.project_migration import ProjectMigration
from src.infrastructure.openproject.openproject_project_setup_service import OpenProjectProjectSetupService
from src.infrastructure.openproject.openproject_provenance_service import OpenProjectProvenanceService
from src.infrastructure.openproject.ruby_type_compat import ruby_enable_type_in_project
from src.utils.project_identifier import semantic_project_identifier

pytestmark = pytest.mark.unit

RUBY = shutil.which("ruby")
needs_ruby = pytest.mark.skipif(RUBY is None, reason="ruby interpreter not available")

OP18_IDENTIFIER = re.compile(r"^[A-Z][A-Z0-9_]{0,9}$")


# ── identifier generation ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("CE", "CE"),
        ("esqa", "ESQA"),
        ("ESSUPPORT", "ESSUPPORT"),
        ("j2o-migration-provenance", "J2O_MIGRAT"),
        ("j2o-reporting", "J2O_REPORT"),
        ("1ABC", "P1ABC"),
        ("", "P"),
    ],
)
def test_semantic_identifier_follows_the_op18_rule(raw: str, expected: str) -> None:
    ident = semantic_project_identifier(raw)
    assert ident == expected
    assert OP18_IDENTIFIER.match(ident), f"{ident!r} breaks the OpenProject 18 identifier rule"


def test_semantic_identifier_avoids_collisions_case_insensitively() -> None:
    first = semantic_project_identifier("LONGPROJECTA")
    second = semantic_project_identifier("LONGPROJECTB", taken={first.lower()})
    third = semantic_project_identifier("LONGPROJECTC", taken={first, second})

    assert first == "LONGPROJEC"
    assert second == "LONGPROJE2"
    assert third == "LONGPROJE3"
    assert all(OP18_IDENTIFIER.match(i) for i in (first, second, third))


def _migration(op_client: Any) -> ProjectMigration:
    migration = ProjectMigration.__new__(ProjectMigration)
    migration.op_client = op_client
    return migration


def test_project_identifier_uses_the_rule_the_instance_reports() -> None:
    op_client = MagicMock()
    op_client.uses_semantic_project_identifiers.return_value = True
    taken: set[str] = set()

    assert _migration(op_client)._project_identifier("ce", taken) == "CE"
    assert taken == {"CE"}


@pytest.mark.parametrize(
    "detection",
    [
        MagicMock(return_value=False),
        MagicMock(return_value=MagicMock()),  # a bare mock client is not a "yes"
        MagicMock(side_effect=RuntimeError("console down")),
    ],
)
def test_project_identifier_falls_back_to_the_legacy_rule(detection: MagicMock) -> None:
    op_client = MagicMock()
    op_client.uses_semantic_project_identifiers = detection

    assert _migration(op_client)._project_identifier("ES_QA", set()) == "es-qa"


# ── rule detection ──────────────────────────────────────────────────────────


def _setup_service(result: Any) -> tuple[OpenProjectProjectSetupService, MagicMock]:
    client = MagicMock()
    if isinstance(result, Exception):
        client.execute_json_query.side_effect = result
    else:
        client.execute_json_query.return_value = result
    return OpenProjectProjectSetupService(client), client


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"lower": ["invalid"], "upper": []}, True),
        ({"lower": [], "upper": []}, False),
        ({"lower": [], "upper": ["invalid"]}, False),
        ({"unexpected": True}, False),
        (RuntimeError("console down"), False),
    ],
)
def test_identifier_rule_detection(result: Any, expected: bool) -> None:
    service, client = _setup_service(result)

    assert service.uses_semantic_project_identifiers() is expected
    assert service.uses_semantic_project_identifiers() is expected
    assert client.execute_json_query.call_count == 1, "the answer is cached per client"


def test_identifier_rule_probe_saves_nothing() -> None:
    service, client = _setup_service({"lower": ["invalid"], "upper": []})
    service.uses_semantic_project_identifiers()
    script = client.execute_json_query.call_args.args[0]

    assert "Project.new" in script
    assert "valid?" in script
    assert "save" not in script
    assert "create" not in script.lower()


def test_reporting_project_identifier_is_translated_and_looked_up_case_insensitively() -> None:
    service, client = _setup_service({"lower": ["invalid"], "upper": []})
    client.execute_query_to_json_file.return_value = {"success": True, "id": 99, "created": True}

    service.ensure_reporting_project("j2o-migration-provenance", "J2O Migration Provenance")
    script = client.execute_query_to_json_file.call_args.args[0]

    assert "identifier = 'J2O_MIGRAT'" in script
    assert "LOWER(identifier) = LOWER(?)" in script


def test_provenance_restore_reads_the_translated_identifier() -> None:
    client = MagicMock()
    client.project_identifier_for.side_effect = lambda legacy: "J2O_MIGRAT"
    client.get_project_by_identifier.return_value = None

    OpenProjectProvenanceService(client).restore_entity_mappings("project")

    client.get_project_by_identifier.assert_called_once_with("J2O_MIGRAT")


# ── bulk_migrate_projects: mapping, matching and creation script ────────────


class _Mappings:
    def __init__(self) -> None:
        self.saved: dict[str, Any] = {}

    def set_mapping(self, name: str, value: Any) -> None:
        self.saved[name] = value

    def get_mapping(self, name: str) -> dict[str, Any]:
        return self.saved.get(name, {})


# Projects as they stood on the OpenProject 18 instance (ids 4-9 pre-created).
_OP_PROJECTS = [
    {"id": 4, "name": "Engineering Services", "identifier": "ES"},
    {"id": 5, "name": "Engineering Frontend", "identifier": "EF"},
    {"id": 6, "name": "ES QA", "identifier": "ESQA"},
    {"id": 7, "name": "ES Support", "identifier": "ESSUPPORT"},
    {"id": 8, "name": "ES UX", "identifier": "ESUX"},
    {"id": 9, "name": "User Experience", "identifier": "CE"},
]

_JIRA_PROJECTS = [
    {"key": "ES", "id": "10000", "name": "Engineering Services"},
    {"key": "EF", "id": "10001", "name": "engineering   frontend"},
    {"key": "ESQA", "id": "10002", "name": "Quality (renamed in Jira)"},  # identifier match only
    {"key": "ESSUPPORT", "id": "10003", "name": "ES Support"},
    {"key": "ESUX", "id": "10004", "name": "ES UX"},
    {"key": "CE", "id": "10005", "name": "User Experience "},  # trailing blank, as in Jira
    {"key": "UA", "id": "10006", "name": "User Analytics", "lead": "ua.lead"},
]


@pytest.fixture
def migration(monkeypatch: pytest.MonkeyPatch) -> tuple[ProjectMigration, MagicMock, _Mappings]:
    mappings = _Mappings()
    monkeypatch.setattr(cfg, "mappings", mappings, raising=False)
    monkeypatch.setattr(pm_mod.time, "sleep", lambda *_: None)

    op_client = MagicMock()
    op_client.uses_semantic_project_identifiers.return_value = True
    op_client.execute_query_to_json_file.return_value = {
        "id": 10,
        "name": "User Analytics",
        "identifier": "UA",
        "created_new": True,
    }

    m = ProjectMigration(MagicMock(), op_client)
    m.jira_projects = [dict(p) for p in _JIRA_PROJECTS]
    m.op_projects = [dict(p) for p in _OP_PROJECTS]
    m.account_mapping = {"_": {}}
    m.project_account_mapping = {"_": []}
    m.company_mapping = {"_": {}}
    m.project_filters = set()
    m.find_parent_company_for_project = MagicMock(return_value=None)
    m._get_existing_project_details = MagicMock(return_value=None)
    m._bulk_post_project_setup = MagicMock(return_value={})
    return m, op_client, mappings


def test_existing_projects_stay_mapped_when_another_is_created(
    migration: tuple[ProjectMigration, MagicMock, _Mappings],
) -> None:
    m, op_client, mappings = migration

    result = m.bulk_migrate_projects()

    assert result.success is True
    mapping = mappings.saved["project"]
    assert {k: v["openproject_id"] for k, v in mapping.items()} == {
        "ES": 4,
        "EF": 5,
        "ESQA": 6,
        "ESSUPPORT": 7,
        "ESUX": 8,
        "CE": 9,
        "UA": 10,
    }
    assert [k for k, v in mapping.items() if v["created_new"]] == ["UA"]

    setup = m._bulk_post_project_setup.call_args.args[0]
    assert sorted(op_id for op_id, _ in setup) == [4, 5, 6, 7, 8, 9, 10], "every project gets the post-setup"

    assert op_client.execute_query_to_json_file.call_count == 1, "only UA is created"


def test_creation_script_carries_only_the_created_projects_data(
    migration: tuple[ProjectMigration, MagicMock, _Mappings],
) -> None:
    m, op_client, mappings = migration
    m.jira_projects = list(reversed(m.jira_projects))  # UA first: the loop's last project is now ES

    m.bulk_migrate_projects()

    script = op_client.execute_query_to_json_file.call_args.args[0]
    assert "identifier: 'UA'" in script
    assert "LOWER(identifier) = LOWER(?)', 'UA'" in script
    assert "Jira Project Key" not in script, "Jira origin attributes belong to the post-setup"
    assert "custom_field_id:" not in script
    for other in ("10000", "'ES'", "'CE'"):
        assert other not in script, f"{other} belongs to another project"

    assert mappings.saved["project"]["UA"]["jira_lead"] == "ua.lead"


def test_nothing_to_create_still_maps_by_normalised_name_and_identifier(
    migration: tuple[ProjectMigration, MagicMock, _Mappings],
) -> None:
    m, op_client, mappings = migration
    m.jira_projects = [p for p in m.jira_projects if p["key"] != "UA"]

    m.bulk_migrate_projects()

    mapping = mappings.saved["project"]
    assert {k: v["openproject_id"] for k, v in mapping.items()} == {
        "ES": 4,
        "EF": 5,
        "ESQA": 6,
        "ESSUPPORT": 7,
        "ESUX": 8,
        "CE": 9,
    }
    assert not any(v.get("failed") for v in mapping.values())
    op_client.execute_query_to_json_file.assert_not_called()


@pytest.mark.parametrize("create_another", [True, False], ids=["with-creation", "nothing-to-create"])
def test_name_match_ignores_case_and_stray_whitespace(
    migration: tuple[ProjectMigration, MagicMock, _Mappings],
    create_another: bool,
) -> None:
    """Only the name can match here: the Jira key differs from the OpenProject identifier."""
    m, op_client, mappings = migration
    m.jira_projects = [{"key": "UXP", "id": "10005", "name": "  user   EXPERIENCE "}]
    if create_another:
        m.jira_projects.append({"key": "UA", "id": "10006", "name": "User Analytics"})

    m.bulk_migrate_projects()

    assert mappings.saved["project"]["UXP"]["openproject_id"] == 9
    created = [c.args[0] for c in op_client.execute_query_to_json_file.call_args_list]
    assert not any("'UXP'" in s for s in created), "a pre-created project must not be created again"


def test_post_setup_writes_each_projects_own_jira_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(cfg.jira_config, "url", "https://jira.example.test")
    m = ProjectMigration(MagicMock(), MagicMock())
    m._lookup_op_user_id = MagicMock(return_value=None)

    m._bulk_post_project_setup(
        [
            (9, {"key": "CE", "id": "10005"}),
            (10, {"jira_key": "UA", "jira_id": "10006"}),  # shape of the creation payload
        ],
    )

    rows = m.op_client.bulk_upsert_project_attributes.call_args.args[0]
    origin = {
        (r["project_id"], r["name"]): r["value"]
        for r in rows
        if r["name"] in {pm_mod.JIRA_PROJECT_KEY_CF_NAME, pm_mod.JIRA_PROJECT_ID_CF_NAME, pm_mod.JIRA_BASE_URL_CF_NAME}
    }
    assert origin == {
        (9, "Jira Project Key"): "CE",
        (9, "Jira Project ID"): "10005",
        (9, "Jira Base URL"): "https://jira.example.test",
        (10, "Jira Project Key"): "UA",
        (10, "Jira Project ID"): "10006",
        (10, "Jira Base URL"): "https://jira.example.test",
    }


# ── Ruby: syntax and the ProjectType path ───────────────────────────────────


def _run_ruby(program: str) -> str:
    assert RUBY is not None
    proc = subprocess.run([RUBY, "-e", program], capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@needs_ruby
def test_creation_script_is_valid_ruby(migration: tuple[ProjectMigration, MagicMock, _Mappings]) -> None:
    m, op_client, _ = migration
    m.bulk_migrate_projects()
    script = op_client.execute_query_to_json_file.call_args.args[0]

    proc = subprocess.run([RUBY, "-c", "-e", script], capture_output=True, text=True, timeout=30, check=False)  # type: ignore[list-item]
    assert proc.returncode == 0, proc.stderr


@needs_ruby
def test_provenance_type_script_is_valid_ruby() -> None:
    client = MagicMock()
    client.execute_json_query.return_value = {"id": 1}
    OpenProjectProvenanceService(client).ensure_provenance_types(4)
    script = client.execute_json_query.call_args.args[0]

    assert "project.types <<" not in script.split("if project.respond_to?(:types)")[0]
    proc = subprocess.run([RUBY, "-c", "-e", script], capture_output=True, text=True, timeout=30, check=False)  # type: ignore[list-item]
    assert proc.returncode == 0, proc.stderr


_OP18_FAKES = r"""
class Variant
  attr_reader :id
  def initialize(id, default, in_new)
    @id, @default, @in_new = id, default, in_new
  end
  def enabled_in_new_projects? = @in_new
end

class WpType
  attr_reader :id, :variants
  def initialize(id, variants) = (@id, @variants = id, variants)
  def default_variant = @variants.first
end

class ProjectType
  ROWS = []
  Row = Struct.new(:project_id, :type_id, :variant_id)
  def self.find_or_create_by!(project_id:, type_id:)
    row = ROWS.find { |r| r.project_id == project_id && r.type_id == type_id }
    return row if row
    row = Row.new(project_id, type_id, nil)
    yield row
    raise 'variant_id is NOT NULL' if row.variant_id.nil?
    ROWS << row
    row
  end
end

Op18Project = Struct.new(:id)
"""


@needs_ruby
def test_type_is_enabled_through_project_type_on_op18() -> None:
    program = (
        _OP18_FAKES
        + r"""
project = Op18Project.new(4)
plain = WpType.new(1, [Variant.new(11, true, false)])
named = WpType.new(2, [Variant.new(21, true, false), Variant.new(22, false, true)])
[plain, named, plain].each do |wp_type|
"""
        + ruby_enable_type_in_project("project", "wp_type")
        + r"""
end
puts ProjectType::ROWS.map(&:to_a).inspect
"""
    )
    rows = _run_ruby(program)

    assert rows == "[[4, 1, 11], [4, 2, 22]]", (
        "the variant new projects get wins, else the base one; a second call adds nothing"
    )


@needs_ruby
def test_legacy_project_types_path_still_used_when_available() -> None:
    program = (
        r"""
class LegacyProject
  attr_reader :types
  def initialize = @types = []
end
project = LegacyProject.new
wp_type = :bug
2.times do
"""
        + ruby_enable_type_in_project("project", "wp_type")
        + r"""
end
puts project.types.inspect
puts defined?(ProjectType).inspect
"""
    )
    types, project_type = _run_ruby(program).splitlines()

    assert types == "[:bug]"
    assert project_type == "nil"
