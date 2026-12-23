"""Ruby fragments for enabling a work package type in a project, across OpenProject versions.

OpenProject 18 removed ``Project#types`` (the ``projects_types`` join).
A project now uses a type through a ``ProjectType`` row
(``project_id``, ``type_id``, ``variant_id``, all NOT NULL) naming the
``TypeVariant`` it applies. ``TypeVariant`` warns that inserting through its
own association leaves ``type_id`` NULL, so the row is created with all three
columns explicitly.

The branch is chosen by capability (``respond_to?(:types)``), not by version
number, so the same script keeps working on OpenProject < 18.
"""

from __future__ import annotations


def ruby_enable_type_in_project(project_var: str, type_var: str) -> str:
    """Ruby statement enabling ``type_var`` in ``project_var`` (both Ruby locals). Idempotent."""
    return f"""
if {project_var}.respond_to?(:types)
  {project_var}.types << {type_var} unless {project_var}.types.include?({type_var})
elsif defined?(::ProjectType)
  ::ProjectType.find_or_create_by!(project_id: {project_var}.id, type_id: {type_var}.id) do |j2o_pt|
    j2o_variant = {type_var}.variants.detect(&:enabled_in_new_projects?) || {type_var}.default_variant
    j2o_pt.variant_id = j2o_variant.id
  end
else
  raise 'no known way to enable a work package type in a project'
end
"""
