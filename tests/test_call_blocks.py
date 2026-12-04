import pytest

from jinja2 import Environment
from jinja2 import UndefinedError


@pytest.fixture
def env_auto():
    return Environment(autoescape=True)


@pytest.fixture
def env_plain():
    return Environment(autoescape=False)


class TestNestedCallBlocks:
    def test_two_layers_forward_list_items(self, env_auto, env_plain):
        source = (
            "{% macro outer(rows, tag='outer') %}<{{ tag }}>"
            "{% for row in rows %}{{ caller(row) }}{% endfor %}"
            "</{{ tag }}>{% endmacro %}"
            "{% macro inner(tag='inner') %}<{{ tag }}>"
            "{{ caller() }}</{{ tag }}>{% endmacro %}"
            "{% call(row) outer(rows, tag='list') %}"
            "[{{ row }}:{% call inner() %}{{ row }}{% endcall %}]"
            "{% endcall %}"
        )
        assert env_plain.from_string(source).render(rows=["a", "<b>", "c"]) == (
            "<list>[a:<inner>a</inner>][<b>:<inner><b></inner>]"
            "[c:<inner>c</inner>]</list>"
        )
        assert env_auto.from_string(source).render(rows=["a", "<b>", "c"]) == (
            "<list>[a:<inner>a</inner>][&lt;b&gt;:<inner>&lt;b&gt;</inner>]"
            "[c:<inner>c</inner>]</list>"
        )

    def test_outer_item_still_visible_in_inner_block(self, env_auto):
        source = (
            "{% macro outer(rows) %}<o>{% for row in rows %}"
            "{{ caller(row) }}{% endfor %}</o>{% endmacro %}"
            "{% macro inner() %}<i>{{ caller() }}</i>{% endmacro %}"
            "{% set title = '<top>' %}"
            "{% call(row) outer(rows) %}[{{ row }}:"
            "{% call inner() %}{{ row }}-{{ title }}{% endcall %}]{% endcall %}"
        )
        assert env_auto.from_string(source).render(rows=["A", "B"]) == (
            "<o>[A:<i>A-&lt;top&gt;</i>][B:<i>B-&lt;top&gt;</i>]</o>"
        )

    def test_nested_same_parameter_name_shadows_outer(self, env_plain):
        source = (
            "{% set item = 'top' %}"
            "{% macro lister(rows) %}<list>{% for item in rows %}"
            "{{ caller(item) }}{% endfor %}</list>{% endmacro %}"
            "{% call(item) lister(rows) %}[{{ item }}:"
            "{% call(item) lister([item]) %}{{ item }}{% endcall %}]"
            "{% endcall %}|{{ item }}"
        )
        assert env_plain.from_string(source).render(rows=["a", "b"]) == (
            "<list>[a:<list>a</list>][b:<list>b</list>]</list>|top"
        )

    def test_explicit_arguments_beat_defaults_at_both_layers(self, env_plain):
        source = (
            "{% macro outer(rows, tag='macro-default') %}<{{ tag }}>"
            "{% for row in rows %}{{ caller(row) }}{% endfor %}"
            "</{{ tag }}>{% endmacro %}"
            "{% call(row, label='call-default') outer(rows, tag='explicit') %}"
            "[{{ label }}:{{ row }}]{% endcall %}"
        )
        assert env_plain.from_string(source).render(rows=["a", "b"]) == (
            "<explicit>[call-default:a][call-default:b]</explicit>"
        )


class TestCallArguments:
    def test_parameters_bound_positionally_then_by_keyword(self, env_plain):
        source = (
            "{% macro m() %}<m>{{ caller(a=1, b=2) }}</m>{% endmacro %}"
            "{% call(b, a) m() %}[{{ a }}|{{ b }}]{% endcall %}"
        )
        assert env_plain.from_string(source).render() == "<m>[1|2]</m>"

    def test_call_block_default_resolved_at_call_site(self, env_auto, env_plain):
        source = (
            "{% set dv = '<default>' %}"
            "{% macro m() %}<m>{{ caller(1) }}</m>{% endmacro %}"
            "{% call(v, w=dv) m() %}[{{ v }}|{{ w }}]{% endcall %}"
        )
        assert env_plain.from_string(source).render() == "<m>[1|<default>]</m>"
        assert env_auto.from_string(source).render() == "<m>[1|&lt;default&gt;]</m>"

    def test_block_parameter_overrides_template_variable(self, env_plain):
        source = (
            "{% set item = 'top' %}"
            "{% macro lister(rows) %}<list>{% for item in rows %}"
            "{{ caller(item) }}{% endfor %}</list>{% endmacro %}"
            "{% call(item) lister(rows) %}[{{ item }}]{% endcall %}|{{ item }}"
        )
        assert env_plain.from_string(source).render(rows=["x", "y"]) == (
            "<list>[x][y]</list>|top"
        )

    def test_call_does_not_modify_template_variable(self, env_plain):
        source = (
            "{% set x = 1 %}"
            "{% macro m() %}<m>{{ caller() }}</m>{% endmacro %}"
            "{% call m() %}{% set x = 2 %}{{ x }}{% endcall %}|{{ x }}"
        )
        assert env_plain.from_string(source).render() == "<m>2</m>|1"

    def test_macro_explicit_argument_beats_default_with_and_without_call(
        self, env_plain
    ):
        source = (
            "{% macro m(tag='default', caller=none) %}<{{ tag }}>"
            "{% if caller %}{{ caller() }}{% endif %}</{{ tag }}>{% endmacro %}"
            "{{ m() }}{{ m('x') }}{% call m('y') %}body{% endcall %}"
        )
        assert env_plain.from_string(source).render() == (
            "<default></default><x></x><y>body</y>"
        )


class TestWithoutCaller:
    def test_caller_undefined_when_called_directly(self, env_plain):
        source = (
            "{% macro m() %}[{{ caller is defined }}"
            "|{{ caller is not defined }}]{% endmacro %}{{ m() }}"
        )
        assert env_plain.from_string(source).render() == "[False|True]"

    def test_invoking_caller_without_call_raises(self, env_plain):
        source = "{% macro m() %}{{ caller() }}{% endmacro %}{{ m() }}"
        with pytest.raises(UndefinedError, match="No caller defined"):
            env_plain.from_string(source).render()

    def test_macro_without_caller_rejects_call_block(self, env_plain):
        source = "{% macro m() %}<m>{% endmacro %}{% call m() %}body{% endcall %}"
        with pytest.raises(TypeError, match="two values for the special caller"):
            env_plain.from_string(source).render()

    def test_explicit_caller_default_allows_plain_call(self, env_plain):
        source = (
            "{% macro m(tag='t', caller=none) %}<{{ tag }}>"
            "{{ caller is none }}</{{ tag }}>{% endmacro %}"
            "{{ m() }}{% call m() %}aha{% endcall %}"
        )
        assert env_plain.from_string(source).render() == "<t>True</t><t>False</t>"


class TestAutoescape:
    def test_nested_caller_output_escaped_only_once(self, env_auto, env_plain):
        source = (
            "{% macro outer() %}<o>{{ caller() }}</o>{% endmacro %}"
            "{% macro inner() %}<i>{{ caller() }}</i>{% endmacro %}"
            "{% set v = '<v>' %}"
            "{% call outer() %}{% call inner() %}{{ v }}{% endcall %}"
            "{% endcall %}"
        )
        assert env_auto.from_string(source).render() == "<o><i>&lt;v&gt;</i></o>"
        assert env_plain.from_string(source).render() == "<o><i><v></i></o>"

    def test_safe_argument_not_escaped(self, env_auto):
        source = (
            "{% macro m() %}<m>{{ caller('<frag>'|safe) }}</m>{% endmacro %}"
            "{% call(f) m() %}<i>{{ f }}</i>{% endcall %}"
        )
        assert env_auto.from_string(source).render() == "<m><i><frag></i></m>"

    def test_argument_escaped_at_caller_boundary(self, env_auto, env_plain):
        source = (
            "{% macro m() %}<m>{{ caller('<frag>') }}</m>{% endmacro %}"
            "{% call(f) m() %}<i>{{ f }}</i>{% endcall %}"
        )
        assert env_auto.from_string(source).render() == "<m><i>&lt;frag&gt;</i></m>"
        assert env_plain.from_string(source).render() == "<m><i><frag></i></m>"

    def test_call_block_body_escaped_once(self, env_auto, env_plain):
        source = (
            "{% macro w() %}[{{ caller() }}]{% endmacro %}"
            "{% call w() %}<b>{{ '<x>' }}</b>{% endcall %}"
        )
        assert env_auto.from_string(source).render() == "[<b>&lt;x&gt;</b>]"
        assert env_plain.from_string(source).render() == "[<b><x></b>]"
