"""``ensure_custom_field`` against the OpenProject 18 model changes.

Run of 2026-12-22 against OpenProject 18.0.3 (see ``Respuestas/probe_op18*.json``):

* The 4 ``UserCustomField`` provenance fields were never created. OP 18
  validates ``custom_field_section_id`` presence on sectionable CF types
  ("Section can't be blank"); ``cf.save`` failed silently and Python only
  logged "Failed ensuring UserCustomField".
* All 8 ``WorkPackageCustomField`` ensures died with
  ``NoMethodError: undefined method 'type_ids'``: OP 18 dropped the
  ``custom_fields_types`` table. A WP CF is now enabled for a type by being
  an active attribute of the ``FormConfiguration`` its ``TypeVariant`` uses.

The Ruby fragments are exercised with a real ``ruby`` against minimal fakes
of those models (skipped when ``ruby`` is not installed).
"""

from __future__ import annotations

import shutil
import subprocess
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.infrastructure.openproject import openproject_custom_field_service as svc_mod
from src.infrastructure.openproject.openproject_custom_field_service import OpenProjectCustomFieldService

pytestmark = pytest.mark.unit

RUBY = shutil.which("ruby")
needs_ruby = pytest.mark.skipif(RUBY is None, reason="ruby interpreter not available")


def _service(result: Any) -> tuple[OpenProjectCustomFieldService, MagicMock]:
    client = MagicMock()
    client.execute_json_query.return_value = result
    return OpenProjectCustomFieldService(client), client


# ── Python side ─────────────────────────────────────────────────────────────


def test_failure_reports_the_rails_validation_message() -> None:
    service, _ = _service({"error": "Section can't be blank."})

    with pytest.raises(svc_mod.QueryExecutionError, match="Section can't be blank"):
        service.ensure_custom_field("J2O User ID", cf_type="UserCustomField")


def test_success_returns_the_record_without_link_details() -> None:
    service, client = _service(
        {
            "id": 3,
            "name": "J2O Origin Key",
            "field_format": "string",
            "type": "WorkPackageCustomField",
            "type_link": {"mode": "form_configuration", "changed": 8, "errors": []},
        },
    )

    result = service.ensure_custom_field("J2O Origin Key")

    assert result == {"id": 3, "name": "J2O Origin Key", "field_format": "string", "type": "WorkPackageCustomField"}
    client.logger.error.assert_not_called()


def test_type_link_failure_is_logged_as_error() -> None:
    service, client = _service(
        {"id": 3, "name": "J2O Origin Key", "type_link": {"mode": None, "changed": 0, "errors": ["boom"]}},
    )

    service.ensure_custom_field("J2O Origin Key")

    client.logger.error.assert_called_once()
    assert "boom" in client.logger.error.call_args.args[-1]


def test_script_no_longer_calls_type_ids_unguarded() -> None:
    service, client = _service({"id": 1})
    service.ensure_custom_field("J2O Origin System")
    ruby = client.execute_json_query.call_args.args[0]

    guard = ruby.index("if cf.respond_to?(:type_ids)")
    assert ruby.index("cf.type_ids") > guard, "cf.type_ids must only be reached behind the respond_to? guard"


# ── Ruby side, with fakes ───────────────────────────────────────────────────

_FAKES = r"""
class String
  def safe_constantize = (Object.const_defined?(self) ? Object.const_get(self) : nil)
end

class Chain
  def initialize(values) = @values = values
  def not(*) = self
  def distinct = self
  def pluck(*) = @values
end

class Form
  attr_reader :id, :ids, :assignments
  def initialize(id, ids)
    @id = id
    @ids = ids
    @assignments = 0
  end
  def custom_fields = Chain.new(@ids)
  def custom_field_ids=(value)
    @ids = value
    @assignments += 1
  end
  def changed_for_autosave? = false
end

class FormList
  def initialize(forms) = @forms = forms
  def find_each(&blk) = @forms.each(&blk)
end

class FormConfiguration
  def custom_field_ids=(_value); end
  def self.where(id:) = FormList.new($forms.select { |f| id.include?(f.id) })
end

class TypeVariant
  def self.where(*) = Chain.new($variant_form_ids)
end
"""


def _run_ruby(program: str) -> str:
    assert RUBY is not None
    proc = subprocess.run([RUBY, "-e", program], capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


@needs_ruby
@pytest.mark.parametrize("cf_type", ["WorkPackageCustomField", "UserCustomField", "ProjectCustomField"])
def test_generated_script_is_valid_ruby(cf_type: str) -> None:
    service, client = _service({"id": 1})
    service.ensure_custom_field("J2O Origin 'System'", cf_type=cf_type, searchable=True)
    ruby = client.execute_json_query.call_args.args[0]

    proc = subprocess.run([RUBY, "-c", "-e", ruby], capture_output=True, text=True, timeout=30, check=False)  # type: ignore[list-item]
    assert proc.returncode == 0, proc.stderr


@needs_ruby
def test_form_configuration_link_adds_to_existing_fields_and_is_idempotent() -> None:
    program = (
        _FAKES
        + r"""
$forms = [Form.new(1, [50]), Form.new(2, []), Form.new(9, [7]), Form.new(8, [])]
$variant_form_ids = [1, 2, 9]          # form 8 ("Default form") is used by no variant
cf = Struct.new(:id, :type).new(7, 'WorkPackageCustomField')
2.times do
"""
        + svc_mod._RUBY_LINK_WP_CF_TO_ALL_TYPES
        + r"""
  puts j2o_type_link.inspect
end
puts $forms.map { |f| [f.id, f.ids, f.assignments] }.inspect
"""
    )
    first, second, forms = _run_ruby(program).splitlines()

    assert '"mode" => "form_configuration"' in first
    assert '"changed" => 2' in first, "forms 1 and 2 gain the field; form 9 already had it"
    assert '"changed" => 0' in second, "second run must change nothing"
    assert forms == "[[1, [50, 7], 1], [2, [7], 1], [9, [7], 0], [8, [], 0]]", (
        "fields already on a form are kept, unused forms are untouched"
    )


@needs_ruby
def test_legacy_type_ids_path_still_used_when_available() -> None:
    program = (
        r"""
class Type; def self.all = self; def self.pluck(*) = [1, 2, 3]; end
class LegacyCf
  attr_accessor :type_ids
  def initialize = @type_ids = []
  def save! = true
end
cf = LegacyCf.new
"""
        + svc_mod._RUBY_LINK_WP_CF_TO_ALL_TYPES
        + "\nputs j2o_type_link.inspect\nputs cf.type_ids.inspect\n"
    )
    link, ids = _run_ruby(program).splitlines()

    assert '"mode" => "type_ids"' in link
    assert ids == "[1, 2, 3]"


@needs_ruby
@pytest.mark.parametrize(
    ("cf_type", "existing_sections", "expected"),
    [
        ("UserCustomField", "[2, 5]", "2"),  # the instance's own section, first by position
        ("UserCustomField", "[]", "99"),  # none yet: create one
        ("TimeEntryCustomField", "[2]", "nil"),  # not sectionable: untouched
    ],
)
def test_section_assignment(cf_type: str, existing_sections: str, expected: str) -> None:
    program = (
        _FAKES
        + f"""
Section = Struct.new(:id)
class UserCustomFieldSection
  def self.reorder(*) = Chain.new({existing_sections}).then {{ |c| Struct.new(:first).new(c.pluck.first&.then {{ |i| Section.new(i) }}) }}
  def self.create!(name:) = Section.new(99)
end
cf = Struct.new(:type, :custom_field_section_id).new('{cf_type}', nil)
j2o_section_error = nil
"""
        + svc_mod._RUBY_ASSIGN_SECTION
        + "\nputs cf.custom_field_section_id.inspect\nputs j2o_section_error.inspect\n"
    )
    section_id, error = _run_ruby(program).splitlines()

    assert section_id == expected
    assert error == "nil"
