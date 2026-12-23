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

Run of 2026-12-23 (``Respuestas/probe_op18_c.json``): the link failed on the
Epic and User story forms, the only ones with an embedded table, because
OpenProject 18.0.3's ``FormConfiguration#custom_field_ids=`` rebuilds a query
group as an attribute group holding a ``Query``. The link now saves the groups
through ``attribute_groups=`` with the query group wrapped as ``[query]``.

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

# OpenProject 18.0.3 form groups, as far as the link touches them.
class Query
  attr_reader :id
  def initialize(id) = @id = id
  def [](_attr) = nil                       # ActiveRecord#[] with an unknown attribute
end

module Type
  class AttributeGroup
    attr_reader :key, :attributes, :display_name
    attr_accessor :record_id
    def initialize(key, attributes, display_name = nil) = (@key, @attributes, @display_name = key, attributes, display_name)
  end

  class QueryGroup
    attr_reader :key, :attributes, :display_name
    attr_accessor :record_id
    alias query attributes                  # as in app/models/type/query_group.rb
    def initialize(key, query, display_name = nil) = (@key, @attributes, @display_name = key, query, display_name)
  end
end

class Form
  attr_reader :id, :saves
  def initialize(id, groups)
    @id = id
    @groups = groups
    @saves = 0
  end

  def attribute_groups = @staged || @groups

  # Type::AttributeGroups#to_attribute_group_class / #group_from_tuple
  def attribute_groups=(tuples)
    @staged = tuples.map do |key, attributes, display_name, record_id|
      first = attributes[0]
      group = first.is_a?(Query) ? Type::QueryGroup.new(key, first, display_name) : Type::AttributeGroup.new(key, attributes, display_name)
      group.tap { _1.record_id = record_id }
    end
  end

  # before_save -> AttributeGroupRows#signature_of
  def save!
    return unless @staged
    @staged.each { |g| g.attributes.map(&:to_s) unless g.is_a?(Type::QueryGroup) }
    @groups = @staged
    @staged = nil
    @saves += 1
  end

  # OpenProject 18.0.3 CustomFieldPlacement: a query group goes over as [key, query].
  def custom_field_ids=(ids)
    self.attribute_groups = @groups.map { |g| [g.key, g.attributes, g.display_name, g.record_id] }
    save!
  end

  def custom_fields
    ids = @groups.reject { _1.is_a?(Type::QueryGroup) }.flat_map(&:attributes).filter_map { _1.to_s[/\Acustom_field_(\d+)\z/, 1]&.to_i }
    Chain.new(ids)
  end

  def layout = @groups.map { |g| [g.class.name.split('::').last, g.key, g.is_a?(Type::QueryGroup) ? "query##{g.query.id}" : g.attributes, g.record_id] }
end

class FormList
  def initialize(forms) = @forms = forms
  def find_each(&blk) = @forms.each(&blk)
end

class FormConfiguration
  def attribute_groups=(_value); end
  def self.where(id:) = FormList.new($forms.select { |f| id.include?(f.id) })
end

class TypeVariant
  def self.where(*) = Chain.new($variant_form_ids)
end

AG = Type::AttributeGroup
def task_form(id, other) = Form.new(id, [AG.new(:people, ['assignee']).tap { _1.record_id = id * 10 }, AG.new(:other, other).tap { _1.record_id = id * 10 + 1 }])
def epic_form(id)
  Form.new(id, [Type::QueryGroup.new('User stories and bugs', Query.new(1)).tap { _1.record_id = 6 },
                AG.new(:people, ['assignee']).tap { _1.record_id = 7 },
                AG.new(:other, ['position']).tap { _1.record_id = 10 }])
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
def test_form_configuration_link_adds_to_other_group_and_is_idempotent() -> None:
    program = (
        _FAKES
        + r"""
$forms = [task_form(1, ['position', 'custom_field_50']), task_form(2, ['position']), task_form(9, ['custom_field_7']),
          Form.new(3, [AG.new(:people, ['assignee'])]), task_form(8, [])]
$variant_form_ids = [1, 2, 9, 3]       # form 8 ("Default form") is used by no variant
cf = Struct.new(:id, :type).new(7, 'WorkPackageCustomField')
2.times do
"""
        + svc_mod._RUBY_LINK_WP_CF_TO_ALL_TYPES
        + r"""
  puts j2o_type_link.inspect
end
$forms.each { |f| puts [f.id, f.layout, f.saves].inspect }
"""
    )
    first, second, *forms = _run_ruby(program).splitlines()

    assert '"mode" => "form_configuration"' in first
    assert '"changed" => 3' in first, "forms 1, 2 and 3 gain the field; form 9 already had it"
    assert '"errors" => []' in first
    assert '"changed" => 0' in second, "second run must change nothing"
    assert forms == [
        '[1, [["AttributeGroup", :people, ["assignee"], 10], ["AttributeGroup", :other, ["position", "custom_field_50", "custom_field_7"], 11]], 1]',
        '[2, [["AttributeGroup", :people, ["assignee"], 20], ["AttributeGroup", :other, ["position", "custom_field_7"], 21]], 1]',
        '[9, [["AttributeGroup", :people, ["assignee"], 90], ["AttributeGroup", :other, ["custom_field_7"], 91]], 0]',
        '[3, [["AttributeGroup", :people, ["assignee"], nil], ["AttributeGroup", :other, ["custom_field_7"], nil]], 1]',
        '[8, [["AttributeGroup", :people, ["assignee"], 80], ["AttributeGroup", :other, [], 81]], 0]',
    ], "appended to 'Other' (created when missing); existing fields kept; unused forms untouched"


@needs_ruby
def test_form_with_embedded_table_gets_the_field_and_keeps_its_table() -> None:
    """Epic / User story forms on 18.0.3: the run of 2026-12-23 failed on them."""
    program = (
        _FAKES
        + r"""
$forms = [epic_form(5)]
$variant_form_ids = [5]
cf = Struct.new(:id, :type).new(1, 'WorkPackageCustomField')
"""
        + svc_mod._RUBY_LINK_WP_CF_TO_ALL_TYPES
        + r"""
puts j2o_type_link.inspect
puts $forms.first.layout.inspect
puts $forms.first.custom_fields.pluck.inspect
"""
    )
    link, layout, cf_ids = _run_ruby(program).splitlines()

    assert '"changed" => 1' in link
    assert '"errors" => []' in link
    assert layout == (
        '[["QueryGroup", "User stories and bugs", "query#1", 6], '
        '["AttributeGroup", :people, ["assignee"], 7], '
        '["AttributeGroup", :other, ["position", "custom_field_1"], 10]]'
    ), "the embedded table stays a query group with the same Query and row"
    assert cf_ids == "[1]"


@needs_ruby
def test_fake_reproduces_the_op_18_0_3_setter_bug() -> None:
    """Guards the fake itself: OpenProject's own ``custom_field_ids=`` fails on an embedded table."""
    program = (
        _FAKES
        + r"""
begin
  epic_form(5).custom_field_ids = [1]
  puts 'no error'
rescue NoMethodError => e
  puts e.message
end
"""
    )
    assert "undefined method 'map'" in _run_ruby(program)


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
