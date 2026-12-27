import ast, base64, bisect, contextlib, fcntl, functools, json, os, posixpath, re, shutil, signal, subprocess, sys, tempfile, threading, time
from collections import Counter, namedtuple

MAX_FILE_BYTES = 500 * 1024
MAX_SCAN_BYTES = 4 * 1024 * 1024
COPY_LINES = 12
RUN_LIMIT = 300
SHORTEST_LIMIT = 10
TERM_GRACE = 3
READER_GRACE = 3


class QualityError(Exception):
    pass


LANGUAGES = {
    ".py": "python", ".pyi": "python", ".js": "jsx", ".jsx": "jsx", ".tsx": "jsx", ".mjs": "js", ".cjs": "js", ".ts": "js",
    ".mts": "js", ".cts": "js", ".svelte": "svelte", ".astro": "astro", ".swift": "swift", ".kt": "kotlin", ".kts": "kotlin",
    ".go": "go", ".rs": "rust", ".sh": "shell", ".bash": "shell", ".zsh": "shell", ".bats": "shell", ".css": "css",
    ".scss": "scss", ".less": "scss", ".yml": "yaml", ".yaml": "yaml", ".sql": "sql"}
SHEBANGS = ((r"\b(?:ba|z|da|k)?sh\b", "shell"), (r"\bpython", "python"), (r"\b(?:node|bun|deno)\b", "js"))
JS_LIKE = ("js", "jsx", "svelte", "astro")
PAGE_SCRIPTS = {"svelte": "js", "astro": "jsx"}

HOLES = {"${": "}", "$(": ")", "\\(": ")", "{": "}"}
Quote = namedtuple("Quote", "stops closer holes")
Syntax = namedtuple("Syntax", "name tokens quotes nested")


def _quote(closer, escapes=True, lines=False, holes=()):
    stops = [re.escape(h) for h in holes]
    if escapes:
        stops.append(r"\\(?:\r\n|[\s\S])")
    stops.append(re.escape(closer))
    if not lines:
        stops.append(r"\n")
    return Quote(re.compile("|".join(stops)), closer, holes)


YAML_SINGLE = Quote(re.compile("''|'"), "'", ())


def _syntax(name, tokens, quotes, nested=False):
    longest_first = sorted(quotes, key=len, reverse=True)
    parts = [*tokens, ("quote", "|".join(re.escape(q) for q in longest_first)), ("bracket", "[{}()]")]
    return Syntax(name, re.compile("|".join(f"(?P<{group}>{pattern})" for group, pattern in parts)), quotes, nested)


SLASHES = [("line", "//"), ("block", r"/\*")]
JS_TOKENS = [*SLASHES, ("slash", "/")]
JS_QUOTES = {"'": _quote("'"), '"': _quote('"'), "`": _quote("`", lines=True, holes=("${",))}
CSS_TOKENS = [("block", r"/\*"), ("whole", r"\burl\(\s*(?![\s\"'])[^)\n]*\)")]
CSS_QUOTES = {"'": _quote("'"), '"': _quote('"')}
SYNTAX = {s.name: s for s in (
    _syntax("js", JS_TOKENS, JS_QUOTES),
    _syntax("jsx", [*JS_TOKENS, ("element", r"<(?=[A-Za-z>])")], JS_QUOTES),
    _syntax("python", [("line", "#")], {"'": _quote("'"), '"': _quote('"'), "'''": _quote("'''", lines=True),
                                        '"""': _quote('"""', lines=True)}),
    _syntax("swift", [*SLASHES, ("raw", r"#+\"(?:\"\")?"), ("whole", r"#/[^\n]*?/#")],
            {'"': _quote('"', holes=("\\(",)), '"""': _quote('"""', lines=True, holes=("\\(",))}, nested=True),
    _syntax("kotlin", SLASHES, {"'": _quote("'"), '"': _quote('"', holes=("${",)),
                                '"""': _quote('"""', escapes=False, lines=True, holes=("${",))}, nested=True),
    _syntax("go", SLASHES, {"'": _quote("'"), '"': _quote('"'), "`": _quote("`", escapes=False, lines=True)}),
    _syntax("rust", [*SLASHES, ("raw", r"\b[bc]?r#*\""), ("whole", r"'(?:\\[^\n']{1,10}|\\'|[^\\'\n])'")],
            {'"': _quote('"', lines=True)}, nested=True),
    _syntax("shell", [("escape", r"\\[\s\S]"), ("heredoc", r"(?<!<)<<(?!<)-?[ \t]*\\?[\"']?[A-Za-z_]\w*[\"']?"), ("line", "#")],
            {"'": _quote("'", escapes=False, lines=True), "$'": _quote("'", lines=True),
             '"': _quote('"', lines=True, holes=("$(", "${"))}),
    _syntax("css", CSS_TOKENS, CSS_QUOTES),
    _syntax("scss", [("line", "//"), *CSS_TOKENS], CSS_QUOTES),
    _syntax("yaml", [("line", "#"), ("scalar", r"(?<=[ \t])[|>][-+\d]{0,2}(?=[ \t]*(?:#[^\n]*)?\r?(?:\n|\Z))")],
            {"'": YAML_SINGLE, '"': _quote('"', lines=True)}),
    _syntax("sql", [("line", "--"), ("block", r"/\*")],
            {"'": _quote("'", escapes=False, lines=True), '"': _quote('"', escapes=False)}, nested=True))}

REGEX_LITERAL = re.compile(r"/(?![*/])(?:[^\\/\[\n]|\\[^\n]|\[(?:[^\]\\\n]|\\[^\n])*\])+/[a-z]*")
VALUE_FOLLOWS = re.compile(r"(?:^|[^\w$.])(?:return|typeof|case|in|of|delete|void|throw|new|else|do|instanceof|yield|await|default)$")
GENERIC_ARROW = re.compile(r"<\w+(?:\s*,|\s+extends\b)")
COMMENT_STARTS_AFTER = {"shell": " \t\n;&|()`", "yaml": " \t\n"}
HEREDOC_NAME = re.compile(r"(?<!<)<<(?!<)-?[ \t]*\\?[\"']?([A-Za-z_]\w*)")
FRONTMATTER = re.compile(r"\s*---[ \t]*\r?\n((?:[\s\S]*?\n)?)---")
MARKUP = re.compile(r"<!--|</[^>]*>|<>|<[A-Za-z][\w.:-]*(?:<[^<>(){}]*>)?|\{(?:[#/:@][a-z]+)?")
TAG = re.compile(r"/\*|//|/?>|[\"'`{]")
VOID_TAGS = frozenset("area base br col embed hr img input link meta source track wbr".split())
ATTRIBUTE = {q: _quote(q, escapes=False, lines=True) for q in "\"'`"}
SVELTE_ATTRIBUTE = {q: _quote(q, escapes=False, lines=True, holes=("{",)) for q in "\"'`"}
NO_END = -1


class Scanner:
    def __init__(self, text, lang):
        self.text, self.end, self.lang = text, len(text), lang
        self.spans, self.dead_ends = [], set()
        self.script = PAGE_SCRIPTS.get(lang, lang)
        self.syntax = SYNTAX[self.script]
        if lang in PAGE_SCRIPTS:
            self._page()
        else:
            self._code(0)

    def _add(self, start, end, kind):
        if end > start:
            self.spans.append((start, end, kind))

    def _code(self, pos, closer=None):
        opener, depth = {"}": "{", ")": "("}.get(closer), 0
        while True:
            m = self.syntax.tokens.search(self.text, pos, self.end)
            if not m:
                return NO_END if closer else self.end
            if m.group() == closer:
                if depth == 0:
                    return m.end()
                depth -= 1
            elif m.group() == opener:
                depth += 1
            pos = getattr(self, "_on_" + m.lastgroup)(m)

    def _region(self, start, end, lang):
        outer = self.syntax, self.end
        self.syntax, self.end = SYNTAX[lang], end
        self._code(start)
        self.syntax, self.end = outer

    def _attempt(self, start, scan):
        if start in self.dead_ends:
            return NO_END
        mark = len(self.spans)
        after = scan()
        if after == NO_END:
            del self.spans[mark:]
            self.dead_ends.add(start)
        return after

    def _find_end(self, needle, pos):
        found = self.text.find(needle, pos, self.end)
        return found + len(needle) if found >= 0 else NO_END

    def _on_bracket(self, m):
        return m.end()

    _on_escape = _on_bracket

    def _on_whole(self, m):
        self._add(m.start(), m.end(), "string")
        return m.end()

    def _on_line(self, m):
        previous = self.text[m.start() - 1] if m.start() else "\n"
        allowed = COMMENT_STARTS_AFTER.get(self.syntax.name)
        is_url_or_regex = m.group() == "//" and previous in ":\\"
        if is_url_or_regex or (allowed and previous not in allowed):
            return m.end()
        newline = self.text.find("\n", m.end(), self.end)
        end = self.end if newline < 0 else newline
        self._add(m.start(), end, "comment")
        return end

    def _on_block(self, m):
        edges = re.compile(r"/\*|\*/" if self.syntax.nested else r"\*/")
        depth, pos = 1, m.end()
        while depth:
            edge = edges.search(self.text, pos, self.end)
            if not edge:
                return m.end()
            depth += 1 if edge.group() == "/*" else -1
            pos = edge.end()
        self._add(m.start(), pos, "comment")
        return pos

    def _on_quote(self, m):
        if self.syntax.name == "yaml" and not self._starts_yaml_value(m.start()):
            return m.end()
        return self._string(m.start(), m.group(), self.syntax.quotes[m.group()])

    def _starts_yaml_value(self, pos):
        before = self.text[self.text.rfind("\n", 0, pos) + 1:pos].rstrip()
        return not before or before[-1] in ":,[{-?" or before.split()[-1][0] in "!&"

    def _string(self, start, opener, quote):
        mark, piece, pos = len(self.spans), start, start + len(opener)
        while True:
            m = quote.stops.search(self.text, pos, self.end)
            if not m or m.group() == "\n":
                del self.spans[mark:]
                return start + len(opener)
            pos = m.end()
            if m.group() == quote.closer:
                self._add(piece, pos, "string")
                return pos
            if m.group() in quote.holes:
                after = self._attempt(m.start(), lambda: self._hole(piece, m))
                if after != NO_END:
                    piece = pos = after

    def _hole(self, piece, m):
        self._add(piece, m.start(), "string")
        return self._expression(m.end()) if m.group() == "{" else self._code(m.end(), HOLES[m.group()])

    def _on_raw(self, m):
        hashes = "#" * m.group().count("#")
        quotes = '"' * m.group().count('"')
        end = self._find_end(quotes + hashes, m.end())
        if end == NO_END:
            return m.end()
        self._add(m.start(), end, "string")
        return end

    def _on_heredoc(self, m):
        newline = self.text.find("\n", m.end(), self.end)
        if newline < 0:
            return m.end()
        end = newline
        for name in HEREDOC_NAME.findall(self.text, m.start(), newline):
            closing = re.compile(rf"^\t*{name}\r?$", re.M).search(self.text, end, self.end)
            if not closing:
                return m.end()
            end = closing.end()
        self._region(m.end(), newline, "shell")
        self._add(newline, end, "string")
        return end

    def _on_scalar(self, m):
        newline = self.text.find("\n", m.end(), self.end)
        if newline < 0:
            return m.end()
        self._region(m.end(), newline, "yaml")
        line_start = self.text.rfind("\n", 0, m.start()) + 1
        parent, inner, pos = _indent(self.text[line_start:newline]), None, newline + 1
        while pos < self.end:
            stop = self.text.find("\n", pos, self.end)
            stop = self.end if stop < 0 else stop + 1
            line = self.text[pos:stop]
            if line.strip():
                inner = _indent(line) if inner is None else inner
                if inner <= parent or _indent(line) < inner:
                    break
            pos = stop
        end = pos - 1 if self.text[pos - 1] == "\n" else pos
        self._add(newline, end, "string")
        return end

    def _value_may_start(self, pos):
        spans = len(self.spans)
        while True:
            while pos and self.text[pos - 1].isspace():
                pos -= 1
            spans -= 1
            if spans < 0 or self.spans[spans][1:] != (pos, "comment"):
                break
            pos = self.spans[spans][0]
        before = self.text[max(0, pos - 12):pos]
        if not before or before[-1] in "(,=:[&|?{};*%~^<>":
            return True
        if before[-1] in "+-":
            return before[-2:] not in ("++", "--")
        if before[-1] == "!":
            return not re.search(r"[\w)\]]!$", before)
        return bool(VALUE_FOLLOWS.search(before))

    def _on_slash(self, m):
        literal = REGEX_LITERAL.match(self.text, m.start(), self.end)
        if not literal or not self._value_may_start(m.start()):
            return m.end()
        self._add(m.start(), literal.end(), "string")
        return literal.end()

    def _on_element(self, m):
        if GENERIC_ARROW.match(self.text, m.start()) or not self._value_may_start(m.start()):
            return m.end()
        after = self._attempt(m.start(), lambda: self._markup(m.start(), is_page=False))
        return m.end() if after == NO_END else after

    def _expression(self, pos):
        outer, self.syntax = self.syntax, SYNTAX[self.script]
        after = self._code(pos, "}")
        self.syntax = outer
        return after

    def _page(self):
        front = FRONTMATTER.match(self.text) if self.lang == "astro" else None
        if front:
            self._region(front.start(1), front.end(1), "js")
        self._markup(front.end() if front else 0, is_page=True)

    def _markup(self, pos, is_page):
        depth = 0
        while True:
            m = MARKUP.search(self.text, pos, self.end)
            self._add(pos, m.start() if m else self.end, "text")
            if not m:
                return self.end if is_page else NO_END
            token, start = m.group(), m.start()
            if token == "<!--":
                end = self._find_end("-->", m.end())
                pos = self.end if end == NO_END else end
                self._add(start, pos, "comment")
                continue
            if token[0] == "{":
                pos = self._attempt(start, lambda: self._expression(m.end()))
                if pos == NO_END and not is_page:
                    return NO_END
                pos = m.end() if pos == NO_END else pos
                continue
            self._add(start, m.end(), "text")
            if token.startswith("</"):
                depth, pos = depth - 1, m.end()
            elif token == "<>":
                depth, pos = depth + 1, m.end()
            else:
                pos, closed_itself = self._tag(m.end())
                if pos == NO_END:
                    return self.end if is_page else NO_END
                name = re.match(r"<([\w.:-]+)", token).group(1)
                if self.lang in PAGE_SCRIPTS and name in ("script", "style") and not closed_itself:
                    pos = self._embedded(name, self.text[start:pos], pos)
                elif not closed_itself and name not in VOID_TAGS:
                    depth += 1
            if not is_page and depth <= 0:
                return pos

    def _embedded(self, name, tag, pos):
        end = self.text.find(f"</{name}", pos, self.end)
        end = self.end if end < 0 else end
        style = "scss" if re.search(r"lang=[\"']?(?:scss|less)", tag) else "css"
        self._region(pos, end, style if name == "style" else "js")
        return end

    def _tag(self, pos):
        attribute = SVELTE_ATTRIBUTE if self.lang == "svelte" else ATTRIBUTE
        while True:
            m = TAG.search(self.text, pos, self.end)
            if not m:
                return NO_END, False
            token, start = m.group(), m.start()
            self._add(pos, start, "text")
            if token.endswith(">"):
                self._add(start, m.end(), "text")
                return m.end(), token == "/>"
            if token == "{":
                pos = self._expression(m.end())
                if pos == NO_END:
                    return NO_END, False
            elif token in ("//", "/*"):
                is_comment = self.lang != "svelte" and self.text[start - 1].isspace()
                pos = m.end()
                if is_comment:
                    pos = self._on_line(m) if token == "//" else self._on_block(m)
            else:
                pos = self._string(start, token, attribute[token])


def _indent(line):
    return len(line) - len(line.lstrip())


def _blank_all_but_code(text, spans):
    parts, pos = [], 0
    for start, end, kind in spans:
        blank = re.sub(r"[^\n]", " ", text[start:end])
        if kind == "string":
            blank = re.sub(r"\A[^\n]|[^\n]\Z", '"', blank)
        parts += [text[pos:start], blank]
        pos = end
    return "".join([*parts, text[pos:]])


LOCK_FILE = re.compile(r"(?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|bun\.lockb|go\.sum|Package\.resolved|[^/]*\.lock)$")
VENDORED = re.compile(r"(?:^|/)(?:vendor|third_party|Pods|Carthage)/|\.min\.(?:js|css)$|(?:^|/)gradlew$|(?:^|/)prisma/migrations/")
GENERATED = re.compile(r"@generated\b|\bauto-?generated\b|\bgenerated\b[^\n]*\bdo not (?:edit|modify)"
                       r"|\bdo not (?:edit|modify)\b[^\n]*\bgenerated\b", re.I)
TEST_FOLDER = re.compile(r"(?:^|/)(?:[tT]ests?|__tests__|specs?|e2e|testdata|fixtures|__fixtures__|__mocks__|__snapshots__|androidTest"
                         r"|[tT]est[-_][^/]+|[^/]*[a-z]Tests)/")
TEST_FILE = re.compile(r"^(?:test_[^/]*\.pyi?|conftest\.py|tests?\.(?:py|rs|sh|js|ts|mjs)|.*_test\.\w+|.*\.(?:test|spec|cy|e2e|test-d)\.\w+"
                       r"|.*(?:[a-z0-9]Tests?|[a-z0-9]Spec)\.(?:swift|kt)|.*\.(?:bats|snap))$")
INLINE_TESTS = re.compile(r"^#\[cfg\(test\)\]\s*\n(?:pub\s+)?mod\b", re.M)
HAS_NO_TESTS = float("inf")


def is_test(path):
    folder, name = posixpath.split(path)
    return bool(TEST_FOLDER.search(folder + "/") or TEST_FILE.match(name))


def _language(path, text):
    lang = LANGUAGES.get(posixpath.splitext(path)[1].lower())
    if lang or not text.startswith("#!"):
        return lang
    first_line = text.split("\n", 1)[0]
    return next((name for pattern, name in SHEBANGS if re.search(pattern, first_line)), None)


class Source:
    def __init__(self, path, text):
        self.path, self.text, self.lines = path, text, text.split("\n")
        self.starts = [0]
        for line in self.lines[:-1]:
            self.starts.append(self.starts[-1] + len(line) + 1)
        is_handwritten = not VENDORED.search(path) and not GENERATED.search("\n".join(self.lines[:10]))
        self.lang = _language(path, text) if is_handwritten else None
        spans = Scanner(text, self.lang).spans if self.lang else []
        self.code = _blank_all_but_code(text, spans)
        shebang_end = len(self.lines[0]) if text.startswith("#!") else 0
        self.comments = [(start, end) for start, end, kind in spans if kind == "comment" and start >= shebang_end]
        inline = INLINE_TESTS.search(text) if self.lang == "rust" else None
        first_inline_test = self.line_of(inline.start()) if inline else HAS_NO_TESTS
        self.tests_from = 1 if is_test(path) else first_inline_test

    def line_of(self, offset):
        return bisect.bisect_right(self.starts, offset)

    def code_line(self, number):
        start = self.starts[number - 1]
        return self.code[start:start + len(self.lines[number - 1])]

    def text_by_line(self, start, end):
        numbers = range(self.line_of(start), self.line_of(max(start, end - 1)) + 1)
        return {n: self.text[max(start, self.starts[n - 1]):min(end, self.starts[n - 1] + len(self.lines[n - 1]))].strip() for n in numbers}


Change = namedtuple("Change", "status old path added removed")
Blob = namedtuple("Blob", "sha size")


def _git(top, *args, input=None):
    done = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=top, input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env={**os.environ, "LC_ALL": "C", "GIT_LITERAL_PATHSPECS": "1"})
    if done.returncode:
        raise QualityError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def _top_fork_head(cwd, base):
    top = _git(cwd, "rev-parse", "--show-toplevel").decode().rstrip("\n")
    head = _git(top, "rev-parse", "HEAD").decode().strip()
    return top, _git(top, "merge-base", base, "HEAD").decode().strip(), head


def _regular_files(top, rev):
    files = {}
    for entry in _git(top, "ls-tree", "-r", "-l", "-z", rev).decode(errors="surrogateescape").split("\0")[:-1]:
        meta, path = entry.split("\t", 1)
        mode, _, sha, size = meta.split()
        if mode.startswith("100"):
            files[path] = Blob(sha, int(size))
    return files


def _texts(top, shas):
    raw, pos = _git(top, "cat-file", "--batch", input="".join(f"{sha}\n" for sha in shas).encode()), 0
    for _ in shas:
        header = raw.index(b"\n", pos)
        end = header + 1 + int(raw[pos:header].split()[2])
        body, pos = raw[header + 1:end], end + 1
        yield _text_or_none(body)


def _text_or_none(data):
    if b"\0" in data[:8000]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _unquoted(name):
    return ast.literal_eval(name) if name.startswith('"') else name


def _path_in_header(line):
    name = _unquoted(line[4:].rstrip("\t"))
    return None if name == "/dev/null" else name[2:]


def _changed_lines(patch):
    lines, in_header = {}, False
    for line in patch.split("\n"):
        if line.startswith("diff --git "):
            in_header, old = True, None
        elif in_header and line.startswith("--- "):
            old = _path_in_header(line)
        elif in_header and line.startswith("+++ "):
            added, removed = lines.setdefault(_path_in_header(line) or old, (set(), set()))
        elif line.startswith("@@ "):
            in_header = False
            hunk = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            first_old, count_old, first_new, count_new = (1 if n is None else int(n) for n in hunk.groups())
            removed.update(range(first_old, first_old + count_old))
            added.update(range(first_new, first_new + count_new))
    return lines


def _changes(top, fork, renames=True):
    follow = "-M" if renames else "--no-renames"
    patch = _git(top, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
                 "--inter-hunk-context=0", "-U0", follow, fork, "HEAD")
    lines = _changed_lines(patch.decode(errors="replace"))
    names = _git(top, "diff", "--name-status", "-z", follow, fork, "HEAD").decode(errors="surrogateescape").split("\0")
    fields, changes = iter(names[:-1]), []
    for status in fields:
        old = next(fields)
        path = next(fields) if status[0] in "RC" else old
        changes.append(Change(status[0], old, path, *lines.get(path, (set(), set()))))
    return changes


SUPPRESSION = re.compile(
    r"\b(?:eslint|oxlint|stylelint|ktlint)-disable|\btslint:disable|\bbiome-ignore(?!\s+format)|\bdeno-lint-ignore|@ts-(?:ignore|expect-error|nocheck)"
    r"|\bsvelte-ignore|\bnoqa\b|\btype:\s*ignore|\bpyright:\s*ignore|\bpylint:\s*disable|\bnosec\b|\bnolint\b|\bswiftlint:disable|\bnoinspection\b"
    r"|\bshellcheck\s+disable")
PRAGMA = re.compile(
    r"prettier-ignore|biome-ignore\s+format|dprint-ignore|eslint-(?:enable|env)|@ts-check|@(?:vitest|jest)-environment|@jsx|@vite-ignore"
    r"|[@#]__[A-Z_]+__|webpack[A-Z]\w+:|sourceMappingURL=|(?:istanbul|c8|v8|node:coverage) (?:ignore|disable|enable)|@packageDocumentation|@deprecated"
    r"|^/// ?<(?:reference|amd-)|^/\*\s*(?:GraphQL|HTML|sql|css|glsl|wgsl|language=\w+)\s*\*/$|^/\*\s*(?:globals?|exported) "
    r"|pragma: no (?:cover|branch)|^#\s*(?:fmt:|isort:|ruff:|mypy:|pyright:|flake8:|yapf:|type:|%%|-\*-|vim:|cython:)|^#.*\bcoding[:=]"
    r"|^//go:|^//\s*\+build|^//export |^//line |^//\s*(?:swift-tools-version|swift-format-ignore|swiftformat:|swiftlint:enable|sourcery:|periphery:)"
    r"|^#\s*shellcheck (?:source|shell|enable)|^#\s*(?:yaml-language-server|yamllint|renovate|syntax\s*=)|^#compdef|^#autoload"
    r"|^-->|^--\s*(?:\+goose|\+migrate|migrate:|name:\s*\w+\s+:|atlas:|liquibase|changeset\s+\S+:)|^<!--\s*@component|^// SAFETY:")
PINNED_VERSION = re.compile(r"^#\s*(?:tag=|pin@|ratchet:\S*@?)?v?\d+(?:\.\d+)*\s*$")
SCRIPT_METADATA = re.compile(r"^# /// \w+\r?\n(?:#[^\n]*\n)*?# ///", re.M)
LICENCE = re.compile(r"copyright|\blicen[cs]e|spdx-|all rights reserved|@preserve", re.I)
ISSUE_LINK = re.compile(r"https?://\S*(?:issues?|pull|browse|merge_requests|discussions|rfc|bugs?|crbug|tickets?|forums)\S*\d|\bRFC[ -]?\d{3,5}\b"
                        r"|\b[\w.-]+/[\w.-]+#\d+\b|https?://(?:webkit\.org/b|crbug\.com|bugs\.\S+|openradar\S*)/\S*\d", re.I)
TODO = re.compile(r"\b(?:TODO|FIXME|HACK|XXX)\b")
COMMENT_MARKS = re.compile(r"^\s*(?://+!?|/\*+!?|\*+/?|#+|--+|<!--)\s?|\s*(?:\*/|-->)\s*$")
CODE_LINE = re.compile(r"[;{}]$|^[\w.]+\([^)]*\)$|^[\w.\[\]]+\s*[-+*]?=\s*\S+$"
                       r"|^(?:return|import|from|def|if|for|while|elif|else|await|const|let|var|func|fun|fn)\b.*[:({\[)\],]$")
LINE_MARK = re.compile(r"///|//!|//|#|--")
SILENCED = "Fix what the check complains about instead of silencing it"

DOC_MARKS = {"swift": ("///", "/**"), "kotlin": ("/**",), "rust": ("///", "//!", "/**", "/*!"), "go": ("//", "/*"),
             **{lang: ("/**",) for lang in JS_LIKE}}
JS_PUBLIC = r"(?:export|declare)\b|(?:module\.)?exports\b|(?:interface|type)\s+Props\b"
PUBLIC = {"swift": r"(?:[@\w]+(?:\([^)]*\))?\s+)*(?:public|open)\b", "rust": r"pub\s|macro_rules!",
          "go": r"package\s|(?:(?:func\s+(?:\([^)]*\)\s*)?|type\s+|var\s+|const\s+))?[A-Z]",
          "kotlin": r"(?!(?:[@\w]+\s+)*(?:private|internal)\b)(?:[@\w]+\s+)*"
                    r"(?:fun|class|interface|object|val|var|typealias|constructor|[A-Z][A-Z0-9_]*)\b",
          **{lang: JS_PUBLIC for lang in JS_LIKE}}
PUBLIC_OWNER = {"swift": r"(?:@\w+\s+)*public\s+(?:indirect\s+)?(?:extension|protocol|enum)\b",
                "rust": r"pub\s+(?:unsafe\s+)?(?:enum|trait|struct|union)\b", "go": r"type\s+[A-Z]|(?:const|var)\s*\(",
                "kotlin": r"(?!)", **{lang: JS_PUBLIC for lang in JS_LIKE}}
TYPE_LINE = re.compile(r"(?:[@\w]+\s+)*(?:class|interface|enum|object|struct|trait|impl|protocol|extension|namespace|module|type)\b")
FUNCTION_LINE = re.compile(r"\b(?:func|fun|fn|function|init|constructor)\b|=>\s*[{(]?$|\)\s*(?::[^={]+)?\{$")
HIDDEN_MEMBER = re.compile(r"(?:private|protected|fileprivate|internal)\b|#\w")
ANNOTATION_LINE = re.compile(r"\s*(?:@\w[\w.]*(?:\(.*\))?|#\[.*\])\s*$")
READS_DOCS_AT_RUNTIME = re.compile(r"\b(?:clap|schemars)\b")

Block = namedtuple("Block", "first last start text fresh alone")
Hit = namedtuple("Hit", "rule level file line last text shown")


def _enclosing_lines(source, number):
    limit, wants_opener, owners = _indent(source.lines[number - 1]), False, []
    for n in range(number - 1, 0, -1):
        line = source.code_line(n)
        stripped = line.strip()
        is_outer = _indent(line) < limit or (wants_opener and _indent(line) == limit)
        if not stripped or not is_outer:
            continue
        limit, wants_opener = _indent(line), stripped[0] in ")]}>"
        if not wants_opener:
            owners.append(stripped)
        if limit == 0 and not wants_opener:
            break
    return owners


def _documents_public_api(source, block):
    marks = DOC_MARKS.get(source.lang)
    if not marks or not block.alone or not block.text.startswith(marks):
        return False
    if block.text.startswith(("//!", "/*!")) or source.path.endswith(".d.ts"):
        return True
    if source.lang == "rust" and READS_DOCS_AT_RUNTIME.search(source.code):
        return True
    has_js_types = source.path.endswith((".js", ".mjs", ".cjs", ".jsx")) and re.search(r"@\w+\s*\{", block.text)
    if has_js_types:
        return True
    number = block.last + 1
    while number <= len(source.lines) and ANNOTATION_LINE.match(source.lines[number - 1]):
        number += 1
    if number > len(source.lines) or not source.lines[number - 1].strip():
        return False
    line, owners = source.lines[number - 1].strip(), _enclosing_lines(source, number)
    if any(FUNCTION_LINE.search(o) and not TYPE_LINE.match(o) for o in owners):
        return False
    if re.match(PUBLIC[source.lang], line) and (source.lang != "go" or not owners):
        return True
    is_member = bool(owners) and re.match(PUBLIC_OWNER[source.lang], owners[-1])
    is_visible = line[0].isupper() if source.lang == "go" else not HIDDEN_MEMBER.match(line)
    return bool(is_member and is_visible)


def _is_pragma(source, start, text):
    if PRAGMA.search(text):
        return True
    line = source.lines[source.line_of(start) - 1]
    if source.lang == "yaml" and PINNED_VERSION.match(text) and "@" in line:
        return True
    is_c_preamble = source.lang == "go" and re.match(r"\s*import \"C\"", source.text[start + len(text):])
    in_metadata = source.lang == "python" and any(m.start() <= start < m.end() for m in SCRIPT_METADATA.finditer(source.text))
    return bool(is_c_preamble or in_metadata)


def _looks_like_code(text):
    lines = [line for line in (COMMENT_MARKS.sub("", raw).strip() for raw in text.split("\n")) if line]
    return bool(lines) and sum(bool(CODE_LINE.search(line)) for line in lines) * 2 > len(lines)


def _line_mark(text):
    mark = LINE_MARK.match(text)
    return mark.group() if mark else None


def _join_stacked_line_comments(blocks):
    joined = []
    for block in blocks:
        above = joined[-1] if joined else None
        belongs_to_above = (above and above.alone and block.alone and above.last + 1 == block.first
                            and _line_mark(block.text) and _line_mark(above.text) == _line_mark(block.text))
        if belongs_to_above:
            joined[-1] = above._replace(last=block.last, text=f"{above.text}\n{block.text}", fresh=above.fresh + block.fresh)
        else:
            joined.append(block)
    return joined


def _stands_alone(source, start, end):
    line_start = source.text.rfind("\n", 0, start) + 1
    line_end = source.text.find("\n", end)
    after = source.text[end:line_end if line_end >= 0 else len(source.text)]
    return not (source.text[line_start:start] + after).strip()


def _comment_hits(source, added, moved):
    blocks = []
    for start, end in source.comments:
        by_line, text = source.text_by_line(start, end), source.text[start:end].strip()
        fresh = [n for n, part in by_line.items() if n in added and part and not _take(moved, part)]
        if SUPPRESSION.search(text):
            is_type_assertion = "@ts-expect-error" in text and ".test-d." in source.path
            if fresh and not is_type_assertion:
                yield Hit("suppression", "stop", source.path, fresh[0], max(by_line), SILENCED, text.split("\n")[0])
        elif not _is_pragma(source, start, text):
            blocks.append(Block(min(by_line), max(by_line), start, text, fresh, _stands_alone(source, start, end)))
    for block in _join_stacked_line_comments(blocks):
        if block.fresh:
            yield from _block_hits(source, block)


def _block_hits(source, block):
    is_at_top = not source.code[:block.start].strip()
    is_licence = LICENCE.search(block.text) and (is_at_top or "spdx-" in block.text.lower())
    if is_licence or ISSUE_LINK.search(block.text):
        return
    shown = source.lines[block.fresh[0] - 1].strip() if block.alone else block.text.split("\n")[0]
    hit = Hit("comment", "stop", source.path, block.fresh[0], block.last, "Delete this comment, or make a name, a type or a test say it", shown)
    unfinished = next((n for n in block.fresh if TODO.search(source.lines[n - 1])), None)
    if unfinished:
        yield hit._replace(rule="todo", line=unfinished, text="Do it now, or leave it out and name it in the report",
                           shown=source.lines[unfinished - 1].strip())
    elif _documents_public_api(source, block):
        return
    elif _looks_like_code(block.text):
        yield hit._replace(rule="dead-code", text="Delete commented-out code; git remembers it")
    else:
        yield hit


CodeRule = namedtuple("CodeRule", "rule level langs where pattern text")

SUITES = r"(?<![\w.$])(?:it|test|describe|context|suite|specify|bench)(?:\.\w+)*"
DISABLED = "Fix this test or delete it; a disabled test protects nothing"
SWALLOWED = "Handle this error or let it rise; nobody will ever see it here"
DEBUG = "Remove this if it is left over from debugging"
UNTYPED = "Give this its real type; `any` switches the checker off for everything it touches"
TERNARY = "Give the steps names, or use a plain if"
FIXED_WAIT = "Wait for the event itself; a fixed sleep is slow and flaky"
CODE_RULES = [CodeRule(rule, level, langs, where, re.compile(pattern, re.M), text) for rule, level, langs, where, pattern, text in (
    ("suppression", "stop", ("kotlin",), "all", r"@(?:file:)?Suppress(?:Lint|Warnings)?\s*\(", SILENCED),
    ("suppression", "stop", ("rust",), "all", r"#!?\[allow\(", SILENCED),
    ("disabled-test", "stop", JS_LIKE, "tests", SUITES + r"\.only(?:\.\w+)*\s*\(", "Remove `.only`; it switches off every other test"),
    ("disabled-test", "stop", JS_LIKE, "tests",
     SUITES + r"\.(?:skip|fixme)(?:\.\w+\s*\(|\s*\(\s*[\")])|(?<![\w.$])(?:xit|xtest|xdescribe|fit|fdescribe)\s*\(", DISABLED),
    ("disabled-test", "look", JS_LIKE, "tests", SUITES + r"\.(?:skip|fixme)\s*\(\s*[^\s\")]", "This test is skipped under a condition; is the condition right?"),
    ("disabled-test", "stop", ("python",), "tests", r"@(?:unittest\.)?skip\b|@(?:pytest\.)?mark\.skip\b", DISABLED),
    ("disabled-test", "look", ("python",), "tests", r"\bpytest\.skip\(|\.skipTest\(|\bmark\.xfail\b", "This test may be skipped or may fail unseen; is that right?"),
    ("disabled-test", "stop", ("swift",), "tests", r"@(?:Test|Suite)\([^\n]*\.disabled\(", DISABLED),
    ("disabled-test", "stop", ("kotlin",), "tests", r"@(?:Ignore|Disabled)\b", DISABLED),
    ("disabled-test", "stop", ("rust",), "all", r"#\[ignore\b", DISABLED),
    ("disabled-test", "look", ("go", "swift"), "tests", r"\bt\.Skip(?:f|Now)?\(|\bthrow XCTSkip\(", "This test may be skipped unseen; is that right?"),
    ("empty-catch", "stop", (*JS_LIKE, "kotlin", "swift"), "all", r"\bcatch\b[ \t]*(?:\([^)\n]*\)|[^{\n(]*)?\s*\{\s*\}", SWALLOWED),
    ("empty-catch", "stop", JS_LIKE, "all", r"\.catch\(\s*(?:async\s+)?(?:\(\s*\w*\s*\)|\w+)\s*=>\s*\{\s*\}\s*\)", SWALLOWED),
    ("empty-catch", "stop", ("python",), "all", r"^[ \t]*except\b[^:]*:\s*(?:pass|\.\.\.)\s*?$|\bsuppress\(\s*(?:Base)?Exception\b", SWALLOWED),
    ("empty-catch", "stop", ("go",), "all", r"\berr != nil \{\s*\}", SWALLOWED),
    ("empty-catch", "stop", ("rust",), "all", r"\bErr\(_\w*\)\s*=>\s*(?:\{\s*\}|\(\))", SWALLOWED),
    ("any", "look", JS_LIKE, "all", r"\bas\s+any\b|:\s*any\b(?![ \t]*[\w(.:])|<any>", UNTYPED),
    ("force-unwrap", "look", ("swift",), "source", r"^(?!.*\b(?:var|let)\s+\w+\s*:[^=\n]*!).*?(?:[\w)\]]!(?!=)|\b(?:try|as)!)",
     "This crashes when the value is missing; unwrap it"),
    ("debug", "look", JS_LIKE, "all", r"^\s*debugger\b", DEBUG),
    ("debug", "look", JS_LIKE, "program", r"\bconsole\.(?:log|debug|dir|trace|table)\(", DEBUG),
    ("debug", "look", ("python",), "all", r"(?<![\w.])breakpoint\(\)|\bi?pdb\.set_trace\(", DEBUG),
    ("debug", "look", ("python", "swift", "kotlin"), "program", r"(?<![\w.])(?:print|println|debugPrint|dump)\(", DEBUG),
    ("debug", "look", ("rust",), "all", r"\bdbg!\(", DEBUG),
    ("sleep-in-test", "look", ("python", *JS_LIKE, "swift", "kotlin", "go", "rust"), "tests",
     r"(?i:(?<![a-z])sleep)\((?!\s*0\s*\))|\bTask\.sleep\b|\bwaitForTimeout\(|\bsetTimeout\(\s*(?:r|res|resolve|done)\s*,(?!\s*0\s*\))", FIXED_WAIT),
    ("sleep-in-test", "look", ("shell",), "tests", r"^\s*sleep\s+[\d.]", FIXED_WAIT),
    ("nested-ternary", "look", ("python",), "all", r"^(?!\s*(?:if|elif|while)\b)(?!.*\bfor\b).*\bif\b.*\belse\b.*\bif\b.*\belse\b", TERNARY),
)]
TYPESCRIPT = (".ts", ".tsx", ".mts", ".cts")
SCRIPT_FOLDER = re.compile(r"(?:^|/)(?:scripts?|bin|tools?|cli)/|(?:^|/)cli\.\w+$")
PRINTS_ON_PURPOSE = re.compile(r"__main__|\bargparse\b|\bclick\b|\btyper\b|\bsys\.argv\b|\bprocess\.argv\b|\bCommandLine\.arguments\b|\bfun main\(")
TERNARY_TOKEN = re.compile(r"(?<=\s)\?(?=\s)|[(){}\[\],;\n]")


def _applies(rule, source, number):
    if rule.rule == "any" and not source.path.endswith((*TYPESCRIPT, ".svelte", ".astro")):
        return False
    if rule.where == "tests":
        return number >= source.tests_from
    if rule.where == "source":
        return number < source.tests_from
    if rule.where == "program":
        is_script = source.text.startswith("#!") or SCRIPT_FOLDER.search(source.path) or PRINTS_ON_PURPOSE.search(source.text)
        return number < source.tests_from and not is_script
    return True


def _code_hits(source, written):
    found = [(rule.rule, rule.level, m.start(), m.end(), rule.text) for rule in CODE_RULES if source.lang in rule.langs
             for m in rule.pattern.finditer(source.code) if _applies(rule, source, source.line_of(m.end() - 1))]
    if source.lang in (*JS_LIKE, "swift"):
        found += [("nested-ternary", "look", at, at + 1, TERNARY) for at in _nested_ternaries(source.code)]
    for rule, level, start, end, text in found:
        matched = source.code[start:end]
        first, last = source.line_of(start + _indent(matched)), source.line_of(start + len(matched.rstrip()) - 1)
        touched = [n for n in range(first, last + 1) if n in written]
        if touched:
            yield Hit(rule, level, source.path, touched[0], last, text, source.lines[touched[0] - 1].strip())


def _nested_ternaries(code):
    expressions = [{"start": 0, "ternaries": 0}]
    for m in TERNARY_TOKEN.finditer(code):
        token, pos, current = m.group(), m.start(), expressions[-1]
        if token == "?":
            is_conditional_type = re.search(r"\bextends\b", code[current["start"]:pos])
            if not is_conditional_type:
                current["ternaries"] += 1
                if current["ternaries"] == 2:
                    yield pos
        elif token in "([{":
            is_group = token == "(" and not re.search(r"[\w)\]]\s*$", code[max(0, pos - 40):pos])
            expressions.append({"start": pos, "ternaries": min(current["ternaries"], 1) if is_group else 0})
        elif token in ")]}":
            if len(expressions) > 1:
                expressions.pop()
        elif token != "\n" or not _continues_after(code, pos):
            expressions[-1] = {"start": pos, "ternaries": 0}


def _continues_after(code, newline):
    before, after = code[max(0, newline - 200):newline].rstrip()[-1:], code[newline:newline + 400].lstrip()[:1]
    return (before and before in "?:=&|(+") or (after and after in "?:.&|+")


PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----(?:\\[nr]|[\s\"'+,])*(?:Proc-Type[^\n]*\s+DEK-Info[^\n]*\s+)?[A-Za-z0-9+/=]{40,}")
TOKEN = re.compile(r"\b(?:(?:AKIA|ASIA)[0-9A-Z]{16}(?<!EXAMPLE)|gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w{60,}|glpat-[\w-]{20,}|xox[abprs]-\d+-[\w-]{20,}"
                   r"|[sr]k_live_[A-Za-z0-9]{20,}|sk-(?:ant|proj)-[\w-]{20,})\b")
FEWEST_CHARACTERS_IN_A_REAL_TOKEN = 9
JWT = re.compile(r"\beyJ[\w-]{10,}\.(eyJ[\w-]{10,})\.[\w-]{10,}")
LOGIN_IN_URL = re.compile(r"\b[a-z][a-z0-9+]*://[^\s:/@\"'$<{]+:(?!pass(?:word)?@|postgres@|secret@)[^\s:/@\"'$<{*]{6,}@"
                          r"(?!localhost|127\.|0\.0\.0\.0|example\.|host\b|db\b)")
PUBLIC_GOOGLE_KEY = re.compile(r"\bAIza[0-9A-Za-z_-]{35}")
HOME_PATH = re.compile(r"(?:(?<![\w/.}~$-])|(?<=file://))(?:/Users/([A-Za-z][\w.-]*)/"
                       r"|/home/([a-z][\w.-]*)/(?=\.[a-z]|(?:projects?|code|src|work|workspace|dev|repos?|git|dotfiles|go|bin|Documents|Downloads|Desktop)\b)"
                       r"|[A-Z]:\\{1,2}Users\\{1,2}(\w[\w.-]*)\\)")
NOBODY = frozenset("you me user username name yourname your-name your_name someone alice bob john jane test foo example shared runner node app ubuntu "
                   "vscode admin xxx".split())
SECRET = "Git never forgets a secret. Remove it, and say in the report that it needs to be replaced"
KEY_FILE = re.compile(r"(?:^|/)(?:id_(?:rsa|dsa|ecdsa|ed25519)|[^/]*\.(?:p8|p12|pfx)|(?!debug\.)[^/]*\.(?:jks|keystore))$")
ENV_FILE = re.compile(r"(?:^|/)\.env(?:\.(?!.*(?:example|sample|template|dist|defaults|schema)$)[^/]+)?$")
BUILD_FOLDER = re.compile(r"(?:^|/)(node_modules|__pycache__|DerivedData|\.next|\.nuxt|\.svelte-kit|\.astro|\.turbo|\.gradle|\.build|\.venv|venv|xcuserdata"
                          r"|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.parcel-cache|dist|build|out|target)/")
MAYBE_BUILD = ("build", "out", "target")
BUILD_FILE = re.compile(r"\.(?:pyc|class|o|tsbuildinfo|xcuserstate|ipa|apk|aab|(?:js|css)\.map)$|(?:^|/)(?:\.DS_Store|lcov\.info|coverage-final\.json)$")
NOT_IN_GIT = "Build output does not belong in git; add it to .gitignore"
AGENT_PROSE = re.compile(r"(?:^|/)(?:AGENTS|CLAUDE|GEMINI)(?:\.local)?\.md$|(?:^|/)\.cursor/rules/|(?:^|/)\.cursorrules$|(?:^|/)copilot-instructions\.md$")
PRODUCT_PROSE = re.compile(r"(?:^|/)(?:\.changeset|content|posts|blog)/")


def _is_supabase_service_key(payload):
    try:
        claims = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
    except ValueError:
        return False
    is_public_demo = b"supabase-demo" in claims
    return b'"service_role"' in claims and not is_public_demo


def _raw_findings(source):
    for m in PRIVATE_KEY.finditer(source.text):
        yield m, "secret", "stop", SECRET, "a private key"
    for m in TOKEN.finditer(source.text):
        if len(set(m.group())) >= FEWEST_CHARACTERS_IN_A_REAL_TOKEN:
            yield m, "secret", "stop", SECRET, f"{m.group()[:6]}…"
    for m in JWT.finditer(source.text):
        if _is_supabase_service_key(m.group(1)):
            yield m, "secret", "stop", SECRET, "a Supabase service_role key"
    for m in LOGIN_IN_URL.finditer(source.text):
        yield m, "secret", "look", "This address holds a password; is it a real one?", "a login in an address"
    for m in PUBLIC_GOOGLE_KEY.finditer(source.text):
        yield m, "secret", "look", "A Google key; fine only when it is meant to be public, as in a Firebase web config", f"{m.group()[:6]}…"
    for m in HOME_PATH.finditer(source.text):
        user = next(filter(None, m.groups())).lower()
        if user not in NOBODY:
            level = "look" if source.line_of(m.start()) >= source.tests_from else "stop"
            yield m, "home-path", level, "This path exists on one computer only; make it relative or configurable", m.group()


def _raw_hits(source, written):
    for m, rule, level, text, shown in _raw_findings(source):
        first, last = source.line_of(m.start()), source.line_of(m.end() - 1)
        touched = [n for n in range(first, last + 1) if n in written]
        if touched:
            yield Hit(rule, level, source.path, touched[0], last, text, shown)


def _build_hit(path, base_files):
    folder = BUILD_FOLDER.search(path)
    if folder:
        place = path[:folder.end()]
        if any(known.startswith(place) for known in base_files):
            return None
        if folder.group(1) in MAYBE_BUILD:
            return Hit("build-output", "look", place, 1, 1, "Is this folder build output? Then it belongs in .gitignore", place)
        return Hit("build-output", "stop", place, 1, 1, NOT_IN_GIT, place)
    if BUILD_FILE.search(path):
        return Hit("build-output", "stop", path, 1, 1, NOT_IN_GIT, path)
    return None


def _file_hits(change, head_files, base_files):
    path, size = change.path, head_files[change.path].size
    is_new = change.status == "A"
    if is_new and ENV_FILE.search(path):
        yield Hit("secret", "stop", path, 1, 1, "Keep .env files out of git; commit a .env.example without values", path)
    if is_new and KEY_FILE.search(path):
        yield Hit("secret", "stop", path, 1, 1, "Keep private keys out of git", path)
    was_small = change.old not in base_files or base_files[change.old].size <= MAX_FILE_BYTES
    if size > MAX_FILE_BYTES and was_small and not LOCK_FILE.search(path):
        yield Hit("big-file", "stop", path, 1, 1, f"This file is {size // 1024} KB; the limit is {MAX_FILE_BYTES // 1024} KB", path)
    grows = len(change.added) > len(change.removed)
    if AGENT_PROSE.search(path) and grows:
        first = min(change.added)
        yield Hit("prose", "look", path, first, first, "Every agent reads this in every session; could a type, a lint or a test say it instead?", path)
    elif is_new and path.endswith((".md", ".mdx")) and not PRODUCT_PROSE.search(path):
        yield Hit("prose", "look", path, 1, 1, "A new document goes stale; does anyone need it, and could the code say it instead?", path)


IMPORT_LINE = re.compile(r"(?:import|from|use|package|#include)\b|export\s*[{*]")


def _solid_lines(text):
    return [(n, line.strip()) for n, line in enumerate(text.split("\n"), 1) if line.strip()]


def _telling_blocks(solid):
    for i in range(len(solid) - COPY_LINES + 1):
        block = [line for _, line in solid[i:i + COPY_LINES]]
        telling = sum(bool(re.search(r"\w{2}", line)) and not IMPORT_LINE.match(line) for line in block)
        if telling >= COPY_LINES * 2 // 3:
            yield i, "\n".join(block)


def _copy_hits(top, head_files, sources):
    wanted, langs = {}, set()
    for source, written in sources:
        solid = _solid_lines(source.text) if source.lang and len(written) >= COPY_LINES else []
        for i, block in _telling_blocks(solid):
            if all(n in written for n, _ in solid[i:i + COPY_LINES]):
                wanted.setdefault(block, []).append((source.path, solid[i][0], i, solid[i + COPY_LINES - 1][0]))
                langs.add(source.lang)
    if not wanted:
        return
    openings = {block.split("\n", 1)[0] for block in wanted}
    pool = [path for path, blob in head_files.items() if blob.size <= MAX_FILE_BYTES and LANGUAGES.get(posixpath.splitext(path)[1].lower()) in langs
            and not VENDORED.search(path) and not BUILD_FOLDER.search(path)]
    twins = {}
    for path, text in zip(pool, _texts(top, [head_files[p].sha for p in pool])):
        solid = _solid_lines(text or "")
        for i in range(len(solid) - COPY_LINES + 1):
            if solid[i][1] in openings:
                for spot in wanted.get("\n".join(line for _, line in solid[i:i + COPY_LINES]), ()):
                    twins.setdefault(spot, []).append((path, solid[i][0]))
    yield from _one_hit_per_run(twins, {source.path: written for source, written in sources})


def _one_hit_per_run(twins, written):
    hits, previous = [], None
    for path, line, index, last in sorted(twins):
        others = [(p, n) for p, n in twins[(path, line, index, last)]
                  if (p != path or n + COPY_LINES <= line or n > last) and (n not in written.get(p, ()) or (p, n) < (path, line))]
        if not others:
            continue
        if previous == (path, index - 1):
            hits[-1] = hits[-1]._replace(last=last)
        else:
            hits.append(Hit("copy", "look", path, line, last, "", f"{others[0][0]}:{others[0][1]}"))
        previous = path, index
    return [hit._replace(text=f"Lines {hit.line} to {hit.last} also stand elsewhere; use one of them for both") for hit in hits]


CANNOT_BE_KEPT = ("secret", "build-output", "home-path")


def _take(counter, key):
    if counter[key] <= 0:
        return False
    counter[key] -= 1
    return True


def _read_keeps():
    folder, worker = os.environ.get("OD_DIR"), os.environ.get("OD_WORKER")
    path = os.path.join(folder, "reports", f"{worker}.keeps.json") if folder and worker else ""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _judge(hits, keeps):
    findings, used = {}, []
    for hit in sorted(set(hits), key=lambda h: (h.file, h.line, h.rule, h.level != "stop")):
        key = hit.file, hit.line, hit.rule
        if key in findings:
            continue
        shown = hit.shown if len(hit.shown) <= 100 else f"{hit.shown[:99]}…"
        level, text = hit.level, f"{hit.text}: {shown}"
        keep = next((k for k in keeps if posixpath.normpath(k["file"]) == hit.file and hit.line <= int(k["line"]) <= hit.last), None)
        if keep and level == "stop" and hit.rule not in CANNOT_BE_KEPT:
            level, text = "look", f"{text} (the author wants to keep it: {keep['why']})"
            used.append({"file": hit.file, "line": int(keep["line"]), "why": keep["why"]})
        findings[key] = {"rule": hit.rule, "file": hit.file, "line": hit.line, "text": text, "level": level}
    return list(findings.values()), used


def _removed_comments_and_lines(top, changes, base_files):
    comments, lines = Counter(), Counter()
    touched = [c for c in changes if c.removed and c.old in base_files and base_files[c.old].size <= MAX_SCAN_BYTES]
    for change, text in zip(touched, _texts(top, [base_files[c.old].sha for c in touched])):
        if text is None:
            continue
        old = Source(change.old, text)
        lines.update(old.lines[n - 1].strip() for n in change.removed if n <= len(old.lines))
        for start, end in old.comments:
            comments.update(part for n, part in old.text_by_line(start, end).items() if n in change.removed)
    return comments, lines


def run_gate(cwd, base):
    top, fork, head = _top_fork_head(cwd, base)
    _restore_after_a_kill(top)
    changes = _changes(top, fork)
    head_files, base_files = _regular_files(top, head), _regular_files(top, fork)
    moved_comments, moved_lines = _removed_comments_and_lines(top, changes, base_files)
    hits, readable = [], []
    for change in changes:
        if change.path not in head_files:
            continue
        build = _build_hit(change.path, base_files) if change.status == "A" else None
        if build:
            hits.append(build)
            if build.level == "stop":
                continue
        hits += _file_hits(change, head_files, base_files)
        if change.added and head_files[change.path].size <= MAX_SCAN_BYTES and not LOCK_FILE.search(change.path):
            readable.append(change)
    sources = []
    for change, text in zip(readable, _texts(top, [head_files[c.path].sha for c in readable])):
        if text is None:
            continue
        source = Source(change.path, text)
        written = {n for n in sorted(change.added) if not _take(moved_lines, source.lines[n - 1].strip())}
        hits += [*_comment_hits(source, change.added, moved_comments), *_code_hits(source, written), *_raw_hits(source, written)]
        sources.append((source, written))
    hits += _copy_hits(top, head_files, sources)
    findings, keeps = _judge(hits, _read_keeps())
    return {"head": head, "base": fork, "ok": not any(f["level"] == "stop" for f in findings), "findings": findings, "keeps": keeps}


Mutant = namedtuple("Mutant", "path line text before after")
FLIPS = {"<": "<=", ">": ">=", "<=": "<", ">=": ">", "==": "!=", "!=": "==", "===": "!==", "!==": "===", "&&": "||", "||": "&&",
         "true": "false", "false": "true", "True": "False", "False": "True", "and": "or", "or": "and", "is": "is not", "is not": "is",
         "not in": "in", "-eq": "-ne", "-ne": "-eq", "-lt": "-le", "-le": "-lt", "-gt": "-ge", "-ge": "-gt", "+": "-", "-": "+",
         "+=": "-=", "-=": "+="}
OPPOSITES = {"<": ">=", ">": "<=", "<=": ">", ">=": "<", "-lt": "-ge", "-ge": "-lt", "-gt": "-le", "-le": "-gt"}
ARITHMETIC = ("+", "-", "+=", "-=")
SYMBOLS = r"(?<=\s)(?:===|!==|==|!=|<=|>=|&&|\|\||\+=|-=|[<>+-])(?=\s)|\b(?:true|false)\b"
FLIPPABLE = {"python": r"(?<=\s)(?:==|!=|<=|>=|\+=|-=|[<>+-]|and|or|is not|is|not in)(?=\s)|\b(?:True|False)\b",
             "shell": r"(?<=\s)(?:==|!=|&&|\|\||-eq|-ne|-lt|-le|-gt|-ge)(?=\s)",
             **{lang: SYMBOLS for lang in (*JS_LIKE, "swift", "kotlin", "go", "rust")}}
NOT_LOGIC = re.compile(r"\s*(?:(?:import|from|use|package|typealias)\b|@|#\[|(?:export\s+)?(?:declare\s+)?(?:type|interface)\s+\w|export\s*[{*]|if __name__)")
RETURN = re.compile(r"\breturn[ \t]+(\S.*?)[ \t]*;?[ \t]*\r?$")
HAS_LEFT_SIDE = re.compile(r"[\w)\]}\"?]$")
STARTS_AN_OPERAND = re.compile(r"\b(?:move|return)$")
ALREADY_NOTHING = ("None", "undefined", "null", "True", "False", "true", "false")


def _faults_that_fit(source, number):
    line = source.code_line(number)
    if source.lang not in FLIPPABLE or NOT_LOGIC.match(line):
        return []
    subtle, blunt, arithmetic = [], [], []
    for m in re.finditer(FLIPPABLE[source.lang], line):
        token, at = m.group(), source.starts[number - 1] + m.start()
        left = source.code[max(0, at - 200):at].rstrip()
        is_constant = token.lower() in ("true", "false")
        is_operator = HAS_LEFT_SIDE.search(left) and not STARTS_AN_OPERAND.search(left)
        if not is_constant and not is_operator:
            continue
        if token not in ARITHMETIC:
            subtle.append((m.start(), m.end(), FLIPS[token]))
        elif '"' not in line and "[" not in line:
            arithmetic.append((m.start(), m.end(), FLIPS[token]))
        if token in OPPOSITES:
            blunt.append((m.start(), m.end(), OPPOSITES[token]))
    return subtle + _other_return_value(source, number, line) + blunt + arithmetic


def _other_return_value(source, number, line):
    m = RETURN.search(line)
    if not m:
        return []
    value = m.group(1)
    next_code = source.code[source.starts[number - 1] + len(line):][:200].lstrip()[:1]
    is_balanced = all(value.count(a) == value.count(b) for a, b in ("()", "[]", "{}"))
    ends_here = ";" not in value and value[-1] not in ",\\=&|+" and (source.lang == "python" or not next_code or next_code not in ".?:&|+-*/")
    if not is_balanced or not ends_here or value in ALREADY_NOTHING:
        return []
    if value.isdigit():
        return [(*m.span(1), str(int(value) + 1))]
    if source.lang == "python":
        return [(*m.span(1), "None")]
    if source.lang in JS_LIKE:
        return [(*m.span(1), "(undefined as any)" if source.path.endswith(TYPESCRIPT) else "undefined")]
    return []


def _evenly(items, count):
    return [items[i * len(items) // count] for i in range(count)]


def _spread_over_files(per_file, count):
    shares = Counter()
    while sum(shares.values()) < count:
        unfinished = [path for path, items in per_file.items() if shares[path] < len(items)]
        if not unfinished:
            break
        for path in unfinished[:count - sum(shares.values())]:
            shares[path] += 1
    return [item for path, items in per_file.items() for item in _evenly(items, shares[path])]


def _mutants(sources, count):
    faults = {source.path: [(source, n, _faults_that_fit(source, n)) for n in sorted(added) if n < source.tests_from] for source, added in sources}
    picked, depth = [], 0
    while len(picked) < count:
        choices = {path: [(source, n, fits[depth]) for source, n, fits in lines if len(fits) > depth] for path, lines in faults.items()}
        if not any(choices.values()):
            break
        picked += _spread_over_files(choices, count - len(picked))
        depth += 1
    return [_mutant(*choice) for choice in picked]


def _mutant(source, number, fault):
    start, (first, last, replacement) = source.starts[number - 1], fault
    line = source.lines[number - 1]
    changed = line[:first] + replacement + line[last:]
    text = source.text[:start] + changed + source.text[start + len(line):]
    return Mutant(source.path, number, text, line.strip(), changed.strip())


DEFINITION = re.compile(
    r"^[ \t]*(?:[@\w]+(?:\([^)\n]*\))?[ \t]+)*?(?:def|func|fun|fn|function\*?)[ \t]+(?:\([^)\n]*\)[ \t]*)?(?:[A-Za-z_]\w*\.)?([A-Za-z_]\w*)"
    r"|^[ \t]*(?:[@\w]+[ \t]+)*?(?:const|let|var|val)[ \t]+([A-Za-z_]\w*)"
    r"|^[ \t]+(?:(?:async|static|get|set|public|private|protected|override)[ \t]+)*(?!(?:if|for|while|switch|catch|with)\b)([A-Za-z_]\w*)"
    r"[ \t]*\([^)\n]*\)[^;{\n]*\{[ \t]*\r?$"
    r"|^([A-Za-z_]\w*)[ \t]*\(\)[ \t]*\{", re.M)
TEST_AFFIX = re.compile(r"^test_|[._-]?(?:tests?|spec)$", re.I)
NAMED_AFTER_FOLDER = ("index", "mod", "lib", "__init__")


def _definitions(text):
    for m in DEFINITION.finditer(text):
        yield m.group(m.lastindex), text.count("\n", 0, m.start(m.lastindex)) + 1


def _family(path):
    lang = LANGUAGES.get(posixpath.splitext(path)[1].lower())
    return "js" if lang in JS_LIKE else lang


def _module_name(path):
    folder, name = posixpath.split(path)
    stem = name.split(".", 1)[0]
    return posixpath.basename(folder) if stem in NAMED_AFTER_FOLDER and folder else stem


def _lines_of_definition(source, first):
    indent, last = _indent(source.lines[first - 1]), first
    for n in range(first + 1, len(source.lines) + 1):
        code = source.code_line(n)
        ends_before = code.strip() and _indent(code) <= indent and code.strip()[0] not in ")]}"
        if ends_before:
            break
        last = n
    return range(first, last + 1)


def _code_under_test(top, head_files, tests):
    families = {_family(test.path) for test, _ in tests} - {None}
    pool = [path for path, blob in head_files.items() if _family(path) in families and _is_product(path) and blob.size <= MAX_FILE_BYTES
            and not VENDORED.search(path) and not BUILD_FOLDER.search(path)]
    texts = dict(zip(pool, _texts(top, [head_files[path].sha for path in pool])))
    places = {}
    for path, text in texts.items():
        for name, line in _definitions(text or ""):
            places.setdefault((_family(path), name), []).append((path, line))
    covered = {}
    for test, added in tests:
        used = {name for n in added if n >= test.tests_from for name in re.findall(r"[A-Za-z_]\w+", test.code_line(n))}
        own = {name for name, line in _definitions(test.code) if line >= test.tests_from}
        test_name = TEST_AFFIX.sub("", posixpath.basename(test.path).split(".", 1)[0])
        mentioned = {test_name, _module_name(test.path), *re.findall(r"\w+", test.text), *re.findall(r"[\w-]+", test.text)}
        for name in used - own:
            found = places.get((_family(test.path), name), [])
            nearby = [(path, line) for path, line in found if _module_name(path) in mentioned]
            is_unambiguous = len({path for path, _ in found}) == 1
            for path, line in nearby or (found if is_unambiguous else []):
                covered.setdefault(path, set()).add(line)
    sources = [Source(path, texts[path]) for path in sorted(covered)]
    return [(source, {n for first in covered[source.path] for n in _lines_of_definition(source, first)}) for source in sources]


SETUP_FILE = re.compile(r"(?:^|/)(?:package\.json|tsconfig[^/]*\.json|pyproject\.toml|setup\.(?:cfg|py)|pytest\.ini|tox\.ini|Cargo\.toml|go\.mod|Package\.swift"
                        r"|Makefile|\.gitignore|[^/]*\.gradle(?:\.kts)?|[^/]*\.config\.\w+|[^/]*\.(?:md|mdx|pbxproj|xcscheme|xctestplan))$|^\.github/")


def _is_product(path):
    return not (is_test(path) or SETUP_FILE.search(path) or LOCK_FILE.search(path))


def _uncommitted(top):
    entries = _git(top, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all").decode(errors="surrogateescape").split("\0")
    return [(entry[:2], entry[3:]) for entry in entries if entry]


def _untracked_folders(top):
    announced = "Would remove "
    names = [_unquoted(line[len(announced):]) for line in _git(top, "clean", "-n", "-d").decode(errors="surrogateescape").split("\n")
             if line.startswith(announced)]
    return {folder for name in names if name.endswith("/") for folder, _, _ in os.walk(os.path.join(top, name.rstrip("/")))}


def _remove_new_folders(top, old_folders):
    deepest_first = sorted(_untracked_folders(top) - set(old_folders), key=len, reverse=True)
    for folder in deepest_first:
        with contextlib.suppress(OSError):
            os.rmdir(folder)


def _set_aside(top, paths, tracked):
    aside = tempfile.mkdtemp(prefix="overdrive-gate-")
    for path in paths:
        full, copy = os.path.join(top, path), os.path.join(aside, path)
        if os.path.lexists(full):
            os.makedirs(os.path.dirname(copy), exist_ok=True)
            shutil.move(full, copy)
        if path in tracked:
            _git(top, "checkout", "-q", "--", path)
    return aside


def _marker_path(top):
    return os.path.join(_git(top, "rev-parse", "--absolute-git-dir").decode(errors="surrogateescape").rstrip("\n"), "overdrive-swapped-files")


def _open_marker(path):
    marker = open(path, "a+", encoding="utf-8")
    try:
        fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        marker.close()
        raise QualityError("another overdrive gate is trying tests in this worktree. Wait until it has finished") from None
    marker.seek(0)
    return marker


def _restore_after_a_kill(top):
    marker_path = _marker_path(top)
    if not os.path.exists(marker_path):
        return
    with _open_marker(marker_path) as marker:
        entries = [json.loads(line) for line in marker if line.endswith("\n")]
        if entries:
            start, *swapped = entries
            committed_since = _put_back(top, start, set(swapped))
        os.remove(marker_path)
    if entries and committed_since:
        names = ", ".join(committed_since)
        raise QualityError(f"an earlier gate was killed while it had changed files, and these were committed after that: {names}. The commit may hold "
                           f"the gate's version instead of yours. Check `git diff {start['head'][:12]} HEAD`, repair what is wrong, and run the gate again")


def _put_back(top, start, swapped):
    then, now = _regular_files(top, start["head"]), _regular_files(top, "HEAD")
    committed_since = {path for path in swapped if then.get(path) != now.get(path)}
    dirty = {path for _, path in _uncommitted(top)}
    lost = sorted(path for path in swapped - committed_since
                  if path in dirty or (path not in now and os.path.lexists(os.path.join(top, path))))
    if lost:
        _git(top, "reset", "-q", "--", *lost)
        aside = _set_aside(top, lost, now)
        print(f"overdrive: an earlier gate was killed while it had changed files. As you committed them again: {', '.join(lost)}. "
              f"What was there instead is in {aside}", file=sys.stderr)
    _remove_new_folders(top, start["folders"])
    return sorted(committed_since)


class _BorrowedTree:
    def __init__(self, top, head, marker):
        self.top, self.marker, self.originals, self.latest_mtime = top, marker, {}, 0
        self.old_folders = _untracked_folders(top)
        self._write_down({"head": head, "folders": sorted(self.old_folders)})

    def _write_down(self, entry):
        self.marker.write(json.dumps(entry) + "\n")
        self.marker.flush()
        os.fsync(self.marker.fileno())

    def put(self, path, data):
        full = os.path.join(self.top, path)
        exists = os.path.exists(full)
        if path not in self.originals:
            self.originals[path] = (_read(full), os.stat(full).st_mode) if exists else (None, None)
            self._write_down(path)
        if exists:
            self.latest_mtime = max(self.latest_mtime, int(os.stat(full).st_mtime))
        if data is not None:
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(data)
            self._outdate_build_caches(full)
        elif exists:
            os.remove(full)

    def _outdate_build_caches(self, full):
        self.latest_mtime = max(self.latest_mtime, int(time.time())) + 1
        os.utime(full, (self.latest_mtime, self.latest_mtime))

    def reset(self, path):
        data, mode = self.originals[path]
        full = os.path.join(self.top, path)
        self.put(path, data)
        if data is not None:
            os.chmod(full, mode)
        del self.originals[path]

    def give_back(self):
        for path in list(self.originals):
            self.reset(path)
        if _uncommitted(self.top):
            self._set_aside_what_the_tests_wrote()
        _remove_new_folders(self.top, self.old_folders)
        os.remove(self.marker.name)

    def _set_aside_what_the_tests_wrote(self):
        _git(self.top, "reset", "-q")
        entries = _uncommitted(self.top)
        aside = _set_aside(self.top, [path for _, path in entries], {path for state, path in entries if state != "??"})
        print(f"overdrive: the test runs changed files in the worktree. It is as before; their versions are in {aside}", file=sys.stderr)


def _read(path):
    with open(path, "rb") as f:
        return f.read()


def _raise_on_signal(signum, _frame):
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def _borrowed(top, head):
    with _open_marker(_marker_path(top)) as marker, _given_back(_BorrowedTree(top, head, marker)) as tree:
        yield tree


@contextlib.contextmanager
def _given_back(tree):
    handlers = {}
    can_handle_signals = threading.current_thread() is threading.main_thread()
    try:
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP) if can_handle_signals else ():
            if signal.getsignal(signum) is not signal.SIG_IGN:
                handlers[signum] = signal.signal(signum, _raise_on_signal)
        yield tree
    finally:
        for signum in handlers:
            signal.signal(signum, signal.SIG_IGN)
        try:
            tree.give_back()
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)


def _signal_group(group, signum):
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(group, signum)


Run = namedtuple("Run", "passed broke_the_build")
BUILD_BROKE = rb"\berror\[E\d{4}\]|\berror: could not compile|\[(?:build|setup) failed\]|\berror TS\d+:|^\*\* BUILD FAILED \*\*"


def _build_error(suspect=None):
    patterns = [BUILD_BROKE]
    if suspect and suspect.endswith((".go", ".swift", ".kt", ".kts")):
        name = re.escape(posixpath.basename(suspect)).encode()
        patterns += [rb"^(?!.*\xe2\x9a\xa0).*\b" + name + rb":\d+:\d+: (?!warning|note|remark)\S", rb"^e: .*\b" + name + rb"\b"]
    return re.compile(b"|".join(patterns))


def _watch(stream, pattern, seen):
    with stream:
        for line in iter(lambda: stream.readline(65536), b""):
            if pattern.search(line):
                seen.set()


def _run(command, cwd, limit, suspect=None):
    process = subprocess.Popen(command, shell=True, cwd=cwd, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    broke_the_build = threading.Event()
    reader = threading.Thread(target=_watch, args=(process.stdout, _build_error(suspect), broke_the_build), daemon=True)
    try:
        reader.start()
        passed = process.wait(limit) == 0
    except subprocess.TimeoutExpired:
        _signal_group(process.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(TERM_GRACE)
        passed = False
    finally:
        _signal_group(process.pid, signal.SIGKILL)
        process.wait()
    reader.join(READER_GRACE)
    return Run(passed, not passed and broke_the_build.is_set())


def _version_at_fork(top, fork, change, base_files):
    old = _git(top, "cat-file", "--filters", f"{fork}:{change.path}") if change.path in base_files else None
    if not change.path.endswith(".rs") or change.status == "D":
        return old
    return _with_inline_tests_of(_read(os.path.join(top, change.path)), old)


def _with_inline_tests_of(now, old):
    new_text, old_text = now.decode(errors="replace"), (old or b"").decode(errors="replace")
    new_tests, old_tests = INLINE_TESTS.search(new_text), INLINE_TESTS.search(old_text)
    if not new_tests:
        return old
    old_code = old_text[:old_tests.start() if old_tests else len(old_text)]
    is_same_code = old_code.rstrip() == new_text[:new_tests.start()].rstrip()
    return now if is_same_code else (old_code + new_text[new_tests.start():]).encode()


def _plant_faults(tree, mutants, run, proof):
    for mutant in mutants:
        tree.put(mutant.path, mutant.text.encode())
        result = run(suspect=mutant.path)
        tree.reset(mutant.path)
        if result.broke_the_build:
            proof["skipped"] += 1
            continue
        proof["mutants"] += 1
        if result.passed:
            proof["survivors"].append(f"{mutant.path}:{mutant.line}: the tests still pass when `{mutant.before}` becomes `{mutant.after}`")
        else:
            proof["killed"] += 1


def _is_proven(proof):
    if proof["failsWithoutChange"]:
        return proof["killed"] > 0 or proof["mutants"] == 0
    return proof["mutants"] > 0 and proof["killed"] * 2 >= proof["mutants"]


def _notes(proof, only_tests_changed, covered):
    notes = []
    noticed = f"{proof['killed']} of {proof['mutants']} planted faults"
    if only_tests_changed and proof["mutants"]:
        notes.append(f"Only tests changed, so they were judged by the code they cover ({', '.join(covered)}): they noticed {noticed}; half are needed.")
    elif not proof["failsWithoutChange"] and proof["mutants"]:
        notes.append(f"The tests also pass without this change, as after a refactor, so they were judged by the change itself: they noticed {noticed}; half are needed.")
    elif not proof["failsWithoutChange"]:
        notes.append("No fault could be planted here, so this cannot measure the tests. Run the gate without --test, and say so in the report.")
    if proof["skipped"]:
        notes.append(f"Planted faults skipped because they did not compile: {proof['skipped']}.")
    return notes


def prove_tests(cwd, base, command, max_mutants=8):
    top, fork, head = _top_fork_head(cwd, base)
    _restore_after_a_kill(top)
    uncommitted = [path for _, path in _uncommitted(top)]
    if uncommitted:
        raise QualityError("commit your work first, because the test proof swaps files for a moment. "
                           f"Not committed: {', '.join(uncommitted[:5])}")
    head_files, base_files = _regular_files(top, head), _regular_files(top, fork)
    changes = [c for c in _changes(top, fork, renames=False) if c.path in head_files or c.path in base_files]
    now = {c.path: _read(os.path.join(top, c.path)) for c in changes if c.path in head_files}
    before = {c.path: _version_at_fork(top, fork, c, base_files) for c in changes if _is_product(c.path)}
    product = [path for path, old in before.items() if old != now.get(path)]
    texts = {path: _text_or_none(data) for path, data in now.items()}
    sources = [(Source(c.path, texts[c.path]), c.added) for c in changes if texts.get(c.path) is not None]
    tests = [(source, added) for source, added in sources if any(n >= source.tests_from for n in added)]
    has_test = bool(tests) or any(is_test(path) for path in now)

    proof = {"command": command, "passes": False, "failsWithoutChange": False, "mutants": 0, "killed": 0, "skipped": 0, "survivors": [],
             "notes": [], "verdict": "proves nothing new" if has_test else "no test"}
    with _borrowed(top, head) as tree:
        started = time.monotonic()
        proof["passes"] = _run(command, cwd, RUN_LIMIT).passed
        limit = min(RUN_LIMIT, max(SHORTEST_LIMIT, 3 * (time.monotonic() - started)))
        if not proof["passes"]:
            return proof
        if product:
            for path in product:
                tree.put(path, before[path])
            proof["failsWithoutChange"] = not _run(command, cwd, limit).passed
            for path in product:
                tree.reset(path)
            suspects = [(source, added) for source, added in sources if source.path in product]
        else:
            suspects = _code_under_test(top, head_files, tests)
        _plant_faults(tree, _mutants(suspects, max_mutants), functools.partial(_run, command, cwd, limit), proof)
    if _is_proven(proof):
        proof["verdict"] = "proves the change"
    proof["notes"] = _notes(proof, not product, [source.path for source, _ in suspects])
    return proof
