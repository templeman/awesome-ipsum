import unittest
from datetime import date, timedelta

import link_health as lh

URL = "http://dead.example/"
NAMES = {"http://dead.example": "Dead Ipsum"}


def report(*lines, errors=0, timeouts=0, total=10, unique=10):
    return "\n".join(
        [
            "| Status         | Count |",
            "|----------------|-------|",
            f"| 🔍 Total       | {total}   |",
            f"| 🔗 Unique      | {unique}   |",
            f"| ⏳ Timeouts    | {timeouts}     |",
            f"| 🚫 Errors      | {errors}     |",
            "",
            *lines,
        ]
    )


def history(days=200, checks=20, url=URL):
    first = date(2026, 1, 1)
    last = (first + timedelta(days=days)).isoformat()
    entry = {
        "first_failed": first.isoformat(),
        "last_failed": last,
        "failed_checks": checks,
        "last_error": "[404] Not Found",
    }
    return {"last_checked": last, "links": {url: entry}}


EMPTY = {"last_checked": "2026-12-01", "links": {}}


def plan(hist, dead=(), reports=(), names=NAMES):
    return lh.plan_issues(hist, names, list(reports), list(dead), 180, 12, "")


def dead_actions(actions):
    return [a for a in actions if a["do"] == "close" or a.get("label") == lh.DEAD_LABEL]


def dead_issue(state="OPEN", hist=None):
    body = lh.render_dead(URL, (hist or history())["links"][URL])
    return {"number": 7, "state": state, "body": body}


class Parsing(unittest.TestCase):
    def test_current_format(self):
        text = report(
            "* [404] <http://a.example/> (at 53:3) | Rejected status code: 404 Not Found",
            "* [TIMEOUT] <http://b.example/> (at 46:3) | Request timed out",
            "* http://c.example/ --[301]--> https://c.example/",
            errors=1,
            timeouts=1,
        )
        self.assertEqual(
            lh.parse_report(text),
            {
                "http://a.example/": "[404] Rejected status code: 404 Not Found",
                "http://b.example/": "[TIMEOUT] Request timed out",
            },
        )

    def test_old_format_ignores_redirects(self):
        text = (
            "* [ERROR] <http://a.example/> | Network error: Connection failed\n"
            "* [200] <http://b.example/> | Redirect: Followed 1 redirect"
        )
        self.assertEqual([url for url, _ in lh.parse_failures(text)], ["http://a.example/"])

    def test_count_mismatch(self):
        with self.assertRaises(lh.ReportError):
            lh.parse_report(report("* 404 http://a.example/", errors=1))

    def test_missing_summary(self):
        with self.assertRaises(lh.ReportError):
            lh.parse_report("")

    def test_repeated_url_may_be_listed_once(self):
        text = report("* [404] <http://a.example/> | Gone", errors=2, total=11)
        self.assertEqual(len(lh.parse_report(text)), 1)

    def test_no_failures(self):
        self.assertEqual(lh.parse_report(report()), {})


class History(unittest.TestCase):
    def test_start_extend_reset(self):
        h = lh.apply_report(EMPTY, {URL: "x"}, date(2026, 1, 5))
        # Two missed weeks do not break the streak.
        h = lh.apply_report(h, {URL: "y"}, date(2026, 1, 26))
        entry = h["links"][URL]
        self.assertEqual(entry["first_failed"], "2026-01-05")
        self.assertEqual(entry["failed_checks"], 2)
        self.assertEqual(entry["last_error"], "y")
        self.assertEqual(lh.days_failing(entry), 21)

        h = lh.apply_report(h, {}, date(2026, 2, 2))
        self.assertEqual(h, {"last_checked": "2026-02-02", "links": {}})

        h = lh.apply_report(h, {URL: "z"}, date(2026, 2, 9))
        self.assertEqual(h["links"][URL]["first_failed"], "2026-02-09")

    def test_blocked_checks_are_ignored(self):
        failing = lh.apply_report(EMPTY, {URL: "[404] Gone"}, date(2026, 1, 5))
        for code in ("403", "429"):
            with self.subTest(code):
                blocked = {URL: f"[{code}] Rejected"}
                h = lh.apply_report(failing, blocked, date(2026, 1, 12))
                self.assertEqual(h["links"], failing["links"])
                h = lh.apply_report(h, {URL: "[404] Gone"}, date(2026, 1, 19))
                self.assertEqual(h["links"][URL]["first_failed"], "2026-01-05")
                self.assertEqual(h["links"][URL]["failed_checks"], 2)
                # A link that was fine does not start a streak.
                h = lh.apply_report(EMPTY, blocked, date(2026, 1, 12))
                self.assertEqual(h["links"], {})

    def test_seed_uses_only_bot_issues_in_date_order(self):
        def issue(day, login, url):
            return {
                "createdAt": f"{day}T06:00:00Z",
                "author": {"login": login},
                "body": f"* [404] <{url}> | Gone",
            }

        h = lh.seed_history(
            [
                issue("2026-01-12", "app/github-actions", URL),
                issue("2026-01-05", "app/github-actions", URL),
                issue("2026-01-19", "someone", "http://other.example/"),
            ]
        )
        self.assertEqual(list(h["links"]), [URL])
        self.assertEqual(h["links"][URL]["first_failed"], "2026-01-05")
        self.assertEqual(h["last_checked"], "2026-01-12")


class Issues(unittest.TestCase):
    def test_threshold_boundary(self):
        self.assertEqual(dead_actions(plan(history(days=179))), [])
        (action,) = dead_actions(plan(history(days=180)))
        self.assertEqual(action["title"], "Unreachable for 6+ months: Dead Ipsum")

    def test_minimum_checks(self):
        self.assertEqual(dead_actions(plan(history(checks=11))), [])
        self.assertEqual(len(dead_actions(plan(history(checks=12)))), 1)

    def test_no_duplicate_or_reopen(self):
        for state in ("OPEN", "CLOSED"):
            with self.subTest(state):
                self.assertEqual(dead_actions(plan(history(), [dead_issue(state)])), [])

    def test_closes_on_recovery(self):
        (action,) = dead_actions(plan(EMPTY, [dead_issue()]))
        self.assertEqual((action["do"], action["number"]), ("close", 7))
        self.assertIn("recovered", action["comment"])

    def test_closes_when_removed(self):
        (action,) = dead_actions(plan(EMPTY, [dead_issue()], names={}))
        self.assertIn("no longer in the README", action["comment"])

    def test_new_streak_gets_a_new_issue(self):
        later = history()
        later["links"][URL]["first_failed"] = "2026-01-02"
        actions = dead_actions(plan(later, [dead_issue()]))
        self.assertEqual([a["do"] for a in actions], ["close", "create"])

    def test_report_is_edited_in_place(self):
        self.assertEqual(plan(EMPTY)[0]["do"], "create")
        issue = {"number": 3, "state": "OPEN", "body": lh.REPORT_MARKER}
        action = plan(history(), reports=[issue])[0]
        self.assertEqual((action["do"], action["number"]), ("edit", 3))
        self.assertIn("[Dead Ipsum](http://dead.example/)", action["body"])

    def test_readme_names_ignore_trailing_slash(self):
        names = lh.readme_links("- [A](https://a.example) - x\n- [B](https://b.example/) y")
        self.assertEqual(names, {"https://a.example": "A", "https://b.example": "B"})


if __name__ == "__main__":
    unittest.main()
