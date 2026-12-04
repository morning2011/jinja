"""Guards for whitespace control, token positions and diagnostic lines.

Whitespace handling in Jinja touches the line counter at every stage:

* newline normalization treats ``\\n``, ``\\r\\n`` and ``\\r`` as one line
  break while lexing, then data tokens are emitted with
  :attr:`Environment.newline_sequence`;
* the left/right minus markers (``{%-`` / ``-%}``), the ``-``/``+`` marker
  attached to a :attr:`Environment.line_statement_prefix` line and the
  controls around ``{% raw %}`` remove whitespace *and* account for the
  removed line breaks so token ``lineno`` values stay aligned;
* :class:`~jinja2.exceptions.TemplateSyntaxError` line numbers are taken
  from that same counter.

The tests below lock the combination requested for task 144: line
statement prefixes, left/right minus signs, raw blocks, CRLF/CR/mixed
line endings and ``keep_trailing_newline`` must keep rendered whitespace
and the location of diagnostics in agreement.
"""

import re
import traceback

import pytest

from jinja2 import Environment
from jinja2 import TemplateSyntaxError
from jinja2.loaders import FileSystemLoader

#: Newline styles exercised. ``mixed`` cycles through all three.
ENDINGS = ("lf", "crlf", "cr", "mixed")
END_SEQUENCES = {"lf": "\n", "crlf": "\r\n", "cr": "\r"}
LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")

#: Whitespace-control modes applied to every tag of a generated family.
STRIP_MODES = ("none", "left", "right", "both")

#: 1-based line of the deliberately invalid tag in every family layout.
BAD_LINE = 7
BAD_MARKER = "zz_bad_marker_144"
BAD_PREFIX_MARKER = "zz_bad_line_144"


def physical_lines(source: str) -> list[str]:
    """Split *source* on every newline style the lexer recognizes."""
    return LINE_BREAK_RE.split(source)


def join_lines(lines: list[str], ending: str, *, trailing: bool = True) -> str:
    """Join logical lines with the requested newline style.

    ``mixed`` cycles through CRLF, LF and CR so that a single template
    contains every line ending Jinja supports.
    """
    if ending == "mixed":
        separators = ("\r\n", "\n", "\r")
        return "".join(
            line
            + (
                separators[index % len(separators)]
                if index < len(lines) - 1 or trailing
                else ""
            )
            for index, line in enumerate(lines)
        )

    separator = END_SEQUENCES[ending]
    return separator.join(lines) + (separator if trailing else "")


def make_tag(body: str, strip: str = "none") -> str:
    """Build a block tag with the requested left/right minus controls."""
    left = "-" if strip in {"left", "both"} else ""
    right = "-" if strip in {"right", "both"} else ""
    return f"{{%{left} {body} {right}%}}"


def block_family_source(ending: str, strip: str, with_raw: bool) -> str:
    """Nine-line family with the bad tag on physical line ``BAD_LINE``."""
    if with_raw:
        line4 = make_tag("raw", strip)
        line5 = "raw {{ item }}"
        line6 = make_tag("endraw", strip)
    else:
        line4 = make_tag("if True", strip)
        line5 = "body {{ item }}"
        line6 = make_tag("endif", strip)

    lines = [
        "title",  # 1
        make_tag("for item in items", strip),  # 2
        "  value={{ item }}",  # 3
        line4,  # 4
        line5,  # 5
        line6,  # 6
        make_tag(BAD_MARKER, strip),  # 7: diagnostic
        make_tag("endfor", strip),  # 8
        "footer",  # 9
    ]
    return join_lines(lines, ending)


def prefix_family_source(ending: str, prefix_control: str, tag_strip: str) -> str:
    """Nine-line family using a ``#`` line statement prefix.

    ``prefix_control`` is ``"plain"`` (``#``) or ``"left"`` (``#-``, the
    minus attached to the prefix strips whitespace before the line).
    Ordinary tags (including the raw block) use *tag_strip*.
    """
    mark = "#-" if prefix_control == "left" else "#"
    lines = [
        "title",  # 1
        f"{mark} for item in items",  # 2
        "  value={{ item }}",  # 3
        make_tag("raw", tag_strip),  # 4
        "raw {{ item }}",  # 5
        make_tag("endraw", tag_strip),  # 6
        f"{mark} {BAD_PREFIX_MARKER}",  # 7: diagnostic
        f"{mark} endfor",  # 8
        "footer",  # 9
    ]
    return join_lines(lines, ending)


def assert_error_at_line(
    env: Environment, source: str, expected_line: int, marker: str
) -> TemplateSyntaxError:
    """Parse *source* and assert the syntax error localizes to the marker.

    The check covers both ``error.lineno`` and the source line that the
    diagnostic would display, so CRLF/CR/mixed endings and whitespace
    stripping cannot desynchronize the two.
    """
    with pytest.raises(TemplateSyntaxError) as exc_info:
        env.from_string(source)

    error = exc_info.value
    assert error.lineno == expected_line
    # Environment.compile attaches the original source while translating
    # the exception for the traceback.
    assert error.source == source
    assert marker in physical_lines(source)[error.lineno - 1]
    assert marker in error.source.splitlines()[error.lineno - 1]
    return error


class TestRenderedWhitespace:
    """Exact output whitespace for the combined feature set."""

    @pytest.mark.parametrize("ending", ENDINGS)
    @pytest.mark.parametrize("keep_trailing_newline", [False, True])
    def test_line_prefix_loop_newlines(
        self, ending: str, keep_trailing_newline: bool
    ) -> None:
        source = join_lines(["# for x in [1, 2]", "item={{ x }}", "# endfor"], ending)
        env = Environment(
            line_statement_prefix="#",
            keep_trailing_newline=keep_trailing_newline,
        )
        # The newline terminating a line statement is consumed with the
        # statement; the body line's newline survives in the output and is
        # normalized to the default "\n" regardless of the source ending.
        assert env.from_string(source).render() == "item=1\nitem=2\n"

    @pytest.mark.parametrize("ending", ENDINGS)
    def test_indented_line_prefix_consumes_statement_indentation(
        self, ending: str
    ) -> None:
        source = join_lines(
            ["  # for x in [1, 2]", "  item={{ x }}", "  # endfor"], ending
        )
        env = Environment(line_statement_prefix="#")
        # Indentation before the prefix belongs to the statement tag and
        # is removed; indentation of the ordinary body line is preserved.
        assert env.from_string(source).render() == "  item=1\n  item=2\n"

    @pytest.mark.parametrize("ending", ENDINGS)
    def test_line_prefix_left_minus_strips_preceding_newline(self, ending: str) -> None:
        source = join_lines(
            [
                "before",
                "# for x in [1, 2]",
                "item={{ x }}",
                "#- endfor",
                "after",
            ],
            ending,
        )
        env = Environment(line_statement_prefix="#")
        # "#-" strips the newline ending the loop body line, so the two
        # rendered iterations and the surrounding text join directly.
        assert env.from_string(source).render() == "before\nitem=1item=2after"

    @pytest.mark.parametrize("ending", ENDINGS)
    def test_line_prefix_plus_preserves_preceding_newline(self, ending: str) -> None:
        source = join_lines(
            [
                "before",
                "# for x in [1, 2]",
                "item={{ x }}",
                "#+ endfor",
                "after",
            ],
            ending,
        )
        env = Environment(line_statement_prefix="#")
        # "+" is the preserve marker and acts as a no-op for stripping.
        assert env.from_string(source).render() == ("before\nitem=1\nitem=2\nafter")

    @pytest.mark.parametrize("ending", ENDINGS)
    @pytest.mark.parametrize(
        ("strip", "expected"),
        [
            (
                "none",
                "title\n\n  value=1\n\nraw {{ item }}\n\n1\n\nfooter",
            ),
            ("left", "title\n  value=1\nraw {{ item }}\n1\nfooter"),
            ("right", "title\nvalue=1\nraw {{ item }}\n1\nfooter"),
            ("both", "titlevalue=1raw {{ item }}1footer"),
        ],
        ids=["no-control", "left-minus", "right-minus", "both-minus"],
    )
    def test_minus_controls_with_raw_and_mixed_endings(
        self, ending: str, strip: str, expected: str
    ) -> None:
        source = join_lines(
            [
                "title",
                make_tag("for item in items", strip),
                "  value={{ item }}",
                make_tag("raw", strip),
                "raw {{ item }}",
                make_tag("endraw", strip),
                "{{ item }}",
                make_tag("endfor", strip),
                "footer",
            ],
            ending,
        )
        # Every source ending normalizes to "\n" in the output; the golden
        # strings encode exactly which newlines each minus orientation
        # removes, including the indentation consumed by a right minus.
        assert Environment().from_string(source).render(items=[1]) == expected

    def test_output_newline_sequence_applies_after_normalization(self) -> None:
        source = join_lines(
            [
                "title",
                make_tag("for item in items"),
                "  value={{ item }}",
                make_tag("raw"),
                "raw {{ item }}",
                make_tag("endraw"),
                "{{ item }}",
                make_tag("endfor"),
                "footer",
            ],
            "lf",
        )
        env = Environment(newline_sequence="\r\n")
        assert env.from_string(source).render(items=[1]) == (
            "title\r\n\r\n  value=1\r\n\r\nraw {{ item }}\r\n\r\n1\r\n\r\nfooter"
        )

    @pytest.mark.parametrize("ending", ENDINGS)
    def test_raw_block_content_is_passed_through_literally(self, ending: str) -> None:
        source = join_lines(["x", "{% raw %}", "{{ a }}", "{% endraw %}", "y"], ending)
        assert Environment().from_string(source).render() == ("x\n\n{{ a }}\n\ny")

    @pytest.mark.parametrize("ending", ENDINGS)
    def test_raw_block_both_minuses_compact_whitespace(self, ending: str) -> None:
        source = join_lines(
            ["x", "{%- raw -%}", "{{ a }}", "{%- endraw -%}", "y"],
            ending,
        )
        assert Environment().from_string(source).render() == "x{{ a }}y"

    @pytest.mark.parametrize(
        ("source", "keep_trailing_newline", "expected"),
        [
            ("a\n", False, "a"),
            ("a\n", True, "a\n"),
            ("a\r\n", False, "a"),
            ("a\r\n", True, "a\n"),
            ("a\r", False, "a"),
            ("a\r", True, "a\n"),
            ("{% raw %}r{% endraw %}\n", False, "r"),
            ("{% raw %}r{% endraw %}\n", True, "r\n"),
            ("{% raw %}r{% endraw %}\r\n", True, "r\n"),
        ],
    )
    def test_keep_trailing_newline(
        self, source: str, keep_trailing_newline: bool, expected: str
    ) -> None:
        env = Environment(keep_trailing_newline=keep_trailing_newline)
        assert env.from_string(source).render() == expected

    def test_keep_trailing_newline_with_crlf_output_sequence(self) -> None:
        env = Environment(keep_trailing_newline=True, newline_sequence="\r\n")
        assert env.from_string("{% raw %}r{% endraw %}\r\n").render() == "r\r\n"


class TestTokenPositions:
    """Lexer token ``lineno`` values must track physical source lines."""

    @pytest.mark.parametrize("ending", ENDINGS)
    def test_key_tokens_keep_physical_lineno(self, ending: str) -> None:
        source = join_lines(
            [
                "start",  # 1
                "# for n in [1]",  # 2
                "var={{ n }}",  # 3
                "{% raw %}",  # 4
                "lit {{ n }}",  # 5
                "{% endraw %}",  # 6
                "# endfor",  # 7
                "end",  # 8
            ],
            ending,
        )
        tokens = list(Environment(line_statement_prefix="#").lex(source))

        max_line = len(physical_lines(source))
        assert all(1 <= lineno <= max_line for lineno, _, _ in tokens)

        assert (2, "linestatement_begin", "#") in tokens
        assert (2, "name", "for") in tokens
        assert (2, "name", "n") in tokens
        assert (3, "data", "var=") in tokens
        assert (3, "variable_begin", "{{") in tokens
        assert (3, "name", "n") in tokens
        assert (3, "variable_end", "}}") in tokens
        assert (4, "raw_begin", "{% raw %}") in tokens
        assert (6, "raw_end", "{% endraw %}") in tokens
        assert (7, "linestatement_begin", "#") in tokens
        assert (7, "name", "endfor") in tokens
        assert (7, "linestatement_end", "\n") in tokens
        assert (8, "data", "end") in tokens

    def test_variable_name_lineno_after_stripped_crlf_newlines(self) -> None:
        # CRLF source plus both minuses on a block that strips several
        # line breaks; the ``item`` name token must still be on line 5.
        source = join_lines(
            [
                "<html>",  # 1
                "    <body>",  # 2
                "    {%- block content -%}",  # 3
                "        <hr>",  # 4
                "        {{ item }}",  # 5
                "    {% endblock %}",  # 6
                "    </body>",  # 7
                "</html>",  # 8
            ],
            "crlf",
        )
        tokens = list(Environment().lex(source))
        item_lines = [
            lineno
            for lineno, token_type, value in tokens
            if token_type == "name" and value == "item"
        ]
        assert item_lines == [5]


class TestErrorPositions:
    """Syntax errors must name the physical line of the faulty construct."""

    @pytest.mark.parametrize("ending", ENDINGS)
    @pytest.mark.parametrize("strip", STRIP_MODES)
    @pytest.mark.parametrize("with_raw", [False, True], ids=["plain-tags", "raw-block"])
    @pytest.mark.parametrize(
        "keep_trailing_newline",
        [False, True],
        ids=["drop-final-newline", "keep-final-newline"],
    )
    def test_block_tag_diagnostic_across_combination_matrix(
        self,
        ending: str,
        strip: str,
        with_raw: bool,
        keep_trailing_newline: bool,
    ) -> None:
        source = block_family_source(ending, strip, with_raw)
        env = Environment(keep_trailing_newline=keep_trailing_newline)
        error = assert_error_at_line(env, source, BAD_LINE, BAD_MARKER)
        assert f"unknown tag '{BAD_MARKER}'" in error.message

    @pytest.mark.parametrize("ending", ENDINGS)
    @pytest.mark.parametrize(
        "prefix_control", ["plain", "left"], ids=["prefix", "prefix-minus"]
    )
    @pytest.mark.parametrize("tag_strip", STRIP_MODES)
    @pytest.mark.parametrize(
        "keep_trailing_newline",
        [False, True],
        ids=["drop-final-newline", "keep-final-newline"],
    )
    def test_line_prefix_diagnostic_across_combination_matrix(
        self,
        ending: str,
        prefix_control: str,
        tag_strip: str,
        keep_trailing_newline: bool,
    ) -> None:
        source = prefix_family_source(ending, prefix_control, tag_strip)
        env = Environment(
            line_statement_prefix="#",
            keep_trailing_newline=keep_trailing_newline,
        )
        error = assert_error_at_line(env, source, BAD_LINE, BAD_PREFIX_MARKER)
        assert f"unknown tag '{BAD_PREFIX_MARKER}'" in error.message

    @pytest.mark.parametrize("ending", ENDINGS)
    @pytest.mark.parametrize("trailing_newline", [False, True])
    @pytest.mark.parametrize(
        "keep_trailing_newline", [False, True], ids=["drop", "keep"]
    )
    def test_error_on_last_line_is_stable(
        self,
        ending: str,
        trailing_newline: bool,
        keep_trailing_newline: bool,
    ) -> None:
        source = join_lines(
            ["first line", "second line", make_tag(BAD_MARKER, "both")],
            ending,
            trailing=trailing_newline,
        )
        env = Environment(keep_trailing_newline=keep_trailing_newline)
        assert_error_at_line(env, source, 3, BAD_MARKER)

    def test_alternative_prefix_percent_with_crlf_raw_and_minus(self) -> None:
        source = (
            "h\r\n"  # 1
            "% for i in [1]\r\n"  # 2
            "body {{ i }}\r\n"  # 3
            "{%- raw -%}\r\n"  # 4
            "r\r\n"  # 5
            "{%- endraw -%}\r\n"  # 6
            "% zz_pct_bad_144\r\n"  # 7
            "% endfor\r\n"  # 8
        )
        env = Environment(line_statement_prefix="%")
        error = assert_error_at_line(env, source, 7, "zz_pct_bad_144")
        assert "unknown tag 'zz_pct_bad_144'" in error.message

    def test_translated_traceback_shows_crlf_source_line(self, tmp_path) -> None:
        # End-to-end check through a real file loader: the rewritten
        # traceback must point at the CRLF template's line 7 and print
        # the offending source line, even with prefix/minus/raw combos.
        source = (
            "title\r\n"  # 1
            "# for i in [1]\r\n"  # 2
            "body {{ i }}\n"  # 3 (LF mixed in)
            "{%- raw -%}\r\n"  # 4
            "raw {{ i }}\n"  # 5 (LF mixed in)
            "{%- endraw -%}\r\n"  # 6
            "{% zz_trace_bad_144 %}\r\n"  # 7
            "#- endfor\n"  # 8
            "footer\r\n"  # 9
        )
        template_path = tmp_path / "whitespace_positions.html"
        template_path.write_bytes(source.encode("utf-8"))

        env = Environment(
            loader=FileSystemLoader(str(tmp_path)),
            line_statement_prefix="#",
        )
        with pytest.raises(TemplateSyntaxError) as exc_info:
            env.get_template("whitespace_positions.html")

        error = exc_info.value
        assert error.lineno == 7
        formatted = "".join(
            traceback.format_exception(type(error), error, error.__traceback__)
        )
        assert str(template_path) in formatted
        assert ", line 7, in template" in formatted
        assert "zz_trace_bad_144" in formatted

    @pytest.mark.parametrize("ending", ENDINGS)
    def test_missing_endraw_diagnostic_remains_located(self, ending: str) -> None:
        # Without controls the lexer is still positioned on the raw
        # opening line when the unterminated block is detected.
        plain_source = join_lines(["before", "{% raw %}", "body"], ending)
        env = Environment()
        plain_error = assert_error_at_line(env, plain_source, 2, "{% raw %}")
        assert plain_error.message == "Missing end of raw directive"

        # With minuses on the raw opener the consumed line break moves
        # the lexer position to the first raw-body line; the diagnostic
        # still names a line inside the unclosed raw block.
        minus_source = join_lines(["a", "{%- raw -%}", "body"], ending)
        minus_error = assert_error_at_line(env, minus_source, 3, "body")
        assert minus_error.message == "Missing end of raw directive"
