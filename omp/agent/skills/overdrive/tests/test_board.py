import atexit, copy, datetime, json, os, random, sys, tempfile, time, unittest, unittest.mock

HOME = tempfile.TemporaryDirectory(prefix="overdrive-board-test-")
atexit.register(HOME.cleanup)
os.environ["OVERDRIVE_HOME"] = HOME.name
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))

import board
from board import RunningClock, diff, node, nodes_by_id
from store import Store, now_iso

HOSTS = board.load_hosts()
WIDTHS = (53, 140)


class TernDocument:
    def __init__(self, root):
        self.root = copy.deepcopy(root)

    def find(self, id):
        return board.nodes_by_id(self.root)[id]

    def parent_of(self, id):
        return next(n for n in board.nodes_by_id(self.root).values() if any(c["id"] == id for c in n["c"]))

    def take_out(self, id):
        siblings = self.parent_of(id)["c"]
        return siblings.pop([c["id"] for c in siblings].index(id))

    def put_in(self, item, parent, before):
        siblings = self.find(parent)["c"]
        ids = [c["id"] for c in siblings]
        siblings.insert(len(ids) if before is None else ids.index(before), item)

    def apply(self, ops):
        for verb, id, *rest in copy.deepcopy(ops):
            if verb == "set":
                props = {**self.find(id)["p"], **rest[0]}
                self.find(id)["p"] = {k: v for k, v in props.items() if v is not None}
            elif verb == "del":
                self.take_out(id)
            elif verb == "move":
                parent, before = rest
                assert parent not in board.nodes_by_id(self.find(id)), f"{id} cannot move into itself"
                self.put_in(self.take_out(id), parent, before)
            else:
                parent, before, item = rest
                taken = set(board.nodes_by_id(self.root)) & set(board.nodes_by_id(item))
                assert not taken, f"these ids are already used: {taken}"
                self.put_in(item, parent, before)


def leaf(id, **props):
    return node(id, "text", **props)


def col(id, *children, **props):
    return node(id, "col", *children, **props)


def ids_of(tree):
    todo, ids = [tree], []
    while todo:
        item = todo.pop()
        ids.append(item["id"])
        todo += item["c"]
    return ids


def words_in(tree):
    return json.dumps(json.loads(board.encode(tree)), ensure_ascii=False)


class DifferTest(unittest.TestCase):
    def ops(self, old, new):
        before = copy.deepcopy((old, new))
        ops = diff(old, new)
        self.assertEqual((old, new), before)
        document = TernDocument(old)
        document.apply(ops)
        self.assertEqual(document.root, new)
        return ops

    def test_same_tree_sends_nothing(self):
        tree = col("main", leaf("a", x=1), col("b", leaf("c", spans=[{"t": "hi"}])))
        self.assertEqual(self.ops(tree, copy.deepcopy(tree)), [])

    def test_only_changed_props_are_sent_and_removed_ones_become_null(self):
        old, new = col("main", leaf("a", x=1, y=2, z=3)), col("main", leaf("a", x=1, y=5))
        self.assertEqual(self.ops(old, new), [["set", "a", {"y": 5, "z": None}]])

    def test_added_child_lands_before_its_next_sibling(self):
        old, new = col("main", leaf("a"), leaf("c")), col("main", leaf("a"), leaf("b"), leaf("c"))
        self.assertEqual(self.ops(old, new), [["add", "b", "main", "c", leaf("b")]])

    def test_deleting_a_branch_takes_one_op(self):
        old, new = col("main", col("a", leaf("a1"), leaf("a2")), leaf("b")), col("main", leaf("b"))
        self.assertEqual(self.ops(old, new), [["del", "a"]])

    def test_moving_one_of_many_children_takes_one_op(self):
        old = col("main", *map(leaf, "abcdef"))
        self.assertEqual(self.ops(old, col("main", *map(leaf, "fabcde"))), [["move", "f", "main", "a"]])
        self.assertEqual(self.ops(old, col("main", *map(leaf, "bcdefa"))), [["move", "a", "main", None]])

    def test_nested_change_does_not_touch_the_parents(self):
        old = col("main", col("a", col("b", leaf("c", x=1))))
        new = col("main", col("a", col("b", leaf("c", x=2), leaf("d"))))
        self.assertCountEqual([op[:2] for op in self.ops(old, new)], [["set", "c"], ["add", "d"]])

    def test_child_survives_when_its_parent_goes_away(self):
        old, new = col("main", col("a", leaf("kept")), leaf("b")), col("main", leaf("b"), leaf("kept"))
        self.assertEqual([op[0] for op in self.ops(old, new)], ["move", "del"])

    def test_child_can_move_into_a_new_parent(self):
        self.ops(col("main", leaf("a"), leaf("b")), col("main", leaf("a"), col("older", leaf("b"))))

    def test_changed_kind_is_built_again(self):
        self.ops(col("main", leaf("a"), leaf("b")), col("main", col("a", leaf("a1")), leaf("b")))

    def test_running_clock_is_sent_once(self):
        old, new = (node("w", "agent", stats={"age": RunningClock(1000)}) for _ in range(2))
        self.assertEqual(diff(old, new), [])
        self.assertEqual(len(diff(old, node("w", "agent", stats={"age": RunningClock(2000)}))), 1)

    def test_any_change_between_random_trees_arrives(self):
        chance = random.Random(7)

        def random_tree():
            ids = [f"n{i}" for i in range(14)]
            chance.shuffle(ids)
            nodes = [col("main")]
            for id in ids[:chance.randint(3, 14)]:
                item = node(id, chance.choice(("col", "col", "col", "row")), x=chance.randint(0, 2))
                chance.choice(nodes[:6])["c"].append(item)
                nodes.append(item)
            return nodes[0]

        for _ in range(300):
            self.ops(random_tree(), random_tree())


class RunTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="overdrive-board-run-")
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        os.mkdir(os.path.join(self.folder, "r"))
        self.path = os.path.join(self.folder, "r", "state.db")

    def store(self, path=None):
        store = Store(path or self.path)
        self.addCleanup(store.db.close)
        return store

    def demo(self):
        store = self.store()
        board.fill_demo(store)
        return store

    def view(self, store, tab="overview", cols=140):
        return board.View(board.merge({"r": board.snapshot(store)}), HOSTS, tab, cols)

    def tree(self, store, tab="overview", cols=140):
        return self.view(store, tab, cols).tree()

    def every_tree(self, store):
        for tab in board.TABS:
            for cols in WIDTHS:
                with self.subTest(tab=tab, cols=cols):
                    tree = self.tree(store, tab, cols)
                    ids = ids_of(tree)
                    self.assertEqual(len(ids), len(set(ids)))
                    yield tab, cols, tree


class TreeTest(RunTest):
    def test_empty_store(self):
        for _, _, tree in self.every_tree(self.store()):
            self.assertIn("No run here yet", words_in(tree))

    def test_demo_run_shows_what_needs_the_owner(self):
        store = self.demo()
        for cols in WIDTHS:
            shown = words_in(self.tree(store, cols=cols))
            for words in ("Merge the login page now", "Recommended", "aslaii-laptop", "offline for", "9 of 14", "merged straight to dev"):
                self.assertIn(words, shown)
        self.assertEqual(sum(1 for _ in self.every_tree(store)), 8)

    def test_finished_run_shows_its_result(self):
        store = self.demo()
        store.update("run", "run", state="done", endedAt=now_iso())
        for tab, _, tree in self.every_tree(store):
            if tab == "overview":
                shown = words_in(tree)
                self.assertIn("The run is finished", shown)
                self.assertNotIn("1 stuck", shown)
                self.assertIn("Not finished: ", shown)
                self.assertIn("Export orders", shown)
                self.assertNotIn("Everything the run made has been removed", shown)
            if tab == "log":
                self.assertIn("Exported 212 orders, totals match.", words_in(tree))

    def test_docs_with_few_fields(self):
        store = self.store()
        store.put("run", "run", {"run": "r", "project": "P", "mode": "sleep", "state": "active"})
        store.put("request", "R1", {"id": "R1", "text": "Do it", "state": "done"})
        store.put("decision", "D1", {"id": "D1", "question": "Which one?", "state": "open"})
        store.put("decision", "D2", {"id": "D2", "question": "And now?", "state": "advising"})
        for state in ("queued", "starting", "running", "idle", "blocked", "held", "reviving", "stopping", "done", "failed", "stopped"):
            store.put("worker", state, {"name": state, "state": state})
        store.put("host", "air", {"key": "air", "online": True})
        store.put("model", "m", {"model": "m"})
        store.put("limits", "all", {"items": []})
        for kind in ("gate", "verdict", "live", "landed"):
            store.put(kind, "done", {"worker": "done"})
        store.put("pattern", "P1", {"id": "P1", "name": "Copied code", "state": "open"})
        store.event("something_new", None, "A line of an unknown type")
        self.assertEqual(sum(1 for _ in self.every_tree(store)), 8)

    def test_states_are_told_in_plain_words(self):
        store = self.store()
        store.put("run", "run", {"run": "r", "project": "P", "mode": "you", "state": "active"})
        store.put("worker", "a", {"name": "a", "title": "Search", "state": "idle"})
        store.put("worker", "b", {"name": "b", "title": "Photos", "state": "held"})
        shown = words_in(self.tree(store))
        self.assertIn("Waiting for the orchestrator", shown)
        self.assertIn("Paused for the Claude limit", shown)

    def test_landing_badges(self):
        view = self.view(self.demo())
        for landed, words in (({"state": "merged", "target": "dev"}, "merged to dev"), ({"state": "merged", "testflight": "build 3"}, "on TestFlight"),
                              ({"state": "pr open"}, "PR open"), ({"state": "on branch"}, "on branch"), ({"state": "failed"}, "landing failed")):
            self.assertEqual(view.landed_badge(landed)["text"], words)

    def test_each_provider_gets_one_card_that_says_how_it_is_going(self):
        store, hour = self.demo(), 3600 * 1000

        def reading(provider, id, used, hours_left, hours):
            return {"provider": provider, "id": id, "used": used, "resetsAt": time.time() * 1000 + hours_left * hour, "spanMs": hours * hour}
        store.put("limits", "all", {"at": now_iso(), "items": [
            reading("newcomer", "day", 0.8, 1, 24), reading("antigravity-cli", "gemini-week", 0.93, 12, 168),
            reading("antigravity-cli", "gemini-5h", 0.2, 1, 5), reading("anthropic", "anthropic:5h", 0.5, 3, 5),
            reading("opencode-go", "weekly", 0.3, 14, 168)]})
        cards = next(part for part in board.ModelsTab(self.view(store)).limits() if part)["c"]
        self.assertEqual([(card["p"]["head"][0]["t"], card["p"]["icon"], card["c"][0]["p"]["text"]) for card in cards], [
            ("Claude", "provider:anthropic", "Going fast"), ("Gemini", "provider:gemini", "Nearly used up"),
            ("OpenCode", "provider:opencode", "Plenty left"), ("newcomer", "provider:newcomer", "Running low")])
        self.assertEqual([window["id"] for window in cards[1]["c"][1]["c"]], ["l:antigravity-cli:gemini-5h", "l:antigravity-cli:gemini-week"])

    @staticmethod
    def meter(view, item):
        return next(part["p"] for part in board.ModelsTab(view).limit(item)["c"] if part["k"] == "meter")

    def test_replies_come_from_the_files_of_this_mac_and_of_other_machines(self):
        store, now = self.demo(), time.time()

        def write(folder, worker, *replies, end="\n"):
            os.makedirs(os.path.join(self.folder, "r", folder), exist_ok=True)
            with open(os.path.join(self.folder, "r", folder, f"{worker}.jsonl"), "a") as f:
                f.write("\n".join(json.dumps({"kind": "req", "t": (now - ago) * 1000, "model": model, "usage": {"output": tokens, "cost": 1}})
                                  for ago, model, tokens in replies) + end)
        write("inbox", "near", (50 * 3600, board.OPUS, 1), (30, board.OPUS, 10), (20, board.OPUS, 20))
        write("replies", "far", (10, board.NEON, 40))
        write("sends", "near", (5, board.OPUS, 999))
        write("inbox", "near", (4, board.FABLE, 80), end="")
        replies = board.Replies(self.folder)
        self.assertTrue(replies.read(["r"]))
        self.assertFalse(replies.read(["r"]))
        view = board.View({**board.merge({"r": board.snapshot(store)}), "replies": replies.recent}, HOSTS, "models", now=now)
        self.assertEqual([[r["usage"]["output"] for r in row] for row in view.replies_in_a_row()], [[40], [20, 10]])
        write("inbox", "near", end="\n")
        replies.next_read = 0
        self.assertTrue(replies.read(["r"]))
        self.assertEqual(replies.recent[-1]["usage"]["output"], 80)
        for cols in WIDTHS:
            tree = board.View({**board.merge({"r": board.snapshot(store)}), "replies": replies.recent}, HOSTS, "models", cols, now).tree()
            self.assertEqual(len(ids_of(tree)), len(set(ids_of(tree))))
            self.assertIn("Latest replies", words_in(tree))
        self.assertTrue(replies.missing({"r/other": {"state": "running", "inboxOffset": 5}}))
        self.assertFalse(replies.missing({"r/far": {"state": "running", "inboxOffset": 5}}))

    def models_tab(self, range, *replies, now=None, cols=204):
        """Each reply is (hours ago, model, tokens)."""
        now = now or time.time()
        store = self.store()
        store.put("run", "run", {"run": "r", "project": "P", "mode": "you", "state": "active"})
        recent = [{"t": (now - hours * 3600) * 1000, "model": model, "usage": {"output": tokens, "cost": 1}, "worker": "r/a"} for hours, model, tokens in replies]
        return board.ModelsTab(board.View({**board.merge({"r": board.snapshot(store)}), "replies": recent}, HOSTS, "models", cols, now, range))

    def test_numbers_table_and_chart_cover_the_same_range(self):
        replies = [(30, board.OPUS, 7), (5, board.OPUS, 400), (3, board.FABLE, 200), (0.5, board.OPUS, 100)]
        for range, written, models in (("1h", "100", ["Opus"]), ("4h", "300", ["Fable", "Opus"]), ("day", "700", ["Opus", "Fable"])):
            tab = self.models_tab(range, *replies)
            self.assertEqual(tab.figures()["p"]["items"][0]["value"], written)
            self.assertEqual([row["id"] for row in tab.table()["p"]["rows"]], models)
            drawn = tab.tokens_over_time()["c"][1]["p"]["series"]
            self.assertEqual(sum(sum(one["values"]) for one in drawn), int(written))

    def test_a_free_model_counts_with_everything_it_read_and_wrote(self):
        tab = self.models_tab("1h", (0.5, board.OPUS, 100), (0.4, "stencil/meta/muse-glimmer-1.5", 10))
        tab.replies[1]["usage"].update(input=20, cacheRead=270, cacheWrite=0, cost=0)
        donut = tab.tokens_by_model()["c"][1]["p"]
        self.assertEqual({one["label"]: one["value"] for one in donut["series"]}, {"Opus": 100, "muse-glimmer-1.5": 300})
        self.assertEqual(donut["total"], "400")
        self.assertIn("400", words_in(tab.tokens_by_worker()))
        self.assertEqual(tab.figures()["p"]["items"][0], {"label": "Total tokens", "value": "400", "sub": "68% cached"})
        cells = {row["id"]: row["cells"] for row in tab.table()["p"]["rows"]}["muse-glimmer-1.5"]
        self.assertEqual((cells["used"], cells["written"]), ("300", "10"))

    def test_replies_without_any_tokens_draw_no_share(self):
        for cols in WIDTHS:
            tab = self.models_tab("1h", (0.5, board.OPUS, 0), cols=cols)
            self.assertIsNone(tab.tokens_by_model())
            self.assertIsNone(tab.tokens_by_worker())
            self.assertEqual(tab.figures()["p"]["items"][0]["value"], "0")
            tab.body()

    def test_narrow_panes_get_half_as_many_bars_with_the_same_total(self):
        replies = [(hours, board.OPUS, 10) for hours in (3.99, 3, 2, 1, 0.01)]
        drawn = [self.models_tab("4h", *replies, cols=cols).tokens_over_time()["c"][1]["p"]["series"][0]["values"] for cols in (204, 120, 53)]
        self.assertEqual([sum(values) for values in drawn], [50, 50, 50])
        self.assertTrue(len(drawn[1]) == len(drawn[2]) <= 25)

    def test_a_model_has_the_same_place_and_color_in_every_chart(self):
        replies = [(hours, model, 5) for hours in (3, 2.9, 0.9, 0.8, 0.3, 0.1) for model in (board.OPUS, board.FABLE)] + [(3, board.NEON, 5)]
        orders = []
        for range in ("1h", "day"):
            tab = self.models_tab(range, *replies)
            kinds = {}
            for part in (tab.tokens_over_time(), tab.tokens_by_model()):
                chart = part["c"][1]["p"]
                kinds[chart["kind"]] = [one["label"] for one in chart["series"]]
            self.assertEqual(set(kinds), {"bars", "donut"})
            orders += kinds.values()
        self.assertTrue(all(order == orders[0] for order in orders))

    def test_the_time_before_is_compared_only_when_it_is_known(self):
        replies = [(47.9, board.OPUS, 5), (1.5, board.OPUS, 50), (0.5, board.OPUS, 100)]

        def comparison(range, replies):
            return self.models_tab(range, *replies).figures()["p"]["items"][0]["sub"]
        self.assertEqual(comparison("1h", replies), "0% cached, 50 the hour before")
        self.assertEqual(comparison("1h", replies[1:]), "0% cached")
        self.assertEqual(comparison("day", [(48.5, board.OPUS, 5), (30, board.OPUS, 40), (1, board.OPUS, 9)]), "0% cached, 40 the day before")
        self.assertIsNone(self.models_tab("1h", *replies).scope())
        self.assertIn("since", words_in(self.models_tab("4h", *replies[1:]).scope()))

    def test_a_range_without_replies_says_so(self):
        for cols in WIDTHS:
            self.assertIn("No model has answered in the last hour.", words_in(node("x", "col", *self.models_tab("1h", (2, board.OPUS, 5), cols=cols).body())))
            self.assertIn("No model has answered yet", words_in(node("x", "col", *self.models_tab("1h", cols=cols).body())))

    def test_the_tick_of_each_limit_moves_to_the_right_until_the_reset(self):
        view, now = self.view(self.demo()), time.time()
        view.now = now
        for provider in ("anthropic", "antigravity-cli", "opencode-go"):
            for hours_left, at in ((5, 0), (1, 0.8), (-1, 1)):
                item = {"provider": provider, "id": "w", "used": 0.1, "resetsAt": (now + hours_left * 3600) * 1000, "spanMs": 5 * 3600 * 1000}
                self.assertEqual([mark["at"] for mark in self.meter(view, item)["marks"]], [at])
            self.assertNotIn("marks", self.meter(view, {"provider": provider, "id": "w", "used": 0.1, "resetsAt": None}))
        monthly = {"provider": "opencode-go", "id": "monthly", "used": 0.1, "resetsAt": (now + 15 * 24 * 3600) * 1000, "spanMs": None}
        self.assertEqual(self.meter(view, monthly)["marks"][0]["at"], 0.5)

    def test_a_model_glimmers_only_while_it_is_used(self):
        store = self.store()
        store.put("run", "run", {"run": "r", "project": "P", "mode": "you", "state": "active"})
        store.put("model", "claude-opus-5-6", {"model": "claude-opus-5-6", "requests": 1})
        store.put("worker", "a", {"name": "a", "state": "running", "model": f"{board.OPUS}:high"})
        for cols in WIDTHS:
            self.assertIn("shimmer", json.dumps(self.tree(store, "models", cols)))
        store.update("worker", "a", state="idle")
        self.assertNotIn("shimmer", json.dumps(self.tree(store, "models")))
        data = {**board.merge({"r": board.snapshot(store)}), "repliedAt": {"claude-opus-5-6": 1000}}
        self.assertEqual(board.View(data, HOSTS, now=1030).in_use, {"claude-opus-5-6"})
        self.assertEqual(board.View(data, HOSTS, now=1061).in_use, set())

    def test_fresh_limits_replace_only_the_providers_they_read(self):
        fresh = board.FreshLimits()
        data = {"limits": {"all": {"at": now_iso(), "items": [{"provider": "a", "id": "x", "used": 0.1}, {"provider": "b", "id": "y", "used": 0.2}]}}}
        fresh.read(lambda: {"reports": [{"provider": "a", "limits": [{"id": "x", "amount": {"usedFraction": 0.5}}]}]})
        fresh.read(lambda: json.loads("broken"))
        self.assertEqual({i["provider"]: i["used"] for i in fresh.put_into(data)["limits"]["all"]["items"]}, {"a": 0.5, "b": 0.2})

    def test_the_battery_of_a_mac_and_of_a_linux_laptop_is_understood(self):
        mac = "Now drawing from 'AC Power'\n -InternalBattery-0 (id=1)\t{} present: true"
        for printed, level, power, tone in ((mac.format("100%; charged; 0:00 remaining"), 1, "plugged in", None),
                                            (mac.format("99%; finishing charge; 0:05 remaining"), 0.99, "charging", "success"),
                                            (mac.format("8%; charging; (no estimate)"), 0.08, "charging", "success"),
                                            (mac.format("80%; AC attached; not charging"), 0.8, "plugged in", None),
                                            (mac.format("19%; discharging; 1:27 remaining"), 0.19, "on battery", "warning"),
                                            ("7%; Discharging;", 0.07, "on battery", "error"), ("60%; Not charging;", 0.6, "plugged in", None),
                                            ("50%; Unknown;", 0.5, None, None)):
            batteries = board.Batteries()
            batteries.keep("air", printed)
            reading = batteries.readings["air"]
            self.assertEqual((reading["level"], reading["power"], board.battery_tone(reading)), (level, power, tone))
        nothing = board.Batteries()
        nothing.keep("air", "Now drawing from 'AC Power'")
        self.assertEqual((nothing.readings, nothing.found_news()), ({}, False))

    def test_the_battery_is_shown_until_its_reading_is_old(self):
        batteries, data = board.Batteries(), board.merge({"r": board.snapshot(self.demo())})
        batteries.keep("air", "0%; discharging;")
        batteries.keep("laptop", "80%; charging;")
        data = batteries.put_into(data)
        for cols in (53, 120, 204):
            for tab, words in (("overview", "Battery 80%, charging"), ("devices", '"charging"')):
                self.assertIn(words, words_in(board.View(data, HOSTS, tab, cols).tree()))
        later = board.View(data, HOSTS, "devices", 204, time.time() + board.BATTERY_OLD_AFTER + 1)
        self.assertNotIn("charging", words_in(later.tree()))
        data["host"]["laptop"]["online"] = False
        self.assertIn(": 80%, charging.", words_in(board.View(data, HOSTS, "devices", 204).tree()))

    def test_code_health_tells_each_check(self):
        store = self.demo()
        for cols in WIDTHS:
            shown = words_in(self.tree(store, "log", cols)).lower()
            for words in ("2 things to fix", "tests prove the change", "tests prove nothing new", "no test", "seen working live", "src/lib/price.ts:41"):
                self.assertIn(words, shown)

    def test_checks_of_an_older_version_do_not_count(self):
        store = self.demo()
        self.assertEqual([tone for _, tone in self.view(store).health_checks("r/export-orders")], ["success"] * 4)
        store.update("worker", "export-orders", head="newer")
        self.assertNotIn("success", [tone for _, tone in self.view(store).health_checks("r/export-orders")])

    def test_the_log_leads_with_the_task_and_leaves_out_noise(self):
        store = self.store()
        store.put("run", "run", {"run": "r", "project": "P", "mode": "you", "state": "active"})
        store.put("worker", "a", {"name": "a", "title": "Search", "state": "running"})
        store.event("live", "a", "Search was used live at 3fbc1629f by b")
        store.event("turn_ended", "a", "Search ended a turn")
        shown = words_in(self.tree(store, "log"))
        self.assertIn("Was used live by b", shown)
        self.assertNotIn("ended a turn", shown)
        self.assertEqual(self.view(store).about_whom("Searching is slow", "r"), (None, "Searching is slow"))

    def test_the_filter_of_the_log_shows_one_kind(self):
        store = self.store()
        store.put("run", "run", {"run": "r", "project": "P", "mode": "you", "state": "active"})
        store.event("message", None, "Hello there")
        store.event("worker_crashed", None, "It fell over")
        data = board.merge({"r": board.snapshot(store)})
        for show, seen, hidden in (("problem", "It fell over", "Hello there"), ("message", "Hello there", "It fell over")):
            view = board.View(data, HOSTS, "log", 204, show=show)
            shown = json.dumps(view.tree())
            self.assertIn(seen, shown)
            self.assertNotIn(hidden, shown)
            bars = next(chart for chart in nodes_by_id(view.tree()).values() if chart["id"] == "happened.c")
            self.assertEqual(sum(sum(one["values"]) for one in bars["p"]["series"]), 2)

    def test_every_check_is_visible_at_every_width(self):
        store = self.demo()
        for cols in WIDTHS:
            ids = nodes_by_id(self.tree(store, "log", cols))
            self.assertTrue(all(f"health:r/export-orders.{label}.t" in ids for label in board.CHECK_NAMES))

    def test_cpu_of_an_hour_has_gaps_and_joins_the_runs(self):
        store, now = self.demo(), 1_800_000_000
        minute = now // 60
        data = board.merge({"r": board.snapshot(store)})
        self.assertIn("2m ago", json.dumps(board.View(data, HOSTS, "devices", 204, now).cpu_chart("air", data["host"]["air"])))
        data["cpu"]["air"] = {minute - 30: 0.5, minute - 29: 0.7, minute: 0.2}
        values = board.View(data, HOSTS, "devices", 204, now).cpu_chart("air", data["host"]["air"])["c"][1]["p"]["series"]
        self.assertEqual((len(values), values[:3], values[-1]), (31, [50, 70, None], 20))
        long_ago = {**data, "cpu": {"air": {minute - 1000: 0.9, **data["cpu"]["air"]}}}
        self.assertEqual(len(board.View(long_ago, HOSTS, "devices", 204, now).cpu_chart("air", data["host"]["air"])["c"][1]["p"]["series"]), 61)
        one, two = board.snapshot(store), board.snapshot(store)
        one["cpu"], two["cpu"] = {"air": {"points": [[1, 0.1]]}}, {"air": {"points": [[2, 0.2]]}}
        self.assertEqual(board.merge({"a": one, "b": two})["cpu"]["air"], {1: 0.1, 2: 0.2})

    def test_the_open_board_collects_cpu_without_counting_a_reading_twice(self):
        runs = board.Runs(tempfile.mkdtemp())
        at = datetime.datetime.fromtimestamp(1_800_000_030).astimezone().isoformat()
        for _ in range(2):
            runs.data = {"host": {"air": {"at": at, "history": [0.1] * 16 + [0.5, 0.7]}}, "cpu": {}}
            runs.add_cpu_seen()
        self.assertEqual({minute: runs.cpu_seen["air"][minute][1] for minute in runs.cpu_seen["air"]}, {30_000_000: 16, 29_999_999: 2})

    def test_moving_between_real_trees(self):
        store = self.demo()
        trees = [self.tree(store, tab, cols) for tab in board.TABS for cols in WIDTHS]
        store.update("run", "run", state="done", endedAt=now_iso())
        trees.append(self.tree(store))
        for old, new in zip(trees, trees[1:]):
            document = TernDocument(old)
            document.apply(diff(old, new))
            self.assertEqual(document.root, new)

    def test_a_quiet_store_sends_nothing(self):
        data, now = board.merge({"r": board.snapshot(self.demo())}), 1800000000
        for tab in board.TABS:
            old, new = (board.View(data, HOSTS, tab, 140, now).tree() for _ in range(2))
            self.assertEqual(diff(old, new), [])


class SeveralRunsTest(RunTest):
    def second_run(self, name="second"):
        os.mkdir(os.path.join(self.folder, name))
        store = self.store(os.path.join(self.folder, name, "state.db"))
        board.fill_second_demo(store)
        return store

    def runs(self, **options):
        runs = board.Runs(self.folder, **options)
        self.addCleanup(runs.close)
        runs.found_news()
        return runs

    def test_one_board_shows_all_runs_and_their_machines_once(self):
        self.demo()
        self.second_run()
        data = self.runs().data
        for tab in board.TABS:
            for cols in WIDTHS:
                tree = board.View(data, HOSTS, tab, cols).tree()
                self.assertEqual(len(ids_of(tree)), len(set(ids_of(tree))))
        shown = words_in(board.View(data, HOSTS).tree())
        for words in ("SheCrafts", "Penny bug fixes", "10 of 17 done", "Being worked on", "What's left", "Rename the export button"):
            self.assertIn(words, shown)
        self.assertEqual(ids_of(board.View(data, HOSTS).tree()).count("on:laptop"), 1)
        self.assertEqual(shown.count("Machines"), 1)

    def test_tasks_are_sorted_by_what_happens_with_them(self):
        store = self.second_run()
        view = board.View(board.merge({"p": board.snapshot(store)}), HOSTS)
        body = next(part for part in view.run_section("p")["c"] if part["id"] == "run:p.body")
        parts = {part["id"]: words_in(part) for column in body["c"] for part in column["c"]}
        self.assertIn("Save the right price", parts["run:p.now"])
        self.assertIn("Running the parser tests", words_in(body["c"][1]))
        self.assertIn("Not started yet", parts["run:p.left"])
        self.assertIn("Correct the microphone text", parts["run:p.done"])

    def test_one_worker_on_two_tasks_is_shown_once(self):
        store = self.second_run()
        store.update("request", "R2", state="working")
        store.put("worker", "judge", {"name": "judge", "title": "Judge both", "role": "quality", "state": "running", "requests": ["R1", "R2"]})
        store.update("worker", "price", state="idle")
        shown = words_in(board.View(board.merge({"p": board.snapshot(store)}), HOSTS).tree())
        self.assertEqual(shown.count("Judge both"), 1)

    def test_a_helper_on_two_tasks_does_not_change_their_titles(self):
        store = self.second_run()
        store.put("worker", "join", {"name": "join", "title": "Join both", "role": "worker", "state": "running", "requests": ["R1", "R2"]})
        view = board.View(board.merge({"p": board.snapshot(store)}), HOSTS)
        self.assertEqual([view.task_title(view.data["request"][f"p/{id}"]) for id in ("R1", "R2")], ["Save the right price", "Rename the export button"])

    def timed(self, *workers):
        """Each worker is (name, state, machine, started and ended in minutes before now)."""
        now, store = time.time(), self.store()
        store.put("run", "run", {"run": "r", "project": "P", "mode": "you", "state": "active"})
        for name, state, host, begun, ended in workers:
            at = {"startedAt": (now - begun * 60) * 1000, "endedAt": (now - ended * 60) * 1000 if ended else None}
            store.put("worker", name, {"name": name, "title": name, "state": state, "host": host, **at})
        return board.View(board.merge({"r": board.snapshot(store)}), HOSTS, "overview", 204, now)

    def test_lanes_are_drawn_to_scale(self):
        view = self.timed(("first", "done", "air", 100, 50), ("second", "running", "laptop", 25, None), ("early", "done", "air", 80, 79))
        lanes = {row["id"]: next(part for part in row["c"] if part["k"] == "meter")["p"]["parts"]
                 for row in view.timeline("r")["c"] if row["id"].startswith("w:")}
        self.assertEqual([part["value"] for part in lanes["w:r/first"]], [0, 0.5])
        self.assertEqual([part["value"] for part in lanes["w:r/second"]], [0.75, 0.25])
        self.assertEqual(lanes["w:r/second"][1]["token"], "accent")

    def test_long_timelines_fold_the_earliest_workers(self):
        view = self.timed(*((f"w{i}", "done", "air", 100 - i, 90 - i) for i in range(12)))
        rows = view.timeline("r")["c"]
        self.assertEqual(rows[1]["id"], "w:r/w11")
        self.assertIn("5 earlier", words_in(rows[-1]))

    def test_bars_and_donut_count_the_same_work(self):
        view = self.timed(("a", "done", "air", 60, 30), ("b", "done", "air", 30, 0.01), ("c", "running", "laptop", 30, None))
        bars = {one["label"]: one["values"] for one in view.workers_over_time()["c"][1]["p"]["series"]}
        self.assertLessEqual(max(bars[HOSTS["air"]["name"]]), 1)
        donut = {one["label"]: one["value"] for one in view.time_by_machine()["c"][1]["p"]["series"]}
        self.assertEqual((donut[HOSTS["air"]["name"]], donut[HOSTS["laptop"]["name"]]), (1.0, 0.5))

    def test_a_task_starts_with_its_ticket(self):
        view = self.timed()
        for said, shown in (("AB-12, app PR 34 (bugfix/ab-12), flag x: verify the sound", ["AB-12", "  Verify the sound"]),
                            ("https://x.net/browse/AB-56 move the ticket", ["AB-56", "  Move the ticket"]),
                            ("Fix it: now", ["Fix it: now"])):
            self.assertEqual([part["t"] for part in view.task_words({"run": "r", "key": "r/R1", "text": said})], shown)

    def test_shell_code_is_not_shown_as_progress(self):
        store = self.second_run()
        store.update("worker", "price", tool={"name": "bash", "intent": "cd $TMPDIR; make"})
        self.assertNotIn("TMPDIR", words_in(board.View(board.merge({"p": board.snapshot(store)}), HOSTS).tree()))

    def test_the_newest_reading_of_a_machine_wins_and_model_use_adds_up(self):
        old, new = self.demo(), self.second_run()
        new.put("host", "air", {"key": "air", "online": True, "cpu": 0.99, "at": "2099-01-01T00:00:00+00:00"})
        for store in (old, new):
            store.put("model", "m", {"model": "m", "requests": 2, "cost": 1.5})
        data = self.runs().data
        self.assertEqual(data["host"]["air"]["cpu"], 0.99)
        self.assertEqual(data["model"]["m"], {"model": "m", "requests": 4, "cost": 3.0})

    def test_a_new_run_joins_an_open_board_and_an_old_one_stays_out(self):
        self.demo()
        self.second_run("over").update("run", "run", state="done")
        runs = self.runs()
        self.assertEqual(list(runs.data["runs"]), ["r"])
        self.assertFalse(runs.found_news())
        self.second_run()
        self.assertTrue(runs.found_news())
        self.assertEqual(sorted(runs.data["runs"]), ["r", "second"])
        self.assertEqual(list(self.runs(only="over").data["runs"]), ["over"])


class SourceTest(RunTest):
    def test_reads_only_after_a_change(self):
        store = self.demo()
        source = board.Source(self.path)
        self.addCleanup(source.close)
        self.assertTrue(source.found_news())
        self.assertFalse(source.found_news())
        store.update("run", "run", mode="sleep")
        self.assertTrue(source.found_news())
        self.assertEqual(source.data["run"]["mode"], "sleep")

    def test_missing_file_is_not_created_and_a_new_one_is_picked_up(self):
        source = board.Source(self.path)
        self.addCleanup(source.close)
        self.assertFalse(source.found_news())
        self.assertFalse(os.path.exists(self.path))
        self.store().put("run", "run", {"project": "First"})
        self.assertTrue(source.found_news())
        for name in os.listdir(os.path.dirname(self.path)):
            os.rename(os.path.join(os.path.dirname(self.path), name), os.path.join(os.path.dirname(self.path), "old-" + name))
        self.assertTrue(source.found_news())
        self.assertEqual((source.missing, source.data["run"]["project"]), (True, "First"))
        self.store().put("run", "run", {"project": "Second"})
        self.assertTrue(source.found_news())
        self.assertEqual((source.missing, source.data["run"]["project"]), (False, "Second"))


class LiveBoardTest(RunTest):
    def setUp(self):
        super().setUp()
        self.run_store = self.demo()
        self.sent = []
        source = board.Runs(self.folder)
        self.addCleanup(source.close)
        source.found_news()
        self.board = board.Board(source, HOSTS, "overview", 140, lambda verb, body: self.sent.append(body))

    def draw(self, now):
        self.board.draw(now)
        self.board.receive("e", {"ev": "ack", "s": self.board.frames_sent})

    def test_tab_switch_scrolls_to_the_top(self):
        self.draw(1000)
        self.assertEqual(self.sent[0]["ops"][0][:3], ["add", "main", board.SURFACE])
        for change in (lambda: self.board.press("2"), lambda: self.board.receive("e", {"ev": "select", "id": "tabs", "item": "log"})):
            change()
            self.draw(1000)
            self.assertEqual(self.sent[-1]["ops"][-1], ["scroll", "main", "start"])
        self.assertEqual(len(self.sent), 3)

    def test_the_log_filter_is_picked_by_mouse_or_key(self):
        self.board.press("f")
        self.assertEqual(self.board.show, "all")
        self.board.switch("log")
        self.board.press("F")
        self.assertEqual(self.board.show, "message")
        self.board.receive("e", {"ev": "select", "id": "show", "item": "problem"})
        self.assertEqual(self.board.show, "problem")

    def test_the_range_is_picked_by_mouse_or_key_and_stays(self):
        self.board.source.data["replies"] = [{"t": 1000, "model": board.OPUS, "usage": {"output": 5}, "worker": "r/a"}]
        self.board.press("r")
        self.assertEqual(self.board.range, "1h")
        self.board.switch("models")
        self.draw(1000)
        self.board.receive("e", {"ev": "select", "id": "range", "item": "6h"})
        self.draw(1000)
        self.assertEqual(self.board.shown and self.board.range, "6h")
        self.assertNotIn(["scroll", "main", "start"], self.sent[-1]["ops"])
        self.board.switch("log")
        self.board.switch("models")
        self.assertEqual(self.board.range, "6h")
        for key, range in (("r", "12h"), ("r", "day"), ("r", "1h"), ("R", "day")):
            self.board.press(key)
            self.assertEqual(self.board.range, range)
        self.board.receive("e", {"ev": "select", "id": "range", "item": "nonsense"})
        self.assertEqual(self.board.range, "day")

    def test_a_machine_added_while_the_board_is_open_appears(self):
        added = {**HOSTS, "new": {**HOSTS["laptop"], "name": "Added later"}}
        with unittest.mock.patch.object(board, "load_hosts", side_effect=[ValueError("half written"), added]):
            self.board.look()
            self.assertEqual(self.board.hosts, HOSTS)
            self.board.look()
        self.board.switch("devices")
        self.draw(1000)
        self.assertIn("Added later", json.dumps(self.sent[-1]))

    def test_waits_for_tern_to_draw(self):
        for tab in ("overview", "models", "devices", "log"):
            self.board.switch(tab)
            self.board.draw(1000)
        self.assertEqual(len(self.sent), 2)
        self.board.receive("e", {"ev": "ack", "s": 2})
        self.board.draw(1000)
        self.assertEqual(len(self.sent), 3)

    def test_hidden_board_sends_nothing_until_it_is_seen(self):
        self.board.receive("e", {"ev": "visible", "visible": False})
        self.draw(1000)
        self.assertEqual(self.sent, [])
        self.board.receive("e", {"ev": "visible", "visible": True})
        self.draw(1000)
        self.assertEqual(len(self.sent), 1)

    def test_the_board_closes_when_the_run_it_showed_ends(self):
        self.board.look()
        self.assertFalse(self.board.is_finished())
        self.run_store.update("run", "run", state="done")
        self.board.look()
        self.assertTrue(self.board.is_finished())

    def test_a_board_of_a_finished_run_stays_open(self):
        self.run_store.update("run", "run", state="done")
        runs = board.Runs(self.folder, "r")
        self.addCleanup(runs.close)
        runs.found_news()
        opened_later = board.Board(runs, HOSTS, "overview", 140, self.board.send)
        opened_later.look()
        self.assertFalse(opened_later.is_finished())

    def test_resize_redraws_for_the_new_width(self):
        self.draw(1000)
        self.board.receive("e", {"ev": "resize", "cols": 53})
        self.draw(1000)
        self.assertNotIn("side", ids_of(self.board.shown))

    def test_a_rejected_op_sends_the_whole_board_again(self):
        self.draw(1000)
        self.board.receive("e", {"ev": "error", "op": 0})
        self.draw(1000)
        self.assertEqual([op[:2] for op in self.sent[-1]["ops"]], [["del", "main"], ["add", "main"]])


class WireTest(RunTest):
    def test_split_messages_and_keys(self):
        whole = b'1\x1b_tsp;e;{"ev":"ack","s":3}\x1b\\\x1b[?62;4cq'
        for cut in range(len(whole) + 1):
            first, keys, rest = board.parse(whole[:cut])
            second, more_keys, rest = board.parse(rest + whole[cut:])
            self.assertEqual(first + second, [("e", {"ev": "ack", "s": 3}), ("attributes", {})])
            self.assertEqual((keys + more_keys, rest), (["1", "q"], b""))

    def test_long_messages_are_cut_and_can_be_joined(self):
        body = {"text": "words and numbers 123 " * 40}
        pieces = [p[len("\x1b_tsp;f;"):-len("\x1b\\")] for p in board.packets("f", body, size=100)]
        self.assertTrue(all(p.startswith("c=board;m=1;") for p in pieces[:-1]))
        joined = "".join(p[len("c=board;m=1;"):] for p in pieces[:-1]) + pieces[-1][len("c=board;"):]
        self.assertEqual(json.loads(joined), body)

    def test_replay_is_valid(self):
        self.demo()
        source = board.Runs(self.folder)
        self.addCleanup(source.close)
        source.found_news()
        replay = self.path + ".jsonl"
        for tab in board.TABS:
            for cols in WIDTHS:
                board.record(replay, source, HOSTS, tab, cols)
                with open(replay, encoding="utf-8") as f:
                    lines = [json.loads(line) for line in f]
                self.assertEqual([line["verb"] for line in lines], ["o", "s", "f"])
                self.assertEqual(lines[-1]["body"]["ops"][0][:4], ["add", "main", board.SURFACE, None])


if __name__ == "__main__":
    unittest.main()
