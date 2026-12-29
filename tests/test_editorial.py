import copy
import contextlib
import io
import hashlib
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from editorial import (
    Editor,
    providers,
    enrich,
    localize,
    cited,
    request_json,
    SCREEN,
    bind_references,
    source_blocks,
    step_blocks,
    lesson_result,
    appears,
    figure,
    invented_decimals,
)
from kaggle_web import SourceUnavailable
from refresh import sync_one

RAW = "Cell 1:\ntrain = GroupKFold(5)\nCell 2:\nmodel.fit(train)"
COMP = {"id": "comp", "title": "Demo", "summary": "Predict a value", "metric": "MAE"}
ITEM = {
    "id": "k-123",
    "competitionID": "comp",
    "published": "2020-01-01",
    "title": "Original",
    "originalTitle": "Original",
    "fingerprint": hashlib.sha256(RAW.encode()).hexdigest(),
    "evidence": {"kind": "public", "score": "0.9", "rank": 1},
    "sources": [{"url": "https://www.kaggle.com/code/a/b?scriptVersionId=123"}],
    "awaitingExplanation": True,
    "steps": [],
}
KEYS = providers({"OPENAI_API_KEY": "test-openai", "DEEPSEEK_API_KEY": "test-deepseek"})
YES = dict(
    selected=True,
    reason="可以复现分组验证和拟合。",
    reference="Cell 1",
    quote="GroupKFold(5)",
)
LESSON = dict(
    title="分组验证",
    titleEN="Group folds",
    summary="按组划分样本。",
    summaryEN="Split by group.",
    takeaway="检查各折。",
    takeawayEN="Inspect the folds.",
    exercise={"zh": "对比各折。", "en": "Compare folds."},
    tags=["GroupKFold"],
    steps=[
        dict(
            title="划分",
            titleEN="Split",
            body="分组验证。",
            bodyEN="Group validation.",
            why="同组样本不跨折。",
            whyEN="Groups never span folds.",
            limit="未报告收益。",
            limitEN="No gain is reported.",
            reference="Cell 1",
            quote="GroupKFold(5)",
        ),
        dict(
            title="拟合",
            titleEN="Fit",
            body="模型拟合。",
            bodyEN="Fit the model.",
            why="用训练折拟合。",
            whyEN="Fit on training folds.",
            limit="无对照。",
            limitEN="No baseline.",
            reference="Cell 2",
            quote="model.fit(train)",
        ),
    ],
    findings=[],
    evidence={"rank": 42},
    sources=[{"url": "https://untrusted.example"}],
)
REPORT = (
    "## Setup\nFive group folds.\n"
    "## Results\nAUC by context rows: 107,000 gives 0.946076; 214,000 gives 0.946175; "
    "the last step added +14.2u. Pseudo-labels cost −0.13u.\n"
    "## Notes\nOne seed, fold 0 only."
)


def finding(**chart):
    return dict(
        claim="上下文越多 AUC 越高，从 0.946076 升到 0.946175。",
        claimEN="More context raised AUC from 0.946076 to 0.946175.",
        setup="同一折、同一模型，只改上下文行数。",
        setupEN="Same fold and model; only context rows change.",
        caveat="只用了一个种子。",
        caveatEN="A single seed.",
        reference="## Results",
        quote="AUC by context rows",
        chart=chart or None,
    )


def write(*findings):
    doc = copy.deepcopy(LESSON)
    for number, (step, ref) in enumerate(zip(doc["steps"], ("## Setup", "## Results")), 1):
        step.update(evidenceID=number, reference=ref, quote=REPORT.split(ref + "\n")[1][:12])
    doc["findings"] = list(findings)
    return doc


class EditorialTests(unittest.TestCase):
    def run_editor(self, item, transport, configured=None, budget=8):
        editor = Editor(KEYS if configured is None else configured, transport, budget)
        with contextlib.redirect_stdout(io.StringIO()):
            enrich({item["id"]: item}, {"comp": COMP}, lambda _: RAW, "now", editor)
        return editor

    def test_both_providers_and_independent_leaderboard(self):
        for keys, expected in [
            (KEYS, ["deepseek", "deepseek"]),
            ({"openai": KEYS["openai"]}, ["openai", "openai"]),
            ({"deepseek": KEYS["deepseek"]}, ["deepseek", "deepseek"]),
        ]:
            item = copy.deepcopy(ITEM)
            transport = Mock(side_effect=[YES, LESSON])
            self.run_editor(item, transport, keys)
            self.assertEqual(
                [call.args[0].name for call in transport.call_args_list], expected
            )
            self.assertEqual(item["llmReview"]["status"], "published")
            self.assertEqual(item["evidence"], ITEM["evidence"])
            self.assertEqual(item["sources"], ITEM["sources"])
            self.assertEqual(item["steps"][0]["source"], 0)
            self.assertNotIn("awaitingExplanation", item)
            self.run_editor(item, transport)
            self.assertEqual(transport.call_count, 2)

    def test_skip_and_no_key(self):
        item = copy.deepcopy(ITEM)
        transport = Mock(return_value={"selected": False, "reason": "缺少方法细节"})
        self.run_editor(item, transport, {})
        self.assertNotIn("llmReview", item)
        self.run_editor(item, transport)
        self.run_editor(item, transport)
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(item["llmReview"]["status"], "skipped")
        self.assertTrue(item["awaitingExplanation"])
        self.assertEqual(item["steps"], [])

    def test_failed_screen_fallback_and_resume_after_budget(self):
        item = copy.deepcopy(ITEM)
        transport = Mock(side_effect=[HTTPError("test", 429, "limited", {}, None), YES])
        editor = self.run_editor(item, transport, budget=2)
        self.assertEqual(editor.remaining, 0)
        self.assertEqual(item["llmReview"]["screenedBy"]["provider"], "openai")
        writer = Mock(return_value=LESSON)
        self.run_editor(item, writer, budget=1)
        self.assertEqual(writer.call_count, 1)
        self.assertEqual(item["llmReview"]["status"], "published")

    def test_wrong_cell_or_changed_material_cannot_publish(self):
        item = copy.deepcopy(ITEM)
        bad = copy.deepcopy(LESSON)
        bad["steps"][0]["reference"] = "Cell 2"
        self.run_editor(item, Mock(side_effect=[YES, bad, bad]))
        self.assertEqual(item["llmReview"]["status"], "selected")
        self.assertEqual(item["steps"], [])
        fresh = copy.deepcopy(ITEM)
        fresh["fingerprint"] = "outdated"
        transport = Mock()
        self.run_editor(fresh, transport)
        transport.assert_not_called()
        self.assertFalse(
            cited(
                {"reference": "Validation", "quote": "fit the model"},
                "## Validation\nsplit rows\n## Training\nfit the model",
                False,
            )
        )

    def test_provider_request_uses_only_its_own_key(self):
        self.assertEqual(KEYS["openai"].model, "gpt-6.2-sol")
        self.assertEqual(providers({"OPENAI_API_KEY": "k", "OPENAI_MODEL": "other"})["openai"].model, "other")
        for provider in KEYS.values():
            with patch("editorial.urllib.request.build_opener") as opener:
                opener.return_value.open.return_value.__enter__.return_value.read.return_value = (
                    b'{"choices":[{"message":{"content":"{}"}}]}'
                )
                self.assertEqual(
                    request_json(
                        provider, SCREEN, {"source": RAW, "type": "notebook"}, 600
                    ),
                    {},
                )
                req = opener.return_value.open.call_args.args[0]
                self.assertEqual(req.full_url, provider.base + "/chat/completions")
                self.assertEqual(
                    req.get_header("Authorization"), "Bearer " + provider.key
                )
                self.assertNotIn(provider.key.encode(), req.data)

    def test_server_binds_real_source_blocks(self):
        blocks = source_blocks(RAW, True)
        selected = bind_references({"selected": True, "evidenceID": 2}, blocks, True)
        self.assertEqual(selected["reference"], "Cell 2")
        self.assertTrue(cited(selected, RAW, True))
        with self.assertRaises(ValueError):
            bind_references({"steps": [{"evidenceID": 200}]}, blocks, False)
        writeup = (
            "## Validation\nFit models on held-out groups.\n## Results\nReported AUC."
        )
        blocks = source_blocks(writeup, False)
        result = bind_references({"steps": [{"evidenceID": 1}]}, blocks, False)
        self.assertTrue(cited(result["steps"][0], writeup, False))

    def test_recent_writeup_changes_reenter_queue(self):
        c = dict(
            id=123,
            hasLeaderboard=True,
            competitionName="comp",
            title="Competition",
            deadline="later",
            dateCreated="before",
        )
        path = "/competitions/comp/writeups/demo"
        board = dict(
            teams=[dict(teamId=1, teamName="Author", solutionWriteUpUrl=path)],
            privateLeaderboard=[dict(teamId=1, rank=1, displayScore="1")],
        )

        def api(method, **kw):
            return (
                board
                if "Leaderboard" in method
                else dict(
                    id=9,
                    title="Original",
                    url=path,
                    message={
                        "rawMarkdown": "# Method\nNew evidence",
                        "postDate": "then",
                    },
                )
            )

        with patch("refresh.api", side_effect=api):
            _, items = sync_one(c, False, {}, "now")
            indexed = items[0]
            indexed["llmReview"] = {"status": "skipped"}
            _, same = sync_one(c, False, {"w-9": indexed}, "later")
            self.assertEqual(same[0]["llmReview"]["status"], "skipped")
            indexed["fingerprint"] = "earlier material"
            _, changed = sync_one(c, False, {"w-9": indexed}, "later")
            self.assertNotIn("llmReview", changed[0])
            self.assertTrue(changed[0]["awaitingExplanation"])


class BudgetTests(unittest.TestCase):
    def run_queue(self, new, earlier, keys, budget=8, answer=None):
        """Which lessons were reviewed and deepened, in order, and the requests spent."""
        lessons, calls = {}, []
        for n in range(new):
            lessons[f"k-{n}"] = dict(copy.deepcopy(ITEM), id=f"k-{n}")
        for n in range(earlier):
            item = dict(copy.deepcopy(ITEM), id=f"w-{n}", evidence={"kind": "final", "rank": 2})
            item.pop("awaitingExplanation")
            item["fingerprint"] = hashlib.sha256(REPORT.encode()).hexdigest()
            item["steps"] = [
                dict(title=r, body="短。", reference=r, source=0) for r in ("Setup", "Results")
            ]
            lessons[item["id"]] = item

        def reply(provider, prompt, document, tokens):
            calls.append(document["id"])
            if answer:
                return answer(prompt)
            if prompt == SCREEN:
                return YES
            return write() if document["id"].startswith("w-") else LESSON

        load = lambda item: REPORT if item["id"].startswith("w-") else RAW
        with contextlib.redirect_stdout(io.StringIO()):
            enrich(lessons, {"comp": COMP}, load, "now", Editor(keys, reply, budget))
        return lessons, calls

    ONE = {"deepseek": KEYS["deepseek"]}

    def test_the_last_earlier_lesson_gets_its_turn(self):
        lessons, calls = self.run_queue(12, 1, self.ONE)
        self.assertIn("findings", lessons["w-0"])
        self.assertEqual(len(calls), 8)

    def test_fallbacks_do_not_use_up_the_reserve(self):
        for keys in (self.ONE, KEYS):
            _, calls = self.run_queue(12, 3, keys, answer=lambda prompt: {})
            self.assertTrue(any(c.startswith("w-") for c in calls))
            self.assertEqual(len(calls), 8)

    def test_leftover_requests_are_not_wasted(self):
        lessons, calls = self.run_queue(0, 5, self.ONE)
        self.assertEqual(sum("findings" in l for l in lessons.values()), 5)
        _, calls = self.run_queue(12, 0, self.ONE, budget=7)
        self.assertEqual(len(calls), 7)


class BriefTests(unittest.TestCase):
    SOURCE = "# Description\nPredict breast cancer progression from the first 99 days."

    def run_localize(self, comps, transport, configured=None, load=None, budget=8):
        editor = Editor(KEYS if configured is None else configured, transport, budget)
        with contextlib.redirect_stdout(io.StringIO()) as log:
            written = localize(comps, load or (lambda _: self.SOURCE), editor)
        return written, log.getvalue()

    @staticmethod
    def comps(*ids):
        return {
            i: dict(id=i, title=i, summary="English only", summaryEN="English only", start=i)
            for i in ids
        }

    def test_new_competition_gets_one_chinese_summary(self):
        comps = self.comps("a")
        transport = Mock(return_value={"summary": "用前 99 天记录预测乳腺癌进展。"})
        self.assertEqual(self.run_localize(comps, transport)[0], 1)
        self.assertIn("乳腺癌", comps["a"]["summary"])
        self.assertEqual(comps["a"]["summaryEN"], "English only")
        self.assertEqual(transport.call_args.args[0].name, "deepseek")
        self.run_localize(comps, transport)
        self.assertEqual(transport.call_count, 1)

    def test_bad_summaries_are_not_published(self):
        for bad in ("Still English", "预测 100 天后的风险。", "见 https://x.test 说明", "长" * 101, None):
            comps = self.comps("a")
            written, log = self.run_localize(comps, Mock(return_value={"summary": bad}))
            self.assertEqual((written, comps["a"]["summary"]), (0, "English only"))
            self.assertIn("No Chinese summary yet: a", log)

    def test_unreadable_page_or_missing_key_does_not_stop_the_run(self):
        def load(comp):
            if comp["id"] == "b":
                raise SourceUnavailable("gone")
            return self.SOURCE

        comps = self.comps("a", "b")
        transport = Mock(return_value={"summary": "预测乳腺癌进展。"})
        self.assertEqual(self.run_localize(comps, transport, load=load)[0], 1)
        self.assertEqual(comps["b"]["summary"], "English only")
        written, log = self.run_localize(comps, transport, configured={})
        self.assertEqual(written, 0)
        self.assertIn("No Chinese summary yet: b", log)

    def test_newest_first_within_budget(self):
        comps = self.comps("2026-01", "2026-03", "2026-02")
        transport = Mock(return_value={"summary": "预测乳腺癌进展。"})
        self.run_localize(comps, transport, budget=2)
        self.assertEqual(comps["2026-01"]["summary"], "English only")
        self.assertEqual(transport.call_count, 2)


class FindingTests(unittest.TestCase):
    CHART = dict(
        kind="line",
        unit="AUC",
        better="higher",
        labels=[{"zh": "10.7 万行", "en": "107k rows"}, {"zh": "21.4 万行", "en": "214k rows"}],
        series=[{"name": {"zh": "折 0", "en": "Fold 0"}, "values": ["0.946076", "0.946175"]}],
    )

    def test_reported_numbers_become_a_chart(self):
        lesson = lesson_result(write(finding(**self.CHART)), REPORT, False)
        result = lesson["findings"][0]
        self.assertEqual(result["reference"], "## Results")
        self.assertEqual(result["source"], 0)
        self.assertEqual(result["caveatEN"], "A single seed.")
        values = result["chart"]["series"][0]["values"]
        self.assertEqual([v["value"] for v in values], [0.946076, 0.946175])
        self.assertEqual(values[0]["text"], "0.946076")
        self.assertEqual(lesson["steps"][0]["limitEN"], "No gain is reported.")

    def test_numbers_outside_the_cited_section_are_not_charted(self):
        for values in (["0.946076", "0.95"], ["0.946076", "-14.2"], ["0.946", "0.946175"]):
            chart = dict(self.CHART, series=[dict(self.CHART["series"][0], values=values)])
            with contextlib.redirect_stdout(io.StringIO()):
                result = lesson_result(write(finding(**chart)), REPORT, False)
            self.assertNotIn("chart", result["findings"][0])
        signed = dict(self.CHART, kind="bar", series=[dict(self.CHART["series"][0], values=["+14.2u", "−0.13u"])])
        values = lesson_result(write(finding(**signed)), REPORT, False)["findings"][0]["chart"]["series"][0]["values"]
        self.assertEqual([v["value"] for v in values], [14.2, -0.13])

    def test_invented_decimal_or_missing_findings_block_publication(self):
        invented = finding()
        invented["claimEN"] = "Context raised AUC to 0.9512."
        with self.assertRaises(ValueError):
            lesson_result(write(invented), REPORT, False)
        missing = write()
        del missing["findings"]
        with self.assertRaises(ValueError):
            lesson_result(missing, REPORT, False)
        unsourced = finding()
        unsourced["quote"] = "not in the writeup"
        with self.assertRaises(ValueError):
            lesson_result(write(unsourced), REPORT, False)
        self.assertTrue(appears("668,665", "rows: 668,665 train"))
        self.assertFalse(appears("665", "rows: 668,665 train"))
        self.assertFalse(appears("1", "gain 1.62u"))
        self.assertEqual(invented_decimals("伪标签让堆叠下降 −0.13u。", REPORT), [])
        self.assertEqual(invented_decimals("Pseudo-labels added 0.13u.", REPORT), ["0.13"])

    def test_a_dropped_leading_zero_is_the_same_number(self):
        source = "scores .92687 public / 0.92546 private, a change of -.004, over 10.927 hours."
        for number in ("0.92687", ".92687", "0.92546", ".92546", "-0.004", "-.004", "10.927"):
            self.assertTrue(appears(number, source), number)
        for number in ("0.9268", "0.926870", "0.927", ".927", "0.004", "1.92687", "0.26"):
            self.assertFalse(appears(number, source), number)
        self.assertEqual(invented_decimals("由 .92546 升到 0.92687，再到 .931。", source), [".931"])
        self.assertEqual(figure(".92687", source), {"text": ".92687", "value": 0.92687})

    def test_missing_exercise_only_blocks_a_lesson_without_results(self):
        for exercise in (None, "对比各折。", {"zh": "对比各折。"}, {"zh": "对比各折。", "en": " "}):
            doc = dict(write(finding(**self.CHART)), exercise=exercise)
            with contextlib.redirect_stdout(io.StringIO()):
                lesson = lesson_result(doc, REPORT, False)
            self.assertNotIn("exercise", lesson)
            self.assertEqual(len(lesson["findings"]), 1)
            with self.assertRaisesRegex(ValueError, "both exercise and findings"):
                lesson_result(dict(write(), exercise=exercise), REPORT, False)
        self.assertEqual(lesson_result(write(), REPORT, False)["exercise"], LESSON["exercise"])

    def test_earlier_lessons_gain_detail_without_moving_steps(self):
        item = copy.deepcopy(ITEM)
        item.pop("awaitingExplanation")
        item["fingerprint"] = hashlib.sha256(REPORT.encode()).hexdigest()
        item["evidence"] = {"kind": "final", "rank": 2}
        item["steps"] = [
            dict(title="设定", body="短。", reference="Setup", source=0),
            dict(title="结果", titleEN="Results", body="短。", reference="## Results", source=0),
        ]
        detail = write(finding(**self.CHART))
        for step in detail["steps"]:
            step.pop("title")
        detail["steps"][0]["titleEN"] = "Setup"
        transport = Mock(return_value=detail)
        editor = Editor(KEYS, transport, 8)
        with contextlib.redirect_stdout(io.StringIO()):
            enrich({item["id"]: item}, {"comp": COMP}, lambda _: REPORT, "now", editor)
        self.assertEqual(transport.call_args.args[1][:20], __import__("editorial").DEEPEN[:20])
        self.assertEqual([s["title"] for s in item["steps"]], ["设定", "结果"])
        self.assertEqual(item["steps"][0]["reference"], "Setup")
        self.assertEqual(item["steps"][0]["titleEN"], "Setup")
        self.assertEqual(item["steps"][1]["titleEN"], "Results")
        self.assertEqual(item["steps"][1]["whyEN"], "Fit on training folds.")
        self.assertEqual(len(item["findings"]), 1)
        self.assertEqual(item["llmReview"]["deepenedBy"]["provider"], "deepseek")
        with contextlib.redirect_stdout(io.StringIO()):
            enrich({item["id"]: item}, {"comp": COMP}, lambda _: REPORT, "later", editor)
        self.assertEqual(transport.call_count, 1)

    def test_deepening_cannot_move_a_step_and_keeps_a_budget_share(self):
        item = copy.deepcopy(ITEM)
        item.pop("awaitingExplanation")
        item["fingerprint"] = hashlib.sha256(REPORT.encode()).hexdigest()
        item["evidence"] = {"kind": "final", "rank": 2}
        item["steps"] = [
            dict(title="设定", body="短。", reference="## Setup", source=0),
            dict(title="结果", body="短。", reference="## Results", source=0),
        ]
        moved = write()
        moved["steps"].reverse()
        with contextlib.redirect_stdout(io.StringIO()):
            enrich({item["id"]: item}, {"comp": COMP}, lambda _: REPORT, "now",
                   Editor(KEYS, Mock(return_value=moved), 8))
        self.assertNotIn("findings", item)
        self.assertEqual(item["llmReview"]["lastDeepen"], "now")
        waiting = {}
        for n in range(12):
            entry = copy.deepcopy(ITEM)
            entry["id"] = f"k-{n}"
            waiting[entry["id"]] = entry
        waiting[item["id"]] = item
        transport = Mock(side_effect=lambda provider, prompt, *_: write() if prompt != SCREEN else {"selected": False, "reason": "无"})
        with contextlib.redirect_stdout(io.StringIO()):
            enrich(waiting, {"comp": COMP}, lambda l: REPORT if l is item else RAW, "later", Editor(KEYS, transport, 8))
        self.assertEqual(item["findings"], [])
        self.assertEqual(transport.call_count, 8)


class SectionTests(unittest.TestCase):
    """Published steps name their section loosely; these are the forms found in real writeups."""

    WRITEUP = (
        "Hello everyone.\n"
        "**Model Training**\nTrained for ten epochs.\n"
        "###CV\nFive folds by group.\n"
        "# 2.1 Pair Construction &amp; Merge\nPairs come from retrieval.\n"
        "## Details\nThe top 20 neighbours are kept.\n"
        "# Validation: Be soft, do not be hard\nPadded cmAP.\n"
        "# Data\nThe first corpus.\n"
        "# Data augmentation\nMixup is used.\n"
        "Read **this** and #1 is ordinary text."
    )

    def passages(self, reference):
        blocks = source_blocks(self.WRITEUP, False)
        return [blocks[i]["passage"].split("\n")[0] for i in step_blocks(reference, blocks)]

    def test_published_names_find_their_section(self):
        for reference, first in (
            ("CV", "Five folds by group."),
            ("Model Training", "Trained for ten epochs."),
            ("Validation: Be soft", "Padded cmAP."),
            ("## Data", "The first corpus."),
        ):
            self.assertEqual(self.passages(reference), [first])
        self.assertEqual(
            self.passages("Pair Construction & Merge"),
            ["Pairs come from retrieval.", "The top 20 neighbours are kept."],
        )

    def test_unknown_or_ambiguous_names_find_nothing(self):
        self.assertEqual(self.passages("Ensembling"), [])
        self.assertEqual(self.passages("Valid"), [])
        blocks = source_blocks("# Model one\nFirst model.\n# Model two\nSecond model.", False)
        self.assertEqual(step_blocks("Model", blocks), [])

    def test_every_block_can_be_cited(self):
        for block in source_blocks(self.WRITEUP, False).values():
            part = {"reference": block["reference"], "quote": block["passage"][:180]}
            self.assertTrue(cited(part, self.WRITEUP, False), block)

    def deepen(self, *references, choose):
        item = copy.deepcopy(ITEM)
        item.pop("awaitingExplanation")
        item["fingerprint"] = hashlib.sha256(self.WRITEUP.encode()).hexdigest()
        item["evidence"] = {"kind": "final", "rank": 2}
        item["steps"] = [dict(title=r, body="短。", reference=r, source=0) for r in references]

        def answer(provider, prompt, document, tokens):
            detail = write()
            for step, published in zip(detail["steps"], document["lesson"]["steps"]):
                step["evidenceID"] = choose(published["evidenceIDs"])
            return bind_references(detail, source_blocks(document["source"], False), False)

        transport = Mock(side_effect=answer)
        with contextlib.redirect_stdout(io.StringIO()) as log:
            enrich({item["id"]: item}, {"comp": COMP}, lambda _: self.WRITEUP, "now",
                   Editor({"deepseek": KEYS["deepseek"]}, transport, 8))
        return item, transport, log.getvalue()

    def test_a_subsection_supports_its_step(self):
        item, _, _ = self.deepen("CV", "Pair Construction & Merge", choose=lambda ids: ids[-1])
        self.assertEqual(item["findings"], [])
        self.assertEqual(item["steps"][1]["reference"], "Pair Construction & Merge")
        self.assertEqual(item["steps"][1]["whyEN"], "Fit on training folds.")

    def test_another_section_is_refused(self):
        item, _, log = self.deepen("CV", "Model Training", choose=lambda ids: ids[0] + 1)
        self.assertNotIn("findings", item)
        self.assertIn("Step 1 cites a passage outside its section", log)

    def test_one_refused_step_does_not_discard_the_others(self):
        picks = iter([0, 1])
        item, _, log = self.deepen("CV", "Model Training", choose=lambda ids: ids[0] + next(picks))
        self.assertEqual(item["findings"], [])
        self.assertEqual(item["steps"][0]["whyEN"], "Groups never span folds.")
        self.assertEqual(
            item["steps"][1],
            dict(title="Model Training", body="短。", reference="Model Training", source=0),
        )
        self.assertIn("Step 2 cites a passage outside its section", log)

    def test_a_lost_section_spends_no_request(self):
        item, transport, log = self.deepen("CV", "Ensembling", choose=lambda ids: ids[0])
        self.assertEqual(transport.call_count, 0)
        self.assertNotIn("findings", item)
        self.assertIn("Ensembling", log)
