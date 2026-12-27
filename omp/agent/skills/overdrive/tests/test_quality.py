import base64, contextlib, io, json, os, signal, subprocess, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))

import quality

GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com"}
HOME = "/Users/" + "marlene/shop/"
GITHUB_TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
KEY_START = "-----BEGIN " + "PRIVATE KEY-----"


def supabase_key(role, issuer="supabase"):
    parts = [{"alg": "HS256", "typ": "JWT"}, {"iss": issuer, "role": role, "exp": 1983812996}]
    header, claims = (base64.urlsafe_b64encode(json.dumps(p).encode()).decode().rstrip("=") for p in parts)
    return f"{header}.{claims}.c2lnbmF0dXJlLXNpZ25hdHVyZQ"


COPIED = "".join(f"    total_{n} = price_{n} * amount_{n}\n" for n in range(14))

HITS = {
    "python comment": ("a.py", "x = 1  # the first number\n", "comment", "stop"),
    "typescript comment": ("a.ts", "// loads the user\nload()\n", "comment", "stop"),
    "comment after a url": ("url.ts", 'get("https://x.dev") // fetch it\n', "comment", "stop"),
    "jsx comment": ("a.tsx", "const a = <p>Don't {/* say hello */} go</p>\n", "comment", "stop"),
    "svelte markup comment": ("a.svelte", "<!-- the header -->\n<h1>Hi</h1>\n", "comment", "stop"),
    "astro frontmatter comment": ("a.astro", "---\nconst a = 1 // one\n---\n<p>Hi</p>\n", "comment", "stop"),
    "swift doc on something internal": ("a.swift", "/// Adds two numbers.\nfunc add() {}\n", "comment", "stop"),
    "kotlin comment": ("a.kt", "val a = 1 // one\n", "comment", "stop"),
    "go doc on something private": ("a.go", "package a\n\n// add adds.\nfunc add() {}\n", "comment", "stop"),
    "rust comment": ("a.rs", "fn a<'x>(b: &'x str) {} // borrowed\n", "comment", "stop"),
    "shell comment": ("a.sh", "#!/bin/sh\n# say hello\necho hi\n", "comment", "stop"),
    "css comment": ("a.css", "/* the box */\na { color: #fff }\n", "comment", "stop"),
    "yaml comment": ("a.yml", "a: 1 # one\n", "comment", "stop"),
    "sql comment": ("a.sql", "-- all users\nselect 1;\n", "comment", "stop"),
    "licence word further down": ("licence.py", "x = 1\n# check the license\ny = 2\n", "comment", "stop"),
    "jsdoc on something private": ("private.ts", "/** Adds. */\nfunction add() {}\n", "comment", "stop"),
    "jsdoc inside an exported function": ("inner.ts", "export function a() {\n  /** the sum */\n  const b = 1\n}\n", "comment", "stop"),
    "eslint-disable": ("b.ts", "// eslint-disable-next-line no-eval\nrun()\n", "suppression", "stop"),
    "ts-expect-error": ("c.ts", "// @ts-expect-error wrong type\nrun(1)\n", "suppression", "stop"),
    "noqa": ("b.py", "import os  # noqa\n", "suppression", "stop"),
    "type ignore": ("c.py", "x = y()  # type: ignore[arg]\n", "suppression", "stop"),
    "nolint": ("b.go", "package b\n\nvar a = f() //nolint:errcheck\n", "suppression", "stop"),
    "swiftlint": ("b.swift", "// swiftlint:disable force_cast\nlet a = 1\n", "suppression", "stop"),
    "kotlin suppress": ("b.kt", '@Suppress("UNCHECKED_CAST")\nfun a() = 1\n', "suppression", "stop"),
    "dead code": ("d.ts", "// const a = load(1);\n// a.run();\nrun()\n", "dead-code", "stop"),
    "todo": ("e.ts", "// TODO: handle errors\nrun()\n", "todo", "stop"),
    "only": ("only.test.ts", 'it.only("adds", () => {})\n', "disabled-test", "stop"),
    "skip": ("skip.test.ts", 'describe.skip("adds", () => {})\n', "disabled-test", "stop"),
    "xit": ("xit.test.ts", 'xit("adds", () => {})\n', "disabled-test", "stop"),
    "pytest skip": ("test_skip.py", "@pytest.mark.skip\ndef test_a(): assert a()\n", "disabled-test", "stop"),
    "empty catch": ("f.ts", "try { a() } catch (e) {\n}\n", "empty-catch", "stop"),
    "empty promise catch": ("g.ts", "a().catch(() => {})\n", "empty-catch", "stop"),
    "except pass": ("f.py", "try:\n    a()\nexcept OSError:\n    pass\n", "empty-catch", "stop"),
    "swift empty catch": ("f.swift", "do { try a() } catch { }\n", "empty-catch", "stop"),
    "github token": ("h.ts", f'const t = "{GITHUB_TOKEN}"\n', "secret", "stop"),
    "private key": ("key.txt", f"{KEY_START}\n{'MIIEvQIBADANBgkqhkiG9w0B' * 3}\n", "secret", "stop"),
    "supabase service key": ("i.ts", f'const k = "{supabase_key("service_role")}"\n', "secret", "stop"),
    "env file": ("api/.env.local", "A=1\n", "secret", "stop"),
    "node_modules": ("web/node_modules/a/index.js", "x()\n", "build-output", "stop"),
    "compiled python": ("lib/a.pyc", "x", "build-output", "stop"),
    "big file": ("big.txt", "x" * (501 * 1024), "big-file", "stop"),
    "home path": ("j.ts", f'const a = "{HOME}a.ts"\n', "home-path", "stop"),
    "new document": ("docs/plan.md", "# Plan\n", "prose", "look"),
    "agent rules": ("CLAUDE.md", "Be kind.\n", "prose", "look"),
    "as any": ("k.ts", "const a = b as any\n", "any", "look"),
    "any parameter": ("l.ts", "function a(b: any) {}\n", "any", "look"),
    "force unwrap": ("k.swift", "let a = b.first!\n", "force-unwrap", "look"),
    "debugger": ("m.ts", "debugger\n", "debug", "look"),
    "console.log": ("n.ts", "console.log(a)\n", "debug", "look"),
    "python print": ("n.py", "def a():\n    print(1)\n", "debug", "look"),
    "sleep in a test": ("test_wait.py", "def test_a():\n    time.sleep(2)\n    assert a()\n", "sleep-in-test", "look"),
    "timer in a test": ("wait.test.ts", "await new Promise(r => setTimeout(r, 500))\n", "sleep-in-test", "look"),
    "nested ternary": ("o.ts", "const a = b ? 1 : c ? 2 : 3\n", "nested-ternary", "look"),
    "nested ternary in brackets": ("p.ts", "const a = b\n  ? (c ? 1 : 2)\n  : 3\n", "nested-ternary", "look"),
    "copied block": ("copy.py", "def again():\n" + COPIED, "copy", "look"),
}

NEAR_MISSES = {
    "url in a string": ("ok/a.ts", 'const a = "https://x.dev/a" + \'//cdn.dev\'\n'),
    "slashes in a regex": ("ok/b.ts", "const a = b.replace(/https?:\\/\\//, '').split(/[//]/)\n"),
    "slashes in a template": ("ok/c.ts", "const a = `//${b ? `//${c}` : '//'} // d`\n"),
    "slashes in jsx text": ("ok/d.tsx", "const a = <p>Don't // stop, it's https://x.dev</p>\n"),
    "slashes in astro text": ("ok/a.astro", "<p>Don't // stop</p>\n<a href=//x.dev>x</a>\n"),
    "colour in css": ("ok/a.css", "a { color: #fff; background: url(//x.dev/a.png) }\n"),
    "url in scss": ("ok/a.scss", "a { background: url(https://x.dev/a.png) }\n"),
    "hash in a python string": ("ok/a.py", 'a = "# no"\nb = """\n# no\n"""\nc = f"{a}#1"\n'),
    "hash in shell": ("ok/a.sh", "#!/bin/bash\necho \"# no\" $# ${#a} a#b '# no'\ncat <<'EOF'\n# it's text\nEOF\n"),
    "hash in yaml": ("ok/a.yml", 'a: "x # no"\nb: http://x.dev/#a\nc: \'it\'\'s # no\'\nrun: |\n  # part of the script\n  echo hi\n'),
    "dashes in sql": ("ok/a.sql", "select '-- no', a - -1;\n"),
    "swift strings": ("ok/a.swift", 'let a = "\\(b("//x"))//"\nlet c = #"//no"#\nlet d = """\n// no\n"""\n'),
    "kotlin strings": ("ok/a.kt", 'val a = "${b["//x"]}//"\nval c = """\n// no\n"""\n'),
    "go raw string": ("ok/a.go", "package a\n\nvar a = `// no\n\"`\nvar b = '\"'\n"),
    "rust strings": ("ok/a.rs", "fn a<'x>(b: &'x str) { let c = ('\"', r#\"// \"no\" \"#); }\n"),
    "shebang": ("ok/run", "#!/usr/bin/env python3\nx = 1\n"),
    "licence header": ("ok/v.ts", "// Copyright 2026 Aslaii\n// SPDX-License-Identifier: MIT\n\nrun()\n"),
    "prettier-ignore": ("ok/e.ts", "// prettier-ignore\nconst a = [1,0,\n  0,1]\n"),
    "go build tag": ("ok/b.go", "//go:build darwin\n\npackage b\n"),
    "issue link": ("ok/f.ts", "// Safari drops the event: https://github.com/a/b/issues/12\nrun()\n"),
    "rfc": ("ok/b.py", "# RFC 6265 counts from the first dot\nx = 1\n"),
    "jsdoc on an export": ("ok/g.ts", "/** Adds two numbers. */\nexport function add() {}\n"),
    "jsdoc on a member of an exported type": ("ok/h.ts", "export interface A {\n  /** In cents. */\n  price: number\n}\n"),
    "go doc on an export": ("ok/c.go", "// Package c counts.\npackage c\n\n// Add adds.\nfunc Add() {}\n"),
    "rust doc on pub": ("ok/b.rs", "/// Adds.\n#[inline]\npub fn add() {}\n"),
    "swift doc on public": ("ok/b.swift", "/// Adds.\n@MainActor\npublic func add() {}\n"),
    "python docstring": ("ok/c.py", 'def a():\n    """Adds."""\n    return 1\n'),
    "pinned action": ("ok/b.yml", "- uses: actions/checkout@8f4b7f84864484a7bf31766abe9204da3cbe65b3 # v4.1.1\n"),
    "generated file": ("ok/i.ts", "// Code generated by sqlc. DO NOT EDIT.\n// more\nrun()\n"),
    "skip that is not a test": ("ok/j.ts", 'users.skip(10).only("name")\n'),
    "skip method in a test": ("ok/j.test.ts", 'expect(users.skip(10)).toEqual([])\n'),
    "catch that acts": ("ok/k.ts", "try { a() } catch (e) { report(e) }\na().catch(() => null)\n"),
    "except that acts": ("ok/d.py", "try:\n    a()\nexcept OSError:\n    b()\n"),
    "marker without a key": ("ok/l.ts", f'const a = b.replace("{KEY_START}", "")\n'),
    "placeholder token": ("ok/m.ts", 'const a = "ghp_' + "x" * 36 + '"\n'),
    "supabase public key": ("ok/n.ts", f'const a = "{supabase_key("anon")}"\n'),
    "env example": ("ok/.env.example", "A=\n"),
    "source folder with a telling name": ("ok/latest/distance.ts", "run()\n"),
    "lock file": ("ok/package-lock.json", '{"a": "' + "x" * (501 * 1024) + '"}\n'),
    "placeholder home": ("ok/o.ts", 'const a = "/Users/you/shop/"\n'),
    "route that looks like a home": ("ok/p.ts", 'go("/home/settings/profile")\nget("/scim/v2/Users/list/")\n'),
    "any as a word": ("ok/q.ts", 'const a: string = "as any, : any"\nconst company = b.many\n'),
    "any as text": ("ok/r.svelte", "<p>Colour: any as any</p>\n"),
    "unwrapped outlet": ("ok/c.swift", "@IBOutlet var a: UILabel!\nif a != b, !c { d() }\n"),
    "console.log in a script": ("ok/scripts/a.ts", "console.log(1)\n"),
    "zero timer in a test": ("ok/s.test.ts", "await new Promise(r => setTimeout(r, 0))\n"),
    "two ternaries": ("ok/t.ts", "const a = b ? 1 : 2\nconst c = d ? 1 : 2\nf(a ? 1 : 2, c ? 1 : 2)\n"),
    "optional and conditional types": ("ok/u.ts", "type A<T> = T extends string ? 1 : T extends number ? 2 : 3\nconst a = b?.c ?? d\n"),
}


class RepoCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        for name in ("OD_DIR", "OD_WORKER"):
            os.environ.pop(name, None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.outside = os.path.realpath(folder.name)
        self.repo = os.path.join(self.outside, "shop")
        os.mkdir(self.repo)
        self.git("init", "-q", "-b", "main")
        self.commit({"README.md": "Shop\n"})

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True).stdout.strip()

    def write(self, files):
        for path, text in files.items():
            full = os.path.join(self.repo, path)
            if text is None:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8", newline="") as f:
                f.write(text)

    def commit(self, files):
        self.write(files)
        self.git("add", "-A", "-f")
        self.git("commit", "-q", "-m", "change")

    def branch(self, before, after):
        self.commit({"before.txt": "x\n", **before})
        self.git("tag", "-f", "base")
        self.commit(after)

    def gate(self, before, after):
        self.branch(before, after)
        return quality.run_gate(self.repo, "base")

    def places(self, before, after):
        return [(f["rule"], f["file"], f["line"]) for f in self.gate(before, after)["findings"]]


class GateRulesTest(RepoCase):
    def test_every_rule_finds_what_it_is_for(self):
        result = self.gate({"original.py": "def first():\n" + COPIED}, {path: text for path, text, _, _ in HITS.values()})
        found = {(f["rule"], f["level"], f["file"]) for f in result["findings"]}
        folder_of = {"web/node_modules/a/index.js": "web/node_modules/"}
        for name, (path, _, rule, level) in HITS.items():
            with self.subTest(name):
                self.assertIn((rule, level, folder_of.get(path, path)), found)
        self.assertFalse(result["ok"])

    def test_no_rule_stumbles_over_a_near_miss(self):
        result = self.gate({}, dict(NEAR_MISSES.values()))
        found = {f["file"]: f for f in result["findings"]}
        for name, (path, _) in NEAR_MISSES.items():
            with self.subTest(name):
                self.assertNotIn(path, found)
        self.assertTrue(result["ok"])

    def test_a_secret_is_not_repeated_in_the_finding(self):
        result = self.gate({}, {"a.ts": f'const t = "{GITHUB_TOKEN}"\n'})
        self.assertNotIn(GITHUB_TOKEN, json.dumps(result))

    def test_a_change_that_only_needs_a_look_is_ok(self):
        result = self.gate({}, {"a.ts": "const a = b as any\n"})
        self.assertEqual([f["level"] for f in result["findings"]], ["look"])
        self.assertTrue(result["ok"])


class GateLinesTest(RepoCase):
    def test_a_comment_on_an_untouched_line_is_ignored(self):
        before = "a = 1  # one\nb = 2\n# three\nc = 3\n"
        self.assertEqual(self.places({"a.py": before}, {"a.py": before.replace("b = 2", "b = 4")}), [])

    def test_a_comment_whose_code_changed_is_not_new(self):
        self.assertEqual(self.places({"a.py": "a = 1  # one\n"}, {"a.py": "a = 2  # one\n"}), [])

    def test_a_second_copy_of_a_suppression_is_new(self):
        line = "import os  # noqa\n"
        self.assertEqual(self.places({"a.py": line}, {"a.py": line + "x = 1\n" + line}), [("suppression", "a.py", 3)])

    def test_code_that_moved_to_another_file_is_not_new(self):
        moved = "# one\na = b()  # noqa\ntry:\n    a()\nexcept OSError:\n    pass\n"
        self.assertEqual(self.places({"a.py": moved + "x = 1\ny = 2\n", "b.py": "z = 3\n"}, {"a.py": "x = 1\ny = 2\n", "b.py": "z = 3\n" + moved}), [])

    def test_a_line_added_inside_an_old_block_comment_is_new(self):
        before = "/*\n one\n*/\na()\n"
        self.assertEqual(self.places({"a.ts": before}, {"a.ts": before.replace(" one\n", " one\n two\n")}), [("comment", "a.ts", 3)])

    def test_code_added_after_an_old_block_comment_is_code(self):
        before = "/*\n one\n*/\na()\n"
        self.assertEqual(self.places({"a.ts": before}, {"a.ts": before + 'b("/* */")\n'}), [])

    def test_stacked_line_comments_are_one_finding(self):
        self.assertEqual(self.places({"a.py": "x = 1\n"}, {"a.py": "# one\n# two\nx = 1\n"}), [("comment", "a.py", 1)])

    def test_work_on_the_base_after_the_branch_started_is_not_ours(self):
        self.branch({}, {"a.py": "x = 1\n"})
        self.git("checkout", "-q", "-b", "newer", "base")
        self.commit({"b.py": "# theirs\n"})
        self.git("checkout", "-q", "main")
        result = quality.run_gate(self.repo, "newer")
        self.assertEqual(result["findings"], [])
        self.assertEqual((result["base"], result["head"]), (self.git("rev-parse", "base"), self.git("rev-parse", "main")))

    def test_growth_of_the_agent_rules_is_shown_and_shrinking_is_not(self):
        self.assertEqual(self.places({"AGENTS.md": "a\nb\n"}, {"AGENTS.md": "a\nb\nc\n"}), [("prose", "AGENTS.md", 3)])
        self.assertEqual(self.places({"AGENTS.md": "a\nb\n"}, {"AGENTS.md": "c\n"}), [])

    def test_a_tracked_dist_folder_may_change(self):
        self.assertEqual(self.places({"dist/index.js": "a()\n"}, {"dist/other.js": "b()\n"}), [])

    def test_file_names_with_spaces_and_accents(self):
        self.assertEqual(self.places({}, {"my café.py": "x = 1  # one\n"}), [("comment", "my café.py", 1)])

    def test_an_unknown_base_is_named(self):
        with self.assertRaisesRegex(quality.QualityError, "nowhere"):
            quality.run_gate(self.repo, "nowhere")


class KeepsTest(RepoCase):
    def keep(self, *keeps):
        os.makedirs(os.path.join(self.outside, "reports"))
        with open(os.path.join(self.outside, "reports", "login.keeps.json"), "w", encoding="utf-8") as f:
            json.dump(keeps, f)
        os.environ.update(OD_DIR=self.outside, OD_WORKER="login")

    def test_a_kept_comment_becomes_a_look_with_its_reason(self):
        self.keep({"file": "a.py", "line": 2, "why": "the printer needs it"})
        result = self.gate({}, {"a.py": "# one\n# two\nx = 1\n"})
        self.assertEqual([f["level"] for f in result["findings"]], ["look"])
        self.assertIn("the printer needs it", result["findings"][0]["text"])
        self.assertEqual(result["keeps"], [{"file": "a.py", "line": 2, "why": "the printer needs it"}])
        self.assertTrue(result["ok"])

    def test_a_keep_covers_only_its_own_line(self):
        self.keep({"file": "a.py", "line": 1, "why": "needed"})
        result = self.gate({}, {"a.py": "a = 1  # one\nb = 2\nc = 3  # three\n"})
        self.assertEqual([(f["line"], f["level"]) for f in result["findings"]], [(1, "look"), (3, "stop")])
        self.assertFalse(result["ok"])

    def test_a_secret_cannot_be_kept(self):
        self.keep({"file": "a.ts", "line": 1, "why": "only a test key"})
        result = self.gate({}, {"a.ts": f'const t = "{GITHUB_TOKEN}"\n'})
        self.assertFalse(result["ok"])
        self.assertEqual(result["keeps"], [])


class IsTestTest(unittest.TestCase):
    def test_the_conventions_of_each_language(self):
        for path in ("tests/a.py", "test_a.py", "pkg/a_test.go", "src/a.test.tsx", "src/__tests__/a.ts", "e2e/a.ts", "a.spec.ts", "ShopTests/Cart.swift",
                     "Shop/CartTests.swift", "app/src/test/java/A.kt", "app/src/androidTest/A.kt", "CartTest.kt", "crates/a/tests/b.rs", "a.bats", "conftest.py"):
            with self.subTest(path):
                self.assertTrue(quality.is_test(path))

    def test_names_that_only_look_like_tests(self):
        for path in ("src/contest.py", "latest/a.ts", "src/testimonials.tsx", "Shop/Latest.swift", "src/attest.go", "inspector/a.ts"):
            with self.subTest(path):
                self.assertFalse(quality.is_test(path))


FLAT_FEE = "def fee(total):\n    return 5\n"
FREE_FROM_100 = "def fee(total):\n    if total >= 100:\n        return 0\n    return 5\n"
RUN_TESTS = f'"{sys.executable}" -m unittest -q test_shop'


def shop_test(*lines):
    body = "".join(f"        {line}\n" for line in lines)
    return f"import unittest\nimport shop\n\n\nclass ShopTest(unittest.TestCase):\n    def test_shop(self):\n{body}"


class ProofCase(RepoCase):
    def setUp(self):
        super().setUp()
        self.quiet = io.StringIO()
        silence = contextlib.redirect_stderr(self.quiet)
        silence.__enter__()
        self.addCleanup(silence.__exit__, None, None, None)

    def tree(self):
        found = {}
        for folder, folders, files in os.walk(self.repo):
            if ".git" in folders:
                folders.remove(".git")
            found[os.path.relpath(folder, self.repo)] = sorted(folders)
            for name in files:
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    found[os.path.relpath(path, self.repo)] = f.read(), os.stat(path).st_mode
        return found

    @contextlib.contextmanager
    def tree_stays_the_same(self):
        before = self.tree()
        yield
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.git("status", "--porcelain"), "")
        git_folder = self.git("rev-parse", "--absolute-git-dir")
        self.assertFalse(os.path.exists(os.path.join(git_folder, "overdrive-swapped-files")))

    def prove(self, command=RUN_TESTS, **options):
        with self.tree_stays_the_same():
            return quality.prove_tests(self.repo, "base", command, **options)


class VerdictTest(ProofCase):
    def test_a_real_test_proves_the_change(self):
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100, "test_shop.py": shop_test("self.assertEqual((shop.fee(100), shop.fee(99)), (0, 5))")})
        proof = self.prove()
        self.assertEqual((proof["passes"], proof["failsWithoutChange"], proof["survivors"]), (True, True, []))
        self.assertGreater(proof["mutants"], 0)
        self.assertEqual(proof["killed"], proof["mutants"])
        self.assertEqual(proof["verdict"], "proves the change")

    def test_a_test_that_passes_without_the_change_proves_nothing(self):
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100, "test_shop.py": shop_test("self.assertEqual(shop.fee(1), 5)")})
        proof = self.prove()
        self.assertEqual((proof["passes"], proof["failsWithoutChange"], proof["verdict"]), (True, False, "proves nothing new"))

    def test_a_test_that_asserts_nothing_proves_nothing(self):
        self.branch({"shop.py": "NAME = 'shop'\n"}, {"shop.py": "NAME = 'shop'\n\n\n" + FREE_FROM_100, "test_shop.py": shop_test("shop.fee(100)", "shop.fee(1)")})
        proof = self.prove()
        self.assertEqual((proof["passes"], proof["failsWithoutChange"], proof["killed"]), (True, True, 0))
        self.assertEqual(proof["verdict"], "proves nothing new")

    def test_an_untested_boundary_is_listed(self):
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100, "test_shop.py": shop_test("self.assertEqual((shop.fee(200), shop.fee(1)), (0, 5))")})
        proof = self.prove()
        self.assertEqual(proof["verdict"], "proves the change")
        self.assertEqual(len(proof["survivors"]), 1)
        self.assertIn("shop.py:2", proof["survivors"][0])
        self.assertIn("if total > 100:", proof["survivors"][0])

    def test_a_tested_refactor_proves_the_change(self):
        tested = {"test_shop.py": shop_test("self.assertEqual((shop.fee(100), shop.fee(99)), (0, 5))")}
        self.branch({"shop.py": FREE_FROM_100, **tested}, {"shop.py": "def is_free(total):\n    return total >= 100\n\n\ndef fee(total):\n    return 0 if is_free(total) else 5\n"})
        proof = self.prove()
        self.assertEqual((proof["failsWithoutChange"], proof["verdict"]), (False, "proves the change"))

    def test_a_refactor_with_new_tests_is_judged_by_the_faults_they_notice(self):
        refactored = "def is_free(total):\n    return total >= 100\n\n\ndef fee(total):\n    return 0 if is_free(total) else 5\n"
        self.branch({"shop.py": FREE_FROM_100}, {"shop.py": refactored, "test_shop.py": shop_test("self.assertEqual((shop.fee(100), shop.fee(99)), (0, 5))")})
        proof = self.prove()
        self.assertEqual((proof["failsWithoutChange"], proof["verdict"]), (False, "proves the change"))
        self.assertIn("also pass without this change", proof["notes"][0])

    def test_new_tests_for_old_code_are_judged_by_the_code_they_cover(self):
        other = "def untouched(a):\n    return a > 1\n"
        self.branch({"shop.py": FREE_FROM_100 + "\n\n" + other, "other.py": other}, {"test_shop.py": shop_test("self.assertEqual((shop.fee(100), shop.fee(99)), (0, 5))")})
        proof = self.prove()
        self.assertEqual((proof["survivors"], proof["verdict"]), ([], "proves the change"))
        self.assertGreater(proof["killed"], 0)
        self.assertIn("shop.py", proof["notes"][0])

    def test_new_tests_for_old_code_that_assert_nothing(self):
        self.branch({"shop.py": FREE_FROM_100}, {"test_shop.py": shop_test("shop.fee(100)")})
        proof = self.prove()
        self.assertEqual((proof["killed"], proof["verdict"]), (0, "proves nothing new"))
        self.assertGreater(proof["mutants"], 0)

    def test_new_tests_without_code_to_try_say_what_to_do(self):
        self.branch({}, {"test_shop.py": "import unittest\n"})
        self.assertIn("without --test", self.prove("true")["notes"][0])

    def test_a_change_without_any_test(self):
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100})
        proof = self.prove("true")
        self.assertEqual((proof["killed"], proof["verdict"]), (0, "no test"))

    def test_a_failing_command_proves_nothing(self):
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100, "test_shop.py": shop_test("self.fail()")})
        proof = self.prove()
        self.assertEqual((proof["passes"], proof["verdict"]), (False, "proves nothing new"))


class MutantsTest(ProofCase):
    def test_faults_are_spread_over_the_changed_files(self):
        checks = "".join(f"def check_{n}(a):\n    return a > {n}\n" for n in range(5))
        self.branch({}, {"a.py": checks, "b.py": checks})
        proof = self.prove("true", max_mutants=2)
        self.assertEqual(proof["mutants"], 2)
        self.assertEqual({s.split(":")[0] for s in proof["survivors"]}, {"a.py", "b.py"})

    def test_imports_types_and_strings_are_left_alone(self):
        self.branch({}, {"a.ts": 'import { a } from "b"\nexport type A = { on: true }\nexport const c = "x > y && z"\n', "b.py": 'from c import d\nE = "a == b"\n'})
        self.assertEqual(self.prove("true")["mutants"], 0)

    def test_tests_and_setup_files_get_no_faults(self):
        self.branch({}, {"test_a.py": "def test_a():\n    assert 2 > 1\n", "vite.config.ts": "export default { a: true }\n"})
        self.assertEqual(self.prove("true")["mutants"], 0)

    def test_rust_tests_inside_the_source_file_stay_when_the_change_is_taken_out(self):
        seen = os.path.join(self.outside, "seen")
        code = "pub fn add(a: i32) -> i32 {{\n    a {}\n}}\n{}"
        tests = "\n#[cfg(test)]\nmod tests {\n    fn adds_two() {}\n}\n"
        self.branch({"src/lib.rs": code.format("+ 1", "")}, {"src/lib.rs": code.format("+ 2", tests)})
        proof = self.prove(f"grep -c adds_two src/lib.rs >> '{seen}'; grep -q 'a + 2' src/lib.rs")
        with open(seen, encoding="utf-8") as f:
            self.assertEqual(set(f.read().split()), {"1"})
        self.assertEqual((proof["failsWithoutChange"], proof["verdict"]), (True, "proves the change"))

    def test_new_rust_tests_inside_an_old_source_file(self):
        code = "pub fn is_free(a: i32) -> bool {\n    a >= 100\n}\n"
        tests = "\n#[cfg(test)]\nmod tests {\n    fn t() { assert!(super::is_free(100)); }\n}\n"
        self.branch({"src/lib.rs": code}, {"src/lib.rs": code + tests})
        proof = self.prove("grep -q 'a >= 100' src/lib.rs")
        self.assertEqual((proof["mutants"], proof["killed"], proof["verdict"]), (2, 2, "proves the change"))

    def test_a_fault_that_does_not_compile_is_skipped(self):
        code = "package shop\n\nfunc Fee(a int, b int) bool {{\n\treturn a > b {}\n}}\n"
        messages = {"shop.go": "./shop.go:4:9: invalid operation", "Shop.swift": "/tmp/Shop.swift:4:9: error: no such operator",
                    "Shop.kt": "e: file:///tmp/Shop.kt:4:9 Unresolved reference", "shop.rs": "error[E0308]: mismatched types"}
        for path, message in messages.items():
            with self.subTest(path):
                self.branch({path: code.format("")}, {path: code.format("&& b > 1")})
                proof = self.prove(f"grep -q 'a > b && b > 1' {path} || {{ echo '{message}'; exit 1; }}")
                self.assertEqual((proof["mutants"], proof["killed"], proof["verdict"]), (0, 0, "proves the change"))
                self.assertGreater(proof["skipped"], 0)
                self.assertIn(f"did not compile: {proof['skipped']}", proof["notes"][-1])

    def test_a_failing_test_in_a_compiled_language_is_not_a_compile_error(self):
        code = "package shop\n\nfunc Fee(a int, b int) bool {{\n\treturn a > b {}\n}}\n"
        messages = {"shop.go": "    shop_test.go:12: got true", "Shop.swift": "/tmp/ShopTests.swift:12: error: -[ShopTests testFee] : XCTAssertTrue failed",
                    "Late.swift": "/tmp/Late.swift:3:5: warning: never used"}
        for path, message in messages.items():
            with self.subTest(path):
                self.branch({path: code.format("")}, {path: code.format("&& b > 1")})
                proof = self.prove(f"grep -q 'a > b && b > 1' {path} || {{ echo '{message}'; exit 1; }}")
                self.assertEqual((proof["skipped"], proof["killed"]), (0, proof["mutants"]))
                self.assertGreater(proof["killed"], 0)


class TreeTest(ProofCase):
    def test_a_dirty_tree_is_refused_and_left_alone(self):
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100})
        self.write({"shop.py": "work = 'in progress'\n", "new.py": "x = 1\n"})
        before = self.tree()
        with self.assertRaisesRegex(quality.QualityError, "new.py"):
            quality.prove_tests(self.repo, "base", "true")
        self.assertEqual(self.tree(), before)

    def test_new_deleted_and_executable_files_come_back(self):
        self.branch({"old/gone.py": "x = 1\n", "run.sh": "echo 1\n"}, {"old/gone.py": None, "new/deep/a.py": "y = 2 > 1\n", "run.sh": "echo 2\n"})
        os.chmod(os.path.join(self.repo, "run.sh"), 0o755)
        self.commit({})
        proof = self.prove("test -f new/deep/a.py")
        self.assertTrue(proof["failsWithoutChange"])

    def test_after_a_fault_that_never_ends(self):
        countdown = "def count(n):\n    while n > 0:\n        n -= 1\n    return n\n"
        self.branch({"shop.py": "NAME = 1\n"}, {"shop.py": countdown, "test_shop.py": shop_test("self.assertEqual(shop.count(3), 0)")})
        with mock.patch.object(quality, "SHORTEST_LIMIT", 1), mock.patch.object(quality, "RUN_LIMIT", 2):
            proof = self.prove()
        self.assertEqual(proof["verdict"], "proves the change")
        self.assertFalse([s for s in proof["survivors"] if "n += 1" in s])

    def test_a_command_over_the_limit_leaves_no_process(self):
        pid_file = os.path.join(self.outside, "pid")
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100})
        with mock.patch.object(quality, "RUN_LIMIT", 1):
            proof = self.prove(f"sleep 60 & echo $! > '{pid_file}'; wait")
        self.assertFalse(proof["passes"])
        self.assertFalse(is_running(pid_file))

    def test_after_an_exception(self):
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100})
        real, test_runs = subprocess.Popen, []

        def breaks_without_the_change(command, *args, **options):
            if command == "true":
                test_runs.append(command)
                if len(test_runs) == 2:
                    raise OSError("no more processes")
            return real(command, *args, **options)

        with self.tree_stays_the_same(), mock.patch.object(subprocess, "Popen", breaks_without_the_change):
            with self.assertRaisesRegex(OSError, "no more processes"):
                quality.prove_tests(self.repo, "base", "true")

    def test_after_being_told_to_stop(self):
        started, pid_file = os.path.join(self.outside, "started"), os.path.join(self.outside, "pid")
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100})
        command = f"grep -q 100 shop.py || {{ sleep 60 & echo $! > '{pid_file}'; touch '{started}'; wait; }}"
        script = "import sys; sys.path.insert(0, sys.argv[1]); import quality; quality.prove_tests(sys.argv[2], 'base', sys.argv[3])"
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum), self.tree_stays_the_same():
                gate = subprocess.Popen([sys.executable, "-B", "-c", script, os.path.dirname(quality.__file__), self.repo, command], stderr=subprocess.DEVNULL)
                self.addCleanup(gate.wait)
                self.addCleanup(gate.kill)
                wait_for(lambda: os.path.exists(started))
                gate.send_signal(signum)
                self.assertNotEqual(gate.wait(20), 0)
            self.assertFalse(is_running(pid_file))
            os.remove(started)

    def test_what_the_tests_write_is_set_aside(self):
        self.branch({"shop.py": FLAT_FEE, "data.json": "{}\n"}, {"shop.py": FREE_FROM_100})
        self.prove("echo changed > data.json; mkdir -p out; echo report > out/new.txt")
        aside = self.quiet.getvalue().split()[-1]
        self.addCleanup(subprocess.run, ["rm", "-r", aside])
        with open(os.path.join(aside, "out", "new.txt"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "report\n")

    def test_empty_folders_of_the_tests_go_and_older_ones_stay(self):
        self.branch({"shop.py": FLAT_FEE}, {"shop.py": FREE_FROM_100})
        os.makedirs(os.path.join(self.repo, "older", "empty"))
        self.prove("mkdir -p new/deep older/new")


class KilledGateTest(ProofCase):
    def setUp(self):
        super().setUp()
        self.started = os.path.join(self.outside, "started")
        self.branch({"shop.py": FLAT_FEE, "old/gone.py": "x = 1\n", "app/[id].py": FLAT_FEE},
                    {"shop.py": FREE_FROM_100, "old/gone.py": None, "new/a.py": "y = 2 > 1\n", "app/[id].py": FREE_FROM_100})
        self.git("clean", "-q", "-f", "-d")

    def gate_that_waits_when(self, is_swapped):
        pid_file = os.path.join(self.outside, "pid")
        command = f"if {is_swapped}; then echo $$ > '{pid_file}'; touch '{self.started}'; exec sleep 60; fi; test -f new/a.py"
        script = "import sys; sys.path.insert(0, sys.argv[1]); import quality; quality.prove_tests(sys.argv[2], 'base', sys.argv[3])"
        gate = subprocess.Popen([sys.executable, "-B", "-c", script, os.path.dirname(quality.__file__), self.repo, command])
        self.addCleanup(gate.wait)
        self.addCleanup(gate.kill)
        self.addCleanup(subprocess.run, f"kill $(cat '{pid_file}')", shell=True, stderr=subprocess.DEVNULL)
        wait_for(lambda: os.path.exists(self.started))
        return gate

    def kill_while(self, is_swapped):
        gate = self.gate_that_waits_when(is_swapped)
        gate.send_signal(signal.SIGKILL)
        self.assertEqual(gate.wait(20), -signal.SIGKILL)
        self.assertNotEqual(self.git("status", "--porcelain"), "")

    def aside(self):
        aside = self.quiet.getvalue().split()[-1]
        self.addCleanup(subprocess.run, ["rm", "-r", aside])
        return aside

    def test_the_next_gate_puts_the_change_back(self):
        with self.tree_stays_the_same():
            self.kill_while("grep -q 'x = 1' old/gone.py")
            quality.run_gate(self.repo, "base")
        self.aside()
        said = self.quiet.getvalue()
        self.assertEqual(said.count("\n"), 1)
        for path in ("shop.py", "old/gone.py", "new/a.py", "app/[id].py"):
            self.assertIn(path, said)
        quality.run_gate(self.repo, "base")
        self.assertEqual(self.quiet.getvalue(), said)

    def test_the_next_proof_takes_a_planted_fault_out(self):
        with self.tree_stays_the_same():
            self.kill_while("grep -q 100 shop.py && ! grep -q '>= 100' shop.py")
            self.assertTrue(quality.prove_tests(self.repo, "base", "test -f new/a.py")["passes"])
        self.aside()

    def test_work_done_after_the_kill_is_not_lost(self):
        self.kill_while("grep -q 'x = 1' old/gone.py")
        self.write({"shop.py": "later = 1\n", "mine.py": "mine = 1\n"})
        quality.run_gate(self.repo, "base")
        self.assertEqual(self.git("status", "--porcelain"), "?? mine.py")
        with open(os.path.join(self.aside(), "shop.py"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "later = 1\n")

    def test_a_swapped_file_that_was_committed_is_reported_once(self):
        self.kill_while("grep -q 'x = 1' old/gone.py")
        self.commit({})
        with self.assertRaisesRegex(quality.QualityError, "committed after that: .*shop.py"):
            quality.run_gate(self.repo, "base")
        quality.run_gate(self.repo, "base")

    def test_a_gate_that_still_runs_is_left_alone(self):
        self.gate_that_waits_when("grep -q 'x = 1' old/gone.py")
        before = self.tree()
        with self.assertRaisesRegex(quality.QualityError, "another overdrive gate"):
            quality.run_gate(self.repo, "base")
        self.assertEqual(self.tree(), before)

    def test_a_linked_worktree_has_its_own_marker(self):
        main, linked = self.repo, os.path.join(self.outside, "linked")
        self.git("worktree", "add", "-q", "-b", "side", linked)
        self.repo = linked
        with self.tree_stays_the_same():
            self.kill_while("grep -q 'x = 1' old/gone.py")
            quality.run_gate(main, "base")
            self.assertEqual(self.quiet.getvalue(), "")
            quality.run_gate(linked, "base")
        self.aside()


def is_running(pid_file):
    with open(pid_file, encoding="utf-8") as f:
        state = subprocess.run(["ps", "-o", "stat=", "-p", f.read().strip()], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def wait_for(condition, seconds=20):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("it did not happen in time")
        time.sleep(0.02)


if __name__ == "__main__":
    unittest.main()
