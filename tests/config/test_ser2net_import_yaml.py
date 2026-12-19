"""The YAML subset ser2netweb/ser2net_import.py reads ser2net.yaml files with.

Checks:
  * seeded round trips: random documents (block and flow collections, nested lists and
    mappings, plain / 'single' / "double" quoted scalars, also folded over lines, escapes,
    literal and folded block scalars with their chomping, comments, anchors and aliases,
    several documents) written as YAML here and read back give what was written;
  * quoted keys, "- key: value" and "- - a" items, a list at its key's indentation, a
    value on the line below its key, an empty value, anchors and tags before a value;
  * '' inside a single-quoted string in a flow collection, a quoted string with an escaped
    quote before ': ' (a string, no key), quoted keys with escapes; escapes of no character
    (past U+10FFFF, half a UTF-16 pair) kept as written, in values and keys (also in the
    random documents);
  * double-quoted escapes YAML does not have are kept for ser2net (\\p, \\d), and an escaped
    line break joins the lines directly;
  * broken YAML is refused with the line and what is wrong: indentation, text after a
    quoted string or a ] / }, a bad block header, an unknown alias, a missing ',' in a
    flow, an unterminated quoted string inside a flow;
  * the same through parse_ser2net: the file name and the line in the ConfigError, and a
    file that is no ser2net configuration (a list, a scalar) is refused.
Pure parsing: no network, no serial hardware.

Run: python3 tests/config/test_ser2net_import_yaml.py
"""
import os
import random
import string
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.config import ConfigError
from ser2netweb.ser2net_import import _YamlError, _YamlReader, _YMap, parse_ser2net_config


def read(text):
    """The documents of `text`, maps as lists of (key, value) pairs (in order, repeats
    kept), so they compare with what the generator below wrote."""
    def plain(node):
        if isinstance(node, _YMap):
            return [(k, plain(v)) for k, v, _a in node.entries]
        if isinstance(node, list):
            return [plain(v) for v in node]
        return node
    return [plain(d) for d in _YamlReader(text).documents()]


def refused(text, *want):
    try:
        docs = _YamlReader(text).documents()
    except _YamlError as e:  # (a refusal with the line; anything else is a crash)
        for w in want:
            assert w in str(e), (want, str(e), text)
        return str(e)
    raise AssertionError(f"read {docs!r} from {text!r}")


# ---------------------------------------------------------------------------- generator
# A small YAML writer for the subset: each scalar in one of the styles the reader takes,
# chosen at random, and what reading it back must give.
SAFE = string.ascii_letters + string.digits + "_./()=+;~$"   # plain anywhere
INNER = SAFE + " -:#*&!|>%@`?'\"[]{},\\"                     # inside quotes
UNICODE = "éçğışü€ →"
DQ_OUT = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r", "\x07": "\\a",
          "\x1b": "\\e", " ": "\\L"}
CONTROL = "\n\t\r\x07\x1b "
# escapes of no character (past U+10FFFF, half of a UTF-16 pair): kept as written
NO_CHAR = ("\\UFFFFFFFF", "\\U00110000", "\\uD800", "\\udfff")


def word(r, chars=SAFE, lo=1, hi=8):
    return "".join(r.choice(chars) for _ in range(r.randint(lo, hi)))


def text_value(r):
    """A random string for a scalar."""
    kind = r.random()
    if kind < 0.35:
        s = " ".join(word(r) for _ in range(r.randint(1, 4)))
    elif kind < 0.7:
        s = word(r, INNER, 0, 20)
    elif kind < 0.85:
        s = word(r, INNER + CONTROL + UNICODE, 1, 30)
    else:
        s = "\n".join(" ".join(word(r) for _ in range(r.randint(1, 3)))
                      for _ in range(r.randint(1, 3))) + r.choice(["", "\n"])
    if r.random() < 0.1:  # (the text of an escape of no character, as it was written)
        i = r.randint(0, len(s))
        s = s[:i] + r.choice(NO_CHAR) + s[i:]
    return s


def plain_ok(s, flow=False):
    """Text a plain scalar can carry as it is (nothing YAML would read otherwise)."""
    if flow:
        return bool(s) and s == s.strip(" ") and all(c in SAFE + " " for c in s)
    if not s or s != s.strip(" ") or any(c in s for c in CONTROL):
        return False
    if s[0] in "[]{},&*!|>%@`#'\"-?:" or ": " in s or " #" in s or s.endswith(":"):
        return False
    return True


def double_quoted(r, s, indent):
    """s in "..." with escapes; sometimes over several lines (a backslash at the end of
    a line joins it to the next one directly; an escaped space keeps a leading space)."""
    parts, i = [], 0
    while i < len(s):
        ch = s[i]
        i += 1
        raw = next((t for t in NO_CHAR if s.startswith(t, i - 1)), None)
        if raw is not None and r.random() < 0.5:  # written as it is: read back as it is
            parts.append(raw)
            i += len(raw) - 1
        elif ch in DQ_OUT:
            parts.append(DQ_OUT[ch])
        elif ord(ch) > 127 and r.random() < 0.5:
            parts.append(f"\\x{ord(ch):02x}" if ord(ch) < 256 else
                         r.choice([f"\\u{ord(ch):04x}", f"\\U{ord(ch):08x}"]))
        else:
            parts.append(ch)
    if r.random() < 0.6 or len(parts) < 2:
        return '"' + "".join(parts) + '"'
    out, pad = [], " " * (indent + r.randint(1, 4))
    for i, p in enumerate(parts):
        out.append(p)
        if i < len(parts) - 1 and r.random() < 0.3:
            out.append("\\\n" + pad + ("\\" if parts[i + 1] == " " else ""))
    return '"' + "".join(out) + '"'


def single_quoted(r, s, indent):
    """s in '...' ('' for a quote), folded at single spaces over lines sometimes."""
    body = s.replace("'", "''")
    words = body.split(" ")
    if len(words) > 1 and all(words) and r.random() < 0.5:
        pad = " " * (indent + r.randint(1, 4))
        out = words[0]
        for w in words[1:]:
            out += ("\n" + pad if r.random() < 0.5 else " ") + w
        return "'" + out + "'"
    return "'" + body + "'"


def block_scalar(r, s, indent):
    """s as a literal (|) or folded (>) block scalar, or None when neither carries it as
    the generator writes them (no leading, trailing or doubled spaces; one final line
    break or none)."""
    body = s[:-1] if s.endswith("\n") else s
    chomp = "" if s.endswith("\n") else "-"
    lines = body.split("\n")
    if not body or body.endswith("\n") or any(c in s for c in "\t\r\x07\x1b ") or \
            any(not ln or ln != ln.strip(" ") or "  " in ln for ln in lines):
        return None
    pad = " " * (indent + 2)
    if r.random() < 0.5:  # literal: the lines as they are
        return "|" + chomp + "\n" + "\n".join(pad + ln for ln in lines)
    out = []          # folded: a line break is an empty line, a space may be a line break
    for ln in lines:
        if out:
            out.append("")
        out += ln.split(" ") if r.random() < 0.5 else [ln]
    return ">" + chomp + "\n" + "\n".join(pad + x if x else "" for x in out)


def scalar(r, s, indent, flow=False):
    """The text that writes the string s after 'key: ' or '- ' (or inside a flow)."""
    if flow:
        if plain_ok(s, True) and r.random() < 0.5:
            return s
        if not any(c in s for c in CONTROL) and r.random() < 0.5:
            return "'" + s.replace("'", "''") + "'"
        return '"' + "".join(DQ_OUT.get(c, c) for c in s) + '"'
    choices = ["dq", "sq", "block"] + (["plain", "plain"] if plain_ok(s) else [])
    style = r.choice(choices)
    if style == "plain":
        return s
    if style == "block":
        text = block_scalar(r, s, indent)
        if text is not None:
            return text
    if style == "sq" and not any(c in s for c in CONTROL):
        return single_quoted(r, s, indent)
    return double_quoted(r, s, indent)


def is_map(value):
    return isinstance(value, list) and bool(value) and isinstance(value[0], tuple)


class Writer:
    """Writes random values as YAML lines; each write returns what reading them back
    gives (an alias: the string of its anchor)."""

    def __init__(self, r):
        self.r = r
        self.anchors = {}   # name -> the string it stands for

    def node(self, depth):
        r = self.r
        t = r.random()
        if depth >= 4 or t < 0.45:
            return text_value(r)
        if t < 0.7:
            return [self.node(depth + 1) for _ in range(r.randint(0, 4))]
        return [(word(r, SAFE, 1, 6), self.node(depth + 1)) for _ in range(r.randint(1, 4))]

    def flow(self, value):
        if isinstance(value, str):
            return scalar(self.r, value, 0, flow=True)
        if is_map(value):
            return "{" + ", ".join(f"{k}: {self.flow(v)}" for k, v in value) + "}"
        sep = self.r.choice([", ", ",", " , ", ",\n    ", " ,  # a comment\n   "])
        return "[" + sep.join(self.flow(v) for v in value) + "]"

    def value(self, value, indent, in_map, lines, head):
        """Lines for `head` ("key:" or "-" at `indent`) and `value`; returns what reading
        them gives."""
        r = self.r
        pad = " " * indent
        if isinstance(value, str):
            if r.random() < 0.08:  # an anchor, an alias for it later
                name = f"a{len(self.anchors) + 1}"
                self.anchors[name] = value
                lines.append(f"{pad}{head} &{name} " + scalar(r, value, indent))
                return value
            if r.random() < 0.08 and self.anchors:
                name = r.choice(sorted(self.anchors))
                lines.append(f"{pad}{head} *{name}" + r.choice(["", "  # alias"]))
                return self.anchors[name]
            if in_map and r.random() < 0.1:  # the value on the line below its key
                lines.append(f"{pad}{head}")
                lines.append(" " * (indent + 2) + scalar(r, value, indent + 2))
                return value
            line = f"{pad}{head} " + scalar(r, value, indent)
            if "\n" not in line and r.random() < 0.15:
                line += "   # a comment"
            lines.append(line)
            return value
        if not value or r.random() < 0.25:
            lines.append(f"{pad}{head} " + self.flow(value)
                         + r.choice(["", "  # flow"]))
            return value
        lines.append(f"{pad}{head}" + r.choice(["", "", "   # nested"]))
        if is_map(value):
            return self.block_map(value, indent + r.choice([1, 2, 4]), lines)
        # (a list may sit at its key's indentation)
        return self.block_seq(value, indent if in_map and r.random() < 0.5 else indent + 2,
                              lines)

    def block_map(self, pairs, indent, lines):
        out = []
        for k, v in pairs:
            key = k
            if self.r.random() < 0.15:
                key = f'"{k}"' if self.r.random() < 0.5 else f"'{k}'"
            out.append((k, self.value(v, indent, True, lines, f"{key}:")))
            if self.r.random() < 0.1:
                lines.append(self.r.choice(["", "# between entries"]))
        return out

    def block_seq(self, items, indent, lines):
        pad, out = " " * indent, []
        for v in items:
            if isinstance(v, list) and v and self.r.random() < 0.5:
                # "- key: value" / "- - item": the nested block starts on the item's line
                sub: list[str] = []
                got = (self.block_map if is_map(v) else self.block_seq)(v, indent + 2, sub)
                lines.append(f"{pad}- " + sub[0][indent + 2:])
                lines += sub[1:]
                out.append(got)
            else:
                out.append(self.value(v, indent, False, lines, "-"))
        return out


def generated(seed):
    """(YAML text, the documents reading it gives) for one seed."""
    r = random.Random(seed)
    w = Writer(r)
    docs, lines = [], []
    if r.random() < 0.3:
        lines += ["%YAML 1.1", "---"]
    for d in range(r.randint(1, 2)):
        if d:
            lines.append(r.choice(["---", "--- # next", "...\n---"]))
            w.anchors.clear()  # (YAML's anchors are the document's own)
        pairs = [(word(r, SAFE, 1, 6), w.node(1)) for _ in range(r.randint(1, 4))]
        docs.append(w.block_map(pairs, 0, lines))
    if r.random() < 0.3:
        lines.append("...")
    return "\n".join(lines) + r.choice(["\n", "\n\n# the end\n"]), docs


def test_round_trips():
    """Random documents written here in every style the reader takes come back as
    they were written."""
    n = 0
    for seed in range(1500):
        text, want = generated(seed)
        try:
            got = read(text)
        except Exception as e:
            raise AssertionError(f"seed {seed}: {e}\n{text}") from None
        assert got == want, f"seed {seed}:\n{text}\nwant {want!r}\ngot  {got!r}"
        n += 1
    print(f"round trips: {n} random documents (seeds 0..{n - 1}) read back as written  OK")


def test_structures():
    """Shapes of block collections the generator above writes less often."""
    assert read("- a: 1\n  b: 2\n- c: 3\n") == [[[("a", "1"), ("b", "2")], [("c", "3")]]]
    assert read("- - a\n  - b\n- c\n") == [[["a", "b"], "c"]]
    assert read("key:\n- a\n- b\nnext: x\n") == [[("key", ["a", "b"]), ("next", "x")]]
    assert read("key:\n  plain text\n  goes on\nnext: 1\n") == \
        [[("key", "plain text goes on"), ("next", "1")]]
    assert read("a:\nb: 1\n") == [[("a", ""), ("b", "1")]]
    assert read("a: &x !tag value\nb: *x\n") == [[("a", "value"), ("b", "value")]]
    assert read("a: !!str &y  text\n") == [[("a", "text")]]
    assert read('"quoted key": 1\n\'other\': 2\n') == [[("quoted key", "1"), ("other", "2")]]
    assert read("a #b: c\n") == ["a"]   # (no key: the ':' is in a comment)
    assert read("just text\n") == ["just text"]
    # a plain scalar folds its lines; an empty line is a line break
    assert read("k: one\n  two\n\n  three\n") == [[("k", "one two\nthree")]]
    # flows over several lines, with comments and quoted items that hold brackets
    assert read('k: [a #c\n  , "b]", \'c,}\' , {x: "y\\"z", w: [1, [2]]}]\n') == \
        [[("k", ["a", "b]", "c,}", [("x", 'y"z'), ("w", ["1", ["2"]])]])]]
    assert read("k: {a: , b}\n") == [[("k", [("a", ""), ("b", "")])]]
    assert read("k: []\nl: {}\n") == [[("k", []), ("l", [])]]
    # block scalars: chomping, an explicit indentation, empty lines inside and after
    assert read("k: |\n  a\n\n  b\nn: 1\n") == [[("k", "a\n\nb\n"), ("n", "1")]]
    assert read("k: |+\n  a\n\n\nn: 1\n") == [[("k", "a\n\n\n"), ("n", "1")]]
    assert read("k: |-\n  a\n  b\n") == [[("k", "a\nb")]]
    assert read("k: >\n  a\n  b\n\n  c\n") == [[("k", "a b\nc\n")]]
    assert read("k: |2\n    indented\n  base\n") == [[("k", "  indented\nbase\n")]]
    assert read("k: >-  # comment\n  x\n") == [[("k", "x")]]
    assert read("k: |\nn: 1\n") == [[("k", ""), ("n", "1")]]
    # documents: directives and markers
    assert read("%YAML 1.1\n---\na: 1\n...\n---\nb: 2\n") == [[("a", "1")], [("b", "2")]]
    print("structures: '- key: value', '- - a', a list at its key's indentation, values on "
          "the next line, empty values, tags and anchors, quoted keys, folded plain text, "
          "flows over lines, block scalars and their chomping, documents  OK")


def test_quoted_scalars():
    # escapes YAML has; those it doesn't are kept for ser2net (\p is the port there)
    assert read(r'k: "\x41\u00e9\U0001F600\0\a\b\t\n\v\f\r\e\ \"\/\\\N\_\L\P"') == \
        [[("k", "A\u00e9\U0001F600\0\a\b\t\n\v\f\r\x1b \"/\\\x85\xa0\u2028\u2029")]]
    assert read(r'k: "port \p on \d, \x4"') == [[("k", "port \\p on \\d, \\x4")]]
    # folding: a line break is a space, an empty line a line break, a trailing backslash
    # joins the lines directly (an even number of them does not)
    assert read('k: "a\n  b\n\n  c"\n') == [[("k", "a b\nc")]]
    assert read('k: "ab\\\n   cd"\n') == [[("k", "abcd")]]
    assert read('k: "\\\n   x"\n') == [[("k", "x")]]
    assert read('k: "ab\\\\\n   cd"\n') == [[("k", "ab\\ cd")]]
    assert read("k: 'it''s\n  here'\n") == [[("k", "it's here")]]
    assert read("k: 'a\\'\n") == [[("k", "a\\")]]
    assert read("k: \"x\"   # comment\n") == [[("k", "x")]]
    print("quoted scalars: YAML's escapes, others kept for ser2net, folding over lines, an "
          "escaped line break, '' in single quotes  OK")


def test_quotes_in_flows_and_keys():
    """'' in a single-quoted string inside a flow collection is a quote, not the string's
    end (a ] or a ' #' after it ended the flow early: refused); a quoted string with an
    escaped quote and ': ' in it is a string, not a key; a quoted key reads as a quoted
    value does."""
    assert read("x: ['it''s ]']\n") == [[("x", ["it's ]"])]]
    assert read("x: {banner: 'Port''s #1'}\ny: 1\n") == \
        [[("x", [("banner", "Port's #1")]), ("y", "1")]]
    assert read("x: ['a''', '''b', '']\n") == [[("x", ["a'", "'b", ""])]]
    assert read("x: [\n  'one''s',\n  'two'\n]\n") == [[("x", ["one's", "two"])]]
    assert read('x:\n- "say \\": hi"\n') == [[("x", ['say ": hi'])]]
    assert read("- 'it''s: here'\n") == [["it's: here"]]
    assert read('"a\\"b": 1\n\'it\'\'s\': 2\n"t\\tab": 3\n') == \
        [[('a"b', "1"), ("it's", "2"), ("t\tab", "3")]]
    maps, _w = parse_ser2net_config(
        "connection: &c\n  accepter: tcp,2000\n  connector: serialdev,/dev/ttyS0\n"
        "  options: {banner: 'Port''s #1'}\n", "ser2net.yaml")
    assert maps[0]["options"]["banner"] == "Port's #1", maps
    print("quotes: '' inside a flow, an escaped quote before ': ' in a string, quoted keys "
          "read as quoted values  OK")


def test_escapes_of_no_character():
    """\\U past 10FFFF and \\u of half a UTF-16 pair are no character: kept as written, in a
    value and in a key (chr() raised ValueError, which the import answered with a 500),
    also through the import itself; \\U0010FFFF is the last character there is."""
    for esc in NO_CHAR:
        assert read(f'k: "a{esc}b"\n') == [[("k", f"a{esc}b")]], esc
        assert read(f'"{esc}": 1\n') == [[(esc, "1")]], esc
        assert read(f'k: ["{esc}", {{"{esc}": x}}]\n') == [[("k", [esc, [(esc, "x")]])]], esc
    assert read('k: "\\U0010FFFF\\uD7FF\\uE000"\n') == [[("k", "\U0010ffff\ud7ff\ue000")]]
    from ser2netweb.importer import parse_mappings_file
    text = ('connection: &c\n  accepter: tcp,2000\n  connector: serialdev,/dev/ttyS0\n'
            '  options:\n    banner: "port \\UFFFFFFFF \\uD800"\n"\\UFFFFFFFF": 1\n')
    maps, _w = parse_ser2net_config(text, "ser2net.yaml")
    banner = maps[0]["options"]["banner"]   # (then read as a banner, with its own escapes)
    assert banner.startswith("port ") and "FFFFFFFF" in banner and "D800" in banner, banner
    plan = parse_mappings_file(text.encode("utf-8"), "ser2net.yaml")
    assert [m.name for m in plan.mappings] == ["c"], plan.mappings
    print("escapes of no character: kept as written in values, keys and flows; through "
          "the import  OK")


def test_broken():
    assert "line 2" in refused("  a: 1\nb: 2\n", "unexpected indentation")
    assert "line 3" in refused("- a: 1\n  b: 2\n  - c\n", "unexpected indentation")
    assert "line 3" in refused("a:\n  b: 1\n  - c\n", "expected 'key: value' here")
    refused('a: "x" y\n', "line 1", "unexpected text after a quoted string")
    refused('a: "x\n  y" z\n', "line 2", "unexpected text after a quoted string")
    refused("a: [x] y\n", "line 1", "unexpected text after ] or }")
    refused("a: |x\n  b\n", "bad | or > block header")
    refused("a: *nope\n", "unknown alias *nope")
    refused("a: [*nope]\n", "unknown alias *nope")
    refused("a: [[x] y]\n", "expected ',' or ']'")
    refused("a: {b: [x] c}\n", "expected ',' or '}'")
    refused("a: [ x, 'y''z ]\n", "line 2", "unterminated")  # ('' is a quote: never closed)
    refused('a: "never closed\n  b: c\n', "unterminated quoted string")
    refused("a: [x,\n  y\n", "unterminated [...] or {...}")
    print("broken YAML: indentation, text after a quoted string or a bracket, block "
          "header, unknown aliases, missing commas, unterminated strings and flows, each "
          "with its line  OK")


def test_through_parse_ser2net():
    for text, want in (("connection: &c\n  accepter: tcp,2000\n  - item\n",
                        "ser2net.yaml: line 3: expected 'key: value' here"),
                       ("%YAML 1.1\n---\n- connection\n- define\n", "not a ser2net configuration"),
                       ("%YAML 1.1\n---\n'just text'\n", "not a ser2net configuration"),
                       ("connection: &c\n  accepter: \"tcp,2000\" trailing\n",
                        "unexpected text after a quoted string")):
        try:
            parse_ser2net_config(text, "/etc/ser2net/ser2net.yaml")
        except ConfigError as e:
            assert want in str(e), (want, str(e))
        else:
            raise AssertionError(text)
    # a connection whose connector is on the line below its key, and a quoted key
    maps, warns = parse_ser2net_config(
        'connection: &c\n  accepter: tcp,2000\n  "connector":\n    serialdev,/dev/ttyS0,\n'
        "    19200n81\n", "ser2net.yaml")
    assert len(maps) == 1 and maps[0]["serial"]["baudrate"] == 19200, (maps, warns)
    print("through parse_ser2net: the file name and line in the error, YAML that is no "
          "ser2net file refused, values on the next line  OK")


def main():
    test_structures()
    test_quoted_scalars()
    test_quotes_in_flows_and_keys()
    test_escapes_of_no_character()
    test_broken()
    test_through_parse_ser2net()
    test_round_trips()
    print("\nPASS: the YAML subset of ser2net_import")


if __name__ == "__main__":
    main()
